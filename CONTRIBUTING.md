# Contributing

Use **H.E.R.MCP** as the canonical product name in human-facing prose and graphics. Keep the existing technical identifiers unchanged, including `hermcp`, `hermcp.service`, `hermes hermcp` and `HERMCP_*`. Historical snapshots and generated references retain their source spelling.

Thanks for helping. Please open an issue before larger changes so we can agree on direction.

## Development setup

H.E.R.MCP runs inside the Hermes Agent virtualenv (it ships `starlette`, `uvicorn`, `mcp`).
The tests import the plugin as the package `hermcp`, so the directory must be named `hermcp`:

```bash
git clone https://github.com/HearthCore/hermcp.git ~/.hermes/plugins/hermcp
cd ~/.hermes/plugins
<hermes-venv>/bin/python -m pytest hermcp/tests -q
ruff check hermcp
```

Tests use a temporary `HERMES_HOME` and a fake `hermes` binary; they never touch your real install.

## Rules of the road

- Never return secrets from a tool, never write them to the audit log.
- New tools: pick the lowest sufficient `access` level, a toolset, and add tests covering
  scope filtering and `dry_run` where applicable. Regenerate the catalog:
  `python -m hermcp docs`.
- Do not modify Hermes core; import it or call the CLI behind an adapter.
- Keep changes focused; add or adjust tests; `pytest` and `ruff check` must pass.
- **Update `CHANGELOG.md` in every pull request.** Add one line per user-visible change under
  `## [Unreleased]`, in the matching group (`Added`, `Changed`, `Fixed`, `Documentation`, `Tests`),
  and link the commit that makes the change (`[`abc1234`](https://github.com/HearthCore/hermcp/commit/abc1234)`)
  plus the pull request (`[#NN](https://github.com/HearthCore/hermcp/pull/NN)`) once it has a number.
  Describe the effect in plain words, not the diff. Pure refactors with no visible effect may skip
  the entry; say so in the PR description. When a release is tagged, rename `[Unreleased]` to the
  version and date and open a fresh `[Unreleased]` above it.
- Be kind in reviews (see CODE_OF_CONDUCT.md).


## Local commit identity configuration

The optional `BOT_IDENTITIES` literal in the operator's existing local scanner config
(`~/hermcp-scan.py`, or its configured location) maps verified commit email addresses to their
exact Git names. Add it alongside the existing `PATS` mapping, without modifying that mapping.
For example (synthetic identities only):

```python
BOT_IDENTITIES = {
    "worker+developer@example.com": "Worker (developer)",
    "worker+reviewer@example.com": "Worker (reviewer)",
}
```

By default the mapping is empty. The author and committer fields are checked independently
against exact, case-sensitive pairs; this does not change scans of commit messages, trailers,
file contents, or other pattern types. Keep real identities and scanner configuration local,
outside the repository. This is Git commit attribution, not GitHub account authentication.
Use the normal hook installation procedure after updating the repository.

## Marketplace admission and release gates

The native SDK compatibility floor is **Hermes Agent v1.1.1**, whose exact upstream commit
is `4f19896848cf7d09d934ec99c12f1c2e6c7de6ec`. The required Marketplace workflow checks
that pin; the existing runtime test job still evaluates current upstream. For an explicit
comparative upstream admission probe, manually run the separate Marketplace admission
workflow with `hermes_ref=main` (it does not replace the required pinned result).
Review any change of the pin as its own compatibility/security change, with the full
admission and test matrix repeated on the new exact upstream commit. Do not advance it to
silence a finding.

The `marketplace` job runs on every push and pull request via CI, including main and tags.
It uses upstream's strict native Python SDK validator, manifest drift check, structural
catalog validator, exact-pin catalog supply-chain gate, the real loader, standalone skill
install path and an intentional negative manifest fixture. The official validator includes
the isolation audit, which is an informational classification; a required check may never
be skipped to manufacture a pass. Review warnings and isolation limitations, not just
the aggregate status. The `release-candidate` aggregate gate depends on Marketplace and
all prior lint, Python and bundle jobs. For a PR the lint, test and bundle jobs may test GitHub's synthetic merge SHA; the Marketplace
job checks out the real PR head from its source repository, so the exact candidate can also
be cloned by the official pinned-source validator and native installer. For fork PRs only,
its disposable catalog entry points at the fork; the release template remains canonical.
Push, main and tag CI test the actual commit. Admission artifacts record the plugin source,
exact plugin SHA and Hermes SHA.

From a **clean disposable checkout and temporary Hermes profile** with the pinned Hermes
virtualenv on PATH (never a live gateway or real credentials):

```bash
hermes plugins validate /path/to/hermcp --install-deps --require-sdk --json
hermes plugins manifest /path/to/hermcp --check
python scripts/render_marketplace_entry.py --sha "$(git rev-parse HEAD)" --output /tmp/hermcp-catalog/hermcp.yaml
python /path/to/hermes-agent/scripts/validate_plugin_catalog.py /tmp/hermcp-catalog/hermcp.yaml
```

The CI invokes upstream's `scripts/ci/catalog_validate_pinned_entries.py --require-sdk-for-added`
with the rendered entry, rather than substituting a home-grown security scanner.
The first actual validator report of an SDK migration is immutable evidence, even when red.
Record the head SHA and links; assign remediation independently (#189), rather than alter
checks, suppress failures, change pins or weaken security. Any legitimate validator deficiency
requires separate review/upstream reporting. The independent remediation may use a stacked
PR; integrate in dependency order on a release candidate, rerun all gates, and remove only
proven-obsolete paths. Never merge a red intermediate state to main.

There is no automatic release-publishing job in this repository. Before the operator
publishes a GitHub release manually, verify the `release-candidate` gate succeeded on the
exact main/tag candidate commit, review the warnings and approval record, and use that
same SHA when rendering the catalog entry. Do not release from a synthetic merge SHA, a
green run on another commit, or an upstream-only advisory run. The owner approves merges,
deployments and releases; a catalog PR is a separate approved action. See
[Marketplace packaging](docs/marketplace.md).
