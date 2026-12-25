"""Lifecycle events use the existing typed Ledger and durable delivery outbox.

Local observers reconcile facts, never issue process-control commands. Unknown or
missing identity is not evidence that a service stopped, restarted or upgraded.
"""
from __future__ import annotations

import fcntl
import functools
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import sys
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

AVAILABILITY_CHANGED = "availability.status_changed"
UPDATE_CHANGED = "update.status_changed"
TARGET_STATUSES = {
    "hermcp": frozenset({"recovered"}),
    "hermes_gateway": frozenset({"restart_requested", "recovered"}),
}
STATUSES = {
    AVAILABILITY_CHANGED: frozenset().union(*TARGET_STATUSES.values()),
    UPDATE_CHANGED: frozenset({"started", "completed", "partial", "failed", "refused", "interrupted", "unknown"}),
}
INSTANCE = "local"
AVAILABILITY_KIND = "availability_target"
AVAILABILITY_STATUS_KIND = "availability_target:to_status"
UPDATE_KIND = "update_instance"
UPDATE_STATUS_KIND = "update_instance:to_status"
AVAILABILITY_KEYS = frozenset({"instance_id", "target_kind"})
UPDATE_KEYS = frozenset({"instance_id"})
_TOKEN = re.compile(r"[a-f0-9]{64}")
_VERSION = re.compile(r"[A-Za-z0-9._+-]{1,80}")
_PROCESS_NONCE = uuid.uuid4().hex
_SERVICE_IDENTITY_LOCK = threading.Lock()
_UPDATE_ID = re.compile(r"[a-f0-9]{32}")
_RECEIPT_FILE = re.compile(r"update_[0-9]{8}_[0-9]{6}_[0-9]+_([a-f0-9]{32})\.json")
_RECEIPT_LIMIT = 512 * 1024
_GATEWAY_LIMIT = 1024 * 1024
_GATEWAY_OWNER_LIMIT = 64 * 1024
_GATEWAY_HEARTBEAT_TTL = 120.0  # native gateway/runtime status: twice its 60-second heartbeat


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
        return birth if birth > 0 and fields[0] not in ("Z", "X", "x") else None
    except (OSError, ValueError, IndexError):
        return None


@functools.lru_cache(maxsize=1)
def _service_identity_for_pid(pid: int) -> str:
    # A failed later /proc read must never masquerade as another incarnation.
    boot = boot_identity()
    birth = process_birth(pid)
    # A process-local nonce distinguishes a new interpreter even on a platform
    # without /proc; its opaque identity is not a host boot assertion.
    if boot is not None and birth is not None:
        return _opaque("hermcp", boot, pid, birth)
    return _opaque("hermcp", pid, _PROCESS_NONCE)


def service_identity() -> str:
    with _SERVICE_IDENTITY_LOCK:
        return _service_identity_for_pid(os.getpid())


def _token(value: Any) -> bool:
    return isinstance(value, str) and _TOKEN.fullmatch(value) is not None


def _version(value: Any) -> str | None:
    return value if isinstance(value, str) and _VERSION.fullmatch(value) else None


def _valid_availability(keys: Any, *, filtered: bool = False) -> bool:
    required = AVAILABILITY_KEYS | ({"to_status"} if filtered else set())
    if not isinstance(keys, dict) or set(keys) != required or keys["instance_id"] != INSTANCE:
        return False
    target = keys["target_kind"]
    return (isinstance(target, str) and target in TARGET_STATUSES
            and (not filtered or isinstance(keys["to_status"], str)
                 and keys["to_status"] in TARGET_STATUSES[target]))


def _valid_update(keys: Any, *, filtered: bool = False) -> bool:
    required = UPDATE_KEYS | ({"to_status"} if filtered else set())
    if not isinstance(keys, dict) or set(keys) != required or keys["instance_id"] != INSTANCE:
        return False
    return not filtered or (isinstance(keys["to_status"], str) and keys["to_status"] in STATUSES[UPDATE_CHANGED])


def _selector_event(keys: Any) -> str | None:
    if _valid_availability(keys) or _valid_availability(keys, filtered=True):
        return AVAILABILITY_CHANGED
    if _valid_update(keys) or _valid_update(keys, filtered=True):
        return UPDATE_CHANGED
    return None


def can_monitor(record) -> bool:
    sc = record.scopes
    return (sc.access == "admin" and sc.all_profiles
            and all(name in sc.toolsets or "*" in sc.toolsets for name in ("inbox", "status"))
            and not set(sc.deny_tools) & {"gateway", "inbox_poll", "events/list", "events/subscribe"})


def authorize_subscribe(inbox, record, keys, event_types, now) -> bool:
    name = _selector_event(keys)
    return can_monitor(record) and name is not None and set(event_types) == {name}


def authorize_delivery(inbox, record, keys, event_name, payload, now) -> bool:
    return (can_monitor(record) and _selector_event(keys) == event_name
            and _validate(event_name, payload) and payload["instance_id"] == keys["instance_id"]
            and (event_name != AVAILABILITY_CHANGED or payload["target_kind"] == keys["target_kind"])
            and ("to_status" not in keys or payload["status"] == keys["to_status"]))


def _validate(name: str, payload: Any) -> bool:
    required = {"instance_id", "status"}
    optional = {"version", "previous_version"}
    if name == UPDATE_CHANGED:
        required |= {"update_id", "evidence"}
    elif name == AVAILABILITY_CHANGED:
        required |= {"target_kind", "incarnation"}
        optional |= {"previous_incarnation"}
    else:
        return False
    if not isinstance(payload, dict) or not required <= payload.keys() <= required | optional:
        return False
    if (payload["instance_id"] != INSTANCE or not isinstance(payload["status"], str)
            or payload["status"] not in STATUSES[name]):
        return False
    if name == UPDATE_CHANGED:
        evidence = "unverified_receipt" if payload["status"] == "unknown" else "native_receipt"
        if not (isinstance(payload["update_id"], str) and _UPDATE_ID.fullmatch(payload["update_id"])
                and payload["evidence"] == evidence):
            return False
    else:
        target = payload["target_kind"]
        if (not isinstance(target, str) or target not in TARGET_STATUSES
                or payload["status"] not in TARGET_STATUSES[target] or not _token(payload["incarnation"])):
            return False
        previous = payload.get("previous_incarnation")
        if payload["status"] == "restart_requested":
            if "previous_incarnation" in payload:
                return False
        elif not _token(previous) or previous == payload["incarnation"]:
            return False
    return all(_version(payload[k]) is not None for k in ("version", "previous_version") if k in payload)


def _schema(name: str) -> dict:
    token = {"type": "string", "pattern": "^[a-f0-9]{64}$"}
    version = {"type": "string", "pattern": "^[A-Za-z0-9._+-]{1,80}$"}
    props = {"instance_id": {"type": "string", "enum": [INSTANCE]},
             "status": {"type": "string", "enum": sorted(STATUSES[name])},
             "version": version, "previous_version": version}
    inputs = {"instance_id": {"type": "string", "enum": [INSTANCE]},
              "to_status": {"type": "string", "enum": sorted(STATUSES[name])}}
    required = ["instance_id", "status"]
    required_input = ["instance_id"]
    conditions = []
    if name == UPDATE_CHANGED:
        props.update(update_id={"type": "string", "pattern": "^[a-f0-9]{32}$"},
                     evidence={"type": "string", "enum": ["native_receipt", "unverified_receipt"]})
        required += ["update_id", "evidence"]
        description = "A native Hermes updater receipt changed outcome; unknown means completion is unproven."
    else:
        target = {"type": "string", "enum": sorted(TARGET_STATUSES)}
        props.update(target_kind=target, incarnation=token, previous_incarnation=token)
        inputs["target_kind"] = target
        required += ["target_kind", "incarnation"]
        required_input.append("target_kind")
        # A recovered event always carries the previous incarnation. Only the
        # gateway can report restart_requested; that state is not readiness.
        conditions = [
            {"if": {"properties": {"status": {"const": "recovered"}}},
             "then": {"required": ["previous_incarnation"]}},
            {"if": {"properties": {"status": {"const": "restart_requested"}}},
             "then": {"properties": {"target_kind": {"const": "hermes_gateway"}},
                      "not": {"required": ["previous_incarnation"]}}},
        ]
        description = ("A local target recovered in a different verified serving process incarnation; "
                       "a native gateway restart request is only a request, never proof of readiness or network reachability.")
    payload_schema = {"type": "object", "properties": props, "required": required, "additionalProperties": False}
    if conditions:
        payload_schema["allOf"] = conditions
    input_schema = {"type": "object", "properties": inputs, "required": required_input, "additionalProperties": False}
    if name == AVAILABILITY_CHANGED:
        input_schema["allOf"] = [{"if": {"properties": {"target_kind": {"const": "hermcp"}}},
                                  "then": {"properties": {"to_status": {"enum": ["recovered"]}}}}]
    return {"description": description + " A live read-back is still required before proceeding.",
            "inputSchema": input_schema, "payloadSchema": payload_schema}


def registrations() -> dict:
    shared = _shared()
    availability = {AVAILABILITY_CHANGED: shared.EventDefinition(
        _schema(AVAILABILITY_CHANGED), lambda payload: _validate(AVAILABILITY_CHANGED, payload))}
    update = {UPDATE_CHANGED: shared.EventDefinition(
        _schema(UPDATE_CHANGED), lambda payload: _validate(UPDATE_CHANGED, payload))}
    return {
        AVAILABILITY_KIND: shared.SelectorDefinition(
            AVAILABILITY_KEYS, _valid_availability, authorize_subscribe, authorize_delivery, availability),
        AVAILABILITY_STATUS_KIND: shared.SelectorDefinition(
            AVAILABILITY_KEYS | {"to_status"}, lambda keys: _valid_availability(keys, filtered=True),
            authorize_subscribe, authorize_delivery, availability),
        UPDATE_KIND: shared.SelectorDefinition(
            UPDATE_KEYS, _valid_update, authorize_subscribe, authorize_delivery, update),
        UPDATE_STATUS_KIND: shared.SelectorDefinition(
            UPDATE_KEYS | {"to_status"}, lambda keys: _valid_update(keys, filtered=True),
            authorize_subscribe, authorize_delivery, update),
    }


def _selectors(status: str, target: str | None = None) -> dict:
    if target is None:
        return {UPDATE_KIND: {"instance_id": INSTANCE},
                UPDATE_STATUS_KIND: {"instance_id": INSTANCE, "to_status": status}}
    keys = {"instance_id": INSTANCE, "target_kind": target}
    return {AVAILABILITY_KIND: keys, AVAILABILITY_STATUS_KIND: {**keys, "to_status": status}}


def _baseline_table(db) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS lifecycle_baseline (
        source TEXT PRIMARY KEY, incarnation TEXT NOT NULL, observed_at REAL NOT NULL, version TEXT)""")


def _old(db, source: str):
    return db.execute("SELECT incarnation,observed_at,version FROM lifecycle_baseline WHERE source=?",
                      (source,)).fetchone()


def _write_baseline(db, source: str, incarnation: str, observed_at: float, version: str | None) -> None:
    db.execute("""INSERT INTO lifecycle_baseline(source,incarnation,observed_at,version)
        VALUES(?,?,?,?) ON CONFLICT(source) DO UPDATE SET
        incarnation=excluded.incarnation,observed_at=excluded.observed_at,version=excluded.version""",
               (source, incarnation, observed_at, version))


def _reconcile(box, db, source: str, target: str, *, incarnation: str,
               observed_at: float, version: str | None = None) -> str | None:
    if not _token(incarnation) or not math.isfinite(observed_at) or observed_at <= 0:
        raise ValueError("invalid lifecycle observation")
    version = _version(version)
    old = _old(db, source)
    if old is not None and old["incarnation"] == incarnation:
        return None
    _write_baseline(db, source, incarnation, observed_at, version)
    if old is None:
        return None
    payload = {"instance_id": INSTANCE, "target_kind": target, "status": "recovered",
               "incarnation": incarnation, "previous_incarnation": old["incarnation"]}
    if version:
        payload["version"] = version
    if _version(old["version"]):
        payload["previous_version"] = old["version"]
    return box.append_typed_event(name=AVAILABILITY_CHANGED, identity=target + ":" + incarnation,
                                  observed_at=observed_at, selectors=_selectors("recovered", target), payload=payload, db=db)


def reconcile_service(box, *, incarnation: str, observed_at: float, version: str | None = None) -> str | None:
    """A first observation is a baseline; a different ready incarnation emits once."""
    with box._session() as db:
        db.execute("BEGIN IMMEDIATE")
        _baseline_table(db)
        return _reconcile(box, db, "service", "hermcp",
                          incarnation=incarnation, observed_at=observed_at, version=version)


def ingest_service(box, *, observed_at: float) -> str | None:
    from .. import __version__

    return reconcile_service(box, incarnation=service_identity(), observed_at=observed_at, version=__version__)


def _read_json(path: Path, limit: int) -> dict | None:
    """Bounded regular-file read; never log source contents or follow symlinks."""
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            fd = None
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                return None
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            return None
        value = json.loads(raw)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, UnicodeError, RecursionError):
        return None
    finally:
        if fd is not None:
            os.close(fd)


def _epoch(value: Any) -> float | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        number = stamp.timestamp()
        return number if stamp.tzinfo is not None and math.isfinite(number) and number > 0 else None
    except (ValueError, OverflowError, OSError):
        return None


def _boot_epoch(proc: Path) -> int | None:
    try:
        for line in (proc / "stat").read_text().splitlines():
            if line.startswith("btime "):
                value = int(line.split()[1])
                return value if value > 0 else None
    except (OSError, ValueError, IndexError):
        pass
    return None


def _held_gateway_owner(home: Path, boot_epoch: int) -> dict | None:
    """Read the actual per-home ownership record while its exclusive flock is held.

    Hermes writes the complete identity to gateway.lock even when its status
    writer merges an older state file without home/namespace stamps. A shared
    nonblocking probe never writes, creates or removes the native lock. An
    unreadable, inactive, replaced, torn or maintenance lock cannot prove
    gateway ownership.
    """
    path = home / "gateway.lock"
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            fd = None
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_size > _GATEWAY_OWNER_LIMIT
                    or before.st_mtime < boot_epoch):
                return None
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                pass  # the writer holds its exclusive native ownership flock
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
                return None
            raw = stream.read(_GATEWAY_OWNER_LIMIT + 1)
            after = os.fstat(stream.fileno())
            current = path.lstat()
            if (len(raw) > _GATEWAY_OWNER_LIMIT or not stat.S_ISREG(current.st_mode)
                    or (before.st_dev, before.st_ino, before.st_mtime_ns) !=
                    (after.st_dev, after.st_ino, after.st_mtime_ns)
                    or (after.st_dev, after.st_ino) != (current.st_dev, current.st_ino)):
                return None
        value = json.loads(raw)
        return value if isinstance(value, dict) and not value.get("purpose") else None
    except (OSError, ValueError, UnicodeError, RecursionError):
        return None
    finally:
        if fd is not None:
            os.close(fd)


def gateway_observation(home: Path, proc: Path = Path("/proc"), *, now: float | None = None) -> dict | None:
    """Join native runtime readiness to the verified held gateway identity.

    The native status writer refreshes PID/birth and state but may inherit
    missing home/namespace fields from a pre-upgrade file. Only the matching,
    current, held native gateway.lock may supply those stamps. A contradictory
    status stamp, stale heartbeat or unprovable process yields no observation.
    """
    import time

    now = time.time() if now is None else now
    path = home / "gateway_state.json"
    record = _read_json(path, _GATEWAY_LIMIT)
    boot, boot_epoch = boot_identity(proc), _boot_epoch(proc)
    if record is None or boot is None or boot_epoch is None:
        return None
    if record.get("kind") != "hermes-gateway":
        return None
    pid, recorded_birth = record.get("pid"), record.get("start_time")
    if type(pid) is not int or pid <= 0 or type(recorded_birth) is not int or recorded_birth <= 0:
        return None
    stamp = _epoch(record.get("updated_at"))
    if stamp is None or stamp < boot_epoch or now - stamp > _GATEWAY_HEARTBEAT_TTL or stamp > now + 5.0:
        return None
    owner = _held_gateway_owner(home, boot_epoch)
    if (owner is None or owner.get("kind") != "hermes-gateway"
            or type(owner.get("pid")) is not int or owner["pid"] != pid
            or type(owner.get("start_time")) is not int or owner["start_time"] != recorded_birth):
        return None
    try:
        if path.stat().st_mtime < boot_epoch:
            return None
        canonical_home = home.resolve()
        recorded_home, namespace = owner.get("hermes_home"), owner.get("pidns")
        if not isinstance(recorded_home, str) or not recorded_home or Path(recorded_home).resolve() != canonical_home:
            return None
        if not isinstance(namespace, str) or not namespace.isdecimal():
            return None
        if namespace != str((proc / "self/ns/pid").stat().st_ino):
            return None
        if namespace != str((proc / str(pid) / "ns/pid").stat().st_ino):
            return None
        status_home, status_ns = record.get("hermes_home"), record.get("pidns")
        if status_home is not None and (not isinstance(status_home, str) or not status_home
                                        or Path(status_home).resolve() != canonical_home):
            return None
        if status_ns is not None and status_ns != namespace:
            return None
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    if process_birth(pid, proc) != recorded_birth or boot_identity(proc) != boot:
        return None
    # The returned dict is a projection; no path, raw PID, arguments or
    # arbitrary state-file text survives here.
    return {"incarnation": _opaque("gateway", boot, pid, recorded_birth),
            "ready": record.get("gateway_state") in ("running", "degraded"),
            "restart_requested": record.get("restart_requested") is True,
            "version": _version(record.get("code_version"))}


def reconcile_gateway(box, observation: dict, *, observed_at: float) -> list[str]:
    incarnation, version = observation["incarnation"], _version(observation.get("version"))
    if not _token(incarnation):
        raise ValueError("invalid gateway incarnation")
    emitted = []
    with box._session() as db:
        db.execute("BEGIN IMMEDIATE")
        _baseline_table(db)
        if observation.get("ready") is True:
            event = _reconcile(box, db, "gateway", "hermes_gateway",
                               incarnation=incarnation, observed_at=observed_at, version=version)
            if event:
                emitted.append(event)
        old = _old(db, "gateway")
        last = _old(db, "gateway_restart_request")
        if (old is not None and old["incarnation"] == incarnation
                and observation.get("restart_requested") is True
                and (last is None or last["incarnation"] != incarnation)):
            # An explicit native request flag is not completion. It has no
            # request ID, so emit at most once per verified incarnation.
            _write_baseline(db, "gateway_restart_request", incarnation, observed_at, None)
            payload = {"instance_id": INSTANCE, "target_kind": "hermes_gateway",
                       "status": "restart_requested", "incarnation": incarnation}
            if version:
                payload["version"] = version
            emitted.append(box.append_typed_event(
                name=AVAILABILITY_CHANGED, identity="hermes_gateway:" + incarnation + ":restart_requested",
                observed_at=observed_at, selectors=_selectors("restart_requested", "hermes_gateway"), payload=payload, db=db))
    return emitted


_NATIVE_OUTCOMES = {"running": "started", "success": "completed", "partial": "partial",
                    "failed": "failed", "refused": "refused", "interrupted": "interrupted"}
_TERMINAL_UPDATES = frozenset({"completed", "partial", "failed", "refused", "interrupted"})


def _receipt_owner_verified(record: dict, proc: Path) -> bool:
    """Prove that a running native receipt still refers to a local process.

    Current Hermes receipts contain boot_id and boot-relative process births
    in seconds (the same Linux ticks as /proc, divided by SC_CLK_TCK).
    Missing/mismatched evidence means unknown, not a failed/finished update.
    """
    try:
        expected_boot = _opaque("kernel-boot", uuid.UUID(record["boot_id"]).hex)
        if boot_identity(proc) != expected_boot:
            return False
        hz = os.sysconf("SC_CLK_TCK")
        if hz <= 0:
            return False
        for pid_key, birth_key in (("pid", "pid_boot_start"), ("writer_pid", "writer_boot_start")):
            birth = record.get(birth_key)
            ticks = process_birth(record.get(pid_key), proc)
            if (ticks is not None and type(birth) in (float, int) and math.isfinite(birth)
                    and abs(ticks / hz - birth) < 0.5 / hz):
                return True
    except (KeyError, OSError, TypeError, ValueError, AttributeError):
        pass
    return False


def _receipt_record(path: Path, update_id: str, proc: Path, now: float) -> tuple[str, str, float, dict] | None:
    record = _read_json(path, _RECEIPT_LIMIT)
    if record is None or record.get("kind") != "update" or record.get("update_id") != update_id:
        return None
    started = _epoch(record.get("started_at"))
    if started is None:
        return None
    outcome = record.get("outcome")
    status = _NATIVE_OUTCOMES.get(outcome, "unknown") if isinstance(outcome, str) else "unknown"
    if status == "started":
        if record.get("finished_at") is not None or not _receipt_owner_verified(record, proc):
            status = "unknown"
        stamp = started
    elif status in _TERMINAL_UPDATES:
        stamp = _epoch(record.get("finished_at"))
        if status == "interrupted" and stamp is None:
            stamp = _epoch(record.get("interrupted_detected_at"))
        if stamp is None or stamp < started:
            status = "unknown"
            stamp = now
    else:
        stamp = now
    payload = {"instance_id": INSTANCE, "status": status, "update_id": update_id,
               "evidence": "unverified_receipt" if status == "unknown" else "native_receipt"}
    if status == "unknown":
        stamp = now
    for key, source in (("previous_version", "pre_update"), ("version", "post_update")):
        identity = record.get(source)
        if isinstance(identity, dict) and (version := _version(identity.get("version"))):
            payload[key] = version
    return update_id, status, stamp, payload


def update_observations(home: Path, proc: Path, now: float) -> list[tuple[str, str, float, dict]] | None:
    """Read bounded per-run archives, never the moving latest.json pointer.

    Native Hermes keeps 20 recent update archives. A malformed/unavailable
    directory is not an authoritative empty observation.
    """
    directory = home / "logs" / "update_receipts"
    try:
        with os.scandir(directory) as entries:
            paths = []
            for index, entry in enumerate(entries):
                if index >= 256:
                    return None
                match = _RECEIPT_FILE.fullmatch(entry.name)
                if match and entry.is_file(follow_symlinks=False):
                    paths.append((entry.name, match.group(1)))
    except FileNotFoundError:
        return [] if home.is_dir() else None
    except OSError:
        return None
    observations = []
    for name, update_id in sorted(paths)[-32:]:
        item = _receipt_record(directory / name, update_id, proc, now)
        if item is not None:
            observations.append(item)
    return observations


def reconcile_updates(box, observations: list[tuple[str, str, float, dict]], *, observed_at: float) -> list[str]:
    """The first scan establishes a baseline; a newer status for a run emits once."""
    emitted = []
    with box._session() as db:
        db.execute("BEGIN IMMEDIATE")
        _baseline_table(db)
        db.execute("""CREATE TABLE IF NOT EXISTS lifecycle_update_seen (
            update_id TEXT PRIMARY KEY, status TEXT NOT NULL, observed_at REAL NOT NULL)""")
        first = _old(db, "updates") is None
        if first:
            _write_baseline(db, "updates", _opaque("updates-initialized"), observed_at, None)
        for update_id, status, stamp, payload in observations:
            if not _validate(UPDATE_CHANGED, payload) or payload["update_id"] != update_id or payload["status"] != status:
                raise ValueError("invalid update observation")
            old = db.execute("SELECT status FROM lifecycle_update_seen WHERE update_id=?", (update_id,)).fetchone()
            # A terminal per-run archive is not reopened by stale running reads.
            if old is not None and (old["status"] == status or (
                    old["status"] in _TERMINAL_UPDATES and status not in _TERMINAL_UPDATES)):
                continue
            db.execute("""INSERT INTO lifecycle_update_seen(update_id,status,observed_at) VALUES(?,?,?)
                ON CONFLICT(update_id) DO UPDATE SET status=excluded.status,observed_at=excluded.observed_at""",
                       (update_id, status, observed_at))
            if first:
                continue
            emitted.append(box.append_typed_event(name=UPDATE_CHANGED, identity=update_id + ":" + status,
                                                 observed_at=stamp, selectors=_selectors(status), payload=payload, db=db))
        # Never evict a still-visible receipt, even when it has not changed for
        # a long time. Bound vanished receipt history by a 30-day horizon.
        current = [item[0] for item in observations]
        excluded = ",".join("?" for _ in current)
        where = f" AND update_id NOT IN ({excluded})" if current else ""
        db.execute("DELETE FROM lifecycle_update_seen WHERE observed_at<?" + where,
                   (observed_at - 30 * 86400, *current))
    return emitted


def ingest_environment(box, *, home: Path, observed_at: float, proc: Path = Path("/proc")) -> None:
    """Read local sources; this runs under the existing watcher, not a new loop."""
    observation = gateway_observation(home, proc, now=observed_at)
    if observation is not None:
        reconcile_gateway(box, observation, observed_at=observed_at)
    receipts = update_observations(home, proc, observed_at)
    if receipts is not None:
        reconcile_updates(box, receipts, observed_at=observed_at)


def status_snapshot(home: Path, *, now: float, proc: Path = Path("/proc")) -> dict:
    """Read back current identities/receipts without touching the event store."""
    from .. import __version__

    records = update_observations(home, proc, now)
    service = {"incarnation": service_identity(), "version": _version(__version__)}
    return {"instance_id": INSTANCE, "service": service,
            "gateway": gateway_observation(home, proc, now=now),
            "recent_update_receipts": None if records is None else [
                {**payload, "timestamp": stamp} for _, _, stamp, payload in records[-5:]]}


def available_sources(box) -> dict[str, frozenset[str]]:
    """Only sources with a durable baseline for a serving producer may admit subscriptions."""
    try:
        with box._session() as db:
            rows = {r["source"]: r["incarnation"] for r in db.execute(
                "SELECT source,incarnation FROM lifecycle_baseline")}
    except sqlite3.Error:
        return {}
    if rows.get("service") != service_identity():
        return {}
    targets = {"hermcp"}
    if _token(rows.get("gateway")):
        targets.add("hermes_gateway")
    available = {AVAILABILITY_CHANGED: frozenset(targets)}
    if _token(rows.get("updates")):
        available[UPDATE_CHANGED] = frozenset({INSTANCE})
    return available
