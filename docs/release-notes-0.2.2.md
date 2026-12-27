# H.E.R.MCP v0.2.2

Hardening release.

## What changed

- **Access, lockout and load limits (#217):** systemd units for `ops_gateway_logs` / `gateway_restart`
  are bounded by `HERMCP_OPS_UNITS`; `tools_enable` with a `write` key is limited to toolsets that
  cannot run code or change the system; the `HERMCP_LEDGER_AUTH=none` Ledger checks the `Host`
  header; JSON-RPC batches are capped at `HERMCP_MAX_BATCH` and every batched call counts against
  the key's budget; OAuth endpoints cap body size, request rate and pending authorizations; a valid
  key is served while its address is throttled for failed attempts; OAuth token/client stores are
  locked across processes and a re-used refresh token revokes that login.
- **Native clarification controls (#205, #226):** `clarify_pending` and `clarify_answer` discover and
  answer the native Hermes `clarify` of an existing run — an answer, never an approval — against the
  generation-bound `POST /v1/runs/{id}/clarify` control, with typed non-success states and a readback.
  Lifecycle events (`hermes.clarify.*`) carry ids-only payloads and a verified origin chain.
- **Owner approval of refused calls (#221, opt-in):** with `HERMCP_APPROVAL_REQUESTS=1` a call that
  needs admin can wait for the owner on `/ledger/approvals`; off by default.
- **`secret_set` name policy (#219, breaking):** a `write` key may store credential names only;
  everything else needs admin.
- **Pre-push identity checks (#220, #223, #225):** the scanner no longer trips on non-secret example
  literals, accepts one bounded plus-address family of bot identities, and lets a tag-free template
  approve the bare bot address. Author and committer must still be the bot identity.
- **Documentation (#218):** the development guide states the Hermes Agent test target (current
  upstream main).

## Scope and test limits

- **Waiter-level exact-once is verified:** a real native waiter in an isolated `HERMES_HOME` receives
  the answer once, and re-delivery settles as already resolved.
- **The HTTP transport hop and scope enforcement are fixture-only:** the real HTTP hop and
  `SessionAuthority` scope enforcement are covered by fixtures and fake-gateway tests, not by a live
  end-to-end run against a real gateway.
- **Answer authorization is outside the `clarify` scope:** the `clarify` scope governs the question
  text. Answer authorization is separate and is not covered by it. Review the current scopes before
  enabling. A tighter answer-scope policy is follow-up work, not part of this release.

## Not in this release

- #227 (optional Ledger SSO sign-in), #228 (native dashboard tab) and #224 (Hermes approvals and
  questions on the approvals page) are open and stay out of v0.2.2.

## Verification

- Main CI green on the release base `9584df4ac93e613b0480f1b9946e2b23f201e510` (run 52103133449,
  conclusion `success`). No additional heavy local suite was run on the constrained host disk.