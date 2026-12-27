"""Dashboard backend for the Ledger tab (#207), mounted at ``/api/plugins/hermcp/``.

The whole point of this module is the *order* of its checks, so it does the least it can:

1. The gateway's app-wide middleware has already redeemed any ``x-hermes-gateway-ticket`` into
   ``request.state.native_http_principal`` before this handler runs. We never read the header and
   never re-validate it — a second authority would be a weaker one.
2. Without a grant the answer is ``401`` and the browser is told to use the normal Ledger login.
   This is the anonymous and the plain-browser case, and it is a refusal, not a fallback that
   quietly lands the caller somewhere authenticated.
3. With a grant, the handoff policy decides (opt-in, ``auth=key``, ``http:owner``, a served
   profile). Anything that fails it is ``403`` with a reason that names no path, ticket or profile
   home.
4. Success sets #206's own session cookie. There is no second session type, no token in the body,
   and nothing the renderer stores.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

# The plugin file is imported as its own module (``hermes_dashboard_plugin_hermcp``), not as part of
# the package, so hermcp is reached through the plugin's real package name when it is loaded as a
# plugin, and through a plain import when it is exercised directly by the test suite.
try:  # pragma: no cover - depends on the host's import mode
    from hermcp import ledger_native
except ImportError:  # pragma: no cover
    import ledger_native

log = logging.getLogger("hermcp.dashboard")

router = APIRouter()

_EXCHANGES = ledger_native.Exchanges()


def _state():
    """``(settings, sessions)`` published by the running hermcp, or ``(None, None)``.

    The plugin is mounted on the gateway's app while hermcp serves its own; the published pair is
    the only shared truth, and there is deliberately no fallback that invents a policy.
    """
    return ledger_native.published()


@router.get("/handoff")
async def handoff(request: Request) -> JSONResponse:
    """Open the Ledger for a verified native request: sets the #206 session cookie, or refuses."""
    settings, sessions = _state()
    if settings is None or sessions is None:
        # The tab is installed but hermcp is not the process serving it: nothing to hand off to.
        return JSONResponse({"detail": "ledger unavailable"}, status_code=503)
    state = ledger_native.evaluate(request, settings)
    if not state.permitted:
        grant = ledger_native._grant(request)
        code = 403 if grant else 401
        return JSONResponse({"detail": state.reason}, status_code=code,
                            headers={"Cache-Control": "no-store"})
    if not _EXCHANGES.claim(state, ledger_native._grant(request)):
        return JSONResponse({"detail": ledger_native.handoff_reason_text("native_replayed")},
                            status_code=409, headers={"Cache-Control": "no-store"})
    response = JSONResponse({"signed_in": True, "read_only": True, "profiles": "all",
                             "ledger": "/ledger"}, headers={"Cache-Control": "no-store"})
    # The cookie is #206's; the browser and a native sign-in are indistinguishable to the page.
    principal = ledger_native.read_only_principal(request.app, state.profile_id)
    sessions.set_native_session(response, principal)
    return response


@router.get("/status")
async def status(request: Request) -> JSONResponse:
    """What this tab may do, without opening a session. Says nothing about who the caller is."""
    settings, _ = _state()
    if settings is None:
        return JSONResponse({"enabled": False, "reason": "ledger unavailable"}, status_code=503)
    why = ledger_native.policy_error(settings)
    return JSONResponse({"enabled": not why, "reason": why,
                         "read_only": True, "profiles": "all",
                         "native_session": bool(ledger_native._grant(request))},
                        headers={"Cache-Control": "no-store"})
