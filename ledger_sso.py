"""Ledger browser SSO (#206): the standalone, server-side browser session boundary.

What this is
------------
The Ledger page is read-only and opt-in (``HERMCP_LEDGER=1``). Before this module it accepted two
credentials: ``?key=hmcp_…`` once, traded for an HttpOnly cookie, or a ``Bearer`` header. Browser
SSO adds a third, **opt-in** path (``HERMCP_LEDGER_SSO=1``) on top of the shipped Hermes OIDC
adapter (#120): an identity the provider verified (issuer + subject) is mapped to an existing,
active key by an explicit configuring list, and the browser then holds a **short-lived, opaque,
scoped session** instead of that key's token.

Hard rules (the reason the module exists at all)
------------------------------------------------
* No independent IdP implementation. :mod:`hermcp.oidc_adapter` does discovery, PKCE, nonce and
  the ID-token checks; this module only adds the *browser* transaction around it.
* No MCP OAuth code is ever accepted as a browser session, and no browser session is ever accepted
  as an MCP code. They are different audiences (`ledger` vs `mcp`), different key spaces and
  different cookies, and their state values are prefixed so one can never be confused for the
  other.
* The browser never sees the mapped key's token, at any point: not in a URL, not in markup, not in
  client storage. The session id is a random opaque value whose *bearer material* is a per-session
  secret held in a cookie; neither is derived from the key.
* The session is a *view* of the mapped key, re-checked on every use: key status (revoked,
  disabled, expired, deleted), scope fingerprint and expiry are resolved from the key store each
  request, so a revoke, a rotation or a scope change takes effect on the next page load.
* Nothing widens access: the session principal carries exactly the mapped key's scopes, is forced
  to ``access="read"`` by the Ledger build (as any caller is), and the *asking* identity still pays
  the key's read budget.
* Logout and revocation are one cookie deletion plus one store lookup; there is no server-side
  authority to keep consistent beyond the (bounded, single-process) login transaction table.

Transactions
------------
A login transaction lives at most ``TRANSACTION_TTL`` seconds, is bound to the browser that started
it by a separate HttpOnly cookie, is consumed **atomically** on the callback (a replayed ``state``
finds nothing), and dies with the process. The session table itself is a signed-HMAC-free opaque
cookie: its contents are a random id + random secret, so the server needs no memory to validate it —
only the store lookup that must happen anyway to enforce revocation.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from . import oidc_adapter
from .registry import Principal
from .settings import ledger_sso_error

log = logging.getLogger("hermcp.ledger_sso")

# -- routes -----------------------------------------------------------------------------------
LOGIN_PATH = "/ledger/auth/login"           # POST: start a browser login (CSRF-protected form)
CALLBACK_PATH = "/ledger/auth/callback"     # GET: the exact configured redirect URI
LOGOUT_PATH = "/ledger/auth/logout"         # POST: drop the session cookie
SESSION_COOKIE = "hermcp_ledger_sid"        # <sid>.<secret>, HttpOnly
CSRF_COOKIE = "hermcp_ledger_csrf"          # "<nonce>.<hmac(secret, nonce)>" — no identity, no key
BIND_COOKIE = "hmcp_ledger_oidc_"           # + sha256(state)[:16], set at login start
LOGIN_COOKIE = "hmcp_ledger_csrf"           # CSRF token for the login form (same-site strict)
STATE_PREFIX = "ledger-"
COOKIE_PATH = "/ledger"

TRANSACTION_TTL = 300.0                     # 5 min to come back from the IdP
MAX_TRANSACTIONS = 256
MAX_SESSIONS = 2048                         # server-side session table, oldest makes room
SESSION_TTL_DEFAULT = 28800.0
META = (  # sane defaults for every HTML answer this module produces
    "Cache-Control", "no-store",
)
HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
}

# How the browser gets to a session, in words the page can render.
REASON_MESSAGES = {
    "logout": "Signed out.",
    "expired": "Your Ledger session has expired. Sign in again.",
    "revoked": "Your Ledger session is no longer valid. Sign in again.",
    "denied": "Sign-in with the identity provider did not lead to a mapped Ledger key.",
    "failed": "Sign-in failed. Try again.",
    "unavailable": "Single sign-on is currently unavailable.",
    "csrf": "Your sign-in request expired. Try again.",
    "loggedout_idp": "You signed out at the identity provider. Sign in again.",
}


def reason_text(code: str) -> str:
    """A short, fixed sentence for a URL reason token (never echoes the token back)."""
    return REASON_MESSAGES.get(code or "", "")


# -- state ------------------------------------------------------------------------------------


def _bind_name(state: str, prefix: str = BIND_COOKIE) -> str:
    """The binding cookie for one login transaction, namespaced by surface.

    ``prefix`` keeps two surfaces' in-flight logins in separate cookies, so a state started on one
    cannot be bound to, or completed against, another.
    """
    return prefix + hashlib.sha256(state.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class _Pending:
    transaction: oidc_adapter.LoginTransaction = field(repr=False)
    browser: str = field(repr=False)        # the binding cookie value
    csrf: str = field(repr=False)           # the CSRF token the form was issued with
    return_to: str
    expires: float


@dataclass(frozen=True)
class _SessionRec:
    """One browser session, owned entirely by the server.

    The cookie is only an opaque handle: a random id and a random secret with no key, profile or
    credential in it. Everything that makes the handle meaningful — which mapped key it was issued
    for, which identity the IdP verified, which surface issued it, when, and the deadline it was
    granted — lives here, server-side, and nowhere else.
    """
    sid: str
    secret: str = field(repr=False)         # compared with compare_digest, never logged
    key_id: str
    key_fp: str = field(repr=False)         # key token fingerprint: changes on rotation
    issuer: str = field(repr=False)         # verified IdP issuer
    subject: str = field(repr=False)        # verified IdP subject
    surface: str                            # which surface issued it
    native: bool = False                    # #228 handoff: no key, a trusted native principal
    issued: float = 0.0
    expires: float = 0.0
    revoked: bool = False


@dataclass(frozen=True)
class Session:
    """What the browser presented, already matched against the store."""
    key_id: str
    key_fp: str = field(repr=False)         # key hash prefix: changes on rotation
    principal: Principal = field(repr=False)
    expires: float


def _fp(rec) -> str:
    """A fingerprint of the key *token* material: prefix of the stored hash."""
    return str(rec.hash[:16])


def _safe_return(value: Optional[str], base: str = "/ledger") -> str:
    """Only a same-site path *under this surface's base* may be returned to.

    Everything else falls back to the base itself, so one surface cannot use the open-redirect
    guard to hand the browser into the other's area.
    """
    if not isinstance(value, str) or not value.startswith(base):
        return base
    parts = urlsplit(value)
    if parts.scheme or parts.netloc or not parts.path.startswith(base):
        return base
    # no fragment, no control characters, bounded: the browser gets a path it already had
    if "#" in value or any(ord(c) < 0x21 or ord(c) == 0x7f for c in value) or len(value) > 512:
        return base
    return value


def presented(request: Request, cookie_name: str = SESSION_COOKIE) -> bool:
    """Whether the browser carried *that surface's* session cookie at all (valid or not)."""
    return bool(request.cookies.get(cookie_name, ""))


@dataclass(frozen=True)
class Surface:
    """Everything that legitimately differs between two browser surfaces sharing one boundary.

    The Ledger page and a Ledger approvals page authenticate the same way against the same IdP and
    must share one validation path — a second flow would be a second place to get CSRF, replay and
    expiry wrong. What they *do* differ in is where they live: their return base, the paths their
    routes answer on, and their cookie names, which must not collide because one origin sends every
    cookie and two surfaces would otherwise overwrite each other's session.

    ``LEDGER`` is the default and reproduces the pre-parameterisation constants exactly, so the
    existing surface cannot drift when a second one is added.
    """

    name: str                               # short label, used in messages and logs
    base: str                               # every path this surface owns starts with this
    callback_path: str                      # the exact redirect URI registered with the IdP
    session_cookie: str                     # <sid>.<secret>, HttpOnly
    csrf_cookie: str                        # "<nonce>.<hmac(secret, nonce)>"
    login_path: str
    logout_path: str
    state_prefix: str                       # so a callback cannot consume another surface's login
    bind_prefix: str = BIND_COOKIE          # the per-login binding cookie's name namespace

    @property
    def cookie_path(self) -> str:
        return self.base

    def owns(self, path: str) -> bool:
        """Whether this surface is the one that answers ``path``.

        Path ownership is a property of the surface, not a string compare against a global: a
        request outside the base is not this surface's request at all.
        """
        return isinstance(path, str) and (
            path == self.base or path.startswith(self.base.rstrip("/") + "/"))


LEDGER = Surface(
    name="Ledger",
    base=COOKIE_PATH,
    callback_path=CALLBACK_PATH,
    session_cookie=SESSION_COOKIE,
    csrf_cookie=CSRF_COOKIE,
    login_path=LOGIN_PATH,
    logout_path=LOGOUT_PATH,
    state_prefix=STATE_PREFIX,
    bind_prefix=BIND_COOKIE,
)


# The Ledger approvals page (#224) is the second surface on this boundary. It authenticates against
# the same IdP and must go through the same validation path - a second flow would be a second place
# to get CSRF, replay, expiry and revocation wrong. What it owns is only its *location*: its own
# base, its own two paths, and its own cookie and state names, because one origin sends every
# cookie and colliding names would let one surface overwrite the other's session.
APPROVALS = Surface(
    name="Approvals",
    base="/approvals",
    callback_path="/approvals/auth/callback",
    session_cookie="hermcp_approvals_sid",
    csrf_cookie="hermcp_approvals_csrf",
    login_path="/approvals/auth/login",
    logout_path="/approvals/auth/logout",
    state_prefix="approvals:",
    bind_prefix="hermcp_approvals_bind",
)


def _creds(request: Request, cookie_name: str = SESSION_COOKIE) -> Optional[tuple[str, str]]:
    """``(sid, secret)`` from *that surface's* session cookie, or None.

    The cookie name is a parameter, not the module constant: a second surface must read its own
    cookie only, or surface A's session would authorise surface B.
    """
    raw = request.cookies.get(cookie_name, "")
    sid, dot, secret = (raw or "").partition(".")
    if not dot or not sid or not secret or len(sid) > 128 or len(secret) > 128:
        return None
    return sid, secret


class LedgerSessions:
    """Browser session boundary for the Ledger page. One instance per app (single process).

    ``available`` decides whether the SSO button is rendered *and* whether the routes answer 404.
    It never raises: an incomplete configuration disables SSO and leaves the key path untouched.
    """

    def __init__(self, app, surface: Surface = LEDGER):
        self.p = app
        self.surface = surface
        self._lock = threading.Lock()
        self._pending: dict[str, _Pending] = {}
        self._starting = 0
        # The session store. A cookie is one random handle into this table and proves nothing by
        # itself; the record here is the only authority for who the session is, what it may do and
        # when it dies. Logout marks one record revoked — never the key's other sessions.
        self._sessions: dict[str, _SessionRec] = {}
        # #207: native session id -> principal id. A lookup aid only; the record carries the truth.
        self._native_ids: dict[str, str] = {}

    # -- availability ---------------------------------------------------------------------
    @property
    def opt_in(self) -> bool:
        """Both switches that turn this surface on, checked as switches rather than as prose.

        ``ledger_sso_error`` returns ``""`` when the Ledger or SSO is *disabled* — it explains a
        misconfiguration, not a decision. Reading that as "usable" made an explicit "off" a no-op
        whenever OIDC happened to be configured elsewhere, so the explicit switches are enforced
        here, where routes and sessions actually consult them.
        """
        s = self.p.settings
        return bool(s.ledger) and bool(s.ledger_sso_enabled)

    def _opt_in_reason(self, s) -> str:
        if not s.ledger:
            return "the Ledger is not enabled (HERMCP_LEDGER)"
        return "browser SSO is not enabled (HERMCP_LEDGER_SSO)"

    @property
    def configured(self) -> bool:
        """Locally configured (enabled, mapped, HTTPS public URL) — no network, no IdP call."""
        return not self.error

    @property
    def error(self) -> str:
        """Why SSO is off, or ``""``. Never contacts the IdP."""
        s = self.p.settings
        if not self.opt_in:
            return self._opt_in_reason(s)
        why = ledger_sso_error(s)
        if why:
            return why
        # The shared Hermes OIDC adapter must be usable: switched on (HERMCP_OIDC_ENABLED) and a
        # local configuration the adapter itself accepts. The connector's *MCP* mapping
        # (HERMCP_OIDC_IDENTITIES) is deliberately NOT required — the Ledger has its own mapping and
        # its own audience, and refusing to start because the MCP list is empty would couple the two.
        if not s.oidc_enabled:
            return "OIDC is not enabled (HERMCP_OIDC_ENABLED)"
        if s.oidc_config_error:
            return s.oidc_config_error
        from . import oidc_adapter
        if not oidc_adapter.configured():
            # The adapter's own probe: local settings only, no discovery, no IdP contact.
            return ("the Hermes OIDC adapter is not usable "
                    "(dashboard.oauth.self_hosted issuer/client_id)")
        return ""

    @property
    def available(self) -> bool:
        return self.configured

    @property
    def state(self) -> str:
        """``""`` usable, ``"off"`` not switched on, ``"setup"`` switched on but incomplete.

        The only part of :attr:`error` an unauthenticated browser gets to see.
        """
        if not self.opt_in:
            return "off"
        return "setup" if self.error else ""

    @property
    def label(self) -> str:
        return self.p.settings.ledger_oidc_label or "Sign in with SSO"

    @property
    def session_ttl(self) -> float:
        ttl = float(getattr(self.p.settings, "ledger_session_ttl", SESSION_TTL_DEFAULT) or SESSION_TTL_DEFAULT)
        return min(max(ttl, 60.0), 86400.0)

    # -- identity mapping -----------------------------------------------------------------
    def _mapping_for(self, issuer: str, subject: str):
        """The key id an ``(issuer, subject)`` pair maps to RIGHT NOW, or ``None``.

        The single accessor for ``ledger_oidc_identities``: the login path and every later
        request resolve the pair through this one method, so there is one source of truth and one
        place where an unreadable settings object fails closed.
        """
        try:
            return self.p.settings.ledger_oidc_identities.get((issuer, subject)) or None
        except Exception as exc:  # noqa: BLE001 - unreadable settings is "no mapping"
            log.warning("ledger sso: identity map unreadable: %s", type(exc).__name__)
            return None

    def _mapped(self, identity: oidc_adapter.VerifiedIdentity):
        """The active key an identity maps to, re-read from the store (no cache, no widening)."""
        key_id = self._mapping_for(identity.issuer, identity.subject)
        if not key_id or identity.expires_at <= time.time():
            return None
        try:
            self.p.keystore._load()                   # a revoke/rotate made elsewhere is seen now
            rec = self.p.keystore._keys.get(key_id)   # by id only: a name must never resolve
        except Exception as exc:  # noqa: BLE001 - an unreadable store is "no mapping", not a crash
            log.warning("ledger sso: keystore unreadable: %s", type(exc).__name__)
            return None
        if rec is None or rec.disabled or rec.expired() or rec.id != key_id:
            return None
        return rec

    def _resolve(self, sid: str, secret: str) -> tuple[Optional[Session], str]:
        """``(session, reason)`` for presented cookie material.

        The cookie is only a handle; this record is the authority. A session is valid while its
        record exists, is not revoked, has not passed its deadline, and the mapping it was issued
        for still exists with the same token material. Every one of those can end it early.
        """
        if not sid or not secret or len(sid) > 128 or len(secret) > 128:
            return None, "revoked"
        with self._lock:
            rec = self._sessions.get(sid)
        if rec is None or rec.revoked:
            return None, "revoked"
        if not hmac.compare_digest(rec.secret.encode(), secret.encode()):
            # A handle with the wrong secret is not this session: refuse without a store lookup.
            return None, "revoked"
        if rec.surface != self.surface.name:
            # Issued by a different surface. Never resolve another surface's session here.
            return None, "revoked"
        if time.time() >= rec.expires:
            return None, "expired"
        if rec.native:
            return self._resolve_native(rec)
        try:
            self.p.keystore._load()
            key = self.p.keystore._keys.get(rec.key_id)
        except Exception as exc:  # noqa: BLE001 - an unreadable store is "no mapping", not a crash
            log.warning("ledger sso: keystore unreadable: %s", type(exc).__name__)
            return None, "revoked"
        if key is None or key.disabled or key.expired():
            # The mapping was removed or the key died while the session was live.
            return None, "revoked"
        if _fp(key) != rec.key_fp:
            # Rotation changed the token material under this session.
            return None, "revoked"
        # The mapping is the authority record, and it must still say what it said at login. An
        # admin revoking access removes the identity pair, or repoints it at a different key; both
        # leave the *keys* perfectly healthy, so the key checks above cannot catch them. Compared
        # against the live map on every request, through the same accessor the login path uses.
        if self._mapping_for(rec.issuer, rec.subject) != rec.key_id:
            return None, "revoked"
        return Session(key.id, _fp(key), Principal(key.id, key.name, key.scopes), rec.expires), ""

    def _resolve_native(self, rec: "_SessionRec") -> tuple[Optional[Session], str]:
        """A #228 native session: same record, same deadline, no key behind it."""
        from . import ledger_native          # #207 only: absent on the #206 branch
        if ledger_native.policy_error(self.p.settings):
            return None, "revoked"
        profile_id = self._native_ids.get(rec.sid)
        if profile_id is None:
            return None, "revoked"
        principal = ledger_native.read_only_principal(self.p, profile_id.split(":", 1)[-1])
        if principal is None:
            return None, "revoked"
        return Session(rec.sid, rec.key_fp, principal, rec.expires), ""

    # -- cookie helpers (an opaque handle into the session store, nothing more) -------------
    @staticmethod
    def _session_cookie_value(rec: "_SessionRec") -> str:
        """The cookie: the random id and the random secret, dot-separated. Nothing else.

        Deliberately carries no key id, no profile, no fingerprint and no credential. Two logins
        for the same key therefore produce unrelated values, and a value says nothing about who
        the holder is to anyone who reads it.
        """
        return f"{rec.sid}.{rec.secret}"

    def _issue(self, key_id: str, key_fp: str, principal_key: str, *, issuer: str = "",
               subject: str = "", native: bool = False, max_age: float) -> "_SessionRec":
        """Mint a session record and bound the store.

        `max_age` is already the minimum of everything that can end the session early; it is
        stored as an absolute deadline so the server's clock — not the browser's `max_age` — is
        the thing that ends it.
        """
        now = time.time()
        rec = _SessionRec(
            sid=secrets.token_urlsafe(24), secret=secrets.token_urlsafe(32),
            key_id=key_id, key_fp=key_fp or "", issuer=issuer or "", subject=subject or "",
            surface=self.surface.name, native=native,
            issued=now, expires=now + max(0.0, float(max_age)))
        with self._lock:
            self._prune_sessions(now)
            if len(self._sessions) >= MAX_SESSIONS:
                # Bounded: the oldest still-live session makes room. Revoked entries are purged
                # by _prune_sessions first, so the table cannot be filled with tombstones.
                for old in sorted(self._sessions, key=lambda k: self._sessions[k].issued)[:1]:
                    self._sessions.pop(old, None)
            self._sessions[rec.sid] = rec
        return rec

    def _prune_sessions(self, now: float) -> None:
        """Drop expired and revoked records: the store never grows without bound."""
        for sid in [s for s, r in self._sessions.items() if r.revoked or r.expires <= now]:
            self._sessions.pop(sid, None)

    def _deadline(self, identity, rec) -> float:
        """How long this session may live: the MINIMUM of every bound that applies.

        Configured TTL is a ceiling, not the answer. The IdP's own token expiry and the key's
        remaining lifetime both bind harder when they are shorter, and a session may never outlive
        either. Computed per login, never assumed — this is the only place the deadline is set.
        """
        idp = getattr(identity, "expires_at", None)
        idp_left = (float(idp) - time.time()) if isinstance(idp, (int, float)) else float("inf")
        return min(float(self.session_ttl), idp_left, self._key_lifetime(rec))

    @staticmethod
    def _key_lifetime(rec) -> float:
        """Seconds until the key itself expires: a session may not outlive its key."""
        expires = getattr(rec, "expires_at", None) or getattr(rec, "expires", None)
        if isinstance(expires, (int, float)) and not isinstance(expires, bool):
            return float(expires) - time.time()
        return float("inf")             # no expiry recorded: the key does not bind

    def _set_session(self, response: Response, rec) -> None:
        """Hand the browser the opaque handle for an already-recorded session."""
        max_age = max(1, int(rec.expires - time.time())) if isinstance(rec, _SessionRec) else 0
        response.set_cookie(self.surface.session_cookie, self._session_cookie_value(rec),
                            path=self.surface.cookie_path,
                            max_age=max_age, secure=True, httponly=True, samesite="lax")

    def _clear_session(self, response: Response) -> None:
        """Drop the cookie. Ending the session server-side is `revoke`, done by logout."""
        response.delete_cookie(self.surface.session_cookie, path=self.surface.cookie_path,
                               secure=True, httponly=True,
                               samesite="lax")

    def revoke(self, sid: str) -> None:
        """End exactly ONE browser session: logout, or an operator decision.

        The record is marked and dropped. Other sessions for the same key are untouched — and a
        later sign-in mints a new random id, so it cannot resurrect this one.
        """
        with self._lock:
            rec = self._sessions.get(sid)
            if rec is not None:
                self._sessions[sid] = _SessionRec(**{**rec.__dict__, "revoked": True})
                self._sessions.pop(sid, None)

    def resolve_session(self, request: Request):
        """``(Session, reason)`` for this surface's cookie — the record, not just the principal.

        `session_principal` answers "who"; a page that also needs the mapped key id, its token
        fingerprint and the exact deadline needs the session itself. Same store, same checks.

        The feature's own opt-in is enforced HERE, before the store is consulted: a cookie left
        over from an enabled period must not keep a surface working after the switch is turned
        off. A surface that merely asks "who is this" gets the same answer as one that asks "is
        this still allowed".
        """
        if not self.opt_in:
            return None, self._opt_in_reason(self.p.settings)
        creds = _creds(request, self.surface.session_cookie)
        if creds is None:
            return None, ""
        return self._resolve(*creds)

    def session_principal(self, request: Request) -> tuple[Optional[Principal], str]:
        """``(principal, reason)`` from the browser cookie. ``reason`` is set when a cookie was
        presented but no longer resolves (expired, revoked, rotated, forged)."""
        creds = _creds(request, self.surface.session_cookie)
        if creds is None:
            return None, ""
        session, reason = self._resolve(*creds)
        if session is None:
            return None, reason
        return session.principal, ""

    # -- routes ---------------------------------------------------------------------------
    def _lang(self, request: Request) -> str:
        from .ledger_sso_page import LANG_COOKIE, resolve_lang
        return resolve_lang(request.headers.get("accept-language", ""),
                            request.query_params.get("lang", "") or request.cookies.get(LANG_COOKIE, ""))

    def _next_path(self, request: Request) -> str:
        """Where to go back to after a sign-in: the page asked for, never an arbitrary target."""
        target = str(request.query_params.get("next", "") or "")
        if target:
            return _safe_return(target, self.surface.base)
        return _safe_return(request.url.path, self.surface.base)

    def login_screen(self, request: Request, message: str = "", status: int = 200) -> Response:
        """The login screen for an unauthenticated browser (the API-key path's replacement)."""
        from . import ledger_sso_page as P
        lang = self._lang(request)
        sso = self.available
        body = P.login_html(lang=lang, label=self.label, sso_available=sso,
                            sso_state=self.state,
                            csrf=self.csrf_token(request), next_path=self._next_path(request),
                            message=message)
        headers = csrf_headers()
        headers["Vary"] = "Cookie, Accept-Language"
        return self.answer(request, HTMLResponse(body, status_code=status, headers=headers))

    def signed_in_bar(self, request: Request, principal_name: str) -> str:
        """The session bar: which key the session is bound to, and the logout button."""
        from . import ledger_sso_page as P
        return P.logout_block(self._lang(request), self.csrf_token(request), principal_name)

    # -- transactions ---------------------------------------------------------------------
    def _prune(self, now: float) -> None:
        if self._pending:
            self._pending = {k: v for k, v in self._pending.items() if v.expires > now}

    async def start(self, request: Request) -> Response:
        """POST /ledger/auth/login: verify the CSRF token, then hand the browser to the IdP."""
        if not self.available:
            return self._not_available(request)
        form = await request.form()
        if not self._csrf_ok(request, str(form.get("csrf", ""))):
            return self._html(request, 400, message=reason_text("csrf"))
        return_to = _safe_return(str(form.get("next", "") or self.surface.base), self.surface.base)
        with self._lock:
            now = time.time()
            self._prune(now)
            if len(self._pending) + self._starting >= MAX_TRANSACTIONS:
                return self._html(request, 503, message=reason_text("unavailable"))
            self._starting += 1
        # The counter is decremented in ONE place, around everything that can raise or be
        # cancelled. Previously only the second `try` had a `finally`, so an adapter refusal, an
        # IdP error or a cancellation left `_starting` permanently raised and slowly starved the
        # surface of transactions until it answered 503 forever.
        try:
            try:
                transaction = await run_in_threadpool(
                    oidc_adapter.begin_login,
                    self.p.settings.public_origin + self.surface.callback_path)
            except oidc_adapter.OIDCError as exc:
                # Adapter refusal (configuration, discovery, issuer mismatch): the page never says why,
                # the log does (the adapter's message is already sanitized).
                log.warning("ledger sso: login could not start: %s", exc)
                return self._html(request, 503, unavailable=True)
            except Exception as exc:  # noqa: BLE001 - IdP outage is a readable state, not a 500
                log.warning("ledger sso: login could not start: %s", type(exc).__name__)
                return self._html(request, 503, unavailable=True)
            browser = secrets.token_urlsafe(32)
            with self._lock:
                self._prune(time.time())          # bounded recovery: expired entries make room
                if transaction.state in self._pending:
                    return self._html(request, 409, message=reason_text("failed"))
                self._pending[transaction.state] = _Pending(
                    transaction, browser, "", return_to, time.time() + TRANSACTION_TTL)
        finally:
            with self._lock:
                self._starting -= 1
        # A page that navigates on, not a 303: both pages holding this form send
        # `form-action 'self'`, and browsers apply that to the redirects of a form post as well, so
        # a redirect to the provider is silently dropped. A meta refresh ends the form navigation.
        from . import ledger_sso_page as P
        response = HTMLResponse(P.to_provider_html(transaction.authorization_url, self._lang(request)),
                                headers=csrf_headers())
        response.set_cookie(_bind_name(transaction.state, self.surface.bind_prefix), browser,
                            path=self.surface.cookie_path,
                            max_age=int(TRANSACTION_TTL), secure=True, httponly=True,
                            samesite="lax")
        return response

    async def callback(self, request: Request) -> Response:
        """GET /ledger/auth/callback: single-use, browser-bound completion of the transaction."""
        if not self.available:
            return self._not_available(request)
        state = request.query_params.get("state", "")
        code = request.query_params.get("code", "")
        # The state value comes from the adapter's provider (it round-trips it through the IdP);
        # the *pending table* is what makes it a Ledger transaction, so an MCP or foreign state is
        # simply not found — and a replayed one was consumed by the pop below.
        if (not state or len(state) > 1024
                or len(request.query_params.getlist("state")) != 1):
            return self._html(request, 400, message=reason_text("failed"))
        with self._lock:
            self._prune(time.time())
            pending = self._pending.pop(state, None)      # atomic single use, replay finds nothing
        if pending is None:
            return self._html(request, 400, message=reason_text("failed"))
        bound = request.cookies.get(_bind_name(state, self.surface.bind_prefix), "")
        if not bound or not hmac.compare_digest(bound.encode(), pending.browser.encode()):
            return self._html(request, 400, message=reason_text("failed"))
        if time.time() > pending.expires:
            return self._html(request, 400, message=reason_text("expired"))
        if request.query_params.get("error"):
            return self._html(request, 403, message=reason_text("loggedout_idp"))
        if not code or len(request.query_params.getlist("code")) != 1:
            return self._html(request, 400, message=reason_text("failed"))
        try:
            identity = await run_in_threadpool(oidc_adapter.complete_login, code, pending.transaction)
        except oidc_adapter.OIDCError:
            return self._html(request, 403, message=reason_text("failed"))
        rec = self._mapped(identity)
        if rec is None:
            return self._html(request, 403, message=reason_text("denied"))
        # The deadline is the MINIMUM of everything that can end this session, computed here —
        # never assumed. The configured TTL is only a ceiling; the IdP's own token expiry and the
        # key's remaining lifetime both bind harder when they are shorter.
        deadline = self._deadline(identity, rec)
        if deadline <= 0:
            return self._html(request, 403, message=reason_text("expired"))
        response = RedirectResponse(_safe_return(pending.return_to, self.surface.base),
                                    status_code=303, headers=HEADERS)
        response.delete_cookie(_bind_name(state, self.surface.bind_prefix),
                                   path=self.surface.cookie_path,
                                   secure=True, httponly=True,
                               samesite="lax")
        issued = self._issue(rec.id, _fp(rec), str(rec.id),
                             issuer=getattr(identity, "issuer", "") or "",
                             subject=getattr(identity, "subject", "") or "",
                             max_age=deadline)
        self._set_session(response, issued)
        return response

    async def logout(self, request: Request) -> Response:
        """POST logout: end the session in the browser *and* on the server. CSRF-protected."""
        form = await request.form()
        response = RedirectResponse(f"{self.surface.base}?reason=logout", status_code=303,
                                    headers=HEADERS)
        if self._csrf_ok(request, str(form.get("csrf", ""))):
            creds = _creds(request, self.surface.session_cookie)
            if creds is not None:
                self.revoke(creds[0])
            self._clear_session(response)
        return response

    def routes(self, page) -> list:
        """The three auth routes THIS surface answers, bound to `page`'s own landing behaviour.

        A second surface gets exactly the same session machinery on its own paths: no second
        callback, no second state namespace and no module constant that would make it answer on
        the Ledger's path by accident. `page` is only what to show when there is nothing to say -
        the surface owns everything that decides *whether* there is a session.
        """
        from starlette.routing import Route as _Route

        async def start(request: Request) -> Response:
            return await self.start(request)

        async def callback(request: Request) -> Response:
            return await self.callback(request)

        async def logout(request: Request) -> Response:
            return await self.logout(request)

        return [_Route(self.surface.login_path, start, methods=["POST"]),
                _Route(self.surface.callback_path, callback, methods=["GET"]),
                _Route(self.surface.logout_path, logout, methods=["POST"])]

    # -- CSRF -----------------------------------------------------------------------------
    # One per-process secret signs a random nonce per browser: the double-submit cookie pattern
    # without a server-side table, so a restart only invalidates in-flight forms. It carries no
    # identity and no key material — forging it gains nothing, because the form still has to come
    # from the same browser that later receives the session cookie.
    _csrf_secret: bytes = b""

    def _csrf_sig(self, nonce: str) -> str:
        if not type(self)._csrf_secret:
            type(self)._csrf_secret = secrets.token_bytes(32)
        return hmac.new(self._csrf_secret, nonce.encode(), hashlib.sha256).hexdigest()[:32]

    def _csrf_value(self, request: Request) -> str:
        """The browser's CSRF value: the existing valid one, or a fresh one (set on the answer)."""
        raw = request.cookies.get(self.surface.csrf_cookie, "")
        nonce, dot, sig = (raw or "").partition(".")
        if dot and nonce and hmac.compare_digest(self._csrf_sig(nonce), sig):
            return raw
        nonce = secrets.token_urlsafe(24)
        token = f"{nonce}.{self._csrf_sig(nonce)}"
        request.state.hermcp_csrf_new = token
        return token

    def csrf_token(self, request: Request) -> str:
        """The token for this browser's forms; :meth:`answer` stores the matching cookie."""
        return self._csrf_value(request)

    def _csrf_ok(self, request: Request, presented: str) -> bool:
        expected = self._csrf_value(request)
        if not presented:
            return False
        return hmac.compare_digest(str(expected).encode(), str(presented).encode())

    def answer(self, request: Request, response: Response) -> Response:
        """Attach the CSRF cookie to an answer that carried the token (login screen, page)."""
        token = getattr(request.state, "hermcp_csrf_new", "")
        if token:
            response.set_cookie(self.surface.csrf_cookie, token, path=self.surface.cookie_path,
                                secure=True, httponly=True,
                                samesite="strict", max_age=86400)
        return response

    # -- HTML answers ---------------------------------------------------------------------
    def _not_available(self, request: Request) -> Response:
        """404 for an auth route while SSO is off or incomplete, saying which of the two."""
        from . import ledger_sso_page as P
        strings = P.STRINGS[self._lang(request)]
        return self._html(request, 404, message=strings["sso_" + (self.state or "setup")])

    def _html(self, request: Request, status: int, unavailable: bool = False,
              message: str = "") -> Response:
        """A minimal answer for the auth routes, in the same card as the page's login screen."""
        from . import ledger_sso_page as P
        body = P.auth_result_html(status=status, unavailable=unavailable, message=message,
                                  label=self.label, lang=self._lang(request))
        response = HTMLResponse(body, status_code=status, headers=HEADERS)
        state = request.query_params.get("state", "")
        if state.startswith(self.surface.state_prefix):
            response.delete_cookie(_bind_name(state, self.surface.bind_prefix),
                                   path=self.surface.cookie_path,
                                   secure=True, httponly=True, samesite="lax")
        return response


def register(app) -> None:
    """Attach the handler methods the routes in ``server.HermcpApp`` name.

    Kept here (not in ``server.py``) so the whole session boundary — routes, transactions,
    cookies, HTML answers — lives in one module and can be reviewed and tested as one unit.
    """
    boundary = app.ledger_sso

    async def start(request: Request) -> Response:
        return await boundary.start(request)

    async def callback(request: Request) -> Response:
        return await boundary.callback(request)

    async def logout(request: Request) -> Response:
        return await boundary.logout(request)

    app.ledger_sso_start = start
    app.ledger_sso_callback = callback
    app.ledger_sso_logout = logout


def csrf_headers() -> dict[str, str]:
    """Headers for the login page: it is the only Ledger page that needs a form action to itself."""
    headers = dict(HEADERS)
    headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'self'; img-src 'self' data:; font-src 'self'; "
        "script-src 'unsafe-inline'; connect-src 'self'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'")
    return headers


def escape(value: str) -> str:
    return html.escape(str(value), quote=True)
