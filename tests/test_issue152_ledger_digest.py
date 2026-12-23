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
KEYS = {"verdict", "profiles", "running", "attention", "next"}
ATTENTION_KINDS = {"approvals", "failed_runs_24h", "failed_cron", "waiting_for_approval"}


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
    assert set(got) == KEYS, got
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
