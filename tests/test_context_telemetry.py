"""Native store, usage-anchor and prompt-cache producer fixtures; no model calls."""
import base64
import hashlib
import hmac
import json
import sqlite3
import time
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


def _seed(home, *, sid=SID, route=ROUTE, window=100_000, event_changes=None, provider_tokens=25000,
          source="api_server"):
    from agent.prompt_cache_clock import CacheEvent, event_to_json
    from hermcp.adapters.hermes_compat import capture_usage_anchor
    from persistence.conversation.messages import ConversationRequest, NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence.conversation.usage import BillingRoute, TokenCounts, UsageDelta

    home.mkdir(parents=True, exist_ok=True)
    provider, url, model = route
    with _store(home) as store:
        store.sessions.create(NewSession(session_id=sid, source=source, model=model,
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
                                                source=source, api_call_count=1,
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
    assert got["cache"]["state"] == "potentially_warm" and got["cache"]["remaining_seconds"] == 1700
    assert got["cache"]["native_window_state"] == "warm" and got["cache"]["native_guaranteed_until"]
    assert got["cache"]["account_binding"] == "unavailable" and got["reuse_hint"] is None
    assert got["cache"]["last_read_tokens"] == 15000 and got["cache"]["ttl_seconds"] == 1800
    assert got["compaction"]["trigger_tokens"] is None and got["compaction"]["engine"] is None
    wire = json.dumps(got)
    assert "https://" not in wire and "synthetic input" not in wire and "base_prefix_fp" not in wire


def test_native_cache_minimum_is_not_expiry(home):
    _seed(home)
    assert CT.Reader(_settings(home), now=NOW + 2000).read("default", SID)["cache"]["state"] == "potentially_warm"
    expired = CT.Reader(_settings(home), now=NOW + 3500).read("default", SID)["cache"]
    assert expired["state"] == "unknown" and expired["native_window_state"] == "cold"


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
    assert got["cache"]["native_guaranteed_until"] is None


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
    assert rows[0]["context"]["cache_state"] == "potentially_warm"
    assert rows[0]["context"]["cache_native_window_state"] == "warm"
    assert rows[0]["context"]["reuse_hint"] is None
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
    assert got["context_snapshot"]["session_id"] == SID and got["context_snapshot"]["profile"] == "default"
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


# -- Event return route: native admission/settlement, real MCP subscribe RPC, durable signed outbox.

EVENT_SECRET_BYTES = b"synthetic-context-callback-secret"
EVENT_SECRET = "whsec_" + base64.b64encode(EVENT_SECRET_BYTES).decode()


def _settle_native(home, sid, rid, *, principal="api"):
    with _store(home) as store:
        epoch = store.runtime.begin_epoch(instance_id="synthetic-gateway")
        admitted, _ = store.admissions.admit(epoch=epoch, principal_id=principal, session_id=sid,
                                              request_id=rid, payload={"text": "synthetic"})
        claimed = store.admissions.claim(epoch=epoch, session_id=sid)
        assert claimed.admission_id == admitted.admission_id
        settled = store.admissions.settle(epoch=epoch, admission_id=claimed.admission_id,
                                          generation=claimed.generation, outcome="completed", result={})
        return {"object": "hermes.run", "run_id": rid, "session_id": sid, "status": "completed",
                "admission_id": settled.admission_id, "execution_generation": settled.generation,
                "runtime": {"provider": ROUTE[0], "model": ROUTE[2]}}


@pytest.fixture()
def events_rig(home, monkeypatch):
    stamp = time.time()
    _seed(home, event_changes={"sent_at": stamp - 100, "guaranteed_until": stamp + 1700,
                              "estimated_until": stamp + 3500, "coverage": {"30m": stamp + 1700}})
    (home / "gateway_state.json").write_text(json.dumps({"pid": os.getpid(), "served_profiles": ["default"]}))
    app = create_app(load_settings({"HERMES_HOME": str(home), "HERMCP_ALLOWED_HOSTS": "testserver,127.0.0.1",
                                    "HERMCP_MCP_EVENTS": "1"}))
    assert app.events_service is not None
    key, token = app.keystore.create("alpha", Scopes(access="write",
                                                    toolsets=["chat", "sessions", "inbox", "kanban", "cron"]))
    box = get_inbox(app.settings)
    client = TestClient(app.app)
    sent = []
    def post(url, body, headers, **options):
        data = json.loads(body)
        if data.get("type") == "verification":
            return 200, json.dumps({"challenge": data["challenge"]}).encode()
        sent.append((data, headers, body))
        return 200, b""
    app.events_service.post = post
    app.delivery_worker.post = post
    def subscribe(name=None, args=None, *, selector=None, types=None, include=True, suffix="one", auth=token):
        params = {"delivery": {"mode": "webhook", "url": f"https://callback.invalid/{suffix}", "secret": EVENT_SECRET}}
        if include is not None:
            params["includeContext"] = include
        if selector:
            params.update(selector=selector, eventTypes=types)
        else:
            params.update(name=name, arguments=args)
        resp = client.post("/mcp", headers={"Authorization": f"Bearer {auth}"},
                           json={"jsonrpc": "2.0", "id": 1, "method": "events/subscribe", "params": params}).json()
        assert "error" not in resp, resp
        return resp["result"]["id"]
    return SimpleNamespace(app=app, box=box, key=key, token=token, sent=sent, subscribe=subscribe, home=home)


def _watch_relevant(rig, rid="run_ctx", *, workstream=None, status=None):
    box, key = rig.box, rig.key
    box.add_watch(run_id=rid, profile="default", session_id=SID, key_id=key.id, key_name=key.name)
    if workstream:
        box.ws_open(workstream, key.id, key.name)
        box.ws_reserve(workstream, key.id, "idem-" + rid, "default", requested_session_id=SID,
                       request_scope="continued")
        assert box.ws_admit(workstream, key.id, "idem-" + rid, "default", rid, False) == "recorded"
        box.ws_bind(workstream, key.id, "run", rid, scope="default", profile="default")
    return status or _settle_native(rig.home, SID, rid)


def _drain(worker):
    while worker.tick():
        pass


def _verify_signature(data, headers, body):
    signed = b".".join((headers["webhook-id"].encode(), headers["webhook-timestamp"].encode(), body))
    assert headers["webhook-signature"] == "v1," + base64.b64encode(
        hmac.digest(EVENT_SECRET_BYTES, signed, hashlib.sha256)).decode()
    assert data["eventId"] == headers["webhook-id"]


def test_native_run_and_workstream_snapshot_signed_immutable_on_delayed_retry(events_rig):
    from hermcp.adapters import context_events as CE
    from hermcp.adapters.inbox_store import Inbox
    from hermcp.adapters.mcp_events_worker import DeliveryWorker
    from hermcp.adapters.run_watcher import RunWatcher
    rig = events_rig
    status = _watch_relevant(rig, workstream="ws-context")
    rig.subscribe(CE.RUN_EVENT, {"profile": "default", "run_id": "run_ctx"})
    rig.subscribe(selector={"kind": "workstream", "keys": {"workstream_id": "ws-context"}},
                  types=[CE.WORKSTREAM_EVENT], suffix="workstream")
    watcher = RunWatcher(rig.app.settings, fetch=lambda p, r: (200, status), keystore=rig.app.keystore)
    assert watcher.tick() == 1
    assert watcher.tick() == 0
    with rig.box._session() as db:
        snapshots = [json.loads(row[0]) for row in db.execute(
            "SELECT context_snapshot FROM events WHERE context_snapshot IS NOT NULL ORDER BY id")]
        assert len(snapshots) == 2 and snapshots[0] == snapshots[1]
        assert db.execute("SELECT COUNT(*) FROM event_outbox").fetchone()[0] == 2
    assert snapshots[0]["cache_state"] == "potentially_warm"
    assert snapshots[0]["cache_native_window_state"] == "warm"
    assert snapshots[0]["reuse_hint"] is None
    assert snapshots[0]["api_call_count_scope"] == "session_cumulative"
    before = time.time()
    sent = []
    def post(url, body, headers, **kw):
        sent.append((json.loads(body), headers, body))
        return (503 if len(sent) <= 2 else 200), b""
    worker = DeliveryWorker(rig.box, rig.app.keystore, post=post, clock=lambda: before + 1)
    assert worker.tick() and worker.tick()
    # Mutate the real native route and prefix after event creation; retry never samples newer state.
    with _store(rig.home) as store:
        store.sessions.patch_model_config(SID, {"base_url": "https://different.invalid"})
    reopened = Inbox(rig.box.path)
    worker = DeliveryWorker(reopened, rig.app.keystore, post=post, clock=lambda: before + 40)
    _drain(worker)
    assert len(sent) == 4
    for data, headers, body in sent:
        _verify_signature(data, headers, body)
        assert data["data"]["context_snapshot"] == snapshots[0]
    assert sorted(data["eventId"] for data, _, _ in sent[:2]) == sorted(data["eventId"] for data, _, _ in sent[2:])


def test_native_run_snapshot_requires_current_settled_generation_and_opt_in(events_rig):
    from hermcp.adapters import context_events as CE
    from hermcp.adapters.run_watcher import RunWatcher
    rig = events_rig
    status = _watch_relevant(rig, "stale")
    rig.subscribe(CE.RUN_EVENT, {"profile": "default", "run_id": "stale"})
    with _store(rig.home) as store:
        epoch = store.runtime.current_epoch()
        store.admissions.admit(epoch=epoch, principal_id="api", session_id=SID, request_id="later",
                               payload={"text": "newer"})
        store.admissions.claim(epoch=epoch, session_id=SID)
    assert RunWatcher(rig.app.settings, fetch=lambda p, r: (200, status), keystore=rig.app.keystore).tick() == 1
    _drain(rig.app.delivery_worker)
    assert len(rig.sent) == 1 and "context_snapshot" not in rig.sent[0][0]["data"]


def test_snapshot_permission_narrowing_between_sign_and_admission_keeps_base(events_rig, monkeypatch):
    from hermcp.adapters import context_events as CE, mcp_events
    from hermcp.adapters.run_watcher import RunWatcher
    rig = events_rig
    status = _watch_relevant(rig)
    rig.subscribe(CE.RUN_EVENT, {"profile": "default", "run_id": "run_ctx"})
    assert RunWatcher(rig.app.settings, fetch=lambda p, r: (200, status), keystore=rig.app.keystore).tick() == 1
    original = mcp_events.signed_delivery
    def sign(*args, **kwargs):
        result = original(*args, **kwargs)
        if "context_snapshot" in args[2]["data"]:
            with rig.app.keystore._write_lock():
                rig.app.keystore._keys[rig.key.id].scopes = Scopes(access="write", toolsets=["inbox", "chat"])
                rig.app.keystore._save()
        return result
    monkeypatch.setattr(mcp_events, "signed_delivery", sign)
    _drain(rig.app.delivery_worker)
    assert len(rig.sent) == 1
    data, headers, body = rig.sent[0]
    _verify_signature(data, headers, body)
    assert data["data"] == {"run_id": "run_ctx", "profile": "default", "status": "completed"}


def test_session_hook_without_exact_revision_delivers_base_to_both_subscriptions(events_rig, monkeypatch):
    from hermcp.adapters import session_events, context_events as CE
    import hermes_constants
    rig = events_rig
    selector = {"kind": "session_turn", "keys": {"profile": "default", "session_id": SID}}
    rig.subscribe(selector=selector, types=[CE.TURN_EVENT], suffix="opt-in")
    rig.subscribe(selector=selector, types=[CE.TURN_EVENT], include=None, suffix="legacy")
    monkeypatch.setattr(session_events, "_hook_settings", lambda: rig.app.settings)
    monkeypatch.setattr(session_events, "_profile_name", lambda: "default")
    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: rig.home)
    session_events.handle_turn_end(session_id=SID, turn_id="turn1", task_id="not-a-run", model=ROUTE[2],
                                   completed=True, platform="local")
    _drain(rig.app.delivery_worker)
    assert len(rig.sent) == 2
    snapshots = [x[0]["data"].get("context_snapshot") for x in rig.sent]
    assert all(s is None for s in snapshots)
    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: rig.home / "other")
    session_events.handle_turn_end(session_id=SID, turn_id="turn2", model=ROUTE[2], completed=True, platform="local")
    _drain(rig.app.delivery_worker)
    assert len(rig.sent) == 4 and all("context_snapshot" not in x[0]["data"] for x in rig.sent[-2:])


def test_cron_exact_native_session_and_script_only_no_snapshot(events_rig):
    from datetime import datetime, timezone
    from hermcp.adapters import cron_events, context_events as CE
    from persistence.authority.bindings import cron_request_id
    from persistence.authority.vocabulary import CRON_PRINCIPAL_ID
    rig = events_rig
    _seed(rig.home, sid="cron-session", source="cron")
    _settle_native(rig.home, "cron-session", cron_request_id("job", "execution"), principal=CRON_PRINCIPAL_ID)
    rig.subscribe(selector={"kind": "cron_job", "keys": {"profile": "default", "job_id": "job"}},
                  types=[CE.CRON_EVENT])
    path = rig.home / "cron" / "executions.db"
    path.parent.mkdir(exist_ok=True)
    with sqlite3.connect(path) as con:
        con.execute("CREATE TABLE executions (id TEXT PRIMARY KEY, job_id TEXT, status TEXT, claimed_at TEXT, "
                    "started_at TEXT, finished_at TEXT, delivery_outcome TEXT)")
    now = time.time()
    capture = CE.Capture(rig.app.settings, rig.box, rig.app.keystore)
    cron_events._ensure_tables(rig.box)
    assert cron_events.ingest_profile(rig.box, "default", rig.home, now - 60, context_capture=capture) == 0
    stamp = datetime.fromtimestamp(now - 1, timezone.utc).isoformat()
    with sqlite3.connect(path) as con:
        for rid in ("execution", "script-only"):
            con.execute("INSERT INTO executions VALUES (?,?,?,?,?,?,?)", (rid, "job", "completed",
                                                                          stamp, stamp, stamp, "delivered"))
    assert cron_events.ingest_profile(rig.box, "default", rig.home, now, context_capture=capture) == 2
    _drain(rig.app.delivery_worker)
    data = {x[0]["data"]["run_id"]: x[0]["data"] for x in rig.sent}
    assert data["execution"]["context_snapshot"]["session_id"] == "cron-session"
    assert "context_snapshot" not in data["script-only"]


def test_card_event_does_not_infer_workstream_run_session(events_rig, monkeypatch):
    from hermcp.adapters import kanban_events, context_events as CE
    from hermcp.adapters.run_watcher import RunWatcher
    rig = events_rig
    status = _watch_relevant(rig, workstream="ws-context")
    rig.subscribe(selector={"kind": "workstream", "keys": {"workstream_id": "ws-context"}},
                  types=[CE.WORKSTREAM_EVENT])
    assert RunWatcher(rig.app.settings, fetch=lambda p, r: (200, status), keystore=rig.app.keystore).tick() == 1
    _drain(rig.app.delivery_worker)
    assert rig.sent[0][0]["data"]["context_snapshot"]["session_id"] == SID
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(rig.home))
    with sqlite3.connect(rig.home / "kanban.db") as con:
        con.execute("CREATE TABLE tasks(id TEXT PRIMARY KEY,title TEXT,status TEXT,assignee TEXT)")
        con.execute("INSERT INTO tasks VALUES ('t_context','synthetic','running','default')")
    rig.box.ws_bind("ws-context", rig.key.id, "card", "t_context", scope="default", board="default")
    kanban_events.emit_status_change(board="default", card_id="t_context", from_status="todo", to_status="running",
                                    event_id=1, inbox=rig.box)
    _drain(rig.app.delivery_worker)
    assert len(rig.sent) == 2 and rig.sent[-1][0]["data"]["member_kind"] == "card"
    assert "context_snapshot" not in rig.sent[-1][0]["data"]


def test_persisted_context_omitted_when_profile_ignored_at_delivery(events_rig, monkeypatch):
    from hermcp.adapters import context_events as CE
    from hermcp.adapters.mcp_events_worker import DeliveryWorker
    from hermcp.adapters.run_watcher import RunWatcher
    rig = events_rig
    profile = "researcher"
    native_home = rig.home / "profiles" / profile
    _seed(native_home)
    def watch(rid):
        rig.box.add_watch(run_id=rid, profile=profile, session_id=SID, key_id=rig.key.id, key_name=rig.key.name)
        status = _settle_native(native_home, SID, rid)
        rig.subscribe(CE.RUN_EVENT, {"profile": profile, "run_id": rid}, suffix=rid)
        return RunWatcher(rig.app.settings, fetch=lambda p, r: (200, status), keystore=rig.app.keystore)
    assert watch("run_ctx_profile").tick() == 1
    with rig.box._session() as db:
        assert db.execute("SELECT COUNT(*) FROM events WHERE context_snapshot IS NOT NULL").fetchone()[0] == 1
    restarted = load_settings({"HERMES_HOME": str(rig.home), "HERMCP_PROFILES_IGNORE": profile})
    worker = DeliveryWorker(rig.box, rig.app.keystore, post=rig.app.delivery_worker.post, settings=restarted)
    _drain(worker)
    assert len(rig.sent) == 1 and "context_snapshot" not in rig.sent[0][0]["data"]
    second = watch("run_ctx_second")
    monkeypatch.setenv("HERMCP_PROFILES_IGNORE", profile)
    monkeypatch.setattr(CT.Reader, "read", lambda *_: pytest.fail("ignored profile must not be sampled"))
    assert second.tick() == 1
    _drain(worker)
    assert len(rig.sent) == 2 and "context_snapshot" not in rig.sent[-1][0]["data"]


def test_prompt_only_rewrite_never_binds_previous_route_or_cache(home):
    _seed(home)
    with _store(home) as store:
        anchor = store.sessions.get(SID).model_config["_usage_anchor"]
        store.sessions.patch_model_config(SID, {"_usage_anchor": {**anchor, "prompt_only": True}})
    got = CT.Reader(_settings(home), now=NOW).read("default", SID)
    assert got["used_tokens"] is None and got["cache"]["state"] == "unknown"
    assert got["cache"]["native_window_state"] == "unknown" and got["reuse_hint"] is None


@pytest.mark.parametrize("phase", ["post", "get"])
def test_chat_send_never_attributes_pre_admission_context_to_converged_other_session(tool_rig, monkeypatch, phase):
    _, _, _, _, _, _, call = tool_rig
    monkeypatch.setattr(chat, "_start_run", lambda *a: ({"run_id": "run-other", "status": "queued",
                                                       "session_id": "different" if phase == "post" else SID}, False))
    def observe(ctx, out, *a, **k):
        out["session_id"] = "different"
    monkeypatch.setattr(chat, "_observe", observe)
    monkeypatch.setattr(chat, "_queued_ahead", lambda *a, **k: {})
    got = call("chat_send", {"message": "synthetic", "session_id": SID, "request_key": "req-mismatch-123",
                             "include_context": True})
    assert got["session_id"] == "different" and "context_snapshot" not in got


def test_profile_db_alias_cannot_expose_another_profile_context(home):
    _seed(home)
    alias = home / "profiles" / "researcher"
    alias.mkdir(parents=True, exist_ok=True)
    (alias / "state.db").symlink_to(home / "state.db")
    assert CT.Reader(_settings(home), now=NOW).read("researcher", SID) is None


def test_legacy_native_default_zeros_are_not_reported_as_proven_usage():
    usage = CT.status_usage({"usage": {"input_tokens": 100, "output_tokens": 0,
                                      "cache_read_tokens": 0, "cache_write_tokens": 0}})
    assert usage["counter_provenance"] == "legacy_default_zeros_omitted"
    assert usage["cache_read_tokens"] is None and usage["cache_hit_pct"] is None
    assert usage["output_tokens"] is None and usage["scope"] == "agent_instance_cumulative"
