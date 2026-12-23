"""Opt-in turn-end emitter (#149): one ``on_session_end`` observer that writes to the central H.E.R.MCP inbox.

Enable it per profile by listing ``hermcp_turn_emitter`` in that profile's ``plugins.enabled``. It
registers exactly one hook (``on_session_end``) and nothing else: no tool, CLI command, socket, approval
bridge or second store. The producer is the shared ``hermcp.adapters.session_events`` module of the
central checkout ``<default root>/plugins/hermcp``; it is imported by name only after that checkout is
on ``sys.path``, and nothing else from it is loaded.

Registration checks only what cannot change without a restart: the profile name and that the central
checkout exists. Everything that can change at runtime is checked again for every event, fail closed:

- the live Hermes home still is the home captured at start and still names the same profile,
- the central gateway roster is ``known`` (its pid alive) and lists this profile (#150); a roster that
  is missing, stale or not yet live refuses the event, it does not block registration,
- the host ignore list ``HERMCP_PROFILES_IGNORE`` does not name this profile,
- this profile's own config does not also enable the full ``hermcp`` plugin (two producers),
- the central ``.env`` is readable and the ``HERMCP_INBOX_*`` settings parse; the process environment
  must not disagree with those keys, because the central gateway's precedence is not known here.

The inbox settings used for each append are read fresh from the central ``.env``. Nothing is cached, so a
store opened under an old retention or ``max_events`` value is never used for a later write.

An early return (no terminal flag) is not settled: nothing is written, and the native
``turn_exit_reason`` is logged so the reason is auditable. Only the central ``.env`` keys
``HERMCP_PROFILES_IGNORE`` and ``HERMCP_INBOX_*`` are read. No other profile's files and no secrets are loaded.
"""
from __future__ import annotations

import logging
import math
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

log = logging.getLogger("hermcp_turn_emitter")

_SHARED_PLUGIN_NAME = "hermcp"
# Defaults mirror hermcp.settings; only these keys are read, and an unparsable value fails closed.
_INBOX_KEYS = {
    "HERMCP_INBOX_MAX_EVENTS": ("inbox_max_events", int, "2000"),
    "HERMCP_INBOX_RETENTION_DAYS": ("inbox_retention_days", float, "14"),
    "HERMCP_INBOX_RATE_PER_MIN": ("inbox_rate_per_min", int, "60"),
    "HERMCP_INBOX_JOIN_WINDOW_MIN": ("inbox_join_window_min", float, "30"),
    "HERMCP_INBOX_RUN_MAX_EVENTS": ("inbox_run_max_events", int, "20"),
    "HERMCP_INBOX_WATCH_MAX_PER_KEY": ("inbox_watch_max_per_key", int, "50"),
    "HERMCP_INBOX_WATCH_TTL_HOURS": ("inbox_watch_ttl_hours", float, "24"),
}
_IGNORE_KEY = "HERMCP_PROFILES_IGNORE"
_ALLOWED_KEYS = frozenset(_INBOX_KEYS) | {_IGNORE_KEY}
_REASON = re.compile(r"[a-z_]{1,40}")


class _Refused(Exception):
    """One eligibility check failed for one event. The message is a fixed, value-free reason."""


def _central_root() -> Path:
    from hermes_constants import get_default_hermes_root

    return Path(get_default_hermes_root())


def _read_central_env(plugin_dir: Path) -> dict[str, str]:
    """Only the allow-listed keys of the central checkout's ``.env``. A missing file means no overrides."""
    try:
        text = (plugin_dir / ".env").read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise _Refused("central .env unreadable") from exc
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key in _ALLOWED_KEYS:
            out[key] = value.strip().strip("\"'")
    return out


def _process_env_disagrees(env: dict[str, str]) -> bool:
    """True when the process environment sets an allow-listed key that the central ``.env`` does not match."""
    return any(key in os.environ and os.environ[key].strip().strip("\"'") != env.get(key) for key in _ALLOWED_KEYS)


def _inbox_settings(env: dict[str, str], data: Path) -> SimpleNamespace:
    values: dict[str, Any] = {"data": data}
    try:
        for key, (attr, cast, default) in _INBOX_KEYS.items():
            value = cast(env.get(key, default))
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError(key)
            values[attr] = value
    except ValueError as exc:
        raise _Refused("central inbox setting does not parse") from exc
    values["inbox_join_window_min"] = max(0.0, values["inbox_join_window_min"])  # as hermcp.settings does
    return SimpleNamespace(**values)


def _profile_ignored(profile: str, env: dict[str, str]) -> bool:
    ignored = {p.strip() for p in env.get(_IGNORE_KEY, "").split(",") if p.strip()}
    return profile in ignored


def _full_plugin_enabled(profile_home: Path) -> bool:
    """True when this profile's own config enables the full hermcp plugin. Unreadable config fails closed."""
    config = profile_home / "config.yaml"
    if not config.is_file():
        return False  # no config: nothing is enabled
    try:
        from hermcp import _yaml as yaml  # the plugin's own parser; hermes_yaml is not importable from a plain venv

        cfg = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
        enabled = (cfg.get("plugins") or {}).get("enabled") or []
        return _SHARED_PLUGIN_NAME in enabled or "hermcp" in enabled
    except Exception:  # noqa: BLE001 - an unreadable config is treated as enabled
        return True


def _load_shared(plugin_dir: Path):
    """Import the shared producer from the central checkout; a directory of another name is refused."""
    if plugin_dir.name != _SHARED_PLUGIN_NAME or not (plugin_dir / "adapters" / "session_events.py").is_file():
        raise RuntimeError("central hermcp checkout not found")
    parent = str(plugin_dir.parent)
    if parent not in sys.path:
        sys.path.insert(0, parent)
    from hermcp.adapters import session_events

    return session_events


def _eligible_settings(profile: str, home: Path) -> SimpleNamespace:
    """Every runtime check for one event, re-read now. Raises ``_Refused`` with the first failing reason."""
    from hermes_constants import get_hermes_home, profile_name_for_home

    live = Path(get_hermes_home())
    if live != home or profile_name_for_home(live) != profile:
        raise _Refused("live profile home differs from the one captured at start")
    root = _central_root()
    env = _read_central_env(root / "plugins" / _SHARED_PLUGIN_NAME)
    if _process_env_disagrees(env):
        raise _Refused("process environment disagrees with central .env")
    if _profile_ignored(profile, env):
        raise _Refused("profile is on the host ignore list")
    from hermcp.adapters.served import served_info

    info = served_info(root)
    if info.get("status") != "known":
        raise _Refused("central roster unknown or stale")
    if profile not in (info.get("served") or []):
        raise _Refused("profile is not served by the central gateway")
    if _full_plugin_enabled(home):
        raise _Refused("this profile also loads full hermcp")
    return _inbox_settings(env, root / "plugin-data" / _SHARED_PLUGIN_NAME)


def _native_reason(kwargs: dict) -> str:
    value = kwargs.get("turn_exit_reason")
    return value if isinstance(value, str) and _REASON.fullmatch(value) else "unset"


def _make_handler(shared, profile: str, home: Path) -> Callable[..., None]:
    def _on_session_end(**kwargs: Any) -> None:
        try:
            if shared.turn_end_identity(kwargs) is None:
                return  # lifecycle call or subagent: no turn to settle
            if shared.turn_end_status(kwargs) is None:
                log.info("turn not settled: no terminal flag set (native turn_exit_reason=%s)", _native_reason(kwargs))
                return
            try:
                settings = _eligible_settings(profile, home)
            except _Refused as refused:
                log.info("turn end not appended: %s", refused)
                return
            from hermcp.adapters.inbox_store import get_inbox

            shared.emit_turn_end(get_inbox(settings), profile, kwargs)
        except Exception as exc:  # noqa: BLE001 - never break the turn it observes
            log.warning("turn end not appended (%s)", type(exc).__name__)

    return _on_session_end


def register(ctx) -> None:
    """Register the single ``on_session_end`` observer. Roster and config are checked per event, not here."""
    try:
        from hermes_constants import get_hermes_home, profile_name_for_home

        home = Path(get_hermes_home())
        profile = profile_name_for_home(home)
        if not profile or profile == "default":
            log.info("turn emitter not registered: default profile is the producer of record")
            return
        shared = _load_shared(_central_root() / "plugins" / _SHARED_PLUGIN_NAME)
        ctx.register_hook("on_session_end", _make_handler(shared, profile, home))
    except Exception as exc:  # noqa: BLE001 - a plugin must never break the agent
        log.warning("turn emitter not registered (%s)", type(exc).__name__)
