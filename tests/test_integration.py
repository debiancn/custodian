"""Small end-to-end repositories; never use the host's aptly configuration."""

import json
import os
import shutil
import subprocess
import threading
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

from custodian.config import Config
from custodian.maintenance import Maintenance
from custodian.state import status


def run(*args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, text=True, **kwargs).stdout


def binary(directory, version, payload="payload"):
    tree = directory / f"binary-{version}"
    (tree / "DEBIAN").mkdir(parents=True, exist_ok=True)
    (tree / "DEBIAN/control").write_text(
        f"Package: custodian-demo\nVersion: {version}\nArchitecture: all\nMaintainer: Test <test@example.invalid>\nDescription: Small test package\n"
    )
    (tree / "data").write_text(payload)
    deb = directory / f"custodian-demo_{version}_all.deb"
    run("dpkg-deb", "--build", "--root-owner-group", str(tree), str(deb))
    return deb


@contextmanager
def serve(directory):
    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=str(directory)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def repository(tmp_path, monkeypatch):
    executable = os.environ.get("CUSTODIAN_TEST_APTLY") or shutil.which("aptly")
    if not executable:
        pytest.skip("aptly unavailable; set CUSTODIAN_TEST_APTLY for integration tests")
    home = tmp_path / "gnupg"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("GNUPGHOME", str(home))
    run(
        "gpg",
        "--batch",
        "--pinentry-mode",
        "loopback",
        "--passphrase",
        "",
        "--quick-generate-key",
        "Custodian test <test@example.invalid>",
        "ed25519",
        "sign",
        "0",
    )
    root = tmp_path / "aptly"
    config = tmp_path / "aptly.conf"
    config.write_text(json.dumps({"rootDir": str(root), "architectures": ["amd64", "source"]}))
    for suite in ("bookworm", "trixie"):
        run(
            executable,
            f"-config={config}",
            "repo",
            "create",
            f"-distribution={suite}",
            "-component=main",
            suite,
        )
        run(
            executable,
            f"-config={config}",
            "publish",
            "repo",
            "-batch",
            "-architectures=amd64,source",
            suite,
        )
    source = {
        "name": "demo",
        "kind": "direct",
        "url": "http://127.0.0.1/unset",
        "packages": ["custodian-demo"],
        "targets": ["bookworm", "trixie"],
        "keep_versions": 1,
        "check_interval": 86400,
    }
    settings = Config(tmp_path / "state", executable, config, root / "public", (source,))
    try:
        yield Maintenance(settings), source
    finally:
        subprocess.run(
            ["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"], capture_output=True
        )


def test_download_import_copy_publish_and_dry_run(repository, tmp_path):
    worker, source = repository
    web = tmp_path / "web"
    web.mkdir()
    shutil.copyfile(binary(tmp_path, "1.0"), web / "current.deb")
    with serve(web) as base:
        source["url"] = base + "/current.deb"
        result = worker.run()
        assert result["errors"] == []
        assert [p.version for p in worker.aptly.inventory("bookworm")] == ["1.0"]
        assert [p.version for p in worker.aptly.inventory("trixie")] == ["1.0"]
        assert any(a["action"] == "copied" for a in result["actions"])
        data = json.loads((worker.config.publish_root / "info/trixie.json").read_text())
        package = data["main"]["amd64"][0]
        published = worker.config.publish_root / package["Filename"]
        assert published.stat().st_mode & 0o004
        assert worker.run(force=True)["errors"] == []
        shutil.copyfile(binary(tmp_path, "2.0"), web / "current.deb")
        assert worker.run(force=True)["errors"] == []
        plan = worker.cleanup_preview()
        assert len(plan["would_remove"]) == 2
        assert all(p["version"] == "1.0" for p in plan["would_remove"])
        assert len(worker.aptly.inventory("bookworm")) == 2
        assert len(worker.aptly.inventory("trixie")) == 2
        assert published.is_file()
        shutil.copyfile(binary(tmp_path, "2.0", "changed-content"), web / "current.deb")
        conflict = worker.run(force=True)
        assert len(conflict["errors"]) == 2
        assert all(
            task["status"] == "conflict" for task in conflict["status"]["tasks"] if task["error"]
        )
        assert len(worker.aptly.inventory("trixie")) == 2


def test_real_publish_failure_recovers_without_new_input(repository, tmp_path):
    worker, _ = repository
    worker.enqueue(binary(tmp_path, "1.0"), ["trixie"])
    original = worker.aptly.publish

    def fail(_):
        raise RuntimeError("test signing failure")

    worker.aptly.publish = fail
    first = worker.run(fetch=False)
    assert first["errors"] and status(worker.config.state_dir)["publications"]
    worker.aptly.publish = original
    second = worker.run(fetch=False)
    assert second["errors"] == []
    assert status(worker.config.state_dir)["publications"] == []
    assert len(worker.aptly.inventory("trixie")) == 1


def test_manual_source_bundle_import_and_publication(repository, tmp_path):
    worker, _ = repository
    dsc = source_package(tmp_path)
    worker.enqueue(dsc, ["bookworm", "trixie"])
    result = worker.run(fetch=False)
    assert result["errors"] == []
    assert any(a["action"] == "copied" for a in result["actions"])
    assert any(
        p.name == "source-demo" and p.architecture == "source"
        for p in worker.aptly.inventory("trixie")
    )
    assert (worker.config.publish_root / "dists/trixie/main/source/Sources").is_file()


def source_package(tmp_path, version="1.0"):
    source = tmp_path / f"source-demo-{version}"
    debian = source / "debian"
    debian.mkdir(parents=True)
    (debian / "source").mkdir()
    (debian / "source/format").write_text("3.0 (native)\n")
    (debian / "control").write_text(
        "Source: source-demo\nSection: misc\nPriority: optional\nMaintainer: Test <test@example.invalid>\nStandards-Version: 4.7.4\n\nPackage: source-demo\nArchitecture: all\nDescription: Source test\n"
    )
    (debian / "changelog").write_text(
        f"source-demo ({version}) unstable; urgency=low\n\n  * Test.\n\n -- Test <test@example.invalid>  Fri, 13 Nov 2026 12:00:00 +0000\n"
    )
    (debian / "rules").write_text("#!/usr/bin/make -f\n%:\n\tdh $@\n")
    (source / "README").write_text("source test\n")
    run("dpkg-source", "-b", str(source), cwd=tmp_path)
    return tmp_path / f"source-demo_{version}.dsc"


def test_standalone_upload_cli_publishes_deb_without_toml(repository, tmp_path, monkeypatch):
    from custodian import cli

    worker, _ = repository
    monkeypatch.setattr(cli, "DEFAULT_CONFIG", tmp_path / "absent.toml")
    result = cli.main(
        [
            "upload",
            "--repo",
            "trixie",
            "--aptly-config",
            str(worker.config.aptly_config),
            "--aptly-binary",
            worker.config.aptly_binary,
            "--state-dir",
            str(worker.config.state_dir),
            str(binary(tmp_path, "3.0")),
        ]
    )
    assert result == 0
    assert [p.version for p in worker.aptly.inventory("trixie")] == ["3.0"]
    assert not worker.aptly.inventory("bookworm")
    assert (worker.config.publish_root / "info/trixie.json").is_file()


def test_immediate_upload_of_source_bundle(repository, tmp_path):
    worker, _ = repository
    result = worker.upload([source_package(tmp_path)], ["bookworm", "trixie"])
    assert result["errors"] == []
    assert not result["status"]["publications"]
    assert any(p.architecture == "source" for p in worker.aptly.inventory("trixie"))


def test_actual_cleanup_publishes_and_reclaims_only_unreferenced_versions(repository, tmp_path):
    worker, _ = repository
    old = binary(tmp_path, "1.0")
    new = binary(tmp_path, "2.0")
    assert not worker.upload([old, new], ["trixie"])["errors"]
    # A snapshot keeps the old pool file reachable after removal from the local repo.
    run(
        worker.config.aptly_binary,
        f"-config={worker.config.aptly_config}",
        "snapshot",
        "create",
        "before-cleanup",
        "from",
        "repo",
        "trixie",
    )
    data = json.loads((worker.config.publish_root / "info/trixie.json").read_text())
    old_filename = next(p["Filename"] for p in data["main"]["amd64"] if p["Version"] == "1.0")
    old_public = worker.config.publish_root / old_filename
    assert old_public.exists()
    result = worker.cleanup()
    assert not result["errors"]
    assert [p.version for p in worker.aptly.inventory("trixie")] == ["2.0"]
    data = json.loads((worker.config.publish_root / "info/trixie.json").read_text())
    assert {p["Version"] for p in data["main"]["amd64"]} == {"2.0"}
    assert not old_public.exists()
    snapshot = run(
        worker.config.aptly_binary,
        f"-config={worker.config.aptly_config}",
        "snapshot",
        "search",
        "before-cleanup",
        "Name (= custodian-demo), Version (= 1.0)",
    )
    assert "1.0" in snapshot
    # Once the snapshot goes away the next cleanup can collect its pool object.
    run(
        worker.config.aptly_binary,
        f"-config={worker.config.aptly_config}",
        "snapshot",
        "drop",
        "before-cleanup",
    )
    assert not worker.cleanup()["errors"]
    remaining = list((worker.config.publish_root.parent / "pool").rglob("*.deb"))
    assert len(remaining) == 1


@pytest.mark.parametrize(
    "versions,kept",
    [
        (("0.9", "1.0", "1.0-0"), {"1.0", "1.0-0"}),
        (("0.9", "0.9-0", "1.0"), {"1.0"}),
    ],
)
def test_cleanup_preserves_debian_equivalent_versions_with_real_aptly(
    repository, tmp_path, versions, kept
):
    worker, _ = repository
    assert not worker.upload([binary(tmp_path, v) for v in versions], ["trixie"])["errors"]
    plan = worker.preview()
    assert {p["version"] for p in plan["would_remove"]} == set(versions) - kept
    assert not worker.cleanup()["errors"]
    assert {p.version for p in worker.aptly.inventory("trixie")} == kept


def test_cleanup_of_source_versions_updates_sources_and_cache(repository, tmp_path):
    worker, source = repository
    source["packages"] = ["source-demo"]
    assert not worker.upload([source_package(tmp_path, v) for v in ("1.0", "2.0")], ["trixie"])[
        "errors"
    ]
    assert len(list((worker.config.state_dir / "objects").iterdir())) == 2
    result = worker.cleanup()
    assert not result["errors"]
    assert [p.version for p in worker.aptly.inventory("trixie")] == ["2.0"]
    assert len(list((worker.config.state_dir / "objects").iterdir())) == 1
    sources = (worker.config.publish_root / "dists/trixie/main/source/Sources").read_text()
    assert "Version: 2.0" in sources and "Version: 1.0" not in sources


def test_health_after_real_download_publish_and_cleanup(repository, tmp_path):
    from custodian.health import check_health

    worker, source = repository
    web = tmp_path / "upstream"
    web.mkdir()
    shutil.copyfile(binary(tmp_path, "4.0"), web / "current.deb")
    with serve(web) as upstream:
        source["url"] = upstream + "/current.deb"
        assert not worker.run(cleanup=True)["errors"]
    with serve(worker.config.publish_root) as public:
        result = check_health(worker.config, public_url=public)
    assert result["healthy"], result
    assert result["checks"]["indexes"]["suites"] == ["bookworm", "trixie"]
    assert result["checks"]["http"]["files_checked"] > 4
    assert result["checks"]["queue"]["pending_targets"] == 0
