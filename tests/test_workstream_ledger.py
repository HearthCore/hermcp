"""Workstream ledger foundation (hermcp #169, S3): explicit roots, exact admitted members, one owner.

Synthetic data only. The gateway (chat_send) and the Hermes CLI (kanban_create) are replaced at their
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

ME = 4242


def _app(home, monkeypatch):
    (home / "gateway_state.json").write_text(json.dumps({
        "pid": ME, "start_time": 1, "gateway_state": "running", "platforms": {},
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


@pytest.fixture()
def chat_rig(home, monkeypatch):
    """Unrestricted-but-chat-scoped key; the gateway start is a fake that dedupes by Idempotency key."""
    app, client = _app(home, monkeypatch)
    cid, tok = app.keystore.create("alpha", Scopes(access="write", toolsets=["chat", "inbox"]))
    cid = cid.id
    _, tok2 = app.keystore.create("beta", Scopes(access="write", toolsets=["chat", "inbox"]))
    started, idem = [], {}

    def fake_start(ctx, body, key):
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
                           started=started)


def _inbox(app):
    return chat.get_inbox(app.settings)


def _rows(app, sql, args=()):
    box = _inbox(app)
    con = sqlite3.connect(box.path)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    finally:
        con.close()


# ---- ledger rules (Inbox level) ----------------------------------------------------------------------------------
def test_open_is_idempotent_and_refuses_a_foreign_key(tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    first = box.ws_open("ws-alpha-1", "key_a", "alpha")
    again = box.ws_open("ws-alpha-1", "key_a", "alpha")
    assert first["created"] is True and again["created"] is False
    with pytest.raises(ToolError) as exc:
        box.ws_open("ws-alpha-1", "key_b", "beta")
    assert exc.value.code == "forbidden"
    with pytest.raises(ToolError) as exc:
        box.ws_bind("ws-alpha-1", "key_b", "run", "run_x")
    assert exc.value.code == "forbidden"
    assert box.ws_probe("ws-alpha-1", "key_a") == {"id": "ws-alpha-1", "exists": True}
    assert box.ws_probe("ws-none-1", "key_a") == {"id": "ws-none-1", "exists": False}


def test_bind_is_idempotent_and_a_member_belongs_to_one_workstream(tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    box.ws_open("ws-alpha-1", "key_a", "alpha")
    box.ws_open("ws-beta-1", "key_a", "alpha")
    assert box.ws_bind("ws-alpha-1", "key_a", "run", "run_1", profile="default")["new"] is True
    assert box.ws_bind("ws-alpha-1", "key_a", "run", "run_1", profile="default")["new"] is False   # retry
    with pytest.raises(ToolError) as exc:
        box.ws_bind("ws-beta-1", "key_a", "run", "run_1")
    assert exc.value.code == "conflict"
    con = sqlite3.connect(tmp_path / "inbox.db")
    assert con.execute("SELECT workstream_id FROM ws_nodes WHERE kind='run' AND ref='run_1'").fetchall() == \
        [("ws-alpha-1",)]
    assert con.execute("SELECT COUNT(*) FROM ws_nodes").fetchone()[0] == 1
    con.close()


def test_expired_workstream_is_refused_and_unchanged(tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    box.ws_open("ws-old-1", "key_a", "alpha")
    con = sqlite3.connect(tmp_path / "inbox.db")
    con.execute("UPDATE workstreams SET expires_at=? WHERE id='ws-old-1'", (time.time() - 5,))
    con.commit()
    con.close()
    with pytest.raises(ToolError) as exc:
        box.ws_bind("ws-old-1", "key_a", "run", "run_2")
    assert exc.value.code == "workstream_expired"
    with pytest.raises(ToolError) as exc:
        box.ws_probe("ws-old-1", "key_a")
    assert exc.value.code == "workstream_expired"
    con = sqlite3.connect(tmp_path / "inbox.db")
    assert con.execute("SELECT COUNT(*) FROM ws_nodes").fetchone()[0] == 0    # nothing was bound
    con.close()


def test_migration_adds_tables_to_an_existing_ledger_without_touching_events(tmp_path):
    path = tmp_path / "inbox.db"
    Inbox(path)
    con = sqlite3.connect(path)
    con.execute("INSERT INTO events(ts, source, kind, summary) VALUES ('2026-12-01T00:00:00Z','t','k','old row')")
    con.execute("DROP TABLE ws_nodes")          # simulate a ledger written before this slice
    con.execute("DROP TABLE workstreams")
    con.commit()
    before = con.execute("SELECT id, kind, summary FROM events").fetchall()
    con.close()
    Inbox(path)                                   # reopen: additive, idempotent
    Inbox(path)
    con = sqlite3.connect(path)
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"workstreams", "ws_nodes"} <= names
    assert con.execute("SELECT id, kind, summary FROM events").fetchall() == before
    con.close()


# ---- chat_send through the MCP path ----------------------------------------------------------------------------
def test_chat_send_binds_the_admitted_run_to_a_new_workstream(chat_rig):
    ok, r = chat_rig.call("chat_send", message="hi", workstream="ws-alpha-1")
    assert ok, r
    assert r["run_id"] == "run_ws_1"
    assert r["workstream"] == {"id": "ws-alpha-1", "session_scope": "new", "run_id": "run_ws_1", "bound": True,
                               "new": True}
    owner = _rows(chat_rig.app, "SELECT owner_key_id FROM workstreams WHERE id='ws-alpha-1'")
    assert owner == [{"owner_key_id": chat_rig.key_id}]
    node = _rows(chat_rig.app, "SELECT kind, ref, workstream_id, owner_key_id, profile, session_scope FROM ws_nodes")
    assert node == [{"kind": "run", "ref": "run_ws_1", "workstream_id": "ws-alpha-1",
                     "owner_key_id": chat_rig.key_id, "profile": "default", "session_scope": "new"}]


def test_continued_session_joins_the_workstream_non_exclusively(chat_rig):
    chat_rig.call("chat_send", message="one", workstream="ws-alpha-1")
    ok, r = chat_rig.call("chat_send", message="two", session_id="s_shared_1", workstream="ws-alpha-1")
    assert ok and r["workstream"]["bound"] is True and r["workstream"]["session_scope"] == "continued"
    rows = _rows(chat_rig.app, "SELECT ref, session_id, session_scope FROM ws_nodes ORDER BY bound_at")
    assert [x["ref"] for x in rows] == ["run_ws_1", "run_ws_2"]
    assert rows[1]["session_id"] == "s_shared_1" and rows[1]["session_scope"] == "continued"
    # the session itself is not a member: no ws_nodes row carries the session as its ref
    assert all(x["ref"] != "s_shared_1" for x in rows)


def test_replayed_request_key_creates_one_member(chat_rig):
    ok, a = chat_rig.call("chat_send", message="same", request_key="req-ws-0001", workstream="ws-alpha-1")
    ok2, b = chat_rig.call("chat_send", message="same", request_key="req-ws-0001", workstream="ws-alpha-1")
    assert ok and ok2 and a["run_id"] == b["run_id"] == "run_ws_1"
    assert b["workstream"]["bound"] is True and b["workstream"]["new"] is False
    assert len(_rows(chat_rig.app, "SELECT ref FROM ws_nodes")) == 1


def test_foreign_key_is_refused_before_any_run_starts(chat_rig):
    chat_rig.call("chat_send", message="owner", workstream="ws-alpha-1")
    ok, r = chat_rig.other("chat_send", message="intruder", workstream="ws-alpha-1")
    assert ok is False and r["code"] == "forbidden"
    assert chat_rig.started == ["run_ws_1"]            # the intruder's run never started
    assert len(_rows(chat_rig.app, "SELECT ref FROM ws_nodes")) == 1


def test_dry_run_writes_nothing(chat_rig):
    ok, r = chat_rig.call("chat_send", message="plan", workstream="ws-dry-1", dry_run=True)
    assert ok, r
    assert r["workstream"] == {"id": "ws-dry-1", "exists": False, "session_scope": "new",
                               "would_bind": "run after admission"}
    assert _rows(chat_rig.app, "SELECT id FROM workstreams") == [] and chat_rig.started == []


def test_steer_with_workstream_is_refused_and_sends_nothing(chat_rig):
    ok, r = chat_rig.call("chat_send", message="x", session_id="s_1", mode="steer", workstream="ws-alpha-1")
    assert ok is False and r["code"] == "invalid_arguments"
    assert _rows(chat_rig.app, "SELECT id FROM workstreams") == []


def test_workstream_is_optional_and_absent_by_default(chat_rig):
    ok, r = chat_rig.call("chat_send", message="plain")
    assert ok and "workstream" not in r
    assert _rows(chat_rig.app, "SELECT id FROM workstreams") == []


# ---- kanban_create through the MCP path -------------------------------------------------------------------------
@pytest.fixture()
def kanban_rig(home, monkeypatch):
    app, client = _app(home, monkeypatch)
    cid, tok = app.keystore.create("kb", Scopes(access="write", toolsets=["kanban"]))
    cid = cid.id
    state = {"created_at": None, "next_id": "t_new1", "argv": []}

    def fake_run(argv, cwd, timeout, stdin=None):
        state["argv"].append(argv)
        return SimpleNamespace(returncode=0, stdout=json.dumps({"id": state["next_id"]}), stderr="")

    def fake_cli_json(argv, *a, **k):
        assert "show" in argv and state["next_id"] in argv
        return {"task": {"id": state["next_id"], "created_at": state["created_at"]}}

    monkeypatch.setattr(kanban, "run_hermes", fake_run)
    monkeypatch.setattr(kanban, "cli_json", fake_cli_json)
    return SimpleNamespace(app=app, key_id=cid, call=_caller(client, tok), state=state)


def test_kanban_create_links_a_new_card(kanban_rig):
    ok, r = kanban_rig.call("kanban_create", title="t", workstream="ws-kb-1")
    assert ok, r
    assert r["workstream"] == {"id": "ws-kb-1", "bound": True, "card_id": "t_new1"}
    rows = _rows(kanban_rig.app, "SELECT kind, ref, workstream_id, owner_key_id FROM ws_nodes")
    assert rows == [{"kind": "card", "ref": "t_new1", "workstream_id": "ws-kb-1", "owner_key_id": kanban_rig.key_id}]


def test_kanban_idempotency_hit_on_an_existing_card_is_not_linked(kanban_rig):
    kanban_rig.state["created_at"] = 1            # created long before this call
    ok, r = kanban_rig.call("kanban_create", title="t", idempotency_key="idem-1", workstream="ws-kb-1")
    assert ok, r
    assert r["workstream"]["bound"] is False and r["workstream"]["reason"] == "idempotency_hit_existing_card"
    assert "not linked" in r["workstream"]["note"]
    assert _rows(kanban_rig.app, "SELECT ref FROM ws_nodes") == []


def test_kanban_new_card_with_idempotency_key_is_linked(kanban_rig):
    kanban_rig.state["created_at"] = int(time.time()) + 5     # created by this call
    ok, r = kanban_rig.call("kanban_create", title="t", idempotency_key="idem-2", workstream="ws-kb-1")
    assert ok and r["workstream"]["bound"] is True
    assert len(_rows(kanban_rig.app, "SELECT ref FROM ws_nodes")) == 1


def test_kanban_dry_run_writes_no_workstream_and_no_card(kanban_rig):
    ok, r = kanban_rig.call("kanban_create", title="t", workstream="ws-kb-dry", dry_run=True)
    assert ok, r
    assert r["workstream"]["exists"] is False and r["workstream"]["would_bind"] == "card after creation"
    assert _rows(kanban_rig.app, "SELECT id FROM workstreams") == []
    assert kanban_rig.state["argv"] == []                     # the CLI was not called at all
