"""`tools_list` keeps a listing until the profile's config or plugins change (the CLI cold start is slow)."""
from __future__ import annotations

import os

from hermcp.tools import tools_cfg


def _fake(monkeypatch):
    calls = []
    monkeypatch.setattr(tools_cfg, "_listings", {})
    monkeypatch.setattr(tools_cfg, "cli_text", lambda argv, prof, timeout: calls.append(argv) or f"run {len(calls)}")
    return calls


def test_repeat_is_cached_until_config_changes(home, monkeypatch):
    calls = _fake(monkeypatch)
    assert tools_cfg._listing("default", "cli", False) == ("run 1", 0.0)
    assert tools_cfg._listing("default", "cli", False)[0] == "run 1" and len(calls) == 1
    assert tools_cfg._listing("default", "api_server", False)[0] == "run 2"
    cfg = home / "config.yaml"
    os.utime(cfg, ns=(cfg.stat().st_atime_ns, cfg.stat().st_mtime_ns + 1_000_000_000))
    assert tools_cfg._listing("default", "cli", False)[0] == "run 3"


def test_refresh_and_expiry_ask_again(home, monkeypatch):
    calls = _fake(monkeypatch)
    tools_cfg._listing("default", "cli", False)
    tools_cfg._listing("default", "cli", True)
    assert len(calls) == 2
    monkeypatch.setattr(tools_cfg, "LISTING_TTL", -1.0)
    tools_cfg._listing("default", "cli", False)
    assert len(calls) == 3
