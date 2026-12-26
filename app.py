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


def _build_reject_sink(s: Settings):
    """Bounded categorical sink for rejected events/subscribe: shape facts only, no request values.

    Writes one compact JSONL line per rejection to ``<data>/events-reject.jsonl``. Verbosity is
    capped at ``s.events_reject_diag_per_min`` records per wall-clock minute; further rejects in the
    same minute are dropped (a later reject is not lost, only coalesced). Never raises into the
    caller: a diagnostic must not change auth, validation or the returned error.
    """
    from .adapters import mcp_events_diag as diag

    path = Path(s.data) / "events-reject.jsonl"
    lock = threading.Lock()
    state = {"minute": -1, "count": 0}

    def sink(principal, params, exc) -> None:
        now = time.time()
        minute = int(now // 60)
        with lock:
            if minute != state["minute"]:
                state["minute"], state["count"] = minute, 0
            if state["count"] >= s.events_reject_diag_per_min:
                return
            state["count"] += 1
            key_id = getattr(principal, "id", None)
            rec = {
                "ts": round(now, 3),
                "method": "events/subscribe",
                "reason": diag.categorise(str(exc)),
                "error_type": type(exc).__name__,   # ValueError | PermissionError: not a value
                # Who, categorically: key id is a public identifier, not a secret. No name/token.
                "key_id": (str(key_id)[:16] or None) if key_id is not None else None,
                "shape": diag.shape(params),
            }
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                new = not path.exists()
                with open(path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
                if new:
                    path.chmod(0o600)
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
    extra_auth, extra_routes = None, None
    try:  # phase 3: OAuth 2.1 provider
        from .oauth import build_oauth
        extra_auth, extra_routes = build_oauth(s, keystore)
    except ModuleNotFoundError as exc:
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
                     events_service=events_service, delivery_worker=delivery_worker)
