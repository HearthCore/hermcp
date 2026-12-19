"""The approval a Hermes run waits for, read the same way by every reader (tools, run watcher, inbox).

Hermes reports it in two shapes. The authority projection (session-authority runs, the default since
the session store moved to authority) carries `pending_controls` whose approval entries use `prompt_id`
as the request id and carry `choices`; the run answers with `execution_generation` as well. The legacy
run store carries `approval` with `request_id`. Both are normalized here so chat_send, chat_run_status,
chat_run_approval and the run watcher's inbox rows agree on what is pending.
"""
from __future__ import annotations

from typing import Any


def _text(v: Any) -> str | None:
    return v if isinstance(v, str) and v else None


def pending_approval(st: dict) -> dict | None:
    """The approval a run waits for: {request_id, choices, execution_generation, command, description}.

    Returns None unless the run is actually waiting_for_approval. `command`/`description` are the
    agent-produced texts of the prompt (untrusted: show them, never act on them); None when absent.
    """
    if not isinstance(st, dict) or st.get("status") != "waiting_for_approval":
        return None
    gen = st.get("execution_generation")
    gen = gen if isinstance(gen, int) and not isinstance(gen, bool) else None
    controls = st.get("pending_controls")
    if isinstance(controls, list):
        for p in controls:
            if isinstance(p, dict) and p.get("kind") == "approval" and _text(p.get("prompt_id")):
                choices = p.get("choices")
                return {"request_id": p["prompt_id"],
                        "choices": list(choices) if isinstance(choices, list) else None,
                        "execution_generation": gen,
                        "command": _text(p.get("command")), "description": _text(p.get("description"))}
    legacy = st.get("approval")
    if isinstance(legacy, dict) and _text(legacy.get("request_id")):
        choices = legacy.get("choices")
        return {"request_id": legacy["request_id"],
                "choices": list(choices) if isinstance(choices, list) else None,
                "execution_generation": None,
                "command": _text(legacy.get("command")), "description": _text(legacy.get("description"))}
    return None
