"""The shared Kanban ingestion adapter: board ``task_events`` -> slice producer, driven by the watcher.

Synthetic values only; every test runs against a temporary HERMES_HOME with its own board database and
its own ledger. The producer is a recorder here, so these tests pin the adapter's own contract (which
rows reach the producer, with what status facts, and that a failure never loses or duplicates a row).
"""

import json
import sqlite3
import time

import pytest

from hermcp import kanban_events_hook as hook
from hermcp.adapters.inbox_store import Inbox

BOARD = "default"
CARD = "t_abc12345"

_SCHEMA = """
CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL, assignee TEXT);
CREATE TABLE task_comments (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                            author TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER,
                          kind TEXT NOT NULL, payload TEXT, created_at INTEGER NOT NULL);
"""


@pytest.fixture()
def board(home):
    db = home / "kanban.db"
    con = sqlite3.connect(db)
    con.executescript(_SCHEMA)
    con.execute("INSERT INTO tasks VALUES (?, 'Card A', 'todo', 'developer')", (CARD,))
    con.commit()
    con.close()
    return db


@pytest.fixture()
def box(tmp_path):
    return Inbox(tmp_path / "inbox.db")


class Recorder:
    """Stands in for ``adapters.kanban_events.hermes_kanban_hook``."""

    def __init__(self, fail_on=()):
        self.calls = []
        self.fail_on = set(fail_on)

    def __call__(self, **kwargs):
        if kwargs["event_id"] in self.fail_on:
            raise RuntimeError("ledger unavailable")
        self.calls.append(kwargs)


def kernel(db, kind, payload=None, status=None, card=CARD):
    """Write one kernel event the way hermes_cli.kanban_db does, then move the card."""
    con = sqlite3.connect(db)
    cur = con.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?,?,?,?)",
                      (card, kind, json.dumps(payload) if payload is not None else None, int(time.time())))
    if status is not None:
        con.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, card))
    con.commit()
    con.close()
    return cur.lastrowid


def cursor(box, board=BOARD):
    with box._session() as db:
        row = db.execute("SELECT last_row_id, attempts FROM kanban_ingest WHERE board=?", (board,)).fetchone()
    return (row[0], row[1]) if row is not None else None


def test_every_kernel_row_reaches_the_producer_once(board, box):
    first = kernel(board, "claimed", {"lock": "x", "run_id": 1}, status="running")
    second = kernel(board, "completed", {"summary": "done"}, status="done")
    rec = Recorder()
    assert hook.ingest_board(box, BOARD, board, rec) == 2
    assert [c["event_id"] for c in rec.calls] == [first, second]
    # The cursor is persisted in the ledger: a second pass over the same board appends nothing.
    assert hook.ingest_board(box, BOARD, board, rec) == 0
    assert len(rec.calls) == 2
    assert cursor(box) == (second, 0)


def test_a_moved_row_reports_its_landing_and_where_it_came_from(board, box):
    kernel(board, "created", None, status="triage")
    kernel(board, "promoted", None, status="ready")  # kind names the landing
    kernel(board, "status", {"status": "running", "requested_status": "running"}, status="running")
    kernel(board, "completed", {"summary": "x"}, status="done")
    rec = Recorder()
    hook.ingest_board(box, BOARD, board, rec)
    assert [(c["status"], c["previous_status"]) for c in rec.calls] == [
        ("triage", "triage"), ("ready", "triage"), ("running", "ready"), ("done", "running"),
    ]


def test_a_row_that_did_not_move_the_card_reports_no_transition(board, box):
    """A claim/heartbeat row must not look like a move, even though the card row is already ahead."""
    kernel(board, "created", None, status="triage")
    kernel(board, "claimed", {"lock": "x", "run_id": 1}, status="running")
    kernel(board, "heartbeat", None, status="running")
    kernel(board, "completed", {"summary": "x"}, status="done")
    rec = Recorder()
    hook.ingest_board(box, BOARD, board, rec)
    assert [(c["kind"], c["status"], c["previous_status"]) for c in rec.calls] == [
        ("created", "triage", "triage"),
        # The claim is a real landing (``running``) and the heartbeat did not move the card: it
        # reports the status the card already had on both sides, so the producer's guard suppresses it.
        ("claimed", "running", "triage"),
        ("heartbeat", "running", "running"),
        ("completed", "done", "running"),
    ]


def test_a_prior_status_named_by_the_row_itself_is_used(board, box):
    kernel(board, "status", {"status": "ready", "from_status": "todo"}, status="ready")
    kernel(board, "unblocked", {"status": "ready", "previous_status": "blocked"}, status="ready")
    rec = Recorder()
    hook.ingest_board(box, BOARD, board, rec)
    assert [c["previous_status"] for c in rec.calls] == ["todo", "blocked"]


def test_a_kernel_comment_resolves_its_comment_row(board, box):
    """``add_comment`` writes ``{author, len}`` without the id; the comment row is read instead."""
    con = sqlite3.connect(board)
    cur = con.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?,?,?,?)",
                      (CARD, "developer", "SYNTHETIC body", int(time.time())))
    comment_id = cur.lastrowid
    con.commit()
    con.close()
    kernel(board, "commented", {"author": "developer", "len": 14})
    rec = Recorder()
    hook.ingest_board(box, BOARD, board, rec)
    assert len(rec.calls) == 1
    assert rec.calls[0]["kind"] == "commented"
    assert rec.calls[0]["payload"]["comment_id"] == comment_id
    assert "SYNTHETIC" not in json.dumps(rec.calls[0]["payload"])


def test_a_commented_row_without_a_comment_is_stepped_over(board, box):
    kernel(board, "commented", {"author": "developer", "len": 3})
    after = kernel(board, "blocked", {"reason": "x"}, status="blocked")
    rec = Recorder()
    hook.ingest_board(box, BOARD, board, rec)
    assert [c["event_id"] for c in rec.calls] == [after]


def test_a_failing_row_is_retried_and_never_blocks_the_next_one(board, box):
    first = kernel(board, "status", {"status": "ready"}, status="ready")
    second = kernel(board, "completed", {"summary": "x"}, status="done")
    rec = Recorder(fail_on={first})
    assert hook.ingest_board(box, BOARD, board, rec) == 0  # the failing row holds the cursor
    assert rec.calls == []
    assert cursor(box) == (0, 1)
    rec.fail_on.clear()
    assert hook.ingest_board(box, BOARD, board, rec) == 2  # retried, then the next row follows
    assert [c["event_id"] for c in rec.calls] == [first, second]


def test_a_row_that_keeps_failing_is_given_up_on_after_the_budget(board, box):
    bad = kernel(board, "status", {"status": "ready"}, status="ready")
    good = kernel(board, "completed", {"summary": "x"}, status="done")
    rec = Recorder(fail_on={bad})
    for _ in range(hook.MAX_ATTEMPTS):
        hook.ingest_board(box, BOARD, board, rec)
    assert [c["event_id"] for c in rec.calls] == [good]


def test_a_missing_board_database_is_quiet(box, tmp_path):
    rec = Recorder()
    assert hook.ingest_board(box, BOARD, tmp_path / "nope.db", rec) == 0
    assert rec.calls == []


def test_switch_off_stops_the_ingestion(board, box, monkeypatch):
    kernel(board, "status", {"status": "ready"}, status="ready")
    monkeypatch.setenv(hook.ENV_SWITCH, "0")
    assert hook.ingest(box, Recorder()) == 0
    monkeypatch.delenv(hook.ENV_SWITCH)


def test_ingest_walks_the_boards_the_kernel_resolves(board, box, home, monkeypatch):
    """``ingest`` finds ``<kanban home>/kanban.db`` and named boards under ``kanban/boards``."""
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    named = home / "kanban" / "boards" / "ops"
    named.mkdir(parents=True)
    con = sqlite3.connect(named / "kanban.db")
    con.executescript(_SCHEMA)
    con.execute("INSERT INTO tasks VALUES (?, 'Card B', 'todo', 'developer')", ("t_ops00001",))
    con.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'completed', NULL, ?)",
                ("t_ops00001", int(time.time())))
    con.commit()
    con.close()
    kernel(board, "status", {"status": "ready"}, status="ready")
    rec = Recorder()
    assert hook.ingest(box, rec) == 2
    assert hook.ingest(box, rec) == 0
    assert sorted(c["card_id"] for c in rec.calls) == [CARD, "t_ops00001"]
    # Each board keeps its own cursor in the one ledger.
    assert cursor(box, "default") is not None and cursor(box, "ops") is not None


def test_ingest_is_quiet_without_the_slice(box, monkeypatch):
    """On a branch without the slice's producer there is nothing to hand rows to."""
    monkeypatch.setattr(hook, "_producer", lambda: None)
    assert hook.ingest(box) == 0


def test_the_existing_run_watcher_tick_drives_the_ingestion(board, home, monkeypatch):
    """No loop of its own: the Run Watcher's tick is what runs the adapter."""
    from hermcp.adapters.run_watcher import RunWatcher
    from hermcp.settings import load_settings

    kernel(board, "completed", {"summary": "x"}, status="done")
    rec = Recorder()
    monkeypatch.setattr(hook, "_producer", lambda: rec)
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    watcher = RunWatcher(load_settings({"HERMES_HOME": str(home)}), fetch=lambda *a, **k: (None, None))
    watcher.tick()
    assert [c["card_id"] for c in rec.calls] == [CARD]
