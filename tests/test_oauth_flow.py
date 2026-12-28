"""OAuth 2.1 end to end against the real app: metadata, DCR, PKCE, rotation, revocation, key death.

Issue #115 acceptance criteria. The flow runs through the SDK's /authorize and /token handlers, so
PKCE and redirect_uri checks are the SDK's; these tests prove hermcp wires them correctly.
"""
import base64
import hashlib
import json
import secrets
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

ORIGIN = "https://hermcp.test"
RESOURCE = f"{ORIGIN}/mcp"
CLAUDE_CB = "https://claude.ai/api/mcp/auth_callback"
MCP_INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "t", "version": "0"}}}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def _pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


@pytest.fixture()
def env(home, monkeypatch):
    """Build the app with DCR on; returns (client, app, static client_id/secret)."""
    from hermcp import oauth
    from hermcp.app import create_app
    from hermcp.settings import load_settings
    s = load_settings({"HERMES_HOME": str(home), "HERMCP_PUBLIC_URL": RESOURCE,
                       "HERMCP_ALLOWED_HOSTS": "hermcp.test", "HERMCP_OAUTH_DCR": "1"})
    cid, secret = oauth.init_client(s.data)
    app = create_app(s)
    c = TestClient(app.app, base_url=ORIGIN, follow_redirects=False)
    return c, app, cid, secret


def _register(c, **meta):
    body = {"redirect_uris": [CLAUDE_CB], "token_endpoint_auth_method": "none", "client_name": "t", **meta}
    r = c.post("/register", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _consent(c, app, client_id, redirect_uri=CLAUDE_CB, key_scopes=None, verifier=None):
    """Run /authorize + consent with a freshly minted key; returns (code, verifier, token-ish)."""
    from hermcp.scopes import Scopes
    verifier, challenge = verifier or _pkce()
    _, key = app.keystore.create(f"connector-{secrets.token_hex(4)}", Scopes(**(key_scopes or {"access": "read", "toolsets": ["status"]})))
    r = c.get("/authorize", params={"client_id": client_id, "redirect_uri": redirect_uri,
                                    "response_type": "code", "code_challenge": challenge,
                                    "code_challenge_method": "S256", "state": "st1", "resource": RESOURCE})
    assert r.status_code == 302, r.text
    consent = r.headers["location"]
    assert consent.startswith(f"{ORIGIN}/authorize/consent?rid=")
    rid = parse_qs(urlsplit(consent).query)["rid"][0]
    r = c.post("/authorize/consent", data={"rid": rid, "key": key})
    assert r.status_code == 302, r.text
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert q["state"] == ["st1"] and q["iss"] == [ORIGIN]
    return q["code"][0], verifier, key


def _token(c, **form):
    return c.post("/token", data=form)


def _auth_code_grant(c, app, client_id, secret=None, **kw):
    code, verifier, key = _consent(c, app, client_id, **kw)
    form = {"grant_type": "authorization_code", "code": code, "code_verifier": verifier,
            "redirect_uri": kw.get("redirect_uri", CLAUDE_CB), "client_id": client_id, "resource": RESOURCE}
    if secret is not None:
        form["client_secret"] = secret
    r = _token(c, **form)
    return r, key


def _mcp_status(c, token):
    return c.post("/mcp", json=MCP_INIT, headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"}).status_code


# -- metadata ------------------------------------------------------------------------------------
def test_metadata_matches_routes(env):
    c, *_ = env
    asm = c.get("/.well-known/oauth-authorization-server").json()
    assert asm["issuer"] == ORIGIN
    assert asm["authorization_endpoint"] == f"{ORIGIN}/authorize"
    assert asm["token_endpoint"] == f"{ORIGIN}/token"
    assert asm["revocation_endpoint"] == f"{ORIGIN}/revoke"
    assert asm["registration_endpoint"] == f"{ORIGIN}/register"
    assert asm["code_challenge_methods_supported"] == ["S256"]
    assert asm["authorization_response_iss_parameter_supported"] is True
    assert asm["token_endpoint_auth_methods_supported"] == ["client_secret_basic", "client_secret_post", "none"]
    prm = c.get("/.well-known/oauth-protected-resource/mcp").json()
    assert prm["resource"] == RESOURCE and prm["authorization_servers"] == [ORIGIN]
    # every advertised endpoint is served (not 404)
    assert c.post("/revoke", data={"token": "x"}).status_code == 401    # no client: refused, not 404
    assert c.post("/register", json={}).status_code == 400


def test_registration_absent_when_dcr_off(home):
    from hermcp import oauth
    from hermcp.app import create_app
    from hermcp.settings import load_settings
    s = load_settings({"HERMES_HOME": str(home), "HERMCP_PUBLIC_URL": RESOURCE,
                       "HERMCP_ALLOWED_HOSTS": "hermcp.test"})
    oauth.init_client(s.data)
    c = TestClient(create_app(s).app, base_url=ORIGIN, follow_redirects=False)
    assert "registration_endpoint" not in c.get("/.well-known/oauth-authorization-server").json()
    assert c.post("/register", json={"redirect_uris": [CLAUDE_CB]}).status_code == 400


# -- dynamic client registration -------------------------------------------------------------------
def test_public_client_registers_without_secret(env):
    c, *_ = env
    doc = _register(c)
    assert doc["token_endpoint_auth_method"] == "none" and "client_secret" not in doc


def test_confidential_client_gets_secret_once(env):
    c, *_ = env
    doc = _register(c, token_endpoint_auth_method="client_secret_post")
    assert doc["client_secret"] and doc["client_secret_expires_at"] == 0


@pytest.mark.parametrize("uri", ["https://evil.example/cb", "http://claude.ai/api/mcp/auth_callback",
                                 "https://claude.ai/api/mcp/auth_callback#frag"])
def test_registration_rejects_unlisted_redirect(env, uri):
    c, *_ = env
    r = c.post("/register", json={"redirect_uris": [uri]})
    assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri"


def test_loopback_redirect_allowed_for_registration(env):
    c, *_ = env
    _register(c, redirect_uris=["http://127.0.0.1:53682/callback"])
    _register(c, redirect_uris=["http://localhost/cb"])


@pytest.mark.parametrize("body", [
    {"redirect_uris": [CLAUDE_CB], "token_endpoint_auth_method": "private_key_jwt"},
    {"redirect_uris": [CLAUDE_CB], "scope": "admin"},
    {"redirect_uris": [CLAUDE_CB], "response_types": ["token"]},
    {"redirect_uris": []},
    ["not", "an", "object"],
])
def test_registration_rejects_bad_metadata(env, body):
    c, *_ = env
    r = c.post("/register", json=body)
    assert r.status_code == 400 and r.json()["error"] in ("invalid_client_metadata", "invalid_redirect_uri")


@pytest.mark.parametrize("grants", [
    [{}], [[]], [None], [1], [True], ["authorization_code", {}],
    "authorization_code", None, ["client_credentials"],
])
def test_registration_rejects_malformed_grant_types(env, grants):
    from hermcp import oauth
    c, app, *_ = env
    before = oauth._load_dcr(app.settings.data)
    r = c.post("/register", json={"redirect_uris": [CLAUDE_CB], "grant_types": grants})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_client_metadata"
    assert r.headers["Cache-Control"] == "no-store"
    assert oauth._load_dcr(app.settings.data) == before


@pytest.mark.parametrize("grants", [
    ["authorization_code"], ["refresh_token"], ["authorization_code", "refresh_token"],
])
def test_registration_accepts_supported_grant_types(env, grants):
    c, *_ = env
    doc = _register(c, grant_types=grants)
    assert doc["grant_types"] == ["authorization_code", "refresh_token"]


def test_registration_store_is_bounded(env, monkeypatch):
    from hermcp import oauth
    monkeypatch.setattr(oauth, "MAX_DCR_CLIENTS", 2)
    c, *_ = env
    _register(c)
    _register(c)
    r = c.post("/register", json={"redirect_uris": [CLAUDE_CB]})
    assert r.status_code == 503


# -- authorization code + PKCE -------------------------------------------------------------------
def test_full_flow_public_client_with_pkce(env):
    c, app, *_ = env
    cid = _register(c)["client_id"]
    r, key = _auth_code_grant(c, app, cid)
    assert r.status_code == 200, r.text
    tok = r.json()
    assert tok["token_type"] == "Bearer" and tok["refresh_token"]
    assert _mcp_status(c, tok["access_token"]) == 200


def test_authorize_without_code_challenge_is_refused(env):
    c, app, *_ = env
    cid = _register(c)["client_id"]
    r = c.get("/authorize", params={"client_id": cid, "redirect_uri": CLAUDE_CB, "response_type": "code",
                                    "state": "s", "resource": RESOURCE})
    assert "/authorize/consent" not in r.headers.get("location", "")


def test_wrong_code_verifier_rejected(env):
    c, app, cid = env[0], env[1], _register(env[0])["client_id"]
    code, _, _ = _consent(c, app, cid)
    r = _token(c, grant_type="authorization_code", code=code, code_verifier="wrong-" + "x" * 50,
               redirect_uri=CLAUDE_CB, client_id=cid, resource=RESOURCE)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


def test_redirect_uri_mismatch_refused(env):
    c, app, *_ = env
    cid = _register(c)["client_id"]
    r = c.get("/authorize", params={"client_id": cid, "redirect_uri": "http://127.0.0.1:1/x",
                                    "response_type": "code", "code_challenge": _pkce()[1],
                                    "code_challenge_method": "S256", "state": "s", "resource": RESOURCE})
    assert "/authorize/consent" not in r.headers.get("location", "")
    assert r.status_code != 302 or "127.0.0.1:1" not in r.headers.get("location", "")


def test_authorization_code_is_single_use(env):
    c, app, *_ = env
    cid = _register(c)["client_id"]
    code, verifier, _ = _consent(c, app, cid)
    form = dict(grant_type="authorization_code", code=code, code_verifier=verifier,
                redirect_uri=CLAUDE_CB, client_id=cid, resource=RESOURCE)
    assert _token(c, **form).status_code == 200
    r = _token(c, **form)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"



def test_pending_consent_is_single_use_even_after_stale_peek(env, monkeypatch):
    from hermcp import oauth
    from hermcp.scopes import Scopes

    c, app, *_ = env
    cid = _register(c)["client_id"]
    _, key = app.keystore.create("single-use", Scopes(access="read", toolsets=["status"]))
    r = c.get("/authorize", params={"client_id": cid, "redirect_uri": CLAUDE_CB,
                                    "response_type": "code", "code_challenge": _pkce()[1],
                                    "code_challenge_method": "S256", "state": "s", "resource": RESOURCE})
    rid = parse_qs(urlsplit(r.headers["location"]).query)["rid"][0]
    original = oauth.HermcpOAuthProvider._peek
    stale = []

    def peek(provider, request_id):
        # Simulate a second request having read pending state before the first issued.
        if request_id == rid and stale and not provider._pending.get(rid):
            if not provider._lock._is_owned():
                return stale[0]
        result = original(provider, request_id)
        if result is not None and not stale:
            stale.append(result)
        return result

    monkeypatch.setattr(oauth.HermcpOAuthProvider, "_peek", peek)
    assert c.post("/authorize/consent", data={"rid": rid, "key": key}).status_code == 302
    replay = c.post("/authorize/consent", data={"rid": rid, "key": key})
    assert replay.status_code == 400
    assert "location" not in replay.headers


def test_consent_rejects_wrong_key_and_expired_rid(env):
    c, app, *_ = env
    cid = _register(c)["client_id"]
    r = c.get("/authorize", params={"client_id": cid, "redirect_uri": CLAUDE_CB, "response_type": "code",
                                    "code_challenge": _pkce()[1], "code_challenge_method": "S256",
                                    "state": "s", "resource": RESOURCE})
    rid = parse_qs(urlsplit(r.headers["location"]).query)["rid"][0]
    bad = c.post("/authorize/consent", data={"rid": rid, "key": "hmcp_nope_nope"})
    assert bad.status_code == 403 and "location" not in bad.headers
    assert c.post("/authorize/consent", data={"rid": "unknown", "key": "x"}).status_code == 400


# -- confidential clients ------------------------------------------------------------------------
def test_confidential_client_requires_secret(env):
    c, app, *_ = env
    doc = _register(c, token_endpoint_auth_method="client_secret_post")
    r, _ = _auth_code_grant(c, app, doc["client_id"], secret="wrong-secret")
    assert r.status_code == 401
    r, _ = _auth_code_grant(c, app, doc["client_id"], secret=doc["client_secret"])
    assert r.status_code == 200, r.text


def test_static_client_still_works(env):
    c, app, cid, secret = env
    r, _ = _auth_code_grant(c, app, cid, secret=secret)
    assert r.status_code == 200, r.text


# -- refresh rotation ----------------------------------------------------------------------------
def test_refresh_rotates_and_reuse_is_refused(env):
    c, app, *_ = env
    cid = _register(c)["client_id"]
    r, _ = _auth_code_grant(c, app, cid)
    first = r.json()
    r2 = _token(c, grant_type="refresh_token", refresh_token=first["refresh_token"], client_id=cid,
                resource=RESOURCE)
    assert r2.status_code == 200, r2.text
    second = r2.json()
    assert second["refresh_token"] != first["refresh_token"]
    assert _mcp_status(c, second["access_token"]) == 200
    reuse = _token(c, grant_type="refresh_token", refresh_token=first["refresh_token"], client_id=cid,
                   resource=RESOURCE)
    assert reuse.status_code == 400 and reuse.json()["error"] == "invalid_grant"


# -- revocation ----------------------------------------------------------------------------------
def test_revoke_access_token_stops_mcp_at_once(env):
    c, app, *_ = env
    cid = _register(c)["client_id"]
    tok = _auth_code_grant(c, app, cid)[0].json()
    assert _mcp_status(c, tok["access_token"]) == 200
    r = c.post("/revoke", data={"token": tok["access_token"], "client_id": cid})
    assert r.status_code == 200
    assert _mcp_status(c, tok["access_token"]) == 401


def test_revoke_refresh_token_kills_refresh_and_access(env):
    c, app, *_ = env
    cid = _register(c)["client_id"]
    tok = _auth_code_grant(c, app, cid)[0].json()
    assert c.post("/revoke", data={"token": tok["refresh_token"], "client_id": cid}).status_code == 200
    assert _mcp_status(c, tok["access_token"]) == 401
    r = _token(c, grant_type="refresh_token", refresh_token=tok["refresh_token"], client_id=cid,
               resource=RESOURCE)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


def test_revoke_unknown_token_is_200_and_other_clients_cannot_revoke(env):
    c, app, *_ = env
    owner = _register(c)["client_id"]
    other = _register(c)["client_id"]
    tok = _auth_code_grant(c, app, owner)[0].json()
    assert c.post("/revoke", data={"token": "unknown", "client_id": owner}).status_code == 200
    assert c.post("/revoke", data={"token": tok["access_token"], "client_id": other}).status_code == 200
    assert _mcp_status(c, tok["access_token"]) == 200     # still alive: not the owner


def test_revoke_with_bad_client_credentials_refused(env):
    c, *_ = env
    assert c.post("/revoke", data={"token": "x", "client_id": "nobody"}).status_code == 401


# -- key revocation kills the connector ----------------------------------------------------------
def test_revoking_the_key_stops_tokens_and_refresh(env):
    c, app, *_ = env
    cid = _register(c)["client_id"]
    tok = _auth_code_grant(c, app, cid)[0].json()
    assert _mcp_status(c, tok["access_token"]) == 200
    key_id = app.keystore.list()[-1].id
    app.keystore.revoke(key_id)
    assert _mcp_status(c, tok["access_token"]) == 401
    r = _token(c, grant_type="refresh_token", refresh_token=tok["refresh_token"], client_id=cid,
               resource=RESOURCE)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


def test_tokens_are_hashed_at_rest(env):
    c, app, *_ = env
    cid = _register(c)["client_id"]
    tok = _auth_code_grant(c, app, cid)[0].json()
    raw = app.settings.data.joinpath("oauth-tokens.json").read_text()
    assert tok["access_token"] not in raw and tok["refresh_token"] not in raw
    assert json.loads(raw)


def test_chatgpt_callback_is_a_known_redirect(env):
    """The static client accepts the ChatGPT/Codex connector callback by default (issue #115 follow-up)."""
    from hermcp.settings import DEFAULT_REDIRECTS
    assert "https://chatgpt.com/connector_platform_oauth_redirect" in DEFAULT_REDIRECTS
    c, app, cid, _ = env
    code, verifier, _ = _consent(c, app, cid,
                                 redirect_uri="https://chatgpt.com/connector_platform_oauth_redirect")
    assert code


# -- client_secret_basic (RFC 6749 §2.3.1) --------------------------------------------------------
def _basic(cid, secret):
    from urllib.parse import quote_plus
    raw = f"{quote_plus(cid)}:{quote_plus(secret)}".encode()
    return {"Authorization": "Basic " + base64.b64encode(raw).decode()}


def _exchange(c, code, verifier, cid, headers=None, **extra):
    form = {"grant_type": "authorization_code", "code": code, "code_verifier": verifier,
            "redirect_uri": CLAUDE_CB, "resource": RESOURCE, **extra}
    form["client_id"] = cid        # the SDK's token request model requires it, also with Basic
    return c.post("/token", data=form, headers=headers or {})


def test_basic_auth_with_static_client(env):
    c, app, cid, secret = env
    code, verifier, _ = _consent(c, app, cid)
    r = _exchange(c, code, verifier, cid, headers=_basic(cid, secret))
    assert r.status_code == 200, r.text


def test_basic_auth_with_confidential_dcr_client_and_url_encoded_secret(env):
    c, app, *_ = env
    doc = _register(c, token_endpoint_auth_method="client_secret_post")
    # force a secret with characters that need form-urlencoding
    from hermcp import oauth
    clients = oauth._load_dcr(app.settings.data)
    salt = secrets.token_hex(16)
    weird = "a+b/c=d:e x"
    clients[doc["client_id"]].update(salt=salt, secret_hash=oauth._secret_digest(salt, weird))
    oauth._save_dcr(app.settings.data, clients)
    code, verifier, _ = _consent(c, app, doc["client_id"])
    r = _exchange(c, code, verifier, doc["client_id"], headers=_basic(doc["client_id"], weird))
    assert r.status_code == 200, r.text


def test_basic_auth_rejects_wrong_secret_and_mixed_methods(env):
    c, app, cid, secret = env
    code, verifier, _ = _consent(c, app, cid)
    assert _exchange(c, code, verifier, cid, headers=_basic(cid, "nope")).status_code == 401
    mixed = _exchange(c, code, verifier, cid, headers=_basic(cid, secret), client_secret=secret)
    assert mixed.status_code == 401
    assert _exchange(c, code, verifier, cid, headers=_basic(cid, secret)).status_code == 200


def test_basic_auth_malformed_header_refused(env):
    c, app, cid, _ = env
    code, verifier, _ = _consent(c, app, cid)
    for bad in ("Basic !!!", "Basic " + base64.b64encode(b"no-colon").decode()):
        r = _exchange(c, code, verifier, cid, headers={"Authorization": bad})
        assert r.status_code == 401


def test_revoke_accepts_basic_auth(env):
    c, app, cid, secret = env
    tok = _auth_code_grant(c, app, cid, secret=secret)[0].json()
    r = c.post("/revoke", data={"token": tok["access_token"]}, headers=_basic(cid, secret))
    assert r.status_code == 200
    assert _mcp_status(c, tok["access_token"]) == 401


def test_using_an_access_token_marks_its_key_as_used(env):
    c, app, cid, secret = env
    r, key = _auth_code_grant(c, app, cid, secret)
    tokens = r.json()
    rec = next(k for k in app.keystore.list() if key.split("_")[1] == k.id)
    rec.last_used, app.keystore._flushed = 1.0, {}
    app.keystore._save()
    r = c.post("/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"}, json=MCP_INIT)
    assert r.status_code == 200, r.text
    assert app.keystore.get(rec.id).last_used > 1.0
