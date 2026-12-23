"""Issue #159 final QA: the profile rule per toolset, the cron peek gate, and the ops guards.

F1  orchestration_overview does not read the MCP set of a key without the mcp toolset.
F2  a single named toolset does not narrow the profile set; every view uses the key's profiles.
F3  the cron peek reads no cron run without the cron toolset (paired with the positive case).
F4  restart plans and the gateway journal respect the key's profiles, admin included.
F5  outside-profile matrix: status, inbox and orchestration never carry another profile's rows.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from hermcp.adapters import overview as OV
from hermcp.adapters.inbox_store import get_inbox
from hermcp.ledger_detail import build_peek
from hermcp.ledger_page import read_only_principal
from hermcp.registry import Principal
from hermcp.scopes import Scopes
from hermcp.settings import load_settings
from hermcp.tools import load_all
from hermcp.tools import ops as O
from hermcp.tools import orch as orch_tools

PROFILE = "p1"
OTHER = "p2"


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


def _ledger_settings(home):
    return load_settings({"HERMES_HOME": str(home), "HERMCP_LEDGER_AUTH": "key",
                          "HERMCP_ALLOWED_PROFILES": f"{PROFILE},{OTHER}"})


def _scopes(toolsets, profiles=(PROFILE,), approvals=False, access="read"):
    return Scopes(access=access, toolsets=list(toolsets), profiles=list(profiles), approvals=approvals)


def _seed_both(home):
    """One failed run per profile: the OTHER text must never leave a key that does not own OTHER."""
    box = get_inbox(_settings(home))
    box.push_system(kind="run_failed", summary="P1-own-text", run_id="run_p1", profile=PROFILE,
                    requester="x", dedupe_key="run_p1:failed")
    box.push_system(kind="run_failed", summary="OTHER-secret-text", run_id="run_p2", profile=OTHER,
                    requester="x", dedupe_key="run_p2:failed")


# ----------------------------------------------------------------------------- F1
def _details_for(names):
    base = {PROFILE: {"model": "m-a", "provider": "p", "fallback_chain": [], "toolsets": ["terminal"],
                      "platform_toolsets": {}, "served": True, "parked": False,
                      "adapters": {"connected": [], "stale_entries": []}, "skills": None},
            OTHER: {"model": "m-c", "provider": "p", "fallback_chain": [], "toolsets": ["terminal"],
                    "platform_toolsets": {}, "served": True, "parked": False,
                    "adapters": {"connected": [], "stale_entries": []}, "skills": None}}
    return {n: base[n] for n in names}


def _stub_overview(monkeypatch, seen):
    """Overview sections stubbed inline; profile_details records the flags it was called with."""
    def fake(names, gw, with_skills=True, debug=False, with_mcp=True):
        seen["with_mcp"] = with_mcp
        seen["names"] = list(names)
        return {n: {**row, **({"mcp": {"enabled": ["outline"], "disabled": []}} if with_mcp else {})}
                for n, row in _details_for(names).items()}

    monkeypatch.setattr(OV, "profile_details", fake)
    monkeypatch.setattr(OV, "cron_summary", lambda profile: {"jobs": 0, "active": 0, "paused": 0})
    monkeypatch.setattr(OV, "mcp_sets", lambda cfg: {"enabled": ["outline"], "disabled": []})
    monkeypatch.setattr(OV, "raw_config", lambda profile: {"mcp_servers": {"outline": {}}})
    monkeypatch.setattr(orch_tools, "_kanban_summary", lambda: {"config": {}, "boards": []})
    monkeypatch.setattr(orch_tools, "_plugins_config_summary", lambda: {"enabled_in_config": []})
    monkeypatch.setattr(orch_tools, "_gateway_state", lambda home: {"state": "running", "pid": 1, "pid_alive": True,
                                                                   "health": "ok", "platforms": {}, "attention": []})
    monkeypatch.setattr(orch_tools, "served_info", lambda: {"status": "known", "served": [PROFILE, OTHER],
                                                            "reason": "test"})
    monkeypatch.setattr(orch_tools, "list_profile_names", lambda: [PROFILE, OTHER])
    monkeypatch.setattr(orch_tools, "approvals_overview", lambda ctx, names, info: {})


def _run_overview(home, toolsets, profiles=(PROFILE,)):
    from hermcp.tools import orch as mod
    saved = {name: getattr(mod, name) for name in ("meta",)}

    class _Now:
        def __init__(self, fn, args, kwargs):
            self._value = fn(*args, **kwargs)

        def result(self):
            return self._value

    mod.meta = SimpleNamespace(submit=lambda ex, fn, *a, **kw: _Now(fn, a, kw))
    try:
        reg, st = load_all(), _settings(home)
        principal = Principal("k1", "scope-key", _scopes(toolsets, profiles))
        res = reg.invoke("orchestration_overview", {}, principal, st, None)
    finally:
        for name, value in saved.items():
            setattr(mod, name, value)
    assert res["ok"], res
    return res["result"]


def test_f1_overview_does_not_read_the_mcp_set_without_the_mcp_toolset(home, monkeypatch):
    seen: dict = {}
    _stub_overview(monkeypatch, seen)
    out = _run_overview(home, ["status", "inbox", "kanban", "cron", "skills", "plugins"])
    assert seen["with_mcp"] is False
    assert "outline" not in json.dumps(out) and "mcp_default" not in out
    assert "mcp_enabled" not in out["profiles"][PROFILE]


def test_f1_overview_reads_the_mcp_set_with_the_mcp_toolset(home, monkeypatch):
    seen: dict = {}
    _stub_overview(monkeypatch, seen)
    out = _run_overview(home, ["status", "inbox", "kanban", "cron", "skills", "plugins", "mcp"])
    assert seen["with_mcp"] is True
    assert out["profiles"][PROFILE]["mcp_enabled"] == ["outline"]


# ----------------------------------------------------------------------------- F2
def test_f2_single_toolset_key_on_two_profiles_sees_both_in_every_view(home):
    from hermcp.ledger_page import inbox_profiles
    from hermcp import toolsets as TS
    sc = _scopes(["inbox"], (PROFILE, OTHER))
    assert TS.scope_view(sc, "inbox", [PROFILE, OTHER]).profiles == [PROFILE, OTHER]
    assert inbox_profiles(sc, [PROFILE, OTHER]) == [PROFILE, OTHER]
    _seed_both(home)
    reg, st = load_all(), _settings(home)
    principal = Principal("k1", "k", _scopes(["inbox"], (PROFILE, OTHER)))
    res = reg.invoke("inbox_list", {}, principal, st, None)
    assert res["ok"], res
    assert "OTHER-secret-text" in json.dumps(res["result"])


# ----------------------------------------------------------------------------- F3
class _Registry:
    def __init__(self, calls):
        self.calls = calls

    def invoke(self, name, args, principal, settings, audit, via=""):
        self.calls.append((name, dict(args or {})))
        return {"ok": True, "result": {"count": 1, "runs": [{
            "run_id": "cr-1", "job_id": "j-1", "job_name": "nightly", "status": "completed",
            "started_at": "2026-12-22T10:00:00Z", "profile": PROFILE}]}}


def _peek_cron(home, toolsets, calls, monkeypatch):
    from hermcp import ledger_detail as LD
    monkeypatch.setattr(LD, "_read_reachable_profiles", lambda *a, **k: [PROFILE, OTHER])
    principal = read_only_principal(Principal("k1", "k", _scopes(toolsets, (PROFILE,))))
    return build_peek(_Registry(calls), principal, _ledger_settings(home), {}, "cron", "cr-1",
                      profile=PROFILE, job="j-1")


def test_f3_cron_peek_reads_no_cron_run_without_the_cron_toolset(home, monkeypatch):
    calls: list = []
    out = _peek_cron(home, ["status", "sessions", "profiles"], calls, monkeypatch)
    assert [c for c in calls if c[0] == "cron_runs"] == []
    assert out["ok"] is False and "nightly" not in json.dumps(out)


def test_f3_cron_peek_reads_the_run_with_the_cron_toolset(home, monkeypatch):
    calls: list = []
    out = _peek_cron(home, ["cron"], calls, monkeypatch)
    assert [c[0] for c in calls if c[0] == "cron_runs"] == ["cron_runs"]
    assert out["ok"] is True and out["title"] == "nightly"


# ----------------------------------------------------------------------------- F4
def test_f4_restart_plan_scope_is_the_keys_profiles_for_restricted_keys():
    restricted = SimpleNamespace(principal=Principal("k1", "k", Scopes(access="admin", toolsets=["*"],
                                                                       profiles=[PROFILE])))
    unrestricted = SimpleNamespace(principal=Principal("k1", "k", Scopes(access="admin", toolsets=["*"],
                                                                         profiles=["*"])))
    assert O._restricted_profiles(restricted) == {PROFILE}
    assert O._restricted_profiles(unrestricted) is None


def test_f4_restricted_admin_key_gets_no_gateway_journal_or_restart(home):
    reg, st = load_all(), _settings(home)
    principal = Principal("k1", "k", Scopes(access="admin", toolsets=["*"], profiles=[PROFILE]))
    for tool, args in (("ops_gateway_logs", {}), ("gateway_restart", {"confirm": False})):
        res = reg.invoke(tool, args, principal, st, None)
        assert res["ok"] is False and res["error"]["code"] == "forbidden", (tool, res)


# ----------------------------------------------------------------------------- F5
_COMBOS = [
    ["status"], ["inbox"], ["status", "inbox"], ["status", "inbox", "kanban", "cron"],
    ["status", "inbox", "kanban", "cron", "mcp", "skills", "plugins", "sessions"], ["*"],
]


@pytest.mark.parametrize("toolsets", _COMBOS, ids=lambda t: "+".join(t))
def test_f5_outside_profile_rows_never_leave_a_key_for_one_profile(home, monkeypatch, toolsets):
    _seed_both(home)
    seen: dict = {}
    _stub_overview(monkeypatch, seen)
    reg, st = load_all(), _settings(home)
    principal = Principal("k1", "k", _scopes(toolsets, (PROFILE,)))

    # a key calls only the reads of the toolsets it holds; the overview is always asked
    status = reg.invoke("hermes_status", {}, principal, st, None) if "status" in toolsets or "*" in toolsets else None
    if status is not None:
        assert status["ok"], status
    inbox = reg.invoke("inbox_list", {}, principal, st, None) if "inbox" in toolsets or "*" in toolsets else None
    if inbox is not None:
        assert inbox["ok"], inbox
    overview = _run_overview(home, toolsets, (PROFILE,)) if ("status" in toolsets or "*" in toolsets) else None
    if overview is not None:
        assert OTHER not in json.dumps(overview.get("profiles", {})), toolsets
        assert seen.get("names") == [PROFILE], seen

    for label, payload in (("status", status and status["result"]), ("inbox", inbox and inbox["result"]),
                           ("overview", overview)):
        if payload is None:
            continue
        text = json.dumps(payload, default=str)
        assert "OTHER-secret-text" not in text, label
        assert "run_p2" not in text, label
