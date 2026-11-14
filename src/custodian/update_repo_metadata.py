"""Generate the static JSON consumed by the existing repository frontend."""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .data_collector import REPO_BASEDIR, parse_debrepo

LOG = logging.getLogger(__name__)


def _documents(repositories):
    documents = {"codename.json": {name: dict(release) for name, release in repositories.items()}}
    for name, release in repositories.items():
        if name == "codename":
            raise ValueError("Suite name 'codename' conflicts with codename.json")
        documents[f"{name}.json"] = release.components
    return {
        name: (
            json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        for name, value in documents.items()
    }


@contextmanager
def _lock(directory):
    # Keep the lock inode in place so independently started processes agree on it.
    with (directory / ".custodian.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("Another metadata update is already running") from error
        yield


def _replace_documents(directory, documents):
    staged = []
    try:
        # Finish every potentially space-consuming write before replacing any JSON.
        for name, content in documents.items():
            target = directory / name
            if target.is_file() and target.read_bytes() == content:
                continue
            fd, temporary = tempfile.mkstemp(prefix=".custodian-", suffix=".tmp", dir=directory)
            temporary = Path(temporary)
            staged.append((temporary, target))
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), 0o644)
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        for temporary, target in staged:
            os.replace(temporary, target)
        if staged:
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        return len(staged)
    finally:
        for temporary, _ in staged:
            temporary.unlink(missing_ok=True)


def update_metadata(repo_dir=REPO_BASEDIR, output_dir=None):
    """Update each JSON atomically; return the number of changed documents."""
    output = Path(output_dir) if output_dir is not None else Path(repo_dir) / "info"
    output.mkdir(parents=True, exist_ok=True)
    with _lock(output):
        # A killed process cannot run its finally block. Reclaim only our staging files.
        for temporary in output.glob(".custodian-*.tmp"):
            if temporary.is_file() or temporary.is_symlink():
                temporary.unlink()
        repositories = parse_debrepo(repo_dir)
        documents = _documents(repositories)
        changed = _replace_documents(output, documents)
    LOG.info("Collected %d suites; updated %d JSON files in %s", len(repositories), changed, output)
    return changed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-dir",
        type=Path,
        default=os.environ.get("CUSTODIAN_REPO_DIR", REPO_BASEDIR),
        help="published repository root (default: %(default)s)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=os.environ.get("CUSTODIAN_INFO_DIR") or None,
        help="JSON destination (default: REPO_DIR/info)",
    )
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s: %(message)s"
    )
    try:
        update_metadata(args.repo_dir, args.output_dir)
    except (OSError, ValueError, RuntimeError, EOFError) as error:
        LOG.error("Metadata update failed: %s", error, exc_info=args.verbose)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
