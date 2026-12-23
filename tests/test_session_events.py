"""Session-turn events (#130): the exact profile+session subscription and its producer.

The repro this file pins down is the one the card names: a chat turn in a session, a Kanban card
that turn created, and the automatic follow-up turn the card's return wakes -- the subscriber must
get a SECOND event, carrying the follow-up turn's own id, not a repeat of the first.
"""
import json

import pytest

from hermcp.adapters import mcp_events, session_events
from hermcp.adapters.inbox_store import Inbox
from hermcp.adapters.mcp_events_service import EventsService
from hermcp.adapters.mcp_events_worker import DeliveryWorker
from hermcp.keys import KeyStore
from hermcp.registry import Principal
from hermcp.scopes import Scopes

NAME = session_events.SESSION_TURN_SETTLED
SECRET = "whsec_" + "YWFh" * 8
PROFILE = "orchy"
SESSION = "agent:orchy:local:dm:dot"


def _setup(tmp_path, profiles=("orchy",)):
    box = Inbox(tmp_path / "inbox.db")
    store = KeyStore(tmp_path / "keys.json")
    key, _ = store.create("subscriber", Scopes(toolsets=["inbox", "sessions"], profiles=list(profiles)))
    return box, store, key, Principal(key.id, key.name, key.scopes)


def _service(box, store):
    """A real EventsService; its callback challenge is recorded, not counted as a delivery."""
    challenges = []
    sent = []

    def post(url, body, headers, **kwargs):
        payload = json.loads(body)
        if payload.get("type") == "verification":
            challenges.append(payload)
            return 200, body
        sent.append(payload)
        return 200, body

    return EventsService(box, store, post=post), sent


def _subscribe(service, principal, session=SESSION, profile=PROFILE, types=(NAME,)):
    return service.subscribe(principal, {
        "selector": {"kind": "session_turn", "keys": {"profile": profile, "session_id": session}},
        "eventTypes": list(types),
        "delivery": {"mode": "webhook", "url": "https://callback.invalid/hook", "secret": SECRET},
    })


def test_catalog_advertises_the_session_event_next_to_the_unchanged_run_entry(tmp_path):
    events = {entry["name"]: entry for entry in mcp_events.catalog()["events"]}
    assert "selectorKinds" not in events[mcp_events.RUN_SETTLED]
    assert events[NAME]["selectorKinds"] == ["session_turn"]
    assert events[NAME]["payloadSchema"]["additionalProperties"] is False
    assert set(events[NAME]["payloadSchema"]["required"]) == {
        "profile", "session_id", "run_id", "turn_id", "status", "timestamp"}


def test_subscribe_validation_is_exact_and_profile_scoped(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    service, _ = _service(box, store)
    params = {"selector": {"kind": "session_turn", "keys": {"profile": PROFILE, "session_id": SESSION}},
              "eventTypes": [NAME],
              "delivery": {"mode": "webhook", "url": "https://callback.invalid/hook", "secret": SECRET}}
    for bad in (
        {"selector": {"kind": "session_turn", "keys": {"profile": PROFILE}}},                       # missing key
        {"selector": {"kind": "session_turn", "keys": {"profile": PROFILE, "session_id": "*"}}},    # wildcard
        {"selector": {"kind": "session_turn", "keys": {"profile": PROFILE, "session_id": SESSION,
                                                       "extra": "x"}}},                             # extra key
        {"selector": {"kind": "session_turn", "keys": {"profile": "other", "session_id": SESSION}}},  # foreign profile
        {"eventTypes": []},                                                                          # no filter
        {"eventTypes": [mcp_events.RUN_SETTLED]},                                                    # run name in typed form
        {"eventTypes": ["hermes.session.turn.started"]},                                             # unknown type
        {"name": mcp_events.RUN_SETTLED, "arguments": {"run_id": "r1", "profile": PROFILE}},         # mixed forms
    ):
        with pytest.raises((ValueError, PermissionError)):
            service.subscribe(principal, {**params, **bad})
    sub = _subscribe(service, principal)
    assert sub["id"].startswith("sub_")
    # Same selector, different filter order or duplicates: same subscription identity.
    assert service.subscribe(principal, {**params, "eventTypes": [NAME, NAME]})["id"] == sub["id"]


def test_follow_up_turn_from_a_kanban_return_emits_a_second_event(tmp_path):
    """Dot -> Orchy chat turn, one researcher card, automatic Orchy follow-up turn: two events."""
    box, store, key, principal = _setup(tmp_path)
    service, sent = _service(box, store)
    _subscribe(service, principal)
    worker = DeliveryWorker(box, store, post=lambda url, body, headers, **kw: (sent.append(json.loads(body)), (200, b""))[1])

    first = session_events.emit_settled_turn(
        box, profile=PROFILE, session_id=SESSION, run_id="run_chat_1", turn_id="turn_1", status="completed")
    assert worker.tick()
    # The follow-up turn is a different turn of the same session, started by the Kanban return.
    second = session_events.emit_settled_turn(
        box, profile=PROFILE, session_id=SESSION, run_id="run_wake_2", turn_id="turn_2", status="completed")
    assert worker.tick()

    assert first != second
    assert [e["name"] for e in sent] == [NAME, NAME]
    assert [e["data"]["turn_id"] for e in sent] == ["turn_1", "turn_2"]
    assert [e["data"]["run_id"] for e in sent] == ["run_chat_1", "run_wake_2"]
    assert all(e["data"]["session_id"] == SESSION and e["data"]["profile"] == PROFILE for e in sent)
    assert all(set(e["data"]) == {"profile", "session_id", "run_id", "turn_id", "status", "timestamp"}
               for e in sent)


def test_only_the_exact_session_is_delivered(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    service, sent = _service(box, store)
    _subscribe(service, principal, session=SESSION)
    worker = DeliveryWorker(box, store, post=lambda url, body, headers, **kw: (sent.append(json.loads(body)), (200, b""))[1])
    session_events.emit_settled_turn(box, profile=PROFILE, session_id="agent:orchy:local:dm:someone-else",
                                     run_id="run_x", turn_id="turn_x", status="completed")
    session_events.emit_settled_turn(box, profile="dot", session_id=SESSION,
                                     run_id="run_y", turn_id="turn_y", status="completed")
    assert worker.tick() is False
    assert sent == []
    session_events.emit_settled_turn(box, profile=PROFILE, session_id=SESSION,
                                     run_id="run_z", turn_id="turn_z", status="completed")
    assert worker.tick()
    assert [e["data"]["turn_id"] for e in sent] == ["turn_z"]


def test_delivery_rechecks_authorization_and_revocation(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    service, sent = _service(box, store)
    sub = _subscribe(service, principal)
    worker = DeliveryWorker(box, store, post=lambda url, body, headers, **kw: (sent.append(json.loads(body)), (200, b""))[1])
    # Narrowing the key's profile scope after subscribing stops the delivery.
    store.update_scopes(key.id, Scopes(toolsets=["inbox", "sessions"], profiles=["dot"]))
    session_events.emit_settled_turn(box, profile=PROFILE, session_id=SESSION,
                                     run_id="run_1", turn_id="turn_1", status="completed")
    assert worker.tick() and sent == []
    # Restoring the scope does not resurrect the cancelled attempt; a new turn is delivered again.
    store.update_scopes(key.id, Scopes(toolsets=["inbox", "sessions"], profiles=[PROFILE]))
    session_events.emit_settled_turn(box, profile=PROFILE, session_id=SESSION,
                                     run_id="run_2", turn_id="turn_2", status="completed")
    assert worker.tick()
    assert [e["data"]["turn_id"] for e in sent] == ["turn_2"]
    # A revoked (unsubscribed) subscription stops delivery as well.
    assert service.unsubscribe(principal, {"selector": {"kind": "session_turn",
                                                        "keys": {"profile": PROFILE, "session_id": SESSION}},
                                           "eventTypes": [NAME],
                                           "delivery": {"mode": "webhook", "url": "https://callback.invalid/hook"}}) == {}
    session_events.emit_settled_turn(box, profile=PROFILE, session_id=SESSION,
                                     run_id="run_3", turn_id="turn_3", status="completed")
    assert worker.tick() is False
    assert [e["data"]["turn_id"] for e in sent] == ["turn_2"]
    assert box.get_subscription(sub["id"], owner_key_id=key.id) is None


def test_payload_rejects_extra_fields_and_free_text(tmp_path):
    box, _, _, _ = _setup(tmp_path)
    good = {"profile": PROFILE, "session_id": SESSION, "run_id": "r", "turn_id": "t",
            "status": "completed", "timestamp": "2026-12-21T10:00:00Z"}
    assert session_events.validate_payload(good)
    assert session_events.validate_payload({**good, "summary": "run finished"})
    for bad in ({**good, "output": "secret text"}, {**good, "status": "running"},
                {**good, "summary": "line\nbreak"}, {**good, "summary": "x" * 201},
                {k: v for k, v in good.items() if k != "turn_id"}, {**good, "session_id": "*"}):
        assert not session_events.validate_payload(bad)
    with pytest.raises(ValueError):
        session_events.emit_settled_turn(box, profile=PROFILE, session_id=SESSION, run_id="r",
                                         turn_id="t", status="running")


def test_duplicate_emission_is_deduplicated_by_turn_identity(tmp_path):
    box, store, key, principal = _setup(tmp_path)
    service, sent = _service(box, store)
    _subscribe(service, principal)
    worker = DeliveryWorker(box, store, post=lambda url, body, headers, **kw: (sent.append(json.loads(body)), (200, b""))[1])
    first = session_events.emit_settled_turn(box, profile=PROFILE, session_id=SESSION,
                                             run_id="run_1", turn_id="turn_1", status="completed")
    again = session_events.emit_settled_turn(box, profile=PROFILE, session_id=SESSION,
                                             run_id="run_1", turn_id="turn_1", status="completed")
    assert first == again
    assert worker.tick()
    assert worker.tick() is False
    assert len(sent) == 1


def test_hook_observer_emits_for_an_automatic_turn(tmp_path, monkeypatch):
    """The real hook callback: a kanban-wake follow-up turn produces its own event."""
    box, _, _, _ = _setup(tmp_path)
    monkeypatch.setattr(session_events, "_hook_settings", lambda: type("S", (), {"data": tmp_path})())
    monkeypatch.setattr(session_events, "get_inbox", lambda settings: box)
    monkeypatch.setattr(session_events, "_profile_name", lambda: PROFILE)
    session_events.handle_turn_end(session_id=SESSION, turn_id="turn_wake", task_id="t_card_1", completed=True,
                                   assistant_response="untrusted output text", platform="local")
    with box._session() as db:
        rows = [dict(r) for r in db.execute(
            "SELECT kind, event_payload FROM events WHERE origin='mcp_event'")]
    assert len(rows) == 1
    payload = json.loads(rows[0]["event_payload"])
    assert rows[0]["kind"] == NAME
    assert payload["turn_id"] == "turn_wake" and payload["run_id"] == "t_card_1"
    assert "untrusted output text" not in json.dumps(payload)


def test_hook_registration_attaches_the_observer():
    seen = []

    class Ctx:
        def register_hook(self, name, fn):
            seen.append((name, fn))

    assert session_events.register_hooks(Ctx()) is True
    assert [name for name, _ in seen] == ["on_session_end"]
    assert seen[0][1] is session_events.handle_turn_end


def test_typed_events_stay_out_of_the_inbox_reader(tmp_path):
    box, _, _, _ = _setup(tmp_path)
    session_events.emit_settled_turn(box, profile=PROFILE, session_id=SESSION,
                                     run_id="run_1", turn_id="turn_1", status="completed")
    assert box.poll(include_older=True)["events"] == []


def test_importing_the_producer_first_does_not_race_the_shared_module():
    """The plugin's own entry point imports ``session_events`` before ``mcp_events``.

    ``__init__.py:register`` does ``from .adapters import session_events``; a module-level
    ``from . import mcp_events`` in the producer made that a circular import, so the slice crashed
    on the real load path while these tests passed on the lucky import order. Run it in a fresh
    interpreter to keep the order honest.
    """
    import subprocess
    import sys
    import tempfile
    from pathlib import Path

    import hermcp

    # The checkout under test, named `hermcp` in a temp parent: `__file__` resolves through a
    # symlinked checkout (a worktree linked into a scratch dir) into the wrong directory, and the
    # subprocess must not fall back to an installed copy of the plugin instead.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "plugins"
        root.mkdir()
        (root / "hermcp").symlink_to(Path(hermcp.__path__[0]), target_is_directory=True)
        probe = (
            "import sys; sys.path.insert(0, %r);"
            "import hermcp.adapters.session_events as s;"
            "import hermcp.adapters.mcp_events as m;"
            "assert 'session_turn' in m.SELECTORS, m.SELECTORS;"
            "print('ok')" % str(root)
        )
        done = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, cwd=str(root))
    assert done.returncode == 0, done.stderr
    assert "ok" in done.stdout


def test_summary_is_optional_and_never_invented(tmp_path):
    """The optional summary is only ever the ledger's own row, and its absence is not an error.

    ``Inbox.terminal_event`` selects no ``summary`` column today, so the field stays absent -- which
    the contract allows. The important half is that the producer neither crashes nor fabricates one,
    and that it does carry the summary the moment the ledger row exposes it.
    """
    box, store, key, principal = _setup(tmp_path)
    service, sent = _service(box, store)
    _subscribe(service, principal)
    worker = DeliveryWorker(box, store, post=lambda url, body, headers, **kw: (sent.append(json.loads(body)), (200, b""))[1])
    safe = "Run finished (3 characters of output). Read it with chat_run_status."
    box.push_system(kind="run_finished", summary=safe, run_id="run_chat_1", profile=PROFILE,
                    requester="dot", dedupe_key="run_chat_1:run_finished")
    session_events.emit_settled_turn(box, profile=PROFILE, session_id=SESSION,
                                     run_id="run_chat_1", turn_id="turn_1", status="completed")
    assert worker.tick()
    # No summary column on today's terminal_event row: absent, never invented, never an error.
    assert "summary" not in sent[0]["data"]
    assert sent[0]["data"]["turn_id"] == "turn_1"
    # If the ledger row does expose a summary, the producer reuses exactly that text.
    assert session_events._safe_summary(
        type("B", (), {"terminal_event": lambda self, run_id: {"summary": safe}})(), "run_chat_1") == safe
    assert session_events._safe_summary(
        type("B", (), {"terminal_event": lambda self, run_id: {"kind": "run_finished"}})(), "run_chat_1") is None
