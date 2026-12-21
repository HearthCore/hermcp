"""Kanban card events (#132): exact ``{board, card_id}`` status and comment signals.

This module is the Kanban slice's producer, registration and authorization. It owns no store, no
watcher and no dispatcher: a transition is appended to the existing Inbox/Ledger through
:meth:`hermcp.adapters.inbox_store.Inbox.append_typed_event`, which fans it out atomically into the
existing signed outbox, and the existing :class:`~hermcp.adapters.mcp_events_worker.DeliveryWorker`
delivers it under the usual admission, retry and revocation rules.

Two event names, one exact selector kind (``kanban_card`` with the keys ``board`` and ``card_id``):

* ``hermes.kanban.task.status_changed`` — ``{board, card_id, from_status, to_status, timestamp}``.
  Only a real transition is emitted, and a subscription may narrow it to exact target statuses.
* ``hermes.kanban.task.comment_added`` — ``{board, card_id, comment_id, timestamp}`` and, only when
  the current key's profile scope may see it, ``author_id``. Never the comment body, never a command.

Where the events come from: Hermes' Kanban kernel already records every status landing and every
comment in the card's own ``task_events`` table. This slice does not poll that table. It reads the
row a write just created, at the write itself, and appends it to the ledger:

* :func:`emit_status_change` / :func:`emit_comment` are the two producer calls. They take the
  kernel's own ``task_events`` id (and, for a comment, the comment id), so retrying the same write
  produces the same ledger identity and nothing is emitted twice.
* :func:`hermes_kanban_hook` is the one adapter call the integration owner places at the native
  Kanban ingestion boundary. It is best effort and never raises, so a ledger problem cannot fail a
  card write. The status before the write is read from the board database, because the kernel's
  ``status`` event row does not carry it.

A write hermcp itself makes (``kanban_comment``) goes through the same producer call, so an MCP
comment and a native comment look identical to a subscriber.

Authorization is checked twice, against live state both times: when subscribing
(:func:`authorize_subscribe`) and immediately before delivery (:func:`authorize_delivery`, under the
delivery admission locks, local reads only). A card belongs to a profile through its ``assignee``; a
key restricted to profiles may only watch cards assigned to those profiles, and a comment author is
only included when the key may see that author's profile.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import mcp_events
from .inbox_store import Inbox

log = logging.getLogger("hermcp.events")

STATUS_CHANGED = "hermes.kanban.task.status_changed"
COMMENT_ADDED = "hermes.kanban.task.comment_added"
KIND = "kanban_card"
KEYS = frozenset({"board", "card_id"})
FILTER = "to_status"

# The board's own status vocabulary (hermes_cli.kanban_db); a transition to anything else is not a
# card status and is never emitted.
STATUSES = ("triage", "todo", "scheduled", "ready", "running", "blocked", "done", "review", "archived")
# Kernel event kinds that carry a status landing, mapped to the status they land in. ``None`` means
# the payload names it (``status`` / ``retry_status`` / ``resume_status``).
_KIND_STATUS: dict[str, str | None] = {
    "status": None,  # dashboard direct move: payload carries the landed status
    "promoted": "ready",  # dependency promotion
    "promoted_manual": "ready",
    "unblocked": None,  # payload carries the landed status
    "reclaimed": None,  # payload carries the retry status
    "completed": "done",
    "review_requested": "review",
    "review_reopened": "ready",
    "changes_requested": "ready",
    "blocked": "blocked",
    "scheduled": "scheduled",
    "archived": "archived",
    "created": "triage",
}
_PAYLOAD_STATUS = ("status", "retry_status", "resume_status")
# The kernel's comment event kind, and the payload key that names the comment row.
COMMENT_KIND = "commented"

_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,256}")


def _identifier(value: str) -> str:
    """Local copy of the shared identifier check: importing it at module load would create a cycle."""
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError("Invalid event identifier")
    return value


def _utc(observed_at: float) -> str:
    return datetime.fromtimestamp(observed_at, timezone.utc).isoformat().replace("+00:00", "Z")


# -- selector validation ------------------------------------------------------------------------
def validate_selector(keys: dict) -> bool:
    """Exact board slug and card id, plus an optional exact target-status filter.

    The filter is part of the selector identity (a subscription with it is a different subscription),
    so it is validated here and enforced by the shared fan-out, which matches the whole selector
    mapping against the event's own selectors.
    """
    if not isinstance(keys, dict) or not {"board", "card_id"} <= set(keys) <= {"board", "card_id", FILTER}:
        return False
    board, card_id = keys["board"], keys["card_id"]
    if not isinstance(board, str) or not isinstance(card_id, str):
        return False
    try:
        _identifier(board)
        _identifier(card_id)
    except ValueError:
        return False
    if board != board.strip().lower() or not 1 <= len(board) <= 64:
        return False
    if FILTER in keys:
        return keys[FILTER] in STATUSES
    return True


def filter_keys(keys: dict) -> dict:
    """The exact card keys of a selector, without the optional status filter."""
    return {k: keys[k] for k in ("board", "card_id")}


# -- payload validators -------------------------------------------------------------------------
def _exact(payload: Any, required: set[str], optional: set[str] | frozenset[str] = frozenset()) -> bool:
    if not isinstance(payload, dict) or not required <= set(payload) or not set(payload) <= required | optional:
        return False
    return all(isinstance(payload[k], str) and 0 < len(payload[k]) <= 256 for k in required)


def validate_status_payload(payload: Any) -> bool:
    if not _exact(payload, {"board", "card_id", "from_status", "to_status", "timestamp"}):
        return False
    if payload["from_status"] == payload["to_status"]:
        return False
    return payload["from_status"] in STATUSES and payload["to_status"] in STATUSES


def validate_comment_payload(payload: Any) -> bool:
    return _exact(payload, {"board", "card_id", "comment_id", "timestamp"}, {"author_id"})


# -- schemas (discovery) ------------------------------------------------------------------------
_ID = {"type": "string", "minLength": 1, "maxLength": 256}
_STATUS = {"type": "string", "enum": list(STATUSES)}
_STATUS_SCHEMA = {
    "description": (
        "A Kanban card changed status. Only a real transition is emitted; a subscription may narrow delivery to exact target statuses."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {"board": _ID, "card_id": _ID, "to_status": {**_STATUS, "description": "Optional: only this target status"}},
        "required": ["board", "card_id"],
        "additionalProperties": False,
    },
    "payloadSchema": {
        "type": "object",
        "properties": {"board": _ID, "card_id": _ID, "from_status": _STATUS, "to_status": _STATUS, "timestamp": _ID},
        "required": ["board", "card_id", "from_status", "to_status", "timestamp"],
        "additionalProperties": False,
    },
}
_COMMENT_SCHEMA = {
    "description": (
        "A comment was appended to a Kanban card. Carries the comment id, never its text; "
        "`author_id` only when the current key may see the author's profile."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {"board": _ID, "card_id": _ID},
        "required": ["board", "card_id"],
        "additionalProperties": False,
    },
    "payloadSchema": {
        "type": "object",
        "properties": {"board": _ID, "card_id": _ID, "comment_id": _ID, "timestamp": _ID, "author_id": _ID},
        "required": ["board", "card_id", "comment_id", "timestamp"],
        "additionalProperties": False,
    },
}
EVENTS = {
    STATUS_CHANGED: mcp_events.EventDefinition(_STATUS_SCHEMA, validate_status_payload),
    COMMENT_ADDED: mcp_events.EventDefinition(_COMMENT_SCHEMA, validate_comment_payload),
}


# -- board database access (read-only, bounded) -------------------------------------------------
def _hermes_home() -> Path:
    from ..settings import hermes_home

    return hermes_home()


def board_db_path(board: str) -> Path | None:
    """``<home>/kanban.db`` for ``default``, else ``<home>/kanban/boards/<board>/kanban.db``.

    A named board only exists while its ``board.json`` marker is there (the same identity rule Hermes
    uses); an archived or deleted board therefore resolves to nothing.
    """
    home = _hermes_home()
    if board == "default":
        p = home / "kanban.db"
        return p if p.is_file() else None
    d = home / "kanban" / "boards" / board
    if not (d / "board.json").is_file():
        return None
    p = d / "kanban.db"
    return p if p.is_file() else None


def _connect(db: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    return con


def _card_row(board: str, card_id: str, columns: str = "assignee") -> sqlite3.Row | None:
    """One card row (read-only, bounded), or None when the board or the card is gone."""
    db = board_db_path(board)
    if db is None:
        return None
    try:
        con = _connect(db)
        try:
            return con.execute(f"SELECT {columns} FROM tasks WHERE id = ?", (card_id,)).fetchone()  # noqa: S608
        finally:
            con.close()
    except sqlite3.Error:
        return None


def card_assignee(board: str, card_id: str) -> tuple[str | None, bool]:
    """``(assignee, found)`` of one card, read live from its board database."""
    row = _card_row(board, card_id)
    return (row["assignee"], True) if row is not None else (None, False)


def card_status(board: str, card_id: str) -> str | None:
    """The card's current status, read live from its board database (None when it is gone)."""
    row = _card_row(board, card_id, "status")
    return row["status"] if row is not None else None


# -- comment authors ----------------------------------------------------------------------------
def _author_profile(author: str | None) -> str | None:
    """The profile a comment author belongs to, when the author names one (``hermcp:<profile>``)."""
    if not isinstance(author, str):
        return None
    prefix = "hermcp:"
    return author[len(prefix) :] if author.startswith(prefix) and len(author) > len(prefix) else None


def author_profile(author: str | None, keystore=None) -> str | None:
    """The profile a comment author acts in.

    ``hermcp:<profile>`` names the profile directly. ``hermcp:<key name>`` (what the MCP write tools
    stamp) is resolved through the key store: a key restricted to profiles acts in the one profile it
    is bound to. An author that names neither stays unresolved, and then no key is told who wrote it.
    """
    named = _author_profile(author)
    if named is not None:
        return named
    if keystore is None or not isinstance(author, str) or not author.startswith("hermcp:"):
        return None
    try:
        record = keystore.get(author[len("hermcp:") :])
    except Exception:  # noqa: BLE001 - an unreadable key store resolves nothing
        return None
    return record.scopes.bound_profile()


def _may_see_author(scopes, author: str | None, keystore=None) -> bool:
    profile = author_profile(author, keystore)
    return bool(profile) and scopes.profile_allowed(profile)


def _owns_card(key, assignee: str | None) -> bool:
    """A card without an assignee belongs to nobody in particular: only an unrestricted key sees it."""
    return key.scopes.profile_allowed(assignee) if assignee else key.scopes.all_profiles


# -- authorization ------------------------------------------------------------------------------
def authorize_subscribe(inbox, key, keys: dict, event_types, now: float) -> bool:
    """Current ownership of the exact card, plus the exact event types this slice defines."""
    if not isinstance(event_types, (list, tuple)) or not event_types:
        return False
    if any(t not in EVENTS for t in event_types):
        return False
    if not validate_selector(keys):
        return False
    if FILTER in keys and STATUS_CHANGED not in event_types:
        return False  # a target-status filter only means something for a status subscription
    assignee, found = card_assignee(keys["board"], keys["card_id"])
    if not found:
        return False
    return _owns_card(key, assignee)


def authorize_delivery(inbox, key, keys: dict, event_name: str, payload: dict, now: float) -> bool:
    """Re-check ownership and payload/selector agreement under the delivery admission locks.

    Local reads only: one bounded read-only query against the board database. A card that moved to
    another profile, a payload that does not belong to this selector, or a status filter the payload
    does not satisfy refuses delivery.
    """
    if event_name not in EVENTS or not EVENTS[event_name].validate_payload(payload):
        return False
    if not validate_selector(keys):
        return False
    if any(payload.get(k) != v for k, v in filter_keys(keys).items()):
        return False
    if FILTER in keys and (event_name != STATUS_CHANGED or payload.get("to_status") != keys[FILTER]):
        return False
    assignee, found = card_assignee(keys["board"], keys["card_id"])
    if not found or not _owns_card(key, assignee):
        return False
    # ``author_id`` is optional payload data. The contract allows either dropping it for a key that
    # may not see the author's profile or refusing the delivery; the shared worker has no hook for
    # payload narrowing, so this slice refuses instead. The event stays in the ledger (source data)
    # and the subscription keeps receiving events it is allowed to see in full.
    if "author_id" in payload and not _may_see_author(key.scopes, payload["author_id"], getattr(key, "keystore", None)):
        return False
    return True


def definition() -> mcp_events.SelectorDefinition:
    """This slice's shared registration entry.

    ``keys`` is the exact key set the shared layer enforces (``board``, ``card_id``); the optional
    ``to_status`` variant is checked by :func:`validate_selector` and matched by the fan-out.
    """
    return mcp_events.SelectorDefinition(KEYS, validate_selector, authorize_subscribe, authorize_delivery, EVENTS)


def registrations() -> dict[str, mcp_events.SelectorDefinition]:
    """The entries the shared module installs at its end (``SELECTORS.update(...)``)."""
    return {KIND: definition()}


# -- producer -----------------------------------------------------------------------------------
def _event_selectors(board: str, card_id: str, to_status: str | None = None) -> dict[str, dict]:
    """The selector mapping an event is filed under.

    The shared fan-out matches a subscription's whole ``selector_keys`` against this mapping, so a
    status event is filed under both the exact card selector and its status-filtered variant: a
    subscription narrowed to one target status matches the latter, a plain card subscription the
    former. Comment events carry no target status and are filed under the exact card selector alone.
    """
    filed = {KIND: {"board": board, "card_id": card_id}}
    if to_status is not None:
        filed[KIND + ":" + FILTER] = {"board": board, "card_id": card_id, FILTER: to_status}
    return filed


def _status_of(kind: str, payload: dict | None) -> str | None:
    landed = _KIND_STATUS.get(kind)
    if landed is not None:
        return landed
    if not isinstance(payload, dict):
        return None
    for field in _PAYLOAD_STATUS:
        value = payload.get(field)
        if isinstance(value, str) and value in STATUSES:
            return value
    return None


def status_of_event(kind: str, payload: dict | None) -> str | None:
    """The status one kernel ``task_events`` row lands in, or None when it carries no status."""
    return _status_of(kind, payload)


def _payload(raw: Any) -> dict | None:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _append(
    name: str,
    identity: str,
    observed_at: float,
    board: str,
    card_id: str,
    data: dict,
    db: sqlite3.Connection | None,
    inbox: Inbox | None,
    to_status: str | None = None,
) -> str | None:
    if inbox is None:
        from ..settings import load_settings
        from .inbox_store import get_inbox

        inbox = get_inbox(load_settings())
    return inbox.append_typed_event(
        name=name,
        identity=identity,
        observed_at=observed_at,
        selectors=_event_selectors(board, card_id, to_status),
        payload=data,
        db=db,
    )


def emit_status_change(
    *,
    board: str,
    card_id: str,
    from_status: str,
    to_status: str,
    event_id: int | str,
    observed_at: float | None = None,
    db: sqlite3.Connection | None = None,
    inbox: Inbox | None = None,
) -> str | None:
    """Append one real status transition of one card.

    ``event_id`` is the kernel's ``task_events`` row id: it is the event's stable identity, so the
    same write retried appends nothing twice. A "transition" that does not move the card is refused
    here, not silently delivered.
    """
    if from_status == to_status or from_status not in STATUSES or to_status not in STATUSES:
        return None
    stamp = time.time() if observed_at is None else observed_at
    data = {
        "board": board,
        "card_id": card_id,
        "from_status": from_status,
        "to_status": to_status,
        "timestamp": _utc(stamp),
    }
    return _append(STATUS_CHANGED, f"{board}/{card_id}/status/{event_id}", stamp, board, card_id, data, db, inbox, to_status)


def emit_comment(
    *,
    board: str,
    card_id: str,
    comment_id: int | str,
    event_id: int | str,
    author: str | None = None,
    observed_at: float | None = None,
    db: sqlite3.Connection | None = None,
    inbox: Inbox | None = None,
) -> str | None:
    """Append one newly written comment of one card: its id, never its text.

    ``author_id`` is only added when the author names a profile or a key that is bound to one;
    delivery drops it again for any key that may not see that profile.
    """
    stamp = time.time() if observed_at is None else observed_at
    data = {"board": board, "card_id": card_id, "comment_id": str(comment_id), "timestamp": _utc(stamp)}
    if author_profile(author) is not None:
        data["author_id"] = author
    return _append(COMMENT_ADDED, f"{board}/{card_id}/comment/{event_id}", stamp, board, card_id, data, db, inbox)


def hermes_kanban_hook(
    *,
    board: str,
    card_id: str,
    kind: str,
    event_id: int | str,
    payload: Any,
    status: str | None = None,
    previous_status: str | None = None,
    observed_at: float | None = None,
    inbox: Inbox | None = None,
) -> None:
    """The one adapter call at Hermes' native Kanban ingestion boundary (best effort, never raises).

    ``kind``/``event_id``/``payload`` are the kernel ``task_events`` row that was just written;
    ``status`` is the card's status after the write and ``previous_status`` its status before it.
    The kernel's ``status`` row does not carry the prior status, so when the caller does not know it
    the board database is read instead. A comment row emits its comment id; any other row emits a
    transition only when the status actually moved. Nothing here can fail the card write.
    """
    try:
        data = _payload(payload)
        if kind == COMMENT_KIND:
            comment_id = (data or {}).get("comment_id")
            if comment_id is None:
                return
            emit_comment(
                board=board,
                card_id=card_id,
                comment_id=comment_id,
                event_id=event_id,
                author=(data or {}).get("author"),
                observed_at=observed_at,
                inbox=inbox,
            )
            return
        landed = _status_of(kind, data) or status
        if landed is None:
            return
        prior = previous_status if previous_status is not None else card_status(board, card_id)
        if prior is None or landed == prior:
            return
        emit_status_change(
            board=board,
            card_id=card_id,
            from_status=prior,
            to_status=landed,
            event_id=event_id,
            observed_at=observed_at,
            inbox=inbox,
        )
    except Exception:  # noqa: BLE001 - a ledger problem must never fail a card write
        log.warning("Kanban event emission failed for board=%s kind=%s", board, kind)
