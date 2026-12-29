"""Workstream events for delegated workers without a Kanban card (#274).

A workstream run that opened its own native session delegates to workers, which delegate again. The
subscriber of the workstream hears about those deeper levels only when one fails or waits for an
approval. Kinship comes from the profile's state.db (``_delegate_from`` and compression), driven through
the real Hermes hook handler, the approval ledger and the durable outbox on synthetic state.
"""

import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from hermcp.adapters import workstream_events as WE
from hermcp.adapters.inbox_store import get_inbox
from hermcp.adapters.mcp_events_service import EventsService
from hermcp.adapters.mcp_events_worker import DeliveryWorker
from hermcp.keys import KeyStore
from hermcp.registry import Principal
from hermcp.scopes import Scopes
from hermcp.settings import load_settings

SECRET = "whsec_" + "YWFh" * 8
CALLBACK = "https://callback.invalid/hook"
ROOT = "run_root"
REAL_HOOK_SOURCE = WE._hook_source


@pytest.fixture
def env(home, tmp_path, monkeypatch):
    settings = load_settings({"HERMES_HOME": str(home), "HERMCP_MCP_EVENTS": "1"})
    box = get_inbox(settings)
    native = home / "state.db"
    with sqlite3.connect(native) as db:
        db.execute("""CREATE TABLE sessions (id TEXT PRIMARY KEY, parent_session_id TEXT, source TEXT,
                    end_reason TEXT, started_at REAL, model_config TEXT)""")
    store = KeyStore(tmp_path / "workers-keys.json")
    key, _ = store.create("subscriber", Scopes(toolsets=["inbox", "sessions", "kanban"], profiles=["default"],
                                                approvals=True))
    monkeypatch.setattr(WE, "_hook_source", lambda: (box, "default"))
    sent = []

    def post(url, body, headers, **options):
        event = json.loads(body)
        if "challenge" in event:
            return 200, json.dumps({"challenge": event["challenge"]}).encode()
        sent.append(event)
        return 200, b"{}"

    class Env:
        pass

    e = Env()
    e.box, e.store, e.key, e.sent, e.native = box, store, key, sent, native
    e.service = EventsService(box, store, post=post)

    def insert(sid, parent=None, *, source="api", end=None, **markers):
        with sqlite3.connect(native) as db:
            db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?)",
                       (sid, parent, source, end, time.time(), json.dumps(markers)))

    def child(sid, parent):
        insert(sid, parent, source="subagent", _delegate_from=parent)

    def member(ws="ws-alpha-1", run=ROOT, requested=None, session=None):
        session = session or run
        scope = "continued" if requested else "new"
        box.ws_open(ws, key.id, key.name)
        box.ws_reserve(ws, key.id, f"idem-{run}", "default", requested_session_id=requested, request_scope=scope)
        assert box.ws_admit(ws, key.id, f"idem-{run}", "default", run, False) == "recorded"
        box.ws_bind(ws, key.id, "run", run, scope="default", profile="default", session_id=requested)
        box.add_watch(run_id=run, profile="default", session_id=requested, key_id=key.id, key_name=key.name)
        box.ws_bind_session(ws, key.id, run, session, scope="default", session_scope=scope)

    def subscribe(ws="ws-alpha-1"):
        e.service.subscribe(Principal(key.id, key.name, key.scopes), {
            "name": WE.UPDATED, "arguments": {"workstream_id": ws},
            "delivery": {"mode": "webhook", "url": CALLBACK, "secret": SECRET}})

    def drain():
        worker = DeliveryWorker(box, store, post=post)
        for _ in range(100):
            if not worker.tick():
                return
        pytest.fail("outbox failed to drain")

    def delivered():
        drain()
        return [event["data"] for event in sent]

    e.insert, e.child, e.member, e.subscribe, e.delivered = insert, child, member, subscribe, delivered
    return e


def stop(child, status="failed", turn="turn1", parent="irrelevant"):
    WE.handle_subagent_stop(child_session_id=child, child_status=status, parent_turn_id=turn,
                            parent_session_id=parent, child_summary="private summary")


def ask(box, sid, key="req1", run_id=None, request_id="req1"):
    return box.open_approval(approval_key=key, summary="private summary", profile="default", origin="hook",
                             session_id=sid, run_id=run_id, approval_id=request_id, action="private command")


def nested(env):
    env.insert(ROOT)
    env.child("W1", ROOT)
    env.child("W2", "W1")
    env.member()
    env.subscribe()


def test_nested_worker_failure_reaches_the_workstream_subscriber(env):
    nested(env)
    stop("W2")
    stop("W2")                                     # the hook fired twice
    [event] = env.delivered()
    assert event == {"workstream_id": "ws-alpha-1", "member_kind": "worker", "status": "failed",
                     "profile": "default", "run_id": ROOT, "session_id": "W2", "timestamp": event["timestamp"]}
    assert "private" not in repr(env.sent)


@pytest.mark.parametrize("status", ["error", "timeout", "blocked"])
def test_every_error_status_reports_as_failed(env, status):
    nested(env)
    stop("W1", status)
    assert [e["status"] for e in env.delivered()] == ["failed"]


@pytest.mark.parametrize("status", ["completed", "interrupted", "cancelled", None])
def test_success_and_deliberate_stops_stay_silent(env, status):
    nested(env)
    stop("W2", status)
    assert env.delivered() == []


def test_open_approval_of_a_nested_worker_is_reported_without_a_request_id(env):
    nested(env)
    ask(env.box, "W2", request_id=None)
    ask(env.box, "W2", request_id=None)            # the same prompt again refreshes, it does not repeat
    [event] = env.delivered()
    assert (event["member_kind"], event["status"], event["session_id"], event["run_id"]) == (
        "worker", "approval_requested", "W2", ROOT)
    assert "approval_id" not in event and "private" not in repr(env.sent)


def test_open_approval_carries_the_request_id_when_hermes_gave_one(env):
    nested(env)
    ask(env.box, "W1")
    assert [e.get("approval_id") for e in env.delivered()] == ["req1"]


def test_an_approval_the_member_run_already_reports_is_not_repeated(env):
    nested(env)
    ask(env.box, "W2", run_id=ROOT)
    assert [(e["member_kind"], e["status"]) for e in env.delivered()] == [("approval", "requested")]


def test_the_run_sessions_own_approval_is_not_a_worker(env):
    nested(env)
    ask(env.box, ROOT)
    assert env.delivered() == []


def test_worker_and_root_compaction_keep_the_route(env):
    env.insert(ROOT, end="compression")
    env.insert("root2", ROOT)
    env.insert("W1", "root2", source="subagent", end="compression", _delegate_from="root2")
    env.insert("W1b", "W1", source="subagent", _delegate_from="root2")
    env.member()
    env.subscribe()
    stop("W1b")
    assert [e["session_id"] for e in env.delivered()] == ["W1"]


@pytest.mark.parametrize("row", [
    {"parent": ROOT},                                              # a plain child: no delegate marker
    {"parent": ROOT, "_branched_from": ROOT},
    {"parent": ROOT, "_delegate_from": "somebody_else"},
    {"parent": None},
])
def test_unproven_kinship_stays_silent(env, row):
    env.insert(ROOT)
    parent = row.pop("parent")
    env.insert("W1", parent, **row)
    env.member()
    env.subscribe()
    stop("W1")
    ask(env.box, "W1")
    assert env.delivered() == []


def test_a_session_the_run_only_continued_is_no_anchor(env):
    env.insert("chat")                             # a conversation that existed before the workstream
    env.child("W1", "chat")
    env.member(requested="chat", session="chat")
    env.subscribe()
    stop("W1")
    assert env.delivered() == []


def test_a_conversation_shared_by_two_workstreams_is_ambiguous(env):
    env.insert(ROOT)
    env.child("W1", ROOT)
    env.member()
    env.member(ws="ws-beta-1", run="run_other", requested=ROOT, session=ROOT)
    env.subscribe()
    env.subscribe("ws-beta-1")
    stop("W1")
    assert env.delivered() == []


def test_follow_up_runs_of_the_same_workstream_keep_the_anchor(env):
    env.insert(ROOT)
    env.child("W1", ROOT)
    env.member()
    env.member(run="run_followup", requested=ROOT, session=ROOT)
    env.subscribe()
    stop("W1")
    assert [e["run_id"] for e in env.delivered()] == [ROOT]


def test_delivery_rechecks_kinship_and_scopes(env):
    nested(env)
    stop("W2")
    ask(env.box, "W1")
    with env.box._session() as db:
        payloads = [json.loads(r[0]) for r in db.execute(
            "SELECT event_payload FROM events WHERE kind=? ORDER BY id", (WE.UPDATED,))]
    failed, waiting = payloads

    def allowed(payload):
        return WE.authorize_delivery(env.box, env.store.get(env.key.id), {"workstream_id": "ws-alpha-1"},
                                     WE.UPDATED, payload, time.time())

    assert allowed(failed) and allowed(waiting)
    assert not allowed({**failed, "run_id": "run_unrelated"})
    env.store.update_scopes(env.key.id, Scopes(toolsets=["inbox"], profiles=["default"], approvals=True))
    assert not allowed(failed) and allowed(waiting)                # no sessions toolset: the question only
    env.store.update_scopes(env.key.id, Scopes(toolsets=["inbox", "sessions"], profiles=["default"]))
    assert allowed(failed) and not allowed(waiting)                # approvals scope withdrawn
    env.store.update_scopes(env.key.id, Scopes(toolsets=["inbox", "sessions"], profiles=["default"], approvals=True))
    with sqlite3.connect(env.native) as db:
        db.execute("UPDATE sessions SET model_config='{}' WHERE id='W1'")
    assert not allowed(failed) and not allowed(waiting)            # the native proof is gone


def test_a_late_subscriber_catches_up(env):
    env.insert(ROOT)
    env.child("W1", ROOT)
    env.member()
    stop("W1")
    env.subscribe()
    assert [e["status"] for e in env.delivered()] == ["failed"]


# -- workers below a Kanban card worker ---------------------------------------------------------------
CARD = "t_card1234"


def card_worker(env, tmp_path, monkeypatch, *, assignee="default", bind=True, task=CARD):
    """This process is the dispatcher's worker of CARD: a root session that delegated twice."""
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    with sqlite3.connect(tmp_path / "kanban.db") as db:
        db.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT, assignee TEXT)")
        db.execute("INSERT INTO tasks VALUES (?, 'Card', 'running', ?)", (CARD, assignee))
    if task:
        monkeypatch.setenv("HERMES_KANBAN_TASK", task)
        monkeypatch.setenv("HERMES_KANBAN_BOARD", "default")
    env.insert("kw_root", source="kanban")
    env.child("K1", "kw_root")
    env.child("K2", "K1")
    env.box.ws_open("ws-alpha-1", env.key.id, env.key.name)
    if bind:
        env.box.ws_bind("ws-alpha-1", env.key.id, "card", CARD, scope="default", board="default")
    env.subscribe()


def test_failed_worker_below_a_card_worker_reaches_the_subscriber(env, tmp_path, monkeypatch):
    card_worker(env, tmp_path, monkeypatch)
    stop("K2")
    [event] = env.delivered()
    assert event == {"workstream_id": "ws-alpha-1", "member_kind": "worker", "status": "failed",
                     "profile": "default", "board": "default", "card_id": CARD, "session_id": "K2",
                     "timestamp": event["timestamp"]}


def test_nested_delegation_context_still_names_the_card(env, tmp_path, monkeypatch):
    from agent.delegation_context import delegated_child_context

    card_worker(env, tmp_path, monkeypatch)
    with delegated_child_context("K1"):              # an orchestrator child ends its own worker
        stop("K2")
    assert [e["card_id"] for e in env.delivered()] == [CARD]


@pytest.mark.parametrize("change", ["no_task_env", "not_a_member", "subprocess_of_a_child", "cron_context"])
def test_card_kinship_needs_the_dispatched_worker_and_a_member_card(env, tmp_path, monkeypatch, change):
    from agent.delegation_context import non_dispatcher_owned_context

    card_worker(env, tmp_path, monkeypatch, bind=change != "not_a_member",
                task=None if change == "no_task_env" else CARD)
    if change == "subprocess_of_a_child":
        monkeypatch.setenv("HERMES_DELEGATED_CHILD_CONTEXT", "1")
    if change == "cron_context":
        with non_dispatcher_owned_context():
            stop("K2")
    else:
        stop("K2")
    assert env.delivered() == []


def test_the_card_workers_own_session_is_not_a_delegated_worker(env, tmp_path, monkeypatch):
    card_worker(env, tmp_path, monkeypatch)
    stop("kw_root")
    assert env.delivered() == []


def test_card_delivery_follows_the_card_rule(env, tmp_path, monkeypatch):
    card_worker(env, tmp_path, monkeypatch)
    stop("K2")
    with env.box._session() as db:
        payload = json.loads(db.execute("SELECT event_payload FROM events WHERE kind=?", (WE.UPDATED,)).fetchone()[0])

    def allowed():
        return WE.authorize_delivery(env.box, env.store.get(env.key.id), {"workstream_id": "ws-alpha-1"},
                                     WE.UPDATED, payload, time.time())

    assert allowed()
    env.store.update_scopes(env.key.id, Scopes(toolsets=["inbox", "sessions"], profiles=["default"]))
    assert not allowed()                                            # no kanban toolset
    env.store.update_scopes(env.key.id, Scopes(toolsets=["inbox", "kanban"], profiles=["default"]))
    assert not allowed()                                            # no sessions toolset


def test_a_profile_process_writes_to_the_central_ledger(monkeypatch, tmp_path):
    """A card worker is its own process on a named profile: its local ledger holds no workstream."""
    from hermcp import emitter_policy
    from hermcp.adapters import inbox_store, session_events

    seen = []
    monkeypatch.setattr(session_events, "_profile_name", lambda: "developer")
    policy = SimpleNamespace(profiles_ignore=frozenset())
    monkeypatch.setattr(emitter_policy, "read_authoritative", lambda data: seen.append(data) or policy)
    monkeypatch.setattr(inbox_store, "get_inbox", lambda settings: ("inbox", settings))
    assert REAL_HOOK_SOURCE() == (("inbox", policy), "developer")
    assert seen[0].parts[-2:] == ("plugin-data", "hermcp")


def test_hook_is_registered_and_never_raises(env, monkeypatch):
    seen = {}

    class Ctx:
        def register_hook(self, name, handler):
            seen[name] = handler

    assert WE.register_hooks(Ctx()) is True
    assert seen == {"subagent_stop": WE.handle_subagent_stop}
    monkeypatch.setattr(WE, "_hook_source", lambda: (_ for _ in ()).throw(RuntimeError("synthetic")))
    stop("W1")
    WE.handle_subagent_stop()
