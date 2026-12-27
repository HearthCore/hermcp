"""Run-watcher producer for clarification lifecycle events (#205).

The watcher already polls every watched run's status once per tick; this module reads the
clarifications out of that same status and emits the transitions the *native* side made, so a
clarification answered in its chat, skipped, cancelled or expired still produces exactly one
terminal event.

Per run it remembers only what it needs to classify the next transition — the clarification ids
it saw pending and the last status it saw — in process memory:

* a clarify id that appears pending for the first time → ``hermes.clarify.requested``;
* an id that was pending and is no longer, while the run still runs → ``answered``, unless the run
  itself left the waiting state on our own control call (``watches.control``), in which case the
  question was cancelled or expired with the run and the event says so;
* an id waiting when the run reached a terminal state → ``cancelled`` (the turn ended, the question
  was dropped) or ``expired`` (its deadline is in the past).

The answer path (``tools.clarify``) emits its own ``answered``/``skipped`` for the answers it
applied. Both producers go through ``clarify_events.emit``, whose Ledger claim (one row per
clarification + event name) makes a second emission of the same transition impossible. Losing this
in-memory memory on restart costs nothing: the claim that exists still holds, and a state that
already reached the Ledger is not re-claimed.
"""
from __future__ import annotations

import time
from typing import Any

from . import clarify_events, run_clarify

MAX_RUNS = 2000   # bounded: idle runs are forgotten when their watch finishes


def _state(watcher) -> dict[str, dict[str, Any]]:
    st = getattr(watcher, "_clarify_state", None)
    if st is None:
        st = {}
        setattr(watcher, "_clarify_state", st)
    return st


def forget(watcher, run_id: str) -> None:
    _state(watcher).pop(run_id, None)


def observe(box, settings, watcher, w: dict, st: dict) -> None:
    """One observation of one watched run (called from the watcher tick)."""
    if not getattr(settings, "mcp_events", True):
        return
    run_id = w["run_id"]
    profile = w.get("profile")
    session_id = st.get("session_id") if isinstance(st.get("session_id"), str) else w.get("session_id")
    if not profile or not isinstance(session_id, str) or not session_id:
        return
    memory = _state(watcher)
    if run_id not in memory and len(memory) >= MAX_RUNS:
        memory.clear()                                  # bounded; the Ledger claims keep it correct
    seen = memory.setdefault(run_id, {"pending": {}, "status": None})
    current = {c["request_id"]: c for c in run_clarify.pending_clarifications(st)}
    status = str(st.get("status") or "")
    control = w.get("control") or ""
    now = time.time()

    for rid, clar in current.items():
        if rid in seen["pending"]:
            continue
        origin = _origin(settings, profile, session_id, run_id)
        clarify_events.emit(box=box, name=clarify_events.REQUESTED, profile=profile, run_id=run_id,
                            session_id=session_id, clarify=clar, origin=origin)
        seen["pending"][rid] = {"watch": clar, "origin": origin,
                                # the prompt as it was reported (its native deadline, when it has one)
                                "raw": {"deadline_at": clar.get("deadline_at")}}

    for rid in [r for r in seen["pending"] if r not in current]:
        prior = seen["pending"].pop(rid)
        if prior.get("emitted_by_answer"):
            continue
        name = _terminal_name(status=status, control=control, prior_watch=prior.get("raw") or {}, now=now)
        if name is None:
            continue
        clarify_events.emit(box=box, name=name, profile=profile, run_id=run_id, session_id=session_id,
                            clarify={"request_id": rid, **({"execution_generation":
                                                            prior["watch"].get("execution_generation")}
                                                           if prior.get("watch") else {})},
                            origin=prior.get("origin") or {"status": "unverified", "profile": profile,
                                                           "chain": []})
    seen["status"] = status


def _terminal_name(*, status: str, control: str, prior_watch: dict, now: float) -> str | None:
    """Which terminal event a prompt that left the pending set produced.

    ``None`` means "not decided yet": the run status could not be read this tick, or nobody said what
    happened — better no event than a wrong one. ``prior_watch`` is the native prompt entry as the run
    reported it (its ``deadline_at`` is the native deadline, when it has one).
    """
    deadline = prior_watch.get("deadline_at")
    expired = isinstance(deadline, (int, float)) and deadline <= now
    if status in ("completed", "failed", "interrupted", "cancelled"):
        return clarify_events.EXPIRED if expired else clarify_events.CANCELLED
    if control:                        # our own stop/cancel/steer left the turn: the question went with it
        return clarify_events.EXPIRED if expired else clarify_events.CANCELLED
    if status == "waiting_for_approval":
        return clarify_events.CANCELLED   # the turn now asks something else; this question is gone
    if expired:
        return clarify_events.EXPIRED
    return clarify_events.ANSWERED     # the native side answered it: the run went back to work/timeout


def _origin(settings, profile: str, session_id: str, run_id: str) -> dict:
    from .run_session import _db_path
    from . import clarify_origin

    try:
        path = str(_db_path(settings, profile))
    except ValueError as exc:
        return {"status": clarify_origin.UNVERIFIED, "profile": profile, "chain": [], "depth": 0, "detail": str(exc)}
    return clarify_origin.origin_chain(db_path=path, profile=profile, session_id=session_id, run_id=run_id,
                                       leaf_run_id=run_id)
