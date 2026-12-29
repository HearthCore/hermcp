"""The result contract of orchestration operations (#270).

An operation answers with an additive `outcome` block, on success and inside the error fields, so a client can
tell apart what Hermes accepted, what was seen to run and how it ended, without parsing prose. The block states
only what this call saw: no polling of its own, no permission, no automatic retry. `docs/result-contract.md`
is the contract; bump `CONTRACT` when a field changes meaning or goes away.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from . import guide

CONTRACT = 1

# The closed vocabularies. Anything else is a programming error, caught by `build`.
ADMISSION = ("accepted", "refused", "unknown", "none")          # did Hermes take the request this call is about?
EXECUTION = ("not_confirmed", "queued", "running", "waiting", "stopping", "ended", "unknown")
COMPLETION = ("pending", "succeeded", "failed", "cancelled", "unknown")
EFFECT = ("none", "accepted", "applied", "unknown")             # what THIS call changed
RETRY = ("safe", "same_key", "read_first", "never")             # repeating this exact call
EVIDENCE = ("gateway_receipt", "run_status", "event_stream", "none")
WATCH = ("registered", "settled", "not_registered", "unknown")
TARGET_KEYS = ("profile", "run_id", "session_id", "session_key", "request_id", "request_key")

_STATUS = {
    "queued": ("queued", "pending"),
    "started": ("not_confirmed", "pending"),
    "running": ("running", "pending"),
    "waiting_for_approval": ("waiting", "pending"),
    "stopping": ("stopping", "pending"),
    "completed": ("ended", "succeeded"),
    "failed": ("ended", "failed"),
    "error": ("ended", "failed"),
    "interrupted": ("ended", "failed"),
    "cancelled": ("ended", "cancelled"),
    "canceled": ("ended", "cancelled"),
    "stopped": ("ended", "cancelled"),
}


def from_status(status: Any) -> tuple[str, str]:
    """(execution, completion) for a gateway run status; anything unrecognised is unknown, never a success."""
    return _STATUS.get(str(status or "").lower(), ("unknown", "unknown"))


def _one(name: str, value: str, allowed: tuple[str, ...]) -> str:
    if value not in allowed:
        raise ValueError(f"outcome.{name}={value!r} is not one of {allowed}")
    return value


def build(operation: str, *, target: dict[str, Any], admission: str, execution: str, completion: str,
          effect: str, retry: str, evidence: str = "none", event: str | None = None,
          state_updated_at: Any = None, watch: str | None = None, watch_reason: str | None = None,
          next_step: dict[str, Any] | None = None, next_blocked: str | None = None) -> dict[str, Any]:
    """One `outcome` block. `target` keeps only the identity keys that are known; no content ever goes in."""
    seen: dict[str, Any] = {"source": _one("evidence", evidence, EVIDENCE)}
    if evidence != "none":
        seen["observed_at"] = round(time.time(), 1)
    if event:
        seen["event"] = event
    if state_updated_at is not None:
        seen["state_updated_at"] = state_updated_at
    out: dict[str, Any] = {
        "contract": CONTRACT,
        "operation": operation,
        "target": {k: target[k] for k in TARGET_KEYS if target.get(k)},
        "admission": _one("admission", admission, ADMISSION),
        "execution": _one("execution", execution, EXECUTION),
        "completion": _one("completion", completion, COMPLETION),
        "effect": _one("effect", effect, EFFECT),
        "retry": _one("retry", retry, RETRY),
        "evidence": seen,
        "next": next_step,
    }
    if watch:
        out["watch"] = {"state": _one("watch", watch, WATCH), **({"reason": watch_reason} if watch_reason else {})}
    if next_blocked:
        out["next_blocked"] = next_blocked
    return out


def step(ctx, tool: str, **args: Any) -> dict[str, Any] | None:
    """The next action as `{tool, call, params}`, or None when this key may not run it. Never grants anything."""
    route = guide.route(ctx.registry, ctx.principal.scopes, tool)
    if route is None:
        return None
    return {"tool": tool, "call": route, "params": {k: v for k, v in args.items() if v not in (None, "")}}


def refused(exc: Any, operation: str, target: dict[str, Any], *, effect: str = "none",
            retry: str | None = None, admission: str | None = None, next_step: dict[str, Any] | None = None) -> Any:
    """Attach the block to a ToolError (unless a more precise one is there) and return the error.

    `effect="unknown"` marks a request that was sent and got no usable answer. Without `retry`, only an
    unreachable gateway before anything was sent (`adapter_error`) is safe to repeat."""
    admission = admission or ("unknown" if effect == "unknown" else "refused")
    retry = retry or ("safe" if exc.code == "adapter_error" else "never")
    exc.extra.setdefault("outcome", build(
        operation, target=target, admission=admission, execution="unknown", completion="unknown",
        effect=effect, retry=retry, next_step=next_step))
    return exc


# -- version-aware capability report (read by `gateway`) --------------------------------------------------


def build_commit(root: Path | None = None) -> str | None:
    """Short commit of the installed checkout, or None (a packaged install has none). Version is not a build."""
    git = (root or Path(__file__).resolve().parent) / ".git"
    try:
        if git.is_file():                                      # a linked worktree: "gitdir: <path>"
            git = Path(git.read_text(encoding="utf-8").split(":", 1)[1].strip())
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref: "):
            return head[:12] or None
        ref = head[5:]
        common = git / "commondir"
        base = (git / common.read_text(encoding="utf-8").strip()) if common.is_file() else git
        if (base / ref).is_file():
            return (base / ref).read_text(encoding="utf-8").strip()[:12] or None
        for line in (base / "packed-refs").read_text(encoding="utf-8").splitlines():
            if line.endswith(" " + ref):
                return line.split()[0][:12]
    except (OSError, IndexError, UnicodeDecodeError):
        return None
    return None


def capabilities(ctx, *, gateway_state: Any, profile_reachable: Any) -> dict[str, Any]:
    """What orchestration can rely on right now, for one profile and this key.

    States: available, unavailable, disabled (switched off here), restricted (this key may not), unknown."""
    from . import __version__

    settings, scopes = ctx.settings, ctx.principal.scopes

    def allowed(tool: str) -> bool:
        return guide.route(ctx.registry, scopes, tool) is not None

    if not allowed("chat_send") and not allowed("chat_run_status"):
        runs = "restricted"
    elif profile_reachable is True:
        runs = {"running": "available", None: "unknown", "unknown": "unknown"}.get(gateway_state, "unavailable")
    elif profile_reachable is False:
        runs = "unavailable"
    else:
        runs = "unknown"
    if not allowed("inbox_poll"):
        watch = events = "restricted"
    else:
        watch = "available" if settings.inbox_watcher else "disabled"
        events = ("disabled" if not settings.mcp_events else
                  "available" if settings.inbox_watcher else "unavailable")
    return {
        "result_contract": CONTRACT,
        "hermcp": {"version": __version__, "build": build_commit()},
        "transport": "ok",                                     # this answer arrived
        "profile": ctx.profile,
        "runs": runs,
        "run_watch": watch,                                    # inbox_poll reports run results
        "events": events,                                      # MCP events; a subscription is a separate step
    }
