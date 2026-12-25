"""Verify acquisition against local HTTP fixtures, including real signed metadata."""

import functools
import gzip
import hashlib
import http.server
import subprocess
import threading
from dataclasses import replace

import pytest

from custodian.downloads import Candidate, DownloadError, discover, download, inspect_package


@pytest.fixture
def deb(tmp_path):
    tree = tmp_path / "package"
    (tree / "DEBIAN").mkdir(parents=True)
    (tree / "DEBIAN/control").write_text(
        "Package: demo\nVersion: 1.0-1\nArchitecture: amd64\n"
        "Maintainer: Test <test@example.invalid>\nDescription: fixture\n"
    )
    (tree / "usr/share/demo").mkdir(parents=True)
    (tree / "usr/share/demo/payload").write_bytes(b"test payload\n" * 100)
    target = tmp_path / "demo.deb"
    subprocess.run(
        ["dpkg-deb", "--build", "--root-owner-group", str(tree), str(target)],
        check=True,
        capture_output=True,
    )
    return target


@pytest.fixture
def server(tmp_path):
    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/bad-redirect":
                self.send_response(302)
                self.send_header("Location", "http://example.invalid/payload.deb")
                self.end_headers()
            elif self.path == "/short.deb":
                payload = (tmp_path / "demo.deb").read_bytes()
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload) + 100))
                self.end_headers()
                self.wfile.write(payload)
            else:
                super().do_GET()

    httpd = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Handler, directory=tmp_path)
    )
    worker = threading.Thread(target=httpd.serve_forever, daemon=True)
    worker.start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    worker.join()
    httpd.server_close()


def candidate(deb, server):
    return Candidate(
        "demo",
        "1.0-1",
        "amd64",
        server + "/demo.deb",
        hashlib.sha256(deb.read_bytes()).hexdigest(),
        deb.stat().st_size,
    )


def test_direct_download_is_complete_and_canonical(deb, server, tmp_path):
    source = {"kind": "direct", "packages": ["demo"], "url": server + "/demo.deb"}
    assert discover(source)[0].version == ""
    artifact = download(candidate(deb, server), tmp_path / "staging")
    assert artifact.path.name == "demo_1.0-1_amd64.deb"
    assert artifact.path.parent.name == artifact.sha256
    assert artifact.path.read_bytes() == deb.read_bytes()
    assert not list((tmp_path / "staging").glob("*.part"))
    before = artifact.path.stat().st_ino
    repeated = download(candidate(deb, server), tmp_path / "staging")
    assert repeated.path.stat().st_ino == before
    assert repeated.files == ()


@pytest.mark.parametrize(
    "field,value",
    [
        ("name", "other"),
        ("version", "2"),
        ("architecture", "arm64"),
        ("sha256", "0" * 64),
        ("size", 1),
    ],
)
def test_mismatch_never_exposes_ready_package(deb, server, tmp_path, field, value):
    with pytest.raises(DownloadError):
        download(replace(candidate(deb, server), **{field: value}), tmp_path / "staging")
    assert not list((tmp_path / "staging").rglob("*.deb"))
    assert not list((tmp_path / "staging").rglob("*.part"))


def test_truncated_archive_rejected(deb, server, tmp_path):
    deb.write_bytes(deb.read_bytes()[:-30])
    with pytest.raises(DownloadError):
        download(Candidate("demo", "", "amd64", server + "/demo.deb"), tmp_path / "staging")
    assert not list((tmp_path / "staging").rglob("*.deb"))


def test_incomplete_http_body_rejected(deb, server, tmp_path):
    with pytest.raises(DownloadError):
        download(Candidate("demo", "", "amd64", server + "/short.deb"), tmp_path / "staging")
    assert not list((tmp_path / "staging").rglob("*.part"))


def test_insecure_redirect_rejected(deb, server, tmp_path):
    with pytest.raises(DownloadError, match="HTTPS"):
        download(Candidate("demo", "", "amd64", server + "/bad-redirect"), tmp_path / "staging")


def test_inspect_expected_identity(deb):
    assert inspect_package(deb, "demo", "amd64").version == "1.0-1"
    with pytest.raises(DownloadError):
        inspect_package(deb, "wrong")
    with pytest.raises(DownloadError):
        inspect_package(deb, expected_architecture="arm64")


@pytest.mark.parametrize(
    "url",
    [
        "http://example.invalid/file",
        "ftp://example.invalid/file",
        "https://user:password@example.invalid/file",
    ],
)
def test_unsupported_source_url(url):
    with pytest.raises(DownloadError):
        discover({"kind": "direct", "url": url, "packages": ["demo"]})


@pytest.fixture
def signing(tmp_path):
    home = tmp_path / "gnupg"
    home.mkdir(mode=0o700)
    command = [
        "gpg",
        "--batch",
        "--homedir",
        str(home),
        "--pinentry-mode",
        "loopback",
        "--passphrase",
        "",
    ]
    subprocess.run(
        command
        + ["--quick-generate-key", "Fixture <fixture@example.invalid>", "ed25519", "sign", "0"],
        check=True,
        capture_output=True,
    )
    keyring = tmp_path / "keyring.gpg"
    keyring.write_bytes(subprocess.check_output(command + ["--export"]))
    try:
        yield command, keyring
    finally:
        subprocess.run(["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"], check=True)


@pytest.fixture
def signed_source(tmp_path, deb, server, signing):
    command, keyring = signing
    suite = tmp_path / "dists/stable"
    index_dir = suite / "main/binary-amd64"
    index_dir.mkdir(parents=True)
    payload = deb.read_bytes()
    packages = ""
    for version in ["0.9-1", "1.0-1"]:
        packages += (
            f"Package: demo\nVersion: {version}\nArchitecture: amd64\nFilename: demo.deb\n"
            f"Size: {len(payload)}\nSHA256: {hashlib.sha256(payload).hexdigest()}\n\n"
        )
    compressed = gzip.compress(packages.encode())
    (index_dir / "Packages.gz").write_bytes(compressed)
    release = suite / "Release"
    release.write_text(
        "Suite: stable\nComponents: main\nArchitectures: amd64\nSHA256:\n"
        f" {hashlib.sha256(compressed).hexdigest()} {len(compressed)} main/binary-amd64/Packages.gz\n"
    )
    subprocess.run(
        command + ["--yes", "--output", str(suite / "InRelease"), "--clearsign", str(release)],
        check=True,
        capture_output=True,
    )
    return {
        "kind": "apt",
        "url": server,
        "distribution": "stable",
        "architecture": "amd64",
        "packages": ["demo"],
        "keyring": str(keyring),
    }


@pytest.fixture
def signed_flat_source(tmp_path, deb, server, signing):
    command, keyring = signing
    payload = deb.read_bytes()
    packages = ""
    for version in ["0.9-1", "1.0-1"]:
        packages += (
            f"Package: demo\nVersion: {version}\nArchitecture: amd64\nFilename: ./demo.deb\n"
            f"Size: {len(payload)}\nSHA256: {hashlib.sha256(payload).hexdigest()}\n\n"
        )
    compressed = gzip.compress(packages.encode())
    (tmp_path / "Packages.gz").write_bytes(compressed)
    release = tmp_path / "Release"
    release.write_text(
        "Suite: ./\nSHA256:\n"
        f" {hashlib.sha256(compressed).hexdigest()} {len(compressed)} Packages.gz\n"
    )
    subprocess.run(
        command + ["--yes", "--output", str(tmp_path / "InRelease"), "--clearsign", str(release)],
        check=True,
        capture_output=True,
    )
    return {
        "kind": "apt",
        "url": server,
        "flat": True,
        "architecture": "amd64",
        "packages": ["demo"],
        "keyring": str(keyring),
    }


def test_signed_apt_source_selects_latest(signed_source, deb, server, tmp_path):
    found = discover(signed_source)
    assert found == [candidate(deb, server)]
    assert download(found[0], tmp_path / "staging").name == "demo"


def test_signed_flat_apt_source_selects_latest(signed_flat_source, deb, server, tmp_path):
    found = discover(signed_flat_source)
    assert found == [candidate(deb, server)]
    assert download(found[0], tmp_path / "staging").name == "demo"


def test_flat_apt_source_can_use_distribution_dot_slash(signed_flat_source):
    source = dict(signed_flat_source)
    source.pop("flat")
    source["distribution"] = "./"
    assert discover(source) == discover(signed_flat_source)


def test_tampered_flat_apt_index_rejected(signed_flat_source, tmp_path):
    (tmp_path / "Packages.gz").write_bytes(gzip.compress(b"tampered"))
    with pytest.raises(DownloadError, match="checksum mismatch"):
        discover(signed_flat_source)


def test_tampered_apt_index_rejected(signed_source, tmp_path):
    (tmp_path / "dists/stable/main/binary-amd64/Packages.gz").write_bytes(
        gzip.compress(b"tampered")
    )
    with pytest.raises(DownloadError, match="checksum mismatch"):
        discover(signed_source)


def test_untrusted_apt_signature_rejected(signed_source, tmp_path):
    (tmp_path / "keyring.gpg").write_bytes(b"no trusted keys")
    with pytest.raises(DownloadError, match="gpgv failed"):
        discover(signed_source)


def test_missing_package_rejected(signed_source):
    signed_source["packages"] = ["absent"]
    with pytest.raises(DownloadError, match="missing from upstream"):
        discover(signed_source)


@pytest.mark.parametrize(
    "filename",
    ["../escape.deb", "/absolute.deb", "https://example.invalid/other.deb", "%2e%2e/escape.deb"],
)
def test_index_filename_cannot_escape_source(filename, monkeypatch):
    from custodian import downloads

    body = (
        f"Package: demo\nVersion: 1\nArchitecture: amd64\nFilename: {filename}\n"
        f"Size: 1\nSHA256: {'0' * 64}\n\n"
    ).encode()
    relative = "main/binary-amd64/Packages"
    monkeypatch.setattr(
        downloads,
        "_release",
        lambda source: (
            "https://example.invalid/dists/stable/",
            {relative: (hashlib.sha256(body).hexdigest(), len(body))},
        ),
    )
    monkeypatch.setattr(downloads, "_fetch", lambda url: body)
    with pytest.raises(DownloadError, match="Unsafe repository path"):
        discover({"kind": "apt", "url": "https://example.invalid", "packages": ["demo"]})


def test_invalid_data_tar_is_rejected(deb, tmp_path):
    import io
    import tarfile

    control = io.BytesIO()
    with tarfile.open(fileobj=control, mode="w:gz") as archive:
        data = b"Package: demo\nVersion: 1.0-1\nArchitecture: amd64\nMaintainer: Test <test@example.invalid>\nDescription: test\n"
        member = tarfile.TarInfo("./control")
        member.size = len(data)
        archive.addfile(member, io.BytesIO(data))
    pieces = [
        ("debian-binary", b"2.0\n"),
        ("control.tar.gz", control.getvalue()),
        ("data.tar.gz", gzip.compress(b"not a tar archive")),
    ]
    broken = tmp_path / "invalid-tar.deb"
    with broken.open("wb") as stream:
        stream.write(b"!<arch>\n")
        for name, content in pieces:
            header = f"{name + '/':<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(content):<10}`\n"
            stream.write(header.encode())
            stream.write(content)
            if len(content) % 2:
                stream.write(b"\n")
    with pytest.raises(DownloadError):
        inspect_package(broken)


def _build_deb(tmp_path, payload_size):
    tree = tmp_path / "large"
    (tree / "DEBIAN").mkdir(parents=True)
    (tree / "DEBIAN/control").write_text(
        "Package: large\nVersion: 1.0-1\nArchitecture: amd64\n"
        "Maintainer: Test <test@example.invalid>\nDescription: fixture\n"
    )
    (tree / "usr/share/large").mkdir(parents=True)
    (tree / "usr/share/large/payload").write_bytes(b"\0" * payload_size)
    target = tmp_path / "large.deb"
    subprocess.run(
        ["dpkg-deb", "-Zxz", "--build", "--root-owner-group", str(tree), str(target)],
        check=True,
        capture_output=True,
    )
    return target


def test_inspection_needs_no_space_for_decompressed_data(tmp_path):
    """A small file size limit stands in for a small tmpfs: nothing large may be written."""
    import resource
    import sys

    deb = _build_deb(tmp_path, 8 * 1024 * 1024)
    assert deb.stat().st_size < 64 * 1024

    def limit():
        resource.setrlimit(resource.RLIMIT_FSIZE, (1024 * 1024, 1024 * 1024))

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from pathlib import Path; from custodian.downloads import inspect_package; "
            "print(inspect_package(Path(sys.argv[1])).name)",
            str(deb),
        ],
        capture_output=True,
        text=True,
        preexec_fn=limit,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "large"


def test_corrupt_compressed_data_reports_dpkg_error(tmp_path):
    deb = _build_deb(tmp_path, 1024 * 1024)
    content = bytearray(deb.read_bytes())
    content[-64:-32] = b"\xff" * 32
    deb.write_bytes(bytes(content))
    with pytest.raises(DownloadError, match="dpkg-deb failed"):
        inspect_package(deb)


def test_slow_decompression_times_out(deb, tmp_path, monkeypatch):
    import os
    import shutil
    import time

    from custodian import downloads

    fake = tmp_path / "bin"
    fake.mkdir()
    real = shutil.which("dpkg-deb")
    script = fake / "dpkg-deb"
    # The background child keeps the pipe open, as dpkg-deb's decompressor does.
    script.write_text(
        f'#!/bin/sh\ncase "$1" in --field) exec {real} "$@";; esac\nsleep 30 &\nsleep 30\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(downloads, "_UNPACK_TIMEOUT", 0.5)
    started = time.monotonic()
    with pytest.raises(DownloadError, match="timed out"):
        inspect_package(deb)
    assert time.monotonic() - started < 10
