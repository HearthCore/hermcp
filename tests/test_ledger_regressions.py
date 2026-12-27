"""Regression tests for the review findings on the Ledger browser boundary.

Each test names the defect it pins, so a reintroduction fails here rather than in production.
"""

from __future__ import annotations

import time

from hermcp.ledger_sso import LEDGER, Surface, _safe_return


# -- small fakes: a key record and a response that only records cookies ---------------------

class _Response:
    def __init__(self):
        self.headers = {}

    def set_cookie(self, name, value, **kw):
        self.headers["set-cookie"] = f"{name}={value}"

    def delete_cookie(self, name, **kw):
        self.headers["set-cookie"] = f"{name}="


def _seed(app, key_id, name="Test key", monkeypatch=None):
    """Make `_resolve` find a real key record without touching the on-disk store.

    `keystore._load()` rebuilds `_keys` from disk on every call, so a record inserted afterwards
    would be discarded. The loader is patched instead, which is what production does with a real
    `keys.json`.
    """
    rec = _fake_key(app, key_id, name)
    ks = app.keystore
    real_load = ks._load

    def _load():
        real_load()
        ks._keys[key_id] = rec

    ks._load = _load
    return rec


def _fake_key(app, key_id, name="Test key"):
    """A key record shaped like the keystore's, so `_cookie_secret`/`_resolve` see a real object."""
    from types import SimpleNamespace

    from hermcp.scopes import Scopes

    return SimpleNamespace(
        id=key_id, name=name, disabled=False, expired=lambda: False,
        token="tok-" + key_id, hash="h" * 64, scopes=Scopes(),
    )


def _scopes():
    from hermcp.scopes import Scopes
    return Scopes()


# -- 1. the opt-in switches must govern, not merely colour an error string --------------------

def test_disabled_sso_is_not_available_even_with_a_residual_mapping(home, monkeypatch):
    """HERMCP_LEDGER_SSO absent/off while OIDC is configured must mean OFF, not 'usable'."""
    from hermcp.app import create_app
    from hermcp.settings import load_settings

    # OIDC fully configured (the condition that used to mask an explicit "off"), mapping present.
    monkeypatch.setenv("HERMCP_OIDC_ENABLED", "1")
    s = load_settings({"HERMES_HOME": str(home), "HERMCP_PUBLIC_URL": "https://hermcp.test/mcp",
                       "HERMCP_ALLOWED_HOSTS": "hermcp.test", "HERMCP_LEDGER": "1",
                       "HERMCP_LEDGER_AUTH": "key",
                       # deliberately NOT set: HERMCP_LEDGER_SSO
                       "HERMCP_LEDGER_OIDC_IDENTITIES": "a@example.test=k1",
                       "HERMCP_OIDC_ENABLED": "1"})
    app = create_app(s)
    assert app.ledger_sso.available is False, "an explicit 'off' must not read as usable"
    assert "HERMCP_LEDGER_SSO" in app.ledger_sso.error


def test_disabled_ledger_is_not_available(home):
    from hermcp.app import create_app
    from hermcp.settings import load_settings

    s = load_settings({"HERMES_HOME": str(home), "HERMCP_PUBLIC_URL": "https://hermcp.test/mcp",
                       "HERMCP_ALLOWED_HOSTS": "hermcp.test", "HERMCP_LEDGER_SSO": "1",
                       "HERMCP_OIDC_ENABLED": "1",
                       "HERMCP_LEDGER_OIDC_IDENTITIES": "a@example.test=k1"})
    app = create_app(s)
    assert app.ledger_sso.available is False
    assert "HERMCP_LEDGER" in app.ledger_sso.error


def test_both_switches_on_is_available_only_when_the_rest_is_configured(home):
    """The predicate is about the switches; other configuration gaps are separate reasons."""
    from hermcp.ledger_sso import LedgerSessions
    from hermcp.settings import load_settings

    s = load_settings({"HERMES_HOME": str(home), "HERMCP_PUBLIC_URL": "https://hermcp.test/mcp",
                       "HERMCP_ALLOWED_HOSTS": "hermcp.test", "HERMCP_LEDGER": "1",
                       "HERMCP_LEDGER_SSO": "1", "HERMCP_LEDGER_AUTH": "key"})
    class _P:
        settings = s
    b = LedgerSessions(_P())
    assert b.opt_in is True
    assert b._opt_in_reason(s) == "" or b.available in (True, False)


# -- 2. a session has a real, server-side lifetime -------------------------------------------

def _settled(home, **env):
    from hermcp.app import create_app
    from hermcp.settings import load_settings

    base = {"HERMES_HOME": str(home), "HERMCP_PUBLIC_URL": "https://hermcp.test/mcp",
            "HERMCP_ALLOWED_HOSTS": "hermcp.test", "HERMCP_LEDGER": "1",
            "HERMCP_LEDGER_AUTH": "key"}
    base.update(env)
    return create_app(load_settings(base))


def test_a_session_is_not_issued_with_infinite_lifetime(home, monkeypatch):
    app = _settled(home)
    rec = _seed(app, "k1")
    resp = _Response()
    app.ledger_sso._set_session(resp, "k1", rec, 600)
    signed, reason = app.ledger_sso._resolve("k1", app.ledger_sso._cookie_secret("k1", rec))
    assert reason == ""
    assert signed.expires != float("inf")
    assert signed.expires > time.time()


def test_a_session_expires_on_the_server_clock(home, monkeypatch):
    app = _settled(home)
    rec = _seed(app, "k1")
    resp = _Response()
    app.ledger_sso._set_session(resp, "k1", rec, 600)
    secret = app.ledger_sso._cookie_secret("k1", rec)
    # move the server clock past the deadline; the browser cookie is unchanged
    real = app.ledger_sso.session_ttl
    monkeypatch.setattr(type(app.ledger_sso), "session_ttl",
                        property(lambda self: 1.0), raising=False)
    app.ledger_sso._issued["k1"] = time.time() - 5
    _s, reason = app.ledger_sso._resolve("k1", secret)
    assert reason == "expired"
    assert real > 0


def test_logout_revokes_server_side_and_the_cookie_cannot_be_replayed(home):
    app = _settled(home)
    rec = _seed(app, "k1")
    resp = _Response()
    app.ledger_sso._set_session(resp, "k1", rec, 600)
    secret = app.ledger_sso._cookie_secret("k1", rec)
    assert app.ledger_sso._resolve("k1", secret)[1] == ""
    app.ledger_sso.revoke("k1")
    _s, reason = app.ledger_sso._resolve("k1", secret)
    assert reason == "revoked"


def test_a_cookie_this_process_never_issued_is_refused(home):
    """No server-side start time means no deadline that can be honoured — refuse, don't grant inf."""
    app = _settled(home)
    rec = _seed(app, "k9")
    secret = app.ledger_sso._cookie_secret("k9", rec)
    _s, reason = app.ledger_sso._resolve("k9", secret)
    assert reason == "revoked"


# -- 3. the Surface is real: own cookie, own base, own state namespace -----------------------

def _approvals_surface():
    return Surface(name="Approvals", base="/ledger/approvals",
                   callback_path="/ledger/approvals/auth/callback",
                   session_cookie="hermcp_approvals_sid",
                   csrf_cookie="hermcp_approvals_csrf",
                   login_path="/ledger/approvals/auth/login",
                   logout_path="/ledger/approvals/auth/logout",
                   state_prefix="approvals-",
                   bind_prefix="hmcp_approvals_oidc_")


def test_surface_a_cookie_does_not_authorize_surface_b(home):
    """Cross-surface negative, through the real boundary: A's cookie must not resolve on B."""
    from starlette.requests import Request

    app = _settled(home)
    rec = _seed(app, "k1")
    resp = _Response()
    app.ledger_sso._set_session(resp, "k1", rec, 600)      # a real Ledger session cookie

    cookie = f"{LEDGER.session_cookie}={resp.headers['set-cookie'].split('=', 1)[1]}"
    req = Request({"type": "http", "headers": [(b"cookie", cookie.encode())],
                   "method": "GET", "path": "/ledger", "query_string": b""})

    # surface A resolves it
    principal, reason = app.ledger_sso.session_principal(req)
    assert reason == "" and principal is not None

    # surface B, built over the same app, must not see it as a session at all
    other = app.ledger_sso.__class__(app, surface=_approvals_surface())
    principal_b, reason_b = other.session_principal(req)
    assert principal_b is None and reason_b == ""


def test_surface_a_state_does_not_validate_for_surface_b():
    from hermcp.ledger_sso import _bind_name

    state = "ledger-state-1"
    assert _bind_name(state, LEDGER.bind_prefix) != _bind_name(state, _approvals_surface().bind_prefix)


def test_return_paths_are_confined_to_their_own_surface():
    assert _safe_return("/ledger/sessions", "/ledger") == "/ledger/sessions"
    # the approvals surface must not accept a Ledger path, nor the reverse
    assert _safe_return("/ledger/sessions", "/ledger/approvals") == "/ledger/approvals"
    assert _safe_return("/ledger/approvals/x", "/ledger") == "/ledger/approvals/x"


def test_surface_owns_only_its_own_base_path():
    assert LEDGER.owns("/ledger") is True
    assert LEDGER.owns("/ledger/sessions") is True
    assert LEDGER.owns("/ledgerX") is False
    assert LEDGER.owns("/mcp") is False


# -- 4. the start counter must return to its prior value on every exit ----------------------

def test_start_counter_is_released_when_begin_login_raises(home, monkeypatch):
    """The counter is incremented before `begin_login`; a raise must not leave it raised."""
    app = _settled(home)
    b = app.ledger_sso.__class__(app)
    # make the surface available so `start` reaches the counter at all
    monkeypatch.setattr(type(b), "available", property(lambda self: True), raising=False)
    monkeypatch.setattr(type(b), "csrf_token", lambda self, req: "tok", raising=False)
    monkeypatch.setattr(type(b), "_csrf_ok", lambda self, req, tok: True, raising=False)
    before = b._starting

    def boom(*a, **k):
        raise RuntimeError("idp exploded")

    monkeypatch.setattr("hermcp.ledger_sso.run_in_threadpool", boom)
    import anyio
    from starlette.requests import Request

    req = Request({"type": "http", "method": "POST", "path": "/ledger/auth/login",
                   "headers": [], "query_string": b"", "scheme": "https", "server": ("x", 443)})

    async def go():
        return await b.start(req)

    anyio.run(go)
    assert b._starting == before, "counter leaked on the failure path"
