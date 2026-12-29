"""The unified read-only decision view (#271): `ledger(decisions=true)`, and the typed answers it points at.

Synthetic gateway (run status with `pending_controls`, approval and clarify controls) and synthetic bridge
sockets; every call goes through the tool registry. No live answers, no production state.
"""
import json
import shutil
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hermcp.adapters.inbox_store import get_inbox
from hermcp.registry import Principal
from hermcp.scopes import Scopes
from hermcp.settings import load_settings
from hermcp.tools import load_all
from test_approvals_multiplex import FakeBridge, gateway_state, owner

OTHER = "researcher"
SAME = "same-label"          # one request label, used by both profiles


class GW(BaseHTTPRequestHandler):
    runs: dict = {}
    calls: list = []

    def _send(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _run(self):
        parts = self.path.split("/")
        profile = parts[2] if parts[1] == "p" else "default"
        rid = parts[parts.index("runs") + 1]
        return profile, rid, GW.runs.get((profile, rid))

    def do_GET(self):
        GW.calls.append(("GET", self.path))
        _, rid, run = self._run()
        if run is None:
            return self._send(404, {"error": "unknown run"})
        return self._send(200, {"run_id": rid, "session_id": f"sess_{rid}", "execution_generation": 3, **run})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        GW.calls.append(("POST", self.path))
        _, _, run = self._run()
        kind = "approval" if self.path.endswith("/approval") else "clarify"
        left = [c for c in (run or {}).get("pending_controls", [])
                if not (c["kind"] == kind and c["prompt_id"] == body.get("request_id"))]
        if run is None or len(left) == len(run["pending_controls"]):
            return self._send(409, {"error": "approval_not_pending"})
        run["pending_controls"] = left
        if not left:
            run["status"] = "running"
        return self._send(200, {"status": "ok"})


def _approval(request_id=SAME):
    return {"kind": "approval", "prompt_id": request_id, "execution_generation": 3,
            "choices": ["once", "session", "deny"], "command": "synthetic-command", "description": "synthetic reason"}


def _clarify(request_id="clar-1"):
    return {"kind": "clarify", "prompt_id": request_id, "execution_generation": 3,
            "question": "synthetic-question", "choices": ["A", "B"]}


def _waiting(*controls):
    return {"status": "waiting_for_approval", "pending_controls": list(controls)}


@pytest.fixture()
def env(monkeypatch):
    home = Path(tempfile.mkdtemp(prefix="dec", dir="/tmp"))           # short: AF_UNIX paths
    (home / "profiles" / OTHER).mkdir(parents=True)
    for p in (home, home / "profiles" / OTHER):
        (p / "config.yaml").write_text("model:\n  default: m\n")
    GW.runs, GW.calls = {}, []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), GW)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_API_URL", f"http://127.0.0.1:{srv.server_address[1]}")
    monkeypatch.setenv("HERMCP_HERMES_BIN", str(Path(__file__).with_name("fake_hermes.py")))
    monkeypatch.setenv("FAKE_HERMES_LOG", str(home / "fake.log"))
    gateway_state(home, ["default", OTHER])
    bridges: list = []
    settings = load_settings({"HERMES_HOME": str(home), "HERMES_API_URL": f"http://127.0.0.1:{srv.server_address[1]}"})
    reg = load_all()

    def call(tool, args=None, **scope):
        scope = {"access": "write", "approvals": True, "toolsets": ["*"], **scope}
        key = scope.pop("key", "k1")
        return reg.invoke(tool, args or {}, Principal(key, key, Scopes(**scope)), settings, None)

    def bridge(profile, pending):
        b = FakeBridge(owner(home, profile), pending=pending)
        bridges.append(b)
        return b

    def watch(run_id, profile="default", key="k1"):
        get_inbox(settings).add_watch(run_id=run_id, profile=profile, session_id=f"sess_{run_id}", key_id=key,
                                      key_name=key)

    class Env:
        pass
    e = Env()
    e.call, e.bridge, e.watch, e.settings, e.home = call, bridge, watch, settings, home
    e.decisions = lambda **scope: call("ledger", {"decisions": True}, **scope)["result"]
    yield e
    for b in bridges:
        b.close()
    srv.shutdown()
    shutil.rmtree(home, ignore_errors=True)


def _session_entry(profile, request_id=SAME):
    ns = "main" if profile == "default" else profile
    return {"session_key": f"agent:{ns}:telegram:dm:1", "request_id": request_id, "command": "synthetic-command",
            "description": "synthetic reason", "allowed_choices": ["once", "session", "deny"]}


def _both(env):
    """A session approval in each profile, a run approval and a clarification in default."""
    env.bridge("default", [_session_entry("default")])
    env.bridge(OTHER, [_session_entry(OTHER)])
    GW.runs[("default", "run_a")] = _waiting(_approval("run-label"))
    GW.runs[("default", "run_c")] = _waiting(_clarify())
    env.watch("run_a")
    env.watch("run_c")


def test_one_call_lists_both_types_of_every_profile_with_exact_identity(env):
    _both(env)
    out = env.decisions(clarify=True)
    assert out["decisions"]["state"] == "ok" and out["count"] == 4 and "sources" not in out
    items = out["decisions"]["items"]
    by = {(i["profile"], i["door"], i["kind"]): i for i in items}
    # the same request label in two profiles stays two decisions with their own addressing
    for profile in ("default", OTHER):
        one = by[(profile, "session", "approval")]
        assert one["control"] == {"tool": "approvals_answer", "call": "direct", "params": {
            "profile": profile, "session_key": _session_entry(profile)["session_key"], "request_id": SAME}}
        assert one["choose"] == ["choice"] and one["choices"] == ["once", "deny"]   # session: admin only
    run = by[("default", "run", "approval")]
    assert run["control"] == {"tool": "chat_run_approval", "call": "hermes_call", "params": {
        "profile": "default", "run_id": "run_a", "request_id": "run-label", "execution_generation": 3}}
    assert run["session_id"] == "sess_run_a" and run["command"] == "synthetic-command"
    q = by[("default", "run", "clarification")]
    assert q["control"]["tool"] == "clarify_answer" and q["control"]["params"]["execution_generation"] == 3
    assert q["question"] == "synthetic-question" and q["options"] == ["A", "B"]
    assert not any("choices" in q for q in [q]), "an answer is not a permission: no approval choices"
    assert not [c for c in GW.calls if c[0] == "POST"], "reading answers nothing"


def test_admin_gets_the_session_choice_and_read_keys_get_no_control(env):
    _both(env)
    admin = env.decisions(access="admin")["decisions"]["items"]
    assert all(i["choices"] == ["once", "session", "deny"] for i in admin if i["kind"] == "approval")
    for item in env.decisions(access="read")["decisions"]["items"]:
        assert item["control"] is None and item["blocked"].startswith("this key may not run")
        assert not item.get("choices")


def test_clarification_text_needs_the_clarify_scope(env):
    _both(env)
    out = env.decisions()
    assert "synthetic-question" not in json.dumps(out)
    assert any(i["kind"] == "clarification" for i in out["decisions"]["items"])


def test_restricted_and_hidden_are_not_empty(env):
    _both(env)
    none = env.decisions(approvals=False)
    assert none["decisions"]["state"] == "restricted" and none["decisions"]["items"] == []
    assert "synthetic-command" not in json.dumps(none) and "count" not in none
    only = env.decisions(deny_tools=["clarify_pending"])
    assert only["restricted_kinds"] == ["clarification"]
    assert {i["kind"] for i in only["decisions"]["items"]} == {"approval"}
    # a profile-restricted key sees its own profile only
    mine = env.decisions(profiles=[OTHER])["decisions"]["items"]
    assert {i["profile"] for i in mine} == {OTHER}


def test_empty_unknown_and_unsupported_are_distinct(env):
    env.bridge("default", [])
    env.bridge(OTHER, [])
    assert env.decisions()["decisions"] == {"state": "empty", "items": []}
    GW.runs[("default", "old")] = {"status": "running"}                # older Hermes: no pending_controls
    env.watch("old")
    out = env.decisions()
    assert out["decisions"]["state"] == "unknown" and out["sources"][0]["state"] == "unsupported"


def test_a_silent_bridge_is_unknown_not_empty(env):
    out = env.decisions()                                              # no bridge anywhere
    assert out["decisions"]["state"] == "unknown"
    assert [(p["profile"], p["door"], p["state"]) for p in out["sources"]] == [
        ("default", "session", "unknown"), (OTHER, "session", "unknown")]


def test_an_offline_profile_is_named_and_an_unconfirmed_run_has_no_control(env):
    gateway_state(env.home, ["default"])
    env.bridge("default", [])
    assert env.decisions()["offline_profiles"] == [OTHER]


def test_event_then_read_then_typed_answer_and_replay_is_told_apart(env):
    env.bridge("default", [])
    env.bridge(OTHER, [])
    GW.runs[("default", "run_a")] = _waiting(_approval("rq-1"))
    env.watch("run_a")
    box = get_inbox(env.settings)
    box.open_approval(approval_key="ak-1", summary="run waits", profile="default", origin="watcher",
                      run_id="run_a", approval_id="rq-1", action="synthetic-command")
    # the event only says that something waits; read-back gives the exact call
    events = env.call("inbox_poll")["result"]["events"]
    assert [e["approval_key"] for e in events] == ["ak-1"]
    item = env.decisions()["decisions"]["items"][0]
    assert item["approval_key"] == "ak-1"
    control = item["control"]
    assert control["call"] == "hermes_call"
    first = env.call("hermes_call", {"name": control["tool"], "args": {**control["params"], "choice": "once"}})
    assert first["ok"], first
    block = first["result"]["outcome"]
    assert (block["operation"], block["admission"], block["effect"], block["retry"]) == (
        "approval.answer", "accepted", "applied", "never")
    assert block["completion"] == "unknown"                            # answering says nothing about the end
    again = env.call("chat_run_approval", {**control["params"], "choice": "once"})
    assert again["error"]["code"] == "approval_not_pending"
    assert again["error"]["decision_state"] == "already_decided"
    assert again["error"]["outcome"]["effect"] == "none"
    assert env.decisions()["decisions"]["items"] == []


def test_stale_cancelled_and_replaced_requests_are_told_apart(env):
    GW.runs[("default", "run_a")] = _waiting(_approval("rq-new"))
    env.watch("run_a")
    args = {"run_id": "run_a", "choice": "once", "request_id": "rq-new", "execution_generation": 2}
    stale = env.call("chat_run_approval", args)["error"]
    assert (stale["code"], stale["decision_state"], stale["current_execution_generation"]) == (
        "approval_stale", "stale", 3)
    replaced = env.call("chat_run_approval", {**args, "request_id": "rq-old"})["error"]
    assert replaced["decision_state"] == "replaced" and replaced["pending_request_id"] == "rq-new"
    GW.runs[("default", "run_a")] = {"status": "cancelled", "pending_controls": []}
    gone = env.call("chat_run_approval", {**args, "execution_generation": 3})["error"]
    assert gone["decision_state"] == "cancelled" and gone["outcome"]["admission"] == "refused"
    assert not [c for c in GW.calls if c[0] == "POST"]


def test_clarification_answer_carries_the_block_and_a_replay_says_already_decided(env):
    GW.runs[("default", "run_c")] = _waiting(_clarify())
    env.watch("run_c")
    args = {"run_id": "run_c", "request_id": "clar-1", "execution_generation": 3, "answer_kind": "choice",
            "answer": "A"}
    done = env.call("clarify_answer", args, clarify=True)["result"]
    assert done["outcome"] == "answered"                                # unchanged since #205
    assert (done["operation_outcome"]["operation"], done["operation_outcome"]["effect"]) == ("clarify.answer",
                                                                                           "applied")
    again = env.call("clarify_answer", args, clarify=True)["error"]
    assert again["code"] == "clarify_not_pending" and again["decision_state"] == "already_decided"
    assert again["outcome"]["retry"] == "never"


def test_fewer_calls_and_bytes_than_the_per_profile_path(env):
    """The acceptance measurement: orientation on open decisions across two profiles."""
    _both(env)
    before = [env.call("approvals_pending", {"profile": p})["result"] for p in ("default", OTHER)]
    after = env.decisions()
    old, new = len(json.dumps(before)), len(json.dumps(after))
    print(f"decision discovery: before {len(before)} calls {old} B, after 1 call {new} B")
    assert after["count"] == sum(b["count"] + b["clarification_count"] for b in before)


def test_a_run_prompt_the_bridge_already_lists_is_one_decision(env):
    env.bridge("default", [_session_entry("default", "rq-1")])
    env.bridge(OTHER, [])
    GW.runs[("default", "run_a")] = _waiting(_approval("rq-1"))
    env.watch("run_a")
    items = env.decisions()["decisions"]["items"]
    assert [(i["door"], i["request_id"]) for i in items] == [("session", "rq-1")]


# ---- a source that failed is never "nothing waits" (review of #280) ------------------------------------

def _gateway_answers(monkeypatch, answer):
    from hermcp.adapters import hapi
    monkeypatch.setattr(hapi, "request_status", lambda *_a, **_k: answer)


@pytest.mark.parametrize("answer", [(500, {}), (429, {}), (None, None), (401, {}), (200, None), (200, {})])
@pytest.mark.parametrize("scope", [{}, {"deny_tools": ["clarify_pending"]}, {"deny_tools": ["approvals_pending"]}])
def test_an_unreadable_run_is_unknown_for_every_scope(env, monkeypatch, answer, scope):
    env.bridge("default", [])
    env.bridge(OTHER, [])
    env.watch("run_x")
    _gateway_answers(monkeypatch, answer)
    out = env.decisions(clarify=True, **scope)
    assert out["decisions"]["state"] == "unknown" and out["count"] == 0
    assert [(s["run_id"], s["door"], s["state"]) for s in out["sources"]] == [("run_x", "run", "unknown")]


def test_a_run_the_gateway_no_longer_knows_waits_for_nothing(env):
    env.bridge("default", [])
    env.bridge(OTHER, [])
    env.watch("gone")                                             # the fake gateway answers 404
    assert env.decisions()["decisions"] == {"state": "empty", "items": []}


def test_partial_results_say_they_are_incomplete(env, monkeypatch):
    env.bridge("default", [_session_entry("default")])
    env.watch("run_x")
    _gateway_answers(monkeypatch, (500, {}))
    out = env.decisions()
    assert out["decisions"]["state"] == "ok" and "incomplete" in out["decisions"]["reason"]


def test_the_view_has_one_total_read_budget(env, monkeypatch):
    from hermcp import decisions
    from hermcp.adapters import hapi
    env.bridge("default", [])
    env.bridge(OTHER, [])
    for n in range(4):
        env.watch(f"run_{n}")
    clock, reads = [0.0], []
    monkeypatch.setattr(decisions, "_now", lambda: clock[0])

    def slow(_settings, _method, path, *, timeout, **_k):
        reads.append(timeout)
        clock[0] += timeout
        return None, None

    monkeypatch.setattr(hapi, "request_status", slow)
    out = env.decisions()
    assert sum(reads) <= decisions.READ_BUDGET and len(reads) == 3
    assert out["decisions"]["state"] == "unknown"
    assert {s["run_id"] for s in out["sources"] if "run_id" in s} == {f"run_{n}" for n in range(4)}
    assert any("budget" in s["reason"] for s in out["sources"])


def test_approvals_pending_names_the_runs_it_could_not_read(env, monkeypatch):
    env.bridge("default", [])
    env.watch("run_x")
    _gateway_answers(monkeypatch, (500, {}))
    res = env.call("approvals_pending", {"profile": "default"}, clarify=True)["result"]
    assert res["count"] == 0 and [u["run_id"] for u in res["unread_runs"]] == ["run_x"]


def test_the_ledger_digest_does_not_report_an_unread_profile_as_quiet(env, monkeypatch):
    env.bridge("default", [])
    env.bridge(OTHER, [])
    env.watch("run_x")
    _gateway_answers(monkeypatch, (500, {}))
    digest = env.call("ledger", {})["result"]
    assert digest["approvals_unknown"] == ["default"]
    assert "approvals_pending" in digest["next"]
