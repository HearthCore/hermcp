"""Subscription ledger tests: migration, durability, ownership and current-key revalidation."""
import time

import pytest

from hermcp.adapters.inbox_store import Inbox
from hermcp.adapters.subscriptions import bind_subscription, owner_fingerprint, revalidate_subscription
from hermcp.keys import KeyStore
from hermcp.scopes import Scopes
from hermcp.registry import ToolError


def _key(tmp_path, *, profiles=None, expires=None):
    store = KeyStore(tmp_path / "keys.json")
    rec, _ = store.create("subscriber", Scopes(toolsets=["inbox"], profiles=profiles or ["default"]), expires=expires)
    return store, rec


def _watch(box, key, *, run="run_A", profile="default"):
    box.add_watch(run_id=run, profile=profile, session_id="session", key_id=key.id, key_name=key.name)


def test_fresh_and_upgraded_migration_is_idempotent(tmp_path):
    old = tmp_path / "old.db"
    Inbox(old)
    with __import__("sqlite3").connect(old) as db:
        db.execute("DROP TABLE subscriptions")
    box = Inbox(old)
    with box._session() as db:
        assert {r[1] for r in db.execute("PRAGMA table_info(subscriptions)")} >= {
            "id", "run_id", "profile", "owner_key_id", "key_fingerprint", "callback_url", "signing_secret", "expires_at"}
    Inbox(old)
    assert (old.stat().st_mode & 0o777) == 0o600


def test_upsert_durable_stable_id_and_owner_scoped_unsubscribe(tmp_path):
    box, key = Inbox(tmp_path / "inbox.db"), _key(tmp_path)[1]
    _watch(box, key)
    args = dict(subscription_id="sub_stable", run_id="run_A", profile="default", owner_key_id=key.id,
                key_fingerprint="a" * 64, callback_url="https://callback.invalid/hook", signing_secret="whsec_fake",
                expires_at=time.time() + 600)
    assert box.upsert_subscription(**args) == "sub_stable"
    box.upsert_subscription(**{**args, "callback_url": "https://callback.invalid/new"})
    reopened = Inbox(tmp_path / "inbox.db")
    row = reopened.get_subscription("sub_stable", owner_key_id=key.id)
    assert row["callback_url"].endswith("/new") and row["id"] == "sub_stable"
    assert reopened.get_subscription("sub_stable", owner_key_id="other") is None
    assert not reopened.unsubscribe("sub_stable", owner_key_id="other")
    assert reopened.unsubscribe("sub_stable", owner_key_id=key.id)
    assert reopened.get_subscription("sub_stable", owner_key_id=key.id) is None


def test_terminal_watch_accepts_retained_event_and_outbox_is_durable_deduped(tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    keys, key = _key(tmp_path)
    _watch(box, key)
    sub = dict(subscription_id="sub_terminal", run_id="run_A", profile="default", owner_key_id=key.id,
               key_fingerprint=owner_fingerprint(key.hash), callback_url="https://callback.invalid/hook",
               signing_secret="whsec_fake", expires_at=time.time() + 600)
    event = box.push_system(kind="run_finished", summary="private output must not enter payload", run_id="run_A",
                            profile="default", requester=key.name, dedupe_key="run_A:done")
    box.update_watch("run_A", last_status="completed", done=True)
    assert bind_subscription(box, key, run_id="run_A", profile="default", callback_url=sub["callback_url"],
                              signing_secret=sub["signing_secret"], expires_at=sub["expires_at"],
                              subscription_id=sub["subscription_id"])
    row = box.get_subscription("sub_terminal", owner_key_id=key.id)
    assert revalidate_subscription(row, keys, box)
    assert box.enqueue_terminal_deliveries(event["id"]) == 0
    reopened = Inbox(tmp_path / "inbox.db")
    with reopened._session() as db:
        out = db.execute("SELECT payload,state,attempts FROM event_outbox WHERE subscription_id=? AND event_id=?",
                         ("sub_terminal", event["id"])).fetchone()
    assert out["state"] == "pending" and out["attempts"] == 0
    assert out["payload"] == '{"run_id":"run_A","profile":"default","status":"completed"}'
    assert "private output" not in out["payload"]
    assert not revalidate_subscription({**row, "expires_at": 0}, keys, reopened, now=time.time())
    keys.revoke(key.id)
    assert not revalidate_subscription(row, keys, reopened)


def test_pending_outbox_survives_unsubscribe_and_cascades_no_pending_loss(tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    keys, key = _key(tmp_path)
    _watch(box, key)
    event = box.push_system(kind="run_finished", summary="done", run_id="run_A", profile="default",
                            requester=key.name, dedupe_key="run_A:done")
    box.update_watch("run_A", last_status="completed", done=True)
    assert box.enqueue_terminal_deliveries(event["id"]) == 0
    assert bind_subscription(box, key, run_id="run_A", profile="default", callback_url="https://callback.invalid/hook",
                             signing_secret="whsec_fake", expires_at=time.time() + 600, subscription_id="sub_keep")
    reopened = Inbox(tmp_path / "inbox.db")
    assert reopened.unsubscribe("sub_keep", owner_key_id=key.id)
    assert not reopened.unsubscribe("sub_keep", owner_key_id=key.id)
    row = reopened.get_subscription("sub_keep", owner_key_id=key.id, include_unsubscribed=True)
    assert row and row["unsubscribed_at"]
    assert not revalidate_subscription(row, keys, reopened)
    with reopened._session() as db:
        assert db.execute("SELECT 1 FROM event_outbox WHERE subscription_id='sub_keep'").fetchone()
        assert db.execute("SELECT unsubscribed_at FROM subscriptions WHERE id='sub_keep'").fetchone()[0] is not None



def test_existing_cascade_schema_migrates_without_losing_pending_delivery(tmp_path):
    import sqlite3

    path = tmp_path / "legacy.db"
    box = Inbox(path)
    keys, key = _key(tmp_path)
    _watch(box, key)
    box.upsert_subscription(subscription_id="sub_legacy", run_id="run_A", profile="default", owner_key_id=key.id,
                           key_fingerprint=owner_fingerprint(key.hash), callback_url="https://callback.invalid/hook",
                           signing_secret="whsec_fake", expires_at=time.time() + 600)
    event = box.push_system(kind="run_finished", summary="done", run_id="run_A", profile="default",
                            requester=key.name, dedupe_key="run_A:done")
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("CREATE TABLE old_outbox (subscription_id TEXT REFERENCES subscriptions(id) ON DELETE CASCADE, "
                   "event_id INTEGER REFERENCES events(id) ON DELETE CASCADE, payload TEXT NOT NULL, "
                   "state TEXT NOT NULL, attempts INTEGER NOT NULL, next_attempt_at REAL NOT NULL, "
                   "created_at REAL NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY(subscription_id,event_id))")
        db.execute("INSERT INTO old_outbox SELECT ?,?, '{}','pending',0,?,?,?", ("sub_legacy", event["id"], time.time(), time.time(), time.time()))
        db.execute("ALTER TABLE event_outbox RENAME TO fresh_outbox")
        db.execute("ALTER TABLE old_outbox RENAME TO event_outbox")
        db.execute("DROP TABLE fresh_outbox")
    migrated = Inbox(path)
    with migrated._session() as db:
        assert db.execute("PRAGMA foreign_key_list(event_outbox)").fetchall() == []
        assert db.execute("SELECT 1 FROM event_outbox WHERE subscription_id='sub_legacy'").fetchone()
        assert db.execute("PRAGMA foreign_key_list(subscriptions)").fetchall() == []
    assert migrated.unsubscribe("sub_legacy", owner_key_id=key.id)
    with migrated._session() as db:
        assert db.execute("SELECT 1 FROM event_outbox WHERE subscription_id='sub_legacy'").fetchone()



def test_exact_watch_owner_profile_and_alias_rejection(tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    keys, key = _key(tmp_path)
    _watch(box, key)
    sub = dict(owner_key_id=key.id, key_fingerprint=owner_fingerprint(key.hash), profile="default",
               run_id="run_A", expires_at=time.time() + 300)
    assert revalidate_subscription(sub, keys, box)
    assert not revalidate_subscription({**sub, "owner_key_id": key.name}, keys, box)
    assert not revalidate_subscription({**sub, "profile": "other"}, keys, box)
    assert not revalidate_subscription({**sub, "run_id": "run_B"}, keys, box)
    assert not revalidate_subscription({**sub, "expires_at": 0}, keys, box)
    with pytest.raises(ToolError):
        box.upsert_subscription(subscription_id="sub_bad", run_id="run_A", profile="other", owner_key_id=key.id,
                                key_fingerprint="a" * 64, callback_url="https://x.invalid", signing_secret="hidden",
                                expires_at=time.time() + 100)


def test_missing_disabled_expired_rotated_and_scope_revoked_fail_closed(tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    keys, key = _key(tmp_path)
    _watch(box, key)
    sub = dict(owner_key_id=key.id, key_fingerprint=owner_fingerprint(key.hash), profile="default", run_id="run_A",
               expires_at=time.time() + 300)
    assert revalidate_subscription(sub, keys, box)
    assert not revalidate_subscription({**sub, "owner_key_id": "missing"}, keys, box)
    with keys._write_lock():
        keys._keys[key.id].disabled = True
        keys._save()
    assert not revalidate_subscription(sub, keys, box)
    with keys._write_lock():
        keys._keys[key.id].disabled = False
        keys._keys[key.id].expires = time.time() - 1
        keys._save()
    assert not revalidate_subscription(sub, keys, box)
    with keys._write_lock():
        keys._keys[key.id].expires = None
        keys._keys[key.id].hash = "f" * 64
        keys._save()
    assert not revalidate_subscription(sub, keys, box)
    with keys._write_lock():
        keys._keys[key.id].hash = key.hash
        keys._keys[key.id].scopes = Scopes(toolsets=["status"], profiles=["default"])
        keys._save()
    assert not revalidate_subscription(sub, keys, box)


def test_bind_requires_profile_and_inbox_scope(tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    _, key = _key(tmp_path, profiles=["default"])
    _watch(box, key)
    assert bind_subscription(box, key, run_id="run_A", profile="default", callback_url="https://x.invalid",
                             signing_secret="whsec_private", expires_at=time.time() + 300, subscription_id="sub_a")
    assert not bind_subscription(box, key, run_id="run_A", profile="elsewhere", callback_url="https://x.invalid",
                                 signing_secret="whsec_private", expires_at=time.time() + 300, subscription_id="sub_b")
