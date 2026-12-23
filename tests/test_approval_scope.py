"""Approval content only for keys with the `approvals` scope (issue #159).

One test per read path, each with and without the scope. Without the scope no approval reaches a
payload: no row, no approval key, no request id, no command text, and no count derived from
approvals. The filter sits in the store's query (`Inbox._scope_sql`), so the rows and the numbers
cannot disagree; the tool layer passes the scope down and never redacts a finished answer.

A run that waits for an approval stays visible either way: `waiting_for_approval` is the state of
the run, not approval content.
"""
import json

import pytest

from hermcp.adapters import approval_events
from hermcp.adapters.inbox_store import get_inbox
from hermcp.keys import Scopes
from hermcp.ledger_detail import build_peek, list_approvals, list_runs
from hermcp.ledger_page import _attention, read_only_principal
from hermcp.adapters.mcp_events_service import EventsService
from hermcp.registry import Principal
from hermcp.settings import load_settings
from hermcp.tools import load_all, approvals as appr
from hermcp.tools import chat as chat_tools

import test_approvals_multiplex

mhome = test_approvals_multiplex.mhome

PROFILE = "p1"
RUN = "run_t1"
SESSION = "sess_a"
SECRET_COMMAND = "synthetic-approval-command"
SECRET_RATIONALE = "synthetic-approval-rationale"
RUN_SUMMARY = "plain run event, not approval content"


# --------------------------------------------------------------------------- fixtures
def _settings(home):
    return load_settings({"HERMES_HOME": str(home), "HERMCP_ALLOWED_HOSTS": "testserver"})


def _seed(home):
    """One waiting approval, one decided approval, one plain run event — all in PROFILE."""
    box = get_inbox(_settings(home))
    box.open_approval(approval_key="appr-wait", summary="waiting approval", profile=PROFILE, origin="hook",
                      session_id=SESSION, approval_id="req-wait", action=SECRET_COMMAND,
                      rationale=SECRET_RATIONALE)
    box.open_approval(approval_key="appr-done", summary="decided approval", profile=PROFILE, origin="hook",
                      session_id=SESSION, approval_id="req-done", action=SECRET_COMMAND,
                      rationale=SECRET_RATIONALE)
    box.settle_approval(approval_key="appr-done", decision="approve", surface="telegram")
    box.push_system(kind="run_finished", summary=RUN_SUMMARY, run_id="run_ok", profile=PROFILE,
                    requester="p1-key", dedupe_key="run_ok:finished")
    return box


def _principal(scope: bool, name: str = "filter-key"):
    return Principal("k1", name, Scopes(access="write", profiles=[PROFILE], approvals=scope))


def _call(home, scope: bool):
    reg, st = load_all(), _settings(home)
    principal = _principal(scope)
    return lambda tool, /, **args: reg.invoke(tool, args, principal, st, None)


def _leaked(payload) -> list[str]:
    """Every identifier of the seeded approvals that must not appear in a payload."""
    text = json.dumps(payload, default=str)
    return [needle for needle in ("appr-wait", "appr-done", "req-wait", "req-done",
                                  SECRET_COMMAND, SECRET_RATIONALE) if needle in text]


@pytest.fixture()
def seeded(mhome):
    return _seed(mhome)


def _box_path_settings(box):
    """Settings whose data dir is the seeded store's own directory."""
    return load_settings({"HERMES_HOME": str(box.path.parent.parent), "HERMCP_ALLOWED_HOSTS": "testserver"})


# store: the query itself ----------------------------------------------------
def test_scope_sql_filters_in_the_query(seeded):
    """Rows, ids and counts of one query must all agree — the filter is a WHERE clause, not redaction."""
    box = seeded
    off = box.list(profiles=[PROFILE], approvals=False)
    on = box.list(profiles=[PROFILE])
    assert not _leaked(off["events"])
    assert off["stored_total"] == 1                      # the plain run event alone
    assert on["stored_total"] > off["stored_total"]       # approvals exist, they are just not this key's


# --------------------------------------------------------------------------- inbox_poll
def test_inbox_poll_hides_approvals_without_the_scope(mhome, seeded):
    call = _call(mhome, False)
    out = call("inbox_poll", detail=True)["result"]
    assert not _leaked(out)
    assert [e["kind"] for e in out["events"]] == ["run_finished"]
    assert out["unread_total"] == 1


def test_inbox_poll_shows_approvals_with_the_scope(mhome, seeded):
    out = _call(mhome, True)("inbox_poll", detail=True)["result"]
    kinds = {e["kind"] for e in out["events"]}
    assert "approval" in kinds and out["unread_total"] >= 2
    waiting = [e for e in out["events"] if e.get("approval_key") == "appr-wait"]
    assert waiting and waiting[0]["action"] == SECRET_COMMAND


# --------------------------------------------------------------------------- inbox_list
def test_inbox_list_hides_approvals_without_the_scope(mhome, seeded):
    out = _call(mhome, False)("inbox_list")["result"]
    assert not _leaked(out)
    assert out["stored_total"] == 1 and [e["kind"] for e in out["events"]] == ["run_finished"]


def test_inbox_list_shows_approvals_with_the_scope(mhome, seeded):
    out = _call(mhome, True)("inbox_list")["result"]
    assert {e.get("approval_key") for e in out["events"]} >= {"appr-wait", "appr-done"}


# --------------------------------------------------------------------------- inbox_attention
def test_inbox_attention_reports_no_approvals_without_the_scope(mhome, seeded):
    out = _call(mhome, False)("inbox_attention")["result"]
    assert not _leaked({k: v for k, v in out.items() if k != "notice"})
    assert out["waiting"] == [] and out["counts"]["approvals_waiting"] == 0
    assert out["counts"]["attention_total"] == 0


def test_inbox_attention_reports_approvals_with_the_scope(mhome, seeded):
    out = _call(mhome, True)("inbox_attention")["result"]
    assert [r["approval_key"] for r in out["waiting"]] == ["appr-wait"]
    assert out["counts"]["approvals_waiting"] == 1


# --------------------------------------------------------------------------- inbox_ack
def test_inbox_ack_cannot_see_approval_ids_without_the_scope(mhome, seeded):
    """An approval row id is approval data too: ack reports it as not found and never writes it."""
    box = get_inbox(_settings(mhome))
    rows = box.list(profiles=[PROFILE])["events"]
    ids = {e["id"]: e for e in rows
           if e["kind"] in ("approval", "approval_pending", "approval_resolved")}
    approval_ids = [i for i, e in ids.items() if e.get("approval_key")]
    assert approval_ids, "seed must contain approval rows"
    out = _call(mhome, False)("inbox_ack", ids=approval_ids)["result"]
    assert out["acked"] == [] and sorted(out["not_found"]) == sorted(approval_ids)


def test_inbox_ack_accepts_approval_ids_with_the_scope(mhome, seeded):
    box = get_inbox(_settings(mhome))
    approval_ids = [e["id"] for e in box.list(profiles=[PROFILE])["events"]
                    if e["kind"] in ("approval", "approval_pending", "approval_resolved")]
    out = _call(mhome, True)("inbox_ack", ids=approval_ids)["result"]
    assert sorted(out["acked"]) == sorted(approval_ids) and out["not_found"] == []


# --------------------------------------------------------------------------- open_approvals (store)
def test_open_approvals_respects_the_flag(seeded):
    box = seeded
    assert [r["approval_key"] for r in box.open_approvals([PROFILE])] == ["appr-wait"]
    assert box.open_approvals([PROFILE], approvals=False) == []


# --------------------------------------------------------------------------- approval_detail
def test_approval_detail_is_refused_without_the_scope(mhome, seeded):
    r = _call(mhome, False)("approval_detail", approval_key="appr-wait")
    assert r["ok"] is False and r["error"]["code"] == "forbidden"
    assert not _leaked(r)


def test_approval_detail_answers_with_the_scope(mhome, seeded):
    out = _call(mhome, True)("approval_detail", approval_key="appr-wait")["result"]
    assert out["approval"]["approval_key"] == "appr-wait" and out["approval"]["action"] == SECRET_COMMAND


def test_approval_detail_requires_the_approvals_flag():
    """`requires_approvals` is what keeps the tool itself out of a non-approvals key's reach."""
    reg, _ = load_all(), None
    assert reg.tools["approval_detail"].requires_approvals is True


# --------------------------------------------------------------------------- ledger (#152 digest)
def test_ledger_hides_approvals_without_the_scope(mhome, seeded, monkeypatch):
    monkeypatch.setattr(appr.hapi, "request_status", lambda *a, **k: (404, {}))
    out = _call(mhome, False)("ledger")["result"]
    assert not [r for r in out["attention"] if r["kind"] == "approvals"]
    assert "appr-wait" not in json.dumps(out)
    assert not _leaked(out)


def test_ledger_counts_approvals_with_the_scope(mhome, seeded, monkeypatch):
    monkeypatch.setattr(appr.hapi, "request_status", lambda *a, **k: (404, {}))
    out = _call(mhome, True)("ledger")["result"]
    rows = [r for r in out["attention"] if r["kind"] == "approvals"]
    assert rows and rows[0]["count"] == 1, out["attention"]
    assert "appr-wait" not in json.dumps(out)        # a count, never the key: detail is approval_detail
    assert not _leaked(out)


# --------------------------------------------------------------------------- chat_run_status
def _waiting(rid="req-live"):
    return {"status": "waiting_for_approval", "execution_generation": 3,
            "pending_controls": [{"kind": "approval", "prompt_id": rid, "choices": ["once", "deny"],
                                  "command": SECRET_COMMAND, "description": SECRET_RATIONALE}]}


def test_chat_run_status_keeps_the_run_state_but_no_prompt(mhome, monkeypatch):
    monkeypatch.setattr(chat_tools, "require_served", lambda profile: None)
    monkeypatch.setattr(chat_tools.hapi, "request", lambda *a, **k: _waiting())
    box = get_inbox(_settings(mhome))
    box.add_watch(run_id=RUN, profile=PROFILE, session_id=None, key_id="k1", key_name="p1-key")
    out = _call(mhome, False)("chat_run_status", run_id=RUN)
    assert out["ok"], out
    out = out["result"]
    assert out["status"] == "waiting_for_approval"            # state of the run: stays visible
    assert "approval" not in out and "pending_controls" not in out
    assert out["approval_visible"] is False
    assert not _leaked(out)


def test_chat_run_status_shows_the_prompt_with_the_scope(mhome, monkeypatch):
    monkeypatch.setattr(chat_tools, "require_served", lambda profile: None)
    monkeypatch.setattr(chat_tools.hapi, "request", lambda *a, **k: _waiting())
    box = get_inbox(_settings(mhome))
    box.add_watch(run_id=RUN, profile=PROFILE, session_id=None, key_id="k1", key_name="p1-key")
    out = _call(mhome, True)("chat_run_status", run_id=RUN)
    assert out["ok"], out
    out = out["result"]
    assert out["approval"]["request_id"] == "req-live" and out["approval"]["choices"] == ["once", "deny"]


def _legacy_waiting(rid="req-legacy"):
    """The legacy run store's shape: an `approval` dict next to the status, and no `pending_controls`."""
    return {"status": "waiting_for_approval",
            "approval": {"request_id": rid, "choices": ["once", "deny"],
                         "command": SECRET_COMMAND, "command_text": SECRET_COMMAND,
                         "description": SECRET_RATIONALE}}


def test_chat_run_status_strips_the_legacy_shape_without_the_scope(mhome, monkeypatch):
    """The gateway's own `approval` dict is approval content too — it must not pass through untouched."""
    monkeypatch.setattr(chat_tools, "require_served", lambda profile: None)
    monkeypatch.setattr(chat_tools.hapi, "request", lambda *a, **k: _legacy_waiting())
    box = get_inbox(_settings(mhome))
    box.add_watch(run_id=RUN, profile=PROFILE, session_id=None, key_id="k1", key_name="p1-key")
    out = _call(mhome, False)("chat_run_status", run_id=RUN)
    assert out["ok"], out
    out = out["result"]
    assert out["status"] == "waiting_for_approval"            # the run's state stays
    assert "approval" not in out and out["approval_visible"] is False
    assert SECRET_COMMAND not in json.dumps(out) and SECRET_RATIONALE not in json.dumps(out)
    assert "req-legacy" not in json.dumps(out)


def test_chat_run_status_normalises_the_legacy_shape_with_the_scope(mhome, monkeypatch):
    monkeypatch.setattr(chat_tools, "require_served", lambda profile: None)
    monkeypatch.setattr(chat_tools.hapi, "request", lambda *a, **k: _legacy_waiting())
    box = get_inbox(_settings(mhome))
    box.add_watch(run_id=RUN, profile=PROFILE, session_id=None, key_id="k1", key_name="p1-key")
    out = _call(mhome, True)("chat_run_status", run_id=RUN)
    assert out["ok"], out
    out = out["result"]
    assert out["approval"] == {"request_id": "req-legacy", "choices": ["once", "deny"]}


def test_chat_run_status_strips_approval_fields_whatever_the_status(mhome, monkeypatch):
    """A finished run that still carries the fields loses them too: the strip does not depend on the status."""
    monkeypatch.setattr(chat_tools, "require_served", lambda profile: None)
    monkeypatch.setattr(chat_tools.hapi, "request", lambda *a, **k: {
        "status": "completed", "output": "done",
        "approval": {"request_id": "req-old", "command": SECRET_COMMAND}})
    box = get_inbox(_settings(mhome))
    box.add_watch(run_id=RUN, profile=PROFILE, session_id=None, key_id="k1", key_name="p1-key")
    out = _call(mhome, False)("chat_run_status", run_id=RUN)
    assert out["ok"], out
    out = out["result"]
    assert out["status"] == "completed" and out["output"] == "done"
    assert "approval" not in out and SECRET_COMMAND not in json.dumps(out)


# --------------------------------------------------------------------------- ledger page: read-only principal
def test_read_only_principal_keeps_the_scope_and_never_grants_it():
    without = read_only_principal(Principal("k1", "n", Scopes(access="admin", profiles=["*"])))
    assert without.scopes.approvals is False and without.scopes.access == "read"
    with_scope = read_only_principal(Principal("k1", "n", Scopes(access="admin", approvals=True)))
    assert with_scope.scopes.approvals is True and with_scope.scopes.access == "read"


# --------------------------------------------------------------------------- ledger page: approval section
def _page(home, scope):
    reg = load_all()
    st = _settings(home)
    principal = _principal(scope)
    errors: dict = {}
    return reg, st, principal, errors


def test_ledger_page_approvals_section_is_empty_without_the_scope(mhome, seeded, monkeypatch):
    """`_attention` asks `inbox_attention` as the page's read-only principal: no approvals, no count."""
    reg, st, principal, errors = _page(mhome, False)
    out = _attention(reg, read_only_principal(principal), st, [PROFILE], None, 24, errors)
    assert out["waiting"] == [] and out["approvals_waiting"] == 0
    assert not _leaked(out)


def test_ledger_page_approvals_section_lists_waiting_with_the_scope(mhome, seeded):
    reg, st, principal, errors = _page(mhome, True)
    out = _attention(reg, read_only_principal(principal), st, [PROFILE], None, 24, errors)
    assert [r["approval_key"] for r in out["waiting"]] == ["appr-wait"]
    assert out["approvals_waiting"] == 1


# --------------------------------------------------------------------------- ledger_detail: list_approvals
def _config():
    return {"model": {"default": "m"}}


def test_ledger_detail_list_approvals_is_empty_without_the_scope(mhome, seeded):
    reg, st, principal, _ = _page(mhome, False)
    out = list_approvals(reg, read_only_principal(principal), st, _config(), {})
    assert out["items"] == [] and out["total"] == 0
    assert out["counts"] == {"waiting": 0, "history": 0}
    assert not _leaked(out)


def test_ledger_detail_list_approvals_lists_rows_with_the_scope(mhome, seeded):
    reg, st, principal, _ = _page(mhome, True)
    out = list_approvals(reg, read_only_principal(principal), st, _config(), {})
    assert {r["id"] for r in out["items"]} >= {"appr-wait", "appr-done"}
    assert out["total"] >= 2


# --------------------------------------------------------------------------- ledger_detail: list_runs
def test_ledger_detail_list_runs_carries_no_approvals_without_the_scope(mhome, seeded):
    box = get_inbox(_settings(mhome))
    box.push_system(kind="run_failed", summary="failed run", run_id="run_bad", profile=PROFILE,
                    requester="p1-key", dedupe_key="run_bad:failed")
    reg, st, principal, _ = _page(mhome, False)
    out = list_runs(reg, read_only_principal(principal), st, _config(), {})
    assert {r["id"] for r in out["items"]} == {"run_bad"}
    assert not _leaked(out)


def test_ledger_detail_list_runs_has_no_approval_rows_with_the_scope(mhome, seeded):
    reg, st, principal, _ = _page(mhome, True)
    out = list_runs(reg, read_only_principal(principal), st, _config(), {})
    assert not [r for r in out["items"] if r["kind"] == "approval"]     # runs list stays a runs list


# --------------------------------------------------------------------------- ledger_detail: peek
def test_peek_approval_is_hidden_without_the_scope(mhome, seeded):
    reg, st, principal, _ = _page(mhome, False)
    out = build_peek(reg, read_only_principal(principal), st, _config(), "approval", "appr-wait")
    assert out["ok"] is False and out["error"] == "Freigabe nicht gefunden"
    assert SECRET_COMMAND not in json.dumps(out) and SECRET_RATIONALE not in json.dumps(out)


def test_peek_approval_answers_with_the_scope(mhome, seeded):
    reg, st, principal, _ = _page(mhome, True)
    out = build_peek(reg, read_only_principal(principal), st, _config(), "approval", "appr-wait")
    assert out["ok"] is True and out["approval"]["approval_key"] == "appr-wait"


# --------------------------------------------------------------------------- MCP events
SECRET = "whsec_" + "YWFh" * 8
CALLBACK = "https://callback.invalid/hook"


def _params(kind, keys, types):
    return {"selector": {"kind": kind, "keys": keys}, "eventTypes": list(types),
            "delivery": {"mode": "webhook", "url": CALLBACK, "secret": SECRET}}


def _subscriber(tmp_path, scope: bool):
    from hermcp.keys import KeyStore
    box = get_inbox(_settings(tmp_path))
    store = KeyStore(tmp_path / "keys.json")
    key, _ = store.create("subscriber", Scopes(toolsets=["inbox"], profiles=[PROFILE], approvals=scope))
    return box, store, key, Principal(key.id, key.name, key.scopes)


def _row(box):
    return box.get_approval("appr-wait")


def test_approval_events_are_refused_at_subscribe_without_the_scope(tmp_path):
    box, store, key, principal = _subscriber(tmp_path, False)
    box.open_approval(approval_key="appr-wait", summary="s", profile=PROFILE, origin="hook",
                      session_id=SESSION, approval_id="req-wait", action=SECRET_COMMAND)
    service = EventsService(box, store, post=lambda *a, **k: (200, b""))
    for kind, keys in (("approval_session", {"profile": PROFILE, "session_id": SESSION}),
                       ("approval_id", {"approval_id": "req-wait"})):
        with pytest.raises(PermissionError):
            service.subscribe(principal, _params(kind, keys, [approval_events.REQUESTED]))


def test_approval_events_subscribe_with_the_scope(tmp_path):
    box, store, key, principal = _subscriber(tmp_path, True)
    box.open_approval(approval_key="appr-wait", summary="s", profile=PROFILE, origin="hook",
                      session_id=SESSION, approval_id="req-wait", action=SECRET_COMMAND)
    service = EventsService(box, store, post=lambda url, body, headers, **k: (200, body))
    out = service.subscribe(principal, _params("approval_session", {"profile": PROFILE, "session_id": SESSION},
                                              [approval_events.REQUESTED]))
    assert out["id"]


def test_approval_events_delivery_is_denied_without_the_scope(tmp_path):
    box, store, key, principal = _subscriber(tmp_path, False)
    box.open_approval(approval_key="appr-wait", summary="s", profile=PROFILE, origin="hook",
                      session_id=SESSION, approval_id="req-wait", action=SECRET_COMMAND)
    row = _row(box)
    payload = approval_events._event_for(row, approval_events.REQUESTED)
    import time
    assert approval_events.authorize_delivery(box, store.get(key.id),
                                              {"profile": PROFILE, "session_id": SESSION},
                                              approval_events.REQUESTED, payload, time.time()) is False
    assert approval_events.authorize_delivery(box, store.get(key.id), {"approval_id": "req-wait"},
                                              approval_events.REQUESTED, payload, time.time()) is False
    assert approval_events.authorize_subscribe(box, store.get(key.id), {"approval_id": "req-wait"},
                                               [approval_events.REQUESTED], time.time()) is False


def test_approval_events_delivery_is_allowed_with_the_scope(tmp_path):
    box, store, key, principal = _subscriber(tmp_path, True)
    box.open_approval(approval_key="appr-wait", summary="s", profile=PROFILE, origin="hook",
                      session_id=SESSION, approval_id="req-wait", action=SECRET_COMMAND)
    payload = approval_events._event_for(_row(box), approval_events.REQUESTED)
    import time
    assert approval_events.authorize_delivery(box, store.get(key.id),
                                              {"profile": PROFILE, "session_id": SESSION},
                                              approval_events.REQUESTED, payload, time.time()) is True
