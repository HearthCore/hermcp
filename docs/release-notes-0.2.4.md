# H.E.R.MCP v0.2.4

MCP Apps release. Two features become visible in clients that render MCP Apps, one adds the
read-only Ledger route foundation behind the dashboard, and one fixes provider login output.
Nothing changes for an existing deployment unless it is configured to use it.

## What shipped

- **Ledger card in the chat (#234):** clients that support the `io.modelcontextprotocol/ui`
  extension show a card next to a `ledger` call — verdict, counts, running runs, waiting agent
  commands — with a button to the canonical `/approvals` page. The card decides nothing: a click
  travels over the same connection and the same key as the agent's calls, so it cannot be told apart
  from an agent call and the button only asks the client to open the page where the owner signs in.
  Clients without MCP Apps keep the same text digest as before, and there is nothing to configure.
- **Workboard (#235):** `workboard` gives one read-only overview of bot chats, running agents,
  recent sessions, the key's workstreams and open Kanban cards. Each section is the answer of an
  existing tool and needs the right to call that tool; a section the key may not read is named in
  `hidden` rather than silently dropped. A profile-restricted key only ever sees the profiles it is
  scoped to. MCP Apps clients show it as a view; every other client gets the same JSON.
- **Read-only native Ledger route, foundation (#237):** the gateway's plugin route now reads the
  standalone server's Ledger projections over a host-local `0600` socket in a `0700` directory.
  Identity is the kernel-attested peer credential (`SO_PEERCRED`), not a forwarded ticket — a
  serialised principal or a loopback address proves nothing, so neither is consulted. The data root
  is bound to the profile, and a hosted server refuses before any loopback attempt. The channel
  answers exactly two read operations, has no write path, and publishes and unpublishes with the
  server's lifecycle. A request admitted only by a plugin activation token or a hosted bare boolean
  is refused with `401`.
- **Provider login output under load (no issue):** the PTY reader stopped on the first short read
  instead of draining until the stream settled. A CLI that prints its URL and then its prompt in two
  reads could lose the second one, so the parsed `url`/`code` and the tail transcript disagreed —
  observed once as an order- and load-dependent failure in CI, not a plain flake. The reader now
  drains until 400 ms of silence or the deadline, and derives both from the accumulated transcript.
  A single-write CLI pays about 0.4 s instead of the whole wait.

## Scope limits

- **The native dashboard tab is still not in this release.** #237 is the route and its authority —
  a fail-closed principal, a profile-bound data root, a hosted refusal, and the publish/unpublish
  lifecycle. It is **not** a rendered native tab and **not** a browser session mint. That remainder
  stays open in #207 and #228.
- **MCP Apps rendering is verified against a test host, not against named vendor clients.** The card
  and the workboard were exercised against the official `@modelcontextprotocol/ext-apps` 2.0.0 host
  bridge in Chromium. Claude, ChatGPT, VS Code and Goose are documented by their vendors or the MCP
  project as rendering MCP Apps, but were not tried with these surfaces. No end-to-end claim is made
  for those clients here.
- **The route foundation does not by itself make the Ledger readable from the dashboard for a
  hosted deployment.** That refusal is deliberate and is covered by tests, not a gap.

## Not in this release

- **The native dashboard tab (#207, #228) is not included.** It stays a separate follow-up.
- **Marketplace Stage A (#236, and its predecessor #193) is not included.** It is explicitly parked.

## Upgrading

`plugin.yaml` carries the version, and so do `__init__.py`, both plugin manifests and the READMEs.
The Ledger card and the workboard need no setting; they appear only in clients that support MCP
Apps. The approvals button on the card needs `HERMCP_APPROVAL_REQUESTS=1` and `HERMCP_PUBLIC_URL`,
as `/approvals` itself does. Reload the MCP connector in your client after upgrading so it picks up
the new tool metadata.
