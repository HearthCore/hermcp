"""Exact selectors reuse the existing signed delivery pipeline."""
import json
import time
from datetime import datetime, timezone

import pytest

from hermcp.adapters.mcp_events_service import EventsService
from hermcp.registry import Principal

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
    stamp = datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")

    def enqueue(identity, observed_at=now):
        return box.append_typed_event(name=NAME, identity=identity, observed_at=observed_at,
                                      selectors={"item": {"item": "item_a"}}, payload={"status": "ok"})

    event_id = enqueue("first")
    assert enqueue("first", now + 1) == event_id
    assert box.poll(include_older=True)["events"] == []
    sent = []

    def post(url, body, headers, **kwargs):
        sent.append((json.loads(body), headers["X-MCP-Subscription-Id"]))
        return 200, b""

    worker = DeliveryWorker(Inbox(path), store, post=post, clock=time.time)
    assert worker.tick() and not worker.tick()
    assert sent == [({"eventId": event_id, "name": NAME, "timestamp": stamp,
                      "data": {"status": "ok"}, "cursor": None}, "match")]
    allowed = False
    enqueue("evt_second")
    assert worker.tick() and not worker.tick()
    assert len(sent) == 1
    with box._session() as db:
        assert [r[0] for r in db.execute("SELECT outcome FROM delivery_receipts ORDER BY event_id")] == [
            "delivered", "cancelled"]


def test_typed_retention_does_not_shorten_run_subscription_renewal(tmp_path, monkeypatch):
    box = Inbox(tmp_path / "inbox.db", max_events=2)
    store = KeyStore(tmp_path / "keys.json")
    key, _ = store.create("subscriber", Scopes(toolsets=["inbox"], profiles=["default"]))
    principal = Principal(key.id, key.name, key.scopes)
    sent = []

    def post(url, body, headers, **kwargs):
        sent.append(json.loads(body))
        return 200, body

    service = EventsService(box, store, post=post)
    box.add_watch(run_id="run_A", profile="default", session_id="session", key_id=key.id, key_name=key.name)
    params = {"name": mcp_events.RUN_SETTLED, "arguments": {"run_id": "run_A", "profile": "default"},
              "delivery": {"mode": "webhook", "url": "https://callback.invalid/hook", "secret": SECRET}}
    sub_id = service.subscribe(principal, params)["id"]
    terminal = box.push_system(kind="run_finished", summary="done", run_id="run_A", profile="default",
                               requester=key.name, dedupe_key="run_A:done")
    box.update_watch("run_A", last_status="completed", done=True)
    worker = DeliveryWorker(box, store, post=post)
    assert worker.tick()
    assert sent[-1]["name"] == mcp_events.RUN_SETTLED

    monkeypatch.setitem(mcp_events.SELECTORS, "item", mcp_events.SelectorDefinition(
        frozenset({"item"}), lambda _: True, lambda *_: True, lambda *_: True,
        {NAME: mcp_events.EventDefinition({}, lambda data: data == {"status": "ok"})},
    ))
    typed_params = {"selector": {"kind": "item", "keys": {"item": "item_a"}}, "eventTypes": [NAME],
                    "delivery": params["delivery"]}
    service.subscribe(principal, typed_params)
    now = time.time()
    typed_ids = [box.append_typed_event(name=NAME, identity=item, observed_at=now,
                                        selectors={"item": {"item": item}}, payload={"status": "ok"})
                 for item in ("item_a", "item_b", "item_c", "item_d")]

    assert service.subscribe(principal, params)["id"] == sub_id
    assert [event["id"] for event in box.poll(include_older=True)["events"]] == [terminal["id"]]
    with box._session() as db:
        assert [row[0] for row in db.execute(
            "SELECT event_identity FROM events WHERE origin='mcp_event' ORDER BY id"
        )] == [typed_ids[0], typed_ids[-1]]
    assert worker.tick() and not worker.tick()
    assert sent[-1]["eventId"] == typed_ids[0]


def test_rpc_requires_exact_selector_and_explicit_types(tmp_path, monkeypatch):
    box = Inbox(tmp_path / "inbox.db")
    store = KeyStore(tmp_path / "keys.json")
    key, _ = store.create("subscriber", Scopes(toolsets=["inbox"], profiles=["default"]))
    principal = Principal(key.id, key.name, key.scopes)
    allowed = True
    checks = []

    def authorize(inbox, record, keys, types, now):
        checks.append((record.id, keys, types))
        return allowed

    # ``item`` is the required key; ``variant`` is this kind's one optional filter key, which only
    # the kind's own validator accepts (exactly one exact value, no wildcard). Any other key is not
    # the kind's business and must stay rejected by the shared layer.
    monkeypatch.setitem(mcp_events.SELECTORS, "item", mcp_events.SelectorDefinition(
        frozenset({"item"}),
        lambda keys: (keys["item"].startswith("item_") and keys.get("variant", "v1") in ("v1", "v2")
                      and set(keys) <= {"item", "variant"}),
        authorize, lambda *_: False,
        {name: mcp_events.EventDefinition({}, lambda _: False) for name in (NAME, OTHER)},
    ))

    def post(url, body, headers, **kwargs):
        return 200, body

    service = EventsService(box, store, post=post)
    params = {"selector": {"kind": "item", "keys": {"item": "item_a"}}, "eventTypes": [OTHER, NAME],
              "delivery": {"mode": "webhook", "url": "https://callback.invalid/hook", "secret": SECRET}}
    # Look the entry up by event name: the catalog's position depends on which slices are
    # registered, so a positional index would silently assert about another slice's event.
    catalog = {event["name"]: event for event in service.list(principal)["events"]}
    assert catalog[NAME]["selectorKinds"] == ["item"]
    for overrides in ({"eventTypes": []}, {"eventTypes": [mcp_events.RUN_SETTLED]},
                      {"selector": {"kind": "item", "keys": {"item": "item_*"}}},
                      # A key the kind does not declare stays rejected, with or without the variant.
                      {"selector": {"kind": "item", "keys": {"item": "item_a", "extra": "x"}}},
                      {"selector": {"kind": "item", "keys": {"item": "item_a", "extra": "x", "variant": "v1"}}},
                      # The optional key's value is the kind's business: a wildcard or unknown value fails.
                      {"selector": {"kind": "item", "keys": {"item": "item_a", "variant": "v*"}}},
                      {"selector": {"kind": "item", "keys": {"item": "item_a", "variant": "v3"}}},
                      {"selector": {"kind": "unknown", "keys": {"item": "item_a"}}}):
        with pytest.raises(ValueError):
            service.subscribe(principal, {**params, **overrides})
    assert not checks
    sub_id = service.subscribe(principal, params)["id"]
    assert checks == [(key.id, {"item": "item_a"}, tuple(sorted([NAME, OTHER])))] * 2
    assert service.subscribe(principal, {**params, "eventTypes": [NAME, OTHER]})["id"] == sub_id
    # The kind's optional filter key is a selector variant, not a second subscription: it reaches
    # the kind's own validator and is stored as its own exact key set.
    variant = {"selector": {"kind": "item", "keys": {"item": "item_a", "variant": "v2"}}, "eventTypes": [NAME],
               "delivery": params["delivery"]}
    variant_id = service.subscribe(principal, variant)["id"]
    assert variant_id != sub_id
    assert checks[-2:] == [(key.id, {"item": "item_a", "variant": "v2"}, (NAME,))] * 2
    assert json.loads(box.get_subscription(variant_id, owner_key_id=key.id)["selector_keys"]) == {
        "item": "item_a", "variant": "v2"}
    allowed = False
    with pytest.raises(PermissionError):
        service.subscribe(principal, params)
    assert service.unsubscribe(principal, params) == {}
    assert box.get_subscription(sub_id, owner_key_id=key.id) is None
