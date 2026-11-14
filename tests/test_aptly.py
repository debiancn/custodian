"""Check command boundaries, inventory decoding and non-destructive cleanup."""

import json
from dataclasses import replace

import pytest

from custodian.aptly import Aptly, Package


@pytest.fixture
def fake(tmp_path, monkeypatch):
    binary = tmp_path / "fake aptly"
    record = tmp_path / "argv.jsonl"
    response = tmp_path / "response.json"
    response.write_text(json.dumps({"stdout": "", "stderr": "", "code": 0}))
    binary.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "with open(os.environ['FAKE_ARGV'], 'a') as stream:\n"
        "    stream.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "response = json.load(open(os.environ['FAKE_RESPONSE']))\n"
        "sys.stdout.write(response['stdout'])\n"
        "sys.stderr.write(response['stderr'])\n"
        "sys.exit(response['code'])\n"
    )
    binary.chmod(0o755)
    monkeypatch.setenv("FAKE_ARGV", str(record))
    monkeypatch.setenv("FAKE_RESPONSE", str(response))
    adapter = Aptly(str(binary), tmp_path / "aptly config.json")

    def set_response(stdout="", stderr="", code=0):
        response.write_text(json.dumps({"stdout": stdout, "stderr": stderr, "code": code}))

    def calls():
        return [json.loads(line) for line in record.read_text().splitlines()]

    return adapter, set_response, calls


def record(**changes):
    data = {
        "key": "Pamd64 demo 1.0-1 aabbccdd",
        "name": "demo",
        "version": "1.0-1",
        "architecture": "amd64",
        "sha256": "a" * 64,
        "filename": 'path with "quotes" and café.deb',
        "size": "123",
    }
    data.update(changes)
    return data


def test_inventory_decodes_package_records_and_source_architecture(fake):
    adapter, respond, calls = fake
    source = record(
        key="Psource demo 1.0-1 abcd", architecture="any all", sha256="", filename="", size="0"
    )
    respond(json.dumps(record()) + "\n" + json.dumps(source) + "\n")
    packages = adapter.inventory("bookworm")
    assert packages[0].identity == ("demo", "1.0-1", "amd64")
    assert packages[0].filename == 'path with "quotes" and café.deb'
    assert packages[0].size == 123
    assert packages[1].architecture == "source"
    assert calls()[0][1:3] == ["repo", "search"]
    assert calls()[0][-1] == "bookworm"
    assert calls()[0][3].startswith('-format={"key":')


def test_empty_inventory(fake):
    adapter, _, _ = fake
    assert adapter.inventory("empty") == []


@pytest.mark.parametrize(
    "response",
    ["not json", "[]", "{}", json.dumps(record(size="bad")), json.dumps(record(sha256="bad"))],
)
def test_malformed_inventory_is_reported(fake, response):
    adapter, respond, _ = fake
    respond(response + "\n")
    with pytest.raises(RuntimeError, match="Invalid aptly inventory"):
        adapter.inventory("bookworm")


def test_repositories_raw_output(fake):
    adapter, respond, calls = fake
    respond("bookworm\nrepository with spaces\n")
    assert adapter.repositories() == ["bookworm", "repository with spaces"]
    assert calls()[0][1:] == ["repo", "list", "-raw"]


def test_mutating_commands_use_literal_arguments_and_cleanup_is_dry_run(fake, tmp_path):
    adapter, _, calls = fake
    path = tmp_path / "odd ; $(touch injected).deb"
    package = Package("key", "demo", "1:2.0~rc1-1", "amd64", "a" * 64, "demo.deb", 1)
    adapter.add("bookworm", path)
    adapter.copy("bookworm", "trixie", package)
    adapter.publish("trixie")
    adapter.cleanup_preview()
    commands = [call[1:] for call in calls()]
    assert commands == [
        ["repo", "add", "bookworm", str(path)],
        [
            "repo",
            "copy",
            "bookworm",
            "trixie",
            "Name (= demo), Version (= 1:2.0~rc1-1), $Architecture (= amd64)",
        ],
        ["publish", "update", "-batch", "trixie"],
        ["db", "cleanup", "-dry-run"],
    ]
    assert not (tmp_path / "injected").exists()
    assert all(
        "-force-replace" not in command and "-force-overwrite" not in command
        for command in commands
    )


def test_error_includes_exit_code_and_output(fake):
    adapter, respond, _ = fake
    respond("partial output", "signing failed", 12)
    with pytest.raises(RuntimeError, match=r"failed \(12\)") as error:
        adapter.publish("trixie")
    assert "partial output" in str(error.value)
    assert "signing failed" in str(error.value)


@pytest.mark.parametrize("repository", ["", "-force-replace", "bad\nrepo"])
def test_invalid_repository_does_not_run(fake, repository):
    adapter, _, _ = fake
    with pytest.raises(ValueError, match="Invalid repository"):
        adapter.inventory(repository)


def test_copy_rejects_query_injection(fake):
    adapter, _, _ = fake
    package = Package("key", "demo", "1.0", "amd64", "", "", 0)
    with pytest.raises(ValueError):
        adapter.copy("bookworm", "trixie", replace(package, name="demo), Name (~ .*)"))


def test_missing_executable_is_reported(tmp_path):
    adapter = Aptly(str(tmp_path / "missing"), tmp_path / "config")
    with pytest.raises(RuntimeError, match="aptly command failed"):
        adapter.repositories()


def test_source_fingerprint_includes_all_files_and_is_order_independent(fake):
    adapter, respond, _ = fake
    first = "a" * 64 + " 3 demo_1.0.orig.tar.xz\n"
    second = "b" * 64 + " 4 demo_1.0.dsc\n"
    source = record(
        key="Psource demo 1.0-1 abcd",
        architecture="any",
        sha256="",
        filename="",
        size="0",
        files_hash="abcd",
        checksums_sha256=first + second,
    )
    respond(json.dumps(source) + "\n")
    package = adapter.inventory("bookworm")[0]
    assert package.files == (("demo_1.0.dsc", 4, "b" * 64), ("demo_1.0.orig.tar.xz", 3, "a" * 64))
    assert package.files_hash == "abcd"
    source["checksums_sha256"] = second + first
    respond(json.dumps(source) + "\n")
    assert adapter.inventory("bookworm")[0].sha256 == package.sha256
    source["checksums_sha256"] = second + first.replace("a" * 64, "c" * 64)
    respond(json.dumps(source) + "\n")
    assert adapter.inventory("bookworm")[0].sha256 != package.sha256


def test_aptly_no_results_is_empty_inventory_only(fake):
    adapter, respond, _ = fake
    respond(stderr="ERROR: no results\n", code=1)
    assert adapter.inventory("empty") == []
    with pytest.raises(RuntimeError):
        adapter.publish("empty")


def test_remove_and_actual_cleanup_use_literal_arguments(fake):
    adapter, _, calls = fake
    package = Package("key", "demo", "1:2.0~rc1-1", "amd64", "a" * 64, "demo.deb", 1)
    adapter.remove("trixie", package)
    adapter.cleanup()
    assert [call[1:] for call in calls()] == [
        [
            "repo",
            "remove",
            "trixie",
            "Name (= demo), Version (= 1:2.0~rc1-1), $Architecture (= amd64)",
        ],
        ["db", "cleanup"],
    ]
    with pytest.raises(ValueError):
        adapter.remove("trixie", replace(package, name="demo), Name (~ .*)"))
