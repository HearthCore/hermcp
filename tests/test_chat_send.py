"""chat_send as fire-and-forget (request_key idempotency, start_unconfirmed, bounded wait) + run activity.

The fake gateway mirrors the real api_server contract that matters here (verified in gateway/platforms/
api_server_runs.py): POST /v1/runs with an Idempotency-Key is scoped per (profile, API key); the same key with
the same body replays the ORIGINAL run (202, replayed true), the same key with another body is HTTP 409.
"""
import hashlib
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from starlette.testclient import TestClient

from hermcp.adapters.inbox_store import get_inbox
from hermcp.adapters.run_watcher import ACTIVITY, RunWatcher, activity_label
from hermcp.app import create_app
from hermcp.registry import Principal
from hermcp.scopes import Scopes
from hermcp.settings import load_settings
from hermcp.tools import chat

ME = os.getpid()


class GW(BaseHTTPRequestHandler):
    """state lives on the class; reset per test"""
    runs: dict = {}          # run_id -> status dict
    idem: dict = {}          # (profile, key) -> (fingerprint, run_id)
    posts: list = []         # every POST body + headers
    post_delay = 0.0         # seconds to sleep AFTER creating the run, before answering (client sees a timeout)
    hang_first = 0           # the first N POSTs create the run but answer only after post_delay
    post_code = None         # force an HTTP error code instead of creating a run
    status_override: dict = {}
    n_post = 0
    events: dict = {}        # run_id -> SSE script: [(delay_seconds, frame_bytes)] (real framing incl. comments)
    sentinel = True          # end the body like the gateway does when the run finished (send-side sentinel)
    events_code = 200        # 200 = the real stream; anything else = that HTTP status instead
    events_ctype = "text/event-stream"
    event_reads = 0          # how often a stream was opened (detach is visible here, not in the run)
    header_delay = 0.0       # seconds before an SSE response sends its headers
    status_delay = 0.0       # seconds every GET /v1/runs/{id} status read takes

    def _profile(self):
        return "researcher" if self.path.startswith("/p/researcher") else "default"

    def _send(self, code, obj, hdr=None):
        data = json.dumps(obj).encode()
        try:
            self.send_response(code); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for k, v in (hdr or {}).items():
                self.send_header(k, v)
            self.end_headers(); self.wfile.write(data)
        except OSError:
            pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        GW.posts.append((body, dict(self.headers)))
        GW.n_post += 1
        if GW.post_code:
            return self._send(GW.post_code, {"error": {"message": "nope"}})
        key = self.headers.get("Idempotency-Key", "")
        fp = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        slot = (self._profile(), key)
        if key and slot in GW.idem:
            old_fp, rid = GW.idem[slot]
            if old_fp != fp:
                return self._send(409, {"error": {"code": "idempotency_key_conflict", "message": "different payload"}})
            self._maybe_hang()
            return self._send(202, {"run_id": rid, "status": GW.runs[rid]["status"], "replayed": True},
                              {"Idempotency-Replayed": "true"})
        rid = f"run_{len(GW.runs) + 1}"
        GW.runs[rid] = {"object": "hermes.run", "run_id": rid, "status": "queued", "session_id": body.get("session_id") or rid}
        if key:
            GW.idem[slot] = (fp, rid)
        self._maybe_hang()
        return self._send(202, {"run_id": rid, "status": "queued", "replayed": False})

    def _maybe_hang(self):
        if GW.hang_first and GW.n_post <= GW.hang_first:
            time.sleep(GW.post_delay)

    def do_GET(self):
        if self.path.endswith("/events"):
            return self._stream()
        rid = self.path.rsplit("/", 1)[-1]
        st = GW.status_override.get(rid) or GW.runs.get(rid)
        if GW.status_delay:
            time.sleep(GW.status_delay)
        return self._send(200, st) if st else self._send(404, {"error": "unknown"})

    def _stream(self):
        """A real text/event-stream keyed by the run id in the path: comment head, `id:` + `data:` frames, then
        the gateway's end-of-body (its send-side sentinel once the run is finished). Mirrors
        gateway/platforms/api_server_runs.py `_handle_run_events` + `_execute_run`'s `run.put_event(None)`."""
        GW.event_reads += 1
        rid = self.path.rsplit("/", 2)[-2]
        if GW.events_code != 200:
            return self._send(GW.events_code, {"error": {"message": "nope"}})
        try:
            if GW.header_delay:
                time.sleep(GW.header_delay)                 # the stream answers its headers late
            self.send_response(200)
            self.send_header("Content-Type", GW.events_ctype)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b": open\n\n")                 # flush the head before the first event
            self.wfile.flush()
            time.sleep(0.15)                                # the run takes a moment to produce its first event
            for delay, frame in GW.events.get(rid, []):
                if delay:
                    time.sleep(delay)
                self.wfile.write(frame)
                self.wfile.flush()
                if b'"run.completed"' in frame or b'"run.failed"' in frame:
                    break                                   # the run ended; the sentinel follows
            if GW.sentinel:
                self.wfile.write(b": stream closed\n\n")
                self.wfile.flush()
                self.close_connection = True
        except OSError:
            pass

    def log_message(self, *a):
        pass


@pytest.fixture()
def gw():
    GW.runs, GW.idem, GW.posts, GW.status_override, GW.events = {}, {}, [], {}, {}
    GW.post_delay, GW.hang_first, GW.post_code, GW.n_post = 0.0, 0, None, 0
    GW.events_code, GW.events_ctype, GW.event_reads = 200, "text/event-stream", 0
    GW.header_delay, GW.status_delay = 0.0, 0.0
    GW.sentinel = True
    srv = ThreadingHTTPServer(("127.0.0.1", 0), GW)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


@pytest.fixture()
def rig(home, gw, monkeypatch):
    (home / "gateway_state.json").write_text(json.dumps({"pid": ME, "start_time": 1, "gateway_state": "running",
                                                         "platforms": {}, "served_profiles": ["default", "researcher"]}))
    app = create_app(load_settings({"HERMES_HOME": str(home), "HERMCP_ALLOWED_HOSTS": "testserver,127.0.0.1"}))
    app.settings.hermes_api_url = f"http://127.0.0.1:{gw.server_port}"
    c = TestClient(app.app)

    class R:
        def __init__(self):
            self.app, self.home = app, home
            self.handler = getattr(chat, "chat_send", None)
    r = R()

    counter = [0]

    def tok(name=None, **sc):
        counter[0] += 1
        return app.keystore.create(name or f"key{counter[0]}", Scopes(**{"access": "write", "toolsets": ["chat", "inbox"], **sc}))[1]

    def call(token, tool, /, **args):
        resp = c.post("/mcp", headers={"Authorization": f"Bearer {token}"},
                      json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        res = resp.json()["result"]
        body = json.loads(res["content"][0]["text"])
        return (not res["isError"]), body.get("result", body.get("error"))
    r.tok, r.call = tok, call

    class Ctx:
        def __init__(self, principal):
            self.principal, self.settings, self.profile = principal, app.settings, "default"
            self.dry_run, self.restricted = False, False
            self.tool, self.registry, self.audit, self.limiter = None, app.registry, None, None

    def send(token, **args):
        """The handler directly, for the one thing tools/call cannot express: a caller that passes
        wait_seconds explicitly (the MCP layer always fills the schema default)."""
        return chat.chat_send(Ctx(Principal("t-key", "t-key", Scopes(access="write", toolsets=["chat", "inbox"]))),
                              **args)
    r.send = send
    return r


# ---- 1. start confirmation, no waiting ---------------------------------------------------------
def test_start_returns_at_once_with_uniform_shape(rig):
    GW.runs.clear()
    t = rig.tok()
    t0 = time.monotonic()
    ok, r = rig.call(t, "chat_send", message="hello")
    assert ok and time.monotonic() - t0 < 3
    assert set(r) >= {"run_id", "session_id", "profile", "status", "watch", "request_key"}
    assert r["run_id"] == "run_1" and r["profile"] == "default" and r["status"] == "queued"
    assert r["session_id"] == "run_1" and r["request_key"].startswith("req-") and r["watch"]["registered"] is True
    assert "output" not in r and "run" not in r
    assert len(GW.posts) == 1 and GW.posts[0][0] == {"input": "hello"}


def test_wait_seconds_limits_and_default(rig):
    t = rig.tok()
    ok, e = rig.call(t, "chat_send", message="x", wait_seconds=21)
    assert not ok and e["code"] == "invalid_arguments"
    assert chat.MAX_WAIT == 20
    props = rig.app.registry.tools["chat_send"].properties["wait_seconds"]
    assert props["default"] == 0 and props["maximum"] == 20


def test_uniform_shape_with_wait_finished_running_and_interrupted(rig):
    t = rig.tok()
    # finished within the wait: same keys, run_id on top, output included
    ok, r = rig.call(t, "chat_send", message="a", request_key="req-finished-001")
    GW.runs[r["run_id"]].update(status="completed", output="pong")
    ok, r = rig.call(t, "chat_send", message="a", wait_seconds=3, request_key="req-finished-001")
    assert ok and r["run_id"] == "run_1" and r["status"] == "completed" and r["output"] == "pong" and r["replayed"] is True
    assert set(r) >= {"run_id", "session_id", "profile", "status", "watch", "request_key"}
    # still running: returns when the wait is over, status running, no output
    ok, r = rig.call(t, "chat_send", message="slow", request_key="req-running-001")
    rid = r["run_id"]
    GW.runs[rid]["status"] = "running"
    t0 = time.monotonic()
    ok, r2 = rig.call(t, "chat_send", message="slow", wait_seconds=2, request_key="req-running-001")
    assert ok and r2["run_id"] == rid and r2["status"] == "running" and "output" not in r2
    assert 1.5 < time.monotonic() - t0 < 6
    # interrupted is a final state: returns before the wait is over
    ok, r = rig.call(t, "chat_send", message="boom", request_key="req-interrupted-001")
    GW.runs[r["run_id"]].update(status="interrupted", error="Gateway shutdown interrupted the run.")
    t0 = time.monotonic()
    ok, r3 = rig.call(t, "chat_send", message="boom", wait_seconds=10, request_key="req-interrupted-001")
    assert ok and r3["status"] == "interrupted" and "interrupted" in r3["error"] and time.monotonic() - t0 < 4


def test_approval_waiting_is_returned_not_waited_out(rig):
    t = rig.tok(approvals=True)          # the prompt itself needs the approvals scope (issue #159)
    ok, r = rig.call(t, "chat_send", message="rm")
    GW.runs[r["run_id"]].update(status="waiting_for_approval", approval={"request_id": "rq1", "command": "x"})
    t0 = time.monotonic()
    ok, r2 = rig.call(t, "chat_send", message="rm", wait_seconds=10, request_key=r["request_key"])
    assert r2["status"] == "waiting_for_approval" and r2["approval"]["request_id"] == "rq1" and time.monotonic() - t0 < 4


def test_approval_waiting_is_returned_as_state_only_without_the_scope(rig):
    """Without the approvals scope a waiting run still reports its state — never the prompt."""
    t = rig.tok()
    ok, r = rig.call(t, "chat_send", message="rm")
    GW.runs[r["run_id"]].update(status="waiting_for_approval", approval={"request_id": "rq1", "command": "x"})
    ok, r2 = rig.call(t, "chat_send", message="rm", wait_seconds=10, request_key=r["request_key"])
    assert r2["status"] == "waiting_for_approval"
    assert "approval" not in r2 and r2["approval_visible"] is False


# ---- 2. start_unconfirmed, retry, idempotency ---------------------------------------------------
def test_timeout_after_creation_is_retried_with_same_key_and_confirms(rig, monkeypatch):
    monkeypatch.setattr(chat, "START_TIMEOUT", 0.4)
    GW.hang_first, GW.post_delay = 1, 1.2                     # 1st POST: run created, answer too late
    t = rig.tok()
    ok, r = rig.call(t, "chat_send", message="hi")
    assert ok and r["status"] == "queued" and r["replayed"] is True and r["run_id"] == "run_1"
    assert len(GW.runs) == 1                                  # the retry replayed, it did not start a second run
    assert GW.posts[0][1]["Idempotency-Key"] == GW.posts[1][1]["Idempotency-Key"]
    assert r["watch"]["registered"] is True


def test_start_unconfirmed_then_retry_with_same_request_key_creates_no_second_run(rig, monkeypatch):
    monkeypatch.setattr(chat, "START_TIMEOUT", 0.3)
    GW.hang_first, GW.post_delay = 2, 1.0                     # both attempts time out, run exists after the first
    t = rig.tok()
    ok, r = rig.call(t, "chat_send", message="important")
    assert ok and r["status"] == "start_unconfirmed" and r["run_id"] is None
    assert r["request_key"].startswith("req-") and "chat_conversations" in r["next"] and "inbox_poll" in r["next"]
    assert "request_key" in r["next"] and r["watch"]["registered"] is False
    assert get_inbox(rig.app.settings).active_watches() == []
    time.sleep(1.3)                                           # let the slow handlers finish
    monkeypatch.setattr(chat, "START_TIMEOUT", 5)
    ok, r2 = rig.call(t, "chat_send", message="important", request_key=r["request_key"])
    assert ok and r2["status"] == "queued" and r2["run_id"] == "run_1" and r2["replayed"] is True
    assert len(GW.runs) == 1                                  # ONE run in total
    assert r2["watch"]["registered"] is True


def test_same_request_key_other_message_is_refused(rig):
    t = rig.tok()
    ok, r = rig.call(t, "chat_send", message="one", request_key="req-fixed_key_001")
    ok, e = rig.call(t, "chat_send", message="two", request_key="req-fixed_key_001")
    assert not ok and e["code"] == "request_key_conflict" and len(GW.runs) == 1
    ok, e = rig.call(t, "chat_send", message="one", request_key="req-fixed_key_001", session_id="s_other")
    assert not ok and e["code"] == "request_key_conflict"


def test_idempotency_key_is_stable_and_scoped():
    a = chat.idempotency_key("k1", "default", "req-abcdefgh")
    assert a == chat.idempotency_key("k1", "default", "req-abcdefgh") and a.startswith("hermcp-") and len(a) < 100
    assert a != chat.idempotency_key("k2", "default", "req-abcdefgh")
    assert a != chat.idempotency_key("k1", "researcher", "req-abcdefgh")
    assert a != chat.idempotency_key("k1", "default", "req-abcdefgh2")


def test_request_key_is_validated(rig):
    t = rig.tok()
    for bad in ("short", "has space in it", "x" * 81):
        ok, e = rig.call(t, "chat_send", message="x", request_key=bad)
        assert not ok and e["code"] == "invalid_arguments", bad


@pytest.mark.parametrize("code,expect", [(500, "unconfirmed"), (502, "unconfirmed"), (400, "api_error"),
                                         (404, "api_error"), (401, "api_auth")])
def test_gateway_error_classes(rig, code, expect):
    GW.post_code = code
    t = rig.tok()
    ok, r = rig.call(t, "chat_send", message="x")
    if expect == "unconfirmed":
        assert ok and r["status"] == "start_unconfirmed" and "gateway error" in r["reason"] and r["request_key"]
    else:
        assert not ok and r["code"] == expect            # definite refusal: no run, nothing to confirm


def test_gateway_down_is_unconfirmed_and_fast(rig, monkeypatch):
    rig.app.settings.hermes_api_url = "http://127.0.0.1:1"
    t0 = time.monotonic()
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    assert ok and r["status"] == "start_unconfirmed" and time.monotonic() - t0 < 5


def test_errors_after_the_post_never_lose_the_run_id(rig, monkeypatch):
    monkeypatch.setattr(chat, "_observe", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    ok, r = rig.call(rig.tok(), "chat_send", message="x", wait_seconds=5)
    assert ok and r["run_id"] == "run_1" and any("chat_run_status" in n for n in r["notes"])
    monkeypatch.setattr(chat, "_register_watch", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db locked")))
    ok, r = rig.call(rig.tok(), "chat_send", message="y")
    assert ok and r["run_id"] == "run_2" and r["watch"]["registered"] is False


def test_time_budget_is_far_below_the_server_limit(rig, monkeypatch):
    s = rig.app.settings
    assert chat.TOOL_BUDGET <= 40 and chat.TOOL_BUDGET < s.call_timeout - 15
    # worst case: two start attempts, then the bounded wait with its last status read
    assert 2 * chat.START_TIMEOUT + 0.5 + (chat.TOOL_BUDGET - chat.STATUS_TIMEOUT) <= s.call_timeout - 15 or \
        2 * chat.START_TIMEOUT + 0.5 <= chat.TOOL_BUDGET
    # behavioural: dead status endpoint + wait 20 stays inside the budget
    monkeypatch.setattr(chat, "TOOL_BUDGET", 3.0)
    monkeypatch.setattr(chat, "STATUS_TIMEOUT", 0.5)
    GW.status_override = {}
    orig = GW.do_GET
    GW.do_GET = lambda self: time.sleep(5)                    # status reads hang
    try:
        t0 = time.monotonic()
        ok, r = rig.call(rig.tok(), "chat_send", message="x", wait_seconds=20)
        assert ok and r["run_id"] == "run_1" and time.monotonic() - t0 < 3.0 + 1.5
    finally:
        GW.do_GET = orig


def test_dry_run_returns_a_request_key_and_starts_nothing(rig):
    ok, r = rig.call(rig.tok(), "chat_send", message="x", dry_run=True)
    assert ok and r["dry_run"] and r["request_key"].startswith("req-") and GW.posts == []


# ---- 3. activity from the run status (no hook) --------------------------------------------------
class Src:
    def __init__(self):
        self.resp = {}

    def __call__(self, profile, run_id):
        return self.resp.get((profile, run_id), (404, None))


def mk_watcher(home):
    s = load_settings({"HERMES_HOME": str(home), "HERMCP_ALLOWED_HOSTS": "testserver"})
    box = get_inbox(s)
    clock = [1_000_000.0]
    src = Src()
    w = RunWatcher(s, fetch=src, clock=lambda: clock[0])
    box.add_watch(run_id="run_a", profile="default", session_id=None, key_id="k1", key_name="claude")

    def tick(status="running", last_event=None, dt=3.0, updated=None, **kw):
        clock[0] += dt
        body = {"run_id": "run_a", "status": status, "updated_at": updated if updated is not None else clock[0], **kw}
        if last_event is not None:
            body["last_event"] = last_event
        src.resp[("default", "run_a")] = (200, body)
        return w.tick()
    return box, w, tick, clock


def act(box):
    r = box.get_watch("run_a")
    return r["activity"], r["activity_at"]


def test_activity_follows_last_event_with_fixed_labels(home):
    box, w, tick, clock = mk_watcher(home)
    seq = [("queued", "run.queued", "queued"), ("running", "run.started", "started"),
           ("running", "tool.started", "running a tool"), ("running", "tool.completed", "between tools"),
           ("running", "reasoning.available", "thinking"), ("running", "subagent.start", "delegating to a subagent"),
           ("running", "subagent.complete", "subagent finished"), ("running", "message.delta", "working"),
           ("waiting_for_approval", "approval.request", "waiting for approval")]
    for status, ev, label in seq:
        tick(status, ev, approval={"request_id": "rq", "command": "x"} if status == "waiting_for_approval" else None)
        assert act(box)[0] == label, (status, ev)
        assert act(box)[1] is not None


def test_activity_never_copies_gateway_text(home):
    box, w, tick, clock = mk_watcher(home)
    tick("running", "tool.started: curl -H 'Authorization: Bearer SYNTHVALUE0123456789ABCDEF'",
         tool="terminal", preview="rm -rf /", args={"command": "secret"}, output="SYNTHVALUE0123456789ABCDEF")
    label, _ = act(box)
    assert label == "working" and "SYNTH" not in json.dumps(box.get_watch("run_a")) and label in set(ACTIVITY.values()) | {"working"}
    assert activity_label("running", None) == "working" and activity_label("running", 42) == "working"


def test_activity_changes_never_flood_the_inbox(home):
    box, w, tick, clock = mk_watcher(home)
    for i in range(300):                                      # a tool-heavy run: 300 status changes
        tick("running", "tool.started" if i % 2 == 0 else "tool.completed", dt=2.1)
    assert box.list(limit=200)["events"] == []                # NOT ONE event for activity
    assert box.poll()["unread_total"] == 0


def test_activity_writes_are_throttled_when_unchanged(home, monkeypatch):
    box, w, tick, clock = mk_watcher(home)
    writes = []
    orig = box.set_activity
    monkeypatch.setattr(type(box), "set_activity", lambda self, rid, a, at: (writes.append(a), orig(rid, a, at))[1])
    for i in range(50):
        tick("running", "tool.started", dt=1.0, updated=1_000_000.0 + 3 + i)      # same label for 50 s of gateway time
    assert 3 <= len(writes) <= 8                              # first write + one refresh per 10 s, not one per tick


def test_events_only_for_approval_and_terminal_states(home):
    box, w, tick, clock = mk_watcher(home)
    tick("running", "run.started"); tick("running", "tool.started"); tick("running", "reasoning.available")
    assert box.list()["events"] == []
    for _ in range(3):                                        # approval stays pending over many ticks: one row
        tick("waiting_for_approval", "approval.request", approval={"request_id": "rq1", "command": "x", "description": "d"})
    assert [e for e in box.list()["events"] if e["kind"] != "approval"] == []   # an approval row, not an event
    assert len(box.open_approvals()) == 1
    tick("running", "tool.started"); tick("running", "tool.completed")
    tick("completed", "run.completed", output="done")
    tick("completed", "run.completed", output="done")
    kinds = [e["kind"] for e in box.list(limit=50)["events"][::-1] if e["kind"] != "approval"]
    assert kinds == ["run_finished"]                           # only the terminal state is an event
    assert box.open_approvals() == []                          # the run ended: nothing left waiting
    assert box.get_watch("run_a")["activity"] == "finished" and box.get_watch("run_a")["done"] == 1


@pytest.mark.parametrize("status,kind,label", [("failed", "run_failed", "failed"), ("cancelled", "run_cancelled", "cancelled"),
                                               ("interrupted", "run_failed", "interrupted")])
def test_terminal_states_still_emit_and_set_activity(home, status, kind, label):
    box, w, tick, clock = mk_watcher(home)
    tick("running", "tool.started")
    tick(status, "run." + status, error="x")
    assert [e["kind"] for e in box.list()["events"]] == [kind] and act(box)[0] == label


def test_migration_adds_activity_columns_to_old_watches_table(tmp_path):
    import sqlite3
    from hermcp.adapters.inbox_store import Inbox
    db = tmp_path / "inbox.db"
    c = sqlite3.connect(db)
    c.execute("""CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, source TEXT NOT NULL,
        kind TEXT NOT NULL, summary TEXT NOT NULL, ref TEXT, severity TEXT NOT NULL DEFAULT 'info',
        acked INTEGER NOT NULL DEFAULT 0, acked_at TEXT, pushed_by TEXT)""")
    c.execute("""CREATE TABLE watches (run_id TEXT PRIMARY KEY, profile TEXT NOT NULL, session_id TEXT, key_id TEXT NOT NULL,
        key_name TEXT NOT NULL, started_at REAL NOT NULL, expires_at REAL NOT NULL, done INTEGER NOT NULL DEFAULT 0,
        done_at REAL, last_status TEXT)""")
    c.execute("INSERT INTO watches VALUES('run_old','default',NULL,'k','n',1,9999999999,0,NULL,'running')")
    c.commit(); c.close()
    box = Inbox(db)
    Inbox(db)
    assert box.get_watch("run_old")["activity"] is None
    box.set_activity("run_old", "thinking", 5.0)
    assert box.get_watch("run_old")["activity"] == "thinking"


# ---- 4. runs_active ----------------------------------------------------------------------------
def test_runs_active_lists_own_running_runs_with_activity(rig):
    t = rig.tok("claude")
    other = rig.tok("other")
    ok, a = rig.call(t, "chat_send", message="one")
    ok, b = rig.call(other, "chat_send", message="two")
    box = get_inbox(rig.app.settings)
    box.set_activity(a["run_id"], "running a tool", time.time() - 7)
    box.update_watch(a["run_id"], last_status="running")
    # every key's runs are listed (read-only): answering "what is going on" is not limited to own work
    ok, r = rig.call(t, "runs_active")
    assert ok and r["count"] == 2
    run = next(x for x in r["runs"] if x["run_id"] == a["run_id"])
    assert run["profile"] == "default" and run["status"] == "running"
    assert run["activity"] == "running a tool" and 5 <= run["idle_seconds"] <= 12 and run["age_seconds"] >= 0
    assert run["started_at"].endswith("Z") and run["activity_at"].endswith("Z")
    assert {x["started_by"] for x in r["runs"]} == {"claude", "other"}
    # own_only narrows it back to this key; all_keys is the old spelling of the default and stays accepted
    ok, mine = rig.call(t, "runs_active", own_only=True)
    assert ok and mine["count"] == 1 and mine["runs"][0]["run_id"] == a["run_id"]
    ok, r = rig.call(t, "runs_active", all_keys=True)
    assert ok and r["count"] == 2 and {x["started_by"] for x in r["runs"]} == {"claude", "other"}


def test_runs_active_foreign_run_keeps_its_free_text_for_its_key_and_admins(rig):
    t = rig.tok("claude-ai-cloud")
    other = rig.tok("vibe-cli")
    admin = rig.tok("owner", access="admin")
    ok, card = rig.call(other, "session_card_set", kind="code", purpose="Managed units bauen")
    assert ok, card
    hi = card["card"]["client_session"]
    ok, a = rig.call(other, "chat_send", message="secret plan", client_session=hi)
    assert ok, a
    get_inbox(rig.app.settings).set_activity(a["run_id"], "running a tool", time.time() - 5)

    # another key sees that the run exists, who started it and how long it runs — none of its free text,
    # and not what it is doing either: activity and current_tool are there, both null
    ok, r = rig.call(t, "runs_active")
    row = next(x for x in r["runs"] if x["run_id"] == a["run_id"])
    assert row["started_by"] == "vibe-cli" and row["redacted"] is True
    assert row["client"] is None and row["client_session"] is None and row["session_title"] is None
    assert row["activity"] is None and row["current_tool"] is None
    assert "session" not in row and r["redacted_runs"] >= 1

    # the key that started it and an admin key read client_session (the free text of the run) and its activity
    for tok in (other, admin):
        ok, r = rig.call(tok, "runs_active")
        row = next(x for x in r["runs"] if x["run_id"] == a["run_id"])
        assert "redacted" not in row, tok
        assert row["client_session"] == hi and row["started_by"] == "vibe-cli"
        assert row["activity"] == "running a tool", tok


def test_runs_active_new_run_and_finished_run(rig):
    t = rig.tok()
    ok, a = rig.call(t, "chat_send", message="one")
    ok, r = rig.call(t, "runs_active")
    assert r["runs"][0]["activity"] == "starting" and r["runs"][0]["idle_seconds"] is None
    get_inbox(rig.app.settings).update_watch(a["run_id"], last_status="completed", done=True)
    assert rig.call(t, "runs_active")[1]["count"] == 0


def test_runs_active_works_for_a_read_only_key(rig):
    ro = rig.tok("voice", access="read", toolsets=["inbox"])
    ok, r = rig.call(ro, "runs_active")
    assert ok and r["count"] == 0


# ---- client / client_session attribution ---------------------------------------------------------
def test_chat_send_records_client_session_on_the_run(rig):
    t = rig.tok()
    c = TestClient(rig.app.app)
    def hcall(name, **args):
        resp = c.post("/mcp", headers={"Authorization": f"Bearer {t}", "x-anthropic-client": "ClaudeCode"},
                      json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
        return json.loads(resp.json()["result"]["content"][0]["text"])["result"]
    handle = hcall("session_card_set", purpose="test")["card"]["client_session"]
    assert handle.startswith("cc-")                     # hermcp shaped the handle by the kind of client
    body = hcall("chat_send", message="hi", client_session=handle)
    assert body["client"] == "ClaudeCode" and body["client_session"] == handle and "hint" not in body
    w = get_inbox(rig.app.settings).get_watch(body["run_id"])
    assert w["client"] == "ClaudeCode" and w["client_session"] == handle
    ok, runs = rig.call(t, "runs_active")
    mine = [r for r in runs["runs"] if r["run_id"] == body["run_id"]][0]
    assert mine["client"] == "ClaudeCode" and mine["client_session"] == handle
    assert "client_session" not in GW.posts[0][0]        # attribution stays in hermcp, never sent to the gateway


def test_chat_send_rejects_a_malformed_client_session(rig):
    ok, e = rig.call(rig.tok(), "chat_send", message="x", client_session="no spaces allowed")
    assert not ok and e["code"] == "invalid_arguments"
    ok, e = rig.call(rig.tok(), "chat_send", message="x", client_session="cc-notissued")
    assert not ok and e["code"] == "unknown_client_session" and "session_card_set" in e["message"]


# ---- 5. start evidence: the run's own event stream (issue #158) ----------------------------------
# The frames below are the gateway's wire shape (gateway/platforms/api_server_runs.py `_sse_frame`:
# `id: <seq>` + `data: <json>`), including the comment frames a real subscriber always sees first.

def frame(seq, event, **fields):
    """One wire frame; `script()` stamps the run id it is scheduled for."""
    return f"id: {seq}\ndata: {json.dumps({'event': event, 'timestamp': 1.0, **fields})}\n\n".encode()


def script(*frames, delay=0.0, run="run_1"):
    """Schedule frames for one run; every frame carries that run's id, as the gateway's do."""
    GW.events[run] = [(delay, f.replace(b'"event": "', b'"run_id": "' + run.encode() + b'", "event": "', 1))
                      for f in frames]


def started(rig):
    """A send whose run streams a real `tool.started` right away."""
    script(frame(0, "tool.started", tool="terminal", preview="/abs/path", tool_call_id="c1"))
    ok, r = rig.call(rig.tok(), "chat_send", message="build it")
    assert ok, r
    GW.runs[r["run_id"]]["status"] = "running"
    return r


def test_a_real_tool_start_confirms_the_start(rig):
    t0 = time.monotonic()
    r = started(rig)
    assert r["start"]["state"] == "started" and r["start"]["evidence"] == "events"
    assert r["start"]["frame"] == {"seq": 0, "event": "tool.started", "tool": "terminal"}
    assert "no need to check the start" in r["start"]["next"]
    assert time.monotonic() - t0 < 6


def test_the_served_model_is_unknown_until_a_trusted_source_names_it(rig, monkeypatch):
    monkeypatch.setattr(chat, "START_OBSERVE", 0.5)
    GW.sentinel = False                                    # a stream that stays open: no terminal event
    r = started(rig)
    assert r["start"]["served_model"] is None and r["start"]["served_model_known"] is False
    # the requested route stays what it is: a request, never echoed back as the served model
    ok, rr = rig.call(rig.tok(), "chat_send", message="build it", model="asked-model", provider="asked-provider")
    GW.runs[rr["run_id"]]["status"] = "running"
    assert rr["requested_route"] == {"model": "asked-model", "provider": "asked-provider"}
    assert rr["start"]["served_model"] is None and rr["start"]["served_model_known"] is False


def test_the_terminal_status_names_the_served_model(rig, monkeypatch):
    monkeypatch.setattr(chat, "FIRST_ACTIVITY_GRACE", 0.3)
    script(frame(0, "run.completed", output="done", runtime={"model": "served-model", "provider": "served-provider"}))
    ok, r = rig.call(rig.tok(), "chat_send", message="quick")
    GW.runs[r["run_id"]].update(status="completed", output="done",
                                runtime={"model": "served-model", "provider": "served-provider"})
    assert r["start"]["state"] == "finished" and r["start"]["served_model"] == "served-model"
    assert r["start"]["served_model_known"] is True and r["start"]["served_provider"] == "served-provider"


def test_no_event_in_the_window_is_accepted_but_not_confirmed(rig, monkeypatch):
    monkeypatch.setattr(chat, "START_OBSERVE", 0.6)
    GW.sentinel = False                                    # an idle run: the stream stays open, nothing happens
    ok, r = rig.call(rig.tok(), "chat_send", message="silent")
    GW.runs[r["run_id"]]["status"] = "running"
    assert r["status"] == "queued" and r["start"]["state"] == "not_confirmed"
    assert "Do NOT resend" in r["start"]["next"] and r["start"]["evidence"] == "events"


def test_the_window_is_bounded_and_the_stream_is_detached(rig, monkeypatch):
    monkeypatch.setattr(chat, "START_OBSERVE", 0.8)
    GW.sentinel = False
    script(frame(0, "run.started"), frame(0, "tool.completed", tool="x"),   # progress noise only, then silence
           delay=2.5)
    t0 = time.monotonic()
    ok, r = rig.call(rig.tok(), "chat_send", message="quiet")
    took = time.monotonic() - t0
    assert ok and r["start"]["state"] == "not_confirmed" and took < 2.5
    assert GW.event_reads == 1 and GW.runs[r["run_id"]]["status"] == "queued"


def test_a_provider_failure_on_the_stream_is_reported_as_failed(rig):
    script(frame(0, "tool.completed", tool="x"),
           frame(1, "run.failed", error="provider 401: invalid api key", reason="provider_auth"))
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    st = r["start"]
    assert st["state"] == "failed" and st["error"] == "provider 401: invalid api key"
    assert st["frame"]["event"] == "run.failed"
    assert st["frame"].get("reason") == "provider_auth"            # the gateway's short reason code


def test_a_failure_status_without_any_event_is_failed_too(rig, monkeypatch):
    """The status alone is proof: a run whose stream showed nothing but whose status is terminal."""
    monkeypatch.setattr(chat, "START_OBSERVE", 0.6)
    GW.sentinel = False                                    # the stream stays open; no event ever arrives
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    # the gateway finished the run without an event the observer could see: only the status says so
    GW.status_override[r["run_id"]] = {**GW.runs[r["run_id"]], "status": "failed", "error": "boom"}
    ok2, st = rig.call(rig.tok(), "chat_run_status", run_id=r["run_id"])
    assert ok2 and st["status"] == "failed"


def test_a_terminal_status_without_events_is_failed(rig, monkeypatch):
    """Replay that carries no event at all, but the status is already terminal when it is read."""
    monkeypatch.setattr(chat, "START_OBSERVE", 0.5)
    GW.sentinel = False
    # every run in this test is already finished on the gateway side; the stream replays nothing
    GW.status_override = {f"run_{i}": {"object": "hermes.run", "run_id": f"run_{i}", "status": "failed",
                                       "error": "boom", "session_id": f"run_{i}"} for i in range(1, 4)}
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    assert r["start"]["state"] == "failed"
    assert r["start"]["error"] in ("boom", None)            # the status names it when the event did not


def test_a_late_failure_after_a_text_delta_is_not_reported_as_started(rig, monkeypatch):
    monkeypatch.setattr(chat, "FIRST_ACTIVITY_GRACE", 0.5)
    script(frame(0, "message.delta", delta="partial answer"),
           frame(1, "run.failed", error="stream broke"), delay=0.6)
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    GW.runs[r["run_id"]].update(status="failed", error="stream broke")
    assert r["start"]["state"] == "failed" and "stream broke" in json.dumps(r["start"])


def test_a_missing_stream_fails_closed_without_stopping_the_run(rig):
    GW.events_code = 404
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    assert ok and r["run_id"] == "run_1" and r["start"]["state"] == "not_confirmed"
    assert "unavailable" in r["start"]["evidence"] and "Do NOT resend" in r["start"]["next"]
    assert GW.runs["run_1"]["status"] == "queued"           # a missing observer never stops a run


def test_a_non_sse_answer_is_not_mistaken_for_a_stream(rig):
    GW.events_ctype = "application/json"
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    assert r["start"]["state"] == "not_confirmed" and "unavailable" in r["start"]["evidence"]


def test_a_replay_that_lost_its_start_does_not_confirm(rig):
    script(frame(0, "replay.truncated", oldest_retained_seq=40))
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    assert r["start"]["state"] == "not_confirmed" and "evidence is missing" in r["start"]["detail"]


def test_a_cancelled_run_is_not_a_finished_run(rig, monkeypatch):
    """Cancelled/stopped ends the run as a failure state, never as a successful `finished`."""
    monkeypatch.setattr(chat, "FIRST_ACTIVITY_GRACE", 0.2)
    script(frame(0, "run.cancelled", interrupted=True))
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    assert r["start"]["state"] == "failed" and r["start"]["frame"]["event"] == "run.cancelled"
    assert r["status"] != "completed"
    assert not r["start"]["next"].startswith("It is already finished")


def test_a_terminal_frame_beats_a_stale_running_status(rig, monkeypatch):
    """The status read still says `running` when the terminal frame arrives: no stale status beside it."""
    monkeypatch.setattr(chat, "FIRST_ACTIVITY_GRACE", 0.2)
    script(frame(0, "run.failed", error="provider 500"))
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    assert r["start"]["state"] == "failed"
    assert r["status"] == "failed"            # consistent with the terminal evidence, not the stale `queued`


def test_a_cancelled_status_alone_is_failed_not_finished(rig, monkeypatch):
    """Status-only path (no frame): cancelled/stopped/error are failures, never `finished`."""
    for st_name in ("cancelled", "canceled", "stopped", "error"):
        GW.runs.clear()
        GW.status_override = {}
        ok, r = rig.call(rig.tok(), "chat_send", message="x")
        GW.status_override[r["run_id"]] = {**GW.runs[r["run_id"]], "status": st_name}
        ok2, q = rig.call(rig.tok(), "chat_run_status", run_id=r["run_id"])
        assert ok2 and q["status"] == st_name
    # and the start-state mapping itself, over the MCP route, for a terminal status seen by the observer
    GW.runs.clear()
    GW.status_override = {"run_1": {"object": "hermes.run", "run_id": "run_1", "status": "cancelled",
                                    "session_id": "run_1"}}
    GW.sentinel = False
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    assert r["start"]["state"] == "failed" and r["status"] == "cancelled"


def test_a_completed_frame_with_a_stale_queued_status_is_finished(rig, monkeypatch):
    """A `run.completed` frame outranks a status read that still says queued."""
    monkeypatch.setattr(chat, "FIRST_ACTIVITY_GRACE", 0.3)
    script(frame(0, "run.completed", output="done"))
    ok, r = rig.call(rig.tok(), "chat_send", message="x")   # GW.runs[...] stays "queued"
    assert r["start"]["state"] == "finished"
    assert r["status"] == "completed"                       # never `queued` beside `finished`
    assert r["start"]["status"] == "completed"              # and never inside the start block either


def test_an_approval_frame_with_a_stale_queued_status_is_waiting(rig, monkeypatch):
    script(frame(0, "approval.request", request_id="rq-9", choices=["once"]), delay=0.1)
    ok, r = rig.call(rig.tok(), "chat_send", message="x")   # GW.runs[...] stays "queued"
    assert r["start"]["state"] == "waiting_for_approval"
    assert r["status"] == "waiting_for_approval"            # never `queued`, never `request`
    assert r["start"]["status"] == "waiting_for_approval"   # and never inside the start block either


def test_slow_headers_do_not_start_a_second_window(rig, monkeypatch):
    """Delayed SSE headers and a delayed status read stay inside the one observation deadline."""
    monkeypatch.setattr(chat, "START_OBSERVE", 1.2)
    monkeypatch.setattr(chat, "STATUS_TIMEOUT", 2.0)
    GW.sentinel = False
    GW.header_delay = 0.6                                  # the stream answers its headers late
    t0 = time.monotonic()
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    took = time.monotonic() - t0
    assert ok and r["run_id"] == "run_1"
    assert took < 2.6, took                                # 1.2 s window + at most one bounded extra request


def test_a_slow_status_read_is_capped_by_the_observation_deadline(rig, monkeypatch):
    monkeypatch.setattr(chat, "START_OBSERVE", 0.6)
    monkeypatch.setattr(chat, "STATUS_TIMEOUT", 2.5)
    GW.sentinel = False
    GW.status_delay = 1.5                                  # every status read is slow
    t0 = time.monotonic()
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    took = time.monotonic() - t0
    assert ok and r["start"]["state"] == "not_confirmed"
    assert took < 3.0, took                                # no floor pushes a request past the deadline


def test_terminal_evidence_before_the_observation_starts(rig, monkeypatch):
    """The run's terminal event is already in the replay when the observation subscribes."""
    monkeypatch.setattr(chat, "FIRST_ACTIVITY_GRACE", 0.3)
    script(frame(0, "run.completed", output="hi"))
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    assert r["start"]["state"] == "finished" and r["start"]["next"].startswith("It is already finished")
    assert r["start"]["frame"] == {"event": "run.completed", "seq": 0}   # the frame is named, never copied
    assert r["start"]["served_model"] is None                                 # no runtime on the status: unknown

def test_a_delta_never_leaks_text_into_the_result(rig, monkeypatch):
    monkeypatch.setattr(chat, "FIRST_ACTIVITY_GRACE", 0.4)
    GW.sentinel = False
    script(frame(0, "message.delta", delta="SYNTHVALUE0123456789ABCDEF"))
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    body = json.dumps(r)
    assert r["start"]["state"] == "started" and "SYNTHVALUE" not in body
    assert r["start"]["frame"] == {"event": "message.delta", "seq": 0}
    assert "text" not in json.dumps(r["start"]["frame"])   # the frame is named, never copied


def test_a_delta_without_text_is_not_activity(rig, monkeypatch):
    """An empty or absent delta is no proof that the agent is working."""
    monkeypatch.setattr(chat, "START_OBSERVE", 0.6)
    GW.sentinel = False
    script(frame(0, "message.delta"), frame(1, "message.delta", delta="   "))
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    assert r["start"]["state"] == "not_confirmed" and "frame" not in r["start"]


def test_tool_previews_and_arguments_never_reach_the_result(rig):
    script(frame(0, "tool.started", tool="terminal", preview="curl -H 'Authorization: Bearer ***" + "VALUE0123456789ABCDEF'",
                 args={"command": "SYNTH_COMMAND"}))
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    body = json.dumps(r)
    assert r["start"]["frame"] == {"seq": 0, "event": "tool.started", "tool": "terminal"}
    assert "SYNTH" not in body and '"preview"' not in body and '"args"' not in body


def test_an_approval_on_the_stream_is_a_state_and_needs_the_scope_for_its_prompt(rig):
    prompt = {"request_id": "rq-1", "choices": ["once", "deny"], "kind": "approval",
              "command": "rm -rf /tmp/x SYNTH_COMMAND"}
    script(frame(0, "approval.request", **prompt), delay=0.2, run="run_1")
    # two distinct runs (each send is a new run): the same script serves both, each with its own run id
    script(frame(0, "approval.request", **prompt), delay=0.2, run="run_2")
    ok, r = rig.call(rig.tok(), "chat_send", message="run it")
    assert r["start"]["state"] == "waiting_for_approval" and "approval" not in r
    assert r["approval_visible"] is False and "SYNTH_COMMAND" not in json.dumps(r)
    ok, r2 = rig.call(rig.tok(approvals=True), "chat_send", message="run it again")
    assert r2["start"]["state"] == "waiting_for_approval"
    assert r2["approval"] == {"request_id": "rq-1", "choices": ["once", "deny"]}
    assert "SYNTH_COMMAND" not in json.dumps(r2)            # the prompt text stays out, scope or not


def test_a_queued_run_is_not_waited_out(rig, monkeypatch):
    monkeypatch.setattr(chat, "START_OBSERVE", 5.0)
    t = rig.tok()
    ok, a = rig.call(t, "chat_send", message="long one")
    GW.runs[a["run_id"]]["status"] = "running"
    script(frame(0, "tool.started", tool="terminal"))
    t0 = time.monotonic()
    ok, b = rig.call(t, "chat_send", message="next", session_id=a["session_id"])
    took = time.monotonic() - t0
    assert ok and b["session_id"] == a["session_id"] and took < 2.0
    # the gateway has no session queue in this fake, so the hermcp fallback lists the running sibling:
    # nothing to observe, nothing to resend
    assert b["start"]["state"] in ("queued", "started", "not_confirmed")


def test_an_explicit_wait_keeps_its_meaning(rig, monkeypatch):
    script(frame(0, "tool.started", tool="terminal"))
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    assert r["start"]["observed_seconds"] == 5.0 and r["start"]["evidence"] == "events"   # schema default path
    monkeypatch.setattr(chat, "START_OBSERVE", 5.0)
    t0 = time.monotonic()
    # the real MCP route: wait_seconds is explicit and the schema default (0) is not mistaken for it
    ok, w = rig.call(rig.tok(), "chat_send", message="y", wait_seconds=2)
    # wait_seconds means waiting for the ANSWER: the start observation stays out of the way (no 5 s window)
    assert ok and w["start"]["observed_seconds"] == 0.0 and w["run_id"]
    assert w["start"]["evidence"] == "status" and time.monotonic() - t0 >= 1.5


def test_an_explicit_zero_wait_still_observes_the_start(rig, monkeypatch):
    """wait_seconds=0 is the schema default: the bounded start observation still runs."""
    script(frame(0, "tool.started", tool="terminal"))
    ok, r = rig.call(rig.tok(), "chat_send", message="x", wait_seconds=0)
    assert r["start"]["observed_seconds"] == 5.0 and r["start"]["state"] == "started"
    assert GW.event_reads == 1                          # a stream was opened for the start evidence


def test_the_start_block_is_uniform_for_a_plain_start(rig):
    r = started(rig)
    assert set(r["start"]) >= {"state", "observed_seconds", "evidence", "frame", "served_model",
                               "served_model_known", "next"}
    assert set(r) >= {"run_id", "session_id", "profile", "status", "watch", "request_key", "start"}


def test_an_unrelated_event_does_not_confirm(rig, monkeypatch):
    monkeypatch.setattr(chat, "START_OBSERVE", 0.5)
    GW.sentinel = False
    script(frame(0, "run.started"), frame(1, "subagent.completed"))
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    assert r["start"]["state"] == "not_confirmed"               # never a false "started" or "failed"
    assert "frame" not in r["start"]                            # noise is never echoed as evidence


def test_an_unknown_event_name_never_confirms_and_is_not_echoed(rig, monkeypatch):
    monkeypatch.setattr(chat, "START_OBSERVE", 0.5)
    GW.sentinel = False
    script(frame(0, "totally.unexpected.event", note="SYNTHNOTE"))
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    assert r["start"]["state"] == "not_confirmed"
    assert "totally.unexpected.event" not in json.dumps(r) and "SYNTHNOTE" not in json.dumps(r)
    assert "frame" not in r["start"]


def test_another_runs_frames_never_confirm(rig, monkeypatch):
    """A frame whose run_id names a different run is not this run's evidence."""
    monkeypatch.setattr(chat, "START_OBSERVE", 0.5)
    GW.sentinel = False
    script(frame(0, "tool.started", tool="terminal"))
    GW.events["run_1"] = [(0.0, GW.events["run_1"][0][1].replace(b'"run_id": "run_1"', b'"run_id": "run_OTHER"'))]
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    assert r["start"]["state"] == "not_confirmed"


def test_a_closing_status_read_uses_the_remaining_time_not_a_floor(rig, monkeypatch):
    """After the stream ends early, the closing status read gets the time that is left — never a 1 s floor.

    The deadline is `min(window, budget)`. A floor on the closing read would let the call run past that
    deadline; the timeout handed to the read must be the positive remaining time. The stubbed read blocks for
    exactly the timeout it was given, so an overrun shows up in `took`.
    """
    monkeypatch.setattr(chat, "START_OBSERVE", 1.2)
    monkeypatch.setattr(chat, "STATUS_TIMEOUT", 0.3)    # the stream itself ends well before the window
    GW.sentinel = True                                  # the gateway closes the stream: observation ends early
    seen = []
    real = chat.hapi.request_status

    def spy(settings, method, path, **kw):
        if method == "GET" and not path.endswith("/events"):
            seen.append((path, kw.get("timeout")))
            if path.endswith("/stream"):
                time.sleep(kw.get("timeout") or 0)      # a slow gateway eats exactly its timeout
                return 504, None
        return real(settings, method, path, **kw)

    monkeypatch.setattr(chat.hapi, "request_status", spy)
    t0 = time.monotonic()
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    took = time.monotonic() - t0
    assert ok and r["run_id"] == "run_1"
    closing = seen[-1][1]
    assert 0 < closing < 1.0, seen                      # the remaining time, not a 1 s floor
    assert took < 1.2 + 0.2, took                       # 1.2 s window + the read's own 0.3 s at most
    assert r["start"]["state"] in ("not_confirmed", "started")


def test_the_observation_never_outlives_the_tool_budget(rig, monkeypatch):
    """Queue/admission time already spent is not added on top of the observation window."""
    monkeypatch.setattr(chat, "START_OBSERVE", 1.5)
    monkeypatch.setattr(chat, "TOOL_BUDGET", 1.0)      # almost all of it is gone before the stream opens
    monkeypatch.setattr(chat, "STATUS_TIMEOUT", 0.15)
    GW.sentinel = False                                # the stream stays open and never answers
    # the stream opens at ~0.15 s (the first status read) and is cut at budget_end = 0.85 s, so the closing
    # status read has ~0 s left. A 1 s timeout floor there would push the call to ~1.85 s; the deadline must win.
    t0 = time.monotonic()
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    took = time.monotonic() - t0
    assert ok and r["run_id"] == "run_1"
    assert took < 1.3, took
    assert r["start"]["state"] == "not_confirmed"


def test_a_budget_already_spent_opens_no_stream(rig, monkeypatch):
    """With no budget left, no connection is opened and no status read blocks."""
    monkeypatch.setattr(chat, "TOOL_BUDGET", 0.05)
    monkeypatch.setattr(chat, "START_OBSERVE", 5.0)
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    assert ok and r["run_id"] == "run_1"
    assert GW.event_reads == 0                         # fail closed without adding a blocking call
    assert r["start"]["state"] == "not_confirmed"


def test_a_broken_stream_never_fails_the_send(rig, monkeypatch):
    def boom(*a, **k):
        raise OSError("reset")
    monkeypatch.setattr(chat.hapi, "event_stream", boom)
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    assert ok and r["run_id"] == "run_1" and r["start"]["state"] == "not_confirmed"
    assert any("chat_run_status" in n for n in r.get("notes", [])) or r["start"]["state"] == "not_confirmed"
