"""#149 turn-end emitter: authoritative central policy, per-event eligibility, safe no-writes.

Synthetic identities only (profiles ``developer`` / ``other`` / ``default``, ids ``sess_*`` / ``turn_*``).
The central service is started for real through ``cli._serve`` (only the lock, port probe, docs refresh,
uvicorn and the app factory are stubbed), so the policy under test is the one the service publishes.
The profile process environment is set to values that differ from the service's settings.
"""
import base64
import json
import logging
import os
import subprocess
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1]
PROFILE = "developer"
SESSION = "agent:developer:local:dm:dot"


def _rows(path):
    db = sqlite3.connect(path)
    try:
        return db.execute("SELECT kind, event_payload FROM events WHERE origin='mcp_event' ORDER BY id").fetchall()
    finally:
        db.close()


class _Ctx:
    def __init__(self):
        self.hooks = []

    def register_hook(self, name, fn):
        self.hooks.append((name, fn))


@pytest.fixture()
def central(tmp_path, monkeypatch):
    import hermes_constants
    from hermcp import settings as settings_mod
    from hermcp.adapters import served

    root = tmp_path / "central"
    (root / "plugins").mkdir(parents=True)
    (root / "plugins" / "hermcp").symlink_to(PLUGIN_DIR, target_is_directory=True)
    data = root / "plugin-data" / "hermcp"
    home = root / "profiles" / PROFILE
    home.mkdir(parents=True)
    other = root / "profiles" / "other"
    other.mkdir(parents=True)
    state = {"served": [], "status": "known", "live": home}

    # The service settings must not read the repo's own .env; the test pins the file to an empty one.
    empty_env = tmp_path / "none.env"
    monkeypatch.setattr(settings_mod, "env_file", lambda: empty_env)
    monkeypatch.setattr(hermes_constants, "get_default_hermes_root", lambda *, home=None: root)
    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: state["live"])
    names = {home: PROFILE, other: "other", root: "default"}
    monkeypatch.setattr(hermes_constants, "profile_name_for_home", lambda h: names.get(Path(h)))
    monkeypatch.setattr(served, "served_info", lambda h=None: {
        "status": state["status"], "served": list(state["served"]), "reason": None, "gateway_pid": 1})
    return SimpleNamespace(root=root, data=data, home=home, other=other, state=state, tmp=tmp_path)


def _publish(central, env=None, pid=None):
    """Publish the policy the way the service does: from its own settings (explicit env wins over process env)."""
    from hermcp import emitter_policy
    from hermcp import settings as settings_mod

    s = settings_mod.load_settings({"HERMES_HOME": str(central.root), **(env or {})}, strict=False)
    return emitter_policy.publish(s, pid=pid)


def _tamper(central, **changes):
    path = central.data / "turn_emitter_policy.json"
    body = json.loads(path.read_text(encoding="utf-8"))
    for key, value in changes.items():
        body[key] = value
    path.write_text(json.dumps(body), encoding="utf-8")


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
    db = central.data / "inbox.db"
    return _rows(db) if db.is_file() else []


def _turns(central):
    return [json.loads(raw)["turn_id"] for _, raw in _central_rows(central)]


def _capture_store_settings(monkeypatch):
    from hermcp.adapters import inbox_store

    seen = []
    real_get = inbox_store.get_inbox

    def spy(s):
        seen.append(s)
        return real_get(s)

    monkeypatch.setattr(inbox_store, "get_inbox", spy)
    return seen


# -- service env override vs profile env ---------------------------------------------------------

def test_service_env_override_beats_a_differing_profile_env(central, monkeypatch):
    monkeypatch.setenv("HERMCP_INBOX_MAX_EVENTS", "9")
    monkeypatch.setenv("HERMCP_INBOX_RETENTION_DAYS", "1")
    _publish(central, {"HERMCP_INBOX_MAX_EVENTS": "5", "HERMCP_INBOX_RETENTION_DAYS": "14"})  # service's own values
    seen = _capture_store_settings(monkeypatch)
    central.state["served"] = [PROFILE]
    ctx = _register(central)
    _fire(ctx, "t_policy")
    assert _turns(central) == ["t_policy"]
    assert seen[0].inbox_max_events == 5
    assert seen[0].inbox_retention_days == 14.0  # service default, not the profile's 1
    assert seen[0].data == central.data


def test_ignore_list_comes_from_the_service_not_the_profile_env(central, monkeypatch):
    monkeypatch.setenv("HERMCP_PROFILES_IGNORE", PROFILE)  # profile says ignore...
    _publish(central, {"HERMCP_PROFILES_IGNORE": ""})       # ...the service runs with no ignore
    central.state["served"] = [PROFILE]
    ctx = _register(central)
    _fire(ctx, "t_not_ignored")
    assert _turns(central) == ["t_not_ignored"]


def test_ignore_added_by_the_service_takes_effect_on_its_next_start(central):
    central.state["served"] = [PROFILE]
    _publish(central, {"HERMCP_PROFILES_IGNORE": ""})
    ctx = _register(central)
    _fire(ctx, "t1")
    _publish(central, {"HERMCP_PROFILES_IGNORE": f"x,{PROFILE}"})  # service restarted with a new ignore list
    _fire(ctx, "t2")
    _publish(central, {"HERMCP_PROFILES_IGNORE": ""})
    _fire(ctx, "t3")
    assert _turns(central) == ["t1", "t3"]


def test_settings_stay_the_published_ones_after_a_profile_env_change(central, monkeypatch):
    _publish(central, {"HERMCP_INBOX_MAX_EVENTS": "5"})
    seen = _capture_store_settings(monkeypatch)
    central.state["served"] = [PROFILE]
    ctx = _register(central)
    monkeypatch.setenv("HERMCP_INBOX_MAX_EVENTS", "7")
    _fire(ctx, "t_env_changed")
    assert seen[0].inbox_max_events == 5


# -- the real service start path publishes the policy ---------------------------------------------

def test_serve_publishes_the_policy_before_it_serves(central, monkeypatch):
    import uvicorn

    import hermcp.app as app_mod
    import hermcp.cli as cli
    import hermcp.lock as lock_mod
    from hermcp import settings as settings_mod

    service = settings_mod.load_settings({"HERMES_HOME": str(central.root), "HERMCP_INBOX_MAX_EVENTS": "5",
                                          "HERMCP_HOST": "127.0.0.1", "HERMCP_PORT": "9999"}, strict=False)
    seen = {}

    class FakeLock:
        def __init__(self, *a, **k):
            pass

        def acquire(self):
            return {"pid": os.getpid(), "role": "test"}

        def release(self):
            pass

    watcher = SimpleNamespace(lifecycle_ready=None)
    events_service = SimpleNamespace(lifecycle_ready=None)

    class FakeServer:
        def __init__(self, config):
            self.started = False

        def run(self):
            seen["policy_before_serving"] = (central.data / "turn_emitter_policy.json").is_file()
            seen["readiness_before_bind"] = watcher.lifecycle_ready()
            seen["events_ready_before_bind"] = events_service.lifecycle_ready()
            self.started = True
            seen["readiness_after_bind"] = watcher.lifecycle_ready()
            seen["events_ready_after_bind"] = events_service.lifecycle_ready()

    monkeypatch.setattr(cli, "load_settings", lambda *a, **k: service)
    monkeypatch.setattr(lock_mod, "InstanceLock", FakeLock)
    monkeypatch.setattr(lock_mod, "port_owner", lambda host, port: {"bound": False, "healthy": False})
    monkeypatch.setattr(app_mod, "create_app", lambda s: SimpleNamespace(app=None, watcher=watcher,
                                                                          events_service=events_service))
    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    monkeypatch.setattr(cli, "_docs", lambda args: None)
    rc = cli._serve(SimpleNamespace(host=None, port=None, log_level="warning"))
    assert rc == 0
    assert seen == {"policy_before_serving": True, "readiness_before_bind": False, "readiness_after_bind": True,
                    "events_ready_before_bind": False, "events_ready_after_bind": True}

    body = json.loads((central.data / "turn_emitter_policy.json").read_text(encoding="utf-8"))
    assert body["service_pid"] == os.getpid()
    assert body["settings"]["inbox_max_events"] == 5
    assert body["inbox_path"] == str((central.data / "inbox.db").absolute())
    assert set(body) == {"schema", "service_pid", "service_starttime", "inbox_path", "settings", "profiles_ignore"}
    assert "HERMCP_HOST" not in json.dumps(body) and "127.0.0.1" not in json.dumps(body)
    assert not list(central.data.glob(".turn_emitter_policy.json.*.tmp"))  # atomic write leaves no temp file


def test_publish_without_process_start_time_writes_nothing(central, monkeypatch):
    from hermcp import emitter_policy

    monkeypatch.setattr(emitter_policy, "process_starttime", lambda pid: None)
    with pytest.raises(RuntimeError):
        _publish(central)
    assert not (central.data / "turn_emitter_policy.json").exists()


# -- stale, missing, reused and mismatched policy: refuse, never write -----------------------------

def _dead_pid():
    """A pid of a process that has exited and been reaped, so it names no live process."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _served_and_registered(central):
    central.state["served"] = [PROFILE]
    return _register(central)


def test_missing_policy_writes_nothing_and_creates_no_store(central):
    ctx = _served_and_registered(central)
    _fire(ctx, "t_nopolicy")
    assert not (central.data / "inbox.db").exists()


def test_stale_policy_of_a_dead_service_is_refused(central):
    _publish(central)
    _tamper(central, service_pid=_dead_pid())
    ctx = _served_and_registered(central)
    _fire(ctx, "t_stale")
    assert _central_rows(central) == []


def test_reused_pid_with_another_start_time_is_refused(central):
    _publish(central)
    current = json.loads((central.data / "turn_emitter_policy.json").read_text())["service_starttime"]
    _tamper(central, service_starttime=current + 1)
    ctx = _served_and_registered(central)
    _fire(ctx, "t_reuse")
    assert _central_rows(central) == []


def test_corrupt_policy_is_refused(central):
    _publish(central)
    (central.data / "turn_emitter_policy.json").write_text("{not json", encoding="utf-8")
    ctx = _served_and_registered(central)
    _fire(ctx, "t_corrupt")
    assert _central_rows(central) == []


@pytest.mark.parametrize("change", [
    {"schema": 2},
    {"mcp_events": "true"},
    {"inbox_path": "/somewhere/else/inbox.db"},
    {"profiles_ignore": "developer"},
    {"settings": {"inbox_max_events": "5"}},
])
def test_policy_with_wrong_schema_path_or_shape_is_refused(central, change):
    _publish(central)
    _tamper(central, **change)
    ctx = _served_and_registered(central)
    _fire(ctx, "t_shape")
    assert _central_rows(central) == []


def test_policy_settings_with_extra_keys_are_refused(central):
    _publish(central)
    body = json.loads((central.data / "turn_emitter_policy.json").read_text())
    body["settings"]["hermes_api_key"] = "must-not-be-here"
    (central.data / "turn_emitter_policy.json").write_text(json.dumps(body), encoding="utf-8")
    ctx = _served_and_registered(central)
    _fire(ctx, "t_extra")
    assert _central_rows(central) == []


def test_unknown_roster_refuses_even_with_a_valid_policy(central):
    _publish(central)
    ctx = _served_and_registered(central)
    central.state["status"] = "unknown"
    _fire(ctx, "t_roster")
    assert _central_rows(central) == []


def test_profile_not_yet_served_then_served_writes_once(central):
    _publish(central)
    central.state["served"] = []
    ctx = _register(central)
    _fire(ctx, "t_before")
    central.state["served"] = [PROFILE]
    _fire(ctx, "t_after")
    assert _turns(central) == ["t_after"]


# -- profile-side eligibility, unchanged in spirit --------------------------------------------------

def test_live_home_mismatch_skips_the_event(central):
    _publish(central)
    ctx = _served_and_registered(central)
    central.state["live"] = central.other
    _fire(ctx, "t_mismatch")
    central.state["live"] = central.home
    _fire(ctx, "t_back")
    assert _turns(central) == ["t_back"]


def test_full_plugin_enabled_after_start_skips_the_event(central):
    _publish(central)
    ctx = _served_and_registered(central)
    (central.home / "config.yaml").write_text("plugins:\n  enabled:\n    - hermcp\n", encoding="utf-8")
    _fire(ctx, "t_dual")
    assert _turns(central) == []


def test_unreadable_profile_config_fails_closed(central):
    _publish(central)
    ctx = _served_and_registered(central)
    (central.home / "config.yaml").write_text("plugins: [unclosed\n", encoding="utf-8")
    _fire(ctx, "t_bad")
    assert _turns(central) == []


def test_profile_with_only_the_emitter_enabled_is_accepted(central):
    _publish(central)
    (central.home / "config.yaml").write_text("plugins:\n  enabled:\n    - hermcp_turn_emitter\n", encoding="utf-8")
    ctx = _served_and_registered(central)
    _fire(ctx, "t_ok")
    assert _turns(central) == ["t_ok"]


def test_emitter_reports_a_failed_delegated_worker_to_the_central_workstream(central):
    """#273: a card worker's process loads only the emitter; its failed subagent reaches the central ledger."""
    from hermcp.adapters.inbox_store import Inbox
    from hermcp.adapters.workstream_events import UPDATED

    env = {"HERMCP_MCP_EVENTS": "1"}
    _publish(central, env)
    with sqlite3.connect(central.home / "state.db") as db:
        db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, parent_session_id TEXT, source TEXT, "
                   "end_reason TEXT, started_at REAL, model_config TEXT)")
        db.execute("INSERT INTO sessions VALUES ('root', NULL, 'api', NULL, 1, '{}')")
        db.execute("INSERT INTO sessions VALUES ('child', 'root', 'subagent', NULL, 2, ?)",
                   (json.dumps({"_delegate_from": "root"}),))
    box = Inbox(central.data / "inbox.db")
    box.ws_open("ws-emit-1", "key1", "subscriber")
    box.ws_reserve("ws-emit-1", "key1", "idem-1", PROFILE, request_scope="new")
    box.ws_admit("ws-emit-1", "key1", "idem-1", PROFILE, "root", False)
    box.ws_bind("ws-emit-1", "key1", "run", "root", scope=PROFILE, profile=PROFILE)
    box.ws_bind_session("ws-emit-1", "key1", "root", "root", scope=PROFILE, session_scope="new")
    ctx = _served_and_registered(central)
    (fn,) = [f for name, f in ctx.hooks if name == "subagent_stop"]
    fn(child_session_id="child", child_status="failed", parent_turn_id="t1")
    [event] = [json.loads(raw) for kind, raw in _central_rows(central) if kind == UPDATED]
    assert (event["member_kind"], event["session_id"], event["run_id"]) == ("worker", "child", "root")
    assert not (central.home / "plugin-data").exists()      # nothing landed in a profile-local ledger


def test_default_profile_is_refused_at_registration(central, monkeypatch):
    import hermes_constants
    monkeypatch.setattr(hermes_constants, "profile_name_for_home", lambda h: "default")
    assert _register(central).hooks == []


def test_early_return_is_audited_as_the_native_reason_and_never_settled(central, caplog):
    _publish(central)
    ctx = _served_and_registered(central)
    caplog.set_level(logging.INFO, logger="hermcp_turn_emitter")
    _fire(ctx, "t_early", completed=False, failed=False, interrupted=False, turn_exit_reason="early_return")
    assert _central_rows(central) == []
    assert "not settled" in caplog.text and "early_return" in caplog.text


def test_unsafe_native_reason_is_logged_as_unset(central, caplog):
    _publish(central)
    ctx = _served_and_registered(central)
    caplog.set_level(logging.INFO, logger="hermcp_turn_emitter")
    _fire(ctx, "t_odd", completed=False, failed=False, interrupted=False,
          turn_exit_reason="PRIVATE TEXT with spaces")
    assert _central_rows(central) == []
    assert "PRIVATE" not in caplog.text and "unset" in caplog.text


def test_opted_in_profile_writes_to_the_central_inbox_only(central):
    _publish(central)
    ctx = _served_and_registered(central)
    _fire(ctx, "t_e2e", task_id="card_9", assistant_response="SECRET REPLY")
    (kind, raw), = _central_rows(central)
    assert json.loads(raw)["profile"] == PROFILE and "SECRET" not in raw
    assert not (central.home / "plugin-data").exists()  # no local profile inbox


def _native_sessions(home, rows):
    with sqlite3.connect(home / "state.db") as db:
        db.execute("""CREATE TABLE sessions (id TEXT PRIMARY KEY, parent_session_id TEXT, source TEXT,
                    end_reason TEXT, started_at REAL, model_config TEXT)""")
        db.executemany("INSERT INTO sessions VALUES (?,?,'api',?,0,?)", rows)


@pytest.mark.parametrize(("events", "watcher"), [("1", "1"), ("0", "1"), ("1", "0")])
def test_lightweight_turn_reaches_the_verified_logical_root_once(central, happ, monkeypatch, events, watcher):
    from starlette.testclient import TestClient

    from hermcp.adapters.inbox_store import get_inbox
    from hermcp.adapters.mcp_events_service import EventsService
    from hermcp.adapters.mcp_events_worker import DeliveryWorker
    from hermcp.adapters.session_events import SESSION_TURN_SETTLED
    from hermcp.adapters.session_return import UPDATED
    from hermcp.scopes import Scopes
    from hermcp.settings import load_settings

    tip = "bot-tip"
    _native_sessions(central.home, [(SESSION, None, "compression", '{"_named_chat":"Bot Chat"}'),
                                    (tip, SESSION, None, '{"_named_chat":"Bot Chat"}')])
    central.state["served"] = [PROFILE]
    (central.home / "config.yaml").write_text("plugins:\n  enabled:\n    - hermcp_turn_emitter\n",
                                             encoding="utf-8")
    # The subscriptions can already exist when central MCP Events is switched off.
    box = get_inbox(load_settings({"HERMES_HOME": str(central.root), "HERMCP_MCP_EVENTS": "1"}))
    _, token = happ.keystore.create("session reader", Scopes(toolsets=["inbox", "sessions"], profiles=[PROFILE]))
    received = []

    def post(url, body, headers, **kwargs):
        event = json.loads(body)
        if "challenge" in event:
            return 200, json.dumps({"challenge": event["challenge"]}).encode()
        received.append(event)
        return 200, b"{}"

    happ.events_service = EventsService(box, happ.keystore, post=post)
    client = TestClient(happ.app)
    secret = "whsec_" + base64.b64encode(b"synthetic-test-key-for-turn-emitter").decode()

    def subscribe(name, session, profile=PROFILE):
        return client.post("/mcp", headers={"Authorization": f"Bearer {token}"}, json={
            "jsonrpc": "2.0", "id": 1, "method": "events/subscribe",
            "params": {"name": name, "arguments": {"profile": profile, "session_id": session},
                       "delivery": {"mode": "webhook", "url": "https://callback.example/turn", "secret": secret}}
        }).json()

    logical = subscribe(UPDATED, SESSION)["result"]
    assert logical["session"]["current_session_id"] == tip
    assert "result" in subscribe(SESSION_TURN_SETTLED, tip)
    assert "error" in subscribe(UPDATED, SESSION, profile="other")

    enabled = events == watcher == "1"
    # Deliberately disagree with the central policy from the emitting profile's environment.
    monkeypatch.setenv("HERMCP_MCP_EVENTS", "0" if enabled else "1")
    _publish(central, {"HERMCP_MCP_EVENTS": events, "HERMCP_INBOX_WATCHER": watcher})
    ctx = _register(central)
    for _ in range(2):
        _fire(ctx, "t_once", session_id=tip, assistant_response="private response")
    kinds = [kind for kind, _ in _central_rows(central)]
    expected = [SESSION_TURN_SETTLED, UPDATED] if enabled else [SESSION_TURN_SETTLED]
    assert kinds == expected

    worker = DeliveryWorker(box, happ.keystore, post=post)
    assert worker.tick()
    if enabled:
        assert worker.tick()
        assert received[-1]["data"]["source_session_id"] == tip
        assert received[-1]["data"]["root_session_id"] == SESSION
        assert received[-1]["data"]["compression_hops"] == 1
    assert not worker.tick()
    assert [event["name"] for event in received] == kinds
    assert "private response" not in repr(received)


@pytest.mark.parametrize("case", ["wrong_home", "foreign_session", "ambiguous", "symlinked_state"])
def test_lightweight_projection_requires_the_live_profile_and_unambiguous_lineage(central, monkeypatch, case):
    import hermes_constants

    from hermcp.adapters.session_events import SESSION_TURN_SETTLED

    rows = [(SESSION, None, None, "{}")]
    if case == "wrong_home":
        _native_sessions(central.home, rows)
        shadow = central.tmp / "unrelated" / "profiles" / PROFILE
        shadow.mkdir(parents=True)
        central.state["live"] = shadow
        monkeypatch.setattr(hermes_constants, "profile_name_for_home", lambda path: PROFILE)
    elif case == "foreign_session":
        _native_sessions(central.home, [("unrelated", None, None, "{}")])
        _native_sessions(central.other, rows)
    elif case == "ambiguous":
        _native_sessions(central.home, [(SESSION, None, "compression", "{}"),
                                        ("tip1", SESSION, None, "{}"), ("tip2", SESSION, None, "{}")])
    else:
        _native_sessions(central.other, rows)
        (central.home / "state.db").symlink_to(central.other / "state.db")

    _publish(central, {"HERMCP_MCP_EVENTS": "1"})
    ctx = _served_and_registered(central)
    _fire(ctx, "t_exact_only")
    [(kind, raw)] = _central_rows(central)
    assert kind == SESSION_TURN_SETTLED
    assert json.loads(raw)["turn_id"] == "t_exact_only"
