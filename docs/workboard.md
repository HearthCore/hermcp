# Workboard (MCP Apps)

`workboard` is one read-only overview of the work in progress. Clients with [MCP Apps](https://modelcontextprotocol.io/extensions/apps/overview) show it as a view; every other client gets the same data as JSON.

## What it shows

Each section is the answer of an existing tool and needs the right to call that tool. A section the key may not read is named in `hidden`.

| Section | Source | Limit |
|---|---|---|
| Health: `verdict`, reachable profiles, open counts | `ledger` | |
| Failing: cron jobs that will run again and failed last time | `cron_list` (`jobs.json`) | 10, all profiles |
| Failing: unsettled failed or lost runs | `inbox_list` | 10 |
| Bot chats: each profile's `Bot Chat` | `chat_named_chats` | 6 profiles |
| Running now | `agents_live` | 15 |
| Recent sessions (titles, no message text) | `sessions_list` | 5 per profile, 20 |
| Open Kanban cards | `kanban_list` | 30 of the current board |
| The key's own workstreams with runs and cards | `runs_active` for runs, `kanban_list` for cards | 10, 20 members each, 3 boards |

A workstream appears under a bot chat when one of its runs ran in that chat's session. A chat that was compacted since has a new session ID, so an older workstream then appears in its own list. Workstreams of other keys are never listed, not even for an admin.

When there are more profiles than the view reads, its footer says how many are shown and names the others (`profiles.not_shown`). Rows open on click and show the fields the answer already carries; opening a row reads nothing.

The view reads once when it opens and again on "Refresh". It does not poll. One `workboard` call counts as one call against the key's rate limit and writes one audit record.

## What a profile-restricted key sees

`workboard` is classified **own** in the pinning table: it reduces its whole answer to the key's profile(s), it does not take a `profile` argument, and it is therefore not registered `profile_aware` (a `profile` parameter would have to be forced back to the same set the handler already filters by). The filter is enforced at two points, not only inherited from the tools it calls:

- **Profile list** — `_allowed_profiles()` is the one place that decides which profiles exist for this key; a name outside `scopes.profiles` never enters the profile list, the session scan or the bot-chat scan.
- **Kanban rows** — every card row (the board section and the workstream members) passes `_in_scope()`, which drops a row whose `assignee` the key may not see. A foreign card is dropped, never copied with its title, id or board. `open` and `by_status` are recomputed from the kept rows.
- **Workstream cards** — a member card this key could not list is not named at all; the workstream reports `hidden_cards` with the count instead. The count is per workstream, so it never moves onto a different one.

`hidden` lists whole sections the key may not read. `hidden_cards` is narrower: a count of member cards inside a section the key *can* read, named nowhere.

Each delegated tool enforces its own scope too (`kanban_list` forces `--assignee` per profile, `agents_live` narrows to the key's profiles, `sessions_list` takes the profile it was handed). The tests in `tests/test_workboard.py` cover a pinned restricted key: the foreign card is absent, the foreign profile is absent from `profiles`/`sessions`/`bot_chats`, a second restricted profile is not reachable through the `board` argument, and an admin key still sees everything.

`_meta.profile` is `null` for this tool, deliberately: there is no single profile a Workboard answer belongs to. That is not a permission signal — the scope is enforced in the handler and is visible through `hermes_whoami` (`profile_restricted`, `bound_profile`).

Workboard puts unreadable sources in `errors`, including sources that return an error result.
An empty section with no corresponding error means the source returned no rows. The health section
can also carry the Ledger's plugin-host evidence status.

## Where it opens

| Client | In a conversation | Beside the chat | Without a prompt | Status |
|---|---|---|---|---|
| Official `@modelcontextprotocol/ext-apps` 2.2.0 host (`AppBridge`) in Chromium | yes | n/a | n/a | tested with sample data: handshake, first read, 900 px and 360 px |
| Claude | yes | [side panel](https://claude.com/docs/connectors/building/mcp-apps/display-modes) | [entry point](https://claude.com/docs/connectors/building/mcp-apps/entry-points) | documented, not tested; not enabled for every account |
| ChatGPT | yes | [thread entry point](https://developers.openai.com/plugins/build/extensions) | global entry point | documented, not tested |
| Other MCP Apps clients | yes | full screen if the client offers it | no | not tested |
| Terminal clients | no | no | no | JSON |

The standard parts are `_meta.ui.resourceUri`, `ui/initialize` and `ui/request-display-mode`. Two extras are added on top and ignored elsewhere:

- `_meta["openai/ui"].entrypoints` on the tool: opens the view from the client's sidebar (ChatGPT and Claude).
- `_meta.ui.preferredDisplayMode` on the resource: Claude opens its side panel without a click.
