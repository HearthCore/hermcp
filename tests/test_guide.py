"""#239: the listed set, `hermes_guide`, the MCP prompts and the structured `tools_list`."""
from __future__ import annotations

import re

import pytest
from starlette.testclient import TestClient

from hermcp import guide
from hermcp.app import build_registry
from hermcp.client_profiles import KINDS
from hermcp.scopes import Scopes
from hermcp.server import INSTRUCTIONS
from hermcp.tools import tools_cfg

reg = build_registry()

LISTED = set("""
hermes_search_tools hermes_describe_tool hermes_call hermes_whoami hermes_guide
ledger gateway orchestration_overview agents_live workboard logs_tail
inbox_poll inbox_ack runs_active chat_run_status chat_conversations
sessions_list sessions_search sessions_messages sessions_get session_cards_list clients_overview
kanban_boards kanban_list kanban_show kanban_log
profiles_list profile_files_read cron_list cron_runs cron_run_output config_get models_current skills_list
plugins_list mcp_list tools_list approvals_pending clarify_pending
chat_send chat_run_steer chat_run_cancel approvals_answer clarify_answer session_card_set
kanban_create kanban_comment kanban_unblock
""".split())

FULL = Scopes(access="admin", approvals=True, inbox_push=True, dangerous=True, secrets_write=True)
READ = Scopes(access="read")


def test_the_listed_set_is_the_agreed_one():
    assert {t.name for t in reg.tools.values() if t.core or t.meta} == LISTED
    assert len(LISTED) == 48


def test_no_admin_tool_is_listed():
    assert [n for n in LISTED if reg.tools[n].access == "admin"] == []


def test_tools_named_in_the_instructions_are_listed_or_marked_as_hermes_call():
    named = {w for w in re.findall(r"\b[a-z]+(?:_[a-z]+)+\b|\bledger\b|\bgateway\b", INSTRUCTIONS) if w in reg.tools}
    assert named - LISTED == {"cron_model_set", "cron_models_bulk"}
    assert "cron_models_bulk (through hermes_call" in INSTRUCTIONS


@pytest.mark.parametrize("name", list(guide.WORKFLOWS))
def test_every_guide_tool_exists(name):
    assert [s.tool for s in guide.WORKFLOWS[name].steps if s.tool not in reg.tools] == []


def test_every_client_kind_has_a_style():
    assert set(guide.STYLE) == set(KINDS)


def test_a_read_key_gets_only_workflows_it_can_run():
    assert [w["workflow"] for w in guide.index(reg, READ)] == ["watch", "resume", "schedule"]
    assert [w["workflow"] for w in guide.index(reg, FULL)] == list(guide.WORKFLOWS)


def test_steps_outside_the_scopes_are_left_out_and_numbered_without_gaps():
    p = guide.plan(reg, READ, "resume")
    assert "chat_send" not in [s["tool"] for s in p["steps"]]
    assert [s["step"] for s in p["steps"]] == list(range(1, len(p["steps"]) + 1))


def test_an_unlisted_step_carries_its_parameters():
    steps = {s["tool"]: s for s in guide.plan(reg, FULL, "kanban")["steps"]}
    assert steps["kanban_complete"]["call"] == "hermes_call"
    assert "required" in steps["kanban_complete"]["params"]["task_ids"]
    assert steps["kanban_show"]["call"] == "direct" and "params" not in steps["kanban_show"]


def test_prompts_follow_the_same_scopes():
    assert [p["name"] for p in guide.prompts_list(reg, READ)] == ["watch", "resume", "schedule"]
    got = guide.prompt_get(reg, FULL, {"name": "delegate", "arguments": {"client_kind": "voice"}})
    text = got["messages"][0]["content"]["text"]
    assert "chat_send" in text and guide.STYLE["voice"] in text
    for bad in ({"name": "delegate"},):
        with pytest.raises(ValueError):
            guide.prompt_get(reg, READ, bad)
    with pytest.raises(ValueError):
        guide.prompt_get(reg, FULL, {"name": "delegate", "arguments": {"client_kind": "fax"}})


LISTING = """/x/lib.py:1: DeprecationWarning: old
Built-in toolsets (api_server):
  \x1b[32m✓ enabled\x1b[0m  web  Web Search
      ⚠ web_extract removed by agent.disabled_toolsets: web (hint)
  ✗ disabled  tts  Text-to-Speech

Plugin toolsets (api_server):
  ✓ enabled  hermcp  Control surface

MCP servers:
  vox  all tools enabled
  outline  [excluded: delete_document]
"""


def test_tools_list_returns_data_without_warnings():
    out = tools_cfg._parse_listing(LISTING)
    assert [(t["name"], t["enabled"], t["source"]) for t in out["toolsets"]] == [
        ("web", True, "builtin"), ("tts", False, "builtin"), ("hermcp", True, "plugin")]
    assert out["toolsets"][0]["note"].startswith("web_extract removed")
    assert out["mcp_servers"] == [{"name": "vox", "tools": "all tools enabled"},
                                  {"name": "outline", "tools": "excluded: delete_document"}]
    assert "Warning" not in str(out)


def test_an_unknown_format_is_kept_as_text():
    assert tools_cfg._parse_listing("something else") is None


def test_over_http_prompts_and_guide_work_and_the_guide_is_audited(happ):
    c = TestClient(happ.app)
    _, tok = happ.keystore.create("k", Scopes(access="read"))

    def rpc(method, params=None):
        r = c.post("/mcp", headers={"Authorization": f"Bearer {tok}"},
                   json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
        return r.json()["result"]

    assert "prompts" in rpc("initialize", {"protocolVersion": "2025-06-18"})["capabilities"]
    assert [p["name"] for p in rpc("prompts/list")["prompts"]] == ["watch", "resume", "schedule"]
    assert "inbox_poll" in rpc("prompts/get", {"name": "watch"})["messages"][0]["content"]["text"]
    res = rpc("tools/call", {"name": "hermes_guide", "arguments": {"workflow": "watch"}})
    assert not res["isError"]
    refused = rpc("tools/call", {"name": "hermes_guide", "arguments": {"workflow": "operate"}})
    assert refused["isError"] and "forbidden" in refused["content"][0]["text"]
    assert happ.audit.path.read_text().count('"hermes_guide"') == 2
