"""The shared Kanban event call site: kernel hook -> slice producer, read-only and best effort.

Synthetic values only; every test runs against a temporary HERMES_HOME with its own board database.
"""

import json
import sqlite3
import time

import pytest

from hermcp import kanban_events_hook as hook
from hermcp.adapters import mcp_events
from hermcp.adapters.inbox_store import get_inbox
from hermcp.settings import load_settings

KE = pytest.importorskip("hermcp.adapters.kanban_events", reason="the Kanban slice is not on this branch")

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


def kernel(db, kind, payload=None, status=None):
    """Write one kernel event the way hermes_cli.kanban_db does, then move the card."""
    con = sqlite3.connect(db)
    cur = con.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?,?,?,?)",
                      (CARD, kind, json.dumps(payload) if payload is not None else None, int(time.time())))
    if status is not None:
        con.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, CARD))
    con.commit()
    con.close()
    return cur.lastrowid


def ledger(home):
    box = get_inbox(load_settings({"HERMES_HOME": str(home)}))
    with box._session() as db:
        return [dict(row) for row in db.execute(
            "SELECT kind, event_identity, event_payload FROM events WHERE origin='mcp_event' ORDER BY id")]


def test_status_transition_is_emitted_once_per_kernel_row(board, home):
    # The kernel's ``status`` row names only the landed status; the prior one comes from the card's
    # own earlier history, so the card starts in ``todo`` and the row lands it in ``ready``.
    kernel(board, "created", {"status": "todo"}, status="todo")
    row = kernel(board, "status", {"status": "ready", "requested_status": "ready"}, status="ready")
    hook.handle_task_updated(task_id=CARD, board=BOARD, assignee="developer", run_id=None,
                             changed_fields=["status"])
    rows = ledger(home)
    assert [r["kind"] for r in rows] == [KE.STATUS_CHANGED]
    assert json.loads(rows[0]["event_payload"])["from_status"] == "todo"
    assert json.loads(rows[0]["event_payload"])["to_status"] == "ready"
    # The same committed row observed again appends nothing: the kernel row id is the identity.
    hook.handle_task_updated(task_id=CARD, board=BOARD, changed_fields=["status"])
    assert len(ledger(home)) == 1
    assert rows[0]["event_identity"] == mcp_events.typed_identity(KE.STATUS_CHANGED, f"{BOARD}/{CARD}/status/{row}")


def test_a_row_that_did_not_move_the_card_emits_nothing(board, home):
    kernel(board, "status", {"status": "todo", "from_status": "todo"}, status="todo")
    hook.handle_task_updated(task_id=CARD, board=BOARD, changed_fields=["status"])
    assert ledger(home) == []


def test_comment_row_emits_the_id_and_never_the_body(board, home):
    # The kernel's ``commented`` row carries the author and the body length, never the comment id;
    # the id comes from the ``task_comments`` row the same write inserted.
    con = sqlite3.connect(board)
    con.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?,?,?,?)",
                (CARD, "hermcp:developer", "SYNTHETIC body", int(time.time())))
    con.commit()
    comment_id = con.execute("SELECT id FROM task_comments").fetchone()[0]
    con.close()
    kernel(board, "commented", {"author": "hermcp:developer", "len": 14})
    hook.handle_task_updated(task_id=CARD, board=BOARD, changed_fields=["comment"])
    rows = ledger(home)
    assert [r["kind"] for r in rows] == [KE.COMMENT_ADDED]
    data = json.loads(rows[0]["event_payload"])
    assert data["comment_id"] == str(comment_id)
    assert "body" not in data and "text" not in data
    assert "SYNTHETIC" not in json.dumps(data)


def test_unknown_card_or_board_is_quiet(board, home):
    hook.handle_task_updated(task_id="t_missing", board=BOARD, changed_fields=["status"])
    hook.handle_task_updated(task_id=CARD, board="no-such-board", changed_fields=["status"])
    hook.handle_task_updated(task_id=None, board=BOARD)
    assert ledger(home) == []


def test_switch_off_and_never_raises(board, home, monkeypatch):
    kernel(board, "status", {"status": "ready", "from_status": "todo"}, status="ready")
    monkeypatch.setenv(hook.ENV_SWITCH, "0")
    hook.handle_task_updated(task_id=CARD, board=BOARD, changed_fields=["status"])
    assert ledger(home) == []
    monkeypatch.delenv(hook.ENV_SWITCH)
    # A producer that blows up must not escape into the card write.
    monkeypatch.setattr(KE, "emit_status_change", lambda **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    hook.handle_task_updated(task_id=CARD, board=BOARD, changed_fields=["status"])


def test_register_hooks_attaches_the_observer():
    seen = {}

    class Ctx:
        def register_hook(self, name, fn):
            seen[name] = fn

    assert hook.register_hooks(Ctx()) is True
    assert seen == {"on_kanban_task_updated": hook.handle_task_updated}
