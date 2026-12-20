"""Narrow compatibility boundary for Hermes self-hosted OIDC."""
from dataclasses import dataclass, field
import secrets
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


class OIDCError(RuntimeError):
    """Sanitized authentication failure."""


@dataclass(frozen=True)
class LoginTransaction:
    authorization_url: str = field(repr=False)
    state: str = field(repr=False)
    code_verifier: str = field(repr=False)
    nonce: str = field(repr=False)
    callback: str
    issuer: str
    client_id: str


@dataclass(frozen=True)
class VerifiedIdentity:
    issuer: str
    subject: str
    expires_at: float


def _provider():
    from plugins.dashboard_auth.self_hosted import SelfHostedOIDCProvider, _settings

    settings = _settings()
    if "openid" not in settings["scopes"].split():
        raise OIDCError("OIDC unavailable")
    class StrictProvider(SelfHostedOIDCProvider):
        def _fetch_discovery(self):
            # Native fallback for missing issuer is unsuitable for identity mapping.
            # Fetch once, pin the raw issuer and resolved origin, and validate endpoints.
            import httpx
            from plugins.dashboard_auth.self_hosted import (
                _origin, _require_https_or_loopback,
            )

            response = httpx.get(
                settings["issuer"].rstrip("/") + "/.well-known/openid-configuration",
                headers={"Accept": "application/json"}, timeout=10,
                follow_redirects=False)
            response.raise_for_status()
            discovery = response.json()
            if (not isinstance(discovery, dict)
                    or discovery.get("issuer") != settings["issuer"]
                    or _origin(str(response.url)) != _origin(settings["issuer"])):
                raise OIDCError("OIDC issuer mismatch")
            for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                _require_https_or_loopback(discovery[key], field=key)
            return discovery

    return StrictProvider(**settings), settings


def _callback(value):
    parts = urlsplit(value)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment
            or not parts.path.endswith("/auth/callback")
            or any(c.isspace() or c == "\\" for c in value)):
        raise OIDCError("Invalid OIDC callback")
    return value


def begin_login(callback: str) -> LoginTransaction:
    """Start a synchronous upstream login; caller owns browser binding and TTL."""
    try:
        callback = _callback(callback)
        provider, settings = _provider()
        start = provider.start_login(redirect_uri=callback)
        payload = dict(item.split("=", 1) for item in
                       start.cookie_payload["hermes_session_pkce"].split(";"))
        state, verifier = payload["state"], payload["verifier"]
        nonce = secrets.token_urlsafe(32)
        parts = urlsplit(start.redirect_url)
        query = parse_qsl(parts.query, keep_blank_values=True)
        if not state or not verifier or any(k == "nonce" for k, _ in query):
            raise OIDCError("OIDC unavailable")
        url = urlunsplit(parts._replace(query=urlencode(query + [("nonce", nonce)])))
        return LoginTransaction(url, state, verifier, nonce, callback,
                                settings["issuer"], settings["client_id"])
    except Exception:
        raise OIDCError("OIDC login could not start") from None


def complete_login(code: str, transaction: LoginTransaction) -> VerifiedIdentity:
    """Exchange after caller atomically consumes a browser-bound state."""
    try:
        provider, settings = _provider()
        if (settings["issuer"] != transaction.issuer
                or settings["client_id"] != transaction.client_id
                or not code or not transaction.nonce):
            raise OIDCError("OIDC authentication failed")
        session = provider.complete_login(
            code=code, state=transaction.state,
            code_verifier=transaction.code_verifier,
            redirect_uri=_callback(transaction.callback))
        claims = provider._verify_id_token(session.access_token)
        nonce = claims.get("nonce")
        if not isinstance(nonce, str) or not secrets.compare_digest(
                nonce.encode(), transaction.nonce.encode()):
            raise OIDCError("OIDC authentication failed")
        audience = claims["aud"]
        audiences = [audience] if isinstance(audience, str) else audience
        azp = claims.get("azp")
        if (not isinstance(audiences, list) or transaction.client_id not in audiences
                or ("azp" in claims and azp != transaction.client_id)
                or (len(audiences) > 1 and azp != transaction.client_id)):
            raise OIDCError("OIDC authentication failed")
        issuer, subject, expiry = claims["iss"], claims["sub"], claims["exp"]
        if (not isinstance(issuer, str) or issuer != transaction.issuer
                or not isinstance(subject, str) or not subject.strip()
                or type(expiry) not in (int, float) or not expiry > time.time()):
            raise OIDCError("OIDC authentication failed")
        return VerifiedIdentity(issuer, subject, expiry)
    except Exception:
        raise OIDCError("OIDC authentication failed") from None


def configured() -> bool:
    """Check local native configuration without discovering or contacting the IdP."""
    try:
        _provider()
        return True
    except Exception:
        return False
