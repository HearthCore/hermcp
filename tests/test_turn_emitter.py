"""#149 turn-end emitter: on_session_end producer and the shared full-plugin hook.

Synthetic identities only (profiles ``developer``, ids ``sess_*`` / ``turn_*``). Each test uses its own
temporary inbox. The opt-in emitter's policy and per-event eligibility are tested in
``test_turn_emitter_policy.py``.
"""
import json
import sqlite3

import pytest

from hermcp.adapters import session_events
from hermcp.adapters.inbox_store import Inbox

NAME = session_events.SESSION_TURN_SETTLED
PROFILE = "developer"
SESSION = "agent:developer:local:dm:dot"


def _box(tmp_path):
    return Inbox(tmp_path / "inbox.db")


def _rows(path):
    db = sqlite3.connect(path)
    try:
        return db.execute("SELECT kind, event_payload FROM events WHERE origin='mcp_event' ORDER BY id").fetchall()
    finally:
        db.close()


# -- status and identity -------------------------------------------------------------------------

@pytest.mark.parametrize("flags,expected", [
    ({"completed": True}, "completed"),
    ({"failed": True}, "failed"),
    ({"interrupted": True}, "interrupted"),
    ({"completed": True, "failed": True}, "failed"),
    ({"completed": True, "interrupted": True}, "interrupted"),
    ({"failed": True, "interrupted": True}, "interrupted"),
    ({"completed": False, "failed": False, "interrupted": False}, None),  # early return: not settled
    ({}, None),
    ({"completed": "yes"}, None),  # only a real bool counts
])
def test_status_precedence_is_interrupted_then_failed_then_completed(flags, expected):
    assert session_events.turn_end_status(flags) == expected


@pytest.mark.parametrize("kwargs", [
    {"session_id": SESSION},                                   # lifecycle call without a turn
    {"session_id": SESSION, "turn_id": ""},
    {"session_id": "", "turn_id": "turn_1"},
    {"session_id": SESSION, "turn_id": 7},
    {"session_id": SESSION, "turn_id": "turn_1", "platform": "subagent"},
])
def test_identity_requires_exact_nonempty_session_and_turn_and_skips_subagents(kwargs):
    assert session_events.turn_end_identity(kwargs) is None


def test_identity_is_the_exact_pair_for_a_real_turn():
    assert session_events.turn_end_identity({"session_id": SESSION, "turn_id": "turn_1",
                                             "platform": "api_server"}) == (SESSION, "turn_1")


# -- producer writes -----------------------------------------------------------------------------

def test_success_writes_one_metadata_only_event_with_the_turn_identity(tmp_path):
    box = _box(tmp_path)
    eid = session_events.emit_turn_end(box, PROFILE, {
        "session_id": SESSION, "turn_id": "turn_1", "task_id": "run_1", "completed": True,
        "failed": False, "interrupted": False, "platform": "api_server",
        "assistant_response": "UNTRUSTED ASSISTANT TEXT", "user_message": "private user text"})
    assert eid
    (kind, raw), = _rows(tmp_path / "inbox.db")
    payload = json.loads(raw)
    assert kind == NAME
    assert payload["turn_id"] == "turn_1" and payload["run_id"] == "run_1"
    assert payload["status"] == "completed" and payload["profile"] == PROFILE
    assert set(payload) == {"profile", "session_id", "run_id", "turn_id", "status", "timestamp"}
    assert "UNTRUSTED" not in raw and "private user text" not in raw


def test_failed_and_interrupted_turns_are_recorded_with_their_status(tmp_path):
    box = _box(tmp_path)
    session_events.emit_turn_end(box, PROFILE, {"session_id": SESSION, "turn_id": "t_fail", "failed": True})
    session_events.emit_turn_end(box, PROFILE, {"session_id": SESSION, "turn_id": "t_stop", "interrupted": True,
                                                "completed": False})
    statuses = [json.loads(raw)["status"] for _, raw in _rows(tmp_path / "inbox.db")]
    assert statuses == ["failed", "interrupted"]


def test_early_return_and_lifecycle_calls_write_nothing(tmp_path):
    box = _box(tmp_path)
    assert session_events.emit_turn_end(box, PROFILE, {"session_id": SESSION, "turn_id": "t_early"}) is None
    assert session_events.emit_turn_end(box, PROFILE, {"session_id": SESSION, "completed": True}) is None
    assert session_events.emit_turn_end(box, PROFILE, {"session_id": SESSION, "turn_id": "t_sub",
                                                       "completed": True, "platform": "subagent"}) is None
    assert _rows(tmp_path / "inbox.db") == []


def test_duplicate_turn_is_deduplicated_across_two_inbox_handles(tmp_path):
    """Two processes (two Inbox handles on one file) reporting the same turn produce one row."""
    first = session_events.emit_turn_end(_box(tmp_path), PROFILE,
                                         {"session_id": SESSION, "turn_id": "t_dup", "completed": True,
                                          "task_id": "reused_task"})
    second = session_events.emit_turn_end(_box(tmp_path), PROFILE,
                                          {"session_id": SESSION, "turn_id": "t_dup", "completed": True,
                                           "task_id": "reused_task"})
    assert first == second
    assert len(_rows(tmp_path / "inbox.db")) == 1


def test_a_reused_task_id_with_a_new_turn_is_a_new_event(tmp_path):
    box = _box(tmp_path)
    session_events.emit_turn_end(box, PROFILE, {"session_id": SESSION, "turn_id": "t_a", "completed": True,
                                                "task_id": "card_1"})
    session_events.emit_turn_end(box, PROFILE, {"session_id": SESSION, "turn_id": "t_b", "completed": True,
                                                "task_id": "card_1"})
    turns = [json.loads(raw)["turn_id"] for _, raw in _rows(tmp_path / "inbox.db")]
    assert turns == ["t_a", "t_b"]


def test_events_survive_a_restart_of_the_store(tmp_path):
    session_events.emit_turn_end(_box(tmp_path), PROFILE,
                                 {"session_id": SESSION, "turn_id": "t_restart", "completed": True})
    _box(tmp_path)  # a fresh handle after a process restart
    assert [json.loads(raw)["turn_id"] for _, raw in _rows(tmp_path / "inbox.db")] == ["t_restart"]


# -- hook registration ---------------------------------------------------------------------------

class _Ctx:
    def __init__(self):
        self.hooks = []

    def register_hook(self, name, fn):
        self.hooks.append((name, fn))


def test_full_plugin_registers_only_on_session_end_and_never_post_llm_call():
    ctx = _Ctx()
    assert session_events.register_hooks(ctx) is True
    assert [name for name, _ in ctx.hooks] == ["on_session_end"]
    assert ctx.hooks[0][1] is session_events.handle_turn_end
