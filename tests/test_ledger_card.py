"""The Ledger card (MCP Apps): what a client is told, what the view gets, and what it never gets."""
from __future__ import annotations

import json

from hermcp import ledger_card

from test_approval_requests import SET, make, request  # noqa: F401 - `make` is a fixture


def rpc(rig, token, method, params=None):
    r = rig.client().post("/mcp", headers={"authorization": f"Bearer {token}",
                                           "accept": "application/json, text/event-stream"},
                          json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    return r.json()


def ledger(rig, token):
    return rpc(rig, token, "tools/call", {"name": "ledger", "arguments": {}})["result"]


def test_the_ledger_tool_names_its_view_and_the_view_can_be_read(make):  # noqa: F811
    rig = make()
    _, token = rig.key(access="read")
    assert "resources" in rpc(rig, token, "initialize")["result"]["capabilities"]
    tools = {t["name"]: t for t in rpc(rig, token, "tools/list")["result"]["tools"]}
    assert tools["ledger"]["_meta"]["ui"] == {"resourceUri": ledger_card.URI}
    assert [n for n, t in tools.items() if "_meta" in t] == ["ledger", "workboard"]

    listed, _workboard = rpc(rig, token, "resources/list")["result"]["resources"]
    assert listed["uri"] == ledger_card.URI and listed["mimeType"] == "text/html;profile=mcp-app"
    (content,) = rpc(rig, token, "resources/read", {"uri": ledger_card.URI})["result"]["contents"]
    assert content["mimeType"] == listed["mimeType"] and "ui/initialize" in content["text"]
    for uri in ("ui://hermcp/other.html", "file:///etc/passwd", None):
        assert rpc(rig, token, "resources/read", {"uri": uri})["error"]["code"] == -32002


def test_the_view_loads_nothing_and_writes_text_only():
    html = ledger_card.HTML_PATH.read_text(encoding="utf-8")
    for needle in ("http://", "https://", "innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                   "eval(", "@import", "url("):
        assert needle not in html, needle
    # the only tools the view calls, all read-only
    assert "approvals_answer" not in html and "chat_run_approval" not in html and "/decide" not in html


def test_card_data_travels_beside_the_unchanged_digest(make):  # noqa: F811
    rig = make(HERMCP_PUBLIC_URL="https://hermcp.example.test/mcp")
    _, token = rig.key()
    rid = request(rig, token)
    res = ledger(rig, token)
    digest = json.loads(res["content"][0]["text"])
    assert digest["ok"] and rid not in res["content"][0]["text"]
    card = res["_meta"]["hermcp/card"]
    assert card["approvals_url"] == "https://hermcp.example.test/approvals"
    (row,) = card["requests"]
    assert row["tool"] == "config_set" and row["key_name"] == "agent" and row["expires_in_s"] > 0
    assert set(row) == {"tool", "profile", "reasons", "key_name", "expires_in_s"}    # no arguments, no id


def test_the_card_shows_only_what_the_key_may_see(make):  # noqa: F811
    rig = make()
    _, asking = rig.key("asking")
    request(rig, asking, SET)

    def seen(**scopes):
        _, token = rig.key(**scopes)
        return ledger(rig, token)["_meta"]["hermcp/card"]["requests"]

    assert seen(name="other") == []                                   # another key's request
    assert seen(name="reader", access="read", approvals=True) == []   # could not make that call itself
    assert len(seen(name="boss", access="admin", approvals=True)) == 1
    assert len(ledger(rig, asking)["_meta"]["hermcp/card"]["requests"]) == 1


def test_no_page_no_button_and_other_tools_carry_nothing(make):  # noqa: F811
    rig = make(HERMCP_APPROVAL_REQUESTS="")
    _, token = rig.key()
    card = ledger(rig, token)["_meta"]["hermcp/card"]
    assert card == {"requests": [], "approvals_url": None}
    assert "_meta" not in rpc(rig, token, "tools/call", {"name": "hermes_whoami", "arguments": {}})["result"]


def test_a_secret_style_request_never_puts_its_value_into_the_card(make):  # noqa: F811
    """Point 2: the card carries no key material and no secret value.

    `models_auxiliary_set` writes an API key under a config key and queues for approval, so it is
    the honest secret-shaped path. The card carries only tool/profile/reasons/key_name/expiry, never
    the arguments — but that must be checked, not assumed.
    """
    rig = make()
    _, asking = rig.key("asking", access="write")
    out = rig.mcp(asking, "plugins_enable", {"name": "probe-plugin"})
    assert out.get("error", {}).get("code") == "approval_pending", out

    _, watcher = rig.key("boss", access="admin", approvals=True)
    card = ledger(rig, watcher)["_meta"]["hermcp/card"]
    (row,) = [r for r in card["requests"] if r["tool"] == "plugins_enable"]
    assert set(row) == {"tool", "profile", "reasons", "key_name", "expires_in_s"}, row
    # the reason names the action; it is not the argument map, and carries no values
    assert "runs code inside Hermes" in row["reasons"]


def test_the_card_carries_no_prompt_text_or_key_material(make):  # noqa: F811
    """Point 2: no full prompt text and no token in the card payload, only bounded fields."""
    rig = make(HERMCP_PUBLIC_URL="https://hermcp.example.test/mcp")
    _, token = rig.key()
    request(rig, token)
    card = ledger(rig, token)["_meta"]["hermcp/card"]
    blob = json.dumps(card)
    assert set(card) <= {"requests", "approvals_url", "requests_total", "profiles"}
    for row in card["requests"]:
        assert set(row) == {"tool", "profile", "reasons", "key_name", "expires_in_s"}
        assert len(json.dumps(row)) < 600, "a card row should stay bounded"
    assert token not in blob, "the caller's own token must never appear in the card"
