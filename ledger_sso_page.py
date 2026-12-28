"""Ledger login screen and auth-route answers (#206).

Presentation only. The visual contract is the shared GDev login pattern
(``gdev-portfolio/docs/login-styleguide.html``, PR #2): the ``login__*`` class vocabulary, the
enabled-method matrix, the localized "Sign in with {label}" wrapper, the error/loading/fallback
specimens. The token values are the Ledger's own (``ledger_assets/app.css``), which carry the same
palette (``#070a08 / #0c110d / #101711 / #d6e4d8 / #00ff41``) and the same self-hosted JetBrains
Mono / Sora subsets — the page must not call out to a font CDN.

Rules this module keeps
-----------------------
* **No secret in markup.** The API-key field has no ``value``; the mapped key never appears here.
  The only server-derived strings are the CSRF token (random, server-side session value) and the
  bounded, escaped SSO label.
* **Safe-by-default CSP.** The screen ships its own ``style-src``/``form-action`` and no
  ``script-src`` at all: the API-key form posts to the server and the page reloads.
* **Methods come from the server.** The SSO button is rendered only when the session boundary
  says it is available; a misconfiguration renders the unavailable state with a bounded reason,
  never a broken button.
* **Both languages.** Every string exists in ``en`` and ``de``; the choice comes from
  ``Accept-Language`` via :func:`resolve_lang`, and ``?lang=de`` pins it for one view.
"""
from __future__ import annotations

import html
from typing import Dict

STRINGS: Dict[str, Dict[str, str]] = {
    "en": {
        "title": "H.E.R.MCP Ledger",
        "subtitle": "Access your read-only situation overview.",
        "key_label": "API key",
        "key_placeholder": "hmcp_…",
        "key_hint": "Use a key with read access. It is kept in an HttpOnly cookie, never in the address.",
        "submit": "Sign in with API key",
        "divider": "or",
        "sso_wrapper": "Sign in with {label}",
        "sso_default": "Sign in with SSO",
        "sso_hint": "You will be redirected to your configured identity provider.",
        "sso_pending": "Connecting…",
        "sso_continue": "Continue to the identity provider",
        "sso_off": "Single sign-on is not switched on for this page.",
        "sso_setup": "Single sign-on is switched on but not fully set up. The server owner finds the "
                     "missing setting in the server log or with 'hermes hermcp doctor'.",
        "sso_unreachable": "Single sign-on could not be started. The identity provider did not answer "
                           "as expected; try again or use an API key.",
        "key_only": "KEY ACCESS",
        "none": "NO ACCESS METHOD CONFIGURED",
        "failed": "Sign-in failed. Check your key and try again.",
        "unavailable": "No access method is configured for this page.",
        "footer_lang": "EN / DE",
        "signout": "Sign out",
        "error_title": "Ledger sign-in",
        "back": "Back to sign-in",
        "lang_link": "Deutsch",
    },
    "de": {
        "title": "H.E.R.MCP Ledger",
        "subtitle": "Zugang zur schreibgeschützten Lageübersicht.",
        "key_label": "API-Schlüssel",
        "key_placeholder": "hmcp_…",
        "key_hint": "Ein Schlüssel mit Lesezugriff. Er liegt in einem HttpOnly-Cookie, nie in der Adresse.",
        "submit": "Mit API-Schlüssel anmelden",
        "divider": "oder",
        "sso_wrapper": "Mit {label} anmelden",
        "sso_default": "Mit SSO anmelden",
        "sso_hint": "Du wirst zum konfigurierten Identitätsanbieter weitergeleitet.",
        "sso_pending": "Verbinde …",
        "sso_continue": "Weiter zum Identitätsanbieter",
        "sso_off": "Single Sign-on ist für diese Seite nicht eingeschaltet.",
        "sso_setup": "Single Sign-on ist eingeschaltet, aber nicht vollständig eingerichtet. Die fehlende "
                     "Einstellung steht im Server-Log oder in 'hermes hermcp doctor'.",
        "sso_unreachable": "Single Sign-on ließ sich nicht starten. Der Identitätsanbieter hat nicht wie "
                           "erwartet geantwortet; erneut versuchen oder einen API-Schlüssel nutzen.",
        "key_only": "SCHLÜSSEL-ZUGANG",
        "none": "KEINE ZUGANGSART KONFIGURIERT",
        "failed": "Anmeldung fehlgeschlagen. Prüfe den Schlüssel und versuche es erneut.",
        "unavailable": "Für diese Seite ist keine Zugangsart konfiguriert.",
        "footer_lang": "EN / DE",
        "signout": "Abmelden",
        "error_title": "Ledger-Anmeldung",
        "back": "Zurück zur Anmeldung",
        "lang_link": "English",
    },
}

LANG_COOKIE = "hermcp_ledger_lang"


def resolve_lang(accept_language: str = "", pinned: str = "") -> str:
    """``"de"`` or ``"en"``: an explicit choice wins, otherwise the first supported tag.

    No third language is invented: anything without a supported tag is English, the default this
    page already used for its login text.
    """
    pinned = (pinned or "").strip().lower()
    if pinned in STRINGS:
        return pinned
    for part in (accept_language or "").split(","):
        tag = part.split(";", 1)[0].strip().lower()
        if tag.startswith("de"):
            return "de"
        if tag.startswith("en"):
            return "en"
    return "en"


def _e(value: str) -> str:
    return html.escape(str(value), quote=True)


def _sso_text(strings: Dict[str, str], label: str) -> str:
    """The localized wrapper around the *display* label (style guide: never a raw concatenation)."""
    if not label or label == "Sign in with SSO":
        return strings["sso_default"]
    return strings["sso_wrapper"].format(label=label)


def _head(strings: Dict[str, str], extra: str = "") -> str:
    return (f'<!doctype html><html lang="{"de" if strings is STRINGS["de"] else "en"}">'
            '<head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<meta name="robots" content="noindex, nofollow">'
            '<meta name="color-scheme" content="dark">'
            f'<title>{_e(strings["title"])}</title>'
            '<link rel="stylesheet" href="/ledger/assets/app.css">'
            f'{extra}</head>')


def login_html(*, lang: str, label: str, sso_available: bool, sso_state: str = "",
               key_available: bool = True, csrf: str = "", next_path: str = "/ledger",
               message: str = "", status_hint: str = "") -> str:
    """The compact login screen: explicit API-key form, optional SSO button, bounded states."""
    strings = STRINGS.get(lang) or STRINGS["en"]
    other = "de" if lang == "en" else "en"
    methods = []
    if key_available:
        methods.append("key")
    if sso_available:
        methods.append("sso")
    footer = strings["key_only"] if key_available and not sso_available else (
        strings["none"] if not methods else "KEY / SSO")
    alert = ""
    if message:
        alert = f'<div class="login__error" role="alert">{_e(message)}</div>'
    elif not sso_available and sso_state in ("off", "setup") and key_available:
        # style guide, "OIDC unavailable": say which kind, keep the key path, never echo config values
        alert = f'<div class="login__error" role="note">{_e(strings["sso_" + sso_state])}</div>'
    parts = [
        _head(strings),
        '<body class="login-body"><main class="login-main"><div class="login__card">',
        '<header class="login__brand"><span class="login__brand-icon" aria-hidden="true">&gt;</span>',
        f'<h1 class="login__title">{_e(strings["title"])}</h1></header>',
        f'<p class="login__subtitle">{_e(strings["subtitle"])}</p>',
        alert,
    ]
    invalid = ' aria-invalid="true"' if message else ""
    if key_available:
        parts += [
            '<form class="login__form" method="post" action="/ledger" autocomplete="on">',
            '<div class="login__field">',
            f'<label class="login__label" for="key">{_e(strings["key_label"])}</label>',
            '<input id="key" class="login__input" type="password" name="key" '
            'autocomplete="current-password" spellcheck="false" autocapitalize="off" '
            f'placeholder="{_e(strings["key_placeholder"])}" required aria-describedby="key-hint"'
            + invalid + '>',
            f'<span class="login__hint" id="key-hint">{_e(strings["key_hint"])}</span></div>',
            '<button type="submit" class="login__submit'
            + (' login__sso--primary' if not sso_available else '')
            + f'">{_e(strings["submit"])}</button>',
            '</form>',
        ]
    if key_available and sso_available:
        parts.append(f'<div class="login__divider" aria-hidden="true">{_e(strings["divider"])}</div>')
    if sso_available:
        parts += [
            '<form class="login__form" method="post" action="/ledger/auth/login" data-sso>',
            f'<input type="hidden" name="csrf" value="{_e(csrf)}">',
            f'<input type="hidden" name="next" value="{_e(next_path)}">',
            '<button type="submit" class="login__sso" data-sso-button>'
            f'<span aria-hidden="true">↗</span> {_e(_sso_text(strings, label))}</button>',
            f'<span class="login__hint">{_e(strings["sso_hint"])}</span>',
            '</form>',
        ]
    parts += [
        f'<div class="login__footer"><span>{_e(footer)}</span>'
        f'<a class="login__lang" href="/ledger?lang={other}" hreflang="{other}" '
        f'lang="{other}" rel="alternate">{_e(strings["lang_link"])}</a></div>',
        '</div></main>',
        # The pending state is a plain form post: the browser leaves for the IdP, so no script is
        # needed to disable the button twice — the page is gone before a second click could land.
        '</body></html>',
    ]
    return "".join(parts)


def to_provider_html(url: str, lang: str = "en") -> str:
    """The step between the sign-in form and the provider: navigates by itself, with a link."""
    strings = STRINGS.get(lang) or STRINGS["en"]
    return "".join([
        _head(strings, f'<meta http-equiv="refresh" content="0;url={_e(url)}">'),
        '<body class="login-body"><main class="login-main"><div class="login__card">',
        f'<p class="login__subtitle">{_e(strings["sso_pending"])}</p>',
        f'<a class="login__submit login__submit--link" href="{_e(url)}">{_e(strings["sso_continue"])}</a>',
        '</div></main></body></html>',
    ])


def auth_result_html(*, status: int, unavailable: bool = False, message: str = "",
                     label: str = "Sign in with SSO", lang: str = "en") -> str:
    """The small answer for the auth routes (callback failure, expired CSRF, unavailable SSO)."""
    strings = STRINGS.get(lang) or STRINGS["en"]
    text = message or (strings["sso_unreachable"] if unavailable else strings["failed"])
    return "".join([
        _head(strings),
        '<body class="login-body"><main class="login-main"><div class="login__card">',
        '<header class="login__brand"><span class="login__brand-icon" aria-hidden="true">&gt;</span>',
        f'<h1 class="login__title">{_e(strings["title"])}</h1></header>',
        f'<div class="login__error" role="alert">{_e(text)}</div>',
        f'<a class="login__submit login__submit--link" href="/ledger">{_e(strings["back"])}</a>',
        '</div></main></body></html>',
    ])


def logout_block(lang: str, csrf: str, principal_name: str) -> str:
    """The signed-in bar above the Ledger shell: who the session belongs to, and how to end it."""
    strings = STRINGS.get(lang) or STRINGS["en"]
    return (
        '<form class="ledger-session" method="post" action="/ledger/auth/logout">'
        f'<input type="hidden" name="csrf" value="{_e(csrf)}">'
        f'<span class="ledger-session__who">{_e(principal_name)}</span>'
        f'<button type="submit" class="login__sso ledger-session__out">{_e(strings["signout"])}</button>'
        '</form>'
    )
