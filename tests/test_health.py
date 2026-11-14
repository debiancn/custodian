"""Read-only health reporting for state, storage and published repositories."""

import fcntl
import gzip
import hashlib
import json
import sqlite3
import threading
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from functools import partial
from http.client import IncompleteRead
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from custodian import cli, health
from custodian.config import Config
from custodian.maintenance import Maintenance
from custodian.state import State, health_state
from custodian.update_repo_metadata import update_metadata

NOW = 100_000.0


@dataclass
class Repository:
    config: Config
    binary: Path
    packages: Path
    release: Path

    @property
    def database(self):
        return self.config.state_dir / "state.sqlite3"

    def execute(self, query, parameters=()):
        with sqlite3.connect(self.database) as connection:
            connection.execute(query, parameters)

    def check(self, **kwargs):
        return health.check_health(self.config, now=NOW, **kwargs)


def checksum(content, name):
    return f" {hashlib.sha256(content).hexdigest()} {len(content)} {name}\n"


@pytest.fixture
def repository(tmp_path):
    root = tmp_path / "public"
    binary = root / "pool/main/d/demo/demo_1.0_amd64.deb"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"deb")
    package_data = (
        "Package: demo\nVersion: 1.0\nArchitecture: amd64\n"
        "Filename: pool/main/d/demo/demo_1.0_amd64.deb\nSize: 3\n"
        f"SHA256: {hashlib.sha256(binary.read_bytes()).hexdigest()}\n\n"
    ).encode()
    packages = root / "dists/trixie/main/binary-amd64/Packages"
    packages.parent.mkdir(parents=True)
    packages.write_bytes(package_data)
    packages.with_suffix(".gz").write_bytes(gzip.compress(package_data))
    contents = b"usr/bin/demo main/demo\n"
    contents_gz = packages.parents[1] / "Contents-amd64.gz"
    contents_gz.write_bytes(gzip.compress(contents))
    release = root / "dists/trixie/Release"
    release.write_text(
        "Origin: Test\nSuite: trixie\nCodename: trixie\n"
        "Architectures: amd64\nComponents: main\nSHA256:\n"
        + checksum(package_data, "main/binary-amd64/Packages")
        + checksum(packages.with_suffix(".gz").read_bytes(), "main/binary-amd64/Packages.gz")
        + checksum(contents, "main/Contents-amd64")
        + checksum(contents_gz.read_bytes(), "main/Contents-amd64.gz")
    )
    source = {
        "name": "demo",
        "kind": "direct",
        "url": "https://example.invalid/demo.deb",
        "targets": ["trixie"],
        "packages": ["demo"],
        "check_interval": 86400,
        "keep_versions": 1,
    }
    config = Config(
        tmp_path / "state",
        "/unused/aptly",
        tmp_path / "aptly.conf",
        root,
        (source,),
        {"min_free_bytes": 0, "min_free_percent": 0.001},
    )
    update_metadata(root)
    with_state = State(config.state_dir)
    with with_state.db:
        with_state.db.execute(
            "INSERT INTO maintenance_run VALUES (1,?,?,?,NULL)",
            (NOW - 60, NOW - 30, NOW - 30),
        )
    with_state.checked("demo", NOW - 30)
    with_state.close()
    return Repository(config, binary, packages, release)


def snapshot(root):
    return {
        str(path.relative_to(root)): (
            path.stat().st_mode,
            path.stat().st_ino,
            path.stat().st_size,
            path.stat().st_mtime_ns,
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None,
        )
        for path in [root, *root.rglob("*")]
    }


def assert_error(report, check):
    assert not report["healthy"]
    assert report["checks"][check]["status"] == "error"
    assert any(message.startswith(check + ":") for message in report["errors"])


def test_healthy_report_does_not_modify_files_or_database(repository):
    before = snapshot(repository.config.state_dir.parent)
    report = repository.check()
    assert report["healthy"], report
    assert report["checks"]["maintenance"]["age_seconds"] == 30
    assert report["checks"]["indexes"]["package_records"] == 1
    assert report["checks"]["indexes"]["release_checksums"] == 4
    assert report["checks"]["http"]["status"] == "skipped"
    assert snapshot(repository.config.state_dir.parent) == before


def test_missing_database_is_unhealthy_and_does_not_create_state(repository, tmp_path):
    config = replace(repository.config, state_dir=tmp_path / "missing")
    report = health.check_health(config, now=NOW)
    assert_error(report, "state")
    assert report["checks"]["indexes"]["status"] == "ok"
    assert not config.state_dir.exists()


def test_corrupt_database_does_not_hide_other_checks(repository):
    repository.database.write_bytes(b"not sqlite")
    before = snapshot(repository.config.state_dir)
    report = repository.check()
    assert_error(report, "state")
    assert report["checks"]["disk"]["status"] == "ok"
    assert report["checks"]["indexes"]["status"] == "ok"
    assert snapshot(repository.config.state_dir) == before


def test_legacy_database_is_read_without_migration(repository):
    repository.execute("DROP TABLE maintenance_run")
    repository.execute("ALTER TABLE targets DROP COLUMN since")
    repository.execute("ALTER TABLE publications DROP COLUMN since")
    before = snapshot(repository.config.state_dir)
    report = repository.check()
    assert_error(report, "maintenance")
    assert report["checks"]["state"]["status"] == "ok"
    assert snapshot(repository.config.state_dir) == before


@pytest.mark.parametrize("timestamp", [None, NOW - 3601, NOW + 1, -1])
def test_missing_stale_or_future_success_is_unhealthy(repository, timestamp):
    repository.execute("UPDATE maintenance_run SET last_success_at=?", (timestamp,))
    assert_error(repository.check(), "maintenance")


def test_last_run_failure_is_unhealthy_even_after_recent_success(repository):
    repository.execute("UPDATE maintenance_run SET error='publication failed'")
    report = repository.check()
    assert_error(report, "maintenance")
    assert any("publication failed" in message for message in report["errors"])


def test_success_age_at_threshold_is_healthy(repository):
    repository.execute("UPDATE maintenance_run SET last_success_at=?", (NOW - 3600,))
    assert repository.check()["healthy"]


@pytest.mark.parametrize(
    "since,unhealthy",
    [(NOW - 1, False), (NOW - 3600, False), (NOW - 3601, True), (None, True), (NOW + 1, True)],
)
def test_pending_age_and_unknown_age(repository, since, unhealthy):
    repository.execute(
        "INSERT INTO targets(job,repo,status,since) VALUES ('job','trixie','pending',?)", (since,)
    )
    report = repository.check()
    if unhealthy:
        assert_error(report, "queue")
    else:
        assert report["healthy"], report
    assert report["checks"]["queue"]["pending_targets"] == 1


def test_pending_count_uses_target_count(repository):
    repository.execute(
        "INSERT INTO targets(job,repo,status,since) VALUES ('job','trixie','pending',?)", (NOW - 1,)
    )
    repository.config.health["max_pending_tasks"] = 0
    assert_error(repository.check(), "queue")


def test_conflict_is_immediately_unhealthy(repository):
    repository.execute(
        "INSERT INTO targets(job,repo,status,error,since) VALUES ('job','trixie','conflict','different package',?)",
        (NOW - 1,),
    )
    assert_error(repository.check(), "queue")


@pytest.mark.parametrize(
    "error,since", [("signing failed", NOW - 1), (None, NOW - 3601), (None, None), (None, NOW + 1)]
)
def test_failed_stale_or_unknown_publication(repository, error, since):
    repository.execute("INSERT INTO publications VALUES ('trixie',?,?)", (error, since))
    assert_error(repository.check(), "publication")


def test_recent_publication_is_allowed(repository):
    repository.execute("INSERT INTO publications VALUES ('trixie',NULL,?)", (NOW - 1,))
    assert repository.check()["healthy"]


def test_metadata_retry_is_unhealthy(repository):
    repository.execute("INSERT INTO flags VALUES ('metadata','pending')")
    assert_error(repository.check(), "publication")


def test_source_error_and_stale_check_are_reported(repository):
    repository.execute("UPDATE checks SET checked_at=?", (NOW - 90001,))
    repository.execute(
        "INSERT INTO flags VALUES ('source:demo:_index',?)",
        (json.dumps({"error": "upstream signature invalid"}),),
    )
    report = repository.check()
    assert_error(report, "sources")
    assert any("signature invalid" in message for message in report["errors"])
    assert any("not been checked" in message for message in report["errors"])


@pytest.mark.parametrize(
    "free,minimum,percent,unhealthy",
    [
        (100, 100, 10, False),
        (99, 100, 1, True),
        (99, 0, 10, True),
    ],
)
def test_disk_thresholds(repository, monkeypatch, free, minimum, percent, unhealthy):
    monkeypatch.setattr(
        health.shutil, "disk_usage", lambda _: SimpleNamespace(total=1000, free=free)
    )
    repository.config.health.update(min_free_bytes=minimum, min_free_percent=percent)
    report = repository.check()
    if unhealthy:
        assert_error(report, "disk")
    else:
        assert report["healthy"], report
    assert len(report["checks"]["disk"]["filesystems"]) == 2


def test_missing_package_is_unhealthy(repository):
    repository.binary.unlink()
    assert_error(repository.check(), "indexes")


def test_wrong_package_size_is_unhealthy(repository):
    repository.binary.write_bytes(b"truncated")
    assert_error(repository.check(), "indexes")


def test_stale_search_json_is_unhealthy(repository):
    (repository.config.publish_root / "info/trixie.json").write_text("{}")
    assert_error(repository.check(), "indexes")


def test_tampered_compressed_index_is_unhealthy(repository):
    repository.packages.with_suffix(".gz").write_bytes(gzip.compress(b"different"))
    assert_error(repository.check(), "indexes")


def test_missing_logical_contents_with_compressed_representation_is_healthy(repository):
    assert not (repository.release.parent / "main/Contents-amd64").exists()
    assert repository.check()["healthy"]


def test_missing_both_contents_representations_is_unhealthy(repository):
    (repository.release.parent / "main/Contents-amd64.gz").unlink()
    assert_error(repository.check(), "indexes")


@contextmanager
def serve(directory, *, broken=None):
    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            if broken is not None and self.path == "/info/trixie.json":
                if broken == "missing":
                    self.send_error(404)
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"{}")
                return
            super().do_GET()

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(directory)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_public_http_matches_local_indexes(repository):
    with serve(repository.config.publish_root) as url:
        report = repository.check(public_url=url)
    assert report["healthy"], report
    assert report["checks"]["http"]["status"] == "ok"
    assert report["checks"]["http"]["files_checked"] >= 4


@pytest.mark.parametrize("broken", ["missing", "different"])
def test_public_http_failure_or_stale_content_is_unhealthy(repository, broken):
    with serve(repository.config.publish_root, broken=broken) as url:
        assert_error(repository.check(public_url=url), "http")


def test_public_http_timeout_is_unhealthy(repository, monkeypatch):
    class Opener:
        def open(self, *args, **kwargs):
            raise TimeoutError("timed out")

    monkeypatch.setattr(health, "build_opener", lambda *_: Opener())
    assert_error(repository.check(public_url="https://example.invalid"), "http")


def test_cli_returns_success_or_failure_and_prints_json(repository, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda _: repository.config)
    monkeypatch.setattr(health.time, "time", lambda: NOW)
    assert cli.main(["health"]) == 0
    assert json.loads(capsys.readouterr().out)["healthy"]
    repository.binary.unlink()
    assert cli.main(["health"]) == 1
    assert not json.loads(capsys.readouterr().out)["healthy"]


def test_active_maintenance_defers_indexes_but_not_known_failures(repository):
    lock_path = repository.config.state_dir / "maintenance.lock"
    with lock_path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        report = repository.check()
        assert not report["healthy"], report
        assert report["checks"]["indexes"]["status"] == "deferred"
        repository.execute(
            "INSERT INTO targets(job,repo,status,since) VALUES ('job','trixie','conflict',?)",
            (NOW,),
        )
        assert_error(repository.check(), "queue")


def test_repeated_pending_and_publication_failures_keep_original_age(repository, monkeypatch):
    state = State(repository.config.state_dir)
    monkeypatch.setattr("custodian.state.time.time", lambda: NOW - 100)
    state.enqueue("job", "manual", {}, ["trixie"])
    state.dirty("trixie")
    monkeypatch.setattr("custodian.state.time.time", lambda: NOW - 10)
    state.target("job", "trixie", "pending", "retry failed")
    state.dirty("trixie", "still failed")
    state.close()
    snapshot = health_state(repository.config.state_dir)
    assert snapshot["tasks"][0]["since"] == NOW - 100
    assert snapshot["publications"][0]["since"] == NOW - 100


def test_reopened_completed_target_gets_new_pending_age(repository, monkeypatch):
    state = State(repository.config.state_dir)
    monkeypatch.setattr("custodian.state.time.time", lambda: NOW - 100)
    state.enqueue("job", "manual", {}, ["trixie"])
    state.target("job", "trixie", "complete")
    monkeypatch.setattr("custodian.state.time.time", lambda: NOW - 10)
    state.enqueue("job", "manual", {}, ["trixie"], reopen=["trixie"])
    state.close()
    assert health_state(repository.config.state_dir)["tasks"][0]["since"] == NOW - 10


def test_interrupted_run_is_unhealthy_without_active_lock(repository):
    repository.execute("UPDATE maintenance_run SET finished_at=NULL")
    assert_error(repository.check(), "maintenance")


def test_invalid_compressed_contents_is_unhealthy(repository):
    (repository.release.parent / "main/Contents-amd64.gz").write_bytes(b"not gzip")
    assert_error(repository.check(), "indexes")


def test_http_incomplete_read_is_reported_as_unhealthy(repository, monkeypatch):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, _):
            raise IncompleteRead(b"truncated", 20)

    class Opener:
        def open(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(health, "build_opener", lambda *_: Opener())
    assert_error(repository.check(public_url="https://example.invalid"), "http")


@pytest.mark.parametrize(
    "options",
    [
        {"fetch": False},
        {"imports": False},
        {"publish": False},
    ],
)
def test_partial_runs_do_not_refresh_success_heartbeat(repository, monkeypatch, options):
    before = health_state(repository.config.state_dir)["run"]
    worker = Maintenance(repository.config)
    monkeypatch.setattr(worker, "_run", lambda *args, **kwargs: {"errors": []})
    monkeypatch.setattr("custodian.state.time.time", lambda: NOW)
    worker.run(**options)
    assert health_state(repository.config.state_dir)["run"] == before


def test_full_run_updates_success_and_failed_run_preserves_previous_success(
    repository, monkeypatch
):
    worker = Maintenance(repository.config)
    monkeypatch.setattr(worker, "_run", lambda *args, **kwargs: {"errors": []})
    monkeypatch.setattr("custodian.state.time.time", lambda: NOW)
    worker.run()
    recorded = health_state(repository.config.state_dir)["run"]
    assert recorded["last_success_at"] == NOW and recorded["error"] is None
    monkeypatch.setattr("custodian.state.time.time", lambda: NOW + 1)
    monkeypatch.setattr(worker, "_run", lambda *args, **kwargs: {"errors": ["download failed"]})
    worker.run()
    recorded = health_state(repository.config.state_dir)["run"]
    assert recorded["last_success_at"] == NOW
    assert recorded["finished_at"] == NOW + 1
    assert recorded["error"] == "download failed"


def test_failed_full_run_exception_is_recorded(repository, monkeypatch):
    worker = Maintenance(repository.config)

    def failure(*args, **kwargs):
        raise ValueError("invalid repository")

    monkeypatch.setattr(worker, "_run", failure)
    monkeypatch.setattr("custodian.state.time.time", lambda: NOW)
    with pytest.raises(ValueError, match="invalid repository"):
        worker.run()
    recorded = health_state(repository.config.state_dir)["run"]
    assert recorded["last_success_at"] == NOW - 30
    assert recorded["error"] == "invalid repository"


def test_state_upgrade_preserves_existing_pending_work(repository):
    with closing(State(repository.config.state_dir)) as state:
        state.enqueue("legacy", "demo", {"sha256": "a" * 64}, ["trixie"])
    repository.execute("ALTER TABLE targets DROP COLUMN since")
    repository.execute("ALTER TABLE publications DROP COLUMN since")
    repository.execute("DROP TABLE maintenance_run")
    with closing(State(repository.config.state_dir)) as state:
        assert state.pending()[0]["id"] == "legacy"
        assert (
            state.db.execute("SELECT since FROM targets WHERE job='legacy'").fetchone()[0] is None
        )
        state.run_started()
        state.run_finished([])
    assert health_state(repository.config.state_dir)["run"]["last_success_at"] is not None


def test_release_requires_checksums_for_every_package_index(repository):
    lines = repository.release.read_text().splitlines()
    repository.release.write_text(
        "\n".join(line for line in lines if "/Packages" not in line) + "\n"
    )
    update_metadata(repository.config.publish_root)
    assert_error(repository.check(), "indexes")


def test_inrelease_must_match_release(repository):
    signed = repository.release.parent / "InRelease"
    signed.write_bytes(
        b"-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA256\n\n"
        + repository.release.read_bytes()
        + b"-----BEGIN PGP SIGNATURE-----\nfixture\n-----END PGP SIGNATURE-----\n"
    )
    assert repository.check()["healthy"]
    signed.write_bytes(signed.read_bytes().replace(b"Origin: Test", b"Origin: Stale"))
    assert_error(repository.check(), "indexes")


def test_publication_start_during_http_is_reported_as_incomplete(repository, monkeypatch):
    def changed(*_):
        raise ValueError("publication changed")

    monkeypatch.setattr(health, "_http_check", changed)
    monkeypatch.setattr(health, "_busy", lambda *_: True)
    result = repository.check(public_url="https://example.invalid")
    assert not result["healthy"] and not result["complete"]
    assert result["checks"]["http"]["status"] == "deferred"


@pytest.mark.parametrize(
    "settings",
    [
        {"max_run_age": 0},
        {"max_pending_tasks": -1},
        {"min_free_percent": 101},
        {"min_free_percent": float("nan")},
        {"http_timeout": 0},
        {"misspelled_threshold": 1},
    ],
)
def test_invalid_health_thresholds_are_rejected(settings):
    from custodian.config import health_settings

    with pytest.raises(ValueError):
        health_settings(settings)
