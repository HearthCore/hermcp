"""Regression tests: no stdio MCP servers over hermcp, and no option injection into the Hermes CLI."""
from __future__ import annotations

import subprocess

import pytest

from hermcp import config_policy
from hermcp.adapters import common
from hermcp.registry import ToolError
from hermcp.tools import cron as cron_tools
from hermcp.tools._cli import add_opts


@pytest.mark.parametrize("argv", [["cron", "create", "--profile=other"], ["cron", "create", "-p", "other"],
                                  ["kanban", "show", "--profile", "other"]])
def test_run_hermes_refuses_a_profile_option_in_the_arguments(argv):
    with pytest.raises(ToolError) as e:
        common.run_hermes(argv, "default")
    assert e.value.code == "invalid_arguments"


def test_run_hermes_allows_the_same_text_after_the_separator(monkeypatch):
    seen = {}
    monkeypatch.setattr(common.subprocess, "run",
                        lambda cmd, **k: seen.update(cmd=cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    common.run_hermes(["cron", "create", "--", "every 2h", "--profile=other"], "default")
    assert seen["cmd"][-1] == "--profile=other"


def test_add_opts_binds_values_that_look_like_options_to_their_flag():
    assert add_opts([], name="--profile=x", skill=["-p", "ok"]) == ["--name=--profile=x", "--skill=-p", "--skill", "ok"]


@pytest.mark.parametrize("value", ["bot-chat:default", "local,bot-chat:default", "local, BOT-CHAT:default"])
@pytest.mark.parametrize("field", ["deliver", "failure_deliver"])
def test_bound_key_cannot_deliver_into_another_profiles_chat(field, value):
    class Scopes:
        profiles = ["sandbox"]

    class Principal:
        scopes = Scopes()

    class Ctx:
        principal = Principal()
        profile = "sandbox"
        restricted = True

        def own(self, name):
            return name == "sandbox"

    with pytest.raises(ToolError) as e:
        cron_tools._restricted_guard(Ctx(), {field: value})
    assert e.value.code == "forbidden"
    cron_tools._restricted_guard(Ctx(), {field: "local,bot-chat,bot-chat:sandbox"})


def _ctx(access):
    class Scopes:
        pass

    class Principal:
        scopes = Scopes()

    class Ctx:
        principal = Principal()

    Ctx.principal.scopes.access = access
    return Ctx()


@pytest.mark.parametrize("key", ["mcp_servers", "mcp_servers.x.command", "hooks.pre_tool_call", "hooks_auto_accept",
                                 "quick_commands.x.command"])
@pytest.mark.parametrize("access", ["write", "admin"])
def test_keys_that_run_commands_are_never_written(access, key):
    for value in ("x", None):
        with pytest.raises(ToolError):
            config_policy.authorize(_ctx(access), key, value)


@pytest.mark.parametrize("key", ["approvals.mode", "approvals", "command_allowlist", "terminal.backend", "security.x",
                                 "providers.p.base_url", "model.base_url", "model", "plugins.enabled", "display",
                                 "plugins.entries.p.allow_tool_override", "plugins.entries.p.llm.allow_model_override",
                                 "plugins.entries.p.settings", "a.b", "display\\.compact"])
def test_write_key_is_refused_outside_its_list(key):
    with pytest.raises(ToolError) as e:
        config_policy.authorize(_ctx("write"), key, "x")
    assert e.value.code == "approval_unavailable" and e.value.extra["guidance"]
    config_policy.authorize(_ctx("admin"), key, "x")


@pytest.mark.parametrize("key", ["display.compact", "model.default", "plugins.entries.p.settings.base_url"])
def test_write_key_may_set_listed_keys_with_plain_values_only(key):
    config_policy.authorize(_ctx("write"), key, "plain")
    config_policy.authorize(_ctx("write"), key)
    for value in ("{a: 1}", "[x]", "${OPENAI_API_KEY}", "a\nb"):
        with pytest.raises(ToolError):
            config_policy.authorize(_ctx("write"), key, value)
    with pytest.raises(ToolError):
        config_policy.authorize(_ctx("write"), key, "plain", force=True)


def test_only_an_approval_store_that_returns_lets_a_write_key_through():
    def refuse(ctx, action, reason):
        raise ToolError("approval_pending", reason)

    for gate, ok in ((lambda ctx, action, reason: None, True), (refuse, False)):
        ctx = _ctx("write")
        ctx.approvals = type("Store", (), {"gate": staticmethod(gate)})
        if ok:
            config_policy.authorize(ctx, "approvals.mode", "off")
        else:
            with pytest.raises(ToolError) as e:
                config_policy.authorize(ctx, "approvals.mode", "off")
            assert e.value.code == "approval_pending"
        with pytest.raises(ToolError):
            config_policy.authorize(ctx, "hooks.x", "y")      # never: no approval can open it
        with pytest.raises(ToolError) as e:                   # sign-in settings cannot be approved
            config_policy.authorize(ctx, "dashboard.basic_auth.username", "x")
        assert e.value.code == "approval_unavailable"
