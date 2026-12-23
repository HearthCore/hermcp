"""Workstream updated events (hermcp #172, S4): one narrow, opt-in event per direct member transition.

Synthetic data only. The three sources are driven at their real source-transition call sites: the
watcher rows through ``Inbox.push_system`` / ``Inbox.settle_watches``, the Kanban transitions through
``kanban_events.emit_status_change`` / ``emit_comment``, the approval states through
``Inbox.open_approval`` / ``settle_approval`` / ``close_run_approvals``.
"""

import json
import sqlite3
import time
from datetime import datetime, timezone

import pytest

from hermcp.adapters import kanban_events as KE
from hermcp.adapters import workstream_events as WE
from hermcp.adapters.inbox_store import Inbox
from hermcp.adapters.mcp_events_service import EventsService
from hermcp.adapters.mcp_events_worker import DeliveryWorker
from hermcp.keys import KeyStore
from hermcp.registry import Principal
from hermcp.scopes import Scopes

SECRET = "whsec_" + "YWFh" * 8
CALLBACK = "https://callback.invalid/hook"
CARD = "t_abc12345"
BOARD = "default"
# Text that must never appear in a workstream event.
ACTION = "synthetic-command-text"
RATIONALE = "synthetic-rationale-text"
COMMENT_BODY = "synthetic-comment-body"


# -- fixtures and helpers -------------------------------------------------------------------------
def _setup(tmp_path, *, toolsets=("inbox", "kanban"), profiles=("default",), approvals=True):
    box = Inbox(tmp_path / "inbox.db")
    store = KeyStore(tmp_path / "keys.json")
    key, _ = store.create("subscriber", Scopes(toolsets=list(toolsets), profiles=list(profiles),
                                               approvals=approvals))
    return box, store, key, Principal(key.id, key.name, key.scopes)


@pytest.fixture()
def board(tmp_path, monkeypatch):
    """A minimal Kanban kernel database whose card is assigned to ``developer``."""
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    db = tmp_path / "kanban.db"
    con = sqlite3.connect(db)
    con.executescript("""
CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL, assignee TEXT);
CREATE TABLE task_comments (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                            author TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER,
                          kind TEXT NOT NULL, payload TEXT, created_at INTEGER NOT NULL);
""")
    con.execute("INSERT INTO tasks VALUES (?, 'Card A', 'todo', 'developer')", (CARD,))
    con.commit()
    con.close()
    return db


def _post(sent):
    """A callback that answers the subscribe challenge and records real deliveries."""
    def post(url, body, headers, **kwargs):
        data = json.loads(body)
        if data.get("type") == "verification":
            return 200, json.dumps({"challenge": data["challenge"]}).encode()
        sent.append(data)
        return 200, b""
    return post


def _params(ws_id, types=(WE.UPDATED,)):
    return {"selector": {"kind": WE.KIND, "keys": {"workstream_id": ws_id}}, "eventTypes": list(types),
            "delivery": {"mode": "webhook", "url": CALLBACK, "secret": SECRET}}


def _typed(box):
    """The typed workstream events the ledger holds, oldest first, as ``(kind, payload)``."""
    with box._session() as db:
        rows = db.execute("SELECT kind, event_payload FROM events WHERE origin='mcp_event' AND kind=? ORDER BY id",
                          (WE.UPDATED,)).fetchall()
    return [(kind, json.loads(payload)) for kind, payload in rows]


def _outbox(box):
    with box._session() as db:
        return [dict(r) for r in db.execute(
            "SELECT subscription_id, event_id, state FROM event_outbox ORDER BY event_id").fetchall()]


def _receipts(box):
    with box._session() as db:
        return [tuple(r) for r in db.execute(
            "SELECT outcome, response_code FROM delivery_receipts ORDER BY event_id").fetchall()]


def _watch(box, key, run_id, profile="default", expires_in=3600.0):
    box.add_watch(run_id=run_id, profile=profile, session_id="sess-1", key_id=key.id, key_name=key.name)


def _terminal(box, run_id, kind="run_finished", profile="default"):
    return box.push_system(kind=kind, summary="synthetic terminal note", run_id=run_id, profile=profile,
                           requester="subscriber", dedupe_key=f"{run_id}:{kind}")


def _drain(worker):
    while worker.tick():
        pass


# -- exact ownership ------------------------------------------------------------------------------
def test_owner_hears_its_run_and_nothing_outside_the_workstream(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    sent = []
    service = EventsService(box, store, post=_post(sent))
    box.ws_open("ws-alpha-1", key.id, key.name)
    box.ws_bind("ws-alpha-1", key.id, "run", "run_member", scope="default", profile="default")
    _watch(box, key, "run_member")
    _watch(box, key, "run_other")
    # The flat catalog shape resolves to the same subscription as the typed selector.
    service.subscribe(principal, {"name": WE.UPDATED, "arguments": {"workstream_id": "ws-alpha-1"},
                                  "delivery": {"mode": "webhook", "url": CALLBACK, "secret": SECRET}})
    worker = DeliveryWorker(box, store, post=_post(sent))

    assert _terminal(box, "run_other") is not None      # not a member: no workstream event
    assert box.push_system(kind="run_finished", summary="noise", run_id="run_never_bound", profile="default",
                           requester="x", dedupe_key="run_never_bound:run_finished") is not None
    assert _typed(box) == [] and _outbox(box) == [] and not worker.tick()

    assert _terminal(box, "run_member") is not None
    events = _typed(box)
    assert len(events) == 1
    payload = events[0][1]
    assert payload["workstream_id"] == "ws-alpha-1" and payload["member_kind"] == "run"
    assert payload["status"] == "completed" and payload["run_id"] == "run_member"
    assert payload["profile"] == "default"
    _drain(worker)
    assert [(event["name"], event["data"]["status"]) for event in sent] == [(WE.UPDATED, "completed")]


def test_another_key_can_neither_subscribe_nor_receive(tmp_path):
    box, store, key, _ = _setup(tmp_path)
    other, _ = store.create("intruder", Scopes(toolsets=["inbox", "kanban"], profiles=["default"], approvals=True))
    other_principal = Principal(other.id, other.name, other.scopes)
    sent = []
    service = EventsService(box, store, post=_post(sent))
    box.ws_open("ws-alpha-1", key.id, key.name)
    box.ws_bind("ws-alpha-1", key.id, "run", "run_member", scope="default", profile="default")
    _watch(box, key, "run_member")

    with pytest.raises(PermissionError):
        service.subscribe(other_principal, _params("ws-alpha-1"))
    # The refusal is the same shape as "no such workstream": no ownership oracle.
    with pytest.raises(PermissionError):
        service.subscribe(other_principal, _params("ws-does-not-exist"))
    assert WE.authorize_subscribe(box, store.get(other.id), {"workstream_id": "ws-alpha-1"}, [WE.UPDATED],
                                  time.time()) is False

    _terminal(box, "run_member")
    # The event exists (the owner may catch up on it later), but no subscription carries it.
    assert len(_typed(box)) == 1
    assert _outbox(box) == [] and _receipts(box) == []
    with box._session() as db:
        assert [r[0] for r in db.execute("SELECT owner_key_id FROM subscriptions")] == []


def test_mismatched_workstream_id_is_never_delivered(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    sent = []
    service = EventsService(box, store, post=_post(sent))
    box.ws_open("ws-alpha-1", key.id, key.name)
    box.ws_open("ws-beta-1", key.id, key.name)
    box.ws_bind("ws-alpha-1", key.id, "run", "run_member", scope="default", profile="default")
    _watch(box, key, "run_member")
    service.subscribe(principal, _params("ws-beta-1"))
    worker = DeliveryWorker(box, store, post=_post(sent))

    _terminal(box, "run_member")
    filed = _typed(box)
    assert [payload["workstream_id"] for _, payload in filed] == ["ws-alpha-1"]
    assert _outbox(box) == [] and not worker.tick() and sent == []
    # And the delivery check itself refuses the other workstream's event.
    record = store.get(key.id)
    assert WE.authorize_delivery(box, record, {"workstream_id": "ws-beta-1"}, WE.UPDATED, filed[0][1],
                                 time.time()) is False
    assert WE.authorize_delivery(box, record, {"workstream_id": "ws-alpha-1"}, WE.UPDATED, filed[0][1],
                                 time.time()) is True


def test_unrelated_card_and_foreign_card_emit_nothing(board, tmp_path):
    box, store, key, principal = _setup(tmp_path)
    sent = []
    service = EventsService(box, store, post=_post(sent))
    box.ws_open("ws-card-1", key.id, key.name)
    box.ws_bind("ws-card-1", key.id, "card", CARD, scope=BOARD, board=BOARD)
    service.subscribe(principal, _params("ws-card-1"))

    assert KE.emit_status_change(board=BOARD, card_id="t_other", from_status="todo", to_status="running",
                                 event_id=1, inbox=box) is not None
    assert _typed(box) == [] and _outbox(box) == []

    assert KE.emit_status_change(board=BOARD, card_id=CARD, from_status="todo", to_status="running",
                                 event_id=2, inbox=box) is not None
    assert [(p["member_kind"], p["status"], p["card_id"]) for _, p in _typed(box)] == [
        ("card", "status_changed", CARD)]
    assert len(_outbox(box)) == 1


# -- revocation and narrowing ---------------------------------------------------------------------
def test_revoked_key_is_never_delivered(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    sent = []
    service = EventsService(box, store, post=_post(sent))
    box.ws_open("ws-alpha-1", key.id, key.name)
    box.ws_bind("ws-alpha-1", key.id, "run", "run_member", scope="default", profile="default")
    _watch(box, key, "run_member")
    service.subscribe(principal, _params("ws-alpha-1"))
    _terminal(box, "run_member")
    assert len(_outbox(box)) == 1

    store.revoke(key.id)
    _drain(DeliveryWorker(box, store, post=_post(sent)))
    assert sent == [] and [outcome for outcome, _ in _receipts(box)] == ["cancelled"]


def test_narrowed_scopes_end_delivery(board, tmp_path):
    """Removing the kanban toolset (card) or the profile (run) cancels delivery of an outboxed event."""
    box, store, key, principal = _setup(tmp_path)
    sent = []
    service = EventsService(box, store, post=_post(sent))
    box.ws_open("ws-narrow-1", key.id, key.name)
    box.ws_bind("ws-narrow-1", key.id, "card", CARD, scope=BOARD, board=BOARD)
    box.ws_bind("ws-narrow-1", key.id, "run", "run_member", scope="default", profile="default")
    _watch(box, key, "run_member")
    service.subscribe(principal, _params("ws-narrow-1"))
    KE.emit_status_change(board=BOARD, card_id=CARD, from_status="todo", to_status="running", event_id=3, inbox=box)
    _terminal(box, "run_member")
    assert len(_outbox(box)) == 2

    # Without the kanban toolset the card event is refused; the run of the same profile is not.
    store.update_scopes(key.id, Scopes(toolsets=["inbox"], profiles=["default"], approvals=True))
    _drain(DeliveryWorker(box, store, post=_post(sent)))
    assert [event["data"]["member_kind"] for event in sent] == ["run"]
    assert [outcome for outcome, _ in _receipts(box)] == ["cancelled", "delivered"]

    # The profile narrowing alone refuses the run even with the toolset back.
    store.update_scopes(key.id, Scopes(toolsets=["inbox", "kanban"], profiles=["researcher"], approvals=True))
    record = store.get(key.id)
    run_payload = [p for _, p in _typed(box) if p["member_kind"] == "run"][0]
    assert WE.authorize_delivery(box, record, {"workstream_id": "ws-narrow-1"}, WE.UPDATED, run_payload,
                                 time.time()) is False


def test_expired_workstream_delivers_nothing(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    sent = []
    service = EventsService(box, store, post=_post(sent))
    box.ws_open("ws-alpha-1", key.id, key.name)
    box.ws_bind("ws-alpha-1", key.id, "run", "run_member", scope="default", profile="default")
    _watch(box, key, "run_member")
    service.subscribe(principal, _params("ws-alpha-1"))
    _terminal(box, "run_member")
    with box._session() as db:
        db.execute("UPDATE workstreams SET expires_at=? WHERE id='ws-alpha-1'", (time.time() - 5,))
    _drain(DeliveryWorker(box, store, post=_post(sent)))
    assert sent == [] and [outcome for outcome, _ in _receipts(box)] == ["cancelled"]


# -- dedupe ---------------------------------------------------------------------------------------
def test_the_same_source_event_twice_is_one_event_and_one_outbox_row(board, tmp_path):
    box, store, key, principal = _setup(tmp_path)
    service = EventsService(box, store, post=_post([]))
    box.ws_open("ws-card-1", key.id, key.name)
    box.ws_bind("ws-card-1", key.id, "card", CARD, scope=BOARD, board=BOARD)
    service.subscribe(principal, _params("ws-card-1"))

    for _ in range(3):     # the kernel row is replayed, e.g. a retried ingestion pass
        KE.emit_status_change(board=BOARD, card_id=CARD, from_status="todo", to_status="running",
                              event_id=42, inbox=box)
    assert len(_typed(box)) == 1
    assert len(_outbox(box)) == 1


def test_a_retried_approval_transition_is_one_row(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    service = EventsService(box, store, post=_post([]))
    box.ws_open("ws-alpha-1", key.id, key.name)
    box.ws_bind("ws-alpha-1", key.id, "run", "run_member", scope="default", profile="default")
    _watch(box, key, "run_member")
    service.subscribe(principal, _params("ws-alpha-1"))
    box.open_approval(approval_key="k1", summary="s", profile="default", origin="watcher", run_id="run_member",
                      session_id="sess-1", approval_id="req1", action=ACTION, rationale=RATIONALE)
    box.settle_approval(approval_key="k1", decision="approve", surface="cli")
    box.settle_approval(approval_key="k1", decision="deny", surface="cli")      # too late: no new state
    assert [p["status"] for _, p in _typed(box)] == ["requested", "decided"]
    assert len(_outbox(box)) == 2


# -- catchup --------------------------------------------------------------------------------------
def test_catchup_delivers_the_retained_backlog_once(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    box.ws_open("ws-alpha-1", key.id, key.name)
    for run_id in ("run_1", "run_2"):
        box.ws_bind("ws-alpha-1", key.id, "run", run_id, scope="default", profile="default")
        _watch(box, key, run_id)
        _terminal(box, run_id)
    assert len(_typed(box)) == 2 and _outbox(box) == []

    sent = []
    service = EventsService(box, store, post=_post(sent))
    first = service.subscribe(principal, _params("ws-alpha-1"))["id"]
    assert len(_outbox(box)) == 2
    service.subscribe(principal, _params("ws-alpha-1"))            # same subscription: still two
    assert first == service.subscribe(principal, _params("ws-alpha-1"))["id"]
    assert len(_outbox(box)) == 2

    worker = DeliveryWorker(box, store, post=_post(sent))
    _drain(worker)
    assert sorted(event["data"]["run_id"] for event in sent) == ["run_1", "run_2"]
    assert _receipts(box) == [("delivered", 200), ("delivered", 200)]


def test_catchup_skips_events_outside_retention(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    box.ws_open("ws-alpha-1", key.id, key.name)
    for run_id in ("run_old", "run_new"):
        box.ws_bind("ws-alpha-1", key.id, "run", run_id, scope="default", profile="default")
        _watch(box, key, run_id)
        _terminal(box, run_id)
    with box._session() as db:
        old = db.execute("SELECT id FROM events WHERE origin='mcp_event' AND event_payload LIKE ?",
                         ('%"run_id":"run_old"%',)).fetchone()
        db.execute("UPDATE events SET ts=? WHERE id=?", ("2020-01-01T00:00:00Z", old["id"]))

    EventsService(box, store, post=_post([])).subscribe(principal, _params("ws-alpha-1"))
    outbox = _outbox(box)
    assert len(outbox) == 1
    with box._session() as db:
        payload = json.loads(db.execute("SELECT event_payload FROM events WHERE id=?",
                                        (outbox[0]["event_id"],)).fetchone()[0])
    assert payload["run_id"] == "run_new"


def test_catchup_keeps_an_event_inside_the_cutoff_second(tmp_path):
    """Stored stamps carry microseconds; an event in the cutoff's own second is still retained."""
    box, store, key, principal = _setup(tmp_path)
    box.ws_open("ws-alpha-1", key.id, key.name)
    box.ws_bind("ws-alpha-1", key.id, "run", "run_edge", scope="default", profile="default")
    _watch(box, key, "run_edge")
    _terminal(box, "run_edge")
    fixed = int(time.time())
    cutoff = fixed - int(box.retention_days * 86400)
    with box._session() as db:
        db.execute("UPDATE events SET ts=? WHERE origin='mcp_event'",
                   (datetime.fromtimestamp(cutoff + 0.5, timezone.utc).isoformat(timespec="microseconds")
                    .replace("+00:00", "Z"),))

    EventsService(box, store, post=_post([]), clock=lambda: fixed).subscribe(principal, _params("ws-alpha-1"))
    assert len(_outbox(box)) == 1


# -- transactional integrity ----------------------------------------------------------------------
def test_a_failed_source_write_leaves_no_projection(board, tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    box.ws_open("ws-card-1", "key_a", "alpha")
    box.ws_bind("ws-card-1", "key_a", "card", CARD, scope=BOARD, board=BOARD)
    with box._session() as db:
        db.execute("BEGIN IMMEDIATE")
        KE.emit_status_change(board=BOARD, card_id=CARD, from_status="todo", to_status="running",
                              event_id=11, inbox=box, db=db)
        assert db.execute("SELECT COUNT(*) FROM events WHERE kind=?", (WE.UPDATED,)).fetchone()[0] == 1
        db.execute("ROLLBACK")                               # the source write itself is undone
    with box._session() as db:
        assert db.execute("SELECT COUNT(*) FROM events WHERE origin='mcp_event'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM event_outbox").fetchone()[0] == 0


def test_a_restart_between_projection_and_delivery_keeps_the_row_pending(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    box.ws_open("ws-alpha-1", key.id, key.name)
    box.ws_bind("ws-alpha-1", key.id, "run", "run_member", scope="default", profile="default")
    _watch(box, key, "run_member")
    EventsService(box, store, post=_post([])).subscribe(principal, _params("ws-alpha-1"))
    _terminal(box, "run_member")
    assert [row["state"] for row in _outbox(box)] == ["pending"]

    # A new process: a fresh store object on the same file, and a fresh delivery worker.
    sent = []
    reopened = Inbox(tmp_path / "inbox.db")
    _drain(DeliveryWorker(reopened, store, post=_post(sent)))
    assert [event["data"]["run_id"] for event in sent] == ["run_member"]
    assert _receipts(box) == [("delivered", 200)]


# -- approvals ------------------------------------------------------------------------------------
def test_each_approval_state_is_at_most_one_row_per_workstream(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    service = EventsService(box, store, post=_post([]))
    box.ws_open("ws-alpha-1", key.id, key.name)
    box.ws_bind("ws-alpha-1", key.id, "run", "run_member", scope="default", profile="default")
    _watch(box, key, "run_member")
    service.subscribe(principal, _params("ws-alpha-1"))

    box.open_approval(approval_key="k1", summary="s", profile="default", origin="watcher", run_id="run_member",
                      session_id="sess-1", approval_id="req1", action=ACTION, rationale=RATIONALE)
    box.open_approval(approval_key="k1", summary="s", profile="default", origin="watcher", run_id="run_member",
                      session_id="sess-1", approval_id="req1", action=ACTION, rationale=RATIONALE)  # re-fired
    box.settle_approval(approval_key="k1", decision="approve", surface="cli")
    box.open_approval(approval_key="k2", summary="s", profile="default", origin="watcher", run_id="run_member",
                      session_id="sess-1", approval_id="req2")
    box.settle_approval(approval_key="k2", decision="cancelled", surface="cli")
    box.open_approval(approval_key="k3", summary="s", profile="default", origin="watcher", run_id="run_member",
                      session_id="sess-1", approval_id="req3")
    box.close_run_approvals("run_member")

    states = [(p["approval_id"], p["status"]) for _, p in _typed(box)]
    assert states == [("req1", "requested"), ("req1", "decided"),
                      ("req2", "requested"), ("req2", "cancelled"),
                      ("req3", "requested"), ("req3", "expired")]
    assert len(_outbox(box)) == 6


def test_an_approval_of_a_run_that_is_not_a_member_emits_nothing(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    box.ws_open("ws-alpha-1", key.id, key.name)
    box.ws_bind("ws-alpha-1", key.id, "run", "run_member", scope="default", profile="default")
    # An approval of another run, and one that is not bound to a run at all.
    box.open_approval(approval_key="k1", summary="s", profile="default", origin="watcher", run_id="run_other",
                      session_id="sess-1", approval_id="req1")
    box.open_approval(approval_key="k2", summary="s", profile="default", origin="hook", session_key="agent:x",
                      approval_id="req2")
    box.settle_approval(approval_key="k1", decision="approve", surface="cli")
    assert _typed(box) == []


# -- payload hygiene ------------------------------------------------------------------------------
def test_payload_carries_no_free_text(board, tmp_path):
    box, store, key, principal = _setup(tmp_path)
    service = EventsService(box, store, post=_post([]))
    box.ws_open("ws-alpha-1", key.id, key.name)
    box.ws_bind("ws-alpha-1", key.id, "card", CARD, scope=BOARD, board=BOARD)
    box.ws_bind("ws-alpha-1", key.id, "run", "run_member", scope="default", profile="default")
    _watch(box, key, "run_member")
    service.subscribe(principal, _params("ws-alpha-1"))

    KE.emit_comment(board=BOARD, card_id=CARD, comment_id=5, event_id=6, author="hermcp:developer", inbox=box)
    box.open_approval(approval_key="k1", summary="synthetic summary", profile="default", origin="watcher",
                      run_id="run_member", session_id="sess-1", approval_id="req1", action=ACTION,
                      rationale=RATIONALE)
    box.push_system(kind="run_failed", summary=f"Run failed: {COMMENT_BODY}", run_id="run_member",
                    profile="default", requester="subscriber", dedupe_key="run_member:run_failed")

    events = _typed(box)
    assert len(events) == 3
    allowed = {frozenset({"workstream_id", "member_kind", "status", "timestamp", "board", "card_id"}),
               frozenset({"workstream_id", "member_kind", "status", "timestamp", "profile", "run_id"}),
               frozenset({"workstream_id", "member_kind", "status", "timestamp", "profile", "run_id",
                          "approval_id"})}
    for _, payload in events:
        assert frozenset(payload) in allowed
        blob = json.dumps(payload)
        for forbidden in (ACTION, RATIONALE, COMMENT_BODY, "synthetic summary", "developer"):
            assert forbidden not in blob


# -- selector validation --------------------------------------------------------------------------
def test_only_the_exact_selector_and_event_type_are_accepted(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    service = EventsService(box, store, post=_post([]))
    box.ws_open("ws-alpha-1", key.id, key.name)
    for params in (
        _params("ws-alpha-1", types=("hermes.kanban.task.status_changed",)),
        _params("ws-alpha-1", types=()),
        {"selector": {"kind": WE.KIND, "keys": {"workstream_id": "ws-*"}}, "eventTypes": [WE.UPDATED],
         "delivery": {"mode": "webhook", "url": CALLBACK, "secret": SECRET}},
        {"selector": {"kind": WE.KIND, "keys": {"workstream_id": "ws-alpha-1", "extra": "x"}},
         "eventTypes": [WE.UPDATED], "delivery": {"mode": "webhook", "url": CALLBACK, "secret": SECRET}},
        {"selector": {"kind": WE.KIND, "keys": {}}, "eventTypes": [WE.UPDATED],
         "delivery": {"mode": "webhook", "url": CALLBACK, "secret": SECRET}},
    ):
        with pytest.raises(ValueError):
            service.subscribe(principal, params)
    assert WE.validate_selector({"workstream_id": "ws-alpha-1"}) is True
    assert WE.validate_selector({"workstream_id": "w"}) is False


# -- expiry of a watched member: umbrella route (hermcp #172 review) -------------------------------
def _lost_rows(box):
    with box._session() as db:
        return [dict(r) for r in db.execute(
            "SELECT id, run_id FROM events WHERE kind='run_lost' AND origin='watcher'").fetchall()]


def _expire_watch(box, run_id):
    with box._session() as db:
        db.execute("UPDATE watches SET expires_at=? WHERE run_id=?", (time.time() - 1, run_id))
    box.settle_watches()


def test_umbrella_only_expiry_projects_one_lost_row_and_delivers_it(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    box.ws_open("ws-alpha-1", key.id, key.name)
    box.ws_bind("ws-alpha-1", key.id, "run", "run_umb", scope="default", profile="default")
    _watch(box, key, "run_umb")
    sent = []
    EventsService(box, store, post=_post(sent)).subscribe(principal, _params("ws-alpha-1"))
    assert _typed(box) == []

    _expire_watch(box, "run_umb")
    assert [r["run_id"] for r in _lost_rows(box)] == ["run_umb"]
    events = _typed(box)
    assert len(events) == 1 and events[0][1]["status"] == "lost" and events[0][1]["run_id"] == "run_umb"
    assert len(_outbox(box)) == 1

    _drain(DeliveryWorker(box, store, post=_post(sent)))
    assert [(e["name"], e["data"]["status"]) for e in sent] == [(WE.UPDATED, "lost")]
    assert _receipts(box) == [("delivered", 200)]


def test_expiry_without_any_subscription_stays_silent(tmp_path):
    box, store, key, _ = _setup(tmp_path)
    box.ws_open("ws-alpha-1", key.id, key.name)
    box.ws_bind("ws-alpha-1", key.id, "run", "run_plain", scope="default", profile="default")
    _watch(box, key, "run_plain")
    _expire_watch(box, "run_plain")
    assert _lost_rows(box) == [] and _typed(box) == [] and _outbox(box) == []


def test_run_and_umbrella_subscriptions_give_one_lost_row(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    box.ws_open("ws-alpha-1", key.id, key.name)
    box.ws_bind("ws-alpha-1", key.id, "run", "run_both", scope="default", profile="default")
    _watch(box, key, "run_both")
    service = EventsService(box, store, post=_post([]))
    service.subscribe(principal, _params("ws-alpha-1"))
    service.subscribe(principal, {"name": "hermes.run.settled",
                                  "arguments": {"run_id": "run_both", "profile": "default"},
                                  "delivery": {"mode": "webhook", "url": CALLBACK, "secret": SECRET}})
    _expire_watch(box, "run_both")
    assert len(_lost_rows(box)) == 1
    assert len(_typed(box)) == 1


def test_unsubscribed_umbrella_expires_silently(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    box.ws_open("ws-alpha-1", key.id, key.name)
    box.ws_bind("ws-alpha-1", key.id, "run", "run_gone", scope="default", profile="default")
    _watch(box, key, "run_gone")
    service = EventsService(box, store, post=_post([]))
    service.subscribe(principal, _params("ws-alpha-1"))
    service.unsubscribe(principal, _params("ws-alpha-1"))
    _expire_watch(box, "run_gone")
    assert _lost_rows(box) == [] and _typed(box) == []


def test_umbrella_of_another_workstream_does_not_claim_a_non_member(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    box.ws_open("ws-alpha-1", key.id, key.name)
    box.ws_open("ws-beta-1", key.id, key.name)
    box.ws_bind("ws-alpha-1", key.id, "run", "run_alpha", scope="default", profile="default")
    _watch(box, key, "run_alpha")
    _watch(box, key, "run_stray")
    EventsService(box, store, post=_post([])).subscribe(principal, _params("ws-beta-1"))
    _expire_watch(box, "run_alpha")
    _expire_watch(box, "run_stray")
    assert _lost_rows(box) == [] and _typed(box) == []


# -- optional approval_id is validated when present ------------------------------------------------
_APPROVAL = {"workstream_id": "ws-alpha-1", "member_kind": "approval", "status": "requested",
             "timestamp": "2026-12-23T10:00:00.000000Z", "profile": "default", "run_id": "run_1",
             "approval_id": "appr-1"}


def test_valid_approval_id_passes_validation():
    assert WE.validate_payload(dict(_APPROVAL)) is True
    assert WE.validate_payload({k: v for k, v in _APPROVAL.items() if k != "approval_id"}) is True


@pytest.mark.parametrize("bad", ["bad id", "", "x" * 257, 7, None, "a/b", "ok\n"])
def test_malformed_approval_id_is_rejected(bad):
    assert WE.validate_payload({**_APPROVAL, "approval_id": bad}) is False
