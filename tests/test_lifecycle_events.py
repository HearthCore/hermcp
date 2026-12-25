"""Isolated lifecycle observations and the existing signed delivery path."""
import json
import time
from types import SimpleNamespace

import pytest

from hermcp.adapters import lifecycle_events as life, mcp_events
from hermcp.adapters.inbox_store import Inbox
from hermcp.adapters.mcp_events_service import EventsService
from hermcp.adapters.mcp_events_worker import DeliveryWorker
from hermcp.adapters.subscriptions import owner_fingerprint
from hermcp.keys import KeyStore
from hermcp.scopes import Scopes

SECRET = "whsec_" + "YWFh" * 8
SELECTOR = {"instance_id": "local"}
FIRST = "a" * 64
SECOND = "b" * 64
THIRD = "c" * 64


def subscribe(box, key, now, suffix="match"):
    box.upsert_subscription(subscription_id=suffix, owner_key_id=key.id,
                            key_fingerprint=owner_fingerprint(key.hash),
                            callback_url="https://callback.invalid/hook", signing_secret=SECRET,
                            expires_at=now + 600, now=now, selector_kind=life.KIND,
                            selector_keys=SELECTOR, event_types=(life.SERVICE_RECOVERED,))


def test_ready_incarnation_survives_reopen_and_delivers_once(tmp_path):
    path = tmp_path / "inbox.db"
    box = Inbox(path)
    keys = KeyStore(tmp_path / "keys.json")
    key, _ = keys.create("operator", Scopes(access="admin", toolsets=["inbox", "status"]))
    now = time.time()
    assert life.reconcile_service(box, incarnation=FIRST, observed_at=now - 3, version="0.2.0") is None
    subscribe(box, key, now)
    reopened = Inbox(path)
    event = life.reconcile_service(reopened, incarnation=SECOND, observed_at=now - 2, version="0.2.0")
    assert event.startswith("evt_")
    assert life.reconcile_service(Inbox(path), incarnation=SECOND, observed_at=now - 1) is None
    sent = []

    def post(url, body, headers, **kwargs):
        sent.append(json.loads(body))
        return 200, b""

    worker = DeliveryWorker(Inbox(path), keys, post=post)
    assert worker.tick()
    assert not worker.tick()
    [message] = sent
    assert message["eventId"] == event
    assert message["name"] == life.SERVICE_RECOVERED
    assert message["data"] == {"instance_id": "local", "status": "recovered",
                               "previous_incarnation": FIRST, "incarnation": SECOND,
                               "version": "0.2.0", "previous_version": "0.2.0"}
    assert box.poll(include_older=True)["events"] == []


def test_baseline_and_outbox_share_transaction(tmp_path, monkeypatch):
    box = Inbox(tmp_path / "db")
    life.reconcile_service(box, incarnation=FIRST, observed_at=1)
    original = box.append_typed_event

    def fail(**_):
        raise RuntimeError("simulated failure")

    monkeypatch.setattr(box, "append_typed_event", fail)
    with pytest.raises(RuntimeError, match="simulated failure"):
        life.reconcile_service(box, incarnation=SECOND, observed_at=2)
    monkeypatch.setattr(box, "append_typed_event", original)
    assert life.reconcile_service(box, incarnation=SECOND, observed_at=3)
    with box._session() as db:
        assert db.execute("SELECT incarnation FROM lifecycle_baseline").fetchone()[0] == SECOND
        assert db.execute("SELECT COUNT(*) FROM events WHERE kind=?", (life.SERVICE_RECOVERED,)).fetchone()[0] == 1


@pytest.mark.parametrize("scopes", [
    Scopes(access="read"),
    Scopes(access="write"),
    Scopes(access="admin", profiles=["default", "developer"]),
    Scopes(access="admin", toolsets=["inbox"]),
    Scopes(access="admin", toolsets=["status"]),
    Scopes(access="admin", deny_tools=["gateway"]),
])
def test_host_lifecycle_requires_unrestricted_monitoring_authority(scopes):
    record = SimpleNamespace(scopes=scopes)
    assert not life.authorize_subscribe(None, record, SELECTOR, (life.SERVICE_RECOVERED,), 0)
    assert not life.authorize_delivery(None, record, SELECTOR, life.SERVICE_RECOVERED, {
        "instance_id": "local", "status": "recovered", "incarnation": SECOND,
        "previous_incarnation": FIRST}, 0)


def test_flat_selector_matches_typed_and_rejects_foreign_instance():
    rec = SimpleNamespace(scopes=Scopes(access="admin"))
    name = life.SERVICE_RECOVERED
    flat = EventsService._selection(rec, {"name": name, "arguments": SELECTOR})
    typed = EventsService._selection(rec, {"selector": {"kind": life.KIND, "keys": SELECTOR},
                                           "eventTypes": [name]})
    assert flat == typed
    with pytest.raises(ValueError):
        EventsService._selection(rec, {"name": name, "arguments": {"instance_id": "other"}})
    assert any(e["name"] == name for e in mcp_events.catalog()["events"])


def test_scope_change_blocks_queued_event(tmp_path):
    box = Inbox(tmp_path / "db")
    keys = KeyStore(tmp_path / "keys.json")
    key, _ = keys.create("operator", Scopes(access="admin"))
    now = time.time()
    life.reconcile_service(box, incarnation=FIRST, observed_at=now - 2)
    subscribe(box, key, now)
    life.reconcile_service(box, incarnation=SECOND, observed_at=now - 1)
    keys.update_scopes(key.id, Scopes(access="read"))
    worker = DeliveryWorker(box, keys, post=lambda *_a, **_kw: pytest.fail("revoked delivery"))
    assert worker.tick()
    assert not worker.tick()


def test_proc_stat_comm_parser_and_boot_token(tmp_path):
    d = tmp_path / "123"
    d.mkdir()
    fields = ["S"] + ["0"] * 18 + ["12345"]
    (d / "stat").write_text("123 (name with ) parens) " + " ".join(fields))
    p = tmp_path / "sys/kernel/random"
    p.mkdir(parents=True)
    (p / "boot_id").write_text("e3152c1a-0a4d-4412-b9dd-fc9fa5d1f6b6")
    assert life.process_birth(123, tmp_path) == 12345
    assert life.process_birth(0, tmp_path) is None
    assert life.process_birth(124, tmp_path) is None
    assert life.boot_identity(tmp_path) is not None
    assert life.service_identity() == life.service_identity()


def test_watcher_ingests_only_after_serving_even_during_gateway_backoff(tmp_path, monkeypatch):
    from hermcp import kanban_events_hook
    from hermcp.adapters import cron_events, run_watcher

    box = Inbox(tmp_path / "db")
    monkeypatch.setattr(run_watcher, "get_inbox", lambda _: box)
    monkeypatch.setattr(kanban_events_hook, "ingest", lambda _: None)
    monkeypatch.setattr(cron_events, "ingest", lambda _: None)
    watcher = run_watcher.RunWatcher(SimpleNamespace(mcp_events=True), clock=lambda: 10)
    watcher._gw_next = 20
    observations = []
    monkeypatch.setattr(life, "ingest_service", lambda *a, **kw: observations.append(kw))
    watcher.lifecycle_ready = lambda: False
    assert watcher.tick() == 0 and not observations
    watcher.lifecycle_ready = lambda: True
    assert watcher.tick() == 0 and observations == [{"observed_at": 10}]
