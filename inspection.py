"""The canonical session inspection view (#269): the shared shapes, and the decision items #271 aggregates.

One view of one exact session: verified identity, active runs, open run-bound decisions, verified links and the
next steps this key may take. It is read-only, takes no control and starts no model turn.
`docs/session-inspection.md` is the contract; bump `CONTRACT` when a field changes meaning or goes away.
"""
from __future__ import annotations

import time
from typing import Any

from . import guide, outcome
from .adapters import context_telemetry, hapi, named_chats, run_clarify, session_queue, session_return
from .adapters import hsessions as S
from .adapters import session_lineage as SL
from .adapters.common import call_inproc
from .adapters.inbox_store import get_inbox
from .adapters.run_approval import pending_approval
from .adapters.served import reachable
from .registry import ToolError

CONTRACT = 1

#: `ok` has items; `empty` was read and there is nothing; `restricted` this key may not read it;
#: `unknown` no trustworthy source (never to be read as "nothing").
SECTION = ("ok", "empty", "restricted", "unknown")
IDENTITY = ("verified", "ambiguous", "unverified")
DECISION_KINDS = ("approval", "clarification")

MAX_RUNS = 8            # active runs listed
MAX_STATUS_READS = 5    # gateway status reads of one inspection
MAX_DECISIONS = 10
MAX_LINKS = 5
MAX_CARDS = 10
STATUS_TIMEOUT = 5.0
READ_BUDGET = 15.0      # seconds for all status reads together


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


def _may(ctx, tool: str) -> bool:
    return guide.route(ctx.registry, ctx.principal.scopes, tool) is not None


def find_session(ctx, session_id: str | None, named_chat: str | None) -> str:
    """The exact session this call is about: an id (or unambiguous prefix), or a named chat by exact label."""
    if bool(session_id) == bool(named_chat):
        raise ToolError("invalid_arguments", "pass exactly one of session_id or named_chat")
    if named_chat:
        found = named_chats.find(ctx.profile, named_chat)
        if found is None or not found.get("session_id"):
            raise ToolError("named_chat_not_found",
                            f"profile {ctx.profile!r} has no chat named {named_chat.strip()!r} "
                            "(chat_named_chats lists the current ones)")
        return str(found["session_id"])
    with S.open_db(ctx.profile) as db:
        return S.resolve(db, session_id)


def _identity(ctx, sid: str, named_chat: str | None) -> tuple[dict[str, Any], list[str]]:
    """(identity block, the session ids that provably are this conversation)."""
    path = context_telemetry.session_db_path(ctx.settings, ctx.profile)
    lineage, why, relationship, parent = (SL.describe(path, sid) if path else (None, SL.UNREADABLE, "unknown", None))
    out: dict[str, Any] = {"state": "verified" if lineage else "ambiguous" if why == SL.AMBIGUOUS else "unverified",
                           "requested_session_id": sid, "relationship": relationship}
    segments = list(lineage.segments) if lineage else [sid]
    if lineage:
        out.update(root_session_id=lineage.member, current_session_id=segments[-1],
                   compression_hops=len(segments) - 1)
    else:
        out["reason"] = why
    if parent:
        out["parent_session_id"] = parent
    if named_chat:
        out["named_chat"] = named_chat.strip()
    try:
        with S.open_db(ctx.profile) as db:
            row = call_inproc(db.get_session, segments[-1])
    except ToolError:
        row = None
    if row is not None:
        out["archived"] = bool(row.get("archived"))
    return out, segments


class _Run:
    """One candidate run of the session: what the ledger, the session queue and the gateway say about it."""

    def __init__(self, run_id, session_id, watch=None, state=None):
        self.run_id, self.session_id, self.watch, self.queue_state = run_id, session_id, watch, state
        self.status: dict | None = None
        self.own = False
        self.confirmed = False      # a native source (queue, gateway, watch proof) ties it to the session


def _candidates(ctx, segments: list[str]) -> tuple[list[_Run], list[dict] | None, dict[str, int]]:
    """Runs of this session (hermcp's open watches plus the native session queue), the turns from other doors
    and the queue counts. The queue part is None/empty when the queue cannot be read."""
    ids, current = set(segments), segments[-1]
    queue = session_queue.session_queue(ctx.profile, current)
    queued = {t["run_id"]: t["state"] for t in queue or [] if t["run_id"]}
    runs: dict[str, _Run] = {}
    for w in get_inbox(ctx.settings).running():
        if w["profile"] != ctx.profile:
            continue
        run_id = w["run_id"]
        # The watch's own proof, else the gateway-proven workstream binding: the rule session events use.
        native = session_return.bound_session(get_inbox(ctx.settings), w)
        # The requested id only counts while nothing native says where the run really is.
        sid = native or w["session_id"]
        if run_id in queued or sid in ids:
            runs[run_id] = _Run(run_id, sid if sid in ids else current, w, queued.get(run_id))
            runs[run_id].confirmed = run_id in queued or native in ids
    for run_id, state in queued.items():
        if run_id not in runs:
            watch = get_inbox(ctx.settings).get_watch(run_id)
            runs[run_id] = _Run(run_id, current, watch if watch and watch["profile"] == ctx.profile else None, state)
            runs[run_id].confirmed = True
    for run in runs.values():
        run.own = bool(run.watch and run.watch["key_id"] == ctx.principal.id)
    others = None if queue is None else [t for t in queue if not t["run_id"]]
    counts = {} if queue is None else {"running": sum(t["state"] == "running" for t in queue),
                                       "waiting": sum(t["state"] == "queued" for t in queue)}
    # running before queued, then oldest first
    ordered = sorted(runs.values(), key=lambda r: (r.queue_state == "queued",
                                                   (r.watch or {}).get("started_at") or 0, r.run_id))
    return ordered, others, counts


def _read_statuses(ctx, runs: list[_Run]) -> None:
    """One bounded `GET /v1/runs/{id}` per run; a run without an answer keeps `status` None."""
    if not reachable(ctx.profile):
        return
    deadline = time.monotonic() + READ_BUDGET
    for run in [r for r in runs if not ctx.restricted or r.watch][:MAX_STATUS_READS]:
        left = deadline - time.monotonic()
        if left <= 0:
            return
        try:
            code, body = hapi.request_status(ctx.settings, "GET", f"/v1/runs/{run.run_id}", profile=ctx.profile,
                                             timeout=min(STATUS_TIMEOUT, left))
        except ToolError:
            return
        if code == 200 and isinstance(body, dict):
            run.status = body


def _of_this_session(runs: list[_Run], segments: list[str]) -> list[_Run]:
    """Drop a run whose gateway status names a session outside this conversation. The session's own queue
    outranks that: a turn waiting or running there belongs here."""
    keep = []
    for run in runs:
        live = (run.status or {}).get("session_id")
        if run.queue_state is None and isinstance(live, str) and live:
            if live not in segments:
                continue
            run.session_id, run.confirmed = live, True
        keep.append(run)
    return keep


def _run_item(ctx, run: _Run, *, detail: bool, cards: dict) -> dict[str, Any]:
    watch = run.watch or {}
    if detail and run.status is not None:
        status, source = run.status.get("status"), "run_status"
    elif run.queue_state in ("running", "queued"):
        status, source = run.queue_state, "session_queue"
    else:
        status, source = watch.get("last_status"), "watch_record"
    execution, completion = outcome.from_status(status)
    item: dict[str, Any] = {"run_id": run.run_id, "session_id": run.session_id, "execution": execution,
                            "completion": completion, "evidence": {"source": source}, "own": run.own}
    if not run.confirmed:
        item["session_confirmed"] = False       # only the requested session id ties the run to this session
    if watch:
        item.update(started_by=watch["key_name"], started_at=watch["started_at"])
        if run.own or ctx.principal.scopes.access == "admin":
            if watch.get("client_session"):
                item["client_session"] = watch["client_session"]
            if card := cards.get(run.run_id):
                item["session"] = card
    return item


def _runs_section(ctx, runs: list[_Run], others: list[dict] | None, counts: dict) -> dict[str, Any]:
    may_status = _may(ctx, "chat_run_status")
    if not (may_status or _may(ctx, "runs_active")):
        return section(state="restricted", reason="runs need chat_run_status or runs_active")
    shown = runs
    if ctx.restricted:          # as chat_session_queue: a restricted key sees no run id it has no record of
        shown = [r for r in runs if r.watch]
    cards = get_inbox(ctx.settings).run_sessions([r.run_id for r in shown])
    items, ended = [], []
    for run in shown:
        item = _run_item(ctx, run, detail=may_status, cards=cards)
        if item["execution"] == "ended":
            ended.append({"run_id": run.run_id, "completion": item["completion"]})
        else:
            items.append(item)
    for turn in list(others or []) + [{"state": r.queue_state} for r in runs if r not in shown]:
        execution, completion = outcome.from_status(turn["state"])
        items.append({"run_id": None, "execution": execution, "completion": completion,
                      "evidence": {"source": "session_queue"}, "own": False,
                      "origin": turn.get("origin", "run without a record for this key")})
    extra: dict[str, Any] = {}
    if counts:
        extra["queue"] = counts
    if ended:
        extra["recently_ended"] = ended[:MAX_RUNS]
    if others is None and not items:
        return section(state="unknown", limit=MAX_RUNS,
                       reason="the session queue cannot be read; only runs started through hermcp are known",
                       **extra)
    reason = "the session queue cannot be read; turns from other doors are unknown" if others is None else None
    return section(items, limit=MAX_RUNS, reason=reason, **extra)


def _decisions_section(ctx, runs: list[_Run], others: list[dict] | None) -> dict[str, Any]:
    if not may_see_decisions(ctx):
        return section(state="restricted", reason="decisions need the approvals scope")
    clarify = _may(ctx, "clarify_pending")
    items = [item if r.confirmed else {**item, "session_confirmed": False}
             for r in runs if r.status is not None
             for item in decisions_of_run(ctx, r.run_id, r.status, own=r.own and clarify, session_id=r.session_id)]
    blind = None
    if any(r.status is None for r in runs):
        blind = "not every run status could be read"
    elif others is None:
        blind = "the session queue cannot be read; only runs started through hermcp were checked"
    elif others:
        blind = "turns from other doors are not checked here; see approvals_pending"
    if blind and not items:
        return section(state="unknown", reason=blind)
    return section(items, reason=blind, limit=MAX_DECISIONS)


def _links_section(ctx, segments: list[str], runs: list[_Run]) -> dict[str, Any]:
    runs_on, cards_on = _may(ctx, "runs_active"), _may(ctx, "kanban_list")
    if not (runs_on or cards_on):
        return section(state="restricted", reason="workstreams need runs_active or kanban_list")
    found = get_inbox(ctx.settings).ws_links(ctx.principal.id, ctx.profile, session_ids=segments,
                                             run_ids=[r.run_id for r in runs if r.confirmed], limit=MAX_LINKS)
    items = []
    for ws in found:
        item: dict[str, Any] = {"kind": "workstream", "id": ws["id"],
                                "runs": sum(m["kind"] == "run" for m in ws["members"])}
        cards = [m for m in ws["members"] if m["kind"] == "card"]
        if cards and cards_on and not ctx.principal.scopes.restricted:
            item["cards"] = [{"card_id": m["ref"], "board": m["board"]} for m in cards[:MAX_CARDS]]
        if len(cards) > len(item.get("cards", [])):
            item["hidden_cards"] = len(cards) - len(item.get("cards", []))     # counted, never named
        items.append(item)
    return section(items, limit=MAX_LINKS)


def _next_steps(ctx, identity: dict, runs_section: dict) -> dict[str, list]:
    """`read` attaches and changes nothing; `act` continues or controls a run and is an explicit choice."""
    sid = identity.get("current_session_id") or identity["requested_session_id"]
    read = [outcome.step(ctx, "sessions_messages", session_id=sid, profile=ctx.profile)]
    act = []
    active = [r for r in runs_section["items"] if r.get("run_id")]
    for run in active[:3]:
        read.append(outcome.step(ctx, "chat_run_status", run_id=run["run_id"], profile=ctx.profile))
        # Controlling needs the key's own run (another client's needs force=true and the user's request) that is
        # also proven to belong here. An unconfirmed one gets the status read above and nothing to act with.
        if run["own"] and run.get("session_confirmed", True):
            act.append(outcome.step(ctx, "chat_run_steer", run_id=run["run_id"], profile=ctx.profile))
            act.append(outcome.step(ctx, "chat_run_cancel", run_id=run["run_id"], profile=ctx.profile))
    idle = runs_section["state"] == "empty"
    if idle and identity["state"] == "verified" and not identity.get("archived") and reachable(ctx.profile):
        act.append(outcome.step(ctx, "chat_send", session_id=sid, profile=ctx.profile))
    return {"read": [s for s in read if s], "act": [s for s in act if s]}


def inspect(ctx, session_id: str, *, named_chat: str | None = None) -> dict[str, Any]:
    """The inspection block of one exact session id (see `find_session`)."""
    identity, segments = _identity(ctx, session_id, named_chat)
    runs, others, counts = _candidates(ctx, segments)
    if _may(ctx, "chat_run_status") or may_see_decisions(ctx):
        _read_statuses(ctx, runs)
        runs = _of_this_session(runs, segments)
    runs_view = _runs_section(ctx, runs, others, counts)
    return {"contract": CONTRACT, "profile": ctx.profile, "identity": identity, "runs": runs_view,
            "decisions": _decisions_section(ctx, runs, others), "links": _links_section(ctx, segments, runs),
            "next": _next_steps(ctx, identity, runs_view)}
