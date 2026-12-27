# Keys and scopes

What a key may do, how a scope is spelled, and what an admin key can unlock.

[← README](../README.md) · [docs index](../README.md#documentation)

---

Keys are `hmcp_<id>_<secret>`, shown **once**; only an HMAC-SHA256 hash with a per-key salt
is stored (`~/.hermes/plugin-data/hermcp/keys.json`, mode 0600).

The server and `hermes hermcp keys ...` are two processes on that one file. Every write
(create, revoke, rotate, scopes, rename and the server's `last_used` flush) takes an `flock` on
`keys.json.lock` next to it, re-reads the file under the lock and changes only its own part. The
`last_used` flush touches that one field of that one key, so it can never undo a CLI revoke,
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

A refusal that an owner approval could lift returns `approval_unavailable` with a `guidance` field. No approval channel exists yet.

## Which systemd units the `ops` tools reach

`ops_gateway_logs` and `gateway_restart` work on the Hermes gateway units (`hermes-gateway`, `hermes-gateway-<profile>`). Further units need the owner's list, for every key including `admin`: `HERMCP_OPS_UNITS=nginx.service,my-worker`. Any other unit answers `unit_not_allowed` with guidance.

MCP servers: `mcp_add` adds HTTP servers only. Set up stdio servers with `hermes mcp add` on the host.

