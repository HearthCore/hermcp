"""Workstream updated events (#172, S4): one narrow, opt-in event per member transition.

A workstream (hermcp #169) is an explicit root one key owns; its members are the exact objects the
caller bound at admission time (``ws_nodes``). This slice publishes ONE typed event name,
``hermes.workstream.updated``, under ONE exact selector kind (``workstream`` with the single key
``workstream_id``). A subscriber subscribes once to a workstream and hears about its **direct members**
and verified native Kanban descendants (S5):

* a run of the workstream reaching a terminal state (the watcher rows ``run_finished``,
  ``run_failed``, ``run_cancelled``, ``run_interrupted``, ``run_lost``);
* a Kanban card of the workstream changing status or gaining a comment
  (``kanban_events.STATUS_CHANGED`` / ``COMMENT_ADDED``), when ``(board, card_id)`` is a member;
* the run-bound approval states ``requested``, ``decided``, ``cancelled`` and ``expired`` of a run
  that is a member, when the approval carries that run in its own ``run_id``.

* a delegated worker failing or waiting for an approval (#273, ``member_kind=worker``). Its anchor is a
  member run that opened its native session (no session was named at admission) or the member card whose
  dispatched worker process runs the delegation; kinship below the anchor is the profile's proven
  delegate chain (:func:`session_lineage.delegate_chain`).

Nothing else: no session-wide attribution, no title/time inference, no backfill of an event that
was never observed. Late inherited membership replays a bounded retained card-event backlog.

Projection happens with the source transition, in the transaction that wrote the source row. The two
call sites are :func:`project_run_terminal` (the watcher's terminal row, called by
``Inbox.push_system`` / ``Inbox.settle_watches``) and :func:`project_typed` (every typed event, called
by ``Inbox.append_typed_event``). Both append through that same
:meth:`hermcp.adapters.inbox_store.Inbox.append_typed_event`, so a workstream event exists exactly
when its source row does, and fan-out, signing, retry, expiry and revocation are the shared outbox's,
exactly as for the Kanban, approval, cron and session slices.

Payloads carry identifiers, one fixed state string and a timestamp; the identities are there so the
delivery-time re-authorization can re-check the source policy of the member's own kind. No title, no
comment body, no approval action/rationale/command, no run output.

``Inbox.upsert_subscription`` hands a brand-new workstream subscription its bounded backlog
(:func:`enqueue_catchup`) in the same transaction as the subscription itself.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("hermcp.events")

UPDATED = "hermes.workstream.updated"
KIND = "workstream"
KEYS = frozenset({"workstream_id"})
MAX_TEXT = 256
# How many already-retained events of the exact workstream a new subscription is given, once.
CATCHUP = 200
MEMBER_KINDS = ("run", "card", "approval", "worker")
# The ws_nodes member kind that carries each member kind: an approval is bound to its run.
NODE_KIND = {"run": "run", "card": "card", "approval": "run", "worker": "run"}
# The fixed state vocabulary, per member kind. Never free text, never gateway text.
STATES = {
    "run": ("completed", "failed", "cancelled", "interrupted", "lost"),
    "card": ("status_changed", "comment_added"),
    "approval": ("requested", "decided", "cancelled", "expired"),
    "worker": ("failed", "approval_requested"),
}
# ``subagent_stop`` statuses that mean the worker did not do its job. A deliberate stop is not an error.
WORKER_ERRORS = ("failed", "error", "timeout", "blocked")
# The watcher's own terminal kinds (inbox_store.TERMINAL_KINDS) -> the state they describe.
RUN_STATE = {"run_finished": "completed", "run_failed": "failed", "run_cancelled": "cancelled",
             "run_interrupted": "interrupted", "run_lost": "lost"}

BASE = frozenset({"workstream_id", "member_kind", "status", "timestamp"})
# The source scope fields each member kind needs for the delivery-time re-authorization of its own
# kind's policy (run: the profile and the run; card: the canonical board and the card; approval: the
# run it is bound to, and its id when that is a stable identifier).
SCOPE_KEYS = {"run": frozenset({"profile", "run_id"}),
              "card": frozenset({"board", "card_id"}),
              "approval": frozenset({"profile", "run_id"}),
              "worker": frozenset({"profile", "session_id"})}
# A delegated worker hangs below exactly one member: a run, or a Kanban card.
WORKER_ANCHORS = (frozenset({"run_id"}), frozenset({"board", "card_id"}))
OPTIONAL_KEYS = {"approval": frozenset({"approval_id"}), "worker": frozenset({"approval_id"})}

# Same id rules as the sources: inbox_store.WS_ID_PATTERN for the workstream, the ledger's
# identifier alphabet for the member's own ids (which may carry '.', ':' and '@').
_WS_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{2,63}")
_IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,255}")
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z")


def _shared():
    """The shared primitives module, looked up at call time (see approval_events._shared)."""
    return sys.modules[f"{__package__}.mcp_events"]


def _ident(value: Any) -> bool:
    return isinstance(value, str) and _IDENT.fullmatch(value) is not None


def _ws_id(value: Any) -> bool:
    return isinstance(value, str) and _WS_ID.fullmatch(value) is not None


def _utc(observed_at: float) -> str:
    return datetime.fromtimestamp(observed_at, timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _epoch(ts: Any, fallback: float) -> float:
    """The source row's own observation time, or the given fallback when it cannot be read."""
    try:
        return datetime.strptime(str(ts), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return fallback


# -- payload validation ---------------------------------------------------------------------------
def validate_payload(payload: Any) -> bool:
    """Exact keys and a state from the member kind's own fixed enum; nothing else gets through."""
    if not isinstance(payload, dict):
        return False
    member_kind, status = payload.get("member_kind"), payload.get("status")
    if member_kind not in MEMBER_KINDS or not isinstance(status, str) or status not in STATES[member_kind]:
        return False
    required = BASE | SCOPE_KEYS[member_kind]
    if member_kind == "worker":
        anchors = [a for a in WORKER_ANCHORS if a & set(payload)]
        if len(anchors) != 1:
            return False
        required |= anchors[0]
    if not required <= set(payload) <= required | OPTIONAL_KEYS.get(member_kind, frozenset()):
        return False
    if not _ws_id(payload["workstream_id"]):
        return False
    if not _ident(payload["timestamp"]) or not _ISO.fullmatch(payload["timestamp"]):
        return False
    # Optional keys (the approval's id) are identifiers too when they are present.
    ident_keys = (required | OPTIONAL_KEYS.get(member_kind, frozenset())) - {"member_kind", "status", "timestamp"}
    return all(_ident(payload[k]) for k in ident_keys if k in payload)


def validate_selector(keys: Any) -> bool:
    """One exact workstream id, nothing else."""
    return isinstance(keys, dict) and set(keys) == KEYS and _ws_id(keys["workstream_id"])


# -- authorization ----------------------------------------------------------------------------------
def _workstream(inbox, ws_id: str):
    with inbox._session() as db:
        return db.execute("SELECT owner_key_id, expires_at FROM workstreams WHERE id=?", (ws_id,)).fetchone()


def _member(inbox, node_kind: str, scope: Any, ref: Any):
    if not isinstance(scope, str) or not isinstance(ref, str):
        return None
    with inbox._session() as db:
        return db.execute("SELECT workstream_id, owner_key_id FROM ws_nodes WHERE kind=? AND scope=? AND ref=?",
                          (node_kind, scope, ref)).fetchone()


def _node_kind(member_kind: str, fields: dict) -> str:
    return "card" if member_kind == "worker" and "card_id" in fields else NODE_KIND[member_kind]


def _scope_ref(member_kind: str, fields: dict) -> tuple[Any, Any]:
    """The ``ws_nodes`` (scope, ref) of one visible member: a run by profile, a card by its board."""
    if _node_kind(member_kind, fields) == "card":
        return fields.get("board"), fields.get("card_id")
    return fields.get("profile"), fields.get("run_id")


def authorize_subscribe(inbox, record, keys, event_types, now) -> bool:
    """Only the workstream's own owner key may subscribe, in the same refusal shape ``_ws_check`` uses.

    Both "another key owns it" and "it expired" answer False with no detail: a subscription may not
    become an existence oracle for somebody else's workstream.
    """
    if not validate_selector(keys) or not event_types or set(event_types) != {UPDATED}:
        return False
    row = _workstream(inbox, keys["workstream_id"])
    return row is not None and row["owner_key_id"] == record.id and row["expires_at"] >= now


def authorize_delivery(inbox, record, keys, event_name, payload, now) -> bool:
    """Delivery-time recheck under the admission lock: local reads only, no writes, no network.

    Ownership, expiry and the membership row are re-read from the ledger (never cached), and the
    source policy of the event's own member kind is re-checked against the key's **current** scopes,
    so a revoked key, an expired workstream or a narrowed scope ends delivery by itself.
    """
    if event_name != UPDATED or not validate_payload(payload) or not validate_selector(keys):
        return False
    if payload["workstream_id"] != keys["workstream_id"]:
        return False
    row = _workstream(inbox, keys["workstream_id"])
    if row is None or row["owner_key_id"] != record.id or row["expires_at"] < now:
        return False
    member_kind = payload["member_kind"]
    node = _member(inbox, _node_kind(member_kind, payload), *_scope_ref(member_kind, payload))
    if node is None or node["workstream_id"] != keys["workstream_id"] or node["owner_key_id"] != record.id:
        return False
    if member_kind == "run":
        return _run_allowed(inbox, record, payload, now)
    if member_kind == "card":
        return _card_allowed(record, payload)
    if member_kind == "worker":
        return _worker_allowed(inbox, record, payload, now)
    return _approval_allowed(record, payload)


def _run_allowed(inbox, record, payload, now: float) -> bool:
    """The run selector's own ownership rule: the key owns the profile and still watches the run."""
    profile, run_id = payload["profile"], payload["run_id"]
    if not record.scopes.profile_allowed(profile):
        return False
    watch = inbox.get_watch(run_id)
    if not watch or watch.get("profile") != profile or watch.get("key_id") != record.id:
        return False
    if not watch.get("done") and watch.get("expires_at", 0) > now:
        return True
    # Beyond the watch TTL only the persisted terminal event of the same profile still counts.
    terminal = inbox.terminal_event(run_id)
    return bool(terminal and terminal["profile"] == profile)


def _card_allowed(record, payload) -> bool:
    """The Kanban slice's own rule: the kanban toolset, plus the card's live assignee."""
    from . import kanban_events

    if not _holds(record.scopes, "kanban"):
        return False
    assignee, found = kanban_events.card_assignee(payload["board"], payload["card_id"])
    return found and kanban_events._owns_card(record, assignee)


def _approval_allowed(record, payload) -> bool:
    """The approval slice's own check (approvals scope + profile), reused rather than re-derived."""
    from . import approval_events

    return approval_events._owned(record, payload["profile"], None)


def _worker_allowed(inbox, record, payload, now: float) -> bool:
    """The anchor member's own rule, the native kinship proof read again, and the source's own scope."""
    if payload["status"] == "approval_requested":
        if not _approval_allowed(record, payload):
            return False
    elif not _holds(record.scopes, "sessions"):
        return False
    profile, session_id = payload["profile"], payload["session_id"]
    if "card_id" in payload:
        # Which card the worker process served was proven when the event was filed; it is not stored
        # natively until the card completes. The delegate proof and the card's own rule are re-read.
        chain = _delegates(inbox, profile, session_id)
        return (record.scopes.profile_allowed(profile) and _card_allowed(record, payload)
                and len(chain) > 1 and chain[0].member == session_id)
    if not _run_allowed(inbox, record, payload, now):
        return False
    return worker_anchor(inbox, profile, session_id) == {"run_id": payload["run_id"], "session_id": session_id}


def _delegates(inbox, profile: str, session_id: str) -> list:
    """The session's proven delegate chain in its own profile store, nearest first."""
    from . import context_telemetry, session_lineage

    if inbox.settings is None:
        return []
    path = context_telemetry.session_db_path(inbox.settings, profile)
    return session_lineage.delegate_chain(path, session_id) if path else []


def worker_anchor(inbox, profile: str, session_id: str, db=None,
                  card: tuple[str, str] | None = None) -> dict | None:
    """The payload fields anchoring a delegated worker to a workstream member, or None.

    The nearest delegator that is a member run's own fresh session wins: a fresh native session carries
    the run id, so no session matching or timing is involved. A conversation the run merely continued is
    no anchor, and one that members of two workstreams are bound to is ambiguous. ``card`` is the
    ``(board, card_id)`` the dispatcher gave this very process; it anchors the worker when that card
    is a member.
    """
    chain = _delegates(inbox, profile, session_id)
    if len(chain) < 2:
        return None                       # not a delegated worker
    worker = chain[0].member
    with (inbox._session() if db is None else contextlib.nullcontext(db)) as conn:
        for ancestor in chain[1:]:
            member = inbox.ws_session_admission(profile, ancestor.member, db=conn)
            if (not member or member["session_proof"] != "gateway_state_db"
                    or member["requested_session_id"] is not None):
                continue
            marks = ",".join("?" * len(ancestor.segments))
            owners = conn.execute(f"SELECT COUNT(DISTINCT workstream_id) FROM ws_nodes WHERE kind='run' "  # noqa: S608
                                  f"AND scope=? AND session_id IN ({marks})",
                                  (profile, *ancestor.segments)).fetchone()[0]
            return {"run_id": ancestor.member, "session_id": worker} if owners == 1 else None
        if card and conn.execute("SELECT 1 FROM ws_nodes WHERE kind='card' AND scope=? AND ref=?", card).fetchone():
            return {"board": card[0], "card_id": card[1], "session_id": worker}
    return None


def _worker_card() -> tuple[str, str] | None:
    """``(board, card_id)`` of the Kanban worker this process is, by Hermes' own ownership rule.

    An in-process delegate child runs inside the worker but does not "own" the card, so its own
    delegations are read from the dispatcher's variables. A subprocess a child spawned is excluded.
    """
    try:
        from agent.delegation_context import (  # type: ignore[import-not-found]
            DELEGATED_CHILD_ENV_MARKER, is_delegated_child_context, owned_kanban_task)

        card = owned_kanban_task()
        if not card and is_delegated_child_context() and not os.environ.get(DELEGATED_CHILD_ENV_MARKER):
            card = (os.environ.get("HERMES_KANBAN_TASK") or "").strip()
        board = (os.environ.get("HERMES_KANBAN_BOARD") or "").strip()
        return (board, card) if board and card else None
    except Exception:  # noqa: BLE001 - outside Hermes there is no worker to name
        return None


def _holds(scopes, toolset: str) -> bool:
    """Same rule as :func:`hermcp.toolsets.holds`, resolved lazily like the cron slice does."""
    try:
        from ..toolsets import holds

        return holds(scopes, toolset)
    except Exception:  # noqa: BLE001 - an unreadable scope grants nothing
        return False


# -- schema and registration --------------------------------------------------------------------------
def _schema() -> dict:
    text = {"type": "string", "minLength": 1, "maxLength": MAX_TEXT}
    member_properties = {
        "workstream_id": text, "member_kind": {"type": "string", "enum": list(MEMBER_KINDS)},
        "status": {"type": "string", "enum": [s for kind in MEMBER_KINDS for s in STATES[kind]]},
        "timestamp": text, "profile": text, "run_id": text, "board": text, "card_id": text, "approval_id": text,
        "session_id": text,
    }
    return {
        "description": ("A member of one workstream changed: a run reached a terminal state, a card "
                        "changed status or gained a comment, or a run-bound approval changed state. A delegated "
                        "worker below a run reports only a failure or an approval it waits for. "
                        "Identifiers and a fixed state only; never a title, a comment body, a command or output."),
        "inputSchema": {"type": "object", "properties": {"workstream_id": text},
                        "required": ["workstream_id"], "additionalProperties": False},
        "payloadSchema": {"type": "object", "properties": member_properties,
                          "required": sorted(BASE), "additionalProperties": False},
    }


def events() -> dict:
    return {UPDATED: _shared().EventDefinition(_schema(), validate_payload)}


def registrations() -> dict[str, Any]:
    """The ``SELECTORS`` entry this slice owns; the shared module installs it at its import end."""
    shared = _shared()
    return {KIND: shared.SelectorDefinition(KEYS, validate_selector, authorize_subscribe,
                                            authorize_delivery, events())}


# -- projection at source-transition time ---------------------------------------------------------
def _source_state(name: str) -> tuple[str, str] | None:
    """``(member_kind, state)`` for a typed source event name of this slice's sources, or None."""
    if not isinstance(name, str) or name == UPDATED:
        return None
    from . import approval_events, kanban_events

    if name == kanban_events.STATUS_CHANGED:
        return "card", "status_changed"
    if name == kanban_events.COMMENT_ADDED:
        return "card", "comment_added"
    states = {approval_events.REQUESTED: "requested", approval_events.DECIDED: "decided",
              approval_events.CANCELLED: "cancelled", approval_events.EXPIRED: "expired"}
    return ("approval", states[name]) if name in states else None


def _append(inbox, db, *, member_kind: str, status: str, fields: dict,
            source_id: str, observed_at: float, context_snapshot: dict | None = None) -> str | None:
    """File one workstream event for the member ``(NODE_KIND[member_kind], scope, ref)``, if it has one."""
    # Read in the writer transaction: late lineage reconciliation can have inserted the member
    # in this transaction, and a separate connection would not see it yet.
    node = db.execute("SELECT workstream_id FROM ws_nodes WHERE kind=? AND scope=? AND ref=?",
                      (_node_kind(member_kind, fields), *_scope_ref(member_kind, fields))).fetchone()
    if node is None:
        return None
    ws_id = node["workstream_id"]
    payload = {"workstream_id": ws_id, "member_kind": member_kind, "status": status,
               "timestamp": _utc(observed_at), **fields}
    if not validate_payload(payload):
        log.warning("workstream event %s/%s not emitted: unusable payload", member_kind, status)
        return None
    return inbox.append_typed_event(name=UPDATED, identity=f"{ws_id}/{member_kind}:{source_id}",
                                    observed_at=observed_at, selectors={KIND: {"workstream_id": ws_id}},
                                    payload=payload, db=db, context_snapshot=context_snapshot)


def replay_card_events(inbox, db, *, board: str, card_id: str, ws_id: str) -> None:
    """Project bounded, already-retained source events after an inherited member is bound.

    The workstream start time is the lower bound. Stable source identities make replay idempotent;
    the normal outbox delivery-time authorization still applies. No native history is invented.
    """
    import json

    from . import kanban_events

    workstream = db.execute("SELECT created_at FROM workstreams WHERE id=?", (ws_id,)).fetchone()
    if workstream is None:
        return
    rows = db.execute(
        "SELECT kind,event_identity,event_payload,ts FROM events WHERE origin='mcp_event' "
        "AND kind IN (?,?) AND json_extract(event_payload,'$.board')=? "
        "AND json_extract(event_payload,'$.card_id')=? ORDER BY id DESC LIMIT ?",
        (kanban_events.STATUS_CHANGED, kanban_events.COMMENT_ADDED, board, card_id, CATCHUP),
    ).fetchall()
    for row in reversed(rows):
        try:
            observed_at = datetime.fromisoformat(row["ts"]).timestamp()
            payload = json.loads(row["event_payload"])
        except (TypeError, ValueError):
            continue
        if observed_at < workstream["created_at"] or not row["event_identity"]:
            continue
        project_typed(inbox, db, event_id=row["event_identity"], name=row["kind"],
                      selectors={}, payload=payload, observed_at=observed_at)


def _approval_run(db, payload: dict) -> tuple[str, str] | None:
    """``(profile, run_id)`` of the approval row the event describes, when that run is bindable.

    The approval payload carries no ``run_id`` (an approval opened by the hook has none), so it is
    read from the approval's own ledger row, in the same transaction that just wrote the event.
    """
    row = db.execute("SELECT run_id, profile FROM events WHERE approval_key IS NOT NULL AND approval_id=? "
                     "AND profile=? AND session_id=? ORDER BY id DESC LIMIT 1",
                     (payload["approval_id"], payload["profile"], payload["session_id"])).fetchone()
    if row is None or not _ident(row["run_id"]) or not _ident(row["profile"]):
        return None
    return row["profile"], row["run_id"]


def project_typed(inbox, db, *, event_id: str, name: str, selectors: dict, payload: dict,
                  observed_at: float) -> str | None:
    """Project one typed source event onto its workstream (called by ``append_typed_event``).

    Runs inside the transaction that wrote the source event, so a workstream event exists exactly
    when its source does. Best effort: a projection problem never fails the source write.
    """
    try:
        source = _source_state(name)
        if source is None or not isinstance(payload, dict):
            return None
        member_kind, status = source
        # ``event_id`` is the source row's own stable identity (``evt_<sha256>``): one workstream event
        # per (workstream, source event), whatever retried the append.
        if member_kind == "card":
            board, card_id = payload.get("board"), payload.get("card_id")
            return _append(inbox, db, member_kind=member_kind, status=status,
                           fields={"board": board, "card_id": card_id}, source_id=event_id,
                           observed_at=observed_at)
        run = _approval_run(db, payload)
        if run is None:
            return None                   # an approval that is not bound to a run is not a member
        profile, run_id = run
        fields = {"profile": profile, "run_id": run_id}
        if _ident(payload.get("approval_id")):
            fields["approval_id"] = payload["approval_id"]
        return _append(inbox, db, member_kind=member_kind, status=status, fields=fields,
                       source_id=event_id, observed_at=observed_at)
    except Exception:  # noqa: BLE001 - a projection must never fail the source write
        log.warning("workstream projection of %s failed", name, exc_info=True)
        return None


def project_run_terminal(inbox, db, event_row_id: int) -> str | None:
    """Project one watcher terminal row onto the workstream its run is a direct member of."""
    try:
        row = db.execute("SELECT run_id, profile, kind, ts, context_snapshot FROM events WHERE id=? AND origin='watcher'",
                         (event_row_id,)).fetchone()
        if row is None:
            return None
        status = RUN_STATE.get(row["kind"])
        if status is None or not _ident(row["run_id"]) or not _ident(row["profile"]):
            return None
        snapshot = None
        try:
            if row["context_snapshot"]:
                import json
                from .context_events import validated_snapshot

                candidate = validated_snapshot(json.loads(row["context_snapshot"]))
                proof = db.execute(
                    "SELECT n.session_id,n.session_proof FROM ws_nodes n JOIN workstreams w "
                    "ON w.id=n.workstream_id AND w.owner_key_id=n.owner_key_id JOIN watches r "
                    "ON r.run_id=n.ref AND r.profile=n.scope AND r.key_id=n.owner_key_id "
                    "WHERE n.kind='run' AND n.scope=? AND n.ref=? AND w.expires_at>?",
                    (row["profile"], row["run_id"], time.time())).fetchone()
                if candidate and proof and proof["session_proof"] and proof["session_id"] == candidate["session_id"]:
                    snapshot = candidate
        except (ValueError, KeyError, TypeError, sqlite3.Error):
            pass  # optional metadata cannot prevent the base projection
        return _append(inbox, db, member_kind="run", status=status,
                       fields={"profile": row["profile"], "run_id": row["run_id"]},
                       source_id=f"{row['run_id']}:{status}", observed_at=_epoch(row["ts"], time.time()),
                       context_snapshot=snapshot)
    except Exception:  # noqa: BLE001 - a projection must never fail the watcher's write
        log.warning("workstream projection of watcher row %s failed", event_row_id, exc_info=True)
        return None


# -- delegated workers without a card (#273) --------------------------------------------------------
def project_worker(inbox, db, *, profile: str, session_id: str, status: str, marker: str,
                   observed_at: float, approval_id: str | None = None) -> str | None:
    """File one worker event when ``session_id`` is a proven delegate below a workstream member."""
    anchor = worker_anchor(inbox, profile, session_id, db=db, card=_worker_card())
    if anchor is None:
        return None
    fields = {"profile": profile, **anchor}
    worker = anchor["session_id"]
    if _ident(approval_id):
        fields["approval_id"] = approval_id
    return _append(inbox, db, member_kind="worker", status=status, fields=fields,
                   source_id=f"{worker}:{marker}", observed_at=observed_at)


def project_worker_approval(inbox, db, row) -> None:
    """A new waiting approval row. One of a member run is already that run's approval event."""
    try:
        if not _ident(row["profile"]) or not _ident(row["session_id"]):
            return
        if row["run_id"] and db.execute("SELECT 1 FROM ws_nodes WHERE kind='run' AND scope=? AND ref=?",
                                        (row["profile"], row["run_id"])).fetchone():
            return
        own = not db.in_transaction          # the approval path may run its connection in autocommit
        if own:
            db.execute("BEGIN IMMEDIATE")
        try:
            project_worker(inbox, db, profile=row["profile"], session_id=row["session_id"],
                           status="approval_requested", marker=row["approval_key"], observed_at=time.time(),
                           approval_id=row["approval_id"])
        except BaseException:
            if own:
                db.execute("ROLLBACK")
            raise
        if own:
            db.execute("COMMIT")
    except Exception:  # noqa: BLE001 - a projection must never fail the approval write
        log.warning("workstream worker approval projection failed", exc_info=True)


def _hook_source():
    """``(inbox, profile)`` for a plugin hook of this Hermes process, or None.

    The default profile's home holds the central ledger. A named profile can run in its own process
    (a Kanban card worker does), so it writes to the central service's published inbox instead.
    """
    from . import session_events
    from .inbox_store import get_inbox

    profile = session_events._profile_name()
    if profile is None:
        return None
    if profile == "default":
        settings = session_events._hook_settings()
    else:
        from hermes_constants import get_default_hermes_root  # type: ignore[import-not-found]

        from ..emitter_policy import read_authoritative

        settings = read_authoritative(Path(get_default_hermes_root()) / "plugin-data" / "hermcp")
        if profile in settings.profiles_ignore:
            return None
    return None if settings is None else (get_inbox(settings), profile)


def report_failed_worker(inbox, profile: str, kwargs: dict) -> None:
    """One ``subagent_stop`` call: file a failed delegated worker. Identifiers only, never its output."""
    status, child = kwargs.get("child_status"), kwargs.get("child_session_id")
    if status not in WORKER_ERRORS or not _ident(child):
        return
    turn = kwargs.get("parent_turn_id")
    with inbox._session() as db:
        db.execute("BEGIN IMMEDIATE")
        project_worker(inbox, db, profile=profile, session_id=child, status="failed",
                       marker=f"failed:{turn if _ident(turn) else ''}", observed_at=time.time())


def handle_subagent_stop(**kwargs) -> None:
    """``subagent_stop`` observer of the full plugin. Fail-open."""
    try:
        if kwargs.get("child_status") not in WORKER_ERRORS:
            return
        source = _hook_source()
        if source is not None:
            report_failed_worker(*source, kwargs)
    except Exception as exc:  # noqa: BLE001 - an observer never breaks the delegation it observes
        log.warning("workstream worker failure not appended (%s)", type(exc).__name__)


def register_hooks(ctx) -> bool:
    """Attach the one worker observer. Returns True when the hook is registered."""
    try:
        ctx.register_hook("subagent_stop", handle_subagent_stop)
        return True
    except Exception:  # noqa: BLE001
        log.exception("workstream worker hook not registered")
        return False


# -- catchup of an already-retained backlog -------------------------------------------------------
def enqueue_catchup(inbox, db, *, subscription_id: str, selector_kind: str, selector_keys: dict,
                    event_types, now: float) -> int:
    """Give a brand-new workstream subscription its bounded backlog, in the caller's transaction.

    Only the exact workstream's own retained events, newest :data:`CATCHUP` first, so a subscriber
    that arrives late still hears the transitions of the members it owns. ``PRIMARY KEY(subscription_id,
    event_id)`` makes it idempotent, exactly like the per-append fan-out.
    """
    if selector_kind != KIND or not isinstance(selector_keys, dict) or UPDATED not in (event_types or ()):
        return 0
    ws_id = selector_keys.get("workstream_id")
    if not _ws_id(ws_id):
        return 0
    # Same format as the stored ``ts`` (microseconds): a whole-second cutoff would sort after an event
    # in its own second, because "." < "Z" in the string comparison, and drop it.
    cutoff = _utc(now - inbox.retention_days * 86400)
    cur = db.execute("""INSERT OR IGNORE INTO event_outbox(subscription_id,event_id,payload,next_attempt_at,
                       created_at,updated_at,revocation_generation)
        SELECT s.id,e.id,e.event_payload,?,?,?,s.revocation_generation
        FROM events e JOIN json_each(e.event_selectors) k
        JOIN subscriptions s ON s.selector_kind=k.key AND s.selector_keys=k.value
        WHERE s.id=? AND e.origin='mcp_event' AND e.kind=? AND e.ts>=?
          AND s.expires_at>? AND s.unsubscribed_at IS NULL
        ORDER BY e.id DESC LIMIT ?""",
                       (now, now, now, subscription_id, UPDATED, cutoff, now, CATCHUP))
    return cur.rowcount if cur.rowcount > 0 else 0
