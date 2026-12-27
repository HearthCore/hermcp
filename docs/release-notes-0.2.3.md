# H.E.R.MCP v0.2.3

Auth-boundary release. It adds optional browser sign-in where there was none, and puts the approvals
page on that same boundary with scoped decisions.

## What shipped

- **Optional standalone browser sign-in (#227):** this adds browser sign-in as a new, optional
  capability. A session is a server-owned record behind an opaque handle, issued only after the shared
  Hermes OIDC adapter verifies the identity and a configured identity mapping points at an active key.
  The deadline is the minimum of the configured lifetime, the identity provider's token expiry and the
  key's own lifetime. Nothing is on unless it is configured: the API-key path and every existing
  deployment behave as before.
- **Scoped sign-in decisions on the approvals page (#231):** `/approvals` is a second surface on the
  same seam — its own base, callback, cookie and state — so there is one parser, one deadline rule and
  one revocation path, and a surface refuses another surface's path. Sign-in decisions on this page
  are scoped: a decision needs the explicit `decide_requests` scope on the mapped key, for sign-in
  sessions and key sessions alike. (The earlier attempt at this page, #224, was never shipped.)
- **Two different revocations:** signing out ends exactly one browser session — the one in that
  browser — and leaves the key's other sessions signed in. Revoking, rotating or deleting the mapped
  key ends every session tied to that key, because each session is re-checked against the key store on
  every request. Scope changes take effect on the next request.
- **Opt-in approval requests:** with `HERMCP_APPROVAL_REQUESTS=1`, a call that needs admin can wait
  for the owner, who approves it once or denies it. Off by default. With it on, `/approvals` also
  shows Hermes' own approvals and clarify questions and takes the owner's answer.
- **The pre-0.2.3 `/ledger/approvals` URL keeps working** as a GET-only redirect, so an existing link
  does not break and does not become a second way in.

## Scope limits

- **The 0.2.2 limitation still stands and is unchanged.** Exact-once answer delivery is verified at
  the waiter level, with a real native waiter in an isolated environment. The real HTTP transport hop
  and its authority are covered by fixtures and a fake gateway, not end to end against a real one.
- **The new approvals page answer path is narrower than that scope alone.** For a keyed or OIDC POST
  that answers a clarification, all four are required together: the explicit `clarify` scope, the
  actual `clarify_answer` tool permission, the `decide_requests` scope, and the profile bounds. Answer
  authorization on the new page does not sit outside the `clarify` scope — it is one of the four
  conditions.

## Not in this release

- **The native dashboard tab (#207, #228) is not included.** It stays a separate,
  upstream-compatible follow-up; this release contains no bridge work for it.
- **#230 and #232 are not included.**
- #224 is superseded by #231 and is not merged separately.

## Upgrading

`plugin.yaml` carries the version. Browser sign-in and approval requests are both off until you
configure them. If a link points at `/ledger/approvals`, it redirects to `/approvals`.