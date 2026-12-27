"""Native-app handoff (#207): a verified Hermes native request opens the Ledger without a second sign-in.

The contract, and why each part is where it is:

* The credential is the Hermes *native ticket* (``x-hermes-gateway-ticket``), redeemed by the
  gateway's own app-wide middleware before this code runs. Nothing here reads that header, checks
  it, or trusts anything a renderer said: by the time a request reaches this module,
  ``request.state.native_http_principal`` is either a grant the gateway redeemed or it is absent.
  An iframe, a localhost URL, a network position and the renderer's own claims therefore cannot
  produce a Handoff — they produce nothing.
* The grant is single-use by construction: ``TicketStore.redeem`` deletes the ticket, so a replay
  is not a request this module can see; it is refused upstream with 401. This module still refuses
  a *second* exchange for the same already-converted session, so a ticket captured mid-flight
  cannot mint two browsers.
* The admin policy is explicit and off by default (``HERMCP_LEDGER_NATIVE_HANDOFF``), and it grants
  only what it says: a *read-only, all-profile* view. It never widens a key's scopes, never issues
  a key, and never hands a credential to the browser.
* What lands in the browser is exactly #206's session cookie. Revocation, rotation, expiry and
  scope changes therefore behave identically for a native sign-in and a browser sign-in; there is
  no second, weaker session type.

The one thing this module deliberately does *not* do is decide *who* the native user is beyond
"this request carried a grant the gateway redeemed for a served profile". ``http:owner`` means
same-user on this host. That is the whole claim.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Optional

log = logging.getLogger("hermcp.ledger_native")

SESSION_KEY = "ledger_native_session"
MAX_EXCHANGES = 256
EXCHANGE_TTL = 120.0


@dataclass(frozen=True)
class Handoff:
    """One validated native request: which profile it acted for, and whether it may open the Ledger."""

    profile_id: str
    capabilities: tuple[str, ...]
    permitted: bool
    reason: str = ""


_PUBLISHED: dict = {"settings": None, "sessions": None}


def publish(settings, sessions) -> None:
    """Register the settings and the #206 session boundary for the dashboard plugin.

    The dashboard plugin is mounted on the *gateway's* FastAPI app, while hermcp serves its own
    Starlette app; process state is the only thing both can see. Nothing is derived here: the same
    settings object the Ledger already uses, so the handoff cannot drift from it.
    """
    _PUBLISHED["settings"] = settings
    _PUBLISHED["sessions"] = sessions


def published():
    """``(settings, sessions)`` as last published, either possibly None."""
    return _PUBLISHED["settings"], _PUBLISHED["sessions"]


def _grant(request) -> Optional[dict]:
    """The grant the gateway redeemed for this request, or None.

    Read from ``request.state`` only. This is *not* a header check: the gateway's middleware has
    already done that, and re-implementing it here would be a second, weaker authority.
    """
    try:
        grant = getattr(request.state, "native_http_principal", None)
    except Exception:  # noqa: BLE001 - a state object is not a credential
        return None
    return grant if isinstance(grant, dict) else None


def enabled(settings) -> bool:
    return bool(getattr(settings, "ledger_native_handoff", False))


def policy_error(settings) -> str:
    """Why the native handoff is off (``""`` = usable). Never contacts anything."""
    if not getattr(settings, "ledger", False):
        return "the Ledger page is off (HERMCP_LEDGER)"
    if getattr(settings, "ledger_auth", "key") != "key":
        return "the native handoff needs HERMCP_LEDGER_AUTH=key"
    if not enabled(settings):
        return "the native handoff is off (HERMCP_LEDGER_NATIVE_HANDOFF)"
    return ""


def handoff_enabled(settings) -> bool:
    """Whether the native handoff is usable at all — the ONLY switch the session path consults.

    Deliberately separate from browser SSO: turning the handoff on must never revive a disabled
    SSO boundary, and turning SSO off must never silently keep native sessions resolvable.
    """
    return not policy_error(settings)


def evaluate(request, settings) -> Handoff:
    """(Handoff) for this request — permitted only after the gateway's own validation."""
    why = policy_error(settings)
    if why:
        return Handoff("", (), False, why)
    grant = _grant(request)
    if not grant:
        # Anonymous, or a browser: there is no native grant. The caller falls back to the normal
        # login screen; this is not an error and must not look like one.
        return Handoff("", (), False, "no verified native grant")
    if grant.get("purpose") != "native-http":
        return Handoff("", (), False, "grant is not a native http grant")
    caps = tuple(grant.get("capabilities") or ())
    if "http:owner" not in caps:
        return Handoff("", (), False, "grant lacks http:owner")
    profile_id = grant.get("profile_id")
    if not isinstance(profile_id, str) or not profile_id:
        return Handoff("", (), False, "grant names no profile")
    if not grant.get("subject"):
        return Handoff("", (), False, "grant names no subject")
    return Handoff(profile_id, caps, True)


class Exchanges:
    """Refuses a second conversion of one file-scoped claim, so a captured ticket mints one browser.

    Keyed on the grant's profile + subject + a digest of the whole grant. Bounded and pruned, so a
    hostile client cannot grow it; expiry is short because a real handoff completes immediately.
    """

    def __init__(self) -> None:
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(handoff: Handoff, grant: dict) -> str:
        import hashlib
        import json
        raw = json.dumps(sorted(grant.items()), default=str, separators=(",", ":"))
        return hashlib.sha256(f"{handoff.profile_id}\0{raw}".encode()).hexdigest()

    def claim(self, handoff: Handoff, grant: dict) -> bool:
        """True the first time, False when this exact grant was already exchanged."""
        key = self._key(handoff, grant)
        now = time.monotonic()
        with self._lock:
            self._seen = {k: v for k, v in self._seen.items() if v > now}
            if key in self._seen:
                return False
            if len(self._seen) >= MAX_EXCHANGES:
                oldest = min(self._seen, key=lambda k: self._seen[k])
                self._seen.pop(oldest, None)
            self._seen[key] = now + EXCHANGE_TTL
        return True

    def clear(self) -> None:
        with self._lock:
            self._seen.clear()


def read_only_principal(app, profile_id: str):
    """The principal a native administrator sees: read-only, every profile, no widening.

    Built explicitly rather than derived from a key, because there is no key: ``admin`` access is
    *not* granted (the issue forbids it), every write capability stays off, and ``profiles=["*"]``
    is the all-profile read the issue asks for by default. ``toolsets`` are kept wide because they
    decide only what the page may *show*; the read-only access level is what the page enforces.
    """
    from .registry import Principal
    from .scopes import Scopes

    return Principal(
        f"native:{profile_id}",
        f"native app administrator ({profile_id})",
        Scopes(access="read", toolsets=["*"], profiles=["*"]),
    )


def handoff_reason_text(code: str) -> str:
    """Readable text for the screen; never echoes a grant, profile path or ticket."""
    return {
        "native_off": "The native handoff is not enabled.",
        "native_denied": "This native session may not open the Ledger.",
        "native_replayed": "This handoff was already used.",
    }.get(code, "")
