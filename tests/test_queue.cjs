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

test("workspaces without an agent still show Steward drift and ready MRs; parked ones stay out", async page => {
  await page.evaluate(snap => {
    window.mc.decisions({pings: [], approvals: [], busy: false});
    const noAg = {state: "none", type: "", last: "", since: 0, task: "", tool: "", input: ""};
    window.mc.update({ts: 2, scanned: 2, pucks: [
      {...snap.pucks[1], name: "drift-no-agent", agent: noAg},
      {...snap.pucks[2], name: "land-no-agent", agent: noAg},
      {...snap.pucks[2], name: "parked-land", agent: noAg},
    ]});
    ui.parking["parked-land"] = true;
    render();
  }, SNAP);
  assert.equal(await page.textContent(".dqbtn .badge"), "2");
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
  assert.equal(await page.textContent(".dqbtn .badge"), "3", "badge counts banner, desk, and legacy pings — never board");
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
  assert.equal(await page.textContent(".dqbtn .badge"), "2", "fallback badge counts banner + desk and excludes board");
  await page.click(".dqbtn");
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
