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


def test_traversal_probe_uses_its_own_canary_and_is_cleaned_up(rig, monkeypatch):
    """The skills_view traversal probe must prove the resolver's refusal, not depend on a host file.

    It creates a throw-away skill plus an outside sentinel under the test HERMES_HOME, expects the
    refusal to be the traversal rule (``escapes its directory``), and removes both afterwards.
    """
    from hermcp import selftest

    rows = []

    class _Rep:
        def add(self, check, result, detail=""):
            rows.append({"check": check, "result": result, "detail": detail})

        @property
        def failed(self):
            return sum(1 for r in rows if r["result"] == "FAIL")

    monkeypatch.setenv("HERMES_HOME", str(rig.home))
    reg = type("R", (), {"call": staticmethod(_direct_call)})()
    selftest.check_redaction_and_paths(_Rep(), reg)
    by = {r["check"]: r for r in rows}
    assert by["skills_view refuses traversal"]["result"] == "PASS", rows
    assert by["skills_view traversal probe reached the resolver"]["result"] == "PASS", rows
    assert by["skills_view resolves the canary skill"]["result"] == "PASS", rows
    assert not (rig.home / "skills" / "selftest" / selftest.CANARY_SKILL).exists()
    assert not (rig.home / "skills" / "selftest" / "outside-canary.txt").exists()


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
