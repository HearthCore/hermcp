"""#228 acceptance: the two opt-ins are independent, and the principal lives in the bounded store.

Three concerns, three negatives:

1. a disabled browser SSO is not revived by turning the native handoff on
2. a native session is not resolvable when the handoff is off, even with SSO on
3. the native principal is part of the session record, so revoking the record kills it, and the
   profile it acts for is the one the record was issued for rather than one passed in
"""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from hermcp.app import create_app
from hermcp.settings import load_settings

ISSUER, SUBJECT = "https://idp.test", "sub-1"
_MAP_JSON = ('[{"issuer": "%s", "subject": "%s", "key_id": "k1"}]' % (ISSUER, SUBJECT))
ORIGIN = "https://hermcp.test"
PUBLIC = ORIGIN + "/mcp"


def _settings(home, **env):
    base = {"HERMES_HOME": str(home), "HERMCP_PUBLIC_URL": PUBLIC,
            "HERMCP_ALLOWED_HOSTS": "hermcp.test", "HERMCP_LEDGER": "1",
            "HERMCP_LEDGER_AUTH": "key"}
    base.update(env)
    return load_settings(base)


def _app(home, **env):
    return create_app(_settings(home, **env))


class _Principal:
    def __init__(self, pid="/srv/hermes/profiles/default"):
        self.id = pid


def test_native_on_does_not_revive_a_disabled_sso(home):
    """SSO off + handoff on: an SSO cookie must not resolve just because a cookie was presented."""
    # `HERMCP_OIDC_ENABLED` is on because the identity map is only parsed then; the *Ledger browser
    # SSO* opt-in (`HERMCP_LEDGER_SSO`) stays off, and that is the switch under test.
    app = _app(home, HERMCP_LEDGER_NATIVE_HANDOFF="1", HERMCP_OIDC_ENABLED="1",
               HERMCP_LEDGER_OIDC_IDENTITIES=_MAP_JSON)
    assert app.ledger_sso.available is False

    # Forge the shape a real SSO cookie has: a valid record whose KEY is entirely healthy, so the
    # only thing that can refuse it is the disabled-SSO guard under test. Without the key present
    # the keystore check would revoke it first and this test would pass for the wrong reason.
    key = _seed_key(app, "k1")
    from hermcp.ledger_sso import _fp
    rec = app.ledger_sso._issue("k1", _fp(key), "k1", issuer=ISSUER,
                                subject=SUBJECT, max_age=600)
    cookie = f"{rec.sid}.{rec.secret}"
    client = TestClient(app.app, base_url=ORIGIN, follow_redirects=False,
                        raise_server_exceptions=False)
    client.cookies.set(app.ledger_sso.surface.session_cookie, cookie)

    principal, reason = app.ledger_sso.session_principal(
        _req(app, cookie), native_ok=True, sso_ok=app.ledger_sso.available)
    assert principal is None, "a disabled SSO was revived by the native opt-in"
    assert reason == "revoked"


def test_native_off_refuses_a_native_session_even_with_sso_on(home, idp):
    """Handoff off + SSO on: a native record must be refused, not resolved because SSO is up."""
    app = _app(home, **_sso_env(idp))
    assert app.ledger_sso.available is True, app.ledger_sso.error

    rec = app.ledger_sso._issue("", "", "default", native=True,
                                max_age=600, principal_id="/srv/hermes/profiles/default")
    assert rec.native is True

    # Two independent refusals must both hold, and the test names BOTH so neither can hide the
    # other: the caller's measured "handoff is off" (native_ok) and the seam's own policy check.
    assert app.ledger_sso._resolve(rec.sid, rec.secret, native_ok=False) == (None, "revoked"), \
        "the native opt-in must be enforced by the caller's measured flag"

    # And the seam's own policy gate refuses it too, so a caller that forgets the flag (or a
    # default that drifts to True) still cannot resolve a native session while the handoff is off.
    import hermcp.ledger_native as ln
    assert ln.policy_error(app.settings), "the handoff must read as off"
    assert app.ledger_sso._resolve_native(rec) == (None, "revoked")


def test_the_native_principal_lives_in_the_bounded_record_and_dies_with_it(home):
    """No side table: revoking the record is the only revocation needed, and it works."""
    app = _app(home, HERMCP_LEDGER_NATIVE_HANDOFF="1")
    sessions = app.ledger_sso

    response = _resp()
    sessions.set_native_session(response, _Principal("/srv/hermes/profiles/default"))

    recs = list(sessions._sessions.values())
    assert len(recs) == 1
    rec = recs[0]
    # the identity is IN the record ...
    assert rec.principal_id == "/srv/hermes/profiles/default"
    # ... and there is no side table that would outlive it
    assert not hasattr(sessions, "_native_ids")

    cookie = f"{rec.sid}.{rec.secret}"
    assert sessions.session_principal(_req(app, cookie), native_ok=True,
                                              sso_ok=sessions.available)[0] is not None

    # A record whose identity is missing has no authority at all - the check reads the RECORD,
    # so there is nothing in a side table that could still name a principal.
    import dataclasses
    blank = dataclasses.replace(rec, sid="blank-sid", principal_id="")
    sessions._sessions[blank.sid] = blank
    assert sessions._resolve_native(blank) == (None, "revoked"), \
        "a native record without a principal identity was accepted"

    # revoking the record ends it; nothing else has to be cleaned up
    sessions.revoke(rec.sid)
    assert sessions.session_principal(_req(app, cookie), native_ok=True,
                                              sso_ok=sessions.available)[0] is None


def test_a_native_session_expires_with_its_record_not_a_separate_clock(home):
    """The lifetime is the record's, so pruning the record ends the session."""
    import time as _t
    app = _app(home, HERMCP_LEDGER_NATIVE_HANDOFF="1")
    sessions = app.ledger_sso
    response = _resp()
    sessions.set_native_session(response, _Principal())
    rec = list(sessions._sessions.values())[0]
    cookie = f"{rec.sid}.{rec.secret}"

    # The record is the clock: replace it with one already past its deadline (records are
    # immutable by design, so this is the store's own replacement, not a field poke).
    import dataclasses
    sessions._sessions[rec.sid] = dataclasses.replace(rec, expires=_t.time() - 1)
    assert sessions.session_principal(_req(app, cookie), native_ok=True,
                                              sso_ok=sessions.available)[0] is None
    sessions._prune_sessions(_t.time())
    assert rec.sid not in sessions._sessions


# -- helpers ------------------------------------------------------------------------------------

def _seed_key(app, key_id="k1"):
    """A real, saved key so the key checks are satisfied and cannot mask a later guard.

    Saved through the keystore (not injected into `_keys`): `_resolve` reloads from disk, so an
    in-memory only key would vanish and the key check would revoke before the guard under test.
    """
    from hermcp.keys import KeyStore
    from hermcp.scopes import Scopes

    store = KeyStore(app.settings.data / "keys.json")
    store._load()
    rec, _token = store._new("Ledger reader", Scopes(access="read", toolsets=["status"]), "",
                             None, kid=key_id)
    store._keys[rec.id] = rec
    store._save()
    return rec


def _resp():
    from starlette.responses import Response
    return Response()


def _req(app, cookie):
    """A minimal Request carrying just the cookie the seam reads."""
    from starlette.requests import Request
    scope = {"type": "http", "method": "GET", "path": "/ledger", "headers": [
        (b"cookie", f"{app.ledger_sso.surface.session_cookie}={cookie}".encode())],
        "query_string": b"", "scheme": "https", "server": ("hermcp.test", 443),
        "client": ("192.0.2.10", 1234), "root_path": ""}
    return Request(scope)


def _sso_env(idp):
    """Browser SSO fully configured against the synthetic IdP, native handoff deliberately OFF.

    The adapter reads the Hermes dashboard issuer/client from the environment, so the fixture
    exports them and `load_settings` picks them up exactly as an install would.
    """
    return {"HERMCP_LEDGER_SSO": "1", "HERMCP_OIDC_ENABLED": "1",
            "HERMCP_OIDC_LABEL": "GDev Authentik",
            "HERMCP_LEDGER_OIDC_IDENTITIES":
                '[{"issuer": "%s", "subject": "%s", "key_id": "k1"}]' % (idp.issuer, SUBJECT)}


@pytest.fixture()
def idp(monkeypatch):
    from synthetic_idp import SyntheticIdP
    with SyntheticIdP() as provider:
        monkeypatch.setenv("HERMES_DASHBOARD_OIDC_ISSUER", provider.issuer)
        monkeypatch.setenv("HERMES_DASHBOARD_OIDC_CLIENT_ID", "ledger-test-client")
        yield provider


@pytest.fixture()
def home(tmp_path):
    return tmp_path
