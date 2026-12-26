"""Regressions for the selftest failures with a single profile, and the stale-hermcp warning.

- `cron_list` omits the `profile` key for a single requested profile and keeps it for several;
  the selftest's matrix check must cope with both shapes.
- `check_bound_isolation` used to raise IndexError with one profile (no foreign profile to try).
- hermcp started before the Hermes build on disk: the warning must show up in every _meta.
"""
import json

import pytest

from hermcp.registry import Principal
from hermcp.scopes import Scopes
from hermcp.selftest import INFO, Report, check_bound_isolation
from hermcp.settings import load_settings


@pytest.fixture()
def rig(home):
    from hermcp.tools import load_all
    reg = load_all()
    st = load_settings({"HERMES_HOME": str(home)})
    admin = Principal("t", "t", Scopes(access="admin", approvals=True))

    def ok(tool, /, **args):
        r = reg.invoke(tool, args, admin, st, None)
        assert r["ok"], r
        return r["result"]
    return type("R", (), {"ok": staticmethod(ok), "home": home})


def _job(i):
    return {"id": i, "name": f"job-{i}", "prompt": "x", "schedule_display": "every 1h", "enabled": True,
            "state": "scheduled", "last_status": "ok", "deliver": "local"}


def test_cron_list_profile_key_shape_single_vs_multi(rig):
    p = rig.home / "profiles" / "researcher" / "cron" / "jobs.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"jobs": [_job("a1")]}))
    single = rig.ok("cron_list", profiles="researcher", include="all")
    assert single["jobs"], single
    assert all("profile" not in j for j in single["jobs"])          # implied by the one requested profile
    multi = rig.ok("cron_list", profiles="default,researcher", include="all")
    assert any(j.get("profile") == "researcher" for j in multi["jobs"])
    assert all("profile" in j for j in multi["jobs"])


def test_bound_keys_check_with_one_profile_is_info_not_crash():
    rep = Report()
    check_bound_isolation(rep, None, ["default"])                    # must not touch rig or raise IndexError
    rows = [r for r in rep.rows if r["check"] == "bound keys"]
    assert rows and rows[0]["result"] == INFO
    assert rep.failed == 0


def _direct_call(tool, /, **args):
    """Registry call that RETURNS the error envelope instead of raising, like selftest's Rig.call."""
    from hermcp.tools import load_all
    r = load_all().invoke(tool, args, Principal("selftest", "selftest", Scopes(access="read")),
                          load_settings(), None)
    if not r["ok"]:
        raise RuntimeError(f"{tool} -> {r['error']}")
    return r["result"]


def _rep():
    rows = []

    class _Rep:
        def add(self, check, result, detail=""):
            rows.append({"check": check, "result": result, "detail": detail})

        @property
        def failed(self):
            return sum(1 for r in rows if r["result"] == "FAIL")

    return _Rep(), rows


def _run_check(rig, monkeypatch):
    from hermcp import selftest
    monkeypatch.setenv("HERMES_HOME", str(rig.home))
    rep, rows = _rep()
    reg = type("R", (), {"call": staticmethod(_direct_call)})()
    selftest.check_redaction_and_paths(rep, reg)
    return {r["check"]: r for r in rows}, rows


def test_traversal_probe_uses_its_own_canary_and_is_cleaned_up(rig, monkeypatch):
    """The skills_view traversal probe proves the resolver's refusal with a fixture it created itself.

    It creates a throw-away skill plus a sibling sentinel under the test HERMES_HOME, expects the
    refusal to be the traversal rule (``escapes its directory``), and leaves no fixture behind.
    """
    by, rows = _run_check(rig, monkeypatch)
    assert by["skills_view refuses traversal"]["result"] == "PASS", rows
    assert by["skills_view traversal probe reached the resolver"]["result"] == "PASS", rows
    assert by["skills_view resolves the canary skill"]["result"] == "PASS", rows
    skills = rig.home / "skills"
    assert sorted(p.name for p in skills.iterdir()) == [], "the fixture must remove itself completely"


def test_canary_is_unique_per_invocation(rig, monkeypatch):
    """Two fixtures never share a path, so concurrent runs cannot collide or delete each other."""
    from hermcp.selftest import _canary
    monkeypatch.setenv("HERMES_HOME", str(rig.home))
    with _canary() as a, _canary() as b:
        assert a.root != b.root
        assert a.name != b.name
        assert a.escape() == "../outside-canary.txt" and b.escape() == a.escape()
        assert (a.dir / "SKILL.md").is_file() and (b.dir / "SKILL.md").is_file()
        assert a.outside.is_file() and b.outside.is_file()


def test_canary_escape_resolves_to_its_own_sentinel(rig, monkeypatch):
    """The traversal argument must resolve back to exactly the sentinel this fixture created."""
    import os

    from hermcp.selftest import _canary
    monkeypatch.setenv("HERMES_HOME", str(rig.home))
    with _canary() as c:
        rel = c.escape()
        assert rel.startswith(".." + os.sep) and os.sep not in rel[len(".." + os.sep):]
        assert os.path.samefile(os.path.realpath(c.dir / rel), os.path.realpath(c.outside))
        assert os.path.realpath(c.dir / rel) == os.path.realpath(c.outside)


def test_canary_leaves_a_preexisting_lookalike_untouched(rig, monkeypatch):
    """A skill and sentinel already sitting at the old fixed path stay byte-identical and taken."""
    legacy = rig.home / "skills" / "selftest" / "hermcp-selftest-canary"
    legacy.mkdir(parents=True)
    (legacy / "SKILL.md").write_text("---\nname: user-owned\ndescription: keep me\n---\n\nmine\n")
    sentinel = legacy.parent / "outside-canary.txt"
    sentinel.write_text("user-owned sentinel\n")
    before = ((legacy / "SKILL.md").read_text(), sentinel.read_text(), sentinel.stat().st_ino)

    by, rows = _run_check(rig, monkeypatch)
    assert by["skills_view refuses traversal"]["result"] == "PASS", rows
    assert (legacy / "SKILL.md").read_text() == before[0]
    assert sentinel.read_text() == before[1] and sentinel.stat().st_ino == before[2]
    assert legacy.is_dir() and (legacy / "SKILL.md").is_file()


def test_canary_does_not_follow_a_symlinked_skills_root(rig, monkeypatch, tmp_path):
    """A skills root that is a symlink is resolved once; the fixture is never written through it."""
    target = tmp_path / "outside-skills"
    target.mkdir()
    skills = rig.home / "skills"
    if skills.exists():
        for child in skills.iterdir():
            child.unlink() if child.is_file() else __import__("shutil").rmtree(child)
        skills.rmdir()
    skills.symlink_to(target, target_is_directory=True)

    from hermcp.selftest import _canary
    monkeypatch.setenv("HERMES_HOME", str(rig.home))
    with _canary() as c:
        assert c.root.parent == target.resolve()
        assert not c.root.is_symlink()


def test_canary_partial_creation_is_removed(rig, monkeypatch):
    """If creation fails midway, nothing is left behind and no shared directory is removed."""
    from pathlib import Path

    from hermcp import selftest
    monkeypatch.setenv("HERMES_HOME", str(rig.home))
    skills = rig.home / "skills"
    keep = skills / "keep-me"
    keep.mkdir(parents=True)
    (keep / "SKILL.md").write_text("unrelated\n")

    original = Path.write_text

    def boom(self, *a, **kw):
        raise OSError("disk full")
    monkeypatch.setattr(Path, "write_text", boom)
    c = selftest._canary()
    with __import__("pytest").raises(OSError):
        c.__enter__()
    monkeypatch.setattr(Path, "write_text", original)
    assert sorted(p.name for p in skills.iterdir()) == ["keep-me"]
    assert (keep / "SKILL.md").read_text() == "unrelated\n"


def test_stale_hermcp_warning_in_meta(monkeypatch):
    from hermcp import meta
    monkeypatch.setattr(meta, "PROCESS_STARTED", 1_000_000_000.0)    # process started in 2001
    monkeypatch.setattr(meta, "hermes_stamp", lambda: {"version": "x", "commit": "abc", "built_at": "2026-10-30T10:00:00Z"})
    m = meta.build(None, None, 0.0, version="t")
    assert m["hermcp_older_than_hermes_build"] is True
    assert m["warnings"] and "Restart hermcp.service" in m["warnings"][0]


def test_no_warning_when_process_is_newer_than_build(monkeypatch):
    from hermcp import meta
    monkeypatch.setattr(meta, "PROCESS_STARTED", 2_000_000_000.0)
    monkeypatch.setattr(meta, "hermes_stamp", lambda: {"version": "x", "commit": "abc", "built_at": "2026-10-30T10:00:00Z"})
    m = meta.build(None, None, 0.0, version="t")
    assert m["hermcp_older_than_hermes_build"] is False
    assert "warnings" not in m
