"""Read-only delivery health of MCP event subscriptions (#267).

Everything here is derived from the existing outbox and receipts: no second event store and no polling.
Only fixed categories, counts, timestamps and the owner's own selector leave this module -- never a
callback URL, a signing secret, a response body or an exception text. A registered subscription is not a
delivery: `lastDeliveryAt` stays null until an endpoint answered 2xx.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

# The `lastError` categories of the MCP Events `deliveryStatus` object.
CONNECTION_REFUSED, TIMEOUT, TLS_ERROR = "connection_refused", "timeout", "tls_error"
HTTP_4XX, HTTP_5XX = "http_4xx", "http_5xx"
# An endpoint answering 410 rejects that one delivery on purpose: no retry, the subscription stays, no gap.
GONE = 410


def category(status: int | None, exc: Exception | None = None) -> str | None:
    """The category of one attempt, or None when it succeeded. Never carries the exception text out."""
    if type(status) is int:
        if 200 <= status < 300:
            return None
        if 400 <= status < 500:
            return HTTP_4XX
        return HTTP_5XX if status >= 500 else CONNECTION_REFUSED
    text = str(exc).lower() if exc is not None else ""
    if "timed out" in text:
        return TIMEOUT
    return TLS_ERROR if "tls" in text else CONNECTION_REFUSED


def utc(at: float | None) -> str | None:
    return None if at is None else datetime.fromtimestamp(at, timezone.utc).isoformat().replace("+00:00", "Z")


def summary(db: sqlite3.Connection, subscription_id: str) -> dict:
    """Counts and the last verified outcome of one subscription."""
    states = {(r["state"], r["retrying"]): r["n"] for r in db.execute(
        "SELECT state, attempts>0 AS retrying, COUNT(*) AS n FROM event_outbox WHERE subscription_id=? "
        "GROUP BY state, retrying", (subscription_id,))}

    def total(state, retrying=None):
        return sum(n for (s, r), n in states.items() if s == state and (retrying is None or bool(r) is retrying))

    last = db.execute("SELECT MAX(delivered_at) FROM delivery_receipts WHERE subscription_id=? "
                      "AND outcome='delivered'", (subscription_id,)).fetchone()[0]
    error = db.execute("SELECT last_error FROM event_outbox WHERE subscription_id=? AND last_error IS NOT NULL "
                       "AND updated_at>? ORDER BY updated_at DESC, event_id DESC LIMIT 1",
                       (subscription_id, last or 0)).fetchone()
    since = db.execute("SELECT MIN(failed_since) FROM event_outbox WHERE subscription_id=? AND updated_at>?",
                       (subscription_id, last or 0)).fetchone()[0]
    rejected = db.execute("SELECT COUNT(*) FROM delivery_receipts WHERE subscription_id=? AND outcome='failed' "
                          "AND response_code=?", (subscription_id, GONE)).fetchone()[0]
    return {
        "lastDeliveryAt": utc(last),
        "lastError": error[0] if error else None,
        "failedSince": utc(since),
        "counts": {"delivered": total("delivered"), "pending": total("pending", False),
                   "retrying": total("pending", True), "abandoned": total("failed") - rejected,
                   "rejected_410": rejected, "cancelled": total("cancelled")},
    }


def abandoned_since(db: sqlite3.Connection, subscription_id: str, since: float) -> bool:
    """Whether a delivery was given up after `since`: the endpoint never accepted it, so there is a gap."""
    return db.execute("SELECT 1 FROM delivery_receipts WHERE subscription_id=? AND outcome='failed' "
                      "AND delivered_at>? AND COALESCE(response_code,0)<>? LIMIT 1",
                      (subscription_id, since, GONE)).fetchone() is not None


def catchup_truncated(db: sqlite3.Connection, subscription_id: str, *, now: float,
                      retention_days: float) -> bool:
    """Whether the bounded catch-up of a new subscription left retained matching events out."""
    from . import session_return, workstream_events

    limits = {**dict.fromkeys(session_return.ROOT_KEYS, (session_return.UPDATED, session_return.CATCHUP)),
              workstream_events.KIND: (workstream_events.UPDATED, workstream_events.CATCHUP)}
    sub = db.execute("SELECT selector_kind,selector_keys FROM subscriptions WHERE id=?",
                     (subscription_id,)).fetchone()
    if sub is None or sub["selector_kind"] not in limits:
        return False
    name, cap = limits[sub["selector_kind"]]
    session_return.bind_reason_filter(db)          # events a `reasons` filter drops are not a gap (#268)
    wanted = session_return.REASON_SQL if name == session_return.UPDATED else "1"
    cutoff = datetime.fromtimestamp(now - retention_days * 86400, timezone.utc).isoformat(
        timespec="microseconds").replace("+00:00", "Z")
    found = db.execute(
        "SELECT COUNT(*) FROM (SELECT 1 FROM events e JOIN json_each(e.event_selectors) k "
        "JOIN subscriptions s ON s.selector_kind=k.key AND s.selector_keys=k.value "
        f"WHERE s.id=? AND e.origin='mcp_event' AND e.kind=? AND e.ts>=? AND {wanted} LIMIT ?)",  # noqa: S608
        (subscription_id, name, cutoff, cap + 1)).fetchone()[0]
    return found > cap


def selector(row: sqlite3.Row) -> dict:
    """The owner's own selector, as it subscribed it."""
    return {"kind": row["selector_kind"], "keys": json.loads(row["selector_keys"]),
            "eventTypes": json.loads(row["event_types"])}
