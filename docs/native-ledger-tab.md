# Native Ledger tab: the transport verdict

**Verdict: not feasible with the supported gateway contract.** The tab cannot open a Ledger
session in a normal deployment. This is measured, not suspected, and every claim below names the
source it was read from or the test that runs it.

## The measured contract

Two OS processes:

| Process | Command | Holds |
|---|---|---|
| Gateway | the web server that serves the SPA | the ticket store, the plugin interpreter |
| hermcp | `python -m hermcp serve` on its own port | Ledger settings, keystore, session store |

The gateway imports `dashboard/plugin_api.py` into **its own** interpreter
(`hermes_cli/web_server_dashboard.py`, `_mount_one_plugin_api`). `server.py` publishes the Ledger
state into a module global, which the gateway does not have. Cross-process reach is zero.

What is proven and what is not:

| Claim | Status |
|---|---|
| The plugin is discovered and its routes mount on the gateway | verified (Hermes source, `_mount_one_plugin_api`) |
| Handoff policy, refusals, replay protection | verified in-process |
| A session minted by the handoff opens the real Ledger page | verified in-process |
| The gateway can reach hermcp's session store | **not possible** — separate processes |
| The tab opens a Ledger session on a live deployment | **not feasible** — see below |

## Why a bridge cannot be built on the supported contract

A bridge would have to carry the gateway's verification to hermcp. Every route to that fails:

**1. The ticket is single-use and already spent.** The gateway redeems
`X-Hermes-Gateway-Ticket` before the plugin runs
(`hermes_cli/dashboard_auth/native_http.py`, `_native_store` → `store.redeem`). `TicketStore.redeem`
(`gateway/runtime_bootstrap.py`) ends with `del self._entries[key]`: the ticket is consumed on
first use. By the time any plugin code runs there is no ticket left to forward — and re-presenting
one is refused by design (`PermissionError('invalid bootstrap ticket')`).

**2. The store is in the gateway's memory only.** `TicketStore` is an in-process dict keyed by
`sha256(ticket)`, with a 30 s TTL (`TTL_SECONDS = 30`). hermcp cannot read it, cannot validate a
ticket it is handed, and shares no secret with it. A forwarded string would be unverifiable there —
hermcp could only trust it, which is not authentication.

**3. The grant itself is not a credential.** `request.state.native_http_principal` is a dict of
`{profile_id, subject, purpose, capabilities, scope}` (`ledger_native._grant`). It is trusted
*inside* the gateway because the middleware put it there. Serialising it and posting it onward is a
claim, not proof: anything on the host could post the same body.

**4. Loopback is not authentication.** `_native_store` requires the peer to be the loopback
address and rejects a request carrying an `Origin` header — but that is a *weakening*, not a check
of identity: every local process satisfies it. Arbitrary loopback claims must not be trusted, and
correctly are not.

**5. No new key or widened admin right is allowed**, and each would be needed to make (2) or (3)
work: a shared secret between gateway and hermcp is a new credential, and having hermcp mint a
session for a caller it cannot verify is exactly the widening that is forbidden.

**6. The right place for a fix is the gateway, not hermcp.** A supported bridge needs the gateway
to hand hermcp something it can *verify* — e.g. a purpose-bound ticket minted by the gateway for
hermcp's origin with its own TTL, redeemed over an authenticated hermcp endpoint. That is a change
to the Hermes plugin contract, not something hermcp can do on its own.

## What that means today

```
GET /api/plugins/hermcp/handoff   ->  503  {"detail": "ledger unavailable"}
```

Measured in `tests/test_ledger_native_crossprocess.py`, which runs the plugin in a **child
process** that never calls `publish()` — the deployed arrangement. No cookie is set. The test
asserts the 503 and fails if the transport ever changes, so this document cannot silently drift.

The tab is consequently **not shippable as a way to open the Ledger**. What remains correct in
this branch, and is kept because it is right on its own terms:

- the opt-in gate and its independence from browser SSO (two negative tests, one per direction)
- the refusal policy: no grant → 401, bad policy → 403, replay → 409
- the native principal living in the bounded session record
- in-process proof that a minted session behaves like a real Ledger session

## Opt-ins are independent

| `HERMCP_LEDGER_SSO` | `HERMCP_LEDGER_NATIVE_HANDOFF` | SSO cookie | Native session |
|---|---|---|---|
| on | on | resolves | resolves |
| on | off | resolves | **refused** |
| off | on | **refused** | resolves |
| off | off | refused | refused |

Each session type is gated on the caller's measured state for *that* feature
(`test_native_on_does_not_revive_a_disabled_sso`, `test_native_off_refuses_a_native_session_even_with_sso_on`).
A disabled feature is not revived by the mere presence of a cookie.

## Where the native principal lives

In the session record (`_SessionRec.principal_id`), not in a side table. It therefore inherits the
record's expiry, revocation, pruning and the `MAX_SESSIONS` cap. `_native_ids` is gone; there is no
second place a native identity could survive a revoked or expired session.

## Decision needed

Either (a) the gateway contract grows a verifiable ticket for a second origin — a Hermes-side
change — or (b) the native Ledger tab is withdrawn and the Ledger stays reachable through the
browser and the desktop webapp link. This branch does not ship a third option that only works when
a test calls `publish()` in the same interpreter.
