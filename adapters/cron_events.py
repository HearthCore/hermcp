"""Cron run settled events (#143): ``hermes.cron.run.settled`` for one exact profile + job.

Hermes exposes no cron hook a plugin can use, so the source is the existing execution ledger
``<profile>/cron/executions.db``, opened read-only (``mode=ro``). Every attempt is one row whose id is
the immutable run id. The Run Watcher tick drives :func:`ingest`, which walks each profile's terminal
rows and appends one typed event per execution through the shared ``Inbox.append_typed_event``, in the
same transaction that records the execution as seen. Fan-out, signing, retry, expiry and revocation are
the shared outbox's, exactly as for the Kanban and approval slices.

Rules:

* One event per execution, identified by ``(profile, run_id)``. A retry, a restart or a second tick
  appends nothing twice: the seen-set is persisted in the ledger and the event identity is stable.
* No backlog replay: the first observation of a profile records a baseline; executions that finished
  before it are never emitted. The window also stops at 30 days, so a pruned ledger row is not
  re-emitted later.
* Terminal means a final state Hermes writes: ``completed``, ``failed``, ``cancelled``, ``missed`` and
  ``unknown`` (the scheduler's recovered-orphan state, which it also stamps with ``finished_at``).
  ``claimed`` and ``running`` never emit.
* Payload is metadata only: identifiers, status, timestamps, duration, delivery outcome and the cron
  session id when the session row exists. No output text, prompt, error text or secrets. The exit code
  is not in the ledger, so it is not emitted.
* Saved output is not part of the event. Output stays with the existing heuristic lookup
  (``cron_run_output``), labelled ``heuristic``, ``ambiguous`` or ``none``.

``HERMCP_CRON_EVENTS=0`` disables the ingestion.
"""
from __future__ import annotations

import logging
import math
import os
import re
import sqlite3
import sys
import time
from typing import Any

log = logging.getLogger("hermcp.cron_events")

RUN_SETTLED = "hermes.cron.run.settled"
KIND = "cron_job"
KEYS = frozenset({"profile", "job_id"})
TERMINAL = ("completed", "failed", "cancelled", "missed", "unknown")
ENV_SWITCH = "HERMCP_CRON_EVENTS"
# Newest terminal executions read per profile per tick (the Hermes ledger keeps 1000 terminal rows).
BATCH = 1000
# Runs finished longer ago than this are never emitted; their seen-markers are dropped.
WINDOW_S = 30 * 86400
MAX_TEXT = 256
TEXT_FIELDS = ("job_id", "run_id", "profile", "status", "started_at", "finished_at", "delivery_outcome", "session_id")
NUMBER_FIELDS = ("duration_s",)
REQUIRED = frozenset({"job_id", "run_id", "profile", "status"})
_IDENT = re.compile(r"[A-Za-z0-9_-]{1,256}")
_CREATE = (
    "CREATE TABLE IF NOT EXISTS cron_ingest_profile (profile TEXT PRIMARY KEY, baseline REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS cron_ingest_seen (profile TEXT NOT NULL, run_id TEXT NOT NULL, "
    "finished REAL NOT NULL, PRIMARY KEY (profile, run_id))",
)


def enabled() -> bool:
    value = os.environ.get(ENV_SWITCH)
    if value is None:
        return True
    return value.strip().lower() not in ("0", "false", "no", "off")


def _shared():
    """The shared primitives module, looked up at call time (see approval_events._shared)."""
    return sys.modules[f"{__package__}.mcp_events"]


def _ident(value: Any) -> str | None:
    return value if isinstance(value, str) and _IDENT.fullmatch(value) else None


def holds(scopes, toolset: str) -> bool:
    """Does the key hold this toolset? Same rule as :func:`hermcp.toolsets.holds`, without the import.

    This module is imported by the shared events module during its own load, so it keeps to the
    standard library and looks the helper up lazily instead of importing hermcp's scope module.
    """
    try:
        from ..toolsets import holds as _holds

        return _holds(scopes, toolset)
    except Exception:  # noqa: BLE001 - an unreadable scope grants nothing
        return False


# -- payload and validation ------------------------------------------------------------------------
def validate_payload(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    if not REQUIRED <= set(payload) or not set(payload) <= REQUIRED | set(TEXT_FIELDS + NUMBER_FIELDS):
        return False
    if payload["status"] not in TERMINAL:
        return False
    for key in TEXT_FIELDS:
        if key in payload and not (isinstance(payload[key], str) and 0 < len(payload[key]) <= MAX_TEXT):
            return False
    for key in NUMBER_FIELDS:
        if key in payload and not (type(payload[key]) in (int, float) and math.isfinite(payload[key])
                                   and payload[key] >= 0):
            return False
    return all(_ident(payload[k]) for k in ("job_id", "run_id", "profile"))


def validate_selector(keys: Any) -> bool:
    return isinstance(keys, dict) and set(keys) == KEYS and all(_ident(keys[k]) for k in KEYS)


def authorize_subscribe(inbox, record, keys, event_types, now) -> bool:
    """Subscribe-time: the key must hold `cron` and be allowed to read the selector's profile right now."""
    if not holds(record.scopes, "cron"):
        return False
    if not validate_selector(keys) or not event_types or set(event_types) != {RUN_SETTLED}:
        return False
    return record.scopes.profile_allowed(keys["profile"])


def authorize_delivery(inbox, record, keys, event_name, payload, now) -> bool:
    """Delivery-time recheck under the admission lock: local reads only, no writes, no network."""
    if not holds(record.scopes, "cron"):
        return False
    if event_name != RUN_SETTLED or not validate_payload(payload):
        return False
    if payload["profile"] != keys.get("profile") or payload["job_id"] != keys.get("job_id"):
        return False
    return record.scopes.profile_allowed(payload["profile"])


def _schema() -> dict:
    text = {"type": "string", "minLength": 1, "maxLength": MAX_TEXT}
    return {
        "description": ("A cron execution of one job reached a terminal state (completed, failed, cancelled, "
                        "missed or unknown). Metadata only; saved output is not part of the event."),
        "inputSchema": {"type": "object",
                        "properties": {"profile": text, "job_id": text},
                        "required": ["profile", "job_id"], "additionalProperties": False},
        "payloadSchema": {"type": "object", "properties": {
            **{k: text for k in TEXT_FIELDS},
            "status": {"type": "string", "enum": list(TERMINAL)},
            "duration_s": {"type": "number", "minimum": 0},
        }, "required": sorted(REQUIRED), "additionalProperties": False},
    }


def events() -> dict:
    return {RUN_SETTLED: _shared().EventDefinition(_schema(), validate_payload)}


def registrations() -> dict[str, Any]:
    """The ``SELECTORS`` entry this slice owns; the shared module installs it at its import end."""
    shared = _shared()
    return {KIND: shared.SelectorDefinition(KEYS, validate_selector, authorize_subscribe,
                                            authorize_delivery, events())}


# -- ingestion -------------------------------------------------------------------------------------
def _ensure_tables(box) -> None:
    with box._session() as db:
        for statement in _CREATE:
            db.execute(statement)


def _payload(job_id: str, run_id: str, profile: str, row, parse, session: str | None) -> dict[str, Any]:
    """Metadata only. A missing timestamp is omitted, never invented."""
    claimed = row["claimed_at"]
    started = row["started_at"] or claimed
    finished = row["finished_at"] or claimed
    payload: dict[str, Any] = {"job_id": job_id, "run_id": run_id, "profile": profile,
                               "status": str(row["status"] or "")}
    if started:
        payload["started_at"] = str(started)
    if finished:
        payload["finished_at"] = str(finished)
    start_s, end_s = parse(started), parse(finished)
    if start_s is not None and end_s is not None and end_s >= start_s:
        payload["duration_s"] = round(end_s - start_s, 3)
    outcome = row["delivery_outcome"]
    if isinstance(outcome, str) and outcome:
        payload["delivery_outcome"] = outcome[:MAX_TEXT]
    if session:
        payload["session_id"] = session
    return payload


def _fresh_rows(db, profile: str, rows, parse, now: float):
    """(row, finished) for every terminal row not yet seen and inside the window, oldest first."""
    base = db.execute("SELECT baseline FROM cron_ingest_profile WHERE profile=?", (profile,)).fetchone()
    floor = max(float(base[0]), now - WINDOW_S)
    out = []
    for row in reversed(rows):
        finished = parse(row["finished_at"] or row["claimed_at"])
        if finished is None or finished < floor:
            continue
        if db.execute("SELECT 1 FROM cron_ingest_seen WHERE profile=? AND run_id=?",
                      (profile, str(row["id"]))).fetchone():
            continue
        out.append((row, finished))
    return out


def _append_rows(box, db, profile: str, home, rows, parse, now: float, context_snapshots=None) -> int:
    """Append the fresh rows of one profile. Runs inside the caller's write transaction."""
    from . import cron_ledger

    if db.execute("SELECT 1 FROM cron_ingest_profile WHERE profile=?", (profile,)).fetchone() is None:
        db.execute("INSERT INTO cron_ingest_profile(profile, baseline) VALUES(?,?)", (profile, now))
    db.execute("DELETE FROM cron_ingest_seen WHERE profile=? AND finished<?", (profile, now - WINDOW_S))
    fresh = _fresh_rows(db, profile, rows, parse, now)
    if not fresh:
        return 0
    try:
        sessions = cron_ledger.session_map(home, [(str(r["job_id"]), str(r["id"])) for r, _ in fresh])
    except Exception:  # noqa: BLE001 - a missing session is omitted, never invented
        log.debug("cron events: session lookup failed for profile %s", profile, exc_info=True)
        sessions = {}
    emitted = 0
    for row, finished in fresh:
        run_id, job_id = str(row["id"]), str(row["job_id"])
        # Seen first: an unaddressable or invalid row is stepped over once, never retried forever.
        db.execute("INSERT INTO cron_ingest_seen(profile, run_id, finished) VALUES(?,?,?)",
                   (profile, run_id, finished))
        if not (_ident(profile) and _ident(job_id) and _ident(run_id)):
            log.warning("cron events: execution %s of profile %s has an unaddressable id; not emitted",
                        run_id, profile)
            continue
        payload = _payload(job_id, run_id, profile, row, parse, sessions.get((job_id, run_id)))
        if not validate_payload(payload):
            log.warning("cron events: execution %s not emitted: invalid payload", run_id)
            continue
        box.append_typed_event(name=RUN_SETTLED, identity=f"{profile}:{run_id}", observed_at=finished,
                               selectors={KIND: {"profile": profile, "job_id": job_id}},
                               payload=payload, db=db, context_snapshot=(context_snapshots or {}).get(run_id))
        emitted += 1
    return emitted


def ingest_profile(box, profile: str, home, now: float, *, context_capture=None) -> int:
    """One bounded pass over one profile's terminal executions. Returns how many events were appended."""
    from . import cron_ledger

    db_path = home / "cron" / "executions.db"
    if not db_path.is_file():
        return 0
    try:
        con = cron_ledger._connect(db_path)
    except sqlite3.Error:
        log.debug("cron events: executions.db unavailable for profile %s", profile, exc_info=True)
        return 0
    try:
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT id, job_id, status, claimed_at, started_at, finished_at, delivery_outcome FROM executions "
            f"WHERE status IN ({','.join('?' for _ in TERMINAL)}) ORDER BY rowid DESC LIMIT ?",
            (*TERMINAL, BATCH)).fetchall()
    except sqlite3.Error:
        log.debug("cron events: executions.db read failed for profile %s", profile, exc_info=True)
        return 0
    finally:
        con.close()
    tz = cron_ledger._profile_tz(home)

    def parse(value):
        return cron_ledger._parse_ts(value, tz)

    snapshots = {}
    if context_capture is not None and context_capture.remaining > 0:
        # Sample outside the Ledger write lock: the capture checks current key scopes (key->Ledger lock
        # order must never be reversed). The writer rechecks baseline/dedupe and exact session payload.
        try:
            with box._session() as db:
                base = db.execute("SELECT 1 FROM cron_ingest_profile WHERE profile=?", (profile,)).fetchone()
                fresh = _fresh_rows(db, profile, rows, parse, now)[-context_capture.checks:] if base and context_capture.checks else []
            sessions = cron_ledger.session_map(home, [(str(r["job_id"]), str(r["id"])) for r, _ in fresh])
            for row, finished in fresh:
                if context_capture.remaining <= 0 or context_capture.checks <= 0:
                    break
                run_id, job_id = str(row["id"]), str(row["job_id"])
                sid = sessions.get((job_id, run_id))
                if not sid or row["status"] not in ("completed", "failed", "cancelled"):
                    continue
                payload = _payload(job_id, run_id, profile, row, parse, sid)
                if validate_payload(payload):
                    if snapshot := context_capture.cron(profile, home, payload):
                        snapshots[run_id] = snapshot
        except Exception:  # noqa: BLE001 - optional enrichment must never suppress source events
            log.debug("cron context snapshot unavailable")

    with box._session() as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            emitted = _append_rows(box, db, profile, home, rows, parse, now, snapshots)
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
    return emitted


def ingest(box, now: float | None = None, *, context_capture=None) -> int:
    """One bounded pass over every profile; called from the existing Run Watcher tick."""
    if not enabled():
        return 0
    from .common import list_profile_names, profile_home

    now = time.time() if now is None else now
    _ensure_tables(box)
    total = 0
    for profile in list_profile_names():
        try:
            home = profile_home(profile)
        except Exception:  # noqa: BLE001 - an ignored or vanished profile is simply not read
            continue
        try:
            total += ingest_profile(box, profile, home, now, context_capture=context_capture)
        except sqlite3.Error:
            log.warning("cron events: profile %s not ingested this tick", profile, exc_info=True)
    return total
