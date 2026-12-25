"""Native store, usage-anchor and prompt-cache producer fixtures; no model calls."""
import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermcp.adapters import context_telemetry as CT
from hermcp.adapters.common import ensure_hermes_importable
from hermcp.adapters.inbox_store import get_inbox
from hermcp.app import create_app
from hermcp.scopes import Scopes
from hermcp.tools import chat, inbox
from starlette.testclient import TestClient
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


@pytest.fixture()
def tool_rig(home, monkeypatch):
    _seed(home)
    (home / "gateway_state.json").write_text(json.dumps({"pid": os.getpid(), "served_profiles": ["default"]}))
    app = create_app(load_settings({"HERMES_HOME": str(home), "HERMCP_ALLOWED_HOSTS": "testserver,127.0.0.1"}))
    client = TestClient(app.app)
    key, token = app.keystore.create("alpha", Scopes(access="write", toolsets=["chat", "sessions", "inbox"]))
    foreign, foreign_token = app.keystore.create("beta", Scopes(access="write", toolsets=["chat", "sessions", "inbox"]))
    _, limited_token = app.keystore.create("limited", Scopes(access="write", toolsets=["chat", "inbox"]))
    _, denied_token = app.keystore.create("denied", Scopes(access="write", toolsets=["chat", "sessions", "inbox"],
                                                          deny_tools=["sessions_get"]))
    monkeypatch.setattr(CT, "time", SimpleNamespace(time=lambda: NOW))
    def call(tool, args=None, *, auth=token):
        res = client.post("/mcp", headers={"Authorization": f"Bearer {auth}"},
                          json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": tool, "arguments": args or {}}}).json()["result"]
        data = json.loads(res["content"][0]["text"])
        assert not res["isError"], data
        return data["result"]
    return app, key, foreign, limited_token, foreign_token, denied_token, call


def test_existing_session_tools_opt_in_and_explicit_scope(tool_rig, monkeypatch, tmp_path):
    app, _, _, _, _, denied, call = tool_rig
    legacy = call("sessions_get", {"session_id": SID})
    assert "context" not in legacy
    got = call("sessions_get", {"session_id": SID, "include_context": True})
    assert got["context"]["used_tokens"] == 25500
    assert set(got) == set(legacy) | {"context"}
    assert {k: v for k, v in got.items() if k not in ("context", "_meta")} == {
        k: v for k, v in legacy.items() if k != "_meta"}
    rows = call("sessions_list", {"include_context": True})["sessions"]
    assert rows[0]["context"]["cache_state"] == "warm"
    assert "context" not in call("sessions_list")["sessions"][0]
    assert "context" not in call("sessions_list", {"include_context": True}, auth=denied)["sessions"][0]
    wrong = tmp_path / "process-other"
    _seed(wrong, provider_tokens=42)
    monkeypatch.setenv("HERMES_HOME", str(wrong))
    assert call("sessions_get", {"session_id": SID, "include_context": True})["context"]["used_tokens"] == 25500
    assert app.settings.hermes_home != str(wrong)


def test_chat_send_pre_admission_only_new_not_replayed_or_denied(tool_rig, monkeypatch):
    _, _, _, limited, _, denied, call = tool_rig
    order = []
    real = CT.Reader.read
    def read(self, profile, sid):
        order.append("read")
        return real(self, profile, sid)
    def start(ctx, body, idem):
        order.append("post")
        return {"run_id": "run_ctx", "status": "queued"}, len([x for x in order if x == "post"]) > 1
    monkeypatch.setattr(CT.Reader, "read", read)
    monkeypatch.setattr(chat, "_start_run", start)
    monkeypatch.setattr(chat, "_observe", lambda *a, **k: None)
    monkeypatch.setattr(chat, "_queued_ahead", lambda *a, **k: {})
    args = {"message": "synthetic", "session_id": SID, "request_key": "req-ctx-123", "include_context": True}
    got = call("chat_send", args)
    assert got["context_snapshot"]["phase"] == "pre_admission"
    assert got["context_snapshot"]["used_tokens"] == 25500 and order == ["read", "post"]
    assert "context_snapshot" not in call("chat_send", args)
    before = order.count("read")
    assert "context_snapshot" not in call("chat_send", args, auth=limited)
    assert "context_snapshot" not in call("chat_send", args, auth=denied)
    assert order.count("read") == before
    assert "context_snapshot" not in call("chat_send", {**args, "dry_run": True})
    assert order.count("read") == before


def test_run_status_exact_owner_and_observed_id(tool_rig, monkeypatch):
    app, key, foreign, limited, foreign_token, denied, call = tool_rig
    box = get_inbox(app.settings)
    box.add_watch(run_id="r1", profile="default", session_id="unproven-request", key_id=key.id, key_name="alpha")
    native = {"run_id": "r1", "session_id": SID, "status": "completed", "admission_id": "a1",
              "execution_generation": 1, "usage": {"input_tokens": 123, "output_tokens": 10}}
    monkeypatch.setattr(chat.hapi, "request", lambda *a, **k: native.copy())
    got = call("chat_run_status", {"run_id": "r1", "include_context": True})
    assert got["context"]["used_tokens"] == 25500
    assert got["context"]["run_status_usage"]["scope"] == "run"
    assert got["context"]["run_status_usage"]["cache_read_tokens"] is None
    assert got["usage"] == native["usage"]
    assert "context" not in call("chat_run_status", {"run_id": "r1"})
    for token in (foreign_token, limited, denied):
        assert "context" not in call("chat_run_status", {"run_id": "r1", "include_context": True}, auth=token)
    native["run_id"] = "wrong-run"
    assert "context" not in call("chat_run_status", {"run_id": "r1", "include_context": True})


def test_runs_active_uses_exact_native_admission_not_requested_watch_sid(tool_rig, monkeypatch):
    app, key, foreign, _, foreign_token, _, call = tool_rig
    box = get_inbox(app.settings)
    with _store(Path(app.settings.hermes_home)) as store:
        epoch = store.runtime.begin_epoch(instance_id="synthetic-gateway")
        store.admissions.admit(epoch=epoch, principal_id="api", session_id=SID, request_id="r1", payload={"text": "test"})
        store.admissions.admit(epoch=epoch, principal_id="other", session_id=SID, request_id="r2", payload={"text": "test"})
    box.add_watch(run_id="r1", profile="default", session_id="wrong-request", key_id=key.id, key_name="alpha")
    box.add_watch(run_id="r2", profile="default", session_id=SID, key_id=key.id, key_name="alpha")
    box.add_watch(run_id="r3", profile="default", session_id=SID, key_id=foreign.id, key_name="beta")
    monkeypatch.setattr(inbox, "_gateway_progress", lambda *a: None)
    monkeypatch.setattr(inbox, "_queue_positions", lambda *a: None)
    rows = {r["run_id"]: r for r in call("runs_active", {"include_context": True})["runs"]}
    assert rows["r1"]["context"]["used_tokens"] == 25500
    assert "context" not in rows["r2"] and "context" not in rows["r3"]
    rows = {r["run_id"]: r for r in call("runs_active", {"include_context": True}, auth=foreign_token)["runs"]}
    assert "context" not in rows["r1"]
    assert all("context" not in r for r in call("runs_active")["runs"])
