"""Ledger browser SSO (#206): the whole chain, against a real synthetic signed IdP.

Every test drives the endpoints a browser would: the login screen, the form POST that starts the
transaction, the IdP round trip (a real HTTP GET that follows the provider's redirect), the exact
configured callback, and the resulting session cookie. Only the IdP is synthetic - everything
between it and the page is product code.

Acceptance map (issue #206):
  synthetic signed IdP e2e ......................... test_full_sso_login
  key-only / combined / disabled ................... test_key_*, test_combined, test_sso_disabled_states
  unauthorized / unmapped / revoked / rotated ...... test_unmapped, test_revoked, test_rotated, test_expired_key
  expired / replayed transactions .................. test_expired_transaction, test_replayed_transaction
  separate cookies, no crossover to MCP OAuth ...... test_no_crossover_to_mcp_oauth
  exact callback / proxy behavior .................. test_callback_is_exactly_from_configuration
  restricted key scope + budgets ................... test_restricted_scopes, test_session_budget
  logout / IdP outage .............................. test_full_sso_login (5), test_idp_outage
  states, accessibility, EN/DE labels .............. test_label_*, test_forged_session_cookie
"""
from __future__ import annotations

import html
import json
import re
import time
from urllib.parse import urlsplit

import httpx
import pytest
from starlette.testclient import TestClient

from hermcp import ledger_page as LB
from hermcp import ledger_sso
from hermcp.app import create_app
from hermcp.client_ip import ClientInfo
from hermcp.keys import KeyStore
from hermcp.scopes import Scopes
from hermcp.settings import ledger_sso_error, load_settings
from synthetic_idp import SyntheticIdP

ORIGIN = "https://hermcp.test"
PUBLIC = ORIGIN + "/mcp"


@pytest.fixture()
def idp(monkeypatch):
    """A signed IdP on loopback, wired the way a real install wires the Hermes adapter."""
    with SyntheticIdP() as provider:
        monkeypatch.setenv("HERMES_DASHBOARD_OIDC_ISSUER", provider.issuer)
        monkeypatch.setenv("HERMES_DASHBOARD_OIDC_CLIENT_ID", "ledger-test-client")
        yield provider


def make_settings(home, idp, key_id="k1", **env):
    base = {"HERMES_HOME": str(home), "HERMCP_PUBLIC_URL": PUBLIC,
            "HERMCP_ALLOWED_HOSTS": "hermcp.test", "HERMCP_LEDGER": "1",
            "HERMCP_LEDGER_AUTH": "key"}
    if idp is not None:
        base.update({
            "HERMCP_LEDGER_SSO": "1",
            "HERMCP_OIDC_ENABLED": "1",
            "HERMCP_OIDC_LABEL": "GDev Authentik",
            "HERMCP_LEDGER_OIDC_IDENTITIES": json.dumps(
                [{"issuer": idp.issuer, "subject": "ledger-user", "key_id": key_id}]),
        })
    base.update(env)
    return load_settings(base)


class Browser:
    """A browser: one cookie jar, lifespan open, no redirect following."""

    def __init__(self, app):
        self.app = app
        # raise_server_exceptions=False: a browser gets a 500 from the server, not a traceback.
        # Without it a product bug would surface as an exception instead of the response under test.
        self.raw = TestClient(app.app, base_url=ORIGIN, follow_redirects=False,
                              raise_server_exceptions=False)
        self.raw.__enter__()

    @property
    def cookies(self):
        return self.raw.cookies

    def get(self, url, **kw):
        return self.raw.get(url, **kw)

    def post(self, url, **kw):
        return self.raw.post(url, **kw)


def make_app(settings):
    """The app plus a loopback peer. HERMCP_LEDGER_AUTH=key does not filter by network; the peer
    only matters for auth=none and models a browser on the server host."""
    app = create_app(settings)
    app.client_info = lambda req: ClientInfo(ip="127.0.0.1", peer="127.0.0.1", proto="https",
                                            trusted=False)
    return app


def browser(app):
    return Browser(app)


def seed_key(settings, scopes=None, name="Ledger SSO reader"):
    """A key whose id is what ``HERMCP_LEDGER_OIDC_IDENTITIES`` names (the mapping is by id)."""
    store = KeyStore(settings.data / "keys.json")
    store._load()
    rec, token = store._new(name, scopes or Scopes(access="read", toolsets=["status"]), "", None,
                            kid="k1")
    store._keys[rec.id] = rec
    store._save()
    return rec, token


def csrf_of(html_text):
    match = re.search(r'name="csrf" value="([^"]+)"', html_text)
    assert match, "login screen must carry a CSRF token"
    return match.group(1)


def start_login(br, next_path="/ledger"):
    """GET the screen, read its CSRF token, POST the form. Returns the page that moves on to the IdP."""
    screen = br.get("/ledger" + ("" if next_path == "/ledger" else "?next=" + next_path))
    assert screen.status_code == 401, screen.text[:300]
    return br.post("/ledger/auth/login", data={"csrf": csrf_of(screen.text), "next": next_path})


def provider_url(started):
    """Where the page after the form navigates to. Never a redirect: `form-action` would block it."""
    assert started.status_code == 200 and "location" not in started.headers, started.status_code
    policy = started.headers["content-security-policy"]
    assert "default-src 'none'" in policy and "form-action 'self'" in policy
    assert "script-src" not in policy and "connect-src" not in policy
    return html.unescape(re.search(r'content="0;url=([^"]+)"', started.text).group(1))


def visit_idp(br, authorization_url):
    """The browser really goes to the provider; returns the callback path it redirects to."""
    parts = urlsplit(authorization_url)
    assert parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost", "::1")
    with httpx.Client(follow_redirects=False, timeout=10) as http:
        hop = http.get(authorization_url)
    assert hop.status_code in (302, 303), (hop.status_code, hop.text[:200])
    target = hop.headers["location"]
    assert target.startswith(ORIGIN + ledger_sso.CALLBACK_PATH + "?"), target
    return target[len(ORIGIN):]


def login_and_complete(br):
    started = start_login(br)
    assert started.status_code == 200, started.text[:300]
    return br.get(visit_idp(br, provider_url(started)))


def _request_of(br):
    """The browser's current cookies and headers, shaped like a Starlette request."""
    class _Req:
        cookies = dict(br.cookies)
        headers = {"accept": "text/html"}

        class query_params(dict):
            def get(self, key, default=None):
                return default

        class url:
            scheme = "https"

    return _Req()


# ----------------------------------------------------------------------------- e2e


def test_full_sso_login(home, idp):
    settings = make_settings(home, idp)
    rec, token = seed_key(settings)
    app = make_app(settings)
    assert app.ledger_sso.error == "", app.ledger_sso.error
    br = browser(app)

    # 1. unauthenticated: the compact screen, both methods, no secret anywhere in it
    screen = br.get("/ledger")
    assert screen.status_code == 401
    assert "H.E.R.MCP Ledger" in screen.text
    assert 'action="/ledger/auth/login"' in screen.text
    assert 'action="/ledger"' in screen.text
    assert "Sign in with GDev Authentik" in screen.text
    assert "Mit GDev Authentik anmelden" not in screen.text
    assert 'name="key"' in screen.text and 'autocomplete="current-password"' in screen.text
    assert 'id="key"' in screen.text and 'aria-describedby="key-hint"' in screen.text
    assert token not in screen.text
    assert "form-action 'self'" in screen.headers["content-security-policy"]
    assert screen.headers["cache-control"] == "no-store"
    assert screen.headers["x-frame-options"] == "DENY"
    assert any(k.lower() == "set-cookie" and "hermcp_ledger_csrf" in v
               for k, v in screen.headers.items())

    # 2. start: a transaction is opened, the browser is bound, and the answer is not cacheable
    started = start_login(br)
    assert started.status_code == 200, started.text[:400]
    location = provider_url(started)
    assert location.startswith(idp.issuer + "/authorize?")
    assert started.headers["cache-control"] == "no-store"
    assert any(k.lower() == "set-cookie" and ledger_sso.BIND_COOKIE in v
               for k, v in started.headers.items())

    # 3. the provider round trip: it saw nonce/PKCE and the exact redirect, and sends us back
    done = br.get(visit_idp(br, location))
    request = idp.state.authorized[-1]
    assert request["redirect_uri"] == ORIGIN + "/ledger/auth/callback"
    assert request["code_challenge_method"] == "S256" and request["code_challenge"]
    assert request["nonce"]
    assert done.status_code == 303, done.text[:400]
    assert done.headers["location"] == "/ledger"
    cookies = "; ".join(v for k, v in done.headers.items() if k.lower() == "set-cookie")
    assert ledger_sso.SESSION_COOKIE in cookies
    assert "HttpOnly" in cookies and "Secure" in cookies
    assert token not in cookies, "the mapped key's token must never reach the browser"

    # 4. the session reads the page as the mapped key, read-only, with a sign-out bar
    page = br.get("/ledger")
    assert page.status_code == 200, page.text[:400]
    assert "Sign out" in page.text and "Ledger SSO reader" in page.text
    assert token not in page.text
    assert br.get("/ledger/overview").status_code == 200

    # 5. logout drops the session
    out = br.post("/ledger/auth/logout", data={"csrf": csrf_of(page.text)})
    assert out.status_code == 303 and "reason=logout" in out.headers["location"]
    after = br.get("/ledger")
    assert after.status_code == 401
    assert "/ledger/auth/login" in after.text                 # back at the login screen
    assert 'id="key"' in after.text


def test_key_path_still_works_standalone(home, idp):
    settings = make_settings(home, idp)
    rec, token = seed_key(settings, name="Key reader")
    br = browser(make_app(settings))
    posted = br.post("/ledger", data={"key": token})
    assert posted.status_code == 303 and posted.headers["location"] == "/ledger"
    page = br.get("/ledger")
    assert page.status_code == 200
    assert "Sign out" not in page.text


def test_key_only_when_sso_disabled(home):
    settings = make_settings(home, None)
    rec, token = seed_key(settings, name="Key only")
    br = browser(make_app(settings))
    screen = br.get("/ledger")
    assert screen.status_code == 401
    assert "/ledger/auth/login" not in screen.text
    assert "SSO" not in screen.text
    assert screen.text.count('name="key"') == 1
    assert br.get("/ledger/auth/callback").status_code == 404
    assert br.post("/ledger/auth/login").status_code == 404
    assert br.post("/ledger", data={"key": token}).status_code == 303
    assert br.get("/ledger").status_code == 200


def test_combined_methods_render_both(home, idp):
    settings = make_settings(home, idp)
    seed_key(settings)
    screen = browser(make_app(settings)).get("/ledger")
    assert screen.text.count('name="key"') == 1
    assert "/ledger/auth/login" in screen.text
    assert "login__divider" in screen.text
    assert "login__sso--primary" not in screen.text


def test_sso_disabled_states(home, idp):
    cases = {
        "no mapping": ({"HERMCP_LEDGER_OIDC_IDENTITIES": ""}, "HERMCP_LEDGER_OIDC_IDENTITIES"),
        "oidc off": ({"HERMCP_OIDC_ENABLED": "0"}, "HERMCP_OIDC_ENABLED"),
        "auth none": ({"HERMCP_LEDGER_AUTH": "none"}, "HERMCP_LEDGER_AUTH=key"),
        "http url": ({"HERMCP_PUBLIC_URL": "http://hermcp.test/mcp"}, "HTTPS"),
    }
    for name, (env, expected) in cases.items():
        settings = make_settings(home, idp, **env)
        assert expected in ledger_sso_error(settings), (name, ledger_sso_error(settings))


# ----------------------------------------------------------------------------- identity mapping


def test_unmapped_identity_is_refused(home, idp):
    settings = make_settings(home, idp)
    seed_key(settings)
    app = make_app(settings)
    idp.state.subject = "someone-else"
    br = browser(app)
    got = login_and_complete(br)
    assert got.status_code == 403
    assert "did not lead to a mapped Ledger key" in got.text
    assert ledger_sso.SESSION_COOKIE not in "; ".join(got.headers.get_list("set-cookie"))
    assert br.get("/ledger").status_code == 401


def test_revoked_key_ends_the_session(home, idp):
    settings = make_settings(home, idp)
    rec, _ = seed_key(settings)
    app = make_app(settings)
    br = browser(app)
    assert login_and_complete(br).status_code == 303
    assert br.get("/ledger").status_code == 200
    KeyStore(settings.data / "keys.json").revoke(rec.id)
    after = br.get("/ledger")
    assert after.status_code == 401
    assert "no longer valid" in after.text


def test_rotated_key_ends_the_session(home, idp):
    settings = make_settings(home, idp)
    rec, _ = seed_key(settings)
    app = make_app(settings)
    br = browser(app)
    assert login_and_complete(br).status_code == 303
    KeyStore(settings.data / "keys.json").rotate(rec.id)
    after = br.get("/ledger")
    assert after.status_code == 401, "a rotated token must not keep an old browser session alive"
    assert "no longer valid" in after.text


def test_expired_key_ends_the_session(home, idp):
    settings = make_settings(home, idp)
    rec, _ = seed_key(settings)
    app = make_app(settings)
    br = browser(app)
    assert login_and_complete(br).status_code == 303
    store = KeyStore(settings.data / "keys.json")
    store._load()
    store._keys[rec.id].expires = time.time() - 1
    store._save()
    assert br.get("/ledger").status_code == 401


def test_scope_change_is_seen_on_the_next_read(home, idp):
    settings = make_settings(home, idp)
    rec, _ = seed_key(settings, scopes=Scopes(access="read", toolsets=["status"]))
    app = make_app(settings)
    br = browser(app)
    assert login_and_complete(br).status_code == 303
    KeyStore(settings.data / "keys.json").update_scopes(
        rec.id, Scopes(access="read", toolsets=["status"], profiles=["researcher"]))
    principal, reason = app.ledger_sso.session_principal(_request_of(br))
    assert reason == "" and principal.scopes.profiles == ["researcher"]


# ----------------------------------------------------------------------------- transactions


def test_replayed_transaction_is_refused(home, idp):
    settings = make_settings(home, idp)
    seed_key(settings)
    app = make_app(settings)
    br = browser(app)
    started = start_login(br)
    url = visit_idp(br, provider_url(started))
    assert br.get(url).status_code == 303
    assert browser(app).get(url).status_code == 400


def test_callback_requires_the_binding_cookie(home, idp):
    settings = make_settings(home, idp)
    seed_key(settings)
    app = make_app(settings)
    started = start_login(browser(app))
    url = visit_idp(browser(app), provider_url(started))
    got = browser(app).get(url)
    assert got.status_code == 400
    assert ledger_sso.SESSION_COOKIE not in "; ".join(got.headers.get_list("set-cookie"))


def test_expired_transaction(home, idp, monkeypatch):
    settings = make_settings(home, idp)
    seed_key(settings)
    app = make_app(settings)
    br = browser(app)
    started = start_login(br)
    url = visit_idp(br, provider_url(started))
    later = time.time() + ledger_sso.TRANSACTION_TTL + 5
    monkeypatch.setattr(time, "time", lambda: later)
    got = br.get(url)
    assert got.status_code in (400, 403)
    assert ledger_sso.SESSION_COOKIE not in "; ".join(got.headers.get_list("set-cookie"))


def test_csrf_is_required_to_start_a_login(home, idp):
    settings = make_settings(home, idp)
    seed_key(settings)
    br = browser(make_app(settings))
    br.get("/ledger")
    assert br.post("/ledger/auth/login", data={"csrf": "not-the-token"}).status_code == 400
    assert br.post("/ledger/auth/login").status_code == 400
    assert not idp.state.authorized


def test_nonce_mismatch_is_refused(home, idp):
    settings = make_settings(home, idp)
    seed_key(settings)
    idp.state.nonce_echo = False
    got = login_and_complete(browser(make_app(settings)))
    assert got.status_code in (400, 403)
    assert ledger_sso.SESSION_COOKIE not in "; ".join(got.headers.get_list("set-cookie"))


def test_audience_mismatch_is_refused(home, idp):
    settings = make_settings(home, idp)
    seed_key(settings)
    idp.state.audience = "another-client"
    assert login_and_complete(browser(make_app(settings))).status_code in (400, 403)


def test_issuer_mismatch_is_refused(home, idp):
    settings = make_settings(home, idp)
    seed_key(settings)
    app = make_app(settings)
    idp.state.issuer_override = idp.issuer + "/evil"
    assert start_login(browser(app)).status_code == 503


def test_callback_is_exactly_from_configuration(home, idp):
    settings = make_settings(home, idp)
    seed_key(settings)
    br = browser(make_app(settings))
    csrf = csrf_of(br.get("/ledger").text)
    started = br.post("/ledger/auth/login", data={"csrf": csrf},
                      headers={"Host": "evil.example", "X-Forwarded-Host": "evil.example"})
    assert started.status_code == 200
    # the redirect URI is only presented to the IdP when the browser goes there
    visit_idp(br, provider_url(started))
    assert idp.state.authorized[-1]["redirect_uri"] == ORIGIN + "/ledger/auth/callback"


def test_idp_outage_keeps_the_key_path(home, idp, monkeypatch):
    settings = make_settings(home, idp)
    rec, token = seed_key(settings)
    app = make_app(settings)
    from hermcp import oidc_adapter
    real = oidc_adapter.begin_login

    def boom(_callback):
        raise ConnectionError("connection refused")

    monkeypatch.setattr(oidc_adapter, "begin_login", boom)
    br = browser(app)
    started = start_login(br)
    assert started.status_code == 503
    monkeypatch.setattr(oidc_adapter, "begin_login", real)
    assert br.post("/ledger", data={"key": token}).status_code == 303


def test_no_crossover_to_mcp_oauth(home, idp):
    settings = make_settings(home, idp)
    seed_key(settings)
    app = make_app(settings)
    br = browser(app)
    assert br.get("/ledger/auth/callback?code=abc&state=mcp-state-" + "x" * 20).status_code == 400
    assert login_and_complete(br).status_code == 303
    rpc = br.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                  headers={"Accept": "application/json, text/event-stream"})
    assert rpc.status_code in (401, 406)


# ----------------------------------------------------------------------------- scope / budget


def test_restricted_scopes_stay_restricted(home, idp):
    settings = make_settings(home, idp)
    seed_key(settings, scopes=Scopes(access="read", toolsets=["status"], profiles=["researcher"]))
    app = make_app(settings)
    br = browser(app)
    assert login_and_complete(br).status_code == 303
    principal, reason = app.ledger_sso.session_principal(_request_of(br))
    assert reason == ""
    assert principal.scopes.access == "read" and principal.scopes.profiles == ["researcher"]
    assert LB.read_only_principal(principal).scopes.access == "read"


def test_session_budget_is_the_keys_budget(home, idp):
    settings = make_settings(home, idp)
    rec, _ = seed_key(settings)
    app = make_app(settings)
    br = browser(app)
    assert login_and_complete(br).status_code == 303
    caller, _, _ = app._ledger_principal(_request_of(br))
    assert caller.id == rec.id


# ----------------------------------------------------------------------------- presentation


def test_label_is_escaped_bounded_and_localized(home, idp):
    settings = make_settings(home, idp, HERMCP_OIDC_LABEL="GDev Authentik")
    seed_key(settings)
    br = browser(make_app(settings))
    english = br.get("/ledger", headers={"Accept-Language": "en-US,en;q=0.9"})
    german = br.get("/ledger", headers={"Accept-Language": "de-DE,de;q=0.9"})
    assert "Sign in with GDev Authentik" in english.text
    assert "Mit GDev Authentik anmelden" in german.text
    assert 'lang="de"' in german.text and 'lang="en"' in english.text
    pinned = br.get("/ledger?lang=de", headers={"Accept-Language": "en"})
    assert "Mit GDev Authentik anmelden" in pinned.text


def test_label_validation(tmp_path):
    from hermcp.settings import ledger_errors
    base = {"HERMES_HOME": str(tmp_path), "HERMCP_LEDGER": "1"}
    for bad in ("<b>x</b>", "a" * 61, "tab\there"):
        assert ledger_errors(load_settings(dict(base, HERMCP_OIDC_LABEL=bad), strict=False)), bad
    assert not ledger_errors(load_settings(dict(base, HERMCP_OIDC_LABEL="GDev Authentik"),
                                          strict=False))
    assert not ledger_errors(load_settings({"HERMES_HOME": str(tmp_path), "HERMCP_OIDC_LABEL": ""},
                                          strict=False))
    assert not ledger_errors(load_settings({"HERMES_HOME": str(tmp_path),
                                           "HERMCP_OIDC_LABEL": "<b>"}, strict=False))


def test_label_never_reaches_markup_unescaped():
    from hermcp import ledger_sso_page as P
    body = P.login_html(lang="en", label="<script>alert(1)</script>", sso_available=True,
                        csrf="t" * 32, key_available=False)
    assert "<script>" not in body


def test_default_label_without_configuration(home, idp):
    settings = make_settings(home, idp, HERMCP_OIDC_LABEL="")
    seed_key(settings)
    german = browser(make_app(settings)).get("/ledger", headers={"Accept-Language": "de"})
    assert "Mit SSO anmelden" in german.text


def test_sso_never_engages_the_auth_none_host_rules(home, idp):
    """#217 added a local-Host check to the *auth=none* Ledger path. SSO requires auth=key, so a
    non-local Host can never reach a session: the page refuses the Host, the login screen never
    renders an SSO button, and no /ledger/auth/* route is served in that mode."""
    settings = make_settings(home, idp, HERMCP_LEDGER_AUTH="none",
                             HERMCP_ALLOWED_HOSTS="hermcp.test")
    assert "HERMCP_LEDGER_AUTH=key" in ledger_sso_error(settings)
    app = make_app(settings)
    br = browser(app)
    denied = br.get("/ledger", headers={"Host": "public.example"})
    assert denied.status_code == 403                      # #217's Host gate, unchanged
    assert "/ledger/auth/login" not in denied.text
    assert "/ledger/auth/login" not in br.get("/ledger", headers={"Host": "hermcp.test"}).text
    # no session boundary in this mode: the cookie alone authenticates, so nothing to exchange
    assert br.get("/ledger/auth/callback?code=x&state=y",
                  headers={"Host": "hermcp.test"}).status_code in (401, 403, 404)


def test_secret_set_cannot_configure_the_sso_boundary():
    """#219: every HERMCP_*/HERMES_DASHBOARD_* name is refused by secret_set, so the SSO settings
    are owner-set on the host only. A key — even an admin one — can never turn SSO on or point it
    at another issuer, which is exactly the property the boundary relies on."""
    from hermcp.config_policy import authorize_secret

    class Ctx:
        access = "admin"

    for name in ("HERMCP_LEDGER_SSO", "HERMCP_OIDC_LABEL", "HERMCP_LEDGER_OIDC_IDENTITIES",
                 "HERMES_DASHBOARD_OIDC_ISSUER", "HERMES_DASHBOARD_OIDC_CLIENT_ID"):
        with pytest.raises(Exception):
            authorize_secret(Ctx(), name, "x")


def test_forged_session_cookie(home, idp):
    settings = make_settings(home, idp)
    rec, _ = seed_key(settings)
    br = browser(make_app(settings))
    br.cookies.set(ledger_sso.SESSION_COOKIE, rec.id + "." + "0" * 32, path="/ledger")
    assert br.get("/ledger").status_code == 401
    assert br.get("/ledger/overview").status_code == 401


@pytest.mark.parametrize("env,state,sentence", [
    ({"HERMCP_LEDGER_SSO": "0"}, "off", "not switched on"),
    ({"HERMCP_LEDGER_OIDC_IDENTITIES": ""}, "setup", "not fully set up"),
])
def test_login_screen_says_why_there_is_no_sso(home, idp, env, state, sentence):
    """Off and half-configured are different problems; neither is "temporarily unavailable",
    and the page never names the setting."""
    settings = make_settings(home, idp, **env)
    seed_key(settings)
    app = make_app(settings)
    assert app.ledger_sso.state == state
    br = browser(app)
    page = br.get("/ledger")
    assert sentence in page.text
    assert "temporarily" not in page.text and "HERMCP_" not in page.text
    refused = br.get("/ledger/auth/callback?code=x&state=y")
    assert refused.status_code == 404 and sentence in refused.text
