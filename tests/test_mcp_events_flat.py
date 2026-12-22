"""Catalog-shaped ``name`` + ``arguments`` subscriptions for typed events, through the real JSON-RPC handler.

Synthetic values only; temporary HERMES_HOME, board and ledger.
"""

import base64
import json
import sqlite3

import pytest
from starlette.testclient import TestClient

from hermcp.adapters.inbox_store import Inbox
from hermcp.adapters.mcp_events_service import EventsService
from hermcp.keys import KeyStore
from hermcp.scopes import Scopes

SECRET = "whsec_" + base64.b64encode(b"synthetic-key-for-callback-challenge").decode()
DELIVERY = {"mode": "webhook", "url": "https://callback.example/events", "secret": SECRET}
CARD = "t_abc12345"
STATUS = "hermes.kanban.task.status_changed"
COMMENT = "hermes.kanban.task.comment_added"
TURN = "hermes.session.turn.settled"
APPROVALS = tuple(f"hermes.approval.{x}" for x in ("requested", "decided", "cancelled", "expired"))

SESSION = {"profile": "default", "session_id": "run_session1"}
BY_CARD = {"board": "default", "card_id": CARD}

CASES = [
    (TURN, SESSION, "session_turn"),
    *[(name, {"profile": "default", "session_id": "sess1"}, "approval_session") for name in APPROVALS],
    *[(name, {"approval_id": "req1"}, "approval_id") for name in APPROVALS],
    (STATUS, BY_CARD, "kanban_card"),
    (STATUS, {**BY_CARD, "to_status": "done"}, "kanban_card:to_status"),
    (COMMENT, BY_CARD, "kanban_card"),
]


@pytest.fixture()
def env(happ, home, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    con = sqlite3.connect(home / "kanban.db")
    con.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT, assignee TEXT)")
    con.execute("INSERT INTO tasks VALUES (?, 'synthetic', 'todo', 'default')", (CARD,))
    con.commit()
    con.close()
    box = Inbox(tmp_path / "inbox.db")
    box.open_approval(approval_key="k1", summary="synthetic", profile="default", origin="hook",
                      session_id="sess1", approval_id="req1", action="synthetic", rationale="synthetic")
    keys = KeyStore(tmp_path / "keys.json")
    key, token = keys.create("events", Scopes(toolsets=["inbox", "sessions", "kanban", "cron"], profiles=["default"], approvals=True))

    def post(url, body, headers, **kwargs):
        return 200, json.dumps({"challenge": json.loads(body)["challenge"]}).encode()

    happ.keystore = keys
    happ.events_service = EventsService(box, keys, post=post)
    client = TestClient(happ.app)

    def rpc(method, params, bearer=token):
        return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                           headers={"Authorization": f"Bearer {bearer}"}).json()

    def rows():
        with box._session() as db:
            return [dict(r) for r in db.execute("SELECT * FROM subscriptions")]

    return rpc, rows, keys, key, box


def flat(name, arguments, **extra):
    return {"name": name, "arguments": arguments, "delivery": DELIVERY, **extra}


def typed(name, kind, keys, **extra):
    return {"selector": {"kind": kind, "keys": keys}, "eventTypes": [name], "delivery": DELIVERY, **extra}


@pytest.mark.parametrize("name,arguments,kind", CASES)
def test_flat_and_typed_forms_are_one_subscription(env, name, arguments, kind):
    rpc, rows, *_ = env
    first = rpc("events/subscribe", flat(name, arguments))
    assert "result" in first, first
    again = rpc("events/subscribe", typed(name, kind, arguments))
    assert again["result"]["id"] == first["result"]["id"]
    [row] = rows()
    assert row["selector_kind"] == kind
    assert json.loads(row["selector_keys"]) == arguments
    assert json.loads(row["event_types"]) == [name]
    assert rpc("events/unsubscribe", flat(name, arguments))["result"] == {}
    [row] = rows()
    assert row["unsubscribed_at"] is not None and row["revocation_generation"] >= 1


@pytest.mark.parametrize("name,arguments", [
    (TURN, {**SESSION, "extra": "x"}),
    (TURN, {"profile": "default"}),
    (TURN, {"profile": "default", "session_id": "*"}),
    (TURN, {"profile": "default", "session_id": 1}),
    (TURN, None),
    (COMMENT, {**BY_CARD, "to_status": "done"}),
    (STATUS, {**BY_CARD, "to_status": "nope"}),
    (STATUS, {"board": "default", "task_id": CARD}),
    (APPROVALS[0], {"approval_id": "req1", "profile": "default", "session_id": "sess1"}),
    (APPROVALS[0], {"profile": "default"}),
    ("hermes.unknown", SESSION),
    (["hermes.session.turn.settled"], SESSION),
])
def test_inexact_flat_arguments_are_refused(env, name, arguments):
    rpc, rows, *_ = env
    assert rpc("events/subscribe", flat(name, arguments))["error"]["code"] == -32602
    assert rows() == []


@pytest.mark.parametrize("extra", [
    {"selector": {"kind": "session_turn", "keys": SESSION}},
    {"eventTypes": [TURN]},
])
def test_mixed_forms_are_refused(env, extra):
    rpc, rows, *_ = env
    assert rpc("events/subscribe", flat(TURN, SESSION, **extra))["error"]["code"] == -32602
    assert rows() == []


@pytest.mark.parametrize("name,arguments", [
    (TURN, {**SESSION, "profile": "other"}),
    (APPROVALS[0], {"profile": "other", "session_id": "sess1"}),
    (APPROVALS[0], {"approval_id": "missing"}),
    (STATUS, {**BY_CARD, "card_id": "t_missing1"}),
])
def test_flat_form_does_not_widen_scope(env, name, arguments):
    rpc, rows, *_ = env
    assert rpc("events/subscribe", flat(name, arguments))["error"]["code"] == -32003
    assert rows() == []


def test_revoked_key_cannot_subscribe_flat(env):
    rpc, rows, keys, key, _box = env
    keys.revoke(key.id)
    response = rpc("events/subscribe", flat(TURN, SESSION))
    assert "result" not in response
    assert rows() == []


def test_run_settled_keeps_its_watch_requirement(env):
    rpc, rows, _keys, key, box = env
    arguments = {"run_id": "run_owned", "profile": "default"}
    assert rpc("events/subscribe", flat("hermes.run.settled", arguments))["error"]["code"] == -32003
    box.add_watch(run_id="run_owned", profile="default", session_id="s", key_id=key.id, key_name=key.name)
    assert "result" in rpc("events/subscribe", flat("hermes.run.settled", arguments))
    assert [r["selector_kind"] for r in rows()] == ["run"]


def test_approval_schema_advertises_the_selectable_key_sets(env):
    rpc, *_ = env
    events = {e["name"]: e for e in rpc("events/list", {})["result"]["events"]}
    for name in APPROVALS:
        schema = events[name]["inputSchema"]
        assert "required" not in schema and schema["additionalProperties"] is False
        assert "approval_id alone" in schema["description"]


@pytest.mark.parametrize("arguments,valid", [
    ({"approval_id": "req1"}, True),
    ({"profile": "default", "session_id": "sess1"}, True),
    ({"approval_id": "req1", "profile": "default", "session_id": "sess1"}, False),
    ({"approval_id": "req1", "profile": "default"}, False),
    ({"approval_id": "req1", "session_id": "sess1"}, False),
    ({"profile": "default"}, False),
    ({"session_id": "sess1"}, False),
    ({}, False),
])
def test_published_approval_schema_matches_the_server(env, arguments, valid):
    jsonschema = pytest.importorskip("jsonschema")  # ships with Hermes' mcp dependency
    rpc, *_ = env
    events = {e["name"]: e for e in rpc("events/list", {})["result"]["events"]}
    for name in APPROVALS:
        assert jsonschema.Draft202012Validator(events[name]["inputSchema"]).is_valid(arguments) is valid
        assert ("result" in rpc("events/subscribe", flat(name, arguments))) is valid
