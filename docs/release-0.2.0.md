# H.E.R.MCP 0.2.0-rc.1 — maintainer review

**Status: draft, no tag, no published release and no deployment.** Source baseline: [main at 19eb220](https://github.com/HearthCore/hermcp/commit/19eb220f0e97ab2d393e0edeeb0ae99ff0142f79).

## Editorial review

- [ ] Approve the landing-page structure and public-facing wording.
- [ ] Review the three onboarding paths: local CLI, existing-hostname reverse proxy, agent-guided prompt.
- [ ] Confirm examples and permissions with a clean isolated installation. Replace illustrative CLI outcomes with sanitized actual output where useful (never display a real key).
- [ ] Review OAuth/DCR and OIDC connector walkthrough; verify native events with an authorized supported Dot/client.
- [ ] Ensure every current feature is distinguished from a partial implementation or future roadmap.
- [ ] Verify documentation links, generated counts and exact-head CI.

## Visual review

The existing Ledger screenshots in `docs/img/` are preserved and linked as layout examples. Capture fresh, genuine, sanitized screenshots on the candidate build before promoting the public documentation. Use a disposable or sanitized test environment; no real chat transcripts, credentials, profile details, personal information, internal URLs or host names.

| Capture | Illustrates |
|---|---|
| Local CLI first-key setup | Read-only onboarding, health and doctor checks (redact secret entirely). |
| ChatGPT connector configuration and consent | MCP URL and selected scoped authorization, with synthetic hostname. |
| Optional OIDC sign-in and consent | Explicit separation of sign-in from connector permission. |
| Ledger overview and exact session details | Attention state and source of truth. |
| Dot/client event-to-result workflow | Real subscribed completion and follow-up using identifiers, not raw payloads or private user messages. |
| Workstream and Kanban flow | Explicit roots, direct-member events and verified lineage. |

The initial draft includes a conceptual event sequence and proxy-routing diagram, not simulated product screenshots.

## Release gate

- [ ] Maintainer accepts documentation and proposed version identifier.
- [ ] Confirm version metadata and the separate Claude Code plugin version policy. Do not silently publish tags or releases.
- [ ] Full CI green on exact final head; run supported client/installation acceptance as needed.
- [ ] Resolve or explicitly document outstanding acceptance in [#121](https://github.com/HearthCore/hermcp/issues/121) and [#143](https://github.com/HearthCore/hermcp/issues/143); do not claim all runtime configurations qualify.
- [ ] Confirm migration guidance for removed status tool names and compatible deployments.
- [ ] Agree release assets, version/tag and publication separately. Remaining tool-surface streamlining and future feature slices can follow as subsequent versions after review.

See the [README](../README.md), [weekly changelog](../CHANGELOG.md), [extended reference](README-extended.md) and [complete prior history](CHANGELOG-pre-0.2.0.md).
