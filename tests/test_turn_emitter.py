"""#149 turn-end emitter: on_session_end producer, opt-in per-profile registration, central inbox writes.

Synthetic identities only (profiles ``developer`` / ``default``, ids ``sess_*`` / ``turn_*``). Each test
uses its own temporary central root and inbox.
"""
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermcp.adapters import session_events
from hermcp.adapters.inbox_store import Inbox

NAME = session_events.SESSION_TURN_SETTLED
PROFILE = "developer"
SESSION = "agent:developer:local:dm:dot"
PLUGIN_DIR = Path(__file__).resolve().parents[1]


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


# -- opt-in emitter (turn_emitter) -----------------------------------------------------------------

@pytest.fixture()
def central(tmp_path, monkeypatch):
    """A central root whose plugin dir is this checkout, a served profile, and a profile home."""
    import hermes_constants
    from hermcp import bridge

    root = tmp_path / "central"
    (root / "plugins").mkdir(parents=True)
    (root / "plugins" / "hermcp").symlink_to(PLUGIN_DIR, target_is_directory=True)
    home = tmp_path / "profiles" / PROFILE
    home.mkdir(parents=True)
    state = {"served": [PROFILE]}
    monkeypatch.setattr(hermes_constants, "get_default_hermes_root", lambda *, home=None: root)
    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: home)
    monkeypatch.setattr(hermes_constants, "profile_name_for_home",
                        lambda h: PROFILE if Path(h) == home else ("default" if Path(h) == root else None))
    monkeypatch.setattr(bridge, "recorded_served_profiles", lambda r: list(state["served"]))
    return SimpleNamespace(root=root, home=home, state=state)


def _emitter():
    import hermcp.turn_emitter as te
    return te


def _register(central):
    ctx = _Ctx()
    _emitter().register(ctx)
    return ctx


def test_opted_in_served_profile_writes_to_the_central_inbox_only(central):
    ctx = _register(central)
    assert [name for name, _ in ctx.hooks] == ["on_session_end"]
    ctx.hooks[0][1](session_id=SESSION, turn_id="t_e2e", task_id="card_9", completed=True, platform="api_server",
                    assistant_response="SECRET REPLY")
    central_db = central.root / "plugin-data" / "hermcp" / "inbox.db"
    assert central_db.is_file()
    (kind, raw), = _rows(central_db)
    assert json.loads(raw)["profile"] == PROFILE and "SECRET" not in raw
    assert not (central.home / "plugin-data").exists()  # no local profile inbox


def test_default_profile_is_refused(central, monkeypatch):
    import hermes_constants
    monkeypatch.setattr(hermes_constants, "profile_name_for_home", lambda h: "default")
    assert _register(central).hooks == []


def test_unserved_profile_is_refused(central):
    central.state["served"] = []
    assert _register(central).hooks == []


def test_host_ignored_profile_is_refused(central, monkeypatch):
    te = _emitter()
    monkeypatch.setattr(te, "_read_central_env", lambda plugin_dir: {"HERMCP_PROFILES_IGNORE": f"x,{PROFILE}"})
    assert _register(central).hooks == []


def test_profile_that_also_loads_full_hermcp_is_refused(central):
    (central.home / "config.yaml").write_text("plugins:\n  enabled:\n    - hermcp\n", encoding="utf-8")
    assert _register(central).hooks == []


def test_profile_with_only_the_emitter_enabled_is_accepted(central):
    (central.home / "config.yaml").write_text("plugins:\n  enabled:\n    - hermcp_turn_emitter\n", encoding="utf-8")
    assert [name for name, _ in _register(central).hooks] == ["on_session_end"]


def test_unreadable_profile_config_fails_closed(central):
    (central.home / "config.yaml").write_text("plugins: [unclosed\n", encoding="utf-8")
    assert _register(central).hooks == []
