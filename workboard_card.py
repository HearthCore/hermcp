"""The Workboard view: an MCP Apps page (io.modelcontextprotocol/ui) on the `workboard` tool.

The page is static and carries no data: it renders the tool's own result and can only ask for that same tool
again. Two host extras sit on top of the standard and are ignored elsewhere:
- ``_meta["openai/ui"].entrypoints`` on the tool lets ChatGPT and Claude open the view without a prompt;
- ``_meta.ui.preferredDisplayMode`` on the resource asks Claude for its side panel.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

URI = "ui://hermcp/workboard.html"
MIME = "text/html;profile=mcp-app"
HTML_PATH = Path(__file__).resolve().parent / "ledger_assets" / "workboard.html"

TOOL_META = {
    "ui": {"resourceUri": URI},
    "ui/resourceUri": URI,
    "openai/ui": {"entrypoints": [{"type": "global"}, {"type": "thread"}]},
    "openai/toolInvocation/invoking": "Reading the workboard…",
    "openai/toolInvocation/invoked": "Workboard read.",
}

RESOURCE = {"uri": URI, "name": "workboard", "title": "Workboard", "mimeType": MIME,
            "description": "Bot chats, workstreams, sessions and Kanban cards at a glance."}


@lru_cache(maxsize=1)
def _html() -> str:
    return HTML_PATH.read_text(encoding="utf-8")


def read(uri: Any) -> dict[str, Any] | None:
    """The `resources/read` result, or None for any other URI."""
    if uri != URI:
        return None
    return {"contents": [{"uri": URI, "mimeType": MIME, "text": _html(),
                          "_meta": {"ui": {"prefersBorder": True, "preferredDisplayMode": "fullscreen"}}}]}
