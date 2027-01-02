// The Ledger page's dismiss logic, tested without a browser.
//
// app.js is loaded with a stub `window` (no `document`), which makes it export its
// pure helpers and skip rendering.
//
//   node --test tests/test_ledger_js.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import path from "node:path";

const SOURCE = readFileSync(path.join(import.meta.dirname, "..", "ledger_assets", "app.js"), "utf8");

function load({ localStorage, document: doc } = {}) {
  const win = {};
  if (localStorage !== undefined) Object.defineProperty(win, "localStorage", { get: () => localStorage });
  const sandbox = { window: win, console };
  sandbox.globalThis = sandbox;
  vm.runInNewContext(SOURCE.replace("__POLL__", "15"), sandbox);
  // The script returns before any rendering when `document` is missing. Adding it afterwards keeps
  // that path (helpers only) and still gives the helpers a DOM to draw into when a test calls them.
  if (doc !== undefined) sandbox.document = doc;
  return sandbox.__LEDGER_HELPERS__;
}

// The smallest DOM `showFetchError` needs: createElement/createTextNode, appendChild, and a
// textContent that — like the real one — replaces the children when written.
function fakeDom() {
  const node = (tag) => {
    const n = { tag, className: "", children: [] };
    let text = "";
    Object.defineProperty(n, "textContent", {
      get: () => text,
      set: (value) => { text = String(value); n.children.length = 0; },
    });
    n.appendChild = (child) => { n.children.push(child); return child; };
    return n;
  };
  return { createElement: (tag) => node(tag), createTextNode: (text) => ({ textContent: String(text) }) };
}

// values come from a vm realm: normalize before a deep comparison
const j = (value) => JSON.parse(JSON.stringify(value));

function memoryStorage(initial) {
  const data = { ...(initial || {}) };
  return {
    data,
    getItem: (k) => (k in data ? data[k] : null),
    setItem: (k, v) => { data[k] = String(v); },
    removeItem: (k) => { delete data[k]; },
  };
}

const CRON = { run_id: "run_a", job_id: "j1", started_at: "2026-11-10T06:00:00+01:00" };
const CHAT = { run_id: "run_b", session_id: "run_b", at: "2026-11-10T05:00:00+01:00" };

test("ids come from the run id, not from anything personal", () => {
  const H = load();
  assert.equal(H.idOf(CRON), "run_a");
  assert.equal(H.idOf(CHAT), "run_b");
  assert.equal(H.idOf({ session_id: "s1" }), "s1");
  assert.equal(H.idOf({}), "");
  assert.equal(H.idOf(null), "");
});

test("dismiss state is per browser and survives a reload", () => {
  const storage = memoryStorage();
  const H = load({ localStorage: storage });
  assert.deepEqual(j(H.loadDismissed(storage)), {});
  assert.equal(H.saveDismissed(storage, { run_a: 1 }), true);
  assert.deepEqual(j(H.loadDismissed(storage)), { run_a: 1 });
  assert.equal(storage.data[H.DISMISS_KEY], JSON.stringify({ run_a: 1 }));
});

test("a broken or hostile stored value is ignored, not fatal", () => {
  const H = load();
  const broken = memoryStorage({ [H.DISMISS_KEY]: "{not json" });
  assert.deepEqual(j(H.loadDismissed(broken)), {});
  const array = memoryStorage({ [H.DISMISS_KEY]: '["run_a"]' });
  assert.deepEqual(j(H.loadDismissed(array)), {});
  const nullish = memoryStorage({ [H.DISMISS_KEY]: "null" });
  assert.deepEqual(j(H.loadDismissed(nullish)), {});
});

test("no localStorage: helpers degrade instead of throwing", () => {
  const H = load();                                     // window without localStorage
  assert.equal(H.store({}), null);                      // property access throws -> null
  assert.deepEqual(j(H.loadDismissed(null)), {});
  assert.equal(H.saveDismissed(null, { run_a: 1 }), false);

  const throwing = { getItem() { throw new Error("denied"); }, setItem() { throw new Error("quota"); },
                     removeItem() {} };
  assert.equal(H.store({ localStorage: throwing }), null);
});

test("prune keeps only ids that are still in the window", () => {
  const H = load();
  const kept = H.pruneDismissed({ run_a: 1, run_old: 1, run_b: 1 }, ["run_a", "run_b", "run_c"]);
  assert.deepEqual(j(Object.keys(kept).sort()), ["run_a", "run_b"]);
  assert.deepEqual(j(H.pruneDismissed({}, [])), {});
  assert.deepEqual(j(H.pruneDismissed({ x: 1 }, [])), {});
});

test("failures split into visible and hidden by id", () => {
  const H = load();
  const split = H.splitFailures([CRON, CHAT], { run_a: 1 });
  assert.deepEqual(j(split.active.map((r) => r.run_id)), ["run_b"]);
  assert.deepEqual(j(split.hidden.map((r) => r.run_id)), ["run_a"]);
  assert.deepEqual(j(H.splitFailures([], {})), { active: [], hidden: [] });
});

test("badges count approvals plus undismissed failures only", () => {
  const H = load();
  const att = {
    approvals: { count: 2 },
    failed_cron_runs: [CRON, { run_id: "run_c" }],
    failed_chat_runs: [CHAT],
  };
  assert.deepEqual(j(H.attentionCount(att, {})), { approvals: 2, cron: 2, chat: 1, failed: 3, total: 5 });
  assert.deepEqual(j(H.attentionCount(att, { run_a: 1, run_b: 1 })), { approvals: 2, cron: 1, chat: 0, failed: 3, total: 3 });
  // approvals are actionable: dismissing failures never removes them from the count
  assert.equal(H.attentionCount(att, { run_a: 1, run_c: 1, run_b: 1 }).total, 2);
  assert.deepEqual(j(H.attentionCount({}, {})), { approvals: 0, cron: 0, chat: 0, failed: 0, total: 0 });
});

test("the header numbers come from the server digest, not from the browser", () => {
  const H = load();
  // hermes_status says 4 open failures; this browser dismissed one of the two listed rows.
  // The page must show the server's number (4), never re-add a settled row or double-count.
  const att = {
    digest: { failed_runs_24h: 4, approvals_waiting: 1 },
    approvals: { count: 9 },                       // must be ignored in favour of the digest
    failed_cron_runs: [CRON],
    failed_chat_runs: [CHAT],
    settled: [{ run_id: "run_settled", settled_reason: "superseded_by_completed" }],
  };
  const c = H.attentionCount(att, { run_a: 1 });
  assert.equal(c.failed, 4);
  assert.equal(c.approvals, 1);
  assert.equal(c.total, 1 + 0 + 1);                // approvals + visible cron (one dismissed) + chat
});

test("the rest control names how many rows the server is holding back", () => {
  const H = load();
  assert.equal(H.moreLabel({ has_more: true, more_count: 15, expanded: false }), "Mehr anzeigen (15 weitere)");
  assert.equal(H.moreLabel({ has_more: true, more_count: 1, expanded: false }), "Mehr anzeigen (1 weitere)");
  // nothing held back, or already expanded: no control
  assert.equal(H.moreLabel({ has_more: false, more_count: 0 }), "");
  assert.equal(H.moreLabel({ has_more: true, more_count: 4, expanded: true }), "");
  assert.equal(H.moreLabel(null), "");
  assert.equal(H.moreLabel({}), "");
});

test("superseded runs are not part of the failure list the badge sees", () => {
  const H = load();
  // the attention payload carries the open failure lists only
  const att = { approvals: { count: 0 }, failed_cron_runs: [CRON], failed_chat_runs: [] };
  assert.equal(H.attentionCount(att, {}).total, 1);
  assert.equal(H.attentionCount(att, { run_a: 1 }).total, 0);
});

// ---------------------------------------------------------------------------
// routing, pop-up URLs and the list query
// ---------------------------------------------------------------------------

test("the route is read from the path, with a safe fallback", () => {
  const H = load();
  assert.deepEqual(j(H.pageOf("/ledger")), { page: "attention", id: "" });
  assert.deepEqual(j(H.pageOf("/ledger/")), { page: "attention", id: "" });
  assert.deepEqual(j(H.pageOf("/ledger/sessions")), { page: "sessions", id: "" });
  assert.deepEqual(j(H.pageOf("/ledger/runs")), { page: "runs", id: "" });
  assert.deepEqual(j(H.pageOf("/ledger/cron")), { page: "cron", id: "" });
  assert.deepEqual(j(H.pageOf("/ledger/gateway")), { page: "gateway", id: "" });
  assert.deepEqual(j(H.pageOf("/ledger/session/local-abc")), { page: "session", id: "local-abc" });
  // an unknown path never becomes a page of its own
  assert.equal(H.pageOf("/ledger/whatever").page, "attention");
  assert.equal(H.pageOf("").page, "attention");
});

test("the session path encodes the id and refuses an empty one", () => {
  const H = load();
  assert.equal(H.sessionPath("local-abc"), "/ledger/session/local-abc");
  assert.equal(H.sessionPath("a b"), "/ledger/session/a%20b");
  assert.equal(H.sessionPath(""), "");
});

test("the peek url carries kind, id and only the given options", () => {
  const H = load();
  assert.equal(H.peekUrl("session", "local-1"),
    "/ledger/api/peek?kind=session&id=local-1");
  assert.equal(H.peekUrl("cron", "r1", { profile: "default", job: "j1" }),
    "/ledger/api/peek?kind=cron&id=r1&profile=default&job=j1");
  // a missing kind falls back, values are always encoded
  assert.ok(H.peekUrl("", "a&b").startsWith("/ledger/api/peek?kind=session&id="));
  assert.ok(H.peekUrl("run", "a&b").includes("a%26b"));
});

test("the list url drops empty filters and keeps the fixed key order", () => {
  const H = load();
  assert.equal(H.listUrl("sessions", {}), "/ledger/api/list?kind=sessions");
  assert.equal(H.listUrl("runs", { status: "settled", q: "", profile: "default", offset: 25 }),
    "/ledger/api/list?kind=runs&status=settled&profile=default&offset=25");
  // keys outside the whitelist never reach the query
  assert.equal(H.listUrl("cron", { evil: "x" }), "/ledger/api/list?kind=cron");
});

test("the client filter and the sort travel in the list url and the page url", () => {
  const H = load();
  assert.equal(H.listUrl("sessions", { agent: "claude-ai-cloud", sort: "agent", dir: "asc" }),
    "/ledger/api/list?kind=sessions&agent=claude-ai-cloud&sort=agent&dir=asc");
  // the URL state keeps them, so a reload restores the same view
  const st = H.readUrlState("?agent=telegram&sort=profile&dir=desc&profile=default");
  assert.deepEqual(j(st.filters), { profile: "default", agent: "telegram", sort: "profile", dir: "desc" });
  assert.equal(H.buildSearch(st), "?profile=default&agent=telegram&sort=profile&dir=desc");
});

test("a click on a header sorts a new column ascending, flips the active one, and the dir survives a reload", () => {
  const H = load();
  // The server answers with `sort: {key, dir}` and the header hands exactly that payload in.
  // After every click the URL carries `sort=<key>&dir=<dir>` and the *next* payload is rebuilt
  // from that answer — so this test feeds `{key, dir}` on every click, never the helper's own
  // `{sort, dir}` return value, which would prove nothing about the caller's input shape.
  const answer = (st) => ({ key: st.sort, dir: st.dir });
  // nothing chosen yet: activity is the default, newest first, so its own click flips to ascending
  assert.deepEqual(j(H.sortToggle({}, "last_active")), { sort: "last_active", dir: "asc" });
  assert.deepEqual(j(H.sortToggle({ key: "last_active", dir: "desc" }, "last_active")),
    { sort: "last_active", dir: "asc" });
  // a new column starts ascending
  assert.deepEqual(j(H.sortToggle({ key: "last_active", dir: "desc" }, "profile")),
    { sort: "profile", dir: "asc" });
  // second click flips, third flips back — for every sortable column fed the payload shape
  for (const key of ["agent", "profile", "title"]) {
    let payload = { key: "last_active", dir: "desc" };
    const dirs = [];
    for (let i = 0; i < 3; i++) {
      const next = H.sortToggle(payload, key);
      assert.equal(next.sort, key);
      dirs.push(next.dir);
      payload = answer(next); // what the server returns for the url after this click
    }
    assert.deepEqual(dirs, ["asc", "desc", "asc"], key + " flips on every click");
  }
  // activity as a fresh key means newest first
  assert.deepEqual(j(H.sortToggle({ key: "title", dir: "asc" }, "last_active")),
    { sort: "last_active", dir: "desc" });
  // the URL state spells the same pair as {sort, dir}, so a reload keeps the view...
  assert.deepEqual(j(H.sortToggle({ sort: "title", dir: "asc" }, "title")), { sort: "title", dir: "desc" });
  const next = H.sortToggle({ key: "title", dir: "desc" }, "title");
  const reloaded = H.readUrlState(H.buildSearch(H.mergeUrlState(H.readUrlState(""),
    { filters: { sort: next.sort, dir: next.dir }, offset: 0 })));
  assert.deepEqual(j(reloaded.filters), { sort: "title", dir: "asc" });
  assert.equal(H.buildSearch(reloaded), "?sort=title&dir=asc");
  // ...and the click after the reload gets the payload shape built from the restored url, flipping again
  const afterReload = H.sortToggle(
    { key: j(reloaded.filters).sort, dir: j(reloaded.filters).dir }, "title");
  assert.deepEqual(j(afterReload), { sort: "title", dir: "desc" });
});

test("truncate cuts at the budget and marks it, and never invents text", () => {
  const H = load();
  assert.equal(H.truncate("abcdef", 4), "abcd…");
  assert.equal(H.truncate("abc", 10), "abc");
  assert.equal(H.truncate(null, 3), "");
  assert.equal(H.truncate(undefined, 3), "");
  assert.equal(H.truncate("abc"), "abc");
});

test("symbols and tones stay consistent between the pages", () => {
  const H = load();
  assert.equal(H.symbolFor("ok"), "●");
  assert.equal(H.symbolFor("bad"), "✕");
  assert.equal(H.symbolFor("run"), "◌");
  assert.equal(H.symbolFor("warn"), "▲");
  assert.equal(H.symbolFor("muted"), "○");
  assert.equal(H.tone("aktiv"), "ok");
  assert.equal(H.tone("waiting"), "warn");
  assert.equal(H.tone("failed"), "bad");
  assert.equal(H.tone("irgendwas"), "muted");
});

test("the nav is the fixed order the design asks for", () => {
  const H = load();
  assert.deepEqual(j(H.NAV.map((n) => n.key)), ["attention", "sessions", "runs", "cron", "gateway"]);
  assert.deepEqual(j(H.NAV.map((n) => n.label)),
    ["~/attention", "~/sessions", "~/runs", "~/cron", "~/gateway"]);
  H.NAV.forEach((n) => assert.ok(n.icon, n.key));
});

test("an empty attention area draws no panel at all", () => {
  const H = load();
  // nothing waiting, no open failure, nothing dismissed, no interruption
  assert.equal(H.attentionEmpty({ waiting: 0, cron: 0, chat: 0, hidden: 0, interrupted: 0 }), true);
  assert.equal(H.attentionEmpty({}), true);
  // every single reason keeps the panel (the "Clear errors" control must stay reachable)
  assert.equal(H.attentionEmpty({ waiting: 1 }), false);
  assert.equal(H.attentionEmpty({ cron: 1 }), false);
  assert.equal(H.attentionEmpty({ chat: 1 }), false);
  assert.equal(H.attentionEmpty({ hidden: 2 }), false);
  assert.equal(H.attentionEmpty({ interrupted: 1 }), false);
});

test("the Ask-Claude url and its hidden cases", () => {
  const H = load();
  // web wins, desktop is the fallback the server only sends when configured
  assert.equal(H.askUrl({ web: "https://claude.ai/new?q=hi", desktop: null }), "https://claude.ai/new?q=hi");
  assert.equal(H.askUrl({ web: null, desktop: "claude://x?q=hi" }), "claude://x?q=hi");
  assert.equal(H.askUrl(null), "");
  assert.equal(H.askUrl({}), "");
  // no URL: no button (never a dead link) — this path touches no DOM
  assert.deepEqual(j(H.askButtons({ web: null, desktop: null })), []);
  assert.deepEqual(j(H.askButtons(null)), []);
  assert.deepEqual(j(H.askButtons({})), []);
});

// ---------------------------------------------------------------------------
// URL state: read/build/merge + the peek token
// ---------------------------------------------------------------------------

test("the peek token round-trips and rejects anything else", () => {
  const H = load();
  assert.equal(H.buildPeek("session", "local-abc"), "session:local-abc");
  assert.equal(H.buildPeek("approval", "ap-1"), "approval:ap-1");
  assert.deepEqual(j(H.parsePeek("session:local-abc")), { kind: "session", id: "local-abc" });
  assert.deepEqual(j(H.parsePeek("cron:run_1:x")), { kind: "cron", id: "run_1:x" });  // ids may contain ':'
  // unknown kind, empty id, missing colon, path tricks: no peek at all
  ["secrets:abc", "session:", ":abc", "session", "", null,
   "session:../../etc/passwd"].forEach((v) => assert.equal(H.parsePeek(v), null, String(v)));
  assert.equal(H.buildPeek("nope", "x"), "");
});

test("the query is read with a whitelist and defaults", () => {
  const H = load();
  const st = H.readUrlState("?peek=session%3Alocal-1&status=aktiv&profile=default&offset=25&more=runs,cron&jobs=1");
  assert.deepEqual(j(st.peek), { kind: "session", id: "local-1" });
  assert.equal(st.filters.status, "aktiv");
  assert.equal(st.filters.profile, "default");
  assert.equal(st.offset, 25);
  assert.deepEqual(j(st.more), ["runs", "cron"]);
  assert.equal(st.jobs, true);
  // unknown keys, bad offsets and junk are ignored, never trusted
  const junk = H.readUrlState("?evil=1&offset=abc&more=../x&peek=bogus");
  assert.deepEqual(j(junk.filters), {});
  assert.equal(junk.offset, 0);
  assert.deepEqual(j(junk.more), []);
  assert.equal(junk.peek, null);
  assert.deepEqual(j(H.readUrlState("")), { filters: {}, offset: 0, more: [], peek: null, jobs: false });
});

test("state builds a stable, encoded query", () => {
  const H = load();
  assert.equal(H.buildSearch({ filters: {}, offset: 0, more: [], peek: null, jobs: false }), "");
  assert.equal(H.buildSearch({ peek: { kind: "session", id: "a:b" }, filters: {}, offset: 0, more: [], jobs: false }),
    "?peek=session%3Aa%3Ab");
  // an id outside the charset is not put into a URL at all
  assert.equal(H.buildSearch({ peek: { kind: "session", id: "a b" }, filters: {}, offset: 0, more: [], jobs: false }), "");
  const q = H.buildSearch({ filters: { status: "aktiv", q: "böse & <x>" }, offset: 50,
                            more: ["runs"], peek: null, jobs: true });
  assert.ok(q.indexOf("status=aktiv") > 0);
  assert.ok(q.indexOf("offset=50") > 0);
  assert.ok(q.indexOf("more=runs") > 0);
  assert.ok(q.indexOf("jobs=1") > 0);
  assert.ok(q.indexOf("%26") > 0 && q.indexOf("<") < 0);       // encoded, never raw markup
  // key order is fixed, so the same view is always the same URL
  const again = H.buildSearch(H.readUrlState(q));
  assert.equal(again, q);
});

test("mergeUrlState never mutates its input and clears values on null", () => {
  const H = load();
  const base = { filters: { status: "aktiv", profile: "default" }, offset: 25, more: ["runs"],
                 peek: { kind: "run", id: "r1" }, jobs: true };
  const out = H.mergeUrlState(base, { filters: { status: null, q: "abc" }, offset: 0, peek: null });
  assert.equal(out.filters.profile, "default");
  assert.equal(out.filters.status, undefined);
  assert.equal(out.filters.q, "abc");
  assert.equal(out.offset, 0);
  assert.equal(out.peek, null);
  assert.equal(out.jobs, true);
  // the base is untouched
  assert.equal(base.filters.status, "aktiv");
  assert.equal(base.peek.kind, "run");
  assert.deepEqual(j(base.more), ["runs"]);
});

test("a full roundtrip keeps the view identical", () => {
  const H = load();
  const view = { filters: { status: "settled", profile: "developer", hours: "168", q: "x y" },
                 offset: 75, more: ["sessions", "runs"], peek: { kind: "approval", id: "ap-1" }, jobs: true };
  const back = H.readUrlState(H.buildSearch(view));
  assert.equal(back.offset, 75);
  assert.equal(back.filters.status, "settled");
  assert.equal(back.filters.q, "x y");
  assert.deepEqual(j(back.more), ["sessions", "runs"]);
  assert.deepEqual(j(back.peek), { kind: "approval", id: "ap-1" });
  assert.equal(back.jobs, true);
  assert.equal(H.buildSearch(back), H.buildSearch(view));
});

// A budget refusal is its own notice: it names the wait and says the page stays empty on purpose,
// instead of masquerading as a broken request ("429 Too Many Requests").
test("a 429 reads as the budget notice, not as a broken fetch", () => {
  const H = load();
  const refusal = H.fetchNotice({ status: 429, rateLimited: true, retryAfter: 4, message: "read limit reached" });
  assert.equal(refusal.kind, "rate_limited");
  assert.match(refusal.text, /nächster Versuch in 4 s/);
  assert.match(refusal.sub, /nichts angezeigt/);
  assert.doesNotMatch(refusal.text, /429/);
});

test("a 429 without a retry_after still names the minute", () => {
  const H = load();
  const refusal = H.fetchNotice({ status: 429, retryAfter: 0 });
  assert.equal(refusal.kind, "rate_limited");
  assert.match(refusal.text, /nächsten Minute/);
});

test("any other failure keeps the plain message", () => {
  const H = load();
  const plain = H.fetchNotice(Object.assign(new Error("500 Internal Server Error"), { status: 500 }));
  assert.equal(plain.kind, "failed");
  assert.equal(plain.title, "Abruf fehlgeschlagen: ");
  assert.equal(plain.text, "Error: 500 Internal Server Error");
  assert.equal(plain.sub, "");
});

// The DOM side of the notice: the failure replaces whatever was on screen (a half-page that stays
// visible is exactly the "looks complete" state the notice exists to prevent) and draws the budget
// wording with its wait, or the plain one without a sub line.
test("a refused load replaces the stale page with the budget notice", () => {
  const dom = fakeDom();
  const H = load({ document: dom });
  const holder = dom.createElement("main");
  holder.appendChild(dom.createElement("div"));                 // a page from the previous poll
  holder.appendChild(dom.createElement("div"));
  assert.equal(holder.children.length, 2);

  H.showFetchError(holder, { status: 429, rateLimited: true, retryAfter: 42 });

  assert.equal(holder.textContent, "");                          // the stale page is gone
  assert.equal(holder.children.length, 1);
  const box = holder.children[0];
  assert.equal(box.tag, "div");
  assert.equal(box.className, "notice bad");
  assert.equal(box.children[0].tag, "strong");
  assert.equal(box.children[0].textContent, "Budget erschöpft: ");
  assert.match(box.children[1].textContent, /nächster Versuch in 42 s/);
  assert.equal(box.children[2].tag, "div");
  assert.equal(box.children[2].className, "sub");
  assert.match(box.children[2].textContent, /Minutenbudget/);
});

test("a plain failure draws the same box without the budget sub line", () => {
  const dom = fakeDom();
  const H = load({ document: dom });
  const holder = dom.createElement("main");
  H.showFetchError(holder, Object.assign(new Error("500 Internal Server Error"), { status: 500 }));
  const box = holder.children[0];
  assert.equal(box.className, "notice bad");
  assert.equal(box.children[0].textContent, "Abruf fehlgeschlagen: ");
  assert.equal(box.children[1].textContent, "Error: 500 Internal Server Error");
  assert.equal(box.children.length, 2);                          // no `sub`
});

test("session status labels localize without changing filter values", () => {
  const H = load();
  assert.equal(H.sessionLanguage(["en-US"]), "en");
  assert.equal(H.sessionLanguage(["de-DE"]), "de");
  assert.equal(H.sessionLanguage(["fr"]), "de");
  for (const [value, de, en] of [["aktiv", "Kürzlich aktiv", "Recently active"],
    ["offen", "Inaktiv", "Inactive"], ["beendet", "Beendet", "Ended"]]) {
    assert.equal(H.sessionStatus(value, "de"), de);
    assert.equal(H.sessionStatus(value, "en"), en);
    assert.ok(H.listUrl("sessions", { status: value }).includes("status=" + value));
  }
  assert.equal(H.sessionStatus(null, "en"), "—");
  assert.match(H.sessionHelpText("en")[0][1], /600 seconds/);
  assert.match(H.sessionHelpText("de")[0][1], /600 Sekunden/);
});

const PREVIEW_SOURCE = readFileSync(path.join(import.meta.dirname, "..", "dashboard", "ledger-preview.js"), "utf8");

function previewHarness(authedFetch) {
  const values = [];
  let index = 0;
  let effect;
  let Component;
  let name;
  let cleanup;
  const React = {
    createElement(tag, props, ...children) { return { tag, props, children }; },
    useState(initial) {
      const current = index++;
      if (!(current in values)) values[current] = initial;
      return [values[current], (next) => {
        values[current] = typeof next === "function" ? next(values[current]) : next;
      }];
    },
    useEffect(fn) { effect = fn; },
  };
  const sandbox = { window: {
    __HERMES_PLUGIN_SDK__: { React, authedFetch },
    __HERMES_PLUGINS__: { register(n, c) { name = n; Component = c; } },
  }, AbortController };
  vm.runInNewContext(PREVIEW_SOURCE, sandbox);
  function render() { index = 0; return Component(); }
  function mount() { render(); cleanup = effect(); }
  return { name, render, mount, unmount: () => cleanup(), values };
}

function previewText(tree) {
  if (typeof tree === "string") return tree;
  return (tree?.children || []).map(previewText).join(" ");
}

function response(status, data) {
  return { status, ok: status >= 200 && status < 300, json: async () => data };
}

const flushPreview = () => new Promise(setImmediate);

test("native Ledger preview registers and reads only its two SDK-authenticated GETs", async () => {
  const calls = [];
  const preview = previewHarness(async (url, opts) => {
    calls.push([url, opts]);
    return calls.length === 1
      ? response(200, { enabled: true, authoritative: "standalone" })
      : response(200, { window_hours: 24, sessions_bound: true, unexpected: "not rendered" });
  });
  assert.equal(preview.name, "hermcp");
  preview.mount();
  await flushPreview();
  assert.deepEqual(calls.map(([url]) => url), [
    "/api/plugins/hermcp/ledger", "/api/plugins/hermcp/ledger/projections",
  ]);
  assert.ok(calls.every(([, opts]) => opts.method === "GET" && opts.cache === "no-store"));
  assert.equal(calls[0][1].signal, calls[1][1].signal);
  const body = previewText(preview.render());
  assert.match(body, /Available/);
  assert.match(body, /24/);
  assert.match(body, /Session registry bound Yes/);
  assert.doesNotMatch(body, /not rendered/);
  preview.unmount();
});

test("native Ledger preview never reads projections when unavailable or unpublished", async () => {
  for (const [status, payload, expected] of [
    [401, { detail: "private" }, /permitted identity/],
    [403, { detail: "private" }, /permitted identity/],
    [404, { detail: "private" }, /unavailable/],
    [503, { detail: "private" }, /unavailable/],
    [200, { enabled: false, authoritative: "standalone" }, /currently published/],
    [200, { enabled: "yes", authoritative: "standalone" }, /unavailable/],
  ]) {
    let calls = 0;
    const preview = previewHarness(async () => { calls++; return response(status, payload); });
    preview.mount();
    await flushPreview();
    assert.equal(calls, 1);
    const body = previewText(preview.render());
    assert.match(body, expected);
    assert.doesNotMatch(body, /private|Session registry bound/);
    preview.unmount();
  }
});

test("native Ledger preview rejects a refused or malformed projection", async () => {
  for (const [status, payload, expected] of [
    [401, { detail: "private" }, /permitted identity/],
    [403, { detail: "private" }, /permitted identity/],
    [503, { detail: "private" }, /unavailable/],
    [200, { window_hours: "24", sessions_bound: true }, /unavailable/],
    [200, { window_hours: 24, sessions_bound: "yes" }, /unavailable/],
    [200, { window_hours: -1, sessions_bound: true }, /unavailable/],
  ]) {
    let calls = 0;
    const preview = previewHarness(async () => ++calls === 1
      ? response(200, { enabled: true, authoritative: "standalone" })
      : response(status, payload));
    preview.mount();
    await flushPreview();
    assert.equal(calls, 2);
    const body = previewText(preview.render());
    assert.match(body, expected);
    assert.doesNotMatch(body, /private|Window \(hours\)/);
    preview.unmount();
  }
});

test("native Ledger preview has no authentication fallback without the host SDK fetch", async () => {
  const preview = previewHarness(undefined);
  preview.mount();
  await flushPreview();
  assert.match(previewText(preview.render()), /SDK does not support/);
  preview.unmount();
});

test("a native Ledger request cannot publish stale state after unmount", async () => {
  let complete;
  let seenSignal;
  const preview = previewHarness((_url, opts) => {
    seenSignal = opts.signal;
    return new Promise((resolve) => { complete = resolve; });
  });
  preview.mount();
  preview.unmount();
  assert.equal(seenSignal.aborted, true);
  complete(response(200, { enabled: false, authoritative: "standalone" }));
  await flushPreview();
  assert.equal(preview.values[0].kind, "loading");
});

test("native Ledger preview reports network failure without leaking its details", async () => {
  const preview = previewHarness(async () => { throw new Error("private diagnostic"); });
  preview.mount();
  await flushPreview();
  const body = previewText(preview.render());
  assert.match(body, /unavailable/);
  assert.doesNotMatch(body, /private diagnostic/);
  preview.unmount();
});
