"""Small, non-shell adapter for aptly's local-repository commands."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

# aptly evaluates this against an ExtendedStanza. Optional fields are absent
# for source packages; quote each value before decoding one JSON object per line.
_PACKAGE_FORMAT = (
    '{"key":{{printf "%q" .Key}},'
    '"name":{{printf "%q" .Package}},'
    '"version":{{printf "%q" .Version}},'
    '"architecture":{{printf "%q" .Architecture}},'
    '"sha256":{{printf "%q" (or .SHA256 "")}},'
    '"filename":{{printf "%q" (or .Filename "")}},'
    '"size":{{printf "%q" (or .Size "0")}},'
    '"files_hash":{{printf "%q" .FilesHash}},'
    '"checksums_sha256":{{printf "%q" (or (index . "Checksums-Sha256") "")}}}'
)
_NAME = re.compile(r"[a-z0-9][a-z0-9+.-]*\Z")
_VERSION = re.compile(r"[A-Za-z0-9.+:~\-]+\Z")
_ARCHITECTURE = re.compile(r"[a-z0-9][a-z0-9-]*\Z")
_SHA256 = re.compile(r"[0-9a-fA-F]{64}\Z")


@dataclass(frozen=True)
class Package:
    key: str
    name: str
    version: str
    architecture: str
    sha256: str
    filename: str
    size: int
    pool_path: str = ""
    files: tuple[tuple[str, int, str], ...] = ()
    files_hash: str = ""

    @property
    def identity(self):
        return self.name, self.version, self.architecture


def _repository(name: str):
    if (
        not isinstance(name, str)
        or not name
        or name.startswith("-")
        or any(character in name for character in "\n\r\0")
    ):
        raise ValueError(f"Invalid repository name: {name!r}")
    return name


def source_fingerprint(files):
    """Hash source file identities in filename/size/SHA256 order."""
    canonical = sorted((name, int(size), digest.lower()) for name, size, digest in files)
    return hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _source_files(value):
    files = []
    names = set()
    for line in value.splitlines():
        if not line.strip():
            continue
        digest, size, name = line.split()
        if not _SHA256.fullmatch(digest) or int(size) < 0 or name in names:
            raise ValueError("Invalid source file checksums")
        names.add(name)
        files.append((name, int(size), digest.lower()))
    return tuple(sorted(files))


def _package(record: dict):
    if not isinstance(record, dict):
        raise ValueError("Package record must be an object")
    required = ("key", "name", "version", "architecture", "sha256", "filename")
    if any(not isinstance(record.get(field), str) for field in required):
        raise ValueError("Invalid or missing package fields")
    architecture = "source" if record["key"].startswith("Psource ") else record["architecture"]
    if not _NAME.fullmatch(record["name"]) or not _VERSION.fullmatch(record["version"]):
        raise ValueError("Invalid package name or version")
    if not _ARCHITECTURE.fullmatch(architecture):
        raise ValueError("Invalid package architecture")
    if record["sha256"] and not _SHA256.fullmatch(record["sha256"]):
        raise ValueError("Invalid package SHA256")
    size = int(record["size"])
    if size < 0:
        raise ValueError("Invalid package size")
    files = _source_files(record.get("checksums_sha256", "")) if architecture == "source" else ()
    digest = source_fingerprint(files) if files else record["sha256"].lower()
    return Package(
        key=record["key"],
        name=record["name"],
        version=record["version"],
        architecture=architecture,
        sha256=digest,
        filename=record["filename"],
        size=size,
        files=files,
        files_hash=record.get("files_hash", ""),
    )


class Aptly:
    def __init__(self, binary: str, config: Path, *, timeout: float = 300):
        self.binary = str(binary)
        self.config = Path(config)
        self.timeout = timeout

    def _run(self, *arguments: str, allow_empty=False):
        command = [self.binary, f"-config={self.config}", *arguments]
        environment = os.environ.copy()
        environment["LC_ALL"] = "C"
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=environment,
                timeout=self.timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(f"aptly command failed: {shlex.join(command)}: {error}") from error
        if (
            allow_empty
            and result.returncode == 1
            and not result.stdout.strip()
            and result.stderr.strip() == "ERROR: no results"
        ):
            return ""
        if result.returncode:
            detail = "\n".join(
                part.strip() for part in (result.stdout, result.stderr) if part.strip()
            )
            raise RuntimeError(
                f"aptly command failed ({result.returncode}): {shlex.join(command)}\n{detail}"
            )
        return result.stdout

    def repositories(self) -> list[str]:
        return [line for line in self._run("repo", "list", "-raw").splitlines() if line]

    def inventory(self, repo: str) -> list[Package]:
        output = self._run(
            "repo", "search", f"-format={_PACKAGE_FORMAT}", _repository(repo), allow_empty=True
        )
        packages = []
        for number, line in enumerate(output.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                packages.append(_package(json.loads(line)))
            except (ValueError, TypeError, KeyError) as error:
                raise RuntimeError(
                    f"Invalid aptly inventory for {repo!r}, line {number}: {error}"
                ) from error
        return packages

    def add(self, repo: str, path: Path) -> None:
        self._run("repo", "add", _repository(repo), str(Path(path).resolve()))

    def copy(self, source_repo: str, target_repo: str, package: Package) -> None:
        if not _NAME.fullmatch(package.name) or not _VERSION.fullmatch(package.version):
            raise ValueError("Invalid package name or version")
        if not _ARCHITECTURE.fullmatch(package.architecture):
            raise ValueError("Invalid package architecture")
        query = (
            f"Name (= {package.name}), Version (= {package.version}), "
            f"$Architecture (= {package.architecture})"
        )
        self._run("repo", "copy", _repository(source_repo), _repository(target_repo), query)

    def remove(self, repo: str, package: Package) -> None:
        if not _NAME.fullmatch(package.name) or not _VERSION.fullmatch(package.version):
            raise ValueError("Invalid package name or version")
        if not _ARCHITECTURE.fullmatch(package.architecture):
            raise ValueError("Invalid package architecture")
        query = (
            f"Name (= {package.name}), Version (= {package.version}), "
            f"$Architecture (= {package.architecture})"
        )
        self._run("repo", "remove", _repository(repo), query)

    def cleanup(self) -> str:
        return self._run("db", "cleanup")

    def publish(self, repo: str) -> None:
        self._run("publish", "update", "-batch", _repository(repo))

    def cleanup_preview(self) -> str:
        return self._run("db", "cleanup", "-dry-run")
