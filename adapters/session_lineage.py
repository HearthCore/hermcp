"""Native session lineage (hermcp #177, S6): read-only, fail-closed provenance from a profile's state.db.

This module only READS. It answers two questions about one native session id, both read-only and both
fail-closed:

* :func:`resolve` -- which delegated child sessions and which compression continuations does the native
  store prove belong to a member session?
* :func:`resolve_association` -- given the session a *run* was started for (a gateway-authoritative run
  binding, S6b) and the session a *member* is bound by, is the run's session provably the SAME native
  conversation, a provable continuation of it, or does it provably belong to someone else?

It writes no ledger row, emits no event and registers no hook; membership and delivery are later slices
(see docs/session-lineage-s6.md).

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
MAX_DELEGATE_DEPTH = 8  # delegate edges followed upwards from a nested worker
MARKERS = ("_branched_from", "_delegate_from", "_reset_from")

OK = "ok"
UNREADABLE = "unreadable"
MISSING = "missing"
AMBIGUOUS = "ambiguous"
TRUNCATED = "truncated"

# Association verdicts (S6b): is a run's gateway session provably the member's conversation?
ASSOC_OK = "ok"  # the run's session is the member session (or its proven compression continuation)
FOREIGN = "foreign"  # the more specific side provably continues a different native session


@dataclass(frozen=True)
class SessionRow:
    session_id: str
    parent_session_id: Optional[str]
    source: str
    end_reason: Optional[str]
    started_at: float
    markers: dict = field(default_factory=dict)
    config_ok: bool = True
    chat_adopted: bool = False


@dataclass(frozen=True)
class Lineage:
    """Result of :func:`resolve`. ``segments`` and ``delegates`` are only trusted when ``status == OK``."""

    status: str
    member: str
    segments: tuple = ()  # the member session and its compression continuations, oldest first
    delegates: tuple = ()  # marked delegate children of any segment, in walk order (segment, then started_at, id)
    detail: str = ""


def open_readonly(db_path: "str | Path", *, timeout: float = 5) -> Optional[sqlite3.Connection]:
    """A read-only connection to one profile's state.db, or None when it cannot be opened (fail closed)."""
    path = Path(db_path)
    if not path.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{quote(str(path.resolve()))}?mode=ro", uri=True, timeout=timeout)
    except sqlite3.Error:
        return None
    con.row_factory = sqlite3.Row
    return con


def _markers(raw) -> tuple[dict, bool, bool]:
    if raw is None or raw == "":
        return {}, True, False
    try:
        config = json.loads(raw)
    except (TypeError, ValueError):
        return {}, False, False
    if not isinstance(config, dict):
        return {}, False, False
    out = {}
    for key in MARKERS:
        value = config.get(key)
        if key not in config:
            continue
        if not isinstance(value, str) or not value or value != value.strip():
            return {}, False, False
        out[key] = value
    return out, True, bool(config.get("_chat_adopted"))


def read_row(con: sqlite3.Connection, session_id: str) -> Optional[SessionRow]:
    """One session row, or None when the id is unknown. Raises sqlite3.Error on a read failure."""
    row = con.execute(
        "SELECT id, parent_session_id, source, end_reason, started_at, model_config FROM sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        return None
    markers, config_ok, chat_adopted = _markers(row["model_config"])
    parent = row["parent_session_id"]
    return SessionRow(
        session_id=row["id"],
        parent_session_id=parent if isinstance(parent, str) and parent else None,
        source=row["source"] or "",
        end_reason=row["end_reason"],
        started_at=float(row["started_at"] or 0.0),
        markers=markers,
        config_ok=config_ok,
        chat_adopted=chat_adopted,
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
    # Compression copies model_config; an inherited marker must agree with the parent's own marker.
    # A new contradictory branch/delegate/reset claim is not evidence of a continuation.
    if any(value == parent.session_id or parent.markers.get(key) != value
           for key, value in child.markers.items()):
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


def _logical_session(con: sqlite3.Connection, session_id: str) -> Lineage | None:
    """Find the start of this compression chain, then prove it is unique forwards."""
    lineage, _ = _logical(con, session_id)
    return lineage


def _logical(con: sqlite3.Connection, session_id: str) -> tuple[Lineage | None, str]:
    """(proven logical session or None, why): ``ok``, or what stopped the proof."""
    row = read_row(con, session_id)
    if row is None:
        return None, MISSING
    seen = set()
    while row and row.config_ok and row.session_id not in seen and len(seen) < MAX_HOPS:
        seen.add(row.session_id)
        if row.source == "tool":
            return None, "tool_session"
        if not row.parent_session_id or row.parent_session_id in row.markers.values():
            break
        parent = read_row(con, row.parent_session_id)
        if parent is None or not parent.config_ok:
            return None, UNREADABLE
        if not is_compression_child(row, parent):
            # A contradictory marker on a compression edge is ambiguous, not a new root.
            if parent.end_reason == "compression":
                return None, AMBIGUOUS
            break
        row = parent
    else:
        return None, UNREADABLE
    lineage = _resolve(con, row.session_id)
    if lineage.status != OK:
        return None, lineage.status
    if session_id not in lineage.segments:
        return None, AMBIGUOUS
    # Native rotation can end the predecessor before publishing its successor.
    # An ended compression segment is not a verified current session.
    tip = read_row(con, lineage.segments[-1])
    return (lineage, OK) if tip.end_reason != "compression" else (None, "rotating")


def describe(db_path: "str | Path", session_id: str) -> tuple[Lineage | None, str, str, str | None]:
    """(logical session or None, why, relationship of its first segment, parent id), from one snapshot.

    ``relationship`` is how the logical session hangs off another one: ``root`` (nothing above it),
    ``branch``, ``delegate``, ``reset`` (a native marker names the parent) or ``unknown``.
    """
    con = open_readonly(db_path, timeout=1)
    if con is None:
        return None, UNREADABLE, "unknown", None
    try:
        con.execute("BEGIN")
        lineage, why = _logical(con, session_id)
        row = read_row(con, lineage.member if lineage else session_id)
        if row is None:
            return lineage, why, "unknown", None
        parent = row.parent_session_id
        for marker, kind in (("_branched_from", "branch"), ("_delegate_from", "delegate"), ("_reset_from", "reset")):
            if parent and row.markers.get(marker) == parent:
                return lineage, why, kind, parent
        return lineage, why, "unknown" if parent else "root", parent
    except (sqlite3.Error, TypeError, ValueError, OverflowError):
        return None, UNREADABLE, "unknown", None
    finally:
        con.close()


def resolve_return(db_path: Path, session_id: str, *, include_parent: bool = False
                   ) -> tuple[Lineage | None, Lineage | None]:
    """Resolve the source's logical session and optionally its one proven direct delegator.

    Both proofs come from the same native snapshot. Never walk delegation recursively.
    """
    con = open_readonly(db_path, timeout=0.1)
    if con is None:
        return None, None
    try:
        con.execute("BEGIN")
        leaf = _logical_session(con, session_id)
        if leaf is None or not include_parent:
            return leaf, None
        row = read_row(con, leaf.member)
        parent_id = row.parent_session_id
        if not parent_id or not is_delegate_child(row, parent_id):
            return leaf, None
        # A user can adopt a worker transcript as a chat while its original lineage marker remains.
        if any(read_row(con, sid).chat_adopted for sid in leaf.segments):
            return leaf, None
        parent = _logical_session(con, parent_id)
        if (parent is None or leaf.member not in parent.delegates or set(leaf.segments) & set(parent.segments)):
            return leaf, None
        # The workflow root must own the conversation. A delegated parent handles its own children.
        # This also rejects delegate cycles without following another delegate edge.
        parent_root, parent_segment = read_row(con, parent.member), read_row(con, parent_id)
        if ("_delegate_from" in parent_root.markers
                and not (parent_root.chat_adopted or parent_segment.chat_adopted)):
            return leaf, None
        return leaf, parent
    except (sqlite3.Error, TypeError, ValueError, OverflowError):
        return None, None
    finally:
        con.close()


def delegate_chain(db_path: Path, session_id: str) -> list[Lineage]:
    """The source's logical session followed by each proven delegator, nearest first, from one snapshot.

    Every step is a marked delegate edge between two proven compression chains. A transcript a user adopted
    as a chat is its own conversation, so the walk ends there. An unreadable store, a missing row, a cycle or
    a chain deeper than :data:`MAX_DELEGATE_DEPTH` yields no more ancestors than are proven; an unreadable
    source yields an empty list.
    """
    con = open_readonly(db_path, timeout=0.1)
    if con is None:
        return []
    chain: list[Lineage] = []
    try:
        con.execute("BEGIN")
        current = _logical_session(con, session_id)
        seen: set[str] = set()
        while current is not None and not seen & set(current.segments):
            chain.append(current)
            seen |= set(current.segments)
            if len(chain) > MAX_DELEGATE_DEPTH or any(read_row(con, sid).chat_adopted for sid in current.segments):
                break
            row = read_row(con, current.member)
            parent_id = row.parent_session_id
            if not parent_id or not is_delegate_child(row, parent_id):
                break
            parent = _logical_session(con, parent_id)
            if parent is None or current.member not in parent.delegates:
                break
            current = parent
        return chain
    except (sqlite3.Error, TypeError, ValueError, OverflowError):
        return []
    finally:
        con.close()


# -- run-to-member association (S6b) ---------------------------------------------------------------------------
#
# Two session ids meet here. One is the gateway's own answer for a run (the native id the agent actually wrote
# to, bound under the run in the ledger), the other is the session a workstream member was bound by at admission
# time. Neither is trusted as text: the store decides. The two ids may be the same string, or one may be the
# proven compression continuation of the other (a turn rotated the conversation, or a run was resumed from a
# pre-rotation id and adopted the tip). Everything else is unproven, and only a positive native contradiction
# (a marker that names a DIFFERENT parent) is `foreign`.


def _association(con: sqlite3.Connection, a: str, b: str) -> Lineage:
    """Classify two session ids of ONE profile against each other. Raises sqlite3.Error on a read failure."""
    ra, rb = read_row(con, a), read_row(con, b)
    if ra is None or rb is None:
        missing = a if ra is None else b
        return Lineage(MISSING, missing, (), (), detail="session not in this profile's store")
    if not ra.config_ok or not rb.config_ok:
        return Lineage(UNREADABLE, a if not ra.config_ok else b, (), (), detail="model_config unreadable")

    if a == b:
        return Lineage(ASSOC_OK, a, (a,), (), detail="same native session id")

    def _parent_named(row: SessionRow) -> str:
        for key in MARKERS:
            value = row.markers.get(key)
            if isinstance(value, str) and value:
                return value
        return row.parent_session_id or ""

    # The existing S6a reader supplies the bounded, unique forward chain, including multi-hop rotations.
    for root, target in ((b, a), (a, b)):
        lineage = _resolve(con, root)
        if lineage.status == OK and target in lineage.segments:
            return Lineage(ASSOC_OK, target, lineage.segments[:lineage.segments.index(target)+1], (),
                           detail="native compression continuation")
        if lineage.status in (AMBIGUOUS, TRUNCATED):
            return Lineage(lineage.status, root, detail=lineage.detail)

    # The more specific side is the one that names a parent. Its claim is checked, never assumed.
    for child, parent, parent_row in ((ra, b, rb), (rb, a, ra)):
        if child.parent_session_id is None and not any(child.markers.get(k) for k in MARKERS):
            continue
        named = _parent_named(child)
        if named != parent:
            return Lineage(FOREIGN, child.session_id, (), (),
                           detail="continues a different native session")
        if any(child.markers.get(key) == parent for key in MARKERS):
            # a branch, a delegate child or a reset is a DISTINCT native session, not this conversation
            return Lineage(FOREIGN, child.session_id, (), (), detail="branched or delegated sibling")
        if not is_compression_child(child, parent_row):
            return Lineage(UNREADABLE, child.session_id, (), (),
                           detail=f"parented row without a native continuation (end_reason={parent_row.end_reason!r})")
        # This edge alone is insufficient if the bounded S6a snapshot above did not prove the chain.
        return Lineage(UNREADABLE, child.session_id, detail="native continuation chain not proven")

    # Two roots with different ids: this store offers no edge between them.
    return Lineage(UNREADABLE, a, (), (), detail="no native edge between the two sessions")


def _association_snapshot(con: sqlite3.Connection, a: str, b: str) -> Lineage:
    con.execute("BEGIN")  # one consistent, read-only snapshot for both rows
    return _association(con, a, b)


def resolve_association(db_path: "str | Path", run_session_id: str, member_session_id: str) -> Lineage:
    """Proven relation between a run's session and a member's session, read-only and deterministic.

    ``status`` is ``ok`` only when the store proves they are the same native conversation (equal id, or one a
    proven compression continuation of the other); ``foreign`` when one names a different parent or is a
    branch/delegate sibling; otherwise the non-ok read status above. Ids are only carried on ``ok``.
    """
    for value in (run_session_id, member_session_id):
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            return Lineage(MISSING, str(value), detail="no session id")
    a, b = run_session_id.strip(), member_session_id.strip()
    con = open_readonly(db_path)
    if con is None:
        return Lineage(UNREADABLE, a, detail="state.db not readable")
    try:
        return _association_snapshot(con, a, b)
    except (sqlite3.Error, TypeError, ValueError, OverflowError) as exc:
        return Lineage(UNREADABLE, a, detail=f"read failed: {type(exc).__name__}")
    finally:
        con.close()
