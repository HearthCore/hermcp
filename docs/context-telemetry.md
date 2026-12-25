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
The native cache window includes its own last-cache-touch timestamp. The cache's warm
classification means only the stored native clock's matching route/generation evidence;
account or server changes not captured in that record cannot be verified. No automatic
prioritization or route change uses it. Expired, rewritten, mismatched, ended, unpriced or
unreadable sessions never receive an asserted warm state.

The reader uses the native read-only persistence interface and exact native model-history
projection (alternation repair, no ancestor/archived-history reconstruction, no session-meta
rows). The full priced prefix must match. A request-local budget limits observations to 20
sessions, 1,000 active rows and 2 MB per session, at most 4,000 rows/4 MB total; beyond the
budget occupancy/cache stay unknown. Two revision/row checks reject concurrent mutations.
No read output contains raw prompts, cache-route endpoint URLs, credentials or anchor hashes.
