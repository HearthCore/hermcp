"""Subscription ledger tests: migration, durability, ownership and current-key revalidation."""
import json
import time

import pytest

from hermcp.adapters.inbox_store import Inbox
from hermcp.adapters.mcp_events_worker import DeliveryWorker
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



@pytest.mark.parametrize("cascade", [True, False], ids=["slice-1-cascade", "pre-selector"])
def test_legacy_schema_migrates_and_delivers_pending_run_event(tmp_path, cascade):
    import sqlite3

    path = tmp_path / "legacy.db"
    keys, key = _key(tmp_path)
    now = time.time()
    # Exercise both the Slice-1 cascade schema and the last run-only schema before selectors.
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, source TEXT NOT NULL, "
                   "kind TEXT NOT NULL, summary TEXT NOT NULL, ref TEXT, severity TEXT NOT NULL DEFAULT 'info', "
                   "acked INTEGER NOT NULL DEFAULT 0, acked_at TEXT, pushed_by TEXT, run_id TEXT, profile TEXT, "
                   "origin TEXT, dedupe_key TEXT)")
        db.execute("CREATE TABLE watches (run_id TEXT PRIMARY KEY, profile TEXT NOT NULL, session_id TEXT, "
                   "key_id TEXT NOT NULL, key_name TEXT NOT NULL, started_at REAL NOT NULL, expires_at REAL NOT NULL, "
                   "done INTEGER NOT NULL DEFAULT 0, done_at REAL, last_status TEXT)")
        watch_fk = " REFERENCES watches(run_id) ON DELETE CASCADE" if cascade else ""
        sub_fk = " REFERENCES subscriptions(id) ON DELETE CASCADE" if cascade else ""
        event_fk = " REFERENCES events(id) ON DELETE CASCADE" if cascade else ""
        db.execute(f"CREATE TABLE subscriptions (id TEXT PRIMARY KEY, run_id TEXT NOT NULL{watch_fk}, "  # noqa: S608
                   "profile TEXT NOT NULL, owner_key_id TEXT NOT NULL, key_fingerprint TEXT NOT NULL, "
                   "callback_url TEXT NOT NULL, signing_secret TEXT NOT NULL, expires_at REAL NOT NULL, "
                   "created_at REAL NOT NULL, updated_at REAL NOT NULL, UNIQUE(run_id, owner_key_id))")
        db.execute(f"CREATE TABLE event_outbox (subscription_id TEXT NOT NULL{sub_fk}, "  # noqa: S608
                   f"event_id INTEGER NOT NULL{event_fk}, payload TEXT NOT NULL, "
                   "state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL NOT NULL, "
                   "created_at REAL NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY(subscription_id,event_id))")
        db.execute("INSERT INTO watches VALUES('run_A','default','session',?,?,?, ?,1,?, 'completed')",
                   (key.id, key.name, now - 100, now + 1000, now - 10))
        db.execute("INSERT INTO events(ts,source,kind,summary,run_id,profile,origin,dedupe_key) "
                   "VALUES('2026-01-01T00:00:00Z','hermes','run_finished','done','run_A','default','watcher','done')")
        event_id = db.execute("SELECT id FROM events").fetchone()[0]
        db.execute("INSERT INTO subscriptions VALUES('sub_legacy','run_A','default',?,?,?, ?,?, ?,?)",
                   (key.id, owner_fingerprint(key.hash), "https://callback.invalid/hook", "whsec_" + "YWFh" * 8,
                    now + 600, now, now))
        db.execute("INSERT INTO event_outbox VALUES('sub_legacy',?,?,'pending',0,?,?,?)",
                   (event_id, '{"run_id":"run_A","profile":"default","status":"completed"}', now, now, now))
        if not cascade:
            db.execute("ALTER TABLE subscriptions ADD COLUMN unsubscribed_at REAL")
            db.execute("ALTER TABLE subscriptions ADD COLUMN revocation_generation INTEGER NOT NULL DEFAULT 0")
            db.execute("ALTER TABLE event_outbox ADD COLUMN lease_token TEXT")
            db.execute("ALTER TABLE event_outbox ADD COLUMN lease_until REAL")
            db.execute("ALTER TABLE event_outbox ADD COLUMN admitted_at REAL")
            db.execute("ALTER TABLE event_outbox ADD COLUMN revocation_generation INTEGER NOT NULL DEFAULT 0")
            db.execute("UPDATE subscriptions SET revocation_generation=2")
            db.execute("UPDATE event_outbox SET revocation_generation=2")
        db.commit()
    migrated = Inbox(path)
    with migrated._session() as db:
        assert db.execute("PRAGMA foreign_key_list(subscriptions)").fetchall() == []
        assert db.execute("SELECT state FROM event_outbox WHERE subscription_id='sub_legacy'").fetchone()[0] == "pending"
    row = migrated.get_subscription("sub_legacy", owner_key_id=key.id, now=now)
    assert (row["selector_kind"], row["selector_keys"], row["event_types"]) == (
        "run", '{"profile":"default","run_id":"run_A"}', '["hermes.run.settled"]')
    sent = []

    def post(url, body, headers, **kwargs):
        sent.append((url, headers["X-MCP-Subscription-Id"], json.loads(body)))
        return 200, b""

    worker = DeliveryWorker(Inbox(path), keys, clock=lambda: now, post=post)
    assert worker.tick() and not worker.tick()
    assert sent == [("https://callback.invalid/hook", "sub_legacy", {
        "eventId": "evt_b697741ca47bfdadb716ada4e1ce10adaf61ce541c64ac50bf7610b9da6261d4",
        "name": "hermes.run.settled", "timestamp": "2026-01-01T00:00:00Z",
        "data": {"run_id": "run_A", "profile": "default", "status": "completed"}, "cursor": None,
    })]
    with migrated._session() as db:
        receipt = db.execute("SELECT outcome,attempts,response_code FROM delivery_receipts "
                             "WHERE subscription_id='sub_legacy' AND event_id=?", (event_id,)).fetchone()
        assert receipt is not None and tuple(receipt) == ("delivered", 1, 200)
    migrated.settle_watches(now=now + 9 * 86400)
    reopened = Inbox(path)
    with reopened._session() as db:
        assert db.execute("SELECT 1 FROM subscriptions WHERE id='sub_legacy'").fetchone()
        assert db.execute("SELECT 1 FROM event_outbox WHERE subscription_id='sub_legacy' AND event_id=?", (event_id,)).fetchone()
    assert reopened.terminal_event("run_A") is not None


def test_event_retention_and_capacity_preserve_pending_terminal_identity(tmp_path):
    box = Inbox(tmp_path / "retention.db", retention_days=0.00001, max_events=1)
    keys, key = _key(tmp_path)
    _watch(box, key)
    box.upsert_subscription(subscription_id="sub_pending", run_id="run_A", profile="default", owner_key_id=key.id,
                            key_fingerprint=owner_fingerprint(key.hash), callback_url="https://callback.invalid/hook",
                            signing_secret="whsec_fake", expires_at=time.time() + 600)
    terminal = box.push_system(kind="run_finished", summary="done", run_id="run_A", profile="default",
                               requester=key.name, dedupe_key="run_A:done")
    box.update_watch("run_A", last_status="completed", done=True)
    assert box.enqueue_terminal_deliveries(terminal["id"]) == 0  # already atomically inserted on settlement
    for n in range(3):
        box.push_system(kind="noise", summary=f"pressure {n}", run_id=f"noise-{n}", profile="default",
                        requester=key.name, dedupe_key=f"noise:{n}")
    with box._session() as db:
        assert db.execute("SELECT id FROM events WHERE id=?", (terminal["id"],)).fetchone()
        row = db.execute("SELECT payload,state FROM event_outbox WHERE subscription_id='sub_pending' "
                         "AND event_id=?", (terminal["id"],)).fetchone()
    assert row and row["state"] == "pending"
    assert row["payload"] == '{"run_id":"run_A","profile":"default","status":"completed"}'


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
