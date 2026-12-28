"""MCP Events protocol primitives (#124).

Event definitions and wire helpers; no persistence or network I/O.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable


@dataclass(frozen=True)
class EventDefinition:
    schema: dict
    validate_payload: Callable[[dict], bool]


@dataclass(frozen=True)
class SelectorDefinition:
    keys: frozenset[str]
    validate_selector: Callable[[dict], bool]
    authorize_subscribe: Callable[..., bool]  # (inbox, key, keys, event_types, now)
    authorize_delivery: Callable[..., bool]  # (inbox, key, keys, event_name, payload, now)
    events: dict[str, EventDefinition]
    # Optional: (event_name) -> whether this kind may be used to subscribe that event type. A slice
    # registers a variant kind whose extra key only means something for some of its events (the
    # Kanban status filter is refused for a comment subscription); the catalog advertises the kind
    # only for the event types it accepts. Absent means "every event of this kind".
    accepts_event: Callable[[str], bool] | None = None


# Built-in extensions only; populate at module load, never from RPC data.
SELECTORS: dict[str, SelectorDefinition] = {}


def _shared(name: str):
    """The shared module as the slice sees it.

    A slice imported during this module's own load resolves ``hermcp.adapters.mcp_events`` to the
    partially initialised module object, which is not yet bound in ``sys.modules`` under that name;
    handing over the live object keeps one ``SELECTORS`` table for both sides.
    """
    import sys

    return sys.modules.get(name) or sys.modules[__name__]


RUN_SETTLED = "hermes.run.settled"
TERMINAL = ("completed", "failed", "cancelled", "interrupted", "lost")
MAX_PAYLOAD = 256 * 1024
_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
# The one advertised optional per-event argument: request an optional context snapshot on the
# events listed in ``context_events.SUPPORTED``. It is a request option, never a selector key.
OPT_IN_KEY = "include_context"


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("Invalid event identifier")
    return value


def selector_labels(keys) -> tuple[dict, bool | None] | None:
    """Split protocol argument labels from the semantic selector keys, or None when malformed.

    The event catalog advertises optional *per-event arguments* beside the required selector keys;
    the one implemented today is the opt-in ``include_context`` for an optional context snapshot.
    Such a label is a request option, not part of what the subscription matches on: it never enters
    the selector keys, the subscription identity or the filed-event mapping. The returned value is a
    tri-state: ``None`` when the label is absent, ``True``/``False`` when it is present with that
    boolean value, and the whole result is ``None`` when the label carries a non-boolean value (so
    it is refused rather than coerced).
    """
    if not isinstance(keys, dict):
        return None
    if OPT_IN_KEY not in keys:
        return dict(keys), None
    flag = keys[OPT_IN_KEY]
    if type(flag) is not bool:
        return None
    return {k: v for k, v in keys.items() if k != OPT_IN_KEY}, flag


def validated_selector(kind, keys, event_types) -> SelectorDefinition:
    """The registered definition for an exact selector, or ValueError.

    The required keys must be present exactly; a kind may additionally accept its own optional
    filter keys (the contract's "status variant in the same slot"). ``definition.keys`` stays the
    required set, the slice's ``validate_selector`` decides which extra keys are legal and whether
    their values are valid, and any other key is rejected here.
    """
    definition = SELECTORS.get(kind) if isinstance(kind, str) and kind != "run" else None
    if (definition is None or not isinstance(keys, dict) or not definition.keys <= keys.keys()
            or not all(isinstance(v, str) and 0 < len(v) <= 256 and "*" not in v for v in keys.values())
            or not isinstance(event_types, (list, tuple)) or not event_types
            or not all(isinstance(t, str) and t != RUN_SETTLED and t in definition.events for t in event_types)
            # The slice's own validator decides the optional keys of its selector variant.
            or not definition.validate_selector(keys)):
        raise ValueError("unsupported selector or event types")
    return definition


_APPROVAL_KINDS = {("profile", "session_id"): "approval_session", ("approval_id",): "approval_id"}
# The catalog-shaped ``name`` + ``arguments`` form: per typed event, the exact argument names and the
# one selector kind each set means. Explicit on purpose -- some selector validators also accept the
# keys of a sibling variant, so deriving the kind from them would be ambiguous.
FLAT_SELECTORS: dict[str, dict[tuple[str, ...], str]] = {
    "hermes.session.turn.settled": {("profile", "session_id"): "session_turn"},
    **{f"hermes.approval.{state}": _APPROVAL_KINDS for state in ("requested", "decided", "cancelled", "expired")},
    "hermes.kanban.task.status_changed": {("board", "card_id"): "kanban_card",
                                          ("board", "card_id", "to_status"): "kanban_card:to_status"},
    "hermes.kanban.task.comment_added": {("board", "card_id"): "kanban_card"},
    # Sorted argument names: flat_selector_kind matches tuple(sorted(arguments)).
    "hermes.cron.run.settled": {("job_id", "profile"): "cron_job"},
    "hermes.workstream.updated": {("workstream_id",): "workstream"},
    "hermes.session.updated": {("profile", "session_id"): "logical_session",
                               ("profile", "workflow_session_id"): "workflow_session"},
    # Clarifications (#205): one clarification, or any clarification raised inside a native session chain.
    **{f"hermes.clarify.{state}": {("clarify_id",): "clarify_request", ("session_id",): "session_source"}
       for state in ("requested", "answered", "skipped", "expired", "cancelled")},
    "availability.status_changed": {
        ("instance_id", "target_kind"): "availability_target",
        ("instance_id", "target_kind", "to_status"): "availability_target:to_status",
    },
    "update.status_changed": {
        ("instance_id",): "update_instance", ("instance_id", "to_status"): "update_instance:to_status",
    },
}


def flat_selector_kind(name, arguments) -> str | None:
    """The selector kind a flat typed-event request means, or None when it is not an exact match.

    The optional request labels (see :func:`selector_labels`) are not part of what the subscription
    matches, so a labelled request means exactly the same selector as the unlabelled one.
    """
    labels = selector_labels(arguments)
    if not isinstance(name, str) or labels is None:
        return None
    return FLAT_SELECTORS.get(name, {}).get(tuple(sorted(labels[0])))


def authorized(check: Callable[..., bool], *args) -> bool:
    try:
        return check(*args) is True
    except Exception:  # noqa: BLE001 - unavailable authorization fails closed
        return False


def typed_identity(name: str, source_id: str) -> str:
    if not isinstance(source_id, str) or not 0 < len(source_id) <= 1024:
        raise ValueError("Invalid source event identity")
    identity = json.dumps([name, source_id], separators=(",", ":"))
    return "evt_" + hashlib.sha256(identity.encode()).hexdigest()


def typed_event(name: str, identity: str, timestamp: str, payload: dict) -> dict:
    return {"eventId": _identifier(identity), "name": name, "timestamp": timestamp,
            "data": payload, "cursor": None}


def catalog() -> dict:
    identifier = {"type": "string", "minLength": 1, "maxLength": 256}
    events = [{
        "name": RUN_SETTLED,
        "description": "A watched Hermes run reached a terminal or lost state.",
        "delivery": ["webhook"],
        "inputSchema": {"type": "object", "properties": {"run_id": identifier, "profile": identifier},
                        "required": ["run_id", "profile"], "additionalProperties": False},
        "payloadSchema": {"type": "object", "properties": {
            "run_id": identifier, "profile": identifier, "status": {"type": "string", "enum": list(TERMINAL)}},
            "required": ["run_id", "profile", "status"], "additionalProperties": False},
    }]
    typed = {}
    for kind, selector in SELECTORS.items():
        for name, event in selector.events.items():
            if name == RUN_SETTLED:
                continue
            entry = typed.setdefault(name, {**event.schema, "name": name, "delivery": ["webhook"], "selectorKinds": []})
            # A variant kind is advertised only for the event types it actually accepts.
            accepts = getattr(selector, "accepts_event", None)
            if accepts is not None and not accepts(name):
                continue
            if kind not in entry["selectorKinds"]:
                entry["selectorKinds"].append(kind)
    from . import context_events

    for entry in events + list(typed.values()):
        if entry["name"] in context_events.SUPPORTED:
            schema = entry["payloadSchema"]
            entry["payloadSchema"] = {**schema, "properties": {
                **schema["properties"], "context_snapshot": context_events.snapshot_schema()}}
            entry["contextSnapshotOptIn"] = "includeContext"
            # Same opt-in, advertised where a wrapper can actually forward it: the optional per-event
            # argument of this event. Not required, so the unlabelled request means exactly the
            # selector it always meant.
            entry["inputSchema"] = {**entry["inputSchema"], "properties": {
                **entry["inputSchema"]["properties"],
                OPT_IN_KEY: context_events.OPT_IN_ARGUMENT_SCHEMA}}
    return {"events": events + list(typed.values())}


def run_settled(run_id: str, profile: str, status: str, observed_at: float) -> dict:
    """Only scoped identifiers and status; never gateway output or errors.

    The caller must pass the persisted original observation time on every retry.
    """
    _identifier(run_id)
    _identifier(profile)
    if status not in TERMINAL:
        raise ValueError("Run is not settled")
    identity = json.dumps([RUN_SETTLED, profile, run_id, status], separators=(",", ":"))
    event_id = "evt_" + hashlib.sha256(identity.encode()).hexdigest()
    timestamp = datetime.fromtimestamp(observed_at, timezone.utc).isoformat().replace("+00:00", "Z")
    return {"eventId": event_id, "name": RUN_SETTLED, "timestamp": timestamp,
            "data": {"run_id": run_id, "profile": profile, "status": status}, "cursor": None}


def decode_secret(secret: str) -> bytes:
    if not isinstance(secret, str) or not secret.startswith("whsec_"):
        raise ValueError("Invalid webhook signing secret")
    try:
        key = base64.b64decode(secret[6:], validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("Invalid webhook signing secret") from None
    if not 24 <= len(key) <= 64:
        raise ValueError("Invalid webhook signing secret")
    return key


def signed_delivery(subscription_id: str, secret: str, event: dict, signed_at: int, *, verification_id: str | None = None) -> tuple[bytes, dict[str, str]]:
    """Produce the exact serialized body and Standard Webhooks headers, without sending."""
    event_id = _identifier(verification_id if verification_id is not None else event.get("eventId"))
    if verification_id is not None and (set(event) != {"type", "challenge"} or event.get("type") != "verification"):
        raise ValueError("Invalid verification payload")
    _identifier(subscription_id)
    if type(signed_at) is not int or signed_at < 0:
        raise ValueError("Invalid signing timestamp")
    key = decode_secret(secret)
    body = json.dumps(event, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(body) > MAX_PAYLOAD:
        raise ValueError("Event payload too large")
    stamp = str(signed_at)
    signed = b".".join((event_id.encode(), stamp.encode(), body))
    signature = base64.b64encode(hmac.digest(key, signed, "sha256")).decode("ascii")
    return body, {"Content-Type": "application/json", "webhook-id": event_id,
                  "webhook-timestamp": stamp, "webhook-signature": f"v1,{signature}",
                  "X-MCP-Subscription-Id": subscription_id}


# Session registrations (#130). Installed here, after every definition above exists, so the
# producer module can import this one normally instead of racing a half-initialised module.
from . import session_events  # noqa: E402 - deliberately last: it depends on everything above

SELECTORS.update(session_events.registrations())

# Approval registrations (#131). Installed here, after every definition above exists, so the
# producer module can import this one normally instead of racing a half-initialised module.
from . import approval_events  # noqa: E402 - deliberately last: it depends on everything above

SELECTORS.update(approval_events.registrations())

# Cron run settled registrations (#143). Same ordering rule as the slices above.
from . import cron_events  # noqa: E402 - deliberately last: it depends on everything above

SELECTORS.update(cron_events.registrations())

# Clarification lifecycle registrations (#205). Same ordering rule as the slices above.
from . import clarify_events  # noqa: E402 - deliberately last: it depends on everything above

SELECTORS.update(clarify_events.registrations())

# Workstream updated registrations (#172). Same ordering rule as the slices above.
from . import workstream_events  # noqa: E402 - deliberately last: it depends on everything above

SELECTORS.update(workstream_events.registrations())

# Slice registrations, installed at the end so every shared name above exists. A slice that cannot
# be imported raises here instead of silently disappearing from the catalog. A slice that is already
# being imported (it imports this module first) is skipped: it installs its own entry when it
# finishes, so the table is filled either way and no half-initialised module is read.
import sys as _sys  # noqa: E402

if f"{__package__}.kanban_events" not in _sys.modules:
    from . import kanban_events as _kanban_events  # noqa: E402

    _kanban_events._install_selector_kinds()

# Local lifecycle registrations (#191).
from . import lifecycle_events  # noqa: E402

SELECTORS.update(lifecycle_events.registrations())

from . import session_return  # noqa: E402

SELECTORS.update(session_return.registrations())
