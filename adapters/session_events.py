"""Session-turn events (#130): one exact ``{profile, session_id}`` selector, one settled turn per event.

Source of truth is the existing Inbox/Ledger. The producer appends through
``Inbox.append_typed_event`` inside the ledger's own transaction, so the persisted event identity,
the observation time and the outbox fan-out are the ledger's, not a second store's.

What a turn is here: the turn Hermes actually finished and showed in a session, whoever started it.
The hook is ``on_session_end`` (``agent/turn_finalizer.py``, with the early-return/exception fallback in
``agent/turn_observer_lifecycle.py``). It fires once per turn with ``session_id``, ``turn_id`` and the
``completed`` / ``failed`` / ``interrupted`` flags -- for a typed message, for an API request, and for a
turn a native Kanban return woke. ``post_llm_call`` is not used: it skips interrupted turns and carries
no status. The run watcher is deliberately not used: it only knows runs
that a ``chat_send`` started, and a follow-up turn started by a Kanban notification is exactly the
case this slice has to cover.

Payload is minimal and redacted by construction: identifiers, the terminal status, the settled time
and -- only when the ledger already holds one for the same run -- the run's existing safe summary.
No assistant text, no reasoning, no tool arguments, no user message ever enters this module's payload.
"""
from __future__ import annotations

import logging
import re
import sys
import time
from typing import Any

from .inbox_store import clean_text, get_inbox
from ..toolsets import holds

log = logging.getLogger("hermcp.session_events")


def _shared():
    """The shared primitives module, resolved at call time.

    ``mcp_events`` installs this module's registrations at its own import end. Importing it here at
    module top would race a half-initialised module whenever this one is imported first, so the
    already-loaded module is looked up instead of imported.
    """
    # Relative to this package: Hermes' plugin loader imports it as ``hermes_plugins.hermcp``, not ``hermcp``.
    return sys.modules[f"{__package__}.mcp_events"]

SESSION_TURN_SETTLED = "hermes.session.turn.settled"
# A turn that finished has one of these; anything else is not a settled turn.
TURN_STATUS = ("completed", "failed", "interrupted", "cancelled")
MAX_SUMMARY = 200

# Hermes session ids: a local session is ``local-<hex>``, a messaging session is ``agent:<profile>:...``.
# Both are opaque to this module; only the shape is checked so a selector cannot smuggle a pattern.
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._-]{0,255}")
_PROFILE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

PAYLOAD_FIELDS = frozenset({"profile", "session_id", "run_id", "turn_id", "status", "timestamp", "summary"})


def _identifier(value: Any, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def validate_session_selector(keys: dict) -> bool:
    """Exact ``{profile, session_id}``; no optional key, so the key set must match exactly.

    The shared ``validated_selector`` only requires the declared keys to be *present* (a kind may
    add its own optional filter key), so this validator is the sole guard against an undeclared key.
    """
    return (isinstance(keys, dict) and set(keys) == {"profile", "session_id"}
            and _identifier(keys["profile"], _PROFILE_ID) and _identifier(keys["session_id"], _SESSION_ID))


def validate_payload(payload: dict) -> bool:
    """Minimal, closed payload: no extra field can ride along, and no field may carry free text.

    ``summary`` is the one optional field and it is only ever the ledger's own redacted summary for
    the same run (see :func:`_safe_summary`); it is capped and single-line so a caller cannot use it
    as a channel for output text.
    """
    if not isinstance(payload, dict) or not set(payload) <= PAYLOAD_FIELDS:
        return False
    if not {"profile", "session_id", "run_id", "turn_id", "status", "timestamp"} <= set(payload):
        return False
    if not (_identifier(payload["profile"], _PROFILE_ID) and _identifier(payload["session_id"], _SESSION_ID)
            and _identifier(payload["run_id"], _SESSION_ID) and _identifier(payload["turn_id"], _SESSION_ID)):
        return False
    if payload["status"] not in TURN_STATUS or not isinstance(payload["timestamp"], str):
        return False
    if "summary" in payload:
        summary = payload["summary"]
        if not isinstance(summary, str) or not summary or len(summary) > MAX_SUMMARY or "\n" in summary:
            return False
    return True


def _safe_summary(inbox, run_id: str) -> str | None:
    """The ledger's existing summary for this run, when it has one. Read-only, bounded, best effort.

    Only a row the ledger already wrote is reused (a terminal run event of the same run), so nothing
    new is derived from output text here. A missing row simply means no summary field.

    ``Inbox.terminal_event`` currently selects only ``id, run_id, profile, kind``, so on today's
    ledger this returns ``None`` and the optional field is simply absent -- which the contract allows.
    Widening that SELECT is a shared-file change owned by the integration owner, not this slice; the
    code below already uses the summary the moment the row carries one.
    """
    try:
        row = inbox.terminal_event(run_id)
    except Exception:  # noqa: BLE001 - a summary is optional; never fail the event for it
        return None
    if not isinstance(row, dict):
        return None
    summary = clean_text(str(row.get("summary") or ""))[:MAX_SUMMARY]
    return summary or None


def settled_payload(*, profile: str, session_id: str, run_id: str, turn_id: str, status: str,
                    settled_at: float, summary: str | None = None) -> dict:
    """Build the exact payload; raises ``ValueError`` instead of emitting anything invalid."""
    if status not in TURN_STATUS:
        raise ValueError("Turn is not settled")
    payload = {"profile": profile, "session_id": session_id, "run_id": run_id, "turn_id": turn_id,
               "status": status,
               "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(settled_at))}
    if summary:
        payload["summary"] = summary
    if not validate_payload(payload):
        raise ValueError("Invalid session turn payload")
    return payload


def emit_settled_turn(inbox, *, profile: str, session_id: str, run_id: str, turn_id: str, status: str,
                      settled_at: float | None = None, summary: str | None = None,
                      context_snapshot: dict | None = None) -> str | None:
    """Append one settled-turn event through the ledger. Returns its stable event id, or None.

    ``identity`` is the turn: retries of the same turn (a hook fired twice, a resumed finalize) map to
    the same ``eventId`` and the ledger's dedupe drops the duplicate instead of replaying it.
    """
    if not (_identifier(profile, _PROFILE_ID) and _identifier(session_id, _SESSION_ID)
            and _identifier(run_id, _SESSION_ID) and _identifier(turn_id, _SESSION_ID)):
        raise ValueError("Invalid session turn identity")
    at = time.time() if settled_at is None else settled_at
    payload = settled_payload(profile=profile, session_id=session_id, run_id=run_id, turn_id=turn_id,
                              status=status, settled_at=at,
                              summary=summary if summary is not None else _safe_summary(inbox, run_id))
    return inbox.append_typed_event(name=SESSION_TURN_SETTLED, identity=f"{session_id}:{turn_id}",
                                    observed_at=at, selectors={"session_turn": {"profile": profile,
                                                                               "session_id": session_id}},
                                    payload=payload, context_snapshot=context_snapshot)


def authorize_subscribe(inbox, key, keys: dict, event_types, now: float) -> bool:
    """Subscribe-time authorization: the key must hold `sessions` and may see that exact profile.

    Session turns are not owned per run (a turn may start from a Kanban wake, a cron or a person), so
    ownership is the profile scope the key already carries -- narrowed by the sessions toolset, which
    is what the turns belong to (issue #159). The selector stays exact: one profile, one session.
    """
    if not holds(key.scopes, "sessions"):
        return False
    if not validate_session_selector(keys):
        return False
    if not all(t == SESSION_TURN_SETTLED for t in event_types):
        return False
    return key.scopes.profile_allowed(keys["profile"])


def authorize_delivery(inbox, key, keys: dict, event_name: str, payload: dict, now: float) -> bool:
    """Delivery-time authorization under the admission lock: bounded local reads only.

    Rechecks the current key's profile scope, the sessions toolset and that the payload really
    belongs to this selector, so a narrowed key or a mismatched event cannot be delivered.
    """
    if not holds(key.scopes, "sessions"):
        return False
    if event_name != SESSION_TURN_SETTLED or not validate_session_selector(keys) or not validate_payload(payload):
        return False
    if payload["profile"] != keys["profile"] or payload["session_id"] != keys["session_id"]:
        return False
    return key.scopes.profile_allowed(keys["profile"])


def _definition():
    mcp_events = _shared()
    identifier = {"type": "string", "minLength": 1, "maxLength": 256}
    schema = {
        "description": "A Hermes session finished and showed a turn, including turns a native Kanban "
                       "return started. One exact profile and session; no output text.",
        "inputSchema": {"type": "object", "properties": {"profile": identifier, "session_id": identifier},
                        "required": ["profile", "session_id"], "additionalProperties": False},
        "payloadSchema": {"type": "object", "properties": {
            "profile": identifier, "session_id": identifier, "run_id": identifier, "turn_id": identifier,
            "status": {"type": "string", "enum": list(TURN_STATUS)}, "timestamp": {"type": "string"},
            "summary": {"type": "string", "maxLength": MAX_SUMMARY}},
            "required": ["profile", "session_id", "run_id", "turn_id", "status", "timestamp"],
            "additionalProperties": False},
    }
    return mcp_events.SelectorDefinition(
        frozenset({"profile", "session_id"}),
        validate_session_selector,
        authorize_subscribe,
        authorize_delivery,
        {SESSION_TURN_SETTLED: mcp_events.EventDefinition(schema, validate_payload)},
    )


def registrations() -> dict:
    """The shared ``SELECTORS`` entries this slice owns (module-load data only, no side effects)."""
    return {"session_turn": _definition()}


# -- Hermes hook (registered once in __init__.py:register) ------------------------------------------

def _hook_settings():
    """The hermcp settings of the gateway's own home, or None when this process cannot serve one."""
    try:
        from ..settings import load_settings
        return load_settings(strict=False)
    except Exception:  # noqa: BLE001 - a plugin must never break the agent
        log.debug("session turn events: settings unavailable", exc_info=True)
        return None


def _profile_name() -> str | None:
    """The profile this gateway process serves, from the home Hermes itself resolved.

    ``profile_name_for_home`` is Hermes' own answer (the root home is ``default``); a home it cannot
    name is no reason to guess, so the event is skipped instead.
    """
    try:
        from hermes_constants import get_hermes_home, profile_name_for_home  # type: ignore[import-not-found]
        return profile_name_for_home(get_hermes_home())
    except Exception:  # noqa: BLE001 - outside Hermes there is no profile to name
        log.debug("session turn events: profile unavailable", exc_info=True)
        return None


def turn_end_identity(kwargs: dict) -> tuple[str, str] | None:
    """The exact ``(session_id, turn_id)`` of a finished turn, or None when the call names no turn.

    Lifecycle calls without a turn (the CLI and TUI shutdown paths) and subagent turns settle no
    session turn that a subscriber should see, so they yield None.
    """
    session_id, turn_id = kwargs.get("session_id"), kwargs.get("turn_id")
    if not (isinstance(session_id, str) and session_id and isinstance(turn_id, str) and turn_id):
        return None
    if kwargs.get("platform") == "subagent":
        return None
    return session_id, turn_id


def turn_end_status(kwargs: dict) -> str | None:
    """Terminal status by precedence interrupted > failed > completed; None when no flag is set.

    A turn that set none of the three flags (an early return that never finished) is not settled.
    """
    if kwargs.get("interrupted") is True:
        return "interrupted"
    if kwargs.get("failed") is True:
        return "failed"
    if kwargs.get("completed") is True:
        return "completed"
    return None


def emit_turn_end(inbox, profile: str, kwargs: dict, *, settled_at: float | None = None,
                  context_snapshot: dict | None = None) -> str | None:
    """Append one settled turn from an ``on_session_end`` call. Metadata only: no summary, no text."""
    identity = turn_end_identity(kwargs)
    status = turn_end_status(kwargs) if identity else None
    if identity is None or status is None:
        return None
    session_id, turn_id = identity
    task_id = kwargs.get("task_id")
    run_id = task_id if isinstance(task_id, str) and task_id else turn_id
    return emit_settled_turn(inbox, profile=profile, session_id=session_id, run_id=run_id, turn_id=turn_id,
                             status=status, settled_at=settled_at, summary="", context_snapshot=context_snapshot)


def handle_turn_end(**kwargs) -> None:
    """``on_session_end`` observer for the full plugin: append one settled-turn event. Fail-open."""
    try:
        if turn_end_identity(kwargs) is None or turn_end_status(kwargs) is None:
            return
        profile = _profile_name()
        if profile is None:
            return
        settings = _hook_settings()
        if settings is None:
            return
        box = get_inbox(settings)
        snapshot = None
        at = time.time()
        if getattr(settings, "mcp_events", False) and turn_end_status(kwargs) == "completed":
            try:
                from hermes_constants import get_hermes_home
                from ..keys import KeyStore
                from .context_events import Capture

                snapshot = Capture(settings, box, KeyStore(settings.data / "keys.json"), remaining=1).turn(
                    profile, kwargs["session_id"], actual_home=get_hermes_home(), model=kwargs.get("model"))
            except Exception:  # noqa: BLE001
                pass
        emit_turn_end(box, profile, kwargs, settled_at=at, context_snapshot=snapshot)
    except Exception as exc:  # noqa: BLE001 - an observer never breaks the turn it observes
        log.warning("session turn event not appended (%s)", type(exc).__name__)


def register_hooks(ctx) -> bool:
    """Attach the one turn-end observer. Returns True when the hook is registered."""
    try:
        ctx.register_hook("on_session_end", handle_turn_end)
        return True
    except Exception:  # noqa: BLE001
        log.exception("session turn hook not registered")
        return False


__all__ = ["SESSION_TURN_SETTLED", "TURN_STATUS", "emit_settled_turn", "emit_turn_end", "handle_turn_end",
           "register_hooks", "registrations", "turn_end_identity", "turn_end_status", "validate_payload",
           "validate_session_selector"]

