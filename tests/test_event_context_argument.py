"""The advertised optional per-event argument ``include_context`` (#197, PR #198 follow-up).

Synthetic values only: temporary HERMES_HOME, ledger, keys and callback host. These tests drive the
real JSON-RPC ``events/list`` / ``events/subscribe`` / ``events/unsubscribe`` handler, the real
``DeliveryWorker`` and the real native run watcher; only the outbound webhook POST is captured.
"""

import base64
import json
import os
import sqlite3
import time
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from hermcp.adapters import context_events as CE, mcp_events
from hermcp.adapters.inbox_store import Inbox
from hermcp.adapters.mcp_events_service import EventsService
from hermcp.keys import KeyStore
from hermcp.scopes import Scopes

SECRET = "whsec_" + base64.b64encode(b"synthetic-key-for-advertised-argument").decode()
DELIVERY = {"mode": "webhook", "url": "https://callback.example/events", "secret": SECRET}
CARD_1 = "t_ctx0001"
CARD_2 = "t_ctx0002"
STATUS = "hermes.kanban.task.status_changed"
COMMENT = "hermes.kanban.task.comment_added"
RUN = "hermes.run.settled"
CRON = "hermes.cron.run.settled"
WORKSTREAM = "hermes.workstream.updated"
CONTEXT_EVENTS = (RUN, CRON, WORKSTREAM)
RID = "run_ctx"


@pytest.fixture()
def env(happ, home, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    con = sqlite3.connect(home / "kanban.db")
    con.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT, assignee TEXT)")
    con.execute("INSERT INTO tasks VALUES (?, 'synthetic', 'todo', 'default')", (CARD_1,))
    con.execute("INSERT INTO tasks VALUES (?, 'synthetic', 'todo', 'default')", (CARD_2,))
    con.commit()
    con.close()
    box = Inbox(tmp_path / "inbox.db")
    keys = KeyStore(tmp_path / "keys.json")
    key, token = keys.create("events", Scopes(toolsets=["inbox", "sessions", "kanban", "cron"],
                                              profiles=["default"]))
    # Same profile scope, no sessions toolset: the subscription is authorized, the snapshot is not.
    _, narrow_token = keys.create("narrow", Scopes(toolsets=["inbox", "kanban", "cron"], profiles=["default"]))
    box.add_watch(run_id="run_ctx", profile="default", session_id="synthetic-session",
                  key_id=key.id, key_name=key.name)

    def post(url, body, headers, **kwargs):
        return 200, json.dumps({"challenge": json.loads(body)["challenge"]}).encode()

    happ.keystore = keys
    happ.events_service = EventsService(box, keys, post=post)
    client = TestClient(happ.app)

    def rpc(method, params, bearer=token):
        return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                           headers={"Authorization": f"Bearer {bearer}"}).json()

    def rows():
        with box._session() as db:
            return [dict(r) for r in db.execute("SELECT * FROM subscriptions")]

    return SimpleNamespace(rpc=rpc, rows=rows, keys=keys, key=key, box=box, narrow_token=narrow_token,
                           app=happ, post=post)


def flat(name, arguments, **extra):
    # Catalog-shaped request: the advertised optional argument travels inside `arguments`; the raw
    # top-level includeContext stays the separate legacy field.
    return {"name": name, "arguments": arguments, "delivery": DELIVERY, **extra}


def typed(name, kind, keys, **extra):
    return {"selector": {"kind": kind, "keys": keys}, "eventTypes": [name], "delivery": DELIVERY, **extra}


# -- advertised schema ------------------------------------------------------------

def test_catalog_advertises_the_optional_argument_where_a_snapshot_exists(env):
    first = env.rpc("events/list", {})
    assert "result" in first, first
    cat = {e["name"]: e for e in first["result"]["events"]}
    for name in CONTEXT_EVENTS:
        schema = cat[name]["inputSchema"]
        assert "include_context" not in schema["required"], name
        argument = schema["properties"]["include_context"]
        assert argument["type"] == "boolean" and argument["description"].startswith("Include an optional")
        assert schema["additionalProperties"] is False, name
    # An event without a snapshot producer never advertises it.
    for name in (STATUS, COMMENT, "hermes.session.turn.settled", "hermes.approval.requested"):
        assert "include_context" not in cat[name]["inputSchema"]["properties"], name
    # The required keys and the additive payload field are unchanged.
    assert cat[RUN]["inputSchema"]["required"] == ["run_id", "profile"]
    assert cat[RUN]["contextSnapshotOptIn"] == "includeContext"
    assert "context_snapshot" in cat[RUN]["payloadSchema"]["properties"]


# -- acceptance, identity and matching ---------------------------------------------

@pytest.mark.parametrize("name,kind,keys", [
    (RUN, None, {"run_id": "run_ctx", "profile": "default"}),
    (CRON, "cron_job", {"profile": "default", "job_id": "job1"}),
])
def test_labelled_request_is_stored_as_the_same_opt_in_subscription(env, name, kind, keys):
    # The advertised per-event argument travels in the catalog-shaped ``arguments``; the raw
    # ``selector.keys`` slot stays semantic, so the label is only accepted in the argued slot.
    def make(k):
        return flat(name, k)
    first = env.rpc("events/subscribe", make(keys))
    second = env.rpc("events/subscribe", make({**keys, "include_context": True}))
    assert "result" in first and "result" in second, (first, second)
    assert first["result"]["id"] == second["result"]["id"]
    [row] = env.rows()
    assert row["selector_kind"] == ("run" if kind is None else kind)
    assert row["include_context"] == 1
    assert json.loads(row["selector_keys"]) == keys  # the label never enters the selector
    # The plain request removes the labelled subscription: one identity.
    assert env.rpc("events/unsubscribe", make(keys))["result"] == {}
    assert env.rows()[0]["unsubscribed_at"] is not None


def test_include_context_is_not_a_selector_key_and_only_true_means_opt_in(env):
    keys = {"profile": "default", "job_id": "job1"}
    assert "result" in env.rpc("events/subscribe", flat(CRON, {**keys, "include_context": False}))
    assert env.rows()[0]["include_context"] == 0
    assert json.loads(env.rows()[0]["selector_keys"]) == keys
    for bad in ("true", 1, 0, None, [], {}):
        res = env.rpc("events/subscribe", flat(CRON, {**keys, "include_context": bad}))
        assert res["error"]["code"] == -32602, (bad, res)
    # The raw selector slot stays semantic: a label there is never accepted, whatever its value.
    for flag in (True, False):
        res = env.rpc("events/subscribe", typed(CRON, "cron_job", {**keys, "include_context": flag}))
        assert res["error"]["code"] == -32602, (flag, res)
    # And it is not part of what an event is filed under.
    assert mcp_events.validated_selector("cron_job", keys, [CRON]) is not None
    with pytest.raises(ValueError):
        mcp_events.validated_selector("cron_job", {**keys, "include_context": True}, [CRON])


def test_opt_in_is_refused_for_events_without_a_snapshot_producer(env):
    by_card = {"board": "default", "card_id": CARD_1}
    for params in (flat(STATUS, {**by_card, "include_context": True}),
                   typed(STATUS, "kanban_card", {**by_card, "include_context": True}),
                   flat(COMMENT, {**by_card, "include_context": True}),
                   typed("hermes.session.turn.settled", "session_turn",
                         {"profile": "default", "session_id": "s1", "include_context": True})):
        res = env.rpc("events/subscribe", params)
        assert res["error"]["code"] == -32602, (params, res)
    # The unchanged raw top-level opt-in is still accepted there (legacy behaviour, no snapshot).
    assert "result" in env.rpc("events/subscribe", flat(COMMENT, by_card, includeContext=True))


def test_labelled_status_filter_still_matches_only_its_exact_transition(env):
    by_card = {"board": "default", "card_id": CARD_1}
    # A label never widens or narrows the match, but a non-snapshot event refuses the opt-in.
    res = env.rpc("events/subscribe", flat(STATUS, {**by_card, "to_status": "done", "include_context": True}))
    assert res["error"]["code"] == -32602, res
    assert env.rows() == []
    # The plain labelled-free transition request matches exactly its own transition.
    assert "result" in env.rpc("events/subscribe",
                               flat(STATUS, {**by_card, "to_status": "done"}))
    [row] = env.rows()
    assert row["selector_kind"] == "kanban_card:to_status"
    assert json.loads(row["selector_keys"]) == {**by_card, "to_status": "done"}
    assert mcp_events.flat_selector_kind(STATUS, {**by_card, "include_context": True}) == "kanban_card"
    assert mcp_events.flat_selector_kind(STATUS, {**by_card, "to_status": "done",
                                                  "include_context": True}) == "kanban_card:to_status"
    assert mcp_events.flat_selector_kind(STATUS, by_card) == "kanban_card"
    assert mcp_events.flat_selector_kind(STATUS, {**by_card, "include_context": "yes"}) is None
    assert mcp_events.flat_selector_kind(CRON, {"profile": "default", "job_id": "j"}) == "cron_job"


# -- the user's entry point: advertised per-event argument -> real event -> real worker ----
#
# The native seed is written at module level here (as in the neighbouring native rig) so this file
# stands on its own. Values are synthetic; no model or provider call is made.

SID = "session-context"
NOW = 1000.0
ROUTE = ("openai", "https://api.openai.com/v1", "gpt-example")


@pytest.fixture(autouse=True)
def _native_import():
    from hermcp.adapters.common import ensure_hermes_importable

    ensure_hermes_importable()


def _store(home):
    from persistence_assembly import open_persistence, profile_scope

    return open_persistence(profile_scope(home=home))


def _seed(home, *, sid=SID, route=ROUTE, window=100_000, event_changes=None, provider_tokens=25000,
          source="api_server"):
    from dataclasses import replace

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
        base = time.time()
        clock = CacheEvent(route=route, destination=route, route_class="openai_spec", requested_ttl="30m",
                           sent_at=base - 100, read_tokens=15_000, write_tokens=5000,
                           tier="30m", confidence="declared", reason="openai_spec_30m",
                           coverage={"30m": base + 1700}, guaranteed_until=base + 1700,
                           estimated_until=base + 3500, session_id=sid, generation=0)
        if event_changes:
            clock = replace(clock, **event_changes)
        store.usage.queue_usage(sid, UsageDelta(tokens=TokenCounts(input_tokens=5000, output_tokens=500,
                                                                   cache_read_tokens=15000, cache_write_tokens=5000),
                                                route=BillingRoute(model, provider, url, "chat_completions"),
                                                source=source, api_call_count=1,
                                                prompt_cache_clock=event_to_json(clock)))
        assert store.usage.flush_usage()
        # A real settled admission backs the run: the capture validates the exact native settled
        # generation, so a fabricated id/generation would (correctly) yield no snapshot.
        epoch = store.runtime.begin_epoch(instance_id="synthetic-gateway")
        admitted, _ = store.admissions.admit(epoch=epoch, principal_id="api", session_id=sid,
                                              request_id=RID, payload={"text": "synthetic"})
        claimed = store.admissions.claim(epoch=epoch, session_id=sid)
        settled = store.admissions.settle(epoch=epoch, admission_id=claimed.admission_id,
                                          generation=claimed.generation, outcome="completed", result={})
    return sid, settled.admission_id, settled.generation


@pytest.fixture()
def run_rig(home, monkeypatch):
    """Live app on a synthetic native home; the outbound webhook is captured in-process."""
    sid, admission_id, generation = _seed(home)
    (home / "gateway_state.json").write_text(json.dumps({"pid": os.getpid(), "served_profiles": ["default"]}))
    from hermcp.app import create_app
    from hermcp.settings import load_settings

    app = create_app(load_settings({"HERMES_HOME": str(home), "HERMCP_ALLOWED_HOSTS": "testserver,127.0.0.1",
                                    "HERMCP_MCP_EVENTS": "1"}))
    assert app.events_service is not None
    key, token = app.keystore.create("events", Scopes(access="write",
                                                      toolsets=["chat", "sessions", "inbox", "kanban", "cron"]))
    _, narrow_token = app.keystore.create("narrow", Scopes(access="write", toolsets=["inbox", "kanban", "cron"]))
    client = TestClient(app.app)
    sent = []

    def post(url, body, headers, **kwargs):
        data = json.loads(body)
        if data.get("type") == "verification":
            return 200, json.dumps({"challenge": data["challenge"]}).encode()
        sent.append((data, headers, body))
        return 200, b""

    app.events_service.post = post
    app.delivery_worker.post = post

    def rpc(method, params, bearer=token):
        resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                           headers={"Authorization": f"Bearer {bearer}"}).json()
        assert "error" not in resp, resp
        return resp["result"]

    def raw_rpc(method, params, bearer=token):
        # Full JSON-RPC envelope, for negative tests that assert a specific error code.
        return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                           headers={"Authorization": f"Bearer {bearer}"}).json()

    def rows():
        from hermcp.adapters.inbox_store import get_inbox

        box = get_inbox(app.settings)
        with box._session() as db:
            return [dict(r) for r in db.execute("SELECT * FROM subscriptions")]

    def status(**extra):
        # The real settled admission from _seed: the capture validates this exact generation.
        return {"run_id": RID, "session_id": sid, "status": "completed",
                "admission_id": admission_id, "execution_generation": generation, **extra}

    return SimpleNamespace(app=app, key=key, token=token, narrow_token=narrow_token, rpc=rpc, raw_rpc=raw_rpc,
                           sent=sent, rows=rows, home=home, post=post, status=status)


def _drain(worker):
    while worker.tick():
        pass


def test_labelled_run_subscription_reaches_the_native_settled_snapshot(run_rig):
    """The advertised per-event argument on the run event, through the real watcher and worker."""
    from hermcp.adapters.inbox_store import get_inbox
    from hermcp.adapters.run_watcher import RunWatcher

    keys = {"run_id": RID, "profile": "default"}
    get_inbox(run_rig.app.settings).add_watch(run_id=RID, profile="default", session_id=SID,
                                              key_id=run_rig.key.id, key_name=run_rig.key.name)
    plain = run_rig.rpc("events/subscribe", flat(RUN, keys))
    labelled = run_rig.rpc("events/subscribe", flat(RUN, {**keys, "include_context": True}))
    assert plain["id"] == labelled["id"]
    [row] = run_rig.rows()
    assert row["include_context"] == 1 and json.loads(row["selector_keys"]) == keys
    status = run_rig.status()
    watcher = RunWatcher(run_rig.app.settings, fetch=lambda p, r: (200, status), keystore=run_rig.app.keystore)
    assert watcher.tick() == 1
    _drain(run_rig.app.delivery_worker)
    [data] = [d for d, _, _ in run_rig.sent]
    snapshot = data["data"]["context_snapshot"]
    assert snapshot["phase"] == "settled" and snapshot["session_id"] == SID
    assert snapshot["used_tokens"] == 25500 and snapshot["window_tokens"] == 100_000
    assert snapshot["cache_state"] == "potentially_warm" and snapshot["reuse_hint"] is None
    assert set(data["data"]) == {"run_id", "profile", "status", "context_snapshot"}
    assert data["name"] == RUN and data["data"]["status"] == "completed"


def test_snapshot_never_leaks_into_a_subscription_without_the_opt_in(run_rig):
    from hermcp.adapters.inbox_store import get_inbox
    from hermcp.adapters.run_watcher import RunWatcher

    get_inbox(run_rig.app.settings).add_watch(run_id=RID, profile="default", session_id=SID,
                                              key_id=run_rig.key.id, key_name=run_rig.key.name)
    run_rig.rpc("events/subscribe", flat(RUN, {"run_id": RID, "profile": "default"}))
    status = run_rig.status()
    assert RunWatcher(run_rig.app.settings, fetch=lambda p, r: (200, status),
                      keystore=run_rig.app.keystore).tick() == 1
    _drain(run_rig.app.delivery_worker)
    [data] = [d for d, _, _ in run_rig.sent]
    assert set(data["data"]) == {"run_id", "profile", "status"}
    assert run_rig.rows()[0]["include_context"] == 0


def test_narrow_key_subscribes_with_the_argument_but_the_snapshot_gate_stays_closed(run_rig):
    """The advertised request is not an entitlement: no sessions permission, no snapshot."""
    res = run_rig.rpc("events/subscribe", flat(CRON, {"profile": "default", "job_id": "job",
                                                      "include_context": True}),
                      bearer=run_rig.narrow_token)
    assert isinstance(res["id"], str)
    narrow = run_rig.app.keystore.get([r for r in run_rig.app.keystore.list() if r.name == "narrow"][0].id)
    assert CE.session_permission(narrow.scopes, "default", run_rig.app.settings) is False
    [row] = run_rig.rows()
    assert row["include_context"] == 1  # stored as requested; capture and delivery still refuse it


# -- QA notes: strict conflict between top-level includeContext and the argued label -----

def test_conflicting_top_level_and_argued_opt_in_fail_closed(env):
    keys = {"profile": "default", "job_id": "job1"}
    # Both signals present and equal -> one opt-in, accepted.
    for value in (True, False):
        body = flat(CRON, {**keys, "include_context": value}, includeContext=value)
        assert "result" in env.rpc("events/subscribe", body), (value, body)
    # Both present and unequal -> fail closed, never a silent override either way.
    for top, argued in ((True, False), (False, True)):
        body = flat(CRON, {**keys, "include_context": argued}, includeContext=top)
        res = env.rpc("events/subscribe", body)
        assert res["error"]["code"] == -32602, (top, argued, res)
    # Only the argued label -> fine; only the raw top-level -> fine (legacy).
    assert "result" in env.rpc("events/subscribe", flat(CRON, {**keys, "include_context": True}))
    assert "result" in env.rpc("events/subscribe", flat(CRON, keys, includeContext=True))


def test_restricted_key_cron_keeps_no_enrichment_even_with_the_opt_in(run_rig):
    """A key without sessions permission subscribes with the opt-in but never captures a snapshot."""
    from hermcp.adapters.context_events import Capture

    # Restricted key (no sessions toolset) subscribes to cron with the advertised argument.
    res = run_rig.rpc("events/subscribe", flat(CRON, {"profile": "default", "job_id": "job",
                                                      "include_context": True}),
                      bearer=run_rig.narrow_token)
    assert isinstance(res["id"], str)
    [row] = run_rig.rows()
    assert row["include_context"] == 1  # stored as requested
    narrow = run_rig.app.keystore.get([r for r in run_rig.app.keystore.list() if r.name == "narrow"][0].id)
    assert CE.session_permission(narrow.scopes, "default", run_rig.app.settings) is False
    # The capture gate refuses enrichment for the restricted key on the cron selector.
    capture = Capture(run_rig.app.settings, run_rig.app.events_service.inbox, run_rig.app.keystore)
    selectors = [("cron_job", {"profile": "default", "job_id": "job"}, CRON)]
    assert capture._interested(selectors, "default") is False
    # Once a sessions-capable subscription exists, the same selector is enriched.
    run_rig.rpc("events/subscribe", flat(CRON, {"profile": "default", "job_id": "job",
                                                "include_context": True}))
    capture2 = Capture(run_rig.app.settings, run_rig.app.events_service.inbox, run_rig.app.keystore)
    assert capture2._interested(selectors, "default") is True


# -- QA notes: the rejected-subscribe diagnostic is categorical and value-free ----------

def _reject_sink(tmp_path, per_min=30):
    from types import SimpleNamespace as NS
    from hermcp.app import _build_reject_sink

    s = NS(data=tmp_path, events_reject_diag_per_min=per_min)
    return _build_reject_sink(s), tmp_path / "events-reject.jsonl"


def test_reject_diagnostic_emits_only_categorical_shape_no_values(tmp_path):
    import json as _json
    import stat

    sink, path = _reject_sink(tmp_path)
    principal = SimpleNamespace(id="keyf10f8f8b0000", name="KEYNAME", key_fingerprint="FP123")
    secret_params = {
        "name": RUN,
        "arguments": {"run_id": "run_SECRETVALUE", "profile": "SECRETPROFILE",
                      "include_context": "true"},  # non-boolean -> malformed
        "delivery": {"mode": "webhook", "url": "https://secret.example/cb?token=SECRETTOKEN",
                     "secret": "whsec_SECRET"},
        "ttlMs": "not-an-int",
    }
    sink(principal, secret_params, ValueError("include_context must be boolean"))
    rec = _json.loads(path.read_text().splitlines()[0])
    flat = _json.dumps(rec)
    # No request value or identifier leaks: not the run id, profile, callback, token, secret, key id,
    # key name or fingerprint.
    for leaked in ("run_SECRETVALUE", "SECRETPROFILE", "secret.example", "SECRETTOKEN", "whsec_SECRET",
                   "keyf10f8f8b0000", "KEYNAME", "FP123"):
        assert leaked not in flat, leaked
    # No identity field at all -- the record has no key/id/name/fingerprint key.
    assert "key_id" not in rec and "id" not in rec and "name" not in rec
    # Only categorical facts survive; error_type is a closed enum label, not a class name.
    assert rec["method"] == "events/subscribe"
    assert rec["reason"] == "include_context_not_bool"
    assert rec["error_type"] == "value_error"
    assert set(rec) == {"ts", "method", "reason", "error_type", "shape"}
    s = rec["shape"]
    assert s["arguments_type"] == "object" and s["flat_vs_typed"] == "flat"
    assert s["include_context_in_arguments"] == {"present": True, "type": "string"}
    assert s["includeContext_top_level"] == {"present": False}
    assert s["delivery_mode"] == "webhook" and s["has_ttlMs"] is True
    assert s["ttlMs_type"] == "string"
    # The diagnostic never records arbitrary key names from arguments.
    assert "run_id" not in s and "profile" not in s
    # File is created owner-only.
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_reject_diagnostic_reason_and_error_type_are_closed_enums(tmp_path):
    import json as _json

    sink, path = _reject_sink(tmp_path, per_min=100)
    p = SimpleNamespace(id="k1")
    # A free-form exception message that matches no known category -> "other"; a non-listed class
    # name -> "other". Nothing from the message or class is echoed.
    sink(p, {"weird": {"x": 1}}, ValueError("totally novel SECRET detail here"))
    sink(p, {"weird": {"x": 1}}, KeyError("SECRET key detail"))
    recs = [_json.loads(line) for line in path.read_text().splitlines()]
    from hermcp.adapters.mcp_events_diag import REASONS
    for rec in recs:
        assert rec["reason"] in REASONS
        assert rec["error_type"] in ("value_error", "permission_error", "other")
        assert "SECRET" not in _json.dumps(rec)


def test_reject_diagnostic_is_bounded_per_minute(tmp_path):
    sink, path = _reject_sink(tmp_path, per_min=3)
    principal = SimpleNamespace(id="k1")
    for _ in range(10):
        sink(principal, {"selector": "bad"}, ValueError("unsupported selector or event types"))
    lines = path.read_text().splitlines()
    assert len(lines) == 3  # bounded to the per-minute cap


def test_reject_diagnostic_file_retention_is_bounded(tmp_path):
    from hermcp import app as app_mod

    sink, path = _reject_sink(tmp_path, per_min=1000)
    p = SimpleNamespace(id="k1")
    limit = app_mod.EVENTS_REJECT_MAX_LINES
    for _ in range(limit + 25):
        sink(p, {"selector": "bad"}, ValueError("unsupported selector or event types"))
    lines = path.read_text().splitlines()
    assert len(lines) == limit  # trimmed to the newest EVENTS_REJECT_MAX_LINES lines


# -- native compatibility: re-subscribe the same run with a fresh callback URL (real Dot shape) --

def test_resubscribe_same_run_with_fresh_callback_and_opt_in_updates_one_row(run_rig):
    """The exact live Dot ingress: plain sub on one callback, then the opt-in on a NEW callback URL.

    The connector mints a fresh callback URL per attempt, so the derived id changes. The same owner
    re-subscribing the same run is one logical subscription: it must update that row (fresh callback,
    include_context flipped on) and return its existing id -- never a "conflicts" rejection.
    """
    from hermcp.adapters.inbox_store import get_inbox

    get_inbox(run_rig.app.settings).add_watch(run_id=RID, profile="default", session_id=SID,
                                              key_id=run_rig.key.id, key_name=run_rig.key.name)
    keys = {"run_id": RID, "profile": "default"}
    plain = run_rig.rpc("events/subscribe", flat(RUN, keys))
    opt_in = run_rig.rpc("events/subscribe",
                         flat(RUN, {**keys, "include_context": True},
                              delivery={**DELIVERY, "url": "https://callback.example/fresh"}))
    assert plain["id"] == opt_in["id"]          # same logical subscription, same id
    rows = run_rig.rows()
    assert len(rows) == 1                        # still exactly one row for the run+owner
    assert rows[0]["include_context"] == 1
    assert rows[0]["callback_url"] == "https://callback.example/fresh"


def test_omitted_top_level_includeContext_never_manufactures_a_conflict(run_rig):
    """No top-level includeContext in the request: the opt-in must not be read as a conflict."""
    from hermcp.adapters.inbox_store import get_inbox

    get_inbox(run_rig.app.settings).add_watch(run_id=RID, profile="default", session_id=SID,
                                              key_id=run_rig.key.id, key_name=run_rig.key.name)
    # Top-level includeContext absent entirely; only the argued include_context:true.
    body = flat(RUN, {"run_id": RID, "profile": "default", "include_context": True})
    assert "includeContext" not in body
    res = run_rig.rpc("events/subscribe", body)
    assert isinstance(res["id"], str)
    assert run_rig.rows()[0]["include_context"] == 1


def test_explicit_top_level_and_argued_conflict_still_fails_closed(run_rig):
    """Explicit contradiction (top-level includeContext vs argued include_context) rejects."""
    from hermcp.adapters.inbox_store import get_inbox

    get_inbox(run_rig.app.settings).add_watch(run_id=RID, profile="default", session_id=SID,
                                              key_id=run_rig.key.id, key_name=run_rig.key.name)
    keys = {"run_id": RID, "profile": "default"}
    # top-level true + argued false -> closed
    r1 = run_rig.raw_rpc("events/subscribe", flat(RUN, {**keys, "include_context": False}, includeContext=True))
    assert r1["error"]["code"] == -32602
    # top-level false + argued true -> closed
    r2 = run_rig.raw_rpc("events/subscribe", flat(RUN, {**keys, "include_context": True}, includeContext=False))
    assert r2["error"]["code"] == -32602


def test_restricted_key_real_delivery_carries_no_snapshot(run_rig):
    """A restricted key opts in on a real run; the delivered payload still carries no snapshot.

    This is delivery-level privacy, not just the capture gate: the worker builds the actual webhook
    body for the restricted key and it must contain no context_snapshot even though include_context
    was stored as 1 (the key lacks the sessions permission that produces a snapshot).
    """
    from hermcp.adapters.inbox_store import get_inbox
    from hermcp.adapters.run_watcher import RunWatcher

    # The watch must belong to the restricted key for it to be allowed to subscribe.
    narrow_key = run_rig.app.keystore.get(
        [r for r in run_rig.app.keystore.list() if r.name == "narrow"][0].id)
    get_inbox(run_rig.app.settings).add_watch(run_id=RID, profile="default", session_id=SID,
                                              key_id=narrow_key.id, key_name=narrow_key.name)
    res = run_rig.rpc("events/subscribe", flat(RUN, {"run_id": RID, "profile": "default",
                                                     "include_context": True}),
                      bearer=run_rig.narrow_token)
    assert isinstance(res["id"], str)
    assert run_rig.rows()[0]["include_context"] == 1
    status = run_rig.status()
    assert RunWatcher(run_rig.app.settings, fetch=lambda p, r: (200, status),
                      keystore=run_rig.app.keystore).tick() == 1
    _drain(run_rig.app.delivery_worker)
    [data] = [d for d, _, _ in run_rig.sent]
    assert "context_snapshot" not in data["data"]          # real delivery: no snapshot for a restricted key
    assert set(data["data"]) == {"run_id", "profile", "status"}
