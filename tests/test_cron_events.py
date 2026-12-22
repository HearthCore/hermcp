"""Cron run settled events (#143): exact profile + job terminal executions through the existing ledger.

Synthetic values only. Every test runs against a temporary HERMES_HOME with its own executions.db
(the Hermes ledger's shape, reduced to the columns the reader uses) and its own inbox ledger. The
clock is passed explicitly so baseline, window and dedupe are deterministic.
"""

import json
import sqlite3
import time
from datetime import datetime, timezone

import pytest

from hermcp.adapters import cron_events as ce
from hermcp.adapters import mcp_events
from hermcp.adapters.inbox_store import Inbox
from hermcp.keys import KeyStore
from hermcp.scopes import Scopes
from hermcp.adapters.mcp_events_service import EventsService

from starlette.testclient import TestClient
import base64

NOW = float(int(time.time()))
JOB_A = "job_aaaa0001"
JOB_B = "job_bbbb0002"
SCHEMA = """CREATE TABLE executions (
  id TEXT PRIMARY KEY, job_id TEXT NOT NULL, status TEXT NOT NULL, claimed_at TEXT NOT NULL,
  started_at TEXT, finished_at TEXT, error TEXT, delivery_outcome TEXT)"""


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


@pytest.fixture()
def box(tmp_path):
    return Inbox(tmp_path / "inbox.db")


@pytest.fixture()
def ledger(home):
    """The default profile's executions.db (profile_home('default') is HERMES_HOME itself)."""
    (home / "cron").mkdir(exist_ok=True)
    path = home / "cron" / "executions.db"
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    con.commit()
    con.close()

    class Ledger:
        def add(self, run_id, job_id, status, claimed, started=None, finished=None, error=None,
                delivery=None, profile_home=home):
            c = sqlite3.connect(profile_home / "cron" / "executions.db")
            c.execute("INSERT INTO executions VALUES (?,?,?,?,?,?,?,?)",
                      (run_id, job_id, status, iso(claimed), iso(started) if started else None,
                       iso(finished) if finished else None, error, delivery))
            c.commit()
            c.close()

        def finish(self, run_id, status, finished, delivery=None):
            c = sqlite3.connect(path)
            c.execute("UPDATE executions SET status=?, finished_at=?, delivery_outcome=? WHERE id=?",
                      (status, iso(finished), delivery, run_id))
            c.commit()
            c.close()

    return Ledger()


def settled(box):
    with box._session() as db:
        rows = [dict(r) for r in db.execute(
            "SELECT event_identity, event_selectors, event_payload FROM events WHERE kind=? AND origin='mcp_event' "
            "ORDER BY id", (ce.RUN_SETTLED,))]
    return [{"selectors": json.loads(r["event_selectors"]), "payload": json.loads(r["event_payload"]),
             "identity": r["event_identity"]} for r in rows]


def test_baseline_then_terminal_states_emit_once_and_running_never(ledger, box):
    assert ce.ingest(box, now=NOW) == 0  # first observation: baseline, nothing replayed
    ledger.add("run_c1", JOB_A, "claimed", NOW + 1)
    ledger.add("run_r1", JOB_A, "running", NOW + 2, started=NOW + 2)
    ledger.add("run_ok1", JOB_A, "completed", NOW + 3, started=NOW + 3, finished=NOW + 10, delivery="delivered")
    ledger.add("run_f1", JOB_B, "failed", NOW + 4, started=NOW + 4, finished=NOW + 20)
    assert ce.ingest(box, now=NOW + 30) == 2  # claimed/running stay silent
    assert ce.ingest(box, now=NOW + 40) == 0  # a second tick appends nothing
    ledger.finish("run_r1", "completed", NOW + 50)
    assert ce.ingest(box, now=NOW + 60) == 1  # the running run settles later, exactly once
    got = settled(box)
    assert [e["payload"]["run_id"] for e in got] == ["run_ok1", "run_f1", "run_r1"]
    assert {e["payload"]["status"] for e in got} == {"completed", "failed"} | {"completed"}


def test_no_backlog_replay_for_runs_finished_before_the_baseline(ledger, box):
    ledger.add("run_old", JOB_A, "completed", NOW - 500, started=NOW - 500, finished=NOW - 400)
    assert ce.ingest(box, now=NOW) == 0
    assert ce.ingest(box, now=NOW + 5) == 0
    ledger.add("run_new", JOB_A, "completed", NOW + 6, started=NOW + 6, finished=NOW + 8)
    assert ce.ingest(box, now=NOW + 10) == 1
    assert [e["payload"]["run_id"] for e in settled(box)] == ["run_new"]


def test_agent_and_no_agent_runs_are_both_terminal_metadata_only(ledger, box):
    ce.ingest(box, now=NOW)
    ledger.add("run_agent", JOB_A, "failed", NOW + 1, started=NOW + 1, finished=NOW + 9,
               error="SECRET-ERR-TEXT boom", delivery="error")
    ledger.add("run_script", JOB_B, "missed", NOW + 2)  # no_agent / script: no started, no finished
    assert ce.ingest(box, now=NOW + 20) == 2
    by_run = {e["payload"]["run_id"]: e["payload"] for e in settled(box)}
    agent, script = by_run["run_agent"], by_run["run_script"]
    assert agent["status"] == "failed" and agent["delivery_outcome"] == "error" and agent["duration_s"] == 8.0
    assert script["status"] == "missed" and script["finished_at"] == script["started_at"]
    assert "session_id" not in agent  # no session row in state.db: omitted, never invented
    # Metadata only: no error text, no output, no exit code, no prompt.
    blob = json.dumps(by_run)
    assert "SECRET-ERR-TEXT" not in blob
    for payload in by_run.values():
        assert set(payload) <= set(ce.REQUIRED | set(ce.TEXT_FIELDS + ce.NUMBER_FIELDS))
        assert not {"output", "exit_code", "stdout", "error"} & set(payload)


def test_two_close_running_jobs_keep_their_own_identity(ledger, box):
    ce.ingest(box, now=NOW)
    ledger.add("run_x", JOB_A, "completed", NOW + 1, started=NOW + 1, finished=NOW + 2)
    ledger.add("run_y", JOB_B, "completed", NOW + 1, started=NOW + 1, finished=NOW + 2)
    assert ce.ingest(box, now=NOW + 5) == 2
    pairs = sorted((e["selectors"]["cron_job"]["job_id"], e["payload"]["run_id"]) for e in settled(box))
    assert pairs == [(JOB_A, "run_x"), (JOB_B, "run_y")]
    assert all(e["selectors"]["cron_job"]["profile"] == "default" for e in settled(box))


def test_restart_does_not_duplicate_and_bad_ids_are_stepped_over(ledger, box, tmp_path):
    ce.ingest(box, now=NOW)
    ledger.add("run_bad", "bad id with spaces", "completed", NOW + 1, started=NOW + 1, finished=NOW + 2)
    ledger.add("run_good", JOB_A, "completed", NOW + 3, started=NOW + 3, finished=NOW + 4)
    assert ce.ingest(box, now=NOW + 5) == 1
    restarted = Inbox(tmp_path / "inbox.db")  # a new process reading the same ledger
    assert ce.ingest(restarted, now=NOW + 6) == 0
    assert [e["payload"]["run_id"] for e in settled(restarted)] == ["run_good"]


def test_missing_ledger_creates_no_baseline_and_a_later_one_starts_fresh(home, box):
    assert ce.ingest(box, now=NOW) == 0
    with box._session() as db:
        assert db.execute("SELECT COUNT(*) FROM cron_ingest_profile").fetchone()[0] == 0
    (home / "cron").mkdir(exist_ok=True)
    c = sqlite3.connect(home / "cron" / "executions.db")
    c.executescript(SCHEMA)
    c.execute("INSERT INTO executions VALUES ('run_before', ?, 'completed', ?, ?, ?, NULL, NULL)",
              (JOB_A, iso(NOW + 1), iso(NOW + 1), iso(NOW + 2)))
    c.commit()
    c.close()
    assert ce.ingest(box, now=NOW + 100) == 0  # the baseline is set now; the earlier run is not replayed


def test_switch_off_stops_the_ingestion(ledger, box, monkeypatch):
    ce.ingest(box, now=NOW)
    ledger.add("run_s", JOB_A, "completed", NOW + 1, started=NOW + 1, finished=NOW + 2)
    monkeypatch.setenv(ce.ENV_SWITCH, "0")
    assert ce.ingest(box, now=NOW + 5) == 0
    monkeypatch.delenv(ce.ENV_SWITCH)
    assert ce.ingest(box, now=NOW + 6) == 1


class _Rec:
    def __init__(self, scopes):
        self.scopes = scopes


def test_subscribe_and_delivery_checks_follow_the_profile_scope(ledger, box):
    ce.ingest(box, now=NOW)
    ledger.add("run_auth", JOB_A, "completed", NOW + 1, started=NOW + 1, finished=NOW + 2)
    ce.ingest(box, now=NOW + 5)
    keys = {"profile": "default", "job_id": JOB_A}
    allowed = _Rec(Scopes(toolsets=["inbox", "cron"], profiles=["default"]))
    other = _Rec(Scopes(toolsets=["inbox", "cron"], profiles=["researcher"]))
    assert ce.authorize_subscribe(box, allowed, keys, [ce.RUN_SETTLED], NOW)
    assert not ce.authorize_subscribe(box, other, keys, [ce.RUN_SETTLED], NOW)
    assert not ce.authorize_subscribe(box, allowed, {"profile": "default"}, [ce.RUN_SETTLED], NOW)
    payload = settled(box)[0]["payload"]
    assert ce.authorize_delivery(box, allowed, keys, ce.RUN_SETTLED, payload, NOW)
    assert not ce.authorize_delivery(box, other, keys, ce.RUN_SETTLED, payload, NOW)
    assert not ce.authorize_delivery(box, allowed, {"profile": "default", "job_id": JOB_B},
                                     ce.RUN_SETTLED, payload, NOW)
    assert not ce.authorize_delivery(box, allowed, keys, "hermes.approval.requested", payload, NOW)


def test_catalog_and_flat_selector_advertise_the_new_family():
    assert mcp_events.flat_selector_kind(ce.RUN_SETTLED, {"profile": "default", "job_id": JOB_A}) == "cron_job"
    assert mcp_events.flat_selector_kind(ce.RUN_SETTLED, {"profile": "default"}) is None
    entries = {e["name"]: e for e in mcp_events.catalog()["events"]}
    assert entries[ce.RUN_SETTLED]["selectorKinds"] == ["cron_job"]
    assert ce.KIND in mcp_events.SELECTORS


@pytest.fixture()
def rpc(happ, home, tmp_path):
    box = Inbox(tmp_path / "inbox.db")
    keys = KeyStore(tmp_path / "keys.json")
    key, token = keys.create("events", Scopes(toolsets=["inbox", "cron"], profiles=["default"]))

    def post(url, body, headers, **kwargs):
        return 200, json.dumps({"challenge": json.loads(body)["challenge"]}).encode()

    happ.keystore = keys
    happ.events_service = EventsService(box, keys, post=post)
    client = TestClient(happ.app)

    def call(method, params):
        return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                           headers={"Authorization": f"Bearer {token}"}).json()

    secret = "whsec_" + base64.b64encode(b"synthetic-key-for-callback-challenge").decode()
    delivery = {"mode": "webhook", "url": "https://callback.example/events", "secret": secret}
    return box, call, delivery


def test_flat_subscription_gets_exactly_one_outbox_row_per_execution_and_none_after_unsubscribe(
        ledger, rpc):
    box, call, delivery = rpc
    args = {"profile": "default", "job_id": JOB_A}
    ce.ingest(box, now=NOW)
    sub = call("events/subscribe", {"name": ce.RUN_SETTLED, "arguments": args, "delivery": delivery})
    assert "result" in sub, sub
    sub_id = sub["result"]["id"]
    ledger.add("run_sub1", JOB_A, "completed", NOW + 1, started=NOW + 1, finished=NOW + 2)
    ledger.add("run_other", JOB_B, "completed", NOW + 1, started=NOW + 1, finished=NOW + 2)
    assert ce.ingest(box, now=NOW + 5) == 2
    ce.ingest(box, now=NOW + 6)  # a second tick: no duplicate
    with box._session() as db:
        n = db.execute("SELECT COUNT(*) FROM event_outbox WHERE subscription_id=?", (sub_id,)).fetchone()[0]
    assert n == 1
    assert call("events/unsubscribe", {"name": ce.RUN_SETTLED, "arguments": args, "delivery": delivery})["result"] == {}
    ledger.add("run_sub2", JOB_A, "failed", NOW + 7, started=NOW + 7, finished=NOW + 8)
    ce.ingest(box, now=NOW + 9)
    with box._session() as db:
        after = db.execute("SELECT COUNT(*) FROM event_outbox WHERE subscription_id=?", (sub_id,)).fetchone()[0]
    assert after == 1
