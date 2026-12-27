"""Synthetic signed OIDC identity provider for the Ledger's browser SSO tests (#206).

Why a concrete one and not a mock
---------------------------------
``oidc_adapter`` really performs discovery (``httpx.get`` on ``/.well-known/openid-configuration``),
really calls ``provider.start_login`` (which builds the authorization URL with PKCE) and really
verifies the ID token's RS256 signature against the JWKS it fetched. A ``monkeypatch`` of
``begin_login`` proves the *Ledger's* transaction logic but never that the adapter still works
with a real provider, so these tests run a real HTTP provider on loopback:

* ``/.well-known/openid-configuration`` — issuer, end- and token endpoints, ``jwks_uri``
* ``/authorize`` — records the request (state, nonce, PKCE challenge) and redirects back to the
  exact ``redirect_uri`` with a one-time code, as a real OP does
* ``/token`` — exchanges the code (checks the PKCE verifier) for an RS256-signed ID token whose
  ``iss``/``aud``/``nonce``/``exp`` are whatever the test asked for
* ``/jwks`` — the public half of the generated RSA key

Loopback HTTP is allowed by the adapter's own ``_require_https_or_loopback``; that is the same
path the existing MCP OAuth end-to-end tests use, so no test-only weakening is introduced.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class RSAKey:
    """An RS256 signer built on ``cryptography`` (already a Hermes dependency for its own OIDC).

    A test fixture must not invent its own RSA arithmetic: PKCS#1 v1.5 padding mistakes in a
    fixture would make a passing suite meaningless. 2048-bit, one key per IdP instance.
    """

    def __init__(self, bits: int = 2048):
        from cryptography.hazmat.primitives.asymmetric import rsa
        self._private = rsa.generate_private_key(public_exponent=65537, key_size=bits)
        self._public = self._private.public_key()

    def jwk(self, kid: str) -> dict:
        import json
        from jwt.algorithms import RSAAlgorithm
        jwk = json.loads(RSAAlgorithm.to_jwk(self._public))
        jwk.update({"kid": kid, "alg": "RS256", "use": "sig"})
        return jwk

    def sign(self, message: bytes) -> bytes:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        return self._private.sign(message, padding.PKCS1v15(), hashes.SHA256())


@dataclass
class IdPState:
    key: RSAKey = field(default_factory=RSAKey)
    kid: str = "synthetic-1"
    subject: str = "ledger-user"
    audience: str = "ledger-test-client"
    nonce_echo: bool = True          # False -> sign a nonce the browser never sent
    nonce_override: str = ""
    issuer_override: str = ""        # for the issuer-mismatch negative case
    expires_in: int = 300
    authorized: list = field(default_factory=list)   # the /authorize requests received
    issued: dict = field(default_factory=dict)       # code -> request data
    token_calls: int = 0


class _Handler(BaseHTTPRequestHandler):
    state: IdPState = None           # set by the factory below
    origin: str = ""

    def log_message(self, *_args):   # keep the test output clean
        pass

    def _json(self, doc: dict, status: int = 200) -> None:
        body = json.dumps(doc).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):                                     # noqa: N802 - stdlib signature
        parts = urlsplit(self.path)
        st = self.state
        if parts.path == "/.well-known/openid-configuration":
            return self._json({
                "issuer": st.issuer_override or self.origin,
                "authorization_endpoint": self.origin + "/authorize",
                "token_endpoint": self.origin + "/token",
                "jwks_uri": self.origin + "/jwks",
                "response_types_supported": ["code"],
                "subject_types_supported": ["public"],
                "id_token_signing_alg_values_supported": ["RS256"],
                "code_challenge_methods_supported": ["S256"],
            })
        if parts.path == "/jwks":
            return self._json({"keys": [st.key.jwk(st.kid)]})
        if parts.path == "/authorize":
            query = dict(parse_qsl(parts.query, keep_blank_values=True))
            st.authorized.append(query)
            code = secrets.token_urlsafe(24)
            st.issued[code] = query
            redirect = query.get("redirect_uri", "")
            parsed = urlsplit(redirect)
            extra = [("code", code), ("state", query.get("state", ""))]
            if query.get("response_mode") == "form_post":     # nothing in this repo uses it
                extra = []
            url = urlunsplit(parsed._replace(query=urlencode(
                parse_qsl(parsed.query) + extra)))
            self.send_response(302)
            self.send_header("Location", url)
            self.end_headers()
            return None
        return self._json({"error": "not found"}, 404)

    def do_POST(self):                                    # noqa: N802 - stdlib signature
        parts = urlsplit(self.path)
        if parts.path != "/token":
            return self._json({"error": "not_found"}, 404)
        length = int(self.headers.get("Content-Length") or 0)
        form = dict(parse_qsl(self.rfile.read(length).decode()))
        st = self.state
        st.token_calls += 1
        code = form.get("code", "")
        issued = st.issued.pop(code, None)
        if issued is None:
            return self._json({"error": "invalid_grant"}, 400)
        challenge = issued.get("code_challenge", "")
        verifier = form.get("code_verifier", "")
        if challenge and b64url(hashlib.sha256(verifier.encode()).digest()) != challenge:
            return self._json({"error": "invalid_grant", "reason": "pkce"}, 400)
        if issued.get("redirect_uri") != form.get("redirect_uri"):
            return self._json({"error": "invalid_grant", "reason": "redirect"}, 400)
        nonce = issued.get("nonce", "") if st.nonce_echo else "browser-did-not-send-this"
        if st.nonce_override:
            nonce = st.nonce_override
        now = int(time.time())
        claims = {
            "iss": st.issuer_override or self.origin,
            "sub": st.subject,
            "aud": st.audience,
            "azp": st.audience,
            "nonce": nonce,
            "exp": now + st.expires_in,
            "iat": now,
        }
        header = {"alg": "RS256", "typ": "JWT", "kid": st.kid}
        signing_input = (b64url(json.dumps(header).encode()) + "." + b64url(json.dumps(claims).encode())).encode()
        token = signing_input.decode() + "." + b64url(st.key.sign(signing_input))
        return self._json({"access_token": token, "id_token": token, "token_type": "Bearer",
                           "expires_in": st.expires_in})


class SyntheticIdP:
    """A loopback OP: ``with SyntheticIdP() as idp: idp.issuer, idp.state, idp.authorize_url``."""

    def __init__(self):
        self.state = IdPState()
        handler = type("BoundHandler", (_Handler,), {"state": self.state})
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._server.daemon_threads = True
        port = self._server.server_address[1]
        handler.origin = f"http://127.0.0.1:{port}"
        self.state_origin = handler.origin
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def issuer(self) -> str:
        return self.state_origin

    @property
    def authorize_url(self) -> str:
        return self.state_origin + "/authorize"

    def __enter__(self) -> "SyntheticIdP":
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._server.shutdown()
        self._server.server_close()
