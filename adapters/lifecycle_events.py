"""Lifecycle events use the existing typed Ledger and durable delivery outbox.

Local observers reconcile facts, never issue process-control commands. Unknown or
missing identity is not evidence that a service stopped, restarted or upgraded.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any

SERVICE_RECOVERED = "hermcp.service.recovered"
INSTANCE = "local"
KIND = "lifecycle_instance"
KEYS = frozenset({"instance_id"})
_TOKEN = re.compile(r"[a-f0-9]{64}")
_VERSION = re.compile(r"[A-Za-z0-9._+-]{1,80}")
_PROCESS_NONCE = uuid.uuid4().hex


def _shared():
    return sys.modules[f"{__package__}.mcp_events"]


def _opaque(*parts: Any) -> str:
    raw = json.dumps(parts, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def boot_identity(proc: Path = Path("/proc")) -> str | None:
    """Linux kernel boot identity; never a reboot claim from uptime/wallclock."""
    try:
        boot = uuid.UUID((proc / "sys/kernel/random/boot_id").read_text().strip())
        return _opaque("kernel-boot", boot.hex)
    except (OSError, ValueError):
        return None


def process_birth(pid: int, proc: Path = Path("/proc")) -> int | None:
    """Linux stat field 22; the comm field can contain spaces or parentheses."""
    if type(pid) is not int or pid <= 0:
        return None
    try:
        fields = (proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        birth = int(fields[19])
        return birth if birth > 0 else None
    except (OSError, ValueError, IndexError):
        return None


def service_identity() -> str:
    boot, pid = boot_identity(), os.getpid()
    birth = process_birth(pid)
    # A process-local nonce distinguishes a new interpreter even on a platform
    # without /proc; its opaque identity is not a host boot assertion.
    return _opaque("hermcp", boot, pid, birth, _PROCESS_NONCE)


def _token(value: Any) -> bool:
    return isinstance(value, str) and _TOKEN.fullmatch(value) is not None


def _version(value: Any) -> str | None:
    return value if isinstance(value, str) and _VERSION.fullmatch(value) else None


def validate_selector(keys: Any) -> bool:
    return isinstance(keys, dict) and keys == {"instance_id": INSTANCE}


def _authorized(record) -> bool:
    sc = record.scopes
    return (sc.access == "admin" and sc.all_profiles
            and all(name in sc.toolsets or "*" in sc.toolsets for name in ("inbox", "status"))
            and not set(sc.deny_tools) & {"gateway", "inbox_poll", "events/list", "events/subscribe"})


def authorize_subscribe(inbox, record, keys, event_types, now) -> bool:
    return _authorized(record) and validate_selector(keys) and set(event_types) == {SERVICE_RECOVERED}


def authorize_delivery(inbox, record, keys, event_name, payload, now) -> bool:
    return (_authorized(record) and validate_selector(keys) and event_name == SERVICE_RECOVERED
            and validate_payload(payload) and payload["instance_id"] == keys["instance_id"])


def validate_payload(payload: Any) -> bool:
    required = {"instance_id", "status", "previous_incarnation", "incarnation"}
    if not isinstance(payload, dict) or not required <= payload.keys() <= required | {"version", "previous_version"}:
        return False
    return (payload["instance_id"] == INSTANCE and payload["status"] == "recovered"
            and _token(payload["incarnation"]) and _token(payload["previous_incarnation"])
            and payload["previous_incarnation"] != payload["incarnation"]
            and all(_version(payload[k]) is not None for k in ("version", "previous_version") if k in payload))


def _schema() -> dict:
    token = {"type": "string", "pattern": "^[a-f0-9]{64}$"}
    version = {"type": "string", "pattern": "^[A-Za-z0-9._+-]{1,80}$"}
    return {
        "description": ("The local H.E.R.MCP service became ready in a different process incarnation. "
                        "A later health/build read-back is still required."),
        "inputSchema": {"type": "object", "properties": {"instance_id": {"type": "string", "enum": [INSTANCE]}},
                        "required": ["instance_id"], "additionalProperties": False},
        "payloadSchema": {"type": "object", "properties": {
            "instance_id": {"type": "string", "enum": [INSTANCE]},
            "status": {"type": "string", "enum": ["recovered"]},
            "incarnation": token, "previous_incarnation": token,
            "version": version, "previous_version": version},
            "required": ["instance_id", "status", "incarnation", "previous_incarnation"],
            "additionalProperties": False},
    }


def registrations() -> dict:
    shared = _shared()
    return {KIND: shared.SelectorDefinition(KEYS, validate_selector, authorize_subscribe, authorize_delivery,
                                            {SERVICE_RECOVERED: shared.EventDefinition(_schema(), validate_payload)})}


def reconcile_service(box, *, incarnation: str, observed_at: float, version: str | None = None) -> str | None:
    """First observation is a baseline; a different ready incarnation emits once.

    The observation and its typed event/outbox admission commit together. A
    crashed writer cannot permanently advance the baseline without the event.
    """
    if not _token(incarnation) or not math.isfinite(observed_at) or observed_at <= 0:
        raise ValueError("invalid lifecycle observation")
    version = _version(version)
    with box._session() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS lifecycle_baseline (
            source TEXT PRIMARY KEY, incarnation TEXT NOT NULL, observed_at REAL NOT NULL, version TEXT)""")
        old = db.execute("SELECT incarnation,observed_at,version FROM lifecycle_baseline "
                         "WHERE source='service'").fetchone()
        if old is not None and old["incarnation"] == incarnation:
            return None
        db.execute("""INSERT INTO lifecycle_baseline(source,incarnation,observed_at,version)
            VALUES('service',?,?,?) ON CONFLICT(source) DO UPDATE SET
            incarnation=excluded.incarnation,observed_at=excluded.observed_at,version=excluded.version""",
                   (incarnation, observed_at, version))
        if old is None:
            return None
        payload = {"instance_id": INSTANCE, "status": "recovered", "incarnation": incarnation,
                   "previous_incarnation": old["incarnation"]}
        if version:
            payload["version"] = version
        if _version(old["version"]):
            payload["previous_version"] = old["version"]
        return box.append_typed_event(name=SERVICE_RECOVERED, identity=incarnation,
                                      observed_at=observed_at, selectors={KIND: {"instance_id": INSTANCE}},
                                      payload=payload, db=db)


def ingest_service(box, *, observed_at: float) -> str | None:
    from .. import __version__

    return reconcile_service(box, incarnation=service_identity(), observed_at=observed_at, version=__version__)
