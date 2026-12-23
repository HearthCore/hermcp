"""#149 turn-end emitter: on_session_end producer, opt-in per-profile registration, central inbox writes.

Synthetic identities only (profiles ``developer`` / ``other`` / ``default``, ids ``sess_*`` / ``turn_*``).
Each test uses its own temporary central root and inbox. The roster, the central ``.env`` and the live
Hermes home are controlled by ``central.state`` so a test can change them between two events.
"""
import json
import logging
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


# -- opt-in emitter (turn_emitter): per-event eligibility -----------------------------------------

@pytest.fixture()
def central(tmp_path, monkeypatch):
    """A central root (plugin dir = this checkout), a profile home, a second home, and controllable state."""
    import hermes_constants
    import hermcp.turn_emitter as te
    from hermcp.adapters import served

    root = tmp_path / "central"
    (root / "plugins").mkdir(parents=True)
    (root / "plugins" / "hermcp").symlink_to(PLUGIN_DIR, target_is_directory=True)
    home = tmp_path / "profiles" / PROFILE
    home.mkdir(parents=True)
    other = tmp_path / "profiles" / "other"
    other.mkdir(parents=True)
    state = {"served": [], "status": "known", "live": home, "env": {}}
    real_read_env = te._read_central_env

    monkeypatch.setattr(hermes_constants, "get_default_hermes_root", lambda *, home=None: root)
    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: state["live"])
    names = {home: PROFILE, other: "other", root: "default"}
    monkeypatch.setattr(hermes_constants, "profile_name_for_home", lambda h: names.get(Path(h)))
    monkeypatch.setattr(served, "served_info", lambda h=None: {
        "status": state["status"], "served": list(state["served"]), "reason": None, "gateway_pid": 1})
    monkeypatch.setattr(te, "_read_central_env", lambda plugin_dir: dict(state["env"]))
    return SimpleNamespace(root=root, home=home, other=other, state=state, real_read_env=real_read_env)


def _register(central):
    import hermcp.turn_emitter as te

    ctx = _Ctx()
    te.register(ctx)
    return ctx


def _fire(ctx, turn="t_x", **extra):
    (fn,) = [f for name, f in ctx.hooks if name == "on_session_end"]
    kwargs = {"session_id": SESSION, "turn_id": turn, "completed": True, "platform": "api_server"}
    kwargs.update(extra)
    fn(**kwargs)


def _central_rows(central):
    db = central.root / "plugin-data" / "hermcp" / "inbox.db"
    return _rows(db) if db.is_file() else []


def _turns(central):
    return [json.loads(raw)["turn_id"] for _, raw in _central_rows(central)]


def test_registration_does_not_need_a_live_roster(central):
    """Stale startup -> live: registration succeeds with no roster; the event waits for it."""
    central.state["served"] = []
    ctx = _register(central)
    assert [name for name, _ in ctx.hooks] == ["on_session_end"]
    _fire(ctx, "t_before")
    assert _turns(central) == []
    central.state["served"] = [PROFILE]
    _fire(ctx, "t_after")
    assert _turns(central) == ["t_after"]


def test_later_unserve_or_unknown_roster_stops_writes(central):
    central.state["served"] = [PROFILE]
    ctx = _register(central)
    _fire(ctx, "t1")
    central.state["served"] = []
    _fire(ctx, "t2")
    central.state["served"] = [PROFILE]
    central.state["status"] = "unknown"  # gateway pid gone or state file stale
    _fire(ctx, "t3")
    assert _turns(central) == ["t1"]


def test_host_ignore_added_after_start_is_honoured_per_event(central):
    central.state["served"] = [PROFILE]
    ctx = _register(central)
    _fire(ctx, "t1")
    central.state["env"] = {"HERMCP_PROFILES_IGNORE": f"x, {PROFILE}"}
    _fire(ctx, "t2")
    assert _turns(central) == ["t1"]


def test_live_home_mismatch_skips_the_event(central):
    central.state["served"] = [PROFILE]
    ctx = _register(central)
    central.state["live"] = central.other  # the process now resolves a different home
    _fire(ctx, "t_mismatch")
    central.state["live"] = central.home
    _fire(ctx, "t_back")
    assert _turns(central) == ["t_back"]


def test_full_plugin_enabled_after_start_skips_the_event(central):
    central.state["served"] = [PROFILE]
    ctx = _register(central)
    (central.home / "config.yaml").write_text("plugins:\n  enabled:\n    - hermcp\n", encoding="utf-8")
    _fire(ctx, "t_dual")
    assert _turns(central) == []


def test_profile_with_only_the_emitter_enabled_is_accepted(central):
    central.state["served"] = [PROFILE]
    (central.home / "config.yaml").write_text("plugins:\n  enabled:\n    - hermcp_turn_emitter\n", encoding="utf-8")
    ctx = _register(central)
    _fire(ctx, "t_ok")
    assert _turns(central) == ["t_ok"]


def test_unreadable_profile_config_fails_closed(central):
    central.state["served"] = [PROFILE]
    (central.home / "config.yaml").write_text("plugins: [unclosed\n", encoding="utf-8")
    ctx = _register(central)
    _fire(ctx, "t_bad")
    assert _turns(central) == []


def test_default_profile_is_refused_at_registration(central, monkeypatch):
    import hermes_constants
    monkeypatch.setattr(hermes_constants, "profile_name_for_home", lambda h: "default")
    assert _register(central).hooks == []


def test_retention_is_read_fresh_for_every_event(central, monkeypatch):
    """The store and its settings come from the central .env at each event, never from an earlier one."""
    from hermcp.adapters import inbox_store

    seen = []
    real_get = inbox_store.get_inbox
    monkeypatch.setattr(inbox_store, "get_inbox", lambda s: (seen.append(s), real_get(s))[1])
    central.state["served"] = [PROFILE]
    ctx = _register(central)
    central.state["env"] = {"HERMCP_INBOX_MAX_EVENTS": "5"}
    _fire(ctx, "t_a")
    central.state["env"] = {"HERMCP_INBOX_MAX_EVENTS": "7", "HERMCP_INBOX_RETENTION_DAYS": "3"}
    _fire(ctx, "t_b")
    assert [s.inbox_max_events for s in seen] == [5, 7]
    assert seen[1].inbox_retention_days == 3.0
    assert all(s.data == central.root / "plugin-data" / "hermcp" for s in seen)


def test_malformed_central_retention_fails_closed_without_touching_the_store(central):
    central.state["served"] = [PROFILE]
    ctx = _register(central)
    central.state["env"] = {"HERMCP_INBOX_RETENTION_DAYS": "two weeks"}
    _fire(ctx, "t_bad")
    assert not (central.root / "plugin-data" / "hermcp" / "inbox.db").exists()
    central.state["env"] = {}
    _fire(ctx, "t_ok")
    assert _turns(central) == ["t_ok"]


def test_process_env_disagreeing_with_central_env_fails_closed(central, monkeypatch):
    central.state["served"] = [PROFILE]
    ctx = _register(central)
    monkeypatch.setenv("HERMCP_INBOX_MAX_EVENTS", "9")
    _fire(ctx, "t_envconflict")
    assert _central_rows(central) == []


def test_unreadable_central_env_fails_closed(central, tmp_path):
    import hermcp.turn_emitter as te

    plugin = tmp_path / "plugin"
    (plugin / ".env").mkdir(parents=True)  # a directory where the file should be
    with pytest.raises(te._Refused):
        central.real_read_env(plugin)


def test_central_env_parsing_keeps_only_allow_listed_keys(central, tmp_path):
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / ".env").write_text("HERMCP_INBOX_MAX_EVENTS=3\nOTHER_SECRET=do-not-read\n# note\n", encoding="utf-8")
    assert central.real_read_env(plugin) == {"HERMCP_INBOX_MAX_EVENTS": "3"}
    assert central.real_read_env(tmp_path / "missing") == {}


def test_early_return_is_audited_as_the_native_reason_and_never_settled(central, caplog):
    central.state["served"] = [PROFILE]
    ctx = _register(central)
    caplog.set_level(logging.INFO, logger="hermcp_turn_emitter")
    _fire(ctx, "t_early", completed=False, failed=False, interrupted=False, turn_exit_reason="early_return")
    assert _central_rows(central) == []
    assert "not settled" in caplog.text and "early_return" in caplog.text
    assert "completed" not in caplog.text.split("early_return")[-1]


def test_unsafe_native_reason_is_logged_as_unset(central, caplog):
    central.state["served"] = [PROFILE]
    ctx = _register(central)
    caplog.set_level(logging.INFO, logger="hermcp_turn_emitter")
    _fire(ctx, "t_odd", completed=False, failed=False, interrupted=False,
          turn_exit_reason="PRIVATE TEXT with spaces")
    assert _central_rows(central) == []
    assert "PRIVATE" not in caplog.text and "unset" in caplog.text


def test_opted_in_served_profile_writes_to_the_central_inbox_only(central):
    central.state["served"] = [PROFILE]
    ctx = _register(central)
    _fire(ctx, "t_e2e", task_id="card_9", assistant_response="SECRET REPLY")
    central_db = central.root / "plugin-data" / "hermcp" / "inbox.db"
    assert central_db.is_file()
    (kind, raw), = _rows(central_db)
    assert json.loads(raw)["profile"] == PROFILE and "SECRET" not in raw
    assert not (central.home / "plugin-data").exists()  # no local profile inbox
