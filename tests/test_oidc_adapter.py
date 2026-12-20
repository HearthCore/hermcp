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
