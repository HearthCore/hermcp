# Troubleshooting

The symptoms worth knowing before opening an issue.

[← README](../README.md) · [docs index](../README.md#documentation)

---

| Symptom | Likely cause / fix |
|---|---|
| `403 host not allowed` | The public hostname is missing in `HERMCP_ALLOWED_HOSTS`; add it (and `HERMCP_PUBLIC_URL`). |
| `401` on `/mcp` | Missing or wrong `Authorization: Bearer hmcp_...`; behind Pangolin make sure resource-level SSO/basic auth is **off** (it swallows the header). |
| Tool missing in `tools/list` | The key's `access`/`toolsets`/`profiles` or a `deny_tools` entry hides it; check `keys list`. |
| `serve` exits with code 75 | Another instance holds the lock or the port; see [Single instance](install.md#single-instance) and `hermes hermcp status`. |
| `ModuleNotFoundError` / odd `mcp` import errors | Run with the Hermes virtualenv's Python and unset a foreign `PYTHONPATH` (`env -u PYTHONPATH ...`). |
| Many tests fail locally (`No module named 'ruamel'` in a probe) | Run `scripts/run_tests.sh`; see Development. |
| Anything else | `hermes hermcp doctor` checks imports, permissions, lock, unit and proxy settings. |

## `413` on `/mcp` or `/inbox`

`POST /mcp` accepts bodies up to 1 MB, `POST /inbox` up to 8 KB. The limit is enforced while the body arrives: a
`Content-Length` over the limit is refused before any byte is read, and without the header (chunked uploads) the read
stops as soon as the running total passes the limit, so the process never buffers more than the limit plus one chunk.
Split a large batch into several requests.

## ChatGPT / Dots: tools work, but Events or the event bridge are missing

A healthy MCP connection and a successful tool refresh do not necessarily mean that the signed event bridge is enabled. H.E.R.MCP's MCP Events are opt-in, and `HERMCP_MCP_EVENTS` defaults to off.

1. In the **existing H.E.R.MCP service configuration** (the environment file actually read by `hermcp.service`, not an unrelated Hermes profile config), set:

   ```dotenv
   HERMCP_MCP_EVENTS=1
   ```

   Preserve existing values and file permissions; do not dump credentials or the entire environment. Each installation has its own effective service environment. `HERMCP_INBOX_APPROVALS` controls the inbox approval path and is not a substitute for enabling MCP Events.
2. Restart **only H.E.R.MCP** using the admin tool `hermcp_restart` (discover it with `hermes_search_tools` if it is not directly listed), or the appropriate systemd manager as described in [installation / systemd scopes](install.md#systemd-managers-of-gateway_restart-ops_gateway_logs-and-hermcp_restart). The Hermes gateway does not need a restart for this flag. Verify that H.E.R.MCP is healthy in its new process before proceeding.
3. In ChatGPT Web or the Desktop app, open the settings for the connected H.E.R.MCP app and select **Refresh tools**. Inspect the app's tool list: the **Events** section should appear beneath the read/write tool lists when the client supports event discovery. If you already have an open client session, reconnect or start a fresh session if the tool capabilities have not updated. The exact app label and tool counts may vary by version and key scope.

<img src="images/chatgpt-event-bridge.png" alt="ChatGPT app details showing Refresh tools and the Events section" width="540">

*Illustrative screenshot: user-provided UI example, AI-edited to correct product branding. Tool counts and the client UI may differ across versions; not evidence of additional capabilities.*

If Events are still missing, verify the **effective** service flag after restarting, client event support, current key scopes and the server's event catalog before changing network access or permissions. Do not expose additional endpoints or relax authentication merely to make discovery work. See [MCP events](mcp-events-slices.md).

If Events are listed but a subscription is rejected, check the event-specific selectors. For example, `hermes.approval.requested` currently accepts `profile` plus `session_id` (or an exact `approval_id`); `hermes.run.settled` requires `profile` plus `run_id`. These selectors are distinct; a run ID is not a valid approval-session filter. See [#262](https://github.com/HearthCore/hermcp/issues/262) for guidance improvements.
