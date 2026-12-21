# HermCP MCP Events: shared slice contract

Status: integration contract for issues #130, #131 and #132. This document defines additive event slices on top of the #125 MCP Events implementation; it does not advertise or enable the new events by itself.

## Authority and invariants

The existing Inbox/Ledger is the sole authoritative event store. Reuse its persisted event identity/time and the existing signed durable subscription/outbox, webhook challenge, delivery retry/admission boundary, key-generation binding, revocation and unsubscribe lifecycle. Do not add a second store, watcher, dispatcher, polling loop, model call, or board-/profile-wide feed. Selectors are exact and opt-in. The existing `hermes.run.settled` event name, schema, run-ID selector, delivery behavior and clients remain compatible and unchanged.

A subscription has one exact selector, a nonempty explicit event-type filter, an expiry (default 24 hours, maximum 30 days, renewable and never beyond key expiry), and the existing unsubscribe semantics. Authorization is checked when subscribing and rechecked immediately before delivery against current key generation, scopes, selector ownership, expiry and revocation. An event is data, never authorization. Payloads contain only the schemas below and, optionally, an already-existing safe/redacted summary; never raw output, thinking, commands, comment text, approval rationale or arbitrary text. No raw text may be introduced by summary generation.

## Shared selector / event contract

| Slice | Exact selector | Event types | Payload data (all required unless noted) |
|---|---|---|---|
| #130 session turn | `{profile, session_id}` exact pair | `hermes.session.turn.settled` | `{profile, session_id, run_id, turn_id, status, timestamp}`; `summary` optional only when already available in safe/redacted form |
| #131 approval | exactly one of `{profile, session_id}` approval scope or `{approval_id}` exact ID; profile is part of the scope selector | `hermes.approval.requested`, `hermes.approval.decided`, `hermes.approval.cancelled`, `hermes.approval.expired` | `{approval_id, profile, session_id, event_type, timestamp}`; `decision` only on `decided`, fixed enum from existing approval state |
| #132 Kanban card | `{board, card_id}` exact pair | `hermes.kanban.task.status_changed`, `hermes.kanban.task.comment_added` | status: `{board, card_id, from_status, to_status, timestamp}`; comment: `{board, card_id, comment_id, timestamp}`; `author_id` optional only if permitted by current authorization |

Use the existing MCP Events envelope (`eventId`, `name`, `timestamp`, `data`, `cursor`) and deterministic/stable event identity across retry/restart. `timestamp` is the persisted observation time in UTC. Session events describe each actual visible terminal turn, including automatic native Kanban return turns and resumed turns, not only runs initiated by `chat_send`. Status events require an actual transition; comment events identify a newly appended comment, never its body. Per-subscription filters select only the event names listed for that selector; Kanban may additionally filter exact target status values. No wildcard selector or implicit broadening.

## Concrete extension points (current #125 base)

| Concern | Existing concrete seam | Slice rule |
|---|---|---|
| Event type registry/schema | `adapters/mcp_events.py`: `RUN_SETTLED`, `catalog()`, `run_settled()` | Add event definitions and payload validators here only if the implementation requires a shared catalog; preserve the existing run entry byte-for-byte in meaning and shape. Each slice owns its event-specific builder/validation module and tests; no generic schema framework is required. |
| Selector registry/validation | `adapters/mcp_events_service.py`: event RPC subscribe path and selector validation; `adapters/subscriptions.py`: `bind_subscription()`, `revalidate_key()`, `revalidate_subscription()` | Existing persistence is one-run shaped (`run_id`). Do not silently overload it with non-run selectors. Slice implementation must add a narrowly typed selector-kind and exact selector fields/validation to these seams, with durable migration and fail-closed behavior, or provide an equivalent additive seam demonstrated by tests. Never change current run selector semantics. |
| Ledger event emission | `adapters/inbox_store.py`: `Inbox` methods `terminal_event()` / `settle_watches()` and approval methods `open_approval()`, `settle_approval()`, `close_run_approvals()` | Emit/append from the existing transaction/state-transition path using the persisted ledger identity/time. Session/approval slices may add only their own event producer module and narrow call site. Kanban must use the existing Inbox/Ledger append path; no watcher or competing source. |
| Durable outbox delivery filter / authz | `adapters/mcp_events_worker.py`: event selection, delivery admission, `revalidate_subscription()` call; `adapters/mcp_events_service.py`: subscribe-time auth | Filter by exact selector and event type before admission, then recheck authorization/generation and revocation immediately before delivery. Reuse signed delivery in `adapters/mcp_events.py:signed_delivery`; do not create a second worker or outbox. |

These are current-base inspection points, not a promise that a broad abstraction exists. #125 currently implements only run-ID subscriptions. The slice owners must extend shared persistence/service/worker seams additively and add migration/recovery tests where required; this integration prep intentionally adds no speculative hooks.

## File ownership and integration order

| Paths | Ownership |
|---|---|
| `docs/mcp-events-slices.md` | This prep card only; canonical shared interface contract. |
| Shared files `adapters/mcp_events.py`, `adapters/mcp_events_service.py`, `adapters/subscriptions.py`, `adapters/mcp_events_worker.py`, `adapters/inbox_store.py`, their existing shared tests and any required Inbox schema migration | Shared conflict hotspot: never parallel-edit. The integration owner (this prep-card implementer) owns reconciliation. Slice PRs must target `bot/hermcp-events-integration`, keep changes minimal, and list exact touched shared paths. |
| New session-specific producer module/tests | #130 session slice only. |
| New approval-specific producer module/tests | #131 approval slice only. |
| New Kanban-specific producer module/tests | #132 Kanban slice only. |

Merge order on the integration branch is **session (#130) → approval (#131) → Kanban (#132)**. The integration owner rebases/reconciles each slice in that order, resolves shared seam conflicts once, then runs the integrated CI. If two slices need the same shared path, the later slice must build on the prior integrated head and make a minimal additive change; it must not independently choose a schema, selector representation or migration. No slice merges directly to main. No production deployment is part of this contract.

## Compatibility and acceptance boundary

Preserve all #125 authorization, key-generation/revocation, expiry, retry/admission, signature, SSRF/pinned-transport and privacy invariants. `hermes.run.settled` is unchanged. For all three slices, verify exact selector/filter rejection, nonmatching-event exclusion, delivery-time authorization/revocation, unsubscribe/expiry, stable retry identity, no duplicate emission and absence of forbidden text. Session tests cover automatic Kanban-return turns. Approval events are notifications only and never approve/execute. Kanban tests cover only exact card transitions/comments, with no board-wide stream. Full acceptance, independent QA and any live-client smoke test remain per issues #130–#132 and their downstream review; this document is not evidence that slices or live behavior exist.
