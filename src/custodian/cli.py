"""Command line interface for the repository maintenance workflow."""

import argparse
import json
import logging
import sqlite3
from pathlib import Path

from .config import load_config, upload_config
from .download_stats import default_log_patterns, update_download_stats
from .health import check_health
from .maintenance import Maintenance
from .state import status

DEFAULT_CONFIG = Path("/etc/custodian/maintenance.toml")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser(
        "plan", help="show inventory and retention plan without changing repositories"
    )
    plan.add_argument("--check-upstream", action="store_true")
    run = commands.add_parser("run", help="resume work, fetch due sources, import and publish")
    run.add_argument("--no-fetch", action="store_true")
    run.add_argument("--force-check", action="store_true")
    run.add_argument(
        "--cleanup", action="store_true", help="apply retention after successful maintenance"
    )
    fetch = commands.add_parser("fetch", help="fetch and enqueue packages without importing them")
    fetch.add_argument("--force-check", action="store_true")
    commands.add_parser("publish", help="retry pending publications")
    commands.add_parser("status", help="show persisted task progress")
    health = commands.add_parser(
        "health", help="check maintenance progress, disk and published indexes"
    )
    health.add_argument("--public-url", help="also check this public repository URL over HTTP")
    enqueue = commands.add_parser(
        "enqueue", help="validate and queue a local deb or complete dsc bundle"
    )
    enqueue.add_argument("path", type=Path)
    enqueue.add_argument("--repo", action="append", required=True)
    upload = commands.add_parser(
        "upload", help="validate, import and publish local deb/dsc files immediately"
    )
    upload.add_argument("paths", type=Path, nargs="+")
    upload.add_argument("--repo", action="append", required=True)
    upload.add_argument("--aptly-config", type=Path)
    upload.add_argument("--aptly-binary")
    upload.add_argument("--state-dir", type=Path)
    upload.add_argument("--publish-root", type=Path)
    retry = commands.add_parser(
        "retry", help="recheck a conflicted task after manual investigation"
    )
    retry.add_argument("job")
    cleanup = commands.add_parser(
        "cleanup", help="remove old versions, publish, then collect unreferenced files"
    )
    cleanup.add_argument("--dry-run", action="store_true")
    stats = commands.add_parser(
        "download-stats", help="aggregate APT package downloads from nginx access logs"
    )
    stats.add_argument(
        "--log",
        action="append",
        metavar="PATTERN",
        help="nginx access log path or glob; repeatable "
        "(default: CUSTODIAN_NGINX_LOG or /var/log/nginx/access.log*)",
    )
    stats.add_argument("--state-dir", type=Path)
    stats.add_argument("--publish-root", type=Path)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        if args.command == "upload":
            config = upload_config(
                args.config,
                default_path=DEFAULT_CONFIG,
                aptly_config=args.aptly_config,
                aptly_binary=args.aptly_binary,
                state_dir=args.state_dir,
                publish_root=args.publish_root,
            )
        elif args.command == "download-stats":
            config = upload_config(
                args.config,
                default_path=DEFAULT_CONFIG,
                state_dir=args.state_dir,
                publish_root=args.publish_root,
            )
        else:
            config = load_config(args.config or DEFAULT_CONFIG)
        if args.command == "health":
            result = check_health(config, public_url=args.public_url)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["healthy"] else 1
        if args.command == "download-stats":
            result = update_download_stats(
                args.log or default_log_patterns(),
                config.state_dir,
                config.publish_root / "info",
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        worker = Maintenance(config)
        if args.command == "plan":
            result = worker.preview(args.check_upstream)
        elif args.command == "status":
            result = status(config.state_dir)
        elif args.command == "cleanup":
            result = worker.cleanup_preview() if args.dry_run else worker.cleanup()
        elif args.command == "upload":
            result = worker.upload(args.paths, args.repo)
        elif args.command == "enqueue":
            result = {"job": worker.enqueue(args.path, args.repo)}
        elif args.command == "retry":
            worker.retry(args.job)
            result = {"job": args.job, "retry": True}
        elif args.command == "publish":
            result = worker.run(fetch=False, imports=False)
        elif args.command == "fetch":
            result = worker.run(force=args.force_check, imports=False, publish=False)
        else:
            result = worker.run(
                fetch=not args.no_fetch, force=args.force_check, cleanup=args.cleanup
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result.get("errors") else 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        logging.error("Maintenance failed: %s", error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
