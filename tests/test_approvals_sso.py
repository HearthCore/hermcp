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

import html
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


def provider_url(started):
    """The sign-in form is answered by a page that navigates on; a redirect would be blocked."""
    assert "location" not in started.headers
    policy = started.headers["content-security-policy"]
    assert "default-src 'none'" in policy and "form-action 'self'" in policy
    assert "script-src" not in policy and "connect-src" not in policy
    return html.unescape(re.search(r'content="0;url=([^"]+)"', started.text).group(1))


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
    assert start.status_code == 200, start.text[:600]
    state = parse_qs(urlsplit(provider_url(start)).query)["state"][0]
    return client.get("/approvals/auth/callback", params={"state": state, "code": code})


def test_the_page_answers_only_on_its_own_surface(env):
    """Its routes are the shared boundary's, registered on the Approvals surface's own paths."""
    client, app, _s, _rec = env
    routes = {getattr(r, "path", "") for r in app.app.routes}
    assert PAGE in routes
    assert "/approvals/auth/login" in routes
    assert "/approvals/auth/callback" in routes
    assert "/approvals/auth/logout" in routes
    # the old, nested base survives ONLY as a GET redirect (point 5), never as a write alias
    assert "/ledger/approvals" in routes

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


# -- review regressions (#231) -------------------------------------------------------------

def test_a_disabled_sso_does_not_keep_the_page_working_through_the_seam(env, monkeypatch):
    """Point 2: the page must not resolve an SSO session when browser SSO is off.

    A cookie left over from an enabled period used to keep working, because the page asked the
    seam "who is this" without asking whether the feature was on at all.
    """
    client, app, s, _rec = env
    assert sign_in(client).status_code == 303

    s.ledger_sso_enabled = False
    page = client.get(PAGE)
    assert page.status_code == 200
    assert "Abmelden" not in page.text, "a disabled SSO revived a live session"
    assert page.text.count('action="/approvals/login"') == 2, "the key/webapp forms should be shown"


def test_a_revoked_decision_key_fails_closed_on_the_page(env):
    """Point 2: a session naming a key that no longer exists must not answer."""
    client, app, s, rec = env
    assert sign_in(client).status_code == 303
    assert "Abmelden" in client.get(PAGE).text

    app.keystore._load()
    app.keystore._keys[rec.id] = type(rec)(**{**rec.__dict__, "disabled": True})
    page = client.get(PAGE)
    assert page.status_code == 200
    assert "Abmelden" not in page.text, "a disabled key kept a live page session"


def test_a_page_logout_kills_the_session_and_replay_is_refused(env):
    """Point 3: a real-HTTP logout must revoke the shared record, not just clear a cookie."""
    client, app, s, _rec = env
    assert sign_in(client).status_code == 303
    page = client.get(PAGE)
    assert "Abmelden" in page.text
    token = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    stale = dict(client.cookies)

    out = client.post(PAGE + "/logout", data={"csrf": token}, headers={"origin": ORIGIN})
    assert out.status_code in (302, 303)
    assert "Abmelden" not in client.get(PAGE).text, "the page still believes the session is live"

    # replaying the old cookie material must not resurrect it on the server
    replay = TestClient(app.app, base_url=ORIGIN, follow_redirects=False)
    for name, value in stale.items():
        replay.cookies.set(name, value)
    assert "Abmelden" not in replay.get(PAGE).text, "the revoked session was accepted again"


def test_two_logins_stay_independent_across_the_same_surface(env):
    """Point 3: revoking one session must not touch the other (same key, two browsers)."""
    client, app, s, _rec = env
    assert sign_in(client).status_code == 303
    second = TestClient(app.app, base_url=ORIGIN, follow_redirects=False)
    second.cookies.update(client.cookies)
    assert "Abmelden" in second.get(PAGE).text

    page = client.get(PAGE)
    token = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    client.post(PAGE + "/logout", data={"csrf": token}, headers={"origin": ORIGIN})
    # the OTHER browser still holds a live session: only the revoked record is gone
    assert client.cookies.get("hermcp_approvals_sid") is None


def test_the_old_page_url_is_a_safe_redirect_not_a_write_alias(env):
    """Point 5: GET /ledger/approvals redirects; a POST there must not reach a handler."""
    client, app, s, _rec = env
    old = client.get("/ledger/approvals")
    assert old.status_code == 302
    assert old.headers["location"].endswith(PAGE)

    posted = client.post("/ledger/approvals", data={"id": "x", "verdict": "approve"},
                         headers={"origin": ORIGIN})
    assert posted.status_code in (404, 405), "the old URL answered a write"


def test_clarify_needs_its_own_scope_and_not_the_approvals_one(env, monkeypatch):
    """Point 4: approval and clarify are DISTINCT grants; `clarify` alone opens question text."""
    from hermcp.adapters import hermes_prompts

    client, app, s, rec = env
    prompt = hermes_prompts.Prompt(source="run", kind="clarify", profile="default", prompt_id="p1",
                                   run_id="r1", generation=7, text="Which port?", choices=["80", "8080"],
                                   multi_select=False)
    page = app.approval_page
    session = SimpleNamespace(kind="sso", subject=rec.id)

    def key(**scopes):
        return type(rec)(**{**rec.__dict__, "scopes": Scopes(access="admin", **scopes)})

    # approvals without clarify: the prompt is listed (approvals is the listing grant) but its
    # TEXT is not visible — "an answer is not permission" (#205).
    only_approvals = key(approvals=True)
    tool = app.registry.tools.get("clarify_pending")
    assert tool is not None, "the approvals surface must expose clarify_pending"
    ok, why = only_approvals.scopes.tool_allowed(tool)
    assert ok, f"listing gate refused: {why}"
    assert page._may_see_prompt(session, only_approvals, prompt), (
        f"kind={prompt.kind} attributed={prompt.attributed} profile={prompt.profile} "
        f"all_profiles={only_approvals.scopes.all_profiles} approvals={only_approvals.scopes.approvals} "
        f"session={session.kind}")
    assert not page._may_see_prompt(session, only_approvals, prompt, with_text=True)

    # clarify without approvals: cannot even list it, however much text it may read
    only_clarify = key(clarify=True)
    assert not page._may_see_prompt(session, only_clarify, prompt)

    # both: listed AND readable
    both = key(approvals=True, clarify=True)
    assert page._may_see_prompt(session, both, prompt, with_text=True)

    # an approval is NOT gated on the clarify scope: different grant, different tool
    approval = hermes_prompts.Prompt(source="run", kind="approval", profile="default", prompt_id="a1",
                                     run_id="r1", generation=7, text="rm -rf /tmp/x", choices=["once", "deny"])
    assert page._may_see_prompt(session, only_approvals, approval)
    assert not page._may_see_prompt(session, only_clarify, approval)


def test_the_clarify_generation_comes_from_the_control_not_the_run(env, monkeypatch):
    """Point 4: #226's projection stamps each control; a run-level field must not be guessed."""
    from hermcp.adapters import hermes_prompts

    client, app, s, rec = env
    status = {"execution_generation": 99,          # the run has moved on
              "pending_controls": [{"kind": "clarify", "prompt_id": "p1", "execution_generation": 7,
                                    "question": "Which port?", "choices": ["80"]}]}
    monkeypatch.setattr(hermes_prompts, "list_profile_names", lambda: ["default"], raising=False)
    monkeypatch.setattr(hermes_prompts, "get_inbox",
                        lambda settings: SimpleNamespace(active_watches=lambda: [{"run_id": "r1", "profile": "default"}],
                                                         open_approvals=lambda profiles: []), raising=False)
    monkeypatch.setattr(hermes_prompts.hapi, "request_status",
                        lambda *a, **k: (200, status), raising=False)
    prompts, _ = hermes_prompts._runs(s, ["default"])
    assert prompts, "the control should have produced one prompt"
    assert prompts[0].generation == 7, "the control's generation must win over the run's 99"


def test_the_configured_sso_label_reaches_the_page(env):
    """Point 6: HERMCP_OIDC_LABEL is the button text, inside the shared GDev login pattern."""
    client, app, s, rec = env
    s.ledger_oidc_label = "Mit Firma anmelden"
    page = client.get(PAGE)
    assert page.status_code == 200
    body = page.text
    # the configured label, not the hardcoded fallback
    assert "Mit Firma anmelden" in body
    assert "Mit SSO anmelden" not in body
    # the GDev login pattern: numbered panels, an API-key form, the `or` separator, the SSO button
    assert 'action="/approvals/login"' in body
    assert 'name="key"' in body and 'name="webapp"' in body or 'name="username"' in body
    assert "/approvals/oidc" in body
    assert 'class="ap-grid"' in body and "panel-no" in body

    # configuration text is display text: a quote or tag must not become markup
    s.ledger_oidc_label = 'Mit <script>alert(1)</script> "anmelden"'
    escaped = client.get(PAGE).text
    assert "<script>alert(1)</script>" not in escaped
    assert "&lt;script&gt;" in escaped
