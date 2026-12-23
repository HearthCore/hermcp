"""Approval event slice (#131): opt-in, scoped, notification-only events from the approval ledger."""
import contextlib
import json
import logging
import time

import pytest

from hermcp.adapters import approval_events, mcp_events
from hermcp.adapters.inbox_store import Inbox
from hermcp.adapters.mcp_events_service import EventsService
from hermcp.adapters.mcp_events_worker import DeliveryWorker
from hermcp.keys import KeyStore
from hermcp.registry import Principal
from hermcp.scopes import Scopes

SECRET = "whsec_" + "YWFh" * 8
CALLBACK = "https://callback.invalid/hook"
# Text that must never appear in an event payload.
COMMAND = "synthetic-command-text"
RATIONALE = "synthetic-rationale-text"


def _setup(tmp_path, *, profiles=("default",)):
    box = Inbox(tmp_path / "inbox.db")
    store = KeyStore(tmp_path / "keys.json")
    key, _ = store.create("subscriber", Scopes(toolsets=["inbox"], profiles=list(profiles), approvals=True))
    return box, store, key, Principal(key.id, key.name, key.scopes)


def _open(box, key="k1", approval_id="req1", profile="default", session_id="sess1"):
    return box.open_approval(approval_key=key, summary="synthetic summary", profile=profile, origin="hook",
                             session_id=session_id, approval_id=approval_id, action=COMMAND, rationale=RATIONALE)


def _typed(box):
    with box._session() as db:
        return [(r["kind"], json.loads(r["event_payload"])) for r in db.execute(
            "SELECT kind,event_payload FROM events WHERE origin='mcp_event' ORDER BY id")]


def _params(kind, keys, types, **extra):
    return {"selector": {"kind": kind, "keys": keys}, "eventTypes": list(types),
            "delivery": {"mode": "webhook", "url": CALLBACK, "secret": SECRET}, **extra}


def test_each_of_the_four_event_types_emits_once(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    service = EventsService(box, store, post=lambda url, body, headers, **k: (200, body))

    _open(box, key="k1", approval_id="req1")
    _open(box, key="k2", approval_id="req2")
    _open(box, key="k3", approval_id="req3")
    box.settle_approval(approval_key="k1", decision="approve", surface="telegram")
    box.settle_approval(approval_key="k2", decision="deny", surface="telegram")
    box.settle_approval(approval_key="k3", decision="cancelled", surface="telegram")
    _open(box, key="k4", approval_id="req4")
    box.close_run_approvals("run-x")  # no run-scoped rows: nothing closed, nothing emitted

    kinds = [kind for kind, _ in _typed(box)]
    assert kinds == [
        approval_events.REQUESTED, approval_events.REQUESTED, approval_events.REQUESTED,
        approval_events.DECIDED, approval_events.DECIDED, approval_events.CANCELLED,
        approval_events.REQUESTED]

    # A re-fired prompt of an already-open approval is not a second transition.
    _open(box, key="k1", approval_id="req1")
    assert [kind for kind, _ in _typed(box)] == kinds

    # A late second answer is recorded in the decision protocol but is not a new transition.
    box.settle_approval(approval_key="k1", decision="deny", surface="cli")
    assert [kind for kind, _ in _typed(box)] == kinds

    # Expired: a run that ends while its approval still waits.
    box.add_watch(run_id="run-1", profile="default", session_id="sess9", key_id=key.id, key_name=key.name)
    box.open_approval(approval_key="k5", summary="s", profile="default", origin="watcher",
                      run_id="run-1", session_id="sess9", approval_id="req5")
    box.close_run_approvals("run-1")
    assert _typed(box)[-1][0] == approval_events.EXPIRED

    decided = [payload for kind, payload in _typed(box) if kind == approval_events.DECIDED]
    assert [p["decision"] for p in decided] == ["approve", "deny"]
    catalog = {event["name"]: event for event in service.list(principal)["events"]}
    assert sorted(catalog[approval_events.REQUESTED]["selectorKinds"]) == ["approval_id", "approval_session"]


def test_payload_carries_no_raw_text(tmp_path):
    box, _, _, _ = _setup(tmp_path)
    _open(box)
    box.settle_approval(approval_key="k1", decision="approve", surface="telegram", user_id="u-123", chat="c-9")
    rows = _typed(box)
    assert [kind for kind, _ in rows] == [approval_events.REQUESTED, approval_events.DECIDED]
    for _, payload in rows:
        assert set(payload) <= {"approval_id", "profile", "session_id", "event_type", "decision"}
        blob = json.dumps(payload)
        for forbidden in (COMMAND, RATIONALE, "synthetic summary", "u-123", "c-9"):
            assert forbidden not in blob
    assert rows[0][1] == {"approval_id": "req1", "profile": "default", "session_id": "sess1",
                          "event_type": approval_events.REQUESTED}


def test_opt_in_filter_excludes_nonmatching_types(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    sent = []
    service = EventsService(box, store, post=lambda url, body, headers, **k: (200, body))
    service.subscribe(principal, _params("approval_session", {"profile": "default", "session_id": "sess1"},
                                         [approval_events.DECIDED]))
    worker = DeliveryWorker(box, store, post=lambda url, body, headers, **k: (sent.append(json.loads(body)), (200, b""))[1])

    _open(box)                                              # requested: not subscribed
    box.settle_approval(approval_key="k1", decision="approve", surface="cli")   # decided: subscribed
    assert worker.tick() and not worker.tick()
    assert [event["name"] for event in sent] == [approval_events.DECIDED]
    assert sent[0]["data"]["decision"] == "approve"


def test_scope_rejected_at_subscribe(tmp_path):
    box, store, key, principal = _setup(tmp_path, profiles=("other",))
    service = EventsService(box, store, post=lambda url, body, headers, **k: (200, body))
    _open(box)
    with pytest.raises(PermissionError):
        service.subscribe(principal, _params("approval_session", {"profile": "default", "session_id": "sess1"},
                                             [approval_events.REQUESTED]))
    with pytest.raises(PermissionError):
        service.subscribe(principal, _params("approval_id", {"approval_id": "req1"}, [approval_events.REQUESTED]))
    # An approval id that does not exist is not an authorization either.
    box2, store2, key2, principal2 = _setup(tmp_path / "x")
    service2 = EventsService(box2, store2, post=lambda *a, **k: (200, b""))
    with pytest.raises(PermissionError):
        service2.subscribe(principal2, _params("approval_id", {"approval_id": "missing"}, [approval_events.REQUESTED]))


def test_delivery_time_authorization_and_revocation(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    sent = []
    service = EventsService(box, store, post=lambda url, body, headers, **k: (200, body))
    service.subscribe(principal, _params("approval_session", {"profile": "default", "session_id": "sess1"},
                                         [approval_events.REQUESTED]))
    worker = DeliveryWorker(box, store, post=lambda url, body, headers, **k: (sent.append(json.loads(body)), (200, b""))[1])
    _open(box)
    store.revoke(key.id)
    # The pin is not a delivery claim, so the revoked subscription's event is cancelled on the
    # first tick that leases it; nothing is ever posted.
    while worker.tick():
        pass
    assert sent == []
    with box._session() as db:
        assert [r[0] for r in db.execute("SELECT outcome FROM delivery_receipts ORDER BY event_id")] == ["cancelled"]


def test_delivery_rejects_payload_from_another_selector(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    service = EventsService(box, store, post=lambda url, body, headers, **k: (200, body))
    service.subscribe(principal, _params("approval_session", {"profile": "default", "session_id": "sess1"},
                                         [approval_events.REQUESTED]))
    _open(box, key="k2", approval_id="req2", session_id="sess2")
    record = store.get(key.id)
    row = box.get_approval("k2")
    payload = approval_events._event_for(row, approval_events.REQUESTED)
    assert approval_events.authorize_delivery(box, record, {"profile": "default", "session_id": "sess1"},
                                              approval_events.REQUESTED, payload, time.time()) is False
    assert approval_events.authorize_delivery(box, record, {"approval_id": "req2"},
                                              approval_events.REQUESTED, payload, time.time()) is True


def test_event_is_never_authorization(tmp_path):
    """Subscribing and receiving events must not settle, approve or re-open anything."""
    box, store, key, principal = _setup(tmp_path)
    service = EventsService(box, store, post=lambda url, body, headers, **k: (200, body))
    _open(box)
    service.subscribe(principal, _params("approval_id", {"approval_id": "req1"}, list(approval_events.EVENT_NAMES)))
    assert box.get_approval("k1")["approval_state"] == "waiting"
    worker = DeliveryWorker(box, store, post=lambda *a, **k: (200, b""))
    worker.tick()
    assert box.get_approval("k1")["approval_state"] == "waiting"
    assert box.approval_decisions("k1") == []


def test_selector_validation_rejects_wildcards_and_extra_keys(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    service = EventsService(box, store, post=lambda url, body, headers, **k: (200, body))
    _open(box)
    for params in (
        _params("approval_session", {"profile": "default", "session_id": "sess*"}, [approval_events.REQUESTED]),
        _params("approval_session", {"profile": "default"}, [approval_events.REQUESTED]),
        _params("approval_session", {"profile": "default", "session_id": "sess1", "x": "y"}, [approval_events.REQUESTED]),
        _params("approval_id", {"approval_id": "req1"}, []),
        _params("approval_id", {"approval_id": "req1"}, [mcp_events.RUN_SETTLED]),
        _params("approval_id", {"approval_id": "req1"}, ["hermes.kanban.task.status_changed"]),
    ):
        with pytest.raises(ValueError):
            service.subscribe(principal, params)


def test_run_settled_path_is_unchanged(tmp_path):
    """The legacy run subscription keeps working next to the approval registrations."""
    box, store, key, principal = _setup(tmp_path)
    sent = []
    service = EventsService(box, store, post=lambda url, body, headers, **k: (200, body))
    box.add_watch(run_id="run_A", profile="default", session_id="sess", key_id=key.id, key_name=key.name)
    sub_id = service.subscribe(principal, {
        "name": mcp_events.RUN_SETTLED, "arguments": {"run_id": "run_A", "profile": "default"},
        "delivery": {"mode": "webhook", "url": CALLBACK, "secret": SECRET}})["id"]
    box.push_system(kind="run_finished", summary="done", run_id="run_A", profile="default",
                    requester=key.name, dedupe_key="run_A:done")
    box.update_watch("run_A", last_status="completed", done=True)
    worker = DeliveryWorker(box, store, post=lambda url, body, headers, **k: (sent.append(json.loads(body)), (200, b""))[1])
    assert worker.tick()
    assert sent[0]["name"] == mcp_events.RUN_SETTLED
    assert sent[0]["data"] == {"run_id": "run_A", "profile": "default", "status": "completed"}
    assert sub_id.startswith("sub_")


def _challenge_post(sent):
    """A callback that answers the subscribe challenge and records real deliveries."""
    def post(url, body, headers, **kwargs):
        data = json.loads(body)
        if data.get("type") == "verification":
            return 200, json.dumps({"challenge": data["challenge"]}).encode()
        sent.append(data)
        return 200, b""
    return post


@contextlib.contextmanager
def caplog_at_warning():
    """Capture this module's WARNING records (the drop of an unaddressable approval)."""
    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = _Collect(level=logging.WARNING)
    logger = logging.getLogger("hermcp.adapters.approval_events")
    previous, logger.level = logger.level, logging.WARNING
    logger.addHandler(handler)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.level = previous


def _fill(box, count):
    for n in range(count):
        box.push(source="synthetic", kind="noise", summary=f"fill {n}", ref=None, severity="info",
                 pushed_by="synthetic")


def test_waiting_approval_survives_the_retention_sweep_it_triggers(tmp_path):
    """F1: a waiting approval row must not be evicted by the legacy sweep, so `decided` is emitted.

    Without the pin the sweep takes the oldest legacy row -- the approval itself -- as soon as the
    budget is exhausted, the answer then finds no row, and a subscriber sees `requested` that never
    resolves. Both shapes matter: opened before the budget filled, and opened when it is already full.
    """
    box = Inbox(tmp_path / "inbox.db", max_events=10)
    store = KeyStore(tmp_path / "keys.json")
    key, _ = store.create("subscriber", Scopes(toolsets=["inbox"], profiles=["default"], approvals=True))
    principal = Principal(key.id, key.name, key.scopes)
    sent = []
    service = EventsService(box, store, post=_challenge_post(sent))
    service.subscribe(principal, _params("approval_session", {"profile": "default", "session_id": "sess1"},
                                         approval_events.EVENT_NAMES))
    worker = DeliveryWorker(box, store, post=_challenge_post(sent))

    _open(box, key="k1", approval_id="req1")     # opened first, the budget fills afterwards
    _fill(box, 12)
    _open(box, key="k2", approval_id="req2")     # opened when the budget is already exhausted
    _fill(box, 3)

    assert box.get_approval("k1") is not None and box.get_approval("k2") is not None
    assert box.settle_approval(approval_key="k1", decision="approve", surface="cli")[1] is True
    assert box.settle_approval(approval_key="k2", decision="deny", surface="cli")[1] is True

    assert [kind for kind, _ in _typed(box)] == [
        approval_events.REQUESTED, approval_events.REQUESTED,
        approval_events.DECIDED, approval_events.DECIDED,
    ]
    while worker.tick():
        pass
    assert [(event["name"], event["data"].get("decision")) for event in sent] == [
        (approval_events.REQUESTED, None), (approval_events.REQUESTED, None),
        (approval_events.DECIDED, "approve"), (approval_events.DECIDED, "deny"),
    ]


def test_retention_pin_is_released_and_never_delivered(tmp_path):
    """The pin is the ledger's "do not sweep" marker only: no subscription owns it, no worker leases it."""
    box = Inbox(tmp_path / "inbox.db", max_events=10)
    store = KeyStore(tmp_path / "keys.json")
    key, _ = store.create("subscriber", Scopes(toolsets=["inbox"], profiles=["default"], approvals=True))
    sent = []
    worker = DeliveryWorker(box, store, post=_challenge_post(sent))

    _open(box, key="k1", approval_id="req1")
    _fill(box, 12)
    # The pin is not a delivery claim: the worker has nothing to lease, so the first tick is a no-op.
    assert worker.tick() is False and sent == []
    with box._session() as db:
        pins = db.execute("SELECT subscription_id,state FROM event_outbox WHERE subscription_id=''").fetchall()
        assert [tuple(p) for p in pins] == [("", "pending")]
        assert db.execute("SELECT COUNT(*) FROM delivery_receipts").fetchone()[0] == 0
    box.settle_approval(approval_key="k1", decision="approve", surface="cli")
    with box._session() as db:
        assert db.execute("SELECT 1 FROM event_outbox WHERE subscription_id=''").fetchone() is None


def test_approval_id_selector_covers_the_ids_hermes_produces(tmp_path):
    """F2: dashed uuids and ':' ids are addressable; a too-long id fails loudly instead of vanishing."""
    for approval_id in ("a3f1c2d4-e5b6-4c7d-8e9f-0a1b2c3d4e5f", "sess:1", "req.1", "x" * 256):
        box, store, key, principal = _setup(tmp_path / f"case{len(approval_id)}{approval_id[:3]}")
        service = EventsService(box, store, post=lambda url, body, headers, **k: (200, body))
        _open(box, key="k1", approval_id=approval_id, session_id=approval_id)
        assert [kind for kind, _ in _typed(box)] == [approval_events.REQUESTED]
        assert _typed(box)[0][1]["approval_id"] == approval_id
        service.subscribe(principal, _params("approval_id", {"approval_id": approval_id},
                                             [approval_events.REQUESTED]))
        service.subscribe(principal, _params("approval_session",
                                             {"profile": "default", "session_id": approval_id},
                                             [approval_events.REQUESTED]))

    # Beyond the selector bound the event is not addressable: no event, and the drop is logged.
    box, store, key, principal = _setup(tmp_path / "toolong")
    service = EventsService(box, store, post=lambda url, body, headers, **k: (200, body))
    with caplog_at_warning() as records:
        _open(box, key="k1", approval_id="y" * 300)
    assert _typed(box) == []
    assert any("not emitted" in r.message and "approval_id" in r.message for r in records)
    with pytest.raises(ValueError):
        service.subscribe(principal, _params("approval_id", {"approval_id": "y" * 300},
                                             [approval_events.REQUESTED]))
