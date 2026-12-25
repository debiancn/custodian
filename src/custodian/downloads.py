"""Fetch upstream packages into an isolated, verified staging area."""

from __future__ import annotations

import gzip
import hashlib
import io
import lzma
import os
import re
import signal
import subprocess
import tarfile
import tempfile
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import URLError
from urllib.parse import unquote, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from debian.deb822 import Deb822, Packages, Release
from debian.debian_support import Version


class DownloadError(RuntimeError):
    """An upstream response or package did not satisfy the configured checks."""


@dataclass(frozen=True)
class Candidate:
    name: str
    version: str
    architecture: str
    url: str
    sha256: str | None = None
    size: int | None = None


@dataclass(frozen=True)
class Artifact:
    path: Path
    name: str
    version: str
    architecture: str
    sha256: str
    size: int
    files: tuple[Path, ...] = ()


def _check_url(url):
    parsed = urlsplit(url)
    if parsed.username or parsed.password or not parsed.hostname:
        raise DownloadError(f"Invalid source URL: {url}")
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")
    ):
        raise DownloadError("Sources require HTTPS (HTTP is permitted only on loopback)")
    return url


class _SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        _check_url(newurl)
        return super().redirect_request(request, fp, code, msg, headers, newurl)


def _open(url):
    _check_url(url)
    return build_opener(_SafeRedirect()).open(
        Request(url, headers={"User-Agent": "custodian"}), timeout=60
    )


def _fetch(url, limit=64 * 1024 * 1024):
    try:
        with _open(url) as response:
            data = response.read(limit + 1)
            if len(data) > limit:
                raise DownloadError(f"Metadata response exceeds {limit} bytes: {url}")
            expected = response.headers.get("Content-Length")
            if expected is not None and len(data) != int(expected):
                raise DownloadError(f"Incomplete metadata response: {url}")
            return data
    except DownloadError:
        raise
    except (OSError, URLError, ValueError, HTTPException) as error:
        raise DownloadError(f"Cannot fetch {url}: {error}") from error


def _join(base, relative):
    parsed = urlsplit(relative)
    parts = unquote(parsed.path).split("/")
    if (
        parsed.scheme
        or parsed.netloc
        or parsed.query
        or parsed.fragment
        or relative.startswith("/")
        or ".." in parts
    ):
        raise DownloadError(f"Unsafe repository path: {relative!r}")
    return _check_url(urljoin(base.rstrip("/") + "/", relative))


def _run(argv):
    try:
        result = subprocess.run(argv, capture_output=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise DownloadError(f"{argv[0]} failed: {error}") from error
    if result.returncode:
        raise DownloadError(f"{argv[0]} failed: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout


def _is_flat(source):
    if source.get("flat") is True:
        return True
    return str(source.get("distribution", "stable")) in (".", "./")


def _release(source):
    if _is_flat(source):
        base = _check_url(source["url"].rstrip("/") + "/")
    else:
        distribution = str(source.get("distribution", "stable"))
        base = _join(source["url"], f"dists/{distribution}/")
    keyring = Path(source["keyring"]).expanduser().resolve()
    if not keyring.is_file():
        raise DownloadError(f"Missing upstream keyring: {keyring}")
    with tempfile.TemporaryDirectory(prefix="custodian-release-") as tmp:
        signed = Path(tmp) / "InRelease"
        verified = Path(tmp) / "Release"
        signed.write_bytes(_fetch(_join(base, "InRelease")))
        _run(
            [
                "gpgv",
                "--homedir",
                tmp,
                "--keyring",
                str(keyring),
                "--output",
                str(verified),
                str(signed),
            ]
        )
        release = Release(io.StringIO(verified.read_text(encoding="utf-8")))
    if release.get("Valid-Until"):
        expiry = parsedate_to_datetime(release["Valid-Until"])
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=UTC)
        if expiry < datetime.now(UTC):
            raise DownloadError("Upstream Release has expired")
    checksums = {
        entry["name"]: (entry["sha256"], int(entry["size"])) for entry in release.get("SHA256", [])
    }
    if not checksums:
        raise DownloadError("Upstream Release contains no SHA256 index checksums")
    return base, checksums


def discover(source: dict) -> list[Candidate]:
    """Resolve configured package names to upstream candidates without downloading debs."""
    try:
        packages = source["packages"]
        if not packages or not isinstance(packages, list):
            raise DownloadError("Source packages must be a non-empty list")
        architecture = source.get("architecture", "amd64")
        if source["kind"] == "direct":
            if len(packages) != 1:
                raise DownloadError("A direct source must name exactly one package")
            return [
                Candidate(
                    packages[0],
                    str(source.get("version", "")),
                    architecture,
                    _check_url(source["url"]),
                    source.get("sha256"),
                    source.get("size"),
                )
            ]
        if source["kind"] != "apt":
            raise DownloadError(f"Unknown source kind: {source['kind']}")
        base, checksums = _release(source)
        found = {}
        if _is_flat(source):
            indexes = ["Packages"]
        else:
            indexes = [
                f"{component}/binary-{architecture}/Packages"
                for component in source.get("components", ["main"])
            ]
        for relative in indexes:
            for suffix, decompress in (
                (".xz", lzma.decompress),
                (".gz", gzip.decompress),
                ("", lambda b: b),
            ):
                name = relative + suffix
                if name not in checksums:
                    continue
                expected_hash, expected_size = checksums[name]
                raw = _fetch(_join(base, name))
                if len(raw) != expected_size or hashlib.sha256(raw).hexdigest() != expected_hash:
                    raise DownloadError(f"Upstream index checksum mismatch: {name}")
                data = decompress(raw)
                break
            else:
                raise DownloadError(f"No SHA256-covered Packages index: {relative}")
            for package in Packages.iter_paragraphs(
                io.StringIO(data.decode("utf-8")), use_apt_pkg=False
            ):
                name = package.get("Package")
                arch = package.get("Architecture")
                if name not in packages or arch not in (architecture, "all"):
                    continue
                digest = package["SHA256"]
                if not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
                    raise DownloadError(f"Invalid package SHA256: {name}")
                candidate = Candidate(
                    name,
                    package["Version"],
                    arch,
                    _join(source["url"], package["Filename"]),
                    digest.lower(),
                    int(package["Size"]),
                )
                previous = found.get(name)
                if previous is None or (
                    Version(candidate.version),
                    candidate.architecture == architecture,
                ) > (Version(previous.version), previous.architecture == architecture):
                    found[name] = candidate
        missing = set(packages) - found.keys()
        if missing:
            raise DownloadError(
                "Packages missing from upstream index: " + ", ".join(sorted(missing))
            )
        return [found[name] for name in packages]
    except DownloadError:
        raise
    except (OSError, ValueError, KeyError, EOFError, lzma.LZMAError) as error:
        raise DownloadError(f"Invalid upstream metadata: {error}") from error


_UNPACK_TIMEOUT = 300


def _kill_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _read_member(path, flag):
    """Decompress one deb member through a pipe and read every tar entry.

    The archive is streamed, so large packages need no temporary space.
    """
    timed_out = threading.Event()
    with tempfile.TemporaryFile() as stderr:
        try:
            # dpkg-deb forks a decompressor; a new session lets a timeout stop both.
            process = subprocess.Popen(
                ["dpkg-deb", flag, str(path)],
                stdout=subprocess.PIPE,
                stderr=stderr,
                start_new_session=True,
            )
        except OSError as error:
            raise DownloadError(f"dpkg-deb failed: {error}") from error

        def expire():
            timed_out.set()
            _kill_group(process)

        timer = threading.Timer(_UNPACK_TIMEOUT, expire)
        timer.start()
        failure = None
        try:
            with tarfile.open(fileobj=process.stdout, mode="r|") as members:
                for _ in members:
                    pass
            # Consume the end-of-archive padding so dpkg-deb never sees a closed pipe.
            while process.stdout.read(1024 * 1024):
                pass
        except (OSError, tarfile.TarError) as error:
            failure = error
        except BaseException:
            _kill_group(process)
            process.wait()
            raise
        finally:
            timer.cancel()
        if failure is not None:
            _kill_group(process)
        process.stdout.close()
        returncode = process.wait()
        if timed_out.is_set():
            raise DownloadError(f"dpkg-deb timed out after {_UNPACK_TIMEOUT} seconds")
        if returncode > 0 or (returncode and failure is None):
            stderr.seek(0)
            message = stderr.read().decode(errors="replace").strip()
            raise DownloadError(f"dpkg-deb failed: {message or f'exit status {returncode}'}")
        if failure is not None:
            raise DownloadError(f"Invalid deb package {path}: {failure}") from failure


def inspect_package(
    path: Path, expected_name: str | None = None, expected_architecture: str | None = None
) -> Artifact:
    """Read identity and fully decompress both deb archive members."""
    try:
        control = Deb822(io.StringIO(_run(["dpkg-deb", "--field", str(path)]).decode("utf-8")))
        name, version, architecture = (
            control[key] for key in ("Package", "Version", "Architecture")
        )
        if (
            not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", name)
            or not re.fullmatch(r"[A-Za-z0-9.+:~_-]+", version)
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", architecture)
        ):
            raise DownloadError("Unsafe or missing package identity")
        if expected_name is not None and name != expected_name:
            raise DownloadError("Package name does not match expected identity")
        if expected_architecture is not None and architecture not in (expected_architecture, "all"):
            raise DownloadError("Package architecture does not match expected identity")
        for flag in ("--ctrl-tarfile", "--fsys-tarfile"):
            _read_member(path, flag)
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return Artifact(path, name, version, architecture, digest.hexdigest(), path.stat().st_size)
    except DownloadError:
        raise
    except (OSError, ValueError, KeyError, tarfile.TarError) as error:
        raise DownloadError(f"Invalid deb package {path}: {error}") from error


def download(candidate: Candidate, staging_dir: Path) -> Artifact:
    """Return a verified artifact, making it visible only after all checks succeed."""
    directory = Path(staging_dir)
    directory.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".download-", suffix=".part", dir=directory, delete=False
        ) as stream:
            temporary = Path(stream.name)
            os.fchmod(stream.fileno(), 0o644)
            with _open(candidate.url) as response:
                size = 0
                for chunk in iter(lambda: response.read(1024 * 1024), b""):
                    stream.write(chunk)
                    size += len(chunk)
                declared = response.headers.get("Content-Length")
                if declared is not None and size != int(declared):
                    raise DownloadError("Incomplete package response")
            stream.flush()
            os.fsync(stream.fileno())
        artifact = inspect_package(temporary)
        if artifact.name != candidate.name or artifact.architecture not in (
            candidate.architecture,
            "all",
        ):
            raise DownloadError("Downloaded package identity does not match source")
        if candidate.version and artifact.version != candidate.version:
            raise DownloadError("Downloaded package version does not match upstream index")
        if candidate.sha256 and artifact.sha256 != candidate.sha256.lower():
            raise DownloadError("Downloaded package SHA256 mismatch")
        if candidate.size is not None and artifact.size != int(candidate.size):
            raise DownloadError("Downloaded package size mismatch")
        destination = (
            directory
            / artifact.sha256
            / f"{artifact.name}_{artifact.version}_{artifact.architecture}.deb"
        )
        destination.parent.mkdir(exist_ok=True)
        if destination.is_file() and inspect_package(destination).sha256 == artifact.sha256:
            temporary.unlink()
        else:
            temporary.replace(destination)
        temporary = None
        return Artifact(
            destination,
            artifact.name,
            artifact.version,
            artifact.architecture,
            artifact.sha256,
            artifact.size,
        )
    except DownloadError:
        raise
    except (OSError, URLError, ValueError, HTTPException) as error:
        raise DownloadError(f"Cannot download {candidate.url}: {error}") from error
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
