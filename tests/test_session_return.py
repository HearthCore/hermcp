"""Drive #263 through the real MCP RPC, Ledger producers and durable outbox on synthetic state."""

import base64
import json
import sqlite3
import time
from dataclasses import replace

import pytest
from starlette.testclient import TestClient

from hermcp.adapters import approval_events, clarify_events, session_events, session_return as route
from hermcp.adapters.inbox_store import get_inbox
from hermcp.adapters.mcp_events_service import EventsService
from hermcp.adapters.mcp_events_worker import DeliveryWorker
from hermcp.adapters.run_watcher import RunWatcher
from hermcp.keys import KeyStore
from hermcp.scopes import Scopes
from hermcp.settings import load_settings

SECRET = "whsec_" + base64.b64encode(b"synthetic-session-return-key-for-tests").decode()
PROFILE = "default"


@pytest.fixture
def env(happ, home, tmp_path):
    settings = load_settings({"HERMES_HOME": str(home), "HERMCP_MCP_EVENTS": "1"})
    box = get_inbox(settings)
    native = home / "state.db"
    with sqlite3.connect(native) as db:
        db.execute("""CREATE TABLE sessions (id TEXT PRIMARY KEY, parent_session_id TEXT, source TEXT,
                    end_reason TEXT, started_at REAL, model_config TEXT)""")
    keys = KeyStore(tmp_path / "session-return-keys.json")
    key, token = keys.create("primary", Scopes(toolsets=["inbox", "sessions"], profiles=[PROFILE],
                                               approvals=True, clarify=True))
    sent = []

    def post(url, body, headers, **options):
        event = json.loads(body)
        if "challenge" in event:
            return 200, json.dumps({"challenge": event["challenge"]}).encode()
        sent.append((url, event))
        return 200, b"{}"

    happ.keystore = keys
    happ.events_service = EventsService(box, keys, post=post)
    client = TestClient(happ.app)

    def rpc(method, params, bearer=token):
        return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                           headers={"Authorization": f"Bearer {bearer}"}).json()

    def insert(sid, parent=None, *, source="api", end=None, **markers):
        with sqlite3.connect(native) as db:
            db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?)",
                       (sid, parent, source, end, time.time(), json.dumps(markers)))

    def drain(clock=time.time):
        worker = DeliveryWorker(box, keys, post=post, clock=clock)
        for _ in range(300):
            if not worker.tick():
                return
        pytest.fail("outbox failed to drain")

    return rpc, insert, box, keys, key, sent, drain


def subscription(sid, *, workflow=False, url="root", profile=PROFILE, name=route.UPDATED):
    return {"name": name, "arguments": {"profile": profile, ("workflow_session_id" if workflow else "session_id"): sid},
            "delivery": {"mode": "webhook", "url": f"https://callback.example/{url}", "secret": SECRET}}


def turn(box, sid, tid, status="completed"):
    return session_events.emit_settled_turn(box, profile=PROFILE, session_id=sid, run_id=tid, turn_id=tid,
                                             status=status, summary="private turn text")


def approval(box, sid, req):
    return box.open_approval(approval_key=req, summary="private summary", profile=PROFILE,
                             origin="hook", session_id=sid, approval_id=req, action="private command")


def clarify(box, sid, req):
    return clarify_events.emit(box=box, name=clarify_events.REQUESTED, profile=PROFILE, run_id="run",
                               session_id=sid, clarify={"request_id": req, "question": "private question"}, origin={})


def test_mcp_session_return_across_compaction_and_restart(env):
    rpc, insert, box, _, _, sent, drain = env
    insert("A")
    turn(box, "A", "turn1")
    params = subscription("A")
    catalog = {event["name"]: event for event in rpc("events/list", {})["result"]["events"]}
    assert set(catalog[route.UPDATED]["selectorKinds"]) == {route.SESSION, route.WORKFLOW}
    sub = rpc("events/subscribe", params)["result"]
    assert sub["session"] == {"root_session_id": "A", "current_session_id": "A", "compression_hops": 0}
    with sqlite3.connect(f"{box.settings.hermes_home}/state.db") as db:
        db.execute("UPDATE sessions SET end_reason='compression' WHERE id='A'")
    assert "error" in rpc("events/subscribe", params)  # successor has yet to be published
    insert("A2", "A")
    turn(box, "A2", "turn2")
    turn(box, "A2", "turn2")  # repeated hook
    req = "approval2"
    approval(box, "A2", req)
    box.settle_approval(approval_key=req, decision="deny")
    clarify(box, "A2", "clarify2")

    # An existing exact subscription keeps its old selector and its original payload.
    exact = subscription("A2", name=route.TURN, url="exact")
    assert "result" in rpc("events/subscribe", exact)
    turn(box, "A2", "turn3")
    result = rpc("events/subscribe", params)["result"]
    assert result["id"] == sub["id"]
    assert result["session"] == {"root_session_id": "A", "current_session_id": "A2", "compression_hops": 1}
    drain()
    events = [msg for url, msg in sent if url.endswith("/root")]
    assert [e["data"]["source_event"] for e in events] == [
        route.TURN, route.TURN, approval_events.REQUESTED, approval_events.DECIDED, clarify_events.REQUESTED, route.TURN]
    assert [e["data"]["current_session_id"] for e in events] == ["A", "A2", "A2", "A2", "A2", "A2"]
    assert events[3]["data"]["decision"] == "deny"
    assert len({e["eventId"] for e in events}) == len(events)
    assert "private" not in repr(events)
    [exact_message] = [msg for url, msg in sent if url.endswith("/exact")]
    assert exact_message["data"]["summary"] == "private turn text"
    drain()  # a fresh delivery worker only sees pending rows
    assert len(sent) == len(events) + 1
    assert "error" in rpc("events/subscribe", subscription("A2"))
    assert rpc("events/unsubscribe", params)["result"] == {}
    turn(box, "A2", "turn4")
    drain()
    assert [msg for url, msg in sent if url.endswith("/root")] == events


def test_workflow_routes_only_direct_worker_controls_of_named_chat(env):
    rpc, insert, box, _, _, sent, drain = env
    insert("botA", source="api", _named_chat="Bot Chat A", end="compression")
    insert("botA2", "botA", source="api", _named_chat="Bot Chat A")
    insert("B", "botA2", source="subagent", _delegate_from="botA2", end="compression")
    insert("B2", "B", source="subagent", _delegate_from="botA2")
    insert("C", "botA", source="subagent", _delegate_from="botA")
    insert("D", "B2", source="subagent", _delegate_from="B2")
    insert("branch", "botA", _branched_from="botA")
    insert("reset", "botA", _reset_from="botA")
    insert("adopted", "botA", source="subagent", _delegate_from="botA", _chat_adopted=True)
    insert("botB", source="api", _named_chat="Bot Chat B")
    assert "result" in rpc("events/subscribe", subscription("botA", workflow=True, url="workflow"))
    assert "result" in rpc("events/subscribe", subscription("botA"))
    for sid in ("B2", "C", "D", "branch", "reset", "adopted", "botB"):
        approval(box, sid, f"approval-{sid}")
        clarify(box, sid, f"clarify-{sid}")
        turn(box, sid, f"turn-{sid}")
    turn(box, "botA2", "turn-root")
    drain()
    assert [msg["data"]["source_session_id"] for url, msg in sent if url.endswith("/workflow")] == [
        "B2", "B2", "C", "C", "botA2"]
    assert [msg["data"]["source_session_id"] for url, msg in sent if url.endswith("/root")] == ["botA2"]
    assert {msg["data"]["current_session_id"] for _, msg in sent} == {"botA2"}
    assert sent[-1][1]["eventId"] == sent[-2][1]["eventId"]


def test_watcher_terminal_proof_ownership_and_loss(env):
    rpc, insert, box, keys, key, sent, drain = env
    insert("A")
    insert("B", "A", source="subagent", _delegate_from="A")
    foreign, _ = keys.create("foreign", Scopes(toolsets=["inbox", "sessions"], profiles=[PROFILE]))
    assert "result" in rpc("events/subscribe", subscription("A", workflow=True))
    for run_id, owner in (("completed", key), ("failed", key), ("interrupted", key), ("cancelled", key),
                          ("foreign", foreign), ("child", key), ("unproven", key), ("expire", key)):
        box.add_watch(run_id=run_id, profile=PROFILE, session_id="A", key_id=owner.id, key_name=owner.name)

    def fetch(profile, run_id):
        assert profile == PROFILE
        return 200, {"run_id": "other" if run_id == "unproven" else run_id,
                     "session_id": "B" if run_id == "child" else "A",
                     "status": {"interrupted": "interrupted", "failed": "failed", "child": "failed", "cancelled": "cancelled",
                                "expire": "running"}.get(run_id, "completed"),
                     "error": "private run error"}

    RunWatcher(box.settings, fetch=fetch).tick()
    expires = time.time() + 2
    with box._session() as db:
        db.execute("UPDATE watches SET expires_at=? WHERE run_id='expire'", (expires,))
    box.settle_watches(expires)
    drain(clock=lambda: expires + 0.1)
    events = [msg["data"] for _, msg in sent]
    assert [(e["run_id"], e["status"]) for e in events] == [
        ("completed", "completed"), ("failed", "failed"), ("interrupted", "interrupted"),
        ("cancelled", "cancelled"), ("expire", "lost")]
    assert events[-1]["reason"] == "watch_expired"
    assert "private" not in repr(events)


@pytest.mark.parametrize("loss", ["gateway_404", "watch_ttl"])
def test_disabled_events_do_not_project_loss_for_a_previously_proven_watch(env, loss):
    rpc, insert, box, _, key, sent, drain = env
    insert("A")
    run_id = "watched_run"
    box.add_watch(run_id=run_id, profile=PROFILE, session_id="A", key_id=key.id, key_name=key.name)
    assert "result" in rpc("events/subscribe", subscription("A"))
    exact = {"name": route.RUN_SETTLED, "arguments": {"profile": PROFILE, "run_id": run_id},
             "delivery": subscription("A", url="exact")["delivery"]}
    # The persisted exact subscription supplies the independent watch-expiry path.
    assert "result" in rpc("events/subscribe", exact)
    RunWatcher(box.settings, fetch=lambda *_: (
        200, {"run_id": run_id, "session_id": "A", "status": "running"}
    )).tick()
    assert box.get_watch(run_id)["native_session_id"] == "A"

    settings = replace(box.settings, mcp_events=False)
    disabled = get_inbox(settings)
    now = time.time()
    if loss == "watch_ttl":
        with disabled._session() as db:
            db.execute("UPDATE watches SET expires_at=? WHERE run_id=?", (now, run_id))
        assert disabled.settle_watches(now) == 1
    else:
        watcher = RunWatcher(settings, fetch=lambda *_: (404, {}), clock=lambda: now)
        for _ in range(3):
            watcher.tick()
            now += 120

    assert disabled.terminal_event(run_id)["kind"] == "run_lost"
    with disabled._session() as db:
        assert db.execute("SELECT 1 FROM events WHERE kind=?", (route.UPDATED,)).fetchone() is None
    drain()
    assert [message["name"] for _, message in sent] == [route.RUN_SETTLED]


def test_current_authorization_and_ambiguous_lineage_are_rechecked_before_callback(env):
    rpc, insert, box, keys, key, sent, drain = env
    insert("A", end="compression")
    insert("A2", "A")
    insert("other")
    assert "error" in rpc("events/subscribe", subscription("A", profile="foreign"))
    assert "error" in rpc("events/subscribe", subscription("missing"))
    assert "result" in rpc("events/subscribe", subscription("A"))
    turn(box, "A2", "settled")
    insert("A3", "A")  # conflicting native continuation after enqueue
    assert "error" in rpc("events/subscribe", subscription("A"))
    drain()
    assert sent == []
    assert "result" in rpc("events/subscribe", subscription("other", url="other"))
    turn(box, "other", "revoked")
    keys.rotate(key.id)
    drain()
    assert sent == []


def test_umbrella_does_not_grant_control_scopes(env):
    rpc, insert, box, keys, _, sent, drain = env
    insert("A")
    _, token = keys.create("limited", Scopes(toolsets=["inbox", "sessions"], profiles=[PROFILE]))
    assert "result" in rpc("events/subscribe", subscription("A"), token)
    approval(box, "A", "hidden-approval")
    clarify(box, "A", "hidden-clarify")
    turn(box, "A", "visible-turn")
    drain()
    assert [msg["data"]["turn_id"] for _, msg in sent] == ["visible-turn"]


def test_replay_is_bounded_and_refresh_does_not_resend(env, monkeypatch):
    rpc, insert, box, _, _, sent, drain = env
    monkeypatch.setattr(route, "CATCHUP", 2)
    insert("A")
    for tid in ("old", "newer", "latest"):
        turn(box, "A", tid)
    params = subscription("A")
    sub = rpc("events/subscribe", params)["result"]
    drain()
    assert [msg["data"]["turn_id"] for _, msg in sent] == ["newer", "latest"]
    assert rpc("events/subscribe", params)["result"]["id"] == sub["id"]
    drain()
    assert [msg["data"]["turn_id"] for _, msg in sent] == ["newer", "latest"]


def filtered(sid, reasons, *, url="filtered", workflow=False):
    params = subscription(sid, url=url, workflow=workflow)
    params["arguments"]["reasons"] = reasons
    return params


def _to(sent, url):
    return [msg for target, msg in sent if target.endswith(f"/{url}")]


def test_reason_filter_selects_by_verified_evidence_and_leaves_unfiltered_alone(env):
    rpc, insert, box, _, key, sent, drain = env
    insert("A")
    box.add_watch(run_id="watched", profile=PROFILE, session_id="A", key_id=key.id, key_name=key.name)
    assert "reasons" not in rpc("events/subscribe", subscription("A", url="all"))["result"]
    one = rpc("events/subscribe", filtered("A", ["failed", "attention", "failed"]))["result"]
    assert one["reasons"] == ["attention", "failed"]
    assert rpc("events/subscribe", filtered("A", ["attention", "failed"]))["result"]["id"] == one["id"]
    assert rpc("events/subscribe", filtered("A", ["settled"], url="settled"))["result"]["reasons"] == ["settled"]
    assert "result" in rpc("events/subscribe", filtered("A", ["resolved", "cancelled", "expired", "lost"], url="rest"))

    approval(box, "A", "ap1")
    box.settle_approval(approval_key="ap1", decision="deny")
    clarify(box, "A", "cl1")
    turn(box, "A", "t-ok")
    turn(box, "A", "t-failed", "failed")
    turn(box, "A", "t-int", "interrupted")
    turn(box, "A", "t-cancel", "cancelled")
    RunWatcher(box.settings, fetch=lambda profile, run_id: (
        200, {"run_id": run_id, "session_id": "A", "status": "completed"})).tick()
    drain()

    def statuses(url):
        return [(e["data"]["source_event"].split(".")[1], e["data"]["status"]) for e in _to(sent, url)]

    assert statuses("filtered") == [("approval", "requested"), ("clarify", "requested"),
                                    ("session", "failed"), ("session", "interrupted")]
    assert statuses("settled") == [("session", "completed"), ("run", "completed")]
    assert statuses("rest") == [("approval", "decided"), ("session", "cancelled")]
    everything = {e["eventId"] for e in _to(sent, "all")}
    assert len(everything) == 8
    matched = [e["eventId"] for url in ("filtered", "settled", "rest") for e in _to(sent, url)]
    assert sorted(matched) == sorted(everything)  # one reason per event, same stable IDs, no new events
    unfiltered = {e["eventId"]: e for e in _to(sent, "all")}
    assert all(e == unfiltered[e["eventId"]] for url in ("filtered", "settled", "rest") for e in _to(sent, url))


@pytest.mark.parametrize("reasons", [[], "failed", None, ["done"], ["failed", 1], [["failed"]], ["failed"] * 33])
def test_invalid_reason_filters_are_refused_with_the_allowed_values(env, reasons):
    rpc, insert, box, _, _, sent, drain = env
    insert("A")
    error = rpc("events/subscribe", filtered("A", reasons))["error"]
    assert "reasons" in error["message"] and "attention" in error["message"]
    turn(box, "A", "t1")
    drain()
    assert sent == []


def test_reason_filter_exists_only_on_the_session_event(env):
    rpc, insert, *_ = env
    insert("A")
    turn_params = subscription("A", name=route.TURN)
    turn_params["arguments"]["reasons"] = ["failed"]
    assert "error" in rpc("events/subscribe", turn_params)
    typed = {"selector": {"kind": route.SESSION, "keys": {"profile": PROFILE, "session_id": "A", "reasons": "failed"}},
             "eventTypes": [route.UPDATED], "delivery": subscription("A")["delivery"]}
    assert "error" in rpc("events/subscribe", typed)
    catalog = {event["name"]: event for event in rpc("events/list", {})["result"]["events"]}
    declared = catalog[route.UPDATED]["inputSchema"]["properties"]["reasons"]
    assert declared["items"]["enum"] == list(route.REASONS) and declared["minItems"] == 1
    assert catalog[route.UPDATED]["inputSchema"]["required"] == ["profile"]


def test_filtered_catchup_restart_unsubscribe_and_revocation(env, monkeypatch):
    rpc, insert, box, keys, key, sent, drain = env
    monkeypatch.setattr(route, "CATCHUP", 2)
    insert("A")
    for n, status in enumerate(("failed", "failed", "completed", "completed", "completed")):
        turn(box, "A", f"t{n}", status)
    params = filtered("A", ["failed"])
    assert "result" in rpc("events/subscribe", params)
    drain()  # the bound counts matching events: newer non-matching ones do not crowd them out
    assert [e["data"]["turn_id"] for e in _to(sent, "filtered")] == ["t0", "t1"]
    assert "result" in rpc("events/subscribe", params)
    drain()
    assert len(sent) == 2

    assert rpc("events/unsubscribe", params)["result"] == {}
    turn(box, "A", "after", "failed")
    drain()
    assert len(sent) == 2

    assert "result" in rpc("events/subscribe", filtered("A", ["failed"], url="revoked"))
    drain()
    sent.clear()
    turn(box, "A", "queued", "failed")
    keys.revoke(key.name)
    drain()
    assert sent == []


def test_filter_does_not_grant_control_scopes(env):
    rpc, insert, box, keys, _, sent, drain = env
    insert("A")
    _, token = keys.create("reader", Scopes(toolsets=["inbox", "sessions"], profiles=[PROFILE]))
    assert "result" in rpc("events/subscribe", filtered("A", ["attention"]), token)
    approval(box, "A", "ap1")
    clarify(box, "A", "cl1")
    drain()
    assert sent == []


def test_every_projected_status_has_exactly_one_reason():
    statuses = {status for source in route.SOURCE_ID for status in route._statuses(source)}
    assert statuses <= set(route.REASON_BY_STATUS)
    assert set(route.REASON_BY_STATUS.values()) == set(route.REASONS)
