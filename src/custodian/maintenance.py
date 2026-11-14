"""Verified imports, recoverable publication and version retention."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

from debian.deb822 import Dsc
from debian.debian_support import Version

from . import downloads
from .aptly import Aptly, source_fingerprint
from .data_collector import parse_debrepo, parse_source_indexes
from .state import State, status
from .update_repo_metadata import update_metadata


class ConflictError(RuntimeError):
    pass


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def artifact_record(artifact):
    record = asdict(artifact)
    record["path"] = str(artifact.path)
    record["files"] = [str(path) for path in artifact.files]
    return record


def _source_artifact(path):
    path = Path(path).resolve()
    with path.open(encoding="utf-8") as stream:
        fields = Dsc(stream)
    if not fields.get("Source") or not fields.get("Version") or not fields.get("Checksums-Sha256"):
        raise ValueError("Source upload requires Source, Version and Checksums-Sha256")
    files = [path]
    identities = [(path.name, path.stat().st_size, digest(path))]
    for entry in fields["Checksums-Sha256"]:
        name = entry["name"]
        if Path(name).name != name or name in (".", ".."):
            raise ValueError(f"Invalid source filename: {name}")
        payload = path.parent / name
        if payload.resolve().parent != path.parent:
            raise ValueError(f"Source file escapes upload directory: {name}")
        if payload.stat().st_size != int(entry["size"]) or digest(payload) != entry["sha256"]:
            raise ValueError(f"Source checksum mismatch: {payload}")
        files.append(payload)
        identities.append((name, payload.stat().st_size, entry["sha256"]))
    return downloads.Artifact(
        path,
        fields["Source"],
        fields["Version"],
        "source",
        source_fingerprint(identities),
        sum(p.stat().st_size for p in files),
        tuple(files),
    )


def _validate_record(record):
    if record["architecture"] == "source":
        actual = _source_artifact(record["path"])
        if actual.sha256 != record["sha256"]:
            raise ValueError("Queued source upload changed after validation")
    elif digest(record["path"]) != record["sha256"]:
        raise ValueError("Queued package changed after validation")


class Maintenance:
    def __init__(self, config, aptly=None):
        self.config = config
        self.aptly = aptly or Aptly(config.aptly_binary, config.aptly_config)

    @contextmanager
    def locked(self):
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        with (self.config.state_dir / "maintenance.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError("Another maintenance command is already running") from error
            objects = self.config.state_dir / "objects"
            if objects.exists():
                abandoned = list(objects.glob(".download-*.part")) + list(
                    objects.glob("*/.enqueue-*.part")
                )
                for temporary in abandoned:
                    if temporary.is_file() or temporary.is_symlink():
                        temporary.unlink()
            state = State(self.config.state_dir)
            try:
                yield state
            finally:
                state.close()

    def inventories(self):
        return {repo: self.aptly.inventory(repo) for repo in self.aptly.repositories()}

    def _retention_plan(self, inventory):
        policy = {}
        for source in self.config.sources:
            for repo in source["targets"]:
                if repo not in inventory:
                    raise ValueError(f"Target repository does not exist: {repo}")
                for name in source["packages"]:
                    key = (repo, name)
                    previous = policy.setdefault(key, source["keep_versions"])
                    if previous != source["keep_versions"]:
                        raise ValueError(f"Conflicting retention rules for {repo}/{name}")
        removals = []
        for (repo, name), keep in sorted(policy.items()):
            arches = {package.architecture for package in inventory[repo] if package.name == name}
            for arch in sorted(arches):
                packages = sorted(
                    (p for p in inventory[repo] if p.name == name and p.architecture == arch),
                    key=lambda p: Version(p.version),
                    reverse=True,
                )
                kept_versions = []
                for package in packages:
                    version = Version(package.version)
                    if version not in kept_versions and len(kept_versions) < keep:
                        kept_versions.append(version)
                for package in packages:
                    if Version(package.version) in kept_versions:
                        continue
                    removals.append(
                        {
                            "repo": repo,
                            "key": package.key,
                            "name": package.name,
                            "version": package.version,
                            "architecture": arch,
                        }
                    )
        return removals

    def preview(self, check_upstream=False):
        inventory = self.inventories()
        removals = self._retention_plan(inventory)
        result = {
            "dry_run": True,
            "repositories": {
                name: [asdict(p) for p in packages] for name, packages in inventory.items()
            },
            "would_remove": removals,
            "state": status(self.config.state_dir),
        }
        if check_upstream:
            result["upstream"] = {
                source["name"]: [asdict(c) for c in downloads.discover(source)]
                for source in self.config.sources
            }
        return result

    def cleanup_preview(self):
        result = self.preview()
        result["unreferenced_preview"] = self.aptly.cleanup_preview()
        database = self.config.state_dir / "state.sqlite3"
        result["would_remove_cached"] = []
        if database.exists():
            removed = {(p["repo"], p["key"]) for p in result["would_remove"]}
            remaining = {
                repo: [p for p in packages if (repo, p.key) not in removed]
                for repo, packages in self.inventories().items()
            }
            connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
            try:
                result["would_remove_cached"] = [
                    str(path) for path in self._cache_candidates(connection, remaining)
                ]
            finally:
                connection.close()
        return result

    def _cache_candidates(self, connection, inventory):
        records = [
            (json.loads(row[0]), bool(row[1]))
            for row in connection.execute(
                "SELECT artifact, EXISTS (SELECT 1 FROM targets "
                "WHERE targets.job=jobs.id AND targets.status!='complete') FROM jobs"
            )
        ]
        protected = {record["sha256"] for record, active in records if active}
        protected.update(p.sha256 for packages in inventory.values() for p in packages)
        objects = self.config.state_dir / "objects"
        candidates = set()
        for record, _ in records:
            digest = record["sha256"]
            if digest in protected or not re.fullmatch(r"[0-9a-f]{64}", digest):
                continue
            directory = objects / digest
            if Path(record["path"]).parent != directory or not directory.exists():
                continue
            if directory.is_symlink() or directory.resolve().parent != objects.resolve():
                raise ValueError(f"Unexpected cache directory: {directory}")
            candidates.add(directory)
        return sorted(candidates)

    def cleanup(self):
        with self.locked() as state:
            return self._cleanup(state)

    def _cleanup(self, state):
        actions, errors = self._publish(state)
        removed = []
        if errors:
            return {"actions": actions, "removed": removed, "errors": errors}
        inventory = self.inventories()
        plan = self._retention_plan(inventory)
        for item in plan:
            repo = item["repo"]
            package = next((p for p in inventory[repo] if p.key == item["key"]), None)
            if package is None:
                continue
            matches = {
                p.key
                for p in inventory[repo]
                if p.name == package.name
                and p.architecture == package.architecture
                and Version(p.version) == Version(package.version)
            }
            try:
                # A failed removal may have committed; publish intent survives the process.
                state.dirty(repo)
                self.aptly.remove(repo, package)
                current = self.aptly.inventory(repo)
                expected = {p.key for p in inventory[repo]} - matches
                if {p.key for p in current} != expected:
                    raise RuntimeError("Repository changed unexpectedly during removal")
                inventory[repo] = current
                removed.extend(p for p in plan if p["repo"] == repo and p["key"] in matches)
                actions.append({"repo": repo, "action": "removed", "package": item})
            except (OSError, ValueError, RuntimeError) as error:
                errors.append(f"{repo}: {error}")
                break
        more, failures = self._publish(state)
        actions.extend(more)
        errors.extend(failures)
        if not errors:
            try:
                # Only collect after updated indexes and search metadata have been checked.
                output = self.aptly.cleanup()
                actions.append({"action": "garbage-collected", "output": output})
                for directory in self._cache_candidates(state.db, self.inventories()):
                    size = sum(
                        path.stat().st_size for path in directory.rglob("*") if path.is_file()
                    )
                    shutil.rmtree(directory)
                    actions.append(
                        {"action": "cache-removed", "path": str(directory), "bytes": size}
                    )
            except (OSError, ValueError, RuntimeError) as error:
                errors.append(f"cleanup: {error}")
        return {
            "dry_run": False,
            "actions": actions,
            "removed": removed,
            "errors": errors,
            "status": status(self.config.state_dir),
        }

    def _enqueue(self, state, source, artifact, targets, inventory=None):
        record = artifact_record(artifact)
        key = hashlib.sha256(
            json.dumps([source, record["sha256"], sorted(targets)]).encode()
        ).hexdigest()
        identity = (artifact.name, artifact.version, artifact.architecture)
        reopen = [
            repo
            for repo in targets
            if inventory is not None
            and not any(
                package.identity == identity and package.sha256 == artifact.sha256
                for package in inventory[repo]
            )
        ]
        state.enqueue(key, source, record, targets, reopen)
        return key

    def _store_artifact(self, artifact):
        expected = (artifact.name, artifact.version, artifact.architecture, artifact.sha256)
        destination = self.config.state_dir / "objects" / artifact.sha256
        if artifact.architecture == "source":
            destination.mkdir(parents=True, exist_ok=True)
            for file in artifact.files:
                target = destination / file.name
                if target.exists():
                    if digest(target) != digest(file):
                        raise ValueError(f"Stored source file differs: {target}")
                else:
                    with tempfile.NamedTemporaryFile(
                        dir=destination, prefix=".enqueue-", suffix=".part", delete=False
                    ) as stream:
                        temporary = Path(stream.name)
                    try:
                        shutil.copyfile(file, temporary)
                        os.chmod(temporary, 0o644)
                        temporary.replace(target)
                    finally:
                        temporary.unlink(missing_ok=True)
            artifact = _source_artifact(destination / artifact.path.name)
        else:
            # Reuse the same validation and atomic content-addressed storage as downloads.
            destination.mkdir(parents=True, exist_ok=True)
            target = destination / f"{artifact.name}_{artifact.version}_{artifact.architecture}.deb"
            if target.exists() and digest(target) != artifact.sha256:
                raise ValueError(f"Stored package differs: {target}")
            if not target.exists():
                with tempfile.NamedTemporaryFile(
                    dir=destination, prefix=".enqueue-", suffix=".part", delete=False
                ) as stream:
                    temporary = Path(stream.name)
                try:
                    shutil.copyfile(artifact.path, temporary)
                    os.chmod(temporary, 0o644)
                    temporary.replace(target)
                finally:
                    temporary.unlink(missing_ok=True)
            artifact = downloads.inspect_package(target)
        if (artifact.name, artifact.version, artifact.architecture, artifact.sha256) != expected:
            raise ValueError("Upload changed while being copied")
        return artifact

    @staticmethod
    def _inspect_upload(path):
        path = Path(path)
        if path.suffix == ".dsc":
            return _source_artifact(path)
        return downloads.inspect_package(path)

    @staticmethod
    def _upload_targets(targets, inventory):
        targets = list(dict.fromkeys(targets))
        if not targets or not set(targets).issubset(inventory):
            raise ValueError("Every upload target must be an existing aptly repository")
        return targets

    def enqueue(self, path, targets):
        with self.locked() as state:
            inventory = self.inventories()
            targets = self._upload_targets(targets, inventory)
            artifact = self._store_artifact(self._inspect_upload(path))
            return self._enqueue(state, "manual", artifact, targets, inventory)

    def upload(self, paths, targets):
        """Validate a batch and immediately import/publish only its jobs and targets."""
        if not paths:
            raise ValueError("Upload requires at least one deb or dsc file")
        with self.locked() as state:
            inventory = self.inventories()
            targets = self._upload_targets(targets, inventory)
            artifacts = [self._inspect_upload(path) for path in paths]
            identities = {}
            for artifact in artifacts:
                identity = (artifact.name, artifact.version, artifact.architecture)
                previous = identities.setdefault(identity, artifact.sha256)
                if previous != artifact.sha256:
                    raise ConflictError(f"Upload batch contains conflicting content: {identity}")
            artifacts = [self._store_artifact(artifact) for artifact in artifacts]
            jobs = []
            for artifact in artifacts:
                job = self._enqueue(state, "manual", artifact, targets, inventory)
                if job not in jobs:
                    jobs.append(job)
                # Repeated explicit uploads recheck prior conflicts and completed tasks.
                for repo in targets:
                    state.target(job, repo, "pending")
            actions, errors = self._import(state, inventory, job_ids=jobs, repos=targets)
            more, failures = self._publish(state, repos=targets)
            actions.extend(more)
            errors.extend(failures)
            return {
                "jobs": jobs,
                "actions": actions,
                "errors": errors,
                "status": status(self.config.state_dir),
            }

    def _fetch(self, state, inventory, force=False):
        actions, errors = [], []
        for source in self.config.sources:
            last = state.last_check(source["name"])
            if not force and last is not None and time.time() - last < source["check_interval"]:
                continue
            index_flag = f"source:{source['name']}:_index"
            try:
                candidates = downloads.discover(source)
                state.clear_flag(index_flag)
            except (OSError, ValueError, RuntimeError) as error:
                message = f"{source['name']}: {error}"
                state.flag(
                    index_flag,
                    json.dumps({"source": source["name"], "status": "error", "error": str(error)}),
                )
                errors.append(message)
                continue
            transient_failure = False
            for candidate in candidates:
                flag = f"source:{source['name']}:{candidate.name}"
                try:
                    identity = (candidate.name, candidate.version, candidate.architecture)
                    existing = [
                        p
                        for repo in source["targets"]
                        for p in inventory[repo]
                        if p.identity == identity
                    ]
                    if candidate.sha256 and any(p.sha256 != candidate.sha256 for p in existing):
                        raise ConflictError(
                            f"Upstream content conflicts with stored package: {identity}"
                        )
                    if candidate.sha256 and all(
                        any(
                            p.identity == identity and p.sha256 == candidate.sha256
                            for p in inventory[repo]
                        )
                        for repo in source["targets"]
                    ):
                        state.clear_flag(flag)
                        actions.append(
                            {
                                "source": source["name"],
                                "package": candidate.name,
                                "action": "unchanged",
                            }
                        )
                        continue
                    artifact = downloads.download(candidate, self.config.state_dir / "objects")
                    job = self._enqueue(
                        state, source["name"], artifact, source["targets"], inventory
                    )
                    state.clear_flag(flag)
                    actions.append(
                        {
                            "source": source["name"],
                            "package": candidate.name,
                            "action": "queued",
                            "job": job,
                        }
                    )
                except (OSError, ValueError, RuntimeError) as error:
                    state.flag(
                        flag,
                        json.dumps(
                            {
                                "source": source["name"],
                                "package": candidate.name,
                                "version": candidate.version,
                                "status": "conflict"
                                if isinstance(error, ConflictError)
                                else "error",
                                "error": str(error),
                            }
                        ),
                    )
                    transient_failure |= not isinstance(error, ConflictError)
                    errors.append(f"{source['name']}/{candidate.name}: {error}")
            if not transient_failure:
                state.checked(source["name"], time.time())
        return actions, errors

    def _import(self, state, inventory, *, job_ids=None, repos=None):
        actions = []
        errors = []
        for job in state.pending():
            if job_ids is not None and job["id"] not in job_ids:
                continue
            if repos is not None and job["repo"] not in repos:
                continue
            record = json.loads(job["artifact"])
            repo = job["repo"]
            identity = (record["name"], record["version"], record["architecture"])
            try:
                _validate_record(record)
                if repo not in inventory:
                    raise ValueError(f"Target repository does not exist: {repo}")
                matches = [p for p in inventory[repo] if p.identity == identity]
                if matches:
                    if not record["sha256"] or any(p.sha256 != record["sha256"] for p in matches):
                        raise ConflictError(
                            f"Same package identity has different content: {identity}"
                        )
                    state.dirty(repo)
                    action = "already-present"
                else:
                    reusable = [
                        (name, p)
                        for name, packages in inventory.items()
                        for p in packages
                        if p.identity == identity and p.sha256 == record["sha256"]
                    ]
                    # Persist the intent before any aptly mutation; a crash leaves retryable publication.
                    state.dirty(repo)
                    if reusable:
                        source_repo, package = reusable[0]
                        self.aptly.copy(source_repo, repo, package)
                        action = "copied"
                    else:
                        self.aptly.add(repo, Path(record["path"]))
                        action = "imported"
                    inventory[repo] = self.aptly.inventory(repo)
                    if not any(
                        p.identity == identity and p.sha256 == record["sha256"]
                        for p in inventory[repo]
                    ):
                        raise RuntimeError("aptly did not retain the expected package content")
                state.target(job["id"], repo, "complete")
                actions.append({"job": job["id"], "repo": repo, "action": action})
            except ConflictError as error:
                state.target(job["id"], repo, "conflict", str(error))
                errors.append(f"{repo}: {error}")
            except (OSError, ValueError, RuntimeError) as error:
                state.target(job["id"], repo, "pending", str(error))
                errors.append(f"{repo}: {error}")
        return actions, errors

    def _publish(self, state, *, repos=None):
        actions, errors = [], []
        for repo in state.publications():
            if repos is not None and repo not in repos:
                continue
            try:
                state.flag("metadata", "pending")
                self.aptly.publish(repo)
                published = parse_debrepo(self.config.publish_root)
                if repo not in published:
                    raise ValueError(f"Published suite missing: {repo}")
                available = {
                    (p["Package"], p["Version"], p["Architecture"], p.get("SHA256", ""))
                    for packages in published[repo].components.values()
                    for records in packages.values()
                    for p in records
                }
                source_available = None
                packages = self.aptly.inventory(repo)
                expected = {(*p.identity, p.sha256) for p in packages if p.architecture != "source"}
                if available != expected:
                    raise ValueError(f"Published binary index differs from repository: {repo}")
                for package in packages:
                    if package.architecture == "source":
                        if source_available is None:
                            source_available = set()
                            for record in parse_source_indexes(self.config.publish_root, repo):
                                files = [
                                    (item["name"], int(item["size"]), item["sha256"])
                                    for item in record.get("Checksums-Sha256", [])
                                ]
                                source_available.add(
                                    (
                                        record["Package"],
                                        record["Version"],
                                        source_fingerprint(files),
                                    )
                                )
                        present = (
                            package.name,
                            package.version,
                            package.sha256,
                        ) in source_available
                    else:
                        present = (*package.identity, package.sha256) in available
                    if not present:
                        raise ValueError(f"Published index does not contain {package.key}")
                source_indexes = self.config.publish_root / "dists" / repo
                if source_available is not None or any(source_indexes.glob("*/source/Sources*")):
                    if source_available is None:
                        source_available = {
                            (
                                record["Package"],
                                record["Version"],
                                source_fingerprint(
                                    [
                                        (item["name"], int(item["size"]), item["sha256"])
                                        for item in record.get("Checksums-Sha256", [])
                                    ]
                                ),
                            )
                            for record in parse_source_indexes(self.config.publish_root, repo)
                        }
                    expected_sources = {
                        (p.name, p.version, p.sha256)
                        for p in packages
                        if p.architecture == "source"
                    }
                    if source_available != expected_sources:
                        raise ValueError(f"Published source index differs from repository: {repo}")
                state.published(repo)
                actions.append({"repo": repo, "action": "published"})
            except (OSError, ValueError, RuntimeError) as error:
                state.dirty(repo, str(error))
                errors.append(f"{repo}: {error}")
        if state.flag("metadata"):
            try:
                update_metadata(self.config.publish_root)
                with state.db:
                    state.db.execute("DELETE FROM flags WHERE name='metadata'")
            except (OSError, ValueError, RuntimeError) as error:
                errors.append(f"metadata: {error}")
        return actions, errors

    def run(self, *, fetch=True, force=False, imports=True, publish=True, cleanup=False):
        with self.locked() as state:
            full_run = fetch and imports and publish
            if full_run:
                state.run_started()
            try:
                result = self._run(
                    state,
                    fetch=fetch,
                    force=force,
                    imports=imports,
                    publish=publish,
                    cleanup=cleanup,
                )
            except Exception as error:
                if full_run:
                    state.run_finished([str(error) or type(error).__name__])
                raise
            if full_run:
                state.run_finished(result["errors"])
            return result

    def _run(self, state, *, fetch, force, imports, publish, cleanup):
        inventory = self.inventories()
        missing = set(self.config.repositories) - set(inventory)
        if missing:
            raise ValueError(f"Target repositories do not exist: {sorted(missing)}")
        actions, errors = self._publish(state) if publish else ([], [])
        if fetch:
            more, failures = self._fetch(state, inventory, force)
            actions.extend(more)
            errors.extend(failures)
        if imports:
            more, failures = self._import(state, inventory)
            actions.extend(more)
            errors.extend(failures)
        if publish:
            more, failures = self._publish(state)
            actions.extend(more)
            errors.extend(failures)
        if cleanup and not errors:
            result = self._cleanup(state)
            actions.extend(result["actions"])
            errors.extend(result["errors"])
        return {"actions": actions, "errors": errors, "status": status(self.config.state_dir)}

    def retry(self, job_id):
        with self.locked() as state, state.db:
            changed = state.db.execute(
                "UPDATE targets SET status='pending',error=NULL,since=? WHERE job=? AND status='conflict'",
                (time.time(), job_id),
            ).rowcount
            if not changed:
                raise ValueError("No conflicted targets found for this task")
