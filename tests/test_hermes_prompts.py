"""Hermes' own approvals and clarify questions on the Ledger page."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hermcp import bridge
from hermcp.adapters.inbox_store import get_inbox
from test_approval_requests import ORIGIN, PAGE, csrf, login, make, owner  # noqa: F401 - `make` is a fixture

APPROVAL = {"kind": "approval", "prompt_id": "ap-1", "execution_generation": 3, "command": "rm -rf <build>",
            "description": "recursive delete", "choices": ["once", "session", "always", "deny"]}
CLARIFY = {"kind": "clarify", "prompt_id": "cl-1", "execution_generation": 3, "question": "Which target?",
           "choices": ["staging", "prod"], "multi_select": False}


class Gateway(BaseHTTPRequestHandler):
    controls: list = []
    posts: list = []

    def log_message(self, *args):
        pass

    def _send(self, body, code=200):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        waiting = any(c["kind"] == "approval" for c in Gateway.controls)          # as Hermes reports it
        self._send({"run_id": "run_1", "status": "waiting_for_approval" if waiting else "running",
                    "execution_generation": 3,
                    "pending_controls": Gateway.controls})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Gateway.posts.append((self.path, body))
        Gateway.controls = [c for c in Gateway.controls if c["prompt_id"] != body["request_id"]]
        self._send({"status": "resolved"})


@pytest.fixture
def rig(make, monkeypatch):  # noqa: F811
    Gateway.controls, Gateway.posts = [dict(APPROVAL), dict(CLARIFY)], []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("HERMES_API_URL", f"http://127.0.0.1:{srv.server_port}")
    r = make()
    get_inbox(r.settings).add_watch(run_id="run_1", profile="default", session_id="s1", key_id="k", key_name="agent")
    yield r
    srv.shutdown()


def refs(page: str) -> list[str]:
    import re
    return re.findall(r'name="ref" value="([0-9a-f]+)"', page)


def answer(client, ref, **fields):
    token = csrf(client.get(PAGE).text)
    return client.post(PAGE + "/answer", data={"csrf": token, "ref": ref, **fields}, headers=ORIGIN)


def test_the_owner_answers_an_approval_and_a_question(rig):
    client = owner(rig)
    page = client.get(PAGE).text
    assert "rm -rf &lt;build&gt;" in page and "Which target?" in page and "Für diese Sitzung" in page
    assert 'value="always"' not in page and 'http-equiv="refresh"' not in page
    approval, question = refs(page)
    assert answer(client, approval, choice="always").status_code == 400
    assert answer(client, approval, choice="once").status_code == 303
    assert answer(client, question, pick="1").status_code == 303
    assert Gateway.posts == [
        ("/v1/runs/run_1/approval", {"request_id": "ap-1", "execution_generation": 3, "choice": "once"}),
        ("/v1/runs/run_1/clarify", {"request_id": "cl-1", "execution_generation": 3, "answer": "prod"})]
    assert answer(client, approval, choice="once").status_code == 409
    audit = [json.loads(line) for line in rig.hermcp.audit.path.read_text().splitlines()]
    assert sum(r["tool"] == "hermes_prompt_answer" for r in audit) == 2
    assert "prod" not in rig.hermcp.audit.path.read_text()


@pytest.mark.parametrize("multi,fields,sent", [
    (False, {"pick": "0", "text": "a third one"}, "a third one"),
    (False, {"skip": "1", "pick": "0"}, ""),
    (True, {"pick0": "0", "pick1": "1", "text": "qa"}, '["staging", "prod", "qa"]'),
])
def test_answer_shapes(rig, multi, fields, sent):
    Gateway.controls = [{**CLARIFY, "multi_select": multi}]
    client = owner(rig)
    assert answer(client, refs(client.get(PAGE).text)[0], **fields).status_code == 303
    assert Gateway.posts[0][1]["answer"] == sent


def test_an_empty_answer_is_refused(rig):
    Gateway.controls = [dict(CLARIFY)]
    client = owner(rig)
    ref = refs(client.get(PAGE).text)[0]
    for fields in ({}, {"pick": "7"}):
        assert answer(client, ref, **fields).status_code == 400
    assert not Gateway.posts


def test_key_logins_need_the_approvals_scope_and_the_switch(rig):
    client = owner(rig)
    approval = refs(client.get(PAGE).text)[0]
    _, blind = rig.key("blind", decide_requests=True)
    assert "Which target?" not in login(rig, key=blind).get(PAGE).text
    # An approvals key without the `clarify` scope may act on approvals but must NOT read a
    # clarification's question text — "an answer is not permission" (#205, review of #231).
    _, looker = rig.key("looker", approvals=True)
    seen = login(rig, key=looker)
    assert "Which target?" not in seen.get(PAGE).text
    # With the explicit clarify scope the text becomes visible, and answering still needs the switch.
    _, reader = rig.key("reader", approvals=True, clarify=True)
    reads = login(rig, key=reader)
    assert "Which target?" in reads.get(PAGE).text and not refs(reads.get(PAGE).text)
    assert reads.post(PAGE + "/answer", data={"csrf": "x", "ref": approval, "choice": "once"},
                      headers=ORIGIN).status_code == 403
    _, other = rig.key("other", approvals=True, decide_requests=True, profiles=["researcher"])
    assert "Which target?" not in login(rig, key=other).get(PAGE).text
    _, decider = rig.key("decider", approvals=True, decide_requests=True)
    client = login(rig, key=decider)
    page = client.get(PAGE).text
    assert 'value="session"' not in page
    assert answer(client, approval, choice="session").status_code == 400
    assert answer(client, approval, choice="deny").status_code == 303
    assert Gateway.posts[0][1]["choice"] == "deny"


def test_session_approvals_come_from_the_bridge(rig, monkeypatch):
    Gateway.controls = []
    entry = {"session_key": "agent:main:telegram:dm:42", "request_id": "tg-1", "command": "systemctl stop x",
             "description": "stops a service", "allowed_choices": ["once", "deny"]}
    calls = []

    def call(path, req, timeout=5.0):
        calls.append(req)
        return {"ok": True, "pending": [entry]} if req["op"] == "list" else {"ok": True, "resolved": 1}

    from hermcp.settings import hermes_home
    path = bridge.socket_path(hermes_home())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    monkeypatch.setattr(bridge, "call", call)
    client = owner(rig)
    page = client.get(PAGE).text
    assert "systemctl stop x" in page
    assert answer(client, refs(page)[0], choice="once").status_code == 303
    assert [c for c in calls if c["op"] == "answer"] == [
        {"op": "answer", "session_key": entry["session_key"], "request_id": "tg-1", "choice": "once",
         "reason": None, "key_id": "ledger"}]


def test_an_unreachable_gateway_is_said_on_the_page(make, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HERMES_API_URL", "http://127.0.0.1:1")
    r = make()
    get_inbox(r.settings).add_watch(run_id="run_1", profile="default", session_id="s1", key_id="k", key_name="agent")
    assert "nicht vollständig abgefragt" in owner(r).get(PAGE).text


# -- answering a clarification needs its own grants (#231 review, round 2) ------------------
# Real HTTP through the page, against the fake gateway above. `Gateway.posts` is recorded by the
# server itself, so "the gateway was never called" is observed, not inferred from a unit return.

def _clarify_ref(client) -> str:
    """The ref of the clarify card visible on the page."""
    body = client.get(PAGE).text
    assert "Which target?" in body, "the clarify card should be listed for this key"
    page = client.get(PAGE).text
    return refs(page)[-1]


def test_answering_a_clarification_needs_the_clarify_scope_over_real_http(rig):
    """approvals + decide_requests, but no `clarify` scope: POSTing an answer is refused."""
    owner(rig)
    _, key = rig.key("no-clarify", approvals=True, decide_requests=True)
    client = login(rig, key=key)
    assert "Which target?" not in client.get(PAGE).text, "without clarify the text must stay hidden"
    Gateway.posts.clear()
    Gateway.controls = [dict(CLARIFY)]

    out = answer(client, refs(owner(rig).get(PAGE).text)[-1], pick="0")
    assert out.status_code == 403, "a key that cannot read the question must not answer it"
    assert Gateway.posts == [], f"the gateway was called: {Gateway.posts}"


def test_answering_a_clarification_needs_the_clarify_answer_tool_permission(rig):
    """Clarify scope present, but `deny_tools` covers `clarify_answer`: also refused."""
    asker = owner(rig)
    _, key = rig.key("denied-answer", approvals=True, decide_requests=True, clarify=True,
                     deny_tools=["clarify_answer"])
    client = login(rig, key=key)
    assert "Which target?" in client.get(PAGE).text, "the text is readable with the clarify scope"
    Gateway.posts.clear()
    Gateway.controls = [dict(CLARIFY)]

    out = answer(client, refs(asker.get(PAGE).text)[-1], pick="0")
    assert out.status_code == 403, "a denied clarify_answer tool must refuse the answer"
    assert Gateway.posts == [], f"the gateway was called: {Gateway.posts}"


def test_answering_a_clarification_goes_through_once_when_permitted(rig):
    """clarify scope + clarify_answer permitted + inside the profile bounds: exactly one call."""
    asker = owner(rig)
    _, key = rig.key("may-answer", approvals=True, decide_requests=True, clarify=True)
    client = login(rig, key=key)
    assert "Which target?" in client.get(PAGE).text
    Gateway.posts.clear()
    Gateway.controls = [dict(CLARIFY)]

    out = answer(client, refs(asker.get(PAGE).text)[-1], pick="0")
    assert out.status_code in (200, 303), out.text[:300]
    assert len(Gateway.posts) == 1, f"expected exactly one gateway call, saw {Gateway.posts}"
    assert "cl-1" in json.dumps(Gateway.posts[0][1])
