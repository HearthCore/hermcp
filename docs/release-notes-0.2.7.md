# H.E.R.MCP v0.2.7

Observability and answer-shape release. An agent can now tell whether an event actually arrived,
learn what really happened to a run instead of guessing from a single status word, read a session
in one call, and see every open decision it is allowed to answer. Two silent misreports are fixed.
No new privileges, no new configuration.

## What shipped

- **See whether events arrive (#267):** refreshing a subscription answers with `deliveryStatus` —
  the last accepted delivery and the last error category — and `truncated` now distinguishes a cut
  catch-up from an abandoned delivery. A new `events_delivery_status` shows the key's own
  subscriptions with retry and abandon counts, so "no event arrived" can be told apart from "no
  event was sent".
- **A clear result for every run operation (#270):** `chat_send`, `chat_run_status`,
  `chat_run_steer` and `chat_run_cancel` carry an `outcome` block that separates admission,
  execution and completion, and names the effect, the evidence behind it, the watch state, whether
  a retry is safe, and the next action the key may run. Errors carry it too, so a failure says what
  was and was not applied instead of leaving it to be inferred. `gateway.capabilities` reports the
  hermcp build and whether runs, run watch and MCP events are available for the profile.
- **A session in one read (#269):** `sessions_get` with `inspect=true`, by `session_id` or
  `named_chat`, answers with the verified root and current session, active runs and their owner,
  open run-bound decisions, linked workstreams and the next read or write steps — instead of
  several calls that could disagree because they were taken at different moments.
- **Filter session events by reason (#268):** `hermes.session.updated` takes an optional `reasons`
  list (`attention`, `resolved`, `settled`, `failed`, `cancelled`, `expired`, `lost`). Without it
  nothing changes for an existing subscription.
- **Every open decision in one call (#271):** `ledger` with `decisions=true` lists the open
  approvals and clarifications of every profile the key may see, with the request text, the eligible
  choices and the exact typed answer call. Read-only; the write tools and their scopes are
  unchanged. A refusal now says whether the request was already decided, stale, replaced, expired or
  cancelled, and `chat_run_approval` takes an optional `execution_generation`.
- **Workstream subscriptions hear from delegated workers (#273):** when a worker delegated below a
  workstream run or Kanban card, at any depth, fails or waits for an approval,
  `hermes.workstream.updated` reports it with `member_kind: worker`. No new subscription is needed.
  Success and deliberate stops stay silent, so the signal stays worth reading. The
  `hermcp_turn_emitter` plugin now also registers a `subagent_stop` observer.

## Fixed

- **A source that fails no longer looks like an empty result:** `approvals_pending` names
  `unread_runs`, and the `ledger` digest names `approvals_unknown` profiles, instead of counting what
  could not be read as nothing — which previously made an unreadable Ledger look like an empty one.
- **`ledger` no longer rejects clients that add `_meta` (#266):** its own argument was named `_meta`,
  which collides with the MCP protocol's name for the same field, so a client that adds protocol
  metadata got `invalid_arguments`. The argument is now `provenance`; `_meta: true` is still
  accepted, and an object or `null` under `_meta` is ignored on every tool.

## Scope limits

- **The changes are verified by CI and the project's tests, not by live acceptance against a
  deployment.** This release is prepared from a green main; nothing here is claimed as exercised in
  production.
- **`deliveryStatus` reports what the server last knew.** It is the server's own record of a
  delivery, not a guarantee of what a client processed — a client that received and then dropped a
  message is indistinguishable from the server's side.
- **Session inspection is a snapshot.** It is consistent within one read, but it is not a
  subscription; use the event streams when convergence matters.
- **The `outcome` block describes the operation, not a guarantee of effect.** `safe retry` is an
  assessment of whether repeating the call can apply something twice, not a promise that the repeat
  will succeed.

## Not in this release

- **Marketplace Stage A (#236, #193) is not included.** It remains parked.
- **The native dashboard tab (#228) is not included.** It remains a separate follow-up.

## Upgrading

`plugin.yaml` carries the version, and so do `__init__.py`, both plugin manifests and the READMEs;
`docs/tools.html` embeds it in its footer and is regenerated with `python -m hermcp docs`. Nothing
here needs a new setting, and existing subscriptions, tools and scopes keep working unchanged; the
new fields are additive and only appear in answers. Reload the MCP connector in your client after
upgrading so it picks up the new tool metadata.
