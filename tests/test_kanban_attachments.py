"""Kanban attachments (#166): discovery counts, the inert bounded text read and its containment rules.

Synthetic data only: a fake native layout (`kanban.db` + `kanban/attachments/<task>/...`) inside the
`home` fixture, and the native board list patched, so no Hermes CLI, no real board and no real user
attachment is ever touched.
"""
import builtins
import hashlib
import json
import os
import sqlite3
from pathlib import Path

import pytest

from hermcp.redact import redact_text
from hermcp.registry import Principal
from hermcp.scopes import Scopes
from hermcp.settings import load_settings

SECRET = "sk-" + "A" * 40          # the shape redact.py knows: sk- + 16+ characters, uppercase => masked


# -- a synthetic native board ---------------------------------------------------------------
class Board:
    """One board's DB and blob root, in the native layout, appended row by row."""

    def __init__(self, home, slug):
        self.slug = slug
        self.db = home / "kanban.db" if slug == "default" else home / "kanban" / "boards" / slug / "kanban.db"
        self.root = (home / "kanban" / "attachments" if slug == "default"
                     else home / "kanban" / "boards" / slug / "attachments")
        self.tasks = []
        self.attachments = []
        self.next_id = 1

    def _save(self):
        self.db.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT,"
                    " assignee TEXT, priority INTEGER, created_at INTEGER)")
        con.execute("CREATE TABLE IF NOT EXISTS task_attachments (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    " task_id TEXT, filename TEXT, stored_path TEXT, content_type TEXT, size INTEGER,"
                    " uploaded_by TEXT, created_at INTEGER)")
        con.executemany("INSERT OR REPLACE INTO tasks VALUES (?,?,?,?,?,?)", self.tasks)
        con.executemany("INSERT OR REPLACE INTO task_attachments (id, task_id, filename, stored_path,"
                        " content_type, size, uploaded_by, created_at) VALUES (?,?,?,?,?,?,?,?)", self.attachments)
        con.commit()
        con.close()
        return self

    def task(self, task_id, assignee="developer", status="ready"):
        self.tasks.append((task_id, f"task {task_id}", status, assignee, 0, 1_700_000_000))
        return self._save()

    def attach(self, task_id, name, stored_path, content_type=None, size=0):
        item_id = self.next_id
        self.next_id += 1
        self.attachments.append((item_id, task_id, name, str(stored_path), content_type, size, None, 1_700_000_000))
        self._save()
        return item_id

    def file(self, task_id, name, data=b"", content_type=None, size=None):
        """A real blob under `<root>/<task>/<name>` plus its row (the native write, minus the HTTP layer)."""
        path = self.root / task_id / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return self.attach(task_id, name, path, content_type, len(data) if size is None else size)


@pytest.fixture()
def kb(home, monkeypatch):
    from hermcp.adapters import kanban_attachments as KA
    from hermcp.tools import kanban, load_all

    state = {"current": "default", "slugs": ["default"]}

    def board_list(_argv, _profile=None, _timeout=30.0):
        return [{"slug": s, "is_current": s == state["current"], "archived": False} for s in state["slugs"]]

    monkeypatch.setattr(KA, "cli_json", board_list)      # the native board list, no CLI

    boards = {}

    def board(slug="default"):
        if slug not in boards:
            boards[slug] = Board(home, slug)
            if slug not in state["slugs"]:
                state["slugs"].append(slug)
        return boards[slug]

    def cli(argv, _profile=None, _timeout=30.0):
        cur = board(state["current"])
        if "show" in argv:
            tid = argv[argv.index("show") + 1]
            row = next((t for t in cur.tasks if t[0] == tid), None)
            return {"task": {"id": tid, "status": row[2] if row else None}, "parents": [], "children": []}
        who = argv[argv.index("--assignee") + 1] if "--assignee" in argv else None
        return [{"id": t[0], "title": t[1], "status": t[2], "assignee": t[3], "priority": t[4],
                 "created_at": t[5]} for t in cur.tasks if who is None or t[3] == who]

    monkeypatch.setattr(kanban, "cli_json", cli)

    st = load_settings({"HERMES_HOME": str(home)})
    reg = load_all()
    people = {"adm": Principal("adm", "adm", Scopes(access="admin")),
              "dev": Principal("dev", "dev", Scopes(access="read", profiles=["developer"])),
              "res": Principal("res", "res", Scopes(access="read", profiles=["researcher"]))}

    def call(who, tool, /, **args):
        return reg.invoke(tool, args, people[who], st, None)

    def ok(who, tool, /, **args):
        r = call(who, tool, **args)
        assert r["ok"], r
        return r["result"]

    def deny(who, tool, /, **args):
        r = call(who, tool, **args)
        assert not r["ok"], r
        return r["error"]["code"]

    box = board("default")
    box.call, box.ok, box.deny, box.board, box.state, box.home = call, ok, deny, board, state, home
    return box


def _no_reads(monkeypatch):
    """Make any Python-level file read fail loudly, so 'discovery never reads content' is provable."""
    def boom(*_a, **_k):
        raise AssertionError("an attachment file was read during discovery")
    monkeypatch.setattr(builtins, "open", boom)
    monkeypatch.setattr(Path, "read_bytes", boom)


def _spy_open(monkeypatch):
    """Record every path opened through `os.open` (the adapter's only read path)."""
    seen = []
    real = os.open

    def spy(path, flags, *a, **kw):
        seen.append(os.path.realpath(str(path)))
        return real(path, flags, *a, **kw)
    monkeypatch.setattr(os, "open", spy)
    return seen


# ---- discovery: kanban_list / kanban_show ---------------------------------------------------
def test_no_attachments_counts_zero_without_reading_anything(kb, monkeypatch):
    kb.task("t_own000001")
    _no_reads(monkeypatch)
    rows = kb.ok("adm", "kanban_list")["tasks"]
    assert [(r["id"], r["attachment_count"]) for r in rows] == [("t_own000001", 0)]
    shown = kb.ok("adm", "kanban_show", task_id="t_own000001", log_lines=0)
    assert shown["attachments"]["count"] == 0 and shown["attachments"]["items"] == []
    assert shown["attachments"]["truncated"] is False
    assert shown["attachments"]["next_step"] == "use kanban_attachment_read with attachment_id"


def test_list_counts_are_exact_and_show_lists_hints_up_to_20(kb):
    kb.task("t_own000001")
    kb.file("t_own000001", "a.md", b"# a")
    kb.file("t_own000001", "b.txt", b"b")
    kb.task("t_other0002", assignee="researcher")
    kb.file("t_other0002", "c.json", b"{}", content_type="application/json")
    rows = {r["id"]: r["attachment_count"] for r in kb.ok("adm", "kanban_list", include="all")["tasks"]}
    assert rows == {"t_own000001": 2, "t_other0002": 1}
    shown = kb.ok("adm", "kanban_show", task_id="t_own000001", log_lines=0)["attachments"]
    assert shown["count"] == 2 and [i["name"] for i in shown["items"]] == ["a.md", "b.txt"]
    assert [i["hint"] for i in shown["items"]] == ["text", "text"]
    assert all(i["read_status"] == "provisional" for i in shown["items"])
    assert [i["id"] for i in shown["items"]] == [1, 2] and shown["items"][1]["content_type"] is None
    kb.file("t_own000001", "c.png", b"\x89PNG", content_type="image/png")
    again = kb.ok("adm", "kanban_show", task_id="t_own000001", log_lines=0)["attachments"]
    assert again["items"][2]["hint"] == "metadata_only"


def test_show_truncates_its_item_list_at_20(kb):
    kb.task("t_own000001")
    for i in range(25):
        kb.file("t_own000001", f"file{i:02d}.md", b"x")
    shown = kb.ok("adm", "kanban_show", task_id="t_own000001", log_lines=0)["attachments"]
    assert shown["count"] == 25 and len(shown["items"]) == 20 and shown["truncated"] is True
    assert shown["items"][0]["id"] == 1 and shown["items"][-1]["id"] == 20


def test_list_annotates_only_the_returned_page(kb):
    for i in range(3):
        kb.task(f"t_own00000{i}")
        kb.file(f"t_own00000{i}", "notes.md", b"n")
    page = kb.ok("adm", "kanban_list", include="all", limit=1)
    assert len(page["tasks"]) == 1 and page["tasks"][0]["attachment_count"] == 1
    assert page["truncated"] is True and "attachment_count_unavailable" not in page


def test_unreadable_board_db_omits_the_count_and_says_why(kb, monkeypatch):
    kb.task("t_own000001")
    from hermcp.adapters import kanban_attachments as KA
    monkeypatch.setattr(KA, "_board_dbs", lambda _board: [kb.home / "kanban" / "missing.db"])
    listed = kb.ok("adm", "kanban_list")
    assert "attachment_count" not in listed["tasks"][0]
    assert listed["attachment_count_unavailable"] == "db_missing"
    shown = kb.ok("adm", "kanban_show", task_id="t_own000001", log_lines=0)
    assert "attachments" not in shown and shown["attachments_unavailable"] == "db_missing"


def test_board_given_as_a_path_is_rejected_by_the_schema(kb):
    kb.task("t_own000001")
    assert kb.deny("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=1,
                   board="../../etc") == "invalid_arguments"
    assert kb.deny("adm", "kanban_list", board="/etc/passwd") == "invalid_arguments"


def test_unknown_board_slug_fails_closed(kb):
    kb.task("t_own000001")
    assert kb.deny("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=1,
                   board="nosuchboard") == "board_unresolved"
    shown = kb.ok("adm", "kanban_show", task_id="t_own000001", board="nosuchboard", log_lines=0)
    assert "attachments" not in shown and shown["attachments_unavailable"] == "board_unresolved"


def test_the_other_board_uses_its_own_db_and_blob_root(kb):
    other = kb.board("other")
    other.task("t_oth000001")
    other.file("t_oth000001", "n.md", b"other board note")
    kb.task("t_own000001")
    kb.file("t_own000001", "n.md", b"default board note")
    kb.state["current"] = "other"
    listed = kb.ok("adm", "kanban_list")
    assert {r["id"]: r["attachment_count"] for r in listed["tasks"]} == {"t_oth000001": 1}
    read = kb.ok("adm", "kanban_attachment_read", task_id="t_oth000001", attachment_id=1, board="other")
    assert read["text"] == "other board note"


# ---- authorization ---------------------------------------------------------------------------
def test_restricted_key_cannot_reach_a_foreign_card(kb):
    kb.task("t_own000001")
    mine = kb.file("t_own000001", "notes.md", b"mine")
    kb.task("t_other0002", assignee="researcher")
    theirs = kb.file("t_other0002", "notes.md", b"theirs")
    assert kb.ok("dev", "kanban_attachment_read", task_id="t_own000001", attachment_id=mine)["text"] == "mine"
    assert kb.ok("res", "kanban_attachment_read", task_id="t_other0002", attachment_id=theirs)["text"] == "theirs"
    assert kb.deny("res", "kanban_show", task_id="t_own000001", log_lines=0) == "forbidden"
    assert kb.deny("res", "kanban_attachment_read", task_id="t_own000001", attachment_id=mine) == "forbidden"
    assert [r["id"] for r in kb.ok("res", "kanban_list")["tasks"]] == ["t_other0002"]


# ---- the read: metadata policy ---------------------------------------------------------------
def test_null_content_type_on_a_text_file_is_readable(kb):
    kb.task("t_own000001")
    item = kb.file("t_own000001", "notes.md", b"hello notes")
    r = kb.ok("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=item)
    assert r["readable"] is True and r["kind"] == "text" and r["encoding"] == "utf-8"
    assert r["text"] == "hello notes" and r["content_type"] is None and r["name"] == "notes.md"
    assert (r["offset"], r["returned_chars"], r["total_chars"]) == (0, 11, 11)
    assert r["next_offset"] is None and r["truncated"] is False and r["size"] == 11
    raw = (kb.root / "t_own000001" / "notes.md").read_bytes()
    assert str(r["change_token"]) == hashlib.sha256(raw).hexdigest()


def test_type_policy_is_default_deny(kb):
    from hermcp.adapters.kanban_attachments import classify

    assert classify("notes.md", None) == (True, None)
    assert classify("notes.md", "text/markdown") == (True, None)
    assert classify("notes.md", "image/png") == (False, "type_mismatch")            # a lying MIME type
    assert classify("data.json", "text/markdown") == (False, "type_mismatch")
    assert classify("pic.png", "text/plain") == (False, "unsupported_type:image")
    assert classify("run.py", "text/plain") == (False, "deferred_type_decision")
    assert classify("deploy.sh", None) == (False, "deferred_type_decision")
    assert classify("bundle.zip", None) == (False, "unsupported_type:archive")
    assert classify("page.html", None) == (False, "unsupported_type:markup")
    assert classify("report.pdf", None) == (False, "unsupported_type:pdf")
    assert classify("mystery", None) == (False, "unsupported_type:unknown")
    kb.task("t_own000001")
    item = kb.file("t_own000001", "notes.md", b"# notes", content_type="image/png")
    r = kb.ok("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=item)
    assert {k: r[k] for k in ("readable", "reason", "name", "content_type", "size", "id")} == {
        "readable": False, "reason": "type_mismatch", "name": "notes.md",
        "content_type": "image/png", "size": 7, "id": item}
    assert "text" not in r and "offset" not in r and "next_offset" not in r


def test_binary_disguised_as_text_is_refused(kb):
    kb.task("t_own000001")
    ids = [kb.file("t_own000001", "nul.md", b"a\x00b"),
           kb.file("t_own000001", "png.md", b"\x89PNG\r\n\x1a\n" + b"x" * 20),
           kb.file("t_own000001", "latin.md", b"caf\xe9"),
           kb.file("t_own000001", "utf8.txt", "café".encode())]
    for item in ids[:3]:
        r = kb.ok("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=item)
        assert r["readable"] is False and r["reason"] == "binary_content", r
        assert "text" not in r and "change_token" not in r
    assert kb.ok("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=ids[3])["text"] == "café"


# ---- containment -----------------------------------------------------------------------------
def test_traversal_out_of_the_task_root_is_refused_and_never_opened(kb, monkeypatch):
    kb.task("t_own000001")
    outside = kb.home / "kanban" / "secret.md"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_bytes(b"outside secret")
    item = kb.attach("t_own000001", "secret.md",
                     kb.root / "t_own000001" / ".." / ".." / "secret.md", size=14)
    seen = _spy_open(monkeypatch)
    r = kb.ok("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=item)
    assert r["readable"] is False and r["reason"] == "unsafe_path" and "text" not in r
    assert os.path.realpath(str(outside)) not in seen


def test_symlinks_are_never_followed(kb, monkeypatch):
    kb.task("t_own000001")
    root = kb.root / "t_own000001"
    root.mkdir(parents=True, exist_ok=True)
    inside = root / "real.md"
    inside.write_bytes(b"inside")
    link_in = root / "link.md"
    os.symlink(inside, link_in)
    outside = kb.home / "outside.md"
    outside.write_bytes(b"outside")
    link_out = root / "out.md"
    os.symlink(outside, link_out)
    inner = kb.attach("t_own000001", "link.md", link_in, size=6)
    outer = kb.attach("t_own000001", "out.md", link_out, size=7)
    seen = _spy_open(monkeypatch)
    for item in (inner, outer):
        r = kb.ok("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=item)
        assert r["readable"] is False and r["reason"] == "unsafe_path", r
        assert "text" not in r
    assert os.path.realpath(str(outside)) not in seen


def test_hardlinked_file_is_refused(kb):
    kb.task("t_own000001")
    root = kb.root / "t_own000001"
    root.mkdir(parents=True, exist_ok=True)
    real = root / "real.md"
    real.write_bytes(b"linked")
    os.link(real, root / "second.md")
    item = kb.attach("t_own000001", "real.md", real, size=6)
    r = kb.ok("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=item)
    assert r["readable"] is False and r["reason"] == "unsafe_file" and "text" not in r


def test_missing_file_and_a_relative_stored_path(kb):
    kb.task("t_own000001")
    gone = kb.attach("t_own000001", "gone.md", kb.root / "t_own000001" / "gone.md", size=4)
    assert kb.ok("adm", "kanban_attachment_read", task_id="t_own000001",
                 attachment_id=gone)["reason"] == "missing_file"
    rel = kb.attach("t_own000001", "rel.md", "kanban/attachments/t_own000001/rel.md", size=4)
    assert kb.ok("adm", "kanban_attachment_read", task_id="t_own000001",
                 attachment_id=rel)["reason"] == "unsafe_path"


def test_wrong_task_or_missing_id_is_the_same_not_found(kb):
    kb.task("t_own000001")
    item = kb.file("t_own000001", "notes.md", b"mine")
    kb.task("t_other0002", assignee="researcher")
    wrong = kb.deny("adm", "kanban_attachment_read", task_id="t_other0002", attachment_id=item)
    missing = kb.deny("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=99)
    assert wrong == missing == "not_found"


# ---- paging, redaction, size ------------------------------------------------------------------
def test_redaction_happens_before_paging(kb):
    kb.task("t_own000001")
    text = "x" * 7990 + " " + SECRET + " " + "y" * 9000
    item = kb.file("t_own000001", "big.md", text.encode())
    whole = redact_text(text)
    p1 = kb.ok("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=item)
    assert p1["total_chars"] == len(whole) and p1["returned_chars"] == 8000 and p1["truncated"] is True
    assert p1["next_offset"] == 8000 and p1["text"] == whole[:8000]
    p2 = kb.ok("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=item,
               offset=p1["next_offset"])
    assert p2["text"] == whole[8000:16000] and p2["offset"] == 8000
    assert SECRET not in p1["text"] + p2["text"] and "[redacted]" in p1["text"] + p2["text"]
    assert str(p1["change_token"]) == hashlib.sha256(text.encode()).hexdigest()
    assert kb.deny("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=item,
                   limit=16001) == "invalid_arguments"                     # schema maximum is 16000
    assert kb.deny("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=item,
                   offset=len(whole) + 1) == "invalid_arguments"
    end = kb.ok("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=item, offset=len(whole))
    assert end["text"] == "" and end["next_offset"] is None and end["truncated"] is False


def test_empty_file_is_readable_with_zero_characters(kb):
    kb.task("t_own000001")
    item = kb.file("t_own000001", "empty.txt", b"")
    r = kb.ok("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=item)
    assert r["readable"] is True and r["total_chars"] == 0 and r["text"] == "" and r["next_offset"] is None


def test_size_cap_is_two_mebibytes(kb):
    kb.task("t_own000001")
    over = kb.file("t_own000001", "over.txt", b"a" * (2 * 1024 * 1024 + 1))
    r = kb.ok("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=over)
    assert r["readable"] is False and r["reason"] == "too_large" and "text" not in r
    assert r["size"] == 2 * 1024 * 1024 + 1
    exact = kb.file("t_own000001", "exact.txt", b"a" * (2 * 1024 * 1024))
    ok = kb.ok("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=exact, limit=10)
    assert ok["readable"] is True and ok["total_chars"] == 2 * 1024 * 1024 and ok["returned_chars"] == 10


def test_no_response_carries_a_host_path(kb):
    kb.task("t_own000001")
    kb.file("t_own000001", "notes.md", b"hello")
    stored = str(kb.root / "t_own000001" / "notes.md")
    for result in (kb.ok("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=1),
                   kb.ok("adm", "kanban_show", task_id="t_own000001", log_lines=0),
                   kb.ok("adm", "kanban_list")):
        text = json.dumps(result)
        assert stored not in text and str(kb.root) not in text


# ---- review correction: descriptor containment and one resolved board ------------------------
@pytest.mark.parametrize("which", ["task", "attachments", "kanban"])
def test_symlink_in_any_directory_component_fails_closed(kb, which):
    kb.task("t_own000001")
    item = kb.file("t_own000001", "notes.md", b"real notes")
    if which == "task":
        alt = kb.home / "alt_task"
        os.rename(kb.root / "t_own000001", alt)
        os.symlink(alt, kb.root / "t_own000001")
    elif which == "attachments":
        alt = kb.home / "alt_attachments"
        os.rename(kb.root, alt)
        os.symlink(alt, kb.root)
    else:
        alt = kb.home / "alt_kanban"
        os.rename(kb.home / "kanban", alt)
        os.symlink(alt, kb.home / "kanban")
    r = kb.ok("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=item)
    assert r["readable"] is False and r["reason"] == "unsafe_path" and "text" not in r
    assert "real notes" not in json.dumps(r)


def test_directory_substituted_between_check_and_open_fails_closed(kb, monkeypatch):
    kb.task("t_own000001")
    item = kb.file("t_own000001", "notes.md", b"validated")
    root = kb.root / "t_own000001"
    outside = kb.home / "outside_dir"
    outside.mkdir()
    (outside / "notes.md").write_bytes(b"OUTSIDE SECRET CONTENT")
    real_open = os.open
    swapped = []

    def swap_then_open(path, flags, *a, **kw):
        # the moment after the task directory was verified and before the leaf is opened
        if path == "notes.md" and kw.get("dir_fd") is not None and not swapped:
            swapped.append(True)
            os.rename(root, kb.home / "moved_task")
            os.symlink(outside, root)
        return real_open(path, flags, *a, **kw)

    monkeypatch.setattr(os, "open", swap_then_open)
    r = kb.ok("adm", "kanban_attachment_read", task_id="t_own000001", attachment_id=item)
    assert swapped
    assert r["readable"] is False and r["reason"] == "unsafe_path" and "text" not in r
    assert "OUTSIDE SECRET" not in json.dumps(r)


def test_show_uses_one_resolved_board_for_check_cli_and_log(kb, monkeypatch):
    from hermcp.adapters import kanban_attachments as KA
    from hermcp.tools import kanban
    other = kb.board("other")
    other.task("t_d0b00001", assignee="researcher")
    other.file("t_d0b00001", "o.md", b"other board")
    kb.task("t_d0b00001", assignee="developer")
    kb.file("t_d0b00001", "d.md", b"default board")
    seen = []
    real_cli = kanban.cli_json

    def spy(argv, *a, **k):
        seen.append(list(argv))
        return real_cli(argv, *a, **k)

    monkeypatch.setattr(kanban, "cli_json", spy)
    kb.state["current"] = "other"
    assert kb.deny("dev", "kanban_show", task_id="t_d0b00001", log_lines=0) == "forbidden"
    kb.state["current"] = "default"
    shown = kb.ok("dev", "kanban_show", task_id="t_d0b00001", log_lines=0)
    assert shown["attachments"]["items"][0]["name"] == "d.md"
    show_calls = [a for a in seen if "show" in a]
    assert show_calls and all(a[a.index("--board") + 1] == "default" for a in show_calls)

    # the worker log follows the same resolved board
    log_dir = kb.home / "kanban" / "boards" / "other" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "t_d0b00001.log").write_text("worker line\n")
    kb.state["current"] = "other"
    adm = kb.ok("adm", "kanban_show", task_id="t_d0b00001", log_lines=5)
    assert adm["worker_log"]["path"].endswith(os.path.join("boards", "other", "logs", "t_d0b00001.log"))
    assert adm["attachments"]["items"][0]["name"] == "o.md"

    # no single current board: a profile-bound key fails closed; an admin key keeps the metadata-unavailable reply
    monkeypatch.setattr(KA, "cli_json", lambda *a, **k: [{"slug": "default", "is_current": True},
                                                         {"slug": "other", "is_current": True}])
    assert kb.deny("dev", "kanban_show", task_id="t_d0b00001", log_lines=0) == "board_unresolved"
    unresolved = kb.ok("adm", "kanban_show", task_id="t_d0b00001", log_lines=0)
    assert "attachments" not in unresolved and unresolved["attachments_unavailable"] == "board_unresolved"


def test_log_follows_the_same_resolved_board_as_show(kb, monkeypatch):
    from hermcp.adapters import kanban_attachments as KA
    other = kb.board("other")
    other.task("t_d0b00002", assignee="researcher")
    kb.task("t_d0b00002", assignee="developer")
    (kb.home / "kanban" / "logs").mkdir(parents=True, exist_ok=True)
    (kb.home / "kanban" / "logs" / "t_d0b00002.log").write_text("default worker line\n")
    other_logs = kb.home / "kanban" / "boards" / "other" / "logs"
    other_logs.mkdir(parents=True, exist_ok=True)
    (other_logs / "t_d0b00002.log").write_text("other worker line\n")

    kb.state["current"] = "other"
    assert kb.deny("dev", "kanban_log", task_id="t_d0b00002") == "forbidden"
    kb.state["current"] = "default"
    r = kb.ok("dev", "kanban_log", task_id="t_d0b00002")
    dumped = json.dumps(r)
    assert "default worker line" in dumped and "other worker line" not in dumped

    monkeypatch.setattr(KA, "cli_json", lambda *a, **k: [{"slug": "default", "is_current": True},
                                                         {"slug": "other", "is_current": True}])
    assert kb.deny("dev", "kanban_log", task_id="t_d0b00002") == "board_unresolved"


