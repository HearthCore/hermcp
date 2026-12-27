"""Watcher-side clarification lifecycle (#205): the transitions the native side makes.

The answer path emits its own answered/skipped; these tests cover the other producer, the run
watcher, which sees a clarification leave the run's pending_controls because the user answered it in
its own chat, it timed out, or the run ended/rotated. Same fake status source as
``test_run_watcher``; the Ledger claim keeps a transition from ever being emitted twice.
"""
import json

import pytest

from hermcp.adapters import clarify_events
import test_run_watcher                      # sibling test module (the suite runs it from its own dir)

Rig, st = test_run_watcher.Rig, test_run_watcher.st


@pytest.fixture()
def rig(home):
    return Rig(home, HERMCP_MCP_EVENTS="1")   # the slice is opt-in per settings, like every event slice


def _clarify(rid="c1", gen=4, deadline=None):
    entry = {"kind": "clarify", "prompt_id": rid, "execution_generation": gen, "question": "q?",
             "choices": ["A", "B"], "multi_select": False}
    if deadline is not None:
        entry["deadline_at"] = deadline
    return entry


def _typed(rig):
    """The clarify slice only: the same ledger carries the kanban/cron/lifecycle slices too."""
    with rig.box._session() as db:
        return [(r["kind"], json.loads(r["event_payload"])) for r in
                db.execute("SELECT kind,event_payload FROM events WHERE origin='mcp_event' ORDER BY id")
                if r["kind"] in clarify_events.EVENT_NAMES]


def _pending(*entries, status="waiting_for_approval", session_id="sess1"):
    return (200, {"object": "hermes.run", "run_id": "run_a", "status": status, "session_id": session_id,
                  "pending_controls": list(entries)})


def test_requested_once_then_answered_by_the_native_side(rig):
    rig.watch()
    rig.src.resp[("default", "run_a")] = _pending(_clarify())
    rig.tick()
    rig.tick()                                   # the same waiter again: still exactly one request
    names = [k for k, _ in _typed(rig)]
    assert names == [clarify_events.REQUESTED]
    payload = _typed(rig)[0][1]
    assert payload["clarify_id"] == "c1" and payload["execution_generation"] == 4
    assert payload["session_id"] == "sess1" and payload["status"] == "requested"
    assert "question" not in payload and "choices" not in payload       # ids only

    rig.src.resp[("default", "run_a")] = _pending(status="running")     # answered in its own chat
    rig.tick()
    assert [k for k, _ in _typed(rig)] == [clarify_events.REQUESTED, clarify_events.ANSWERED]
    rig.src.resp[("default", "run_a")] = _pending()                     # the same set again
    rig.tick()
    assert [k for k, _ in _typed(rig)].count(clarify_events.ANSWERED) == 1   # never redelivered


def test_run_ending_cancels_a_still_waiting_clarification(rig):
    rig.watch()
    rig.src.resp[("default", "run_a")] = _pending(_clarify("c9"))
    rig.tick()
    rig.src.resp[("default", "run_a")] = st("completed", output="done", session_id="sess1")
    rig.tick()
    names = [k for k, _ in _typed(rig)]
    assert clarify_events.CANCELLED in names and clarify_events.ANSWERED not in names


def test_past_deadline_settles_as_expired(rig):
    rig.watch()
    rig.src.resp[("default", "run_a")] = _pending(_clarify("c5", deadline=rig.clock[0] - 1))
    rig.tick()
    rig.src.resp[("default", "run_a")] = _pending(status="running")
    rig.tick()
    assert [k for k, _ in _typed(rig)][1] == clarify_events.EXPIRED


def test_our_own_stop_cancels_not_answers(rig):
    rig.watch()
    rig.src.resp[("default", "run_a")] = _pending(_clarify("c7"))
    rig.tick()
    rig.box.note_control("run_a", "cancel")      # chat_run_cancel / chat_send mode=interrupt
    rig.src.resp[("default", "run_a")] = _pending(status="stopping")
    rig.tick()
    assert [k for k, _ in _typed(rig)][1] == clarify_events.CANCELLED


def test_no_projection_emits_nothing(rig):
    """An older Hermes status without pending_controls: no request, no guess."""
    rig.watch()
    rig.src.resp[("default", "run_a")] = st("running", session_id="sess1")
    rig.tick()
    assert _typed(rig) == []
