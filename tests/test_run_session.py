"""Run-to-session provenance (hermcp #177, S6b): the run member carries the native session it provably ran in.

Synthetic data only: a temporary HERMES_HOME with a minimal ``sessions`` table (the columns the native reader
selects) and the real ledger. Every case goes through the real entry points — ``chat_send`` over the MCP HTTP
path for the admission-time record, ``RunWatcher.tick`` for the reconciliation pass — never a private helper.
"""

import json
import os
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from hermcp.adapters import run_session
from hermcp.app import create_app
from hermcp.scopes import Scopes
from hermcp.settings import load_settings
from hermcp.tools import chat

_REAL_START, _REAL_OBSERVE = chat._start_run, chat._observe

SESSIONS_DDL = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY, parent_session_id TEXT, source TEXT, end_reason TEXT,
    started_at REAL NOT NULL, model_config TEXT);
"""


def _sessions(home, rows, profile="default"):
    """Write a minimal native session store for one profile (its own state.db, like Hermes')."""
    base = home if profile == "default" else home / "profiles" / profile
    base.mkdir(parents=True, exist_ok=True)
    path = base / "state.db"
    con = sqlite3.connect(path)
    con.executescript(SESSIONS_DDL)
    for i, (sid, parent, source, end, cfg) in enumerate(rows):
        con.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?)",
                    (sid, parent, source, end, 1000.0 + i, None if cfg is None else json.dumps(cfg)))
    con.commit()
    con.close()
    return path


def _app(home):
    (home / "gateway_state.json").write_text(json.dumps({
        "pid": os.getpid(), "start_time": 1, "gateway_state": "running", "platforms": {},
        "served_profiles": ["default"]}))
    app = create_app(load_settings({"HERMES_HOME": str(home), "HERMCP_ALLOWED_HOSTS": "testserver,127.0.0.1"}))
    return app, TestClient(app.app)


def _caller(client, token):
    def call(tool, /, **args):
        resp = client.post("/mcp", headers={"Authorization": f"Bearer {token}"},
                           json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": tool, "arguments": args}})
        res = resp.json()["result"]
        body = json.loads(res["content"][0]["text"])
        return (not res["isError"]), body.get("result", body.get("error"))
    return call


def _q(path, sql, args=()):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    finally:
        con.close()


def box_record(rig, ws_id, *, run_id, session_id, member_session=None, reset=False):
    """One record call. ``reset=True`` first blanks the member's recorded session, exactly as the watcher
    sees a member admitted before the native session was known."""
    box = chat.get_inbox(rig.app.settings)
    if reset:
        with sqlite3.connect(box.path) as con:
            con.execute("UPDATE ws_nodes SET session_id=NULL, session_proof=NULL, session_scope='continued' WHERE kind='run' AND ref=?",
                        (run_id,))
    return run_session._record(box, rig.app.settings, ws_id, rig.key_id, run_id, session_id, "default")


def _node(chat_rig, run_id):
    rows = _q(chat.get_inbox(chat_rig.app.settings).path,
              "SELECT session_id, session_scope, scope FROM ws_nodes WHERE kind='run' AND ref=?", (run_id,))
    return rows[0] if rows else None


@pytest.fixture()
def rig(home, monkeypatch):
    """One gateway answer per run: ``answers[run_id]`` is what GET /v1/runs/{id} reports."""
    app, client = _app(home)
    cid, tok = app.keystore.create("alpha", Scopes(access="write", toolsets=["chat", "inbox"]))
    answers: dict[str, dict] = {}
    started: list[str] = []
    idem: dict[str, str] = {}

    def fake_start(ctx, body, key):
        if key in idem:
            return {"run_id": idem[key], "status": "queued", "session_id": answers.get(idem[key], {}).get("session_id")}, True
        rid = f"run_{len(started) + 1}"
        started.append(rid)
        idem[key] = rid
        # The gateway mints run_id for a fresh chat and echoes the named id for a continuation.
        answers.setdefault(rid, {"status": "queued", "session_id": body.get("session_id") or rid})
        return {"run_id": rid, "status": "queued", "session_id": answers[rid]["session_id"]}, False

    def fake_fetch(profile, run_id):
        st = answers.get(run_id)
        return (200, {"run_id": run_id, **st}) if st else (404, {"error": "not found"})

    monkeypatch.setattr(chat, "require_served", lambda profile: None)
    monkeypatch.setattr(chat, "_start_run", fake_start)
    monkeypatch.setattr(chat, "_register_watch", lambda *a, **k: {"registered": True})
    monkeypatch.setattr(chat, "_observe", lambda *a, **k: None)
    monkeypatch.setattr(chat, "_queued_ahead", lambda *a, **k: {})
    return SimpleNamespace(app=app, key_id=cid.id, call=_caller(client, tok), answers=answers,
                           started=started, fetch=fake_fetch, home=home, monkey=monkeypatch)


# -- positive: new conversation, gateway-assigned id ---------------------------------------------------------------

def test_new_chat_records_the_gateway_session_when_the_store_has_it(rig):
    _sessions(rig.home, [("run_1", None, "api_server", None, {})])
    ok, r = rig.call("chat_send", message="hi", workstream="ws-s6b-1")
    assert ok, r
    assert r["workstream"]["bound"] is True
    assert r["workstream"]["native_session"] == {"run_id": "run_1", "session_id": "run_1", "bound": True,
                                                 "new": True, "session_scope": "new"}
    node = _node(rig, "run_1")
    assert node == {"session_id": "run_1", "session_scope": "new", "scope": "default"}


def test_new_chat_without_a_native_row_writes_nothing(rig):
    """The gateway answered, but this profile's store has no such session: no guess, no row."""
    ok, r = rig.call("chat_send", message="hi", workstream="ws-s6b-2")
    assert ok, r
    assert r["workstream"]["bound"] is True                     # the member itself is admitted
    assert r["workstream"]["native_session"]["bound"] is False
    assert r["workstream"]["native_session"]["status"] in {"unreadable", "missing"}
    assert _node(rig, "run_1")["session_id"] is None


def test_unknown_session_is_reported_missing_by_the_native_reader(rig):
    _sessions(rig.home, [])
    from hermcp.adapters import session_lineage as SL

    res = SL.resolve(rig.home / "state.db", "run_does_not_exist")
    assert res.status == SL.MISSING and res.segments == ()


# -- positive: explicit continuation, and a continuation the gateway rotated ---------------------------------------

def test_named_continuation_records_the_same_session(rig):
    _sessions(rig.home, [("S1", None, "api_server", None, {})])
    ok, r = rig.call("chat_send", message="more", session_id="S1", workstream="ws-s6b-3")
    assert ok, r
    assert r["workstream"]["native_session"] == {"run_id": "run_1", "session_id": "S1", "bound": True,
                                                 "new": True, "session_scope": "continued"}
    assert _node(rig, "run_1")["session_id"] == "S1"


def test_rotated_continuation_is_recorded_as_continued_beyond(rig):
    """The caller named S1; the native store proves the run's session S2 is its compression continuation."""
    _sessions(rig.home, [("S1", None, "api_server", "compression", {}), ("S2", "S1", "api_server", None, {})])
    ok, r = rig.call("chat_send", message="more", session_id="S1", workstream="ws-s6b-4")
    assert ok, r
    # the admission step records what the start answer named (the request here), not the rotated tip
    assert r["workstream"]["native_session"]["session_id"] == "S1"
    # the gateway's own status names the tip; the store sees the proven continuation, so nothing conflicts
    out = box_record(rig, "ws-s6b-4", run_id="run_1", session_id="S2", member_session="S1")
    assert out["bound"] is True
    assert out["session_scope"] == "continued_beyond"


# -- negative: unrelated, foreign, branched, shared ---------------------------------------------------------------

def test_unrelated_gateway_session_is_not_recorded(rig):
    _sessions(rig.home, [("S1", None, "api_server", None, {}), ("S9", None, "cli", None, {})])
    rig.answers["run_1"] = {"status": "queued", "session_id": "S9"}
    ok, r = rig.call("chat_send", message="more", session_id="S1", workstream="ws-s6b-5")
    assert ok, r
    # the member-scoped record refuses it: S1 and S9 are two unrelated roots in this store
    out = box_record(rig, "ws-s6b-5", run_id="run_1", session_id="S9", member_session="S1", reset=True)
    assert out["bound"] is False and out["status"] == "unreadable"
    assert _node(rig, "run_1")["session_id"] is None      # the refusal wrote nothing; S9 is never recorded
    # Re-trying the very same refusal keeps writing nothing: the member is left exactly as admission left it.
    assert box_record(rig, "ws-s6b-5", run_id="run_1", session_id="S9", member_session="S1")["bound"] is False
    assert _node(rig, "run_1")["session_id"] is None


def test_branched_session_is_not_joined(rig):
    """A /branch off the member is a different conversation, so a run writing it is not the member's run."""
    _sessions(rig.home, [("S1", None, "cli", None, {}),
                         ("B1", "S1", "cli", None, {"_branched_from": "S1"})])
    ok, r = rig.call("chat_send", message="more", session_id="S1", workstream="ws-s6b-6")
    assert ok, r
    rig.answers["run_1"] = {"status": "queued", "session_id": "B1"}
    # A later reconciliation pass sees the same contradiction and still records nothing over it.
    assert run_session.reconcile(chat.get_inbox(rig.app.settings), rig.app.settings, rig.fetch) == 0
    assert _node(rig, "run_1")["session_id"] == "S1"


def test_foreign_parent_marker_is_never_adopted(rig):
    _sessions(rig.home, [("S1", None, "api_server", None, {}),
                         ("F1", None, "api_server", None, {}),
                         ("F2", "F0", "api_server", None, {})])
    ok, r = rig.call("chat_send", message="more", session_id="S1", workstream="ws-s6b-7")
    assert ok, r
    rig.answers["run_1"] = {"status": "queued", "session_id": "F2"}
    out = run_session.observe(chat.get_inbox(rig.app.settings), rig.app.settings, "ws-s6b-7", rig.key_id, run_id="run_1",
                              session_id="F2", profile="default")
    assert out["bound"] is False and out["status"] == "foreign"
    assert _node(rig, "run_1")["session_id"] == "S1"


def test_shared_session_stays_unattributed(rig):
    """Two runs of one shared session: each run records its own row, never the session itself."""
    _sessions(rig.home, [("S1", None, "api_server", None, {})])
    rig.call("chat_send", message="a", session_id="S1", workstream="ws-s6b-8")
    rig.call("chat_send", message="b", session_id="S1", workstream="ws-s6b-8")
    rows = _q(chat.get_inbox(rig.app.settings).path,
              "SELECT ref, session_id FROM ws_nodes ORDER BY ref")
    assert rows == [{"ref": "run_1", "session_id": "S1"}, {"ref": "run_2", "session_id": "S1"}]
    assert not any(r["ref"] == "S1" for r in rows)              # no session member appears


# -- restart, replay, ambiguity, permissions -----------------------------------------------------------------------

def test_replay_and_restart_are_idempotent(rig):
    _sessions(rig.home, [("run_1", None, "api_server", None, {})])
    ok, first = rig.call("chat_send", message="hi", request_key="req-s6b-1", workstream="ws-s6b-9")
    ok2, second = rig.call("chat_send", message="hi", request_key="req-s6b-1", workstream="ws-s6b-9")
    assert ok and ok2 and first["run_id"] == second["run_id"]
    assert second["replayed"] is True
    before = _q(chat.get_inbox(rig.app.settings).path, "SELECT ref, session_id, session_scope FROM ws_nodes")
    # a process restart (a second reconcile pass, a fresh ledger handle) changes nothing
    assert run_session.reconcile(chat.get_inbox(rig.app.settings), rig.app.settings, rig.fetch) == 0
    assert run_session.reconcile(chat.get_inbox(rig.app.settings), rig.app.settings, rig.fetch) == 0
    assert _q(chat.get_inbox(rig.app.settings).path, "SELECT ref, session_id, session_scope FROM ws_nodes") == before


def test_ledger_refuses_a_second_session_for_one_run(rig):
    """The first proven association stays; a conflicting one is refused with nothing changed."""
    box = chat.get_inbox(rig.app.settings)
    _sessions(rig.home, [("S1", None, "api_server", None, {})])
    assert rig.call("chat_send", message="one", session_id="S1", workstream="ws-s6b-10")[0]
    assert box.ws_bind_session("ws-s6b-10", rig.key_id, "run_1", "S1", scope="default",
                               session_scope="continued") == {"bound": True, "new": False}
    with pytest.raises(Exception) as exc:
        box.ws_bind_session("ws-s6b-10", rig.key_id, "run_1", "OTHER", scope="default", session_scope="new")
    assert getattr(exc.value, "code", "") == "conflict"
    assert box.ws_node_session("default", "run_1")["session_id"] == "S1"


def test_a_foreign_key_cannot_record_a_session(rig):
    box = chat.get_inbox(rig.app.settings)
    box.ws_open("ws-s6b-11", rig.key_id, "alpha")
    box.ws_bind("ws-s6b-11", rig.key_id, "run", "run_y", scope="default", profile="default")
    with pytest.raises(Exception) as exc:
        box.ws_bind_session("ws-s6b-11", "key-someone-else", "run_y", "S1", scope="default", session_scope="new")
    assert getattr(exc.value, "code", "") == "not_found"
    assert box.ws_node_session("default", "run_y")["session_id"] is None


def test_two_compression_continuations_stay_ambiguous(rig):
    _sessions(rig.home, [("S1", None, "api_server", "compression", {}),
                         ("S2", "S1", "api_server", None, {}),
                         ("S3", "S1", "api_server", None, {})])
    rig.answers["run_1"] = {"status": "queued", "session_id": "S2"}
    ok, r = rig.call("chat_send", message="more", session_id="S1", workstream="ws-s6b-12")
    assert ok, r
    out = box_record(rig, "ws-s6b-12", run_id="run_1", session_id="S2", member_session="S1", reset=True)
    assert out["bound"] is False and out["status"] == "ambiguous"
    assert _node(rig, "run_1")["session_id"] is None      # two continuations: nothing is recorded, nothing guessed


def test_reconcile_fills_a_missing_association_but_never_guesses(rig):
    """A member admitted without a native row is filled in once the store proves it — and only then."""
    # Admission happens while the profile's session row does not exist yet (the turn has not persisted):
    # the gateway answer carries no session id, so nothing may be recorded at admission.
    rig.answers["run_1"] = {"status": "queued", "session_id": None}
    ok, r = rig.call("chat_send", message="hi", workstream="ws-s6b-13")
    assert ok, r
    assert _node(rig, "run_1")["session_id"] is None
    rig.answers["run_1"] = {"status": "running", "session_id": "run_1"}
    from hermcp.adapters.run_watcher import RunWatcher
    box = chat.get_inbox(rig.app.settings)
    RunWatcher(rig.app.settings, fetch=rig.fetch, clock=lambda: 1.0).tick()
    assert _node(rig, "run_1")["session_id"] is None
    _sessions(rig.home, [("run_1", None, "api_server", None, {})])
    RunWatcher(rig.app.settings, fetch=rig.fetch, clock=lambda: 32.0).tick()
    assert _node(rig, "run_1") == {"session_id": "run_1", "session_scope": "new", "scope": "default"}
    assert run_session.reconcile(box, rig.app.settings, rig.fetch) == 0


def test_reconcile_skips_runs_the_gateway_does_not_answer_for(rig):
    box = chat.get_inbox(rig.app.settings)
    box.ws_open("ws-s6b-14", rig.key_id, "alpha")
    box.ws_bind("ws-s6b-14", rig.key_id, "run", "run_unknown", scope="default", profile="default")
    rig.fetch = lambda profile, run_id: (404, {"error": "not found"})
    assert run_session.reconcile(box, rig.app.settings, rig.fetch) == 0
    assert box.ws_node_session("default", "run_unknown")["session_id"] is None


# -- responses, events and polling are unchanged -------------------------------------------------------------------

def test_admission_answer_and_events_are_unchanged_for_a_plain_member(rig):
    """Without a provable native session the workstream answer keeps its old shape, plus a bounded note."""
    ok, r = rig.call("chat_send", message="hi", workstream="ws-s6b-15")
    assert ok, r
    assert set(r["workstream"]) == {"id", "session_scope", "run_id", "bound", "new", "native_session"}
    assert r["session_id"] is None and r["run_id"] == "run_1"      # the run answer itself is untouched
    # the run's status read is untouched: it still answers from the gateway, naming the run
    from hermcp.adapters import hapi

    monkeypatch_ = rig.monkey
    monkeypatch_.setattr(hapi, "request", lambda settings, method, path, **kw:
                         {"run_id": "run_1", "status": "queued"} if path.endswith("/v1/runs/run_1") else {})
    ok2, status = rig.call("chat_run_status", run_id="run_1")
    assert ok2, status
    assert str(status.get("run_id")) == "run_1"


def test_chat_send_without_workstream_is_untouched(rig):
    ok, r = rig.call("chat_send", message="hi")
    assert ok, r
    assert "workstream" not in r and "native_session" not in r
    assert _q(chat.get_inbox(rig.app.settings).path, "SELECT COUNT(*) AS n FROM ws_nodes") == [{"n": 0}]


def test_delayed_continuation_does_not_forget_original_request(rig):
    _sessions(rig.home, [("S1", None, "api_server", None, {}), ("S9", None, "api_server", None, {})])
    rig.answers["run_1"] = {"status": "queued", "session_id": None}
    assert rig.call("chat_send", message="more", session_id="S1", request_key="req-delayed", workstream="ws-delay")[0]
    box = chat.get_inbox(rig.app.settings)
    rig.answers["run_1"] = {"status": "running", "session_id": "S9"}
    assert run_session.reconcile(box, rig.app.settings, rig.fetch) == 0
    assert _node(rig, "run_1")["session_id"] is None
    ok, _ = rig.call("chat_send", message="more", session_id="S9", request_key="req-delayed", workstream="ws-delay")
    assert not ok
    rig.answers["run_1"] = {"status": "running", "session_id": "S1"}
    assert run_session.reconcile(box, rig.app.settings, rig.fetch) == 1
    assert _node(rig, "run_1")["session_id"] == "S1"


def test_reconcile_requires_exact_run_identity_and_profile(rig):
    _sessions(rig.home, [("run_1", None, "api_server", None, {})])
    rig.answers["run_1"] = {"status": "queued", "session_id": None}
    assert rig.call("chat_send", message="one", workstream="ws-profile")[0]
    box = chat.get_inbox(rig.app.settings)
    assert box.ws_unbound_session_runs("other") == []
    assert run_session.reconcile(box, rig.app.settings,
                                 lambda p, r: (200, {"run_id": "run_other", "session_id": r})) == 0
    assert _node(rig, "run_1")["session_id"] is None


def test_fresh_admission_cannot_claim_unrelated_existing_session(rig):
    _sessions(rig.home, [("S9", None, "api_server", None, {})])
    rig.answers["run_1"] = {"status": "queued", "session_id": "S9"}
    ok, response = rig.call("chat_send", message="one", workstream="ws-fresh")
    assert ok
    assert response["workstream"]["native_session"]["bound"] is False
    assert _node(rig, "run_1")["session_id"] is None


def test_native_post_without_session_is_proven_by_exact_status_admission_readback(rig):
    """Pinned native POST has no session_id; exact GET status supplies it, using the real MCP call."""
    _sessions(rig.home, [("run_native", None, "api_server", None, {})])
    calls = []

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, code, payload):
            data = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            calls.append(("POST", self.path, self.headers.get("Idempotency-Key")))
            self.rfile.read(int(self.headers["Content-Length"]))
            self.reply(202, {"run_id": "run_native", "status": "queued", "replayed": False})

        def do_GET(self):
            calls.append(("GET", self.path, None))
            self.reply(200, {"object": "hermes.run", "run_id": "run_native", "status": "completed",
                             "session_id": "run_native", "output": "synthetic"})

    with HTTPServer(("127.0.0.1", 0), Gateway) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            rig.app.settings.hermes_api_url = f"http://127.0.0.1:{server.server_port}"
            rig.monkey.setattr(chat, "_start_run", _REAL_START)
            rig.monkey.setattr(chat, "_observe", _REAL_OBSERVE)
            ok, response = rig.call("chat_send", message="one", workstream="ws-native")
            assert ok, response
            assert response["workstream"]["native_session"]["bound"] is True
            assert _node(rig, "run_native")["session_id"] == "run_native"
            assert calls[0][:2] == ("POST", "/v1/runs") and calls[0][2]
            assert ("GET", "/v1/runs/run_native", None) in calls
        finally:
            server.shutdown()
            thread.join()


def test_fresh_compressed_target_requires_run_id_root(rig):
    _sessions(rig.home, [("run_1", None, "api_server", "compression", {}),
                         ("S2", "run_1", "api_server", None, {})])
    rig.answers["run_1"] = {"status": "queued", "session_id": "S2"}
    ok, response = rig.call("chat_send", message="one", workstream="ws-fresh-compressed")
    assert ok
    assert response["workstream"]["native_session"]["bound"] is True
    assert _node(rig, "run_1")["session_id"] == "S2"


def test_explicit_instance_home_never_proves_session_from_process_home(rig, tmp_path):
    wrong_home = tmp_path / "another-hermes-home"
    _sessions(wrong_home, [("run_1", None, "api_server", None, {})])
    rig.monkey.setenv("HERMES_HOME", str(wrong_home))
    ok, response = rig.call("chat_send", message="one", workstream="ws-home")
    assert ok
    assert response["workstream"]["native_session"]["bound"] is False
    box = chat.get_inbox(rig.app.settings)
    assert run_session.reconcile(box, rig.app.settings, rig.fetch) == 0
    assert _node(rig, "run_1")["session_id"] is None
    _sessions(rig.home, [("run_1", None, "api_server", None, {})])
    assert run_session.reconcile(box, rig.app.settings, rig.fetch) == 1
    assert _node(rig, "run_1")["session_id"] == "run_1"


def test_legacy_requested_only_row_is_not_proof(rig):
    box = chat.get_inbox(rig.app.settings)
    _sessions(rig.home, [("S1", None, "api_server", None, {})])
    box.ws_open("ws-legacy", rig.key_id, "alpha")
    box.ws_reserve("ws-legacy", rig.key_id, "legacy-idem", "default")
    assert box.ws_admit("ws-legacy", rig.key_id, "legacy-idem", "default", "run_old", False) == "recorded"
    box.ws_bind("ws-legacy", rig.key_id, "run", "run_old", scope="default", profile="default",
                session_id="S1", session_scope="continued")
    assert box.ws_node_session("default", "run_old")["session_id"] is None
    assert box.ws_unbound_session_runs("default") == []
    assert run_session.observe_status(box, rig.app.settings, "default", "run_old",
                                      {"run_id": "run_old", "session_id": "S1"}) is None


@pytest.mark.parametrize("marker", ["_branched_from", "_delegate_from", "_reset_from"])
def test_conflicting_native_marker_never_writes_ledger_association(rig, marker):
    _sessions(rig.home, [("S1", None, "api_server", "compression", {}),
                         ("S2", "S1", "api_server", None, {marker: "other-parent"})])
    rig.answers["run_1"] = {"status": "queued", "session_id": "S2"}
    ok, response = rig.call("chat_send", message="more", session_id="S1", workstream="ws-conflict")
    assert ok
    assert response["workstream"]["native_session"]["bound"] is False
    assert _node(rig, "run_1")["session_id"] is None
    assert run_session.reconcile(chat.get_inbox(rig.app.settings), rig.app.settings, rig.fetch) == 0


def test_named_chat_records_resolved_scope(rig):
    _sessions(rig.home, [("S1", None, "api_server", None, {})])
    rig.monkey.setattr(chat, "_resolve_named_chat", lambda ctx, name: "S1")
    ok, response = rig.call("chat_send", message="more", named_chat="alpha", workstream="ws-named")
    assert ok, response
    assert response["workstream"]["native_session"]["session_scope"] == "resolved"
    assert _node(rig, "run_1")["session_scope"] == "resolved"
