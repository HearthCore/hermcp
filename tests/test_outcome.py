"""The `outcome` block of the run operations and the capability report (#270)."""
import pytest

# ruff: noqa: F811 - `gw` and `rig` are fixtures taken from test_chat_send
from hermcp import outcome as OC
from hermcp.tests.test_chat_send import GW, gw, rig  # noqa: F401


def facts(o):
    return (o["admission"], o["execution"], o["completion"], o["effect"], o["retry"])


def test_status_mapping_never_invents_a_success():
    assert OC.from_status("completed") == ("ended", "succeeded")
    for status in ("cancelled", "stopped"):
        assert OC.from_status(status) == ("ended", "cancelled")
    for status in ("failed", "error", "interrupted"):
        assert OC.from_status(status) == ("ended", "failed")
    for status in (None, "", "lost", "done", "unknown"):
        assert OC.from_status(status) == ("unknown", "unknown")


def test_build_refuses_values_outside_the_vocabulary():
    with pytest.raises(ValueError):
        OC.build("run.start", target={}, admission="maybe", execution="unknown", completion="unknown",
                 effect="none", retry="never")


def test_admission_is_not_execution_and_completion_comes_from_the_status(rig):
    t = rig.tok()
    ok, r = rig.call(t, "chat_send", message="hello", request_key="req-outcome-0001")
    o = r["outcome"]
    assert ok and o["contract"] == 1 and o["operation"] == "run.start"
    assert facts(o) == ("accepted", "not_confirmed", "pending", "accepted", "same_key")
    assert o["target"] == {"profile": "default", "run_id": "run_1", "session_id": "run_1",
                           "request_key": "req-outcome-0001"}
    assert o["next"] == {"tool": "chat_run_status", "call": "direct",
                         "params": {"run_id": "run_1", "profile": "default"}}
    assert o["watch"] == {"state": "registered"}

    GW.runs["run_1"].update(status="completed", output="pong")
    ok, s = rig.call(t, "chat_run_status", run_id="run_1")
    assert facts(s["outcome"]) == ("accepted", "ended", "succeeded", "none", "safe")
    assert s["outcome"]["evidence"]["source"] == "run_status" and s["outcome"]["next"] is None

    ok, replay = rig.call(t, "chat_send", message="hello", request_key="req-outcome-0001", wait_seconds=2)
    assert replay["replayed"] and facts(replay["outcome"])[:3] == ("accepted", "ended", "succeeded")
    assert len(GW.posts) == 2 and len(GW.runs) == 1


def test_unanswered_send_is_unknown_and_asks_for_a_read_first(rig):
    GW.post_code = 503
    ok, r = rig.call(rig.tok(), "chat_send", message="x")
    o = r["outcome"]
    assert ok and r["status"] == "start_unconfirmed"
    assert facts(o) == ("unknown", "unknown", "unknown", "unknown", "read_first")
    assert o["next"]["tool"] == "chat_conversations" and o["watch"]["state"] == "not_registered"


def test_refused_send_changed_nothing(rig):
    GW.post_code = 400
    ok, e = rig.call(rig.tok(), "chat_send", message="x")
    assert not ok and e["code"] == "api_error"
    assert facts(e["outcome"]) == ("refused", "unknown", "unknown", "none", "never")


def test_unknown_run_is_not_reported_as_ended(rig):
    ok, e = rig.call(rig.tok(), "chat_run_status", run_id="run_gone")
    assert not ok
    o = e["outcome"]
    assert facts(o) == ("none", "unknown", "unknown", "none", "never")
    assert o["next"]["tool"] == "inbox_poll"


def test_unreachable_gateway_is_safe_to_read_again_and_reports_no_effect(rig):
    t = rig.tok()
    rig.call(t, "chat_send", message="x")
    rig.app.settings.hermes_api_url = "http://127.0.0.1:1"
    ok, e = rig.call(t, "chat_run_status", run_id="run_1")
    assert not ok and facts(e["outcome"]) == ("none", "unknown", "unknown", "none", "safe")
    ok, e = rig.call(t, "chat_run_cancel", run_id="run_1")
    assert not ok and facts(e["outcome"]) == ("refused", "unknown", "unknown", "none", "safe")


def test_cancel_of_a_running_run_is_accepted_not_done(rig):
    t = rig.tok()
    rig.call(t, "chat_send", message="x")
    GW.runs["run_1"].update(status="running")
    ok, c = rig.call(t, "chat_run_cancel", run_id="run_1", dry_run=True)
    assert ok and c["dry_run"] and "outcome" not in c
    GW.post_code = 503
    ok, e = rig.call(t, "chat_run_cancel", run_id="run_1")
    assert not ok and facts(e["outcome"]) == ("unknown", "unknown", "unknown", "unknown", "read_first")


def test_waiting_run_names_the_blocker_without_the_approvals_scope(rig):
    t = rig.tok()
    rig.call(t, "chat_send", message="x")
    GW.runs["run_1"].update(status="waiting_for_approval")
    ok, s = rig.call(t, "chat_run_status", run_id="run_1")
    o = s["outcome"]
    assert (o["execution"], o["completion"], o["next"]) == ("waiting", "pending", None)
    assert "may not" in o["next_blocked"]


def test_stale_controls_say_nothing_was_applied(rig):
    t = rig.tok()
    rig.call(t, "chat_send", message="x")
    GW.runs["run_1"].update(status="completed")
    ok, e = rig.call(t, "chat_run_steer", run_id="run_1", message="hey")
    assert not ok and e["code"] == "run_not_running"
    assert facts(e["outcome"]) == ("refused", "unknown", "unknown", "none", "never")
    ok, c = rig.call(t, "chat_run_cancel", run_id="run_1")
    assert ok and c["applied"] is False
    assert facts(c["outcome"]) == ("accepted", "ended", "succeeded", "none", "safe")


def test_hermes_call_returns_the_same_block(rig):
    t = rig.tok()
    rig.call(t, "chat_send", message="x")
    ok, direct = rig.call(t, "chat_run_status", run_id="run_1")
    ok, meta = rig.call(t, "hermes_call", name="chat_run_status", args={"run_id": "run_1"})
    drop = lambda o: {k: v for k, v in o.items() if k != "evidence"}  # noqa: E731
    assert drop(meta["outcome"]) == drop(direct["outcome"])


def test_capabilities_separate_disabled_restricted_and_unknown(rig):
    t = rig.tok(toolsets=["chat", "inbox", "status"])
    ok, r = rig.call(t, "gateway")
    c = r["capabilities"]
    assert c["result_contract"] == 1 and c["transport"] == "ok"
    assert (c["runs"], c["run_watch"], c["events"]) == ("available", "available", "disabled")
    ok, r = rig.call(rig.tok(toolsets=["status"]), "gateway")
    assert (r["capabilities"]["runs"], r["capabilities"]["events"]) == ("restricted", "restricted")
    (rig.home / "gateway_state.json").write_text("{}")
    ok, r = rig.call(t, "gateway")
    assert r["capabilities"]["runs"] == "unknown"


def test_build_commit_reads_a_checkout_and_stays_empty_otherwise(tmp_path):
    assert OC.build_commit(tmp_path) is None
    (tmp_path / ".git" / "refs" / "heads").mkdir(parents=True)
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (tmp_path / ".git" / "refs" / "heads" / "main").write_text("a" * 40 + "\n")
    assert OC.build_commit(tmp_path) == "a" * 12
