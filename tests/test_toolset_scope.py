"""A toolset's content only for keys that hold that toolset (#159, slice 2).

One test per read path, each with and without the toolset: without it no field, id or count that
comes from that toolset appears in another toolset's output; with it, the same data is there. The
filter is applied where the data is selected (the store query, the profile view handed to the
producer), never as redaction of a finished answer, so rows, ids and counts agree.

Two rules are pinned here as well:

* an `*` key keeps everything it had before,
* a key with exactly ONE named toolset reads only its own profile.
"""
from __future__ import annotations

import json
import time

import pytest

from hermcp import toolsets as TS
from hermcp.adapters import kanban_events as KE
from hermcp.adapters import mcp_events
from hermcp.adapters.inbox_store import get_inbox
from hermcp.ledger_detail import list_cron, list_kanban
from hermcp.ledger_page import build_overview
from hermcp.registry import Principal
from hermcp.scopes import Scopes
from hermcp.settings import load_settings
from hermcp.tools import load_all
from hermcp.tools import orch as orch_tools

PROFILE = "p1"
OTHER = "p2"


# --------------------------------------------------------------------------- scope model
def _scopes(toolsets, profiles=("*",), approvals=False):
    return Scopes(toolsets=list(toolsets), profiles=list(profiles), approvals=approvals)


def test_star_covers_every_toolset_but_approvals():
    sc = _scopes(["*"], approvals=False)
    for name in ("cron", "kanban", "sessions", "mcp", "skills", "inbox", "status", "plugins"):
        assert TS.holds(sc, name) is True
    assert TS.holds(sc, "approvals") is False          # the separate scope stays separate
    assert TS.holds(_scopes(["*"], approvals=True), "approvals") is True


def test_a_pinned_key_is_the_one_with_exactly_one_named_toolset():
    assert TS.pinned_profile(_scopes(["cron"], [PROFILE])) == PROFILE
    assert TS.pinned_profile(_scopes(["cron", "kanban"], [PROFILE])) is None
    assert TS.pinned_profile(_scopes(["*"], [PROFILE])) is None
    assert TS.pinned_profile(_scopes(["cron"], ["*"])) is None
    # a single-toolset key restricted to several profiles still acts in its first one
    assert TS.pinned_profile(_scopes(["cron"], [PROFILE, OTHER])) == PROFILE


def test_scope_view_drops_the_source_without_the_toolset_and_keeps_the_own_profile():
    view = TS.scope_view(_scopes(["inbox"]), "cron", [PROFILE, OTHER])
    assert view.native is False and view.profiles == []
    view = TS.scope_view(_scopes(["cron"], [PROFILE, OTHER]), "cron", [PROFILE, OTHER])
    assert view.native is True and view.profiles == [PROFILE]
    view = TS.scope_view(_scopes(["*"]), "cron", [PROFILE, OTHER])
    assert view.profiles == [PROFILE, OTHER]


# --------------------------------------------------------------------------- fixtures
@pytest.fixture()
def home(tmp_path, monkeypatch):
    h = tmp_path / "hh"
    for name in (PROFILE, OTHER):
        (h / "profiles" / name).mkdir(parents=True, exist_ok=True)
        (h / "profiles" / name / "config.yaml").write_text(f"model:\n  default: {name}-model\n")
    (h / "config.yaml").write_text("model:\n  default: m\n")
    monkeypatch.setenv("HERMES_HOME", str(h))
    monkeypatch.setenv("HERMCP_HERMES_BIN", str(__import__("pathlib").Path(__file__).with_name("fake_hermes.py")))
    return h


def _settings(home):
    return load_settings({"HERMES_HOME": str(home), "HERMCP_ALLOWED_PROFILES": f"{PROFILE},{OTHER}"})


def _call(home, toolsets, profiles=(PROFILE,), approvals=False):
    reg, st = load_all(), _settings(home)
    principal = Principal("k1", "scope-key", _scopes(toolsets, profiles, approvals))
    return lambda tool, /, **args: reg.invoke(tool, args, principal, st, None)


# --------------------------------------------------------------------------- orchestration_overview
_OV_KANBAN = {"config": {"orchestrator_profile": "developer"}, "boards": [{"slug": "default", "counts": {"todo": 3}}]}
_OV_CRON = {"jobs": 2, "by_state": {"scheduled": 2}, "active": 2, "paused": 0, "last_status_error": []}
_OV_PLUGINS = {"source": "config.yaml plugins.enabled / plugins.disabled", "enabled_in_config": ["omh"], "disabled_in_config_count": 1}


def _ov_stubs(monkeypatch, details):
    """The overview's own reads, so the test decides exactly what the sections would carry."""
    from hermcp.adapters import overview as OV
    monkeypatch.setattr(orch_tools, "_kanban_summary", lambda: _OV_KANBAN)
    monkeypatch.setattr(orch_tools, "_plugins_config_summary", lambda: _OV_PLUGINS)
    monkeypatch.setattr(orch_tools, "OV", OV)
    monkeypatch.setattr(OV, "cron_summary", lambda profile: _OV_CRON)
    monkeypatch.setattr(OV, "mcp_sets", lambda cfg: {"enabled": ["outline", "openviking"], "disabled": []})
    monkeypatch.setattr(OV, "raw_config", lambda profile: {"mcp_servers": {"outline": {}, "openviking": {}}})
    monkeypatch.setattr(OV, "profile_details", lambda names, gw, with_skills=True, debug=False: details)
    monkeypatch.setattr(orch_tools, "_gateway_state", lambda home: {"state": "running", "pid": 1, "pid_alive": True,
                                                                   "health": "ok", "platforms": {}, "attention": []})
    monkeypatch.setattr(orch_tools, "served_info", lambda: {"status": "known", "served": [PROFILE, OTHER],
                                                            "reason": "test"})
    monkeypatch.setattr(orch_tools, "list_profile_names", lambda: [PROFILE, OTHER])


def _details():
    return {PROFILE: {"model": "m-a", "provider": "p", "fallback_chain": [{"provider": "p", "model": "m-b"}],
                      "toolsets": ["terminal", "cron"], "platform_toolsets": {"api_server": ["terminal"]},
                      "served": True, "parked": False,
                      "adapters": {"connected": ["api_server"], "stale_entries": []},
                      "mcp": {"enabled": ["outline"], "disabled": []},
                      "skills": {"total": 40, "effective_by_platform": {"api_server": 38}}},
            OTHER: {"model": "m-c", "provider": "p", "fallback_chain": [],
                    "toolsets": ["terminal"], "platform_toolsets": {},
                    "served": True, "parked": False,
                    "adapters": {"connected": [], "stale_entries": []},
                    "mcp": {"enabled": [], "disabled": ["x"]},
                    "skills": {"total": 3, "effective_by_platform": {"api_server": 3}}}}


def _ov_result(home, toolsets, profiles=(PROFILE,)):
    """Run the overview with its sections inline.

    Every section of the overview goes through `meta.submit` onto a pool, so the pool is stubbed
    here; `_Now` runs the submitted call immediately and `result()` hands back what a pool future
    would return (or re-raises what it would). The stub lives only for this call: the previous
    module attributes are put back in a `finally`, because a plain assignment would otherwise stay
    patched for every later test in the session.
    """
    from hermcp.tools import orch as mod
    from types import SimpleNamespace
    saved = {name: getattr(mod, name) for name in ("meta", "_kanban_summary", "_plugins_config_summary")}
    mod.meta = SimpleNamespace(submit=lambda ex, fn, *a, **kw: _Now(fn, a, kw))
    mod._kanban_summary = lambda: _OV_KANBAN
    mod._plugins_config_summary = lambda: _OV_PLUGINS
    try:
        reg, st = load_all(), _settings(home)
        principal = Principal("k1", "scope-key", _scopes(toolsets, profiles))
        res = reg.invoke("orchestration_overview", {}, principal, st, None)
    finally:
        for name, value in saved.items():
            setattr(mod, name, value)
    assert res["ok"], res
    return res["result"]


class _Now:
    """A finished future: the overview submits its sections to a pool, tests want them inline."""

    def __init__(self, fn, args, kwargs):
        self._value, self._error = None, None
        try:
            self._value = fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - handed to result() like a pool future does
            self._error = exc

    def result(self):
        if self._error is not None:
            raise self._error
        return self._value


def test_overview_without_kanban_has_no_board_and_no_task_count(home, monkeypatch):
    _ov_stubs(monkeypatch, _details())
    out = _ov_result(home, ["status", "inbox", "cron", "mcp", "skills", "plugins"])
    assert "hidden" in out["kanban"] and "boards" not in out["kanban"]
    assert "developer" not in json.dumps(out["kanban"])


def test_overview_with_kanban_carries_the_boards(home, monkeypatch):
    _ov_stubs(monkeypatch, _details())
    out = _ov_result(home, ["*"], profiles=("*",))
    assert out["kanban"]["boards"][0]["slug"] == "default"     # an `*` key keeps what it had
    assert "hidden" not in out["kanban"]


def test_overview_kanban_section_is_hidden_for_a_profile_restricted_key(home, monkeypatch):
    """The board inventory is global; a key limited to named profiles reads it via kanban_list."""
    _ov_stubs(monkeypatch, _details())
    out = _ov_result(home, ["status", "inbox", "cron", "mcp", "skills", "plugins", "kanban"])
    assert "hidden" in out["kanban"] and "boards" not in out["kanban"]


def test_overview_without_cron_has_no_job_count(home, monkeypatch):
    _ov_stubs(monkeypatch, _details())
    out = _ov_result(home, ["status", "inbox", "kanban", "mcp", "skills", "plugins"])
    assert "hidden" in out["cron"] and "jobs" not in out["cron"]


def test_overview_with_cron_counts_its_profile_jobs(home, monkeypatch):
    _ov_stubs(monkeypatch, _details())
    out = _ov_result(home, ["status", "inbox", "kanban", "cron", "mcp", "skills", "plugins"])
    assert out["cron"][PROFILE]["jobs"] == 2 and OTHER not in out["cron"]     # one toolset: own profile only


def test_overview_without_plugins_has_no_plugin_inventory(home, monkeypatch):
    _ov_stubs(monkeypatch, _details())
    out = _ov_result(home, ["status", "inbox", "kanban", "cron", "mcp", "skills"])
    assert "hidden" in out["plugins"] and "omh" not in json.dumps(out["plugins"])


def test_overview_without_mcp_has_no_server_fields(home, monkeypatch):
    _ov_stubs(monkeypatch, _details())
    out = _ov_result(home, ["status", "inbox", "kanban", "cron", "skills", "plugins"])
    assert "mcp_default" not in out and "mcp servers" in out["section_errors"]["mcp"]
    row = out["profiles"][PROFILE]
    assert "mcp_enabled" not in row and "mcp_disabled_count" not in row
    assert "outline" not in json.dumps(out["profiles"])


def test_overview_with_mcp_lists_the_servers(home, monkeypatch):
    _ov_stubs(monkeypatch, _details())
    out = _ov_result(home, ["status", "inbox", "kanban", "cron", "skills", "plugins", "mcp"])
    assert out["mcp_default"]["enabled"] == ["outline", "openviking"]
    assert out["profiles"][PROFILE]["mcp_enabled"] == ["outline"]


def test_overview_without_skills_has_no_skill_count(home, monkeypatch):
    _ov_stubs(monkeypatch, _details())
    out = _ov_result(home, ["status", "inbox", "kanban", "cron", "mcp", "plugins"])
    assert "skills_total" not in out["profiles"][PROFILE] and "skills_effective" not in out["profiles"][PROFILE]
    assert "40" not in json.dumps(out["profiles"])
    assert out["profiles"][PROFILE]["model"] == "m-a"           # model names stay visible
    assert out["profiles"][PROFILE]["toolsets"] == ["terminal", "cron"]   # configured toolsets too


def test_overview_with_skills_counts_them(home, monkeypatch):
    _ov_stubs(monkeypatch, _details())
    out = _ov_result(home, ["status", "inbox", "kanban", "cron", "mcp", "plugins", "skills"])
    assert out["profiles"][PROFILE]["skills_total"] == 40


def test_overview_without_inbox_reports_runs_as_hidden(home, monkeypatch):
    _ov_stubs(monkeypatch, _details())
    out = _ov_result(home, ["status", "kanban", "cron", "mcp", "skills", "plugins"])
    assert "hidden" in out["runs_active"] and "count" not in out["runs_active"]


def test_overview_with_inbox_counts_the_runs(home, monkeypatch):
    _ov_stubs(monkeypatch, _details())
    out = _ov_result(home, ["status", "inbox", "kanban", "cron", "mcp", "skills", "plugins"])
    assert "count" in out["runs_active"]


# --------------------------------------------------------------------------- hermes_status
def _status(home, toolsets, profiles=(PROFILE,)):
    reg, st = load_all(), _settings(home)
    principal = Principal("k1", "scope-key", _scopes(toolsets, profiles))
    res = reg.invoke("hermes_status", {}, principal, st, None)
    assert res["ok"], res
    return res["result"]


def _seed_inbox(home):
    box = get_inbox(_settings(home))
    box.push_system(kind="run_failed", summary="secret run text", run_id="run_1", profile=PROFILE,
                    requester="x", dedupe_key="run_1:failed")
    return box


def test_hermes_status_without_inbox_has_no_run_or_inbox_counts(home):
    _seed_inbox(home)
    out = _status(home, ["status", "kanban", "cron"])
    assert out["inbox"]["hidden"] == "inbox events need the inbox toolset"
    for gone in ("unread", "unread_by_kind", "older_unread", "failed_runs_24h"):
        assert gone not in out["inbox"]
    assert "secret run text" not in json.dumps(out)
    assert out["runs"]["hidden"] == "runs need the inbox toolset"


def test_hermes_status_with_inbox_counts_them(home):
    _seed_inbox(home)
    out = _status(home, ["status", "inbox", "kanban", "cron"])
    assert "unread" in out["inbox"] and "failed_runs_24h" in out["inbox"]
    assert "mine" in out["runs"]


def test_hermes_status_without_cron_leaves_cron_out_of_the_live_counts(home, monkeypatch):
    from hermcp.adapters import active_work as AW
    snap = {"available": True, "active_agents": 2, "count": 2, "unlisted": 0,
            "agents": [{"kind": "chat", "profile": PROFILE}, {"kind": "cron", "profile": PROFILE, "job_id": "j-1"}],
            "by_kind": {"chat": 1, "cron": 1}, "by_profile": {PROFILE: 2}, "complete": True}
    monkeypatch.setattr(AW, "snapshot", lambda **kw: dict(snap))
    out = _status(home, ["status", "inbox", "kanban"])
    assert "cron" not in (out.get("gateway_agents") or {}).get("by_kind", {})
    assert (out.get("gateway_agents") or {}).get("agents") == 1


def test_hermes_status_with_cron_counts_its_rows(home, monkeypatch):
    from hermcp.adapters import active_work as AW
    snap = {"available": True, "active_agents": 2, "count": 2, "unlisted": 0,
            "agents": [{"kind": "chat", "profile": PROFILE}, {"kind": "cron", "profile": PROFILE, "job_id": "j-1"}],
            "by_kind": {"chat": 1, "cron": 1}, "by_profile": {PROFILE: 2}, "complete": True}
    monkeypatch.setattr(AW, "snapshot", lambda **kw: dict(snap))
    out = _status(home, ["status", "inbox", "kanban", "cron"])
    assert out["gateway_agents"]["by_kind"]["cron"] == 1


# --------------------------------------------------------------------------- hermes_health detail
def _health(home, toolsets):
    reg, st = load_all(), _settings(home)
    principal = Principal("k1", "scope-key", _scopes(toolsets, (PROFILE,)))
    res = reg.invoke("hermes_health", {"detail": True}, principal, st, None)
    assert res["ok"], res
    return res["result"]


def test_health_detail_without_mcp_and_skills_has_neither(home, monkeypatch):
    from hermcp.adapters import overview as OV
    monkeypatch.setattr(OV, "profile_details", lambda names, gw, with_skills=True, debug=False: _details())
    out = _health(home, ["status", "inbox"])
    row = out["profile_details"][PROFILE]
    assert "mcp" not in row and "skills" not in row
    assert "outline" not in json.dumps(row) and "40" not in json.dumps(row)


def test_health_detail_with_mcp_and_skills_has_them(home, monkeypatch):
    from hermcp.adapters import overview as OV
    monkeypatch.setattr(OV, "profile_details", lambda names, gw, with_skills=True, debug=False: _details())
    out = _health(home, ["status", "mcp", "skills"])
    row = out["profile_details"][PROFILE]
    assert row["mcp"]["enabled_count"] == 1 and row["skills"]["total"] == 40


# --------------------------------------------------------------------------- agents_live
def _agents(home, toolsets, answer):
    reg, st = load_all(), _settings(home)
    principal = Principal("k1", "scope-key", _scopes(toolsets, (PROFILE,)))
    snap = {"available": True, "active_agents": len(answer), "count": len(answer), "unlisted": 0,
            "agents": list(answer), "by_kind": {}, "by_profile": {}, "complete": True}
    for row in answer:
        snap["by_kind"][row["kind"]] = snap["by_kind"].get(row["kind"], 0) + 1
    import hermcp.adapters.active_work as AWM
    orig = AWM.snapshot
    AWM.snapshot = lambda **kw: snap
    try:
        res = reg.invoke("agents_live", {}, principal, st, None)
    finally:
        AWM.snapshot = orig
    assert res["ok"], res
    return res["result"]


_AGENTS = [{"kind": "chat", "profile": PROFILE, "session_ref": "abc"},
           {"kind": "cron", "profile": PROFILE, "job_id": "job-secret"},
           {"kind": "managed", "profile": PROFILE, "session_id": "local-1"}]


def test_agents_live_without_cron_has_no_cron_row_or_count(home):
    out = _agents(home, ["status", "inbox", "kanban"], _AGENTS)
    assert "cron" not in out["by_kind"] and out["count"] == 2 and out["active_agents"] == 2
    assert "job-secret" not in json.dumps(out)


def test_agents_live_with_cron_shows_them(home):
    out = _agents(home, ["status", "inbox", "kanban", "cron"], _AGENTS)
    assert out["by_kind"]["cron"] == 1 and out["count"] == 3


def test_agents_live_without_kanban_has_no_managed_row(home):
    out = _agents(home, ["status", "inbox", "cron"], _AGENTS)
    assert all(r["kind"] != "managed" for r in out["agents"]) and out["count"] == 2


def test_agents_live_with_kanban_shows_the_managed_worker(home):
    out = _agents(home, ["status", "inbox", "cron", "kanban"], _AGENTS)
    assert any(r["kind"] == "managed" for r in out["agents"])


# --------------------------------------------------------------------------- ledger
def _ledger_settings(home):
    return load_settings({"HERMES_HOME": str(home), "HERMCP_LEDGER_AUTH": "key",
                          "HERMCP_ALLOWED_PROFILES": f"{PROFILE},{OTHER}"})


def test_ledger_kanban_link_only_for_keys_holding_kanban(home, monkeypatch):
    reg, st = load_all(), _ledger_settings(home)
    from hermcp import ledger_detail as LD
    monkeypatch.setattr(LD, "_links", lambda s, c, b: {"kind": "desktop", "base_url": "https://desk.invalid"})
    out = list_kanban(reg, Principal("k1", "k", _scopes(["inbox", "sessions"], (PROFILE,))), st, {}, {})
    assert out["kanban_url"] is None and "default" not in json.dumps(out)
    out = list_kanban(reg, Principal("k1", "k", _scopes(["kanban"], (PROFILE,))), st, {}, {})
    assert out["kanban_url"] == "https://desk.invalid/#/kanban"


def test_ledger_cron_page_needs_the_cron_toolset(home, monkeypatch):
    st = _ledger_settings(home)
    calls = []

    def spy(name, args, principal, settings, audit, via=""):
        calls.append((name, dict(args or {})))
        return {"ok": True, "result": {"count": 1, "runs": [{"run_id": "cr-1", "job_id": "j-1", "job_name": "nightly",
                                                             "status": "completed", "started_at": "2026-12-22T10:00:00Z"}]}}

    class R:
        invoke = staticmethod(spy)

    monkeypatch.setattr("hermcp.ledger_detail._read_reachable_profiles", lambda *a, **k: [PROFILE, OTHER])
    out = list_cron(R(), Principal("k1", "k", _scopes(["sessions"], (PROFILE,))), st, {}, {})
    assert out["items"] == [] and out["total"] == 0 and not [c for c in calls if c[0] == "cron_runs"]
    out = list_cron(R(), Principal("k1", "k", _scopes(["cron"], (PROFILE, OTHER))), st, {}, {})
    assert [r["job_id"] for r in out["items"]] == ["j-1"]
    assert [args.get("profile") for name, args in calls if name == "cron_runs"] == [PROFILE]


def test_ledger_overview_without_sessions_and_cron_reports_neither(home, monkeypatch):
    from hermcp import ledger_page as LB
    box = get_inbox(_ledger_settings(home))
    box.push_system(kind="run_failed", summary="failed run text", run_id="run_z", profile=PROFILE,
                    requester="x", dedupe_key="run_z:failed")
    monkeypatch.setattr(LB, "call", lambda *a, **k: {"count": 0, "sessions": [], "runs": [], "profiles": []})
    principal = Principal("k1", "k", _scopes(["kanban"], (PROFILE,)))
    out = build_overview(load_all(), principal, _ledger_settings(home), {}, "")
    assert out["sections"]["sessions"]["items"] == [] and out["sections"]["cron"]["runs"] == []
    assert out["attention"]["failed_chat_runs"] == []           # a run's title/session is the sessions toolset's
    assert "failed run text" not in json.dumps(out)


def test_ledger_overview_with_sessions_and_cron_lists_them(home, monkeypatch):
    from hermcp import ledger_page as LB
    rows = [{"id": "local-1", "title": "t", "source": "desktop", "started_at": time.time() - 60,
             "last_active": time.time() - 30, "profile_name": PROFILE}]

    def fake_call(registry, principal, settings, tool, **args):
        if tool == "sessions_list":
            return {"count": 1, "sessions": rows}
        if tool == "cron_runs":
            return {"count": 1, "runs": [{"run_id": "cr-9", "job_id": "j-9", "job_name": "nightly",
                                          "status": "completed", "started_at": "2026-12-22T10:00:00Z",
                                          "profile": PROFILE}]}
        return {"count": 0}

    monkeypatch.setattr(LB, "call", fake_call)
    principal = Principal("k1", "k", _scopes(["sessions", "cron"], (PROFILE,)))
    out = build_overview(load_all(), principal, _ledger_settings(home), {}, "")
    assert out["sections"]["sessions"]["items"][0]["session_id"] == "local-1"
    assert [r["job_id"] for r in out["sections"]["cron"]["runs"]] == ["j-9"]


# --------------------------------------------------------------------------- MCP events
def _key(toolsets, profiles=(PROFILE,)):
    return Principal("k1", "k", _scopes(toolsets, profiles))


def test_kanban_events_refuse_a_key_without_kanban(home, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setattr(KE, "card_assignee", lambda board, card: (PROFILE, True))
    board, card = "default", "t_card1"
    assert KE.authorize_delivery(None, _key(["inbox"]), {"board": board, "card_id": card},
                                 KE.STATUS_CHANGED,
                                 {"board": board, "card_id": card, "from_status": "todo", "to_status": "running",
                                  "timestamp": "2026-12-22T10:00:00Z"}, 0) is False
    assert KE.authorize_subscribe(None, _key(["inbox"]), {"board": board, "card_id": card},
                                  [KE.STATUS_CHANGED], 0) is False


def test_kanban_events_deliver_to_a_key_with_kanban(home, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setattr(KE, "card_assignee", lambda board, card: (PROFILE, True))
    board, card = "default", "t_card1"
    assert KE.authorize_subscribe(None, _key(["inbox", "kanban"]), {"board": board, "card_id": card},
                                  [KE.STATUS_CHANGED], 0) is True
    assert KE.authorize_delivery(None, _key(["inbox", "kanban"]), {"board": board, "card_id": card},
                                 KE.STATUS_CHANGED,
                                 {"board": board, "card_id": card, "from_status": "todo", "to_status": "running",
                                  "timestamp": "2026-12-22T10:00:00Z"}, 0) is True


def _cron_rec(toolsets, profiles=(PROFILE,)):
    class Rec:
        scopes = _scopes(toolsets, profiles)
    return Rec()


def test_cron_events_refuse_a_key_without_cron():
    from hermcp.adapters import cron_events as CE
    keys = {"profile": PROFILE, "job_id": "job-1"}
    payload = {"job_id": "job-1", "run_id": "run-1", "profile": PROFILE, "status": "completed"}
    assert CE.authorize_subscribe(None, _cron_rec(["inbox"]), keys, [CE.RUN_SETTLED], 0) is False
    assert CE.authorize_delivery(None, _cron_rec(["inbox"]), keys, CE.RUN_SETTLED, payload, 0) is False
    assert CE.authorize_subscribe(None, _cron_rec(["inbox", "cron"]), keys, [CE.RUN_SETTLED], 0) is True
    assert CE.authorize_delivery(None, _cron_rec(["inbox", "cron"]), keys, CE.RUN_SETTLED, payload, 0) is True


def test_session_events_refuse_a_key_without_sessions():
    from hermcp.adapters import session_events as SE
    keys = {"profile": PROFILE, "session_id": "local-1"}
    payload = {"profile": PROFILE, "session_id": "local-1", "run_id": "run-1", "turn_id": "turn-1",
               "status": "completed", "timestamp": "2026-12-22T10:00:00Z"}
    assert SE.authorize_subscribe(None, _key(["inbox"]), keys, [SE.SESSION_TURN_SETTLED], 0) is False
    assert SE.authorize_delivery(None, _key(["inbox"]), keys, SE.SESSION_TURN_SETTLED, payload, 0) is False
    assert SE.authorize_subscribe(None, _key(["inbox", "sessions"]), keys, [SE.SESSION_TURN_SETTLED], 0) is True
    assert SE.authorize_delivery(None, _key(["inbox", "sessions"]), keys, SE.SESSION_TURN_SETTLED, payload, 0) is True


def test_the_event_catalog_still_advertises_every_typed_event():
    """A key's toolsets narrow delivery, not the discovery surface of the server."""
    names = {e["name"] for e in mcp_events.catalog()["events"]}
    assert {"hermes.kanban.task.status_changed", "hermes.cron.run.settled",
            "hermes.session.turn.settled"} <= names
