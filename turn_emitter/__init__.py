"""Opt-in emitter (#149): two observers that write to the central H.E.R.MCP inbox.

Enable it per profile by listing ``hermcp_turn_emitter`` in that profile's ``plugins.enabled``. It
registers two hooks and nothing else: ``on_session_end`` (settled turns) and ``subagent_stop`` (a failed
delegated worker of a workstream, #273). No tool, CLI command, socket, approval
bridge or second store. The producers are the shared ``hermcp.adapters`` modules of the
central checkout ``<default root>/plugins/hermcp``; it is imported by name only after that checkout is
on ``sys.path``, and nothing else from it is loaded.

Registration checks only that the profile is a non-default profile and the central checkout exists.
Every event is then checked again, fail closed:

- the live Hermes home still is the home captured at start and still names the same profile,
- the central service's published policy (``emitter_policy.read_authoritative``) is trusted: the writing
  service process is still alive and is the same process, the inbox path is the central one, and the
  settings and ignore list are the ones that service runs with. Profile-side environment and ``.env``
  files are never consulted for the inbox, because the central service may run with overrides the
  profile cannot see,
- the policy's ignore list does not name this profile,
- the central roster is ``known`` and lists this profile (#150); a roster that is not live yet waits, it
  does not block startup,
- this profile's own config does not also enable the full ``hermcp`` plugin (two producers).

Only the policy's values are used for the append, so the store is never opened under a guessed retention
or ``max_events``. A missing, stale or unreadable policy means no write and no prune.

An early return (no terminal flag) is not settled: nothing is written, and the native
``turn_exit_reason`` is logged so the reason is auditable. No other profile's files and no secrets are loaded.
"""
from __future__ import annotations

import logging
import re
import sys
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("hermcp_turn_emitter")

_SHARED_PLUGIN_NAME = "hermcp"
_REASON = re.compile(r"[a-z_]{1,40}")


class _Refused(Exception):
    """One eligibility check failed for one event. The message is a fixed, value-free reason."""


def _central_root() -> Path:
    from hermes_constants import get_default_hermes_root

    return Path(get_default_hermes_root())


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


def _eligible_policy(profile: str, home: Path):
    """Every runtime check for one event, re-read now. Returns the trusted policy or raises ``_Refused``."""
    from hermes_constants import get_hermes_home, profile_name_for_home

    live = Path(get_hermes_home())
    if live != home or profile_name_for_home(live) != profile:
        raise _Refused("live profile home differs from the one captured at start")
    root = _central_root()
    from hermcp.emitter_policy import PolicyError, read_authoritative

    try:
        policy = read_authoritative(root / "plugin-data" / _SHARED_PLUGIN_NAME)
    except PolicyError as exc:
        raise _Refused(str(exc)) from exc
    if profile in policy.profiles_ignore:
        raise _Refused("profile is on the central ignore list")
    from hermcp.adapters.served import served_info

    info = served_info(root)
    if info.get("status") != "known":
        raise _Refused("central roster unknown or stale")
    if profile not in (info.get("served") or []):
        raise _Refused("profile is not served by the central gateway")
    if _full_plugin_enabled(home):
        raise _Refused("this profile also loads full hermcp")
    if policy.mcp_events:
        from hermcp.adapters.context_telemetry import session_db_path

        # Only the current profile's native database in the central installation can prove this route.
        path = session_db_path(policy, profile)
        try:
            policy.mcp_events = path is not None and live.resolve() == path.parent
        except (OSError, RuntimeError):
            policy.mcp_events = False
    return policy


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
                policy = _eligible_policy(profile, home)
            except _Refused as refused:
                log.info("turn end not appended: %s", refused)
                return
            from hermcp.adapters.inbox_store import get_inbox

            shared.emit_turn_end(get_inbox(policy), profile, kwargs)
        except Exception as exc:  # noqa: BLE001 - never break the turn it observes
            log.warning("turn end not appended (%s)", type(exc).__name__)

    return _on_session_end


def _make_worker_handler(workstreams, profile: str, home: Path) -> Callable[..., None]:
    def _on_subagent_stop(**kwargs: Any) -> None:
        try:
            if kwargs.get("child_status") not in workstreams.WORKER_ERRORS:
                return
            try:
                policy = _eligible_policy(profile, home)
            except _Refused as refused:
                log.info("worker failure not appended: %s", refused)
                return
            from hermcp.adapters.inbox_store import get_inbox

            workstreams.report_failed_worker(get_inbox(policy), profile, kwargs)
        except Exception as exc:  # noqa: BLE001 - never break the delegation it observes
            log.warning("worker failure not appended (%s)", type(exc).__name__)

    return _on_subagent_stop


def register(ctx) -> None:
    """Register the two observers. Roster, policy and config are checked per event."""
    try:
        from hermes_constants import get_hermes_home, profile_name_for_home

        home = Path(get_hermes_home())
        profile = profile_name_for_home(home)
        if not profile or profile == "default":
            log.info("turn emitter not registered: default profile is the producer of record")
            return
        shared = _load_shared(_central_root() / "plugins" / _SHARED_PLUGIN_NAME)
        ctx.register_hook("on_session_end", _make_handler(shared, profile, home))
        from hermcp.adapters import workstream_events

        ctx.register_hook("subagent_stop", _make_worker_handler(workstream_events, profile, home))
    except Exception as exc:  # noqa: BLE001 - a plugin must never break the agent
        log.warning("turn emitter not registered (%s)", type(exc).__name__)
