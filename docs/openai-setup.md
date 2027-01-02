# Connect H.E.R.MCP to OpenAI Dots and Codex

Create a private plugin for your own Hermes installation. You will connect through **OpenAI Secure MCP Tunnel**, sign in once with a H.E.R.MCP API key and verify the connection with a read-only request. The client then uses OAuth tokens. No separate identity provider is required.

**Before you start:** [Install H.E.R.MCP](../README.md#1-local-cli-setup) and confirm `curl -fsS http://127.0.0.1:9230/health` succeeds on the Hermes host. This example runs H.E.R.MCP, the tunnel client and a TLS reverse proxy on that same host. You need a DNS name you control, HTTPS, and permission to add a custom MCP server in your workspace.

## 1. Choose the addresses

Replace **hermcp.example.com** throughout with your dedicated HTTPS hostname. The examples use a reserved domain. OpenAI assigns the tunnel ID when you create the tunnel.

| Where | Value | Purpose |
|---|---|---|
| Tunnel profile | `http://127.0.0.1:9230/mcp` | Private Streamable HTTP destination |
| ChatGPT plugin connection | **Tunnel** → your `tunnel_…` ID | Select the same tunnel in your workspace |
| H.E.R.MCP public URL | `https://hermcp.example.com/mcp` | Stable OAuth resource identifier, including the path |
| OAuth issuer | `https://hermcp.example.com` | Origin without a path |
| OpenAI callback | `https://chatgpt.com/connector_platform_oauth_redirect` | Default allowed return address for ChatGPT |

The [tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) carries MCP traffic and discovery. H.E.R.MCP advertises ordinary HTTPS OAuth URLs. The browser must reach authorization and OpenAI must reach registration and token exchange directly. **This setup keeps MCP private but requires reachable OAuth routes.** An outbound tunnel alone cannot provide this login on a fully private host. See [tunnel OAuth routing](https://github.com/openai/tunnel-client/blob/master/docs/onboarding.md#oauth-protected-mcp-supported).

## 2. Enable OAuth on the Hermes host

As the Hermes service user, merge these values into the plugin's `.env` (normally `~/.hermes/plugins/hermcp/.env`, mode 0600). Keep existing required hostnames. Changing the resource URL can invalidate existing client connections.

```dotenv
HERMCP_HOST=127.0.0.1
HERMCP_PORT=9230
HERMCP_PUBLIC_URL=https://hermcp.example.com/mcp
HERMCP_ALLOWED_HOSTS=127.0.0.1,localhost,hermcp.example.com
HERMCP_OAUTH_DCR=1
```

Run `hermes hermcp oauth status`. **Only if uninitialized**, run the following once. Version 0.2.9 needs an initialized OAuth client even with dynamic client registration (DCR).

```bash
hermes hermcp oauth init --client-id hermcp-openai
```

Store the displayed static client secret privately. DCR obtains its own client registration. Leave an existing initialization intact. Restart H.E.R.MCP with its actual service manager, for example `sudo systemctl restart hermcp.service` for a system unit or `systemctl --user restart hermcp.service` for a user unit. Check `hermes hermcp oauth status` again for dynamic registration and the callback.

## 3. Publish only the OAuth routes

Point DNS at your proxy and serve a valid TLS certificate. Here is a complete Caddy site for a **dedicated** hostname. If you reuse a shared host, preserve its existing routes and consult the [deployment guide](deployment.md). Preserve Host, form bodies and Authorization. Keep credentials and OAuth query strings out of proxy logs.

```caddyfile
hermcp.example.com {
    @oauth path /.well-known/oauth-protected-resource /.well-known/oauth-protected-resource/mcp /.well-known/oauth-authorization-server /authorize /authorize/consent /register /token /revoke
    handle @oauth {
        reverse_proxy 127.0.0.1:9230
    }
    handle {
        respond 404
    }
}
```

Validate and reload your proxy. The browser uses `GET /authorize` and `GET` or `POST /authorize/consent`. OpenAI uses `POST /register`, `POST /token` and `POST /revoke`. The app serves the metadata below via GET. Avoid an extra proxy login on those routes. Configure [trusted proxy addresses](deployment.md) only for peers you control.

```bash
origin=https://hermcp.example.com
curl -fsS http://127.0.0.1:9230/.well-known/oauth-protected-resource/mcp
curl -fsS "$origin/.well-known/oauth-protected-resource/mcp"
curl -fsS "$origin/.well-known/oauth-authorization-server"
curl -sS -o /dev/null -w '%{http_code}\n' "$origin/mcp"
```

Both resource documents should advertise the same HTTPS resource and issuer from step 1. The authorization server document should list `/authorize`, `/register`, `/token`, `/revoke` on that origin and PKCE `S256`. The final public probe should return **404** with the dedicated Caddy site. The private tunnel still reaches the local MCP listener.

## 4. Start Secure MCP Tunnel

1. Open [Platform Tunnels](https://platform.openai.com/settings/organization/tunnels). Create a tunnel, associate the target ChatGPT workspace and the Platform organization used for Codex, then copy its ID. Creating requires **Tunnels Read + Manage**. Running or selecting requires **Read + Use**.
2. Create a [runtime API key](https://platform.openai.com/settings/organization/api-keys) in that organization with tunnel access. Keep it separate from the H.E.R.MCP key. The daemon needs outbound HTTPS to `api.openai.com:443`.
3. Install the [official tunnel-client binary](https://github.com/openai/tunnel-client/releases/latest) for your platform on the Hermes host. Verify its checksum and put it on your PATH. Run the following in Bash with your actual tunnel ID. Initialize the profile once.

```bash
read -rp 'Tunnel ID: ' TUNNEL_ID
tunnel-client init --sample sample_mcp_with_dcr --profile hermcp \
  --tunnel-id "$TUNNEL_ID" --mcp-server-url http://127.0.0.1:9230/mcp
```

Start the client in a dedicated shell. The [discovery trust setting](https://github.com/openai/tunnel-client/blob/master/docs/configuration.md#mcp-server) takes an origin without `/mcp`. The plaintext allowance is for this dedicated loopback profile only. Use HTTPS for a separate host.

```bash
read -rsp 'OpenAI tunnel runtime key: ' CONTROL_PLANE_API_KEY
echo
export CONTROL_PLANE_API_KEY
export MCP_OAUTH_TRUSTED_ORIGINS=https://hermcp.example.com
export HARPOON_ALLOW_PLAINTEXT_HTTP=true
tunnel-client doctor --profile hermcp --explain &&
  tunnel-client run --profile hermcp
```

Keep it running. In another terminal, check `curl -fsS http://127.0.0.1:8080/readyz` with the default health listener. For persistent operation, supply the same settings through your service manager and a protected secret store.

## 5. Choose the permissions for your plugin

Run **one** example as the Hermes service user in a separate private terminal. Copy the one-time `hmcp_…` value to a password manager. Never paste either key into a conversation.

**Personal operator.** This is a real admin-tier key across all profiles and toolsets. It can change configuration, manage services and answer approvals. Use it only for a trusted private installation. The example expires after 30 days. It leaves secret writes, dangerous tools, permanent approvals, owner decisions on the approvals page and inbox push disabled. Granting approval access to the agent doing the work can remove independent human review. Omit `--approvals` to keep that decision separate.

```bash
hermes hermcp keys create --name openai-operator --access admin \
  --profiles '*' --toolsets '*' --approvals --expires 30d
```

**Project coordination only.** Use this alternative for chats, sessions and Kanban without installation administration.

```bash
hermes hermcp keys create --name openai-project --access write \
  --profiles '*' --toolsets status,profiles,chat,sessions,kanban,inbox --expires 30d
```

OAuth inherits the key's limits. The `hermes` OAuth scope alone grants no extra privileges. See [key permissions](keys-and-scopes.md).

## 6. Create the private plugin and connect

1. Open **Plugins** in ChatGPT in the associated workspace. Choose **+ → Add custom MCP server**. Name it **H.E.R.MCP** and describe its purpose.
2. Choose **Connection → Tunnel** and select the tunnel from step 4 or paste its ID. Keep the loopback URL in the tunnel profile.
3. Choose **OAuth** with **Dynamic Client Registration** when offered. Use `hermes` if asked for a scope. Leave static client credentials empty for DCR. Review the risk warning, select **Create as a plugin**, review the discovered tools and install it. Connect when prompted during creation or installation.
4. Verify the browser is on your own HTTPS hostname. Enter the **H.E.R.MCP key** in the **API key** field and authorize the connection. The OpenAI runtime key stays with the daemon. The browser returns to ChatGPT after consent.
5. In **Codex in the ChatGPT desktop app**, open **Plugins** in the same workspace, install or enable the plugin if offered, and start a fresh session. Workspace policy and client support determine availability. The separate `tunnel-client codex plugin install` command installs tunnel management tooling. It does not register your Hermes server.

[Plugin creation](https://developers.openai.com/plugins/deploy/connect-chatgpt) · [OAuth and callbacks](https://developers.openai.com/plugins/build/auth/) · [Codex plugin availability](https://learn.chatgpt.com/docs/plugins)

### Local Codex CLI alternative

If Codex CLI runs on the Hermes host, you can connect directly over loopback without the tunnel. This creates a local MCP entry. Use a separate H.E.R.MCP key so you can revoke it independently.

```bash
codex mcp add hermcp --url http://127.0.0.1:9230/mcp --bearer-token-env-var HERMCP_CODEX_TOKEN
read -rsp 'Local H.E.R.MCP key: ' HERMCP_CODEX_TOKEN
echo
export HERMCP_CODEX_TOKEN
codex mcp get hermcp
codex
```

## 7. Check the connection and disconnect safely

In a new Dot or Codex conversation, select the plugin with `@` where available and try this request.

> Use H.E.R.MCP to read gateway status and list the profiles I can access. Report what you found. Do not start a run, change settings or restart services.

Check the tool calls and compare the profiles with your key's scope. A successful read verifies the plugin connection. [Event subscriptions](mcp-events-slices.md) require their own client support and test.

| Symptom | Check |
|---|---|
| Tunnel missing or offline | Check the workspace association, organization, runtime key, daemon and readiness endpoint. |
| Discovery fails | Verify both metadata URLs, local Host allowlist, trusted HTTPS origin and the profile's exact `/mcp` path. |
| Browser works but token exchange fails | Check public POST access to `/token` and `/register`, TLS and the resource URL. Keep the issuer free of `/mcp`. |
| Redirect rejected | Compare the exact callback shown by OpenAI with `hermes hermcp oauth status`. If different, add only that verified URL to `HERMCP_OAUTH_REDIRECT_URIS`, retaining existing callbacks. This comma-separated setting replaces defaults. Restart H.E.R.MCP. |
| Connected but a tool is missing | Check `hermes hermcp keys show openai-operator` with your chosen key name. Check [tool discovery](tool-surface.md), then refresh the plugin. |

To disconnect, remove the plugin connection, revoke its dedicated key with `hermes hermcp keys revoke openai-operator` (substitute the actual name), stop the dedicated tunnel client and retire its runtime key if unused. For the CLI alternative, run `codex mcp remove hermcp` and `unset HERMCP_CODEX_TOKEN`. Revoke that separate key as well.

**Verification scope.** The 0.2.9 OAuth flow was checked locally with the ChatGPT redirect, DCR, key consent, PKCE and MCP initialization. Profile creation was checked with tunnel-client v0.0.23. The Caddy configuration passed validation and the route filters were tested on loopback. A live workspace, DNS, TLS and plugin installation still need verification on your deployment.
