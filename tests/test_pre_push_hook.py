"""scripts/pre-push: scan the tip tree in full, but only commits no remote-tracking ref has.

After a rebase or merge of main the pushed range ``rsha..lsha`` holds commits that are already
public on the remote. They cannot be changed and add no exposure, so the hook must not scan them.
The scanner file is a fake with one harmless pattern, so no real personal data is needed here.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parent.parent / "scripts" / "pre-push"
ZERO = "0" * 40
BAD = "zorkmid"  # what the fake scanner treats as personal data


@pytest.fixture
def env(tmp_path):
    scan = tmp_path / "scan.py"
    scan.write_text('PATS = {"personal": r"zorkmid"}\n')
    e = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    e.update(
        HERMCP_SCAN_FILE=str(scan),
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
        HOME=str(tmp_path),
    )
    return e


class Repo:
    def __init__(self, path: Path, env: dict):
        self.path, self.env = path, env

    def git(self, *a, who="ok", email="x@example.com", committer=None, **kw):
        cname, cemail = committer or (who, email)
        e = {**self.env, "GIT_AUTHOR_NAME": who, "GIT_COMMITTER_NAME": cname,
             "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_EMAIL": cemail}
        return subprocess.run(["git", *a], cwd=self.path, env=e, check=True,
                              capture_output=True, text=True, **kw).stdout.strip()

    def commit(self, name="f.txt", text="clean\n", msg="c", who="ok", email="x@example.com", committer=None):
        (self.path / name).write_text(text)
        self.git("add", name)
        self.git("commit", "-q", "-m", msg, who=who, email=email, committer=committer)
        return self.git("rev-parse", "HEAD")

    def hook(self, lsha, rsha=ZERO):
        line = f"refs/heads/b {lsha} refs/heads/b {rsha}\n"
        return subprocess.run([sys.executable, str(HOOK)], cwd=self.path, env=self.env,
                              input=line, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path, env):
    subprocess.run(["git", "init", "-q", "--bare", str(tmp_path / "remote.git")], env=env, check=True)
    work = tmp_path / "work"
    work.mkdir()
    r = Repo(work, env)
    r.git("init", "-q", "-b", "main")
    r.git("remote", "add", "origin", str(tmp_path / "remote.git"))
    return r


def publish(r: Repo):
    r.git("push", "-q", "origin", "main")  # also updates refs/remotes/origin/main


def test_new_commit_with_identity_is_blocked(repo):
    base = repo.commit()
    publish(repo)
    new = repo.commit("g.txt", msg="n", who=BAD)
    res = repo.hook(new, base)
    assert res.returncode == 1
    assert "(commit metadata)" in res.stderr and "[personal]" in res.stderr


def test_new_commit_trailer_is_blocked(repo):
    base = repo.commit()
    publish(repo)
    new = repo.commit("g.txt", msg=f"n\n\nCo-Authored-By: {BAD} <x@example.com>")
    assert repo.hook(new, base).returncode == 1


def test_already_public_commit_with_identity_is_not_blocked(repo):
    root = repo.commit()
    publish(repo)
    public = repo.commit("g.txt", msg="public", who=BAD)  # e.g. squash commit from a merged PR
    publish(repo)
    repo.git("checkout", "-q", "-b", "b", public)
    tip = repo.commit("h.txt", msg="mine")
    # rsha is an old tip, so rsha..lsha contains the public commit
    res = repo.hook(tip, root)
    assert res.returncode == 0, res.stderr
    assert "scan clean" in res.stdout


def test_new_ref_scans_only_unpublished_commits(repo):
    repo.commit()
    publish(repo)
    repo.commit("g.txt", who=BAD)
    publish(repo)
    tip = repo.commit("h.txt")
    assert repo.hook(tip).returncode == 0


def test_tree_finding_is_still_blocked(repo):
    root = repo.commit()
    publish(repo)
    public = repo.commit("leak.txt", text=f"{BAD}\n", msg="public leak")
    publish(repo)  # already public, but the tip tree is scanned regardless
    tip = repo.commit("h.txt")
    res = repo.hook(tip, root)
    assert res.returncode == 1
    assert "leak.txt" in res.stderr and "tree:" in res.stderr
    assert public != tip


# Synthetic local identity policy: both the name and the email contain a pattern
# the scanner would normally reject. The identity pair must match exactly.
BOT_NAME = f"Worker {BAD}"
BOT_EMAIL = "worker+dev@example.com"
OTHER_EMAIL = "worker+other@example.com"
OTHER_MARKER = "unrelated-marker"


def configure_bot(repo, name=BOT_NAME, email=BOT_EMAIL, *, allow=True):
    scan = Path(repo.env["HERMCP_SCAN_FILE"])
    pats = {"personal": BAD, "email": r"worker[+][a-z]+@example[.]com",
            "other": OTHER_MARKER}
    config = f"PATS = {pats!r}\n"
    if allow:
        config += f"BOT_IDENTITIES = {{{email!r}: {name!r}}}\n"
    scan.write_text(config)


def test_exact_bot_commit_identity_is_allowed(repo):
    base = repo.commit()
    publish(repo)
    configure_bot(repo)
    tip = repo.commit("g.txt", who=BOT_NAME, email=BOT_EMAIL)
    res = repo.hook(tip, base)
    assert res.returncode == 0, res.stderr
    assert "scan clean" in res.stdout


@pytest.mark.parametrize(("author", "committer"), [
    ((BOT_NAME, OTHER_EMAIL), (BOT_NAME, BOT_EMAIL)),
    ((BOT_NAME, BOT_EMAIL), (BOT_NAME, OTHER_EMAIL)),
    (("wrong name", BOT_EMAIL), (BOT_NAME, BOT_EMAIL)),
    ((BOT_NAME, BOT_EMAIL), ("wrong name", BOT_EMAIL)),
])
def test_each_metadata_pair_must_match_exactly(repo, author, committer):
    base = repo.commit()
    publish(repo)
    configure_bot(repo)
    tip = repo.commit("g.txt", who=author[0], email=author[1], committer=committer)
    res = repo.hook(tip, base)
    assert res.returncode == 1
    assert "(commit metadata)" in res.stderr


def test_match_crossing_identity_fields_is_still_scanned(repo):
    base = repo.commit()
    publish(repo)
    configure_bot(repo)
    scan = Path(repo.env["HERMCP_SCAN_FILE"])
    # The complete metadata scan is preserved, including matches spanning fields.
    pats = {"personal": r"example\.com>\nWorker"}
    scan.write_text(f"PATS = {pats!r}\nBOT_IDENTITIES = {{{BOT_EMAIL!r}: {BOT_NAME!r}}}\n")
    tip = repo.commit("g.txt", who=BOT_NAME, email=BOT_EMAIL)
    res = repo.hook(tip, base)
    assert res.returncode == 1 and "[personal]" in res.stderr


@pytest.mark.parametrize("msg", [
    f"Message from {BOT_NAME} <{BOT_EMAIL}>",
    f"c\n\nCo-Authored-By: {BOT_NAME} <{BOT_EMAIL}>",
])
def test_allowed_identity_still_scanned_in_message_or_trailer(repo, msg):
    base = repo.commit()
    publish(repo)
    configure_bot(repo)
    tip = repo.commit("g.txt", who=BOT_NAME, email=BOT_EMAIL, msg=msg)
    res = repo.hook(tip, base)
    assert res.returncode == 1
    assert "(commit metadata)" in res.stderr


def test_allowed_identity_still_scanned_in_added_and_tip_lines(repo):
    base = repo.commit()
    publish(repo)
    configure_bot(repo)
    tip = repo.commit("g.txt", text=f"{BOT_NAME} <{BOT_EMAIL}>\n", who=BOT_NAME, email=BOT_EMAIL)
    res = repo.hook(tip, base)
    assert res.returncode == 1
    assert "tree:" in res.stderr and "commit:" in res.stderr and "g.txt" in res.stderr


def test_allowed_pair_does_not_exempt_other_match_types(repo):
    base = repo.commit()
    publish(repo)
    name = f"{BOT_NAME} {OTHER_MARKER}"
    configure_bot(repo, name=name)
    tip = repo.commit("g.txt", who=name, email=BOT_EMAIL)
    res = repo.hook(tip, base)
    assert res.returncode == 1
    assert "[other]" in res.stderr


def test_identity_policy_missing_is_not_an_exemption(repo):
    base = repo.commit()
    publish(repo)
    configure_bot(repo, allow=False)
    tip = repo.commit("g.txt", who=BOT_NAME, email=BOT_EMAIL)
    assert repo.hook(tip, base).returncode == 1


@pytest.mark.parametrize("source", [
    "BOT_IDENTITIES = []",
    "BOT_IDENTITIES = {123: 'Worker'}",
    "BOT_IDENTITIES = {'*@example.com': 'Worker'}",
    "BOT_IDENTITIES = {'worker@example.com': 123}",
    "BOT_IDENTITIES = {'worker@example.com': 'Worker', 'worker@example.com': 'Other'}",
    "BOT_IDENTITIES = {}\nBOT_IDENTITIES = {}",
])
def test_malformed_identity_policy_fails_closed(repo, source):
    base = repo.commit()
    publish(repo)
    scan = Path(repo.env["HERMCP_SCAN_FILE"])
    scan.write_text(scan.read_text() + source + "\n")
    tip = repo.commit("g.txt", who=BOT_NAME, email=BOT_EMAIL)
    res = repo.hook(tip, base)
    assert res.returncode != 0
    assert "fail-closed" in res.stderr


# -- bounded plus-address family (BOT_IDENTITY_ALIASES) ------------------------------------------
# One base account, one domain, one name template. Only the author/committer identity spans can
# ever be exempted, exactly as with the exact BOT_IDENTITIES entries. Fixtures are synthetic.
ALIAS_BASE = "worker@example.com"
ALIAS_TEMPLATE = f"Worker {BAD} ({{tag}})"


def configure_alias(repo, *, base=ALIAS_BASE, template=ALIAS_TEMPLATE, allow=True):
    scan = Path(repo.env["HERMCP_SCAN_FILE"])
    pats = {"personal": BAD, "email": r"worker[+][a-z0-9-]+@example[.]com"}
    config = f"PATS = {pats!r}\n"
    if allow:
        config += f"BOT_IDENTITY_ALIASES = {[(base, template)]!r}\n"
    scan.write_text(config)


def alias_identity(tag, template=ALIAS_TEMPLATE):
    return template.replace("{tag}", tag), f"worker+{tag}@example.com"


@pytest.mark.parametrize("tag", ["dev", "vibe", "qa-reviewer", "a", "x" * 32])
def test_alias_identity_is_allowed(repo, tag):
    base = repo.commit()
    publish(repo)
    configure_alias(repo)
    name, email = alias_identity(tag)
    tip = repo.commit("g.txt", who=name, email=email)
    res = repo.hook(tip, base)
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize("tag", ["Dev", "UPPER", "with space", "under_score", "x" * 33, "-lead",
                                 "trail-", "a.b", "ümlaut"])
def test_alias_identity_rejects_malformed_tag(repo, tag):
    base = repo.commit()
    publish(repo)
    configure_alias(repo)
    name = ALIAS_TEMPLATE.replace("{tag}", tag)
    tip = repo.commit("g.txt", who=name, email=f"worker+{tag}@example.com")
    assert repo.hook(tip, base).returncode == 1


def test_alias_identity_rejects_other_domain(repo):
    """Same local part, a different reserved domain: the family is bound to the base domain.

    A reserved suffix keeps the email pattern out of this case, so what it measures is the alias
    rule alone. The marker pattern fires regardless of the address, which is what it asserts on.
    """
    base = repo.commit()
    publish(repo)
    configure_alias(repo)
    name = ALIAS_TEMPLATE.replace("{tag}", "dev")
    control = repo.commit("c.txt", who=name, email="worker+dev@example.com")
    assert repo.hook(control, base).returncode == 0, repo.hook(control, base).stderr
    tip = repo.commit("g.txt", who=name, email="worker+dev@example.net")
    res = repo.hook(tip, base)
    assert res.returncode == 1
    assert "(commit metadata)" in res.stderr   # the identity was refused, not the file content


def test_alias_identity_rejects_other_local_stem(repo):
    base = repo.commit()
    publish(repo)
    configure_alias(repo)
    name = ALIAS_TEMPLATE.replace("{tag}", "dev")
    tip = repo.commit("g.txt", who=name, email="someone-else+dev@example.com")
    assert repo.hook(tip, base).returncode == 1


def test_alias_identity_rejects_name_not_matching_template(repo):
    base = repo.commit()
    publish(repo)
    configure_alias(repo)
    tip = repo.commit("g.txt", who=f"Worker {BAD}", email="worker+dev@example.com")  # no tag suffix
    assert repo.hook(tip, base).returncode == 1


def test_alias_identity_rejects_bare_base_address(repo):
    """The bare base only works as an ordinary exact entry; an alias alone must not approve it."""
    base = repo.commit()
    publish(repo)
    configure_alias(repo)
    tip = repo.commit("g.txt", who=f"Worker {BAD}", email=ALIAS_BASE)
    assert repo.hook(tip, base).returncode == 1


def test_bare_base_address_still_works_as_exact_entry(repo):
    base = repo.commit()
    publish(repo)
    configure_bot(repo, name=f"Worker {BAD}", email=ALIAS_BASE)
    tip = repo.commit("g.txt", who=f"Worker {BAD}", email=ALIAS_BASE)
    assert repo.hook(tip, base).returncode == 0, repo.hook(tip, base).stderr


def test_alias_never_exempts_message_or_file_content(repo):
    base = repo.commit()
    publish(repo)
    configure_alias(repo)
    name, email = alias_identity("dev")
    tip = repo.commit("g.txt", text=f"{name} <{email}>\n", who=name, email=email,
                      msg=f"by {name}")
    res = repo.hook(tip, base)
    assert res.returncode == 1
    assert "g.txt" in res.stderr and "(commit metadata)" in res.stderr


@pytest.mark.parametrize("source", [
    "BOT_IDENTITY_ALIASES = 'worker@example.com'",
    "BOT_IDENTITY_ALIASES = [('worker@example.com',)]",
    "BOT_IDENTITY_ALIASES = [('worker@example.com', '{tag} {tag}')]",
    "BOT_IDENTITY_ALIASES = [('worker@example.com', 'Worker {other}')]",
    "BOT_IDENTITY_ALIASES = [('worker@example.com', '   ')]",
    "BOT_IDENTITY_ALIASES = [('worker@example.com', '')]",
    "BOT_IDENTITY_ALIASES = [('*@example.com', 'Worker ({tag})')]",
    "BOT_IDENTITY_ALIASES = [('worker@exam ple', 'Worker ({tag})')]",
    "BOT_IDENTITY_ALIASES = [(123, 'Worker ({tag})')]",
    "BOT_IDENTITY_ALIASES = [('worker@example.com', 'Worker ({tag})', 'extra')]",
    "BOT_IDENTITY_ALIASES = {('worker@example.com', 'Worker ({tag})')}",
])
def test_malformed_alias_policy_fails_closed(repo, source):
    base = repo.commit()
    publish(repo)
    scan = Path(repo.env["HERMCP_SCAN_FILE"])
    scan.write_text(scan.read_text() + source + "\n")
    tip = repo.commit("g.txt", who=BOT_NAME, email=BOT_EMAIL)
    res = repo.hook(tip, base)
    assert res.returncode != 0
    assert "fail-closed" in res.stderr


def test_alias_absent_keeps_exact_only_behaviour(repo):
    """No BOT_IDENTITY_ALIASES block: a plus address that is not an exact entry stays blocked."""
    base = repo.commit()
    publish(repo)
    configure_bot(repo)  # exact entry for worker+dev only
    tip = repo.commit("g.txt", who=ALIAS_TEMPLATE.replace("{tag}", "vibe"),
                      email="worker+vibe@example.com")
    assert repo.hook(tip, base).returncode == 1


# -- bare base address via a tag-free template ---------------------------------------------------
# A template without {tag} is a plain name: it approves the bare base address and nothing else.
BARE_TEMPLATE = f"Worker {BAD}"


def configure_bare(repo, *, base=ALIAS_BASE, template=BARE_TEMPLATE, allow=True):
    scan = Path(repo.env["HERMCP_SCAN_FILE"])
    pats = {"personal": BAD, "email": r"worker[+][a-z0-9-]+@example[.]com"}
    config = f"PATS = {pats!r}\n"
    if allow:
        config += f"BOT_IDENTITY_ALIASES = {[(base, template)]!r}\n"
    scan.write_text(config)


def test_bare_name_approves_the_base_address(repo):
    base = repo.commit()
    publish(repo)
    configure_bare(repo)
    tip = repo.commit("g.txt", who=BARE_TEMPLATE, email=ALIAS_BASE)
    res = repo.hook(tip, base)
    assert res.returncode == 0, res.stderr


def test_bare_template_never_approves_a_plus_address(repo):
    base = repo.commit()
    publish(repo)
    configure_bare(repo)
    tip = repo.commit("g.txt", who=BARE_TEMPLATE, email="worker+dev@example.com")
    res = repo.hook(tip, base)
    assert res.returncode == 1
    assert "(commit metadata)" in res.stderr


def test_tag_template_never_approves_the_bare_address(repo):
    """The tag form covers the plus shape only; the bare address needs its own tag-free entry."""
    base = repo.commit()
    publish(repo)
    configure_alias(repo)  # template carries {tag}
    tip = repo.commit("g.txt", who=f"Worker {BAD}", email=ALIAS_BASE)
    assert repo.hook(tip, base).returncode == 1


def test_bare_name_must_match_exactly(repo):
    base = repo.commit()
    publish(repo)
    configure_bare(repo)
    tip = repo.commit("g.txt", who=f"{BARE_TEMPLATE} extra", email=ALIAS_BASE)
    assert repo.hook(tip, base).returncode == 1


def test_bare_name_is_domain_bound(repo):
    base = repo.commit()
    publish(repo)
    configure_bare(repo)
    tip = repo.commit("g.txt", who=BARE_TEMPLATE, email="worker@example.net")
    res = repo.hook(tip, base)
    assert res.returncode == 1
    assert "(commit metadata)" in res.stderr


def test_both_forms_side_by_side(repo):
    """A tag template and a plain name in one list each cover only their own shape."""
    base = repo.commit()
    publish(repo)
    scan = Path(repo.env["HERMCP_SCAN_FILE"])
    pats = {"personal": BAD, "email": r"worker[+][a-z0-9-]+@example[.]com"}
    scan.write_text(f"PATS = {pats!r}\nBOT_IDENTITY_ALIASES = "
                    f"{[(ALIAS_BASE, BARE_TEMPLATE), (ALIAS_BASE, ALIAS_TEMPLATE)]!r}\n")
    bare = repo.commit("b.txt", text="one\n", who=BARE_TEMPLATE, email=ALIAS_BASE)
    assert repo.hook(bare, base).returncode == 0, repo.hook(bare, base).stderr
    name, email = alias_identity("qa-reviewer")
    tagged = repo.commit("t.txt", text="two\n", who=name, email=email)
    assert repo.hook(tagged, base).returncode == 0, repo.hook(tagged, base).stderr
    foreign = repo.commit("f.txt", text="three\n", who=BARE_TEMPLATE, email="someone-else@example.net")
    assert repo.hook(foreign, base).returncode == 1


def test_bare_name_never_exempts_message_or_file_content(repo):
    base = repo.commit()
    publish(repo)
    configure_bare(repo)
    tip = repo.commit("g.txt", text=f"{BARE_TEMPLATE} <{ALIAS_BASE}>\n",
                      who=BARE_TEMPLATE, email=ALIAS_BASE, msg=f"by {BARE_TEMPLATE}")
    res = repo.hook(tip, base)
    assert res.returncode == 1
    assert "g.txt" in res.stderr and "(commit metadata)" in res.stderr
