"""Wiring: settings + key store + audit + registry -> ASGI app."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from .audit import AuditLog
from .keys import KeyStore
from .registry import install_meta_tools
from .server import HermcpApp
from .settings import Settings, load_settings

# Retention bound for the rejected-subscribe diagnostic: the file never holds more than this many
# newest lines, so it cannot grow without limit on a noisy or hostile client.
EVENTS_REJECT_MAX_LINES = 500


def _build_reject_sink(s: Settings):
    """Bounded categorical sink for rejected events/subscribe: shape facts only, no identifiers.

    Writes one compact JSONL line per rejection to ``<data>/events-reject.jsonl`` (0600). Every field
    is categorical: a closed ``reason`` enum, a closed ``error_type`` enum, and boolean/type-label
    shape facts. No key id, name, hash or alias is written or derived -- the record carries no
    identity at all. Verbosity is capped at ``s.events_reject_diag_per_min`` records per wall-clock
    minute (a pure time bucket, no per-caller state, nothing persisted), and the file is trimmed to
    ``EVENTS_REJECT_MAX_LINES`` newest lines so retention stays bounded. Never raises into the caller:
    a diagnostic must not change auth, validation or the returned error.
    """
    from .adapters import mcp_events_diag as diag

    path = Path(s.data) / "events-reject.jsonl"
    lock = threading.Lock()
    # Transient, in-memory only: counts records within the current wall-clock minute. Never written.
    state = {"minute": -1, "count": 0}
    # Closed enum: only two rejection classes reach here; anything else is labelled "other".
    error_label = {"ValueError": "value_error", "PermissionError": "permission_error"}

    def _trim() -> None:
        """Keep only the newest EVENTS_REJECT_MAX_LINES lines; best-effort, never raises."""
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        if len(lines) > EVENTS_REJECT_MAX_LINES:
            keep = lines[-EVENTS_REJECT_MAX_LINES:]
            tmp = path.with_suffix(".tmp")
            try:
                tmp.write_text("\n".join(keep) + "\n", encoding="utf-8")
                tmp.chmod(0o600)
                tmp.replace(path)
            except OSError:
                pass

    def sink(principal, params, exc) -> None:
        now = time.time()
        minute = int(now // 60)
        with lock:
            if minute != state["minute"]:
                state["minute"], state["count"] = minute, 0
            if state["count"] >= s.events_reject_diag_per_min:
                return
            state["count"] += 1
            rec = {
                "ts": round(now, 3),
                "method": "events/subscribe",
                "reason": diag.categorise(str(exc)),
                "error_type": error_label.get(type(exc).__name__, "other"),
                "shape": diag.shape(params),
            }
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                new = not path.exists()
                with open(path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                if new:
                    path.chmod(0o600)
                _trim()
            except OSError:
                pass

    return sink


def build_registry():
    from . import tools
    reg = tools.load_all()
    if "hermes_call" not in reg.tools:
        install_meta_tools(reg)
    return reg


def create_app(settings: Settings | None = None) -> HermcpApp:
    s = settings or load_settings()
    audit = AuditLog(s.data / "audit.jsonl")
    keystore = KeyStore(s.data / "keys.json")
    reg = build_registry()
    extra_auth, extra_routes, provider = None, None, None
    try:  # phase 3: OAuth 2.1 provider
        from .oauth import build_oauth
        extra_auth, extra_routes, provider = build_oauth(s, keystore)
    except ModuleNotFoundError as exc:
        if exc.name != f"{__package__}.oauth":
            raise
    if provider is None and s.ledger and s.ledger_sso_enabled:
        try:
            from .oauth import build_oidc_provider
            provider = build_oidc_provider(s, keystore)
        except ModuleNotFoundError as exc:      # no MCP SDK: the Ledger SSO stays off, key path works
            if exc.name != f"{__package__}.oauth":
                raise
    events_service = delivery_worker = None
    if s.mcp_events and s.inbox_watcher:
        from .adapters.inbox_store import get_inbox
        from .adapters.mcp_events_service import EventsService
        from .adapters.mcp_events_worker import DeliveryWorker
        inbox = get_inbox(s)
        on_reject = _build_reject_sink(s) if s.events_reject_diag else None
        events_service = EventsService(inbox, keystore, on_reject=on_reject)
        delivery_worker = DeliveryWorker(inbox, keystore, settings=settings)
    return HermcpApp(s, keystore, reg, audit, extra_auth=extra_auth, extra_routes=extra_routes,
                     events_service=events_service, delivery_worker=delivery_worker, oauth=provider)
