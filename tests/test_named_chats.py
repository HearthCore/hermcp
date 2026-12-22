"""Named chats (#146): discovery, and chat_send targeting one exact native chat.

The premise is Hermes' own: a named chat is a conversation whose TITLE is its identity, resolved by
the store's exact-title lookup (``get_by_title`` / ``resolve_by_title``). These tests build that
state through the installed storage interface in an isolated HERMES_HOME — never against a live
profile — and then drive the tools through the real MCP surface.

What is pinned here:
  * discovery is read-only and reports stable ids, profile, label and lifecycle, no content;
  * chat_send named_chat resolves to the named chat's id and sends into THAT session;
  * new-session and explicit session_id behaviour is unchanged, and the selectors conflict loudly;
  * a renamed, reset-away, archived or foreign chat fails closed before anything is sent;
  * no cross-chat write: a turn for one named chat never lands in another.
"""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from starlette.testclient import TestClient

from hermcp.app import create_app
from hermcp.scopes import Scopes
from hermcp.settings import load_settings

ME = os.getpid()


class GW(BaseHTTPRequestHandler):
    """The api_server contract chat_send uses: POST /v1/runs, GET /v1/runs/{id}."""
    runs: dict = {}
    posts: list = []

    def _send(self, code, obj):
        data = json.dumps(obj).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        GW.posts.append(body)
        rid = f"run_{len(GW.runs) + 1}"
        GW.runs[rid] = {"object": "hermes.run", "run_id": rid, "status": "queued",
                        "session_id": body.get("session_id") or rid}
        return self._send(202, {"run_id": rid, "status": "queued", "replayed": False})

    def do_GET(self):
        rid = self.path.rsplit("/", 1)[-1]
        st = GW.runs.get(rid)
        return self._send(200, st) if st else self._send(404, {"error": "unknown"})

    def log_message(self, *a):
        pass


@pytest.fixture()
def gw():
    GW.runs, GW.posts = {}, []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), GW)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def _store(home, profile):
    """The installed storage interface for *profile* (write handle), inside its profile scope.

    Imported through hermcp's own adapter, which puts the Hermes checkout on ``sys.path`` exactly
    as the tool does at runtime — the test drives the same interface, not a copy of it.
    """
    from hermcp.adapters.common import ensure_hermes_importable
    ensure_hermes_importable()
    from persistence_assembly import open_persistence, profile_scope
    base = home if profile == "default" else home / "profiles" / profile
    return open_persistence(profile_scope(home=base))


def _mk(home, profile, session_id, title, *, hidden=False):
    with _store(home, profile) as store:
        store.sessions.create_exclusive(session_id, source="local")
        assert store.sessions.set_title(session_id, title)
        if hidden:
            store.sessions.set_hidden(session_id, True)
    return session_id


@pytest.fixture()
def rig(home, gw):
    (home / "profiles" / "researcher").mkdir(parents=True, exist_ok=True)
    (home / "gateway_state.json").write_text(json.dumps(
        {"pid": ME, "start_time": 1, "gateway_state": "running", "platforms": {},
         "served_profiles": ["default", "researcher"]}))
    app = create_app(load_settings({"HERMES_HOME": str(home), "HERMCP_ALLOWED_HOSTS": "testserver,127.0.0.1"}))
    app.settings.hermes_api_url = f"http://127.0.0.1:{gw.server_port}"
    c = TestClient(app.app)

    class R:
        pass
    r = R()
    r.app, r.home, r.client = app, home, c
    counter = [0]

    def tok(name=None, **sc):
        counter[0] += 1
        return app.keystore.create(name or f"key{counter[0]}",
                                   Scopes(**{"access": "write", "toolsets": ["chat", "inbox"], **sc}))[1]

    def call(token, tool, /, **args):
        resp = c.post("/mcp", headers={"Authorization": f"Bearer {token}"},
                      json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": tool, "arguments": args}})
        res = resp.json()["result"]
        body = json.loads(res["content"][0]["text"])
        return (not res["isError"]), body.get("result", body.get("error"))

    r.tok, r.call = tok, call
    return r


# ---- discovery ----------------------------------------------------------------------------------
def test_discovery_lists_the_named_chats_read_only(rig):
    _mk(rig.home, "default", "local-aaaaaaaaaaaaaaaa", "Bot Chat", hidden=True)
    _mk(rig.home, "default", "local-bbbbbbbbbbbbbbbb", "Release Notes")
    t = rig.tok()
    ok, r = rig.call(t, "chat_named_chats")
    assert ok and r["profile"] == "default"
    labels = [c["label"] for c in r["named_chats"]]
    assert labels[0] == "Bot Chat" and "Release Notes" in labels          # canonical first
    bot = r["named_chats"][0]
    assert bot["session_id"] == "local-aaaaaaaaaaaaaaaa" and bot["hidden"] is True
    assert bot["archived"] is False and bot["profile"] == "default"
    assert set(bot) >= {"session_id", "profile", "label", "hidden", "archived", "ended"}
    assert "message" not in json.dumps(r).lower() or "message_count" in json.dumps(r)
    assert GW.posts == []                                                # read-only: nothing sent


def test_discovery_is_per_profile_and_never_crosses(rig):
    _mk(rig.home, "default", "local-aaaaaaaaaaaaaaaa", "Bot Chat", hidden=True)
    _mk(rig.home, "researcher", "local-cccccccccccccccc", "Bot Chat", hidden=True)
    _mk(rig.home, "researcher", "local-dddddddddddddddd", "Field Notes")
    ok, r = rig.call(rig.tok(), "chat_named_chats")
    assert [c["session_id"] for c in r["named_chats"]] == ["local-aaaaaaaaaaaaaaaa"]
    ok, r = rig.call(rig.tok(), "chat_named_chats", profile="researcher")
    assert {c["session_id"] for c in r["named_chats"]} == {"local-cccccccccccccccc", "local-dddddddddddddddd"}


def test_discovery_without_any_named_chat_is_empty_not_an_error(rig):
    ok, r = rig.call(rig.tok(), "chat_named_chats")
    assert ok and r["count"] == 0 and r["named_chats"] == []


# ---- chat_send named_chat: same chat reuse ------------------------------------------------------
def test_named_chat_sends_into_that_exact_session(rig):
    _mk(rig.home, "default", "local-aaaaaaaaaaaaaaaa", "Bot Chat", hidden=True)
    t = rig.tok()
    ok, r = rig.call(t, "chat_send", message="hello", named_chat="Bot Chat")
    assert ok and r["session_id"] == "local-aaaaaaaaaaaaaaaa"
    assert GW.posts == [{"input": "hello", "session_id": "local-aaaaaaaaaaaaaaaa"}]
    # the same chat again: same session, a second turn, never a new session
    ok, r2 = rig.call(t, "chat_send", message="again", named_chat="Bot Chat")
    assert ok and r2["session_id"] == "local-aaaaaaaaaaaaaaaa" and len(GW.posts) == 2
    assert GW.posts[1]["session_id"] == "local-aaaaaaaaaaaaaaaa"


def test_named_chat_resolves_the_canonical_chat_exactly_not_its_numbered_sibling(rig):
    _mk(rig.home, "default", "local-aaaaaaaaaaaaaaaa", "Bot Chat", hidden=True)
    _mk(rig.home, "default", "local-bbbbbbbbbbbbbbbb", "Bot Chat #2")
    ok, r = rig.call(rig.tok(), "chat_send", message="x", named_chat="Bot Chat")
    assert ok and r["session_id"] == "local-aaaaaaaaaaaaaaaa"


def test_named_chat_keeps_attribution_mode_and_request_key(rig):
    _mk(rig.home, "default", "local-aaaaaaaaaaaaaaaa", "Bot Chat", hidden=True)
    t = rig.tok()
    ok, card = rig.call(t, "session_card_set", purpose="dot")
    assert ok, card
    handle = card["card"]["client_session"]
    ok, r = rig.call(t, "chat_send", message="x", named_chat="Bot Chat", client_session=handle,
                     request_key="req-named-0001")
    assert ok, r
    assert r["session_id"] == "local-aaaaaaaaaaaaaaaa"
    assert r["client_session"] == handle and r["request_key"] == "req-named-0001"
    assert r["watch"]["registered"] is True


# ---- compatibility: new session and explicit session_id ----------------------------------------
def test_new_session_behaviour_is_unchanged(rig):
    ok, r = rig.call(rig.tok(), "chat_send", message="fresh")
    assert ok and r["session_id"] == "run_1" and GW.posts == [{"input": "fresh"}]


def test_explicit_session_id_continuation_is_unchanged(rig):
    _mk(rig.home, "default", "local-aaaaaaaaaaaaaaaa", "Bot Chat", hidden=True)
    ok, r = rig.call(rig.tok(), "chat_send", message="x", session_id="local-aaaaaaaaaaaaaaaa")
    assert ok and r["session_id"] == "local-aaaaaaaaaaaaaaaa"
    assert GW.posts == [{"input": "x", "session_id": "local-aaaaaaaaaaaaaaaa"}]


def test_named_chat_and_session_id_conflict_before_anything_is_sent(rig):
    _mk(rig.home, "default", "local-aaaaaaaaaaaaaaaa", "Bot Chat", hidden=True)
    ok, e = rig.call(rig.tok(), "chat_send", message="x", named_chat="Bot Chat", session_id="local-aaaaaaaaaaaaaaaa")
    assert not ok and e["code"] == "invalid_arguments" and GW.posts == []


# ---- fail closed --------------------------------------------------------------------------------
def test_unknown_named_chat_is_refused_and_nothing_is_sent(rig):
    ok, e = rig.call(rig.tok(), "chat_send", message="x", named_chat="Does Not Exist")
    assert not ok and e["code"] == "named_chat_not_found" and GW.posts == []


def test_renamed_named_chat_no_longer_resolves(rig):
    """Hermes locks a rename of the canonical "Bot Chat"; any other named chat can be renamed."""
    _mk(rig.home, "default", "local-bbbbbbbbbbbbbbbb", "Release Notes")
    with _store(rig.home, "default") as store:
        store.sessions.set_title("local-bbbbbbbbbbbbbbbb", "Something Else")
    ok, e = rig.call(rig.tok(), "chat_send", message="x", named_chat="Release Notes")
    assert not ok and e["code"] == "named_chat_not_found" and GW.posts == []
    ok, r = rig.call(rig.tok(), "chat_send", message="x", named_chat="Something Else")
    assert ok and r["session_id"] == "local-bbbbbbbbbbbbbbbb"


def test_canonical_bot_chat_cannot_be_renamed_natively(rig):
    """Evidence for the lifecycle: the canonical chat's title IS its identity (CanonicalTitleLocked)."""
    from persistence.conversation.sessions import CanonicalTitleLocked
    _mk(rig.home, "default", "local-aaaaaaaaaaaaaaaa", "Bot Chat", hidden=True)
    with _store(rig.home, "default") as store:
        with pytest.raises(CanonicalTitleLocked):
            store.sessions.set_title("local-aaaaaaaaaaaaaaaa", "Something Else")
    ok, r = rig.call(rig.tok(), "chat_send", message="x", named_chat="Bot Chat")
    assert ok and r["session_id"] == "local-aaaaaaaaaaaaaaaa"


def test_reset_away_named_chat_does_not_fall_back_to_a_numbered_row(rig):
    """A reset lineage shows as its untitled tip: the old title must not resolve to a '#N' sibling."""
    _mk(rig.home, "default", "local-bbbbbbbbbbbbbbbb", "Release Notes")
    _mk(rig.home, "default", "local-cccccccccccccccc", "Release Notes #2")
    with _store(rig.home, "default") as store:
        store.sessions.set_title("local-bbbbbbbbbbbbbbbb", None)
    ok, e = rig.call(rig.tok(), "chat_send", message="x", named_chat="Release Notes")
    assert not ok and e["code"] == "named_chat_not_found" and GW.posts == []


def test_archived_named_chat_is_refused(rig):
    _mk(rig.home, "default", "local-aaaaaaaaaaaaaaaa", "Bot Chat", hidden=True)
    with _store(rig.home, "default") as store:
        store.sessions.set_archived("local-aaaaaaaaaaaaaaaa", True)
    ok, e = rig.call(rig.tok(), "chat_send", message="x", named_chat="Bot Chat")
    assert not ok and e["code"] == "named_chat_not_found" and GW.posts == []


def test_named_chat_of_another_profile_is_not_reachable(rig):
    _mk(rig.home, "researcher", "local-cccccccccccccccc", "Bot Chat", hidden=True)
    ok, e = rig.call(rig.tok(), "chat_send", message="x", named_chat="Bot Chat")   # default profile
    assert not ok and e["code"] == "named_chat_not_found" and GW.posts == []


def test_blank_named_chat_is_refused(rig):
    ok, e = rig.call(rig.tok(), "chat_send", message="x", named_chat="   ")
    assert not ok and e["code"] == "invalid_arguments" and GW.posts == []


# ---- no cross-chat write ------------------------------------------------------------------------
def test_turns_never_land_in_another_named_chat(rig):
    _mk(rig.home, "default", "local-aaaaaaaaaaaaaaaa", "Bot Chat", hidden=True)
    _mk(rig.home, "default", "local-bbbbbbbbbbbbbbbb", "Release Notes")
    t = rig.tok()
    assert rig.call(t, "chat_send", message="to bot", named_chat="Bot Chat")[1]["session_id"] == "local-aaaaaaaaaaaaaaaa"
    assert rig.call(t, "chat_send", message="to notes", named_chat="Release Notes")[1]["session_id"] == "local-bbbbbbbbbbbbbbbb"
    assert [p.get("session_id") for p in GW.posts] == ["local-aaaaaaaaaaaaaaaa", "local-bbbbbbbbbbbbbbbb"]


def test_named_chat_reaches_an_unserved_profile_only_through_discovery(rig):
    """Discovery is a store read (works for any profile); sending still needs the profile served."""
    _mk(rig.home, "default", "local-aaaaaaaaaaaaaaaa", "Bot Chat", hidden=True)
    (rig.home / "profiles" / "quiet").mkdir(parents=True, exist_ok=True)
    _mk(rig.home, "quiet", "local-eeeeeeeeeeeeeeee", "Bot Chat", hidden=True)
    t = rig.tok()
    ok, r = rig.call(t, "chat_named_chats", profile="quiet")
    assert ok and r["named_chats"][0]["session_id"] == "local-eeeeeeeeeeeeeeee"
    ok, e = rig.call(t, "chat_send", message="x", profile="quiet", named_chat="Bot Chat")
    assert not ok and e["code"] == "profile_not_active" and GW.posts == []


# ---- the named chat is a LOGICAL target: its bound session can change under a running server ----
def test_rebind_a_to_b_is_followed_by_the_next_dispatch(rig):
    """A → B while hermcp keeps running: the next dispatch resolves B, never the stale A."""
    _mk(rig.home, "default", "local-aaaaaaaaaaaaaaaa", "Bot Chat", hidden=True)
    t = rig.tok()
    ok, first = rig.call(t, "chat_send", message="turn-1", named_chat="Bot Chat")
    assert ok and first["session_id"] == "local-aaaaaaaaaaaaaaaa"
    # the native chat is re-minted: A is retired (deliberate archive releases the name), B takes it
    with _store(rig.home, "default") as store:
        store.sessions.set_archived("local-aaaaaaaaaaaaaaaa", True)
    _mk(rig.home, "default", "local-bbbbbbbbbbbbbbbb", "Bot Chat", hidden=True)
    ok, second = rig.call(t, "chat_send", message="turn-2", named_chat="Bot Chat")
    assert ok and second["session_id"] == "local-bbbbbbbbbbbbbbbb"
    assert [p.get("session_id") for p in GW.posts] == ["local-aaaaaaaaaaaaaaaa", "local-bbbbbbbbbbbbbbbb"]
    # discovery agrees with what the dispatch used
    ok, listing = rig.call(t, "chat_named_chats")
    assert [c["session_id"] for c in listing["named_chats"]] == ["local-bbbbbbbbbbbbbbbb"]


def test_stale_session_id_of_a_retired_chat_is_not_silently_retargeted(rig):
    """An exact session_id keeps meaning that exact session: a retired A is never swapped for B."""
    _mk(rig.home, "default", "local-aaaaaaaaaaaaaaaa", "Bot Chat", hidden=True)
    with _store(rig.home, "default") as store:
        store.sessions.set_archived("local-aaaaaaaaaaaaaaaa", True)
    _mk(rig.home, "default", "local-bbbbbbbbbbbbbbbb", "Bot Chat", hidden=True)
    ok, r = rig.call(rig.tok(), "chat_send", message="x", session_id="local-aaaaaaaaaaaaaaaa")
    assert ok and r["session_id"] == "local-aaaaaaaaaaaaaaaa"          # the caller's own exact target
    assert GW.posts == [{"input": "x", "session_id": "local-aaaaaaaaaaaaaaaa"}]


def test_rebind_is_resolved_fresh_on_every_dispatch_not_at_startup(rig):
    """No static map: a chat that appears after the server started is targetable at once."""
    t = rig.tok()
    ok, e = rig.call(t, "chat_send", message="early", named_chat="Bot Chat")
    assert not ok and e["code"] == "named_chat_not_found"
    _mk(rig.home, "default", "local-aaaaaaaaaaaaaaaa", "Bot Chat", hidden=True)
    ok, r = rig.call(t, "chat_send", message="late", named_chat="Bot Chat")
    assert ok and r["session_id"] == "local-aaaaaaaaaaaaaaaa"
    assert len(GW.posts) == 1                                          # the refused call sent nothing
