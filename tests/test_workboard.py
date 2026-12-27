"""The Workboard: what a client is told, and that the view never shows more than the key's tools do."""
from __future__ import annotations

import json

from hermcp import workboard_card
from hermcp.adapters.inbox_store import get_inbox

from test_approval_requests import make  # noqa: F401 - fixture
from test_named_chats import _mk, _store, gw, rig  # noqa: F401 - real Hermes session stores


def rpc(app, token, method, params=None):
    r = app.client().post("/mcp", headers={"authorization": f"Bearer {token}",
                                           "accept": "application/json, text/event-stream"},
                          json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    return r.json()


def board(app, token):
    out = app.mcp(token, "workboard", {})
    assert out["ok"], out
    return out["result"]


def test_the_tool_names_its_view_and_both_sidebar_entrypoints(make):  # noqa: F811
    app = make()
    _, token = app.key(access="read")
    tool = {t["name"]: t for t in rpc(app, token, "tools/list")["result"]["tools"]}["workboard"]
    assert tool["_meta"]["ui"] == {"resourceUri": workboard_card.URI}        # visible to the model, as Claude requires
    assert [e["type"] for e in tool["_meta"]["openai/ui"]["entrypoints"]] == ["global", "thread"]
    assert not tool["inputSchema"].get("required")                           # an entry point calls it with {}
    assert tool["annotations"]["readOnlyHint"] is True

    listed = [r["uri"] for r in rpc(app, token, "resources/list")["result"]["resources"]]
    assert workboard_card.URI in listed
    (content,) = rpc(app, token, "resources/read", {"uri": workboard_card.URI})["result"]["contents"]
    assert content["_meta"]["ui"]["preferredDisplayMode"] == "fullscreen"


def test_the_view_loads_nothing_writes_text_only_and_reads_one_tool():
    html = workboard_card.HTML_PATH.read_text(encoding="utf-8")
    for needle in ("http://", "https://", "innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                   "eval(", "@import", "url(", "setInterval"):
        assert needle not in html, needle
    assert html.count('"tools/call"') == 1 and 'name: "workboard"' in html


def test_a_section_needs_the_tool_behind_it(make):  # noqa: F811
    app = make()
    _, token = app.key(access="read", toolsets=["status"])
    out = board(app, token)
    assert set(out["hidden"]) == {"bot_chats", "sessions", "kanban", "workstreams"}
    assert not {"bot_chats", "sessions", "kanban"} & set(out) and out["workstreams"] == []

    _, denied = app.key("denied", access="read", deny_tools=["kanban_list"])
    out = board(app, denied)
    assert "kanban" in out["hidden"] and "kanban" not in out


def test_only_the_keys_own_workstreams_are_listed(make):  # noqa: F811
    app = make()
    mine, token = app.key("mine", access="read")
    other, _ = app.key("other", access="read")
    box = get_inbox(app.settings)
    for owner, ws, run in ((mine, "ws-mine", "run-mine"), (other, "ws-other", "run-other")):
        box.ws_open(ws, owner.id, owner.name)
        box.ws_bind(ws, owner.id, "run", run, scope="default", profile="default")

    out = board(app, token)
    assert [w["id"] for w in out["workstreams"]] == ["ws-mine"]
    assert [r["run_id"] for r in out["workstreams"][0]["runs"]] == ["run-mine"]
    assert "ws-other" not in json.dumps(out)

    _, admin = app.key("boss", access="admin")
    assert board(app, admin)["workstreams"] == []


def test_real_stores_bot_chat_sessions_and_the_link_to_a_workstream(rig):  # noqa: F811
    _mk(rig.home, "default", "local-aaaaaaaaaaaaaaaa", "Bot Chat", hidden=True)
    _mk(rig.home, "researcher", "local-bbbbbbbbbbbbbbbb", "Release Notes")
    with _store(rig.home, "researcher") as store:
        from persistence.conversation.messages import NewMessage
        store.messages.append("local-bbbbbbbbbbbbbbbb", NewMessage(role="user", content="hello"))
    token = rig.tok("agent", access="read", toolsets=["status", "chat", "sessions", "inbox"])
    key = rig.app.keystore.authenticate(token)
    box = get_inbox(rig.app.settings)
    box.ws_open("ws-release", key.id, key.name)
    box.ws_bind("ws-release", key.id, "run", "run-1", scope="default", profile="default")
    box.add_watch(run_id="run-1", profile="default", session_id="local-aaaaaaaaaaaaaaaa",
                  key_id=key.id, key_name=key.name)

    ok, out = rig.call(token, "workboard")
    assert ok, out
    (bot,) = out["bot_chats"]
    assert bot["session_id"] == "local-aaaaaaaaaaaaaaaa" and bot["workstreams"] == ["ws-release"]
    assert bot["running"] == "queued"
    assert [(s["profile"], s["title"]) for s in out["sessions"]] == [("researcher", "Release Notes")]
    assert "errors" not in out or set(out["errors"]) <= {"live"}, out.get("errors")
    assert "hello" not in json.dumps(out)                       # titles only, never message text


def test_every_section_answers_for_a_full_key(make, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_HERMES_REPLY", json.dumps([{"id": "t_1", "title": "Fix login", "status": "running"}]))
    app = make()
    _, token = app.key(access="read")
    get_inbox(app.settings).ws_open("ws-cards", app.ks.authenticate(token).id, "agent")
    get_inbox(app.settings).ws_bind("ws-cards", app.ks.authenticate(token).id, "card", "t_unknown",
                                    scope="default", board="default")
    out = board(app, token)
    assert not out.get("hidden")
    assert {"bot_chats", "live", "sessions", "kanban", "workstreams"} <= set(out)
    assert set(out.get("errors", {})) <= {"live"}, out["errors"]
    assert out["workstreams"][0]["cards"][0]["card_id"] == "t_unknown"
    (card,) = out["kanban"]["cards"]
    assert (card["card_id"], card["status"]) == ("t_1", "running") and out["kanban"]["open"] == 1


def test_a_profile_bound_key_sees_only_its_profile(rig):  # noqa: F811
    _mk(rig.home, "default", "local-aaaaaaaaaaaaaaaa", "Bot Chat", hidden=True)
    _mk(rig.home, "researcher", "local-cccccccccccccccc", "Bot Chat", hidden=True)
    token = rig.tok("bound", access="read", toolsets=["status", "chat", "sessions"], profiles=["researcher"])
    ok, out = rig.call(token, "workboard")
    assert ok, out
    assert out["profiles"] == {"shown": 1, "total": 1}
    assert [c["profile"] for c in out["bot_chats"]] == ["researcher"]
    assert "local-aaaaaaaaaaaaaaaa" not in json.dumps(out)
