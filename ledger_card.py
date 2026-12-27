"""The Ledger card: an MCP Apps view (io.modelcontextprotocol/ui) on the `ledger` tool.

A host that supports MCP Apps renders ``ledger_assets/card.html`` next to the call; every other client keeps the
plain text digest, which this module never changes. The card decides nothing: its button only asks the host to open
the approvals page, where the owner signs in.

Data reaches the view three ways, each behind the key's existing gates:
- the digest itself (the tool result the model also reads);
- ``_meta`` of that result (shown to the view, not to the model): the requests this key may see on the approvals
  page, and that page's address;
- ``tools/call`` from the view to ``approvals_pending`` and ``runs_active``, like any other call of the key.
"""
from __future__ import annotations

import time
from functools import lru_cache
from pathlib import Path
from typing import Any

from .adapters.approval_requests import PAGE_PATH
from .adapters.common import list_profile_names
from .adapters.served import served_info

TOOL = "ledger"
URI = "ui://hermcp/ledger.html"
MIME = "text/html;profile=mcp-app"
META_KEY = "hermcp/card"
HTML_PATH = Path(__file__).resolve().parent / "ledger_assets" / "card.html"
MAX_REQUESTS = 10
MAX_PROFILES = 6

#: ``_meta`` of the tool descriptor. `ui.resourceUri` is the standard; the flat key is the spec's older spelling,
#: which the official SDK still sets; the two `openai/*` strings are ChatGPT's status line and ignored elsewhere.
TOOL_META = {
    "ui": {"resourceUri": URI},
    "ui/resourceUri": URI,
    "openai/toolInvocation/invoking": "Reading the ledger…",
    "openai/toolInvocation/invoked": "Ledger read.",
}

RESOURCE = {"uri": URI, "name": "ledger-card", "title": "Ledger card", "mimeType": MIME,
            "description": "Interactive view of the `ledger` digest for clients with MCP Apps support."}


@lru_cache(maxsize=1)
def _html() -> str:
    return HTML_PATH.read_text(encoding="utf-8")


def read(uri: Any) -> dict[str, Any] | None:
    """The `resources/read` result, or None for any other URI. The page is static and carries no data."""
    if uri != URI:
        return None
    # No `csp`: the view loads nothing from anywhere, so the host's deny-all default is the right one.
    return {"contents": [{"uri": URI, "mimeType": MIME, "text": _html(), "_meta": {"ui": {"prefersBorder": True}}}]}


def result_meta(app, principal) -> dict[str, Any]:
    """What the view needs beyond the digest. `app` is the HermcpApp.

    The requests are exactly those the approvals page would list for this key signed in with itself
    (`ApprovalPage._may_see`), without their arguments.
    """
    data: dict[str, Any] = {"requests": [], "approvals_url": None}
    sc = principal.scopes
    if sc.approvals:     # `approvals_pending` answers one profile per call: tell the view which ones to ask
        names = [n for n in list_profile_names() if sc.profile_allowed(n)]
        served = served_info()["served"]
        data["profiles"] = [n for n in names if n in served][:MAX_PROFILES] or None
    page = app.approval_page
    if page is None:
        return {META_KEY: data}
    from .ledger_approvals import Session
    session = Session(kind="key", subject=principal.id, csrf="", expires=0)
    now = time.time()
    seen = [r for r in app.approvals.pending() if page._may_see(session, principal, r)]
    data["requests"] = [{"tool": r.tool, "profile": r.profile, "reasons": r.reasons, "key_name": r.key_name,
                         "expires_in_s": max(0, int(r.expires - now))} for r in seen[:MAX_REQUESTS]]
    data["requests_total"] = len(seen)
    # Only an absolute address can be opened from the card (the host's iframe has no origin of ours).
    if app.settings.public_origin:
        data["approvals_url"] = app.settings.public_origin.rstrip("/") + PAGE_PATH
    return {META_KEY: data}
