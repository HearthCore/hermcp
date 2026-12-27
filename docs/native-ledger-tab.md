# Native Ledger tab: what works, and what does not

## Measured process contract

The Hermes runtime splits into two OS processes, verified on the live host:

| Process | Command | Holds |
|---|---|---|
| Gateway (`hermes`, PID 2650994) | the web server that serves the SPA | imports `dashboard/plugin_api.py` into **its own** interpreter (`hermes_cli/web_server_dashboard.py`, `_mount_one_plugin_api`) |
| hermcp (`python -m hermcp serve`, PID 1010915, `:9230`) | the Starlette app in `server.py` | the Ledger settings, the keystore, the session store, `ledger_native.publish()` |

They share no memory. `server.py:162` calls `ledger_native.publish(settings, self.ledger_sso)`, and
that writes a **module global** — which the gateway process does not have. `published()` in the
gateway therefore returns `(None, None)`.

## Unsupported

**The handoff route cannot mint a session when served by the gateway.** Measured in a child process
that never calls `publish()` — `tests/test_ledger_native_crossprocess.py`, which asserts it:

```
GET /api/plugins/hermcp/handoff  ->  503  {"detail": "ledger unavailable"}
```

No cookie is set. This is not a bug to paper over with a test that calls `publish()` in the same
interpreter; that test proves the *logic*, not the deployment.

What is proven and what is not:

| Claim | Status |
|---|---|
| The plugin is discovered and its routes mount on the gateway | verified (Hermes source, `_mount_one_plugin_api`) |
| Handoff policy, refusals, replay protection | verified in-process |
| A session minted by the handoff opens the real Ledger page | verified in-process |
| The gateway can reach hermcp's session store | **not possible today** — separate processes |
| The tab opens a Ledger session on a live deployment | **unverified / currently unsupported** |

## Smallest plugin-only bridge

hermcp already listens on `:9230` behind its public origin. The smallest supported bridge is an
HTTP call from the plugin to a hermcp endpoint that mints the session:

1. Add `POST /ledger/native/handoff` to hermcp that accepts the gateway-verified ticket, applies
   `policy_error`, and returns `Set-Cookie` for the #206 session.
2. `plugin_api.handoff` forwards the request over loopback/its public origin and passes the
   response's cookie through.

That keeps one session implementation (hermcp's), one authority (the gateway's ticket), and removes
the cross-process module global entirely. It is not implemented here: it needs a hermcp route that
does not exist yet, and shipping half of it would be a second authority.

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
