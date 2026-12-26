"""Optional, immutable event-time context observations; never a separate fan-out or source."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import context_telemetry as CT
from .subscriptions import revalidate_key
from ..settings import ignored_profiles
from ..toolsets import holds

RUN_EVENT = "hermes.run.settled"
TURN_EVENT = "hermes.session.turn.settled"
WORKSTREAM_EVENT = "hermes.workstream.updated"
CRON_EVENT = "hermes.cron.run.settled"
KANBAN_EVENT = "hermes.kanban.task.status_changed"
SUPPORTED = frozenset({RUN_EVENT, WORKSTREAM_EVENT, CRON_EVENT})
MAX_SNAPSHOT_BYTES = 2048
MAX_CAPTURE_PER_TICK = 5
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,256}\Z")
_NUMBER_FIELDS = ("used_tokens", "window_tokens", "compaction_remaining_tokens",
                  "cache_remaining_seconds", "cache_ttl_seconds", "api_call_count")
_TIME_FIELDS = ("as_of", "cache_native_guaranteed_until", "cache_native_estimated_until", "cache_last_touch_at")
_FIELDS = frozenset((*_NUMBER_FIELDS, *_TIME_FIELDS, "phase", "profile", "session_id", "source", "route",
                     "utilization_pct", "cache_state", "cache_native_window_state", "cache_confidence", "cache_account_binding", "reuse_hint", "api_call_count_scope"))


def session_permission(scopes, profile, settings=None) -> bool:
    # sessions_get is a profile-aware read tool; this is its static scope boundary, without importing
    # or building a second registry in the gateway hook process.
    try:
        return bool(profile not in ignored_profiles() and profile not in getattr(settings, "profiles_ignore", ())
                    and scopes.profile_allowed(profile) and holds(scopes, "sessions")
                    and "sessions_get" not in scopes.deny_tools)
    except Exception:  # noqa: BLE001
        return False


def _timestamp(value: Any) -> bool:
    if not isinstance(value, str) or len(value) > 40 or not value.endswith("Z"):
        return False
    try:
        return CT._number(datetime.fromisoformat(value).timestamp()) is not None
    except (ValueError, OverflowError, OSError):
        return False


# The advertised optional per-event argument (``mcp_events.OPT_IN_KEY``) on the events above: a
# boolean request option, not a selector key. Absent or false means no snapshot; anything else is
# refused at subscribe instead of being coerced.
OPT_IN_ARGUMENT_SCHEMA = {"type": "boolean",
                          "description": "Include an optional bounded settled context snapshot; "
                                         "requires sessions permission for the event's profile."}


def snapshot_schema() -> dict:
    nullable_number = {"type": ["integer", "null"], "minimum": 0}
    nullable_timestamp = {"type": ["string", "null"], "format": "date-time"}
    return {"type": "object", "additionalProperties": False, "required": sorted(_FIELDS), "properties": {
        **{k: nullable_number for k in _NUMBER_FIELDS}, **{k: nullable_timestamp for k in _TIME_FIELDS},
        "profile": {"type": "string", "maxLength": 64}, "session_id": {"type": "string", "maxLength": 256},
        "phase": {"const": "settled"}, "source": {"enum": ["provider_usage", "provider_usage_plus_estimate"]},
        "route": {"type": "object", "additionalProperties": False, "required": ["provider", "model", "source"],
                  "properties": {"provider": {"type": "string"}, "model": {"type": "string"},
                                 "source": {"const": "last_provider_reading"}}},
        "utilization_pct": {"type": ["number", "null"], "minimum": 0},
        "cache_state": {"enum": ["potentially_warm", "unknown"]},
        "cache_native_window_state": {"enum": ["warm", "potentially_warm", "cold", "unknown"]},
        "cache_confidence": {"enum": ["proven", "declared", "assumed", "unknown"]},
        "cache_account_binding": {"const": "unavailable"},
        "reuse_hint": {"type": "null"},
        "api_call_count_scope": {"enum": ["session_cumulative", None]}}}


def validated_snapshot(snapshot: Any) -> dict | None:
    """Closed optional data contract. Unknown/malformed values omit enrichment, never the base event."""
    if (not isinstance(snapshot, dict) or set(snapshot) != _FIELDS or snapshot["phase"] != "settled"
            or not isinstance(snapshot["profile"], str) or not CT.PROFILE_RE.fullmatch(snapshot["profile"])
            or not isinstance(snapshot["session_id"], str) or not _ID.fullmatch(snapshot["session_id"])
            or snapshot["source"] not in CT._SOURCES or not _timestamp(snapshot["as_of"])):
        return None
    if any(snapshot[k] is not None and CT._integer(snapshot[k]) is None for k in _NUMBER_FIELDS):
        return None
    if any(snapshot[k] is not None and not _timestamp(snapshot[k]) for k in _TIME_FIELDS):
        return None
    route = snapshot["route"]
    if (not isinstance(route, dict) or set(route) != {"provider", "model", "source"}
            or route["source"] != "last_provider_reading"
            or not CT._label(route["model"]) or not CT._label(route["provider"])):
        return None
    pct = snapshot["utilization_pct"]
    if pct is not None and (type(pct) not in (int, float) or pct < 0 or not CT.math.isfinite(pct)):
        return None
    if (snapshot["cache_state"] not in ("potentially_warm", "unknown")
            or snapshot["cache_native_window_state"] not in ("warm", "potentially_warm", "cold", "unknown")
            or snapshot["cache_confidence"] not in CT._CONFIDENCES
            or snapshot["cache_account_binding"] != "unavailable"
            or snapshot["reuse_hint"] is not None
            or snapshot["api_call_count_scope"] not in (None, "session_cumulative")):
        return None
    if len(json.dumps(snapshot, ensure_ascii=False, allow_nan=False).encode()) > MAX_SNAPSHOT_BYTES:
        return None
    return snapshot


def encode_snapshot(snapshot) -> str | None:
    try:
        valid = validated_snapshot(snapshot)
        return json.dumps(valid, separators=(",", ":"), ensure_ascii=False, allow_nan=False) if valid else None
    except (TypeError, ValueError, OverflowError):
        return None


def delivery_snapshot(raw, *, name: str, payload: dict, session_id: str | None) -> dict | None:
    """Validate metadata against the persisted source's base event. No reads at delivery."""
    if name == KANBAN_EVENT or name not in SUPPORTED or not isinstance(raw, str) or len(raw.encode()) > MAX_SNAPSHOT_BYTES:
        return None
    try:
        snap = validated_snapshot(json.loads(raw))
        if not snap or snap["profile"] != payload.get("profile"):
            return None
        if name == WORKSTREAM_EVENT:
            return snap if payload.get("member_kind") == "run" else None
        expected = session_id if name == RUN_EVENT else payload.get("session_id")
        return snap if expected == snap["session_id"] else None
    except (ValueError, TypeError, OverflowError):
        return None


class Capture:
    """Per existing watcher pass (or synchronous hook) bounded capture; only current opt-ins are read."""

    def __init__(self, settings, box, keystore, *, remaining=MAX_CAPTURE_PER_TICK, clock=time.time):
        self.settings, self.box, self.keystore = settings, box, keystore
        self.remaining, self.clock = remaining, clock
        self.checks = MAX_CAPTURE_PER_TICK * 4

    def _interested(self, selectors, profile, *, owner=None, db=None) -> bool:
        if not self.settings.mcp_events or self.keystore is None or self.remaining <= 0 or self.checks <= 0:
            return False
        self.checks -= 1
        for sub in self.box.context_subscriptions(selectors, now=self.clock(), db=db):
            if owner is not None and sub["owner_key_id"] != owner:
                continue
            key = revalidate_key(sub, self.keystore, now=self.clock())
            if key is None or not session_permission(key.scopes, profile, self.settings):
                continue
            if sub["selector_kind"] == "cron_job" and not holds(key.scopes, "cron"):
                continue
            return True
        return False

    def _snapshot(self, profile, sid, *, generation=None, model=None, provider=None):
        self.remaining -= 1
        view = CT.Reader(self.settings, now=self.clock(), generation=generation, allow_ended=True).read(profile, sid)
        if (not view or view["used_tokens"] is None or (model and view["route"]["model"] != model)
                or (provider and view["route"]["provider"] != provider)):
            return None
        return validated_snapshot({**CT.compact(view, phase="settled"), "profile": profile, "session_id": sid})

    def _generation(self, profile, sid, *, request_id, principal_id, admission_id=None, generation=None):
        path = CT.session_db_path(self.settings, profile)
        if path is None or not path.is_file():
            return None
        CT.ensure_hermes_importable()
        from persistence_assembly import open_persistence_reader

        with open_persistence_reader(path, patience_s=0.15, record_init_error=False) as store:
            rows = store.admissions.match(principal_id=principal_id, request_id=request_id)
            if len(rows) != 1:
                return None
            row = rows[0]
            if (row.target_session_id != sid or row.status != "terminal" or type(row.generation) is not int
                    or (admission_id is not None and row.admission_id != admission_id)
                    or (generation is not None and row.generation != generation)):
                return None
            return row.generation

    def run(self, watch, status):
        """Exact terminal GET and native settled generation. Old/watch-requested ids are not proof."""
        try:
            profile, rid, owner = watch["profile"], watch["run_id"], watch["key_id"]
            sid = status.get("session_id")
            generation, admission = status.get("execution_generation"), status.get("admission_id")
            if (status.get("run_id") != rid or not isinstance(sid, str) or not sid
                    or type(generation) is not int or not isinstance(admission, str) or not admission):
                return None
            sid = CT.run_session_id(self.box, profile, rid, owner, observed=sid)
            if not sid:
                return None
            selectors = [("run", {"profile": profile, "run_id": rid}, RUN_EVENT)]
            proof = self.box.ws_session_admission(profile, rid)
            if proof and proof.get("session_proof") and proof["session_id"] == sid and proof["owner_key_id"] == owner:
                selectors.append(("workstream", {"workstream_id": proof["workstream_id"]}, WORKSTREAM_EVENT))
            if not self._interested(selectors, profile, owner=owner):
                return None
            if self._generation(profile, sid, request_id=rid, principal_id="api",
                                admission_id=admission, generation=generation) != generation:
                return None
            runtime = status.get("runtime")
            if not isinstance(runtime, dict) and isinstance(status.get("usage"), dict):
                runtime = status["usage"].get("runtime")
            model = runtime.get("model") if isinstance(runtime, dict) else None
            provider = runtime.get("provider") if isinstance(runtime, dict) else None
            return self._snapshot(profile, sid, generation=generation, model=model, provider=provider)
        except Exception:  # noqa: BLE001
            return None

    def cron(self, profile, home, payload, *, db=None):
        """Exact cron source admission and generation; no timer/history guess for script-only runs."""
        try:
            path = CT.session_db_path(self.settings, profile)
            sid = payload.get("session_id")
            if path is None or path.parent.resolve() != Path(home).resolve() or not sid:
                return None
            selectors = [("cron_job", {"profile": profile, "job_id": payload["job_id"]}, CRON_EVENT)]
            if not self._interested(selectors, profile, db=db):
                return None
            from persistence.authority.bindings import cron_request_id
            from persistence.authority.vocabulary import CRON_PRINCIPAL_ID
            generation = self._generation(profile, sid, request_id=cron_request_id(payload["job_id"], payload["run_id"]),
                                          principal_id=CRON_PRINCIPAL_ID)
            return self._snapshot(profile, sid, generation=generation) if generation is not None else None
        except Exception:  # noqa: BLE001
            return None
