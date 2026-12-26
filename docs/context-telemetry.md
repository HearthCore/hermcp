# Native context telemetry (#197)

This is an opt-in, read-only view of the existing Hermes state. It makes no model calls,
does not start a provider, fetch an account allowance, keep a cache warm, initiate compaction,
or read messages for display. It uses the configured instance and exact authorized profile/session.

## Native sources and semantics

Verified against Hermes Agent 1.1.1 source
[`110042b2e12d`](https://github.com/NousResearch/hermes-agent/tree/110042b2e12d77f5cc069a0c19311c8105ae614d).

| Field | Native producer | Semantics |
|---|---|---|
| Context occupancy | [`agent/usage_anchor.py`](https://github.com/NousResearch/hermes-agent/blob/110042b2e12d/agent/usage_anchor.py) | `_usage_anchor` and native `anchored_reading` validate the full provider-priced prefix against the model-history projection. Exact provider usage or provider usage plus the native delta estimate; otherwise unknown. Never cumulative billed input. |
| Context window and route | Same producer's `_context_route` | Last actual provider/model and provider-confirmed context length saved beside a reading, validated against the persisted route. A missing window stays unknown; catalog defaults and requested routes do not supply one. |
| Cache window | [`agent/prompt_cache_clock.py`](https://github.com/NousResearch/hermes-agent/blob/110042b2e12d/agent/prompt_cache_clock.py), native `usage.prompt_cache_clock` | Exact session, route, destination and archived-row context generation. Validated native stored guarantee vs estimated expiry, confidence and clock timestamp. An assumed minimum is not a guarantee. A non-OpenAI automatic OpenAI-spec declaration is displayed conservatively as assumed unless proven. Counters name the last **cache-touch** observation, not every request. Neither account identity nor a future cache hit is proven by a persisted clock. |
| Usage | [`gateway/session_usage.py`](https://github.com/NousResearch/hermes-agent/blob/110042b2e12d/gateway/session_usage.py), native session record | Stored cumulative session counters. Canonical uncached input + cache read + cache write = accounted prompt total; cache hit ratio = read / total. Never used as context size. API-call count is not turn count. |
| Compaction | [`agent/context_compressor.py`](https://github.com/NousResearch/hermes-agent/blob/110042b2e12d/agent/context_compressor.py), [`gateway/run_turn_hygiene.py`](https://github.com/NousResearch/hermes-agent/blob/110042b2e12d/gateway/run_turn_hygiene.py) | Actual engine, effective threshold (including runtime/model overrides and auxiliary ceiling), current phase and gateway safety trigger live in the owner process and are not persisted by these producers or returned by the REST run status. They remain unknown rather than being reconstructed from today's config. |

`as_of` is the read/snapshot time, not an asserted provider-response timestamp.
The native cache window includes its own last-cache-touch timestamp. `native_window_state` and the `native_*_until` fields describe only the historical native
clock's matching route/generation evidence;
account or server changes not captured in that record cannot be verified. Without current account binding the actionable `state` never becomes warm: it is at most
`potentially_warm`, and `reuse_hint` is null. Expired, rewritten, mismatched, ended, unpriced or
unreadable sessions have unknown actionable state.

The reader uses the native read-only persistence interface and exact native model-history
projection (alternation repair, no ancestor/archived-history reconstruction, no session-meta
rows). The full priced prefix must match. Prompt-only rewrites discard occupancy/cache observations because the native producer does not bind a new route to those anchors. A request-local budget limits observations to 20
sessions, 1,000 active rows and 2 MB per session, at most 4,000 rows/4 MB total; beyond the
budget occupancy/cache stay unknown. Two revision/row checks reject concurrent mutations. The size preflight is best-effort under a concurrent writer because the pinned native read-only backend does not expose a shared pinned transaction; a raced observation is discarded. Optional telemetry also refuses profile/database symlink aliases into other profiles or instances.
No read output contains raw prompts, cache-route endpoint URLs, credentials or anchor hashes.


## Existing tools (additive opt-in)

Pass `include_context: true` to an existing tool. Defaults preserve the legacy responses.
The key must also be authorized for `sessions_get` (profile, toolset and explicit deny rules).
No hidden fields or joins are read for a key without this permission.

- `sessions_get`: full `context` for the exact resolved session id.
- `sessions_list`: compact `context` on at most the bounded request budget's sessions.
- `runs_active`: compact current-session observations, only for the run owner or an authorized
  admin, using exact native API admission targets or proven workstream run/session association.
  Requested-only watch/session names never establish provenance; unknown targets are omitted.
- `chat_run_status`: full `context` for an exact, authorized GET run response and matching
  member proof when applicable. It describes the session at read time, not historical
  execution state. Existing `usage` remains unchanged; optional `context.run_status_usage` labels
  the native authority's per-run deltas (prompt total includes cache, cache split unreported)
  or legacy agent-instance cumulative counters (ambiguous default-zero fields omitted). Neither is used as context occupancy.
- `chat_send`: compact `context_snapshot`, phase `pre_admission`, sampled before POST for an
  exact existing session or unknown for a new session, explicitly labeled with the pre-read profile and session ID.
  A different converged target at admission or status observation omits the snapshot. Queued and resumed turns do not promise
  next-execution state. Requested route/options suppress the cache hint; replayed or unconfirmed
  admissions, dry-run and steer do not return a newly sampled snapshot as original evidence.

For example, after a native persisted reading with a confirmed window:

```json
{"session_id":"example","context":{"used_tokens":25500,"window_tokens":100000,"utilization_pct":25.5,"source":"provider_usage","cache_state":"potentially_warm","cache_native_window_state":"warm","cache_remaining_seconds":1700,"cache_confidence":"declared","compaction_remaining_tokens":null}}
```

A missing/invalid observation is omitted or has explicit unknown values; it never becomes a
zero-token or zero-TTL claim. This does not change run admission, execution or event identities.


## Native MCP return route

Existing subscriptions accept the optional top-level boolean `includeContext` in
`events/subscribe` (default false). Discovery advertises the optional
`context_snapshot` field in compatible event schemas. The snapshot is captured only when
an authorized, active opt-in exists; the bounded producer does not call models or providers.
The producer persists it alongside the original event, atomically in the Ledger, and the
same immutable observation is reused for retries, replay and direct workstream run events.
Event IDs, timestamps, selectors, delivery and base payloads are unchanged. The subscription
must still hold its existing event permission and `sessions_get` permission for the exact
source profile and the effective host ignore policy at delivery; narrowing, ignoring or revocation cannot disclose optional context.

- Run settled: exact terminal native response, matching native admission and generation;
  for workstreams also the exact established member/session proof. Lost, uncertain, legacy
  or conflicting responses carry the original event without context.
- Native session turn: base event only. The timeout-bounded native end-hook may continue
  after its owning turn has moved on, and no durable turn-ID-to-transcript-revision proof
  is supplied by the pinned producer. A hook task ID is not a gateway-run association.
- Cron settled: one exact native terminal cron admission and session in the correct
  profile; script-only or ambiguous associations omit context.
- Workstream: only copy the already stored exact run snapshot for its proven member and
  owner. No new read or inference from a member card, assignee or recent session.
- Kanban status: no native exact card-to-session causal proof exists; currently omit.

The compact snapshot labels the UTC observation time (`as_of`), source, session and
last-provider route, context/window, compaction headroom when known, cumulative API calls,
cache last-touch time, confidence and explicitly historical native absolute deadlines. `cache_account_binding` is
`unavailable` because the native producer does not persist account identity. An old
`cache_remaining_seconds` is a historical observation, not a fresh countdown; compare
absolute deadlines against current time. No raw content or credential-derived identifiers
are included. Missing evidence, capture budgets and failed optional reads leave base events
intact.
