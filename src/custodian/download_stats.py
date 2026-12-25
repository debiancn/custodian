"""Aggregate APT package downloads from the repository's nginx access logs."""

from __future__ import annotations

import fcntl
import glob
import gzip
import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

LOG = logging.getLogger(__name__)

DEFAULT_LOG_PATTERN = "/var/log/nginx/access.log*"
APT_CLIENT = "apt"

_MONTHS = {
    "Jan": 1,
    "Feb": 2,
    "Mar": 3,
    "Apr": 4,
    "May": 5,
    "Jun": 6,
    "Jul": 7,
    "Aug": 8,
    "Sep": 9,
    "Oct": 10,
    "Nov": 11,
    "Dec": 12,
}

_ACCESS_LINE = re.compile(
    r"^(?P<remote>\S+) \S+ \S+ \[(?P<time>[^\]]+)\] "
    r'"(?P<request>(?:[^"\\]|\\.)*)" (?P<status>\d{3}) (?P<bytes>\d+|-) '
    r'"(?P<referer>(?:[^"\\]|\\.)*)" "(?P<agent>(?:[^"\\]|\\.)*)"'
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    package TEXT NOT NULL,
    version TEXT NOT NULL,
    architecture TEXT NOT NULL,
    size INTEGER
);
CREATE TABLE IF NOT EXISTS periods (
    period TEXT PRIMARY KEY,
    started TEXT NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS downloads (
    period TEXT NOT NULL,
    day TEXT NOT NULL,
    path TEXT NOT NULL,
    client TEXT NOT NULL,
    requests INTEGER NOT NULL,
    downloads INTEGER NOT NULL,
    bytes INTEGER NOT NULL,
    PRIMARY KEY (period, day, path, client)
);
"""


@dataclass(frozen=True)
class PackageFile:
    path: str
    package: str
    version: str
    architecture: str
    size: int | None


def default_log_patterns():
    """Return the access log patterns, allowing an environment override."""
    value = os.environ.get("CUSTODIAN_NGINX_LOG", "").strip()
    return [value] if value else [DEFAULT_LOG_PATTERN]


def _resolve_logs(patterns):
    found = {}
    for pattern in patterns:
        expanded = os.path.expanduser(str(pattern))
        matches = sorted(glob.glob(expanded))
        if not matches and not glob.has_magic(expanded):
            raise FileNotFoundError(f"Access log not found: {pattern}")
        for match in matches:
            path = Path(match)
            if path.is_file():
                found[path.resolve()] = path
    if not found:
        raise FileNotFoundError(f"No access logs matched: {', '.join(map(str, patterns))}")
    return [found[key] for key in sorted(found)]


@contextmanager
def _open_log(path):
    try:
        with Path(path).open("rb") as probe:
            magic = probe.read(2)
    except PermissionError as error:
        raise PermissionError(
            f"Cannot read access log {path}; use an account with read access "
            "(for example, a member of the adm group)"
        ) from error
    if magic == b"\x1f\x8b":
        stream = gzip.open(path, "rt", encoding="utf-8", errors="replace")
    else:
        stream = Path(path).open("r", encoding="utf-8", errors="replace")
    with stream:
        yield stream


def _parse_time(text):
    try:
        day, month, rest = text.split("/", 2)
        year, rest = rest.split(":", 1)
        clock, offset = rest.split(" ", 1)
        hour, minute, second = clock.split(":")
        if len(offset) != 5 or offset[0] not in "+-" or not offset[1:].isdigit():
            return None
        sign = 1 if offset[0] == "+" else -1
        zone = timezone(timedelta(hours=sign * int(offset[1:3]), minutes=sign * int(offset[3:5])))
        return datetime(
            int(year),
            _MONTHS[month],
            int(day),
            int(hour),
            int(minute),
            int(second),
            tzinfo=zone,
        )
    except (KeyError, ValueError):
        return None


def _request_path(request):
    parts = request.split(" ", 2)
    if len(parts) < 2 or parts[0] != "GET":
        return None
    try:
        path = unquote(urlsplit(parts[1]).path)
    except ValueError:
        return None
    if not path.startswith("/pool/") or not path.endswith(".deb") or path.endswith(".udeb"):
        return None
    return path.lstrip("/")


def _fallback_file(path):
    name = path.rsplit("/", 1)[-1]
    if not name.endswith(".deb"):
        return None
    stem = unquote(name)[:-4]
    parts = stem.split("_")
    if len(parts) >= 3:
        package, version, architecture = parts[0], parts[1], parts[-1]
    elif len(parts) == 2:
        package, version, architecture = parts[0], parts[1], "unknown"
    else:
        segments = path.split("/")
        package = segments[-2] if len(segments) >= 2 else stem
        version = architecture = "unknown"
    return PackageFile(
        path,
        package or "unknown",
        version or "unknown",
        architecture or "unknown",
        None,
    )


def _package_nodes(value):
    if isinstance(value, dict):
        if isinstance(value.get("Filename"), str) and isinstance(value.get("Package"), str):
            yield value
            return
        for child in value.values():
            yield from _package_nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from _package_nodes(child)


def load_package_files(info_dir):
    """Map pool paths to package metadata from the published info JSON files."""
    directory = Path(info_dir)
    if not directory.is_dir():
        return {}
    result = {}
    for path in sorted(directory.glob("*.json")):
        if path.name in ("codename.json", "downloads.json"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError(f"Cannot read package metadata {path}: {error}") from error
        for node in _package_nodes(data):
            filename = node.get("Filename")
            package = node.get("Package")
            version = node.get("Version")
            architecture = node.get("Architecture")
            if not all(
                isinstance(value, str) and value
                for value in (filename, package, version, architecture)
            ):
                continue
            canonical = unquote(filename).lstrip("/")
            if not canonical.startswith("pool/"):
                continue
            size = node.get("Size")
            try:
                size = int(size) if size is not None else None
            except (TypeError, ValueError):
                size = None
            result[canonical] = PackageFile(canonical, package, version, architecture, size)
    return result


def _stored_files(db):
    return {
        row[0]: PackageFile(*row)
        for row in db.execute("SELECT path, package, version, architecture, size FROM files")
    }


def _scan_log(path, mapping, fallbacks):
    contributions = defaultdict(lambda: [0, 0, 0])
    period = None
    started = None
    with _open_log(path) as stream:
        for raw in stream:
            match = _ACCESS_LINE.match(raw)
            if match is None:
                continue
            timestamp = _parse_time(match["time"])
            if timestamp is None:
                continue
            if period is None:
                started = match["time"]
                period = hashlib.sha256(
                    f"{started}\0{match['request']}".encode("utf-8", "replace")
                ).hexdigest()[:24]
            package_path = _request_path(match["request"])
            if package_path is None:
                continue
            status = int(match["status"])
            if status not in (200, 206):
                continue
            size = 0 if match["bytes"] == "-" else int(match["bytes"])
            client = "apt" if "APT-HTTP/" in match["agent"] else "other"
            metadata = mapping.get(package_path)
            if metadata is None:
                metadata = _fallback_file(package_path)
                if metadata is None:
                    continue
                mapping[package_path] = metadata
                fallbacks[package_path] = metadata
            counts = contributions[(timestamp.date().isoformat(), package_path, client)]
            counts[0] += 1
            if status == 200 and (metadata.size is None or size >= metadata.size):
                counts[1] += 1
            counts[2] += size
    if period is None:
        return None
    return period, started, contributions


def _file_values(files):
    return [(item.path, item.package, item.version, item.architecture, item.size) for item in files]


@contextmanager
def _download_lock(path):
    with path.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("Another download statistics update is already running") from error
        yield


def _empty_node():
    return {"requests": 0, "downloads": 0, "bytes": 0}


def _add(node, requests, downloads, bytes_sent):
    node["requests"] += requests
    node["downloads"] += downloads
    node["bytes"] += bytes_sent


def _build_report(db, now=None):
    totals = _empty_node()
    days = {}
    packages = {}
    # Browser, crawler and manual download traffic stays in SQLite for
    # diagnostics, but the published report only covers APT clients.
    rows = db.execute(
        "SELECT d.day, f.package, f.version, f.architecture, "
        "d.requests, d.downloads, d.bytes "
        "FROM downloads AS d JOIN files AS f ON f.path = d.path "
        "WHERE d.client = ? "
        "ORDER BY d.day, f.package, f.version, f.architecture, d.client",
        (APT_CLIENT,),
    )
    for day, package, version, architecture, requests, downloads, bytes_sent in rows:
        _add(totals, requests, downloads, bytes_sent)
        _add(days.setdefault(day, _empty_node()), requests, downloads, bytes_sent)
        package_node = packages.setdefault(package, _empty_node())
        package_node.setdefault("versions", {})
        _add(package_node, requests, downloads, bytes_sent)
        version_node = package_node["versions"].setdefault(version, _empty_node())
        version_node.setdefault("architectures", {})
        _add(version_node, requests, downloads, bytes_sent)
        architecture_node = version_node["architectures"].setdefault(architecture, _empty_node())
        _add(architecture_node, requests, downloads, bytes_sent)
    timestamps = sorted(days)
    generated = now if now is not None else datetime.now().astimezone()
    return {
        "generated": generated.isoformat(timespec="seconds"),
        "first_day": timestamps[0] if timestamps else None,
        "last_day": timestamps[-1] if timestamps else None,
        "totals": totals,
        "days": days,
        "packages": packages,
    }


def _write_report(path, report):
    content = (
        json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    try:
        if path.read_bytes() == content:
            return
    except FileNotFoundError:
        pass
    temporary = None
    try:
        fd, name = tempfile.mkstemp(prefix=".downloads-", suffix=".tmp", dir=directory)
        temporary = Path(name)
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o644)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def update_download_stats(log_patterns, state_dir, info_dir, output=None, now=None):
    """Collect nginx logs, persist daily aggregates and publish the JSON report."""
    logs = _resolve_logs(log_patterns)
    state_dir = Path(state_dir)
    info_dir = Path(info_dir)
    output = Path(output) if output is not None else info_dir / "downloads.json"
    state_dir.mkdir(parents=True, exist_ok=True)
    with _download_lock(state_dir / "downloads.lock"):
        db = sqlite3.connect(state_dir / "downloads.sqlite3")
        try:
            db.executescript(_SCHEMA)
            index_files = load_package_files(info_dir)
            mapping = _stored_files(db)
            mapping.update(index_files)
            fallbacks = {}
            periods = {}
            for path in logs:
                result = _scan_log(path, mapping, fallbacks)
                if result is None:
                    continue
                period, started, contributions = result
                periods[period] = (started, contributions)
            if not periods:
                raise ValueError("No combined-format nginx access log lines found")
            stamp = time.time()
            with db:
                db.executemany(
                    "INSERT INTO files(path, package, version, architecture, size) "
                    "VALUES (?, ?, ?, ?, ?) ON CONFLICT(path) DO UPDATE SET "
                    "package = excluded.package, version = excluded.version, "
                    "architecture = excluded.architecture, "
                    "size = COALESCE(excluded.size, files.size)",
                    _file_values(index_files.values()),
                )
                db.executemany(
                    "INSERT INTO files(path, package, version, architecture, size) "
                    "VALUES (?, ?, ?, ?, ?) ON CONFLICT(path) DO NOTHING",
                    _file_values(fallbacks.values()),
                )
                for period, (started, contributions) in periods.items():
                    db.execute("DELETE FROM downloads WHERE period = ?", (period,))
                    db.execute(
                        "INSERT INTO periods(period, started, updated) VALUES (?, ?, ?) "
                        "ON CONFLICT(period) DO UPDATE SET started = excluded.started, "
                        "updated = excluded.updated",
                        (period, started, stamp),
                    )
                    db.executemany(
                        "INSERT INTO downloads"
                        "(period, day, path, client, requests, downloads, bytes) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        [
                            (
                                period,
                                day,
                                path,
                                client,
                                counts[0],
                                counts[1],
                                counts[2],
                            )
                            for (day, path, client), counts in contributions.items()
                        ],
                    )
            report = _build_report(db, now)
            _write_report(output, report)
            return {
                "logs": len(logs),
                "periods": len(periods),
                "days": len(report["days"]),
                "packages": len(report["packages"]),
                "requests": report["totals"]["requests"],
                "downloads": report["totals"]["downloads"],
                "bytes": report["totals"]["bytes"],
                "output": str(output),
            }
        finally:
            db.close()
