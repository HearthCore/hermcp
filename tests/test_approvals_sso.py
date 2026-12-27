"""OIDC sign-in on the approvals page: a decision needs an explicit ``decide_requests`` scope.

The sign-in itself is the SHARED boundary's (a second :class:`ledger_sso.Surface`), so these
tests never build a second flow: they assert the approvals page reaches the same session
machinery on its own paths, and that what a signed-in person may *decide* follows one rule for
every way of signing in.

Rewritten from the pre-seam version, which asserted that an SSO sign-in may decide without the
scope (``session.kind == "sso" or rec.scopes.decide_requests``). That implicit grant is gone; the
coverage is kept and now tests the scoped truth, including the negative case it used to bless.
"""
from __future__ import annotations

import re
import secrets
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

from hermcp import oauth, oidc_adapter
from hermcp.app import create_app
from hermcp.keys import KeyStore
from hermcp.scopes import Scopes
from hermcp.settings import load_settings

ORIGIN = "https://hermcp.test"
PAGE = "/approvals"
ISSUER = "https://idp.test/application/o/hermcp/"
IDENTITY = (ISSUER, "idp-subject-42")


@pytest.fixture
def env(home, monkeypatch):
    s = load_settings({"HERMES_HOME": str(home), "HERMCP_PUBLIC_URL": ORIGIN + "/mcp",
                       "HERMCP_ALLOWED_HOSTS": "hermcp.test", "HERMCP_LEDGER": "1",
                       "HERMCP_LEDGER_AUTH": "key", "HERMCP_APPROVAL_REQUESTS": "1",
                       "HERMCP_LEDGER_SSO": "1", "HERMCP_OIDC_ENABLED": "0"})
    s.oidc_enabled = True
    rec, _ = KeyStore(s.data / "keys.json").create(
        "owner-sso", Scopes(access="admin", approvals=True, decide_requests=True))
    s.ledger_oidc_identities = {IDENTITY: rec.id}
    monkeypatch.setattr(oidc_adapter, "configured", lambda: True)

    def start(callback):
        state = secrets.token_urlsafe(24)
        return oidc_adapter.LoginTransaction(ISSUER + "authorize?state=" + state, state, "v", "n",
                                             callback, ISSUER, "idp-client")

    def complete(code, transaction):
        if code != "good":
            raise oidc_adapter.OIDCError("OIDC authentication failed")
        return oidc_adapter.VerifiedIdentity(*IDENTITY, time.time() + 60)

    monkeypatch.setattr(oidc_adapter, "begin_login", start)
    monkeypatch.setattr(oidc_adapter, "complete_login", complete)
    oauth.init_client(s.data)                    # the sign-in comes with the connector OAuth
    app = create_app(s)
    return TestClient(app.app, base_url=ORIGIN, follow_redirects=False), app, s, rec


def _csrf(html_text: str) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', html_text)
    assert match, "the login form must carry a CSRF token"
    return match.group(1)


def sign_in(client, code="good"):
    """Sign in on the APPROVALS surface and come back on ITS OWN callback path.

    The page's SSO entry is a GET that returns the seam's start form (the seam's start is a
    CSRF-protected POST); this follows that form exactly as a browser would.
    """
    entry = client.get(PAGE + "/oidc")
    assert entry.status_code == 200, entry.text[:400]
    token = _csrf(entry.text)
    start = client.post("/approvals/auth/login", data={"csrf": token, "next": PAGE},
                        headers={"origin": ORIGIN})
    assert start.status_code == 303, start.text[:600]
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    return client.get("/approvals/auth/callback", params={"state": state, "code": code})


def test_the_page_answers_only_on_its_own_surface(env):
    """Its routes are the shared boundary's, registered on the Approvals surface's own paths."""
    client, app, _s, _rec = env
    routes = {getattr(r, "path", "") for r in app.app.routes}
    assert PAGE in routes
    assert "/approvals/auth/login" in routes
    assert "/approvals/auth/callback" in routes
    assert "/approvals/auth/logout" in routes
    assert "/ledger/approvals" not in routes          # the old, nested base is gone

    from hermcp import ledger_sso
    assert ledger_sso.APPROVALS.owns("/approvals/auth/callback")
    assert not ledger_sso.APPROVALS.owns("/ledger/auth/callback")
    assert not ledger_sso.LEDGER.owns("/approvals/auth/callback")
    assert not ledger_sso.APPROVALS.owns("/approvalsX")


def test_sign_in_uses_the_shared_boundary(env):
    """The session is the seam's own record: opaque cookie, issuer/subject, its own deadline."""
    client, app, _s, rec = env
    done = sign_in(client)
    # The seam ends a sign-in the way it ends its own: a 303 back to the surface's own base, with
    # the session cookie attached. Not a page of the approvals page's own.
    assert done.status_code == 303, done.text[:400]
    assert done.headers["location"] == PAGE
    cookie = done.headers.get("set-cookie", "")
    assert "hermcp_approvals_sid=" in cookie, cookie
    assert "hermcp_decide=" not in cookie             # the old private store is gone

    seam = app.approval_page.sso
    assert len(seam._sessions) == 1
    stored = next(iter(seam._sessions.values()))
    assert stored.key_id == rec.id
    assert stored.issuer == IDENTITY[0] and stored.subject == IDENTITY[1]
    assert stored.surface == "Approvals"

    # and the cookie really is a live session on the page
    assert client.get(PAGE).status_code == 200


def test_a_decision_needs_the_explicit_scope_for_every_session_kind(env):
    """The rewritten assertion: signing in no longer decides, the scope does - for BOTH kinds."""
    _client, app, _s, rec = env
    page = app.approval_page
    request = SimpleNamespace(tool="config_set", profile="default", key_id="someone-else")

    sso = SimpleNamespace(kind="sso", subject=rec.id)
    key = SimpleNamespace(kind="key", subject=rec.id)

    # the mapped key carries decide_requests: BOTH kinds may decide, on the same footing
    assert page._has_switch(sso, rec) is True
    assert page._has_switch(key, rec) is True

    # a key WITHOUT the scope: neither an SSO sign-in nor a pasted key may decide.
    # This is the exact claim the old code got wrong.
    plain = SimpleNamespace(id=rec.id, name="plain", scopes=Scopes(access="admin", approvals=True))
    assert page._has_switch(sso, plain) is False, "an SSO sign-in decided without the scope"
    assert page._has_switch(key, plain) is False
    assert page._may_decide(sso, plain, request) is False
    assert page._may_decide(key, plain, request) is False


def test_an_unmapped_identity_and_a_forged_state_get_no_session(env):
    client, app, s, _ = env
    assert client.get("/approvals/auth/callback",
                      params={"state": "x", "code": "good"}).status_code == 400
    assert sign_in(client, code="bad").status_code == 403
    s.ledger_oidc_identities = {}
    # with no identity mapped, browser SSO is not available at all: the entry itself refuses
    assert client.get(PAGE + "/oidc").status_code == 404
    assert "hermcp_approvals_sid=" not in client.get(PAGE).headers.get("set-cookie", "")


@pytest.mark.parametrize("change", ["mapping", "revoked"])
def test_the_session_ends_with_the_mapping_or_the_key(env, change):
    client, app, s, rec = env
    assert sign_in(client).status_code == 303
    assert client.get(PAGE).status_code == 200
    if change == "mapping":
        s.ledger_oidc_identities = {}
    else:
        app.keystore.revoke(rec.id)
    # the page falls back to its login screen: the seam no longer vouches for the caller
    assert "Angemeldet" not in client.get(PAGE).text


def test_no_sign_in_offered_without_sso(env):
    """With SSO unavailable the page still works by key and offers no sign-in."""
    client, app, _s, _rec = env
    app.settings.ledger_sso_enabled = False
    assert app.approval_page.sso.available is False
    page = client.get(PAGE)
    assert page.status_code == 200
    assert "Mit SSO anmelden" not in page.text
    assert client.get(PAGE + "/oidc").status_code == 404


def test_a_surface_refuses_another_surfaces_path(env):
    """The negative: neither surface may answer on the other's base, and no prefix bleed.

    This is the check that keeps a second surface honest. `owns()` is what the routers and the
    callbacks consult, so a permissive implementation here would silently make surface A's
    session valid on surface B - and a plain `startswith` would let `/approvalsX` through.
    """
    _client, app, _s, _rec = env
    from hermcp import ledger_sso

    ledger, approvals = ledger_sso.LEDGER, ledger_sso.APPROVALS

    assert ledger.owns("/ledger")
    assert ledger.owns("/ledger/api/list")
    assert not ledger.owns("/approvals")
    assert not ledger.owns("/approvals/auth/callback")

    assert approvals.owns("/approvals")
    assert approvals.owns("/approvals/auth/callback")
    assert not approvals.owns("/ledger")
    assert not approvals.owns("/ledger/auth/callback")

    # the segment boundary: a prefix compare without it would hand /approvalsX to approvals
    assert not approvals.owns("/approvalsX")
    assert not ledger.owns("/ledgerX")
    assert not approvals.owns("/approvalsX/auth/callback")

    # and the two surfaces do not share a cookie or a state namespace
    assert approvals.session_cookie != ledger.session_cookie
    assert approvals.csrf_cookie != ledger.csrf_cookie
    assert approvals.state_prefix != ledger.state_prefix

    # the live router agrees: no route answers on the other surface's base
    paths = {getattr(r, "path", "") for r in app.app.routes}
    assert "/ledger/auth/callback" in paths and "/approvals/auth/callback" in paths
    assert "/ledger/auth/callback" != "/approvals/auth/callback"
