"""Native store, usage-anchor and prompt-cache producer fixtures; no model calls."""
import json
from dataclasses import replace
from pathlib import Path

import pytest

from hermcp.adapters import context_telemetry as CT
from hermcp.adapters.common import ensure_hermes_importable
from hermcp.settings import load_settings

SID = "session-context"
ROUTE = ("openai", "https://api.openai.com/v1", "gpt-example")
NOW = 1000.0


@pytest.fixture(autouse=True)
def native_import():
    ensure_hermes_importable()


def _store(home):
    ensure_hermes_importable()
    from persistence_assembly import open_persistence, profile_scope
    return open_persistence(profile_scope(home=home))


def _seed(home, *, sid=SID, route=ROUTE, window=100_000, event_changes=None, provider_tokens=25000):
    from agent.prompt_cache_clock import CacheEvent, event_to_json
    from agent.usage_anchor import capture_usage_anchor
    from persistence.conversation.messages import ConversationRequest, NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence.conversation.usage import BillingRoute, TokenCounts, UsageDelta

    home.mkdir(parents=True, exist_ok=True)
    provider, url, model = route
    with _store(home) as store:
        store.sessions.create(NewSession(session_id=sid, source="api_server", model=model,
                                         model_config={"provider": provider, "base_url": url}))
        store.messages.append(sid, NewMessage.from_live({"role": "user", "content": "synthetic input"}))
        messages = [m.as_openai_message() for m in store.messages.read_conversation(
            sid, ConversationRequest(repair_alternation=True, include_row_ids=True))]
        anchor = capture_usage_anchor(provider_tokens, 500, messages)
        store.messages.append(sid, NewMessage.from_live({"role": "assistant", "content": "synthetic reply"}))
        actual = dict(provider=provider, base_url=url, model=model)
        if window is not None:
            actual["context_length"] = window
        store.sessions.patch_model_config(sid, {"_usage_anchor": anchor, "_context_route": actual})
        clock = CacheEvent(route=route, destination=route, route_class="openai_spec", requested_ttl="30m",
                           sent_at=NOW - 100, read_tokens=15_000, write_tokens=5000,
                           tier="30m", confidence="declared", reason="openai_spec_30m",
                           coverage={"30m": NOW + 1700}, guaranteed_until=NOW + 1700,
                           estimated_until=NOW + 3500, session_id=sid, generation=0)
        if event_changes:
            clock = replace(clock, **event_changes)
        store.usage.queue_usage(sid, UsageDelta(tokens=TokenCounts(input_tokens=5000, output_tokens=500,
                                                                   cache_read_tokens=15000, cache_write_tokens=5000),
                                                route=BillingRoute(model, provider, url, "chat_completions"),
                                                source="api_server", api_call_count=1,
                                                prompt_cache_clock=event_to_json(clock)))
        assert store.usage.flush_usage()
    return sid


def _settings(home):
    return load_settings({"HERMES_HOME": str(home)})


def test_native_anchor_clock_and_canonical_usage(home):
    _seed(home)
    got = CT.Reader(_settings(home), now=NOW).read("default", SID)
    assert got["used_tokens"] == 25500 and got["window_tokens"] == 100000
    assert got["source"] == "provider_usage" and got["utilization_pct"] == 25.5
    assert got["usage"]["input_tokens"] == 5000 and got["usage"]["cache_hit_pct"] == 60.0
    assert got["usage"]["scope"] == "session" and got["usage"]["api_call_count"] == 1
    assert got["cache"]["state"] == "warm" and got["cache"]["remaining_seconds"] == 1700
    assert got["cache"]["last_read_tokens"] == 15000 and got["cache"]["ttl_seconds"] == 1800
    assert got["compaction"]["trigger_tokens"] is None and got["compaction"]["engine"] is None
    wire = json.dumps(got)
    assert "https://" not in wire and "synthetic input" not in wire and "base_prefix_fp" not in wire


def test_native_cache_minimum_is_not_expiry(home):
    _seed(home)
    assert CT.Reader(_settings(home), now=NOW + 2000).read("default", SID)["cache"]["state"] == "potentially_warm"
    assert CT.Reader(_settings(home), now=NOW + 3500).read("default", SID)["cache"]["state"] == "cold"


@pytest.mark.parametrize("event_changes", [{"session_id": "foreign"}, {"generation": 2},
                                           {"destination": ("openai", "https://other.invalid", "gpt-example")},
                                           {"sent_at": NOW + 10}, {"guaranteed_until": NOW + 4000}])
def test_clock_fails_closed_when_identity_or_deadline_is_invalid(home, event_changes):
    _seed(home, event_changes=event_changes)
    got = CT.Reader(_settings(home), now=NOW).read("default", SID)
    assert got["cache"]["state"] == "unknown" and got["cache"]["last_read_tokens"] is None


def test_non_openai_assumed_clock_never_asserts_guarantee(home):
    _seed(home, route=("custom", "https://example.invalid", "example-model"))
    got = CT.Reader(_settings(home), now=NOW).read("default", SID)
    assert got["cache"]["state"] == "potentially_warm" and got["cache"]["confidence"] == "assumed"
    assert got["cache"]["guaranteed_until"] is None


def test_native_delta_is_labelled_estimate_not_cache_warmth(home):
    from persistence.conversation.messages import NewMessage
    _seed(home)
    with _store(home) as store:
        store.messages.append(SID, NewMessage.from_live({"role": "user", "content": "more synthetic"}))
    got = CT.Reader(_settings(home), now=NOW).read("default", SID)
    assert got["source"] == "provider_usage_plus_estimate" and got["used_tokens"] >= 25500
    assert got["cache"]["state"] == "unknown"


def test_compaction_invalidates_anchors_and_saved_window(home):
    from persistence.conversation.messages import NewMessage
    _seed(home)
    with _store(home) as store:
        store.messages.compact(SID, [NewMessage.from_live({"role": "user", "content": "synthetic summary"})])
    got = CT.Reader(_settings(home), now=NOW).read("default", SID)
    assert got["used_tokens"] is None and got["cache"]["state"] == "unknown"


def test_route_change_and_unknown_confirmed_window(home):
    _seed(home, window=None)
    got = CT.Reader(_settings(home), now=NOW).read("default", SID)
    assert got["used_tokens"] == 25500 and got["window_tokens"] is None
    with _store(home) as store:
        store.sessions.patch_model_config(SID, {"base_url": "https://different.invalid"})
    got = CT.Reader(_settings(home), now=NOW).read("default", SID)
    assert got["used_tokens"] is None and got["cache"]["state"] == "unknown"


def test_explicit_instance_profile_scope_and_budget(home, tmp_path, monkeypatch):
    wrong = tmp_path / "wrong-home"
    _seed(wrong)
    monkeypatch.setenv("HERMES_HOME", str(wrong))
    reader = CT.Reader(_settings(home), now=NOW)
    assert reader.read("default", SID) is None
    _seed(home / "profiles" / "worker")
    assert CT.Reader(_settings(home), now=NOW).read("default", SID) is None
    settings = _settings(home)
    assert CT.Reader(settings, now=NOW).read("worker", SID)["used_tokens"] == 25500
    settings.profiles_ignore = ["worker"]
    assert CT.Reader(settings, now=NOW).read("worker", SID) is None
    settings.profiles_ignore = []
    reader = CT.Reader(settings, now=NOW)
    reader.budget.rows = 0
    assert reader.read("worker", SID)["used_tokens"] is None
    assert not Path(home / "state.db").exists()
