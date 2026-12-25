"""Run-to-session provenance (hermcp #177, S6b): the ONE place a run is tied to its native session.

S6a provides the native lineage reader. S6b persists an exact admitted run's native target:

* Hermes GET /v1/runs/{id} reports the resolved session of its exact run. Native admission does
  not imply actual execution or completion.
* The Ledger stores the original requested session and scope in the reservation before POST, and
  verifies membership, ownership, profile and expiry again at proof time.

Only an equal native row or a unique forward compression chain is accepted. The initial fresh
session is the native run id. No titles, timestamps, shared-session membership or heuristics.
Normal admission/status observation and bounded reconciliation share the same rule.

No event, no membership, no hook, no tool: delivery and delegate membership remain later slices
(S6c-S6e in ``docs/session-lineage-s6.md``).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from . import session_lineage as SL
from .served import served_info

log = logging.getLogger("hermcp.events")

# A run the gateway answered for, but whose session this profile's store does not contain. Nothing is written.
UNVERIFIABLE = "unverifiable"


def _db_path(settings, profile: str) -> Path:
    """Never use the surrounding process HERMES_HOME for an explicitly configured server."""
    if not settings.hermes_home:
        raise ValueError("no configured Hermes home")
    home = Path(settings.hermes_home).expanduser()
    if profile == "default":
        return home / "state.db"
    if (not profile or profile.startswith(".") or Path(profile).name != profile
            or profile in settings.profiles_ignore):
        raise ValueError("invalid or ignored profile")
    return home / "profiles" / profile / "state.db"


def _record(box, settings, ws_id: str, key_id: str, run_id: str, session_id: str, profile: str) -> dict[str, Any]:
    """Record the exact original admission's proven native association; never trust retry input."""
    base = {"run_id": run_id, "session_id": session_id}
    try:
        admission = box.ws_session_admission(profile, run_id)
        if (not admission or admission["workstream_id"] != ws_id or admission["owner_key_id"] != key_id):
            return {**base, "bound": False, "status": UNVERIFIABLE, "detail": "no exact admission"}
        db_path = _db_path(settings, profile)
        member_session = admission["requested_session_id"]
        prior = admission["session_id"] if admission["session_proof"] else None
        if member_session:
            # The caller named a session: only the store may say the run's session is that conversation.
            res = SL.resolve_association(db_path, session_id, member_session)
            if res.status != SL.ASSOC_OK:
                return {**base, "bound": False, "status": res.status, "detail": res.detail}
            if res.segments[0] != member_session:
                return {**base, "bound": False, "status": UNVERIFIABLE, "detail": "not a forward continuation"}
            # ``segments`` is oldest first: the run's session equal to the named one is the plain case; when
            # the run's id comes AFTER it in the proven chain, the run wrote a rotated continuation.
            scope = admission["request_scope"] if session_id == member_session else "continued_beyond"
        else:
            # Nothing was named at admission: the member's native conversation IS the gateway's answer.
            # Existence in this profile's store is what makes that answer more than a string.
            res = SL.resolve_association(db_path, session_id, run_id)
            if res.status != SL.ASSOC_OK:
                return {**base, "bound": False, "status": res.status, "detail": res.detail}
            if res.segments[0] != run_id:
                return {**base, "bound": False, "status": UNVERIFIABLE, "detail": "not a proven fresh-run lineage"}
            scope = "new" if session_id == run_id else "continued_beyond"
        if prior and prior != session_id:
            forward = SL.resolve_association(db_path, session_id, prior)
            if forward.status != SL.ASSOC_OK or forward.segments[0] != prior:
                return {**base, "bound": False, "status": UNVERIFIABLE, "detail": "not a proven forward continuation"}
        out = box.ws_bind_session(ws_id, key_id, run_id, session_id, scope=profile, session_scope=scope,
                                  continue_from=prior)
        return {**base, "bound": True, "new": out["new"], "session_scope": scope}
    except Exception as exc:  # noqa: BLE001 - a provenance write must never break an admission or the tick
        log.debug("session association failed for run %s", run_id, exc_info=True)
        return {**base, "bound": False, "status": UNVERIFIABLE, "detail": f"ledger error ({type(exc).__name__})"}


def observe(box, settings, ws_id: str, key_id: str, *, run_id: str, session_id: str | None, profile: str) -> dict[str, Any] | None:
    """Optional session field on a gateway acceptance; the persisted reservation remains authoritative."""
    if not session_id or not isinstance(session_id, str):
        return None
    return _record(box, settings, ws_id, key_id, run_id, session_id, profile)


def observe_status(box, settings, profile: str, run_id: str, status: dict) -> dict[str, Any] | None:
    """Only native exact run status can prove the gateway's session identity."""
    if status.get("run_id") != run_id:
        return None
    sid = status.get("session_id")
    if not isinstance(sid, str) or not sid:
        return None
    admission = box.ws_session_admission(profile, run_id)
    if not admission:
        return None
    return _record(box, settings, admission["workstream_id"], admission["owner_key_id"], run_id, sid, profile)


def reconcile(box, settings, fetch, *, now: float | None = None, limit: int = 5) -> int:
    """One bounded pass over every served profile: record the missing session of already admitted runs.

    ``fetch(profile, run_id) -> (code, body)`` is the run watcher's gateway reader. Only runs the ledger already
    lists as members of a workstream are touched, and each profile is read through its own state.db. Returns how
    many records changed.
    """
    changed = 0
    remaining = limit
    for profile in _profiles(settings):
        try:
            pending = box.ws_unbound_session_runs(profile, limit=remaining, now=now)
        except Exception:  # noqa: BLE001 - the tick must never die on a ledger read
            log.debug("session reconciliation query failed", exc_info=True)
            continue
        for row in pending:
            if remaining <= 0:
                return changed
            run_id = row["ref"]
            remaining -= 1
            if now is not None:
                box.ws_defer_session_probe(profile, run_id, now + 30.0)
            try:
                code, body = fetch(profile, run_id)
            except Exception:  # noqa: BLE001
                continue
            if code is None or code >= 500:
                return changed
            if code != 200 or not isinstance(body, dict) or body.get("run_id") != run_id:
                continue                                 # unknown yet: the next tick asks again
            sid = body.get("session_id")
            if not isinstance(sid, str) or not sid:
                continue
            out = observe_status(box, settings, profile, run_id, body)
            if out and out.get("bound") and out.get("new"):
                changed += 1
    return changed


def _profiles(settings) -> list[str]:
    """The served profiles whose members this ledger may hold — read once per pass, deduplicated, ordered."""
    try:
        if not settings.hermes_home:
            return []
        info = served_info(Path(settings.hermes_home))
        if info.get("status") != "known":
            return []
        return sorted({str(p) for p in info.get("served") or [] if str(p).strip() and p not in settings.profiles_ignore})
    except Exception:  # noqa: BLE001 - no roster: nothing to reconcile, never a guessed profile
        log.debug("served roster unreadable; session reconciliation skipped", exc_info=True)
        return []
