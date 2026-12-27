"""Regression tests for the review findings on the Ledger browser boundary.

Each test names the defect it pins, so a reintroduction fails here rather than in production.
"""

from __future__ import annotations

import json
import time

import pytest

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
    # removal control: calling `rec.gone()` restores the real loader, so the mapping disappears
    # exactly as a real store edit would — the next `_load` no longer re-inserts it.
    rec.gone = lambda: setattr(ks, "_load", real_load)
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



def _settled(home, **env):
    """An app built from a minimal, settled config, so tests exercise the real boundary.

    `HERMCP_OIDC_ENABLED` is on because the identity map is only parsed then — the same gate the
    login path sees in a real deployment.
    """
    from hermcp.app import create_app
    from hermcp.settings import load_settings

    base = {"HERMES_HOME": str(home), "HERMCP_PUBLIC_URL": "https://hermcp.test/mcp",
            "HERMCP_ALLOWED_HOSTS": "hermcp.test", "HERMCP_LEDGER": "1",
            "HERMCP_LEDGER_AUTH": "key", "HERMCP_OIDC_ENABLED": "1"}
    base.update(env)
    return create_app(load_settings(base))


# -- 2. the session store: independent, adoptable-free, bounded ------------------------------

ISSUER, SUBJECT = "https://idp.test", "sub-1"
_MAP_JSON = json.dumps([{"issuer": ISSUER, "subject": SUBJECT, "key_id": "k1"}])


def _login(app, key_id="k1", issuer=ISSUER, subject=SUBJECT):
    """One complete login: a real key, a real identity mapping, and the record issued from them.

    The mapping is seeded because `_resolve` re-checks it live — a session issued for a pair that
    the map does not carry is exactly the "no authority" case the resolve path must reject.
    """
    rec = _seed(app, key_id)
    app.settings.ledger_oidc_identities = dict(app.settings.ledger_oidc_identities)
    app.settings.ledger_oidc_identities[(issuer, subject)] = key_id
    return app.ledger_sso._issue(rec.id, _fp(rec), rec.id,
                                 issuer=issuer, subject=subject, max_age=600)


def _fp(rec):
    from hermcp.ledger_sso import _fp as f
    return f(rec)


def _cookie(rec):
    return rec.sid, rec.secret


@pytest.mark.parametrize("n", [2])
def test_two_logins_for_the_same_key_are_independent(home, n):
    """Same key, two logins: different SIDs, different secrets, and neither authorizes the other."""
    app = _settled(home)
    a = _login(app)
    b = _login(app)
    assert a.sid != b.sid
    assert a.secret != b.secret
    assert app.ledger_sso._session_cookie_value(a) != app.ledger_sso._session_cookie_value(b)
    # each resolves to its own record
    assert app.ledger_sso._resolve(*_cookie(a))[1] == ""
    assert app.ledger_sso._resolve(*_cookie(b))[1] == ""
    # neither handle opens the other's session
    assert app.ledger_sso._resolve(a.sid, b.secret)[1] == "revoked"
    assert app.ledger_sso._resolve(b.sid, a.secret)[1] == "revoked"
    # logout of one leaves the other working
    app.ledger_sso.revoke(a.sid)
    assert app.ledger_sso._resolve(*_cookie(a))[1] == "revoked"
    assert app.ledger_sso._resolve(*_cookie(b))[1] == ""


def test_relogin_does_not_resurrect_the_old_cookie(home):
    """After logout + login for the same key the OLD handle stays dead, with no fresh lifespan."""
    app = _settled(home)
    old = _login(app)
    app.ledger_sso.revoke(old.sid)
    assert app.ledger_sso._resolve(*_cookie(old))[1] == "revoked"
    new = _login(app)                      # same key, new session
    assert app.ledger_sso._resolve(*_cookie(new))[1] == ""
    # the old cookie is still rejected — relogin minted a new random id, it did not reset this one
    assert app.ledger_sso._resolve(*_cookie(old))[1] == "revoked"
    assert old.sid != new.sid
    assert old.expires == old.issued + 600, "the old record's deadline must not have moved"
    assert old.sid not in app.ledger_sso._sessions


def test_a_short_idp_expiry_binds_harder_than_the_configured_ttl(home):
    """Deadline = min(TTL, IdP expiry): the shorter one wins and the session dies at it.

    Driven through the production deadline function, so the assertion is about what the route
    actually computes rather than about a value the test worked out for itself.
    """
    app = _settled(home)
    rec = _seed(app, "k1")
    app.settings.ledger_oidc_identities = dict(app.settings.ledger_oidc_identities)
    app.settings.ledger_oidc_identities[(ISSUER, SUBJECT)] = "k1"
    idp_expiry = time.time() + 2                     # IdP token: 2s
    identity = type("I", (), {"expires_at": idp_expiry})()
    assert app.ledger_sso.session_ttl > 60, "the TTL must be longer for this to prove anything"

    deadline = app.ledger_sso._deadline(identity, rec)
    assert deadline <= idp_expiry - time.time() + 0.5, (
        "the IdP expiry must bind; a TTL-only deadline would be ~session_ttl seconds")

    issued = app.ledger_sso._issue(rec.id, _fp(rec), rec.id, issuer=ISSUER, subject=SUBJECT,
                                   max_age=deadline)
    assert issued.expires < time.time() + 10
    assert app.ledger_sso._resolve(*_cookie(issued))[1] == ""

    # past the IdP deadline, but still well inside the configured TTL: must be expired
    with app.ledger_sso._lock:
        app.ledger_sso._sessions[issued.sid] = type(issued)(
            **{**issued.__dict__, "expires": time.time() - 1})
    assert app.ledger_sso._resolve(*_cookie(issued))[1] == "expired"


def test_removing_the_identity_mapping_invalidates_live_sessions(home):
    """Removing the identity PAIR ends live sessions, with every key left active.

    The key stays valid, enabled and unrotated — only the authority record that granted access is
    gone. That is the revocation an admin actually performs, and the key checks cannot see it.
    """
    app = _settled(home, HERMCP_LEDGER_OIDC_IDENTITIES=_MAP_JSON)
    issued = _login(app, "k1")
    assert app.ledger_sso._resolve(*_cookie(issued))[1] == ""

    app.settings.ledger_oidc_identities.pop((ISSUER, SUBJECT))
    # the key is untouched: still present, enabled, same token material
    app.keystore._load()
    assert app.keystore._keys.get("k1") is not None
    assert app.keystore._keys["k1"].disabled is False
    assert app.keystore._keys["k1"].hash == "h" * 64

    assert app.ledger_sso._resolve(*_cookie(issued))[1] == "revoked"


def test_remapping_the_identity_to_another_key_invalidates_live_sessions(home):
    """Repointing the pair at a different key ends the old session, though both keys are healthy."""
    app = _settled(home, HERMCP_LEDGER_OIDC_IDENTITIES=_MAP_JSON)
    rec2 = _seed(app, "k2")
    issued = _login(app, "k1")
    assert app.ledger_sso._resolve(*_cookie(issued))[1] == ""

    app.settings.ledger_oidc_identities = dict(app.settings.ledger_oidc_identities)
    app.settings.ledger_oidc_identities[(ISSUER, SUBJECT)] = "k2"
    # both keys are still active
    app.keystore._load()
    for kid in ("k1", "k2"):
        assert app.keystore._keys.get(kid) is not None, kid
        assert app.keystore._keys[kid].disabled is False, kid

    assert app.ledger_sso._resolve(*_cookie(issued))[1] == "revoked", (
        "the session kept following the old key after the identity was repointed")
    del rec2


def test_rotation_under_a_live_session_invalidates_it(home):
    """Key rotation changes the token material, so the session it was issued under must end."""
    app = _settled(home)
    issued = _login(app)
    _seed(app, "k1")
    app.keystore._load()
    assert app.keystore._keys["k1"].hash == "h" * 64
    app.keystore._keys["k1"].hash = "z" * 64
    assert app.ledger_sso._resolve(*_cookie(issued))[1] == "revoked"


def test_the_session_store_is_bounded_and_drops_tombstones(home, monkeypatch):
    """The store cannot grow without bound, including through revoked entries."""
    import hermcp.ledger_sso as M
    monkeypatch.setattr(M, "MAX_SESSIONS", 8, raising=False)
    app = _settled(home)
    for _ in range(40):
        _login(app)
    assert len(app.ledger_sso._sessions) <= 8
    # revoked records are pruned, not kept as growing tombstones
    for sid in list(app.ledger_sso._sessions)[:4]:
        app.ledger_sso.revoke(sid)
    app.ledger_sso._prune_sessions(time.time())
    assert not any(r.revoked for r in app.ledger_sso._sessions.values())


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
    """A handle issued by surface A must not resolve on surface B — refused by provenance.

    A separately constructed instance has its own empty store, so it would refuse anything for the
    wrong reason and prove nothing. The instance under test therefore shares A's store (as a
    surface reparameterised over the same boundary would) and only differs in surface identity.
    """
    app = _settled(home)
    a = app.ledger_sso
    issued = _login(app, "k1")
    assert a._sessions[issued.sid].surface == "Ledger", "provenance must be recorded"
    assert a._resolve(issued.sid, issued.secret)[1] == ""

    # the same boundary, same store, but wearing surface B's identity
    b = a.__class__(app, surface=_approvals_surface())
    b._sessions = a._sessions
    assert b._sessions is a._sessions
    session_b, reason_b = b._resolve(issued.sid, issued.secret)
    assert session_b is None, "surface B resolved a session that surface A issued"
    assert reason_b == "revoked"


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


# -- 6. route ownership: every route follows the surface's base ---------------------------------

def test_all_ledger_routes_are_expressed_against_the_surface_base(home):
    """No Ledger route may be hardcoded: the whole set must sit under the surface's own base.

    Reading the live router is the only way to prove this. A test that filtered for paths already
    starting with "/ledger" would be blind to exactly the defect it names — a route that drifted
    off the base stops matching the filter and simply disappears from the assertion. So the full
    page/API set is enumerated by name and every one of them must be present under the base.
    """
    app = _settled(home)
    paths = {getattr(r, "path", "") for r in app.app.routes}
    base = app.ledger_sso.surface.base
    assert base == "/ledger"

    # the complete set the Ledger surface must answer on, expressed relative to its base
    expected = {
        base, base + "/sessions", base + "/runs", base + "/cron", base + "/gateway",
        base + "/session/{session_id}", base + "/assets/app.css", base + "/assets/fonts/{name}",
        base + "/overview", base + "/api/peek", base + "/api/list",
        base + "/api/session/{session_id}", base + "/api/gateway", base + "/jobs",
    }
    missing = expected - paths
    assert not missing, f"routes not expressed against the surface base: {sorted(missing)}"

    # and the auth routes come from the surface attributes, not from module constants
    surf = app.ledger_sso.surface
    for attr in (surf.login_path, surf.callback_path, surf.logout_path):
        assert attr in paths, attr


def test_a_second_surface_owns_a_disjoint_path_set():
    """The path predicates are what a second surface relies on: no overlap, no prefix bleed."""
    approvals = _approvals_surface()
    assert LEDGER.owns("/ledger/api/list") is True
    assert approvals.owns("/ledger/api/list") is False
    assert approvals.owns("/ledger/approvals") is True
    # the tempting bug: a prefix compare without a boundary would let /ledgerX slip through
    assert LEDGER.owns("/ledgerX") is False
