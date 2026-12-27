"""Dashboard plugin API: the native route asks the bridge, and refuses when it cannot.

Mounted by Hermes at ``/api/plugins/hermcp/`` (``_mount_one_plugin_api``), in-process or, under
``plugins.isolation: host``, in the requesting profile's plugin host. Either way this module runs in
an interpreter that does **not** hold the Ledger: the Ledger lives in the standalone
``hermcp serve`` process. The read-only bridge (``ledger_bridge``) is how we ask it.

What is never used as identity here:

* ``request.state.native_http_principal`` / ``hosted_http_authenticated`` -- the kernel of
  ``web_server._require_token`` returns early for both, so they only say "the route guard passed",
  not *who* is calling. They are not Ledger identity.
* ``has_plugin_activation_token(request)`` -- same reason: mounting, not a person.
* Any header, query field or body field the caller supplies.

What identity therefore is: the peer credential of the Unix socket, checked by the kernel, in the
standalone process. This module cannot forge it and cannot weaken it; all it can do is ask and
relay the answer. An absent or refusing bridge is a refusal here, never an empty page.
"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import ledger_bridge

log = logging.getLogger("hermcp.dashboard")

router = APIRouter()


def _data_dir() -> Path:
    """hermcp's own data dir, where the standalone process publishes the bridge socket."""
    from ..settings import data_dir as resolve

    return resolve()


def _refusal(detail: str, status: int = 503) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status)


@router.get("/ledger")
async def ledger_status(_request: Request) -> JSONResponse:
    """Whether the Ledger is live, answered by the standalone process over the bridge.

    Deliberately no identity fields in the response: the browser still authenticates against
    hermcp's own Ledger surface, so this route never becomes a second place where "who is this"
    is decided.
    """
    answer = ledger_bridge.query(_data_dir(), "status")
    if not answer.get("ok"):
        # Fail closed: unprovable is refused. A 503 with a reason, never a 200 with no data.
        log.warning("dashboard ledger status refused: %s", answer.get("error") or answer.get("refused"))
        return _refusal("ledger unavailable")
    return JSONResponse({"enabled": bool(answer.get("published")),
                         "authoritative": answer.get("authoritative", "standalone")})


@router.get("/ledger/projections")
async def ledger_projections(_request: Request) -> JSONResponse:
    """The bounded, identity-free projections the tab needs."""
    answer = ledger_bridge.query(_data_dir(), "projections")
    if not answer.get("ok"):
        log.warning("dashboard ledger projections refused: %s",
                    answer.get("error") or answer.get("refused"))
        return _refusal("ledger unavailable")
    return JSONResponse({"window_hours": answer.get("window_hours", 0),
                         "sessions_bound": bool(answer.get("sessions_bound"))})
