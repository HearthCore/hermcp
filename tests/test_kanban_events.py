"""Kanban card events (#132): exact {board, card_id} status transitions and comment ids.

Synthetic values only; every test runs against a temporary HERMES_HOME (`home` fixture) with its own
board database, so nothing here touches a live board.
"""

import ast
import json
import sqlite3
import tempfile
import time
from pathlib import Path

import pytest

import hermcp
from hermcp.adapters import kanban_events as KE
from hermcp.adapters import mcp_events
from hermcp.adapters.inbox_store import Inbox
from hermcp.adapters.mcp_events_service import EventsService
from hermcp.adapters.mcp_events_worker import DeliveryWorker
from hermcp.adapters.subscriptions import owner_fingerprint
from hermcp.keys import KeyStore
from hermcp.registry import Principal
from hermcp.scopes import Scopes

BOARD = "default"
CARD = "t_abc12345"
OTHER_CARD = "t_def67890"
SECRET = "whsec_" + "YWFh" * 8
URL = "https://callback.invalid/hook"

_SCHEMA = """
CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL, assignee TEXT);
CREATE TABLE task_comments (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                            author TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER,
                          kind TEXT NOT NULL, payload TEXT, created_at INTEGER NOT NULL);
"""


@pytest.fixture()
def board(home, monkeypatch):
    """A minimal board database with the kernel's tables, plus two cards.

    ``HERMES_KANBAN_HOME`` is pinned to the temp home: the kernel resolves boards from the *default*
    Hermes root (shared across profiles by design), so without the pin the slice would read the live
    board instead of this fixture's.
    """
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    # ``developer`` is a real profile home here, so an author naming it resolves as a profile.
    (home / "profiles" / "developer").mkdir(parents=True, exist_ok=True)
    db = home / "kanban.db"
    con = sqlite3.connect(db)
    con.executescript(_SCHEMA)
    con.execute("INSERT INTO tasks VALUES (?, 'Card A', 'todo', 'developer')", (CARD,))
    con.execute("INSERT INTO tasks VALUES (?, 'Card B', 'todo', 'researcher')", (OTHER_CARD,))
    con.commit()
    con.close()
    return db


def kernel(db, card_id, kind, payload=None, status=None):
    """Write one kernel event the way hermes_cli.kanban_db does (event + landed status)."""
    con = sqlite3.connect(db)
    now = int(time.time())
    cur = con.execute(
        "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?,?,?,?)",
        (card_id, kind, json.dumps(payload) if payload is not None else None, now),
    )
    if status is not None:
        con.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, card_id))
    con.commit()
    event_id = cur.lastrowid
    con.close()
    return event_id


def comment(db, card_id, author, body):
    con = sqlite3.connect(db)
    now = int(time.time())
    cur = con.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?,?,?,?)", (card_id, author, body, now))
    con.execute(
        "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'commented', ?, ?)",
        (card_id, json.dumps({"author": author, "len": len(body)}), now),
    )
    con.commit()
    comment_id = cur.lastrowid
    con.close()
    return comment_id


def subscribe(box, key, keys, types, sub_id="sub_card"):
    now = time.time()
    return box.upsert_subscription(
        subscription_id=sub_id,
        owner_key_id=key.id,
        key_fingerprint=owner_fingerprint(key.hash),
        callback_url=URL,
        signing_secret=SECRET,
        expires_at=now + 600,
        now=now,
        selector_kind=KE.selector_kind(keys),
        selector_keys=keys,
        event_types=tuple(types),
    )


def sent_events(box, store, limit=10):
    """Run the real delivery worker against a recording post; return the delivered envelopes."""
    sent = []

    def post(url, body, headers, **kwargs):
        payload = json.loads(body)
        if payload.get("type") == "verification":  # the subscribe challenge; echo it back
            return 200, json.dumps({"challenge": payload["challenge"]}).encode()
        sent.append(payload)
        return 200, b""

    worker = DeliveryWorker(box, store, post=post)
    for _ in range(limit):
        if not worker.tick():
            break
    return sent


def ledger(box):
    with box._session() as db:
        return [json.loads(r[0]) for r in db.execute("SELECT event_payload FROM events WHERE origin='mcp_event' ORDER BY id").fetchall()]


def key_for(tmp_path, profiles=("*",), name="subscriber", toolsets=("inbox", "kanban")):
    store = KeyStore(tmp_path / "keys.json")
    key, _ = store.create(name, Scopes(toolsets=list(toolsets), profiles=list(profiles)))
    return store, key


def key_at_process_store(home, profiles=("*",), name="subscriber"):
    """A key in the store the *process* resolves (``<HERMES_HOME>/plugin-data/hermcp/keys.json``).

    The producer resolves a comment author through its own process key store, so a test that drives
    the real hook must put the key where that store looks.
    """
    path = home / "plugin-data" / "hermcp" / "keys.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    store = KeyStore(path)
    key, _ = store.create(name, Scopes(toolsets=["inbox", "kanban"], profiles=list(profiles)))
    return store, key


def seed(box, board, card_id, status):
    """The card's first kernel row: ``create_task`` names the status it lands in."""
    return kernel(board, card_id, "created", {"assignee": "developer", "status": status}, status=status)


def move(box, board, card_id, kind, payload, status, previous=None):
    """The native ingestion boundary: one kernel row, then the producer hook for that row.

    ``previous`` is accepted for readability but not passed: the real call site never supplies a
    prior status, so the hook must derive it from the card's own history.
    """
    event_id = kernel(board, card_id, kind, payload, status=status)
    KE.hermes_kanban_hook(
        board=BOARD, card_id=card_id, kind=kind, event_id=event_id, payload=payload, inbox=box
    )
    return event_id


# -- registration and selector validation -------------------------------------------------------
def test_registration_fills_the_kanban_slot_and_catalog():
    assert KE.KIND in mcp_events.SELECTORS
    definition = mcp_events.SELECTORS[KE.KIND]
    assert definition.keys == frozenset({"board", "card_id"})
    names = {e["name"] for e in mcp_events.catalog()["events"]}
    assert {KE.STATUS_CHANGED, KE.COMMENT_ADDED} <= names
    entry = next(e for e in mcp_events.catalog()["events"] if e["name"] == KE.STATUS_CHANGED)
    assert entry["selectorKinds"] == [KE.KIND, KE.KIND + ":" + KE.FILTER]


@pytest.mark.parametrize(
    "keys",
    [
        {"board": BOARD},
        {"card_id": CARD},
        {"board": BOARD, "card_id": CARD, "extra": "x"},
        {"board": "Default", "card_id": CARD},
        {"board": BOARD, "card_id": "t_*"},
        {"board": BOARD, "card_id": CARD, "to_status": "shipped"},
        {"board": "", "card_id": CARD},
    ],
)
def test_selector_rejects_anything_but_exact_keys(keys):
    assert not KE.validate_selector(keys)
    with pytest.raises(ValueError):
        mcp_events.validated_selector(KE.KIND, keys, [KE.STATUS_CHANGED])


def test_status_filter_is_an_accepted_exact_variant():
    keys = {"board": BOARD, "card_id": CARD, "to_status": "done"}
    assert KE.validate_selector(keys)
    assert mcp_events.SELECTORS[KE.KIND].validate_selector(keys)
    assert not KE.validate_selector({**keys, "to_status": "shipped"})
    # Reachable through the shared selector: the slice's own validator decides the optional variant.
    assert mcp_events.validated_selector(KE.KIND, keys, [KE.STATUS_CHANGED]).keys == KE.KEYS


def test_status_filter_is_refused_for_a_comment_subscription(board, tmp_path):
    keys = {"board": BOARD, "card_id": CARD, "to_status": "done"}
    store, key = key_for(tmp_path, profiles=["developer"])
    box = Inbox(tmp_path / "inbox.db")
    assert not KE.authorize_subscribe(box, key, keys, [KE.COMMENT_ADDED], time.time())


def test_a_filtered_status_subscription_receives_only_that_target_status(board, tmp_path):
    store, key = key_for(tmp_path, profiles=["developer"])
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD, "to_status": "done"}, [KE.STATUS_CHANGED], sub_id="sub_done")
    move(box, board, CARD, "status", {"status": "ready"}, "ready", "todo")
    move(box, board, CARD, "completed", {"summary": "done"}, "done", "ready")
    sent = sent_events(box, store)
    assert [(e["data"]["from_status"], e["data"]["to_status"]) for e in sent] == [("ready", "done")]


def test_an_unfiltered_card_subscription_still_gets_every_transition(board, tmp_path):
    store, key = key_for(tmp_path, profiles=["developer"])
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.STATUS_CHANGED], sub_id="sub_plain")
    subscribe(box, key, {"board": BOARD, "card_id": CARD, "to_status": "done"}, [KE.STATUS_CHANGED], sub_id="sub_done")
    seed(box, board, CARD, "todo")
    move(box, board, CARD, "status", {"status": "ready"}, "ready", "todo")
    move(box, board, CARD, "completed", {"summary": "done"}, "done", "ready")
    sent = sent_events(box, store)
    # One delivery per (subscription, event): the plain one gets both, the filtered one only "done".
    assert sorted(e["data"]["to_status"] for e in sent) == ["done", "done", "ready"]
    with box._session() as db:
        outcomes = [r[0] for r in db.execute("SELECT outcome FROM delivery_receipts ORDER BY rowid")]
    assert outcomes == ["delivered"] * 3


def test_slice_registers_when_mcp_events_is_imported_first():
    """Regression: the shared module imports this slice at its end, during its own load.

    Reading ``mcp_events._identifier`` at module level used to raise a circular-import
    AttributeError that a shared ``except Exception: pass`` swallowed, leaving ``SELECTORS`` empty
    and the whole slice invisible to the service and catalog. The subprocess imports the *slice*
    first (which is what pulls ``mcp_events`` in during the slice's own load) and runs with an
    explicit ``PYTHONPATH`` and cwd so it does not depend on the checkout's parent directory.

    The package root comes from the imported package (``hermcp.__path__``), never from
    ``__file__``: a suite run through a symlinked checkout (a worktree linked into a scratch dir)
    resolves ``__file__`` into the link target's neighbourhood, so a path derived from it names the
    wrong directory and the subprocess cannot import ``hermcp`` at all.
    """
    import os
    import subprocess
    import sys

    plugin_dir = Path(hermcp.__path__[0])
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "plugins"
        root.mkdir()
        (root / "hermcp").symlink_to(plugin_dir, target_is_directory=True)
        code = (
            "import hermcp.adapters.kanban_events as k, hermcp.adapters.mcp_events as m;"
            "print(sorted(m.SELECTORS));"
            "print(sorted(k.EVENTS))"
        )
        env = {**os.environ, "PYTHONPATH": str(root)}
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                             cwd=str(root), env=env)
    assert out.returncode == 0, out.stderr
    kinds, events = out.stdout.strip().splitlines()
    assert {KE.KIND, KE.KIND + ":" + KE.FILTER} <= set(ast.literal_eval(kinds))
    assert events == str(sorted([KE.STATUS_CHANGED, KE.COMMENT_ADDED]))


def test_the_filtered_kind_lands_in_the_table_the_shared_layer_reads():
    """Regression: the slice must install into the *live* shared module, not a re-imported copy.

    Under Hermes the plugin is mounted as ``hermes_plugins.<slug>``. When the plain package name
    (``hermcp``) is importable as well — it is, whenever the plugin's parent directory is on
    ``sys.path`` — a hard-coded ``hermcp.adapters.mcp_events`` resolves to a *different* module
    object with its own ``SELECTORS`` table. The filtered kind then lands in a table nobody reads
    and a ``{board, card_id, to_status}`` subscription is refused at subscribe time.

    The assertion is the observable one: after the slice installs, the **mounted** module (the one
    the service and catalog read) must accept the filtered selector. Checking table membership is
    not enough — both modules install their own kinds at import, so membership holds either way.
    """
    import os
    import subprocess
    import sys

    plugin_dir = Path(hermcp.__path__[0])
    # The subprocess needs the checkout under test importable under the *name* `hermcp`, and it must
    # not pick up an installed copy instead. A checkout whose directory is not called `hermcp` (a
    # worktree, a scratch clone) gets a link of that name in a temp parent, and that parent goes
    # first on the path.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "plugins"
        root.mkdir()
        (root / "hermcp").symlink_to(plugin_dir, target_is_directory=True)
        code = (
            "import sys, types, importlib;"
            "sys.path.insert(0, sys.argv[2]);"
            "pkg = types.ModuleType('hermes_plugins'); pkg.__path__ = [sys.argv[2]]; sys.modules['hermes_plugins'] = pkg;"
            "plain = importlib.import_module('hermcp.adapters.mcp_events');"
            "mounted = importlib.import_module('hermes_plugins.hermcp.adapters.mcp_events');"
            "k = importlib.import_module('hermes_plugins.hermcp.adapters.kanban_events');"
            "assert plain.__file__.startswith(sys.argv[2]), plain.__file__;"
            # Drop the kind from both tables so only a fresh install can put it back.
            "[mod.SELECTORS.pop('kanban_card:to_status', None) for mod in (plain, mounted)];"
            "k._INSTALLED = False; k._install_selector_kinds();"
            "keys = {'board': 'default', 'card_id': 't_abc12345', 'to_status': 'done'};"
            "evts = ['hermes.kanban.task.status_changed'];"
            "mounted.validated_selector('kanban_card:to_status', keys, evts);"
            "print('accepted')"
        )
        env = {**os.environ, "PYTHONPATH": str(root)}
        out = subprocess.run([sys.executable, "-c", code, str(plugin_dir), str(root)],
                             capture_output=True, text=True, timeout=120, cwd=str(root), env=env)
    assert out.returncode == 0, (out.stderr, str(plugin_dir), str(root), env.get("PYTHONPATH"))
    assert out.stdout.strip() == "accepted"


def test_event_types_are_limited_to_this_slice():
    for types in ([], ["hermes.run.settled"], ["hermes.kanban.task.unknown"]):
        with pytest.raises(ValueError):
            mcp_events.validated_selector(KE.KIND, {"board": BOARD, "card_id": CARD}, types)


# -- payload validators: no text, no raw content ------------------------------------------------
def test_status_payload_requires_a_real_transition_and_no_extra_fields():
    ok = {"board": BOARD, "card_id": CARD, "from_status": "todo", "to_status": "ready", "timestamp": "2026-12-21T10:00:00Z"}
    assert KE.validate_status_payload(ok)
    assert not KE.validate_status_payload({**ok, "to_status": "todo"})  # no transition
    assert not KE.validate_status_payload({**ok, "to_status": "shipped"})  # not a card status
    assert not KE.validate_status_payload({**ok, "comment": "text"})  # extra field
    assert not KE.validate_status_payload({k: v for k, v in ok.items() if k != "timestamp"})


def test_comment_payload_has_an_id_but_never_the_text():
    ok = {"board": BOARD, "card_id": CARD, "comment_id": "42", "timestamp": "2026-12-21T10:00:00Z"}
    assert KE.validate_comment_payload(ok)
    assert KE.validate_comment_payload({**ok, "author_id": "hermcp:developer"})
    assert not KE.validate_comment_payload({**ok, "text": "please deploy"})
    assert not KE.validate_comment_payload({**ok, "body": "please deploy"})
    assert not KE.validate_comment_payload({k: v for k, v in ok.items() if k != "comment_id"})


# -- the producer: real transitions only, once each ---------------------------------------------
def test_only_a_real_transition_of_the_subscribed_card_is_emitted(board, tmp_path):
    store, key = key_for(tmp_path)
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.STATUS_CHANGED])

    # The card's first landing (create) is a real transition out of BEFORE_FIRST.
    move(box, board, CARD, "created", {"status": "todo"}, "todo")
    assert [(e["from_status"], e["to_status"]) for e in ledger(box)] == [("triage", "todo")]
    move(box, board, CARD, "status", {"status": "todo"}, "todo", "todo")  # no move
    move(box, board, CARD, "heartbeat", None, "todo", "todo")  # no status
    assert len(ledger(box)) == 1
    move(box, board, OTHER_CARD, "status", {"status": "done"}, "done", "todo")  # other card
    move(box, board, CARD, "status", {"status": "ready"}, "ready", "todo")
    move(box, board, CARD, "completed", {"summary": "done"}, "done", "ready")

    sent = sent_events(box, store)
    assert [(e["data"]["from_status"], e["data"]["to_status"]) for e in sent] == [
        ("triage", "todo"), ("todo", "ready"), ("ready", "done"),
    ]
    assert all(set(e["data"]) == {"board", "card_id", "from_status", "to_status", "timestamp"} for e in sent)
    # The other card's transition is a real transition and lands in the ledger, but it belongs to
    # that card's selector only: this subscription receives the two transitions of its own card.
    assert [e["data"]["card_id"] for e in sent] == [CARD, CARD, CARD]


def test_the_same_kernel_row_is_never_emitted_twice(board, tmp_path):
    store, key = key_for(tmp_path)
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.STATUS_CHANGED])
    event_id = kernel(board, CARD, "status", {"status": "ready"}, status="ready")
    for _ in range(3):  # a retried write, same kernel row
        KE.hermes_kanban_hook(
            board=BOARD,
            card_id=CARD,
            kind="status",
            event_id=event_id,
            payload={"status": "ready"},
            status="ready",
            previous_status="todo",
            inbox=box,
        )
    assert len(ledger(box)) == 1
    assert len(sent_events(box, store)) == 1


def test_comment_event_carries_the_id_and_never_the_body(board, tmp_path):
    store, key = key_for(tmp_path)
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.COMMENT_ADDED])
    comment_id = comment(board, CARD, "hermcp:developer", "SYNTHETIC secret-looking comment text")
    KE.hermes_kanban_hook(
        board=BOARD,
        card_id=CARD,
        kind="commented",
        event_id=comment_id,
        payload={"author": "hermcp:developer", "comment_id": comment_id},
        inbox=box,
    )
    payload = ledger(box)[0]
    assert payload["comment_id"] == str(comment_id)
    assert payload["author_id"] == "hermcp:developer"
    assert "SYNTHETIC" not in json.dumps(payload)


def test_a_comment_without_a_comment_id_is_not_emitted(board, tmp_path):
    store, key = key_for(tmp_path)
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.COMMENT_ADDED])
    KE.hermes_kanban_hook(board=BOARD, card_id=CARD, kind="commented", event_id=7, payload={"author": "x"}, inbox=box)
    assert ledger(box) == []


def test_the_hook_never_raises_into_the_card_write(board, tmp_path, monkeypatch):
    box = Inbox(tmp_path / "inbox.db")

    def boom(*args, **kwargs):
        raise RuntimeError("ledger unavailable")

    # The status path resolves the landing through ``_status_of`` before it appends anything, so that
    # is the seam a broken ledger shows up at; patching ``emit_status_change`` would never be reached.
    monkeypatch.setattr(KE, "_status_of", boom)
    KE.hermes_kanban_hook(
        board=BOARD, card_id=CARD, kind="status", event_id=1, payload={"status": "ready"}, status="ready", previous_status="todo", inbox=box
    )
    assert ledger(box) == []


# -- delivery: exact selector, authorization, revocation ----------------------------------------
def test_the_board_is_resolved_where_the_kernel_writes_it(board, tmp_path, home, monkeypatch):
    """The slice must read the board from the kernel's root, not the active profile's home.

    Boards are shared across profiles by design: ``kanban_home`` resolves ``HERMES_KANBAN_HOME`` when
    it is pinned, and only then the default Hermes root. Resolving through the profile home found no
    board whenever the two differed, so every delivery-time ownership check failed closed and nothing
    was delivered.
    """
    # The fixture pins the root: the slice follows the pin, exactly as the kernel does.
    assert KE.board_db_path(BOARD) == board
    # A pin elsewhere is followed too, and a pin with no board resolves to nothing rather than
    # falling back to the profile home (which would read a board the kernel never writes).
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    (pinned / "kanban.db").write_bytes(board.read_bytes())
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(pinned))
    assert KE.board_db_path(BOARD) == pinned / "kanban.db"
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "empty"))
    assert KE.board_db_path(BOARD) is None


def test_delivery_is_scoped_to_the_exact_card_and_rechecks_ownership(board, tmp_path):
    store, key = key_for(tmp_path, profiles=["developer"])
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.STATUS_CHANGED])
    seed(box, board, CARD, "todo")
    move(box, board, CARD, "status", {"status": "ready"}, "ready", "todo")
    sent = sent_events(box, store)
    assert len(sent) == 1
    assert sent[0]["name"] == KE.STATUS_CHANGED
    assert sent[0]["data"]["card_id"] == CARD and sent[0]["data"]["to_status"] == "ready"

    # The card moves to another profile: the current key may no longer see it -> cancelled.
    con = sqlite3.connect(board)
    con.execute("UPDATE tasks SET assignee = 'researcher' WHERE id = ?", (CARD,))
    con.commit()
    con.close()
    move(box, board, CARD, "blocked", {"kind": "needs_input"}, "blocked", "ready")
    assert [p["to_status"] for p in ledger(box)] == ["ready", "blocked"]  # the transition is real
    assert sent_events(box, store) == []
    with box._session() as db:
        assert [r[0] for r in db.execute("SELECT outcome FROM delivery_receipts ORDER BY rowid")] == ["delivered", "cancelled"]


def test_unsubscribed_card_is_not_delivered(board, tmp_path):
    store, key = key_for(tmp_path)
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.STATUS_CHANGED])
    move(box, board, CARD, "status", {"status": "ready"}, "ready", "todo")
    assert box.unsubscribe("sub_card", owner_key_id=key.id)
    assert sent_events(box, store) == []


def test_revoked_key_stops_delivery(board, tmp_path):
    store, key = key_for(tmp_path)
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.STATUS_CHANGED])
    store.revoke(key.id)
    move(box, board, CARD, "status", {"status": "ready"}, "ready", "todo")
    assert sent_events(box, store) == []


def challenge_ok(url, body, headers, **kwargs):
    """The subscribe challenge: echo it back so the callback verification passes."""
    payload = json.loads(body)
    return 200, json.dumps({"challenge": payload.get("challenge")}).encode()


def test_profile_restricted_key_cannot_subscribe_a_foreign_card(board, tmp_path):
    store, key = key_for(tmp_path, profiles=["developer"])
    box = Inbox(tmp_path / "inbox.db")
    principal = Principal(key.id, key.name, key.scopes)
    service = EventsService(box, store, post=challenge_ok)

    def params(card_id):
        return {
            "selector": {"kind": KE.KIND, "keys": {"board": BOARD, "card_id": card_id}},
            "eventTypes": [KE.STATUS_CHANGED],
            "delivery": {"mode": "webhook", "url": URL, "secret": SECRET},
        }

    assert service.subscribe(principal, params(CARD))["id"]
    with pytest.raises(PermissionError):
        service.subscribe(principal, params(OTHER_CARD))


def test_subscription_requires_the_card_to_exist(board, tmp_path):
    store, key = key_for(tmp_path)
    box = Inbox(tmp_path / "inbox.db")
    principal = Principal(key.id, key.name, key.scopes)
    service = EventsService(box, store, post=challenge_ok)
    params = {
        "selector": {"kind": KE.KIND, "keys": {"board": BOARD, "card_id": "t_missing"}},
        "eventTypes": [KE.STATUS_CHANGED],
        "delivery": {"mode": "webhook", "url": URL, "secret": SECRET},
    }
    with pytest.raises(PermissionError):
        service.subscribe(principal, params)


def test_comment_with_foreign_author_is_not_delivered(board, tmp_path, home):
    """A key that may not see the author's profile is refused the comment, not handed the author.

    The shared worker signs the envelope before the authorization check and has no payload-narrowing
    hook, so the slice refuses instead of delivering an author the key may not see.
    """
    store, key = key_at_process_store(home, profiles=["developer"])
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.COMMENT_ADDED])
    comment_id = comment(board, CARD, "hermcp:researcher", "text")
    KE.hermes_kanban_hook(
        board=BOARD,
        card_id=CARD,
        kind="commented",
        event_id=comment_id,
        payload={"author": "hermcp:researcher", "comment_id": comment_id},
        inbox=box,
    )
    # The ledger row is source data and keeps the author; the delivery is refused.
    assert ledger(box)[0]["author_id"] == "hermcp:researcher"
    assert sent_events(box, store) == []
    with box._session() as db:
        assert [r[0] for r in db.execute("SELECT outcome FROM delivery_receipts ORDER BY rowid")] == ["cancelled"]


def test_a_profile_restricted_key_receives_its_own_comment(board, tmp_path, home):
    """The MCP write tools stamp ``hermcp:<key name>``, not ``hermcp:<profile>``.

    A key bound to one profile must still be told about the comment it wrote itself. The producer
    resolves the author through the process key store; the delivery re-resolves it from the worker's
    own key record, which is the only store the shared worker hands over.
    """
    store, key = key_at_process_store(home, profiles=["developer"], name="dev-key")
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.COMMENT_ADDED])
    author = f"hermcp:{key.name}"  # exactly what tools/kanban.py:_author stamps
    assert KE.author_profile(author, store) == "developer"
    comment_id = comment(board, CARD, author, "text")
    # The real production path: the hook, no keystore kwarg — the producer resolves the author itself.
    KE.hermes_kanban_hook(
        board=BOARD,
        card_id=CARD,
        kind="commented",
        event_id=comment_id,
        payload={"author": author, "comment_id": comment_id},
        inbox=box,
    )
    assert ledger(box)[0]["author_id"] == author
    sent = sent_events(box, store)
    assert [e["data"]["comment_id"] for e in sent] == [str(comment_id)]
    assert sent[0]["data"]["author_id"] == author
    with box._session() as db:
        assert [r[0] for r in db.execute("SELECT outcome FROM delivery_receipts ORDER BY rowid")] == ["delivered"]


def test_a_multi_profile_key_receives_its_own_comment(board, tmp_path, home):
    """A key restricted to several profiles acts in the profile its author name carries."""
    store, key = key_at_process_store(home, profiles=["developer", "researcher"], name="devres-key")
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.COMMENT_ADDED])
    author = f"hermcp:{key.name}"
    assert KE.author_profile(author, store) == "developer"  # the first profile it may act in
    comment_id = comment(board, CARD, author, "text")
    KE.hermes_kanban_hook(
        board=BOARD,
        card_id=CARD,
        kind="commented",
        event_id=comment_id,
        payload={"author": author, "comment_id": comment_id},
        inbox=box,
    )
    sent = sent_events(box, store)
    assert [e["data"]["comment_id"] for e in sent] == [str(comment_id)]
    assert sent[0]["data"]["author_id"] == author


def test_an_author_that_names_no_profile_is_left_out_of_the_payload(board, tmp_path):
    """``hermes``/``default`` authors name no profile; no key is told who wrote the comment."""
    store, key = key_for(tmp_path)
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.COMMENT_ADDED])
    comment_id = comment(board, CARD, "hermes", "text")
    KE.hermes_kanban_hook(
        board=BOARD,
        card_id=CARD,
        kind="commented",
        event_id=comment_id,
        payload={"author": "hermes", "comment_id": comment_id},
        inbox=box,
    )
    payload = ledger(box)[0]
    assert "author_id" not in payload
    assert len(sent_events(box, store)) == 1


def test_the_hook_reads_the_prior_status_when_the_kernel_row_does_not_carry_it(board, tmp_path):
    """A dashboard-style move: the kernel's ``status`` row names only the landed status.

    The hook must still emit a real transition, with the prior status read from the board database.
    """
    store, key = key_for(tmp_path)
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.STATUS_CHANGED])
    # The card's history: it was created in todo, then a dashboard drag landed it in running. The
    # drag's own row carries only ``{"status": "running", "requested_status": "running"}`` — no prior.
    kernel(board, CARD, "created", {"status": "todo"}, status="todo")
    event_id = kernel(board, CARD, "status", {"status": "running", "requested_status": "running"}, status="running")
    KE.hermes_kanban_hook(board=BOARD, card_id=CARD, kind="status", event_id=event_id, payload={"status": "running"}, inbox=box)
    sent = sent_events(box, store)
    assert [(e["data"]["from_status"], e["data"]["to_status"]) for e in sent] == [("todo", "running")]


def test_a_card_with_no_earlier_history_reports_no_transition(board, tmp_path):
    """A card whose first row is not its ``created`` row has no prior status to name: nothing is sent.

    (The ``created`` row itself is different: it is the card's first row and the card held
    ``BEFORE_FIRST`` before it, so that one landing is reported — see the entry-point test.)
    """
    store, key = key_for(tmp_path)
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.STATUS_CHANGED])
    # A card whose history starts mid-flight (imported board, pruned rows): no landing to name.
    event_id = kernel(board, CARD, "heartbeat", None, status="running")
    KE.hermes_kanban_hook(board=BOARD, card_id=CARD, kind="heartbeat", event_id=event_id, payload=None, inbox=box)
    assert ledger(box) == []
    assert sent_events(box, store) == []


# -- the production path: the kernel's own rows, the hook's real signature -----------------------
def kernel_row(db, card_id, kind, payload=None, status=None):
    """One kernel write exactly as ``hermes_cli.kanban_db`` does it: row, then landed status."""
    return kernel(db, card_id, kind, payload, status=status)


def observe(box, board, card_id, event_id, kind, payload):
    """Drive the hook the way the shared call site does: no ``status``, no ``previous_status``."""
    KE.hermes_kanban_hook(board=board, card_id=card_id, kind=kind, event_id=event_id, payload=payload, inbox=box)


def test_the_kernel_payloads_alone_produce_one_event_per_real_mutation(board, tmp_path):
    """Every mutation the card exists for emits exactly one event, with the right ``from_status``.

    The payloads are the kernel's own (``created`` names the landed status, ``claimed`` names only
    the lock and the run, ``commented`` names the author and the body length, ``completed`` names
    neither), and the hook is called with its real signature — no ``status``, no ``previous_status``.
    """
    store, key = key_for(tmp_path)
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.STATUS_CHANGED, KE.COMMENT_ADDED])

    # create_task: lands in ready, the row names it.
    created = kernel_row(board, CARD, "created", {"assignee": "developer", "status": "ready"}, status="ready")
    observe(box, BOARD, CARD, created, "created", {"assignee": "developer", "status": "ready"})
    # claim_task: ready -> running; the payload carries no status at all.
    claimed = kernel_row(board, CARD, "claimed", {"lock": "hermes:1", "expires": 1, "run_id": 1}, status="running")
    observe(box, BOARD, CARD, claimed, "claimed", {"lock": "hermes:1", "expires": 1, "run_id": 1})
    # add_comment: the row carries the author and the length, never the comment id.
    comment_id = comment(board, CARD, "hermcp:developer", "SYNTHETIC body")
    with sqlite3.connect(board) as con:
        commented = con.execute("SELECT id FROM task_events WHERE kind='commented'").fetchone()[0]
    observe(box, BOARD, CARD, commented, "commented", {"author": "hermcp:developer", "len": 14})
    # complete_task: running -> done.
    completed = kernel_row(board, CARD, "completed", {"result_len": 3, "summary": "ok"}, status="done")
    observe(box, BOARD, CARD, completed, "completed", {"result_len": 3, "summary": "ok"})

    sent = sent_events(box, store)
    assert [(e["name"], e["data"].get("from_status"), e["data"].get("to_status")) for e in sent] == [
        # The ``created`` row is the card's first row: the card held ``triage`` before it.
        (KE.STATUS_CHANGED, "triage", "ready"),
        (KE.STATUS_CHANGED, "ready", "running"),
        (KE.COMMENT_ADDED, None, None),
        # The ``claimed`` row names no status, but it still *landed* the card in ``running``: the
        # history replay keeps that landing, so the completion comes from ``running``, not ``ready``.
        (KE.STATUS_CHANGED, "running", "done"),
    ]
    assert sent[2]["data"]["comment_id"] == str(comment_id)
    assert "SYNTHETIC" not in json.dumps(sent[2]["data"])


def test_a_transition_after_a_claim_reports_the_claimed_status_as_its_prior(board, tmp_path):
    """F14: ``ready -> running -> done`` must report ``running -> done``, not ``ready -> done``.

    The kernel's ``claimed`` row carries ``{"lock", "expires", "run_id"}`` and no status field, so a
    scan for a status field skips the real prior state. The history replay must keep the landing the
    claim itself made.
    """
    store, key = key_for(tmp_path)
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.STATUS_CHANGED])
    created = kernel_row(board, CARD, "created", {"assignee": "developer", "status": "ready"}, status="ready")
    observe(box, BOARD, CARD, created, "created", {"assignee": "developer", "status": "ready"})
    claimed = kernel_row(board, CARD, "claimed", {"lock": "hermes:1", "expires": 1, "run_id": 1}, status="running")
    observe(box, BOARD, CARD, claimed, "claimed", {"lock": "hermes:1", "expires": 1, "run_id": 1})
    completed = kernel_row(board, CARD, "completed", {"result_len": 3, "summary": "ok"}, status="done")
    observe(box, BOARD, CARD, completed, "completed", {"result_len": 3, "summary": "ok"})
    assert [(e["data"]["from_status"], e["data"]["to_status"]) for e in sent_events(box, store)] == [
        ("triage", "ready"),
        ("ready", "running"),
        ("running", "done"),
    ]


@pytest.mark.parametrize(
    "kind,payload,prior,landed",
    [
        # block_task: running -> blocked; the payload names reason/kind/recurrences/source_status.
        ("blocked", {"reason": "needs a human", "kind": "needs_input", "recurrences": 1, "source_status": "running"}, "running", "blocked"),
        # unblock_task: the kernel writes ``None`` when it lands in ready.
        ("unblocked", None, "blocked", "ready"),
        # reopen_review_task: also ``None`` when it lands in ready.
        ("review_reopened", None, "review", "ready"),
    ],
)
def test_block_unblock_and_review_reopen_emit_a_real_transition(board, tmp_path, kind, payload, prior, landed):
    """F15: these three kinds name no status in their payload, so they must land from the kind.

    Driven with the real hook signature — no ``status``, no ``previous_status`` — which is what the
    shared call site supplies.
    """
    store, key = key_for(tmp_path)
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.STATUS_CHANGED])
    # The card's history puts it in ``prior`` before the row under test.
    kernel_row(board, CARD, "created", {"assignee": "developer", "status": prior}, status=prior)
    event_id = kernel_row(board, CARD, kind, payload, status=landed)
    observe(box, BOARD, CARD, event_id, kind, payload)
    assert [(e["data"]["from_status"], e["data"]["to_status"]) for e in sent_events(box, store)] == [(prior, landed)]


def test_status_of_gives_the_three_kinds_a_real_landing():
    """The kind map must not defer to a payload status these payloads never carry."""
    assert KE.status_of_event("blocked", {"reason": "x", "kind": "needs_input"}) == "blocked"
    assert KE.status_of_event("unblocked", None) == "ready"
    assert KE.status_of_event("review_reopened", None) == "ready"
    # A payload that does name a different landing wins for the kinds that may resume elsewhere.
    assert KE.status_of_event("unblocked", {"status": "review", "resume_status": "review"}) == "review"
    assert KE.status_of_event("review_reopened", {"status": "todo"}) == "todo"
    # ``changes_requested`` has no default landing: ``request_changes`` names the new status.
    assert KE.status_of_event("changes_requested", {"reason": "x", "status": "running"}) == "running"
    assert KE.status_of_event("changes_requested", {"reason": "x", "status": "ready"}) == "ready"
    assert KE.status_of_event("changes_requested", {"reason": "x"}) is None


def test_a_changes_requested_row_delivers_the_rework_signal(board, tmp_path):
    """F20: ``request_changes`` closes the reviewer's run and names the status it lands in.

    The landing is ``running`` when a parent is still open and ``ready`` otherwise
    (``_landing_status_after_parents``). This is the rework signal Dot subscribes to, and it must
    reach the ledger through the real hook signature — no ``status``, no ``previous_status``. A
    landing that equals the prior status is not a move and is correctly suppressed, so the case
    worth asserting is the one the kernel actually produces for a card without open parents.
    """
    store, key = key_for(tmp_path)
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.STATUS_CHANGED])
    kernel_row(board, CARD, "created", {"assignee": "developer", "status": "ready"}, status="ready")
    kernel_row(board, CARD, "claimed", {"lock": "l", "expires": 1, "run_id": 2}, status="running")
    kernel_row(board, CARD, "review_requested", None, status="review")
    kernel_row(board, CARD, "claimed", {"lock": "r", "expires": 1, "run_id": 3, "source_status": "review"},
               status="running")
    changes = kernel_row(
        board, CARD, "changes_requested",
        {"reason": "fix it", "implementer": "developer", "reviewer": "qa-reviewer", "status": "ready"},
        status="ready",
    )
    KE.hermes_kanban_hook(board=BOARD, card_id=CARD, kind="changes_requested", event_id=changes,
                          payload={"reason": "fix it", "status": "ready"}, inbox=box)
    sent = sent_events(box, store)
    assert [(e["data"]["from_status"], e["data"]["to_status"]) for e in sent] == [("running", "ready")]
    assert "fix it" not in json.dumps(sent[0]["data"])  # the reason text is never carried


def test_a_created_card_landing_in_todo_or_triage_is_not_reported_as_ready(board, tmp_path):
    """``created`` lands wherever the kernel put it; the slice must not assume ``triage``."""
    store, key = key_for(tmp_path)
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": OTHER_CARD}, [KE.STATUS_CHANGED])
    created = kernel_row(board, OTHER_CARD, "created", {"status": "todo"}, status="todo")
    observe(box, BOARD, OTHER_CARD, created, "created", {"status": "todo"})
    # The first landing is reported as coming from BEFORE_FIRST — never from ``ready``.
    assert [(e["from_status"], e["to_status"]) for e in ledger(box)] == [("triage", "todo")]
    assert KE.status_of_event("created", {"status": "todo"}) == "todo"
    assert KE.status_of_event("created", {"status": "triage"}) == "triage"
    assert KE.status_of_event("claimed", {"lock": "x"}) == "running"
    assert KE.status_of_event("heartbeat", None) is None


def test_the_catalog_does_not_advertise_the_filter_for_comment_events():
    """The filtered variant is refused for a comment subscription, so it is not offered for one."""
    entries = {e["name"]: e for e in mcp_events.catalog()["events"]}
    assert entries[KE.STATUS_CHANGED]["selectorKinds"] == [KE.KIND, KE.KIND + ":" + KE.FILTER]
    assert entries[KE.COMMENT_ADDED]["selectorKinds"] == [KE.KIND]


def test_an_unknown_author_name_is_not_turned_into_a_profile():
    """``hermcp:<key name>`` with no key record and no profile home resolves to nothing."""
    assert KE.author_profile("hermcp:probe-key") is None
    assert KE.author_profile("hermcp:developer") in (None, "developer")


def test_typed_events_stay_out_of_the_normal_inbox(board, tmp_path):
    store, key = key_for(tmp_path)
    box = Inbox(tmp_path / "inbox.db")
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.STATUS_CHANGED, KE.COMMENT_ADDED])
    seed(box, board, CARD, "todo")
    move(box, board, CARD, "status", {"status": "ready"}, "ready", "todo")
    comment_id = comment(board, CARD, "hermcp:developer", "text")
    KE.hermes_kanban_hook(
        board=BOARD,
        card_id=CARD,
        kind="commented",
        event_id=comment_id,
        payload={"author": "hermcp:developer", "comment_id": comment_id},
        inbox=box,
    )
    assert len(ledger(box)) == 2
    assert box.poll(include_older=True)["events"] == []


# -- the production entry point ------------------------------------------------------------------
def test_the_ingestion_entry_point_delivers_one_event_per_mutation_class(board, home, tmp_path, monkeypatch):
    """F18: through ``kanban_events_hook.ingest`` — the real entry point — every mutation class delivers.

    Every other test in this file calls the producer directly. This one starts at the adapter the
    Run Watcher tick invokes: it reads the board's ``task_events`` rows itself, derives the status
    facts and hands each row to the producer. A divergence between the adapter's own status table and
    the slice's (a ``created`` row reported as ``triage``, a claim with no landing at all) is invisible
    to a direct producer call and fatal in production, so the assertion is on delivered receipts.
    """
    from hermcp import kanban_events_hook as hook
    from hermcp.adapters.inbox_store import get_inbox
    from hermcp.settings import load_settings

    store, key = key_for(tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    # The adapter calls the producer WITHOUT an inbox (as the Run Watcher tick does), so the producer
    # resolves the process inbox from settings. Asserting against a different Inbox object would read
    # an empty ledger while events land correctly in the real one — the exact trap that made this
    # entry point look broken. Use the process inbox, which is what production writes to.
    box = get_inbox(load_settings())
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.STATUS_CHANGED, KE.COMMENT_ADDED])

    def tick():
        assert hook.ingest(box) >= 1
        return sent_events(box, store)

    # create_task: the card's first row, landing in ready.
    kernel_row(board, CARD, "created", {"assignee": "developer", "status": "ready"}, status="ready")
    sent = tick()
    assert [(e["name"], e["data"]["from_status"], e["data"]["to_status"]) for e in sent] == [
        (KE.STATUS_CHANGED, "triage", "ready"),
    ]

    # claim_task: ready -> running, the row names only the lock and the run.
    kernel_row(board, CARD, "claimed", {"lock": "hermes:1", "expires": 1, "run_id": 1}, status="running")
    sent = tick()
    assert [(e["name"], e["data"]["from_status"], e["data"]["to_status"]) for e in sent] == [
        (KE.STATUS_CHANGED, "ready", "running"),
    ]

    # add_comment: an id, never the body.
    comment_id = comment(board, CARD, "hermcp:developer", "SYNTHETIC body")
    sent = tick()
    assert [(e["name"], e["data"].get("comment_id")) for e in sent] == [(KE.COMMENT_ADDED, str(comment_id))]
    assert "SYNTHETIC" not in json.dumps(sent[0]["data"])

    # complete_task: running -> done.
    kernel_row(board, CARD, "completed", {"result_len": 3, "summary": "ok"}, status="done")
    sent = tick()
    assert [(e["name"], e["data"]["from_status"], e["data"]["to_status"]) for e in sent] == [
        (KE.STATUS_CHANGED, "running", "done"),
    ]


@pytest.mark.parametrize(
    "kind,payload,prior,landed",
    [
        ("blocked", {"reason": "x", "kind": "needs_input", "recurrences": 1, "source_status": "running"}, "running", "blocked"),
        ("unblocked", None, "blocked", "ready"),
        ("review_reopened", None, "review", "ready"),
    ],
)
def test_the_ingestion_entry_point_delivers_block_unblock_and_reopen(board, home, tmp_path, monkeypatch, kind, payload, prior, landed):
    """F18: the three kinds that used to be silent must deliver through the real entry point too.

    Asserting on the ledger the adapter itself writes to — not on a producer call — so a status fact
    the adapter gets wrong shows up as a missing delivery instead of a passing unit test.
    """
    from hermcp import kanban_events_hook as hook
    from hermcp.adapters.inbox_store import get_inbox
    from hermcp.settings import load_settings

    store, key = key_for(tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    box = get_inbox(load_settings())
    subscribe(box, key, {"board": BOARD, "card_id": CARD}, [KE.STATUS_CHANGED])
    kernel_row(board, CARD, "created", {"assignee": "developer", "status": prior}, status=prior)
    assert hook.ingest(box) >= 1
    sent_events(box, store)  # drain the create's own delivery
    kernel_row(board, CARD, kind, payload, status=landed)
    assert hook.ingest(box) >= 1
    sent = sent_events(box, store)
    assert [(e["data"]["from_status"], e["data"]["to_status"]) for e in sent] == [(prior, landed)]
