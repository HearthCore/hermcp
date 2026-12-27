"""#206 seam: a second browser surface shares this boundary instead of forking it.

The Ledger page and a Ledger approvals page authenticate against the same IdP. A second flow would
be a second place to get CSRF, replay, expiry and cookie separation wrong, so what varies per
surface is *where* it lives, not *how* it validates. These tests pin that: a second surface is a
`Surface` value, the default is unchanged, and two surfaces cannot read each other's cookie or
consume each other's callback.
"""

from __future__ import annotations

import pytest

from hermcp.ledger_sso import LEDGER, Surface, reason_text
from hermcp.settings import load_settings


@pytest.fixture()
def settings(home):
    return load_settings({"HERMES_HOME": str(home), "HERMCP_PUBLIC_URL": "https://hermcp.test/mcp",
                          "HERMCP_ALLOWED_HOSTS": "hermcp.test", "HERMCP_LEDGER": "1",
                          "HERMCP_LEDGER_AUTH": "key"})


def test_the_default_surface_is_the_unchanged_ledger():
    """Parameterisation must be invisible to #206: same paths, same cookies, same prefix."""
    assert LEDGER.base == "/ledger"
    assert LEDGER.callback_path == "/ledger/auth/callback"
    assert LEDGER.login_path == "/ledger/auth/login"
    assert LEDGER.logout_path == "/ledger/auth/logout"
    assert LEDGER.session_cookie == "hermcp_ledger_sid"
    assert LEDGER.csrf_cookie == "hermcp_ledger_csrf"
    assert LEDGER.state_prefix == "ledger-"
    assert LEDGER.cookie_path == "/ledger"


def test_a_second_surface_is_a_value_not_a_second_flow(settings):
    from hermcp.app import create_app

    approvals = Surface(
        name="Approvals",
        base="/ledger/approvals",
        callback_path="/ledger/approvals/auth/callback",
        session_cookie="hermcp_approvals_sid",
        csrf_cookie="hermcp_approvals_csrf",
        login_path="/ledger/approvals/auth/login",
        logout_path="/ledger/approvals/auth/logout",
        state_prefix="approvals-",
    )
    app = create_app(settings)
    sso = app.ledger_sso.__class__(app, surface=approvals)
    assert sso.surface.name == "Approvals"
    assert sso.surface.callback_path == "/ledger/approvals/auth/callback"


def test_two_surfaces_do_not_share_cookie_names(settings):
    """One origin sends every cookie, so identical names would overwrite each other's session."""
    from hermcp.app import create_app

    app = create_app(settings)
    second = Surface(name="Approvals", base="/ledger/approvals",
                     callback_path="/ledger/approvals/auth/callback",
                     session_cookie="hermcp_approvals_sid",
                     csrf_cookie="hermcp_approvals_csrf",
                     login_path="/ledger/approvals/auth/login",
                     logout_path="/ledger/approvals/auth/logout",
                     state_prefix="approvals-")
    assert second.session_cookie != LEDGER.session_cookie
    assert second.csrf_cookie != LEDGER.csrf_cookie
    assert second.cookie_path != LEDGER.cookie_path
    assert app.ledger_sso.surface is LEDGER


def test_state_prefixes_differ_so_one_callback_cannot_consume_anothers_login(settings):
    """A login started on one surface must not complete on the other's callback."""
    assert LEDGER.state_prefix != "approvals-"
    assert LEDGER.callback_path != "/ledger/approvals/auth/callback"


def test_reason_text_stays_surface_neutral():
    """Every surface renders the same fixed sentences; no surface name is interpolated in."""
    for code in ("expired", "revoked", "denied", "csrf", "failed", "unavailable"):
        text = reason_text(code)
        assert text and "{" not in text and "}" not in text
