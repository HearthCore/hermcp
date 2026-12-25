"""Isolated lifecycle observations and the existing signed delivery path."""
import base64
import fcntl
import hmac
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermcp.adapters import lifecycle_events as life, mcp_events
from hermcp.adapters.inbox_store import Inbox
from hermcp.adapters.mcp_events_service import EventsService
from hermcp.adapters.mcp_events_worker import DeliveryWorker
from hermcp.adapters.subscriptions import owner_fingerprint
from hermcp.keys import KeyStore
from hermcp.scopes import Scopes
from hermcp.registry import Principal

SECRET = "whsec_" + "YWFh" * 8
UPDATE_SELECTOR = {"instance_id": "local"}
SELECTOR = {**UPDATE_SELECTOR, "target_kind": "hermcp"}
GATEWAY_SELECTOR = {**UPDATE_SELECTOR, "target_kind": "hermes_gateway"}
FIRST = "a" * 64
SECOND = "b" * 64
THIRD = "c" * 64


def subscribe(box, key, now, suffix="match"):
    box.upsert_subscription(subscription_id=suffix, owner_key_id=key.id,
                            key_fingerprint=owner_fingerprint(key.hash),
                            callback_url="https://callback.invalid/hook", signing_secret=SECRET,
                            expires_at=now + 600, now=now, selector_kind=life.AVAILABILITY_KIND,
                            selector_keys=SELECTOR, event_types=(life.AVAILABILITY_CHANGED,))


def test_ready_incarnation_survives_reopen_and_delivers_once(tmp_path):
    path = tmp_path / "inbox.db"
    box = Inbox(path)
    keys = KeyStore(tmp_path / "keys.json")
    key, _ = keys.create("operator", Scopes(access="admin", toolsets=["inbox", "status"]))
    now = time.time()
    assert life.reconcile_service(box, incarnation=FIRST, observed_at=now - 3, version="0.2.0") is None
    subscribe(box, key, now)
    reopened = Inbox(path)
    event = life.reconcile_service(reopened, incarnation=SECOND, observed_at=now - 2, version="0.2.0")
    assert event.startswith("evt_")
    assert life.reconcile_service(Inbox(path), incarnation=SECOND, observed_at=now - 1) is None
    sent = []

    def post(url, body, headers, **kwargs):
        sent.append(json.loads(body))
        return 200, b""

    worker = DeliveryWorker(Inbox(path), keys, post=post)
    assert worker.tick()
    assert not worker.tick()
    [message] = sent
    assert message["eventId"] == event
    assert message["name"] == life.AVAILABILITY_CHANGED
    assert message["data"] == {"instance_id": "local", "target_kind": "hermcp", "status": "recovered",
                               "previous_incarnation": FIRST, "incarnation": SECOND,
                               "version": "0.2.0", "previous_version": "0.2.0"}
    assert box.poll(include_older=True)["events"] == []


def test_baseline_and_outbox_share_transaction(tmp_path, monkeypatch):
    box = Inbox(tmp_path / "db")
    now = time.time()
    life.reconcile_service(box, incarnation=FIRST, observed_at=now - 3)
    original = box.append_typed_event

    def fail(**_):
        raise RuntimeError("simulated failure")

    monkeypatch.setattr(box, "append_typed_event", fail)
    with pytest.raises(RuntimeError, match="simulated failure"):
        life.reconcile_service(box, incarnation=SECOND, observed_at=now - 2)
    monkeypatch.setattr(box, "append_typed_event", original)
    assert life.reconcile_service(box, incarnation=SECOND, observed_at=now - 1)
    with box._session() as db:
        assert db.execute("SELECT incarnation FROM lifecycle_baseline").fetchone()[0] == SECOND
        assert db.execute("SELECT COUNT(*) FROM events WHERE kind=?", (life.AVAILABILITY_CHANGED,)).fetchone()[0] == 1


@pytest.mark.parametrize("scopes", [
    Scopes(access="read"),
    Scopes(access="write"),
    Scopes(access="admin", profiles=["default", "developer"]),
    Scopes(access="admin", toolsets=["inbox"]),
    Scopes(access="admin", toolsets=["status"]),
    Scopes(access="admin", deny_tools=["gateway"]),
])
def test_availability_requires_unrestricted_monitoring_authority(scopes):
    record = SimpleNamespace(scopes=scopes)
    assert not life.authorize_subscribe(None, record, SELECTOR, (life.AVAILABILITY_CHANGED,), 0)
    assert not life.authorize_delivery(None, record, SELECTOR, life.AVAILABILITY_CHANGED, {
        "instance_id": "local", "target_kind": "hermcp", "status": "recovered", "incarnation": SECOND,
        "previous_incarnation": FIRST}, 0)


def test_flat_selector_matches_typed_and_rejects_foreign_instance():
    rec = SimpleNamespace(scopes=Scopes(access="admin"))
    name = life.AVAILABILITY_CHANGED
    flat = EventsService._selection(rec, {"name": name, "arguments": SELECTOR})
    typed = EventsService._selection(rec, {"selector": {"kind": life.AVAILABILITY_KIND, "keys": SELECTOR},
                                           "eventTypes": [name]})
    assert flat == typed
    with pytest.raises(ValueError):
        EventsService._selection(rec, {"name": name, "arguments": {**SELECTOR, "instance_id": "other"}})
    assert any(e["name"] == name for e in mcp_events.catalog()["events"])


def test_scope_change_blocks_queued_event(tmp_path):
    box = Inbox(tmp_path / "db")
    keys = KeyStore(tmp_path / "keys.json")
    key, _ = keys.create("operator", Scopes(access="admin"))
    now = time.time()
    life.reconcile_service(box, incarnation=FIRST, observed_at=now - 2)
    subscribe(box, key, now)
    life.reconcile_service(box, incarnation=SECOND, observed_at=now - 1)
    keys.update_scopes(key.id, Scopes(access="read"))
    worker = DeliveryWorker(box, keys, post=lambda *_a, **_kw: pytest.fail("revoked delivery"))
    assert worker.tick()
    assert not worker.tick()


def test_proc_stat_comm_parser_and_boot_token(tmp_path):
    d = tmp_path / "123"
    d.mkdir()
    fields = ["S"] + ["0"] * 18 + ["12345"]
    (d / "stat").write_text("123 (name with ) parens) " + " ".join(fields))
    p = tmp_path / "sys/kernel/random"
    p.mkdir(parents=True)
    (p / "boot_id").write_text("e3152c1a-0a4d-4412-b9dd-fc9fa5d1f6b6")
    assert life.process_birth(123, tmp_path) == 12345
    assert life.process_birth(0, tmp_path) is None
    assert life.process_birth(124, tmp_path) is None
    assert life.boot_identity(tmp_path) is not None
    assert life.service_identity() == life.service_identity()


def test_watcher_ingests_only_after_serving_even_during_gateway_backoff(tmp_path, monkeypatch):
    from hermcp import kanban_events_hook
    from hermcp.adapters import cron_events, run_watcher

    box = Inbox(tmp_path / "db")
    monkeypatch.setattr(run_watcher, "get_inbox", lambda _: box)
    monkeypatch.setattr(kanban_events_hook, "ingest", lambda _: None)
    monkeypatch.setattr(cron_events, "ingest", lambda _: None)
    watcher = run_watcher.RunWatcher(SimpleNamespace(mcp_events=True, hermes_home=""), clock=lambda: 10)
    watcher._gw_next = 20
    observations = []
    monkeypatch.setattr(life, "ingest_service", lambda *a, **kw: observations.append(kw))
    watcher.lifecycle_ready = lambda: False
    assert watcher.tick() == 0 and not observations
    watcher.lifecycle_ready = lambda: True
    assert watcher.tick() == 0 and observations == [{"observed_at": 10}]


def _proc(tmp_path):
    proc = tmp_path / "proc"
    proc.mkdir()
    random = proc / "sys/kernel/random"
    random.mkdir(parents=True)
    (random / "boot_id").write_text("e3152c1a-0a4d-4412-b9dd-fc9fa5d1f6b6")
    (proc / "stat").write_text("btime 1\n")
    (proc / "123/ns").mkdir(parents=True)
    (proc / "self/ns").mkdir(parents=True)
    (proc / "self/ns/pid").write_text("synthetic namespace identity")
    os.link(proc / "self/ns/pid", proc / "123/ns/pid")
    return proc


def _birth(proc, birth):
    fields = ["S"] + ["0"] * 18 + [str(birth)]
    (proc / "123/stat").write_text("123 (synthetic gateway) " + " ".join(fields))


def _iso(number):
    return datetime.fromtimestamp(number, timezone.utc).isoformat()


def _events(box):
    with box._session() as db:
        return [(r["kind"], json.loads(r["event_payload"])) for r in db.execute(
            "SELECT kind,event_payload FROM events WHERE origin='mcp_event' ORDER BY id")]


def test_gateway_reconcile_exact_birth_not_stale_pid_and_boot(tmp_path, request):
    proc = _proc(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    path = home / "gateway_state.json"
    state = {"kind": "hermes-gateway", "hermes_home": str(home),
             "pidns": str((proc / "self/ns/pid").stat().st_ino),
             "pid": 123, "start_time": 100, "gateway_state": "running", "updated_at": _iso(now),
             "code_version": "1.1.1", "argv": ["private", "data"]}
    _birth(proc, 100)
    owner = (home / "gateway.lock").open("w+")
    request.addfinalizer(owner.close)
    fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def publish_owner(**override):
        owner.seek(0)
        owner.truncate()
        json.dump({k: state[k] for k in ("kind", "hermes_home", "pidns", "pid", "start_time")} | override, owner)
        owner.flush()

    publish_owner()
    path.write_text(json.dumps(state))
    for key in ("kind", "hermes_home", "pidns"):
        path.write_text(json.dumps({k: v for k, v in state.items() if k != key}))
        # Only missing inherited status home/namespace can be supplied by a
        # matching, current native lock. The refreshed status kind is required.
        assert bool(life.gateway_observation(home, proc)) == (key != "kind")
    path.write_text(json.dumps({**state, "pidns": "1"}))
    assert life.gateway_observation(home, proc) is None
    path.write_text(json.dumps({**state, "hermes_home": str(tmp_path / "foreign")}))
    assert life.gateway_observation(home, proc) is None
    path.write_text(json.dumps({**state, "updated_at": _iso(now - 121)}))
    assert life.gateway_observation(home, proc, now=now) is None
    path.write_text(json.dumps(state))
    # A full status record does not replace the authority of a held lock.
    fcntl.flock(owner, fcntl.LOCK_UN)
    assert life.gateway_observation(home, proc) is None
    fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
    for wrong in ({"pid": 124}, {"start_time": 99}, {"purpose": "maintenance"},
                  {"kind": "other"}, {"pidns": "1"}, {"hermes_home": str(tmp_path / "foreign")}):
        publish_owner(**wrong)
        assert life.gateway_observation(home, proc) is None
    publish_owner()
    first = life.gateway_observation(home, proc)
    assert first and first["ready"] and set(first) == {"incarnation", "ready", "restart_requested", "version"}
    box = Inbox(tmp_path / "db")
    assert life.reconcile_gateway(box, first, observed_at=now) == []
    state["restart_requested"] = True
    path.write_text(json.dumps(state))
    assert len(life.reconcile_gateway(box, life.gateway_observation(home, proc), observed_at=now + 1)) == 1
    assert life.reconcile_gateway(box, life.gateway_observation(home, proc), observed_at=now + 2) == []
    _birth(proc, 200)
    assert life.gateway_observation(home, proc) is None
    state.update(start_time=200, restart_requested=False, gateway_state="starting")
    publish_owner()
    path.write_text(json.dumps(state))
    assert life.reconcile_gateway(box, life.gateway_observation(home, proc), observed_at=now + 3) == []
    state["gateway_state"] = "running"
    path.write_text(json.dumps(state))
    second = life.gateway_observation(home, proc)
    assert second["incarnation"] != first["incarnation"]
    assert len(life.reconcile_gateway(box, second, observed_at=now + 4)) == 1
    assert life.reconcile_gateway(box, second, observed_at=now + 5) == []
    (proc / "sys/kernel/random/boot_id").write_text("ba3d346c-70c5-4970-818b-a8c0aaff63cd")
    (proc / "stat").write_text(f"btime {int(now) + 10}\n")
    assert life.gateway_observation(home, proc) is None  # pre-boot state file cannot be reused
    life.ingest_environment(box, home=home, proc=proc, observed_at=now + 11)
    assert [name for name, _ in _events(box)] == [life.AVAILABILITY_CHANGED, life.AVAILABILITY_CHANGED]
    payloads = [data for _, data in _events(box)]
    assert [p["status"] for p in payloads] == ["restart_requested", "recovered"]
    assert {p["target_kind"] for p in payloads} == {"hermes_gateway"}
    assert not any("argv" in p or "pid" in p or "boot_id" in p for p in payloads)


def _receipt(home, update_id, data):
    directory = home / "logs/update_receipts"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"update_20261225_100000_123_{update_id}.json"
    path.write_text(json.dumps({"kind": "update", "update_id": update_id, **data}))
    return path


def test_update_receipts_use_exact_archive_and_distinguish_outcomes(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    proc = _proc(tmp_path)
    _birth(proc, 200)
    box = Inbox(tmp_path / "db")
    now = time.time()
    first_id = "1" * 32
    old_id = "0" * 32
    running = {"outcome": "running", "started_at": _iso(now), "finished_at": None,
               "pid": 123, "pid_boot_start": 200 / os.sysconf("SC_CLK_TCK"),
               "boot_id": "e3152c1a-0a4d-4412-b9dd-fc9fa5d1f6b6", "argv": ["hidden"]}
    _receipt(home, old_id, {**running, "outcome": "success", "finished_at": _iso(now)})
    assert life.reconcile_updates(box, life.update_observations(home, proc, now), observed_at=now) == []
    archive = _receipt(home, first_id, running)
    directory = archive.parent
    (directory / "latest.json").write_text(json.dumps({**running, "outcome": "success", "update_id": first_id}))
    assert len(life.reconcile_updates(box, life.update_observations(home, proc, now + 1), observed_at=now + 1)) == 1
    assert life.reconcile_updates(box, life.update_observations(home, proc, now + 2), observed_at=now + 2) == []
    _receipt(home, first_id, {**running, "outcome": "success", "finished_at": _iso(now + 3)})
    assert len(life.reconcile_updates(Inbox(box.path), life.update_observations(home, proc, now + 3),
                                      observed_at=now + 3)) == 1
    _receipt(home, first_id, running)  # a stale running copy must not reopen an observed terminal result
    assert life.reconcile_updates(box, life.update_observations(home, proc, now + 4), observed_at=now + 4) == []
    for i, outcome in enumerate(("partial", "failed", "refused", "interrupted"), 2):
        data = {**running, "outcome": outcome, "finished_at": _iso(now + 5)}
        if outcome == "interrupted":
            data.update(finished_at=None, interrupted_detected_at=_iso(now + 5))
        _receipt(home, str(i) * 32, data)
    _receipt(home, "6" * 32, {**running, "outcome": "success", "finished_at": None})
    _receipt(home, "7" * 32, {**running, "boot_id": "ba3d346c-70c5-4970-818b-a8c0aaff63cd"})
    assert len(life.reconcile_updates(box, life.update_observations(home, proc, now + 6), observed_at=now + 6)) == 6
    assert {name for name, _ in _events(box)} == {life.UPDATE_CHANGED}
    statuses = [data["status"] for _, data in _events(box)]
    assert statuses == ["started", "completed", "partial", "failed", "refused", "interrupted", "unknown", "unknown"]
    for _, payload in _events(box):
        assert "argv" not in payload and "pid" not in payload and "boot_id" not in payload


def test_native_discovery_and_exact_status_delivery(tmp_path):
    box = Inbox(tmp_path / "db")
    keys = KeyStore(tmp_path / "keys.json")
    admin, _ = keys.create("operator", Scopes(access="admin"))
    read, _ = keys.create("read-only", Scopes(access="read"))
    now = time.time()
    life.ingest_service(box, observed_at=now - 4)
    life.reconcile_gateway(box, {"incarnation": FIRST, "ready": True}, observed_at=now - 4)
    life.reconcile_updates(box, [], observed_at=now - 4)
    service = EventsService(box, keys, lifecycle_ready=lambda: True, post=lambda _u, body, _h, **_kw: (
        200, json.dumps({"challenge": json.loads(body)["challenge"]}).encode()))
    allowed = Principal(admin.id, admin.name, admin.scopes)
    denied = Principal(read.id, read.name, read.scopes)
    assert set(life.STATUSES) <= {e["name"] for e in service.list(allowed)["events"]}
    assert not set(life.STATUSES) & {e["name"] for e in service.list(denied)["events"]}
    requested = {"name": life.UPDATE_CHANGED, "arguments": {**UPDATE_SELECTOR, "to_status": "completed"},
                 "delivery": {"mode": "webhook", "url": "https://callback.example/events", "secret": SECRET}}
    sub = service.subscribe(allowed, requested)
    assert sub["id"].startswith("sub_")
    with pytest.raises(PermissionError):
        service.subscribe(denied, requested)
    with pytest.raises(ValueError):
        service.subscribe(allowed, {**requested, "name": life.AVAILABILITY_CHANGED,
                                    "arguments": {**SELECTOR, "to_status": "completed"}})
    now = time.time()
    life.reconcile_updates(box, [], observed_at=now - 3)
    records = [(str(i) * 32, status, now - 1, {
        "update_id": str(i) * 32, "status": status, "evidence": "native_receipt", "instance_id": "local"})
        for i, status in ((1, "failed"), (2, "completed"))]
    life.reconcile_updates(box, records, observed_at=now - 1)
    sent = []
    worker = DeliveryWorker(box, keys, post=lambda _u, body, _h, **_kw: (sent.append(json.loads(body)) or 200, b""))
    assert worker.tick()
    assert not worker.tick()
    assert [e["data"]["status"] for e in sent] == ["completed"]


def test_actual_new_process_incarnation_emits_after_restart(tmp_path):
    path = tmp_path / "db"
    script = ("import sys,time; from pathlib import Path; "
              "from hermcp.adapters.inbox_store import Inbox; "
              "from hermcp.adapters.lifecycle_events import ingest_service; "
              "ingest_service(Inbox(Path(sys.argv[1])), observed_at=time.time())")
    # Two real independent interpreter instances against the same temporary
    # Ledger; no service, host or production process is touched.
    command = [sys.executable, "-c", script, str(path)]
    cwd = Path(__file__).resolve().parents[2]
    subprocess.run(command, cwd=cwd, check=True, timeout=15)
    assert _events(Inbox(path)) == []
    subprocess.run(command, cwd=cwd, check=True, timeout=15)
    [(name, data)] = _events(Inbox(path))
    assert name == life.AVAILABILITY_CHANGED
    assert data["target_kind"] == "hermcp"
    assert data["incarnation"] != data["previous_incarnation"]


def test_malformed_and_oversized_receipts_are_not_evidence(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    proc = _proc(tmp_path)
    now = time.time()
    path = _receipt(home, "a" * 32, {"outcome": "success", "started_at": _iso(now),
                                     "finished_at": _iso(now)})
    path.write_text("x" * (life._RECEIPT_LIMIT + 1))
    other = _receipt(home, "b" * 32, {"outcome": "success", "started_at": _iso(now)})
    other.write_text('{"kind":"update","update_id":"wrong"}')
    assert life.update_observations(home, proc, now) == []


def _service_request():
    return {"name": life.AVAILABILITY_CHANGED, "arguments": SELECTOR,
            "delivery": {"mode": "webhook", "url": "https://callback.example/events", "secret": SECRET}}


def test_disabled_and_prebaseline_producer_cannot_admit_lifecycle(tmp_path):
    box = Inbox(tmp_path / "db")
    keys = KeyStore(tmp_path / "keys.json")
    key, _ = keys.create("operator", Scopes(access="admin"))
    principal = Principal(key.id, key.name, key.scopes)
    ready = False

    def post(url, body, headers, **kwargs):
        return 200, json.dumps({"challenge": json.loads(body)["challenge"]}).encode()

    service = EventsService(box, keys, post=post)
    requested = _service_request()
    assert life.AVAILABILITY_CHANGED not in {e["name"] for e in service.list(principal)["events"]}
    with pytest.raises(PermissionError, match="producer unavailable"):
        service.subscribe(principal, requested)
    service.lifecycle_ready = lambda: ready
    now = time.time()
    life.reconcile_service(box, incarnation=FIRST, observed_at=now - 4)
    # A previous process baseline is not initialization of the new serving
    # producer, even after the socket has bound.
    ready = True
    assert not life.available_sources(box)
    with pytest.raises(PermissionError, match="producer unavailable"):
        service.subscribe(principal, requested)
    assert life.ingest_service(box, observed_at=now - 3)
    assert life.available_sources(box) == {life.AVAILABILITY_CHANGED: {"hermcp"}}
    catalog = next(e for e in service.list(principal)["events"] if e["name"] == life.AVAILABILITY_CHANGED)
    assert catalog["inputSchema"]["properties"]["target_kind"]["enum"] == ["hermcp"]
    with pytest.raises(PermissionError, match="producer unavailable"):
        service.subscribe(principal, {**requested, "arguments": GATEWAY_SELECTOR})
    assert life.UPDATE_CHANGED not in {e["name"] for e in service.list(principal)["events"]}
    assert service.subscribe(principal, requested)["id"]
    life.reconcile_service(box, incarnation=SECOND, observed_at=now - 2)
    sent = []
    worker = DeliveryWorker(Inbox(box.path), keys, post=lambda _u, body, _h, **_kw: (
        sent.append(json.loads(body)) or 200, b""))
    assert worker.tick()
    assert not worker.tick()
    assert sent[0]["data"]["incarnation"] == SECOND


def test_lifecycle_rechecks_readiness_after_callback_challenge(tmp_path):
    box = Inbox(tmp_path / "db")
    keys = KeyStore(tmp_path / "keys.json")
    key, _ = keys.create("operator", Scopes(access="admin"))
    principal = Principal(key.id, key.name, key.scopes)
    life.ingest_service(box, observed_at=time.time())
    ready = True

    def stop_during_challenge(url, body, headers, **kwargs):
        nonlocal ready
        ready = False
        return 200, json.dumps({"challenge": json.loads(body)["challenge"]}).encode()

    service = EventsService(box, keys, lifecycle_ready=lambda: ready, post=stop_during_challenge)
    with pytest.raises(PermissionError, match="producer unavailable"):
        service.subscribe(principal, _service_request())
    with box._session() as db:
        assert db.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0] == 0


def test_disabled_watcher_disables_serving_event_service(home):
    from hermcp.app import create_app
    from hermcp.settings import load_settings

    app = create_app(load_settings({"HERMES_HOME": str(home), "HERMCP_MCP_EVENTS": "1",
                                    "HERMCP_INBOX_WATCHER": "0"}))
    assert app.watcher is None and app.events_service is None


def test_real_serving_process_restart_delivers_verified_callback(tmp_path):
    """Actual Uvicorn processes and JSON-RPC, synthetic signed receiver only.

    The test injects a receiver in the subprocess instead of weakening the
    production HTTPS/SSRF policy to permit a localhost webhook.
    """
    home = tmp_path / "home"
    home.mkdir()
    data = home / "plugin-data/hermcp"
    keys = KeyStore(data / "keys.json")
    _, token = keys.create("operator", Scopes(access="admin"))
    sink = tmp_path / "callbacks.jsonl"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    command = [sys.executable, "-c", """
import base64, hashlib, hmac, json, os
from hermcp import app as app_module, cli
original = app_module.create_app
def callback(url, body, headers, **kwargs):
    signed = b".".join((headers["webhook-id"].encode(), headers["webhook-timestamp"].encode(), body))
    expected = "v1," + base64.b64encode(hmac.digest(b"a" * 24, signed, "sha256")).decode()
    if not hmac.compare_digest(expected, headers["webhook-signature"]):
        return 400, b""
    event = json.loads(body)
    if event.get("type") == "verification":
        return 200, json.dumps({"challenge": event["challenge"]}).encode()
    with open(os.environ["SYNTHETIC_LIFECYCLE_SINK"], "a") as out:
        out.write(json.dumps(event) + "\\n")
    return 200, b""
def create(settings=None):
    built = original(settings)
    built.events_service.post = callback
    built.delivery_worker.post = callback
    return built
app_module.create_app = create
cli._docs = lambda args: None
raise SystemExit(cli.main(["serve", "--log-level", "warning"]))
"""]
    env = dict(os.environ, HOME=str(home), HERMES_HOME=str(home),
               HERMCP_ENV_FILE=str(tmp_path / "missing-env"), HERMCP_MCP_EVENTS="1",
               HERMCP_INBOX_WATCHER="1", HERMCP_INBOX_WATCH_INTERVAL="0.5",
               HERMCP_HOST="127.0.0.1", HERMCP_PORT=str(port), HERMCP_ALLOWED_HOSTS="127.0.0.1",
               HERMES_API_URL="http://127.0.0.1:1", HERMCP_RATE_PER_MIN="0", HERMCP_RATE_READ_PER_MIN="0",
               HERMCP_RATE_WRITE_PER_MIN="0", HERMCP_RATE_ADMIN_PER_MIN="0",
               SYNTHETIC_LIFECYCLE_SINK=str(sink), PYTHONDONTWRITEBYTECODE="1")
    cwd = Path(__file__).resolve().parents[2]

    def rpc(method, params=None):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode()
        request = urllib.request.Request(f"http://127.0.0.1:{port}/mcp", data=body,
                                         headers={"Authorization": f"Bearer {token}",
                                                  "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=1) as response:
            return json.load(response)

    def await_condition(process, condition):
        until = time.monotonic() + 15
        while time.monotonic() < until:
            if process.poll() is not None:
                pytest.fail(f"isolated test service exited with status {process.returncode}")
            try:
                if condition():
                    return
            except (OSError, ValueError, urllib.error.URLError):
                pass
            time.sleep(0.1)
        pytest.fail("isolated service lifecycle condition not observed")

    @contextmanager
    def serving(index):
        with (tmp_path / f"service-{index}.log").open("wb") as log:
            process = subprocess.Popen(command, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                yield process
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)

    def discover():
        events = rpc("events/list").get("result", {}).get("events", [])
        return any(e["name"] == life.AVAILABILITY_CHANGED for e in events)

    with serving(1) as first:
        await_condition(first, discover)
        assert _events(Inbox(data / "inbox.db")) == []
        subscribed = rpc("events/subscribe", _service_request())
        assert subscribed["result"]["id"].startswith("sub_")
        assert not sink.exists()

    with serving(2) as second:
        await_condition(second, lambda: sink.exists() and bool(sink.read_text().strip()))
        await_condition(second, discover)
        [event] = [json.loads(line) for line in sink.read_text().splitlines()]
        assert event["name"] == life.AVAILABILITY_CHANGED and event["data"]["status"] == "recovered"
        assert event["data"]["target_kind"] == "hermcp"
        assert event["data"]["incarnation"] != event["data"]["previous_incarnation"]
        assert _events(Inbox(data / "inbox.db")) == [(life.AVAILABILITY_CHANGED, event["data"])]


def test_service_identity_survives_transient_unreadable_process_metadata(monkeypatch):
    life._service_identity_for_pid.cache_clear()
    try:
        monkeypatch.setattr(life, "boot_identity", lambda: FIRST)
        monkeypatch.setattr(life, "process_birth", lambda pid: 12345)
        identity = life.service_identity()
        monkeypatch.setattr(life, "boot_identity", lambda: None)
        monkeypatch.setattr(life, "process_birth", lambda pid: None)
        assert life.service_identity() == identity
    finally:
        life._service_identity_for_pid.cache_clear()


def test_real_native_gateway_writer_legacy_state_and_recovery(tmp_path):
    """Use actual Hermes status/ownership producers, not a reconstruction.

    Both v1.1.1 and the deployed 110042b2e12d producer refresh kind, PID and
    birth in a loaded state file but may retain absent home/namespace stamps.
    A future native writer can add those fields without changing this test.
    """
    home = tmp_path / "native-home"
    home.mkdir()
    status_file = home / "gateway_state.json"
    status_file.write_text(json.dumps({"gateway_state": "starting"}))
    # Child exercises the installed upstream producer and real exclusive lock
    # on an isolated home. No actual Hermes model/API/gateway turn is started.
    script = """
import os, time
from pathlib import Path
from gateway import status
from gateway.runtime_ownership import process_ownership
home = Path(os.environ["HERMES_HOME"])
process_ownership.reserve([home])
assert status.write_runtime_status(gateway_state="running", wait_timeout=5)
while True:
    time.sleep(.5)
"""
    command = [sys.executable, "-c", script]
    env = dict(os.environ, HOME=str(home), HERMES_HOME=str(home), PYTHONDONTWRITEBYTECODE="1")
    cwd = Path(__file__).resolve().parents[2]

    @contextmanager
    def producer(index):
        with (tmp_path / f"native-{index}.log").open("wb") as log:
            child = subprocess.Popen(command, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                until = time.monotonic() + 15
                while time.monotonic() < until:
                    if child.poll() is not None:
                        pytest.fail(f"isolated native state producer exited: {child.returncode}")
                    observation = life.gateway_observation(home)
                    if observation and observation["ready"]:
                        yield observation
                        return
                    time.sleep(.1)
                pytest.fail("native gateway observation never became ready")
            finally:
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=5)

    box = Inbox(tmp_path / "native.db")
    keys = KeyStore(tmp_path / "native-keys.json")
    key, _ = keys.create("operator", Scopes(access="admin"))
    with producer(1) as first:
        state = json.loads(status_file.read_text())
        held = json.loads((home / "gateway.lock").read_text())
        assert state["pid"] == held["pid"] and state["start_time"] == held["start_time"]
        assert held["hermes_home"] and held["pidns"]
        life.ingest_service(box, observed_at=time.time())
        life.ingest_environment(box, home=home, observed_at=time.time())
        assert _events(box) == []
        assert "hermes_gateway" in life.available_sources(box)[life.AVAILABILITY_CHANGED]
        # Exact native RPC admission with a synthetic signed receiver.
        service = EventsService(box, keys, lifecycle_ready=lambda: True, post=lambda _u, body, _h, **_kw: (
            200, json.dumps({"challenge": json.loads(body)["challenge"]}).encode()))
        principal = Principal(key.id, key.name, key.scopes)
        subscription = service.subscribe(principal, {
            "name": life.AVAILABILITY_CHANGED, "arguments": {**GATEWAY_SELECTOR, "to_status": "recovered"},
            "delivery": {"mode": "webhook", "url": "https://callback.example/events", "secret": SECRET}})
        assert subscription["id"]

    assert life.gateway_observation(home) is None
    with producer(2) as second:
        assert second["incarnation"] != first["incarnation"] and second["version"] == first["version"]
        life.ingest_environment(Inbox(box.path), home=home, observed_at=time.time())
        assert len(_events(box)) == 1
        life.ingest_environment(Inbox(box.path), home=home, observed_at=time.time())
        assert len(_events(box)) == 1
        sent = []

        def receive(url, body, headers, **kwargs):
            signed = b".".join((headers["webhook-id"].encode(), headers["webhook-timestamp"].encode(), body))
            expected = "v1," + base64.b64encode(hmac.digest(b"a" * 24, signed, "sha256")).decode()
            assert hmac.compare_digest(expected, headers["webhook-signature"])
            sent.append(json.loads(body))
            return 200, b""

        worker = DeliveryWorker(Inbox(box.path), keys, post=receive)
        assert worker.tick()
        assert not worker.tick()
        [event] = sent
        assert event["name"] == life.AVAILABILITY_CHANGED and event["data"]["status"] == "recovered"
        assert event["data"]["target_kind"] == "hermes_gateway"
        assert event["data"]["previous_incarnation"] == first["incarnation"]
        assert event["data"]["incarnation"] == second["incarnation"]


def test_availability_targets_and_status_filters_never_cross(tmp_path):
    box = Inbox(tmp_path / "db")
    keys = KeyStore(tmp_path / "keys.json")
    key, _ = keys.create("operator", Scopes(access="admin"))
    principal = Principal(key.id, key.name, key.scopes)
    now = time.time()
    life.ingest_service(box, observed_at=now - 3)
    life.reconcile_gateway(box, {"incarnation": FIRST, "ready": True}, observed_at=now - 3)
    service = EventsService(box, keys, lifecycle_ready=lambda: True, post=lambda _u, body, _h, **_kw: (
        200, json.dumps({"challenge": json.loads(body)["challenge"]}).encode()))
    availability = next(e for e in service.list(principal)["events"] if e["name"] == life.AVAILABILITY_CHANGED)
    assert availability["inputSchema"]["properties"]["target_kind"]["enum"] == ["hermcp", "hermes_gateway"]
    with pytest.raises(ValueError):
        service.subscribe(principal, {**_service_request(), "arguments": {**SELECTOR, "to_status": "restart_requested"}})
    with pytest.raises(ValueError):
        service.subscribe(principal, {**_service_request(), "arguments": {**SELECTOR, "target_kind": "remote_host"}})
    service_sub = service.subscribe(principal, {**_service_request(), "arguments": {**SELECTOR, "to_status": "recovered"}})
    gateway_sub = service.subscribe(principal, {**_service_request(),
        "arguments": {**GATEWAY_SELECTOR, "to_status": "recovered"}})
    assert service_sub["id"] != gateway_sub["id"]
    # Gateway restart request is never readiness and must not reach either
    # recovered-only subscriber.
    life.reconcile_gateway(box, {"incarnation": FIRST, "ready": True, "restart_requested": True},
                           observed_at=now - 2)
    life.reconcile_service(box, incarnation=SECOND, observed_at=now - 1)
    life.reconcile_gateway(box, {"incarnation": THIRD, "ready": True}, observed_at=now - 1)
    sent = []

    def post(url, body, headers, **kwargs):
        sent.append((headers["X-MCP-Subscription-Id"], json.loads(body)["data"]))
        return 200, b""

    worker = DeliveryWorker(box, keys, post=post)
    assert worker.tick() and worker.tick() and not worker.tick()
    assert {sub: payload["target_kind"] for sub, payload in sent} == {
        service_sub["id"]: "hermcp", gateway_sub["id"]: "hermes_gateway"}
    assert all(payload["status"] == "recovered" for _, payload in sent)


def test_old_event_names_not_advertised_or_remapped_and_pending_delivery_fails_closed(tmp_path):
    box = Inbox(tmp_path / "db")
    keys = KeyStore(tmp_path / "keys.json")
    key, _ = keys.create("operator", Scopes(access="admin"))
    principal = Principal(key.id, key.name, key.scopes)
    now = time.time()
    life.ingest_service(box, observed_at=now - 3)
    service = EventsService(box, keys, lifecycle_ready=lambda: True)
    old_name = "hermcp.service.recovered"
    retired = {old_name, "hermes.gateway.lifecycle_changed", "hermes.host.rebooted", "hermes.update.status_changed"}
    assert not retired & {e["name"] for e in service.list(principal)["events"]}
    with pytest.raises(ValueError):
        service.subscribe(principal, {**_service_request(), "name": old_name, "arguments": UPDATE_SELECTOR})
    # Synthetic persisted pre-upgrade subscription and pending outbox row.
    # Retain its historical event evidence, but do not remap or deliver it.
    box.upsert_subscription(subscription_id="legacy", owner_key_id=key.id,
                            key_fingerprint=owner_fingerprint(key.hash),
                            callback_url="https://callback.invalid/hook", signing_secret=SECRET,
                            expires_at=now + 600, now=now, selector_kind="lifecycle_instance",
                            selector_keys=UPDATE_SELECTOR, event_types=(old_name,))
    payload = {"instance_id": "local", "status": "recovered", "incarnation": SECOND,
               "previous_incarnation": FIRST}
    with box._session() as db:
        cursor = db.execute("""INSERT INTO events(ts,source,kind,summary,origin,dedupe_key,
            event_identity,event_selectors,event_payload) VALUES(?, 'hermes', ?, '', 'mcp_event', ?, ?, ?, ?)""",
            (_iso(now), old_name, "mcp:evt_legacy", "evt_legacy",
             json.dumps({"lifecycle_instance": UPDATE_SELECTOR}, separators=(",", ":")),
             json.dumps(payload, separators=(",", ":"))))
        box._enqueue_typed_event(db, cursor.lastrowid, now)
    life.reconcile_service(box, incarnation=THIRD, observed_at=now - 1)
    worker = DeliveryWorker(box, keys, post=lambda *_a, **_kw: pytest.fail("legacy event misdelivered"))
    assert worker.tick()
    assert not worker.tick()
    with box._session() as db:
        assert db.execute("SELECT COUNT(*) FROM events WHERE kind=?", (old_name,)).fetchone()[0] == 1
        assert db.execute("SELECT outcome FROM delivery_receipts").fetchone()[0] == "failed"


def test_expired_availability_subscription_cannot_deliver(tmp_path):
    box = Inbox(tmp_path / "db")
    keys = KeyStore(tmp_path / "keys.json")
    key, _ = keys.create("operator", Scopes(access="admin"))
    now = time.time()
    life.reconcile_service(box, incarnation=FIRST, observed_at=now - 3)
    box.upsert_subscription(subscription_id="expires", owner_key_id=key.id,
                            key_fingerprint=owner_fingerprint(key.hash),
                            callback_url="https://callback.invalid/hook", signing_secret=SECRET,
                            expires_at=now + 60, now=now, selector_kind=life.AVAILABILITY_KIND,
                            selector_keys=SELECTOR, event_types=(life.AVAILABILITY_CHANGED,))
    life.reconcile_service(box, incarnation=SECOND, observed_at=now - 1)
    worker = DeliveryWorker(box, keys, clock=lambda: now + 120,
                            post=lambda *_a, **_kw: pytest.fail("expired event delivered"))
    assert worker.tick()
    assert not worker.tick()


def test_availability_catalog_schema_matches_target_state_contract():
    import jsonschema

    event = next(e for e in mcp_events.catalog()["events"] if e["name"] == life.AVAILABILITY_CHANGED)
    jsonschema.validate({**SELECTOR, "to_status": "recovered"}, event["inputSchema"])
    jsonschema.validate({**GATEWAY_SELECTOR, "to_status": "restart_requested"}, event["inputSchema"])
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**SELECTOR, "to_status": "restart_requested"}, event["inputSchema"])
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**SELECTOR, "target_kind": "remote_host"}, event["inputSchema"])
    payload = {**SELECTOR, "status": "recovered", "incarnation": SECOND, "previous_incarnation": FIRST}
    jsonschema.validate(payload, event["payloadSchema"])
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({k: v for k, v in payload.items() if k != "previous_incarnation"}, event["payloadSchema"])
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**payload, "status": "restart_requested"}, event["payloadSchema"])
