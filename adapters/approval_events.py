"""Approval event slice (#131): opt-in MCP Events for the existing approval ledger.

Approval events are notifications only. They never approve, deny, execute or re-open anything:
the approval policy, the decision protocol and every answer path stay exactly where they were.
The producer reads the persisted approval row and appends one typed ledger event per real state
transition, so a retry or a re-fired prompt cannot produce a second event.

Payloads carry identifiers and the decision enum only. The approval's command text, rationale,
summary sentence, user id and chat are deliberately never copied into an event.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import sys
import time
from typing import Any

log = logging.getLogger(__name__)


def _shared():
    """The shared primitives module, resolved at call time.

    `mcp_events` installs this module's registrations at its own import end. Importing it here at
    module top would race a half-initialised module whenever this one is imported first, so the
    already-loaded module is looked up instead of imported.
    """
    # Relative to this package: Hermes' plugin loader imports it as ``hermes_plugins.hermcp``, not ``hermcp``.
    return sys.modules[f"{__package__}.mcp_events"]

REQUESTED = "hermes.approval.requested"
DECIDED = "hermes.approval.decided"
CANCELLED = "hermes.approval.cancelled"
EXPIRED = "hermes.approval.expired"
EVENT_NAMES = (REQUESTED, DECIDED, CANCELLED, EXPIRED)

# The fixed decision vocabulary of the existing ledger (see inbox_store.state_for_decision).
APPROVED = ("approved", "approve", "allow", "allowed", "accept", "accepted", "yes")
DENIED = ("denied", "deny", "smart_deny", "smart_deny_all", "reject", "rejected", "no")
CANCELLED_BY_HUMAN = ("cancelled", "canceled", "notify_failed")
# `timeout`, `unknown`, an empty choice and anything unrecognised all mean "nobody answered".
DECISIONS = frozenset(APPROVED + DENIED + CANCELLED_BY_HUMAN + ("timeout", "unknown"))

SESSION_SELECTOR = "approval_session"
ID_SELECTOR = "approval_id"
SELECTOR_KINDS = (SESSION_SELECTOR, ID_SELECTOR)
MAX_ID = 256

_IDENTIFIER = {"type": "string", "minLength": 1, "maxLength": MAX_ID}
_DECISION = {"type": "string", "enum": sorted(DECISIONS)}


def _schema(description: str, *, decision: bool = False) -> dict:
    """Payload schema. `timestamp` travels in the signed envelope, not duplicated inside `data`."""
    properties = {"approval_id": _IDENTIFIER, "profile": _IDENTIFIER, "session_id": _IDENTIFIER,
                  "event_type": {"type": "string", "const": description}}
    required = ["approval_id", "profile", "session_id", "event_type"]
    if decision:
        properties["decision"] = _DECISION
        required.append("decision")
    return {"description": description, "inputSchema": {"type": "object",
        "description": "Pass either approval_id alone, or profile and session_id together; never all three.",
        "properties": {"approval_id": _IDENTIFIER, "profile": _IDENTIFIER, "session_id": _IDENTIFIER},
        "minProperties": 1, "maxProperties": 2, "dependentRequired": {"profile": ["session_id"], "session_id": ["profile"]},
        "additionalProperties": False},
        "payloadSchema": {"type": "object", "properties": properties, "required": required,
                          "additionalProperties": False}}


def _validator(name: str):
    """Reject extra fields, foreign event names and anything that is not a bare identifier."""
    required = {"approval_id", "profile", "session_id", "event_type"}
    if name == DECIDED:
        required.add("decision")

    def validate(payload: dict) -> bool:
        return (isinstance(payload, dict) and set(payload) == required
                and payload["event_type"] == name
                and all(isinstance(payload[f], str) and 0 < len(payload[f]) <= MAX_ID
                        for f in required - {"decision"})
                and (name != DECIDED or payload["decision"] in DECISIONS))
    return validate


def events() -> dict:
    """The event definitions of this slice, built once on first use."""
    shared = _shared()
    return {
        REQUESTED: shared.EventDefinition(_schema(REQUESTED), _validator(REQUESTED)),
        DECIDED: shared.EventDefinition(_schema(DECIDED, decision=True), _validator(DECIDED)),
        CANCELLED: shared.EventDefinition(_schema(CANCELLED), _validator(CANCELLED)),
        EXPIRED: shared.EventDefinition(_schema(EXPIRED), _validator(EXPIRED)),
    }


def _clean(value: Any) -> str | None:
    """A selector identifier, or None when the ledger value is absent or unusable."""
    return value if isinstance(value, str) and 0 < len(value) <= MAX_ID and "*" not in value else None


def _dropped(row: Any) -> list[str]:
    """Which of the row's identifiers make it unaddressable (empty when the row can be addressed)."""
    return [f for f in ("approval_id", "profile", "session_id") if _clean(row[f]) is None]


def _validate_selector(keys: dict) -> bool:
    if set(keys) == {"approval_id"}:
        return _clean(keys["approval_id"]) is not None
    return set(keys) == {"profile", "session_id"} and all(_clean(keys[k]) is not None for k in keys)


def _owned(record, profile: str, session_id: str | None) -> bool:
    """Profile-scoped ownership: the key must be allowed for the approval's profile.

    And it must hold the approvals scope (issue #159): an approval is approval content whether it is
    read through the inbox or subscribed to as an event, so a key without the scope can neither
    subscribe nor receive one — there is no profile-only path into these events.
    """
    if getattr(record.scopes, "approvals", False) is not True:
        return False
    return record.scopes.profile_allowed(profile) and (session_id is None or _clean(session_id) is not None)


def authorize_subscribe(inbox, record, keys, event_types, now) -> bool:
    """Subscribe-time check: the key must own the selector's profile right now."""
    if not _validate_selector(keys) or not event_types or not set(event_types) <= set(EVENT_NAMES):
        return False
    if "approval_id" in keys:
        # An exact approval id is only addressable by a key that owns its profile; the ledger row
        # is read here, never invented, and a missing row is not an authorization.
        row = _approval_row(inbox, keys["approval_id"])
        return row is not None and _owned(record, _clean(row["profile"]) or "", _clean(row["session_id"]))
    return _owned(record, keys["profile"], keys["session_id"])


def authorize_delivery(inbox, record, keys, event_name, payload, now) -> bool:
    """Delivery-time recheck under the admission lock: bounded local reads, no writes, no network."""
    definitions = events()
    if not isinstance(payload, dict) or event_name not in definitions or not definitions[event_name].validate_payload(payload):
        return False
    if payload["event_type"] != event_name or not _owned(record, payload["profile"], payload["session_id"]):
        return False
    if "approval_id" in keys:
        return payload["approval_id"] == keys["approval_id"]
    return payload["profile"] == keys["profile"] and payload["session_id"] == keys["session_id"]


def _approval_row(inbox, approval_id: str) -> sqlite3.Row | None:
    with inbox._session() as db:
        return db.execute("SELECT profile,session_id FROM events WHERE approval_id=? AND approval_key IS NOT NULL "
                          "ORDER BY id DESC LIMIT 1", (approval_id,)).fetchone()


def _event_for(row: Any, event_name: str, decision: str | None = None) -> dict | None:
    """The minimal payload of one transition, or None when the row cannot be addressed safely."""
    approval_id = _clean(row["approval_id"])
    profile = _clean(row["profile"])
    session_id = _clean(row["session_id"])
    if approval_id is None or profile is None or session_id is None:
        return None
    payload = {"approval_id": approval_id, "profile": profile, "session_id": session_id,
               "event_type": event_name}
    if event_name == DECIDED:
        if decision not in DECISIONS:
            return None
        payload["decision"] = decision
    return payload


def _selectors(row: Any) -> dict[str, dict]:
    """Both exact selector kinds the ledger row can be addressed by."""
    selectors = {SESSION_SELECTOR: {"profile": _clean(row["profile"]), "session_id": _clean(row["session_id"])}}
    approval_id = _clean(row["approval_id"])
    if approval_id is not None:
        selectors[ID_SELECTOR] = {"approval_id": approval_id}
    return {kind: keys for kind, keys in selectors.items() if all(v is not None for v in keys.values())}


def _source_survives(db: sqlite3.Connection, row: Any) -> bool:
    """Whether the approval row this event describes is still in the ledger."""
    return db.execute("SELECT 1 FROM events WHERE id=? AND approval_key IS NOT NULL",
                      (row["id"],)).fetchone() is not None


def _discard(db: sqlite3.Connection, event_id: str) -> None:
    """Remove an event whose source row did not survive the append, inside the same transaction."""
    db.execute("DELETE FROM event_outbox WHERE event_id IN (SELECT id FROM events WHERE dedupe_key=?)",
               ("mcp:" + event_id,))
    db.execute("DELETE FROM events WHERE dedupe_key=?", ("mcp:" + event_id,))


def _pin_source(db: sqlite3.Connection, row: Any) -> None:
    """Keep a waiting approval row out of the legacy retention sweep.

    `_rotate` skips only rows with a *pending* outbox entry, and a waiting approval row has none of
    its own: the `requested` event it produced is delivered and closed. Without the pin, the next
    append above `max_events` takes the oldest legacy row -- the approval itself -- and its answer
    can then never be emitted. The entry is the ledger's own "do not sweep" marker, so it must be
    `pending`; `subscription_id` is empty, which no subscription owns, and `claim_delivery` joins
    `subscriptions`, so the delivery worker never leases it.

    The pin is taken when the row starts waiting and only released in the terminal emit, so a row that
    opened before the budget filled is protected too -- not only one that opened after it.
    """
    db.execute("INSERT OR IGNORE INTO event_outbox(subscription_id,event_id,payload,state,attempts,"
               "next_attempt_at,created_at,updated_at,revocation_generation) "
               "VALUES('',?,'','pending',0,0,0,0,0)", (row["id"],))


def _unpin_source(db: sqlite3.Connection, row: Any) -> None:
    """Drop the pin once the approval is no longer waiting: a settled row follows ordinary retention."""
    db.execute("DELETE FROM event_outbox WHERE subscription_id='' AND event_id=?", (row["id"],))


def pin_waiting(inbox, db: sqlite3.Connection, row: Any) -> None:
    """Pin a waiting approval row for as long as it waits (called by the ledger's open path)."""
    if row is not None and row["approval_state"] == "waiting":
        _pin_source(db, row)


def _emit(inbox, db: sqlite3.Connection, row: Any, event_name: str, observed_at: float,
          decision: str | None = None) -> str | None:
    """Append one transition in its own write transaction; never let an event break the ledger."""
    payload = _event_for(row, event_name, decision)
    selectors = _selectors(row)
    if payload is None or not selectors:
        # No event rather than an unaddressable one -- but say so: a silently missing event is what
        # made the first review round expensive to diagnose.
        log.warning("approval event %s not emitted for approval_key=%r: unusable identifier(s) %s",
                    event_name, row["approval_key"], ", ".join(_dropped(row)) or "none")
        return None
    identity = json.dumps([row["approval_key"], event_name], separators=(",", ":"))
    try:
        if db.in_transaction:
            return _append(inbox, db, row, event_name, identity, observed_at, selectors, payload)
        db.execute("BEGIN IMMEDIATE")
        try:
            event_id = _append(inbox, db, row, event_name, identity, observed_at, selectors, payload)
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")
        return event_id
    except (ValueError, sqlite3.Error):  # noqa: BLE001 - a notification must never fail the approval write
        return None


def _append(inbox, db: sqlite3.Connection, row: Any, event_name: str, identity: str, observed_at: float,
            selectors: dict, payload: dict) -> str | None:
    """One append. A waiting row is pinned; a terminal transition releases the pin first.

    The release happens *before* the append so the legacy sweep the append triggers may take the
    settled row -- ordinary retention -- while the event that describes it is already durable. The
    append itself never sweeps the source row of a waiting approval, because that row is pinned.
    """
    waiting = row["approval_state"] == "waiting"
    if waiting:
        _pin_source(db, row)
    else:
        _unpin_source(db, row)
    event_id = inbox.append_typed_event(name=event_name, identity=identity, observed_at=observed_at,
                                        selectors=selectors, payload=payload, db=db)
    if not _source_survives(db, row):
        # A row opened before the pin existed can still be swept by the append; no event then.
        _discard(db, event_id)
        return None
    return event_id


def emit_requested(inbox, db: sqlite3.Connection, row: Any, observed_at: float | None = None) -> str | None:
    """A new approval row reached `waiting`. A refreshed prompt of the same row emits nothing."""
    return _emit(inbox, db, row, REQUESTED, time.time() if observed_at is None else observed_at)


def emit_settled(inbox, db: sqlite3.Connection, row: Any, observed_at: float | None = None) -> str | None:
    """A waiting approval left `waiting`: approved/denied -> decided, cancelled -> cancelled, else expired."""
    state = row["approval_state"]
    decision = row["approval_decision"] if isinstance(row["approval_decision"], str) else None
    if state == "cancelled" or decision in CANCELLED_BY_HUMAN:
        name = CANCELLED
    elif state in ("approved", "denied"):
        name = DECIDED
    else:
        name = EXPIRED
    return _emit(inbox, db, row, name, time.time() if observed_at is None else observed_at,
                 decision if name == DECIDED else None)


def emit_run_closed(inbox, db: sqlite3.Connection, row: Any, state: str,
                    observed_at: float | None = None) -> str | None:
    """`close_run_approvals` closed a still-waiting approval because its run ended."""
    name = CANCELLED if state == "cancelled" else EXPIRED
    return _emit(inbox, db, row, name, time.time() if observed_at is None else observed_at)


def registrations() -> dict[str, Any]:
    """The `SELECTORS` entries this slice owns; the shared module imports and installs them."""
    shared = _shared()
    definitions = events()
    return {
        SESSION_SELECTOR: shared.SelectorDefinition(
            frozenset({"profile", "session_id"}), _validate_selector, authorize_subscribe,
            authorize_delivery, dict(definitions)),
        ID_SELECTOR: shared.SelectorDefinition(
            frozenset({"approval_id"}), _validate_selector, authorize_subscribe,
            authorize_delivery, dict(definitions)),
    }
