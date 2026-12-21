"""Kanban event call site: the shared seam between Hermes' Kanban kernel and a slice producer.

The kernel already fires ``on_kanban_task_updated`` after every non-lifecycle task mutation commits
(``hermes_cli/kanban_db.py:notify_task_updated``), in whichever process committed the write — the
gateway, the dashboard, or a worker's ``hermes kanban`` CLI call. That hook is Hermes' native Kanban
ingestion boundary; there is no in-repo call site to add, and the kernel is not ours to edit.

This module is the shared half of the slice's wiring: it registers ONE observer for that hook and
hands each committed mutation to the slice's own producer (``adapters.kanban_events``). The slice
owns the producer, its selector registration, its authorization and its tests; the integration owner
owns this call site, so a slice never has to edit shared code for its wiring.

What the hook carries, and what it does not:

* ``task_id``, ``board``, ``assignee``, ``run_id``, ``changed_fields`` — field NAMES only, never values.
* No status value, no previous status, no ``task_events`` row id, no comment id.

So the call site reads the two facts the kernel does not hand over from the board's own database,
read-only and bounded: the card's current status and the newest ``task_events`` row. A status event is
emitted only when the card's status differs from the newest row's recorded ``from_status`` (the
producer's own duplicate guard is the ``task_events`` id), and a comment event only for a ``commented``
row. Nothing here writes to the board.

Best effort by construction: Hermes swallows observer exceptions, and this module swallows its own as
well, so a ledger problem can never fail a card write. Disable with ``HERMCP_KANBAN_EVENTS=0``.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from pathlib import Path
from typing import Any

log = logging.getLogger("hermcp.kanban_events")

ENV_SWITCH = "HERMCP_KANBAN_EVENTS"
# The kernel's comment event kind; its payload names the comment row.
COMMENT_KIND = "commented"


def enabled(settings=None) -> bool:
    """Off only on an explicit ``0``/``false``; a missing value keeps the observer active."""
    value = os.environ.get(ENV_SWITCH)
    if value is None:
        return True
    return value.strip().lower() not in ("0", "false", "no", "off")


def _board_db(board: str) -> Path | None:
    """The board's own ``kanban.db``, resolved the way the slice's producer resolves it."""
    try:
        from .adapters import kanban_events

        return kanban_events.board_db_path(board)
    except Exception:  # noqa: BLE001 - an unavailable slice or home is not an error here
        return None


def _newest_row(db: Path, task_id: str) -> dict[str, Any] | None:
    """The newest ``task_events`` row of one card, read-only and bounded."""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.0)
        try:
            con.row_factory = sqlite3.Row
            row = con.execute(
                "SELECT id, kind, payload FROM task_events WHERE task_id=? ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return dict(row) if row is not None else None


def _card_status(db: Path, task_id: str) -> str | None:
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.0)
        try:
            row = con.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return row[0] if row is not None else None


def _payload(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def handle_task_updated(**payload: Any) -> None:
    """Observer for ``on_kanban_task_updated``: hand the committed mutation to the slice producer.

    Never raises: a plugin observer must not disturb a card write.
    """
    try:
        if not enabled():
            return
        task_id, board = payload.get("task_id"), payload.get("board")
        if not isinstance(task_id, str) or not task_id or not isinstance(board, str) or not board:
            return
        from .adapters import kanban_events

        db = _board_db(board)
        if db is None:
            return
        row = _newest_row(db, task_id)
        if row is None:
            return
        data = _payload(row.get("payload"))
        kind = row.get("kind")
        if kind == COMMENT_KIND:
            comment_id = (data or {}).get("comment_id")
            if comment_id is None:
                return
            kanban_events.emit_comment(
                board=board, card_id=task_id, comment_id=comment_id, event_id=row["id"],
                author=(data or {}).get("author"),
            )
            return
        landed = _card_status(db, task_id)
        if landed is None:
            return
        # The newest row records the status the card had before it landed; a row that did not move
        # the card carries no transition and is not emitted.
        prior = (data or {}).get("from_status")
        if not isinstance(prior, str) or prior == landed:
            return
        kanban_events.emit_status_change(
            board=board, card_id=task_id, from_status=prior, to_status=landed, event_id=row["id"],
        )
    except Exception:  # noqa: BLE001 - a plugin observer must never disturb a card write
        log.debug("hermcp kanban events: task-updated observer failed", exc_info=True)


def register_hooks(ctx) -> bool:
    """Attach the observer to the plugin context. Returns True when registered."""
    try:
        ctx.register_hook("on_kanban_task_updated", handle_task_updated)
        return True
    except Exception:  # noqa: BLE001 - a plugin must never break the agent
        log.exception("hermcp: kanban event hook not registered")
        return False
