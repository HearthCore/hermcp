"""Who may write which config.yaml key through the generic config tools.

This is the ONE place that decides. Everything a `write` key is refused here goes through `require_admin`, where a
later per-request approval by the owner plugs in.

never  -- hermcp does not write it, for any key: these name commands Hermes runs.
write  -- a short list of harmless settings, plus a plugin's own settings.
admin  -- everything else, including keys nobody knows.
"""
from __future__ import annotations

from typing import Any, Callable

from .registry import ToolError

# Who can ask the owner to approve one refused request (later: ledger page, Hermes desktop plugin, other clients).
# Called as consumer(ctx, action, reason) -> bool; only a literal True lets the request through. None: nobody can.
approval_consumer: Callable[[Any, str, str], bool] | None = None

GUIDANCE = ("Do not retry or work around this. Tell the user what you wanted to change and why. They can run this "
            "request with an admin key, or make the change with the Hermes CLI or in config.yaml.")


def require_admin(ctx, action: str, reason: str) -> None:
    """Return for an admin key or an approved request; otherwise refuse with a code, the reason and what to do."""
    if ctx.principal.scopes.access == "admin":
        return
    if approval_consumer is None:
        raise ToolError("approval_unavailable", f"{action} needs an admin key or the owner's approval: {reason}. No "
                                                "approval channel is connected, so it is refused.", guidance=GUIDANCE)
    if approval_consumer(ctx, action, reason) is not True:
        raise ToolError("approval_denied", f"{action} was not approved: {reason}", guidance=GUIDANCE)

NEVER = {
    "mcp_servers": "use mcp_add / mcp_remove for HTTP servers; stdio servers are set up with the Hermes CLI only",
    "hooks": "hooks run commands; set them up with the Hermes CLI or config.yaml",
    "hooks_auto_accept": "it lets hooks run without consent; set it with the Hermes CLI or config.yaml",
    "quick_commands": "quick commands run shell commands; set them up with the Hermes CLI or config.yaml",
}

# Exact leaf keys a `write` key may change. Extend deliberately: no key here may name a command, a path,
# an address, a credential or a permission.
WRITE_KEYS = frozenset({
    "model.default", "timezone", "agent.max_turns",
    "compression.enabled", "compression.threshold", "compression.target_ratio", "compression.protect_last_n",
    "memory.memory_char_limit", "memory.user_char_limit",
    "display.compact", "display.skin", "display.language", "display.show_reasoning", "display.streaming",
    "display.show_cost", "display.timestamps", "display.tool_preview_length",
})


# Toolsets a `write` key may switch on: none of them runs code, drives the machine, schedules work or grants access.
# Extend deliberately. Everything else (terminal, file, code_execution, browser, computer_use, cronjob, delegation,
# skills, kanban, connections, plugin toolsets, MCP tools, unknown names) needs admin.
WRITE_TOOLSETS = frozenset({
    "web", "vision", "video", "image_gen", "video_gen", "x_search", "tts", "stt", "todo", "clarify", "memory",
    "session_search",
})


def authorize_tools_enable(ctx, names: list[str]) -> None:
    """Raise unless this key may enable every one of `names`."""
    powerful = sorted({n for n in names if n not in WRITE_TOOLSETS})
    if powerful:
        require_admin(ctx, f"enabling {', '.join(powerful)}",
                      f"a write key may only enable {', '.join(sorted(WRITE_TOOLSETS))}")


def segments(key: str) -> list[str]:
    """Split like Hermes does: on `.`, except where it is written `\\.`."""
    return [p.replace("\0", ".") for p in key.replace("\\.", "\0").split(".")]


def _plugin_setting(parts: list[str]) -> bool:
    """plugins.entries.<id>.settings.<name>: Hermes' own place for a plugin's settings. Grants such as
    allow_tool_override sit next to `settings`, not inside it."""
    return len(parts) >= 5 and parts[:2] == ["plugins", "entries"] and parts[3] == "settings"


def require_plain(ctx, value: str, what: str = "value") -> None:
    """Below admin, a value is one plain value: no list or mapping (it could carry further keys) and no
    ${VAR} reference (Hermes would expand a secret into it)."""
    text = str(value).strip()
    if text[:1] in ("{", "[") or "\n" in text or "${" in text:
        require_admin(ctx, f"this {what}", "lists, mappings, multi-line text and ${VAR} references can carry secrets "
                                          "or further settings")


def authorize(ctx, key: str, value: str | None = None, force: bool = False) -> None:
    """Raise unless this key may set (value given) or unset (value None) `key`."""
    parts = segments(key)
    root = parts[0].strip().lower()
    if root in NEVER:
        raise ToolError("rejected", f"{root} is not editable here: {NEVER[root]}")
    action = f"{'unsetting' if value is None else 'setting'} {key!r}"
    if not (".".join(parts) in WRITE_KEYS and len(parts) == len(key.split("."))) and not _plugin_setting(parts):
        require_admin(ctx, action, "a write key may only change plugins.entries.<id>.settings.* and "
                                   f"{', '.join(sorted(WRITE_KEYS))}")
    if force:
        require_admin(ctx, f"{action} with force", "force can replace whole sections")
    if value is not None:
        require_plain(ctx, value)
