"""One approval set for approvals_pending, the overview and the run watch (t_b6cb4766, QA round 2).

A waiting authority run (pending_controls) and a gateway approval (bridge queue) are both listed by
approvals_pending; a prompt both sources report is counted once; a waiting run is listed before the
watcher's next tick; a dead bridge does not hide run approvals; a bridge approval is answered once.
Fake gateway state and a fake AF_UNIX bridge only, no real gateway or ~/.hermes.
"""
import json

import pytest

from hermcp.adapters import approval_events

from hermcp.adapters.inbox_store import get_inbox
from hermcp.settings import load_settings
from hermcp.tools import approvals as appr

import test_approvals_multiplex
from test_approvals_multiplex import FakeBridge, caller, gateway_state, owner

# Expose the original fixture for pytest's module-level fixture discovery.
mhome = test_approvals_multiplex.mhome

P1_KEY = "agent:p1:telegram:dm:333"
RUN = "run_t1"


def _waiting(rid: str) -> dict:
    return {"status": "waiting_for_approval", "execution_generation": 3,
            "pending_controls": [{"kind": "approval", "prompt_id": rid, "choices": ["once", "deny"],
                                  "command": "rm -rf /tmp/x", "description": "cleanup"}]}


@pytest.fixture()
def gw(monkeypatch):
    """Per-run GET /v1/runs/<id> answers; a missing run id answers 404."""
    state: dict = {}

    def fake(settings, method, path, **kw):
        return state.get(path.rsplit("/", 1)[-1], (404, {}))

    monkeypatch.setattr(appr.hapi, "request_status", fake)
    return state


def _watch(home, run=RUN, profile="p1"):
    settings = load_settings({"HERMES_HOME": str(home), "HERMCP_ALLOWED_HOSTS": "testserver"})
    get_inbox(settings).add_watch(run_id=run, profile=profile, session_id=None, key_id="k1", key_name="p1-key")
    return settings


def _open_row(home, rid: str, run=RUN, profile="p1"):
    settings = load_settings({"HERMES_HOME": str(home), "HERMCP_ALLOWED_HOSTS": "testserver"})
    get_inbox(settings).open_approval(approval_key=f"run:{run}:{rid}", summary="waiting", profile=profile,
                                      origin="watcher", run_id=run, approval_id=rid, action="rm x",
                                      surface="run")


def test_waiting_run_is_listed_before_the_watcher_tick(mhome, gw):
    """Watch open, run waits, no inbox row yet (no tick): approvals_pending already counts it."""
    FakeBridge(owner(mhome, "p1"), pending=[])
    _watch(mhome)
    gw[RUN] = (200, _waiting("rq-live"))
    r = caller(mhome)("p1", "approvals_pending")
    assert r["ok"], r
    out = r["result"]
    assert out["count"] == 1 and out["pending"] == []
    (run,) = out["run_pending"]
    assert run["request_id"] == "rq-live" and run["verified"] is True and run["run_id"] == RUN
    assert run["choices"] == ["once", "deny"] and run["source"] == "run_live"
    assert run["answer_with"] == "chat_run_approval"


def test_one_prompt_listed_by_bridge_and_run_is_counted_once(mhome, gw):
    FakeBridge(owner(mhome, "p1"), pending=[{"session_key": P1_KEY, "request_id": "rq1",
                                              "command": "rm x", "allowed_choices": ["once", "deny"]}])
    _watch(mhome)
    _open_row(mhome, "rq1")
    gw[RUN] = (200, _waiting("rq1"))
    out = caller(mhome)("p1", "approvals_pending")["result"]
    assert out["count"] == 1
    assert [p["request_id"] for p in out["pending"]] == ["rq1"]
    assert out["run_pending"] == []                       # the bridge entry answers it, not chat_run_approval


def test_dead_bridge_keeps_the_run_approval(mhome, gw):
    """No bridge socket: the run approval is still listed, with the bridge reason next to it."""
    _watch(mhome)
    gw[RUN] = (200, _waiting("rq2"))
    out = caller(mhome)("p1", "approvals_pending")["result"]
    assert out["count"] == 1 and out["pending"] == []
    assert [r["request_id"] for r in out["run_pending"]] == ["rq2"]
    assert "not reachable" in out["bridge_error"]


def test_dead_bridge_without_run_approvals_still_fails(mhome, gw):
    r = caller(mhome)("p1", "approvals_pending")
    assert r["ok"] is False and r["error"]["code"] == "adapter_error"


def test_bridge_approval_answers_once_then_is_not_pending(mhome, gw):
    """A waiting authority run whose prompt sits in the bridge queue: listed once, answered once via approvals_answer."""
    _watch(mhome)
    gw[RUN] = (200, _waiting("rq-b2"))                  # the run really waits on rq-b2 (pending_controls)
    fb = FakeBridge(owner(mhome, "p1"), pending=[{"session_key": P1_KEY, "request_id": "rq-b2",
                                                   "command": "rm -rf /tmp/x", "allowed_choices": ["once", "deny"]}])
    call = caller(mhome)
    out = call("p1", "approvals_pending")["result"]
    assert out["count"] == 1
    assert [p["request_id"] for p in out["pending"]] == ["rq-b2"]
    assert out["run_pending"] == []                     # the bridge entry answers it, not chat_run_approval
    r = call("p1", "approvals_answer", session_key=P1_KEY, request_id="rq-b2", choice="once")
    assert r["ok"] and r["result"]["applied"] is True
    answered = [req for req in fb.seen if req.get("op") == "answer"]
    assert answered and answered[0]["request_id"] == "rq-b2" and answered[0]["choice"] == "once"
    fb.answer = {"ok": False, "error": "approval_not_pending"}          # the gateway no longer holds it
    r2 = call("p1", "approvals_answer", session_key=P1_KEY, request_id="rq-b2", choice="once")
    assert r2["ok"] is False and r2["error"]["code"] == "approval_not_pending"
    assert len([req for req in fb.seen if req.get("op") == "answer"]) == 2


def test_overview_counts_the_waiting_run_like_approvals_pending(mhome, gw):
    """orchestration_overview must report the same count as approvals_pending for a waiting run."""
    gateway_state(mhome, ["p1"])                        # the overview counts only profiles the gateway serves
    FakeBridge(owner(mhome, "p1"), pending=[])
    _watch(mhome)
    gw[RUN] = (200, _waiting("rq-ov"))
    call = caller(mhome)
    pending = call("p1", "approvals_pending")["result"]
    assert pending["count"] == 1
    ov = call("adm", "orchestration_overview", skills=False)
    assert ov["ok"], ov
    assert ov["result"]["approvals_pending"]["p1"] == pending["count"]


def test_run_that_no_longer_waits_is_not_counted(mhome, gw):
    _watch(mhome)
    _open_row(mhome, "rq3")
    gw[RUN] = (200, {"status": "completed", "pending_controls": []})
    FakeBridge(owner(mhome, "p1"), pending=[])
    out = caller(mhome)("p1", "approvals_pending")["result"]
    assert out["count"] == 0 and out["run_pending"] == []


def test_run_approvals_exclude_is_the_only_dedupe_input(mhome, gw):
    """run_approvals itself keeps the prompt unless the caller passes it in exclude_request_ids."""
    settings = _watch(mhome)
    gw[RUN] = (200, _waiting("rq4"))
    assert [r["request_id"] for r in appr.run_approvals(settings, "p1")] == ["rq4"]
    assert appr.run_approvals(settings, "p1", exclude_request_ids={"rq4"}) == []


def test_bridge_answer_settles_exact_watcher_row_for_api_session(mhome, gw):
    """The API hook lacks an ID, the watcher lacks a bridge key; both describe this one prompt."""
    settings = _watch(mhome)
    box = get_inbox(settings)
    session_id = "run_session"
    session_key = f"agent:p1:api_server:dm:{session_id}"
    request_id = "rq-api"
    box.open_approval(approval_key="hook-api", summary="waiting", profile="p1", origin="hook",
                      session_key=session_key, session_id=session_id, run_id=session_id)
    box.open_approval(approval_key="watch-api", summary="waiting", profile="p1", origin="watcher",
                      run_id=RUN, session_id=session_id, approval_id=request_id)
    box.open_approval(approval_key="foreign-profile", summary="waiting", profile="other", origin="watcher",
                      run_id="run_foreign", session_id=session_id, approval_id=request_id)
    box.open_approval(approval_key="foreign-session", summary="waiting", profile="p1", origin="watcher",
                      run_id="run_other", session_id="run_other", approval_id=request_id)
    box.open_approval(approval_key="other-request", summary="waiting", profile="p1", origin="watcher",
                      run_id="run_other2", session_id=session_id, approval_id="rq-other")
    FakeBridge(owner(mhome, "p1"), pending=[{"session_key": session_key, "request_id": request_id,
                                           "command": "synthetic", "allowed_choices": ["once", "deny"]}])
    gw[RUN] = (200, _waiting(request_id))
    r = caller(mhome)("p1", "approvals_answer", session_key=session_key, request_id=request_id, choice="deny")
    assert r["ok"] and r["result"]["applied"]
    assert box.get_approval("hook-api")["approval_state"] == "denied"
    assert box.get_approval("watch-api")["approval_state"] == "denied"
    for other in ("foreign-profile", "foreign-session", "other-request"):
        assert box.get_approval(other)["approval_state"] == "waiting"
    # The next watcher pass must not emit expired for the answered prompt.
    assert box.close_run_approvals(RUN) == []
    with box._session() as db:
        events = [(row["kind"], json.loads(row["event_payload"])) for row in db.execute(
            "SELECT kind,event_payload FROM events WHERE origin='mcp_event' ORDER BY id")]
    scoped = [(kind, payload) for kind, payload in events if
              (payload["profile"], payload["session_id"], payload["approval_id"]) ==
              ("p1", session_id, request_id)]
    assert [kind for kind, _ in scoped] == [approval_events.REQUESTED, approval_events.DECIDED]
    assert scoped[-1][1]["decision"] == "deny"
