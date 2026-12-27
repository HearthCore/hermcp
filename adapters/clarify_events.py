"""Clarification lifecycle events (#205): ``hermes.clarify.requested`` and its terminal peers.

Same slice rules as the approval slice (#131): these are NOTIFICATIONS. Nothing here answers a
clarification, grants permission or starts a turn — ``clarify_answer`` is the only answer path, and
it writes no event itself. The producer observes, once per real state transition, and appends one
typed event to the existing Ledger; the existing outbox/subscription machinery fans it out.

What an event carries, and what it must never carry:

* identifiers only: the stable request identity (``clarify_id``), the execution generation, the
  profile, the run and its session, and the *verified* origin chain (ids and types, bounded);
* no question text, no options, no agent output, no transcript, no ancestor content — a subscriber
  reads those through the scoped discovery surface (``chat_run_status`` / ``clarify_pending`` with
  the ``clarify`` scope), never from the event stream.

Two selector kinds, both exact and opt-in:

* ``clarify_request`` (``clarify_id``) — one clarification;
* ``session_source`` (``session_id``) — clarifications raised anywhere in the chain of that native
  session: the session itself, its proven compression continuations, its verified delegating parents
  and their continuations. This is how a *parent-chat observer* subscribes; it is an explicit
  subscription, distinct from native ancestry, and it never widens a key's authorization (every
  delivery still re-checks profile + approvals/clarify scopes in :func:`authorize_delivery`).
"""
from __future__ import annotations

import json
import logging
import sys
import time
from typing import Any

log = logging.getLogger(__name__)

REQUESTED = "hermes.clarify.requested"
ANSWERED = "hermes.clarify.answered"
SKIPPED = "hermes.clarify.skipped"
EXPIRED = "hermes.clarify.expired"
CANCELLED = "hermes.clarify.cancelled"
EVENT_NAMES = (REQUESTED, ANSWERED, SKIPPED, EXPIRED, CANCELLED)
TERMINAL = {ANSWERED: "answered", SKIPPED: "skipped", EXPIRED: "expired", CANCELLED: "cancelled"}

ID_SELECTOR = "clarify_request"
SESSION_SELECTOR = "session_source"
MAX_ID = 256
MAX_CHAIN = 24  # bounded origin chain in one payload

_IDENTIFIER = {"type": "string", "minLength": 1, "maxLength": MAX_ID}
_CHAIN_LINK = {"type": "object",
               "properties": {"type": {"type": "string", "enum": ["run", "session", "named_chat", "workstream",
                                                                "card"]},
                              "id": _IDENTIFIER, "verified": {"type": "boolean"}},
               "required": ["type", "id", "verified"], "additionalProperties": False}
_STATUS = {"type": "string", "enum": ["requested", "answered", "skipped", "expired", "cancelled"]}
_CHAIN = {"type": "array", "items": _CHAIN_LINK, "maxItems": MAX_CHAIN}


def _shared():
    """The shared primitives module, resolved at call time (see approval_events._shared)."""
    return sys.modules[f"{__package__}.mcp_events"]


def _schema(name: str) -> dict:
    status = "requested" if name == REQUESTED else TERMINAL[name]
    properties = {
        "clarify_id": _IDENTIFIER, "profile": _IDENTIFIER, "session_id": _IDENTIFIER, "run_id": _IDENTIFIER,
        "execution_generation": {"type": "integer", "minimum": 0},
        "status": {"type": "string", "const": status},
        "chain": _CHAIN,
        "origin_status": {"type": "string", "enum": ["verified", "partial", "unverified"]},
        "event_type": {"type": "string", "const": name},
    }
    required = ["clarify_id", "profile", "session_id", "run_id", "status", "event_type"]
    return {"description": name,
            "inputSchema": {"type": "object", "description": "Subscribe by clarify_id, or by session_id (chain).",
                            "properties": {"clarify_id": _IDENTIFIER, "session_id": _IDENTIFIER},
                            "minProperties": 1, "maxProperties": 1, "additionalProperties": False},
            "payloadSchema": {"type": "object", "properties": properties, "required": required,
                              "additionalProperties": False}}


def _validator(name: str):
    status = "requested" if name == REQUESTED else TERMINAL[name]
    required = {"clarify_id", "profile", "session_id", "run_id", "status", "event_type"}
    optional = {"execution_generation", "chain", "origin_status"}

    def validate(payload: dict) -> bool:
        if not isinstance(payload, dict) or not required <= set(payload) <= required | optional:
            return False
        if payload["event_type"] != name or payload["status"] != status:
            return False
        if not all(isinstance(payload[f], str) and 0 < len(payload[f]) <= MAX_ID
                   for f in ("clarify_id", "profile", "session_id", "run_id")):
            return False
        gen = payload.get("execution_generation")
        if gen is not None and (type(gen) is not int or gen < 0):
            return False
        if "origin_status" in payload and payload["origin_status"] not in ("verified", "partial", "unverified"):
            return False
        chain = payload.get("chain")
        if chain is not None:
            if not isinstance(chain, list) or len(chain) > MAX_CHAIN:
                return False
            for link in chain:
                if (not isinstance(link, dict) or set(link) != {"type", "id", "verified"}
                        or not isinstance(link["id"], str) or not 0 < len(link["id"]) <= MAX_ID
                        or type(link["verified"]) is not bool
                        or link["type"] not in ("run", "session", "named_chat", "workstream", "card")):
                    return False
        return True
    return validate


def events() -> dict:
    shared = _shared()
    try:
        return {name: shared.EventDefinition(_schema(name), _validator(name)) for name in EVENT_NAMES}
    except TypeError as exc:  # a build of `mcp_events` without `EventDefinition`: say so, do not invent one
        raise RuntimeError("clarify events need the #124 MCP Events primitives") from exc


def _clean(value: Any) -> str | None:
    return value if isinstance(value, str) and 0 < len(value) <= MAX_ID and "*" not in value else None


def _validate_selector(keys: dict) -> bool:
    return _validate_id_selector(keys) or _validate_session_selector(keys)


def _validate_id_selector(keys) -> bool:
    return isinstance(keys, dict) and set(keys) == {"clarify_id"} and _clean(keys["clarify_id"]) is not None


def _validate_session_selector(keys) -> bool:
    return isinstance(keys, dict) and set(keys) == {"session_id"} and _clean(keys["session_id"]) is not None


# -- authorization -----------------------------------------------------------------------------------
def _text_scopes(record) -> bool:
    """A clarification is clarify content: the *read* scope is `clarify`, and `approvals` alone
    (which opens the discovery view) is not enough to receive the event stream of them."""
    return getattr(record.scopes, "clarify", False) is True


def _owned(record, profile: str) -> bool:
    return _text_scopes(record) and record.scopes.profile_allowed(profile)


def _chain_of_payload(payload: dict, db) -> list[dict] | None:
    return payload.get("chain") if isinstance(payload.get("chain"), list) else None


def _chain_contains(chain: list[dict] | None, session_id: str) -> bool | None:
    """True/False when the chain can decide; None when it is absent (unknown)."""
    if chain is None:
        return None
    return any(link.get("type") == "session" and link.get("id") == session_id for link in chain)


def _payload_of(inbox, clarify_id: str) -> tuple[dict | None, bool]:
    """(latest payload for that clarification, whether it is a *terminal* one) from the Ledger."""
    with inbox._session() as db:
        row = db.execute("SELECT kind,event_payload FROM events WHERE origin='mcp_event' AND kind IN "
                         "(?,?,?,?,?) AND json_extract(event_payload,'$.clarify_id')=? ORDER BY id DESC LIMIT 1",
                         (*EVENT_NAMES, clarify_id)).fetchone()
    if row is None:
        return None, False
    try:
        payload = json.loads(row["event_payload"])
    except (TypeError, ValueError):
        return None, False
    return payload, row["kind"] != REQUESTED


def authorize_subscribe(inbox, record, keys, event_types, now) -> bool:
    """Subscribe-time check: the key must hold the clarify scope for the selector's profile."""
    # Both selectors are keyed by their own key ("clarify_id" / "session_id"), not by the kind name.
    if not _validate_selector(keys) or not event_types or not set(event_types) <= set(EVENT_NAMES):
        return False
    if "clarify_id" in keys:
        payload, _ = _payload_of(inbox, keys["clarify_id"])
        if payload is None:
            return False                      # a missing clarification is not an authorization
        return _owned(record, payload["profile"])
    # session_source: the session must be known in one of the key's profiles through a recorded
    # event (the source we can read). The chain travels in the payload, so membership is checked
    # there, verified links first. An unknown session is not an authorization.
    with inbox._session() as db:
        rows = db.execute("SELECT event_payload FROM events WHERE origin='mcp_event' AND kind IN (?,?,?,?,?) "
                          "AND event_payload LIKE ? ORDER BY id DESC LIMIT 50",
                          (*EVENT_NAMES, f'%"{keys["session_id"]}"%')).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["event_payload"])
        except (TypeError, ValueError):
            continue
        if _chain_contains(_chain_of_payload(payload, None), keys["session_id"]) and _owned(record, payload["profile"]):
            return True
    return False


def authorize_delivery(inbox, record, keys, event_name, payload, now) -> bool:
    """Delivery-time recheck under the admission lock: bounded local checks, no writes, no network."""
    if (not isinstance(payload, dict) or event_name not in EVENT_NAMES
            or not events()[event_name].validate_payload(payload)):
        return False
    if payload["event_type"] != event_name or not _owned(record, payload["profile"]):
        return False
    if "clarify_id" in keys:
        return payload["clarify_id"] == keys["clarify_id"]
    # session_source: explicit subscription; matches any session in the event's own verified chain.
    return bool(_chain_contains(_chain_of_payload(payload, None), keys["session_id"]))


# -- producer ----------------------------------------------------------------------------------------
def _chain(payload: dict | None) -> list[dict]:
    """The bounded id-only chain that travels in the event (verified links first, hints after)."""
    if not isinstance(payload, dict) or payload.get("status") == "unverified":
        return []
    out = []
    for link in (payload.get("chain") or [])[:MAX_CHAIN]:
        if (isinstance(link, dict) and link.get("type") in ("run", "session", "named_chat", "workstream", "card")
                and _clean(link.get("id"))):
            out.append({"type": link["type"], "id": link["id"], "verified": link.get("verified") is True})
    hint = payload.get("root_hint")
    hints = [hint] if isinstance(hint, dict) else (hint if isinstance(hint, list) else [])
    for h in hints:
        if (isinstance(h, dict) and h.get("type") in ("named_chat", "workstream", "card", "run", "session")
                and _clean(h.get("id")) and len(out) < MAX_CHAIN):
            out.append({"type": h["type"], "id": h["id"], "verified": False})
    return out


def _payload(*, name: str, profile: str, run_id: str, session_id: str, clarify: dict, origin: dict) -> dict:
    status = "requested" if name == REQUESTED else TERMINAL[name]
    payload = {"clarify_id": clarify["request_id"], "profile": profile, "session_id": session_id,
               "run_id": run_id, "status": status, "event_type": name}
    gen = clarify.get("execution_generation")
    if type(gen) is int and gen >= 0:
        payload["execution_generation"] = gen
    if isinstance(origin, dict):
        if isinstance(origin.get("status"), str):
            payload["origin_status"] = origin["status"]
        chain = origin.get("chain") if origin.get("status") == "verified" or origin.get("status") == "partial" else []
        if chain:
            payload["chain"] = _chain(origin)
        elif origin.get("root_hint"):
            payload["chain"] = _chain(origin)
    return payload


def _selectors(*, clarify_id: str | None, session_id: str | None, chain: list[dict] | None) -> dict[str, dict]:
    """Exact selectors this event can be addressed by. Started *before* the append on purpose:
    the subscribe-side check reads the Ledger, so the event must be durable for a subscription to be
    accepted. Fan-out therefore includes subscribers that already exist."""
    out: dict[str, dict] = {}
    if _clean(clarify_id):
        out[ID_SELECTOR] = {"clarify_id": clarify_id}
    ids = []
    if _clean(session_id):
        ids.append(session_id)
    for link in chain or []:
        if link.get("type") == "session" and link.get("verified") and link["id"] not in ids:
            ids.append(link["id"])
    if ids:
        # One selector value can name only one session: the leaf session is the primary source, and
        # the full chain travels in the payload for the delivery-time ancestry check. An ancestor
        # observer subscribes by that ancestor's own session id (see docs/clarify-controls.md).
        out[SESSION_SELECTOR] = {"session_id": ids[0]}
    return out


MARK = "clarify_state"


def _record_state(db, identity: str, state: str) -> bool:
    """Claim one transition exactly once, in the source writer's transaction.

    The native ledger keeps no clarify row of its own; its prompt identity is short-lived, so
    comparing observed pending sets across ticks cannot tell "answered" from "replaced" reliably.
    One tiny watched table (`clarify_state`) fixes that: the first producer to see a transition wins
    the INSERT, every later observer of the same transition gets no row and emits nothing — that is
    what makes redelivery and re-observation structurally impossible instead of merely unlikely.
    """
    try:
        db.execute("CREATE TABLE IF NOT EXISTS clarify_state (identity TEXT PRIMARY KEY, state TEXT NOT NULL,"
                   " seen_at REAL NOT NULL)")
    except Exception:  # noqa: BLE001 - a ledger that cannot record the marker still emits once per observation
        return True
    cur = db.execute("INSERT OR IGNORE INTO clarify_state(identity,state,seen_at) VALUES(?,?,?)",
                     (identity, state, time.time()))
    return bool(cur.rowcount)


def emit(*, box, name: str, profile: str, run_id: str, session_id: str, clarify: dict, origin: dict,
         db=None) -> str | None:
    """Append one clarification transition to the Ledger (identity = clarify_id + event name).

    Never raises into the caller: an event that cannot be produced must not break the control call.
    ``db`` is the source writer's transaction when there is one (the answer path); otherwise the
    transition is claimed and appended in one of this module's own transactions. Required: which
    terminal state a prompt left in (answered / skipped / expired / cancelled) is only known to the
    observer that watched it leave, so the answer path and the run watcher each emit their own.
    """
    identity = json.dumps([clarify.get("request_id"), name], separators=(",", ":"))
    if db is not None:
        try:                                  # the claim happens first: it is the dedupe, not the event
            if not _record_state(db, identity, name):
                return None
        except Exception as exc:  # noqa: BLE001
            log.warning("clarify event %s: transition claim failed (%s)", name, type(exc).__name__)
            return None
        return _append(box, db, name, identity, profile, run_id, session_id, clarify, origin)
    try:
        with box._session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not _record_state(conn, identity, name):
                return None
            return _append(box, conn, name, identity, profile, run_id, session_id, clarify, origin)
    except Exception as exc:  # noqa: BLE001 - see docstring
        log.warning("clarify event %s could not be emitted: %s", name, type(exc).__name__)
        return None


def _append(box, db, name, identity, profile, run_id, session_id, clarify, origin) -> str | None:
    try:
        payload = _payload(name=name, profile=profile, run_id=run_id, session_id=session_id,
                           clarify=clarify, origin=origin)
        selectors = _selectors(clarify_id=clarify.get("request_id"), session_id=session_id,
                               chain=payload.get("chain"))
        if not selectors:
            log.warning("clarify event %s not emitted: no usable selector", name)
            return None
        return box.append_typed_event(name=name, identity=identity, observed_at=time.time(),
                                      selectors=selectors, payload=payload, db=db)
    except Exception as exc:  # noqa: BLE001 - see docstring
        log.warning("clarify event %s could not be emitted: %s", name, type(exc).__name__)
        return None


def registrations() -> dict[str, Any]:
    """The `SELECTORS` entries this slice owns; the shared module imports and installs them."""
    shared = _shared()
    definitions = events()
    return {
        ID_SELECTOR: shared.SelectorDefinition(frozenset({"clarify_id"}), _validate_id_selector,
                                               authorize_subscribe, authorize_delivery, dict(definitions)),
        SESSION_SELECTOR: shared.SelectorDefinition(frozenset({"session_id"}), _validate_session_selector,
                                                    authorize_subscribe, authorize_delivery, dict(definitions)),
    }
