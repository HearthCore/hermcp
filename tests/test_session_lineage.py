"""Native session lineage (hermcp #177, S6): proven segments and delegate children, read-only and fail-closed.

Synthetic data only. Each test builds a minimal ``sessions`` table (the columns the reader selects, same
names as the installed Hermes schema) in a temporary state.db and calls the real entry point
``adapters.session_lineage.resolve``. Nothing is written to a live store.
"""

import json
import sqlite3

import pytest

from hermcp.adapters import session_lineage as SL

DDL = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY, parent_session_id TEXT, source TEXT, end_reason TEXT,
    started_at REAL NOT NULL, model_config TEXT);
"""


def _db(tmp_path, rows, name="state.db"):
    path = tmp_path / name
    con = sqlite3.connect(path)
    con.executescript(DDL)
    for i, (sid, parent, source, end, cfg) in enumerate(rows):
        con.execute(
            "INSERT INTO sessions VALUES (?,?,?,?,?,?)", (sid, parent, source, end, 1000.0 + i, None if cfg is None else json.dumps(cfg))
        )
    con.commit()
    con.close()
    return path


def _ids(res):
    return res.segments, res.delegates


# -- positive lineage ---------------------------------------------------------------------------------------


def test_delegate_child_of_member_is_proven(tmp_path):
    db = _db(
        tmp_path,
        [
            ("P", None, "cli", None, {}),
            ("D", "P", "subagent", "completed", {"_delegate_from": "P", "_subagent_id": "a1"}),
        ],
    )
    res = SL.resolve(db, "P")
    assert res.status == SL.OK
    assert res.segments == ("P",)
    assert res.delegates == ("D",)


def test_compression_continuation_is_followed_to_tip(tmp_path):
    db = _db(
        tmp_path,
        [
            ("P1", None, "cli", "compression", {}),
            ("P2", "P1", "cli", "compression", {}),
            ("P3", "P2", "cli", None, {}),
        ],
    )
    res = SL.resolve(db, "P1")
    assert res.status == SL.OK
    assert res.segments == ("P1", "P2", "P3")


def test_delegate_of_rotated_segment_is_found_through_the_chain(tmp_path):
    db = _db(
        tmp_path,
        [
            ("P1", None, "cli", "compression", {}),
            ("D", "P1", "subagent", "completed", {"_delegate_from": "P1"}),
            ("P2", "P1", "cli", None, {}),
            ("E", "P2", "subagent", "completed", {"_delegate_from": "P2"}),
        ],
    )
    res = SL.resolve(db, "P1")
    assert res.status == SL.OK
    assert res.segments == ("P1", "P2")
    assert res.delegates == ("D", "E")


def test_continuation_inheriting_root_delegate_marker_is_still_compression(tmp_path):
    # A compression continuation copies model_config, so its _delegate_from names the root delegator,
    # not its own parent: it must count as a continuation of P1 and must not be mistaken for a delegate.
    db = _db(
        tmp_path,
        [
            ("ROOT", None, "cli", None, {}),
            ("P1", "ROOT", "subagent", "compression", {"_delegate_from": "ROOT"}),
            ("P2", "P1", "subagent", None, {"_delegate_from": "ROOT"}),
        ],
    )
    res = SL.resolve(db, "P1")
    assert res.status == SL.OK
    assert res.segments == ("P1", "P2")
    assert res.delegates == ()


# -- negative lineage: never linked ----------------------------------------------------------------------------


def test_marker_naming_another_parent_is_not_a_delegate(tmp_path):
    db = _db(
        tmp_path,
        [
            ("P", None, "cli", None, {}),
            ("X", "P", "subagent", None, {"_delegate_from": "SOMEONE_ELSE"}),
        ],
    )
    assert SL.resolve(db, "P").delegates == ()


def test_plain_child_without_marker_is_not_linked(tmp_path):
    db = _db(
        tmp_path,
        [
            ("P", None, "cli", None, {}),
            ("C", "P", "cli", None, {}),
        ],
    )
    res = SL.resolve(db, "P")
    assert res.status == SL.OK
    assert res.segments == ("P",)
    assert res.delegates == ()


def test_branch_and_reset_children_are_never_followed(tmp_path):
    db = _db(
        tmp_path,
        [
            ("P", None, "cli", "compression", {}),
            ("BR", "P", "cli", None, {"_branched_from": "P"}),
            ("RS", "P", "cli", None, {"_reset_from": "P"}),
        ],
    )
    res = SL.resolve(db, "P")
    assert res.segments == ("P",)
    assert res.delegates == ()


def test_new_session_after_reset_parent_is_not_a_continuation(tmp_path):
    # /new ends the old session with a reset reason, never ``compression``.
    db = _db(
        tmp_path,
        [
            ("P", None, "cli", "session_reset", {}),
            ("N", "P", "cli", None, {}),
        ],
    )
    assert SL.resolve(db, "P").segments == ("P",)


def test_tool_sourced_child_of_compressed_parent_is_not_followed(tmp_path):
    db = _db(
        tmp_path,
        [
            ("P", None, "cli", "compression", {}),
            ("T", "P", "tool", None, {}),
        ],
    )
    assert SL.resolve(db, "P").segments == ("P",)


def test_two_compression_continuations_are_ambiguous_and_fail_closed(tmp_path):
    db = _db(
        tmp_path,
        [
            ("P", None, "cli", "compression", {}),
            ("A", "P", "cli", None, {}),
            ("B", "P", "cli", None, {}),
        ],
    )
    res = SL.resolve(db, "P")
    assert res.status == SL.AMBIGUOUS
    assert _ids(res) == ((), ())


def test_self_parent_cycle_is_ambiguous_not_an_infinite_walk(tmp_path):
    db = _db(tmp_path, [("P", "P", "cli", "compression", {})])
    assert SL.resolve(db, "P").status == SL.AMBIGUOUS


# -- scope, identity and read failures --------------------------------------------------------------------------


def test_unknown_member_is_missing(tmp_path):
    db = _db(tmp_path, [("P", None, "cli", None, {})])
    assert SL.resolve(db, "NOPE").status == SL.MISSING


def test_blank_member_id_is_missing_without_a_query(tmp_path):
    assert SL.resolve(tmp_path / "state.db", "   ").status == SL.MISSING


def test_unreadable_model_config_fails_closed(tmp_path):
    path = tmp_path / "state.db"
    con = sqlite3.connect(path)
    con.executescript(DDL)
    con.execute("INSERT INTO sessions VALUES ('P',NULL,'cli',NULL,1000.0,'{not json')")
    con.execute("INSERT INTO sessions VALUES ('D','P','subagent',NULL,1001.0,'{\"_delegate_from\":\"P\"}')")
    con.commit()
    con.close()
    res = SL.resolve(path, "P")
    assert res.status == SL.UNREADABLE
    assert res.delegates == ()


def test_invalid_child_marker_blocks_ambiguous_lineage(tmp_path):
    db = _db(
        tmp_path,
        [
            ("P", None, "cli", "compression", {}),
            ("BAD", "P", "cli", None, {"_reset_from": ["P"]}),
            ("D", "P", "subagent", None, {"_delegate_from": "P"}),
        ],
    )
    res = SL.resolve(db, "P")
    assert res.status == SL.UNREADABLE
    assert _ids(res) == ((), ())


def test_tool_and_conflicting_delegate_markers_are_excluded(tmp_path):
    db = _db(
        tmp_path,
        [
            ("P", None, "cli", "compression", {}),
            ("T", "P", "tool", None, {"_delegate_from": "P"}),
            ("F", "P", "subagent", None, {"_delegate_from": "P", "_branched_from": "P"}),
        ],
    )
    res = SL.resolve(db, "P")
    assert res.status == SL.OK
    assert _ids(res) == (("P",), ())


def test_invalid_native_row_type_fails_closed(tmp_path):
    db = _db(tmp_path, [("P", None, "cli", None, {})])
    with sqlite3.connect(db) as con:
        con.execute("UPDATE sessions SET started_at='invalid' WHERE id='P'")
    res = SL.resolve(db, "P")
    assert res.status == SL.UNREADABLE
    assert _ids(res) == ((), ())


def test_missing_or_garbage_database_fails_closed(tmp_path):
    assert SL.resolve(tmp_path / "absent.db", "P").status == SL.UNREADABLE
    garbage = tmp_path / "state.db"
    garbage.write_bytes(b"this is not sqlite" * 100)
    assert SL.resolve(garbage, "P").status == SL.UNREADABLE


def test_other_profile_store_is_isolated(tmp_path):
    # The same child id exists only in another profile's store: it must not appear here.
    this = _db(tmp_path, [("P", None, "cli", None, {})], name="developer.db")
    _db(tmp_path, [("P", None, "cli", None, {}), ("D", "P", "subagent", None, {"_delegate_from": "P"})], name="other.db")
    assert SL.resolve(this, "P").delegates == ()


def test_read_only_connection_refuses_writes(tmp_path):
    db = _db(tmp_path, [("P", None, "cli", None, {})])
    con = SL.open_readonly(db)
    assert con is not None
    with pytest.raises(sqlite3.OperationalError):
        con.execute("INSERT INTO sessions VALUES ('X',NULL,'cli',NULL,1.0,NULL)")
    con.close()


def test_bounded_children_report_truncation(tmp_path, monkeypatch):
    db = _db(tmp_path, [("P", None, "cli", None, {})] + [(f"D{i}", "P", "subagent", None, {"_delegate_from": "P"}) for i in range(5)])
    monkeypatch.setattr(SL, "MAX_CHILDREN", 2)
    res = SL.resolve(db, "P")
    assert res.status == SL.TRUNCATED
    assert _ids(res) == ((), ())


# -- replay / restart --------------------------------------------------------------------------------------------


def test_replay_and_restart_are_deterministic(tmp_path):
    db = _db(
        tmp_path,
        [
            ("P1", None, "cli", "compression", {}),
            ("D", "P1", "subagent", None, {"_delegate_from": "P1"}),
            ("P2", "P1", "cli", None, {}),
        ],
    )
    first = SL.resolve(db, "P1")
    second = SL.resolve(db, "P1")  # same process, fresh connection
    assert _ids(first) == _ids(second) == (("P1", "P2"), ("D",))
    assert first.status == second.status == SL.OK


def test_resolve_writes_nothing(tmp_path):
    db = _db(tmp_path, [("P", None, "cli", None, {}), ("D", "P", "subagent", None, {"_delegate_from": "P"})])
    before = db.read_bytes()
    SL.resolve(db, "P")
    assert db.read_bytes() == before
