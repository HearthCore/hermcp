"""hermcp — H.E.R.MCP: remote MCP server for the Hermes control surface.

Hermes loads this package's public SDK declaration (``plugin``), which registers the ``hermes hermcp`` CLI,
a setup skill and gateway observers. The server runs separately: ``python -m hermcp serve``.
"""
__version__ = "0.2.3"

from pathlib import Path

try:  # the SDK ships with Hermes; the standalone server must run without it
    from hermes_sdk import Plugin, approval, gateway, turn
except ModuleNotFoundError:  # pragma: no cover - exercised by the no-SDK tests
    # Outside a Hermes runtime there is no plugin host to register with, so the
    # SDK declaration is absent instead of fatal: `python -m hermcp serve` must
    # still import this package and serve the Ledger on its own.
    Plugin = approval = gateway = turn = None

from .native_cli import declare_cli

plugin = Plugin() if Plugin is not None else None


def _start_bridge(**_kw) -> None:
    """Agent half: publish this gateway's pending approvals on a 0600 AF_UNIX socket (see bridge.py).

    One socket per process, in the process's own home. A multiplex gateway (one process serving every
    profile) therefore publishes its single socket in the default home, and that socket holds every
    profile's approvals — the standalone hermcp server detects that case and filters by the session
    key's profile namespace (see bridge.resolve / bridge.profile_of_session_key). Nothing to do here.
    """
    try:
        from . import bridge
        from hermes_constants import get_hermes_home  # type: ignore[import-not-found]
        bridge.start(get_hermes_home())
    except Exception:  # noqa: BLE001 - a plugin must never break the gateway
        import logging
        logging.getLogger("hermcp").exception("approvals bridge not started")


_watcher_lock = None
_watcher = None
WATCH_INTERVAL_S = 1.0
WATCH_TIMEOUT_S = 600.0


def _is_gateway_process(home) -> bool:
    """True once THIS process is the running gateway: gateway_state.json names our pid and says running.

    A CLI/TUI process that merely loads the plugin never matches, so it never opens the socket."""
    import json
    import os
    try:
        st = json.loads((Path(home) / "gateway_state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(st, dict) and st.get("pid") == os.getpid() and st.get("gateway_state") == "running"


def _watch_for_gateway(home, interval: float = WATCH_INTERVAL_S, timeout: float = WATCH_TIMEOUT_S) -> bool:
    """Wait (bounded) until this process is the running gateway, then start the bridge. Returns True if started.

    Plugins load before the gateway is up (``gateway.run`` is not imported yet) and api_server runs never fire
    ``pre_gateway_dispatch``, so without this the socket only appeared after a Telegram/mail message."""
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _is_gateway_process(home):
            _start_bridge()      # idempotent (bridge.start), never raises
            return True
        time.sleep(interval)
    return False


def _ensure_gateway_watcher() -> None:
    """Start the one-shot watcher thread (idempotent, daemon, fail-open)."""
    global _watcher, _watcher_lock
    import threading
    if _watcher_lock is None:
        _watcher_lock = threading.Lock()
    with _watcher_lock:
        if _watcher is not None and _watcher.is_alive():
            return
        try:
            from hermes_constants import get_hermes_home  # type: ignore[import-not-found]
            home = get_hermes_home()
        except Exception:  # noqa: BLE001 - not inside Hermes: nothing to watch
            return
        _watcher = threading.Thread(target=lambda: _watch_for_gateway(home), name="hermcp-bridge-watch", daemon=True)
        _watcher.start()



# The SDK is the sole native entrypoint. Keep the existing observers' logic and
# redaction; translate only the typed payload fields they actually consume.


def _approval_payload(event) -> dict:
    fields = ("session_key", "surface", "command", "description", "pattern_key",
              "pattern_keys", "session_id", "turn_id", "tool_call_id", "tool_name",
              "coalesced", "request_id")
    return {key: getattr(event, key) for key in fields}


def _approval_requested(_ctx, event) -> None:
    from .approvals_hook import handle_pre_approval_request

    handle_pre_approval_request(**_approval_payload(event))


def _approval_resolved(_ctx, event) -> None:
    from .approvals_hook import handle_post_approval_response

    # The public ApprovalReported snapshot does not provide user/chat IDs.
    # Never infer them from the session key or a free-text source.
    handle_post_approval_response(**_approval_payload(event), choice=event.choice)


def _turn_ended(_ctx, event) -> None:
    from .adapters.session_events import handle_turn_end

    handle_turn_end(session_id=event.session_id, task_id=event.task_id,
                    turn_id=event.turn_id, platform=event.platform,
                    completed=event.completed, failed=event.failed,
                    interrupted=event.interrupted)


def _gateway_dispatch(_ctx, _event) -> None:
    # Only the actual gateway process can host its approvals bridge.
    # The watcher checks the process PID against gateway_state.json before
    # binding, including when a plugin is delivered events out of process.
    _ensure_gateway_watcher()


def _activate(_ctx) -> None:
    # Do not open the bridge just because plugin code was imported or probed.
    # The bounded watcher starts it only once this PID is the running gateway.
    _ensure_gateway_watcher()


if plugin is not None:
    # Registration requires a host. Without the SDK this package is the plain
    # standalone server: the handlers above stay defined (and importable) but
    # nothing is registered, because there is nothing to register them with.
    plugin.on(approval.requested)(_approval_requested)
    plugin.on(approval.resolved)(_approval_resolved)
    plugin.on(turn.end)(_turn_ended)
    plugin.on(gateway.before_dispatch)(_gateway_dispatch)
    plugin.setup(_activate)
    plugin.skill("setup", "skills/setup/SKILL.md",
                 description="Guide a human through secure H.E.R.MCP installation and setup.")
    declare_cli(plugin)
