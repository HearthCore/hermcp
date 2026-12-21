"""HTTP regression coverage for browser binding and the existing downstream OAuth flow."""
import base64
import hashlib
import re
import secrets
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

from hermcp import oauth, oidc_adapter
from hermcp.app import create_app
from hermcp.keys import KeyStore
from hermcp.scopes import Scopes
from hermcp.settings import load_settings

ORIGIN = "https://hermcp.test"
RESOURCE = ORIGIN + "/mcp"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
ISSUER = "https://idp.test"
SUBJECT = "oidc-user"
MCP_INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "t", "version": "0"}}}


@pytest.fixture
def env(home, monkeypatch):
    s = load_settings({"HERMES_HOME": str(home), "HERMCP_PUBLIC_URL": RESOURCE,
                       "HERMCP_ALLOWED_HOSTS": "hermcp.test", "HERMCP_OAUTH_DCR": "1",
                       "HERMCP_OIDC_ENABLED": "0"})
    s.oidc_enabled = True
    rec, key = KeyStore(s.data / "keys.json").create(
        "oidc-read", Scopes(access="read", toolsets=["status"]))
    s.oidc_identities = {(ISSUER, SUBJECT): rec.id}
    monkeypatch.setattr(oidc_adapter, "configured", lambda: True)

    def start(callback):
        assert callback == ORIGIN + "/authorize/oidc/auth/callback"
        state = secrets.token_urlsafe(24)
        return oidc_adapter.LoginTransaction(
            ISSUER + "/authorize?state=" + state, state, "upstream-verifier",
            "upstream-nonce", callback, ISSUER, "idp-client")

    def complete(code, transaction):
        if code != "upstream-code":
            raise oidc_adapter.OIDCError("OIDC authentication failed")
        assert transaction.code_verifier == "upstream-verifier"
        return oidc_adapter.VerifiedIdentity(ISSUER, SUBJECT, time.time() + 60)

    monkeypatch.setattr(oidc_adapter, "begin_login", start)
    monkeypatch.setattr(oidc_adapter, "complete_login", complete)
    oauth.init_client(s.data)
    app = create_app(s)
    c = TestClient(app.app, base_url=ORIGIN, follow_redirects=False)
    cid = c.post("/register", json={"redirect_uris": [REDIRECT],
                    "token_endpoint_auth_method": "none"}).json()["client_id"]
    return c, app, s, cid, rec, key


def _begin(env):
    c, _, _, cid, *_ = env
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    r = c.get("/authorize", params={"client_id": cid, "redirect_uri": REDIRECT,
             "response_type": "code", "code_challenge": challenge, "code_challenge_method": "S256",
             "state": "downstream-state", "resource": RESOURCE})
    assert r.status_code == 302, r.text
    consent_url = r.headers["location"]
    assert "Sign in with OIDC" in c.get(consent_url).text
    rid = parse_qs(urlsplit(consent_url).query)["rid"][0]
    start = c.post("/authorize/oidc/start", data={"rid": rid})
    assert start.status_code == 303, start.text
    assert "HttpOnly" in start.headers["set-cookie"]
    assert "Secure" in start.headers["set-cookie"]
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    assert state != "downstream-state"
    return rid, state, verifier


def _callback(c, state, code="upstream-code"):
    return c.get("/authorize/oidc/auth/callback", params={"state": state, "code": code})


def _nonce(response):
    assert response.status_code == 200, response.text
    assert "oidc-read" in response.text
    return re.search(r'name="consent" value="([^"]+)"', response.text).group(1)


def _consent(c, nonce, decision="allow"):
    return c.post("/authorize/oidc/consent", data={"consent": nonce, "decision": decision})


def test_oidc_full_downstream_flow(env):
    c, _, _, cid, *_ = env
    _, state, verifier = _begin(env)
    r = _callback(c, state)
    nonce = _nonce(r)
    assert "location" not in r.headers
    assert _callback(c, state).status_code == 400
    r = _consent(c, nonce)
    assert r.status_code == 302
    assert r.headers["location"].startswith(REDIRECT + "?")
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert q["state"] == ["downstream-state"]
    assert _consent(c, nonce).status_code == 400
    token = c.post("/token", data={"grant_type": "authorization_code", "code": q["code"][0],
                   "code_verifier": verifier, "redirect_uri": REDIRECT, "client_id": cid,
                   "resource": RESOURCE})
    assert token.status_code == 200, token.text
    access = token.json()["access_token"]
    assert c.post("/mcp", json=MCP_INIT, headers={
        "Accept": "application/json, text/event-stream", "Authorization": f"Bearer {access}"}).status_code == 200


def test_oidc_consent_csp_allows_only_validated_client_origin(env):
    c, *_ = env
    _, state, _ = _begin(env)
    response = _callback(c, state)
    nonce = _nonce(response)
    csp = response.headers["content-security-policy"]
    assert "form-action 'self' https://claude.ai" in csp
    assert "https://evil.example" not in csp
    assert csp.startswith("default-src 'none';")
    assert csp.endswith("frame-ancestors 'none'")
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    redirect = _consent(c, nonce)
    assert redirect.status_code == 302
    params = parse_qs(urlsplit(redirect.headers["location"]).query)
    assert params["state"] == ["downstream-state"]
    assert _consent(c, nonce).status_code == 400


def test_consent_csp_origin_validation_rejects_malformed_values():
    from hermcp.oidc_flow import _consent_headers

    for uri in ("", " https://example.test/cb", "https://user@example.test/cb",
                "https://example.test:bad/cb", "http://attacker.example/cb",
                "https://example.test/cb#fragment", "https://example.test/\r\nX: y"):
        assert _consent_headers(uri) is None
    assert "http://127.0.0.1:53682" in _consent_headers("http://127.0.0.1:53682/callback")[
        "Content-Security-Policy"]
    for uri in ("https://*.example.test/cb", "https://bad;script-src.example/cb",
                "https://bad_host.example/cb", "https://bad-.example/cb"):
        assert _consent_headers(uri) is None


def test_wrong_browser_cannot_callback_or_consent(env):
    c, app, *_ = env
    _, state, _ = _begin(env)
    other = TestClient(app.app, base_url=ORIGIN, follow_redirects=False)
    assert _callback(other, state).status_code == 400
    nonce = _nonce(_callback(c, state))
    assert _consent(other, nonce).status_code == 400
    assert _consent(c, nonce).status_code == 302


def test_deny_and_replay(env):
    c, *_ = env
    _, state, _ = _begin(env)
    nonce = _nonce(_callback(c, state))
    assert _consent(c, nonce, "deny").status_code == 403
    assert _consent(c, nonce).status_code == 400


@pytest.mark.parametrize("mapping", ["missing", "alias", "other-subject"])
def test_mapping_must_match_exact_identity_and_key_id(env, mapping):
    c, _, s, _, rec, _ = env
    _, state, _ = _begin(env)
    s.oidc_identities = {
        "missing": {}, "alias": {(ISSUER, SUBJECT): rec.name},
        "other-subject": {(ISSUER, "different"): rec.id},
    }[mapping]
    assert _callback(c, state).status_code == 403


def test_mapping_removed_after_callback(env):
    c, _, s, *_ = env
    _, state, _ = _begin(env)
    nonce = _nonce(_callback(c, state))
    s.oidc_identities = {}
    assert _consent(c, nonce).status_code == 403


def test_upstream_error_consumes_bound_state(env):
    c, *_ = env
    _, state, _ = _begin(env)
    assert _callback(c, state, "invalid-code").status_code == 403
    assert _callback(c, state).status_code == 400


def test_key_paste_wins_single_issuance_race(env):
    c, _, _, _, _, key = env
    rid, state, _ = _begin(env)
    nonce = _nonce(_callback(c, state))
    assert c.post("/authorize/consent", data={"rid": rid, "key": key}).status_code == 302
    assert _consent(c, nonce).status_code == 400


def test_callback_access_log_redacts_credentials():
    import logging
    from hermcp.oidc_flow import RedactOIDCCallback

    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0,
                               '%s - "%s %s HTTP/%s" %d',
                               ("client", "GET", "/authorize/oidc/auth/callback?code=secret&state=x",
                                "1.1", 200), None)
    assert RedactOIDCCallback().filter(record)
    assert "?code=" not in record.getMessage()


@pytest.mark.parametrize("change", ["rotate", "revoke", "scope"])
def test_key_changed_between_login_and_consent(env, change):
    c, app, _, _, rec, _ = env
    _, state, _ = _begin(env)
    nonce = _nonce(_callback(c, state))
    if change == "rotate":
        app.keystore.rotate(rec.id)
    elif change == "revoke":
        app.keystore.revoke(rec.id)
    else:
        app.keystore.update_scopes(rec.id, Scopes(access="read", toolsets=["status", "sessions"]))
    assert _consent(c, nonce).status_code == 403
