"""Exact selectors reuse the existing signed delivery pipeline."""
import json
import time

from hermcp.adapters import mcp_events
from hermcp.adapters.inbox_store import Inbox
from hermcp.adapters.mcp_events_worker import DeliveryWorker
from hermcp.adapters.subscriptions import owner_fingerprint
from hermcp.keys import KeyStore
from hermcp.scopes import Scopes


NAME = "hermes.test.changed"
OTHER = "hermes.test.closed"
SECRET = "whsec_" + "YWFh" * 8


def test_exact_fanout_and_delivery_authorization(tmp_path, monkeypatch):
    path = tmp_path / "inbox.db"
    box = Inbox(path)
    store = KeyStore(tmp_path / "keys.json")
    key, _ = store.create("subscriber", Scopes(toolsets=["inbox"], profiles=["default"]))
    now = time.time()
    allowed = True
    definition = mcp_events.SelectorDefinition(
        frozenset({"item"}), lambda keys: keys["item"].startswith("item_"),
        lambda *_: True, lambda *_: allowed,
        {name: mcp_events.EventDefinition({}, lambda data: data == {"status": "ok"}) for name in (NAME, OTHER)},
    )
    monkeypatch.setitem(mcp_events.SELECTORS, "item", definition)
    for sub_id, item, name in [("match", "item_a", NAME), ("wrong_key", "item_b", NAME),
                               ("wrong_type", "item_a", OTHER)]:
        box.upsert_subscription(subscription_id=sub_id, owner_key_id=key.id,
                                key_fingerprint=owner_fingerprint(key.hash),
                                callback_url="https://callback.invalid/hook", signing_secret=SECRET,
                                expires_at=now + 600, now=now, selector_kind="item",
                                selector_keys={"item": item}, event_types=(name,))
    stamp = "2026-01-01T00:00:00Z"

    def enqueue(identity):
        with box._session() as db:
            row = db.execute("INSERT INTO events(ts,source,kind,summary,origin,event_identity,event_selectors,event_payload) "
                             "VALUES(?, 'hermes', ?, '', 'mcp_event', ?, ?, ?)",
                             (stamp, NAME, identity, '{"item":{"item":"item_a"}}', '{"status":"ok"}'))
            box._enqueue_typed_event(db, row.lastrowid, now)

    enqueue("evt_first")
    sent = []

    def post(url, body, headers, **kwargs):
        sent.append((json.loads(body), headers["X-MCP-Subscription-Id"]))
        return 200, b""

    worker = DeliveryWorker(Inbox(path), store, post=post, clock=lambda: now)
    assert worker.tick() and not worker.tick()
    assert sent == [({"eventId": "evt_first", "name": NAME, "timestamp": stamp,
                      "data": {"status": "ok"}, "cursor": None}, "match")]
    allowed = False
    enqueue("evt_second")
    assert worker.tick() and not worker.tick()
    assert len(sent) == 1
    with box._session() as db:
        assert [r[0] for r in db.execute("SELECT outcome FROM delivery_receipts ORDER BY event_id")] == [
            "delivered", "cancelled"]
