# H.E.R.MCP v0.2.5

Diagnostics and reachability release. Single sign-on on the Ledger pages becomes usable in a
browser, the page says what is actually wrong when it is not configured, the gateway-served
dashboard is found instead of being reported missing, and `tools_list` stops starting a CLI
process on every call. No new privileges, no new configuration required.

## What shipped

- **Single sign-on on `/ledger` and `/approvals` was blocked by the page itself (#252):** the
  `form-action 'self'` policy also covered the redirect that follows the sign-in form, so the
  browser never reached the identity provider. The form now answers with a page that navigates
  there. The policy itself is unchanged — it is still strict, and the sign-in still ends at the
  provider you configured.
- **An unconfigured SSO no longer reads as "temporarily unavailable" (#250):** the Ledger sign-in
  page now distinguishes three cases — single sign-on is not switched on, it is switched on but
  not fully set up, or it could not be started at the identity provider. The specific missing
  setting is named in the server log and in `hermes hermcp doctor`, not on the page.
- **`dashboard_status` finds a dashboard the gateway serves (#249):** it reports `mode: gateway`
  instead of `none`, and only on verified evidence: Hermes' own strict verifier must agree on one
  live pid with an exact start fingerprint, that pid must be the one the `webapp` block was read
  for, and every LISTEN inode on the configured endpoint must be attributed to that pid and no
  other. Anything less is `mode: configured_unverified` with a reason, never a confident hit. The
  configured bind address is part of the check, so a gateway listening elsewhere does not count.
  No process command line is read for this or echoed in the answer.
- **`dashboard_status` and `dashboard_restart` are deprecated (#239):** both still work through
  `hermes_call` but are no longer listed directly, because current Hermes serves the dashboard from
  the gateway. Restart it with `gateway_restart`.
- **`tools_list` reuses a listing (#249):** the Hermes CLI is no longer started for every call. A
  listing is reused until the profile's config or plugin directories change, for at most ten
  minutes; `refresh: true` asks again. The staleness check is deliberately coarse (mtime and size of
  `config.yaml`, `.env` and the plugin directories, not a content hash), so a change nested deeper
  is noticed when the directory moves or at the ten-minute mark. One CLI run per profile and
  platform at a time: a concurrent caller waits rather than starting a second one, a slow stale
  answer can never overwrite a fresh one, and a wait that ends without a fresh entry re-runs rather
  than returning an old answer.

## Scope limits

- **These changes are verified by CI and by focused tests, not yet by live acceptance.** The
  release is prepared from a green main; the sign-in flow and the dashboard detection have not been
  re-checked against a deployed instance after this build. Post-deploy acceptance on both hosts is
  still outstanding and is the owner's step, not something claimed here.
- **`dashboard_status` still does not render a native dashboard tab.** This release reports and
  detects; a rendered tab remains a separate follow-up.
- **The `tools_list` staleness check is coarse by design.** It does not hash file content, so an
  edit deep inside a plugin directory may keep serving a cached listing until the directory mtime
  changes or the ten-minute TTL expires. `refresh: true` is the escape hatch when it matters.

## Not in this release

- **Marketplace Stage A (#236) is not included.** It remains explicitly parked.
- **#248 and #253 are not included.** Neither is part of this release.

## Upgrading

`plugin.yaml` carries the version, and so do `__init__.py`, both plugin manifests and the READMEs;
`docs/tools.html` embeds it in its footer and is regenerated with `python -m hermcp docs`.
Nothing here needs a new setting. The SSO changes only affect deployments that had already configured
single sign-on for `/ledger` or `/approvals`; the `dashboard_status` and `tools_list` changes take
effect as soon as the plugin is loaded. Reload the MCP connector in your client after upgrading so
it picks up the new tool metadata.
