"""The production path end to end: kernel rows -> the tailer -> the slice producer -> the ledger.

These tests drive the **shared ingestion adapter** (``hermcp.kanban_events_hook.ingest_board``) rather
than the producer directly, because that is the call site the Run Watcher tick uses. The producer is
the real ``adapters.kanban_events.hermes_kanban_hook`` (no recorder), so what lands in the ledger is
what the tailer actually handed it: a wrong status fact on the adapter side shows up here as a
missing or wrong transition, not as a silently accepted one.

The board is the minimal kernel schema (``tasks``/``task_comments``/``task_events``); every row is
written exactly as ``hermes_cli.kanban_db`` writes it — including the ``created`` row's payload naming
its landing, and a ``claimed`` row naming only the lock and the run.
"""

import json
import sqlite3
import time

import pytest

from hermcp import kanban_events_hook as hook
from hermcp.adapters import kanban_events as KE
from hermcp.adapters import inbox_store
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
def board(home, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    db = home / "kanban.db"
    con = sqlite3.connect(db)
    con.executescript(_SCHEMA)
    con.execute("INSERT INTO tasks VALUES (?, 'Card A', 'triage', 'developer')", (CARD,))
    con.commit()
    con.close()
    return db


@pytest.fixture()
def box(tmp_path, monkeypatch):
    """The ledger the producer writes to.

    The tailer hands the producer no inbox, so the producer resolves the ledger from the process
    settings (``<HERMES_HOME>/plugin-data/hermcp/inbox.db``) and ``get_inbox`` caches per path. The
    test's Inbox is installed as that cached instance, so the assertions read the very ledger the
    production path wrote.
    """
    path = tmp_path / "inbox.db"
    inbox = Inbox(path)
    monkeypatch.setattr(inbox_store, "_STORES", {str(path): inbox})
    return inbox


def kernel(db, kind, payload=None, status=None, card=CARD):
    """One kernel write exactly as ``hermes_cli.kanban_db`` does it: the row, then the landed status."""
    con = sqlite3.connect(db)
    cur = con.execute(
        "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?,?,?,?)",
        (card, kind, json.dumps(payload) if payload is not None else None, int(time.time())),
    )
    if status is not None:
        con.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, card))
    con.commit()
    con.close()
    return cur.lastrowid


def ledger(box):
    """The typed events the ledger holds, oldest first, as ``(kind, payload)``."""
    with box._session() as db:
        rows = db.execute(
            "SELECT kind, event_payload FROM events WHERE origin='mcp_event' ORDER BY id"
        ).fetchall()
    return [(kind, json.loads(payload)) for kind, payload in rows]


def transitions(box):
    return [(p["from_status"], p["to_status"]) for kind, p in ledger(box) if "to_status" in p]


def _install_ledger(box):
    """Make ``box`` the ledger the producer resolves from the process settings.

    The tailer hands the producer no inbox, so the producer resolves the ledger from the process
    settings (``<HERMES_HOME>/plugin-data/hermcp/inbox.db``). ``get_inbox`` keys its cache by path
    and rebuilds a store whose configured limits differ from the ones it is asked for, so the test's
    own Inbox is installed under the resolved path with exactly the process limits.
    """
    from hermcp.settings import load_settings

    settings = load_settings()
    box.max_events = settings.inbox_max_events
    box.retention_days = settings.inbox_retention_days
    box.rate_per_min = settings.inbox_rate_per_min
    box.run_max_events = settings.inbox_run_max_events
    box.watch_max_per_key = settings.inbox_watch_max_per_key
    box.watch_ttl_s = settings.inbox_watch_ttl_hours * 3600.0
    box.join_window_min = settings.inbox_join_window_min
    inbox_store._STORES.clear()
    inbox_store._STORES[str(settings.data / "inbox.db")] = box
    return settings


def tick(box, board):
    _install_ledger(box)
    return hook.ingest_board(box, BOARD, board, KE.hermes_kanban_hook)


def test_the_ledger_the_tailer_writes_is_the_one_we_read(board, box):
    """Guard for the tests below: the producer really writes this Inbox, not another one."""
    settings = _install_ledger(box)
    assert inbox_store.get_inbox(settings) is box
    kernel(board, "created", {"status": "ready"}, status="ready")
    assert tick(box, board) == 1
    assert transitions(box) == [("triage", "ready")]


def test_the_full_lifecycle_delivers_every_real_transition(board, box):
    """create -> claim -> comment -> request_review -> complete, through the tailer, one tick each."""
    kernel(board, "created", {"assignee": "developer", "status": "ready", "parents": []}, status="ready")
    tick(box, board)
    kernel(board, "claimed", {"lock": "developer", "expires": int(time.time()) + 60, "run_id": 1},
           status="running")
    tick(box, board)
    con = sqlite3.connect(board)
    comment_id = con.execute(
        "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?,?,?,?)",
        (CARD, "developer", "SYNTHETIC body text", int(time.time())),
    ).lastrowid
    con.commit()
    con.close()
    kernel(board, "commented", {"author": "developer", "len": 19})
    tick(box, board)
    kernel(board, "review_requested", {"summary": None, "implementer": "developer", "reviewer": "qa-reviewer"},
           status="review")
    tick(box, board)
    kernel(board, "completed", {"result_len": 2, "summary": "ok"}, status="done")
    tick(box, board)

    assert transitions(box) == [
        ("triage", "ready"),   # created: the payload names the landing, not the kind's sound
        ("ready", "running"),  # claimed: the payload names no status at all
        ("running", "review"),
        ("review", "done"),
    ]
    comments = [p for kind, p in ledger(box) if "comment_id" in p]
    assert [c["comment_id"] for c in comments] == [str(comment_id)]
    assert "SYNTHETIC" not in json.dumps(ledger(box))


def test_block_unblock_and_reopen_deliver_their_landings(board, box):
    kernel(board, "created", {"status": "ready"}, status="ready")
    kernel(board, "claimed", {"lock": "developer", "run_id": 1}, status="running")
    kernel(board, "blocked", {"reason": "waiting", "kind": None, "recurrences": 1, "source_status": "ready"},
           status="blocked")
    kernel(board, "unblocked", None, status="ready")
    tick(box, board)
    assert transitions(box) == [("triage", "ready"), ("ready", "running"), ("running", "blocked"),
                                ("blocked", "ready")]

    other = "t_other001"
    con = sqlite3.connect(board)
    con.execute("INSERT INTO tasks VALUES (?, 'Card B', 'triage', 'developer')", (other,))
    con.commit()
    con.close()
    kernel(board, "created", {"status": "ready"}, status="ready", card=other)
    kernel(board, "claimed", {"lock": "developer", "run_id": 2}, status="running", card=other)
    kernel(board, "review_requested", {"implementer": "developer", "reviewer": "qa-reviewer"}, status="review",
           card=other)
    kernel(board, "review_reopened", {"status": "ready", "implementer": "developer"}, status="ready", card=other)
    tick(box, board)
    assert transitions(box)[4:] == [("triage", "ready"), ("ready", "running"), ("running", "review"),
                                    ("review", "ready")]


def test_a_row_that_did_not_move_the_card_delivers_nothing(board, box):
    """A heartbeat (and any other non-moving row) must not look like a transition."""
    kernel(board, "created", {"status": "ready"}, status="ready")
    kernel(board, "claimed", {"lock": "developer", "run_id": 1}, status="running")
    kernel(board, "heartbeat", None, status="running")
    tick(box, board)
    assert transitions(box) == [("triage", "ready"), ("ready", "running")]


def test_the_second_tick_appends_nothing(board, box):
    """The ledger cursor is the dedupe: a repeated tick over the same rows adds no event."""
    kernel(board, "created", {"status": "ready"}, status="ready")
    kernel(board, "claimed", {"lock": "developer", "run_id": 1}, status="running")
    assert tick(box, board) == 2
    assert tick(box, board) == 0
    assert transitions(box) == [("triage", "ready"), ("ready", "running")]
