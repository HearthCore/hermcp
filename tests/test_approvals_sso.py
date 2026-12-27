"""OIDC sign-in on the approvals page: the mapped key's scope decides, without `decide_requests`."""
from __future__ import annotations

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
PAGE = "/ledger/approvals"
ISSUER = "https://idp.test/application/o/hermcp/"
IDENTITY = (ISSUER, "idp-subject-42")


@pytest.fixture
def env(home, monkeypatch):
    s = load_settings({"HERMES_HOME": str(home), "HERMCP_PUBLIC_URL": ORIGIN + "/mcp",
                       "HERMCP_ALLOWED_HOSTS": "hermcp.test", "HERMCP_LEDGER": "1", "HERMCP_LEDGER_AUTH": "key",
                       "HERMCP_APPROVAL_REQUESTS": "1", "HERMCP_OIDC_ENABLED": "0"})
    s.oidc_enabled = True
    rec, _ = KeyStore(s.data / "keys.json").create("owner-sso", Scopes(access="admin", approvals=True))
    s.oidc_identities = {IDENTITY: rec.id}
    monkeypatch.setattr(oidc_adapter, "configured", lambda: True)

    def start(callback):
        state = secrets.token_urlsafe(24)
        return oidc_adapter.LoginTransaction(ISSUER + "authorize?state=" + state, state, "v", "n", callback,
                                             ISSUER, "idp-client")

    def complete(code, transaction):
        if code != "good":
            raise oidc_adapter.OIDCError("OIDC authentication failed")
        return oidc_adapter.VerifiedIdentity(*IDENTITY, time.time() + 60)

    monkeypatch.setattr(oidc_adapter, "begin_login", start)
    monkeypatch.setattr(oidc_adapter, "complete_login", complete)
    oauth.init_client(s.data)                    # the sign-in comes with the connector OAuth
    app = create_app(s)
    return TestClient(app.app, base_url=ORIGIN, follow_redirects=False), app, s, rec


def sign_in(client, code="good"):
    start = client.get(PAGE + "/oidc")
    assert start.status_code == 303 and "Secure" in start.headers["set-cookie"]
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    return client.get("/authorize/oidc/auth/callback", params={"state": state, "code": code})


def test_sign_in_and_scope(env):
    client, app, s, rec = env
    assert f'href="{ORIGIN}{PAGE}/oidc"' in client.get(PAGE).text
    done = sign_in(client)
    assert done.status_code == 200 and f'url={PAGE}"' in done.text
    assert "hermcp_decide=" in done.headers["set-cookie"] and "samesite=strict" in done.headers["set-cookie"].lower()
    assert "SSO, Schlüssel owner-sso" in client.get(PAGE).text


def test_rights_follow_the_mapped_key(env):
    from types import SimpleNamespace

    from hermcp.ledger_approvals import ApprovalPage, Session
    from hermcp.scopes import Scopes

    _, app, _, rec = env
    page = ApprovalPage(app)
    sso, pasted = Session("sso", rec.id, "c", 0), Session("key", rec.id, "c", 0)
    prompt = SimpleNamespace(profile="default", attributed=True)
    request = SimpleNamespace(tool="config_set", profile="default", key_id="someone-else")
    assert page._may_answer_prompt(sso, rec, prompt) and not page._may_answer_prompt(pasted, rec, prompt)
    assert page._may_decide(sso, rec, request) and not page._may_decide(pasted, rec, request)
    low = SimpleNamespace(id="low", scopes=Scopes(access="read", toolsets=["status"]))
    assert not page._may_answer_prompt(sso, low, prompt) and not page._may_decide(sso, low, request)


def test_an_unmapped_identity_and_a_forged_state_get_no_session(env):
    client, _, s, _ = env
    assert client.get("/authorize/oidc/auth/callback", params={"state": "x", "code": "good"}).status_code == 400
    assert sign_in(client, code="bad").status_code == 403
    s.oidc_identities.clear()
    refused = sign_in(client)
    assert refused.status_code == 403 and "hermcp_decide=" not in refused.headers.get("set-cookie", "")


@pytest.mark.parametrize("change", ["mapping", "revoked"])
def test_the_session_ends_with_the_mapping_or_the_key(env, change):
    client, app, s, rec = env
    sign_in(client)
    if change == "mapping":
        s.oidc_identities.clear()
    else:
        app.keystore.revoke(rec.id)
    assert "Angemeldet" not in client.get(PAGE).text


def test_no_button_and_no_start_without_oidc(env):
    client, app, _, _ = env
    app.extra_auth.__self__.oidc.available = False
    assert "Mit SSO anmelden" not in client.get(PAGE).text
    assert client.get(PAGE + "/oidc").status_code == 404
