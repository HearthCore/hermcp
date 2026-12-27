"""The approvals card page of the Ledger: sign in, see open requests, decide them.

Server-rendered forms without script. Deciding needs a session made by the login form here: a Bearer token, the
Ledger's read cookie and ``?key=`` never decide anything.

Who decides: the Hermes webapp login everything; a hermcp key only with the `decide_requests` scope, and only what
it could call itself (tool and profile). A key without that switch sees its own requests.
"""
from __future__ import annotations

import asyncio
import html
import logging
import secrets
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from . import webapp_auth
from .adapters.approval_requests import PAGE_PATH

log = logging.getLogger("hermcp.ledger_approvals")

COOKIE = "hermcp_decide"
SESSION_TTL = 30 * 60
MAX_SESSIONS = 100
MAX_FORM = 8_000
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": ("default-src 'none'; style-src 'self' 'unsafe-inline'; font-src 'self'; "
                                "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
    "X-Frame-Options": "DENY",
}


@dataclass
class Session:
    kind: str           # "webapp" | "key"
    subject: str        # key id, or the fingerprint of the webapp login
    csrf: str
    expires: float
    proof: str = ""     # key sessions: the key's hash, so rotating the key ends the session


class ApprovalPage:
    def __init__(self, app):
        self.app = app                       # HermcpApp
        self.sessions: dict[str, Session] = {}

    def routes(self) -> list[Route]:
        return [Route(PAGE_PATH, self.page, methods=["GET"]),
                Route(PAGE_PATH + "/login", self.login, methods=["POST"]),
                Route(PAGE_PATH + "/decide", self.decide, methods=["POST"]),
                Route(PAGE_PATH + "/logout", self.logout, methods=["POST"])]

    # -- who --------------------------------------------------------------------------
    async def _session(self, req: Request) -> tuple[Session | None, object]:
        """(live session, key record or None). The login behind it is checked again on every request."""
        sid = req.cookies.get(COOKIE) or ""
        s = self.sessions.get(sid)
        if s is None:
            return None, None
        rec = None
        if time.time() < s.expires:
            if s.kind == "webapp":
                if await asyncio.to_thread(webapp_auth.current) == s.subject:
                    return s, None
            else:
                self.app.keystore._load()
                rec = self.app.keystore._keys.get(s.subject)
                if rec is not None and not rec.disabled and not rec.expired() and rec.hash == s.proof:
                    return s, rec
        self.sessions.pop(sid, None)
        return None, None

    def _within_scope(self, rec, request) -> bool:
        """Could this key make that call itself (tool and profile)?"""
        tool = self.app.registry.tools.get(request.tool)
        if tool is None or not rec.scopes.tool_allowed(tool)[0]:
            return False
        return rec.scopes.profile_allowed(request.profile) if tool.profile_aware else not rec.scopes.restricted

    def _may_decide(self, session: Session, rec, request) -> bool:
        if session.kind == "webapp":
            return True
        return rec.scopes.decide_requests and self._within_scope(rec, request)

    def _may_see(self, session: Session, rec, request) -> bool:
        if self._may_decide(session, rec, request) or request.key_id == rec.id:
            return True
        return rec.scopes.approvals and self._within_scope(rec, request)

    # -- requests ---------------------------------------------------------------------
    def _guard(self, req: Request) -> Response | None:
        denied = self.app._ledger_denied(req)
        if denied is not None:
            return denied
        if req.method == "POST":                 # forms of this page only
            origin = req.headers.get("origin", "")
            own = urlsplit(origin).netloc == req.headers.get("host", "") and bool(origin)
            if not (own or (origin and origin == self.app.settings.public_origin)):
                return self._html("<p>Anfrage von einer anderen Seite abgelehnt.</p>", 403)
        return None

    async def _form(self, req: Request) -> dict[str, str] | None:
        body = b""
        async for chunk in req.stream():
            body += chunk
            if len(body) > MAX_FORM:
                return None
        return {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}

    def _back(self) -> RedirectResponse:
        return RedirectResponse(PAGE_PATH, status_code=303, headers=HEADERS)

    async def login(self, req: Request) -> Response:
        if (refused := self._guard(req)) is not None:
            return refused
        ip = self.app.client_ip(req)
        if self.app.limiter.blocked(ip):
            return self._html("<p>Zu viele Fehlversuche. Später erneut versuchen.</p>", 429)
        form = await self._form(req)
        if form is None:
            return self._html("<p>Eingabe zu groß.</p>", 413)
        kind, subject, proof = "", "", ""
        if form.get("key"):
            rec = self.app.keystore.authenticate(form["key"].strip())
            if rec is not None:
                kind, subject, proof = "key", rec.id, rec.hash
        elif form.get("username") and form.get("password"):
            fingerprint = await asyncio.to_thread(webapp_auth.verify, form["username"], form["password"])
            if fingerprint:
                kind, subject = "webapp", fingerprint
        if not kind:
            self.app.limiter.fail(ip)
            return self._html("<p>Anmeldung abgelehnt.</p>" + _login_form(), 401)
        now = time.time()
        self.sessions = {k: v for k, v in self.sessions.items() if v.expires > now}
        while len(self.sessions) >= MAX_SESSIONS:
            self.sessions.pop(next(iter(self.sessions)))
        sid = secrets.token_urlsafe(32)
        self.sessions[sid] = Session(kind, subject, secrets.token_urlsafe(32), now + SESSION_TTL, proof)
        resp = self._back()
        resp.set_cookie(COOKIE, sid, max_age=SESSION_TTL, httponly=True, samesite="strict",
                        secure=self.app.client_info(req).proto == "https", path=PAGE_PATH)
        return resp

    async def _checked(self, req: Request):
        """(session, key record, form) for a POST that carries the session's CSRF token, else a refusal."""
        if (refused := self._guard(req)) is not None:
            return refused
        session, rec = await self._session(req)
        form = await self._form(req)
        if session is None:
            return self._back()
        if form is None or not secrets.compare_digest(form.get("csrf", "").encode(), session.csrf.encode()):
            return self._html("<p>Formular ungültig. Seite neu laden.</p>", 403)
        return session, rec, form

    async def logout(self, req: Request) -> Response:
        checked = await self._checked(req)
        if isinstance(checked, Response):
            return checked
        self.sessions.pop(req.cookies.get(COOKIE) or "", None)
        resp = self._back()
        resp.delete_cookie(COOKIE, path=PAGE_PATH)
        return resp

    async def decide(self, req: Request) -> Response:
        checked = await self._checked(req)
        if isinstance(checked, Response):
            return checked
        session, rec, form = checked
        verdict = form.get("verdict")
        store = self.app.approvals
        request = next((r for r in store.pending() if r.id == form.get("id")), None)
        if verdict not in ("approve", "deny") or request is None:
            return self._html("<p>Diese Anfrage ist nicht mehr offen.</p>" + _back_link(), 409)
        if not self._may_decide(session, rec, request):
            return self._html("<p>Diese Anmeldung darf darüber nicht entscheiden.</p>" + _back_link(), 403)
        by = "webapp login" if session.kind == "webapp" else f"key {rec.id}"
        if store.decide(request.id, verdict == "approve", by) is None:
            return self._html("<p>Diese Anfrage ist nicht mehr offen.</p>" + _back_link(), 409)
        log.info("approval %s %s by %s", request.id, request.status, by)
        self.app.audit.write(key_id=request.key_id, key_name=request.key_name, tool="approval_decide",
                             args={"request_id": request.id}, profile=request.profile, status=request.status,
                             duration_ms=0, detail=f"{request.tool} by {by}", meta={"via": "ledger"})
        return self._back()

    async def page(self, req: Request) -> Response:
        if (refused := self._guard(req)) is not None:
            return refused
        session, rec = await self._session(req)
        if session is None:
            return self._html(_login_form(), 200)
        cards = [_card(r, session.csrf, self._may_decide(session, rec, r))
                 for r in self.app.approvals.pending() if self._may_see(session, rec, r)]
        who = "Webapp-Login" if session.kind == "webapp" else f"Schlüssel {html.escape(rec.name)}"
        body = (f'<p>Angemeldet: {who} <form method="post" action="{PAGE_PATH}/logout">{_csrf(session.csrf)}'
                '<button>Abmelden</button></form></p>'
                + ("".join(cards) or "<p>Keine offenen Anfragen.</p>"))
        return self._html(body, 200, refresh=True)

    def _html(self, body: str, status: int, refresh: bool = False) -> Response:
        meta = '<meta http-equiv="refresh" content="20">' if refresh else ""
        return Response(
            '<!doctype html><html lang="de"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<meta name="robots" content="noindex, nofollow">{meta}<title>hermcp Freigaben</title>'
            '<link rel="stylesheet" href="/ledger/assets/app.css"><style>'
            '.ap{max-width:760px;margin:0 auto;padding:16px}.ap form{display:inline}'
            '.card{border:1px solid #3a3f4b;border-radius:8px;padding:12px;margin:12px 0}'
            '.ap pre{white-space:pre-wrap;word-break:break-all;margin:2px 0 8px}.warn{color:#ffb020}'
            '.ap input{display:block;margin:4px 0 8px;padding:8px;width:100%;max-width:360px}'
            '.ap button{padding:8px 16px;margin-right:8px;background:#232833;color:#e7e9ec;'
            'border:1px solid #6b7280;border-radius:6px;cursor:pointer}</style></head><body><main class="ap">'
            f'<h1>Freigaben</h1><p><a href="/ledger">Zum Ledger</a></p>{body}</main></body></html>',
            status_code=status, media_type="text/html", headers=HEADERS)


def _csrf(token: str) -> str:
    return f'<input type="hidden" name="csrf" value="{html.escape(token)}">'


def _back_link() -> str:
    return f'<p><a href="{PAGE_PATH}">Zurück</a></p>'


def _login_form() -> str:
    return (f'<div class="card"><h2>Hermes-Webapp-Login</h2><form method="post" action="{PAGE_PATH}/login">'
            '<input name="username" autocomplete="username" placeholder="Benutzername" required>'
            '<input name="password" type="password" autocomplete="current-password" placeholder="Passwort" required>'
            '<button>Anmelden</button></form></div>'
            f'<div class="card"><h2>hermcp-Schlüssel</h2><form method="post" action="{PAGE_PATH}/login">'
            '<input name="key" type="password" autocomplete="off" placeholder="hmcp_…" required>'
            '<button>Anmelden</button></form></div>')


def _card(r, csrf: str, may_decide: bool) -> str:
    e = html.escape
    rows = "".join(f"<div><b>{e(k)}</b><pre>{e(v)}</pre></div>" for k, v in r.shown.items())
    old = f"<div><b>bisheriger Wert</b><pre>{e(r.old)}</pre></div>" if r.old is not None else ""
    warn = ('<p class="warn">Warnung: ${VAR} kopiert ein gespeichertes Geheimnis an diese Stelle.</p>'
            if r.warning else "")
    buttons = (f'<form method="post" action="{PAGE_PATH}/decide">{_csrf(csrf)}'
               f'<input type="hidden" name="id" value="{e(r.id)}">'
               '<button name="verdict" value="approve">Einmal freigeben</button>'
               '<button name="verdict" value="deny">Ablehnen</button></form>'
               if may_decide else "<p>Diese Anmeldung darf darüber nicht entscheiden.</p>")
    left = max(0, int(r.expires - time.time()) // 60)
    return (f'<div class="card"><h2>{e(r.tool)}</h2><p>Schlüssel {e(r.key_name)}, Profil {e(r.profile)}, '
            f'noch {left} min</p><p>{e(r.reasons)}</p>{warn}{rows}{old}{buttons}</div>')
