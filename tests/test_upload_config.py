"""Standalone upload configuration and command routing."""

import json
from pathlib import Path

import pytest

from custodian import cli
from custodian.config import upload_config


def test_upload_without_toml_uses_existing_aptly_configuration(tmp_path):
    aptly = tmp_path / "aptly.conf"
    root = tmp_path / "aptly"
    aptly.write_text(json.dumps({"rootDir": str(root)}))
    result = upload_config(
        default_path=tmp_path / "absent.toml",
        aptly_config=aptly,
        state_dir=tmp_path / "state",
        aptly_binary="/test/aptly",
    )
    assert result.publish_root == root / "public"
    assert result.aptly_config == aptly
    assert result.aptly_binary == "/test/aptly"
    assert result.sources == ()


def test_upload_reads_common_paths_without_validating_download_sources(tmp_path):
    config = tmp_path / "maintenance.toml"
    config.write_text(
        'state_dir="state"\n[aptly]\nconfig="custom.json"\npublish_root="public"\nbinary="/custom/aptly"\n[[sources]]\nname="invalid source is unused"\n'
    )
    result = upload_config(default_path=config, state_dir=tmp_path / "override")
    assert result.state_dir == tmp_path / "override"
    assert result.aptly_config == tmp_path / "custom.json"
    assert result.publish_root == tmp_path / "public"
    assert result.aptly_binary == "/custom/aptly"
    assert result.sources == ()


def test_aptly_config_override_recomputes_public_root(tmp_path):
    config = tmp_path / "maintenance.toml"
    config.write_text('[aptly]\npublish_root="old-public"\n')
    aptly = tmp_path / "new.json"
    aptly.write_text(json.dumps({"rootDir": str(tmp_path / "new-root")}))
    result = upload_config(default_path=config, aptly_config=aptly)
    assert result.publish_root == tmp_path / "new-root/public"


def test_explicit_missing_toml_does_not_silently_fall_back(tmp_path):
    with pytest.raises(FileNotFoundError):
        upload_config(tmp_path / "missing.toml")


def test_upload_rejects_public_state_directory(tmp_path):
    with pytest.raises(ValueError, match="outside"):
        upload_config(publish_root=tmp_path, state_dir=tmp_path / "state")


def test_upload_cli_bypasses_required_maintenance_toml(monkeypatch):
    calls = []
    settings = object()
    monkeypatch.setattr(cli, "load_config", lambda _: pytest.fail("Unexpected TOML load"))
    monkeypatch.setattr(cli, "upload_config", lambda *args, **kwargs: settings)

    class Worker:
        def __init__(self, config):
            assert config is settings

        def upload(self, paths, targets):
            calls.append((paths, targets))
            return {"errors": []}

    monkeypatch.setattr(cli, "Maintenance", Worker)
    assert cli.main(["upload", "--repo", "trixie", "one.deb", "two.dsc"]) == 0
    assert calls == [([Path("one.deb"), Path("two.dsc")], ["trixie"])]
