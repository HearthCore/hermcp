"""The open decisions of every profile in one read-only view (#271): `ledger(decisions=true)`.

It aggregates what `approvals_pending` and `clarify_pending` already show under the same authorization, in the
item shape of the session inspection (`inspection.decisions_of_run`, #269), and adds what answering needs: the
request text, the choices this key may give and the exact typed call. Approvals and clarifications keep their own
write tools; nothing here answers, claims or changes anything, and an event is only a reason to read it.
`docs/decisions.md` is the contract.
"""
from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

from . import guide, inspection, outcome
from .adapters import run_clarify
from .adapters.common import list_profile_names
from .adapters.inbox_store import get_inbox
from .adapters.served import reachable, served_info
from .registry import AdapterError, ToolError
from .toolsets import scope_view

CONTRACT = 1
LIMIT = 50
READ_BUDGET = 15.0      # seconds for every bridge and run status read of one view together


def _now() -> float:
    return time.monotonic()


def view(ctx) -> dict[str, Any]:
    """`decisions` is one section ({state, items}); `sources` says what could not be read and why."""
    sees_approvals = inspection.may_see_decisions(ctx)
    sees_questions = guide.route(ctx.registry, ctx.principal.scopes, "clarify_pending") is not None
    if not (sees_approvals or sees_questions):
        return {"contract": CONTRACT, "decisions": inspection.section(
            state="restricted", reason="open approvals and clarifications need the approvals scope")}
    scopes = ctx.principal.scopes
    names = scope_view(scopes, "approvals", [n for n in list_profile_names() if scopes.profile_allowed(n)]).profiles
    info = served_info()
    items: list[dict] = []
    problems: list[dict] = []
    offline: list[str] = []
    deadline = _now() + READ_BUDGET
    for profile in names:
        sub = replace(ctx, profile=profile)
        sessions: list[dict] = []
        if reachable(profile, info) is False:
            offline.append(profile)
        elif sees_approvals:
            if _now() < deadline:
                sessions = _session_approvals(sub, problems)
            else:
                problems.append({"profile": profile, "door": "session", "state": "unknown",
                                 "reason": "not read: the read budget of this call was used up"})
        # a prompt the bridge lists is answered through approvals_answer: once, as `approvals_pending` counts it
        items += sessions + _run_decisions(sub, sees_approvals, sees_questions, problems,
                                           {s["request_id"] for s in sessions}, deadline)

    hidden = ([] if sees_approvals else ["approval"]) + ([] if sees_questions else ["clarification"])
    # "empty" only when everything this key may see was read; a source that failed is never "nothing waits".
    state = "ok" if items else ("unknown" if problems else "empty")
    reason = "incomplete: not every source could be read; see sources" if problems else None
    out: dict[str, Any] = {"contract": CONTRACT, "count": len(items),
                           "decisions": inspection.section(items, state=state, limit=LIMIT, reason=reason)}
    if problems:
        out["sources"] = problems[:LIMIT]
    if offline:
        out["offline_profiles"] = offline       # no running gateway serves them: no session approval can wait there
    if hidden:
        out["restricted_kinds"] = hidden
    return out


def _session_approvals(ctx, problems: list[dict]) -> list[dict]:
    """Approvals of the gateway's chat sessions (the bridge), answered through `approvals_answer`."""
    from . import bridge
    from .tools.approvals import _ask, _target
    try:
        target = _target(ctx)
        pending = _ask(ctx, {"op": "list"}, target)["pending"]
    except AdapterError as exc:       # bridge not loaded or not answering (a ToolError subclass: catch it first)
        problems.append({"profile": ctx.profile, "door": "session", "state": "unknown", "reason": str(exc)})
        return []
    except ToolError as exc:          # a restricted key on the shared default socket, or a bridge refusal
        state = "restricted" if exc.code == "forbidden" else "unknown"
        problems.append({"profile": ctx.profile, "door": "session", "state": state, "reason": exc.message})
        return []
    if target.shared:                 # one socket, every profile's approvals
        pending = bridge.entries_for_profile(pending, ctx.profile)
    out = []
    for p in pending:
        item = {"kind": "approval", "door": "session", "profile": ctx.profile, "session_key": p.get("session_key"),
                "request_id": p.get("request_id"), "status": "waiting",
                "command": p.get("command"), "description": p.get("description")}
        out.append(_approval_control(ctx, item, "approvals_answer", p.get("allowed_choices"),
                                     session_key=item["session_key"], request_id=item["request_id"]))
    return out


def _run_decisions(ctx, sees_approvals: bool, sees_questions: bool, problems: list[dict],
                   listed: set, deadline: float) -> list[dict]:
    """What the profile's chat runs wait for. One status read per run, shared by both kinds."""
    from .tools.approvals import run_approvals, run_reader
    box = get_inbox(ctx.settings)
    read = run_reader(ctx.settings, ctx.profile, problems, deadline=deadline, now=_now)

    out: list[dict] = []
    approvals: dict[str, dict] = {}
    if sees_approvals:
        approvals = {e["run_id"]: e for e in run_approvals(ctx.settings, ctx.profile, listed, read=read)}
    watched = sorted({w["run_id"] for w in box.active_watches() if w.get("profile") == ctx.profile})
    for run_id in sorted(set(watched) | set(approvals)):
        entry = approvals.get(run_id)
        code, st = read(run_id)                     # also for a key without questions: a failure must show
        if code != 200 or not isinstance(st, dict) or not st.get("status"):
            st = {}
        elif sees_questions and not run_clarify.projection_supported(st):
            from .tools.clarify import UNSUPPORTED_OLDER
            problems.append({"profile": ctx.profile, "run_id": run_id, "door": "run", "state": "unsupported",
                             "reason": UNSUPPORTED_OLDER})
        if entry:
            out.append(_run_approval(ctx, entry))
        if sees_questions and st:
            out += _questions(ctx, run_id, st)
    return out


def _run_approval(ctx, e: dict) -> dict:
    item = {"kind": "approval", "door": "run", "profile": ctx.profile, "run_id": e["run_id"],
            "session_id": e.get("session_id"), "request_id": e["request_id"],
            "execution_generation": e.get("execution_generation"),
            "status": "waiting" if e.get("verified") else "unverified",
            "command": e.get("action"), "description": e.get("rationale")}
    if e.get("approval_key"):                   # the handle the inbox event and approval_detail use
        item["approval_key"] = e["approval_key"]
    if not e.get("verified"):
        return {**item, "choices": [], "control": None,
                "blocked": "the gateway did not confirm that the run still waits; read the run first"}
    return _approval_control(ctx, item, "chat_run_approval", e.get("choices"), run_id=item["run_id"],
                             request_id=item["request_id"], execution_generation=item["execution_generation"])


def _approval_control(ctx, item: dict, tool: str, offered: list | None, **params: Any) -> dict:
    """The eligible choices and the exact answer call, or why this key has none. Grants nothing."""
    from .tools.chat import ADMIN_CHOICES, always_allowed
    admin = ctx.principal.scopes.access == "admin"
    allowed = {"session": admin, "always": always_allowed(ctx)}
    control = outcome.step(ctx, tool, profile=ctx.profile, **params)
    choices = [c for c in (offered or ADMIN_CHOICES) if c in ADMIN_CHOICES and allowed.get(c, True)]
    item = {**item, "choices": choices if control else [], "control": control}
    if control:
        item["choose"] = ["choice"]
    else:
        item["blocked"] = f"this key may not run {tool}"
    return item


def _questions(ctx, run_id: str, st: dict) -> list[dict]:
    """The run's clarifications, in the shared item shape; text only with the `clarify` scope."""
    pending = {c["request_id"]: c for c in run_clarify.pending_clarifications(st)}
    out = []
    # own=True: the same runs `approvals_pending` lists clarifications of (every watched run of the profile).
    for base in inspection.decisions_of_run(ctx, run_id, st, own=True):
        if base["kind"] != "clarification":
            continue
        base.pop("next", None)                  # that is the read which shows the text; this view carries it
        clar = pending[base["request_id"]]
        item = {**base, "door": "run", "multi_select": bool(clar.get("multi_select"))}
        if clar.get("expires_in_s") is not None:
            item["expires_in_s"] = clar["expires_in_s"]
        if ctx.principal.scopes.clarify:
            item["question"] = clar.get("question")
            if clar.get("options"):
                item["options"] = clar["options"]
        control = blocked = None
        if not clar.get("answerable"):
            if clar.get("status") != "expired":
                item["status"] = "unsupported"
            blocked = clar.get("unsupported_reason") or "that clarification is no longer open"
        else:
            control = outcome.step(ctx, "clarify_answer", profile=ctx.profile, run_id=run_id,
                                   request_id=item["request_id"],
                                   execution_generation=item["execution_generation"])
            blocked = None if control else "this key may not run clarify_answer"
        item["control"] = control
        if control:
            item["choose"] = ["answer_kind", "answer or answers"]
        else:
            item["blocked"] = blocked
        out.append(item)
    return out
