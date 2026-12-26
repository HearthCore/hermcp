"""Read-only, bounded native session context observations (#197).

Uses the configured instance's own persistence reader and Hermes' native anchor/clock
readers. No inference, credential resolution, catalog refresh, new polling or tokenizer.
A persisted observation is not the state of a future request; no guessed compaction trigger.
"""
from __future__ import annotations

import math
from contextlib import closing
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote

from ..registry import PROFILE_RE
from ..redact import redact_text
from .common import ensure_hermes_importable

MAX_SESSIONS = 20
MAX_MESSAGES = 1000
MAX_BYTES = 2_000_000
MAX_TOTAL_MESSAGES = 4000
MAX_TOTAL_BYTES = 4_000_000
MAX_TOKEN_COUNT = 10**15
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/+ -]{0,127}\Z")
_CONFIDENCES = {"proven", "declared", "assumed", "unknown"}
_SOURCES = {"provider_usage", "provider_usage_plus_estimate"}
# A schema property shared by optional existing views, not a new tool.
INCLUDE_CONTEXT = {"type": "boolean", "default": False,
                   "description": "Include bounded native context/cache observations when authorized and available."}


def _integer(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= MAX_TOKEN_COUNT else None


def _number(value: Any) -> float | None:
    return float(value) if type(value) in (float, int) and math.isfinite(value) and 0 < value < 253402300800 else None


def _iso(value: Any) -> str | None:
    stamp = _number(value)
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z") if stamp else None


def _label(value: Any) -> str | None:
    # Provider/model labels only; never URLs, query strings, credentials or arbitrary mappings.
    return value if (isinstance(value, str) and _LABEL.fullmatch(value) and "://" not in value
                     and redact_text(value) == value) else None


def session_read_allowed(registry, scopes, profile: str) -> bool:
    """Extra telemetry is equivalent to sessions_get: scope/deny filtering BEFORE reads."""
    try:
        tool = registry.tools.get("sessions_get")
        return bool(tool and scopes.profile_allowed(profile) and scopes.tool_allowed(tool)[0])
    except Exception:  # noqa: BLE001
        return False


def session_db_path(settings, profile: str) -> Path | None:
    if (not settings.hermes_home or not isinstance(profile, str) or not PROFILE_RE.fullmatch(profile)
            or profile in settings.profiles_ignore):
        return None
    try:
        home = Path(settings.hermes_home).expanduser().resolve()
        path = (home if profile == "default" else home / "profiles" / profile) / "state.db"
        # Optional metadata must not follow profile/database aliases into another profile or instance.
        return path if path.resolve() == path else None
    except (OSError, RuntimeError):
        return None


def usage_summary(values: dict[str, Any], *, scope: str, canonical: bool) -> dict[str, Any]:
    """Counter totals, not occupancy. Native canonical input excludes cache reads and writes."""
    counts = {name: _integer(values.get(name)) for name in
              ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")}
    calls = _integer(values.get("api_call_count"))
    hit = None
    if canonical and all(counts[k] is not None for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens")):
        total = counts["input_tokens"] + counts["cache_read_tokens"] + counts["cache_write_tokens"]
        if total > 0:
            hit = round(counts["cache_read_tokens"] / total * 100, 1)
    return {**counts, "scope": scope, "window": "stored_cumulative" if scope == "session" else "native_run",
            "input_excludes_cache": True if canonical else None, "cache_hit_pct": hit, "api_call_count": calls}


def _unknown_cache() -> dict[str, Any]:
    return {"state": "unknown", "native_window_state": "unknown", "ttl_seconds": None,
            "native_guaranteed_until": None, "native_estimated_until": None,
            "remaining_seconds": None, "confidence": "unknown", "last_read_tokens": None,
            "last_write_tokens": None, "last_cache_touch_at": None, "account_binding": "unavailable"}


def _unknown(now: float) -> dict[str, Any]:
    return {"used_tokens": None, "window_tokens": None, "utilization_pct": None, "source": "unknown",
            "as_of": _iso(now), "route": {"provider": None, "model": None, "source": "unknown"},
            "compaction": {"engine": None, "trigger_tokens": None, "remaining_tokens": None,
                           "gateway_safety_trigger_tokens": None, "state": "unknown"},
            "cache": _unknown_cache(), "usage": usage_summary({}, scope="session", canonical=True),
            "reuse_hint": None}


def _route(row) -> tuple[dict[str, Any], tuple[str, str, str] | None]:
    from hermes_cli.route_identity import normalize_route_base_url

    config = row.model_config
    ran = config.get("_context_route")
    if row.model_config_corrupt or not isinstance(ran, dict):
        return {"provider": None, "model": None, "source": "unknown"}, None
    provider, url, model = (ran.get(k) for k in ("provider", "base_url", "model"))
    if not (_label(provider) and _label(model) and isinstance(url, str) and url):
        return {"provider": None, "model": None, "source": "unknown"}, None
    actual = (provider, normalize_route_base_url(url), model)
    saved_provider, saved_url = config.get("provider"), config.get("base_url")
    if (row.model != model or (saved_provider and saved_provider != provider and provider != "custom")
            or (saved_url and (not isinstance(saved_url, str) or normalize_route_base_url(saved_url) != actual[1]))):
        return {"provider": None, "model": None, "source": "route_changed"}, None
    # Native _context_route is the actual last provider observation, not an assurance of a future route.
    return {"provider": provider, "model": model, "source": "last_provider_reading"}, actual


def _cache(row, clock, actual, *, reading: tuple[int, str] | None, now: float) -> dict[str, Any]:
    from agent.prompt_cache_clock import event_from_json, stored_cache_window
    from agent.prompt_caching import TTL_SECONDS

    result = _unknown_cache()
    if not actual or not clock or not reading or row.ended_at is not None or row.rewind_count:
        return result
    event = event_from_json(clock.clock)
    if (event is None or event.session_id != row.session_id or type(clock.generation) is not int
            or clock.generation < 0 or event.generation != clock.generation
            or event.route != actual or event.destination != actual or not _number(event.sent_at)
            or event.sent_at > now):
        return result
    # Use the real native validity/window function. Null or unreported proof is not a cache verdict.
    window = stored_cache_window(clock.clock, session_id=row.session_id, generation=clock.generation,
                                 saved_route=(row.model_config.get("provider"),
                                              row.model_config.get("base_url"), row.model))
    if not isinstance(window, dict) or window.get("confidence") not in _CONFIDENCES:
        return result
    confidence = window["confidence"]
    guaranteed, estimated = _number(window.get("guaranteed_until")), _number(window.get("estimated_until"))
    # Untrusted/malformed stored columns cannot carry contradictory deadlines.
    if ((guaranteed is not None and guaranteed < event.sent_at)
            or (estimated is not None and estimated < event.sent_at)
            or (guaranteed is not None and estimated is not None and guaranteed > estimated)):
        return result
    # Native automatic OpenAI-spec clocks document their minimum for OpenAI, but extrapolate it
    # to other providers. A named response tier can be proven; an extrapolation is only assumed.
    if (event.route_class == "openai_spec" and confidence == "declared"
            and actual[0] not in ("openai", "openai-codex")):
        confidence, guaranteed = "assumed", None
    # A delta appended after the priced prefix or an account change cannot be promised warm.
    # This producer records cache touches, not every request or an account identity.
    if reading[1] != "provider_usage":
        return result
    if confidence == "unknown":
        guaranteed = estimated = None
    if guaranteed is not None and now < guaranteed and confidence in ("declared", "proven"):
        # Native clock's validated route/generation window, not a promise of next-request hits.
        state, end = "warm", guaranteed
    elif estimated is not None and now >= estimated and confidence != "unknown":
        state, end = ("cold" if confidence in ("declared", "proven") else "unknown"), estimated
    elif ((estimated is not None and now < estimated) or
          (guaranteed is not None and now >= guaranteed and confidence != "unknown")):
        state, end = "potentially_warm", estimated
    else:
        state, end = "unknown", None
    ttl = _integer(TTL_SECONDS.get(window.get("tier"))) if confidence != "unknown" else None
    result.update(state="potentially_warm" if state in ("warm", "potentially_warm") else "unknown",
                  native_window_state=state, ttl_seconds=ttl, native_guaranteed_until=_iso(guaranteed),
                  native_estimated_until=_iso(estimated), remaining_seconds=max(0, int(end - now)) if end else None,
                  confidence=confidence, last_read_tokens=_integer(event.read_tokens),
                  last_write_tokens=_integer(event.write_tokens), last_cache_touch_at=_iso(event.sent_at))
    return result


@dataclass
class Budget:
    sessions: int = MAX_SESSIONS
    rows: int = MAX_TOTAL_MESSAGES
    size: int = MAX_TOTAL_BYTES

    def spend(self, count: int, size: int) -> bool:
        if count > min(self.rows, MAX_MESSAGES) or size > min(self.size, MAX_BYTES):
            return False
        self.rows -= count
        self.size -= size
        return True


def _bounded_size(path: Path, sid: str, limit: int) -> tuple[int, int]:
    """Budget before model-history read: never open all transcripts for a list."""
    with closing(sqlite3.connect(f"file:{quote(str(path.resolve()))}?mode=ro", uri=True, timeout=0.15)) as db:
        # Only count bounded active rows and byte lengths, never fetch raw bodies here.
        count, size = db.execute(
            "SELECT COUNT(*),COALESCE(SUM(n),0) FROM (SELECT "
            "COALESCE(length(CAST(content AS BLOB)),0)+COALESCE(length(CAST(api_content AS BLOB)),0)"
            "+COALESCE(length(CAST(tool_calls AS BLOB)),0)+COALESCE(length(CAST(reasoning AS BLOB)),0)"
            "+COALESCE(length(CAST(reasoning_content AS BLOB)),0)+COALESCE(length(CAST(reasoning_details AS BLOB)),0)"
            "+COALESCE(length(CAST(codex_reasoning_items AS BLOB)),0)+COALESCE(length(CAST(codex_message_items AS BLOB)),0) AS n "
            "FROM messages WHERE session_id=? AND active=1 LIMIT ?)", (sid, limit + 1)).fetchone()
        return int(count), int(size)


def _identity(row) -> tuple:
    return (row.session_id, row.model, row.model_config_json, row.prompt_cache_clock, row.transcript_revision,
            row.runtime_revision, row.runtime_generation, row.ended_at, row.rewind_count, row.api_call_count,
            row.input_tokens, row.output_tokens, row.cache_read_tokens, row.cache_write_tokens)


def _read(store, path: Path, sid: str, budget: Budget, now: float, *,
          generation: int | None = None, allow_ended: bool = False) -> dict[str, Any] | None:
    from persistence.conversation.messages import ConversationRequest
    from agent.usage_anchor import anchored_reading

    row = store.sessions.get(sid)
    if (row is None or row.session_id != sid
            or (generation is not None and row.runtime_generation != generation)):
        return None
    out = _unknown(now)
    out["usage"] = usage_summary({k: getattr(row, k, None) for k in
                                  ("input_tokens", "output_tokens", "cache_read_tokens",
                                   "cache_write_tokens", "api_call_count")}, scope="session", canonical=True)
    route, actual = _route(row)
    out["route"] = route
    anchor = row.model_config.get("_usage_anchor") if not row.model_config_corrupt else None
    if (not actual or not isinstance(anchor, dict) or anchor.get("prompt_only")
            or (row.ended_at is not None and not allow_ended)):
        return out
    revision = store.messages.conversation_revision(sid)
    if revision.active_count > min(budget.rows, MAX_MESSAGES):
        return out
    count, size = _bounded_size(path, sid, min(budget.rows, MAX_MESSAGES))
    if count != revision.active_count or not budget.spend(count, size):
        return out
    messages = [m.as_openai_message() for m in store.messages.read_conversation(
        sid, ConversationRequest(repair_alternation=True, include_row_ids=True)) if m.role != "session_meta"]
    reading = anchored_reading(messages, anchor)
    clock = store.usage.prompt_cache_clock(sid)
    final = store.sessions.get(sid)
    if (final is None or _identity(final) != _identity(row)
            or store.messages.conversation_revision(sid) != revision
            or (clock is not None and clock.clock != row.prompt_cache_clock)):
        return _unknown(now)  # raced a write; do not combine different revisions
    if not reading or reading[1] not in _SOURCES or _integer(reading[0]) is None:
        return out
    # Exact provider-confirmed window was persisted beside the anchor. Never use catalog/default guesses.
    window = _integer(row.model_config["_context_route"].get("context_length"))
    used = reading[0]
    out.update(used_tokens=used, window_tokens=window if window else None,
               utilization_pct=round(used / window * 100, 1) if window else None, source=reading[1])
    out["cache"] = _cache(row, clock, actual, reading=reading, now=now)
    # No live compressor owner or persisted effective threshold in this producer. State/engine/headroom stay null.
    # The native clock does not bind the actual provider account or next request; no actionable reuse hint.
    return out


class Reader:
    """A request-local budget and memoization; callers must authorize each exact session first."""

    def __init__(self, settings, *, now: float | None = None, generation: int | None = None, allow_ended=False):
        self.settings = settings
        self.now = time.time() if now is None else now
        self.generation, self.allow_ended = generation, allow_ended
        self.budget = Budget()
        self._seen: dict[tuple[str, str], dict[str, Any] | None] = {}

    def read(self, profile: str, sid: Any) -> dict[str, Any] | None:
        return self.read_many(profile, [sid]).get(sid) if isinstance(sid, str) else None

    def read_many(self, profile: str, session_ids: Iterable[Any]) -> dict[str, dict[str, Any] | None]:
        ids = list(dict.fromkeys(s for s in session_ids if isinstance(s, str) and 0 < len(s) <= 256))
        path = session_db_path(self.settings, profile)
        if path is None or not path.is_file():
            return {}
        pending = [sid for sid in ids if (profile, sid) not in self._seen][:self.budget.sessions]
        if pending:
            self.budget.sessions -= len(pending)
            try:
                ensure_hermes_importable()
                from persistence_assembly import open_persistence_reader

                with open_persistence_reader(path, patience_s=0.15, record_init_error=False) as store:
                    for sid in pending:
                        try:
                            self._seen[(profile, sid)] = _read(store, path, sid, self.budget, self.now,
                                                               generation=self.generation, allow_ended=self.allow_ended)
                        except Exception:  # noqa: BLE001 - optional telemetry must never break a tool/event
                            self._seen[(profile, sid)] = None
            except Exception:  # noqa: BLE001
                pass
        return {sid: self._seen.get((profile, sid)) for sid in ids}


def compact(view: dict[str, Any], *, phase: str | None = None, route_override: bool = False) -> dict[str, Any]:
    """Bounded flat projection for compact lists, pre-admission and event-time snapshots."""
    cache = _unknown_cache() if route_override else view["cache"]
    data = {k: view[k] for k in ("as_of", "source", "used_tokens", "window_tokens", "utilization_pct", "route")}
    data.update(compaction_remaining_tokens=view["compaction"]["remaining_tokens"], cache_state=cache["state"],
                cache_remaining_seconds=cache["remaining_seconds"], cache_native_window_state=cache["native_window_state"],
                cache_native_guaranteed_until=cache["native_guaranteed_until"],
                cache_native_estimated_until=cache["native_estimated_until"], cache_ttl_seconds=cache["ttl_seconds"],
                cache_confidence=cache["confidence"], cache_account_binding=cache["account_binding"],
                cache_last_touch_at=cache["last_cache_touch_at"], api_call_count=view["usage"]["api_call_count"],
                api_call_count_scope="session_cumulative" if view["usage"]["api_call_count"] is not None else None,
                reuse_hint=None if route_override else view["reuse_hint"])
    if phase:
        data["phase"] = phase
    return data


def native_run_targets(settings, profile: str, run_ids: Iterable[str]) -> dict[str, str]:
    """Native authority exact API admission targets, no watch-requested-session fallback."""
    ids = list(dict.fromkeys(r for r in run_ids if isinstance(r, str) and 0 < len(r) <= 120))[:MAX_SESSIONS]
    path = session_db_path(settings, profile)
    if not ids or path is None or not path.is_file():
        return {}
    try:
        ensure_hermes_importable()
        from persistence_assembly import open_persistence_reader

        result: dict[str, str] = {}
        with open_persistence_reader(path, patience_s=0.15, record_init_error=False) as store:
            for rid in ids:
                rows = store.admissions.match(principal_id="api", request_id=rid)
                if len(rows) == 1 and isinstance(rows[0].target_session_id, str) and rows[0].target_session_id:
                    result[rid] = rows[0].target_session_id
        return result
    except Exception:  # noqa: BLE001
        return {}


def run_session_id(box, profile: str, run_id: str, owner_key_id: str, *, observed: str | None) -> str | None:
    """The established run member may never be widened by a conflicting native target.

    For ordinary (not workstream) runs, the caller provides exact authenticated GET or native
    admission-table evidence. The caller must previously authorize profile and owner/admin.
    """
    if not observed:
        return None
    try:
        node = box.ws_node_session(profile, run_id)
        if node is None:
            return observed
        proof = box.ws_session_admission(profile, run_id)
        return observed if (proof and proof.get("session_proof") and proof.get("owner_key_id") == owner_key_id
                            and proof.get("session_id") == observed and node.get("session_id") == observed) else None
    except Exception:  # noqa: BLE001
        return None


def status_usage(status: dict[str, Any]) -> dict[str, Any] | None:
    """Native authority receipts contain per-turn prompt/completion deltas; legacy agent counters do not."""
    raw = status.get("usage")
    if not isinstance(raw, dict) or not raw:
        return None
    counts = {k: _integer(raw.get(k)) for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")}
    if counts["input_tokens"] is None or counts["output_tokens"] is None:
        return None
    authority = isinstance(status.get("admission_id"), str) and type(status.get("execution_generation")) is int
    if authority:
        counts["cache_read_tokens"] = counts["cache_write_tokens"] = None
    else:
        # Legacy native API fills missing counters with zero, so zero cache buckets are ambiguous.
        counts = {k: (None if v == 0 else v) for k, v in counts.items()}
    # Authority's captured usage is prompt delta; legacy _run_usage is agent-instance prompt total.
    # Both input fields include cache. Only known positive legacy read count admits a ratio.
    hit = None
    if not authority and counts["cache_read_tokens"] is not None and counts["input_tokens"]:
        if counts["cache_read_tokens"] <= counts["input_tokens"]:
            hit = round(counts["cache_read_tokens"] / counts["input_tokens"] * 100, 1)
    return {**counts, "scope": "run" if authority else "agent_instance_cumulative",
            "source": "native_authority_receipt" if authority else "native_run_status",
            "input_excludes_cache": False, "cache_hit_pct": hit,
            "counter_provenance": "native_run_delta" if authority else "legacy_default_zeros_omitted"}


def pre_admission(reader: Reader, profile: str, sid: str | None, *, route_override: bool) -> dict[str, Any]:
    view = reader.read(profile, sid) if sid else None
    return {**compact(view or _unknown(reader.now), phase="pre_admission", route_override=route_override),
            "profile": profile, "session_id": sid}
