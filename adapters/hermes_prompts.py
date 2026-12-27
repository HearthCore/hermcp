"""Hermes' own open questions for a person, for the Ledger page: approvals and clarify prompts.

Two places hold them. A run of the api_server (what `chat_send` starts) reports both in `pending_controls` and
takes the answer on `/v1/runs/{id}/approval` or `/clarify`. Approvals of other gateway sessions (Telegram, ...)
are reached through the hermcp bridge socket inside the gateway; their clarify questions are not reachable from
outside the gateway. Nothing is stored here: every page view and every answer reads the live state.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from .. import bridge
from ..redact import redact_text
from ..settings import Settings, hermes_home
from . import hapi
from .common import list_profile_names, profile_home
from .inbox_store import get_inbox
from .run_approval import pending_approval

MAX_RUNS = 40           # status reads per page view
MAX_TEXT = 2000
CHOICES = ("once", "session", "deny")      # `always` rewrites the rules for good: not offered on a web page


@dataclass
class Prompt:
    source: str                 # "run" | "session"
    kind: str                   # "approval" | "clarify"
    profile: str
    prompt_id: str
    text: str                   # the command or the question (agent text: show, never act on it)
    description: str = ""
    choices: list[str] = field(default_factory=list)
    multi_select: bool = False
    run_id: str = ""
    session_key: str = ""
    generation: int | None = None
    socket: str = ""
    attributed: bool = True     # False: a shared socket entry that names no profile

    @property
    def ref(self) -> str:
        data = json.dumps([self.source, self.kind, self.profile, self.run_id, self.session_key, self.prompt_id])
        return hashlib.sha256(data.encode()).hexdigest()[:24]


def _text(value) -> str:
    return redact_text(value)[:MAX_TEXT] if isinstance(value, str) else ""


def _sessions(profiles: list[str]) -> list[Prompt]:
    out, seen = [], set()
    for profile in profiles:
        path = bridge.socket_path(profile_home(profile))
        if path in seen or not path.exists():
            continue
        seen.add(path)
        try:
            resp = bridge.call(path, {"op": "list", "key_id": "ledger"})
        except (OSError, ValueError):
            continue
        for e in resp.get("pending") or []:
            sk, rid = e.get("session_key"), e.get("request_id")
            if not (isinstance(sk, str) and isinstance(rid, str) and sk and rid):
                continue
            owner = bridge.profile_of_session_key(sk)
            out.append(Prompt(
                source="session", kind="approval", profile=owner or profile, prompt_id=rid, session_key=sk,
                socket=str(path), text=_text(e.get("command")), description=_text(e.get("description")),
                choices=[c for c in e.get("allowed_choices") or [] if c in CHOICES],
                attributed=owner is not None or len(profiles) == 1))
    return out


def _runs(settings: Settings, profiles: list[str]) -> tuple[list[Prompt], bool]:
    """Prompts of the runs hermcp knows of, and whether the gateway could be asked about all of them."""
    box = get_inbox(settings)
    runs = {w["run_id"]: w["profile"] for w in box.active_watches()}
    for row in box.open_approvals(profiles):
        if row.get("run_id") and row.get("profile"):
            runs.setdefault(row["run_id"], row["profile"])
    out, complete = [], len(runs) <= MAX_RUNS
    for run_id, profile in list(runs.items())[-MAX_RUNS:]:
        if profile not in profiles:
            continue
        code, st = hapi.request_status(settings, "GET", f"/v1/runs/{run_id}", profile=profile, timeout=5)
        if code is None:
            return out, False
        if code != 200 or not isinstance(st, dict):
            continue
        gen = st.get("execution_generation")
        gen = gen if type(gen) is int else None
        approval = pending_approval(st)
        if approval:
            offered = approval["choices"]
            out.append(Prompt(
                source="run", kind="approval", profile=profile, prompt_id=approval["request_id"], run_id=run_id,
                generation=approval["execution_generation"], text=_text(approval["command"]),
                description=_text(approval["description"]),
                choices=["once", "deny"] if offered is None else [c for c in offered if c in CHOICES]))
        for p in st.get("pending_controls") or []:
            # The generation is the CONTROL's, not the run's. #226's generation-bound projection
            # stamps every entry with the generation that registered it, and the gateway resolves
            # a waiter only inside that turn. Reading the run's top-level field instead could
            # answer a prompt from a later turn with an older generation — refused by the watcher,
            # or worse, accepted against the wrong turn.
            entry_gen = p.get("execution_generation") if isinstance(p, dict) else None
            if (isinstance(p, dict) and p.get("kind") == "clarify" and isinstance(p.get("prompt_id"), str)
                    and type(entry_gen) is int):
                out.append(Prompt(
                    source="run", kind="clarify", profile=profile, prompt_id=p["prompt_id"], run_id=run_id,
                    generation=entry_gen, text=_text(p.get("question")),
                    choices=[c for c in p.get("choices") or [] if isinstance(c, str)],
                    multi_select=p.get("multi_select") is True))
    return out, complete


def collect(settings: Settings) -> tuple[list[Prompt], bool]:
    """(open prompts, complete). `complete` is False when some runs could not be asked."""
    profiles = list_profile_names()
    sessions = _sessions(profiles) if hermes_home().is_dir() else []
    runs, complete = _runs(settings, profiles)
    listed = {p.prompt_id for p in sessions}                # an API session shows up in both places: once
    return [p for p in runs if not (p.kind == "approval" and p.prompt_id in listed)] + sessions, complete


def answer(settings: Settings, prompt: Prompt, value: str) -> bool:
    """Give `value` (a choice, or the clarify answer text) to the waiting agent. False: no longer pending.
    Raises `OSError` when the gateway cannot be reached."""
    if prompt.source == "session":
        resp = bridge.call(Path(prompt.socket),
                           {"op": "answer", "session_key": prompt.session_key, "request_id": prompt.prompt_id,
                            "choice": value, "reason": None, "key_id": "ledger"})
        return bool(resp.get("ok"))
    body: dict = {"request_id": prompt.prompt_id}
    body["answer" if prompt.kind == "clarify" else "choice"] = value
    if prompt.generation is not None:
        body["execution_generation"] = prompt.generation
    code, resp = hapi.request_status(settings, "POST", f"/v1/runs/{prompt.run_id}/{prompt.kind}",
                                     profile=prompt.profile, body=body, timeout=15)
    if code is None:
        raise OSError("api_server unreachable")
    return code == 200 and not (isinstance(resp, dict) and resp.get("status") == "already_resolved")
