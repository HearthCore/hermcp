"""The Hermes webapp's username and password, checked with Hermes' own basic-auth provider.

Compatibility boundary: nothing else imports `plugins.dashboard_auth.basic`. Nothing is stored here; when the
login is not configured (or this Hermes has no such provider) it is simply unavailable.
"""
from __future__ import annotations

import hashlib
import logging

from .adapters.common import hermes_scope

log = logging.getLogger("hermcp.webapp_auth")


def _load():
    from plugins.dashboard_auth.basic import BasicAuthProvider, _settings

    settings = _settings()
    return BasicAuthProvider(**settings), settings


def _fingerprint(settings) -> str:
    """Changes with the username or password, so it ends sessions opened with the old ones."""
    secret = settings.get("credential_id") or settings["password_hash"]
    return hashlib.sha256(f"{settings['username']}\0{secret}".encode()).hexdigest()


def current() -> str | None:
    """Fingerprint of the configured login, or None when there is none."""
    try:
        with hermes_scope("default"):
            return _fingerprint(_load()[1])
    except Exception as exc:  # noqa: BLE001 - not configured or not available: no login
        log.debug("webapp login unavailable: %s", type(exc).__name__)
        return None


def verify(username: str, password: str) -> str | None:
    """Fingerprint of the login when username and password match, else None."""
    try:
        with hermes_scope("default"):
            provider, settings = _load()
            provider.complete_password_login(username=username, password=password)
            return _fingerprint(settings)
    except Exception as exc:  # noqa: BLE001 - wrong password and unavailable look the same to the caller
        log.debug("webapp login refused: %s", type(exc).__name__)
        return None
