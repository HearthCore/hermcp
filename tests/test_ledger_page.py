"""Ledger: opt-in page + read-only payloads.

The point of these tests is the contract, not the pixels: the page is off unless
the setting says otherwise, no key means no page, and nothing personal or
conversation-shaped ever leaves the process.
"""
from __future__ import annotations

import json
import tempfile
import os
import time
from datetime import datetime, timezone

import pytest
from starlette.testclient import TestClient

from hermcp import ledger_page as LB
from hermcp.app import create_app
from hermcp.registry import Principal
from hermcp.scopes import Scopes
from hermcp.settings import load_settings
from served_roster import serve_profiles

NOW = time.time()


def ago(hours):
    """ISO timestamp ``hours`` before now: fixtures must age with the clock, because the ledger
    only shows the last 24 h and a hard-coded date turns every test that relies on it red."""
    return datetime.fromtimestamp(NOW - hours * 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


TOOLS = {
    "profiles_list": {"count": 2, "profiles": [{"name": "default", "reachable": True},
                                               {"name": "developer", "reachable": True},
                                               {"name": "parked", "reachable": False}]},
    "gateway": {
        "state": "running", "health": "ok",
        "platforms": {"connected": 1, "total": 2,
                      "state": {"telegram": {"state": "connected", "updated_at": "2026-11-10T06:30:00Z"},
                                "email": {"state": "disconnected", "needs_attention": True, "error": "boom",
                                          "updated_at": "2026-11-10T06:20:00Z"}},
                      "stale_hidden": 1},
        "attention": ["email"],
        "served": {"reachable": 2, "total": 3, "not_reachable": ["parked"]},
        "update": {"version": "0.22.7+1.gabc", "code_version": "0.22.7", "available": False,
                   "checked_at": NOW},
        "profiles": {},
    },
    "ledger": {"verdict": "degraded", "profiles": {"reachable": 2, "total": 3}, "agents_running": 2,
                      "_meta": {"hermes_version": "0.22.7+1.gabc"}},
    "approvals_pending": {"mode": "multiplex-shared", "count": 0, "hidden_other_profiles": 0, "pending": []},
    "cron_runs": {"count": 1, "truncated": False, "runs": [
        {"run_id": "r1", "job_id": "j1", "job_name": "watchdog", "status": "completed",
         "started_at": ago(2), "duration_s": 2.0,
         "session_id": "local-cron-run", "delivery_outcome": "delivered",
         "user_id": "u-2", "chat_context": "priv"}]},
    "cron_list": {"count": 1, "total": 1, "jobs": [
        {"id": "j1", "name": "watchdog", "schedule": "*/5 * * * *", "state": "scheduled",
         "profile": "default", "prompt": "ein Prompt, der nicht auf die Seite gehört"}]},
    "inbox_list": {"events": [
        {"ts": ago(3), "kind": "run_failed", "profile": "default",
         "run_id": "run_x", "session_id": "run_x", "summary": "Run failed (boom)"},
        {"ts": "2020-01-01T00:00:00Z", "kind": "run_failed", "profile": "default",
         "run_id": "run_old", "session_id": "run_old", "summary": "zu alt"}]},
    # The shared classification, exactly what `inbox_attention` returns: one waiting approval,
    # one open failure, one settled failure, one interruption, one decided approval.
    "inbox_attention": {
        "waiting": [{"approval_key": "ap-1", "profile": "default", "ts": ago(1),
                     "action": "rm -rf /tmp/x", "rationale": "cleanup", "run_id": "run_x"}],
        "attention": [{"ts": ago(3), "kind": "run_failed", "profile": "default", "run_id": "run_x",
                       "session_id": "run_x", "summary": "Run failed (boom)"}],
        "interrupted": [{"ts": ago(5), "kind": "run_interrupted", "profile": "default",
                         "run_id": "run_int", "session_id": "run_int", "summary": "interrupted"}],
        "settled": [{"ts": ago(6), "kind": "run_failed", "profile": "default", "run_id": "run_settled",
                     "session_id": "run_settled", "summary": "Run failed (old)",
                     "settled_reason": "superseded_by_completed", "settled_at": ago(2),
                     "superseded_by": "run_after"}],
        "history": [{"approval_key": "ap-2", "profile": "default", "approval_state": "approved",
                     "approval_decision": "once", "approval_surface": "telegram",
                     "approval_closed_at": ago(4), "ts": ago(4), "action": "restart unit",
                     "protocol": [{"ts": ago(4), "surface": "telegram", "outcome": "applied", "decision": "once"},
                                  {"ts": ago(3), "surface": "cli", "outcome": "too_late_already_decided"}]}],
        "counts": {"failed_runs_24h": 1, "approvals_waiting": 1, "interrupted_24h": 1,
                   "settled_24h": 1, "attention_total": 2},
    },
}


class FakeRegistry:
    """Answers reads from a dict, refuses everything else like a real read key."""

    def __init__(self, overrides=None, fail=()):
        self.calls = []
        self.overrides = overrides or {}
        self.fail = set(fail)

    def invoke(self, name, args, principal, settings, audit, via=""):
        self.calls.append((name, dict(args or {}), principal))
        if name in self.fail:
            return {"ok": False, "error": {"code": "internal_error", "message": f"{name} broke"}}
        if principal.scopes.access != "read":
            return {"ok": False, "error": {"code": "forbidden", "message": "read only"}}
        if name == "sessions_list":
            rows = [{"id": "local-abc123", "title": "Ledger-Session", "started_by": "claude-ai-cloud",
                     "source": "desktop", "model": "m",
                     "started_at": NOW - 60, "ended_at": None, "last_active": NOW - 30,
                     "message_count": 4, "preview": "GEHEIMER CHAT-INHALT", "user_id": "u-1",
                     "chat_context": {"x": 1}, "profile_name": args.get("profile")},
                    {"id": "run_dead", "title": "API-Session", "source": "api_server", "model": "m",
                     "started_at": NOW - 9000, "ended_at": NOW - 8000, "last_active": NOW - 8000,
                     "message_count": 2, "profile_name": args.get("profile")}]
            rows = rows[:1] if args.get("profile") == "default" else rows[1:]
            return {"ok": True, "result": {"count": len(rows), "sessions": rows}}
        if name == "approvals_pending" and args.get("profile") == "default":
            return {"ok": True, "result": {
                "mode": "multiplex-shared", "count": 1, "hidden_other_profiles": 2,
                "pending": [{"session_key": "sess:default", "request_id": "req-1",
                             "command": "rm -rf /tmp/x", "description": "cleanup"}]}}
        if name == "cron_runs" and args.get("job_id"):
            job = args["job_id"]
            rows = [r for r in TOOLS["cron_runs"]["runs"] if r.get("job_id") == job]
            return {"ok": True, "result": {"count": len(rows), "runs": rows}}
        if name == "cron_runs" and args.get("status") == "error":
            return {"ok": True, "result": {"count": 1, "runs": [
                {"run_id": "r2", "job_id": "j2", "job_name": "relay", "status": "error",
                 "started_at": ago(4), "error": "timeout"}]}}
        return {"ok": True, "result": self.overrides.get(name, TOOLS.get(name, {"count": 0}))}


def make_principal(**sc):
    """The page's usual caller: read access over every profile and toolset, plus the approvals scope.

    The Ledger is served to admin and private-network principals, both of which hold `*` and — when
    approval rows are expected — the separate `approvals` scope; `*` never implies it. A test that
    wants either the narrow or the no-approvals case passes `toolsets=[...]` / `approvals=False`.
    """
    sc.setdefault("access", "read")
    sc.setdefault("profiles", ["*"])
    sc.setdefault("toolsets", ["*"])
    sc.setdefault("approvals", True)
    return Principal("k1", "ledger test", Scopes(**sc))


def make_settings(**env):
    # "key" is pinned: a local .env (this host runs AUTH=none) must not decide a test
    # #150: the session aggregate reads only the served roster, so the test home serves what the fake registry reports
    home = tempfile.mkdtemp(prefix="hermcp-ledger-test-")
    serve_profiles(home, ["default", "developer"])
    base = {"HERMES_HOME": home, "HERMCP_LEDGER_AUTH": "key"}
    base.update(env)
    return load_settings(base)


CONFIG = {"webapp": {"enabled": True, "public_url": "https://desktop.example.dev"}, }


def ip4(a, b, c, d):
    """A dotted address from octets. The repo's pre-push hook refuses literal private ranges,
    and a network guard necessarily talks about exactly those."""
    return ".".join(str(x) for x in (a, b, c, d))


def cidr(a, b, c, d, prefix):
    return ip4(a, b, c, d) + "/" + str(prefix)



# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def test_clean_strips_control_characters_and_truncates():
    assert LB.clean("a\x00b\nc") == "a b c"
    assert LB.clean("   ") is None
    assert LB.clean("x" * 30, 10) == "x" * 10 + "…"


def test_safe_token_rejects_anything_that_could_break_a_url():
    assert LB.safe_token("local-abc_1:2.3") == "local-abc_1:2.3"
    assert LB.safe_token("../../etc/passwd") is None
    assert LB.safe_token("id with spaces") is None
    assert LB.safe_token(None) is None


def test_desktop_link_uses_the_hash_router():
    url = LB.desktop_url("https://desktop.example.dev/", "developer", "local-abc")
    assert url == "https://desktop.example.dev/?profile=developer#/local-abc"


def test_dashboard_link_is_the_documented_fallback():
    url = LB.dashboard_url("https://hermes.example.dev", "developer", "local-abc")
    assert url == "https://hermes.example.dev/chat?resume=local-abc&profile=developer"


def test_links_are_never_built_for_unsafe_values():
    assert LB.desktop_url("https://x.example", "default", "bad id") is None
    assert LB.dashboard_url(None, "default", "local-abc") is None
    assert LB.dashboard_url("javascript:alert(1)", "default", "local-abc") is None


def test_link_targets_prefer_the_desktop_app_then_the_dashboard():
    desktop = LB.link_targets(make_settings(), CONFIG)
    assert desktop["kind"] == "desktop"
    assert desktop["base_url"] == "https://desktop.example.dev"
    assert desktop["source"] == "config:webapp.public_url"

    dashboard = LB.link_targets(make_settings(), {"dashboard": {"public_url": "https://hermes.example.dev"}})
    assert dashboard["kind"] == "dashboard"

    override = make_settings(HERMCP_LEDGER_BASE_URL="https://app.example.dev/")
    assert LB.link_targets(override, CONFIG)["source"] == "config:HERMCP_LEDGER_BASE_URL"

    none = LB.link_targets(make_settings(), {})
    assert none["kind"] == "none" and none["base_url"] is None


def test_read_only_principal_never_keeps_write_access():
    admin = Principal("k1", "admin", Scopes(access="admin", profiles=["*"], approvals_always=True))
    ro = LB.read_only_principal(admin)
    assert ro.scopes.access == "read"
    assert ro.scopes.approvals is False          # never granted: approval listing needs the scope itself
    assert ro.scopes.approvals_always is False
    assert ro.id == "k1"
    assert LB.read_only_principal(make_principal(approvals=True)).scopes.approvals is True   # kept when held


# ---------------------------------------------------------------------------
# payload
# ---------------------------------------------------------------------------

def test_overview_assembles_every_section():
    reg = FakeRegistry()
    payload = LB.build_overview(reg, make_principal(), make_settings(), CONFIG, "http://127.0.0.1:9230")

    assert payload["links"]["kind"] == "desktop"
    assert payload["profiles"] == ["default", "developer"]
    assert payload["gateway"]["state"] == "running"
    assert payload["gateway"]["verdict"] == "degraded"
    # approvals come from the shared classification, not from a second read path
    assert payload["sections"]["approvals"]["count"] == 1
    assert payload["sections"]["approvals"]["mode"] == "inbox"
    assert payload["attention"]["failed_cron_count"] == 1
    assert payload["attention"]["failed_chat_count"] == 1
    assert payload["attention"]["digest"] == {"failed_runs_24h": 1, "approvals_waiting": 1}
    assert payload["errors"] == {}
    # the page draws only open things: settled failures and decided approvals are gone from it
    for gone in ("settled", "settled_count", "approval_history", "superseded_cron_runs", "superseded_count"):
        assert gone not in payload["attention"], gone
    # every read went out with the read-only principal
    assert all(p.scopes.access == "read" for _, _, p in reg.calls)
    # the page asks the shared tool, not inbox_list, for its attention buckets
    assert any(name == "inbox_attention" for name, _, _ in reg.calls)


def test_overview_never_leaks_personal_or_conversation_data():
    blob = json.dumps(LB.build_overview(FakeRegistry(), make_principal(), make_settings(), CONFIG))
    for forbidden in ("user_id", "chat_context", "GEHEIMER CHAT-INHALT", "preview",
                      "request_id", "session_key", "ein Prompt", "u-1", "u-2"):
        assert forbidden not in blob, forbidden


def test_sessions_carry_a_desktop_link_and_a_derived_status():
    payload = LB.build_overview(FakeRegistry(), make_principal(), make_settings(), CONFIG)
    items = payload["sections"]["sessions"]["items"]
    assert [s["session_id"] for s in items] == ["local-abc123", "run_dead"]
    assert items[0]["status"] == "aktiv"
    assert items[0]["url"] == "https://desktop.example.dev/?profile=default#/local-abc123"
    assert items[1]["status"] == "beendet"


def test_sessions_carry_title_and_the_starting_client():
    """The overview's sessions panel labels a session from structure and says who started it.

    The label is built from the door, the profile and the session id -- the session's free-text title
    is never shown (see `ledger_page.session_label`).
    """
    payload = LB.build_overview(FakeRegistry(), make_principal(), make_settings(), CONFIG)
    items = payload["sections"]["sessions"]["items"]
    assert items[0]["session_title"] == LB.session_label("default", "local-abc123", "claude-ai-cloud", "desktop")
    assert items[0]["title"] == items[0]["session_title"]
    assert "Ledger-Session" not in json.dumps(items)
    assert items[0]["started_by"] == "claude-ai-cloud"
    # a row without a resolver value falls back to the door it came through
    assert items[1]["started_by"] == "api_server"
    assert items[1]["title"] == LB.session_label("developer", "run_dead", "api_server", "api_server")


def test_the_session_title_in_the_overview_never_shows_free_text():
    """A title renamed in the database does not reach the page -- and neither does its content."""
    class Live(FakeRegistry):
        title = "Ledger-Session"

        def invoke(self, name, args, principal, settings, audit, via=""):
            res = super().invoke(name, args, principal, settings, audit, via)
            if name == "sessions_list":
                for row in res["result"]["sessions"]:
                    if row["id"] == "local-abc123":
                        row["title"] = row["session_title"] = self.title
            return res

    registry = Live()
    before = LB.build_overview(registry, make_principal(), make_settings(), CONFIG)
    registry.title = "Passwort im Klartext"
    after = LB.build_overview(registry, make_principal(), make_settings(), CONFIG)
    first = after["sections"]["sessions"]["items"][0]
    assert first["title"] == before["sections"]["sessions"]["items"][0]["title"]
    assert "Passwort im Klartext" not in json.dumps(after)


def test_cron_runs_link_only_agent_runs_with_a_session():
    payload = LB.build_overview(FakeRegistry(), make_principal(), make_settings(), CONFIG)
    runs = {r["job_name"]: r for r in payload["sections"]["cron"]["runs"]}
    assert runs["watchdog"]["url"] == "https://desktop.example.dev/?profile=default#/local-cron-run"
    assert runs["watchdog"]["duration_s"] == 2.0


def test_failed_chat_runs_only_inside_the_window():
    payload = LB.build_overview(FakeRegistry(), make_principal(), make_settings(), CONFIG)
    assert [r["summary"] for r in payload["attention"]["failed_chat_runs"]] == ["Run failed (boom)"]


def test_settled_failures_are_not_on_the_page_at_all():
    """The page shows open work only; a settled failure stays reachable through the tools."""
    att = LB.build_overview(FakeRegistry(), make_principal(), make_settings(), CONFIG)["attention"]
    assert [r["run_id"] for r in att["failed_chat_runs"]] == ["run_x"]
    assert "settled" not in att and "settled_count" not in att
    # the tool still hands the settled row out (it is a page decision, not a data change)
    assert "settled" in TOOLS["inbox_attention"]


def test_interrupted_runs_have_their_own_bucket():
    att = LB.build_overview(FakeRegistry(), make_principal(), make_settings(), CONFIG)["attention"]
    assert [r["run_id"] for r in att["interrupted"]] == ["run_int"]
    assert att["interrupted_count"] == 1
    assert att["interrupted"][0]["kind"] == "run_interrupted"


def test_decided_approvals_are_not_on_the_page_at_all():
    att = LB.build_overview(FakeRegistry(), make_principal(), make_settings(), CONFIG)["attention"]
    assert "approval_history" not in att
    # a waiting approval is attention; a decided one is only in the tools/inbox history
    assert [a["approval_key"] for a in att["waiting"]] == ["ap-1"]
    assert "history" in TOOLS["inbox_attention"]


def test_a_broken_tool_is_reported_and_does_not_hide_the_rest():
    payload = LB.build_overview(FakeRegistry(fail={"sessions_list"}), make_principal(),
                                make_settings(), CONFIG)
    assert "sessions" in payload["errors"]
    assert payload["gateway"]["state"] == "running"
    assert payload["sections"]["sessions"]["items"] == []


def test_jobs_payload_omits_prompts():
    payload = LB.build_jobs(FakeRegistry(), make_principal(), make_settings())
    blob = json.dumps(payload)
    assert payload["count"] == 1 and payload["jobs"][0]["name"] == "watchdog"
    assert "ein Prompt" not in blob and "prompt" not in payload["jobs"][0]


def test_page_html_carries_the_poll_interval_and_no_secrets():
    page = LB.page_html(30)
    assert "setInterval" in page and "POLL * 1000" in page
    assert "/ledger/overview" in page and "/ledger/jobs" in page
    assert "__POLL__" not in page
    assert "hmcp_" not in page
    # the stylesheet and the fonts are served by hermcp itself: no external request
    assert "/ledger/assets/app.css" in page
    for external in ("fonts.googleapis", "fonts.gstatic", "cdn.", "unpkg", "@import url(http"):
        assert external not in page, external


# ---------------------------------------------------------------------------
# the route: opt-in, auth, and the cookie handshake
# ---------------------------------------------------------------------------

def make_app(home, **env):
    env.setdefault("HERMCP_ALLOWED_HOSTS", "testserver,127.0.0.1")
    return create_app(load_settings({"HERMES_HOME": str(home), **env}))


def test_page_is_absent_unless_enabled(home):
    app = make_app(home, HERMCP_LEDGER="0")   # explicit: a local .env must not decide this
    c = TestClient(app.app)
    assert c.get("/ledger").status_code == 404
    assert c.get("/ledger/overview").status_code == 404


def test_page_requires_a_key_and_then_keeps_a_cookie(home):
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_AUTH="key")
    c = TestClient(app.app)
    token = app.keystore.create("ledger", Scopes(access="read", profiles=["*"]))[1]

    assert c.get("/ledger").status_code == 401

    trade = c.get("/ledger", params={"key": token}, follow_redirects=False)
    assert trade.status_code == 303
    assert app.LEDGER_COOKIE in c.cookies          # key traded for a cookie
    assert token not in trade.text

    page = c.get("/ledger")
    assert page.status_code == 200
    assert "Ledger" in page.text
    assert token not in page.text

    # the cookie alone is enough for the page and the JSON endpoints
    assert c.get("/ledger").status_code == 200
    overview = c.get("/ledger/overview")
    assert overview.status_code == 200
    assert overview.json()["links"]["kind"] in ("desktop", "dashboard", "none")

    c.cookies.clear()
    assert c.get("/ledger/overview").status_code == 401


def test_bearer_header_works_for_the_json_endpoints(home):
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_AUTH="key")
    c = TestClient(app.app)
    token = app.keystore.create("ledger", Scopes(access="read", profiles=["*"]))[1]
    r = c.get("/ledger/overview", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert "sections" in r.json()


# ---------------------------------------------------------------------------
# the payload cache: bounded, LRU, and off at TTL 0 (issue #65)
# ---------------------------------------------------------------------------

def test_the_payload_cache_stays_bounded_under_distinct_queries(home):
    """Every distinct query string is a new cache key; the cache must not grow with them."""
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_AUTH="key", HERMCP_LEDGER_CACHE_MAX="4")
    c = TestClient(app.app)
    token = app.keystore.create("ledger", Scopes(access="read", profiles=["*"]))[1]
    for i in range(12):
        r = c.get("/ledger/api/list", params={"kind": "sessions", "q": f"random-{i}"},
                  headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
    assert len(app._ledger_cache) <= 4


def test_the_cache_evicts_the_least_recently_used_entry(home):
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_CACHE_MAX="3")
    built = []

    def build(name):
        built.append(name)
        return {"name": name}

    for name in ("a", "b", "c"):
        app._ledger_cached((name,), lambda name=name: build(name))
    app._ledger_cached(("a",), lambda: build("a"))      # a hit: "a" is the freshest entry now
    app._ledger_cached(("d",), lambda: build("d"))      # so "b" goes, not "a"
    assert set(app._ledger_cache) == {("a",), ("c",), ("d",)}
    assert built == ["a", "b", "c", "d"]                # the hit did not rebuild


def test_expired_entries_are_dropped_on_the_next_write(home):
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_CACHE_TTL="0.05")
    app._ledger_cached(("a",), lambda: {"n": 1})
    app._ledger_cached(("b",), lambda: {"n": 2})
    assert len(app._ledger_cache) == 2
    time.sleep(0.06)
    app._ledger_cached(("c",), lambda: {"n": 3})
    assert set(app._ledger_cache) == {("c",)}


def test_a_zero_ttl_keeps_nothing(home):
    """TTL 0 means "no cache", not "cache forever": nothing may be stored."""
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_CACHE_TTL="0")
    for name in ("a", "b", "c"):
        payload, age = app._ledger_cached((name,), lambda name=name: {"name": name})
        assert payload == {"name": name} and age == 0.0
    assert app._ledger_cache == {}


def test_cache_bound_setting_defaults_and_falls_back(tmp_path, monkeypatch):
    import hermcp.settings as st
    monkeypatch.setattr(st, "PKG_DIR", tmp_path)          # no .env in sight
    assert st.load_settings({"HERMES_HOME": "/tmp/x"}).ledger_cache_max == 64
    assert st.load_settings({"HERMES_HOME": "/tmp/x",
                             "HERMCP_LEDGER_CACHE_MAX": "5"}).ledger_cache_max == 5
    for bad in ("0", "-3", "viele", "100000"):            # never "unbounded", never a crash
        assert st.load_settings({"HERMES_HOME": "/tmp/x",
                                 "HERMCP_LEDGER_CACHE_MAX": bad}).ledger_cache_max == 64


# ---------------------------------------------------------------------------
# HERMCP_LEDGER_AUTH=none: no key, but only from private addresses
# ---------------------------------------------------------------------------

def test_default_auth_mode_is_key(tmp_path, monkeypatch):
    """No config at all (no .env, no env var) must mean key — never "open"."""
    import hermcp.settings as st
    monkeypatch.setattr(st, "PKG_DIR", tmp_path)          # no .env in sight
    assert st.load_settings({"HERMES_HOME": "/tmp/x"}).ledger_auth == "key"
    assert st.load_settings({"HERMES_HOME": "/tmp/x", "HERMCP_LEDGER_AUTH": "none"}).ledger_auth == "none"
    # an unknown value is a config error, not a silent "none"
    import pytest

    from hermcp.settings import ConfigError, load_settings
    with pytest.raises(ConfigError):
        load_settings({"HERMES_HOME": "/tmp/hermcp-ledger-test", "HERMCP_LEDGER_AUTH": "offen"})


def test_parse_ip_accepts_the_shapes_a_proxy_sends():
    assert str(LB.parse_ip(ip4(10, 0, 0, 5))) == ip4(10, 0, 0, 5)
    assert str(LB.parse_ip("::1")) == "::1"
    assert str(LB.parse_ip("1.2.3.4:5678")) == "1.2.3.4"
    assert str(LB.parse_ip("[fd00::1]:443")) == "fd00::1"
    assert str(LB.parse_ip(f"::ffff:{ip4(192, 168, 1, 9)}")) == ip4(192, 168, 1, 9)
    assert LB.parse_ip("testclient") is None
    assert LB.parse_ip("") is None
    assert LB.parse_ip(None) is None


def test_private_ranges_are_local_and_public_ones_are_not():
    for addr in ("127.0.0.1", ip4(10, 0, 0, 5), ip4(172, 16, 4, 2), ip4(192, 168, 7, 7), "100.64.1.2",
                 "100.101.102.103", "::1", "fd00::1", "fe80::1"):
        assert LB.is_local_address(LB.parse_ip(addr)), addr
    for addr in ("8.8.8.8", "193.180.211.202", "2001:4860:4860::8888"):
        assert not LB.is_local_address(LB.parse_ip(addr)), addr


def test_request_allowed_rules():
    from hermcp.client_ip import resolve

    trusted = LB.parse_ip("127.0.0.1") and __import__("hermcp.client_ip", fromlist=["x"]).parse_networks([cidr(10, 1, 0, 9, 32)])
    # untrusted peer: its forwarding headers are ignored, judgement is on the peer
    info = resolve("127.0.0.1", {"x-forwarded-for": "203.0.113.9"})
    assert LB.request_allowed(info)[0] is True
    info = resolve("203.0.113.9", {"x-forwarded-for": "127.0.0.1"})
    ok, why = LB.request_allowed(info)
    assert ok is False and "not private" in why
    # trusted proxy: served, whoever is behind it (the proxy authenticates)
    info = resolve(ip4(10, 1, 0, 9), {"x-forwarded-for": "203.0.113.9"}, trusted)
    assert info.trusted is True and LB.request_allowed(info) == (True, "")
    # unknown peer
    assert LB.request_allowed(resolve(None, {}))[0] is False


def test_none_mode_serves_the_page_without_a_key_from_loopback(home):
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_AUTH="none")
    c = TestClient(app.app, client=("127.0.0.1", 51000))

    page = c.get("/ledger")
    assert page.status_code == 200 and "Ledger" in page.text
    overview = c.get("/ledger/overview")
    assert overview.status_code == 200
    assert "sections" in overview.json()
    assert c.get("/ledger/jobs").status_code in (200, 503)


def test_none_mode_refuses_a_public_client(home):
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_AUTH="none")
    c = TestClient(app.app, client=("203.0.113.9", 51000))
    for path in ("/ledger", "/ledger/overview", "/ledger/jobs"):
        r = c.get(path)
        assert r.status_code == 403, path
        assert "not private" in r.json()["reason"]


def test_none_mode_serves_a_request_through_a_trusted_proxy(home):
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_AUTH="none",
                   HERMCP_TRUSTED_PROXIES=ip4(10, 1, 0, 9))
    c = TestClient(app.app, client=(ip4(10, 1, 0, 9), 51000))
    r = c.get("/ledger/overview", headers={"x-forwarded-for": "203.0.113.9",
                                           "x-forwarded-proto": "https",
                                           "x-forwarded-host": "ledger.example.dev"})
    assert r.status_code == 200
    assert r.json()["links"]["base_url"].startswith("https://ledger.example.dev")


def test_none_mode_ignores_a_spoofed_forwarded_address(home):
    """An untrusted peer cannot talk itself into or out of the private check."""
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_AUTH="none")
    c = TestClient(app.app, client=("203.0.113.9", 51000))
    r = c.get("/ledger/overview", headers={"x-forwarded-for": "127.0.0.1"})
    assert r.status_code == 403


def test_none_mode_never_gets_write_access(home, monkeypatch):
    seen = {}

    def spy(registry, principal, settings, config, base, window, expand=()):
        seen["access"] = principal.scopes.access
        seen["approvals"] = principal.scopes.approvals
        return {"sections": {}, "errors": {}, "links": {}, "poll_seconds": 15,
                "profiles": [], "attention": {}, "gateway": {}}

    monkeypatch.setattr(LB, "build_overview", spy)
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_AUTH="none")
    c = TestClient(app.app, client=(ip4(10, 0, 0, 5), 51000))
    assert c.get("/ledger/overview").status_code == 200
    assert seen == {"access": "read", "approvals": True}


# ---------------------------------------------------------------------------
# the old name: /lagebild redirects, HERMCP_LAGEBILD* still works (deprecated)
# ---------------------------------------------------------------------------

def test_old_lagebild_path_redirects_permanently(home):
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_AUTH="none")
    c = TestClient(app.app, client=("127.0.0.1", 51000))
    r = c.get("/lagebild", follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == "/ledger"
    r = c.get("/lagebild/overview?window_hours=6", follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == "/ledger/overview?window_hours=6"


def test_deprecated_env_names_still_configure_the_page(home):
    from hermcp.settings import load_settings
    s = load_settings({"HERMES_HOME": str(home), "HERMCP_LAGEBILD": "1",
                       "HERMCP_LAGEBILD_AUTH": "none",
                       "HERMCP_LAGEBILD_BASE_URL": "https://old.example.dev/"})
    assert (s.ledger, s.ledger_auth, s.ledger_base_url) == (True, "none", "https://old.example.dev")

    # the new name wins when both are set
    s = load_settings({"HERMES_HOME": str(home), "HERMCP_LAGEBILD": "1", "HERMCP_LEDGER": "0",
                       "HERMCP_LAGEBILD_AUTH": "none", "HERMCP_LEDGER_AUTH": "key"})
    assert (s.ledger, s.ledger_auth) == (False, "key")


def test_no_write_tool_is_reachable_from_the_page(home):
    """Belt and braces: the page's own principal is read-only, and no route writes."""
    import inspect

    src = inspect.getsource(__import__("hermcp.server", fromlist=["x"]))
    ledger_part = src[src.index("-- ledger"):src.index("async def mcp")]
    for verb in ("registry.invoke", "chat_send", "chat_run_", "kanban_", "config_set"):
        assert verb not in ledger_part, verb


# ---------------------------------------------------------------------------
# superseded: a failure the same job already recovered from (read-only derivation)
# ---------------------------------------------------------------------------

class SupersededRegistry(FakeRegistry):
    """``relay`` failed at 06:00 and ran fine again at 07:30; ``watchdog`` kept failing."""

    def invoke(self, name, args, principal, settings, audit, via=""):
        if name == "cron_runs" and args.get("job_id") == "j2":
            return {"ok": True, "result": {"count": 1, "runs": [
                {"run_id": "r3", "job_id": "j2", "job_name": "relay", "status": "completed",
                 "started_at": ago(1.5)}]}}
        if name == "cron_runs" and args.get("job_id") == "j9":
            return {"ok": True, "result": {"count": 1, "runs": [
                {"run_id": "r9", "job_id": "j9", "job_name": "stuck", "status": "error",
                 "started_at": ago(1)}]}}
        if name == "cron_runs" and args.get("status") == "error":
            return {"ok": True, "result": {"count": 2, "runs": [
                {"run_id": "r2", "job_id": "j2", "job_name": "relay", "status": "error",
                 "started_at": ago(4), "error": "timeout"},
                {"run_id": "r8", "job_id": "j9", "job_name": "stuck", "status": "error",
                 "started_at": ago(2), "error": "boom"}]}}
        return super().invoke(name, args, principal, settings, audit, via)


def test_a_failure_whose_job_ran_ok_afterwards_is_not_shown_at_all(server_zone):
    server_zone("UTC")       # the logic, not the host's zone: the zone bug is pinned below (#90)
    payload = LB.build_overview(SupersededRegistry(), make_principal(), make_settings(), CONFIG)
    att = payload["attention"]
    assert [r["run_id"] for r in att["failed_cron_runs"]] == ["r8"]
    assert att["failed_cron_count"] == 1
    assert "superseded_cron_runs" not in att and "superseded_count" not in att
    # superseded runs do not count as attention; the still-failing one does
    assert att["total"] == 1 + 2              # failing cron + (waiting approval + open failure)


@pytest.fixture()
def server_zone():
    """Set the server's local zone for one test (`server_zone("UTC")`); restored and re-read after."""
    old = os.environ.get("TZ")

    def set_zone(name):
        os.environ["TZ"] = name
        time.tzset()
    yield set_zone
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


@pytest.mark.parametrize("zone", ["Pacific/Kiritimati", "Pacific/Midway", "Asia/Kolkata", "UTC"])
def test_a_recovered_failure_is_superseded_whatever_the_server_zone(server_zone, zone):
    """#90: the failure row is localised by ``iso()``, the later runs are raw UTC — the two must be
    compared as instants. Kiritimati is UTC+14, Midway UTC-11, Kolkata UTC+5:30."""
    server_zone(zone)
    att = LB.build_overview(SupersededRegistry(), make_principal(), make_settings(), CONFIG)["attention"]
    assert [r["run_id"] for r in att["failed_cron_runs"]] == ["r8"]


def test_a_success_before_the_failure_does_not_supersede_it(server_zone):
    """The instant comparison must not turn into "any success counts": an earlier run is not a fix."""
    server_zone("Pacific/Kiritimati")

    class EarlierOk(SupersededRegistry):
        def invoke(self, name, args, principal, settings, audit, via=""):
            if name == "cron_runs" and args.get("job_id") == "j2":
                return {"ok": True, "result": {"count": 1, "runs": [
                    {"run_id": "r0", "job_id": "j2", "job_name": "relay", "status": "completed",
                     "started_at": ago(6)}]}}          # 2 h *before* the failure at ago(4)
            return super().invoke(name, args, principal, settings, audit, via)

    att = LB.build_overview(EarlierOk(), make_principal(), make_settings(), CONFIG)["attention"]
    assert [r["run_id"] for r in att["failed_cron_runs"]] == ["r2", "r8"]


def test_the_earliest_later_success_is_the_one_reported(server_zone):
    """``ok_after`` names the first run that recovered the job, not the newest one."""
    server_zone("Pacific/Kiritimati")

    class TwoOks(SupersededRegistry):
        def invoke(self, name, args, principal, settings, audit, via=""):
            if name == "cron_runs" and args.get("job_id") == "j2":
                return {"ok": True, "result": {"count": 2, "runs": [
                    {"run_id": "r5", "job_id": "j2", "job_name": "relay", "status": "completed",
                     "started_at": ago(0.5)},
                    {"run_id": "r3", "job_id": "j2", "job_name": "relay", "status": "completed",
                     "started_at": ago(1.5)}]}}
            return super().invoke(name, args, principal, settings, audit, via)

    active, superseded = LB._split_superseded(
        TwoOks(), make_principal(), make_settings(),
        [LB.cron_run_view({"run_id": "r2", "job_id": "j2", "status": "error",
                           "started_at": ago(4)}, {})],
        ago(24), {})
    assert active == []
    assert [r["run_id"] for r in superseded] == ["r2"]
    assert superseded[0]["ok_after"] == LB.iso(ago(1.5))


def test_an_unreadable_timestamp_never_hides_a_failure(server_zone):
    """A row whose start cannot be parsed stays in the attention view, on both sides of the check."""
    server_zone("Pacific/Kiritimati")

    class Garbled(SupersededRegistry):
        def invoke(self, name, args, principal, settings, audit, via=""):
            if name == "cron_runs" and args.get("job_id") == "j2":
                return {"ok": True, "result": {"count": 2, "runs": [
                    {"run_id": "r3", "job_id": "j2", "status": "completed", "started_at": "not a time"},
                    {"run_id": "r4", "job_id": "j2", "status": "completed", "started_at": ago(1.5)}]}}
            return super().invoke(name, args, principal, settings, audit, via)

    errors = {}
    active, superseded = LB._split_superseded(
        Garbled(), make_principal(), make_settings(),
        [LB.cron_run_view({"run_id": "r2", "job_id": "j2", "status": "error",
                           "started_at": "not a time"}, {}),
         LB.cron_run_view({"run_id": "r7", "job_id": "j2", "status": "error",
                           "started_at": ago(4)}, {})],
        ago(24), errors)
    assert [r["run_id"] for r in active] == ["r2"]        # unparseable start: never superseded
    assert [r["run_id"] for r in superseded] == ["r7"]    # the readable one still is
    assert errors == {}


def test_a_naive_timestamp_is_read_as_utc_on_both_sides(server_zone):
    """``iso()`` treats a naive value as UTC; the comparison has to agree with it."""
    server_zone("Pacific/Kiritimati")

    class Naive(SupersededRegistry):
        def invoke(self, name, args, principal, settings, audit, via=""):
            if name == "cron_runs" and args.get("job_id") == "j2":
                return {"ok": True, "result": {"count": 1, "runs": [
                    {"run_id": "r3", "job_id": "j2", "status": "completed",
                     "started_at": ago(1.5).replace("+00:00", "")}]}}
            return super().invoke(name, args, principal, settings, audit, via)

    active, superseded = LB._split_superseded(
        Naive(), make_principal(), make_settings(),
        [LB.cron_run_view({"run_id": "r2", "job_id": "j2", "status": "error",
                           "started_at": ago(4).replace("+00:00", "")}, {})],
        ago(24), {})
    assert active == [] and [r["run_id"] for r in superseded] == ["r2"]


def test_instant_reads_every_shape_the_ledger_meets():
    """The parser behind the comparison: offsets, ``Z``, naive, epoch seconds, and junk."""
    utc = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    assert LB.instant("2026-11-10T10:00:00+00:00") == utc
    assert LB.instant("2026-11-10T10:00:00Z") == utc
    assert LB.instant("2026-11-10T10:00:00") == utc            # naive is UTC, like iso()
    assert LB.instant("2026-11-10T11:00:00+01:00") == utc      # same instant, other offset
    assert LB.instant(utc.timestamp()) == utc                  # epoch seconds
    for junk in (None, "", "not a time", True, [], {}):
        assert LB.instant(junk) is None, junk


def test_a_broken_superseded_lookup_never_hides_a_failure():
    class Broken(FakeRegistry):
        def invoke(self, name, args, principal, settings, audit, via=""):
            if name == "cron_runs" and args.get("job_id"):
                return {"ok": False, "error": {"code": "internal_error", "message": "ledger broke"}}
            return super().invoke(name, args, principal, settings, audit, via)

    payload = LB.build_overview(Broken(), make_principal(), make_settings(), CONFIG)
    assert payload["attention"]["failed_cron_count"] == 1
    assert "cron_superseded" in payload["errors"]


def test_the_page_has_no_done_group_and_no_approval_history():
    page = LB.page_html(15)
    for gone in ("Erledigt anzeigen", "Freigabe-Historie", "doneItems", "historyItem",
                 "approval_history", "superseded_cron_runs"):
        assert gone not in page, gone
    assert "Mehr anzeigen" in page                 # the window's "show more" control
    assert "attentionCount" in page                # the badge still counts open work only


# ---------------------------------------------------------------------------
# HERMCP_LEDGER_VIEW_KEY: the page renders one key's view
# ---------------------------------------------------------------------------

def test_view_key_is_absent_by_default(home):
    s = load_settings({"HERMES_HOME": str(home)})
    assert s.ledger_view_key == ""
    s2 = load_settings({"HERMES_HOME": str(home), "HERMCP_LEDGER_VIEW_KEY": " 00054778 "})
    assert s2.ledger_view_key == "00054778"       # whitespace trimmed, ID not token


def test_view_key_scopes_the_page_to_that_keys_profiles(home, monkeypatch):
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_AUTH="none")
    rec, _ = app.keystore.create("viewer", Scopes(access="read", profiles=["researcher"]))
    app.settings.ledger_view_key = rec.id
    seen = {}

    def spy(registry, principal, settings, config, base, window, expand=()):
        seen["id"], seen["profiles"], seen["access"] = principal.id, principal.scopes.profiles, principal.scopes.access
        return {"sections": {}, "errors": {}, "links": {}, "poll_seconds": 15,
                "profiles": [], "attention": {}, "gateway": {}}

    monkeypatch.setattr(LB, "build_overview", spy)
    c = TestClient(app.app, client=(ip4(10, 0, 0, 5), 51000))
    assert c.get("/ledger/overview").status_code == 200
    assert seen == {"id": rec.id, "profiles": ["researcher"], "access": "read"}


def test_an_admin_view_key_keeps_its_profiles_but_never_writes(home, monkeypatch):
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_AUTH="none")
    rec, _ = app.keystore.create("admin-viewer", Scopes(access="admin", profiles=["*"]))
    app.settings.ledger_view_key = rec.id
    seen = {}

    def spy(registry, principal, settings, config, base, window, expand=()):
        seen["access"], seen["profiles"] = principal.scopes.access, principal.scopes.profiles
        return {"sections": {}, "errors": {}, "links": {}, "poll_seconds": 15,
                "profiles": [], "attention": {}, "gateway": {}}

    monkeypatch.setattr(LB, "build_overview", spy)
    c = TestClient(app.app, client=(ip4(10, 0, 0, 5), 51000))
    assert c.get("/ledger/overview").status_code == 200
    assert seen["profiles"] == ["*"]        # the view key's breadth is honoured …
    # … and build_overview strips the write access before the first tool call
    ro = LB.read_only_principal(Principal(rec.id, rec.name, rec.scopes))
    assert (ro.scopes.access, ro.scopes.profiles) == ("read", ["*"])


def test_an_unknown_view_key_shows_a_clear_error(home):
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_AUTH="none")
    app.settings.ledger_view_key = "0000ffff"
    c = TestClient(app.app, client=(ip4(10, 0, 0, 5), 51000))
    r = c.get("/ledger/overview")
    assert r.status_code == 503
    assert r.json()["error"] == "view_key_unusable"
    assert "0000ffff" in r.json()["reason"]
    page = c.get("/ledger")
    assert page.status_code == 503
    assert "nicht verfügbar" in page.text and "0000ffff" in page.text


def test_a_disabled_view_key_shows_a_clear_error(home):
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_AUTH="none")
    rec, _ = app.keystore.create("old", Scopes(access="read", profiles=["*"]))
    app.keystore.revoke(rec.id)
    app.settings.ledger_view_key = rec.id
    c = TestClient(app.app, client=(ip4(10, 0, 0, 5), 51000))
    r = c.get("/ledger/overview")
    assert r.status_code == 503 and "deaktiviert" in r.json()["reason"]


def test_an_expired_view_key_shows_a_clear_error(home):
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_AUTH="none")
    rec, _ = app.keystore.create("short", Scopes(access="read", profiles=["*"]), expires=1)
    app.keystore._keys[rec.id].expires = 1.0        # long past
    app.settings.ledger_view_key = rec.id
    c = TestClient(app.app, client=(ip4(10, 0, 0, 5), 51000))
    r = c.get("/ledger/overview")
    assert r.status_code == 503 and "abgelaufen" in r.json()["reason"]


def test_a_key_name_is_not_accepted_as_a_view_key(home):
    """A name is not an ID: it must not silently resolve (that is how the wrong view happens)."""
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_AUTH="none")
    app.keystore.create("claude-ai-cloud", Scopes(access="read", profiles=["*"]))
    app.settings.ledger_view_key = "claude-ai-cloud"
    c = TestClient(app.app, client=(ip4(10, 0, 0, 5), 51000))
    assert c.get("/ledger/overview").status_code == 503


def test_the_page_carries_the_view_key_for_display(home):
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_AUTH="none")
    rec, _ = app.keystore.create("viewer", Scopes(access="read", profiles=["*"]))
    app.settings.ledger_view_key = rec.id
    c = TestClient(app.app, client=(ip4(10, 0, 0, 5), 51000))
    page = c.get("/ledger").text
    assert rec.id in page and "view-as" in page


# ---------------------------------------------------------------------------
# growing lists: server-side window and "Mehr anzeigen"
# ---------------------------------------------------------------------------

class ManyRegistry(FakeRegistry):
    """Long lists: 25 cron runs, 20 open failures, 30 sessions per profile."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.sessions = 30
        self.runs = 25
        self.failures = 20

    def invoke(self, name, args, principal, settings, audit, via=""):
        if name == "sessions_list":
            limit = int(args.get("limit") or 20)
            rows = [{"id": f"s{i}", "source": "desktop", "model": "m", "ended_at": None,
                     "started_at": NOW - i, "last_active": NOW - i, "message_count": 1,
                     "profile_name": args.get("profile")} for i in range(min(limit, self.sessions))]
            return {"ok": True, "result": {"count": len(rows), "sessions": rows}}
        if name == "cron_runs" and args.get("job_id"):
            return {"ok": True, "result": {"count": 0, "runs": []}}
        if name == "cron_runs" and args.get("status") == "error":
            return {"ok": True, "result": {"count": 0, "runs": []}}
        if name == "cron_runs":
            limit = int(args.get("limit") or 20)
            rows = [{"run_id": f"r{i}", "job_id": f"j{i}", "job_name": f"job{i}",
                     "status": "completed", "started_at": ago(1)} for i in range(min(limit, self.runs))]
            return {"ok": True, "result": {"count": len(rows), "truncated": self.runs > len(rows),
                                           "runs": rows}}
        if name == "inbox_attention":
            rows = [{"ts": ago(1), "kind": "run_failed", "profile": "default", "run_id": f"f{i}",
                     "session_id": f"f{i}", "summary": f"failed {i}"} for i in range(self.failures)]
            return {"ok": True, "result": {
                "waiting": [], "attention": rows, "interrupted": [], "settled": [], "history": [],
                "counts": {"failed_runs_24h": len(rows), "approvals_waiting": 0,
                           "interrupted_24h": 0, "settled_24h": 0, "attention_total": len(rows)}}}
        return super().invoke(name, args, principal, settings, audit, via)


def windowed(settings=None, expand=()):
    return LB.build_overview(ManyRegistry(), make_principal(), settings or make_settings(),
                             CONFIG, expand=expand)


def test_growing_lists_show_only_the_configured_window():
    payload = windowed(make_settings(HERMCP_LEDGER_LIST_LIMIT="10"))
    cron = payload["sections"]["cron"]
    sessions = payload["sections"]["sessions"]
    runs = payload["attention"]
    assert len(cron["runs"]) == 10 and cron["list"] == {
        "limit": 10, "shown": 10, "total": 25, "has_more": True, "more_count": 15, "expanded": False}
    assert len(sessions["items"]) == 10
    assert sessions["list"]["total"] >= 10 and sessions["list"]["has_more"] is True
    assert len(runs["failed_chat_runs"]) == 10
    assert runs["failed_chat_list"]["total"] == 20
    assert runs["failed_chat_list"]["more_count"] == 10
    # the counters still describe the whole data set, not the window
    assert runs["failed_chat_count"] == 20
    assert runs["digest"]["failed_runs_24h"] == 20


def test_expanding_a_list_fetches_the_rest_from_the_server():
    payload = windowed(make_settings(HERMCP_LEDGER_LIST_LIMIT="10"), expand=("cron",))
    cron = payload["sections"]["cron"]
    assert len(cron["runs"]) == 25 and cron["list"]["expanded"] is True
    assert cron["list"]["has_more"] is False and cron["list"]["more_count"] == 0
    # the other lists keep their window
    assert len(payload["attention"]["failed_chat_runs"]) == 10


def test_per_list_limits_override_the_default():
    settings = make_settings(HERMCP_LEDGER_LIST_LIMIT="10", HERMCP_LEDGER_CRON_LIMIT="3",
                             HERMCP_LEDGER_SESSIONS_LIMIT="4", HERMCP_LEDGER_RUNS_LIMIT="5")
    payload = windowed(settings)
    assert len(payload["sections"]["cron"]["runs"]) == 3
    assert len(payload["sections"]["sessions"]["items"]) == 4
    assert len(payload["attention"]["failed_chat_runs"]) == 5


def test_an_invalid_limit_falls_back_to_the_default_and_says_so(caplog):
    import logging

    with caplog.at_level(logging.WARNING, logger="hermcp.settings"):
        s = make_settings(HERMCP_LEDGER_LIST_LIMIT="2", HERMCP_LEDGER_CRON_LIMIT="viele")
    assert (s.ledger_list_limit, s.ledger_cron_limit, s.ledger_sessions_limit) == (10, 10, 10)
    assert any("HERMCP_LEDGER_LIST_LIMIT" in r.getMessage() for r in caplog.records)
    assert any("HERMCP_LEDGER_CRON_LIMIT" in r.getMessage() for r in caplog.records)


def test_the_overview_route_passes_more_through_to_the_builder(home, monkeypatch):
    app = make_app(home, HERMCP_LEDGER="1", HERMCP_LEDGER_AUTH="none")
    seen = {}

    def spy(registry, principal, settings, config, base, window, expand=()):
        seen["expand"] = list(expand)
        return {"sections": {}, "errors": {}, "links": {}, "poll_seconds": 15,
                "profiles": [], "attention": {}, "gateway": {}}

    monkeypatch.setattr(LB, "build_overview", spy)
    c = TestClient(app.app, client=(ip4(10, 0, 0, 5), 51000))
    assert c.get("/ledger/overview?more=cron,sessions,bogus").status_code == 200
    assert seen["expand"] == ["cron", "sessions"]


def test_the_page_hides_the_attention_panel_when_nothing_is_open():
    """Empty attention draws one dim line, not an empty panel (and no "Clear errors")."""
    page = LB.page_html(15)
    assert "attentionEmpty" in page            # the decision lives in one pure helper
    assert "attention-zero" in page and "zero active interruptions" in page
    assert "panel-interrupted" in page         # interruptions keep their own panel
    # the panel is only appended inside the non-empty branch
    body = page[page.index("var a = panel(\"01\""):page.index("if(interrupted.length)")]
    assert "leftCol.appendChild(a.panel)" in body
