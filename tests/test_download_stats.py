"""Exercise nginx-log download accounting, rotation handling and the CLI."""

import gzip
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from custodian import cli
from custodian.download_stats import update_download_stats


def access_line(
    path,
    *,
    when="25/Dec/2026:10:00:00 +0800",
    status=200,
    body=100,
    method="GET",
    agent="Debian APT-HTTP/1.3 (2.6.1)",
    address="192.0.2.1",
):
    return f'{address} - - [{when}] "{method} {path} HTTP/1.1" {status} {body} "-" "{agent}"\n'


def package(name, version, architecture, filename, size):
    return {
        "Package": name,
        "Version": version,
        "Architecture": architecture,
        "Filename": filename,
        "Size": str(size),
    }


def write_info(root, packages):
    info = root / "repo" / "info"
    info.mkdir(parents=True)
    (info / "bookworm.json").write_text(json.dumps({"main": {"amd64": packages}}), encoding="utf-8")
    return info


def read_report(info):
    return json.loads((info / "downloads.json").read_text(encoding="utf-8"))


def test_counts_successful_package_requests_and_writes_report(tmp_path):
    info = write_info(
        tmp_path,
        [package("demo", "1.0-1", "amd64", "pool/main/d/demo/demo_1.0-1_amd64.deb", 100)],
    )
    log = tmp_path / "access.log"
    log.write_text(
        access_line("/pool/main/d/demo/demo_1.0-1_amd64.deb")
        + access_line("/pool/main/d/demo/demo_1.0-1_amd64.deb", status=206, body=50)
        + access_line(
            "/pool/main/d/demo/demo_1.0-1_amd64.deb",
            body=40,
            agent="Wget/1.21",
        )
        + access_line(
            "/pool/main/d/demo/demo_1.0-1_amd64.deb",
            body=100,
            agent="Mozilla/5.0 (compatible; Baiduspider/2.0)",
        )
        + access_line("/pool/main/d/demo/demo_1.0-1_amd64.deb", status=404, body=0)
        + access_line("/pool/main/d/demo/demo_1.0-1_amd64.deb", method="HEAD")
        + access_line("/dists/bookworm/InRelease", body=10)
        + access_line("/pool/main/w/wechat-stable/wechat_4.1.13.29_amd64.deb", body=200)
        + access_line("/pool/main/t/ttyd/ttyd_1.7.7-4_amd64.udeb", body=10),
        encoding="utf-8",
    )
    now = datetime(2026, 12, 25, 18, 0, tzinfo=timezone(timedelta(hours=8)))

    result = update_download_stats([str(log)], tmp_path / "state", info, now=now)

    assert result == {
        "logs": 1,
        "periods": 1,
        "days": 1,
        "packages": 2,
        "requests": 3,
        "downloads": 2,
        "bytes": 350,
        "output": str(info / "downloads.json"),
    }
    report = read_report(info)
    assert report["generated"] == "2026-12-25T18:00:00+08:00"
    assert report["first_day"] == report["last_day"] == "2026-12-25"
    assert report["totals"] == {"requests": 3, "downloads": 2, "bytes": 350}
    assert "clients" not in report["totals"]
    assert report["days"]["2026-12-25"]["downloads"] == 2
    demo = report["packages"]["demo"]
    assert (demo["requests"], demo["downloads"], demo["bytes"]) == (2, 1, 150)
    assert demo["versions"]["1.0-1"]["architectures"]["amd64"]["requests"] == 2
    wechat = report["packages"]["wechat"]
    assert wechat["versions"]["4.1.13.29"]["architectures"]["amd64"]["downloads"] == 1
    assert (info / "downloads.json").stat().st_mode & 0o777 == 0o644
    connection = sqlite3.connect(tmp_path / "state" / "downloads.sqlite3")
    try:
        clients = dict(
            connection.execute("SELECT client, SUM(requests) FROM downloads GROUP BY client")
        )
    finally:
        connection.close()
    assert clients == {"apt": 3, "other": 2}


def test_log_rotation_is_idempotent_and_keeps_expired_history(tmp_path):
    info = write_info(
        tmp_path,
        [package("demo", "1.0-1", "amd64", "pool/main/d/demo/demo_1.0-1_amd64.deb", 100)],
    )
    old = tmp_path / "access.log.1"
    old.write_text(
        access_line(
            "/pool/main/d/demo/demo_1.0-1_amd64.deb",
            when="24/Dec/2026:23:59:00 +0800",
        )
        + access_line(
            "/pool/main/d/demo/demo_1.0-1_amd64.deb",
            when="25/Dec/2026:00:10:00 +0800",
        ),
        encoding="utf-8",
    )
    active = tmp_path / "access.log"
    active.write_text(
        access_line(
            "/pool/main/d/demo/demo_1.0-1_amd64.deb",
            when="25/Dec/2026:00:20:00 +0800",
        ),
        encoding="utf-8",
    )
    state = tmp_path / "state"
    pattern = str(tmp_path / "access.log*")

    update_download_stats([pattern], state, info)
    assert read_report(info)["days"]["2026-12-24"]["requests"] == 1
    assert read_report(info)["days"]["2026-12-25"]["requests"] == 2

    old.unlink()
    update_download_stats([pattern], state, info)
    report = read_report(info)
    assert report["days"]["2026-12-24"]["requests"] == 1
    assert report["days"]["2026-12-25"]["requests"] == 2
    assert report["totals"]["requests"] == 3

    old_gz = tmp_path / "access.log.2.gz"
    old_gz.write_bytes(
        gzip.compress(
            access_line(
                "/pool/main/d/demo/demo_1.0-1_amd64.deb",
                when="24/Dec/2026:23:59:00 +0800",
            ).encode()
            + access_line(
                "/pool/main/d/demo/demo_1.0-1_amd64.deb",
                when="25/Dec/2026:00:10:00 +0800",
            ).encode()
        )
    )
    update_download_stats([pattern], state, info)
    assert read_report(info)["totals"]["requests"] == 3

    with active.open("a", encoding="utf-8") as stream:
        stream.write(
            access_line(
                "/pool/main/d/demo/demo_1.0-1_amd64.deb",
                when="25/Dec/2026:01:00:00 +0800",
            )
        )
    update_download_stats([pattern], state, info)
    report = read_report(info)
    assert report["days"]["2026-12-24"]["requests"] == 1
    assert report["days"]["2026-12-25"]["requests"] == 3
    assert report["totals"]["requests"] == 4


def test_index_metadata_wins_and_fallback_handles_retired_names(tmp_path):
    info = write_info(
        tmp_path,
        [
            package(
                "gotop",
                "0.0.0~4.2.0+git",
                "amd64",
                "pool/main/g/gotop/gotop_v4.2.0_linux_amd64.deb",
                300,
            )
        ],
    )
    log = tmp_path / "access.log"
    log.write_text(
        access_line("/pool/main/g/gotop/gotop_v4.2.0_linux_amd64.deb", body=300)
        + access_line("/pool/main/m/marktext/marktext-amd64.deb")
        + access_line("/pool/main/s/sublime-text-dev/sublime-text-dev_3.0.0%2Bb3114-1_i386.deb"),
        encoding="utf-8",
    )
    update_download_stats([str(log)], tmp_path / "state", info)
    packages = read_report(info)["packages"]
    assert set(packages) == {"gotop", "marktext", "sublime-text-dev"}
    assert list(packages["gotop"]["versions"]) == ["0.0.0~4.2.0+git"]
    assert list(packages["marktext"]["versions"]) == ["unknown"]
    assert list(packages["marktext"]["versions"]["unknown"]["architectures"]) == ["unknown"]
    assert list(packages["sublime-text-dev"]["versions"]) == ["3.0.0+b3114-1"]
    assert list(packages["sublime-text-dev"]["versions"]["3.0.0+b3114-1"]["architectures"]) == [
        "i386"
    ]


def test_unusable_logs_fail_loudly(tmp_path):
    with pytest.raises(FileNotFoundError, match="Access log not found"):
        update_download_stats([str(tmp_path / "missing")], tmp_path / "state", tmp_path / "info")
    empty = tmp_path / "access.log"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="No combined-format"):
        update_download_stats([str(empty)], tmp_path / "state", tmp_path / "info")
    empty.write_text("not an access log\n", encoding="utf-8")
    with pytest.raises(ValueError, match="No combined-format"):
        update_download_stats([str(empty)], tmp_path / "state", tmp_path / "info")


def test_cli_uses_common_paths_without_loading_sources(tmp_path, capsys, monkeypatch):
    repo = tmp_path / "public"
    info = repo / "info"
    info.mkdir(parents=True)
    (info / "bookworm.json").write_text(
        json.dumps(
            {
                "main": {
                    "amd64": [
                        package(
                            "demo",
                            "1.0-1",
                            "amd64",
                            "pool/main/d/demo/demo_1.0-1_amd64.deb",
                            100,
                        )
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    log = tmp_path / "access.log"
    log.write_text(access_line("/pool/main/d/demo/demo_1.0-1_amd64.deb"), encoding="utf-8")
    config = tmp_path / "maintenance.toml"
    config.write_text('state_dir = "state"\n[aptly]\npublish_root = "public"\n', encoding="utf-8")
    monkeypatch.setenv("CUSTODIAN_NGINX_LOG", str(log))

    assert cli.main(["--config", str(config), "download-stats"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["downloads"] == 1
    assert result["output"] == str(info / "downloads.json")
    assert (tmp_path / "state" / "downloads.sqlite3").is_file()
