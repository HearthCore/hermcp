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
from typing import Any, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("hermcp.dashboard")

router = APIRouter()


def resolve_principal(request: Request) -> Optional[dict[str, Any]]:
    """The request's verified principal, or ``None``.

    The same order ``web_server_sessions._session_mutation_context`` uses, for the same reason: each
    branch is a distinct, already-verified source, and nothing else is consulted.

    1. ``native_http_principal`` — the same-user native grant
       (``{profile_id, subject, purpose, capabilities, scope}``).
    2. ``request.state.session`` — a verified dashboard session (gated mode).
    3. Loopback with a valid dashboard session token — the host owner, only when the app is not in
       gated mode. This mirrors ``_require_token``'s own last branch instead of inventing a fourth
       rule.
    """
    native = getattr(request.state, "native_http_principal", None)
    if isinstance(native, dict) and native.get("subject"):
        return {"kind": "native", "subject": native["subject"],
                "profile_id": native.get("profile_id")}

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


def _bridge():
    """The bridge client, reached by absolute name.

    Hermes loads this file with ``spec_from_file_location`` (``plugin_isolation.import_user_code``),
    so the module has no parent package and a relative import would raise ImportError at load time.
    """
    from hermcp import ledger_bridge

    return ledger_bridge


def _data_dir():
    from hermcp.settings import data_dir

    return data_dir()


def _refusal(status: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status)


@router.get("/ledger")
async def ledger_status(request: Request) -> JSONResponse:
    """Whether the Ledger is live, for a caller whose principal we could verify."""
    if resolve_principal(request) is None:
        # Fail closed: the branch an activation-only or hosted-bool-only request takes.
        log.info("dashboard ledger status refused: no typed principal on the request")
        return _refusal(401, "Unauthorized")

    answer = await _bridge().query_async(_data_dir(), "status")
    if not answer.get("ok"):
        log.warning("dashboard ledger status refused by bridge: %s",
                    answer.get("error") or answer.get("refused"))
        return _refusal(503, "ledger unavailable")
    return JSONResponse({"enabled": bool(answer.get("published")),
                         "authoritative": answer.get("authoritative", "standalone")})


@router.get("/ledger/projections")
async def ledger_projections(request: Request) -> JSONResponse:
    """The bounded, identity-free projections the tab needs."""
    if resolve_principal(request) is None:
        log.info("dashboard ledger projections refused: no typed principal on the request")
        return _refusal(401, "Unauthorized")

    answer = await _bridge().query_async(_data_dir(), "projections")
    if not answer.get("ok"):
        log.warning("dashboard ledger projections refused by bridge: %s",
                    answer.get("error") or answer.get("refused"))
        return _refusal(503, "ledger unavailable")
    return JSONResponse({"window_hours": answer.get("window_hours", 0),
                         "sessions_bound": bool(answer.get("sessions_bound"))})
