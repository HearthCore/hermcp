"""Health and counters: plugin host crash loops (#242), paused/disabled entries (#243), `last_used` (#245)."""
from __future__ import annotations

import json
import time
from datetime import datetime

from hermcp.adapters import plugin_hosts
from hermcp.keys import KeyStore
from hermcp.scopes import Scopes

from test_approval_requests import make  # noqa: F401 - fixture


def _log(home, *entries):
    """errors.log lines as Hermes writes them: (profile home, seconds ago, what happened)."""
    lines = []
    for where, ago, what in entries:
        at = datetime.fromtimestamp(time.time() - ago).strftime("%Y-%m-%d %H:%M:%S")
        lines.append(f"{at},123 WARNING hermes_cli.plugins: Plugin host for {where} {what}")
    (home / "logs").mkdir(exist_ok=True)
    (home / "logs" / "errors.log").write_text("\n".join(lines) + "\n")


EXIT = "exited (the plugin host for this profile exited (code 1); Hermes restarts it)"


def test_only_a_recent_loop_of_a_named_profile_counts(home):
    dev, old = home / "profiles" / "developer", home / "profiles" / "old"
    _log(home, *[(dev, 5, EXIT)] * 3, *[(old, 3600, EXIT)] * 9, (home, 5, EXIT),
         (home / "profiles" / "foreign", 1, "died 4 times in 600s; not restarting it again (plugins: x)"))
    assert plugin_hosts.crashing(["default", "developer", "old"]) == ["developer"]
    assert plugin_hosts.crashing(["foreign"]) == ["foreign"]


def test_no_log_reports_nothing(home):
    assert plugin_hosts.crashing(["default"]) == []


def test_a_crash_loop_degrades_health_within_the_key_scope(make, home):  # noqa: F811
    """#242: a crash loop names the profile and degrades health and the verdict, only for keys that see it."""
    (home / "profiles" / "other").mkdir(parents=True)
    (home / "gateway_state.json").write_text(json.dumps(
        {"gateway_state": "running", "pid": __import__("os").getpid(), "platforms": {}, "served_profiles": ["default", "other"]}))
    app = make()
    _, admin = app.key("boss", access="admin")
    initial = app.mcp(admin, "ledger", {})["result"]
    assert initial["verdict"] == "ok" and "plugin_host_evidence" not in initial
    with_meta = app.mcp(admin, "ledger", {"_meta": True})["result"]
    assert with_meta["_meta"]["notes"]["plugin_host_evidence"] == "unknown"

    _log(home, *[(home / "profiles" / "other", 2, EXIT)] * 3)
    digest = app.mcp(admin, "ledger", {})["result"]
    assert {"kind": "plugin_host_crash", "count": 1} in digest["attention"]
    gw = app.mcp(admin, "gateway", {})["result"]
    assert gw["health"] == "degraded" and digest["verdict"] == "degraded"
    assert gw["plugin_hosts"] == {"crashing": ["other"], "evidence": "complete"}

    _, mine = app.key("mine", access="read", profiles=["default"])
    assert app.mcp(mine, "ledger", {})["result"]["verdict"] == "ok"
    assert "plugin_hosts" not in app.mcp(mine, "gateway", {})["result"]


def _jobs(home, *jobs):
    (home / "cron").mkdir(exist_ok=True)
    (home / "cron" / "jobs.json").write_text(json.dumps({"jobs": list(jobs)}))


def test_a_paused_job_is_not_a_failure_but_keeps_its_state_in_the_workboard(make, home):  # noqa: F811
    _jobs(home, {"id": "a", "name": "paused-one", "state": "paused", "enabled": False, "last_status": "error"},
          {"id": "b", "name": "off", "enabled": False, "last_status": "error"},
          {"id": "c", "name": "live", "state": "scheduled", "enabled": True, "last_status": "error",
           "last_error": "boom"})
    app = make()
    _, token = app.key(access="read")
    assert {"kind": "failed_cron", "count": 1} in app.mcp(token, "ledger", {})["result"]["attention"]
    out = app.mcp(token, "workboard", {})["result"]
    assert [j["name"] for j in out["failed_cron"]] == ["live"]
    assert out["health"]["verdict"] in ("ok", "degraded", "down")


def test_the_workboard_names_the_profiles_it_leaves_out(make, home):  # noqa: F811
    for i in range(8):
        (home / "profiles" / f"p{i}").mkdir(parents=True)
    app = make()
    _, token = app.key(access="read")
    profiles = app.mcp(token, "workboard", {})["result"]["profiles"]
    assert profiles["shown"] == 6 and profiles["total"] > 8
    assert len(profiles["not_shown"]) == profiles["total"] - 6


def test_every_key_persists_its_own_last_used(tmp_path):
    store = KeyStore(tmp_path / "keys.json")
    a, token_a = store.create("a", Scopes(access="read"))
    b, token_b = store.create("b", Scopes(access="read"))
    assert store.authenticate(token_a) and store.authenticate(token_b)   # same throttle window
    fresh = KeyStore(tmp_path / "keys.json")
    assert fresh.get(a.id).last_used and fresh.get(b.id).last_used
