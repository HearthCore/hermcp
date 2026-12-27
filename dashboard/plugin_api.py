"""Dashboard plugin API: a typed principal is required, then the bridge is asked.

Mounted by Hermes at ``/api/plugins/<manifest name>/`` in this interpreter, which does **not** hold
the Ledger — the Ledger lives in the standalone ``hermcp serve`` process, reachable through the
read-only ``ledger_bridge``.

Two separate questions, kept separate:

* **Who is calling** — answered here, from the request principal only.
* **Is the Ledger there** — answered by the bridge, under kernel-attested peer identity.

The peer credential is not a user identity. It proves the *gateway's* uid opened the socket, and
every local process the gateway proxies for inherits that; it says nothing about which person is on
the browser. So it decides the transport, never the caller.

What is explicitly NOT a caller identity:

* ``has_plugin_activation_token(request)`` — proves admittance, not the person.
* ``request.state.hosted_http_authenticated`` — under hosted isolation this arrives as a bare
  ``bool`` over private IPC (``plugin_host_http_auth.with_hosted_admission``); it carries no
  principal at all.

A request admitted only by those two is refused, not silently served.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("hermcp.dashboard")

router = APIRouter()


def resolve_principal(request: Request) -> Optional[dict[str, Any]]:
    """The request's verified principal, or ``None``.

    The same order ``web_server_sessions._session_mutation_context`` uses, for the same reason: each
    branch is a distinct, already-verified source, and nothing else is consulted.

    1. ``native_http_principal`` — the same-user native grant. Accepted only in its **exact typed
       shape**, the one Hermes' own plugin-route gate uses (``native_http.py``::
       ``_plugin_api_websocket_grant``): ``purpose == 'native-http'`` *and* ``capabilities`` equal
       to ``frozenset({'http:owner'})`` *and* a non-empty ``profile_id`` and ``subject``. Anything
       else is refused, not normalised: a dict that merely *has* a subject is not a grant.
    2. ``request.state.session`` — a verified dashboard session (gated mode).
    3. Loopback with a valid dashboard session token — the host owner, only when the app is not in
       gated mode. ``_has_valid_session_token`` is the real loopback gate (constant-time compare
       against the app's own session token or a provisioned ``HERMES_DASHBOARD_SESSION_TOKEN``); no
       client-supplied value can satisfy it, so this is a proof of the loopback path, not a guess.
    """
    native = getattr(request.state, "native_http_principal", None)
    if _is_native_http_grant(native):
        return {"kind": "native", "subject": native["subject"],
                "profile_id": native["profile_id"]}

    # Hosted isolation refuses unconditionally, and BEFORE any loopback fallback. A hosted child is
    # admitted by the gateway over private IPC and forwards only "the guard passed" — it carries no
    # principal. Checking this first is what makes a genuine hosted wrapper refuse even when it also
    # presents an otherwise valid session token: a hosted request must not be able to reach the
    # loopback branch at all.
    if _is_hosted_admitted(request):
        return None

    session = getattr(request.state, "session", None)
    if session is not None and getattr(session, "user_id", None):
        return {"kind": "session", "subject": session.user_id, "profile_id": None}

    if not getattr(request.app.state, "auth_required", False):
        from hermes_cli.web_server import _has_valid_session_token
        if _has_valid_session_token(request):
            from gateway.owner_identity import host_owner_subject
            return {"kind": "loopback_owner", "subject": host_owner_subject(),
                    "profile_id": None}
    return None


def _is_hosted_admitted(request) -> bool:
    """True when this request arrived through the hosted plugin-isolation channel.

    ``plugin_host_http_auth.with_hosted_admission`` puts ``hosted_http_authenticated`` into the ASGI
    scope state, so it surfaces as request state. Any truthy value means the request is hosted and
    therefore principal-less; the marker is never an identity, only a reason to refuse.
    """
    return bool(getattr(request.state, "hosted_http_authenticated", False))


# The one purpose a plugin route accepts, and the capability set it must carry exactly.
_NATIVE_HTTP_PURPOSE = "native-http"
_NATIVE_HTTP_CAPABILITIES = frozenset({"http:owner"})


def _is_native_http_grant(grant: Any) -> bool:
    """True only for a genuine same-user ``native-http`` grant.

    Type-checked on every field the route later relies on, because ``request.state`` is writable by
    neighbouring middleware and a wrong shape here would be an authorization bypass. This mirrors
    the checks Hermes performs itself in ``native_http._plugin_api_websocket_grant``; it is not a
    second, weaker policy.
    """
    if not isinstance(grant, dict):
        return False
    if grant.get("purpose") != _NATIVE_HTTP_PURPOSE:
        return False
    caps = grant.get("capabilities")
    if not isinstance(caps, frozenset) or caps != _NATIVE_HTTP_CAPABILITIES:
        return False
    for key in ("profile_id", "subject"):
        value = grant.get(key)
        if not isinstance(value, str) or not value:
            return False
    return True


def _bridge():
    """The bridge client, reached by absolute name.

    Hermes loads this file with ``spec_from_file_location`` (``plugin_isolation.import_user_code``),
    so the module has no parent package and a relative import would raise ImportError at load time.
    """
    from hermcp import ledger_bridge

    return ledger_bridge


def _data_dir(principal: dict[str, Any]):
    """The data root for *this principal's* profile, or a refusal.

    Binding happens here and only here: ``settings.hermes_home()`` stays override-blind on purpose,
    so unrelated callers keep their process-level behaviour.

    The order matters and is deliberate:

    1. resolve the *verified* grant home and the process home, and compare them **before** creating
       or touching any directory — a path we are going to reject is never mkdir'd or stat'd;
    2. only then is ``data_dir(Path(profile_id))`` bound, and only for the primary profile;
    3. a secondary profile is denied explicitly. There is no ambient fallback: every branch either
       names the profile it serves or refuses.

    Session and loopback-owner principals are the host's own primary surface, and are bound to the
    process home explicitly rather than left to whatever is ambient.
    """
    from pathlib import Path

    from hermes_constants import get_process_hermes_home
    from hermcp.settings import data_dir

    process_home = Path(str(get_process_hermes_home()))
    profile_id = principal.get("profile_id")

    if principal["kind"] != "native":
        # Primary surface, named explicitly.
        return data_dir(process_home), None
    if not profile_id:
        return None, _refusal(403, "profile binding required")

    grant_home = Path(str(profile_id))
    # Comparison first: no directory is created or inspected for a home we are about to reject.
    if os.path.realpath(grant_home) != os.path.realpath(process_home):
        log.info("dashboard ledger refused: profile %s is not the primary Ledger", profile_id)
        return None, _refusal(403, "ledger is primary-profile only")
    return data_dir(grant_home), None


def _refusal(status: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status)


@router.get("/ledger")
async def ledger_status(request: Request) -> JSONResponse:
    """Whether the Ledger is live, for a caller whose principal we could verify."""
    principal = resolve_principal(request)
    if principal is None:
        # Fail closed: the branch an activation-only or hosted-bool-only request takes.
        log.info("dashboard ledger status refused: no typed principal on the request")
        return _refusal(401, "Unauthorized")

    directory, denied = _data_dir(principal)
    if denied is not None:
        return denied
    answer = await _bridge().query_async(directory, "status")
    if not answer.get("ok"):
        log.warning("dashboard ledger status refused by bridge: %s",
                    answer.get("error") or answer.get("refused"))
        return _refusal(503, "ledger unavailable")
    return JSONResponse({"enabled": bool(answer.get("published")),
                         "authoritative": answer.get("authoritative", "standalone")})


@router.get("/ledger/projections")
async def ledger_projections(request: Request) -> JSONResponse:
    """The bounded, identity-free projections the tab needs."""
    principal = resolve_principal(request)
    if principal is None:
        log.info("dashboard ledger projections refused: no typed principal on the request")
        return _refusal(401, "Unauthorized")

    directory, denied = _data_dir(principal)
    if denied is not None:
        return denied
    answer = await _bridge().query_async(directory, "projections")
    if not answer.get("ok"):
        log.warning("dashboard ledger projections refused by bridge: %s",
                    answer.get("error") or answer.get("refused"))
        return _refusal(503, "ledger unavailable")
    return JSONResponse({"window_hours": answer.get("window_hours", 0),
                         "sessions_bound": bool(answer.get("sessions_bound"))})
