"""The session inspection view (#269): `sessions_get(inspect=true)` over a real Hermes store and a fake gateway."""
# ruff: noqa: F811 - `gw` and `rig` are fixtures taken from test_chat_send
import json
import sqlite3

import pytest

from hermcp.adapters.common import ensure_hermes_importable
from hermcp.adapters.inbox_store import get_inbox
from hermcp.tests.test_chat_send import GW, gw, rig  # noqa: F401

ROOT, TIP = "20260101_000000_root0001", "20260101_000100_tip00002"
TOOLSETS = ["chat", "inbox", "sessions", "approvals", "kanban"]


@pytest.fixture()
def store(rig):
    """A compacted conversation (root then tip), plus a helper to add more sessions."""
    ensure_hermes_importable()
    from hermes_state import SessionDB

    class Store:
        path = rig.home / "state.db"

        def add(self, sid, parent=None, config=None, end=None, title=None):
            # Hermes migrates its own queue table when a writer opens the store, so the reduced one must be gone.
            with sqlite3.connect(self.path) as con:
                con.execute("DROP TABLE IF EXISTS session_admissions")
            db = SessionDB(db_path=self.path)
            db.create_session(sid, "cli", model="m")
            db.close()
            with sqlite3.connect(self.path) as con:
                con.execute("UPDATE sessions SET parent_session_id=?, model_config=?, end_reason=?, "
                            "title=? WHERE id=?",
                            (parent, json.dumps(config) if config else None, end, title, sid))
            self.queue(sid)                                 # an empty, readable queue again

        def queue(self, sid, *turns):
            """The gateway's session FIFO, with only the columns hermcp reads (as test_run_control builds it)."""
            with sqlite3.connect(self.path) as con:
                con.execute("DROP TABLE IF EXISTS session_admissions")
                con.execute("CREATE TABLE session_admissions (seq INTEGER PRIMARY KEY AUTOINCREMENT, "
                            "request_id TEXT, principal_id TEXT, target_session_id TEXT, status TEXT)")
                con.executemany("INSERT INTO session_admissions (request_id, principal_id, target_session_id, "
                                "status) VALUES (?,?,?,?)",
                                [(run_id, principal, sid, status) for run_id, principal, status in turns])

    s = Store()
    s.add(ROOT, end="compression")
    s.add(TIP, parent=ROOT)
    return s


def key(rig, **scopes):
    return rig.tok(**{"toolsets": TOOLSETS, "approvals": True, "clarify": True, **scopes})


def look(rig, token, sid=ROOT, **args):
    ok, r = rig.call(token, "sessions_get", inspect=True, **({"session_id": sid} if sid else {}), **args)
    assert ok, r
    return r["inspection"]


def send(rig, token, sid=TIP, **args):
    ok, r = rig.call(token, "chat_send", message="hi", session_id=sid, **args)
    assert ok, r
    return r["run_id"]


def names(steps):
    return [s["tool"] for s in steps]


def test_compacted_idle_session_is_verified_and_offers_read_and_continue(rig, store):
    t = key(rig)
    ok, r = rig.call(t, "sessions_get", session_id=ROOT, inspect=True)
    assert ok and r["id"] == ROOT                                       # the existing fields stay
    v = r["inspection"]
    assert v["contract"] == 1
    assert v["identity"] == {"state": "verified", "requested_session_id": ROOT, "relationship": "root",
                             "root_session_id": ROOT, "current_session_id": TIP, "compression_hops": 1,
                             "archived": False}
    assert v["runs"] == {"state": "empty", "items": [], "queue": {"running": 0, "waiting": 0}}
    assert v["decisions"] == {"state": "empty", "items": []}
    assert v["links"] == {"state": "empty", "items": []}
    assert names(v["next"]["read"]) == ["sessions_messages"] and names(v["next"]["act"]) == ["chat_send"]
    assert v["next"]["act"][0]["params"]["session_id"] == TIP
    assert not GW.posts                                                 # no model turn, nothing claimed


def test_plain_call_is_unchanged(rig, store):
    ok, r = rig.call(key(rig), "sessions_get", session_id=ROOT)
    assert ok and "inspection" not in r


def test_exactly_one_selector_and_named_chat(rig, store):
    store.add("20260101_000200_bot00003", title="Bot Chat")
    t = key(rig)
    for args in ({}, {"session_id": ROOT, "named_chat": "Bot Chat"}):
        ok, e = rig.call(t, "sessions_get", inspect=True, **args)
        assert not ok and e["code"] == "invalid_arguments"
    v = look(rig, t, sid=None, named_chat="Bot Chat")
    assert v["identity"]["current_session_id"] == "20260101_000200_bot00003"
    assert v["identity"]["named_chat"] == "Bot Chat"
    ok, e = rig.call(t, "sessions_get", named_chat="No such chat", inspect=True)
    assert not ok and e["code"] == "named_chat_not_found"


def test_branch_delegate_and_ambiguous_sessions(rig, store):
    store.add("s_branch", parent=TIP, config={"_branched_from": TIP})
    store.add("s_fork", end="compression")
    store.add("s_fork_a", parent="s_fork")
    store.add("s_fork_b", parent="s_fork")
    t = key(rig)
    v = look(rig, t, "s_branch")
    assert v["identity"]["relationship"] == "branch" and v["identity"]["parent_session_id"] == TIP
    assert v["identity"]["current_session_id"] == "s_branch"
    v = look(rig, t, "s_fork_a")
    assert v["identity"]["state"] == "ambiguous" and "current_session_id" not in v["identity"]
    assert v["next"]["act"] == []                                       # nothing to continue on a guess


def test_archived_session_offers_no_continue(rig, store):
    with sqlite3.connect(store.path) as con:
        con.execute("UPDATE sessions SET archived=1 WHERE id=?", (TIP,))
    v = look(rig, key(rig))
    assert v["identity"]["archived"] is True and v["next"]["act"] == []


def test_waiting_run_carries_its_decision_without_the_command(rig, store):
    t = key(rig)
    run = send(rig, t)
    GW.runs[run].update(status="waiting_for_approval", session_id=TIP,
                        approval={"request_id": "ap-1", "command": "rm -rf /secret", "description": "danger"})
    v = look(rig, t)
    [item] = v["runs"]["items"]
    assert (item["run_id"], item["execution"], item["own"]) == (run, "waiting", True)
    assert item["evidence"] == {"source": "run_status"} and item["session_id"] == TIP
    [dec] = v["decisions"]["items"]
    assert (dec["kind"], dec["run_id"], dec["request_id"]) == ("approval", run, "ap-1")
    assert dec["next"]["tool"] == "approvals_pending"
    assert "secret" not in json.dumps(v)
    assert names(v["next"]["act"]) == ["chat_run_steer", "chat_run_cancel"]


def test_several_runs_another_clients_run_and_another_door(rig, store):
    mine, other = key(rig), key(rig)
    first = send(rig, mine)
    second = send(rig, other)
    GW.runs[first]["status"] = "running"
    store.queue(TIP, (first, "api", "started"), (second, "api", "queued"), ("tg-1", "telegram", "queued"))
    v = look(rig, mine)
    items = v["runs"]["items"]
    assert [(i["run_id"], i["own"]) for i in items] == [(first, True), (second, False), (None, False)]
    assert v["runs"]["queue"] == {"running": 1, "waiting": 2}
    assert [s["params"]["run_id"] for s in v["next"]["act"]] == [first, first]     # never the foreign run
    assert v["decisions"]["state"] == "unknown"                         # the other door is not checked


def test_finished_run_is_not_active(rig, store):
    t = key(rig)
    run = send(rig, t)
    GW.runs[run].update(status="completed")
    v = look(rig, t)
    assert v["runs"]["state"] == "empty"
    assert v["runs"]["recently_ended"] == [{"run_id": run, "completion": "succeeded"}]


def test_unreadable_queue_is_unknown_not_empty(rig, store):
    with sqlite3.connect(store.path) as con:
        con.execute("DROP TABLE session_admissions")
    v = look(rig, key(rig))
    assert v["runs"]["state"] == "unknown" and v["decisions"]["state"] == "unknown"
    assert v["next"]["act"] == []


def test_restricted_and_revoked_scopes(rig, store):
    t = key(rig)
    run = send(rig, t)
    GW.runs[run].update(status="waiting_for_approval", approval={"request_id": "ap-1"})
    v = look(rig, key(rig, toolsets=["sessions"], approvals=False, clarify=False))
    assert v["runs"]["state"] == "restricted" and v["decisions"]["state"] == "restricted"
    assert v["links"]["state"] == "restricted"
    assert names(v["next"]["read"]) == ["sessions_messages"] and v["next"]["act"] == []
    ok, e = rig.call(key(rig, toolsets=["chat"]), "sessions_get", session_id=ROOT, inspect=True)
    assert not ok


def test_mixed_profiles_stay_apart(rig, store):
    t = key(rig)
    get_inbox(rig.app.settings).add_watch(run_id="run_x", profile="researcher", session_id=TIP, key_id="k",
                                          key_name="k")
    assert look(rig, t)["runs"]["state"] == "empty"


def test_workstream_link_needs_an_exact_run(rig, store):
    t = key(rig)
    run = send(rig, t, workstream="ws-inspect-1")
    v = look(rig, t)
    assert [(i["kind"], i["id"], i["runs"]) for i in v["links"]["items"]] == [("workstream", "ws-inspect-1", 1)]
    assert run and look(rig, key(rig))["links"]["state"] == "empty"       # another key's workstream is not named


def test_output_is_bounded(rig, store):
    box = get_inbox(rig.app.settings)
    for n in range(20):
        box.add_watch(run_id=f"run_b{n}", profile="default", session_id=TIP, key_id=f"k{n}", key_name="k")
    v = look(rig, key(rig))
    assert len(v["runs"]["items"]) == 8 and v["runs"]["truncated"] is True
    assert len(json.dumps(v)) < 6000


# ---- a proven native session beats the requested one (review of #280) ----------------------------------

OTHER_SID = "20260101_000300_other004"


@pytest.mark.parametrize("native_bound", [True, False])
def test_a_run_another_session_owns_is_not_shown_under_the_requested_one(rig, store, native_bound):
    store.add(OTHER_SID)
    t = key(rig)
    run = send(rig, t)                                              # requested: this conversation
    box = get_inbox(rig.app.settings)
    if native_bound:
        watch = box.get_watch(run)
        assert box.bind_watch_session(run_id=run, profile="default", key_id=watch["key_id"],
                                      session_id=OTHER_SID, previous=watch["native_session_id"])
    GW.runs[run].update(status="waiting_for_approval", session_id=OTHER_SID,
                        approval={"request_id": "ap-1", "command": "c", "description": "d"})
    v = look(rig, t)
    assert v["runs"]["items"] == [] and v["decisions"]["items"] == []
    assert run not in json.dumps(v)


def drop_session_proof(rig, run, session_id=None):
    """The workstream binding of one run without its native proof, or proven for another session."""
    with get_inbox(rig.app.settings)._session() as db:
        db.execute("UPDATE ws_nodes SET session_proof=?, session_id=? WHERE kind='run' AND ref=?",
                   ("gateway_state_db" if session_id else None, session_id, run))


def test_a_run_only_the_request_ties_to_the_session_says_so(rig, store):
    t = key(rig)
    run = send(rig, t, workstream="ws-unconfirmed")
    drop_session_proof(rig, run)                                   # not proven yet by any native source
    GW.runs[run].pop("session_id", None)
    GW.runs[run].update(status="waiting_for_approval",
                        approval={"request_id": "ap-1", "command": "c", "description": "d"})
    v = look(rig, t)
    [item] = v["runs"]["items"]
    assert item["run_id"] == run and item["own"] is True and item["session_confirmed"] is False
    # Reading is how the client finds out; nothing that controls the run is offered on a guess (review of #280).
    assert v["next"]["act"] == []
    assert names(v["next"]["read"]) == ["sessions_messages", "chat_run_status"]
    [dec] = v["decisions"]["items"]
    assert dec["session_confirmed"] is False and dec["next"]["tool"] == "approvals_pending"
    assert v["links"]["items"] == []                               # no workstream is linked through a guess
    assert not GW.posts[1:]                                        # the one POST is the chat_send above


def test_a_confirmed_own_run_keeps_its_control_steps_and_links(rig, store):
    t = key(rig)
    run = send(rig, t, workstream="ws-confirmed")
    GW.runs[run].update(status="running", session_id=TIP)
    v = look(rig, t)
    [item] = v["runs"]["items"]
    assert item["run_id"] == run and "session_confirmed" not in item
    assert names(v["next"]["act"]) == ["chat_run_steer", "chat_run_cancel"]
    assert all(step["params"]["run_id"] == run for step in v["next"]["act"])
    assert [i["id"] for i in v["links"]["items"]] == ["ws-confirmed"]
    other = look(rig, key(rig))                                    # confirmed, but another key's run
    assert other["next"]["act"] == []


@pytest.mark.parametrize("proven_session,shown", [(TIP, True), (OTHER_SID, False)])
def test_the_workstream_binding_proof_counts_like_the_watch_proof(rig, store, proven_session, shown):
    store.add(OTHER_SID)
    t = key(rig)
    run = send(rig, t, workstream="ws-proven")
    drop_session_proof(rig, run, proven_session)
    GW.runs[run].pop("session_id", None)
    v = look(rig, t)
    if shown:
        assert "session_confirmed" not in v["runs"]["items"][0]
        assert names(v["next"]["act"]) == ["chat_run_steer", "chat_run_cancel"]
    else:
        assert v["runs"]["items"] == [] and v["links"]["items"] == [] and run not in json.dumps(v)
