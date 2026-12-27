# H.E.R.MCP v0.2.3

Auth-boundary release. The browser sign-in that the Ledger already had is now one parameterized
boundary, and the approvals page runs on that same boundary.

## What shipped

- **A parameterized browser-auth boundary (#227):** browser sign-in is a server-owned session record
  behind an opaque handle, issued only after the shared Hermes OIDC adapter verifies the identity and
  a configured identity mapping points at an active key. The deadline is the minimum of the
  configured lifetime, the identity provider's token expiry and the key's own lifetime. Logout or key
  rotation ends exactly one session; removing the mapping ends every session issued for it. Nothing
  is on unless it is configured: the API-key path and every existing deployment behave as before.
- **The approvals page moved onto that boundary (#231):** `/approvals` is a second surface on the
  same seam — its own base, callback, cookie and state — so there is one parser, one deadline rule
  and one revocation path, and a surface refuses another surface's path. A decision needs the
  explicit `decide_requests` scope on the mapped key, for sign-in sessions and key sessions alike.
  The previous behaviour, where any browser sign-in could decide, is gone.
- **Opt-in approval requests:** with `HERMCP_APPROVAL_REQUESTS=1`, a call that needs admin can wait
  for the owner, who approves it once or denies it. Off by default. With it on, `/approvals` also
  shows Hermes' own approvals and clarify questions and takes the owner's answer.
- **The pre-0.2.3 `/ledger/approvals` URL keeps working** as a GET-only redirect, so an existing link
  does not break and does not become a second way in.

## Scope limits

- Exact-once answer delivery is verified at the waiter level, with a real native waiter in an
  isolated environment. The real HTTP transport hop is covered by fixtures and fake-gateway tests,
  not by an end-to-end run against a real gateway.
- The `clarify` scope governs the question text. Answer authorization is separate and is not covered
  by it. Review the current scopes before enabling anything that answers questions.

## Not in this release

- **The native dashboard tab (#207, #228) is not included.** It stays a separate,
  upstream-compatible follow-up; this release contains no bridge work for it.
- **#230 and #232 are not included.**
- #224 is superseded by #231 and is not merged separately.

## Upgrading

Bump nothing by hand: `plugin.yaml` carries the version. If you already ran a pre-release build of
the approvals page, the old `/ledger/approvals` link redirects to `/approvals`.
