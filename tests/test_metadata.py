"""Exercise the published-index contract and failures that previously lost data."""

import bz2
import errno
import fcntl
import gzip
import hashlib
import json
import lzma
import os

import pytest

from custodian import data_collector as collector
from custodian import update_repo_metadata as metadata


def make_repo(
    root,
    *,
    suite="trixie",
    compression="",
    package="demo",
    description='A "quoted" package',
    hashes=True,
    arches=("amd64",),
    components=("main",),
):
    base = root / "dists" / suite
    entries = []
    for component in components:
        for arch in arches:
            if arch == "source":
                continue
            relative = f"{component}/binary-{arch}/Packages"
            content = (
                f"Package: {package}\nVersion: 1.0-1\nArchitecture: {arch}\n"
                f"Filename: pool/main/d/{package}/{package}_1.0-1_{arch}.deb\n"
                f"Description: {description}\n continuation with café and 中文\n\n"
            ).encode()
            encoded = {
                "": lambda b: b,
                ".gz": gzip.compress,
                ".xz": lzma.compress,
                ".bz2": bz2.compress,
            }[compression](content)
            path = base / (relative + compression)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(encoded)
            entries.extend(
                [(relative, content), (relative + compression, encoded)]
                if compression
                else [(relative, content)]
            )
    release = (
        f"Codename: {suite}\nArchitectures: {' '.join(arches)}\n"
        f'Components: {" ".join(components)}\nDescription: Repo\'s "quoted" description\n'
    )
    if hashes:
        release += "SHA256:\n" + "".join(
            f" {hashlib.sha256(content).hexdigest()} {len(content)} {name}\n"
            for name, content in entries
        )
    (base / "Release").write_text(release)
    return base


@pytest.mark.parametrize("compression", ["", ".gz", ".xz", ".bz2"])
def test_index_formats_and_frontend_contract(tmp_path, compression):
    make_repo(
        tmp_path,
        compression=compression,
        arches=("amd64", "arm64", "source"),
        components=("main", "contrib"),
    )
    assert metadata.update_metadata(tmp_path) == 2
    document = json.loads((tmp_path / "info/trixie.json").read_text())
    assert set(document) == {"main", "contrib"}
    assert set(document["main"]) == {"amd64", "arm64"}
    package = document["main"]["amd64"][0]
    assert package["Package"] == "demo"
    assert package["Filename"] == "pool/main/d/demo/demo_1.0-1_amd64.deb"
    assert package["Description"] == 'A "quoted" package\n continuation with café and 中文'
    codename = json.loads((tmp_path / "info/codename.json").read_text())
    assert codename["trixie"]["Description"] == 'Repo\'s "quoted" description'
    assert (tmp_path / "info/trixie.json").stat().st_mode & 0o777 == 0o644


def test_multiple_suites_skip_aliases_and_preserve_unchanged_files(tmp_path):
    make_repo(tmp_path)
    make_repo(tmp_path, suite="bookworm")
    (tmp_path / "dists/stable").symlink_to("trixie", target_is_directory=True)
    assert metadata.update_metadata(tmp_path) == 3
    output = tmp_path / "info"
    before = {p.name: (p.stat().st_ino, p.stat().st_mtime_ns) for p in output.glob("*.json")}
    assert metadata.update_metadata(tmp_path) == 0
    after = {p.name: (p.stat().st_ino, p.stat().st_mtime_ns) for p in output.glob("*.json")}
    assert before == after
    assert "stable" not in json.loads((output / "codename.json").read_text())


def test_new_publication_is_picked_up(tmp_path):
    make_repo(tmp_path)
    metadata.update_metadata(tmp_path)
    make_repo(tmp_path, package="new-package")
    assert metadata.update_metadata(tmp_path) == 2
    assert (
        json.loads((tmp_path / "info/trixie.json").read_text())["main"]["amd64"][0]["Package"]
        == "new-package"
    )


@pytest.mark.parametrize("failure", ["missing", "checksum", "truncated", "release"])
def test_bad_input_keeps_previous_json(tmp_path, failure):
    base = make_repo(tmp_path, compression=".gz")
    metadata.update_metadata(tmp_path)
    output = tmp_path / "info"
    before = {p.name: p.read_bytes() for p in output.glob("*.json")}
    packages = base / "main/binary-amd64/Packages.gz"
    if failure == "missing":
        packages.unlink()
    elif failure == "checksum":
        packages.write_bytes(gzip.compress(b"Package: changed\n\n"))
    elif failure == "truncated":
        make_repo(tmp_path, compression=".gz", hashes=False)
        packages.write_bytes(b"\x1f\x8b")
    else:
        (base / "Release").write_text("Codename: trixie\n")
    with pytest.raises((OSError, ValueError)):
        metadata.update_metadata(tmp_path)
    assert before == {p.name: p.read_bytes() for p in output.glob("*.json")}
    assert not list(output.glob(".custodian-*.tmp"))


def test_out_of_space_during_staging_preserves_all_documents(tmp_path, monkeypatch):
    make_repo(tmp_path)
    metadata.update_metadata(tmp_path)
    before = {p.name: p.read_bytes() for p in (tmp_path / "info").glob("*.json")}
    make_repo(tmp_path, package="new-package")
    fsync = os.fsync
    calls = 0

    def fail_second_write(fd):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        fsync(fd)

    monkeypatch.setattr(metadata.os, "fsync", fail_second_write)
    with pytest.raises(OSError, match="No space"):
        metadata.update_metadata(tmp_path)
    assert before == {p.name: p.read_bytes() for p in (tmp_path / "info").glob("*.json")}
    assert not list((tmp_path / "info").glob(".custodian-*.tmp"))


def test_rename_failure_never_truncates_a_document(tmp_path, monkeypatch):
    make_repo(tmp_path)
    metadata.update_metadata(tmp_path)
    target = tmp_path / "info/trixie.json"
    before = target.read_bytes()
    make_repo(tmp_path, package="new-package")

    def fail_replace(*_):
        raise PermissionError("rename denied")

    monkeypatch.setattr(metadata.os, "replace", fail_replace)
    with pytest.raises(PermissionError):
        metadata.update_metadata(tmp_path)
    assert target.read_bytes() == before
    assert not list((tmp_path / "info").glob(".custodian-*.tmp"))


def test_reading_during_publish_is_rejected(tmp_path, monkeypatch):
    base = make_repo(tmp_path)
    read = collector._read

    def concurrent_read(path, observed):
        result = read(path, observed)
        if path.name == "Packages":
            with (base / "Release").open("a") as stream:
                stream.write("Label: republished\n")
        return result

    monkeypatch.setattr(collector, "_read", concurrent_read)
    with pytest.raises(collector.RepositoryChangedError):
        metadata.update_metadata(tmp_path)
    assert not list((tmp_path / "info").glob("*.json"))


def test_lock_prevents_concurrent_runs(tmp_path):
    make_repo(tmp_path)
    output = tmp_path / "info"
    output.mkdir()
    with (output / ".custodian.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert metadata.main(["--repo-dir", str(tmp_path)]) == 1
    assert metadata.main(["--repo-dir", str(tmp_path)]) == 0


def test_custom_output_and_environment(tmp_path, monkeypatch):
    source = tmp_path / "repo"
    make_repo(source)
    output = tmp_path / "custom-info"
    monkeypatch.setenv("CUSTODIAN_REPO_DIR", str(source))
    monkeypatch.setenv("CUSTODIAN_INFO_DIR", str(output))
    assert metadata.main([]) == 0
    assert (output / "trixie.json").exists()
    assert not (source / "info").exists()


@pytest.mark.parametrize("component", ["../escape", "/absolute"])
def test_unsafe_component_is_rejected(tmp_path, component):
    base = make_repo(tmp_path)
    (base / "Release").write_text(f"Architectures: amd64\nComponents: {component}\n")
    assert metadata.main(["--repo-dir", str(tmp_path)]) == 1


def test_empty_repository_is_an_error(tmp_path):
    (tmp_path / "dists").mkdir()
    assert metadata.main(["--repo-dir", str(tmp_path)]) == 1


def test_reserved_suite_name_is_rejected(tmp_path):
    make_repo(tmp_path, suite="codename")
    assert metadata.main(["--repo-dir", str(tmp_path)]) == 1
    assert not list((tmp_path / "info").glob("*.json"))


def test_index_symlink_cannot_escape_suite(tmp_path):
    base = make_repo(tmp_path)
    packages = base / "main/binary-amd64/Packages"
    outside = tmp_path / "outside-Packages"
    outside.write_bytes(packages.read_bytes())
    packages.unlink()
    packages.symlink_to(outside)
    assert metadata.main(["--repo-dir", str(tmp_path)]) == 1


def test_abandoned_staging_files_are_reclaimed_under_lock(tmp_path):
    make_repo(tmp_path)
    output = tmp_path / "info"
    output.mkdir()
    abandoned = output / ".custodian-abandoned.tmp"
    abandoned.write_bytes(b"incomplete staging data")
    unrelated = output / "someone-else.tmp"
    unrelated.write_text("keep")
    assert metadata.update_metadata(tmp_path) == 2
    assert not abandoned.exists()
    assert unrelated.read_text() == "keep"
