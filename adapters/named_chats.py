"""Named-chat discovery: the profile's native, persistent named chats, read-only.

A named chat is a Hermes conversation whose *title* is its identity (Bot Mode's "Bot Chat" is the
canonical one). Hermes resolves it by exact title on every door — ``get_by_title`` /
``resolve_by_title`` in the storage interface — so this adapter asks the same store the same
question, through the in-process interface ``hsessions`` already uses, and adds nothing of its own:
no parallel store, no title guessing, no write.

What it answers per named chat: the stable session id (the compression tip, which is what a turn
must target), the profile that owns it, its label, and its lifecycle (hidden / archived / ended).
Message content is never read.
"""
from __future__ import annotations

from typing import Any

from ..registry import AdapterError, ToolError
from . import hsessions as S

#: Bot Mode's canonical chat title (``bots.roster_probe.BOT_CHAT_TITLE`` in Hermes).
CANONICAL_LABEL = "Bot Chat"


def _named_chats():
    """Hermes' own listing types, imported through the same door ``find`` uses.

    The import is lazy, and it must not depend on the caller having walked through ``S.store``
    first: an import done before ``hermes_scope`` put the checkout on ``sys.path`` fails, and a
    bare ``ModuleNotFoundError`` from here surfaced as an unexplained ``named_chat_unavailable``.
    Going through ``ensure_hermes_importable`` makes the requirement explicit — one supported
    Hermes install, no second interpreter, no agent-side install — and an install that genuinely
    cannot provide the module reports it as an adapter error naming it.
    """
    from .common import ensure_hermes_importable
    ensure_hermes_importable()
    try:
        from persistence.conversation.sessions import SessionRecencyEntry, SessionWindow
    except ImportError as exc:
        raise AdapterError(f"hermes storage listing unavailable: {exc}") from exc
    return SessionRecencyEntry, SessionWindow


def _tip(handle, session_id: str) -> str:
    """The compression tip of *session_id*: the row a new turn belongs to."""
    return str(handle.lineage.tip(session_id) or session_id)


def _record(handle, session_id: str, profile: str, label: str) -> dict[str, Any] | None:
    row = handle.sessions.get(session_id)
    if row is None:
        return None
    return {
        "session_id": str(row.session_id),
        "profile": profile,
        "label": label,
        "hidden": bool(row.hidden),
        "archived": bool(row.archived),
        "ended": row.end_reason or None,
        "started_at": row.started_at,
        "last_active": row.last_activity_at,
    }


def find(profile: str, label: str) -> dict[str, Any] | None:
    """The named chat *label* of *profile*, or None when the profile has no such chat.

    Exact title only, through the store's own canonical lookup: the canonical "Bot Chat" resolves
    exactly (never to a "<label> #N" sibling), any other label resolves to its newest numbered
    continuation first, as every other Hermes door does. A deliberately archived canonical chat
    reads as absent — that is how Hermes retires the name.

    Read fresh on every call: the named chat is a logical target, and the row it resolves to can
    change (a reset, a rename, a re-mint) while this server keeps running. Nothing is cached.
    """
    label = (label or "").strip()
    if not label:
        raise ToolError("invalid_arguments", "label must be a non-empty chat name")
    if not S.has_store(profile):
        return None
    with S.store(profile) as handle:
        row = handle.sessions.get_by_title(label)
        if row is None:
            return None
        tip = _tip(handle, str(row.session_id))
        return _record(handle, tip, profile, label)


def listing(profile: str) -> list[dict[str, Any]]:
    """Every named chat of *profile* that Hermes can resolve by title right now.

    Bot Mode's canonical chat is always looked up (it is the one every delivery door targets);
    the profile's other titled local conversations follow, newest first. Titles are the identity,
    so a chat is listed only while its exact title still resolves.
    """
    _Entry, Window = _named_chats()

    if not S.has_store(profile):
        return []
    found: dict[str, dict[str, Any]] = {}
    with S.store(profile) as handle:
        canonical = handle.sessions.get_by_title(CANONICAL_LABEL)
        if canonical is not None:
            tip = _tip(handle, str(canonical.session_id))
            if (rec := _record(handle, tip, profile, CANONICAL_LABEL)) is not None:
                found[rec["session_id"]] = rec
        # `search_sessions` is the storage interface's own MRU-ordered listing
        # (`sessions.list_sessions` takes a `SessionQuery` the interface does not export, so it is
        # not reachable through the handle). No `skip_launch_stubs`: a titled chat is a titled chat
        # even before its first message, which is exactly what the previous `include_hidden=True`
        # query admitted.
        entries = handle.sessions.search_sessions(sources=("local",), window=Window(limit=200))
        for entry in entries:
            row = entry.session
            title = (row.title or "").strip()
            if not title or title == CANONICAL_LABEL or not row.session_id:
                continue
            tip = _tip(handle, str(row.session_id))
            if tip in found:
                continue
            rec = _record(handle, tip, profile, title)
            if rec is not None:
                found[tip] = rec
    return sorted(found.values(), key=lambda r: (r["label"] != CANONICAL_LABEL, -(r["last_active"] or 0)))
