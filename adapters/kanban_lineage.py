"""Workstream lineage (hermcp #175, S5): a Kanban card created by a member joins its workstream.

A workstream (#169) is an explicit root one key owns. Its direct members are the exact objects the
caller bound. This module adds ONE inheritance rule on top, and only over native, durable facts:

* the ``created`` row of a card on the Kanban kernel's own board database carries
  ``creator_task_id`` when another card's agent created it (``hermes_cli.kanban_db.create_task``),
  and ``from_decompose_of`` when the card was decomposed out of a root (``kanban_db_graph``);
* a child is linked to a workstream only when every valid source it names resolves to ONE
  workstream, owned by the same key, that has not expired. Ambiguity (two workstreams, two owners)
  leaves the child unlinked.

Nothing else is evidence: no dependency links (``parents``), no title, comment, timestamp, session
or notify subscription. Only the two payload fields above are read, and only from the board the
child row itself lives in, so a parent id on another board never matches.

Inherited members are ordinary ``ws_nodes`` rows (kind ``card``, the canonical board as scope) with
the same owner key, plus the audit columns ``lineage_from`` and ``lineage_via``. The existing
projection (#172), delivery re-authorization (the card's live assignee against the key's kanban
scope) and subscription rules therefore apply to them unchanged. Explicit members are never moved or
re-owned: an inheritance that would touch a row which already exists is a no-op.

Two entry points, both idempotent (``INSERT OR IGNORE`` on the member identity):

* :func:`link_created_row` is called by the Kanban ingestion for each new ``created`` row;
* :func:`reconcile_bound_card` runs when a card is explicitly bound, and walks its native
  descendants (bounded depth and count) so a parent bound after its children still links them.

Bounds: :data:`MAX_DEPTH` levels, :data:`MAX_NODES` cards per walk, :data:`MAX_CANDIDATES` candidate
rows per parent. A walk that hits a bound says so in its log line; the rest stays unlinked.
Failures read as "not linked", never as an error to the caller.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from collections import deque
from typing import Any

log = logging.getLogger("hermcp.events")

VIA_CREATOR = "creator"
VIA_DECOMPOSE = "decompose"
# The native payload fields that name a lineage parent, in fixed precedence order.
_FIELDS = (("creator_task_id", VIA_CREATOR), ("from_decompose_of", VIA_DECOMPOSE))
_CARD_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")

MAX_DEPTH = 8
MAX_NODES = 500
MAX_CANDIDATES = 500


def _json(raw: Any) -> dict | None:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def sources(payload: Any) -> list[tuple[str, str]]:
    """``[(parent_card_id, via)]`` named by one native ``created`` payload, creator first, deduplicated.

    Only the two lineage fields are read. A missing, non-string or malformed value names nothing.
    """
    if not isinstance(payload, dict):
        return []
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for field, via in _FIELDS:
        value = payload.get(field)
        if isinstance(value, str) and _CARD_ID.fullmatch(value) and value not in seen:
            seen.add(value)
            out.append((value, via))
    return out


def _member(db: sqlite3.Connection, board: str, card_id: str) -> sqlite3.Row | None:
    return db.execute(
        "SELECT workstream_id, owner_key_id FROM ws_nodes WHERE kind='card' AND scope=? AND ref=?",
        (board, card_id),
    ).fetchone()


def _resolve(db: sqlite3.Connection, board: str, named: list[tuple[str, str]], now: float):
    """``(workstream_id, owner_key_id, parent, via)`` when the member sources name exactly one workstream.

    An unresolved named source, two workstreams, two owners, an unknown, expired or foreign-owned workstream
    all resolve to None: the child stays unlinked.
    """
    hits = []
    for parent, via in named:
        row = _member(db, board, parent)
        if row is not None:
            hits.append((row["workstream_id"], row["owner_key_id"], parent, via))
    if not hits or len(hits) != len(named):
        # A second unresolved provenance edge must not become an order-dependent claim.
        return None
    if len({h[0] for h in hits}) != 1 or len({h[1] for h in hits}) != 1:
        return None
    ws_id, owner, parent, via = hits[0]
    row = db.execute("SELECT owner_key_id, expires_at FROM workstreams WHERE id=?", (ws_id,)).fetchone()
    if row is None or row["owner_key_id"] != owner or row["expires_at"] < now:
        return None
    return ws_id, owner, parent, via


def _insert(box, db: sqlite3.Connection, board: str, card_id: str, ws_id: str, owner: str,
            parent: str, via: str, now: float) -> bool:
    cur = db.execute(
        "INSERT OR IGNORE INTO ws_nodes(kind, scope, ref, workstream_id, owner_key_id, profile, board, "
        "session_id, session_scope, bound_at, lineage_from, lineage_via) "
        "VALUES ('card', ?, ?, ?, ?, NULL, ?, NULL, NULL, ?, ?, ?)",
        (board, card_id, ws_id, owner, board, now, parent, via),
    )
    if cur.rowcount != 1:
        return False
    # A status/comment may already have been ingested while the root was being bound.
    from . import workstream_events

    workstream_events.replay_card_events(box, db, board=board, card_id=card_id, ws_id=ws_id)
    return True


def _default_inbox():
    from ..settings import load_settings
    from .inbox_store import get_inbox

    return get_inbox(load_settings())


def link_created_row(board: str, card_id: str, payload: Any, *, inbox=None, now: float | None = None) -> bool:
    """Link one new native ``created`` row to its lineage parent's workstream, if it is unambiguous.

    Returns True only when this call inserted the member. Re-delivery of the same row returns False.
    """
    named = [(p, v) for p, v in sources(payload) if p != card_id]
    if not named:
        return False
    now = time.time() if now is None else now
    box = inbox or _default_inbox()
    with box._session() as db:
        db.execute("BEGIN IMMEDIATE")
        if _member(db, board, card_id) is not None:
            return False
        resolved = _resolve(db, board, named, now)
        if resolved is None:
            return False
        ws_id, owner, parent, via = resolved
        return _insert(box, db, board, card_id, ws_id, owner, parent, via, now)


def _native_children(board: str, parent: str) -> tuple[list[tuple[str, dict]], bool] | None:
    """Native ``created`` rows of the board that name ``parent``, as ``(card_id, payload)`` in row order.

    Read-only and bounded. None when the board cannot be read, so the walk stops there (fail closed).
    """
    from . import kanban_events as KE

    db_path = KE.board_db_path(board)
    if db_path is None:
        return None
    try:
        con = KE._connect(db_path)
        try:
            rows = con.execute(
                "SELECT task_id, payload FROM task_events WHERE kind='created' AND "
                "CASE WHEN json_valid(payload) THEN "
                "(json_extract(payload, '$.creator_task_id')=? OR "
                "json_extract(payload, '$.from_decompose_of')=?) ELSE 0 END "
                "ORDER BY id LIMIT ?",
                (parent, parent, MAX_CANDIDATES + 1),
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        log.warning("kanban lineage: board %s unreadable during walk", board)
        return None
    out: list[tuple[str, dict]] = []
    for row in rows[:MAX_CANDIDATES]:
        payload = _json(row["payload"])
        if row["task_id"] == parent or payload is None:
            continue
        if any(p == parent for p, _ in sources(payload)):
            out.append((row["task_id"], payload))
    return out, len(rows) > MAX_CANDIDATES


def reconcile_bound_card(box, board: str, card_id: str, *, now: float | None = None) -> dict[str, int | bool]:
    """Walk the native descendants of a just-bound member and link those that resolve to its workstream.

    Breadth-first, deterministic (row order per level), bounded by :data:`MAX_DEPTH` and :data:`MAX_NODES`.
    A descendant is only traversed when it is a member of the same workstream after the step, so an
    unrelated or explicit root in another workstream stops the walk there. Idempotent: running it again
    links nothing new.
    """
    now = time.time() if now is None else now
    stats: dict[str, int | bool] = {"linked": 0, "truncated": False}
    with box._session() as db:
        root = _member(db, board, card_id)
    if root is None:
        return stats
    ws_id = root["workstream_id"]
    queue: deque[tuple[str, int]] = deque([(card_id, 0)])
    seen = {card_id}
    attempts = 1
    while queue:
        node, depth = queue.popleft()
        if depth >= MAX_DEPTH:
            stats["truncated"] = True
            continue
        result = _native_children(board, node)
        if result is None:
            break
        children, candidates_truncated = result
        stats["truncated"] = stats["truncated"] or candidates_truncated
        for child, payload in children:
            if child in seen:
                continue
            if attempts >= MAX_NODES:
                stats["truncated"] = True
                break
            attempts += 1
            with box._session() as db:
                db.execute("BEGIN IMMEDIATE")
                existing = _member(db, board, child)
                if existing is not None:
                    if existing["workstream_id"] == ws_id:
                        seen.add(child)
                        queue.append((child, depth + 1))
                    continue
                resolved = _resolve(db, board, [(p, v) for p, v in sources(payload) if p != child], now)
                if resolved is None or resolved[0] != ws_id:
                    continue
                _, owner, parent, via = resolved
                if _insert(box, db, board, child, ws_id, owner, parent, via, now):
                    stats["linked"] += 1
                    seen.add(child)
                    queue.append((child, depth + 1))
    if stats["linked"] or stats["truncated"]:
        log.info("kanban lineage: %s linked=%s truncated=%s", card_id, stats["linked"], stats["truncated"])
    return stats
