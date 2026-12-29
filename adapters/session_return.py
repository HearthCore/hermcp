"""One logical session return path over the existing typed Ledger and outbox (#263)."""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone

from . import approval_events, clarify_events, context_events, context_telemetry, session_events, session_lineage
from .workstream_events import RUN_STATE

UPDATED = "hermes.session.updated"
SESSION = "logical_session"
WORKFLOW = "workflow_session"
ROOT_KEYS = {SESSION: "session_id", WORKFLOW: "workflow_session_id"}
RUN_SETTLED = "hermes.run.settled"
TURN = session_events.SESSION_TURN_SETTLED
INTERACTION_ID = {**dict.fromkeys(approval_events.EVENT_NAMES, "approval_id"),
                  **dict.fromkeys(clarify_events.EVENT_NAMES, "clarify_id")}
SOURCE_ID = {**INTERACTION_ID, TURN: "turn_id", RUN_SETTLED: "run_id"}
LOST_REASONS = ("watch_expired", "gateway_status_unavailable")
CATCHUP = 200
# The optional subscription filter (#268): one reason per projected status, named only where a producer proves it.
REASON_BY_STATUS = {"requested": "attention", "decided": "resolved", "answered": "resolved", "skipped": "resolved",
                    "completed": "settled", "failed": "failed", "interrupted": "failed", "cancelled": "cancelled",
                    "expired": "expired", "lost": "lost"}
REASONS = tuple(dict.fromkeys(REASON_BY_STATUS.values()))
MAX_REASONS = 16  # request bound, duplicates included
# Fan-out condition shared by live events and catch-up; needs `bind_reason_filter` on the connection.
REASON_SQL = ("(s.reasons IS NULL OR EXISTS (SELECT 1 FROM json_each(s.reasons) r "
              "WHERE r.value=session_reason(e.event_payload)))")
log = logging.getLogger("hermcp.events")


def normalize_reasons(value):
    """The sorted, unique filter for a subscription, or ValueError. Omitting the argument means no filter."""
    if (not isinstance(value, list) or not 0 < len(value) <= MAX_REASONS
            or not all(isinstance(reason, str) and reason in REASONS for reason in value)):
        raise ValueError("reasons must be a non-empty list of: " + ", ".join(REASONS))
    return sorted(set(value))


def _reason_of(payload_json):
    try:
        return REASON_BY_STATUS.get(json.loads(payload_json)["status"])
    except (ValueError, KeyError, TypeError):
        return None  # not a session projection: a filtered subscription does not match it


def bind_reason_filter(db):
    db.create_function("session_reason", 1, _reason_of, deterministic=True)


def _selector(profile, root, kind):
    return {"profile": profile, ROOT_KEYS[kind]: root}


def _valid_selector(keys, kind):
    field = ROOT_KEYS[kind]
    return (set(keys) == {"profile", field}
            and session_events.validate_session_selector({"profile": keys["profile"], "session_id": keys[field]}))


def _identifier(value):
    return session_events._identifier(value, session_events._SESSION_ID)


def _statuses(source):
    if source == TURN:
        return session_events.TURN_STATUS
    if source == RUN_SETTLED:
        return tuple(RUN_STATE.values())
    return (source.rsplit(".", 1)[-1],)


def _validate(payload):
    common = {"profile", "root_session_id", "current_session_id", "compression_hops",
              "source_session_id", "source_event", "relationship", "status"}
    source = payload.get("source_event")
    if not isinstance(source, str) or source not in SOURCE_ID:
        return False
    field = SOURCE_ID[source]
    extra = {"reason"} if source == RUN_SETTLED and payload.get("status") == "lost" else set()
    if source == approval_events.DECIDED:
        extra = {"decision"}
    return (
        set(payload) == common | {field} | extra
        and _valid_selector(_selector(payload["profile"], payload["root_session_id"], SESSION), SESSION)
        and all(_identifier(payload[name]) for name in (field, "current_session_id", "source_session_id"))
        and type(payload["compression_hops"]) is int
        and 0 <= payload["compression_hops"] < session_lineage.MAX_HOPS
        and (payload["compression_hops"] == 0) == (payload["root_session_id"] == payload["current_session_id"])
        and payload["status"] in _statuses(source)
        and (payload["relationship"] == "root"
             or payload["relationship"] == "direct_worker" and source in INTERACTION_ID)
        and ("reason" not in extra or payload["reason"] in LOST_REASONS)
        and ("decision" not in extra or payload["decision"] in approval_events.DECISIONS)
    )


def _schema():
    ident = {"type": "string", "minLength": 1, "maxLength": 256}
    properties = dict.fromkeys(("profile", "root_session_id", "current_session_id", "source_session_id",
                               "approval_id", "clarify_id", "turn_id", "run_id"), ident)
    properties.update(
        compression_hops={"type": "integer", "minimum": 0, "maximum": session_lineage.MAX_HOPS - 1},
        source_event={"type": "string", "enum": list(SOURCE_ID)},
        relationship={"type": "string", "enum": ["root", "direct_worker"]},
        status={"type": "string", "enum": sorted({status for source in SOURCE_ID for status in _statuses(source)})},
        reason={"type": "string", "enum": list(LOST_REASONS)},
        decision={"type": "string", "enum": list(approval_events.DECISIONS)},
    )
    arguments = dict.fromkeys(("profile", *ROOT_KEYS.values()), ident)
    arguments["reasons"] = {
        "type": "array", "items": {"type": "string", "enum": list(REASONS)}, "minItems": 1, "maxItems": MAX_REASONS,
        "description": "Optional. Deliver only these reasons; omit for every event.",
    }
    return {
        "description": "Return events for one verified logical session, optionally including direct worker interactions. "
                       'Example arguments: {"profile": "default", "session_id": "session_example", '
                       '"reasons": ["attention", "failed"]}.',
        "inputSchema": {"type": "object", "properties": arguments,
                        "required": ["profile"], "oneOf": [{"required": [field]} for field in ROOT_KEYS.values()],
                        "additionalProperties": False},
        "payloadSchema": {"type": "object", "properties": properties, "additionalProperties": False,
                          "required": [name for name in properties
                                       if name not in {*SOURCE_ID.values(), "reason", "decision"}]},
    }


def _resolve(inbox, profile, session_id, *, parent=False):
    if inbox.settings is None or not _identifier(session_id):
        return None, None
    path = context_telemetry.session_db_path(inbox.settings, profile)
    return session_lineage.resolve_return(path, session_id, include_parent=parent) if path else (None, None)


def _identity(lineage):
    return {"root_session_id": lineage.member, "current_session_id": lineage.segments[-1],
            "compression_hops": len(lineage.segments) - 1}


def subscription_identity(inbox, keys, kind):
    field = ROOT_KEYS.get(kind)
    if field is None:
        return None
    lineage, _ = _resolve(inbox, keys["profile"], keys[field])
    return _identity(lineage) if lineage and lineage.member == keys[field] else None


def _can_read(inbox, key, profile):
    return context_events.session_permission(key.scopes, profile, inbox.settings)


def observe_watch(inbox, watch, status):
    """Prove an exact gateway run ID plus its native session, then persist the binding."""
    run_id, profile = watch["run_id"], watch["profile"]
    session_id = status.get("session_id")
    if status.get("run_id") != run_id or not _identifier(session_id) or inbox.settings is None:
        return False
    prior = watch["native_session_id"]
    if prior == session_id:
        return True  # projection and delivery will independently recheck fresh lineage
    lineage, _ = _resolve(inbox, profile, session_id)
    if lineage is None:
        return False
    if prior and prior not in lineage.segments[:lineage.segments.index(session_id) + 1]:
        return False
    return inbox.bind_watch_session(
        run_id=run_id, profile=profile, key_id=watch["key_id"], session_id=session_id, previous=prior)


def _bound_session(inbox, watch, db=None):
    """Prefer the watch proof and reuse exact S6b evidence for watches that predate it."""
    if watch["native_session_id"]:
        return watch["native_session_id"]
    proof = inbox.ws_session_admission(watch["profile"], watch["run_id"], db=db)
    if (proof and proof["owner_key_id"] == watch["key_id"] and proof["session_proof"] == "gateway_state_db"):
        return proof["session_id"]
    return None


def _can_subscribe(inbox, key, keys, event_types, now, kind):
    return (_valid_selector(keys, kind) and set(event_types) == {UPDATED}
            and _can_read(inbox, key, keys["profile"])
            and subscription_identity(inbox, keys, kind) is not None)


def _can_deliver(inbox, key, keys, event_name, payload, now, kind):
    profile = keys["profile"]
    if (event_name != UPDATED or not _validate(payload) or not _valid_selector(keys, kind)
            or profile != payload["profile"] or keys[ROOT_KEYS[kind]] != payload["root_session_id"]
            or not _can_read(inbox, key, profile)):
        return False
    source = payload["source_event"]
    if source in approval_events.EVENT_NAMES and not key.scopes.approvals:
        return False
    if source in clarify_events.EVENT_NAMES and not key.scopes.clarify:
        return False
    direct = payload["relationship"] == "direct_worker"
    if direct and kind != WORKFLOW:
        return False
    leaf, parent = _resolve(inbox, profile, payload["source_session_id"], parent=direct)
    lineage = parent if direct else leaf
    if (lineage is None or lineage.member != payload["root_session_id"]
            or payload["compression_hops"] >= len(lineage.segments)
            or lineage.segments[payload["compression_hops"]] != payload["current_session_id"]):
        return False
    if source != RUN_SETTLED:
        return True
    watch = inbox.get_watch(payload["run_id"])
    return bool(watch and watch["key_id"] == key.id and watch["profile"] == profile
                and _bound_session(inbox, watch) == payload["source_session_id"])


def registrations():
    from functools import partial

    protocol = sys.modules[f"{__package__}.mcp_events"]
    event = protocol.EventDefinition(_schema(), _validate)
    return {
        kind: protocol.SelectorDefinition(frozenset({"profile", field}), partial(_valid_selector, kind=kind),
                                          partial(_can_subscribe, kind=kind), partial(_can_deliver, kind=kind),
                                          {UPDATED: event})
        for kind, field in ROOT_KEYS.items()
    }


def _emit(inbox, db, *, source_id, source, at, fields, status, reason=None):
    profile, session_id = fields.get("profile"), fields.get("session_id")
    field = SOURCE_ID[source]
    if (not _valid_selector(_selector(profile, session_id, SESSION), SESSION)
            or not _identifier(fields.get(field))):
        return
    leaf, parent = _resolve(inbox, profile, session_id, parent=source in INTERACTION_ID)
    if leaf is None:
        return
    data = {"profile": profile, "source_session_id": session_id, "source_event": source,
            field: fields[field], "status": status}
    if reason:
        data["reason"] = reason
    if source == approval_events.DECIDED:
        data["decision"] = fields["decision"]
    projections = [(leaf, "root", (SESSION, WORKFLOW))]
    if parent:
        projections.append((parent, "direct_worker", (WORKFLOW,)))
    for lineage, relationship, kinds in projections:
        payload = {**data, **_identity(lineage), "relationship": relationship}
        if not _validate(payload):
            continue
        inbox.append_typed_event(
            name=UPDATED, identity=json.dumps([profile, lineage.member, source_id]), observed_at=at,
            selectors={kind: _selector(profile, lineage.member, kind) for kind in kinds}, payload=payload, db=db)


def project_typed(inbox, db, *, event_id, name, payload, observed_at):
    if inbox.settings is None or not inbox.settings.mcp_events or name not in SOURCE_ID or name == RUN_SETTLED:
        return
    try:
        status = payload["status"] if name == TURN else _statuses(name)[0]
        _emit(inbox, db, source_id=event_id, source=name, at=observed_at, fields=payload, status=status)
    except Exception:  # noqa: BLE001 - optional projection cannot break the native event producer
        log.warning("Logical session projection failed for a typed event")


def project_run_terminal(inbox, db, event_row_id, *, expired=False):
    if inbox.settings is None or not inbox.settings.mcp_events:
        return
    try:
        row = db.execute(
            "SELECT e.kind,e.ts,w.profile,w.run_id,w.key_id,w.native_session_id,w.last_status "
            "FROM events e JOIN watches w ON w.run_id=e.run_id AND w.profile=e.profile "
            "WHERE e.id=? AND e.origin='watcher'", (event_row_id,)).fetchone()
        if row is None:
            return
        sid = _bound_session(inbox, row, db)
        if sid is None:
            return
        status = RUN_STATE.get(row["kind"])
        if status is None:
            return
        if status == "failed" and row["last_status"] == "interrupted":
            status = "interrupted"
        reason = None
        if status == "lost":
            reason = "watch_expired" if expired else "gateway_status_unavailable"
        at = datetime.fromisoformat(row["ts"]).timestamp()
        _emit(inbox, db, source_id=f'run:{row["run_id"]}', source=RUN_SETTLED, at=at,
              fields={**dict(row), "session_id": sid}, status=status, reason=reason)
    except Exception:  # noqa: BLE001 - optional projection cannot break the watcher
        log.warning("Logical session projection failed for a watched run")


def has_active_watch_route(inbox, db, watch, now):
    if inbox.settings is None or not inbox.settings.mcp_events:
        return False
    leaf, _ = _resolve(inbox, watch["profile"], _bound_session(inbox, watch, db))
    if leaf is None:
        return False
    for kind in ROOT_KEYS:
        keys = json.dumps(_selector(watch["profile"], leaf.member, kind), sort_keys=True, separators=(",", ":"))
        if db.execute(
            "SELECT 1 FROM subscriptions WHERE selector_kind=? AND selector_keys=? AND owner_key_id=? "
            "AND expires_at>? AND unsubscribed_at IS NULL", (kind, keys, watch["key_id"], now)).fetchone():
            return True
    return False


def enqueue_catchup(inbox, db, *, subscription_id, selector_kind, now):
    if selector_kind not in ROOT_KEYS:
        return
    cutoff = datetime.fromtimestamp(now - inbox.retention_days * 86400, timezone.utc).isoformat(
        timespec="microseconds").replace("+00:00", "Z")
    bind_reason_filter(db)
    db.execute(f"""INSERT OR IGNORE INTO event_outbox(subscription_id,event_id,payload,next_attempt_at,
                   created_at,updated_at,revocation_generation)
        SELECT s.id,e.id,e.event_payload,?,?,?,s.revocation_generation
        FROM events e JOIN json_each(e.event_selectors) k
        JOIN subscriptions s ON s.selector_kind=k.key AND s.selector_keys=k.value
        WHERE s.id=? AND e.origin='mcp_event' AND e.kind=? AND e.ts>=?
          AND s.expires_at>? AND s.unsubscribed_at IS NULL AND {REASON_SQL}
        ORDER BY e.id DESC LIMIT ?""", (now, now, now, subscription_id, UPDATED, cutoff, now, CATCHUP))
