// Headless checks for dashboard.html's Decision Queue (⌘⇧U): the five gates in one list, keyboard triage, the armed merge, Inbox zero.
//
//   NODE_PATH=…/node_modules node tests/test_queue.cjs
//
// The browser is $CHROME, else the newest Playwright headless shell under ~/.cache/ms-playwright.
const path = require("path"), assert = require("assert");
const { launchBrowser } = require("./js_harness.cjs");

const PAGE = "file://" + path.join(__dirname, "../app/", "dashboard.html");
const puck = (name, goal, state, agent = "idle") => ({name, path: "/w/" + name, project: "acme/widgets", goal, state, why: "", progress: 0, steps: [], step_index: 0,
  step: "freeform", owner: "parked", hidden: false, action: "", changed: null, agent: {state: agent, type: "claude", last: agent === "waiting" ? "Which database should I use?" : "", since: 1700000000000, task: "", tool: "", input: ""},
  mr: null, branch: "b-" + name, puck: null, sig: name + state + agent, built: true});
const MR = iid => ({iid, ref: "!" + iid, state: "opened", title: "Ship " + iid, target_branch: "main", web_url: "https://gitlab.example/" + iid});
const SNAP = {ts: 1, scanned: 1, pucks: [
  puck("ask-ws", "Pick a DB", "needs", "waiting"),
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
  const page = await browser.newPage({viewport: {width: 1300, height: 900}});
  await page.addInitScript(() => {
    if (!sessionStorage.getItem("dq-booted")) { localStorage.clear(); sessionStorage.setItem("dq-booted", "1") }  // a reload keeps what the page stored
    window.__posts = [];
    window.webkit = {messageHandlers: {mc: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}};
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

test("⌘⇧U opens one queue with all five gates, grouped by urgency; the bell's badge counts what's actionable", async page => {
  assert.equal(await page.textContent(".dqbtn .badge"), "5", "info pings don't count: 1 question, 1 approval, 1 agent, 1 drift, 1 merge");
  assert.equal(await page.$("#dq"), null);
  await open(page);
  assert.deepEqual((await rows(page)).map(r => [r.tier, r.key]), [
    ["ask", "a:11111111-2222-3333-4444-555555555555"], ["ask", "q:p-q"],  // oldest first within a tier
    ["agent", "w:ask-ws"], ["drift", "d:drift-ws"], ["land", "m:land-ws"], ["info", "q:p-i"]]);
  assert.deepEqual(await page.$$eval("#dq .dqgrp h3", es => es.map(e => e.firstChild.textContent)),
    ["Questions and approvals", "Agents waiting", "Steward paused", "Ready to merge or sign off", "For your information"]);
  assert.equal(await page.locator("#dq .dqb").count(), 1, "only the selected item is expanded");
  assert.equal((await sel(page)).key, "a:11111111-2222-3333-4444-555555555555");
  assert.equal(await page.getAttribute(".dqbtn", "aria-pressed"), "true");
  assert.equal(await page.$eval("#dq .dqrow[data-key='q:p-i'] .dqg", e => e.style.color), "", "an informational ping stays neutral");
  assert.match(await page.$eval("#dq .dqrow[data-key='m:land-ws'] .dqg", e => e.style.color), /yellow/);
});

test("j/k and the arrows step through; Esc closes and the badge button opens it too", async page => {
  await open(page);
  await page.keyboard.press("j"); assert.equal((await sel(page)).key, "q:p-q");
  await page.keyboard.press("ArrowDown"); assert.equal((await sel(page)).key, "w:ask-ws");
  await page.keyboard.press("k"); await page.keyboard.press("ArrowUp"); await page.keyboard.press("k");
  assert.equal((await sel(page)).key, "a:11111111-2222-3333-4444-555555555555", "clamped at the top");
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#dq"), null);
  await page.click(".dqbtn");
  assert.ok(await page.$("#dq"), "the bell opens the queue");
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
  assert.equal(await page.textContent(".dqbtn .badge"), "4", "a reload keeps the snooze");
  await open(page);
  assert.equal(await page.$("#dq .dqrow[data-key='q:p-q']"), null);
  await page.keyboard.press("j");  // the waiting agent
  await page.keyboard.press("b");
  assert.deepEqual((await posts(page, "basement")).map(m => m.path), ["/w/ask-ws"]);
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

test("Inbox zero: a calm empty state once everything is resolved", async page => {
  await page.evaluate(() => { window.mc.decisions({pings: [], approvals: [], busy: false}); window.mc.update({ts: 2, scanned: 2, pucks: []}) });
  assert.equal(await page.$(".dqbtn .badge"), null);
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

(async () => {
  const browser = await launchBrowser();
  let failed = 0;
  for (const t of tests) {
    const page = await boot(browser);
    try { await t.fn(page); assert.deepEqual(page._errs, [], "page errors: " + page._errs.join("; ")); console.log("ok  ", t.name) }
    catch (e) { failed++; console.log("FAIL", t.name, "\n    ", e.message.split("\n").join("\n     ")) }
    await page.close();
  }
  await browser.close();
  console.log(`${tests.length - failed}/${tests.length} passed`);
  process.exit(failed ? 1 : 0);
})();
