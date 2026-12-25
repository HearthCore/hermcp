"""Run-to-session provenance (hermcp #177, S6b): the ONE place a run is tied to its native session.

S6a made the native lineage reader available. This module turns one gateway fact into one durable ledger fact:

* the gateway status of an admitted run reports the session the turn actually ran in
  (``GET /v1/runs/{id}`` -> ``session_id``; the native gateway mints ``run_id`` for a fresh conversation and
  echoes the resolved live tip for a continuation, ``api_server_runs.py``);
* the ledger member of a workstream is the run, bound at admission with the session id the CALLER named
  (``ws_nodes``, ``kind='run'``).

Between the two sits either the same id, a proven compression continuation of it, or nothing. Only
:func:`adapters.session_lineage.resolve_association` may decide that, against the profile's own state.db. This
module never guesses from titles, timestamps or session lists, and it writes nothing when the store does not
prove the relation.

Two write paths, same rule, both idempotent:

* :func:`observe` -- after an admission (fresh send or replay), with the session id the ledger already recorded;
* :func:`reconcile` -- the run watcher's tick, once per profile ``tick``: an already bound member with no
  recorded session, when the caller named none at admission (the common "new chat" case). A restart simply
  retries the same answer; the first proven value stays.

No event, no membership, no hook, no tool: delivery and delegate membership remain later slices
(S6c-S6e in ``docs/session-lineage-s6.md``).
"""

from __future__ import annotations

import logging
from typing import Any

from . import session_lineage as SL
from .common import profile_home
from .served import served_info

log = logging.getLogger("hermcp.events")

# A run the gateway answered for, but whose session this profile's store does not contain. Nothing is written.
UNVERIFIABLE = "unverifiable"


def _db_path(profile: str):
    return profile_home(profile) / "state.db"


def _record(box, ws_id: str, key_id: str, run_id: str, session_id: str, member_scope: str, profile: str,
            member_session: str | None) -> dict[str, Any]:
    """Run the association for one run and record it when proven. Never raises for a ledger/store problem.

    ``member_scope`` is the ledger scope of the member row (the profile for a run member), NOT the admission-time
    session scope: the member is looked up by (kind='run', scope=<profile>, ref=<run_id>).
    """
    base = {"run_id": run_id, "session_id": session_id}
    try:
        if member_session:
            # The caller named a session: only the store may say the run's session is that conversation.
            res = SL.resolve_association(_db_path(profile), session_id, member_session)
            if res.status != SL.ASSOC_OK:
                return {**base, "bound": False, "status": res.status, "detail": res.detail}
            # ``segments`` is oldest first: the run's session equal to the named one is the plain case; when
            # the run's id comes AFTER it in the proven chain, the run wrote a rotated continuation.
            scope = "continued" if session_id == member_session else "continued_beyond"
        else:
            # Nothing was named at admission: the member's native conversation IS the gateway's answer.
            # Existence in this profile's store is what makes that answer more than a string.
            res = SL.resolve(_db_path(profile), session_id)
            if res.status != SL.OK:
                return {**base, "bound": False, "status": res.status, "detail": res.detail}
            scope = "new"
        out = box.ws_bind_session(ws_id, key_id, run_id, session_id, scope=profile, session_scope=scope,
                                  continue_from=member_session if scope == "continued_beyond" else None)
        return {**base, "bound": True, "new": out["new"], "session_scope": scope}
    except Exception as exc:  # noqa: BLE001 - a provenance write must never break an admission or the tick
        log.debug("session association failed for run %s", run_id, exc_info=True)
        return {**base, "bound": False, "status": UNVERIFIABLE, "detail": f"ledger error ({type(exc).__name__})"}


def observe(box, ws_id: str, key_id: str, *, run_id: str, session_id: str | None, profile: str,
            member_scope: str, member_session: str | None) -> dict[str, Any] | None:
    """Admission-time path: the gateway named the run's session; tie it to the member if the store proves it.

    ``member_session`` is the exact id bound at admission (None for a new conversation). Returns the bounded
    outcome, or None when the gateway reported no session id at all (nothing to record yet — reconcile covers it).
    """
    if not session_id or not isinstance(session_id, str):
        return None
    return _record(box, ws_id, key_id, run_id, session_id, member_scope, profile, member_session)


def reconcile(box, settings, fetch) -> int:
    """One bounded pass over every served profile: record the missing session of already admitted runs.

    ``fetch(profile, run_id) -> (code, body)`` is the run watcher's gateway reader. Only runs the ledger already
    lists as members of a workstream are touched, and each profile is read through its own state.db. Returns how
    many records changed.
    """
    changed = 0
    for profile in _profiles(settings):
        try:
            pending = box.ws_unbound_session_runs(profile)
        except Exception:  # noqa: BLE001 - the tick must never die on a ledger read
            log.debug("session reconciliation query failed", exc_info=True)
            continue
        for row in pending:
            run_id = row["ref"]
            code, body = fetch(profile, run_id)
            if code != 200 or not isinstance(body, dict):
                continue                                 # unknown yet: the next tick asks again
            sid = body.get("session_id")
            if not isinstance(sid, str) or not sid:
                continue
            out = _record(box, row["workstream_id"], row["owner_key_id"], run_id, sid,
                          row["scope"], profile, row.get("session_id"))
            if out.get("bound") and out.get("new"):
                changed += 1
    return changed


def _profiles(settings) -> list[str]:
    """The served profiles whose members this ledger may hold — read once per pass, deduplicated, ordered."""
    try:
        info = served_info(getattr(settings, "hermes_home", None))
        if info.get("status") != "known":
            return []
        return sorted({str(p) for p in info.get("served") or [] if str(p).strip()})
    except Exception:  # noqa: BLE001 - no roster: nothing to reconcile, never a guessed profile
        log.debug("served roster unreadable; session reconciliation skipped", exc_info=True)
        return []
