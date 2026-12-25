# Workstream S6: native delegation and session lineage (#177)

Status: S6a is the read-only lineage reader. S6b adds exact native run-to-session evidence to the Ledger.
Delegate membership, hook registration, projected events and approval routing remain unimplemented.

## What the installed Hermes proves

Source read from `/usr/local/lib/hermes-agent` (Hermes checkout at `6ecdb1f596`, working tree dirty when read;
line numbers are from that tree). Nothing was executed live.

| Fact | Where | Status |
|---|---|---|
| `subagent_start` hook carries `parent_session_id`, `parent_turn_id`, `child_session_id`, `child_subagent_id`, `child_role`, `child_goal` | `agent/subagents/spawn.py` (invoke before the child runs, after `_attach_child`) | Proven in source. Fired in the process of the parent agent only. |
| `subagent_stop` carries `parent_session_id` and `child_session_id`, but `child_session_id` is resolved through `child_by_index` and may be `None` | `agent/subagents/results.py` `_fire_subagent_stop_hooks` | Proven in source. A `None` child id must fail closed. |
| Delegate child row: `model_config._delegate_from` names its parent row | `agent/subagents/sessions.py`, `persistence/sqlite/conversation/sessions.py` `_MARKERS` | Proven in source; durable in state.db. |
| Compression continuation: child `parent_session_id = P`, `P.end_reason = 'compression'`, child not `source='tool'`, no `_branched_from`/`_delegate_from`/`_reset_from` naming P | `agent/subagents/sessions.py` `_continues`; `persistence/conversation/lineage.py` `is_compression_child` | Proven in source; durable in state.db. |
| Branch / reset / new session: `_branched_from`, `_reset_from`; `/new` ends the parent with a reset reason | `persistence/sqlite/conversation/sessions.py`; `_schema_ddl.py` `_RESET_CHILD_SQL` | Proven; never followed. |
| In-place compression (`compression.in_place: true`) does not rotate the id | `agent/subagents/sessions.py` docstring on `_lineage_reader` | Source note only; no live check. |
| Delegate children of rotated segments are found through the compression chain | `persistence/conversation/lineage.py` `delegate_descendant_ids` | Proven in source; the reader implements the same walk. |

`acp_adapter/provenance.py` derives the same compression facts (`parent.end_reason == 'compression'`) and
states that delegate and branch children share `parent_session_id` but are not compaction boundaries.

## What H.E.R.MCP knew before S6b (the gap)

* `tools/chat.py` `_bind_run` records `session_id` as the **requested** argument of `chat_send`. For a
  new session that argument is `None`, and the native session id the gateway assigns is never stored.
  A run therefore has no proven run-to-session edge in `ws_nodes`. The gateway run status does return a
  `session_id` (`api_server_authority_runs.py`), but that binding was not verified against the agent's
  own `session_id` in this slice.
* Continued sessions are the only case where the bound id is known natively, and even then the run may
  have been compressed (the tip differs from the bound id), which the reader now resolves.
* Exclusivity: a session that the user also continues from the CLI, or a named/shared chat, can produce
  delegate children from turns that no workstream run started. Nothing in the ledger can distinguish
  those turns (`parent_turn_id` is not bound to a run). Attribution to a workstream by session alone
  is therefore not provable for shared sessions and stays out of scope.

## Slice in this PR (S6a): proven lineage reader

* `adapters/session_lineage.py`: `resolve(db_path, member_session_id) -> Lineage`.
  * Read-only connection (`mode=ro`) with one consistent SQLite read snapshot; writes nothing.
  * Forward compression chain from the member, one continuation per segment (two = ambiguous = fail closed).
  * Marked delegate children of every segment, in deterministic order (`started_at, id`).
  * Bounds: `MAX_HOPS` segments, `MAX_CHILDREN` children per session (more = `truncated`), cycle detection.
  * Statuses: `ok`, `missing`, `unreadable`, `ambiguous`, `truncated`. Only `ok` carries ids.
* `tests/test_session_lineage.py`: focused tests on synthetic state.db fixtures:
  positive delegate, delegate of a rotated segment, compression to tip, root-delegate marker inherited by a
  continuation; negative marker naming another parent, plain child, branch/reset children, `/new` after a
  reset, tool-sourced child, two continuations (ambiguous), self-parent cycle, unknown id, blank id,
  unreadable model_config, garbage database, other profile's store isolated, read-only refusal, bound
  truncation, replay and restart determinism, and a byte-identical file after resolve.

No hook, no ledger table, no event, no tool, no CLI, no config. Nothing runs in production from this slice.

## S6b: explicit run-to-session admission evidence

- The reservation stores the exact requested session and admission scope before POST. Replaying a different
  session cannot change this reservation. Only an exact admitted run, profile, owner and live workstream may
  receive a session association. Existing requested-only rows remain unproven; there is no heuristic backfill.
- Hermes 1.1.1 source (`110042b2e12d`), `gateway/platforms/api_server_runs.py`: the accepted POST at
  lines 602–612 does not include a session id; its status at lines 936–961 records the resolved target, with
  the new run id as the fresh session id. GET at lines 1360–1363 returns this status. Admission observes that
  exact run status; the run watcher retries when status or the native profile's state.db row was not yet present. The configured server home is used explicitly,
  not the surrounding process environment; ignored profiles are excluded.
  Admission evidence is not proof of execution or completion.
- The Ledger persists the proven native id separately from the original reservation. A fresh run must match
  the native fresh-session id or its unique proven forward compression chain; a continued run must equal the requested row or a unique forward compression
  chain. Missing rows, foreign profiles/runs, branches, resets, delegates and ambiguous chains are not inferred.
  A previously verified id can advance only over a proven forward chain. A session is never a workstream member
  in this slice, even when two admitted runs refer to the same session.
- The watcher reuses normal run status and makes at most five additional exact recovery reads per pass,
  deferring a pending member for 30 seconds; existing gateway backoff remains intact. No new event family.
- As in S3, a crash between recording an admission and binding its member can leave a reservation without
  a member. Reconciliation never creates membership from that gap; an exact same-request retry can recover
  a recorded admission. A replay whose original admission was never recorded remains unproven.

## Boundary and follow-up slices (S6c and later, not in this PR)

2. **S6c delegate membership.** Subscribe to `subagent_start` (in-process, parent profile only), accept a child
   only when `resolve(parent_profile_db, member)` is `ok` for exactly one workstream member, and write a
   `session` ws_node with `lineage_via='delegate'`. Needs the S6b edge and a restart reconciliation pass that
   calls `resolve` over the profile's members. No event kind yet.
3. **S6d continuation membership.** Use the compression chain from the reader to keep a member bound across
   rotations (`ws_nodes` keeps the bound id; delivery resolves the tip at read time).
4. **S6e delegated approvals and terminal turns.** Not provable today: the approval hook carries a
   `session_id` but no run id for a delegate, and `on_session_end` carries no workstream key. Needs a
   source check on approval payloads before any event is designed.
5. **Shared/named sessions.** Keep excluded until a per-turn run binding exists (see the gap above).

## Verification

* `env -u PYTHONPATH /usr/local/lib/hermes-agent/venv/bin/python -m pytest hermcp/tests/test_session_lineage.py -q`
  run from the parent of the `hermcp` worktree: 20 passed.
* Full suite and Ruff: recorded in the private card and PR body.
