"""`_meta` belongs to the MCP protocol, never to a tool's arguments (#266).

`ledger` declared an argument called `_meta` (a bool). A client wrapper that adds its protocol
metadata object under that name to the arguments made the call fail with `invalid_arguments`, even
with otherwise empty arguments. The argument is `provenance` now.
"""
from __future__ import annotations

import pytest

from hermcp.registry import Principal
from hermcp.scopes import Scopes
from hermcp.settings import load_settings
from hermcp.tools import load_all

PROTOCOL_META = {"progressToken": 1, "example.com/trace": "abc"}


@pytest.fixture()
def call(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text("model:\n  default: m\n")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    reg = load_all()
    who = Principal("k1", "k", Scopes(profiles=["*"], toolsets=["status"], access="read"))

    def run(name, args):
        return reg.invoke(name, args, who, load_settings(), None)

    return run


def test_no_tool_declares_a_reserved_argument_name():
    reg = load_all()
    bad = {name: [p for p in tool.input_schema()["properties"] if p.startswith("_")]
           for name, tool in reg.tools.items()}
    assert {n: p for n, p in bad.items() if p} == {}


@pytest.mark.parametrize("name", ["ledger", "agents_live", "hermes_whoami"])
@pytest.mark.parametrize("value", [PROTOCOL_META, {}, None])
def test_protocol_metadata_in_the_arguments_is_ignored(call, name, value):
    res = call(name, {"_meta": value})
    assert res["ok"], res


def test_protocol_metadata_is_ignored_through_hermes_call(call):
    res = call("hermes_call", {"name": "ledger", "args": {"_meta": PROTOCOL_META}, "_meta": PROTOCOL_META})
    assert res["ok"], res
    assert "_meta" not in res["result"]


def test_provenance_asks_for_the_block(call):
    assert "_meta" not in call("ledger", {})["result"]
    assert call("ledger", {"provenance": True})["result"]["_meta"]["generated_at"]
    both = call("ledger", {"provenance": True, "_meta": PROTOCOL_META})["result"]
    assert both["_meta"]["generated_at"]


def test_the_old_boolean_spelling_still_works(call):
    assert call("ledger", {"_meta": True})["result"]["_meta"]["generated_at"]
    assert "_meta" not in call("ledger", {"_meta": False})["result"]


@pytest.mark.parametrize("name,value", [("ledger", "true"), ("ledger", 1), ("agents_live", True)])
def test_other_values_are_still_refused(call, name, value):
    assert call(name, {"_meta": value})["error"]["code"] == "invalid_arguments"
