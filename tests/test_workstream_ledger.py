"""Workstream ledger foundation (hermcp #169, S3): explicit roots, exact admitted members, one owner.

Synthetic data only. The gateway start (chat_send) and the Hermes CLI (kanban_create) are replaced at their
module boundary, so the tests exercise the real MCP path, ownership checks and the ledger writes.
"""
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from hermcp.adapters.inbox_store import Inbox
from hermcp.app import create_app
from hermcp.registry import ToolError
from hermcp.scopes import Scopes
from hermcp.settings import load_settings
from hermcp.tools import chat, kanban


def _app(home):
    (home / "gateway_state.json").write_text(json.dumps({
        "pid": 4242, "start_time": 1, "gateway_state": "running", "platforms": {},
        "served_profiles": ["default", "researcher"]}))
    app = create_app(load_settings({"HERMES_HOME": str(home), "HERMCP_ALLOWED_HOSTS": "testserver,127.0.0.1"}))
    return app, TestClient(app.app)


def _caller(client, token):
    def call(tool, /, **args):
        resp = client.post("/mcp", headers={"Authorization": f"Bearer {token}"},
                           json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": tool, "arguments": args}})
        res = resp.json()["result"]
        body = json.loads(res["content"][0]["text"])
        return (not res["isError"]), body.get("result", body.get("error"))
    return call


def _q(path, sql, args=()):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    finally:
        con.close()


def _ledger(app):
    return chat.get_inbox(app.settings).path


# ---- ledger rules (Inbox level) ----------------------------------------------------------------------------------
def test_open_is_idempotent_and_refuses_a_foreign_key(tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    assert box.ws_open("ws-alpha-1", "key_a", "alpha")["created"] is True
    assert box.ws_open("ws-alpha-1", "key_a", "alpha")["created"] is False
    with pytest.raises(ToolError) as exc:
        box.ws_open("ws-alpha-1", "key_b", "beta")
    assert exc.value.code == "forbidden"
    with pytest.raises(ToolError) as exc:
        box.ws_bind("ws-alpha-1", "key_b", "run", "run_x", scope="default")
    assert exc.value.code == "forbidden"
    assert box.ws_probe("ws-alpha-1", "key_a") == {"id": "ws-alpha-1", "exists": True}
    assert box.ws_probe("ws-none-1", "key_a") == {"id": "ws-none-1", "exists": False}


def test_bind_is_idempotent_and_a_member_belongs_to_one_workstream(tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    box.ws_open("ws-alpha-1", "key_a", "alpha")
    box.ws_open("ws-beta-1", "key_a", "alpha")
    assert box.ws_bind("ws-alpha-1", "key_a", "run", "run_1", scope="default")["new"] is True
    assert box.ws_bind("ws-alpha-1", "key_a", "run", "run_1", scope="default")["new"] is False
    with pytest.raises(ToolError) as exc:
        box.ws_bind("ws-beta-1", "key_a", "run", "run_1", scope="default")
    assert exc.value.code == "conflict"
    assert _q(tmp_path / "inbox.db", "SELECT workstream_id FROM ws_nodes") == [{"workstream_id": "ws-alpha-1"}]


def test_member_identity_is_kind_scope_ref_same_card_on_two_boards(tmp_path):
    """The same card id on two boards is two members; neither overwrites or blocks the other."""
    box = Inbox(tmp_path / "inbox.db")
    box.ws_open("ws-kb-1", "key_a", "alpha")
    assert box.ws_bind("ws-kb-1", "key_a", "card", "t_same", scope="board-a", board="board-a")["new"] is True
    assert box.ws_bind("ws-kb-1", "key_a", "card", "t_same", scope="board-b", board="board-b")["new"] is True
    assert _q(tmp_path / "inbox.db", "SELECT kind, scope, ref FROM ws_nodes ORDER BY scope") == [
        {"kind": "card", "scope": "board-a", "ref": "t_same"},
        {"kind": "card", "scope": "board-b", "ref": "t_same"}]


def test_same_run_id_under_two_profile_scopes_is_two_members(tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    box.ws_open("ws-run-1", "key_a", "alpha")
    assert box.ws_bind("ws-run-1", "key_a", "run", "run_same", scope="default", profile="default")["new"] is True
    assert box.ws_bind("ws-run-1", "key_a", "run", "run_same", scope="researcher",
                       profile="researcher")["new"] is True


def test_bind_refuses_a_member_without_a_resolved_scope(tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    box.ws_open("ws-alpha-1", "key_a", "alpha")
    with pytest.raises(ToolError) as exc:
        box.ws_bind("ws-alpha-1", "key_a", "card", "t_1", scope="")
    assert exc.value.code == "invalid_arguments"
    assert _q(tmp_path / "inbox.db", "SELECT COUNT(*) AS n FROM ws_nodes") == [{"n": 0}]


def test_expired_workstream_is_refused_and_unchanged(tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    box.ws_open("ws-old-1", "key_a", "alpha")
    con = sqlite3.connect(tmp_path / "inbox.db")
    con.execute("UPDATE workstreams SET expires_at=? WHERE id='ws-old-1'", (time.time() - 5,))
    con.commit()
    con.close()
    with pytest.raises(ToolError) as exc:
        box.ws_bind("ws-old-1", "key_a", "run", "run_2", scope="default")
    assert exc.value.code == "workstream_expired"
    with pytest.raises(ToolError) as exc:
        box.ws_probe("ws-old-1", "key_a")
    assert exc.value.code == "workstream_expired"
    assert _q(tmp_path / "inbox.db", "SELECT COUNT(*) AS n FROM ws_nodes") == [{"n": 0}]


def test_reservation_is_claimed_once_per_workstream_and_key(tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    box.ws_open("ws-alpha-1", "key_a", "alpha")
    box.ws_open("ws-beta-1", "key_a", "alpha")
    assert box.ws_reserve("ws-alpha-1", "key_a", "idem-1", "default") is True      # new
    assert box.ws_reserve("ws-alpha-1", "key_a", "idem-1", "default") is False     # retry, same stream
    with pytest.raises(ToolError) as exc:
        box.ws_reserve("ws-beta-1", "key_a", "idem-1", "default")
    assert exc.value.code == "conflict"
    box.ws_release("ws-alpha-1", "idem-1")
    assert box.ws_reserve("ws-beta-1", "key_a", "idem-1", "default") is True       # released, now claimable


def test_migration_adds_tables_to_an_existing_ledger_without_touching_events(tmp_path):
    path = tmp_path / "inbox.db"
    Inbox(path)
    con = sqlite3.connect(path)
    con.execute("INSERT INTO events(ts, source, kind, summary) VALUES ('2026-12-01T00:00:00Z','t','k','old row')")
    con.execute("DROP TABLE ws_admissions")
    con.execute("DROP TABLE ws_nodes")
    con.execute("DROP TABLE workstreams")
    con.commit()
    before = con.execute("SELECT id, kind, summary FROM events").fetchall()
    con.close()
    Inbox(path)
    Inbox(path)
    con = sqlite3.connect(path)
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"workstreams", "ws_nodes", "ws_admissions"} <= names
    assert con.execute("SELECT id, kind, summary FROM events").fetchall() == before
    con.close()


# ---- chat_send through the MCP path ----------------------------------------------------------------------------
@pytest.fixture()
def chat_rig(home, monkeypatch):
    app, client = _app(home)
    cid, tok = app.keystore.create("alpha", Scopes(access="write", toolsets=["chat", "inbox"]))
    cid = cid.id
    _, tok2 = app.keystore.create("beta", Scopes(access="write", toolsets=["chat", "inbox"]))
    started, idem, state = [], {}, {"unconfirmed": 0}

    def fake_start(ctx, body, key):
        if state["unconfirmed"]:
            state["unconfirmed"] -= 1
            if state.get("unknown_admitted"):           # the gateway admitted it, but the caller never learned the run
                rid = f"run_ws_{len(started) + 1}"
                started.append(rid)
                idem[key] = rid
            return None, "no answer from the gateway (timeout or connection lost)"
        if key in idem:
            return {"run_id": idem[key], "status": "queued"}, True
        rid = f"run_ws_{len(started) + 1}"
        started.append(rid)
        idem[key] = rid
        return {"run_id": rid, "status": "queued"}, False

    monkeypatch.setattr(chat, "require_served", lambda profile: None)
    monkeypatch.setattr(chat, "_start_run", fake_start)
    monkeypatch.setattr(chat, "_register_watch", lambda *a, **k: {"registered": True})
    monkeypatch.setattr(chat, "_observe", lambda *a, **k: None)
    monkeypatch.setattr(chat, "_queued_ahead", lambda *a, **k: {})
    return SimpleNamespace(app=app, key_id=cid, call=_caller(client, tok), other=_caller(client, tok2),
                           started=started, idem=idem, state=state)


def test_chat_send_binds_the_admitted_run_to_a_new_workstream(chat_rig):
    ok, r = chat_rig.call("chat_send", message="hi", workstream="ws-alpha-1")
    assert ok, r
    assert r["run_id"] == "run_ws_1"
    assert r["workstream"] == {"id": "ws-alpha-1", "session_scope": "new", "run_id": "run_ws_1", "bound": True,
                               "new": True}
    assert _q(_ledger(chat_rig.app), "SELECT kind, scope, ref, workstream_id, owner_key_id, profile, session_scope "
                                     "FROM ws_nodes") == [
        {"kind": "run", "scope": "default", "ref": "run_ws_1", "workstream_id": "ws-alpha-1",
         "owner_key_id": chat_rig.key_id, "profile": "default", "session_scope": "new"}]


def test_continued_session_joins_the_workstream_non_exclusively(chat_rig):
    chat_rig.call("chat_send", message="one", workstream="ws-alpha-1")
    ok, r = chat_rig.call("chat_send", message="two", session_id="s_shared_1", workstream="ws-alpha-1")
    assert ok and r["workstream"]["bound"] is True and r["workstream"]["session_scope"] == "continued"
    rows = _q(_ledger(chat_rig.app), "SELECT ref, session_id, session_scope FROM ws_nodes ORDER BY bound_at")
    assert [x["ref"] for x in rows] == ["run_ws_1", "run_ws_2"]
    assert all(x["ref"] != "s_shared_1" for x in rows)


def test_same_stream_retry_of_the_same_request_key_stays_idempotent(chat_rig):
    ok, a = chat_rig.call("chat_send", message="same", request_key="req-ws-0001", workstream="ws-alpha-1")
    ok2, b = chat_rig.call("chat_send", message="same", request_key="req-ws-0001", workstream="ws-alpha-1")
    assert ok and ok2 and a["run_id"] == b["run_id"] == "run_ws_1"
    assert b["workstream"]["bound"] is True and b["workstream"]["new"] is False
    assert len(_q(_ledger(chat_rig.app), "SELECT ref FROM ws_nodes")) == 1


def _key(chat_rig, request_key):
    from hermcp.tools.chat import idempotency_key
    return idempotency_key(chat_rig.key_id, "default", request_key)


def test_sequential_old_replay_is_never_claimed_and_leaves_no_bound_member(chat_rig):
    """An old run admitted without this workstream: the replay answer is not a proof, twice over."""
    chat_rig.idem[_key(chat_rig, "req-old-seq")] = "run_old_seq"
    for _ in range(2):
        ok, r = chat_rig.call("chat_send", message="m", request_key="req-old-seq", workstream="ws-alpha-1")
        assert ok and r["workstream"]["bound"] is False
        assert r["workstream"]["reason"] == "replayed_run_not_proven"
    assert _q(_ledger(chat_rig.app), "SELECT ref FROM ws_nodes") == []


def test_concurrent_old_replay_does_not_claim_while_first_caller_holds_the_reservation(chat_rig):
    """The first caller reserved the key but has not recorded its answer yet (run_id NULL). A replay of an
    old run must not claim it, and must not free the reservation that is not its own."""
    box = chat.get_inbox(chat_rig.app.settings)
    box.ws_open("ws-alpha-1", chat_rig.key_id, "alpha")
    assert box.ws_reserve("ws-alpha-1", chat_rig.key_id, _key(chat_rig, "req-old-race"), "default") is True
    chat_rig.idem[_key(chat_rig, "req-old-race")] = "run_old_race"
    ok, r = chat_rig.call("chat_send", message="m", request_key="req-old-race", workstream="ws-alpha-1")
    assert ok and r["workstream"]["bound"] is False and r["workstream"]["reason"] == "replayed_run_not_proven"
    assert _q(_ledger(chat_rig.app), "SELECT ref FROM ws_nodes") == []
    rows = _q(_ledger(chat_rig.app), "SELECT workstream_id, run_id FROM ws_admissions WHERE idem=?",
              (_key(chat_rig, "req-old-race"),))
    assert rows == [{"workstream_id": "ws-alpha-1", "run_id": None}]       # still the first caller's reservation


def test_unknown_acceptance_then_replay_with_null_record_is_unproven(chat_rig):
    """The gateway admitted the run but the caller got no answer; the record stays NULL, so a replay proves nothing."""
    chat_rig.state["unconfirmed"] = 1
    chat_rig.state["unknown_admitted"] = True
    ok, first = chat_rig.call("chat_send", message="m", request_key="req-unk-1", workstream="ws-alpha-1")
    assert ok and first["status"] == "start_unconfirmed"
    ok, retry = chat_rig.call("chat_send", message="m", request_key="req-unk-1", workstream="ws-alpha-1")
    assert ok and retry["replayed"] is True
    assert retry["workstream"]["bound"] is False and retry["workstream"]["reason"] == "replayed_run_not_proven"
    assert _q(_ledger(chat_rig.app), "SELECT ref FROM ws_nodes") == []


def test_legit_fresh_admission_then_exact_replay_binds_the_same_run(chat_rig):
    ok, fresh = chat_rig.call("chat_send", message="m", request_key="req-fresh-1", workstream="ws-alpha-1")
    assert ok and fresh["workstream"]["bound"] is True and fresh["workstream"]["new"] is True
    ok, replay = chat_rig.call("chat_send", message="m", request_key="req-fresh-1", workstream="ws-alpha-1")
    assert ok and replay["replayed"] is True and replay["run_id"] == fresh["run_id"]
    assert replay["workstream"]["bound"] is True and replay["workstream"]["new"] is False
    assert _q(_ledger(chat_rig.app), "SELECT ref FROM ws_nodes") == [{"ref": fresh["run_id"]}]


def test_key_reused_after_gateway_ttl_conflicts_and_binds_nothing_new(chat_rig):
    ok, first = chat_rig.call("chat_send", message="m", request_key="req-ttl-1", workstream="ws-alpha-1")
    assert ok and first["workstream"]["bound"] is True
    del chat_rig.idem[_key(chat_rig, "req-ttl-1")]          # gateway forgot the key: the next answer is fresh
    ok, again = chat_rig.call("chat_send", message="m", request_key="req-ttl-1", workstream="ws-alpha-1")
    assert ok and again.get("replayed") is not True
    assert again["run_id"] != first["run_id"]
    assert again["workstream"]["bound"] is False and again["workstream"]["reason"] == "request_key_reused_run_differs"
    assert _q(_ledger(chat_rig.app), "SELECT ref FROM ws_nodes") == [{"ref": first["run_id"]}]


def test_exact_match_decides_the_replay_not_the_mere_existence_of_a_reservation(tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    box.ws_open("ws-alpha-1", "key_a", "alpha")
    assert box.ws_reserve("ws-alpha-1", "key_a", "idem-x", "default") is True
    assert box.ws_admit("ws-alpha-1", "key_a", "idem-x", "default", "run_B", True) == "unproven"    # NULL record
    assert box.ws_admit("ws-alpha-1", "key_a", "idem-x", "default", "run_A", False) == "recorded"   # fresh records A
    assert box.ws_admit("ws-alpha-1", "key_a", "idem-x", "default", "run_B", True) == "unproven"    # other run
    assert box.ws_admit("ws-alpha-1", "key_a", "idem-x", "default", "run_A", True) == "proven"      # exact replay
    assert box.ws_admit("ws-alpha-1", "key_a", "idem-x", "default", "run_B", False) == "conflict"   # TTL-style fresh
    assert box.ws_admit("ws-alpha-1", "key_a", "idem-x", "researcher", "run_A", True) == "unproven" # other profile
    assert box.ws_admit("ws-beta-1", "key_a", "idem-x", "default", "run_A", True) == "unproven"     # other stream


def test_start_unconfirmed_then_same_stream_retry_binds_the_admitted_run(chat_rig):
    chat_rig.state["unconfirmed"] = 1
    ok, first = chat_rig.call("chat_send", message="m", request_key="req-ws-0002", workstream="ws-alpha-1")
    assert ok and first["status"] == "start_unconfirmed"
    ok, retry = chat_rig.call("chat_send", message="m", request_key="req-ws-0002", workstream="ws-alpha-1")
    assert ok and retry["workstream"]["bound"] is True and retry["run_id"] == "run_ws_1"


def test_replayed_key_admitted_without_workstream_is_not_claimed(chat_rig):
    """No implicit claim: a run admitted earlier without a workstream must not join one on replay."""
    from hermcp.tools.chat import idempotency_key
    key = idempotency_key(chat_rig.key_id, "default", "req-ws-old")
    chat_rig.idem[key] = "run_old_9"                       # the run was admitted before, with no workstream
    ok, r = chat_rig.call("chat_send", message="m", request_key="req-ws-old", workstream="ws-alpha-1")
    assert ok, r
    assert r["run_id"] == "run_old_9" and r["replayed"] is True
    assert r["workstream"]["bound"] is False
    assert r["workstream"]["reason"] == "replayed_run_not_proven"
    assert _q(_ledger(chat_rig.app), "SELECT ref FROM ws_nodes") == []
    # the refusal leaves no reservation: a later retry is still not an implicit claim
    ok, again = chat_rig.call("chat_send", message="m", request_key="req-ws-old", workstream="ws-alpha-1")
    assert again["workstream"]["reason"] == "replayed_run_not_proven"
    assert _q(_ledger(chat_rig.app), "SELECT ref FROM ws_nodes") == []


def test_replayed_key_reserved_by_another_workstream_is_refused(chat_rig):
    chat_rig.call("chat_send", message="one", request_key="req-ws-0003", workstream="ws-alpha-1")
    chat_rig.call("chat_send", message="one", workstream="ws-alpha-2")      # second stream, unrelated key
    ok, r = chat_rig.call("chat_send", message="one", request_key="req-ws-0003", workstream="ws-alpha-2")
    assert ok is False and r["code"] == "conflict"
    assert _q(_ledger(chat_rig.app), "SELECT ref, workstream_id FROM ws_nodes ORDER BY ref") == [
        {"ref": "run_ws_1", "workstream_id": "ws-alpha-1"}, {"ref": "run_ws_2", "workstream_id": "ws-alpha-2"}]


def test_foreign_key_is_refused_before_any_run_starts(chat_rig):
    chat_rig.call("chat_send", message="owner", workstream="ws-alpha-1")
    ok, r = chat_rig.other("chat_send", message="intruder", workstream="ws-alpha-1")
    assert ok is False and r["code"] == "forbidden"
    assert chat_rig.started == ["run_ws_1"]
    assert len(_q(_ledger(chat_rig.app), "SELECT ref FROM ws_nodes")) == 1


def test_dry_run_writes_nothing(chat_rig):
    ok, r = chat_rig.call("chat_send", message="plan", workstream="ws-dry-1", dry_run=True)
    assert ok, r
    assert r["workstream"] == {"id": "ws-dry-1", "exists": False, "session_scope": "new",
                               "would_bind": "run after admission"}
    assert _q(_ledger(chat_rig.app), "SELECT id FROM workstreams") == [] and chat_rig.started == []


def test_steer_with_workstream_is_refused_and_sends_nothing(chat_rig):
    ok, r = chat_rig.call("chat_send", message="x", session_id="s_1", mode="steer", workstream="ws-alpha-1")
    assert ok is False and r["code"] == "invalid_arguments"
    assert _q(_ledger(chat_rig.app), "SELECT id FROM workstreams") == []


def test_workstream_is_optional_and_absent_by_default(chat_rig):
    ok, r = chat_rig.call("chat_send", message="plain")
    assert ok and "workstream" not in r
    assert _q(_ledger(chat_rig.app), "SELECT id FROM workstreams") == []


# ---- kanban_create through the MCP path -------------------------------------------------------------------------
BOARDS = [{"slug": "board-a", "is_current": True}, {"slug": "board-b", "is_current": False}]


@pytest.fixture()
def kanban_rig(home, monkeypatch):
    app, client = _app(home)
    cid, tok = app.keystore.create("kb", Scopes(access="write", toolsets=["kanban"]))
    cid = cid.id
    state = {"next_ids": ["t_new1"], "creates": [], "boards": list(BOARDS), "fail_list": False}

    def fake_run(argv, cwd, timeout, stdin=None):
        state["creates"].append(argv)
        tid = state["next_ids"].pop(0) if state["next_ids"] else "t_fallback"
        return SimpleNamespace(returncode=0, stdout=json.dumps({"id": tid}), stderr="")

    def fake_cli_json(argv, *a, **k):
        if "boards" in argv:
            if state["fail_list"]:
                raise RuntimeError("list unavailable")
            return state["boards"]
        raise AssertionError("kanban_create must not read card timestamps or other reads")

    monkeypatch.setattr(kanban, "run_hermes", fake_run)
    monkeypatch.setattr(kanban, "cli_json", fake_cli_json)
    return SimpleNamespace(app=app, key_id=cid, call=_caller(client, tok), state=state)


def _board_of(argv):
    return argv[argv.index("--board") + 1] if "--board" in argv else None


def test_new_card_without_idempotency_key_is_linked_to_the_resolved_board(kanban_rig):
    ok, r = kanban_rig.call("kanban_create", title="t", workstream="ws-kb-1")
    assert ok, r
    assert r["workstream"] == {"id": "ws-kb-1", "board": "board-a", "bound": True, "card_id": "t_new1"}
    assert _board_of(kanban_rig.state["creates"][0]) == "board-a"       # explicit, never the alias
    assert _q(_ledger(kanban_rig.app), "SELECT kind, scope, ref, board, workstream_id FROM ws_nodes") == [
        {"kind": "card", "scope": "board-a", "ref": "t_new1", "board": "board-a", "workstream_id": "ws-kb-1"}]


def test_idempotency_key_with_workstream_is_refused_before_any_write(kanban_rig):
    """Same-second pre-existing card cannot be told apart from a new one natively: no link, no write, no read."""
    ok, r = kanban_rig.call("kanban_create", title="t", idempotency_key="idem-1", workstream="ws-kb-1")
    assert ok is False and r["code"] == "invalid_arguments"
    assert "cannot be proven" in r["message"]
    assert kanban_rig.state["creates"] == []
    assert _q(_ledger(kanban_rig.app), "SELECT id FROM workstreams") == []


def test_idempotency_key_without_workstream_keeps_native_idempotency(kanban_rig):
    ok, r = kanban_rig.call("kanban_create", title="t", idempotency_key="idem-2")
    assert ok, r
    assert "workstream" not in r
    assert _board_of(kanban_rig.state["creates"][0]) is None            # unchanged native default path
    assert "--idempotency-key" in kanban_rig.state["creates"][0]


def test_unknown_explicit_board_fails_closed_before_any_create(kanban_rig):
    ok, r = kanban_rig.call("kanban_create", title="t", board="not-a-board", workstream="ws-kb-1")
    assert ok is False and r["code"] == "board_unresolved"
    assert kanban_rig.state["creates"] == []


def test_board_list_unavailable_fails_closed(kanban_rig):
    kanban_rig.state["fail_list"] = True
    ok, r = kanban_rig.call("kanban_create", title="t", workstream="ws-kb-1")
    assert ok is False and r["code"] == "board_unresolved"
    assert kanban_rig.state["creates"] == []


def test_no_single_current_board_fails_closed(kanban_rig):
    kanban_rig.state["boards"] = [{"slug": "board-a", "is_current": False}, {"slug": "board-b", "is_current": False}]
    ok, r = kanban_rig.call("kanban_create", title="t", workstream="ws-kb-1")
    assert ok is False and r["code"] == "board_unresolved"
    assert kanban_rig.state["creates"] == []


def test_same_card_id_on_two_boards_is_two_members(kanban_rig):
    kanban_rig.state["next_ids"] = ["t_same", "t_same"]
    ok1, a = kanban_rig.call("kanban_create", title="t", board="board-a", workstream="ws-kb-1")
    ok2, b = kanban_rig.call("kanban_create", title="t", board="board-b", workstream="ws-kb-1")
    assert ok1 and ok2 and a["workstream"]["bound"] is True and b["workstream"]["bound"] is True
    assert _q(_ledger(kanban_rig.app), "SELECT scope, ref FROM ws_nodes ORDER BY scope") == [
        {"scope": "board-a", "ref": "t_same"}, {"scope": "board-b", "ref": "t_same"}]


def test_kanban_dry_run_writes_no_workstream_and_no_card(kanban_rig):
    ok, r = kanban_rig.call("kanban_create", title="t", workstream="ws-kb-dry", dry_run=True)
    assert ok, r
    assert r["workstream"]["exists"] is False and r["workstream"]["would_bind"] == "card after creation"
    assert r["workstream"]["board"] == "board-a"
    assert _q(_ledger(kanban_rig.app), "SELECT id FROM workstreams") == []
    assert kanban_rig.state["creates"] == []
