"""The approvals card page of the Ledger: sign in, see what waits for a person, decide it.

Two kinds of cards: calls hermcp refused (approval requests) and Hermes' own approvals and clarify questions.

Server-rendered forms without script. Deciding needs a session made by the login form here: a Bearer token, the
Ledger's read cookie and ``?key=`` never decide anything.

Who decides: the Hermes webapp login everything; an OIDC sign-in within the scope of the key its identity is mapped
to; a pasted hermcp key only with the `decide_requests` scope, and only what it could call itself (tool and
profile). A key without that switch sees its own requests.
Hermes' prompts: a key or OIDC sign-in needs the `approvals` scope and the profile to see them; a pasted key also
`decide_requests` to answer. Neither gets `session`, only `once` and `deny`.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import secrets
import time
from dataclasses import dataclass
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from . import webapp_auth
from .adapters import approval_ledger, hermes_prompts
from .adapters.approval_requests import LEGACY_PAGE_PATH, PAGE_PATH, visible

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
    kind: str           # "webapp" | "key" | "sso"
    subject: str        # key id, or the fingerprint of the webapp login
    csrf: str
    expires: float
    proof: str = ""     # key sessions: the key's hash, so rotating the key ends the session
    identity: tuple[str, str] = ("", "")    # sso sessions: issuer and subject, which must stay mapped to the key


class ApprovalPage:
    def __init__(self, app):
        self.app = app                       # HermcpApp
        # SSO for this page is the SHARED boundary, not a second login implementation: a second
        # LedgerSessions on its own Surface. It reuses _issue/_resolve/_deadline and the identity
        # mapping re-check, so CSRF, replay, expiry, revocation and the authority record are the
        # same code as the Ledger page's. What differs is only where it lives and what it is called.
        from . import ledger_sso
        self.sso = ledger_sso.LedgerSessions(app, surface=ledger_sso.APPROVALS)
        # key + webapp sessions stay this page's own (the seam has no notion of a pasted key or a
        # Hermes webapp login); they are never created by the OIDC path.
        self.sessions: dict[str, Session] = {}

    def routes(self) -> list[Route]:
        return [Route(PAGE_PATH, self.page, methods=["GET"]),
                # Existing links point at the pre-#231 location. Keep them working as a SAFE
                # redirect — GET only, no side effect. Never a write alias: a POST here must not
                # reach a handler, or the old URL would stay a second entry point to every action.
                Route(LEGACY_PAGE_PATH, self.legacy_redirect, methods=["GET"]),
                Route(PAGE_PATH + "/login", self.login, methods=["POST"]),
                Route(PAGE_PATH + "/oidc", self.sso_start, methods=["GET"]),
                Route(PAGE_PATH + "/decide", self.decide, methods=["POST"]),
                Route(PAGE_PATH + "/answer", self.answer, methods=["POST"]),
                Route(PAGE_PATH + "/logout", self.logout, methods=["POST"])]

    # -- who --------------------------------------------------------------------------
    async def _session(self, req: Request) -> tuple[Session | None, object]:
        """(live session, key record or None). The login behind it is checked again on every request.

        An SSO session is the shared boundary's: raised and revoked there, with the same deadline
        and the same identity-mapping re-check as the Ledger page. This method only asks it who the
        caller is and adapts the answer to this page's own shape.
        """
        seam_session, _reason = self.sso.resolve_session(req)
        if seam_session is not None:
            rec = None
            try:
                self.app.keystore._load()
                rec = self.app.keystore._keys.get(seam_session.key_id)
            except Exception:  # noqa: BLE001 - an unreadable store leaves no record, not a crash
                rec = None
            # Fail closed: the session names a key, so a missing or dead key means there is no
            # authority behind it any more. The earlier version returned the session with
            # rec=None, which let a revoked decision key keep answering.
            if rec is None or rec.disabled or rec.expired():
                return None, None
            return Session("sso", seam_session.key_id, self.sso.csrf_token(req),
                           seam_session.expires, seam_session.key_fp), rec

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
        return self._has_switch(session, rec) and self._within_scope(rec, request)

    @staticmethod
    def _has_switch(session: Session, rec) -> bool:
        """Whether this login may decide — the SAME rule for every way of signing in.

        A decision is an explicit authority, never a side effect of having signed in. An OIDC
        sign-in proves *who* someone is; it does not by itself grant the right to approve a
        request that another agent is blocked on. Both session kinds therefore have to carry the
        ``decide_requests`` scope on the key they act as, and an SSO session may not borrow it
        implicitly. What makes SSO different is only that the key is pinned by the identity map.
        """
        return bool(rec.scopes.decide_requests)

    def _may_see(self, session: Session, rec, request) -> bool:
        if self._may_decide(session, rec, request) or request.key_id == rec.id:
            return True
        return rec.scopes.approvals and self._within_scope(rec, request)

    def _may_see_prompt(self, session: Session, rec, prompt, *, with_text: bool = False) -> bool:
        """May this caller see this prompt — and, for a clarification, its question text?

        Two DIFFERENT grants, kept distinct exactly as the shipped clarify tool separates them:
        the approval path needs `approvals` (the `approvals_answer` tool carries that requirement);
        clarification *content* — question text and options — additionally needs `clarify`, which
        is never implied by `approvals` ("an answer is not permission", #205). Answering a
        clarification therefore stays on the approvals grant, while reading what it asks needs
        both. Collapsing them would let an approvals key read question text it was never granted.
        """
        if session.kind == "webapp":
            return True
        if prompt.kind == "clarify":
            # Listing clarifications is an approvals-surface tool; the TEXT is the clarify grant.
            tool = self.app.registry.tools.get("clarify_pending")
            if not (tool and rec.scopes.approvals and rec.scopes.tool_allowed(tool)[0]):
                return False
            if with_text and not rec.scopes.clarify:
                return False
            return bool(prompt.attributed and rec.scopes.profile_allowed(prompt.profile))
        tool = self.app.registry.tools.get("approvals_answer")
        return bool(tool and rec.scopes.approvals and rec.scopes.tool_allowed(tool)[0] and prompt.attributed
                    and rec.scopes.profile_allowed(prompt.profile))

    def _may_answer_prompt(self, session: Session, rec, prompt) -> bool:
        """Answering needs the SEE check, the switch — and, for a clarification, its own grants.

        A clarification's question text can be hidden from a key while the key still carries
        `approvals` + `decide_requests`: that combination must not let it POST an answer to a
        question it may not read. Answering a clarification therefore additionally requires the
        explicit `clarify` scope AND the `clarify_answer` tool permission — the same `tool_allowed`
        machinery that `deny_tools` feeds. Both are in ADDITION to the existing checks, never
        instead of them, and the webapp owner keeps exactly the rule it has today.
        """
        if not self._may_see_prompt(session, rec, prompt):
            return False
        if session.kind == "webapp":
            return True
        if prompt.kind == "clarify":
            if not rec.scopes.clarify:
                return False
            tool = self.app.registry.tools.get("clarify_answer")
            if not (tool and rec.scopes.tool_allowed(tool)[0]):
                return False
        return self._has_switch(session, rec)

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
            return self._html("<p>Anmeldung abgelehnt.</p>" + self._login_form(), 401)
        resp = self._back()
        self._start_session(req, resp, Session(kind, subject, "", 0, proof))
        return resp

    def _start_session(self, req: Request, resp: Response, session: Session) -> None:
        now = time.time()
        self.sessions = {k: v for k, v in self.sessions.items() if v.expires > now}
        while len(self.sessions) >= MAX_SESSIONS:
            self.sessions.pop(next(iter(self.sessions)))
        sid = secrets.token_urlsafe(32)
        session.csrf, session.expires = secrets.token_urlsafe(32), now + SESSION_TTL
        self.sessions[sid] = session
        resp.set_cookie(COOKIE, sid, max_age=SESSION_TTL, httponly=True, samesite="strict",
                        secure=self.app.client_info(req).proto == "https", path=PAGE_PATH)

    def _login_form(self) -> str:
        sso = self.sso.available
        # absolute: the provider returns to the public origin, where the cookie of the start has to be
        url = f"{self.app.settings.public_origin}{PAGE_PATH}/oidc" if sso else ""
        return _login_form(url, self.sso.label if sso else "")

    async def sso_start(self, req: Request) -> Response:
        """The sign-in entry: hand the browser the seam's own start form, pre-signed.

        The shared boundary's start endpoint is a CSRF-protected POST (that is what stops a third
        party from beginning a login for someone). A GET here therefore does not start the
        transaction itself - it returns a page that POSTs the form's own CSRF token to the seam,
        which then does all of the work: callback path, state namespace, binding cookie.
        """
        if (refused := self._guard(req)) is not None:
            return refused
        if self.app.limiter.blocked(self.app.client_ip(req)):
            return self._html("<p>Zu viele Fehlversuche. Später erneut versuchen.</p>", 429)
        if not self.sso.available:
            return self._html("<p>SSO ist nicht eingerichtet.</p>" + _back_link(), 404)
        token = self.sso.csrf_token(req)
        response = self._html(
            f'<p>Weiterleitung zum Identitätsanbieter …</p>'
            f'<form method="post" action="{html.escape(self.sso.surface.login_path)}">'
            f'<input type="hidden" name="csrf" value="{html.escape(token)}">'
            f'<input type="hidden" name="next" value="{html.escape(PAGE_PATH)}">'
            f'<button class="btn solid">Mit SSO anmelden</button></form>', 200)
        return self.sso.answer(req, response)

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
        """End the session in the browser AND on the shared boundary.

        The page's own cookie store is only half of it: an SSO session lives in the seam's record,
        so clearing a legacy cookie and leaving the record alive made "Abmelden" a no-op for the
        session the page actually uses. Both are ended here, through the same CSRF check the seam
        applies, and the browser cookie is cleared either way.
        """
        checked = await self._checked(req)
        if isinstance(checked, Response):
            return checked
        session, _rec = await self._session(req)
        if session is not None and session.kind == "sso":
            # Revoke through the one revocation path, never a second one. The cookie carries
            # "<sid>.<secret>"; revoke() keys on the sid alone, so the compound value has to be
            # split here — handing it over whole matched no record and revoked nothing.
            raw = req.cookies.get(self.sso.surface.session_cookie) or ""
            sid = raw.split(".", 1)[0]
            if sid:
                self.sso.revoke(sid)
        self.sessions.pop(req.cookies.get(COOKIE) or "", None)
        resp = self._back()
        resp.delete_cookie(COOKIE, path=PAGE_PATH)
        self.sso._clear_session(resp)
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
        by = _by(session, rec)
        if store.decide(request.id, verdict == "approve", by) is None:
            return self._html("<p>Diese Anfrage ist nicht mehr offen.</p>" + _back_link(), 409)
        log.info("approval %s %s by %s", request.id, request.status, by)
        self.app.audit.write(key_id=request.key_id, key_name=request.key_name, tool="approval_decide",
                             args={"request_id": request.id}, profile=request.profile, status=request.status,
                             duration_ms=0, detail=f"{request.tool} by {by}", meta={"via": "ledger"})
        return self._back()

    async def answer(self, req: Request) -> Response:
        checked = await self._checked(req)
        if isinstance(checked, Response):
            return checked
        session, rec, form = checked
        prompts, _ = await asyncio.to_thread(hermes_prompts.collect, self.app.settings)
        prompt = next((p for p in prompts if p.ref == form.get("ref")), None)
        if prompt is None:
            return self._html("<p>Diese Frage ist nicht mehr offen.</p>" + _back_link(), 409)
        if not self._may_answer_prompt(session, rec, prompt):
            return self._html("<p>Diese Anmeldung darf darauf nicht antworten.</p>" + _back_link(), 403)
        value = _answer_value(prompt, form, _choices(prompt, session))
        if value is None:
            return self._html("<p>Bitte eine angebotene Antwort wählen oder Text eingeben.</p>" + _back_link(), 400)
        try:
            taken = await asyncio.to_thread(hermes_prompts.answer, self.app.settings, prompt, value)
        except (OSError, ValueError):
            return self._html("<p>Das Gateway ist nicht erreichbar.</p>" + _back_link(), 502)
        if not taken:
            return self._html("<p>Diese Frage ist nicht mehr offen.</p>" + _back_link(), 409)
        by = _by(session, rec)
        decision = value if prompt.kind == "approval" else ""
        log.info("hermes %s prompt answered by %s", prompt.kind, by)
        if prompt.kind == "approval":
            ctx = SimpleNamespace(settings=self.app.settings, profile=prompt.profile, surface="ledger",
                                  principal=SimpleNamespace(client="", name=by))
            await asyncio.to_thread(approval_ledger.settle, ctx, session_key=prompt.session_key or None,
                                    run_id=prompt.run_id or None, approval_id=prompt.prompt_id, choice=value)
        self.app.audit.write(key_id="" if session.kind == "webapp" else rec.id,
                             key_name="webapp" if session.kind == "webapp" else rec.name,
                             tool="hermes_prompt_answer", args={"prompt_id": prompt.prompt_id},
                             profile=prompt.profile, status="ok", duration_ms=0,
                             detail=f"{prompt.kind} by {by}", meta={"via": "ledger", "decision": decision})
        return self._back()

    async def legacy_redirect(self, req: Request) -> Response:
        """The old page URL, as a 302 to the new one. GET only, and no state is touched.

        Query strings are carried over so a stale link lands where it meant to; nothing else is.
        """
        q = req.url.query
        return RedirectResponse(PAGE_PATH + (f"?{q}" if q else ""), status_code=302)

    async def page(self, req: Request) -> Response:
        if (refused := self._guard(req)) is not None:
            return refused
        session, rec = await self._session(req)
        if session is None:
            return self._html(self._login_form(), 200)
        cards = [_card(r, session.csrf, self._may_decide(session, rec, r))
                 for r in self.app.approvals.pending() if self._may_see(session, rec, r)]
        who = "Webapp-Login" if session.kind == "webapp" else f"Schlüssel {html.escape(rec.name)}"
        if session.kind == "sso":
            who = f"SSO, {who}"
        prompts, complete = await asyncio.to_thread(hermes_prompts.collect, self.app.settings)
        # A clarification whose text this key may not read is not shown at all — rendering it with
        # the question visible and only the button withheld would leak the grant's whole point.
        prompts = [p for p in prompts if self._may_see_prompt(session, rec, p, with_text=True)]
        hermes = [_prompt_card(p, session.csrf, _choices(p, session), self._may_answer_prompt(session, rec, p))
                  for p in prompts]
        note = "" if complete else '<p class="warn">▲ Das Gateway konnte nicht vollständig abgefragt werden.</p>'
        panels = cards + hermes
        grid = "".join(_numbered(p, i) for i, p in enumerate(panels, 1))
        state = f"▲ {len(panels)} offen" if panels else "● nichts offen"
        body = (f'<div class="page-head"><h1 class="page-title">freigaben<span class="dot">.</span></h1>'
                f'<span class="sub">{state}</span></div>{note}'
                + (f'<div class="ap-grid">{grid}</div>' if panels else '<p class="empty">Keine offenen Anfragen.</p>'))
        account = (f'<span class="chip green">Angemeldet: {who}</span><form method="post" '
                   f'action="{PAGE_PATH}/logout">{_csrf(session.csrf)}<button class="btn ghost">Abmelden</button></form>')
        # reloading would wipe an answer being typed
        return self._html(body, 200, refresh=not any(p.kind == "clarify" for p in prompts), account=account)

    def _html(self, body: str, status: int, refresh: bool = False, account: str = "", go: str = "") -> Response:
        meta = '<meta http-equiv="refresh" content="20">' if refresh else ""
        if go:
            meta = f'<meta http-equiv="refresh" content="0;url={go}">'
        return Response(
            '<!doctype html><html lang="de"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<meta name="robots" content="noindex, nofollow">{meta}<title>hermcp Freigaben</title>'
            '<link rel="stylesheet" href="/ledger/assets/app.css"></head><body><div class="shell">'
            '<nav class="nav" aria-label="Ledger-Navigation"><div class="nav-in">'
            '<a class="brand" href="/ledger"><b>hermcp</b> // ledger</a><div class="nav-links">'
            '<a class="nav-link" href="/ledger">Zum Ledger</a>'
            f'<a class="nav-link active" href="{PAGE_PATH}">▲ Freigaben</a></div>'
            + (f'<div class="nav-right">{account}</div>' if account else "") + '</div></nav>'
            f'<main class="page ap">{body}</main></div></body></html>',
            status_code=status, media_type="text/html", headers=HEADERS)


def _csrf(token: str) -> str:
    return f'<input type="hidden" name="csrf" value="{html.escape(token)}">'


def _back_link() -> str:
    return f'<p><a class="btn" href="{PAGE_PATH}">Zurück</a></p>'


def _panel(title: str, cmd: str, body: str, foot: str, form: str = "", accent: bool = True) -> str:
    """One Ledger tile. `title`, `cmd`, `body` and `foot` are HTML; `form` opens the form around body and foot."""
    return (f'<section class="panel{" accent" if accent else ""}"><header class="panel-head">'
            f'<span class="panel-no">__NO__ //</span><h2 class="panel-title">{title}</h2>'
            f'<span class="panel-cmd"><span class="p">$</span> {cmd}</span></header>{form}'
            f'<div class="panel-body">{body}</div><div class="panel-foot">{foot}</div>'
            f'{"</form>" if form else ""}</section>')


def _numbered(panel: str, number: int) -> str:
    return panel.replace("__NO__", f"{number:02d}", 1)


def _by(session: Session, rec) -> str:
    if session.kind == "webapp":
        return "webapp login"
    return f"{'sso ' if session.kind == 'sso' else ''}key {rec.id}"


def _login_form(sso_url: str = "", sso_label: str = "") -> str:
    def panel(title: str, cmd: str, fields: str) -> str:
        return _panel(title, cmd, fields, '<button class="btn solid">Anmelden</button>',
                      f'<form method="post" action="{PAGE_PATH}/login">', accent=False)

    webapp = panel("Hermes-Webapp-Login", "login --webapp",
                   '<input name="username" autocomplete="username" placeholder="Benutzername" required>'
                   '<input name="password" type="password" autocomplete="current-password" placeholder="Passwort" '
                   'required>')
    key = panel("hermcp-Schlüssel", "login --key",
                '<input name="key" type="password" autocomplete="off" placeholder="hmcp_…" required>')
    panels = [webapp, key]
    if sso_url:
        # The configured label (HERMCP_OIDC_LABEL) is what names the button, the same text the
        # Ledger's own login screen shows. Escaped: it is display text from configuration.
        panels.append(_panel("Single Sign-on", "login --oidc",
                             '<p>Über den Identitätsanbieter, im Scope des zugeordneten Schlüssels.</p>',
                             f'<a class="btn" href="{html.escape(sso_url)}">'
                             f'{html.escape(sso_label or "Mit SSO anmelden")}</a>',
                             accent=False))
    grid = "".join(_numbered(p, i) for i, p in enumerate(panels, 1))
    return (f'<div class="page-head"><h1 class="page-title">freigaben<span class="dot">.</span></h1></div>'
            f'<div class="ap-grid">{grid}</div>')


def _card(r, csrf: str, may_decide: bool) -> str:
    e = html.escape
    rows = "".join(f'<b>{e(k)}</b><pre>{e(v)}</pre>' for k, v in r.shown.items())
    old = f'<b>bisheriger Wert</b><pre>{e(r.old)}</pre>' if r.old is not None else ""
    warn = ('<p class="warn">▲ Warnung: ${VAR} kopiert ein gespeichertes Geheimnis an diese Stelle.</p>'
            if r.warning else "")
    left = max(0, int(r.expires - time.time()) // 60)
    body = (f'<p class="ap-meta">Schlüssel {e(r.key_name)}, Profil {e(r.profile)}, noch {left} min</p>'
            f'<p>{e(r.reasons)}</p>{warn}{rows}{old}')
    if not may_decide:
        return _panel(e(r.tool), "approve", body, "Diese Anmeldung darf darüber nicht entscheiden.")
    form = (f'<form method="post" action="{PAGE_PATH}/decide">{_csrf(csrf)}'
            f'<input type="hidden" name="id" value="{e(r.id)}">')
    return _panel(e(r.tool), "approve", body,
                  '<button class="btn solid" name="verdict" value="approve">Einmal freigeben</button>'
                  '<button class="btn red" name="verdict" value="deny">Ablehnen</button>', form)


LABELS = {"once": "Einmal erlauben", "session": "Für diese Sitzung", "deny": "Ablehnen"}
STYLES = {"once": "btn solid", "session": "btn", "deny": "btn red"}


def _choices(prompt, session: Session) -> list[str]:
    """What this sign-in may answer: a clarify question's options, or the approval choices."""
    if prompt.kind == "clarify":
        return prompt.choices
    return [c for c in prompt.choices if session.kind == "webapp" or c != "session"]


def _answer_value(prompt, form: dict[str, str], choices: list[str]) -> str | None:
    """The value to send, from the options offered now; None when the form holds no usable answer."""
    if prompt.kind == "approval":
        return form.get("choice") if form.get("choice") in choices else None
    if form.get("skip"):
        return ""
    picked = [label for i, label in enumerate(choices)
              if (form.get(f"pick{i}") if prompt.multi_select else form.get("pick") == str(i))]
    own = (form.get("text") or "").strip()
    if prompt.multi_select:
        picked += [own] if own else []
        return json.dumps(picked, ensure_ascii=False) if picked else None
    return own or (picked[0] if picked else None)


def _prompt_card(p, csrf: str, choices: list[str], may_answer: bool) -> str:
    e = html.escape
    shown = [visible(c) for c in p.choices]
    where = f"Lauf {p.run_id}" if p.source == "run" else f"Sitzung {p.session_key}"
    title, cmd = (("Hermes fragt", "clarify") if p.kind == "clarify"
                  else ("Hermes will freigeben lassen", "approval"))
    body = (f'<p class="ap-meta">Profil {e(p.profile)}, {e(visible(where))}</p><pre>{e(visible(p.text))}</pre>'
            + (f"<p>{e(visible(p.description))}</p>" if p.description else ""))
    if not may_answer:
        return _panel(title, cmd, body, "Diese Anmeldung darf darauf nicht antworten.")
    form = (f'<form method="post" action="{PAGE_PATH}/answer">{_csrf(csrf)}'
            f'<input type="hidden" name="ref" value="{p.ref}">')
    if p.kind == "approval":
        buttons = "".join(f'<button class="{STYLES[c]}" name="choice" value="{c}">{LABELS[c]}</button>'
                          for c in choices)
        return _panel(title, cmd, body, buttons, form)
    kind = "checkbox" if p.multi_select else "radio"
    options = "".join(
        f'<label class="ap-option"><input type="{kind}" name="{f"pick{i}" if p.multi_select else "pick"}" '
        f'value="{i}">{e(c)}</label>' for i, c in enumerate(shown))
    body += f'{options}<input type="text" name="text" placeholder="Eigene Antwort" maxlength="4000">'
    return _panel(title, cmd, body, '<button class="btn solid">Antworten</button>'
                  '<button class="btn ghost" name="skip" value="1">Überspringen</button>', form)
