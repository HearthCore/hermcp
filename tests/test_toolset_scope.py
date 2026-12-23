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
from served_roster import serve_profiles
from hermcp.tools import load_all
from hermcp.tools import orch as orch_tools

PROFILE = "p1"
OTHER = "p2"
SESSION = "sess_a"


# --------------------------------------------------------------------------- scope model
def _scopes(toolsets, profiles=("*",), approvals=False):
    return Scopes(toolsets=list(toolsets), profiles=list(profiles), approvals=approvals)


def test_star_covers_every_toolset_but_approvals():
    sc = _scopes(["*"], approvals=False)
    for name in ("cron", "kanban", "sessions", "mcp", "skills", "inbox", "status", "plugins"):
        assert TS.holds(sc, name) is True
    assert TS.holds(sc, "approvals") is False          # the separate scope stays separate
    assert TS.holds(_scopes(["*"], approvals=True), "approvals") is True


def test_no_key_is_pinned_by_its_number_of_toolsets():
    """F2 (#159): a single named toolset does not narrow the profile rule; all authorized profiles count."""
    assert not hasattr(TS, "pinned_profile")
    assert TS.named(_scopes(["cron"], [PROFILE, OTHER])) == ["cron"]


def test_scope_view_drops_the_source_without_the_toolset_and_keeps_the_own_profile():
    view = TS.scope_view(_scopes(["inbox"]), "cron", [PROFILE, OTHER])
    assert view.native is False and view.profiles == []
    # a single-toolset key reads every profile it is authorized for, like any other key
    view = TS.scope_view(_scopes(["cron"], [PROFILE, OTHER]), "cron", [PROFILE, OTHER])
    assert view.native is True and view.profiles == [PROFILE, OTHER]
    view = TS.scope_view(_scopes(["*"]), "cron", [PROFILE, OTHER])
    assert view.profiles == [PROFILE, OTHER]


def test_single_toolset_inbox_view_matches_status_view_across_profiles():
    """F2: every view (inbox included) uses the same profile set for a single-toolset multi-profile key."""
    from hermcp.ledger_page import inbox_profiles
    sc = _scopes(["inbox"], [PROFILE, OTHER])
    assert inbox_profiles(sc, [PROFILE, OTHER]) == [PROFILE, OTHER]
    assert TS.scope_view(sc, "inbox", [PROFILE, OTHER]).profiles == [PROFILE, OTHER]


# --------------------------------------------------------------------------- fixtures
@pytest.fixture()
def home(tmp_path, monkeypatch):
    h = tmp_path / "hh"
    for name in (PROFILE, OTHER):
        (h / "profiles" / name).mkdir(parents=True, exist_ok=True)
        (h / "profiles" / name / "config.yaml").write_text(f"model:\n  default: {name}-model\n")
    (h / "config.yaml").write_text("model:\n  default: m\n")
    serve_profiles(h, [PROFILE, OTHER])      # #150: the session aggregate reads the served roster only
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
    monkeypatch.setattr(OV, "profile_details", lambda names, gw, with_skills=True, debug=False, with_mcp=True: details)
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


# --------------------------------------------------------------------------- ledger (#152 digest)
def _status(home, toolsets, profiles=(PROFILE,)):
    reg, st = load_all(), _settings(home)
    principal = Principal("k1", "scope-key", _scopes(toolsets, profiles))
    res = reg.invoke("ledger", {}, principal, st, None)
    assert res["ok"], res
    return res["result"]


def _cron_jobs_for(home, profile, *, failed=1, total=2):
    d = home / "profiles" / profile / "cron"
    d.mkdir(parents=True, exist_ok=True)
    jobs = [{"id": f"j{i}", "name": f"n{i}", "enabled": True, "state": "scheduled",
             "last_status": "error" if i < failed else "ok"} for i in range(total)]
    (d / "jobs.json").write_text(json.dumps({"jobs": jobs}))


def _seed_inbox(home):
    box = get_inbox(_settings(home))
    box.push_system(kind="run_failed", summary="secret run text", run_id="run_1", profile=PROFILE,
                    requester="x", dedupe_key="run_1:failed")
    return box


def test_ledger_without_inbox_has_no_run_count_and_no_run_rows(home):
    _seed_inbox(home)
    out = _status(home, ["status", "kanban", "cron"])
    assert "running" not in out                     # the inbox toolset owns the runs
    assert not [a for a in out["attention"] if a["kind"] in ("failed_runs_24h", "waiting_for_approval")]
    assert "secret run text" not in json.dumps(out)
    assert not any("inbox" in str(n) for n in out["next"])


def test_ledger_with_inbox_counts_the_failed_run(home):
    _seed_inbox(home)
    out = _status(home, ["status", "inbox", "kanban", "cron"])
    assert "running" in out and out["running"] == 0
    assert [a["count"] for a in out["attention"] if a["kind"] == "failed_runs_24h"] == [1]
    assert "secret run text" not in json.dumps(out)      # a count, never the summary


def test_ledger_without_cron_counts_no_job_error(home):
    _cron_jobs_for(home, PROFILE, failed=1)
    out = _status(home, ["status", "inbox", "kanban"])
    assert not [a for a in out["attention"] if a["kind"] == "failed_cron"]


def test_ledger_with_cron_counts_the_failed_job(home):
    _cron_jobs_for(home, PROFILE, failed=1)
    out = _status(home, ["status", "inbox", "kanban", "cron"])
    assert [a["count"] for a in out["attention"] if a["kind"] == "failed_cron"] == [1]


# --------------------------------------------------------------------------- gateway detail (#153/#159)
def _health(home, toolsets):
    reg, st = load_all(), _settings(home)
    principal = Principal("k1", "scope-key", _scopes(toolsets, (PROFILE,)))
    res = reg.invoke("gateway", {"detail": True}, principal, st, None)
    assert res["ok"], res
    return res["result"]


def test_gateway_detail_without_mcp_and_skills_has_neither(home, monkeypatch):
    from hermcp.adapters import overview as OV
    from hermcp.tools import status as status_tools
    seen = {}

    def fake(names, gw, **kw):
        seen.update(kw)                     # the source is asked for neither set
        return _details()

    monkeypatch.setattr(OV, "profile_details", fake)
    (home / "gateway_state.json").write_text(json.dumps(
        {"pid": __import__("os").getpid(), "gateway_state": "running", "platforms": {},
         "served_profiles": [PROFILE]}))
    monkeypatch.setattr(status_tools, "list_profile_names", lambda: [PROFILE, OTHER])
    monkeypatch.setattr(status_tools, "_version_facts",
                        lambda code_version=None: {"version": "v", "code_version": code_version, "available": False})
    out = _health(home, ["status", "inbox"])
    row = out["profiles"][PROFILE]
    assert "mcp" not in row and "skills" not in row and "config_source" not in row
    assert seen["with_mcp"] is False and seen["with_skills"] is False
    assert "outline" not in json.dumps(row) and "40" not in json.dumps(row)


def test_gateway_detail_with_mcp_and_skills_does_not_add_them(home, monkeypatch):
    """`gateway` never carries the MCP set or the skill counts (#153): both belong to other toolsets and are
    switched off at the source even for a key that holds them, so nothing is built and then dropped (#159)."""
    from hermcp.adapters import overview as OV
    from hermcp.tools import status as status_tools
    seen = {}

    def fake(names, gw, **kw):
        seen.update(kw)
        return _details()

    monkeypatch.setattr(OV, "profile_details", fake)
    (home / "gateway_state.json").write_text(json.dumps(
        {"pid": __import__("os").getpid(), "gateway_state": "running", "platforms": {},
         "served_profiles": [PROFILE]}))
    monkeypatch.setattr(status_tools, "list_profile_names", lambda: [PROFILE, OTHER])
    monkeypatch.setattr(status_tools, "_version_facts",
                        lambda code_version=None: {"version": "v", "code_version": code_version, "available": False})
    out = _health(home, ["status", "mcp", "skills"])
    row = out["profiles"][PROFILE]
    assert "mcp" not in row and "skills" not in row
    assert seen["with_mcp"] is False and seen["with_skills"] is False
    assert "outline" not in json.dumps(row) and '"total": 40' not in json.dumps(row)


def test_profile_details_does_not_read_the_mcp_set_without_the_toolset(home, monkeypatch):
    """The source itself is not asked for the MCP set, so nothing is built and then dropped."""
    from hermcp.adapters import overview as OV
    called = []
    monkeypatch.setattr(OV, "mcp_sets", lambda cfg: called.append(cfg) or {"enabled": ["outline"], "disabled": []})
    monkeypatch.setattr(OV, "raw_config", lambda n: {"mcp_servers": {"outline": {}}})
    monkeypatch.setattr(OV, "served_info", lambda: {"status": "known", "served": [PROFILE], "reason": "test"})
    row = OV.profile_details([PROFILE], {}, with_skills=False, with_mcp=False)[PROFILE]
    assert "mcp" not in row and called == []
    row = OV.profile_details([PROFILE], {}, with_skills=False, with_mcp=True)[PROFILE]
    assert row["mcp"]["enabled"] == ["outline"] and called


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
        runs = [{"run_id": "cr-1", "job_id": "j-1", "job_name": "nightly",
                 "status": "completed", "started_at": "2026-12-22T10:00:00Z"}] if (args or {}).get("profile") == PROFILE else []
        return {"ok": True, "result": {"count": len(runs), "runs": runs}}

    class R:
        invoke = staticmethod(spy)

    monkeypatch.setattr("hermcp.ledger_detail._read_reachable_profiles", lambda *a, **k: [PROFILE, OTHER])
    out = list_cron(R(), Principal("k1", "k", _scopes(["sessions"], (PROFILE,))), st, {}, {})
    assert out["items"] == [] and out["total"] == 0 and not [c for c in calls if c[0] == "cron_runs"]
    out = list_cron(R(), Principal("k1", "k", _scopes(["cron"], (PROFILE, OTHER))), st, {}, {})
    assert [r["job_id"] for r in out["items"]] == ["j-1"]
    # the key holds two profiles: the cron toolset reads both (F2, #159); the stub answers for PROFILE only
    assert [args.get("profile") for name, args in calls if name == "cron_runs"] == [PROFILE, OTHER]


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


# --------------------------------------------------------------------------- ledger detail: runs, approvals, peek
def _seed_run(home, *, run_id="run_x", session_id="sess_x", summary="run free text"):
    box = get_inbox(_ledger_settings(home))
    box.push_system(kind="run_failed", summary=summary, run_id=run_id, profile=PROFILE,
                    requester="k", dedupe_key=f"{run_id}:failed", session_id=session_id)
    return box


def _seed_approval(home, *, approval_key="appr_x", session_id=SESSION):
    box = get_inbox(_ledger_settings(home))
    box.open_approval(approval_key=approval_key, summary="s", profile=PROFILE, origin="hook",
                      approval_id=f"req_{approval_key}", action="cmd_x", rationale="rat_x",
                      session_id=session_id)
    return box


def _ledger_call(home, toolsets, profiles=(PROFILE,), approvals=False):
    from hermcp.ledger_page import read_only_principal
    principal = read_only_principal(Principal("k1", "k", Scopes(access="read", toolsets=list(toolsets),
                                                               profiles=list(profiles), approvals=approvals)))
    return principal, _ledger_settings(home)


def test_ledger_runs_without_inbox_has_no_run_row_at_all(home):
    """The row comes from the inbox store: without `inbox` it is not read, so no summary and no id."""
    from hermcp.ledger_detail import list_runs
    _seed_run(home)
    principal, st = _ledger_call(home, ["status", "profiles"])
    out = list_runs(load_all(), principal, st, {}, {})
    assert out["items"] == [] and out["total"] == 0
    assert "run_x" not in json.dumps(out) and "run free text" not in json.dumps(out)


def test_ledger_runs_with_inbox_shows_the_run(home):
    from hermcp.ledger_detail import list_runs
    _seed_run(home)
    principal, st = _ledger_call(home, ["status", "inbox"])
    out = list_runs(load_all(), principal, st, {}, {})
    assert [r["id"] for r in out["items"]] == ["run_x"]


def test_ledger_runs_without_sessions_has_no_session_fields(home):
    """The run is the inbox toolset's, the session id/title on it are the sessions toolset's."""
    from hermcp.ledger_detail import list_runs
    _seed_run(home, session_id="sess_secret")
    principal, st = _ledger_call(home, ["inbox"])
    out = list_runs(load_all(), principal, st, {}, {})
    row = out["items"][0]
    assert row["id"] == "run_x"
    assert row["session_id"] is None and row["session_title"] is None and row["started_by"] is None
    assert "sess_secret" not in json.dumps(out)


def test_ledger_runs_with_sessions_carries_them(home):
    from hermcp.ledger_detail import list_runs
    _seed_run(home, session_id="sess_secret")
    principal, st = _ledger_call(home, ["inbox", "sessions"])
    out = list_runs(load_all(), principal, st, {}, {})
    assert out["items"][0]["session_id"] == "sess_secret"


def test_ledger_approvals_without_inbox_read_no_approval_rows(home):
    """Even with the approvals scope, the rows are inbox rows: no inbox toolset, no row."""
    from hermcp.ledger_detail import list_approvals
    _seed_approval(home)
    principal, st = _ledger_call(home, ["profiles"], profiles=(PROFILE,), approvals=True)
    out = list_approvals(load_all(), principal, st, {}, {})
    assert out["items"] == [] and "appr_x" not in json.dumps(out)


def test_ledger_approvals_with_inbox_list_the_row(home):
    from hermcp.ledger_detail import list_approvals
    _seed_approval(home)
    principal, st = _ledger_call(home, ["inbox", "profiles"], profiles=(PROFILE,), approvals=True)
    out = list_approvals(load_all(), principal, st, {}, {})
    assert [r["id"] for r in out["items"]] == ["appr_x"]


def test_peek_run_without_inbox_reveals_nothing_from_the_store(home):
    from hermcp.ledger_detail import build_peek
    _seed_run(home, session_id="sess_secret", summary="peek free text")
    principal, st = _ledger_call(home, ["status", "sessions", "profiles"])
    out = build_peek(load_all(), principal, st, {}, "run", "run_x")
    assert "peek free text" not in json.dumps(out) and "sess_secret" not in json.dumps(out)
    assert out["title"] == "" and out["session_id"] is None


def test_peek_run_with_inbox_takes_the_row_from_the_store(home):
    """The store row is read again, so the title and the session id it names come through."""
    from hermcp.ledger_detail import _find_run_event, build_peek
    _seed_run(home, session_id="sess_secret", summary="peek free text")
    principal, st = _ledger_call(home, ["inbox", "sessions", "profiles"])
    row = _find_run_event(st, "run_x", PROFILE, profiles=[PROFILE])
    assert row["session_id"] == "sess_secret" and row["summary"] == "peek free text"
    out = build_peek(load_all(), principal, st, {}, "run", "run_x")
    assert out["title"] == "peek free text"                      # the inbox row was read


def test_ledger_page_without_the_approvals_scope_shows_no_approval_rows(home, monkeypatch):
    """`*` never implies `approvals`: the control for the page fixture."""
    from hermcp.ledger_page import build_overview
    _seed_approval(home)
    principal, st = _ledger_call(home, ["*"], profiles=("*",), approvals=False)
    out = build_overview(load_all(), principal, st, {}, "", )
    assert out["sections"]["approvals"]["count"] == 0
    assert "appr_x" not in json.dumps(out)
    assert [a for a in out["attention"]["waiting"]] == []


def test_ledger_page_with_the_approvals_scope_shows_the_waiting_row(home):
    from hermcp.ledger_page import build_overview
    _seed_approval(home)
    principal, st = _ledger_call(home, ["*"], profiles=("*",), approvals=True)
    out = build_overview(load_all(), principal, st, {}, "")
    assert [a["approval_key"] for a in out["attention"]["waiting"]] == ["appr_x"]


# --------------------------------------------------------------------------- ledger attention: window and read state
def test_ledger_attention_keeps_the_hours_window_for_every_key(home):
    """A row outside the window is not a failure of today — for `*` keys too.

    The page asks the shared tool (``inbox_attention``) for its buckets, so the window and the read
    state are the tool's and cannot drift from what a key calling it directly sees (issue #159).
    """
    from hermcp.ledger_page import _attention, inbox_profiles
    box = get_inbox(_ledger_settings(home))
    box.push_system(kind="run_failed", summary="old failure", run_id="run_old", profile=PROFILE,
                    requester="k", dedupe_key="run_old:failed")
    with box._session() as db:                       # age the row past every window
        db.execute("UPDATE events SET ts = ? WHERE run_id = 'run_old'", (0.0,))
        db.commit()
    reg = load_all()
    for toolsets in (["*"], ["inbox"]):
        principal = Principal("k1", "k", _scopes(toolsets, (PROFILE,)))
        errors: dict = {}
        profiles = inbox_profiles(principal.scopes, [PROFILE])
        out = _attention(reg, principal, _ledger_settings(home), profiles, {}, 24, errors)
        assert out["failed_runs_24h"] == 0, toolsets
        assert out["attention"] == [] and out["waiting"] == [] and out["interrupted"] == []
        assert "old failure" not in json.dumps(out) and "run_old" not in json.dumps(out)


def test_ledger_attention_and_the_tool_agree_on_a_fresh_failure(home):
    from hermcp.ledger_page import _attention, inbox_profiles
    box = get_inbox(_ledger_settings(home))
    box.push_system(kind="run_failed", summary="fresh failure", run_id="run_new", profile=PROFILE,
                    requester="k", dedupe_key="run_new:failed")
    principal = Principal("k1", "k", _scopes(["*"], (PROFILE,)))
    errors: dict = {}
    reg = load_all()
    out = _attention(reg, principal, _ledger_settings(home),
                     inbox_profiles(principal.scopes, [PROFILE]), {}, 24, errors)
    tool = reg.invoke("inbox_attention", {"hours": 24}, principal, _ledger_settings(home), None)
    assert out["failed_runs_24h"] == 1
    assert out["failed_runs_24h"] == (tool["result"]["counts"]["failed_runs_24h"])
