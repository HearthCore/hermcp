# Native Ledger route: the peer-uid bridge

**Verdict: a read-only native route is feasible on the supported contract — by bridge, not by
ticket forwarding.** The route reports Ledger status; it does not open a browser Ledger session on
its own, and it never becomes a second place where identity is decided.

## What #228 got right, and the one thing it did not use

#228 measured the deployment correctly and its refusals are sound. Its conclusion — "not feasible,
needs a gateway change" — holds for every transport built on *forwarding a claim*:

| Attempt | Why it fails | Still true? |
|---|---|---|
| Forward `X-Hermes-Gateway-Ticket` | `TicketStore.redeem` does `del self._entries[key]`: single-use, spent before the plugin runs | yes |
| Read the gateway's `TicketStore` | in-process dict, 30 s TTL, no shared secret | yes |
| Serialise `request.state.native_http_principal` | a dict the middleware put in memory; any local process can post the same body | yes |
| Rely on loopback | every local process satisfies it; a weakening, not a check | yes |
| Add a shared secret / new key | a new credential, and hermcp minting sessions for unverifiable callers widens rights | yes |

What was not exercised is the one channel that does not carry a claim: a host-local **Unix socket**,
where the kernel attests the connecting process. `bridge.py` already runs exactly this for approvals
(`SO_PEERCRED`, uid equality, `0600` socket in a `0700` dir). `ledger_bridge.py` reuses that
arrangement for Ledger *reads* and adds no write path to copy.

## What this branch adds

| Piece | Role |
|---|---|
| `ledger_bridge.py` | `0600` AF_UNIX socket in hermcp's data dir; `SO_PEERCRED` uid check before any byte is read; two read ops only (`status`, `projections`); bounded line length; fail-closed on parse doubt |
| `server.py` lifespan | publishes the listener while the standalone server serves, and only then |
| `dashboard/plugin_api.py` | the `/api/plugins/hermcp/ledger*` route; a relay that turns any bridge failure into `503`, never an empty `200` |
| `dashboard/manifest.json` | the `api` file Hermes needs to mount the route |

## Identity: what counts and what does not

`web_server._require_token` returns early for **both** `has_plugin_activation_token(request)` and
`request.state.native_http_principal` / `hosted_http_authenticated`. So the hosted plugin's
`authenticated` bool and the activation token prove one thing only: the route guard passed. They are
**not** Ledger identity, and this route treats them as such — it reads neither.

Identity is the peer credential of the socket connection, which the connecting process cannot forge.
An absent socket, a wrong uid, a malformed line or a refusing bridge are all refusals.

## Modes

| Mode | Route behaviour |
|---|---|
| In-process (same interpreter, Ledger present) | bridge answers `status`/`projections` |
| `plugins.isolation: host` | the route still runs in the plugin host and still asks the bridge; if the socket is absent or the uid does not match, **refused** |
| Standalone Ledger with its own SSO | unchanged — `ledger_sso.py` is untouched on this branch |

No isolation setting is disabled and no principal is synthesised: an absent typed principal is a
refusal, not a default.

## Test matrix

| Case | Test |
|---|---|
| genuine read (status) | `test_status_reports_the_standalone_surface` |
| owner-only socket | `test_the_socket_is_owner_only` |
| write attempt refused | `test_write_ops_are_refused_by_name[answer/write/set/mutate/delete/approve]` |
| extra fields refused | `test_extra_fields_are_refused_even_on_a_read_op` |
| forged header | `test_a_forged_header_cannot_smuggle_an_op` |
| activation token alone | `test_an_activation_token_is_not_identity` |
| wrong peer uid | `test_a_foreign_peer_uid_gets_nothing` |
| host isolation fail-closed | `test_no_published_ledger_is_a_refusal`, `test_an_absent_socket_is_a_refusal_not_a_default` |
| malformed / oversized input | `test_malformed_and_oversized_inputs_get_nothing`, `test_an_oversized_line_is_dropped` |
| route refuses without a bridge | `test_no_bridge_is_a_503_not_an_empty_200` |
| route ignores forged gateway state | `test_a_forged_principal_in_state_changes_nothing` |
| no identity in the answer | `test_the_answer_carries_no_identity_fields`, `test_the_route_answers_no_identity_fields` |
| no write entry point at all | `test_the_module_exposes_no_write_entry_point`, `test_the_route_exposes_no_write_verb` |

## What remains unproven

A **browser Ledger session minted through this route**. The bridge proves the route can report state
across the process boundary under kernel-attested identity; carrying that into a Ledger session
cookie still needs the gateway to hand over something hermcp can verify, which is contract work on
the Hermes side and deliberately out of scope here.
