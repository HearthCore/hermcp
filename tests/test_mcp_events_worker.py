"""Durable delivery, retry, lease recovery and authorization without real network I/O."""
import base64
import hashlib
import hmac
import json
import time

import pytest

from hermcp.adapters.inbox_store import Inbox
from hermcp.adapters.mcp_events_worker import DeliveryWorker, MAX_ATTEMPTS
from hermcp.adapters.subscriptions import bind_subscription, owner_fingerprint
from hermcp.keys import KeyStore
from hermcp.scopes import Scopes


SECRET = "whsec_" + base64.b64encode(b"synthetic-worker-key-for-tests-only").decode()


def setup_delivery(tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    keys = KeyStore(tmp_path / "keys.json")
    key, _ = keys.create("test", Scopes(toolsets=["inbox"], profiles=["default"]))
    box.add_watch(run_id="run_test", profile="default", session_id="session", key_id=key.id, key_name=key.name)
    now = time.time()
    bind_subscription(box, key, run_id="run_test", profile="default",
                      callback_url="https://callback.invalid/hook", signing_secret=SECRET,
                      subscription_id="sub_test", now=now, expires_at=now + 1000)
    box.push_system(kind="run_finished", summary="never in payload", run_id="run_test", profile="default",
                    requester=key.name, dedupe_key="done")
    box.update_watch("run_test", last_status="completed", done=True)
    return box, keys, key, [time.time() + 1]


def receipt(box):
    with box._session() as db:
        return dict(db.execute("SELECT * FROM delivery_receipts").fetchone())


def test_retry_restart_stable_identity_and_signed_body(tmp_path):
    box, keys, _key, now = setup_delivery(tmp_path)
    sent = []

    def post(url, body, headers, **options):
        sent.append((url, body, headers, options))
        return (503 if len(sent) == 1 else 204), b""

    work = DeliveryWorker(box, keys, post=post, clock=lambda: now[0])
    assert work.tick()
    assert not work.tick()
    now[0] += 6
    reopened = Inbox(box.path)
    work = DeliveryWorker(reopened, keys, post=post, clock=lambda: now[0])
    assert work.tick()
    assert not work.tick()
    assert receipt(reopened)["outcome"] == "delivered"
    assert receipt(reopened)["attempts"] == 2
    assert sent[0][1] == sent[1][1]
    assert sent[0][2]["webhook-id"] == sent[1][2]["webhook-id"]
    assert sent[0][2]["webhook-timestamp"] != sent[1][2]["webhook-timestamp"]
    for _url, body, headers, _ in sent:
        assert json.loads(body)["data"] == {"run_id": "run_test", "profile": "default", "status": "completed"}
        assert b"never in payload" not in body
        data = b".".join((headers["webhook-id"].encode(), headers["webhook-timestamp"].encode(), body))
        assert headers["webhook-signature"] == "v1," + base64.b64encode(
            hmac.digest(base64.b64decode(SECRET[6:]), data, hashlib.sha256)).decode()


def test_crash_recovery_and_stale_lease_cannot_settle(tmp_path):
    box, keys, _key, now = setup_delivery(tmp_path)
    first = box.claim_delivery(now=now[0], lease_s=2)
    assert first and first["attempts"] == 1
    other = Inbox(box.path)
    assert other.claim_delivery(now=now[0] + 1) is None
    now[0] += 3
    second = other.claim_delivery(now=now[0])
    assert second["attempts"] == 2
    assert first["lease_token"] != second["lease_token"]
    assert not box.finish_delivery(first, now=now[0], outcome="delivered")
    assert other.finish_delivery(second, now=now[0], outcome="delivered", response_code=200)
    assert receipt(other)["attempts"] == 2


@pytest.mark.parametrize("reason", ["revoked", "unsubscribed", "expired", "rotated", "scope"])
def test_delivery_fails_closed(tmp_path, reason):
    box, keys, key, now = setup_delivery(tmp_path)
    if reason == "revoked":
        keys.revoke(key.id)
    elif reason == "unsubscribed":
        box.unsubscribe("sub_test", owner_key_id=key.id)
    elif reason == "expired":
        now[0] += 1001
    elif reason == "rotated":
        with keys._write_lock():
            keys._keys[key.id].hash = "f" * 64
            keys._save()
    else:
        with keys._write_lock():
            keys._keys[key.id].scopes = Scopes(toolsets=["status"])
            keys._save()

    def post(*args, **kwargs):
        pytest.fail("Unauthorized callback attempted")

    assert DeliveryWorker(box, keys, post=post, clock=lambda: now[0]).tick()
    assert receipt(box)["outcome"] == "cancelled"


def test_retries_bounded(tmp_path):
    box, keys, _key, now = setup_delivery(tmp_path)
    work = DeliveryWorker(box, keys, post=lambda *args, **kw: (503, b""), clock=lambda: now[0])
    for _ in range(MAX_ATTEMPTS):
        assert work.tick()
        now[0] += 61 if _ < 3 else 301
    assert receipt(box)["outcome"] == "failed"
    assert receipt(box)["attempts"] == MAX_ATTEMPTS
    assert not work.tick()


def test_expiry_settles_and_enqueues_once_across_connections(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    box = Inbox(tmp_path / "inbox.db", watch_ttl_s=1)
    keys = KeyStore(tmp_path / "keys.json")
    key, _ = keys.create("test", Scopes(toolsets=["inbox"], profiles=["default"]))
    now = time.time()
    box.add_watch(run_id="run_expired", profile="default", session_id="session", key_id=key.id, key_name=key.name)
    bind_subscription(box, key, run_id="run_expired", profile="default",
                      callback_url="https://callback.invalid/hook", signing_secret=SECRET,
                      subscription_id="sub_expired", now=now, expires_at=now + 100)
    other = Inbox(box.path)
    expired_at = now + 2
    barrier = Barrier(2)

    def settle(ledger):
        barrier.wait(timeout=3)
        return ledger.settle_watches(now=expired_at)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(settle, ledger) for ledger in (box, other)]
        assert sorted(f.result(timeout=5) for f in futures) == [0, 1]
    assert box.get_watch("run_expired")["last_status"] == "expired"
    terminal = box.terminal_event("run_expired")
    assert terminal["kind"] == "run_lost"
    # A worker that had fetched a terminal response before settlement cannot create a second event.
    assert other.push_system(kind="run_finished", summary="late", run_id="run_expired", profile="default",
                             requester=key.name, dedupe_key="run_expired:run_finished") is None
    other.update_watch("run_expired", last_status="completed", done=True)
    assert box.get_watch("run_expired")["last_status"] == "expired"
    with box._session() as db:
        assert db.execute("SELECT COUNT(*) FROM event_outbox WHERE subscription_id='sub_expired'").fetchone()[0] == 1
    sent = []

    def post(_url, body, _headers, **_options):
        sent.append(json.loads(body))
        return 204, b""

    assert DeliveryWorker(other, keys, post=post, clock=lambda: expired_at).tick()
    assert sent[0]["data"] == {"run_id": "run_expired", "profile": "default", "status": "lost"}
    assert receipt(box)["outcome"] == "delivered"


def _mutate_delivery_auth(reason, box, keys, key):
    if reason == "unsubscribe":
        assert box.unsubscribe("sub_test", owner_key_id=key.id)
    elif reason == "revoke":
        keys.revoke(key.id)
    elif reason == "rotate":
        keys.rotate(key.id)
    elif reason == "scope":
        keys.update_scopes(key.id, Scopes(toolsets=["status"]))


@pytest.mark.parametrize("reason", ["unsubscribe", "revoke", "rotate", "scope"])
def test_revocation_wins_before_durable_admission(tmp_path, monkeypatch, reason):
    from hermcp.adapters import mcp_events

    box, keys, key, now = setup_delivery(tmp_path)
    peer_box, peer_keys = Inbox(box.path), KeyStore(keys.path)
    original = mcp_events.signed_delivery

    def sign_then_revoke(*args, **kwargs):
        value = original(*args, **kwargs)
        # Separate SQLite connection and KeyStore: authorization changed after the initial
        # validation/preparation, before admission. No bytes may be sent on the old generation.
        _mutate_delivery_auth(reason, peer_box, peer_keys, key)
        return value

    monkeypatch.setattr(mcp_events, "signed_delivery", sign_then_revoke)

    def post(*args, **kwargs):
        pytest.fail("Revocation won before admission")

    assert DeliveryWorker(box, keys, post=post, clock=lambda: now[0]).tick()
    assert receipt(peer_box)["outcome"] == "cancelled"
    with peer_box._session() as db:
        assert db.execute("SELECT admitted_at FROM event_outbox").fetchone()[0] is None


@pytest.mark.parametrize("reason", ["unsubscribe", "revoke", "rotate", "scope"])
@pytest.mark.parametrize("status", [204, 503])
def test_admission_wins_but_revocation_prevents_retry(tmp_path, reason, status):
    box, keys, key, now = setup_delivery(tmp_path)
    peer_box, peer_keys = Inbox(box.path), KeyStore(keys.path)
    sent = []

    def post(*args, **kwargs):
        # The admission has committed before post() starts. Mutating through an independent
        # KeyStore/Inbox here also proves neither lock is held during the network send.
        with peer_box._session() as db:
            assert db.execute("SELECT admitted_at FROM event_outbox").fetchone()[0] == now[0]
        _mutate_delivery_auth(reason, peer_box, peer_keys, key)
        sent.append(True)
        return status, b""

    work = DeliveryWorker(box, keys, post=post, clock=lambda: now[0])
    assert work.tick() and sent == [True]
    assert receipt(peer_box)["outcome"] == ("delivered" if status == 204 else "cancelled")
    now[0] += 500
    assert not work.tick() and sent == [True]


def _refresh_delivery(box, key, now, secret=SECRET):
    assert bind_subscription(box, key, run_id="run_test", profile="default",
                             callback_url="https://callback.invalid/hook", signing_secret=secret,
                             subscription_id="sub_test", now=now, expires_at=now + 1200)


def test_refresh_during_admitted_failure_retries_with_fresh_signature(tmp_path):
    box, keys, key, now = setup_delivery(tmp_path)
    peer = Inbox(box.path)
    new_key = b"synthetic-refreshed-webhook-secret"
    new_secret = "whsec_" + base64.b64encode(new_key).decode()
    original = box.get_subscription("sub_test", owner_key_id=key.id, now=now[0])
    sent = []

    def post(url, body, headers, **options):
        sent.append((body, headers))
        if len(sent) == 1:
            # Separate connection; this proves no ledger lock spans HTTP.
            _refresh_delivery(peer, key, now[0], new_secret)
            refreshed = peer.get_subscription("sub_test", owner_key_id=key.id, now=now[0])
            assert refreshed["revocation_generation"] == original["revocation_generation"]
            assert refreshed["signing_secret"] == new_secret
            return 503, b""
        return 204, b""

    work = DeliveryWorker(box, keys, post=post, clock=lambda: now[0])
    assert work.tick()
    with peer._session() as db:
        assert db.execute("SELECT COUNT(*) FROM delivery_receipts").fetchone()[0] == 0
        assert tuple(db.execute("SELECT state,attempts FROM event_outbox").fetchone()) == ("pending", 1)
    assert not work.tick()
    now[0] += 6
    reopened = Inbox(box.path)
    assert DeliveryWorker(reopened, keys, post=post, clock=lambda: now[0]).tick()
    assert receipt(reopened)["outcome"] == "delivered"
    assert receipt(reopened)["attempts"] == 2
    assert sent[0][0] == sent[1][0]
    assert sent[0][1]["webhook-id"] == sent[1][1]["webhook-id"]
    for (body, headers), signing_key in zip(sent, (base64.b64decode(SECRET[6:]), new_key)):
        data = b".".join((headers["webhook-id"].encode(), headers["webhook-timestamp"].encode(), body))
        assert headers["webhook-signature"] == "v1," + base64.b64encode(
            hmac.digest(signing_key, data, hashlib.sha256)).decode()


@pytest.mark.parametrize("timing", ["during_post", "after_retry"])
@pytest.mark.parametrize("replacement", ["unsubscribe", "rotate"])
def test_replacement_generation_cannot_resume_old_delivery(tmp_path, timing, replacement):
    box, keys, key, now = setup_delivery(tmp_path)
    peer_box, peer_keys = Inbox(box.path), KeyStore(keys.path)
    original = box.get_subscription("sub_test", owner_key_id=key.id, now=now[0])
    sent = []

    def replace_subscription():
        if replacement == "unsubscribe":
            assert peer_box.unsubscribe("sub_test", owner_key_id=key.id)
        else:
            peer_keys.rotate(key.id)
        _refresh_delivery(peer_box, peer_keys.get(key.id), now[0])
        replaced = peer_box.get_subscription("sub_test", owner_key_id=key.id, now=now[0])
        assert replaced["revocation_generation"] > original["revocation_generation"]

    def post(*args, **kwargs):
        sent.append(True)
        if timing == "during_post":
            replace_subscription()
        return 503, b""

    work = DeliveryWorker(box, keys, post=post, clock=lambda: now[0])
    assert work.tick() and sent == [True]
    if timing == "after_retry":
        replace_subscription()
    now[0] += 6
    reopened = Inbox(box.path)
    later = DeliveryWorker(reopened, keys, post=post, clock=lambda: now[0])
    assert later.tick() == (timing == "after_retry")
    assert receipt(reopened)["outcome"] == "cancelled"
    assert not later.tick()
    assert sent == [True]


def test_continuous_refresh_does_not_reset_retry_budget(tmp_path):
    box, keys, key, now = setup_delivery(tmp_path)

    def post(*args, **kwargs):
        _refresh_delivery(box, key, now[0])
        return 503, b""

    work = DeliveryWorker(box, keys, post=post, clock=lambda: now[0])
    for _ in range(MAX_ATTEMPTS):
        assert work.tick()
        now[0] += 301
    assert receipt(box)["outcome"] == "failed"
    assert receipt(box)["attempts"] == MAX_ATTEMPTS
    assert not work.tick()


def test_resume_interrupted_revocation_generation_migration(tmp_path):
    box, keys, key, now = setup_delivery(tmp_path)
    assert box.unsubscribe("sub_test", owner_key_id=key.id)
    # Simulate interruption between column creation and backfill on a legacy
    # unsubscribed row, while an older generation's delivery is still pending.
    with box._session() as db:
        db.execute("UPDATE subscriptions SET revocation_generation=0 WHERE id='sub_test'")
    reopened = Inbox(box.path)
    unsubscribed = reopened.get_subscription("sub_test", owner_key_id=key.id, now=now[0],
                                            include_unsubscribed=True)
    assert unsubscribed["revocation_generation"] == 1
    _refresh_delivery(reopened, key, now[0])

    def post(*args, **kwargs):
        pytest.fail("Interrupted migration revived an unsubscribed delivery")

    assert DeliveryWorker(Inbox(box.path), keys, post=post, clock=lambda: now[0]).tick()
    assert receipt(reopened)["outcome"] == "cancelled"


def test_filtered_selector_delivers_only_its_own_variant(tmp_path, monkeypatch):
    """A subscription with the kind's optional filter key matches only that exact variant.

    The contract's status variant: an event is filed under the plain required keys and, when it
    carries a target status, under the filtered variant as well. A filtered subscription must
    receive the variant it asked for and nothing else; a plain subscription keeps exact equality.
    """
    from hermcp.adapters import mcp_events

    name = "hermes.test.changed"
    box = Inbox(tmp_path / "inbox.db")
    keys = KeyStore(tmp_path / "keys.json")
    key, _ = keys.create("test", Scopes(toolsets=["inbox"], profiles=["default"]))
    now = time.time()
    monkeypatch.setitem(mcp_events.SELECTORS, "item", mcp_events.SelectorDefinition(
        frozenset({"item"}),
        lambda k: k["item"].startswith("item_") and k.get("variant") in (None, "v1", "v2")
        and set(k) <= {"item", "variant"},
        lambda *_: True, lambda *_: True,
        {name: mcp_events.EventDefinition({}, lambda data: data == {"status": "ok"})},
    ))
    for sub_id, selector in (("plain", {"item": "item_a"}),
                             ("filtered", {"item": "item_a", "variant": "v2"}),
                             ("other_variant", {"item": "item_a", "variant": "v1"})):
        box.upsert_subscription(subscription_id=sub_id, owner_key_id=key.id,
                                key_fingerprint=owner_fingerprint(key.hash),
                                callback_url="https://callback.invalid/hook", signing_secret=SECRET,
                                expires_at=now + 600, now=now, selector_kind="item",
                                selector_keys=selector, event_types=(name,))
    # Filed under the filtered variant only (what a status-filtered producer does).
    filtered_id = box.append_typed_event(name=name, identity="filtered", observed_at=now,
                                         selectors={"item": {"item": "item_a", "variant": "v2"}},
                                         payload={"status": "ok"})
    # Filed under the plain required keys (a producer with no target status).
    plain_id = box.append_typed_event(name=name, identity="plain", observed_at=now,
                                      selectors={"item": {"item": "item_a"}}, payload={"status": "ok"})
    sent = []

    def post(url, body, headers, **kwargs):
        sent.append((json.loads(body)["eventId"], headers["X-MCP-Subscription-Id"]))
        return 200, b""

    worker = DeliveryWorker(Inbox(box.path), keys, post=post, clock=lambda: now + 1)
    while worker.tick():
        pass
    assert sorted(sent) == sorted([(filtered_id, "filtered"), (plain_id, "plain")])
    # `other_variant` never got an outbox row (the fan-out is exact), so it has no receipt at all:
    # the filter is enforced at filing time, not by a delivery-time rejection.
    with box._session() as db:
        assert db.execute("SELECT 1 FROM event_outbox WHERE subscription_id='other_variant'").fetchone() is None
