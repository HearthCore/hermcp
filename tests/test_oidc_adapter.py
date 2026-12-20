"""Adapter boundary tests; no production identity provider."""
from types import SimpleNamespace
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from hermcp import oidc_adapter as adapter


@pytest.fixture
def native(monkeypatch):
    claims = {"iss": "https://idp.example", "sub": "synthetic",
              "aud": "client", "exp": time.time() + 300}

    class Provider:
        def start_login(self, *, redirect_uri):
            return SimpleNamespace(
                redirect_url="https://idp.example/authorize?state=state&code_challenge_method=S256",
                cookie_payload={"hermes_session_pkce": "state=state;verifier=verifier"})

        def complete_login(self, **kwargs):
            assert kwargs["code_verifier"] == "verifier"
            return SimpleNamespace(access_token="synthetic-id-token")

        def _verify_id_token(self, token):
            assert token == "synthetic-id-token"
            return claims

    monkeypatch.setattr(adapter, "_provider", lambda: (
        Provider(), {"issuer": "https://idp.example", "client_id": "client"}))
    return claims


def test_identity(native):
    tx = adapter.begin_login("https://mcp.example/authorize/oidc/auth/callback")
    native["nonce"] = tx.nonce
    assert parse_qs(urlsplit(tx.authorization_url).query)["nonce"] == [tx.nonce]
    identity = adapter.complete_login("code", tx)
    assert identity == adapter.VerifiedIdentity(native["iss"], native["sub"], native["exp"])


@pytest.mark.parametrize("changes", [
    {"nonce": "wrong"}, {"azp": "wrong"}, {"aud": ["client", "other"]},
    {"sub": ""}, {"exp": 0}, {"aud": "wrong"},
])
def test_invalid_claims(native, changes):
    tx = adapter.begin_login("https://mcp.example/auth/callback")
    native["nonce"] = tx.nonce
    native.update(changes)
    with pytest.raises(adapter.OIDCError, match="OIDC authentication failed"):
        adapter.complete_login("code", tx)


@pytest.mark.parametrize("callback", [
    "http://mcp.example/auth/callback", "https://mcp.example/wrong",
    "https://user@mcp.example/auth/callback", "https://mcp.example/auth/callback?x=1",
])
def test_invalid_callback(native, callback):
    with pytest.raises(adapter.OIDCError):
        adapter.begin_login(callback)


@pytest.fixture
def native_idp(monkeypatch):
    """Real Hermes provider and PyJWT; only network and config I/O are synthetic."""
    import base64
    import hashlib
    import io
    import json
    import urllib.request

    import httpx
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from hermes_cli import config

    issuer = "https://idp.example"
    for name in ("ISSUER", "CLIENT_ID", "SCOPES", "CLIENT_SECRET"):
        monkeypatch.delenv("HERMES_DASHBOARD_OIDC_" + name, raising=False)
    monkeypatch.setattr(config, "load_config", lambda: {
        "dashboard": {"oauth": {"self_hosted": {
            "issuer": issuer, "client_id": "config-client", "scopes": "openid",
            "id_token_leeway": 0}}}})
    monkeypatch.setenv("HERMES_DASHBOARD_OIDC_CLIENT_ID", "client")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    wrong_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="synthetic", alg="RS256", use="sig")
    discovery = {"issuer": issuer, "authorization_endpoint": issuer + "/authorize",
                 "token_endpoint": issuer + "/token", "jwks_uri": issuer + "/jwks"}
    state = {"discovery": discovery, "claims": {}, "calls": [], "key": key}

    def get(url, **kwargs):
        assert url == issuer + "/.well-known/openid-configuration"
        return httpx.Response(200, json=state["discovery"], request=httpx.Request("GET", url))

    def post(url, *, data, **kwargs):
        assert url == issuer + "/token"
        state["calls"].append(data)
        tx = state["tx"]
        assert data["client_id"] == "client"
        assert data["redirect_uri"] == tx.callback
        assert data["grant_type"] == "authorization_code"
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(data["code_verifier"].encode()).digest()).rstrip(b"=").decode()
        assert challenge == parse_qs(urlsplit(tx.authorization_url).query)["code_challenge"][0]
        if state.get("token_error"):
            return httpx.Response(400, json={"error": "synthetic-secret"})
        claims = {"iss": issuer, "sub": "native-user", "aud": "client",
                  "iat": int(time.time()), "exp": int(time.time()) + 300,
                  "nonce": tx.nonce}
        claims.update(state["claims"])
        token = jwt.encode(claims, state["key"], algorithm="RS256",
                           headers={"kid": "synthetic"})
        return httpx.Response(200, json={"id_token": token, "token_type": "Bearer"})

    def urlopen(request, **kwargs):
        assert request.full_url == issuer + "/jwks"
        state["jwks_calls"] = state.get("jwks_calls", 0) + 1
        return io.BytesIO(json.dumps({"keys": [jwk]}).encode())

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(httpx, "post", post)
    # PyJWT versions use either urlopen or a redirect-rejecting opener.
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(urllib.request, "build_opener",
                        lambda *handlers: SimpleNamespace(open=urlopen))
    state["wrong_key"] = wrong_key
    return state


def _native_exchange(tx):
    provider, _ = adapter._provider()
    return provider.complete_login(code="synthetic-code", state=tx.state,
                                   code_verifier=tx.code_verifier, redirect_uri=tx.callback)


def test_native_signed_identity(native_idp):
    tx = adapter.begin_login("https://mcp.example/auth/callback")
    native_idp["tx"] = tx
    query = parse_qs(urlsplit(tx.authorization_url).query)
    assert query["client_id"] == ["client"]
    assert query["scope"] == ["openid"]
    assert query["state"] == [tx.state]
    assert query["nonce"] == [tx.nonce]
    assert query["code_challenge_method"] == ["S256"]
    session = _native_exchange(tx)
    assert session.user_id == "native-user"
    assert native_idp["jwks_calls"] == 1
    native_idp["calls"].clear()
    identity = adapter.complete_login("synthetic-code", tx)
    assert (identity.issuer, identity.subject) == ("https://idp.example", "native-user")
    assert len(native_idp["calls"]) == 1


@pytest.mark.parametrize("claims", [
    {"iss": "https://other.example"}, {"aud": "other"},
    {"nonce": "wrong"}, {"nonce": None}, {"azp": "other"},
    {"aud": ["client", "other"]}, {"exp": 0}, {"sub": ""},
])
def test_native_rejects_claims(native_idp, claims):
    tx = adapter.begin_login("https://mcp.example/auth/callback")
    native_idp.update(tx=tx, claims=claims)
    from hermes_cli.dashboard_auth import InvalidCodeError, ProviderError

    if set(claims) & {"iss", "aud", "exp", "sub"} and claims.get("aud") != ["client", "other"]:
        with pytest.raises((InvalidCodeError, ProviderError)) as error:
            _native_exchange(tx)
        expected = {"iss": "issuer", "aud": "audience", "exp": "expired", "sub": "sub"}
        assert expected[next(iter(claims))] in str(error.value).lower()
    else:
        assert _native_exchange(tx).user_id == "native-user"
    assert native_idp["jwks_calls"] >= 1
    with pytest.raises(adapter.OIDCError, match="^OIDC authentication failed$"):
        adapter.complete_login("synthetic-code", tx)


@pytest.mark.parametrize("issuer", [None, "https://idp.example/", "https://other.example"])
def test_native_discovery_issuer(native_idp, issuer):
    native_idp["discovery"]["issuer"] = issuer
    with pytest.raises(adapter.OIDCError):
        adapter.begin_login("https://mcp.example/auth/callback")


def test_native_bad_signature(native_idp):
    tx = adapter.begin_login("https://mcp.example/auth/callback")
    native_idp.update(tx=tx, key=native_idp["wrong_key"])
    from hermes_cli.dashboard_auth import InvalidCodeError

    with pytest.raises(InvalidCodeError, match="Signature verification failed"):
        _native_exchange(tx)
    assert native_idp["jwks_calls"] >= 1
    with pytest.raises(adapter.OIDCError):
        adapter.complete_login("synthetic-code", tx)


def test_native_exchange_error(native_idp):
    tx = adapter.begin_login("https://mcp.example/auth/callback")
    native_idp.update(tx=tx, token_error=True)
    from hermes_cli.dashboard_auth import InvalidCodeError

    with pytest.raises(InvalidCodeError, match="rejected token request"):
        _native_exchange(tx)
    assert not native_idp.get("jwks_calls")
    with pytest.raises(adapter.OIDCError, match="^OIDC authentication failed$"):
        adapter.complete_login("synthetic-code", tx)
