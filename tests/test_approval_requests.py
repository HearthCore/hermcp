"""On-demand approval of a refused call, decided on the Ledger page (HERMCP_APPROVAL_REQUESTS)."""
from __future__ import annotations

import json
import re

import pytest
from starlette.testclient import TestClient

from hermcp import webapp_auth
from hermcp.adapters import approval_requests
from hermcp.app import create_app
from hermcp.scopes import Scopes
from hermcp.settings import load_settings

PAGE = "/approvals"        # the approvals page owns its own surface base, not a path under /ledger
ORIGIN = {"origin": "http://testserver"}


@pytest.fixture
def make(home, monkeypatch):
    def _make(**env):
        for k, v in {"HERMCP_LEDGER": "1", "HERMCP_LEDGER_AUTH": "key", "HERMCP_APPROVAL_REQUESTS": "1",
                     "HERMCP_ALLOWED_HOSTS": "testserver", "HERMES_DASHBOARD_BASIC_AUTH_USERNAME": "owner",
                     "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD": "correct horse", **env}.items():
            monkeypatch.setenv(k, v)
        settings = load_settings()
        return Rig(create_app(settings), settings)
    return _make


class Rig:
    def __init__(self, hermcp, settings):
        self.hermcp, self.app, self.ks, self.settings = hermcp, hermcp.app, hermcp.keystore, settings


    def key(self, name="agent", **scopes):
        scopes.setdefault("access", "write")
        rec, token = self.ks.create(name, Scopes(**scopes))
        return rec, token

    def client(self):
        return TestClient(self.app, follow_redirects=False)

    def mcp(self, token, tool, args):
        r = self.client().post("/mcp", headers={"authorization": f"Bearer {token}",
                                                "accept": "application/json, text/event-stream"},
                               json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                     "params": {"name": tool, "arguments": args}})
        return json.loads(r.json()["result"]["content"][0]["text"])


def login(rig, **form):
    c = rig.client()
    r = c.post(PAGE + "/login", data=form, headers=ORIGIN)
    assert r.status_code == 303, r.text
    return c


def owner(rig):
    return login(rig, username="owner", password="correct horse")


def csrf(page: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


def decide(client, request_id, verdict="approve", token=None, origin=ORIGIN):
    token = token if token is not None else csrf(client.get(PAGE).text)
    return client.post(PAGE + "/decide", data={"csrf": token, "id": request_id, "verdict": verdict}, headers=origin)


SET = {"key": "approvals.mode", "value": "off"}


def request(rig, token, args=SET):
    out = rig.mcp(token, "config_set", args)
    assert out["error"]["code"] == "approval_pending", out
    return out["error"]["request_id"]


def mode(rig, token):
    return rig.mcp(token, "config_get", {"key": "approvals.mode"})["result"].get("value")


def test_off_by_default_refuses_as_before_and_serves_no_page(make):
    rig = make(HERMCP_APPROVAL_REQUESTS="")
    _, token = rig.key()
    assert rig.mcp(token, "config_set", SET)["error"]["code"] == "approval_unavailable"
    assert rig.client().get(PAGE).status_code == 404


@pytest.mark.parametrize("env", [{"HERMCP_LEDGER_AUTH": "none"}, {"HERMCP_LEDGER": ""}])
def test_needs_the_ledger_with_key_login(make, env):
    rig = make(**env)
    _, token = rig.key()
    assert rig.mcp(token, "config_set", SET)["error"]["code"] == "approval_unavailable"
    assert rig.client().get(PAGE).status_code == 404


def test_an_approval_lets_exactly_that_call_through_once(make):
    rig = make()
    _, token = rig.key()
    rid = request(rig, token)
    assert request(rig, token) == rid                       # repeating while open does not create a second one
    client = owner(rig)
    page = client.get(PAGE).text
    assert "config_set" in page and "Einmal freigeben" in page
    assert "<b>key</b><pre>approvals.mode</pre>" in page and "<b>value</b><pre>off</pre>" in page
    assert decide(client, rid).status_code == 303
    assert request(rig, token, {**SET, "value": "manual"}) != rid       # other arguments: not covered
    assert rig.mcp(token, "config_set", SET)["ok"]
    assert mode(rig, token) == "off"
    again = rig.mcp(token, "config_set", SET)               # used up
    assert again["error"]["code"] == "approval_pending" and again["error"]["request_id"] != rid
    records = [json.loads(line) for line in rig.hermcp.audit.path.read_text().splitlines()]
    assert any(r["tool"] == "approval_decide" and r["status"] == "approved" for r in records)
    assert any(r.get("detail") == f"approved:{rid}" for r in records)


def test_another_key_cannot_use_the_approval(make):
    rig = make()
    _, token = rig.key()
    _, other = rig.key("other")
    rid = request(rig, token)
    decide(owner(rig), rid)
    assert rig.mcp(other, "config_set", SET)["error"]["code"] == "approval_pending"


def test_a_changed_value_voids_the_approval(make):
    rig = make()
    _, token = rig.key()
    _, admin = rig.key("admin", access="admin")
    rid = request(rig, token)
    client = owner(rig)
    decide(client, rid)
    assert rig.mcp(admin, "config_set", {"key": "approvals.mode", "value": "manual"})["ok"]
    out = rig.mcp(token, "config_set", SET)
    assert out["error"]["code"] == "approval_pending" and out["error"]["request_id"] != rid


@pytest.mark.parametrize("when,attr", [("before", "REQUEST_TTL"), ("after", "GRANT_TTL")])
def test_requests_and_approvals_expire(make, monkeypatch, when, attr):
    rig = make()
    _, token = rig.key()
    client = owner(rig)
    if when == "before":
        monkeypatch.setattr(approval_requests, attr, -1)
        rid = request(rig, token)
        assert decide(client, rid, token=csrf(client.get(PAGE).text)).status_code == 409
    else:
        rid = request(rig, token)
        monkeypatch.setattr(approval_requests, attr, -1)
        assert decide(client, rid).status_code == 303
        assert request(rig, token) != rid


def test_after_deny_the_same_call_does_not_ask_again(make):
    rig = make()
    _, token = rig.key()
    rid = request(rig, token)
    assert decide(owner(rig), rid, "deny").status_code == 303
    assert rig.mcp(token, "config_set", SET)["error"]["code"] == "approval_denied"


def test_open_requests_are_limited_per_key(make):
    rig = make()
    _, token = rig.key()
    for value in ("a", "b", "c"):
        request(rig, token, {**SET, "value": value})
    assert rig.mcp(token, "config_set", {**SET, "value": "d"})["error"]["code"] == "approval_limit"


def test_dry_run_and_sign_in_settings_create_no_request(make):
    rig = make()
    _, token = rig.key()
    assert rig.mcp(token, "config_set", {**SET, "dry_run": True})["error"]["code"] == "approval_required"
    out = rig.mcp(token, "config_set", {"key": "dashboard.basic_auth.username", "value": "me"})
    assert out["error"]["code"] == "approval_unavailable"
    assert "Keine offenen Anfragen" in owner(rig).get(PAGE).text


def test_a_secret_value_is_never_on_the_card(make):
    rig = make()
    _, token = rig.key(secrets_write=True)
    out = rig.mcp(token, "secret_set", {"name": "OPENAI_BASE_URL", "value": "https://s3cr3t.example"})
    assert out["error"]["code"] == "approval_pending"
    page = owner(rig).get(PAGE).text
    assert "OPENAI_BASE_URL" in page and "s3cr3t" not in page


def test_markup_in_arguments_is_escaped(make):
    rig = make()
    _, token = rig.key()
    request(rig, token, {**SET, "value": "<script>x</script>\u202e"})
    page = owner(rig).get(PAGE).text
    assert "<script>x" not in page and "\u202e" not in page


def test_mcp_credentials_never_decide(make):
    rig = make()
    rec, token = rig.key(decide_requests=True)
    rid = request(rig, token)
    c = rig.client()
    bearer = {**ORIGIN, "authorization": f"Bearer {token}"}
    for extra in ({}, {"hermcp_ledger": token}):
        c.cookies.update(extra)
        r = c.post(PAGE + "/decide", data={"csrf": "x", "id": rid, "verdict": "approve"}, headers=bearer,
                   params={"key": token})
        assert r.status_code == 303                          # just back to the login page
    assert "Einmal freigeben" not in c.get(PAGE, headers=bearer).text
    assert request(rig, token) == rid


def test_a_key_login_decides_only_with_the_switch_and_within_its_scope(make):
    rig = make()
    _, token = rig.key()
    rid = request(rig, token)
    plain = login(rig, key=token)
    page = plain.get(PAGE).text
    assert "config_set" in page and "Einmal freigeben" not in page
    assert decide(plain, rid).status_code == 403
    _, unrelated = rig.key("unrelated")
    assert "approvals.mode" not in login(rig, key=unrelated).get(PAGE).text
    _, narrow = rig.key("narrow", decide_requests=True, toolsets=["kanban"])
    assert decide(login(rig, key=narrow), rid).status_code == 403
    _, reader = rig.key("reader", access="read", decide_requests=True)
    assert decide(login(rig, key=reader), rid).status_code == 403
    _, decider = rig.key("decider", decide_requests=True)
    assert decide(login(rig, key=decider), rid).status_code == 303
    assert rig.mcp(token, "config_set", SET)["ok"]


def test_a_disabled_key_loses_its_session(make):
    rig = make()
    _, token = rig.key()
    rid = request(rig, token)
    rec, decider = rig.key("decider", decide_requests=True)
    client = login(rig, key=decider)
    form = csrf(client.get(PAGE).text)
    rig.ks.revoke(rec.id)
    assert decide(client, rid, token=form).status_code == 303
    assert request(rig, token) == rid


def test_rotating_a_key_ends_its_session(make):
    rig = make()
    _, token = rig.key()
    rid = request(rig, token)
    rec, decider = rig.key("decider", decide_requests=True)
    client = login(rig, key=decider)
    form = csrf(client.get(PAGE).text)
    rig.ks.rotate(rec.id)
    assert decide(client, rid, token=form).status_code == 303
    assert request(rig, token) == rid


def test_a_new_password_ends_the_session(make, monkeypatch):
    rig = make()
    _, token = rig.key()
    rid = request(rig, token)
    client = owner(rig)
    form = csrf(client.get(PAGE).text)
    monkeypatch.setenv("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD", "something else")
    assert decide(client, rid, token=form).status_code == 303
    assert request(rig, token) == rid


def test_foreign_origin_wrong_token_and_wrong_password_are_refused(make):
    rig = make()
    _, token = rig.key()
    rid = request(rig, token)
    client = owner(rig)
    assert decide(client, rid, token="nope").status_code == 403
    for origin in ({}, {"origin": "https://evil.example"}, {"origin": "null"}):
        assert decide(client, rid, origin=origin).status_code == 403
    bad = rig.client().post(PAGE + "/login", data={"username": "owner", "password": "wrong"}, headers=ORIGIN)
    assert bad.status_code == 401 and "set-cookie" not in bad.headers
    assert request(rig, token) == rid


def test_no_webapp_password_configured_means_no_webapp_login(make, monkeypatch):
    rig = make()
    monkeypatch.delenv("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD")
    monkeypatch.delenv("HERMES_DASHBOARD_BASIC_AUTH_USERNAME")
    assert webapp_auth.current() is None
    r = rig.client().post(PAGE + "/login", data={"username": "owner", "password": "correct horse"}, headers=ORIGIN)
    assert r.status_code == 401


def test_the_cli_grants_and_removes_the_switch(make, capsys):
    from hermcp import cli

    rig = make()
    assert cli.main(["keys", "create", "--name", "mine", "--access", "write", "--decide-requests"]) == 0
    rig.ks._load()
    assert rig.ks.get("mine").scopes.decide_requests
    assert cli.main(["keys", "scopes", "mine", "--no-decide-requests"]) == 0
    rig.ks._load()
    assert not rig.ks.get("mine").scopes.decide_requests
    assert "decide_requests" not in rig.ks.get("mine").scopes.to_dict()


def test_a_restart_keeps_requests_and_approvals_and_never_reuses_one(make):
    rig = make()
    _, token = rig.key(secrets_write=True)
    rid = request(rig, token)
    rig.mcp(token, "secret_set", {"name": "OPENAI_BASE_URL", "value": "https://s3cr3t.example"})
    path = rig.hermcp.approvals.path
    assert "s3cr3t" not in path.read_text() and path.stat().st_mode & 0o777 == 0o600

    again = make()                                           # a new process over the same data dir
    assert request(again, token) == rid
    decide(owner(again), rid)
    third = make()
    assert third.mcp(token, "config_set", SET)["ok"]
    fourth = make()
    assert fourth.hermcp.approvals.decide(rid, True, "test") is None
    assert request(fourth, token, {**SET, "value": "manual"}) != rid


def test_an_unreadable_request_file_starts_empty(make):
    rig = make()
    rig.hermcp.approvals.path.parent.mkdir(parents=True, exist_ok=True)
    rig.hermcp.approvals.path.write_text("not json")
    again = make()
    assert again.hermcp.approvals.pending() == []
