"""Render and cross-check a reviewable catalog entry for an exact candidate commit."""
from __future__ import annotations

import argparse
import re
from pathlib import Path

from ruamel.yaml import YAML

ROOT = Path(__file__).resolve().parents[1]


def render(sha: str, output: Path, root: Path = ROOT) -> None:
    if re.fullmatch(r"[a-f0-9]{40}", sha) is None:
        raise ValueError("A full lowercase 40-character candidate commit SHA is required")
    yaml = YAML(typ="safe")
    manifest = yaml.load((root / "plugin.yaml").read_text(encoding="utf-8"))
    template = (root / "marketplace" / "hermcp.yaml.in").read_text(encoding="utf-8")
    if template.count("__CANDIDATE_SHA__") != 1:
        raise ValueError("Expected one candidate SHA placeholder")
    text = template.replace("__CANDIDATE_SHA__", sha)
    entry = yaml.load(text)
    for key in ("name", "version", "requires_hermes", "platforms"):
        if entry[key] != manifest[key]:
            raise ValueError(f"Catalog template and plugin manifest disagree on {key}")
    for key in ("provides_tools", "provides_hooks", "provides_middleware", "requires_env"):
        if entry["capabilities"][key] != manifest.get(key, []):
            raise ValueError(f"Catalog template and plugin manifest disagree on {key}")
    if output.name != "hermcp.yaml":
        raise ValueError("The rendered entry must be named hermcp.yaml")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(text, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    render(args.sha, args.output)


if __name__ == "__main__":
    main()
