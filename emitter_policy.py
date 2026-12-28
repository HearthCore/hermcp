"""Authoritative central policy for the opt-in turn emitter (#149).

The running central hermcp service publishes its own effective, non-secret inbox policy once, before it
serves: the resolved inbox path, the exact inbox settings its ``Inbox`` is built with, and the host ignore
list. Environment overrides, ``HERMCP_ENV_FILE`` and the service unit all end up in those values, so they
are the only thing an emitter may use. Nothing here reads another process's environment or any secret.

A policy is trusted only while the service process that wrote it is still the same process: the file
records the service pid and that process's start time from ``/proc/<pid>/stat``. A dead pid, a reused pid
(different start time) or a file for another inbox path is refused by the reader. Refusal is always the
safe outcome, so a missing, stale or unreadable policy means no write and no prune.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
from types import SimpleNamespace

SCHEMA = 1
FILE_NAME = "turn_emitter_policy.json"
_TOP_KEYS = frozenset({"schema", "service_pid", "service_starttime", "inbox_path", "settings", "profiles_ignore"})
_MCP_EVENTS_KEY = "mcp_events"
_SETTING_KEYS = {  # name -> (type, is_float); mirrors the Settings fields that Inbox is built from
    "inbox_max_events": (int, False),
    "inbox_retention_days": (float, True),
    "inbox_rate_per_min": (int, False),
    "inbox_join_window_min": (float, True),
    "inbox_run_max_events": (int, False),
    "inbox_watch_max_per_key": (int, False),
    "inbox_watch_ttl_hours": (float, True),
}


class PolicyError(Exception):
    """The policy cannot be trusted. The message is a fixed, value-free reason."""


def process_starttime(pid: int) -> int | None:
    """Start time (clock ticks since boot) of *pid* from /proc, or None when it is not available."""
    try:
        text = Path(f"/proc/{int(pid)}/stat").read_text(encoding="ascii", errors="replace")
    except (OSError, ValueError):
        return None
    # comm sits in parentheses and may contain spaces; field 3 (state) follows the last ')'. starttime is field 22.
    fields = text.rsplit(")", 1)[-1].split()
    try:
        return int(fields[19])
    except (IndexError, ValueError):
        return None


def publish(settings, *, pid: int | None = None) -> Path:
    """Atomically write this service's effective policy into its own data directory. Returns the file path.

    Called by the service itself before it serves. Raises on any failure; the caller decides whether serving
    continues (it does; the emitter then fails closed on the missing policy).
    """
    pid = os.getpid() if pid is None else int(pid)
    start = process_starttime(pid)
    if start is None:
        raise RuntimeError("process start time unavailable; no authoritative policy")
    data = Path(settings.data)
    body = {
        "schema": SCHEMA,
        "service_pid": pid,
        "service_starttime": start,
        "inbox_path": str((data / "inbox.db").absolute()),
        "settings": {name: getattr(settings, name) for name in _SETTING_KEYS},
        "profiles_ignore": sorted(str(p) for p in settings.profiles_ignore),
    }
    if settings.mcp_events and settings.inbox_watcher:
        body[_MCP_EVENTS_KEY] = True
    target = data / FILE_NAME
    tmp = data / f".{FILE_NAME}.{pid}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(body, fh, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, target)  # atomic on the same filesystem: a reader sees the old or the new file, never half
    return target


def _settings_from(raw) -> dict:
    if not isinstance(raw, dict) or set(raw) != set(_SETTING_KEYS):
        raise PolicyError("policy settings shape invalid")
    out = {}
    for name, (kind, is_float) in _SETTING_KEYS.items():
        value = raw[name]
        if kind is int:
            if isinstance(value, bool) or not isinstance(value, int):
                raise PolicyError("policy settings invalid")
        else:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise PolicyError("policy settings invalid")
            value = float(value)
        out[name] = value
    return out


def read_authoritative(data_dir: Path) -> SimpleNamespace:
    """The trusted policy of the central service that owns *data_dir*, or ``PolicyError``.

    Checks, in order: file present and parseable; closed schema; the writing service is still alive and
    is the same process (start time); the recorded inbox path is exactly ``data_dir/inbox.db``; settings
    and ignore list have the expected shape. Nothing is read from the environment.
    """
    path = Path(data_dir) / FILE_NAME
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise PolicyError("central policy missing") from exc
    except (OSError, ValueError) as exc:
        raise PolicyError("central policy unreadable") from exc
    if (not isinstance(raw, dict) or not _TOP_KEYS <= raw.keys() <= _TOP_KEYS | {_MCP_EVENTS_KEY}
            or raw.get("schema") != SCHEMA):
        raise PolicyError("central policy shape invalid")
    mcp_events = raw.get(_MCP_EVENTS_KEY, False)
    if type(mcp_events) is not bool:
        raise PolicyError("central MCP Events opt-in invalid")
    pid, started = raw["service_pid"], raw["service_starttime"]
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise PolicyError("central policy pid invalid")
    if isinstance(started, bool) or not isinstance(started, int) or process_starttime(pid) != started:
        raise PolicyError("central service not alive or pid reused")
    data = Path(data_dir).absolute()
    expected = data / "inbox.db"
    if not isinstance(raw["inbox_path"], str) or Path(raw["inbox_path"]) != expected:
        raise PolicyError("central policy inbox path differs")
    ignore = raw["profiles_ignore"]
    if not isinstance(ignore, list) or not all(isinstance(p, str) for p in ignore):
        raise PolicyError("central policy ignore list invalid")
    values = _settings_from(raw["settings"])
    # Derive the lookup root from the already-checked central Inbox. The policy carries no path override.
    native_root = data.parent.parent if data.parts[-2:] == ("plugin-data", "hermcp") else None
    return SimpleNamespace(data=Path(data_dir), profiles_ignore=frozenset(ignore),
                           mcp_events=mcp_events and native_root is not None, hermes_home=native_root, **values)
