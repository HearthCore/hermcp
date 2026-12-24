# H.E.R.MCP for Claude Code

The SessionStart hook fetches `ledger` from H.E.R.MCP once when a Claude Code session starts and adds a compact summary to the session context: verdict, running runs within the key's allowed profiles, attention counts and the suggested next step. The hook is read-only and stores no secrets in the plugin.

## Installation

```text
/plugin marketplace add HearthCore/hermcp
/plugin install hermcp@hermcp
```

Then run `/reload-plugins` or start a new session.

## Configuration (environment variables only)

```bash
export HERMCP_API_KEY='hmcp_...'              # Read-only key, status (and inbox) toolsets
export HERMCP_URL='https://<your-host>/mcp'   # Optional; default: http://127.0.0.1:9230/mcp
```

Create the key locally; never commit it to the repository or plugin files:

```bash
hermes hermcp keys create --name claude-hermcp-status --access read --toolsets status,inbox --expires 30d
```

Without `HERMCP_API_KEY`, the hook does nothing. If H.E.R.MCP is unreachable, the request times out or the response is unexpected, the hook produces no output and exits with status 0.

## Testing

1. Without a key: `HERMCP_API_KEY= python3 claude-plugin/scripts/session_start.py; echo $?` → no hook output, exit status `0`.
2. With a key: `python3 claude-plugin/scripts/session_start.py` → one JSON line containing `hookSpecificOutput.additionalContext`.
3. Start a new session and ask: “What is the H.E.R.MCP status?”

## Notes

- The hook uses the MCP protocol directly (Streamable HTTP, Python standard library only).
- This read-only companion is versioned alongside H.E.R.MCP (0.2.0). Its context output may evolve in later releases.
