"""The canonical session inspection view (#269): the shared shapes, and the decision items #271 aggregates.

One view of one exact session: verified identity, active runs, open run-bound decisions, verified links and the
next steps this key may take. It is read-only, takes no control and starts no model turn.
`docs/session-inspection.md` is the contract; bump `CONTRACT` when a field changes meaning or goes away.
"""
from __future__ import annotations

from typing import Any

from . import guide, outcome
from .adapters import run_clarify
from .adapters.run_approval import pending_approval

CONTRACT = 1

#: `ok` has items; `empty` was read and there is nothing; `restricted` this key may not read it;
#: `unknown` no trustworthy source (never to be read as "nothing").
SECTION = ("ok", "empty", "restricted", "unknown")
IDENTITY = ("verified", "ambiguous", "unverified")
DECISION_KINDS = ("approval", "clarification")


def section(items: list | None = None, *, state: str | None = None, reason: str | None = None,
            limit: int | None = None, **extra: Any) -> dict[str, Any]:
    """One section of the view. The state follows from the items unless given; `limit` marks what was cut."""
    items = list(items or [])
    state = state or ("ok" if items else "empty")
    if state not in SECTION:
        raise ValueError(f"inspection section state {state!r} is not one of {SECTION}")
    out: dict[str, Any] = {"state": state, "items": items if limit is None else items[:limit], **extra}
    if limit is not None and len(items) > limit:
        out["truncated"] = True
    if reason:
        out["reason"] = reason
    return out


def may_see_decisions(ctx) -> bool:
    """Whether this key may see that runs wait for a decision (the gate of `approvals_pending`)."""
    return guide.route(ctx.registry, ctx.principal.scopes, "approvals_pending") is not None


def decisions_of_run(ctx, run_id: str, status: dict, *, own: bool, session_id: str | None = None) -> list[dict]:
    """The open decisions one run status (GET /v1/runs/{id}) reports, as compact items.

    No command, question or option text: the item names what waits and which read shows it. Clarifications are
    listed for the key's own runs only, as `clarify_pending` scans them. The caller checks `may_see_decisions`.
    """
    base = {"profile": ctx.profile, "run_id": run_id, "session_id": session_id or status.get("session_id")}
    items = []
    approval = pending_approval(status)
    if approval:
        items.append({"kind": "approval", **base, "request_id": approval["request_id"],
                      "next": outcome.step(ctx, "approvals_pending", profile=ctx.profile)})
    if own:
        for clar in run_clarify.pending_clarifications(status):
            items.append({"kind": "clarification", **base, "request_id": clar["request_id"],
                          "execution_generation": clar.get("execution_generation"), "status": clar.get("status"),
                          "next": outcome.step(ctx, "clarify_pending", run_id=run_id, profile=ctx.profile)})
    return items
