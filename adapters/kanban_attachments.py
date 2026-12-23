"""Kanban task attachments: one discovery count and one strictly inert, bounded text read.

Native layout (``hermes_cli/kanban_db.py``), read-only here:

  * board DB: ``_board_dbs(board)`` in ``adapters/kanban_scope.py`` (``<home>/kanban.db`` for the
    default board, ``<home>/kanban/boards/<slug>/kanban.db`` otherwise);
  * blob root: ``<home>/kanban/attachments`` for the default board, else
    ``<home>/kanban/boards/<slug>/attachments``; per task ``<root>/<task_id>/<filename>``;
  * table ``task_attachments(id, task_id, filename, stored_path, content_type, size, uploaded_by,
    created_at)``, ``stored_path`` absolute, ``content_type`` often NULL.

Nothing here writes, follows a symlink or trusts an input path or a declared MIME type. The board is
resolved exactly once from the native board list (fail closed), the task's ownership is checked with
that resolved slug, the readability verdict comes from the file name and the declared type *before*
any byte is touched, and only then is a regular file inside the task's own attachment directory
opened with ``O_NOFOLLOW`` and read, at most ``TEXT_MAX_BYTES``, strictly UTF-8. The text is redacted
as a whole before paging, so a secret cannot be split across a page boundary.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from pathlib import Path
from typing import Any

from .. import meta
from ..redact import Label, redact_text
from ..registry import ToolError
from ..settings import hermes_home
from .common import cli_json
from .kanban_scope import _board_dbs

MAX_ITEMS = 20                       # items `kanban_show` lists; the rest only via the ids it names
NAME_MAX = 200                       # native write cap on a sanitised file name
TEXT_MAX_BYTES = 2 * 1024 * 1024     # the largest file read at all
DEFAULT_LIMIT = 8000                 # characters per page
MAX_LIMIT = 16000
NEXT_STEP = "use kanban_attachment_read with attachment_id"

#: extension -> text family (the allowlist; everything else is metadata-only)
TEXT_EXT = {"md": "markdown", "markdown": "markdown", "txt": "plain", "log": "plain", "json": "json",
            "jsonl": "json", "csv": "csv", "tsv": "tsv", "yaml": "yaml", "yml": "yaml", "toml": "toml"}
#: scripts and executables: readable text in principle, but the owner decides later — not supported now
DEFERRED_EXT = {"py", "sh", "bash", "zsh", "rb", "pl", "php", "js", "mjs", "cjs", "ts", "lua", "ps1",
                "bat", "cmd", "awk", "sed"}
#: every other family, mapped to the category its `unsupported_type:` reason names
UNSUPPORTED_EXT = {
    **{e: "archive" for e in ("zip", "gz", "tgz", "tar", "bz2", "xz", "7z", "rar")},
    **{e: "markup" for e in ("html", "htm", "svg", "xml")},
    "pdf": "pdf",
    **{e: "office" for e in ("doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods", "odp", "rtf")},
    **{e: "image" for e in ("png", "jpg", "jpeg", "gif", "webp", "bmp", "heic", "ico", "tif", "tiff")},
    **{e: "audio" for e in ("mp3", "wav", "ogg", "flac", "m4a", "aac", "opus")},
    **{e: "video" for e in ("mp4", "mov", "mkv", "avi", "webm", "m4v")},
    **{e: "executable" for e in ("exe", "dll", "so", "bin", "dylib", "app", "msi", "deb", "rpm", "jar")},
}
#: declared content type -> family it claims (absent = not a text type at all)
TYPE_FAMILY = {"text/plain": "plain", "text/markdown": "markdown", "text/x-markdown": "markdown",
               "text/x-log": "plain", "text/csv": "csv", "text/tab-separated-values": "tsv",
               "text/json": "json", "application/json": "json", "application/x-ndjson": "json",
               "text/yaml": "yaml", "text/x-yaml": "yaml", "application/yaml": "yaml",
               "application/x-yaml": "yaml", "application/toml": "toml"}
#: families a declaration may use for ANY text extension ("text/plain" lies about nothing)
GENERIC_FAMILIES = {"plain"}

_C0 = {c for c in range(0x20) if c not in (0x09, 0x0A, 0x0D)}
_MAGIC = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"%PDF", b"PK\x03\x04", b"\x1f\x8b",
          b"\x7fELF", b"MZ", b"RIFF")


class Unavailable(Exception):
    """Attachments cannot be determined for this board; `reason` is short and never a host path."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# -- board ---------------------------------------------------------------------------------------
def resolve_board(board: str | None) -> str:
    """The canonical native board slug, resolved exactly once per call. Fails closed.

    An explicit slug must be one the native board list reports; without one, the single board that
    list marks as current is used. No input is ever treated as a path.
    """
    try:
        listed = cli_json(["kanban", "boards", "list", "--json"], None, 30)
    except Exception as exc:  # noqa: BLE001 - any failure to list means the board is unknown
        raise ToolError("board_unresolved", f"the native board list is unavailable ({type(exc).__name__}); "
                                            "no attachment data returned") from exc
    rows = listed if isinstance(listed, list) else (listed or {}).get("boards", [])
    slugs = {r.get("slug"): r for r in rows if isinstance(r, dict) and r.get("slug")}
    if board:
        if board not in slugs:
            raise ToolError("board_unresolved", f"board {board!r} is not a native, non-archived board; "
                                                "no attachment data returned")
        return board
    current = [s for s, r in slugs.items() if r.get("is_current") is True]
    if len(current) != 1:
        raise ToolError("board_unresolved", "the native board list does not name exactly one current board; "
                                            "pass board explicitly. No attachment data returned.")
    return current[0]


def attachments_root(board: str) -> Path:
    """The directory holding every task's attachments on `board`."""
    base = hermes_home() / "kanban"
    return base / "attachments" if board == "default" else base / "boards" / board / "attachments"


def _task_root(board: str, task_id: str) -> Path | None:
    """`<attachments root>/<task_id>`, or None when the task id is not a plain path component."""
    if not task_id or task_id in (".", "..") or "/" in task_id or "\\" in task_id:
        return None
    return attachments_root(board) / task_id


def _connect(board: str) -> tuple[sqlite3.Connection | None, str | None]:
    """A read-only connection to the board DB, or (None, short reason)."""
    db = _board_dbs(board)[0]
    if not db.is_file():
        return None, "db_missing"
    try:
        meta.note_file(db)
        return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5), None
    except sqlite3.Error:
        return None, "db_unreadable"


# -- discovery (list / show): counts only, never a byte of content -------------------------------
def counts(board: str, task_ids: list[str]) -> dict[str, int]:
    """{task_id: attachment count} for the ids, with ONE grouped read-only query (ids chunked <=100).

    A task without rows is absent from the answer, which is a real 0 because the query succeeded.
    Raises `Unavailable` when the board DB cannot answer — callers omit the field rather than fake a 0.
    """
    ids = [str(t) for t in task_ids if t not in (None, "")]
    if not ids:
        return {}
    con, why = _connect(board)
    if con is None:
        raise Unavailable(why or "db_unreadable")
    out: dict[str, int] = {}
    try:
        for i in range(0, len(ids), 100):
            chunk = ids[i:i + 100]
            placeholders = ",".join("?" * len(chunk))
            rows = con.execute(f"SELECT task_id, COUNT(*) FROM task_attachments "
                               f"WHERE task_id IN ({placeholders}) GROUP BY task_id", chunk).fetchall()
            for task_id, n in rows:
                out[str(task_id)] = int(n)
    except sqlite3.Error as exc:
        raise Unavailable("query_failed") from exc
    finally:
        con.close()
    return out


def summary(board: str, task_id: str) -> dict[str, Any]:
    """The `attachments` block of `kanban_show`: count, up to MAX_ITEMS id/name/size hints, no content."""
    con, why = _connect(board)
    if con is None:
        raise Unavailable(why or "db_unreadable")
    try:
        total = con.execute("SELECT COUNT(*) FROM task_attachments WHERE task_id=?", (task_id,)).fetchone()[0]
        rows = con.execute("SELECT id, filename, content_type, size FROM task_attachments WHERE task_id=? "
                           "ORDER BY id LIMIT ?", (task_id, MAX_ITEMS)).fetchall()
    except sqlite3.Error as exc:
        raise Unavailable("query_failed") from exc
    finally:
        con.close()
    items = []
    for item_id, filename, content_type, size in rows:
        name = clean_name(filename)
        readable, _ = classify(name, content_type)
        items.append({"id": int(item_id), "name": name, "content_type": content_type or None,
                      "size": int(size or 0), "read_status": "provisional",
                      "hint": "text" if readable else "metadata_only"})
    return {"count": int(total), "truncated": int(total) > len(items), "items": items, "next_step": NEXT_STEP}


# -- the one read --------------------------------------------------------------------------------
def read_attachment(board: str, task_id: str, attachment_id: int, offset: int = 0,
                    limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """The metadata verdict of one attachment, and a page of its text when (and only when) that is safe."""
    row = _row(board, task_id, int(attachment_id))
    name = clean_name(row["filename"])
    ctype = row["content_type"] or None
    db_size = int(row["size"] or 0)
    item_id = int(row["id"])

    def metadata_only(reason: str, size: int | None = None) -> dict[str, Any]:
        return {"readable": False, "reason": reason, "name": name, "content_type": ctype,
                "size": db_size if size is None else int(size), "id": item_id}

    # (d) metadata first: a verdict from the name and the declared type, before any file access
    readable, reason = classify(name, ctype)
    if not readable:
        return metadata_only(reason or "unsupported_type:unknown")

    # (e) containment and file checks, still without reading a byte
    target, why = _contained(board, task_id, row["stored_path"])
    if target is None:
        return metadata_only(why or "unsafe_path")
    st, why = _stat_regular(target)
    if st is None:
        return metadata_only(why or "missing_file")
    if db_size > TEXT_MAX_BYTES or st.st_size > TEXT_MAX_BYTES:
        return metadata_only("too_large", max(db_size, st.st_size))

    # (f) only now read, at most cap+1 bytes
    raw, why = _read_regular(target, st)
    if raw is None:
        return metadata_only(why or "unsafe_path", st.st_size)
    text, why = _decoded(raw)
    if text is None:
        return metadata_only(why or "binary_content", len(raw))

    redacted = redact_text(text)                     # the WHOLE text: a secret cannot straddle a page
    total = len(redacted)
    if offset > total:
        raise ToolError("invalid_arguments", f"offset {offset} is past the end of the redacted text "
                                            f"({total} characters)")
    limit = max(1, min(int(limit), MAX_LIMIT))
    page = redacted[offset:offset + limit]
    next_offset = offset + len(page)
    return {"readable": True, "kind": "text", "encoding": "utf-8", "content_type": ctype, "name": name,
            "size": len(raw), "total_chars": total, "offset": offset, "returned_chars": len(page),
            "next_offset": next_offset if next_offset < total else None, "truncated": next_offset < total,
            # a content hash is an identifier, not a credential: redact.Label keeps it readable
            "change_token": Label(hashlib.sha256(raw).hexdigest()), "text": page}


def _row(board: str, task_id: str, attachment_id: int) -> sqlite3.Row:
    """The attachment row, or the SAME not_found error for a wrong task and for a missing id."""
    con, _why = _connect(board)
    if con is None:
        raise ToolError("not_found", "no attachment with this id on this task")
    con.row_factory = sqlite3.Row
    try:
        row = con.execute("SELECT * FROM task_attachments WHERE id=? AND task_id=?",
                          (attachment_id, task_id)).fetchone()
    except sqlite3.Error:
        row = None
    finally:
        con.close()
    if row is None:
        raise ToolError("not_found", "no attachment with this id on this task")
    return row


# -- type policy ---------------------------------------------------------------------------------
def clean_name(filename: Any) -> str:
    """The basename, control characters stripped, redacted, at most NAME_MAX characters."""
    base = os.path.basename(str(filename or "").replace("\\", "/"))
    base = "".join(ch for ch in base if ch >= " " and ch != "\x7f")
    return redact_text(base)[:NAME_MAX]


def _ext(name: str) -> str:
    return os.path.splitext(name)[1].lower().lstrip(".")


def _family(content_type: str | None) -> str | None:
    """The text family a declared content type names, or None when it is not a text type."""
    ct = (content_type or "").split(";")[0].strip().lower()
    if not ct:
        return None
    if ct in TYPE_FAMILY:
        return TYPE_FAMILY[ct]
    if ct.startswith("text/"):
        return ct[5:]
    return None


def classify(name: str, content_type: str | None = None) -> tuple[bool, str | None]:
    """(readable, reason) from the NAME and the DECLARED type only. Default-deny.

    The verdict is provisional until the read: `kanban_attachment_read` is the only place that sees
    the bytes, and it repeats this check before opening anything.
    """
    ext = _ext(name)
    if ext in DEFERRED_EXT:
        return False, "deferred_type_decision"
    family = TEXT_EXT.get(ext)
    if family is None:
        return False, f"unsupported_type:{UNSUPPORTED_EXT.get(ext, 'unknown')}"
    if content_type:
        declared = _family(content_type)
        if declared is None or (declared != family and declared not in GENERIC_FAMILIES):
            return False, "type_mismatch"                # a lying or non-text declaration
    return True, None


# -- filesystem ----------------------------------------------------------------------------------
def _contained(board: str, task_id: str, stored_path: Any) -> tuple[str | None, str | None]:
    """(stored path, None) when it resolves into `<root>/<task_id>`, else (None, reason)."""
    path = str(stored_path or "")
    if not path or not os.path.isabs(path):
        return None, "unsafe_path"
    root = _task_root(board, task_id)
    if root is None:
        return None, "unsafe_path"
    try:
        want = os.path.realpath(root)
        real = os.path.realpath(path)
    except (OSError, ValueError):
        return None, "unsafe_path"
    if os.path.dirname(real) != want:
        return None, "unsafe_path"                       # traversal, symlink out, or another task's file
    return path, None


def _stat_regular(path: str) -> tuple[os.stat_result | None, str | None]:
    """lstat of `path`: nothing but a regular, singly-linked, non-symlink file passes."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, "missing_file"
    except OSError:
        return None, "unsafe_path"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None, "unsafe_path"
    if st.st_nlink > 1:
        return None, "unsafe_file"
    return st, None


def _read_regular(path: str, st: os.stat_result) -> tuple[bytes | None, str | None]:
    """Read at most TEXT_MAX_BYTES+1 from the same inode `_stat_regular` saw, never through a symlink."""
    flags = os.O_RDONLY | (getattr(os, "O_NOFOLLOW", 0) or 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None, "missing_file"
    except OSError:
        return None, "unsafe_path"
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_dev != st.st_dev or fst.st_ino != st.st_ino:
            return None, "unsafe_path"
        if fst.st_nlink > 1:
            return None, "unsafe_file"
        chunks, got = [], 0
        while got <= TEXT_MAX_BYTES:
            chunk = os.read(fd, min(65536, TEXT_MAX_BYTES + 1 - got))
            if not chunk:
                break
            chunks.append(chunk)
            got += len(chunk)
        raw = b"".join(chunks)
    except OSError:
        return None, "unsafe_path"
    finally:
        os.close(fd)
    if len(raw) > TEXT_MAX_BYTES:
        return None, "too_large"
    return raw, None


def _decoded(raw: bytes) -> tuple[str | None, str | None]:
    """(text, None) for strict UTF-8 without binary magic or C0 controls, else (None, reason)."""
    if raw.startswith(_MAGIC):
        return None, "binary_content"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, "binary_content"
    if text.startswith("\ufeff"):
        text = text[1:]
    if any(ord(ch) in _C0 for ch in text):
        return None, "binary_content"
    return text, None
