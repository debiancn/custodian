"""Load maintenance policy without touching an aptly repository."""

import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*\Z")


@dataclass(frozen=True)
class Config:
    state_dir: Path
    aptly_binary: str
    aptly_config: Path
    publish_root: Path
    sources: tuple[dict, ...] = ()

    @property
    def repositories(self):
        return sorted({repo for source in self.sources for repo in source["targets"]})


def load_config(path, *, include_sources=True):
    path = Path(path).resolve()
    with path.open("rb") as stream:
        data = tomllib.load(stream)

    def local(value):
        result = Path(value).expanduser()
        return (path.parent / result).resolve() if not result.is_absolute() else result.resolve()

    aptly = data.get("aptly", {})
    state_dir = local(data.get("state_dir", "/srv/repo/custodian"))
    publish_root = local(aptly.get("publish_root", "/srv/repo/aptly/public"))
    if state_dir.is_relative_to(publish_root):
        raise ValueError("state_dir must be outside the public repository")
    sources = []
    names = set()
    for item in data.get("sources", []) if include_sources else ():
        source = dict(item)
        name = source.get("name", "")
        if not _NAME.fullmatch(name) or name in names:
            raise ValueError(f"Invalid or duplicate source name: {name!r}")
        names.add(name)
        if source.get("kind") not in ("apt", "direct"):
            raise ValueError(f"Invalid source kind: {name}")
        for field in ("packages", "targets"):
            values = source.get(field)
            if (
                not isinstance(values, list)
                or not values
                or any(not isinstance(value, str) or not _NAME.fullmatch(value) for value in values)
            ):
                raise ValueError(f"Invalid {field} for source {name}")
            source[field] = list(dict.fromkeys(values))
        if source["kind"] == "direct" and len(source["packages"]) != 1:
            raise ValueError("A direct source must select exactly one package")
        if not isinstance(source.get("url"), str) or not source["url"]:
            raise ValueError(f"Missing source URL: {name}")
        source.setdefault("architecture", "amd64")
        source.setdefault("check_interval", 86400)
        source.setdefault("keep_versions", 1)
        for field in ("check_interval", "keep_versions"):
            if type(source[field]) is not int or source[field] < 1:
                raise ValueError(f"{field} must be a positive integer: {name}")
        if source["kind"] == "apt":
            if not source.get("keyring"):
                raise ValueError(f"APT source requires a keyring: {name}")
            source["keyring"] = str(local(source["keyring"]))
        sources.append(source)
    return Config(
        state_dir,
        aptly.get("binary", "/usr/bin/aptly"),
        local(aptly.get("config", "/etc/aptly.conf")),
        publish_root,
        tuple(sources),
    )


def upload_config(
    config_path=None,
    *,
    default_path=Path("/etc/custodian/maintenance.toml"),
    aptly_config=None,
    aptly_binary=None,
    state_dir=None,
    publish_root=None,
):
    """Resolve common paths for an immediate upload without requiring source policy."""
    if config_path is not None:
        common = load_config(config_path, include_sources=False)
    elif default_path.is_file():
        common = load_config(default_path, include_sources=False)
    else:
        common = None
    configuration = (
        Path(aptly_config or (common.aptly_config if common else "/etc/aptly.conf"))
        .expanduser()
        .resolve()
    )
    binary = aptly_binary or (common.aptly_binary if common else "/usr/bin/aptly")
    state = (
        Path(state_dir or (common.state_dir if common else "/srv/repo/custodian"))
        .expanduser()
        .resolve()
    )
    if publish_root is not None:
        public = Path(publish_root).expanduser().resolve()
    elif common is not None and aptly_config is None:
        public = common.publish_root
    else:
        with configuration.open(encoding="utf-8") as stream:
            options = json.load(stream)
        root_dir = Path(options.get("rootDir") or "~/.aptly").expanduser()
        if not root_dir.is_absolute():
            raise ValueError("Relative aptly rootDir requires an explicit --publish-root")
        public = root_dir.resolve() / "public"
    if state.is_relative_to(public):
        raise ValueError("state_dir must be outside the public repository")
    return Config(state, binary, configuration, public, ())
