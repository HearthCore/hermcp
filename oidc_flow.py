"""HermCP's browser-bound, single-use OIDC consent transaction."""
from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from . import oidc_adapter
from .settings import oidc_error

CALLBACK_PATH = "/authorize/oidc/auth/callback"
COOKIE_PATH = "/authorize/oidc"
TRANSACTION_TTL = 300
MAX_TRANSACTIONS = 512
MAX_PAGE_LOGINS = 64     # sign-ins to a page of hermcp itself (`rid` ""): the oldest one makes room
HEADERS = {
    "Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'",
}


def _consent_headers(redirect_uri: str) -> dict[str, str] | None:
    """Allow the validated OAuth client's origin for the consent POST redirect."""
    if (not isinstance(redirect_uri, str) or not redirect_uri
            or any(ord(c) < 0x21 or ord(c) == 0x7f for c in redirect_uri)):
        return None
    try:
        parts = urlsplit(redirect_uri)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if (parts.scheme not in {"https", "http"} or not host
            or parts.username is not None or parts.password is not None
            or "#" in redirect_uri):
        return None
    if not re.fullmatch(r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)*[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?|[0-9.]+|::1", host):
        return None
    if parts.scheme == "http" and host.lower() not in {"localhost", "127.0.0.1", "::1"}:
        return None
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority += f":{port}"
    headers = dict(HEADERS)
    headers["Content-Security-Policy"] = (
        f"default-src 'none'; form-action 'self' {parts.scheme}://{authority}; frame-ancestors 'none'")
    return headers


@dataclass(frozen=True)
class _PendingLogin:
    rid: str
    transaction: oidc_adapter.LoginTransaction = field(repr=False)
    browser: str = field(repr=False)
    expires: float


@dataclass(frozen=True)
class _PendingConsent:
    rid: str
    state: str = field(repr=False)
    browser: str = field(repr=False)
    identity: oidc_adapter.VerifiedIdentity
    key_id: str
    key_fp: str = field(repr=False)
    scopes: dict
    expires: float


def _cookie_name(state: str) -> str:
    return "hmcp_oidc_" + hashlib.sha256(state.encode()).hexdigest()[:32]


def _error(status: int = 400) -> HTMLResponse:
    return HTMLResponse("OIDC authorization failed. Start again from the client.",
                        status_code=status, headers=HEADERS)


def _matches(req: Request, state: str, browser: str) -> bool:
    cookie = req.cookies.get(_cookie_name(state), "")
    return secrets.compare_digest(cookie.encode(), browser.encode())


class OIDCFlow:
    def __init__(self, provider):
        self.p = provider
        self.available = (provider.s.oidc_enabled and not oidc_error(provider.s)
                          and oidc_adapter.configured())
        self._logins: dict[str, _PendingLogin] = {}
        self._consents: dict[str, _PendingConsent] = {}
        self._starting = 0
        self.page_login = None          # set by the approvals page: (request, identity, key record) -> response

    def _prune(self, now: float) -> None:
        self._logins = {k: v for k, v in self._logins.items() if v.expires > now}
        self._consents = {k: v for k, v in self._consents.items() if v.expires > now}

    def _mapped_key(self, identity: oidc_adapter.VerifiedIdentity):
        key_id = self.p.s.oidc_identities.get((identity.issuer, identity.subject))
        if not key_id or identity.expires_at <= time.time():
            return None
        try:
            rec = self.p.keys.get(key_id)
            if rec.id != key_id or rec.disabled or rec.expired():
                return None
            return rec
        except Exception:
            return None

    async def start(self, req: Request) -> Response:
        if not self.available:
            return _error(404)
        form = await req.form()
        rid = str(form.get("rid", ""))
        with self.p._lock:
            now = time.time()
            self._prune(now)
            pending = self.p._peek(rid)
            if not pending:
                return _error()
            if len(self._logins) + len(self._consents) + self._starting >= MAX_TRANSACTIONS:
                return _error(503)
            self._starting += 1
        try:
            transaction = await run_in_threadpool(
                oidc_adapter.begin_login, self.p.s.public_origin + CALLBACK_PATH)
            browser = secrets.token_urlsafe(32)
            with self.p._lock:
                pending = self.p._peek(rid)
                if pending is None or transaction.state in self._logins:
                    return _error()
                expires = min(pending["exp"], time.time() + TRANSACTION_TTL)
                self._logins[transaction.state] = _PendingLogin(rid, transaction, browser, expires)
            response = RedirectResponse(transaction.authorization_url, status_code=303, headers=HEADERS)
            response.set_cookie(_cookie_name(transaction.state), browser, path=COOKIE_PATH,
                                max_age=TRANSACTION_TTL, secure=True, httponly=True, samesite="lax")
            return response
        except oidc_adapter.OIDCError:
            return _error(503)
        finally:
            with self.p._lock:
                self._starting -= 1

    async def start_page_login(self) -> Response:
        """Send the browser to the identity provider for `page_login`; no connector transaction is involved."""
        if not self.available or self.page_login is None:
            return _error(404)
        try:
            transaction = await run_in_threadpool(
                oidc_adapter.begin_login, self.p.s.public_origin + CALLBACK_PATH)
        except oidc_adapter.OIDCError:
            return _error(503)
        browser = secrets.token_urlsafe(32)
        with self.p._lock:
            now = time.time()
            self._prune(now)
            if transaction.state in self._logins:
                return _error()
            mine = [k for k, v in self._logins.items() if not v.rid]
            for state in mine[:max(0, len(mine) - MAX_PAGE_LOGINS + 1)]:
                del self._logins[state]
            self._logins[transaction.state] = _PendingLogin("", transaction, browser, now + TRANSACTION_TTL)
        response = RedirectResponse(transaction.authorization_url, status_code=303, headers=HEADERS)
        response.set_cookie(_cookie_name(transaction.state), browser, path=COOKIE_PATH,
                            max_age=TRANSACTION_TTL, secure=True, httponly=True, samesite="lax")
        return response

    async def callback(self, req: Request) -> Response:
        if not self.available:
            return _error(404)
        state = req.query_params.get("state", "")
        code = req.query_params.get("code", "")
        if not state or len(state) > 1024:
            return _error()
        with self.p._lock:
            self._prune(time.time())
            login = self._logins.get(state)
            if login is None or not _matches(req, state, login.browser):
                return _error()
            self._logins.pop(state)
            if login.rid and self.p._peek(login.rid) is None:
                return _error()
        if (req.query_params.get("error") or not code
                or len(req.query_params.getlist("state")) != 1
                or len(req.query_params.getlist("code")) != 1):
            return _error()
        try:
            identity = await run_in_threadpool(oidc_adapter.complete_login, code, login.transaction)
        except oidc_adapter.OIDCError:
            return _error(403)
        if not login.rid:
            rec = self._mapped_key(identity)
            if rec is None or self.page_login is None:
                return _error(403)
            response = self.page_login(req, identity, rec)
            response.delete_cookie(_cookie_name(state), path=COOKIE_PATH,
                                   secure=True, httponly=True, samesite="lax")
            return response
        with self.p._lock:
            pending = self.p._peek(login.rid)
            rec = self._mapped_key(identity)
            now = time.time()
            if pending is None or rec is None or login.expires <= now:
                return _error(403)
            if len(self._logins) + len(self._consents) + self._starting >= MAX_TRANSACTIONS:
                return _error(503)
            nonce = secrets.token_urlsafe(32)
            scopes = rec.scopes.to_dict()
            expiry = min(pending["exp"], login.expires, identity.expires_at)
            self._consents[nonce] = _PendingConsent(
                login.rid, state, login.browser, identity, rec.id, rec.hash[:16], scopes, expiry)
            client = html.escape(str(pending["client_id"]))
            key = html.escape(rec.name)
            authority = html.escape(json.dumps(scopes, sort_keys=True))
            redirect_uri = str(pending["params"].redirect_uri)
            consent_headers = _consent_headers(redirect_uri)
            if consent_headers is None:
                self._consents.pop(nonce, None)
                return _error(403)
        return HTMLResponse(
            f'<!doctype html><html lang="en"><meta charset="utf-8"><title>Authorize connector</title>'
            f'<h1>Authorize connector</h1><p>Client: {client}</p><p>Mapped key: {key}</p>'
            f'<pre>{authority}</pre><form method="post" action="/authorize/oidc/consent">'
            f'<input type="hidden" name="consent" value="{nonce}">'
            '<button name="decision" value="allow">Authorize</button>'
            '<button name="decision" value="deny">Deny</button></form></html>',
            headers=consent_headers)

    async def consent(self, req: Request) -> Response:
        if not self.available:
            return _error(404)
        form = await req.form()
        nonce = str(form.get("consent", ""))
        with self.p._lock:
            self._prune(time.time())
            pending = self._consents.get(nonce)
            if pending is None or not _matches(req, pending.state, pending.browser):
                return _error()
            self._consents.pop(nonce)
            rec = self._mapped_key(pending.identity)
            if (form.get("decision") != "allow" or rec is None or rec.id != pending.key_id
                    or rec.scopes.to_dict() != pending.scopes
                    or not secrets.compare_digest(rec.hash[:16], pending.key_fp)):
                response = _error(403)
            else:
                response = self.p._issue_code(pending.rid, pending.key_id, pending.key_fp)
        response.delete_cookie(_cookie_name(pending.state), path=COOKIE_PATH,
                               secure=True, httponly=True, samesite="lax")
        return response


class RedactOIDCCallback(logging.Filter):
    """Uvicorn access records include the request target, including callback code/state."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5:
            target = args[2]
            if isinstance(target, str) and target.split("?", 1)[0] == CALLBACK_PATH:
                record.args = (*args[:2], CALLBACK_PATH, *args[3:])
        return True
