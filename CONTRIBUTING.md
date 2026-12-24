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
