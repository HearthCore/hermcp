"""One-run persistent subscription primitives; no protocol or network exposure."""
from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any

from ..keys import KeyStore

_DOMAIN = b"hermcp:mcp-events:owner-key:v1\0"


def owner_fingerprint(key_hash: str) -> str:
    """Domain-separated SHA-256 over the full current stored digest."""
    return hashlib.sha256(_DOMAIN + key_hash.encode("ascii")).hexdigest()


def revalidate_key(subscription: dict[str, Any], keys: KeyStore, *, now: float | None = None):
    """Return the exact still-eligible key generation; caller checks the ledger separately."""
    now = time.time() if now is None else now
    key_id = subscription.get("owner_key_id")
    if not isinstance(key_id, str) or not key_id:
        return None
    try:
        record = keys.get(key_id)
    except Exception:  # noqa: BLE001 - fail closed on missing/unreadable store
        return None
    if record.id != key_id or record.disabled or record.expired(now):
        return None
    expected = subscription.get("key_fingerprint", "")
    if not isinstance(expected, str) or not hmac.compare_digest(owner_fingerprint(record.hash), expected):
        return None
    if subscription.get("selector_kind", "run") == "run":
        profile, run_id = subscription.get("profile"), subscription.get("run_id")
        if not isinstance(profile, str) or not isinstance(run_id, str) or not record.scopes.profile_allowed(profile):
            return None
    if (("inbox" not in record.scopes.toolsets and "*" not in record.scopes.toolsets) or
            any(name in record.scopes.deny_tools for name in ("inbox_poll", "events/list", "events/subscribe"))):
        return None
    if subscription.get("expires_at", 0) <= now or subscription.get("unsubscribed_at"):
        return None
    return record


def revalidate_subscription(subscription: dict[str, Any], keys: KeyStore, inbox, *, now: float | None = None):
    """Return current record iff exact key generation, scopes, profile and watched run match."""
    now = time.time() if now is None else now
    record = revalidate_key(subscription, keys, now=now)
    if record is None:
        return None
    key_id, profile, run_id = record.id, subscription["profile"], subscription["run_id"]
    watch = inbox.get_watch(run_id)
    if (not watch or watch.get("run_id") != run_id or watch.get("profile") != profile or
            watch.get("key_id") != key_id or
            subscription.get("expires_at", 0) <= now or subscription.get("unsubscribed_at")):
        return None
    if not record.scopes.profile_allowed(profile):
        return None
    if "inbox" not in record.scopes.toolsets and "*" not in record.scopes.toolsets:
        return None
    if not watch.get("done") and watch.get("expires_at", 0) > now:
        return record
    # Beyond the watch TTL only a persisted terminal event may be delivered; the
    # original owner/profile and independent subscription/key TTLs must still match.
    terminal = inbox.terminal_event(run_id)
    return record if terminal and terminal["profile"] == profile else None


def bind_subscription(store, record, *, run_id: str, profile: str, callback_url: str,
                      signing_secret: str, expires_at: float, subscription_id: str, now: float | None = None,
                      include_context: bool = False):
    """Persist an already-authorized one-run subscription without exposing its signing secret."""
    now = time.time() if now is None else now
    if record.disabled or record.expired(now) or not record.scopes.profile_allowed(profile):
        return False
    if ("inbox" not in record.scopes.toolsets and "*" not in record.scopes.toolsets or
            any(name in record.scopes.deny_tools for name in ("inbox_poll", "events/list", "events/subscribe"))):
        return False
    return store.upsert_subscription(subscription_id=subscription_id, run_id=run_id, profile=profile,
                                     owner_key_id=record.id, key_fingerprint=owner_fingerprint(record.hash),
                                     callback_url=callback_url, signing_secret=signing_secret,
                                     expires_at=expires_at, now=now, include_context=include_context)
