"""Who may write which config.yaml key through the generic config tools.

This is the ONE place that decides. Everything a `write` key is refused here goes through `require_admin`, where a
later per-request approval by the owner plugs in.

never  -- hermcp does not write it, for any key: these name commands Hermes runs.
write  -- a short list of harmless settings, plus a plugin's own settings.
admin  -- everything else, including keys nobody knows.
"""
from __future__ import annotations

from .registry import ToolError

GUIDANCE = ("Do not retry or work around this. Tell the user what you wanted to change and why. They can run this "
            "request with an admin key, or make the change with the Hermes CLI or in config.yaml.")

# Config sections no request can open: they decide who may sign in, including who may approve requests.
NOT_APPROVABLE = frozenset({"dashboard"})


def require_admin(ctx, action: str, reason: str, *, approvable: bool = True) -> None:
    """Return for an admin key or an approved request; otherwise refuse with a code, the reason and what to do.

    With approval requests switched on (`ctx.approvals`), a refusal records a request the owner can decide."""
    if ctx.principal.scopes.access == "admin" or (approvable and getattr(ctx, "approval_id", "")):
        return
    approvals = getattr(ctx, "approvals", None)
    if approvals is None or not approvable:
        why = "No approval channel is connected" if approvals is None else "This cannot be approved on request"
        raise ToolError("approval_unavailable", f"{action} needs an admin key or the owner's approval: {reason}. {why}, "
                                                "so it is refused.", guidance=GUIDANCE)
    approvals.gate(ctx, action, reason)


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


# -- secret_set: which names may go into a profile's .env ---------------------------------------------------
# Never written, for any key: these decide who may sign in, where hermcp and the Hermes API are reached, or what
# a process executes. Hermes' own env writer refuses most of the last group too; it is asked as well when importable.
ENV_RESERVED_PREFIXES = ("HERMES_DASHBOARD_", "HERMCP_", "HERMES_API_", "API_SERVER_", "LD_", "DYLD_",
                         "GIT_CONFIG_", "PYTHON", "NODE_", "BASH_FUNC_")
ENV_RESERVED = frozenset({
    "PATH", "SHELL", "BROWSER", "EDITOR", "VISUAL", "PAGER", "MANPAGER", "ENV", "BASH_ENV", "ZDOTDIR",
    "PROMPT_COMMAND", "VIMINIT", "EXINIT", "PERL5OPT", "PERL5LIB", "PERLLIB", "RUBYOPT", "RUBYLIB", "CLASSPATH",
    "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS", "GOFLAGS", "RUSTFLAGS", "GIT_SSH", "GIT_SSH_COMMAND",
    "GIT_EXEC_PATH", "GIT_SHELL", "GIT_ASKPASS", "GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "GIT_PAGER",
    "GIT_EXTERNAL_DIFF", "GIT_PROXY_COMMAND", "GIT_TEMPLATE_DIR", "GIT_DIR", "SSH_ASKPASS", "SUDO_ASKPASS",
    "HERMES_HOME", "HERMES_PROFILE", "HERMES_CONFIG", "HERMES_CONFIG_PATH", "HERMES_ENV", "HERMES_ENV_PATH",
    "HERMES_OPTIONAL_MCPS", "HERMES_YOLO_MODE", "HERMES_ACCEPT_HOOKS", "HERMES_REDACT_SECRETS",
    "HERMES_INTERACTIVE", "HERMES_EXEC_ASK", "HERMES_GATEWAY_SESSION", "HERMES_CRON_SESSION",
    "HERMES_SINGLE_QUERY_SESSION", "HERMES_SESSION_KEY", "HERMES_SESSION_PLATFORM",
})
# Names a `write` key may set: credentials, not addresses, allow-lists or switches.
ENV_SECRET_SUFFIXES = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_PAT")


def _hermes_refuses_env(name: str) -> bool:
    try:
        from hermes_cli.config import validate_env_var_name_for_write
    except ImportError:
        return False
    try:
        validate_env_var_name_for_write(name)
    except ValueError:
        return True
    return False


def authorize_secret(ctx, name: str, value: str) -> None:
    """Raise unless this key may store `value` under `name` in a profile's .env."""
    # One line in every reader: the file is rewritten with splitlines(), which also splits on form feed,
    # U+2028 and friends.
    if value.splitlines() != [value] or any(ord(c) < 32 and c != "\t" for c in value):
        raise ToolError("invalid_arguments", "value must be a single line without control characters")
    if name.startswith(ENV_RESERVED_PREFIXES) or name in ENV_RESERVED or _hermes_refuses_env(name):
        raise ToolError("rejected", f"{name} is not editable here: it controls sign-in, connections or execution. "
                                    "The owner sets it in the .env file on the host.")
    if not name.endswith(ENV_SECRET_SUFFIXES):
        require_admin(ctx, f"setting {name}", f"a write key may only set names ending in {', '.join(ENV_SECRET_SUFFIXES)}")
    if "${" in value:
        require_admin(ctx, f"setting {name}", "a ${VAR} reference copies another secret")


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
    if root in NOT_APPROVABLE:
        require_admin(ctx, action, "it decides who may sign in", approvable=False)
    if not (".".join(parts) in WRITE_KEYS and len(parts) == len(key.split("."))) and not _plugin_setting(parts):
        require_admin(ctx, action, "a write key may only change plugins.entries.<id>.settings.* and "
                                   f"{', '.join(sorted(WRITE_KEYS))}")
    if force:
        require_admin(ctx, f"{action} with force", "force can replace whole sections")
    if value is not None:
        require_plain(ctx, value)
