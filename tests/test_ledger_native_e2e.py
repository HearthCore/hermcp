"""#207 end-to-end: a handoff-minted session is a real Ledger session, and dies like one.

The unit tests prove the refusals. These prove the *success* path is not a private side door: the
cookie it sets is resolved by #206's own session code and opens the actual page, and turning the
policy off invalidates every native session on its next request.
"""

from __future__ import annotations

from hermcp import ledger_native
from hermcp.client_ip import ClientInfo
from hermcp.app import create_app
from hermcp.settings import load_settings

ORIGIN = "https://hermcp.test"
PUBLIC = ORIGIN + "/mcp"


def _settings(home, **env):
    base = {"HERMES_HOME": str(home), "HERMCP_PUBLIC_URL": PUBLIC,
            "HERMCP_ALLOWED_HOSTS": "hermcp.test", "HERMCP_LEDGER": "1",
            "HERMCP_LEDGER_AUTH": "key", "HERMCP_LEDGER_NATIVE_HANDOFF": "1"}
    base.update(env)
    return load_settings(base)


class Native:
    """A native request: the gateway has already redeemed the ticket into request.state."""

    def __init__(self, app, grant):
        from starlette.testclient import TestClient
        self.app = app
        self.grant = grant
        self.raw = TestClient(app.app, base_url=ORIGIN, follow_redirects=False,
                             raise_server_exceptions=False)
        self.raw.__enter__()

    def handoff(self, principal_id="/srv/hermes/profiles/default"):
        """Run the handoff as the gateway would: state set first, then the plugin's own code."""
        sessions = self.app.ledger_sso
        from starlette.responses import Response as _R

        class _Resp(_R):
            pass
        resp = _Resp()
        principal = ledger_native.read_only_principal(self.app, principal_id)
        sessions.set_native_session(resp, principal)
        cookie = resp.headers.get("set-cookie", "")
        if cookie:
            name, _, rest = cookie.partition("=")
            value = rest.split(";")[0]
            self.raw.cookies.set(name.strip(), value)
        return cookie


def _app(home, **env):
    app = create_app(_settings(home, **env))
    app.client_info = lambda req: ClientInfo(ip="127.0.0.1", peer="127.0.0.1", proto="https",
                                             trusted=False)
    return app


def test_a_native_session_opens_the_real_ledger_page(home):
    app = _app(home)
    native = Native(app, None)
    cookie = native.handoff()
    assert "hermcp_ledger_sid" in cookie
    page = native.raw.get("/ledger")
    assert page.status_code == 200, page.text[:400]
    # The page is served and is the real Ledger shell (its title and nav), not the login screen.
    assert "Ledger" in page.text
    assert 'id="nav"' in page.text


def test_the_native_session_cookie_is_http_only_and_scoped(home):
    app = _app(home)
    native = Native(app, None)
    cookie = native.handoff().lower()
    assert "httponly" in cookie
    assert "secure" in cookie
    assert "samesite=lax" in cookie
    assert "path=/ledger" in cookie


def test_a_native_session_is_not_a_key_and_cannot_read_as_one(home):
    app = _app(home)
    native = Native(app, None)
    native.handoff()
    principal, reason = app.ledger_sso.session_principal(
        _req(native.raw, "/ledger"), native_ok=True, sso_ok=app.ledger_sso.available)
    assert reason == ""
    assert principal is not None
    assert principal.scopes.access == "read"
    assert str(principal.id).startswith("native:")


def test_turning_the_policy_off_ends_every_native_session(home):
    """Same revocation shape as a key: the next request is refused, no re-login needed to see it."""
    app = _app(home)
    native = Native(app, None)
    native.handoff()
    assert native.raw.get("/ledger").status_code == 200
    app.settings.ledger_native_handoff = False
    after = native.raw.get("/ledger")
    # Refused on the very next request: the policy is re-checked, not cached in the cookie.
    assert after.status_code == 401
    assert 'name="key"' in after.text          # the ordinary login screen, key path intact


def test_a_forged_native_cookie_is_refused(home):
    app = _app(home)
    native = Native(app, None)
    native.handoff()
    native.raw.cookies.set("hermcp_ledger_sid", "native:someone.deadbeef")
    assert native.raw.get("/ledger").status_code == 401


def _req(client, path):
    """A request object carrying the client's cookies, for calling the boundary directly."""
    from starlette.requests import Request

    scope = {"type": "http", "method": "GET", "path": path,
             "headers": [(b"cookie", "; ".join(f"{k}={v}" for k, v in client.cookies.items())
                          .encode())] if client.cookies else [],
             "query_string": b"", "scheme": "https", "server": ("hermcp.test", 443)}
    return Request(scope)
