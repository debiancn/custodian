"""Keep loopback HTTP fixtures reachable when pybuild disables external networking."""

import os

import pytest


@pytest.fixture(autouse=True)
def loopback_http(monkeypatch):
    hosts = "127.0.0.1,localhost,::1"
    existing = os.environ.get("no_proxy", os.environ.get("NO_PROXY", ""))
    value = f"{existing},{hosts}" if existing else hosts
    monkeypatch.setenv("no_proxy", value)
    monkeypatch.setenv("NO_PROXY", value)
