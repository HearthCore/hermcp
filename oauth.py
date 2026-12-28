"""OAuth 2.1 authorization server for Claude.ai custom connectors.

Built on the MCP SDK auth module shipped in the Hermes venv (``mcp.server.auth``): request
parsing/validation for /authorize and /token (PKCE S256, redirect_uri matching, code expiry) is the
SDK's; this module supplies the provider (storage, the paste-key consent page) and the metadata.

Design (docs/oauth.md):
- one static confidential client (client_id + client_secret, shown once, stored salted-hashed),
  ``client_secret_post``; optional dynamic client registration (RFC 7591, ``HERMCP_OAUTH_DCR=1``)
  whose clients are either public (``none``, PKCE only) or confidential (``client_secret_post``);
- redirect_uri: exact match against the configured allowlist (Claude callbacks by default); a
  dynamically registered client may also use loopback ``http`` callbacks (RFC 8252);
- PKCE S256 mandatory; token revocation (RFC 7009) at ``/revoke``;
- /authorize shows a page where the user pastes an ``hmcp_`` key; the issued tokens are bound to
  that key and inherit its CURRENT scopes on every request (revoke/rotate/expire the key and the
  tokens die with it);
- opaque ``token_urlsafe(32)`` tokens, stored as SHA-256 hashes, access 1h / refresh 30d rotating
  / code 60s; ``resource`` is bound at issue time and checked on use.
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus

from urllib.parse import urlsplit

from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.client_auth import AuthenticationError, ClientAuthenticator
from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
                                      RefreshToken, TokenError, construct_redirect_uri)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import client_ip
from .keys import KeyStore
from .registry import Principal
from .settings import Settings

SCOPE = "hermes"
CODE_TTL = 60
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
PENDING_TTL = 600
MAX_CONSENT_TRIES = 5
CLIENT_FILE = "oauth-client.json"
DCR_FILE = "oauth-dcr-clients.json"
TOKEN_FILE = "oauth-tokens.json"
DEFAULT_CLIENT_ID = "hermcp-claude"
MAX_DCR_CLIENTS = 100          # unauthenticated registration: bounded store, never unbounded growth
MAX_REGISTER_BODY = 16 * 1024
MAX_FORM_BODY = 64 * 1024      # /token, /revoke and the consent forms
MAX_PENDING = 100              # authorization requests waiting for consent; the oldest goes first
REGISTER_PER_MIN = 10          # per client address
AUTHORIZE_PER_MIN = 30         # per client address
DCR_UNUSED_TTL = 24 * 3600     # a registration nobody ever authorized is dropped after this
REUSE_GRACE = 30               # a rotated refresh token seen again within this is a retry, not theft
LOCK_FILE = "oauth.lock"
TOKEN_KINDS = ("access", "refresh", "used")
log = logging.getLogger("hermcp")
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _secret_digest(salt: str, secret: str) -> str:
    return hmac.new(bytes.fromhex(salt), secret.encode(), hashlib.sha256).hexdigest()


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".oauth-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


_thread_lock = threading.RLock()


class _store_lock:
    """Serialise changes to the token and client stores across processes (server vs. `hermes hermcp oauth`).

    A class, not `contextlib.contextmanager`: the SDK's TokenError is a frozen dataclass, which the
    generator form cannot pass through."""

    def __init__(self, data_dir: Path):
        self.dir = Path(data_dir)

    def __enter__(self) -> None:
        _thread_lock.acquire()
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            self.fd = os.open(str(self.dir / LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(self.fd, fcntl.LOCK_EX)
        except BaseException:
            _thread_lock.release()
            raise

    def __exit__(self, *exc) -> None:
        os.close(self.fd)                      # closing the descriptor releases the flock
        _thread_lock.release()


# -- static client ------------------------------------------------------------------------
def init_client(data_dir: Path, client_id: str = DEFAULT_CLIENT_ID, rotate: bool = False) -> tuple[str, str] | None:
    """Create (or rotate) the static client. Returns (client_id, secret) ONCE; None if one exists."""
    path = Path(data_dir) / CLIENT_FILE
    if path.exists() and not rotate:
        return None
    secret = secrets.token_urlsafe(32)
    salt = secrets.token_hex(16)
    digest = hmac.new(bytes.fromhex(salt), secret.encode(), hashlib.sha256).hexdigest()
    _atomic_write(path, {"client_id": client_id, "salt": salt, "secret_hash": digest, "created": time.time()})
    if rotate:      # a new secret invalidates everything minted for the old one
        with _store_lock(data_dir):
            (Path(data_dir) / TOKEN_FILE).unlink(missing_ok=True)
    return client_id, secret


def load_client(data_dir: Path) -> dict[str, Any] | None:
    try:
        return json.loads((Path(data_dir) / CLIENT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _load_dcr(data_dir: Path) -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads((Path(data_dir) / DCR_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    clients = raw.get("clients") if isinstance(raw, dict) else None
    return clients if isinstance(clients, dict) else {}


def _save_dcr(data_dir: Path, clients: dict[str, dict[str, Any]]) -> None:
    _atomic_write(Path(data_dir) / DCR_FILE, {"clients": clients})


class _Authenticator(ClientAuthenticator):
    """/token and /revoke client auth, through ``HermcpOAuthProvider.client_from_request``:
    ``client_secret_basic`` (RFC 6749 §2.3.1) or ``client_secret_post``; a registered public client
    (``none``) sends its client_id alone and relies on PKCE."""

    def __init__(self, provider: "HermcpOAuthProvider"):
        super().__init__(provider)
        self.p = provider

    async def authenticate_request(self, request: Request) -> OAuthClientInformationFull:
        form = await request.form()
        info = self.p.client_from_request(request.headers.get("authorization"), form)
        if info is None:
            raise AuthenticationError("invalid client credentials")
        return info


# -- provider -----------------------------------------------------------------------------
class _Code(AuthorizationCode):
    key_id: str
    key_fp: str


class _Refresh(RefreshToken):
    key_id: str
    key_fp: str
    resource: str | None = None


class HermcpOAuthProvider:
    def __init__(self, settings: Settings, keystore: KeyStore):
        self.s, self.keys = settings, keystore
        self.dir = settings.data
        self._lock = threading.RLock()
        self._codes: dict[str, _Code] = {}
        self._pending: dict[str, dict[str, Any]] = {}
        self.resource = settings.public_url or f"{settings.public_origin}/mcp"
        from .oidc_flow import OIDCFlow
        self.oidc = OIDCFlow(self)

    # -- client -------------------------------------------------------------------------
    def client_rec(self) -> dict[str, Any] | None:
        return load_client(self.dir)

    def client_info(self, rec: dict[str, Any]) -> OAuthClientInformationFull:
        return OAuthClientInformationFull(
            client_id=rec["client_id"], client_secret=None,
            redirect_uris=[AnyUrl(u) for u in self.s.oauth_redirect_uris],
            token_endpoint_auth_method="client_secret_post",
            grant_types=["authorization_code", "refresh_token"], response_types=["code"],
            scope=SCOPE, client_name="hermcp connector")

    @staticmethod
    def _dcr_info(rec: dict[str, Any]) -> OAuthClientInformationFull:
        return OAuthClientInformationFull(
            client_id=rec["client_id"], client_secret=None,
            redirect_uris=[AnyUrl(u) for u in rec["redirect_uris"]],
            token_endpoint_auth_method=rec["auth_method"],
            grant_types=["authorization_code", "refresh_token"], response_types=["code"],
            scope=SCOPE, client_name=rec.get("client_name") or "MCP client")

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if not isinstance(client_id, str):
            return None
        rec = self.client_rec()
        if rec and hmac.compare_digest(client_id, rec["client_id"]):
            return self.client_info(rec)
        with self._lock:
            d = _load_dcr(self.dir).get(client_id)
        return self._dcr_info(d) if d else None

    def check_client_auth(self, client_id: str, secret: str | None) -> OAuthClientInformationFull | None:
        """Client authentication for /token and /revoke. None = refuse."""
        rec = self.client_rec()
        if rec and hmac.compare_digest(client_id, rec["client_id"]):
            if not secret or not hmac.compare_digest(_secret_digest(rec["salt"], secret), rec["secret_hash"]):
                return None
            return self.client_info(rec)
        with self._lock:
            d = _load_dcr(self.dir).get(client_id)
        if d is None:
            return None
        if d["auth_method"] == "none":          # public client: no secret may be sent
            return None if secret else self._dcr_info(d)
        if not secret or not hmac.compare_digest(_secret_digest(d["salt"], secret), d["secret_hash"]):
            return None
        return self._dcr_info(d)

    def client_from_request(self, authorization: str | None, form) -> OAuthClientInformationFull | None:
        """Client authentication for /token and /revoke. None = refuse.

        ``client_secret_basic``: the Authorization header carries ``base64(form-urlencode(id):
        form-urlencode(secret))``; the body must not carry a client_secret (RFC 6749 §2.3: one method
        per request), a client_id in the body must match. ``client_secret_post``: id and secret in the
        body. Public clients send their id only, in the body."""
        cid_form = form.get("client_id")
        secret_form = form.get("client_secret")
        if authorization and authorization.lower().startswith("basic "):
            if secret_form is not None:
                return None
            try:
                decoded = base64.b64decode(authorization[6:].strip(), validate=True).decode("utf-8")
            except ValueError:
                return None
            raw_id, sep, raw_secret = decoded.partition(":")
            if not sep:
                return None
            cid, secret = unquote_plus(raw_id), unquote_plus(raw_secret)
            if cid_form is not None and cid_form != cid:
                return None
            if not cid or not secret:
                return None
            return self.check_client_auth(cid, secret)
        if not isinstance(cid_form, str):
            return None
        return self.check_client_auth(cid_form, secret_form if isinstance(secret_form, str) else None)

    def _redirect_allowed(self, uri: str) -> bool:
        if uri in self.s.oauth_redirect_uris:
            return True
        u = urlsplit(uri)     # RFC 8252 loopback callbacks: any port and path, plain http only
        return u.scheme == "http" and u.hostname in LOOPBACK_HOSTS and not u.fragment and not u.username

    def register_dcr(self, body: Any) -> tuple[int, dict[str, Any]]:
        """RFC 7591 registration. Returns (status, JSON document)."""
        def err(code: str, desc: str, status: int = 400) -> tuple[int, dict[str, Any]]:
            return status, {"error": code, "error_description": desc}

        if not isinstance(body, dict):
            return err("invalid_client_metadata", "the request body must be a JSON object")
        uris = body.get("redirect_uris")
        if not isinstance(uris, list) or not uris or not all(isinstance(u, str) for u in uris):
            return err("invalid_redirect_uri", "redirect_uris must be a non-empty list of strings")
        if not all(self._redirect_allowed(u) for u in uris):
            return err("invalid_redirect_uri", "redirect_uri not allowed: the owner adds it to "
                       "HERMCP_OAUTH_REDIRECT_URIS (loopback http is always allowed)")
        method = body.get("token_endpoint_auth_method", "none")
        if method not in ("none", "client_secret_post"):
            return err("invalid_client_metadata", "token_endpoint_auth_method must be none or client_secret_post")
        grants = body.get("grant_types", ["authorization_code"])
        if (not isinstance(grants, list) or not all(isinstance(grant, str) for grant in grants)
                or not set(grants) <= {"authorization_code", "refresh_token"}):
            return err("invalid_client_metadata", "grant_types must be authorization_code and/or refresh_token")
        if body.get("response_types", ["code"]) != ["code"]:
            return err("invalid_client_metadata", 'response_types must be ["code"]')
        scope = body.get("scope")
        if scope is not None and (not isinstance(scope, str) or not set(scope.split()) <= {SCOPE}):
            return err("invalid_client_metadata", f"scope must be {SCOPE}")
        name = body.get("client_name")
        name = name.strip()[:100] if isinstance(name, str) and name.strip() else "MCP client"

        with self._lock, _store_lock(self.dir):
            clients = self._expire_clients(_load_dcr(self.dir))
            if len(clients) >= MAX_DCR_CLIENTS:
                return err("temporarily_unavailable", "client registration limit reached", 503)
            cid, now = secrets.token_urlsafe(24), time.time()
            rec: dict[str, Any] = {"client_id": cid, "client_name": name, "redirect_uris": uris,
                                   "auth_method": method, "created": now, "used": None}
            out: dict[str, Any] = {"client_id": cid, "client_id_issued_at": int(now), "client_name": name,
                                   "redirect_uris": uris, "token_endpoint_auth_method": method,
                                   "grant_types": ["authorization_code", "refresh_token"],
                                   "response_types": ["code"], "scope": SCOPE}
            if method == "client_secret_post":
                secret, salt = secrets.token_urlsafe(32), secrets.token_hex(16)
                rec.update(salt=salt, secret_hash=_secret_digest(salt, secret))
                out.update(client_secret=secret, client_secret_expires_at=0)   # shown once, hash stored
            clients[cid] = rec
            _save_dcr(self.dir, clients)
        return 201, out

    def _expire_clients(self, clients: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Drop registrations nobody used. `used` is None until a key holder approves the client; records
        from before this field existed are only dropped when the store is full and they hold no token."""
        now = time.time()
        clients = {c: r for c, r in clients.items()
                   if not ("used" in r and r["used"] is None and now - r["created"] > DCR_UNUSED_TTL)}
        if len(clients) < MAX_DCR_CLIENTS:
            return clients
        db = self._load()
        holding = {r["client_id"] for kind in ("access", "refresh") for r in db[kind].values()}
        idle = sorted((r.get("created", 0), c) for c, r in clients.items()
                      if not r.get("used") and c not in holding and now - r.get("created", 0) > PENDING_TTL)
        for _, cid in idle[:len(clients) - MAX_DCR_CLIENTS + 1]:
            clients.pop(cid)
        return clients

    def _mark_client_used(self, client_id: str) -> None:
        with _store_lock(self.dir):
            clients = _load_dcr(self.dir)
            rec = clients.get(client_id)
            if rec is not None and not rec.get("used"):
                rec["used"] = time.time()
                _save_dcr(self.dir, clients)

    async def register_client(self, client_info) -> None:   # the SDK handler is not mounted
        raise NotImplementedError("use register_dcr")

    # -- token store (hashed at rest) -----------------------------------------------------
    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            raw = json.loads((self.dir / TOKEN_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        now = time.time()
        return {kind: {h: r for h, r in raw.get(kind, {}).items() if r["expires_at"] > now}
                for kind in TOKEN_KINDS}

    def _save(self, db: dict[str, dict[str, Any]]) -> None:
        _atomic_write(self.dir / TOKEN_FILE, db)

    def _mint(self, db: dict, client_id: str, key_id: str, key_fp: str, resource: str | None,
              family: str | None = None) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = time.time()
        base = {"client_id": client_id, "key_id": key_id, "key_fp": key_fp,
                "resource": resource or self.resource, "scope": SCOPE,
                "family": family or secrets.token_urlsafe(12)}
        db["access"][_h(access)] = {**base, "expires_at": now + ACCESS_TTL, "refresh": _h(refresh)}
        db["refresh"][_h(refresh)] = {**base, "expires_at": now + REFRESH_TTL}
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
                          refresh_token=refresh, scope=SCOPE)

    def _key_ok(self, key_id: str, key_fp: str):
        """The bound key must still exist, be enabled, unexpired and unrotated."""
        try:
            rec = self.keys.get(key_id)
        except Exception:  # noqa: BLE001 - KeyError_ or unreadable store: fail closed
            return None
        if rec.id != key_id or rec.disabled or rec.expired() or not hmac.compare_digest(rec.hash[:16], key_fp):
            return None
        return rec

    # -- SDK provider protocol -------------------------------------------------------------
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        res = (params.resource or "").rstrip("/")
        if res and res != self.resource.rstrip("/"):
            raise AuthorizeError("invalid_target", "unknown resource")
        rid = secrets.token_urlsafe(24)
        with self._lock:
            now = time.time()
            self._pending = {k: v for k, v in self._pending.items() if v["exp"] > now}
            while len(self._pending) >= MAX_PENDING:
                self._pending.pop(next(iter(self._pending)))
            self._pending[rid] = {"params": params, "client_id": client.client_id, "exp": now + PENDING_TTL,
                                  "tries": 0}
        return f"{self.s.public_origin}/authorize/consent?rid={rid}"

    async def load_authorization_code(self, client, authorization_code: str) -> _Code | None:
        with self._lock:
            return self._codes.get(authorization_code)

    async def exchange_authorization_code(self, client, authorization_code: _Code) -> OAuthToken:
        with self._lock, _store_lock(self.dir):
            if self._codes.pop(authorization_code.code, None) is None:   # single use
                raise TokenError("invalid_grant", "authorization code already used")
            if self._key_ok(authorization_code.key_id, authorization_code.key_fp) is None:
                raise TokenError("invalid_grant", "the key behind this authorization is no longer valid")
            db = self._load()
            tok = self._mint(db, client.client_id, authorization_code.key_id, authorization_code.key_fp,
                             authorization_code.resource)
            self._save(db)
            return tok

    async def load_refresh_token(self, client, refresh_token: str) -> _Refresh | None:
        h = _h(refresh_token)
        with self._lock, _store_lock(self.dir):
            db = self._load()
            r = db["refresh"].get(h)
            if r is None:
                self._end_family_on_reuse(db, h, client)
        if r is None:
            return None
        return _Refresh(token=refresh_token, client_id=r["client_id"], scopes=[SCOPE],
                        expires_at=int(r["expires_at"]), key_id=r["key_id"], key_fp=r["key_fp"],
                        resource=r.get("resource"))

    async def exchange_refresh_token(self, client, refresh_token: _Refresh, scopes: list[str]) -> OAuthToken:
        with self._lock, _store_lock(self.dir):
            db = self._load()
            old = db["refresh"].pop(_h(refresh_token.token), None)   # rotation: one use only
            if old is None:
                raise TokenError("invalid_grant", "refresh token already used or expired")
            for h in [h for h, a in db["access"].items() if a.get("refresh") == _h(refresh_token.token)]:
                db["access"].pop(h, None)
            if self._key_ok(old["key_id"], old["key_fp"]) is None:
                self._save(db)
                raise TokenError("invalid_grant", "the key behind this authorization is no longer valid")
            h = _h(refresh_token.token)
            family = old.get("family") or h      # tokens issued before families: their own hash
            db["used"][h] = {"client_id": old["client_id"], "family": family, "used_at": time.time(),
                             "expires_at": old["expires_at"]}
            tok = self._mint(db, client.client_id, old["key_id"], old["key_fp"], old.get("resource"), family)
            self._save(db)
            return tok

    def _end_family_on_reuse(self, db: dict, h: str, client) -> None:
        """A refresh token that was already rotated away comes back. Right after the rotation that is a
        client retrying; later, two parties hold the token, so everything issued from that login ends."""
        used = db["used"].get(h)
        if used is None or used["client_id"] != getattr(client, "client_id", None):
            return
        if time.time() - used["used_at"] <= REUSE_GRACE:
            return
        for kind in TOKEN_KINDS:
            db[kind] = {k: v for k, v in db[kind].items() if v.get("family") != used["family"]}
        self._save(db)
        log.warning("oauth: refresh token of client %s used again; all tokens of that login are revoked",
                    used["client_id"])

    async def load_access_token(self, token: str) -> AccessToken | None:   # /revoke only; /mcp uses verify()
        with self._lock:
            a = self._load()["access"].get(_h(token))
        if a is None:
            return None
        return AccessToken(token=token, client_id=a["client_id"], scopes=[SCOPE],
                           expires_at=int(a["expires_at"]), resource=a.get("resource"))

    async def revoke_token(self, token) -> None:
        """RFC 7009. Revoking a refresh token also drops the access tokens minted from it."""
        with self._lock, _store_lock(self.dir):
            db = self._load()
            if isinstance(token, RefreshToken):
                h = _h(token.token)
                db["refresh"].pop(h, None)
                for ah in [ah for ah, a in db["access"].items() if a.get("refresh") == h]:
                    db["access"].pop(ah, None)
            else:
                db["access"].pop(_h(token.token), None)
            self._save(db)

    # -- /mcp bearer check (sync, called from HermcpApp.authenticate) -----------------------
    def verify(self, token: str) -> Principal | None:
        with self._lock:
            a = self._load()["access"].get(_h(token))
        if a is None or a.get("resource", "").rstrip("/") != self.resource.rstrip("/"):
            return None
        rec = self._key_ok(a["key_id"], a["key_fp"])
        if rec is None:
            return None
        self.keys.touch(rec.id)
        from .adapters.subscriptions import owner_fingerprint
        return Principal(rec.id, f"{rec.name} (oauth)", rec.scopes, key_fingerprint=owner_fingerprint(rec.hash))

    def revoke_all(self) -> int:
        with self._lock, _store_lock(self.dir):
            db = self._load()
            n = len(db["access"]) + len(db["refresh"])
            self._save({kind: {} for kind in TOKEN_KINDS})
            return n

    def stats(self) -> dict[str, int]:
        with self._lock:
            db = self._load()
            return {"access": len(db["access"]), "refresh": len(db["refresh"])}

    # -- consent page -------------------------------------------------------------------------
    def _page(self, rid: str, error: str = "", status: int = 200) -> HTMLResponse:
        err = f'<p class="err">{html.escape(error)}</p>' if error else ""
        oidc = ""
        if self.oidc.available:
            oidc = (f'<form method="post" action="/authorize/oidc/start">'
                    f'<input type="hidden" name="rid" value="{html.escape(rid)}">'
                    '<button type="submit">Sign in with OIDC</button></form>')
        body = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Authorize hermcp</title>
<style>body{{font:16px system-ui;max-width:30rem;margin:12vh auto;padding:0 1rem}}
input{{width:100%;padding:.6rem;margin:.5rem 0;box-sizing:border-box;font:14px monospace}}
button{{padding:.6rem 1.2rem}}.err{{color:#b00020}}</style></head><body>
<h1>Authorize connector</h1>
<p>An MCP client (for example Claude or ChatGPT) asks for access to your Hermes control surface. Paste an
<code>hmcp_…</code> key; the connector gets exactly that key's permissions.</p>{err}
<form method="post" action="/authorize/consent" autocomplete="off">
<input type="hidden" name="rid" value="{html.escape(rid)}">
<input type="password" name="key" placeholder="hmcp_…" required autofocus>
<button type="submit">Authorize</button></form>{oidc}</body></html>"""
        return HTMLResponse(body, status_code=status, headers={
            "Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"})

    def _peek(self, rid: str) -> dict[str, Any] | None:
        with self._lock:
            p = self._pending.get(rid)
            if p and p["exp"] <= time.time():
                self._pending.pop(rid, None)
                return None
            return p

    async def consent_get(self, req: Request) -> Response:
        rid = req.query_params.get("rid", "")
        if not self._peek(rid):
            return HTMLResponse("This authorization request expired. Start again from the client.",
                                status_code=400, headers={"Cache-Control": "no-store"})
        return self._page(rid)

    async def consent_post(self, req: Request, limiter, ip: str) -> Response:
        form = await req.form()
        rid, token = str(form.get("rid", "")), str(form.get("key", "")).strip()
        pend = self._peek(rid)
        if not pend:
            return HTMLResponse("This authorization request expired. Start again from the client.",
                                status_code=400, headers={"Cache-Control": "no-store"})
        rec = self.keys.authenticate(token)
        if rec is None:
            if limiter.blocked(ip):
                return self._page(rid, "Too many failed attempts. Wait a minute.", 429)
            limiter.fail(ip)
            with self._lock:
                pend["tries"] += 1
                if pend["tries"] >= MAX_CONSENT_TRIES:
                    self._pending.pop(rid, None)
            return self._page(rid, "That key is not valid.", 403)
        return self._issue_code(rid, rec.id, rec.hash[:16])

    def _issue_code(self, rid: str, key_id: str, key_fp: str) -> Response:
        """Consume a live pending request and issue at most one authorization code."""
        with self._lock:
            pend = self._peek(rid)
            if pend is None:
                return HTMLResponse("This authorization request expired. Start again from the client.",
                                    status_code=400, headers={"Cache-Control": "no-store"})
            if self._key_ok(key_id, key_fp) is None:
                return self._page(rid, "That key is not valid.", 403)
            params: AuthorizationParams = pend["params"]
            code = secrets.token_urlsafe(32)
            now = time.time()
            self._codes = {c: v for c, v in self._codes.items() if v.expires_at > now}
            self._codes[code] = _Code(
                code=code, scopes=[SCOPE], expires_at=now + CODE_TTL, client_id=pend["client_id"],
                code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=params.resource or self.resource, key_id=key_id, key_fp=key_fp)
            self._pending.pop(rid)
            self._mark_client_used(pend["client_id"])
        url = construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state,
                                     iss=self.s.public_origin)
        return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})


# -- metadata + wiring -----------------------------------------------------------------------
def _client_auth_methods(s: Settings) -> list[str]:
    # client_secret_basic and client_secret_post for confidential clients; "none" only for registered
    # public clients (DCR on)
    methods = ["client_secret_basic", "client_secret_post"]
    return methods + ["none"] if s.oauth_dcr else methods


def authorization_server_metadata(s: Settings) -> dict[str, Any]:
    o = s.public_origin
    methods = _client_auth_methods(s)
    doc: dict[str, Any] = {
        "issuer": o, "authorization_endpoint": f"{o}/authorize", "token_endpoint": f"{o}/token",
        "revocation_endpoint": f"{o}/revoke", "revocation_endpoint_auth_methods_supported": methods,
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": methods,
        "scopes_supported": [SCOPE],
        "authorization_response_iss_parameter_supported": True,
    }
    if s.oauth_dcr:
        doc["registration_endpoint"] = f"{o}/register"
    return doc


def protected_resource_metadata(s: Settings) -> dict[str, Any]:
    o = s.public_origin
    return {"resource": s.public_url or f"{o}/mcp", "authorization_servers": [o],
            "scopes_supported": [SCOPE], "bearer_methods_supported": ["header"]}


def _json(doc: dict[str, Any]) -> Response:
    return JSONResponse(doc, headers={"Cache-Control": "public, max-age=3600",
                                      "Access-Control-Allow-Origin": "*"})


def build_oauth(s: Settings, keystore: KeyStore, limiter=None):
    """-> (extra_auth, extra_routes, provider), or ``(None, None, None)`` when OAuth cannot be
    served (no public URL or no client created yet: run `hermes hermcp oauth init`).

    The provider is returned even though it carries the OIDC adapter the Ledger's browser SSO
    reuses (#206): that adapter needs the settings, not the connector's registered client, so
    :func:`build_oidc_provider` builds it without the OAuth surface."""
    if not s.public_origin or load_client(s.data) is None:
        return None, None, None
    if limiter is None:
        from .server import FailLimiter
        limiter = FailLimiter(s.auth_fail_limit, s.auth_fail_window)
    from .server import FailLimiter as Window, _read_capped
    p = HermcpOAuthProvider(s, keystore)
    register_window, authorize_window = Window(REGISTER_PER_MIN, 60), Window(AUTHORIZE_PER_MIN, 60)

    def address(req: Request) -> str:
        # Same resolution as the /mcp routes: forwarding headers are believed only from a
        # configured trusted proxy, read right to left. Never the leftmost (client-set) entry.
        return client_ip.resolve(req.client.host if req.client else None, req.headers,
                                 client_ip.parse_networks(s.trusted_proxies), req.url.scheme).ip or "?"

    def too_many(window, req: Request) -> Response | None:
        ip = address(req)
        if window.blocked(ip):
            return JSONResponse({"error": "temporarily_unavailable", "error_description": "too many requests, "
                                 "retry in a minute"}, status_code=429,
                                headers={"Retry-After": "60", "Cache-Control": "no-store"})
        window.fail(ip)      # here every request counts, not only failed ones
        return None

    def bounded(handler, limit: int = MAX_FORM_BODY):
        """Read at most `limit` bytes of the body; the handler then works on that copy."""
        async def wrapped(req: Request) -> Response:
            body = await _read_capped(req, limit)
            if body is None:
                return JSONResponse({"error": "invalid_request", "error_description": "request body too large"},
                                    status_code=413, headers={"Cache-Control": "no-store"})
            req._body = body          # Starlette serves body(), form() and stream() from it
            return await handler(req)
        return wrapped

    async def authorize(req: Request) -> Response:
        return too_many(authorize_window, req) or await AuthorizationHandler(p).handle(req)

    as_doc, pr_doc = authorization_server_metadata(s), protected_resource_metadata(s)

    async def as_meta(_req: Request) -> Response:
        return _json(as_doc)

    async def pr_meta(_req: Request) -> Response:
        return _json(pr_doc)

    async def consent_post(req: Request) -> Response:
        return await p.consent_post(req, limiter, address(req))

    async def register(req: Request) -> Response:
        if not s.oauth_dcr:
            return JSONResponse({"error": "unsupported", "error_description": "dynamic client registration is "
                                 "disabled; use the pre-shared client_id/client_secret"}, status_code=400)
        refused = too_many(register_window, req)
        if refused is not None:
            return refused
        raw = await _read_capped(req, MAX_REGISTER_BODY)
        if raw is None:
            return JSONResponse({"error": "invalid_client_metadata",
                                 "error_description": "registration document too large"}, status_code=413)
        try:
            body: Any = json.loads(raw or b"null")
        except ValueError:
            body = None
        status, doc = p.register_dcr(body)
        return JSONResponse(doc, status_code=status, headers={"Cache-Control": "no-store"})

    async def revoke(req: Request) -> Response:
        # RFC 7009. Own handler: the SDK's model demands a client_secret key, which public
        # (client_id-only) clients never send. Unknown tokens and other clients' tokens get 200.
        headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}
        form = await req.form()
        info = p.client_from_request(req.headers.get("authorization"), form)
        if info is None:
            return JSONResponse({"error": "invalid_client", "error_description": "invalid client credentials"},
                                status_code=401, headers=headers)
        token = form.get("token")
        if not isinstance(token, str) or not token:
            return JSONResponse({"error": "invalid_request", "error_description": "token is required"},
                                status_code=400, headers=headers)
        found = None
        if form.get("token_type_hint") == "refresh_token":
            found = await p.load_refresh_token(info, token) or await p.load_access_token(token)
        else:
            found = await p.load_access_token(token) or await p.load_refresh_token(info, token)
        if found is not None and found.client_id == info.client_id:
            await p.revoke_token(found)
        return Response(status_code=200, headers=headers)

    routes = [
        Route("/.well-known/oauth-authorization-server", as_meta, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource", pr_meta, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource/mcp", pr_meta, methods=["GET"]),
        Route("/authorize", authorize, methods=["GET"]),
        Route("/authorize/consent", p.consent_get, methods=["GET"]),
        Route("/authorize/consent", bounded(consent_post), methods=["POST"]),
        Route("/authorize/oidc/start", bounded(p.oidc.start), methods=["POST"]),
        Route("/authorize/oidc/auth/callback", p.oidc.callback, methods=["GET"]),
        Route("/authorize/oidc/consent", bounded(p.oidc.consent), methods=["POST"]),
        Route("/token", bounded(TokenHandler(p, _Authenticator(p)).handle), methods=["POST"]),
        Route("/register", register, methods=["POST"]),
        Route("/revoke", bounded(revoke), methods=["POST"]),
    ]
    p.routes = routes   # type: ignore[attr-defined]
    return p.verify, routes, p


def build_oidc_provider(s: Settings, keystore: KeyStore):
    """The OIDC adapter the Ledger's browser SSO shares, without the connector's OAuth routes (#206).

    ``build_oauth`` already builds a provider whenever a public URL and a registered client exist.
    The Ledger must not depend on the connector being registered as an MCP OAuth client, so when
    that path returned nothing this builds the provider for the shared Hermes OIDC adapter alone:
    same :class:`hermcp.oidc_adapter` calls, same issuer/client/subject checks, no OAuth codes.
    """
    if not s.public_origin:
        return None
    return HermcpOAuthProvider(s, keystore)
