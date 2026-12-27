"""#207 acceptance: the native handoff opens the Ledger only after server-side validation.

Every test here is a *refusal* test except the two happy paths. That is the point: the value of
this feature is entirely in what it will not do.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermcp import ledger_native


def _app(settings, sessions):
    ledger_native.publish(settings, sessions)
    import importlib.util
    import sys
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermcp_dashboard_plugin_hermcp_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    app = FastAPI()
    app.include_router(mod.router, prefix="/api/plugins/hermcp")
    return app


class FakeSessions:
    """Records whether a session was handed out, and to whom."""

    def __init__(self):
        self.minted = []

    def set_native_session(self, response, principal):
        self.minted.append(principal)
        response.set_cookie("hermcp_ledger_sid", "sid.secret", httponly=True, secure=True)


class Settings:
    """Only the fields the handoff policy reads."""

    def __init__(self, **kw):
        self.ledger = True
        self.ledger_auth = "key"
        self.ledger_native_handoff = True
        for k, v in kw.items():
            setattr(self, k, v)


GRANT = {"instance_id": "i", "profile_id": "/srv/hermes/profiles/default",
         "subject": "user@example", "purpose": "native-http",
         "capabilities": frozenset({"http:owner"}), "scope": "profile"}


def _grant(**over):
    g = dict(GRANT)
    g.update(over)
    return g


def _client(app, grant):
    client = TestClient(app)

    if grant is not None:
        @app.middleware("http")
        async def _stamp(request, call_next):
            request.state.native_http_principal = grant
            return await call_next(request)
    return client


@pytest.fixture()
def sessions():
    s = FakeSessions()
    ledger_native.Exchanges().clear()
    return s


def test_anonymous_request_is_refused_and_opens_nothing(sessions):
    """No grant: 401, no cookie, no session. The issue's 'no unauthenticated bypass'."""
    app = _app(Settings(), sessions)
    got = TestClient(app).get("/api/plugins/hermcp/handoff")
    assert got.status_code == 401
    assert "hermcp_ledger_sid" not in "; ".join(got.headers.get_list("set-cookie"))
    assert sessions.minted == []


def test_a_verified_grant_opens_the_ledger_read_only(sessions):
    app = _app(Settings(), sessions)
    got = _client(app, _grant()).get("/api/plugins/hermcp/handoff")
    assert got.status_code == 200
    assert got.json()["read_only"] is True
    assert got.json()["profiles"] == "all"
    assert len(sessions.minted) == 1
    principal = sessions.minted[0]
    # never admin, never write, never a key
    assert principal.scopes.access == "read"
    assert principal.scopes.secrets_write is False
    assert principal.scopes.dangerous is False
    assert principal.scopes.decide_requests is False
    assert principal.scopes.approvals_always is False
    assert str(principal.id).startswith("native:")


def test_handoff_off_by_policy_is_refused(sessions):
    app = _app(Settings(ledger_native_handoff=False), sessions)
    got = _client(app, _grant()).get("/api/plugins/hermcp/handoff")
    assert got.status_code == 403
    assert sessions.minted == []


def test_handoff_needs_the_key_login_mode(sessions):
    app = _app(Settings(ledger_auth="none"), sessions)
    got = _client(app, _grant()).get("/api/plugins/hermcp/handoff")
    assert got.status_code == 403
    assert sessions.minted == []


def test_handoff_needs_the_ledger_page(sessions):
    app = _app(Settings(ledger=False), sessions)
    got = _client(app, _grant()).get("/api/plugins/hermcp/handoff")
    assert got.status_code == 403
    assert sessions.minted == []


@pytest.mark.parametrize("over", [
    {"purpose": "interactive"},                       # a chat ticket, not a native http grant
    {"capabilities": frozenset({"session:read"})},    # right purpose, wrong capability
    {"profile_id": ""},                               # names no profile
    {"subject": ""},                                  # names no subject
])
def test_a_grant_that_is_not_a_native_owner_opens_nothing(sessions, over):
    app = _app(Settings(), sessions)
    got = _client(app, _grant(**over)).get("/api/plugins/hermcp/handoff")
    assert got.status_code == 403
    assert sessions.minted == []


def test_a_replayed_grant_does_not_mint_a_second_browser(sessions):
    app = _app(Settings(), sessions)
    client = _client(app, _grant())
    first = client.get("/api/plugins/hermcp/handoff")
    second = client.get("/api/plugins/hermcp/handoff")
    assert first.status_code == 200
    assert second.status_code == 409
    assert len(sessions.minted) == 1


def test_a_different_grant_is_not_blocked_by_the_replay_guard(sessions):
    """The replay guard is keyed on the grant, not on the client: a real second app still works."""
    app = _app(Settings(), sessions)
    client = _client(app, _grant())
    assert client.get("/api/plugins/hermcp/handoff").status_code == 200
    app2 = _app(Settings(), sessions)
    other = _client(app2, _grant(subject="other@example"))
    assert other.get("/api/plugins/hermcp/handoff").status_code == 200
    assert len(sessions.minted) == 2


def test_nothing_about_the_grant_reaches_the_response_body(sessions):
    """No profile path, no subject, no ticket: the body says what happened, not who the user is."""
    app = _app(Settings(), sessions)
    got = _client(app, _grant()).get("/api/plugins/hermcp/handoff")
    body = got.text
    assert "/srv/hermes" not in body
    assert "user@example" not in body
    assert "native-http" not in body
    assert got.headers.get("cache-control") == "no-store"


def test_status_names_no_identity_and_needs_no_session(sessions):
    app = _app(Settings(), sessions)
    anon = TestClient(app).get("/api/plugins/hermcp/status")
    assert anon.status_code == 200
    assert anon.json()["enabled"] is True
    assert anon.json()["native_session"] is False
    assert "subject" not in anon.json() and "profile" not in anon.json()
    assert sessions.minted == []


def test_status_is_honest_when_the_handoff_is_off(sessions):
    app = _app(Settings(ledger_native_handoff=False), sessions)
    got = TestClient(app).get("/api/plugins/hermcp/status")
    assert got.json()["enabled"] is False
    assert "HERMCP_LEDGER_NATIVE_HANDOFF" in got.json()["reason"]


def test_the_plugin_does_not_read_the_ticket_header_itself(sessions):
    """A header the gateway did not redeem must not authenticate anything.

    This is the spoofing test: the plugin's authority is ``request.state``, set by the gateway's
    middleware after a real redemption. A raw header on a request without that state is simply
    an anonymous request.
    """
    app = _app(Settings(), sessions)
    got = TestClient(app).get("/api/plugins/hermcp/handoff",
                              headers={"x-hermes-gateway-ticket": "a-ticket-I-made-up"})
    assert got.status_code == 401
    assert sessions.minted == []


def test_a_forged_state_grant_is_still_only_read_only(sessions):
    """Even someone who can set request.state cannot escalate: the principal is built, not inherited."""
    app = _app(Settings(), sessions)
    got = _client(app, _grant(capabilities=frozenset({"http:owner", "session:control"}))).get(
        "/api/plugins/hermcp/handoff")
    assert got.status_code == 200
    assert sessions.minted[0].scopes.access == "read"
    assert sessions.minted[0].scopes.dangerous is False
