"""Read-only maintenance, disk and published-index health checks."""

import bz2
import fcntl
import gzip
import hashlib
import io
import json
import lzma
import shutil
import sqlite3
import time
import zlib
from datetime import UTC, datetime
from http.client import HTTPException
from urllib.parse import quote, urlsplit
from urllib.request import Request, build_opener

from debian.deb822 import Release

from .config import health_settings
from .data_collector import (
    RepositoryChangedError,
    _read,
    _relative_path,
    _signature,
    parse_debrepo,
    parse_source_indexes,
)
from .downloads import _check_url, _SafeRedirect
from .state import health_state
from .update_repo_metadata import _documents

_DECOMPRESS = {".gz": gzip.decompress, ".xz": lzma.decompress, ".bz2": bz2.decompress}
_HTTP_LIMIT = 64 * 1024 * 1024


def _lock_busy(path):
    try:
        with path.open("rb") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)
    except FileNotFoundError:
        pass
    return False


def _busy(root, state_dir):
    return _lock_busy(state_dir / "maintenance.lock") or _lock_busy(root / "info/.custodian.lock")


def _age(timestamp, now, label):
    if type(timestamp) not in (int, float) or not 0 <= timestamp <= now:
        raise ValueError(f"Missing or invalid {label} timestamp")
    return now - timestamp


def _run_check(snapshot, settings, now, busy):
    run = snapshot["run"]
    if not run:
        raise ValueError("No successful full maintenance run has been recorded")
    age = _age(run["last_success_at"], now, "last successful run")
    if age > settings["max_run_age"]:
        raise ValueError(
            f"Last successful full run is {age:.0f}s old (limit {settings['max_run_age']}s)"
        )
    started_age = _age(run["started_at"], now, "run start")
    if run["finished_at"] is None:
        if not busy:
            raise ValueError("Last full run was interrupted before completion")
        if started_age > settings["max_run_age"]:
            raise ValueError("Current full run has exceeded max_run_age")
    else:
        _age(run["finished_at"], now, "run finish")
        if run["finished_at"] < run["started_at"]:
            raise ValueError("Run finished before its recorded start")
    if run["error"] is not None:
        raise ValueError(f"Last full run failed: {run['error']}")
    return {
        "last_success_at": run["last_success_at"],
        "age_seconds": age,
        "started_at": run["started_at"],
        "finished_at": run["finished_at"],
    }


def _queue_check(snapshot, settings, now):
    pending = [item for item in snapshot["tasks"] if item["status"] == "pending"]
    conflicts = [item for item in snapshot["tasks"] if item["status"] == "conflict"]
    errors = []
    if conflicts:
        errors.append(f"{len(conflicts)} conflicted target(s)")
    unknown = [
        item
        for item in snapshot["tasks"]
        if item["status"] not in ("pending", "conflict", "complete")
    ]
    if unknown:
        errors.append(f"{len(unknown)} target(s) have an unknown state")
    if len(pending) > settings["max_pending_tasks"]:
        errors.append(
            f"{len(pending)} pending targets exceeds limit {settings['max_pending_tasks']}"
        )
    ages = []
    for item in pending:
        if item["error"] is not None:
            errors.append(f"Pending {item['job']}/{item['repo']} failed: {item['error']}")
        try:
            age = _age(item.get("since"), now, f"pending {item['job']}/{item['repo']}")
            ages.append(age)
            if age > settings["max_pending_age"]:
                errors.append(f"Pending {item['job']}/{item['repo']} is {age:.0f}s old")
        except ValueError as error:
            errors.append(str(error))
    return {
        "pending_targets": len(pending),
        "conflicted_targets": len(conflicts),
        "oldest_pending_seconds": max(ages, default=0),
    }, errors


def _publication_check(snapshot, settings, now, busy):
    errors = []
    for item in snapshot["publications"]:
        if item["error"] is not None:
            errors.append(f"{item['repo']}: {item['error']}")
        try:
            age = _age(item.get("since"), now, f"publication {item['repo']}")
            if age > settings["max_pending_age"]:
                errors.append(f"Publication {item['repo']} has been pending for {age:.0f}s")
        except ValueError as error:
            errors.append(str(error))
    if "metadata" in snapshot["flags"] and not busy:
        errors.append("Search metadata update is pending")
    return {
        "pending_repositories": len(snapshot["publications"]),
        "metadata_pending": "metadata" in snapshot["flags"],
    }, errors


def _source_check(snapshot, config, settings, now):
    errors = []
    checks = {item["source"]: item["checked_at"] for item in snapshot["checks"]}
    ages = {}
    for source in config.sources:
        name = source["name"]
        try:
            age = _age(checks.get(name), now, f"source {name}")
            ages[name] = age
            limit = source["check_interval"] + settings["max_run_age"]
            if age > limit:
                errors.append(f"Source {name} has not been checked for {age:.0f}s (limit {limit}s)")
        except ValueError as error:
            errors.append(str(error))
        for key, value in snapshot["flags"].items():
            if key.startswith(f"source:{name}:"):
                detail = json.loads(value)
                if not isinstance(detail, dict):
                    raise ValueError(f"Invalid source error record: {key}")
                errors.append(f"Source {name}: {detail.get('error', value)}")
    return {"age_seconds": ages}, errors


def _disk_check(config, settings):
    details, errors = [], []
    for path in dict.fromkeys((config.state_dir, config.publish_root)):
        try:
            if not path.is_dir():
                raise FileNotFoundError(f"Missing directory: {path}")
            usage = shutil.disk_usage(path)
            percent = usage.free * 100 / usage.total if usage.total else 0
            details.append(
                {
                    "path": str(path),
                    "free_bytes": usage.free,
                    "total_bytes": usage.total,
                    "free_percent": percent,
                }
            )
            if usage.free < settings["min_free_bytes"] or percent < settings["min_free_percent"]:
                errors.append(f"Low disk space at {path}: {usage.free} bytes ({percent:.2f}%) free")
        except OSError as error:
            errors.append(str(error))
    return {"filesystems": details}, errors


def _published_indexes(config):
    root = config.publish_root
    observed, expected_http = {}, {}
    repositories = parse_debrepo(root)
    missing = set(config.repositories) - repositories.keys()
    if missing:
        raise ValueError(f"Configured published suites are missing: {sorted(missing)}")
    documents = _documents(repositories)
    for name, expected in documents.items():
        path = root / "info" / name
        content = _read(path, observed)
        if json.loads(content) != json.loads(expected):
            raise ValueError(f"Search JSON differs from published indexes: {path}")
        expected_http[f"info/{name}"] = content
    count, checksum_count = 0, 0
    for suite, repository in repositories.items():
        base = root / "dists" / suite
        release_raw = _read(base / "Release", observed)
        release = Release(io.StringIO(release_raw.decode("utf-8")))
        expected_http[f"dists/{suite}/Release"] = release_raw
        if (base / "InRelease").is_file():
            signed = _read(base / "InRelease", observed)
            normalized = signed.replace(b"\r\n", b"\n")
            header, separator, body = normalized.partition(b"\n\n")
            plaintext, signature, _ = body.partition(b"-----BEGIN PGP SIGNATURE-----")
            plaintext = b"\n".join(
                line[2:] if line.startswith(b"- ") else line for line in plaintext.split(b"\n")
            )
            if (
                not header.startswith(b"-----BEGIN PGP SIGNED MESSAGE-----")
                or not separator
                or not signature
                or plaintext.rstrip(b"\n") != release_raw.replace(b"\r\n", b"\n").rstrip(b"\n")
            ):
                raise ValueError(f"InRelease content differs from Release: {suite}")
            expected_http[f"dists/{suite}/InRelease"] = signed
        entries = release.get("SHA256", [])
        if not entries:
            raise ValueError(f"Release has no SHA256 checksums: {suite}")
        logical = {}
        for entry in entries:
            name = entry["name"]
            path = _relative_path(base, name)
            if path.is_file():
                raw = _read(path, observed)
            else:
                for suffix, decompress in _DECOMPRESS.items():
                    compressed = _relative_path(base, name + suffix)
                    if compressed.is_file():
                        raw = decompress(_read(compressed, observed))
                        break
                else:
                    raise FileNotFoundError(f"Missing published index: {path}")
            if len(raw) != int(entry["size"]) or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
                raise ValueError(f"Release checksum mismatch: {path}")
            checksum_count += 1
            uncompressed = name
            for suffix in _DECOMPRESS:
                if name.endswith(suffix):
                    uncompressed = name[: -len(suffix)]
                    break
            if uncompressed.endswith(("/Packages", "/Sources")) and path.is_file():
                previous = logical.get(uncompressed)
                if previous is None or len(raw) < len(previous[1]):
                    logical[uncompressed] = (name, raw)
        for component in repository.get_components():
            for architecture in repository["Architectures"].split():
                name = (
                    f"{component}/source/Sources"
                    if architecture == "source"
                    else f"{component}/binary-{architecture}/Packages"
                )
                if name not in logical:
                    raise ValueError(f"Release has no available checksummed index: {suite}/{name}")
        for name, content in logical.values():
            expected_http[f"dists/{suite}/{name}"] = content
        for arches in repository.components.values():
            for packages in arches.values():
                for package in packages:
                    path = _relative_path(root, package["Filename"])
                    if not path.is_file() or path.stat().st_size != int(package["Size"]):
                        raise ValueError(f"Missing package or incorrect size: {path}")
                    count += 1
        if "source" in repository["Architectures"].split():
            for package in parse_source_indexes(root, suite):
                directory = package["Directory"]
                for entry in package.get("Checksums-Sha256", []):
                    path = _relative_path(root, f"{directory}/{entry['name']}")
                    if not path.is_file() or path.stat().st_size != int(entry["size"]):
                        raise ValueError(f"Missing source file or incorrect size: {path}")
    for path, signature in observed.items():
        if _signature(path) != signature:
            raise RepositoryChangedError(f"Published files changed during health check: {path}")
    if _documents(parse_debrepo(root)) != documents:
        raise RepositoryChangedError("Published metadata changed during health check")
    return {
        "suites": sorted(repositories),
        "package_records": count,
        "release_checksums": checksum_count,
        "json_files": len(documents),
    }, expected_http


def _http_check(url, expected, timeout):
    _check_url(url)
    parsed = urlsplit(url)
    if parsed.query or parsed.fragment:
        raise ValueError("health.public_url cannot have a query or fragment")
    opener = build_opener(_SafeRedirect())
    deadline = time.monotonic() + timeout
    for name, content in expected.items():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Public HTTP health check timed out")
        address = url.rstrip("/") + "/" + quote(name, safe="/")
        with opener.open(
            Request(address, headers={"User-Agent": "custodian-health"}), timeout=remaining
        ) as response:
            raw = response.read(min(len(content), _HTTP_LIMIT) + 1)
        if time.monotonic() > deadline:
            raise TimeoutError("Public HTTP health check timed out")
        if len(raw) > _HTTP_LIMIT or raw != content:
            raise ValueError(f"Public HTTP content differs from local publication: {address}")
    return {"url": url, "files_checked": len(expected)}


def check_health(config, *, public_url=None, now=None):
    """Return a JSON-compatible report without changing the repository or its state."""
    now = time.time() if now is None else now
    settings = health_settings(config.health)
    if public_url is not None:
        settings["public_url"] = public_url
    report = {
        "healthy": True,
        "checked_at": datetime.fromtimestamp(now, UTC).isoformat(),
        "checks": {},
        "errors": [],
    }

    def add(name, details=None, errors=(), status=None):
        report["checks"][name] = {
            "status": status or ("error" if errors else "ok"),
            **(details or {}),
        }
        report["errors"].extend(f"{name}: {error}" for error in errors)

    try:
        run_busy = _lock_busy(config.state_dir / "maintenance.lock")
        busy = run_busy or _lock_busy(config.publish_root / "info/.custodian.lock")
        snapshot = health_state(config.state_dir)
        add("state", {"maintenance_busy": busy})
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        # State failures must not hide independent disk and index failures.
        busy, run_busy, snapshot = False, False, None
        add("state", errors=[str(error)])
    if snapshot is not None:
        for name, function in (
            ("maintenance", lambda: (_run_check(snapshot, settings, now, run_busy), [])),
            ("queue", lambda: _queue_check(snapshot, settings, now)),
            ("publication", lambda: _publication_check(snapshot, settings, now, busy)),
            ("sources", lambda: _source_check(snapshot, config, settings, now)),
        ):
            try:
                details, errors = function()
                add(name, details, errors)
            except (OSError, ValueError, KeyError, TypeError) as error:
                add(name, errors=[str(error)])
    details, errors = _disk_check(config, settings)
    add("disk", details, errors)
    expected = None
    if busy:
        add(
            "indexes", {"reason": "Publication is in progress; indexes deferred"}, status="deferred"
        )
    else:
        for attempt in range(2):
            try:
                details, expected = _published_indexes(config)
                add("indexes", details)
                break
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                EOFError,
                lzma.LZMAError,
                zlib.error,
            ) as error:
                if attempt:
                    if _busy(config.publish_root, config.state_dir):
                        add(
                            "indexes",
                            {"reason": "Publication started during check"},
                            status="deferred",
                        )
                    else:
                        add("indexes", errors=[str(error)])
    if settings["public_url"] is None:
        add("http", {"reason": "No public_url configured"}, status="skipped")
    elif expected is None:
        add("http", {"reason": "No stable local index snapshot available"}, status="deferred")
    else:
        try:
            add("http", _http_check(settings["public_url"], expected, settings["http_timeout"]))
        except (OSError, ValueError, HTTPException) as error:
            if _busy(config.publish_root, config.state_dir):
                add("http", {"reason": "Publication started during check"}, status="deferred")
            else:
                add("http", errors=[str(error)])
    report["complete"] = all(item["status"] != "deferred" for item in report["checks"].values())
    report["healthy"] = not report["errors"] and report["complete"]
    return report
