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
comment in the card's own ``task_events`` table. This slice does not poll that table. The shared
ingestion adapter (``kanban_events_hook``, driven by the existing Run Watcher tick) reads the new
rows and hands each one to this module's producer:

* :func:`emit_status_change` / :func:`emit_comment` are the two producer calls. They take the
  kernel's own ``task_events`` id (and, for a comment, the comment id), so retrying the same write
  produces the same ledger identity and nothing is emitted twice.
* :func:`hermes_kanban_hook` is the one adapter call the shared ingestion makes per kernel row. It is
  best effort and never raises, so a ledger problem cannot fail a card write. The status before the
  write is read from the card's own earlier rows, because the kernel's ``status`` event row does not
  carry it; the adapter takes those facts from this module (:func:`_status_of`,
  :func:`_previous_status`) rather than keeping a second table that could drift.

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
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import mcp_events
from .inbox_store import Inbox
from ..toolsets import holds

log = logging.getLogger("hermcp.events")

# The shared module installs this slice at its own end; when this module is the one that starts the
# import, ``mcp_events`` has already finished by the time it imports us back, so the entry is
# re-asserted here (a no-op in the normal direction). It is defined before any other import so the
# shared module can always reach it, even mid-initialisation.
_INSTALLED = False


def _install_when_imported_first() -> None:
    """Register this slice in the shared ``SELECTORS`` table, once per process."""
    global _INSTALLED
    if _INSTALLED:
        return
    _INSTALLED = True
    _install_selector_kinds()


STATUS_CHANGED = "hermes.kanban.task.status_changed"
COMMENT_ADDED = "hermes.kanban.task.comment_added"
KIND = "kanban_card"
KEYS = frozenset({"board", "card_id"})
FILTER = "to_status"

# The board's own status vocabulary (hermes_cli.kanban_db); a transition to anything else is not a
# card status and is never emitted.
STATUSES = ("triage", "todo", "scheduled", "ready", "running", "blocked", "done", "review", "archived")
# Kernel event kinds that carry a status landing, mapped to the status they land in. ``None`` means
# the payload names it (``status`` / ``retry_status`` / ``resume_status``); ``""`` means the kind
# lands in a status the payload does not name, so the card's own row decides.
#
# Every entry is the status the kernel actually writes for that kind (hermes_cli/kanban_db.py), not
# the status the kind sounds like: ``created`` lands in ``ready``/``todo``/``triage``/``blocked``
# depending on parents and flags, and a claim lands in ``running`` while its payload only names the
# lock and the run. The kinds whose payload *sometimes* omits the landing get their real default
# here, so a row that names nothing still lands somewhere: ``unblocked`` and ``review_reopened``
# write ``None`` when they land in ``ready`` (kanban_db.py:3539-3545, :3580), and ``blocked`` names
# no status at all (:3181) — it lands in ``blocked`` unless the loop breaker routed it to ``triage``.
_KIND_STATUS: dict[str, str | None] = {
    "status": None,  # dashboard direct move: payload carries the landed status
    "promoted": "ready",  # dependency promotion
    "promoted_manual": "ready",
    "unblocked": "ready",  # payload overrides with ``status``/``resume_status`` when it differs
    "reclaimed": None,  # payload carries the retry status
    "claimed": "running",  # claim_task: the payload names lock/expires/run_id, never a status
    "completed": "done",
    "review_requested": "review",
    "review_reopened": "ready",  # payload overrides with ``status`` when it is not ``ready``
    "changes_requested": None,  # payload carries the landed status (``ready``/``running``)
    "blocked": "blocked",  # payload names reason/kind/recurrences/source_status, never a status
    "block_loop_detected": "triage",
    "dependency_wait": "todo",
    "scheduled": "scheduled",
    "archived": "archived",
    "created": "",  # lands in ready/todo/triage/blocked: the payload's ``status`` decides
}
_PAYLOAD_STATUS = ("status", "retry_status", "resume_status")
# Kinds whose ``_KIND_STATUS`` entry is only a default: the payload's own status wins when present.
# ``blocked`` is not one of them — its payload never names a status, and its ``triage`` routing is a
# different kind (``block_loop_detected``) rather than a payload field. ``changes_requested`` has no
# default at all: ``request_changes`` moves the card to ``running`` or ``ready`` and names the new
# status in the payload (``{"reason", "implementer", "reviewer", "status"}``), so the payload is the
# only source of its landing and must be read even though ``_KIND_STATUS`` maps it to ``None``.
_PAYLOAD_OVERRIDES = frozenset({"unblocked", "review_reopened", "changes_requested"})
# The status a card holds before its first row exists. ``create_task`` writes the ``created`` row
# inside the transaction that inserts the card, so no earlier row can name it; the card's own
# ``created`` payload does (``kanban_db.py`` writes ``{"status": <landing>, …}``).
BEFORE_FIRST = "triage"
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


def selector_kind(keys: dict) -> str:
    """The selector kind a subscription with these keys is stored under.

    The shared fan-out joins on ``selector_kind = <kind key>`` and ``selector_keys = <its keys>``, so
    a subscription that carries the optional status filter is stored under the filtered variant kind.
    """
    return KIND + ":" + FILTER if isinstance(keys, dict) and FILTER in keys else KIND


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


def _kanban_root() -> Path:
    """The board root the kernel resolves: ``HERMES_KANBAN_HOME`` else the default Hermes root.

    Boards are shared across profiles by design (``hermes_cli.kanban_db.kanban_home``), so this is
    deliberately *not* the active profile's home: resolving through it would look for a board the
    kernel never writes. An explicit ``HERMES_KANBAN_HOME`` pin wins, exactly as it does there.
    """
    override = os.environ.get("HERMES_KANBAN_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    try:
        from hermes_cli.kanban_db import kanban_home

        return kanban_home()
    except Exception:  # noqa: BLE001 - not inside Hermes: fall back to the profile home
        return _hermes_home()


def board_db_path(board: str) -> Path | None:
    """``<root>/kanban.db`` for ``default``, else ``<root>/kanban/boards/<board>/kanban.db``.

    A named board only exists while its ``board.json`` marker is there (the same identity rule Hermes
    uses); an archived or deleted board therefore resolves to nothing.
    """
    home = _kanban_root()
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


def _previous_status(board: str, card_id: str, landed: str, event_id: int | str | None = None,
                     con: sqlite3.Connection | None = None) -> str | None:
    """The status a card held before the kernel row ``event_id`` landed it in ``landed``.

    The kernel's rows do not carry a uniform prior-status field: a dashboard drag writes
    ``{"status": <landed>, "requested_status": …}``, ``promoted``/``review_requested``/``completed``
    carry no status at all, and the ``claimed`` row names only the lock and the run. So the prior
    status is replayed from the card's own history: every earlier row is walked oldest→newest and
    the last *landing* it records is kept, using the same :func:`_status_of` the producer uses for
    the current row. The row's own ``from_status``/``previous_status``, when it has one, is the
    authoritative answer for that row and wins over the replay.

    ``None`` when there is no earlier landing, so a first-ever move reports nothing rather than
    inventing a from-value — except for the card's ``created`` row itself: it is the first row, so
    the card held :data:`BEFORE_FIRST` before it. Without that, a card's very first landing (create
    into ``ready``) would be the one transition no subscriber ever hears about.

    ``con`` is the caller's own read-only board connection (the shared ingestion adapter replays a
    whole batch over one connection); without it the board is opened here.
    """
    if con is None:
        db = board_db_path(board)
        if db is None:
            return None
        try:
            con = _connect(db)
        except sqlite3.Error:
            return None
        close = True
    else:
        close = False
    try:
        if event_id is None:
            rows = con.execute(
                "SELECT id, kind, payload FROM task_events WHERE task_id = ? ORDER BY id",
                (card_id,),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT id, kind, payload FROM task_events WHERE task_id = ? AND id < ? ORDER BY id",
                (card_id, int(event_id)),
            ).fetchall()
    except (sqlite3.Error, TypeError, ValueError):
        return None
    finally:
        if close:
            con.close()
    prior: str | None = None
    for row in rows:
        data = _payload(row["payload"])
        # A row that names its own prior status answers for itself; it is also what the card held.
        named = None
        if isinstance(data, dict):
            for field in ("from_status", "previous_status"):
                value = data.get(field)
                if isinstance(value, str) and value in STATUSES:
                    named = value
                    break
        if named is not None:
            prior = named
        # No card-row fallback while replaying: the card row holds the *current* status, so a row
        # whose payload names nothing (``created`` without a status) would read as the present.
        landing = _status_of(row["kind"], data)
        if landing is not None:
            prior = landing
    if prior is None and event_id is not None:
        # Nothing in the earlier history named a landing. Either the card's ``created`` row is its
        # first (it held BEFORE_FIRST before it), or that row exists but names no status — in both
        # cases the card was in BEFORE_FIRST before this row, so a first landing still reports a
        # real transition instead of vanishing.
        prior = BEFORE_FIRST
    return prior if prior != landed else None


def previous_status(board: str, card_id: str, landed: str, event_id: int | str | None = None) -> str | None:
    """Public entry for the shared call site: the status a card held before ``event_id`` landed it."""
    return _previous_status(board, card_id, landed, event_id)


# -- comment authors ----------------------------------------------------------------------------
def _author_profile(author: str | None) -> str | None:
    """The profile a comment author belongs to, when the author names one (``hermcp:<profile>``)."""
    if not isinstance(author, str):
        return None
    prefix = "hermcp:"
    return author[len(prefix) :] if author.startswith(prefix) and len(author) > len(prefix) else None


def _known_profile(name: str) -> bool:
    """Whether a profile home exists for this name (``<home>/profiles/<name>``)."""
    try:
        return (_hermes_home() / "profiles" / name).is_dir()
    except (OSError, ValueError):
        return False


def author_profile(author: str | None, keystore=None, key=None) -> str | None:
    """The profile a comment author acts in.

    ``hermcp:<profile>`` names the profile directly. ``hermcp:<key name>`` (what the MCP write tools
    stamp) is resolved through the key store: a key restricted to profiles acts in the one profile it
    is bound to. A name that is not a known profile is looked up in the key store first, so a key
    called like a profile cannot shadow it. An author that names neither stays unresolved, and then no
    key is told who wrote it.

    ``key`` is the delivery-time key record. The shared worker hands the delivery check only that
    record, never its store, so when the author names *this* key (by id or by name) the record's own
    scopes answer — no store read, and no dependence on which home the process happens to run in.
    A key restricted to several profiles acts in the one it names when that is among them; otherwise
    there is no single profile to report and the author stays unresolved.
    """
    named = _author_profile(author)
    if named is None:
        return None
    if key is not None and named in (getattr(key, "id", None), getattr(key, "name", None)):
        return _acting_profile(key.scopes, named)
    if _known_profile(named):
        return named
    if keystore is None:
        return None  # an unknown name is not a profile: inventing one would grant or deny wrongly
    try:
        record = keystore.get(named)
    except Exception:  # noqa: BLE001 - an unreadable key store resolves nothing
        return None
    if record is None:
        return None
    return _acting_profile(record.scopes, named)


def _acting_profile(scopes, named: str) -> str | None:
    """The profile a key acts in, for an author ``hermcp:<named>`` that resolved to this key.

    One bound profile is the answer. A key restricted to several profiles acts in the profile whose
    name the author carries (``hermcp:researcher`` on a ``developer,researcher`` key is the researcher
    acting); when the author names the key itself (``hermcp:<key name>``, what the MCP write tools
    stamp) there is no profile in the name, so the key's first allowed profile stands for the key.
    An unrestricted key acts in whatever profile it names.
    """
    bound = scopes.bound_profile()
    if bound is not None:
        return bound
    if scopes.profile_allowed(named):
        return named
    if scopes.restricted and scopes.profiles:
        return scopes.profiles[0]
    return None


def _may_see_author(key, author: str | None, keystore=None) -> bool:
    """Whether this key may be told who wrote the comment.

    The author's profile is resolved through the key store when the author names a key rather than a
    profile, so a profile-restricted key still recognises its own writes (``hermcp:<key name>``).
    """
    profile = author_profile(author, keystore, key)
    return bool(profile) and key.scopes.profile_allowed(profile)


def _owns_card(key, assignee: str | None) -> bool:
    """A card without an assignee belongs to nobody in particular: only an unrestricted key sees it."""
    return key.scopes.profile_allowed(assignee) if assignee else key.scopes.all_profiles


# -- authorization ------------------------------------------------------------------------------
def authorize_subscribe(inbox, key, keys: dict, event_types, now: float) -> bool:
    """Current ownership of the exact card, plus the exact event types this slice defines.

    The card signal is the Kanban toolset's: a key without `kanban` cannot subscribe to it (issue #159).
    """
    if not holds(key.scopes, "kanban"):
        return False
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
    does not satisfy refuses delivery. The Kanban toolset is rechecked here too, so a key whose
    toolsets were narrowed after subscribing stops receiving card signals (issue #159).
    """
    if not holds(key.scopes, "kanban"):
        return False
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
    # ``author_id`` is optional payload data. The shared worker signs the envelope from the ledger
    # payload *before* this check runs and offers no payload-narrowing hook, so a key that may not see
    # the author's profile is refused rather than handed the author. The event stays in the ledger
    # (source data) and every key allowed to see that profile still receives it in full. The author
    # may name another key (``hermcp:<key name>``), which only the process key store can resolve.
    author_id = payload.get("author_id")
    if author_id is not None and not _may_see_author(key, author_id, _process_keystore()):
        return False
    return True


def definition() -> mcp_events.SelectorDefinition:
    """This slice's shared registration entry.

    ``keys`` is the exact key set the shared layer enforces (``board``, ``card_id``); the optional
    ``to_status`` variant is checked by :func:`validate_selector` and matched by the fan-out.
    """
    return mcp_events.SelectorDefinition(KEYS, validate_selector, authorize_subscribe, authorize_delivery, EVENTS)


def filtered_definition() -> mcp_events.SelectorDefinition:
    """The status-filtered variant kind: the same card selector, narrowed to one target status.

    It is a separate kind because the shared fan-out joins on the kind *and* its keys. Its filter
    only means something for a status subscription, so the catalog advertises it for that event type
    alone — a comment subscription with a status filter is refused at subscribe.
    """
    return mcp_events.SelectorDefinition(
        KEYS,
        validate_selector,
        authorize_subscribe,
        authorize_delivery,
        EVENTS,
        accepts_event=lambda name: name == STATUS_CHANGED,
    )


def registrations() -> dict[str, mcp_events.SelectorDefinition]:
    """The entries the shared module installs at its end (``SELECTORS.update(...)``)."""
    return {KIND: definition()}


# -- producer -----------------------------------------------------------------------------------
def _event_selectors(board: str, card_id: str, to_status: str | None = None) -> dict[str, dict]:
    """The selector mapping an event is filed under.

    The shared fan-out joins a subscription on ``selector_kind = <kind key>`` and
    ``selector_keys = <its keys>``, so a status event is filed under both the exact card selector and
    its status-filtered variant: a subscription narrowed to one target status matches the latter, a
    plain card subscription the former. Comment events carry no target status and are filed under the
    exact card selector alone.
    """
    filed = {KIND: {"board": board, "card_id": card_id}}
    if to_status is not None:
        filed[KIND + ":" + FILTER] = {"board": board, "card_id": card_id, FILTER: to_status}
    return filed


def _install_filtered_variant() -> None:
    """Register the status-filtered selector variant with the shared table.

    The shared layer resolves a selector kind to exactly one definition and the fan-out joins a
    subscription on ``selector_kind = <kind key>``, so the filtered variant needs its own kind entry
    with the same definition. It is installed next to the plain kind and nowhere else.
    """
    shared = mcp_events._shared(f"{__package__}.mcp_events")
    shared.SELECTORS[KIND + ":" + FILTER] = filtered_definition()


def _install_selector_kinds() -> None:
    """Install both selector kinds of this slice: the exact card and its status-filtered variant."""
    shared = mcp_events._shared(f"{__package__}.mcp_events")
    shared.SELECTORS.update(registrations())
    _install_filtered_variant()


def _status_of(kind: str, payload: dict | None, board: str | None = None, card_id: str | None = None) -> str | None:
    """The status one kernel row lands the card in, or None when it lands in no status.

    The kind's own landing wins (a claim always lands in ``running``), except for the kinds whose
    payload may name a different landing than their default (``unblocked`` resumes into ``review``
    when that is where the card left off). A kind whose landing the payload does not name
    (``created``) falls back to the card's own row, which already holds the status the write
    committed.
    """
    if kind not in _KIND_STATUS:
        return None
    landed = _KIND_STATUS[kind]
    if isinstance(payload, dict) and (landed is None or kind in _PAYLOAD_OVERRIDES or landed == ""):
        for field in _PAYLOAD_STATUS:
            value = payload.get(field)
            if isinstance(value, str) and value in STATUSES:
                return value
    if landed:
        return landed
    if landed == "" and board and card_id:
        # ``created`` with no status in its payload: the card row is the only remaining source.
        # It is the *current* status, so this is only correct for the newest row of a card.
        return card_status(board, card_id)
    return None

def status_of_event(kind: str, payload: dict | None, board: str | None = None, card_id: str | None = None) -> str | None:
    """The status one kernel ``task_events`` row lands in, or None when it carries no status."""
    return _status_of(kind, payload, board, card_id)


def newest_comment(board: str, card_id: str) -> tuple[str, str | None] | None:
    """``(comment_id, author)`` of the card's newest comment row, read-only and bounded.

    The kernel's ``commented`` event row carries only ``{"author", "len"}`` — no comment id — so the
    id is read from the ``task_comments`` row the same write inserted. None when the board or the
    comment is gone.
    """
    db = board_db_path(board)
    if db is None:
        return None
    try:
        con = _connect(db)
        try:
            row = con.execute(
                "SELECT id, author FROM task_comments WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                (card_id,),
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return (str(row["id"]), row["author"]) if row is not None else None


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
    comment_id: int | str | None = None,
    event_id: int | str,
    author: str | None = None,
    keystore=None,
    observed_at: float | None = None,
    db: sqlite3.Connection | None = None,
    inbox: Inbox | None = None,
) -> str | None:
    """Append one newly written comment of one card: its id, never its text.

    ``comment_id`` may be omitted: the kernel's ``commented`` row does not carry it, so the id is
    then read from the card's newest ``task_comments`` row. ``author_id`` is only added when the
    author names a profile or a key that is bound to one (``keystore`` resolves a key name);
    delivery drops it again for any key that may not see that profile.
    """
    if comment_id is None:
        newest = newest_comment(board, card_id)
        if newest is None:
            return None
        comment_id, newest_author = newest
        author = author or newest_author
    stamp = time.time() if observed_at is None else observed_at
    data = {"board": board, "card_id": card_id, "comment_id": str(comment_id), "timestamp": _utc(stamp)}
    if author_profile(author, keystore or _process_keystore()) is not None:
        data["author_id"] = author
    return _append(COMMENT_ADDED, f"{board}/{card_id}/comment/{event_id}", stamp, board, card_id, data, db, inbox)


def _process_keystore():
    """The key store of this process, or None when it cannot be opened.

    The producer runs inside whichever process committed the card write, so the author of a comment
    (``hermcp:<key name>``, what the MCP write tools stamp) is resolved against that process's own
    key store. A store that cannot be read resolves nothing, which only costs the ``author_id``.
    """
    try:
        from ..keys import KeyStore
        from ..settings import load_settings

        return KeyStore(load_settings().data / "keys.json")
    except Exception:  # noqa: BLE001 - no store means no author resolution, never a failed write
        return None


def _link_lineage(board: str, card_id: str, payload: Any, inbox: Inbox | None) -> None:
    """Workstream lineage of one new native card (#175). Best effort: a failure links nothing, never raises."""
    try:
        from . import kanban_lineage

        kanban_lineage.link_created_row(board, card_id, _payload(payload), inbox=inbox)
    except Exception:  # noqa: BLE001 - a lineage problem must never fail a card write
        log.warning("Kanban lineage link failed for board=%s card=%s", board, card_id, exc_info=True)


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
        if kind == "created":
            # Workstream lineage (#175): a native created row names its creator/decompose parent. Own
            # guard, so a lineage problem can never block the status path below.
            _link_lineage(board, card_id, payload, inbox)
        data = _payload(payload)
        if kind == COMMENT_KIND:
            # The kernel's ``commented`` row carries the author and the body length, never the id.
            newest = newest_comment(board, card_id)
            if newest is None:
                return
            comment_id, author = newest
            emit_comment(
                board=board,
                card_id=card_id,
                comment_id=comment_id,
                event_id=event_id,
                author=author or (data or {}).get("author"),
                observed_at=observed_at,
                inbox=inbox,
            )
            return
        # The kind's own landing wins: the adapter hands ``status`` as the card's status *after* the
        # row, which for a row that did not move the card is the card's current column — several
        # transitions ahead of the row being replayed. Only a kind that lands in no status at all
        # (``status``/``reclaimed``/``changes_requested``, whose payload names it) falls back to it.
        landed = _status_of(kind, data, board, card_id) or status
        if landed is None:
            return
        if previous_status is not None:
            prior = previous_status
        else:
            # The kernel's rows do not carry a uniform prior status, and the card row already holds
            # the landed one: read the prior status from the card's own earlier history.
            prior = _previous_status(board, card_id, landed, event_id)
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


_install_when_imported_first()
