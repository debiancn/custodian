"""Recovery and dry-run guarantees for maintenance orchestration."""

import hashlib
import subprocess

import pytest

from custodian import cli, maintenance
from custodian.aptly import Package
from custodian.config import Config, load_config
from custodian.data_collector import ReleaseRepo
from custodian.downloads import Artifact, Candidate
from custodian.state import status


class FakeAptly:
    def __init__(self):
        self.packages = {"bookworm": [], "trixie": []}
        self.calls = []
        self.fail_publish = False
        self.fail_after_add = False

    def repositories(self):
        return list(self.packages)

    def inventory(self, repo):
        return list(self.packages[repo])

    def add(self, repo, path):
        self.calls.append(("add", repo))
        name, version, architecture = path.stem.rsplit("_", 2)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.packages[repo].append(
            Package(
                f"{name}_{version}_{architecture}",
                name,
                version,
                architecture,
                digest,
                path.name,
                path.stat().st_size,
            )
        )
        if self.fail_after_add:
            self.fail_after_add = False
            raise RuntimeError("interrupted after aptly commit")

    def copy(self, source, target, package):
        self.calls.append(("copy", source, target))
        self.packages[target].append(package)

    def publish(self, repo):
        self.calls.append(("publish", repo))
        if self.fail_publish:
            self.fail_publish = False
            raise RuntimeError("signing unavailable")

    def remove(self, repo, package):
        self.calls.append(("remove", repo, package.version))
        self.packages[repo] = [p for p in self.packages[repo] if p.identity != package.identity]

    def cleanup(self):
        self.calls.append(("cleanup",))
        return "removed unreferenced packages"

    def cleanup_preview(self):
        self.calls.append(("cleanup-dry-run",))
        return "would remove unreferenced packages"


@pytest.fixture
def worker(tmp_path, monkeypatch):
    source = {
        "name": "direct",
        "kind": "direct",
        "url": "https://example.invalid/demo.deb",
        "packages": ["demo"],
        "targets": ["bookworm", "trixie"],
        "keep_versions": 1,
        "check_interval": 86400,
    }
    config = Config(
        tmp_path / "state",
        "/usr/bin/aptly",
        tmp_path / "aptly.conf",
        tmp_path / "public",
        (source,),
    )
    adapter = FakeAptly()

    def published(_):
        result = {}
        for name, packages in adapter.packages.items():
            release = ReleaseRepo({"Components": "main", "Architectures": "amd64"})
            release.components = {
                "main": {
                    "amd64": [
                        {
                            "Package": p.name,
                            "Version": p.version,
                            "Architecture": p.architecture,
                            "SHA256": p.sha256,
                        }
                        for p in packages
                    ]
                }
            }
            result[name] = release
        return result

    monkeypatch.setattr(maintenance, "parse_debrepo", published)
    monkeypatch.setattr(maintenance, "update_metadata", lambda _: 0)
    return maintenance.Maintenance(config, adapter)


def enqueue(worker, tmp_path, *, version="1.0", content=b"package", targets=("bookworm", "trixie")):
    path = tmp_path / f"demo_{version}_amd64.deb"
    path.write_bytes(content)
    artifact = Artifact(
        path, "demo", version, "amd64", hashlib.sha256(content).hexdigest(), len(content)
    )
    with worker.locked() as state:
        return worker._enqueue(state, "direct", artifact, targets)


def test_plan_and_cleanup_are_non_mutating(worker):
    adapter = worker.aptly
    adapter.packages["trixie"] = [
        Package("old", "demo", "1:1.0", "amd64", "a" * 64, "a.deb", 1),
        Package("new", "demo", "1:2.0", "amd64", "b" * 64, "b.deb", 1),
    ]
    plan = worker.preview()
    assert [(p["repo"], p["version"]) for p in plan["would_remove"]] == [("trixie", "1:1.0")]
    assert not worker.config.state_dir.exists()
    assert worker.cleanup_preview()["dry_run"]
    assert adapter.calls == [("cleanup-dry-run",)]
    assert len(adapter.packages["trixie"]) == 2


def test_import_once_and_copy_between_repositories(worker, tmp_path):
    enqueue(worker, tmp_path)
    result = worker.run(fetch=False)
    assert result["errors"] == []
    assert worker.aptly.calls.count(("add", "bookworm")) == 1
    assert ("copy", "bookworm", "trixie") in worker.aptly.calls
    assert all(task["status"] == "complete" for task in result["status"]["tasks"])
    calls = list(worker.aptly.calls)
    assert worker.run(fetch=False)["errors"] == []
    assert worker.aptly.calls == calls


def test_identical_existing_content_is_skipped(worker, tmp_path):
    job = enqueue(worker, tmp_path, targets=("trixie",))
    path = tmp_path / "demo_1.0_amd64.deb"
    worker.aptly.packages["trixie"] = [
        Package(
            "existing", "demo", "1.0", "amd64", maintenance.digest(path), "odd-original-name.deb", 7
        )
    ]
    result = worker.run(fetch=False)
    assert result["errors"] == []
    assert {a["action"] for a in result["actions"]} == {"already-present", "published"}
    assert result["status"]["tasks"][0]["id"] == job


def test_conflicting_package_stays_available_for_review(worker, tmp_path):
    job = enqueue(worker, tmp_path, targets=("trixie",))
    worker.aptly.packages["trixie"] = [
        Package("existing", "demo", "1.0", "amd64", "0" * 64, "x.deb", 7)
    ]
    result = worker.run(fetch=False)
    assert result["errors"]
    assert result["status"]["tasks"][0]["status"] == "conflict"
    assert worker.aptly.calls == []
    assert (tmp_path / "demo_1.0_amd64.deb").exists()
    assert worker.run(fetch=False)["actions"] == []
    worker.retry(job)
    assert status(worker.config.state_dir)["tasks"][0]["status"] == "pending"


def test_publication_failure_retries_without_new_packages(worker, tmp_path):
    enqueue(worker, tmp_path, targets=("trixie",))
    worker.aptly.fail_publish = True
    first = worker.run(fetch=False)
    assert first["errors"]
    assert first["status"]["publications"]
    second = worker.run(fetch=False)
    assert second["errors"] == []
    assert second["status"]["publications"] == []
    assert worker.aptly.calls.count(("add", "trixie")) == 1
    assert worker.aptly.calls.count(("publish", "trixie")) == 2


def test_interrupted_import_reconciles_actual_aptly_state(worker, tmp_path):
    enqueue(worker, tmp_path, targets=("trixie",))
    worker.aptly.fail_after_add = True
    assert worker.run(fetch=False)["errors"]
    second = worker.run(fetch=False)
    assert second["errors"] == []
    assert second["status"]["tasks"][0]["status"] == "complete"
    assert worker.aptly.calls.count(("add", "trixie")) == 1


def test_modified_queue_file_is_not_imported(worker, tmp_path):
    enqueue(worker, tmp_path, targets=("trixie",))
    (tmp_path / "demo_1.0_amd64.deb").write_bytes(b"changed")
    result = worker.run(fetch=False)
    assert result["errors"]
    assert worker.aptly.calls == []


def test_due_source_downloads_once_for_multiple_targets(worker, tmp_path, monkeypatch):
    path = tmp_path / "demo_1.0_amd64.deb"
    path.write_bytes(b"new")
    artifact = Artifact(path, "demo", "1.0", "amd64", maintenance.digest(path), 3)
    candidate = Candidate(
        "demo", "1.0", "amd64", "https://example.invalid/demo.deb", artifact.sha256, 3
    )
    calls = []
    monkeypatch.setattr(maintenance.downloads, "discover", lambda _: [candidate])
    monkeypatch.setattr(
        maintenance.downloads, "download", lambda *_: calls.append("download") or artifact
    )
    assert worker.run()["errors"] == []
    assert calls == ["download"]
    assert worker.run()["errors"] == []
    assert calls == ["download"]
    assert worker.run(force=True)["errors"] == []
    assert calls == ["download"]


def test_fetch_does_not_publish_previous_work(worker, monkeypatch):
    with worker.locked() as state:
        state.dirty("trixie")
    monkeypatch.setattr(maintenance.downloads, "discover", lambda _: [])
    result = worker.run(imports=False, publish=False)
    assert result["errors"] == []
    assert worker.aptly.calls == []
    assert result["status"]["publications"]


def test_metadata_failure_remains_pending(worker, tmp_path, monkeypatch):
    enqueue(worker, tmp_path, targets=("trixie",))

    def fail(_):
        raise OSError("disk full")

    monkeypatch.setattr(maintenance, "update_metadata", fail)
    first = worker.run(fetch=False)
    assert first["status"]["metadata_pending"]
    monkeypatch.setattr(maintenance, "update_metadata", lambda _: 0)
    second = worker.run(fetch=False)
    assert second["errors"] == []
    assert not second["status"]["metadata_pending"]


def test_dsc_bundle_identity_includes_descriptor(tmp_path):
    payload = tmp_path / "demo.tar.xz"
    payload.write_bytes(b"source")
    dsc = tmp_path / "demo_1.0.dsc"
    text = f"Format: 3.0 (native)\nSource: demo\nVersion: 1.0\nArchitecture: any\nChecksums-Sha256:\n {maintenance.digest(payload)} 6 demo.tar.xz\n"
    dsc.write_text(text)
    first = maintenance._source_artifact(dsc)
    assert first.architecture == "source" and len(first.files) == 2
    dsc.write_text(text + "Build-Depends: make\n")
    assert maintenance._source_artifact(dsc).sha256 != first.sha256
    payload.write_bytes(b"broken")
    with pytest.raises(ValueError, match="checksum"):
        maintenance._source_artifact(dsc)


def test_config_and_status_do_not_create_state(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(
        'state_dir="state"\n[aptly]\npublish_root="public"\n[[sources]]\nname="direct"\nkind="direct"\nurl="https://example.invalid/demo.deb"\npackages=["demo"]\ntargets=["trixie"]\n'
    )
    parsed = load_config(config)
    assert parsed.state_dir == tmp_path / "state"
    assert not status(parsed.state_dir)["tasks"]
    assert not parsed.state_dir.exists()


@pytest.mark.parametrize(
    "change", ['kind="invalid"', "targets=[]", "keep_versions=0", 'flat="yes"']
)
def test_invalid_config_is_rejected(tmp_path, change):
    lines = [
        'state_dir="state"',
        "[[sources]]",
        'name="test"',
        'kind="direct"',
        'url="https://example.invalid/a.deb"',
        'packages=["demo"]',
        'targets=["trixie"]',
    ]
    key = change.split("=")[0]
    lines = [line for line in lines if not line.startswith(key + "=")] + [change]
    path = tmp_path / "config.toml"
    path.write_text("\n".join(lines))
    with pytest.raises(ValueError):
        load_config(path)


def test_cleanup_cli_selects_actual_or_preview(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "load_config", lambda _: None)

    class Worker:
        def __init__(self, _):
            pass

        def cleanup(self):
            calls.append("actual")
            return {}

        def cleanup_preview(self):
            calls.append("preview")
            return {}

    monkeypatch.setattr(cli, "Maintenance", Worker)
    assert cli.main(["cleanup"]) == 0
    assert cli.main(["cleanup", "--dry-run"]) == 0
    assert calls == ["actual", "preview"]


def test_completed_task_is_reopened_when_target_package_disappears(worker, tmp_path, monkeypatch):
    path = tmp_path / "demo_1.0_amd64.deb"
    path.write_bytes(b"new")
    artifact = Artifact(path, "demo", "1.0", "amd64", maintenance.digest(path), 3)
    candidate = Candidate(
        "demo", "1.0", "amd64", "https://example.invalid/demo.deb", artifact.sha256, 3
    )
    monkeypatch.setattr(maintenance.downloads, "discover", lambda _: [candidate])
    monkeypatch.setattr(maintenance.downloads, "download", lambda *_: artifact)
    assert worker.run()["errors"] == []
    worker.aptly.packages["trixie"].clear()
    second = worker.run(force=True)
    assert second["errors"] == []
    assert len(worker.aptly.packages["trixie"]) == 1
    assert worker.aptly.calls.count(("copy", "bookworm", "trixie")) == 2


def test_conflict_does_not_block_other_candidates(worker, tmp_path, monkeypatch):
    path = tmp_path / "other_2.0_amd64.deb"
    path.write_bytes(b"other")
    artifact = Artifact(path, "other", "2.0", "amd64", maintenance.digest(path), 5)
    candidates = [
        Candidate("demo", "1.0", "amd64", "https://example.invalid/demo.deb", "a" * 64, 1),
        Candidate("other", "2.0", "amd64", "https://example.invalid/other.deb", artifact.sha256, 5),
    ]
    worker.aptly.packages["bookworm"] = [Package("x", "demo", "1.0", "amd64", "b" * 64, "x.deb", 1)]
    monkeypatch.setattr(maintenance.downloads, "discover", lambda _: candidates)
    monkeypatch.setattr(maintenance.downloads, "download", lambda *_: artifact)
    result = worker.run()
    assert result["errors"]
    assert any(p.name == "other" for p in worker.aptly.packages["trixie"])
    assert result["status"]["source_errors"][0]["status"] == "conflict"


def test_source_publication_without_sources_stays_pending(worker, monkeypatch):
    worker.aptly.packages["trixie"] = [Package("source", "demo", "1.0", "source", "a" * 64, "", 0)]
    with worker.locked() as state:
        state.dirty("trixie")

    def absent(*_):
        raise ValueError("No source indexes")

    monkeypatch.setattr(maintenance, "parse_source_indexes", absent)
    result = worker.run(fetch=False, imports=False)
    assert result["errors"]
    assert result["status"]["publications"][0]["repo"] == "trixie"


def test_abandoned_partial_downloads_are_removed_without_touching_packages(worker):
    objects = worker.config.state_dir / "objects"
    cached = objects / "digest"
    cached.mkdir(parents=True)
    download = objects / ".download-interrupted.part"
    upload = cached / ".enqueue-interrupted.part"
    package = cached / "keep.deb"
    for path in (download, upload, package):
        path.write_bytes(b"keep unless temporary")
    with worker.locked():
        pass
    assert not download.exists() and not upload.exists()
    assert package.read_bytes() == b"keep unless temporary"


@pytest.fixture
def upload_deb(tmp_path):
    def build(version="1.0", payload="payload", directory=None):
        directory = directory or tmp_path
        tree = directory / "package"
        (tree / "DEBIAN").mkdir(parents=True, exist_ok=True)
        (tree / "DEBIAN/control").write_text(
            f"Package: demo\nVersion: {version}\nArchitecture: amd64\nMaintainer: Test <test@example.invalid>\nDescription: upload fixture\n"
        )
        (tree / "payload").write_text(payload)
        target = directory / f"demo_{version}_amd64.deb"
        subprocess.run(
            ["dpkg-deb", "--build", "--root-owner-group", str(tree), str(target)],
            check=True,
            capture_output=True,
        )
        return target

    return build


def test_upload_processes_only_submitted_jobs_and_repositories(worker, tmp_path, upload_deb):
    older = enqueue(worker, tmp_path, version="9.0", targets=("bookworm",))
    with worker.locked() as state:
        state.dirty("bookworm")
    result = worker.upload([upload_deb()], ["trixie"])
    assert result["errors"] == []
    assert worker.aptly.calls == [("add", "trixie"), ("publish", "trixie")]
    assert any(
        task["id"] == older and task["status"] == "pending" for task in result["status"]["tasks"]
    )
    assert [p["repo"] for p in result["status"]["publications"]] == ["bookworm"]


def test_upload_rechecks_duplicates_and_prior_conflicts(worker, upload_deb):
    path = upload_deb()
    worker.aptly.packages["trixie"] = [
        Package("existing", "demo", "1.0", "amd64", "0" * 64, "existing.deb", 1)
    ]
    assert worker.upload([path], ["trixie"])["errors"]
    assert worker.upload([path], ["trixie"])["errors"]
    assert worker.aptly.calls == []
    worker.aptly.packages["trixie"].clear()
    assert worker.upload([path], ["trixie"])["errors"] == []
    repeated = worker.upload([path], ["trixie"])
    assert repeated["errors"] == []
    assert repeated["actions"][0]["action"] == "already-present"
    assert worker.aptly.calls.count(("add", "trixie")) == 1


def test_upload_validates_every_file_before_enqueuing(worker, tmp_path, upload_deb):
    bad = tmp_path / "bad.deb"
    bad.write_bytes(b"not a deb")
    with pytest.raises(RuntimeError):
        worker.upload([upload_deb(), bad], ["trixie"])
    assert not status(worker.config.state_dir)["tasks"]
    assert worker.aptly.calls == []


def test_upload_rejects_conflicting_batch_before_import(worker, tmp_path, upload_deb):
    first = upload_deb(directory=tmp_path / "first")
    second = upload_deb(payload="different", directory=tmp_path / "second")
    with pytest.raises(maintenance.ConflictError):
        worker.upload([first, second], ["trixie"])
    assert not status(worker.config.state_dir)["tasks"]
    assert worker.aptly.calls == []


def test_upload_deduplicates_files_and_targets(worker, upload_deb):
    path = upload_deb()
    result = worker.upload([path, path], ["trixie", "trixie"])
    assert result["errors"] == []
    assert len(result["jobs"]) == 1
    assert worker.aptly.calls == [("add", "trixie"), ("publish", "trixie")]


def test_upload_can_retry_publication_directly(worker, upload_deb):
    path = upload_deb()
    worker.aptly.fail_publish = True
    first = worker.upload([path], ["trixie"])
    assert first["errors"] and first["status"]["publications"]
    second = worker.upload([path], ["trixie"])
    assert second["errors"] == []
    assert not second["status"]["publications"]
    assert worker.aptly.calls.count(("add", "trixie")) == 1


def test_upload_rejects_unknown_target_before_import(worker, upload_deb):
    with pytest.raises(ValueError, match="existing aptly repository"):
        worker.upload([upload_deb()], ["missing"])
    assert worker.aptly.calls == []


def test_upload_detects_input_changed_during_copy(worker, upload_deb, tmp_path, monkeypatch):
    path = upload_deb(directory=tmp_path / "first")
    different = upload_deb("2.0", directory=tmp_path / "second")
    copyfile = maintenance.shutil.copyfile
    monkeypatch.setattr(
        maintenance.shutil, "copyfile", lambda _, target: copyfile(different, target)
    )
    with pytest.raises(ValueError, match="changed while being copied"):
        worker.upload([path], ["trixie"])
    assert not status(worker.config.state_dir)["tasks"]
    assert worker.aptly.calls == []


def retention_packages(worker):
    old = Package("old", "demo", "1:1.0", "amd64", "a" * 64, "old.deb", 1)
    new = Package("new", "demo", "1:2.0", "amd64", "b" * 64, "new.deb", 1)
    worker.aptly.packages["trixie"] = [old, new]
    return old, new


def test_cleanup_removes_managed_old_versions_then_publishes_and_collects(worker):
    old, new = retention_packages(worker)
    unmanaged = Package("other", "unmanaged", "0.1", "amd64", "c" * 64, "other.deb", 1)
    worker.aptly.packages["trixie"].append(unmanaged)
    result = worker.cleanup()
    assert not result["errors"]
    assert [p["key"] for p in result["removed"]] == [old.key]
    assert worker.aptly.packages["trixie"] == [new, unmanaged]
    assert worker.aptly.calls == [
        ("remove", "trixie", old.version),
        ("publish", "trixie"),
        ("cleanup",),
    ]


def test_cleanup_keeps_all_records_of_the_newest_version(worker):
    _, new = retention_packages(worker)
    duplicate = Package("new-copy", "demo", new.version, "amd64", "c" * 64, "copy.deb", 1)
    worker.aptly.packages["trixie"].append(duplicate)
    assert len(worker.preview()["would_remove"]) == 1
    assert not worker.cleanup()["errors"]
    assert worker.aptly.packages["trixie"] == [new, duplicate]


def test_cleanup_publish_failure_preserves_files_and_recovers(worker):
    retention_packages(worker)
    worker.aptly.fail_publish = True
    result = worker.cleanup()
    assert result["errors"]
    assert ("cleanup",) not in worker.aptly.calls
    assert result["status"]["publications"]
    worker.aptly.calls.clear()
    assert not worker.cleanup()["errors"]
    assert worker.aptly.calls == [("publish", "trixie"), ("cleanup",)]


def test_cleanup_removal_interruption_recovers_publication_before_collection(worker, monkeypatch):
    retention_packages(worker)
    original = worker.aptly.remove

    def interrupted(repo, package):
        original(repo, package)
        raise RuntimeError("interrupted after removal")

    monkeypatch.setattr(worker.aptly, "remove", interrupted)
    assert worker.cleanup()["errors"]
    assert ("cleanup",) not in worker.aptly.calls
    monkeypatch.setattr(worker.aptly, "remove", original)
    assert not worker.cleanup()["errors"]
    assert worker.aptly.calls[-1] == ("cleanup",)


def test_cleanup_rejects_stale_published_index(worker, monkeypatch):
    old, new = retention_packages(worker)
    original = maintenance.parse_debrepo

    def stale(path):
        data = original(path)
        data["trixie"].components["main"]["amd64"].append(
            {
                "Package": old.name,
                "Version": old.version,
                "Architecture": old.architecture,
                "SHA256": old.sha256,
            }
        )
        return data

    monkeypatch.setattr(maintenance, "parse_debrepo", stale)
    result = worker.cleanup()
    assert result["errors"]
    assert result["status"]["publications"]
    assert worker.aptly.packages["trixie"] == [new]
    assert ("cleanup",) not in worker.aptly.calls


def test_cleanup_metadata_failure_prevents_collection(worker, monkeypatch):
    retention_packages(worker)

    def failure(_):
        raise OSError("disk full")

    monkeypatch.setattr(maintenance, "update_metadata", failure)
    result = worker.cleanup()
    assert result["errors"]
    assert result["status"]["metadata_pending"]
    assert ("cleanup",) not in worker.aptly.calls


def test_run_cleanup_follows_successful_maintenance(worker):
    retention_packages(worker)
    result = worker.run(fetch=False, cleanup=True)
    assert not result["errors"]
    assert worker.aptly.calls[-1] == ("cleanup",)


def test_run_does_not_cleanup_after_import_error(worker, tmp_path):
    retention_packages(worker)
    enqueue(worker, tmp_path, version="1:1.0", content=b"different")
    result = worker.run(fetch=False, cleanup=True)
    assert result["errors"]
    assert ("cleanup",) not in worker.aptly.calls
    assert not any(call[0] == "remove" for call in worker.aptly.calls)


def test_retention_preserves_debian_equivalent_latest_versions(worker):
    old, new = retention_packages(worker)
    equivalent = Package("equivalent", "demo", "1:2.0-0", "amd64", "c" * 64, "eq.deb", 1)
    worker.aptly.packages["trixie"].append(equivalent)
    assert [p["key"] for p in worker.preview()["would_remove"]] == [old.key]
    assert not worker.cleanup()["errors"]
    assert worker.aptly.packages["trixie"] == [new, equivalent]


def test_cleanup_reclaims_completed_cache_and_keeps_live_packages(worker, upload_deb):
    old = upload_deb("1.0")
    new = upload_deb("2.0")
    assert not worker.upload([old, new], ["trixie"])["errors"]
    old_cache = worker.config.state_dir / "objects" / maintenance.digest(old)
    new_cache = worker.config.state_dir / "objects" / maintenance.digest(new)
    assert str(old_cache) in worker.cleanup_preview()["would_remove_cached"]
    assert old_cache.exists() and new_cache.exists()
    result = worker.cleanup()
    assert not result["errors"]
    assert not old_cache.exists() and new_cache.exists()
    assert old.exists() and new.exists()
    assert any(action["action"] == "cache-removed" for action in result["actions"])


def test_cleanup_keeps_cache_referenced_by_pending_or_conflicting_jobs(worker, upload_deb):
    old = upload_deb("1.0")
    new = upload_deb("2.0")
    uploaded = worker.upload([old, new], ["trixie"])
    old_job = uploaded["jobs"][0]
    with worker.locked() as state:
        state.target(old_job, "trixie", "conflict", "needs review")
    assert not worker.cleanup()["errors"]
    assert (worker.config.state_dir / "objects" / maintenance.digest(old)).exists()


def test_cleanup_failure_keeps_old_cache_for_retry(worker, upload_deb):
    old = upload_deb("1.0")
    assert not worker.upload([old, upload_deb("2.0")], ["trixie"])["errors"]
    worker.aptly.fail_publish = True
    assert worker.cleanup()["errors"]
    assert (worker.config.state_dir / "objects" / maintenance.digest(old)).exists()
    assert not worker.cleanup()["errors"]
    assert not (worker.config.state_dir / "objects" / maintenance.digest(old)).exists()
