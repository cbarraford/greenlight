// Headless checks for dashboard.html's Decision Queue (⌘⇧U): the five gates in one list, keyboard triage, the armed merge, Inbox zero.
//
//   NODE_PATH=…/node_modules node tests/test_queue.cjs
//
// The browser is $CHROME, else the newest Playwright headless shell under ~/.cache/ms-playwright.
const path = require("path"), assert = require("assert");
const { launchBrowser, ENGINE } = require("./js_harness.cjs");
const TAB_KEY = ENGINE === "webkit" && process.platform === "darwin" ? "Alt+Tab" : "Tab";
const SHIFT_TAB_KEY = ENGINE === "webkit" && process.platform === "darwin" ? "Shift+Alt+Tab" : "Shift+Tab";

const PAGE = "file://" + path.join(__dirname, "../app/", "dashboard.html");
const puck = (name, goal, state, agent = "idle") => ({name, path: "/w/" + name, project: "acme/widgets", goal, state, why: "", progress: 0, steps: [], step_index: 0,
  step: "freeform", owner: "parked", hidden: false, action: "", changed: null, agent: {state: agent, type: "claude", last: agent === "waiting" ? "Which database should I use?" : "", since: 1700000000000, task: "", tool: "", input: ""},
  mr: null, branch: "b-" + name, puck: null, sig: name + state + agent, built: true});
const MR = iid => ({iid, ref: "!" + iid, state: "opened", title: "Ship " + iid, target_branch: "main", web_url: "https://gitlab.example/" + iid});
const SNAP = {ts: 1, scanned: 1, pucks: [
  {...puck("ask-ws", "Pick a DB", "needs", "waiting"), resume: {harness: "claude", session: "mc-ask-ws"}},
  {...puck("drift-ws", "Steward it", "quiet"), mr: MR(7), steward: true, steward_drift: {kind: "head_changed", sha: "deadbeef1234", target: "main"}},
  {...puck("land-ws", "Land it", "raised"), mr: MR(42), moves: [{kind: "merge", how: "Squash", target: "main"}]},
  puck("idle-ws", "Nothing to do", "working", "working"),
]};
const DEC = {busy: false, pings: [
  {id: "p-q", text: "Deploy to staging?\nThe release train leaves at 3.", options: ["Yes", "Hold"], ts: 100, ws: ["land-ws"], ping: true},
  {id: "p-i", text: "Nightly bug hunt finished: 0 new findings", options: [], ts: 50, ws: [], ping: true},
], approvals: [{id: "11111111-2222-3333-4444-555555555555", ts: 90, calls: [{tool: "Bash", what: "git push --force origin main"}]}]};

const tests = [];
const test = (name, fn) => tests.push({name, fn});
async function boot(browser){
  const ctx = await browser.newContext({viewport: {width: 1300, height: 900}});
  const page = await ctx.newPage();
  page._ctx = ctx;
  await page.addInitScript(() => {
    window.__posts = [];
    // Core.answer's word on a ping's answer, as the app sends it after decisions.py answer exits: "sent" unless a test takes over
    // (window.__ack = false) to fail it or hold it in flight. ws: [] keeps the workspaces' rows as they were (the queue keys by id).
    window.__ack = true;
    window.webkit = {messageHandlers: {mc: {postMessage: m => {
      window.__posts.push(JSON.parse(JSON.stringify(m)));
      if (m.cmd === "answerPing" && !m.dismiss && window.__ack) queueMicrotask(() => window.mc.answerState({id: m.id, ws: [], q: "", text: m.text, state: "sent"}));
      if (m.cmd === "tree" && m.op === "back" && m.text === "seen" && window.__ack) queueMicrotask(() => window.mc.tree({op: "back", path: m.path, req: m.req, ok: true, since: Math.floor(Date.now() / 1000), away: 0, items: [], more: 0, handled: 0}));
    }}}};
  });
  const errs = []; page.on("pageerror", e => errs.push(e.message)); page._errs = errs;
  await page.goto(PAGE);
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [SNAP, DEC]);
  return page;
}
const posts = (page, cmd) => page.evaluate(c => window.__posts.filter(m => m.cmd === c), cmd);
const rows = page => page.$$eval("#dq .dqrow", es => es.map(e => ({key: e.dataset.key, tier: e.closest(".dqgrp").dataset.tier, sel: e.getAttribute("aria-selected") === "true"})));
const sel = async page => (await rows(page)).find(r => r.sel);
const open = async page => { await page.keyboard.press("Meta+Shift+U"); await page.waitForSelector("#dq") };

test("⌘⇧U opens one queue with all five gates, grouped by urgency; its count is what's actionable", async page => {
  assert.equal(await page.evaluate(() => dqCount()), 5, "info pings don't count: 1 question, 1 approval, 1 agent, 1 drift, 1 merge");
  assert.equal(await page.$("#dq"), null);
  await open(page);
  assert.deepEqual((await rows(page)).map(r => [r.tier, r.key]), [
    ["ask", "a:11111111-2222-3333-4444-555555555555"], ["ask", "q:p-q"],  // oldest first within a tier
    ["agent", "w:ask-ws"], ["drift", "d:drift-ws"], ["land", "m:land-ws"], ["info", "q:p-i"]]);
  assert.deepEqual(await page.$$eval("#dq .dqgrp h3", es => es.map(e => e.firstChild.textContent)),
    ["Questions and approvals", "Agents waiting", "Steward paused", "Your move", "For your information"]);
  assert.equal(await page.locator("#dq .dqb").count(), 1, "only the selected item is expanded");
  assert.equal((await sel(page)).key, "a:11111111-2222-3333-4444-555555555555");
  assert.equal(await page.evaluate(() => ui.dq.open), true); assert.equal(await page.$("#bar .dqbtn, #bar-dq"), null, "no bell in the top bar");
  assert.equal(await page.$eval("#dq .dqrow[data-key='q:p-i'] .dqg", e => e.style.color), "", "an informational ping stays neutral");
  assert.match(await page.$eval("#dq .dqrow[data-key='m:land-ws'] .dqg", e => e.style.color), /yellow/);
});

test("j/k and the arrows step through; Esc closes and ⌘⇧U opens it again", async page => {
  await open(page);
  await page.keyboard.press("j"); assert.equal((await sel(page)).key, "q:p-q");
  await page.keyboard.press("ArrowDown"); assert.equal((await sel(page)).key, "w:ask-ws");
  await page.keyboard.press("k"); await page.keyboard.press("ArrowUp"); await page.keyboard.press("k");
  assert.equal((await sel(page)).key, "a:11111111-2222-3333-4444-555555555555", "clamped at the top");
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#dq"), null);
  await open(page);
  assert.ok(await page.$("#dq"), "the shortcut opens the queue again");
  await page.click(".dqbg", {position: {x: 5, y: 5}});
  assert.equal(await page.$("#dq"), null, "a click outside closes it");
});

test("1–9 picks an option; resolved, the queue auto-advances to the next item", async page => {
  await open(page);
  await page.keyboard.press("j");  // the staging question
  await page.keyboard.press("2");
  assert.deepEqual((await posts(page, "answerPing")).map(m => [m.id, m.text]), [["p-q", "Hold"]]);
  assert.equal((await sel(page)).key, "w:ask-ws", "the next one takes its place");
  assert.equal(await page.$("#dq .dqrow[data-key='q:p-q']"), null);
  // the waiting agent's answers load when it's selected, and number 1..n
  assert.deepEqual((await posts(page, "ask")).map(m => m.name), ["ask-ws"]);
  await page.evaluate(() => window.mc.asked({name: "ask-ws", question: "Which database should I use?", options: [{label: "Postgres"}, {label: "SQLite"}]}));
  assert.deepEqual(await page.$$eval("#dq .dqsel .dqa .btn", es => es.map(e => e.textContent)), ["1Postgres", "2SQLite"]);
  await page.keyboard.press("2");
  assert.deepEqual((await posts(page, "answer")).map(m => [m.name, m.text]), [["ask-ws", "SQLite"]]);
  assert.equal((await sel(page)).key, "d:drift-ws");
  await page.keyboard.press("1");
  assert.deepEqual((await posts(page, "steward")).map(m => [m.op, m.name]), [["confirm", "drift-ws"]]);
  assert.equal((await sel(page)).key, "m:land-ws");
});

test("R focuses the reply; Enter sends it; Esc leaves the field without closing", async page => {
  await open(page);
  await page.keyboard.press("j");
  await page.keyboard.press("r");
  assert.equal(await page.evaluate(() => document.activeElement.id), "dq-reply");
  await page.keyboard.type("Ship it after lunch");
  assert.equal((await posts(page, "answerPing")).length, 0, "typing j or s in the field isn't a queue key");
  assert.equal((await sel(page)).key, "q:p-q");
  await page.keyboard.press("Escape");
  assert.ok(await page.$("#dq"), "Esc in the field only leaves it");
  assert.notEqual(await page.evaluate(() => document.activeElement.id), "dq-reply");
  await page.keyboard.press("r");
  assert.equal(await page.inputValue("#dq-reply"), "Ship it after lunch", "the draft is kept");
  await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "answerPing")).map(m => [m.id, m.text]), [["p-q", "Ship it after lunch"]]);
  assert.equal((await sel(page)).key, "w:ask-ws");
});

test("S skips to the end for the session; Z snoozes into localStorage; B goes down to the workspace's Basement", async page => {
  await open(page);
  await page.keyboard.press("s");
  assert.equal((await sel(page)).key, "q:p-q");
  assert.deepEqual((await rows(page)).at(-1), {key: "a:11111111-2222-3333-4444-555555555555", tier: "skip", sel: false}, "skipped: last, in its own group");
  for (let i = 0; i < 9; i++) await page.keyboard.press("j");
  assert.equal((await sel(page)).key, "a:11111111-2222-3333-4444-555555555555", "j reaches it last");
  for (let i = 0; i < 9; i++) await page.keyboard.press("k");
  await page.keyboard.press("z");
  assert.equal(await page.$("#dq .dqrow[data-key='q:p-q']"), null, "snoozed: gone");
  const snz = await page.evaluate(() => JSON.parse(localStorage.getItem("dqSnooze")));
  assert.ok(snz["q:p-q"] > Date.now() + 50 * 60e3, "snoozed for about an hour, kept locally");
  assert.equal((await sel(page)).key, "w:ask-ws");
  await page.reload();
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [SNAP, DEC]);
  assert.equal(await page.evaluate(() => dqCount()), 4, "a reload keeps the snooze");
  await open(page);
  assert.equal(await page.$("#dq .dqrow[data-key='q:p-q']"), null);
  await page.keyboard.press("j");  // the waiting agent
  await page.keyboard.press("b");
  assert.deepEqual((await posts(page, "basement")).map(m => m.path), ["/w/ask-ws"]);
  assert.deepEqual((await posts(page, "basement"))[0].resume, {harness: "claude", session: "mc-ask-ws"},
    "b carries the puck's resume, as its page's Basement button does");
  assert.equal(await page.$("#dq"), null, "the queue closes as the Basement comes up");
});

test("Merge needs a second press: the first arms it, Esc disarms, Enter again confirms", async page => {
  await open(page);
  for (let i = 0; i < 4; i++) await page.keyboard.press("j");
  assert.equal((await sel(page)).key, "m:land-ws");
  await page.keyboard.press("1");
  assert.equal((await posts(page, "merge")).length, 0, "one press never merges");
  assert.match(await page.textContent("#dq .dqarm"), /Press Enter again to confirm Merge !42/);
  assert.match(await page.textContent("#dq .dqsel .btn.danger"), /Confirm Merge !42/);
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#dq .dqarm"), null, "Esc disarms");
  assert.ok(await page.$("#dq"), "and keeps the queue open");
  await page.keyboard.press("Enter");  // Enter is the primary: it arms too
  assert.ok(await page.$("#dq .dqarm"));
  await page.keyboard.press("j"); await page.keyboard.press("k");
  assert.equal(await page.$("#dq .dqarm"), null, "moving away disarms");
  await page.keyboard.press("1"); await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "merge")).map(m => m.path), ["/w/land-ws"]);
  assert.equal((await sel(page)).key, "q:p-i", "on to the next");
});

test("armed merge expires on replacement MR, same-named twin, or target drift, while surviving unchanged refreshes (#1050)", async page => {
  const mkMergePuck = (o = {}) => ({
    ...puck("land-ws", "Land it", "raised"),
    forge: "gitlab",
    _runHost: "local",
    mr: {...MR(42), forge: "gitlab", sha: "aaa111222333", ...(o.mr || {})},
    moves: [{kind: "merge", how: "Squash", target: "main", ...(o.move || {})}],
    ...(o.puck || {}),
  });
  const load = async (p, ts = 10) => {
    await page.evaluate(([s]) => {
      window.mc.decisions({busy: false, pings: [], approvals: []});
      window.mc.update(s);
    }, [{ts, scanned: ts, host: "local", pucks: [p]}]);
  };
  await load(mkMergePuck(), 10);
  await open(page);
  assert.equal((await sel(page)).key, "m:land-ws");

  // 1. Replacement eligible MR at the same path expires confirmation; Enter within 5s does NOT merge !43
  await page.keyboard.press("Enter");
  assert.match(await page.textContent("#dq .dqarm"), /Press Enter again to confirm Merge !42/);
  await load(mkMergePuck({mr: {...MR(43), forge: "gitlab", sha: "bbb444555666"}, puck: {sig: "land-ws-43"}}), 11);
  assert.equal(await page.$("#dq .dqarm"), null, "replacement MR at same path must expire armed confirmation");
  await page.keyboard.press("Enter");
  assert.equal((await posts(page, "merge")).length, 0, "Enter within 5s must not confirm replacement MR !43");
  assert.match(await page.textContent("#dq .dqarm"), /Press Enter again to confirm Merge !43/, "Enter only arms !43 freshly");

  // Flipping back to !42 must NOT revive an expired confirmation
  await load(mkMergePuck(), 12);
  assert.equal(await page.$("#dq .dqarm"), null, "switching back after drift stays disarmed");

  // 2. Same-named twin replacement (different path or different host, even with same MR !42) expires confirmation
  await page.keyboard.press("Enter");
  assert.ok(await page.$("#dq .dqarm"));
  await load(mkMergePuck({puck: {path: "/w2/land-ws", sig: "land-ws-twin-path"}}), 13);
  assert.equal(await page.$("#dq .dqarm"), null, "same-named twin at different path must disarm");
  await page.keyboard.press("Enter");
  assert.equal((await posts(page, "merge")).length, 0, "Enter within 5s must not merge different-path twin");

  // Different host twin
  await load(mkMergePuck({puck: {path: "/w2/land-ws", _runHost: "remote", sig: "land-ws-twin-host"}}), 14);
  assert.equal(await page.$("#dq .dqarm"), null, "same-named twin on different host must disarm");
  await page.keyboard.press("Enter");
  assert.equal((await posts(page, "merge")).length, 0, "Enter within 5s must not merge different-host twin");

  // 3. Head SHA drift, target branch drift, project drift, and merge action drift all expire confirmation
  for (const [label, patch] of [
    ["head SHA", {mr: {sha: "ccc777888999"}}],
    ["target branch", {mr: {sha: "ccc777888999", target_branch: "release"}, move: {target: "release"}}],
    ["project", {mr: {sha: "ccc777888999", target_branch: "release"}, move: {target: "release"}, puck: {project: "acme/other"}}],
    ["merge action", {mr: {sha: "ccc777888999", target_branch: "release"}, move: {target: "release", how: "Merge"}, puck: {project: "acme/other"}}],
  ]) {
    const base = {puck: {path: "/w2/land-ws", _runHost: "remote", ...(patch.puck || {})}, mr: patch.mr, move: patch.move};
    await load(mkMergePuck(base), 20);
    assert.equal(await page.$("#dq .dqarm"), null, `drifted ${label} must disarm`);
    await page.keyboard.press("Enter");
    assert.equal((await posts(page, "merge")).length, 0, `Enter within 5s after ${label} drift must only re-arm`);
  }

  // 4. Unchanged snapshot refresh keeps confirmation armed and dispatches full expected identity + host
  const stable = mkMergePuck({puck: {path: "/w/land-ws", _runHost: "local"}});
  await load(stable, 30);
  await page.keyboard.press("Enter");
  assert.match(await page.textContent("#dq .dqarm"), /Press Enter again to confirm Merge !42/);
  // Unchanged target with bumped timestamp & updated non-merge text/sig
  await load({...stable, why: "ready now", sig: "land-ws-refreshed"}, 31);
  assert.match(await page.textContent("#dq .dqarm"), /Press Enter again to confirm Merge !42/, "unchanged refresh keeps confirmation armed");
  await page.keyboard.press("Enter");
  assert.deepEqual(await posts(page, "merge"), [{
    cmd: "merge",
    path: "/w/land-ws",
    host: "local",
    expected: {project: "acme/widgets", forge: "gitlab", iid: 42, ref: "!42", sha: "aaa111222333", target: "main", how: "Squash"},
  }]);
});

test("two same-named workspaces with merges: arming one never arms or merges the other (#1050, #1055)", async page => {
  const twin = (dir, iid) => ({...puck("twin", "Land " + iid, "raised"), path: `/${dir}/twin`, sig: "twin-" + iid, mr: {...MR(iid), sha: "head" + iid}, moves: [{kind: "merge", how: "Squash", target: "main"}]});
  const load = ts => page.evaluate(s => window.mc.update(s), {ts, scanned: ts, host: "local", pucks: [twin("a", 42), twin("b", 43)]});
  await page.evaluate(() => window.mc.decisions({busy: false, pings: [], approvals: []}));
  await load(10);
  await open(page);
  await page.keyboard.press("Enter");
  const first = Number((await page.textContent("#dq .dqarm")).match(/confirm Merge !(\d+)/)[1]), other = first === 42 ? 43 : 42;
  await load(11);
  assert.match(await page.textContent("#dq .dqarm"), new RegExp(`confirm Merge !${first}`), "a refresh keeps the armed one armed");
  assert.equal(await page.locator("#dq .dqarm").count(), 1, "only one is armed");
  await page.keyboard.press("j");
  assert.equal(await page.$("#dq .dqarm"), null, "moving to its twin disarms");
  await page.keyboard.press("Enter");
  assert.deepEqual(await posts(page, "merge"), [], "the twin's first Enter only arms it");
  assert.match(await page.textContent("#dq .dqarm"), new RegExp(`confirm Merge !${other}`));
  await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "merge")).map(m => [m.path, m.expected.iid]), [[other === 42 ? "/a/twin" : "/b/twin", other]], "the second merges that twin alone");
});

test("an armed merge over an open workspace page expires with its target: the queue's and the hover card's (#1050)", async page => {
  const other = puck("page-ws", "The open page", "working"), land = iid => ({...puck("land-ws", "Land it", "raised"), sig: "land-" + iid, mr: {...MR(iid), sha: "head" + iid}, moves: [{kind: "merge", how: "Squash", target: "main"}]});
  let ts = 10;
  const load = iid => page.evaluate(s => window.mc.update(s), {ts: ++ts, scanned: ts, host: "local", pucks: [other, land(iid)]});
  await load(42);
  await page.evaluate(() => { window.mc.decisions({busy: false, pings: [], approvals: []}); openPuck(ui.snap.pucks.find(p => p.name === "page-ws")) });
  await open(page);
  await page.keyboard.press("Enter");
  assert.match(await page.textContent("#dq .dqarm"), /confirm Merge !42/);
  await load(43);
  assert.equal(await page.$("#dq .dqarm"), null, "the queue drops the armed merge");
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#dq"), null);
  await page.evaluate(() => document.body.append(hoverCard(puckOf("land-ws"))));
  await page.click("#hcard .mg .go");
  assert.match(await page.textContent("#hcard .mg .go b"), /^Confirm merge !43$/);
  await load(44);
  assert.match(await page.textContent("#hcard .mg .go b"), /^Merge !44$/, "and so does the card");
  assert.deepEqual(await posts(page, "merge"), []);
});

test("one held key or a double-click acts once: it never confirms a merge or answers the question that comes next", async page => {
  const ask = (id, ts) => ({id, text: id + "?", options: ["Yes", "No"], ts, ws: [], ping: true});
  await page.evaluate(ps => window.mc.decisions({busy: false, pings: ps, approvals: []}), [ask("one", 1), ask("two", 2), ask("three", 3)]);
  await open(page);
  const answers = async () => (await posts(page, "answerPing")).map(m => m.id);
  for (let i = 0; i < 4; i++) await page.keyboard.down("1");  // the first press, then three repeats
  await page.keyboard.up("1");
  assert.deepEqual(await answers(), ["one"], "a held 1 answers one question");
  const b = await page.locator("#dq .dqsel .btn[data-i='0']").boundingBox();
  await page.mouse.dblclick(b.x + b.width / 2, b.y + b.height / 2);
  assert.deepEqual(await answers(), ["one", "two"], "a double-click answers one question");
  while ((await sel(page)).key !== "m:land-ws") await page.keyboard.press("j");
  for (let i = 0; i < 3; i++) await page.keyboard.down("Enter");
  await page.keyboard.up("Enter");
  assert.deepEqual(await posts(page, "merge"), [], "a held Enter arms the merge and leaves it armed");
  assert.match(await page.textContent("#dq .dqarm"), /again to confirm/);
  await page.keyboard.press("Escape");
  await page.locator("#dq .dqsel .btn[data-i='0']").dblclick();
  assert.deepEqual(await posts(page, "merge"), [], "a double-click arms it too");
  await page.locator("#dq .dqsel .btn[data-i='0']").click();
  assert.equal((await posts(page, "merge")).length, 1, "a separate click confirms");
});

test("holding j still walks down the queue; / stays out of the search behind an open dialog", async page => {
  await open(page);
  const n = (await rows(page)).findIndex(r => r.sel);
  await page.keyboard.down("j"); await page.keyboard.down("j"); await page.keyboard.up("j");
  assert.equal((await rows(page)).findIndex(r => r.sel), n + 2);
  await page.keyboard.press("Escape");
  await page.keyboard.press("?"); await page.keyboard.press("/");
  assert.notEqual(await page.evaluate(() => document.activeElement.id), "q");
});

test("an armed merge drains back after 5s", async page => {
  await page.clock.install();
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [SNAP, DEC]);
  await open(page);
  for (let i = 0; i < 4; i++) await page.keyboard.press("j");
  await page.keyboard.press("1");
  assert.ok(await page.$("#dq .dqarm"));
  await page.clock.runFor(5100);
  assert.equal(await page.$("#dq .dqarm"), null);
  await page.keyboard.press("1");
  assert.equal((await posts(page, "merge")).length, 0, "after it drained, a press only arms again");
});

test("a Bash approval is armed before it runs; Deny goes at once", async page => {
  await open(page);
  assert.match(await page.textContent("#dq .dqsel .dqx"), /git push --force origin main/);
  await page.keyboard.press("1");
  assert.equal((await posts(page, "approve")).length, 0);
  assert.match(await page.textContent("#dq .dqarm"), /confirm Approve & run/);
  await page.keyboard.press("1");
  assert.deepEqual((await posts(page, "approve")).map(m => m.id), ["11111111-2222-3333-4444-555555555555"]);
  await page.evaluate(d => window.mc.decisions({...d, approvals: [{id: "99999999-2222-3333-4444-555555555555", ts: 1, calls: [{tool: "Read", what: "README.md"}]}]}), DEC);
  await page.keyboard.press("k");
  assert.equal((await sel(page)).key, "a:99999999-2222-3333-4444-555555555555");
  await page.keyboard.press("2");
  assert.deepEqual((await posts(page, "deny")).map(m => m.id), ["99999999-2222-3333-4444-555555555555"]);
});

test("an empty queue is no all-clear until the whole board is in, and says so once it is", async page => {
  await page.evaluate(() => { window.mc.decisions({pings: [], approvals: [], busy: false}); window.mc.update({ts: 2, scanned: 0, pucks: []}) });
  await open(page);
  const zero = () => page.locator("#dq .dqzero").innerText(), meta = () => page.textContent("#dq .dqhd .dqm");
  const face = () => page.locator("#dq .dqzero span").first().evaluate(e => [e.innerHTML === icon("waiting", 20, "").outerHTML ? "waiting" : e.innerHTML === icon("alert", 20, "").outerHTML ? "alert" : "done", e.style.color]);
  assert.match(await zero(), /Looking for your workspaces\s+The first scan takes about a minute\./);
  assert.deepEqual(await face(), ["waiting", "var(--text3)"]);
  assert.equal(await meta(), "");
  await page.evaluate(() => window.mc.update({ts: 3, scanned: 0, pucks: [], scan_error: {msg: "GitLab login expired", ts: 3}}));
  assert.match(await zero(), /Couldn’t check your workspaces\s+The last scan failed: GitLab login expired/);
  assert.deepEqual(await face(), ["alert", "var(--text3)"], "a failure is never drawn as a success");
  await page.evaluate(() => window.mc.update({ts: 4, scanned: 4, pucks: [], halves: [{host: "local", label: "Mac", ts: 4, scanned: 4}]}));
  assert.match(await zero(), /Looking for your workspaces\s+A host has yet to answer\./);
  assert.doesNotMatch(await page.textContent("#dq"), /All clear|Inbox zero|Nothing needs you/);
  // some workspaces are in, but not every machine's: still no all-clear
  await page.evaluate(p => window.mc.update({ts: 4.5, scanned: 0, pucks: [p]}), SNAP.pucks.find(p => p.state === "working"));
  assert.match(await zero(), /Looking for the rest of your workspaces/);
  assert.equal(await meta(), "");
  await page.evaluate(() => window.mc.update({ts: 5, scanned: 5, pucks: []}));
  assert.match(await zero(), /Inbox zero\s+Nothing needs you\./);
  assert.equal(await meta(), "All clear");
  await page.keyboard.press("Escape");
});

test("a Desk round opened before the board is in never says it's complete", async page => {
  await page.evaluate(() => { window.mc.decisions({pings: [], approvals: [], busy: false, round: {slot: "09:00", settled: 0}}); window.mc.update({ts: 2, scanned: 0, pucks: []}); window.mc.round({slot: "09:00", settled: 0}) });
  assert.match(await page.locator("#dq .dqzero").innerText(), /Looking for your workspaces/);
  assert.doesNotMatch(await page.textContent("#dq"), /Round complete|Nothing waiting|0 answered/);
  await page.evaluate(() => window.mc.update({ts: 3, scanned: 3, pucks: []}));
  assert.match(await page.locator("#dq .dqzero").innerText(), /Round complete\s+Nothing waiting\./);
  await page.keyboard.press("Escape");
});

test("the queue opened before any board came says it's loading, then why it couldn't", async page => {
  const p = await page.context().newPage();
  try {
    await p.clock.install();
    await p.addInitScript(() => { window.webkit = {messageHandlers: {mc: {postMessage(){}}}} });
    await p.goto(page.url());
    await p.evaluate(() => { mc.decisions({pings: [], approvals: [], busy: false}); mc.queue(true) });
    const zero = () => p.locator("#dq .dqzero").innerText();
    assert.match(await zero(), /Looking for your workspaces\s+Loading your workspaces and agent activity\./);
    // a round started now, with a question already in: nothing to press until the board says what's in it
    await p.evaluate(() => { mc.decisions({pings: [{id: "p1", text: "Deploy?", options: ["Yes", "No"], ts: 1, ws: [], ping: true, delivery: "desk", kind: "goal"}], approvals: [], busy: false}); mc.round({slot: "", settled: 0}) });
    assert.match(await zero(), /Looking for your workspaces/);
    assert.equal(await p.locator("#dq .dqzero button").count(), 0, "no Start next while the round loads");
    await p.evaluate(() => { mc.queue(false); mc.decisions({pings: [], approvals: [], busy: false}); dqExitRound(); if (!ui.dq.open) mc.queue(true) });
    await p.evaluate(() => mc.update({error: "devbox: Connection refused"}));
    await p.clock.fastForward(16000);
    assert.match(await zero(), /Couldn’t load your workspaces\s+devbox: Connection refused/);
    await p.evaluate(() => mc.update({error: "devbox: Permission denied"}));
    assert.match(await zero(), /devbox: Permission denied/);
    await p.evaluate(() => mc.update({ts: 1, scanned: 1, pucks: []}));
    assert.match(await zero(), /Inbox zero/);
  } finally { await p.close() }
});

test("Inbox zero: a calm empty state once everything is resolved", async page => {
  await page.evaluate(() => { window.mc.decisions({pings: [], approvals: [], busy: false}); window.mc.update({ts: 2, scanned: 2, pucks: []}) });
  assert.equal(await page.evaluate(() => dqCount()), 0);
  await open(page);
  assert.match(await page.textContent("#dq .dqzero"), /Inbox zero/);
  assert.equal(await page.textContent("#dq .dqhd .dqm"), "All clear");
  await page.keyboard.press("1"); await page.keyboard.press("j");
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#dq"), null);
});

test("an older app with no mc.decisions still lists the bell's asked pings", async page => {
  await page.evaluate(() => { ui.decisions = null; window.mc.bell(1, false, [{id: "old", text: "Rebase now?", options: ["Yes"], ts: 1, ws: ["ask-ws"]}]) });
  await open(page);
  assert.ok((await rows(page)).some(r => r.key === "q:old" && r.tier === "ask"));
});

test("workspaces without an agent still show Steward drift and ready MRs; parked ones stay out", async page => {
  await page.evaluate(snap => {
    window.mc.decisions({pings: [], approvals: [], busy: false});
    const noAg = {state: "none", type: "", last: "", since: 0, task: "", tool: "", input: ""};
    window.mc.update({ts: 2, scanned: 2, pucks: [
      {...snap.pucks[1], name: "drift-no-agent", agent: noAg},
      {...snap.pucks[2], name: "land-no-agent", agent: noAg},
      {...snap.pucks[2], name: "parked-land", agent: noAg},
    ]});
    ui.parking[parkKey(ui.snap.pucks[2])] = true;
    render();
  }, SNAP);
  assert.equal(await page.evaluate(() => dqCount()), 2);
  await open(page);
  assert.deepEqual((await rows(page)).map(r => [r.tier, r.key]), [
    ["drift", "d:drift-no-agent"], ["land", "m:land-no-agent"],
  ]);
  // Defensive: even a malformed puck with agent: null still yields drift/land in dqAll()
  const keysNullAgent = await page.evaluate(() => {
    const saved = ui.snap.pucks;
    ui.snap = {...ui.snap, pucks: [{...saved[0], agent: null}, {...saved[1], agent: null}]};
    const ks = dqAll().map(it => it.key);
    ui.snap = {...ui.snap, pucks: saved};
    return ks;
  });
  assert.deepEqual(keysNullAgent, ["d:drift-no-agent", "m:land-no-agent"]);
});

test("claude: false disables Approve & run with a note while keeping Deny enabled; Read approves in one press", async page => {
  const safeId = "22222222-3333-4444-5555-666666666666";
  await page.evaluate(id => {
    window.mc.decisions({busy: false, claude: false, pings: [], approvals: [{id, ts: 1, calls: [{tool: "Read", what: "README.md"}]}]});
  }, safeId);
  await open(page);
  assert.equal(await page.isDisabled("#dq .dqsel .dqa .btn[data-i='0']"), true, "Approve & run disabled when not Claude");
  assert.equal(await page.isDisabled("#dq .dqsel .dqa .btn[data-i='1']"), false, "Deny remains enabled");
  assert.match(await page.textContent("#dq .dqsel .dqn"), /Switch Chief back to Claude/);
  await page.keyboard.press("1");
  assert.equal((await posts(page, "approve")).length, 0, "disabled Approve does not fire");
  // Switch back to Claude: a non-destructive Read approves in one press without arming
  await page.evaluate(id => {
    window.mc.decisions({busy: false, claude: true, pings: [], approvals: [{id, ts: 1, calls: [{tool: "Read", what: "README.md"}]}]});
  }, safeId);
  await page.keyboard.press("1");
  assert.equal(await page.$("#dq .dqarm"), null, "Read does not need two-step arm");
  assert.deepEqual((await posts(page, "approve")).map(m => m.id), [safeId]);
});

test("exec waits for its issuer and returns after a rejected approval", async page => {
  const card = {id: "issued", switchTo: "", calls: [{tool: "Bash", kind: "exec", what: "printf test"}]};
  const snapshot = {pings: [], approvals: [card], busy: false, claude: false};
  await page.evaluate(d => window.mc.decisions(d), {...snapshot, approvals: [{...card, switchTo: "Antigravity"}]});
  await open(page);
  const approve = "#dq .dqsel .dqa .btn[data-i='0']";
  assert.equal(await page.isDisabled(approve), true);
  assert.match(await page.textContent("#dq .dqsel"), /Switch Chief to Antigravity/);
  await page.keyboard.press("1");
  assert.deepEqual(await posts(page, "approve"), []);
  await page.evaluate(d => window.mc.decisions(d), snapshot);
  await page.click(approve);
  if (!(await posts(page, "approve")).length) await page.click(approve);
  assert.deepEqual((await posts(page, "approve")).map(m => m.id), ["issued"]);
  await page.evaluate(d => window.mc.decisions(d), {...snapshot, busy: true});
  assert.equal(await page.isDisabled(approve), true);
  await page.evaluate(d => window.mc.decisions(d), snapshot);
  assert.equal(await page.isEnabled(approve), true);
  await page.evaluate(d => window.mc.decisions(d), {...snapshot, approvals: []});
  assert.equal(await page.$("#dq .dqrow[data-key='a:issued']"), null);
});

test("#292: an exec call without a provider restriction stays enabled; Always allow posts always; a blocked-only call is dismissed, never approved", async page => {
  const id = "33333333-4444-5555-6666-777777777777", bid = "44444444-5555-6666-7777-888888888888";
  await page.evaluate(([id, bid]) => window.mc.decisions({busy: false, claude: false, pings: [], approvals: [
    {id, ts: 1, calls: [{tool: "Bash", kind: "exec", what: "gh pr view 1 --json a,b | head", always: ["Bash(gh pr view:*)"]}]},
    {id: bid, ts: 2, calls: [{tool: "Write", kind: "blocked", what: "/etc/x"}]}]}), [id, bid]);
  await open(page);
  assert.equal((await sel(page)).key, "a:" + id);
  assert.equal(await page.isDisabled("#dq .dqsel .dqa .btn[data-i='0']"), false, "exec isn't gated on Claude");
  assert.match(await page.textContent("#dq .dqsel .dqa .btn[data-i='1']"), /Always allow/);
  assert.match(await page.textContent("#dq .dqsel"), /Always allow adds: Bash\(gh pr view:\*\)/);
  await page.keyboard.press("2"); await page.keyboard.press("2");  // a Bash call arms first
  assert.deepEqual((await posts(page, "approve")).map(m => [m.id, m.always]), [[id, true]]);
  assert.equal((await sel(page)).key, "a:" + bid, "on to the next");
  assert.match(await page.textContent("#dq .dqsel .dqa"), /^1Dismiss$/, "one button: no Approve");
  assert.match(await page.textContent("#dq .dqsel .dqn"), /can't allow/);
  await page.keyboard.press("1");
  assert.deepEqual((await posts(page, "deny")).map(m => m.id), [bid]);
});

test("failed merge, steward, and agent answers restore their items to the queue instead of vanishing", async page => {
  await open(page);
  // Fail waiting agent answer
  await page.keyboard.press("j"); await page.keyboard.press("j");
  assert.equal((await sel(page)).key, "w:ask-ws");
  await page.evaluate(() => window.mc.asked({name: "ask-ws", question: "Pick one", options: [{label: "Postgres"}]}));
  await page.keyboard.press("1");
  assert.equal(await page.$("#dq .dqrow[data-key='w:ask-ws']"), null);
  await page.evaluate(() => window.mc.answered({name: "ask-ws", error: "pane closed"}));
  assert.ok(await page.$("#dq .dqrow[data-key='w:ask-ws']"), "failed answer returns to the queue");
  assert.match(await page.textContent(".toast"), /pane closed/);
  // Fail Steward confirm
  await page.click("#dq .dqrow[data-key='d:drift-ws']");
  await page.keyboard.press("1");
  assert.equal(await page.$("#dq .dqrow[data-key='d:drift-ws']"), null);
  await page.evaluate(() => window.mc.steward({name: "drift-ws", error: "host unreachable"}));
  assert.ok(await page.$("#dq .dqrow[data-key='d:drift-ws']"), "failed steward update returns to the queue");
  // Fail Merge
  await page.click("#dq .dqrow[data-key='m:land-ws']");
  await page.keyboard.press("1"); await page.keyboard.press("Enter");
  assert.equal(await page.$("#dq .dqrow[data-key='m:land-ws']"), null);
  await page.evaluate(() => window.mc.merged({path: "/w/land-ws", op: "merge", error: "pipeline still running"}));
  assert.ok(await page.$("#dq .dqrow[data-key='m:land-ws']"), "failed merge returns to the queue");
});

test("autonomy tier 2 suggest marks the suggested choice and explains why", async page => {
  await page.evaluate(() => {
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: [
      {id: "p-sug", text: "Rebase before merge?", options: ["Rebase", "Skip"], ts: 10, ws: ["land-ws"], ping: true,
        suggest: {choice: "Rebase", prob: 0.9, count: 10, agree: 9}},
    ]});
  });
  await open(page);
  assert.equal(await page.getAttribute("#dq .dqsel .dqa .btn[data-i='0']", "aria-label"), "Rebase, suggested");
  assert.ok(await page.$("#dq .dqsel .dqa .btn.sug[data-i='0']"));
  assert.match(await page.textContent("#dq .dqsel .dqn"), /Suggested: Rebase \(9\/10 before\)/);
});

test("snooze wakes up early when an item's signature changes, and the snoozed button restores items", async page => {
  await page.evaluate(() => {
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: []});
    window.mc.update({ts: 2, scanned: 2, pucks: [
      {...ui.snap.pucks[0], name: "ask-ws", agent: {...ui.snap.pucks[0].agent, state: "waiting", last: "Question 1", since: 1700000001000}},
    ]});
  });
  await open(page);
  await page.keyboard.press("z");
  assert.match(await page.textContent("#dq .dqzero"), /1 snoozed item will return in an hour/);
  assert.match(await page.textContent("#dq .dqft"), /1 snoozed/);
  // Click "Show 1 snoozed" to restore
  await page.click("#dq .dqzero button");
  assert.ok(await page.$("#dq .dqrow[data-key='w:ask-ws']"), "Show snoozed brings it back");
  // Snooze again, then change the agent's question (new sig) -> wakes up immediately
  await page.keyboard.press("z");
  assert.equal(await page.$("#dq .dqrow[data-key='w:ask-ws']"), null);
  await page.evaluate(() => {
    window.mc.update({ts: 3, scanned: 3, pucks: [
      {...ui.snap.pucks[0], name: "ask-ws", agent: {...ui.snap.pucks[0].agent, state: "waiting", last: "Brand new question 2", since: 1700000002000}},
    ]});
  });
  assert.ok(await page.$("#dq .dqrow[data-key='w:ask-ws']"), "a new question on the same workspace wakes up immediately");
});

test("Enter on Close/footer buttons activates them instead of picking option 1; ⌘⇧U waits behind All output", async page => {
  await open(page);
  await page.focus("#dq .dqhd button[aria-label='Close']");
  await page.keyboard.press("Enter");
  assert.equal(await page.$("#dq"), null, "Enter on Close button closes the queue");
  assert.equal((await posts(page, "approve")).length, 0, "did not trigger option 1");
  await open(page);
  await page.focus("#dq .dqft .lnk");
  await page.keyboard.press("Enter");
  assert.equal(await page.$("#dq"), null, "Enter on All questions… closes the queue");
  assert.equal((await posts(page, "inbox")).length, 1, "and opens the inbox");
  // While All output is open, ⌘⇧U doesn't open the queue behind it
  await page.evaluate(() => { ui.out = {name: "ask-ws"} });
  await page.keyboard.press("Meta+Shift+U");
  assert.equal(await page.$("#dq"), null, "queue does not open behind All output");
  await page.evaluate(() => { ui.out = null });
});

test("delivery policy: Decision Queue lists banner and desk pings and drops board pings; board still shows on workspace card", async page => {
  await page.evaluate(() => {
    window.mc.update({ts: 10, scanned: 10, pucks: [
      {name: "ws-desk", path: "/w/ws-desk", project: "acme/widgets", goal: "Desk work", state: "quiet", why: "", progress: 0, steps: [], step_index: 0,
        step: "merge", owner: "me", hidden: false, action: "", changed: null, agent: {state: "idle", type: "claude", last: "", since: 1700000000000, task: "", tool: "", input: ""},
        mr: null, branch: "b-desk", puck: null, sig: "ws-desk", built: true},
      {name: "ws-board", path: "/w/ws-board", project: "acme/widgets", goal: "Board work", state: "quiet", why: "", progress: 0, steps: [], step_index: 0,
        step: "review", owner: "me", hidden: false, action: "", changed: null, agent: {state: "idle", type: "claude", last: "", since: 1700000000000, task: "", tool: "", input: ""},
        mr: null, branch: "b-board", puck: null, sig: "ws-board", built: true},
    ]});
    window.mc.bell(2, false, [
      {id: "p-banner", text: "Watch: check prod?", options: ["Check", "Skip"], ts: 10, ws: ["ws-desk"], delivery: "banner"},
      {id: "p-desk", text: "Review verdict ready", options: ["Approve", "Hold"], ts: 20, ws: ["ws-desk"], delivery: "desk"},
      {id: "p-board", text: "Board-only note on ws-board", options: ["Got it", "Ignore"], ts: 30, ws: ["ws-board"], delivery: "board"},
    ]);
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: [
      {id: "p-banner", text: "Watch: check prod?", options: ["Check", "Skip"], ts: 10, ws: ["ws-desk"], ping: true, delivery: "banner"},
      {id: "p-desk", text: "Review verdict ready", options: ["Approve", "Hold"], ts: 20, ws: ["ws-desk"], ping: true, delivery: "desk"},
      {id: "p-legacy", text: "Legacy ping without delivery field", options: ["OK"], ts: 25, ws: [], ping: true},
      {id: "p-board", text: "Board-only note on ws-board", options: ["Got it", "Ignore"], ts: 30, ws: ["ws-board"], ping: true, delivery: "board"},
    ]});
  });
  assert.equal(await page.evaluate(() => dqCount()), 3, "badge counts banner, desk, and legacy pings — never board");
  await open(page);
  assert.deepEqual((await rows(page)).map(r => r.key), ["q:p-banner", "q:p-desk", "q:p-legacy"],
    "Decision Queue lists banner, desk, and omitted-delivery pings and drops board");
  // Navigate to the desk ping and answer it with a real key press
  await page.keyboard.press("j");
  assert.equal((await sel(page)).key, "q:p-desk");
  await page.keyboard.press("1");
  assert.deepEqual((await posts(page, "answerPing")).map(m => [m.id, m.text]), [["p-desk", "Approve"]]);
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#dq"), null);

  // Even when mc.decisions is null (older app fallback to ui.bell.asked), desk stays and board stays out of Decision Queue
  await page.evaluate(() => {
    window.mc.decisions(null);
    window.mc.bell(2, false, [
      {id: "p-banner", text: "Watch: check prod?", options: ["Check", "Skip"], ts: 10, ws: ["ws-desk"], delivery: "banner"},
      {id: "p-desk-2", text: "Second desk verdict", options: ["Approve", "Hold"], ts: 22, ws: ["ws-desk"], delivery: "desk"},
      {id: "p-board", text: "Board-only note on ws-board", options: ["Got it", "Ignore"], ts: 30, ws: ["ws-board"], delivery: "board"},
    ]);
  });
  assert.equal(await page.evaluate(() => dqCount()), 2, "fallback badge counts banner + desk and excludes board");
  await open(page);
  assert.deepEqual((await rows(page)).map(r => r.key), ["q:p-banner", "q:p-desk-2"], "fallback Decision Queue keeps desk and drops board");
  await page.keyboard.press("Escape");

  // Meanwhile the board ping is still rendered on ws-board's workspace card and answerable there
  await page.click(".cell[data-name='ws-board']");
  await page.waitForSelector(".abox .aq");
  assert.match(await page.textContent(".abox .aq"), /Board-only note on ws-board/);
  await page.click(".abox .pchips button:first-child");
  assert.deepEqual((await posts(page, "answerPing")).slice(-1).map(m => [m.id, m.text]), [["p-board", "Got it"]]);
});

test("opening a ping in the Decision Queue posts pingOpen once per ping across keyboard navigation and clicks", async page => {
  await open(page);
  assert.deepEqual(await posts(page, "pingOpen"), [], "selected approval is not a ping");
  await page.keyboard.press("j");
  assert.deepEqual(await posts(page, "pingOpen"), [{cmd: "pingOpen", id: "p-q", via: "queue"}]);
  await page.keyboard.press("k");
  await page.keyboard.press("j");
  assert.deepEqual(await posts(page, "pingOpen"), [{cmd: "pingOpen", id: "p-q", via: "queue"}], "stepping back onto the same ping does not re-emit pingOpen");
  await page.click("#dq .dqrow[data-key='q:p-i']");
  assert.deepEqual(await posts(page, "pingOpen"), [
    {cmd: "pingOpen", id: "p-q", via: "queue"},
    {cmd: "pingOpen", id: "p-i", via: "queue"},
  ]);
});

test("Desk round: ranks by cost of waiting (merge and agent first), shows drafted answers, and Enter accepts them", async page => {
  await page.evaluate(() => {
    const mkPuck = (name, state, agent = "idle", extra = {}) => ({
      name, path: "/w/" + name, project: "acme/widgets", goal: "Goal " + name, state, why: "", progress: 0,
      steps: [], step_index: 0, step: "freeform", owner: "me", hidden: false, action: "", changed: null,
      agent: {state: agent, type: "claude", last: agent === "waiting" ? "Which schema?" : "", since: 1700000005000, task: "", tool: "", input: ""},
      mr: null, branch: "b-" + name, puck: null, sig: name + state + agent, built: true, ...extra,
    });
    window.mc.update({ts: 100, scanned: 100, pucks: [
      mkPuck("wait-ws", "needs", "waiting"),
      mkPuck("land-ws", "raised", "idle", {mr: {iid: 99, ref: "!99", state: "opened", title: "Ship 99", target_branch: "main"}, moves: [{kind: "merge", how: "Squash", target: "main"}]}),
      mkPuck("goal-ws", "quiet", "idle"),
    ]});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: [
      {id: "p-info", text: "FYI nightly report", options: [], ts: 1, ws: [], ping: true, delivery: "desk", kind: "bughunt-summary"},
      {id: "p-goal", text: "Set a goal for goal-ws?", options: ["Set goal", "Park"], ts: 2, ws: ["goal-ws"], ping: true, delivery: "desk", kind: "goal"},
      {id: "p-agent", text: "Agent stuck on lint", options: ["Retry", "Stop"], ts: 50, ws: ["goal-ws"], ping: true, delivery: "banner", kind: "agent-stuck"},
      {id: "p-merge", text: "Merge !12 held by review", options: ["Merge now", "Keep held"], ts: 80, ws: [], ping: true, delivery: "desk", kind: "merge-held",
        suggest: {choice: "Keep held", prob: 0.85, count: 6, agree: 5}},
    ]});
  });

  await page.evaluate(() => window.mc.round({settled: 3, slot: "2026-12-14 08:30"}));
  await page.waitForSelector("#dq[data-mode='round']");
  assert.equal(await page.textContent("#dq .dqhd h2"), "Desk round");
  assert.match(await page.textContent("#dq .dqhd .dqm"), /6 decisions · 3 settled without you/);

  // Cost-of-waiting ranking: merge blockers first, then agent blockers, then other decisions, then info
  assert.deepEqual((await rows(page)).map(r => [r.tier, r.key]), [
    ["merge", "m:land-ws"],
    ["merge", "q:p-merge"],
    ["agent", "q:p-agent"],
    ["agent", "w:wait-ws"],
    ["other", "q:p-goal"],
    ["info", "q:p-info"],
  ]);

  // Every row with actions displays its drafted answer (first option, or suggested option when present); the selected one on its button, not a chip
  const drafts = await page.$$eval("#dq .dqrow", es => es.map(e => [e.dataset.key, e.querySelector(".dqdraft")?.textContent || e.querySelector(".btn[data-draft='true'] .dql")?.textContent || ""]));
  assert.equal(await page.$("#dq .dqsel .dqdraft"), null, "the selected row drops its repeated draft chip");
  assert.deepEqual(drafts, [
    ["m:land-ws", "Merge !99…"],
    ["q:p-merge", "↵ Keep held"],
    ["q:p-agent", "↵ Retry"],
    ["w:wait-ws", ""],  // agent options load on selection
    ["q:p-goal", "↵ Set goal"],
    ["q:p-info", "↵ Dismiss"],
  ]);

  // Selected merge item: Enter arms first, second Enter confirms (safety preserved)
  assert.equal((await sel(page)).key, "m:land-ws");
  await page.keyboard.press("Enter");
  assert.equal((await posts(page, "merge")).length, 0, "first Enter arms merge");
  await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "merge")).map(m => m.path), ["/w/land-ws"]);

  // Next item is q:p-merge whose drafted answer is the suggested option ("Keep held"): single Enter accepts it
  assert.equal((await sel(page)).key, "q:p-merge");
  assert.equal(await page.getAttribute("#dq .dqsel .dqa .btn[data-draft='true']", "data-i"), "1");
  await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "answerPing")).slice(-1).map(m => [m.id, m.text]), [["p-merge", "Keep held"]]);

  // Next item is q:p-agent whose drafted answer is first option ("Retry"): single Enter accepts it
  assert.equal((await sel(page)).key, "q:p-agent");
  await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "answerPing")).slice(-1).map(m => [m.id, m.text]), [["p-agent", "Retry"]]);

  // Step past wait-ws to q:p-goal and accept its drafted first option with Enter
  await page.keyboard.press("j");
  assert.equal((await sel(page)).key, "q:p-goal");
  await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "answerPing")).slice(-1).map(m => [m.id, m.text]), [["p-goal", "Set goal"]]);

  // Close early: roundDone is emitted once with accurate n, settled, answered, secs
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#dq"), null);
  const done = await posts(page, "roundDone");
  assert.equal(done.length, 1);
  assert.equal(done[0].n, 6);
  assert.equal(done[0].settled, 3);
  assert.equal(done[0].answered, 4);
  assert.equal(typeof done[0].secs, "number");
  assert.ok(done[0].secs >= 0);
});

test("Desk round: caps at 10 items and rolls the rest over without creeping; completing logs roundDone and can start next batch", async page => {
  const pings = [];
  for (let i = 1; i <= 14; i++) {
    pings.push({
      id: "p-" + i,
      text: `Decision ${i}?\nOptions detail ${i}`,
      options: [`Accept ${i}`, `Skip ${i}`],
      ts: i * 10,
      ws: [],
      ping: true,
      delivery: "desk",
      kind: i <= 3 ? "merge-held" : i <= 6 ? "agent-stuck" : "goal",
    });
  }
  await page.evaluate(ps => {
    window.mc.update({ts: 500, scanned: 500, pucks: []});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: ps, round: {slot: "2026-12-14 12:30", n: 14, settled: 2}});
  }, pings);

  // Open normal queue first, then click "Start round" button in the header
  await open(page);
  assert.equal((await rows(page)).length, 14, "normal Decision Queue shows all 14 items");
  await page.click("#dq .dqmode");
  await page.waitForSelector("#dq[data-mode='round']");

  assert.equal((await rows(page)).length, 10, "Desk round caps at 10 items");
  assert.deepEqual((await rows(page)).map(r => r.key), [
    "q:p-1", "q:p-2", "q:p-3", "q:p-4", "q:p-5", "q:p-6", "q:p-7", "q:p-8", "q:p-9", "q:p-10",
  ]);
  assert.match(await page.textContent("#dq .dqroll"), /4 more items roll over to the next round/);
  assert.match(await page.textContent("#dq .dqhd .dqm"), /10 decisions · 2 settled without you · 4 roll over/);

  // Answer first item with Enter: 9 remain in this round (p-11 does NOT creep in)
  await page.keyboard.press("Enter");
  assert.equal((await rows(page)).length, 9, "answering 1 of 10 leaves 9 in the round");
  assert.equal(await page.$("#dq .dqrow[data-key='q:p-11']"), null, "rolled-over item stays out of the current round");
  assert.match(await page.textContent("#dq .dqroll"), /4 more items roll over to the next round/);

  // Answer the remaining 9 items with Enter
  for (let i = 0; i < 9; i++) await page.keyboard.press("Enter");
  assert.match(await page.textContent("#dq .dqzero"), /Round complete/);
  assert.match(await page.textContent("#dq .dqzero"), /10 answered\. 2 settled without you/);
  assert.match(await page.textContent("#dq .dqzero"), /4 more items roll over to the next round/);

  // roundDone posted immediately on completion (once)
  const done1 = await posts(page, "roundDone");
  assert.equal(done1.length, 1);
  assert.equal(done1[0].n, 10);
  assert.equal(done1[0].settled, 2);
  assert.equal(done1[0].answered, 10);

  // Clicking "Start next 4" opens a new round with the 4 rolled-over items
  await page.click("#dq .dqzero button");
  assert.deepEqual((await rows(page)).map(r => r.key), ["q:p-11", "q:p-12", "q:p-13", "q:p-14"]);
  assert.equal(await page.$("#dq .dqroll"), null, "no more roll-over items left");

  // Switching to "Show all" finishes that round (0 answered) and switches back to queue mode
  await page.click("#dq .dqmode");
  assert.equal(await page.getAttribute("#dq", "data-mode"), "queue");
  const done2 = await posts(page, "roundDone");
  assert.equal(done2.length, 2);
  assert.equal(done2[1].n, 4);
  assert.equal(done2[1].answered, 0);
});

test("Desk round: an approval that needs a provider switch drafts nothing, so Enter never denies it; an approved one counts as answered", async page => {
  await page.evaluate(() => {
    window.mc.update({ts: 600, scanned: 600, pucks: []});
    window.mc.decisions({busy: false, claude: true, pings: [], approvals: [
      {id: "a-switch", ts: 10, switchTo: "Antigravity", calls: [{tool: "Read", what: "README.md", kind: "rule"}]},
      {id: "a-ok", ts: 20, switchTo: "", calls: [{tool: "Read", what: "CHANGELOG.md", kind: "rule"}]},
    ]});
    window.mc.round({settled: 0, slot: "2026-12-14 16:30"});
  });
  await page.waitForSelector("#dq[data-mode='round']");
  assert.equal((await sel(page)).key, "a:a-switch");
  assert.equal(await page.$("#dq .dqrow[data-key='a:a-ok'] .dqdraft") != null, true, "an unselected row shows its draft chip");
  assert.equal(await page.$("#dq .dqsel .dqa .btn[data-draft='true']"), null);
  await page.keyboard.press("Enter");
  assert.deepEqual(await posts(page, "deny"), [], "Enter does nothing without a draft");
  await page.keyboard.press("j");
  assert.equal((await sel(page)).key, "a:a-ok");
  assert.equal(await page.textContent("#dq .dqsel .btn[data-draft='true'] .dql"), "Approve & run");
  await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "approve")).map(m => m.id), ["a-ok"]);
  await page.keyboard.press("Escape");
  const done = await posts(page, "roundDone");
  assert.deepEqual(done.map(d => [d.slot, d.n, d.answered]), [["2026-12-14 16:30", 2, 1]], "the approval counts as answered; roundDone names its slot");
});

test("Desk round at 480 px: a long drafted choice wraps inside its button, keeping its number and ↵ badge inside the list in both appearances", async page => {
  const LONGS = ["This month after the application deployment finishes and the team completes all of its release checks", "deploy/" + "x".repeat(90)];  // one unbroken word too
  for (const [scheme, LONG] of ["light", "dark"].flatMap(s => LONGS.map(l => [s, l]))) {
    await page.emulateMedia({colorScheme: scheme});
    await page.setViewportSize({width: 480, height: 800});
    await page.evaluate(([long, slot]) => {
      window.mc.update({ts: 800, scanned: 800, pucks: []});
      window.mc.decisions({busy: false, claude: true, approvals: [], pings: [
        {id: "short", text: "Ship it?", options: ["Yes", "No"], ts: 1, ws: [], ping: true, delivery: "desk", kind: "goal"},
        {id: "long", text: "When should this land?", options: [long, "Next week"], ts: 2, ws: [], ping: true, delivery: "desk", kind: "goal"}]});
      window.mc.round({settled: 0, slot});
    }, [LONG, `2026-12-14 12:30 ${scheme} ${LONG.length}`]);
    await page.waitForSelector("#dq[data-mode='round']");
    for (let n = 0; n < 3 && (await sel(page)).key !== "q:long"; n++) await page.keyboard.press("j");
    assert.equal((await sel(page)).key, "q:long", "J reaches the long one");
    const m = await page.$eval("#dq .dqsel .dqa .btn[data-draft='true']", b => {
      const r = b.getBoundingClientRect(), list = b.closest(".dqlist").getBoundingClientRect(), label = b.querySelector(".dql");
      const ks = [...b.querySelectorAll(".dqk")].map(k => { const q = k.getBoundingClientRect(); return {t: k.textContent, l: q.left, r: q.right, w: q.width} });
      return {r: r.right, l: r.left, list: list.right, h: r.height, label: label && label.textContent, lw: label.scrollWidth, lc: label.clientWidth, ks};
    });
    assert.equal(m.label, LONG, scheme + ": the whole label");
    const note = await page.$eval("#dq .dqsel .dqn", e => ({r: e.getBoundingClientRect().right, list: e.closest(".dqlist").getBoundingClientRect().right, sw: e.closest(".dqlist").scrollWidth, cw: e.closest(".dqlist").clientWidth}));
    assert.ok(note.r <= note.list + 0.5 && note.sw <= note.cw, scheme + ": the Draft note wraps inside the list too");
    assert.ok(m.r <= m.list + 0.5, `${scheme}: the button stays inside the list (${m.r} > ${m.list})`);
    assert.ok(m.lw <= m.lc + 1, scheme + ": the label isn't clipped");
    assert.ok(m.h > 30, scheme + ": it wraps to more lines");
    assert.deepEqual(m.ks.map(k => k.t), ["1", "↵"]);
    for (const k of m.ks) assert.ok(k.w >= 15 && k.l >= m.l && k.r <= m.r + 0.5, `${scheme}: badge ${k.t} whole and inside the button`);
    const short = await page.$eval("#dq .dqsel .dqa .btn[data-i='1']", b => b.getBoundingClientRect().height);
    assert.equal(short, 24, "a short choice keeps the small control height");
    await page.keyboard.press("Escape");
  }
});

test("Desk round: one opened before anything waits fills with the first items to arrive", async page => {
  await page.evaluate(() => {
    window.mc.update({ts: 700, scanned: 700, pucks: []});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: []});
    window.mc.round({settled: 1, slot: "2026-12-14 08:30"});
  });
  await page.waitForSelector("#dq[data-mode='round']");
  assert.match(await page.textContent("#dq .dqzero"), /Round complete/);
  await page.evaluate(() => window.mc.decisions({busy: false, claude: true, approvals: [], pings: [
    {id: "late", text: "Late question?", options: ["Yes", "No"], ts: 5, ws: [], ping: true, delivery: "desk", kind: "goal"}]}));
  assert.deepEqual((await rows(page)).map(r => r.key), ["q:late"]);
  assert.equal(await page.$("#dq .dqroll"), null, "it's in this round, not rolled over");
  await page.keyboard.press("Enter");
  const done = await posts(page, "roundDone");
  assert.deepEqual(done.map(d => [d.n, d.settled, d.answered]), [[1, 1, 1]]);
});

test("Desk round: a raised workspace with nothing to land ranks behind a waiting agent; same-named twins fill one batch slot", async page => {
  await page.evaluate(() => {
    const mk = (name, path, state, extra = {}) => ({name, path, project: "acme/widgets", goal: "Goal", state, why: "", progress: 0, steps: [], step_index: 0, step: "goal",
      owner: "me", hidden: false, action: "", changed: null, agent: {state: "idle", type: "claude", last: "", since: 1700000005000, task: "", tool: "", input: ""},
      mr: null, branch: "b", puck: null, sig: name + path, built: true, ...extra});
    const mrMove = {mr: {iid: 5, ref: "!5", state: "opened", title: "Ship 5", target_branch: "main", updated_ts: 1}, moves: [{kind: "merge", how: "Squash", target: "main"}]};
    window.mc.update({ts: 800, scanned: 800, pucks: [
      mk("goal-ws", "/w/goal-ws", "raised"),
      mk("twin", "/a/twin", "raised", mrMove), mk("twin", "/b/twin", "raised", mrMove),
    ]});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: [
      {id: "p-agent", text: "Agent stuck", options: ["Retry", "Stop"], ts: 50, ws: [], ping: true, delivery: "banner", kind: "agent-stuck"}]});
    window.mc.round({settled: 0, slot: "s", limit: 3});
  });
  await page.waitForSelector("#dq[data-mode='round']");
  assert.deepEqual((await rows(page)).map(r => [r.tier, r.key]), [["merge", "m:twin"], ["agent", "q:p-agent"], ["other", "m:goal-ws"]],
    "goal-ws (raised, no move) is not 'Blocks a merge'; the twin shows once and the batch still holds 3 items");
  assert.match(await page.textContent("#dq .dqroll"), /1 more item rolls over/, "the second twin rolls over");
});

test("Desk round: Start next keeps its own slot; a banner for the open round keeps it; a logged slot reopens without settled; a settled-only round can start", async page => {
  const ps = Array.from({length: 11}, (_, i) => ({id: "s-" + i, text: `Q${i}?`, options: ["Yes", "No"], ts: i + 1, ws: [], ping: true, delivery: "desk", kind: "goal"}));
  await page.evaluate(ps => {
    window.mc.update({ts: 900, scanned: 900, pucks: []});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: ps, round: {slot: "2026-12-14 12:30", settled: 6}});  // a newer round is pending
    window.mc.round({settled: 2, slot: "2026-12-14 08:30"});  // the older banner, clicked
  }, ps);
  await page.waitForSelector("#dq[data-mode='round']");
  await page.keyboard.press("Enter");
  await page.evaluate(() => window.mc.round({settled: 2, slot: "2026-12-14 08:30"}));  // its banner again, while it's open
  assert.equal((await rows(page)).length, 9, "the open round carries on: not restarted with a fresh batch");
  for (let i = 0; i < 9; i++) await page.keyboard.press("Enter");
  await page.click("#dq .dqzero button");  // Start next 1
  await page.keyboard.press("Escape");
  assert.deepEqual((await posts(page, "roundDone")).map(d => [d.slot, d.settled, d.answered]),
    [["2026-12-14 08:30", 2, 10], ["2026-12-14 08:30", 0, 0]], "Start next names the 08:30 round, never the pending 12:30 one");
  await page.evaluate(() => window.mc.round({settled: 2, slot: "2026-12-14 08:30"}));  // the logged banner, clicked again
  await page.waitForSelector("#dq[data-mode='round']");
  assert.doesNotMatch(await page.textContent("#dq .dqhd .dqm"), /settled/, "a logged slot's settled count isn't counted again");
  await page.keyboard.press("Escape");
  // Quiet held the banner of a round with only settled items: Start round still opens it
  await page.evaluate(() => window.mc.decisions({busy: false, claude: true, approvals: [], pings: [], round: {slot: "2026-12-14 16:30", settled: 4}}));
  await open(page);
  await page.click("#dq .dqmode");
  await page.waitForSelector("#dq[data-mode='round']");
  assert.match(await page.textContent("#dq .dqzero"), /4 settled without you/);
});

test("Desk round: opened while the page loads, it waits for the app's list before fixing its batch; a raised MR with no move still blocks a merge", async page => {
  await page.evaluate(() => {
    window.mc.decisions(null);
    window.mc.round({settled: 0, slot: "s2"});
    window.mc.update({ts: 1000, scanned: 1000, pucks: [{name: "pr-ws", path: "/w/pr-ws", project: "acme/widgets", goal: "Land", state: "raised", why: "", progress: 0,
      steps: [], step_index: 0, step: "rebase", owner: "me", hidden: false, action: "", changed: null, agent: {state: "idle", type: "claude", last: "", since: 1, task: "", tool: "", input: ""},
      mr: {iid: 8, ref: "!8", state: "opened", title: "Ship 8", target_branch: "main", updated_ts: 3}, moves: [], branch: "b", puck: null, sig: "pr", built: true}]});
  });
  await page.evaluate(() => window.mc.decisions({busy: false, claude: true, pings: [{id: "g", text: "Goal?", options: ["Yes"], ts: 1, ws: [], ping: true, delivery: "desk", kind: "goal"},
    {id: "about-pr", text: "pr-ws: which reviewer?", options: ["Ann", "Bo"], ts: 2, ws: ["pr-ws"], ping: true, delivery: "desk", kind: "goal"}], approvals: []}));
  await page.waitForSelector("#dq[data-mode='round']");
  assert.deepEqual((await rows(page)).map(r => [r.tier, r.key]), [["merge", "q:about-pr"], ["merge", "m:pr-ws"], ["other", "q:g"]],
    "all in the batch; the MR, and a question about its workspace, block a merge");
});

test("Desk round: a round emptied from outside (resolved elsewhere) logs once on the change, with its size, and Esc doesn't log again", async page => {
  const q = id => ({id, text: id + "?", options: ["Yes", "No"], ts: 1, ws: [], ping: true, delivery: "desk", kind: "goal"});
  await page.evaluate(([a]) => {
    window.mc.update({ts: 1100, scanned: 1100, pucks: []});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: [a], round: {slot: "2026-12-15 00:30", settled: 6}});
    window.mc.round({settled: 6, slot: "2026-12-15 00:30"});
  }, [q("only")]);
  await page.waitForSelector("#dq[data-mode='round']");
  assert.deepEqual(await posts(page, "roundDone"), []);
  await page.evaluate(() => window.mc.decisions({busy: false, claude: true, approvals: [], pings: [], round: {slot: "2026-12-15 00:30", settled: 6}}));  // greenlight.py resolve
  assert.match(await page.textContent("#dq .dqzero"), /Round complete/);
  const atEmpty = (await posts(page, "roundDone")).map(d => [d.slot, d.n, d.settled, d.answered]);
  assert.deepEqual(atEmpty, [["2026-12-15 00:30", 1, 6, 0]], "logged as it emptied, before any Esc or reload (n stays its initial size)");
  await page.keyboard.press("Escape");
  assert.equal((await posts(page, "roundDone")).length, 1, "Esc doesn't log it again");
});

test("Desk round: restoring a snoozed item after the round logged starts a new interval, so its answer is counted", async page => {
  await page.evaluate(() => {
    localStorage.clear();
    window.mc.update({ts: 1200, scanned: 1200, pucks: []});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: [{id: "keep", text: "Keep it?", options: ["Keep", "Drop"], ts: 1, ws: [], ping: true, delivery: "desk", kind: "goal"}]});
    window.mc.round({settled: 2, slot: "2026-12-15 08:30"});
  });
  await page.waitForSelector("#dq[data-mode='round']");
  await page.keyboard.press("z");
  assert.match(await page.textContent("#dq .dqzero"), /Round complete/);
  await page.click("#dq .dqfl .lnk[title='Show snoozed items again']");
  assert.equal((await sel(page)).key, "q:keep");
  await page.keyboard.press("Enter");
  await page.keyboard.press("Escape");
  assert.deepEqual((await posts(page, "answerPing")).map(m => m.text), ["Keep"]);
  assert.deepEqual((await posts(page, "roundDone")).map(d => [d.n, d.settled, d.answered]), [[1, 2, 0], [1, 0, 1]],
    "the snoozed first pass, then the restored answer (settled counted once)");
});

test("Desk round: a decision restored after a round with a slow send logged counts its own time, not a negative one", async page => {
  await page.evaluate(ps => {
    localStorage.clear(); window.__ack = false;
    window.mc.update({ts: 1250, scanned: 1250, pucks: []});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: ps});
    window.mc.round({settled: 0, slot: "restore"});
  }, [fping("a", 1), fping("b", 2)]);
  await page.waitForSelector("#dq[data-mode='round']");
  await page.keyboard.press("z");  // a: snoozed
  await page.keyboard.press("Enter");  // b: sending, so the round's time stops
  await page.waitForTimeout(300);
  await page.evaluate(() => window.mc.answerState({id: "b", ws: [], q: "", text: "Go b", state: "sent"}));
  assert.equal((await posts(page, "roundDone")).length, 1, "the round logged once b landed");
  await page.waitForTimeout(300);
  await page.click("#dq .dqfl .lnk[title='Show snoozed items again']");
  await page.waitForTimeout(400);  // deciding a
  await page.keyboard.press("Enter");
  await page.evaluate(() => window.mc.answerState({id: "a", ws: [], q: "", text: "Go a", state: "sent"}));
  const done = await posts(page, "roundDone");
  assert.equal(done.length, 2);
  assert.ok(done[1].secs >= 0.3 && done[1].answered === 1, "the new interval's own time: " + done[1].secs);
});

test("Desk round at 480 px: the selected question shows in full, so two that differ only at the end stay apart, in both appearances", async page => {
  for (const scheme of ["light", "dark"]) {
    await page.emulateMedia({colorScheme: scheme});
    await page.setViewportSize({width: 480, height: 800});
    await page.evaluate(slot => {
      window.mc.update({ts: 1300, scanned: 1300, pucks: []});
      window.mc.decisions({busy: false, claude: true, approvals: [], pings: ["staging", "production"].map((env, i) => (
        {id: env, text: `Deploy the billing and invoicing update with the new regional tax tables to ${env}?`, options: ["Schedule the deployment", "Hold"], ts: i + 1, ws: [], ping: true, delivery: "desk", kind: "goal"}))});
      window.mc.round({settled: 0, slot});
    }, "2026-12-15 12:30 " + scheme);
    await page.waitForSelector("#dq[data-mode='round']");
    for (const env of ["staging", "production"]) {
      assert.equal((await sel(page)).key, "q:" + env);
      const t = await page.$eval("#dq .dqsel .dqt", e => ({text: e.textContent, sw: e.scrollWidth, cw: e.clientWidth, sh: e.scrollHeight, ch: e.clientHeight,
        r: e.getBoundingClientRect().right, list: e.closest(".dqlist").getBoundingClientRect().right, lines: e.getBoundingClientRect().height / parseFloat(getComputedStyle(e).lineHeight)}));
      assert.equal(t.text, `Deploy the billing and invoicing update with the new regional tax tables to ${env}?`);
      assert.ok(t.lines >= 1.9, `${scheme}: too long for one line at 480 px, it wraps (${t.lines})`);
      assert.ok(t.sw <= t.cw + 1 && t.sh <= t.ch + 1 && t.r <= t.list + 0.5, `${scheme}: the selected ${env} question isn't clipped (${JSON.stringify(t)})`);
      assert.equal(await page.$("#dq .dqsel .dqdraft"), null, "no chip crowding it");
      assert.equal(await page.textContent("#dq .dqsel .btn[data-draft='true'] .dql"), "Schedule the deployment");
      if (env === "staging") {
        assert.equal(await page.getAttribute("#dq .dqrow[data-key='q:production'] .dqt", "title"), "Deploy the billing and invoicing update with the new regional tax tables to production?", "an unselected one has its full text as a tooltip");
        await page.keyboard.press("j");
      }
    }
    await page.keyboard.press("Escape");
  }
});

test("Desk round: a drafted tenth choice gets its own button, which sends it", async page => {
  const opts = Array.from({length: 10}, (_, i) => "Option " + (i + 1));
  await page.evaluate(o => {
    window.mc.update({ts: 1400, scanned: 1400, pucks: []});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: [{id: "ten", text: "Which one?", options: o, ts: 1, ws: [], ping: true, delivery: "desk", kind: "goal", suggest: {choice: "Option 10"}}]});
    window.mc.round({settled: 0, slot: "s10"});
  }, opts);
  await page.waitForSelector("#dq[data-mode='round']");
  const btns = await page.$$eval("#dq .dqsel .dqa .btn", es => es.map(b => [b.dataset.i, b.dataset.draft || "", [...b.querySelectorAll(".dqk")].map(k => k.textContent).join("")]));
  assert.equal(btns.length, 10);
  assert.deepEqual(btns[9], ["9", "true", "↵"], "the tenth: drafted, ↵ only (no number key)");
  await page.click("#dq .dqsel .dqa .btn[data-i='9']");
  assert.deepEqual((await posts(page, "answerPing")).map(m => m.text), ["Option 10"]);
});

test("Desk round at 480 px: a dense header keeps each count whole", async page => {
  const ps = Array.from({length: 43}, (_, i) => ({id: "d" + i, text: `Dense ${i}?`, options: ["Yes", "No"], ts: i + 1, ws: [], ping: true, delivery: "desk", kind: "goal"}));
  await page.setViewportSize({width: 480, height: 800});
  await page.evaluate(ps => {
    window.mc.update({ts: 1500, scanned: 1500, pucks: []});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: ps});
    window.mc.round({settled: 12, slot: "dense"});
  }, ps);
  await page.waitForSelector("#dq[data-mode='round']");
  assert.equal(await page.textContent("#dq .dqhd .dqm"), "10 decisions · 12 settled without you · 33 roll over");
  const parts = await page.$$eval("#dq .dqhd .dqmp", es => es.map(e => {
    const r = e.getBoundingClientRect(), p = e.closest(".dqp").getBoundingClientRect();
    return {t: e.textContent, ok: e.getClientRects().length === 1 && e.scrollWidth <= e.clientWidth + 1 && r.right <= p.right + 0.5 && r.left >= p.left - 0.5};
  }));
  assert.deepEqual(parts, ["10 decisions", "12 settled without you", "33 roll over"].map(t => ({t, ok: true})));
});

test("Desk round: a confirmed merge as the last decision is logged as answered (its act() renders before the round settles)", async page => {
  await page.evaluate(() => {
    window.mc.update({ts: 1600, scanned: 1600, pucks: [{name: "m-ws", path: "/w/m-ws", project: "acme/widgets", goal: "Land", state: "raised", why: "", progress: 0, steps: [], step_index: 0,
      step: "merge", owner: "me", hidden: false, action: "", changed: null, agent: {state: "idle", type: "claude", last: "", since: 1, task: "", tool: "", input: ""},
      mr: {iid: 3, ref: "!3", state: "opened", title: "Ship 3", target_branch: "main", updated_ts: 1}, moves: [{kind: "merge", how: "Squash", target: "main"}], branch: "b", puck: null, sig: "m", built: true}]});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: []});
    window.mc.round({settled: 0, slot: "merge-only"});
  });
  await page.waitForSelector("#dq[data-mode='round']");
  await page.keyboard.press("Enter");
  await page.keyboard.press("Enter");
  assert.equal((await posts(page, "merge")).length, 1);
  assert.deepEqual((await posts(page, "roundDone")).map(d => [d.n, d.answered]), [[1, 1]]);
});

test("Desk round: a decision that comes back after the round logged (snooze expiry, a new drift) opens a new interval, and n covers what it showed", async page => {
  const drift = sha => ({name: "d-ws", path: "/w/d-ws", project: "acme/widgets", goal: "Steward", state: "quiet", why: "", progress: 0, steps: [], step_index: 0, step: "goal", owner: "me",
    hidden: false, action: "", changed: null, agent: {state: "idle", type: "claude", last: "", since: 1, task: "", tool: "", input: ""}, mr: {iid: 4, ref: "!4", state: "opened", title: "Ship 4", target_branch: "main"},
    steward: true, steward_drift: {kind: "head_changed", sha, target: "main", ts: 1}, branch: "b", puck: null, sig: "d" + sha, built: true});
  await page.evaluate(d => {
    localStorage.clear();
    window.mc.update({ts: 1700, scanned: 1700, pucks: [d]});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: [{id: "p", text: "Keep it?", options: ["Keep", "Drop"], ts: 2, ws: [], ping: true, delivery: "desk", kind: "goal"}]});
    window.mc.round({settled: 1, slot: "back"});
  }, drift("aaaaaaaa"));
  await page.waitForSelector("#dq[data-mode='round']");
  assert.equal((await sel(page)).key, "d:d-ws");
  await page.keyboard.press("Enter");  // confirm and keep watching
  await page.keyboard.press("z");  // snooze the ping: the round is empty and logs
  assert.deepEqual((await posts(page, "roundDone")).map(d => [d.n, d.settled, d.answered]), [[2, 1, 1]]);
  await page.evaluate(d => {  // the snooze expires on its own: rendered alone first
    const m = JSON.parse(localStorage.getItem("dqSnooze") || "{}"); for (const k in m) m[k] = 1; localStorage.setItem("dqSnooze", JSON.stringify(m));
    window.mc.update({ts: 1701, scanned: 1701, pucks: [{...d, steward_drift: null}]});
  }, drift("aaaaaaaa"));
  assert.deepEqual((await rows(page)).map(r => r.key), ["q:p"]);
  await page.evaluate(d => window.mc.update({ts: 1702, scanned: 1702, pucks: [d]}), drift("bbbbbbbb"));  // then a new drift for the same workspace
  assert.deepEqual((await rows(page)).map(r => r.key).sort(), ["d:d-ws", "q:p"]);
  await page.click("#dq .dqrow[data-key='d:d-ws']");
  await page.keyboard.press("Enter");  // confirm drift b
  await page.evaluate(d => window.mc.update({ts: 1703, scanned: 1703, pucks: [d]}), drift("cccccccc"));  // its head changes again
  await page.click("#dq .dqrow[data-key='d:d-ws']");
  await page.keyboard.press("Enter");  // confirm drift c
  await page.keyboard.press("Enter");  // the ping
  assert.deepEqual((await posts(page, "roundDone")).map(d => [d.n, d.settled, d.answered]), [[2, 1, 1], [3, 0, 3]],
    "three answers counted, never more answered than shown; settled once");
});

test("Desk round: a typed reply as the last decision is logged as answered, even with its agent's answer sheet open beneath (act() renders first)", async page => {
  await page.evaluate(() => {
    window.mc.update({ts: 1800, scanned: 1800, pucks: [{name: "ag", path: "/w/ag", project: "acme/widgets", goal: "Go", state: "needs", why: "", progress: 0, steps: [], step_index: 0,
      step: "freeform", owner: "me", hidden: false, action: "", changed: null, agent: {state: "waiting", type: "claude", last: "Which name?", since: 1700000005000, task: "", tool: "", input: ""},
      mr: null, branch: "b", puck: null, sig: "ag", built: true}]});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: []});
    ui.answering = "ag";  // the answer sheet open under the round, as from the agent's card
    window.mc.round({settled: 0, slot: "reply-only"});
  });
  await page.waitForSelector("#dq[data-mode='round']");
  assert.equal((await sel(page)).key, "w:ag");
  await page.keyboard.press("r");
  await page.keyboard.type("Aurora");
  await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "answer")).map(m => [m.name, m.text]), [["ag", "Aurora"]]);
  assert.deepEqual((await posts(page, "roundDone")).map(d => [d.n, d.answered]), [[1, 1]]);
});

test("Desk round: a failed second drift answer un-counts only itself; a reply refused while the last is sending isn't counted and stays; n counts a re-changed drift even when another item is snoozed", async page => {
  const drift = sha => ({name: "d2", path: "/w/d2", project: "acme/widgets", goal: "Steward", state: "quiet", why: "", progress: 0, steps: [], step_index: 0, step: "goal", owner: "me",
    hidden: false, action: "", changed: null, agent: {state: "idle", type: "claude", last: "", since: 1, task: "", tool: "", input: ""}, mr: {iid: 6, ref: "!6", state: "opened", title: "Ship 6", target_branch: "main"},
    steward: true, steward_drift: {kind: "head_changed", sha, target: "main", ts: 1}, branch: "b", puck: null, sig: "d" + sha, built: true});
  const agent = last => ({name: "ag2", path: "/w/ag2", project: "acme/widgets", goal: "Go", state: "needs", why: "", progress: 0, steps: [], step_index: 0, step: "freeform", owner: "me",
    hidden: false, action: "", changed: null, agent: {state: "waiting", type: "claude", last, since: 1700000005000, task: "", tool: "", input: ""}, mr: null, branch: "b2", puck: null, sig: "ag" + last, built: true});
  await page.evaluate(([d, a]) => {
    localStorage.clear();
    window.mc.update({ts: 1900, scanned: 1900, pucks: [d, a]});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: [{id: "pp", text: "Keep it?", options: ["Keep", "Drop"], ts: 2, ws: [], ping: true, delivery: "desk", kind: "goal"}]});
    window.mc.round({settled: 0, slot: "fail-second"});
  }, [drift("aaaaaaaa"), agent("Which name?")]);
  await page.waitForSelector("#dq[data-mode='round']");
  await page.click("#dq .dqrow[data-key='d:d2']");
  await page.keyboard.press("Enter");  // confirm drift a: it goes through
  await page.evaluate(([d, a]) => window.mc.update({ts: 1901, scanned: 1901, pucks: [d, a]}), [drift("bbbbbbbb"), agent("Which name?")]);
  await page.click("#dq .dqrow[data-key='d:d2']");
  await page.keyboard.press("Enter");  // confirm drift b ...
  await page.evaluate(() => window.mc.steward({name: "d2", error: "host unreachable"}));  // ... which fails
  // the agent: reply A, its prompt changes before A lands, reply B is refused (A still sending)
  await page.click("#dq .dqrow[data-key='w:ag2']");
  await page.keyboard.press("r"); await page.keyboard.type("Alpha"); await page.keyboard.press("Enter");
  await page.evaluate(([d, a]) => window.mc.update({ts: 1902, scanned: 1902, pucks: [d, a]}), [drift("bbbbbbbb"), agent("And the version?")]);
  if (await page.$("#dq .dqrow[data-key='w:ag2']")) {
    await page.click("#dq .dqrow[data-key='w:ag2']");
    await page.keyboard.press("r"); await page.keyboard.type("Beta"); await page.keyboard.press("Enter");
    assert.ok(await page.$("#dq .dqrow[data-key='w:ag2']"), "the refused reply leaves the agent in the round");
  }
  assert.deepEqual((await posts(page, "answer")).map(m => m.text), ["Alpha"]);
  await page.click("#dq .dqrow[data-key='q:pp']");
  await page.keyboard.press("z");  // snooze the ping
  await page.keyboard.press("Escape");
  const done = (await posts(page, "roundDone")).map(d => [d.n, d.answered]);
  assert.deepEqual(done, [[3, 2]], "drift a and the agent answered (not the failed b, not the refused Beta)");
});

test("Desk round: a drift answered, changed and answered again counts as two decisions in n, with the other item snoozed", async page => {
  const drift = sha => ({name: "d3", path: "/w/d3", project: "acme/widgets", goal: "Steward", state: "quiet", why: "", progress: 0, steps: [], step_index: 0, step: "goal", owner: "me",
    hidden: false, action: "", changed: null, agent: {state: "idle", type: "claude", last: "", since: 1, task: "", tool: "", input: ""}, mr: {iid: 7, ref: "!7", state: "opened", title: "Ship 7", target_branch: "main"},
    steward: true, steward_drift: {kind: "head_changed", sha, target: "main", ts: 1}, branch: "b", puck: null, sig: "d" + sha, built: true});
  await page.evaluate(d => {
    localStorage.clear();
    window.mc.update({ts: 2000, scanned: 2000, pucks: [d]});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: [{id: "p3", text: "Keep it?", options: ["Keep", "Drop"], ts: 2, ws: [], ping: true, delivery: "desk", kind: "goal"}]});
    window.mc.round({settled: 0, slot: "twice"});
  }, drift("aaaaaaaa"));
  await page.waitForSelector("#dq[data-mode='round']");
  await page.click("#dq .dqrow[data-key='d:d3']");
  await page.keyboard.press("Enter");
  await page.evaluate(d => window.mc.update({ts: 2001, scanned: 2001, pucks: [d]}), drift("bbbbbbbb"));
  await page.click("#dq .dqrow[data-key='d:d3']");
  await page.keyboard.press("Enter");
  await page.keyboard.press("z");  // the ping: the round empties and logs
  assert.deepEqual((await posts(page, "roundDone")).map(d => [d.n, d.answered]), [[3, 2]], "drift a, drift b and the ping were shown; two answered");
});

// verify send-back: a reply whose delivery failed (decisions.py answer, exit 255) disappeared from the queue and counted as answered
const fping = (id, ts, ws = []) => ({id, text: `${id}: go ahead?`, options: ["Go " + id, "Wait"], ts, ws, ping: true, delivery: "desk", kind: "goal"});
const fpuck = name => ({name, path: "/w/" + name, project: "acme/widgets", goal: "Go", state: "working", why: "", progress: 0, steps: [], step_index: 0, step: "freeform", owner: "me",
  hidden: false, action: "", changed: null, agent: {state: "idle", type: "claude", last: "", since: 1, task: "", tool: "", input: ""}, mr: null, branch: "b-" + name, puck: null, sig: name, built: true});
const rounds = async page => (await posts(page, "roundDone")).map(d => [d.slot, d.n, d.answered]);

test("Desk round: a failed send (first of three, on a workspace) comes back to retry, counts as no answer, and stays in the next round; a retry counts once", async page => {
  await page.evaluate(([pk, ps]) => {
    localStorage.clear(); window.__ack = false;
    window.mc.update({ts: 2100, scanned: 2100, pucks: [pk]});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: ps});
    window.mc.round({settled: 0, slot: "fail-first"});
  }, [fpuck("alpha-ws"), [fping("alpha", 1, ["alpha-ws"]), fping("beta", 2), fping("control", 3)]]);
  await page.waitForSelector("#dq[data-mode='round']");
  assert.equal((await sel(page)).key, "q:alpha");
  await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "answerPing")).map(m => [m.id, m.text]), [["alpha", "Go alpha"]]);
  assert.deepEqual((await rows(page)).map(r => r.key), ["q:beta", "q:control", "q:alpha"], "on its way: last, saying so, until it lands");
  assert.equal(await page.getAttribute("#dq .dqrow[data-key='q:alpha']", "aria-busy"), "true");
  await page.evaluate(() => { window.mc.answerState({id: "alpha", ws: ["alpha-ws"], q: "alpha: go ahead?", text: "Go alpha", state: "sending"});
    window.mc.answerState({id: "alpha", ws: ["alpha-ws"], q: "alpha: go ahead?", text: "Go alpha", state: "failed", why: "host didn't answer (exit 255)"}) });
  assert.deepEqual((await rows(page)).map(r => r.key).sort(), ["q:alpha", "q:beta", "q:control"], "failed: back in the round, to retry");
  await page.keyboard.press("Escape");
  assert.deepEqual(await rounds(page), [["fail-first", 3, 0]], "three shown, none answered");
  await open(page);
  assert.deepEqual((await rows(page)).map(r => r.key).sort(), ["q:alpha", "q:beta", "q:control"], "reopened: all three still wait");
  await page.keyboard.press("Escape");
  await page.evaluate(() => { window.__ack = true; window.mc.round({settled: 0, slot: "next"}) });
  await page.waitForSelector("#dq[data-mode='round']");
  assert.deepEqual((await rows(page)).map(r => r.key), ["q:alpha", "q:beta", "q:control"], "the next round has it, oldest first");
  for (let i = 0; i < 3; i++) await page.keyboard.press("Enter");  // delivered this time
  assert.deepEqual(await rounds(page), [["fail-first", 3, 0], ["next", 3, 3]]);
});

test("a typed reply that doesn't go is back in its box, with why", async page => {
  await open(page);
  const put = async (key, text) => { await page.evaluate(k => { ui.dq.sel = k; syncQueue() }, key); await page.click("#dq-reply"); await page.keyboard.type(text); await page.keyboard.press("Enter") };
  await page.evaluate(() => { window.__ack = false });
  await put("q:p-q", "Hold until the tests pass");
  await page.evaluate(() => window.mc.answerState({id: "p-q", ws: [], q: "", text: "Hold until the tests pass", state: "failed", why: "host unreachable"}));
  await page.evaluate(() => { ui.dq.sel = "q:p-q"; syncQueue() });
  assert.equal(await page.inputValue("#dq-reply"), "Hold until the tests pass");
  assert.match(await page.textContent("#dq-active"), /Your reply didn't send: host unreachable/);
  await put("w:ask-ws", "Postgres, on the shared box");
  await page.evaluate(() => window.mc.answered({name: "ask-ws", error: "no agent there"}));
  await page.evaluate(() => { ui.dq.sel = "w:ask-ws"; syncQueue() });
  assert.equal(await page.inputValue("#dq-reply"), "Postgres, on the shared box");
  assert.match(await page.textContent("#dq-active"), /didn't send: no agent there/);
  await page.keyboard.press("Escape");
});
test("Desk round: a failed final send isn't logged as complete; Escape while it's sending logs once it lands, with no answer when it failed", async page => {
  await page.evaluate(ps => {
    localStorage.clear(); window.__ack = false;
    window.mc.update({ts: 2200, scanned: 2200, pucks: []});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: ps});
    window.mc.round({settled: 0, slot: "solo"});
  }, [fping("solo", 1)]);
  await page.waitForSelector("#dq[data-mode='round']");
  await page.keyboard.press("Enter");
  assert.deepEqual(await rounds(page), [], "still sending: the round waits to log");
  const fail = () => page.evaluate(() => window.mc.answerState({id: "solo", ws: [], q: "solo: go ahead?", text: "Go solo", state: "failed", why: "exit 255"}));
  // as the app can order it: a tick while it sends drops it from the list, the failure's word comes, then the list has it again
  await page.evaluate(() => window.mc.decisions({busy: false, claude: true, approvals: [], pings: []}));
  await fail();
  assert.deepEqual(await rounds(page), [], "failed, not listed again yet: not logged as complete");
  await page.evaluate(ps => window.mc.decisions({busy: false, claude: true, approvals: [], pings: ps}), [fping("solo", 1)]);
  assert.deepEqual((await rows(page)).map(r => r.key), ["q:solo"], "back, not Round complete");
  assert.deepEqual(await rounds(page), []);
  await page.keyboard.press("Escape");
  assert.deepEqual(await rounds(page), [["solo", 1, 0]]);
  await open(page);
  assert.deepEqual((await rows(page)).map(r => r.key), ["q:solo"], "the ordinary queue has it, not Inbox zero");
  await page.keyboard.press("Escape");
  // Escape during delivery: nothing logged until Core.answer's word, then no answer for a failure...
  await page.evaluate(() => window.mc.round({settled: 0, slot: "esc-fail"}));
  await page.waitForSelector("#dq[data-mode='round']");
  await page.keyboard.press("Enter"); await page.keyboard.press("Escape");
  assert.deepEqual((await rounds(page)).length, 1, "closed while sending: not logged yet");
  await fail();
  assert.deepEqual(await rounds(page), [["solo", 1, 0], ["esc-fail", 1, 0]], "listed throughout: logged at the word");
  await open(page);
  assert.deepEqual((await rows(page)).map(r => r.key), ["q:solo"]);
  await page.keyboard.press("Escape");
  // ...and one answer, once, for a send that lands
  await page.evaluate(() => window.mc.round({settled: 0, slot: "esc-ok"}));
  await page.waitForSelector("#dq[data-mode='round']");
  await page.keyboard.press("Enter"); await page.keyboard.press("Escape");
  await page.evaluate(() => window.mc.answerState({id: "solo", ws: [], q: "solo: go ahead?", text: "Go solo", state: "sent"}));
  await page.evaluate(() => window.mc.answerState({id: "solo", ws: [], q: "solo: go ahead?", text: "Go solo", state: "done"}));
  assert.deepEqual(await rounds(page), [["solo", 1, 0], ["esc-fail", 1, 0], ["esc-ok", 1, 1]]);
});

test("Desk round: Start next works while the last answer of the batch is still sending, and the slot's settled count goes with both logs", async page => {
  await page.evaluate(ps => {
    localStorage.clear(); window.__ack = false;
    window.mc.update({ts: 2300, scanned: 2300, pucks: []});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: ps});
    window.mc.round({settled: 4, slot: "batch", limit: 1});
  }, [fping("one", 1), fping("two", 2)]);
  await page.waitForSelector("#dq[data-mode='round']");
  await page.keyboard.press("Enter");  // "one": sending, the batch is empty
  assert.deepEqual(await rounds(page), []);
  await page.click("#dq button:has-text('Start next 1')");
  assert.deepEqual((await rows(page)).map(r => r.key), ["q:two"], "the next batch opened");
  await page.keyboard.press("Escape");  // closed with nothing answered: logged at once, with the slot's settled
  await page.evaluate(() => window.mc.answerState({id: "one", ws: [], q: "", text: "Go one", state: "sent"}));
  const done = (await posts(page, "roundDone")).map(d => [d.slot, d.n, d.settled, d.answered]);
  assert.deepEqual(done, [["batch", 1, 4, 0], ["batch", 1, 0, 1]], "the first log carries the slot's 4 settled (Core.recordRound counts only that one), the held one its answer");
});

test("Desk round: the last answer still sending keeps its row (not Round complete); it completes when it lands, a failure comes back, a retry counts once", async page => {
  await page.evaluate(ps => {
    localStorage.clear(); window.__ack = false;
    window.mc.update({ts: 2400, scanned: 2400, pucks: []});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: ps});
    window.mc.round({settled: 0, slot: "pending"});
  }, [fping("first", 1), fping("last", 2)]);
  await page.waitForSelector("#dq[data-mode='round']");
  await page.keyboard.press("Enter");
  await page.evaluate(() => window.mc.answerState({id: "first", ws: [], q: "", text: "Go first", state: "sent"}));
  await page.keyboard.press("Enter");  // the last one: on its way
  await page.evaluate(() => window.mc.decisions({busy: false, claude: true, approvals: [], pings: []}));  // the app's list drops it while it sends
  assert.equal(await page.$("#dq .dqzero"), null, "not Round complete while it sends");
  assert.deepEqual((await rows(page)).map(r => r.key), ["q:last"]);
  assert.match(await page.textContent("#dq .dqrow[data-key='q:last']"), /Sending “Go last”…/);
  assert.match(await page.textContent("#dq .dqhd .dqm"), /1 sending/);
  assert.doesNotMatch(await page.textContent("#dq .dqft"), /Basement/, "no workspace: no Basement hint");
  assert.doesNotMatch(await page.textContent("#dq .dqhd .dqm"), /answered/, "no answered count before it lands");
  await page.keyboard.press("z"); await page.keyboard.press("s");  // nothing to put off: it stays, not snoozed
  assert.deepEqual((await rows(page)).map(r => r.key), ["q:last"]);
  assert.equal(await page.evaluate(() => localStorage.getItem("dqSnooze")), null);
  assert.deepEqual(await rounds(page), []);
  await page.waitForTimeout(1500);  // the send hangs a while: not time spent deciding
  await page.evaluate(() => window.mc.answerState({id: "last", ws: [], q: "", text: "Go last", state: "failed", why: "exit 255"}));
  await page.evaluate(ps => window.mc.decisions({busy: false, claude: true, approvals: [], pings: ps}), [fping("last", 2)]);
  assert.deepEqual((await rows(page)).map(r => r.key), ["q:last"], "failed: back to retry");
  assert.equal(await page.getAttribute("#dq .dqrow[data-key='q:last']", "aria-busy"), null);
  await page.keyboard.press("Enter");  // the retry
  await page.evaluate(() => window.mc.decisions({busy: false, claude: true, approvals: [], pings: []}));
  assert.deepEqual((await rows(page)).map(r => r.key), ["q:last"], "sending again");
  await page.evaluate(() => window.mc.answerState({id: "last", ws: [], q: "", text: "Go last", state: "sent"}));
  assert.match(await page.textContent("#dq .dqzero"), /Round complete/);
  assert.match(await page.textContent("#dq .dqhd .dqm"), /2 answered/, "the retry counts once");
  assert.deepEqual(await rounds(page), [["pending", 2, 2]]);
  assert.ok((await posts(page, "roundDone"))[0].secs < 1.2, "the failed send's wait isn't counted in secs");
});

test("Desk round: a sending row sits in its own last group, so the list reads in j/k order; the round's time stops when only sends are left", async page => {
  await page.evaluate(ps => {
    localStorage.clear(); window.__ack = false;
    window.mc.update({ts: 2450, scanned: 2450, pucks: []});
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: ps});
    window.mc.round({settled: 0, slot: "order"});
  }, [{...fping("held", 1), kind: "merge-held"}, fping("goal", 2)]);
  await page.waitForSelector("#dq[data-mode='round']");
  assert.equal((await sel(page)).key, "q:held");
  await page.keyboard.press("Enter");  // the merge-blocking one: on its way
  assert.deepEqual((await rows(page)).map(r => [r.tier, r.key]), [["other", "q:goal"], ["sending", "q:held"]]);
  assert.equal((await sel(page)).key, "q:goal");
  await page.keyboard.press("j");
  assert.equal((await sel(page)).key, "q:held", "down reaches the row drawn below");
  await page.keyboard.press("k");
  assert.equal((await sel(page)).key, "q:goal");
  await page.keyboard.press("Enter");
  const stopped = await page.evaluate(() => ui.dq.round.endedAt);
  assert.ok(stopped > 0, "only sends left: the round's time stops");
  await page.waitForTimeout(300);
  await page.evaluate(() => { for (const id of ["held", "goal"]) window.mc.answerState({id, ws: [], q: "", text: "x", state: "sent"}) });
  const [d] = await posts(page, "roundDone");
  assert.ok(d && d.answered === 2 && d.secs * 1000 <= stopped - (await page.evaluate(() => ui.dq.round.startedAt)) + 100, "secs ends at the last decision, not at delivery");
});

test("Desk round: a question that takes the place of a raised MR's sign-off keeps its merge rank; an unrelated goal workspace's stays behind", async page => {
  const mk = (name, extra = {}) => ({name, path: "/w/" + name, project: "acme/widgets", goal: "Goal", state: "raised", why: "", progress: 0, steps: [], step_index: 0,
    step: "design_review", owner: "me", hidden: false, action: "", changed: null, agent: {state: "idle", type: "claude", last: "", since: 1, task: "", tool: "", input: ""},
    mr: null, branch: "b", puck: null, sig: name, built: true, ...extra});
  const olds = Array.from({length: 9}, (_, i) => ({id: "old-" + i, text: `Choose color ${i + 1}?`, options: ["Yes", "No"], ts: i + 1, ws: [], ping: true, delivery: "desk", kind: "goal"}));
  const linked = {id: "linked", text: "Does the new theme pass its design review?", options: ["Pass", "Fail"], ts: 500, ws: ["sync-worker"], ping: true, delivery: "desk", kind: "goal"};
  const unrelated = {id: "loose", text: "Which goal next?", options: ["A", "B"], ts: 400, ws: ["goal-only"], ping: true, delivery: "desk", kind: "goal"};
  await page.evaluate(([pk, ps, asked]) => {
    localStorage.clear();
    window.mc.update({ts: 2500, scanned: 2500, pucks: pk});
    window.mc.bell(asked.length, false, asked);  // the bell lifts both workspaces to "needs": their raised rows give way to the questions
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: ps});
    window.mc.round({settled: 0, slot: "rank"});
  }, [[mk("sync-worker", {mr: {iid: 91, ref: "!91", state: "opened", title: "Sync worker batching", target_branch: "main", updated_ts: 600}}), mk("goal-only", {step: "goal"})],
      [...olds, unrelated, linked], [linked, unrelated]]);
  await page.waitForSelector("#dq[data-mode='round']");
  const r = await rows(page);
  assert.equal(r.length, 10);
  assert.deepEqual(r[0], {key: "q:linked", tier: "merge", sel: true}, "the sign-off's question ranks first, in the first ten");
  assert.equal(r.find(x => x.key === "m:sync-worker"), undefined, "its raised row gave way to the question");
  assert.equal(r.find(x => x.key === "q:loose"), undefined, "the unrelated goal question ranks behind the older ones and rolls over");
  assert.match(await page.textContent("#dq .dqroll"), /1 more item rolls over/);
  // a question naming a goal-only workspace first and the raised MR second still waits on that merge
  await page.keyboard.press("Escape");
  await page.evaluate(([ps, asked]) => { window.mc.bell(asked.length, false, asked); window.mc.decisions({busy: false, claude: true, approvals: [], pings: ps}); window.mc.round({settled: 0, slot: "rank2"}) },
    [[...olds, {...linked, id: "both", ws: ["goal-only", "sync-worker"]}], [{...linked, id: "both", ws: ["goal-only", "sync-worker"]}]]);
  await page.waitForSelector("#dq[data-mode='round']");
  assert.deepEqual((await rows(page))[0], {key: "q:both", tier: "merge", sel: true}, "its costliest workspace decides");
});

test("Desk round footer: Return's action is shown only where it does something; an armed pick says confirm and cancel", async page => {
  await page.evaluate(() => {
    localStorage.clear();
    window.mc.decisions({busy: false, claude: false, pings: [], approvals: [{id: "aaaaaaaa-2222-3333-4444-555555555555", ts: 1, calls: [{tool: "Bash", what: "make deploy"}]}]});
    window.mc.round({settled: 0, slot: "foot"});
  });
  await page.waitForSelector("#dq[data-mode='round']");
  await page.click("#dq .dqrow[data-key^='a:']");
  assert.equal((await sel(page)).key.slice(0, 2), "a:", "the approval that needs a provider switch is selected");
  assert.doesNotMatch(await page.textContent("#dq .dqft"), /accept draft/, "no draft: no Return hint");
  await page.click("#dq .dqrow[data-key='m:land-ws']");
  assert.match(await page.textContent("#dq .dqft"), /↵ accept draft/, "the merge has a draft");
  await page.keyboard.press("Enter");  // arms it
  assert.match(await page.textContent("#dq .dqft"), /↵ confirm Merge/);
  assert.match(await page.textContent("#dq .dqft"), /Esc cancel/);
  assert.doesNotMatch(await page.textContent("#dq .dqft"), /accept draft|Esc close/);
  await page.keyboard.press("Escape");  // disarms, stays open
  assert.ok(await page.$("#dq"));
  assert.match(await page.textContent("#dq .dqft"), /↵ accept draft/);
  assert.match(await page.textContent("#dq .dqft"), /Esc close/);
});

test("Issue #664: Decision Queue and bell count scope pings and board items to the window's project selector; project-less pings show everywhere", async page => {
  const mk = (name, repo, extra = {}) => ({name, path: `/wt/${repo}/${name}`, repo, project: `acme/${repo}`, goal: "Goal",
    state: "working", why: "", progress: 0, steps: [], step_index: 0, step: "ci", owner: "agent", hidden: false, action: "",
    changed: null, agent: {state: "idle", type: "claude", last: "", since: 1, task: "", tool: "", input: ""}, mr: null,
    branch: name, puck: null, sig: name, built: true, ...extra});
  const pucks = [
    mk("fix-auth", "auth", {state: "needs", agent: {state: "waiting", type: "claude", last: "Run auth tests?", since: 100, task: "", tool: "", input: ""}}),
    mk("add-metrics", "metrics", {state: "working"}),
    mk("ready-metrics", "metrics", {state: "raised", moves: [{kind: "merge", target: "main"}]}),
    mk("fix-billing", "billing", {state: "needs", agent: {state: "waiting", type: "claude", last: "Check invoice?", since: 100, task: "", tool: "", input: ""}}),
  ];
  const pings = [
    {id: "p-auth", text: "Auth ping: ship fix-auth?", options: ["Yes", "No"], ts: 10, ws: ["fix-auth"], ping: true, delivery: "banner"},
    {id: "p-metrics", text: "Metrics ping: deploy add-metrics?", options: ["Yes", "No"], ts: 20, ws: ["add-metrics"], ping: true, delivery: "banner"},
    {id: "p-billing", text: "Billing ping: refund fix-billing?", options: ["Yes", "No"], ts: 30, ws: ["fix-billing"], ping: true, delivery: "banner"},
    {id: "p-global", text: "Forge outage: retry?", options: ["Retry", "Wait"], ts: 40, ws: [], ping: true, delivery: "banner"},
  ];
  await page.evaluate(([pk, ps]) => {
    localStorage.clear();
    window.mc.update({ts: 3000, scanned: 3000, pucks: pk});
    window.mc.bell(ps.length, false, ps.filter(p => p.ws.length));
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: ps});
  }, [pucks, pings]);

  // All projects (paths == null): every ping + board item is counted (unchanged)
  assert.equal(await page.evaluate(() => dqCount()), 7);  // 4 pings + 2 waiting agents + 1 raised MR

  // Window 1 scoped to Auth: only Auth ping, project-less ping, and Auth waiting agent
  await page.evaluate(() => window.mc.paths(["/wt/auth/fix-auth"], ["auth"]));
  assert.equal(await page.evaluate(() => dqCount()), 3);
  await open(page);
  assert.deepEqual((await rows(page)).map(r => r.key), ["q:p-auth", "q:p-global", "w:fix-auth"]);
  await page.keyboard.press("Escape");

  // Window 2 scoped to Metrics: only Metrics ping, project-less ping, and Metrics raised MR
  await page.evaluate(() => window.mc.paths(["/wt/metrics/add-metrics", "/wt/metrics/ready-metrics"], ["metrics"]));
  assert.equal(await page.evaluate(() => dqCount()), 3);
  // Clicking a Metrics banner opens the queue directly on q:p-metrics
  await page.evaluate(() => window.mc.queue(true, "q:p-metrics"));
  await page.waitForSelector("#dq");
  assert.deepEqual((await rows(page)).map(r => r.key), ["q:p-metrics", "q:p-global", "m:ready-metrics"]);
  assert.equal((await sel(page)).key, "q:p-metrics", "banner click opens Decision Queue focused on its ping");
  await page.keyboard.press("Escape");

  // Back to All projects (null): every item returns
  await page.evaluate(() => window.mc.paths(null, null));
  assert.equal(await page.evaluate(() => dqCount()), 7);
});

test("Deadline default notice: shows countdown in queue and at 480 px, and a user override wins", async page => {
  const futureAt = Math.floor(Date.now() / 1000) + 5400;  // 1h 30m ahead
  const dueAt = Math.floor(Date.now() / 1000) - 5;        // already due
  for (const scheme of ["light", "dark"]) {
    await page.emulateMedia({colorScheme: scheme});
    await page.setViewportSize({width: 480, height: 800});
    await page.evaluate(([futureAt, dueAt]) => {
      localStorage.clear();
      window.mc.update({ts: 1600, scanned: 1600, pucks: []});
      window.mc.decisions({busy: false, claude: true, approvals: [], pings: [
        {id: "dl-1", text: "ws-1: PR #7 is ready. Mark ready or keep draft?", options: ["mark ready", "keep draft"], ts: 1, ws: ["ws-1"], ping: true,
          delivery: "desk", kind: "keep-draft", deadline: {at: futureAt, label: "16:00", choice: "mark ready"}},
        {id: "dl-2", text: "ws-2: Milestone for PR #8?", options: ["use latest release", "choose another"], ts: 2, ws: ["ws-2"], ping: true,
          delivery: "desk", kind: "milestone", deadline: {at: dueAt, label: "12:30", choice: "use latest release"}},
      ]});
      window.mc.queue(true);
    }, [futureAt, dueAt]);
    await page.waitForSelector("#dq .dqrow[data-key='q:dl-1']");
    // Header countdown badge and expanded notice line both render without overflowing 480 px
    const badge = await page.textContent("#dq .dqsel .dqdl .dqdlt");
    assert.match(badge, /^16:00 · in 1h (29|30)m$/, `${scheme}: header countdown badge (${badge})`);
    const notice = await page.textContent("#dq .dqsel .dqn.dl");
    assert.match(notice, /I’ll do “mark ready” at 16:00 \(in 1h (29|30)m\) unless you say otherwise\./, `${scheme}: expanded notice`);
    assert.equal(await page.getAttribute("#dq .dqsel .dqa .btn[data-i='0']", "data-deadline"), "true");
    const box = await page.$eval("#dq .dqsel .dqdl", e => ({r: e.getBoundingClientRect().right, list: e.closest(".dqlist").getBoundingClientRect().right, svgs: e.querySelectorAll("svg").length, title: e.title}));
    assert.ok(box.r <= box.list + 0.5, `${scheme}: deadline pill stays inside 480 px list`);
    assert.equal(box.svgs, 0, `${scheme}: no duplicate hourglass icon inside deadline pill`);
    assert.match(box.title, /I’ll do “mark ready” at 16:00/, `${scheme}: pill tooltip explains default`);
    // Second row (unselected) shows its own due-now countdown pill in the header
    assert.equal(await page.textContent("#dq .dqrow[data-key='q:dl-2'] .dqdl .dqdlt"), "12:30 · due now");
    await page.keyboard.press("Escape");
  }
  // Real keyboard override: pressing '2' before the deadline sends the user's pick ("keep draft")
  await page.setViewportSize({width: 1100, height: 800});
  await page.evaluate(futureAt => {
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: [
      {id: "dl-pick", text: "ws-1: PR #7 is ready.", options: ["mark ready", "keep draft"], ts: 1, ws: ["ws-1"], ping: true,
        delivery: "desk", kind: "keep-draft", deadline: {at: futureAt, label: "16:00", choice: "mark ready"}},
    ]});
    window.mc.queue(true);
  }, futureAt);
  await page.waitForSelector("#dq .dqrow[data-key='q:dl-pick']");
  await page.keyboard.press("2");
  assert.deepEqual((await posts(page, "answerPing")).map(m => [m.id, m.text]), [["dl-pick", "keep draft"]]);
});

test("Issue #1055: same-named workspaces at different paths or hosts navigate cleanly by J/K and click in the normal queue, while Desk rounds still group twins", async page => {
  const mk = (name, path, iid, ts, extra = {}) => ({
    name, path, project: "acme/widgets", goal: "Land " + iid, state: "raised", why: "", progress: 0, steps: [], step_index: 0,
    step: "merge", owner: "me", hidden: false, action: "", changed: null,
    agent: {state: "idle", type: "claude", last: "", since: 1700000005000, task: "", tool: "", input: ""},
    mr: {iid, ref: "!" + iid, state: "opened", title: "Ship " + iid, target_branch: "main", updated_ts: ts},
    moves: [{kind: "merge", how: "Squash", target: "main"}],
    branch: "b-" + iid, puck: null, sig: name + path + iid, built: true, ...extra,
  });
  await page.evaluate(pucks => {
    localStorage.clear();
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: []});
    window.mc.update({ts: 3100, scanned: 3100, pucks});
  }, [
    mk("twin", "/a/twin", 11, 1),
    mk("twin", "/b/twin", 12, 2),
    mk("third", "/c/third", 13, 3),
  ]);
  await open(page);
  const selInfo = () => page.$$eval("#dq .dqrow", es => {
    const i = es.findIndex(e => e.getAttribute("aria-selected") === "true");
    return {index: i, count: es.length, title: i >= 0 ? es[i].querySelector(".dqt")?.textContent : null, tier: i >= 0 ? es[i].closest(".dqgrp").dataset.tier : null};
  });

  // Initial selection is row 0 ("Ship 11")
  assert.deepEqual(await selInfo(), {index: 0, count: 3, title: "Ship 11", tier: "land"});

  // Clicking the second same-named row directly selects row 1 ("Ship 12"), not row 0
  await page.locator("#dq .dqrow").nth(1).click();
  assert.deepEqual(await selInfo(), {index: 1, count: 3, title: "Ship 12", tier: "land"}, "click selects second same-named row");

  // Click back to row 0, then press J twice to walk 0 -> 1 -> 2 and K twice to walk 2 -> 1 -> 0
  await page.locator("#dq .dqrow").nth(0).click();
  assert.deepEqual(await selInfo(), {index: 0, count: 3, title: "Ship 11", tier: "land"});
  await page.keyboard.press("j");
  assert.deepEqual(await selInfo(), {index: 1, count: 3, title: "Ship 12", tier: "land"}, "first J reaches second same-named row");
  await page.keyboard.press("j");
  assert.deepEqual(await selInfo(), {index: 2, count: 3, title: "Ship 13", tier: "land"}, "second J reaches third row");
  await page.keyboard.press("k");
  assert.deepEqual(await selInfo(), {index: 1, count: 3, title: "Ship 12", tier: "land"}, "first K returns to second same-named row");
  await page.keyboard.press("k");
  assert.deepEqual(await selInfo(), {index: 0, count: 3, title: "Ship 11", tier: "land"}, "second K returns to first same-named row");

  // Skipping the first twin skips only it, leaving the second twin in land and selected
  await page.keyboard.press("s");
  assert.deepEqual(await selInfo(), {index: 0, count: 3, title: "Ship 12", tier: "land"}, "skip only moves the first twin");
  assert.deepEqual(await page.$$eval("#dq .dqrow", es => es.map(e => [e.closest(".dqgrp").dataset.tier, e.querySelector(".dqt").textContent])),
    [["land", "Ship 12"], ["land", "Ship 13"], ["skip", "Ship 11"]]);

  // Snoozing the second twin hides only it, not the first twin
  await page.keyboard.press("z");
  assert.deepEqual(await page.$$eval("#dq .dqrow", es => es.map(e => [e.closest(".dqgrp").dataset.tier, e.querySelector(".dqt").textContent])),
    [["land", "Ship 13"], ["skip", "Ship 11"]]);

  await page.keyboard.press("Escape");

  // Same name AND same path across two different hosts also navigate cleanly in normal queue,
  // while Desk round still collapses same-named twins into one batch slot
  await page.evaluate(pucks => {
    localStorage.clear();
    window.mc.decisions({busy: false, claude: true, approvals: [], pings: []});
    window.mc.update({ts: 3200, scanned: 3200, pucks});
  }, [
    mk("twin", "/w/twin", 21, 1, {_runHost: "local", host: "mac"}),
    mk("twin", "/w/twin", 22, 2, {_runHost: "devbox", host: "box"}),
    mk("third", "/w/third", 23, 3, {_runHost: "devbox"}),
  ]);
  await open(page);
  assert.deepEqual(await selInfo(), {index: 0, count: 3, title: "Ship 21", tier: "land"});
  await page.keyboard.press("j");
  assert.deepEqual(await selInfo(), {index: 1, count: 3, title: "Ship 22", tier: "land"}, "J reaches second host's same-named workspace");
  await page.keyboard.press("j");
  assert.deepEqual(await selInfo(), {index: 2, count: 3, title: "Ship 23", tier: "land"}, "J reaches third row past cross-host twins");
  await page.locator("#dq .dqrow").nth(1).click();
  assert.deepEqual(await selInfo(), {index: 1, count: 3, title: "Ship 22", tier: "land"}, "click selects second host's same-named workspace");

  // Desk round still groups same-named twins into a single slot with the second rolling over
  await page.evaluate(() => window.mc.round({settled: 0, slot: "twins-1055", limit: 3}));
  await page.waitForSelector("#dq[data-mode='round']");
  assert.deepEqual((await rows(page)).map(r => [r.tier, r.key]), [["merge", "m:twin"], ["merge", "m:third"]]);
  assert.match(await page.textContent("#dq .dqroll"), /1 more item rolls over/);
  await page.keyboard.press("Escape");
});

// Two workspaces named "twin", one per host, as the app's merged board sends them: host is the scan's own, _runHost the app's tag.
const twin = (host, extra = {}) => ({...puck("twin", "Do it on " + host, "quiet"), path: `/${host}/twin`, host, _runHost: host === "mac" ? "local" : "devbox", sig: "twin-" + host, ...extra});
const twinAsks = host => twin(host, {state: "needs", agent: {...puck("x", "", "needs", "waiting").agent, last: `Which one on ${host}?`, since: host === "mac" ? 1700000001000 : 1700000002000}});
const load = (page, pucks, ts = 5000) => page.evaluate(([pucks, ts]) => {
  window.mc.decisions({busy: false, claude: true, approvals: [], pings: []});
  window.mc.update({ts, scanned: ts, pucks});
}, [pucks, ts]);
const titles = page => page.$$eval("#dq .dqrow", es => es.map(e => e.querySelector(".dqt").textContent + (e.getAttribute("aria-selected") === "true" ? " *" : "")));
const typeReply = async (page, text) => { await page.keyboard.press("r"); await page.keyboard.type(text); await page.keyboard.press("Enter") };

test("Issue #1055: a failed reply to one same-named agent brings back only that one, with its own words; the one that went stays answered", async page => {
  const board = [twinAsks("mac"), twinAsks("box")];
  await load(page, board);
  await open(page);
  assert.deepEqual(await titles(page), ["Do it on mac *", "Do it on box"]);
  await typeReply(page, "reply for mac");
  await page.evaluate(() => window.mc.answered({name: "twin", ok: true}));
  assert.deepEqual(await titles(page), ["Do it on box *"]);
  await typeReply(page, "reply for box");
  assert.deepEqual((await posts(page, "answer")).map(m => [m.text, m.host]), [["reply for mac", "local"], ["reply for box", "devbox"]]);
  await page.evaluate(() => window.mc.answered({name: "twin", error: "pane closed"}));
  assert.deepEqual(await titles(page), ["Do it on box *"], "the delivered one stays out of the queue");
  assert.equal(await page.inputValue("#dq-reply"), "reply for box");
  assert.match(await page.textContent("#dq .dqsel"), /Your reply didn't send: pane closed/);
  // the first asks again: an empty box, and no word of a failure
  const again = twinAsks("mac"); again.agent.since += 5000; again.agent.last = "And the port?";
  await load(page, [again, board[1]], 5001);
  await page.locator("#dq .dqrow", {hasText: "Do it on mac"}).click();
  assert.equal(await page.inputValue("#dq-reply"), "");
  assert.doesNotMatch(await page.textContent("#dq .dqsel"), /didn't send/);
});

test("Issue #1055: a reply refused while a same-host same-named agent's is still sending keeps its words", async page => {
  const a = {...twinAsks("box"), name: "twin", path: "/a/twin", title: "Do it on a", mr: null, goal: "Do it on a", agent: {...twinAsks("box").agent, last: "Which one on a?", since: 1700000001000}};
  const b = {...twinAsks("box"), name: "twin", path: "/b/twin", title: "Do it on b", mr: null, goal: "Do it on b", agent: {...twinAsks("box").agent, last: "Which one on b?", since: 1700000002000}};
  await load(page, [a, b]);
  await open(page);
  await typeReply(page, "for a");  // no answer yet
  await typeReply(page, "for b");
  assert.deepEqual((await posts(page, "answer")).map(m => m.text), ["for a"]);
  await page.locator("#dq-reply").blur();
  await page.keyboard.press("Escape");
  await open(page);
  assert.deepEqual(await titles(page), ["Do it on b *"]);
  assert.equal(await page.inputValue("#dq-reply"), "for b");
});

const drifts = (host, target = "main") => twin(host, {mr: MR(host === "mac" ? 31 : 32), steward: true, steward_drift: {kind: "target_changed", sha: "", target, ts: host === "mac" ? 1 : 2}});
const lands = host => twin(host, {state: "raised", mr: {...MR(host === "mac" ? 31 : 32), updated_ts: host === "mac" ? 1 : 2}, moves: [{kind: "merge", how: "Squash", target: "main"}]});

test("Issue #1055: a failed Steward confirm comes back whichever same-named one's reply is first; one that went through leaves with its drift", async page => {
  const board = [drifts("mac"), drifts("box")];
  for (const replies of [["error"], ["ok", "error"], ["error", "ok"]]) {
    await load(page, board);
    if (!await page.$("#dq")) await open(page);
    assert.deepEqual((await titles(page)).map(t => t.replace(" *", "")), ["Ship 31", "Ship 32"]);
    await page.keyboard.press("1"); await page.keyboard.press("1");
    assert.deepEqual(await titles(page), []);
    for (const r of replies) await page.evaluate(r => window.mc.steward({op: "confirm", name: "twin", ...(r === "ok" ? {ok: true, steward: true} : {error: "host unreachable"})}), r);
    await load(page, board, 5001);
    assert.deepEqual((await titles(page)).map(t => t.replace(" *", "")), ["Ship 31", "Ship 32"], replies + ": which one failed isn't said, so neither is hidden");
    await load(page, [board[0], twin("box")], 5002);  // the scan sees the one that went through
    assert.deepEqual(await titles(page), ["Ship 31 *"]);
  }
});

test("Issue #1055: in a round, a Steward confirm that went through stays counted when a same-named one's, or a card's, fails after it; a drift still on the board shows again", async page => {
  const board = [drifts("mac"), drifts("box"), {...lands("mac"), name: "other", path: "/mac/other", mr: MR(33)}];
  await load(page, board);
  await page.evaluate(() => window.mc.round({settled: 0, slot: "steward-1055", limit: 3}));
  await page.waitForSelector("#dq[data-mode='round']");
  const reply = r => page.evaluate(r => window.mc.steward({name: "twin", ...r}), r);
  const counted = () => page.evaluate(() => [...ui.dq.round.answeredKeys].map(k => k.match(/\/(mac|box)\/twin/)?.[1]).filter(Boolean).sort());
  const press = async (row, label) => {
    await page.locator("#dq .dqrow", {hasText: row}).click();
    await page.locator("#dq .dqsel button", {hasText: label}).click();
  };
  await press("Ship 31", "Confirm and keep watching");
  await reply({op: "on", error: "host unreachable"});  // a card's own button, while the confirm is on its way
  assert.deepEqual(await counted(), ["mac"]);
  assert.deepEqual(await page.evaluate(() => dqAll().filter(it => it.key === "d:twin").map(it => it.title)), ["Ship 32"], "that says nothing of the confirm");
  await reply({op: "confirm", ok: true, steward: true});
  await load(page, board, 5001);  // mac's drift is still there: the ok was the other one's, or this scan is from before it
  await page.locator("#dq .dqrow", {hasText: "Ship 32"}).waitFor();
  await press("Ship 32", "Confirm and keep watching");
  assert.deepEqual(await counted(), ["box", "mac"]);
  await reply({op: "confirm", error: "host unreachable"});
  assert.deepEqual(await counted(), ["mac"], "only the failed one is un-counted");
  assert.deepEqual(await page.evaluate(() => dqAll().filter(it => it.key === "d:twin").map(it => it.title)), ["Ship 31", "Ship 32"], "neither drift is hidden");
  await load(page, [twin("mac"), ...board.slice(1)], 5002);
  await press("Ship 32", "Stop watching");
  await reply({op: "off", error: "host unreachable"});
  assert.deepEqual(await counted(), ["mac"], "Stop watching failed");
  await press("Ship 32", "Stop watching");
  await reply({error: "Invalid workspace name"});
  assert.deepEqual(await counted(), ["mac"], "refused by the app, which names no op");
  assert.deepEqual((await posts(page, "steward")).map(m => m.op), ["confirm", "confirm", "off", "off"]);
});

test("Issue #1055: a failed Steward confirm comes back though a same-named one's, from its card, went through first", async page => {
  const board = [drifts("mac"), drifts("box")];
  await load(page, board);
  await page.evaluate(() => { const c = hoverCard(ui.raw.pucks[0], "overview"); c.id = "test-card"; c.style.cssText = "position:fixed;left:0;top:0;z-index:99"; document.body.append(c) });
  await page.locator("#test-card .hcdrift button", {hasText: "Confirm"}).click();
  await page.evaluate(() => document.getElementById("test-card").remove());
  await open(page);
  await page.locator("#dq .dqrow", {hasText: "Ship 32"}).click();
  await page.locator("#dq .dqsel button", {hasText: "Confirm and keep watching"}).click();
  assert.deepEqual((await posts(page, "steward")).map(m => m.op), ["confirm", "confirm"]);
  assert.deepEqual(await titles(page), ["Ship 31 *"]);
  await page.evaluate(() => window.mc.steward({op: "confirm", name: "twin", ok: true, steward: true}));
  await page.evaluate(() => window.mc.steward({op: "confirm", name: "twin", error: "twin has no pending head/target drift"}));
  await load(page, board, 5001);
  assert.deepEqual((await titles(page)).map(t => t.replace(" *", "")), ["Ship 31", "Ship 32"]);
});

test("Issue #1055: two Steward confirms that both fail un-count themselves, never an earlier one that went through", async page => {
  const board = mac => [drifts("mac", mac), drifts("box"), {...lands("mac"), name: "other", path: "/mac/other", mr: MR(33)}];
  const confirm = async row => {
    await page.locator("#dq .dqrow", {hasText: row}).click();
    await page.locator("#dq .dqsel button", {hasText: "Confirm and keep watching"}).click();
  };
  const reply = r => page.evaluate(r => window.mc.steward({op: "confirm", name: "twin", ...r}), r);
  const counted = () => page.evaluate(() => [...ui.dq.round.answeredKeys].map(k => k.match(/\/(mac|box)\/twin.*\|(\w+)$/s)?.slice(1).join(" ")).filter(Boolean).sort());
  const fail = {error: "host unreachable"};
  await load(page, board("main"));
  await page.evaluate(() => window.mc.round({settled: 0, slot: "both-1055", limit: 3}));
  await page.waitForSelector("#dq[data-mode='round']");
  await confirm("Ship 31"); await reply({ok: true, steward: true});
  await load(page, board("release"), 5001);
  await confirm("Ship 31"); await confirm("Ship 32");
  assert.deepEqual(await counted(), ["box main", "mac main", "mac release"]);
  await reply(fail); await reply(fail);
  assert.deepEqual(await counted(), ["mac main"]);
});

test("a drift confirmed twice before either reply, both failing, isn't counted at all", async page => {
  const board = target => [drifts("mac", target), {...lands("box"), name: "other", path: "/box/other"}];
  await load(page, board("main"));
  await page.evaluate(() => window.mc.round({settled: 0, slot: "again-1055", limit: 3}));
  await page.waitForSelector("#dq[data-mode='round']");
  for (const [i, target] of ["main", "release"].entries()) {
    await load(page, board(target), 5001 + i);
    await page.locator("#dq .dqrow", {hasText: "Ship 31"}).click();
    await page.locator("#dq .dqsel button", {hasText: "Confirm and keep watching"}).click();
  }
  const counted = () => page.evaluate(() => [...ui.dq.round.answeredKeys].filter(k => k.includes("/mac/twin")).length);
  assert.equal(await counted(), 2);
  for (const left of [1, 0]) {
    await page.evaluate(() => window.mc.steward({op: "confirm", name: "twin", error: "host unreachable"}));
    assert.equal(await counted(), left);
  }
});

test("Issue #1055: a drift that changes while its button is pressed isn't confirmed, and a same-named one's change doesn't stop it", async page => {
  await load(page, [drifts("mac"), drifts("box")]);
  await open(page);
  await page.keyboard.press("j");
  const press = async pucks => {  // a new board lands between the press and the release
    const b = await page.locator("#dq .dqsel button", {hasText: "Confirm and keep watching"}).boundingBox();
    await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2); await page.mouse.down();
    await load(page, pucks, 5001);
    await page.mouse.up();
  };
  await press([drifts("mac"), drifts("box", "release")]);
  assert.equal((await posts(page, "steward")).length, 0, "its own drift changed");
  await page.waitForFunction(() => /Target changed to release/.test(document.querySelector("#dq .dqsel").textContent));
  await press([drifts("mac", "other"), drifts("box", "release")]);
  assert.equal((await posts(page, "steward")).length, 1, "only the other one's did");
});

for (const [first, ok] of [["answer", true], ["answer", false], ["merge", false]])
  test(`Issue #1055: a reply and a same-named merge both on their way, the ${first} heard back on first, the reply ${ok ? "delivered" : "failed"}: a failure brings back its own item, with its words`, async page => {
    await load(page, [twinAsks("box"), lands("mac")]);
    await open(page);
    await typeReply(page, "reply for box");
    await page.keyboard.press("1"); await page.keyboard.press("Enter");
    assert.deepEqual(await titles(page), []);
    assert.equal((await posts(page, "merge")).length, 1);
    const answered = () => page.evaluate(ok => window.mc.answered({name: "twin", ...(ok ? {ok: true} : {error: "pane closed"})}), ok);
    const merged = () => page.evaluate(() => window.mc.merged({path: "/mac/twin", op: "merge", error: "pipeline still running"}));
    if (first === "answer") { await answered(); await merged() }
    else { await merged(); assert.deepEqual(await titles(page), ["Ship 31 *"], "the reply is still on its way"); await answered() }
    assert.deepEqual((await titles(page)).map(t => t.replace(" *", "")), ok ? ["Ship 31"] : ["Do it on box", "Ship 31"]);
    if (ok) return;
    await page.locator("#dq .dqrow", {hasText: "Do it on box"}).click();
    assert.equal(await page.inputValue("#dq-reply"), "reply for box");
    assert.match(await page.textContent("#dq .dqsel"), /Your reply didn't send: pane closed/);
  });

test("a round's decision that went through stays answered when a later merge of that workspace, from its card, fails", async page => {
  await load(page, [{...lands("mac"), moves: [{kind: "ready"}]}, {...lands("box"), name: "other"}]);
  await page.evaluate(() => window.mc.round({settled: 0, slot: "ready-1055", limit: 3}));
  await page.waitForSelector("#dq[data-mode='round']");
  await page.keyboard.press("1");
  assert.equal((await posts(page, "undraft")).length, 1);
  await page.evaluate(() => window.mc.merged({path: "/mac/twin", op: "ready", ref: "!31", ok: true}));
  const answered = () => page.evaluate(() => [...ui.dq.round.answeredKeys].filter(k => k.includes("/mac/twin")).length);
  assert.equal(await answered(), 1);
  await page.evaluate(() => window.mc.merged({path: "/mac/twin", op: "merge", error: "pipeline still running"}));
  assert.equal(await answered(), 1);
});

test("a reply that fails while its workspace is off the board is back, with its words, when the workspace is", async page => {
  const other = {...lands("box"), name: "other"};
  await load(page, [twinAsks("mac"), other]);
  await open(page);
  await typeReply(page, "my words");
  await load(page, [other], 5001);
  await page.evaluate(() => window.mc.answered({name: "twin", error: "pane closed"}));
  await load(page, [twinAsks("mac"), other], 5002);
  await page.locator("#dq .dqrow", {hasText: "Do it on mac"}).click();
  assert.equal(await page.inputValue("#dq-reply"), "my words");
});

test("Issue #1055: a reply on its way when its workspace left the board still holds back a same-host same-named agent's, and its failure says so", async page => {
  const a = {...twinAsks("box"), path: "/a/twin", goal: "Do it on a", agent: {...twinAsks("box").agent, last: "Which one on a?", since: 1700000001000}};
  const b = {...twinAsks("box"), path: "/b/twin", goal: "Do it on b", agent: {...twinAsks("box").agent, last: "Which one on b?", since: 1700000002000}};
  const other = {...lands("box"), name: "other"}, board = [a, b, other];
  await load(page, board);
  await open(page);
  await typeReply(page, "for a");
  await load(page, [other], 5001);
  await load(page, board, 5002);
  await page.locator("#dq .dqrow", {hasText: "Do it on b"}).click();
  await typeReply(page, "for b");
  assert.deepEqual((await posts(page, "answer")).map(m => m.text), ["for a"]);
  await load(page, [other], 5003);
  await page.evaluate(() => window.mc.answered({name: "twin", host: "devbox", error: "pane closed"}));
  await page.waitForFunction(() => document.body.textContent.includes("The answer didn't send"));
  await load(page, board, 5004);
  await page.locator("#dq .dqrow", {hasText: "Do it on a"}).click();
  assert.match(await page.textContent("#dq .dqsel"), /Your reply didn't send: pane closed/);
  assert.equal(await page.inputValue("#dq-reply"), "for a");
});

test("a merge that fails after the page stopped waiting for it still comes back", async page => {
  await load(page, [lands("mac")]);
  await open(page);
  await page.keyboard.press("1"); await page.keyboard.press("Enter");
  await page.evaluate(() => { ui.acting = {}; render() });  // as settle() leaves it after ACT_LOST
  await page.evaluate(() => window.mc.merged({path: "/mac/twin", op: "merge", error: "pipeline still running"}));
  assert.deepEqual(await titles(page), ["Ship 31 *"]);
});

test("a reply that went doesn't come back as a draft when a later option pick on the same agent fails", async page => {
  await load(page, [twinAsks("mac")]);
  await open(page);
  await page.evaluate(() => window.mc.asked({name: "twin", host: "local", kind: "prompt", question: "Which one on mac?", options: []}));
  await typeReply(page, "old words");
  await page.evaluate(() => window.mc.answered({name: "twin", ok: true}));
  const again = twinAsks("mac"); again.agent.since += 5000; again.agent.last = "And the port?";
  await load(page, [again], 5001);
  await page.locator("#dq .dqrow", {hasText: "Do it on mac"}).click();
  await page.waitForFunction(() => askOf("twin")?.key.includes("And the port?"));  // it asks the host what the new question's options are
  await page.evaluate(() => window.mc.asked({name: "twin", host: "local", kind: "menu", question: "And the port?", options: [{key: "1", label: "80"}, {key: "2", label: "443"}]}));
  await page.keyboard.press("1");
  assert.deepEqual((await posts(page, "answer")).map(m => m.text), ["old words", "1"]);
  await page.evaluate(() => window.mc.answered({name: "twin", error: "pane closed"}));
  assert.deepEqual(await titles(page), ["Do it on mac *"]);
  assert.equal(await page.inputValue("#dq-reply"), "");
});

test("Issue #1055: a failed merge brings back only its own same-named workspace", async page => {
  const board = [lands("mac"), lands("box")];
  await load(page, board);
  await open(page);
  await page.keyboard.press("1"); await page.keyboard.press("Enter");
  await page.evaluate(() => window.mc.merged({path: "/mac/twin", op: "merge", ok: true}));
  await page.evaluate(() => { ui.acting = {}; render() });  // the scan that settles it
  assert.deepEqual(await titles(page), ["Ship 32 *"]);
  await page.keyboard.press("1"); await page.keyboard.press("Enter");
  await page.evaluate(() => window.mc.merged({path: "/box/twin", op: "merge", error: "pipeline still running"}));
  assert.deepEqual((await posts(page, "merge")).map(m => m.path), ["/mac/twin", "/box/twin"]);
  assert.deepEqual(await titles(page), ["Ship 32 *"]);
});

test("the Mac's board merging in (every row gets _runHost) keeps what was snoozed, skipped and selected, and a relaunch reopens on the same same-named row", async page => {
  const lands = (name, host, iid) => ({...twin(host), name, path: `/${host}/${name}`, state: "raised", sig: name + host, mr: {...MR(iid), updated_ts: iid}, moves: [{kind: "merge", how: "Squash", target: "main"}]});
  const tagged = [lands("one", "box", 11), lands("two", "box", 12), lands("twin", "box", 13), lands("twin", "box2", 14), lands("five", "box", 15)];
  const untagged = tagged.map(({_runHost, ...p}) => p), merged = [lands("mac-ws", "mac", 1), ...tagged];
  await load(page, untagged);
  await open(page);
  await page.keyboard.press("z");  // Ship 11: snoozed
  await page.keyboard.press("s");  // Ship 12: skipped
  await page.locator("#dq .dqrow", {hasText: "Ship 14"}).click();
  assert.deepEqual(await titles(page), ["Ship 13", "Ship 14 *", "Ship 15", "Ship 12"]);
  await load(page, merged, 5001);
  assert.deepEqual(await titles(page), ["Ship 1", "Ship 13", "Ship 14 *", "Ship 15", "Ship 12"]);
  await page.waitForFunction(() => __posts.some(m => m.cmd === "saveState" && m.state.dq?.sel?.includes("box2")));
  const st = (await posts(page, "saveState")).at(-1).state;
  await page.reload();
  await page.evaluate(([st, s]) => { window.mc.restoreState(st); window.mc.decisions({busy: false, claude: true, approvals: [], pings: []}); window.mc.update(s) }, [st, {ts: 5002, scanned: 5002, pucks: untagged}]);
  await page.waitForSelector("#dq");
  assert.deepEqual(await titles(page), ["Ship 12", "Ship 13", "Ship 14 *", "Ship 15"], "Ship 11 is still snoozed");
  await load(page, merged, 5003);
  assert.deepEqual(await titles(page), ["Ship 1", "Ship 12", "Ship 13", "Ship 14 *", "Ship 15"]);
});

test("a snooze saved by name, before same-named workspaces were told apart, still holds", async page => {
  const p = twinAsks("mac"), sig = [p.agent.since, p.agent.last].join("|");
  await page.evaluate(sig => { localStorage.setItem("dqSnooze", JSON.stringify({"w:twin": Date.now() + 1e6})); localStorage.setItem("dqSnoozeSig", JSON.stringify({"w:twin": sig})) }, sig);
  await load(page, [p, twinAsks("box")]);
  await open(page);
  assert.deepEqual(await titles(page), ["Do it on box *"]);
});

test("opening the queue on an item by its key or its id selects that one, whatever was selected", async page => {
  await load(page, [twinAsks("mac"), twinAsks("box")]);
  await open(page);
  await page.keyboard.press("j");
  assert.deepEqual(await titles(page), ["Do it on mac", "Do it on box *"]);
  await page.evaluate(() => window.mc.queue(true, "w:twin"));
  assert.deepEqual(await titles(page), ["Do it on mac *", "Do it on box"], "a name alone: the first of them");
  await page.keyboard.press("Escape");
  await page.evaluate(() => window.mc.floor("runway"));
  await page.locator(".rwynext button", {hasText: "Do it on box"}).click();
  await page.waitForTimeout(450);  // a click right after the card changed is ignored
  await page.locator(".rwycard", {hasText: "Which one on box?"}).locator("button", {hasText: /^(Answer|Details|\d+ more)/}).first().click();
  assert.deepEqual(await titles(page), ["Do it on mac", "Do it on box *"], "Runway's card opens its own");
});

test("Runway: same-named agents each keep their own draft, answer and failure", async page => {
  const board = [twinAsks("mac"), twinAsks("box")], card = t => page.locator(".rwycard h2", {hasText: t}).waitFor(), next = async t => {
    await page.waitForTimeout(450); await page.locator(".rwynext button", {hasText: t}).click(); await page.waitForTimeout(450) };
  await load(page, board);
  await page.evaluate(() => window.mc.floor("runway"));
  await card("Which one on mac?");
  await page.fill(".rwyreply input", "for mac");
  await next("Do it on box");
  await card("Which one on box?");
  assert.equal(await page.inputValue(".rwyreply input"), "", "mac's draft isn't box's");
  await page.fill(".rwyreply input", "for box");
  await next("Do it on mac");
  assert.equal(await page.inputValue(".rwyreply input"), "for mac");
  await next("Do it on box");
  assert.equal(await page.inputValue(".rwyreply input"), "for box");
  await page.locator(".rwyreply input").press("Enter");
  assert.deepEqual((await posts(page, "answer")).map(m => [m.text, m.host]), [["for box", "devbox"]]);
  await card("Which one on mac?");
  assert.match(await page.textContent(".rwyhead p"), /Sent: “for box”/, "the other one still asking doesn't hide it");
  assert.equal(await page.inputValue(".rwyreply input"), "for mac");
  await page.evaluate(() => window.mc.answered({name: "twin", error: "pane closed"}));
  assert.doesNotMatch(await page.textContent(".rwyhead"), /Sent:/);
  assert.equal(await page.locator(".rwycard [role=alert]").count(), 0, "mac's never failed");
  await next("Do it on box");
  assert.match(await page.textContent(".rwycard [role=alert]"), /“for box”: pane closed/);
  assert.equal(await page.inputValue(".rwyreply input"), "for box");
  await page.evaluate(() => { window.mc.answered({name: "twin", ok: true}); render() });  // answered on its sheet instead
  assert.equal(await page.locator(".rwycard [role=alert]").count(), 0);
});

test("Runway: same-named agents on one host: an answer from one's sheet leaves the other's failure", async page => {
  const at = (path, last, since) => ({...twinAsks("box"), path, agent: {...twinAsks("box").agent, last, since}});
  const b = at("/b/twin", "Which one on b?", 1700000001000), a = at("/a/twin", "Which one on a?", 1700000002000), alert = page.locator(".rwycard [role=alert]");
  const heard = r => page.evaluate(r => window.mc.answered({name: "twin", ...r}), r);
  await load(page, [b, a]);
  await page.evaluate(() => window.mc.floor("runway"));
  await page.fill(".rwyreply input", "for b"); await page.locator(".rwyreply input").press("Enter");
  await heard({error: "pane closed"});
  assert.match(await alert.textContent(), /“for b”: pane closed/);
  let ts = 5001;
  const sheet = async p => {  // the sheet goes by name: the other one is off the board meanwhile
    await load(page, [p], ts++);
    await page.evaluate(() => openAnswer("twin"));
    await page.evaluate(q => window.mc.asked({name: "twin", host: "devbox", kind: "prompt", question: q, options: []}), p.agent.last);
    const n = (await posts(page, "answer")).length;
    await page.fill("#areply", "from the sheet"); await page.focus("#asend"); await page.keyboard.press("Enter");
    assert.equal((await posts(page, "answer")).length, n + 1);
    await heard({ok: true}); await page.evaluate(() => { closeAnswer(); ui.acting = {}; });
    await load(page, [b, a], ts++);
  };
  await sheet(a);
  assert.match(await page.textContent(".rwycard h2"), /Which one on b/);
  assert.equal(await alert.count(), 1, "a's answer says nothing of b's");
  await sheet(b);
  assert.match(await page.textContent(".rwycard h2"), /Which one on b/);
  assert.equal(await alert.count(), 0);
});

test("Runway: same-named agents on one host asking the very same thing at once: one's answer leaves the other's failure", async page => {
  const alert = page.locator(".rwycard [role=alert]"), card = () => page.evaluate(() => ui.rwyCard.match(/\/[ab]\/twin/)[0]);
  const send = async (text, r) => {
    await page.waitForTimeout(450); await page.fill(".rwyreply input", text); await page.locator(".rwyreply input").press("Enter");
    await page.evaluate(r => window.mc.answered({name: "twin", ...r}), r);
  };
  await load(page, [{...twinAsks("box"), path: "/b/twin"}, {...twinAsks("box"), path: "/a/twin"}]);
  await page.evaluate(() => window.mc.floor("runway"));
  assert.equal(await card(), "/b/twin");
  await send("for b", {error: "pane closed"});
  assert.equal(await alert.count(), 1);
  await page.waitForTimeout(450); await page.locator(".rwynext button").first().click();
  assert.equal(await card(), "/a/twin");
  await send("for a", {ok: true});
  assert.equal(await card(), "/b/twin");
  assert.match(await alert.textContent(), /“for b”: pane closed/);
});

test("Runway: with same-named cards, an answer never moves the focus onto the other one's button", async page => {
  await load(page, [drifts("mac"), drifts("box")]);
  await page.evaluate(() => window.mc.floor("runway"));
  await page.waitForTimeout(450);
  const card = () => page.evaluate(() => ui.rwyCard.match(/\/(mac|box)\/twin/)[1]);
  assert.equal(await card(), "mac");
  const stop = page.locator(".rwycard button", {hasText: "Stop watching"}), focused = () => page.evaluate(() => document.activeElement.textContent);
  await stop.focus(); await page.keyboard.press("Enter");
  assert.equal(await card(), "box", "the other one's card took its place");
  assert.doesNotMatch(await focused(), /Stop watching/);
  await page.waitForTimeout(450); await page.keyboard.press("Enter");
  assert.equal((await posts(page, "steward")).length, 1, "a second Enter doesn't answer the other one");
});

test("Issues #1126, #1128: acting on one same-named workspace does not hide its twin, and concurrent in-flight merges settle independently", async page => {
  for (const order of [["fail-first"], ["ok-first"]]) {
    const board = [lands("mac"), lands("box")];
    await page.evaluate(() => { ui.acting = {}; ui.dq.done = {}; ui.toast.done = null; __posts.length = 0 });
    await load(page, board, 6000);
    if (!await page.$("#dq")) await open(page);
    assert.deepEqual(await titles(page), ["Ship 31 *", "Ship 32"]);
    // Confirm Merge on mac: only mac leaves the queue and board; box remains visible and actionable
    await page.keyboard.press("1"); await page.keyboard.press("Enter");
    assert.deepEqual(await titles(page), ["Ship 32 *"], "merging mac must not hide same-named twin box in the queue");
    assert.deepEqual(await page.evaluate(() => shown().map(p => p.path)), ["/box/twin"], "merging mac must not hide same-named twin box on the board");
    // Confirm Merge on box while mac is still in flight: ui.acting tracks both separately
    await page.keyboard.press("1"); await page.keyboard.press("Enter");
    assert.deepEqual(await titles(page), []);
    assert.equal(await page.evaluate(() => Object.keys(ui.acting).length), 2, "both same-named workspaces hold distinct in-flight ui.acting entries");
    assert.deepEqual((await posts(page, "merge")).map(m => [m.path, m.host]), [["/mac/twin", "local"], ["/box/twin", "devbox"]]);
    const okMac = () => page.evaluate(() => window.mc.merged({op: "merge", path: "/mac/twin", host: "local", ref: "!31", target: "main", how: "Squash", ok: true}));
    const failBox = () => page.evaluate(() => window.mc.merged({op: "merge", path: "/box/twin", host: "devbox", error: "pipeline still running"}));
    if (order[0] === "fail-first") { await failBox(); await okMac() } else { await okMac(); await failBox() }
    assert.deepEqual(await titles(page), ["Ship 32 *"], `${order[0]}: only failed box returns to the queue`);
    assert.deepEqual(await page.evaluate(() => Object.values(ui.acting).map(a => [a.path, a.done > 0])), [["/mac/twin", true]], `${order[0]}: mac stays settling in ui.acting`);
    await page.keyboard.press("Escape");
  }
});

test("Issue #1128: same-path cross-host workspaces do not share one in-flight ui.acting entry", async page => {
  const localTwin = {...lands("mac"), path: "/w/twin"};
  const boxTwin = {...lands("box"), path: "/w/twin"};
  await load(page, [localTwin, boxTwin], 6100);
  await open(page);
  assert.deepEqual(await titles(page), ["Ship 31 *", "Ship 32"]);
  await page.keyboard.press("1"); await page.keyboard.press("Enter");
  assert.deepEqual(await titles(page), ["Ship 32 *"], "same-path twin on devbox stays visible");
  await page.keyboard.press("1"); await page.keyboard.press("Enter");
  assert.equal(await page.evaluate(() => Object.keys(ui.acting).length), 2);
  await page.evaluate(() => window.mc.merged({op: "merge", path: "/w/twin", host: "local", ref: "!31", target: "main", how: "Squash", ok: true}));
  await page.evaluate(() => window.mc.merged({op: "merge", path: "/w/twin", host: "devbox", error: "merge conflict"}));
  assert.deepEqual(await titles(page), ["Ship 32 *"], "only devbox's same-path merge returns on failure");
  assert.deepEqual(await page.evaluate(() => Object.values(ui.acting).map(a => [a.host, a.done > 0])), [["local", true]]);
});

test("Issue #1126: cross-host same-named agents keep separate ui.ask entries and can be answered concurrently", async page => {
  const board = [twinAsks("mac"), twinAsks("box")];
  await load(page, board, 6200);
  await open(page);
  await page.evaluate(() => {
    window.mc.asked({name: "twin", host: "local", kind: "prompt", question: "Mac question?", options: [{label: "Mac yes"}]});
    window.mc.asked({name: "twin", host: "devbox", kind: "prompt", question: "Box question?", options: [{label: "Box yes"}]});
  });
  assert.match(await page.textContent("#dq .dqsel"), /Mac question\?/);
  await page.keyboard.press("j");
  assert.match(await page.textContent("#dq .dqsel"), /Box question\?/);
  await page.keyboard.press("k");
  await typeReply(page, "reply mac");
  await typeReply(page, "reply box");
  assert.deepEqual((await posts(page, "answer")).map(m => [m.text, m.host]), [["reply mac", "local"], ["reply box", "devbox"]]);
  await page.evaluate(() => {
    window.mc.answered({name: "twin", host: "local", ok: true});
    window.mc.answered({name: "twin", host: "devbox", error: "pane closed"});
  });
  assert.deepEqual(await titles(page), ["Do it on box *"], "only box returns when box fails and mac succeeds");
  assert.equal(await page.inputValue("#dq-reply"), "reply box");
  assert.match(await page.textContent("#dq .dqsel"), /Your reply didn't send: pane closed/);
});

test("Issue #1126: Decision Queue selection uses a single canonical sel field and restores legacy selId/key state", async page => {
  const board = [lands("mac"), lands("box")];
  await load(page, board, 6300);
  await open(page);
  await page.keyboard.press("j");
  const shape = await page.evaluate(() => ({
    sel: ui.dq.sel,
    hasSelKey: Object.hasOwn(ui.dq, "selKey"),
    hasSelId: Object.hasOwn(ui.dq, "selId"),
    saved: dashSnapState().dq,
  }));
  assert.equal(shape.hasSelKey, false, "ui.dq must not hold selKey");
  assert.equal(shape.hasSelId, false, "ui.dq must not hold selId");
  assert.ok(shape.sel.includes("/box/twin"), `canonical sel holds workspace identity: ${shape.sel}`);
  assert.deepEqual(shape.saved, {open: true, sel: shape.sel}, "dashSnapState persists single dq.sel");
  // Restoring legacy saved state that carried sel + selId still selects the exact twin
  const legacyState = {v: 1, view: "overview", dq: {open: true, sel: "m:twin", selId: shape.sel}};
  await page.reload();
  await page.evaluate(([st, s]) => { window.mc.restoreState(st); window.mc.decisions({busy: false, claude: true, approvals: [], pings: []}); window.mc.update(s) }, [legacyState, {ts: 6301, scanned: 6301, pucks: board}]);
  await page.waitForSelector("#dq");
  assert.deepEqual(await titles(page), ["Ship 31", "Ship 32 *"], "legacy selId restores the second twin");
});

// Coming back: the card Center opens with. HOST answers dash.py tree back as one machine would.
const SINCE = 1799990000, GONE = 7200, BACK = {op: "back", path: "/center", ok: true, since: SINCE, away: GONE, more: 0, handled: 11, items: [
  {text: "billing merged", note: "Send Priya the new export link", ws: "billing", ts: SINCE + 6000, kind: "told"},
  {text: "search-index merged", note: "Index the archive", ws: "search-index", ts: SINCE + 4000, kind: "merged"}]};
const ASK = {pings: [{id: "p-new", text: "Drop the old orders table?", options: ["Keep it 7 days", "Drop it now"], ts: SINCE + 500, ws: [], ping: true}], approvals: [], busy: false};
const QUIET = {pings: [], approvals: [], busy: false}, EMPTY = {ts: 2, scanned: 2, pucks: [puck("idle-ws", "Nothing to do", "working", "working")]};
const isBackLookText = t => t === "look" || (typeof t === "string" && t.startsWith("{") && (() => { try { return JSON.parse(t).op === "look" } catch { return false } })());
const asked = async (page, text) => (await posts(page, "tree")).filter(m => m.op === "back" && (text === "look" ? isBackLookText(m.text) : m.text === text));
async function arrive(page, dec, answer, snap = EMPTY){  // a fresh launch, answered by each machine it asks
  await page.reload();
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [snap, dec]);
  for (const m of await asked(page, "look")) await page.evaluate(o => window.mc.tree(o), {...(answer[m.host || ""] || answer), req: m.req});
}
const card = page => page.evaluate(() => document.body.classList.contains("hascback") ? document.getElementById("cback").innerText : null);

test("coming back: the question first, then what changed with your note, until Got it", async page => {
  await arrive(page, ASK, BACK);
  const said = await card(page);
  assert.match(said, /^One thing needs you\s+You were last here /);
  const at = t => { const i = said.indexOf(t); assert.ok(i >= 0, `${t} is missing: ${said}`); return i };
  assert.ok(at("Drop the old orders table?") < at("billing merged") && at("billing merged") < at("search-index merged"), said);
  assert.ok(at("Your note: Send Priya the new export link") && at("11 handled without you"));
  assert.equal((await asked(page, "seen")).length, 0, "the last visit stays put while the card is up");
  await page.evaluate(() => { dispatchEvent(new Event("blur")); dispatchEvent(new Event("focus")) });
  assert.equal((await asked(page, "seen")).length, 0, "leaving without Got it keeps it too"); assert.ok(await card(page));
  await page.click("#cback-ok");
  assert.equal(await card(page), null); assert.equal((await asked(page, "seen")).length, 1);
  assert.equal(await page.evaluate(() => dqCount()), 1, "the question still waits in the queue");
  await page.evaluate(s => window.mc.update({...s, ts: 3}), EMPTY);
  assert.equal(await card(page), null, "it stays gone");
});

test("coming back: its question can be answered on the card", async page => {
  await arrive(page, ASK, {...BACK, items: []});
  await page.click("#cback .rwyopt:has-text('Keep it 7 days')");
  assert.deepEqual((await posts(page, "answerPing")).map(m => [m.id, m.text]), [["p-new", "Keep it 7 days"]]);
  await page.evaluate(d => window.mc.decisions(d), QUIET);
  assert.equal(await card(page), null, "nothing left to read: the card goes by itself");
});

test("coming back: no card when nothing changed, for a question you had already seen, or after a few minutes", async page => {
  const none = {...BACK, items: []};
  await arrive(page, QUIET, none); assert.equal(await card(page), null, "work handled without you is no news by itself");
  await arrive(page, {...ASK, pings: [{...ASK.pings[0], ts: SINCE - 60}]}, none); assert.equal(await card(page), null, "an old question");
  await arrive(page, ASK, {...BACK, away: 600}); assert.equal(await card(page), null, "ten minutes isn't a visit apart");
  await arrive(page, QUIET, {op: "back", path: "/center", error: "no answer"}); assert.equal(await card(page), null, "a machine that didn't answer");
});

test("coming back: a question that arrives while you sit in Center opens no card", async page => {
  await arrive(page, QUIET, {...BACK, items: []});
  await page.evaluate(d => window.mc.decisions(d), {...ASK, pings: [{...ASK.pings[0], ts: SINCE + GONE + 30}]});
  assert.equal(await page.evaluate(() => dqCount()), 1); assert.equal(await card(page), null);
  const n = (await asked(page, "look")).length;
  await page.evaluate(() => { dispatchEvent(new Event("blur")); dispatchEvent(new Event("focus")) });
  assert.equal((await asked(page, "look")).length, n, "a glance away isn't a new visit");
  await page.evaluate(() => { dispatchEvent(new Event("blur")); ui.back.left -= 3600e3; dispatchEvent(new Event("focus")) });
  assert.equal((await asked(page, "look")).length, n + 1, "an hour away is");
});

test("coming back: each machine is asked, and a PR both saw merge is listed once", async page => {
  const two = {...EMPTY, halves: [{host: "local", ts: 1800000000}, {host: "studio", ts: 1800000000}]};
  await arrive(page, QUIET, {local: {...BACK, items: [BACK.items[1]]}, studio: BACK}, two);
  assert.deepEqual((await asked(page, "look")).map(m => m.host), ["local", "studio"]);
  assert.equal((await page.$$("#cback li")).length, 2); assert.match(await card(page), /^Here’s what changed/);
  await page.click("#cback-ok");
  assert.deepEqual((await asked(page, "seen")).map(m => m.host), ["local", "studio"]);
});

test("coming back: words typed on the card survive a refresh", async page => {
  await arrive(page, ASK, BACK);
  await page.click("#cback .rwyreply input"); await page.keyboard.type("Ask Priya fi");
  await page.evaluate(([s, d]) => { window.mc.update({...s, ts: 9}); window.mc.decisions(d) }, [EMPTY, {...ASK, pings: [...ASK.pings, {...ASK.pings[0], id: "p-2", text: "Another?", ts: SINCE + 900}]}]);
  await page.keyboard.type("rst");
  assert.equal(await page.inputValue("#cback .rwyreply input"), "Ask Priya first"); assert.match(await card(page), /^Two things need you/);
});

test("coming back: pending, late, and failed hosts are never prematurely marked seen", async page => {
  await page.reload();
  const two = {...EMPTY, halves: [{host: "local", ts: 1800000000}, {host: "studio", ts: 1800000000}]};
  // Only local answers before Got it: studio's look stays alive and is NOT marked seen
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [two, QUIET]);
  const looks = await asked(page, "look");
  assert.deepEqual(looks.map(m => m.host), ["local", "studio"]);
  await page.evaluate(([req, b]) => window.mc.tree({...b, req}), [looks[0].req, {...BACK, items: [BACK.items[1]]}]);
  assert.ok(await card(page));
  await page.click("#cback-ok");
  assert.deepEqual((await asked(page, "seen")).map(m => m.host), ["local"], "only the received host is marked seen");
  // Studio answers later: its unread changes still appear
  await page.evaluate(([req, b]) => window.mc.tree({...b, req}), [looks[1].req, {...BACK, items: [BACK.items[0]]}]);
  assert.match(await card(page) || "", /billing merged/, "pending host's late reply still shows");
  // A failed host is never marked seen
  const three = {...EMPTY, halves: [{host: "local", ts: 1800000001}, {host: "studio", ts: 1800000001}, {host: "mini", ts: 1800000001}]};
  await page.evaluate(s => window.mc.update(s), three);
  const lateLook = (await asked(page, "look")).find(m => m.host === "mini");
  assert.ok(lateLook, "late-arriving host gets its own look");
  await page.evaluate(req => window.mc.tree({op: "back", path: "/center", req, error: "offline"}), lateLook.req);
  await page.click("#cback-ok");
  assert.deepEqual((await asked(page, "seen")).map(m => m.host), ["local", "studio"], "failed host is never marked seen");
});

test("coming back: single-host production pings and named-primary multi-host approvals resolve the primary visit window", async page => {
  for (const host of ["local", "devbox"]) {
    const prodAsk = {pings: [{...ASK.pings[0], host, primary: true}], approvals: [], busy: false};
    await arrive(page, prodAsk, {...BACK, items: []});
    assert.match(await card(page) || "", /Drop the old orders table\?/, `single-host ping (${host}) must open card`);
  }
  // Multi-host with remote primary (devbox) + secondary (local): hostless Chief approval uses devbox's window, not local's
  const two = {...EMPTY, halves: [{host: "devbox", label: "devbox", primary: true, ts: 1, scanned: 1}, {host: "local", label: "Mac", primary: false, ts: 1, scanned: 1}]};
  const approval = {pings: [], approvals: [{id: "ap-1", ts: SINCE + 300, calls: [{tool: "Bash", what: "deploy staging", kind: "exec"}]}], busy: false};
  await page.reload();
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [two, approval]);
  const looks = await asked(page, "look");
  const localLook = looks.find(m => m.host === "local"), devboxLook = looks.find(m => m.host === "devbox");
  assert.ok(localLook && devboxLook, "both halves requested back look");
  // Deliver secondary (local) away BEFORE primary answers so local fallback would trigger if unguarded
  await page.evaluate(o => window.mc.tree(o), {op: "back", path: "/center", ok: true, since: SINCE, away: GONE, items: [], more: 0, handled: 0, req: localLook.req});
  assert.equal(await card(page), null, "secondary host away before primary answers must not open card for hostless primary approval");
  await page.evaluate(o => window.mc.tree(o), {op: "back", path: "/center", ok: true, since: SINCE, away: 120, items: [], more: 0, handled: 0, req: devboxLook.req});
  assert.equal(await card(page), null, "secondary host away must not open card for hostless primary approval");
  // Secondary-only snapshot (primary absent) must also not fall back to local for a hostless primary approval
  const secondaryOnly = {...EMPTY, halves: [{host: "local", label: "Mac", primary: false, ts: 1, scanned: 1}]};
  await page.reload();
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [secondaryOnly, approval]);
  for (const m of await asked(page, "look")) {
    await page.evaluate(o => window.mc.tree(o), {op: "back", path: "/center", ok: true, since: SINCE, away: GONE, items: [], more: 0, handled: 0, req: m.req});
  }
  assert.equal(await card(page), null, "secondary-only snapshot must not fall back to local for hostless primary approval");
  await page.reload();
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [two, approval]);
  for (const m of await asked(page, "look")) {
    const away = m.host === "devbox" ? GONE : 120;
    await page.evaluate(o => window.mc.tree(o), {op: "back", path: "/center", ok: true, since: SINCE, away, items: [], more: 0, handled: 0, req: m.req});
  }
  assert.match(await card(page) || "", /deploy staging/, "remote primary host away opens card for hostless primary approval");
  await page.click("#cback-ok");
  assert.equal(await card(page), null, "Got it closes card for hostless primary approval");
});

test("coming back: project-scoped window hides other projects, isolates same-named workspaces, and does not reopen on new questions", async page => {
  const mixed = {...BACK, items: [
    {...BACK.items[0], path: "/a/billing", repo: "acme/api", mr: "#7", key: "mr:acme/api#7"},
    {text: "secret-ws merged", note: "Private note", ws: "secret-ws", path: "/b/secret-ws", repo: "other/secret", mr: "#9", key: "mr:other/secret#9", ts: SINCE + 500, kind: "told"},
  ]};
  await page.reload();
  await page.evaluate(() => setPathFilter(["/a/billing"], ["acme/api"], []));
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [EMPTY, QUIET]);
  for (const m of await asked(page, "look")) await page.evaluate(o => window.mc.tree(o), {...mixed, req: m.req});
  const txt = await card(page) || "";
  assert.match(txt, /billing merged/);
  assert.ok(!txt.includes("secret-ws") && !txt.includes("Private note"), "other project's change and note must stay hidden");
  // Switching to an empty project hides the card without discarding unread changes
  await page.evaluate(() => { setPathFilter(["/c/empty"], ["other/empty"], []); render() });
  assert.equal(await card(page), null, "empty project view hides the card");
  await page.evaluate(() => { setPathFilter(["/a/billing"], ["acme/api"], []); render() });
  assert.match(await card(page) || "", /billing merged/, "switching back restores unread changes");
  // Pressing Got it while scoped dismisses only this project's items and does not advance host-wide visit
  await page.click("#cback-ok");
  assert.equal(await card(page), null, "scoped Got it hides this project's card");
  assert.equal((await asked(page, "seen")).length, 0, "scoped window must not advance host-wide visit");
  // A brand-new question arriving while sitting in Center after scoped Got it must not reopen the card
  await page.evaluate(d => window.mc.decisions(d), {pings: [{...ASK.pings[0], id: "p-later", ts: SINCE + GONE + 30}], approvals: [], busy: false});
  assert.equal(await card(page), null, "new question after scoped Got it must not reopen the card");
  // Switching back to All projects still reveals the other project's unread change and keeps seen blocked until Got it
  await page.evaluate(() => { setPathFilter(null, null, null); render() });
  const allTxt = await card(page) || "";
  assert.match(allTxt, /secret-ws merged/, "other project's unread change appears when switching to All projects");
  assert.ok(!allTxt.includes("billing merged"), "already-dismissed project item stays dismissed");
  await page.evaluate(() => { dispatchEvent(new Event("blur")) });
  assert.equal((await asked(page, "seen")).length, 0, "unacknowledged other-project change blocks seen on blur");
  await page.click("#cback-ok");
  assert.equal((await asked(page, "seen")).length, 1, "Got it in All projects advances host-wide visit");

  // Two same-named workspaces in different projects/hosts: dismissing /a/fix must not dismiss /b/fix's waiting question
  const sameName = {
    ...EMPTY,
    halves: [{host: "devbox", label: "devbox", primary: true, ts: 1, scanned: 1}, {host: "local", label: "Mac", primary: false, ts: 1, scanned: 1}],
    pucks: [
      {...puck("fix", "Goal A", "needs", "waiting"), path: "/a/fix", project: "acme/a", _runHost: "devbox", agent: {...puck("fix", "Goal A", "needs", "waiting").agent, since: (SINCE + 300) * 1000, last: "Need API key for A?"}},
      {...puck("fix", "Goal B", "needs", "waiting"), path: "/b/fix", project: "acme/b", _runHost: "local", agent: {...puck("fix", "Goal B", "needs", "waiting").agent, since: (SINCE + 350) * 1000, last: "Need DB port for B?"}},
    ],
  };
  await page.reload();
  await page.evaluate(() => setPathFilter(["/a/fix"], ["acme/a"], []));
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [sameName, QUIET]);
  for (const m of await asked(page, "look")) {
    await page.evaluate(o => window.mc.tree(o), {op: "back", path: "/center", ok: true, since: SINCE, away: GONE, items: [], more: 0, handled: 0, req: m.req});
  }
  assert.match(await card(page) || "", /Need API key for A\?/, "project A shows /a/fix question");
  await page.click("#cback-ok");
  assert.equal(await card(page), null, "scoped Got it hides project A question");
  await page.evaluate(() => { setPathFilter(["/b/fix"], ["acme/b"], []); render() });
  assert.match(await card(page) || "", /Need DB port for B\?/, "dismissing /a/fix must not hide /b/fix in project B");
});

test("coming back: grouped Runway goal does not break typing and shared draft syncs with Decision Queue", async page => {
  await arrive(page, ASK, BACK);
  await page.evaluate(() => { ui.goal = "g:grouped-goal" });
  await page.click("#cback .rwyreply input");
  await page.keyboard.type("Ship it");
  assert.equal(await page.inputValue("#cback .rwyreply input"), "Ship it");
  // Edit the same draft in Decision Queue, then close it: #cback input must sync
  await page.click("#cback .rwyacts button:has-text('Details')");
  await page.keyboard.press("r");
  await page.fill("#dq-reply", "Updated in queue");
  await page.keyboard.press("Escape");
  await page.keyboard.press("Escape");
  assert.equal(await page.inputValue("#cback .rwyreply input"), "Updated in queue");
  await page.click("#cback .rwyreply button[type=submit]");
  assert.deepEqual((await posts(page, "answerPing")).map(m => [m.id, m.text]), [["p-new", "Updated in queue"]]);
});

test("coming back: dedup keeps distinct repos, prefers told note, scopes questions per host, guards double-click, and restores failed answers", async page => {
  // 1. Distinct repos with same ws name + told note beats newer plain merged with same key
  const two = {...EMPTY, halves: [{host: "local", ts: 1800000000}, {host: "studio", ts: 1800000000}]};
  await arrive(page, QUIET, {
    local: {...BACK, items: [
      {text: "fix merged", note: "Ask ops", ws: "fix", repo: "acme/api", mr: "#1", key: "mr:acme/api#1", ts: SINCE + 300, kind: "told"},
      {text: "fix merged", note: "Web fix", ws: "fix", repo: "acme/web", mr: "#2", key: "mr:acme/web#2", ts: SINCE + 350, kind: "merged"},
    ]},
    studio: {...BACK, items: [
      {text: "fix merged", note: "Plain merge", ws: "fix", repo: "acme/api", mr: "#1", key: "mr:acme/api#1", ts: SINCE + 400, kind: "merged"},
    ]},
  }, two);
  const txt = await card(page) || "";
  assert.equal((await page.$$("#cback li")).length, 2, "two distinct repos with same ws name both appear");
  assert.match(txt, /Your note: Ask ops/, "watched told note beats newer plain merge");
  await page.click("#cback-ok");

  // 2. Per-host visit window for questions: local visited 2m ago, studio visited 2h ago -> local ping does NOT reopen card
  const localPing = {busy: false, pings: [{id: "p-loc", text: "Local old?", options: ["Yes"], ts: SINCE + 500, host: "local"}], approvals: []};
  await page.evaluate(() => { ui.back.left = Date.now() - 3600e3; dispatchEvent(new Event("focus")) });
  const looks = (await asked(page, "look")).slice(-2);
  await page.evaluate(([ls, d, s]) => {
    window.mc.decisions(d);
    window.mc.tree({op: "back", path: "/center", ok: true, req: ls[0].req, since: s + 7080, away: 120, items: [], more: 0, handled: 0});
    window.mc.tree({op: "back", path: "/center", ok: true, req: ls[1].req, since: s, away: 7200, items: [], more: 0, handled: 0});
  }, [looks, localPing, SINCE]);
  assert.equal(await card(page), null, "recently-visited host's question does not reopen card via another host's long gap");
});

test("coming back: double-click guard, failed inline answer restore, and visibility-only return", async page => {
  const twoAsks = {busy: false, pings: [
    {id: "p-1", text: "First?", options: ["Yes", "No"], ts: SINCE + 100},
    {id: "p-2", text: "Second?", options: ["Yes", "No"], ts: SINCE + 200},
  ], approvals: []};
  await arrive(page, twoAsks, {...BACK, items: []});
  // Rapid double-click at same coordinates must only answer the first question
  const box = await page.locator("#cback .rwyopt").first().boundingBox();
  await page.mouse.click(box.x + 10, box.y + 10);
  await page.mouse.click(box.x + 10, box.y + 10);
  assert.deepEqual((await posts(page, "answerPing")).map(m => m.id), ["p-1"], "second rapid click must not answer p-2");

  // Answer p-2 after guard window with delivery held in flight, then fail delivery: card must stay backed and restore with error
  await page.waitForTimeout(450);
  await page.evaluate(() => { window.__ack = false });
  await page.click("#cback .rwyopt:has-text('Yes')");
  assert.equal(await card(page), null, "card hides visually while answer is in-flight");
  const seenBefore = (await asked(page, "seen")).length;
  await page.evaluate(() => { dispatchEvent(new Event("blur")) });
  assert.equal((await asked(page, "seen")).length, seenBefore, "in-flight answer must not save seen on blur");
  await page.evaluate(() => { window.mc.answerState({id: "p-2", ws: [], q: "", text: "Yes", state: "failed", why: "offline"}) });
  assert.match(await card(page) || "", /Second\?/, "failed inline answer restores the card");

  // Dismiss, then simulate visibility-only return (no DOM focus event) and keysBack() return after >15m
  await page.click("#cback-ok");
  const lookBefore = (await asked(page, "look")).length;
  await page.evaluate(() => {
    const prev = Object.getOwnPropertyDescriptor(document, "hidden");
    try {
      ui.back.left = Date.now() - 3600e3;
      Object.defineProperty(document, "hidden", {configurable: true, get: () => false});
      document.dispatchEvent(new Event("visibilitychange"));
    } finally {
      if (prev) Object.defineProperty(document, "hidden", prev); else delete document.hidden;
    }
  });
  assert.equal((await asked(page, "look")).length, lookBefore + 1, "visibility-only return triggers look");
  await page.evaluate(() => { ui.back.left = Date.now() - 3600e3; keysBack() });
  assert.equal((await asked(page, "look")).length, lookBefore + 2, "keysBack() return triggers look without DOM focus");
});

test("coming back: parked rail clearance, 960px top-bar sync, #cback-more, stale req expiry, and native centerKey/glSetPaused", async page => {
  const parkedSnap = {ts: 2, scanned: 2, pucks: [
    puck("idle-ws", "Nothing to do", "working", "working"),
    {...puck("parked-ws", "Later", "working", "working"), parked: true},
  ]};
  // 1. Wide and narrow #park clearance + #cback-more opens #dq
  await page.setViewportSize({width: 1280, height: 800});
  const twoAsks = {...ASK, pings: [...ASK.pings, {...ASK.pings[0], id: "p-2", text: "Another?", ts: SINCE + 900}]};
  await arrive(page, twoAsks, BACK, parkedSnap);
  await page.evaluate(() => { ui.parking[parkKey(ui.snap.pucks[1])] = true; render() });
  const wide = await page.evaluate(() => ({
    park: document.getElementById("park").getBoundingClientRect().right,
    cback: document.getElementById("cback").getBoundingClientRect().left,
    cbackR: document.getElementById("cback").getBoundingClientRect().right,
    mainL: document.getElementById("main").getBoundingClientRect().left,
  }));
  assert.ok(wide.cback >= wide.park, `wide #cback (${wide.cback}) must clear #park (${wide.park})`);
  assert.ok(wide.mainL >= wide.cbackR - 1, `wide #main (${wide.mainL}) must clear #cback (${wide.cbackR})`);
  await page.click("#cback-more");
  await page.waitForSelector("#dq");
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#dq"), null);

  await page.setViewportSize({width: 800, height: 800});
  const narrow = await page.evaluate(() => ({
    park: document.getElementById("park").getBoundingClientRect().right,
    cback: document.getElementById("cback").getBoundingClientRect().left,
  }));
  assert.ok(narrow.cback >= narrow.park, `narrow #cback (${narrow.cback}) must clear #park (${narrow.park})`);

  // 2. At 970px (960–983px), toggling #cback crosses narrowBoard() (560px): topBar seg stays in sync with #main
  await page.setViewportSize({width: 970, height: 800});
  await arrive(page, QUIET, BACK, EMPTY);
  assert.equal(await page.evaluate(() => document.querySelector("#bar .seg button[data-view='overview']").disabled), true);
  assert.equal(await page.evaluate(() => document.querySelector("#bar .seg button[data-view='list']").getAttribute("aria-pressed")), "true");
  await page.click("#cback-ok");
  assert.equal(await page.evaluate(() => document.querySelector("#bar .seg button[data-view='overview']").disabled), false);
  assert.equal(await page.evaluate(() => document.querySelector("#bar .seg button[data-view='overview']").getAttribute("aria-pressed")), "true");
  await page.setViewportSize({width: 1280, height: 800});

  // 3. Expired (>60s) in-flight look is pruned inside backSeen so healthy hosts still save without marking hung host seen
  const two = {...EMPTY, halves: [{host: "local", primary: true, ts: 1800000000}, {host: "studio", primary: false, ts: 1800000000}]};
  await page.reload();
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [two, QUIET]);
  const reqs = await asked(page, "look");
  await page.evaluate(o => window.mc.tree(o), {...BACK, items: [], req: reqs[0].req});
  await page.evaluate(id => { ui.back.reqs.get(id).at -= 70e3; dispatchEvent(new Event("blur")) }, reqs[1].req);
  assert.deepEqual((await asked(page, "seen")).map(m => m.host), ["local"], "expired studio look unblocks local seen without marking studio seen");
  assert.equal(await page.evaluate(() => ui.back.reqs.size), 0, "stale request pruned");

  // 4. Native centerKey ignores chat-pane DOM blur/focus; glSetPaused handles display sleep/wake without clobbering visit
  await arrive(page, QUIET, {...BACK, items: []});
  await page.evaluate(() => window.mc.centerKey(true));
  const n0 = (await asked(page, "look")).length;
  await page.evaluate(() => { dispatchEvent(new Event("blur")); ui.back.left = ui.back.left ? ui.back.left - 3600e3 : 0; keysBack() });
  assert.equal((await asked(page, "look")).length, n0, "chat-pane blur/keysBack while Center window stays key never triggers look");
  await page.evaluate(() => { window.glSetPaused(true); ui.back.left -= 3600e3; ui.back.told = 0 });
  const s0 = (await asked(page, "seen")).length;
  await page.evaluate(s => window.mc.update({...s, ts: 99}), EMPTY);
  assert.equal((await asked(page, "seen")).length, s0, "snapshot while paused/left must not clobber visit with seen");
  await page.evaluate(() => window.glSetPaused(false));
  assert.equal((await asked(page, "look")).length, n0 + 1, "unpausing after >=15m triggers coming-back look");

  // visibilitychange while paused (even with winKey true) must not trigger look or clear ui.back.left
  const n1 = (await asked(page, "look")).length;
  await page.evaluate(() => { window.glSetPaused(true); ui.back.left -= 3600e3 });
  await page.evaluate(() => {
    const prev = Object.getOwnPropertyDescriptor(document, "hidden");
    try {
      Object.defineProperty(document, "hidden", {configurable: true, get: () => false});
      document.dispatchEvent(new Event("visibilitychange"));
    } finally {
      if (prev) Object.defineProperty(document, "hidden", prev); else delete document.hidden;
    }
  });
  assert.equal((await asked(page, "look")).length, n1, "visibilitychange while paused must not trigger look");
  assert.ok(await page.evaluate(() => ui.back.left > 0), "ui.back.left stays preserved while paused");
  // Unpausing while non-key (centerKey false) must not trigger look until centerKey(true)
  await page.evaluate(() => { window.mc.centerKey(false); window.glSetPaused(false) });
  assert.equal((await asked(page, "look")).length, n1, "unpausing while Center is non-key must not trigger look");
  assert.ok(await page.evaluate(() => ui.back.left > 0), "ui.back.left stays preserved while non-key");
  await page.evaluate(() => window.mc.centerKey(true));
  assert.equal((await asked(page, "look")).length, n1 + 1, "returning key to Center triggers look");
});

test("coming back: question replacement moves focus to safe text so Enter never answers the replacement", async page => {
  // 1. Waiting agent menu changes from Run tests? to Delete the data? with identical Yes/No option IDs
  const agentSnap = (question, menuH) => ({
    ts: 10, scanned: 10,
    pucks: [{
      ...puck("api-ws", "Ship API", "needs", "waiting"),
      path: "/w/api-ws", project: "acme/api",
      agent: {...puck("api-ws", "Ship API", "needs", "waiting").agent, since: (SINCE + 300) * 1000, last: question, menu_h: menuH},
    }],
  });
  await arrive(page, QUIET, {...BACK, items: []}, agentSnap("Run tests?", "menu-1"));
  await page.evaluate(() => {
    askState(ui.snap.pucks[0]);
    window.mc.asked({name: "api-ws", path: "/w/api-ws", kind: "menu", question: "Run tests?", options: [{key: "1", label: "Yes"}, {key: "2", label: "No"}]});
  });
  const yesBtn = page.locator("#cback .rwyopt:has-text('Yes')");
  await yesBtn.focus();
  assert.equal(await page.evaluate(() => document.activeElement?.textContent), "Yes");
  // Refresh the menu to a dangerous replacement question with the exact same button IDs
  await page.evaluate(s => {
    window.mc.update(s);
    askState(ui.snap.pucks[0]);
    window.mc.asked({name: "api-ws", path: "/w/api-ws", kind: "menu", question: "Delete the data?", options: [{key: "1", label: "Yes"}, {key: "2", label: "No"}]});
  }, agentSnap("Delete the data?", "menu-2"));
  const activeTag = await page.evaluate(() => ({tag: document.activeElement?.tagName, text: document.activeElement?.textContent}));
  assert.equal(activeTag.tag, "H2", "focus must move to safe question heading on replacement");
  assert.match(activeTag.text, /Delete the data\?/);
  await page.keyboard.press("Enter");
  assert.equal((await posts(page, "answer")).length, 0, "Enter on replaced question must not send pick 1");

  // 2. Steward head change while focus is on Confirm and keep watching
  const driftSnap = sha => ({
    ts: 11, scanned: 11,
    pucks: [{
      ...puck("steward-ws", "Auto merge", "needs", "working"),
      path: "/w/steward-ws", project: "acme/api",
      steward_drift: {kind: "head_changed", sha, ts: SINCE + 400},
    }],
  });
  await arrive(page, QUIET, {...BACK, items: []}, driftSnap("aaaa1111"));
  await page.locator("#cback .rwyopt:has-text('Confirm and keep watching')").focus();
  await page.evaluate(s => window.mc.update(s), driftSnap("bbbb2222"));
  const driftFocus = await page.evaluate(() => document.activeElement?.tagName);
  assert.equal(driftFocus, "H2", "focus must move to safe heading when Steward head changes");
  await page.keyboard.press("Enter");
  assert.equal((await posts(page, "steward")).length, 0, "Enter after Steward head change must not confirm");
});

test("coming back: dense board at 900x800 reserves readable card height above sticky Got it footer", async page => {
  await page.setViewportSize({width: 900, height: 800});
  const dense = {
    ts: 20, scanned: 20,
    pucks: Array.from({length: 100}, (_, i) => puck(`ws-${i}`, `Task ${i}`, "working", "working")),
  };
  await arrive(page, ASK, BACK, dense);
  const metrics = await page.evaluate(() => {
    const cback = document.getElementById("cback").getBoundingClientRect();
    const foot = document.querySelector("#cback footer").getBoundingClientRect();
    const h2 = document.querySelector("#cback .rwycard h2").getBoundingClientRect();
    const opt = document.querySelector("#cback .rwyopt").getBoundingClientRect();
    return {cbackH: cback.height, footH: foot.height, usableH: foot.top - cback.top, h2Vis: h2.bottom <= foot.top, optVis: opt.bottom <= foot.top};
  });
  assert.ok(metrics.cbackH >= 200, `dense board must not collapse #cback (got ${metrics.cbackH}px)`);
  assert.ok(metrics.usableH >= 150, `usable height above sticky footer must stay readable (got ${metrics.usableH}px)`);
  assert.ok(metrics.h2Vis && metrics.optVis, "question heading and first option must be readable above sticky footer");
  await page.setViewportSize({width: 1280, height: 800});
});

test("coming back: scoped Got it persists across reopen without advancing other projects, and scope refetches when truncated", async page => {
  const billingItem = {text: "billing merged", note: "Invoice fix", ws: "billing", path: "/a/billing", repo: "acme/billing", mr: "#7", key: "mr:acme/billing#7", ts: SINCE + 600, kind: "merged"};
  const secretItem = {text: "secret merged", note: "Other project", ws: "secret", path: "/b/secret", repo: "other/secret", mr: "#9", key: "mr:other/secret#9", ts: SINCE + 700, kind: "merged"};
  const reply = (req, items, more = 0, scoped = true) => ({op: "back", path: "/center", ok: true, since: SINCE, away: GONE, more, handled: 0, ...(scoped ? {scoped: true} : {}), items, req});
  await page.reload();
  await page.evaluate(() => localStorage.removeItem("backDismissed"));
  await page.evaluate(() => window.mc.paths(["/a/billing"], ["acme/billing"], []));
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [EMPTY, QUIET]);
  const looks = await asked(page, "look");
  assert.equal(looks.length, 1);
  assert.deepEqual(JSON.parse(looks[0].text), {op: "look", paths: ["/a/billing"], repos: ["acme/billing"], dirs: []});
  await page.evaluate(o => window.mc.tree(o), reply(looks[0].req, [billingItem]));
  assert.match(await card(page) || "", /billing merged/);
  await page.click("#cback-ok");
  assert.equal(await card(page), null);
  assert.equal((await asked(page, "seen")).length, 0, "scoped Got it must not advance global seen");

  // Reopen with the same billing filter: dismissed billing merge stays gone
  await page.reload();
  await page.evaluate(() => window.mc.paths(["/a/billing"], ["acme/billing"], []));
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [EMPTY, QUIET]);
  for (const m of await asked(page, "look")) await page.evaluate(o => window.mc.tree(o), reply(m.req, [billingItem]));
  assert.equal(await card(page), null, "scoped Got it must persist across close and reopen");

  // Open another project filter: its changes still show
  await page.reload();
  await page.evaluate(() => window.mc.paths(["/b/secret"], ["other/secret"], []));
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [EMPTY, QUIET]);
  for (const m of await asked(page, "look")) await page.evaluate(o => window.mc.tree(o), reply(m.req, [secretItem]));
  assert.match(await card(page) || "", /secret merged/, "other project must remain unacknowledged");

  // Unscoped truncated response (more > 0) refetches with scope when mc.paths narrows the window
  await page.reload();
  await page.evaluate(() => localStorage.removeItem("backDismissed"));
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [EMPTY, QUIET]);
  const firstLooks = await asked(page, "look");
  assert.equal(firstLooks[0].text, "look");
  await page.evaluate(o => window.mc.tree(o), reply(firstLooks[0].req, [secretItem], 2, false));
  await page.evaluate(() => window.mc.paths(["/a/billing"], ["acme/billing"], []));
  const allLooks = await asked(page, "look");
  assert.equal(allLooks.length, 2, "narrowing after a truncated look must trigger a scoped look");
  assert.deepEqual(JSON.parse(allLooks[1].text), {op: "look", paths: ["/a/billing"], repos: ["acme/billing"], dirs: []});
  await page.evaluate(o => window.mc.tree(o), reply(allLooks[1].req, [billingItem], 0, true));
  assert.match(await card(page) || "", /billing merged/, "scoped refetch surfaces in-scope item hidden past the 20-item cap");

  // Switching from scoped to All projects (including via #none-clear) invalidates stale scoped got immediately so no premature seen fires
  await page.click("#none-clear");
  assert.equal(await card(page), null, "widening scope clears stale scoped card until All-projects look returns");
  const afterClearLooks = await asked(page, "look");
  assert.equal(afterClearLooks.length, 3, "Clear filters triggers a fresh All-projects look");
  assert.equal(afterClearLooks[2].text, "look");
  assert.equal((await asked(page, "seen")).length, 0, "Clear filters must not advance global seen before All-projects look lands");
  await page.evaluate(o => window.mc.tree(o), reply(afterClearLooks[2].req, [billingItem, secretItem], 0, false));
  assert.match(await card(page) || "", /secret merged/, "All-projects look reveals other project's unread change");

  // Persisted scoped dismissal stays dismissed when reloading into All projects, while other projects still show
  await page.reload();
  await page.evaluate(() => localStorage.removeItem("backDismissed"));
  await page.evaluate(() => window.mc.paths(["/a/billing"], ["acme/billing"], []));
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [EMPTY, QUIET]);
  for (const m of await asked(page, "look")) await page.evaluate(o => window.mc.tree(o), reply(m.req, [billingItem], 0, true));
  await page.click("#cback-ok");
  await page.reload();
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [EMPTY, QUIET]);
  for (const m of await asked(page, "look")) await page.evaluate(o => window.mc.tree(o), reply(m.req, [billingItem, secretItem], 0, false));
  const reopenedAll = await card(page) || "";
  assert.match(reopenedAll, /secret merged/, "other project still shows in All projects");
  assert.ok(!reopenedAll.includes("billing merged"), "persisted scoped dismissal stays dismissed in All projects after reload");

  // Backend-scoped item matched by ADE repo name survives frontend rendering even when item.repo is the forge name and path is absent
  await page.reload();
  await page.evaluate(() => localStorage.removeItem("backDismissed"));
  await page.evaluate(() => window.mc.paths(["/w/billing/other-ws"], ["billing"], []));
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [EMPTY, QUIET]);
  for (const m of await asked(page, "look")) {
    await page.evaluate(o => window.mc.tree(o), reply(m.req, [{...billingItem, path: "/w/billing/deleted-ws", repo: "acme/billing"}], 0, true));
  }
  assert.match(await card(page) || "", /billing merged/, "backend-scoped ADE repo match is not dropped by frontend inView");

  // restoreDashState merges persisted backDismissed by timestamp when localStorage is empty or stale
  await page.reload();
  await page.evaluate(() => localStorage.removeItem("backDismissed"));
  const scopeBilling = JSON.stringify({r: ["acme/billing"], d: []});
  await page.evaluate(([sk, k1, k2]) => {
    window.mc.restoreState({v: 1, view: "overview", backDismissed: {[sk]: {at: 2000, keys: [k1]}}});
    // Older incoming state must not overwrite newer entry
    window.mc.restoreState({v: 1, view: "overview", backDismissed: {[sk]: {at: 1000, keys: [k2]}}});
  }, [scopeBilling, billingItem.key, secretItem.key]);
  const restored = await page.evaluate(() => backMem());
  assert.deepEqual(restored[scopeBilling].keys, [billingItem.key], "restoreDashState restores and preserves newer backDismissed");

  // Boundary checks: huge path list stays under Swift's 20,000-char bridge limit; huge UTF-8 dismissal cache stays under 32 KiB
  const bounds = await page.evaluate(() => {
    const hugePaths = [
      ...Array.from({length: 600}, (_, i) => `/w/worktrees/acme-billing/very-long-workspace-branch-name-${i}`),
      "/w/extra/outside-dir-ws",
    ];
    setPathFilter(hugePaths, ["acme/billing"], ["/w/worktrees/acme-billing"]);
    const lookText = backLookPayload(), lookObj = JSON.parse(lookText);
    const hugeMem = {};
    for (let s = 0; s < 30; s++) {
      hugeMem[`scope-${s}`] = {at: 1000 + s, keys: Array.from({length: 300}, (_, k) => `mr:acme/ünicode-repo-${s}#${10000 + k}`)};
    }
    const memBytes = new TextEncoder().encode(JSON.stringify(backMem(hugeMem))).length;
    return {lookLen: lookText.length, keptExtra: lookObj.paths.includes("/w/extra/outside-dir-ws"), memBytes};
  });
  assert.ok(bounds.lookLen <= 18000, `scoped look payload (${bounds.lookLen}) must stay under Swift 20,000-char bridge cap`);
  assert.equal(bounds.keptExtra, true, "extra path outside dirs must be preserved when trimming dir-covered paths");
  assert.ok(bounds.memBytes <= 32768, `backDismissed cache (${bounds.memBytes} UTF-8 bytes) must stay bounded under 32 KiB`);

  // Scoped Got it with overflow (more > 0) closes the card and keeps it closed across reload, without hiding All-projects overflow
  await page.reload();
  await page.evaluate(() => localStorage.removeItem("backDismissed"));
  await page.evaluate(() => window.mc.paths(["/a/billing"], ["acme/billing"], []));
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [EMPTY, QUIET]);
  for (const m of await asked(page, "look")) await page.evaluate(o => window.mc.tree(o), reply(m.req, [billingItem], 2, true));
  assert.match(await card(page) || "", /2 more changes/);
  await page.click("#cback-ok");
  assert.equal(await card(page), null, "scoped Got it with overflow closes card without reopening");
  await page.reload();
  await page.evaluate(() => window.mc.paths(["/a/billing"], ["acme/billing"], []));
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [EMPTY, QUIET]);
  for (const m of await asked(page, "look")) await page.evaluate(o => window.mc.tree(o), reply(m.req, [billingItem], 2, true));
  assert.equal(await card(page), null, "scoped overflow dismissal persists across reload");

  // All 20 returned items dismissed + more > 0 in All projects: card stays visible and blur must not post seen
  await page.reload();
  await page.evaluate(() => localStorage.removeItem("backDismissed"));
  await page.evaluate(([sk, k]) => localStorage.setItem("backDismissed", JSON.stringify({[sk]: {at: Date.now(), keys: [k]}})), [scopeBilling, billingItem.key]);
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [EMPTY, QUIET]);
  for (const m of await asked(page, "look")) await page.evaluate(o => window.mc.tree(o), reply(m.req, [billingItem], 1, false));
  assert.match(await card(page) || "", /1 more change/, "overflow past cap keeps card open even when all returned items were dismissed");
  await page.evaluate(() => { dispatchEvent(new Event("blur")) });
  assert.equal((await asked(page, "seen")).length, 0, "overflow past cap blocks premature seen on blur");

  // Changing only paths (same repos/dirs) invalidates pending requests from absent hosts and refetches
  await page.reload();
  await page.evaluate(() => localStorage.removeItem("backDismissed"));
  const twoHosts = {...EMPTY, halves: [{host: "local", primary: true, ts: 1}, {host: "studio", primary: false, ts: 1}]};
  await page.evaluate(() => window.mc.paths(["/a/one"], ["acme/billing"], []));
  await page.evaluate(([s, d]) => { window.mc.update(s); window.mc.decisions(d) }, [twoHosts, QUIET]);
  const oldLooks = await asked(page, "look");
  assert.equal(oldLooks.length, 2);
  // Drop studio from snapshot, then change only paths: old studio req must be cleared and ignored if it answers late
  await page.evaluate(s => window.mc.update(s), {...EMPTY, halves: [{host: "local", primary: true, ts: 2}]});
  await page.evaluate(() => window.mc.paths(["/a/two"], ["acme/billing"], []));
  const studioOldReq = oldLooks.find(m => m.host === "studio").req;
  await page.evaluate(o => window.mc.tree(o), reply(studioOldReq, [secretItem], 0, true));
  assert.equal(await card(page), null, "late old-scope response from absent host must be ignored");
});

test("coming back: dense narrow board reserves usable height and Tab scrolls focused option clear of footer", async page => {
  await page.setViewportSize({width: 900, height: 800});
  const manyPucks = [
    {...puck("parked-ws", "Later", "working", "working"), parked: true},
    ...Array.from({length: 99}, (_, i) => puck(`work-${i}`, `Task ${i}`, "working", "working")),
  ];
  const denseSnap = {ts: 10, scanned: 10, pucks: manyPucks};
  const twoChoice = {busy: false, pings: [{id: "p-dense", text: "Deploy release now?", options: ["Wait", "Deploy now"], ts: SINCE + 500, ws: [], ping: true}], approvals: []};
  const fiveChanges = {...BACK, items: Array.from({length: 5}, (_, i) => ({
    text: `ws-${i} merged`, note: `Change note ${i} with enough detail to fill height`, ws: `ws-${i}`,
    repo: `acme/repo-${i}`, mr: `#${i + 1}`, key: `mr:acme/repo-${i}#${i + 1}`, ts: SINCE + 400 + i * 20, kind: i === 0 ? "told" : "merged",
  }))};
  await arrive(page, twoChoice, fiveChanges, denseSnap);
  await page.evaluate(() => { ui.parking[parkKey(ui.snap.pucks[0])] = true; render() });

  const geom = await page.evaluate(() => {
    const cback = document.getElementById("cback").getBoundingClientRect();
    const body = document.querySelector("#cback .cback-body").getBoundingClientRect();
    const foot = document.querySelector("#cback footer").getBoundingClientRect();
    const park = document.getElementById("park").getBoundingClientRect();
    return {cbackH: cback.height, bodyH: body.height, bodyBot: body.bottom, footTop: foot.top, cbackL: cback.left, parkR: park.right};
  });
  assert.ok(geom.bodyH >= 200, `narrow dense board must reserve usable height inside #cback (got ${geom.bodyH}px)`);
  assert.ok(geom.cbackL >= geom.parkR, `#cback (${geom.cbackL}) must clear #park (${geom.parkR})`);
  assert.ok(geom.bodyBot <= geom.footTop + 1, `scroll body (${geom.bodyBot}) must end above footer (${geom.footTop})`);

  // Wheel down 145px inside the card body, verify scrollTop actually moved and stays scrolled before Tab reaches Wait
  const box = await page.locator("#cback .cback-body").boundingBox();
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.wheel(0, 145);
  await page.waitForFunction(() => document.querySelector("#cback .cback-body").scrollTop > 0);
  const scrolledBeforeFocus = await page.evaluate(() => document.querySelector("#cback .cback-body").scrollTop);
  await page.evaluate(() => document.getElementById("cback-h").focus({preventScroll: true}));
  assert.equal(await page.evaluate(() => document.querySelector("#cback .cback-body").scrollTop), scrolledBeforeFocus, "preventScroll keeps wheel offset intact before Tab");
  let hitWait = false;
  for (let i = 0; i < 10; i++) {
    await page.keyboard.press(TAB_KEY);
    const cur = await page.evaluate(() => ({
      isOpt: !!document.activeElement?.matches?.("#cback .rwyopt"),
      text: document.activeElement?.textContent || "",
      rect: document.activeElement?.getBoundingClientRect().toJSON(),
      body: document.querySelector("#cback .cback-body").getBoundingClientRect().toJSON(),
      foot: document.querySelector("#cback footer").getBoundingClientRect().toJSON(),
    }));
    if (cur.isOpt && cur.text.includes("Wait")) {
      hitWait = true;
      assert.ok(cur.rect.top >= cur.body.top - 1, `focused Wait top (${cur.rect.top}) must be inside scroll body (${cur.body.top})`);
      assert.ok(cur.rect.bottom <= cur.body.bottom + 1, `focused Wait bottom (${cur.rect.bottom}) must be inside scroll body (${cur.body.bottom})`);
      assert.ok(cur.rect.bottom <= cur.foot.top + 1, `focused Wait bottom (${cur.rect.bottom}) must sit clear above footer (${cur.foot.top})`);
      break;
    }
  }
  assert.ok(hitWait, "Tab must reach the Wait option");

  // Also check 480x760 narrow width keeps footer visible and focused control clear of footer
  await page.setViewportSize({width: 480, height: 760});
  await page.evaluate(() => { const b = document.querySelector("#cback .cback-body"); b.scrollTop = 145; document.getElementById("cback-h").focus({preventScroll: true}) });
  await page.keyboard.press(TAB_KEY);
  const narrow = await page.evaluate(() => {
    const body = document.querySelector("#cback .cback-body").getBoundingClientRect();
    const foot = document.querySelector("#cback footer").getBoundingClientRect();
    const active = document.activeElement?.getBoundingClientRect();
    return {isOpt: !!document.activeElement?.matches?.("#cback .rwyopt"), bodyH: body.height, bodyTop: body.top, bodyBot: body.bottom, footTop: foot.top, activeTop: active?.top || 0, activeBot: active?.bottom || 0};
  });
  assert.ok(narrow.isOpt, "480px Tab must land on the Wait option");
  assert.ok(narrow.bodyH >= 150, `480px narrow #cback body must stay usable (got ${narrow.bodyH}px)`);
  assert.ok(narrow.bodyBot <= narrow.footTop + 1, `480px body (${narrow.bodyBot}) must end above footer (${narrow.footTop})`);
  assert.ok(narrow.activeTop >= narrow.bodyTop - 1 && narrow.activeBot <= narrow.footTop + 1, `480px focused option (${narrow.activeTop}..${narrow.activeBot}) must sit clear of footer (${narrow.footTop})`);
  await page.setViewportSize({width: 1300, height: 900});
});

test("coming back: updating only agent.session_id invalidates choices and drafts, lands focus on question text, and Enter sends nothing", async page => {
  const waitBase = puck("ask-ws", "Pick a DB", "needs", "waiting");
  const snap1 = {ts: 10, scanned: 10, pucks: [
    {...waitBase, agent: {...waitBase.agent, session_id: "sess-1", since: (SINCE + 300) * 1000, last: "Which database should I use?"}},
  ]};
  await arrive(page, QUIET, {...BACK, items: []}, snap1);
  await page.evaluate(() => {
    askState(ui.snap.pucks[0]);
    window.mc.asked({name: "ask-ws", kind: "prompt", question: "Which database should I use?", options: [{label: "Postgres"}, {label: "SQLite"}]});
  });
  assert.ok(await page.$("#cback .rwyopt:has-text('Postgres')"), "sess-1 suggested option is rendered");

  // Type a draft, then Shift+Tab from reply input to Postgres
  await page.click("#cback .rwyreply input");
  await page.keyboard.type("Use Postgres 16");
  assert.equal(await page.inputValue("#cback .rwyreply input"), "Use Postgres 16");
  await page.keyboard.press(SHIFT_TAB_KEY);
  await page.keyboard.press(SHIFT_TAB_KEY);
  const focusedBefore = await page.evaluate(() => document.activeElement?.textContent || "");
  assert.ok(focusedBefore.includes("Postgres"), `expected focus on Postgres before session swap, got: ${focusedBefore}`);

  // Update ONLY agent.session_id (same workspace, words, and since)
  const snap2 = {ts: 11, scanned: 11, pucks: [
    {...waitBase, agent: {...waitBase.agent, session_id: "sess-2", since: (SINCE + 300) * 1000, last: "Which database should I use?"}},
  ]};
  await page.evaluate(s => window.mc.update(s), snap2);

  assert.equal(await page.$("#cback .rwyopt:has-text('Postgres')"), null, "sess-1 suggested option must be invalidated");
  assert.equal(await page.inputValue("#cback .rwyreply input"), "", "sess-1 draft must be invalidated");
  const activeAfter = await page.evaluate(() => ({
    tag: document.activeElement?.tagName,
    text: document.activeElement?.textContent || "",
    inCard: !!document.activeElement?.closest("#cback .rwycard"),
  }));
  assert.equal(activeAfter.tag, "H2", `focus must land on question text H2, got ${activeAfter.tag}`);
  assert.ok(activeAfter.inCard && activeAfter.text.includes("Which database should I use?"), "focused element must be the question text");

  // Pressing Enter must emit NO cmd: "answer"
  const answersBefore = (await posts(page, "answer")).length;
  await page.keyboard.press("Enter");
  assert.equal((await posts(page, "answer")).length, answersBefore, "Enter on question text after session swap must not emit answer");

  // Even when sess-2 also gets its own Postgres suggestion, replacing sess-2 -> sess-3 while focused on Postgres still lands on H2
  await page.evaluate(() => {
    delete ui.ask[wsKey(ui.snap.pucks[0])];
    askState(ui.snap.pucks[0]);
    window.mc.asked({name: "ask-ws", kind: "prompt", question: "Which database should I use?", options: [{label: "Postgres"}]});
  });
  await page.locator("#cback .rwyopt:has-text('Postgres')").focus();
  const snap3 = {ts: 12, scanned: 12, pucks: [
    {...waitBase, agent: {...waitBase.agent, session_id: "sess-3", since: (SINCE + 300) * 1000, last: "Which database should I use?"}},
  ]};
  await page.evaluate(s => window.mc.update(s), snap3);
  await page.keyboard.press("Enter");
  assert.equal(await page.evaluate(() => document.activeElement?.tagName), "H2");
  assert.equal((await posts(page, "answer")).length, answersBefore, "second session swap must also emit no answer");

  // Session swap while a suggestion request is in flight: late suggestion from old session must never populate new session's choices
  await page.evaluate(() => {
    delete ui.ask[wsKey(ui.snap.pucks[0])];
    askState(ui.snap.pucks[0]);
    window.mc.asked({name: "ask-ws", kind: "prompt", question: "Which database should I use?", options: [], suggest: true});
    kickSuggest(ui.snap.pucks[0]);
  });
  const snap4 = {ts: 13, scanned: 13, pucks: [
    {...waitBase, agent: {...waitBase.agent, session_id: "sess-4", since: (SINCE + 300) * 1000, last: "Which database should I use?"}},
  ]};
  await page.evaluate(s => window.mc.update(s), snap4);
  await page.evaluate(() => window.mc.asked({name: "ask-ws", kind: "prompt", question: "Which database should I use?", options: [{label: "OldDB"}]}));
  assert.equal(await page.$("#cback .rwyopt:has-text('OldDB')"), null, "late suggestion from sess-3 must not leak into #cback");
  await open(page);
  assert.equal(await page.$("#dq .dqsel .dqa .btn:has-text('OldDB')"), null, "late suggestion from sess-3 must never populate sess-4 choices");
  await page.keyboard.press("Escape");

  // Stale menu choice on session swap is also invalidated in #cback
  await page.evaluate(() => {
    delete ui.ask[wsKey(ui.snap.pucks[0])];
    askState(ui.snap.pucks[0]);
    window.mc.asked({name: "ask-ws", kind: "menu", question: "Which database should I use?", options: [{key: "1", label: "Postgres"}]});
  });
  assert.ok(await page.$("#cback .rwyopt:has-text('Postgres')"), "sess-4 menu option is rendered");
  const snap5 = {ts: 14, scanned: 14, pucks: [
    {...waitBase, agent: {...waitBase.agent, session_id: "sess-5", since: (SINCE + 300) * 1000, last: "Which database should I use?"}},
  ]};
  await page.evaluate(s => window.mc.update(s), snap5);
  assert.equal(await page.$("#cback .rwyopt:has-text('Postgres')"), null, "sess-4 menu option must be invalidated in #cback after session swap");
});

test("coming back: failed seen write keeps card open with alert and Retry until receipt confirms", async page => {
  await arrive(page, QUIET, BACK);
  await page.evaluate(() => { window.__ack = false });
  await page.click("#cback-ok");

  assert.ok(await card(page), "card must stay visible until seen receipt arrives");
  assert.equal(await page.textContent("#cback-ok"), "Saving…");
  assert.equal(await page.isDisabled("#cback-ok"), true);
  const firstSeen = (await asked(page, "seen")).at(-1);
  assert.ok(firstSeen, "Got it sent seen RPC");

  // Deliver ENOSPC error from real dash.py tree back /center seen write
  await page.evaluate(req => window.mc.tree({op: "back", path: "/center", req, error: "[Errno 28] No space left on device"}), firstSeen.req);
  assert.ok(await card(page), "card must stay visible after failed seen write");
  assert.match(await page.textContent("#cback [role='alert']") || "", /No space left on device/, "error alert must explain failure");
  assert.equal(await page.textContent("#cback-ok"), "Retry");
  assert.equal(await page.isDisabled("#cback-ok"), false);

  const seenCount = (await asked(page, "seen")).length;
  await page.evaluate(() => { dispatchEvent(new Event("blur")) });
  assert.equal((await asked(page, "seen")).length, seenCount, "blur must not fire background seen while card is still open");

  // Retry succeeds -> card closes and stays gone
  await page.click("#cback-ok");
  const retrySeen = (await asked(page, "seen")).at(-1);
  assert.notEqual(retrySeen.req, firstSeen.req, "Retry sends a new seen request");
  await page.evaluate(([req, now]) => window.mc.tree({op: "back", path: "/center", req, ok: true, since: now, away: 0, items: [], more: 0, handled: 0}), [retrySeen.req, SINCE + GONE]);
  assert.equal(await card(page), null, "card closes once seen receipt confirms ok");

  // Multi-host partial failure: local succeeds, studio fails -> only studio remains and is retried
  const two = {...EMPTY, halves: [{host: "local", ts: 1800000000}, {host: "studio", ts: 1800000000}]};
  await arrive(page, QUIET, {local: {...BACK, items: [BACK.items[1]]}, studio: {...BACK, items: [BACK.items[0]]}}, two);
  await page.evaluate(() => { window.__ack = false });
  await page.click("#cback-ok");
  const seenBoth = (await asked(page, "seen")).slice(-2);
  assert.deepEqual(seenBoth.map(m => m.host), ["local", "studio"]);
  await page.evaluate(([req, now]) => window.mc.tree({op: "back", path: "/center", req, ok: true, since: now, away: 0, items: [], more: 0, handled: 0}), [seenBoth[0].req, SINCE + GONE]);
  await page.evaluate(req => window.mc.tree({op: "back", path: "/center", req, error: "disk full"}), seenBoth[1].req);
  const partialTxt = await card(page) || "";
  assert.ok(partialTxt.includes("billing merged") && !partialTxt.includes("search-index merged"), "only failed host's items remain");
  assert.match(await page.textContent("#cback [role='alert']") || "", /disk full/);
  await page.click("#cback-ok");
  const retryOnly = (await asked(page, "seen")).at(-1);
  assert.equal(retryOnly.host, "studio", "Retry only resends seen to failed host");
  await page.evaluate(([req, now]) => window.mc.tree({op: "back", path: "/center", req, ok: true, since: now, away: 0, items: [], more: 0, handled: 0}), [retryOnly.req, SINCE + GONE]);
  assert.equal(await card(page), null, "card closes after studio retry succeeds");

  // Regression checks: malformed ok:"false", timeout expiry + ignored late receipt, keyboard Retry focus with question card, failed return look recovery, and background seen throttle preservation
  await arrive(page, ASK, BACK);
  await page.evaluate(() => { window.__ack = false });
  await page.locator("#cback-ok").focus();
  await page.keyboard.press("Enter");
  const malformedSeen = (await asked(page, "seen")).at(-1);
  await page.evaluate(req => window.mc.tree({op: "back", path: "/center", req, ok: "false"}), malformedSeen.req);
  assert.ok(await card(page), "truthy string ok:'false' must not dismiss the card");
  assert.equal(await page.evaluate(() => document.activeElement?.id), "cback-ok", "keyboard Got it with a question card restores focus to Retry on failure");

  await page.keyboard.press("Enter");
  const hungSeen = (await asked(page, "seen")).at(-1);
  assert.equal(await page.textContent("#cback-ok"), "Saving…");
  await page.evaluate(req => { ui.back.reqs.get(req).at -= 65e3; render() }, hungSeen.req);
  assert.match(await page.textContent("#cback [role='alert']") || "", /No response when saving your last visit/);
  assert.equal(await page.textContent("#cback-ok"), "Retry");
  assert.equal(await page.isDisabled("#cback-ok"), false);
  await page.evaluate(([req, now]) => window.mc.tree({op: "back", path: "/center", req, ok: true, since: now, away: 0, items: [], more: 0, handled: 0}), [hungSeen.req, SINCE + GONE]);
  assert.ok(await card(page), "late receipt from expired seen request must not close card");

  await page.evaluate(() => { ui.back.left = Date.now() - 3600e3; backArrived() });
  const failedLook = (await asked(page, "look")).at(-1);
  await page.evaluate(req => window.mc.tree({op: "back", path: "/center", req, error: "offline"}), failedLook.req);
  const looksBeforeRetry = (await asked(page, "look")).length;
  await page.click("#cback-ok");
  assert.ok(await card(page), "Got it with no ready hosts must keep card open until look completes");
  assert.match(await page.textContent("#cback [role='alert']") || "", /Still checking what changed/);
  assert.equal((await asked(page, "look")).length, looksBeforeRetry + 1, "Retry after failed return look re-issues look");

  const freshLook = (await asked(page, "look")).at(-1);
  await page.evaluate(([req, b]) => window.mc.tree({...b, req}), [freshLook.req, {...BACK, items: []}]);
  assert.equal(await page.$("#cback [role='alert']"), null, "successful retried look clears the temporary checking alert");
  await page.evaluate(() => { window.__ack = true });
  await page.click("#cback-ok");
  assert.equal(await card(page), null);
  await page.evaluate(() => { window.__ack = false; ui.back.told = 0; dispatchEvent(new Event("blur")) });
  const bgSeen = (await asked(page, "seen")).at(-1);
  const bgCountBefore = (await asked(page, "seen")).length;
  await page.evaluate(req => window.mc.tree({op: "back", path: "/center", req, error: "disk full"}), bgSeen.req);
  await page.evaluate(s => { ui.back.left = 0; window.mc.update({...s, ts: 77}) }, EMPTY);
  assert.equal((await asked(page, "seen")).length, bgCountBefore, "failed background seen must preserve throttle and not spam on next snapshot");
});

(async () => {
  const browser = await launchBrowser();
  let failed = 0;
  for (const t of tests) {
    const page = await boot(browser);
    try { await t.fn(page); assert.deepEqual(page._errs, [], "page errors: " + page._errs.join("; ")); console.log("ok  ", t.name) }
    catch (e) { failed++; console.log("FAIL", t.name, "\n    ", e.message.split("\n").join("\n     ")) }
    await page._ctx.close();
  }
  await browser.close();
  console.log(`${tests.length - failed}/${tests.length} passed`);
  process.exit(failed ? 1 : 0);
})();
