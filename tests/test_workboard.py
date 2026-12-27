"""The Workboard: what a client is told, and that the view never shows more than the key's tools do."""
from __future__ import annotations

import json
import time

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
    get_inbox(app.settings).ws_bind("ws-cards", app.ks.authenticate(token).id, "card", "t_1",
                                    scope="default", board="default")
    out = board(app, token)
    assert not out.get("hidden")
    assert {"bot_chats", "live", "sessions", "kanban", "workstreams"} <= set(out)
    assert set(out.get("errors", {})) <= {"live"}, out["errors"]
    assert out["workstreams"][0]["cards"][0]["card_id"] == "t_1"     # a listed card keeps its row
    assert "hidden_cards" not in out["workstreams"][0]
    (card,) = out["kanban"]["cards"]
    assert (card["card_id"], card["status"]) == ("t_1", "running") and out["kanban"]["open"] == 1


def test_hidden_cards_is_per_workstream_not_carried_over(make, monkeypatch):  # noqa: F811
    """A count is reported on the workstream it came from, and nowhere else (#235 QA F1).

    This is a behaviour pin, not a reproducer: the hoisted-counter variant that F1 described does not actually
    leak (every incrementing path hits the same-iteration reset), so no version of this test fails on it. What it
    does guarantee is the observable contract — the leftover workstream is created last so it sorts first, and the
    following workstream that has a resolvable card must not inherit a count.
    """
    monkeypatch.setenv("FAKE_HERMES_REPLY", json.dumps([MINE]))
    app = make()
    _, token = app.key(access="read")
    key = app.ks.authenticate(token)
    box = get_inbox(app.settings)
    box.ws_open("ws-clean", key.id, key.name)
    time.sleep(0.01)                                      # strict last_seen ordering, not a timestamp tie
    box.ws_open("ws-leftover", key.id, key.name)          # newer -> listed first
    box.ws_bind("ws-clean", key.id, "card", "t_mine", scope="default", board="default")
    box.ws_bind("ws-leftover", key.id, "card", "t_unlistable", scope="default", board="default")
    out = board(app, token)
    # the shape that would expose a carry-over: leftover first, then a workstream with a resolvable card
    assert [w["id"] for w in out["workstreams"]] == ["ws-leftover", "ws-clean"], out["workstreams"]
    by_id = {w["id"]: w for w in out["workstreams"]}
    assert by_id["ws-leftover"]["hidden_cards"] == 1 and by_id["ws-leftover"]["cards"] == []
    assert "hidden_cards" not in by_id["ws-clean"], by_id["ws-clean"]      # the count must not carry over
    assert [c["card_id"] for c in by_id["ws-clean"]["cards"]] == ["t_mine"]
    assert "t_unlistable" not in json.dumps(out)


def test_a_card_the_key_cannot_list_is_counted_not_named(make, monkeypatch):  # noqa: F811
    """No row is invented for a member card this key cannot see: a bare id is still foreign card data."""
    monkeypatch.setenv("FAKE_HERMES_REPLY", json.dumps([{"id": "t_1", "title": "Fix login", "status": "running"}]))
    app = make()
    _, token = app.key(access="read")
    key = app.ks.authenticate(token)
    get_inbox(app.settings).ws_open("ws-gone", key.id, key.name)
    get_inbox(app.settings).ws_bind("ws-gone", key.id, "card", "t_vanished",
                                    scope="default", board="default")
    out = board(app, token)
    body = json.dumps(out)
    assert "t_vanished" not in body and "t_vanished" not in json.dumps(out.get("workstreams"))
    (ws,) = out["workstreams"]
    assert ws["cards"] == [] and ws["hidden_cards"] == 1


def test_a_profile_bound_key_sees_only_its_profile(rig):  # noqa: F811
    _mk(rig.home, "default", "local-aaaaaaaaaaaaaaaa", "Bot Chat", hidden=True)
    _mk(rig.home, "researcher", "local-cccccccccccccccc", "Bot Chat", hidden=True)
    token = rig.tok("bound", access="read", toolsets=["status", "chat", "sessions"], profiles=["researcher"])
    ok, out = rig.call(token, "workboard")
    assert ok, out
    assert out["profiles"] == {"shown": 1, "total": 1}
    assert [c["profile"] for c in out["bot_chats"]] == ["researcher"]
    assert "local-aaaaaaaaaaaaaaaa" not in json.dumps(out)


# ---- a pinned restricted key and Kanban: the foreign card never reaches the answer (#235 QA) -------------------
FOREIGN = {"id": "t_forbidden", "title": "default-only secret", "status": "ready", "assignee": "default"}
MINE = {"id": "t_mine", "title": "researcher mine", "status": "ready", "assignee": "researcher"}
NONE = {"id": "t_nobody", "title": "unassigned", "status": "triage", "assignee": None}


def _kanban_rig(make, monkeypatch, rows):  # noqa: F811 - `make` is the app fixture, passed through
    """An app whose kanban CLI lists `rows` regardless of --assignee: the worst case for a filter."""
    from hermcp.tools import kanban
    monkeypatch.setenv("FAKE_HERMES_REPLY", json.dumps(rows))
    seen = []
    real = kanban.cli_json

    def spy(argv, profile=None, timeout=30.0):
        seen.append(list(argv))
        return real(argv, profile, timeout)
    monkeypatch.setattr(kanban, "cli_json", spy)
    app = make()
    return app, seen


def test_a_pinned_key_never_sees_a_foreign_card(make, monkeypatch):  # noqa: F811
    app, seen = _kanban_rig(make, monkeypatch, [MINE, FOREIGN])
    _, token = app.key("pinned", access="read", profiles=["researcher"])
    out = board(app, token)
    body = json.dumps(out)
    assert [c["card_id"] for c in out["kanban"]["cards"]] == ["t_mine"], out["kanban"]
    assert out["kanban"]["open"] == 1 and out["kanban"]["by_status"] == {"ready": 1}
    for leak in ("t_forbidden", "default-only secret"):
        assert leak not in body, leak                     # negative: dropped, not copied
    assert any("--assignee" in argv and "researcher" in argv for argv in seen), seen


def test_an_unassigned_card_is_dropped_for_a_restricted_key(make, monkeypatch):  # noqa: F811
    app, _ = _kanban_rig(make, monkeypatch, [MINE, NONE])
    _, token = app.key("pinned", access="read", profiles=["researcher"])
    body = json.dumps(board(app, token))
    assert [c["card_id"] for c in json.loads(body)["kanban"]["cards"]] == ["t_mine"]
    assert "t_nobody" not in body and "unassigned" not in body


def test_an_admin_key_still_sees_every_card(make, monkeypatch):  # noqa: F811
    app, _ = _kanban_rig(make, monkeypatch, [MINE, FOREIGN])
    _, admin = app.key("boss", access="admin")
    ids = {c["card_id"] for c in board(app, admin)["kanban"]["cards"]}
    assert ids == {"t_mine", "t_forbidden"}                 # the filter must not narrow an unrestricted key


def test_the_board_argument_cannot_reach_a_profile_outside_the_key(make, monkeypatch):  # noqa: F811
    app, _ = _kanban_rig(make, monkeypatch, [MINE, FOREIGN])
    _, token = app.key("pinned", access="read", profiles=["researcher"])
    out = board(app, token)                                  # `board` names a board, never a profile
    assert out["profiles"] == {"shown": 1, "total": 1}
    assert "default" not in {c.get("assignee") for c in out["kanban"]["cards"]}


def test_workstream_cards_are_scope_filtered_too(make, monkeypatch):  # noqa: F811
    app, _ = _kanban_rig(make, monkeypatch, [MINE, FOREIGN])
    _, token = app.key("pinned", access="read", profiles=["researcher"])
    key = app.ks.authenticate(token)
    box = get_inbox(app.settings)
    box.ws_open("ws-mixed", key.id, key.name)
    box.ws_bind("ws-mixed", key.id, "card", "t_mine", scope="default", board="default")
    box.ws_bind("ws-mixed", key.id, "card", "t_forbidden", scope="default", board="default")
    body = json.dumps(board(app, token))
    assert "t_forbidden" not in body and "default-only secret" not in body
    assert [c["card_id"] for c in json.loads(body)["workstreams"][0]["cards"]] == ["t_mine"]


def test_the_workboard_is_classified_own_and_has_no_profile_argument():
    """The classification QA asked for, asserted where it is decided: no `profile` argument, own-scope."""
    from hermcp import pinning
    from hermcp.tools import load_all
    reg = load_all()
    tool = reg.tools["workboard"]
    assert tool.profile_aware is False                       # a forced-profile argument would be a second, empty gate
    assert pinning.classify(tool) == "own"
    assert "profile" not in tool.input_schema()["properties"]
    assert pinning.bound_verdict(tool, bound=True)[0] is True
    row = [r for r in pinning.table(reg.tools.values()) if r["tool"] == "workboard"][0]
    assert row["bound_key"] == "filtered"
