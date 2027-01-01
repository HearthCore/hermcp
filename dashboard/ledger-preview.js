/* Native WebApp preview. The standalone Ledger remains the authority. */
(function () {
  "use strict";

  const sdk = window.__HERMES_PLUGIN_SDK__;
  const registry = window.__HERMES_PLUGINS__;
  if (!sdk || !sdk.React || !registry || typeof registry.register !== "function") return;

  const h = sdk.React.createElement;
  const { useState, useEffect } = sdk.React;
  const API = "/api/plugins/hermcp/ledger";

  function refused(status) {
    if (status === 401 || status === 403) return { kind: "denied" };
    return { kind: "unavailable" };
  }

  async function readPreview(signal) {
    if (typeof sdk.authedFetch !== "function") return { kind: "unsupported" };
    const options = { method: "GET", cache: "no-store", signal };
    try {
      // The public host SDK applies its own same-origin authentication and profile scope.
      // No keys, tokens, cookies, or arbitrary target URLs are read or handled here.
      const status = await sdk.authedFetch(API, options);
      if (!status.ok) return refused(status.status);
      const info = await status.json();
      if (!info || info.authoritative !== "standalone" || typeof info.enabled !== "boolean") {
        return { kind: "unavailable" };
      }
      if (!info.enabled) return { kind: "unpublished" };
      if (signal.aborted) return { kind: "unavailable" };

      const projections = await sdk.authedFetch(API + "/projections", options);
      if (!projections.ok) return refused(projections.status);
      const facts = await projections.json();
      if (!facts || !Number.isSafeInteger(facts.window_hours) || facts.window_hours < 0 ||
          typeof facts.sessions_bound !== "boolean") {
        return { kind: "unavailable" };
      }
      return { kind: "ready", windowHours: facts.window_hours, sessionsBound: facts.sessions_bound };
    } catch {
      return { kind: "unavailable" };
    }
  }

  function LedgerPreview() {
    const [state, setState] = useState({ kind: "loading" });
    const [revision, setRevision] = useState(0);
    useEffect(() => {
      const controller = new AbortController();
      readPreview(controller.signal).then((next) => {
        if (!controller.signal.aborted) setState(next);
      });
      return () => controller.abort();
    }, [revision]);

    const messages = {
      loading: "Checking standalone Ledger…",
      denied: "The dashboard did not supply a permitted identity. No Ledger data was loaded.",
      unavailable: "The native Ledger bridge is unavailable. No Ledger data was loaded.",
      unpublished: "No standalone Ledger is currently published.",
      unsupported: "This dashboard SDK does not support the native Ledger preview."
    };
    const ready = state.kind === "ready";
    function refresh() {
      setState({ kind: "loading" });
      setRevision((value) => value + 1);
    }

    return h("section", { className: "max-w-3xl p-4 space-y-4", "aria-label": "Ledger preview" },
      h("h1", { className: "text-xl font-semibold" }, "Ledger · native preview"),
      h("p", null, "Read-only connection status. The standalone Ledger and its login remain separate."),
      h("div", { role: "status", "aria-live": "polite", className: "space-y-2" },
        ready
          ? h("dl", { className: "space-y-2" },
              h("dt", null, "Standalone Ledger"), h("dd", null, "Available"),
              h("dt", null, "Window (hours)"), h("dd", null, String(state.windowHours)),
              h("dt", null, "Session registry bound"), h("dd", null, state.sessionsBound ? "Yes" : "No"))
          : h("p", null, messages[state.kind] || messages.unavailable)),
      h("button", { type: "button", disabled: state.kind === "loading", onClick: refresh,
        className: "rounded border px-3 py-2" }, "Refresh status"),
      h("p", { className: "text-sm" }, "This preview does not open a Ledger session or expose session details, approvals or write controls.")
    );
  }

  registry.register("hermcp", LedgerPreview);
})();
