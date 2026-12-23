"""#150: effective profile eligibility before managed-session search (and before any state.db is opened).

Eligible candidates = profiles the running gateway serves (served_profiles, trusted only while that gateway
is alive) minus HERMCP_PROFILES_IGNORE, narrowed to the key's profiles. Parked/inactive and unannounced
profile directories and ignored profiles are never opened for the managed-unit search. Unknown served state
degrades to "no candidates" -- never to every directory on disk. Explicit profile-targeted reads are unchanged.

Synthetic fixtures only: temporary HERMES_HOME, fake gateway socket, minimal state.db files.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

import pytest

from hermcp.adapters import active_work as AW
from hermcp.adapters import session_meta as SM
from hermcp.adapters.common import ignored_error
from hermcp.registry import ToolError
from test_session_meta import FakeGateway, agents, make_db, snapshot_of

SID_SERVED = "local-" + "c1" * 32     # lives in served profile `researcher`
SID_PARKED = "local-" + "d1" * 32     # lives in a profile the gateway does not serve (parked)
SID_UNANN = "local-" + "e1" * 32      # lives in a directory no gateway announces
SID_IGNORED = "local-" + "f1" * 32    # lives in a host-ignored profile
SID_DEFAULT = "local-" + "a9" * 32    # lives in the served default home


def _write_gateway_state(home: Path, served, pid=None) -> None:
    (home / "gateway_state.json").write_text(json.dumps(
        {"pid": os.getpid() if pid is None else pid, "gateway_state": "running", "served_profiles": list(served)}))


@pytest.fixture()
def home(monkeypatch):
    h = Path(tempfile.mkdtemp(prefix="pe"))
    monkeypatch.setenv("HERMES_HOME", str(h))
    monkeypatch.setenv("HERMCP_PROFILES_IGNORE", "worker-x")
    make_db(h, "default", [(SID_DEFAULT, "Default", "telegram", None, 1.0, None)])
    make_db(h, "researcher", [(SID_SERVED, "Served", "email", "agent:researcher:telegram:dm:123", 2.0, None)])
    make_db(h, "parked", [(SID_PARKED, "Parked", "email", None, 3.0, None)])
    make_db(h, "unannounced", [(SID_UNANN, "Unannounced", "email", None, 4.0, None)])
    make_db(h, "worker-x", [(SID_IGNORED, "Ignored", "kanban", None, 5.0, None)])
    _write_gateway_state(h, ["default", "researcher"])
    yield h
    shutil.rmtree(h, ignore_errors=True)


@pytest.fixture()
def opened(monkeypatch):
    """Record the profile of every state.db connection the resolver opens."""
    seen: list[str] = []
    real = SM._connect

    def spy(profile):
        seen.append(profile)
        return real(profile)

    monkeypatch.setattr(SM, "_connect", spy)
    return seen


def managed(sid, pid=1):
    return {"kind": "managed", "session": sid, "pid": pid, "elapsed_s": 1.0}


# -- the eligibility rule itself -----------------------------------------------------------------

def test_candidates_are_served_minus_ignored(home):
    assert SM.candidate_scope() == (["default", "researcher"], None)


def test_candidates_respect_a_profile_restricted_key(home):
    assert SM.candidate_scope({"researcher"}) == (["researcher"], None)
    assert SM.candidate_scope(set()) == ([], None)
    # a restricted key naming an inactive or ignored profile gets nothing from the search
    assert SM.candidate_scope({"parked", "worker-x"}) == ([], None)


def test_default_stays_first(home):
    _write_gateway_state(home, ["researcher", "default"])
    assert SM.candidate_scope() == (["default", "researcher"], None)


# -- effect on the managed-unit search (ordinary fan-out) ----------------------------------------

def test_unrestricted_search_never_opens_inactive_unannounced_or_ignored(home, opened):
    snap = snapshot_of(home, managed(SID_SERVED), managed(SID_PARKED, 2), managed(SID_UNANN, 3),
                       managed(SID_IGNORED, 4), managed(SID_DEFAULT, 5))
    assert set(opened) <= {"default", "researcher"}
    assert not {"parked", "unannounced", "worker-x"} & set(opened)
    rows = {r["session_id"]: r for r in snap["agents"] if r["session_id"]}
    assert rows[SID_SERVED]["profile"] == "researcher"
    assert rows[SID_DEFAULT]["profile"] == "default"
    # the inactive / unannounced / ignored units stay unresolved: the gateway's id, but no profile or title
    for sid in (SID_PARKED, SID_UNANN, SID_IGNORED):
        assert rows[sid]["profile"] is None and rows[sid]["session_title"] is None


def test_restricted_key_opens_only_its_own_served_profile(home, opened):
    snap = snapshot_of(home, managed(SID_SERVED), managed(SID_DEFAULT, 2), managed(SID_PARKED, 3),
                       allowed_profiles={"researcher"})
    assert set(opened) <= {"researcher"}
    assert {r["session_id"] for r in snap["agents"] if r["session_id"]} == {SID_SERVED}


def test_restricted_key_to_an_inactive_profile_opens_nothing(home, opened):
    snap = snapshot_of(home, managed(SID_PARKED), allowed_profiles={"parked"})
    assert opened == []
    assert snap["agents"] == [] and snap["hidden"] == 1      # counted as hidden, never resolved


# -- unknown or stale served state: bounded degraded status, no disk fallback --------------------

def test_missing_gateway_state_is_degraded_and_scans_nothing(home, opened):
    (home / "gateway_state.json").unlink()
    assert SM.candidate_scope()[0] == []
    snap = snapshot_of(home, managed(SID_SERVED), managed(SID_PARKED, 2))
    assert opened == []
    assert snap["managed_resolution"]["status"] == "degraded"
    assert all(r["profile"] is None and r["session_title"] is None for r in snap["agents"])


def test_stale_gateway_pid_is_degraded(home, opened):
    _write_gateway_state(home, ["default", "researcher"], pid=999999999)
    snap = snapshot_of(home, managed(SID_SERVED))
    assert opened == []
    assert snap["managed_resolution"]["status"] == "degraded"


def test_known_state_reports_no_degradation(home, opened):
    snap = snapshot_of(home, managed(SID_SERVED))
    assert "managed_resolution" not in snap
    assert snap["agents"][0]["profile"] == "researcher"


# -- explicit, operator-chosen access is unchanged ------------------------------------------------

def test_explicit_profile_read_of_an_inactive_profile_still_works(home):
    """Explicit historical access by name is not the automatic fan-out and stays as it was."""
    assert SM.Resolver().session("parked", SID_PARKED)["session_title"] == "Parked"


def test_explicit_ignored_profile_is_still_rejected(home):
    from hermcp.adapters.common import profile_home
    with pytest.raises(ToolError) as exc:
        profile_home("worker-x")
    assert exc.value.code == ignored_error("worker-x").code


# -- #150 follow-up: Ledger aggregate sessions and non-managed active-work rows -------------------
#
# Every automatic store read is spied on: the Ledger aggregate asks each profile through the `sessions_list`
# tool (one call per profile it would open), the active-work resolver through `SM._connect`.

from hermcp import ledger_detail as LD  # noqa: E402
from hermcp import ledger_page as LB  # noqa: E402
from hermcp.scopes import Scopes  # noqa: E402
from hermcp.registry import Principal  # noqa: E402
from hermcp.settings import load_settings  # noqa: E402

SESSIONS_BY_PROFILE = {"default": "local-" + "a9" * 32, "researcher": "local-" + "c1" * 32,
                       "parked": "local-" + "d1" * 32, "unannounced": "local-" + "e1" * 32,
                       "worker-x": "local-" + "f1" * 32}


class SpyRegistry:
    """Stands in for the tool registry; records every sessions_list call (= one store open per profile)."""

    def __init__(self):
        self.session_reads: list[str] = []

    def invoke(self, name, args, principal, settings, audit, via=""):
        if name == "sessions_list":
            prof = args.get("profile") or "default"
            self.session_reads.append(prof)
            sid = SESSIONS_BY_PROFILE.get(prof, "local-none")
            return {"ok": True, "result": {"sessions": [
                {"id": sid, "title": f"S {prof}", "source": "telegram", "model": "m", "started_at": 1.0,
                 "last_active": 2.0, "ended_at": None, "message_count": 1, "tool_call_count": 0,
                 "profile_name": prof, "started_by": "x"}]}}
        return {"ok": True, "result": {}}


def scoped(profiles=None):
    sc = Scopes(access="read", profiles=profiles) if profiles is not None else Scopes(access="read")
    return Principal("k-agg", "agg key", sc)


def agg_settings(home):
    return load_settings({"HERMES_HOME": str(home)})


@pytest.mark.parametrize("label, profiles, expect_reads, expect_reason", [
    ("unrestricted", None, {"default", "researcher"}, False),
    ("restricted to a served profile", ["researcher"], {"researcher"}, False),
    ("restricted to an inactive profile (empty intersection)", ["parked"], set(), False),
    ("restricted to an ignored profile (empty intersection)", ["worker-x"], set(), False),
])
def test_ledger_aggregate_reads_only_the_effective_set(home, label, profiles, expect_reads, expect_reason):
    reg = SpyRegistry()
    rows = LD.list_sessions(reg, scoped(profiles), agg_settings(home), {}, {})
    assert set(reg.session_reads) == expect_reads, label
    assert ("sessions_scope" in rows["errors"]) is expect_reason
    assert not {"parked", "unannounced", "worker-x"} & set(reg.session_reads)
    assert {r["profile"] for r in rows["items"]} == expect_reads


def test_ledger_aggregate_unknown_readiness_is_empty_and_degraded(home, monkeypatch):
    (home / "gateway_state.json").unlink()
    reg = SpyRegistry()
    rows = LD.list_sessions(reg, scoped(), agg_settings(home), {}, {})
    assert reg.session_reads == []                        # no store opened, not even the default home
    assert rows["items"] == [] and rows["total"] == 0
    assert "served profiles unknown" in rows["errors"]["sessions_scope"]


def test_ledger_overview_sessions_follow_the_same_scope(home):
    """The page aggregate (build_overview) reads sessions only from the effective set, as the list does."""
    reg = SpyRegistry()
    LB.build_overview(reg, scoped(["researcher"]), agg_settings(home), {}, "")
    session_reads = [p for p in reg.session_reads]
    assert set(session_reads) <= {"researcher"} and session_reads   # the scoped read happened, and only it
    assert not {"parked", "unannounced", "worker-x", "default"} & set(session_reads)


def test_ledger_overview_unknown_readiness_opens_no_session_store(home):
    (home / "gateway_state.json").unlink()
    reg = SpyRegistry()
    payload = LB.build_overview(reg, scoped(), agg_settings(home), {}, "")
    assert not [p for p in reg.session_reads]
    assert "served profiles unknown" in payload["errors"]["sessions_scope"]


def test_session_scope_empty_when_readiness_unknown_even_for_a_restricted_key(home):
    (home / "gateway_state.json").unlink()
    names, errors = LB.session_scope(scoped(["researcher"]), agg_settings(home))
    assert names == [] and "sessions_scope" in errors          # no fallback to the key's own profile


# -- non-managed active-work rows (chat / api / cron entries carry a session key) --------------

def chat(key, pid=1):
    return {"kind": "chat", "session": key, "pid": pid, "elapsed_s": 3.0, "idle_s": 1.0}


def key_for(profile):
    return f"agent:{profile}:telegram:dm:123"


@pytest.mark.parametrize("profile", ["parked", "unannounced"])
def test_chat_row_of_an_ineligible_profile_never_opens_its_store(home, opened, profile):
    snap = snapshot_of(home, chat(key_for(profile)))
    assert profile not in opened
    row = snap["agents"][0]
    assert row["session_title"] is None and row["session_id"] is None
    assert row["profile"] == profile                       # identity from the key, as before; no store content


def test_chat_row_of_a_served_profile_is_enriched_as_before(home, opened):
    snap = snapshot_of(home, chat(key_for("researcher")))
    assert opened == ["researcher"]
    assert snap["agents"][0]["session_title"] == "Served"


def test_chat_row_outside_a_restricted_key_is_hidden_and_not_opened(home, opened):
    snap = snapshot_of(home, chat(key_for("researcher")), allowed_profiles={"parked"})
    assert "researcher" not in opened
    assert snap["agents"] == [] and snap["hidden"] == 1


def test_an_entry_field_cannot_redirect_the_gate_away_from_the_key(home, opened):
    """The session key names the profile the row reads; a profile field on the entry must not redirect the read."""
    entry = {"kind": "chat", "session": "agent:parked:telegram:dm:1", "profile": "researcher", "pid": 1,
             "elapsed_s": 1.0}
    snap = snapshot_of(home, entry)
    assert "parked" not in opened and "researcher" not in opened
    assert snap["agents"][0]["session_title"] is None


def test_chat_rows_under_unknown_readiness_open_nothing(home, opened):
    (home / "gateway_state.json").unlink()
    snap = snapshot_of(home, chat(key_for("researcher")))
    assert opened == []
    assert snap["agents"][0]["session_title"] is None


# -- #150 final: ignored profiles are unknown to ordinary answers (no row, no name, no count) -----

def test_ignored_structured_chat_row_is_dropped_before_any_read_and_leaves_no_name(home, opened):
    """A chat row whose session key names an ignored profile disappears entirely: no store read, no name in the
    answer, and it is not counted. A served row beside it is unchanged."""
    snap = snapshot_of(home, chat(key_for("worker-x")), chat(key_for("researcher"), pid=2))
    text = json.dumps(snap)
    assert "worker-x" not in text and SID_IGNORED not in text and "f1f1f1f1" not in text
    assert "worker-x" not in opened
    assert [r["profile"] for r in snap["agents"]] == ["researcher"]
    assert snap["agents"][0]["session_title"] == "Served"
    assert snap["active_agents"] == 1                      # the gateway counted 2; the ignored one is not work we show


def test_ignored_chat_row_under_a_restricted_key_is_not_named_either(home, opened):
    """Even a key that holds the profile cannot see an ignored one: the row is removed before the key's filter."""
    snap = snapshot_of(home, chat(key_for("worker-x")), allowed_profiles={"worker-x", "researcher"})
    assert "worker-x" not in json.dumps(snap) and "worker-x" not in opened
    assert snap["agents"] == []
