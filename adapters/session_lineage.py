"""Native session lineage (hermcp #177, S6): read-only, fail-closed provenance from a profile's state.db.

This module only READS. It answers one question for one session id: which delegated child sessions and
which compression continuations does the native store prove belong to it? It writes no ledger row, emits
no event and registers no hook; membership and delivery are later slices (see docs/session-lineage-s6.md).

Source contract, proven against the installed Hermes tree (read 2026-12-23, no Core change):

* delegate child: its stored ``model_config`` names its own parent row in ``_delegate_from``
  (``agent/subagents/sessions.py`` ``_delegated_from``; ``persistence/sqlite/conversation/sessions.py``
  ``_MARKERS`` / ``delegate_descendant_ids``). The marker only counts when it names the row's own
  ``parent_session_id``.
* compression continuation: a child whose parent row ended with ``end_reason='compression'``, that is not
  ``source='tool'``, and that carries no ``_branched_from`` / ``_delegate_from`` / ``_reset_from`` naming
  that parent (``agent/subagents/sessions.py`` ``_continues``; ``lineage.is_compression_child``).
* branch (``_branched_from``), reset/new (``_reset_from`` or the legacy same-key fallback) and tool-sourced
  rows are never followed. A ``/new`` ends its parent with a reset reason, not ``compression``, so it
  cannot match either.

Fail closed everywhere: an unreadable database, an unreadable ``model_config``, a missing row, a second
compression child (ambiguity), a walk that hits a bound, or a cycle yields a non-``ok`` status and no ids.
Every query is bounded and ordered (``started_at, id``), so the same store always yields the same answer.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import quote

MAX_HOPS = 64  # compression segments followed forward from the member session
MAX_CHILDREN = 200  # direct children read per session (more than this is ``truncated``)
MARKERS = ("_branched_from", "_delegate_from", "_reset_from")

OK = "ok"
UNREADABLE = "unreadable"
MISSING = "missing"
AMBIGUOUS = "ambiguous"
TRUNCATED = "truncated"


@dataclass(frozen=True)
class SessionRow:
    session_id: str
    parent_session_id: Optional[str]
    source: str
    end_reason: Optional[str]
    started_at: float
    markers: dict = field(default_factory=dict)
    config_ok: bool = True


@dataclass(frozen=True)
class Lineage:
    """Result of :func:`resolve`. ``segments`` and ``delegates`` are only trusted when ``status == OK``."""

    status: str
    member: str
    segments: tuple = ()  # the member session and its compression continuations, oldest first
    delegates: tuple = ()  # marked delegate children of any segment, in walk order (segment, then started_at, id)
    detail: str = ""


def open_readonly(db_path: "str | Path") -> Optional[sqlite3.Connection]:
    """A read-only connection to one profile's state.db, or None when it cannot be opened (fail closed)."""
    path = Path(db_path)
    if not path.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{quote(str(path.resolve()))}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None
    con.row_factory = sqlite3.Row
    return con


def _markers(raw) -> tuple[dict, bool]:
    if raw is None or raw == "":
        return {}, True
    try:
        config = json.loads(raw)
    except (TypeError, ValueError):
        return {}, False
    if not isinstance(config, dict):
        return {}, False
    out = {}
    for key in MARKERS:
        value = config.get(key)
        if key not in config:
            continue
        if not isinstance(value, str) or not value or value != value.strip():
            return {}, False
        out[key] = value
    return out, True


def read_row(con: sqlite3.Connection, session_id: str) -> Optional[SessionRow]:
    """One session row, or None when the id is unknown. Raises sqlite3.Error on a read failure."""
    row = con.execute(
        "SELECT id, parent_session_id, source, end_reason, started_at, model_config FROM sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        return None
    markers, config_ok = _markers(row["model_config"])
    parent = row["parent_session_id"]
    return SessionRow(
        session_id=row["id"],
        parent_session_id=parent if isinstance(parent, str) and parent else None,
        source=row["source"] or "",
        end_reason=row["end_reason"],
        started_at=float(row["started_at"] or 0.0),
        markers=markers,
        config_ok=config_ok,
    )


def is_delegate_child(child: SessionRow, parent_id: str) -> bool:
    """Marked delegate of ``parent_id``: direct child whose ``_delegate_from`` names that same parent."""
    return (child.config_ok and child.source != "tool" and child.parent_session_id == parent_id
            and child.markers.get("_delegate_from") == parent_id
            and not any(child.markers.get(key) == parent_id for key in ("_branched_from", "_reset_from")))


def is_compression_child(child: SessionRow, parent: Optional[SessionRow]) -> bool:
    """Compression continuation of ``parent`` (see the module contract). Never true for a fork marker naming it."""
    if parent is None or not child.config_ok or not parent.config_ok:
        return False
    if child.parent_session_id is None or child.parent_session_id != parent.session_id:
        return False
    if child.source == "tool":
        return False
    if any(child.markers.get(key) == parent.session_id for key in MARKERS):
        return False
    return parent.end_reason == "compression"


def _children(con: sqlite3.Connection, parent_id: str) -> tuple[list[SessionRow], bool]:
    """Direct children in deterministic order, and whether there were more than MAX_CHILDREN."""
    rows = con.execute(
        "SELECT id FROM sessions WHERE parent_session_id = ? ORDER BY started_at, id LIMIT ?",
        (parent_id, MAX_CHILDREN + 1),
    ).fetchall()
    truncated = len(rows) > MAX_CHILDREN
    out = []
    for row in rows[:MAX_CHILDREN]:
        child = read_row(con, row["id"])
        if child is None:
            raise sqlite3.DatabaseError("child disappeared during lineage read")
        out.append(child)
    return out, truncated


def resolve(db_path: "str | Path", member_session_id: str) -> Lineage:
    """Proven segments and delegate children of one member session, read-only, bounded and deterministic."""
    if not isinstance(member_session_id, str) or not member_session_id.strip():
        return Lineage(MISSING, str(member_session_id), detail="no session id")
    member = member_session_id.strip()
    con = open_readonly(db_path)
    if con is None:
        return Lineage(UNREADABLE, member, detail="state.db not readable")
    try:
        con.execute("BEGIN")  # one consistent, read-only snapshot for every segment/child read
        return _resolve(con, member)
    except (sqlite3.Error, TypeError, ValueError, OverflowError) as exc:
        return Lineage(UNREADABLE, member, detail=f"read failed: {type(exc).__name__}")
    finally:
        con.close()


def _resolve(con: sqlite3.Connection, member: str) -> Lineage:
    current = read_row(con, member)
    if current is None:
        return Lineage(MISSING, member, detail="session not in this profile's store")
    if not current.config_ok:
        return Lineage(UNREADABLE, member, detail="model_config unreadable")

    # 1. Forward compression chain: each step must be the ONLY compression child of the current segment.
    segments = [member]
    seen = {member}
    for _ in range(MAX_HOPS):
        kids, truncated = _children(con, current.session_id)
        if truncated:
            return Lineage(TRUNCATED, member, detail="too many children to walk")
        if any(not k.config_ok for k in kids):
            return Lineage(UNREADABLE, member, detail="child model_config unreadable")
        continuations = [k for k in kids if is_compression_child(k, current)]
        if not continuations:
            break
        if len(continuations) > 1:
            return Lineage(AMBIGUOUS, member, detail="two compression continuations")
        nxt = continuations[0]
        if nxt.session_id in seen:
            return Lineage(AMBIGUOUS, member, detail="cycle in compression chain")
        seen.add(nxt.session_id)
        segments.append(nxt.session_id)
        current = nxt
    else:
        return Lineage(TRUNCATED, member, detail="compression chain longer than MAX_HOPS")

    # 2. Marked delegate children of every segment, segment by segment, in row order.
    delegates: list[str] = []
    for segment in segments:
        kids, truncated = _children(con, segment)
        if truncated:
            return Lineage(TRUNCATED, member, detail="too many children to walk")
        if any(not k.config_ok for k in kids):
            return Lineage(UNREADABLE, member, detail="child model_config unreadable")
        delegates.extend(k.session_id for k in kids if is_delegate_child(k, segment))
    return Lineage(OK, member, tuple(segments), tuple(delegates))
