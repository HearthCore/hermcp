# Keys and scopes

What a key may do, how a scope is spelled, and what an admin key can unlock.

[← README](../README.md) · [docs index](../README.md#documentation)

---

Keys are `hmcp_<id>_<secret>`, shown **once**; only an HMAC-SHA256 hash with a per-key salt
is stored (`~/.hermes/plugin-data/hermcp/keys.json`, mode 0600).

The server and `hermes hermcp keys ...` are two processes on that one file. Every write
(create, revoke, rotate, scopes, rename and the server's `last_used` flush) takes an `flock` on
`keys.json.lock` next to it, re-reads the file under the lock and changes only its own part. The
`last_used` flush (updated by the key itself and by OAuth access tokens issued for it, throttled per key) touches that one field of that one key, so it can never undo a CLI revoke,
rotate or scope change, nor bring back a deleted key. Changes are picked up by mtime (ns), size
and inode, not mtime alone. A revoke takes effect on the server's next read of the file; at
worst one request already in flight is served from the old view.

| Scope | Values | Meaning |
|---|---|---|
| `access` | `read` / `write` / `admin` | Coarse capability. Every tool carries one level. |
| `toolsets` | list or `*` | Which toolsets the key may see at all. Hidden tools never appear in `tools/list`. |
| `profiles` | list or `*` | Which Hermes profiles the key may touch. A key pinned to one profile cannot mutate global state. |
| `deny_tools` | list | Explicit per-tool blocklist, wins over everything. |
| `approvals` | bool | Approval content: the approval tools and every approval row in the inbox, runs, status, ledger and approval events. **Never implied by `*`** — must be set explicitly. |
| `secrets_write` | bool | Write-only secret tools (`secret_set`, …). Also never implied. A `write` key may set credential names (`…_KEY`, `_TOKEN`, `_SECRET`, `_PASSWORD`, `_PAT`), other names need `admin`; names that control sign-in, connections or execution (`HERMES_DASHBOARD_*`, `HERMCP_*`, `HERMES_API_*`, `API_SERVER_*`, `PATH`, …) are set on the host only. |
| `dangerous` | bool | Exfiltration / irreversible tools (`memory_reset`, `profiles_delete`). Denied by default, **not even `admin` + `*` unlocks them** — set it explicitly (`--allow-dangerous`). |
| `inbox_push` | bool | Deliver events into the inbox (`inbox_push`, `POST /inbox`). **Never implied** by `*` or `admin` — set it explicitly (`--inbox-push`). |
| `approvals_always` | bool | Answer an approval with `always` (permanent rule rewrite for that pattern). **Never implied** by `*` or `admin`: needs `access=admin` **and** this flag (`--approvals-always`); every grant is audited. |
| `decide_requests` | bool | Sign in to the Ledger approvals page with this key and decide approval requests for calls the key could make itself (tool and profile). **Never implied** (`--decide-requests`) — and that includes an OIDC sign-in: an SSO session must carry this scope on the mapped key just like a pasted key, because signing in proves identity, not authority. Whoever holds the token can approve, so never set it on a key an agent holds. |

Key examples:

```bash
# Alice: may talk to the `researcher` agent and use its kanban/sessions, nothing else.
# Pinned to one profile -> every profile-aware call defaults to `researcher`, other profiles are
# refused, and global writes (config of other profiles, plugins, …) are impossible.
hermes hermcp keys create --name alice-researcher --owner alice --access write \
  --toolsets chat,kanban,sessions,status --profiles researcher

# Read-only overview key (e.g. for a dashboard or a voice assistant), expires in 30 days
hermes hermcp keys create --name overview --access read --toolsets status,sessions,cron,kanban --expires 30d

# Your own admin key. `approvals` and `secrets_write` are opt-in flags, `--allow-dangerous`
# additionally unlocks memory_reset / profiles_delete — leave it off unless you need it.
hermes hermcp keys create --name admin-key --access admin --approvals --secrets-write

hermes hermcp keys list
hermes hermcp keys rotate alice-researcher      # new secret, same id; OAuth tokens minted from it die
hermes hermcp keys rename alice-researcher alice-r2   # metadata only; the token keeps working
hermes hermcp keys scopes alice-r2 --copy-from admin-key   # take over another key's scopes, token unchanged
hermes hermcp keys scopes alice-r2 --no-approvals --toolsets status,sessions   # switch single scopes on/off
hermes hermcp keys revoke <id> --delete
```

Every call is appended to `~/.hermes/plugin-data/hermcp/audit.jsonl` with key id, tool name,
profile, duration, access class, the door it came through and the argument *names* — never the
values. Secret-flagged tools record no argument names at all. Free text in a record is fully
masked; a failed audit sink drops the record and leaves at most one bounded diagnostic.
An approval records its **decision** (`once|session|always|deny`, or `invalid` for an option outside
that set) and whether it settled a pending item — but not the `session_key` or `request_id` it was
about: those are opaque per-conversation handles and every admin key can read this log. Contract and
rationale: docs/DESIGN.md, "What an approval decision records".

### Admin token and scopes at a glance

There is no default account: **the first admin key is created locally by whoever has shell
access** to the Hermes host, and it is shown exactly once.

```bash
hermes hermcp keys create --name admin-key --access admin      # prints hmcp_<id>_<secret>
```

| You want | Create the key with |
|---|---|
| Full control (treat like an SSH root key) | `--access admin` (add `--approvals`, `--secrets-write`, `--allow-dangerous` only if you need them) |
| Day-to-day operation without admin tools | `--access write --toolsets ...` |
| Monitoring / voice assistant | `--access read --toolsets status,sessions,cron,kanban --expires 30d` |
| One agent only (per user) | `--access write --profiles <profile> --toolsets chat,kanban,sessions,status` |

Rules to remember: `access` is a ceiling (`admin ⊃ write ⊃ read`); `approvals`, `secrets_write`,
`dangerous`, `inbox_push` and `approvals_always` are **never** implied by `*` or `admin`; tools
outside a key's scope are hidden from `tools/list` and refused when called anyway. The Claude.ai
connector inherits the scopes of the `hmcp_` key pasted on its consent page (see below).
`hermes hermcp keys list` shows scopes and last use; `keys rotate` / `keys revoke` take effect immediately.
`keys rename` and `keys scopes` only touch metadata — a running key keeps its token (the name and scopes are
not part of the hash), and the server picks the change up at the next request.

## What a `write` key cannot change

`access: write` does not allow changing what runs on the host or what guards it. [`config_policy.py`](../config_policy.py) decides:

| Change | `write` | `admin` |
|---|---|---|
| `mcp_servers`, `hooks`, `hooks_auto_accept`, `quick_commands` through `config_set` / `config_unset` | never | never |
| `plugins.entries.<id>.settings.*` and a few harmless settings (model, compression, memory limits, display) | yes | yes |
| every other config key, known or not | refused | yes |
| `plugins_enable` / `plugins_disable`, auxiliary `base_url` / `api_key`, `${VAR}` in an MCP server's URL or headers | refused | yes |
| `tools_enable` for `web`, `vision`, `video`, `image_gen`, `video_gen`, `x_search`, `tts`, `stt`, `todo`, `clarify`, `memory`, `session_search` | yes | yes |
| `tools_enable` for every other toolset (`terminal`, `file`, `code_execution`, `browser`, `cronjob`, `delegation`, `skills`, plugin toolsets, ...) and for MCP tools (`server:tool`) | refused | yes |
| `tools_disable` | yes | yes |

A refusal that an owner approval could lift returns `approval_unavailable` with a `guidance` field, unless [approval requests](#approval-requests) are on.

## Which systemd units the `ops` tools reach

`ops_gateway_logs` and `gateway_restart` work on the Hermes gateway units (`hermes-gateway`, `hermes-gateway-<profile>`). Further units need the owner's list, for every key including `admin`: `HERMCP_OPS_UNITS=nginx.service,my-worker`. Any other unit answers `unit_not_allowed` with guidance.

MCP servers: `mcp_add` adds HTTP servers only. Set up stdio servers with `hermes mcp add` on the host.

## Approval requests

Off by default. With `HERMCP_APPROVAL_REQUESTS=1` (needs `HERMCP_LEDGER=1` and `HERMCP_LEDGER_AUTH=key`), a call that needs admin records a request instead of only being refused.

1. The call returns `approval_pending` with `request_id`, `approve_at` and the remaining time.
2. The owner opens `/approvals` (the pre-0.2.3 `/ledger/approvals` redirects there), signs in and chooses **approve once** or **deny**. The card shows key, profile, tool, arguments (secrets hidden), the current value for config changes and the reason.
3. After approval the caller repeats exactly the same call. It passes once.

| Rule | Value |
|---|---|
| Unanswered request | expires after 15 minutes |
| Unused approval | expires after 10 minutes |
| Bound to | key, profile, tool, every argument and, for config changes, the current value |
| After deny | the same call gets `approval_denied` for 1 hour |
| Open requests | 3 per key |
| Restart | open requests, unused approvals and denials stay, with their original deadlines (`approvals.json` in the data dir, mode 0600, no argument values) |
| `dry_run` | creates no request |
| Never approvable | keys that run commands (`mcp_servers`, `hooks`, `quick_commands`, `hooks_auto_accept`), `dashboard.*`, reserved `.env` names, and tools that are admin-only |

Who can decide:

| Sign-in on `/approvals` | Sees | Decides |
|---|---|---|
| Hermes webapp username and password | everything | everything |
| OIDC sign-in (button on the page, when [OIDC](oauth.md#optional-hermes-self-hosted-oidc-sign-in) is configured) | own requests of the mapped key; with `approvals`, those within its scope | requests for a tool and profile the mapped key could use itself |
| hermcp key with `decide_requests` | own requests and those within its scope | requests for a tool and profile the key could use itself |
| hermcp key without it | own requests; with `approvals`, those within its scope | nothing |

A Bearer token, the Ledger read cookie and `?key=` never decide. The webapp login uses `dashboard.basic_auth` from `config.yaml`, or the `HERMES_DASHBOARD_BASIC_AUTH_*` variables visible to the hermcp service. A session lasts 30 minutes and ends when the password changes or the key is revoked or rotated. Use HTTPS when the page is reachable beyond the host.

This does not stop an agent that has a terminal on the host: it can read the files these logins rest on.

### Hermes' own approvals and questions

The same page shows what Hermes itself waits for, whatever the scope of the agent's key: the owner decides.

| Where it comes from | Approvals | Clarify questions |
|---|---|---|
| Runs hermcp knows (started with `chat_send`, or listed in the inbox) | yes | yes |
| Other gateway sessions (Telegram, ...), through the hermcp bridge | yes | no, not reachable from outside the gateway |

| Sign-in | Sees | Can answer |
|---|---|---|
| Hermes webapp login | everything | `once`, `session`, `deny`; clarify options, own text or skip |
| hermcp key with `approvals` and `decide_requests` | the profiles of the key | `once`, `deny`; a clarify question's text only with `clarify` |
| OIDC sign-in, mapped key has `approvals` | the profiles of the key | `once`, `deny`; a clarify question's text only with `clarify` |
| hermcp key with `approvals` only | the profiles of the key | nothing; a clarify's text is never shown without `clarify` |

The `clarify` scope governs clarification **content** — the question text and its options — and is
never implied by `approvals`: an answer is not permission (#205). A key or SSO sign-in without it
sees no clarify card at all, rather than a card whose question is visible and only the button is
withheld. `decide_requests` is what permits approving; the two are checked separately.

Answering a clarification therefore needs **both** its `clarify` scope and the `clarify_answer`
tool permission (`deny_tools` can withdraw it) — in addition to the approvals grant and the
profile bounds, never instead of them. Without either, the POST is refused and the gateway is
never called.

`always` is not offered on the page. Nothing is stored by hermcp: the prompts are read live, so a restart of hermcp loses none. Answers are audited without the text of a clarify answer. The page reloads itself every 20 seconds, except while a question with a text field is open.