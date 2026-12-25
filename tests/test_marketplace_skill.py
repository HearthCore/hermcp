"""Native URL skill install/load with a pinned synthetic transport, not a bypass of the scanner."""
import json
import re
from pathlib import Path

from tools.skills_hub_sources import UrlSource

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "setup" / "SKILL.md"
SHA = "1" * 40
URL = f"https://raw.githubusercontent.com/HearthCore/hermcp/{SHA}/skills/setup/SKILL.md"


def test_standalone_skill_loads_without_plugin(tmp_path, monkeypatch):
    # New isolated Hermes home; only the transport is stubbed to the exact candidate
    # source file to avoid fetching an unmerged PR via the network. The native
    # quarantine, source resolution, scan, install and skill loader are still used.
    home = tmp_path / "hermes"
    home.mkdir()
    (home / "config.yaml").write_text("{}\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(UrlSource, "_fetch_text", staticmethod(
        lambda url: SKILL.read_text(encoding="utf-8") if url == URL else None
    ))

    def unexpected_support_file(url):
        raise AssertionError(f"Standalone SKILL.md must not require a separate file: {url}")

    monkeypatch.setattr(UrlSource, "_fetch_bytes", staticmethod(unexpected_support_file))
    from hermes_cli.skills_hub import do_install
    from tools.skills_tool import skill_view

    assert do_install(URL, skip_confirm=True, source_id="url") is True
    assert (home / "skills" / "hermcp-setup" / "SKILL.md").is_file()
    result = json.loads(skill_view("hermcp-setup", preprocess=False))
    assert result["success"] and result["name"] == "hermcp-setup"
    assert "H.E.R.MCP setup" in result["content"]
    assert not (home / "plugins" / "hermcp").exists()


def test_standalone_documentation_links_resolve_in_candidate():
    text = SKILL.read_text(encoding="utf-8")
    links = re.findall(r"\]\(https://github\.com/HearthCore/hermcp/blob/main/([^#)]+)", text)
    assert links and "docs/install.md" in links
    assert all((ROOT / path).is_file() for path in links)
    assert not re.search(r"\]\(\.\./", text)
    assert "full-release-sha" in text
    assert "this only loads guidance" in text
