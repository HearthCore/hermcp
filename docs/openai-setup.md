# Connect H.E.R.MCP to OpenAI Dots and Codex

**Start with your Dot.** Open [ChatGPT Dots](https://chatgpt.com/dots) in the workspace where you want to use Hermes. Create or select your Dot. This guide enables [MCP Events](https://developers.openai.com/plugins/build/mcp-events) so your Dot can follow a task and bring the result back to you. Your workspace must allow Dots, custom plugins and event-triggered tasks.

**Codex or on-demand calls only?** Skip Dot setup, use the opt-out in step 1 and follow the on-demand path in step 4.

Start with [H.E.R.MCP installed](../README.md#1-local-cli-setup), a working HTTPS hostname and permission to add a custom MCP server in ChatGPT. Replace `hermcp.example.com` with your hostname throughout.

**Already using Pangolin, Cloudflare Tunnel or another reverse proxy?** Keep it. Choose how OpenAI should reach Hermes.

| Goal | Publish through your proxy | Choose in ChatGPT |
|---|---|---|
| **A · Use existing HTTPS** — simplest if your endpoint is already reachable | OAuth routes and authenticated `/mcp` | Server URL · `https://hermcp.example.com/mcp` |
| **B · Keep MCP private** | OAuth routes only | Tunnel · your OpenAI `tunnel_…` ID |

Both options use the same OAuth login. A Pangolin or Cloudflare tunnel can provide public HTTPS for either option. Only **B** needs OpenAI Secure MCP Tunnel. Its [OAuth routing](https://github.com/openai/tunnel-client/blob/master/docs/onboarding.md#oauth-protected-mcp-supported) still requires the browser and OpenAI to reach the HTTPS authorization server.

## 1. Set up H.E.R.MCP

As the Hermes service user, merge these settings into `~/.hermes/plugins/hermcp/.env` (mode 0600). Keep any required existing hosts. The HTTPS URL identifies the OAuth resource in both options. Changing it can invalidate existing connections.

```dotenv
HERMCP_HOST=127.0.0.1
HERMCP_PORT=9230
HERMCP_PUBLIC_URL=https://hermcp.example.com/mcp
HERMCP_ALLOWED_HOSTS=127.0.0.1,localhost,hermcp.example.com
HERMCP_OAUTH_DCR=1
HERMCP_MCP_EVENTS=1
HERMCP_INBOX_WATCHER=1
```

**Dot updates are on in this example.** The server ships with MCP Events off. The watcher tracks runs and H.E.R.MCP sends signed updates for authorized subscriptions over outbound HTTPS. Both connection options use the same settings. No extra inbound callback route is needed.

**Opt out** by setting `HERMCP_MCP_EVENTS=0` on a dedicated installation. Keep the watcher for inbox and status checks. On a shared installation, leave other clients’ settings intact and skip creating a Dot subscription.

Run `hermes hermcp oauth status`. If uninitialized, run `hermes hermcp oauth init --client-id hermcp-openai` once and store the static secret privately. Version 0.2.9 needs this initialization even with dynamic client registration (DCR). Restart **hermcp.service** using `sudo systemctl restart hermcp.service` or `systemctl --user restart hermcp.service` for a user unit.

### Choose one plugin key

Save the one-time `hmcp_…` value in a password manager for step 4. Never paste secrets into chat.

**Personal operator** · Admin access across all profiles and toolsets, including configuration changes, service management and approval decisions. Use only in a trusted private workspace. Omit `--approvals` for independent human review. Secret writes, dangerous tools, permanent approvals, owner decisions on the approvals page and inbox push stay disabled.

```bash
hermes hermcp keys create --name openai-operator --access admin \
  --profiles '*' --toolsets '*' --approvals
```

**Project coordinator** · Chats, sessions and Kanban without installation administration.

```bash
hermes hermcp keys create --name openai-project --access write \
  --profiles '*' --toolsets status,profiles,chat,sessions,kanban,inbox
```

**Optional expiry.** These API keys have no expiration date by default. To limit a key to 30 days, append `--expires 30d` to the last line of either command. OAuth inherits the [key permissions](keys-and-scopes.md).

## 2. Route HTTPS through your preferred proxy

Use a valid certificate for your hostname. Forward these **exact paths** to `http://127.0.0.1:9230` without rewriting them. Loopback assumes the proxy connector shares the Hermes host network. In a separate container or on another host, use a protected, reachable private upstream and adjust the listener accordingly.

| Publish for | Paths |
|---|---|
| A and B · Discovery | `/.well-known/oauth-protected-resource`, `/.well-known/oauth-protected-resource/mcp`, `/.well-known/oauth-authorization-server` |
| A and B · Login | `/authorize`, `/authorize/consent`, `/register`, `/token`, `/revoke` |
| A only · Streamable HTTP | `/mcp` |

Preserve Host, Authorization, query strings and request bodies. Keep H.E.R.MCP authentication enabled. An extra proxy sign-in on these paths can block OpenAI. Leave unrelated services protected and keep credentials and OAuth queries out of logs.

**Pick one proxy.** The examples below use a dedicated hostname. On a shared hostname, keep existing routes and access policies.

<details>
<summary><strong>Pangolin / Newt</strong> · Add path targets to a public resource</summary>

Select the HTTPS resource and the Newt site that can reach Hermes. Under **Targets**, add one HTTP target per path above, using port `9230`, **Exact** matching and no rewrite. Keep any catch-all pointed away from H.E.R.MCP. If the existing resource requires interactive SSO, use a dedicated resource for this integration so other apps retain their protection.

[Pangolin targets](https://docs.pangolin.net/manage/resources/public/targets) · [H.E.R.MCP deployment details](deployment.md)

</details>

<details>
<summary><strong>Cloudflare Tunnel / cloudflared</strong> · Route a published hostname by path</summary>

Point the hostname at your Cloudflare Tunnel. For a [locally managed tunnel](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/local-management/configuration-file/), merge these ingress rules into its config. **B** is shown. For **A**, add the second rule for `/mcp` by uncommenting its three lines. Keep one final catch-all after all other services.

```yaml
ingress:
  - hostname: hermcp.example.com
    path: '^/(\.well-known/(oauth-protected-resource(/mcp)?|oauth-authorization-server)|authorize(/consent)?|register|token|revoke)$'
    service: http://127.0.0.1:9230
  # - hostname: hermcp.example.com
  #   path: '^/mcp$'
  #   service: http://127.0.0.1:9230
  - service: http_status:404
```

For a dashboard-managed tunnel, use the same hostname, path expressions and service in published application routes. Avoid a broader rule that also sends unmatched requests to H.E.R.MCP.

</details>

<details>
<summary><strong>Caddy</strong> · Copy a dedicated site configuration</summary>

**B** is shown. For **A**, append ` /mcp` to the end of the `@oauth path` line.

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

</details>

**NGINX, Traefik or another proxy** · Use the same path table with exact matches. For A, allow streaming responses and disable response buffering on `/mcp`. Apply your changes using your proxy's normal deployment process.

## 3. Start the OpenAI tunnel if needed

**A · Existing HTTPS** — go straight to [step 4](#4-install-and-try-the-plugin).

<details>
<summary><strong>B · Private MCP</strong> · Create and start your OpenAI tunnel</summary>

Run [OpenAI Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) on the Hermes host.

1. Open [Platform Tunnels](https://platform.openai.com/settings/organization/tunnels). Create a tunnel, associate the target ChatGPT workspace and the Platform organization used for Codex, then copy its ID. Creating requires **Tunnels Read + Manage**. Running or selecting requires **Read + Use**.
2. Create a [runtime API key](https://platform.openai.com/settings/organization/api-keys) in that organization with tunnel access. Keep it separate from the H.E.R.MCP key. The daemon needs outbound HTTPS to `api.openai.com:443`.
3. Install the [official tunnel-client binary](https://github.com/openai/tunnel-client/releases/latest) for your platform on the Hermes host. Verify its checksum and put it on your PATH. Run the following in Bash with your actual tunnel ID. Initialize the profile once.

```bash
read -rp 'Tunnel ID: ' TUNNEL_ID
tunnel-client init --sample sample_mcp_with_dcr --profile hermcp \
  --tunnel-id "$TUNNEL_ID" --mcp-server-url http://127.0.0.1:9230/mcp
```

In a dedicated shell, supply the OpenAI runtime key. Discovery trusts the HTTPS issuer **without** `/mcp`. Allow plaintext only for this loopback profile. Use HTTPS across hosts.

```bash
read -rsp 'OpenAI tunnel runtime key: ' CONTROL_PLANE_API_KEY
echo
export CONTROL_PLANE_API_KEY
export MCP_OAUTH_TRUSTED_ORIGINS=https://hermcp.example.com
export HARPOON_ALLOW_PLAINTEXT_HTTP=true
tunnel-client doctor --profile hermcp --explain &&
  tunnel-client run --profile hermcp
```

Leave the client running. For persistent use, supply these settings through a service manager and secret store.

</details>

## 4. Install and try the plugin

1. Open **Plugins → + → Add custom MCP server** in the target ChatGPT workspace. Name it **H.E.R.MCP**.
2. Choose **Server URL** and enter `https://hermcp.example.com/mcp` for A, or **Tunnel** and select the OpenAI tunnel from step 3 for B.
3. Select **OAuth** with **Dynamic Client Registration** when offered. Use scope `hermes` if asked. Leave static credentials empty for DCR. Review the warning, choose **Create as a plugin**, review the tools and install.
4. When prompted, confirm your own HTTPS hostname and enter the **H.E.R.MCP API key** from step 1. Authorize and return to ChatGPT.

### Follow your first run with a Dot

Open your Dot in the same workspace and select H.E.R.MCP in the conversation. If prompted, connect the plugin and review its allowed actions. On mobile, use [your Dot’s profile → Customize → Plugins](https://help.openai.com/en/articles/20001530-getting-started-with-your-dot). For an existing connection, use **Refresh tools** in the plugin settings after enabling events, then start a fresh conversation.

Both example keys include `chat` and `inbox`. Choose a profile served by the Hermes gateway and try this prompt. It starts one real run.

> Use H.E.R.MCP to start a fresh Hermes session on the default profile. Ask it to draft a three-item release checklist without tools or file changes. Subscribe to completion or failure for this run only. Confirm whether the subscription succeeded. When it finishes, read back the result and send me the checklist or explain the failure. If you cannot subscribe, tell me and check the same run without starting another.

**What to expect** · Your Dot should confirm the watch and report the outcome in the conversation. A run can finish before the subscription is ready. A direct result in that case confirms execution only. For longer projects, ask separately for supported approval or clarification notifications. Each decision still requires authorization.

### On-demand calls and Codex

In Codex in the ChatGPT desktop app, open **Plugins** in the same workspace and enable H.E.R.MCP if available. The tunnel management plugin is separate. In a new conversation, select H.E.R.MCP with `@` where available and try this request.

> Use H.E.R.MCP to read gateway status and list the profiles I can access. Do not start a run or change settings.

[Plugin creation](https://developers.openai.com/plugins/deploy/connect-chatgpt) · [OAuth and callbacks](https://developers.openai.com/plugins/build/auth/) · [Codex plugin availability](https://learn.chatgpt.com/docs/plugins)

## Troubleshooting

<details>
<summary>Tools work but your Dot gets no updates</summary>

- **No Events section:** Check both flags in the effective service environment, restart H.E.R.MCP and refresh the plugin’s tools. See the [illustrated troubleshooting guide](troubleshooting.md#chatgpt--dots-tools-work-but-events-or-the-event-bridge-are-missing).
- **Subscription refused:** Use the same key that started the run. Check `chat_send` returned `watch.registered=true`. The `hermes.run.settled` subscription needs that exact `profile` and `run_id`. A run watch alone does not subscribe your Dot.
- **No notification:** Ask your Dot to check `events_delivery_status` and read `chat_run_status` for the same run. Check outbound HTTPS to the client’s callback. [Delivery and recovery](mcp-events-slices.md#delivery-health-and-recovery-267)

</details>

<details>
<summary>Connection or login failed? Check the affected route</summary>

```bash
origin=https://hermcp.example.com
curl -fsS http://127.0.0.1:9230/.well-known/oauth-protected-resource/mcp
curl -fsS "$origin/.well-known/oauth-protected-resource/mcp"
curl -fsS "$origin/.well-known/oauth-authorization-server"
curl -sS -o /dev/null -w '%{http_code}\n' "$origin/mcp"
```

Both resource documents should advertise `https://hermcp.example.com/mcp` with issuer `https://hermcp.example.com`. Look for PKCE `S256` and the registration endpoint in the authorization server metadata. For A, an unauthenticated MCP call should be refused. For B, expect 404 on a dedicated hostname. For a tunnel using the default health listener, try `curl -fsS http://127.0.0.1:8080/readyz`.

| Symptom | Check |
|---|---|
| Tunnel missing or offline | Check the workspace association, organization, runtime key, daemon and readiness endpoint. |
| Discovery fails | Verify both metadata URLs, local Host allowlist, trusted HTTPS origin and the profile's exact `/mcp` path. |
| Browser works but token exchange fails | Check public POST access to `/token` and `/register`, TLS and the resource URL. Keep the issuer free of `/mcp`. |
| Redirect rejected | The default callback is `https://chatgpt.com/connector_platform_oauth_redirect`. Compare the exact callback shown by OpenAI with `hermes hermcp oauth status`. If different, add only that verified URL to `HERMCP_OAUTH_REDIRECT_URIS`, retaining existing callbacks. This comma-separated setting replaces defaults. Restart H.E.R.MCP. |
| Connected but a tool is missing | Check `hermes hermcp keys show openai-operator` with your chosen key name. Check [tool discovery](tool-surface.md), then refresh the plugin. |

</details>

<details>
<summary>Using Codex CLI directly on the Hermes host?</summary>

If Codex CLI runs on the Hermes host, you can connect directly over loopback without the tunnel. This creates a local MCP entry. Use a separate H.E.R.MCP key so you can revoke it independently.

```bash
codex mcp add hermcp --url http://127.0.0.1:9230/mcp --bearer-token-env-var HERMCP_CODEX_TOKEN
read -rsp 'Local H.E.R.MCP key: ' HERMCP_CODEX_TOKEN
echo
export HERMCP_CODEX_TOKEN
codex mcp get hermcp
codex
```

</details>

## Disconnect

Remove the plugin connection. Revoke its dedicated key with `hermes hermcp keys revoke openai-operator` (substitute the actual name). For B, stop the dedicated OpenAI tunnel client and retire its runtime key if unused. For the CLI alternative, run `codex mcp remove hermcp` and `unset HERMCP_CODEX_TOKEN`. Revoke that separate key as well.

**Verification scope.** The 0.2.9 OAuth flow was checked locally with the ChatGPT redirect, DCR, key consent, PKCE and MCP initialization. Profile creation was checked with tunnel-client v0.0.23. Both routing options were checked with cloudflared ingress rules and Caddy on loopback. Pangolin, Cloudflare, public DNS, TLS and the OpenAI workspace were not tested live.
