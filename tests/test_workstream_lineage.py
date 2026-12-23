"""Workstream lineage (hermcp #175, S5): native creator/decompose lineage inherits membership, nothing else.

Synthetic data only. The Kanban kernel is the minimal schema (``tasks``/``task_comments``/``task_events``)
written the way ``hermes_cli.kanban_db`` writes it: a ``created`` row whose payload names the creator
(``creator_task_id``) or the decomposition root (``from_decompose_of``). Links are exercised through the
real ingestion entry point (``hermes_kanban_hook``) and through the explicit-bind reconcile
(``tools.kanban._reconcile_lineage``), against the real ledger tables.
"""

import json
import sqlite3
import time

import pytest

from hermcp.adapters import kanban_events as KE
from hermcp.adapters import kanban_lineage as KL
from hermcp.adapters import workstream_events as WE
from hermcp.adapters.inbox_store import Inbox
from hermcp.keys import KeyStore
from hermcp.scopes import Scopes
from hermcp.tools import kanban as TK

BOARD = "default"
WS = "ws-lineage-1"
SCHEMA = """
CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL, assignee TEXT,
                    session_id TEXT);
CREATE TABLE task_comments (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                            author TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER,
                          kind TEXT NOT NULL, payload TEXT, created_at INTEGER NOT NULL);
"""


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    con = sqlite3.connect(tmp_path / "kanban.db")
    con.executescript(SCHEMA)
    con.commit()
    con.close()
    return tmp_path


@pytest.fixture()
def key_and_box(tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    store = KeyStore(tmp_path / "keys.json")
    key, _ = store.create("subscriber", Scopes(toolsets=["inbox", "kanban"], profiles=["default"]))
    return key, box


def _con(home):
    return sqlite3.connect(home / "kanban.db")


def _card(home, card, *, status="todo", session=None, title="Card"):
    con = _con(home)
    con.execute("INSERT INTO tasks(id, title, status, assignee, session_id) VALUES (?,?,?,?,?)",
                (card, title, status, "developer", session))
    con.commit()
    con.close()


def _created(home, card, payload=None):
    """Write the native ``created`` row exactly as the kernel does; returns ``(row_id, payload)``."""
    body = {"assignee": "developer", "status": "todo", "parents": [], **(payload or {})}
    con = _con(home)
    cur = con.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?,?,?,?)",
                      (card, "created", json.dumps(body), int(time.time())))
    con.commit()
    con.close()
    return cur.lastrowid, body


def _ingest_created(box, home, card, payload, board=BOARD):
    """Deliver one created row through the real ingestion producer, as the Run Watcher tick does."""
    event_id, body = _created(home, card, payload)
    KE.hermes_kanban_hook(board=board, card_id=card, kind="created", event_id=event_id, payload=body,
                          status="todo", inbox=box)
    return event_id


def _members(box):
    with box._session() as db:
        return {r["ref"]: dict(r) for r in db.execute(
            "SELECT ref, scope, workstream_id, owner_key_id, lineage_from, lineage_via FROM ws_nodes "
            "WHERE kind='card' ORDER BY ref")}


def _ws(box, key, ws_id=WS):
    box.ws_open(ws_id, key.id, key.name)


def _bind(box, key, card, ws_id=WS, board=BOARD):
    box.ws_bind(ws_id, key.id, "card", card, scope=board, board=board)


def _typed_updates(box):
    with box._session() as db:
        return db.execute("SELECT COUNT(*) FROM events WHERE origin='mcp_event' AND kind=?",
                          (WE.UPDATED,)).fetchone()[0]


# -- inheritance from a native creator --------------------------------------------------------------
def test_creator_child_inherits_the_members_workstream_and_owner(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_A")
    _ws(box, key)
    _bind(box, key, "t_A")
    _card(home, "t_B")
    _ingest_created(box, home, "t_B", {"creator_task_id": "t_A"})

    got = _members(box)
    assert got["t_B"] == {"ref": "t_B", "scope": BOARD, "workstream_id": WS, "owner_key_id": key.id,
                          "lineage_from": "t_A", "lineage_via": "creator"}
    assert got["t_A"]["lineage_from"] is None and got["t_A"]["lineage_via"] is None   # explicit root untouched


def test_nested_chain_a_b_c_links_every_level_deterministically(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_A")
    _ws(box, key)
    _bind(box, key, "t_A")
    for child, parent in (("t_B", "t_A"), ("t_C", "t_B")):
        _card(home, child)
        _ingest_created(box, home, child, {"creator_task_id": parent})
    got = _members(box)
    assert [(c, got[c]["lineage_from"]) for c in ("t_B", "t_C")] == [("t_B", "t_A"), ("t_C", "t_B")]
    assert {got[c]["workstream_id"] for c in got} == {WS}


def test_decomposition_child_inherits_through_from_decompose_of(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_root")
    _ws(box, key)
    _bind(box, key, "t_root")
    _card(home, "t_sub")
    _ingest_created(box, home, "t_sub", {"from_decompose_of": "t_root", "by": "decomposer"})
    assert _members(box)["t_sub"]["lineage_via"] == "decompose"
    assert _members(box)["t_sub"]["workstream_id"] == WS


def test_creator_and_decompose_naming_one_workstream_link_by_creator_first(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_A")
    _card(home, "t_R")
    _ws(box, key)
    _bind(box, key, "t_A")
    _bind(box, key, "t_R")
    _card(home, "t_C")
    _ingest_created(box, home, "t_C", {"creator_task_id": "t_A", "from_decompose_of": "t_R"})
    assert _members(box)["t_C"]["lineage_from"] == "t_A" and _members(box)["t_C"]["lineage_via"] == "creator"


# -- what is NOT evidence ----------------------------------------------------------------------------
def test_dependency_title_comment_and_shared_session_never_link(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_A", session="s_shared", title="Build the thing")
    _ws(box, key)
    _bind(box, key, "t_A")
    _card(home, "t_D", title="Build the thing", session="s_shared")
    con = _con(home)
    con.execute("INSERT INTO task_comments(task_id, author, body, created_at) VALUES ('t_A','dev','see t_D',1)")
    con.commit()
    con.close()
    # A dependency on t_A (parents), the same title and the same session, but no creator or decompose field.
    _ingest_created(box, home, "t_D", {"parents": ["t_A"], "status": "todo"})
    assert "t_D" not in _members(box)


def test_child_with_a_non_member_creator_stays_unlinked(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_free")
    _card(home, "t_kid")
    _ingest_created(box, home, "t_kid", {"creator_task_id": "t_free"})
    assert _members(box) == {}


def test_malformed_or_absent_lineage_fields_link_nothing(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_A")
    _ws(box, key)
    _bind(box, key, "t_A")
    for name, payload in (("t_x1", {"creator_task_id": ["t_A"]}), ("t_x2", {"creator_task_id": " t_A"}),
                          ("t_x3", {"creator_task_id": None}), ("t_x4", {})):
        _card(home, name)
        _ingest_created(box, home, name, payload)
    assert set(_members(box)) == {"t_A"}


def test_cross_board_parent_id_never_matches(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_A")
    _ws(box, key)
    _bind(box, key, "t_A", board=BOARD)
    _card(home, "t_B")
    _ingest_created(box, home, "t_B", {"creator_task_id": "t_A"}, board="other-board")
    assert set(_members(box)) == {"t_A"}


# -- ambiguity and authority -------------------------------------------------------------------------
def test_two_workstreams_named_by_sources_stay_unlinked(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_A")
    _card(home, "t_R")
    _ws(box, key, "ws-one-1")
    _ws(box, key, "ws-two-1")
    _bind(box, key, "t_A", ws_id="ws-one-1")
    _bind(box, key, "t_R", ws_id="ws-two-1")
    _card(home, "t_C")
    _ingest_created(box, home, "t_C", {"creator_task_id": "t_A", "from_decompose_of": "t_R"})
    assert "t_C" not in _members(box)


def test_unresolved_second_source_defers_inheritance(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_A")
    _ws(box, key)
    _bind(box, key, "t_A")
    _card(home, "t_C")
    _ingest_created(box, home, "t_C", {"creator_task_id": "t_A", "from_decompose_of": "t_loose"})
    assert "t_C" not in _members(box)
    # Once both exact sources resolve to the same workstream the late walk links it.
    _card(home, "t_loose")
    _bind(box, key, "t_loose")
    assert KL.reconcile_bound_card(box, BOARD, "t_loose")["linked"] == 1
    assert _members(box)["t_C"]["workstream_id"] == WS


def test_expired_workstream_inherits_nothing(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_A")
    _ws(box, key)
    _bind(box, key, "t_A")
    with box._session() as db:
        db.execute("UPDATE workstreams SET expires_at=? WHERE id=?", (time.time() - 5, WS))
    _card(home, "t_B")
    _ingest_created(box, home, "t_B", {"creator_task_id": "t_A"})
    assert "t_B" not in _members(box)


def test_parent_owned_by_a_foreign_key_inherits_nothing(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_A")
    _ws(box, key)
    _bind(box, key, "t_A")
    with box._session() as db:
        db.execute("UPDATE ws_nodes SET owner_key_id='key-foreign' WHERE ref='t_A'")
    _card(home, "t_B")
    _ingest_created(box, home, "t_B", {"creator_task_id": "t_A"})
    assert "t_B" not in _members(box)


def test_explicit_member_of_another_workstream_is_never_moved(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_A")
    _card(home, "t_B")
    _ws(box, key, "ws-one-1")
    _ws(box, key, "ws-two-1")
    _bind(box, key, "t_A", ws_id="ws-one-1")
    _bind(box, key, "t_B", ws_id="ws-two-1")
    _ingest_created(box, home, "t_B", {"creator_task_id": "t_A"})
    got = _members(box)["t_B"]
    assert got["workstream_id"] == "ws-two-1" and got["lineage_from"] is None


# -- late reconcile, duplicates, restart --------------------------------------------------------------
def test_late_bind_reconciles_native_descendants_nested(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_A")
    _created(home, "t_A", {})
    _card(home, "t_B")
    _created(home, "t_B", {"creator_task_id": "t_A"})
    _card(home, "t_C")
    _created(home, "t_C", {"from_decompose_of": "t_B"})
    _ws(box, key)
    _bind(box, key, "t_A")
    stats = KL.reconcile_bound_card(box, BOARD, "t_A")
    got = _members(box)
    assert got["t_B"]["lineage_from"] == "t_A" and got["t_C"]["lineage_from"] == "t_B"
    assert stats["linked"] == 2 and stats["truncated"] is False


def test_bind_tool_path_reconciles_and_never_raises(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_A")
    _created(home, "t_A", {})
    _card(home, "t_B")
    _created(home, "t_B", {"creator_task_id": "t_A"})
    _ws(box, key)
    _bind(box, key, "t_A")
    assert TK._reconcile_lineage(box, BOARD, "t_A") is None
    assert _members(box)["t_B"]["lineage_from"] == "t_A"
    (home / "kanban.db").unlink()
    assert TK._reconcile_lineage(box, BOARD, "t_A") is None      # unreadable board: still no exception


def test_reconcile_and_redelivery_are_idempotent_across_restart(home, key_and_box, tmp_path):
    key, box = key_and_box
    _card(home, "t_A")
    _ws(box, key)
    _bind(box, key, "t_A")
    _card(home, "t_B")
    event_id, body = _created(home, "t_B", {"creator_task_id": "t_A"})
    assert KL.reconcile_bound_card(box, BOARD, "t_A")["linked"] == 1
    assert KL.reconcile_bound_card(box, BOARD, "t_A")["linked"] == 0
    assert KL.link_created_row(BOARD, "t_B", body, inbox=box) is False
    KE.hermes_kanban_hook(board=BOARD, card_id="t_B", kind="created", event_id=event_id, payload=body,
                          status="todo", inbox=box)
    restarted = Inbox(tmp_path / "inbox.db")              # a new process over the same ledger
    assert KL.reconcile_bound_card(restarted, BOARD, "t_A")["linked"] == 0
    with restarted._session() as db:
        assert db.execute("SELECT COUNT(*) FROM ws_nodes WHERE ref='t_B'").fetchone()[0] == 1


def test_inherited_member_is_projected_like_any_direct_member(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_A")
    _ws(box, key)
    _bind(box, key, "t_A")
    _card(home, "t_B")
    _ingest_created(box, home, "t_B", {"creator_task_id": "t_A"})
    before = _typed_updates(box)
    KE.hermes_kanban_hook(board=BOARD, card_id="t_B", kind="status", event_id=900001,
                          payload={"status": "running"}, status="running", previous_status="todo", inbox=box)
    assert _typed_updates(box) == before + 1


def test_late_membership_replays_retained_source_once(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_A")
    _ws(box, key)
    _card(home, "t_B")
    _created(home, "t_B", {"creator_task_id": "t_A"})
    KE.hermes_kanban_hook(board=BOARD, card_id="t_B", kind="status", event_id=900002,
                          payload={"status": "running"}, status="running", previous_status="todo", inbox=box)
    assert _typed_updates(box) == 0
    _bind(box, key, "t_A")
    assert KL.reconcile_bound_card(box, BOARD, "t_A")["linked"] == 1
    assert _typed_updates(box) == 1
    assert KL.reconcile_bound_card(box, BOARD, "t_A")["linked"] == 0
    assert _typed_updates(box) == 1


def test_two_sources_that_bind_to_different_workstreams_in_any_order_never_link(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_A")
    _card(home, "t_R")
    _ws(box, key, "ws-one-1")
    _ws(box, key, "ws-two-1")
    _bind(box, key, "t_A", ws_id="ws-one-1")
    _card(home, "t_C")
    _ingest_created(box, home, "t_C", {"creator_task_id": "t_A", "from_decompose_of": "t_R"})
    assert "t_C" not in _members(box)
    _bind(box, key, "t_R", ws_id="ws-two-1")
    assert KL.reconcile_bound_card(box, BOARD, "t_R")["linked"] == 0
    assert "t_C" not in _members(box)


def test_exact_candidates_and_truncation(home, key_and_box, monkeypatch):
    key, box = key_and_box
    monkeypatch.setattr(KL, "MAX_CANDIDATES", 1)
    _card(home, "t_A")
    _ws(box, key)
    _bind(box, key, "t_A")
    for child in ("t_noise", "t_B", "t_C"):
        _card(home, child)
    _created(home, "t_noise", {"parents": ["t_A"]})
    _created(home, "t_B", {"creator_task_id": "t_A"})
    _created(home, "t_C", {"creator_task_id": "t_A"})
    assert KL.reconcile_bound_card(box, BOARD, "t_A") == {"linked": 1, "truncated": True}
    assert set(_members(box)) == {"t_A", "t_B"}


def test_depth_and_node_bounds_stop_the_walk_and_report_truncation(home, key_and_box, monkeypatch):
    key, box = key_and_box
    monkeypatch.setattr(KL, "MAX_DEPTH", 2)
    _card(home, "t_0")
    _ws(box, key)
    _bind(box, key, "t_0")
    prev = "t_0"
    for i in range(1, 5):
        card = f"t_{i}"
        _card(home, card)
        _created(home, card, {"creator_task_id": prev})
        prev = card
    stats = KL.reconcile_bound_card(box, BOARD, "t_0")
    assert stats["truncated"] is True
    assert set(_members(box)) == {"t_0", "t_1", "t_2"}


def test_unreadable_board_fails_closed_without_raising(home, key_and_box):
    key, box = key_and_box
    _card(home, "t_A")
    _ws(box, key)
    _bind(box, key, "t_A")
    (home / "kanban.db").unlink()
    stats = KL.reconcile_bound_card(box, BOARD, "t_A")
    assert stats["linked"] == 0 and set(_members(box)) == {"t_A"}


def test_schema_migration_adds_audit_columns_and_keeps_existing_members(tmp_path):
    path = tmp_path / "inbox.db"
    con = sqlite3.connect(path)
    con.executescript("""
CREATE TABLE workstreams (id TEXT PRIMARY KEY, owner_key_id TEXT NOT NULL, owner_key_name TEXT NOT NULL,
                          created_at REAL NOT NULL, last_seen REAL NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE ws_nodes (kind TEXT NOT NULL, scope TEXT NOT NULL, ref TEXT NOT NULL,
                       workstream_id TEXT NOT NULL, owner_key_id TEXT NOT NULL,
                       profile TEXT, board TEXT, session_id TEXT, session_scope TEXT, bound_at REAL NOT NULL,
                       PRIMARY KEY(kind, scope, ref));
INSERT INTO ws_nodes VALUES ('card','default','t_old','ws-old-1','k1',NULL,'default',NULL,NULL,1.0);
""")
    con.commit()
    con.close()
    Inbox(path)
    con = sqlite3.connect(path)
    cols = {r[1] for r in con.execute("PRAGMA table_info(ws_nodes)")}
    row = con.execute("SELECT ref, workstream_id, lineage_from, lineage_via FROM ws_nodes").fetchone()
    con.close()
    assert {"lineage_from", "lineage_via"} <= cols
    assert row == ("t_old", "ws-old-1", None, None)
