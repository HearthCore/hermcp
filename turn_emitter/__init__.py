"""Opt-in turn-end emitter (#149): one ``on_session_end`` observer that writes to the central H.E.R.MCP inbox.

Enable it per profile by listing ``hermcp_turn_emitter`` in that profile's ``plugins.enabled``. It
registers exactly one hook (``on_session_end``) and nothing else: no tool, CLI command, socket, approval
bridge or second store. The producer is the shared ``hermcp.adapters.session_events`` module of the
central checkout ``<default root>/plugins/hermcp``; it is imported by name only after that checkout is
on ``sys.path``, and nothing else from it is loaded.

Refusals (all fail closed, each logged once without values):
- the default profile (the full plugin there is the producer of record),
- a profile whose own config enables the full ``hermcp`` plugin (two producers),
- a profile the central gateway does not serve, or that ``HERMCP_PROFILES_IGNORE`` names (#150).

Only the central ``.env`` keys ``HERMCP_PROFILES_IGNORE`` and ``HERMCP_INBOX_*`` are read. No process
environment, no other profile's files and no secrets are loaded.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

log = logging.getLogger("hermcp_turn_emitter")

_SHARED_PLUGIN_NAME = "hermcp"
# Retention and rate settings mirror hermcp.settings defaults; only these keys are read.
_INBOX_KEYS = {
    "HERMCP_INBOX_MAX_EVENTS": ("inbox_max_events", int, "2000"),
    "HERMCP_INBOX_RETENTION_DAYS": ("inbox_retention_days", float, "14"),
    "HERMCP_INBOX_RATE_PER_MIN": ("inbox_rate_per_min", int, "60"),
    "HERMCP_INBOX_JOIN_WINDOW_MIN": ("inbox_join_window_min", float, "30"),
    "HERMCP_INBOX_RUN_MAX_EVENTS": ("inbox_run_max_events", int, "20"),
    "HERMCP_INBOX_WATCH_MAX_PER_KEY": ("inbox_watch_max_per_key", int, "50"),
    "HERMCP_INBOX_WATCH_TTL_HOURS": ("inbox_watch_ttl_hours", float, "24"),
}


def _central_root() -> Path:
    from hermes_constants import get_default_hermes_root

    return Path(get_default_hermes_root())


def _read_central_env(plugin_dir: Path) -> dict[str, str]:
    """Only the allow-listed keys from the central checkout's ``.env``; anything else is dropped."""
    allowed = set(_INBOX_KEYS) | {"HERMCP_PROFILES_IGNORE"}
    out: dict[str, str] = {}
    try:
        text = (plugin_dir / ".env").read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key in allowed:
            out[key] = value.strip().strip("\"'")
    return out


def _inbox_settings(env: dict[str, str], data: Path) -> SimpleNamespace:
    values: dict[str, Any] = {"data": data}
    for key, (attr, cast, default) in _INBOX_KEYS.items():
        values[attr] = cast(env.get(key, default))
    return SimpleNamespace(**values)


def _profile_ignored(profile: str, env: dict[str, str]) -> bool:
    ignored = {p.strip() for p in env.get("HERMCP_PROFILES_IGNORE", "").split(",") if p.strip()}
    return profile in ignored


def _served(profile: str, root: Path) -> bool:
    """#150 eligibility: the central gateway must record this profile as served. Unknown means no."""
    from hermcp.bridge import recorded_served_profiles

    served = recorded_served_profiles(root)
    return served is not None and profile in served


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


def register(ctx) -> None:
    """Register the single ``on_session_end`` observer for an eligible, opted-in profile."""
    try:
        from hermes_constants import get_hermes_home, profile_name_for_home

        home = Path(get_hermes_home())
        profile = profile_name_for_home(home)
        if not profile or profile == "default":
            log.info("turn emitter not registered: default profile is the producer of record")
            return
        root = _central_root()
        plugin_dir = root / "plugins" / _SHARED_PLUGIN_NAME
        shared = _load_shared(plugin_dir)  # puts the central checkout on sys.path before any hermcp import
        env = _read_central_env(plugin_dir)
        if _profile_ignored(profile, env):
            log.info("turn emitter not registered: profile is on the host ignore list")
            return
        if not _served(profile, root):
            log.info("turn emitter not registered: profile is not served by the central gateway")
            return
        if _full_plugin_enabled(home):
            log.info("turn emitter not registered: this profile also loads full hermcp")
            return
        settings = _inbox_settings(env, root / "plugin-data" / _SHARED_PLUGIN_NAME)
        settings.data.mkdir(parents=True, exist_ok=True)

        def _on_session_end(**kwargs: Any) -> None:
            try:
                from hermcp.adapters.inbox_store import get_inbox

                shared.emit_turn_end(get_inbox(settings), profile, kwargs)
            except Exception as exc:  # noqa: BLE001 - never break the turn it observes
                log.warning("turn end not appended (%s)", type(exc).__name__)

        ctx.register_hook("on_session_end", _on_session_end)
    except Exception as exc:  # noqa: BLE001 - a plugin must never break the agent
        log.warning("turn emitter not registered (%s)", type(exc).__name__)
