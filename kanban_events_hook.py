"""Kanban event ingestion: the shared seam between Hermes' Kanban kernel and a slice producer.

Hermes' kernel offers **no complete observer** for card status transitions and comments. Measured on
``hermes_cli/kanban_db.py`` and ``plugins/kanban/dashboard/plugin_api.py``:

* ``on_kanban_task_updated`` fires only from ``assign_task``, ``edit_task`` and the dashboard's
  title/body PATCH. No status mutator calls it and ``add_comment`` calls nothing, so claim, complete,
  block, review, comment and create never reach it.
* ``kanban_task_claimed`` / ``kanban_task_completed`` / ``kanban_task_blocked`` cover three
  transitions only, and they fire in different processes (dispatcher vs. worker), so no single
  process observes them all. ``request_review``, ``unblock_task``, ``reopen_review_task``, promotion,
  ``schedule_task``, ``archive_task``, reclaim, the failure trip and dashboard drags have no
  observer at all.
* The board's own ``task_events`` rows are the only complete, atomic record: every transition and
  every comment writes exactly one row inside the mutator's transaction.

So this module is a **bounded, cursor-based ingestion adapter**: it reads the new ``task_events``
rows of every board the kernel resolves and hands each one to the slice's producer
(``adapters.kanban_events.hermes_kanban_hook``). It owns no scheduler, thread, database or store:

* it is invoked from the **existing** Run Watcher tick (``RunWatcher.tick``), i.e. inside the one
  observation loop hermcp already runs, and does nothing when that loop is not running;
* its cursor lives in the **existing** ledger database (one ``kanban_ingest`` row per board), so a
  restart resumes where it stopped and no file or second DB is introduced;
* every read is read-only, bounded (``BATCH`` rows per board per tick) and never touches the kernel
  or its write lock, so a ledger problem can never fail a card write.

Delivery is at-least-once: the cursor advances only after the producer returned for a row, and the
producer's identity is the kernel row id, so a row seen twice appends nothing twice. A row that keeps
failing is retried a bounded number of times and then stepped over so it cannot stall the card's
later transitions. ``HERMCP_KANBAN_EVENTS=0`` disables the ingestion.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("hermcp.kanban_events")

ENV_SWITCH = "HERMCP_KANBAN_EVENTS"
# The kernel's comment event kind; its payload names the comment row.
COMMENT_KIND = "commented"
# One tick reads at most this many rows per board database; the rest wait for the next tick.
BATCH = 200
# A row that keeps failing is retried this many times before the cursor steps over it.
MAX_ATTEMPTS = 5
# The status a kernel row lands the card in, when the row itself does not name it. The slice owns the
# authoritative table (``adapters.kanban_events._KIND_STATUS``); this copy is only the fallback for a
# checkout where the slice is absent, so the two can never disagree about a claim or a create.
_KIND_STATUS: dict[str, str] = {
    "promoted": "ready",
    "promoted_manual": "ready",
    "unblocked": "ready",
    "claimed": "running",
    "completed": "done",
    "review_requested": "review",
    "review_reopened": "ready",
    "blocked": "blocked",
    "block_loop_detected": "triage",
    "dependency_wait": "todo",
    "scheduled": "scheduled",
    "archived": "archived",
}
# Payload fields that name the status a row lands in, in priority order.
_PAYLOAD_STATUS = ("status", "retry_status", "resume_status", "to_status")
# Payload fields that name the status the card had before the row.
_PAYLOAD_PRIOR = ("from_status", "previous_status")
# The status a card holds before its first row: ``create_task`` writes the ``created`` row in the same
# transaction that inserts the card, so no earlier row can name it.
BEFORE_FIRST = "triage"
# Ledger table for the per-board cursor: one row per board, nothing else.
CURSOR_TABLE = "kanban_ingest"


def enabled() -> bool:
    """Off only on an explicit ``0``/``false``; a missing value keeps the ingestion active."""
    value = os.environ.get(ENV_SWITCH)
    if value is None:
        return True
    return value.strip().lower() not in ("0", "false", "no", "off")


# -- kernel rows -----------------------------------------------------------------------------------
def _payload(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _first_str(data: dict[str, Any], fields) -> str | None:
    for field in fields:
        value = data.get(field)
        if isinstance(value, str) and value:
            return value
    return None


def _slice():
    """The slice module (``adapters.kanban_events``), or None when it is not on this branch.

    Resolved through the package the adapter itself lives in, so it works however the plugin is
    mounted (``hermcp`` or ``hermes_plugins.<slug>``).
    """
    try:
        from .adapters import kanban_events as slice_

        return slice_
    except Exception:  # noqa: BLE001 - the slice is not on this branch
        return None


def _landed_status(row: sqlite3.Row) -> str | None:
    """The status kernel row ``row`` landed the card in, or None when the row did not move it.

    A row that names its own landing (``status``/``retry_status``/``resume_status``) or whose kind
    implies one (``completed`` -> ``done``, ``claimed`` -> ``running``, …) is authoritative. A row
    that names nothing (``heartbeat``, ``commented``, …) did not move the card: it reports no
    landing, never the card's current column, which may be several transitions ahead.

    The slice owns that table (``adapters.kanban_events._KIND_STATUS``); the local copy below is
    only the fallback for a checkout without the slice, so the two can never disagree about a claim.
    """
    data = _payload(row["payload"]) or {}
    slice_ = _slice()
    if slice_ is not None:
        return slice_._status_of(row["kind"], data)
    return _KIND_STATUS.get(row["kind"]) or _first_str(data, _PAYLOAD_STATUS)


def _prior_before(con: sqlite3.Connection, row: sqlite3.Row) -> str | None:
    """The status the card held immediately before row ``row``, from the card's own history.

    The slice replays the card's earlier rows oldest→newest and keeps the last landing each one made
    (``adapters.kanban_events._previous_status``): a row that did not move the card (claim, heartbeat,
    comment) is transparent there, and the card's own ``created`` row is the first row rather than a
    transition out of nothing. This adapter must not keep a second, divergent copy of that rule — a
    stale table here is exactly what made every claim report the create's landing.
    """
    slice_ = _slice()
    if slice_ is not None:
        return slice_._previous_status(None, row["task_id"], None, row["id"], con=con)
    try:
        earlier = con.execute(
            "SELECT id, task_id, kind, payload FROM task_events WHERE task_id=? AND id<? ORDER BY id DESC LIMIT 1",
            (row["task_id"], row["id"]),
        ).fetchone()
    except sqlite3.Error:
        return None
    if earlier is None:
        return BEFORE_FIRST
    moved = _landed_status(earlier)
    if moved is not None:
        return moved
    data = _payload(earlier["payload"]) or {}
    named = _first_str(data, _PAYLOAD_PRIOR)
    return named if named is not None else _prior_before(con, earlier)


def _row_status(con: sqlite3.Connection, row: sqlite3.Row) -> tuple[str | None, str | None]:
    """``(status, previous_status)`` for one kernel row.

    A row that moved the card reports the landing and the status it came from — the row's own
    ``from_status``/``previous_status`` when it names one, else the card's history. A row that did not
    move it reports the status the card already had on both sides, so the producer's own
    "no transition" guard stays authoritative instead of this adapter guessing a move.
    """
    landed = _landed_status(row)
    data = _payload(row["payload"]) or {}
    named = _first_str(data, _PAYLOAD_PRIOR)
    prior = named if named is not None else _prior_before(con, row)
    if landed is None:
        return prior, prior
    return landed, prior


def _comment_id(con: sqlite3.Connection, row: sqlite3.Row, data: dict[str, Any]) -> int | str | None:
    """The comment row a ``commented`` event names.

    The kernel's own ``add_comment`` writes ``{"author", "len"}`` without the comment id, so the
    comment is resolved from the board's ``task_comments`` table: the newest comment of that card
    written at or before the event's timestamp. The event row id stays the ledger identity.
    """
    named = data.get("comment_id")
    if named is not None:
        return named
    found = con.execute(
        "SELECT id FROM task_comments WHERE task_id=? AND created_at<=? ORDER BY id DESC LIMIT 1",
        (row["task_id"], int(row["created_at"])),
    ).fetchone()
    return int(found[0]) if found is not None else None


# -- boards ----------------------------------------------------------------------------------------
def _kanban_root() -> Path | None:
    """The board root the kernel resolves: ``HERMES_KANBAN_HOME`` else the default Hermes root.

    ``hermes_cli.kanban_db.kanban_home`` deliberately resolves to the *default* root (boards are
    shared across profiles by design); an explicit ``HERMES_KANBAN_HOME`` pin wins over it.
    """
    override = os.environ.get("HERMES_KANBAN_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    try:
        from hermes_cli.kanban_db import kanban_home

        return kanban_home()
    except Exception:  # noqa: BLE001 - not inside Hermes: nothing to ingest
        return None


def _readable_board(db: Path) -> bool:
    """Whether ``db`` is an initialized board database (never create or migrate one here)."""
    try:
        if not db.is_file():
            return False
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.0)
        try:
            con.execute("SELECT 1 FROM task_events LIMIT 1").fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return False
    return True


def board_dbs() -> list[tuple[str, Path]]:
    """Every board database the kernel would resolve, as ``(board_slug, path)``.

    ``default`` lives at ``<kanban home>/kanban.db``; named boards under
    ``<kanban home>/kanban/boards/<slug>/kanban.db``. A board with a missing or unreadable database
    is skipped, never created.
    """
    pinned = os.environ.get("HERMES_KANBAN_DB", "").strip()
    if pinned:
        db = Path(pinned).expanduser()
        return [("default", db)] if _readable_board(db) else []
    root = _kanban_root()
    if root is None:
        return []
    candidates: list[tuple[str, Path]] = [("default", root / "kanban.db")]
    boards = root / "kanban" / "boards"
    try:
        if boards.is_dir():
            for entry in sorted(boards.iterdir()):
                if entry.is_dir() and not entry.name.startswith("_"):
                    candidates.append((entry.name, entry / "kanban.db"))
    except OSError:
        pass
    return [(board, db) for board, db in candidates if _readable_board(db)]


# -- the ingestion ---------------------------------------------------------------------------------
def _producer() -> Callable[..., None] | None:
    """The slice's producer, or None when the slice is not on this branch (nothing to hand over)."""
    try:
        from .adapters import kanban_events
    except Exception:  # noqa: BLE001 - the slice is not on this branch
        return None
    return kanban_events.hermes_kanban_hook


def _read_cursor(box, board: str) -> tuple[int, int]:
    with box._session() as db:
        row = db.execute(f"SELECT last_row_id, attempts FROM {CURSOR_TABLE} WHERE board=?", (board,)).fetchone()
    return (int(row[0]), int(row[1])) if row is not None else (0, 0)


def _write_cursor(box, board: str, last_row_id: int, attempts: int) -> None:
    with box._session() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(f"INSERT INTO {CURSOR_TABLE}(board, last_row_id, attempts) VALUES(?,?,?) "
                   f"ON CONFLICT(board) DO UPDATE SET last_row_id=excluded.last_row_id, attempts=excluded.attempts",
                   (board, int(last_row_id), int(attempts)))


def ingest_board(box, board: str, db_path: Path, producer: Callable[..., None]) -> int:
    """Hand every new kernel row of one board to ``producer``; returns how many rows were processed."""
    last, attempts = _read_cursor(box, board)
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return 0
    processed = 0
    try:
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT id, task_id, kind, payload, created_at FROM task_events WHERE id > ? ORDER BY id ASC LIMIT ?",
            (last, BATCH),
        ).fetchall()
        for row in rows:
            status, previous = _row_status(con, row)
            data = _payload(row["payload"]) or {}
            if row["kind"] == COMMENT_KIND:
                comment_id = _comment_id(con, row, data)
                if comment_id is None:
                    # Not a card comment (nothing was written): step over it.
                    last, attempts = row["id"], 0
                    continue
                data = {**data, "comment_id": comment_id}
            try:
                producer(board=board, card_id=row["task_id"], kind=row["kind"], event_id=row["id"],
                          payload=data, status=status, previous_status=previous)
            except Exception:  # noqa: BLE001 - a ledger problem must never stop the ingestion
                attempts += 1
                log.warning("hermcp kanban events: row %s of board %s not emitted (attempt %s)",
                            row["id"], board, attempts)
                if attempts < MAX_ATTEMPTS:
                    _write_cursor(box, board, last, attempts)
                    return processed
                # Give up on this row rather than stalling the card's later transitions.
            last, attempts = row["id"], 0
            processed += 1
        _write_cursor(box, board, last, attempts)
        return processed
    except sqlite3.Error:
        log.debug("hermcp kanban events: board %s unreadable", board, exc_info=True)
        return processed
    finally:
        con.close()


def ingest(box, producer: Callable[..., None] | None = None) -> int:
    """One bounded pass over every board; called from the existing Run Watcher tick."""
    if not enabled():
        return 0
    producer = producer or _producer()
    if producer is None:
        return 0
    total = 0
    for board, db_path in board_dbs():
        total += ingest_board(box, board, db_path, producer)
    return total
