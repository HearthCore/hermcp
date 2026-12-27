"""Regression tests for access, lockout and load limits (ledger, OAuth token store, ops, batches)."""
from __future__ import annotations

import asyncio
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from hermcp import config_policy
from hermcp import ledger_detail as LD
from hermcp.adapters import mcp_events
from hermcp import oauth
from hermcp.adapters.mcp_events_service import EventsService
from hermcp.app import create_app
from hermcp.keys import KeyStore
from hermcp.registry import Principal, ToolError
from hermcp.scopes import Scopes
from hermcp.settings import load_settings
from hermcp.tools import ops
from hermcp.tests.test_ledger_detail import CONFIG, FakeRegistry, make_principal, make_settings
from hermcp.tests.test_oauth_flow import (CLAUDE_CB, _auth_code_grant, _consent, _mcp_status, _register, _token,  # noqa: F401
                                           env)


class _Watches:
    def session_watches(self, profile, session_id):
        return [{"run_id": "run_secret_1", "last_status": "completed", "started_at": 1.0, "activity": "x"}]

    def open_approvals(self, profiles):
        return []


def test_session_view_without_the_inbox_toolset_names_no_run(monkeypatch):
    monkeypatch.setattr(LD, "get_inbox", lambda s: _Watches())
    d = LD.build_session(FakeRegistry(), make_principal(toolsets=["sessions"]), make_settings(), CONFIG, "local-aaaa")
    assert d["ok"] and d["runs"] == [] and "run_secret_1" not in str(d)
    d = LD.build_session(FakeRegistry(), make_principal(toolsets=["sessions", "inbox"]), make_settings(), CONFIG,
                         "local-aaaa")
    assert [r["run_id"] for r in d["runs"]] == ["run_secret_1"]


def _provider(home):
    s = load_settings({"HERMES_HOME": str(home), "HERMCP_PUBLIC_URL": "https://hermcp.test/mcp"})
    keys = KeyStore(s.data / "keys.json")
    return oauth.HermcpOAuthProvider(s, keys), keys


def test_a_revocation_from_another_process_is_not_overwritten(home):
    server, keys = _provider(home)
    cli, _ = _provider(home)
    rec, _key = keys.create("c", Scopes(access="read", toolsets=["status"]))
    db = server._load()
    tok = server._mint(db, "cid", rec.id, rec.hash[:16], None)
    server._save(db)
    refresh = asyncio.run(server.load_refresh_token(None, tok.refresh_token))

    real_save, other = server._save, []

    def save_while_the_cli_revokes(data):
        t = threading.Thread(target=cli.revoke_all)
        other.append(t)
        t.start()
        t.join(0.5)          # without a shared lock it finishes here and is then overwritten
        real_save(data)

    server._save = save_while_the_cli_revokes

    class Client:
        client_id = "cid"

    asyncio.run(server.exchange_refresh_token(Client(), refresh, []))
    other[0].join(5)
    assert cli.stats() == {"access": 0, "refresh": 0}


# -- ops: unit list ------------------------------------------------------------------------------
def _ops_ctx(units=(), access="admin"):
    s = load_settings({"HERMCP_OPS_UNITS": ",".join(units)})
    return SimpleNamespace(settings=s, dry_run=True, principal=Principal("k", "k", Scopes(access=access)),
                           plan=lambda msg, **kw: {"plan": msg, **kw})


@pytest.mark.parametrize("unit", ["ssh.service", "hermes-gatewayx", "nginx"])
def test_ops_tools_refuse_a_unit_the_owner_did_not_list(unit, monkeypatch):
    monkeypatch.setattr(ops.subprocess, "run", lambda *a, **k: pytest.fail("must not run"))
    for call in (lambda c: ops.ops_gateway_logs(c, unit=unit), lambda c: ops.gateway_restart(c, unit=unit)):
        with pytest.raises(ToolError) as e:
            call(_ops_ctx())
        assert e.value.code == "unit_not_allowed" and "HERMCP_OPS_UNITS" in str(e.value)


@pytest.mark.parametrize("unit,listed", [("hermes-gateway.service", ()), ("hermes-gateway-developer", ()),
                                         ("nginx", ("nginx.service",)), ("nginx.service", ("nginx",))])
def test_ops_tools_serve_the_gateway_and_listed_units(unit, listed, monkeypatch):
    monkeypatch.setattr(ops.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, "line", ""))
    assert ops.ops_gateway_logs(_ops_ctx(listed), unit=unit)["log"] == "line"


# -- failed-auth throttle ------------------------------------------------------------------------
def test_wrong_tokens_do_not_lock_out_a_valid_key(happ):
    _, key = happ.keystore.create("ok", Scopes(access="read", toolsets=["status"]))
    c = TestClient(happ.app)
    body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    bad = [c.post("/mcp", json=body, headers={"Authorization": "Bearer hmcp_bad_bad"}).status_code
           for _ in range(happ.settings.auth_fail_limit + 2)]
    assert bad[0] == 401 and bad[-1] == 429
    assert c.post("/mcp", json=body, headers={"Authorization": f"Bearer {key}"}).status_code == 200


# -- batches -------------------------------------------------------------------------------------
def test_a_batch_over_the_limit_is_refused(happ):
    _, key = happ.keystore.create("ok", Scopes(access="read", toolsets=["status"]))
    c, head = TestClient(happ.app), {"Authorization": f"Bearer {key}"}

    def batch(n):
        return [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(n)]

    assert len(c.post("/mcp", json=batch(20), headers=head).json()) == 20
    r = c.post("/mcp", json=batch(21), headers=head)
    assert r.status_code == 400 and "HERMCP_MAX_BATCH" in r.json()["error"]["message"]


def test_every_call_in_a_batch_counts_against_the_budget(home):
    app = create_app(load_settings({"HERMES_HOME": str(home), "HERMCP_ALLOWED_HOSTS": "testserver",
                                    "HERMCP_RATE_PER_MIN": "100", "HERMCP_RATE_READ_PER_MIN": "3"}))
    _, key = app.keystore.create("ok", Scopes(access="read", toolsets=["status"]))
    out = TestClient(app.app).post("/mcp", json=[{"jsonrpc": "2.0", "id": i, "method": "tools/list"}
                                                 for i in range(5)],
                                   headers={"Authorization": f"Bearer {key}"}).json()
    assert [("result" in o) for o in out] == [True, True, True, False, False]
    assert out[-1]["error"]["code"] == -32000


# -- ledger host check ---------------------------------------------------------------------------
@pytest.mark.parametrize("host,status", [("127.0.0.1:9230", 200), ("localhost", 200), ("192.168.1.5:9230", 200),
                                         ("[::1]:9230", 200), ("ledger.example", 200), ("evil.example", 403),
                                         ("8.8.8.8", 403)])
def test_ledger_without_login_answers_only_local_and_configured_hosts(home, host, status):
    app = create_app(load_settings({"HERMES_HOME": str(home), "HERMCP_LEDGER": "1", "HERMCP_LEDGER_AUTH": "none",
                                    "HERMCP_ALLOWED_HOSTS": "ledger.example"}))
    c = TestClient(app.app, client=("127.0.0.1", 5000))
    assert c.get("/ledger", headers={"Host": host}).status_code == status


# -- powerful toolsets ---------------------------------------------------------------------------
@pytest.mark.parametrize("names", [["terminal"], ["web", "code_execution"], ["server:tool"], ["new_plugin"]])
def test_a_write_key_cannot_enable_a_powerful_toolset(names):
    with pytest.raises(ToolError) as e:
        config_policy.authorize_tools_enable(_ops_ctx(access="write"), names)
    assert e.value.code == "approval_unavailable"
    config_policy.authorize_tools_enable(_ops_ctx(), names)


def test_a_write_key_enables_harmless_toolsets_and_disables_any(happ, cli_log):
    _, key = happ.keystore.create("w", Scopes(access="write", toolsets=["tools"]))
    c = TestClient(happ.app)

    def call(name, names):
        r = c.post("/mcp", headers={"Authorization": f"Bearer {key}"}, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "hermes_call", "arguments": {"name": name, "args": {"names": names}}}})
        return r.text

    assert "approval_unavailable" not in call("tools_enable", ["web"])
    assert "approval_unavailable" not in call("tools_disable", ["terminal"])
    assert "approval_unavailable" in call("tools_enable", ["terminal"])
    assert not any("enable" in c_ and "terminal" in c_ for c_ in map(str, cli_log()) if "disable" not in c_)


# -- OAuth ---------------------------------------------------------------------------------------
def test_oauth_bodies_and_request_rates_are_limited(env):  # noqa: F811
    c, *_ = env
    for path in ("/token", "/revoke", "/authorize/consent", "/authorize/oidc/start"):
        r = c.post(path, content=b"a=" + b"x" * oauth.MAX_FORM_BODY,
                   headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert r.status_code == 413, path
    codes = [c.post("/register", json={}).status_code for _ in range(oauth.REGISTER_PER_MIN + 1)]
    assert codes[-1] == 429 and 429 not in codes[:-1]
    codes = [c.get("/authorize").status_code for _ in range(oauth.AUTHORIZE_PER_MIN + 1)]
    assert codes[-1] == 429 and 429 not in codes[:-1]


def test_unused_registrations_expire_and_used_ones_stay(env, monkeypatch):  # noqa: F811
    c, app, *_ = env
    used, unused = _register(c)["client_id"], _register(c)["client_id"]
    _consent(c, app, used)
    later = time.time() + oauth.DCR_UNUSED_TTL + 1
    monkeypatch.setattr(oauth.time, "time", lambda: later)
    new = _register(c)["client_id"]
    assert set(oauth._load_dcr(app.settings.data)) == {used, new} and unused != new


def test_a_full_store_makes_room_from_old_unused_registrations(env, monkeypatch):  # noqa: F811
    c, app, *_ = env
    monkeypatch.setattr(oauth, "MAX_DCR_CLIENTS", 2)
    first, second = _register(c)["client_id"], _register(c)["client_id"]
    assert c.post("/register", json={"redirect_uris": [CLAUDE_CB]}).status_code == 503
    later = time.time() + oauth.PENDING_TTL + 1
    monkeypatch.setattr(oauth.time, "time", lambda: later)
    third = _register(c)["client_id"]
    assert set(oauth._load_dcr(app.settings.data)) == {second, third} and first != third


@pytest.mark.parametrize("delay,alive", [(1, True), (oauth.REUSE_GRACE + 1, False)])
def test_a_reused_refresh_token_ends_the_login_after_the_retry_window(env, monkeypatch, delay, alive):  # noqa: F811
    c, app, cid, secret = env
    first = _auth_code_grant(c, app, cid, secret)[0].json()
    refresh = {"grant_type": "refresh_token", "client_id": cid, "client_secret": secret}
    second = _token(c, **refresh, refresh_token=first["refresh_token"]).json()
    later = time.time() + delay
    monkeypatch.setattr(oauth.time, "time", lambda: later)
    assert _token(c, **refresh, refresh_token=first["refresh_token"]).status_code == 400
    assert (_mcp_status(c, second["access_token"]) == 200) is alive
    assert (_token(c, **refresh, refresh_token=second["refresh_token"]).status_code == 200) is alive


# -- events --------------------------------------------------------------------------------------
@pytest.mark.parametrize("params", [[], {"selector": {"kind": "run", "keys": 5}, "eventTypes": []},
                                    {"name": mcp_events.RUN_SETTLED}, {"name": ["x"], "arguments": {}},
                                    {"selector": {"kind": "run", "keys": {}}, "eventTypes": [{}]}])
def test_wrongly_typed_event_parameters_are_invalid_not_internal(params):
    with pytest.raises((ValueError, PermissionError)):
        EventsService._selection(SimpleNamespace(scopes=Scopes(access="write")), params)
