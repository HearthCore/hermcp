"""Issue #152: `hermes_status` becomes ONE compact `ledger` digest.

`hermes_status` is unregistered (no alias, no `hermes_` prefix): `ledger` takes its slot on the
`status` toolset with the same scopes. The default answer carries a verdict, a running count, an
`attention` list (counts and ids only, never text) and `next` hints that only ever name tools the
calling key may actually call.

Every case goes through the real MCP registry (`registry.invoke`, the same door `tools/call` uses),
so the scope gate and the permission/profile narrowing of #159 apply exactly as in production:

* `hermes_status` is gone: not registered, not advertised, not callable.
* the default shape is compact: verdict, running (int), attention (list), next (list of names).
* without the `inbox` toolset there is no run count and no run attention row.
* without the `cron` toolset there is no failed-cron count.
* without the `approvals` scope no approval row, count or hint.
* a key bound to one profile never sees another profile's data, counts included.
* `next` never names a tool the key cannot call; a toolset the key lacks is not named at all.
* `_meta` is opt-in on this tool (the registry's global block is suppressed by the handler).
"""
from __future__ import annotations

import json

import pytest

from hermcp.adapters.inbox_store import get_inbox
from hermcp.registry import Principal
from hermcp.scopes import Scopes
from hermcp.settings import load_settings
from hermcp.tools import load_all

PROFILE = "p1"
OTHER = "p2"
DIGEST = "ledger"

#: the compact default shape — anything else in the default answer is a finding
KEYS = {"verdict", "profiles", "running", "agents_running", "attention", "next"}
ATTENTION_KINDS = {"approvals", "failed_runs_24h", "failed_cron", "waiting_for_approval"}


@pytest.fixture()
def short_home(monkeypatch):
    """Socket paths are limited to ~108 bytes: the control socket lives in a short temp dir (as in test_agents_live)."""
    import shutil
    import tempfile
    from pathlib import Path
    h = Path(tempfile.mkdtemp(prefix="hl"))
    for name in (PROFILE, OTHER):
        (h / "profiles" / name).mkdir(parents=True, exist_ok=True)
        (h / "profiles" / name / "config.yaml").write_text(f"model:\n  default: {name}-model\n")
    (h / "config.yaml").write_text("model:\n  default: m\n")
    monkeypatch.setenv("HERMES_HOME", str(h))
    monkeypatch.setenv("HERMCP_HERMES_BIN", str(__import__("pathlib").Path(__file__).with_name("fake_hermes.py")))
    yield h
    shutil.rmtree(h, ignore_errors=True)


def _native_answer(profile_api: str = PROFILE) -> dict:
    """What the gateway's `active-work` answers: a native chat of each profile, an API run, a cron job."""
    return {"active_agents": 4, "pid": 4242, "active_work": [
        {"kind": "chat", "session": f"agent:{PROFILE}:telegram:dm:111", "pid": 4242, "elapsed_s": 9.0,
         "idle_s": 0.5, "current_tool": "terminal", "model": "m"},
        {"kind": "chat", "session": f"agent:{OTHER}:telegram:dm:222", "pid": 4242, "elapsed_s": 3.0,
         "idle_s": 0.1, "current_tool": None, "model": "m"},
        {"kind": "chat", "session": f"agent:{profile_api}:api_server:dm:run_api1", "pid": 4242, "elapsed_s": 20.0,
         "idle_s": 1.0, "current_tool": "read", "model": "m"},
        {"kind": "cron", "job_id": "job-nightly", "elapsed_s": 5.0, "pid": 4243, "external": False,
         "wedged": False, "restart_safe": True},
    ]}


def _gateway(short_home, answer=None):
    from test_agents_live import FakeGateway
    return FakeGateway(short_home, answer=answer if answer is not None else _native_answer())


def _run_ledger(home, toolsets, profiles=(PROFILE,), approvals=False, deny=(), **args):
    reg = load_all()
    sc = Scopes(access="read", toolsets=list(toolsets), profiles=list(profiles), approvals=approvals,
                deny_tools=list(deny))
    out = reg.invoke(DIGEST, args, Principal("k1", "digest-key", sc), _settings(home), None)
    assert out["ok"], out
    return out["result"]


# --------------------------------------------------------------------------- agents_running (#152 review)
def test_agents_running_counts_native_work_without_the_inbox_toolset(short_home):
    """No inbox: no run count, but the native chats and the API run still count — no false zero (#152 review)."""
    g = _gateway(short_home)
    try:
        out = _run_ledger(short_home, ["status"], profiles=("*",))
    finally:
        g.close()
    assert "running" not in out
    assert out["agents_running"] == 3              # two native chats (both profiles) + the API run
    assert "agents_note" not in out


def test_agents_running_with_inbox_counts_an_api_run_once(short_home):
    """The own API run is in `running` and in the gateway list: it is counted once, in `running`."""
    box = get_inbox(_settings(short_home))
    box.add_watch(run_id="run_api1", profile=PROFILE, session_id=None, key_id="k1", key_name="digest-key")
    g = _gateway(short_home)
    try:
        out = _run_ledger(short_home, ["status", "inbox"], profiles=("*",))
    finally:
        g.close()
    assert out["running"] == 1
    assert out["agents_running"] == 2              # the chat of PROFILE and the chat of OTHER, not the run again
    assert "agents_live" in out["next"]            # a visible agent is named, and the tool is callable


def test_cron_rows_count_only_with_the_cron_toolset(short_home):
    g = _gateway(short_home)
    try:
        without = _run_ledger(short_home, ["status"], profiles=("*",))
        with_cron = _run_ledger(short_home, ["status", "cron"], profiles=("*",))
    finally:
        g.close()
    assert without["agents_running"] == 3
    assert with_cron["agents_running"] == 4        # the cron job is one more agent, only for this key


def test_a_profile_bound_key_counts_only_its_own_agents(short_home):
    g = _gateway(short_home)
    try:
        out = _run_ledger(short_home, ["status"], profiles=(OTHER,))
    finally:
        g.close()
    assert out["agents_running"] == 1              # OTHER's native chat only, never PROFILE's work


def test_without_the_gateway_socket_the_agent_count_is_unknown_not_zero(short_home):
    out = _run_ledger(short_home, ["status"])
    assert out["agents_running"] is None and out["agents_note"]
    assert "control socket" in out["agents_note"]


def test_agents_running_is_absent_from_the_key_when_nothing_runs(short_home):
    g = _gateway(short_home, answer={"active_agents": 0, "pid": 4242, "active_work": []})
    try:
        out = _run_ledger(short_home, ["status"])
    finally:
        g.close()
    assert out["agents_running"] == 0             # a real zero: the gateway answered and listed nothing
    assert "agents_live" not in out["next"]


# --------------------------------------------------------------------------- next filter with deny_tools (#152 review)
@pytest.mark.parametrize("deny", [
    ("runs_active",), ("inbox_list",), ("status_gateway",), ("approvals_pending",), ("cron_list",),
    ("agents_live",), ("runs_active", "inbox_list", "approvals_pending", "cron_list", "agents_live"),
])
def test_next_never_names_a_denied_tool(short_home, deny):
    _seed(short_home)
    _cron_jobs(short_home, PROFILE, failed=1)
    g = _gateway(short_home)
    try:
        out = _run_ledger(short_home, ["status", "inbox", "cron"], approvals=True, deny=deny)
    finally:
        g.close()
    hinted = _hinted_tools(" ".join(map(str, out["next"])))
    assert not (hinted & set(deny)), (deny, out["next"])
    reg = load_all()
    sc = Scopes(access="read", toolsets=["status", "inbox", "cron"], profiles=[PROFILE], approvals=True,
                deny_tools=list(deny))
    assert hinted <= _tools_of(reg, sc), out["next"]


def test_next_hints_all_pass_through_the_one_filter(short_home):
    """With the approvals scope but no approvals toolset, approvals_pending is not named (as before), and with the
    toolset denied as a single tool the count stays while the hint goes."""
    _seed(short_home)
    out = _run_ledger(short_home, ["status", "inbox"], approvals=True, deny=("approvals_pending",))
    assert any(r["kind"] == "approvals" for r in out["attention"])
    assert "approvals_pending" not in out["next"]


def test_failed_cron_hint_names_cron_list_only_when_allowed(short_home):
    _cron_jobs(short_home, PROFILE, failed=2)
    allowed = _run_ledger(short_home, ["status", "cron"])
    assert any(r["kind"] == "failed_cron" for r in allowed["attention"])
    assert "cron_list" in allowed["next"]
    denied = _run_ledger(short_home, ["status", "cron"], deny=("cron_list",))
    assert any(r["kind"] == "failed_cron" for r in denied["attention"])   # the count stays
    assert "cron_list" not in denied["next"]


# --------------------------------------------------------------------------- _meta: the registry's collector
def test_meta_on_ledger_comes_from_the_registry_collector_and_duration(short_home):
    """Opt-in `_meta=true` carries the sources this very call collected (the gateway socket) and the real duration.
    A nested collector would have reported no sources and a clock read at build time (#152 review)."""
    g = _gateway(short_home)
    try:
        reg = load_all()
        sc = Scopes(access="read", toolsets=["status"], profiles=[PROFILE])
        res = reg.invoke(DIGEST, {"_meta": True}, Principal("k1", "digest-key", sc), _settings(short_home), None)
    finally:
        g.close()
    assert res["ok"], res
    m = res["result"]["_meta"]
    assert "socket" in m["sources"] and m["source"] != "computed", m
    assert m["duration_ms"] >= 0 and m["generated_at"] > 0
    assert "meta" not in res                       # the block rides in the result, once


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


def _scopes(toolsets, profiles=(PROFILE,), approvals=False, access="read"):
    return Scopes(access=access, toolsets=list(toolsets), profiles=list(profiles), approvals=approvals)


def _call(home, toolsets, profiles=(PROFILE,), approvals=False, access="read"):
    """A caller the way a client reaches hermcp: one principal, the real registry."""
    reg, st = load_all(), _settings(home)
    principal = Principal("k1", "digest-key", _scopes(toolsets, profiles, approvals, access))
    return lambda tool, /, **args: reg.invoke(tool, args, principal, st, None)


def _seed(home):
    """Attention of every kind, in both profiles: a failure, a waiting approval, a waiting run."""
    box = get_inbox(_settings(home))
    box.push_system(kind="run_failed", summary="P1-own-text", run_id="run_p1", profile=PROFILE,
                    requester="x", dedupe_key="run_p1:failed")
    box.push_system(kind="run_failed", summary="OTHER-secret-text", run_id="run_p2", profile=OTHER,
                    requester="x", dedupe_key="run_p2:failed")
    box.open_approval(approval_key="appr-p1", summary="P1-approval-text", profile=PROFILE, origin="hook",
                      session_id="sess_p1", approval_id="req-secret-p1", action="secret-action-p1",
                      rationale="secret-rationale-p1")
    box.open_approval(approval_key="appr-p2", summary="OTHER-approval-text", profile=OTHER, origin="hook",
                      session_id="sess_p2", approval_id="req-secret-p2")
    box.push_system(kind="needs_approval", summary="P1-run-waits", run_id="run_w1", profile=PROFILE,
                    requester="x", dedupe_key="run_w1:needs")
    return box


def _cron_jobs(home, profile, *, failed=0, total=3):
    """jobs.json is all `cron_summary` reads: no Hermes state, no new scan (OV.cron_summary)."""
    d = home / "profiles" / profile / "cron"
    d.mkdir(parents=True, exist_ok=True)
    jobs = [{"id": f"job{profile}{i}", "name": f"nightly-{profile}-{i}", "enabled": i >= failed,
             "state": "scheduled" if i >= failed else "paused",
             "last_status": "error" if i < failed else "ok",
             "last_run_at": "2026-12-22T03:00:00Z", "last_error": "secret-cron-error" if i < failed else None}
            for i in range(total)]
    (d / "jobs.json").write_text(json.dumps({"jobs": jobs}))


def _tools_of(reg, scopes):
    """The names a key may actually run — `tools/list` and `hermes_call` both gate on `tool_allowed`."""
    return {t.name for t in reg.tools.values() if scopes.tool_allowed(t)[0]}


def _hinted_tools(text):
    """Tool names a `next` hint mentions, by exact word."""
    from hermcp.tools import load_all
    names = set(load_all().tools)
    return {n for n in names if n in text.replace("(", " ").replace("<", " ").replace(">", " ").split()}


# --------------------------------------------------------------------------- the rename
def test_hermes_status_is_gone_and_ledger_takes_its_slot():
    reg = load_all()
    assert "hermes_status" not in reg.tools
    t = reg.tools[DIGEST]
    assert t.toolset == "status" and t.core is True and t.access == "read"


def test_hermes_status_is_not_callable_and_not_advertised(home):
    reg = load_all()
    sc = _scopes(["*"], ("*",), approvals=True, access="admin")
    assert {t.name for t in reg.advertised(sc)} & {"hermes_status"} == set()
    assert DIGEST in {t.name for t in reg.advertised(sc)}
    res = reg.invoke("hermes_status", {}, Principal("k1", "k", sc), _settings(home), None)
    assert res["ok"] is False and res["error"]["code"] == "unknown_tool", res


def test_no_hermes_status_alias_survives_in_a_description(home):
    """The rename is documented, not hidden: the digest says `hermes_status` is gone, and nothing is aliased."""
    import hermcp.tools.orch as orch_mod
    reg = load_all()
    for name, t in reg.tools.items():
        if name == orch_mod.DIGEST:
            assert "hermes_status" in t.description          # the one deliberate mention
            continue
        assert "hermes_status" not in json.dumps(t.descriptor()), name


@pytest.mark.parametrize("toolsets,profiles,approvals", [
    (["*"], ("*",), True), (["status", "inbox", "cron"], (PROFILE, OTHER), True),
])
def test_ledger_needs_the_same_scopes_hermes_status_needed(toolsets, profiles, approvals):
    reg = load_all()
    sc = _scopes(toolsets, profiles, approvals, access="admin")
    assert sc.tool_allowed(reg.tools[DIGEST])[0] is True
    sc = _scopes(["inbox"], profiles, approvals)                 # no status toolset: not visible
    assert sc.tool_allowed(reg.tools[DIGEST])[0] is False


# --------------------------------------------------------------------------- compact shape
def test_default_answer_is_compact_counts_and_ids_only(home):
    _seed(home)
    _cron_jobs(home, PROFILE, failed=1)
    out = _call(home, ["status", "inbox", "cron"], approvals=True)(DIGEST)
    assert out["ok"], out
    got = out["result"]
    assert set(got) - {"agents_note"} == KEYS, got          # no gateway socket here: the count is unknown, not absent
    assert got["verdict"] in ("ok", "degraded", "down")
    assert isinstance(got["running"], int)
    assert isinstance(got["attention"], list) and isinstance(got["next"], list)
    for row in got["attention"]:
        assert set(row) <= {"kind", "count", "profile", "id"}, row
        assert row["kind"] in ATTENTION_KINDS, row
        if "count" in row:
            assert isinstance(row["count"], int) and row["count"] > 0
        for v in row.values():
            assert not (isinstance(v, str) and len(v) > 80), row     # an id, never a text
    # counts and ids only: no event text, no approval text, no cron error text
    text = json.dumps(got)
    for secret in ("P1-own-text", "P1-approval-text", "P1-run-waits", "secret-cron-error",
                   "secret-action-p1", "secret-rationale-p1", "req-secret-p1"):
        assert secret not in text, secret


def test_running_counts_the_keys_own_runs_only(home):
    _seed(home)
    out = _call(home, ["status", "inbox"])("ledger")["result"]
    assert out["running"] == 0                   # nothing runs in this fixture
    assert all(r.get("kind") != "waiting_for_approval" for r in out["attention"])


def test_default_answer_stays_small(home):
    _seed(home)
    _cron_jobs(home, PROFILE, failed=2)
    out = _call(home, ["*"], ("*",), approvals=True)("ledger")["result"]
    assert len(json.dumps(out)) < 1200, json.dumps(out)


# --------------------------------------------------------------------------- toolset gates
def test_without_the_inbox_toolset_no_run_count_and_no_run_rows(home):
    _seed(home)
    out = _call(home, ["status"])("ledger")["result"]
    assert "running" not in out                   # the inbox toolset owns the runs
    assert not [r for r in out["attention"] if r["kind"] in ("failed_runs_24h", "waiting_for_approval")]
    assert not any("run" in n or "inbox" in n for n in _hinted_tools(" ".join(map(str, out["next"]))))


def test_without_the_cron_toolset_no_failed_cron_count(home):
    _cron_jobs(home, PROFILE, failed=2)
    out = _call(home, ["status", "inbox"])("ledger")["result"]
    assert not [r for r in out["attention"] if r["kind"] == "failed_cron"]
    assert "cron_list" not in _hinted_tools(" ".join(map(str, out["next"])))


def test_with_the_cron_toolset_a_failed_job_is_one_attention_count(home):
    _cron_jobs(home, PROFILE, failed=2)
    out = _call(home, ["status", "inbox", "cron"])("ledger")["result"]
    rows = [r for r in out["attention"] if r["kind"] == "failed_cron"]
    assert len(rows) == 1 and rows[0]["count"] == 2, rows


def test_cron_count_is_reduced_to_the_keys_profiles(home):
    _cron_jobs(home, PROFILE, failed=1)
    _cron_jobs(home, OTHER, failed=1)
    out = _call(home, ["status", "inbox", "cron"], (PROFILE,))("ledger")["result"]
    rows = [r for r in out["attention"] if r["kind"] == "failed_cron"]
    assert rows and rows[0]["count"] == 1, rows           # OTHER's failing job is not counted


# --------------------------------------------------------------------------- approvals gate
def test_without_the_approvals_scope_no_approval_row_count_or_hint(home):
    _seed(home)
    out = _call(home, ["status", "inbox", "cron"])("ledger")["result"]
    assert not [r for r in out["attention"] if r["kind"] == "approvals"]
    assert not any("approval" in n for n in _hinted_tools(" ".join(map(str, out["next"]))))
    assert "appr-p1" not in json.dumps(out)


def test_with_the_approvals_scope_a_waiting_approval_is_one_count(home):
    """The store's approval row, counted once, under the key's profiles — never as text."""
    _seed(home)
    scopes = ["status", "inbox", "approvals"]
    out = _call(home, scopes, approvals=True)("ledger")["result"]
    rows = [r for r in out["attention"] if r["kind"] == "approvals"]
    assert rows and rows[0]["count"] == 1, out["attention"]
    assert "approvals_pending" in out["next"]
    assert set(rows[0]) == {"kind", "count"}
    # a key that carries the scope but not the approvals toolset still gets the count; the hint is
    # then omitted, because `approvals_pending` is not callable for it (measured, not assumed)
    only_scope = _call(home, ["status", "inbox"], approvals=True)("ledger")["result"]
    assert [r for r in only_scope["attention"] if r["kind"] == "approvals"]
    assert "approvals_pending" not in only_scope["next"]


# --------------------------------------------------------------------------- profile gate
def test_a_bound_key_never_sees_another_profiles_attention(home):
    _seed(home)
    _cron_jobs(home, OTHER, failed=1)
    out = _call(home, ["*"], (PROFILE,), approvals=True)("ledger")["result"]
    text = json.dumps(out)
    assert "OTHER-secret-text" not in text and "appr-p2" not in text
    assert not [r for r in out["attention"] if r.get("profile") == OTHER]
    # the failed-cron count of a profile the key does not read never moves the number
    assert [r for r in out["attention"] if r["kind"] == "failed_cron"] == []


def test_an_unrestricted_key_counts_every_profile(home):
    _seed(home)
    out = _call(home, ["status", "inbox"], ("*",), approvals=True)("ledger")["result"]
    kinds = {r["kind"] for r in out["attention"]}
    assert "failed_runs_24h" in kinds
    rows = [r for r in out["attention"] if r["kind"] == "failed_runs_24h"]
    assert rows[0]["count"] == 2, rows


# --------------------------------------------------------------------------- next hints
_OLD = {
    "status_gateway": None, "inbox_poll": "inbox", "approval_detail": "approvals",
    "inbox_ack": "inbox", "inbox_list": "inbox", "approvals_pending": "approvals",
    "agents_live": "status", "runs_active": "inbox", "cron_list": "cron", "chat_run_status": "chat",
}


def _assert_hints_are_permitted(home, toolsets, profiles=(PROFILE,), approvals=False):
    reg = load_all()
    sc = _scopes(toolsets, profiles, approvals)
    out = reg.invoke(DIGEST, {}, Principal("k1", "k", sc), _settings(home), None)
    assert out["ok"], out
    allowed = _tools_of(reg, sc)
    hinted = _hinted_tools(" ".join(map(str, out["result"]["next"])))
    assert hinted <= allowed, (hinted - allowed, out["result"]["next"])
    # and a toolset the key does not hold is not named at all (no aggregate, no envelope)
    for tool, toolset in _OLD.items():
        if toolset is not None and toolset not in toolsets and "*" not in toolsets:
            assert tool not in hinted, (tool, out["result"]["next"])


@pytest.mark.parametrize("toolsets,approvals", [
    (["status", "inbox"], False), (["status", "inbox", "cron"], False), (["status", "inbox"], True),
    (["status"], False), (["*"], True),
])
def test_next_names_only_tools_the_key_may_call(home, toolsets, approvals):
    _seed(home)
    _cron_jobs(home, PROFILE, failed=1)
    _assert_hints_are_permitted(home, toolsets, approvals=approvals)


def test_a_clean_state_says_nothing_to_do_without_inventing_tools(home):
    out = _call(home, ["status"])("ledger")["result"]
    assert out["attention"] == []
    reg = load_all()
    allowed = _tools_of(reg, _scopes(["status"]))
    for hint in out["next"]:
        assert _hinted_tools(str(hint)) <= allowed, hint


# --------------------------------------------------------------------------- _meta
def test_meta_is_opt_in_on_this_tool(home):
    plain = _call(home, ["status"])("ledger")
    assert "_meta" not in plain["result"] and "meta" not in plain
    asked = _call(home, ["status"])("ledger", _meta=True)["result"]
    assert isinstance(asked["_meta"], dict) and asked["_meta"].get("generated_at")
    # the block rides an extra field only: the compact shape is untouched
    assert set(asked) == set(plain["result"]) | {"_meta"}
    assert {"verdict", "profiles", "attention", "next"} <= set(asked)   # the compact shape, plus the block
    assert "running" not in asked                                   # no inbox toolset: no run count


def test_meta_stays_the_registry_block_on_every_other_tool(home):
    """The opt-in is this tool's, not a global wrapper change (the card's boundary)."""
    out = _call(home, ["status"])("hermes_health")["result"]
    assert isinstance(out.get("_meta"), dict)


# --------------------------------------------------------------------------- description
def test_description_documents_the_rename_and_the_gates(home):
    t = load_all().tools[DIGEST]
    d = t.description.lower()
    for needle in ("hermes_status", "verdict", "attention", "next", "count"):
        assert needle in d, needle
    assert "hermes_status" in d and "no alias" in d      # says it is gone, not that it is an alias
    props = t.input_schema()["properties"]
    assert "_meta" in props and "consumer" not in props   # no read state: a digest writes nothing
    assert t.descriptor()["annotations"]["readOnlyHint"] is True


def test_server_instructions_point_at_ledger(home):
    from hermcp.server import INSTRUCTIONS
    assert "ledger" in INSTRUCTIONS and "hermes_status" not in INSTRUCTIONS
