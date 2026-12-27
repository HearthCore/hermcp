"""Clarification controls (#205): the native `clarify` is an answer, never a permission.

One fake gateway mirrors the real Hermes api_server contract for clarify
(``gateway/platforms/api_server_authority_runs.respond_run``, verified against the installed tree
2026-12-27):

* ``GET /v1/runs/{id}`` → status with ``pending_controls`` entries ``{kind: "clarify", prompt_id,
  execution_generation, question, choices, multi_select}``;
* ``POST /v1/runs/{id}/clarify`` with exactly ``{request_id, execution_generation, answer}``;
  409 ``stale_generation`` / ``approval_not_pending`` (hint ``run_not_waiting``) / 404 for an unknown
  run. Answering resolves the native waiter of that turn in place (no new run is started: the fake
  fails loudly if anything calls ``POST /v1/runs``).

Every test goes through the real entry points (the tool registry over the MCP app), never a private
helper; only the HTTP gateway and the native session store are fakes.
"""
import json
import os
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hermcp.adapters import clarify_events
from hermcp.adapters.inbox_store import get_inbox
from hermcp.app import create_app
from hermcp.scopes import Scopes
from hermcp.settings import load_settings

RUN = "run_clar"
SESSION = "sess_leaf"
Q1 = "appr-not-a-clarify"        # an approval prompt in the same projection: never listing as clarify
Q2 = "clar_2"                    # multi-select
SECRET_QUESTION = "synthetic-clarify-question-text"

SESSIONS_DDL = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY, parent_session_id TEXT, source TEXT, end_reason TEXT,
    started_at REAL NOT NULL, model_config TEXT);
"""


class GW(BaseHTTPRequestHandler):
    """The clarify slice of the api_server: one run, one live clarification set, strict body check."""
    state = {}
    calls = []

    def _send(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        GW.calls.append(("GET", self.path, None))
        rid = self.path.rsplit("/", 1)[-1]
        if rid != RUN:
            return self._send(404, {"error": "unknown run"})
        if GW.state.get("legacy"):
            return self._send(200, {"run_id": RUN, "status": "running", "session_id": SESSION})
        return self._send(200, {"run_id": RUN, "status": "waiting_for_approval", "session_id": SESSION,
                                "pending_controls": [dict(c) for c in GW.state["controls"]]})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        GW.calls.append(("POST", self.path, body))
        if not self.path.endswith(f"/v1/runs/{RUN}/clarify"):
            return self._send(500, {"error": f"unexpected POST {self.path}: a clarify answer must never start a run"})
        if set(body) != {"request_id", "execution_generation", "answer"}:
            return self._send(400, {"error": "invalid_params"})
        live = [c for c in GW.state["controls"] if c["kind"] == "clarify"
                and c["prompt_id"] == body["request_id"]]
        if not live:
            return self._send(409, {"error": "approval_not_pending", "hint": "run_not_waiting"})
        if body["execution_generation"] != GW.state["generation"]:
            return self._send(409, {"error": "stale_generation"})
        GW.state["answers"].append((body["request_id"], body["answer"]))
        GW.state["controls"] = [c for c in GW.state["controls"] if c["prompt_id"] != body["request_id"]]
        return self._send(200, {"run_id": RUN, "status": "resolved", "prompt_id": body["request_id"]})

    def log_message(self, *a):
        pass


@pytest.fixture()
def gw():
    GW.state = {"generation": 7, "answers": [], "controls": [
        {"kind": "approval", "prompt_id": Q1, "execution_generation": 7, "choices": ["once", "deny"]},
        {"kind": "clarify", "prompt_id": "clar_1", "execution_generation": 7, "question": SECRET_QUESTION,
         "choices": ["Alpha", "Beta"], "multi_select": False},
        {"kind": "clarify", "prompt_id": Q2, "execution_generation": 7, "question": "pick some",
         "choices": ["A", "B", "C"], "multi_select": True},
    ]}
    GW.calls = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), GW)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def _sessions(home, rows):
    path = home / "state.db"
    con = sqlite3.connect(path)
    con.executescript(SESSIONS_DDL)
    for i, (sid, parent, source, end, cfg) in enumerate(rows):
        con.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?)",
                    (sid, parent, source, end, 1000.0 + i, None if cfg is None else json.dumps(cfg)))
    con.commit()
    con.close()


@pytest.fixture()
def happ(home, gw, monkeypatch):
    """The real app against the fake gateway; one native session store with a two-level delegation."""
    monkeypatch.setenv("HERMES_API_URL", f"http://127.0.0.1:{gw.server_address[1]}")
    # A second served profile: the cross-profile refusal must come from the ownership check, not
    # from "that profile's gateway is not running".
    (home / "profiles" / OTHER).mkdir(parents=True, exist_ok=True)
    _sessions(home, [
        ("sess_root", None, "cli", None, None),
        (SESSION, "sess_root", "delegation", None, {"_delegate_from": "sess_root"}),
    ])
    (home / "gateway_state.json").write_text(json.dumps({
        "pid": os.getpid(), "start_time": 1, "gateway_state": "running", "platforms": {},
        "served_profiles": ["default", OTHER]}))
    return create_app(load_settings({"HERMES_HOME": str(home), "HERMCP_ALLOWED_HOSTS": "testserver,127.0.0.1",
                                     "HERMCP_RATE_PER_MIN": "0", "HERMCP_RATE_READ_PER_MIN": "0",
                                     "HERMCP_RATE_WRITE_PER_MIN": "0", "HERMCP_RATE_ADMIN_PER_MIN": "0"}))


OTHER = "researcher"


def _call(happ, tool, args=None, **scope):
    """One tool call as a named key: ``profiles=``, ``approvals=``, ``access=``, ``clarify=``, ``key=``."""
    from hermcp.registry import Principal
    key = scope.pop("key", "k1")
    scopes = Scopes(toolsets=["chat", "approvals"], profiles=scope.pop("profiles", ["*"]),
                    approvals=scope.pop("approvals", True), access=scope.pop("access", "write"), **scope)
    return happ.registry.invoke(tool, args or {}, Principal(key, key, scopes), happ.settings, None)


def _watch(happ, key="k1"):
    get_inbox(happ.settings).add_watch(run_id=RUN, profile="default", session_id=SESSION, key_id=key, key_name=key)


def _typed(happ):
    with get_inbox(happ.settings)._session() as db:
        return [(r["kind"], json.loads(r["event_payload"])) for r in
                db.execute("SELECT kind,event_payload FROM events WHERE origin='mcp_event' ORDER BY id")]


# -- discovery -------------------------------------------------------------------------------------
def test_clarify_pending_lists_answers_not_approvals_and_keeps_text_to_clarify_scope(happ):
    _watch(happ)
    out = _call(happ, "clarify_pending")["result"]
    ids = [c["request_id"] for c in out["pending_clarifications"]]
    assert ids == ["clar_1", Q2]                       # the approval prompt is not a clarification
    assert Q1 not in json.dumps(out)
    # without the clarify scope: ids/state only, no question, no options
    for item in out["pending_clarifications"]:
        assert "question" not in item and "options" not in item
        assert item["next"]["tool"] == "clarify_answer"
    assert SECRET_QUESTION not in json.dumps(out)
    # with the clarify scope the question and the options travel
    out2 = _call(happ, "clarify_pending", clarify=True)["result"]
    first = out2["pending_clarifications"][0]
    assert first["question"] == SECRET_QUESTION and first["options"] == ["Alpha", "Beta"]


def test_discovery_rides_the_existing_views(happ):
    _watch(happ)
    status = _call(happ, "chat_run_status", {"run_id": RUN})["result"]
    assert [c["request_id"] for c in status["clarifications"]] == ["clar_1", Q2]
    assert status["clarifications"][0]["next"]["arguments"] == {
        "run_id": RUN, "request_id": "clar_1", "execution_generation": 7}
    pending = _call(happ, "approvals_pending")["result"]
    assert [c["request_id"] for c in pending["pending_clarifications"]] == ["clar_1", Q2]
    assert "clarifications" not in get_inbox(happ.settings).open_approvals(["default"])[0] \
        if get_inbox(happ.settings).open_approvals(["default"]) else True


def test_a_key_without_the_approvals_scope_never_sees_a_clarification(happ):
    _watch(happ)
    out = _call(happ, "chat_run_status", {"run_id": RUN}, approvals=False)["result"]
    assert "clarifications" not in out and "pending_controls" not in out
    denied = _call(happ, "clarify_pending", approvals=False)
    assert denied["ok"] is False and denied["error"]["code"] == "forbidden"


# -- answering -------------------------------------------------------------------------------------
def test_choice_answer_resolves_the_exact_native_waiter_once(happ):
    _watch(happ)
    first = _call(happ, "clarify_answer", {"run_id": RUN, "request_id": "clar_1", "execution_generation": 7,
                                           "answer_kind": "choice", "answer": "Beta", "request_key": "k"})["result"]
    assert first["answered"] is True and first["outcome"] == "answered"
    assert first["readback"] == {"still_pending": False, "run_status": "waiting_for_approval"}
    assert GW.state["answers"] == [("clar_1", "Beta")]
    assert first["next"]["tool"] == "chat_run_status"
    # the origin chain travels with the receipt: verified, leaf run -> leaf session -> delegating parent
    assert first["origin"]["status"] == "verified"
    assert [l["id"] for l in first["origin"]["chain"]] == [RUN, SESSION, "sess_root"]

    # a second answer for the same request is refused, not applied twice
    again = _call(happ, "clarify_answer", {"run_id": RUN, "request_id": "clar_1", "execution_generation": 7,
                                           "answer_kind": "choice", "answer": "Beta", "request_key": "k"})
    assert again["ok"] is False and again["error"]["code"] == "clarify_not_pending"
    assert GW.state["answers"] == [("clar_1", "Beta")]
    assert len([c for c in GW.calls if c[0] == "POST"]) == 1


def test_stale_generation_is_typed_and_sends_nothing(happ):
    _watch(happ)
    out = _call(happ, "clarify_answer", {"run_id": RUN, "request_id": "clar_1", "execution_generation": 3,
                                         "answer_kind": "choice", "answer": "Beta"})["result"]
    assert out["outcome"] == "stale" and out["answered"] is False
    assert out["current_execution_generation"] == 7
    assert GW.state["answers"] == [] and not [c for c in GW.calls if c[0] == "POST"]


def test_gateway_reported_stale_leaves_a_truthful_receipt(happ):
    _watch(happ)
    GW.state["generation"] = 8                       # the turn rotated between discovery and answer
    out = _call(happ, "clarify_answer", {"run_id": RUN, "request_id": "clar_1", "execution_generation": 7,
                                         "answer_kind": "choice", "answer": "Alpha"})["result"]
    assert out["outcome"] == "stale" and out["applied"] is False and out["http_status"] == 409
    assert "generation" in out["reason"]


def test_free_text_multi_select_and_skip_reach_the_waiter_verbatim(happ):
    _watch(happ)
    assert _call(happ, "clarify_answer", {"run_id": RUN, "request_id": "clar_1", "execution_generation": 7,
                                          "answer_kind": "text", "answer": "a third thing"})["result"]["answered"]
    assert _call(happ, "clarify_answer", {"run_id": RUN, "request_id": Q2, "execution_generation": 7,
                                          "answer_kind": "multi_select", "answers": ["C", "A"]})["result"]["answered"]
    assert GW.state["answers"] == [("clar_1", "a third thing"), (Q2, '["C", "A"]')]


def test_skip_resolves_the_waiter_with_the_native_empty_answer(happ):
    _watch(happ)
    out = _call(happ, "clarify_answer", {"run_id": RUN, "request_id": "clar_1", "execution_generation": 7,
                                         "answer_kind": "skip"})["result"]
    assert out["answered"] and out["answer_kind"] == "skip"
    assert GW.state["answers"] == [("clar_1", "")]


def test_offered_options_are_enforced_locally(happ):
    _watch(happ)
    out = _call(happ, "clarify_answer", {"run_id": RUN, "request_id": "clar_1", "execution_generation": 7,
                                         "answer_kind": "choice", "answer": "Gamma"})
    assert out["ok"] is False and out["error"]["code"] == "answer_not_offered"
    assert GW.state["answers"] == []
    many = _call(happ, "clarify_answer", {"run_id": RUN, "request_id": "clar_1", "execution_generation": 7,
                                          "answer_kind": "multi_select", "answers": ["Alpha"]})
    assert many["ok"] is False and many["error"]["code"] == "invalid_answer"


def test_cancellation_is_typed_unsupported(happ):
    _watch(happ)
    out = _call(happ, "clarify_answer", {"run_id": RUN, "request_id": "clar_1", "execution_generation": 7,
                                         "answer_kind": "cancel"})["result"]
    assert out["outcome"] == "unsupported" and out["applied"] is False
    assert GW.state["answers"] == []


# -- isolation and approvals ----------------------------------------------------------------
def test_cross_profile_key_is_refused_without_a_read(happ):
    get_inbox(happ.settings).add_watch(run_id=RUN, profile="default", session_id=SESSION, key_id="k2", key_name="k2")
    out = _call(happ, "clarify_answer", {"run_id": RUN, "request_id": "clar_1", "execution_generation": 7,
                                         "answer_kind": "choice", "answer": "Alpha"},
                profiles=[OTHER], key="k2")
    assert out["ok"] is False and out["error"]["code"] == "forbidden"
    assert GW.state["answers"] == [] and not GW.calls


def test_answering_a_clarification_has_no_approval_side_effect(happ):
    _watch(happ)
    approvals = [c for c in GW.state["controls"] if c["kind"] == "approval"]
    box = get_inbox(happ.settings)
    before = box.open_approvals(["default"])
    with box._session() as db:
        decisions_before = db.execute("SELECT COUNT(*) FROM approval_decisions").fetchone()[0]
    _call(happ, "clarify_answer", {"run_id": RUN, "request_id": "clar_1", "execution_generation": 7,
                                   "answer_kind": "choice", "answer": "Alpha"})
    assert box.open_approvals(["default"]) == before      # no approval row opened, settled or decided
    with box._session() as db:
        assert db.execute("SELECT COUNT(*) FROM approval_decisions").fetchone()[0] == decisions_before
    assert [c for c in GW.state["controls"] if c["kind"] == "approval"] == approvals


def test_an_approval_request_id_is_not_a_clarification(happ):
    _watch(happ)
    out = _call(happ, "clarify_answer", {"run_id": RUN, "request_id": Q1, "execution_generation": 7,
                                         "answer_kind": "choice", "answer": "once"})
    assert out["ok"] is False and out["error"]["code"] == "clarify_not_pending"


def test_older_hermes_without_the_projection_is_typed_unsupported(happ):
    """An older Hermes run status has no `pending_controls`: nothing is discovered, and the run is
    reported as unsupported instead of an empty "nothing pending"."""
    _watch(happ)
    from hermcp.adapters import run_clarify
    GW.state["legacy"] = True                      # the fake now answers the legacy shape
    assert run_clarify.projection_supported({"status": "running", "approval": None})
    assert run_clarify.projection_supported({"status": "running", "pending_controls": []})
    assert not run_clarify.projection_supported({"status": "running"})
    out = _call(happ, "clarify_pending", {"run_id": RUN})["result"]
    assert out["count"] == 0 and out["pending_clarifications"] == []
    assert out["unsupported"] == [{"run_id": RUN, "reason": out["unsupported"][0]["reason"]}]
    assert "pending_controls" in out["unsupported"][0]["reason"]


# -- lifecycle events ----------------------------------------------------------------------
def _service(happ):
    from hermcp.adapters.mcp_events_service import EventsService
    from hermcp.keys import KeyStore
    from hermcp.registry import Principal
    store = KeyStore(happ.settings.data / "keys.json")
    key, _ = store.create("subscriber", Scopes(toolsets=["inbox"], profiles=["*"], approvals=True, clarify=True))
    return EventsService(get_inbox(happ.settings), store, post=lambda *a, **k: (200, b"")), \
        Principal(key.id, key.name, key.scopes)


def _subscribes(happ, kind, keys, types=None):
    """The subscribe-time authorization gate itself (no webhook challenge in the way)."""
    from hermcp.adapters import mcp_events as M
    service, principal = _service(happ)
    record = service._record(principal)
    definition = M.SELECTORS[kind]
    return M.authorized(definition.authorize_subscribe, get_inbox(happ.settings), record, keys, types, 0)


def _subscribe(happ, kind, keys, types=None):
    service, principal = _service(happ)
    return service.subscribe(principal, {"selector": {"kind": kind, "keys": keys},
                                         "eventTypes": types or list(clarify_events.EVENT_NAMES),
                                         "delivery": {"mode": "webhook", "url": "https://callback.invalid/hook",
                                                      "secret": "whsec_" + "YWFh" * 8}})


def test_requested_then_answered_events_carry_ids_only(happ):
    _watch(happ)
    _call(happ, "clarify_pending", {"run_id": RUN})           # discovery announces the first sighting
    _subscribes(happ, "clarify_request", {"clarify_id": "clar_1"})
    _call(happ, "clarify_answer", {"run_id": RUN, "request_id": "clar_1", "execution_generation": 7,
                                   "answer_kind": "choice", "answer": "Alpha"})
    typed = [(k, p) for k, p in _typed(happ) if k in clarify_events.EVENT_NAMES]
    names = [k for k, _ in typed]
    # clar_2 was announced by the same discovery call (first sighting of that waiter too)
    assert names == [clarify_events.REQUESTED, clarify_events.REQUESTED, clarify_events.ANSWERED]
    assert sorted(p["clarify_id"] for k, p in typed if k == clarify_events.REQUESTED) == ["clar_1", Q2]
    requested = typed[0][1]
    assert set(requested) <= {"clarify_id", "profile", "session_id", "run_id", "status", "event_type",
                              "execution_generation", "chain", "origin_status"}
    assert requested["clarify_id"] == "clar_1" and requested["execution_generation"] == 7
    assert [l["id"] for l in requested["chain"] if l["type"] == "session"] == [SESSION, "sess_root"]
    blob = json.dumps([p for _, p in typed])
    assert "Beta" not in blob and "Alpha" not in blob
    assert SECRET_QUESTION not in blob                            # no question text in an event
    answered = typed[2][1]
    assert answered["status"] == "answered" and "decision" not in answered

    # the same transition observed again produces nothing (redelivery is structurally impossible)
    clarify_events.emit(box=get_inbox(happ.settings), name=clarify_events.ANSWERED, profile="default",
                        run_id=RUN, session_id=SESSION, clarify={"request_id": "clar_1", "execution_generation": 7},
                        origin={"status": "unverified", "chain": []})
    assert [k for k, _ in _typed(happ) if k in clarify_events.EVENT_NAMES].count(clarify_events.ANSWERED) == 1


def test_event_delivery_requires_the_clarify_scope(happ):
    _watch(happ)
    _call(happ, "clarify_pending", {"run_id": RUN})
    from hermcp.adapters.mcp_events_service import EventsService
    from hermcp.keys import KeyStore
    from hermcp.registry import Principal
    store = KeyStore(happ.settings.data / "keys.json")
    key, _ = store.create("approvals-only", Scopes(toolsets=["inbox"], profiles=["*"], approvals=True))
    principal = Principal(key.id, key.name, key.scopes)
    service = EventsService(get_inbox(happ.settings), store, post=lambda *a, **k: (200, b""))
    with pytest.raises(PermissionError):                  # approvals alone is not clarify read access
        service.subscribe(principal, {"selector": {"kind": "clarify_request", "keys": {"clarify_id": "clar_1"}},
                                      "eventTypes": [clarify_events.REQUESTED],
                                      "delivery": {"mode": "webhook", "url": "https://callback.invalid/hook",
                                                   "secret": "whsec_" + "YWFh" * 8}})


def test_session_source_subscription_matches_a_nested_clarification(happ):
    """A parent-chat observer subscribes by its own session id (explicit relation, not native ancestry)."""
    _watch(happ)
    _call(happ, "clarify_pending", {"run_id": RUN})
    from hermcp.adapters import clarify_events as CE
    box = get_inbox(happ.settings)
    payload = next(p for k, p in _typed(happ) if k == CE.REQUESTED)
    assert {"id": "sess_root", "type": "session", "verified": True} in payload["chain"]
    # the leaf session is the primary source selector; the ancestor is proven in the payload
    with box._session() as db:
        selectors = json.loads(db.execute("SELECT event_selectors FROM events WHERE kind=? ORDER BY id LIMIT 1",
                                          (CE.REQUESTED,)).fetchone()[0])
    assert selectors["session_source"] == {"session_id": SESSION}
    assert CE._chain_contains(payload["chain"], "sess_root") is True
    assert CE._chain_contains(payload["chain"], "sess_unrelated") is False
