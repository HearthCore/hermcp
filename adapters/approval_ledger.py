"""Approval ledger bookkeeping shared by the answer paths (approvals_answer, chat_run_approval).

Kept out of the tool modules so both can use it without importing each other. Everything here is
best effort: an answer that went through must never fail because the ledger could not be updated.
"""
from __future__ import annotations

from .. import outcome as OC
from ..registry import ToolError
from .inbox_store import get_inbox


def surface_of(ctx) -> str:
    """Which surface answered, from what hermcp already knows (no names, no guessing).

    `principal.client` is the coarse label derived from request headers (claude-code, cowork, …); a key
    without one is reported as `mcp`. The gateway's own label (telegram, cli, smart) comes from the hook.
    """
    if surface := getattr(ctx, "surface", ""):
        return surface
    client = getattr(ctx.principal, "client", "") or ""
    return f"mcp:{client}" if client else "mcp"


def settle(ctx, *, session_key=None, run_id=None, approval_id=None, choice, note=None) -> dict | None:
    """Settle the matching waiting approval row. First answer wins; later ones are logged.

    Returns the settled row when this call settled it, else None (already settled / unknown).
    """
    try:
        box = get_inbox(ctx.settings)
        row = box.find_approval(session_key=session_key, run_id=run_id, approval_id=approval_id)
        surface = surface_of(ctx)
        watched_out = None
        # The gateway's API-session hook may lack the request ID; the watcher has it, but its
        # row lacks the bridge session_key. Settle that exact row first so the next watcher tick
        # cannot mistake an acknowledged decision for a vanished prompt. Keep the hook's legacy
        # row and decision protocol intact. Never correlate by session alone or across profiles.
        parts = session_key.split(":", 4) if isinstance(session_key, str) else []
        if (approval_id and len(parts) == 5 and parts[0] == "agent"
                and parts[2:4] == ["api_server", "dm"] and parts[4]
                and (row is None or (row.get("origin") == "hook" and not row.get("approval_id")))):
            watched = box.find_watched_approval(profile=ctx.profile, session_id=parts[4],
                                                approval_id=approval_id)
            if watched is not None and (row is None or watched["approval_key"] != row["approval_key"]):
                out, applied = box.settle_approval(
                    approval_key=watched["approval_key"], decision=choice, surface=surface,
                    actor=ctx.principal.name, note=note, run_id=watched.get("run_id"))
                if applied:
                    watched_out = out
        if row is None:
            settled = box.find_approval(session_key=session_key, run_id=run_id, approval_id=approval_id,
                                        waiting_only=False)
            if settled is not None:
                box.record_decision(approval_key=settled["approval_key"], outcome="too_late_already_decided",
                                    surface=surface, decision=choice, actor=ctx.principal.name, note=note,
                                    run_id=run_id)
            return watched_out
        out, applied = box.settle_approval(approval_key=row["approval_key"], decision=choice, surface=surface,
                                           actor=ctx.principal.name, note=note, run_id=run_id)
        return out if applied else watched_out
    except Exception:  # noqa: BLE001 - bookkeeping must never break an answer that went through
        return None


def note_attempt(ctx, *, run_id=None, session_key=None, approval_id=None, outcome, choice=None, note=None) -> None:
    """Record an attempt that did NOT go through (refused, error, no longer pending)."""
    try:
        box = get_inbox(ctx.settings)
        row = box.find_approval(session_key=session_key, run_id=run_id, approval_id=approval_id,
                                waiting_only=False)
        if row is None:
            return
        real = outcome
        if row.get("approval_state") != "waiting" and outcome not in ("too_late_already_decided",):
            real = "too_late_already_decided"
        box.record_decision(approval_key=row["approval_key"], outcome=real, surface=surface_of(ctx),
                            decision=choice, actor=ctx.principal.name, note=note, run_id=run_id)
    except Exception:  # noqa: BLE001
        pass


def refuse_settled(ctx, exc: ToolError, *, run_id=None, session_key=None, request_id: str,
                   run_status: str | None = None) -> ToolError:
    """Say why an approval can no longer be answered (`decision_state`) and attach the outcome block.

    already_decided (a recorded answer exists: an exact replay or another surface won), expired, cancelled
    (the run was cancelled), ended (the run finished), replaced (the run waits for another request) or
    not_pending (nothing recorded says why)."""
    try:
        row = get_inbox(ctx.settings).find_approval(run_id=run_id, session_key=session_key,
                                                    approval_id=request_id, waiting_only=False)
    except Exception:  # noqa: BLE001 - a missing hint, never a second failure
        row = None
    recorded = row.get("approval_state") if row and row.get("approval_id") == request_id else None
    execution, completion = OC.from_status(run_status)
    state = ("already_decided" if recorded in ("approved", "denied") else
             "expired" if recorded == "expired" else
             "cancelled" if completion == "cancelled" else
             "ended" if execution == "ended" else
             "replaced" if exc.extra.get("pending_request_id") else "not_pending")
    exc.extra["decision_state"] = state
    return OC.refused(exc, "approval.answer",
                      {"profile": ctx.profile, "run_id": run_id, "session_key": session_key,
                       "request_id": request_id},
                      next_step=OC.step(ctx, "ledger", decisions=True) or OC.step(ctx, "approvals_pending",
                                                                                  profile=ctx.profile))


def answered(ctx, *, run_id=None, session_key=None, request_id: str) -> dict:
    """The outcome block of an approval the gateway took. The answer is no statement about the run's end."""
    return OC.build("approval.answer",
                    target={"profile": ctx.profile, "run_id": run_id, "session_key": session_key,
                            "request_id": request_id},
                    admission="accepted", execution="unknown", completion="unknown", effect="applied", retry="never",
                    evidence="gateway_receipt",
                    next_step=OC.step(ctx, "chat_run_status", run_id=run_id, profile=ctx.profile) if run_id else None)
