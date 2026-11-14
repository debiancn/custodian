"""Read published APT indexes without opening the aptly database."""

from __future__ import annotations

import bz2
import gzip
import hashlib
import io
import lzma
from collections.abc import Mapping
from pathlib import Path

from debian.deb822 import Packages, Release, Sources

REPO_BASEDIR = "/srv/repo/aptly/public"


class RepositoryChangedError(ValueError):
    """The publisher changed an index while it was being read."""


def _plain(value):
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


class ReleaseRepo(dict):
    """Release fields with the legacy component/architecture/package structure."""

    def __init__(self, fields):
        super().__init__(_plain(fields))
        self.components = {}

    def get_components(self):
        return self["Components"].split()


def _signature(path: Path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _read(path: Path, observed: dict):
    before = _signature(path)
    data = path.read_bytes()
    if before != _signature(path):
        raise RepositoryChangedError(f"Index changed while reading: {path}")
    observed[path] = before
    return data


def _relative_path(base: Path, name: str):
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise ValueError(f"Invalid index path: {name!r}")
    path = base / relative
    if not path.resolve().is_relative_to(base.resolve()):
        raise ValueError(f"Index path escapes repository: {name!r}")
    return path


def _checksums(release):
    result = {}
    for entry in release.get("SHA256", []):
        result[entry["name"]] = (entry["sha256"], int(entry["size"]))
    return result


def _packages(base: Path, relative: str, checksums: dict, observed: dict, parser=Packages):
    for suffix, decompress in (
        ("", lambda data: data),
        (".gz", gzip.decompress),
        (".xz", lzma.decompress),
        (".bz2", bz2.decompress),
    ):
        name = relative + suffix
        path = _relative_path(base, name)
        if not path.is_file():
            continue
        raw = _read(path, observed)
        if name in checksums:
            digest, size = checksums[name]
            if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
                raise RepositoryChangedError(f"Release checksum mismatch: {path}")
        try:
            data = decompress(raw)
        except (OSError, EOFError, lzma.LZMAError) as error:
            raise ValueError(f"Invalid compressed index: {path}") from error
        # A Release may list only the uncompressed form of an index.
        if relative in checksums:
            digest, size = checksums[relative]
            if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
                raise RepositoryChangedError(f"Release checksum mismatch: {path}")
        return [
            dict(package)
            for package in parser.iter_paragraphs(
                io.StringIO(data.decode("utf-8")), use_apt_pkg=False
            )
        ]
    raise FileNotFoundError(f"No Packages index found for {base / relative}")


def parse_debrepo(basedir=REPO_BASEDIR):
    """Return one consistent published-index snapshot in the existing JSON shape.

    Suite aliases are skipped. Source indexes are not part of the browser's
    binary-package search contract. All input is parsed before output is written.
    """
    root = Path(basedir)
    dists = root / "dists"
    observed = {}
    result = {}
    for suite in sorted(dists.iterdir()):
        if suite.name.startswith(".") or suite.is_symlink() or not suite.is_dir():
            continue
        release_path = suite / "Release"
        raw = _read(release_path, observed)
        # Release rather than ReleaseRepo parses Deb822; retain plain containers in JSON.
        release = ReleaseRepo(dict(Release(io.StringIO(raw.decode("utf-8")))))
        if not release.get("Components") or not release.get("Architectures"):
            raise ValueError(f"Missing Components or Architectures: {release_path}")
        checksums = _checksums(release)
        for component in release.get_components():
            _relative_path(suite, component)
            arches = {}
            for architecture in release["Architectures"].split():
                if architecture == "source":
                    continue
                if "/" in architecture or architecture in (".", ".."):
                    raise ValueError(f"Invalid architecture: {architecture!r}")
                relative = f"{component}/binary-{architecture}/Packages"
                arches[architecture] = _packages(suite, relative, checksums, observed)
            release.components[component] = arches
        result[suite.name] = release
    if not result:
        raise ValueError(f"No published suites found: {dists}")
    for path, signature in observed.items():
        if _signature(path) != signature:
            raise RepositoryChangedError(f"Index changed while collecting metadata: {path}")
    return result


def parse_source_indexes(basedir, suite):
    """Read checksummed Sources records for post-publication verification."""
    base = _relative_path(Path(basedir) / "dists", suite)
    observed = {}
    release = ReleaseRepo(
        dict(Release(io.StringIO(_read(base / "Release", observed).decode("utf-8"))))
    )
    records = []
    for component in release.get_components():
        records.extend(
            _packages(base, f"{component}/source/Sources", _checksums(release), observed, Sources)
        )
    for path, signature in observed.items():
        if _signature(path) != signature:
            raise RepositoryChangedError(f"Index changed while reading Sources: {path}")
    return records
