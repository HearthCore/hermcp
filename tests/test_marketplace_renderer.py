"""The catalog candidate is cloneable without changing the canonical release source."""
from pathlib import Path
import runpy

import pytest
from ruamel.yaml import YAML

ROOT = Path(__file__).resolve().parents[1]
render = runpy.run_path(str(ROOT / "scripts" / "render_marketplace_entry.py"))["render"]
SHA = "1" * 40


def test_candidate_and_release_source_are_distinct(tmp_path):
    output = tmp_path / "hermcp.yaml"
    yaml = YAML(typ="safe")
    render(SHA, output, candidate_repository="Fork-owner/hermcp_test")
    candidate = yaml.load(output.read_text())
    assert candidate["repo"] == "https://github.com/Fork-owner/hermcp_test"
    assert candidate["sha"] == SHA
    render(SHA, output)
    release = yaml.load(output.read_text())
    assert release["repo"] == "https://github.com/HearthCore/hermcp"
    assert release["sha"] == SHA


@pytest.mark.parametrize("source", ["https://example.com/owner/repo", "owner/repo\nsha: evil", "../repo", "owner/repo/extra"])
def test_candidate_rejects_non_repository_source(tmp_path, source):
    with pytest.raises(ValueError, match="GitHub owner/repository"):
        render(SHA, tmp_path / "hermcp.yaml", candidate_repository=source)
