// Headless checks for dashboard.html: no New task sheet (Chief starts tasks), the console opening only when asked, the hover card.
//
//   npm i playwright-core          (anywhere; point NODE_PATH at its node_modules)
//   NODE_PATH=…/node_modules node tests/test_dashboard.cjs
//
// The browser is $CHROME, else the newest Playwright headless shell under ~/.cache/ms-playwright.
const fs = require("fs"), path = require("path"), os = require("os"), assert = require("assert");
const { launchBrowser, ENGINE, chromium, browserPath, shard, strayNull } = require("./js_harness.cjs");

const PAGE = "file://" + path.join(__dirname, "../app/", "dashboard.html");
// Playwright WebKit doesn't intercept file:// subresources via page.route(), so stage terminal.html + ghostty-web.js side by side.
const TERM_DIR = fs.mkdtempSync(path.join(os.tmpdir(), "dash-term-"));
fs.copyFileSync(path.join(__dirname, "../app/", "terminal.html"), path.join(TERM_DIR, "terminal.html"));
fs.copyFileSync(path.join(__dirname, "../app/", "vendor", "ghostty-web.js"), path.join(TERM_DIR, "ghostty-web.js"));
const TERM_PAGE = "file://" + path.join(TERM_DIR, "terminal.html");
const puck = (name, goal, state) => ({name, path: "/w/" + name, project: "acme/widgets", goal, state: state === "waiting" ? "needs" : "working", why: "",
  progress: 0, steps: [], step_index: 0, step: "freeform", owner: "parked", hidden: false, action: "", changed: null,
  agent: {state, type: "claude", last: state === "waiting" ? "Which one?" : "", since: 1700000000000, task: "", tool: "", input: ""},
  mr: null, branch: "b-" + name, puck: null, sig: name + state, built: true});
const SNAP = {ts: 1, scanned: 1, pucks: [puck("plan-a", "Alpha", "waiting"), puck("plan-b", "Beta", "working")]};

const tests = [];
const test = (name, fn) => tests.push({name, fn});

async function boot(browser, store = {}){
  const page = await browser.newPage({viewport: {width: 1300, height: 900}});
  await page.addInitScript(strayNull);
  await page.addInitScript(store => {
    for (const [k, v] of Object.entries(store)) localStorage.setItem(k, v);
    window.__posts = [];
    window.webkit = {messageHandlers: {mc: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}};
  }, store);
  const errs = []; page.on("pageerror", e => errs.push(e.message)); page._errs = errs;
  await page.goto(PAGE);
  await page.evaluate(s => window.mc.update(s), SNAP);
  return page;
}
const posts = (page, cmd) => page.evaluate(c => window.__posts.filter(m => m.cmd === c), cmd);
function failedSnapshot(){
  const snap = structuredClone(SNAP), p = snap.pucks[0];
  Object.assign(p, {step:"ci_green", steps:["ci_green", "threads"], suggest_key:"ci", advice:"",
    mr:{iid:7, state:"opened", pipeline:"failed", pipeline_url:"https://ci.example/job", sha:"abc", target_branch:"main", approvals_required:1}});
  p.agent.state = "idle";
  return snap;
}
async function nextFactsRequest(page, snap, prev){
  // A thread count change refreshes facts without changing the CI target.
  const mr = snap.pucks[0].mr;
  mr.threads = (mr.threads || 0) + 1;
  await page.evaluate(s => mc.update(s), snap);
  const call = (await posts(page, "page")).at(-1);
  assert.ok(call.quick && call.req !== prev);
  return call.req;
}
test("failed CI: a split verdict expires the click and matching facts restore only the button", async page => {
  const snap = failedSnapshot(), {req, retry} = await retryFromPage(page, snap);
  const puck = snap.pucks[0];
  const facts = (req, mr_live) => page.evaluate(({req, puck, mr_live}) => {
    mc.page({name:puck.name, req, facts:{history:[], puck, mr_live}});
  }, {req, puck, mr_live});
  await facts(req, {pipeline_url:"https://ci.example/other"});
  const update = await nextFactsRequest(page, snap, req);
  await facts(update, {pipeline:"failed"});
  assert.equal(await page.$("#wp-next"), null);
  await facts(await nextFactsRequest(page, snap, update), {pipeline:"failed", pipeline_url:puck.mr.pipeline_url});
  assert.ok(await page.$("#wp-next"));
  await page.evaluate(t => mc.suggest({name:"plan-a", key:"ci", prompt:"Expired"}, t), retry);
  assert.deepEqual(await posts(page, "run"), []);
});

test("failed CI: a newer live failure blocks the old retry until the board catches up", async page => {
  const snap = failedSnapshot(), {req, retry} = await retryFromPage(page, snap);
  const puck = snap.pucks[0], url = "https://ci.example/next";
  await page.evaluate(({req, puck, url}) => {
    mc.page({name:puck.name, req, facts:{history:[], puck, mr_live:{pipeline:"failed", pipeline_url:url, jobs:[{status:"failed"}]}}});
  }, {req, puck, url});
  await page.evaluate(({req, retry, puck}) => {
    mc.page({name:puck.name, req, facts:{history:[], puck, mr_live:{pipeline:"failed"}}});
    mc.suggest({name:puck.name, key:"ci", prompt:"Old fix"}, retry);
  }, {req:await nextFactsRequest(page, snap, req), retry, puck});
  assert.deepEqual(await posts(page, "run"), []);
  assert.equal(await page.getAttribute("#ci-link", "href"), url);
  assert.match(await page.textContent(".facts"), /1 failed/);
  assert.equal(await page.$("#wp-next"), null);
  puck.mr.pipeline_url = url;
  puck.suggest_key = "new";
  await page.evaluate(s => mc.update(s), snap);
  assert.ok(await page.$("#wp-next"));
});

test("failed CI: a passive reply during a newer live failure isn't recorded as an expired click", async page => {
  const snap = failedSnapshot(), puck = snap.pucks[0], url = "https://ci.example/next";
  await page.evaluate(s => mc.update(s), snap);
  await page.click(".cell[data-name='plan-a']");
  const req = (await posts(page, "page")).at(-1).req;
  await page.evaluate(({req, puck, url}) => {
    mc.page({name:puck.name, req, facts:{history:[], puck, mr_live:{pipeline:"failed", pipeline_url:url, jobs:[{status:"failed"}]}}});
    mc.suggest({name:puck.name, key:"ci", label:"Fix lint", prompt:"Old fix."}, "");  // another window's or the queue's ask, not a click here
  }, {req, puck, url});
  assert.equal(await page.$("#wp-next"), null);
  puck.mr.pipeline_url = url;  // the board catches up: same jobs fail on the same head, so the key stays
  await page.evaluate(s => mc.update(s), snap);
  assert.equal(await page.textContent("#wp-next"), "Preparing fix prompt");
  const asks = await posts(page, "suggest");
  assert.ok(asks.length && !asks.at(-1).retry, "a fresh passive ask replaces the one that answered under the old pipeline");
  await page.evaluate(() => mc.suggest({name:"plan-a", key:"ci", label:"Fix lint", prompt:"Fix lint."}, ""));
  assert.equal(await page.textContent("#wp-next"), "Fix lint");
  assert.deepEqual(await posts(page, "run"), []);
});

test("failed CI: passive replies under a newer live failure don't make the open card ask again", async page => {
  const snap = failedSnapshot(), puck = snap.pucks[0], url = "https://ci.example/next";
  puck.advice = null;  // no rule for this step: the card's recommendation waits on the suggestion
  await page.evaluate(s => mc.update(s), snap);
  await page.click(".cell[data-name='plan-a']");
  const req = (await posts(page, "page")).at(-1).req;
  await page.evaluate(({req, puck, url}) => {
    mc.page({name:puck.name, req, facts:{history:[], puck, mr_live:{pipeline:"failed", pipeline_url:url, jobs:[{status:"failed"}]}}});
  }, {req, puck, url});
  await page.click("#bar .back");
  await page.hover(".cell[data-name='plan-a']");
  await page.waitForSelector("#hcard[data-name='plan-a']");
  const replies = await page.evaluate(() => {
    const asks = () => window.__posts.filter(m => m.cmd === "suggest").length, before = asks(), card = document.getElementById("hcard");
    for (let i = 0; i < 3; i++) mc.suggest({name:"plan-a", key:"ci", label:"Fix lint", prompt:"Old fix."}, "");  // the queue's or another window's asks
    return {before, after: asks(), open: card.isConnected};
  });
  assert.ok(replies.open, "the card stayed open through the replies");
  assert.equal(replies.after, replies.before, "a superseded pipeline's replies never re-ask Chief");
  assert.deepEqual(await posts(page, "run"), []);
  puck.mr.pipeline_url = url;  // the board catches up: asks again once
  await page.evaluate(s => mc.update(s), snap);
  assert.equal((await posts(page, "suggest")).length, replies.after + 1);
});

test("failed CI: hover recovers a timed-out agent recheck after Back", async page => {
  const snap = failedSnapshot(), {req} = await retryFromPage(page, snap), puck = snap.pucks[0];
  await page.evaluate(({req, puck}) => {
    puck.agent.state = "working";
    mc.page({name:puck.name, req, facts:{history:[], puck}});
    mc.heartbeat({ts:2});
  }, {req, puck});
  const check = (await posts(page, "page")).at(-1).req;
  assert.notEqual(check, req);
  await page.click("#bar .back");
  await page.evaluate(req => mc.page({name:"plan-a", req, error:"Timeout"}), check);
  await page.hover(".cell[data-name='plan-a']");
  await page.waitForSelector("#hcard");
  const again = (await posts(page, "page")).at(-1);
  assert.ok(again.quick && again.req !== check);
  assert.equal(await page.$("#hcard .nx"), null);
  await page.evaluate(({req, puck}) => mc.page({name:puck.name, req, facts:{history:[], puck}}), {req:again.req, puck});
  assert.ok(await page.$("#hcard .nx"));
});

test("failed CI: hover recovers an agent recheck that failed before Back", async page => {
  const snap = failedSnapshot(), {req} = await retryFromPage(page, snap), puck = snap.pucks[0];
  await page.evaluate(({req, puck}) => {
    const fresh = structuredClone(puck);
    fresh.agent.state = "working";
    mc.page({name:puck.name, req, facts:{history:[], puck:fresh}});
    mc.heartbeat({ts:2});
  }, {req, puck});
  const check = (await posts(page, "page")).at(-1).req;
  assert.notEqual(check, req);
  await page.evaluate(req => mc.page({name:"plan-a", req, error:"Timeout"}), check);  // the page is still open
  await page.click("#bar .back");
  await page.hover(".cell[data-name='plan-a']");
  await page.waitForSelector("#hcard");
  const again = (await posts(page, "page")).at(-1);
  assert.ok(again.quick && again.req !== check, "the hover asks again");
  await page.evaluate(({req, puck}) => mc.page({name:puck.name, req, facts:{history:[], puck}}), {req:again.req, puck});
  assert.ok(await page.$("#hcard .nx"));
  assert.deepEqual(await posts(page, "run"), []);
});

test("failed CI: a hover recheck answered for an older board is dropped and the next hover asks again", async page => {
  const snap = failedSnapshot(), {req} = await retryFromPage(page, snap), puck = snap.pucks[0];
  const old = structuredClone(puck);
  await page.evaluate(({req, puck}) => {
    const fresh = structuredClone(puck);
    fresh.agent.state = "working";
    mc.page({name:puck.name, req, facts:{history:[], puck:fresh}});
  }, {req, puck});
  await page.click("#bar .back");
  await page.hover(".cell[data-name='plan-a']");
  await page.waitForSelector("#hcard");
  const first = (await posts(page, "page")).at(-1);
  assert.ok(first.quick && first.req !== req);
  puck.suggest_key = "k2";  // the board moves on while the recheck is out
  await page.evaluate(s => mc.update(s), snap);
  await page.evaluate(({req, old}) => mc.page({name:old.name, req, facts:{history:[], puck:old}}), {req:first.req, old});
  await page.mouse.move(5, 5);
  await page.waitForSelector("#hcard", {state:"detached"});
  await page.hover(".cell[data-name='plan-a']");
  await page.waitForSelector("#hcard");
  const again = (await posts(page, "page")).at(-1);
  assert.ok(again.quick && again.req !== first.req, "the old board's answer leaves the hover free to ask again");
  await page.evaluate(({req, puck}) => mc.page({name:puck.name, req, facts:{history:[], puck}}), {req:again.req, puck});
  assert.ok(await page.$("#hcard .nx"));
  assert.deepEqual(await posts(page, "run"), []);
});

for (const [stale, late] of [[false, false], [true, false], [false, true]]) test("failed CI: a retry that fails after a brief agent turn shows the expiry and asks nothing more"
    + (stale ? ", across a tick that greys the last prompt" : late ? ", after the recheck clears the turn" : ""), async page => {
  const snap = failedSnapshot(), puck = snap.pucks[0];
  if (stale) puck.suggestion_stale = {label:"Fix CI", prompt:"Old fix."};  // dash.py: a cached prompt for an earlier key
  const {req, retry} = await retryFromPage(page, snap);
  await page.evaluate(({req, puck}) => {
    const fresh = structuredClone(puck);
    fresh.agent.state = "working";
    mc.page({name:puck.name, req, facts:{history:[], puck:fresh}});
  }, {req, puck});
  const asks = (await posts(page, "suggest")).length;
  const fail = () => page.evaluate(retry => mc.suggest({name:"plan-a", key:"ci", error:"Timeout"}, retry), retry);
  if (!stale && !late) await fail();
  await page.evaluate(() => mc.heartbeat({ts:2}));  // the tick also starts the recheck
  if (stale) await fail();
  const check = (await posts(page, "page")).at(-1).req;
  await page.evaluate(({req, puck}) => mc.page({name:puck.name, req, facts:{history:[], puck}}), {req:check, puck});
  if (late) await fail();  // the model call outlasts the quick facts check
  assert.equal(await page.textContent("#wp-next"), "Retry Fix CI");
  // Once the recheck clears the turn, the late answer is current: it shows as itself and still asks nothing.
  if (!late) assert.equal(await page.getAttribute("#wp-next", "title"), "Fix CI request expired");
  assert.equal((await posts(page, "suggest")).length, asks, "no ask nobody clicked for");
  assert.deepEqual(await posts(page, "run"), []);
});

test("failed CI: a second brief agent turn on the same failure gets its own fresh check", async page => {
  const snap = failedSnapshot(), {req} = await retryFromPage(page, snap), puck = snap.pucks[0];
  const working = req => page.evaluate(({req, puck}) => {
    const fresh = structuredClone(puck);
    fresh.agent.state = "working";
    mc.page({name:puck.name, req, facts:{history:[], puck:fresh}});
    mc.heartbeat({ts:Date.now()});
  }, {req, puck});
  await working(req);
  const first = (await posts(page, "page")).at(-1).req;
  assert.notEqual(first, req);
  await page.evaluate(({req, puck}) => mc.page({name:puck.name, req, facts:{history:[], puck}}), {req:first, puck});  // idle again: agrees with the board
  const next = await nextFactsRequest(page, snap, first);
  await working(next);
  const second = (await posts(page, "page")).at(-1);
  assert.ok(second.quick && second.req !== next, "the second turn is checked too");
  assert.deepEqual(await posts(page, "run"), []);
});

for (const started of [false, true]) {
  test("failed CI: Back " + (started ? "during" : "before") + " a transient agent recheck restores the card only after fresh facts", async page => {
    const snap = failedSnapshot(), {req, retry} = await retryFromPage(page, snap);
    const puck = snap.pucks[0];
    await page.evaluate(({req, puck}) => {
      puck.agent.state = "working";
      mc.page({name:puck.name, req, facts:{history:[], puck}});
    }, {req, puck});
    if (started) await page.evaluate(() => mc.heartbeat({ts:2}));
    await page.click("#bar .back");
    await page.hover(".cell[data-name='plan-a']");
    await page.waitForSelector("#hcard");
    assert.equal(await page.$("#hcard .nx"), null);
    const calls = await posts(page, "page");
    assert.equal(calls.length, 2);
    assert.ok(calls[1].quick && calls[1].req !== req);
    await page.evaluate(({req, puck, retry}) => {
      mc.page({name:puck.name, req, facts:{history:[], puck}});
      mc.suggest({name:puck.name, key:"ci", label:"Fix lint", prompt:"Fix lint."}, retry);
    }, {req:calls[1].req, puck, retry});
    assert.deepEqual(await posts(page, "run"), []);
    assert.equal(await cardNext(page), "Fix lint");
    await page.click("#hcard .nx");
    assert.equal((await posts(page, "run")).length, 1);
  });
}

test("failed CI: newer pipeline URL on the same head updates links but cancels the old retry", async page => {
  const snap = failedSnapshot(), {req, retry} = await retryFromPage(page, snap);
  const puck = snap.pucks[0], url = puck.mr.pipeline_url = "https://ci.example/new";
  await page.evaluate(({req, retry, puck}) => {
    mc.page({name:puck.name, req, facts:{history:[], mr_live:{pipeline:"success"}}});
    mc.page({name:puck.name, req, facts:{history:[], puck, mr_live:{pipeline_url:puck.mr.pipeline_url}}});
    mc.suggest({name:puck.name, key:"ci", prompt:"Old fix"}, retry);
  }, {req, retry, puck});
  assert.equal(await page.getAttribute("#ci-link", "href"), url);
  assert.match(await page.textContent(".facts"), /failed/i);
  assert.ok(await page.locator('a[href="https://ci.example/new"]').count() >= 2);
  assert.deepEqual(await posts(page, "run"), []);
});

test("failed CI: a brief agent turn between board ticks gets a single fresh check", async page => {
  const snap = failedSnapshot(), {req, retry} = await retryFromPage(page, snap);
  await page.evaluate(({snap, req}) => {
    const puck = structuredClone(snap.pucks[0]);
    puck.agent.state = "working";
    mc.page({name:puck.name, req, facts:{history:[], puck}});
    mc.heartbeat({ts:2});
    mc.heartbeat({ts:3});
  }, {snap, req});
  const calls = await posts(page, "page");
  assert.equal(calls.length, 2);
  assert.ok(calls[1].quick);
  await page.evaluate(({puck, req, retry}) => {
    mc.page({name:puck.name, req, facts:{history:[], puck}});
    mc.suggest({name:puck.name, key:"ci", prompt:"Old fix"}, retry);
  }, {puck:snap.pucks[0], req:calls[1].req, retry});
  assert.ok(await page.$("#wp-next"));
  assert.deepEqual(await posts(page, "run"), []);
});

test("failed CI: retiring the only move never exposes an inert suggestion for a different step", async page => {
  const snap = failedSnapshot(), p = snap.pucks[0];
  Object.assign(p, {state:"raised", step:"threads", moves:[{kind:"ci", prompt:"Fix."}]});
  await page.evaluate(s => mc.update(s), snap);
  await page.click(".cell[data-name='plan-a']");
  const req = (await posts(page, "page")).at(-1).req;
  await page.evaluate(req => mc.page({name:"plan-a", req, facts:{history:[], mr_live:{pipeline:"success"}}}), req);
  await page.click("#bar .back");
  await page.hover(".cell[data-name='plan-a']");
  await page.waitForSelector("#hcard");
  assert.equal(await page.$("#hcard .nx, #hcard .mv"), null);
});

test("failed CI: a retry displaced by another window can be tried again", async page => {
  const {retry} = await retryFromPage(page, failedSnapshot());
  await page.evaluate(old => mc.suggest({name:"plan-a", key:"ci", error:"Timeout"}, "other", [old]), retry);
  assert.equal(await page.textContent("#wp-next"), "Retry Fix CI");
  await page.click("#wp-next");
  const next = (await posts(page, "suggest")).at(-1).retry;
  assert.ok(next && next !== retry);
  assert.deepEqual(await posts(page, "run"), []);
});

test("failed CI: a failed answer while absent allows another request on return", async page => {
  const snap = failedSnapshot();
  await page.evaluate(s => mc.update(s), snap);
  await page.hover(".cell[data-name='plan-a']");
  assert.equal(await cardNext(page), "Preparing fix prompt");
  await page.mouse.move(0, 0);
  await page.evaluate(s => {
    mc.update({...s, pucks:s.pucks.slice(1)});
    mc.suggest({name:"plan-a", key:"ci", error:"Timeout"}, "");
    mc.update(s);
  }, snap);
  await page.hover(".cell[data-name='plan-a']");
  assert.equal(await cardNext(page), "Preparing fix prompt");
  assert.equal((await posts(page, "suggest")).filter(m => m.name === "plan-a").length, 2);
});

test("failed CI: page facts with reordered move fields keep the configured fix", async page => {
  const snap = failedSnapshot(), p = snap.pucks[0];
  p.moves = [{kind:"ci", prompt:"Run repo checks."}];
  await page.evaluate(s => mc.update(s), snap);
  await page.click(".cell[data-name='plan-a']");
  const req = (await posts(page, "page")).at(-1).req;
  p.moves = [{prompt:"Run repo checks.", kind:"ci"}];
  await page.evaluate(({req,p}) => mc.page({name:p.name, req, facts:{history:[], puck:p, mr_live:{pipeline:"failed"}}}), {req,p});
  assert.equal(await page.locator("#bar button:has-text('Fix CI')").count(), 1);
  await page.click("#bar button:has-text('Fix CI')");
  assert.equal((await posts(page, "run")).at(-1).prompt, "Run repo checks.");
});

test("failed CI: snapshot actions work during slow facts and prompt, enrichment keeps focus", async page => {
  const snap = failedSnapshot();
  await page.evaluate(s => mc.update(s), snap);
  await page.hover(".cell[data-name='plan-a']");
  assert.equal(await cardNext(page), "Preparing fix prompt");
  await page.getByText("View diff", {exact:true}).click();
  assert.equal((await posts(page, "tree")).at(-1).op, "diff");
  assert.equal(await page.getAttribute("#ci-link", "href"), "https://ci.example/job");
  await page.click("#bar button:has-text('Basement')");
  assert.equal((await posts(page, "basement")).at(-1).path, "/w/plan-a");
  await page.focus("#wp-tab-overview");
  await page.waitForTimeout(10000);
  assert.equal((await posts(page, "suggest")).length, 1);
  const reqs = await posts(page, "page");
  assert.equal(reqs.length, 1);
  await page.evaluate(req => mc.page({name:"plan-a", req, facts:{history:[]}}), reqs[0].req);
  await page.evaluate(() => mc.suggest({name:"plan-a", key:"ci", label:"Fix lint", prompt:"Fix lint."}));
  assert.equal(await page.textContent("#wp-next"), "Fix lint");
  assert.ok(await page.$("#wp-tab-overview:focus"));
  assert.equal(await page.getAttribute("#wp-tab-diff", "aria-selected"), "true");
  assert.deepEqual(await posts(page, "run"), []);
});
test("failed CI: late link keeps hover focus, empty and stale replies allow retry without running", async page => {
  const snap = failedSnapshot();
  delete snap.pucks[0].mr.pipeline_url;
  await page.evaluate(s => mc.update(s), snap);
  await page.hover(".cell[data-name='plan-a']");
  await page.focus("#ci-terminal");
  await page.evaluate(s => mc.update(s), failedSnapshot());
  assert.ok(await page.$("#ci-terminal:focus"));
  await page.evaluate(() => mc.suggest({name:"plan-a", key:"ci", prompt:""}));
  await page.getByRole("button", {name:"Retry Fix CI"}).click();
  const retry = (await posts(page, "suggest")).at(-1).retry;
  await page.evaluate(ticket => mc.suggest({name:"plan-a", key:"ci", prompt:"Old", stale:true}, ticket), retry);
  assert.equal(await cardNext(page), "Retry Fix CI");
  await page.click("#hcard .nx");
  const again = (await posts(page, "suggest")).at(-1).retry;
  await page.evaluate(ticket => mc.suggest({name:"plan-a", prompt:"Missing key"}, ticket), again);
  assert.equal(await cardNext(page), "Retry Fix CI");
  assert.deepEqual(await posts(page, "run"), []);
});

async function retryFromPage(page, snap){
  await page.evaluate(s => mc.update(s), snap);
  await page.click(".cell[data-name='plan-a']");
  const req = (await posts(page, "page")).at(-1).req;
  await page.evaluate(() => mc.suggest({name:"plan-a", key:"ci", error:"Timeout"}, ""));
  await page.getByRole("button", {name:"Retry Fix CI"}).click();
  const retry = (await posts(page, "suggest")).at(-1).retry;
  assert.ok(retry);
  return {req, retry};
}

for (const reopen of [false, true]) {
  test("failed CI: Back before passing facts expires the retry" + (reopen ? " even after reopening" : ""), async page => {
    const pending = await retryFromPage(page, failedSnapshot());
    await page.click("#bar .back");
    if (reopen) await page.click(".cell[data-name='plan-a']");
    await page.evaluate(({req, retry}) => {
      mc.page({name:"plan-a", req, facts:{history:[], mr_live:{pipeline:"success"}}});
      mc.suggest({name:"plan-a", key:"ci", prompt:"Fix lint."}, retry);
    }, pending);
    assert.deepEqual(await posts(page, "run"), []);
    if (reopen) assert.equal(await page.textContent("#wp-next"), "Retry Fix CI");
  });
}

test("failed CI: passing facts survive a simultaneous visibility change", async page => {
  const snap = failedSnapshot();
  const pending = await retryFromPage(page, snap);
  snap.pucks[0].hidden = true;
  await page.evaluate(({req, retry, snap}) => {
    mc.page({name:"plan-a", req, facts:{history:[], puck:snap.pucks[0], mr_live:{pipeline:"success"}}});
    mc.update(snap);
    mc.suggest({name:"plan-a", key:"ci", prompt:"Fix lint."}, retry);
  }, {...pending, snap});
  assert.deepEqual(await posts(page, "run"), []);
  assert.equal(await page.$("#wp-next"), null);
});

for (const [change, mutate] of Object.entries({
  sha: p => p.mr.sha = "def",
  target_branch: p => p.mr.target_branch = "dev",
  approvals_required: p => p.mr.approvals_required = 2,
  pipeline_url: p => p.mr.pipeline_url = "https://ci.example/replacement",
  key: p => p.suggest_key = "new",
  unchanged: () => {},
})) {
  test("failed CI: page facts before the next snapshot — " + change, async page => {
    const snap = failedSnapshot();
    snap.pucks[0].mr.approved_by = ["a", "b"];
    const pending = await retryFromPage(page, snap);
    const puck = structuredClone(snap.pucks[0]);
    puck.mr.approved_by.reverse();  // Order alone doesn't change the approval gate.
    mutate(puck);
    const facts = {history:[], puck, mr_live:{pipeline:"failed"}};
    await page.evaluate(({req, facts, retry}) => {
      mc.page({name:"plan-a", req, facts});
      mc.page({name:"plan-a", req, facts:{history:[], mr_live:{pipeline_url:"https://ci.example/new"}}});
      mc.suggest({name:"plan-a", key:"ci", prompt:"Fix lint."}, retry);
    }, {...pending, facts});
    assert.deepEqual((await posts(page, "run")).map(x => x.prompt), change === "unchanged" ? ["Fix lint."] : []);
    if (change === "unchanged") return;
    assert.equal(await page.$("#wp-next"), null);
    snap.pucks[0].hidden = true;
    snap.pucks[0].mr.approvals = 1;
    await page.evaluate(s => mc.update(s), snap);
    assert.equal(await page.$("#wp-next"), null);
    await page.evaluate(s => mc.update(s), {...snap, pucks:[puck]});
    assert.ok(await page.$("#wp-next"));
  });
}

test("failed CI: keyboard retry keeps focus and current facts supersede a matching ticket", async page => {
  await page.evaluate(s => mc.update(s), failedSnapshot());
  await page.click(".cell[data-name='plan-a']");
  const req = (await posts(page, "page")).at(-1).req;
  const error = ticket => page.evaluate(t => mc.suggest({name:"plan-a", key:"ci", error:"Timeout"}, t), ticket);
  await error("");
  await page.focus("#ci-link");
  // On macOS WebKit, Option includes buttons in native keyboard navigation.
  await page.keyboard.press(ENGINE === "webkit" && process.platform === "darwin" ? "Shift+Alt+Tab" : "Shift+Tab");
  assert.ok(await page.$("#wp-next:focus"));
  await page.keyboard.press("Enter");
  assert.ok(await page.$("#wp-next:focus[aria-disabled=true]"));
  await page.keyboard.press("Enter");
  assert.equal((await posts(page, "suggest")).length, 2);
  await error((await posts(page, "suggest")).at(-1).retry);
  assert.ok(await page.$("#wp-next:focus"));
  await page.keyboard.press("Enter");
  const retry = (await posts(page, "suggest")).at(-1).retry;
  assert.ok(retry);
  await page.evaluate(req => mc.page({name:"plan-a", req, facts:{history:[], mr_live:{
    pipeline:"success", pipeline_url:"https://ci.example/new", jobs:[{name:"lint", status:"success"}]}}}), req);
  assert.equal(await page.getAttribute("#ci-link", "href"), "https://ci.example/new");
  assert.equal(await page.$("#wp-next"), null);
  assert.ok(await page.$("#ci-link:focus"));
  assert.equal(await page.textContent(".rail li:first-child b"), "CI green");
  await page.evaluate(t => mc.suggest({name:"plan-a", key:"ci", prompt:"Fix lint."}, t), retry);
  assert.deepEqual(await posts(page, "run"), []);
});

test("failed CI: passing checks retire configured fixes across Back until the head changes", async page => {
  const snap = failedSnapshot(), p = snap.pucks[0];
  p.moves = [{kind:"ci", prompt:"Run repo checks."}];
  await page.evaluate(s => mc.update(s), snap);
  await page.click(".cell[data-name='plan-a']");
  const req = (await posts(page, "page")).at(-1).req;
  await page.evaluate(req => mc.page({name:"plan-a", req, facts:{history:[], mr_live:{
    jobs:[{name:"lint", status:"success"}], pipeline_url:"https://ci.example/new"}}}), req);
  assert.equal(await page.$("#bar button:has-text('Fix CI')"), null);
  await page.evaluate(({req, p}) => mc.page({name:"plan-a", req, facts:{history:[], puck:p, mr_live:{
    pipeline_url:"https://ci.example/new"}}}), {req, p});
  assert.match(await page.textContent(".facts"), /1 of 1/);
  await page.evaluate(req => mc.page({name:"plan-a", req, facts:{history:[], mr_live:{
    pipeline_url:"https://ci.example/latest"}}}), req);
  p.suggest_key = "changed-goal";
  await page.evaluate(s => mc.update(s), snap);
  assert.equal(await page.$("#bar button:has-text('Fix CI')"), null);
  await page.click("#bar .back");
  await page.hover(".cell[data-name='plan-a']");
  await page.waitForSelector("#hcard");
  assert.equal(await page.$("#hcard .nx, #hcard .mv"), null);
  assert.match(await page.textContent("#hcard .hts"), /CIPassed/);
  assert.equal(await page.getAttribute("#ci-link", "href"), "https://ci.example/latest");
  p.mr.sha = "new";
  await page.evaluate(s => mc.update(s), snap);
  await page.click(".cell[data-name='plan-a']");
  assert.equal(await page.locator('a[href="https://ci.example/latest"]').count(), 0);
  const fresh = (await posts(page, "page")).at(-1).req;
  await page.evaluate(req => mc.page({name:"plan-a", req, facts:{history:[], mr_live:{
    jobs:[{name:"lint", status:"pending"}]}}}), fresh);
  await page.click("#bar button:has-text('Fix CI')");
  assert.equal((await posts(page, "run")).at(-1).prompt, "Run repo checks.");
});

test("failed CI: passing facts retire only the CI move during other steps", async page => {
  const snap = failedSnapshot(), p = snap.pucks[0];
  p.step = "threads";
  p.moves = [{kind:"ci", prompt:"Fix lint."}, {kind:"threads", n:1, prompt:"Resolve feedback."}];
  await page.evaluate(s => mc.update(s), snap);
  await page.click(".cell[data-name='plan-a']");
  const req = (await posts(page, "page")).at(-1).req;
  assert.ok(await page.$("#bar button:has-text('Fix CI')"));
  for (const mr_live of [{pipeline:"success"}, {jobs:[{name:"optional", status:"failed"}]}]) {
    await page.evaluate(({req, mr_live}) => mc.page({name:"plan-a", req, facts:{history:[], mr_live}}), {req, mr_live});
    assert.equal(await page.$("#bar button:has-text('Fix CI')"), null);
  }
  await page.click("#bar button:has-text('thread')");
  assert.deepEqual((await posts(page, "run")).map(x => x.prompt), ["Resolve feedback."]);
});

test("failed CI: switching workspaces leaves late facts and a superseded retry behind", async page => {
  const snap = failedSnapshot();
  await page.evaluate(s => mc.update(s), snap);
  await page.click(".cell[data-name='plan-a']");
  const req = (await posts(page, "page")).at(-1).req;
  await page.evaluate(() => mc.suggest({name:"plan-a", key:"old", prompt:"Previous state"}, ""));
  assert.equal(await page.textContent("#wp-next"), "Retry Fix CI");
  await page.click("#wp-next");
  const retry = (await posts(page, "suggest")).at(-1).retry;
  await page.click("#bar .back");
  await page.click(".cell[data-name='plan-b']");
  await page.focus("#wp-goal");
  Object.assign(snap.pucks[0], {step:"threads", suggest_key:"review"});
  await page.evaluate(({snap, req, retry}) => {
    mc.update(snap);
    mc.page({name:"plan-a", req, facts:{history:[]}});
    mc.suggest({name:"plan-a", key:"ci", prompt:"Stale"}, retry);
  }, {snap, req, retry});
  assert.equal(await page.textContent(".bcrumb"), "plan-b");
  assert.ok(await page.$("#wp-goal:focus"));
  assert.deepEqual(await posts(page, "run"), []);
});

test("failed CI: configured prompt runs from the page without enrichment", async page => {
  const snap = failedSnapshot();
  snap.pucks[0].moves = [{kind:"ci", prompt:"Run repo checks."}];
  await page.evaluate(s => mc.update(s), snap);
  await page.click(".cell[data-name='plan-a']");
  assert.equal(await page.getByRole("button", {name:"Fix CI", exact:true}).count(), 1);
  await page.click("#bar button:has-text('Fix CI')");
  assert.equal((await posts(page, "run")).at(-1).prompt, "Run repo checks.");
  assert.deepEqual(await posts(page, "suggest"), []);
});
test("failed CI: retry is one-shot and invalidated by each change of action or target", async page => {
  const snap = failedSnapshot(), p = snap.pucks[0];
  const update = () => page.evaluate(s => mc.update(s), snap);
  await update();
  await page.click(".cell[data-name='plan-a']");
  for (const [obj, field, value] of [[p,"step","threads"], [p,"suggest_key","threads"], [p.mr,"sha","def"],
      [p.mr,"pipeline_url","https://ci.example/replacement"], [p.mr,"target_branch","dev"], [p.mr,"approvals_required",2], [p.agent,"state","working"], [p,"step",null]]) {
    await page.evaluate(() => mc.suggest({name:"plan-a", key:"ci", error:"Timeout"}));
    await page.getByRole("button", {name:"Retry Fix CI"}).click();
    const retry = (await posts(page, "suggest")).at(-1).retry;
    assert.ok(retry);
    const before = obj[field];
    if (value) { obj[field] = value; await update(); obj[field] = before; await update() }
    await page.evaluate(ticket => {
      mc.suggest({name:"plan-a", key:"old", prompt:"Wrong key"}, "");
      mc.suggest({name:"plan-a", key:"ci", prompt:"Passive"}, "");
      mc.suggest({name:"plan-a", key:"ci", prompt:"Older retry"}, "old-ticket");
      mc.suggest({name:"plan-a", key:"ci", prompt:"Fix lint."}, ticket);
      mc.suggest({name:"plan-a", key:"ci", prompt:"Duplicate"}, ticket);
    }, retry);
    assert.deepEqual((await posts(page, "run")).map(x => x.prompt), value ? [] : ["Fix lint."], field);
  }
});

test("agent avatars use the OpenAI and Claude logos", async page => {
  await page.evaluate(s => {
    s.pucks[0].state = "working";
    s.pucks[0].agent.state = "working";
    s.pucks[1].agent.type = "codex";
    mc.update(s);
  }, JSON.parse(JSON.stringify(SNAP)));
  const logos = await page.$$eval(".acard .av svg", es => es.map(e => ({
    viewBox: e.getAttribute("viewBox"), fill: e.getAttribute("fill"),
    path: e.querySelector("path").getAttribute("d"), circles: e.querySelectorAll("circle").length
  })));
  assert.equal(logos.length, 2);
  assert.ok(logos.every(e => e.viewBox === "0 0 24 24" && e.fill === "currentColor" && !e.circles));
  assert.notEqual(logos[0].path, logos[1].path, "providers must have different logos");
  assert.equal(await page.locator(".acard .av").allTextContents().then(xs => xs.join("")), "");
});

test("the Plan view is gone: Build is the only view; nothing opens a New task sheet (Chief starts tasks)", async page => {
  assert.equal(await page.$(".mode"), null);
  assert.equal(await page.evaluate(() => document.getElementById("main").innerText.includes("Plan")), false);
  assert.equal((await page.$$("#bar button[aria-label='New task']")).length, 0, "the bar has a New task button again");
  await page.evaluate(s => window.mc.update({...s, pucks: []}), SNAP);
  await page.keyboard.press("n");
  await page.evaluate(() => window.mc.glance("task"));
  assert.deepEqual([!!(await page.$(".sheet[aria-label='New task']")), !!(await page.$(".sheetbg")), (await posts(page, "task")).length], [false, false, 0], "something still opens New task");
  assert.deepEqual(page._errs, []);
});

test("Basement on a workspace page carries its last agent (issue 157): the tooltip says attach or continue", async page => {
  const pk = (name, resume) => ({...SNAP.pucks.find(p => p.name === name), resume});
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [pk("plan-a", {harness: "codex"}), pk("plan-b", {harness: "claude", session: "mc-1a2b3c4d"})]});
  const tip = async n => { await page.evaluate(n => openPage(n), n); return page.getAttribute("#bar button:has-text('Basement')", "title") };
  assert.equal(await tip("plan-a"), "Continue its last Codex session in the Basement (B1)");
  await page.click("#bar button:has-text('Basement')");
  assert.equal(await tip("plan-b"), "Attach to its Claude Code session in the Basement (B1)");
  await page.click("#bar button:has-text('Basement')");
  assert.deepEqual((await posts(page, "basement")).map(m => [m.path, m.resume]), [["/w/plan-a", {harness: "codex"}], ["/w/plan-b", {harness: "claude", session: "mc-1a2b3c4d"}]]);
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [pk("plan-a", {harness: "toString"}), pk("plan-b", undefined)]});
  assert.equal(await tip("plan-a"), "Open this workspace in the Basement (B1)", "only harnesses it knows");
  assert.equal(await tip("plan-b"), "Open this workspace in the Basement (B1)");
  await page.click("#bar button:has-text('Basement')");
  assert.deepEqual((await posts(page, "basement")).pop().resume, {}, "no agent yet: nothing to resume");
});

test("toast: the dismiss button closes it", async page => {
  await page.evaluate(() => note("Merged !12 into main", "Squash"));
  await page.click(".toast button[aria-label='Dismiss']");
  assert.equal(await page.$(".toast"), null);
});

test("Basement: a page's button sends B1 that worktree; ⌘⌥-click on a hex docks it into chat context, again takes it out; no console is left", async page => {
  assert.equal(await page.$("#con"), null);
  await page.evaluate(() => openPage("plan-a"));
  await page.click("#bar button:has-text('Basement')");
  await page.evaluate(() => closePage());
  await page.click("#main .cell[data-name='plan-b']", {modifiers: ["Meta", "Alt"]});
  assert.deepEqual((await posts(page, "basement")).map(m => m.path), ["/w/plan-a"]);
  const ctx = (await posts(page, "context")).pop();
  assert.ok(ctx && ctx.items.some(i => i.key === "plan-b"), "⌘⌥-click on a hex docks it in chat context");
  assert.equal(await page.evaluate(() => ui.page), null, "⌘⌥-click opened the page");
  assert.deepEqual(await posts(page, "fullsend"), [], "⌘⌥-click handed it to Chief");
  await page.click("#main .cell[data-name='plan-b']", {modifiers: ["Meta", "Alt"]});
  assert.deepEqual((await posts(page, "context")).pop().items, [], "a second ⌘⌥-click takes it out again");
});

test("hover card button: greyed \"Please wait…\" until the step is written, then says it and runs it; none while the agent works or waits", async page => {
  await page.evaluate(() => document.body.append(hoverCard(puckOf("plan-b"))));
  assert.equal(await page.$("#hcard .btn.nx"), null, "button shown while the agent is working");
  await page.evaluate(() => { hideCard(); document.body.append(hoverCard(puckOf("plan-a"))) });
  assert.equal(await page.$("#hcard .btn.nx"), null, "button shown while the agent waits on an answer");
  await page.evaluate(() => { puckOf("plan-a").agent.state = "idle"; hideCard(); document.body.append(hoverCard(puckOf("plan-a"))) });
  assert.equal(await page.textContent("#hcard .btn.nx"), "Please wait…");
  assert.equal(await page.$eval("#hcard .btn.nx", b => b.disabled), true, "a click before the step is written does nothing");
  assert.equal((await posts(page, "suggest")).length, 1, "the card asks once (the app joins an in-flight background one)");
  await page.evaluate(() => window.mc.suggest({name: "plan-a", prompt: "Fix the gofmt error in x.go and push.", label: "Fix lint job", sig: "plan-awaiting"}));
  assert.equal(await page.textContent("#hcard .btn.nx"), "Fix lint job", "the open card relabels when it lands");
  assert.equal(await page.$eval("#hcard .btn.nx", b => b.disabled), false);
  assert.equal((await posts(page, "run")).length, 0, "relabeling ran it");
  await page.click("#hcard .btn.nx");
  assert.deepEqual((await posts(page, "run")).map(m => m.prompt), ["Fix the gofmt error in x.go and push."]);
});

test("hover card footer: one glyph for the agent (a live one outranks a crash), and the MR link only when there is one", async page => {
  const foot = (agent, state, mr) => page.evaluate(([agent, state, mr]) => { const p = puckOf("plan-a"); p.agent = agent; p.state = state; p.mr = mr;
    hideCard(); document.body.append(hoverCard(p));
    const g = document.querySelector("#hcard .hf .gl"), l = document.querySelector("#hcard .hf .lk");
    return [g && g.getAttribute("class"), l && l.getAttribute("href"), document.querySelector("#hcard .hfx").textContent] }, [agent, state, mr]);
  const mr = {iid: 12, ref: "!12", state: "opened", title: "x", web_url: "https://gl/12"};
  assert.deepEqual(await foot({type: "claude", state: "idle"}, "needs", mr), ["dsi gl idle", "https://gl/12", "Claude is idle"]);
  assert.deepEqual(await foot({type: "claude", state: "working"}, "crashed", mr), ["dsi gl working", "https://gl/12", "Claude is working"]);
  assert.deepEqual(await foot({type: "codex", state: "waiting"}, "needs", null), ["dsi gl waiting", null, "Codex is waiting"]);
  assert.deepEqual(await foot({type: "claude", state: "idle"}, "crashed", null), ["dsi gl crashed", null, "Claude crashed"]);
  assert.deepEqual(await foot({}, "crashed", null), ["dsi gl crashed", null, "Agent crashed"]);  // no type: don't guess Claude
  assert.deepEqual(await foot({}, "needs", null), [null, null, "No agent"]);
});

test("verify: the hover card's Verify move runs its prompt; the page's facts and steps show the verdict and its evidence", async page => {
  await page.evaluate(() => { const p = puckOf("plan-a"); p.agent.state = "idle"; p.steps = ["mr_open", "ci_green", "verified", "ready", "merge"]; p.step_index = 2; p.step = "verified";
    p.mr = {iid: 12, ref: "!12", state: "opened", title: "x", target_branch: "main", web_url: "https://gl/12",
            verify: {verdict: "fail", phase: "fix", round: 1, max_rounds: 3, summary: "cancel kept state", defects: ["dirty dialog"], unproven: ["Safari"], evidence: "/srv/gl/verify/x-12.html"}};
    p.moves = [{kind: "verify", prompt: "verify prompt", own: false, repo: "widgets"}];
    hideCard(); document.body.append(hoverCard(p)) });
  assert.match(await page.textContent("#hcard .mv.bl .go"), /^Verify !12/);
  assert.ok(await page.$("#hcard .mv .go svg"), "the move has its icon");
  await page.click("#hcard .mv .go");
  assert.deepEqual((await posts(page, "run")).map(m => [m.name, m.prompt]), [["plan-a", "verify prompt"]]);
  await page.evaluate(() => openPage("plan-a"));
  assert.match(await page.textContent(".facts"), /Verification\s*failed · round 1\/3 · 1 defect · 1 unproven — cancel kept state · evidence \/srv\/gl\/verify\/x-12\.html/);
  assert.equal(await page.$(".facts a:has-text('Evidence')"), null, "a file on the host isn't a link the app would cancel");
  await page.evaluate(() => { const p = puckOf("plan-a"); p.mr.verify = {verdict: "pass", phase: "pass", round: 0, evidence: "https://ci.example/run/7"}; openPage("plan-a") });
  assert.equal(await page.getAttribute(".facts a:has-text('Evidence')", "href"), "https://ci.example/run/7");
  assert.match(await page.textContent(".facts"), /Verification\s*passed/);
});

test("hover card: the smart button on top replaces the next step; Also runs the rest; Merge asks twice", async page => {
  await page.evaluate(() => { const p = puckOf("plan-a"); p.agent.state = "idle";
    p.mr = {iid: 12, ref: "!12", state: "opened", title: "x", target_branch: "main", web_url: "https://gl/12"};
    p.moves = [{kind: "threads", n: 2, prompt: "fix threads", own: false, repo: "widgets"}, {kind: "review", prompt: "rv", own: true, repo: "widgets"}];
    hideCard(); document.body.append(hoverCard(p)) });
  assert.equal(await page.$("#hcard .btn.nx"), null, "the next step shows beside a move");
  const kids = await page.$$eval("#hcard > *", k => k.map(e => e.className));
  assert.ok(kids.indexOf("mvs") === 2, kids.join(","));
  assert.match(await page.textContent("#hcard .mv.bl .go"), /^Resolve 2 threads/);
  await page.click("#hcard .also button:text-is('Review')");
  assert.deepEqual((await posts(page, "run")).map(m => [m.name, m.prompt]), [["plan-a", "rv"]]);
  await page.evaluate(() => { document.body.append(hoverCard(puckOf("plan-a"))) });
  await page.click("#hcard .mv .ed");
  assert.deepEqual((await posts(page, "editPrompt")).pop(), {cmd: "editPrompt", repo: "widgets", kind: "threads"});
  await page.evaluate(() => { const p = puckOf("plan-a"); p.moves = [{kind: "merge", how: "Squash", target: "main"}]; hideCard(); document.body.append(hoverCard(p)) });
  await page.click("#hcard .mg .go");
  assert.equal((await posts(page, "merge")).length, 0, "one click merged");
  await page.click("#hcard .mg .go");
  assert.deepEqual((await posts(page, "merge")).pop(), {
    cmd: "merge", path: "/w/plan-a",
    expected: {project: "acme/widgets", iid: 12, ref: "!12", target: "main", how: "Squash"},
  });
  await page.evaluate(() => window.mc.merged({path: "/w/plan-a", error: "405: Branch cannot be merged"}));
  assert.equal(await page.textContent(".toast.bad .tmsg b"), "Didn't merge !12");
  assert.equal(await page.textContent(".toast.bad .tmsg code"), "405: Branch cannot be merged");
  await page.click(".toast .btn.x");  // a success never covers an error: dismiss it first
  assert.equal(await page.$(".toast"), null);
  // Hover card armed merge: unchanged refresh stays armed, while a replacement MR or head drift disarms (#1050)
  await page.evaluate(() => {
    const p = puckOf("plan-a");
    p.mr = {...p.mr, iid: 12, ref: "!12", sha: "head-a"};
    p.moves = [{kind: "merge", how: "Squash", target: "main"}];
    hideCard(); document.body.append(hoverCard(p));
  });
  await page.click("#hcard .mg .go");
  assert.match(await page.textContent("#hcard .mg .go b"), /Confirm merge !12/);
  const beforeDrift = (await posts(page, "merge")).length;
  await page.evaluate(() => {
    const s = JSON.parse(JSON.stringify(ui.raw));
    const p = s.pucks.find(x => x.name === "plan-a");
    p.mr = {...p.mr, iid: 12, ref: "!12", sha: "head-a"};
    p.moves = [{kind: "merge", how: "Squash", target: "main"}];
    window.mc.update({...s, ts: (s.ts || 1) + 1, scanned: (s.scanned || 1) + 1});
  });
  assert.match(await page.textContent("#hcard .mg .go b"), /Confirm merge !12/, "unchanged refresh keeps hover card merge armed");
  await page.evaluate(() => {
    const s = JSON.parse(JSON.stringify(ui.raw));
    const p = s.pucks.find(x => x.name === "plan-a");
    p.mr = {...p.mr, iid: 13, ref: "!13", sha: "head-b"};
    p.moves = [{kind: "merge", how: "Squash", target: "main"}];
    window.mc.update({...s, ts: (s.ts || 1) + 2, scanned: (s.scanned || 1) + 2});
  });
  assert.match(await page.textContent("#hcard .mg .go b"), /^Merge !13$/, "replacement MR disarms hover card merge");
  await page.click("#hcard .mg .go");
  assert.equal((await posts(page, "merge")).length, beforeDrift, "first click after replacement MR only re-arms");
  await page.evaluate(() => {
    const p = puckOf("plan-a");
    p.mr = {...p.mr, iid: 12, ref: "!12"};
    delete p.mr.sha;
  });
  await page.evaluate(() => { const p = puckOf("plan-a"); p.moves = [{kind: "review", prompt: "rv", own: true, repo: "widgets"}, {kind: "merge", how: "Squash", target: "main"}]; hideCard(); document.body.append(hoverCard(p)) });
  assert.match(await page.textContent("#hcard .mv .go"), /^Review/); assert.match(await page.textContent("#hcard .mg .go"), /^Merge !12/, "a review doesn't hide Merge");
  await page.evaluate(() => { const p = puckOf("plan-a"); p.moves = [{kind: "ready"}]; hideCard(); document.body.append(hoverCard(p)) });
  await page.click("#hcard .mg .go");  // one click: undrafting is undone by drafting again
  assert.deepEqual((await posts(page, "undraft")).pop(), {cmd: "undraft", path: "/w/plan-a"});
  await page.evaluate(() => window.mc.merged({op: "ready", path: "/w/plan-a", ok: true, ref: "!12"}));
  assert.equal(await page.textContent(".toast:not(.bad) .tmsg b"), "!12 is ready for review");
  await page.evaluate(() => { const p = puckOf("plan-a"); p.mr = {...p.mr, state: "merged"}; p.moves = [{kind: "signoff", step: "deploy", run: "git pull"}]; hideCard(); document.body.append(hoverCard(p)) });
  assert.equal(await page.textContent("#hcard .mg .go b"), "Deploy !12", "a merged MR's step after the merge gets its button");
  await page.click("#hcard .mg .go");
  assert.deepEqual((await posts(page, "signoff")).pop(), {cmd: "signoff", path: "/w/plan-a"});
  await page.evaluate(() => window.mc.merged({op: "signoff", path: "/w/plan-a", ok: true, step: "deploy", ran: "git pull"}));
  assert.equal(await page.textContent(".toast:not(.bad) .tmsg b"), "Deploy signed off");
  assert.equal(await page.textContent(".toast .tmsg span"), "Ran git pull");
});

test("footer: a scan that died says why and how to fix it until a newer scan lands; not while a rescan runs", async page => {
  const now = Math.floor(Date.now() / 1000), snap = {...JSON.parse(JSON.stringify(SNAP)), ts: now, scanned: now - 7200};
  const refreshSel = '#foot button[aria-label="Refresh now"]';
  await page.evaluate(s => window.mc.update(s), snap);
  assert.equal(await page.$("#foot .scanerr"), null, "no failure, no line");
  // fresh failure (< 60s): inline fix + tooltip says "just now" (never "now ago")
  const seFresh = {msg: "GitLab login expired", fix: "run glab auth login --hostname gitlab.com, then ↻", ts: now - 10};
  await page.evaluate(s => window.mc.update(s), {...snap, scan_error: seFresh});
  assert.equal(await page.textContent("#foot .scanerr"), "Scan failed: GitLab login expired · run glab auth login --hostname gitlab.com, then ↻");
  const tipFresh = await page.getAttribute("#foot .scanerr", "title");
  assert.match(tipFresh, /^The last scan stopped just now, so these facts are from the one before\.\nFix: run glab auth login --hostname gitlab\.com, then ↻\.$/);
  // older failure (>= 60s) and empty fix
  await page.evaluate(s => window.mc.update(s), {...snap, scan_error: {msg: "crashed", fix: "", ts: now - 120}});
  assert.equal(await page.textContent("#foot .scanerr"), "Scan failed: crashed");
  assert.equal(await page.getAttribute("#foot .scanerr", "title"), "The last scan stopped 2m ago, so these facts are from the one before.");
  // restore auth failure, click refresh: hidden while rescanning, returns on failure, cleared when snapshot drops it
  await page.evaluate(s => window.mc.update(s), {...snap, scan_error: seFresh});
  await page.click(refreshSel);
  assert.equal(await page.$("#foot .scanerr"), null, "a rescan in flight: the old failure isn't this one's");
  await page.evaluate(() => window.mc.rescanned(1));
  assert.equal(await page.textContent("#foot .scanerr"), "Scan failed: GitLab login expired · run glab auth login --hostname gitlab.com, then ↻", "it failed again: the line is back");
  await page.evaluate(s => window.mc.update(s), {...snap, scanned: now});
  assert.equal(await page.$("#foot .scanerr"), null, "a good scan: the line goes");
  // rescanned(1) without a prior scan_error doesn't flash "exit 1" before the stream delivers scan_error.json
  await page.click(refreshSel);
  await page.evaluate(() => window.mc.rescanned(1));
  assert.equal(await page.$("#foot .scanerr"), null, "exit 1 waits for scan_error.json rather than flashing 'exit 1'");
  // SSH failure (exit 255) shows in footer even over a stale snapshot scan_error, until a newer scan lands
  await page.evaluate(s => window.mc.update(s), {...snap, scanned: now, scan_error: {msg: "GitLab login expired", fix: "run glab auth login, then ↻", ts: now - 300}});
  await page.click(refreshSel);
  await page.evaluate(() => window.mc.rescanned(255));
  assert.equal(await page.textContent("#foot .scanerr"), "Scan failed: host unreachable · check SSH connection, then ↻");
  await page.evaluate(s => window.mc.update(s), {...snap, scanned: now, scan_error: {msg: "GitLab login expired", fix: "run glab auth login, then ↻", ts: now - 300}});
  assert.equal(await page.textContent("#foot .scanerr"), "Scan failed: host unreachable · check SSH connection, then ↻", "stale snapshot error does not override newer SSH failure");
  await page.evaluate(s => window.mc.update(s), {...snap, scanned: now + 60});
  assert.equal(await page.$("#foot .scanerr"), null, "a later good scan clears the SSH rescan error");
  // first-scan failure (scanned: 0): shows Not scanned yet + failure with first-scan tooltip, and clicking refresh still enters Refreshing…
  await page.evaluate(s => window.mc.update(s), {...snap, scanned: 0, pucks: [], scan_error: seFresh});
  assert.equal(await page.textContent("#foot .scan"), "Not scanned yet");
  assert.match(await page.getAttribute("#foot .scanerr", "title"), /^The scan stopped just now, so no workspaces have been scanned yet\./);
  assert.equal(await page.textContent("#main .empty h2"), "Couldn’t check your workspaces");  // a failed scan doesn't pass for "No workspaces yet"
  assert.equal(await page.textContent("#main .empty .ep"), `The last scan failed: ${seFresh.msg} · ${seFresh.fix}`);
  // the selected host never sent a board (the app's merge says why): the Mac's empty one doesn't pass for "No workspaces yet"
  await page.evaluate(s => window.mc.update(s), {...snap, scanned: now, pucks: [], scan_error: {msg: "devbox couldn’t load its workspaces", why: "Greenlight needs Python 3.12", ts: now}});
  assert.equal(await page.textContent("#main .empty h2"), "Couldn’t load your workspaces");
  assert.equal(await page.textContent("#main .empty .ep"), "Greenlight needs Python 3.12");
  assert.equal(await page.getAttribute("#foot .scanerr", "title"), "Greenlight needs Python 3.12");
  // a new install: the first scan is still running, so the page doesn't claim there are none
  await page.evaluate(s => window.mc.update(s), {...snap, scanned: 0, pucks: [], scan_error: null});
  assert.equal(await page.textContent("#main .empty h2"), "Looking for your workspaces");
  await page.evaluate(s => window.mc.update(s), {...snap, scanned: now, pucks: [], scan_error: null});
  assert.equal(await page.textContent("#main .empty h2"), "No workspaces yet");
  assert.equal(await page.locator("#main .empty .ep").count(), 1);
  // worktrees the scan can't track: the page says why they aren't here
  await page.evaluate(s => window.mc.update(s), {...snap, scanned: now, pucks: [], scan_error: null, trees: [{path: "/w/a", branch: "a", noforge: true}, {path: "/w/b", branch: "b", noforge: true}, {path: "/w/c", branch: "c"}]});
  assert.match(await page.locator("#main .empty .ep").nth(1).textContent(), /^2 worktrees aren’t shown: they have no GitHub or GitLab remote and no goal\./);
  await page.evaluate(s => window.mc.update(s), {...snap, scanned: 0, pucks: [], scan_error: seFresh});
  await page.click(refreshSel);
  assert.equal(await page.textContent("#foot .scan"), "Refreshing…");
  assert.equal(await page.$("#foot .scanerr"), null);
  // narrow viewport: footer reaches .tightest (hides .scan and .scanfix) instead of crushing .scanerr first
  await page.setViewportSize({width: 480, height: 640});
  await page.evaluate(s => window.mc.update(s), {...snap, scanned: now - 7200, scan_error: seFresh});
  assert.equal(await page.$eval("#foot", el => el.classList.contains("tightest")), true, "narrow footer activates tightest");
  assert.equal(await page.$eval("#foot .scanfix", el => getComputedStyle(el).display), "none", "inline fix hides at tightest so error reason stays legible");
  await page.setViewportSize({width: 1280, height: 800});
  await page.evaluate(s => window.mc.update(s), {...snap, scanned: now + 120});
  assert.equal(await page.$("#foot .scanerr"), null);
});

test("card actions: the hex leaves on the click, comes back when its state moves or a later scan still has it; a failure restores it", async page => {
  const snap = JSON.parse(JSON.stringify(SNAP)), now = () => Math.floor(Date.now() / 1000);
  Object.assign(snap.pucks[0], {agent: {...snap.pucks[0].agent, state: "idle"}, sig: "a1",
    mr: {iid: 12, ref: "!12", state: "opened", title: "x", target_branch: "main", web_url: "https://gl/12"}, moves: [{kind: "merge", how: "Squash", target: "main"}]});
  Object.assign(snap, {ts: now(), scanned: 100, scan_started: 90});
  await page.evaluate(s => window.mc.update(s), snap);
  const hex = () => page.evaluate(() => !!hexOn("plan-a"));
  const card = () => page.evaluate(() => document.body.append(hoverCard(puckOf("plan-a"))));
  assert.equal(await hex(), true);
  // Merge: gone the moment it's confirmed, before the host answers
  await card(); await page.click("#hcard .mg .go"); await page.click("#hcard .mg .go");
  assert.deepEqual((await posts(page, "merge")).pop(), {
    cmd: "merge", path: "/w/plan-a",
    expected: {project: "acme/widgets", iid: 12, ref: "!12", target: "main", how: "Squash"},
  });
  assert.equal(await hex(), false, "the hex lags the merge");
  assert.equal(await page.$("#hcard"), null, "the card goes with its hex");
  assert.equal(await page.evaluate(() => shown().some(p => p.name === "plan-a")), false, "counts and the list skip it too");
  await page.evaluate(() => window.mc.update(ui.raw));  // the 5s stream, before the reply: still away
  assert.equal(await hex(), false);
  // it merged: the outcome toasts, a scan is asked for at once, and a scan that began before the reply doesn't bring it back
  await page.evaluate(() => window.mc.merged({path: "/w/plan-a", ok: true, ref: "!12", target: "main", how: "Squash"}));
  assert.equal(await page.textContent(".toast .tmsg b"), "Merged !12 into main");
  assert.equal((await posts(page, "rescan")).length, 1, "no scan asked for after the merge");
  await page.evaluate(s => window.mc.update({...s, ts: Math.floor(Date.now() / 1000), scanned: 101, scan_started: 95}), snap);
  assert.equal(await hex(), false, "a scan already running when it merged put it back unmerged");
  assert.equal((await posts(page, "rescan")).length, 2, "that stale scan should be followed by one that starts after the merge");
  // the merged state lands (its sig moves): back, as it is now
  snap.pucks[0] = {...snap.pucks[0], state: "done", sig: "a2", mr: {...snap.pucks[0].mr, state: "merged"}, moves: []};
  await page.evaluate(s => window.mc.update({...s, ts: Math.floor(Date.now() / 1000)}), snap);
  assert.equal(await page.evaluate(() => shown().some(p => p.name === "plan-a" && p.state === "done")), true, "the merged state never brought it back (done: on the shelf)");
  assert.deepEqual(await page.evaluate(() => Object.keys(ui.acting)), []);
  // a move that fails: the hex comes straight back and the toast says why
  snap.pucks[0] = {...snap.pucks[0], state: "needs", sig: "a3", mr: {...snap.pucks[0].mr, state: "opened"}, moves: [{kind: "ci", jobs: ["lint"], prompt: "fix ci", own: true, repo: "widgets"}]};
  await page.evaluate(s => window.mc.update({...s, ts: Math.floor(Date.now() / 1000)}), snap);
  await card(); await page.click("#hcard .mv .go");
  assert.deepEqual((await posts(page, "run")).pop(), {cmd: "run", name: "plan-a", path: "/w/plan-a", prompt: "fix ci", kind: "ci"});
  assert.equal(await hex(), false);
  await page.evaluate(() => window.mc.ran({name: "plan-a", error: "the workspace is gone"}));
  assert.equal(await hex(), true, "a failed action left the hex hidden");
  assert.equal(await page.textContent(".toast.bad .tmsg b"), "The agent didn't start");
  assert.equal(await page.textContent(".toast.bad .tmsg code"), "the workspace is gone");
  // a dispatch stopped on a trust prompt: clears acting and reports the trust prompt status (not "it didn't start")
  await page.click(".toast button[aria-label='Dismiss']");
  await card(); await page.click("#hcard .mv .go");
  assert.equal(await hex(), false);
  await page.evaluate(() => window.mc.ran({name: "plan-a", ok: false, waiting: "trust", status: "sent, waiting on a trust prompt"}));
  assert.equal(await hex(), true, "a trust-prompt dispatch left the hex hidden");
  assert.equal(await page.textContent(".toast.bad .tmsg b"), "plan-a: waiting on a trust prompt");
  assert.equal(await page.textContent(".toast.bad .tmsg code"), "sent, waiting on a trust prompt");
  // it worked but nothing moved: a scan begun after the reply that still has it on you brings it back
  await card(); await page.click("#hcard .mv .go");
  await page.evaluate(() => window.mc.ran({name: "plan-a", ok: true}));
  await page.evaluate(s => window.mc.update({...s, ts: Math.floor(Date.now() / 1000), scanned: 200, scan_started: 150}), snap);
  assert.equal(await hex(), false, "an older scan brought it back");
  await page.evaluate(s => window.mc.update({...s, ts: Math.floor(Date.now() / 1000), scanned: 300, scan_started: Math.floor(Date.now() / 1000) + 5}), snap);
  assert.equal(await hex(), true, "it still needs you after a fresh scan, but stayed hidden");
  // gone from the snapshot after the action (merged and cleaned up): it stays gone, and nothing waits on it
  await card(); await page.click("#hcard .mv .go");
  await page.evaluate(() => window.mc.ran({name: "plan-a", ok: true}));
  await page.evaluate(s => window.mc.update({...s, ts: Math.floor(Date.now() / 1000), pucks: s.pucks.slice(1)}), snap);
  assert.equal(await hex(), false);
  assert.deepEqual(await page.evaluate(() => Object.keys(ui.acting)), []);
});

test("two hosts: the footer names a frozen or long-unscanned host, Refresh ends once every host's scan lands (dropping a lost park), a card action settles on its own host's scan", async page => {
  const now = () => Math.floor(Date.now() / 1000), snap = JSON.parse(JSON.stringify(SNAP));
  snap.pucks[0]._runHost = "devbox"; snap.pucks[1]._runHost = "local";
  const two = (srv, mac) => ({...snap, ts: now(), scanned: Math.max(srv.scanned, mac.scanned),
    halves: [{host: "devbox", label: "devbox", ts: now(), ...srv}, {host: "local", label: "Mac", ts: now(), ...mac}]});
  const up = s => page.evaluate(s => window.mc.update(s), s), live = () => page.textContent("#foot .live"), scan = () => page.textContent("#foot .scan");
  await up(two({scanned: now() - 60}, {scanned: now() - 60}));
  assert.equal(await live(), "Live");
  await up(two({scanned: now() - 60}, {scanned: now() - 60, ts: now() - 120}));
  assert.equal(await live(), "Last update from Mac 2m ago", "the server's fresh frames hid the Mac's frozen stream");
  await up(two({scanned: now() - 3 * 3600}, {scanned: now() - 60}));
  assert.equal(await scan(), "Scanned 3h ago on devbox", "the Mac's fresh scan hid the server's old one");
  assert.match(await page.getAttribute("#foot .scan", "title"), /\ndevbox: scanned 3h ago\nMac: scanned 1m ago$/);
  // Refresh: over only when both hosts' scans landed; a park no snapshot showed by then is dropped
  await up(two({scanned: 1000}, {scanned: 1000}));
  await page.evaluate(() => { ui.parking["plan-b"] = true; render() });
  await page.click('#foot button[aria-label="Refresh now"]');
  assert.equal((await posts(page, "rescan")).length, 1);
  await up(two({scanned: 1000}, {scanned: 2000}));
  assert.equal(await scan(), "Refreshing…", "the Mac's scan ended the server's refresh");
  assert.equal(await page.evaluate(() => ui.parking["plan-b"]), true);
  await up(two({scanned: 3000}, {scanned: 2000}));
  assert.notEqual(await scan(), "Refreshing…");
  assert.deepEqual(await page.evaluate(() => ui.parking), {}, "a park no snapshot showed outlived the refresh");
  // a Refresh clicked before the Mac's first frame: the Mac's half isn't in its map, so the server's scan alone doesn't end it;
  // a host whose new scan never shows (its stream only errs): both scans exited OK, so it ends 15 s on
  await up({...snap, ts: now(), scanned: 3000});
  await page.click('#foot button[aria-label="Refresh now"]');
  await up(two({scanned: 6000}, {scanned: 2000}));
  assert.equal(await scan(), "Refreshing…", "a host not seen at the click counted as landed");
  await page.evaluate(() => { const st = window.setTimeout; window.setTimeout = (f, ms) => st(f, ms === 15000 ? 0 : ms); window.mc.rescanned(0); window.setTimeout = st });
  await page.evaluate(() => new Promise(r => setTimeout(r, 50)));
  assert.notEqual(await scan(), "Refreshing…", "Refresh hung on a host whose scan never showed");
  // a card action on the server's workspace: the Mac's later scan says nothing about it, the server's does
  const hex = () => page.evaluate(() => !!hexOn("plan-a"));
  await page.evaluate(() => { const p = puckOf("plan-a"); act(p, "x", null); acted(wsKey(p), null, null) });
  assert.equal(await hex(), false);
  await up(two({scanned: 3000, scan_started: 2500}, {scanned: 4000, scan_started: now() + 5}));
  assert.equal(await hex(), false, "the Mac's scan brought back the server's hex");
  await up(two({scanned: 5000, scan_started: now() + 5}, {scanned: 4000}));
  assert.equal(await hex(), true, "its own host's later scan left it hidden");
});

test("card actions: errors keep their end, join, and time out at 5s; a late reply still says so; a failing scan isn't re-asked every 5s; an empty move hides nothing", async page => {
  const snap = JSON.parse(JSON.stringify(SNAP));
  Object.assign(snap.pucks[0], {agent: {...snap.pucks[0].agent, state: "idle"}, sig: "e1", mr: {iid: 12, ref: "!12", state: "merged", title: "x"},
    moves: [{kind: "signoff", step: "deploy", run: "make deploy"}]});
  await page.evaluate(s => window.mc.update({...s, ts: Math.floor(Date.now() / 1000)}), snap);
  await page.evaluate(() => document.body.append(hoverCard(puckOf("plan-a"))));
  await page.click("#hcard .mg .go");
  const err = "`make deploy` exited 2: " + "x".repeat(700) + "\nError: the real cause";
  await page.evaluate(e => window.mc.merged({op: "signoff", path: "/w/plan-a", step: "deploy", error: e}), err);
  const shown = await page.textContent(".toast.bad .tmsg code");
  assert.ok(shown.endsWith("\nError: the real cause") && shown.startsWith("…"), "the error's tail (stderr's cause) was cut: " + shown.slice(-40));
  await page.evaluate(() => { ui.toast.done = null; clearTimeout(ui.toast.t); ui.toast.t = 0; note("Didn't merge", "y", true) });
  assert.notEqual(await page.evaluate(() => ui.toast.t), 0, "an error toast has no timer (DESIGN.md §10.14: toasts are timed)");
  await page.evaluate(() => { const st = window.setTimeout; window.__ms = []; window.setTimeout = (f, ms) => { window.__ms.push(ms); return st(f, ms) }; note("Didn't merge", "z", true); window.setTimeout = st });
  assert.ok((await page.evaluate(() => window.__ms)).includes(5000), "a close-only toast isn't 5s (DESIGN.md §10.14)");
  // due while hovered (or focused): it waits; render() rebuilding the toast mustn't strand it either
  await page.evaluate(() => { ui.toast.done = null; note("Didn't merge", "h", true) });
  await page.hover(".toast .tmsg");
  await page.evaluate(() => new Promise(r => { toastTimer(10); render(); setTimeout(r, 120) }));
  assert.equal(await page.textContent(".toast.bad .tmsg b"), "Didn't merge", "the toast went while it was being read");
  await page.mouse.move(5, 5);  // its whole time again once let go: the fake-clock toast test checks that
  await page.waitForFunction(() => !document.querySelector(".toast"), null, {timeout: 3000});
  await page.evaluate(() => { ui.toast.done = null; note("Didn't merge", "y", true) });
  await page.evaluate(() => note("Merged", "Squash"));
  assert.equal(await page.textContent(".toast.bad .tmsg b"), "Didn't merge", "a success covered the error");
  await page.evaluate(() => note("Deploy didn't finish", "exit 2", true));
  assert.equal(await page.textContent(".toast.bad .tmsg b"), "2 actions failed", "a second error replaced the first");
  assert.equal(await page.textContent(".toast.bad .tmsg code"), "Didn't merge: y\nDeploy didn't finish: exit 2");
  await page.evaluate(() => { ui.toast.done = null; act({name: "plan-b", path: "/w/café-ü", sig: "x"}, "f", {cmd: "merge", path: "/w/café-ü"}) });
  assert.deepEqual(await page.evaluate(() => Object.values(ui.acting).map(a => a.name)), ["plan-b"], "a path the app's \\w accepts (Unicode letters) was refused");
  await page.evaluate(() => { ui.acting = {}; render() });
  // a reply after the action was given up on (ACT_LOST): the error still reaches the toast
  await page.evaluate(() => { ui.toast.done = null; window.mc.merged({path: "/w/plan-a", error: "409: already merged"}) });
  assert.equal(await page.textContent(".toast.bad .tmsg b"), "Didn't merge");
  // the rescan the action asks for fails: settle() waits a minute before asking again
  await page.evaluate(() => { document.body.append(hoverCard(puckOf("plan-a"))) });
  await page.click("#hcard .mg .go");
  await page.evaluate(() => window.mc.merged({op: "signoff", path: "/w/plan-a", ok: true, step: "deploy", ran: "make deploy"}));
  const asked = (await posts(page, "rescan")).length;
  await page.evaluate(() => window.mc.rescanned(1));
  for (let i = 0; i < 3; i++) await page.evaluate(s => window.mc.update({...s, ts: Math.floor(Date.now() / 1000)}), snap);
  assert.equal((await posts(page, "rescan")).length, asked, "a failed rescan is re-asked on every stream update");
  // a move whose prompt rendered empty: the app ignores it (no reply), so its hex mustn't wait on one
  await page.evaluate(() => { ui.acting = {}; const p = puckOf("plan-a"); p.moves = [{kind: "ci", prompt: "", own: true, repo: "widgets"}]; document.body.append(hoverCard(p)) });
  await page.evaluate(() => { ui.toast.done = null; render() });
  await page.click("#hcard .mv .go");
  assert.deepEqual(await page.evaluate(() => Object.keys(ui.acting)), []);
  assert.equal((await posts(page, "run")).length, 0);
  assert.equal(await page.textContent(".toast.bad .tmsg code"), "This step has no prompt yet.", "a dead button: nothing says why");
  // joined errors keep each one's title: a long first one is cut to its own end, not cut off by the second
  await page.evaluate(() => { ui.toast.done = null; note("Deploy didn't finish", "x".repeat(900) + " real cause", true); note("Didn't merge !12", "405", true) });
  const joined = await page.textContent(".toast.bad .tmsg code");
  assert.ok(joined.startsWith("Deploy didn't finish: …") && joined.includes(" real cause\nDidn't merge !12: 405"), joined.slice(0, 40));
  // its state moves while the action runs (the agent stopped): that isn't the result, so the reply's sig is the baseline
  await page.evaluate(() => { ui.toast.done = null; ui.rescanFail = 0; const p = puckOf("plan-a"); p.moves = [{kind: "signoff", step: "deploy", run: "make deploy"}]; hideCard(); document.body.append(hoverCard(p)) });
  await page.click("#hcard .mg .go");
  snap.pucks[0].sig = "e2";
  await page.evaluate(s => window.mc.update({...s, ts: Math.floor(Date.now() / 1000)}), snap);
  await page.evaluate(() => window.mc.merged({op: "signoff", path: "/w/plan-a", ok: true, step: "deploy", ran: "make deploy"}));
  await page.evaluate(s => window.mc.update({...s, ts: Math.floor(Date.now() / 1000)}), snap);
  assert.deepEqual(await page.evaluate(() => Object.values(ui.acting).map(a => a.name)), ["plan-a"], "back with a stale Deploy button before any scan saw the sign-off");
  // an older dash.py (no scan_started): a scan's finish time alone doesn't bring it back; nor does the map offer to clear filters meanwhile
  await page.evaluate(s => window.mc.update({...s, ts: Math.floor(Date.now() / 1000), scanned: Math.floor(Date.now() / 1000) + 60, pucks: s.pucks.slice(0, 1)}), snap);
  assert.deepEqual(await page.evaluate(() => Object.values(ui.acting).map(a => a.name)), ["plan-a"], "a scan that may predate the reply brought it back");
  assert.equal(await page.textContent("#main .empty h2"), "Working on it", "the last workspace mid-action reads as a filter hiding everything");
  assert.equal(await page.$("#main .empty button"), null);
  // a path the app refuses without a reply: nothing hides, the toast says why
  await page.evaluate(s => { ui.acting = {}; s.pucks[0].path = "/w/My;Projects/a"; window.mc.update({...s, ts: Math.floor(Date.now() / 1000)});
    document.body.append(hoverCard(puckOf("plan-a"))) }, snap);
  await page.click("#hcard .mg .go");
  assert.deepEqual(await page.evaluate(() => Object.keys(ui.acting)), []);
  assert.equal((await posts(page, "signoff")).filter(m => m.path.includes(";")).length, 0);
  assert.equal(await page.textContent(".toast.bad .tmsg b"), "Deploy didn't finish");
  // a folder with spaces is fine
  await page.evaluate(s => { s.pucks[0].path = "/w/My Projects/a"; window.mc.update({...s, ts: Math.floor(Date.now() / 1000)});
    document.body.append(hoverCard(puckOf("plan-a"))) }, snap);
  await page.click("#hcard .mg .go");
  assert.equal((await posts(page, "signoff")).pop().path, "/w/My Projects/a");
  assert.equal(await page.evaluate(() => badTreePath("/w/app.fix-#123-a=b-50%")), false);  // a branch name's own characters
});

// The open card's Next step label. Missing: say whose card is open (or that none is) rather than wait out a bare 30 s timeout (#453).
async function cardNext(page, name = "plan-a"){
  const sel = `#hcard[data-name='${name}'] .btn.nx`;
  try { await page.waitForSelector(sel, {state: "attached", timeout: 10000}) }
  catch { assert.fail(`no Next step on ${name}'s card: ` + await page.evaluate(() => { const c = document.getElementById("hcard");
    return c ? `${c.dataset.name}'s card is open, its buttons: ${[...c.querySelectorAll("button")].map(b => b.textContent.trim()).join(", ")}` : "no card is open" })) }
  return page.textContent(sel);
}

test("hover card button: a step written ahead (the snapshot's suggestion) is ready the moment the card opens", async page => {
  const snap = await page.evaluate(() => JSON.parse(JSON.stringify(ui.raw)));
  snap.pucks[0].agent.state = "idle"; snap.pucks[0].sig = "plan-aidle";
  snap.pucks[0].suggestion = {label: "Address review threads", prompt: "Reply to the 2 open threads on !12 and push the fixes."};
  await page.evaluate(s => window.mc.update(s), snap);
  // opened as a user does, by resting the pointer on plan-a's hex: a snapshot's redraw under the pointer keeps the card it shows.
  // A card appended with the pointer anywhere else went to whichever hex a mouseover after the redraw landed on (plan-b's: no Next step, #453).
  await page.hover(".cell[data-dock='plan-a']");
  assert.equal(await cardNext(page), "Address review threads");
  assert.equal((await posts(page, "suggest")).length, 0, "asked again for a step it already has");
  await page.click("#hcard .btn.nx");
  assert.deepEqual((await posts(page, "run")).map(m => m.prompt), ["Reply to the 2 open threads on !12 and push the fixes."]);
  await page.evaluate(() => window.mc.ran({name: "plan-a", ok: true}));  // the agent started: its hex is back once the state moves
  // the state moves on: the old step is stale, so the card waits for the new one, and an open card picks it up from the next snapshot
  snap.pucks[0].sig = "plan-aidle2"; snap.pucks[0].suggestion = null;
  await page.evaluate(s => window.mc.update(s), snap);
  await page.hover(".cell[data-dock='plan-a']");
  assert.equal(await cardNext(page), "Please wait…");
  snap.pucks[0].suggestion = {label: "Fix lint job", prompt: "Fix the lint job."};
  await page.evaluate(s => window.mc.update(s), snap);
  assert.equal(await cardNext(page), "Fix lint job");
});

test("hover card button: a step written for an earlier state shows greyed under Updating…, never runs, and the new one replaces it", async page => {
  const snap = await page.evaluate(() => JSON.parse(JSON.stringify(ui.raw)));
  Object.assign(snap.pucks[0], {sig: "plan-aidle", suggest_key: "k1", suggestion: null,
    suggestion_stale: {label: "Address review threads", prompt: "Reply to the 2 open threads on !12 and push the fixes."}});
  snap.pucks[0].agent.state = "idle";
  await page.evaluate(s => window.mc.update(s), snap);
  await page.hover(".cell[data-dock='plan-a']");
  assert.equal(await cardNext(page), "Address review threads", "the last step stays up instead of Please wait…");
  const btn = () => page.$eval("#hcard .btn.nx", b => ({disabled: b.disabled, old: b.classList.contains("old"), busy: b.getAttribute("aria-busy"),
    title: b.title, cap: getComputedStyle(b, "::before").content}));
  const st = await btn();
  assert.ok(st.disabled && st.old && st.busy === "true", JSON.stringify(st));
  assert.match(st.cap, /Updating/); assert.match(st.title, /^Out of date, updating: Reply to the 2 open threads/);
  assert.equal((await posts(page, "suggest")).length, 1, "the card asks for the current one (the app joins its background run)");
  // Next step's own path (a click while it was Please wait…) never sends the old prompt: it waits for the current one and runs that
  await page.evaluate(() => nextStep("plan-a"));
  assert.equal((await posts(page, "run")).length, 0, "ran a step written for an earlier state");
  // a later snapshot still without the new one leaves it as it is (no churn, no second ask)
  await page.evaluate(s => window.mc.update(s), snap);
  assert.equal(await cardNext(page), "Address review threads");
  assert.equal((await posts(page, "suggest")).length, 1);
  await page.evaluate(() => window.mc.suggest({name: "plan-a", sig: "plan-aidle", key: "k1", label: "Fix lint job", prompt: "Fix the lint job."}));
  assert.deepEqual((await posts(page, "run")).map(m => m.prompt), ["Fix the lint job."], "the click ran the current step once it landed");
  await page.evaluate(() => window.mc.ran({name: "plan-a", ok: true}));
  // its agent comes and goes (sig moves) but the step is the same (suggest_key): the snapshot's step stands and nothing is asked
  Object.assign(snap.pucks[0], {sig: "plan-adone", suggestion: {label: "Fix lint job", prompt: "Fix the lint job."}, suggestion_stale: undefined});
  snap.pucks[0].agent.state = "done";
  await page.evaluate(s => window.mc.update(s), snap);
  await page.evaluate(() => { hideCard(); document.body.append(hoverCard(puckOf("plan-a"))) });
  assert.equal(await cardNext(page), "Fix lint job");
  const fresh = await btn();
  assert.ok(!fresh.disabled && !fresh.old && fresh.busy === null && !/Updating/.test(fresh.cap), JSON.stringify(fresh));
  assert.equal((await posts(page, "suggest")).length, 1, "asked again for a step its key already has");
});

test("hover card: the recommendation shows when it's on you; the steps bar opens a checklist with what's after merge", async page => {
  await page.evaluate(() => { const p = puckOf("plan-a"); Object.assign(p, {agent: {...p.agent, state: "idle"}, owner: "me", step: "deploy", step_index: 2,
    steps: ["mr_open", "merge", "deploy"], advice: "Once it's true, sign off deploy in the chat."}); hideCard(); document.body.append(hoverCard(p)) });
  assert.match(await page.textContent("#hcard .rec"), /sign off deploy/);
  assert.equal(await page.$("#hcard .chk"), null, "checklist open before asked");
  await page.click("#hcard .sbar");
  assert.equal(await page.getAttribute("#hcard .sbar", "aria-expanded"), "true");
  assert.deepEqual(await page.$$eval("#hcard .chk li", l => l.map(e => e.className + ":" + e.textContent)),
    ["ok:✓done: Implement & open MR", "ok:✓done: Merged", "sep:After merge", "cur:●now: Deploy · on you"]);
  assert.equal(await page.evaluate(() => localStorage.getItem("stepsOpen")), "1");
  await page.focus("#hcard .sbar"); await page.keyboard.press("Enter"); await page.waitForTimeout(300);
  assert.ok(await page.$("#hcard") && !(await page.$("#hcard .chk")), "Enter closes the checklist and the card stays");
  await page.keyboard.press("Enter");
  // a step with no rule (advice null): the model's line, from the snapshot's suggestion or when it lands; none from an older step
  await page.evaluate(() => { const p = puckOf("plan-a"); p.advice = null; ui.sug["plan-a"] = {sig: "old", prompt: "x", advice: "Stale."}; hideCard(); document.body.append(hoverCard(p)) });
  assert.equal(await page.textContent("#hcard .rec"), "RecommendedWorking one out…");
  await page.evaluate(() => window.mc.suggest({name: "plan-a", sig: puckOf("plan-a").sig, prompt: "Deploy it.", label: "Deploy", advice: "Run the deploy job, then sign off."}));
  assert.equal(await page.textContent("#hcard .rec"), "RecommendedRun the deploy job, then sign off.");
  await page.evaluate(() => { window.mc.suggest({name: "plan-a", sig: puckOf("plan-a").sig, prompt: "Deploy it.", label: "Deploy", advice: ""}); hideCard(); document.body.append(hoverCard(puckOf("plan-a"))) });
  assert.equal(await page.$("#hcard .rec"), null, "the model had nothing to add: no block");
  await page.evaluate(() => { const p = puckOf("plan-a"); p.advice = ""; p.steps = []; hideCard(); document.body.append(hoverCard(p)) });
  assert.equal(await page.$("#hcard .rec"), null, "a recommendation when it isn't on you");
  assert.equal(await page.$("#hcard .sbar"), null, "a lifecycle bar for a tree with no lifecycle");
});

test("hover card: the lifecycle line says where the change is and who holds it; the button says the move until its prompt is written", async page => {
  const card = life => page.evaluate(life => { const p = puckOf("plan-a"); p.agent.state = "idle"; p.life = life; hideCard(); document.body.append(hoverCard(p)) }, life);
  await page.evaluate(() => { delete ui.sug["plan-a"] });
  await card({stage_name: "Review", sub_name: "Open for review", holder: "you", pile: "yours", suggestion: {label: "Pick a milestone", kind: "you"},
    do: "!12 has no milestone, and no single release stands out. Pick the milestone it ships in."});
  assert.equal(await page.textContent("#hcard .lf"), "Review › Open for review · held by you");
  // greyed out with the lifecycle's move, not "Please wait…"; once written, the label is what the prompt a click sends will do
  assert.equal(await page.textContent("#hcard .btn.nx"), "Pick a milestone");
  assert.equal(await page.$eval("#hcard .btn.nx", b => b.disabled), true);
  await page.evaluate(() => window.mc.suggest({name: "plan-a", prompt: "List the open release milestones.", label: "List milestones", sig: puckOf("plan-a").sig}));
  assert.equal(await page.textContent("#hcard .btn.nx"), "List milestones");
  assert.equal(await page.$eval("#hcard .btn.nx", b => b.disabled), false);
  await page.click("#hcard .btn.nx");
  assert.deepEqual((await posts(page, "run")).map(m => m.prompt), ["List the open release milestones."]);
  // nobody holds a finished change, and one that isn't on the path has no line
  await card({stage_name: "Land", sub_name: "Merged", holder: null, pile: "done", suggestion: null});
  assert.equal(await page.textContent("#hcard .lf"), "Land › Merged");
  await card({stage_name: null, sub_name: null, holder: null, pile: "parked", suggestion: null});
  assert.equal(await page.$("#hcard .lf"), null);
  await card(undefined);  // a snapshot from before lifestage.py
  assert.equal(await page.$("#hcard .lf"), null);
});

test("hover card button: a failed step leaves a button that asks again", async page => {
  await page.evaluate(() => { puckOf("plan-a").agent.state = "idle"; document.body.append(hoverCard(puckOf("plan-a"))) });
  await page.evaluate(() => window.mc.suggest({name: "plan-a", error: "claude timed out"}));
  assert.equal(await page.textContent("#hcard .btn.nx"), "Run next step");
  await page.click("#hcard .btn.nx");
  assert.equal((await posts(page, "suggest")).length, 2, "the click asked again");
  await page.evaluate(() => window.mc.suggest({name: "plan-a", prompt: "rebase and push", sig: "plan-awaiting"}));
  assert.deepEqual((await posts(page, "run")).map(m => m.prompt), ["rebase and push"], "ran once it was written");
});

test("keyboard: a focused hex shows its card, Esc closes it", async page => {
  await page.focus(".cell[data-name='plan-b']");
  await page.waitForSelector("#hcard[data-name='plan-b']");
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#hcard"), null);
});

test("drag: Esc cancels it, nothing docks", async page => {
  const b = await page.locator(".cell[data-name='plan-b']").boundingBox();
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2); await page.mouse.down();
  await page.mouse.move(1300 - 30, 400, {steps: 5});
  assert.equal(await page.evaluate(() => document.body.classList.contains("dockhot")), true);
  await page.keyboard.press("Escape"); await page.mouse.up();
  assert.equal(await page.evaluate(() => ui.dock.length + document.querySelectorAll(".ghost").length + document.body.classList.contains("dragging")), 0);
});

test("answer: Send is disabled until there's text, and the reply box grows with it", async page => {
  await page.evaluate(() => openAnswer("plan-a"));
  assert.equal(await page.isDisabled("#asend"), true);
  const h0 = await page.evaluate(() => document.getElementById("areply").offsetHeight);
  await page.fill("#areply", "one\ntwo\nthree\nfour\nfive\nsix");
  assert.equal(await page.isDisabled("#asend"), false);
  assert.ok(await page.evaluate(() => document.getElementById("areply").offsetHeight) > h0, "the textarea didn't grow");
});

test("answer: the chosen option says Sending… until the agent picks it up", async page => {
  await page.evaluate(() => { openAnswer("plan-a"); window.mc.asked({name: "plan-a", question: "Which one?", options: [{label: "Left"}, {label: "Right"}]}) });
  await page.click(".aopts button:has-text('Right')");
  assert.equal((await posts(page, "answer")).pop().text, "Right");
  assert.match(await page.textContent(".aopts button.on"), /Sending…/);
});

const QS = [{header: "Backoff", question: "How should deliveries retry?", options: [{label: "Exponential (Recommended)", description: "Doubling from 1m"}, {label: "Fixed"}]},
  {header: "Migration", question: "Add the column here?", options: [{label: "Yes"}, {label: "Split it out"}]},
  {header: "Tests", question: "Which tests?", multiSelect: true, options: [{label: "Unit"}, {label: "Integration"}, {label: "Load"}]}];
const BATCH = {name: "plan-a", kind: "menu", chat: "4", question: "How should deliveries retry?", options: [{key: "1", label: "Exponential (Recommended)"}, {key: "2", label: "Fixed"}], questions: QS};
test("answer: several questions get a tab each; a pick opens the next, digits pick, Review lists them, ⌘↵ sends them as one batch", async page => {
  await page.evaluate(m => { openAnswer("plan-a"); window.mc.asked(m) }, BATCH);
  assert.deepEqual(await page.$$eval(".atab", es => es.map(e => e.textContent)), ["1Backoff", "2Migration", "3Tests", "Review"]);
  assert.match(await page.textContent(".aopts.pick button:first-child"), /^1Exponential\s*Recommended\s*Doubling from 1m$/, "a keycap, the label, its Recommended tag and its detail");
  assert.ok(await page.$("#achat"), "Chat about this stays on offer");
  assert.equal(await page.isDisabled("#asend"), true, "nothing sends until every question has an answer");
  await page.fill("#aother", "Every 10m"); await page.press("#aother", "Enter");
  assert.equal(await page.textContent(".abq .aq"), "Add the column here?", "a typed answer moves on with Enter");
  await page.click(".aopts.pick button:has-text('Split it out')");
  assert.equal(await page.textContent(".abq .aq"), "Which tests?", "a one-of pick opens the next question");
  await page.keyboard.press("1"); await page.keyboard.press("2");
  assert.deepEqual(await page.$$eval(".aopts.pick button.on .lbl", es => es.map(e => e.textContent)), ["Unit", "Integration"], "a multi-select toggles and stays");
  await page.keyboard.press("ArrowRight");
  assert.match(await page.textContent(".arev"), /Backoff.*Every 10m.*Migration.*Split it out.*Tests.*Unit, Integration/);
  assert.equal(await page.textContent(".acount"), "3 of 3 answered");
  await page.keyboard.press("Meta+Enter");
  const sent = (await posts(page, "answer")).pop();
  assert.equal(sent.batch, true);
  assert.deepEqual(JSON.parse(sent.text).answers.map(a => [a.header, a.keys.join(), a.labels.join(), a.text, a.multi]),
    [["Backoff", "", "", "Every 10m", false], ["Migration", "2", "Split it out", "", false], ["Tests", "1,2", "Unit,Integration", "", true]]);
  assert.equal(await page.isDisabled("#asend"), true, "no second send while it goes");
});

test("answer: sending moves the sheet on to the next agent that needs you; its top line says sending, then failed with Retry, then sent", async page => {
  const s = JSON.parse(JSON.stringify(SNAP)); Object.assign(s.pucks[1], {state: "needs"}); Object.assign(s.pucks[1].agent, {state: "waiting", last: "Ship it?"});
  await page.evaluate(s => mc.update(s), s);
  assert.ok((await posts(page, "ask")).some(m => m.name === "plan-b"), "its question is fetched as it starts waiting, before any sheet opens");
  await page.evaluate(() => window.mc.asked({name: "plan-b", kind: "prompt", question: "Ship it?", options: [], suggest: true}));
  assert.ok(!(await posts(page, "ask")).some(m => m.suggest), "a prefetch never makes the model call for suggestions");
  await page.evaluate(() => { openAnswer("plan-a"); window.mc.asked({name: "plan-a", kind: "menu", question: "Which one?", options: [{key: "1", label: "Left"}, {key: "2", label: "Right"}]}) });
  assert.equal(await page.textContent(".sheet .awaitn"), "2 waiting");
  await page.focus("#ahead"); await page.keyboard.press("2");  // one question: the digit sends, as a click does
  assert.equal((await posts(page, "answer")).pop().text, "2");
  assert.equal(await page.textContent(".sheet h2"), "Beta", "on to the next one at once");
  assert.ok(await page.evaluate(() => !!document.activeElement.closest(".sheet")), "the keys still reach the sheet");
  assert.deepEqual((await posts(page, "ask")).filter(m => m.suggest).map(m => m.name), ["plan-b"], "on screen now: its suggestions are asked for");
  await page.keyboard.press("1");
  assert.equal((await posts(page, "answer")).length, 1, "a second tap right after the move never answers the next agent");
  await page.evaluate(() => mc.asked({name: "plan-b", kind: "menu", question: "Ship it?", options: [{key: "1", label: "Yes"}, {key: "2", label: "No"}]}));
  await page.evaluate(() => { ui.answerAt = Date.now(); document.querySelector(".sheet .aopts button").click() });
  assert.equal((await posts(page, "answer")).length, 1, "nor a second click");
  assert.match(await page.textContent(".anote"), /Sending “Right” to plan-a…/);
  await page.evaluate(() => window.mc.answered({name: "plan-a", error: "the agent's menu didn't close; answer it in its workspace"}));
  assert.match(await page.textContent(".anote.bad"), /plan-a didn't get “Right”: the agent's menu didn't close; answer it in its workspace\./);
  assert.equal(await page.$(".toast"), null, "the sheet's line says it: no toast as well");
  await page.click(".anote button:has-text('Retry')");
  const again = (await posts(page, "answer")).pop();
  assert.deepEqual([again.name, again.text], ["plan-a", "2"]);
  await page.evaluate(() => window.mc.answered({name: "plan-a", ok: true}));
  assert.match(await page.textContent(".anote"), /Sent “Right” to plan-a\./);
  await page.waitForTimeout(2000);
  assert.equal(await page.textContent(".sheet h2"), "Beta", "the sent one's close timer leaves the next agent's sheet be");
  await page.keyboard.press("j");
  assert.equal(await page.textContent(".sheet h2"), "Alpha", "J: the next agent that needs you");
  await page.evaluate(() => { closeAnswer(); openAnswer("plan-b") });
  assert.equal(await page.$(".anote"), null, "a sheet opened afresh carries no old line");
});
test("answer sheet: the agent's next question keeps it open past the last answer's close", async page => {
  await page.evaluate(() => { openAnswer("plan-a"); window.mc.asked({name: "plan-a", kind: "prompt", question: "Run the tests?", options: []}) });
  await page.fill("#areply", "yes"); await page.keyboard.press("Enter");
  await page.evaluate(() => window.mc.answered({name: "plan-a", ok: true}));
  await page.evaluate(() => { const s = JSON.parse(JSON.stringify(ui.snap)), p = s.pucks.find(x => x.name === "plan-a"); s.ts += 1; p.sig += "n"; p.agent.since += 60000; p.agent.last = "Lint too?"; window.mc.update(s);
    window.mc.asked({name: "plan-a", kind: "prompt", question: "Lint too?", options: []}) });
  await page.click("#areply"); await page.keyboard.type("only the ");
  await page.waitForTimeout(2000);
  await page.keyboard.type("big ones");
  assert.equal(await page.inputValue("#areply"), "only the big ones");
});

test("answer: Retry is gone once the agent has moved on to another question; one multi-select question says 1 answer", async page => {
  const s = JSON.parse(JSON.stringify(SNAP)); Object.assign(s.pucks[1], {state: "needs"}); Object.assign(s.pucks[1].agent, {state: "waiting", last: "Ship it?"});
  await page.evaluate(s => mc.update(s), s);
  await page.evaluate(() => { openAnswer("plan-a"); mc.asked({name: "plan-a", kind: "menu", question: "Which tests?", options: [{key: "1", label: "Unit"}],
    questions: [{header: "Tests", question: "Which tests?", multiSelect: true, options: [{label: "Unit"}, {label: "Load"}]}]}) });
  assert.match(await page.textContent(".abox small"), /^Claude asked a question/);
  await page.focus("#ahead"); await page.keyboard.press("1"); await page.keyboard.press("Meta+Enter");
  assert.match(await page.textContent(".anote"), /Sending 1 answer to plan-a…/);
  await page.evaluate(() => mc.answered({name: "plan-a", error: "picker gone"}));
  s.pucks[0].agent.since = 1700000999999; s.pucks[0].agent.last = "Something new?";
  await page.evaluate(s => { mc.update(s); ui.answering = "plan-a"; render(); ui.answering = "plan-b"; render() }, s);  // it asked again, and its sheet read the new question
  const before = (await posts(page, "answer")).length;
  await page.click(".anote button:has-text('Retry')");
  assert.equal((await posts(page, "answer")).length, before, "nothing resent to a question that's gone");
  assert.equal(await page.$(".anote"), null);
});

test("answer: an end-of-turn message shows at once; its suggested replies come from a second ask and hold their place meanwhile", async page => {
  await page.evaluate(() => { openAnswer("plan-a"); window.mc.asked({name: "plan-a", kind: "prompt", question: "Mark it ready?", options: [], suggest: true}) });
  assert.equal((await posts(page, "ask")).pop().suggest, true);
  assert.match(await page.textContent(".asug"), /Suggesting replies…/);
  assert.equal(await page.isDisabled("#areply"), false, "the reply box works meanwhile");
  await page.evaluate(() => window.mc.asked({name: "plan-a", error: "model timed out"}));
  assert.equal(await page.textContent(".aq"), "Mark it ready?", "a failed suggestion call keeps the message");
  assert.equal(await page.$(".asug"), null);
  await page.evaluate(() => { askOf("plan-a").suggesting = true; render() });
  await page.evaluate(() => window.mc.asked({name: "plan-a", kind: "prompt", question: "Mark it ready?", options: [{key: "", label: "Mark it ready"}, {key: "", label: "I'll read the diff"}]}));
  assert.equal(await page.$(".asug"), null);
  assert.deepEqual(await page.$$eval(".aopts.chips .lbl", es => es.map(e => e.textContent)), ["Mark it ready", "I'll read the diff"]);
  await page.focus("#ahead"); await page.keyboard.press("2");
  assert.equal((await posts(page, "answer")).pop().text, "I'll read the diff");
});

test("answer: Chat about this opens a chat in the answer box, keeps the sheet open, and the thread carries on until an option is chosen (#173)", async page => {
  const MENU = {name: "plan-a", question: "Which way?", kind: "menu", chat: "3", options: [{key: "1", label: "Keep it"}, {key: "2", label: "Port it"}]};
  await page.evaluate(m => { openAnswer("plan-a"); window.mc.asked(m) }, MENU);
  assert.deepEqual(await page.$$eval(".aopts button .lbl", es => es.map(e => e.textContent)), ["Keep it", "Port it"], "Chat about this isn't an answer option");
  assert.equal(await page.$("#areply"), null, "a picker has no reply box until you choose to chat");
  await page.click("#achat");
  assert.equal(await page.evaluate(() => document.activeElement.id), "areply", "the composer takes the caret");
  await page.click("#aback");
  assert.equal(await page.$("#areply"), null, "Back to the options closes it");
  await page.click("#achat");
  await page.fill("#areply", "Why not both?");
  await page.press("#areply", "Enter");
  assert.deepEqual((await posts(page, "answer")).pop(), {cmd: "answer", name: "plan-a", text: "Why not both?", chat: true});
  await page.evaluate(() => window.mc.answered({name: "plan-a", ok: true}));
  await page.waitForTimeout(2000);
  assert.ok(await page.$(".sheet .abox"), "a chat keeps the sheet open for the reply");
  assert.deepEqual(await page.$$eval(".athread p", es => es.map(e => [e.className, e.textContent]).reverse()), [["ag", "Which way?"], ["you", "Why not both?"]]);
  // the agent works, then replies and ends its turn at its prompt, which Orca calls "done": the chat goes on, with nothing to ask the host
  const at = (state, last, dt) => page.evaluate(([state, last, dt, s]) => { Object.assign(s.pucks[0].agent, {state, since: s.pucks[0].agent.since + dt}, last ? {last} : {}); s.pucks[0].state = state === "waiting" ? "needs" : "working"; window.mc.update(s) }, [state, last, dt, JSON.parse(JSON.stringify(SNAP))]);
  await at("working", "", 500);
  assert.match(await page.textContent(".sheet"), /The agent is replying…/);
  const asks = (await posts(page, "ask")).length;
  await at("done", "…the review. Port it?", 1000);
  assert.equal((await posts(page, "ask")).length, asks + 1, "a reply at its prompt is fetched in full (the stream cuts it to 400 characters)");
  await page.evaluate(() => window.mc.asked({name: "plan-a", question: "Both would double the review. Port it?", kind: "prompt", options: []}));
  assert.equal(await page.$$eval(".athread p", es => es.length), 2, "the thread carried over");
  assert.match(await page.textContent("#aq"), /double the review/);
  assert.match(await page.textContent(".sheet .shd small"), /replied/);
  assert.match(await page.textContent(".acard[data-name='plan-a'] button.open"), /Answer/, "its card offers the chat again");
  await page.fill("#areply", "And the tests?");
  await page.click("#asend");
  assert.deepEqual((await posts(page, "answer")).pop(), {cmd: "answer", name: "plan-a", text: "And the tests?", chat: true}, "a chat message at its prompt (dash.py sends it as a plain message)");
  await page.evaluate(() => window.mc.answered({name: "plan-a", ok: true}));
  assert.equal(await page.$$eval(".athread p", es => es.length), 4);
  assert.equal(await page.isDisabled("#areply"), true, "no second message before the agent picks up the first");
  // it replies, then asks again with its picker: its reply shows above the question; choosing an option answers it and ends the chat
  await at("working", "", 1500);
  await at("waiting", "Tests stay as they are.", 2000);
  assert.equal(await page.isDisabled("#areply"), true, "in a chat, the composer waits to know whether a picker is up");
  await page.evaluate(m => window.mc.asked({...m, said: "Tests stay as they are."}), MENU);
  assert.equal(await page.$("#achat"), null, "already chatting: the composer is open, no second Chat button");
  assert.match(await page.textContent(".athread p:first-child"), /Tests stay as they are/, "its reply before the picker is in the thread");
  assert.ok(await page.$("#areply") && !(await page.isDisabled("#areply")), "you can keep chatting over the picker");
  await page.click(".aopts button:has-text('Port it')");
  assert.deepEqual((await posts(page, "answer")).pop(), {cmd: "answer", name: "plan-a", text: "2", pick: true});
  await page.evaluate(() => window.mc.answered({name: "plan-a", ok: true}));
  assert.equal(await page.evaluate(() => askOf("plan-a").chat), null, "an option ends the chat");
  assert.deepEqual(page._errs, []);
});

test("answer: in a chat, only a 'done' newer than your message is the agent's reply (#173)", async page => {
  await page.evaluate(() => { openAnswer("plan-a"); window.mc.asked({name: "plan-a", question: "Which way?", kind: "menu", chat: "3", options: [{key: "1", label: "Keep it"}]}) });
  await page.click("#achat"); await page.fill("#areply", "Why?"); await page.press("#areply", "Enter");
  const t0 = await page.evaluate(() => { const t = Date.now(); window.mc.answered({name: "plan-a", ok: true, since: t}); return t });
  const done = (since, last) => page.evaluate(([since, last, s]) => { Object.assign(s.pucks[0].agent, {state: "done", since, last}); s.pucks[0].state = "working"; window.mc.update(s) }, [since, last, JSON.parse(JSON.stringify(SNAP))]);
  const asks = (await posts(page, "ask")).length;
  await done(t0, "What would you like to clarify?");  // its own turn after "Chat about this", ended before your message went in
  assert.equal((await posts(page, "ask")).length, asks, "not a reply to your message");
  assert.match(await page.textContent(".sheet"), /Waiting for the agent to pick it up/);
  await done(t0 + 5000, "Because of the release.");
  assert.equal((await posts(page, "ask")).length, asks + 1, "its reply");
  await page.evaluate(() => window.mc.asked({name: "plan-a", question: "Because of the release.", kind: "prompt", options: []}));
  await done(t0 + 9000, "Background task finished.");  // a turn you didn't start (a background task woke it)
  assert.equal((await posts(page, "ask")).length, asks + 1, "not a reply: you sent nothing since");
  assert.deepEqual(page._errs, []);
});

test("answer: mid-send the chat says Sending… while the agent works; a chat you never sent never needs you (#173)", async page => {
  const MENU = {name: "plan-a", question: "Which way?", kind: "menu", chat: "3", options: [{key: "1", label: "Keep it"}]};
  const state = st => page.evaluate(([st, s]) => { s.pucks[0].agent.state = st; s.pucks[0].agent.since += 1000; s.pucks[0].state = "working"; window.mc.update(s) }, [st, JSON.parse(JSON.stringify(SNAP))]);
  await page.evaluate(m => { openAnswer("plan-a"); window.mc.asked(m) }, MENU);
  await page.click("#achat");
  await state("done");  // you opened a chat, sent nothing, and the agent finished another way
  assert.equal(await page.evaluate(() => asking(puckOf("plan-a"))), false, "an unsent chat isn't a question");
  await page.evaluate(([m, s]) => { ui.ask = {}; window.mc.update(s); openAnswer("plan-a"); window.mc.asked(m) }, [MENU, JSON.parse(JSON.stringify(SNAP))]);
  await page.click("#achat"); await page.fill("#areply", "Why?"); await page.press("#areply", "Enter");
  await state("working");  // dash.py is still waiting out the agent's own "Chat about this" turn
  assert.match(await page.textContent(".sheet"), /Sending…/);
  assert.deepEqual(await page.$$eval(".athread p", es => es.map(e => e.textContent).reverse()), ["Which way?", "Why?"], "your message shows while it goes in");
  await page.evaluate(() => window.mc.answered({name: "plan-a", error: "the agent is still busy; send it again in a moment"}));
  assert.match(await page.textContent(".sheet"), /still busy.*Your message is kept/, "a failed first message keeps the chat (its picker may be gone)");
  await state("done");  // its own "Chat about this" turn ended: the chat is there to send it again
  await page.evaluate(() => window.mc.asked({name: "plan-a", question: "What would you like to clarify?", kind: "prompt", options: []}));
  assert.equal(await page.inputValue("#areply"), "Why?", "the draft is still there");
  assert.equal(await page.evaluate(() => asking(puckOf("plan-a"))), true);
  assert.deepEqual(page._errs, []);
});

test("answer: a chat ends on a permission prompt or when the agent goes away, and never spins on 'replying' (#173)", async page => {
  const MENU = {name: "plan-a", question: "Which way?", kind: "menu", chat: "3", options: [{key: "1", label: "Keep it"}, {key: "2", label: "Port it"}]};
  const chat = async () => {
    await page.evaluate(m => { openAnswer("plan-a"); window.mc.asked(m) }, MENU);
    await page.click("#achat"); await page.fill("#areply", "Why?"); await page.press("#areply", "Enter");
    await page.evaluate(() => window.mc.answered({name: "plan-a", ok: true}));
  };
  await chat();
  await page.evaluate(s => { s.pucks[0].agent.since += 1000; window.mc.update(s) }, JSON.parse(JSON.stringify(SNAP)));
  await page.evaluate(m => window.mc.asked({...m, chat: null, question: "Allow Bash: rm -rf build?", options: [{key: "1", label: "Yes"}, {key: "2", label: "No"}]}), MENU);
  assert.equal(await page.evaluate(() => askOf("plan-a").chat), null, "a permission prompt ends the chat");
  assert.equal(await page.$("#areply"), null, "and takes no text");
  await page.evaluate(() => { ui.ask = {}; closeAnswer() });
  await chat();
  await page.evaluate(s => { s.pucks[0].agent.state = "idle"; s.pucks[0].state = "working"; window.mc.update(s) }, JSON.parse(JSON.stringify(SNAP)));
  assert.doesNotMatch(await page.textContent(".sheet"), /replying/);
  assert.equal(await page.evaluate(() => askOf("plan-a").chat), null);
  assert.deepEqual(page._errs, []);
});

test("connecting: after 15s with no update it says so, and Retry says hello to the app again", async page => {
  await page.clock.install();
  await page.evaluate(() => { ui.snap = null; armConn(); render() });
  assert.equal(await page.locator("#retry").count(), 0, "Retry before the 15s are up");
  assert.equal(await page.isVisible("#connset"), false, "Settings before 5s");
  await page.clock.fastForward(5000);
  assert.equal(await page.isVisible("#connset"), true, "no Settings 5s in");
  await page.clock.fastForward(10000);
  assert.match(await page.textContent("#main"), /Workspace update timed out/);
  const n = (await posts(page, "ready")).length;
  await page.click("#retry");
  assert.equal((await posts(page, "ready")).length, n + 1);
  assert.deepEqual(await page.evaluate(() => { const b = document.getElementById("retry"); return [b.disabled, b.textContent] }), [true, "Retrying…"], "Retry left the screen while retrying");
  await page.clock.fastForward(15000);
  assert.equal(await page.evaluate(() => document.activeElement.id), "retry", "a failed retry hands focus back to Retry");
  assert.equal(await page.evaluate(() => CONN.refocus), false, "the refocus flag outlived its retry");
  await page.click("#retry");
  await page.evaluate(() => window.mc.update({error: "Greenlight needs Python 3.12 or later"}));
  await page.clock.fastForward(15000);
  assert.match(await page.textContent("#main"), /Couldn’t load your workspaces.*needs Python 3\.12/, "the host's own reason is shown");
  assert.match(await page.textContent("body"), /Couldn’t load(?! your)/, "the footer names the same failure, not a timeout");
  // a late error arriving after the 15s timeout replaces the generic timeout screen and keeps focus
  await page.click("#retry");
  await page.clock.fastForward(15000);
  assert.match(await page.textContent("#main"), /Workspace update timed out/);
  assert.equal(await page.evaluate(() => document.activeElement.id), "retry");
  await page.evaluate(() => window.mc.update({error: "Can’t reach devbox over ssh."}));
  assert.match(await page.textContent("#main"), /Couldn’t load your workspaces.*Can’t reach devbox over ssh/, "a late error updates the failed screen");
  assert.equal(await page.textContent("#foot .live"), "Couldn’t load", "and the footer with it");
  assert.equal(await page.evaluate(() => document.activeElement.id), "retry", "rerendering on a late error keeps focus on Retry");
});

test("the bar offers Overview and List; a stored view that's gone (the old CI or tasks view) opens on Overview", async page => {
  assert.deepEqual(await page.$$eval("#bar .seg button", es => es.map(e => e.textContent)), ["Overview", "List"]);
  for (const [view, on] of [["ci", ["Overview"]], ["tasks", ["Overview"]], ["list", ["List"]], ["fullsend", []]]) {
    const p = await boot(page.context().browser(), {view});
    try {
      assert.deepEqual(await p.$$eval("#bar .seg button[aria-pressed=true]", es => es.map(e => e.textContent)), on, view);
      assert.deepEqual(p._errs, [], view);
    } finally { await p.close() }
  }
  // Legacy tasks payloads, stale mc.glance("tasks") calls, and saved relaunch view="tasks" stay harmless no-ops.
  await page.evaluate(s => {
    mc.update({...s, tasks: [{id: "t-legacy01", text: "Legacy task", status: "open", stalled: true}]});
    mc.glance("tasks");
    mc.restoreState({view: "tasks"});
  }, SNAP);
  assert.deepEqual(await page.$$eval("#bar .seg button[aria-pressed=true]", es => es.map(e => e.textContent)), ["Overview"]);
  assert.equal(await page.locator("#bar .seg button[data-view=tasks]").count(), 0);
  assert.equal(await page.locator("#chief-list").count(), 0);
  assert.deepEqual(page._errs, []);
});
/* ---------- Runway ---------- */
async function pickAsk(p, text){  // Runway shows one question whole and names the next few: bring this one up
  for (let i = 0; i < 4 && !await p.locator(".rwycard", {hasText: text}).count(); i++) await p.click("#rwy-n-" + i);
  assert.equal(await p.locator(".rwycard", {hasText: text}).count(), 1, text); await p.waitForTimeout(450);
}
const runwaySnap = () => {
  const now = Math.floor(Date.now() / 1000), mr = (iid, source_branch, target_branch, over) => ({iid, state: "opened", title: `Draft: feat(x): part ${iid} (#${iid})`, source_branch, target_branch, role: "author", ...over});
  const idle = (n, goal, over) => ({...puck(n, goal, "idle"), ...over});
  return {ts: 1, scanned: 1, pucks: [
    puck("ask", "Pick a store", "waiting"),
    {...puck("base", "Base", "working"), full_send: true, full_send_since: now - 7200, mr: mr(1, "b-one", "main"), activity: [{ts: now - 60, kind: "decided", step: "ci_green", summary: "Chief retried the job", ok: true}]},
    idle("top", "Top", {mr: mr(2, "b-two", "b-one", {state: "merged"}), state: "done", activity: [{ts: now - 90, kind: "merge", summary: "Merged #2", ok: true}]}),
    idle("quiet", "Quiet one"), idle("rev", "", {goal: "Review", step: "review", mr: mr(9, "x", "main", {role: "review"})}),
    idle("parked", "Later", {hidden: true})]};
};
test("Runway: only the picked projects' goals, questions, merges and decisions, and a new pick shows at once", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(), other = s.pucks.map(q => ({...q, name: "o-" + q.name, path: "/o/" + q.name, project: "acme/other", repo: "other", goal: q.goal && "Other " + q.goal,
      mr: q.mr && {...q.mr, title: `Other part ${q.mr.iid}`}, activity: (q.activity || []).map(e => ({...e, summary: "Other " + e.summary}))}));
    s.pucks = [...s.pucks.map(q => ({...q, repo: "widgets"})), ...other];
    const ask = (id, ws) => ({id, text: `Question ${id}?`, options: ["A", "B"], ws, ts: 1}), text = () => p.textContent("#main");
    await p.evaluate(([s, pings]) => { mc.update(s); mc.decisions({pings}) }, [s, [ask("mine", ["base"]), ask("theirs", ["o-base"])]]);
    assert.match(await text(), /Other/, "every project: both");
    await p.evaluate(() => mc.paths(["/w/base"], ["widgets"]));
    assert.doesNotMatch(await text(), /Other|theirs/, "one picked: nothing of the other's");
    assert.match(await text(), /Part 1/);
    await p.evaluate(() => mc.paths(["/o/base"], ["other"]));
    assert.match(await text(), /Other/);
    assert.doesNotMatch(await text(), /Question mine|Pick a store(?!.*Other)/, "the other picked: only its own");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: what Chief drives is a track, every other goal is one row: stacked parts are one, reviews are counted, parked work is left out", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    await p.evaluate(s => mc.update(s), runwaySnap());
    assert.deepEqual(await p.$$eval("li.rwytrack .rwyname", es => es.map(e => e.textContent)), ["Part 1"], "the forge's shorthand is gone");
    assert.equal(await p.textContent("li.rwytrack .rwyfor"), "2h", "how long Chief has had it");
    assert.equal(await p.locator(".rwyt").count(), 0, "the goals Chief hasn't got are a count until you ask");
    await p.click("#rwy-goals");
    assert.deepEqual(await p.$$eval(".rwyt .rwyname", es => es.map(e => e.textContent)), ["Pick a store", "Quiet one"], "what needs you is first");
    assert.deepEqual(await p.$$eval(".rwyt .pill", es => es.map(e => e.textContent)), ["Needs you", "Quiet"]);
    assert.equal(await p.textContent(".rwyhead h1"), "One answer needed");
    assert.match(await p.textContent(".rwyhead p"), /^Chief has the one change\./);
    assert.match(await p.textContent(".rwyrest"), /1 review/);
    assert.match(await p.textContent("#rwy-merged"), /Part 2/);
    await p.click("#rwy-calls");
    assert.match(await p.textContent(".rwycalls"), /Retried the job/);
    assert.equal(await p.locator("#fsbox.on, #bar .seg:visible").count(), 0, "Center's own controls stay in Center");
    assert.deepEqual((await posts(p, "floor")).map(m => m.at), ["runway"], "the floor bar hears it once");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a question shows its context and what each answer does, and answering it there, by click, key or in words, calms the page", async page => {
  const text = "Where should a refund go?\n\nStage: Review\nTried: The sandbox took 5 days.\nWhy you: It's a promise to buyers.\n\nIf you pick:\n- To the card: Nothing for the buyer to do.\n- Store credit: Instant, but can't be taken out.\n\nRecommended: it's what buyers expect";
  const ping = {id: "q1", text, options: ["To the card", "Store credit"], ws: ["base"], ts: 1, suggest: {choice: "To the card", count: 0, agree: 0}};
  for (const [how, said] of [[p => p.click(".rwyopt:has-text('To the card')"), "To the card"], [p => p.keyboard.press("2"), "Store credit"], [async p => { await p.fill(".rwyreply input", "Ask 2 buyers first"); await p.keyboard.press("Enter") }, "Ask 2 buyers first"]]) {
    const p = await boot(page.context().browser(), {view: "runway"});
    try {
      await p.evaluate(([s, q]) => { mc.update(s); mc.decisions({pings: [q]}) }, [{...runwaySnap(), pucks: runwaySnap().pucks.slice(1)}, ping]);
      assert.equal(await p.textContent(".rwyhead h1"), "One answer needed");
      assert.equal(await p.textContent(".rwycard h2"), "Where should a refund go?");
      assert.match(await p.textContent(".rwycard dl"), /Tried.*sandbox took 5 days.*Why you.*promise to buyers.*Chief suggests.*what buyers expect/s);
      assert.deepEqual(await p.$$eval(".rwyopt > span", es => es.map(e => e.textContent)), ["To the card (recommended)Nothing for the buyer to do.", "Store creditInstant, but can't be taken out."]);
      await p.waitForTimeout(450);  // the guard against a click meant for what was here before
      await how(p);
      await p.waitForFunction(() => document.querySelector(".rwyhead h1").textContent === "Nothing needs you");
      assert.ok((await p.textContent(".rwyhead p")).startsWith(`Sent: “${said}”.`), await p.textContent(".rwyhead p"));
      assert.match(JSON.stringify(await p.evaluate(() => window.__posts)), new RegExp(said), "the app was told");
      assert.deepEqual(p._errs, []);
    } finally { await p.close() }
  }
});
test("Runway: a track is bright where the change moved since you last looked, whatever its repo calls the steps, and says when it was sent back", async page => {
  const now = Math.floor(Date.now() / 1000), p = await boot(page.context().browser(), {view: "runway", runway: JSON.stringify({seen: now - 7200, at: 1})});
  try {
    const go = (name, steps, step, moves) => ({...puck(name, name, "working"), full_send: true, full_send_since: now - 93600, steps, step, step_index: steps.indexOf(step),
      activity: moves.map(([ago, a, b]) => ({ts: now - ago, kind: "stage", ok: true, summary: `${a ? `1.0 ${a}/agent` : "(new)"} → 2.0 ${b}/agent`})).reverse()});
    const A = ["mr_open", "reviewed", "no_conflicts", "ci_green", "threads", "verified", "ready", "merge"], B = ["mr_open", "ci_green", "no_conflicts", "review_bot", "milestone", "ready", "merge"];
    await p.evaluate(s => mc.update(s), {ts: now, scanned: now, pucks: [go("fwd", A, "verified", [[9000, "mr_open", "reviewed"], [600, "reviewed", "verified"]]), go("still", A, "reviewed", [[9000, "mr_open", "reviewed"]]),
      go("back", A, "reviewed", [[9000, "mr_open", "verified"], [600, "verified", "reviewed"]]), go("early", B, "ci_green", [[9000, "mr_open", "ci_green"]]), go("new", B, "review_bot", [[600, "", "review_bot"]])]});
    const at = Object.fromEntries(await p.$$eval("li.rwytrack", es => es.map(e => [e.querySelector(".rwyname").textContent.toLowerCase(), {label: e.querySelector(".rwyline").getAttribute("aria-label"), bright: !!e.querySelector(".c"), say: e.querySelector(".rwysay").textContent, had: e.querySelector(".rwyfor").textContent}])));
    assert.match(at.fwd.label, /^In Try it out, moved since /); assert.ok(at.fwd.bright);
    assert.deepEqual([at.still.label, at.still.bright], ["In Review", false]);
    assert.deepEqual([at.back.label, at.back.bright, at.back.say], ["In Review", false, "Sent back to Review, 10m"]);
    assert.equal(at.early.label, "In Build", "checks that come before the review are part of building");
    assert.match(at.new.label, /^In Review, moved/); assert.equal(at.fwd.had, "26h");
    assert.equal((await p.$$eval("li.rwytrack .rwyname", es => es.map(e => e.textContent.toLowerCase()))).at(-1), "fwd", "closest to merging last");
    const order = async () => p.$$eval("li.rwytrack", es => es.map(e => [e.querySelector(".rwyname").textContent.toLowerCase(), e.querySelector(".rwyline").getAttribute("aria-label").match(/^In ([A-Z][a-z]+(?: it out)?)/)[1]]));
    const down = [["early", "Build"], ["new", "Review"], ["back", "Review"], ["still", "Review"], ["fwd", "Try it out"]];
    assert.deepEqual(await order(), down, "the earliest stage first: a change moves down as it goes");
    assert.match(await p.textContent(".rwyhead p"), /2 moved forward since you last looked/);
    await p.evaluate(() => { const s = structuredClone(ui.snap); for (const n of ["fwd", "still"]) { const f = s.pucks.find(x => x.name === n); f.agent = {...f.agent, state: "waiting", since: Date.now() - 6e4, last: "Which store?"} } s.scanned++; mc.update(s) });
    assert.match(await p.textContent("li.rwytrack:last-child .rwysay"), /^Waiting on your answer/);
    assert.deepEqual(await order(), down, "one that needs you keeps its place, even among same-stage peers: the card above is what asks");
    const tie = (name, since) => ({...go(name, A, "reviewed", []), full_send_since: since});
    await p.evaluate(s => mc.update(s), {ts: now, scanned: now + 2, pucks: [tie("aaa", now - 7200), tie("beta", now - 3600), tie("alpha", now - 3600)]});
    const tied = [["alpha", "Review"], ["beta", "Review"], ["aaa", "Review"]];
    assert.deepEqual(await order(), tied, "equal stage and transition time break by newer handoff then workspace identity");
    await p.evaluate(() => { const s = structuredClone(ui.snap); for (const n of ["beta", "aaa"]) { const f = s.pucks.find(x => x.name === n); f.agent = {...f.agent, state: "waiting", since: Date.now() - 6e4, last: "Which store?"} } s.scanned++; mc.update(s) });
    assert.deepEqual(await order(), tied, "waiting peers tied on stage and transition time keep their place too");
    // the same step: the highest PR number first, as a number, and one with no PR last
    await p.evaluate(s => mc.update(s), {ts: now, scanned: now + 9, pucks: [["nopr", 0], ["pr9", 9], ["pr100", 100], ["pr20", 20]].map(([name, iid]) => { const x = go(name, A, "reviewed", []); return {...x, mr: iid ? {...x.mr, iid, ref: "#" + iid, title: name} : null} })});
    assert.deepEqual(await p.$$eval("li.rwytrack .rwyname", es => es.map(e => e.textContent.toLowerCase())), ["pr100", "pr20", "pr9", "nopr"]);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: merges stay, newest first, until you clear them; each links to its PR and shows what wasn't checked", async page => {
  const now = Math.floor(Date.now() / 1000), p = await boot(page.context().browser(), {view: "runway"});
  try {
    const merged = (iid, ago, verify, url = `https://github.com/acme/widgets/pull/${iid}`) => ({...puck("m" + iid, "Change " + iid, "idle"), mr: {iid, ref: "#" + iid, forge: "github", web_url: url, title: "Change " + iid, state: "merged", merged_at: new Date((now - ago) * 1000).toISOString(), ...(verify ? {verify} : {})}});
    const all = ["bugs", "reliability", "security", "design", "clean_code"], quality = {...Object.fromEntries(all.map(k => [k, {state: "full", note: k + " note"}])), speed: {state: "none", note: "Nothing to time it with"}};
    const s = {ts: now, scanned: now, merged: [merged(1, 40 * 86400), merged(3, 60, {phase: "pass", scores: {goal_fit: {score: 5, note: "Works"}}, quality})], pucks: [merged(2, 3600, null, "javascript:alert(1)"), {...merged(3, 60), activity: []}]};
    await p.evaluate(s => mc.update(s), s);
    const names = () => p.$$eval(".rwym .rwyname", es => es.map(e => e.textContent));
    assert.deepEqual(await names(), ["Change 3", "Change 2", "Change 1"], "newest first, a cleaned-up workspace's too, one row each, and none too old");
    assert.deepEqual(await p.$$eval(".rwym .rwypr", es => es.map(e => [e.tagName, e.textContent, e.getAttribute("href")])), [["A", "#3", "https://github.com/acme/widgets/pull/3"], ["SPAN", "#2", null], ["A", "#1", "https://github.com/acme/widgets/pull/1"]]);
    assert.deepEqual(await p.$$eval(".rwysum", es => es.map(e => e.textContent)), ["Speed not checked", "No proof recorded", "No proof recorded"]);
    await p.click(".rwym:first-child .rwyname");
    assert.match(await p.textContent(".rwyproof"), /Does the jobWorks.*security note.*Speed: not checkedNothing to time it with/);
    await p.click(".rwym:nth-child(2) [aria-label^=Clear]");
    assert.deepEqual(await names(), ["Change 3", "Change 1"]);
    await p.click("#rwy-undo");
    assert.equal((await names()).length, 3);
    await p.click("#rwy-clear");
    assert.deepEqual(await names(), []);
    assert.match(await p.textContent("#rwy-merged"), /^Merged since .*Cleared 3 merged changes\./);
    const kept = await p.evaluate(() => dashSnapState().runway);
    await p.evaluate(s => mc.update(s), {...s, scanned: now + 1, merged: [...s.merged, merged(4, 5)]});
    assert.deepEqual(await names(), ["Change 4"], "a scan brings back nothing cleared");
    const q = await boot(page.context().browser(), {view: "loft"});  // the app's own copy, when the browser's was lost; and a floor saved under its old name
    try {
      await q.evaluate(([st, s]) => { mc.restoreState({view: "loft", runway: st}); mc.update(s) }, [kept, s]);
      assert.deepEqual([await q.locator(".rwy").count(), await q.locator(".rwym").count()], [1, 0]);
      assert.deepEqual(q._errs, []);
    } finally { await q.close() }
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: Merged hides down to its count, stays hidden through a scan and a restart, and a search still finds what's in it", async page => {
  const now = Math.floor(Date.now() / 1000), ctx = page.context().browser(), p = await boot(ctx, {view: "runway"});
  try {
    const merged = iid => ({...puck("m" + iid, "Change " + iid, "idle"), mr: {iid, ref: "#" + iid, forge: "github", title: "Change " + iid, state: "merged", merged_at: new Date((now - iid) * 1000).toISOString()}});
    const s = n => ({ts: now, scanned: now + n, merged: Array.from({length: n}, (_, i) => merged(i + 1)), pucks: []}), look = q => q.evaluate(() => [document.querySelectorAll(".rwym").length, document.querySelector("#rwy-merged h2 .muted").textContent, ["rwy-hide", "rwy-clear", "rwy-all"].filter(id => document.getElementById(id))]);
    await p.evaluate(s => mc.update(s), s(12));
    assert.deepEqual(await look(p), [10, "12", ["rwy-hide", "rwy-clear", "rwy-all"]]);
    await p.click("#rwy-hide");
    assert.deepEqual(await look(p), [0, "12", ["rwy-hide"]], "nothing you can't see can be cleared");
    assert.deepEqual(await p.evaluate(() => [document.activeElement.id, document.activeElement.textContent, document.activeElement.getAttribute("aria-expanded")]), ["rwy-hide", "Show", "false"]);
    await p.evaluate(s => mc.update(s), s(13));
    assert.deepEqual(await look(p), [0, "13", ["rwy-hide"]], "a new merge only moves the count");
    const kept = await p.evaluate(() => dashSnapState().runway), q = await boot(ctx, {view: "runway"});
    try {
      await q.evaluate(([st, s]) => { mc.restoreState({view: "runway", runway: st}); mc.update(s) }, [kept, s(13)]);
      assert.deepEqual(await look(q), [0, "13", ["rwy-hide"]], "still hidden after a restart");
      assert.deepEqual(q._errs, []);
    } finally { await q.close() }
    await p.fill("#q", "Change 13");
    assert.equal(await p.locator(".rwym").count(), 1, "a search looks inside");
    await p.press("#q", "Escape");
    assert.deepEqual(await look(p), [0, "13", ["rwy-hide"]], "clearing the search folds Merged again");
    await p.focus("#rwy-hide"); await p.keyboard.press("Enter");
    assert.deepEqual(await look(p), [10, "13", ["rwy-hide", "rwy-clear", "rwy-all"]]);
    assert.deepEqual(await p.evaluate(() => [document.activeElement.id, document.activeElement.textContent, document.activeElement.getAttribute("aria-expanded")]), ["rwy-hide", "Hide", "true"]);
    await p.click(".rwym:first-child [aria-label^=Clear]");
    await p.click("#rwy-hide");
    await p.click("#rwy-undo");
    assert.deepEqual(await look(p), [0, "13", ["rwy-hide"]], "undo while hidden keeps Merged folded");
    assert.equal(await p.evaluate(() => document.activeElement.id), "rwy-hide", "undo while hidden returns focus to Show");
    await p.click("#rwy-hide");
    await p.click("#rwy-clear");
    assert.equal(await p.evaluate(() => document.getElementById("q").readOnly), true, "clearing the last merged item disables search");
    await p.evaluate(s => mc.update(s), {...s(13), scanned: now + 14});
    assert.equal(await p.evaluate(() => document.getElementById("q").readOnly), true, "a scan while cleared keeps search disabled");
    await p.click("#rwy-undo");
    assert.equal(await p.evaluate(() => document.getElementById("q").readOnly), false, "undo restores search availability immediately");
    await p.fill("#q", "Change 13");
    assert.equal(await p.locator(".rwym").count(), 1, "search works right after undo");
    await p.press("#q", "Escape");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: keys typed for a question that left the card never answer the one that took its place", async page => {
  const q1 = {id: "q1", text: "Where should refunds go?", options: ["Card", "Credit"], ws: ["base"], ts: 1}, q2 = {id: "q2", text: "Delete the old table?", options: ["Keep it", "Delete it"], ws: ["base"], ts: 2};
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const show = pings => p.evaluate(pings => mc.decisions({pings}), pings), h2 = () => p.textContent(".rwycard h2"), told = async () => (await posts(p, "answerPing")).map(m => [m.id, m.text]);
    await p.evaluate(s => mc.update(s), {...runwaySnap(), pucks: runwaySnap().pucks.slice(1)});
    await show([q1]);
    await p.click(".rwyreply input"); await p.keyboard.type("Ask ");
    await show([{...q2, kind: "merge-held"}, q1]);  // a costlier one
    assert.equal(await h2(), "Where should refunds go?", "the question being answered in words stays");
    await p.keyboard.type("2 buyers");
    assert.equal(await p.inputValue(".rwyreply input"), "Ask 2 buyers");
    await show([q2]);  // q1 was answered elsewhere, mid-word
    assert.equal(await h2(), "Delete the old table?");
    await p.keyboard.type(" 1 more day");
    assert.deepEqual([await told(), await p.locator("#dq").count()], [[], 0], "nothing answered, nothing opened");
    await p.waitForTimeout(1600);
    await show([q1]); await p.keyboard.press("1");  // a digit on its way as the card changes
    assert.deepEqual(await told(), []);
    await p.waitForTimeout(450); await p.keyboard.press("1");
    assert.deepEqual(await told(), [["q1", "Card"]], "a moment later the keys are the new question's");
    const q3 = {...q1, id: "q3", text: "Which name?"}, q4 = {...q2, id: "q4"};
    await show([q3, q4]); await p.click("li.rwytrack .rwyname"); await p.waitForTimeout(450);  // on a goal's own page too
    await p.click(".rwycard:first-of-type .rwyreply input"); await p.keyboard.type("Ask ");
    await show([q4]); await p.keyboard.type("1 more day");
    assert.equal((await told()).length, 1, "nor there");
    await p.keyboard.press("Escape"); await show([]);
    const wait = (last, ts) => ({...runwaySnap(), scanned: ts, pucks: runwaySnap().pucks.slice(0, 1).map(x => ({...x, agent: {...x.agent, since: 1e12 + ts, last, asking: null}}))});
    await p.evaluate(s => mc.update(s), wait("Which store?", 2)); await p.waitForTimeout(450);
    await p.click(".rwyreply input"); await p.keyboard.type("The ");
    await p.evaluate(s => mc.update(s), {...wait("Which store?", 9), scanned: 4}); await p.keyboard.type("old");
    assert.equal(await p.inputValue(".rwyreply input"), "The old", "its screen redrew: the same question keeps the caret");
    await p.evaluate(s => mc.update(s), wait("Delete the backups?", 3));  // the same agent's next question: the same key
    await p.keyboard.type(" one"); await p.keyboard.press("Enter");
    assert.equal((await posts(p, "answer")).length, 0, "the old question's reply isn't sent to the new one");
    assert.equal(await p.inputValue(".rwyreply input"), "", "nor left in its box");
    const permit = (cmd, ts) => { const s = wait("", ts); s.pucks[0].agent.asking = {agent: "claude", kind: "permission", text: "Do you want to proceed?", cmd}; return s };
    await p.waitForTimeout(1600); await p.evaluate(s => mc.update(s), permit("ls", 5)); await p.waitForTimeout(450);
    await p.click(".rwyreply input"); await p.keyboard.type("yes");
    const redraw = permit("ls", 5.5); redraw.pucks[0].agent.menu_h = "wrapped";
    await p.evaluate(s => mc.update(s), redraw); await p.keyboard.type(", ok");
    assert.equal(await p.inputValue(".rwyreply input"), "yes, ok", "a narrower pane wraps its options: the same question");
    await p.evaluate(s => mc.update(s), permit("rm -rf build", 6)); await p.keyboard.type(" go"); await p.keyboard.press("Enter");
    assert.equal((await posts(p, "answer")).length, 0, "the same words about another command are another question");
    const early = wait("Two ways to go.", 7), read = wait("Two ways to go.", 8); read.pucks[0].agent.asking = {agent: "claude", kind: "permission", text: "Which way?"};
    await p.waitForTimeout(1600); await p.evaluate(s => mc.update(s), early); await p.waitForTimeout(450); await p.fill(".rwyreply input", "Half a reply");
    await p.evaluate(s => mc.update(s), read);
    assert.equal(await p.inputValue(".rwyreply input"), "Half a reply", "its prompt was read off the screen late: what's typed stays");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: an answer that didn't go isn't called sent: the question is back, with why", async page => {
  for (const how of [p => p.click(".rwyopt:has-text('Card')"), async p => { await p.fill(".rwyreply input", "Ask buyers"); await p.keyboard.press("Enter") }]) {
    const p = await boot(page.context().browser(), {view: "runway"});
    try {
      await p.evaluate(s => { mc.update(s); mc.decisions({pings: [{id: "q1", text: "Where?", options: ["Card", "Credit"], ws: ["base"], ts: 1}]}) }, {...runwaySnap(), pucks: runwaySnap().pucks.slice(1)});
      await p.waitForTimeout(450); await how(p);
      assert.match(await p.textContent(".rwyhead p"), /^Sent: /);
      await p.evaluate(() => mc.answerState({id: "q1", state: "failed", why: "host unreachable", text: "x", ws: ["base"]}));
      assert.doesNotMatch(await p.textContent(".rwyhead"), /Sent:/);
      assert.match(await p.textContent(".rwycard [role=alert]"), /Didn.t send.*host unreachable/);
      assert.deepEqual(p._errs, []);
    } finally { await p.close() }
  }
  const b = await boot(page.context().browser(), {view: "runway"});
  try {
    await b.evaluate(s => { mc.update(s); mc.decisions({pings: [{id: "q1", text: "Go on?", options: ["Yes", "No"], ws: [], ts: 1}]}) }, {...runwaySnap(), pucks: runwaySnap().pucks.slice(1)});
    await b.click(".rwyopt:has-text('Yes')");
    await b.evaluate(() => mc.answerState({id: "q1", state: "failed", why: "host unreachable", text: "Yes", ws: []}));
    assert.match(await b.textContent(".rwycard [role=alert]"), /“Yes”: host unreachable/, "about no workspace");
    await b.evaluate(s => { mc.decisions({pings: []}); mc.update(s) }, runwaySnap());
    await b.waitForTimeout(450); await b.evaluate(() => { ui.ask = {} }); await b.fill(".rwyreply input", "Redis"); await b.keyboard.press("Enter");
    assert.deepEqual((await posts(b, "answer")).map(m => [m.name, m.text]), [["ask", "Redis"]], "an agent whose question wasn't read ahead takes a reply too");
    assert.match(await b.textContent(".rwyhead p"), /Sent: “Redis”/);
    await b.evaluate(() => mc.answered({name: "ask", error: "tmux is gone"}));
    assert.match(await b.textContent(".rwycard [role=alert]"), /tmux is gone/);
    await b.evaluate(s => { s.pucks[0].agent.since = 19e11; mc.update({...s, scanned: 8}) }, runwaySnap());
    assert.match(await b.textContent(".rwycard [role=alert]"), /tmux is gone/, "still the same question");
    await b.evaluate(s => { const a = s.pucks[0].agent; a.since = 2e12; a.last = "Another one?"; mc.update({...s, scanned: 9}) }, runwaySnap());
    assert.equal(await b.locator(".rwycard [role=alert]").count(), 0, "its next question never had an answer to lose");
    await b.evaluate(s => { mc.update({...s, scanned: 10, pucks: s.pucks.slice(1)}); mc.decisions({pings: [{id: "q2", text: "Pay how?", options: ["Card", "Credit"], ws: ["base"], ts: 1}]}) }, runwaySnap());
    await b.waitForTimeout(450); await b.click(".rwycard button:has-text('Details…')"); await b.keyboard.press("2");
    assert.deepEqual((await posts(b, "answerPing")).slice(-1).map(m => [m.id, m.text]), [["q2", "Credit"]]);
    await b.evaluate(() => mc.answerState({id: "q2", state: "failed", why: "host unreachable", text: "Credit", ws: ["base"]}));
    if (await b.locator("#dq").count()) await b.keyboard.press("Escape");
    assert.match(await b.textContent(".rwycard [role=alert]"), /“Credit”: host unreachable/, "answered in the queue");
    await b.evaluate(() => { mc.answerState({id: "q2", state: "sent", text: "Card", ws: ["base"]}); mc.decisions({pings: [{id: "q2", text: "Pay how?", options: ["Card", "Credit"], ws: ["base"], ts: 1}]}) });
    assert.equal(await b.locator(".rwycard [role=alert]").count(), 0, "one that went leaves nothing to say");
    const t0 = Date.now(), twin = (host, last, ago) => { const x = runwaySnap().pucks[0]; return {...x, path: `/${host}/ask`, project: `acme/${host}`, _runHost: host, agent: {...x.agent, last, since: t0 - ago}} };
    const twins = [twin("srv", "Delete the backups?", 1000), twin("local", "Which store?", 9e6)];
    for (const [n, pucks] of [twins, [...twins].reverse()].entries()) {
      await b.evaluate(([pucks, n]) => { ui.ask = {}; ui.dq.done = {}; window.__posts = []; mc.decisions({pings: []}); mc.update({ts: 11 + n, scanned: 11 + n, pucks}) }, [pucks, n]);
      assert.equal(await b.textContent(".rwycard h2"), "Which store?");
      await b.waitForTimeout(450); await b.fill(".rwyreply input", "Redis"); await b.keyboard.press("Enter");
      assert.deepEqual((await posts(b, "answer")).map(m => [m.host, m.text]), [["local", "Redis"]], `same-named on two hosts, order ${n}: the one the card is about`);
    }
    for (const [n, order] of [x => x, x => [...x].reverse()].entries()) {  // the one on the card changes while Send is held
      const at = (last, ts) => b.evaluate(([pucks, ts]) => mc.update({ts, scanned: ts, pucks}), [order([twin("srv", "Keep the logs?", 1000), twin("local", last, 9e6)]), ts]);
      await b.evaluate(() => { ui.ask = {}; ui.dq.done = {}; ui.dq.drafts = {}; window.__posts = [] }); await at("Which store?", 20 + 2 * n);
      await b.waitForTimeout(450); await b.fill(".rwyreply input", "Redis"); await b.hover(".rwyreply button"); await b.mouse.down();
      await at("Delete the backups?", 21 + 2 * n); await b.mouse.up(); await b.waitForTimeout(50);
      assert.deepEqual(await posts(b, "answer"), [], `order ${n}: a reply to the old question isn't sent to the new one`);
    }
    const again = (last, ts) => b.evaluate(([p, ts]) => mc.update({ts, scanned: ts, pucks: [p]}), [{...twin("local", last, 9e6 - ts), _runHost: undefined}, ts]);
    await b.evaluate(() => { ui.ask = {}; ui.dq.done = {}; ui.dq.drafts = {}; window.__posts = [] }); await again("Which database?", 30);
    await b.waitForTimeout(450); await b.fill(".rwyreply input", "Postgres"); await b.keyboard.press("Enter");
    await b.evaluate(() => { ui.dq.done = {} }); await again("Which database?", 31);  // back before it's delivered
    await b.waitForTimeout(450); await b.fill(".rwyreply input", "SQLite"); await b.keyboard.press("Enter");
    assert.deepEqual((await posts(b, "answer")).map(m => m.text), ["Postgres"], "one at a time");
    assert.equal(await b.inputValue(".rwyreply input"), "SQLite", "the refused one stays in its box");
    await b.evaluate(() => mc.answered({name: "ask", error: "tmux is gone"}));
    assert.match(await b.textContent(".rwycard [role=alert]"), /“Postgres”: tmux is gone/, "the one that failed, not the one refused");
    assert.deepEqual(b._errs, []);
  } finally { await b.close() }
  const p = await boot(page.context().browser(), {view: "runway"});  // refused before it left: the agent's last answer is still sending
  try {
    await p.evaluate(s => mc.update(s), runwaySnap());
    await p.evaluate(() => { const k = wsKey(puckOf("ask")); ui.ask[k] = {...ui.ask[k], sending: true}; renderMain() });
    await p.fill(".rwyreply input", "Go ahead"); await p.keyboard.press("Enter");
    assert.deepEqual([await p.evaluate(() => ui.rwySent), await p.inputValue(".rwyreply input"), (await posts(p, "answer")).length], [null, "Go ahead", 0], "still in its box");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: the answer Chief recommends is the one its reason is about", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    await p.evaluate(s => { mc.update(s); mc.decisions({pings: [{id: "q1", text: "Where?\n\nRecommended: buyers expect the card\n\nIf you pick:\n- Card: Free.", options: ["Card", "Credit"], ws: ["base"], ts: 1, suggest: {choice: "Credit"}}]}) }, {...runwaySnap(), pucks: runwaySnap().pucks.slice(1)});
    assert.match(await p.textContent(".rwycard dl"), /Chief suggestsCard: buyers expect the card/);
    assert.deepEqual(await p.$$eval(".rwyopt.pri b", es => es.map(e => e.textContent)), ["Card (recommended)"]);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a try-out that failed, or passed on an earlier commit, is never full proof; an old merge has its date", async page => {
  const now = Math.floor(Date.now() / 1000), p = await boot(page.context().browser(), {view: "runway"});
  try {
    const quality = Object.fromEntries(["bugs", "reliability", "security", "speed", "design", "clean_code"].map(k => [k, {state: "full", note: k + " note"}])), scores = {goal_fit: {score: 5, note: "Works"}};
    const m = (iid, ago, verify) => ({...puck("m" + iid, "Change " + iid, "idle"), mr: {iid, title: "Change " + iid, state: "merged", merged_at: new Date((now - ago) * 1000).toISOString(), verify: {scores, quality, ...verify}}});
    await p.evaluate(s => mc.update(s), {ts: now, scanned: now, pucks: [], merged: [m(1, 60, {phase: "pass", verdict: "pass"}), m(2, 120, {phase: "verify", verdict: "pass", stale: true}), m(3, 40 * 86400, {phase: "fix", verdict: "fail"})]});
    assert.deepEqual(await p.$$eval(".rwysum", es => es.map(e => e.textContent)), ["All checked", "7 partly checked", "7 partly checked"]);
    await p.click(".rwym:nth-child(3) .rwyname");
    assert.match(await p.textContent(".rwyproof"), /Bugs: partly checkedMerged before its try-out passed\. bugs note/);
    await p.click(".rwym:nth-child(2) .rwyname");
    assert.match(await p.textContent(".rwyproof"), /Bugs: partly checkedChanged after its try-out\. bugs note/);
    assert.match(await p.textContent(".rwym:nth-child(3) time"), new RegExp(new Date((now - 40 * 86400) * 1000).toLocaleDateString([], {month: "short"})), "not a bare weekday");
    await p.evaluate(() => mc.paths(["/w/m1", "/w/m2", "/w/m3"], []));
    await p.click("#rwy-clear");
    await p.evaluate(() => mc.paths(null));
    assert.equal(await p.evaluate(() => rwyMem().clearedAt), 0, "one project's Clear all doesn't date every project's list");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: Undo hands a change back only to the host that had it, and each part waits from its own question", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const now = Math.floor(Date.now() / 1000), s = runwaySnap(), base = s.pucks.find(x => x.name === "base"), sent = async () => (await posts(p, "fullsend")).map(m => [m.op, m.host]);
    s.pucks = [{...base, _runHost: "srv"}, {...base, full_send: false, path: "/mac/base", _runHost: "local"}];
    await p.evaluate(s => mc.update(s), s);
    await p.click("li.rwytrack button[aria-label^=Return]"); await p.click("#rwy-back-undo");
    assert.deepEqual(await sent(), [["off", "srv"], ["on", "srv"]]);
    s.pucks[0].hidden = true; s.pucks[0].full_send = true;  // parked where Chief drives it, on the floor on the other host
    await p.evaluate(s => { window.__posts = []; ui.fsing = {}; ui.fsTwinOf = {}; mc.update({...s, scanned: 4}) }, s);
    await p.click("li.rwytrack button[aria-label^=Return]"); await p.click("#rwy-back-undo");
    assert.deepEqual(await sent(), [["off", "srv"], ["on", "srv"]], "never the twin's");
    const two = runwaySnap(), top = two.pucks.find(x => x.name === "top");
    Object.assign(top, {full_send: true, full_send_since: now - 7200, state: "working", activity: []}); top.mr.state = "opened";
    await p.evaluate(([s, now]) => { mc.update({...s, scanned: 5}); mc.decisions({pings: [{id: "a", text: "A?", options: ["Y", "N"], ws: ["base"], ts: now - 10800}, {id: "b", text: "B?", options: ["Y", "N"], ws: ["top"], ts: now - 300}]}) }, [two, now]);
    assert.deepEqual((await p.$$eval("li.rwytrack .rwysay", es => es.map(e => e.textContent))).sort(), ["Waiting on your answer, 3h", "Waiting on your answer, 5m"]);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a decision's icon keeps its size beside a goal too long for the card", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(); s.pucks[0].goal = s.pucks[0].goal_live = "Pick a store " + "that keeps every order ".repeat(12);
    await p.evaluate(s => mc.update(s), s);
    const g = await p.$eval(".rwyhold", e => { const t = e.querySelector("span"); return {icon: e.querySelector("svg").getBoundingClientRect().width, cut: t.scrollWidth > t.clientWidth} });
    assert.deepEqual(g, {icon: 14, cut: true});
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a change opens in place, Esc closes it, and handing a goal over tells the app", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    await p.evaluate(s => mc.update(s), runwaySnap());
    await p.click("li.rwytrack .rwyname:has-text('Part 1')");
    assert.match(await p.textContent("li.rwytrack.open .rwypart"), /1 of 2 parts merged/);
    assert.equal(await p.locator(".rwyhead h1").count(), 1, "the list stays where it was");
    await p.keyboard.press("Escape");
    assert.equal(await p.locator(".rwytrail").count(), 0);
    assert.equal(await p.evaluate(() => document.activeElement.textContent), "Part 1", "focus goes back to its row");
    await p.click("#rwy-goals");
    await p.click(".rwyt tbody tr:first-child .rwyc-by button");
    assert.deepEqual((await posts(p, "fullsend")).map(m => [m.name, m.op]), [["ask", "on"]]);
    assert.doesNotMatch(await p.evaluate(() => document.body.innerText), /New goal/, "goals start in Chief's chat");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a failed scan is never calm, and colour is only for what wants you", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(), head = () => p.$$eval(".rwyhead h1, .rwyhead p", es => es.map(e => e.textContent));
    s.pucks = s.pucks.filter(x => !["needs", "raised", "crashed"].includes(x.state));
    await p.evaluate(s => mc.update(s), {...s, scan_error: {msg: "GitHub login expired", fix: "run gh auth login", ts: s.ts}});
    const [h1, sub] = await head();
    assert.equal(h1, "Couldn’t check your workspaces");
    assert.match(sub, /^The last scan failed: GitHub login expired · run gh auth login\./);
    const dots = await p.$$eval("li.rwytrack .d", es => es.map(e => e.className));
    assert.ok(dots.length && dots.every(c => c === "d" || c === "d k-back"), dots.join());
    const mine = s.pucks.find(x => x.full_send && x.state !== "done"), total = dots.length;
    mine.state = "crashed"; await p.evaluate(s => mc.update({...s, scanned: 9}), s);
    const [h2, off] = await head(), left = total - 1;
    assert.match(h2, /off track$/);
    assert.ok(left ? off.startsWith(`Chief has the other ${left === 1 ? "change" : `${left} changes`}.`) : !off.includes("Chief has"), `${left}: ${off}`);  // the one that wants you isn't counted as handled
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a question on one part shows on the goal, in its line and on that part", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    await p.evaluate(s => { mc.update(s); mc.decisions({pings: [{id: "q2", text: "Which store?", options: ["Redis", "SQLite"], ws: ["base"], ts: 1}]}) }, runwaySnap());
    const row = p.locator("li.rwytrack", {hasText: "Part 1"}), needs = async () => [await row.locator(".d.k-needs").count(), /^Waiting on your answer/.test(await row.locator(".rwysay").textContent())];
    assert.deepEqual(await needs(), [1, true]);
    await p.evaluate(ts => mc.decisions({pings: [{id: "q2", text: "Which store?", options: ["Redis", "SQLite"], ws: ["base"], ts}]}), Math.floor(Date.now() / 1000) - 605);
    assert.equal(await row.locator(".rwysay").textContent(), "Waiting on your answer, 10m", "from when it was asked, not from the last step");
    await row.locator(".rwyname").click();
    const shown = async t => await p.locator(".rwytrail .rwycard", {hasText: t}).count() + (await p.locator("#rwy-up").count() && await p.locator(".rwycard", {hasText: t}).count());
    assert.deepEqual([await row.locator(".rwyfor").textContent(), await row.locator(".rwypart").textContent()], ["2h", "Part of Part 1: 1 of 2 parts merged"]);
    assert.equal(await shown("Which store?"), 1, "its question is in its row, or the row leads up to it: never both");
    await p.keyboard.press("Escape");
    await p.evaluate(() => mc.decisions({pings: [{id: "chat:1", ping: false, text: "Which store?", options: ["Redis", "SQLite"], ws: ["base"], ts: 1}]}));  // Chief's own, asked in its chat: nothing on the board says it waits
    await pickAsk(p, "Which store?"); await p.click(".rwycard button:has-text(\'Details…\')");
    await p.keyboard.press("z"); await p.keyboard.press("Escape");
    assert.deepEqual([await p.locator(".rwycard", {hasText: "Which store?"}).count(), await row.locator(".d.k-needs").count()], [0, 1], "snoozed: off the cards, still on you");
    await p.evaluate(s => { const b = s.pucks.find(x => x.name === "base"); b.steward_drift = {kind: "target_changed", target: "next", sha: "abc", ts: 1}; mc.update({...s, scanned: 2}); mc.decisions({pings: []}) }, runwaySnap());
    await pickAsk(p, "Target changed"); await p.click(".rwycard button:has-text(\'Details…\')");
    await p.keyboard.press("z"); await p.keyboard.press("Escape");
    assert.deepEqual([await p.locator(".rwycard", {hasText: "Target changed"}).count(), await row.locator(".d.k-needs").count()], [0, 1], "a paused Steward too");
    await p.evaluate(s => { s.pucks.find(x => x.name === "top").state = "needs"; mc.update({...s, scanned: 3}); mc.decisions({pings: [{id: "chat:2", ping: false, text: "Keep the old flag?", options: ["Yes", "No"], ws: ["top"], ts: 2}]}) }, runwaySnap());
    await pickAsk(p, "Keep the old flag?"); await p.click(".rwycard button:has-text(\'Details…\')");
    await p.keyboard.press("z"); await p.keyboard.press("Escape");
    assert.deepEqual([await p.locator(".rwycard", {hasText: "Keep the old flag?"}).count(), await row.locator(".d.k-needs").count()], [0, 1], "one about the part that merged too");
    await p.evaluate(() => mc.decisions({pings: []}));
    assert.equal(await row.locator(".d.k-needs").count(), 0, "answered: nothing left on you");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: the heading is never calmer than its rows or the queue", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const say = (over, pings = []) => p.evaluate(([over, pings]) => { const s = window.__s; mc.update({...s, pucks: over}); mc.decisions({pings}); return document.querySelector(".rwyhead h1").textContent }, [over, pings]);
    const s = runwaySnap(), quiet = s.pucks.find(x => x.name === "quiet"), base = s.pucks.find(x => x.name === "base");
    await p.evaluate(s => { window.__s = s }, s);
    assert.equal(await say([quiet, base]), "Nothing needs you");
    assert.equal(await say([{...quiet, state: "crashed", agent: {...quiet.agent, state: "crashed"}}, base]), "Chief needs nothing from you", "yours, not Chief's: no all-clear");
    assert.match(await p.textContent(".rwyhead p"), /1 goal without Chief could use a look/);
    assert.equal(await say([{...quiet, state: "crashed", agent: {...quiet.agent, state: "crashed"}}]), "One goal off track", "Chief drives nothing: yours are the page");
    assert.equal(await say([quiet, {...base, state: "crashed", agent: {...base.agent, state: "crashed"}}]), "One goal off track");
    assert.equal(await say([quiet, {...base, state: "needs"}]), "One goal needs you", "a snoozed question still has its track");
    assert.equal(await say([quiet, base], [{id: "fyi", text: "The nightly run finished", options: [], ts: 1}]), "Chief needs nothing from you", "a note in the queue");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a card keeps the suggested answer in view, writes out its deadline, and never shows half a risky choice", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const at = Math.floor(Date.now() / 1000) + 1800, acts = () => p.$$eval(".rwycard .rwyopt b, .rwycard .rwyacts button", es => es.map(e => e.textContent));
    await p.evaluate(([s, at]) => { mc.update(s); mc.decisions({pings: [{id: "q1", text: "Which store?", options: ["A", "B", "C", "D", "E", "F", "G", "H"], ws: ["base"], ts: 1, suggest: {choice: "H"}, deadline: {at, label: "18:00", choice: "A"}}]}) }, [{...runwaySnap(), pucks: runwaySnap().pucks.slice(1)}, at]);
    assert.deepEqual(await acts(), ["A", "B", "C", "D", "E", "H (recommended)", "2 more choices…", "Ask Chief…"]);
    assert.equal(await p.textContent(".rwycard .rwyopt.pri b"), "H (recommended)");
    assert.match(await p.textContent(".rwydue"), /I’ll do “A” at 18:00 .* unless you say otherwise/);
    await p.evaluate(s => { mc.update(s); mc.decisions({approvals: [{id: "a1", ts: 1, calls: [{kind: "exec", tool: "Bash", what: "git push --force"}]}]}) }, {...runwaySnap(), pucks: runwaySnap().pucks.slice(1)});
    assert.deepEqual(await acts(), ["Answer…"], "never a Deny with nothing beside it, and no Ask Chief: a new message would expire the call");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: one MR open in two workspaces is one part, and search works while a goal is open", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(), base = s.pucks.find(x => x.name === "base");
    s.pucks.push({...puck("base-copy", "Base", "idle"), mr: base.mr});
    await p.evaluate(s => mc.update(s), s);
    const row = p.locator("li.rwytrack", {hasText: "Part 1"});
    assert.equal(await row.count(), 1);
    assert.doesNotMatch(await p.$$eval(".rwyt .rwyname", es => es.map(e => e.textContent).join()), /Part 1|Base/, "the copy isn't offered to Chief a second time");
    await row.locator(".rwyname").click();
    assert.match(await p.textContent(".rwytrail .rwypart"), /1 of 2 parts/, "the copy isn't a third part");
    const head = () => p.textContent(".rwyhead h1");
    await p.evaluate(() => openGoal(null));
    const before = await head();
    await p.evaluate(() => { ui.q = "store"; renderMain() });
    assert.deepEqual(await p.$$eval(".rwyt .rwyname", es => es.map(e => e.textContent)), ["Pick a store"]);
    assert.deepEqual([await head(), await p.locator(".rwyhead p").count()], [before, 0], "a search narrows the lists, it doesn't say Chief drives nothing");
    await p.click(".rwyt .rwyname");
    assert.deepEqual([await p.textContent(".rwyrow.open .rwyname"), await p.evaluate(() => ui.q)], ["Pick a store", ""], "opening a match ends the search");
    await p.evaluate(() => { ui.q = "nothing like it"; renderMain() });
    await p.evaluate(s => { ui.q = ""; mc.update(s) }, {...s, scanned: 2, pucks: [base, {...puck("base-copy", "Base", "waiting"), mr: base.mr}]});
    await p.click(".rwycard button:has-text('Answer…')");
    await p.keyboard.press("z"); await p.keyboard.press("Escape");  // snoozed in the queue
    assert.equal(await p.locator(".rwycard").count(), 0);
    assert.deepEqual([await p.locator("li.rwytrack .d.k-needs").count(), await p.textContent(".rwyhead h1")], [1, "One goal needs you"], "the copy still waits on you");
    await p.evaluate(() => { ui.q = "nothing like it"; renderMain() });
    await p.click(".rwynone button:has-text('Search in Center')");
    assert.equal(await p.locator(".rwy").count(), 0);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a board that hasn't loaded says so, never that nothing needs you", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const now = Math.floor(Date.now() / 1000), head = () => p.textContent(".rwyhead h1");
    await p.evaluate(s => mc.update(s), {ts: now, scanned: 0, pucks: [], trees: []});
    assert.equal(await head(), "Looking for your workspaces");
    await p.evaluate(s => mc.update(s), {ts: now, scanned: now, pucks: [], trees: [], scan_error: {msg: "devbox couldn’t load its workspaces", why: "Greenlight needs Python 3.12", ts: now}});
    assert.equal(await head(), "Couldn’t load your workspaces");
    assert.equal(await p.locator(".rwynone button").count(), 0, "error state has no button inside the failure card");
    // Python first-scan failure (msg + fix, no `why`): still says couldn't check, never "Nothing needs you"
    await p.evaluate(s => mc.update(s), {ts: now, scanned: 0, pucks: [], trees: [], scan_error: {msg: "GitLab login expired", fix: "run glab auth login, then ↻", ts: now}});
    assert.equal(await head(), "Couldn’t check your workspaces");
    assert.equal(await p.textContent(".rwynone p"), "The last scan failed: GitLab login expired · run glab auth login, then ↻");
    assert.equal(await p.locator(".rwynone button").count(), 0, "failed scan has no button inside the failure card");
    // Error with only msg (no `why`, no `fix`) after a prior scan still avoids a false all-clear
    await p.evaluate(s => mc.update(s), {ts: now, scanned: now, pucks: [], trees: [], scan_error: {msg: "Host unavailable", ts: now}});
    assert.equal(await head(), "Couldn’t check your workspaces");
    assert.equal(await p.textContent(".rwynone p"), "The last scan failed: Host unavailable");
    // Same error in Center Overview shows Couldn't check rather than No workspaces yet
    await p.evaluate(() => mc.floor("center"));
    assert.equal(await p.textContent("#main .empty h2"), "Couldn’t check your workspaces");
    assert.equal(await p.textContent("#main .empty .ep"), "The last scan failed: Host unavailable");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("a host yet to answer: the Mac's own scanned board never passes for all of them", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const now = Math.floor(Date.now() / 1000), head = () => p.textContent(".rwyhead h1");
    const mac = {host: "local", label: "Mac", ts: now, scanned: now}, box = {host: "devbox", label: "devbox", ts: now, scanned: now};
    const board = (halves, extra = {}) => ({ts: now, scanned: now, pucks: [], trees: [], halves, ...extra});  // the app's merge: only hosts that sent a board have a half
    const update = s => p.evaluate(s => mc.update(s), s);
    await update(board([mac]));
    assert.equal(await head(), "Looking for your workspaces");
    assert.equal(await p.textContent(".rwynone p"), "A host has yet to answer.");
    await p.evaluate(() => mc.floor("center"));
    assert.equal(await p.textContent("#main .empty h2"), "Looking for your workspaces");
    assert.equal(await p.textContent("#main .empty .ep"), "A host has yet to answer. Workspaces it finds appear here as hexes.");
    // the host answers with an empty board too, from a dash.py that sends no rev: only the halves differ
    await update(board([box, mac]));
    assert.equal(await p.textContent("#main .empty h2"), "No workspaces yet");
    await p.evaluate(() => mc.floor("runway"));
    assert.equal(await head(), "Nothing needs you");
    assert.equal(await p.textContent(".rwynone h2"), "No goals yet");
    assert.equal(await p.locator(".rwynone button").count(), 0);
    // the Mac has a workspace of its own: still not an all-clear for the host's
    const own = {...puck("own", "Tidy the docs", "idle"), _runHost: "local"};
    await update(board([mac], {pucks: [own]}));
    assert.equal(await head(), "Looking for the rest of your workspaces");
    await update(board([box, mac], {pucks: [own]}));
    assert.equal(await head(), "Nothing needs you");
    // it answered, but has never scanned: the Mac's scan time doesn't stand for its own
    await update(board([{...box, scanned: 0}, mac], {pucks: [own]}));
    assert.equal(await head(), "Looking for the rest of your workspaces");
    await update(board([{...box, scanned: 0}, mac]));
    assert.equal(await head(), "Looking for your workspaces");
    assert.equal(await p.textContent(".rwynone p"), "The first scan takes about a minute.");
    await update(board([box, {...mac, scanned: 0}]));  // nor the host's for a new Mac
    assert.equal(await head(), "Looking for your workspaces");
    await update({ts: now, scanned: 0, pucks: [own], trees: []});  // one machine: a goal shows before its first scan ends
    assert.equal(await head(), "Looking for the rest of your workspaces");
    // the host fails: its reason wins, though the Mac's own rev is the same as before (the app adds the error itself)
    const down = {scan_error: {msg: "devbox couldn’t load its workspaces", why: "Connection refused", ts: now}}, rev = {...mac, rev: "a:1"};
    await update(board([rev]));
    assert.equal(await head(), "Looking for your workspaces");
    await update(board([rev], down));
    assert.equal(await head(), "Couldn’t load your workspaces");
    await update(board([mac], {pucks: [own], ...down}));
    assert.equal(await head(), "Couldn’t load all your workspaces");
    // rows but no goal among them, and a note in the queue: neither makes it an all-clear
    await p.evaluate(ts => mc.decisions({pings: [{id: "note", tier: "info", kind: "info", text: "The nightly run passed", ws: [], ts}]}), now);
    const review = {...own, name: "rev", goal: "", mr: {iid: 7, ref: "!7", role: "review", state: "opened", title: "Theirs"}};
    await update(board([mac], {pucks: [review]}));
    assert.equal(await head(), "Looking for the rest of your workspaces");
    assert.equal(await p.textContent(".rwynone h2"), "Your goals appear here");
    assert.equal(await p.textContent(".rwynone p"), "A host has yet to answer.");
    assert.equal(await p.locator(".rwynone button").count(), 0);
    assert.equal(await p.locator(".rwyhead > div:first-child p").count(), 0);
    await update(board([mac], {pucks: [review], ...down}));
    assert.equal(await head(), "Couldn’t load all your workspaces");
    assert.equal(await p.textContent(".rwynone h2"), "No goals to show");
    assert.equal(await p.textContent(".rwynone p"), "Connection refused");
    assert.equal(await p.locator(".rwynone button").count(), 0);
    await update(board([box, mac], {pucks: [review]}));
    assert.equal(await head(), "No goal needs you");  // the note was in the queue
    assert.equal(await p.textContent(".rwynone h2"), "No goals yet");
    assert.equal(await p.locator(".rwynone button").count(), 0);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("full send: what's off and the column heads say the forge's word, also after the forge changes", async page => {
  const p = await boot(page.context().browser(), {});
  try {
    const now = Math.floor(Date.now() / 1000), steps = ["mr_open", "ci_green", "merge"];
    const activity = [{ts: now - 20000, kind: "stage", step: "mr_open", summary: "(new) → 1.0 mr_open/agent"}];
    const titles = forge => p.evaluate(([activity, steps, now, forge]) =>
      fsOff(activity, fsSpans(activity, now), {mr_open: 600}, steps, false, {forge}).map(o => o.title), [activity, steps, now, forge]);
    assert.match((await titles("github")).join(), /^Open PR taking /);
    assert.match((await titles("gitlab")).join(), /^Open MR taking /);
    const slow = forge => ({...puck("slow", "Ship it", "working"), path: "/w/slow", state: "working", step: "mr_open", steps, step_index: 0, forge,
      owner: "agent", full_send: true, full_send_since: now - 20000, activity});
    // five finished rows give the step its usual time
    const done = [1, 2, 3, 4, 5].map(i => ({...puck("d" + i, "Done " + i, "idle"), path: "/w/d" + i, state: "working", step: "ci_green", steps, step_index: 1, forge: "github", owner: "agent", full_send: true, full_send_since: now - 9000,
      activity: [{ts: now - 9000, kind: "stage", step: "mr_open", summary: "(new) → 1.0 mr_open/agent"}, {ts: now - 8400, kind: "stage", step: "ci_green", summary: "1.0 mr_open/agent → 2.0 ci_green/agent"}]}));
    await p.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, {ts: now, scanned: now, pucks: [slow("github"), ...done]});
    const main = () => p.textContent("#main");
    assert.match(await main(), /Open PR taking /);
    assert.doesNotMatch(await main(), /Open MR taking /);
    // the same stage, steps and counts on another forge: its column heads follow
    const heads = () => p.locator(".fssec:has([id='fs-d1']) .fscols").textContent();
    const github = await heads();
    await p.evaluate(s => mc.update(s), {ts: now, scanned: now, pucks: [slow("github"), ...done.map(d => ({...d, forge: "gitlab"}))]});
    assert.match(github, /PR/);
    assert.doesNotMatch(github, /MR/);
    assert.equal(await heads(), github.replace(/PR/g, "MR"));
    // the fleet log and the group's name follow a change of forge alone
    const forge = f => p.evaluate(s => mc.update(s), {ts: now, scanned: now, pucks: [slow(f), ...done]});
    const group = () => p.locator(".fssec:has([id='fs-slow'])").getAttribute("aria-label");
    await forge("gitlab");
    assert.match(await main(), /Open MR taking /);
    assert.equal(await group(), "Open MR");
    await forge("github");
    assert.equal(await group(), "Open PR");
    // its own log names it too, and follows a change of forge without waiting for the next minute
    await p.click(".fsfl[data-fs='slow'] .fsfn");
    assert.match(await p.textContent(".fsoffs"), /Open PR taking /);
    await forge("gitlab");
    assert.match(await p.textContent(".fsoffs"), /Open MR taking /);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("our own words follow the workspace's forge: PR on GitHub, MR on GitLab, and a title is never rewritten", async page => {
  const p = await boot(page.context().browser(), {});
  try {
    const now = Math.floor(Date.now() / 1000);
    const mk = (name, goal, extra) => ({...puck(name, goal, "idle"), state: "queued", step: "mr_open",
      steps: ["mr_open", "ci_green", "merge"], owner: "agent", ...extra});
    const ghPre = mk("gh-pre", "Open MR for billing", {forge: "github", project: "octo/repo"});
    const ghOpen = mk("gh-open", "Ship billing", {forge: "github", project: "octo/repo",
      steps: ["mr_open", "ci_green", "ready", "merge"], owner: "dependency",
      mr: {iid: 42, ref: "#42", forge: "github", state: "opened", title: "Fix MR link in footer", web_url: "https://github.com/octo/repo/pull/42", sha: "abc1234", target_branch: "main"},
      activity: [{ts: now - 30, kind: "stage", step: "mr_open", summary: "Opened PR"}]});
    const fsActs = [
      {ts: now - 1000, kind: "stage", step: "mr_open", summary: "(new) → 1.0 mr_open/agent"},
      {ts: now - 900, kind: "dispatch", agent: "claude", step: "mr_open", summary: "Dispatched claude (claude via autorun)"},
      {ts: now - 60, kind: "stage", step: "ready", summary: "1.0 mr_open/agent → 2.0 ready/dependency"},
    ];
    const ghFs = {...ghOpen, name: "gh-fs", path: "/w/gh-fs", full_send: true, full_send_since: now - 300, activity: fsActs};
    const glPre = mk("gl-pre", "Open MR for gitlab", {forge: "gitlab", project: "acme/core"});
    const glFs = {...glPre, name: "gl-fs", path: "/w/gl-fs", full_send: true, full_send_since: now - 300, activity: fsActs};

    // All-GitHub board: pre-PR hex says "No PR", hover card says "Implement & open PR", "on another PR", and its log is an "Activity log" on either forge
    await p.evaluate(s => mc.update(s), {ts: now, scanned: now, pucks: [ghPre, ghOpen, ghFs]});
    assert.equal(await p.textContent(".cell[data-name='gh-pre'] .hin span"), "No PR");
    await p.hover(".cell[data-name='gh-open']");
    await p.waitForSelector("#hcard");
    await p.click("#hcard .sbar");
    const cardText = await p.textContent("#hcard");
    assert.match(cardText, /Fix MR link in footer/, "hover card keeps PR title verbatim");
    assert.match(cardText, /Implement & open PR/);
    assert.match(cardText, /on another PR/);
    assert.doesNotMatch(cardText, /Implement & open MR|on another MR/);
    await p.click("#hcard [role=tab]:has-text('Log')");
    assert.equal(await p.getAttribute("#hcard .hclog", "aria-label"), "Activity log");

    // Switch to List via real click: all-GitHub column says "Pull request", pre-PR row says "No PR yet" & "Open PR", goal & PR title keep "MR"
    await p.click("#bar .seg button[data-view=list]");
    assert.match(await p.textContent(".lrow.lhead"), /Pull request/);
    assert.match(await p.textContent("article.lrow[data-name='gh-pre']"), /Open MR for billing/, "goal containing MR is never rewritten");
    assert.match(await p.textContent("article.lrow[data-name='gh-pre']"), /No PR yet/);
    assert.match(await p.textContent("article.lrow[data-name='gh-pre']"), /Open PR/);
    assert.match(await p.textContent("article.lrow[data-name='gh-open']"), /Fix MR link in footer/, "PR title containing MR is never rewritten");

    // Open gh-open's workspace page via real click: says "PR open" and "Pull request", title stays "Fix MR link in footer"
    await p.click("article.lrow[data-name='gh-open']");
    const pageText = await p.textContent("#main .wp");
    assert.match(pageText, /Fix MR link in footer/, "workspace page keeps PR title verbatim");
    assert.match(pageText, /PR open/);
    assert.match(pageText, /Pull request/);
    assert.doesNotMatch(pageText, /MR open|Merge request/);
    await p.click("#bar .back");

    // Full send view via real click: fleet bar, stage bar, agent run tooltip, stage tooltip, and activity log step metadata say PR on GitHub
    await p.click("#fsbox");
    assert.match(await p.locator(".fsfl[data-fs='gh-fs'] .fsbar").first().textContent(), /Open PR/);
    await p.click(".fsfl[data-fs='gh-fs'] .fsfn");
    const stageBar = p.locator(".fsl[data-lane='stage'] .fsbar").first();
    assert.match(await stageBar.textContent(), /Open PR/);
    await stageBar.hover();
    const tipText = await p.textContent("#fstip");
    assert.match(tipText, /with another PR/, `expected dependency owner in tooltip to say PR, got: ${tipText}`);
    assert.doesNotMatch(tipText, /another MR/);
    await p.keyboard.press("Escape");
    await p.locator(".fsl[data-lane='agents'] .fsbar").first().hover();
    assert.match(await p.textContent("#fstip"), /Claude Code on Open PR/);
    assert.match(await p.textContent("#fs-actlog"), /Open PR/);
    assert.doesNotMatch(await p.textContent("#fs-actlog"), /Open MR/);

    // Mixed board (GitHub + GitLab): GitLab keeps "No MR" & Full send log keeps "Open MR", GitHub keeps "No PR", mixed List header reverts to "Merge request"
    await p.evaluate(s => mc.update(s), {ts: now, scanned: now, pucks: [ghPre, ghOpen, glPre, glFs]});
    await p.click(".fsfl[data-fs='gl-fs'] .fsfn");
    assert.match(await p.textContent("#fs-actlog"), /Open MR/);
    await p.click("#bar .seg button[data-view=overview]");
    assert.equal(await p.textContent(".cell[data-name='gh-pre'] .hin span"), "No PR");
    assert.equal(await p.textContent(".cell[data-name='gl-pre'] .hin span"), "No MR");
    await p.click("#bar .seg button[data-view=list]");
    assert.match(await p.textContent(".lrow.lhead"), /Merge request/);
    assert.match(await p.textContent("article.lrow[data-name='gl-pre']"), /No MR yet/);
    assert.match(await p.textContent("article.lrow[data-name='gh-pre']"), /No PR yet/);

    // Helper edge cases including plural MRs
    const say = (a, b) => p.evaluate(([a, b]) => forgeSay(a, b), [a, b]);
    assert.equal(await say({forge: "github"}, "2 MRs · MR"), "2 PRs · PR");
    assert.equal(await say([{forge: "github"}, {forge: "gitlab"}], "2 MRs · MR"), "2 MRs · MR", "a mixed list keeps MR");
    assert.equal(await say(null, "MR"), "MR");
    assert.equal(await say({forge: "github"}, undefined), undefined);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("a change of forge alone redraws the hex, the list row, the agent card and the output strip", async page => {
  const p = await boot(page.context().browser(), {});
  try {
    const now = Math.floor(Date.now() / 1000), since = Date.now() - 600000;
    const row = (name, state, agent, forge, extra = {}) => ({...puck(name, "Goal " + name, agent), state, project: "octo/repo", step: "mr_open",
      steps: ["mr_open", "ci_green", "merge"], owner: "agent", agent: {...puck(name, "", agent).agent, since}, ...(forge ? {forge} : {}), ...extra});
    const board = forge => p.evaluate(s => mc.update(s), {ts: now, scanned: now, pucks: [row("pre-q", "queued", "idle", forge), row("pre-w", "working", "working", forge),
      row("pre-g", "queued", "idle", forge, {step: "freeform", steps: ["freeform"]})]});
    const says = async (sel, was, then) => {
      for (const from of [null, "gitlab"]) {  // an older host's row without one, and a repo that moved
        await board(from);
        assert.match(await p.locator(sel).innerText(), was);
        await board("github");
        assert.match(await p.locator(sel).innerText(), then);
        assert.doesNotMatch(await p.locator(sel).innerText(), /\bMR\b/);
      }
    };
    await says(".cell[data-name='pre-q']", /No MR/, /No PR/);
    await says("article.acard[data-name='pre-w']", /MR/, /PR/);
    await board("gitlab");
    await p.hover(".cell[data-name='pre-q']");
    await p.waitForSelector("#hcard");
    await p.click("#hcard .sbar");
    await says("#hcard", /MR/, /PR/);
    await p.keyboard.press("Escape");
    await p.click("#bar .seg button[data-view=list]");
    await says("article.lrow[data-name='pre-q']", /No MR yet/, /No PR yet/);
    await p.evaluate(() => openOut("pre-g"));
    await says("#aout-strip", /No MR/, /No PR/);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("a stack's name and a step group's heading say PR only when every workspace in them is on GitHub", async page => {
  const p = await boot(page.context().browser(), {listBy: "step"});
  try {
    const now = Math.floor(Date.now() / 1000);
    const board = last => p.evaluate(s => mc.update(s), {ts: now, scanned: now, pucks: ["github", "github", last].map((forge, i) => ({...puck("s" + i, "Goal " + i, "idle"),
      state: "queued", step: "mr_open", steps: ["mr_open", "merge"], owner: "agent", project: "octo/repo", forge}))});
    const stack = () => p.locator(".fan [aria-label*='3 workspaces']").first().getAttribute("aria-label");
    const group = () => p.locator("h2.lsec").innerText();
    await board("github");
    assert.match(await stack(), /Open PR/);
    await p.click("#bar .seg button[data-view=list]");
    assert.match(await group(), /Open PR/i);
    await board("gitlab");
    assert.match(await group(), /Open MR/i);
    await p.click("#bar .seg button[data-view=overview]");
    assert.match(await stack(), /Open MR/);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("a question that waits is Runway's heading even before the board has loaded, or when it couldn't", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const now = Math.floor(Date.now() / 1000), head = () => p.textContent(".rwyhead h1");
    const boards = [[{scanned: 0}, "Looking for your workspaces"], [{scanned: 0, scan_error: {msg: "GitLab login expired", ts: now}}, "Couldn’t check your workspaces"],
      [{scanned: now, scan_error: {msg: "devbox is down", why: "Connection refused", ts: now}}, "Couldn’t load your workspaces"]];
    for (const [extra, gap] of boards) {
      await p.evaluate(s => { mc.decisions({pings: []}); mc.update(s) }, {ts: now, pucks: [], trees: [], ...extra});
      assert.equal(await head(), gap);
      await p.evaluate(() => mc.decisions({pings: [{id: "q1", text: "Deploy now?", options: ["Yes", "No"], ws: [], ts: 1}]}));
      assert.equal(await head(), "One answer needed", gap);
      assert.equal(await p.locator(".rwycard").count(), 1);
    }
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a row opens its swimlanes under it, one row at a time, with the ways on to its agent and workspace; the range and filter hold through a refresh", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(), now = Math.floor(Date.now() / 1000), base = s.pucks.find(x => x.name === "base"), $ = sel => p.locator(sel), log = () => p.textContent("#fs-actlog"), track = t => p.click(`li.rwytrack .rwyname:has-text('${t}')`);
    base.mr.web_url = "https://github.com/acme/widgets/pull/1"; base.full_send_status = "Rebasing";
    base.activity = [{ts: now - 60, kind: "decided", step: "ci_green", summary: "Chief retried the job", ok: true}, {ts: now - 6000, kind: "stage", summary: "(new) → 2.0 mr_open/agent", ok: true}];
    s.pucks.push({...puck("solo", "Solo goal", "working"), full_send: true, full_send_since: now - 10800, full_send_status: "Checks are running again", activity: [{ts: now - 9000, kind: "dispatch", summary: "Sent an agent", ok: true}, {ts: now - 9500, kind: "decided", summary: "Chief picked the plan", ok: true}]},
      {...puck("fresh", "Fresh goal", "working"), full_send: true, full_send_since: now - 5});
    await p.evaluate(s => mc.update(s), s);
    const row = $("li.rwytrack", {hasText: "Part 1"}).filter({hasText: "Part 1"});
    assert.match(await row.locator(".rwyt0").textContent(), /^!1Part 1/, "the PR's number comes first");
    await track("Part 1");
    assert.deepEqual([await row.locator(".rwytrail .fsx").count(), await row.locator("#fs-strip").count(), await $(".rwytrail").count(), await row.locator(".rwyname").getAttribute("aria-expanded")], [1, 1, 1, "true"]);
    assert.doesNotMatch(await p.textContent(".rwytrail"), /\[object/);
    await p.click("#fsw-all");
    assert.match(await log(), /Started at Open MR/);
    assert.match(await log(), /Chief retried the job/);
    await p.click(".rwytrail [id^='tj-']");
    assert.deepEqual((await posts(p, "basement")).map(m => m.path), [base.path], "Jump: its session in the Basement");
    await track("Solo goal");
    assert.deepEqual([await $(".rwytrail").count(), await $("li.rwytrack.open .rwyname").textContent()], [1, "Solo goal"], "opening one closes the other");
    assert.match(await p.textContent(".rwytrail"), /Checks are running again/);
    await p.click("#fsf-chief");
    assert.doesNotMatch(await log(), /Sent an agent/);
    await p.click("#fsw-all");
    await $("#fs-brush-l").scrollIntoViewIfNeeded();
    const box = await $("#fs-brush-l").boundingBox(), y = box.y + box.height / 2;
    await p.mouse.move(box.x + box.width / 2, y); await p.mouse.down(); await p.mouse.move(box.x + 150, y, {steps: 4});
    await p.evaluate(s => mc.update(s), {...s, scanned: 2});
    assert.equal(await p.evaluate(() => !!ui.fsDrag), true, "a refresh mid-drag keeps it");
    await p.mouse.move(box.x + 300, y, {steps: 4}); await p.mouse.up();
    const range = await p.evaluate(() => ({...ui.fsRanges.solo}));
    assert.ok(range.w0 > now - 9500, "the edge moved in from the start");
    assert.doesNotMatch(await log(), /picked the plan/, "the log follows the range");
    await p.evaluate(s => mc.update(s), {...s, scanned: 3});
    assert.deepEqual(await p.evaluate(() => [ui.fsRanges.solo.w0, ui.fsFilter]), [range.w0, "chief"]);
    await track("Fresh goal");
    assert.equal(await $(".fsx").count(), 0, "no moves yet: words, never an empty chart");
    assert.match(await p.textContent(".rwytrail"), /Chief hasn't made a move on it yet/);
    await track("Fresh goal");
    assert.equal(await $(".rwytrail").count(), 0, "its name closes it again");
    await p.click("#rwy-goals");
    await p.click(".rwyt .rwyname:has-text('Quiet one')");
    assert.match(await p.textContent(".rwyunder .rwytrail"), /Nothing recorded yet/);
    await p.click(".rwytrail [id^='tp-']");
    assert.equal(await p.evaluate(() => ui.page?.name), "quiet");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: an open row's lanes say how much was kept and whose copy they are, and a view change ends a drag", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(), now = Math.floor(Date.now() / 1000), $ = sel => p.locator(sel), of = n => s.pucks.find(x => x.name === n), log = () => p.textContent("#fs-actlog"), track = t => p.click(`li.rwytrack .rwyname:has-text('${t}')`);
    const moves = n => Array.from({length: n}, (_, i) => ({ts: now - 60 * (i + 1), kind: "decided", summary: `Move ${i}`, ok: true})), put = s => p.evaluate(s => mc.update(s), s);
    of("quiet").activity = moves(25);  // the host's cut for a workspace that isn't in full send
    await put(s);
    await p.click("#rwy-goals"); await p.click(".rwyt .rwyname:has-text('Quiet one')");
    assert.match(await p.textContent(".fswh b"), /in the last 25 moves$/, "older moves weren't sent: never called its first");
    await put({...s, scanned: 2, pucks: s.pucks.map(x => x.name === "quiet" ? {...x, activity: moves(1)} : x)});
    assert.match(await p.textContent(".fswh b"), /in the last 1 move$/);

    // one workspace on two hosts: the copy that waits on you stands for it, the copy Chief drives has his moves
    const twin = {...puck("twin", "Twin goal", "working"), full_send: true, full_send_since: now - 7200, full_send_status: "Holding for flamingo", activity: [...moves(3), {ts: now - 300, kind: "agent_done", summary: "claude finished reviewed", agent: "claude", model: "claude-opus-4-6", ok: true}, {ts: now - 360, kind: "stage", summary: "2.0 reviewed/agent → 4.0 ci_green/ci", ok: true}], _runHost: "srv"};
    await put({...s, scanned: 3, pucks: [twin, {...puck("twin", "Twin goal", "waiting"), state: "needs", full_send: false, activity: [], _runHost: "local"}]});
    await track("Twin goal");
    assert.match(await log(), /Move 0/);
    assert.match(await log(), /Opus 4\.6.*CI pending/s);
    for (const t of ["Move 0", "flamingo", "opus 4.6", "ci pending"]) {
      await p.evaluate(t => setSearch(t), t);
      assert.deepEqual(await $("li.rwytrack .rwyname").allTextContents(), ["Twin goal"], "a search finds the log and the status its row shows");
    }
    await p.evaluate(() => setSearch(""));

    // the same workspace's strip is on both floors: leaving one mid-drag ends the drag
    const u = {...s, scanned: 4, pucks: [{...puck("solo", "Solo goal", "working"), full_send: true, full_send_since: now - 7200, activity: moves(3)}]};
    await put(u); await p.evaluate(() => { ui.fsSel = "solo"; ui.fsLogOpen = true });
    await track("Solo goal"); await p.click("#fsw-all");
    const box = await $("#fs-brush-l").boundingBox(), y = box.y + box.height / 2;
    await p.mouse.move(box.x + box.width / 2, y); await p.mouse.down(); await p.mouse.move(box.x + 100, y, {steps: 3});
    assert.equal(await p.evaluate(() => !!ui.fsDrag), true);
    await p.evaluate(() => mc.paletteAction("view", "fullsend"));
    assert.deepEqual([await $("#fs-strip").count(), await p.evaluate(() => !!ui.fsDrag || document.body.matches(".fsedge,.fsscrub"))], [1, false]);
    await p.mouse.up();

    // Full send keeps its drawn log through a refresh that changes none of it: a key on the strip still reads the newest board
    const v = structuredClone(u); v.scanned = 5; v.pucks[0].mr = {...v.pucks[0].mr, verify: {verdict: "pass"}};
    await put(v); await p.focus("#fs-brush"); await p.keyboard.press("ArrowLeft");
    assert.equal(await p.evaluate(() => fsLane("solo") === ui.snap.pucks[0]), true);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: an open row shows its own question, never a sibling's; one about a merged part comes with its name", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(), mr = s.pucks.find(x => x.name === "base").mr, $ = sel => p.locator(sel), track = t => p.click(`li.rwytrack .rwyname:has-text('${t}')`);
    const part = (n, iid, on, over) => ({...puck(n, "Layer " + n, "working"), full_send: true, full_send_since: 1, full_send_status: `Status of ${n}`, mr: {...mr, iid, title: `Layer ${n}`, source_branch: "c-" + n, target_branch: on}, ...over});
    const shipped = part("m1", 21, "main", {full_send: false, state: "done"}); shipped.mr.state = "merged";
    s.pucks = [shipped, part("m2", 22, "c-m1"), part("m3", 23, "c-m2"), {...puck("solo", "Solo goal", "working"), full_send: true}];
    const ping = (id, text, ws, ts) => ({id, text, options: ["Yes", "No"], ws: [ws], ts}), ask = pings => p.evaluate(pings => mc.decisions({pings}), pings);
    await p.evaluate(s => mc.update(s), s);
    await ask([ping("q0", "Which store?", "solo", 1), ping("q1", "Drop the table?", "m2", 2)]);
    await pickAsk(p, "Which store?");
    await track("Layer m3");
    assert.deepEqual([await $(".rwytrail .rwycard").count(), await $("#rwy-up").count()], [0, 0], "the question is Layer m2's");
    assert.match(await p.textContent(".rwytrail"), /Status of m3/);
    await track("Layer m2");
    assert.match(await p.textContent(".rwytrail .rwycard"), /Drop the table/);
    assert.equal(await $(".rwytrail .rwyhold").count(), 0, "its own: the row names it");
    assert.deepEqual(await p.evaluate(() => ["fontSize", "fontWeight", "color"].filter(k => getComputedStyle(document.querySelector(".rwytrail .rwycard h2"))[k] !== getComputedStyle(document.querySelector(".rwy > .rwycard h2"))[k])), [], "the same card as the one on top");
    await pickAsk(p, "Drop the table?");
    await track("Layer m3");
    assert.equal(await $("#rwy-up").count(), 0, "nor does it lead to a sibling's on top");
    await ask([ping("q0", "Which store?", "solo", 1), ping("q2", "Keep the old flag?", "m1", 2)]);
    await pickAsk(p, "Which store?");
    assert.match(await p.textContent(".rwytrail .rwycard .rwyhold"), /Layer m1/, "it merged and has no row of its own: said here, by name");
    await p.evaluate(s => mc.update(s), {...s, scanned: 2, pucks: [...s.pucks, {...puck("m2-copy", "Copy", "idle"), mr: s.pucks[1].mr}]});
    await ask([ping("q0", "Which store?", "solo", 1), ping("q3", "Rename the column?", "m2-copy", 2)]);
    await pickAsk(p, "Which store?");
    assert.deepEqual([await $(".rwytrail .rwycard").count(), await $("#rwy-up").count()], [0, 0], "asked in the second workspace on Layer m2's PR: still not Layer m3's");
    await track("Layer m2");
    assert.match(await p.textContent(".rwytrail .rwycard"), /Rename the column/);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: opening a goal keeps its table's columns at every width, and the goal stays when the list would fold", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(), solo = {...puck("solo", "Solo goal", "working"), full_send: true}, name = p.locator(".rwyt .rwyname", {hasText: "Quiet one"});
    s.pucks = s.pucks.filter(x => x.name !== "base");
    await p.evaluate(s => mc.update(s), s);
    const cols = () => p.$$eval(".rwyt th", es => es.map(e => Math.round(e.getBoundingClientRect().width)));
    for (const width of [1300, 850, 700, 600, 480]) {
      await p.setViewportSize({width, height: 900});
      const shut = await cols();
      await name.click(); assert.equal(await p.locator(".rwyunder").count(), 1);
      assert.deepEqual(await cols(), shut, `at ${width}`);
      assert.equal(await p.evaluate(() => { const m = document.getElementById("main"); return m.scrollWidth <= m.clientWidth }), true, `no sideways scroll at ${width}`);
      await name.click();
    }
    await p.setViewportSize({width: 1300, height: 900});
    await name.click();
    await p.evaluate(s => mc.update(s), {...s, scanned: 2, pucks: [...s.pucks, solo]});
    assert.equal(await p.locator(".rwyunder").count(), 1, "Chief's first change doesn't fold away what you're reading");
    await p.click(".rwyrow.open .rwyname"); await p.click("#rwy-goals");
    await p.fill("#q", "quiet"); await name.click(); await p.fill("#q", "");
    assert.equal(await p.locator(".rwyunder").count(), 1, "nor does clearing the search it was found by");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: your place in an open row waits through a shorter board without it, unless you do something", async page => {
  const browser = page.context().browser(), pucks = Array.from({length: 40}, (_, i) => ({...puck("s" + i, "Solo " + i, "working"), full_send: true, path: "/w/s" + i}));
  const full = {ts: 1, scanned: 1, pucks}, short = {ts: 1, scanned: 2, pucks: pucks.slice(0, 1)};  // the other host's one change
  const at = p => p.evaluate(() => document.getElementById("main").scrollTop), saved = p => p.evaluate(() => [dashSnapState().goal, dashSnapState().scroll.main]), open = p => p.locator(".rwyname[aria-expanded=true]").count(), put = (p, s, scanned) => p.evaluate(s => mc.update(s), {...s, scanned});
  const start = async () => {
    const p = await boot(browser, {view: "runway"});
    await put(p, full, 1); await p.click("li.rwytrack .rwyname:text-is('Solo 5')"); await p.evaluate(() => { document.getElementById("main").scrollTop = 300 });
    return p;
  };
  let st, p = await start();
  try {
    assert.equal(await at(p), 300);
    st = await p.evaluate(() => dashSnapState());
    for (const n of [2, 3]) {
      await put(p, short, n);
      assert.equal(await open(p), 0); assert.ok(await at(p) < 300, "too short for where you were");
      assert.deepEqual(await saved(p), [st.goal, 300], "quitting now keeps the row and your place");
    }
    await put(p, full, 4);
    assert.deepEqual([await open(p), await at(p)], [1, 300], "its host is back");
    await put(p, short, 5); await p.evaluate(() => mc.openPage("s0"));
    await put(p, full, 6); await p.keyboard.press("Escape");
    assert.deepEqual([await open(p), await at(p)], [1, 300], "back while a page was up");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
  p = await boot(browser, {view: "runway"});
  try {
    await p.evaluate(([st, s]) => { ui.snap = null; mc.restoreState(st); mc.update(s) }, [st, short]);
    await p.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
    assert.deepEqual(await saved(p), [st.goal, 300]);
    await put(p, full, 4);
    assert.deepEqual([await open(p), await at(p)], [1, 300], "a relaunch whose first host has one other change");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
  p = await start();
  try {
    await put(p, short, 2); await p.keyboard.press("Escape"); await put(p, full, 3);
    assert.deepEqual([await open(p), await at(p)], [0, 0], "you moved on: neither the row nor its place comes back");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: an open row counts as open only while its own list has it: its place outlives the host that drives it, and a goal handed over leaves nothing to close", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const at = () => p.evaluate(() => document.getElementById("main").scrollTop), open = () => p.locator(".rwyname[aria-expanded=true]").count(), put = (pucks, scanned) => p.evaluate(s => mc.update(s), {ts: 1, scanned, pucks});
    const others = Array.from({length: 40}, (_, i) => ({...puck("s" + i, "Solo " + i, "working"), full_send: true, path: "/w/s" + i, _runHost: "srv"}));
    const here = {...puck("twin", "Twin goal", "idle"), path: "/w/twin", _runHost: "local"}, srv = [{...here, path: "/srv/twin", full_send: true, _runHost: "srv"}, ...others];
    await put([...srv, here], 1);
    await p.click("li.rwytrack .rwyname:has-text('Twin goal')"); await p.evaluate(() => { document.getElementById("main").scrollTop = 300 });
    await put([here], 2);
    assert.deepEqual([await open(), await p.evaluate(() => dashSnapState().scroll.main)], [0, 300], "this Mac's copy isn't Chief's: the row is away, and so is your place");
    await put([...srv, here], 3);
    assert.deepEqual([await open(), await at()], [1, 300], "its host is back");
    await p.keyboard.press("Escape");
    await put([puck("quiet", "Quiet one", "idle"), others[0]], 4);
    await p.click("#rwy-goals"); await p.click(".rwyt .rwyname:has-text('Quiet one')");
    await p.click(".rwyt .rwyc-by button");
    assert.equal(await open(), 0, "it's a track now");
    await p.click(".rwyhead h1");
    assert.equal(await p.evaluate(() => dashSnapState().goal), null, "nothing stays open unseen");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a reply typed in an open row stays there through a refresh, even when the question on top is answered", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const ping = (id, text, ws, ts) => ({id, text, options: ["Yes", "No"], ws: [ws], ts}), ask = pings => p.evaluate(pings => mc.decisions({pings}), pings);
    const s = {ts: 1, scanned: 1, pucks: ["one", "two"].map(n => ({...puck(n, "Goal " + n, "working"), full_send: true}))};
    await p.evaluate(s => mc.update(s), s);
    await ask([ping("q1", "Which store?", "one", 1), ping("q2", "Drop the table?", "two", 2)]);
    await pickAsk(p, "Which store?");
    await p.click("li.rwytrack .rwyname:has-text('Goal two')");
    const box = ".rwytrail .rwyreply input", here = () => p.evaluate(sel => { const e = document.querySelector(sel); return [e?.value, !!e && e === document.activeElement] }, box);
    await p.click(box); await p.keyboard.type("Half a ");
    await p.evaluate(s => mc.update(s), {...s, scanned: 2, pucks: s.pucks.map(x => ({...x, why: "changed"}))});
    assert.deepEqual(await here(), ["Half a ", true], "after a scan");
    await ask([ping("q2", "Drop the table?", "two", 2)]);
    assert.deepEqual(await here(), ["Half a ", true], "the other question went");
    await p.keyboard.type("thought"); await p.waitForTimeout(450); await p.keyboard.press("Enter");
    await p.waitForFunction(() => /Half a thought/.test(JSON.stringify(window.__posts.filter(m => m.cmd === "answerPing"))));
    assert.deepEqual((await posts(p, "answerPing")).map(m => m.id), ["q2"]);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a half-typed answer keeps its question off the top only while its row shows it: not after another part is picked, nor once the goals are hidden", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const ping = (id, text, ws, ts) => ({id, text, options: ["Yes", "No"], ws: [ws], ts}), ask = pings => p.evaluate(pings => mc.decisions({pings}), pings);
    const mr = runwaySnap().pucks.find(x => x.name === "base").mr, part = (n, iid, on) => ({...puck(n, "Part " + n, "idle"), mr: {...mr, iid, title: "Layer " + n, source_branch: "c-" + n, target_branch: on}});
    await p.evaluate(s => mc.update(s), {ts: 1, scanned: 1, pucks: [{...puck("solo", "Solo goal", "working"), full_send: true}, part("m1", 21, "main"), part("m2", 22, "c-m1")]});
    const solo = ping("q1", "Which store?", "solo", 1), other = ping("q3", "Which port?", "solo", 3), m2 = ping("q2", "Drop the table?", "m2", 2), top = () => p.locator("#main .rwy > .rwycard").allTextContents(), box = ".rwytrail .rwyreply input";
    await ask([solo, m2, other]);
    await pickAsk(p, "Which port?");
    await p.click("#rwy-goals"); await p.click(".rwyt .rwyname");
    await p.click(".rwyparts .rwyname:has-text('Layer m2')");
    await p.click(box); await p.keyboard.type("Half a thought");
    await ask([m2]);
    assert.deepEqual([(await top()).length, await p.inputValue(box)], [0, "Half a thought"], "its row shows it: it stays there");
    await p.click(".rwyparts .rwyname:has-text('Layer m1')");
    assert.match((await top()).join(), /Drop the table/, "another part is picked: on top, or it's nowhere");
    assert.equal(await p.inputValue("#main .rwy > .rwycard .rwyreply input"), "Half a thought");
    await p.click(".rwyparts .rwyname:has-text('Layer m2')");
    await ask([solo, m2, other]); await pickAsk(p, "Which port?");
    await p.click(box); await p.keyboard.type("!"); await p.waitForTimeout(450); await p.keyboard.press("Enter");
    await p.waitForFunction(() => window.__posts.some(m => m.cmd === "answerPing"));
    assert.match((await top()).join(), /Which port/, "an answer in a row leaves the question you picked on top");
    await p.click("#rwy-goals");
    assert.deepEqual([await p.locator(".rwyt").count(), await p.evaluate(() => dashSnapState().goal)], [0, null], "Hide closes what was open in the list");
    await ask([ping("q4", "Rename it?", "m2", 4), solo]); await pickAsk(p, "Which store?");
    await p.click("#rwy-goals"); await p.click(".rwyt .rwyname"); await p.click(".rwyparts .rwyname:has-text('Layer m2')");
    await p.click(box); await p.keyboard.type("Maybe");
    await p.click("#rwy-goals"); await ask([ping("q4", "Rename it?", "m2", 4)]);
    assert.match((await top()).join(), /Rename it/, "the list is hidden: its question is on top");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a number answers only the card that shows numbers, never one in an open row a search found", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    await p.evaluate(s => { mc.update(s); mc.decisions({pings: [{id: "q1", text: "Which store?", options: ["Redis", "SQLite"], ws: ["base"], ts: 1}]}) }, {...runwaySnap(), pucks: runwaySnap().pucks.slice(1)});
    await p.click("li.rwytrack .rwyname:has-text('Part 1')");
    await p.fill("#q", "part 1");
    assert.deepEqual([await p.locator(".rwytrail .rwyopt").count(), await p.locator(".rwycard kbd").count()], [2, 0]);
    await p.click(".rwyhead h1"); await p.waitForTimeout(450); await p.keyboard.press("1");
    await p.fill("#q", ""); await p.click(".rwyhead h1"); await p.waitForTimeout(450); await p.keyboard.press("2");
    await p.waitForFunction(() => window.__posts.some(m => m.cmd === "answerPing"));
    assert.deepEqual((await posts(p, "answerPing")).map(m => m.text), ["SQLite"], "only the one on top takes them");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: in a narrow window an open goal still has Hand to Chief, and each part's status keeps its room", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const mr = runwaySnap().pucks.find(x => x.name === "base").mr, long = "A long name for a part, the kind that a change with several careful words in its title has";
    const part = (n, iid, on) => ({...puck(n, "Part " + n, "idle"), mr: {...mr, iid, title: `${long} ${n}`, source_branch: "c-" + n, target_branch: on}});
    await p.evaluate(s => mc.update(s), {ts: 1, scanned: 1, pucks: [part("m1", 21, "main"), part("m2", 22, "c-m1")]});
    await p.click(".rwyt .rwyname");
    const hands = () => p.locator(".rwyt button:text-is('Hand to Chief')").evaluateAll(es => es.filter(e => e.getClientRects().length).map(e => e.id.slice(0, 3)));
    for (const [width, id] of [[1300, "th-"], [700, "th-"], [480, "to-"]]) {
      await p.setViewportSize({width, height: 900});
      assert.deepEqual(await hands(), [id], `one of them at ${width}`);
      assert.deepEqual(await p.$$eval(".rwyparts .rwysay", es => es.map(e => e.scrollWidth <= e.clientWidth)), [true, true], `where each part is, at ${width}`);
      assert.equal(await p.evaluate(() => { const m = document.getElementById("main"); return m.scrollWidth <= m.clientWidth }), true, `no sideways scroll at ${width}`);
      const [table, trail, name, shown] = await p.evaluate(() => { const w = q => document.querySelector(q).getBoundingClientRect().width; return [w(".rwyt"), w(".rwyunder .rwytrail"), w(".rwyt th"), [...document.querySelectorAll(".rwyt th")].slice(1).reduce((n, e) => n + e.getBoundingClientRect().width, 0)] });
      assert.ok(Math.abs(table - trail) <= 1, `what a row opened is as wide as the table at ${width}: ${trail} of ${table}`);
      assert.ok(Math.abs(table - shown - name) <= 1, `the name has all the room the other columns leave at ${width}: ${name} of ${table - shown}`);
    }
    await p.locator(".rwyparts .rwysay").nth(1).click();
    assert.match(await p.textContent(".rwyparts [aria-current=true]"), /m2$/, "anywhere on a part picks it");
    await p.click("[id^='to-']");
    assert.deepEqual((await posts(p, "fullsend")).map(m => [m.name, m.op]), [["m1", "on"], ["m2", "on"]]);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a change that waits on your go-ahead shows it in its open row", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(), b = s.pucks.find(x => x.name === "base");
    Object.assign(b, {state: "raised", why: "Ready to merge"});
    await p.evaluate(s => mc.update(s), s);
    const n = await p.evaluate(() => runwayGoals().goals.flatMap(g => g.items).filter(it => it.tier === "land").length);
    await p.click("li.rwytrack .rwyname:has-text('Part 1')");
    assert.deepEqual([n, await p.locator(".rwytrail .rwycard.land").count()], [1, 1]);
    assert.ok(await p.locator(".rwytrail .rwycard.land button").count());
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: your place holds on a board with only merged changes, and through an empty first board; Center opens at its own top", async page => {
  const browser = page.context().browser();
  const p = await boot(browser, {view: "runway"});
  try {
    const now = Math.floor(Date.now() / 1000);
    const at = (w = p) => w.evaluate(() => Math.round(document.getElementById("main").scrollTop));
    const end = (w = p) => w.evaluate(() => Math.max(0, document.getElementById("main").scrollHeight - document.getElementById("main").clientHeight));
    const saved = (w = p) => w.evaluate(() => dashSnapState().scroll.main);
    const put = (s, w = p) => w.evaluate(s => mc.update(s), s);
    const settle = (w = p) => w.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
    const wheel = async (dy, w = p) => {
      const b = await w.locator("#main").boundingBox();
      await w.mouse.move(b.x + b.width / 2, b.y + b.height / 2);
      await settle(w);  // WebKit scrolls off the last frame it drew: a wheel right behind a redraw can be lost
      const to = await w.evaluate(dy => { const m = document.getElementById("main"); return Math.max(0, Math.min(m.scrollTop + dy, m.scrollHeight - m.clientHeight)) }, dy);
      await w.mouse.wheel(0, dy);
      await w.waitForFunction(to => Math.abs(document.getElementById("main").scrollTop - to) < .5, to);  // WebKit glides there over about 200 ms: two frames in, it's only partway
      await settle(w);
    };
    const merged = Array.from({length: 10}, (_, i) => ({...puck("m" + i, "Change " + i, "idle"), mr: {iid: i + 1, ref: "#" + (i + 1), forge: "github", title: "Change " + i, state: "merged", merged_at: new Date((now - i) * 1000).toISOString()}}));
    const live = [
      ...Array.from({length: 30}, (_, i) => ({...puck("s" + i, "Solo " + i, "working"), full_send: true})),
      ...Array.from({length: 25}, (_, i) => ({...puck("c" + i, "Center " + i, "working"), full_send: false})),
    ], s = (scanned, pucks) => ({ts: now, scanned, merged, pucks});
    await p.setViewportSize({width: 1300, height: 400});
    await put(s(1, []));
    const emptyEnd = await end();
    assert.ok(emptyEnd > 100, "merged-only board overflows the viewport");
    await wheel(120);
    const mergedTop = await at();
    assert.ok(mergedTop > 0 && mergedTop < emptyEnd, "wheel scrolled partway down the merged-only board");
    assert.equal(await saved(), mergedTop, "only merged work: it scrolls, and is saved");
    await put(s(2, [])); assert.equal(await at(), mergedTop);
    await put(s(3, live)); assert.equal(await at(), mergedTop, "a change that arrives doesn't throw you to the top");
    await wheel(900);
    const deep = await at();
    assert.ok(deep > emptyEnd + 200, "scrolled well past the empty board's bottom");
    await put(s(4, []));
    assert.ok(await at() < deep); assert.equal(await saved(), deep, "too short for it: the place is kept");
    await p.setViewportSize({width: 1300, height: 260});
    await p.waitForTimeout(120);
    assert.equal(await saved(), deep, "shrinking the window during an empty board keeps the place");
    await p.setViewportSize({width: 1300, height: 500});
    await p.waitForTimeout(120);
    assert.equal(await saved(), deep, "growing the window during an empty board keeps the place");
    await p.setViewportSize({width: 1300, height: 400});
    await p.waitForTimeout(120);
    await put(s(5, live)); assert.equal(await at(), deep, "place returns once live work is back");
    await put(s(6, []));
    for (let i = 0; i < 20; i++) await wheel(-1);
    const nudgedTop = await at();
    assert.ok(nudgedTop <= emptyEnd - 15 && nudgedTop < deep, "successive 1px upward wheel steps moved off the bottom");
    assert.equal(await saved(), nudgedTop, "slow 1px upward scroll releases the held place");
    await wheel(-200);
    const upTop = await at();
    assert.ok(upTop < nudgedTop - 20, "wheeled further up on the empty board");
    await wheel(500);
    const backBottom = await at();
    assert.ok(backBottom >= emptyEnd - 1 && backBottom < deep, "wheeled back to the bottom of the empty board");
    assert.equal(await saved(), backBottom, "scrolling up and back down drops the old held place");
    await put(s(7, live));
    assert.equal(await at(), backBottom, "you scrolled meanwhile: that's your place now");
    await wheel(900);
    const beforePage = await at();
    assert.ok(beforePage > emptyEnd + 200);
    await put(s(8, []));
    assert.equal(await saved(), beforePage);
    await p.evaluate(() => mc.openPage("c0"));
    assert.equal(await saved(), 0, "an open workspace page saves its own scroll, not Runway's held place");
    await p.keyboard.press("Escape");
    await put(s(9, live));
    await wheel(900);
    assert.ok(await at() > 400);
    await p.evaluate(() => mc.floor("greenlight"));
    assert.ok(await end() > 100, "Center overview actually overflows the viewport");
    assert.equal(await at(), 0, "Center overview opens at its own top");
    await p.click("#bar .seg button[data-view=list]");
    assert.ok(await end() > 100, "Center list actually overflows the viewport");
    assert.equal(await at(), 0, "Center list opens at its own top");
    await p.evaluate(() => mc.floor("runway"));
    await wheel(600);
    assert.ok(await at() > 300);
    await p.evaluate(() => mc.floor("greenlight"));
    assert.ok(await end() > 100);
    assert.equal(await at(), 0, "from further down Runway back to List too");
    await p.evaluate(() => mc.floor("runway"));
    await p.click("li.rwytrack .rwyname:has-text('Solo 0')");
    await p.click(".rwytrail [id^='tp-']");
    await p.evaluate(puck => mc.page({req: ui.page.req, name: ui.page.name, facts: {puck, history: Array.from({length: 30}, (_, i) => ({ts: 1700000000 + i, kind: "step", summary: "Step " + i, detail: "Detail " + i}))}}), live[0]);
    await wheel(500);
    assert.ok(await at() > 100, "workspace page opened from Runway actually scrolled");
    await p.evaluate(() => mc.floor("greenlight"));
    assert.ok(await end() > 100);
    assert.equal(await at(), 0, "leaving Runway from a scrolled workspace page also opens Center at its top");
    await p.evaluate(() => mc.floor("runway"));
    await p.keyboard.press("Escape");
    await wheel(700);
    const relaunchTop = await at();
    assert.ok(relaunchTop > emptyEnd + 200);
    const snapState = await p.evaluate(() => dashSnapState());
    const fresh = await browser.newPage();
    try {
      fresh._errs = [];
      fresh.on("pageerror", e => fresh._errs.push(e.message));
      await fresh.setViewportSize({width: 1300, height: 400});
      await fresh.addInitScript(strayNull);
      await fresh.addInitScript(() => { window.webkit = {messageHandlers: {mc: {postMessage: () => {}}}} });
      await fresh.goto(PAGE);
      await fresh.evaluate(st => mc.restoreState(st), snapState);
      await put(s(10, []), fresh);
      await settle(fresh);
      assert.equal(await saved(fresh), relaunchTop, "a relaunch whose first host has nothing keeps the saved place");
      await put(s(11, live), fresh);
      assert.equal(await at(fresh), relaunchTop, "a relaunch whose first host has nothing restores it once live work arrives");
      assert.deepEqual(fresh._errs, []);
    } finally { await fresh.close() }
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: search finds a change by what its row says, its question, Chief's decisions and merged work, and says what else Center has", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(), now = Math.floor(Date.now() / 1000), b = s.pucks.find(x => x.name === "base");
    Object.assign(b, {activity: [{ts: now - 60, kind: "decided", step: "ci_green", summary: "Chief retried the walrus job", detail: "It had timed out", ok: true}]});
    s.pucks.push({...puck("solo", "Solo goal", "working"), full_send: true, full_send_since: now - 60});
    s.pucks.push({...puck("park-solo", "Solo parked note", "idle"), hidden: true});
    await p.evaluate(s => { mc.update(s); mc.decisions({pings: [{id: "q7", text: "Which pelican store?", options: ["Redis", "SQLite"], ws: ["base"], ts: 1}]}) }, s);
    const q = async t => { await p.fill("#q", t); return {tracks: await p.$$eval("li.rwytrack .rwyname", es => es.map(e => e.textContent)), merged: await p.locator("#rwy-merged li").count(), calls: await p.locator(".rwycalls li").count(), asks: await p.locator("[id^='rwy-n-']").count(), rows: await p.$$eval(".rwyt .rwyname", es => es.map(e => e.textContent)), text: await p.textContent("#main")} };
    assert.deepEqual((await q("#1")).tracks, ["Part 1"], "its PR's number");
    const walrus = await q("walrus"); assert.deepEqual([walrus.calls, walrus.tracks], [1, ["Part 1"]], "a decision, and the change it was on");
    assert.equal((await q("timed out")).calls, 1, "a decision's detail");
    assert.equal((await q("pelican")).asks, 1, "a question"); assert.equal((await q("sqlite")).asks, 1, "one of its answers");
    const part = await q("part 2"); assert.deepEqual([part.merged, part.tracks], [1, []], "a merged part, not its sibling");
    assert.match(part.text, /1 match(?!e)/);
    assert.equal((await q("merged")).merged, 1);
    assert.deepEqual((await q("quiet")).rows, ["Quiet one"], "a goal Chief hasn't got, without unfolding the list");
    const rev = await q("review"); assert.match(rev.text, /1 workspace in Center matches\./, "a review isn't on Runway: it counts what Center has");
    const solo = await q("solo"); assert.equal(await p.locator("#rwy-more").textContent(), "1 more in Center", "positive hits also count extra Center matches");
    assert.deepEqual(solo.tracks, ["Solo goal"]);
    await p.click("#rwy-more");
    assert.deepEqual([await p.evaluate(() => [ui.view, ui.q]), await p.locator("#qn-parked").count()], [["overview", "solo"], 1], "clicking N more in Center switches to Center with the query");
    await p.evaluate(() => mc.floor("runway"));
    await q("solo"); await p.press("#q", "Enter");
    assert.deepEqual([await p.textContent(".rwytrack.open .rwyname"), await p.evaluate(() => ui.q)], ["Solo goal", ""], "Enter opens the first match");
    // Searching a question while inside an open goal clears the goal, shows the question, and leaves #q focused no more
    await q("pelican"); await p.press("#q", "Enter");
    assert.deepEqual([await p.evaluate(() => [ui.q, ui.goal, document.activeElement.id !== "q"]), await p.locator(".rwycard", {hasText: "pelican"}).count()], [["", null, true], 1], "Enter on a question from inside a goal brings it up and moves focus out of #q");
    await p.waitForTimeout(450); await p.keyboard.press("1");
    assert.equal((await posts(p, "answerPing")).at(-1)?.text, "Redis", "1-9 shortcut works right after Enter opens a question");
    assert.match((await q("zzzz")).text, /Nothing on Runway matches/);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: search reads what was checked on a merge and a title that is also a state's name; Enter never closes the match", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(), now = Math.floor(Date.now() / 1000), top = s.pucks.find(x => x.name === "top"), q = async t => { await p.fill("#q", t); return [await p.$$eval("li.rwytrack .rwyname", es => es.map(e => e.textContent)), await p.locator(".rwym").count()] };
    top.mr.title = "Fix crashed login"; top.mr.verify = {phase: "pass", verdict: "pass", quality: {security: {state: "full", note: "Audited the zebra exchange"}, speed: {state: "part", note: "Timed one ostrich"}, clean_code: {state: "full", note: "Tidied helpers"}}};
    s.pucks.push({...puck("plain-m", "Update README", "idle"), state: "done", mr: {iid: 4, state: "merged", title: "Update README", source_branch: "readme", target_branch: "main", role: "author"}, activity: [{ts: now - 30, kind: "merge", summary: "Merged #4", ok: true}]});
    s.pucks.push({...puck("dir", "Fix working directory", "idle"), full_send: true, branch: "fix-crashed-branch"});
    s.pucks.push({...puck("done-c", "Shipped fix", "idle"), state: "done", activity: [{ts: now - 50, kind: "decided", step: "ci_green", summary: "Chief skipped narwhal cache", detail: "Already fresh", ok: true}]});
    await p.evaluate(s => mc.update(s), s);
    assert.deepEqual([await q("zebra"), await q("ostrich"), await q("partly checked")], [[[], 1], [[], 1], [[], 1]], "the proof, by its notes and its words");
    assert.deepEqual([await q("security"), await q("bugs"), await q("codex"), await q("checked")], [[[], 1], [[], 0], [[], 0], [[], 1]], "unrecorded proof labels never flood unrelated merges or fuzzy-match codex");
    assert.equal((await q("crashed"))[1], 1, "a merged title"); assert.ok((await q("crashed"))[0].includes("Fix working directory"), "a state word still searches a change's branch");
    assert.ok((await q("working"))[0].includes("Fix working directory"));
    await q("zebra"); await p.press("#q", "Enter"); await p.focus("#q"); await p.press("#q", "Enter");
    assert.deepEqual([await p.locator(".rwyproof").count(), await p.evaluate(() => document.activeElement.textContent)], [1, "Fix crashed login"], "open already: Enter goes to it");
    // Decision-only match (shipped goal): Enter focuses Change… without firing askChief
    const askBefore = (await posts(p, "askChief")).length;
    await q("narwhal"); await p.press("#q", "Enter");
    assert.deepEqual([await p.evaluate(() => document.activeElement.id), (await posts(p, "askChief")).length], ["rwy-ch-0", askBefore], "Enter on a decision-only match focuses it without asking Chief");
    // >3 matching questions all render in search, and answer details are searchable
    await p.evaluate(() => mc.decisions({pings: [1, 2, 3, 4].map(i => ({id: "m" + i, text: `Choose alpaca ${i}?`, options: ["Yes", "No"], ws: ["base"], ts: i, deadline: i === 4 ? {at: Math.floor(Date.now() / 1000) + 3600, label: "5pm flamingo", choice: "Yes"} : null}))}));
    await q("alpaca");
    assert.deepEqual([await p.locator("[id^='rwy-n-']").count(), await p.locator("#rwy-queue").count()], [4, 0], "search shows all matching questions without slicing to 3");
    await q("flamingo");
    assert.equal(await p.locator("[id^='rwy-n-']").count(), 1, "answer detail text is searchable");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: search covers sent-back tracks only when shown, question notes, and Center twin/acting eligibility", async page => {
  const now = Math.floor(Date.now() / 1000), p = await boot(page.context().browser(), {view: "runway", runway: JSON.stringify({seen: now - 7200, at: 1})});
  try {
    const A = ["mr_open", "reviewed", "no_conflicts", "ci_green", "threads", "verified", "ready", "merge"];
    const back = (name, state) => ({...puck(name, name, state), state: state === "crashed" ? "crashed" : "working", full_send: true, full_send_since: now - 3600, steps: A, step: "reviewed", step_index: 1,
      activity: [{ts: now - 600, kind: "stage", ok: true, summary: "2.0 verified/agent → 1.0 reviewed/agent"}, {ts: now - 9000, kind: "stage", ok: true, summary: "1.0 mr_open/agent → 2.0 verified/agent"}]});
    const s = {ts: now, scanned: now, pucks: [
      back("sent-ok", "working"), back("sent-off", "crashed"),
      {...puck("twin", "Plain review", "idle"), path: "/w/twin", step: "review"},
      {...puck("twin", "Remote quokka review", "idle"), path: "/far/twin", _runHost: "far", step: "review"},
      {...puck("busy-q", "Busy quokka review", "idle"), path: "/w/busy-q", step: "review"},
    ]};
    await p.evaluate(s => {
      mc.update(s);
      mc.paths(["/w/sent-ok", "/w/sent-off", "/w/twin", "/w/busy-q"], []);
      mc.decisions({approvals: [{id: "ap1", ts: 1, switchTo: "ibex-model", calls: [{kind: "exec", tool: "Bash", what: "npm test"}]}]});
      const busy = ui.snap.pucks.find(x => x.name === "busy-q");
      ui.acting[wsKey(busy)] = {name: busy.name, host: "", path: busy.path, at: Date.now(), done: 0};
      render();
    }, s);
    await p.fill("#q", "sent back to review");
    assert.deepEqual(await p.$$eval("li.rwytrack .rwyname", es => es.map(e => e.textContent)), ["Sent-ok"], "sent-back wording matches track rows, not urgent rows that hide it");
    await p.fill("#q", "ibex-model");
    assert.equal(await p.locator("[id^='rwy-n-']").count(), 1, "question note text is searchable");
    await p.fill("#q", "quokka");
    assert.match(await p.textContent("#main"), /1 workspace in Center matches\./, "counts remote twin of an in-view workspace and excludes acting workspaces");
    await p.evaluate(() => { ui.acting = {}; render() });
    await p.fill("#q", "quokka");
    assert.match(await p.textContent("#main"), /2 workspaces in Center match\./, "once acting clears, both Center matches count");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: the keys stay in the page when their control goes, and a goal's list comes back where it was", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(), focused = () => p.evaluate(() => document.activeElement.id);
    for (let i = 0; i < 40; i++) s.pucks.push({...puck("w" + i, "Goal " + i, "working")});
    await p.evaluate(s => { mc.update(s); mc.decisions({pings: [{id: "q1", text: "Which store?", options: ["Redis", "SQLite"], ws: ["base"], ts: 1}]}) }, s);
    await p.click(".rwynext button:has-text('Which store?')");
    await p.focus(".rwycard button:has-text('Redis')"); await p.waitForTimeout(450); await p.keyboard.press("Enter");
    assert.match(await focused(), /-more$|-open$|^tr-/, "after an answer: nothing that answers the next one");
    await p.click("#rwy-goals");
    const name = p.locator(".rwyt .rwyname", {hasText: "Goal 30"});
    await name.scrollIntoViewIfNeeded();
    const top = await p.evaluate(() => document.getElementById("main").scrollTop);
    assert.ok(top > 0);
    await name.click();
    assert.equal(await p.locator(".rwyparts").count(), 0, "one part: no list of one row");
    await p.click(".rwytrail [id^='tp-']");
    assert.match(await p.textContent("#bar .back"), /Runway$/);
    await p.keyboard.press("Escape");
    assert.match(await focused(), /^tp-/, "back on the part it was opened from");
    await p.keyboard.press("Escape");
    assert.equal(await p.evaluate(() => document.activeElement.textContent), "Goal 30");
    assert.equal(await p.evaluate(() => document.getElementById("main").scrollTop), top);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: the floor bar goes up to it and back down to the Center view you left; a relaunch keeps it", async page => {
  const p = await boot(page.context().browser(), {view: "list"});
  try {
    await p.evaluate(() => mc.floor("runway"));
    assert.equal(await p.locator(".rwy").count(), 1);
    assert.equal(await p.evaluate(() => dashSnapState().view), "runway");
    await p.evaluate(() => mc.floor("greenlight"));
    assert.equal(await p.getAttribute("#bar .seg button[data-view=list]", "aria-pressed"), "true");
    assert.deepEqual((await posts(p, "floor")).map(m => m.at), ["greenlight", "runway", "greenlight"]);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
  const ctx = await page.context().browser().newContext();  // a relaunch: the page loads again on what it stored, one store for every window
  try {
    const open = async (win, st) => {
      const w = await ctx.newPage();
      await w.addInitScript(() => { window.webkit = {messageHandlers: {mc: {postMessage: () => {}}}} });
      await w.goto(PAGE + "?win=" + win);
      if (st) await w.evaluate(st => mc.restoreState(st), st);
      await w.evaluate(s => mc.update(s), runwaySnap());
      return w;
    };
    const main = await open("main"), other = await open("l1:2"), third = await open("l1:3");  // third: on Overview, never switched
    await third.evaluate(() => mc.floor("runway"));
    await main.click("#bar .seg button[data-view=list]");
    await main.evaluate(() => mc.floor("runway"));
    await main.click("li.rwytrack .rwyname:has-text('Part 1')");
    await other.click("#bar .seg button[data-view=list]"); await other.click("#bar .seg button[data-view=overview]");
    const st = await main.evaluate(() => dashSnapState());
    await main.close();
    const again = await open("main", st);
    assert.equal(await again.textContent("li.rwytrack.open .rwyname"), "Part 1", "the row that was open");
    await again.evaluate(() => mc.floor("greenlight"));
    assert.equal(await again.getAttribute("#bar .seg button[data-view=list]", "aria-pressed"), "true", "its own Center view, not the other window's");
    const st3 = await third.evaluate(() => dashSnapState());
    await third.close();
    const back = await open("l1:3", st3);
    await back.evaluate(() => mc.floor("greenlight"));
    assert.equal(await back.getAttribute("#bar .seg button[data-view=overview]", "aria-pressed"), "true", "not the main window's List");
  } finally { await ctx.close() }
});
test("Runway: PRs stacked on each other are one goal, with its merged ones counted; picking a part switches the lanes to it", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(), mr = s.pucks.find(x => x.name === "base").mr;
    const part = (n, iid, on, state = "opened") => ({...puck(n, "Part " + n, state === "merged" ? "done" : "working"), activity: [{ts: Math.floor(Date.now() / 1000) - 60, kind: "dispatch", summary: "Move of " + n, ok: true}], mr: {...mr, iid, state, title: `Part ${n}`, source_branch: "c-" + n, target_branch: on}});
    s.pucks = [part("m1", 21, "main", "merged"), puck("alone", "Alone", "working"), part("m2", 22, "c-m1"), part("m3", 23, "c-m2")];
    await p.evaluate(s => mc.update(s), s);
    assert.deepEqual((await p.$$eval(".rwyt .rwyname", es => es.map(e => e.textContent))).sort(), ["Alone", "Part m1"]);
    assert.match(await p.locator(".rwyt tbody tr", {hasText: "Part m1"}).locator(".rwydone").textContent(), /1 of 3 parts/);
    await p.click(".rwyt .rwyname:has-text('Part m1')");
    assert.deepEqual(await p.$$eval(".rwyparts .rwyname", es => es.map(e => e.textContent)), ["Part m1", "Part m2", "Part m3"]);
    assert.deepEqual(await p.$$eval(".rwyparts .rwysay", es => es.map(e => e.textContent)), ["Done", "An agent is on it", "An agent is on it"], "where each part is");
    assert.equal(await p.textContent(".rwyparts [aria-current=true]"), "Part m2", "it opens on a part still to come");
    assert.match(await p.textContent("#fs-actlog"), /Move of m2/);
    await p.click(".rwyparts .rwyname:has-text('Part m3')");
    assert.equal(await p.textContent(".rwyparts [aria-current=true]"), "Part m3");
    assert.match(await p.textContent("#fs-actlog"), /Move of m3/); assert.doesNotMatch(await p.textContent("#fs-actlog"), /Move of m2/, "the lanes are the picked part's");
    s.pucks.find(x => x.name === "m2").full_send = true;
    await p.evaluate(s => { mc.update({...s, scanned: 2}); mc.decisions({pings: [{id: "q2", text: "Which store?", options: ["Redis", "SQLite"], ws: ["m2"], ts: 1}]}) }, s);
    assert.deepEqual(await p.$$eval(".rwyparts .rwysay", es => es.map(e => e.textContent)), ["Done", "Waiting on your answer, with Chief", "An agent is on it"], "a question is on its own part");
    assert.equal(await p.textContent(".rwyrow.open .pill"), "Needs you");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a question that names several goals' workspaces is on each of them", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(); s.pucks = [puck("one", "Goal one", "working"), puck("two", "Goal two", "working"), puck("three", "Goal three", "working")];
    const q = {id: "q9", text: "CI is down: wait or retry?", options: ["Wait", "Retry"], ws: ["one", "two"], ts: 1};
    await p.evaluate(([s, q]) => { mc.update(s); mc.decisions({pings: [q]}) }, [s, q]);
    for (const [g, n] of [["Goal one", 1], ["Goal two", 1], ["Goal three", 0]]) {
      await p.click(`.rwyt .rwyname:has-text('${g}')`);
      assert.equal(await p.locator("#rwy-up").count(), n, g);  // the card on top has it: the row leads up to it
      if (n) { await p.click("#rwy-up"); assert.equal(await p.evaluate(() => document.activeElement.closest(".rwycard")?.querySelector("h2").textContent), q.text, g) }
      await p.keyboard.press("Escape");
    }
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a workspace is Chief's whichever host's copy shows, and taking a goal back takes every copy of its MR", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(), t = {...puck("twin", "Twin", "working"), full_send: true, _runHost: "srv"};
    s.pucks = [t, {...puck("twin", "Twin", "waiting"), _runHost: "local"}];
    await p.evaluate(s => mc.update(s), s);
    assert.deepEqual([await p.locator("li.rwytrack .d.k-needs").count(), await p.locator("li.rwytrack").count(), await p.locator(".rwyt, #rwy-goals").count()], [1, 1, 0], "never handed over a second time");
    await p.click("li.rwytrack [id^='tb-']");
    assert.deepEqual((await posts(p, "fullsend")).map(m => [m.name, m.op, m.host]), [["twin", "off", "srv"]]);
    const ping = {id: "q5", text: "Which store?", options: ["Redis", "SQLite"], ws: ["twin"], ts: 1, host: "local"};  // both copies ask: the server's stands for it, the Mac's question is still its own
    await p.evaluate(([s, ping]) => { ui.goal = null; ui.fsing = {}; ui.fsTwinOf = {}; mc.update(s); mc.decisions({pings: [ping]}) }, [{...s, scanned: 3, pucks: [{...puck("twin", "Twin", "waiting"), full_send: true, _runHost: "srv", path: "/srv/twin"}, s.pucks[1]]}, ping]);
    await p.click("li.rwytrack .rwyname");
    assert.equal(await p.locator(".rwycard", {hasText: "Which store?"}).count(), 1);
    await p.evaluate(() => mc.decisions({pings: []}));
    await p.evaluate(s => { ui.goal = null; mc.update(s) }, {...s, scanned: 5, pucks: [{...puck("twin", "Twin", "idle"), state: "crashed", full_send: true, _runHost: "srv", path: "/srv/twin"}, s.pucks[1]]});
    await p.click(".rwycard button:has-text('Answer…')"); await p.keyboard.press("z"); await p.keyboard.press("Escape");
    assert.deepEqual([await p.locator(".rwycard").count(), await p.locator("li.rwytrack .d.k-needs").count()], [0, 1], "snoozed on one host, crashed on the other: it still waits on you");
    const base = runwaySnap().pucks.find(x => x.name === "base");
    await p.evaluate(s => { ui.goal = null; window.__posts = []; mc.update(s) }, {...s, scanned: 6, pucks: [base, {...base, name: "base-2", path: "/w/base-2"}]});
    await p.click("li.rwytrack [id^='tb-']");
    assert.deepEqual((await posts(p, "fullsend")).map(m => [m.name, m.op]), [["base", "off"], ["base-2", "off"]]);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a track's hexagon sends it back to Center with every copy of its MR, a double-click only the one, and Undo hands it over again", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const base = runwaySnap().pucks.find(x => x.name === "base"), s = {...runwaySnap(), pucks: [base, {...base, name: "base-2", path: "/w/base-2"}, {...puck("solo", "Solo", "working"), full_send: true}, {...puck("duo", "Duo", "working"), full_send: true}]};
    const sent = async () => (await posts(p, "fullsend")).map(m => [m.name, m.op]), names = () => p.$$eval("li.rwytrack .rwyname", es => es.map(e => e.textContent)), clear = () => p.evaluate(() => { window.__posts = [] });
    await p.evaluate(s => mc.update(s), s);
    assert.equal((await names()).length, 3);
    await p.click('[aria-label="Return Part 1 to Center"]');
    assert.deepEqual(await sent(), [["base", "off"], ["base-2", "off"]]);
    assert.deepEqual((await names()).sort(), ["Duo", "Solo"]);
    assert.equal(await p.evaluate(() => document.activeElement.id), "rwy-back-undo", "the keys go to Undo");
    const off = {...s, scanned: 9, pucks: s.pucks.map(x => x.mr && x.name.startsWith("base") ? {...x, full_send: false} : x)};
    await p.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; mc.update(s) }, off);
    assert.match(await p.textContent(".rwyundo"), /^Part 1 is back in Center/, "still offered once the board agrees");
    await clear(); await p.click("#rwy-back-undo");
    assert.deepEqual((await sent())[0], ["base", "on"]);
    assert.deepEqual([(await names()).includes("Part 1"), await p.locator(".rwyundo").count()], [true, 0]);
    await clear(); await p.locator('li.rwytrack [aria-label^="Return "]').first().dblclick();
    assert.equal(new Set((await sent()).map(m => m[0].replace("-2", ""))).size, 1, "the row that slid up stays");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: only what Chief chose itself is listed, and a merge is as old as its merge", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const now = Math.floor(Date.now() / 1000), s = runwaySnap(), base = s.pucks.find(x => x.name === "base"), top = s.pucks.find(x => x.name === "top");
    base.activity = [["Chief chose: Retry"], ["You chose: Keep waiting"], ["Deadline default chose: Wait"], ["Chief chose: Close it", false]].map(([summary, ok = true]) => ({ts: now - 60, kind: "decided", step: "ci_green", summary, ok}));
    const merged = (n, iid, ago) => ({...top, name: n, path: "/w/" + n, mr: {...top.mr, iid, title: n, source_branch: n, target_branch: "main", merged_at: ago == null ? null : new Date((now - ago) * 1000).toISOString()}, activity: [{ts: now - 60, kind: "stage", summary: "(new) → done", ok: true}]});
    s.pucks = [base, merged("Fresh", 31, 3600), merged("Old", 32, 31 * 86400), merged("Unknown", 33, null)];
    await p.evaluate(s => mc.update(s), s);
    await p.click("#rwy-calls");
    assert.deepEqual(await p.$$eval(".rwycalls b", es => es.map(e => e.textContent)), ["Chose: Retry"]);
    assert.deepEqual(await p.$$eval(".rwym", es => es.map(e => [e.querySelector(".rwyname").textContent, !!e.querySelector("time").textContent])), [["Fresh", true], ["Old", true], ["Unknown", false]], "one with no date is last, and never passes for new");
    assert.match(await p.textContent(".rwyhead p"), /1 merged since you last looked/);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a second click on an answer never lands on what took its place", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const q = (id, ws) => ({id, text: `Which store for ${ws}?`, options: ["Redis", "SQLite"], ws: [ws], ts: 1});
    await p.evaluate(([s, pings]) => { mc.update(s); mc.decisions({pings}) }, [runwaySnap(), [q("q1", "ask"), q("q2", "base"), q("q3", "quiet")]]);
    const b = await p.locator(".rwycard button:has-text('Redis')").boundingBox();
    await p.mouse.dblclick(b.x + b.width / 2, b.y + b.height / 2);
    assert.deepEqual((await posts(p, "answerPing")).map(m => m.id), ["q1"]);
    await p.waitForTimeout(450);
    await p.click(".rwycard button:has-text('Redis')");
    assert.deepEqual((await posts(p, "answerPing")).map(m => m.id), ["q1", "q2"], "a click of its own still answers");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: an agent's old menu never answers its new question", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(), acts = () => p.$$eval(".rwycard .rwyopt b, .rwycard .rwyacts button", es => es.map(e => e.textContent));
    await p.evaluate(s => mc.update(s), s);
    assert.deepEqual(await acts(), ["Answer…", "Ask Chief…"]);
    await p.click(".rwycard button:has-text('Answer…')");
    await p.evaluate(() => mc.asked({name: "ask", kind: "menu", question: "Delete the table?", options: [{key: "1", label: "Yes"}, {key: "2", label: "No"}]}));
    await p.keyboard.press("Escape");
    assert.deepEqual(await acts(), ["Yes", "No", "Details…", "Ask Chief…"], "read: answered from the card");
    const a = s.pucks[0].agent; a.since += 60000; a.last = "Deploy it now?";
    await p.evaluate(s => mc.update(s), {...s, scanned: 2});
    assert.deepEqual([await acts(), await p.textContent(".rwycard h2")], [["Answer…", "Ask Chief…"], "Deploy it now?"]);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a question that changes under the press never gets the old one's answer; an unrelated refresh keeps the click", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const menu = question => p.evaluate(question => mc.asked({name: "ask", kind: "menu", question, options: [{key: "1", label: "Yes"}, {key: "2", label: "No"}]}), question);
    const acts = () => p.$$eval(".rwycard .rwyopt b, .rwycard .rwyacts button", es => es.map(e => e.textContent));
    const press = async (label, during) => {  // a real press, what the app sends during it, and the release
      await p.hover(`.rwycard .rwyopt b:text-is("${label}")`); await p.mouse.down(); await during(); await p.mouse.up(); await p.waitForTimeout(50);
    };
    const s = runwaySnap(), a = s.pucks[0].agent, board = () => { s.scanned++; return p.evaluate(s => mc.update(s), s) };
    const sent = async () => (await posts(p, "answer")).map(m => [m.text, m.pick]);
    const ask = async q => { await p.click(".rwycard button:has-text('Answer…')"); await menu(q); await p.keyboard.press("Escape"); await p.waitForTimeout(450) };
    await board(); await ask("Run the tests?");
    await press("Yes", () => { a.since += 60000; a.last = "Deploy it now?"; return board() });
    assert.deepEqual(await sent(), [], "the old Yes went to the new question");
    assert.deepEqual([await acts(), await p.textContent(".rwycard h2")], [["Answer…", "Ask Chief…"], "Deploy it now?"], "the new question waits, unanswered");
    assert.match(await p.textContent(".toast"), /Your answer wasn't sent.*ask moved on/);
    await p.waitForTimeout(450); await ask("Deploy it now?");
    await press("Yes", () => menu("Drop the table?"));  // the same wait, read again: another menu
    assert.deepEqual(await sent(), [], "the old Yes went to the menu read after it");
    await p.waitForTimeout(450);
    await press("No", () => { a.state = "working"; return board() });
    assert.deepEqual(await sent(), [], "an answer went to an agent back at work");
    a.state = "waiting"; await board(); await p.waitForTimeout(450);
    await press("No", () => { s.pucks[1].goal = "Renamed"; return board() });
    assert.deepEqual(await sent(), [["2", true]], "an unrelated refresh lost the click");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("answer sheet: a question that changes under the press gets neither the old option nor the old words, and the draft stays", async page => {
  const p = await boot(page.context().browser());
  try {
    const s = JSON.parse(JSON.stringify(SNAP)), a = s.pucks[0].agent, asked = over => p.evaluate(r => mc.asked(r), {name: "plan-a", ...over});
    const press = async (sel, last) => { await p.hover(sel); await p.mouse.down(); a.since += 60000; a.last = last; s.scanned++; await p.evaluate(s => mc.update(s), s); await p.mouse.up(); await p.waitForTimeout(50) };
    await p.evaluate(() => openAnswer("plan-a"));
    await asked({kind: "menu", question: "Which one?", options: [{key: "1", label: "Left"}, {key: "2", label: "Right"}]});
    await press(".sheet .aopts button:has-text('Left')", "Delete it?");
    assert.deepEqual(await posts(p, "answer"), [], "the old option went to the new question");
    await asked({kind: "prompt", question: "Delete it?", options: []});
    await p.fill("#areply", "yes, delete it"); await press("#asend", "Push to main?");
    assert.deepEqual(await posts(p, "answer"), [], "the old words went to the new question");
    await asked({kind: "prompt", question: "Push to main?", options: []});
    assert.equal(await p.inputValue("#areply"), "yes, delete it", "what you typed was lost");
    await p.click("#asend");
    assert.deepEqual((await posts(p, "answer")).map(m => m.text), ["yes, delete it"], "a click with nothing new under it sends");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("answer sheet: picks for questions that change under the press aren't sent, then or by the next click", async page => {
  const p = await boot(page.context().browser());
  try {
    const ask = qs => p.evaluate(qs => mc.asked({name: "plan-a", kind: "menu", question: "Two things", options: [], questions: qs.map(question => ({question, options: ["Yes", "No"]}))}), qs);
    const fill = async () => { for (const i of [0, 1]) { await p.waitForTimeout(450); await p.click(`#aopt-${i}-0`) } await p.waitForTimeout(450) };
    const send = async during => { await p.hover("#asend"); await p.mouse.down(); await during(); await p.mouse.up(); await p.waitForTimeout(50) };
    await p.evaluate(() => openAnswer("plan-a")); await ask(["Run tests?", "Lint?"]); await fill();
    await send(() => ask(["Drop the table?", "Force push?"]));
    assert.deepEqual(await posts(p, "answer"), [], "old picks went to new questions");
    assert.equal(await p.isDisabled("#asend"), true, "the old picks were carried into the new questions");
    await fill(); await send(() => ask(["Drop the table?", "Force push?"]));
    assert.equal((await posts(p, "answer")).length, 1, "the same questions read again lost the click");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("answer sheet: when one of its questions changes under the press, only that one's answer goes, after a failed read too", async page => {
  const p = await boot(page.context().browser());
  try {
    const ask = qs => p.evaluate(qs => mc.asked({name: "plan-a", kind: "menu", question: "Two things", options: [], questions: qs.map(question => ({question, options: ["Yes", "No"]}))}), qs);
    await p.evaluate(() => openAnswer("plan-a")); await ask(["Run tests?", "Lint?"]);
    await p.fill("#aother", "only the slow ones"); await p.click("#atab-1"); await p.waitForTimeout(450); await p.click("#aopt-1-0"); await p.waitForTimeout(450);
    await p.hover("#asend"); await p.mouse.down(); await p.evaluate(() => mc.asked({name: "plan-a", error: "host busy"})); await ask(["Run tests?", "Force push?"]); await p.mouse.up(); await p.waitForTimeout(50);
    assert.deepEqual(await posts(p, "answer"), [], "an old pick went to a new question");
    assert.match(await p.textContent(".acount"), /1 of 2/);
    await p.click("#atab-0"); assert.equal(await p.inputValue("#aother"), "only the slow ones", "the answer to the unchanged question was lost");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("answer sheet: picks follow the questions drawn under the press, whatever the order of their fields or a question left out", async page => {
  const p = await boot(page.context().browser());
  try {
    const q = question => ({question, header: "H", options: [{label: "Yes", description: "y"}, {label: "No", description: "n"}]}), none = {question: "No options", options: []};
    const flip = q => ({options: q.options.map(o => ({description: o.description, label: o.label})), header: q.header, question: q.question});  // the same, its keys the other way round
    const ask = questions => p.evaluate(questions => mc.asked({name: "plan-a", kind: "menu", question: "Two things", options: [], questions}), questions);
    const press = async during => { await p.hover("#asend"); await p.mouse.down(); await during(); await p.mouse.up(); await p.waitForTimeout(50) };
    await p.evaluate(() => openAnswer("plan-a")); await ask([none, q("A?"), q("B?")]);
    for (const i of [0, 1]) { await p.click(`#aopt-${i}-0`); await p.waitForTimeout(450) }
    await press(() => ask([none, q("A?"), q("C?")]));
    assert.deepEqual([(await posts(p, "answer")).length, await p.isDisabled("#asend"), await p.textContent(".acount")], [0, true, "1 of 2 answered"], "B's answer was left on C");
    await p.click("#aopt-1-1"); await p.waitForTimeout(450);
    await press(() => ask([none, flip(q("A?")), flip(q("C?"))]));
    assert.deepEqual((await posts(p, "answer")).map(m => JSON.parse(m.text).answers.map(a => [a.question, a.keys])), [[["A?", ["1"]], ["C?", ["2"]]]], "the same questions, their fields in another order, lost the click");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("answer sheet: an answer goes along with its question when others come or go before it under the press", async page => {
  const p = await boot(page.context().browser());
  try {
    const ask = qs => p.evaluate(qs => mc.asked({name: "plan-a", kind: "menu", question: "Two things", options: [], questions: qs.map(question => ({question, options: ["Yes", "No"]}))}), qs);
    const press = async qs => { await p.hover("#asend"); await p.mouse.down(); await ask(qs); await p.mouse.up(); await p.waitForTimeout(450) };
    await p.evaluate(() => openAnswer("plan-a")); await ask(["A?", "B?"]);
    await p.click("#aopt-0-0"); await p.waitForTimeout(450); await p.fill("#aother", "only on Fridays");
    await press(["C?", "A?", "B?"]);
    assert.deepEqual([(await posts(p, "answer")).length, await p.textContent(".acount"), await p.textContent("#aq")], [0, "2 of 3 answered", "C?"]);
    await p.click("#aopt-0-1"); await p.waitForTimeout(450);
    await press(["B?", "C?"]);
    assert.equal((await posts(p, "answer")).length, 0, "picks for three questions went to two");
    await p.click("#asend");
    assert.deepEqual((await posts(p, "answer")).map(m => JSON.parse(m.text).answers.map(a => [a.question, a.keys, a.text])), [[["B?", [], "only on Fridays"], ["C?", ["2"], ""]]]);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("answer sheet: a chat message doesn't answer words that came under the press, and stays in the box", async page => {
  const p = await boot(page.context().browser());
  try {
    const menu = (said, label = "Left") => p.evaluate(([said, label]) => mc.asked({name: "plan-a", kind: "menu", question: "Which one?", chat: "3", said, options: [{key: "1", label}]}), [said, label]);
    await p.evaluate(() => openAnswer("plan-a")); await menu(""); await p.click("#achat"); await p.fill("#areply", "why not both?");
    await p.hover("#asend"); await p.mouse.down(); await menu("Both would double the cost."); await p.mouse.up(); await p.waitForTimeout(50);
    assert.deepEqual(await posts(p, "answer"), [], "it answered words nobody had read");
    assert.equal(await p.inputValue("#areply"), "why not both?", "what you typed was lost");
    await p.hover("#asend"); await p.mouse.down(); await menu("Both would double the cost.", "Up"); await p.mouse.up(); await p.waitForTimeout(50);
    assert.deepEqual(await posts(p, "answer"), [], "it answered a menu nobody had read");
    assert.equal(await p.inputValue("#areply"), "why not both?");
    await p.click("#asend"); assert.deepEqual((await posts(p, "answer")).map(m => [m.text, m.chat]), [["why not both?", true]]);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("answer sheet: Retry on an answer whose agent moves on under the press doesn't say Sending for ever", async page => {
  const p = await boot(page.context().browser());
  try {
    const s = JSON.parse(JSON.stringify(SNAP)); s.pucks[1] = puck("plan-b", "Beta", "waiting");
    const menu = name => p.evaluate(name => mc.asked({name, kind: "menu", question: "Which one?", options: [{key: "1", label: "Left"}, {key: "2", label: "Right"}]}), name);
    await p.evaluate(s => { mc.update(s); openAnswer("plan-a") }, s); await menu("plan-a");
    await p.click(".sheet .aopts button:has-text('Left')"); await menu("plan-b");
    await p.evaluate(() => mc.answered({name: "plan-a", error: "host unreachable"}));
    await p.hover(".anote button:has-text('Retry')"); await p.mouse.down();
    s.pucks[0].agent.since += 60000; s.pucks[0].agent.last = "Delete it?"; s.scanned++;
    await p.evaluate(s => mc.update(s), s); await p.mouse.up(); await p.waitForTimeout(50);
    assert.equal((await posts(p, "answer")).length, 1, "the failed answer went to the new question");
    assert.equal(await p.locator(".anote").count(), 0, "it still says Sending");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Desk round: an answer refused because its agent moved on under the press isn't counted, and a typed reply is kept", async page => {
  const p = await boot(page.context().browser());
  try {
    const s = JSON.parse(JSON.stringify(SNAP)), a = s.pucks[0].agent, board = () => { s.scanned++; return p.evaluate(s => mc.update(s), s) };
    await p.evaluate(() => { mc.decisions({pings: [], approvals: []}); dqOpenRound({settled: 0}) });
    await p.evaluate(() => mc.asked({name: "plan-a", kind: "prompt", question: "Which one?", options: []}));
    await p.fill("#dq-reply", "the left one"); await p.hover("#dq-reply"); await p.mouse.down();
    a.since += 60000; a.last = "Delete it?"; await board(); await p.keyboard.press("Enter"); await p.mouse.up(); await p.waitForTimeout(50);
    assert.deepEqual(await posts(p, "answer"), [], "the reply went to the new question");
    assert.equal(await p.inputValue("#dq-reply"), "the left one", "what you typed was lost");
    await p.evaluate(() => mc.asked({name: "plan-a", kind: "menu", question: "Delete it?", options: [{key: "1", label: "Yes"}, {key: "2", label: "No"}]}));
    await p.hover("#dq button[data-i='0']"); await p.mouse.down(); a.state = "working"; await board(); await p.mouse.up(); await p.waitForTimeout(50);
    assert.deepEqual(await posts(p, "answer"), [], "an answer went to an agent back at work");
    assert.deepEqual((await posts(p, "roundDone")).map(m => m.answered), [0], "the round counted an answer that never went");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a Steward pause that changes under the press isn't confirmed unseen", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(), base = s.pucks.find(x => x.name === "base"), at = sha => { base.steward_drift = {kind: "head_changed", sha, ts: 1}; s.scanned++; return p.evaluate(s => mc.update(s), s) };
    const press = async during => { await p.hover(".rwycard .rwyopt b:text-is('Confirm and keep watching')"); await p.mouse.down(); await during(); await p.mouse.up(); await p.waitForTimeout(50) };
    await at("aaaaaaaa11"); await pickAsk(p, "Head changed"); await press(() => at("bbbbbbbb22"));
    assert.deepEqual(await posts(p, "steward"), [], "a head nobody saw was confirmed");
    assert.match(await p.textContent(".rwy"), /Head changed to bbbbbbbb/);
    await p.waitForTimeout(450); await press(() => at("bbbbbbbb22"));
    assert.deepEqual((await posts(p, "steward")).map(m => [m.op, m.name]), [["confirm", "base"]]);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: what Chief is asked keeps its \"don't act\" however long the decision", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(); s.pucks.find(x => x.name === "base").activity[0].detail = "d".repeat(5000);
    await p.evaluate(s => { mc.update(s); mc.decisions({pings: [{id: "q1", text: "Which store?\n" + "x".repeat(5000), options: ["Redis", "SQLite"], ws: ["base"], ts: 1}]}) }, s);
    await pickAsk(p, "Which store?"); await p.click(".rwycard button:has-text('Ask Chief…')"); await p.click("#rwy-calls"); await p.click(".rwycalls li button");
    const [help, change] = (await posts(p, "askChief")).map(m => m.text);
    assert.match(help, /Don't act on it\.[\s\S]*Options: Redis; SQLite\.[\s\S]*Which store\?/);
    assert.match(change, /Don't change anything yet\.[\s\S]*Chief retried the job/);
    assert.ok(help.length < 3900 && change.length < 3900);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: Esc from the queue goes back to the card's button that opened it", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    await p.evaluate(s => { mc.update(s); mc.decisions({pings: [{id: "q1", text: "Which store?", options: ["Redis", "SQLite"], ws: ["base"], ts: 1}]}) }, runwaySnap());
    await pickAsk(p, "Which store?");
    const id = await p.locator(".rwycard button:has-text('Details…')").getAttribute("id");
    await p.focus("#" + id); await p.keyboard.press("Enter");
    assert.equal(await p.locator("#dq").count(), 1);
    await p.keyboard.press("Escape");
    assert.deepEqual([await p.locator("#dq").count(), await p.evaluate(() => document.activeElement.id)], [0, id]);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a direct answer goes through the queue, once; a workspace's text is never markup", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const s = runwaySnap(); s.pucks[0].goal = "<img src=x onerror=window.bad=1>";
    await p.evaluate(s => { mc.update(s); mc.decisions({pings: [{id: "q1", text: "Which store?", options: ["Redis", "SQLite"], ws: ["ask"], ts: 1}]}) }, s);
    assert.equal(await p.evaluate(() => window.bad), undefined);
    assert.equal(await p.locator(".rwycard .rwyopt.pri").count(), 0, "nothing suggested it: no answer is pushed");
    await p.click(".rwycard button:has-text('Redis')");
    assert.deepEqual((await posts(p, "answerPing")).map(m => [m.id, m.text]), [["q1", "Redis"]]);
    assert.equal(await p.locator(".rwycard button:has-text('Redis')").count(), 0, "answered: it doesn't ask again");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: at 480px a long answer, title or name wraps inside its card and row, light and dark", async page => {
  const p = await boot(page.context().browser(), {view: "runway"});
  try {
    const long = "Keep the old store running beside the new one until every reader has moved, then delete it for good now", solid = "LongGoal".repeat(28);
    const s = runwaySnap(), base = s.pucks.find(x => x.name === "base");
    base.mr.title = solid; base.activity[0].summary = "Chief " + solid;
    await p.evaluate(([s, options]) => { mc.update(s); mc.decisions({pings: [{id: "q1", text: "Which store?", options, ws: ["base"], ts: 1}]}) }, [s, [long, solid]]);
    await pickAsk(p, "Which store?");
    const over = () => p.evaluate(() => {  // what a reader can't see: text or a button past its card, its row or the window, or cut inside its own button
      const out = [];
      for (const box of document.querySelectorAll(".rwycard, .rwycalls li, .rwyhead, .rwytrail > h2")) {
        const b = box.getBoundingClientRect(), right = Math.min(b.right, innerWidth) + .5;
        for (const e of box.querySelectorAll("button, h1, h3, p, b, .muted")) {
          const r = document.createRange(); r.selectNodeContents(e);
          const own = e.getBoundingClientRect(), t = r.getBoundingClientRect();
          if (own.right > right || t.right > right || e.matches("button") && (t.right > own.right + .5 || t.bottom > own.bottom + .5 || t.top < own.top - .5)) out.push(`${box.className || box.tagName} ${e.tagName} ${e.textContent.slice(0, 20)}`);
        }
      }
      for (const li of document.querySelectorAll(".rwycalls li")) {  // the text stops before Change…
        const r = document.createRange(); r.selectNodeContents(li.querySelector("div"));
        if (r.getBoundingClientRect().right > li.querySelector("button").getBoundingClientRect().left) out.push("runs through Change…");
      }
      return out;
    });
    await resizeTo(p, 480, 760);
    for (const colorScheme of ["light", "dark"]) {
      await p.emulateMedia({colorScheme});
      assert.equal(await p.locator(".rwycard button").filter({hasText: long}).count(), 1, "the whole answer is on it");
      assert.deepEqual(await over(), [], `the list, ${colorScheme}`);
      await p.click("li.rwytrack .rwyname:has-text('LongGoal')");
      assert.equal(await p.locator(".rwytrail").count(), 1);
      assert.deepEqual(await over(), [], `a goal, ${colorScheme}`);
      assert.ok(await p.evaluate(() => { const w = q => document.querySelector("li.rwytrack.open " + q).getBoundingClientRect(), line = w(".rwyline"), say = w(".rwysay"); return w(".rwyt0").width > line.width / 2 && say.top >= line.bottom - 1 }), `an open row's whole name has the width, its status is under the line, ${colorScheme}`);
      await p.keyboard.press("Escape");
    }
    await p.click(`.rwycard button:has-text('${long.slice(0, 30)}')`);
    assert.deepEqual((await posts(p, "answerPing")).map(m => m.text), [long]);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("Runway: a relaunch opens the goal you had open, whichever host's board comes first; what you do meanwhile wins", async page => {
  const browser = page.context().browser(), full = runwaySnap(), part = {...runwaySnap(), scanned: 2, pucks: full.pucks.filter(x => !["base", "top", "quiet"].includes(x.name))};
  full.pucks.push(...Array.from({length: 30}, (_, i) => ({...puck("s" + i, "Stacked " + i, "idle"), mr: {iid: 20 + i, state: "opened", title: "Piece " + i, source_branch: "s-" + i, target_branch: "b-one", role: "author"}})));  // one goal, stacked on Part 1
  full.pucks.push(...Array.from({length: 40}, (_, i) => ({...puck("m" + i, "More " + i, "working"), full_send: true, path: "/w/m" + i})));  // a list long enough to scroll: the board that stands in isn't
  const p = await boot(browser, {view: "runway"}), up = ".rwyname[aria-expanded=true]", h1 = w => w.evaluate(up => document.querySelector(up)?.textContent, up), open = w => w.locator(up).count();  // h1: the open row's name
  let st;
  try {
    await p.evaluate(s => mc.update(s), full);
    await p.click("li.rwytrack .rwyname:has-text('Part 1')");
    await p.evaluate(() => { document.getElementById("main").scrollTop = 300 });
    await p.waitForFunction(() => __posts.some(m => m.cmd === "saveState" && m.state.goal && m.state.scroll.main === 300));
    st = (await posts(p, "saveState")).at(-1).state;
    await p.evaluate(s => mc.update(s), part);  // its host drops out and comes back while you read it
    assert.equal(await open(p), 0);
    await p.evaluate(s => mc.update(s), {...full, scanned: 3});
    assert.equal(await h1(p), "Part 1");
    assert.equal(await p.evaluate(() => document.getElementById("main").scrollTop), 300);
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
  const relaunch = async (...boards) => {
    const w = await browser.newPage({viewport: {width: 1300, height: 900}});
    w._errs = []; w.on("pageerror", e => w._errs.push(e.message));
    await w.addInitScript(() => { window.__posts = []; window.webkit = {messageHandlers: {mc: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}} });
    await w.goto(PAGE);
    await w.evaluate(st => mc.restoreState(st), st);
    for (const b of boards) { await w.evaluate(s => mc.update(s), b); await w.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))) }
    return w;
  };
  for (const boards of [[full], [part, full], [part, {...part, scanned: 3}, {...part, scanned: 4, pucks: []}, {...part, scanned: 5}, {...part, scanned: 6}, {...part, scanned: 7}, full]]) {
    const w = await relaunch(...boards);
    try {
      assert.equal(await h1(w), "Part 1", `after ${boards.length} boards`);
      assert.equal(await w.evaluate(() => document.getElementById("main").scrollTop), 300, "where you were in it");
      assert.equal(await w.evaluate(() => dashSnapState().goal), st.goal);
      assert.deepEqual(w._errs, []);
    } finally { await w.close() }
  }
  for (const act of [w => w.click(".rwyhead h1"), w => w.keyboard.press("Escape"), w => w.click(".rwyt .rwyname:has-text('Pick a store')"), async w => { await w.mouse.move(600, 500); await w.mouse.wheel(0, 10); await w.waitForFunction(() => !dashSnapState().goal) }]) {
    const w = await relaunch(part);
    try {
      assert.equal(await open(w), 0, "the list stands in for it");
      assert.deepEqual(await w.evaluate(() => [dashSnapState().goal, dashSnapState().scroll.main, document.getElementById("main").scrollTop]), [st.goal, 300, 0], "quitting now still keeps it and where you were in it");
      await act(w);
      const was = await h1(w);
      await w.evaluate(s => mc.update(s), full);
      assert.equal(await h1(w), was, "you've moved on: nothing opens under you");
      assert.notEqual(await w.evaluate(() => dashSnapState().goal), st.goal);
      assert.deepEqual(w._errs, []);
    } finally { await w.close() }
  }
  const merged = {...full.pucks.find(x => x.name === "base"), state: "done"}; merged.mr = {...merged.mr, state: "merged"};
  const was = st; st = {...was, goal: "g:" + was.goal};  // its row in the goals' list
  const w = await relaunch({...part, pucks: [...part.pucks, merged]}, {...full, pucks: full.pucks.map(x => x.name === "base" ? merged : x)});
  st = was;
  try {
    assert.equal(await h1(w), "Part 1", "a merged part came first, its live ones after: the goal wasn't over");
  } finally { await w.close() }
  for (const [back, during, goal] of [["Escape", part, null], ["click", part, null], ["Escape", full, st.goal]]) {  // the app opened a page over the list (a banner): going back is something you did
    const b = await relaunch(part);
    try {
      await b.evaluate(s => { mc.openPage("ask"); mc.update(s) }, {...during, scanned: 8});
      back === "click" ? await b.click("#bar .btn.back") : await b.keyboard.press("Escape");
      assert.equal(await b.evaluate(() => ui.page), null);
      assert.equal(await open(b), goal ? 1 : 0, "a goal back while the page was up is there");
      await b.evaluate(s => mc.update(s), {...full, scanned: 9});
      assert.equal(await open(b), goal ? 1 : 0, "else nothing opens under you");
      assert.equal(await b.evaluate(() => dashSnapState().goal), goal);
      assert.deepEqual(b._errs, []);
    } finally { await b.close() }
  }
  const o = await relaunch(part);
  try {
    await o.evaluate(() => mc.pickProjects());  // the app's menu: the pop-up takes its own Esc, and that's still something you did
    await o.waitForSelector("#pp:not([hidden])");
    await o.keyboard.press("Escape");
    await o.waitForSelector("#pp", {state: "hidden"});
    await o.evaluate(s => mc.update(s), full);
    assert.equal(await open(o), 0, "nothing opens under you after a pop-up's Esc");
    assert.deepEqual(o._errs, []);
  } finally { await o.close() }
  const q = await relaunch();
  try {
    await q.setViewportSize({width: 1300, height: 300});
    const many = {...full, pucks: full.pucks.map(x => ({...x, full_send: false, mr: null}))};
    await q.evaluate(([a, b]) => { mc.update(a); mc.floor("greenlight"); mc.paletteAction("view", "list"); mc.update(b) }, [part, many]);  // before the frame that puts the scroll back
    await q.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
    assert.deepEqual(await q.evaluate(() => { const m = document.getElementById("main"); return [m.scrollTop, m.scrollHeight > m.clientHeight + 300] }), [0, true], "the goal's scroll isn't put on Center");
  } finally { await q.close() }
  const f = await relaunch(part);
  try {
    await f.setViewportSize({width: 1300, height: 300});
    await f.evaluate(() => { mc.floor("greenlight"); mc.paletteAction("view", "list") });  // the native floor bar: no click in the page
    await f.evaluate(s => mc.update(s), {...full, pucks: full.pucks.map(x => ({...x, full_send: false, mr: null}))});
    const top = await f.evaluate(() => { const m = document.getElementById("main"); m.scrollTop = 120; return m.scrollTop });
    assert.equal(top, 120);
    assert.deepEqual(await f.evaluate(() => [dashSnapState().goal, dashSnapState().scroll.main]), [null, 120], "Center saves its own scroll");
    await f.evaluate(() => mc.floor("runway"));
    assert.equal(await open(f), 0, "you left it: the list");
    assert.deepEqual(f._errs, []);
  } finally { await f.close() }
  const e = await relaunch(full);
  try {
    await e.evaluate(() => mc.pickProjects()); await e.waitForSelector("#pp:not([hidden])");
    await e.keyboard.press("Escape"); await e.waitForSelector("#pp", {state: "hidden"});
    assert.equal(await h1(e), "Part 1", "a pop-up takes its own Esc");
    await e.evaluate(() => { document.activeElement.blur() }); await e.keyboard.press("Escape");
    await e.evaluate(s => mc.update(s), {...full, scanned: 9});
    assert.deepEqual([await open(e), await e.evaluate(() => dashSnapState().goal)], [0, null], "the next one closes the row, for good");
    assert.deepEqual(e._errs, []);
  } finally { await e.close() }
  st = {...st, goal: "g:" + st.goal.replace(/base$/, "quiet")};  // a goal Chief hasn't got: its list unfolds for it
  for (const boards of [[full], [part, full], [part, {...part, scanned: 3, pucks: []}, {...part, scanned: 4}, {...full, scanned: 5}]]) {
    const g = await relaunch(...boards);
    try {
      assert.deepEqual([await h1(g), await g.evaluate(() => document.getElementById("main").scrollTop)], ["Quiet one", 300], `a goal, after ${boards.length} boards`);
      assert.deepEqual(g._errs, []);
    } finally { await g.close() }
  }
});
/* ---------- Full send ---------- */
const fsSnap = (over = {}) => {  // plan-a needs you, plan-b works, plan-c is Chief's
  const s = JSON.parse(JSON.stringify(SNAP));
  s.pucks.push({...puck("plan-c", "Gamma", "working"), full_send: true, full_send_since: Math.floor(Date.now() / 1000) - 7200});
  return Object.assign(s, over);
};
test("full send: count the first finish when a stale dispatch finishes twice (#651)", async page => {
  const start = Math.floor(Date.now() / 1000) - 12000, s = fsSnap(), p = s.pucks[2];
  p.agent.state = "done";
  p.full_send_since = start;
  p.activity = [
    {kind: "agent_done", ts: start + 11869, secs: 11869, summary: "Later update"},
    {kind: "agent_done", ts: start + 9110, secs: 9110, summary: "Finished"},
    {kind: "dispatch", ts: start, summary: "Dispatched agent"},
  ];
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  await page.click(".fsrow[data-fs='plan-c']");
  assert.match(await page.textContent("#fs-sum"), /^agents working 2h 32m · 1 run ·/);
  assert.deepEqual(page._errs, []);
});

test("full send: recovery status is visible in the row and log as plain text", async page => {
  const s = fsSnap(), p = s.pucks.at(-1);
  p.full_send_status = "Rebase interrupted · 2 unresolved files · <img src=x>";
  await page.evaluate(s => mc.update(s), s);
  await page.click("#fsbox");
  assert.equal(await page.textContent("#fs-plan-c .fsnow"), p.full_send_status);
  await page.setViewportSize({width: 480, height: 800});
  assert.ok(await page.isVisible("#fs-plan-c .fsnow"));
  await page.click("#fs-plan-c");
  assert.equal(await page.textContent(".fsask span"), p.full_send_status);
  assert.equal(await page.locator(".fsask img").count(), 0);
});
test("full send: the decision banner uses the same status glyph as its row", async page => {
  const s = fsSnap(), p = s.pucks.at(-1);
  p.full_send_status = "Waiting for test Mac";
  await page.evaluate(s => mc.update(s), s);
  await page.click("#fsbox");
  await page.click("#fs-plan-c");
  const glyph = () => page.getAttribute(".fsask svg", "data-icon");
  assert.equal(await glyph(), "info");
  p.state = "needs";
  p.agent.state = "waiting";
  p.full_send_status = "Decision required · Allow command? make test-py";
  await page.evaluate(s => mc.update(s), s);
  assert.equal(await glyph(), "needs-fill");
  assert.equal(await glyph(), await page.getAttribute("#fs-plan-c .fsgl svg", "data-icon"));
  assert.equal(await page.textContent(".fsask span"), p.full_send_status);
});

const fsBox = async page => {  // what the Full send box says on the Overview, from any view
  const [v, t] = await page.evaluate(() => { const v = ui.view; mc.paletteAction("view", "overview"); const b = document.getElementById("fsbox"), n = b.querySelector(".fsgc.asks"); return [v, `${b.querySelector(".fsbm").textContent}, ${n ? n.getAttribute("aria-label") : "no asks"}`] });
  await page.evaluate(v => mc.paletteAction("view", v), v);
  return t;
};
const fsDrag = async (page, from) => {  // a pointer drag from an element onto the Full send box
  const el = page.locator(from).first();
  await el.hover();  // waits until it's still and on top: a board that's still moving puts its neighbour under the pointer
  const b = await el.boundingBox();
  await page.mouse.down();
  await page.mouse.move(b.x + b.width / 2 + 30, b.y + b.height / 2 + 30, {steps: 3});
  assert.ok(await page.isVisible("#fsbox"), "Full send is a visible drop target during the drag");
  const t = await page.locator("#fsbox").boundingBox();
  await page.mouse.move(t.x + t.width / 2, t.y + t.height / 2, {steps: 6});
};
test("full send: it has no segment in the bar; its box opens it and it sticks, a segment or the floor bar leaves and comes back, and so does the palette", async page => {
  await page.evaluate(s => mc.update(s), fsSnap());
  assert.deepEqual(await page.$$eval("#bar .seg button", es => es.map(e => e.textContent)), ["Overview", "List"]);
  await page.click("#fsbox");
  assert.ok(await page.isVisible(".fshead"), "the box didn't open Full send");
  assert.equal(await page.evaluate(() => localStorage.getItem("view")), "fullsend");
  await page.evaluate(() => { mc.floor("runway"); mc.floor("greenlight") });
  assert.equal(await page.evaluate(() => ui.view), "fullsend", "back down from Runway isn't the view you left");
  await page.click("#bar .seg button[data-view=list]");
  assert.equal(await page.evaluate(() => ui.view), "list", "no way back from Full send");
  const p = await boot(page.context().browser(), {view: "fullsend"});
  try {
    assert.ok(await p.isVisible(".fsmain"), "a stored Full send view didn't come back");
    assert.equal(await p.evaluate(() => mc.paletteAction("view", "overview")), true);
    assert.equal(await p.evaluate(() => mc.paletteAction("view", "fullsend") && localStorage.getItem("view")), "fullsend");
    assert.deepEqual(p._errs, []);
  } finally { await p.close() }
});
test("full send: a workspace in it leaves the Overview, the List and the counts, and is in the Full send table", async page => {
  await page.evaluate(s => mc.update(s), fsSnap());
  assert.equal(await page.locator(".cell[data-name='plan-c']").count(), 0, "still a hex on the board");
  assert.equal(await page.locator(".acard[data-name='plan-c']").count(), 0, "still an agent card");
  assert.deepEqual(await page.$$eval(".whead .lg", es => es.map(e => e.textContent)), ["Needs you1", "Working1"], "the board's counts still have it");
  assert.match(await page.textContent(".agents .pill.blue"), /Working 1/, "the agents' count still has it");
  assert.ok(await page.isVisible("#fsbox"), "no Full send box on the Overview");
  assert.match(await page.textContent("#fsbox"), /Full send\s*1 driving/);
  await page.click("#bar .seg button:has-text('List')");
  assert.deepEqual(await page.$$eval(".lrow[data-name]", es => es.map(e => e.dataset.name).sort()), ["plan-a", "plan-b"]);
  assert.ok(await page.isVisible("#fsbox"), "no Full send box on the List");
  await page.click("#fsbox");
  assert.deepEqual(await page.$$eval(".fsrow", es => es.map(e => e.dataset.fs)), ["plan-c"]);
  assert.equal(await page.isVisible("#fsbox"), false, "the box sits over its own view");
  assert.match(await page.textContent(".fshead"), /Full send\s*1 driving\s*Opus 5\.5 · high/, "an older backend's default model label");
  await page.click(".fshead .fschip");
  assert.deepEqual(await posts(page, "fullsend"), [{cmd: "fullsend", op: "settings"}]);
  await page.evaluate(s => mc.update(s), fsSnap({full_send: {harness: "codex", model: "gpt-6", effort: "xhigh", label: "GPT-6 · xhigh"}}));
  assert.match(await page.textContent(".fshead .fschip"), /GPT-6 · xhigh/);
});
test("full send: dropping a hex on the box hands it to Chief and takes it off the board; a stack sends one per workspace", async page => {
  await fsDrag(page, ".cell[data-name='plan-b']");
  assert.equal(await page.evaluate(() => document.body.classList.contains("fshot")), true, "the box isn't lit under the pointer");
  assert.equal(await page.textContent("#fsbox"), "Drop to hand plan-b to Chief");
  assert.match(await page.textContent(".ghost .gl"), /^Release to hand .* to Chief$/);
  await page.mouse.up();
  assert.deepEqual(await posts(page, "fullsend"), [{cmd: "fullsend", op: "on", name: "plan-b"}]);
  assert.equal(await page.locator(".cell[data-name='plan-b']").count(), 0, "the hex stayed on the board");
  assert.match(await page.textContent("#fsbox"), /1 driving/);
  assert.equal(await page.evaluate(() => document.body.classList.contains("fsdrag") || document.body.classList.contains("fshot")), false);
  // Esc mid-drag hands nothing over
  await fsDrag(page, ".cell[data-name='plan-a']");
  await page.keyboard.press("Escape"); await page.mouse.up();
  assert.equal((await posts(page, "fullsend")).length, 1, "Esc still handed it over");
  // a stack of three alike: one message per member
  await page.evaluate(ps => mc.update({ts: 2, scanned: 2, pucks: ps}), ["s-1", "s-2", "s-3"].map(n => puck(n, n, "working")));
  await fsDrag(page, "#main .fan .hub");
  assert.equal(await page.textContent("#fsbox"), "Drop to hand 3 workspaces to Chief");
  await page.mouse.up();
  assert.deepEqual((await posts(page, "fullsend")).slice(1).map(m => [m.op, m.name]), [["on", "s-1"], ["on", "s-2"], ["on", "s-3"]]);
  assert.equal(await page.locator("#main .fan, #main .cell").count(), 0);
});
test("full send: a List row drops on the box too", async page => {
  await page.click("#bar .seg button:has-text('List')");
  assert.equal(await page.isVisible("#fsbox"), false, "an idle drop target covered a row");
  assert.equal(await page.locator(".fsgap").count(), 0);
  await fsDrag(page, ".lrow[data-name='plan-a']");
  await page.keyboard.press("Escape");
  await page.mouse.up();
  assert.equal(await page.isVisible("#fsbox"), false);
  assert.deepEqual(await posts(page, "fullsend"), []);
  await fsDrag(page, ".lrow[data-name='plan-a']");
  await page.mouse.up();
  assert.deepEqual(await posts(page, "fullsend"), [{cmd: "fullsend", op: "on", name: "plan-a"}]);
  assert.equal(await page.locator(".lrow[data-name='plan-a']").count(), 0);
});
test("full send: ⌘-click on a hex hands it to Chief without opening it, says so, and ⌘⌥ on a stack docks it whole (#419)", async page => {
  await page.click("#main .cell[data-name='plan-b']", {modifiers: ["Meta"]});
  assert.deepEqual(await posts(page, "fullsend"), [{cmd: "fullsend", op: "on", name: "plan-b"}]);
  assert.equal(await page.locator(".cell[data-name='plan-b']").count(), 0, "the hex stayed on the board");
  assert.equal(await page.evaluate(() => ui.page), null, "⌘-click opened the page");
  assert.deepEqual(await posts(page, "context"), [], "⌘-click docked it");
  assert.match(await page.textContent(".toast"), /Sent to Full send.*plan-b/, "no word on where it went");
  await page.click(".toast button[aria-label='Dismiss']");
  // a stack: ⌘⌥ docks it as one item, ⌘ sends every member
  await page.evaluate(ps => mc.update({ts: 2, scanned: 2, pucks: ps}), ["s-1", "s-2", "s-3"].map(n => puck(n, n, "working")));
  await page.click("#main .fan .hub", {modifiers: ["Meta", "Alt"]});
  assert.deepEqual((await posts(page, "context")).pop().items.map(i => i.mrs), [3], "the stack docked as one item");
  assert.equal(await page.evaluate(() => ui.drill || null), null, "⌘⌥-click drilled into the stack");
  await page.click("#main .fan .hub", {modifiers: ["Meta"]});
  assert.deepEqual((await posts(page, "fullsend")).slice(1).map(m => [m.op, m.name]), [["on", "s-1"], ["on", "s-2"], ["on", "s-3"]]);
  assert.match(await page.textContent(".toast"), /Sent to Full send.*3 workspaces/);
});
test("full send: at a 480px page with the parked rail out, the ⌘-click toast stays inside the window, its line whole (#419)", async page => {
  await page.evaluate(() => { window.__rz = new Promise(r => addEventListener("resize", () => setTimeout(r, 61), {once: true})) });
  await page.setViewportSize({width: 480, height: 640}); await page.evaluate(() => window.__rz);  // wait out the 60 ms resize re-render before clicking (#404)
  const name = "ws-payments-09";
  await page.evaluate(ps => mc.update({ts: 2, scanned: 2, pucks: ps}), [puck(name, "Ship it", "working"), {...puck("parked-one", "Later", "working"), hidden: true}]);
  assert.ok(await page.evaluate(() => document.body.matches(".haspark")), "the parked rail isn't out");
  await page.click(`#main [data-name='${name}'] .lmain`, {modifiers: ["Meta"]});
  const [l, r, vw, cut] = await page.evaluate(() => { const t = document.querySelector(".toast"), b = t.getBoundingClientRect(), s = t.querySelector(".tmsg>span");
    return [b.left, b.right, innerWidth, s.scrollWidth > s.clientWidth] });
  assert.ok(l >= 16 && r <= vw - 16, `the toast runs past the window: ${l}–${r} in ${vw}`);
  assert.equal(cut, false, "the toast's line is cut off: the toast was squeezed to the map's width");
});
test("full send: the toast leaves the Full send box clear, so a click right after handing one over opens it", async page => {
  await page.evaluate(() => { window.__rz = new Promise(r => addEventListener("resize", () => setTimeout(r, 61), {once: true})) });
  await page.setViewportSize({width: 787, height: 760}); await page.evaluate(() => window.__rz);
  await page.evaluate(ps => mc.update({ts: 2, scanned: 2, pucks: ps}), [puck("ws-a", "Ship it", "working"), puck("ws-b", "Later", "working")]);
  await page.click("#main .cell[data-name='ws-a']", {modifiers: ["Meta"]});
  await page.waitForSelector(".toast"); await page.waitForSelector("#fsbox:not([hidden])");
  const [t, b] = await page.evaluate(() => [".toast", "#fsbox"].map(s => { const e = document.querySelector(s); e.getAnimations().forEach(a => a.finish()); const r = e.getBoundingClientRect(); return {l: r.left, r: r.right, t: r.top, b: r.bottom} }));
  assert.ok(t.r > b.l && t.l < b.r, "the toast isn't wide enough here to reach the box: this checks nothing");
  assert.ok(t.b <= b.t, `the toast covers the Full send box: ${JSON.stringify([t, b])}`);
  const at = await page.locator("#fsbox").boundingBox();
  await page.mouse.click(at.x + at.width / 2, at.y + at.height / 2);  // a plain click there, no waiting for the toast to go
  assert.equal(await page.evaluate(() => ui.view), "fullsend");
});
test("full send: a double ⌘-click sends only the hex aimed at, not the neighbour that slides under the pointer (#419)", async page => {
  await page.evaluate(ps => mc.update({ts: 2, scanned: 2, pucks: ps}), ["ws-a", "ws-b", "ws-c", "ws-d", "ws-e", "ws-f"].map((n, i) => ({...puck(n, n, "working"), step: "s" + i})));  // a step each: no stack
  const box = await page.locator("#main .cell[data-name='ws-a']").boundingBox();
  await page.keyboard.down("Meta"); await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2, {clickCount: 2}); await page.keyboard.up("Meta");
  assert.deepEqual((await posts(page, "fullsend")).map(m => m.name), ["ws-a"]);
  assert.equal(await page.evaluate(() => ui.page), null, "the second click opened a neighbour's page");
});
test("full send: ⌘⇧-click doesn't trigger Full send, and a rapid double ⌘⌥-click still toggles the dock (#419)", async page => {
  await page.click("#main .cell[data-name='plan-b']", {modifiers: ["Meta", "Shift"]});
  assert.deepEqual(await posts(page, "fullsend"), [], "⌘⇧-click handed it to Chief");
  assert.deepEqual(await posts(page, "context"), [], "⌘⇧-click docked it");
  await page.evaluate(() => ui.page && closePage());
  const box = await page.locator("#main .cell[data-name='plan-b']").boundingBox();
  await page.keyboard.down("Meta"); await page.keyboard.down("Alt");
  await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2, {clickCount: 2});
  await page.keyboard.up("Alt"); await page.keyboard.up("Meta");
  const ctx = await posts(page, "context");
  assert.equal(ctx.length, 2, "rapid double ⌘⌥-click swallowed the second toggle");
  assert.deepEqual(ctx[0].items.map(i => i.key), ["plan-b"]);
  assert.deepEqual(ctx[1].items, [], "the second click didn't take it back out");
  assert.deepEqual(await posts(page, "fullsend"), [], "⌘⌥-click handed it to Chief");
});
test("full send: ⌘-click on a List row hands it over, but its own button keeps its click (#419)", async page => {
  await page.click("#bar .seg button:has-text('List')");
  await page.click(".lrow[data-name='plan-a'] .lbtn", {modifiers: ["Meta"]});
  assert.deepEqual(await posts(page, "fullsend"), [], "⌘-click on the row's Answer handed it to Chief");
  await page.keyboard.press("Escape");
  await page.click(".lrow[data-name='plan-b'] .lmain", {modifiers: ["Meta"]});
  assert.deepEqual(await posts(page, "fullsend"), [{cmd: "fullsend", op: "on", name: "plan-b"}]);
  assert.equal(await page.locator(".lrow[data-name='plan-b']").count(), 0);
});
test("full send: the row's return button gives it back; the app's answer keeps it on the board, and a failure puts it back", async page => {
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, fsSnap());
  assert.equal(await page.isVisible(".fsrow[data-fs='plan-c'] .fsret"), true);
  assert.equal(await page.evaluate(() => getComputedStyle(document.querySelector(".fsrow[data-fs='plan-c'] .fsret")).opacity), "0", "the row action shows at rest");
  await page.focus(".fsrow[data-fs='plan-c'] .fsret");
  assert.equal(await page.evaluate(() => getComputedStyle(document.querySelector(".fsrow[data-fs='plan-c'] .fsret")).opacity), "1", "keyboard focus doesn't show the row action");
  await page.click("button[aria-label='Return plan-c to the board']");
  assert.deepEqual(await posts(page, "fullsend"), [{cmd: "fullsend", op: "off", name: "plan-c"}]);
  assert.match(await page.textContent("#main"), /Nothing in full send/);
  await page.evaluate(() => mc.fullsend({ok: true, name: "plan-c", full_send: false, full_send_since: null, activity: [{ts: 1, kind: "full_send", summary: "Left full send"}]}));
  await page.click("#bar .seg button:has-text('Overview')");
  assert.equal(await page.locator(".cell[data-name='plan-c']").count(), 1, "not back on the board");
  assert.equal(await page.evaluate(() => puckOf("plan-c").activity.length), 1, "the reply's log wasn't kept");
  // the app refuses: back where it was, and the toast says why
  await page.evaluate(() => fullSend(["plan-a"], true));
  assert.equal(await page.locator(".cell[data-name='plan-a']").count(), 0);
  await page.evaluate(() => mc.fullsend({name: "plan-a", error: "no model configured"}));  // an error without ok: false is still one
  assert.equal(await page.locator(".cell[data-name='plan-a']").count(), 1, "a failed hand-over left the hex off the board");
  assert.match(await page.textContent(".toast"), /no model configured/);
  assert.deepEqual(await page.evaluate(() => ui.fsing), {"plan-c": false}, "the failure's flag outlived it, or the answered one's went before a snapshot agreed");
  await page.evaluate(s => { s.pucks[2].full_send = false; mc.update(s) }, fsSnap());  // plan-c out of full send in the snapshot too
  assert.deepEqual(await page.evaluate(() => ui.fsing), {});
});
// the app's merged snapshot (mergeSnapshots): greenlight's host's half first, then the Mac's, each with its own checkout of plan-c.
// other: the host of another repo's plan-c in full send; mac: extra fields for the Mac's twin
const twins = (srv, mac, other = "", macOver = {}) => {
  const s = fsSnap(), c = s.pucks.pop(), now = Math.floor(Date.now() / 1000);
  s.pucks.push({...c, _runHost: "devbox", full_send: srv, full_send_since: now - 600, mr: {iid: 441, ref: "#441", title: "Gamma"}},
    {...c, _runHost: "local", path: "/mac/w/plan-c", full_send: mac, full_send_since: now - 57600, state: "working", step: "mr_open", ...macOver});
  if (other) s.pucks.push({...c, _runHost: other, path: "/w/other/plan-c", project: "acme/other", full_send: true});  // another repo's plan-c: its own row
  s.halves = [{host: "devbox", label: "devbox", ts: 1, scanned: 1}, {host: "local", label: "This Mac", ts: 1, scanned: 1}];
  return s;
};
test("full send: a workspace on both hosts is one row; returning it gives back each host's twin, and it stays off until both agree", async page => {
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, twins(true, true));
  assert.equal(await page.locator(".fsrow[data-fs='plan-c']").count(), 1, "the workspace on both hosts has a row per host");
  await page.evaluate(s => mc.update(s), twins(true, true, "devbox"));
  assert.equal(await page.locator(".fsrow[data-fs='plan-c']").count(), 2, "another repo's same-named workspace was folded into the twin's row");
  await page.evaluate(s => mc.update(s), twins(true, true));
  assert.match(await page.textContent(".fsrow[data-fs='plan-c']"), /#441/, "the row isn't greenlight's host's twin");
  assert.match(await page.textContent(".fshead"), /1 driving/);
  assert.equal(await fsBox(page), "1 driving, no asks", "the box counts the twin twice");
  await page.click(".fsrow[data-fs='plan-c']");
  await page.click("#fs-pret");
  assert.deepEqual(await posts(page, "fullsend"), [{cmd: "fullsend", op: "off", name: "plan-c", host: "devbox"}, {cmd: "fullsend", op: "off", name: "plan-c", host: "local"}]);
  assert.equal(await page.locator(".fsrow[data-fs='plan-c']").count(), 0, "a twin's row came back after Return");
  await page.evaluate(() => mc.fullsend({ok: true, name: "plan-c", host: "local", full_send: false, full_send_since: null}));
  assert.deepEqual(await page.evaluate(() => arr(ui.raw.pucks).filter(p => p.name === "plan-c").map(p => [p._runHost, p.path, !!p.full_send])),
    [["devbox", "/w/plan-c", true], ["local", "/mac/w/plan-c", false]], "the Mac's answer landed on another twin");
  await page.evaluate(s => mc.update(s), twins(false, true));  // the server's twin left; the Mac's hasn't yet: still held off
  assert.equal(await page.locator(".fsrow[data-fs='plan-c']").count(), 0, "the Mac's twin brought the row back before its snapshot agreed");
  assert.deepEqual(await page.evaluate(() => ui.fsing), {"plan-c": false});
  await page.evaluate(s => mc.update(s), twins(false, false));
  assert.deepEqual(await page.evaluate(() => ui.fsing), {}, "the flag outlived both twins agreeing");
  // another repo's plan-c in full send on the Mac isn't the row's twin: Return never reaches it, and it doesn't hold the flag
  await page.evaluate(s => mc.update(s), twins(true, false, "local"));
  await page.click(".fsrow[data-fs='plan-c'] >> nth=0");
  await page.click("#fs-pret");
  assert.deepEqual((await posts(page, "fullsend")).slice(2), [{cmd: "fullsend", op: "off", name: "plan-c", host: "devbox"}], "Return reached another repo's workspace");
  assert.equal(await page.locator(".fsrow[data-fs='plan-c']").count(), 1, "the hold hid another repo's same-named row too");
  await page.evaluate(s => mc.update(s), twins(false, false, "local"));
  assert.deepEqual(await page.evaluate(() => ui.fsing), {}, "another repo's same-named workspace held the flag");
  assert.deepEqual(page._errs, []);
});
test("full send: two repos' workspaces of one name are two rows: each has its own log, Return, Answer and focus", async page => {
  const same = asks => { const s = fsSnap(), c = s.pucks.pop();
    s.pucks.push({...c, _runHost: "devbox", project: "acme/api", path: "/w/api/plan-c"},
      {...c, _runHost: "local", project: "acme/web", path: "/w/web/plan-c", ...(asks && {state: "needs", agent: {...c.agent, state: "waiting", last: "Drop the table?"}})});
    return s };
  const row = repo => page.locator(".fsrow", {hasText: repo}), lit = () => page.locator(".fsrow.sel").evaluateAll(rs => rs.map(r => r._p.project));
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, same(false));
  for (const repo of ["api", "web"]) {
    await row(repo).click();
    assert.deepEqual(await lit(), ["acme/" + repo], "a click lit another repo's row");
    assert.match(await page.innerText(".fslog"), new RegExp(`\\b${repo}\\b`), "the log is another repo's");
  }
  assert.equal(await page.evaluate(() => new Set([...document.querySelectorAll(".fsrow, .fsrow [id]")].map(e => e.id)).size === document.querySelectorAll(".fsrow, .fsrow [id]").length), true, "two rows share an id");
  await row("web").focus();
  await page.evaluate(s => mc.update({...s, ts: 2, scanned: 2}), same(true));  // it moves to Needs you, redrawn
  assert.equal(await page.evaluate(() => document.activeElement.closest(".fsrow")?._p.project), "acme/web", "a refresh moved the keys to the other repo's row");
  assert.deepEqual(await lit(), ["acme/web"], "a refresh lost the open row");
  assert.equal(await page.locator(".fslog textarea").count(), 0, "the log offers a reply box, which goes by name alone");
  await row("web").locator("[id^=fsans-]").click();
  assert.deepEqual((await posts(page, "basement")).map(m => m.path), ["/w/web/plan-c"], "Answer opened another repo's workspace");
  await page.click("#fs-pret");
  assert.deepEqual(await posts(page, "fullsend"), [{cmd: "fullsend", op: "off", name: "plan-c", host: "local"}], "Return gave back another repo's workspace");
  assert.deepEqual(await page.locator(".fsrow").evaluateAll(rs => rs.map(r => r._p.project)), ["acme/api"]);
  await page.evaluate(s => { s.pucks.pop(); mc.update({...s, ts: 3, scanned: 3}) }, same(false));  // the name is one repo's again
  await row("api").click();
  assert.equal(await page.evaluate(() => ui.fsSel), "plan-c");
  assert.deepEqual(page._errs, []);
});
test("full send twins: a board redraw whose only twin moved hosts redraws its hex, so a ⌘-click names the new host", async page => {
  // the board reuses a hex whose content didn't change (cellSig, keyed by name); twins share a name, so the host must be in it
  const one = hide => { const s = twins(false, false); s.pucks.find(p => p._runHost === "devbox").mr = s.pucks.find(p => p._runHost === "local").mr;
    for (const p of s.pucks.filter(p => p.name === "plan-c")) Object.assign(p, {state: "working", step: "mr_open", path: "/w/plan-c", hidden: p._runHost === hide});
    return s };
  await page.evaluate(s => mc.update(s), one("local"));
  assert.equal(await page.locator(".cell[data-name='plan-c'][data-host='devbox']").count(), 1);
  await page.evaluate(s => mc.update(s), one("devbox"));
  assert.equal(await page.locator(".cell[data-name='plan-c'][data-host='local']").count(), 1, "the reused hex kept the other twin's host");
  await page.click(".cell[data-name='plan-c']", {modifiers: ["Meta"]});
  assert.deepEqual((await posts(page, "fullsend")).map(m => m.host), ["local"], "the ⌘-click handed over the twin that left the board");
});
test("full send twins: a hand-over goes to the copy working on the PR, never a parked twin, once per workspace; the row is a twin in full send, the working one first", async page => {
  const parkedMac = {hidden: true, step: "parked", state: "working"}, rows = () => page.locator(".fsrow[data-fs='plan-c']").count();
  // the bug: the Mac's copy parked, the server's working. A hand-over by name went to the Mac's (the app's name index is last-wins)
  await page.evaluate(s => mc.update(s), twins(false, false, "", parkedMac));
  await page.click(".cell[data-name='plan-c']", {modifiers: ["Meta"]});
  assert.deepEqual(await posts(page, "fullsend"), [{cmd: "fullsend", op: "on", name: "plan-c", host: "devbox"}], "the ⌘-click didn't name the working twin's host");
  assert.equal(await page.locator(".cell[data-name='plan-c']").count(), 0, "the working twin stayed on the board after its hand-over");
  // held on that host only: the parked Mac twin's own state stands, and a snapshot agreeing settles the hold
  assert.deepEqual(await page.evaluate(() => ui.fsTwinOf["plan-c"].at), {devbox: true});
  await page.evaluate(s => mc.update(s), twins(true, false, "", parkedMac));
  assert.deepEqual(await page.evaluate(() => ui.fsing), {}, "the hold outlived the server's snapshot agreeing");
  // the clicked twin, or its working twin when the clicked one is parked. No row (a name from elsewhere): by name, as before
  const by = async (srvOver, macOver, row) => {
    await page.evaluate(([s, row]) => { ui.fsing = {}; ui.fsTwinOf = {}; window.__posts = []; mc.update(s);
      fullSend(["plan-c"], true, row ? ui.snap.pucks.filter(p => p.name === "plan-c" && p._runHost === row) : []) }, [(() => {
      const s = twins(false, false, "", macOver); Object.assign(s.pucks.find(p => p._runHost === "devbox"), srvOver); return s })(), row]);
    return (await posts(page, "fullsend")).map(m => m.host);
  };
  assert.deepEqual(await by({hidden: true}, {}, "devbox"), ["local"], "a click on the parked server twin handed over the parked copy");
  assert.deepEqual(await by({}, parkedMac, "local"), ["devbox"], "a click on the parked Mac twin handed over the parked copy");
  assert.deepEqual(await by({}, {}, "local"), ["local"], "a click on a working twin went to another working twin");
  assert.deepEqual(await by({hidden: true}, parkedMac, "local"), ["local"], "both parked: the clicked one isn't the one handed over");
  assert.deepEqual(await by({}, {}, null), [undefined], "a hand-over with no row named a host");
  // both twins working, each its own hex (one name, one ui.dk slot): a ⌘-click hands over the hex clicked, not whichever rendered last
  await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; window.__posts = []; mc.update(s); render() }, twins(false, false));  // render: the snapshot is the last one's
  assert.equal(await page.locator(".cell[data-name='plan-c']").count(), 2);
  await page.click(".cell[data-name='plan-c'][data-host='devbox']", {modifiers: ["Meta"]});
  assert.deepEqual((await posts(page, "fullsend")).map(m => m.host), ["devbox"], "the ⌘-click on the server's hex went to the Mac's twin");
  assert.equal(await page.locator(".cell[data-name='plan-c'][data-host='devbox']").count(), 0, "the clicked hex stayed on the board");
  assert.equal(await page.locator(".cell[data-name='plan-c'][data-host='local']").count(), 0, "handed over, and its other copy is still on the board");
  // parked hexes shown, the working twin already in full send: the parked Mac copy isn't on the board, and a hand-over of it (it was
  // on screen a moment ago) sends nothing
  await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; window.__posts = []; ui.showParked = true; mc.update(s) }, twins(true, false, "", parkedMac));
  assert.equal(await page.locator(".cell[data-name='plan-c']").count(), 0, "the parked copy of a workspace in full send is on the board");
  await page.evaluate(() => fsSent(ui.snap.pucks.find(p => p.name === "plan-c" && p._runHost === "local")));
  assert.deepEqual(await posts(page, "fullsend"), [], "a hand-over went to a twin already in full send");
  assert.match(await page.textContent(".toast"), /Already in Full send/, "no word that it was already Chief's");
  await page.evaluate(() => { ui.showParked = false; render() });
  // a page opened on a parked twin (puckOf finds the server's first): its toggle hands over the Mac's working copy, then reads on and returns it
  await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; window.__posts = []; mc.update(s); openPage("plan-c") }, twins(false, false, "", {}));
  await page.evaluate(() => { const p = ui.snap.pucks.find(x => x._runHost === "devbox"); p.hidden = true; render() });
  await page.click("#wp-fullsend");
  assert.equal(await page.getAttribute("#wp-fullsend", "aria-pressed"), "true", "the page's toggle didn't flip after its hand-over");
  await page.click("#wp-fullsend");
  assert.deepEqual((await posts(page, "fullsend")).map(m => [m.op, m.host]), [["on", "local"], ["off", "local"]], "a second click sent the hand-over again");
  await page.evaluate(() => closePage());
  // real twins share an MR: one stack. A ⌘-click on it, or a drop of it on the Full send box, hands each working copy over once
  // (both twins working: both hosts; one parked, shown: only the working one's), and the word is of one workspace
  let scans = 3;  // each pass a new scan: mc.update skips a snapshot the same as the last
  const parkedFirst = {...parkedMac, state: "needs"};  // the stack sorts the more urgent first: the parked twin before its working one
  for (const [how, mac, want] of [["click", {}, ["devbox", "local"]], ["drop", {}, ["devbox", "local"]], ["click", parkedMac, ["devbox"]], ["drop", parkedMac, ["devbox"]],
    ["click", parkedFirst, ["devbox"]], ["drop", parkedFirst, ["devbox"]]]) {
    await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; ui.toast.done = null; window.__posts = []; ui.showParked = true; mc.update(s); render() }, {...twins(false, false, "", {mr: {iid: 441, ref: "#441", title: "Gamma"}, ...mac}), scanned: ++scans});
    assert.deepEqual(await page.evaluate(() => dkAt(document.querySelector("#main .fan .hub")).members.map(p => p._runHost)), mac.state === "needs" ? ["local", "devbox"] : ["devbox", "local"], "the stack's order isn't the case's");
    await page.mouse.move(0, 0);  // off the last pass's hex: its hover card can cover the stack
    await page.hover("#main .fan .hub"); await page.waitForSelector("#main .fan.open");  // it opens under the pointer and its hub moves: only then press
    if (how === "click") await page.click("#main .fan .hub", {modifiers: ["Meta"]}); else { await fsDrag(page, "#main .fan .hub"); await page.mouse.up() }
    const went = (await posts(page, "fullsend")).map(m => m.host).sort();
    assert.deepEqual(went, want, `a ${how} on the twins' stack (${mac.hidden ? `one parked, ${mac.state}` : "both working"}) went to ${JSON.stringify(went)}, not ${JSON.stringify(want)}`);
    assert.equal(await page.locator(".cell[data-name='plan-c'],.fp[data-name='plan-c']").count(), 0, `a ${how} on the twins' stack left a copy on the board`);
    assert.match(await page.textContent(".toast"), /Sent to Full send.*plan-c: Chief/, `the ${how}'s word counts the twins as two workspaces`);
  }
  await page.evaluate(() => { ui.showParked = false; render() });
  // the page of the working twin, its parked Mac twin in full send: the workspace is Chief's, so the toggle reads on and returns that twin
  await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; window.__posts = []; mc.update(s); openPage("plan-c") }, twins(false, true, "", parkedMac));
  assert.equal(await page.getAttribute("#wp-fullsend", "aria-pressed"), "true", "the working copy's page doesn't say its workspace is in full send");
  await page.click("#wp-fullsend");
  assert.deepEqual((await posts(page, "fullsend")).map(m => [m.op, m.host]), [["off", "local"]], "the working copy's page didn't return the twin in full send");
  await page.evaluate(() => closePage());
  // the state from before the fix: the parked Mac twin in full send, the server's working outside it. The row is the twin in full send
  // (its own log, its own age) and no copy is on the board
  await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; window.__posts = []; mc.update(s); mc.paletteAction("view", "fullsend") }, twins(false, true, "", parkedMac));
  assert.equal(await rows(), 1);
  assert.doesNotMatch(await page.textContent(".fsrow[data-fs='plan-c']"), /#441/, "the row is the copy outside full send");
  assert.deepEqual(await page.evaluate(() => shown().filter(p => p.name === "plan-c").map(p => p._runHost)), [], "in full send and on the board at once");
  await page.click(".fsrow[data-fs='plan-c']");
  await page.click("#fs-pret");
  assert.deepEqual(await posts(page, "fullsend"), [{cmd: "fullsend", op: "off", name: "plan-c", host: "local"}], "Return missed the twin actually in full send");
  // the server's copy outside full send asks you, the Mac's in it: one question, counted once
  let scan = 10;
  const count = async (mac) => { await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; mc.update(s) }, (() => {
    const s = twins(false, mac); s.scanned = ++scan; s.pucks.find(p => p._runHost === "devbox").state = "needs"; return s })()); return page.textContent("#bar .title .count") };
  const alone = await count(false);
  assert.equal(await count(true), alone, "the board's question was counted again from the Full send row");
  await page.evaluate(s => mc.update(s), twins(false, false));
  assert.equal(Number(alone), Number(await page.textContent("#bar .title .count")) + 1, "the question on the board isn't counted at all");
  // both twins in full send, the server's parked: the Mac's working copy is the row
  await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; const p = s.pucks.find(x => x._runHost === "devbox"); p.hidden = true; p.step = "parked"; mc.update(s) }, twins(true, true));
  assert.doesNotMatch(await page.textContent(".fsrow[data-fs='plan-c']"), /#441/, "the parked server twin is the row over the Mac's working one");
  // no twin in full send: no row, whatever is parked
  await page.evaluate(s => mc.update(s), twins(false, false, "", parkedMac));
  assert.equal(await rows(), 0, "a row with no twin in full send");
  assert.deepEqual(page._errs, []);
});
test("full send twins: one host's failed Return brings its twin back, another window holds only the twin that answered, a needs-you twin is the row, and Return on another repo's row reaches that repo", async page => {
  const rows = () => page.locator(".fsrow[data-fs='plan-c']").count();
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, twins(true, true));
  await page.click(".fsrow[data-fs='plan-c']");
  await page.click("#fs-pret");
  assert.equal(await rows(), 0);
  // the Mac's off fails (its answer comes first: it runs here), then the server's lands: the Mac's twin is still Chief's
  await page.evaluate(() => mc.fullsend({ok: false, name: "plan-c", host: "local", error: "ssh: timeout"}));
  assert.equal(await rows(), 1, "the twin whose Return failed stayed hidden");
  await page.evaluate(() => mc.fullsend({ok: true, name: "plan-c", host: "devbox", full_send: false, full_send_since: null}));
  assert.equal(await rows(), 1, "the server's answer hid the Mac's twin again");
  await page.evaluate(s => mc.update(s), twins(false, true));
  assert.deepEqual(await page.evaluate(() => ui.fsing), {}, "the flag never settles while the failed host's twin stays in full send");
  assert.equal(await rows(), 1, "the Mac's twin, still in full send, left Full send");
  // the other order: the server's off lands, then the Mac's fails, then a snapshot from before both: the server's twin stays held
  await page.evaluate(s => mc.update(s), twins(true, true));
  await page.click(".fsrow[data-fs='plan-c']");
  await page.click("#fs-pret");
  await page.evaluate(() => { mc.fullsend({ok: true, name: "plan-c", host: "devbox", full_send: false, full_send_since: null}); mc.fullsend({ok: false, name: "plan-c", host: "local", error: "ssh: timeout"}) });
  await page.evaluate(s => { s.scanned = 2; mc.update(s) }, twins(true, true));  // stale, but not the last one again (that one isn't redrawn)
  assert.deepEqual(await page.evaluate(() => ui.fsing), {"plan-c": false}, "the Mac's failure dropped the server twin's hold");
  assert.equal(await rows(), 1);
  assert.doesNotMatch(await page.textContent(".fsrow[data-fs='plan-c']"), /#441/, "a stale snapshot brought back the server's twin, which already went back");
  await page.evaluate(s => mc.update(s), twins(false, true));
  assert.deepEqual(await page.evaluate(() => ui.fsing), {});
  // Return, then straight back to Full send from the board before the server answers: the Mac goes on, the server off
  await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; mc.update(s) }, twins(true, false));
  await page.click(".fsrow[data-fs='plan-c']");
  await page.click("#fs-pret");
  await page.evaluate(() => { fullSend(["plan-c"], true); mc.fullsend({ok: true, name: "plan-c", host: "local", full_send: true, full_send_since: 1}); mc.fullsend({ok: true, name: "plan-c", host: "devbox", full_send: false, full_send_since: null}) });
  await page.evaluate(s => mc.update(s), twins(false, true));
  assert.equal(await rows(), 1, "the Mac's twin went on but its row stays hidden: the server's off took its host into its hold");
  assert.deepEqual(await page.evaluate(() => ui.fsing), {});
  // the same race, then a snapshot from before both answers: each host's twin is held at its own answer
  await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; mc.update(s) }, twins(true, false));
  await page.click(".fsrow[data-fs='plan-c']");
  await page.click("#fs-pret");
  await page.evaluate(() => { fullSend(["plan-c"], true); mc.fullsend({ok: true, name: "plan-c", host: "local", full_send: true, full_send_since: 1}); mc.fullsend({ok: true, name: "plan-c", host: "devbox", full_send: false, full_send_since: null}) });
  await page.evaluate(s => { s.scanned = 2; mc.update(s) }, twins(true, false));
  assert.equal(await rows(), 1, "a snapshot from before the Mac's on hid its twin");
  assert.doesNotMatch(await page.textContent(".fsrow[data-fs='plan-c']"), /#441/, "a snapshot from before the server's off brought its twin back");
  await page.evaluate(s => mc.update(s), twins(false, true));
  assert.deepEqual(await page.evaluate(() => ui.fsing), {});
  // Return, then on before the answers; the Return's server off lands after the on's answer: the Mac's off, the server's on, the server's late off, then a snapshot from before them all
  await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; mc.update(s) }, twins(true, true));
  await page.click(".fsrow[data-fs='plan-c']");
  await page.click("#fs-pret");
  await page.evaluate(() => { fullSend(["plan-c"], true); for (const [host, on] of [["local", false], ["devbox", true], ["devbox", false]]) mc.fullsend({ok: true, name: "plan-c", host, full_send: on, full_send_since: on ? 1 : null}) });
  await page.evaluate(s => { s.scanned = 2; mc.update(s) }, twins(true, true));
  assert.equal(await rows(), 0, "the server's answers dropped the Mac's off from the hold, and a stale snapshot brought its twin back");
  await page.evaluate(s => mc.update(s), twins(false, false));
  assert.deepEqual(await page.evaluate(() => ui.fsing), {});
  // the same, but the on fails on the server, a host with no hold yet: the Mac's off stands
  const raceFail = async (answers, why) => {
    await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; mc.update(s) }, twins(true, true));
    await page.click(".fsrow[data-fs='plan-c']");
    await page.click("#fs-pret");
    await page.evaluate(as => { fullSend(["plan-c"], true); for (const a of as) mc.fullsend({name: "plan-c", ...a}) }, answers);
    await page.evaluate(s => { s.scanned = 2; mc.update(s) }, twins(true, true));
    assert.equal(await rows(), 0, why);
    await page.evaluate(s => mc.update(s), twins(false, false));
    assert.deepEqual(await page.evaluate(() => ui.fsing), {});
  };
  const off = host => ({ok: true, host, full_send: false, full_send_since: null}), onFailed = host => ({ok: false, op: "on", host, error: "ssh: timeout"});
  await raceFail([off("local"), onFailed("devbox"), off("devbox")], "the server's failed on dropped the Mac's off from the hold");
  // and after both offs landed: the server already answered off, so its failed on leaves that hold be
  await raceFail([off("devbox"), off("local"), onFailed("devbox")], "the server's failed on dropped its own earlier off");
  // the Mac's off fails, and Return again before the server's off answers: the server's hold stays
  await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; mc.update(s) }, twins(true, true));
  await page.click(".fsrow[data-fs='plan-c']");
  await page.click("#fs-pret");
  await page.evaluate(() => mc.fullsend({ok: false, op: "off", name: "plan-c", host: "local", error: "ssh: timeout"}));
  const again = (await posts(page, "fullsend")).length;
  await page.click(".fsrow[data-fs='plan-c']");
  await page.click("#fs-pret");
  assert.deepEqual((await posts(page, "fullsend")).slice(again).map(m => m.host), ["local"]);
  await page.evaluate(a => mc.fullsend({name: "plan-c", ...a}), off("local"));
  await page.evaluate(s => { s.scanned = 2; mc.update(s) }, twins(true, true));
  assert.equal(await rows(), 0, "the second Return dropped the server's off, still out, from the hold");
  await page.evaluate(s => mc.update(s), twins(false, false));
  assert.deepEqual(await page.evaluate(() => ui.fsing), {});
  // a twin held on (its on answered) but not yet in a snapshot: Return reaches its host too
  await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; mc.update(s); fullSend(["plan-c"], true, ui.snap.pucks.filter(p => p.name === "plan-c" && p._runHost === "local")); mc.fullsend({ok: true, name: "plan-c", host: "local", full_send: true, full_send_since: 1}) }, twins(true, false));
  await page.evaluate(s => { s.scanned = 2; mc.update(s) }, twins(true, false));
  const atHeld = (await posts(page, "fullsend")).length;
  await page.click(".fsrow[data-fs='plan-c']");
  await page.click("#fs-pret");
  assert.deepEqual((await posts(page, "fullsend")).slice(atHeld).map(m => m.host), ["devbox", "local"], "Return skipped the Mac's twin, held on but not in a snapshot yet");
  await page.evaluate(s => mc.update(s), twins(false, false));
  // a host called like an Object key ("constructor"): its twin, not held, reads its own state, and the hold settles
  const ctor = (srv, mac) => { const s = twins(srv, mac); for (const p of s.pucks) if (p._runHost === "devbox") p._runHost = "constructor"; return s };
  await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; mc.update(s) }, ctor(false, true));
  await page.click(".fsrow[data-fs='plan-c']");
  await page.click("#fs-pret");
  await page.evaluate(() => mc.fullsend({ok: true, name: "plan-c", host: "local", full_send: false, full_send_since: null}));
  await page.evaluate(s => mc.update(s), ctor(false, false));
  assert.equal(await rows(), 0, "a host called constructor read as in full send");
  assert.deepEqual(await page.evaluate(() => ui.fsing), {}, "a host called constructor kept the hold from settling");
  // another window: no Return of its own, only the app's broadcast of the server's answer
  await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; mc.update(s); mc.fullsend({ok: true, name: "plan-c", host: "devbox", full_send: false, full_send_since: null}) }, twins(true, true));
  assert.equal(await rows(), 1, "the server's answer hid the Mac's twin in a window that never asked");
  await page.evaluate(s => mc.update(s), twins(false, true));
  assert.deepEqual(await page.evaluate(() => ui.fsing), {}, "the broadcast's flag never settles while the Mac's twin stays in full send");
  // both answers broadcast, then a snapshot from before them: the row stays gone until both hosts' snapshots agree
  await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; mc.update(s); for (const host of ["devbox", "local"]) mc.fullsend({ok: true, name: "plan-c", host, full_send: false, full_send_since: null}) }, twins(true, true));
  await page.evaluate(s => { s.scanned = 2; mc.update(s) }, twins(true, true));  // stale, but not the last one again (that one isn't redrawn)
  assert.equal(await rows(), 0, "a snapshot from before the Mac's answer brought its twin back");
  await page.evaluate(s => mc.update(s), twins(false, false));
  assert.deepEqual(await page.evaluate(() => ui.fsing), {});
  // the Mac's twin asks you, the server's works: the one row is the Mac's, and it counts
  await page.evaluate(s => mc.update(s), twins(true, true, "", {state: "needs"}));
  assert.equal(await rows(), 1);
  assert.equal(await page.locator(".fsrow.asks[data-fs='plan-c']").count(), 1, "the row lost the Mac twin's needs-you");
  assert.equal(await fsBox(page), "1 driving, 1 needs you", "the box lost the Mac twin's needs-you");
  // another repo's plan-c, second in the snapshot: its own Return reaches its own host, and the first row stays
  const before = (await posts(page, "fullsend")).length;
  await page.evaluate(s => mc.update(s), twins(true, false, "local"));
  assert.equal(await rows(), 2);
  await page.locator(".fsrow[data-fs='plan-c']").filter({hasNotText: "#441"}).locator(".fsret").click();  // acme/other's row
  assert.deepEqual((await posts(page, "fullsend")).slice(before), [{cmd: "fullsend", op: "off", name: "plan-c", host: "local"}], "the second row's Return went to the first row's workspace");

  assert.equal(await rows(), 1, "Return on one repo's row hid the other's");
  assert.match(await page.textContent(".fsrow[data-fs='plan-c']"), /#441/, "the row left is the wrong repo's");
  // the workspace page's toggle returns the page's own workspace, even when the view lists only the other repo's plan-c
  await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; ui.paths = ["/w/other/plan-c"]; mc.update(s); openPage("plan-c") }, twins(true, false, "local"));
  const atPage = (await posts(page, "fullsend")).length;
  await page.click("#wp-fullsend");
  assert.deepEqual((await posts(page, "fullsend")).slice(atPage), [{cmd: "fullsend", op: "off", name: "plan-c", host: "devbox"}], "the page's toggle returned another repo's same-named workspace");
  await page.evaluate(() => { ui.paths = null; closePage() });
  // another repo's plan-c on the same host as the row's twin: Return holds only the twin
  await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; mc.update(s) }, twins(true, true, "devbox"));
  await page.locator(".fsrow[data-fs='plan-c']").filter({hasText: "#441"}).locator(".fsret").click();
  assert.equal(await rows(), 1, "Return hid another repo's same-named workspace on the same host");
  assert.deepEqual(page._errs, []);
});
test("the log says a step change in plain words, not codes: in full send, and on a workspace card's Log tab", async page => {
  const now = Math.floor(Date.now() / 1000), s = fsSnap(), codes = /pre_merge|mr_open|ci_green|reviewed\/|no_conflicts|\/agent|\/ci|\d\.\d/;
  const move = (ago, summary) => ({ts: now - ago, kind: "stage", ok: true, summary, step: /(\w+)\/\w+$/.exec(summary)?.[1]});
  s.pucks[2].activity = [
    move(30, "2.0 ci_green/ci → 3.0 pre_merge/agent"), move(40, "2.0 ci_green/working → 2.0 ci_green/agent"), move(50, "2.0 ci_green/agent → 2.0 ci_green/working"),
    move(60, "2.0 ci_green/ci → 2.0 ci_green/dependency"), move(120, "2.0 ci_green/ci → 2.0 ci_green/ci"), move(180, "1.0 reviewed/agent → 2.0 ci_green/ci"),
    move(240, "?/? → 1.0 reviewed/agent"), move(300, "(new) → 1.0 mr_open/working"), move(360, "Opened !77"),
    {ts: now - 420, kind: "rereview", step: "ci_green", summary: "Re-reviewed diff at aaaa1111", ok: true}];
  const say = ["CI pending → Pre merge", "Still at CI pending, waiting for an agent", "Still at CI pending, now with an agent", "Still at CI pending, now with another MR", "Still at CI pending", "Reviewed → CI pending", "Started at Reviewed", "Started at Open MR", "Opened !77", "Re-reviewed diff at aaaa1111"];
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  await page.click(".fsrow[data-fs='plan-c']");
  assert.deepEqual(await page.$$eval(".fslog .fse .fss", es => es.map(e => e.textContent)), say);
  assert.doesNotMatch(await page.textContent(".fslog .fsfeed"), codes);

  s.pucks[2].full_send = false;  // back in Center, where its hexagon has the card
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "overview") }, s);
  await page.hover(".cell[data-name='plan-c']");
  await page.click("#hcard [role='tab']:has-text('Log')");
  assert.deepEqual(await page.$$eval("#hcard .hclog li > div > div:first-child", es => es.map(e => e.textContent)), say, "the card's log says the same");
  assert.doesNotMatch(await page.textContent("#hcard .hclog"), codes);
});

test("full send: a selected row shows its log, with times, models and how sure Chief was; the filters narrow it", async page => {
  const now = Math.floor(Date.now() / 1000);
  const s = fsSnap();
  Object.assign(s.pucks[2], {steps: ["mr_open", "ci_green", "verified", "merge"], step_index: 1, step: "ci_green", mr: {iid: 77, ref: "!77", title: "Gamma"},
    agent: {...s.pucks[2].agent, state: "working", type: "claude"},
    activity: [
      {ts: now - 3600, kind: "dispatch", step: "ci_green", summary: "Sent an agent to fix CI", agent: "claude", model: "claude-opus-5-5"},
      {ts: now - 600, kind: "agent_done", step: "ci_green", summary: "Agent finished", agent: "claude", model: "claude-opus-5-5", secs: 4320, ok: true},
      {ts: now - 300, kind: "decided", summary: "Kept the retry limit at 3", prob: 0.91},
      {ts: now - 120, kind: "verify", summary: "Verify failed", ok: false, secs: 240},
      {ts: now - 60, kind: "attempt", summary: "<img src=x onerror=alert(1)> retrying"}]});
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  assert.deepEqual(await page.$$eval(".fsrow[data-fs='plan-c'] .fsseg span", es => es.map(e => e.className)), ["d", "c s-working", "", ""], "the lifecycle bar");
  assert.equal(await page.textContent(".fsrow[data-fs='plan-c'] .fslc small"), "CI pending · 2 of 4");
  assert.equal(await page.getAttribute(".fsrow[data-fs='plan-c'] .fsgl", "aria-label"), "Working", "the state's glyph has no name");
  assert.equal(await page.textContent(".fsrow[data-fs='plan-c'] .fsnow"), "<img src=x onerror=alert(1)> retrying", "the row doesn't say Chief's latest move");
  assert.match(await page.textContent(".fsrow[data-fs='plan-c'] .fsws"), /plan-c\s*!77 · widgets/);
  assert.equal(await page.textContent(".fslog h3"), "Chief's moves", "nothing selected: the fleet lanes");
  assert.deepEqual(await page.$$eval(".fsfl[data-fs]", es => es.map(e => e.dataset.fs)), ["plan-c"], "a lane per workspace in full send");
  await page.click(".fsrow[data-fs='plan-c']");
  assert.equal(await page.textContent(".fslog h3"), "plan-c");
  assert.match(await page.textContent(".fsph .muted"), /!77 · widgets · in full send for 2h/);
  assert.equal(await page.textContent("#fs-sum"), "agents working 1h 12m · 1 run · 0 off", "the whole run's facts");
  assert.equal(await page.textContent("#fs-wsum"), "5 moves · 1 agent run · 1 Chief's call", "the window's facts");
  assert.equal(await page.locator(".fsl[data-lane=agents] .fsbar").count(), 1, "the agent's run isn't a bar");
  assert.equal(await page.textContent(".fsnoff"), "Nothing off in this window");
  const rows = await page.$$eval(".fslog .fse", es => es.map(e => [e.dataset.kind, e.querySelector(".fss").textContent, e.querySelector(".fsm")?.textContent || "", e.querySelector(".fsdur")?.textContent || ""]));
  assert.deepEqual(rows.map(r => r[0]), ["attempt", "verify", "decided", "agent_done", "dispatch"], "not newest first");
  assert.equal(rows[1][3], "took 4m"); assert.equal(rows[3][3], "took 1h 12m");
  assert.equal(rows[2][2], "91% sure");
  assert.equal(rows[3][2], "Claude Code · Opus 5.5 · CI pending · took 1h 12m", "the log shows the model's name, not its raw id");
  assert.deepEqual(await page.evaluate(() => ["claude-opus-5-5", "gpt-6-astra", "gpt-6.2-sol", "codex:gpt-6", "gemini-4-neon-medium",
      "agy:claude-opus-5-5-low", "codex"].map(modelLabel)),
    ["Opus 5.5", "GPT 6 Astra", "GPT 6.2 Sol", "GPT 6", "Gemini 4 Neon Medium", "Opus 5.5 Low", "Codex"]);
  assert.equal(rows[0][1], "<img src=x onerror=alert(1)> retrying", "the summary went in as markup");
  assert.equal(await page.locator(".fslog img").count(), 0);
  assert.equal(await page.locator(".fse.err").count(), 1, "a failure isn't marked");
  await page.click(".fsfilt button:has-text(\"Chief's calls\")");
  assert.deepEqual(await page.$$eval(".fslog .fse", es => es.map(e => e.dataset.kind)), ["decided"]);
  await page.click(".fsfilt button:has-text('Agents')");
  assert.deepEqual(await page.$$eval(".fslog .fse", es => es.map(e => e.dataset.kind)), ["attempt", "agent_done", "dispatch"]);
  await page.click(".fsfilt button:has-text('CI and review')");
  assert.deepEqual(await page.$$eval(".fslog .fse", es => es.map(e => e.dataset.kind)), ["verify"]);
  await page.click(".fsfilt button:has-text('All')");
  assert.equal(await page.locator(".fslog .fse").count(), 5);
  await page.setViewportSize({width: 1300, height: 420}); await page.waitForTimeout(120);  // a short window: the log scrolls
  await page.evaluate(() => { document.querySelector(".fspb").scrollTop = 40 });
  const kept = await page.evaluate(s => { mc.update({...s, ts: 9}); return document.querySelector(".fspb").scrollTop }, {...s, pucks: s.pucks.map(p => ({...p, sig: p.sig + "x"}))});
  assert.ok(kept > 0, "a refresh scrolled the log back to the top");
  await page.setViewportSize({width: 1300, height: 900}); await page.waitForTimeout(120);
  await page.keyboard.press("Escape");
  assert.equal(await page.textContent(".fslog h3"), "Chief's moves", "Esc kept the selection");
  await page.focus(".fsrow[data-fs='plan-c']"); await page.keyboard.press("Enter");
  assert.equal(await page.textContent(".fslog h3"), "plan-c", "Enter didn't open the log");
  await page.click("#fs-pret");
  assert.deepEqual((await posts(page, "fullsend")).map(m => [m.op, m.name]), [["off", "plan-c"]]);
});
test("a narrow page wraps the lifecycle's steps and keeps every word whole", async page => {
  const snap = failedSnapshot(), p = snap.pucks[0];
  Object.assign(p, {step: "threads", steps: ["mr_open", "ci_green", "no_conflicts", "ready", "threads", "approved", "merge"], step_index: 4});
  await page.evaluate(s => mc.update(s), snap);
  await page.click(".cell[data-name='plan-a']");
  await page.waitForSelector(".rail li");
  for (const [width, rows] of [[480, 2], [1200, 1]]) {
    await page.setViewportSize({width, height: 800});
    const r = await page.$$eval(".rail li", ls => ({tops: new Set(ls.map(l => Math.round(l.getBoundingClientRect().top))).size,
      cut: ls.flatMap(l => { const b = l.querySelector("b"), s = b.cloneNode(true); s.style.cssText = "position:absolute;max-width:none;width:min-content;overflow-wrap:normal"; l.append(s);
        const need = s.getBoundingClientRect().width; s.remove(); return need > l.getBoundingClientRect().width + .5 ? [b.textContent] : [] })}));
    assert.deepEqual(r.cut, [], `at ${width}px these step names break inside a word`);
    assert.equal(r.tops, rows, `at ${width}px`);
  }
});
test("footer: with the map in its own window, a narrow footer says 1 needs you and 2 need you, in readable colours", async page => {
  const snap = {...structuredClone(SNAP), usage: USAGE()}, muted = await page.evaluate(() => { const e = document.createElement("i"); e.style.color = "var(--ds-fg-muted)"; document.body.append(e); const v = getComputedStyle(e).color; e.remove(); return v });
  for (const [n, want] of [[1, "1 needs you"], [2, "2 need you"]]) {
    snap.pucks.forEach((p, i) => { p.state = i < n ? "needs" : "quiet"; if (i >= n) p.agent = {...p.agent, state: "idle"} });
    await page.evaluate(s => { ui.away = ["hex"]; mc.update(s); render() }, snap);
    for (const width of [620, 1600]) {  // short words, then the full ones
      await page.setViewportSize({width, height: 700}); await page.evaluate(() => { delete document.getElementById("foot")._footSig; footer() });
      assert.equal(await page.$eval("#foot .fst.ask", e => e.innerText.replace(/\s+/g, " ").trim()), want, `${width} px`);
    }
  }
  assert.equal(await page.$eval("#foot .rescan", e => getComputedStyle(e).opacity), "1");
  assert.equal(await page.$eval("#foot .um .uleft", e => getComputedStyle(e).color), muted, "the time left");
});
test("a step that needs an open MR says not yet before there is one", async page => {
  for (const mr of [null, {}]) {
    const snap = structuredClone(SNAP);
    Object.assign(snap.pucks[1], {mr, step: "mr_open", steps: ["mr_open", "no_conflicts", "ready", "threads", "approved"], step_index: 0});
    await page.evaluate(s => { ui.page = null; mc.update(s); render() }, snap);
    await page.click(".cell[data-name='plan-b']");
    await page.waitForSelector(".rail li");
    assert.deepEqual((await page.locator(".rail .n").allTextContents()).slice(1), ["not yet", "not yet", "not yet", "not yet"], JSON.stringify(mr));
  }
});
test("a failed pipeline reads Fix CI on the agent card and the list row; open threads are counted one way", async page => {
  const snap = failedSnapshot(), p = snap.pucks[0];
  p.agent.state = "working"; Object.assign(p.mr, {threads: 2, threads_total: 5});
  await page.evaluate(s => mc.update(s), snap);
  const card = ".acard[data-name='plan-a'] ", row = "article.lrow[data-name='plan-a'] ";
  assert.equal(await page.textContent(card + ".astep b"), "Fix CI");
  assert.equal(await page.getAttribute(card + ".prog", "aria-label"), "Step 1 of 2: Fix CI");
  await page.focus(card + ".prog");
  assert.deepEqual([await page.innerText(card + ".stagepop .sph span"), await page.innerText(card + ".stagepop li.cur span:nth-child(2)")], ["Fix CI", "Fix CI"], "the step list says what the card does");
  assert.match(await page.textContent(card), /2 unresolved/);
  await page.click(".seg [data-view=list]");
  assert.equal(await page.textContent(row + ".lcyc div:last-child span"), "Fix CI");
  assert.match(await page.textContent(row + ".lsig"), /2 unresolved threads/);
  p.mr.threads = 0; p.mr.pipeline = "running"; snap.ts = 2;
  await page.evaluate(s => mc.update(s), snap);
  assert.match(await page.textContent(row + ".lsig"), /No open threads/);
  assert.notEqual(await page.textContent(row + ".lcyc div:last-child span"), "Fix CI");
});
test("agent card: a new failed pipeline reads Fix CI again after the page saw the last one pass", async page => {
  const snap = failedSnapshot(), p = snap.pucks[0], step = () => page.textContent(".acard[data-name='plan-a'] .astep b");
  p.agent.state = "working"; p.mr.pipeline_url = "https://gitlab.com/o/p/-/pipelines/1";
  await page.evaluate(s => mc.update(s), snap);
  assert.equal(await step(), "Fix CI");
  await page.click(".cell[data-name='plan-a']");
  const req = (await posts(page, "page")).at(-1).req;
  await page.evaluate(([req, puck]) => mc.page({name: "plan-a", req, facts: {history: [], puck, mr_live: {pipeline: "success"}}}), [req, p]);
  await page.keyboard.press("Escape");
  assert.equal(await step(), "CI green");
  p.mr.pipeline_url = "https://gitlab.com/o/p/-/pipelines/2"; snap.ts = 2;
  await page.evaluate(s => mc.update(s), snap);
  assert.equal(await step(), "Fix CI");
});
test("list: a row reads Fix CI again once the board has the new failure its page saw first", async page => {
  const snap = failedSnapshot(), p = snap.pucks[0], row = "article.lrow[data-name='plan-a']", step = () => page.textContent(row + " .lcyc div:last-child span");
  p.mr.pipeline_url = "https://gitlab.com/o/p/-/pipelines/1";
  await page.evaluate(s => mc.update(s), snap);
  await page.click(".seg [data-view=list]");
  assert.equal(await step(), "Fix CI");
  await page.click(row);
  const url = "https://gitlab.com/o/p/-/pipelines/2", req = (await posts(page, "page")).at(-1).req;
  await page.evaluate(([req, puck, url]) => mc.page({name: "plan-a", req, facts: {history: [], puck, mr_live: {pipeline: "failed", pipeline_url: url}}}), [req, p, url]);
  await page.keyboard.press("Escape");
  assert.notEqual(await step(), "Fix CI", "the board still has the old pipeline");
  p.mr.pipeline_url = url; snap.ts = 2;
  await page.evaluate(s => mc.update(s), snap);
  assert.equal(await step(), "Fix CI");
});
test("workspace page: an MR you review is headed as one, your own isn't", async page => {
  for (const [role, want] of [["review", "Merge request you review"], ["author", "Merge request"]]) {
    const snap = failedSnapshot(); snap.pucks[0].mr.role = role;
    await page.evaluate(s => { ui.page = null; mc.update(s); render() }, snap);
    await page.click(".cell[data-name='plan-a']");
    await page.waitForSelector(".facts");
    assert.ok((await page.locator("h2.sect").allTextContents()).includes(want), role);
  }
});
test("Tab shows the focus ring on the view switch and the workspace card's tabs, the pressed one too", async page => {
  const back = ENGINE === "webkit" && process.platform === "darwin" ? "Shift+Alt+Tab" : "Shift+Tab", fwd = back.replace("Shift+", "");
  const at = () => page.evaluate(() => { const e = document.activeElement, c = getComputedStyle(e), probe = document.createElement("i");
    probe.style.boxShadow = "var(--ring)"; document.body.append(probe); const ring = getComputedStyle(probe).boxShadow; probe.remove();
    return {text: e.textContent, on: e.getAttribute("aria-pressed") || e.getAttribute("aria-selected"), ring: c.boxShadow === ring, z: c.zIndex} });
  await page.focus("#q");
  await page.keyboard.press(back); assert.deepEqual(await at(), {text: "List", on: "false", ring: true, z: "1"});
  await page.keyboard.press(back); assert.deepEqual(await at(), {text: "Overview", on: "true", ring: true, z: "1"});
  await page.hover(".cell[data-name='plan-b']");
  await page.waitForSelector("#hcard [role=tab]");
  await page.focus("#hcard [role=tab] >> nth=1");
  await page.keyboard.press(back); const sel = await at(); assert.deepEqual([sel.text, sel.on, sel.ring], ["Overview", "true", true]);
  await page.keyboard.press(fwd); const log = await at(); assert.deepEqual([log.text, log.on, log.ring], ["Log", "false", true]);
});
test("conflict details show a pending check until live facts confirm a clean head", async page => {
  const snap = failedSnapshot(), p = snap.pucks[0];
  Object.assign(p, {step: "no_conflicts", steps: ["no_conflicts"], owner: "ci", state: "working"});
  Object.assign(p.mr, {conflicts: null, pipeline: null});
  await page.evaluate(s => mc.update(s), snap);
  await page.hover(".cell[data-name='plan-a']");
  await page.waitForSelector("#hcard[data-name='plan-a']");
  assert.match(await page.textContent("#hcard"), /Checking/);
  await page.click(".cell[data-name='plan-a']");
  const req = (await posts(page, "page")).at(-1).req;
  for (const conflicts of [null, false]) {
    await page.evaluate(({req, p, conflicts}) => mc.page({name:p.name, req, facts:{history:[], puck:p, mr_live:{conflicts}}}), {req, p, conflicts});
    assert.equal(await page.textContent(".rail .n"), conflicts === null ? "checking" : "clean");
    assert.match(await page.textContent(".facts"), conflicts === null ? /Conflicts\s*checking/ : /Conflicts\s*none/);
  }
});
test("full send: an unchanged PR and a pending conflict check aren't two rebases", async page => {
  const now = Math.floor(Date.now() / 1000), s = fsSnap(), p = s.pucks.at(-1);
  const move = (minutes, from, to, sha) => ({ts: now - minutes * 60, kind: "stage", sha, target: "main", summary: `${from} → ${to}`});
  Object.assign(p, {step: "no_conflicts", owner: "ci", steps: ["mr_open", "no_conflicts", "verified"], step_index: 1,
    agent: {state: "idle"}, mr: {iid: 7, conflicts: null}, activity: [
      move(1, "verified/agent", "no_conflicts/ci", "a"),
      move(2, "no_conflicts/me", "verified/agent", "b"),
      move(5, "verified/me", "no_conflicts/me", "a"),
      move(6, "no_conflicts/me", "verified/me", "a"),
      move(90, "verified/working", "no_conflicts/me", "a")]});
  await page.evaluate(s => mc.update(s), s);
  await page.click("#fsbox");
  assert.equal(await page.locator(".fsoff").count(), 0);
  assert.match(await page.textContent(".fsfl[data-fs=plan-c] .fsfnow"), /Checking conflicts/);
  await page.setViewportSize({width: 480, height: 900});
  assert.ok(await page.isVisible("#fs-plan-c .fsnow"));
  assert.deepEqual(await page.evaluate(p => [stepNote("no_conflicts", 1, 1, p, {}), stepNote("no_conflicts", 1, 1, p, {conflicts: false})], p),
    [["checking", "run"], ["clean", null]]);
  p.activity.unshift(move(0, "no_conflicts/ci", "no_conflicts/agent", "b"));
  p.owner = "agent"; p.mr.conflicts = true; p.sig += "-confirmed";
  await page.evaluate(s => mc.update(s), s);
  assert.equal(await page.textContent("#fs-plan-c .fsnow"), "Conflicts");
  assert.ok(await page.locator(".fsfl[data-fs=plan-c] .fsbar[aria-label^='Conflicts']").count() >= 3, "separate pending and confirmed bars");
  assert.equal(await page.textContent(".fsoff b"), "Back to Conflicts 2× in 6h");
  assert.doesNotMatch(await page.textContent(".fsoff"), /restarts CI/);
  assert.ok(await page.locator(".fsfleet .fspin").evaluate(pin => {
    const box = pin.getBoundingClientRect(), lane = pin.closest(".fslt").getBoundingClientRect();
    return box.left >= lane.left && box.right <= lane.right;
  }), "fleet pin clipped at Now");
  await page.click(".fsoff button");
  assert.equal(await page.textContent("#fsoff-1 b"), "Back to Conflicts 2× in 6h");
  assert.ok(await page.locator(".fslanes button.fspin").evaluate(pin => {
    const box = pin.getBoundingClientRect(), view = pin.closest(".fslsc").getBoundingClientRect();
    return box.left >= view.left && box.right <= view.right && document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2) === pin;
  }), "the alert's numbered pin is out of view");
});
test("full send: a narrow fleet bar keeps every alert pin visible after resize", async page => {
  const now = Math.floor(Date.now() / 1000), s = fsSnap(), p = s.pucks.at(-1);
  s.ts = s.scanned = now;
  p.agent.since = (now - 600) * 1000;
  p.activity = [60, 120, 180].map(age => ({kind: "dispatch", ts: now - age, agent: "claude", routed: "agy"}));
  p.activity.push({kind: "stage", ts: now - 2170, summary: "(new) → verified/agent"});
  await page.evaluate(s => mc.update(s), s);
  await page.click("#fsbox");
  await page.setViewportSize({width: 480, height: 900});
  const pins = page.locator(".fsfl[data-fs=plan-c] .fsbar .fspin");
  assert.equal(await pins.count(), 3);
  assert.ok(await pins.evaluateAll(es => es.every(e => {
    const b = e.getBoundingClientRect(), lane = e.closest(".fslt").getBoundingClientRect();
    return b.left >= lane.left && b.right <= lane.right && document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2) === e;
  })));
});
test("full send: pending checks preserve confirmed heads and pause the active clock", async page => {
  const result = await page.evaluate(() => {
    const stage = (ts, summary, sha = "a") => ({ts, kind: "stage", summary, sha, target: "main"});
    const conflicts = [stage(1, "verified/agent → no_conflicts/agent"), stage(2, "no_conflicts/agent → no_conflicts/ci", "b"),
      stage(3, "no_conflicts/ci → no_conflicts/agent", "b"), stage(4, "no_conflicts/agent → no_conflicts/ci", "b")];
    const alerts = a => fsOff(a, fsSpans(a, 5500), {verified: 600}).map(o => o.rank);
    const median = a => fsUsual(Array(5).fill({activity: a.slice().reverse()}), 5500).verified ?? null;
    const clipped = [{...stage(5000, "verified/agent → verified/me"), secs: 4900}];
    const active = [stage(10, "(new) → verified/agent"), stage(2710, "verified/agent → no_conflicts/ci")];
    const resumed = [...active, stage(2800, "no_conflicts/ci → verified/agent")];
    const waiting = [...clipped, stage(5100, "verified/me → no_conflicts/ci")];
    const changed = [...active, stage(2800, "no_conflicts/ci → no_conflicts/ci", "b")];
    const direct = [conflicts[0], stage(2, "no_conflicts/agent → no_conflicts/agent", "b")];
    const updated = [active[0], stage(100, "verified/agent → verified/agent", "b"), {...active[1], sha: "b"}];
    const wait = {ts: 100, kind: "verify", summary: "Waiting for test Mac · GUI slot busy"};
    const finished = stage(4300, "verified/agent → ready/agent");
    const queued = [active[0], wait, finished];
    const overlap = [active[0], {ts: 50, kind: "full_send", summary: "Waiting on sibling · #7"}, wait, stage(1000, "verified/agent → ready/agent")];
    const spans = fsSpans(resumed, 5500);
    const slow = fsOff(resumed, spans, {verified: 600}).find(o => o.rank === 3);
    const revision = stage(200, "verified/agent → verified/agent", "b");
    const after = [...resumed, {...revision, ts: 3000}];
    const held = [overlap[0], overlap[1], revision, overlap.at(-1)];
    const queueRevision = [queued[0], wait, revision, finished];
    const split = hold => fsSpans([stage(10, "verified/agent → no_conflicts/agent"), hold,
      stage(200, "no_conflicts/agent → no_conflicts/agent", "b"),
      stage(1000, "no_conflicts/agent → ready/agent", "b")], 1000).stages.map(s => s.idle);
    const mine = [active[0], stage(50, "verified/agent → verified/me"), stage(100, "verified/me → verified/me", "b")];
    const ownerStart = a => fsSpans(a, 500).stages.at(-1).ot;
    const extra = [ownerStart(mine), ownerStart([...mine, stage(300, "verified/me → verified/agent", "b")]), split(overlap[1]), split(wait), median(after), alerts(after), median(held), median(queueRevision), alerts(direct), median(updated), median(queued), alerts(queued), median(overlap), slow.span === spans.stages.at(-1)];
    const boundary = {...changed.at(-1), secs: 90};
    const retargeted = {...boundary, ts: 2900, target: "stable"};
    const checks = fsSpans([boundary, retargeted], 3000).stages.map(s => [s.t0, s.t1, s.sha || "", s.target || ""]);
    return [extra, checks, median(changed), median(waiting), median([...waiting, stage(5200, "no_conflicts/ci → verified/agent")]), alerts(conflicts), alerts(clipped), median(clipped), median(active), alerts(resumed), median(resumed),
      median([...resumed, stage(5500, "verified/agent → ready/agent")]), alerts([...active, stage(2800, "no_conflicts/ci → verified/agent", "b")])];
  });
  assert.deepEqual(result, [[50, 300, [150, 800, 0], [100, 500, 0], null, [3], 40, 3690, [2], null, 3690, [], 40, true], [[2710, 2800, "", ""], [2800, 2900, "b", "main"], [2900, 3000, "b", "stable"]],
    2700, null, null, [2], [], null, null, [3], null, 5400, []]);
});
test("full send: step times and their baseline exclude holds without double counting a wait on you", async page => {
  const timing = await page.evaluate(() => {
    const now = 14460;
    const acts = [
      {ts: 60, kind: "stage", summary: "(new) → no_conflicts/agent"},
      {ts: 300, kind: "full_send", summary: "Waiting on sibling · #7"},
      {ts: 7200, kind: "stage", summary: "no_conflicts/agent → no_conflicts/me"},
      {ts: 7300, kind: "full_send", summary: "Decision required · Push the branch?"},
      {ts: 14100, kind: "stage", summary: "no_conflicts/me → no_conflicts/agent"}];
    const sp = fsSpans(acts, now);
    const activity = [...acts, {ts: now, kind: "stage", summary: "no_conflicts/agent → ci_green/ci"}].reverse();
    const sample = (owner, secs) => ({activity: [{ts: now, kind: "stage", secs, summary: `no_conflicts/${owner} → ci_green/ci`}]});
    const even = [sample("me", 9000), sample("ci", 9000), ...[30, 60, 120, 180, 240, 600].map(t => sample("agent", t))];
    const clipped = [{ts: 7200, kind: "stage", secs: 7140, summary: "no_conflicts/agent → verified/agent"}, acts[1]];
    const median = fsUsual(Array(5).fill({activity: clipped}), now).no_conflicts;
    return [median, fsOff(acts, sp, {no_conflicts: 600}).length, fsUsual(Array(5).fill({activity}), now).no_conflicts, fsUsual(even, now).no_conflicts];
  });
  assert.deepEqual(timing, [240, 0, 600, 150]);
});
test("full send: a locally resolved PR leaves the conflict group before its forge head changes", async page => {
  const now = Math.floor(Date.now() / 1000), s = fsSnap(), p = s.pucks[2];
  Object.assign(p, {step: "no_conflicts", steps: ["mr_open", "no_conflicts", "verified"], step_index: 1, owner: "agent"});
  p.agent.state = "done";
  p.full_send_flow = {start: now, at: now, state: "conflicts", windows: [[now, "conflicts"]]};
  p.full_send_status = "Merge conflicts · Resolve against the target branch";
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  const group = () => page.locator(".fssec:has(#fs-plan-c)").getAttribute("aria-label");
  assert.equal(await group(), "Conflicts");
  for (const [state, label, status] of [["publish", "Awaiting publication", "Resolved locally · Awaiting audited push"],
    ["audit", "Audit", "Publication blocked by NoScopeCreep · Repair the local commit"],
    ["sibling", "Sibling hold", "Waiting on sibling · Resume after verification"]]) {
    p.full_send_flow.state = state;
    p.full_send_status = status;
    await page.evaluate(s => mc.update(s), s);
    assert.equal(await group(), label);
    assert.equal(await page.getAttribute("#fs-plan-c .fsgl svg", "data-icon"), "waiting");
    assert.match(await page.textContent("#fs-plan-c .fslc small"), new RegExp(label));
    assert.equal(await page.textContent("#fs-plan-c .fsnow"), status);
  }
  p.state = "raised";
  p.full_send_flow.state = "approval";
  p.full_send_status = "Decision required · Approve the local commit";
  await page.evaluate(s => mc.update(s), s);
  assert.equal(await group(), "Needs you");
  assert.match(await page.textContent("#fs-plan-c .fsact"), /Answer/);
  await resizeTo(page, 1280, 900);
  const heading = page.locator(".fssec:has(#fs-plan-c) .fscols b").filter({hasText: "Conflicts"});
  assert.ok(await heading.evaluate(el => el.clientWidth > 0 && el.scrollWidth <= el.clientWidth));
  await page.click("#fs-plan-c");
  assert.equal(await page.getAttribute(".fsask svg", "data-icon"), "needs-fill");
  assert.equal(await page.getAttribute("#fs-plan-c .fsgl svg", "data-icon"), "needs-fill");
  assert.deepEqual(page._errs, []);
});
test("full send: distinguish CI queue, running and scan failure even on a narrow high-contrast board", async page => {
  const now = Math.floor(Date.now() / 1000), s = fsSnap({ts: now, scanned: now - 77}), p = s.pucks[2];
  Object.assign(p, {step: "ci_green", owner: "ci", full_send_status: "Waiting on CI · Test suite"});
  p.agent.state = "done";
  p.full_send_flow = {start: now - 600, at: now, state: "ci_queued", windows: [[now - 600, "ci_queued"]]};
  await resizeTo(page, 480, 900);
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  const held = page.locator(".fsfl[data-fs=plan-c] .fsbar.q").first();
  assert.equal(await held.evaluate(el => getComputedStyle(el).borderBottomStyle), "dashed");
  await page.emulateMedia({contrast: "more"});
  await page.waitForFunction(() => matchMedia("(prefers-contrast: more)").matches && getComputedStyle(document.querySelector(".fsfl[data-fs=plan-c] .fsbar.q")).borderBottomStyle === "none");
  const row = page.locator("#fs-plan-c");
  await row.focus();
  await page.keyboard.press("ArrowUp");
  await page.keyboard.press("ArrowDown");
  await row.focus();
  assert.equal(await row.evaluate(el => getComputedStyle(el).outlineWidth), "3px");
  assert.equal(await row.locator(".fsgl svg").getAttribute("data-icon"), "queued");
  assert.match(await row.locator(".fslc small").textContent(), /CI queued/);
  assert.equal(await held.evaluate(el => getComputedStyle(el).borderBottomStyle), "none");
  assert.equal(await held.evaluate(el => getComputedStyle(el).outlineStyle), "dashed");
  await row.click();
  assert.equal(await page.getAttribute(".fsask svg", "data-icon"), "info");
  assert.ok(await page.locator(".fsask.info").isVisible());
  p.full_send_flow.state = "ci_running";
  s.scan_error = {msg: "Scan unavailable", fix: "Reconnect and try again", ts: now};
  await page.evaluate(s => mc.update(s), s);
  assert.equal(await row.locator(".fsgl svg").getAttribute("data-icon"), "working");
  assert.match(await row.locator(".fslc small").textContent(), /CI running/);
  assert.ok(await page.isVisible("#foot [data-icon=crashed-fill]"));
  assert.equal(await page.locator("#foot .live").count(), 0);
  const retry = page.locator("#foot button[aria-label='Retry scan']");
  assert.equal(await retry.textContent(), "Retry");
  await retry.click();
  assert.equal((await posts(page, "rescan")).length, 1);
  assert.deepEqual(page._errs, []);
});
test("full send: charge overlapping legacy turns once and show the observed split on a current handoff", async page => {
  const now = Math.floor(Date.now() / 1000), s = fsSnap(), p = s.pucks[2];
  p.agent.run_since = (now - 2400) * 1000;
  p.agent.since = (now - 300) * 1000;
  p.activity = [
    {kind: "agent_done", ts: now - 60, secs: 1740, summary: "Repeated finish"},
    {kind: "agent_done", ts: now - 600, secs: 1200, summary: "Second finish"},
    {kind: "agent_done", ts: now - 1200, secs: 1200, summary: "First finish"},
    {kind: "dispatch", ts: now - 2400, summary: "Dispatched agent"},
  ];
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  assert.match(await page.textContent(".fsfl[data-fs='plan-c'] .fsfnow"), / · 5m$/, "a resume starts a new working spell");
  await page.click(".fsrow[data-fs='plan-c']");
  assert.match(await page.textContent("#fs-sum"), /^agents working 30m ·/);
  assert.equal(await page.locator("#fs-flow").count(), 0);
  p.full_send_flow = {start: now - 3600, at: now - 60, state: "working", published: now - 135947,
    unpublished_since: now - 1500, unpublished_secs: 1440, attempts: 3, repeats: 2,
    seconds: {working: 540, sibling: 1800, approval: 120, human: 180, ci_queued: 300, ci_running: 600},
    windows: [[now - 3600, "sibling"], [now - 1800, "working"], [now - 1500, "approval"], [now - 1380, "ci_queued"],
      [now - 1080, "ci_running"], [now - 480, "human"], [now - 300, "working"]],
    rounds: {initial: 1, after_fix: 1}};
  await page.evaluate(s => mc.update(s), s);
  await page.click("#fsw-all");
  assert.match(await page.textContent("#fs-sum"), /^agents working 10m ·/);
  assert.deepEqual(await page.locator(".fsl[data-lane=agents] .fsbar").allTextContents(), ["Working · 5m", "Working · 5m"]);
  assert.deepEqual(await page.locator(".fsl[data-lane=chief] .fsbar").allTextContents(), ["Sibling hold · 30m"]);
  assert.deepEqual(await page.locator(".fsl[data-lane=ci] .fsbar").allTextContents(), ["CI queued · 5m", "CI running · 10m"]);
  assert.deepEqual(await page.locator(".fsl[data-lane=you] .fsbar").allTextContents(), ["Approval · 2m", "Decision · 3m"]);
  const metrics = await page.locator("#fs-flow span").allTextContents();
  for (const expected of ["Published 37h 46m ago", "Unpublished 25m", "3 conflict attempts · 2 repeats", "Decisions 5m",
    "Sibling hold 30m", "CI queued 5m", "CI running 10m", "2 verification rounds · 1 initial, 1 after fix"]) {
    assert(metrics.includes(expected), JSON.stringify(metrics));
  }
  await resizeTo(page, 480, 900);
  assert(await page.$eval("#fs-flow", el => el.scrollWidth <= el.clientWidth), "the timing details should wrap");
  await page.click("#fs-close");
  assert.equal(await page.locator(".fsfl[data-fs=plan-c] .fsbar[aria-label^='Sibling hold']").count(), 1);
  assert.equal(await page.locator(".fsfl[data-fs=plan-c] .fsbar[aria-label^='Working']").count(), 2);
  assert.deepEqual(page._errs, []);
});
// A synthetic replay of a full-send log with five things off (issue 606): back to Conflicts twice, a slow CI run, the wrong agent twice, a flapping test Mac wait
function swimLog(now){
  const m = 60, L = [], st = (t, a, b, secs) => L.push({ts: now - t, kind: "stage", step: b.split(" ")[1].split("/")[0], summary: `${a} → ${b}`, secs});
  L.push({ts: now - 19 * 3600, kind: "full_send", summary: "Handed to Chief (full send)", detail: "driving it to merge with Opus 5.5 · high"});
  let t = 19 * 3600 - 60;
  st(t, "(new)", "3.1 ci_green/ci");
  for (let k = 0; k < 5; k++) {  // five ordinary laps: CI 10m, then Verify with an agent
    st(t - 10 * m, "3.1 ci_green/ci", "3.4 verified/agent", 600);
    L.push({ts: now - t + 11 * m, kind: "dispatch", step: "verified", summary: "Dispatched claude for verified", detail: "Prove the change on the test Mac", agent: "claude", model: "claude-opus-5-5", effort: "high"});
    L.push({ts: now - t + 40 * m, kind: "agent_done", step: "verified", summary: "claude finished verified", agent: "claude", model: "claude-opus-5-5", secs: 29 * m});
    t -= 170 * m;
    st(t, "3.4 verified/agent", "3.1 ci_green/ci", 160 * m);
  }
  st(280 * m, "3.1 ci_green/ci", "3.3 no_conflicts/agent", 10 * m);
  L.push({ts: now - 279 * m, kind: "attempt", step: "no_conflicts", summary: "Started conflicts (agy via autorun)"});
  L.push({ts: now - 265 * m, kind: "agent_done", step: "no_conflicts", summary: "agy finished no_conflicts", agent: "agy", secs: 14 * m});
  st(221 * m, "3.3 no_conflicts/agent", "3.1 ci_green/ci", 59 * m);
  st(146 * m, "3.1 ci_green/ci", "3.4 verified/agent", 75 * m);  // the slow one
  L.push({ts: now - 140 * m, kind: "dispatch", step: "verified", summary: "Dispatched claude for verified", detail: "Prove the change on the test Mac", agent: "claude", model: "claude-opus-5-5", effort: "high"});
  L.push({ts: now - 120 * m, kind: "agent_done", step: "verified", summary: "claude finished verified", agent: "claude", model: "claude-opus-5-5", secs: 20 * m});
  L.push({ts: now - 112 * m, kind: "full_send", summary: "Waiting on sibling · hunk conflict with #566 (verifying)"});
  st(100 * m, "3.4 verified/agent", "3.3 no_conflicts/agent", 50 * m);
  L.push({ts: now - 99 * m, kind: "dispatch", step: "no_conflicts", summary: "Dispatched claude for no_conflicts", detail: "Rebase Branch (merge conflicts) [codex out of tokens: dispatch with agy]", agent: "claude", model: "claude-opus-5-5", effort: "high"});
  st(80 * m, "3.3 no_conflicts/agent", "3.1 ci_green/ci", 20 * m);
  st(72 * m, "3.1 ci_green/ci", "3.4 verified/agent", 8 * m);
  ["GUI slot busy", "Position 1", "GUI slot busy", "Position 1"].forEach((w, k) => L.push({ts: now - 70 * m + k * 50, kind: "verify", summary: `Waiting for test Mac · ${w}`}));
  L.push({ts: now - 60 * m, kind: "decided", step: "verified", summary: "Chief answered for you: dispatch again", model: "claude-opus-5-5", prob: 0.82});
  st(40 * m, "3.4 verified/agent", "3.3 no_conflicts/agent", 32 * m);
  L.push({ts: now - 39 * m, kind: "dispatch", step: "no_conflicts", summary: "Dispatched claude for no_conflicts", detail: "Rebase Branch (merge conflicts) [codex out of tokens: dispatch with agy]", agent: "claude", model: "claude-opus-5-5", effort: "high"});
  st(20 * m, "3.3 no_conflicts/agent", "3.1 ci_green/ci", 20 * m);
  return L.map(e => ({ok: true, sha: "", target: "main", ...e, ts: Math.round(e.ts)})).sort((a, b) => b.ts - a.ts);  // newest first, as ws_state keeps it
}
test("full send: the swimlanes put a log on one clock and pin the five things off in it, worst first; repeats fold to one row", async page => {
  const now = Math.floor(Date.now() / 1000), s = fsSnap(), p = s.pucks[2];
  Object.assign(p, {steps: ["mr_open", "ci_green", "no_conflicts", "verified", "merge"], step: "ci_green", step_index: 1, full_send_since: now - 19 * 3600, activity: swimLog(now),
    mr: {iid: 563, ref: "#563", title: "Helpers", web_url: "https://example.invalid/pr/563"}});
  await resizeTo(page, 1300, 1000);
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  await page.click(".fsrow[data-fs='plan-c']");
  // the rules alone, on the same log: pure, so a replay says exactly what's off
  assert.deepEqual(await page.evaluate(() => { const ps = fsPucks(), p = ps.find(x => x.name === "plan-c"), acts = fsAsc(p.activity), now = Date.now() / 1000;
    return fsOff(acts, fsSpans(acts, now), fsUsual(ps, now), p.steps).map(o => [o.rank, o.lane, o.title]) }), [
    [1, "agents", "Sent Claude Code, not Antigravity"], [1, "agents", "Sent Claude Code, not Antigravity"], [2, "stage", "Back to Conflicts 2× in 6h"],
    [3, "ci", "CI pending took 1h 15m, usually 10m"], [4, "ci", "Waiting for test Mac flipped 4 times in 3m"]]);
  assert.equal(await page.evaluate(() => Object.keys(fsUsual([], Date.now() / 1000)).length), 0, "with too few spans to know, rule 2 says nothing");
  // structured handoff_from/routed fields (#607): matching agent or alias is clean; mismatch is caught even when detail names the launched agent
  assert.deepEqual(await page.evaluate(() => {
    const now = Date.now() / 1000;
    const mk = extra => [{ts: now - 60, kind: "dispatch", step: "no_conflicts", summary: "Dispatched", detail: "Rebase [codex out of tokens: dispatch with claude]", ...extra}];
    const check = acts => fsOff(acts, fsSpans(acts, now), {}, []).map(o => [o.title, o.ev]);
    return {
      ok: check(mk({agent: "agy", detail: "Rebase [codex out of tokens: dispatch with agy]", handoff_from: "codex", routed: "agy"})),
      alias: check(mk({agent: "agy", detail: "Rebase [codex out of tokens: dispatch with antigravity]", handoff_from: "codex", routed: "antigravity"})),
      mismatch: check(mk({agent: "claude", handoff_from: "codex", routed: "agy"})),
    };
  }), {
    ok: [],
    alias: [],
    mismatch: [["Sent Claude Code, not Antigravity", "Codex ran out of tokens; routed Antigravity, launched Claude Code"]],
  });
  assert.equal(await page.textContent("#fs-sum"), "agents working 2h 59m · 9 runs · 5 off");
  assert.equal(await page.getAttribute("#fsw-2h", "aria-pressed"), "true", "the window isn't 2h 30m by default");
  assert.deepEqual(await page.$$eval(".fsoff b", es => es.map(e => e.textContent)), ["Sent Claude Code, not Antigravity", "Sent Claude Code, not Antigravity",
    "Back to Conflicts 2× in 6h", "CI pending took 1h 15m, usually 10m", "Waiting for test Mac flipped 4 times in 3m"]);
  assert.match(await page.textContent("#fsoff-3"), /A hold for #566 came first/, "the sibling hold before it isn't named");
  assert.equal(await page.locator(".fsl[data-lane=agents] .fsbar.open.off").count(), 2, "the wrong agent's runs, with no finish logged, aren't dashed and off");
  assert.equal(await page.locator("#fsoff-1 button").textContent(), "Open its session");
  assert.equal(await page.locator("#fsoff-5 button, #fsoff-5 a").count(), 0, "an action that doesn't exist yet");
  await page.click(".fslanes button[aria-label^='Off 5']");  // a pin focuses its card
  assert.equal(await page.evaluate(() => document.activeElement.id), "fsoff-5");
  const rows = await page.$$eval(".fslog .fse", es => es.map(e => e.querySelector(".fss").textContent));
  assert.ok(rows.includes("5Waiting for test Mac ×4"), "four rows for one wait, or no pin on it: " + rows.join(" | "));
  assert.equal(await page.textContent(".fse:has-text('Waiting for test Mac ×4') .fsd"), "GUI slot busy ⇄ Position 1 ⇄ GUI slot busy ⇄ Position 1");
  assert.equal(rows.length, 16 - 3, "the list doesn't follow the window (16 moves, the wait's four as one)");
  assert.match(await page.textContent("#fs-wsum"), /^16 moves · /);
  await page.focus("#fsw-30m"); await page.keyboard.press("Enter");
  assert.equal(await page.getAttribute("#fsw-30m", "aria-pressed"), "true");
  assert.equal(await page.evaluate(() => document.activeElement.id), "fsw-30m", "Enter on a window dropped the keys");
  assert.equal(await page.textContent("#fs-wsum"), "1 move · 0 agent runs · 0 Chief's calls");
  assert.equal(await page.textContent(".fsnoff"), "Nothing off in this window");
  await page.click("#fsw-all");
  assert.equal(await page.locator(".fslog .fse").count(), p.activity.length - 3, "All doesn't show every move (the wait folded to one)");
  await page.evaluate(() => { ui.fsWin = null });
  const old = structuredClone(s); old.pucks[2].activity = swimLog(now - 4 * 3600); old.pucks[2].sig += "o";  // nothing in the last 2h 30m: the unpicked window opens on All
  await page.evaluate(s => mc.update({...s, ts: 7}), old);
  assert.equal(await page.getAttribute("#fsw-all", "aria-pressed"), "true", "an empty default window says nothing's off while the strip counts some");
  // Real-click check on structured handoff_from/routed fields (#607): matching handoff stays clean; fallback mismatch renders Off 1 card
  const s607 = fsSnap();
  Object.assign(s607.pucks[0], {full_send: true, full_send_since: now - 3600, activity: [
    {ts: now - 60, kind: "dispatch", step: "no_conflicts", summary: "Dispatched agy for no_conflicts",
      detail: "Rebase Branch [codex out of tokens: dispatch with agy]", agent: "agy", handoff_from: "codex", routed: "agy", ok: true},
  ]});
  Object.assign(s607.pucks[1], {full_send: true, full_send_since: now - 3600, activity: [
    {ts: now - 60, kind: "dispatch", step: "no_conflicts", summary: "Dispatched claude for no_conflicts",
      detail: "Rebase Branch [codex out of tokens: dispatch with claude]", agent: "claude", model: "claude-opus-5-5", effort: "medium",
      handoff_from: "codex", routed: "agy", ok: true},
  ]});
  await page.evaluate(s => { ui.fsWin = null; mc.update({...s, ts: 8}) }, s607);
  await page.click(".fsrow[data-fs='plan-a']");
  assert.equal(await page.textContent(".fsnoff"), "Nothing off in this window");
  assert.match(await page.textContent(".fslog .fse .fsd"), /dispatch with agy/);
  await page.click(".fsrow[data-fs='plan-b']");
  assert.equal(await page.textContent("#fsoff-1 b"), "Sent Claude Code, not Antigravity");
  assert.match(await page.textContent("#fsoff-1"), /Codex ran out of tokens; routed Antigravity, launched Claude Code/);
  await page.click(".fslanes button[aria-label^='Off 1']");
  assert.equal(await page.evaluate(() => document.activeElement.id), "fsoff-1");
  assert.deepEqual(page._errs, []);
});
// Full send on plan-c's lanes, its log filled in as ws_state writes one today: SHAs, a verdict, a failed check. win: the zoom to press
async function swimTips(page, {win = "6h", width = 1300, height = 1000, edit} = {}){
  const now = Math.floor(Date.now() / 1000), m = 60, s = fsSnap(), p = s.pucks[2], sha = "942fd9cf879a";
  const log = swimLog(now).map(e => ({...e, sha: e.sha || sha}));
  log.push({ts: now - 121 * m, kind: "verify", step: "verified", verdict: "fail", score: 3.4, ok: false, sha, target: "main", summary: "Verify failed: 3.4 of 5", detail: "The drawer keeps the old reply after a failed send."},
    {ts: now - 90 * m, kind: "rereview", step: "no_conflicts", ok: false, sha, target: "main", summary: "Diff re-review still failing", detail: "tests_not_weakened, p=0.80"},
    {ts: now - 15 * m, kind: "ci", step: "ci_green", ok: true, sha, target: "main", summary: "auto-retried macos-swift"});
  Object.assign(p, {steps: ["mr_open", "ci_green", "no_conflicts", "verified", "merge"], step: "ci_green", step_index: 1, full_send_since: now - 19 * 3600,
    activity: log.sort((a, b) => b.ts - a.ts), mr: {iid: 563, ref: "#563", title: "Helpers", web_url: "https://example.invalid/pr/563"}});
  edit?.(p, now);
  await resizeTo(page, width, height);
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  await page.click(".fsrow[data-fs='plan-c']");
  await page.click("#fsw-" + win);
  return {now, s, p};
}
const tipOf = page => page.evaluate(() => { const t = document.getElementById("fstip"); if (!t) return null; const q = s => t.querySelector(s)?.textContent, r = t.getBoundingClientRect();
  return {title: q(".fsth b"), status: q(".fstst"), when: q(".fstwh span"), took: q(".fstwh b"), text: q(".fstx"), rows: Object.fromEntries([...t.querySelectorAll("dt")].map(d => [d.textContent, d.nextSibling.textContent])),
    events: [...t.querySelectorAll(".fstev li")].map(e => [...e.children].slice(1).map(c => c.textContent).join(": ") + (e.classList.contains("bad") ? " (bad)" : "")), offs: [...t.querySelectorAll(".fsto b")].map(b => b.textContent),
    box: [r.left, r.top, r.right, r.bottom], inside: r.left >= 0 && r.top >= 0 && r.right <= innerWidth && r.bottom <= innerHeight, scrolls: t.scrollHeight > t.clientHeight + 1 || t.scrollWidth > t.clientWidth + 1} });
async function hoverTip(page, sel){  // a real pointer, from outside, over the part of the bar that's drawn and isn't under a pin
  await page.mouse.move(4, 4); await page.waitForFunction(() => !document.getElementById("fstip"));
  const el = page.locator(sel).first(); await el.scrollIntoViewIfNeeded();
  const pt = await el.evaluate(el => { const r = el.getBoundingClientRect(), y = (r.top + r.bottom) / 2; for (let x = r.right - 2; x > r.left; x -= 2) if (document.elementFromPoint(x, y)?.closest("[data-tip]") === el) return [x, y]; return null });
  assert.ok(pt, "nothing of it to point at: " + sel);
  await page.mouse.move(...pt); await page.waitForSelector("#fstip");
  return {...await tipOf(page), at: pt};
}
const laneBar = (lane, say) => `.fsl[data-lane=${lane}] .fsbar[aria-label^="${say}"]`;
test("full send tips: a step's bar says when to the second, how long, where it came from and went, how it ended, and what happened in it (issue 767)", async page => {
  await swimTips(page);
  const all = await page.evaluate(() => { const p = fsPucks().find(x => x.name === "plan-c"), now = Date.now() / 1000, acts = fsAsc(p.activity), sp = fsSpans(acts, now), c = {p, acts, sp, now, usual: fsUsual(fsPucks(), now), spans: []};
    return sp.stages.slice(-7).map(s => { const t = fsTipStage(s, c); return [t.title, t.status[2], t.took, t.text, Object.fromEntries(t.rows.filter(r => r[1])), t.events[0].map(e => e.summary)] }) });
  assert.deepEqual(all.map(t => t.slice(0, 3)), [["CI", "Passed", "1h 15m"], ["Verify", "Failed", "46m"], ["Conflicts", "Went back", "20m"], ["CI", "Passed", "8m"], ["Verify", "Went back", "32m"], ["Conflicts", "Went back", "20m"], ["CI", "Working", "20m"]]);
  assert.equal(all[1][3], "The drawer keeps the old reply after a failed send.", "a failed verify doesn't say why");
  assert.equal(all[1][4].Verdict, "Failed, 3.4 of 5");
  assert.equal(all[1][4].Agents, "Claude Code 20m");
  assert.deepEqual([all[2][4].From, all[2][4].To, all[2][4].Commit, all[2][4]["Driven by"]], ["Verify", "CI", "942fd9cf into main", "Full send, automatically"]);
  assert.equal(all[2][3], "Diff re-review still failing: tests_not_weakened, p=0.80", "a step that went back doesn't say why");
  assert.deepEqual(all[2][5], [], "its reason said twice");
  assert.equal(all[4][3], "Rebase Branch (merge conflicts)", "with no failure logged, what the next agent was sent to do says why");
  assert.equal(all[0][4].With, undefined, "CI is with CI");
  // and on the page, under a real pointer
  const c = await hoverTip(page, laneBar("stage", "Conflicts"));
  assert.equal(c.title, "Conflicts");
  assert.match(c.when, /^\d+:\d\d:\d\d [AP]M to (\d+:\d\d:\d\d [AP]M|now)$|^\w+ \d+/, "not to the second: " + c.when);
  assert.ok(c.inside && !c.scrolls, JSON.stringify(c.box));
  assert.equal(await page.locator("#fstip button, #fstip a").count(), 0);
  assert.deepEqual(await page.evaluate(() => { const p = fsPucks().find(x => x.name === "plan-c"), sp = fsSpans(fsAsc(p.activity), Date.now() / 1000); return sp.stages.slice(-7).filter(s => !document.getElementById("fst-stage-" + s.t0)).length }), 0,
    "a bar's id isn't its start, so a refresh can move the tip to another bar");
  assert.equal(await page.locator(".fslanes [title]").count(), 0, "a native tooltip over the tip");
});
test("full send tips: an agent's bar says who started it, model, handoff, try, wait and how it ended; holds, waits and decisions say theirs (issue 767)", async page => {
  await swimTips(page, {edit: (p, now) => { const e = p.activity.find(x => x.kind === "dispatch" && x.step === "no_conflicts"); Object.assign(e, {subscription: "work", handoff_from: "codex", routed: "agy"}) }});
  const run = await hoverTip(page, ".fsl[data-lane=agents] .fsbar.off:last-of-type");
  assert.equal(run.title, "Claude Code on Conflicts");
  assert.equal(run.status, "Step moved on", "no finish logged reads as a finish");
  assert.deepEqual([run.rows["Started by"], run.rows.Model, run.rows.Login, run.rows.Handoff], ["Full send, automatically", "Opus 5.5 · high", "work", "Codex ran out of tokens, routed to Antigravity"]);
  assert.match(run.rows.Try, /^\d on this commit$/);
  assert.equal(run.rows.Waited, "1m for an agent");
  assert.deepEqual(run.offs, ["Sent Claude Code, not Antigravity"]);
  assert.equal(run.text, "Rebase Branch (merge conflicts)", "the handoff's note is said twice, by its raw name");
  const onPin = await hoverTip(page, ".fsl[data-lane=agents] button.fspin");
  assert.deepEqual([onPin.title, onPin.rows["Started by"], onPin.offs], [run.title, "Full send, automatically", run.offs], "a short bar's pin hides the bar's own facts");
  const old = await hoverTip(page, ".fsl[data-lane=agents] .fsbar:first-of-type");
  assert.deepEqual([old.title, old.status, old.took, old.rows["Started by"]], ["Antigravity on Conflicts", "Finished", "14m", "Auto-run, automatically"], "an attempt names its agent only in its words");
  const hold = await hoverTip(page, laneBar("chief", "Waiting on sibling"));
  assert.deepEqual([hold.title, hold.status, hold.took, hold.text, hold.rows.During, hold.rows.Then], ["Waiting on sibling", "Ended", "12m", "hunk conflict with #566 (verifying)", "Verify", "Verify → Conflicts"]);
  const mark = await hoverTip(page, ".fsl[data-lane=chief] .fsmk");
  assert.deepEqual([mark.title, mark.status, mark.took, mark.rows.Confidence, mark.rows["Decided by"], mark.rows.Model], ["Chief answered for you: dispatch again", "Chief's call", "1h ago", "82%", "Chief, automatically", "Opus 5.5"]);
  const bare = await page.evaluate(() => fsTipOff({title: "Back to Conflicts 2× in 6h", at: 1.8e9, ev: "why"}, {now: 1.8e9}));
  assert.deepEqual([bare.status[2], bare.text], ["Looks off", "why"], "a pin with no bar of its own");
});
test("full send tips: who and how it ended, case by case, from the log alone (issue 767)", async page => {
  await swimTips(page);
  const got = await page.evaluate(() => {
    const now = 1.8e9, p = {steps: ["no_conflicts", "ci_green", "verified"], full_send_since: now - 1000, agent: {state: "working"}};
    const by = (summary, x = {}) => fsBy({ts: now - 10, kind: "attempt", summary, ...x}, p);
    const st = (t, a, b, sha = "a1") => ({ts: now - t, kind: "stage", summary: `${a} → ${b}`, sha, ok: true});
    const end = acts => { const sp = fsSpans(acts, now); return fsTipStage(sp.stages[0], {p, acts, sp, now, usual: {}, spans: []}).status[2] };
    const tip = (x, ...rest) => { const acts = [{ts: now - 500, kind: "dispatch", step: "verified", agent: "claude", summary: "Dispatched", ok: true, ...x}, ...rest], sp = fsSpans(acts, now); return fsTipRun(sp.runs[0], {p, acts, sp, now, usual: {}, spans: []}) }, run = (...a) => tip(...a).status[2];
    const done = x => ({ts: now - 100, kind: "agent_done", step: "verified", agent: "claude", summary: "claude finished verified", ok: true, ...x});
    return {
      by: [by("Started conflicts (agy via autorun)"), by("Started conflicts (agy via center)"), by("Started conflicts (agy via notes)"), by("Started conflicts (agy via ask)"),
        by("You chose: wait", {kind: "decided"}), by("Deadline default: wait", {kind: "decided"}), by("Chief answered", {kind: "decided"}), by("Dispatched"), by("Dispatched", {ts: now - 5000})],
      end: [end([st(900, "(new)", "3.1 ci_green/ci"), st(600, "3.1 ci_green/ci", "3.4 verified/agent")]), end([st(900, "(new)", "3.1 ci_green/ci"), st(700, "3.1 ci_green/ci", "3.1 ci_green/agent"), st(600, "3.1 ci_green/agent", "3.3 no_conflicts/agent")]),
        end([st(900, "(new)", "3.4 verified/agent"), st(600, "3.4 verified/agent", "3.1 ci_green/ci")])],
      run: [run({}, done()), run({}, done({ok: false})), run({}, {...done(), kind: "verify", verdict: "fail", score: 2}, done({ts: now - 99})), run({}, {...done(), kind: "verify", verdict: "pass", score: 4.6}, done({ts: now - 99})), run({}, {...done(), kind: "dispatch", summary: "Dispatched"}), run({ok: false, detail: "waits for you to trust the folder"}, done({kind: "stage", summary: "3.4 verified/agent → 3.1 ci_green/ci"}))],
      text: [tip({ok: false, detail: "waits for you to trust the folder"}).text, tip({detail: "Prove it"}, {...done(), kind: "verify", verdict: "fail", detail: "drawer empty"}, done({ts: now - 99, ok: false, detail: "exited 1"})).text],
      day: [fsStamp(now, now), fsStamp(now - 3 * 86400, now)],
    };
  });
  assert.deepEqual(got.by, ["Auto-run, automatically", "You, by hand", "You, from Diff notes", "An answered question", "You", "The deadline, automatically", "Chief, automatically", "Full send, automatically", "Greenlight, automatically"]);
  assert.deepEqual(got.end, ["Passed", "CI failed", "Went back"]);
  assert.deepEqual(got.run, ["Finished", "Failed", "Failed", "Passed", "Replaced", "Held at start"]);
  assert.deepEqual(got.text, ["waits for you to trust the folder", "exited 1"], "a held launch, or a finish logged as failed (nothing writes one today), doesn't say why");
  assert.match(got.day[0], /^\d+:\d\d:\d\d/); assert.match(got.day[1], /^\w+ \d+(,| at) \d+:\d\d:\d\d/, "an older time has no day");
});
test("full send tips: a verdict goes to its own run and commit, the newest wins, and a closed MR or a failing CI never reads as passed (issue 767)", async page => {
  await swimTips(page);
  const got = await page.evaluate(() => {
    const now = 1.8e9, p = {steps: ["no_conflicts", "ci_green", "verified"], full_send_since: now - 9000, agent: {state: "working"}, mr: {}};
    const ctx = (acts, mr = {}, spans = []) => { const sp = fsSpans(acts, now); return {p: {...p, mr}, acts, sp, now, usual: {}, spans} };
    const go = (t, sha = "a1") => ({ts: now - t, kind: "dispatch", step: "verified", agent: "claude", summary: "Dispatched", sha, ok: true}), done = (t, sha = "a1") => ({...go(t, sha), kind: "agent_done", summary: "claude finished verified"});
    const says = (t, verdict, sha = "a1") => ({ts: now - t, kind: "verify", step: "verified", verdict, score: verdict === "pass" ? 4.6 : 2, ok: verdict !== "fail", sha, summary: "Verify " + verdict, detail: verdict + "ed why"});
    const runs = (acts, mr) => { const c = ctx(acts, mr); return c.sp.runs.map(r => [fsTipRun(r, c).status[2], fsTipRun(r, c).text]) };
    const st = (t, a, b) => ({ts: now - t, kind: "stage", summary: `${a} → ${b}`, sha: "a1", ok: true}), ends = (acts, mr) => { const c = ctx(acts, mr); return fsTipStage(c.sp.stages[0], c).status[2] };
    const ciEnd = [st(900, "(new)", "3.1 ci_green/ci"), st(600, "3.1 ci_green/ci", "3.1 ci_green/agent"), st(300, "3.1 ci_green/agent", "done/done")];
    const back = [...ciEnd.slice(0, 2), st(560, "3.1 ci_green/agent", "3.1 ci_green/ci"), st(500, "3.1 ci_green/ci", "3.1 ci_green/agent")];  // CI's, an agent's, CI's, an agent's
    const again = ctx([...back, {...go(440), step: "ci_green"}]), late = ctx([...ciEnd.slice(0, 2), {...go(480), step: "ci_green"}, {...done(400), step: "ci_green"}]);
    // the host's clock two minutes behind this Mac's: an observed span keeps the host's time in `at`
    const seen = {state: "ci_running", at: now - 900, t0: now - 780, t1: now - 480, from: "ci_queued", to: "working"}, skewed = ctx(ciEnd, {}, [seen]), work = {state: "working", at: now - 500, t0: now - 380, t1: now - 330};
    return {
      retry: runs([go(500), says(410, "fail"), done(400), go(390), says(360, "pass"), done(350)]),
      other: runs([go(500, "a1"), done(400, "a1"), says(380, "fail", "b2")]),
      own: runs([go(500), says(420, "fail"), done(400)], {verify: {verdict: "pass", ts: now - 410, sha: "a1ffffff", grade: {average: 4.2}, summary: "all good"}}),
      again: runs([go(500), says(420, "fail"), done(400)], {verify: {verdict: "fail", ts: now - 410, sha: "a1", grade: {average: 3}, summary: "still broken"}}),
      accepted: [runs([go(500), says(420, "fail"), done(400)], {verify: {verdict: "pass", accepted: {was: "fail"}, ts: now - 420, sha: "a1", summary: "failed why"}}), runs([go(500), done(400)], {verify: {verdict: "pass", accepted: {was: "fail"}, ts: now - 420, sha: "a1", summary: "broken"}})],
      nosha: runs([go(500, ""), done(400, ""), says(380, "fail", "")]),
      second: runs([go(500), says(400, "fail"), done(400), go(400), done(300)], {verify: {verdict: "fail", ts: now - 400, sha: "a1", summary: "failed why"}}),
      unlogged: runs([go(500), says(400, "fail"), done(400), go(400, "b2"), done(300, "b2")], {verify: {verdict: "pass", ts: now - 400, sha: "b2", summary: "ok now"}}),
      held: runs([{...go(500), detail: "Prove it"}, {...go(400), ok: false, detail: "waits for you to trust the folder"}]),
      ahead: runs([go(100), says(-1, "fail"), done(-1)]),
      paused: (c => fsTipRun({...c.spans[0], run: c.sp.runs[0]}, c).status[2])(ctx([go(500), done(400)], {}, [{state: "working", at: now - 500, t0: now - 620, t1: now - 520, to: "ci"}])),
      capped: ["ci", "agent"].map(own => fsSpans([{...st(300, "3.1 ci_green/" + own, "3.1 ci_green/agent"), secs: 100}, st(200, "3.1 ci_green/agent", "3.1 ci_green/ci"), st(100, "3.1 ci_green/ci", "3.1 ci_green/agent")], now).stages[0].agentAt.map(t => now - t)),
      older: runs([go(500), says(420, "fail"), done(400)], {verify: {verdict: "pass", ts: now - 450, sha: "a1", summary: "stale"}}),
      ends: [ends(ciEnd, {state: "closed"}), ends(ciEnd, {state: "merged"}), ends([ciEnd[0], st(300, "3.1 ci_green/ci", "done/done")], {state: "merged"})],
      moved: runs([go(500, "a1"), says(420, "pass", "b2"), done(400, "a1")]),
      waited: [late, again].map(c => fsTipRun(c.sp.runs[0], c).rows.find(r => r[0] === "Waited")[1]),
      flow: (t => [t.title, t.status[2], t.took, Object.fromEntries(t.rows.filter(r => r[1]))])(fsTipFlow(seen, ctx([ciEnd[0], st(600, "3.1 ci_green/ci", "3.1 ci_green/agent"), st(590, "3.1 ci_green/agent", "3.3 no_conflicts/agent")], {}, [seen]))),
      flowHeld: (c => fsTipFlow(c.spans[0], c))(ctx([{ts: now - 890, kind: "full_send", state: "sibling", summary: "Waiting on sibling · conflict with #566", sha: "a1", target: "main", ok: true}], {}, [{...seen, state: "sibling", from: "working"}])),
      ask: (t => [t.title, t.when.slice(0, 5), t.text, t.rows[0][1]])(fsTipAsk({...skewed, p: {...p, asked: true, why: "Merge it now?", step: "ci_green"}})),
      ci: fsTipStage(skewed.sp.stages[0], skewed).rows.find(r => r[0] === "CI")[1],
      run: fsRunAt(fsSpans([go(500), done(400)], now), work)?.e.agent,
      live: fsLive({t1: now - .5, end: {}}, now),
    };
  });
  assert.deepEqual(got.retry, [["Failed", "failed why"], ["Passed", "passed why"]], "a retry's verdict on the run before it");
  assert.deepEqual(got.other, [["Finished", ""]], "another commit's verdict");
  assert.deepEqual(got.own, [["Passed", "all good"]], "a newer verdict that never reached the log");
  assert.deepEqual(got.older, [["Failed", "failed why"]]);
  assert.deepEqual(got.again, [["Failed", "still broken"]], "a newer fail hidden by an older one");
  assert.deepEqual(got.accepted, [[["Failed", "failed why"]], [["Failed", "broken"]]], "a fail you accepted later reads as the verifier's pass");
  assert.deepEqual(got.nosha, [["Finished", ""]], "a verdict on no commit, after the run");
  assert.deepEqual(got.second, [["Failed", "failed why"], ["Finished", ""]], "a verdict in the second the retry began");
  assert.deepEqual(got.unlogged, [["Failed", "failed why"], ["Passed", "ok now"]], "an unlogged verdict lost to another commit's in the same second");
  assert.deepEqual(got.held, [["Replaced", "Prove it"], ["Held at start", "waits for you to trust the folder"]], "a held retry's reason on the run before it");
  assert.deepEqual(got.ahead, [["Failed", "failed why"]], "a verdict lost to a host whose clock is ahead");
  assert.equal(got.paused, "Finished", "the host's clock ahead of this Mac's");
  assert.deepEqual(got.capped, [[300, 100], [400, 100]], "a log cut off inside a step");
  assert.deepEqual(got.ends, ["MR closed", "CI failed", "Passed"]);
  assert.deepEqual(got.moved, [["Passed", "passed why"]], "the head moved while the verifier ran: its verdict is still its own");
  assert.deepEqual(got.waited, ["2m for an agent", "1m for an agent"], "CI's own time counted as waiting for an agent");
  assert.deepEqual(got.flow, ["CI running", "CI failed", "5m", {From: "CI queued", To: "Working"}]);
  assert.deepEqual([got.flowHeld.title, got.flowHeld.status[2], got.flowHeld.text, got.flowHeld.rows.find(r => r[0] === "Commit")[1]], ["Sibling hold", "Ended", "conflict with #566", "a1 into main"]);
  assert.deepEqual([got.ask[0], got.ask[2], got.ask[3]], ["Waiting on you", "Merge it now?", "Chief"]);
  assert.equal(got.ci, "5m running", "the host's clock and this Mac's mixed");
  assert.equal(got.run, "claude"); assert.equal(got.live, false, "ended just now reads as still going");
});
test("full send tips: a pointer has to settle, can move onto the tip, and Escape, a press or leaving puts it away; the pin's click still works (issue 767)", async page => {
  const {s} = await swimTips(page);
  const bar = laneBar("stage", "Verify"), t = await hoverTip(page, bar);
  await page.mouse.move(t.box[0] + 30, t.box[1] + 20, {steps: 4}); await page.waitForTimeout(400);
  assert.ok(await tipOf(page), "it closed under the pointer (WCAG 1.4.13)");
  await page.mouse.move(4, 4); await page.waitForFunction(() => !document.getElementById("fstip"));
  await page.waitForTimeout(400);
  await hoverTip(page, bar);  // a refresh between the pointer leaving and the tip going
  await page.mouse.move(4, 4); await page.evaluate(s => mc.update({...s, ts: 8, scanned: 8}), s);
  assert.ok(await tipOf(page), "gone at once"); await page.waitForTimeout(500);
  assert.equal(await tipOf(page), null, "a refresh kept a tip nobody points at");
  await page.mouse.move(...t.at); await page.mouse.move(4, 4); await page.waitForTimeout(500);
  assert.equal(await tipOf(page), null, "passing over a bar opened it");
  await hoverTip(page, bar);
  await page.keyboard.press("Escape");
  assert.equal(await tipOf(page), null);
  assert.equal(await page.evaluate(() => ui.view), "fullsend", "Escape did more than close the tip");
  assert.equal(await page.locator(".fslanes").count(), 1, "Escape shut the lanes too");
  await page.mouse.move(t.at[0] - 1, t.at[1]); await page.waitForTimeout(500);
  assert.equal(await tipOf(page), null, "it came back before the pointer left the bar");
  const pin = page.locator(".fslanes button.fspin[aria-label^='Off 4']");
  await hoverTip(page, ".fslanes button.fspin[aria-label^='Off 4']");
  await pin.click();
  assert.equal(await tipOf(page), null, "a press left it over what it opened");
  assert.equal(await page.evaluate(() => document.activeElement.id), "fsoff-4", "the tip ate the pin's click");
});
test("full send tips: a refresh under a still pointer or the keys keeps the tip and its focus, with the new facts; the bar gone, so is the tip (issue 767)", async page => {
  const {s, now} = await swimTips(page);
  const el = await page.evaluate(() => [...document.querySelectorAll(".fsl[data-lane=stage] .fsbar")].sort((a, b) => a.getBoundingClientRect().left - b.getBoundingClientRect().left).pop().id);
  await hoverTip(page, "#" + el);
  const next = structuredClone(s); next.pucks[2].activity.unshift({ts: now - 5, kind: "ci", step: "ci_green", ok: false, sha: "942fd9cf879a", target: "main", summary: "lint failed", detail: "E501 in app.py"}); next.pucks[2].sig += "n";
  await page.evaluate(s => mc.update({...s, ts: 9}), next);
  const t = await tipOf(page);
  assert.ok(t, "a refresh shut the tip under a still pointer");
  assert.ok(t.events.includes("lint failed: E501 in app.py (bad)"), JSON.stringify(t.events));
  assert.equal(await page.getAttribute("#" + el, "aria-describedby"), "fstip");
  const gone = structuredClone(next); gone.pucks[2].activity = []; gone.pucks[2].sig += "g";
  await page.evaluate(s => mc.update({...s, ts: 10}), gone);
  assert.equal(await tipOf(page), null, "a tip with no bar");
});
test("full send tips: each lane is one Tab stop, the arrows move along and across, focus opens the tip, and Escape keeps the focus (issue 767)", async page => {
  await swimTips(page);
  const at = () => page.evaluate(() => [document.activeElement.closest(".fsl")?.dataset.lane, document.activeElement.id]);
  for (const lane of ["stage", "chief", "agents", "ci"]) assert.equal(await page.locator(`.fsl[data-lane=${lane}] [data-tip][tabindex="0"], .fsl[data-lane=${lane}] button:not([tabindex])`).count(), 1, lane + " isn't one Tab stop");
  await page.focus("#fsw-all"); await page.keyboard.press("Tab");
  const first = await at(); assert.equal(first[0], "stage", "Tab from the zoom didn't reach the first lane");
  let t = await tipOf(page); assert.ok(t && t.inside, "focus didn't open it");
  await page.keyboard.press("ArrowLeft");
  const left = await at(), t2 = await tipOf(page); assert.notEqual(left[1], first[1]); assert.notEqual(t2.when, t.when, "the tip didn't follow the focus");
  await page.keyboard.press("ArrowDown"); assert.notEqual((await at())[0], "stage");
  await page.keyboard.press("ArrowUp"); assert.equal((await at())[0], "stage");
  const el = await at();
  await page.keyboard.press("Escape");
  assert.equal(await tipOf(page), null); assert.deepEqual(await at(), el, "Escape dropped the keys");
  const box = await page.evaluate(() => [document.activeElement.getAttribute("role"), document.activeElement.getAttribute("aria-label"), getComputedStyle(document.activeElement).boxShadow]);
  assert.ok(box[1] && box[0] === "group" && box[2] !== "none", "a focused bar has no name or ring: " + box);
});
test("full send tips: whole on a narrow window and at its edges, over the bar when there's no room under it (issue 767)", async page => {
  for (const [width, height] of [[480, 800], [900, 700], [1300, 620]]) {
    await swimTips(page, {width, height});
    const ids = await page.$$eval(".fslanes [data-tip]", es => es.map(e => e.id));
    assert.ok(ids.length > 8);
    const bad = await page.evaluate(ids => ids.filter(id => { const el = document.getElementById(id); el.scrollIntoView({block: "nearest"}); const r = el.getBoundingClientRect(); fsTipHide(); fsTipShow(el, (r.left + r.right) / 2);
      const t = document.getElementById("fstip"), b = t.getBoundingClientRect(); return !(b.left >= 8 && b.right <= innerWidth - 8 && b.top >= 8 && b.bottom <= innerHeight - 8 && t.scrollWidth <= t.clientWidth + 1) }), ids);
    assert.deepEqual(bad, [], `cut off at ${width}×${height}`);
    await page.evaluate(() => { fsTipHide(); ui.fsPick = null });
  }
});
test("full send tips: the fleet's lanes have them, Enter opens the workspace, and a log's words stay words (issue 767)", async page => {
  const evil = "<img src=x onerror=window.__pwned=1>";
  const {s} = await swimTips(page, {edit: p => { for (const e of p.activity) if (e.kind === "ci") e.summary = evil; }});
  const last = await page.evaluate(() => [...document.querySelectorAll(".fsl[data-lane=stage] .fsbar")].sort((a, b) => a.getBoundingClientRect().left - b.getBoundingClientRect().left).pop().id);
  const t = await hoverTip(page, "#" + last);
  assert.ok(t.events.includes(evil), JSON.stringify(t.events));
  assert.equal(await page.evaluate(() => window.__pwned || document.querySelectorAll("#fstip img").length), 0);
  await page.mouse.move(4, 4);
  await page.click("#fs-close");  // unpicked: every workspace on one clock
  const f = await hoverTip(page, ".fsfl[data-fs='plan-c'] .fsbar.off");
  assert.deepEqual([f.title, f.took, f.offs[0]], ["CI", "1h 15m", "CI pending took 1h 15m, usually 10m"]);
  await page.focus(".fsfl[data-fs='plan-c'] .fslt > [tabindex='0']"); await page.keyboard.press("Enter");
  assert.equal(await page.locator(".fsl[data-lane=stage]").count(), 1, "Enter on a fleet bar didn't open its lanes");
  assert.equal(await tipOf(page), null, "the fleet's tip stayed over the lanes");
});
test("full send: with no workspace picked, every workspace is a lane on one clock, who waits on you leads, and what's off is numbered across them (issue 616)", async page => {
  const now = Math.floor(Date.now() / 1000), s = fsSnap(), p = s.pucks[2], q = "Push the local branch, or reset it to the MR?";
  Object.assign(p, {steps: ["mr_open", "ci_green", "no_conflicts", "verified", "merge"], step: "ci_green", step_index: 1, full_send_since: now - 19 * 3600, activity: swimLog(now),
    mr: {iid: 563, ref: "#563", title: "Helpers", web_url: "https://example.invalid/pr/563"}});
  s.pucks.push({...puck("plan-d", "Delta", "needs"), full_send: true, full_send_since: now - 3600, sig: "plan-d",
    agent: {...p.agent, state: "waiting", since: (now - 12 * 60) * 1000, last: "", asking: {agent: "claude", kind: "question", text: q, cmd: ""}}, activity: [{ts: now - 600, kind: "stage", summary: "(new) → 3.1 ci_green/ci", step: "ci_green"}]});
  s.pucks.push({...puck("plan-e", "Epsilon", "working"), state: "needs", why: "Chief pinged you about the release note", full_send: true, full_send_since: now - 3600, sig: "plan-e", activity: []}); s.pucks.at(-1).agent = {...s.pucks.at(-1).agent, state: "idle"};  // needs you with no agent asking: as the rows above count it
  p.agent = {...p.agent, state: "working", type: "claude", since: (now - 300) * 1000};
  await resizeTo(page, 1300, 1000);
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  assert.match(await page.textContent(".fsfask"), /plan-d is waiting on you: Push the local branch/, "the banner doesn't say who waits and on what");
  assert.equal(await page.textContent(".fsfask .fsfwait"), "waited 12m", "the banner doesn't say how long it waited");
  assert.deepEqual(await page.$$eval(".fsfleet .fsfh", es => es.map(e => e.textContent)), ["Needs you", "Off"]);
  assert.deepEqual(await page.$$eval(".fsfl[data-fs]", es => es.map(e => e.dataset.fs)), ["plan-d", "plan-e", "plan-c"], "who waits on you doesn't lead");
  assert.equal(await page.textContent(".fsfl[data-fs='plan-d'] .fsfnow"), "Asked you 12m ago");
  assert.equal(await page.textContent(".fsfl[data-fs='plan-e'] .fsfnow"), "Asked you");
  assert.equal(await page.textContent(".fsfl[data-fs='plan-c'] .fsfnow"), "Claude Code · 5m", "Now doesn't say who works on it and for how long");
  assert.match(await page.textContent(".fsfask"), / · \+1 more waiting/);
  assert.match(await page.textContent("#fs-fsum"), /^2 need you · 5 off in 1 workspace · 1 agent working · 0 waiting for the test Mac · \d+ moves in 6h$/);
  assert.equal(await page.getAttribute("#fsfw-6h", "aria-pressed"), "true", "the window isn't 6h by default");
  assert.deepEqual(await page.$$eval(".fsoff b", es => es.map(e => e.textContent)), ["Sent Claude Code, not Antigravity", "Sent Claude Code, not Antigravity",
    "Back to Conflicts 2× in 6h", "CI pending took 1h 15m, usually 10m", "Waiting for test Mac flipped 4 times in 3m"], "the fleet's cards aren't the workspace's own, worst first");
  assert.match(await page.textContent("#fsoff-1"), /plan-c · /, "a card doesn't name its workspace");
  assert.deepEqual((await page.$$eval(".fsfl[data-fs='plan-c'] .fspin", es => es.map(e => +e.textContent))).sort(), [1, 2, 3, 4, 5], "a card has no pin in its lane");
  assert.equal(await page.$$eval(".fsfl[data-fs='plan-c'] .fspin", es => { const rs = es.map(e => e.getBoundingClientRect());
    return rs.filter((a, i) => rs.some((b, j) => j > i && a.left < b.right - 1 && b.left < a.right - 1)).length }), 0, "two pins lie on each other");
  assert.equal(await page.locator(".fsfl[data-fs='plan-c'] .fslt > .fspin").count(), 0, "a pin floats over the bars instead of riding in one");
  await page.click("#fsfw-1h");
  assert.equal(await page.getAttribute("#fsfw-1h", "aria-pressed"), "true");
  assert.match(await page.textContent("#fs-fsum"), / · 2 off in 1 workspace · .* in 1h$/, "the window doesn't narrow what's off");
  await page.click("#fsfw-6h");
  await page.click("#fsoff-1 button");
  assert.equal(await page.textContent(".fslog h3"), "plan-c", "a card doesn't open its workspace");
  await page.click("#fs-close");
  await page.click(".fsfl[data-fs='plan-c'] .fslt");  // the lane itself, not only the name
  assert.equal(await page.textContent(".fslog h3"), "plan-c");
  await page.click("#fs-close");
  await page.focus(".fsfl[data-fs='plan-d'] .fsfn"); await page.keyboard.press("Enter");
  assert.equal(await page.textContent(".fslog h3"), "plan-d", "Enter on a lane didn't open it");
  await page.click("#fs-close");
  await page.click("#fsf-more");
  assert.equal(await page.evaluate(() => ui.fsSel), "plan-e", "+N more waiting link didn't select the next waiting workspace");
  await page.click("#fs-close");
  await page.click("#fsf-answer");  // issue 616: Answer… opens the answer sheet (same box as the workspace log) and hides the banner while open
  assert.equal(await page.evaluate(() => ui.answering), "plan-d", "Answer… didn't open the answer sheet for the longest-waiting ask");
  assert.equal(await page.locator(".fsfask").count(), 0, "the banner stayed visible while the answer box is open");
  assert.match(await page.textContent(".sheet .abox"), /Push the local branch/, "Answer… didn't open the same answer box");
  await page.keyboard.press("Escape");
  assert.equal(await page.locator(".fsfask").count(), 1, "closing the answer sheet didn't bring the banner back");
  assert.deepEqual(page._errs, []);
});
test("full send: fleet cap, longest-waiting banner + wait time, slow running steps, card scroll-to-card, and fleet scroll on return (issue 616)", async page => {
  const now = Math.floor(Date.now() / 1000), s = fsSnap(), p = s.pucks[2];
  s.max_concurrent_agents = 4;
  Object.assign(p, {steps: ["mr_open", "ci_green", "no_conflicts", "verified", "merge"], step: "ci_green", step_index: 1, full_send_since: now - 19 * 3600, activity: swimLog(now),
    mr: {iid: 563, ref: "#563", title: "Helpers", web_url: "https://example.invalid/pr/563"}});
  p.agent = {...p.agent, state: "working", type: "claude", since: (now - 300) * 1000};
  // Three waiting workspaces: a crash (lower rank, with stale old 'ask the user' before later work), a recent ask (10m), and an older ask (42m) added last (with open ci_green/ci >2h: must NOT double-flag as slow while asking)
  s.pucks.push({...puck("crash-z", "Crashed", "idle"), state: "crashed", full_send: true, full_send_since: now - 7200, sig: "crash-z",
    activity: [{ts: now - 5400, kind: "stage", summary: "(new) → 3.1 ci_green/me", step: "ci_green"}, {ts: now - 12 * 3600, kind: "decided", summary: "Chief answered: ask the user"}]});
  s.pucks.push({...puck("ask-short", "Short wait", "needs"), full_send: true, full_send_since: now - 3600, sig: "ask-short",
    agent: {...p.agent, state: "waiting", since: (now - 600) * 1000, asking: {agent: "claude", kind: "question", text: "Keep the flag?", cmd: ""}}, activity: []});
  s.pucks.push({...puck("ask-long", "Long wait", "needs"), full_send: true, full_send_since: now - 3600, sig: "ask-long",
    agent: {...p.agent, state: "waiting", since: (now - 42 * 60) * 1000, asking: {agent: "claude", kind: "question", text: "Rebase onto main?", cmd: ""}},
    activity: [{ts: now - 160 * 60, kind: "stage", summary: "3.0 mr_open/agent → 3.1 ci_green/ci", step: "ci_green"}]});
  // Slow running (open) CI step (2h 40m > 5x 10m median and +1h over) MUST flag; an open step waiting on `me` for 2h 40m MUST NOT flag; a merged workspace MUST NOT flag
  s.pucks.push({...puck("slow-run", "Slow CI", "working"), full_send: true, full_send_since: now - 4 * 3600, sig: "slow-run", step: "ci_green",
    agent: {...p.agent, state: "idle"}, activity: [{ts: now - 160 * 60, kind: "stage", summary: "3.0 mr_open/agent → 3.1 ci_green/ci", step: "ci_green"}]});
  s.pucks.push({...puck("wait-me", "Wait on me", "working"), full_send: true, full_send_since: now - 4 * 3600, sig: "wait-me", step: "ci_green",
    agent: {...p.agent, state: "idle"}, activity: [{ts: now - 160 * 60, kind: "stage", summary: "3.0 mr_open/agent → 3.1 ci_green/me", step: "ci_green"}]});
  s.pucks.push({...puck("done-late", "Merged", "done"), state: "done", full_send: true, full_send_since: now - 4 * 3600, sig: "done-late", step: "merge",
    agent: {...p.agent, state: "idle"}, activity: [{ts: now - 10 * 60, kind: "merge", summary: "Merged #99"}, {ts: now - 160 * 60, kind: "stage", summary: "3.0 mr_open/agent → 3.9 merge/greenlight", step: "merge"}]});
  // Extra workspaces so the fleet panel overflows and scrolls
  for (let k = 0; k < 10; k++) s.pucks.push({...puck("extra-" + k, "Extra " + k, "working"), full_send: true, full_send_since: now - 3600, sig: "extra-" + k,
    agent: {...p.agent, state: "idle"}, activity: [{ts: now - 600, kind: "stage", summary: "(new) → 3.1 ci_green/ci", step: "ci_green"}]});
  await resizeTo(page, 1300, 620);
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  // 1. Agent cap in summary line
  assert.match(await page.textContent("#fs-fsum"), / · 1 of 4 agents working · /, "max_concurrent_agents cap missing from summary line");
  assert.equal(await page.locator("#fs-fover").count(), 0, "under the cap reads as over it");
  await page.evaluate(s => { mc.update({...s, max_concurrent_agents: 0}) }, s);  // two hosts or a manual start can run past the cap: the line says so, in the needs colour
  assert.match(await page.textContent("#fs-fsum"), / · 1 of 0 agents working · /);
  const over = await page.$eval("#fs-fover", e => ({t: e.textContent, title: e.title, c: getComputedStyle(e).color, base: getComputedStyle(e.parentElement).color}));
  assert.deepEqual([over.t, over.title], ["1 of 0 agents working", "1 over the cap of 0: a second host or a manual start runs past it"]);
  assert.notEqual(over.c, over.base, "over the cap isn't styled apart from the line");
  await page.evaluate(s => { mc.update(s) }, s);
  // 2. Longest-waiting ask leads banner (ahead of crash and shorter wait), with wait time in needs foreground
  assert.match(await page.textContent(".fsfask"), /ask-long is waiting on you: Rebase onto main\?/, "longest-waiting ask didn't lead banner");
  assert.equal(await page.textContent(".fsfask .fsfwait"), "waited 42m", "banner wait time missing");
  assert.equal(await page.textContent("#fsf-more"), "+2 more waiting");
  assert.equal(await page.textContent(".fsfl[data-fs='ask-long'] .fsfnow"), "Asked you 42m ago");
  assert.equal(await page.textContent(".fsfl[data-fs='ask-short'] .fsfnow"), "Asked you 10m ago");
  assert.equal(await page.textContent(".fsfl[data-fs='crash-z'] .fsfnow"), "Asked you 1h 30m ago", "stale decided/ask before stage move must not override current wait");
  assert.equal(await page.locator(".fsfl[data-fs='ask-long'] .fspin").count(), 0, "asking workspace must not double-flag open step as slow");
  assert.deepEqual((await page.$$eval(".fsfl[data-fs]", es => es.map(e => e.dataset.fs))).slice(0, 3), ["ask-long", "ask-short", "crash-z"], "Needs you group order wrong");
  // 3. Slow running step flags `slow-run` under Off, while `wait-me` stays in Moving and `done-late` stays in Done
  const offTitles = await page.$$eval(".fsoff b", es => es.map(e => e.textContent));
  assert.ok(offTitles.some(t => /^CI pending taking 2h 40m, usually 10m$/.test(t)), "slow running step not flagged: " + offTitles.join("; "));
  const slowCardText = await page.$$eval(".fsoff", es => es.map(e => e.textContent).find(t => t.includes("slow-run")));
  assert.ok(slowCardText && /Since /.test(slowCardText), "slow running step card missing 'Since ...' evidence");
  assert.equal(await page.locator(".fsfl[data-fs='wait-me'] .fspin").count(), 0, "open step waiting on me must not flag as slow");
  assert.equal(await page.locator(".fsfl[data-fs='done-late'] .fspin").count(), 0, "merged workspace must not flag as slow");
  // 4. Fleet scroll kept on return (both #fs-close and Escape), AND card click scrolls to its matching card (widening window if needed)
  // Also add an older off hit (4h ago, outside workspace's 2h 30m default window) to verify window widening + >6 cards "+N more" link
  s.pucks.push({...puck("old-off", "Older off", "working"), full_send: true, full_send_since: now - 6 * 3600, sig: "old-off", step: "ci_green",
    agent: {...p.agent, state: "idle"}, activity: [
      {ts: now - 4 * 3600, kind: "dispatch", step: "no_conflicts", agent: "claude", summary: "Dispatched claude", detail: "[codex out of tokens: dispatch with agy]"},
      {ts: now - 5 * 3600, kind: "stage", summary: "(new) → 1.0 mr_open/agent", step: "mr_open"},
      {ts: now - 10 * 60, kind: "decided", summary: "Kept watching MR"}]});  // recent move keeps workspace default at 2h 30m unless widened
  await page.evaluate(s => mc.update({...s, ts: s.ts + 1}), s);
  assert.match(await page.textContent("#fsf-more-off"), /^\+1 more$/, "7th off card didn't render +1 more link");
  // Click the 4h-old off card on `old-off` (outside workspace's 2h 30m default window): must widen window to 6h and focus the card
  const oldOffId = await page.$$eval(".fsoff", es => es.find(e => e.textContent.includes("old-off"))?.id);
  assert.ok(oldOffId, "couldn't find 4h-old off card");
  await page.locator("#" + oldOffId).scrollIntoViewIfNeeded();
  const cardScroll = await page.$eval("#fslog-b", e => e.scrollTop);
  assert.ok(cardScroll > 50, "fleet panel didn't scroll to the off cards");
  await page.click("#" + oldOffId);  // clicking the card itself, not just its button
  assert.equal(await page.textContent(".fslog h3"), "old-off");
  assert.equal(await page.getAttribute("#fsw-6h", "aria-pressed"), "true", "clicking a 4h-old card didn't widen workspace window to 6h");
  assert.match(await page.evaluate(() => document.activeElement?.textContent || ""), /Sent Claude Code, not Antigravity/, "card click didn't focus and scroll to the same card");
  await page.click("#fsf-agents");  // change workspace filter before closing: fleet scroll must still come back
  await page.click("#fs-close");
  assert.equal(await page.textContent(".fslog h3"), "Chief's moves");
  assert.equal(await page.$eval("#fslog-b", e => e.scrollTop), cardScroll, "closing workspace lanes didn't return to the same fleet scroll");
  // Opening another workspace after an old card click must keep its normal 2h default, not inherit 6h
  await page.click(".fsrow[data-fs='plan-c']");
  assert.equal(await page.getAttribute("#fsw-2h", "aria-pressed"), "true", "card-click window widening leaked into subsequent workspace");
  await page.click("#fs-close");
  assert.equal(await page.$eval("#fslog-b", e => e.scrollTop), cardScroll, "fleet scroll lost after opening another workspace");
  // Clicking "+1 more" opens the hidden 7th card's workspace and focuses its card, and Escape returns to the same fleet scroll
  await page.locator("#fsf-more-off").scrollIntoViewIfNeeded();
  const moreScroll = await page.$eval("#fslog-b", e => e.scrollTop);
  await page.click("#fsf-more-off");
  assert.equal(await page.textContent(".fslog h3"), "plan-c", "+1 more didn't open the first hidden card's workspace");
  assert.match(await page.evaluate(() => document.activeElement?.textContent || ""), /Waiting for test Mac flipped/, "+1 more didn't scroll to the hidden card");
  await page.keyboard.press("Escape");
  assert.equal(await page.textContent(".fslog h3"), "Chief's moves");
  assert.equal(await page.$eval("#fslog-b", e => e.scrollTop), moreScroll, "Escape didn't return to the same fleet scroll");
  assert.deepEqual(page._errs, []);
});
test("full send: Chief's moves sit in a panel along the bottom that folds to its header bar, kept across a refresh and a reload", async page => {
  const now = Math.floor(Date.now() / 1000), s = fsSnap();
  s.pucks[2].activity = Array.from({length: 12}, (_, k) => ({ts: now - 60 * k, kind: "decided", summary: `Move ${k}`}));
  for (let k = 0; k < 12; k++) s.pucks.push({...puck("lane-" + k, "Lane " + k, "working"), full_send: true, full_send_since: now - 3600, sig: "lane-" + k,
    activity: [{ts: now - 60 * k, kind: "decided", summary: `Move ${k}`}]});  // a lane each: the fleet lanes run past the panel, so it scrolls
  // A pending resize can replace the toggle between mouse down and mouse up in WebKit.
  await resizeTo(page, 1300, 560);
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  const box = (sel, pg = page) => pg.evaluate(q => { const r = document.querySelector(q)?.getBoundingClientRect(); return r && {x: r.x, y: r.y, width: r.width, height: r.height} }, sel);  // in one go: a resize re-renders 60 ms later, and a locator box can land between
  const [v, m, l] = [await box(".fsv"), await box(".fsmain"), await box(".fslog")];
  assert.ok(Math.abs(l.width - v.width) < 1 && Math.abs(m.width - v.width) < 1, "the rows and the log don't each take the whole width");
  assert.ok(l.y >= m.y + m.height - 1 && Math.abs(l.y + l.height - (v.y + v.height)) < 1, "the log isn't along the bottom");
  const tog = "#fs-logtog";
  assert.equal(await page.getAttribute(tog, "aria-expanded"), "true", "open by default");
  assert.equal(await page.getAttribute(tog, "aria-controls"), "fslog-b");
  assert.ok(await page.evaluate(() => document.querySelector(".fspb").clientHeight) > 40, "the open log has no room");
  await page.evaluate(() => { document.querySelector(".fspb").scrollTop = 60 });
  await page.click(tog);  // fold it
  assert.equal(await page.getAttribute(tog, "aria-expanded"), "false", "click did not fold the log");
  assert.ok(await page.locator("#fslog-b").isHidden(), "folded, the body still shows");
  assert.equal(await page.evaluate(() => localStorage.getItem("fsLog")), "0");
  const shut = await box(".fslog");
  assert.ok(shut.height <= 48, `folded, it's more than its header bar (${shut.height}px)`);
  assert.ok((await box(".fsmain")).height > m.height + 100, "the rows didn't take the room the log gave up");
  assert.equal(await page.textContent(".fslog h3"), "Chief's moves", "folded, the header bar lost its title");
  await page.evaluate(s => mc.update({...s, ts: 9, pucks: s.pucks.map(p => ({...p, sig: p.sig + "x"}))}), s);  // a refresh while folded
  assert.equal(await page.getAttribute(tog, "aria-expanded"), "false", "a refresh opened it");
  assert.ok(await page.locator("#fslog-b").isHidden());
  await page.focus(tog); await page.keyboard.press("Enter");  // the keyboard opens it again, at the place it was folded
  assert.equal(await page.getAttribute(tog, "aria-expanded"), "true");
  assert.equal(await page.evaluate(() => document.activeElement.id), "fs-logtog", "the toggle lost the keys");
  assert.equal(await page.evaluate(() => localStorage.getItem("fsLog")), "");
  assert.equal(await page.evaluate(() => document.querySelector(".fspb").scrollTop), 60, "opening it lost the log's place");
  await page.evaluate(() => { document.querySelector(".fspb").scrollTop = 30 });
  await page.evaluate(s => mc.update({...s, ts: 10, pucks: s.pucks.map(p => ({...p, sig: p.sig + "y"}))}), s);  // a refresh while open
  assert.equal(await page.evaluate(() => document.querySelector(".fspb").scrollTop), 30, "a refresh lost the open log's place");
  await page.keyboard.press(" ");  // Space folds it, and the keys stay on the toggle
  assert.equal(await page.getAttribute(tog, "aria-expanded"), "false", "Space did not fold the log");
  assert.equal(await page.evaluate(() => document.activeElement.id), "fs-logtog");
  const p2 = await boot(page.context().browser(), {view: "fullsend", fsLog: "0"});  // a reload keeps it folded
  try {
    await p2.evaluate(s => mc.update(s), s);
    assert.equal(await p2.getAttribute(tog, "aria-expanded"), "false", "a reload opened it");
    assert.ok(await p2.locator("#fslog-b").isHidden());
    await p2.click(".fsrow[data-fs='plan-c']");  // a row opens its log, folded or not
    assert.equal(await p2.textContent(".fslog h3"), "plan-c");
    assert.equal(await p2.getAttribute(tog, "aria-expanded"), "true", "picking a row left its log folded");
    assert.equal(await p2.evaluate(() => localStorage.getItem("fsLog")), "");
    await resizeTo(p2, 1280, 520);  // the app's shortest window: a picked log's stats and filter scroll with it, never starving it
    await p2.evaluate(([s, w]) => mc.update({...s, ts: w}), [s, 520]);
    assert.ok(await p2.evaluate(() => document.querySelector(".fspb").clientHeight) >= 160, "the picked log has no room for its entries");
    assert.equal(await p2.locator(".fspb .fsstat .fsfilt").count(), 1, "the stats and filter sit above the log's scroll");
    const pbBox = await box(".fspb", p2); await p2.mouse.move(pbBox.x + pbBox.width / 2, pbBox.y + pbBox.height / 2);
    for (let i = 0; i < 40 && await p2.evaluate(() => { const pb = document.querySelector(".fspb"); return pb.scrollTop + pb.clientHeight < pb.scrollHeight - 1 }); i++) {
      await p2.mouse.wheel(0, 120); await p2.waitForTimeout(30);  // the user's wheel, down to the oldest move
    }
    assert.ok(await p2.evaluate(() => { const pb = document.querySelector(".fspb"), b = pb.getBoundingClientRect(), l = [...document.querySelectorAll(".fspb .fse")].pop().getBoundingClientRect(); return pb.scrollTop > 0 && l.bottom <= b.bottom + 1 && l.top >= b.top }), "the wheel can't reach the oldest move");
    const wheeled = await p2.evaluate(() => new Promise((r, j) => {  // once the wheel's scroll has landed: WebKit can still be a pixel short of the bottom here, and folding keeps the landed place (#451)
      const pb = document.querySelector(".fspb"), t0 = performance.now(); let last = pb.scrollTop, since = t0, frames = 0;  // still for 3 frames and 100 ms: a starved runner's 100 ms can hold no frame
      const f = () => { const t = pb.scrollTop, now = performance.now(); if (t !== last) { last = t; since = now; frames = 0 } else frames++;
        if (frames >= 3 && now - since >= 100) r(t); else if (now - t0 > 5000) j(new Error(`the wheel's scroll never settled (at ${t})`)); else requestAnimationFrame(f) };
      requestAnimationFrame(f);
    }));
    await p2.click(tog); await p2.click(tog);  // fold and open it again by mouse: back where the wheel left it
    assert.equal(await p2.evaluate(() => document.querySelector(".fspb").scrollTop), wheeled, "folding lost the wheel's place");
    await p2.evaluate(([s, w]) => mc.update({...s, ts: w, pucks: s.pucks.map(p => ({...p, sig: p.sig + "w"}))}), [s, 521]);
    assert.equal(await p2.evaluate(() => document.querySelector(".fspb").scrollTop), wheeled, "a refresh lost the wheel's place");
    await p2.hover(".fstog span"); assert.equal(await p2.getAttribute(tog, "title"), "plan-c · Hide the log");
    assert.equal(await p2.evaluate(() => document.querySelector(".fstog span").title), "", "the name's own tooltip hides the toggle's");
    await p2.click(tog); assert.equal(await p2.getAttribute(tog, "title"), "plan-c · Show the log", "folded, its tooltip still says Hide");
    await p2.click("#fs-close"); await p2.click(".fsrow[data-fs='plan-c']");  // folded, closed and picked again: its log from the top
    assert.equal(await p2.getAttribute(tog, "aria-expanded"), "true");
    assert.equal(await p2.evaluate(() => document.querySelector(".fspb").scrollTop), 0, "a pick reopened its log at the place kept through the fold");
    for (const w of [700, 480]) {  // narrow windows: still along the bottom, nothing runs past the edge
      await resizeTo(p2, w, 640); await p2.evaluate(([s, w]) => mc.update({...s, ts: w}), [s, w]);
      const [v2, l2] = [await box(".fsv", p2), await box(".fslog", p2)];
      assert.ok(Math.abs(l2.width - v2.width) < 1 && Math.abs(l2.y + l2.height - (v2.y + v2.height)) < 1, `at ${w}px the log isn't along the bottom`);
      assert.ok(await p2.evaluate(() => [".fsv", ".fslog", ".fsph"].every(q => { const e = document.querySelector(q); return e.scrollWidth <= e.clientWidth })), `at ${w}px it runs past the edge`);
    }
    const long = "plan-c-" + "really-long-workspace-name-".repeat(5);  // a long name at the narrowest, both rails out: its header cuts it, the actions stay in
    await p2.evaluate(([s, n]) => mc.update({...s, ts: 600, pucks: [...s.pucks.map(p => p.name === "plan-c" ? {...p, name: n, sig: p.sig + "n"} : p), {...s.pucks[1], name: "parked-one", hidden: true, sig: "parked"}]}), [s, long]);
    assert.ok(await p2.evaluate(() => document.body.matches(".hasdock.haspark")), "the rails aren't both out");
    await p2.click(`.fsrow[data-fs='${long}']`);
    assert.equal(await p2.textContent(".fslog h3"), long);
    assert.ok(await p2.evaluate(() => { const ph = document.querySelector(".fsph"), b = ph.getBoundingClientRect(), t = document.querySelector(".fstog span");
      return ph.scrollWidth <= ph.clientWidth && t.scrollWidth > t.clientWidth && ["#fs-pret", "#fs-close"].every(q => document.querySelector(q).getBoundingClientRect().right <= b.right + 1) }), "a long name pushes the log's header past its edge, or isn't cut");
    assert.equal(await p2.$eval(".fstog .ic", e => e.getBoundingClientRect().width), 16, "a long name squeezes its icon");
    await p2.click("#fs-close");  // a real click at its centre: not under the dock, not squeezed
    assert.equal(await p2.textContent(".fslog h3"), "Chief's moves", "the close button can't be clicked beside a long name");
    assert.deepEqual(p2._errs, []);
  } finally { await p2.close() }
});
test("full send: the log's top edge drags to resize it, by pointer and keys, bounded, kept across a refresh mid-drag, a fold and a reload", async page => {
  const now = Math.floor(Date.now() / 1000), s = fsSnap();
  s.pucks[2].activity = Array.from({length: 12}, (_, k) => ({ts: now - 60 * k, kind: "decided", summary: `Move ${k}`}));
  for (let k = 0; k < 12; k++) s.pucks.push({...puck("lane-" + k, "Lane " + k, "working"), full_send: true, full_send_since: now - 3600, sig: "lane-" + k,
    activity: [{ts: now - 60 * k, kind: "decided", summary: `Move ${k}`}]});  // a lane each: the fleet lanes run past the panel, so it scrolls
  await page.setViewportSize({width: 1300, height: 900});
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  const geo = (pg = page) => pg.evaluate(() => { const r = q => document.querySelector(q).getBoundingClientRect();
    return {log: r(".fslog").height, top: r(".fslog").top, rows: r(".fsmain").height, view: r(".fsv").height, grip: r("#fs-grip"), pb: document.querySelector(".fspb").scrollTop} });
  const g0 = await geo();
  assert.equal(await page.$eval("#fs-grip", e => getComputedStyle(e).cursor), "row-resize", "no resize cursor on the handle");
  assert.equal(await page.getAttribute("#fs-grip", "role"), "separator");
  const y = g0.grip.y + g0.grip.height / 2, x = g0.grip.x + g0.grip.width / 2;
  assert.ok(Math.abs(y - g0.top) <= 3, "the handle isn't on the log's top edge");
  await page.mouse.move(x, y); await page.mouse.down(); await page.mouse.move(x, y + 1); await page.mouse.move(x, y); await page.mouse.up();  // a jitter, not a drag
  assert.equal(await page.evaluate(() => localStorage.getItem("fsLogH")), null, "a 1px jitter pinned the default height");
  await page.mouse.move(x, y); await page.mouse.down();
  await page.mouse.move(x, y - 60, {steps: 4});
  assert.ok(Math.abs((await geo()).log - (g0.log + 60)) <= 1, "dragging up didn't make the log taller");
  await page.evaluate(s => mc.update({...s, ts: 5, pucks: s.pucks.map(p => ({...p, sig: p.sig + "d"}))}), s);  // a refresh mid-drag rebuilds the panel
  assert.ok(Math.abs((await geo()).log - (g0.log + 60)) <= 1, "a refresh mid-drag reset the height");
  await page.mouse.move(x, y - 100, {steps: 4});
  assert.ok(Math.abs((await geo()).log - (g0.log + 100)) <= 1, "a refresh mid-drag dropped the drag");
  await page.mouse.move(x, -400, {steps: 4});  // past the top: the rows above keep their least
  let g = await geo(); assert.ok(g.rows >= 159 && g.view - g.log >= 159, `the rows were squeezed away (${g.rows}px)`);
  await page.mouse.move(x, 2000, {steps: 4});  // past the bottom: the log keeps its least
  g = await geo(); assert.ok(g.log >= 119 && g.log < 130, `the log was squeezed away (${g.log}px)`);
  await page.mouse.move(x, y - 40, {steps: 4}); await page.mouse.up();
  const chosen = (await geo()).log;
  assert.ok(Math.abs(chosen - (g0.log + 40)) <= 1);
  await page.mouse.move(x, y + 200);  // released: moving no longer resizes
  assert.equal((await geo()).log, chosen, "the drag outlived the release");
  assert.equal(await page.evaluate(() => document.body.classList.contains("fsrsz")), false);
  assert.equal(Number(await page.evaluate(() => localStorage.getItem("fsLogH"))), Math.round(chosen));
  await page.focus("#fs-grip"); await page.keyboard.press("ArrowUp"); await page.keyboard.press("ArrowUp");  // the keyboard
  assert.ok(Math.abs((await geo()).log - (chosen + 32)) <= 1, "↑ didn't make it taller");
  await page.keyboard.press("ArrowDown");
  const keyed = (await geo()).log; assert.ok(Math.abs(keyed - (chosen + 16)) <= 1, "↓ didn't make it shorter");
  assert.equal(await page.evaluate(() => document.activeElement.id), "fs-grip", "the arrows moved the keys off the handle");
  assert.equal(Number(await page.getAttribute("#fs-grip", "aria-valuenow")), Math.round(keyed));
  await page.evaluate(s => mc.update({...s, ts: 6, pucks: s.pucks.map(p => ({...p, sig: p.sig + "k"}))}), s);
  assert.equal(await page.evaluate(() => document.activeElement.id), "fs-grip", "a refresh dropped the handle's keys");
  assert.equal((await geo()).log, keyed, "a refresh reset the height");
  await page.evaluate(() => { document.querySelector(".fspb").scrollTop = 50 });
  await page.click("#fs-logtog");  // folded: the header bar alone, and no handle
  assert.ok((await page.evaluate(() => document.querySelector(".fslog").getBoundingClientRect().height)) <= 48, "folded, it kept the chosen height");
  assert.ok(await page.locator("#fs-grip").isHidden(), "folded, the handle still shows");
  await page.click("#fs-logtog");
  g = await geo(); assert.equal(g.log, keyed, "unfolding lost the chosen height"); assert.equal(g.pb, 50, "unfolding lost the log's place");
  await page.evaluate(() => { window.__rz = new Promise(r => addEventListener("resize", () => setTimeout(r, 61), {once: true})) });
  await page.setViewportSize({width: 1300, height: 420}); await page.evaluate(() => window.__rz);  // the window shrinks under the chosen height
  g = await geo(); assert.ok(g.rows >= 159 && g.log >= 119, `a short window squeezed one away (rows ${g.rows}px, log ${g.log}px)`);
  await page.evaluate(() => { window.__rz = new Promise(r => addEventListener("resize", () => setTimeout(r, 61), {once: true})) });
  await page.setViewportSize({width: 1300, height: 900}); await page.evaluate(() => window.__rz);
  assert.equal((await geo()).log, keyed, "growing the window back lost the chosen height");
  const p2 = await boot(page.context().browser(), {view: "fullsend", fsLogH: String(Math.round(keyed))});  // a reload keeps it
  try {
    await p2.evaluate(s => mc.update(s), s);
    assert.ok(Math.abs((await geo(p2)).log - keyed) <= 1, "a reload lost the chosen height");
    await p2.dblclick("#fs-grip");  // double-click: the default again, and a refresh keeps it
    await p2.evaluate(s => mc.update({...s, ts: 8, pucks: s.pucks.map(p => ({...p, sig: p.sig + "r"}))}), s);
    assert.ok(Math.abs((await geo(p2)).log - g0.log) <= 1, "double-click didn't restore the default");
    assert.equal(await p2.evaluate(() => localStorage.getItem("fsLogH")), "");
    assert.deepEqual(p2._errs, []);
  } finally { await p2.close() }
  for (const bad of ["NaN", "Infinity", "-50"]) {  // a bad stored value: the default
    const p3 = await boot(page.context().browser(), {view: "fullsend", fsLogH: bad});
    try { await p3.evaluate(s => mc.update(s), s); assert.ok(Math.abs((await geo(p3)).log - g0.log) <= 1, `a stored ${bad} broke the default`) } finally { await p3.close() }
  }
});
test("a snapshot landing between a press and its release keeps the click; a long press doesn't hold the board", async page => {
  const s = fsSnap(), row = ".fsrow[data-fs='plan-c']";
  await page.setViewportSize({width: 1300, height: 900});
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  let n = 0;
  const frame = why => page.evaluate(([s, why, n]) => mc.update({...s, ts: s.ts + n, pucks: s.pucks.map(p => p.name === "plan-c" ? {...p, state: "working", why, action: why, sig: "press" + n} : p)}), [s, why, ++n]);
  const mark = () => page.evaluate(q => { document.querySelector(q).__pressed = true }, row), kept = () => page.evaluate(q => !!document.querySelector(q).__pressed, row);
  const says = t => page.waitForFunction(([q, t]) => document.querySelector(q).textContent.includes(t), [row, t], {timeout: 5000});
  const press = async () => { const b = await page.locator(row + " .fsws").boundingBox(); await page.mouse.move(b.x + 8, b.y + b.height / 2); await mark(); await page.mouse.down() };
  await press(); await frame("first news"); await page.evaluate(() => { mc.heartbeat({ts: 1234}); mc.bell(1, false, []); mc.decisions({pings: [], approvals: []}); mc.chat(false, 1) }); await frame("second news");  // a fresh ping's three, and two snapshots
  assert.equal(await kept(), true, "a snapshot replaced the row under the press");
  await page.evaluate(() => dispatchEvent(new PointerEvent("pointerup", {pointerId: 99})));  // another pointer's release isn't this one's
  await page.waitForTimeout(30);
  assert.equal(await kept(), true, "another pointer's release ended the press");
  await page.mouse.up();
  await page.waitForSelector("#fs-brush", {timeout: 3000});  // the click opened its log
  await says("second news");  // both came after it, in order
  await page.click("#fs-close");

  const seen = await page.evaluate(() => new Promise(done => {  // every message is taken, in the order sent; one after the release brings the owed ones first
    const at = [], ev = t => document.body.dispatchEvent(new PointerEvent(t, {pointerId: 7, button: 0, bubbles: true}));
    let bell = ui.bell; Object.defineProperty(ui, "bell", {configurable: true, enumerable: true, get: () => bell, set: v => { bell = v; at.push(v.n) }});
    ev("pointerdown"); mc.bell(3, false, []); mc.bell(5, false, []); mc.chat(false, 2); at.push("release"); ev("pointerup"); mc.bell(4, false, []); at.push("sent");
    setTimeout(() => { mc.bell(0, false, []); Object.defineProperty(ui, "bell", {configurable: true, enumerable: true, writable: true, value: bell}); done(at) }, 30);
  }));
  assert.deepEqual(seen, ["release", 3, 5, 4, "sent", 0]);

  await press(); await frame("third news");
  await page.mouse.move(650, 5); await page.mouse.up();  // let go elsewhere: no click, and the news still shows
  await says("third news");
  assert.equal(await page.locator("#fs-brush").count(), 0, "a press let go off the row clicked it");

  await press(); await frame("fourth news");  // held down: the board carries on by itself
  assert.equal(await kept(), true);
  await says("fourth news");
  await frame("fifth news");
  assert.equal(await page.evaluate(q => document.querySelector(q).textContent.includes("fifth news"), row), true, "a long press still holds the board");
  await page.mouse.up();
});
test("a window resize's redraw landing between a press and its release keeps the click", async page => {
  await page.setViewportSize({width: 1300, height: 900});
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "overview") }, SNAP);
  const b = await page.locator("#main .cell[data-name='plan-a']").boundingBox();
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2); await page.mouse.down();
  await page.setViewportSize({width: 1300, height: 880});
  await page.waitForFunction(() => press.owed.length > 0, null, {timeout: 900, polling: 20});  // its redraw is due, and held
  await page.mouse.up();
  await page.waitForFunction(() => ui.page?.name === "plan-a" && !press.owed.length, null, {timeout: 3000});  // the click opened its page
});
test("full send: a window resize under a long press keeps the click", async page => {
  await page.setViewportSize({width: 1300, height: 900});
  const s = fsSnap(); s.pucks.at(-1).agent.state = "waiting";
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  const b = await page.locator("#fsans-plan-c").boundingBox();
  await page.evaluate(() => { window.__hits = 0; addEventListener("click", e => { if (e.target.closest?.("#fsans-plan-c")) __hits++ }, true) });
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2); await page.mouse.down();
  await page.setViewportSize({width: 1300, height: 880});
  await page.waitForFunction(() => press.id == null && !press.owed.length, null, {timeout: 3000});  // past the second a press holds redraws for: the resize's has run
  await page.mouse.up();
  assert.equal(await page.evaluate(() => __hits), 1, "the resize replaced the pressed button");
});
test("refresh: a snapshot that came before the click doesn't end the refresh it asked for", async page => {
  const s = JSON.parse(JSON.stringify(SNAP)); s.scanned = s.ts - 600;
  await page.evaluate(s => { ui.rescan = 0; ui.rescanFail = 0; mc.update(s); __posts.length = 0 }, s);
  const b = await page.locator("#foot .rescan[aria-label='Refresh now']").boundingBox();
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2); await page.mouse.down();
  await page.evaluate(s => mc.update({...s, ts: s.ts + 1, scanned: s.ts - 5}), s);  // an earlier scan's
  await page.mouse.up(); await page.waitForTimeout(50);
  assert.equal(await page.evaluate(() => __posts.filter(m => m.cmd === "rescan").length), 1, "the click was lost");
  assert.ok(await page.evaluate(() => !!ui.rescan), "the earlier scan's snapshot ended the refresh");
  await page.evaluate(s => mc.update({...s, ts: s.ts + 2, scanned: s.ts}), s);
  assert.equal(await page.evaluate(() => ui.rescan), 0, "its own scan's snapshot didn't end it");
});
test("full send: a confidence save confirmed under the next one's press stands when that next save fails", async page => {
  await page.setViewportSize({width: 1300, height: 900});
  await page.evaluate(s => { mc.update({...s, full_send: {...s.full_send, min_confidence: 0.75}}); mc.paletteAction("view", "fullsend"); __posts.length = 0 }, fsSnap());
  await page.click("#fs-conf-z-yolo");
  const b = await page.locator("#fs-conf-z-cautious").boundingBox();
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2); await page.mouse.down();
  await page.evaluate(() => mc.fullsendConf({ok: true, seq: ui.fsConfSeq, min_confidence: 0}));  // YOLO saved
  await page.mouse.up();
  await page.waitForFunction(() => __posts.filter(m => m.op === "confidence").length === 2, null, {timeout: 3000});
  await page.evaluate(() => mc.fullsendConf({ok: false, seq: ui.fsConfSeq, error: "read-only"}));  // Cautious didn't
  assert.equal(await page.getAttribute("#fs-conf-z-yolo", "aria-pressed"), "true", "the dial doesn't show what Chief runs at");
});
test("decision queue: a question that goes away mid-press never hands its click to the one that takes its place", async page => {
  const q = [{id: "qa", text: "srv-ws: Keep A?", options: ["Keep A", "Drop A"], ws: [], ts: 1, ping: true}, {id: "qb", text: "srv-ws: Delete B?", options: ["Delete B", "Leave B"], ws: [], ts: 2, ping: true}];
  await page.evaluate(q => { mc.bell(2, false, []); mc.decisions({pings: q, approvals: []}); dqOpen(); __posts.length = 0 }, q);
  await page.waitForSelector("#dq .dqsel");
  assert.match(await page.textContent("#dq .dqsel"), /Keep A\?/);
  const b = await page.locator("#dq button[data-i='0']").first().boundingBox();
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2); await page.mouse.down();
  await page.evaluate(q => { mc.bell(1, false, []); mc.decisions({pings: q, approvals: []}) }, q.slice(1));  // A was answered elsewhere
  assert.match(await page.textContent("#dq .dqsel"), /Keep A\?/, "the queue moved on under the press");
  await page.mouse.up();
  await page.waitForFunction(() => !dqItems().some(i => i.key === "q:qa"), null, {timeout: 3000});
  const sent = JSON.stringify(await page.evaluate(() => __posts));
  assert.ok(sent.includes("Keep A"), "the click was lost: " + sent);
  assert.ok(!sent.includes("Delete B"), "the click answered the question that took its place: " + sent);
  assert.ok(await page.evaluate(() => dqItems().some(i => i.key === "q:qb")), "B still waits");
});
test("full send: dragging inside the top timeline scrubs with fixed duration, edge handles resize independently, and the log updates live and stays put on release (issue 692)", async page => {
  const now = Math.floor(Date.now() / 1000), s = fsSnap(), p = s.pucks[2];
  Object.assign(p, {steps: ["mr_open", "ci_green", "no_conflicts", "verified", "merge"], step: "ci_green", step_index: 1, full_send_since: now - 19 * 3600, activity: swimLog(now),
    mr: {iid: 563, ref: "#563", title: "Helpers", web_url: "https://example.invalid/pr/563"}});
  Object.assign(s.pucks[0], {full_send: true, full_send_since: now - 4 * 3600, activity: [{ts: now - 600, kind: "decided", summary: "Chief kept going"}]});
  await resizeTo(page, 1300, 1000);
  await page.evaluate(s => { ui.fsWin = null; ui.fsRanges = {}; mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  await page.click(".fsrow[data-fs='plan-c']");
  const state = () => page.evaluate(() => {
    const br = document.getElementById("fs-brush"), bl = document.getElementById("fs-brush-l"), bh = document.getElementById("fs-brush-r"), st = document.getElementById("fs-strip");
    const r = e => e.getBoundingClientRect();
    return {
      w0: Number(br.dataset.w0), w1: Number(br.dataset.w1), r0: Number(br.dataset.r0), r1: Number(br.dataset.r1),
      strip: r(st), br: r(br), bl: r(bl), bh: r(bh),
      range: document.getElementById("fs-wrange")?.textContent || "",
      wsum: document.getElementById("fs-wsum")?.textContent || "",
      rows: document.querySelectorAll(".fslog .fse").length,
      offs: document.querySelectorAll(".fsoff").length,
      nowLines: document.querySelectorAll(".fslanes .fsnowl").length,
      pressed: [...document.querySelectorAll(".fslh .seg button")].filter(b => b.getAttribute("aria-pressed") === "true").map(b => b.id),
      scrubbing: document.body.classList.contains("fsscrub"),
      resizing: document.body.classList.contains("fsedge"),
    };
  });
  const s0 = await state();
  assert.equal(await page.$eval("#fs-brush", e => getComputedStyle(e).cursor), "grab", "brush body should show grab cursor");
  assert.equal(await page.$eval("#fs-brush-l", e => getComputedStyle(e).cursor), "ew-resize", "left handle should show ew-resize cursor");
  assert.equal(await page.$eval("#fs-brush-r", e => getComputedStyle(e).cursor), "ew-resize", "right handle should show ew-resize cursor");
  assert.deepEqual(await page.evaluate(() => {
    const br = document.getElementById("fs-brush"), bl = document.getElementById("fs-brush-l"), bh = document.getElementById("fs-brush-r");
    return {
      nested: br.querySelectorAll("[role=slider],[tabindex]").length,
      sameParent: br.parentElement.id === "fs-strip" && bl.parentElement === br.parentElement && bh.parentElement === br.parentElement,
      vmin: Number(br.getAttribute("aria-valuemin")), vnow: Number(br.getAttribute("aria-valuenow")), vmax: Number(br.getAttribute("aria-valuemax")),
      maxStart: Math.round(Number(br.dataset.r1) - (Number(br.dataset.w1) - Number(br.dataset.w0))),
    };
  }), {nested: 0, sameParent: true, vmin: Math.round(s0.r0), vnow: Math.round(s0.w0), vmax: Math.round(s0.r1 - (s0.w1 - s0.w0)), maxStart: Math.round(s0.r1 - (s0.w1 - s0.w0))}, "brush and edge handles must be sibling sliders with accurate valuemax");
  assert.deepEqual(s0.pressed, ["fsw-2h"], "starts on 2h 30m preset");
  assert.match(s0.range, / to now$/);
  assert.equal(s0.nowLines, 5, "live window shows the now line in all 5 lanes");
  const dur0 = s0.w1 - s0.w0;
  assert.ok(Math.abs(dur0 - 9000) < 5, `initial duration should be ~9000s (got ${dur0})`);

  // 0. Clicking the track outside the brush while a preset is active centers the window there and preserves duration
  const trClickX = s0.strip.x + s0.strip.width * 0.25, trClickY = s0.strip.y + s0.strip.height / 2;
  await page.mouse.click(trClickX, trClickY);
  const afterTrackClick = await state();
  assert.deepEqual(afterTrackClick.pressed, [], "track click from preset should clear preset aria-pressed");
  assert.ok(afterTrackClick.w0 < s0.w0 - 20000 && afterTrackClick.w1 < s0.w1 - 20000, "track click from preset didn't jump earlier");
  assert.ok(Math.abs((afterTrackClick.w1 - afterTrackClick.w0) - dur0) <= 2, "track click changed window duration");
  assert.equal(afterTrackClick.nowLines, 0);
  await page.click("#fsw-2h");  // restore 2h 30m preset before brush scrub test

  // 1. Scrubbing inside the selection moves earlier while preserving duration, updates live mid-drag, survives a refresh, and holds on release
  const midX = s0.br.x + s0.br.width / 2, midY = s0.br.y + s0.br.height / 2;
  await page.mouse.move(midX, midY); await page.mouse.down();
  await page.mouse.move(midX - 180, midY, {steps: 6});
  const scrubMid = await state();
  assert.equal(scrubMid.scrubbing, true, "body should mark active scrub drag");
  assert.ok(scrubMid.w0 < s0.w0 - 1000 && scrubMid.w1 < s0.w1 - 1000, "scrubbing left didn't move both ends earlier");
  assert.ok(Math.abs((scrubMid.w1 - scrubMid.w0) - dur0) <= 2, `scrubbing changed duration (${dur0} → ${scrubMid.w1 - scrubMid.w0})`);
  assert.doesNotMatch(scrubMid.range, / to now$/, "scrubbed range heading didn't update live off 'to now'");
  assert.equal(scrubMid.nowLines, 0, "scrubbed earlier window shouldn't show the live now line");
  assert.deepEqual(scrubMid.pressed, [], "custom range should clear preset aria-pressed");
  assert.notEqual(scrubMid.wsum, s0.wsum, "window summary didn't update live while scrubbing");
  assert.notEqual(scrubMid.rows, s0.rows, "activity log rows didn't update live while scrubbing");
  // A live snapshot refresh arrives while dragging: the drag continues without losing position
  await page.evaluate(s => mc.update({...s, ts: 21, pucks: s.pucks.map(x => ({...x, sig: x.sig + "s"}))}), s);
  await page.mouse.move(midX - 240, midY, {steps: 4});
  const scrubAfterRefresh = await state();
  assert.ok(scrubAfterRefresh.w0 < scrubMid.w0 - 500, "a refresh mid-drag broke scrubbing");
  assert.ok(Math.abs((scrubAfterRefresh.w1 - scrubAfterRefresh.w0) - dur0) <= 2, "duration drifted after mid-drag refresh");
  // Drag far past the left edge: clamps to r0 while STILL preserving duration
  await page.mouse.move(s0.strip.x - 200, midY, {steps: 4});
  const scrubClamped = await state();
  assert.ok(Math.abs(scrubClamped.w0 - scrubClamped.r0) <= 2, "clamping past left edge didn't stop at r0");
  assert.ok(Math.abs((scrubClamped.w1 - scrubClamped.w0) - dur0) <= 2, "clamping at left edge shrank duration");
  // Move back into the middle and release
  await page.mouse.move(midX - 150, midY, {steps: 4});
  const beforeUp = await state();
  await page.mouse.up();
  const afterUp = await state();
  assert.equal(afterUp.scrubbing, false, "fsscrub class should clear on release");
  assert.ok(Math.abs(afterUp.w0 - beforeUp.w0) <= 1 && Math.abs(afterUp.w1 - beforeUp.w1) <= 1, "selected range wasn't preserved on release");
  await page.mouse.move(midX + 100, midY);  // moving after release changes nothing
  const afterMove = await state();
  assert.equal(afterMove.w0, afterUp.w0); assert.equal(afterMove.w1, afterUp.w1);
  // A snapshot refresh after release preserves the custom range
  await page.evaluate(s => mc.update({...s, ts: 22, pucks: s.pucks.map(x => ({...x, sig: x.sig + "p"}))}), s);
  const afterPostRefresh = await state();
  assert.ok(Math.abs(afterPostRefresh.w0 - afterUp.w0) <= 1 && Math.abs(afterPostRefresh.w1 - afterUp.w1) <= 1, "refresh after release lost custom range");

  // 2. Resizing the left edge independently widens/narrows while keeping the right edge fixed
  const leftBefore = await state();
  const lx = leftBefore.bl.x + leftBefore.bl.width / 2, ly = leftBefore.bl.y + leftBefore.bl.height / 2;
  await page.mouse.move(lx, ly); await page.mouse.down();
  await page.mouse.move(lx - 140, ly, {steps: 5});
  const leftWiden = await state();
  assert.equal(leftWiden.resizing, true, "body should mark active edge resize");
  assert.ok(leftWiden.w0 < leftBefore.w0 - 1000, "dragging left edge left didn't widen start earlier");
  assert.ok(Math.abs(leftWiden.w1 - leftBefore.w1) <= 1, `left-edge resize moved right edge (${leftBefore.w1} → ${leftWiden.w1})`);
  assert.ok(leftWiden.rows >= leftBefore.rows, "widening left edge didn't update log live");
  // Dragging left edge far right narrows without crossing right edge
  await page.mouse.move(leftBefore.bh.x + 120, ly, {steps: 5});
  const leftNarrow = await state();
  assert.ok(leftNarrow.w0 > leftBefore.w0 && leftNarrow.w0 < leftNarrow.w1, "left edge crossed or collapsed onto right edge");
  assert.ok(Math.abs(leftNarrow.w1 - leftBefore.w1) <= 1, "narrowing left edge moved right edge");
  await page.mouse.move(lx - 100, ly, {steps: 4});
  const leftBeforeUp = await state();
  await page.mouse.up();
  const leftAfterUp = await state();
  assert.equal(leftAfterUp.resizing, false);
  assert.ok(Math.abs(leftAfterUp.w0 - leftBeforeUp.w0) <= 1 && Math.abs(leftAfterUp.w1 - leftBefore.w1) <= 1, "left-edge range wasn't kept on release");

  // 3. Resizing the right edge independently widens/narrows while keeping the left edge fixed
  const rightBefore = await state();
  const rx = rightBefore.bh.x + rightBefore.bh.width / 2, ry = rightBefore.bh.y + rightBefore.bh.height / 2;
  await page.mouse.move(rx, ry); await page.mouse.down();
  await page.mouse.move(rx + 120, ry, {steps: 5});
  const rightWiden = await state();
  assert.equal(rightWiden.resizing, true);
  assert.ok(rightWiden.w1 > rightBefore.w1 + 1000, "dragging right edge right didn't widen end later");
  assert.ok(Math.abs(rightWiden.w0 - rightBefore.w0) <= 1, `right-edge resize moved left edge (${rightBefore.w0} → ${rightWiden.w0})`);
  // Drag right edge all the way to the right end (now), then pull back left
  await page.mouse.move(rightBefore.strip.x + rightBefore.strip.width + 60, ry, {steps: 4});
  const rightAtNow = await state();
  assert.match(rightAtNow.range, / to now$/, "dragging right edge to end didn't snap to now");
  assert.equal(rightAtNow.nowLines, 5);
  assert.ok(Math.abs(rightAtNow.w0 - rightBefore.w0) <= 1, "right edge to now moved left edge");
  await page.mouse.move(rx - 60, ry, {steps: 5});
  const rightNarrow = await state();
  assert.ok(rightNarrow.w1 < rightBefore.w1 - 500, "dragging right edge left didn't narrow end earlier");
  assert.ok(Math.abs(rightNarrow.w0 - rightBefore.w0) <= 1, "narrowing right edge moved left edge");
  await page.mouse.up();
  const rightAfterUp = await state();
  assert.equal(rightAfterUp.resizing, false);
  assert.ok(Math.abs(rightAfterUp.w0 - rightBefore.w0) <= 1 && Math.abs(rightAfterUp.w1 - rightNarrow.w1) <= 1, "right-edge range wasn't kept on release");

  // 4. Keyboard arrows scrub and resize while keeping focus; workspace isolation; preset resets; narrow viewport has no overflow
  await page.focus("#fs-brush"); await page.keyboard.press("ArrowRight");
  const afterKeyMove = await state();
  assert.equal(await page.evaluate(() => document.activeElement.id), "fs-brush", "ArrowRight on brush dropped focus");
  assert.ok(afterKeyMove.w0 > rightAfterUp.w0 && Math.abs((afterKeyMove.w1 - afterKeyMove.w0) - (rightAfterUp.w1 - rightAfterUp.w0)) <= 2, "keyboard scrub didn't preserve duration");
  await page.focus("#fs-brush-l"); await page.keyboard.press("ArrowLeft");
  const afterKeyLeft = await state();
  assert.equal(await page.evaluate(() => document.activeElement.id), "fs-brush-l");
  assert.ok(afterKeyLeft.w0 < afterKeyMove.w0 && Math.abs(afterKeyLeft.w1 - afterKeyMove.w1) <= 1);
  await page.focus("#fs-brush-r"); await page.keyboard.press("ArrowLeft");
  const afterKeyRight = await state();
  assert.equal(await page.evaluate(() => document.activeElement.id), "fs-brush-r");
  assert.ok(afterKeyRight.w1 < afterKeyLeft.w1 && Math.abs(afterKeyRight.w0 - afterKeyLeft.w0) <= 1);

  // Switching to another workspace doesn't leak plan-c's range, and returning keeps plan-c's range
  await page.click(".fsrow[data-fs='plan-a']");
  assert.deepEqual((await state()).pressed, ["fsw-2h"], "custom range leaked onto another workspace");
  await page.click(".fsrow[data-fs='plan-c']");
  const backOnC = await state();
  assert.ok(Math.abs(backOnC.w0 - afterKeyRight.w0) <= 1 && Math.abs(backOnC.w1 - afterKeyRight.w1) <= 1, "returning to workspace lost its custom range");
  // Clicking a preset clears the custom range; a clamped no-op scrub on All keeps All pressed
  await page.click("#fsw-all");
  const allState = await state();
  assert.deepEqual(allState.pressed, ["fsw-all"], "clicking All preset didn't clear custom range");
  assert.equal(await page.locator(".fslog .fse").count(), p.activity.length - 3);
  await page.mouse.move(allState.br.x + allState.br.width / 2, allState.br.y + allState.br.height / 2);
  await page.mouse.down(); await page.mouse.move(allState.br.x + allState.br.width / 2 - 40, allState.br.y + allState.br.height / 2, {steps: 3}); await page.mouse.up();
  assert.deepEqual((await state()).pressed, ["fsw-all"], "a no-op scrub on full All selection shouldn't unpress All");
  // Narrow viewport check with handles at 0% and 100%: zero horizontal overflow
  await resizeTo(page, 480, 700);
  assert.ok(await page.evaluate(() => [".fsv", ".fslog", ".fspb"].every(q => { const e = document.querySelector(q); return e.scrollWidth <= e.clientWidth })), "narrow viewport overflowed with edge handles at 0% and 100%");

  // 5. Fleet off-card jumps: keep custom range when off.at is inside, clear it when off.at is outside
  await resizeTo(page, 1300, 1000);
  await page.click("#fsw-2h");
  const preOff = await state();
  // Narrow to earliest slice via track click (excludes recent fleet off cards in last 6h)
  await page.mouse.click(preOff.strip.x + preOff.strip.width * 0.15, preOff.strip.y + preOff.strip.height / 2);
  const earlyCustom = await state();
  assert.ok(earlyCustom.w1 < now - 10 * 3600, "early track click should end well before recent off cards");
  await page.click("#fs-close");
  await page.click(".fsoff.fsfc button");
  const afterOutOff = await state();
  assert.ok(afterOutOff.pressed.length === 1 && afterOutOff.w1 >= now - 10, "jumping to an out-of-range fleet off card should clear the custom range");
  assert.ok(await page.evaluate(() => document.activeElement?.classList.contains("fsoff")), "jumping to fleet off card should focus the off card");
  // Widen left edge (still pinned at now, so recent fleet off card is inside custom range) and verify jumping keeps it
  const lOff = await state();
  await page.mouse.move(lOff.bl.x + lOff.bl.width / 2, lOff.bl.y + lOff.bl.height / 2);
  await page.mouse.down();
  await page.mouse.move(lOff.bl.x - 100, lOff.bl.y + lOff.bl.height / 2, {steps: 4});
  await page.mouse.up();
  const wideCustom = await state();
  assert.deepEqual(wideCustom.pressed, []);
  await page.click("#fs-close");
  await page.click(".fsoff.fsfc button");
  const afterInOff = await state();
  assert.deepEqual(afterInOff.pressed, [], "jumping to an in-range fleet off card should preserve the custom range");
  assert.ok(Math.abs(afterInOff.w0 - wideCustom.w0) <= 2, "preserved custom range start shifted unexpectedly");

  // 6. Live-pinned (atNow) custom range survives FS_KEPT (500-event) rollover past stale w1
  const rolledActs = Array.from({length: 500}, (_, i) => ({ts: now - 3 * 3600 + i * 20, kind: "decided", summary: `Move ${i}`}));
  await page.evaluate(({s, rolledActs, now}) => {
    ui.fsRanges["plan-c"] = {w0: now - 10 * 3600, w1: now - 5 * 3600, atNow: true};  // 5h-old live-pinned drag before rollover
    const next = structuredClone(s); next.ts = 25;
    next.pucks[2].activity = rolledActs; next.pucks[2].sig += "roll";
    mc.update(next);
  }, {s, rolledActs, now});
  const afterRoll = await state();
  assert.deepEqual(afterRoll.pressed, [], "atNow custom range shouldn't snap back to a preset after FS_KEPT rollover");
  assert.ok(Math.abs(afterRoll.w0 - afterRoll.r0) <= 2, "rolled-over atNow custom range should clamp start to r0");
  assert.match(afterRoll.range, / to now$/);

  // 7. Mid-drag view switch cancels active drag cleanly (no leaked body class or range mutation)
  await page.evaluate(s => mc.update({...s, ts: 26}), s);
  const preCancel = await state();
  await page.mouse.move(preCancel.br.x + preCancel.br.width / 2, preCancel.br.y + preCancel.br.height / 2);
  await page.mouse.down();
  await page.mouse.move(preCancel.br.x + preCancel.br.width / 2 - 40, preCancel.br.y + preCancel.br.height / 2, {steps: 3});
  const midCancel = await state();
  assert.equal(midCancel.scrubbing, true);
  await page.evaluate(() => mc.paletteAction("view", "overview"));
  assert.equal(await page.evaluate(() => document.body.classList.contains("fsscrub") || !!ui.fsDrag), false, "switching view mid-drag should cancel drag and clear body class");
  await page.mouse.move(preCancel.br.x - 200, preCancel.br.y + preCancel.br.height / 2, {steps: 3});
  await page.mouse.up();
  await page.click("#fsbox");
  const afterCancel = await state();
  assert.ok(Math.abs(afterCancel.w0 - midCancel.w0) <= 2 && Math.abs(afterCancel.w1 - midCancel.w1) <= 2, "pointer movement after view switch shouldn't mutate custom range");

  // 8. Removing a workspace from full send (snapshot drop and Return to the board) prunes its custom range
  await page.evaluate(s => {
    const gone = structuredClone(s); gone.ts = 27;
    gone.pucks[2].full_send = false; gone.pucks[2].sig += "off";
    mc.update(gone);
  }, s);
  assert.equal(await page.evaluate(() => Object.hasOwn(ui.fsRanges, "plan-c")), false, "leaving full send should prune workspace's custom range");
  await page.evaluate(s => mc.update({...s, ts: 28, pucks: s.pucks.map(x => ({...x, sig: x.sig + "back"}))}), s);
  await page.click(".fsrow[data-fs='plan-c']");
  assert.deepEqual((await state()).pressed, ["fsw-2h"], "re-entering full send after pruning should start fresh on preset");
  // Also verify Return to the board button prunes custom range immediately
  const beforeRet = await state();
  await page.mouse.click(beforeRet.strip.x + beforeRet.strip.width * 0.3, beforeRet.strip.y + beforeRet.strip.height / 2);
  assert.equal(await page.evaluate(() => Object.hasOwn(ui.fsRanges, "plan-c")), true);
  await page.click("#fs-pret");
  assert.equal(await page.evaluate(() => Object.hasOwn(ui.fsRanges, "plan-c")), false, "Return to the board should prune workspace's custom range");
  assert.deepEqual(page._errs, []);
});
test("full send: when Chief stops to ask, its box shows the needs badge and the row's Answer opens its question with a Jump down to its session", async page => {
  const s = fsSnap();
  Object.assign(s.pucks[2], {state: "needs"}); Object.assign(s.pucks[2].agent, {state: "waiting", last: "Rebase or merge main?"});
  await page.evaluate(s => mc.update(s), s);
  assert.equal(await fsBox(page), "1 driving, 1 needs you", "an ask isn't signalled on the box");
  await page.click("#fsbox");
  assert.equal(await page.locator(".fsrow[data-fs='plan-a']").count(), 0, "a board workspace in the table");
  await page.click("button[aria-label='Answer plan-c']");
  assert.ok(await page.isVisible(".sheet .abox"), "Answer didn't open its question");
  assert.equal(await page.evaluate(() => ui.page), null, "Answer opened its page");
  await page.click("#ajump");
  assert.deepEqual((await posts(page, "basement")).map(m => m.path), ["/w/plan-c"], "Jump didn't go to its Basement session");
  assert.ok(!await page.isVisible(".abox"), "the question stayed open behind the terminal");
  assert.equal(await page.textContent(".fslog h3"), "Chief's moves", "Answer also selected the row");
  const w = fsSnap(); Object.assign(w.pucks[2].agent, {state: "working"});  // answered: back to its count
  await page.evaluate(s => mc.update({...s, ts: 3}), w);
  assert.equal(await fsBox(page), "1 driving, no asks");
});
test("full send: ↑/↓ move between rows and Return opens the row's log; focus survives a filter's Enter and a snapshot on a row's button", async page => {
  const s = fsSnap(); s.pucks[1].full_send = true;  // plan-b and plan-c are Chief's
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  await page.focus(".fsrow[data-fs='plan-b']");
  await page.keyboard.press("ArrowDown");
  assert.equal(await page.evaluate(() => document.activeElement.dataset.fs), "plan-c", "↓ didn't reach the next row");
  await page.keyboard.press("ArrowUp");
  assert.equal(await page.evaluate(() => document.activeElement.dataset.fs), "plan-b", "↑ didn't come back");
  await page.keyboard.press("ArrowDown"); await page.keyboard.press("Enter");
  assert.equal(await page.textContent(".fslog h3"), "plan-c");
  await page.focus("#fsf-agents"); await page.keyboard.press("Enter");
  assert.equal(await page.getAttribute("#fsf-agents", "aria-pressed"), "true");
  assert.equal(await page.evaluate(() => document.activeElement.id), "fsf-agents", "Enter on a filter dropped the focus");
  await page.focus("#fsret-plan-b");
  await page.evaluate(s => mc.update({...s, ts: 7, pucks: s.pucks.map(p => ({...p, sig: p.sig + "y"}))}), s);
  assert.equal(await page.evaluate(() => document.activeElement.id), "fsret-plan-b", "a snapshot dropped the focus off Return");
});
test("full send: each row draws its own lifecycle, whatever the others' are", async page => {
  const s = fsSnap();
  Object.assign(s.pucks[1], {full_send: true, steps: ["mr_open", "ci_green", "merge"], step_index: 1, step: "ci_green"});
  Object.assign(s.pucks[2], {steps: ["mr_open", "ci_green", "verified", "threads", "merge"], step_index: 3, step: "threads"});
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  const segs = name => page.$$eval(`.fsrow[data-fs='${name}'] .fsseg span`, es => es.map(e => e.className));
  assert.deepEqual(await segs("plan-b"), ["d", "c s-working", ""]);
  assert.deepEqual(await segs("plan-c"), ["d", "d", "d", "c s-working", ""]);
  assert.equal(await page.textContent(".fsrow[data-fs='plan-c'] .fslc small"), "Threads · 4 of 5");
});
test("full send: a step off the lifecycle, or past its end, still shows the pill, never all done", async page => {
  const s = fsSnap();
  Object.assign(s.pucks[1], {full_send: true, steps: ["mr_open", "ci_green", "merge"], step_index: 3, step: "review", state: "needs"});
  Object.assign(s.pucks[2], {steps: ["mr_open", "ci_green", "merge"], step_index: 9, step: "merge", state: "done"});
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  const marks = name => page.$$eval(`.fsrow[data-fs='${name}']`, ([r]) => [...r.querySelectorAll(".fsseg span")].map(e => e.className).concat(r.querySelector(".fslc small").textContent, r.querySelector(".fsgl").getAttribute("aria-label")));
  assert.deepEqual(await marks("plan-b"), ["d", "d", "c s-needs", "Your review · 3 of 3", "Needs you"], "a workspace that needs you read all done");
  assert.ok(await page.$eval(".fsrow[data-fs='plan-b'] .fslc small", e => e.getBoundingClientRect().width) > 1, "past its end, the wide matrix hides the only text that says where it is");
  assert.ok(await page.isVisible("#fsans-plan-b"), "and it has no Answer");
  assert.match(await page.getAttribute("#fsans-plan-b", "class"), /\bprimary\b/, "the first that needs you holds the view's primary");
  assert.deepEqual(await marks("plan-c"), ["d", "d", "d", "Done", "Done"], "a done one is all done");
  assert.ok(await page.$eval(".fsrow[data-fs='plan-c'] .fslc small", e => e.getBoundingClientRect().width) <= 1, "a done row's all-done rail still repeats Done beside it");
  assert.deepEqual(await page.$$eval(".fssec", es => es.map(e => [e.querySelector("h3").textContent, [...e.querySelectorAll(".fsrow")].map(r => r.dataset.fs)])),
    [["Needs you1", ["plan-b"]], ["Done1", ["plan-c"]]], "the one that needs you isn't on top, or done isn't at the bottom");
});
test("full send: rows group by stage; a group on one lifecycle keeps its column heads, which count who is at each step and line up with the rails", async page => {
  const A = ["mr_open", "ci_green", "verified", "merge"], s = fsSnap();
  Object.assign(s.pucks[0], {full_send: true, steps: A, step_index: 2, step: "verified"});  // plan-a needs you
  Object.assign(s.pucks[1], {full_send: true, steps: ["mr_open", "ci_green", "merge"], step_index: 1, step: "ci_green", project: "octo/greenlight"});
  Object.assign(s.pucks[2], {steps: A, step_index: 1, step: "ci_green"});
  s.pucks.push({...puck("plan-d", "Delta", "working"), state: "done", full_send: true, steps: A, step_index: 4, step: "merge"});
  s.pucks.unshift(s.pucks.pop());  // the done one first in the snapshot: it still goes last
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  const groups = () => page.$$eval(".fssec", es => es.map(e => [e.querySelector("h3").textContent, [...e.querySelectorAll(".fsrow")].map(r => r.dataset.fs)]));
  assert.deepEqual(await groups(), [["Needs you1", ["plan-a"]], ["CI pending2", ["plan-b", "plan-c"]], ["Done1", ["plan-d"]]], "not needs you, the stages, then done (the snapshot put done first)");
  assert.ok(await page.isVisible(".fssec .fscols"), "a wide pane draws no column heads");
  assert.deepEqual(await page.$$eval(".fssec", es => es.map(e => e.getAttribute("aria-label"))), ["Needs you", "CI pending", "Done"], "a screen reader can't tell the groups apart");
  const heads = await page.$$eval(".fssec", es => es.map(e => [...e.querySelectorAll(".fscols span")].map(c => [c.querySelector("b").textContent, c.querySelector("i").textContent, c.title])));
  assert.deepEqual(heads, [[["MR", "", "MR open"], ["CI", "", "CI green"], ["Verify", "1", "Verified"], ["Merge", "", "Merge"]], [],
    [["MR", "", "MR open"], ["CI", "", "CI green"], ["Verify", "", "Verified"], ["Merge", "", "Merge"]]], "the heads miscount who is at each step (done counts nowhere), or a group of two lifecycles has one's heads");
  assert.deepEqual(await page.$$eval(".fssec[data-g='step:ci_green'] .fslc small", es => es.map(e => [e.textContent, e.getBoundingClientRect().width > 1])),
    [["CI pending · 2 of 3", true], ["CI pending · 2 of 4", true]], "two lifecycles under no heads: a row doesn't say its own step");
  assert.match(await page.getAttribute("#fsans-plan-a", "class"), /\bprimary\b/, "the first that needs you lost the view's primary");
  const mid = async q => { const b = await page.locator(q).boundingBox(); return b.x + b.width / 2 };
  assert.ok(Math.abs(await mid(".fssec:first-child .fscols span:nth-child(3)") - await mid(".fsrow[data-fs='plan-a'] .fsseg span:nth-child(3)")) < 1, "the Verify head isn't over plan-a's dot");
  assert.ok(Math.abs(await mid(".fssec[data-g='done'] .fscols span:nth-child(2)") - await mid(".fsrow[data-fs='plan-d'] .fsseg span:nth-child(2)")) < 1, "the rows of a group don't share columns");
  assert.ok(await page.isVisible(".fsrow[data-fs='plan-a'] .fsgl"), "the row lost its status glyph");
  assert.equal(await page.textContent(".fsrow[data-fs='plan-a'] .fslc small"), "Verify · 3 of 4", "a screen reader lost the step");
  await page.setViewportSize({width: 760, height: 900}); await page.waitForTimeout(120);  // narrow: each row's own bar and step, a group's name alone
  assert.equal(await page.isVisible(".fssec .fscols"), false, "a narrow pane still draws the matrix");
  assert.ok(await page.isVisible(".fsrow[data-fs='plan-a'] .fslc small"), "a narrow row lost its step");
  assert.deepEqual(await groups(), [["Needs you1", ["plan-a"]], ["CI pending2", ["plan-b", "plan-c"]], ["Done1", ["plan-d"]]]);
  assert.deepEqual(page._errs || [], []);
});
test("full send: stage matrix keeps Now readable on 8-10 step lifecycles, draws clean first/last and selected rails, separates head labels, and titles reviewed", async page => {
  const S8 = ["mr_open", "ci_green", "no_conflicts", "verified", "reviewed", "ready", "threads", "merge"];
  const S10 = ["mr_open", "ci_green", "no_conflicts", "verified", "reviewed", "review_bot", "ready", "threads", "tried", "deploy"];
  const s = fsSnap();
  Object.assign(s.pucks[0], {full_send: true, steps: S8, step_index: 0, step: "mr_open", project: "octo/greenlight"});  // first step current
  Object.assign(s.pucks[1], {full_send: true, steps: S8, step_index: 4, step: "reviewed", project: "octo/greenlight", state: "working", agent: {state: "working", type: "claude", last: "Checking review"}});  // middle step current
  Object.assign(s.pucks[2], {full_send: true, steps: S8, step_index: 7, step: "merge", project: "octo/greenlight"});  // last step current
  s.pucks.push({...puck("plan-ten", "Ten steps", "working"), full_send: true, steps: S10, step_index: 3, step: "verified", project: "octo/ship", why: "Verifying ten-step lifecycle"});
  s.pucks.push({...puck("plan-rev", "Review card", "working"), full_send: false, steps: S8, step_index: 4, step: "reviewed", project: "octo/greenlight", agent: {state: "working", type: "claude", last: "Addressing review"}});
  await page.evaluate(s => { mc.update(s) }, s);
  assert.equal(await page.textContent(".acard[data-name='plan-rev'] .astep b"), "Reviewed", "agent card fell back from STEP_GOALS.reviewed");

  await page.click("#fsbox");
  for (const width of [1004, 1095, 1120]) {
    await page.setViewportSize({width, height: 900}); await page.waitForTimeout(120);
    assert.ok(await page.isVisible(".fssec .fscols"), `matrix mode inactive at ${width}px`);
    const metrics = await page.evaluate(() => {
      const tw = document.querySelector(".fstw");
      const nows = [...document.querySelectorAll(".fsrow .fsnow")].map(e => e.getBoundingClientRect().width);
      const ghns = [...document.querySelectorAll(".fsghn")].map(e => ({ov: getComputedStyle(e).overflow, sw: e.scrollWidth, cw: e.clientWidth}));
      const minGap = [...document.querySelectorAll(".fscols")].reduce((m, c) => {
        const bs = [...c.querySelectorAll("span b")].map(b => b.getBoundingClientRect());
        for (let i = 1; i < bs.length; i++) m = Math.min(m, bs[i].left - bs[i - 1].right);
        return m;
      }, Infinity);
      return {twOverflow: tw.scrollWidth - tw.clientWidth, nows, ghns, minGap};
    });
    assert.ok(metrics.twOverflow <= 1, `horizontal overflow (${metrics.twOverflow}px) in .fstw at ${width}px`);
    for (const w of metrics.nows) assert.ok(w >= 118, `.fsnow starved to ${w}px at ${width}px`);
    for (const g of metrics.ghns) {
      assert.equal(g.ov, "hidden", `.fsghn overflow is ${g.ov} at ${width}px`);
      assert.ok(g.sw <= g.cw + 1, `.fsghn overflows its track (${g.sw} > ${g.cw}) at ${width}px`);
    }
    assert.ok(metrics.minGap >= 3, `adjacent .fscols labels touch (min gap ${metrics.minGap}px) at ${width}px`);
  }

  assert.equal(await page.getAttribute(".fssec:first-child .fscols span:nth-child(5)", "title"), "Reviewed", "reviewed column head tooltip should be Reviewed");

  const rail = async (ws, nth) => page.evaluate(([ws, nth]) => {
    const el = document.querySelector(`.fsrow[data-fs='${ws}'] .fsseg span:nth-child(${nth})`);
    const st = getComputedStyle(el, "::before");
    const resolve = tok => {
      const d = document.createElement("div"); d.style.color = `var(${tok})`; document.body.append(d);
      const col = getComputedStyle(d).color; d.remove(); return col;
    };
    return {
      bg: st.backgroundColor, img: st.backgroundImage,
      rowBg: getComputedStyle(document.querySelector(`.fsrow[data-fs='${ws}']`)).backgroundColor,
      active: resolve("--ds-element-active"), border: resolve("--ds-border-default"), muted: resolve("--ds-fg-muted"),
    };
  }, [ws, nth]);

  const first = await rail("plan-a", 1);
  assert.equal(first.img, "none", "first-child active rail should not use a split gradient");
  assert.equal(first.bg, first.active, "first-child active rail should match future rail");

  const mid = await rail("plan-b", 5);
  assert.match(mid.img, /linear-gradient/, "middle active rail should split done and future colors");

  const last = await rail("plan-c", 8);
  assert.equal(last.img, "none", "last-child active rail should not use a split gradient");
  assert.equal(last.bg, last.muted, "last-child active rail should match done rail");

  await page.click(".fsrow[data-fs='plan-a']");  // select row with future steps
  const selFirst = await rail("plan-a", 1), selFuture = await rail("plan-a", 2);
  assert.equal(selFirst.rowBg, selFirst.active, "selected row should use element-active background");
  assert.equal(selFirst.bg, selFirst.border, "selected first-child active rail should step up to border-default");
  assert.equal(selFuture.bg, selFuture.border, "selected future rail should stay visible above element-active row fill");
  assert.notEqual(selFuture.bg, selFuture.rowBg, "selected future rail blends into the selected row fill");
  for (const look of ["light", "dark"]) {  // the narrow bar's fill (.fsseg span, var(--fs-rail)) must not paint the wide rail's 24px cell
    await page.evaluate(look => { document.documentElement.dataset.appearance = look }, look);
    const cells = await page.$$eval(".fsrow[data-fs='plan-a'] .fsseg span", es => es.map(e => [e.className, getComputedStyle(e).backgroundColor, e.getBoundingClientRect().height]));
    for (const [cls, bg, ht] of cells.slice(1)) assert.equal(bg, "rgba(0, 0, 0, 0)", `${look}: a selected row's future cell (${cls || "future"}, ${ht}px) paints a ${bg} box over its rail`);
  }
  await page.evaluate(() => { delete document.documentElement.dataset.appearance });

  await page.click(".fsrow[data-fs='plan-b']");  // select row with middle active step
  const selMid = await rail("plan-b", 5);
  assert.ok(selMid.img.includes(selMid.border), "selected middle active rail should use border-default on its future half");
  assert.deepEqual(page._errs || [], []);
});
test("full send: an ask outranks a crash before it in the snapshot, in its group and across groups, and keeps the view's primary", async page => {
  const A = ["mr_open", "ci_green", "merge"], B = ["mr_open", "verified", "merge"], s = fsSnap();
  const crash = {...puck("crash-x", "Crash", "idle"), state: "crashed", full_send: true, steps: A, step_index: 1, step: "ci_green"};
  Object.assign(s.pucks[0], {full_send: true, steps: A, step_index: 1, step: "ci_green"});  // plan-a needs you, same lifecycle as the crash
  Object.assign(s.pucks[2], {steps: A, step_index: 0, step: "mr_open"});
  s.pucks = [crash, ...s.pucks];  // the crash first in the snapshot
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  const rows = () => page.$$eval(".fssec", es => es.map(e => [...e.querySelectorAll(".fsrow")].map(r => r.dataset.fs)));
  assert.deepEqual(await rows(), [["plan-a", "crash-x"], ["plan-c"]], "in Needs you: the crash sorts ahead of the ask");
  assert.match(await page.getAttribute("#fsans-plan-a", "class"), /\bprimary\b/, "the ask lost the view's primary to the crash");
  assert.doesNotMatch(await page.getAttribute("#fsans-crash-x", "class"), /\bprimary\b/, "two primaries");
  s.pucks[1].steps = B; s.pucks[1].step = "verified";  // the ask on its own lifecycle, after the crash's group in the snapshot
  await page.evaluate(s => mc.update({...s, ts: 2}), s);
  assert.deepEqual(await rows(), [["plan-a", "crash-x"], ["plan-c"]], "across lifecycles: the ask and the crash left Needs you, or the crash leads");
  assert.match(await page.getAttribute("#fsans-plan-a", "class"), /\bprimary\b/, "across lifecycles, the ask lost the primary");
  await page.click("#fsans-plan-a");  // its Answer is the one the view leads with: the question opens over the view, and Jump goes down to the agent's session
  assert.equal(await page.evaluate(() => ui.answering), "plan-a", "Answer didn't open its question");
  await page.click("#ajump");
  assert.deepEqual((await posts(page, "basement")).map(m => m.path), ["/w/plan-a"], "Jump didn't go to its Basement session");
  assert.equal(await page.evaluate(() => ui.answering), null, "the question stayed open behind the terminal");
  assert.deepEqual(page._errs || [], []);
});
test("full send: each row's right-hand button reads Answer (its question, over the view) or Jump (down to its Basement session, issue 421)", async page => {
  const s = fsSnap();
  Object.assign(s.pucks[0], {full_send: true, resume: {harness: "claude", session: "mc-1a2b3c4d"}});  // plan-a: its agent asks, a live session
  Object.assign(s.pucks[1], {full_send: true, resume: {harness: "codex"}});  // plan-b: driving, its last Codex session
  s.pucks.push({...puck("plan-d", "Delta", "idle"), state: "crashed", full_send: true});  // crashed, no agent yet
  s.pucks.push({...puck("plan-e", "Echo", "working"), full_send: true, path: ""});  // no worktree
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  const btn = n => page.$eval(`#fsans-${n}`, b => [b.textContent, b.title, /\bprimary\b/.test(b.className)]);
  assert.deepEqual(await btn("plan-a"), ["Answer", "See what it needs and answer it", true]);
  assert.deepEqual(await btn("plan-b"), ["Jump", "Continue its last Codex session in the Basement (B1)", false]);
  assert.deepEqual(await btn("plan-c"), ["Jump", "Open this workspace in the Basement (B1)", false]);
  assert.deepEqual(await btn("plan-d"), ["Answer", "See what it needs and answer it", false], "a crash needs you too: never Jump");
  assert.equal(await page.locator("#fsans-plan-e").count(), 0, "a row with no worktree has a button that does nothing");
  assert.equal(await page.locator(".fsrow[data-fs='plan-e'] .fsret").count(), 1, "Return to the board went with it");
  await page.click("#fsans-plan-b");
  assert.equal(await page.evaluate(() => ui.answering || null), null, "Jump opened the answer sheet");
  await page.click("#fsans-plan-a");
  assert.equal(await page.evaluate(() => ui.answering), "plan-a");
  assert.equal(await page.getAttribute("#ajump", "title"), "Attach to its Claude Code session in the Basement (B1)");
  await page.click("#ajump");
  assert.deepEqual((await posts(page, "basement")).map(m => [m.path, m.resume]),
    [["/w/plan-b", {harness: "codex"}], ["/w/plan-a", {harness: "claude", session: "mc-1a2b3c4d"}]]);
  assert.equal(await page.evaluate(() => ui.fsSel), null, "the button also selected its row");
  assert.deepEqual(page._errs || [], []);
});
test("full send: a workspace with no lifecycle steps keeps its step on screen in the wide matrix, and a lifecycle's own rows keep theirs to the column", async page => {
  const s = fsSnap();
  Object.assign(s.pucks[1], {full_send: true, steps: ["mr_open", "ci_green", "merge"], step_index: 1, step: "ci_green", project: "octo/greenlight"});
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);  // plan-c: steps []
  assert.ok(await page.isVisible(".fssec .fscols"), "the pane isn't in matrix mode");
  const label = q => page.$eval(q, e => { const r = e.getBoundingClientRect(); return {w: r.width, clip: getComputedStyle(e).clip, text: e.textContent} });
  const flat = await label(".fsrow[data-fs='plan-c'] .fslc small");
  assert.ok(flat.w >= 60 && !/rect/.test(flat.clip), `a zero-step row's step is hidden (${JSON.stringify(flat)})`);
  assert.equal(flat.text, "Goal");
  assert.ok((await page.locator(".fsrow[data-fs='plan-c'] .fsnow").boundingBox()).width >= 118, "the zero-step row starved Now");
  const railed = await label(".fsrow[data-fs='plan-b'] .fslc small");
  assert.ok(railed.w <= 1, "a railed row's step still shows beside its column head");
  assert.equal(railed.text, "CI pending · 2 of 3", "a screen reader lost the railed row's step");
  assert.deepEqual(page._errs || [], []);
});
test("full send: a long matrix keeps the view in place, ↑ never parks a row under its sticky head, a long head keeps its count, and a row off its lifecycle says where it is", async page => {
  await page.evaluate(() => { window.__rz = new Promise(r => addEventListener("resize", () => setTimeout(r, 61), {once: true})) });  // after the page's own resize re-render (#404)
  await page.setViewportSize({width: 1300, height: 700}); await page.evaluate(() => window.__rz);
  const A = ["mr_open", "ci_green", "verified", "merge"], ps = [];
  for (let i = 0; i < 25; i++) ps.push({...puck("w" + i, "G" + i, "working"), full_send: true, steps: A, step_index: i % 4, step: A[i % 4],
    project: ["acme/greenlight-backend-service-long", "acme/widgets-frontend-application", "acme/another-repository-name"][i % 3]});
  Object.assign(ps[24], {step_index: null, progress: null, step: "threads", state: "needs"});  // off its lifecycle (dash.py sends no index): the rail guesses step 1, its text says Threads
  Object.assign(ps[0], {step_index: 0, step: "freeform", mr: {}});  // no MR yet (dash.py sends {}, never null): progress() seats it on mr_open, on its lifecycle
  Object.assign(ps[20], {step_index: 4, step: "done", state: "working"});  // its goal reached while its agent still works: past the end, not done yet
  await page.evaluate(s => { localStorage.setItem("fsLog", "0"); mc.update(s); mc.paletteAction("view", "fullsend") }, {ts: 1, scanned: 1, pucks: ps});
  assert.ok(await page.isVisible(".fssec .fscols"), "the pane isn't in matrix mode");
  const m = () => page.$eval("main", e => [e.scrollHeight, e.clientHeight, e.scrollTop]);
  const [sh, ch] = await m();
  assert.ok(sh <= ch + 1, `the hidden step labels make the view itself scroll (${sh} > ${ch})`);
  await page.$eval(".fsrow[data-fs='w23'] .fslc small", e => e.scrollIntoView());  // what a screen reader's cursor or find does
  assert.equal((await m())[2], 0, "reaching a hidden label scrolled the whole view away");
  assert.ok(await page.$eval(".fstw", e => e.scrollTop) > 0, "reaching a hidden label didn't scroll the list");

  const off = await page.$eval(".fsrow[data-fs='w24'] .fslc small", e => ({w: e.getBoundingClientRect().width, clip: getComputedStyle(e).clip, text: e.textContent}));
  assert.ok(off.w > 1 && !/rect/.test(off.clip), `a row off its lifecycle hides the only text that says where it is (${JSON.stringify(off)})`);
  assert.match(off.text, /^Threads\b/);
  assert.deepEqual(await page.$$eval(".fssec", es => es.map(e => [e.dataset.g, e.querySelectorAll(".fsrow").length, [...e.querySelectorAll(".fscols i")].map(i => i.textContent).join(",")])),
    [["needs", 1, ",,,"], ["step:mr_open", 5, "5,,,"], ["step:ci_green", 6, ",6,,"], ["step:verified", 6, ",,6,"], ["step:merge", 7, ",,,6"]],
    "a row past its end isn't at its last step, or its guessed dot counts (the ask's, off its lifecycle, counts nowhere)");
  const past = await page.$eval(".fsrow[data-fs='w20'] .fslc small", e => ({w: e.getBoundingClientRect().width, text: e.textContent}));
  assert.ok(past.w > 1, `a row past its lifecycle's end hides the only text that says where it is (${JSON.stringify(past)})`);
  assert.equal(past.text, "Done · 4 of 4");
  for (const w of ["w0", "w1"]) assert.ok(await page.$eval(`.fsrow[data-fs='${w}'] .fslc small`, e => e.getBoundingClientRect().width) <= 1, `${w}, on its lifecycle, still repeats its column head`);

  const h3s = await page.$$eval(".fssec .fsgh h3", es => es.map(e => { const b = e.getBoundingClientRect(), n = e.querySelector(".fsgc"), c = n.getBoundingClientRect(); return {right: b.right, cl: c.left, cr: c.right, text: n.textContent} }));
  assert.deepEqual(h3s.map(h => h.text), ["1", "5", "6", "6", "7"]);
  for (const h3 of h3s) assert.ok(h3.cl >= 0 && h3.cr <= h3.right + 0.5, `a group head clips its count (${JSON.stringify(h3)})`);

  await page.locator(".fsrow").last().focus();
  await page.$eval(".fstw", e => { e.scrollTop = e.scrollHeight });
  const hidden = [];
  for (let k = 0; k < ps.length - 1; k++) {
    await page.keyboard.press("ArrowUp");
    const o = await page.evaluate(() => {
      const f = document.activeElement, r = f.getBoundingClientRect(), g = f.closest(".fssec").querySelector(".fsgh").getBoundingClientRect();
      return {ws: f.dataset.fs, top: r.top, head: g.bottom};
    });
    if (o.top < o.head - 0.5) hidden.push(o);
  }
  assert.equal(await page.evaluate(() => document.activeElement.dataset.fs), "w24", "↑ didn't walk up to the top row (the ask leads)");
  assert.deepEqual(hidden, [], "↑ parked a focused row under its group's sticky head");
  assert.equal((await m())[2], 0, "↑ scrolled the whole view");
  assert.deepEqual(page._errs || [], []);
});
test("full send: a ping lifts only its own host's workspace: a same-named twin on the other host stays as it was", async page => {
  const snap = fsSnap();
  snap.pucks.find(p => p.name === "plan-c")._runHost = "local";
  const ask = (host, primary) => [{id: "q1", text: "Rebase onto main or merge it?", options: ["Rebase", "Merge"], ws: ["plan-c"], ts: 1, host, primary}];
  await page.evaluate(s => { mc.update(s); mc.bell(1, false, []) }, fsSnap());  // the server's snapshot alone (no _runHost): a Mac ping isn't about it
  await page.evaluate(a => mc.bell(1, false, a), ask("local", false));
  assert.equal(await page.evaluate(() => !!puckOf("plan-c").asked), false, "this Mac's ping lifted the server's unmerged plan-c");
  await page.evaluate(a => mc.bell(1, false, a), ask("server", true));
  assert.equal(await page.evaluate(() => !!puckOf("plan-c").asked), true, "the server's ping didn't lift its own unmerged plan-c");
  await page.evaluate(([s, a]) => { mc.update(s); mc.bell(1, false, a) }, [snap, ask("server", true)]);
  assert.equal(await page.evaluate(() => !!puckOf("plan-c").asked), false, "the server's ping lifted this Mac's plan-c");
  await page.evaluate(a => mc.bell(1, false, a), ask("local", false));
  assert.equal(await page.evaluate(() => puckOf("plan-c").asked && puckOf("plan-c").asked.id), "q1", "this Mac's ping didn't lift its plan-c");
  assert.deepEqual(await page.evaluate(([l, r]) => [dqWs("plan-c", l).ws, dqWs("plan-c", r).ws], [ask("local", false)[0], ask("server", true)[0]]),
                   ["plan-c", undefined], "the Decision Queue's row jumps to the asking host's workspace, never its twin");
  await page.click("#fsbox");
  assert.equal(await page.textContent("#fsans-plan-c"), "Answer");
  assert.deepEqual(page._errs || [], []);
});
const fsStageSnap = () => {  // nine of Chief's rows from two hosts with their own lifecycles, one per stage and then some
  const s = fsSnap(), now = Math.floor(Date.now() / 1000);
  const fs = (name, o) => ({...puck(name, name, "working"), full_send: true, full_send_since: now - 600, sig: name + (o.step || ""), ...o});
  const box = ["mr_open", "ci_green", "merge"], mac = ["mr_open", "ci_green", "verified", "reviewed", "merge"];  // the peer's lifecycle adds two steps the box's doesn't have
  s.pucks = [
    fs("box-merge", {host: "box", steps: box, step: "merge", step_index: 2}),
    fs("mac-done", {host: "mac", steps: mac, step: "merge", step_index: 5, state: "done"}),
    fs("box-ci", {host: "box", steps: box, step: "ci_green", step_index: 1}),
    fs("mac-verify", {host: "mac", steps: mac, step: "verified", step_index: 2}),
    fs("mac-ask", {host: "mac", steps: mac, step: "reviewed", step_index: 3, agent: {...puck("x", "x", "waiting").agent}}),  // its agent asks: needs you, not Reviewed
    fs("box-needs", {host: "box", steps: box, step: "ci_green", step_index: 1, state: "needs"}),  // Chief asks
    fs("mac-ci", {host: "mac", steps: mac, step: "ci_green", step_index: 1}),
    fs("box-goal", {host: "box", steps: [], step: "freeform"}),
    fs("mac-odd", {host: "mac", steps: mac, step: "cleanup_ws", step_index: null})];  // a step its lifecycle doesn't list (dash.py sends no index)
  return s;
};
const fsHeads = page => page.$$eval(".fssec", es => es.map(e => [e.querySelector(".fsgt b").textContent, e.querySelector(".fsgc").textContent, [...e.querySelectorAll(".fsrow")].map(r => r.dataset.fs).join(",")]));
test("full send: rows group by stage: needs you on top, the merged lifecycles' steps in order, done at the bottom, no empty group", async page => {
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, fsStageSnap());
  assert.deepEqual(await fsHeads(page), [
    ["Needs you", "2", "mac-ask,box-needs"],  // waiting on you wins over the stage, whichever host
    ["Goal", "1", "box-goal"],
    ["CI pending", "2", "box-ci,mac-ci"],  // one group across both hosts
    ["Verify", "1", "mac-verify"],  // the peer's own step, between the steps around it there
    ["Merge", "1", "box-merge"],
    ["Cleanup ws", "1", "mac-odd"],  // off every lifecycle: after the known steps
    ["Done", "1", "mac-done"]]);
  assert.equal(await page.locator(".fssec[data-g='step:mr_open'], .fssec[data-g='step:reviewed']").count(), 0, "an empty group shows");
  assert.equal(await page.getAttribute(".fssec[data-g='needs'] .fsgc", "class"), "fsgc asks", "the needs count isn't the attention badge");
  assert.match(await page.getAttribute("#fsans-mac-ask", "class"), /\bprimary\b/, "the top row that needs you lost the view's primary");
  assert.equal(await page.locator(".fsrow .btn.primary").count(), 1);
  // the merged order doesn't hang on which host's rows come first
  const r = await page.evaluate(s => { mc.update({...s, ts: 3, pucks: s.pucks.slice().reverse()}); return [...document.querySelectorAll(".fssec .fsgt b")].map(e => e.textContent) }, fsStageSnap());
  assert.deepEqual(r, ["Needs you", "Goal", "CI pending", "Verify", "Merge", "Cleanup ws", "Done"]);
  // a stage empties: its group goes; the asking row answered: back to its stage
  const s2 = fsStageSnap(); s2.pucks = s2.pucks.filter(p => p.name !== "mac-verify"); s2.pucks[3].agent = {...s2.pucks[3].agent, state: "working"}; s2.pucks[3].sig += "w";
  await page.evaluate(s => mc.update({...s, ts: 4}), s2);
  assert.deepEqual((await fsHeads(page)).map(g => g[0] + g[1]), ["Needs you1", "Goal1", "CI pending2", "Reviewed1", "Merge1", "Cleanup ws1", "Done1"]);
  assert.deepEqual(await page.evaluate(() => fsStepOrder([{steps: ["a", "c"]}, {steps: ["a", "b", "c", "d"]}]).filter(k => k.length === 1)), ["a", "b", "c", "d"], "two lifecycles don't merge in order");
});
test("full send: a search puts the best match's group first, and Enter skips a folded group's rows", async page => {
  const s = fsStageSnap(), m = s.pucks.find(p => p.name === "box-merge");
  Object.assign(m, {name: "kraken-merge", path: "/w/kraken-merge", sig: "kraken"}); s.pucks.find(p => p.name === "mac-ask").goal = "Feed the kraken later";
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  await page.fill("#q", "kraken");
  assert.deepEqual(await fsHeads(page), [["Merge", "1", "kraken-merge"], ["Needs you", "1", "mac-ask"]], "the name's hit lost the lead to the fixed group order");
  await page.press("#q", "Enter");
  assert.equal(await page.evaluate(() => ui.fsSel), "kraken-merge");
  await page.click("#fsgt-step_3a_merge");  // fold the best match's group: Enter takes the first row it can show
  await page.focus("#q"); await page.press("#q", "Enter");
  assert.equal(await page.evaluate(() => ui.fsSel), "mac-ask", "Enter picked a row its folded group hides");
  assert.equal(await page.evaluate(() => document.activeElement.dataset.fs), "mac-ask");
  await page.click("#fsgt-needs"); await page.focus("#q"); await page.press("#q", "Enter");
  assert.equal(await page.evaluate(() => ui.fsSel), "mac-ask", "every group folded: Enter still picked a hidden row");
  assert.deepEqual(await page.$$eval(".fsgt", bs => bs.map(b => b.getAttribute("aria-expanded"))), ["false", "false"], "every group folded: Enter opened one to pick its row");
  await page.fill("#q", "");
  assert.deepEqual((await fsHeads(page)).map(g => g[0]), ["Needs you", "Goal", "CI pending", "Verify", "Merge", "Cleanup ws", "Done"], "the search's order outlived it");
  assert.deepEqual(page._errs, []);
});
test("full send: every group folds from its header, keeps its count shut, and stays folded across a refresh and a relaunch", async page => {
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, fsStageSnap());
  const tog = "#fsgt-step_3a_ci_5f_green";
  assert.equal(await page.getAttribute(tog, "aria-expanded"), "true", "open by default");
  assert.equal(await page.getAttribute(tog, "aria-controls"), "fsgb-step_3a_ci_5f_green");
  await page.click(tog);
  assert.equal(await page.getAttribute(tog, "aria-expanded"), "false");
  assert.equal(await page.locator(".fssec[data-g='step:ci_green'] .fsrow").count(), 0, "a folded group still shows its rows");
  assert.equal(await page.textContent(".fssec[data-g='step:ci_green'] .fsgc"), "2", "folded, it lost its count");
  assert.deepEqual(JSON.parse(await page.evaluate(() => localStorage.getItem("fsFold"))), ["step:ci_green"]);
  assert.equal(await page.evaluate(() => document.activeElement.id), "fsgt-step_3a_ci_5f_green", "the header lost the keys");
  await page.focus("#fsgt-done"); await page.keyboard.press("Enter");  // the keyboard folds one too, and done can fold
  assert.equal(await page.getAttribute("#fsgt-done", "aria-expanded"), "false");
  assert.equal(await page.evaluate(() => document.activeElement.id), "fsgt-done");
  await page.keyboard.press(" ");  // Space opens it again
  assert.equal(await page.getAttribute("#fsgt-done", "aria-expanded"), "true", "Space didn't open it");
  // ↑/↓ skip a folded group's rows
  await page.focus(".fsrow[data-fs='box-goal']"); await page.keyboard.press("ArrowDown");
  assert.equal(await page.evaluate(() => document.activeElement.dataset.fs), "mac-verify", "↓ didn't skip the folded group");
  // a live refresh: still folded, the counts follow the snapshot
  const s = fsStageSnap(); s.pucks.push({...s.pucks[2], name: "box-ci2", sig: "ci2"});
  await page.evaluate(s => mc.update({...s, ts: 5}), s);
  assert.equal(await page.getAttribute(tog, "aria-expanded"), "false", "a refresh opened it");
  assert.equal(await page.textContent(".fssec[data-g='step:ci_green'] .fsgc"), "3");
  assert.equal(await page.locator(".fssec[data-g='step:ci_green'] .fsrow").count(), 0);
  const p2 = await boot(page.context().browser(), {view: "fullsend", fsFold: JSON.stringify(["step:ci_green", "needs", 7])});  // a relaunch; a junk entry is dropped
  try {
    await p2.evaluate(s => mc.update(s), fsStageSnap());
    assert.deepEqual(await p2.$$eval(".fssec", es => es.filter(e => e.classList.contains("shut")).map(e => e.dataset.g)), ["step:ci_green"], "a relaunch opened it, or kept Needs you shut");
    assert.equal(await p2.locator(".fssec[data-g='needs'] .fsrow").count(), 2, "an old fold hides new asks after a relaunch");  // Needs you folds for the session only
    await p2.click("#fsgt-needs");
    assert.deepEqual(JSON.parse(await p2.evaluate(() => localStorage.getItem("fsFold"))), ["step:ci_green", "needs"]);
    assert.equal(await p2.locator(".fssec[data-g='needs'] .fsrow").count(), 0);
    assert.deepEqual(p2._errs, []);
  } finally { await p2.close() }
  const p3 = await boot(page.context().browser(), {view: "fullsend", fsFold: "{not json"});  // a broken store: every group opens, nothing throws
  try {
    await p3.evaluate(s => mc.update(s), fsStageSnap());
    assert.equal(await p3.locator(".fssec").count(), 7);
    assert.equal(await p3.locator(".fssec.shut").count(), 0, "a broken store folded a group");
    assert.deepEqual(p3._errs, []);
  } finally { await p3.close() }
});
test("full send: a row folded away (or its button) keeps the keys on its group's header, Escape from its log too, and picking it from the log opens its group", async page => {
  const s = fsStageSnap(); s.pucks.find(p => p.name === "box-ci").activity = [{ts: 1, kind: "dispatch", summary: "Sent an agent to fix CI"}];
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  await page.click("#fsgt-needs");  // Needs you shut
  await page.focus(".fsrow[data-fs='box-ci']");
  const s2 = structuredClone(s), ci = s2.pucks.find(p => p.name === "box-ci"); ci.state = "needs"; ci.sig += "n";  // Chief asks about the focused row: it moves into the folded group
  await page.evaluate(s => mc.update({...s, ts: 6}), s2);
  assert.equal(await page.locator(".fsrow[data-fs='box-ci']").count(), 0);
  assert.equal(await page.evaluate(() => document.activeElement.id), "fsgt-needs", "a refresh dropped the keys to the page");
  await page.keyboard.press("Enter");  // the keys still work from there
  assert.equal(await page.getAttribute("#fsgt-needs", "aria-expanded"), "true");
  await page.click("#fsgt-needs");  // shut again; pick the row from Chief's moves
  await page.focus(".fsfl[data-fs='box-ci'] .fsfn"); await page.keyboard.press("Enter");
  assert.equal(await page.textContent(".fslog h3"), "box-ci");
  assert.equal(await page.getAttribute("#fsgt-needs", "aria-expanded"), "true", "the picked row stayed folded away");
  assert.equal(await page.evaluate(() => document.activeElement.dataset.fs), "box-ci");
  assert.deepEqual(JSON.parse(await page.evaluate(() => localStorage.getItem("fsFold"))), []);
  await page.click("#fsgt-needs");  // folded with the row selected: Escape gives the keys to the header
  await page.focus("#fsgt-needs"); await page.keyboard.press("Escape");
  assert.equal(await page.textContent(".fslog h3"), "Chief's moves");
  assert.equal(await page.evaluate(() => document.activeElement.id), "fsgt-needs");
  await page.focus("#fsret-mac-ci");  // a row's own button had the keys when its row folded away: they go to the header too
  const s3 = structuredClone(s2), mci = s3.pucks.find(p => p.name === "mac-ci"); mci.state = "needs"; mci.sig += "n";
  await page.evaluate(s => mc.update({...s, ts: 7}), s3);
  assert.equal(await page.evaluate(() => document.activeElement.id), "fsgt-needs", "a folded row's button dropped the keys to the page");
  await page.focus("#fsans-box-merge");  // its Jump goes (no worktree), the row stays: the row takes the keys, not its group's header
  const s4 = structuredClone(s3); delete s4.pucks.find(p => p.name === "box-merge").path; s4.pucks.find(p => p.name === "box-merge").sig += "p";
  await page.evaluate(s => mc.update({...s, ts: 8}), s4);
  assert.equal(await page.evaluate(() => document.activeElement.id), "fs-box-merge", "a button that went handed the keys past its row");
  await page.keyboard.press("Enter");  // its log open, the keys in the log, then its group folds: Escape gives them to the header
  assert.equal(await page.textContent(".fslog h3"), "box-merge");
  await page.click("#fsgt-step_3a_merge");
  await page.focus("#fsf-all"); await page.keyboard.press("Escape");
  assert.equal(await page.textContent(".fslog h3"), "Chief's moves");
  assert.equal(await page.evaluate(() => document.activeElement.id), "fsgt-step_3a_merge", "Escape from a folded row's log dropped the keys");
});
test("full send: the stage groups' order holds whoever comes first or asks; a lifecycle with no steps has one Goal group", async page => {
  const now = Math.floor(Date.now() / 1000), fs = (name, o) => ({...puck(name, name, "working"), full_send: true, full_send_since: now - 600, sig: name, ...o});
  const g = ["mr_open", "ci_green", "no_conflicts", "reviewed", "verified", "ready", "threads", "merge"], t = ["mr_open", "ci_green", "no_conflicts", "review_bot", "milestone", "ready", "merge"];  // two lifecycles add different steps after no_conflicts
  const rows = [fs("g-rev", {steps: g, step: "reviewed", step_index: 3}), fs("g-ver", {steps: g, step: "verified", step_index: 4}),
    fs("t-bot", {steps: t, step: "review_bot", step_index: 3}), fs("t-ms", {steps: t, step: "milestone", step_index: 4}), fs("t-merge", {steps: t, step: "merge", step_index: 6}),
    fs("g-park", {steps: g, step: "parked", step_index: null}), fs("t-auto", {steps: t, step: "automation", step_index: null}), fs("g-none", {steps: g, step: "", step_index: null})];  // steps no lifecycle lists, and none at all
  let ts = 10; const heads = ps => page.evaluate(s => { mc.update(s); return [...document.querySelectorAll(".fssec .fsgt b")].map(e => e.textContent) }, {...fsSnap(), ts: ts++, pucks: ps});
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, fsSnap());
  const want = await heads(rows);
  assert.deepEqual(await heads(rows.slice().reverse()), want, "the other repo's rows first moved the groups");
  assert.deepEqual(want.slice(-3), ["Automation", "Parked", "Other"], "steps nobody lists: by name, then Other");
  const ask = rows.map(p => p.name === "t-merge" ? {...p, agent: {...puck("x", "x", "waiting").agent}, sig: "a"} : p);
  assert.deepEqual(await heads(ask), ["Needs you", ...want.filter(h => h !== "Merge")], "a row starting to ask moved another repo's groups");
  const [x, y] = await page.evaluate(([a, b]) => [fsStepOrder([{steps: a}, {steps: b}]), fsStepOrder([{steps: b}, {steps: a}])].map(o => o.join()), [g, t]);
  assert.equal(x, y, "the two lifecycles' merge depends on their order");
  const [u, v] = await page.evaluate(() => [fsStepOrder([{steps: ["m", "x", "z"]}, {steps: ["m", "y", "z"]}]), fsStepOrder([{steps: ["m", "y", "z"]}, {steps: ["m", "x", "z"]}])].map(o => o.join()));
  assert.equal(u, v, "two lifecycles of one length merge by which comes first");
  // no lifecycle steps: no goal yet, on it, or reached with its agent still working, all one Goal group
  assert.deepEqual(await heads(["goal", "freeform", "done"].map(st => fs("ff-" + st, {steps: [], step: st, step_index: null}))), ["Goal"]);
});
test("full send: Chief's own question (a ping, its agent not waiting) badges the box, counts in the title, and Answer opens it over the view, never its page", async page => {
  await page.evaluate(s => { mc.update(s); mc.bell(1, false, [{id: "q1", text: "Rebase onto main or merge it?", options: ["Rebase", "Merge"], ws: ["plan-c"], ts: 1}]) }, fsSnap());
  assert.equal(await page.evaluate(() => puckOf("plan-c").agent.state), "working", "the fixture's agent is waiting");
  assert.equal(await fsBox(page), "1 driving, 1 needs you", "an ask isn't signalled on the box");
  assert.equal(await page.textContent("#bar .title .count"), "2", "the title doesn't count Chief's workspace that needs you");
  await page.click("#fsbox");
  assert.equal(await page.textContent("#fsans-plan-c"), "Answer");
  await page.click("#fsans-plan-c");
  assert.deepEqual(await page.evaluate(() => [ui.page, ui.answering]), [null, "plan-c"], "Answer opened its page");
  assert.match(await page.textContent(".sheet .abox .aq"), /Rebase onto main or merge it\?/);
  await page.click(".sheet .abox .pchips button:has-text('Rebase')");
  assert.deepEqual(await posts(page, "answerPing"), [{cmd: "answerPing", id: "q1", text: "Rebase"}]);
  assert.equal(await page.evaluate(() => ui.answering), null, "the answered question stayed open");
});
test("full send: a written question shows what led to it, what each answer does, its recommendation first, digits and typed replies, and never the agent's own box beside it", async page => {
  const s = fsSnap(), text = "plan-c: Push the fix?\n\nGoal: Ship it\nStage: ci_green (stage 2 of 8)\n\nCI is red for an old commit.\n\nTried:\n- Codex fixed it, unpushed\n\nWhy you: It needs a yes.\n\n" +
    "Recommended: It is ready.\n\nIf you pick:\n- Push it: An agent pushes it.\n- Leave it: Nothing happens.\n\nhttps://github.com/o/r/pull/7";
  const q = id => [{id, text, options: ["Push it", "Leave it"], ws: ["plan-c"], ts: 1}];
  Object.assign(s.pucks[2], {state: "needs", agent: {...s.pucks[2].agent, state: "waiting", asking: {agent: "claude", kind: "question", text: "May I push?", cmd: ""}}});
  await page.evaluate(([s, q]) => { mc.update(s); mc.bell(1, false, q); mc.paletteAction("view", "fullsend") }, [s, q("q1")]);
  await page.click("#fsans-plan-c");
  assert.equal(await page.locator(".sheet .abox").count(), 1);
  assert.deepEqual(await page.$$eval(".sheet .aopts button", bs => bs.map(b => [b.querySelector(".lbl").textContent, [...b.querySelectorAll(".det")].map(d => d.textContent), !!b.querySelector(".tag")])),
    [["Push it", ["An agent pushes it.", "Why: It is ready."], true], ["Leave it", ["Nothing happens."], false]]);
  const why = await page.$$eval(".sheet .askwhy p", ps => ps.map(p => p.textContent));
  assert.deepEqual(why, ["Goal: Ship it\nStage: ci_green (stage 2 of 8)", "CI is red for an old commit.", "Tried:\n- Codex fixed it, unpushed", "Why you: It needs a yes.", "https://github.com/o/r/pull/7"], "the answers' section isn't repeated above them");
  assert.deepEqual(await page.$$eval(".sheet .askwhy b", bs => bs.map(b => b.textContent)), ["Goal:", "Stage:", "Tried:", "Why you:"]);
  assert.equal(await page.getAttribute(".sheet .askwhy a", "href"), "https://github.com/o/r/pull/7");
  // its agent's own picker, fetched behind it: the keys answer the question on screen, never that one
  await page.evaluate(() => mc.asked({name: "plan-c", kind: "menu", question: "May I push?", questions: [{question: "A?", options: ["x", "y"]}, {question: "B?", options: ["x", "y"]}]}));
  await page.waitForTimeout(700);
  await page.keyboard.press("2");
  await page.keyboard.press("Meta+Enter");
  assert.deepEqual((await posts(page, "answerPing")).map(m => m.text), ["Leave it"]);
  assert.equal((await posts(page, "answer")).length, 0, "a key answered the agent's hidden picker");
  await page.evaluate(q => mc.bell(1, false, q), q("q2"));
  await page.click("#fsans-plan-c");
  await page.fill("#preply", "Ask the reviewer first");
  await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "answerPing")).map(m => m.text), ["Leave it", "Ask the reviewer first"]);
  assert.deepEqual(page._errs || [], []);
});
// an answer on its way (Core.answer → mc.answerState): plan-c's agent waits on Chief's question, which names it
const ansFix = () => {
  const s = fsSnap(), q = [{id: "q1", text: "plan-c: Keep the old assertions and re-run the gate?", options: ["Keep old assertions, re-run gate", "Leave it"], ws: ["plan-c"], ts: 1, host: "srv", primary: true}];
  Object.assign(s.pucks[2], {state: "needs", agent: {...s.pucks[2].agent, state: "waiting"}});
  return {s, q, st: (state, why) => ({id: "q1", ws: ["plan-c"], q: q[0].text, text: "Keep old assertions, re-run gate", options: q[0].options, state, why: why || null, host: "srv", primary: true})};
};
const fsNowOf = page => page.textContent("#fs-plan-c .fsnow");
const pickTimed = page => page.evaluate(async () => {  // the click to the updated row, in this page's clock
  const b = [...document.querySelectorAll(".sheet .aopts button, .sheet .pchips button")].find(b => b.textContent.includes("Keep old assertions")), t = performance.now();
  b.click();
  const row = document.querySelector("#fs-plan-c");
  const ms = performance.now() - t;  // synchronous click-to-DOM update (headless WebKit rAF cadence can exceed 100 ms under CI load)
  const now = row.querySelector(".fsnow").textContent, asks = row.classList.contains("asks");
  await new Promise(r => requestAnimationFrame(r));
  return {ms, now, asks};
});
test("full send: an answer leaves needs-you within 100 ms, says Sent only when the host does, then Agent working, and no older frame brings the question back", async page => {
  const {s, q, st} = ansFix();
  await page.evaluate(([s, q]) => { mc.update(s); mc.bell(1, false, q); mc.paletteAction("view", "fullsend") }, [s, q]);
  assert.equal(await page.textContent("#fsans-plan-c"), "Answer");
  await page.click("#fsans-plan-c");
  const t = await pickTimed(page);
  assert.ok(t.ms < 100, `the row took ${t.ms} ms to change`);
  assert.deepEqual([t.now, t.asks], ["Sending “Keep old assertions, re-run gate”…", false]);
  assert.deepEqual(await posts(page, "answerPing"), [{cmd: "answerPing", id: "q1", text: "Keep old assertions, re-run gate"}]);
  assert.equal(await page.textContent("#fsans-plan-c"), "Jump", "it still offers Answer");
  assert.notEqual(await page.evaluate(() => puckOf("plan-c").state), "needs", "the hex still needs you");
  // the app's own echo, its bell without the question, and a frame from before the host heard: none of them say Sent or bring it back
  await page.evaluate(([s, a]) => { mc.answerState(a); mc.bell(0, false, []); mc.update({...s, ts: 2}) }, [s, st("sending")]);
  assert.equal(await fsNowOf(page), "Sending “Keep old assertions, re-run gate”…");
  await page.evaluate(([s, q]) => { mc.bell(1, false, q); mc.update({...s, ts: 3}) }, [s, q]);  // a bell pushed before the app dropped it, then an older frame
  assert.equal(await fsNowOf(page), "Sending “Keep old assertions, re-run gate”…", "the answered question came back");
  await page.evaluate(a => mc.answerState(a), st("sent"));
  assert.equal(await fsNowOf(page), "Sent “Keep old assertions, re-run gate”");
  await page.evaluate(s => mc.update({...s, ts: 4}), s);  // the tick hasn't run: its agent still waits
  assert.equal(await fsNowOf(page), "Sent “Keep old assertions, re-run gate”");
  const working = JSON.parse(JSON.stringify(s)); working.pucks[2].agent.state = "working";
  await page.evaluate(s => mc.update({...s, ts: 5}), working);  // its agent took it; the scan still says it needs you
  assert.equal(await fsNowOf(page), "Agent working on “Keep old assertions, re-run gate”");
  await page.evaluate(a => mc.answerState(a), st("sent"));
  assert.equal(await fsNowOf(page), "Agent working on “Keep old assertions, re-run gate”", "a late Sent took back what a frame showed");
  working.pucks[2].state = "working";
  await page.evaluate(s => { mc.bell(0, false, []); mc.update({...s, ts: 6}) }, working);
  assert.deepEqual(await page.evaluate(() => [Object.keys(ui.ansd), puckOf("plan-c").state]), [[], "working"], "the snapshot agrees, so its own row speaks");
  assert.deepEqual(page._errs || [], []);
});
test("full send: an answer that didn't land, or whose question went stale, comes back with why and Retry", async page => {
  const {s, q, st} = ansFix();
  await page.evaluate(([s, q]) => { mc.update(s); mc.bell(1, false, q); mc.paletteAction("view", "fullsend") }, [s, q]);
  await page.click("#fsans-plan-c");
  await pickTimed(page);
  await page.evaluate(a => { mc.bell(0, false, []); mc.answerState(a) }, st("failed", "the server didn't answer (exit 255)"));
  assert.equal(await fsNowOf(page), "Didn't send “Keep old assertions, re-run gate”: the server didn't answer (exit 255)");
  assert.equal(await page.textContent("#fsans-plan-c"), "Retry");
  assert.ok(await page.evaluate(() => document.querySelector("#fs-plan-c").classList.contains("asks")), "a failed answer hid that it needs you");
  await page.evaluate(q => mc.bell(1, false, q), q);  // the app has it waiting again
  await page.click("#fsans-plan-c");
  assert.equal(await fsNowOf(page), "Sending “Keep old assertions, re-run gate”…");
  assert.equal((await posts(page, "answerPing")).length, 2, "Retry didn't send it again");
  await page.evaluate(([a, q]) => { mc.answerState(a); mc.bell(1, false, q) }, [st("failed", "the server didn't answer (exit 255)"), q]);  // failed again: the sheet's own Retry
  await page.evaluate(() => openAnswer("plan-c"));
  assert.match(await page.textContent(".sheet .ast.err"), /^Didn't send/);
  await page.click("#aretry");
  assert.equal((await posts(page, "answerPing")).length, 3, "the sheet's Retry didn't send it again");
  // stale: the question was closed (or answered) where it was asked, so it isn't offered again; Ask again writes one for now
  await page.evaluate(a => { mc.bell(0, false, []); mc.answerState(a) }, st("stale", "now working: Rebase Branch (merge conflicts)"));
  assert.match(await fsNowOf(page), /^Not sent: “Keep old assertions, re-run gate” answers a question that changed \(now working: Rebase Branch/);
  assert.ok(await page.evaluate(() => document.querySelector("#fs-plan-c").classList.contains("asks")), "a stale answer hid that it needs you");
  await page.evaluate(s => mc.update({...s, ts: 7}), s);
  assert.equal(await page.textContent("#fsans-plan-c"), "Ask again", "a frame dropped the stale note");
  await page.click("#fsans-plan-c");
  assert.equal(await page.evaluate(() => ui.answering), "plan-c");
  assert.equal((await posts(page, "answerPing")).length, 3, "Ask again re-sent the stale answer");
  await page.evaluate(() => closeAnswer());
  await page.evaluate(q => mc.bell(1, false, q), [{...q[0], id: "q2", text: "plan-c: The rebase is pushed; re-run the gate?"}]);  // the one written for now
  assert.deepEqual(await page.evaluate(() => Object.keys(ui.ansd)), [], "the new question stayed behind the stale note");
  assert.match(await fsNowOf(page), /re-run the gate\?/);
  assert.deepEqual(page._errs || [], []);
});
test("full send: an answer from the bell, the queue or a chat question's chips moves the rows it names the same way", async page => {
  const {s} = ansFix();
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  await page.evaluate(() => mc.answerState({id: "c1", ws: ["plan-c"], q: "Add the test commit?", text: "Add the test commit", options: [], state: "sending", host: "srv", primary: true}));
  assert.equal(await fsNowOf(page), "Sending “Add the test commit”…");
  await page.evaluate(() => mc.answerState({id: "c1", ws: ["plan-c"], q: "Add the test commit?", text: "Add the test commit", state: "done", host: "srv", primary: true}));
  assert.equal(await fsNowOf(page), "Sent “Add the test commit”");
  await page.waitForFunction(() => !Object.keys(ui.ansd).length, null, {timeout: 6000});  // Leave it, or Chief's turn ended with no agent at work: nothing more to wait for
  assert.equal(await fsNowOf(page), "", "its row doesn't speak for itself again");
  assert.deepEqual(page._errs || [], []);
});
test("full send: a row raised to you (not its agent asking) leaves needs-you on the answer, and lets go once its agent got it done between frames", async page => {
  const {s, q, st} = ansFix();
  Object.assign(s.pucks[2], {state: "raised", agent: {...s.pucks[2].agent, state: "idle"}});
  await page.evaluate(([s, q]) => { mc.update(s); mc.bell(1, false, q); mc.paletteAction("view", "fullsend") }, [s, q]);
  await page.evaluate(() => openAnswer("plan-c"));
  const t = await pickTimed(page);
  assert.ok(t.ms < 100 && !t.asks && /^Sending “Keep old assertions, re-run gate”…$/.test(t.now), JSON.stringify(t));
  await page.evaluate(q => mc.bell(1, false, q), q);  // a bell from before the app dropped it
  assert.equal(await page.evaluate(() => document.querySelector("#fs-plan-c").classList.contains("asks")), false, "an older bell lifted it back");
  await page.evaluate(a => { mc.bell(0, false, []); mc.answerState(a) }, st("sent"));
  assert.match(await fsNowOf(page), /^Sent “/);
  await page.evaluate(s => mc.update({...s, ts: 3}), s);  // its agent hasn't moved yet: Sent holds
  assert.match(await fsNowOf(page), /^Sent “/);
  s.pucks[2] = {...s.pucks[2], state: "verified", agent: {...s.pucks[2].agent, state: "done"}};
  await page.evaluate(s => mc.update({...s, ts: 4}), s);  // it worked and finished between frames
  assert.deepEqual(await page.evaluate(() => Object.keys(ui.ansd)), [], "Sent outlived the agent's work on it");
  assert.deepEqual(page._errs || [], []);
});
test("full send: an answer on one host's twin moves only that row; the other host's working agent never says it's working on it", async page => {
  const {s} = ansFix(), twin = {...JSON.parse(JSON.stringify(s.pucks[2])), _runHost: "mac"};
  s.pucks[2]._runHost = "srv";
  twin.agent.state = "working";
  s.pucks.push(twin);
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  await page.evaluate(() => { mc.answerState({id: "q9", ws: ["plan-c"], q: "Keep them?", text: "Keep them", options: [], state: "sending", host: "srv", primary: false});
    mc.answerState({id: "q9", ws: ["plan-c"], q: "Keep them?", text: "Keep them", options: [], state: "sent", host: "srv", primary: false}) });
  await page.evaluate(s => mc.update({...s, ts: 2}), s);
  assert.deepEqual(await page.evaluate(() => [ui.ansd["plan-c"].state, ui.snap.pucks.filter(p => p.name === "plan-c").map(p => [p._runHost, p.answering?.state || null])]),
    ["sent", [["srv", "sent"], ["mac", null]]], "the Mac's twin took the server's answer");
  assert.deepEqual(page._errs || [], []);
});
test("full send: resizing with Answer pressed keeps the click", async page => {
  const s = fsSnap();
  s.pucks.at(-1).state = "needs";
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  await page.hover("#fsans-plan-c");
  await page.mouse.down();
  await resizeTo(page, 1300, 820);
  await page.mouse.up();
  assert.ok(await page.isVisible(".sheet"));
});
test("full send: a long question scrolls on its own, with every answer, the reply field and Jump in view", async page => {
  const opts = ["Push it", "Compare first", "Fix it first", "Leave it"], text = "plan-c: Push the fix?\n\n" + Array.from({length: 30}, (_, i) => `Line ${i} of what happened before this question was asked.`).join("\n\n") +
    "\n\nRecommended: It is ready.\n\nIf you pick:\n" + opts.map(o => `- ${o}: ${"What this does, said in a sentence that wraps. ".repeat(2)}`).join("\n");
  await page.setViewportSize({width: 1300, height: 820});
  await page.evaluate(([s, q]) => { mc.update(s); mc.bell(1, false, q); mc.paletteAction("view", "fullsend") }, [fsSnap(), [{id: "q1", text, options: opts, ws: ["plan-c"], ts: 1}]]);
  await page.click("#fsans-plan-c");
  const m = await page.evaluate(() => { const s = document.querySelector(".sheet"), w = s.querySelector(".askwhy"), b = s.getBoundingClientRect().bottom;
    return {sheet: s.scrollHeight - s.clientHeight, why: w.scrollHeight > w.clientHeight, whyH: w.clientHeight, below: [...s.querySelectorAll(".aopts button,#preply,#ajump")].filter(e => e.getBoundingClientRect().bottom > b).length} });
  assert.deepEqual([m.sheet, m.why, m.below], [0, true, 0], JSON.stringify(m));
  assert.ok(m.whyH >= 120, "no room left to read it");
  assert.deepEqual(page._errs || [], []);
});
test("answer sheet: on the board, a ping that names the workspace never hides what its agent asks; in Full send one about several doesn't either", async page => {
  const s = fsSnap(), q = ws => [{id: "q" + ws.length, text: "Set the milestone?", options: ["v1", "v2"], ws, ts: 1}], ag = {state: "needs"};
  for (const i of [0, 2]) Object.assign(s.pucks[i], ag, {agent: {...s.pucks[i].agent, state: "waiting", asking: {agent: "claude", kind: "question", text: "Which theme?", cmd: ""}}});
  s.pucks[0].full_send = false;
  const shown = async (name, ws) => { await page.evaluate(([s, q, n]) => { mc.update(s); mc.bell(1, false, q); openAnswer(n) }, [s, q(ws), name]); return page.textContent(".sheet .abox .aq") };
  assert.match(await shown("plan-a", ["plan-a"]), /Which theme/);
  assert.match(await shown("plan-c", ["plan-c", "plan-a"]), /Which theme/);
  assert.match(await shown("plan-c", ["plan-c"]), /Set the milestone/);
  assert.deepEqual(page._errs || [], []);
});
const tabToFullSend = async page => {  // the sheet's scrim covers the bar and the native palette has no Full send: ⇧Tab (⇧⌥Tab on WebKit, as on a Mac) back out of the sheet, which traps no focus, to the Full send box
  const on = () => page.evaluate(() => document.activeElement.id === "fsbox");
  for (let i = 0; i < 80 && !await on(); i++) await page.keyboard.press(ENGINE === "webkit" ? "Shift+Alt+Tab" : "Shift+Tab");
  assert.ok(await on(), "⇧Tab never reached the Full send box");
  await page.keyboard.press("Enter");
};
test("full send: its agent's question shows in the row with no last words, and its log answers it beside the row", async page => {
  const s = fsSnap(), q = "Which colour theme should the demo page use?";
  Object.assign(s.pucks[2], {state: "needs", agent: {...s.pucks[2].agent, state: "waiting", last: "", asking: {agent: "claude", kind: "question", text: q, cmd: ""}}});
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  assert.equal(await page.textContent(".fsrow[data-fs='plan-c'] .fsnow"), q, "the row shows Chief's latest move, not its question");
  await page.click(".fsrow[data-fs='plan-c'] .fsws");
  assert.equal(await page.evaluate(() => ui.fsSel), "plan-c");
  assert.ok((await posts(page, "ask")).some(m => m.name === "plan-c"), "its question wasn't fetched");
  await page.evaluate(q => mc.asked({name: "plan-c", kind: "menu", question: q, options: [{key: "1", label: "Light"}, {key: "2", label: "Dark"}]}), q);
  assert.deepEqual(await page.$$eval(".fslog .fsans .aopts button", es => es.map(e => /Light|Dark/.exec(e.textContent)?.[0])), ["Light", "Dark"]);
  assert.match(await page.textContent(".fslog .fsans .aq"), /Which colour theme/);
  assert.equal(await page.locator(".fslog .fsask").count(), 0, "the question shows twice");
  // A Full send row's Answer goes to the Basement (#438) and the list and hexes leave Chief's workspaces out: plan-c's sheet
  // comes from a board workspace's (plan-a's), moved on with its Next
  await page.click("#bar .seg button[data-view=list]");
  await page.click('.lrow[data-name="plan-a"] .lbtn');
  await page.click("#anext");
  await tabToFullSend(page);
  assert.equal(await page.evaluate(() => [ui.view, ui.answering, ui.fsSel, ui.fsLogOpen].join()), "fullsend,plan-c,plan-c,true", "the sheet didn't move on to plan-c over its log");
  assert.equal(await page.locator(".fslog .fsans").count(), 0, "the log kept a second answer box under the sheet");
});
test("full send: a click is a pick, typed words aren't; a failed send keeps its error, and the sheet on another workspace is the one box", async page => {
  const s = fsSnap(), q = "Which colour theme should the demo page use?";
  Object.assign(s.pucks[2], {state: "needs", agent: {...s.pucks[2].agent, state: "waiting", last: "", asking: {agent: "claude", kind: "question", text: q, cmd: ""}}});
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  await page.click(".fsrow[data-fs='plan-c'] .fsws");
  await page.evaluate(q => mc.asked({name: "plan-c", kind: "menu", question: q, options: [{key: "1", label: "Light"}, {key: "2", label: "Dark"}]}), q);
  await page.click(".fslog .fsans .aopts button:has-text('Dark')");
  assert.deepEqual((await posts(page, "answer")).pop(), {cmd: "answer", name: "plan-c", text: "2", pick: true}, "an option's key goes as a pick");
  const asks = (await posts(page, "ask")).length;
  await page.evaluate(() => mc.answered({name: "plan-c", error: "its agent isn't showing that menu any more; answer it in words"}));
  await page.evaluate(() => mc.update(ui.raw));  // a later render
  assert.match(await page.textContent(".fslog .fsans .ast.err"), /isn't showing that menu/, "the failed send's error was wiped");
  assert.equal(await page.locator(".toast").count(), 0, "the log's inline error came again as a toast");
  assert.equal((await posts(page, "ask")).length, asks, "a failed answer refetched the question (the user's picks gone with it)");
  await page.evaluate(() => mc.asked({name: "plan-c", kind: "prompt", question: "How many retries should I configure?", options: []}));  // it asks in words now
  await page.fill(".fslog .fsans #areply", "3"); await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "answer")).pop(), {cmd: "answer", name: "plan-c", text: "3"}, "typed words are no pick");
  await page.click("#bar .seg button[data-view=list]");  // plan-a, a board workspace, asks too: its sheet opens from the list while plan-c stays selected
  await page.click('.lrow[data-name="plan-a"] .lbtn');
  await tabToFullSend(page);  // plan-c's log still open under the sheet
  assert.equal(await page.evaluate(() => [ui.view, ui.answering, ui.fsSel, ui.fsLogOpen].join()), "fullsend,plan-a,plan-c,true");
  assert.equal(await page.locator(".fslog .fsans").count(), 0, "plan-c's box stayed under plan-a's sheet");
  assert.equal(await page.locator("#areply").count(), 1, "two composers with one id: typing reaches the wrong agent");
  await page.evaluate(() => mc.answered({name: "plan-c", error: "boom"}));  // plan-c's "3" fails under plan-a's sheet: its box isn't drawn
  assert.equal(await page.locator(".toast").count(), 1, "a failed answer under another workspace's sheet showed nowhere");
  await page.evaluate(() => mc.asked({name: "plan-a", kind: "prompt", question: "Ship it now?", options: []}));
  await page.click("#areply"); await page.keyboard.type("yes"); await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "answer")).pop(), {cmd: "answer", name: "plan-a", text: "yes"}, "the sheet's typing reached another agent");
});
test("full send: a failed answer from the log toasts when the log can't show it (folded, or its agent stopped asking)", async page => {
  const s = fsSnap();
  Object.assign(s.pucks[2], {state: "needs", agent: {...s.pucks[2].agent, state: "waiting", last: "", asking: {agent: "claude", kind: "question", text: "How many retries?", cmd: ""}}});
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  await page.click(".fsrow[data-fs='plan-c'] .fsws");
  await page.evaluate(() => mc.asked({name: "plan-c", kind: "prompt", question: "How many retries?", options: []}));
  const send = async () => { await page.fill(".fslog .fsans #areply", "3"); await page.keyboard.press("Enter") };
  await send(); await page.click("#fs-logtog");  // fold the log while it sends
  assert.equal(await page.isVisible(".fslog .fsans"), false, "the log didn't fold");
  await page.evaluate(() => mc.answered({name: "plan-c", error: "boom"}));
  assert.equal(await page.locator(".toast").count(), 1, "a folded log's failed answer showed nowhere");
  await page.click("#fs-logtog");  // open it again
  await send();
  const s2 = JSON.parse(JSON.stringify(s)); s2.pucks[2].agent.state = "working";  // its agent stopped asking: the box goes
  await page.evaluate(s => mc.update(s), s2);
  assert.equal(await page.locator(".fslog .fsans").count(), 0);
  await page.evaluate(() => mc.answered({name: "plan-c", error: "its agent isn't waiting on you any more"}));
  assert.match(await page.textContent(".toast"), /isn't waiting on you any more/, "a failed answer with no box to show it in showed nowhere");
});
test("full send: an agent at a trust prompt reads Answer, and its question's one action jumps to the terminal, never a page", async page => {
  const s = fsSnap();
  Object.assign(s.pucks[2], {state: "needs", agent: {...s.pucks[2].agent, state: "waiting", last: "", asking: {agent: "claude", kind: "trust", text: "Do you trust the files in this folder?", cmd: ""}}});
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  await page.click(".fsrow[data-fs='plan-c'] .fsws");
  assert.match(await page.textContent(".fslog .fsans"), /Do you trust the files in this folder\?.*workspace terminal/);
  assert.equal(await page.locator(".fslog .fsans #areply, .fslog .fsans .aopts").count(), 0, "a trust prompt takes no answer from the log");
  assert.equal(await page.locator("#main .btn.primary:visible").count(), 1, "two primaries: the row's and the log's");
  assert.equal(await page.textContent("#fsans-plan-c"), "Answer");
  assert.equal(await page.textContent(".fslog .fsans #atrust"), "Jump to answer it");
  await page.click(".fslog .fsans #atrust");
  assert.deepEqual([await page.evaluate(() => ui.page), (await posts(page, "basement")).map(m => m.path)], [null, ["/w/plan-c"]]);
  await page.click("#fsans-plan-c");
  assert.match(await page.textContent(".sheet .abox"), /Do you trust the files in this folder\?/);
  await page.click(".sheet #atrust");
  assert.deepEqual([await page.evaluate(() => [ui.page, ui.answering]), (await posts(page, "basement")).length], [[null, null], 2]);
  assert.equal((await posts(page, "answer")).length, 0);
});
// the reply to the card's latest write (Swift's mc.fsWrote, with that write's seq unless one is given)
const fsWrote = async (page, name, r) => {
  const a = (await posts(page, "ask")).filter(m => m.name === name && m.write).pop();
  await page.evaluate(r => mc.fsWrote(r), {name, seq: a.seq, ...r});
};
test("full send: a row that needs you with no question open asks for one, waits for it, then shows it in the same window", async page => {
  const s = fsSnap();
  Object.assign(s.pucks[2], {state: "raised", why: "your move", action: "waiting on your answer: a dispatch didn't move it", agent: {...s.pucks[2].agent, state: "done", asking: null}});
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  assert.equal(await page.textContent("#fsans-plan-c"), "Answer");
  await page.click("#fsans-plan-c");
  assert.deepEqual([await page.evaluate(() => [ui.page, ui.answering])], [[null, "plan-c"]]);
  const asks = async () => (await posts(page, "ask")).filter(m => m.name === "plan-c");
  assert.equal((await asks()).length, 1, "it didn't ask for the question to be written");
  assert.equal((await asks())[0].write, true, "it asked for the agent's question, not for one to be written");
  assert.match(await page.textContent(".sheet .abox"), /waiting on your answer: a dispatch didn't move it.*Writing the question/s);
  await page.evaluate(() => mc.asked({name: "plan-c", kind: "prompt", question: "Rebased locally. Push it?", options: []}));  // a finished agent's last words (issue 605)
  assert.match(await page.textContent(".sheet .abox"), /Writing the question/, "another ask's reply, nothing written, read as Written");
  await fsWrote(page, "plan-c", {kind: "written", seq: -1});
  assert.match(await page.textContent(".sheet .abox"), /Writing the question/, "an older write's late reply settled this one");
  await fsWrote(page, "plan-c", {kind: "written"});
  assert.match(await page.textContent(".sheet .abox"), /Written: it shows here in a moment/);
  await page.evaluate(s => mc.update({...s, ts: 2}), s);
  assert.equal((await asks()).length, 1, "a refresh asked again");
  await page.evaluate(() => mc.bell(1, false, [{id: "w1", text: "plan-c: Send it back to the builder?\n\nWhy you: the fix didn't move it.\n\nIf you pick:\n- Send it back: A builder gets the list.\n- Leave it: Nothing happens.", options: ["Send it back", "Leave it"], ws: ["plan-c"], ts: 1}]));
  assert.deepEqual(await page.$$eval(".sheet .aopts .lbl", bs => bs.map(b => b.textContent)), ["Send it back", "Leave it"]);
  await page.click(".sheet .abox button:has-text('Dismiss')");  // dismissed: the workspace still needs you, in the same state
  await page.evaluate(() => mc.bell(0, false, []));
  await page.click("#fsans-plan-c");
  assert.equal((await asks()).length, 2, "Answer again on the same state didn't ask for the question again");
  assert.match(await page.textContent(".sheet .abox"), /Writing the question/);
  await fsWrote(page, "plan-c", {kind: "written"});
  await page.keyboard.press("Escape");
  await page.evaluate(s => { s.pucks[2].step = "verified"; mc.update(s) }, s);
  await page.click("#fsans-plan-c");
  await fsWrote(page, "plan-c", {error: "the model didn't answer"});
  assert.match(await page.textContent(".sheet .abox"), /couldn't be written: the model didn't answer\. Jump to its terminal/);
  await page.keyboard.press("Escape");
  await page.click("#fsans-plan-c");
  assert.equal((await asks()).length, 4, "an error stuck: Answer again didn't retry");
  assert.deepEqual(page._errs || [], []);
});
test("full send: a written question that never shows, or a write that never answers, falls back to the terminal (issue 605)", async page => {
  await page.clock.install();
  const s = fsSnap();
  Object.assign(s.pucks[2], {state: "raised", why: "your move", action: "agent is waiting on you · Local and remote histories have diverged", agent: {...s.pucks[2].agent, state: "done", asking: null}});
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  await page.click("#fsans-plan-c");
  await fsWrote(page, "plan-c", {kind: "written"});
  await page.clock.fastForward(45000 - 1000);
  assert.match(await page.textContent(".sheet .abox"), /Written: it shows here in a moment/, "gave up before the question had time to come");
  await page.clock.fastForward(2000);
  const box = await page.textContent(".sheet .abox");
  assert.match(box, /The question hasn't shown up here\. Jump to its terminal to see what it needs\./);
  assert.doesNotMatch(box, /Written: it shows here/);
  assert.equal(await page.locator(".sheet .abox .spin").count(), 0, "a spinner with nothing to wait for");
  await page.evaluate(() => mc.bell(1, false, [{id: "w9", text: "plan-c: Push the rebased branch?", options: ["Push it", "Leave it"], ws: ["plan-c"], ts: 1}]));
  const late = await page.textContent(".sheet");
  assert.match(late, /plan-c: Push the rebased branch\?/, "a late question didn't replace the fallback");
  assert.doesNotMatch(late, /hasn't shown up/);
  const n = (await posts(page, "ask")).length;
  await page.evaluate(() => mc.bell(0, false, []));  // dismissed or answered elsewhere, the sheet still open: a new question is written
  assert.match(await page.textContent(".sheet .abox"), /Writing the question/, "a stale fallback stood in for a new question");
  assert.equal((await posts(page, "ask")).length, n + 1);
  await fsWrote(page, "plan-c", {kind: "written"});
  await page.keyboard.press("Escape");
  await page.evaluate(s => { s.pucks[2].step = "verified"; mc.update({...s, ts: 2}) }, s);
  await page.click("#fsans-plan-c");  // no reply at all (an older backend, a dropped ssh): the writing spinner gives up too
  await page.clock.fastForward(120000 + 1000);
  assert.match(await page.textContent(".sheet .abox"), /The question hasn't shown up here\. Jump to its terminal/);
  await fsWrote(page, "plan-c", {kind: "written"});  // a reply after the deadline doesn't bring the spinner back
  assert.equal(await page.locator(".sheet .abox .spin").count(), 0);
  await page.keyboard.press("Escape");
  await page.click("#fsans-plan-c");  // an older backend ignores --write: the agent's prompt is no question written
  assert.match(await page.textContent(".sheet .abox"), /Writing the question/, "Answer again after the deadline didn't ask again");
  await fsWrote(page, "plan-c", {kind: "prompt", question: "Rebased locally. Push it?", options: []});
  assert.match(await page.textContent(".sheet .abox"), /couldn't be written: nothing was written\. Jump to its terminal/);
  await page.keyboard.press("Escape");
  await page.evaluate(s => { s.pucks[0].agent = {...s.pucks[0].agent, state: "waiting", last: "Which units?"}; mc.update({...s, ts: 9}) }, s);
  await page.click("#fsans-plan-c");
  await fsWrote(page, "plan-c", {kind: "written"});
  assert.equal(await page.evaluate(() => !!ui.fsWrite["plan-c"]?.timer), true);
  await page.focus("#ahead");
  await page.keyboard.press("j");  // on to the next agent waiting: the card it leaves is settled, so it goes, with no timer left behind
  assert.deepEqual(await page.evaluate(() => [ui.answering, ui.fsWrite["plan-c"] === undefined]), ["plan-a", true]);
  assert.deepEqual(page._errs || [], []);
});
test("full send: a reply being sent or a chat keeps its own box once its agent stops waiting; nothing is written over it", async page => {
  const s = fsSnap();
  Object.assign(s.pucks[2], {state: "needs", agent: {...s.pucks[2].agent, state: "waiting", last: "Which units?", asking: {agent: "claude", kind: "reply", text: "Which units?", cmd: ""}}});
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  await page.click("#fsans-plan-c");
  await page.evaluate(() => mc.asked({name: "plan-c", kind: "prompt", question: "Which units?", options: []}));
  await page.evaluate(() => { askOf("plan-c").sending = true });
  await page.evaluate(s => { Object.assign(s.pucks[2], {state: "raised", agent: {...s.pucks[2].agent, state: "working", asking: null}}); mc.update({...s, ts: 3}) }, s);
  assert.equal((await posts(page, "ask")).filter(m => m.name === "plan-c").length, 1, "a question was written over the reply being sent");
  assert.equal(await page.locator(".sheet .abox .shd small").filter({hasText: "greenlight is writing one"}).count(), 0);
  await page.evaluate(() => { askOf("plan-c").sending = false; askOf("plan-c").chat = {thread: [], tried: true, at: Date.now()} });
  await page.evaluate(s => mc.update({...s, ts: 4}), s);
  assert.equal((await posts(page, "ask")).filter(m => m.name === "plan-c").length, 1, "a question was written over the chat");
  assert.deepEqual(page._errs || [], []);
});
test("answer: a long reply keeps its closing question in view (Full send and the workspace page); Full message shows the rest", async page => {
  const s = fsSnap(), ask = "Which units do you choose for queue latency metrics: milliseconds or seconds?";
  const said = "Seconds are the Prometheus base unit. " + "Milliseconds read better at the point of authoring. ".repeat(80) + "\n\n" + ask;  // the real run: one 4000-char paragraph, then the ask
  Object.assign(s.pucks[2], {state: "needs", agent: {...s.pucks[2].agent, state: "waiting", last: said.slice(-400), asking: {agent: "claude", kind: "reply", text: ask, cmd: ""}}});  // dash.hold_reply's row
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  await page.click(".fsrow[data-fs='plan-c'] .fsws");
  await page.evaluate(said => mc.asked({name: "plan-c", kind: "prompt", question: said, options: []}), said);
  for (const where of [".fslog .fsans", "#main .abox"]) {
    if (where === "#main .abox") await page.evaluate(() => openPage("plan-c"));
    const box = page.locator(where).first();
    assert.equal(await box.locator(".aq").textContent(), ask, `${where}: the question shows, not the paragraph before it`);
    await box.locator("button.afull:has-text('Full message')").click();
    const full = await box.locator(".aq").textContent();
    assert.ok(full.startsWith("Seconds are the Prometheus base unit.") && full.endsWith(ask), `${where}: Full message has all of it`);
    await box.locator("button.afull:has-text('Less')").click();
  }
});
test("full send: the workspace page's toggle hands it to Chief and back from the keyboard", async page => {
  await page.focus(".cell[data-name='plan-b']"); await page.keyboard.press("Enter");
  await page.waitForSelector("#wp-fullsend");
  assert.equal(await page.getAttribute("#wp-fullsend", "aria-pressed"), "false");
  await page.focus("#wp-fullsend"); await page.keyboard.press("Enter");
  assert.equal(await page.getAttribute("#wp-fullsend", "aria-pressed"), "true");
  await page.focus("#wp-fullsend"); await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "fullsend")).map(m => [m.op, m.name]), [["on", "plan-b"], ["off", "plan-b"]]);
  assert.deepEqual(await posts(page, "fullsend"), [{cmd: "fullsend", op: "on", name: "plan-b"}, {cmd: "fullsend", op: "off", name: "plan-b"}]);
});
test("full send: a failed return puts the row back", async page => {
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, fsSnap());
  await page.hover(".fsrow[data-fs='plan-c']"); await page.click("#fsret-plan-c");
  assert.equal(await page.locator(".fsrow[data-fs='plan-c']").count(), 0);
  await page.evaluate(() => mc.fullsend({ok: false, name: "plan-c", error: "host unreachable"}));
  assert.equal(await page.locator(".fsrow[data-fs='plan-c']").count(), 1, "the failed return left it off the table");
  assert.equal(await page.locator(".cell[data-name='plan-c']").count(), 0);
  assert.match(await page.textContent(".toast"), /host unreachable/);
});
test("full send: a full kept log says its tiles count only it; Esc clears the selection before a hidden Overview drill", async page => {
  const s = fsSnap(), now = Math.floor(Date.now() / 1000);
  s.pucks.push(...["s-1", "s-2", "s-3"].map(n => puck(n, n, "working")));
  s.pucks[2].activity = Array.from({length: 500}, (_, k) => ({ts: now - k * 20, kind: "dispatch", summary: "run " + k}));  // issue 616: FS_KEPT raised from 100 to 500
  await page.evaluate(s => mc.update(s), s);
  await page.click("#main .fan .hub");  // into the stack (or open it: then drill in as its breadcrumb would)
  if (!(await page.evaluate(() => ui.drill))) await page.evaluate(() => drill(stackUp(shown()).find(p => p.members).name));
  const d = await page.evaluate(() => ui.drill);
  assert.ok(d, "no drill to keep");
  await page.click("#fsbox");
  assert.equal(await page.locator(".fsfl[data-fs='plan-c'] .fsbar.cut").count(), 1, "a fleet row cut short at 500 moves has no dashed start");
  await page.click(".fsrow[data-fs='plan-c']");
  assert.equal(await page.textContent(".fskept"), "From the last 500 moves");
  assert.match(await page.textContent("#fs-sum"), / · 500 runs · /);
  assert.match(await page.textContent(".fswh b"), /in the last 500 moves$/, "a full kept log says where the strip starts");
  await page.keyboard.press("Escape");
  assert.equal(await page.evaluate(() => ui.fsSel), null, "Esc went to the hidden drill");
  assert.equal(await page.evaluate(() => ui.drill), d);
  s.pucks[2].activity = s.pucks[2].activity.slice(0, 150);  // past old 100-move cap: still not truncated
  await page.evaluate(s => mc.update({...s, ts: 5}), s);
  assert.equal(await page.locator(".fsfl[data-fs='plan-c'] .fsbar.cut").count(), 0, "150 moves is under the 500-move cap");
  await page.click(".fsrow[data-fs='plan-c']");
  assert.equal(await page.locator(".fskept").count(), 0, "a 150-move log isn't truncated");
  await page.keyboard.press("Escape");
  s.pucks[2].activity = s.pucks[2].activity.slice(0, 40);
  await page.evaluate(s => mc.update({...s, ts: 6}), s);
  await page.click(".fsrow[data-fs='plan-c']");
  assert.equal(await page.locator(".fskept").count(), 0, "a short log isn't a total");
});
test("full send: a parked workspace in full send isn't in Show parked; the empty board says Everything only when it's true", async page => {
  const s = fsSnap(); s.pucks[2].hidden = true; s.pucks[1].hidden = true;  // plan-b parked, plan-c parked and Chief's
  await page.evaluate(s => mc.update(s), s);
  assert.equal(await page.textContent("#foot button.rescan:has-text('parked')"), "Show parked (1)");
  await page.evaluate(() => fullSend(["plan-a"], true));  // the board shows nothing: plan-b is parked, not Chief's
  assert.doesNotMatch(await page.textContent("#main"), /Everything is in full send/);
  assert.match(await page.textContent("#main"), /No workspaces in this view/);
  await page.evaluate(() => fullSend(["plan-b"], true));
  assert.match(await page.textContent("#main"), /Everything is in full send/);
  await page.evaluate(() => { const p = puckOf("plan-a"); ui.acting[wsKey(p)] = {name: p.name, host: "", path: p.path || "", at: Date.now(), done: 0}; ui.fsing["plan-a"] = false; render() });  // one comes back mid-action
  assert.match(await page.textContent("#main"), /Working on it/);
});
test("full send: with none in it, the view says how to start and goes back to the Overview", async page => {
  assert.equal(await page.isVisible("#fsbox"), false, "a box with nothing behind it");
  await page.evaluate(() => mc.paletteAction("view", "fullsend"));  // a stored view, or the last one left while you watched
  assert.equal(await page.textContent(".fsempty h2"), "Nothing in full send");
  assert.equal(await page.textContent(".fsempty p"), "Drag a workspace onto Full send, or turn it on from its page. Chief drives it to merge and asks you only when it has to.");
  await page.click(".fsempty button:has-text('Go to Overview')");
  assert.equal(await page.evaluate(() => ui.view), "overview");
  assert.ok(await page.isVisible(".cell[data-name='plan-a']"));
  // all of them handed over: the board says where they went
  await page.evaluate(() => fullSend(["plan-a", "plan-b"], true));
  assert.match(await page.textContent("#main"), /Everything is in full send/);
  await page.click("#main .empty button:has-text('Go to Full send')");
  assert.deepEqual(await page.$$eval(".fsrow", es => es.map(e => e.dataset.fs)), ["plan-a", "plan-b"]);
});
test("Agents show by default; Hide sticks, and a window that was told to hide them stays hidden", async page => {
  assert.deepEqual(await page.$$eval(".agents .acard", es => es.map(e => e.dataset.name)), ["plan-a", "plan-b"], "a fresh window shows every live agent, the one waiting on a 'needs' workspace too");
  assert.equal(await page.getAttribute(".agents button.fold", "aria-expanded"), "true");
  await page.click(".agents button.fold");
  assert.equal(await page.locator(".agents .acard").count(), 0, "Hide folds them");
  assert.equal(await page.evaluate(() => localStorage.getItem("agentsFolded")), "1");
  const hid = await boot(page.context().browser(), {agentsFolded: "1"});
  try {
    assert.equal(await hid.locator(".agents .acard").count(), 0, "a stored Hide is kept");
    assert.match(await hid.textContent(".agents button.fold"), /^Show 2 agents\b/);
  } finally { await hid.close() }
});

test("Agents strip: working and waiting agents on 'needs' and 'raised' workspaces show, and the counts match the cards", async page => {
  const ws = (name, state, agent, type = "claude") => { const b = puck(name, name, agent); return {...b, state, agent: {...b.agent, type, last: ""}} };
  const pucks = [ws("ask-work", "needs", "working"), ws("ask-wait", "needs", "waiting"), ws("raise-work", "raised", "working"), ws("raise-wait", "raised", "waiting"),
    ws("quiet-work", "quiet", "working"), ws("idle-a", "working", "idle"), ws("idle-b", "done", "idle"), ws("down", "crashed", "idle"), ws("none", "working", "idle", ""), ws("back-up", "crashed", "working"), {...ws("back-ask", "crashed", "waiting"), step: "ci_green"}];  // its own step: three alike would stack into one hex
  await page.evaluate(s => { window.mc.update(s); ui.agentsFolded = false; ui.q = ""; render() }, {...SNAP, pucks});
  const cards = () => page.$$eval(".agents .acard", es => es.map(e => e.dataset.name).sort());
  const pills = () => page.$$eval(".agents .shead .pill", es => es.map(e => e.textContent));
  const live = ["ask-wait", "ask-work", "back-ask", "back-up", "quiet-work", "raise-wait", "raise-work"];
  assert.deepEqual(await cards(), live, "agents on 'needs' and 'raised' workspaces show");
  assert.deepEqual(await pills(), ["Working 4", "3 need you"], "the pills count the cards");
  assert.equal(await page.textContent(".agents .crash"), "3 crashed", "the chip counts crashed workspaces, as the footer does");
  assert.equal(await page.evaluate(() => counts().crashed), 3, "counts(), which feeds the map's legend and the footer, agrees");
  assert.equal(await page.locator(".agents .shead .muted").count(), 0, "no 'No agents working' line while agents work");
  for (const [n, says] of [["ask-work", /Claude is working/], ["raise-work", /Claude is working/], ["ask-wait", /Claude is waiting/], ["raise-wait", /Claude is waiting/], ["down", /Claude crashed/], ["back-up", /Claude is working/], ["back-ask", /Claude is waiting/]]) {  // each hex's hover card reads the state the strip shows
    await page.mouse.move(1, 1); await page.waitForSelector("#hcard", {state: "hidden", timeout: 2000});  // the last card can cover the next hex
    await page.hover(`.cell[data-name='${n}']`);
    assert.match(await page.textContent("#hcard"), says, n);
  }
  await page.click(".agents .crash");
  assert.deepEqual(await page.$$eval("#main .cell:not(.dim)", es => es.map(e => e.dataset.name).sort()), ["back-ask", "back-up", "down"], "the chip lights the workspaces it counted");
  assert.deepEqual(await cards(), ["back-ask", "back-up"], "the ones whose agent is live again keep their cards");
  assert.equal(await page.textContent(".agents .acard[data-name='back-ask'] .open"), "Answer", "a waiting agent on a crashed workspace is asked, not inspected");
  assert.deepEqual(await pills(), ["Working 1", "1 needs you"], "and the pills follow the chip's filter");
  await page.evaluate(() => { ui.q = ""; render() });  // clear the chip's search
  await page.click(".agents button.fold");
  assert.equal(await page.locator(".agents .acard").count(), 0, "Hide folds them");
  assert.match(await page.textContent(".agents button.fold"), /^Show 7 agents\b/, "the fold counts them all");
  await page.evaluate(() => { ui.agentsFolded = false; ui.q = "raise-"; renderMain() });
  assert.deepEqual(await cards(), ["raise-wait", "raise-work"], "a search narrows the cards");
  assert.deepEqual(await pills(), ["Working 1", "1 needs you"], "and the pills with them");
  assert.equal(await page.locator(".agents .shead .muted").count(), 0, "no empty line while some match");
  await page.evaluate(() => { ui.q = "zzz-nothing"; renderMain() });
  assert.equal(await page.textContent(".agents .shead .muted"), "No agents match the search", "a search that hides them isn't 'No agents working'");
  await page.evaluate(() => { ui.q = ""; window.mc.update({...ui.snap, pucks: ui.snap.pucks.filter(p => !["working", "waiting"].includes(p.agent.state))}); render() });
  assert.equal(await page.textContent(".agents .shead .muted"), "No agents working · 2 idle", "idle: agents neither working nor waiting, the crashed one left to its chip");
  const det = await boot(page.context().browser());
  try {  // the detached Agents window: the same agents, plus the crashed ones as cards
    await det.evaluate(s => { window.mc.update(s); ui.only = "agents"; ui.agentsFolded = false; render() }, {...SNAP, pucks});
    assert.deepEqual(await det.$$eval(".agents .acard", es => es.map(e => e.dataset.name).sort()), [...live, "down"].sort());
    assert.deepEqual(await det.$$eval(".agents .shead .pill", es => es.map(e => e.textContent)), ["Working 4", "3 need you"]);
    await det.evaluate(() => { ui.q = "down"; renderMain() });
    assert.deepEqual(await det.$$eval(".agents .acard", es => es.map(e => e.dataset.name)), ["down"], "a search can leave only a crashed card");
    await det.evaluate(() => { ui.q = "zzz-nothing"; renderMain() });
    assert.equal(await det.textContent(".agents .shead .muted"), "No agents match the search", "a search that hides the crashed card says so");
    assert.deepEqual(det._errs, []);
  } finally { await det.close() }
  assert.deepEqual(page._errs, []);
});

test("Agent cards keep one size in a grid; the shelf folds back; no null in the bar", async page => {
  const run = k => ({...SNAP.pucks[1], name: "run-" + k, path: "/w/run-" + k, sig: "r" + k, steps: ["mr_open", "ci_green", "merge"], step_index: 1});
  const wait = k => ({...SNAP.pucks[1], name: "waiting-on-review-" + k, path: "/w/q" + k, sig: "q" + k, state: "quiet", agent: {...SNAP.pucks[1].agent, state: "idle"}});
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [...SNAP.pucks, ...["c", "d", "e"].map(run), ...Array.from({length: 14}, (_, k) => wait(k))]});
  await page.evaluate(() => { ui.agentsFolded = false; render() });
  const box = await page.$$eval(".acard", es => es.map(e => e.getBoundingClientRect()).map(r => [Math.round(r.width), Math.round(r.top)]));
  assert.equal(box.length, 5, "plan-a's waiting agent, plan-b's and the three runs");
  assert.ok(new Set(box.map(b => b[1])).size < 4 && box.every(b => b[0] >= 420), `a wide pane puts cards side by side: ${JSON.stringify(box)}`);
  assert.equal(await page.locator(".acard[data-name='run-c'] .segs span").count(), 3, "the progress bar has a segment per step");
  await page.click(".shrow .chip.more");
  await page.click(".shrow .chip.more:has-text('Show less')");
  assert.match(await page.textContent(".shrow .chip.more"), /^\+\d+ more$/, "Show less didn't fold the shelf");
  await page.evaluate(() => { ui.away = ["console"]; render() });
  assert.equal(await page.evaluate(() => document.getElementById("bar").textContent.includes("null")), false, "an empty bar slot printed null");
});

test("hover card: Answer opens the question's sheet; Tab from the hex enters the card, Esc goes back to the hex", async page => {
  await page.focus(".cell[data-name='plan-a']");
  await page.waitForSelector("#hcard[data-name='plan-a']");
  await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => document.getElementById("hcard").contains(document.activeElement)), true, "Tab didn't enter the card");
  await page.keyboard.press("Escape");
  assert.deepEqual(await page.evaluate(() => [!!document.getElementById("hcard"), document.activeElement.dataset.name]), [false, "plan-a"]);
  await page.evaluate(() => document.body.append(hoverCard(puckOf("plan-a"))));
  await page.focus("#hcard .hacts button:has-text('Answer')"); await page.keyboard.press("Enter");  // no mouse: a pointer crossing a hex swaps the card under the click (the flake)
  assert.equal(await page.evaluate(() => [!!document.getElementById("hcard"), !!document.getElementById("areply")].join()), "false,true");
});

test("hover card: it closes when WebKit reports the pointer leaving a hex redrawn under it from an ancestor", async page => {
  await page.hover(".cell[data-name='plan-a']");
  await page.waitForSelector("#hcard[data-name='plan-a']");
  // WebKit sends no mouseover to a node redrawn under a still pointer, so leaving it, the mouseout comes from <main>, not from inside the hex.
  await page.evaluate(() => {
    const main = document.getElementById("main"), bar = document.getElementById("bar"), at = {bubbles: true, clientX: 5, clientY: 5};
    main.dispatchEvent(new MouseEvent("mouseout", {...at, relatedTarget: bar}));
    bar.dispatchEvent(new MouseEvent("mouseover", {...at, relatedTarget: main}));
  });
  await page.waitForSelector("#hcard", {state: "detached", timeout: 2000});
});

test("widgets: a small text tile offers More only when its text is cut, and More opens all of it", async page => {
  const [long, short] = await page.evaluateHandle(() => [60, 2].map(n => document.body.appendChild(Object.assign(widget({widget: "text", props: {text: "word ".repeat(n).trim()}}, true), {style: "width:150px"})))).then(async a => [await a.getProperty("0"), await a.getProperty("1")]);
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
  assert.equal(await short.evaluate(e => !!e.querySelector(".w-more")), false, "More on a text that fits");
  await long.evaluate(e => e.querySelector(".w-more").click());
  assert.equal(await long.evaluate(e => e.querySelector(".w-more").textContent + e.querySelector(".w-text").classList.contains("open") + e.textContent.includes("word ".repeat(59))), "Lesstruetrue");
});

test("toast: it floats over the map, which keeps its size", async page => {
  const h0 = await page.evaluate(() => document.getElementById("main").clientHeight);
  await page.evaluate(() => note("Merged !12 into main", "Squash"));
  assert.ok(await page.$(".toast"));
  assert.equal(await page.evaluate(() => document.getElementById("main").clientHeight), h0, "the toast took a row from the map");
});

test("drag: the map stays put, and the drop lands where the dock rail is drawn", async page => {
  const b = await page.locator(".cell[data-name='plan-b']").boundingBox();
  const a0 = await page.locator(".cell[data-name='plan-a']").boundingBox();
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2); await page.mouse.down();
  await page.mouse.move(b.x + b.width / 2 + 40, b.y + b.height / 2 + 40, {steps: 3});
  assert.deepEqual(await page.locator(".cell[data-name='plan-a']").boundingBox(), a0, "the map moved under the drag");
  assert.equal(await page.textContent(".ghost .gl"), "Drag to chat or Park · Esc cancels", "the caption promised a drop that isn't there");
  assert.ok(await page.evaluate(() => [...document.querySelectorAll("main .btn")].every(b => b.getBoundingClientRect().right <= document.getElementById("dock").getBoundingClientRect().left)), "the rail covers a button");
  const d = await page.evaluate(() => { const r = document.getElementById("dock").getBoundingClientRect(); return {x: r.left + r.width / 2, y: r.top + r.height / 2} });
  await page.mouse.move(d.x, d.y, {steps: 5});
  assert.match(await page.textContent(".ghost .gl"), /^Release to add .* to chat$/);
  await page.mouse.up();
  assert.deepEqual(await page.evaluate(() => ui.dock.map(x => x.key)), ["plan-b"]);
});

test("toast: hovering it holds the 5s timer, leaving restarts it", async page => {
  await page.clock.install();
  await page.evaluate(() => note("Merged !12 into main", "Squash"));
  await page.hover(".toast");
  await page.clock.fastForward(20000);
  assert.ok(await page.$(".toast"), "the toast left while hovered");
  await page.mouse.move(5, 300);
  await page.clock.runFor(2000);  // the 1s re-check sees it let go: it gets its whole 5s again, not dismissal
  assert.ok(await page.$(".toast"), "let go after reading, the toast went at the next re-check");
  await page.clock.runFor(5000);
  assert.equal(await page.$(".toast"), null);
});

test("connecting failed: Open settings asks the app for its Settings window", async page => {
  await page.clock.install();
  await page.evaluate(() => { ui.snap = null; armConn(); render() });
  await page.clock.fastForward(15000);
  await page.click("#connset");
  assert.equal((await posts(page, "settings")).length, 1);
});

test("dock: clicking a docked workspace opens it, its × takes it out of the chat", async page => {
  await page.evaluate(() => { ui.dock = [{key: "plan-b", item: ui.snap.pucks[1]}]; renderDock() });
  await page.click("#dock .dopen");
  assert.equal(await page.evaluate(() => ui.page && ui.page.name), "plan-b");
  assert.equal(await page.evaluate(() => ui.dock.length), 1);
  await page.hover("#dock .dslot.full"); await page.click("#dock .dx");
  assert.equal(await page.evaluate(() => ui.dock.length), 0);
});

test("dock: the voice stage's attach link (mc.dock) docks a workspace once, by name, and tells the chat; an unknown name does nothing", async page => {
  await page.evaluate(() => { ui.dock = []; renderDock(); mc.dock("plan-b"); mc.dock("plan-b"); mc.dock("nope"); mc.dock("<img src=x onerror=alert(1)>") });
  assert.deepEqual(await page.evaluate(() => ui.dock.map(d => d.key)), ["plan-b"]);
  const ctx = (await posts(page, "context")).pop();
  assert.deepEqual(ctx.items.map(i => i.key), ["plan-b"]);
  assert.match(ctx.items[0].text, /workspace plan-b/);
  assert.equal(await page.locator("#dock .dslot.full").count(), 1);
});

test("list: Enter or Space on a row opens it; Enter on its Answer button doesn't also open the row", async page => {
  await page.evaluate(() => { ui.view = "list"; render() });
  await page.focus('.lrow[data-name="plan-b"]'); await page.keyboard.press(" ");
  assert.equal(await page.evaluate(() => ui.page && ui.page.name), "plan-b");
  await page.evaluate(() => { ui.page = null; ui.view = "list"; render() });
  await page.focus('.lrow[data-name="plan-a"] .lbtn'); await page.keyboard.press("Enter");
  assert.notEqual(await page.evaluate(() => ui.page && ui.page.name), "plan-a");
});

test("menu bar glance: a count opens the list filtered to it, its chip clears it; unknown keys (task, gone with New task) do nothing", async page => {
  await page.evaluate(s => {
    const merge = JSON.parse(JSON.stringify(s.pucks[1])); Object.assign(merge, {name: "plan-m", path: "/w/plan-m", state: "raised", step: "merge", sig: "m"});
    merge.agent.state = "idle"; mc.update({...s, pucks: [...s.pucks, merge]});
    ui.page = {name: "plan-b"}; render();
  }, JSON.parse(JSON.stringify(SNAP)));
  const rows = () => page.$$eval("#main .lrow[data-name]", es => es.map(e => e.dataset.name).sort());
  await page.evaluate(() => mc.glance("you"));
  assert.equal(await page.evaluate(() => [ui.view, ui.listOnly, ui.page]).then(JSON.stringify), JSON.stringify(["list", "you", null]), "a page in the way closes");
  assert.deepEqual(await rows(), ["plan-a", "plan-m"], "needs you: needs and your move");
  assert.equal(await page.textContent(".lchip[aria-pressed=true]"), "Needs you2");
  await page.evaluate(() => mc.glance("merge"));
  assert.deepEqual(await rows(), ["plan-m"], "ready to merge: at the merge step");
  await page.evaluate(() => mc.glance("working"));
  assert.deepEqual(await rows(), ["plan-b"], "a plain state filters as its own chip does");
  assert.equal(await page.locator(".lchip[aria-pressed=true]").count(), 1, "no second chip for a state filter");
  await page.evaluate(() => mc.glance("crashed"));
  assert.deepEqual(await rows(), [], "0-count state filter matches nothing");
  assert.equal(await page.textContent(".lchip[aria-pressed=true]"), "Crashed0", "0-count active state chip stays visible so it can be cleared");
  await page.click(".lchip[aria-pressed=true]");
  assert.equal(await page.evaluate(() => ui.listOnly), null, "clicking 0-count active chip clears it");
  await page.evaluate(() => mc.glance("merge"));
  await page.click(".lchip[aria-pressed=true]");
  assert.equal(await page.evaluate(() => ui.listOnly), null, "its chip clears it");
  assert.equal((await rows()).length, 3);
  for (const k of ["bogus", "task"]) {
    await page.evaluate(k => mc.glance(k), k);
    assert.equal(await page.evaluate(() => ui.listOnly), null, k);
  }
  assert.equal(await page.$(".sheetbg"), null, "glance(task) opened a sheet");
  assert.deepEqual(page._errs, []);
});

test("empty: no workspaces at all points at Chief (no button); a filter that hides them all offers Clear filters", async page => {
  await page.evaluate(s => window.mc.update({...s, pucks: []}), SNAP);
  assert.equal(await page.isDisabled("#bar .seg button >> nth=0"), true, "nothing to switch between");
  assert.equal(await page.$("#main .empty button"), null, "the empty page still has a New task button");
  assert.match(await page.textContent("#main .empty .ep"), /^Ask Chief in the chat to start a task/);
  await page.evaluate(s => { window.mc.update(s); ui.paths = ["/nowhere"]; render() }, SNAP);
  await page.click("#main .empty button:has-text('Clear filters')");
  assert.equal(await page.evaluate(() => ui.paths), null);
});
test("L1's pick filters by worktree path, not project name (a puck's project is its forge path)", async page => {
  await page.evaluate(s => { mc.update(s); mc.paths([s.pucks[0].path]) }, SNAP);
  assert.equal(await page.evaluate(s => s.pucks.filter(inView).length, SNAP), 1);
});
test("L1's pick takes in a workspace made after the terminal page's last trees: the snapshot's own trees match the picked repos", async page => {
  const [a, b] = SNAP.pucks, snap = {...SNAP, trees: [{path: a.path, project: "alpha"}, {path: b.path, project: "beta"}]};
  await page.evaluate(s => { mc.update({...s, trees: [s.trees[1]]}); mc.paths([], ["alpha"]) }, snap);  // stale: the app's paths predate plan-a's worktree
  assert.equal(await page.locator("#main .cell, #main .lrow").count(), 0, "not in the snapshot's trees yet: hidden");
  await page.evaluate(s => mc.update(s), snap);
  assert.deepEqual(await page.evaluate(s => s.pucks.filter(inView).map(p => p.name), snap), ["plan-a"], "the fresh trees bring it in; beta stays out");
  assert.equal(await page.locator(`#main .cell[data-name="plan-a"], #main .lrow[data-name="plan-a"]`).count(), 1, "and it's drawn");
  assert.deepEqual(await page.evaluate(() => mc.focus().paths), [a.path], "Chief's window scope sees it too");
  await page.evaluate(s => { mc.update(s); mc.paths([s.pucks[1].path]) }, snap);  // an app without repos: paths only, as before
  assert.deepEqual(await page.evaluate(s => s.pucks.filter(inView).map(p => p.name), snap), ["plan-b"]);
});
test("a workspace `ade worktree create` just started is a puck at once, never in the snapshot's trees: its repo puts it in the picked window", async page => {
  // dash.py snapshot lists a workspace once: as a puck (here, a goal-only one with a working agent), so trees never carry its path
  const fresh = {...puck("openai-live-voice", "Switch voice", "working"), repo: "greenlight", project: "octo/greenlight"};
  const old = {...SNAP.pucks[0], repo: "greenlight"}, other = {...SNAP.pucks[1], repo: "widgets"};
  const snap = {...SNAP, pucks: [old, other, fresh], trees: [{path: "/w/main", project: "greenlight", main: true}]};
  await page.evaluate(s => { mc.update(s); mc.paths([s.pucks[0].path, "/w/main"], ["greenlight"]) }, snap);  // the app's paths predate the new workspace
  assert.deepEqual(await page.evaluate(s => s.pucks.filter(inView).map(p => p.name), snap), ["plan-a", "openai-live-voice"], "in by its repo; widgets stays out");
  assert.equal(await page.locator(`#main .cell[data-name="openai-live-voice"]`).count(), 1, "its hex is drawn");
  await page.evaluate(() => { ui.agentsFolded = false; render() });
  const strip = await page.locator("#main section.agents").innerText();
  assert.ok(strip.includes("Switch voice"), "and its agent is in Agents: " + strip);
  const f = await page.evaluate(() => mc.focus());
  assert.ok(f.paths.includes(fresh.path) && !f.paths.includes(other.path), "Chief's window scope has its path");
  assert.deepEqual(f.repos, ["greenlight"], "and the repos, so the BOARD takes in one made after this focus");
  await page.evaluate(() => mc.paths(null, null));
  assert.equal(await page.evaluate(() => mc.focus().repos), null, "all projects: no scope");
});
test("mc.paths before mc.update keeps Connecting until the snapshot arrives and draws only the picked project on first paint", async page => {
  const fresh = await page.context().browser().newPage({viewport: {width: 1300, height: 900}});
  await fresh.addInitScript(() => { window.__posts = []; window.webkit = {messageHandlers: {mc: {postMessage: m => window.__posts.push(m)}}} });
  await fresh.goto(PAGE);
  const a = {...SNAP.pucks[0], repo: "greenlight"}, b = {...SNAP.pucks[1], repo: "widgets"};
  const snap = {...SNAP, pucks: [a, b], trees: [{path: a.path, project: "greenlight"}, {path: b.path, project: "widgets"}]};
  await fresh.evaluate(p => mc.paths([p], ["greenlight"]), a.path);
  assert.equal(await fresh.locator("#main .empty").count(), 1, "still Connecting before snapshot");
  assert.equal(await fresh.locator("#main .cell, #main .lrow").count(), 0, "no hexes before snapshot");
  await fresh.evaluate(s => mc.update(s), snap);
  assert.deepEqual(await fresh.locator("#main .cell").evaluateAll(els => els.map(e => e.dataset.name)), [a.name], "only greenlight drawn on first paint");
  await fresh.close();
});
test("L1's Open projects: the terminal page's tiles; ticking a project posts it, All projects unticks", async page => {
  const L = [{id: "a", name: "Alpha", color: "#FF9F0A", repos: ["x/a"], busy: 1}, {id: "", name: "No Man's Land", color: "#8E8E93", repos: [], busy: 0}];
  await page.evaluate(L => mc.pickProjects(L, null), L);
  assert.equal(await page.locator("#pp label.tile").count(), 3, "All projects + 2");
  assert.match(await page.textContent("#pp .tile >> nth=1"), /1 repo · 1 agent working/);
  await page.click("#pp .tile >> nth=1"); assert.equal(await page.isChecked("#pp .tile input >> nth=0"), false, "picking one unticks All");
  await page.click("#pp button.pri");
  assert.deepEqual(await page.evaluate(() => __posts.filter(m => m.cmd === "project").pop()), {cmd: "project", only: ["a"]});
  assert.equal(await page.isHidden("#pp"), true);
});
test("L1's Open projects returns to All when the last project is unticked", async page => {
  const L = [{id: "a", name: "Alpha", color: "#FF9F0A", repos: ["x/a"], busy: 0}];
  await page.evaluate(L => mc.pickProjects(L, ["a"]), L);
  await page.click("#pp .tile input >> nth=1");
  assert.equal(await page.isChecked("#pp .tile input >> nth=0"), true);
  await page.click("#pp button.pri");
  assert.deepEqual(await page.evaluate(() => __posts.filter(m => m.cmd === "project").pop()), {cmd: "project", only: null});
});
test("L1's Open projects, New window: posts window with the ticked projects (not project), ⌘⇧N asks the app for it", async page => {
  const L = [{id: "a", name: "Alpha", color: "#FF9F0A", repos: ["x/a"], busy: 0}, {id: "b", name: "Beta", color: "#0969DA", repos: ["x/b"], busy: 0}];
  await page.evaluate(() => { __posts.length = 0 });
  await page.evaluate(L => mc.pickProjects(L, ["a"], false), L);  // ⌘⇧N's dialog: New window pressed, this window's pick ticked
  assert.equal(await page.getAttribute("#pp .seg button >> nth=0", "aria-pressed"), "true", "New window is the mode");
  assert.match(await page.textContent("#pp button.pri"), /Open window/);
  await page.click("#pp .tile input >> nth=1"); await page.click("#pp .tile input >> nth=2");  // untick Alpha, tick Beta
  await page.click("#pp button.pri");
  const posts = await page.evaluate(() => __posts.filter(m => m.cmd === "window" || m.cmd === "project"));
  assert.deepEqual(posts, [{cmd: "window", only: ["b"]}], "a new window with Beta; this window's pick untouched");
  await page.evaluate(L => mc.pickProjects(L, null, true), L);
  await page.click("#pp .seg button >> nth=0"); await page.click("#pp button.pri");
  assert.deepEqual(await page.evaluate(() => __posts.filter(m => m.cmd === "window").pop()), {cmd: "window", only: null}, "All projects: null");
  await page.keyboard.press("Meta+Shift+N");
  assert.ok(await page.evaluate(() => __posts.some(m => m.cmd === "pickNew")), "⌘⇧N posts pickNew");
});
test("terminal: arrows move between tabs, Enter opens the focused one", async page => {
  const tp = await page.context().browser().newPage({viewport: {width: 760, height: 460}});
  await tp.addInitScript(() => { window.webkit = {messageHandlers: {term: {postMessage: m => (window.__term = window.__term || []).push(m)}}} });
  await tp.goto(TERM_PAGE);
  await tp.waitForFunction(() => (window.__term || []).some(m => m.cmd === "ready"), null, {timeout: 8000});
  await tp.evaluate(() => term.restore(null));  // the app's answer to ready: no saved layout
  await tp.evaluate(() => { newTab(); show(tabs[0]) });
  await tp.focus(".tab"); await tp.keyboard.press("ArrowRight");
  assert.equal(await tp.evaluate(() => [...document.querySelectorAll(".tab")].indexOf(document.activeElement)), 1, "focus moved to tab 2");
  assert.equal(await tp.evaluate(() => tabs.indexOf(cur)), 0, "arrows only move focus");
  await tp.keyboard.press("Enter");
  assert.equal(await tp.evaluate(() => tabs.indexOf(cur)), 1, "Enter opened tab 2");
  await tp.close();
});

test("bridge: the app's theme colors restyle surfaces and chrome, never the state colors", async page => {
  const look = () => page.evaluate(() => { const r = getComputedStyle(document.documentElement), b = document.querySelector("#tbtn") || document.body.appendChild(Object.assign(document.createElement("button"), {id: "tbtn", className: "btn go"}));
    return {bg: r.getPropertyValue("--bg").trim(), orange: r.getPropertyValue("--orange").trim(), red: r.getPropertyValue("--red").trim(), blue: r.getPropertyValue("--blue").trim(),
            btn: b && getComputedStyle(b).backgroundColor} });
  const before = await look();
  await page.evaluate(() => { const s = document.documentElement.style; s.setProperty("--mc-bg", "#2E3440"); s.setProperty("--mc-accent", "#FF0000"); s.setProperty("--mc-on-accent", "#111113") });
  const after = await look();
  assert.equal(after.bg, "#2E3440");
  assert.equal(before.btn, "rgb(0, 130, 58)", "no theme: the primary button is Signal green (brand/DESIGN.md accent.solid, light)");
  assert.equal(after.btn, "rgb(255, 0, 0)", "the primary button takes the theme accent");
  assert.deepEqual([after.orange, after.red, after.blue], [before.orange, before.red, before.blue], "a theme accent changed a state color");
});

test("terminal: a tab whose title is just ~ is named by the folder its shell is in", async page => {
  const tp = await page.context().browser().newPage({viewport: {width: 760, height: 460}});
  await tp.addInitScript(() => { window.webkit = {messageHandlers: {term: {postMessage: m => (window.__term = window.__term || []).push(m)}}} });
  await tp.goto(TERM_PAGE);
  await tp.waitForFunction(() => (window.__term || []).some(m => m.cmd === "ready"), null, {timeout: 8000});
  await tp.evaluate(() => term.restore(null));  // the app's answer to ready: no saved layout
  await tp.evaluate(() => { const id = window.__term.find(m => m.cmd === "open").id; term.feed(id, btoa("\x1b]2;me@devbox:~\x07\x1b]7;file://devbox/home/me/w/retry-stuck-outbounds\x07$ ")) });
  assert.equal(await tp.textContent(".tab.on .nm"), "retry-stuck-outbounds");
  await tp.close();
});

test("terminal: keys send what Ghostty sends, and ⌘K / ⌘A / ⌘F / ⌘V / panes act like Ghostty's", async page => {
  const tp = await page.context().browser().newPage({viewport: {width: 1000, height: 600}});
  await tp.addInitScript(() => { window.webkit = {messageHandlers: {term: {postMessage: m => (window.__term = window.__term || []).push(m)}}} });
  await tp.goto(TERM_PAGE);
  await tp.waitForFunction(() => (window.__term || []).some(m => m.cmd === "ready"), null, {timeout: 8000});
  await tp.evaluate(() => term.restore(null));
  await tp.click(".pane canvas");
  const sent = async (keys, fn) => { await tp.evaluate(() => window.__term.length = 0); for (const k of keys) await (fn ? tp.evaluate(fn, k) : tp.keyboard.press(k));
    return tp.evaluate(() => window.__term.filter(m => m.cmd === "in").map(m => m.d).join("")) };
  const want = {"Shift+Tab": "\x1b[Z", "Shift+Enter": "\n", "Alt+ArrowLeft": "\x1bb", "Alt+ArrowRight": "\x1bf", "Alt+Backspace": "\x1b\x7f",
    "Meta+ArrowLeft": "\x01", "Meta+ArrowRight": "\x05", "Meta+Backspace": "\x15", "Meta+Home": "", "Meta+q": "", "Control+c": "\x03", "Control+v": "\x16", "Control+i": "\t", "Control+m": "\r", "Control+BracketLeft": "\x1b", "Enter": "\r", "Tab": "\t"};
  for (const [k, d] of Object.entries(want)) assert.equal(await sent([k]), d, k);
  // ⌥ without macos-option-as-alt types the character macOS makes (CDP can't produce ∫ from ⌥B, so this one is synthetic)
  assert.equal(await sent([0], () => document.activeElement.dispatchEvent(new KeyboardEvent("keydown", {key: "∫", code: "KeyB", altKey: true, bubbles: true, cancelable: true}))), "∫");
  await tp.evaluate(() => { let s = ""; for (let i = 0; i < 60; i++) s += `line${i} Needle needle\r\n`; cur.focus.t.write(s) });
  await tp.waitForTimeout(100);
  assert.ok(await tp.evaluate(() => cur.focus.t.getScrollbackLength() > 0));
  assert.equal(await sent(["Meta+k"]), "\x0c", "⌘K has the shell redraw");
  assert.equal(await tp.evaluate(() => cur.focus.t.getScrollbackLength()), 0, "⌘K clears the scrollback");
  await tp.evaluate(() => { let s = ""; for (let i = 0; i < 60; i++) s += `line${i} Needle needle\r\n`; cur.focus.t.write(s) });
  await tp.waitForTimeout(100);
  await tp.keyboard.press("Meta+a");
  assert.ok(await tp.evaluate(() => { const s = cur.focus.t.getSelection(); return s.startsWith("line0 ") && s.includes("line59") }), "⌘A takes the whole history");
  await tp.keyboard.press("Meta+f"); await tp.keyboard.type("Needle");
  assert.equal(await tp.textContent("#fn"), "1 of 60", "a capital matches case");
  await tp.keyboard.press("Enter");
  assert.equal(await tp.evaluate(() => cur.focus.t.getSelection()), "Needle");
  assert.equal(await tp.evaluate(() => cur.focus.t.buffer.active.getLine(fnd.hits[fnd.i].y).translateToString(true)), "line58 Needle needle", "↵ goes older");
  await tp.keyboard.press("Escape");
  assert.equal(await tp.evaluate(() => $("find").hidden), true);
  await tp.evaluate(() => window.__term.length = 0);
  await tp.evaluate(() => { const dt = new DataTransfer(); dt.setData("text/plain", "a\nb"); cur.focus.t.write("\x1b[?2004h");
    setTimeout(() => cur.focus.box.querySelector("textarea").dispatchEvent(new ClipboardEvent("paste", {clipboardData: dt, bubbles: true, cancelable: true})), 50) });
  await tp.waitForTimeout(150);
  assert.equal(await tp.evaluate(() => window.__term.filter(m => m.cmd === "in").map(m => m.d).join("")), "\x1b[200~a\rb\x1b[201~", "⌘V pastes once, bracketed");
  await tp.keyboard.press("Meta+d"); await tp.waitForTimeout(150);
  const [a, b] = await tp.evaluate(() => paneOf(cur).map(p => p.id));
  await tp.keyboard.press("Meta+Alt+ArrowLeft");
  assert.equal(await tp.evaluate(() => cur.focus.id), a, "⌘⌥← focuses the pane on the left");
  await tp.keyboard.press("Meta+Shift+Enter");
  assert.equal(await tp.evaluate(id => panes.get(id).box.getBoundingClientRect().width, b), 0, "⌘⇧↵ zooms the focused pane");
  await tp.close();
});

test("Chief's picks: the hexes its reply is about get the ring, the rest dims; [] or a click on one clears", async page => {
  const name = await page.evaluate(() => document.querySelector(".cell").dataset.name);
  await page.evaluate(n => window.mc.pick([n, "not-a-workspace"]), name);
  assert.ok(await page.$(".fieldwrap.picking"), "the hive steps back");
  assert.deepEqual(await page.$$eval(".cell.picked", e => e.map(c => c.dataset.name)), [name]);
  assert.equal(await page.$eval("#hcard", e => e.dataset.name), name, "one picked hex on screen: its card opens");
  await page.evaluate(() => window.mc.pick([]));
  assert.ok(!(await page.$(".fieldwrap.picking")) && !(await page.$(".cell.picked")) && !(await page.$("#hcard")), "[] clears, card too");
  await page.evaluate(n => window.mc.pick([n], false), name);
  assert.deepEqual(await page.$$eval(".cell.picked", e => e.map(c => c.dataset.name)), [name]);
  assert.ok(!(await page.$("#hcard")), "lit but not sure enough (open false): no card");
  await page.evaluate(n => window.mc.pick([n], true), name);
  assert.equal(await page.$eval("#hcard", e => e.dataset.name), name, "sure (open true): its card opens");
  await page.evaluate(n => window.mc.pick([n]), name);
  await page.click(`.cell.picked`);
  assert.ok(!(await page.$(".cell.picked")), "clicking a picked hex clears the picks");
});

test("a selected hex whose workspace drops out of a refresh closes its card and leaves the selection", async page => {
  await page.evaluate(() => window.mc.pick(["plan-b"], true));
  assert.equal(await page.$eval("#hcard", e => e.dataset.name), "plan-b", "the picked hex's card is open");
  await page.evaluate(s => window.mc.update({...s, ts: 2}), SNAP);
  assert.equal(await page.$eval("#hcard", e => e.dataset.name), "plan-b", "a refresh that still has it keeps the card");
  await page.evaluate(s => window.mc.update({...s, ts: 3, pucks: s.pucks.filter(p => p.name !== "plan-b")}), SNAP);
  assert.equal(await page.$("#hcard"), null, "its workspace is gone: the card closes on its own");
  assert.deepEqual(await page.evaluate(() => [...ui.picked]), [], "and the selection clears");
  assert.deepEqual((await posts(page, "unpick")).map(m => m.gone), [["plan-b"]], "the app forgets just that one, so a reload doesn't light it again");
  assert.ok(!(await page.$(".fieldwrap.picking")), "the hive no longer dims around a gone pick");
  await page.evaluate(s => window.mc.update({...s, ts: 4}), SNAP);
  assert.ok(!(await page.$(".cell.picked")) && !(await page.$("#hcard")), "it coming back doesn't revive the old pick");
  await page.evaluate(() => window.mc.pick(["plan-a"], true));
  await page.evaluate(s => window.mc.update({...s, ts: 5, pucks: s.pucks.filter(p => p.name !== "plan-b")}), SNAP);
  assert.equal(await page.$eval("#hcard", e => e.dataset.name), "plan-a", "another workspace leaving doesn't close this card");
  assert.equal((await posts(page, "unpick")).length, 1, "nor clear the app's picks");
});

test("two picks, one workspace drops: the other stays lit and the app is told only the gone one", async page => {
  await page.evaluate(() => window.mc.pick(["plan-a", "plan-b"]));
  await page.evaluate(s => window.mc.update({...s, ts: 2, pucks: s.pucks.filter(p => p.name !== "plan-b")}), SNAP);
  assert.deepEqual(await page.$$eval(".cell.picked", e => e.map(c => c.dataset.name)), ["plan-a"]);
  assert.deepEqual((await posts(page, "unpick")).map(m => m.gone), [["plan-b"]]);
});

test("an open card whose hex a refresh hides (parked from another window) closes; the pick stays for when it's shown again", async page => {
  await page.evaluate(() => window.mc.pick(["plan-b"], true));
  assert.equal(await page.$eval("#hcard", e => e.dataset.name), "plan-b");
  await page.evaluate(s => window.mc.update({...s, ts: 2, pucks: s.pucks.map(p => p.name === "plan-b" ? {...p, hidden: true} : p)}), SNAP);
  assert.equal(await page.$("#hcard"), null, "its hex left the hive: the card goes too");
  assert.deepEqual(await page.evaluate(() => [...ui.picked]), ["plan-b"], "still in the data: still picked");
  assert.equal((await posts(page, "unpick")).length, 0);
});

test("auto-parked (waiting on another MR): in the dock, but it can't be dragged or toggled out; it says why", async page => {
  const why = "waiting on !3 to merge first";
  await page.evaluate(([s, why]) => window.mc.update({...s, ts: 2, pucks: s.pucks.map(p => p.name === "plan-b" ? {...p, hidden: true, auto_parked: true, action: why} : p)}), [SNAP, why]);
  const slot = "#park .dslot[data-name='plan-b']";
  await page.waitForSelector(slot);
  assert.equal(await page.getAttribute(slot, "data-unpark"), null, "no drag-out: it comes back when the wait ends");
  assert.match(await page.getAttribute(slot, "title"), /Parked automatically: waiting on !3 to merge first/);
  assert.equal(await page.$(".cell[data-name='plan-b']"), null, "off the floor");
  await page.evaluate(() => openPage("plan-b"));
  assert.equal(await page.$eval("#wp-park", b => [b.disabled, b.textContent.trim(), b.title].join("|")),
    `true|Parked automatically|${why}. It comes back on its own.`);
  await page.evaluate(s => window.mc.update({...s, ts: 3}), SNAP);  // the wait ended: the next snapshot brings it back
  assert.equal(await page.$(slot), null, "out of the dock again");
});

test("auto-parked: a drag takes it to chat, and a drop on the floor or back on Park does nothing", async page => {
  await page.evaluate(s => window.mc.update({...s, ts: 2, pucks: s.pucks.map(p => p.name === "plan-b" ? {...p, hidden: true, auto_parked: true, action: "waiting on !3 to merge first"} : p)}), SNAP);
  const slot = "#park .dslot[data-name='plan-b']";
  await page.waitForSelector(slot);
  const center = async sel => page.evaluate(s => { const r = document.querySelector(s).getBoundingClientRect(); return {x: r.left + r.width / 2, y: r.top + r.height / 2} }, sel);
  const drag = async (to, caption) => {
    const a = await center(slot);
    await page.mouse.move(a.x, a.y); await page.mouse.down();
    await page.mouse.move(a.x + 30, a.y + 30, {steps: 3});
    await page.mouse.move(to.x, to.y, {steps: 5});
    if (caption) assert.match(await page.textContent(".ghost .gl"), caption);
    await page.mouse.up();
  };
  const parks = () => posts(page, "park");
  await drag(await center("#main"), /^Drag to chat · Esc cancels$/);  // the floor: no unpark
  await drag(await center("#park"), /^Already parked$/);  // back on Park: no park by hand written over it
  assert.equal((await parks()).length, 0, "a drag unparked or parked it by hand");
  assert.ok(await page.$(slot), "it left the dock");
  await drag(await center("#dock"), /^Release to add .* to chat$/);
  assert.deepEqual(await page.evaluate(() => ui.dock.map(x => x.key)), ["plan-b"]);
  assert.equal((await parks()).length, 0, "joining the chat changed its park");
});

/* plan-c on both hosts, as the Mac merges them: its own copy (local) and the other host's (devbox) */
let copyTs = 100;  // each a new scan: mc.update skips a snapshot the same as the last
const copies = (srv, mac) => {
  const s = twins(false, false, "", mac);
  return {...s, ts: ++copyTs, scanned: copyTs, pucks: s.pucks.map(p => p.name === "plan-c" && p._runHost === "devbox" ? {...p, ...srv} : p)};
};
const PARKED = {hidden: true, step: "parked", owner: "parked", state: "quiet"};
const spots = page => page.evaluate(() => ({
  rail: [...document.querySelectorAll("#park .dslot[data-name='plan-c']")].map(e => e.dataset.host),
  floor: [...document.querySelectorAll("#main .cell[data-name='plan-c'], #main .fp[data-name='plan-c']")].map(e => e.dataset.host)}));
const dragTo = async (page, from, to) => {
  const at = sel => page.evaluate(s => { const r = document.querySelector(s).getBoundingClientRect(); return {x: r.left + r.width / 2, y: r.top + r.height / 2} }, sel);
  const a = await at(from);
  await page.mouse.move(a.x, a.y); await page.mouse.down();
  await page.mouse.move(a.x + 30, a.y + 30, {steps: 3});
  const b = await at(to);  // after the drag starts: the rail may only open then
  await page.mouse.move(b.x, b.y, {steps: 5}); await page.mouse.up();
};

test("copies on two hosts: a workspace is on the floor or in the Parked rail, never both, whichever copy is parked", async page => {
  const needs = {state: "needs", owner: "me"};
  for (const [say, srv, mac, want] of [
    ["the Mac's parked, the server's needs you", needs, PARKED, {rail: [], floor: ["devbox"]}],
    ["the server's parked, the Mac's works", PARKED, {}, {rail: [], floor: ["local"]}],
    ["both parked", PARKED, PARKED, {rail: ["devbox"], floor: []}],
    ["the server's parked itself, the Mac's by hand", {...PARKED, auto_parked: true}, PARKED, {rail: ["local"], floor: []}],  // the one you can drag out
  ]) {
    await page.evaluate(s => mc.update(s), copies(srv, mac));
    assert.deepEqual(await spots(page), want, say);
  }
  await page.evaluate(s => mc.update(s), copies(needs, PARKED));
  assert.equal(await page.locator("#foot button.rescan:has-text('parked')").count(), 0, "the footer counts a workspace that's on the floor as parked");
  // another repo's workspace of the same name is another workspace
  const other = copies(needs, PARKED); other.pucks.push({...other.pucks.find(p => p.name === "plan-c"), ...PARKED, project: "acme/other", path: "/w/other/plan-c"});
  await page.evaluate(s => mc.update(s), other);
  assert.deepEqual(await spots(page), {rail: ["devbox"], floor: ["devbox"]}, "another repo's parked plan-c was taken for a copy");
});

test("a workspace that needs you right after you parked it comes back to the floor, though no snapshot showed it parked", async page => {
  const say = (srv, tick) => page.evaluate(([s, tick]) => { s.halves[0].ts = tick; s.pucks = s.pucks.filter(p => p._runHost !== "local"); mc.update(s) }, [copies(srv, {}), tick]);
  const beat = tick => page.evaluate(tick => mc.heartbeat({ts: ++window.__beat, halves: [{host: "devbox", label: "devbox", ts: tick, scanned: 1}]}), tick);
  const needs = {state: "needs", owner: "me", hidden: false}, rail = {rail: ["devbox"], floor: []}, floor = {rail: [], floor: ["devbox"]};
  await page.evaluate(() => { window.__beat = 1e6 });
  await say({}, 1);
  await dragTo(page, "#main .cell[data-name='plan-c'] .hx", "#park .dslot.target");
  assert.deepEqual((await posts(page, "park")).map(m => [m.name, m.on, m.host]), [["plan-c", true, "devbox"]]);
  for (const tick of [2, 3]) { await say({}, tick); assert.deepEqual(await spots(page), rail, "back on the floor before its host answered") }
  await page.evaluate(() => mc.parked({ok: true, name: "plan-c", goal: "Ship it (parked)", host: "local"}));  // another host's copy
  for (const tick of [4, 5]) { await say({}, tick); assert.deepEqual(await spots(page), rail, "another copy's answer counted for this one") }
  await page.evaluate(() => mc.parked({ok: true, name: "plan-c", goal: "Ship it (parked)", host: "devbox"}));
  await say({}, 6);  // looked at before the goal was set
  assert.deepEqual(await spots(page), rail, "a snapshot from before the park put it back");
  await beat(6);  // the same look again: another host's frame
  assert.deepEqual(await spots(page), rail);
  await say(needs, 7);
  assert.deepEqual(await spots(page), floor, "it needs you, and it's still in the rail");
  // parked again and dragged straight out: the first answer, landing late, is not the second one's
  await dragTo(page, "#main .cell[data-name='plan-c'] .hx", "#park .dslot.target");
  await say(PARKED, 8);
  await dragTo(page, "#park .dslot[data-unpark='plan-c']", "#main");
  await page.evaluate(() => mc.parked({ok: true, name: "plan-c", goal: "Ship it (parked)", host: "devbox"}));
  for (const tick of [9, 10]) { await say(PARKED, tick); assert.deepEqual(await spots(page), floor, "the park's own answer took the unpark back") }
});

test("copies on two hosts: a parked copy of one Chief has in Full send isn't in the rail", async page => {
  await page.evaluate(s => mc.update(s), twins(true, false, "", PARKED));
  assert.deepEqual(await spots(page), {rail: [], floor: []});
});

test("copies on two hosts: a workspace in Full send is only there, whichever copy is in it and whichever needs you", async page => {
  const needs = {state: "needs", owner: "me", why: "Which one?"}, row = () => page.locator(".fsrow[data-fs='plan-c']"), view = v => page.evaluate(v => mc.paletteAction("view", v), v);
  const put = (srv, mac, srvOver, macOver) => { const s = twins(srv, mac, "", macOver); Object.assign(s.pucks.find(p => p._runHost === "devbox"), srvOver); return page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; mc.update(s); render() }, s) };
  for (const [say, srv, mac, srvOver, macOver, asks] of [
    ["the server's in it, the Mac's works", true, false, {}, {}, false],
    ["the Mac's in it, the server's works", false, true, {}, {}, false],
    ["the one in it needs you", true, false, needs, {}, true],
    ["the one outside it needs you", true, false, {}, needs, true],
    ["the one outside it needs you, the server's", false, true, needs, {}, true],
    ["both need you", true, false, needs, needs, true],
    ["one in it, one parked", false, true, PARKED, {}, false],
    ["both in it", true, true, {}, {}, false],
  ]) for (const parkedToo of [false, true]) {
    await page.evaluate(v => { ui.showParked = v }, parkedToo);
    await put(srv, mac, srvOver, macOver);
    await view("overview");
    assert.deepEqual(await spots(page), {rail: [], floor: []}, `${say}: in Full send and on the board`);
    await view("fullsend");
    assert.equal(await row().count(), 1, `${say}: not one row in Full send`);
    assert.equal(await row().evaluate(e => e.classList.contains("asks")), asks, `${say}: the row ${asks ? "hides that it needs you" : "says it needs you"}`);
  }
  await page.evaluate(() => { ui.showParked = false });
  // Return, from a row standing for the copy outside it: the copy in it goes back, and the workspace is on the floor and nowhere else
  await put(true, false, {}, needs);
  await page.evaluate(() => { window.__posts = [] });
  await row().locator(".fsret").click();
  assert.deepEqual((await posts(page, "fullsend")).map(m => [m.op, m.host]), [["off", "devbox"]]);
  assert.equal(await row().count(), 0);
  await view("overview");
  assert.deepEqual((await spots(page)).floor.sort(), ["devbox", "local"]);
  // the copy outside it needs you with no question open (greenlight writes them only for the one in it): what it needs, and the way there
  await put(true, false, {}, {state: "raised", owner: "me", why: "your move"});
  await view("fullsend");
  await page.evaluate(() => { window.__posts = [] });
  await row().locator("button:has-text('Answer')").click();
  assert.match(await page.textContent(".sheet"), /your move.*Open its workspace/s);
  assert.deepEqual((await posts(page, "ask")).filter(m => m.name === "plan-c"), [], "asked greenlight for a question it refuses to write there");
  await page.keyboard.press("Escape");
  // a filter on one host's path is on the workspace: never on the floor for the copy it matches while the other is in Full send
  await put(true, false, {}, {});
  await page.evaluate(() => { ui.paths = ["/mac/w/plan-c"]; ui.pathSet = new Set(ui.paths); render() });
  assert.equal(await row().count(), 1, "its workspace is in the picked project, and in no view");
  await view("overview");
  assert.deepEqual(await spots(page), {rail: [], floor: []}, "a filter that matches one copy puts it on the floor too");
  await put(false, false, {}, PARKED);
  assert.deepEqual(await spots(page), {rail: [], floor: ["devbox"]}, "a filter that matches the parked copy hides the live one");
  await page.evaluate(() => { ui.paths = null; ui.pathSet = null; render() });
  // Park on the page of one in full send parks it (dash.py park takes it out of full send)
  await put(true, false, {}, PARKED);
  await page.evaluate(() => { window.__posts = []; openPage("plan-c") });
  await page.click("#wp-park");
  assert.deepEqual((await posts(page, "park")).map(m => [m.name, m.on, m.host]), [["plan-c", true, "devbox"]], "Park did nothing");
  await page.evaluate(() => { closePage(); ui.parking = {} });
  // its Answer asks for, and answers, the question of the copy that has one, on that copy's host, in either host order
  const asks = {...needs, agent: {state: "waiting", type: "claude", last: "Which one?", since: Date.now() - 6e4, asking: {text: "Which one?"}}};
  for (const [host, srv, mac, srvOver, macOver] of [["local", true, false, {}, asks], ["devbox", false, true, asks, {}]]) {
    await page.evaluate(() => { ui.ask = {}; window.__posts = [] });
    await put(srv, mac, srvOver, macOver);
    await view("fullsend");
    await row().locator("button:has-text('Answer')").click();
    assert.deepEqual([...new Set((await posts(page, "ask")).filter(m => m.name === "plan-c").map(m => m.host))], [host], "the question wasn't asked for, or of another copy");
    await page.evaluate(() => { const k = wsKey(puckOf("plan-c")); ui.ask[k] = {...ui.ask[k], loading: false, resp: {kind: "text", question: "Which one?", options: []}}; render() });
    await page.fill(".sheet #areply", "the first");
    await page.click(".sheet button:has-text('Send')");
    assert.deepEqual((await posts(page, "answer")).map(m => [m.name, m.text, m.host]), [["plan-c", "the first", host]], "the answer went to the copy that isn't asking");
    await page.evaluate(() => { ui.acting = {}; ui.answering = ui.answeringKey = null; render() });
  }
  // the other copy asks too while the sheet is open and takes its place: its own question is fetched, and the answer never crosses
  await page.evaluate(() => { ui.ask = {} });
  await put(true, false, {}, asks);
  await view("fullsend");
  await row().locator("button:has-text('Answer')").click();
  await page.evaluate(() => { const k = wsKey(puckOf("plan-c")); ui.ask[k] = {...ui.ask[k], loading: false, resp: {kind: "text", question: "Which one?", options: []}}; render() });
  await page.fill(".sheet #areply", "for the Mac's");
  await page.evaluate(() => { window.__posts = [] });
  await put(true, false, asks, asks);
  assert.deepEqual((await posts(page, "ask")).filter(m => m.name === "plan-c").map(m => m.host), ["devbox"]);
  await page.evaluate(() => { const k = wsKey(puckOf("plan-c")); ui.ask[k] = {...ui.ask[k], loading: false, resp: {kind: "text", question: "Which one?", options: []}}; render() });
  assert.equal(await page.inputValue(".sheet #areply"), "", "what was typed for one agent is under the other's question");
  await page.fill(".sheet #areply", "for the server's");
  await page.click(".sheet button:has-text('Send')");
  assert.deepEqual((await posts(page, "answer")).map(m => [m.text, m.host]), [["for the server's", "devbox"]]);
  await page.evaluate(() => { ui.acting = {}; ui.answering = ui.answeringKey = null; render() });
  await view("overview");
  // the same while the first copy's question is still being fetched: a reply typed then, and the fetch that comes late, are each their own copy's
  await page.evaluate(() => { ui.ask = {} });
  await put(true, false, {}, asks);
  await view("fullsend");
  await row().locator("button:has-text('Answer')").click();
  await page.evaluate(() => { window.__posts = [] });
  await put(true, false, {...asks, agent: {...asks.agent, last: "Ship it?", asking: {text: "Ship it?"}}}, asks);
  await page.evaluate(() => mc.asked({name: "plan-c", host: "local", kind: "text", question: "Which one?", options: []}));
  assert.match(await page.textContent(".sheet"), /Ship it\?/);
  assert.doesNotMatch(await page.textContent(".sheet"), /Which one\?/, "the first copy's question came late and replaced the second's");
  await page.evaluate(() => mc.asked({name: "plan-c", host: "devbox", kind: "text", question: "Ship it?", options: []}));
  await page.fill(".sheet #areply", "ship");
  await page.click(".sheet button:has-text('Send')");
  assert.deepEqual((await posts(page, "answer")).map(m => [m.text, m.host]), [["ship", "devbox"]]);
  await page.evaluate(() => { ui.acting = {}; ui.answering = null; ui.ask = {}; render() });
  // handed to Full send and parked before a snapshot says so: the park ends the hand-over's hold, and it's in the rail
  await put(false, false, {}, PARKED);
  await view("overview");
  await page.click(".cell[data-name='plan-c']", {modifiers: ["Meta"]});
  await page.evaluate(() => { openPage("plan-c") });
  await page.click("#wp-park");
  // the park's answer first, then the hand-over's, late: the snapshot of the parked workspace ends the hold (in a window that never clicked, too)
  await page.evaluate(() => { closePage(); mc.parked({ok: true, name: "plan-c", host: "devbox", goal: "Ship it (parked)"}); mc.fullsend({ok: true, name: "plan-c", host: "devbox", full_send: true, full_send_since: 1}) });
  const parkedBoth = twins(false, false, "", PARKED); Object.assign(parkedBoth.pucks.find(p => p._runHost === "devbox"), PARKED);
  await page.evaluate(s => mc.update(s), {...parkedBoth, ts: ++copyTs, scanned: copyTs});
  assert.deepEqual(await page.evaluate(() => ui.fsing), {}, "no snapshot will ever settle the hand-over");
  assert.deepEqual(await spots(page), {rail: ["devbox"], floor: []});
  await page.evaluate(() => { ui.parking = {} });
  // another repo's workspace of the same name stays on the floor
  const s = twins(true, false); s.pucks.push({...s.pucks.find(p => p.name === "plan-c"), full_send: false, project: "acme/other", path: "/w/other/plan-c"});
  await page.evaluate(s => { ui.fsing = {}; ui.fsTwinOf = {}; mc.update(s) }, s);
  assert.deepEqual(await spots(page), {rail: [], floor: ["devbox"]});
  assert.deepEqual(page._errs, []);
});

test("Show parked puts the parked on the floor and empties the rail; Hide parked puts them back", async page => {
  await page.evaluate(s => mc.update(s), copies(PARKED, PARKED));
  await page.click("#foot button.rescan:has-text('Show parked (1)')");
  assert.deepEqual((await spots(page)).rail, [], "on the floor and still in the rail");
  assert.deepEqual((await spots(page)).floor.sort(), ["devbox", "local"]);
  assert.equal(await page.evaluate(() => document.body.matches(".haspark")), false, "the empty rail kept its gutter");
  await page.click("#foot button.rescan:has-text('Hide parked (1)')");
  assert.deepEqual(await spots(page), {rail: ["devbox"], floor: []});
});

test("copies on two hosts: a drag to Park parks each host's copy, and holds until every host agrees", async page => {
  await page.evaluate(s => mc.update(s), copies({mr: null}, {mr: null}));
  await dragTo(page, "#main .cell[data-name='plan-c'][data-host='devbox']", "#park");
  assert.deepEqual((await posts(page, "park")).map(m => [m.name, m.on, m.host]).sort(), [["plan-c", true, "devbox"], ["plan-c", true, "local"]], "a copy was left on the floor");
  assert.deepEqual(await spots(page), {rail: ["devbox"], floor: []});
  await page.evaluate(s => mc.update(s), copies({mr: null}, {...PARKED, mr: null}));  // the Mac's snapshot is first
  assert.deepEqual(await spots(page), {rail: ["devbox"], floor: []}, "it came back while the server's copy caught up");
  // the server refused: its copy is live again, so the workspace is on the floor
  await page.evaluate(() => mc.parked({name: "plan-c", host: "devbox", error: "orca busy"}));
  assert.deepEqual(await spots(page), {rail: [], floor: ["devbox"]});
});

test("copies on two hosts: a drag out of the rail unparks one copy, on its own host, and it's then on the floor only", async page => {
  await page.evaluate(s => mc.update(s), copies({...PARKED, mr: null}, {...PARKED, mr: null}));
  await dragTo(page, "#park .dslot[data-name='plan-c']", "#main");
  assert.deepEqual((await posts(page, "park")).map(m => [m.name, m.on, m.host]), [["plan-c", false, "devbox"]], "both hosts would work on it");
  assert.deepEqual(await spots(page), {rail: [], floor: ["devbox"]});
  await page.evaluate(s => mc.update(s), copies({mr: null}, {...PARKED, mr: null}));
  assert.deepEqual(await spots(page), {rail: [], floor: ["devbox"]});
});

const STAGES = ["mr_open", "ci_green", "threads", "merge"];
const staged = (k, i) => ({...SNAP.pucks[1], name: "stg-" + k, path: "/w/stg-" + k, sig: "s" + k, steps: STAGES, step_index: i, step: STAGES[i] || "merge"});
test("agent card: hovering (or tabbing to) the progress bar lists every stage: done ones ticked, where it is now, what's next", async page => {
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [...SNAP.pucks, staged("a", 1), staged("z", 4)]});
  await page.evaluate(() => { ui.agentsFolded = false; render() });
  const bar = ".acard[data-name='stg-a'] .prog", pop = bar + " .stagepop";
  assert.equal(await page.isVisible(pop), false, "hidden until asked");
  await page.hover(bar);
  await page.waitForSelector(pop, {state: "visible"});
  const rows = await page.$$eval(pop + " li", es => es.map(e => [e.className, e.children[1].textContent, e.children[2].textContent]));
  assert.deepEqual(rows, [["done", "MR open", "Done"], ["cur", "CI green", "Now"], ["todo", "Threads", "Next"], ["todo", "Merge", ""]]);
  assert.match(await page.textContent(pop + " .sph"), /^Step 2 of 4\s*CI green$/);
  assert.equal(await page.getAttribute(pop + " li.cur", "aria-current"), "step");
  assert.equal(await page.$eval(bar, e => document.getElementById(e.getAttribute("aria-describedby")) === e.querySelector(".stagepop")), true, "the bar is described by its list");
  assert.equal(await page.$eval(pop, e => getComputedStyle(e).pointerEvents), "none", "it never takes the click meant for the output line under it");
  assert.equal(await page.$$eval(".acard[data-name='stg-a'] .lbls span[title]", es => es.length), 0, "no native title tips on top of it");
  const [card, next] = await page.$$eval(".acard", es => es.filter(e => e.matches(":hover") || e.dataset.name === "stg-z").map(e => getComputedStyle(e).zIndex));
  assert.ok(+card > +(next === "auto" ? 0 : next), `the hovered card is raised over its neighbours (${card} vs ${next})`);
  await page.mouse.move(1, 1);
  await page.waitForSelector(pop, {state: "hidden"});
  await page.focus(".acard[data-name='stg-a'] .open");
  await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => document.activeElement.classList.contains("prog")), true, "Tab reaches the bar");
  await page.waitForSelector(pop, {state: "visible"});
  await page.evaluate(s => mc.update(s), {...SNAP, pucks: [...SNAP.pucks, staged("a", 1), staged("z", 4)]});  // the 5s snapshot rebuilds the cards
  assert.equal(await page.evaluate(() => document.activeElement.matches(".acard[data-name='stg-a'] .prog")), true, "focus on the bar survives a re-render");
  assert.equal(await page.$eval(pop, e => getComputedStyle(e).animationName), "none", "rebuilt while open, it doesn't fade in again (no 5s blink)");
  await page.waitForSelector(pop, {state: "visible"});
  await page.keyboard.press("Escape");
  await page.waitForSelector(pop, {state: "hidden"});
  assert.equal(await page.evaluate(() => document.activeElement.classList.contains("prog")), true, "Esc hides the list and keeps focus on the bar");
  await page.evaluate(s => mc.update(s), {...SNAP, pucks: [...SNAP.pucks, staged("a", 1), staged("z", 4)]});
  assert.equal(await page.isVisible(pop), false, "and it stays put away through a re-render");
  assert.notEqual(await page.evaluate(() => cssId("v1.2")), await page.evaluate(() => cssId("v1_2")), "two names never share a stage list's id");
  await page.hover(".acard[data-name='stg-z'] .prog");
  const z = ".acard[data-name='stg-z'] .stagepop";
  await page.waitForSelector(z, {state: "visible"});
  assert.match(await page.textContent(z + " .sph"), /^All 4 steps done$/);
  assert.deepEqual(await page.$$eval(z + " li", es => es.map(e => e.className)), ["done", "done", "done", "done"]);
});

const E = (n, role, text) => ({id: "s1:" + n, role, text});
const atBottom = page => page.$eval("#aout-log", e => e.scrollHeight - e.scrollTop - e.clientHeight <= 2);
const tposts = async page => (await posts(page, "transcript")).map(m => m.before || null);
const nextPoll = (page, n) => page.waitForFunction(n => window.__posts.filter(m => m.cmd === "transcript").length >= n, n, {timeout: 8000});
test("agent card: clicking its output opens All output over the window, live: follows the bottom, holds when scrolled up, pages back; Esc returns", async page => {
  await page.evaluate(() => { ui.agentsFolded = false; render() });
  const line = ".acard[data-name='plan-b'] button.aline";
  await page.click(line);
  assert.ok(await page.isVisible("#aout"), "the full-window view opened");
  assert.deepEqual(await page.$eval("#aout", e => { const r = e.getBoundingClientRect(); return [r.width, r.height] }), [1300, 900], "it covers the whole window");
  assert.deepEqual(await tposts(page), [null], "asked for the newest page");
  assert.equal(await page.evaluate(() => document.activeElement.id), "aout-log", "the keys scroll it at once");
  assert.match(await page.textContent("#aout-more"), /Loading output/);
  const many = Array.from({length: 40}, (_, k) => E(k + 1, k % 3 ? "assistant" : "tool", `line ${k + 1}` + "\nmore".repeat(k % 4)));
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: "s0:999999999",
    entries: [{id: "s1:start", role: "sep", text: "claude session · Nov 20 10:00"}, E(0, "user", "Fix the flake"), ...many]});
  assert.equal(await page.locator("#aout-list > *").count(), 42);
  assert.deepEqual(await page.$$eval("#aout-list .aoe.you .aow, #aout-list .aoe.said .aow", es => [...new Set(es.map(e => e.textContent))]), ["Prompt", "Claude"]);
  assert.ok(await atBottom(page), "it opens at the newest output");
  const tool = "#aout-list .aoe.tool >> nth=0", tall = () => page.$eval("#aout-list .aoe.tool", e => e.getBoundingClientRect().height);
  await page.evaluate(() => { const e = document.querySelector("#aout-list .aoe.tool"); e.replaceWith(outEntry({id: "s1:900", role: "tool", text: "Bash " + "x ".repeat(2000)})) });
  const folded = await tall();
  await page.focus(tool); await page.keyboard.press("Enter");
  assert.equal(await page.evaluate(() => document.activeElement.id), "aout-log", "unfolded, it hands the keyboard to the log");
  assert.ok(folded < 60 && await tall() > folded * 3, `a long tool line folds to 3 lines and a click unfolds it (${folded} → ${await tall()})`);
  await page.evaluate(() => outBottom());
  await page.evaluate(s => mc.update(s), SNAP);  // the 5s snapshot re-renders the page under it
  assert.ok(await page.isVisible("#aout") && await atBottom(page), "a re-render leaves it open and where it was");
  assert.equal(await page.locator(".acard[data-name='plan-b'] .prog, .acard[data-name='plan-b'] button.aline").count(), 1, "the compact card is still there under it");

  await nextPoll(page, 2);  // a working agent: refreshed every 3s
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: "x:1", entries: [...many.slice(-5), E(41, "assistant", "new one")]});
  assert.equal(await page.locator("#aout-list > *").count(), 43, "only the new entry is added");
  assert.equal(await page.textContent("#aout-list > :last-child .aotx"), "new one");
  assert.ok(await atBottom(page), "at the bottom, it follows new output");

  await page.$eval("#aout-log", e => { e.scrollTop = 0 });
  await page.waitForFunction(() => !ui.out.follow);
  await nextPoll(page, 3);
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: "x:1", entries: [E(41, "assistant", "new one"), E(42, "tool", "Bash ls")]});
  assert.equal(await page.$eval("#aout-log", e => e.scrollTop), 0, "scrolled up, new output doesn't move it");
  assert.match(await page.textContent("#aout-new"), /^1 new/);
  await nextPoll(page, 4);
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, error: "boom"});
  assert.match(await page.textContent("#aout-now"), /Couldn't refresh: boom/);

  const firstTop = () => page.$eval("#aout-list > :first-child", e => e.getBoundingClientRect().top);
  await page.focus("#aout-new");
  await page.$eval("#aout-log", e => { e.scrollTop = e.scrollHeight });
  await page.waitForFunction(() => document.getElementById("aout-new").hidden);
  assert.equal(await page.evaluate(() => document.activeElement.id), "aout-log", "scrolling to the bottom hides N new without dropping the keyboard");
  await page.$eval("#aout-log", e => { e.scrollTop = 0 });
  await page.waitForFunction(() => !ui.out.follow);
  const was = await firstTop();
  await page.click("#aout-older");
  assert.deepEqual((await tposts(page)).filter(Boolean), ["s0:999999999"], "Load earlier asks for the page before the first one's cursor");
  assert.equal(await page.isDisabled("#aout-older"), true);
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: "s0:999999999", more: null,
    entries: [{id: "s0:start", role: "sep", text: "codex session · Nov 19 09:00"}, {id: "s0:0", role: "assistant", text: "older work", kind: "codex"}]});
  assert.equal(await page.textContent("#aout-list > :nth-child(2) .aotx"), "older work", "earlier output goes on top");
  assert.equal(await page.textContent("#aout-list > :nth-child(2) .aow"), "Codex", "labelled by the session that wrote it, not today's agent");
  assert.ok(Math.abs(await page.$eval("#aout-list > [data-id='s1:start']", e => e.getBoundingClientRect().top) - was) < 2, "what you were reading stays put");
  assert.match(await page.textContent("#aout-more"), /Start of this workspace's agent sessions/);

  await page.focus("#aout-new"); await page.keyboard.press("Enter");
  assert.ok(await atBottom(page) && await page.isHidden("#aout-new"), "Latest jumps back down and follows again");
  assert.equal(await page.evaluate(() => document.activeElement.id), "aout-log", "the hidden button hands the keyboard to the log, not to the page behind");
  await page.keyboard.press("Shift+Tab");
  assert.equal(await page.evaluate(() => document.getElementById("aout").contains(document.activeElement)), true, "Tab stays inside the dialog");
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#aout"), null, "Esc closes it");
  assert.equal(await page.evaluate(l => document.activeElement === document.querySelector(l), line), true, "and the caret is back on the card's output");
  const n = (await tposts(page)).length;
  await page.waitForTimeout(2500);
  assert.equal((await tposts(page)).length, n, "closed, it stops refreshing");
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, entries: [E(99, "assistant", "late")]});
  assert.equal(await page.$("#aout"), null, "a late answer doesn't reopen it");
});

test("All output: Back closes it; more new output than a page holds is marked as a gap; an empty workspace says so until it isn't", async page => {
  await page.evaluate(() => { ui.agentsFolded = false; render() });
  await page.click(".acard[data-name='plan-b'] button.aline");
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: null, entries: []});
  assert.match(await page.textContent("#aout-list"), /No output from this workspace's agents yet/);
  await nextPoll(page, 2);
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: null, entries: [E(1, "assistant", "a")]});
  assert.equal(await page.$("#aout-list .aonote"), null, "the first output replaces No output yet");
  await page.$eval("#aout-log", e => { e.style.flex = "none"; e.style.height = "60px"; e.scrollTop = 0; e.dispatchEvent(new Event("scroll")) });
  await page.waitForFunction(() => !ui.out.follow);
  await nextPoll(page, 3);
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: "s1:5", entries: [E(70, "assistant", "x\n\n\n\nx"), E(71, "assistant", "y\n\n\n\ny")]});
  assert.deepEqual(await page.$$eval("#aout-list .aotx", es => es.map(e => e.textContent[0])), ["a", "x", "y"], "no overlap: kept what was shown, then the newest");
  assert.match(await page.textContent("#aout-list .aosep.gap"), /some may be skipped here/, "and says output was skipped between them");
  assert.equal(await page.$eval("#aout-log", e => e.scrollTop), 0, "a reader scrolled up stays where they were");
  await page.click("#aout-back");
  assert.equal(await page.$("#aout"), null);
});

test("All output: another busy session's lines ride along, a lost reply doesn't stop it, an error isn't re-announced, a closed view refocuses the card", async page => {
  await page.evaluate(() => { ui.agentsFolded = false; render(); OUT_WAIT = 300 });
  await page.click(".acard[data-name='plan-b'] button.aline");
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: null, entries: [E(1, "assistant", "main 1")], recent: []});
  await nextPoll(page, 2);
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: null, entries: [E(1, "assistant", "main 1"), E(2, "assistant", "main 2")],
    recent: [{id: "rv:38", role: "assistant", text: "b38", kind: "codex"}, {id: "rv:39", role: "assistant", text: "LGTM", kind: "codex"}]});
  assert.deepEqual(await page.$$eval("#aout-list > *", es => es.map(e => e.textContent)), ["Claudemain 1", "Claudemain 2", "Codex · another sessionb38", "Codex · another sessionLGTM"]);
  // the review writes once more and is the newest session now: its page carries 40 older lines never shown; only its new one comes in
  await nextPoll(page, 3);
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: "s1:0",
    entries: Array.from({length: 41}, (_, k) => ({id: "rv:" + k, role: "assistant", text: "b" + k, kind: "codex"})), recent: [E(2, "assistant", "main 2")]});
  assert.deepEqual((await page.$$eval("#aout-list .aotx", es => es.map(e => e.textContent))).slice(-3), ["b38", "LGTM", "b40"], "no old lines dumped at the bottom");
  assert.equal(await page.$("#aout-list .aosep.gap"), null, "and no false skipped line");
  await nextPoll(page, 4);  // no reply this time: the watchdog says so and keeps polling
  await page.waitForFunction(() => /no answer from the host/.test(document.getElementById("aout-now").textContent));
  const alert = await page.$("#aout-now .aerr");
  await nextPoll(page, 5);
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, error: "no answer from the host"});
  await page.evaluate(s => mc.update({...s, pucks: s.pucks.map(p => ({...p, agent: {...p.agent, tool: "Bash", input: "ls " + Math.random()}}))}), SNAP);  // its tool moves meanwhile
  assert.equal(await page.evaluate(a => a === document.querySelector("#aout-now .aerr"), alert), true, "the same alert node: not announced again");
  await page.evaluate(() => { OUT_WAIT = 20000 });
  await nextPoll(page, 6);
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: null, entries: [{id: "s1:3", role: "tool", text: "Bash " + "y ".repeat(2000)}]});
  await page.$eval("#aout-log", e => { e.style.flex = "none"; e.style.height = "80px"; e.scrollTop = e.scrollHeight; e.dispatchEvent(new Event("scroll")) });
  await page.waitForFunction(() => ui.out.follow);
  await page.click("#aout-list .aoe.tool");
  assert.equal(await page.evaluate(() => ui.out.follow), false, "unfolding the last line grew it under you: no jump on the next refresh");
  // the agent asks a question meanwhile: its card loses the output line; Esc lands on its Answer
  await page.evaluate(s => mc.update({...s, pucks: s.pucks.map(p => p.name === "plan-b" ? {...p, agent: {...p.agent, state: "waiting", last: "Which?"}} : p)}), SNAP);
  await page.keyboard.press("Escape");
  assert.equal(await page.evaluate(() => document.activeElement.matches(".acard[data-name='plan-b'] button.open")), true, "focus goes to the card's Answer");
});

test("All output: another session is labelled from the first paint; a new session takes over as main once the old one goes quiet", async page => {
  await page.evaluate(() => { ui.agentsFolded = false; render() });
  await page.click(".acard[data-name='plan-b'] button.aline");
  const R = (st, n, text, kind = "claude") => ({id: `${st}:${n}`, role: "assistant", text, kind});
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: null,
    entries: [{id: "old:start", role: "sep", text: "codex session"}, R("old", 0, "yesterday", "codex"), {id: "m:start", role: "sep", text: "claude session"}, R("m", 0, "m0")],
    recent: [R("rv", 5, "LGTM", "codex")]});
  assert.deepEqual(await page.$$eval("#aout-list .aow", es => es.map(e => e.textContent)), ["Codex", "Claude", "Codex · another session"],
    "a review running alongside is labelled at once; yesterday's session is just history");
  // two sessions both busy, taking turns as newest: the labels hold
  const turn = async (n, entries, recent) => { await nextPoll(page, n); await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: null, entries, recent}) };
  await turn(2, [R("rv", 5, "LGTM", "codex"), R("rv", 6, "r6", "codex")], [R("m", 0, "m0")]);  // the review wrote last
  await turn(3, [R("m", 0, "m0"), R("m", 1, "m1")], [R("rv", 6, "r6", "codex")]);
  await turn(4, [R("rv", 6, "r6", "codex"), R("rv", 7, "r7", "codex")], [R("m", 1, "m1")]);
  assert.deepEqual(await page.$$eval("#aout-list .aoe", es => es.map(e => e.textContent)),
    ["Codexyesterday", "Claudem0", "Codex · another sessionLGTM", "Codex · another sessionr6", "Claudem1", "Codex · another sessionr7"],
    "the review stays 'another session' and the main agent stays itself, whoever wrote last");
  // m stops for good (quiet past OUT_QUIET); b's first lines came in through recent (no separator), then b is the newest and only one writing
  await page.evaluate(() => { OUT_QUIET = 0 });
  await nextPoll(page, 5);
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: null, entries: [R("m", 0, "m0"), R("m", 1, "m1"), R("m", 2, "m2")], recent: [R("b", 0, "b0")]});
  await nextPoll(page, 6);
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: null, entries: [{id: "b:start", role: "sep", text: "claude session"}, R("b", 0, "b0"), R("b", 1, "b1")], recent: []});
  const tail = await page.$$eval("#aout-list .aoe", es => es.slice(-2).map(e => e.textContent));
  assert.deepEqual(tail, ["Claude · another sessionb0", "Claudeb1"], "b is main once m went quiet: its new lines aren't 'another session'");
});

test("All output, pane log: blank rows and spinner fragments drop out, a status run keeps its last line, one time per minute", async page => {
  await page.evaluate(() => { ui.agentsFolded = false; render() });
  await page.click(".acard[data-name='plan-b'] button.aline");
  const t0 = Date.now() - 600_000;
  const L = (n, text, dt = 0) => ({id: `p.g0:${n}`, role: "line", text, ts: t0 + dt, kind: "pane"});
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: null, source: "pane", entries: [
    L(0, "3 def test_route(env):"), L(1, ""), L(2, "● Bash(pytest -q)", 1000), L(3, "  $ pytest -q", 1000), L(4, ""),
    L(5, "running PreToolUse hooks… 0/3 · 2m 55s · ↓ 9.2k tokens)", 2000), L(6, ""), L(7, "1", 2000), L(8, "g", 2000), L(9, "* n", 2000),
    L(10, "ng…", 2000), L(11, "●", 2000), L(12, "· Calculating…", 3000), L(13, ""), L(14, "12 passed", 4000), L(15, ""), L(16, "3", 5000),
    L(17, "later work", 120_000), L(18, "more", 125_000)]});
  const shown = () => page.$$eval("#aout-list > .aoe.line:not([hidden]) .aotx", es => es.map(e => e.textContent));
  assert.deepEqual(await shown(), ["3 def test_route(env):", "● Bash(pytest -q)", "  $ pytest -q", "· Calculating…", "12 passed", "3", "later work", "more"],
    "no blank rows, the fragments go, the spinner run keeps its latest status, a lone short line is still output");
  assert.equal(await page.$eval("#aout-list [data-id='p.g0:12']", e => e.classList.contains("noise")), true, "the status line is muted");
  assert.match(await page.textContent("#aout-filter [data-f='all']"), /All\s*8/, "All counts what can show, not the redraws");
  assert.match(await page.textContent("#aout-list [data-id='p.g0:2'] .aomt"), /^5 lines$/, "a call's line count skips the redraws");
  const stamped = await page.$$eval("#aout-list > .aoe.line:not([hidden]):not(.samets)", es => es.map(e => e.dataset.id));
  assert.deepEqual(stamped, ["p.g0:0", "p.g0:2", "p.g0:17"], "a time on the first row of each minute and on a call's header only");
  await page.fill("#aout-q", "* n");
  await page.waitForFunction(() => !document.querySelector("#aout-list [data-id='p.g0:9']").hidden);
  await page.click("#aout-back");
});

test("All output, pane log: real short output, errors, replies and program output that looks like a status line all stay", async page => {
  await page.evaluate(() => { ui.agentsFolded = false; render() });
  await page.click(".acard[data-name='plan-b'] button.aline");
  const t0 = Date.now() - 60_000;
  const L = (id, text) => ({id, role: "line", text, ts: t0, kind: "pane"});
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: null, source: "pane", entries: [
    L("a.g0:0", "● Bash(seq 3)"), L("a.g0:1", "  ⎿  1"), L("a.g0:2", "     2"), L("a.g0:3", "     3"), L("a.g0:4", ""),
    L("a.g0:5", "  ⎿  42"), L("a.g0:6", "✻ Thinking… (esc to interrupt)"), L("b.g0:0", "ok"), L("a.g0:7", "✗ a"), L("a.g0:8", "✗ b"),
    L("a.g0:9", "● OK"), L("a.g0:10", "run 1: 50.2 tok/s"), L("a.g0:11", "run 2: 51.0 tok/s"), L("a.g0:12", "Compiling… crate foo"), L("a.g0:13", "Compiling… crate bar"),
    L("a.g0:14", "● Bash(seq 3)"), L("a.g0:15", "  ⎿  1"), L("a.g0:16", "     2"), L("a.g0:17", "     3"), L("a.g0:18", "Building…"), L("a.g0:19", "Linking…"),
    L("a.g0:20", "| llama3 | 50.2 tok/s"), L("a.g0:21", "✻ Thinking… (esc to interrupt)"), L("a.g0:22", "  - a"), L("a.g0:23", "• Working (3s • esc to interrupt)"),
    L("a.g0:24", "◦ Working (4s • esc to interrupt)"), L("a.g0:25", "g"), L("a.g0:26", "• Working (5s • esc to interrupt)"),
    L("a.g0:27", "  ✻ Thinking… (esc to interrupt)"), L("a.g0:28", "  ✻ Thinking… (esc to interrupt)"), L("a.g0:29", "* Downloading… (50%)"), L("a.g0:30", "* Downloading… (100%)"),
    ...["✻ Philosophizing… 6", "", "*", "", "✶", "Checking for updates…", "✢", "✻ Philosophizing…", "7m 10s · ↓ 24.3k tokens · thought for 2s)", "✶", "· Philosophizing…"]
      .map((t, i) => L(`d.g0:${i}`, t)),
    L("f.g0:0", "• Working (3s • esc to interrupt)"), L("f.g0:1", "• 3"), L("e.g0:0", "⏺ 3"), L("e.g0:1", "  test_a, test_b and test_c."), L("e.g0:2", "✶ Fixing 3 failed tests… (1s · esc to interrupt)"), L("e.g0:3", "F"), L("e.g0:6", "✶ 20"), L("e.g0:8", "✶ Fixing 3 failed tests…"), L("e.g0:7", "✶ Fixing 3 failed tests… (2s · esc to interrupt)"), L("e.g0:9", "⏺ I'll add a test…"),
    L("e.g0:4", "✻ Running the tests… (esc to interrupt · ctrl+t to show todos)"), L("e.g0:5", "✻ Running the tests… (13s · esc to interrupt · ctrl+t to show todos)")]});
  const hidden = await page.$$eval("#aout-list > .aoe.line[hidden]", es => es.map(e => e.dataset.id));
  assert.deepEqual(hidden, ["a.g0:4", "a.g0:23", "a.g0:24", "a.g0:25", ...[0, 1, 2, 3, 4, 5, 6, 7, 8, 9].map(i => `d.g0:${i}`), "e.g0:2", "e.g0:3", "e.g0:6", "e.g0:8", "e.g0:4"],
    "only the blank row and the spinner's redraws go (Codex's too, and a real Claude Code run down to its last line): short results, quoted spinner text, another session's line, errors, a short reply, a build's progress and a results table stay");
  assert.equal(await page.$eval("#aout-list [data-id='a.g0:26']", e => e.dataset.k), "status", "Codex's spinner is a status line, not the agent talking");
  assert.equal(await page.$eval("#aout-list [data-id='f.g0:1']", e => e.dataset.k), "said", "and its one-number answer after it is the agent talking");
  assert.match(await page.textContent("#aout-filter [data-f='err']"), /Errors\s*2/, "short error lines are still errors; the spinner's label isn't one");
  assert.equal(await page.$eval("#aout-list [data-id='a.g0:9']", e => e.dataset.k), "said", "a short reply is the agent talking, and ends the call");
  await page.evaluate(() => { ui.out.inflight = true });
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: null, source: "pane", entries: []});
  await page.click("#aout-back");
  await page.click(".acard[data-name='plan-b'] button.aline");
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: null, source: "pane", entries: [L("c.g0:0", ""), L("c.g0:1", "· Calculating…"), L("c.g0:2", "g"), L("c.g0:3", "Calculating…")]});
  assert.equal(await page.isVisible("#aout-empty"), false, "the latest status line still shows");
  assert.deepEqual(await page.$$eval("#aout-list > .aoe.line:not([hidden])", es => es.map(e => e.dataset.id)), ["c.g0:1"], "the spinner's bare word after it goes too");
  await page.click("#aout-back");
});

test("custom lifecycle stages show step_meta requirements and pre-MR signoff button without an MR", async page => {
  const custom = {...puck("pre-rfc", "Write RFC", "idle"), state: "needs", owner: "me", step: "rfc", mr: {},
    steps: ["rfc", "mr_open", "qa", "e2e", "merge"], step_index: 0,
    step_meta: {rfc: {done: "signoff"}, qa: {done: "label=qa-ok"}, e2e: {done: "check=e2e-suite"}},
    moves: [{kind: "signoff", step: "rfc", run: "make rfc"}]};
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [custom]});
  await page.evaluate(() => window.mc.pick(["pre-rfc"], true));
  const btnText = await page.textContent("#hcard .mg .go");
  assert.match(btnText, /Rfc pre-rfc/);
  assert.ok(!btnText.includes("undefined"), `unexpected undefined in signoff button: ${btnText}`);
  assert.deepEqual(await page.evaluate(p => [
    stepNote("rfc", 0, 0, p, {})[0],
    stepNote("qa", 2, 0, p, {})[0],
    stepNote("e2e", 3, 0, p, {})[0],
    stepNote("e2e", 3, 0, p, {jobs: [{name: "e2e-suite", status: "running"}]})[0],
    stepNote("e2e", 3, 0, p, {jobs: [{name: "e2e-suite", status: "failed"}]})[1],
  ], custom), ["needs sign-off", "needs label qa-ok", "needs check e2e-suite", "e2e-suite running", "bad"]);
});

test("the approved step reads 'none required' when the forge asks no approvals, never '0 approvals'", async page => {
  const p = {...puck("no-appr", "No approvals", "idle"), mr: {approvals: 0, approvals_required: 0}};
  assert.deepEqual(await page.evaluate(p => [
    stepNote("approved", 1, 1, p, {})[0],
    stepNote("approved", 1, 1, {...p, mr: {approvals: 1, approvals_required: 2}}, {})[0],
    stepNote("approved", 1, 1, {...p, mr: {approvals: 1, approvals_required: 0}}, {})[0],
  ], p), ["none required", "1 of 2", "1 of 1"]);
});

test("a rejected promise posts {cmd: error} with its name, for the app's diag trail", async page => {
  await page.evaluate(() => { Promise.reject(new TypeError("boom")) });
  await page.waitForFunction(() => window.__posts.some(m => m.cmd === "error" && m.name === "TypeError"));
  page._errs.splice(0);  // the rejection is the point
});

test("agent card: the subtitle names the repo and the branch (the MR's first), none when unknown; search finds it", async page => {
  const sub = n => page.textContent(`.acard[data-name='${n}'] .at span`);
  const ps = [{...puck("br-a", "A", "working"), branch: "feat/show-branch"},
    {...puck("br-b", "B", "working"), branch: "mr-7", mr: {iid: 7, ref: "!7", state: "opened", title: "B", source_branch: "fix/from-mr", target_branch: "main"}},
    {...puck("br-c", "C", "working"), branch: "HEAD"},
    {...puck("br-d", "D", "working"), branch: ""}];
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: ps});
  assert.equal(await sub("br-a"), "acme/widgets · feat/show-branch");
  assert.equal(await page.getAttribute(".acard[data-name='br-a'] .at span", "title"), await sub("br-a"), "the full line is the tip when it's cut short");
  assert.equal(await sub("br-b"), "!7 · acme/widgets · fix/from-mr", "the MR's source branch, not the review checkout's mr-N");
  assert.equal(await sub("br-c"), "acme/widgets", "a bare HEAD isn't a branch");
  assert.equal(await sub("br-d"), "acme/widgets", "nothing added for an unknown branch");
  await page.fill("#q", "show-branch");
  await page.waitForFunction(() => document.querySelectorAll(".agents .acard").length === 1);
  assert.deepEqual(await page.$$eval(".agents .acard", es => es.map(e => e.dataset.name)), ["br-a"], "search finds a card by its branch");
});

/* the bar's search: fuzzy over every field the snapshot carries; best first where a view can order */
const SEARCH_PS = () => [
  {...puck("center-search-fuzzy", "Make the Center search fuzzy", "working")},
  {...puck("login-retry", "Retry the login after a token expires", "working"), mr: {iid: 412, ref: "#412", forge: "github", state: "opened", title: "Retry login on 401", labels: ["auth"], milestone: {title: "v9"}, source_branch: "fix/login-401", target_branch: "main"}},
  {...puck("dock-hover", "Dock hover cards", "waiting"), host: "minibox", agent: {...puck("x", "", "waiting").agent, type: "codex", asking: {text: "Should I use the accent token?"}}},
  {...puck("old-thing", "Old work on the quarantined jobs", "done"), state: "done",
    activity: [{ts: 1765000000, kind: "event", summary: "Merged after the flaky webkit test passed", detail: "rebased onto main", ok: true}]},  // ws_state's shape, as dash.py sends it
];
const CRASH_PS = () => [{...puck("boom", "", "working"), state: "crashed"}, puck("crash-fix", "Fix the crash on startup", "working"),
  {...puck("log-says", "", "working"), agent: {...puck("x", "", "working").agent, last: "The webkit runner crashed, retrying"}}, puck("cached-tok", "Refresh the cached token", "working")];
test("search: typos, partial and out-of-order words, initials; MR numbers exact; every field; junk matches nothing", async page => {
  await page.evaluate(ps => mc.update({ts: 2, scanned: 2, pucks: ps}), SEARCH_PS());
  const found = q => page.evaluate(q => { ui.q = q; return ui.snap.pucks.filter(matches).sort(byMatch).map(p => p.name) }, q);
  assert.deepEqual(await found("serch"), ["center-search-fuzzy"], "a typo");
  assert.deepEqual(await found("fzuzy"), ["center-search-fuzzy"], "two letters swapped: one edit");
  assert.deepEqual(await found("quarnt"), ["old-thing"], "a typo in the start of a longer word");
  assert.deepEqual(await found("fuzzy center"), ["center-search-fuzzy"], "words in any order");
  assert.deepEqual(await found("cent fuz"), ["center-search-fuzzy"], "word starts");
  assert.deepEqual(await found("csf"), ["center-search-fuzzy"], "a name's initials");
  assert.deepEqual(await found("rt"), [], "only a name's initials: not the goal's \"Retry the…\"");
  assert.deepEqual(await found("logn retyr"), ["login-retry"], "a typo in each word");
  assert.deepEqual(await found("412"), ["login-retry"], "the PR number");
  assert.deepEqual(await found("#412"), ["login-retry"], "its ref");
  assert.deepEqual(await found("413"), [], "a number never fuzzes");
  for (const [q, n, why] of [["401", "login-retry", "MR title"], ["auth", "login-retry", "label"], ["v9", "login-retry", "milestone"], ["github", "login-retry", "forge"],
    ["fix/login", "login-retry", "source branch"], ["minibox", "dock-hover", "host"], ["codex", "dock-hover", "agent"], ["openai", "dock-hover", "agent's other name"],
    ["accent token", "dock-hover", "its question"], ["acent", "dock-hover", "a typo in its question"], ["flaky webkit", "old-thing", "history"],
    ["rebased", "old-thing", "history's detail"], ["done", "old-thing", "state"]])
    assert.deepEqual(await found(q), [n], `${why}: ${q}`);
  assert.deepEqual(await found("zzz-nothing"), [], "junk");
  assert.deepEqual(await found("qqqq"), [], "a typo needs the first letter right");
  await page.evaluate(ps => mc.update({ts: 3, scanned: 3, pucks: ps}), [puck("fixture-a", "", "working"), puck("prefix-fix", "", "working")]);
  assert.deepEqual(await found("fix"), ["prefix-fix", "fixture-a"], "a whole word anywhere in a field beats a word's start");
  await page.evaluate(ps => mc.update({ts: 5, scanned: 5, pucks: ps}), [puck("a-split", "Login page and the retry button", "working"), puck("b-together", "Page with a login retry flow", "working")]);
  assert.deepEqual(await found("login retry"), ["b-together", "a-split"], "the words together, as typed, lead");
  await page.evaluate(ps => mc.update({ts: 4, scanned: 4, pucks: ps}), CRASH_PS());
  assert.deepEqual(await found("Crashed"), ["boom"], "a state's name is that state");
  assert.deepEqual(page._errs, []);
});

test("search: bounded typo distance agrees with complete prefix distances including swaps and Unicode", async page => {
  const mismatch = await page.evaluate(() => {
    // Independent, deliberately unoptimized reference. No band or early exits.
    function reference(a, b) {
      const d = Array.from({length: a.length + 1}, (_, i) => Array.from({length: b.length + 1}, (_, j) => i + j));
      for (let i = 1; i <= a.length; i++) for (let j = 1; j <= b.length; j++) {
        d[i][j] = Math.min(1 + d[i-1][j], 1 + d[i][j-1], d[i-1][j-1] + Number(a[i-1] !== b[j-1]));
        if (i > 1 && j > 1 && a[i-1] === b[j-2] && a[i-2] === b[j-1])
          d[i][j] = Math.min(d[i][j], 1 + d[i-2][j-2]);
      }
      return Math.min(...d[a.length].slice(1));
    }
    const words = ["abcd", "abc", "abcdef", "acbd", "abdc", "adbc", "serch", "search", "searchable",
      "dashbord", "dashboards", "résumé", "resumé", "пример", "примре", "日本語検索", "日本語索検", "a"];
    for (const a of words) for (const b of words) for (const max of [1, 2]) {
      const expected = Math.min(max + 1, reference(a, b)), actual = prefixEdits(a, b, max);
      if (actual !== expected) return {a, b, max, expected, actual};
    }
    return prefixEdits("dashbord", "dashboard" + "s".repeat(50000), 2) === 1 ? null : "long suffix";
  });
  assert.equal(mismatch, null);
});

test("search: the agents' Crashed chip lists the crashed only; typed words rank the cards", async page => {
  await page.evaluate(ps => { mc.update({ts: 2, scanned: 2, pucks: ps}); ui.agentsFolded = false; ui.q = ""; render() }, CRASH_PS());
  const cards = () => page.$$eval(".agents .acard", es => es.map(e => e.dataset.name));
  await page.click(".agents .crash");
  assert.deepEqual(await cards(), ["boom"], "only the crashed workspace's card");
  assert.deepEqual(await page.$$eval("#main .cell:not(.dim)", es => es.map(e => e.dataset.name)), ["boom"], "and only its hex lit");
  await page.fill("#q", "crash");
  assert.deepEqual(await cards(), ["crash-fix", "boom", "log-says"], "a typed word: the best card first (its goal, then the state, then the log)");
  assert.deepEqual(page._errs, []);
});

const LIST_PS = () => [
  {...puck("aa-log", "First", "waiting"), activity: [{ts: 1765000000, kind: "event", summary: "kraken sighted"}]},  // needs: the state order's first group, a log's hit
  {...puck("ab-log", "Second", "working"), activity: [{ts: 1765000000, kind: "event", summary: "kraken again"}], agent: {...puck("x", "", "working").agent, idle_h: 5}},  // idle longer: first without the search
  puck("zz-kraken", "Third", "working"),  // the name's hit, last in the snapshot
  {...puck("tie-a", "Tie", "working"), agent: {...puck("x", "", "working").agent, idle_h: 1}},
  {...puck("tie-b", "Tie", "working"), agent: {...puck("x", "", "working").agent, idle_h: 9}},
  {...puck("kraken-parked", "Parked", "working"), hidden: true},
  {...puck("old-thing", "Old work", "done"), state: "done"},
];
test("search: the list puts the best match's group and row first; Enter opens the row on top; the note sees past the chip", async page => {
  await page.evaluate(ps => { mc.update({ts: 2, scanned: 2, pucks: ps}); ui.view = "list"; render() }, LIST_PS());
  const rows = () => page.$$eval(".lrow[data-name]", es => es.map(e => e.dataset.name));
  const note = () => page.$$eval(".list .qnote > *", es => es.map(e => e.textContent));
  await page.fill("#q", "kraken");
  assert.deepEqual(await rows(), ["zz-kraken", "ab-log", "aa-log"], "the name's hit first, its group first; the logs' hits after it");
  assert.deepEqual(await note(), ["3 matches", "Show 1 parked"]);
  await page.press("#q", "Enter");
  assert.equal(await page.evaluate(() => ui.page && ui.page.name), "zz-kraken", "Enter opens the top row");
  await page.evaluate(() => { ui.page = null; render() });
  await page.fill("#q", "tie");
  assert.deepEqual(await rows(), ["tie-b", "tie-a"], "equal scores keep the list's own order (longest idle first)");
  await page.press("#q", "Enter");
  assert.equal(await page.evaluate(() => ui.page && ui.page.name), "tie-b", "and Enter opens the one on top, not the snapshot's first");
  await page.evaluate(() => { ui.page = null; render() });
  await page.fill("#q", "old");
  assert.deepEqual(await rows(), ["old-thing"], "a done match shows, never folded away");
  await page.fill("#q", "");
  await page.click(".lchip:has-text('Needs you')");
  await page.fill("#q", "kraken");
  assert.deepEqual(await rows(), ["aa-log"], "the chip still filters");
  assert.deepEqual(await note(), ["1 match", "2 past the filter"], "the note says the chip hides two, and offers no parked one the chip would hide too");
  await page.click(".list .qnote button:has-text('past the filter')");
  assert.deepEqual(await rows(), ["zz-kraken", "ab-log", "aa-log"], "the button lifts the chip");
  await page.fill("#q", "zzz-nothing");
  assert.deepEqual(await note(), ["No matches"]);
  await page.press("#q", "Escape");
  assert.equal(await page.inputValue("#q"), "", "Esc clears");
  assert.equal(await page.locator(".list .qnote").count(), 0, "no note without a search");
  assert.deepEqual(page._errs, []);
});

test("search: Esc clears, then leaves the field, never backs out of a stack; Enter opens only what's on screen", async page => {
  await page.evaluate(ps => mc.update({ts: 2, scanned: 2, pucks: ps}), [...["s-1", "s-2", "s-3"].map(n => puck(n, "Stack work " + n, "working")), puck("login-board", "Login", "waiting")]);
  await page.click("#main .fan .hub");  // into the stack (or open it: then drill in as its breadcrumb would)
  if (!(await page.evaluate(() => ui.drill))) await page.evaluate(() => drill(stackUp(shown()).find(p => p.members).name));
  const d = await page.evaluate(() => ui.drill);
  assert.ok(d, "no drill to keep");
  await page.fill("#q", "s-2");
  await page.press("#q", "Escape");
  assert.equal(await page.inputValue("#q"), "", "the first Esc clears");
  assert.equal(await page.evaluate(() => [ui.q, document.activeElement.id, ui.drill].join()), `,q,${d}`, "keeps the field, and the stack");
  await page.press("#q", "Escape");
  assert.notEqual(await page.evaluate(() => document.activeElement.id), "q", "the second leaves it");
  assert.equal(await page.evaluate(() => ui.drill), d, "still in the stack");
  await page.fill("#q", "login");
  assert.deepEqual(await page.$$eval(".whead .qnote > *", es => es.map(e => e.textContent)), ["No matches", "1 outside this stack"]);
  await page.press("#q", "Enter");
  assert.equal(await page.evaluate(() => ui.page), null, "Enter opens nothing the stack doesn't show");
  await page.click(".whead .qnote button:has-text('outside this stack')");
  assert.equal(await page.evaluate(() => ui.drill), null, "the button backs out to the board");
  await page.press("#q", "Enter");
  assert.equal(await page.evaluate(() => ui.page && ui.page.name), "login-board", "where Enter finds it");
  await page.evaluate(() => { ui.page = null; render() });
  await page.fill("#q", "");
  await page.click("#bar .seg button[data-view=list]");
  await page.click(".lchip:has-text('Working')");
  await page.click("#bar .seg button[data-view=overview]");
  await page.fill("#q", "login");
  await page.press("#q", "Enter");
  assert.equal(await page.evaluate(() => ui.page && ui.page.name), "login-board", "the list's chip, left on, doesn't hide the Overview's match from Enter");
  assert.deepEqual(page._errs, []);
});

test("search: the overview says what it found and where the rest are: parked, in Full send; shelf matches lead", async page => {
  const ps = [...SEARCH_PS(), {...puck("parked-login", "Login later", "working"), hidden: true, step: "ci_green"}, {...puck("fs-login", "Login by Chief", "working"), full_send: true},
    ...Array.from({length: 40}, (_, i) => ({...puck(`done-${String(i).padStart(2, "0")}`, "Done", "done"), state: "done"})),
    {...puck("zz-done-login", "Login done", "done"), state: "done"}];
  await page.evaluate(ps => mc.update({ts: 2, scanned: 2, pucks: ps}), ps);
  await page.fill("#q", "login");
  assert.equal(await page.textContent(".whead .qnote span"), "2 matches");
  assert.deepEqual(await page.$$eval(".whead .qnote button", es => es.map(e => e.textContent)), ["Show 1 parked", "1 in Full send"]);
  assert.deepEqual(await page.$$eval(".whead .qnote button", es => es.map(e => e.getBoundingClientRect().height)), [24, 24], "§10.2's small buttons");
  assert.equal(await page.$eval(".shrow .chips .chip", e => e.textContent.startsWith("zz-done-login")), true, "a done match leads its row, not behind +N more");
  assert.deepEqual(await page.$$eval("#park .dslot.full", es => es.map(e => [e.dataset.name, e.classList.contains("dim")])), [["parked-login", false]], "the park column lights its match");
  await page.fill("#q", "dock");
  assert.deepEqual(await page.$$eval("#park .dslot.full", es => es.map(e => e.classList.contains("dim"))), [true], "and dims the rest");
  await page.fill("#q", "login");
  await page.click(".whead .qnote button:has-text('parked')");
  assert.equal(await page.locator("#main .cell[data-name='parked-login']:not(.dim)").count(), 1, "Show parked puts it on the board, lit");
  assert.deepEqual(await page.$$eval(".whead .qnote button", es => es.map(e => e.textContent)), ["1 in Full send"], "and the note stops offering it");
  await page.click(".whead .qnote button:has-text('Full send')");
  assert.equal(await page.locator(".fsrow[data-fs='fs-login']").count(), 1, "the Full send view lists Chief's");
  assert.equal(await page.inputValue("#q"), "login", "the search carries across views");
  assert.deepEqual(page._errs, []);
});

test("search: Full send puts the best match first and Enter selects the row on top", async page => {
  const fs = (n, goal, st) => ({...puck(n, goal, st), full_send: true});
  await page.evaluate(ps => { mc.update({ts: 2, scanned: 2, pucks: ps}); ui.view = "fullsend"; render() },
    [fs("fs-a", "Login flow", "working"), fs("fs-login", "Other", "working"), fs("fs-c", "Chief two", "working"), fs("fs-d", "Chief two", "waiting")]);
  const rows = () => page.$$eval(".fsrow[data-fs]", es => es.map(e => e.dataset.fs));
  await page.fill("#q", "login");
  assert.deepEqual(await rows(), ["fs-login", "fs-a"], "the name's hit before the goal's, whatever the snapshot's order");
  await page.press("#q", "Enter");
  assert.equal(await page.evaluate(() => ui.fsSel), "fs-login");
  await page.fill("#q", "chief two");
  assert.deepEqual(await rows(), ["fs-d", "fs-c"], "equal scores keep Full send's order: the one asking first");
  await page.focus("#q"); await page.press("#q", "Enter");
  assert.equal(await page.evaluate(() => ui.fsSel), "fs-d", "Enter selects the row on top");
  assert.deepEqual(page._errs, []);
});

test("search: a workspace changed in place (steward on, a goal saved) is found without waiting for the next snapshot", async page => {
  await page.evaluate(ps => { mc.update({ts: 2, scanned: 2, pucks: ps}); ui.view = "list"; render() }, SEARCH_PS());
  await page.fill("#q", "steward");
  assert.deepEqual(await page.$$eval(".lrow[data-name]", es => es.map(e => e.dataset.name)), []);
  await page.evaluate(() => mc.steward({name: "login-retry", steward: true, activity: [{ts: 1765000000, kind: "event", summary: "steward took the kraken"}]}));
  assert.deepEqual(await page.$$eval(".lrow[data-name]", es => es.map(e => e.dataset.name)), ["login-retry"]);
  await page.fill("#q", "kraken");
  assert.deepEqual(await page.$$eval(".lrow[data-name]", es => es.map(e => e.dataset.name)), ["login-retry"], "its new log too");
  await page.evaluate(() => { openPage("center-search-fuzzy"); mc.tree({op: "hold", path: "/w/center-search-fuzzy", hold: true, goal: "Make the Center search fuzzy (hold: walrus)"}); ui.page = null; render() });
  await page.fill("#q", "walrus");
  assert.deepEqual(await page.$$eval(".lrow[data-name]", es => es.map(e => e.dataset.name)), ["center-search-fuzzy"], "a goal saved from its page");
  assert.deepEqual(page._errs, []);
});

const FIT_PS = (n, activity = []) => [  // n of each kind the note counts: 1 is the least it says, 12 its two-digit labels
  puck("center-search-fuzzy", "Make the Center search fuzzy", "working"),
  {...puck("login-retry", "Retry the login after a token expires", "working"), mr: {iid: 412, ref: "#412", forge: "github", state: "opened", title: "Retry login on 401"}},
  {...puck("zz-done-login", "Login done", "done"), state: "done"},
  ...Array.from({length: n}, (_, i) => [puck(`ask-login-${i}`, "Login question", "waiting"), {...puck(`parked-login-${i}`, "Login later", "working"), hidden: true},
    {...puck(`fs-login-${i}`, "Login by Chief", i ? "working" : "waiting"), full_send: true, activity}]).flat(),
];
const noteFit = page => page.evaluate(() => {  // the heading row the note sits in: every label on one line, every button whole and clickable, nothing past the edge
  const q = document.querySelector("#main .qnote"); if (!q) return {head: "no note"};
  const main = document.getElementById("main"), row = q.parentElement, broken = [], off = [];
  row.scrollIntoView({block: "center"});  // under a tall Agents strip the board's heading starts below the fold
  const box = row.getBoundingClientRect(), up = row.matches(".whead") ? 4.5 : .5;  // 4: a 24 button in the board heading's 16 line
  const tw = document.createTreeWalker(row, NodeFilter.SHOW_TEXT);
  for (let n = tw.nextNode(); n; n = tw.nextNode()) {
    const r = document.createRange(); r.selectNodeContents(n);
    if (new Set([...r.getClientRects()].filter(b => b.width).map(b => Math.round(b.top))).size > 1) broken.push(n.textContent);
  }
  for (const c of [q.firstElementChild, ...row.querySelectorAll("button")]) {
    const b = c.getBoundingClientRect(), at = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
    if (b.right > box.right + .5 || b.left < box.left - .5 || b.top < box.top - up || b.bottom > box.bottom + up || !at || !(at === c || c.contains(at))) off.push(c.textContent);
  }
  return {head: row.className, note: q.children.length, broken, off, sideways: main.scrollWidth - main.clientWidth + row.scrollWidth - row.clientWidth};
});
const resizeTo = async (page, width, height) => {
  await page.evaluate(() => { window.__rz = new Promise(r => addEventListener("resize", () => setTimeout(r, 61), {once: true})) });
  await page.setViewportSize({width, height}); await page.evaluate(() => window.__rz);  // wait out the 60 ms resize re-render
};
test("search: at 480, 560 and 640 wide the note fits its heading row in Overview, List with a chip on and Full send, light and dark: no label breaks, no button is cut off, nothing scrolls sideways", async page => {
  const check = async (what, head, note) => {
    for (const colorScheme of ["light", "dark"]) {
      await page.emulateMedia({colorScheme});
      const m = await noteFit(page);
      assert.deepEqual(m, {head, note, broken: [], off: [], sideways: 0}, `${what}, ${colorScheme}: ${JSON.stringify(m)}`);
    }
  };
  const headH = () => page.$eval(".whead", e => e.getBoundingClientRect().height);
  await page.evaluate(ps => mc.update({ts: 2, scanned: 2, pucks: ps}), FIT_PS(1));
  const h0 = await headH();
  await page.click("#q"); await page.keyboard.type("login");
  assert.equal(await page.locator(".whead .qnote button").count(), 2);
  assert.equal(await headH(), h0, "wide: the note's buttons sit in the board heading's own line, a search never moves the hexes");
  for (const [wide, n] of [[false, 1], [true, 12]]) {  // the least the note says; then its two-digit labels with every glyph wider (another machine's fonts must not bring the break back)
    if (wide) await page.addStyleTag({content: "body,button,input{letter-spacing:.4px}"});
    await page.evaluate(ps => mc.update({ts: Date.now(), scanned: 2, pucks: ps}), FIT_PS(n, [{ts: Math.floor(Date.now() / 1000) - 60, kind: "merge", summary: "Merged", ok: true}]));  // "merged today": Full send's longest count
    for (const width of [640, 560, 480]) {
      const at = `${width}px${wide ? ", wider glyphs" : ""}, ${n} of each`;
      await resizeTo(page, width, 760);
      await page.click("#bar .seg button[data-view=overview]");
      await page.click("#q"); await page.keyboard.press("ControlOrMeta+a"); await page.keyboard.type("login");
      await check(`${at}: Overview`, width > 600 ? "whead" : "lgrp", 3);  // under 560 of main the Overview is the narrow list
      await page.click("#bar .seg button[data-view=list]");
      await page.click(".lchip:has-text('Working')");  // a chip on: the note carries all three buttons
      await check(`${at}: List, Working only`, "lgrp", 4);
      await page.click(".lchip:has-text('Working')");
      await page.click("#fsbox");
      await check(`${at}: Full send`, "fshead", 2);
      assert.ok(await page.evaluate(() => Math.abs(document.getElementById("fs-model").getBoundingClientRect().right - document.querySelector(".fshead").getBoundingClientRect().right) <= 1),
        `${at}: Full send's model chip left the heading's right end`);
    }
  }
  await page.click("#q"); await page.keyboard.press("ControlOrMeta+a"); await page.keyboard.press("Backspace");
  await page.click("#bar .seg button[data-view=list]"); await page.click(".lchip:has-text('Working')");
  assert.equal(await page.textContent("#lshow"), `2 of ${3 + 12}`, "no search: the row's own count is back");
  assert.equal(await page.evaluate(() => { const g = document.querySelector(".lgrp"); return g.scrollWidth <= g.clientWidth && main.scrollWidth <= main.clientWidth }), true, "and it fits at 480 too");
  assert.deepEqual(page._errs, []);
});
test("overview: the board's heading grows when its counts wrap, never over the board", async page => {
  await page.addStyleTag({content: "body,button,input{letter-spacing:.4px}"});
  await resizeTo(page, 640, 760);
  await page.evaluate(ps => mc.update({ts: 2, scanned: 2, pucks: ps}), ["needs", "crashed", "raised", "working", "queued"].flatMap(state => Array.from({length: 12}, (_, i) => ({...puck(`${state}-${i}`, `Goal ${state} ${i}`, "idle"), state}))));
  const g = await page.$eval(".whead", e => { const bs = [...e.children].map(c => c.getBoundingClientRect()).filter(b => b.width && b.height);
    return {lines: new Set(bs.map(b => Math.round((b.top + b.bottom) / 2))).size, over: Math.max(...bs.map(b => b.bottom)) - e.getBoundingClientRect().bottom} });
  assert.ok(g.lines > 1, `the counts never wrapped: nothing tried (${JSON.stringify(g)})`);
  assert.ok(g.over <= .5, `the counts' last line runs out of the heading: ${JSON.stringify(g)}`);
});
test("full send: a heading that wraps never squeezes the rows under their least: with the log dragged to the top the log gives up the lines, and a whole row and its button still show", async page => {
  await resizeTo(page, 480, 760);
  await page.evaluate(ps => mc.update({ts: 2, scanned: 2, pucks: ps}), FIT_PS(12));
  await page.click("#fsbox");
  const geo = () => page.evaluate(() => { const r = q => document.querySelector(q).getBoundingClientRect(), tw = r(".fstw"), row = r(".fsrow");
    return {head: r(".fshead").height, log: r(".fslog").height, rows: tw.height, whole: row.top >= tw.top - .5 && row.bottom <= tw.bottom + .5} });
  const g0 = await geo(), grip = await page.locator("#fs-grip").boundingBox(), x = grip.x + grip.width / 2;
  await page.mouse.move(x, grip.y + grip.height / 2); await page.mouse.down(); await page.mouse.move(x, 200, {steps: 4}); await page.mouse.move(x, 0, {steps: 4}); await page.mouse.up();
  const g1 = await geo();
  assert.ok(g1.log > g0.log && g1.whole, `the log at its tallest: ${JSON.stringify(g1)}`);
  await page.click("#q"); await page.keyboard.type("login");
  const g2 = await geo();
  assert.ok(g2.head > g0.head, `the note didn't wrap the heading: nothing tried (${JSON.stringify(g2)})`);
  assert.ok(g2.whole && g2.rows >= g1.rows - .5, `the heading's second line came out of rows already at their least: ${JSON.stringify(g2)}`);
  assert.ok(g2.log >= 119 && g2.log < g1.log, `and not out of the log, which had it to give: ${JSON.stringify(g2)}`);
  await page.click(".fsrow .btn.primary", {trial: true, timeout: 2000});  // a real click would land: not cut off, nothing over it
  await page.click("#q"); await page.keyboard.press("ControlOrMeta+a"); await page.keyboard.press("Backspace");
  assert.deepEqual(await geo(), g1, "the search cleared: the log has its height back");
  assert.deepEqual(page._errs, []);
});

test("full send: wide, with the log dragged to the top, the first group's head and a whole first row still show, whatever the group: mixed, one lifecycle, Goal only, a step off it; ↓ and ↑ keep every row whole", async page => {
  await resizeTo(page, 1300, 600);
  let ts = 10; const s = fsStageSnap(), only = (...ns) => ({...s, ts: ++ts, pucks: s.pucks.filter(p => ns.includes(p.name))});
  const but = (n, o) => { const t = only(n); return {...t, pucks: t.pucks.map(p => ({...p, ...o, sig: p.sig + "b"}))} };
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, s);
  const grip = await page.locator("#fs-grip").boundingBox(), x = grip.x + grip.width / 2;
  await page.mouse.move(x, grip.y + grip.height / 2); await page.mouse.down(); await page.mouse.move(x, 200, {steps: 4}); await page.mouse.move(x, 0, {steps: 4}); await page.mouse.up();
  for (const [what, snap] of [["mixed lifecycles (Needs you)", s], ["one lifecycle, with its columns", only("box-ci", "box-merge")], ["Goal only", only("box-goal")], ["a step off its lifecycle, under columns", only("mac-odd")],
    ["a long status and repo name", but("box-goal", {full_send_status: "Rebase interrupted ".repeat(20), repo: "widgets-and-more ".repeat(12)})],
    ["a long step name over its columns", but("box-ci", {steps: ["mr_open", "ci_green", "security_and_compliance_sign_off", "merge"]})]]) {
    const g = await page.evaluate(s => { mc.update(s); const r = q => document.querySelector(q).getBoundingClientRect(), tw = r(".fstw"), row = r(".fsrow");
      return {rows: tw.height, head: r(".fsgh").height, row: row.height, over: Math.round(row.bottom - tw.bottom), headTop: r(".fsgh").top - tw.top, under: Math.round(r(".fsgh").bottom - row.top)} }, snap);
    assert.ok(Math.abs(g.rows - 94) <= .5, `${what}: the drag never took the rows down to their least: ${JSON.stringify(g)}`);
    assert.ok(g.over <= .5, `${what}: the first row is cut off under the log: ${JSON.stringify(g)}`);
    assert.ok(g.headTop >= -.5 && g.under <= .5, `${what}: the group's head is hidden or over the first row: ${JSON.stringify(g)}`);
  }
  // the keys walk every row down and back up: each one lands whole, under its sticky head and above the log (scroll-padding-top over .fstw's least)
  await page.evaluate(s => mc.update({...s, ts: 99}), s); await page.focus(".fsrow");
  const n = await page.locator(".fsrow").count(), seen = [];
  const at = () => page.evaluate(() => { const r = el => el.getBoundingClientRect(), tw = r(document.querySelector(".fstw")), f = document.activeElement, row = r(f), hd = r(f.closest(".fssec").querySelector(".fsgh"));
    return {name: f.dataset.fs, over: Math.round(row.bottom - tw.bottom), under: Math.round(Math.max(tw.top, hd.bottom) - row.top)} });
  for (const k of [...Array(n - 1).fill("ArrowDown"), ...Array(n - 1).fill("ArrowUp")]) {
    await page.keyboard.press(k); const g = await at(); seen.push(g.name);
    assert.ok(g.over <= .5 && g.under <= .5, `${k} left ${g.name} cut off: ${JSON.stringify(g)}`);
  }
  assert.equal(new Set(seen).size, n, "the keys never reached every row");
  assert.deepEqual(page._errs, []);
});

test("workspace page: Branch row shows p.branch (not p.name) and long h1 wraps inside its column", async page => {
  const longName = "ws-" + "x".repeat(120);
  const p = {...puck(longName, "Long title check", "idle"), mr: null, branch: "feat/real-branch-name"};
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [p]});
  await page.evaluate(n => window.mc.openPage(n), longName);
  const branchText = await page.locator(".facts dt:has-text('Branch') + dd").textContent();
  assert.equal(branchText, "feat/real-branch-name", "Branch row should render p.branch, not p.name");
  const box = await page.evaluate(() => {
    const h1 = document.querySelector(".ht h1"), ht = document.querySelector(".ht");
    return {h1Right: h1.getBoundingClientRect().right, htRight: ht.getBoundingClientRect().right};
  });
  assert.ok(box.h1Right <= box.htRight + 2, `long h1 overflowed container: ${JSON.stringify(box)}`);
});

test("workspace page: two repos' workspaces of one name on one host each open their own page", async page => {
  const s = {...SNAP, pucks: ["api", "web"].map(r => ({...puck("fix-login", "Fix it in " + r, "needs"), project: "acme/" + r, path: `/w/${r}/fix-login`}))};
  await page.evaluate(s => mc.update(s), s);
  const asked = async () => (await posts(page, "page")).map(m => m.path);
  const title = () => page.evaluate(() => pagePuck().project);
  for (const repo of ["api", "web"]) {
    await page.evaluate(() => { if (ui.page) closePage(); ui.view = "overview"; render() });
    await page.evaluate(r => document.querySelectorAll(".cell, .hex, [data-name='fix-login']").forEach(e => e._p?.project === "acme/" + r && e.click()), repo);
    assert.equal(await title(), "acme/" + repo, "the overview opened the other repo's page");
    assert.equal((await asked()).at(-1), `/w/${repo}/fix-login`);
    await page.evaluate(() => { closePage(); ui.view = "list"; render() });
    await page.locator(`article.lrow[data-path="/w/${repo}/fix-login"]`).click();
    assert.equal(await title(), "acme/" + repo, "the list opened the other repo's page");
    assert.equal((await asked()).at(-1), `/w/${repo}/fix-login`);
  }
  assert.deepEqual(page._errs, []);
});
test("workspace page: Host row says where its agent runs, in needs-you ink when it isn't where Chief runs; none when unknown", async page => {
  const here = {...puck("ws-here", "Here", "idle"), mr: null, host: "devbox", away: false};
  const away = {...puck("ws-away", "Away", "idle"), mr: {iid: 4, ref: "!4", title: "x", web_url: "https://x/4"}, host: "laptop", away: true};
  const none = {...puck("ws-none", "Unknown", "idle"), mr: null};
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [here, away, none]});
  const host = async n => { await page.evaluate(n => window.mc.openPage(n), n);
    const dd = page.locator(".facts dt:has-text('Host') + dd");
    return await dd.count() ? [await dd.textContent(), await dd.evaluate(e => (e.querySelector("span") || {}).style?.color || "")] : null };
  assert.deepEqual(await host("ws-here"), ["devbox", ""]);
  const [t, color] = await host("ws-away");
  assert.equal(t, "laptop · not where Chief runs");
  assert.match(color, /--orange-ink/);
  assert.equal(await host("ws-none"), null);
});

test("empty state: .empty clears the Context rail gutter and does not clip at narrow width", async page => {
  await page.setViewportSize({width: 440, height: 520});
  await page.evaluate(s => window.mc.update({...s, pucks: []}), SNAP);
  const geom = await page.evaluate(() => {
    const emp = document.querySelector("#main .empty"), ep = emp.querySelector(".ep"), dock = document.getElementById("dock");
    return {
      dockHidden: dock.hidden,
      dockLeft: dock.getBoundingClientRect().left,
      empRight: emp.getBoundingClientRect().right,
      epRight: ep.getBoundingClientRect().right,
    };
  });
  assert.equal(geom.dockHidden, false, "Context rail should be visible");
  assert.ok(geom.empRight <= geom.dockLeft + 1, `.empty extended under #dock: ${JSON.stringify(geom)}`);
  assert.ok(geom.epRight <= geom.dockLeft + 1, `.empty paragraph clipped under #dock: ${JSON.stringify(geom)}`);
});

test("one hex per MR: workspaces on the same MR fold into one stack that still reaches each of them (#158)", async page => {
  const mr = (iid, project = "acme/widgets") => ({iid, ref: "!" + iid, title: "Solvency", state: "opened", web_url: `https://gitlab.example/${project}/-/merge_requests/${iid}`});
  const ws = (name, state, m, step = "ci_green") => ({...puck(name, name, "idle"), state, step, mr: m, project: m ? m.web_url.split("/").slice(3, 5).join("/") : "acme/widgets"});
  const pucks = [ws("gated-inbounds", "working", mr(5304)), {...ws("solvency-5304", "needs", mr(5304), "threads"), steps: ["mr_open", "ci_green", "threads", "merge"], step_index: 2, agent: {...puck("x", "x", "waiting").agent}}, ws("elsewhere", "working", mr(5304, "acme/other")), ws("no-mr", "working", null)];
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks});
  const hubs = await page.$$eval("#main .fan .hub", es => es.map(e => e.getAttribute("aria-label")));
  assert.deepEqual(hubs, ["!5304, 2 workspaces on the same MR. Hover to fan out, click to open."], "the two workspaces on !5304 are one hex");
  assert.match(await page.textContent("#main .fan .hub"), /!5304/, "the stack goes by its MR's number");
  assert.equal(await page.locator("#main .fan .hub .hx.st-needs").count(), 1, "led by its most urgent workspace");
  assert.match(await page.textContent("#main .fan .hub"), /Answer/, "with its label: its agent waits on an answer");
  assert.equal(await page.getAttribute("#main .fan .hub .prog", "stroke-dasharray"), "0.86 0.14 ".repeat(2) + "0 4", "and its progress: step 3 of 4");
  assert.deepEqual(await page.$$eval("#main .fieldwrap > .cell", es => es.map(e => e.dataset.name).sort()), ["elsewhere", "no-mr"], "the same number in another project is another MR");
  assert.deepEqual(await page.$$eval("#main .fan .fp", es => es.map(e => e.dataset.dock).sort()), ["gated-inbounds", "solvency-5304"], "its fan holds both");
  assert.deepEqual(await page.$$eval("#main .fan .fp .hname", es => es.map(e => e.textContent).sort()), ["gated inbounds", "solvency 5304"], "the number is the hub's: each member says which workspace it is");
  assert.deepEqual(await page.evaluate(() => stackUp(shown()).find(p => p.dup).members.map(p => p.name)), ["solvency-5304", "gated-inbounds"], "most urgent first, whatever the snapshot's order");
  await page.evaluate(() => hl("gated-inbounds", true));
  assert.equal(await page.locator("#main .fan .hub.hl").count(), 1, "its agent card's hover rings the MR's hex");
  await page.evaluate(() => hl("gated-inbounds", false));
  await page.evaluate(() => dockToggle(stackUp(shown()).find(p => p.dup)));
  const ctx = (await posts(page, "context")).pop().items;
  assert.deepEqual(ctx.map(i => [i.label, i.mrs]), [["!5304 · 2", 1]], "docked, it's one MR to the chat");
  await page.evaluate(() => dockToggle(stackUp(shown()).find(p => p.dup)));
  await page.click("#main .fan .hub");
  assert.match(await page.textContent("#main .whead"), /!5304 · Needs you.*2 workspaces on this MR/, "drilled in, the breadcrumb names the MR");
  assert.deepEqual(await page.$$eval("#main .fieldwrap > .cell", es => es.map(e => e.dataset.name).sort()), ["gated-inbounds", "solvency-5304"], "each workspace gets its own hex in there");
  await page.click("#main .cell[data-name='gated-inbounds']");
  assert.equal(await page.evaluate(() => ui.page && ui.page.name), "gated-inbounds", "and its own page");
  await page.evaluate(() => { ui.page = null; drill(null); ui.picked = new Set(["gated-inbounds", "solvency-5304"]); render() });
  assert.equal(await page.locator("#main .hub.picked").count(), 1, "picking the MR lights one hex, not two");
  assert.equal(await page.locator("#main .fieldwrap > .cell.picked").count(), 0);
  await page.evaluate(() => { ui.picked = new Set(); ui.raw = {...ui.raw, pucks: [...ui.raw.pucks].reverse()}; ui.bell = {...ui.bell, asked: [{ws: ["gated-inbounds"], text: "Which one?"}]}; relift(); render() });  // asked one second: it leads by the tie-break alone
  assert.equal(await page.locator("#main .fan .hub .hbell").count(), 1, "greenlight asked about one of them: the MR's hex carries the bell");
  assert.equal(await page.evaluate(() => stackUp(shown()).find(p => p.dup).members[0].name), "gated-inbounds", "and the asked one leads the tie");
});

test("hovering an agent whose hex is in a stack highlights the stack hub and member, and hovering a fanned hex highlights its card", async page => {
  const mk = (name, step) => ({...puck(name, "Goal " + name, "working"), state: "working", step, owner: "working"});
  const pucks = [mk("st-1", "ci_green"), mk("st-2", "ci_green"), mk("st-3", "ci_green"), mk("solo-1", "threads")];
  await page.evaluate(s => { ui.agentsFolded = false; window.mc.update(s) }, {...SNAP, pucks});
  assert.equal(await page.locator(".fan .hub").count(), 1, "three identical workspaces collapse into one stack");
  assert.equal(await page.locator(".cell[data-name='solo-1']").count(), 1, "different step stays unstacked");

  // Hovering an agent card in the stack highlights the stack hub and member, not unrelated cells
  await page.hover(".acard[data-name='st-1']");
  assert.equal(await page.$eval(".acard[data-name='st-1']", e => e.classList.contains("hl")), true);
  assert.equal(await page.$eval(".fan .hub", e => e.classList.contains("hl")), true, "collapsed stack hub gets .hl");
  assert.equal(await page.$eval(".fan .fp[data-name='st-1']", e => e.classList.contains("hl")), true, "stack member gets .hl");
  assert.equal(await page.$eval(".cell[data-name='solo-1']", e => e.classList.contains("hl")), false, "unrelated hex stays unhighlighted");
  await page.waitForFunction(() => getComputedStyle(document.querySelector(".fan .hub .halo")).opacity === "1");
  assert.equal(await page.$eval(".cell[data-name='solo-1'] .halo", e => getComputedStyle(e).opacity), "0");

  // Moving away clears the highlight from card, member, and hub
  await page.mouse.move(1, 1);
  assert.equal(await page.$eval(".fan .hub", e => e.classList.contains("hl")), false, "leaving card clears stack hub .hl");
  assert.equal(await page.$eval(".fan .fp[data-name='st-1']", e => e.classList.contains("hl")), false);
  await page.waitForFunction(() => getComputedStyle(document.querySelector(".fan .hub .halo")).opacity === "0");

  // Overlapping highlight in the same stack keeps the hub highlighted until all members clear
  await page.evaluate(() => hl("st-1", true));
  await page.hover(".acard[data-name='st-2']");
  await page.mouse.move(1, 1);
  assert.equal(await page.$eval(".fan .hub", e => e.classList.contains("hl")), true, "hub stays highlighted while another member still has .hl");
  await page.evaluate(() => hl("st-1", false));
  assert.equal(await page.$eval(".fan .hub", e => e.classList.contains("hl")), false, "hub clears once last highlighted member clears");

  // Fanning the stack open and hovering a member highlights its agent card and member hex without double-highlighting the hub
  await page.hover(".fan .hub");
  await page.waitForFunction(() => {
    const el = document.querySelector(".fan.open .fp[data-name='st-2']");
    if (!el) return false;
    const cs = getComputedStyle(el);
    return cs.opacity === "1"
      && Math.abs(parseFloat(cs.left) - parseFloat(el.style.getPropertyValue("--x"))) < 1
      && Math.abs(parseFloat(cs.top) - parseFloat(el.style.getPropertyValue("--y"))) < 1;
  });
  await page.hover(".fan .fp[data-name='st-2']");
  assert.equal(await page.$eval(".acard[data-name='st-2']", e => e.classList.contains("hl")), true, "hovering a fanned member highlights its agent card");
  assert.equal(await page.$eval(".fan .fp[data-name='st-2']", e => e.classList.contains("hl")), true);
  await page.waitForFunction(() => getComputedStyle(document.querySelector(".fan .fp[data-name='st-2'] .halo")).opacity === "1");
  await page.waitForFunction(() => getComputedStyle(document.querySelector(".fan .hub .halo")).opacity === "0");
  await page.mouse.move(1, 1);
  assert.equal(await page.$eval(".acard[data-name='st-2']", e => e.classList.contains("hl")), false, "leaving fanned member clears its agent card highlight");
});

test("a fanned stack's small hexes say which workspace each is: the words after their shared lead, on one line", async page => {
  const mk = name => ({...puck(name, "", "idle"), state: "raised", step: "goal", owner: "me", agent: {state: "none"}});
  const names = ["wt-4265", "wt-5050", "wt-5084", "wt-5179", "wt-5304", "wt-5312"];
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: names.map(mk)});
  assert.equal(await page.locator("#main .fan .hub").count(), 1, "six goal-less workspaces stack");
  await page.hover("#main .fan .hub");
  await page.waitForSelector("#main .fan.open");
  const labels = await page.$$eval("#main .fan .fp .hname", es => es.map(e => e.textContent));
  assert.deepEqual([...labels].sort(), ["4265", "5050", "5084", "5179", "5304", "5312"], "the shared \"wt\" lead is dropped: every member reads differently");
  const fit = await page.$$eval("#main .fan .fp .hname", es => es.map(e => [getComputedStyle(e).whiteSpace, e.getClientRects().length]));
  assert.ok(fit.every(([ws, n]) => ws === "nowrap" && n === 1), JSON.stringify(fit));
  assert.deepEqual(await page.evaluate(() => [shortName("fix-login-bug"), shortName("fix-login-bug", 2), shortName("wt", 1),
    sharedLead(["fix-login", "fix-logout"]), sharedLead(["a-b", "a-b"]), sharedLead(["solo-1"])]),
  ["fix login bug", "bug", "wt", 1, 1, 0], "never cut to nothing; a lone name keeps every word");
  assert.deepEqual(page._errs, []);
});

test("hexes with no MR: needs-you and crashed keep their solid fill, and every label reads at 4.5:1 on its body, light and dark (#155)", async page => {
  const pucks = [{...puck("ask-a", "Alpha", "waiting"), state: "needs"}, {...puck("crash-b", "Beta", "idle"), state: "crashed"},
    {...puck("work-c", "Gamma", "working"), state: "working"}, {...puck("ask-d", "Delta", "waiting"), state: "needs", mr: {iid: 7, ref: "!7", state: "opened", title: "x", web_url: "https://gl/7"}}];
  for (const look of ["dark", "light"]) {
    const got = await page.evaluate(([s, look]) => {
      document.documentElement.dataset.appearance = look; window.mc.update(s);
      const cv = document.createElement("canvas").getContext("2d", {willReadFrequently: true});
      const rgb = c => { cv.clearRect(0, 0, 1, 1); cv.fillStyle = "#000"; cv.fillStyle = c; cv.fillRect(0, 0, 1, 1); return [...cv.getImageData(0, 0, 1, 1).data].slice(0, 3) };
      const lum = c => { const [r, g, b] = rgb(c).map(v => { v /= 255; return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4 }); return .2126 * r + .7152 * g + .0722 * b };
      const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((m, n) => n - m); return (x + .05) / (y + .05) };
      return [...document.querySelectorAll("#main .hx")].map(hx => {
        const body = getComputedStyle(hx.querySelector(".body")), fill = body.fill;
        return {cls: [...hx.classList].filter(c => /^st-|^nomr$/.test(c)).sort().join(" "), fill: rgb(fill).join(","), dash: body.strokeDasharray,
          worst: Math.min(...[...hx.querySelectorAll(".hin b, .hin span, .hin svg")].map(e => ratio(getComputedStyle(e).color, fill)))};
      });
    }, [{...SNAP, pucks}, look]);
    const by = c => got.filter(g => g.cls === c);
    for (const c of ["nomr st-needs", "nomr st-crashed", "nomr st-working", "st-needs"]) assert.ok(by(c).length, `${look}: no ${c} hex in ${JSON.stringify(got)}`);
    for (const g of got) assert.ok(g.worst >= 4.5, `${look}: ${g.cls} label contrast ${g.worst.toFixed(2)}:1 on its body`);
    const lit = by("st-needs")[0].fill;
    assert.equal(by("nomr st-needs")[0].fill, lit, `${look}: a needs-you hex with no MR keeps the solid fill`);
    assert.notEqual(by("nomr st-crashed")[0].fill, by("nomr st-working")[0].fill, `${look}: a crashed hex with no MR keeps its solid fill`);
    for (const c of ["nomr st-needs", "nomr st-crashed", "nomr st-working"]) assert.notEqual(by(c)[0].dash, "none", `${look}: ${c} keeps the dashed no-MR outline`);
  }
});

test("steward hex badge and popover Log tab show per-MR activity and toggle steward mode", async page => {
  const p = {
    ...puck("st-ws", "Merge #42: Steward mode", "raised"),
    mr: {iid: 42, ref: "#42", state: "opened", title: "Steward mode", target_branch: "main", web_url: "https://github.com/octo/greenlight/pull/42"},
    steward: true,
    steward_drift: {kind: "head_changed", sha: "deadbeef1234", target: "main", old_value: "aaaa1111"},
    activity: [
      {ts: 1700000100, kind: "drift", step: "merge", sha: "deadbeef", target: "main", summary: "Paused: head changed", detail: "aaaa1111 → deadbeef", ok: false},
      {ts: 1700000000, kind: "rereview", step: "ci_green", sha: "aaaa1111", target: "main", summary: "Re-reviewed diff at aaaa1111", detail: "all contracts passed", ok: true},
    ],
  };
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [p, puck("plain-ws", "Plain goal", "working")]});
  assert.equal(await page.$("section.stewards"), null, "no separate stewards lane");
  assert.ok(await page.$(".cell[data-name='st-ws'] .stbadge.drift"), "stewarded hex shows small drift badge");
  assert.equal(await page.$(".cell[data-name='plain-ws'] .stbadge"), null, "non-stewarded hex has no badge");

  // Hovering opens #hcard with Overview + Log (2) tabs, drift banner, and Steward toggle
  await page.hover(".cell[data-name='st-ws']");
  await page.waitForSelector("#hcard");
  assert.ok(await page.$("#hcard .hcdrift"), "drift alert banner shown in popover");
  await page.click("#hcard [role='tab']:has-text('Log (2)')");
  assert.equal(await page.locator("#hcard .hclog li").count(), 2);
  assert.match(await page.locator("#hcard .hclog").textContent(), /Re-reviewed diff/);
  assert.equal(await page.locator("#hcard .hclog li.err").count(), 1);

  // Confirm drift and toggle steward post structured steward commands and update UI via mc.steward
  await page.click("#hcard .hcdrift button:has-text('Confirm')");
  assert.ok((await posts(page, "steward")).some(m => m.op === "confirm" && m.name === "st-ws"));
  await page.evaluate(r => window.mc.steward(r), {op: "confirm", name: "st-ws", ok: true, steward: true, steward_drift: null, activity: p.activity});
  assert.equal(await page.$("#hcard .hcdrift"), null, "drift banner clears after confirmation");
  assert.ok(await page.$(".cell[data-name='st-ws'] .stbadge:not(.drift)"), "badge returns to normal steward tone");

  await page.click("#hcard .sttog");
  assert.ok((await posts(page, "steward")).some(m => m.op === "off" && m.name === "st-ws"));
  await page.evaluate(r => window.mc.steward(r), {op: "off", name: "st-ws", ok: true, steward: false, steward_drift: null, activity: p.activity});
  assert.equal(await page.$(".cell[data-name='st-ws'] .stbadge"), null, "badge disappears when steward mode turns off");
});

test("agent avatars, hover cards, and All output support Claude, Codex, and Antigravity (agy)", async page => {
  await page.evaluate(s => {
    const agyPuck = JSON.parse(JSON.stringify(s.pucks[0]));
    agyPuck.name = "agy-ws"; agyPuck.state = "working"; agyPuck.agent = {state: "working", type: "agy", last: "Building", since: 1700000000000};
    s.pucks[0].state = "working"; s.pucks[0].agent.state = "working"; s.pucks[0].agent.type = "claude";
    s.pucks[1].agent.type = "codex";
    s.pucks.push(agyPuck);
    mc.update(s);
  }, JSON.parse(JSON.stringify(SNAP)));
  const logos = await page.$$eval(".acard .av svg path", es => es.map(e => e.getAttribute("d")));
  assert.equal(logos.length, 3);
  assert.equal(new Set(logos).size, 3, "Claude, Codex, and Antigravity must have distinct logos");
  assert.match(await page.locator(".acard[data-name='agy-ws']").textContent(), /Antigravity/);
  await page.click(".acard[data-name='agy-ws'] button.aline");
  await page.evaluate(() => mc.transcript({name: "agy-ws", before: null, more: null, entries: [
    {id: "c1:0", role: "assistant", text: "from agy", kind: "agy"},
    {id: "c2:0", role: "assistant", text: "from codex", kind: "codex"},
  ], recent: []}));
  assert.deepEqual(await page.$$eval("#aout-list .aow", es => es.map(e => e.textContent)), ["Antigravity", "Codex"]);
  assert.match(await page.textContent("#aout-sub"), /Antigravity is working/);
});

test("list rows: a workspace with no MR never offers to review one, a GitHub one says PR, and a narrow row keeps its name", async page => {
  const mr = {iid: 7, ref: "#7", state: "opened", role: "author", title: "A long enough title to fill the row", author: "a-rather-long-author-name", pipeline: "success"};
  const row = (name, more) => ({...puck(name, "Goal", "raised"), state: "raised", project: "some-group/some-project", ...more});
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [
    row("nothing-open", {step: "goal", mr: {}}), row("on-github", {step: "ready", mr: {...mr, forge: "github"}}), row("on-gitlab", {step: "ready", mr: {...mr, ref: "!7", forge: "gitlab"}})]});
  await page.setViewportSize({width: 460, height: 600});
  await page.evaluate(() => { ui.view = "list"; render() });
  const label = n => page.textContent(`article.lrow[data-name="${n}"] .lbtn`);
  assert.equal(await label("nothing-open"), "Open workspace");
  assert.equal(await label("on-github"), "Review PR");
  assert.equal(await label("on-gitlab"), "Review MR");
  assert.equal(await page.textContent('article.lrow[data-name="nothing-open"] .ltag'), "Goal");
  assert.ok(await page.$eval('article.lrow[data-name="on-github"] .lmeta .mono', e => e.getBoundingClientRect().width) > 40, "the name still shows");
});

test("Agent log view phase 1: status strip, per-line relative-time gutter, and 'Since you last looked' divider", async page => {
  const now = Date.now();
  const rich = {
    ...puck("log-ws", "Agent log view", "working"),
    state: "working",
    steps: ["mr_open", "ci_green", "approved", "merge"],
    step_index: 1,
    step: "ci_green",
    agent: {state: "working", type: "claude", since: now - 300_000, tool: "Bash", input: "pytest -q", last: "Running tests", last_output_at: now - 180_000},
    mr: {iid: 42, ref: "#42", forge: "github", web_url: "https://github.com/o/r/pull/42", title: "Agent log view", draft: true, state: "opened", pipeline: "running"},
  };
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [rich]});
  await page.evaluate(() => { localStorage.removeItem("gl_last_looked"); ui.agentsFolded = false; render() });

  // Open from the agent card
  await page.click(".acard[data-name='log-ws'] button.aline");
  await page.evaluate(r => mc.transcript(r), {
    name: "log-ws", before: null, more: "mc-s1.g0:0", source: "pane", session: "mc-s1", last_output_ts: now - 180_000,
    tool: "Read", tool_input: "scripts/pane_log.py",
    entries: [
      {id: "mc-s1.g0:1", role: "line", text: "Starting pytest", ts: now - 600_000, kind: "pane"},
      {id: "mc-s1.g0:2", role: "line", text: "2 passed", ts: now - 180_000, kind: "pane"},
    ],
  });

  // Status strip shows working state, time since last output, current tool, PR + Draft, CI, and lifecycle step
  const strip = await page.textContent("#aout-strip");
  assert.match(strip, /Working/, "status pill");
  assert.match(strip, /Last output 3m ago/, "time since last output");
  assert.match(strip, /Bash: pytest -q/, "current tool from agent");
  assert.match(strip, /#42/, "PR ref");
  assert.match(strip, /Draft/, "PR draft tag");
  assert.match(strip, /CI running/, "CI status");
  assert.match(strip, /Step 2 of 4 · CI green/, "lifecycle step");
  assert.equal(await page.getAttribute("#aout-strip a.aos-pr", "href"), "https://github.com/o/r/pull/42");

  // Pane log styling and per-line relative-time gutter
  assert.equal(await page.evaluate(() => document.getElementById("aout-log").classList.contains("pane")), true);
  assert.deepEqual(await page.$$eval("#aout-list .aoe.line .aots", es => es.map(e => e.textContent)), ["10m ago", "3m ago"]);
  assert.equal(await page.$eval("#aout-list .aoe.line .aots", e => getComputedStyle(e).userSelect), "none", "gutter is non-selectable so copy grabs only log lines");
  assert.equal(await page.$("#aout-looked"), null, "first visit has no 'Since you last looked' divider");

  // Basement shortcut posts {cmd: "basement", path}
  await page.click("#aout-basement");
  assert.equal((await posts(page, "basement")).pop().path, rich.path);

  // Close saves lastLooked = 180s ago; reopen with newer lines shows 'Since you last looked' divider in exact spot
  await page.click("#aout-back");
  assert.equal(await page.evaluate(() => getLastLooked("log-ws")), now - 180_000);

  await page.click(".acard[data-name='log-ws'] button.aline");
  await page.evaluate(r => mc.transcript(r), {
    name: "log-ws", before: null, more: null, source: "pane", session: "mc-s1", last_output_ts: now - 5_000,
    tool: "Edit", tool_input: "app/dashboard.html",
    entries: [
      {id: "mc-s1.g0:1", role: "line", text: "Starting pytest", ts: now - 600_000, kind: "pane"},
      {id: "mc-s1.g0:2", role: "line", text: "2 passed", ts: now - 180_000, kind: "pane"},
      {id: "mc-s1.g0:3", role: "line", text: "All green", ts: now - 5_000, kind: "pane"},
    ],
  });
  assert.equal(await page.locator("#aout-looked").count(), 1, "divider appears once");
  assert.match(await page.textContent("#aout-looked"), /Since you last looked/);
  const order = await page.$$eval("#aout-list > *", es => es.map(e => e.id || e.dataset.id));
  assert.deepEqual(order, ["mc-s1.g0:1", "mc-s1.g0:2", "aout-looked", "mc-s1.g0:3"], "divider sits right before first unseen line");

  // Live relative-time gutter update: backdating data-ts ticks within 1.5s without re-rendering list
  await page.$eval("#aout-list .aoe.line[data-id='mc-s1.g0:3'] .aots", e => { e.dataset.ts = String(Date.now() - 120_000) });
  await page.waitForFunction(() => document.querySelector("#aout-list .aoe.line[data-id='mc-s1.g0:3'] .aots").textContent === "2m ago", null, {timeout: 3000});

  // Status strip updates when agent switches to waiting/idle and falls back to pane-detected tool when agent.tool is empty
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [{
    ...rich,
    agent: {...rich.agent, state: "waiting", tool: "", input: ""},
    mr: {...rich.mr, pipeline: "failed"},
  }]});
  const strip2 = await page.textContent("#aout-strip");
  assert.match(strip2, /Waiting/);
  assert.match(strip2, /Edit: app\/dashboard\.html/, "falls back to tool detected from recorded pane log");
  assert.match(strip2, /CI failed/);

  // Close & reopen with no new lines: divider does not appear, and live lines arriving while watching never spawn a stale divider
  await page.click("#aout-back");
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [{...rich, agent: {...rich.agent, state: "idle"}, mr: {...rich.mr, pipeline: null}}]});
  await page.evaluate(() => openPage("log-ws"));
  await page.click("button:has-text('View log')");
  await page.evaluate(r => mc.transcript(r), {
    name: "log-ws", before: null, more: null, source: "pane", session: "mc-s1", last_output_ts: now - 5_000,
    entries: [{id: "mc-s1.g0:3", role: "line", text: "All green", ts: now - 5_000, kind: "pane"}],
  });
  const stripNoPipe = await page.textContent("#aout-strip");
  assert.match(stripNoPipe, /Idle/);
  assert.doesNotMatch(stripNoPipe, /no pipeline/i, "MR without pipeline does not render 'CI no pipeline'");
  assert.equal(await page.$("#aout-looked"), null, "no divider when nothing arrived since last looked");

  // Live partial tail arrives while watching: appears cleanly without spawning a stale divider, then transitions to committed line
  await page.evaluate(() => { ui.out.inflight = true });
  await page.evaluate(r => mc.transcript(r), {
    name: "log-ws", before: null, more: null, source: "pane", session: "mc-s1", last_output_ts: now - 2_000,
    entries: [
      {id: "mc-s1.g0:3", role: "line", text: "All green", ts: now - 5_000, kind: "pane"},
      {id: "mc-s1.g0:tail", role: "line", text: "Half written", ts: now - 2_000, kind: "pane", partial: true},
    ],
  });
  assert.equal(await page.textContent("#aout-list [data-tail='1'] .aotx"), "Half written");
  assert.equal(await page.$("#aout-looked"), null, "live tail while watching never spawns a stale divider");

  await page.evaluate(() => { ui.out.inflight = true });
  await page.evaluate(r => mc.transcript(r), {
    name: "log-ws", before: null, more: null, source: "pane", session: "mc-s1", last_output_ts: now - 1_000,
    entries: [
      {id: "mc-s1.g0:3", role: "line", text: "All green", ts: now - 5_000, kind: "pane"},
      {id: "mc-s1.g0:4", role: "line", text: "Half written completed", ts: now - 1_000, kind: "pane"},
    ],
  });
  assert.equal(await page.$("#aout-list [data-tail='1']"), null, "committed line replaces partial tail");
  assert.equal(await page.textContent("#aout-list [data-id='mc-s1.g0:4'] .aotx"), "Half written completed");
  assert.equal(await page.$("#aout-looked"), null, "live output while watching never spawns a stale 'Since you last looked' divider");

  // Closing while scrolled up (follow=false) preserves seenTs so unseen lines show 'Since you last looked' on reopen
  await page.evaluate(() => { ui.out.follow = false; ui.out.inflight = true });
  await page.evaluate(r => mc.transcript(r), {
    name: "log-ws", before: null, more: null, source: "pane", session: "mc-s1", last_output_ts: now + 5_000,
    entries: [
      {id: "mc-s1.g0:3", role: "line", text: "All green", ts: now - 5_000, kind: "pane"},
      {id: "mc-s1.g0:4", role: "line", text: "Half written completed", ts: now - 1_000, kind: "pane"},
      {id: "mc-s1.g0:5", role: "line", text: "Unseen while scrolled up", ts: now + 5_000, kind: "pane"},
    ],
  });
  await page.click("#aout-back");
  assert.equal(await page.evaluate(() => getLastLooked("log-ws")), now - 1_000, "scrolled-up close keeps seenTs, not unseen ts");

  // Narrow viewport & light appearance sanity
  await page.setViewportSize({width: 480, height: 640});
  await page.evaluate(() => { document.documentElement.dataset.appearance = "light"; openOut("log-ws") });
  await page.evaluate(r => mc.transcript(r), {
    name: "log-ws", before: null, more: null, source: "pane", session: "mc-s1", last_output_ts: now + 5_000,
    entries: [
      {id: "mc-s1.g0:4", role: "line", text: "Half written completed", ts: now - 1_000, kind: "pane"},
      {id: "mc-s1.g0:5", role: "line", text: "Unseen while scrolled up", ts: now + 5_000, kind: "pane"},
    ],
  });
  assert.equal(await page.locator("#aout-looked").count(), 1, "reopening shows divider before line that arrived while scrolled up");
  const overflow = await page.evaluate(() => document.getElementById("aout-strip").scrollWidth > window.innerWidth + 2);
  assert.equal(overflow, false, "status strip wraps cleanly at 480px width");
  await page.click("#aout-back");
});

// the footer's usage meters (issue 193): one per configured agent in config order, its popover with every window
const NOW_S = () => Math.floor(Date.now() / 1000);
const USAGE = () => [
  {id: "claude", name: "Claude", state: "ok", plan: "Claude Max", src: "api", at: NOW_S(),
   windows: [{label: "Week", pct: 64, resets: NOW_S() + 3 * 86400 + 7 * 3600 + 30}, {label: "Fable", pct: 15, resets: NOW_S() + 3 * 86400}]},
  {id: "codex", name: "Codex", state: "ok", plan: "ChatGPT Pro", src: "api", at: NOW_S(),
   windows: [{label: "5h", pct: 92, resets: NOW_S() + 2 * 3600 + 600}, {label: "Week", pct: 30, resets: NOW_S() + 5 * 86400}]},
  {id: "opencode", name: "OpenCode", state: "na", plan: "OpenCode Go", note: "OpenCode publishes no usage API: its web console shows the plan's usage"},
  {id: "pi", name: "Pi", state: "failed", note: "can't reach the usage API"}];
const meters = page => page.$$eval("#foot .um", bs => bs.map(b => ({id: b.dataset.id, state: b.dataset.state, text: b.textContent, title: b.title,
  tone: b.querySelector(".ubar")?.dataset.tone || "", err: !!b.querySelector(".uerr"), stale: b.classList.contains("stale")})));

test("quota card explains scoped pools and distinguishes unknown from zero", async page => {
  const usage = [{id: "agy", name: "Antigravity", state: "ok", windows: [], pools: [
    {label: "5h", family: "Claude + GPT", pct: 0}, {label: "Week", family: "Gemini", pct: 100, retained: true}, {label: "Flash"}]}];
  await page.evaluate(u => mc.update({...u, ts: Date.now() / 1000}), {...SNAP, usage});
  await page.click("#foot .um[data-id=agy]");
  assert.deepEqual(await page.locator("#umpop .uwin .upct").allTextContents(), ["0%", "100%", "—"]);
  assert.match(await page.textContent("#umpop"), /Claude \+ GPT.*Gemini · Last known limit.*Other poolsFlash.*unavailable.*routing skips/);
  await page.keyboard.press("Escape");
});

test("Antigravity's meter reads its own windows: a full Claude + GPT pool stays in the popover, not the headline", async page => {
  const resets = NOW_S() + 3600, usage = [{id: "agy", name: "Antigravity", state: "ok", at: NOW_S(), windows: [{label: "Flash", pct: 10, resets}],
    pools: [{label: "Flash", pct: 10, resets}, {label: "5h", family: "Claude + GPT", pct: 100, resets: NOW_S() + 7200}]}];
  await page.evaluate(u => mc.update({...u, ts: Date.now() / 1000}), {...SNAP, usage});
  const [m] = (await meters(page)).filter(x => x.id === "agy");
  assert.match(m.text, /^10%/); assert.equal(m.tone, "", "not red for the Claude + GPT pool");
  await page.click("#foot .um[data-id=agy]");
  assert.deepEqual(await page.locator("#umpop .uwin .upct").allTextContents(), ["10%", "100%"], "the popover still lists both pools");
  await page.keyboard.press("Escape");
  // a retained Gemini limit (the summary call failed) caps Gemini routing, so it does fill the meter, even with no windows of its own
  usage[0].windows = []; usage[0].pools = [{label: "Flash", pct: 10, resets}, {label: "5h", family: "Claude + GPT", pct: 100, resets},
    {label: "Week", family: "Gemini", pct: 100, resets, retained: true}];
  await page.evaluate(u => mc.update({...u, ts: Date.now() / 1000}), {...SNAP, usage});
  const [r] = (await meters(page)).filter(x => x.id === "agy");
  assert.match(r.text, /^100%/); assert.equal(r.tone, "full"); assert.doesNotMatch(r.title, /n\/a/, "pools without windows still read");
  await page.click("#foot .um[data-id=agy]");
  assert.doesNotMatch(await page.textContent("#umpop"), /No limit windows/);
  await page.keyboard.press("Escape");
});

test("Antigravity 5h and weekly pools render cleanly under Gemini and Claude + GPT without duplicating labels", async page => {
  const r5h = NOW_S() + 10800, r1w = NOW_S() + 5 * 86400, r3p = NOW_S() + 86400;
  const usage = [{
    id: "agy", name: "Antigravity", state: "ok", plan: "Google AI Ultra", at: NOW_S(),
    windows: [{label: "5h", pct: 19.5, resets: r5h}, {label: "Week", pct: 59.7, resets: r1w}],
    pools: [
      {label: "5h", pct: 19.5, resets: r5h, family: "Gemini"},
      {label: "Week", pct: 59.7, resets: r1w, family: "Gemini"},
      {label: "5h", pct: 0, resets: null, family: "Claude + GPT"},
      {label: "Week", pct: 100, resets: r3p, family: "Claude + GPT"},
    ],
  }];
  await page.evaluate(u => mc.update({...u, ts: Date.now() / 1000}), {...SNAP, usage});
  const [m] = (await meters(page)).filter(x => x.id === "agy");
  assert.match(m.text, /^60%(?:4d 23h|5d 0h)$/, "footer headline picks the tightest Gemini window (Week over 5h), ignoring Claude + GPT 100%");
  assert.equal(m.tone, "", "headline stays neutral when only Claude + GPT is at 100%");
  assert.match(m.title, /Gemini 5h: 20% used[\s\S]*Gemini Week: 60% used[\s\S]*Claude \+ GPT 5h: 0% used[\s\S]*Claude \+ GPT Week: 100% used/);
  assert.doesNotMatch(m.title, /Gemini Gemini|Claude \+ GPT Claude/, "tooltips never repeat family names");
  await page.click("#foot .um[data-id=agy]");
  assert.deepEqual(await page.locator("#umpop .uwin .ul").allTextContents(), ["5h", "Week", "5h", "Week"]);
  assert.deepEqual(await page.locator("#umpop .uwin .upct").allTextContents(), ["20%", "60%", "0%", "100%"]);
  const notes = await page.locator("#umpop .unote").allTextContents();
  assert.deepEqual(notes.slice(0, 2), ["Gemini", "Claude + GPT"]);
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#umpop"), null);
});

test("usage meters: one per agent at the footer's right end, in config order: normal, near the limit, n/a and failed", async page => {
  await page.evaluate(u => mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), USAGE());
  const m = await meters(page);
  assert.deepEqual(m.map(x => x.id), ["claude", "codex", "opencode", "pi"]);
  assert.equal(await page.$eval("#foot", f => f.lastElementChild.className), "ums", "the meters end the footer (issue 393)");
  assert.match(m[0].text, /^64%3d 7h$/); assert.equal(m[0].tone, "", "64%: the neutral bar");
  assert.match(m[0].title, /Claude \(Claude Max\)\nWeek: 64% used, resets in 3d 7h\nFable: 15% used/);
  assert.match(m[1].text, /^92%2h 1\dm$/, "the tightest window (5h), not the first"); assert.equal(m[1].tone, "near", "amber near the limit");
  assert.equal(m[2].text, "n/a"); assert.match(m[2].title, /no usage API/);
  assert.equal(m[3].text, "Refresh failed"); assert.match(m[3].title, /refresh failed\ncan't reach the usage API/);
  assert.equal(await page.$eval("#foot .um[data-id=codex] .ubar i", i => i.style.width), "92%");
  assert.equal(await page.$eval("#foot .um[data-id=claude] svg", s => s.dataset.icon), "claude");
  assert.equal(await page.$eval("#foot .um[data-id=codex] svg", s => s.dataset.icon), "openai");
});

test("a provider meter opens separate subscription windows and shows a signed-out sibling", async page => {
  const usage = [{id: "claude", name: "Claude", state: "ok", subscriptions: [
    {id: "a", provider: "claude", label: "Work", name: "Claude", state: "ok", at: NOW_S(),
     windows: [{label: "5h", pct: 100, resets: NOW_S() + 3600}]},
    {id: "b", provider: "claude", label: "Personal", name: "Claude", state: "out"},
  ]}];
  await page.evaluate(u => mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), usage);
  assert.equal(await page.$$eval("#foot .um", rows => rows.length), 1);
  await page.click("#foot .um[data-id=claude]");
  assert.deepEqual(await page.$$eval("#umpop .urow", rows => rows.map(r => [r.dataset.id, r.querySelector(".urh b").textContent])),
    [["a", "Work"], ["b", "Personal"]]);
  assert.equal(await page.textContent("#umpop .urow[data-id=a] .upct"), "100%");
  assert.match(await page.textContent("#umpop .urow[data-id=b] .unote"), /Signed out/);
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#umpop"), null);
});

test("subscription meters show family-pool routing notes, filter pools per subscription, and never render undefined in tooltips", async page => {
  const resets = NOW_S() + 3600;
  const usage = [
    {id: "claude", name: "Claude", state: "ok", subscriptions: [
      {id: "work", provider: "claude", label: "Work", name: "Claude", state: "ok", at: NOW_S(),
       windows: [{label: "Opus", pct: 100, resets}]},
      {id: "personal", provider: "claude", label: "Personal", state: "out"},
    ]},
    {id: "agy", name: "Antigravity", state: "ok", subscriptions: [
      {id: "one", provider: "agy", label: "One", name: "Antigravity", state: "ok", at: NOW_S(),
       pools: [{label: "Flash", pct: 15, resets}, {label: "5h", family: "Claude + GPT", pct: 100, resets}]},
    ]},
  ];
  await page.evaluate(u => mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), usage);
  const byId = Object.fromEntries((await meters(page)).map(m => [m.id, m]));
  assert.doesNotMatch(byId.claude.title, /\bundefined\b/);
  assert.match(byId.agy.text, /^15%/); assert.equal(byId.agy.tone, "", "Claude + GPT pool stays out of grouped headline");
  await page.click("#foot .um[data-id=claude]");
  assert.match(await page.textContent("#umpop .urow[data-id=work]"), /When a family pool is full, routing skips its models until reset\./);
  await page.keyboard.press("Escape");
  await page.click("#foot .um[data-id=agy]");
  assert.deepEqual(await page.locator("#umpop .uwin .upct").allTextContents(), ["15%", "100%"]);
  await page.keyboard.press("Escape");
});

test("usage meters sit at the footer's right edge, on the board and on a workspace page, and the last one's popover stays on screen (issue 393)", async page => {
  await page.evaluate(s => mc.update(s), {...SNAP, ts: Date.now() / 1000, usage: USAGE()});
  const edge = () => page.$eval("#foot", f => { const um = f.querySelector(".ums").getBoundingClientRect(), fr = f.getBoundingClientRect(),
    pad = parseFloat(getComputedStyle(f).paddingRight), rest = [...f.children].filter(k => !k.classList.contains("ums")).map(k => k.getBoundingClientRect().right);
    return {gap: Math.round(fr.right - pad - um.right), before: rest.every(r => r <= um.left + 0.5), n: rest.length} });
  for (const where of ["board", "page"]) {
    if (where === "page") await page.evaluate(() => openPage("plan-a"));
    const e = await edge();
    assert.equal(e.gap, 0, `${where}: flush with the footer's right padding`); assert.ok(e.before && e.n > 0, `${where}: everything else sits to its left`);
  }
  const resize = async width => { await page.setViewportSize({width, height: 800}); await page.evaluate(() => footer()) };  // the resize handler's footer() waits 60 ms: settle it now
  await page.evaluate(() => closePage());
  for (const width of [1280, 640]) {
    await resize(width);
    await page.click("#foot .um[data-id=pi]");
    const b = await page.$eval("#umpop", p => ({l: p.offsetLeft, r: p.offsetLeft + p.offsetWidth, b: p.offsetTop + p.offsetHeight, f: document.getElementById("foot").getBoundingClientRect().top}));  // its box, not mid-way through the grow-in
    assert.ok(b.l >= 8 && b.r <= width - 8 && b.b <= b.f, `${width}px: the popover stays inside the window, above the footer: ${JSON.stringify(b)}`);
    if (width === 1280) assert.ok(Math.abs(b.r - (width - 8)) < 1, `the last meter's popover hugs the right edge: ${JSON.stringify(b)}`);
    await page.keyboard.press("Escape");
  }
  for (const width of [1280, 480]) {
    await resize(width);
    for (const id of ["claude", "codex", "opencode", "pi"]) {  // all four fit once the footer settles, at 480 too
      await page.click(`#foot .um[data-id=${id}]`);
      const b = await page.$eval("#umpop", (p, id) => { const r = document.querySelector(`#foot .um[data-id=${id}]`).getBoundingClientRect();  // the meter as it is now, beside the popover
        return {l: p.offsetLeft, r: p.offsetLeft + p.offsetWidth, o: getComputedStyle(p).transformOrigin, mid: (r.left + r.right) / 2} }, id);
      assert.ok(b.l >= 8, `${width}px ${id}: inside the window`);
      assert.ok(b.r <= width - 8, `${width}px ${id}: inside the window's right edge`);
      assert.ok(Math.abs(parseFloat(b.o) - (b.mid - b.l)) < 1, `${width}px ${id}: grows from its meter: ${JSON.stringify(b)}`);
      await page.keyboard.press("Escape");
    }
  }
});

test("usage meters: at the limit is red; a failed refresh keeps its last windows with a warning; old data says its age", async page => {
  const u = USAGE(); u[0].windows[0].pct = 100; u[1] = {...u[1], state: "failed", note: "rate limited: trying again in 5 minutes", at: NOW_S() - 1200};
  u[3] = {id: "pi", name: "Pi", state: "ok", at: NOW_S() - 7200, note: "from the last session instead", windows: [{label: "Week", pct: 10, resets: null}]};
  await page.evaluate(u => mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), u);
  const m = await meters(page);
  assert.equal(m[0].tone, "full"); assert.match(m[0].text, /^100%/);
  assert.ok(m[1].err, "the failed one shows the alert glyph"); assert.match(m[1].title, /Refresh failed: rate limited.*These are from 20m ago/s);
  assert.ok(m[3].stale); assert.match(m[3].title, /As of 2h ago \(from the last session instead\)/); assert.equal(m[3].text, "10%", "no reset time: no countdown");
  await page.click("#foot .um[data-id=codex]");
  assert.deepEqual(await page.$$eval("#umpop .urow", rs => rs.map(r => r.dataset.id)), ["codex"], "codex button opens only codex");
  assert.match(await page.textContent(".urow[data-id=codex] .unote"), /Refresh failed: rate limited.*From 20m ago/);
  await page.click("#foot .um[data-id=pi]");
  assert.deepEqual(await page.$$eval("#umpop .urow", rs => rs.map(r => r.dataset.id)), ["pi"], "clicking another meter switches the popover to that provider");
  assert.match(await page.textContent(".urow[data-id=pi] .unote"), /As of 2h ago: from the last session instead/);
});

test("usage meters: of two windows at the same %, the meter and the popover's header give the later reset", async page => {
  const u = USAGE(); u[0] = {...u[0], windows: [{label: "Week", pct: 100, resets: NOW_S() + 14 * 3600 + 1800}, {label: "Opus", pct: 100, resets: NOW_S() + 2 * 86400 + 21 * 3600 + 30}]};
  await page.evaluate(u => mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), u);
  assert.match((await meters(page))[0].text, /^100%2d 21h$/, "blocked until the later one resets");
  await page.click("#foot .um[data-id=claude]");
  assert.equal(await page.textContent("#umpop .urow[data-id=claude] .urr"), "Resets in 2d 21h");
  await page.keyboard.press("Escape");
  // "the same %" is the shown %: 99.6 reads 100%, so its later reset still wins, whichever of the two is the 99.6
  for (const [a, b] of [[100, 99.6], [99.6, 100]]) {
    const v = USAGE(); v[0] = {...v[0], windows: [{label: "Week", pct: a, resets: NOW_S() + 14 * 3600 + 1800}, {label: "Opus", pct: b, resets: NOW_S() + 2 * 86400 + 21 * 3600 + 30}]};
    await page.evaluate(v => mc.update({ts: Date.now() / 1000, scanned: 2 + v[0].windows[0].pct, pucks: [], usage: v}), v);
    assert.match((await meters(page))[0].text, /^100%2d 21h$/, `Week ${a}%, Opus ${b}%`);
  }
});

test("usage meters: a window whose reset has passed reads — (no new reading) and stops being the tightest; Esc elsewhere isn't taken", async page => {
  const u = USAGE(); u[0] = {...u[0], state: "failed", note: "token expired", at: NOW_S() - 36000,
    windows: [{label: "5h", pct: 95, resets: NOW_S() - 30000}, {label: "Week", pct: 40, resets: NOW_S() + 86400}]};
  await page.evaluate(u => mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), u);
  const m = (await meters(page))[0];
  assert.match(m.text, /^40%1d 0h$/, "the week, not yesterday's 95% 5h"); assert.equal(m.tone, "");
  assert.match(m.title, /5h: reset since, no new reading\nWeek: 40% used, resets in 1d 0h/);
  await page.click("#foot .um[data-id=claude]");
  assert.deepEqual(await page.$$eval("#umpop .urow[data-id=claude] .uwin", ws => ws.map(w => [w.querySelector(".upct").textContent, w.querySelector(".ur").textContent])),
    [["—", "reset"], ["40%", "in 1d 0h"]]);
  await page.evaluate(() => { const i = document.createElement("input"); i.id = "elsewhere"; document.body.append(i); i.focus() });
  const taken = await page.evaluate(() => { const e = new KeyboardEvent("keydown", {key: "Escape", bubbles: true, cancelable: true}); document.activeElement.dispatchEvent(e); return e.defaultPrevented });
  assert.equal(taken, false, "Esc in another field is that field's"); assert.ok(await page.$("#umpop"), "and the popover stays");
  await page.focus("#umpop"); await page.keyboard.press("Escape");
  assert.equal(await page.$("#umpop"), null); assert.equal(await page.evaluate(() => document.activeElement?.dataset.id), "claude", "focus back on its meter");
  await page.click("#foot .um[data-id=codex]"); await page.click("#umpop .urow[data-id=codex] b"); await page.keyboard.press("Escape");
  assert.equal(await page.$("#umpop"), null, "Esc after a click on its text still closes it");
  const v = USAGE(); v[0] = {...v[0], windows: [{label: "5h", pct: 95, resets: NOW_S() - 60}]}; v[1] = {...v[1], windows: [{label: "5h", pct: 40, resets: null}]};
  await page.evaluate(u => mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), v);
  const mm = await meters(page);
  assert.equal(mm[0].text, "—", "every window reset since: a dash, not n/a"); assert.equal(mm[1].text, "40%", "no reset time: the %, no countdown");
  await page.click("#foot .um[data-id=codex]");
  assert.deepEqual(await page.$$eval("#umpop .urow[data-id=codex] .uwin", ws => ws.map(w => [w.querySelector(".upct").textContent, w.querySelector(".ur").textContent])), [["40%", ""]]);
  await page.keyboard.press("Escape");
  v[0] = {...v[0], state: "failed", note: "timeout", at: NOW_S() - 7200};
  await page.evaluate(u => mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), v);
  const f0 = (await meters(page))[0];
  assert.equal(f0.text, "—"); assert.ok(f0.err); assert.match(f0.title, /5h: reset since, no new reading\nRefresh failed: timeout\. These are from 2h ago/);
  await page.click("#foot .um[data-id=claude]"); await page.evaluate(() => footer());
  assert.match(await page.textContent("#umpop .urow[data-id=claude] .unote"), /Refresh failed: timeout\. From 2h ago\./);
  assert.equal(await page.textContent("#umpop .urow[data-id=claude] .uwin .ur"), "reset", "popover shows reset when all windows reset");
  await page.keyboard.press("Escape");
  const w = USAGE(); w[0] = {...w[0], state: "failed", note: "timeout", at: 0, windows: [{label: "5h", pct: 50, resets: NOW_S() + 30}]};
  await page.evaluate(u => mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), w);
  const fw = (await meters(page))[0];
  assert.equal(fw.text, "50%<1m");
  assert.ok(fw.title.includes("resets in <1m") && !fw.title.includes("in now") && !fw.title.includes("From .") && !fw.title.includes("from ."), fw.title);
  await page.click("#foot .um[data-id=claude]");
  assert.equal(await page.textContent("#umpop .urow[data-id=claude] .urr"), "Resets in <1m");
  assert.equal(await page.textContent("#umpop .urow[data-id=claude] .unote"), "Refresh failed: timeout");
  // Fresh state:"ok" rollout fallback still surfaces its note; umTone rounds with umPctText; stale near-limit keeps amber
  const f = USAGE();
  f[0] = {...f[0], at: NOW_S(), note: "rate limited; from the last session instead", windows: [{label: "5h", pct: 99.6, resets: NOW_S() + 3600}]};
  f[1] = {...f[1], at: NOW_S() - 7200, windows: [{label: "5h", pct: 79.6, resets: NOW_S() + 3600}]};
  await page.evaluate(u => mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), f);
  const mf = await meters(page);
  assert.equal(mf[0].tone, "full", "99.6 rounds to 100% and uses full tone");
  assert.equal(mf[1].tone, "near", "79.6 rounds to 80% and uses near tone");
  assert.match(mf[0].title, /from the last session instead/, "fresh ok fallback note shows in tooltip");
  assert.match(await page.textContent("#umpop .urow[data-id=claude] .unote"), /from the last session instead/, "fresh ok fallback note shows in popover");
  await page.click("#foot .um[data-id=codex]");
  assert.equal(await page.$eval("#umpop .urow[data-id=codex] .upct", e => getComputedStyle(e).color),
    await page.$eval("#foot .um[data-id=codex] .upct", e => getComputedStyle(e).color), "stale near-limit row keeps amber color matching footer");
  await page.keyboard.press("Escape");
});

test("usage popover: each meter opens only its own provider, switches on another click, toggles off, and closes on Escape or outside click", async page => {
  await page.evaluate(u => mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), USAGE());
  assert.equal(await page.$("#umpop"), null);
  await page.click("#foot .um[data-id=claude]");
  assert.equal(await page.getAttribute("#foot .um[data-id=claude]", "aria-expanded"), "true");
  assert.equal(await page.getAttribute("#foot .um[data-id=codex]", "aria-expanded"), "false", "only the meter it opened from");
  assert.deepEqual(await page.$$eval("#umpop .urow", rs => rs.map(r => r.dataset.id)), ["claude"]);
  const wins = await page.$$eval("#umpop .urow[data-id=claude] .uwin", ws => ws.map(w => [w.querySelector(".ul").textContent, w.querySelector(".upct").textContent, w.querySelector(".ur").textContent]));
  assert.deepEqual(wins, [["Week", "64%", "in 3d 7h"], ["Fable", "15%", "in 3d 0h"]]);
  assert.equal(await page.textContent("#umpop .urow[data-id=claude] .uplan"), "Claude Max");
  const box = await page.$eval("#umpop", p => { const r = p.getBoundingClientRect(), f = document.getElementById("foot").getBoundingClientRect(); return {bottom: r.bottom, foot: f.top, left: r.left} });
  assert.ok(box.bottom <= box.foot, "above the footer"); assert.ok(box.left >= 8);
  // Clicking another provider switches the popover in place to that provider
  await page.click("#foot .um[data-id=codex]");
  assert.equal(await page.getAttribute("#foot .um[data-id=claude]", "aria-expanded"), "false");
  assert.equal(await page.getAttribute("#foot .um[data-id=codex]", "aria-expanded"), "true");
  assert.deepEqual(await page.$$eval("#umpop .urow", rs => rs.map(r => r.dataset.id)), ["codex"]);
  assert.match(await page.textContent("#umpop .urow[data-id=codex] .urr"), /^Resets in 2h 1\dm$/);
  await page.click("#foot .um[data-id=opencode]");
  assert.deepEqual(await page.$$eval("#umpop .urow", rs => rs.map(r => r.dataset.id)), ["opencode"]);
  assert.equal(await page.$$eval("#umpop .urow[data-id=opencode] .uwin", w => w.length), 0);
  assert.match(await page.textContent("#umpop .urow[data-id=opencode] .unote"), /^n\/a: OpenCode publishes no usage API/);
  await page.click("#foot .um[data-id=pi]");
  assert.deepEqual(await page.$$eval("#umpop .urow", rs => rs.map(r => r.dataset.id)), ["pi"]);
  assert.match(await page.textContent("#umpop .urow[data-id=pi] .unote"), /^Refresh failed: can't reach the usage API$/);
  // Clicking the active provider again closes it
  await page.click("#foot .um[data-id=pi]");
  assert.equal(await page.$("#umpop"), null);
  assert.equal(await page.getAttribute("#foot .um[data-id=pi]", "aria-expanded"), "false");
  // Fresh snapshot redraws the open provider in place, and closes if that provider disappears
  await page.click("#foot .um[data-id=claude]");
  await page.evaluate(u => mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), USAGE());
  assert.deepEqual(await page.$$eval("#umpop .urow", rs => rs.map(r => r.dataset.id)), ["claude"]);
  await page.evaluate(u => mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), USAGE().slice(1));
  assert.equal(await page.$("#umpop"), null, "removing the open provider closes the popover");
  await page.evaluate(u => mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), USAGE());
  await page.click("#foot .um[data-id=claude]");
  await page.keyboard.press("Escape"); assert.equal(await page.$("#umpop"), null);
  assert.equal(await page.getAttribute("#foot .um[data-id=claude]", "aria-expanded"), "false");
  await page.click("#foot .um[data-id=pi]"); await page.mouse.click(600, 300); assert.equal(await page.$("#umpop"), null, "a click outside closes it");
  // 1m countdown, focus preserved across footer rebuild, malformed windows guarded, non-identifier id Esc dismissal, narrow viewport clamp
  const edge = [
    {id: 'a"b]c', name: "Odd", state: "ok", at: NOW_S(), windows: [null, {label: "5h", pct: NaN, resets: NOW_S() + 65}, {label: "Week", pct: 120, resets: NOW_S() + 65}]},
    ...USAGE().slice(0, 2),
  ];
  await page.evaluate(u => mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), edge);
  const me = await meters(page);
  assert.equal(me[0].text, "100%1m", "clamps >100%, skips null/NaN windows, and formats 1m countdown");
  await page.evaluate(() => document.querySelector("#foot .um").focus());
  await page.evaluate(() => footer());
  assert.equal(await page.evaluate(() => document.activeElement?.dataset.id), 'a"b]c', "footer rebuild keeps focus on the focused meter");
  await page.evaluate(() => document.querySelector("#foot .um").click());
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#umpop"), null, "Esc closes popover even when id has quotes/brackets");
  assert.equal(await page.evaluate(() => document.activeElement?.dataset.id), 'a"b]c', "Esc restores focus to meter with special id");
  await page.setViewportSize({width: 300, height: 700});
  await page.evaluate(() => footer());
  await page.evaluate(() => document.querySelector("#foot .um").click());
  const narrow = await page.$eval("#umpop", p => { const r = p.getBoundingClientRect(); return {left: r.left, right: r.right, vw: innerWidth} });
  assert.ok(narrow.left >= 8 && narrow.right <= narrow.vw - 7, `popover stays within narrow viewport: ${JSON.stringify(narrow)}`);
  await page.keyboard.press("Escape");
  await page.setViewportSize({width: 1200, height: 800});
  await page.evaluate(() => mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: []}));
  assert.equal(await page.$("#foot .ums"), null, "no agent reports: no meters");
});

test("usage pop-up Reset is capability-gated, confirms with disclosures, cancels safely, scopes to one subscription, and distinguishes errors", async page => {
  const now = NOW_S();
  const baseUsage = () => [
    {id: "claude", name: "Claude", state: "ok", plan: "Claude Max", at: now,
     windows: [{label: "5h", pct: 80, resets: now + 3600}]},
    {id: "codex", name: "Codex", state: "ok", _host: "devbox", subscriptions: [
      {id: "work", provider: "codex", label: "Work", name: "Codex", state: "ok", plan: "ChatGPT Pro", at: now, _host: "devbox",
       windows: [{label: "5h", pct: 95, resets: now + 1800}],
       reset: {supported: true, kind: "banked_credit", available: 2, total: 2, credit_id: "cred-work-1",
               title: "Earned reset", cost: "Uses 1 of 2 available reset credits (free, cannot be undone).",
               effect: "Resets eligible Codex usage windows for this subscription and starts a new rolling window.",
               expires_at: now + 86400 * 10}},
      {id: "personal", provider: "codex", label: "Personal", name: "Codex", state: "ok", plan: "ChatGPT Plus", at: now, _host: "devbox",
       windows: [{label: "5h", pct: 42, resets: now + 7200}]},
    ]},
    {id: "agy", name: "Antigravity", state: "ok", at: now, windows: [{label: "Gemini", pct: 30, resets: now + 3600}]},
    {id: "opencode", name: "OpenCode", state: "na", note: "OpenCode publishes no usage API"},
  ];
  await page.evaluate(u => { window.__posts.length = 0; mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}) }, baseUsage());

  // Unsupported providers hide Reset completely
  for (const id of ["claude", "agy", "opencode"]) {
    await page.click(`#foot .um[data-id=${id}]`);
    assert.equal(await page.$$eval("#umpop .ureset-btn", b => b.length), 0, `${id} must hide Reset`);
  }

  // Multi-subscription Codex: Reset shows ONLY on the supported subscription ("work"), hidden on "personal"
  await page.click("#foot .um[data-id=codex]");
  assert.equal(await page.$$eval("#umpop .urow[data-id=work] .ureset-btn", b => b.length), 1);
  assert.equal(await page.$$eval("#umpop .urow[data-id=personal] .ureset-btn", b => b.length), 0);
  assert.match(await page.textContent("#umpop .urow[data-id=work] .uavail"), /2 reset credits available/);

  // Clicking Reset… opens confirmation identifying provider, subscription, plan, cost and consequences, without executing
  await page.click("#umpop .urow[data-id=work] .ureset-btn");
  const confirmText = await page.textContent("#umpop .urow[data-id=work] .uconfirm");
  assert.match(confirmText, /Reset Codex usage\?/);
  assert.match(confirmText, /Subscription: Work \(ChatGPT Pro\)/);
  assert.match(confirmText, /Uses 1 of 2 available reset credits/);
  assert.match(confirmText, /Earned reset/);
  assert.match(confirmText, /starts a new rolling window/);
  assert.deepEqual(await page.evaluate(() => window.__posts.filter(m => m.cmd === "usageReset")), [], "nothing sent before explicit confirmation");

  // Cancelling via button leaves usage unchanged and sends nothing
  await page.click("#umpop .ucancel-btn");
  assert.equal(await page.$("#umpop .uconfirm"), null);
  assert.deepEqual(await page.$$eval("#umpop .urow .upct", xs => xs.map(x => x.textContent)), ["95%", "42%"]);
  assert.deepEqual(await page.evaluate(() => window.__posts.filter(m => m.cmd === "usageReset")), []);

  // Cancelling via Escape dismisses confirmation without closing the pop-up
  await page.click("#umpop .urow[data-id=work] .ureset-btn");
  assert.ok(await page.$("#umpop .uconfirm"));
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#umpop .uconfirm"), null, "Escape cancels confirm first");
  assert.ok(await page.$("#umpop"), "pop-up stays open after cancelling confirm");

  // Background poll while confirm is open updates creditId without closing confirm, and hides invalid expiry dates
  await page.click("#umpop .urow[data-id=work] .ureset-btn");
  const rotated = baseUsage();
  rotated[1].subscriptions[0].reset.credit_id = "cred-work-2";
  rotated[1].subscriptions[0].reset.expires_at = 1e20;
  await page.evaluate(u => mc.heartbeat({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), rotated);
  assert.ok(await page.$("#umpop .uconfirm"), "confirm box stays open across heartbeat");
  assert.doesNotMatch(await page.textContent("#umpop .uconfirm"), /Invalid Date/, "out-of-range expiry omitted");

  // Explicit confirmation executes scoped reset, spins working icon, blocks duplicate clicks, then updates usage + reset time while leaving personal untouched
  await page.click("#umpop .uconfirm-btn");
  assert.equal(await page.getAttribute("#umpop .uconfirm-btn", "disabled"), "");
  assert.match(await page.textContent("#umpop .uconfirm-btn"), /Resetting/);
  assert.equal(await page.$eval("#umpop .uconfirm-btn svg[data-icon=working]", el => getComputedStyle(el).animationName), "spin", "busy spinner must animate");
  await page.evaluate(() => document.querySelector("#umpop .uconfirm-btn")?.dispatchEvent(new MouseEvent("click", {bubbles: true})));
  const sent = await page.evaluate(() => window.__posts.filter(m => m.cmd === "usageReset"));
  assert.equal(sent.length, 1);
  assert.equal(sent[0].provider, "codex");
  assert.equal(sent[0].subscription, "work");
  assert.equal(sent[0].host, "devbox");
  assert.equal(sent[0].creditId, "cred-work-2");
  assert.ok(sent[0].idempotencyKey && sent[0].idempotencyKey.length >= 8);

  const afterReset = baseUsage();
  afterReset[1].subscriptions[0].windows = [{label: "5h", pct: 0, resets: now + 5 * 3600}];
  delete afterReset[1].subscriptions[0].reset;
  await page.evaluate(u => mc.usageResetResult({ok: true, status: "reset", provider: "codex", subscription: "work",
    message: "Usage reset confirmed and refreshed.", usage: u}), afterReset);
  assert.equal(await page.$("#umpop .uconfirm"), null);
  assert.deepEqual(await page.$$eval("#umpop .urow .upct", xs => xs.map(x => x.textContent)), ["0%", "42%"]);
  assert.match(await page.textContent("#umpop .urow[data-id=work] .urr"), /^Resets in (4h 5\dm|5h 0m)$/);
  assert.equal(await page.$$eval("#umpop .urow[data-id=work] .ureset-btn", b => b.length), 0, "hidden once credits exhausted");
  assert.match(await page.textContent("#umpop .urow[data-id=work] .uresult.ok"), /Usage reset confirmed/);

  // Distinguish failed display refresh from failed reset, plus uncertain outcome and definite failure
  await page.evaluate(() => mc.usageResetResult({ok: true, status: "reset_refresh_failed", provider: "codex", subscription: "work",
    message: "Usage reset succeeded, but refreshing displayed usage failed: network."}));
  assert.match(await page.textContent("#umpop .urow[data-id=work] .uresult.warn"), /succeeded, but refreshing displayed usage failed/);

  await page.evaluate(() => mc.usageResetResult({ok: false, status: "uncertain", uncertain: true, provider: "codex", subscription: "work",
    message: "Reset outcome is uncertain: Codex timed out."}));
  assert.match(await page.textContent("#umpop .urow[data-id=work] .uresult.warn"), /outcome is uncertain/);

  await page.evaluate(() => mc.usageResetResult({ok: false, status: "nothing_to_reset", uncertain: false, provider: "codex", subscription: "work",
    message: "Reset not applied: no usage window is currently eligible."}));
  assert.match(await page.textContent("#umpop .urow[data-id=work] .uresult.bad"), /Reset not applied/);

  // Background poll removing reset while confirm is open dismisses confirm with status note
  await page.evaluate(u => mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), baseUsage());
  await page.click("#umpop .urow[data-id=work] .ureset-btn");
  assert.ok(await page.$("#umpop .uconfirm"));
  await page.evaluate(u => mc.heartbeat({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), afterReset);
  assert.equal(await page.$("#umpop .uconfirm"), null);
  assert.match(await page.textContent("#umpop .urow[data-id=work] .uresult.warn"), /no longer available/);

  // Unread reset feedback arriving while pop-up is closed survives reopening, then clears after being viewed
  await page.evaluate(u => mc.update({ts: Date.now() / 1000, scanned: 1, pucks: [], usage: u}), baseUsage());
  await page.click("#umpop .urow[data-id=work] .ureset-btn");
  await page.click("#umpop .uconfirm-btn");
  await page.keyboard.press("Escape");  // closes pop-up while reset is still in flight
  assert.equal(await page.$("#umpop"), null);
  await page.evaluate(() => mc.usageResetResult({ok: false, status: "uncertain", uncertain: true, provider: "codex", subscription: "work",
    message: "Reset outcome is uncertain: transport dropped."}));
  await page.click("#foot .um[data-id=codex]");
  assert.match(await page.textContent("#umpop .urow[data-id=work] .uresult.warn"), /transport dropped/, "unread feedback must be shown on reopen");
  await page.keyboard.press("Escape");
  await page.click("#foot .um[data-id=codex]");
  assert.equal(await page.$("#umpop .urow[data-id=work] .uresult"), null, "seen feedback clears after close");

  await page.keyboard.press("Escape");
  assert.equal(await page.$("#umpop"), null);
});

// ---------- the agent log view, phases 2-3 (issue 191) ----------
const LOGNOW = Date.now();
function paneLog(){  // a Claude Code pane: two prompts, tool calls with output, two failing lines
  let i = 0; const L = (min, text) => ({id: `mc-s1.g0:${i++}`, role: "line", text, ts: LOGNOW - min * 60e3, kind: "pane"});
  return [
    L(22, "> Fix the flaky retry test"),
    L(21, "⏺ Bash(pytest -q -k retry)"), ...Array.from({length: 34}, (_, k) => L(20.9, `  case_${k} PASSED`)),
    L(20, "⏺ The test waits on a real clock."),
    L(14, "> CI still fails on the retry path"),
    L(13, "⏺ Read(scripts/queue.py)"), L(13, "  ⎿  Read 212 lines"),
    L(3, "⏺ Bash(pytest -q tests/test_queue.py)"), L(3, "  ⎿  ....F...."),
    L(3, "     FAILED tests/test_queue.py::test_retry_after_churn - AssertionError: 64 != 1"), L(3, "     1 failed, 8 passed in 2.41s"),
    L(1, "⏺ Bash(pytest -q tests/test_queue.py)"), L(1, "  ⎿  9 passed in 2.10s"),
  ];
}
async function openLog(page, entries = paneLog(), extra = {}){
  await page.evaluate(() => openOut("plan-b"));
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: null, source: "pane", last_output_ts: Date.now() - 60e3, entries, ...extra});
}
const visibleTexts = page => page.$$eval("#aout-list > [data-id]:not([hidden]) .aotx", es => es.map(e => e.textContent));

test("log view: tool calls and prompts fold, a long finished call starts folded, Fold all folds every section", async page => {
  await openLog(page);
  assert.equal(await page.locator("#aout-list > .sec").count(), 4, "each tool call is a section header");
  assert.equal(await page.locator("#aout-list > .turn").count(), 2, "each prompt starts a turn");
  assert.match(await page.textContent("#aout-list > .sec >> nth=0"), /34 lines/, "a header says how much it holds");
  assert.match(await page.textContent("#aout-list > .turn >> nth=1"), /3 tool calls/);
  assert.equal(await page.locator("#aout-list > .in:not([hidden])").count(), 1 + 3 + 1, "the 34-line call folded itself; the rest stay open");
  await page.click("#aout-list > .sec >> nth=0 >> .aofold");
  assert.equal(await page.locator("#aout-list > .in:not([hidden])").count(), 34 + 5, "unfolded by hand");
  await page.click("#aout-list > .sec >> nth=0 >> .aofold");
  await page.click("#aout-list > .turn >> nth=1 >> .aofold");
  assert.deepEqual(await visibleTexts(page), ["> Fix the flaky retry test", "⏺ Bash(pytest -q -k retry)", "⏺ The test waits on a real clock.", "> CI still fails on the retry path"], "a folded turn hides its calls and their output");
  assert.equal(await page.getAttribute("#aout-list > .turn >> nth=1 >> .aofold", "aria-expanded"), "false");
  await page.focus("#aout-list > .sec >> nth=1 >> .aofold"); await page.keyboard.press("Enter");
  assert.equal(await page.evaluate(() => document.activeElement.classList.contains("aofold")), true, "a fold toggled from the keyboard keeps it");
  await page.keyboard.press("Enter");
  await page.focus("#aout-log"); await page.keyboard.press("Home"); await page.keyboard.press("]"); await page.keyboard.press("]");
  await page.keyboard.press("f");
  assert.equal(await page.getAttribute("#aout-list > .sec >> nth=1 >> .aofold", "aria-expanded"), "false", "F folds the call you jumped to");
  await page.keyboard.press("f");
  assert.equal(await page.getAttribute("#aout-list > .sec >> nth=1 >> .aofold", "aria-expanded"), "true", "and F again unfolds it");
  await page.focus("#aout-q");
  for (let k = 0; k < 12; k++) { await page.keyboard.press("Tab"); assert.equal(await page.evaluate(() => document.activeElement.classList.contains("aofold")), false, "Tab skips the fold buttons") }
  await page.click("#aout-foldall");
  assert.equal(await page.locator("#aout-list > [data-id]:not([hidden])").count(), 2, "Fold all leaves the prompts");
  assert.match(await page.textContent("#aout-foldall"), /Unfold all/);
  await page.click("#aout-foldall");
  assert.equal(await page.locator("#aout-list > [data-id][hidden]").count(), 0, "Unfold all shows everything");
  // a refresh appends without undoing any of it
  await page.click("#aout-list > .sec >> nth=1 >> .aofold");
  const e = paneLog(); e.push({id: "mc-s1.g0:99", role: "line", text: "  ⎿  pushed", ts: Date.now(), kind: "pane"});
  await nextPoll(page, 2);
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: null, source: "pane", last_output_ts: Date.now(), entries: e});
  assert.equal(await page.locator("#aout-list > .sec >> nth=1 >> .aofold").getAttribute("aria-expanded"), "false", "a fold survives a refresh");
  assert.match(await page.textContent("#aout-list > .sec >> nth=3"), /2 lines/, "new output joins its call");
});

test("log view: search marks every match, steps through them, finds them inside folds; Esc clears, then closes", async page => {
  await openLog(page);
  await page.click("#aout-foldall");
  await page.click("#aout-q"); await page.keyboard.type("PASSED");
  await page.waitForFunction(() => /of 36/.test(document.getElementById("aout-qn").textContent));
  assert.equal(await page.textContent("#aout-qn"), "36 of 36", "the newest match first (case doesn't matter: \"9 passed\" too)");
  assert.equal(await page.locator("#aout-list mark").count(), 36);
  assert.equal(await page.locator("#aout-list mark.cur").count(), 1);
  assert.equal(await page.locator("#aout-list > [data-id]:not([hidden]) mark").count(), 36, "matches show even in a folded call");
  await page.keyboard.press("Enter");
  assert.equal(await page.textContent("#aout-qn"), "1 of 36", "Return wraps to the first");
  await page.keyboard.press("Shift+Enter");
  assert.equal(await page.textContent("#aout-qn"), "36 of 36");
  await page.click("#aout-qprev");
  assert.equal(await page.textContent("#aout-qn"), "35 of 36");
  assert.equal(await page.$eval("#aout-list mark.cur", m => m.textContent), "passed");
  // new output that matches joins the count; the current match stays the current one
  const more = paneLog(); more.push({id: "mc-s1.g0:99", role: "line", text: "  ⎿  2 passed", ts: Date.now(), kind: "pane"});
  await nextPoll(page, 2);
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: null, source: "pane", last_output_ts: Date.now(), entries: more});
  assert.equal(await page.textContent("#aout-qn"), "35 of 37", "a refresh's matches are counted, the current one kept");
  assert.equal(await page.locator("#aout-list mark").count(), 37);
  await page.click("#aout-filter [data-f=err]");
  assert.equal(await page.textContent("#aout-qn"), "1 of 1", "under the Errors filter, only the error that matches");
  await page.click("#aout-filter [data-f=all]");
  await page.fill("#aout-q", "nothing like it"); await page.waitForFunction(() => /No matches/.test(document.getElementById("aout-qn").textContent));
  await page.focus("#aout-q");
  await page.keyboard.press("Escape");
  assert.equal(await page.inputValue("#aout-q"), "", "Esc clears the search first");
  assert.equal(await page.locator("#aout-list mark").count(), 0);
  assert.ok(await page.isVisible("#aout"), "and keeps the view open");
  await page.keyboard.press("Escape"); await page.keyboard.press("Escape");
  assert.equal(await page.$("#aout"), null, "then Esc closes it");
});

test("log view: the kind filter counts and shows only that kind, with an empty state; Jump to and its keys", async page => {
  await openLog(page);
  assert.deepEqual(await page.$$eval("#aout-filter button", bs => bs.map(b => b.textContent)), ["All46", "Tool calls4", "Errors2", "Prompts2"]);
  await page.click("#aout-filter [data-f=err]");
  assert.deepEqual(await visibleTexts(page), ["     FAILED tests/test_queue.py::test_retry_after_churn - AssertionError: 64 != 1", "     1 failed, 8 passed in 2.41s"]);
  assert.equal(await page.getAttribute("#aout-filter [data-f=err]", "aria-pressed"), "true");
  assert.equal(await page.isDisabled("#aout-foldall"), true, "folding means nothing in a filtered view");
  await page.click("#aout-filter [data-f=prompt]");
  assert.equal((await visibleTexts(page)).length, 2);
  // no errors at all: the empty state, and its way back
  const clean = paneLog().filter(e => !/FAILED|failed/.test(e.text));
  await page.evaluate(() => closeOut(false));
  await openLog(page, clean);
  await page.click("#aout-filter [data-f=err]");
  assert.ok(await page.isVisible("#aout-empty"));
  assert.match(await page.textContent("#aout-empty"), /No errors in what's loaded/);
  await page.click("#aout-empty button");
  assert.equal(await page.isVisible("#aout-empty"), false);
  assert.equal(await page.getAttribute("#aout-filter [data-f=all]", "aria-pressed"), "true");
  // Jump to
  await page.evaluate(() => closeOut(false));
  await openLog(page);
  await page.$eval("#aout-log", e => { e.scrollTop = 0; e.dispatchEvent(new Event("scroll")) });
  await page.click("#aout-jumpbtn");
  assert.equal(await page.getAttribute("#aout-jumpbtn", "aria-expanded"), "true");
  assert.equal(await page.evaluate(() => document.activeElement.getAttribute("role")), "menuitem", "the menu takes the keyboard");
  await page.click("#aout-jump [role=menuitem]:has-text('Next error')");
  assert.equal(await page.$("#aout-jump"), null);
  assert.match(await page.textContent("#aout-list > .aoat"), /FAILED/, "it lands on the first error");
  await page.focus("#aout-log");
  await page.keyboard.press("e");
  assert.match(await page.textContent("#aout-list > .aoat"), /1 failed/, "E: the next one");
  await page.keyboard.press("e");
  assert.match(await page.textContent("#aout-note"), /No later error/, "and says when there are no more");
  await page.keyboard.press("Shift+E");
  assert.match(await page.textContent("#aout-list > .aoat"), /FAILED/, "⇧E goes back");
  await page.keyboard.press("[");
  assert.match(await page.textContent("#aout-list > .aoat"), /Bash\(pytest -q tests/, "[ the call before");
  // from a filtered view, a jump starts where you were, not at the bottom
  await page.$eval("#aout-log", e => { e.scrollTop = 0; e.dispatchEvent(new Event("scroll")) });
  await page.evaluate(() => document.querySelectorAll(".aoat").forEach(x => x.classList.remove("aoat")));
  await page.click("#aout-filter [data-f=prompt]"); await page.$eval("#aout-log", e => { e.scrollTop = 0; e.dispatchEvent(new Event("scroll")) });
  await page.focus("#aout-log"); await page.keyboard.press("e");
  assert.match(await page.textContent("#aout-list > .aoat"), /FAILED/, "E from the Prompts filter finds the first error");
  assert.equal(await page.getAttribute("#aout-filter [data-f=all]", "aria-pressed"), "true");
  await page.click("#aout-jumpbtn"); await page.keyboard.press("Escape");
  assert.equal(await page.$("#aout-jump"), null, "Esc closes the menu, not the view");
  assert.ok(await page.isVisible("#aout"));
});

test("log view: a working agent quiet for 10 min gets a stuck banner; a repeating block, a looping one; dismissed, it stays away", async page => {
  const quiet = paneLog().map(e => ({...e, ts: e.ts - 15 * 60e3}));
  await openLog(page, quiet, {last_output_ts: Date.now() - 37 * 60e3});
  await page.waitForSelector("#aout-warn:not([hidden])");
  assert.match(await page.textContent("#aout-warn"), /^No output for 1\dm while the agent is working/);
  assert.ok(await page.$("#aout-warn button:has-text('Open in Basement')"), "the way to look at it");
  await page.click("#aout-warn [aria-label=Dismiss]");
  assert.equal(await page.isVisible("#aout-warn"), false);
  await page.evaluate(() => outWarn());
  assert.equal(await page.isVisible("#aout-warn"), false, "dismissed: stays away while nothing changes");
  // looping: the same two lines, nine times (digits don't count)
  await page.evaluate(() => closeOut(false));
  const loop = paneLog(); let n = 100;
  for (let r = 0; r < 9; r++) loop.push({id: `mc-s1.g0:${n++}`, role: "line", text: "⏺ Bash(curl localhost:8080)", ts: Date.now() - (9 - r) * 40e3, kind: "pane"},
    {id: `mc-s1.g0:${n++}`, role: "line", text: `  ⎿  connection refused after ${r + 1}.0s`, ts: Date.now() - (9 - r) * 40e3 + 1000, kind: "pane"});
  await openLog(page, loop, {last_output_ts: Date.now()});
  await page.waitForSelector("#aout-warn:not([hidden])");
  assert.match(await page.textContent("#aout-warn"), /The same 2 lines came back 9 times in 5m\. The agent may be looping\./);
  await page.$eval("#aout-log", e => { e.scrollTop = 0 });
  await page.click("#aout-warn button:has-text('Show the repeat')");
  assert.ok(await page.$eval("#aout-list > [data-id='mc-s1.g0:100']", e => { const r = e.getBoundingClientRect(), l = document.getElementById("aout-log").getBoundingClientRect(); return r.top >= l.top - 1 && r.top < l.bottom }), "it scrolls to where the repeat starts");
  // working, and not a word since it started 20 min ago
  await page.evaluate(() => closeOut(false));
  await page.evaluate(s => mc.update({...s, pucks: s.pucks.map(p => ({...p, agent: {...p.agent, since: Date.now() - 20 * 60e3}}))}), SNAP);
  await page.evaluate(() => openOut("plan-b"));
  await page.evaluate(() => mc.transcript({name: "plan-b", before: null, more: null, source: "pane", entries: []}));
  await page.waitForSelector("#aout-warn:not([hidden])");
  assert.match(await page.textContent("#aout-warn"), /No output in the 20m since it started/);
  // restarted a minute ago after an older session's output: not stuck yet
  await page.evaluate(() => closeOut(false));
  await page.evaluate(s => mc.update({...s, pucks: s.pucks.map(p => ({...p, agent: {...p.agent, since: Date.now() - 60e3}}))}), SNAP);
  await openLog(page, quiet);
  assert.equal(await page.isVisible("#aout-warn"), false, "silence counts from this run's start");
  // an agent that isn't working is never stuck
  await page.evaluate(() => closeOut(false));
  await page.evaluate(s => mc.update({...s, pucks: s.pucks.map(p => ({...p, agent: {...p.agent, state: "idle"}}))}), SNAP);
  await openLog(page, quiet);
  assert.equal(await page.isVisible("#aout-warn"), false);
});

test("log view: after L, E still finds the next error; Show the repeat opens a folded turn; ⌘F stays out of the share sheet", async page => {
  await page.evaluate(lk => localStorage.setItem("gl_last_looked", JSON.stringify({"plan-b": lk})), Date.now() - 10 * 60e3);
  const loop = paneLog(); let n = 300;
  for (let r = 0; r < 9; r++) loop.push({id: `mc-s1.g0:${n++}`, role: "line", text: "⏺ Bash(curl localhost:8080)", ts: Date.now() - (9 - r) * 40e3, kind: "pane"},
    {id: `mc-s1.g0:${n++}`, role: "line", text: "  ⎿  connection refused", ts: Date.now() - (9 - r) * 40e3 + 1000, kind: "pane"});
  await openLog(page, loop, {last_output_ts: Date.now()});
  assert.ok(await page.$("#aout-looked"), "a divider to jump to");
  await page.focus("#aout-log"); await page.keyboard.press("l");
  await page.keyboard.press("e");
  assert.match(await page.textContent("#aout-list > .aoat"), /FAILED/, "the divider isn't a row to count from");
  await page.click("#aout-foldall");
  await page.click("#aout-warn button:has-text('Show the repeat')");
  assert.equal(await page.$eval("#aout-list > [data-id='mc-s1.g0:300']", e => e.hidden), false, "its turn unfolds");
  await page.click("#aout-share-btn");
  await page.keyboard.press(process.platform === "darwin" ? "Meta+f" : "Control+f");
  assert.notEqual(await page.evaluate(() => document.activeElement.id), "aout-q", "the search behind the sheet stays put");
  assert.match((await posts(page, "logshare")).pop().text, /^\S+ {2}⏺ Bash/m);
});

test("log view: a transcript's shared text labels the agent's replies", async page => {
  await page.evaluate(() => openOut("plan-b"));
  await page.evaluate(r => mc.transcript(r), {name: "plan-b", before: null, more: null, entries: [E(1, "user", "go"), E(2, "assistant", "done it")], recent: []});
  await page.click("#aout-share-btn");
  const t = (await posts(page, "logshare")).pop().text;
  assert.match(t, /Prompt: go/); assert.match(t, /Claude: done it/);
});

test("log view: parametrized tests aren't a loop; Previous jumps skip folded rows; a session's sections survive another one's lines in between", async page => {
  const tests = paneLog(); let n = 200;
  for (let r = 0; r < 12; r++) tests.push({id: `mc-s1.g0:${n++}`, role: "line", text: `  test_retry[${r}] PASSED`, ts: Date.now() - 1000, kind: "pane"});
  await openLog(page, tests, {last_output_ts: Date.now()});
  assert.equal(await page.isVisible("#aout-warn"), false, "test_x[0], test_x[1]… are different lines");
  // ⇧E from the bottom: the visible FAILED lines, never a hidden row, and nothing else unfolds on the way
  await page.click("#aout-list > .sec >> nth=0 >> .aofold");  // open the long call...
  await page.click("#aout-list > .sec >> nth=0 >> .aofold");  // ...and fold it again by hand
  const folded = await page.evaluate(() => [...ui.out.folds]);
  await page.focus("#aout-log"); await page.keyboard.press("End"); await page.$eval("#aout-log", e => { e.scrollTop = e.scrollHeight; e.dispatchEvent(new Event("scroll")) });
  await page.keyboard.press("Shift+E");
  assert.match(await page.textContent("#aout-list > .aoat"), /1 failed/);
  assert.equal(await page.$eval("#aout-list > .aoat", e => e.hidden), false);
  await page.keyboard.press("Shift+E");
  assert.match(await page.textContent("#aout-list > .aoat"), /FAILED/);
  assert.deepEqual(await page.evaluate(() => [...ui.out.folds]), folded, "no fold opened that it didn't land in");
  // two sessions writing at once
  await page.evaluate(() => closeOut(false));
  const A = (k, t) => ({id: `mc-a.g0:${k}`, role: "line", text: t, ts: Date.now(), kind: "pane"}), B = (k, t) => ({id: `mc-b.g0:${k}`, role: "line", text: t, ts: Date.now(), kind: "pane"});
  await openLog(page, [A(0, "> go"), A(1, "⏺ Bash(make test)"), B(0, "⏺ Read(x)"), A(2, "  ⎿  ok 1"), B(1, "  ⎿  Read 3 lines"), A(3, "  ⎿  ok 2")]);
  assert.match(await page.textContent("#aout-list > [data-id='mc-a.g0:1']"), /2 lines/, "session A's call keeps its lines");
  assert.match(await page.textContent("#aout-list > [data-id='mc-a.g0:0']"), /1 tool call/);
});

const EXTRAS = {name: "plan-b", usage: {in_tokens: 1820400, out_tokens: 41200, cache_read: 1700000, sessions: 2, cost_cents: 142.3, models: ["claude-opus-5-5"], estimated: true},
  files: {mode: "branch", base: "main", files: [["scripts/queue.py", "3", "1"], ["tests/{old_test.py => new_test.py}", "2", "0"], ["logo.png", "-", "-"]], status: ["M", "R", "A"], cut: false,
    patch: "diff --git a/scripts/queue.py b/scripts/queue.py\nindex 1..2\n--- a/scripts/queue.py\n+++ b/scripts/queue.py\n@@ -1,3 +1,5 @@\n keep\n-old\n+new\n+newer\n+newest\ndiff --git a/tests/new_test.py b/tests/new_test.py\nnew file\n@@ -0,0 +1,2 @@\n+a\n+b\n"}};

test("footer: a new scan time keeps the focus on Refresh and Stats; an Enter that ends an IME word doesn't send the answer or the goal", async page => {
  for (const id of ["rescan-btn", "stats-btn"]) {
    await page.focus("#" + id);
    await page.evaluate(s => mc.update(s), {...SNAP, ts: Date.now() / 1000, scanned: Date.now() / 1000 - (id === "stats-btn" ? 300 : 120)});
    assert.equal(await page.evaluate(() => document.activeElement.id), id);
  }
  const ime = sel => page.$eval(sel, e => { e.focus(); const k = new KeyboardEvent("keydown", {key: "Enter", bubbles: true, cancelable: true}); Object.defineProperty(k, "keyCode", {get: () => 229}); e.dispatchEvent(k) });
  await page.evaluate(() => openAnswer("plan-a"));
  await page.fill("#areply", "にほ");
  await page.evaluate(() => { window.__posts.length = 0 }); await ime("#areply");
  assert.equal(await page.inputValue("#areply"), "にほ");
  await page.evaluate(() => goalSheet("plan-b"));
  await page.fill("#kgoal", "にほ"); await ime("#kgoal");
  assert.equal(await page.inputValue("#kgoal"), "にほ", "the sheet stays open");
  assert.deepEqual((await page.evaluate(() => window.__posts)).filter(m => ["goal", "answer", "send", "reply"].includes(m.cmd)), []);
});

test("log view: removed lines that start with \"-- \" stay in Files, a non-ASCII name finds its diff, and marks sit on the match after a letter that grows in lower case", async page => {
  const dq = '"';
  await openLog(page, [...paneLog(), {id: "mc-s1.g0:900", role: "line", text: "İstanbul İzmir build broken here", ts: Date.now(), kind: "pane"}]);
  await page.evaluate(r => mc.logextras(r), {...EXTRAS, files: {...EXTRAS.files, files: [["a.sql", "1", "2"], [dq + "caf\\303\\251.txt" + dq, "1", "0"]], status: ["M", "M"],
    patch: `diff --git a/a.sql b/a.sql\nindex 1..2\n--- a/a.sql\n+++ b/a.sql\n@@ -1,3 +1,2 @@\n select 1;\n--- drop old rows\n-delete from t;\n+++ x\ndiff --git ${dq}a/caf\\303\\251.txt${dq} ${dq}b/caf\\303\\251.txt${dq}\nindex 1..2\n@@ -1 +1,2 @@\n hello\n+more\n`}});
  await page.click("#aout-files-btn");
  const lines = () => page.$$eval("#aout-files .aodiff .dl", ds => ds.map(d => d.textContent));
  assert.deepEqual(await lines(), [" select 1;", "--- drop old rows", "-delete from t;", "+++ x"]);
  await page.click("#aout-files .aofrow:nth-of-type(2)");
  assert.deepEqual(await lines(), [" hello", "+more"]);
  await page.click("#aout-files-btn");
  await page.fill("#aout-q", "broken"); await page.waitForFunction(() => document.querySelector("#aout-list mark"));
  assert.deepEqual(await page.$$eval("#aout-list mark", ms => ms.map(m => m.textContent)), ["broken"]);
});

test("log view: the private-details check that answers after the wait gave up still counts", async page => {
  await openLog(page);
  await page.click("#aout-share-btn");
  const req = (await posts(page, "logshare")).pop().req;
  await page.evaluate(() => { ui.out.share.status = "error"; ui.out.share.error = "no answer from the host" });  // what the timer does
  await page.evaluate(req => mc.logshared({name: "plan-b", req, text: "clean text", removed: 0, by: {}}), req);
  assert.notEqual(await page.evaluate(() => ui.out.share.status), "error");
});

test("full send: a timeline that starts on another day says which, and time in full send counts from its start, not the first move", async page => {
  const now = Math.floor(Date.now() / 1000), s = fsSnap(), p = s.pucks.at(-1);
  await page.clock.setFixedTime(now * 1000);
  s.ts = s.scanned = now;
  p.full_send_since = now - 3600;
  p.activity = [{kind: "stage", ts: now - 600, summary: "(new) → building"}, {kind: "agent_done", ts: now - 35 * 3600, secs: 600, summary: "first draft"}];  // its first tick is 29 h back or more: another day, also after a 25 h one
  const day = await page.evaluate(n => {
    const t35 = n - 35 * 3600, t29 = n - 29 * 3600, t20d = n - 20 * 86400, tFwd = n + 10 * 86400;
    const fmt = (t, opt) => `${new Date(t * 1000).toLocaleDateString([], opt)} ${fsClock(t)}`;
    const wk = t => new Date(t * 1000).toLocaleDateString([], {weekday: "short"});
    return {
      got35: fsDayClock(t35, n), exp35: fmt(t35, {weekday: "short"}), wk35: wk(t35), wk29: wk(t29),
      got20d: fsDayClock(t20d, n), exp20d: fmt(t20d, {month: "short", day: "numeric"}),
      gotToday: fsDayClock(n, n), expToday: fsClock(n),
      gotFwd: fsDayClock(tFwd, n), expFwd: fmt(tFwd, {month: "short", day: "numeric"}),
    };
  }, now);
  assert.equal(day.got35, day.exp35, "within a week: short weekday + clock");
  assert.equal(day.got20d, day.exp20d, "older than a week: short month/day + clock");
  assert.equal(day.gotToday, day.expToday, "today: the time alone");
  assert.equal(day.gotFwd, day.expFwd, "future date uses month/day, not weekday");
  // 7 local calendar days across a spring-forward DST jump (143.5h < 6*24h) must use month/day, not today's weekday
  const ny = await page.context().browser().newContext({timezoneId: "America/New_York"});
  try {
    const np = await ny.newPage();
    await np.goto(PAGE);
    const dst = await np.evaluate(() => {
      const old = new Date(2026, 2, 4, 23, 45).getTime() / 1000, cur = new Date(2026, 2, 11, 0, 15).getTime() / 1000;
      return [fsDayClock(old, cur), `${new Date(old * 1000).toLocaleDateString([], {month: "short", day: "numeric"})} ${fsClock(old)}`];
    });
    assert.equal(dst[0], dst[1], "7 calendar days across spring-forward DST uses month/day");
  } finally {
    await ny.close();
  }
  await page.evaluate(s => mc.update(s), s);
  await page.click("#fsbox");
  await page.click(".fsrow[data-fs='plan-c']");
  await page.waitForSelector(".fswh");
  assert.match(await page.textContent(".fswh"), /1h in full send/);
  await page.click("#fsw-all");
  assert.equal(await page.getAttribute("#fsw-all", "aria-pressed"), "true");
  assert.equal(await page.textContent("#fs-wrange"), `${day.exp35} to now`, "the range heading names the start day");
  const ticks = await page.locator(".fsl.ax .fsax").allTextContents();
  assert.ok(ticks.length > 0 && [day.wk35, day.wk29].some(w => ticks[0].startsWith(w + " ")), `axis ticks name the prior day: ${JSON.stringify(ticks)}`);
});

test("full send: every time on another day names it: the range's end, its handles, the strip, the fleet and a merge", async page => {
  const noon = new Date(2026, 11, 23, 12).getTime() / 1000, s = fsSnap(), p = s.pucks.at(-1);
  await page.clock.setFixedTime(noon * 1000);
  s.ts = s.scanned = noon;
  p.full_send_since = noon - 35 * 3600;
  p.activity = [{kind: "stage", ts: noon - 600, summary: "(new) → building"}, {kind: "agent_done", ts: noon - 35 * 3600, secs: 600, summary: "first draft"}];
  s.pucks.push({...puck("plan-d", "Delta", "done"), state: "done", full_send: true, full_send_since: noon - 40 * 3600, activity: [{kind: "merge", ts: noon - 30 * 3600, summary: "Merged #99"}]});
  const day = t => page.evaluate(t => `${new Date(t * 1000).toLocaleDateString([], {weekday: "short"})} ${fsClock(t)}`, t);
  await page.evaluate(s => mc.update(s), s);
  await page.click("#fsbox");
  assert.equal(await page.textContent(".fsfl[data-fs='plan-d'] .fsfnow"), `Merged ${await day(noon - 30 * 3600)}`);
  await page.click("#fsfw-24h");
  const from = await day(noon - 86400);
  assert.equal(await page.textContent(".fslanes h4"), `${from} to now`);
  assert.equal(await page.getAttribute(".fsfleet", "aria-label"), `Every workspace from ${from} to now`);
  await page.click(".fsrow[data-fs='plan-c']");
  await page.click("#fsw-all");
  await page.focus("#fs-brush-r");
  for (let i = 0; i < 4; i++) await page.keyboard.press("Shift+ArrowLeft");  // the end moves back to yesterday
  const [w0, w1, r0] = await page.$eval("#fs-brush", e => [e.dataset.w0, e.dataset.w1, e.dataset.r0].map(Number));
  assert.ok(w1 < noon - 12 * 3600 && w1 > w0, `the window doesn't end on another day: ${noon - w1} s ago`);
  const [start, end] = [await day(w0), await day(w1)];
  assert.equal(await page.textContent("#fs-wrange"), `${start} to ${end}`);
  assert.equal(await page.getAttribute("#fs-brush", "aria-valuetext"), `${start} to ${end}`);
  assert.equal(await page.getAttribute("#fs-brush-l", "aria-valuetext"), start);
  assert.equal(await page.getAttribute("#fs-brush-r", "aria-valuetext"), end);
  assert.equal(await page.textContent(".fsstripc span"), await day(r0));
});

test("full send: the axis's day names never run into each other, however long or old the range, and a long one keeps two or more", async page => {
  const now = 1798000000;  // whole-day steps left 8 days back from here one label at 480
  await page.clock.setFixedTime(now * 1000 + 250);
  const check = async (what, least, pg = page) => {
    for (const theme of ["", "phosphor"]) for (const width of [480, 500, 761, 800, 1300]) {  // phosphor's font is the widest
      await pg.setViewportSize({width, height: 900});
      await pg.evaluate(t => { document.documentElement.dataset.theme = t }, theme);
      const at = await pg.$$eval(".fsl.ax .fsax", els => els.filter(e => e.getClientRects().length).map(e => { const r = e.getBoundingClientRect(), row = e.closest(".fslt").getBoundingClientRect(); return [e.textContent, r.left, r.right, r.top >= row.top && r.bottom <= row.bottom] }));
      assert.ok(at.every(a => a[3]), `${what} at ${width} ${theme}: a label sticks out of its row`);
      assert.ok(at.length >= least, `${what} at ${width} ${theme}: ${JSON.stringify(at)}`);
      for (let i = 1; i < at.length; i++) assert.ok(at[i][1] > at[i - 1][2], `${what} at ${width} ${theme}: "${at[i - 1][0]}" runs into "${at[i][0]}"`);
    }
  };
  for (const days of [5, 6.5, 8, 10, 20, 90]) {
    const s = fsSnap(), p = s.pucks.at(-1);
    s.ts = s.scanned = now;
    p.sig = "axis" + days;
    p.full_send_since = now - days * 86400;
    p.activity = [{kind: "stage", ts: now - 600, summary: "(new) → building"}, {kind: "agent_done", ts: now - days * 86400, secs: 600, summary: "first draft"}];
    await page.evaluate(s => mc.update(s), s);
    if (days === 5) { await page.click("#fsbox"); await page.click(".fsrow[data-fs='plan-c']") }
    await page.click("#fsw-all");
    await check(`${days} days`, 2);
  }
  for (const [secs, what] of [[5.9 * 86400, "5.9 days"], [36 * 3600, "36 hours"]]) {  // weekdays
    await page.evaluate(w0 => { ui.fsRanges["plan-c"] = {w0, w1: w0, atNow: true}; renderMain() }, now - secs);
    await check(`${what} to now`, 1);
  }
  await page.evaluate(w0 => { ui.fsRanges["plan-c"] = {w0, w1: w0 + 360, atNow: false}; renderMain() }, now - 2 * 86400);
  await check("six minutes, two days ago", 1);
  for (const days of [3, 4.5, 5, 5.9]) {  // a window dragged to 20 days ago: its labels are all dates
    await page.evaluate(([w0, w1]) => { ui.fsRanges["plan-c"] = {w0, w1, atNow: false}; renderMain() }, [now - 20 * 86400, now - (20 - days) * 86400]);
    await check(`${days} days, 20 days ago`, days > 4 ? 2 : 1);
  }
  await page.setViewportSize({width: 480, height: 900});
  const few = await page.evaluate(now => {  // whatever the hour a range starts at, a long one keeps two labels at 480
    const out = [];
    for (const days of [5, 6.1, 6.5, 8.1, 9.1, 12.2, 20]) for (let hr = 0; hr < 72; hr += 5) {
      const w0 = now - 80 * 86400 + hr * 3600;
      ui.fsRanges["plan-c"] = {w0, w1: w0 + days * 86400, atNow: false}; renderMain();
      const n = [...document.querySelectorAll(".fsl.ax .fsax")].filter(e => e.getClientRects().length).length;
      if (n < 2) out.push([days, hr, n]);
    }
    return out;
  }, now);
  assert.deepEqual(few, []);
  await page.evaluate(([w0, w1]) => { ui.fsRanges["plan-c"] = {w0, w1, atNow: false}; renderMain() }, [now - 20 * 86400 - 99, now - 20 * 86400 - 99 + 305]);
  assert.ok(await page.locator(".fsl.ax .fsax").count() > 0, "a window just over five minutes, from just past a five-minute mark, keeps a label");
  // a parked workspace's rail takes 60 more pixels, and a label is still no wider than its time
  const parked = fsSnap();
  parked.ts = parked.scanned = now;
  Object.assign(parked.pucks.at(-1), {sig: "parked", full_send_since: now - 20 * 86400, activity: [{kind: "stage", ts: now - 600, summary: "(new) → building"}, {kind: "agent_done", ts: now - 20 * 86400, secs: 600, summary: "first draft"}]});
  parked.pucks.push({...puck("plan-p", "Later", "working"), hidden: true});
  await page.evaluate(s => { delete ui.fsRanges["plan-c"]; mc.update(s) }, parked);
  await page.click("#fsw-all");
  assert.ok(await page.evaluate(() => document.body.classList.contains("haspark")));
  await check("20 days beside the parked rail", 2);
  await page.evaluate(w0 => { ui.fsRanges["plan-c"] = {w0, w1: w0 + 360, atNow: false}; renderMain() }, now - 2 * 86400);
  await check("six minutes beside the parked rail", 1);
  // a language whose dates are wider than its times
  const br = await page.context().browser().newContext({timezoneId: "America/Sao_Paulo", locale: "pt-BR"});
  try {
    const bp = await br.newPage(), at = Date.parse("2026-10-15T12:00:00Z") / 1000;
    await bp.clock.setFixedTime(at * 1000);
    await bp.goto(PAGE);
    parked.ts = parked.scanned = at;
    Object.assign(parked.pucks.find(p => p.name === "plan-c"), {full_send_since: at - 20 * 86400, activity: [{kind: "stage", ts: at - 600, summary: "(new) → building"}, {kind: "agent_done", ts: at - 20 * 86400, secs: 600, summary: "first draft"}]});
    await bp.evaluate(s => mc.update(s), parked);
    await bp.click("#fsbox");
    await bp.click(".fsrow[data-fs='plan-c']");
    await bp.click("#fsw-all");
    await check("20 days in Portuguese", 2, bp);
    await bp.evaluate(w1 => { ui.fsRanges["plan-c"] = {w0: w1 - 1800, w1, atNow: false}; renderMain() }, at - 15 * 86400);
    await check("30 minutes in Portuguese", 1, bp);
  } finally {
    await br.close();
  }
  const noon = new Date(2026, 11, 23, 12).getTime() / 1000, today = fsSnap();
  await page.clock.setFixedTime(noon * 1000);
  today.ts = today.scanned = noon;
  Object.assign(today.pucks.at(-1), {sig: "noon", full_send_since: noon - 7200, activity: [{kind: "stage", ts: noon - 7200, summary: "(new) → building"}]});
  await page.evaluate(s => { delete ui.fsRanges["plan-c"]; mc.update(s) }, today);
  await page.click("#fsw-30m");
  await check("30 minutes today", 3);
  assert.equal(await page.locator(".fsl.ax .fsax").count(), 6, "every five minutes");
  // seven calendar days back but only 143 h 50 m: clocks went forward in between, and the labels are dates
  const ny = await page.context().browser().newContext({timezoneId: "America/New_York", locale: "en-US"});
  try {
    const np = await ny.newPage(), at = Date.parse("2026-03-11T00:10:00-04:00") / 1000, s = fsSnap(), p = s.pucks.at(-1);
    await np.clock.setFixedTime(at * 1000);
    await np.goto(PAGE);
    s.ts = s.scanned = at;
    p.full_send_since = at - 10 * 86400;
    p.activity = [{kind: "stage", ts: at - 600, summary: "(new) → building"}, {kind: "agent_done", ts: at - 10 * 86400, secs: 600, summary: "first draft"}];
    await np.evaluate(s => mc.update(s), s);
    await np.click("#fsbox");
    await np.click(".fsrow[data-fs='plan-c']");
    await np.evaluate(w0 => { ui.fsRanges["plan-c"] = {w0, w1: w0 + 1800, atNow: false}; renderMain() }, at - 517800);
    assert.match(await np.textContent("#fs-wrange"), /^Mar 4 /);
    await check("30 minutes, across spring forward", 1, np);
    assert.equal(await np.locator(".fsl.ax .fsax").count(), 2, "five labels at most: every fifteen minutes");
  } finally {
    await ny.close();
  }
});

test("counts change unit after rounding, up to billions", async page => {
  assert.deepEqual(
    await page.evaluate(() => [999, 4200, 9960, 999600, 1.86e6, 9996000, 45e6, 999960000, 2.5e9].map(fmtTokens)),
    ["999", "4.2k", "10k", "1.00M", "1.86M", "10.0M", "45.0M", "1.00B", "2.50B"],
  );
  assert.deepEqual(await page.evaluate(() => [59.4, 59.7, 3569, 3570, 3600, 170999, 171000, 172800].map(fmtSecs)), ["59s", "1m", "59m", "1h", "1h", "47h", "2d", "2d"]);
});

test("All output labels unavailable and partial totals", async page => {
  await page.click(".acard[data-name=plan-b] button.aline");
  const usage = {missing: 1, breakdown: [{harness: "agy", in_tokens: null}]};
  await page.evaluate(r => mc.logextras(r), {...EXTRAS, usage});
  const strip = page.locator("#aout-strip .aos-cost");
  assert.equal(await strip.textContent(), "Tokens unavailable");
  await page.evaluate(r => mc.logextras(r), {...EXTRAS, usage: {...usage, sessions: 1, in_tokens: 50, cost_cents: 10}});
  await strip.hover();
  assert.equal(await strip.textContent(), "50 tokens (partial)");
  assert.match(await strip.getAttribute("title"), /agy · tokens unavailable/);
  const breakdown = [...usage.breakdown, {harness: "claude", in_tokens: 30, out_tokens: 10},
    {harness: "claude-sub", in_tokens: 5, out_tokens: 5}];
  await page.evaluate(r => mc.logextras(r), {...EXTRAS, usage: {...usage, breakdown, sessions: 1, in_tokens: 35, out_tokens: 15}});
  assert.match(await strip.getAttribute("title"), /1 of 2 sessions with readings/);
});

test("log view: the sessions' cost and tokens in the strip; Files shows what the branch changes, with each file's diff", async page => {
  await openLog(page);
  assert.ok((await posts(page, "logextras")).some(m => m.name === "plan-b"), "it asks for the extras on open");
  assert.equal(await page.$("#aout-strip .aos-cost"), null, "nothing until they come");
  await page.evaluate(r => mc.logextras(r), EXTRAS);
  assert.equal(await page.textContent("#aout-strip .aos-cost"), "≈$1.42 · 1.86M tokens");
  assert.match(await page.getAttribute("#aout-strip .aos-cost", "title"), /2 sessions · claude-opus-5-5\nEstimated from list prices/);
  await page.evaluate(r => mc.logextras({...r, usage: {...r.usage, cost_cents: null, estimated: false}}), EXTRAS);
  assert.equal(await page.textContent("#aout-strip .aos-cost"), "1.86M tokens", "no cost reported: tokens only, never a made-up one");
  assert.equal(await page.textContent("#aout-files-n"), "3");
  await page.click("#aout-files-btn");
  assert.equal(await page.getAttribute("#aout-files-btn", "aria-pressed"), "true");
  assert.deepEqual(await page.$$eval("#aout-files .aofrow", rs => rs.map(r => r.textContent)), ["Mscripts/queue.py+3 −1", "Rtests/{old_test.py => new_test.py}+2 ", "Alogo.pngbinary"]);
  assert.deepEqual(await page.$$eval("#aout-files .aodiff > *", ds => ds.map(d => d.className + ":" + d.textContent)),
    ["dfn:scripts/queue.py", "dh:@@ -1,3 +1,5 @@", "dl: keep", "dl r:-old", "dl a:+new", "dl a:+newer", "dl a:+newest"]);
  await page.click("#aout-files .aofrow:has-text('new_test.py')");
  assert.deepEqual(await page.$$eval("#aout-files .aodiff .dl", ds => ds.map(d => d.textContent)), ["+a", "+b"]);
  await page.evaluate(r => mc.logextras({...r, files: {...r.files, patch: r.files.patch.replace("+b", "+c")}}), EXTRAS);
  assert.deepEqual(await page.$$eval("#aout-files .aodiff .dl", ds => ds.map(d => d.textContent)), ["+a", "+c"], "a same-length edit shows");
  assert.match(await page.textContent("#aout-files .aoff"), /since this branch left main/);
  await page.evaluate(r => mc.logextras({...r, files: {error: "not a git checkout"}}), EXTRAS);
  assert.match(await page.textContent("#aout-files"), /Couldn't load the files/);
  const before = (await posts(page, "logextras")).length;
  await page.click("#aout-files button:has-text('Retry')");
  assert.equal((await posts(page, "logextras")).length, before + 1, "Retry asks again");
  assert.ok(await page.evaluate(() => document.getElementById("aout").contains(document.activeElement) && document.activeElement !== document.body), "the keyboard stays in the view");
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#aout"), null, "and Esc still closes it");
  await openLog(page); await page.evaluate(r => mc.logextras(r), EXTRAS); await page.click("#aout-files-btn");
  await page.evaluate(() => mc.logextras({name: "plan-b", error: "the host didn't answer (exit 255)"}));  // the whole request failed
  assert.match(await page.textContent("#aout-files"), /Couldn't load the files.*the host didn't answer/);
  assert.equal(await page.$("#aout-strip .aos-cost"), null, "and no cost from a failed answer");
  await page.evaluate(r => mc.logextras({...r, files: {...r.files, files: [], status: [], patch: ""}}), EXTRAS);
  assert.match(await page.textContent("#aout-files"), /No files changed yet/);
  await page.click("#aout-files [aria-label='Close files']");
  assert.equal(await page.isVisible("#aout-files"), false);
  assert.equal(await page.evaluate(() => document.activeElement.id), "aout-files-btn");
  await page.evaluate(r => mc.logextras({...r, name: "plan-a"}), EXTRAS);  // another workspace's answer is ignored
  assert.equal(await page.textContent("#aout-files-n"), "0");
});

test("log view: Share log… sends nothing until the host has taken private details out; a failed check shares nothing", async page => {
  await openLog(page);
  await page.click("#aout-share-btn");
  assert.ok(await page.isVisible("#aout-share [role=dialog]"));
  assert.equal(await page.isDisabled("#aout-share-copy"), true, "nothing to copy before the check");
  assert.equal(await page.isDisabled("#aout-share-save"), true);
  const ask = (await posts(page, "logshare")).pop();
  assert.equal(ask.name, "plan-b");
  assert.match(ask.text, /^\d\d:\d\d:\d\d {2}> Fix the flaky retry test$/m, "times and lines, oldest first");
  assert.equal(ask.text.split("\n").length, 46);
  await page.evaluate(req => mc.logshared({name: "plan-b", req: req - 1, text: "stale", removed: 0}), ask.req);
  assert.equal(await page.isDisabled("#aout-share-copy"), true, "an answer to another ask is dropped");
  await page.evaluate(req => mc.logshared({name: "plan-b", req, text: "12:00:00  ls [path]", removed: 4}), ask.req);
  assert.match(await page.textContent("#aout-share"), /Private details are taken out: 4 removed/);
  assert.equal(await page.textContent("#aout-share .aopv"), "12:00:00  ls [path]", "the preview is the whole export");
  await page.click("#aout-share-copy");
  assert.deepEqual((await posts(page, "copyText")).pop(), {cmd: "copyText", text: "12:00:00  ls [path]"}, "Copy sends the redacted text only");
  assert.match(await page.textContent("#aout-share-copy"), /Copied/);
  await page.click("#aout-share-save");
  assert.deepEqual((await posts(page, "saveText")).pop(), {cmd: "saveText", text: "12:00:00  ls [path]", filename: `agent-log-${new Date().toISOString().slice(0, 10)}.txt`}, "named by the date, never the workspace");
  await page.evaluate(() => mc.saved({ok: false, error: "disk full"}));
  assert.match(await page.textContent("#aout-share"), /Couldn't save it: disk full/);
  await page.evaluate(() => mc.saved({ok: true}));
  assert.match(await page.textContent("#aout-share"), /Saved/);
  // another range asks again; an error is a dead end, not a leak
  await page.click("#aout-r-looked").catch(() => {});  // no last look in this boot: the option may be absent
  await page.evaluate(() => { ui.out.share.range = "all"; outShareAsk(); outShareRender() });
  await page.evaluate(() => mc.logshared({name: "plan-b", req: ui.out.share.req, error: "leak.re: bad pattern"}));
  assert.match(await page.textContent("#aout-share"), /Couldn't check it for private details/);
  assert.match(await page.textContent("#aout-share"), /So nothing is shared: leak\.re: bad pattern/);
  assert.equal(await page.isDisabled("#aout-share-copy"), true);
  assert.equal(await page.isDisabled("#aout-share-save"), true);
  await page.click("#aout-share-retry");
  assert.equal(await page.isDisabled("#aout-share-copy"), true, "retrying: still nothing to share");
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#aout-share"), null, "Esc closes the sheet first");
  assert.ok(await page.isVisible("#aout"));
  assert.equal(await page.evaluate(() => document.activeElement.id), "aout-share-btn");
  // nothing in the range: nothing to copy (Copy would empty the clipboard)
  await page.click("#aout-share-btn");
  await page.evaluate(() => mc.logshared({name: "plan-b", req: ui.out.share.req, text: "", removed: 0}));
  assert.equal(await page.isDisabled("#aout-share-copy"), true); assert.equal(await page.isDisabled("#aout-share-save"), true);
  await page.keyboard.press("Escape");
  // a filtered view offers what it shows
  await page.click("#aout-filter [data-f=err]");
  await page.click("#aout-share-btn");
  assert.match(await page.textContent("#aout-share fieldset"), /What the filter shows: Errors2 lines/);
  await page.click("#aout-r-view");
  const asked = (await posts(page, "logshare")).length;
  await page.evaluate(() => mc.logshared({name: "plan-b", req: ui.out.share.req, text: "the whole log", removed: 0}));  // the answer for the range it had asked about
  assert.equal((await posts(page, "logshare")).length, asked + 1, "a range changed mid-check is asked again, not shown stale");
  assert.equal(await page.isDisabled("#aout-share-copy"), true);
  const v = (await posts(page, "logshare")).pop();
  assert.equal(v.text.split("\n").length, 2, "only the two errors");
});

test("Hover card: a hex answers at its outline, the next card swaps in fast, a refresh leaves it be, and the way to it is kept", async page => {
  const pucks = ["freeform", "ci_green", "review", "threads", "merge", "milestone", "ready", "verify", "mr_open"].map((step, i) => ({...puck("hx-" + i, "Goal " + i, "idle"), step}));  // each its own step: no stacks
  await page.setViewportSize({width: 1300, height: 900});
  await page.evaluate(s => { window.mc.update(s); ui.agentsFolded = true; render() }, {...SNAP, pucks});
  const geo = () => page.$$eval("#main .cell", cs => cs.map(c => { const r = c.querySelector(".hx").getBoundingClientRect(); return {n: c.dataset.name, x: r.left + r.width / 2, y: r.top + r.height / 2, R: r.width / 2} }));
  const cells = await geo();
  assert.ok(cells.length >= 7, "the hive draws the hexes");
  const owner = (x, y) => page.evaluate(([x, y]) => { const e = document.elementFromPoint(x, y), c = e && e.closest(".cell"); return c ? c.dataset.name : null }, [x, y]);
  for (const c of cells) {
    assert.equal(await owner(c.x, c.y), c.n, `${c.n}: its centre is its own`);
    assert.notEqual(await owner(c.x - c.R + 2, c.y - c.R + 2), c.n, `${c.n}: its square box's corner is not`);  // outside a pointy-top hexagon
  }
  // Drive the timing checks on one paused page clock from the start, so performance.now() stays monotonic in window.__sw
  // and a loaded runner's slow pointer steps can't trip HC.open (240 ms), HC.warm (40 ms), or HC.rest (110 ms) in real time
  await page.clock.install();
  await page.clock.pauseAt(await page.evaluate(() => Date.now()) + 1000);
  const swaps = () => page.evaluate(() => window.__sw);
  await page.evaluate(() => { window.__sw = []; new MutationObserver(() => { const c = document.getElementById("hcard"); const n = c && c.dataset.name; if (window.__sw[window.__sw.length - 1]?.n !== n) window.__sw.push({n, t: performance.now()}) }).observe(document.body, {childList: true}) });
  const [a, b] = cells, far = cells.reduce((m, c) => Math.hypot(c.x - a.x, c.y - a.y) > Math.hypot(m.x - a.x, m.y - a.y) ? c : m);
  await page.mouse.move(a.x, a.y); const t0 = await page.evaluate(() => performance.now());
  await page.clock.runFor(120);
  assert.equal(await page.$("#hcard"), null, "a hex crossed in passing doesn't open a card");
  await page.clock.runFor(200);
  await page.waitForSelector(`#hcard[data-name='${a.n}']`);
  assert.ok((await swaps())[0].t - t0 >= 200, "the first card waits for the pointer to settle");
  // warm: the next hex's card replaces it at once (a hex nowhere near the way to the card)
  const t1 = await page.evaluate(() => performance.now());
  await page.mouse.move(far.x, far.y, {steps: 4});
  await page.clock.runFor(200);
  await page.waitForSelector(`#hcard[data-name='${far.n}']`, {timeout: 1000});
  const sw = (await swaps()).filter(s => s.t > t1);
  assert.deepEqual(sw.map(s => s.n), [far.n], "one card changing, never none between");
  assert.ok(sw[0].t - t1 < 200, `the next card comes quicker than the first (${Math.round(sw[0].t - t1)}ms)`);
  assert.equal(await page.locator("#hcard").count(), 1);
  // a refresh redraws the hive under a still pointer: the card stays the same card
  await page.evaluate(() => { window.__card = document.getElementById("hcard") });
  await page.evaluate(s => window.mc.update({...s, ts: 2}), {...SNAP, pucks});
  await page.mouse.move(far.x + 1, far.y);
  await page.clock.runFor(350);
  assert.equal(await page.evaluate(() => document.getElementById("hcard") === window.__card), true, "not rebuilt, so no flicker");
  // on the way to the card, the hexes it crosses don't take it over
  await page.mouse.move(1, 1); await page.clock.runFor(500); await page.waitForSelector("#hcard", {state: "hidden"});
  await page.clock.runFor(500);  // cold again
  let route = null;
  for (const c of await geo()) {
    await page.mouse.move(c.x, c.y); await page.clock.runFor(300); await page.waitForSelector(`#hcard[data-name='${c.n}']`);
    const r = await page.$eval("#hcard", e => { const b = e.getBoundingClientRect(); return {l: b.left, r: b.right, t: b.top, b: b.bottom} });
    for (const ty of [r.t + 12, r.b - 12]) {  // a corner of its near edge: a diagonal that may cross a neighbour
      const tx = r.l > c.x ? r.l + 12 : r.r - 12, pts = Array.from({length: 24}, (_, k) => [c.x + (tx - c.x) * (k + 1) / 24, c.y + (ty - c.y) * (k + 1) / 24]);
      const by = []; for (const [x, y] of pts) { const o = await owner(x, y); if (o && o !== c.n) by.push(o) }
      if (by.length) { route = {c, pts, by}; break }
    }
    if (route) break;
    await page.mouse.move(1, 1); await page.clock.runFor(500); await page.waitForSelector("#hcard", {state: "hidden"}); await page.clock.runFor(500);
  }
  assert.ok(route, "some hex's way to its card crosses another hex");
  const t2 = await page.evaluate(() => performance.now());
  for (const [x, y] of route.pts) { await page.mouse.move(x, y); await page.clock.runFor(12) }
  await page.clock.runFor(300);
  assert.deepEqual((await swaps()).filter(s => s.t > t2).map(s => s.n), [], `crossing ${route.by[0]} on the way kept ${route.c.n}'s card`);
  assert.equal(await page.getAttribute("#hcard", "data-name"), route.c.n);
  // resting on a crossed hex, off the way, does swap
  const o = (await geo()).find(c => c.n === route.by[0]);
  await page.mouse.move(o.x, o.y, {steps: 3});
  await page.clock.runFor(200);
  if (await owner(o.x, o.y) === o.n) await page.waitForSelector(`#hcard[data-name='${o.n}']`, {timeout: 1000});
  await page.clock.resume();
});

test("detached Agents window fills the full height (no 240px cap or empty box beneath), sorts by urgency, filters inline, and keeps output lines inside cards", async page => {
  const det = await page.context().browser().newPage({viewport: {width: 960, height: 860}});
  await det.addInitScript(() => {
    window.__posts = [];
    window.webkit = {messageHandlers: {mc: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}};
  });
  const errs = []; det.on("pageerror", e => errs.push(e.message));
  try {
    await det.goto(PAGE);
    const mk = (name, state, agentState, tool = "") => ({
      ...puck(name, "Task " + name, agentState),
      state,
      steps: ["mr_open", "ci_green", "merge"],
      step_index: 1,
      step: "ci_green",
      agent: {...puck(name, "Task " + name, agentState).agent, state: agentState, tool, input: tool ? "app/dashboard.html" : "", last: state === "crashed" ? "boom" : agentState === "waiting" ? "Ship it?" : "Running"},
    });
    const pucks = [
      mk("w-1", "working", "working", "Edit"),
      mk("w-2", "working", "working", "Bash"),
      mk("c-1", "crashed", "idle"),
      mk("n-1", "needs", "waiting"),
      mk("w-3", "working", "working", "Read"),
      mk("w-4", "working", "working", "Edit"),
      mk("w-5", "working", "working", "Bash"),
      mk("w-6", "working", "working", "Read"),
    ];
    await det.evaluate(s => { window.mc.update(s); window.mc.mode({only: "agents", away: []}) }, {...SNAP, pucks});
    assert.equal(await det.evaluate(() => document.body.classList.contains("nohex")), true);
    assert.equal(await det.evaluate(() => document.getElementById("bar").style.display), "none");
    // Urgency order: needs you first, then crashed, then working
    const order = await det.$$eval(".agents.detached .acard", es => es.map(e => e.dataset.name));
    assert.deepEqual(order.slice(0, 2), ["n-1", "c-1"], "needs-you then crashed come first: " + order.join(","));
    // Full-window height: .acards fills the space between the header bar and footer (no 240px cap / gray box beneath)
    const geom = await det.evaluate(() => {
      const s = document.querySelector(".agents.detached").getBoundingClientRect();
      const c = document.querySelector(".agents.detached .acards").getBoundingClientRect();
      const f = document.getElementById("foot").getBoundingClientRect();
      const maxH = getComputedStyle(document.querySelector(".agents.detached .acards")).maxHeight;
      const overflow = [...document.querySelectorAll(".acard")].filter(card => {
        const line = card.querySelector("button.aline");
        return line && line.getBoundingClientRect().right > card.getBoundingClientRect().right + 1;
      }).length;
      return {sBottom: Math.round(s.bottom), cBottom: Math.round(c.bottom), cHeight: Math.round(c.height), fTop: Math.round(f.top), maxH, overflow};
    });
    assert.equal(geom.maxH, "none", "detached cards grid must not cap max-height");
    assert.ok(geom.cHeight > 600, `detached cards grid should fill the tall window, got ${geom.cHeight}px`);
    assert.ok(Math.abs(geom.cBottom - geom.fTop) <= 2, `no gray void beneath cards (${geom.cBottom} vs footer ${geom.fTop})`);
    assert.equal(geom.overflow, 0, "button.aline must stay inside its card");
    // Detached empty state + Clear filter button when filtered to no matches
    await det.evaluate(() => { ui.q = "zzz-no-match"; renderMain() });
    assert.equal(await det.locator(".agents.detached .acard").count(), 0);
    assert.equal(await det.isVisible(".agents.detached .aempty"), true);
    assert.equal(await det.locator(".agents.detached .crash").count(), 0, "no stale crashed chip when filter matches nothing");
    await det.click(".agents.detached .aempty button");
    assert.equal(await det.locator(".agents.detached .acard").count(), 8, "Clear filter restores all cards");
    assert.deepEqual(errs, []);
  } finally { await det.close() }
});

test("Agent View surfaces live working agents on full_send (detached) and done workspaces", async page => {
  const mk = (name, state, extra = {}) => ({
    ...SNAP.pucks[1], name, path: `/w/${name}`, goal: `Goal for ${name}`, state,
    agent: {state: "working", type: "agy", last: "Working on it", since: Date.now() - 30000},
    ...extra,
  });
  const pucks = [
    mk("fs-live", "working", {full_send: true, full_send_since: Math.floor(Date.now() / 1000) - 600}),
    mk("done-live", "done", {mr: {iid: 99, ref: "#99", title: "Merged work", state: "merged"}}),
  ];
  // Docked overview strip keeps full_send in its own tab, but surfaces the live working agent on a done workspace
  await page.evaluate(s => mc.update(s), {...SNAP, pucks});
  assert.equal(await page.locator(".agents .acard[data-name='fs-live']").count(), 0, "docked strip excludes full_send");
  assert.equal(await page.locator(".agents .acard[data-name='done-live']").count(), 1, "docked strip includes working agent on done workspace");
  // Detached Agents window has no Full send tab, so it surfaces both full_send and done live working agents
  const det = await page.context().browser().newPage({viewport: {width: 960, height: 900}});
  await det.addInitScript(() => {
    window.__posts = [];
    window.webkit = {messageHandlers: {mc: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}};
  });
  const errs = [];
  det.on("pageerror", e => errs.push(e.message));
  try {
    await det.goto(PAGE);
    await det.evaluate(s => { window.mc.update(s); window.mc.mode({only: "agents", away: []}) }, {...SNAP, pucks});
    const names = await det.$$eval(".agents.detached .acard", es => es.map(e => e.dataset.name).sort());
    assert.deepEqual(names, ["done-live", "fs-live"]);
    assert.match(await det.textContent(".agents.detached .pill.blue"), /Working 2/);
    assert.deepEqual(errs, []);
  } finally { await det.close() }
});

test("a replacement menu or command in the same second refreshes the answer sheet once", async page => {
  await page.click(".acard.wait .open.ans");
  const show = label => page.evaluate(s => mc.asked({name: "plan-a", kind: "menu", question: "Which one?",
    options: [{key: "1", label: s}, {key: "2", label: "Later"}]}), label);
  await show("Proceed");
  const snap = JSON.parse(JSON.stringify(SNAP));
  const a = snap.pucks[0].agent;
  const count = async () => (await posts(page, "ask")).length;
  for (const update of [{menu_h: "first"}, {menu_h: "second"}, {asking: {kind: "permission", cmd: "make lint"}},
    {asking: {kind: "permission", cmd: "make test"}}]) {
    const n = await count();
    Object.assign(a, update);
    await page.evaluate(s => mc.update(s), snap);
    assert.equal(await count(), n + 1);
    const label = a.asking?.cmd || a.menu_h;
    await show(label);
    await page.evaluate(s => mc.update(s), snap);
    assert.equal(await count(), n + 1);
    assert.ok((await page.innerText(".sheetbg .aopts")).includes(label));
  }
});

test("issue 236: 5s stream updates do not tear down or flicker the answer sheet or workspace page answer box", async page => {
  const snap = JSON.parse(JSON.stringify(SNAP));
  snap.pucks[0].state = "needs";
  // since sits exactly 5 min back, so the sheet's "waiting N min" (Math.round of minutes, part of its sig) can't roll over
  // mid-test: a fixed past since flipped it whenever the test straddled :30 past a minute, and the sheet rightly rebuilt.
  snap.pucks[0].agent = {type: "claude", state: "waiting", since: new Date(Date.now() - 5 * 60000).toISOString(), last: "Which approach should we take?"};
  await page.evaluate(s => window.mc.update({...s, ts: Math.floor(Date.now() / 1000)}), snap);
  await page.evaluate(() => openAnswer("plan-a"));
  await page.evaluate(() => window.mc.asked({name: "plan-a", kind: "menu", question: "Which one?", options: []}));  // the prefetch's reply, for the older question: it asks again
  await page.evaluate(() => window.mc.asked({name: "plan-a", kind: "menu", question: "Which approach should we take?",
    options: [{key: "1", label: "Option A"}, {key: "2", label: "Option B"}]}));
  await page.evaluate(() => {
    window.__bg = document.querySelector(".sheetbg");
    window.__sh = document.querySelector(".sheetbg .sheet");
    window.__opt = document.querySelector(".sheetbg .aopts button");
  });
  await page.hover(".sheetbg .aopts button");
  // Quiet 5s tick (only ts changed) and a tick where a different workspace changed must both keep the sheet & option button untouched.
  await page.evaluate(s => window.mc.update({...s, ts: Math.floor(Date.now() / 1000) + 5}), snap);
  const snapOther = JSON.parse(JSON.stringify(snap));
  snapOther.pucks[1].why = "updated elsewhere";
  await page.evaluate(s => window.mc.update({...s, ts: Math.floor(Date.now() / 1000) + 10}), snapOther);
  const sheetCheck = await page.evaluate(() => ({
    bgSame: document.querySelector(".sheetbg") === window.__bg && window.__bg.isConnected,
    shSame: document.querySelector(".sheetbg .sheet") === window.__sh && window.__sh.isConnected,
    optSame: document.querySelector(".sheetbg .aopts button") === window.__opt && window.__opt.isConnected,
    optHover: window.__opt.matches(":hover"),
  }));
  assert.equal(sheetCheck.bgSame, true, "answer sheet backdrop should not be recreated on stream updates");
  assert.equal(sheetCheck.shSame, true, "answer sheet panel should not be recreated (replays hcin open animation)");
  assert.equal(sheetCheck.optSame, true, "answer option button should stay connected on stream updates");
  assert.equal(sheetCheck.optHover, true, "answer option button should keep :hover on stream updates");

  // Even when the sheet content updates (e.g. clicking Full message / chat / new asked payload), .sheet suppresses the hcin open animation.
  await page.evaluate(() => window.mc.asked({name: "plan-a", kind: "menu", question: "Updated question?",
    options: [{key: "1", label: "Option A"}, {key: "2", label: "Option B"}], chat: true}));
  assert.equal(await page.$eval(".sheetbg .sheet", e => getComputedStyle(e).animationName), "none", "updating sheet content must suppress hcin open animation");

  // Workspace page answer box must also stay connected across 5s stream ticks (including unrelated workspace updates).
  await page.evaluate(() => { closeAnswer(); openPage("plan-a") });
  await page.evaluate(() => { window.__pageOpt = document.querySelector("#main .aopts button") });
  await page.hover("#main .aopts button");
  const snapOther2 = JSON.parse(JSON.stringify(snapOther));
  snapOther2.pucks[1].why = "changed again";
  await page.evaluate(s => window.mc.update({...s, ts: Math.floor(Date.now() / 1000) + 15}), snapOther2);
  const pageCheck = await page.evaluate(() => ({
    same: document.querySelector("#main .aopts button") === window.__pageOpt && window.__pageOpt.isConnected,
    hover: window.__pageOpt.matches(":hover"),
  }));
  assert.equal(pageCheck.same, true, "workspace page answer box should not rebuild on unrelated 5s stream updates");
  assert.equal(pageCheck.hover, true, "workspace page answer option should keep :hover across 5s stream updates");
});

test("stuck stage escalates smart button to Ask Chief with Retry and Reset in Also", async page => {
  const stuckPuck = {
    ...puck("fix-ci", "Fix broken tests", "idle"),
    state: "needs",
    step: "ci_green",
    owner: "agent",
    advice: "A prior attempt failed without moving this stage (failed on this commit) — ask Chief or inspect the last run before retrying.",
    mr: {iid: 42, ref: "!42", state: "opened", title: "Fix broken tests", pipeline: "failed", target_branch: "main", sha: "aaaa1111"},
    moves: [{kind: "ci", repo: "widgets", prompt: "Fix CI\n\nPrior attempt failed on this stage.", jobs: ["unit"]}],
    attempts: {count: 1, same_sha: 1, stuck: true, step: "ci_green", reason: "Failed on this commit", summary: "pytest still failing", last: {ts: 1700000000, agent: "claude", source: "center", kind: "ci"}},
  };
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [stuckPuck]});
  await page.evaluate(() => { const p = puckOf("fix-ci"), el = document.querySelector('.cell[data-dock="fix-ci"]'); showCard(el, p) });
  await page.waitForSelector("#hcard .mv.stuck");
  assert.equal(await page.textContent("#hcard .mv.stuck .go b"), "Ask Chief");
  assert.match(await page.textContent("#hcard .mv.stuck .go small"), /Fix CI · Failed on this commit/);
  // Clicking Ask Chief posts askChief with workspace + failure context
  await page.click("#hcard .mv.stuck .go");
  const ask = (await posts(page, "askChief")).pop();
  assert.ok(ask, "clicking Ask Chief sends askChief message");
  assert.equal(ask.name, "fix-ci");
  assert.match(ask.shown, /fix-ci.*!42.*stuck/i);
  assert.match(ask.text, /Failed on this commit/);
  // Re-open card: Also row has Retry Fix CI (passing kind) and Reset
  await page.evaluate(() => { const p = puckOf("fix-ci"), el = document.querySelector('.cell[data-dock="fix-ci"]'); showCard(el, p) });
  await page.waitForSelector("#hcard .also");
  assert.match(await page.textContent("#hcard .also"), /Retry Fix CI/);
  assert.match(await page.textContent("#hcard .also"), /Reset/);
  await page.click("#hcard .also button:has-text('Reset')");
  const rst = (await posts(page, "resetAttempts")).pop();
  assert.ok(rst, "clicking Reset sends resetAttempts");
  assert.equal(rst.name, "fix-ci");
});

test("Agents view: copy session ID and launch new terminal window connected to the session (card and All output), rejecting unsafe IDs", async page => {
  const sidCl = "0eb62452-d4f6-4e8d-a381-64ec2d0e3137";
  const sidCx = "99999999-8888-7777-6666-555555555555";
  const pucks = [
    {
      ...puck("alpha", "Fix auth", "working"),
      path: "/w/alpha",
      state: "working",
      agent: {...puck("alpha", "Fix auth", "working").agent, type: "claude", state: "working", tool: "Edit", input: "auth.py",
        session_id: sidCl, session_harness: "claude", session_bin: "/opt/bin/claude"},
    },
    {
      ...puck("beta", "Review diff", "waiting"),
      path: "/w/beta",
      state: "needs",
      agent: {...puck("beta", "Review diff", "waiting").agent, type: "codex", state: "waiting", last: "Merge it?",
        session_id: sidCx, session_harness: "codex"},
    },
    {
      ...puck("evil", "Bad sid", "working"),
      path: "/w/evil",
      state: "working",
      agent: {...puck("evil", "Bad sid", "working").agent, type: "claude", state: "working",
        session_id: "bad;rm -rf /", session_harness: "claude"},
    },
  ];
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks});
  // Alpha card: copy session ID posts full UUID and flips label to Copied
  const sidBtn = page.locator(".acard[data-name='alpha'] button.asid");
  assert.equal(await sidBtn.count(), 1);
  assert.equal(await sidBtn.getAttribute("data-sid"), sidCl);
  assert.match(await sidBtn.textContent(), /0eb62452…/);
  await sidBtn.click();
  let posts = await page.evaluate(() => window.__posts);
  assert.deepEqual(posts.filter(m => m.cmd === "copyText").pop(), {cmd: "copyText", text: sidCl});
  assert.equal(await page.locator(".acard[data-name='alpha'] button.asid").textContent(), "Copied");
  // Alpha card (working) and Beta card (waiting on you): no live session of ours to attach, so Connect waits (#432): resuming
  // its session beside the agent that still holds it would put two writers on one session. The resume payloads moved to the
  // idle Delta (claude, bin) and Epsilon (codex) below
  const connBtn = page.locator(".acard[data-name='alpha'] button.aconn");
  assert.equal(await connBtn.count(), 1);
  assert.ok(await connBtn.isDisabled(), "a working agent's Connect waits for it");
  assert.match(await connBtn.getAttribute("title"), /still working: Connect when it stops/);
  assert.ok(await page.locator(".acard[data-name='beta'] button.aconn").isDisabled(), "an agent waiting on you keeps Connect waiting");
  assert.match(await page.locator(".acard[data-name='beta'] button.aconn").getAttribute("title"), /waiting on you/);
  posts = await page.evaluate(() => window.__posts);
  assert.equal(posts.filter(m => m.cmd === "connectSession").length, 0);
  // Evil card: unsafe session_id renders no copy/connect controls
  assert.equal(await page.locator(".acard[data-name='evil'] .asess").count(), 0);
  // All output (#aout-strip) also exposes copy + connect controls: on a working agent Connect waits there too
  await page.click(".acard[data-name='alpha'] button.aline");
  await page.waitForSelector("#aout");
  assert.equal(await page.locator("#aout-strip button.asid").getAttribute("data-sid"), sidCl);
  await page.click("#aout-strip button.asid");
  assert.ok(await page.locator("#aout-strip button.aconn").isDisabled());
  posts = await page.evaluate(() => window.__posts);
  assert.equal(posts.filter(m => m.cmd === "copyText" && m.text === sidCl).length, 2);
  await page.keyboard.press("Escape");
  // Delta (idle claude, config bin): All output's Connect shows the exact command and posts connectSession with path + resume payload
  const delta = {...puck("delta", "Fix auth", "done"), path: "/w/delta", state: "quiet",
    agent: {...puck("delta", "Fix auth", "done").agent, type: "claude", state: "done", session_id: sidCl, session_harness: "claude", session_bin: "/opt/bin/claude"}};
  const epsilon = {...puck("epsilon", "Review diff", "done"), path: "/w/epsilon", state: "quiet",
    agent: {...puck("epsilon", "Review diff", "done").agent, type: "codex", state: "done", session_id: sidCx, session_harness: "codex"}};
  await page.evaluate(s => { window.mc.update(s); openOut("delta") }, {...SNAP, pucks: [...pucks, delta, epsilon]});
  assert.match(await page.locator("#aout-strip button.aconn").getAttribute("title"), new RegExp(`/opt/bin/claude --resume ${sidCl}`));
  await page.click("#aout-strip button.aconn");
  posts = await page.evaluate(() => window.__posts);
  assert.deepEqual(posts.filter(m => m.cmd === "connectSession").pop(), {
    cmd: "connectSession", path: "/w/delta", resume: {harness: "claude", sessionId: sidCl, bin: "/opt/bin/claude"},
  });
  await page.keyboard.press("Escape");
  // a session of a second login resumes under that login; a directory that can't be typed offers no Connect
  const zeta = home => ({...delta, name: "zeta", path: "/w/zeta", agent: {...delta.agent, session_home: home}});
  await page.evaluate(s => { window.mc.update(s); openPage("zeta") }, {...SNAP, pucks: [...pucks, delta, epsilon, zeta("/h/.claude-two")]});
  assert.match(await page.locator("#wp-conn-zeta").getAttribute("title"), new RegExp(`env CLAUDE_CONFIG_DIR=/h/.claude-two /opt/bin/claude --resume ${sidCl}`));
  await page.click("#wp-conn-zeta");
  posts = await page.evaluate(() => window.__posts);
  assert.deepEqual(posts.filter(m => m.cmd === "connectSession").pop(), {
    cmd: "connectSession", path: "/w/zeta", resume: {harness: "claude", sessionId: sidCl, bin: "/opt/bin/claude", home: "/h/.claude-two"},
  });
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [...pucks, delta, epsilon, zeta("/h/my dir")]});
  assert.equal(await page.locator("#wp-conn-zeta").count(), 0);
  await page.evaluate(() => closePage());
  // Epsilon (idle codex): its page's Connect posts the codex resume payload
  await page.evaluate(() => openPage("epsilon"));
  await page.click("#wp-conn-epsilon");
  posts = await page.evaluate(() => window.__posts);
  assert.deepEqual(posts.filter(m => m.cmd === "connectSession").pop(), {
    cmd: "connectSession", path: "/w/epsilon", resume: {harness: "codex", sessionId: sidCx},
  });
  await page.evaluate(() => closePage());
  // Shift-click on Copy copies the full connect command and shows "Copied cmd"
  await page.locator(".acard[data-name='alpha'] button.asid").click({modifiers: ["Shift"]});
  posts = await page.evaluate(() => window.__posts);
  assert.deepEqual(posts.filter(m => m.cmd === "copyText").pop(), {cmd: "copyText", text: `/opt/bin/claude --resume ${sidCl}`});
  assert.equal(await page.locator(".acard[data-name='alpha'] button.asid").textContent(), "Copied cmd");
  // Workspace page agentPanel shows Copy + Connect even for an idle agent with agent.type null (uses session_harness, not Claude fallback)
  const idlePuck = {
    ...puck("gamma", "Done task", "done"),
    path: "/w/gamma",
    state: "quiet",
    agent: {...puck("gamma", "Done task", "done").agent, type: null, state: "done", last: "",
      session_id: "12345678-aaaa-bbbb-cccc-1234567890ab", session_harness: "agy"},
  };
  await page.evaluate(s => { window.mc.update(s); openPage("gamma") }, {...SNAP, pucks: [...pucks, idlePuck]});
  assert.match(await page.textContent(".wp .panel h2"), /Antigravity is idle/);
  assert.equal(await page.locator("#wp-sid-gamma").getAttribute("data-sid"), "12345678-aaaa-bbbb-cccc-1234567890ab");
  assert.match(await page.locator("#wp-conn-gamma").getAttribute("aria-label"), /gamma/);
  await page.click("#wp-conn-gamma");
  posts = await page.evaluate(() => window.__posts);
  assert.deepEqual(posts.filter(m => m.cmd === "connectSession").pop(), {
    cmd: "connectSession", path: "/w/gamma", resume: {harness: "agy", sessionId: "12345678-aaaa-bbbb-cccc-1234567890ab"},
  });
  // Workspace page for a WAITING agent (answerBox) also keeps Copy + Connect controls
  await page.evaluate(() => openPage("beta"));
  assert.equal(await page.locator("#wp-sid-beta").getAttribute("data-sid"), sidCx);
  assert.equal(await page.locator("#wp-conn-beta").count(), 1);
  await page.evaluate(() => closePage());
  // All output (#aout): focus stays inside modal if session controls vanish on refresh, and error toast paints above #aout
  const spacedPuck = {
    ...puck("spaced", "Spaced path", "done"),
    path: "/w/my$folder",
    state: "quiet",
    agent: {...puck("spaced", "Spaced path", "done").agent, type: "claude", state: "done",  // idle: a working one's Connect waits (#432)
      session_id: sidCl, session_harness: "claude"},
  };
  await page.evaluate(s => { window.mc.update(s); openOut("spaced") }, {...SNAP, pucks: [spacedPuck]});
  const beforeBadConn = await page.evaluate(() => window.__posts.filter(m => m.cmd === "connectSession").length);
  await page.click("#aout-strip button.aconn");
  assert.equal(await page.evaluate(() => window.__posts.filter(m => m.cmd === "connectSession").length), beforeBadConn);
  assert.match(await page.textContent(".toast"), /unusual characters/i);
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [{...spacedPuck, path: "/w/my folder"}]});  // a space is fine
  await page.click("#aout-strip button.aconn");
  assert.equal(await page.evaluate(() => window.__posts.filter(m => m.cmd === "connectSession").pop().path), "/w/my folder");
  assert.ok(Number(await page.evaluate(() => getComputedStyle(document.querySelector(".toast")).zIndex)) > Number(await page.evaluate(() => getComputedStyle(document.getElementById("aout")).zIndex)));
  await page.focus("#aout-strip button.asid");
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [{...spacedPuck, agent: {...spacedPuck.agent, session_id: null}}]});
  assert.equal(await page.evaluate(() => document.activeElement?.id), "aout-log", "focus must fall back to #aout-log when session button disappears");
  await page.keyboard.press("Escape");
  // Scrolled .acards keeps its scrollTop across Copy click re-render
  const many = Array.from({length: 10}, (_, k) => ({
    ...puck(`m-${k}`, `Task ${k}`, "working"),
    path: `/w/m-${k}`,
    state: "working",
    agent: {...puck(`m-${k}`, `Task ${k}`, "working").agent, type: "claude", state: "working", session_id: sidCl, session_harness: "claude"},
  }));
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: many});
  // Docked: the strip never scrolls on its own; every agent shows and the page scrolls down to the hexes
  const strip = await page.evaluate(() => {
    const c = document.querySelector(".acards"), cs = getComputedStyle(c), m = document.getElementById("main");
    return {n: c.querySelectorAll(".acard").length, maxH: cs.maxHeight, oy: cs.overflowY, sh: c.scrollHeight, ch: c.clientHeight, mainScrolls: m.scrollHeight > m.clientHeight};
  });
  assert.equal(strip.n, 10, "every agent gets a card");
  assert.equal(strip.maxH, "none", "the docked strip has no height cap");
  assert.equal(strip.oy, "visible", "the docked strip is not a scroll area");
  assert.ok(strip.sh <= strip.ch + 1, `the docked strip shows all of its cards (scrollHeight ${strip.sh} > clientHeight ${strip.ch})`);
  assert.ok(strip.mainScrolls, "a tall strip pushes the hexes down and the page scrolls to them");
  const board = await page.evaluate(() => {  // sized as if the strip held at most 240px of cards: more agents push the board down, never squeeze it
    const m = document.getElementById("main"), st = document.querySelector("#main .agents"), c = st.querySelector(".acards");
    return {h: document.querySelector("#main .fieldwrap").offsetHeight, room: m.clientHeight - (st.offsetHeight - c.offsetHeight + 240) - document.querySelector("#main .whead").offsetHeight - (document.querySelector("#main .shelf")?.offsetHeight || 0), cards: c.offsetHeight};
  });
  assert.ok(board.cards > 240, `the strip should be taller than the old cap (${board.cards}px)`);
  assert.ok(board.h >= board.room - 1, `a tall strip must not shrink the hex board (${board.h}px < ${board.room}px)`);
  await page.evaluate(() => { const m = document.getElementById("main"); m.scrollTop = m.scrollHeight });
  assert.ok(await page.evaluate(() => { const hx = document.querySelector("#main .hx"), m = document.getElementById("main").getBoundingClientRect();
    if (!hx) return false; const r = hx.getBoundingClientRect(); return r.top < m.bottom && r.bottom > m.top }), "scrolling the page brings the hexes into view");
  await page.evaluate(() => document.querySelector(".acard[data-name='m-9'] button.asid").scrollIntoView({block: "nearest"}));  // in view first: the click mustn't scroll the page itself
  const beforeScroll = await page.evaluate(() => document.getElementById("main").scrollTop);
  assert.ok(beforeScroll > 0, "expected the page to be scrolled");
  await page.click(".acard[data-name='m-9'] button.asid");
  const afterScroll = await page.evaluate(() => document.getElementById("main").scrollTop);
  assert.equal(afterScroll, beforeScroll, "clicking Copy must not reset the page's scroll");
});

test("Agents view Connect (#432): an agent still open (outside Greenlight in any state) makes it wait; our own live session attaches in the Basement", async page => {
  const sid = "0eb62452-d4f6-4e8d-a381-64ec2d0e3137";
  const mk = (name, st, extra = {}, ag = {}) => ({...puck(name, name, st), path: "/w/" + name, state: st === "done" ? "quiet" : "working", ...extra,
    agent: {...puck(name, name, st).agent, type: "claude", state: st, session_id: sid, session_harness: "claude", ...ag}});
  const pucks = [
    mk("outer", "done", {outside: true}),  // idle at its prompt in another terminal: dash.py add_resume's `outside`
    mk("mine", "working", {resume: {harness: "claude", session: "mc-mine"}}),  // ours, in the Basement's tmux
    mk("second", "done", {resume: {}, agentSessions: ["mc-second"]}),  // an agent of ours there the record doesn't name
    mk("forged", "working", {resume: {session: "mc-x; rm -rf /"}}),  // not one of our sessions' names: nothing to attach
    mk("idle", "done"),
  ];
  const posts = cmd => page.evaluate(c => window.__posts.filter(m => m.cmd === c), cmd);
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks});
  // Outside and idle: its page's Connect is disabled and says why; Copy session ID stays
  await page.evaluate(() => openPage("outer"));
  assert.ok(await page.locator("#wp-conn-outer").isDisabled(), "an outside agent idle at its prompt still holds its session");
  assert.match(await page.locator("#wp-conn-outer").getAttribute("title"), /still open outside Greenlight: Connect when it quits/);
  assert.match(await page.locator("#wp-conn-outer").getAttribute("aria-label"), /outside Greenlight/);
  await page.click("#wp-sid-outer");
  assert.deepEqual((await posts("copyText")).pop(), {cmd: "copyText", text: sid});
  await page.evaluate(() => closePage());
  // Ours, working: Connect attaches to its live session in the Basement, never a second `claude --resume` beside it
  const mine = page.locator(".acard[data-name='mine'] button.aconn");
  assert.ok(!(await mine.isDisabled()));
  assert.match(await mine.getAttribute("title"), /running session in the Basement/);
  await mine.click();
  assert.deepEqual((await posts("basement")).pop(), {cmd: "basement", path: "/w/mine", resume: {session: "mc-mine"}});
  // An agent session of ours its record doesn't name attaches the same way
  await page.evaluate(() => openPage("second"));
  await page.click("#wp-conn-second");
  assert.deepEqual((await posts("basement")).pop(), {cmd: "basement", path: "/w/second", resume: {session: "mc-second"}});
  await page.evaluate(() => closePage());
  // A forged session name attaches nothing: the working agent's Connect waits
  assert.ok(await page.locator(".acard[data-name='forged'] button.aconn").isDisabled());
  assert.equal((await posts("connectSession")).length, 0, "no click above resumed a session");
  // Its page, idle, Connect focused: an outside agent opening there disables it on the next snapshot, and focus lands on Copy beside it
  await page.evaluate(() => openPage("idle"));
  await page.focus("#wp-conn-idle");
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: pucks.map(p => p.name === "idle" ? {...p, outside: true} : p)});
  assert.ok(await page.locator("#wp-conn-idle").isDisabled());
  assert.equal(await page.evaluate(() => document.activeElement?.id), "wp-sid-idle", "a Connect that now waits hands focus to its Copy");
  await page.evaluate(s => { window.mc.update(s); closePage() }, {...SNAP, pucks});
  // All output, idle: Connect resumes. An outside agent opening there disables it on the next snapshot (focus moves off it), and
  // once that agent quits Connect resumes again
  await page.evaluate(() => openOut("idle"));
  const strip = page.locator("#aout-strip button.aconn");
  assert.ok(!(await strip.isDisabled()));
  await page.focus("#aout-strip button.aconn");
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: pucks.map(p => p.name === "idle" ? {...p, outside: true} : p)});
  assert.ok(await strip.isDisabled(), "the strip redraws when only `outside` changed");
  assert.equal(await page.evaluate(() => document.activeElement?.id), "aout-log", "a disabled Connect can't keep focus");
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks});
  await strip.click();
  assert.deepEqual((await posts("connectSession")).pop(), {cmd: "connectSession", path: "/w/idle", resume: {harness: "claude", sessionId: sid}});
  // a second click (or the next snapshot, before its new terminal's session is listed) never resumes it twice
  assert.ok(await strip.isDisabled(), "Connect waits for the terminal it just opened");
  assert.match(await strip.getAttribute("title"), /Just opened in a new terminal/);
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks});
  assert.ok(await strip.isDisabled());
  assert.equal((await posts("connectSession")).length, 1);
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: pucks.map(p => p.name === "idle" ? {...p, agentSessions: ["mc-idle"]} : p)});
  assert.match(await strip.getAttribute("title"), /running session in the Basement/, "once listed, it attaches");
  await page.keyboard.press("Escape");
  // Same-named twins (one workspace on two hosts, same path): each card's Connect acts on its own puck. The local one is
  // working with no session of ours (waits); the other host's has our live session (attaches), and its click attaches that one
  const twA = {...mk("tw", "working"), _runHost: "local"}, twB = {...mk("tw", "working", {resume: {harness: "claude", session: "mc-tw"}}), _runHost: "box"};
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [twA, twB]});
  const tw = page.locator(".acard[data-name='tw'] button.aconn");
  assert.equal(await tw.count(), 2);
  const twEnabled = await tw.evaluateAll(bs => bs.map(b => !b.disabled));
  assert.equal(twEnabled.filter(Boolean).length, 1, "one twin attaches, the other waits");
  await tw.nth(twEnabled.indexOf(true)).click();
  assert.deepEqual((await posts("basement")).pop(), {cmd: "basement", path: "/w/tw", resume: {session: "mc-tw"}}, "the clicked twin's own session");
  // A harness Greenlight can't resume, its agent still working: Copy only, no Connect that could never come back
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [mk("odd", "working", {}, {session_harness: "mystery"})]});
  assert.equal(await page.locator(".acard[data-name='odd'] button.asid").count(), 1);
  assert.equal(await page.locator(".acard[data-name='odd'] button.aconn").count(), 0);
});

test("hoverCard handles scanned:0 and host clock skew via hostNow() (BUG-UI-1)", async page => {
  await page.evaluate(s => window.mc.update(s), {...SNAP, ts: Math.floor(Date.now() / 1000), scanned: 0});
  await page.evaluate(() => { const el = document.querySelector(".cell[data-dock='plan-a']"); showCard(el, ui.dk["plan-a"]) });
  assert.equal(await page.textContent("#hcard .row .hm"), "not scanned yet");
  // Clock skew: remote host is 2 hours behind local clock, and scanned === host ts → "scanned just now"
  const skewedTs = Math.floor(Date.now() / 1000) - 7200;
  await page.evaluate(s => window.mc.update(s), {...SNAP, ts: skewedTs, scanned: skewedTs});
  await page.evaluate(() => { hideCard(); const el = document.querySelector(".cell[data-dock='plan-a']"); showCard(el, ui.dk["plan-a"]) });
  assert.equal(await page.textContent("#hcard .row .hm"), "scanned just now");
  // Scanned 3h before skewed host clock → "scanned 3h ago"
  await page.evaluate(s => window.mc.update(s), {...SNAP, ts: skewedTs, scanned: skewedTs - 3 * 3600});
  await page.evaluate(() => { hideCard(); const el = document.querySelector(".cell[data-dock='plan-a']"); showCard(el, ui.dk["plan-a"]) });
  assert.equal(await page.textContent("#hcard .row .hm"), "scanned 3h ago");
});

test("outJumpMenu closes on an outside pointerdown in the same turn it opens", async page => {
  await openLog(page);
  const state = await page.evaluate(() => {
    const button = document.getElementById("aout-jumpbtn");
    button.click();
    const opened = !!document.getElementById("aout-jump");
    document.getElementById("aout-log").dispatchEvent(new PointerEvent("pointerdown", {bubbles: true}));
    return {opened, closed: !document.getElementById("aout-jump"), expanded: button.getAttribute("aria-expanded")};
  });
  assert.deepStrictEqual(state, {opened: true, closed: true, expanded: "false"});
});

test("outJumpMenu keeps away listener active after inside click and cleans up on Escape/closeOut (BUG-UI-2)", async page => {
  await openLog(page);
  await page.click("#aout-jumpbtn");
  await page.waitForSelector("#aout-jump");
  await page.waitForTimeout(20);
  // Pointerdown inside menu container (not on a button) must not remove the away listener
  await page.evaluate(() => {
    const m = document.getElementById("aout-jump");
    m.dispatchEvent(new PointerEvent("pointerdown", {bubbles: true}));
  });
  assert.ok(await page.$("#aout-jump"), "menu stays open on inside pointerdown");
  assert.ok(await page.evaluate(() => typeof ui.out.jumpAway === "function"), "away listener stays registered after inside pointerdown");
  // Pointerdown outside now closes it and clears jumpAway
  await page.evaluate(() => document.getElementById("aout-log").dispatchEvent(new PointerEvent("pointerdown", {bubbles: true})));
  assert.equal(await page.$("#aout-jump"), null, "outside pointerdown closes menu after an earlier inside pointerdown");
  assert.equal(await page.getAttribute("#aout-jumpbtn", "aria-expanded"), "false");
  assert.equal(await page.evaluate(() => ui.out.jumpAway), null, "away listener cleared on close");
  // Re-open and close immediately via closeOut() before setTimeout(0) fires — no leaked listener
  await page.evaluate(() => {
    outJumpMenu(true);
    closeOut(false);
  });
  await page.waitForTimeout(20);
  assert.equal(await page.$("#aout-jump"), null);
  assert.equal(await page.evaluate(() => ui.out), null);
});

test("requestPage(true) tracks monotonic req IDs across both arrival orders, hung older requests, reopen, and error fallback (BUG-UI-3, TEST-ADD-11)", async page => {
  await page.evaluate(s => window.mc.update(s), SNAP);
  await page.evaluate(() => openPage("plan-a"));
  const req1 = (await posts(page, "page")).at(-1).req;
  assert.equal(typeof req1, "number");
  // Initial requestPage(false) is in flight; trigger forced fresh refresh
  await page.evaluate(() => requestPage(true));
  const req2 = (await posts(page, "page")).at(-1).req;
  assert.ok(req2 > req1, "req IDs must be strictly increasing");
  // Order A: stale cached response arrives first — must be ignored
  await page.evaluate(r => window.mc.page({name: "plan-a", req: r, designed: 1000, facts: {history: []}, layout: {tiles: [{widget: "stat", title: "Stale", props: {value: "OLD"}}]}}), req1);
  assert.equal(await page.evaluate(() => ui.page.loading), true, "loading stays true while fresh request is still in flight");
  assert.equal(await page.evaluate(() => ui.page.resp), null, "stale response did not clobber ui.page.resp");
  // Fresh response arrives second — populates page
  await page.evaluate(r => window.mc.page({name: "plan-a", req: r, designed: 2000, facts: {history: []}, layout: {tiles: [{widget: "stat", title: "Fresh", props: {value: "NEW"}}]}}), req2);
  assert.equal(await page.evaluate(() => ui.page.loading), false);
  assert.match(await page.textContent(".ins"), /Fresh.*NEW/);

  // Order B: forced refresh arrives BEFORE older request (and if older never arrives, page is already done)
  await page.evaluate(() => requestPage(false));
  const req3 = (await posts(page, "page")).at(-1).req;
  await page.evaluate(() => requestPage(true));
  const req4 = (await posts(page, "page")).at(-1).req;
  await page.evaluate(r => window.mc.page({name: "plan-a", req: r, designed: 3000, facts: {history: []}, layout: {tiles: [{widget: "stat", title: "FastFresh", props: {value: "WIN"}}]}}), req4);
  assert.equal(await page.evaluate(() => ui.page.loading), false, "fresh reply clears loading even if older request never replies");
  assert.match(await page.textContent(".ins"), /FastFresh.*WIN/);
  // Older req3 finally arrives late — must be ignored
  await page.evaluate(r => window.mc.page({name: "plan-a", req: r, designed: 3500, facts: {history: []}, layout: {tiles: [{widget: "stat", title: "LateOld", props: {value: "STALE"}}]}}), req3);
  assert.match(await page.textContent(".ins"), /FastFresh.*WIN/);

  // Close & reopen same workspace: pre-close response cannot clobber reopened page
  await page.evaluate(() => { closePage(); openPage("plan-a") });
  const req5 = (await posts(page, "page")).at(-1).req;
  assert.ok(req5 > req4);
  await page.evaluate(r => window.mc.page({name: "plan-a", req: r, designed: 9999, facts: {history: []}, layout: {tiles: [{widget: "stat", title: "PreClose", props: {value: "OLD"}}]}}), req4);
  assert.equal(await page.evaluate(() => ui.page.loading), true);
  assert.equal(await page.evaluate(() => ui.page.resp), null);
  await page.evaluate(r => window.mc.page({name: "plan-a", req: r, designed: 4000, facts: {history: []}, layout: {tiles: [{widget: "stat", title: "Reopened", props: {value: "OK"}}]}}), req5);
  assert.equal(await page.evaluate(() => ui.page.loading), false);
  assert.match(await page.textContent(".ins"), /Reopened.*OK/);

  // Legacy response without req: older designed does not overwrite newer layout AND still clears loading
  await page.evaluate(() => { ui.page.loading = true; window.mc.page({name: "plan-a", designed: 1500, facts: {history: []}, layout: {tiles: [{widget: "stat", title: "Older", props: {value: "STALE"}}]}} ) });
  assert.equal(await page.evaluate(() => ui.page.loading), false);
  assert.match(await page.textContent(".ins"), /Reopened.*OK/);

  // Error fallback when resp has error and no facts
  await page.evaluate(() => requestPage(true));
  const req6 = (await posts(page, "page")).at(-1).req;
  await page.evaluate(r => window.mc.page({name: "plan-a", req: r, error: "designer timed out"}), req6);
  assert.match(await page.textContent(".ins"), /designer timed out/);
  assert.deepEqual(await page.evaluate(() => ui.page.resp.facts.history), []);
});

test("a page opens quick: a stale reply paints the cached layout and asks the designer once; a reopen paints the last reply (stale-while-revalidate)", async page => {
  await page.evaluate(s => window.mc.update(s), SNAP);
  const tile = (title, value) => ({tiles: [{widget: "stat", title, props: {value}}]});
  await page.evaluate(() => openPage("plan-a"));
  let sent = await posts(page, "page");
  assert.deepEqual(sent.map(m => [m.quick, m.fresh]), [[true, false]], "an open asks for the facts without the designer");
  // stale: the facts and the cached layout show at once, and one follow-up without quick goes for the new layout
  await page.evaluate(r => window.mc.page({name: "plan-a", req: r, stale: true, designed: 1000, facts: {history: [], mark: "quick"}, layout: {tiles: [{widget: "stat", title: "Cached", props: {value: "OLD"}}]}}), sent[0].req);
  sent = await posts(page, "page");
  assert.equal(sent.length, 2);
  assert.deepEqual([sent[1].quick, sent[1].fresh], [false, false]);
  assert.ok(sent[1].req > sent[0].req);
  assert.equal(await page.evaluate(() => ui.page.loading), true, "the designer is still running");
  assert.match(await page.textContent(".ins"), /updating…/);
  assert.match(await page.textContent(".ins"), /Cached.*OLD/);
  // the designer's reply replaces it and asks nothing more
  await page.evaluate(([r, L]) => window.mc.page({name: "plan-a", req: r, designed: 2000, facts: {history: []}, layout: L}), [sent[1].req, tile("Picked", "NEW")]);
  assert.equal((await posts(page, "page")).length, 2, "a reply that isn't stale asks for nothing");
  assert.equal(await page.evaluate(() => ui.page.loading), false);
  assert.match(await page.textContent(".ins"), /Picked.*NEW/);
  assert.doesNotMatch(await page.textContent(".ins"), /updating…/);

  // a reopen paints the workspace's last reply before any new one comes; the new open's resp is still its own
  await page.evaluate(() => { closePage(); openPage("plan-a") });
  assert.equal(await page.evaluate(() => ui.page.resp), null);
  assert.match(await page.textContent(".ins"), /Picked.*NEW/);
  // another workspace has no memo: ghost tiles
  await page.evaluate(() => { closePage(); openPage("plan-b") });
  assert.equal(await page.$$eval(".ins .tile.ghost", els => els.length), 3);

  // a stale miss (nothing cached): the facts show, the Insights stay ghosts until the designer answers
  sent = await posts(page, "page");
  await page.evaluate(r => window.mc.page({name: "plan-b", req: r, stale: true, facts: {history: [], mark: "quick"}}), sent.at(-1).req);
  assert.equal(await page.$$eval(".ins .tile.ghost", els => els.length), 3);
  assert.equal(await page.evaluate(() => ui.page.resp.facts.mark), "quick");
  // the follow-up fails: the facts already shown stay, with the error
  sent = await posts(page, "page");
  assert.equal(sent.at(-1).quick, false);
  await page.evaluate(r => window.mc.page({name: "plan-b", req: r, error: "couldn't load this page"}), sent.at(-1).req);
  assert.equal(await page.evaluate(() => ui.page.resp.facts.mark), "quick");
  assert.match(await page.textContent(".ins"), /couldn't load this page/);
  assert.equal((await posts(page, "page")).length, sent.length, "an error asks for nothing more");
  // an error reply is never a reopen's memo, even one with facts and a layout (the designer failed)
  await page.evaluate(() => { closePage(); openPage("plan-b") });
  await page.evaluate(([r, L]) => window.mc.page({name: "plan-b", req: r, error: "designer failed: out of tokens", designed: 5, facts: {history: [], mark: "failed"}, layout: L}), [(await posts(page, "page")).at(-1).req, tile("Failed", "X")]);
  assert.match(await page.textContent(".ins"), /designer failed/);
  await page.evaluate(() => { closePage(); openPage("plan-b") });
  assert.equal(await page.evaluate(() => ui.page.prev.facts.mark), "quick", "the reopen paints the last good reply");
  assert.equal(await page.evaluate(() => ui.page.prev.error), undefined);

  // the Refresh button asks the designer straight away, as before
  await page.evaluate(() => requestPage(true));
  assert.deepEqual([(await posts(page, "page")).at(-1).quick, (await posts(page, "page")).at(-1).fresh], [false, true]);
});

test("page-sig-too-broad: an agent turn, an owner or a state lift refetches an open page's facts quick (Activity follows) but never redesigns it; a step, an MR state, a verdict or an attempt does", async page => {
  const base = puck("plan-a", "Alpha", "idle");
  const snapWith = over => ({...SNAP, pucks: [{...base, ...over}, SNAP.pucks[1]]});
  await page.evaluate(s => window.mc.update(s), snapWith({}));
  await page.evaluate(() => openPage("plan-a"));
  let sent = await posts(page, "page");
  await page.evaluate(r => window.mc.page({name: "plan-a", req: r, designed: 1, facts: {history: []}, layout: {tiles: []}}), sent.at(-1).req);
  const n = sent.length;
  let i = n;
  const moves = [{agent: {...base.agent, state: "working"}, state: "working"}, {owner: "me", state: "raised"},
                 {agent: {...base.agent, state: "waiting"}, state: "needs", was: "working"}, {owner: "ci", agent: {...base.agent, state: "idle"}}];
  for (const [k, over] of moves.entries()) {
    await page.evaluate(s => window.mc.update(s), snapWith(over));
    sent = await posts(page, "page");
    assert.equal(sent.length, ++i, `a facts refetch for ${JSON.stringify(over)}`);
    assert.deepEqual([sent.at(-1).quick, sent.at(-1).fresh], [true, false], "quick: no designer");
    const commits = [{ts: 100 + k, subject: `local commit ${k}`}];
    await page.evaluate(([r, c]) => window.mc.page({name: "plan-a", req: r, designed: 1, facts: {history: [], git: {commits: c}}, layout: {tiles: []}}), [sent.at(-1).req, commits]);
    assert.equal((await posts(page, "page")).length, i, "a hit asks the designer nothing");
    assert.match(await page.textContent("#main"), new RegExp(`local commit ${k}`), "Activity shows the agent's newest commit");
  }
  // the same snapshot again asks nothing
  await page.evaluate(s => window.mc.update(s), snapWith(moves.at(-1)));
  assert.equal((await posts(page, "page")).length, i);
  for (const over of [{step: "review"}, {step: "review", mr: {state: "opened", iid: 1}}, {step: "review", mr: {state: "opened", iid: 1, verify: {verdict: "pass", round: 1}}},
                      {step: "review", mr: {state: "opened", iid: 1, verify: {verdict: "pass", round: 1}}, attempts: {count: 2}}]) {
    await page.evaluate(s => window.mc.update(s), snapWith(over));
    sent = await posts(page, "page");
    assert.equal(sent.length, ++i, `a refetch for ${JSON.stringify(over)}`);
    assert.deepEqual([sent.at(-1).quick, sent.at(-1).fresh], [true, false]);
    await page.evaluate(r => window.mc.page({name: "plan-a", req: r, designed: 2, facts: {history: []}, layout: {tiles: []}}), sent.at(-1).req);
  }
  // the agent's newest message shows though the page's facts (fetched at open) have an older one
  await page.evaluate(s => window.mc.update(s), snapWith({step: "review", mr: {state: "opened", iid: 1, verify: {verdict: "pass", round: 1}}, attempts: {count: 2}, agent: {...base.agent, last: "the tail of it"}}));  // the snapshot keeps the message's last 400 chars
  await page.evaluate(r => window.mc.page({name: "plan-a", req: r, designed: 2, facts: {history: [], puck: {agent: {last: "The start of a long message, then the tail of it"}}}, layout: {tiles: []}}), (await posts(page, "page")).at(-1).req);
  assert.match(await page.textContent("#main"), /The start of a long message/, "the facts' whole message while it's the newest");
  await page.evaluate(s => window.mc.update(s), snapWith({step: "review", mr: {state: "opened", iid: 1, verify: {verdict: "pass", round: 1}}, attempts: {count: 2}, agent: {...base.agent, last: "A newer message"}}));
  assert.equal((await posts(page, "page")).length, i, "a new message is no refetch");
  assert.match(await page.textContent("#main"), /A newer message/);
  assert.doesNotMatch(await page.textContent("#main"), /The start of a long message/);
});

test("an open page's MR facts follow the snapshot: CI failing as the agent takes over asks once, quick, and a hit asks the designer nothing", async page => {
  const base = puck("plan-a", "Alpha", "idle");
  const mr = {iid: 7, state: "opened", pipeline: "running", threads: 0, threads_total: 2, approvals: 0, conflicts: false, sha: "aaa111"};
  const snapWith = over => ({...SNAP, pucks: [{...base, step: "ci_green", owner: "ci", state: "working", ...over, mr: {...mr, ...(over.mr || {})}}, SNAP.pucks[1]]});
  const jobs = st => ({history: [], mr_live: {jobs: [{name: "unit", status: "success"}, {name: "e2e", status: st}]}});
  await page.evaluate(s => window.mc.update(s), snapWith({}));
  await page.evaluate(() => openPage("plan-a"));
  let sent = await posts(page, "page");
  await page.evaluate(([r, f]) => window.mc.page({name: "plan-a", req: r, designed: 1, facts: f, layout: {tiles: []}}), [sent.at(-1).req, jobs("running")]);
  const n = sent.length;
  // the pipeline fails and the agent takes it from CI: the layout key (step, MR state, verdict, attempts) stays put
  await page.evaluate(s => window.mc.update(s), snapWith({owner: "agent", state: "queued", mr: {pipeline: "failed"}}));
  sent = await posts(page, "page");
  assert.equal(sent.length, n + 1, "the pipeline's move asks for the facts once");
  assert.deepEqual([sent.at(-1).quick, sent.at(-1).fresh], [true, false]);
  await page.evaluate(([r, f]) => window.mc.page({name: "plan-a", req: r, designed: 1, facts: f, layout: {tiles: []}}), [sent.at(-1).req, jobs("failed")]);
  assert.equal((await posts(page, "page")).length, n + 1, "a hit asks the designer nothing");
  assert.equal(await page.evaluate(() => ui.page.loading), false);
  assert.match(await page.textContent("#main"), /1 failed/);
  // the same snapshot again asks nothing more
  await page.evaluate(s => window.mc.update(s), snapWith({owner: "agent", state: "queued", mr: {pipeline: "failed"}}));
  assert.equal((await posts(page, "page")).length, n + 1);
  // the agent's turn on top asks for the facts once, quick (its commits and history)
  await page.evaluate(s => window.mc.update(s), snapWith({owner: "agent", state: "working", agent: {...base.agent, state: "working"}, mr: {pipeline: "failed"}}));
  sent = await posts(page, "page");
  assert.deepEqual([sent.length, sent.at(-1).quick], [n + 2, true]);
  await page.evaluate(([r, f]) => window.mc.page({name: "plan-a", req: r, designed: 1, facts: f, layout: {tiles: []}}), [sent.at(-1).req, jobs("failed")]);
  // a push, an approval, a new thread, conflicts: each asks for the facts once
  let i = n + 2, at = {pipeline: "failed"};
  for (const m of [{sha: "bbb222", pipeline: "running"}, {approvals: 1}, {threads: 1, threads_total: 3}, {conflicts: true}]) {
    at = {...at, ...m};
    await page.evaluate(s => window.mc.update(s), snapWith({owner: "agent", state: "working", mr: at}));
    sent = await posts(page, "page");
    assert.equal(sent.length, ++i, `a refetch for ${JSON.stringify(m)}`);
    assert.equal(sent.at(-1).quick, true);
    await page.evaluate(r => window.mc.page({name: "plan-a", req: r, designed: 1, facts: {history: []}, layout: {tiles: []}}), sent.at(-1).req);
  }
  // while only the designer is out, the pipeline's move still asks for the facts
  await page.evaluate(() => requestPage(false, false));
  assert.equal(await page.evaluate(() => ui.page.designing), true);
  i = (await posts(page, "page")).length;
  await page.evaluate(s => window.mc.update(s), snapWith({owner: "ci", state: "working", mr: {...at, pipeline: "success"}}));
  sent = await posts(page, "page");
  assert.equal(sent.length, i + 1, "a designer out never holds the facts back");
  assert.equal(sent.at(-1).quick, true);
});

test("a page's designer follow-up never holds the facts back, its late reply never clobbers a newer page, and a failed one keeps the layout shown", async page => {
  const base = puck("plan-a", "Alpha", "idle");
  const snapWith = over => ({...SNAP, pucks: [{...base, ...over}, SNAP.pucks[1]]});
  const tile = (title, value) => ({tiles: [{widget: "stat", title, props: {value}}]});
  await page.evaluate(s => window.mc.update(s), snapWith({}));
  await page.evaluate(() => openPage("plan-a"));
  let sent = await posts(page, "page");
  await page.evaluate(([r, L]) => window.mc.page({name: "plan-a", req: r, stale: true, designed: 1000, facts: {history: []}, layout: L}), [sent[0].req, tile("Cached", "OLD")]);
  sent = await posts(page, "page");
  const follow = sent.at(-1);
  assert.deepEqual([sent.length, follow.quick, follow.fresh], [2, false, false]);
  assert.equal(await page.evaluate(() => ui.page.designing), true);
  // the step moves while the designer is still out: the facts are asked again right away (a hung designer can't hold them)
  await page.evaluate(s => window.mc.update(s), snapWith({step: "review"}));
  sent = await posts(page, "page");
  assert.equal(sent.length, 3, "a move refetches while only the designer is out");
  const refetch = sent.at(-1);
  assert.ok(refetch.req > follow.req && refetch.quick === true);
  assert.equal(await page.evaluate(() => ui.page.designing), false);
  // the superseded follow-up's reply (a layout for the old step) is ignored, however late
  await page.evaluate(([r, L]) => window.mc.page({name: "plan-a", req: r, designed: 2000, facts: {history: [], mark: "late"}, layout: L}), [follow.req, tile("Late", "LATE")]);
  assert.match(await page.textContent(".ins"), /Cached.*OLD/);
  assert.doesNotMatch(await page.textContent(".ins"), /Late/);
  // no second refetch while that quick ask is out
  await page.evaluate(s => window.mc.update(s), snapWith({step: "merge"}));
  assert.equal((await posts(page, "page")).length, 3, "a quick ask in flight isn't superseded by the next move");
  await page.evaluate(([r, L]) => window.mc.page({name: "plan-a", req: r, designed: 3000, facts: {history: [], mark: "newest"}, layout: L}), [refetch.req, tile("Newest", "NEW")]);
  assert.match(await page.textContent(".ins"), /Newest.*NEW/);
  await page.evaluate(([r, L]) => window.mc.page({name: "plan-a", req: r, designed: 4000, facts: {history: []}, layout: L}), [follow.req, tile("Late", "LATE")]);
  assert.match(await page.textContent(".ins"), /Newest.*NEW/, "a late design never clobbers the newer page");
  assert.equal(await page.evaluate(() => ui.page.resp.facts.mark), "newest");

  // a follow-up that fails outright keeps the layout already on screen, with its error and without "updating…"
  await page.evaluate(() => { closePage(); openPage("plan-a") });
  sent = await posts(page, "page");
  await page.evaluate(([r, L]) => window.mc.page({name: "plan-a", req: r, stale: true, designed: 5000, facts: {history: [], mark: "quick"}, layout: L}), [sent.at(-1).req, tile("Shown", "KEEP")]);
  sent = await posts(page, "page");
  await page.evaluate(r => window.mc.page({name: "plan-a", req: r, error: "couldn't load this page (exit 255)"}), sent.at(-1).req);
  const ins = await page.textContent(".ins");
  assert.match(ins, /Shown.*KEEP/);
  assert.match(ins, /couldn't load this page/);
  assert.doesNotMatch(ins, /updating…/);
  assert.equal(await page.evaluate(() => ui.page.resp.facts.mark), "quick");
  assert.equal((await posts(page, "page")).length, sent.length, "an error asks for nothing more");
});

test("widget renderers (bar, stack, grid, steps, meter, spark) handle normal, zero, NaN, and XSS inputs (TEST-ADD-11)", async page => {
  const xss = '<img src=x onerror="window.__w_xss=1">';
  const res = await page.evaluate(xss => {
    const specs = [
      {widget: "bar", props: {done: 7, total: 10, label: xss}},
      {widget: "bar", props: {done: 5, total: 5, tone: "bad", label: "done"}},
      {widget: "bar", props: {done: NaN, total: 0, label: "zero"}},
      {widget: "stack", props: {parts: [{label: "a/" + xss, value: 3, tone: "bad"}, {label: "ok", value: 7, tone: "ok"}, {label: "zero", value: 0, tone: "idle"}]}},
      {widget: "stack", props: {parts: []}},
      {widget: "grid", props: {cells: ["ok", "bad", "warn", "idle", "ok"], cols: 3}},
      {widget: "grid", props: {cells: [], cols: NaN}},
      {widget: "steps", props: {steps: ["Plan", xss, "Ship"], current: 1}},
      {widget: "steps", props: {steps: ["Only"], current: 0}},
      {widget: "meter", props: {value: 82, target: 80, label: xss}},
      {widget: "meter", props: {value: -10, target: 50}},
      {widget: "meter", props: {value: 150, tone: "bad"}},
      {widget: "meter", props: {value: NaN}},
      {widget: "spark", props: {points: [1, 4, 2, 8], label: xss, period: "7d"}},
      {widget: "spark", props: {points: [5], label: "single"}},
      {widget: "spark", props: {points: []}},
    ];
    const host = document.createElement("div");
    document.body.append(host);
    for (const sm of [false, true]) for (const sp of specs) {
      const el = widget(sp, sm);
      if (el) host.append(el);
    }
    const imgs = host.querySelectorAll("img").length;
    const polylines = host.querySelectorAll("polyline").length;
    const tracks = host.querySelectorAll(".w-track").length;
    const cells = host.querySelectorAll(".w-cells span.bad").length;
    const stepLabels = host.querySelectorAll(".w-steplabels span.cur").length;
    const badWidget = widget({widget: "nope", props: {}}, false);
    host.remove();
    return {imgs, polylines, tracks, cells, stepLabels, badWidget, pwned: window.__w_xss};
  }, xss);
  assert.equal(res.imgs, 0, "no injected <img> from widget XSS props");
  assert.equal(res.pwned, undefined);
  assert.ok(res.polylines >= 6, "sparkline polylines rendered");
  assert.ok(res.tracks >= 6, "bar tracks rendered");
  assert.equal(res.cells, 1, "grid bad cell rendered in large mode");
  assert.equal(res.stepLabels, 2, "steps current label rendered");
  assert.equal(res.badWidget, null);
});

test("workspace page pingBox (option click, free-text submit, dismiss, double-submit guard) and activity quiet folding (TEST-ADD-11)", async page => {
  await page.evaluate(s => window.mc.update(s), SNAP);
  const nowSec = Math.floor(Date.now() / 1000);
  // Option-chip ping
  await page.evaluate(ts => {
    window.mc.bell(1, false, [{id: "p1", text: "Deploy to staging?", options: ["Yes", "Hold"], ts: ts - 120, ws: ["plan-a", "plan-b"]}]);
    openPage("plan-a");
  }, nowSec);
  assert.match(await page.textContent(".needs .abox"), /also about plan-b.*Deploy to staging\?/);
  await page.click(".needs .pchips button:text-is('Yes')");
  const sent1 = await page.evaluate(() => window.__posts.filter(m => m.cmd === "answerPing"));
  assert.equal(sent1.length, 1);
  assert.deepEqual(sent1[0], {cmd: "answerPing", id: "p1", text: "Yes"});
  assert.equal(await page.isDisabled(".needs .pchips button:text-is('Hold')"), true, "double-submit guard disables options while sending");
  // Full send's question about local work: the question leads, what happened reads under it, and its buttons answer it
  await page.evaluate(ts => {
    window.mc.bell(1, false, [{id: "p4", text: "plan-a: replace the commits on #7 with the local branch?\n\nWhy you: no record of this rebase.\n\nIts agent's last message:\nWaiting to push.",
      options: ["Push it", "Leave it"], ts, ws: ["plan-a"]}]);
  }, nowSec);
  assert.deepEqual(await page.$$eval(".needs .abox:has(.pchips button.first) .aq", ps => ps.filter(p => !/Which one/.test(p.textContent)).map(p => [p.children.length ? [...p.children].map(c => c.textContent) : p.textContent, getComputedStyle(p).fontWeight])),
    [["plan-a: replace the commits on #7 with the local branch?", "600"], [["Why you: no record of this rebase.", "Its agent's last message:\nWaiting to push."], "400"]]);
  await page.click(".needs .pchips button:text-is('Push it')");
  assert.deepEqual(await page.evaluate(() => window.__posts.filter(m => m.cmd === "answerPing" && m.id === "p4")), [{cmd: "answerPing", id: "p4", text: "Push it"}]);
  // Dismiss button on a second ping
  await page.evaluate(ts => {
    window.mc.bell(1, false, [{id: "p2", text: "Provide release note", options: [], ts, ws: ["plan-a"]}]);
  }, nowSec);
  await page.fill("#preply", "  ");
  await page.click(".needs form.areply button[type=submit]");
  assert.equal((await page.evaluate(() => window.__posts.filter(m => m.cmd === "answerPing" && m.id === "p2"))).length, 0, "blank submit ignored");
  await page.fill("#preply", "v2.4 ready");
  await page.click(".needs form.areply button[type=submit]");
  const sent2 = await page.evaluate(() => window.__posts.filter(m => m.cmd === "answerPing" && m.id === "p2"));
  assert.equal(sent2.length, 1);
  assert.equal(sent2[0].text, "v2.4 ready");
  // Dismiss on a fresh ping
  await page.evaluate(ts => {
    window.mc.bell(1, false, [{id: "p3", text: "FYI", options: [], ts, ws: ["plan-a"]}]);
  }, nowSec);
  await page.click(".needs .abox button[aria-label='Dismiss']");
  const sent3 = await page.evaluate(() => window.__posts.filter(m => m.cmd === "answerPing" && m.id === "p3"));
  assert.equal(sent3.length, 1);
  assert.equal(sent3[0].dismiss, true);
  // Activity panel: quiet-check folding, expand, and All/Greenlight/Commits filters
  const _nowD = new Date();
  const today = `${_nowD.getFullYear()}-${String(_nowD.getMonth() + 1).padStart(2, "0")}-${String(_nowD.getDate()).padStart(2, "0")}`;
  await page.evaluate(day => {
    window.mc.page({
      name: "plan-a",
      facts: {
        history: [
          {ts: `${day} 10:05`, text: "CI passed"},
          {ts: `${day} 10:04`, text: "checked: unchanged"},
          {ts: `${day} 10:03`, text: "no action needed"},
          {ts: `${day} 10:02`, text: "SKIPPED again"},
        ],
        git: {commits: [{ts: `${day} 10:01`, subject: "fix: retry logic"}]},
      },
      layout: {},
    });
  }, today);
  assert.match(await page.textContent("ol.act button.quiet"), /3 quiet checks since 10:02, nothing changed/);
  await page.click("ol.act button.quiet");
  assert.equal(await page.locator("ol.act button.quiet").count(), 0, "quiet run expanded");
  assert.equal(await page.locator("ol.act li").count(), 5, "all 4 history + 1 commit visible");
  await page.click("[aria-label='Filter activity'] button:text-is('Commits')");
  assert.equal(await page.locator("ol.act li").count(), 1);
  assert.match(await page.textContent("ol.act"), /fix: retry logic/);
  await page.click("[aria-label='Filter activity'] button:text-is('Greenlight')");
  assert.equal(await page.locator("ol.act li").count(), 4);
});

test("All output cap eviction drops old entries, clears lastLooked on droppedNew, updates cursor, and marks refresh gap (TEST-ADD-11)", async page => {
  const baseTs = Date.now() - 600e3;
  await page.evaluate(s => window.mc.update(s), SNAP);
  // Seed lastLooked right after initial entries so entries added and later evicted trigger droppedNew
  await page.evaluate(([ts]) => { localStorage.setItem(LOOKED_KEY, JSON.stringify({"plan-b": ts + 1000})); openOut("plan-b") }, [baseTs]);
  const initial = Array.from({length: 10}, (_, i) => ({id: `s1:${i}`, role: "assistant", text: `init ${i}`, ts: baseTs + i * 100}));
  await page.evaluate(es => mc.transcript({name: "plan-b", before: null, more: null, source: "transcript", entries: es}), initial);
  // Next poll delivers 520 brand-new entries with more:"s1:cursor" (exceeding 500 cap for transcript and triggering gap)
  await nextPoll(page, 2);
  const batch = Array.from({length: 520}, (_, i) => ({id: `s1:${10 + i}`, role: "assistant", text: `line ${10 + i}`, ts: baseTs + 2000 + i * 100}));
  await page.evaluate(es => mc.transcript({name: "plan-b", before: null, more: "s1:prev", source: "transcript", entries: es}), batch);
  const state = await page.evaluate(() => ({
    len: ui.out.entries.length,
    firstId: ui.out.entries[0]?.id,
    more: ui.out.more,
    lastLooked: ui.out.lastLooked,
    gapShown: !!document.querySelector("#aout-list .aosep.gap"),
    evictedInDom: !!document.querySelector("#aout-list [data-id='s1:0']"),
  }));
  assert.equal(state.len, 500, "transcript entries capped at 500");
  assert.equal(state.firstId, "s1:30", "oldest 30 entries evicted");
  assert.equal(state.more, "s1:30", "o.more updated to first kept entry");
  assert.equal(state.lastLooked, null, "droppedNew cleared o.lastLooked");
  assert.equal(state.gapShown, true, "full-page refresh with more rendered gap separator");
  assert.equal(state.evictedInDom, false, "evicted entries removed from DOM");
  await page.evaluate(() => closeOut(false));
});

test("classic scrollbars: a tall Agents strip, a board at its floor or a honeycomb past the page never scrolls it sideways", async () => {
  if (ENGINE !== "chromium") return;  // Playwright hides Chromium's scrollbars; this run shows them, as macOS does with a mouse attached
  const b = await chromium.launch({executablePath: browserPath(), ignoreDefaultArgs: ["--hide-scrollbars"]});
  try {
    const CASES = [
      {why: "cards past 240 reserve the bar up front", n: 10, height: 900, agent: "working", sameStep: true, hexes: 1, pastFloor: true, early: true},
      {why: "the board at its 260 floor in a short window", n: 2, height: 480, agent: "working", sameStep: true, hexes: 2, pastFloor: false, early: false},
      {why: "60 lone hexes (distinct steps: none stack) outgrow the page", n: 60, height: 600, agent: "idle", sameStep: false, hexes: 60, pastFloor: true, early: false},
    ];
    for (const c of CASES) {
      const p = await b.newPage({viewport: {width: 1300, height: c.height}}), errs = [];
      p.on("pageerror", e => errs.push(e.message));
      await p.addInitScript(() => {
        window.webkit = {messageHandlers: {mc: {postMessage: () => {}}}};
        const rc = Element.prototype.replaceChildren; window.__layouts = 0;  // each clear of #main is one layout pass
        Element.prototype.replaceChildren = function(...a){ if (this.id === "main") window.__layouts++; return rc.apply(this, a) };
      });
      await p.goto(PAGE);
      await p.addStyleTag({content: "::-webkit-scrollbar{width:15px;height:15px}"});  // a Mac without a mouse draws overlay (0px) bars even with --hide-scrollbars off; a styled bar is always classic
      await p.evaluate(() => { window.__layouts = 0 });
      const pucks = Array.from({length: c.n}, (_, k) => ({...puck(`c-${k}`, `Task ${k}`, c.agent), ...(c.sameStep ? {} : {step: `s-${k}`})}));
      await p.evaluate(s => window.mc.update(s), {...SNAP, pucks});
      const g = await p.evaluate(() => { const m = document.getElementById("main"); return {sw: m.scrollWidth, cw: m.clientWidth, sh: m.scrollHeight, ch: m.clientHeight, bar: m.offsetWidth - m.clientWidth,
        hexes: m.querySelectorAll(".fieldwrap > .cell, .fieldwrap > .fan").length, board: m.querySelector(".fieldwrap")?.offsetHeight ?? 0, layouts: window.__layouts, cards: m.querySelector(".acards")?.offsetHeight || 0} });
      assert.deepEqual(errs, [], `${c.why}: page errors: ` + errs.join("; "));
      assert.equal(g.hexes, c.hexes, `${c.why}: ${c.n} workspaces should lay out as ${c.hexes} hex(es)`);
      assert.ok(c.pastFloor ? g.board > 260 : g.board === 260, `${c.why}: the board should ${c.pastFloor ? "be past" : "sit at"} its 260 floor (${g.board})`);
      assert.equal(g.cards > 240, c.early, `${c.why}: cards ${g.cards}px should ${c.early ? "" : "not "}take the up-front reservation`);
      assert.equal(g.layouts, c.early ? 1 : 2, `${c.why}: ${c.early ? "the up-front reservation spares" : "the overflow takes"} a second layout pass (${g.layouts})`);
      assert.ok(g.sh > g.ch, `${c.why}: the page should scroll down (${g.sh} <= ${g.ch})`);
      assert.ok(g.bar > 0, "this run should draw classic scrollbars");
      assert.ok(g.sw <= g.cw + 1, `${c.why}: the page scrolls sideways (${g.sw} > ${g.cw})`);
      await p.close();
    }
  } finally { await b.close() }
});

test("verification screenshots render in hover card and open zoom lightbox on click", async page => {
  const tinyPng = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII=";
  const snap = JSON.parse(JSON.stringify(SNAP));
  snap.pucks[0].mr = {
    iid: 42, ref: "#42", forge: "github", title: "iOS onboarding flow", state: "opened",
    verify: {verdict: "pass", phase: "pass", summary: "Light & dark verified", thumbs: [{label: "home-light", data_uri: tinyPng}, {label: "home-dark", data_uri: tinyPng}]}
  };
  await page.evaluate(s => window.mc.update(s), snap);
  await page.hover(".cell[data-dock='plan-a']");
  await page.waitForSelector("#hcard .vthumbs");
  assert.equal(await page.$$eval("#hcard .vthumb img", xs => xs.length), 2);
  await page.click("#hcard .vthumb");
  await page.waitForSelector(".vzoom img");
  await page.keyboard.press("Escape");
  assert.equal(await page.$(".vzoom"), null, "Escape closes screenshot zoom lightbox");
});

// Board motion (DESIGN.md §10.9): each check reads the animations the same update started, never a clock.
const hexPuck = (name, state, extra = {}) => ({...puck(name, name, state), steps: ["a", "b", "c", "d"], step: "b", step_index: 1, ...extra});
const idleHex = (name, state = "queued", extra = {}) => { const p = hexPuck(name, "idle", extra); return {...p, state} };
const boardTo = (page, pucks) => page.evaluate(s => {
  window.mc.update(s);
  const kinds = e => e.getAnimations({subtree: true}).filter(a => !(a instanceof CSSAnimation) && !(a instanceof CSSTransition)).length;
  const fades = (e, way) => e.getAnimations().some(a => {  // the plain 150ms fade, in or out
    const k = a.effect.getKeyframes();
    return a.effect.getTiming().duration === 150 && k[0].opacity === (way === "in" ? "0" : "1") && (way === "in" ? k.length === 1 || k[1].opacity !== "0" : k[1].opacity === "0");
  });
  const cell = {};
  for (const e of document.querySelectorAll("#main .cell")) {
    const mv = e.getAnimations().filter(a => !(a instanceof CSSTransition));
    cell[e.dataset.name] = {trace: !!e.querySelector(".trace"), old: !!e.querySelector(".hxold"), oldFirst: !!e.firstElementChild?.matches(".hxold"),
      over: e.querySelector(":scope > .hxold > .hx")?.className.match(/st-(\w+)/)[1], floods: !!e.querySelector(":scope > .hx .body")?.getAnimations().some(a => a.effect.getKeyframes()[0].transform === "scale(0.3)"), step: !!e.querySelector(".step"), n: kinds(e), fadeIn: fades(e.querySelector(":scope > .hx"), "in"), oldFades: [...e.querySelectorAll(".hxold")].some(f => fades(f, "out")),
      move: mv.length ? mv[0].effect.getTiming().delay : null, at: [e._x, e._y], z: +getComputedStyle(e).zIndex || 0, opacity: +getComputedStyle(e).opacity};
  }
  const fans = [...document.querySelectorAll("#main .fan")].map(e => ({at: [e._x, e._y], n: e.getAnimations().filter(a => !(a instanceof CSSTransition)).length}));
  return {cell, fans, ghosts: [...document.querySelectorAll("#hexfx > div")].map(g => ({ring: !!g.querySelector(".ring"), fades: fades(g.firstElementChild, "out")}))};
}, {...SNAP, pucks});
const RING = {ring: true, fades: false}, FADE = {ring: false, fades: true};
const settled = page => page.evaluate(async () => {
  const live = () => document.getAnimations().filter(a => a.effect.getTiming().iterations === 1 && !(a instanceof CSSTransition));
  while (live().length) await Promise.allSettled(live().map(a => a.finished));
  await new Promise(r => setTimeout(r));
  return {left: document.querySelectorAll("#hexfx > *,#main .trace,#main .hxold").length, off: [...document.querySelectorAll("#main .cell")].filter(e => getComputedStyle(e).transform !== "none").length};
});
const CLEAN = {left: 0, off: 0};

test("board motion: a new hex traces in, one that leaves gets a last ring, and nothing is left behind", async page => {
  const a = idleHex("m-a"), b = idleHex("m-b", "raised"), d = idleHex("m-c", "crashed");
  assert.equal((await boardTo(page, [a, b])).ghosts.length, 2, "plan-a and plan-b left");
  await settled(page);
  const inn = await boardTo(page, [a, b, d]);
  assert.ok(inn.cell["m-c"].trace && !inn.cell["m-a"].trace, "only the new hex traces");
  await boardTo(page, [a, b]); await settled(page);
  const kept = await page.evaluate(([s1, s]) => {  // a neighbour changed: the new hex is not redrawn, only kept in place
    window.mc.update(s1);
    const main = document.getElementById("main"), ov0 = main._ov, cell = () => document.querySelector(".cell[data-name='m-c']"), was = cell(), trace = was.querySelector(".trace polygon").getAnimations()[0];
    trace.pause(); trace.currentTime = 100;
    window.mc.update(s);
    const on = trace.playState === "paused" && trace.currentTime === 100 && trace.effect.target.isConnected;
    trace.play();
    return {redrawn: main._ov !== ov0, same: cell() === was, on};
  }, [{...SNAP, pucks: [a, b, d]}, {...SNAP, pucks: [{...a, why: "a reason"}, b, d]}]);
  assert.deepEqual(kept, {redrawn: true, same: true, on: true}, "a refresh mid-trace cut it short");
  assert.deepEqual(await settled(page), CLEAN);
  assert.deepEqual((await boardTo(page, [a, b])).ghosts, [RING]);
  assert.equal(await page.locator("#main .cell").count(), 2, "the leaving hex is off the board at once");
  assert.deepEqual(await settled(page), CLEAN);
  const many = await boardTo(page, [a, b, ...["w", "x", "y", "z"].map((n, i) => idleHex("n-" + n, "raised", {step: n, step_index: i}))]);
  assert.equal(Object.values(many.cell).filter(c => c.trace).length, 0, "four at once fade in, no traces");
  assert.deepEqual(Object.keys(many.cell).filter(n => many.cell[n].fadeIn), ["n-w", "n-x", "n-y", "n-z"]);
  assert.deepEqual(await settled(page), CLEAN);
  assert.deepEqual((await boardTo(page, [a, b])).ghosts, Array(4).fill(FADE), "four leaving at once only fade");
  assert.deepEqual(await settled(page), CLEAN);
});

test("board motion: landing on the shelf flies to the chip; a chip behind +N more gets the ring", async page => {
  const a = idleHex("m-a", "raised"), b = hexPuck("m-b", "working");
  await boardTo(page, [a, b]); await settled(page);
  const done = idleHex("m-b", "done", {mr: {iid: 4, state: "merged"}});
  const fly = await page.evaluate(s => {
    window.mc.update(s);
    const mid = e => { const r = e.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2] };
    const face = document.querySelector("#hexfx > div > .hx"), chip = document.querySelector("#main .shelf .chip"), go = face.getAnimations()[0], from = mid(face);
    const shown = chip.getAnimations().map(a => [a.effect.getTiming().duration, a.effect.getKeyframes()[0].opacity]);
    const end = go.effect.getKeyframes().at(-1).transform, {duration, delay} = go.effect.getTiming();
    go.cancel(); face.style.transform = end;  // where it lands, whatever the clock says
    const at = mid(face), to = mid(chip);
    return {ring: !!document.querySelector("#hexfx .ring"), shown, time: [duration, delay], off: Math.hypot(at[0] - to[0], at[1] - to[1]), went: Math.hypot(from[0] - to[0], from[1] - to[1])};
  }, {...SNAP, pucks: [a, done]});
  assert.ok(!fly.ring && fly.went > 50 && fly.off < 2, `it travels into its chip: ${JSON.stringify(fly)}`);
  assert.deepEqual(fly.time, [320, 0]);
  assert.deepEqual(fly.shown, [[150, "0"]], "the chip fades in under it");
  assert.deepEqual(await settled(page), CLEAN);
  const crowd = Array.from({length: 40}, (_, i) => idleHex("a-long-shelf-name-" + i, "done"));
  await boardTo(page, [a, b, ...crowd]); await settled(page);
  assert.deepEqual((await boardTo(page, [a, ...crowd, done])).ghosts, [RING], "its chip is hidden");
  assert.deepEqual(await settled(page), CLEAN);
});

test("board motion: a promoted hex flips and leads the ripple; another state floods; a step or a resize moves nothing", async page => {
  const set = Array.from({length: 7}, (_, i) => hexPuck("m-" + i, "working", {step: "s" + i}));
  await boardTo(page, set); await settled(page);
  const next = set.map((p, i) => i === 6 ? {...p, state: "needs", agent: {...p.agent, state: "waiting"}} : p);
  const up = await boardTo(page, next), delays = Object.values(up.cell).map(c => c.move).filter(d => d != null);
  assert.ok(up.cell["m-6"].old && !up.cell["m-6"].oldFirst, "needs-you flips: the old face is in front");
  assert.equal(up.cell["m-6"].move, 0, "the promoted hex goes first");
  assert.ok(delays.length > 2 && Math.max(...delays) <= 150 && delays.filter(d => d === 0).length === 1, `the rest follow: ${delays}`);
  assert.deepEqual(await settled(page), CLEAN);
  const crash = next.map((p, i) => i === 6 ? {...p, state: "crashed", agent: {...p.agent, state: "idle"}} : p);
  assert.ok((await boardTo(page, crash)).cell["m-6"].oldFirst, "any other state floods over the old face");
  assert.deepEqual(await settled(page), CLEAN);
  const step = await boardTo(page, crash.map((p, i) => i === 0 ? {...p, step_index: 2} : p));
  assert.ok(Object.values(step.cell).every(c => !c.n), "a step forward redraws in place");
  await page.setViewportSize({width: 1000, height: 700});
  await page.evaluate(() => render());
  assert.equal((await page.evaluate(() => document.getAnimations().filter(a => a.effect.getTiming().iterations === 1 && !(a instanceof CSSAnimation) && !(a instanceof CSSTransition)).length)), 0, "a window resize is instant");
  await page.setViewportSize({width: 1300, height: 900});
});

test("board motion: the current step breathes only while the agent works, and reduced motion only fades", async page => {
  const on = hexPuck("m-a", "working"), off = {...on, agent: {...on.agent, state: "idle"}};
  await boardTo(page, [on, idleHex("m-b", "raised")]); await settled(page);
  assert.equal(await page.$eval(".cell[data-name='m-a'] .step", e => getComputedStyle(e).animationName), "hstep");
  assert.equal(await page.locator(".cell[data-name='m-b'] .step").count(), 0);
  for (const [what, next] of [["same state", off], ["flood", idleHex("m-a", "raised")], ["flip", idleHex("m-a", "needs")]]) {
    await boardTo(page, [on, idleHex("m-b", "raised")]); await settled(page);
    const out = await page.evaluate(s => {
      const loop = document.querySelector(".cell .step").getAnimations()[0];
      loop.pause(); loop.currentTime = 700 + loop.effect.getTiming().delay;  // at its brightest
      window.mc.update(s);
      const e = document.querySelector(".cell .step"), a = e?.getAnimations()[0];
      return e && {from: +a.effect.getKeyframes()[0].opacity, to: +a.effect.getKeyframes()[1].opacity, ms: a.effect.getTiming().duration};
    }, {...SNAP, pucks: [next, idleHex("m-b", "raised")]});
    assert.ok(out && out.from > .95 && out.to === 0 && out.ms === 150, `${what}: the light goes out from where it was: ${JSON.stringify(out)}`);
    assert.deepEqual(await settled(page), CLEAN);
    assert.equal(await page.locator(".cell .step").count(), 0, "the step still breathes after the agent stopped");
  }
  await boardTo(page, [idleHex("m-a", "queued"), idleHex("m-b", "raised")]); await settled(page);
  assert.ok(await page.evaluate(([s1, s2]) => {
    window.mc.update(s1); window.mc.update(s2);
    return !!document.querySelector(".cell[data-name='m-a'] > .hx > .step") && !document.querySelector(".hxold .step");
  }, [on, off].map(p => ({...SNAP, pucks: [p, idleHex("m-b", "raised")]}))), "stopped mid-flood: the light goes out on the new face");
  await settled(page);
  const lost = await boardTo(page, [{...on, step: "error", step_index: null, progress: null}, idleHex("m-b", "raised")]);
  assert.equal(lost.cell["m-a"].step, false, "a step off the lifecycle is no segment");
  await boardTo(page, [off, idleHex("m-b", "raised")]); await settled(page);
  await page.emulateMedia({reducedMotion: "reduce"});
  const calm = await boardTo(page, [on, idleHex("m-b", "crashed"), idleHex("m-c", "raised")]);
  assert.ok(!Object.values(calm.cell).some(c => c.trace), "reduced motion: no trace");
  assert.ok(calm.cell["m-c"].fadeIn && calm.cell["m-b"].oldFades, "reduced motion: a new hex and a new state still fade");
  assert.deepEqual(await page.$eval(".cell[data-name='m-a'] .step", e => [getComputedStyle(e).animationName, getComputedStyle(e).opacity]), ["none", "0.5"]);
  const moving = await page.evaluate(() => document.getAnimations().filter(a => !(a instanceof CSSTransition) && a.effect.getKeyframes().some(k => k.transform && k.transform !== "none")).length);
  assert.equal(moving, 0, "reduced motion: something still moves");
  assert.deepEqual(await settled(page), CLEAN);
  assert.deepEqual((await boardTo(page, [on, idleHex("m-b", "crashed")])).ghosts, [FADE], "reduced motion: a leaving hex still fades");
  assert.deepEqual(await settled(page), CLEAN);
});

test("board motion: a refresh that redraws a hex picks its trace or flip up where it was", async page => {
  const a = idleHex("m-a", "raised"), b = idleHex("m-b", "raised"), work = idleHex("m-b", "crashed");
  const redraw = (first, then) => page.evaluate(async ([s1, s2]) => {  // both updates in one call: the second must land inside the first one's motion
    const cell = () => document.querySelector(".cell[data-name='m-b']");
    window.mc.update(s1);
    const was = cell(), on = was.getAnimations({subtree: true}).filter(a => !(a instanceof CSSAnimation || a instanceof CSSTransition || a === was._mv));
    const end = performance.now() + 5000, far = () => Math.max(...on.map(a => a.currentTime));
    while (!(far() >= 60)) { if (performance.now() > end) throw new Error(`the motion never got under way: ${far()}`); await new Promise(r => setTimeout(r, 5)) }
    window.mc.update(s2);
    const el = cell(), shots = el.getAnimations({subtree: true}).filter(a => !(a instanceof CSSAnimation || a instanceof CSSTransition || a === el._mv));  // its move is its own: that starts again from where the hex is
    return {rebuilt: el !== was, extra: !!el.querySelector(".trace,.hxold"), at: Math.min(...shots.map(a => a.currentTime))};
  }, [{...SNAP, pucks: first}, {...SNAP, pucks: then}]);
  const goesOn = (r, what) => { assert.ok(r.rebuilt, `${what}: the change should rebuild the hex`); assert.ok(r.extra && r.at >= 50, `${what} started over or was lost: ${JSON.stringify(r)}`) };
  await boardTo(page, [a]); await settled(page);
  goesOn(await redraw([a, b], [a, {...b, steward: true}]), "trace");
  assert.deepEqual(await settled(page), CLEAN);
  goesOn(await redraw([a, work], [a, {...work, steward: true}]), "flood");
  assert.deepEqual(await settled(page), CLEAN);
  const ask = idleHex("m-b", "needs");
  goesOn(await redraw([a, ask], [a, {...ask, steward: true}]), "flip");
  assert.deepEqual(await settled(page), CLEAN);
  const twice = await page.evaluate(([s1, s2, s3]) => {  // a flood near its end, then a flip, then a redraw, at once
    const cell = () => document.querySelector(".cell[data-name='m-b']");
    window.mc.update(s1); oneShots(cell()).forEach(a => { a.currentTime = 200 });
    window.mc.update(s2); window.mc.update(s3);
    return cell().querySelector(":scope > .hxold > .hx")?.getAnimations()[0]?.currentTime;
  }, [work, ask, {...ask, steward: true}].map(p => ({...SNAP, pucks: [a, p]})));
  assert.ok(twice < 100, `the flip skipped ahead by the flood before it: ${twice}`);
  assert.deepEqual(await settled(page), CLEAN);
  await page.waitForFunction(() => ![...document.querySelectorAll("#main .cell")].some(e => e._shot), null, {timeout: 5000});  // played: it lets go of the hex it replaced
  await boardTo(page, [a, b]); await settled(page);
  const switched = (on, s1, s2) => page.evaluate(([on, s1, s2]) => {  // reduced motion goes on (or off) between two refreshes
    const real = window.matchMedia, to = v => { window.matchMedia = q => /reduced-motion/.test(q) ? {matches: v} : real.call(window, q) };
    to(!on); window.mc.update(s1);
    to(on); window.mc.update(s2);
    window.matchMedia = real;
    const el = document.querySelector(".cell[data-name='m-b']");
    return {left: el.getAnimations({subtree: true}).filter(a => !(a instanceof CSSAnimation || a instanceof CSSTransition) && a.playState === "running").length, extra: !!el.querySelector(".trace"), shown: +getComputedStyle(el.querySelector(":scope > .hx")).opacity};
  }, [on, {...SNAP, pucks: s1}, {...SNAP, pucks: s2}]);
  const over = {left: 0, extra: false, shown: 1};
  assert.deepEqual(await switched(true, [a, ask], [a, {...ask, steward: true}]), over, "reduced motion: the flip played on in a redrawn hex");
  await boardTo(page, [a, b]); await settled(page);
  assert.deepEqual(await switched(true, [a, ask], [{...a, steward: true}, ask]), over, "reduced motion: the flip played on in a hex kept as it was");
  await boardTo(page, [a]); await settled(page);
  await boardTo(page, [a, b]); await settled(page);
  for (const [what, first, next] of [["flip", ask, b], ["flood", work, b]]) {  // its state changes again in the same refresh
    const turns = await page.evaluate(([s1, s2]) => {
      const real = window.matchMedia;
      window.mc.update(s1);
      window.matchMedia = q => /reduced-motion/.test(q) ? {matches: true} : real.call(window, q);
      window.mc.update(s2);
      window.matchMedia = real;
      return document.querySelector(".cell[data-name='m-b']").getAnimations({subtree: true}).filter(a => a.playState === "running" && !(a instanceof CSSAnimation) && a.effect.getKeyframes().some(k => k.transform && k.transform !== "none")).length;
    }, [first, next].map(p => ({...SNAP, pucks: [a, p]})));
    assert.equal(turns, 0, `reduced motion: the ${what} before it played on in the old face`);
    assert.deepEqual(await settled(page), CLEAN);
  }
  await boardTo(page, [a]); await settled(page);
  assert.deepEqual(await switched(false, [a, b], [a, {...b, steward: true}]), over, "motion back on: a hex that had faded in traced in again");
  assert.deepEqual(await settled(page), CLEAN);
});

test("board motion: two repos' workspaces with one name are two hexes, whatever state each is in", async page => {
  const twin = (repo, state, why) => idleHex("same", state, {path: `/w/${repo}/same`, project: `acme/${repo}`, why});
  for (const states of [["raised", "queued"], ["raised", "raised"]]) for (const why of ["one", "two", "three"]) {
    await boardTo(page, [twin("a", states[0], why), twin("b", states[1], why)]);
    await boardTo(page, [twin("a", states[0], why), twin("b", states[1], why), idleHex("m-" + why)]);  // both hexes unchanged, so reused
    assert.equal(await page.locator("#main .cell[data-name='same'] > .hx").count(), 2, `${states} ${why}: a hex is gone or empty`);
  }
  assert.deepEqual(await settled(page), CLEAN);
});

test("board motion: hexes start from where they stood when the agent strip above pushes the board, and a leaving one keeps its size", async page => {
  const set = Array.from({length: 7}, (_, i) => idleHex("m-" + i, "raised", {step: "s" + i}));
  await boardTo(page, set); await settled(page);
  const jump = await page.evaluate(s => {
    const mids = () => Object.fromEntries([...document.querySelectorAll("#main .cell")].map(e => { const r = e.getBoundingClientRect(); return [e.dataset.name, [r.left + r.width / 2, r.top + r.height / 2]] }));
    const top = () => document.querySelector("#main .fieldwrap").getBoundingClientRect().top;
    const was = mids(), top0 = top();
    window.mc.update(s);
    const now = mids();
    window.mc.update({...s, scanned: 2});  // nothing changed, mid-move
    const clip = getComputedStyle(document.querySelector("#main .fieldwrap")).overflow;
    return {clip, pushed: Math.abs(top() - top0), off: Math.max(...Object.keys(was).map(n => Math.hypot(now[n][0] - was[n][0], now[n][1] - was[n][1])))};
  }, {...SNAP, pucks: set.map((p, i) => i ? p : hexPuck("m-0", "working", {step: "s0"}))});
  assert.ok(jump.pushed > 20, "the fixture must push the board down");
  assert.equal(jump.clip, "visible", "a refresh mid-move cut off the hexes above the board's new top");
  assert.ok(jump.off < 2, `a hex jumped ${jump.off}px before it moved`);
  assert.deepEqual(await settled(page), CLEAN);
  await boardTo(page, set.slice(0, 3)); await settled(page);
  const crowd = Array.from({length: 33}, (_, i) => idleHex("x-" + i, "raised", {step: "x" + i}));
  const sizes = await page.evaluate(([s1, s2]) => {
    window.mc.update(s1);
    const el = document.querySelector(".cell[data-name='m-1']");
    el._mv.pause(); el._mv.currentTime = 0; el._mv.play();
    const was = el.getBoundingClientRect().width, own = el._R * 2;
    window.mc.update(s2);
    return {was, own, ghost: document.querySelector("#hexfx > div").getBoundingClientRect().width};
  }, [{...SNAP, pucks: [...set, ...crowd]}, {...SNAP, pucks: [...set.filter((_, i) => i !== 1), ...crowd]}]);
  assert.ok(sizes.was - sizes.own > 5, `the fixture must shrink the hex: ${JSON.stringify(sizes)}`);
  assert.ok(Math.abs(sizes.ghost - sizes.was) < 1, `the leaving hex changed size: ${JSON.stringify(sizes)}`);
  assert.deepEqual(await settled(page), CLEAN);
  const busy = hexPuck("m-0", "working", {step: "s0"}), few = [busy, ...set.slice(1, 3)];
  await boardTo(page, few); await settled(page);
  const shrunk = await page.evaluate(([s1, s2]) => {  // the agent stops as the board shrinks its hex, then a neighbour is done mid-move
    window.mc.update(s1);
    const step = document.querySelector(".cell[data-name='m-0'] .step"), el = document.querySelector(".cell[data-name='m-1']");
    const s = step.getBoundingClientRect(), hx = step.parentElement.getBoundingClientRect(), light = Math.max(Math.abs(s.width - hx.width), Math.abs(s.height - hx.height));
    el._mv.pause(); el._mv.currentTime = 0; el._mv.play();
    window.mc.update(s2);
    const mid = e => { const r = e.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2] };
    const face = document.querySelector("#hexfx > div > .hx"), chip = document.querySelector("#main .shelf .chip"), go = face.getAnimations()[0], k = face.parentElement.getBoundingClientRect().width / face.offsetWidth;
    const end = go.effect.getKeyframes().at(-1).transform, {duration, delay} = go.effect.getTiming();
    go.cancel(); face.style.transform = end;  // where it lands, whatever the clock says
    const at = mid(face), to = mid(chip);
    return {k, light, time: [duration, delay], off: Math.hypot(at[0] - to[0], at[1] - to[1])};
  }, [{...SNAP, pucks: [{...busy, agent: {...busy.agent, state: "idle"}}, ...few.slice(1), ...crowd]}, {...SNAP, pucks: [{...busy, agent: {...busy.agent, state: "idle"}}, {...few[1], state: "done"}, few[2], ...crowd]}]);
  assert.ok(shrunk.k > 1.05, `the fixture must catch it mid-shrink: ${JSON.stringify(shrunk)}`);
  assert.ok(shrunk.light < 1, `the fading segment kept the old size: ${JSON.stringify(shrunk)}`);
  assert.deepEqual(shrunk.time, [320, 0]);
  assert.ok(shrunk.off < 2, `it missed its chip: ${JSON.stringify(shrunk)}`);
  assert.deepEqual(await settled(page), CLEAN);
});

test("board motion: an open card follows its hex, a flipping hex takes clicks, and a redraw keeps the promoted one on top", async page => {
  const set = Array.from({length: 7}, (_, i) => hexPuck("m-" + i, "working", {step: "s" + i}));
  const needs = (p, why = "") => ({...p, state: "needs", why, agent: {...p.agent, state: "waiting"}});
  await boardTo(page, set); await settled(page);
  await page.hover(".cell[data-name='m-6']");
  await page.waitForSelector("#hcard[data-name='m-6']");
  const at = await page.$eval("#hcard", e => { const r = e.getBoundingClientRect(); return [r.left + r.width / 2, r.top + 12] });
  await page.mouse.move(at[0], at[1]);  // reading the card as its hex is promoted
  assert.ok(await page.$("#hcard[data-name='m-6']:hover"), "the fixture must hold the card open");
  const from = await page.$eval(".cell[data-name='m-6']", e => [e._x, e._y]);
  // promoted, then redrawn while it is still on its way: all in one go, as a card moved out from under the pointer may close
  const [up, again] = await page.evaluate(([s1, s2]) => {
    const look = s => {
      window.mc.update(s);
      const el = document.querySelector(".cell[data-name='m-6']"), f = el.parentElement.getBoundingClientRect(), card = document.getElementById("hcard"), left = parseFloat(card.style.left), x = f.left + el._x;
      return {at: [el._x, el._y], moving: el._mv?.playState === "running", z: +getComputedStyle(el).zIndex, off: Math.min(Math.abs(left - x - el._R - 10), Math.abs(x - el._R - left - card.offsetWidth - 10))};
    };
    return [look(s1), look(s2)];
  }, ["", "another reason"].map(why => ({...SNAP, pucks: set.map((p, i) => i === 6 ? needs(p, why) : p)})));
  assert.notDeepEqual(up.at, from, "the fixture must move the hex");
  assert.ok(up.off < 2, `the card is ${up.off}px off where its hex will stand`);
  assert.ok(again.moving && again.off < 2, `redrawn on its way, the card is ${again.off}px off`);
  assert.deepEqual([up.z, again.z], [4, 4], "a redraw put the promoted hex under the others");
  assert.deepEqual(await settled(page), CLEAN);
  await boardTo(page, set); await settled(page);
  const two = await page.evaluate(([s1, s2]) => {  // a second one promoted while the first is on its way
    window.mc.update(s1);
    window.mc.update(s2);
    return ["m-6", "m-5"].map(n => +getComputedStyle(document.querySelector(`.cell[data-name='${n}']`)).zIndex);
  }, [{...SNAP, pucks: set.map((p, i) => i === 6 ? needs(p) : p)}, {...SNAP, pucks: set.map((p, i) => i >= 5 ? needs(p) : p)}]);
  assert.ok(two[1] > two[0], `the last one promoted is on top: ${two}`);
  assert.deepEqual(await settled(page), CLEAN);
  const row = ["a", "b", "c"].map(n => idleHex("r-" + n, "raised", {step: n}));
  await boardTo(page, row); await settled(page);
  const stay = await page.evaluate(([s1, s2, s3]) => {  // the second is already where it belongs
    window.mc.update(s1);
    const el = n => document.querySelector(`.cell[data-name='r-${n}']`), was = [el("a")._x, el("a")._y];
    const from = el("a")._mv && new DOMMatrix(getComputedStyle(el("a")).transform);
    window.mc.update(s2);
    const z = n => +getComputedStyle(el(n)).zIndex, now = {still: Math.hypot(was[0] + (from ? from.e : 0) - el("a")._x, was[1] + (from ? from.f : 0) - el("a")._y) < 1, a: z("a"), c: z("c")}, first = el("a");
    window.mc.update(s3);
    return {...now, redrawn: el("a") !== first, a2: z("a"), c2: z("c")};
  }, [[row[0], row[1], {...row[2], state: "needs"}], [{...row[0], state: "needs"}, row[1], {...row[2], state: "needs"}], [{...row[0], state: "needs", steward: true}, row[1], {...row[2], state: "needs"}]].map(pucks => ({...SNAP, pucks})));
  assert.ok(stay.still && stay.a > stay.c, `promoted where it stands, it is still on top: ${JSON.stringify(stay)}`);
  assert.ok(stay.redrawn && stay.a2 > stay.c2, `and stays there when redrawn: ${JSON.stringify(stay)}`);
  assert.deepEqual(await settled(page), CLEAN);
  const pair = ["a", "b"].map(n => idleHex("r-" + n, n === "a" ? "queued" : "raised", {step: n}));
  await boardTo(page, pair); await settled(page);
  const waits = await page.evaluate(([s1, s2]) => {  // "b" is promoted in place, then "a" takes its slot
    window.mc.update(s1); window.mc.update(s2);
    return ["a", "b"].map(n => document.querySelector(`.cell[data-name='r-${n}']`)._mv.effect.getTiming().delay);
  }, [[pair[0], {...pair[1], state: "needs"}], pair.map(p => ({...p, state: "needs"}))].map(pucks => ({...SNAP, pucks})));
  assert.deepEqual(waits, [0, 30], "one that stood still waits its turn in the ripple");
  assert.deepEqual(await settled(page), CLEAN);
  await page.mouse.move(5, 5); await page.evaluate(() => hideCard());
  await boardTo(page, [set[0]]); await settled(page);
  const spot = await page.evaluate(s => {  // hold the flip where the old face shows
    window.mc.update(s);
    document.getAnimations().filter(a => !(a instanceof CSSAnimation || a instanceof CSSTransition)).forEach(a => { a.pause(); a.currentTime = 40 });
    const r = document.querySelector(".cell[data-name='m-0']").getBoundingClientRect();
    return [r.left + r.width / 2, r.top + r.height * .3];
  }, {...SNAP, pucks: [needs(set[0])]});
  await page.mouse.click(...spot);
  await page.waitForFunction(() => ui.page?.name === "m-0", null, {timeout: 3000});
});

// The motion from `ms` on, slowed so the pointer gets there in time on any machine; where the hex stands then, and how far it has to go.
const slowly = (page, pucks, ms, name) => page.evaluate(([s, ms, name]) => {
  window.mc.update(s);
  window.shots = document.querySelector("#main .fieldwrap").getAnimations({subtree: true}).filter(a => !(a instanceof CSSAnimation || a instanceof CSSTransition));
  shots.forEach(a => { a.playbackRate = .01; a.currentTime = ms });
  const el = document.querySelector(`#main .cell[data-name='${name}']`), f = el.parentElement.getBoundingClientRect(), r = el.getBoundingClientRect();
  return {x: r.left + r.width / 2, y: r.top + r.height / 2, R: el._R, go: Math.hypot(r.left - f.left - el._x, r.top - f.top - el._y)};
}, [{...SNAP, pucks}, ms, name]);
const stillRuns = page => page.evaluate(() => shots.filter(a => a.playState === "running").length);
const asks = p => ({...p, state: "needs", agent: {...p.agent, state: "waiting"}});

test("board motion: a press holds the moving board still, so its hex gets the click", async page => {
  const set = Array.from({length: 7}, (_, i) => idleHex("m-" + i, "queued", {step: "s" + i}));
  await page.evaluate(() => addEventListener("pointerdown", () => { window.late = shots.some(a => a.pending) }, true));
  const opened = async name => { await page.waitForFunction(n => ui.page?.name === n, name, {timeout: 3000}); await page.keyboard.press("Escape"); await page.waitForFunction(() => !ui.page) };
  await boardTo(page, set); await settled(page);
  const slide = await slowly(page, set.map((p, i) => i === 6 ? asks(p) : p), 0, "m-6");
  assert.ok(slide.go > 1.5 * slide.R, `the fixture must slide the hex off the pointer: ${JSON.stringify(slide)}`);
  await page.mouse.move(slide.x, slide.y); await page.mouse.down();
  assert.equal(await stillRuns(page), 0, "the board moved on under the press");
  assert.equal(await page.evaluate(() => late), false, "the board stopped a frame late");
  await page.mouse.up();
  await opened("m-6");

  await boardTo(page, [set[0]]); await settled(page);
  const flip = await slowly(page, [asks(set[0])], 40, "m-0");
  await page.mouse.move(flip.x + flip.R * .5, flip.y); await page.mouse.down();
  await page.evaluate(() => shots.forEach(a => { if (a.playState === "running") a.currentTime = 131 }));  // what still ran would be edge-on now
  await page.mouse.up();
  await opened("m-0");
});

test("board motion: the board goes on after any end of a press, and a long press doesn't use up a motion", async page => {
  const set = Array.from({length: 7}, (_, i) => idleHex("m-" + i, "queued", {step: "s" + i}));
  await boardTo(page, set); await settled(page);
  await slowly(page, set.map((p, i) => i === 6 ? asks(p) : p), 0, "m-6");
  const gap = await page.evaluate(() => {  // beside the hexes: a press that opens nothing
    const r = document.querySelector("#main .fieldwrap").getBoundingClientRect();
    for (let y = r.top + 2; y < r.bottom; y += 4) for (let x = r.left + 2; x < r.right; x += 4) if (document.elementFromPoint(x, y)?.matches(".fieldwrap")) return [x, y];
  });
  const other = type => page.evaluate(type => {  // a second pointer, or the window
    if (type === "blur") dispatchEvent(new Event(type));
    else document.querySelector(type === "pointerdown" ? "#main .fieldwrap" : "body").dispatchEvent(new PointerEvent(type, {pointerId: 7, button: 0, bubbles: true}));
  }, type);
  const holds = async what => { await page.waitForTimeout(30); assert.equal(await stillRuns(page), 0, what) };
  const goesOn = () => page.waitForFunction(() => shots.length && shots.every(a => a.playState === "running"), null, {timeout: 3000});
  await page.evaluate(() => { document.querySelector("#main .cell[data-name='m-0']").focus(); window.blurs = 0; addEventListener("blur", () => blurs++, {capture: true, once: true}) });
  await page.mouse.move(...gap); await page.mouse.down();
  assert.equal(await page.evaluate(() => blurs), 1, "the fixture must have the press take the focus from a hex");
  await holds("the focus leaving a hex let the board go");
  await other("pointerup"); await holds("another pointer's release let the board go");
  await other("pointerdown"); await page.mouse.up(); await holds("one pointer's release let the board go under the other");
  await other("pointerup"); await goesOn();
  for (const end of ["pointercancel", "blur"]) { await other("pointerdown"); await holds(`${end}: the board moved on under the press`); await other(end); await goesOn(); await other("pointerup") }

  await page.evaluate(() => shots.forEach(a => { a.playbackRate = 1 }));
  assert.deepEqual(await settled(page), CLEAN);
  await boardTo(page, [set[0]]); await settled(page);
  await slowly(page, [asks(set[0])], 40, "m-0");
  await other("pointerdown"); await page.waitForTimeout(400); await other("pointerup"); await goesOn();
  const flip = await page.evaluate(s => {
    const was = document.querySelector(".cell[data-name='m-0']");
    window.mc.update(s);
    const el = document.querySelector(".cell[data-name='m-0']");
    return {rebuilt: el !== was, at: el.querySelector(":scope > .hxold > .hx")?.getAnimations()[0]?.currentTime};
  }, {...SNAP, pucks: [{...asks(set[0]), steward: true}]});
  assert.ok(flip.rebuilt && flip.at >= 40 && flip.at < 60, `redrawn after it, the hex lost the rest of its flip: ${JSON.stringify(flip)}`);
  assert.deepEqual(await settled(page), CLEAN);
});

test("board motion: whoever stands in the promoted hex's slot clears it first, needs-you stays on top, reduced motion hides nothing", async page => {
  const set = Array.from({length: 7}, (_, i) => hexPuck("m-" + i, "working", {step: "s" + i}));
  const needs = p => ({...p, state: "needs", agent: {...p.agent, state: "waiting"}});
  const one = set.map((p, i) => i ? p : needs(p));
  const from = (await boardTo(page, one)).cell; await settled(page);
  const up = await boardTo(page, one.map((p, i) => i === 6 ? needs(p) : p));
  const near = Object.keys(up.cell).filter(n => n !== "m-6" && up.cell[n].move != null).sort((a, b) => up.cell[a].move - up.cell[b].move);
  const d = n => Math.hypot(from[n].at[0] - up.cell["m-6"].at[0], from[n].at[1] - up.cell["m-6"].at[1]);
  assert.ok(near.length > 1 && near.every((n, i) => !i || up.cell[n].move === up.cell[near[i - 1]].move || d(n) >= d(near[i - 1]) - 1), `out of order: ${near.map(n => [n, d(n)])}`);
  const z = Object.fromEntries(Object.entries(up.cell).map(([n, c]) => [n, c.z]));
  assert.ok(z["m-6"] > z["m-0"] && z["m-0"] > z["m-1"], `stacking: ${JSON.stringify(z)}`);
  assert.deepEqual(await settled(page), CLEAN);
  await page.emulateMedia({reducedMotion: "reduce"});
  const calm = await boardTo(page, [...one, idleHex("m-new", "raised")]);
  assert.ok(Object.entries(calm.cell).every(([n, c]) => n === "m-new" || c.opacity === 1), "reduced motion: a hex that only moved went blank");
  assert.deepEqual(await settled(page), CLEAN);
});

test("board motion: a stack rides the ripple", async page => {
  const twin = n => idleHex(n, "raised", {mr: {iid: 77, ref: "!77", state: "opened"}});
  const set = [twin("s-a"), twin("s-b"), twin("s-c"), idleHex("m-a", "raised")];
  const was = (await boardTo(page, set)).fans; await settled(page);
  assert.equal(was.length, 1, "the fixture makes one stack");
  const now = (await boardTo(page, [...set, idleHex("m-n", "needs"), idleHex("m-o", "needs")])).fans;
  assert.notDeepEqual(now[0].at, was[0].at, "the fixture must move the stack");
  assert.equal(now[0].n, 1, "the stack jumped");
  assert.deepEqual(await settled(page), CLEAN);
});

test("working rings spin across Center hexes, legends, and pills, and stop under reduced motion", async page => {
  await page.evaluate(s => window.mc.update(s), {...SNAP, pucks: [{...puck("busy", "Working on fix", "working"), state: "working"}]});
  const anims = await page.evaluate(() => [...document.querySelectorAll('svg[data-icon="working"]')].map(e => getComputedStyle(e).animationName));
  assert.ok(anims.length >= 2 && anims.every(n => n === "spin"), `expected all working rings spinning in Center, got ${anims}`);
  await page.emulateMedia({reducedMotion: "reduce"});
  const reduced = await page.evaluate(() => [...document.querySelectorAll('svg[data-icon="working"]')].map(e => getComputedStyle(e).animationName));
  assert.ok(reduced.length >= 2 && reduced.every(n => n === "none"), `expected all working rings stopped under reduced motion, got ${reduced}`);
});

test("Center command palette: no bar button, ⌘J / ⌘⇧P forwarding, and mc.paletteAction hooks", async page => {
  await page.evaluate(s => window.mc.update(s), SNAP);
  assert.equal(await page.$("#pal-btn"), null, "the top bar still has the ⌘J button");

  await page.keyboard.press("Meta+j");
  await page.keyboard.press("Meta+Shift+p");
  const palPosts = await posts(page, "palette");
  assert.deepEqual(palPosts.map(m => m.mode), ["jump", "actions"], "Center forwards ⌘J and ⌘⇧P to Swift");
  assert.equal(await page.evaluate(() => window.mc.paletteAction("newTask")), false, "the palette's New task… is gone");

  assert.equal(await page.evaluate(() => window.mc.paletteAction("view", "list")), true);
  assert.equal(await page.evaluate(() => ui.view), "list", "paletteAction switches Center to List view");
  assert.equal(await page.evaluate(() => window.mc.paletteAction("view", "overview")), true);
  assert.equal(await page.evaluate(() => ui.view), "overview", "paletteAction switches Center back to Overview");
  assert.equal(await page.evaluate(() => window.mc.paletteAction("openPage", "plan-a")), true);
  assert.equal(await page.evaluate(() => ui.page && ui.page.name), "plan-a", "paletteAction opens workspace page");
  assert.equal(await page.evaluate(() => window.mc.paletteAction("closePage")), true);
  assert.equal(await page.evaluate(() => ui.page), null, "paletteAction closes workspace page");
  assert.equal(await page.evaluate(() => window.mc.paletteAction("unknown")), false);
});

test("Agents view clock uses run_since across waiting redraws, applies host clock skew, and hides clock on idle crashed cards", async page => {
  const { waitEl, localEl, crashText, crashSince, waitEl2 } = await page.evaluate(base => {
    const nowSec = Math.floor(Date.now() / 1000);
    const skewedHostSec = nowSec - 7200; // remote host 2 hours behind local Mac
    const pWait = {...base.pucks[0], name: "clk-wait", path: "/w/clk-wait", _runHost: "devbox",
      agent: {...base.pucks[0].agent, state: "waiting", since: (skewedHostSec - 2) * 1000, run_since: (skewedHostSec - 125) * 1000}};
    const pLocal = {...base.pucks[1], name: "clk-local", path: "/w/clk-local", _runHost: "local",
      agent: {...base.pucks[1].agent, state: "working", since: (nowSec - 65) * 1000, run_since: (nowSec - 65) * 1000}};
    const pCrash = {...base.pucks[1], name: "clk-crash", path: "/w/clk-crash", state: "crashed", _runHost: "devbox",
      agent: {...base.pucks[1].agent, state: "done", since: (skewedHostSec - 1) * 1000, run_since: null}};
    const snap = {
      ts: nowSec, scanned: nowSec, pucks: [pWait, pLocal, pCrash],
      halves: [{host: "devbox", label: "devbox", ts: skewedHostSec, scanned: skewedHostSec},
               {host: "local", label: "Mac", ts: nowSec, scanned: nowSec}],
    };
    ui.only = "agents"; ui.agentsFolded = false; window.mc.update(snap);
    const waitEl = document.querySelector(".acard[data-name='clk-wait'] .el").textContent;
    const localEl = document.querySelector(".acard[data-name='clk-local'] .el").textContent;
    const crashNode = document.querySelector(".acard[data-name='clk-crash'] .el");
    const crashText = crashNode.textContent, crashSince = crashNode.getAttribute("data-since");

    // Even when a.since advances (agy status-bar redraw while waiting) on a fresh host frame, run_since keeps the clock from resetting to 0:00
    const snap2 = JSON.parse(JSON.stringify(snap));
    snap2.halves[0].ts = skewedHostSec + 1;
    snap2.pucks[0].agent.since = (skewedHostSec + 1) * 1000;
    window.mc.update(snap2);
    const waitEl2 = document.querySelector(".acard[data-name='clk-wait'] .el").textContent;
    return { waitEl, localEl, crashText, crashSince, waitEl2 };
  }, SNAP);

  assert.match(waitEl, /^2:0[3-8]$/, `expected ~2:05 using skewed run_since (not 0:02 from redrawing since), got ${waitEl}`);
  assert.match(localEl, /^1:0[3-8]$/, `expected ~1:05 for local host card, got ${localEl}`);
  assert.equal(crashText, "", "idle crashed card does not show a ticking clock");
  assert.equal(crashSince, null, "idle crashed card omits data-since so the 1s timer skips it");
  assert.match(waitEl2, /^2:0[3-8]$/, `waiting card must not reset to 0:00 when since moves, got ${waitEl2}`);
});

test("hostSkewMs ignores stale halves on local ticks, handles deadband/single-host/pruning, and agentSince falls back on falsy run_since", async page => {
  const res = await page.evaluate(base => {
    const realNow = Date.now;
    let fakeNow = 1760000000000;
    Date.now = () => fakeNow;
    try {
      const t0 = Math.floor(fakeNow / 1000);
      const mk = (name, host, agent) => ({...base.pucks[1], name, path: "/w/" + name, _runHost: host,
        agent: {...base.pucks[1].agent, state: "working", ...agent}});
      const pRem = mk("skew-rem", "devbox", {since: (t0 - 60) * 1000, run_since: (t0 - 60) * 1000});
      const pLoc = mk("skew-loc", "local", {since: (t0 - 30) * 1000, run_since: (t0 - 30) * 1000});
      const pProto = mk("skew-proto", "toString", {since: (t0 - 30) * 1000, run_since: (t0 - 30) * 1000});

      // Initial dual-host frame: both hosts in sync (0s skew)
      window.mc.update({
        ts: t0, scanned: t0, pucks: [pRem, pLoc, pProto],
        halves: [{host: "devbox", label: "devbox", ts: t0, scanned: t0}, {host: "local", label: "Mac", ts: t0, scanned: t0}],
      });
      const skewInit = hostSkewMs(puckOf("skew-rem"));
      const skewProto = hostSkewMs(puckOf("skew-proto"));

      // 8s later local emits a tick while devbox half is cached with the same hf.ts: devbox skew must NOT become +8s
      fakeNow += 8000;
      const t1 = Math.floor(fakeNow / 1000);
      window.mc.update({
        ts: t1, scanned: t1, pucks: [pRem, pLoc, pProto],
        halves: [{host: "devbox", label: "devbox", ts: t0, scanned: t0}, {host: "local", label: "Mac", ts: t1, scanned: t1}],
      });
      const skewAfterLocalTick = hostSkewMs(puckOf("skew-rem"));
      const elapsedAfterLocalTick = clock(agentSince(puckOf("skew-rem")));

      // Prune absent host when devbox leaves halves, and clear when !snap.halves
      window.mc.update({
        ts: t1, scanned: t1, pucks: [pLoc],
        halves: [{host: "local", label: "Mac", ts: t1, scanned: t1}],
      });
      const hasDevboxAfterDrop = Object.hasOwn(ui.hostSkew, "devbox");

      // Single-host mode: <3s deadband returns 0; >=3s applies skew; multi-host maps cleared
      window.mc.update({ts: t1 - 2, scanned: t1 - 2, pucks: [{...pRem, _runHost: undefined}]});
      const singleDeadband = hostSkewMs(puckOf("skew-rem"));
      const clearedMulti = Object.keys(ui.hostSkew).length;
      window.mc.update({ts: t1 - 7200, scanned: t1 - 7200, pucks: [{...pRem, _runHost: undefined,
        agent: {...pRem.agent, since: (t1 - 7200 - 90) * 1000, run_since: (t1 - 7200 - 90) * 1000}}]});
      const singleSkewed = hostSkewMs(puckOf("skew-rem"));
      const singleClock = clock(agentSince(puckOf("skew-rem")));

      // agentSince fallback for run_since: 0, "", invalid string, and missing/null both
      const pZero = {...pLoc, _runHost: undefined, agent: {...pLoc.agent, run_since: 0, since: (t1 - 7200 - 90) * 1000}};
      const pEmpty = {...pLoc, _runHost: undefined, agent: {...pLoc.agent, run_since: "", since: (t1 - 7200 - 90) * 1000}};
      const pBad = {...pLoc, _runHost: undefined, agent: {...pLoc.agent, run_since: "invalid", since: (t1 - 7200 - 90) * 1000}};
      const pNone = {...pLoc, _runHost: undefined, agent: {...pLoc.agent, run_since: 0, since: null}};
      return {
        skewInit, skewProto, skewAfterLocalTick, elapsedAfterLocalTick,
        hasDevboxAfterDrop, singleDeadband, clearedMulti, singleSkewed, singleClock,
        fbZero: clock(agentSince(pZero)), fbEmpty: clock(agentSince(pEmpty)),
        fbBad: clock(agentSince(pBad)), fbNone: agentSince(pNone),
      };
    } finally { Date.now = realNow }
  }, SNAP);

  assert.equal(res.skewInit, 0);
  assert.equal(res.skewProto, 0, "prototype property name as _runHost must not leak skew");
  assert.equal(res.skewAfterLocalTick, 0, "stale remote half on local tick must not poison hostSkew");
  assert.equal(res.elapsedAfterLocalTick, "1:08", "remote clock keeps advancing instead of freezing/reversing");
  assert.equal(res.hasDevboxAfterDrop, false, "absent host is pruned from ui.hostSkew");
  assert.equal(res.singleDeadband, 0, "single-host skew under 3s deadband returns 0");
  assert.equal(res.clearedMulti, 0, "single-host update clears ui.hostSkew");
  assert.equal(res.singleSkewed, 7200000);
  assert.equal(res.singleClock, "1:30");
  assert.equal(res.fbZero, "1:30", "run_since: 0 falls back to since");
  assert.equal(res.fbEmpty, "1:30", "run_since: '' falls back to since");
  assert.equal(res.fbBad, "1:30", "invalid run_since string falls back to since");
  assert.equal(res.fbNone, null, "both invalid/null returns null");
});

test("agentPanel ticks while working and omits data-since when idle", async page => {
  await page.evaluate(base => {
    const nowSec = Math.floor(Date.now() / 1000);
    const p = {...base.pucks[1], name: "panel-ws", path: "/w/panel-ws",
      agent: {...base.pucks[1].agent, state: "working", since: (nowSec - 75) * 1000, run_since: (nowSec - 75) * 1000, last: "Running checks"}};
    window.mc.update({...base, ts: nowSec, scanned: nowSec, pucks: [p]});
    openPage("panel-ws");
  }, SNAP);
  const workEl = await page.$eval(".panel .shd .el", el => ({text: el.textContent, since: el.getAttribute("data-since")}));
  assert.match(workEl.text, /^1:1[3-8]$/, `working agentPanel shows elapsed time, got ${workEl.text}`);
  assert.ok(workEl.since, "working agentPanel sets data-since");

  await page.evaluate(base => {
    const nowSec = Math.floor(Date.now() / 1000);
    const p = {...base.pucks[1], name: "panel-ws", path: "/w/panel-ws", state: "quiet",
      agent: {...base.pucks[1].agent, state: "done", since: (nowSec - 75) * 1000, run_since: null, last: "All done"}};
    window.mc.update({...base, ts: nowSec, scanned: nowSec, pucks: [p]});
  }, SNAP);
  const idleEl = await page.$eval(".panel .shd .el", el => ({text: el.textContent, since: el.getAttribute("data-since")}));
  assert.equal(idleEl.text, "", "idle agentPanel hides clock text");
  assert.equal(idleEl.since, null, "idle agentPanel omits data-since");
});

test("skewed host: outWarn avoids post-waiting false stuck and survives skew jitter; outStrip and answerBox stay skew-consistent", async page => {
  const res = await page.evaluate(base => {
    const realNow = Date.now;
    let fakeNow = 1760000000200; // +200ms fractional local clock
    Date.now = () => fakeNow;
    try {
      const localSec = Math.floor(fakeNow / 1000);
      const hostSec = localSec - 7200; // devbox 2h behind local Mac
      const mkSnap = (agent, extra = {}) => ({
        ts: localSec, scanned: localSec,
        pucks: [{...base.pucks[1], name: "skew-ws", path: "/w/skew-ws", _runHost: "devbox", ...extra,
          agent: {...base.pucks[1].agent, ...agent}}],
        halves: [{host: "devbox", label: "devbox", ts: hostSec, scanned: hostSec},
                 {host: "local", label: "Mac", ts: localSec, scanned: localSec}],
      });

      // 1. Post-waiting resume: run_since and last output are 15-20m old, but agent just resumed (a.since = 5s ago) -> NOT stuck
      window.mc.update(mkSnap({state: "working", run_since: (hostSec - 1200) * 1000, since: (hostSec - 5) * 1000}));
      openOut("skew-ws");
      mc.transcript({name: "skew-ws", before: null, more: null, source: "pane", last_output_ts: (hostSec - 900) * 1000,
        entries: [{id: "mc-s1.g0:1", role: "line", text: "Waiting on user", ts: (hostSec - 900) * 1000, kind: "pane"}]});
      const resumeHidden = document.getElementById("aout-warn").hidden;

      // 2. Genuinely stuck (a.since = 15m ago): banner shows with unskewed wid, and survives ±500ms skew jitter after dismiss and for focus
      const rawOutTs = (hostSec - 900) * 1000;
      window.mc.update(mkSnap({state: "working", run_since: (hostSec - 1200) * 1000, since: (hostSec - 900) * 1000}));
      const warnEl = document.getElementById("aout-warn");
      const stuckVisible = !warnEl.hidden;
      const stuckText = warnEl.textContent;
      const stuckWid1 = warnEl.dataset.wid;
      const btn = warnEl.querySelector("button");
      btn.focus();

      // Next host tick 65.5s later (+500ms fractional shift jitters hostSkewMs by ~500ms AND updates 15m -> 16m): wid & focus must stay intact
      fakeNow += 65500;
      const localSec2 = Math.floor(fakeNow / 1000), hostSec2 = localSec2 - 7200;
      window.mc.update({
        ts: localSec2, scanned: localSec2,
        pucks: [{...base.pucks[1], name: "skew-ws", path: "/w/skew-ws", _runHost: "devbox",
          agent: {...base.pucks[1].agent, state: "working", run_since: (hostSec - 1200) * 1000, since: (hostSec - 900) * 1000}}],
        halves: [{host: "devbox", label: "devbox", ts: hostSec2, scanned: hostSec2},
                 {host: "local", label: "Mac", ts: localSec2, scanned: localSec2}],
      });
      const stuckWid2 = warnEl.dataset.wid;
      const focusKept = warnEl.contains(document.activeElement);

      // Dismiss and tick again with different fractional jitter: banner must stay dismissed
      warnEl.querySelector("[aria-label=Dismiss]").click();
      const hiddenAfterDismiss = warnEl.hidden;
      fakeNow += 4700;
      const localSec3 = Math.floor(fakeNow / 1000), hostSec3 = localSec3 - 7200;
      window.mc.update({
        ts: localSec3, scanned: localSec3,
        pucks: [{...base.pucks[1], name: "skew-ws", path: "/w/skew-ws", _runHost: "devbox",
          agent: {...base.pucks[1].agent, state: "working", run_since: (hostSec - 1200) * 1000, since: (hostSec - 900) * 1000}}],
        halves: [{host: "devbox", label: "devbox", ts: hostSec3, scanned: hostSec3},
                 {host: "local", label: "Mac", ts: localSec3, scanned: localSec3}],
      });
      const staysDismissed = warnEl.hidden;

      // 3. outStrip applies hostSkewMs to last_output_ts (3m ago, not 2h ago) and uses Date.now() for duration idle_h (30m ago)
      closeOut(false);
      openOut("skew-ws");
      mc.transcript({name: "skew-ws", before: null, more: null, source: "pane", last_output_ts: (hostSec3 - 180) * 1000,
        entries: [{id: "mc-s1.g0:2", role: "line", text: "Fresh output", ts: (hostSec3 - 180) * 1000, kind: "pane"}]});
      const stripSkewed = document.getElementById("aout-strip").textContent;
      closeOut(false);
      window.mc.update({
        ts: localSec3, scanned: localSec3,
        pucks: [{...base.pucks[1], name: "skew-ws", path: "/w/skew-ws", _runHost: "devbox",
          agent: {...base.pucks[1].agent, state: "idle", idle_h: 0.5, since: null, run_since: null}}],
        halves: [{host: "devbox", label: "devbox", ts: hostSec3, scanned: hostSec3},
                 {host: "local", label: "Mac", ts: localSec3, scanned: localSec3}],
      });
      openOut("skew-ws");
      mc.transcript({name: "skew-ws", before: null, more: null, source: "pane", entries: []});
      const stripIdleH = document.getElementById("aout-strip").textContent;
      closeOut(false);

      // 4. answerBox & sheetSpec apply hostSkewMs to a.since (4m ago, not 2h ago)
      window.mc.update({
        ts: localSec3, scanned: localSec3,
        pucks: [{...base.pucks[0], name: "skew-ws", path: "/w/skew-ws", state: "needs", _runHost: "devbox",
          agent: {...base.pucks[0].agent, state: "waiting", since: (hostSec3 - 240) * 1000, run_since: (hostSec3 - 600) * 1000, last: "Pick one?"}}],
        halves: [{host: "devbox", label: "devbox", ts: hostSec3, scanned: hostSec3},
                 {host: "local", label: "Mac", ts: localSec3, scanned: localSec3}],
      });
      openAnswer("skew-ws");
      const answerEl = document.querySelector(".abox .shd .el")?.textContent || "";
      const spec = sheetSpec();
      return {
        rawOutTs, resumeHidden, stuckVisible, stuckText, stuckWid1, stuckWid2, focusKept,
        hiddenAfterDismiss, staysDismissed, stripSkewed, stripIdleH, answerEl,
        specMins: spec ? JSON.parse(spec.sig)[7] : null,
      };
    } finally { Date.now = realNow }
  }, SNAP);

  assert.equal(res.resumeHidden, true, "resuming after a long wait must not trigger a false stuck banner");
  assert.equal(res.stuckVisible, true);
  assert.match(res.stuckText, /No output for 15m while the agent is working/);
  assert.equal(res.stuckWid1, "stuck:" + res.rawOutTs, "stuck warning id uses unskewed rawLast");
  assert.equal(res.stuckWid2, res.stuckWid1, "stuck warning id stays stable across skew jitter");
  assert.equal(res.focusKept, true, "skew jitter does not tear down #aout-warn or steal focus");
  assert.equal(res.hiddenAfterDismiss, true);
  assert.equal(res.staysDismissed, true, "dismissed stuck banner stays away across skew jitter");
  assert.match(res.stripSkewed, /Last output 3m ago/, `outStrip adjusts host timestamps for skew, got: ${res.stripSkewed}`);
  assert.match(res.stripIdleH, /Last output 30m ago/, `outStrip computes idle_h from local Date.now(), got: ${res.stripIdleH}`);
  assert.equal(res.answerEl, " · 4m ago", `answerBox adjusts waiting duration for host skew, got: ${res.answerEl}`);
  assert.equal(res.specMins, 4, "sheetSpec uses skew-adjusted waiting minutes");
});

test("trust prompt directs user to workspace terminal instead of free-text Answer box", async page => {
  const snap = JSON.parse(JSON.stringify(SNAP));
  snap.pucks[0].state = "needs";
  snap.pucks[0].why = "agent is waiting on a trust prompt: Do you trust the contents of this project?";
  snap.pucks[0].agent = {
    state: "waiting", type: "agy", last: "", since: Date.now() - 5000,
    asking: {agent: "agy", kind: "trust", text: "Do you trust the contents of this project?", cmd: ""},
  };
  await page.evaluate(() => { __posts.length = 0 });  // SNAP's plan-a waited on a plain question: its prefetched ask isn't this one's
  await page.evaluate(s => window.mc.update(s), snap);
  // Agent card opens workspace (not Answer modal)
  assert.equal(await page.textContent(".acard[data-name='plan-a'] .open"), "Open");
  // Hover card shows Open workspace instead of Answer
  await page.hover(".cell[data-dock='plan-a']");
  await page.waitForSelector("#hcard .hacts button");
  const hcBtns = await page.$$eval("#hcard .hacts button", xs => xs.map(x => x.textContent.trim()));
  assert.deepEqual(hcBtns, ["Open workspace"]);
  // List view shows Open workspace instead of Answer
  await page.evaluate(() => { ui.view = "list"; renderMain() });
  assert.equal(await page.textContent(".lrow[data-name='plan-a'] .lbtn"), "Open");
  // Workspace page answerBox shows trust notice and NO free-text reply box or option buttons
  await page.evaluate(() => openPage("plan-a"));
  assert.match(await page.textContent(".needs .abox"), /trust prompt.*Do you trust the contents of this project\?.*workspace terminal/i);
  assert.equal(await page.$("#areply"), null, "trust prompt must not render free-text textarea");
  assert.equal(await page.$(".abox .aopts"), null, "trust prompt must not render option buttons");
  assert.equal((await posts(page, "ask")).length, 0, "known trust prompt does not fire ask RPC");
  // Defense in depth: even if puck lacks asking metadata and ask RPC returns kind="trust", no #areply renders
  const snap2 = JSON.parse(JSON.stringify(SNAP));
  snap2.pucks[0].state = "needs";
  snap2.pucks[0].agent = {state: "waiting", type: "codex", last: "", since: Date.now() - 3000};
  await page.evaluate(s => { closePage(); ui.ask = {}; window.mc.update(s); openAnswer("plan-a") }, snap2);
  await page.evaluate(() => window.mc.asked({name: "plan-a", question: "Trust this folder?", kind: "trust", options: []}));
  assert.match(await page.textContent(".sheet .abox"), /Trust this folder\?.*workspace terminal/i);
  assert.equal(await page.$(".sheet #areply"), null, "ask kind=trust must not render free-text textarea");
  assert.match(await page.getAttribute(".sheet", "aria-label"), /^Trust prompt on /);
  await page.click(".sheet #ahead");  // the sheet has the keys (a click in it), then Enter: its one action, Open workspace, never a sent answer
  await page.keyboard.press("Enter");
  await page.waitForSelector(".sheet", {state: "detached"});
  assert.equal(await page.evaluate(() => ui.page && ui.page.name), "plan-a");
  assert.equal((await posts(page, "answer")).length, 0, "Enter on a trust sheet sends nothing");
});

test("trust prompt: the hex says Open and the list row's Open button leaves its clock room", async page => {
  const snap = JSON.parse(JSON.stringify(SNAP));
  snap.pucks[0].state = "needs";
  snap.pucks[0].agent = {state: "waiting", type: "agy", last: "", since: Date.now() - 5000,
    asking: {agent: "agy", kind: "trust", text: "Do you trust the contents of this project?", cmd: ""}};
  await page.evaluate(s => window.mc.update(s), snap);
  assert.equal(await page.evaluate(() => hexLabel(puckOf("plan-a")).sub), "Open");
  await page.evaluate(() => { window.__rz = new Promise(r => addEventListener("resize", () => setTimeout(r, 61), {once: true})) });  // after the page's own resize re-render (#404): one landing mid-click swaps the row out and the click is lost
  await page.setViewportSize({width: 1200, height: 800}); await page.evaluate(() => window.__rz);
  await page.evaluate(() => { ui.view = "list"; renderMain() });
  const [el, btn] = await Promise.all([".lrow[data-name='plan-a'] .lag .el", ".lrow[data-name='plan-a'] .lbtn"].map(q => page.$eval(q, x => x.getBoundingClientRect().toJSON())));
  assert.ok(el.right <= btn.left, `clock ${el.right} overlaps the button at ${btn.left}`);
  await page.click(".lrow[data-name='plan-a'] .lbtn");
  assert.equal(await page.evaluate(() => ui.page && ui.page.name), "plan-a");
  assert.equal((await posts(page, "answer")).length, 0);
});

for (const merged of [false, true]) {
  test(`native answer probe: trust replaces an open picker on a steady ${merged ? "merged" : "single-host"} stream`, async page => {
    const frame = {...SNAP, rev: "boot:1", pucks: []};
    if (merged) frame.halves = [{host: "local", rev: "boot:1"}, {host: "remote", rev: "other:2"}];
    await page.evaluate(s => { mc.update(s); window.__upd = mc.update }, frame);
    await page.evaluate(p => { window.__probe = p }, SNAP.pucks[0]);
    await page.evaluate(fs.readFileSync(path.join(__dirname, "answer_probe.js"), "utf8"));
    await page.evaluate(s => mc.update(s), frame);
    await page.click(".acard[data-name=plan-a] .open.ans", {timeout: 2000});
    await page.evaluate(() => mc.asked({name: "plan-a", kind: "menu", question: "Pick", options: [{key: "1", label: "A"}, {key: "2", label: "B"}]}));
    await page.evaluate(s => mc.update(s), frame);  // a steady stream tick with the picker open
    assert.ok(await page.locator(".sheet .aopts button").count());
    await page.evaluate(() => {
      __probe.agent = {...__probe.agent, asking: {kind: "trust", text: "Trust this folder?"}};
      mc.update(ui.raw);
    });
    assert.equal(await page.locator(".sheet #atrust").count(), 1);
    assert.equal(await page.locator(".sheet .aopts, .sheet textarea").count(), 0);
    assert.equal((await posts(page, "answer")).length, 0);
  });
}

test("trust prompt: a stale picker gets no keys and the queue offers only Open workspace", async page => {
  // An earlier two-question picker for the same workspace is still in ui.ask when a trust prompt comes up
  const snap = JSON.parse(JSON.stringify(SNAP));
  snap.pucks[0].state = "needs";
  snap.pucks[0].agent = {state: "waiting", type: "claude", last: "Pick", since: Date.now() - 600000};
  await page.evaluate(s => window.mc.update(s), snap);
  await page.evaluate(() => window.mc.asked({name: "plan-a", question: "Pick", kind: "menu", options: [{key: "1", label: "Old A"}, {key: "2", label: "Old B"}],
    questions: [{header: "Q1", question: "First?", options: ["A", "B"]}, {header: "Q2", question: "Second?", options: ["C", "D"]}]}));
  snap.pucks[0].agent = {state: "waiting", type: "claude", last: "", since: Date.now() - 60000,
    asking: {agent: "claude", kind: "trust", text: "Do you trust the files in this folder?", cmd: ""}};
  await page.evaluate(s => window.mc.update(s), snap);
  await page.evaluate(() => { __posts.length = 0; Object.assign(bState(askOf("plan-a")), {step: 2, picks: {0: [0], 1: [0]}}); openAnswer("plan-a"); ui.answerAt = 0 });  // both answered, not sent: ⌘↵ would send it on a question sheet
  await page.click(".sheet #ahead");
  await page.evaluate(() => { ui.answerAt = 0 });
  for (const k of ["1", "ArrowRight", "ArrowRight", "2", "ArrowLeft", "Meta+Enter"]) await page.keyboard.press(k);
  assert.equal((await posts(page, "answer")).length, 0, "digits, arrows and ⌘↵ on a trust sheet send nothing");
  assert.deepEqual(await page.$$eval(".sheet button", xs => xs.filter(x => x.textContent.trim() === "Open workspace").map(x => x.id)), ["atrust"],
    "one Open workspace on a trust sheet: its body's");
  assert.deepEqual(await page.evaluate(() => { const b = askOf("plan-a").b || {}; return [b.step || 0, Object.keys(b.picks || {}).length] }), [2, 2],
    "←/→ never step the stale batch, digits never pick in it");
  await page.keyboard.press("Escape");
  await page.waitForSelector(".sheet", {state: "detached"});
  // The decision queue: the trust item has no reply box and no stale options, only Open workspace, and stays queued
  await page.evaluate(() => dqOpen());
  await page.waitForSelector("#dq .dqsel");
  assert.equal(await page.$("#dq .dqsel #dq-reply"), null, "a trust item has no reply box");
  const btns = await page.$$eval("#dq .dqsel .dqa button", xs => xs.map(x => x.innerText.replace(/\s+/g, " ").trim()));
  assert.ok(btns.length === 1 && /Open workspace/.test(btns[0]), `only Open workspace, got ${JSON.stringify(btns)}`);
  assert.match(await page.textContent("#dq .dqsel"), /trust prompt/);
  assert.doesNotMatch(await page.textContent("#dq .dqft"), /reply/, "the footer offers no R reply on a trust item");
  await page.keyboard.press("1");
  assert.equal(await page.evaluate(() => ui.page && ui.page.name), "plan-a");
  assert.equal((await posts(page, "answer")).length, 0);
  assert.ok(await page.evaluate(() => dqItems().some(i => i.key === "w:plan-a")), "the trust item stays in the queue");
  // A trust verdict known only from the ask reply ends with that wait: the agent's next question gets its reply box back
  await page.evaluate(() => { closePage(); dqClose() });
  snap.pucks[0].agent = {state: "waiting", type: "codex", last: "", since: Date.now() - 30000};
  await page.evaluate(s => { ui.ask = {}; window.mc.update(s); openAnswer("plan-a") }, snap);
  await page.evaluate(() => window.mc.asked({name: "plan-a", question: "Trust this folder?", kind: "trust", options: []}));
  assert.ok(await page.evaluate(() => trustSheet(puckOf("plan-a"))));
  await page.keyboard.press("Escape");
  snap.pucks[0].agent = {state: "waiting", type: "codex", last: "Which file?", since: Date.now() - 1000};
  await page.evaluate(s => { __posts.length = 0; window.mc.update(s) }, snap);
  assert.equal(await page.evaluate(() => trustSheet(puckOf("plan-a"))), false, "a cached trust reply doesn't outlive its wait");
  await page.evaluate(() => dqOpen());
  await page.waitForSelector("#dq .dqsel #dq-reply");
  assert.match(await page.textContent("#dq .dqft"), /reply/, "a question's item keeps its R reply hint");
});

test("decision queue: a ping answer that didn't send comes back to the queue after close and reopen", async page => {
  const q = [{id: "qfail", text: "srv-ws: Keep them?", options: ["Keep them", "Drop them"], ws: [], ts: 1, ping: true}];
  await page.evaluate(q => { window.mc.bell(1, false, []); window.mc.decisions({pings: q, approvals: []}) }, q);  // Core.decisions: workspace-free pings too
  await page.evaluate(() => dqOpen());
  await page.waitForSelector("#dq .dqsel");
  assert.match(await page.textContent("#dq .dqsel"), /Keep them\?/);
  await page.keyboard.press("1");  // Keep them: answered from the queue, so it leaves it
  assert.equal(await page.evaluate(() => dqItems().some(i => i.key === "q:qfail")), false, "an answered ping leaves the queue");
  const st = state => ({id: "qfail", ws: [], q: q[0].text, text: "Keep them", options: q[0].options, state, why: "the server didn't answer (exit 255)"});
  await page.evaluate(([a, q]) => { window.mc.answerState(a); window.mc.decisions({pings: q, approvals: []}) }, [st("failed"), q]);  // Core.answerBack: it waits again
  await page.keyboard.press("Escape");
  await page.evaluate(() => dqOpen());
  await page.waitForSelector("#dq .dqsel");
  assert.ok(await page.evaluate(() => dqItems().some(i => i.key === "q:qfail")), "a failed answer's ping is back in the queue");
  assert.match(await page.textContent("#dq .dqsel"), /Keep them\?/);
  // a stale one was closed where it was asked: it stays out
  await page.keyboard.press("1");
  await page.evaluate(([a, q]) => { window.mc.answerState(a); window.mc.decisions({pings: q, approvals: []}) }, [st("stale"), q]);
  assert.equal(await page.evaluate(() => dqItems().some(i => i.key === "q:qfail")), false, "a stale answer's ping doesn't come back");
  assert.deepEqual(page._errs || [], []);
});

test("stream rev: a frame with the same rev keeps the board; a restarted stream's first frame (counter back at 1) renders", async page => {
  const title = () => page.textContent(".acard[data-name='plan-b'] .at b");
  const snap = JSON.parse(JSON.stringify(SNAP));
  await page.evaluate(s => window.mc.update(s), {...snap, rev: "a1.f0:1"});
  assert.match(await title(), /Beta/);
  snap.pucks[1].goal = "Gamma";
  await page.evaluate(s => window.mc.update(s), {...snap, rev: "a1.f0:1"});
  assert.match(await title(), /Beta/, "the same rev from the same stream is the same board: no render");
  await page.evaluate(s => window.mc.update(s), {...snap, rev: "b2.f9:1"});
  assert.match(await title(), /Gamma/, "a new stream process's rev 1 is a new signature");
});

test("tryout's Increase Contrast shot sets the page's real Increase Contrast tokens; its plain shot after drops them", async page => {
  const {execFileSync} = require("child_process");
  const KEYS = ["--ds-fg-muted", "--ds-border-subtle", "--ds-border-default", "--ds-ring"];
  const look = (theme, contrast) => execFileSync("python3", ["-c", "import sys; sys.path.insert(0, sys.argv[1]); import tryout; "
    + "print(tryout._shot_state_js(sys.argv[2], sys.argv[3] == '1'))", path.join(__dirname, "../scripts"), theme, contrast ? "1" : "0"], {encoding: "utf8"});
  const read = () => page.evaluate(K => { const cs = getComputedStyle(document.documentElement); return K.map(k => cs.getPropertyValue(k).trim()) }, KEYS);
  for (const sys of ["light", "dark"]) for (const theme of ["light", "dark"]) {
    const at = `system ${sys}, theme ${theme}`;
    await page.emulateMedia({colorScheme: sys, contrast: "more"});
    assert.equal(await page.evaluate(look(theme, false)), -1, at + ": a plain shot on a Mac with Increase Contrast on is flagged");
    const real = await read();
    await page.emulateMedia({colorScheme: sys, contrast: "no-preference"});
    assert.equal(await page.evaluate(look(theme, false)), 0, at);
    const plain = await read();
    assert.notDeepEqual(plain, real, at + ": Increase Contrast changes these tokens");
    assert.ok(await page.evaluate(look(theme, true)) > 0, at);
    assert.deepEqual(await read(), real, at + ": the copied rules give the real setting's values");
    await page.evaluate(look(theme, false));
    assert.deepEqual(await read(), plain, at + ": the next plain shot drops the copy");
  }
});

test("relaunch state: saveState + mc.restoreState restore view, list scroll, selection, open workspace/tab, diff position & notes, and fall back quietly on gone targets", async page => {
  const b = page.context().browser();
  const w1 = await b.newPage({viewport: {width: 1200, height: 800}});
  const w2 = await b.newPage({viewport: {width: 1200, height: 800}});
  try {
    for (const p of [w1, w2]) {
      await p.addInitScript(() => {
        window.__posts = [];
        window.webkit = {messageHandlers: {mc: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}};
      });
    }
    await w1.goto(PAGE + "?win=main");
    await w1.evaluate(s => window.mc.update(s), SNAP);
    await w2.goto(PAGE + "?win=l1:2");
    await w2.evaluate(s => window.mc.update(s), SNAP);
    await w1.click("#bar .seg button[data-view=list]");
    await w2.evaluate(() => mc.paletteAction("view", "fullsend"));
    assert.equal(await w1.evaluate(() => localStorage.getItem("view")), "list", "main keeps its view key");
    assert.equal(await w2.evaluate(() => localStorage.getItem("w:l1:2:view")), "fullsend", "L1 scopes its view key");
    // L1 goes to Runway from its Overview, and the quit loses its localStorage: the way back down is its own, not the main window's List
    await w2.click("#bar .seg button[data-view=overview]");
    await w2.evaluate(() => { mc.floor("runway"); mc.flushState() });
    const savedRunway = (await posts(w2, "saveState")).at(-1).state;
    assert.equal(savedRunway.seg, "overview", "dash-state records the way back down from Runway");
    // Both scoped keys lost, or only seg lost (while view stayed "runway"): real Swift startup order (mode -> restoreState -> update)
    for (const drop of [["w:l1:2:view", "w:l1:2:seg"], ["w:l1:2:seg"]]) {
      await w2.evaluate(keys => {
        for (const k of keys) localStorage.removeItem(k);
        if (!keys.includes("w:l1:2:view")) localStorage.setItem("w:l1:2:view", "runway");
        localStorage.setItem("view", "list"); localStorage.setItem("seg", "list");
      }, drop);  // the app's windows share one store; these pages don't
      await w2.reload();
      await w2.evaluate(({st, s}) => { mc.mode({}); mc.restoreState(st); mc.update(s) }, {st: savedRunway, s: SNAP});
      assert.equal(await w2.evaluate(() => ui.view), "runway");
      await w2.evaluate(() => mc.floor("greenlight"));
      assert.equal(await w2.evaluate(() => ui.view), "overview", "down from Runway to its own Overview (" + drop.join("+") + ")");
      assert.equal(await w2.getAttribute("#bar .seg button[data-view=overview]", "aria-pressed"), "true");
    }
    // A corrupt/hand-edited seg must not overwrite a valid way down: "runway" traps the window in Runway, an unknown one opens no view
    for (const seg of ["runway", "nowhere"]) {
      await w2.reload();
      await w2.evaluate(({st, s}) => { mc.mode({}); mc.restoreState(st); mc.update(s) }, {st: {...savedRunway, seg}, s: SNAP});
      assert.equal(await w2.evaluate(() => ui.view), "runway");
      await w2.evaluate(() => mc.floor("greenlight"));
      assert.equal(await w2.evaluate(() => ui.view), "overview", `corrupt seg: ${seg} does not trap Runway window`);
    }

    const bigSnap = {...SNAP, pucks: Array.from({length: 30}, (_, i) => puck(`ws-${i}`, `Goal ${i}`, i % 2 ? "working" : "idle"))};
    await w1.evaluate(s => window.mc.update(s), bigSnap);
    await w1.evaluate(() => { document.getElementById("main").scrollTop = 260; document.getElementById("main").dispatchEvent(new Event("scroll")) });
    await w1.locator(".list .lrow[data-name='ws-5']").focus();
    await w1.evaluate(() => { ui.listBy = "step"; ui.agentsFolded = true; mc.flushState() });
    const savedList = (await posts(w1, "saveState")).at(-1)?.state;
    assert.ok(savedList && savedList.view === "list" && savedList.sel === "ws-5" && savedList.scroll.main >= 200, JSON.stringify(savedList));

    const r1 = await b.newPage({viewport: {width: 1200, height: 800}});
    const r1Errs = []; r1.on("pageerror", e => r1Errs.push(e.message));
    try {
      await r1.addInitScript(() => {
        window.__posts = [];
        window.webkit = {messageHandlers: {mc: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}};
      });
      await r1.goto(PAGE + "?win=main");
      await r1.evaluate(({st, s}) => { window.mc.restoreState(st); window.mc.update(s) }, {st: savedList, s: bigSnap});
      await r1.waitForTimeout(50);
      assert.equal(await r1.evaluate(() => ui.view), "list");
      assert.deepEqual(await r1.evaluate(() => [ui.listBy, ui.agentsFolded]), ["step", true], "the list's grouping and the folded Agents strip, with localStorage lost");
      assert.ok(await r1.evaluate(() => document.getElementById("main").scrollTop) >= 200, "list scroll restored");
      assert.equal(await r1.evaluate(() => ringNow() || lastRinged), "ws-5", "list selection restored");
      assert.deepEqual(r1Errs, []);
    } finally { await r1.close() }

    await w1.click(".list .lrow[data-name='ws-2']");
    await w1.click("#wp-tab-diff");
    const diffReq = (await posts(w1, "tree")).filter(m => m.op === "diff").at(-1).req;
    const diffPayload = {
      op: "diff", req: diffReq, path: "/w/ws-2", mode: "branch", head: "a".repeat(40), base: "main", comparison: "cmp-1", cut: false,
      files: [["a.py", "2", "0"]], status: ["M"],
      patch: "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,1 +1,3 @@\n x = 1\n+y = 2\n+z = 3\n",
    };
    await w1.evaluate(o => mc.tree(o), diffPayload);
    await w1.click(".dl[data-at='2']");
    await w1.fill(".dn textarea", "Check edge case");
    await w1.evaluate(() => mc.flushState());
    const savedDiff = (await posts(w1, "saveState")).at(-1)?.state;
    assert.equal(savedDiff.page?.name, "ws-2");
    assert.equal(savedDiff.page?.tab, "diff");

    const r2 = await b.newPage({viewport: {width: 1200, height: 800}});
    const r2Errs = []; r2.on("pageerror", e => r2Errs.push(e.message));
    try {
      await r2.addInitScript(() => {
        window.__posts = [];
        window.webkit = {messageHandlers: {mc: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}};
      });
      await r2.goto(PAGE + "?win=main");
      await r2.evaluate(({st, s}) => { window.mc.restoreState(st); window.mc.update(s) }, {st: savedDiff, s: bigSnap});
      assert.equal(await r2.evaluate(() => ui.page?.name), "ws-2", "workspace page reopened");
      assert.equal(await r2.evaluate(() => ui.page?.tab), "diff", "Diff tab restored");
      const req2 = (await posts(r2, "tree")).filter(m => m.op === "diff").at(-1).req;
      await r2.evaluate(o => mc.tree(o), {...diffPayload, req: req2});
      assert.equal(await r2.locator(".dn textarea").inputValue(), "Check edge case", "draft diff note restored");
      assert.deepEqual(r2Errs, []);
    } finally { await r2.close() }

    const r3 = await b.newPage({viewport: {width: 1200, height: 800}});
    const r3Errs = []; r3.on("pageerror", e => r3Errs.push(e.message));
    try {
      await r3.addInitScript(() => {
        window.__posts = [];
        window.webkit = {messageHandlers: {mc: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}};
      });
      await r3.goto(PAGE + "?win=main");
      await r3.evaluate(({st, s}) => { window.mc.restoreState(st); window.mc.update(s) }, {
        st: {...savedDiff, page: {name: "deleted-ws", key: "gone", host: "gone-host", tab: "diff"}, dq: {open: true, sel: "gone"}},
        s: {...SNAP, pucks: [puck("plan-b", "Beta", "working")]},
      });
      assert.equal(await r3.evaluate(() => ui.page), null, "deleted workspace page falls back quietly");
      assert.equal(await r3.evaluate(() => ui.dq.open), false, "empty queue does not reopen");
      assert.deepEqual(r3Errs, []);
    } finally { await r3.close() }
    // 5. Dual-host partial first snapshot holds pending page restore until target host reports
    const r4 = await b.newPage({viewport: {width: 1200, height: 800}});
    const r4Errs = []; r4.on("pageerror", e => r4Errs.push(e.message));
    try {
      await r4.addInitScript(() => {
        window.__posts = [];
        window.webkit = {messageHandlers: {mc: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}};
      });
      await r4.goto(PAGE + "?win=main");
      const remotePuck = {...puck("remote-ws", "Remote task", "working"), _runHost: "devbox"};
      const localPuck = {...puck("local-ws", "Local task", "working"), _runHost: "local"};
      await r4.evaluate(({st, s1, s2}) => {
        window.mc.restoreState(st);
        window.mc.update(s1);
        window.__afterFirst = ui.page ? ui.page.name : null;
        window.mc.update(s2);
      }, {
        st: {v: 1, view: "overview", page: {name: "remote-ws", host: "devbox", tab: "overview"}},
        s1: {ts: 1, scanned: 1, halves: [{host: "local", rev: "l:1"}], pucks: [localPuck]},
        s2: {ts: 2, scanned: 2, halves: [{host: "local", rev: "l:1"}, {host: "devbox", rev: "d:1"}], pucks: [localPuck, remotePuck]},
      });
      assert.equal(await r4.evaluate(() => window.__afterFirst), null, "first partial snapshot waits for remote host");
      assert.equal(await r4.evaluate(() => ui.page?.name), "remote-ws", "restored page opens once target host arrives");
      assert.deepEqual(r4Errs, []);
    } finally { await r4.close() }
  } finally {
    await w1.close(); await w2.close();
  }
});

test("hover card disables stage action buttons and suppresses stuck UI when any live pane is active, and refreshes open card on snapshot update", async page => {
  const base = {
    ...puck("agy-live", "Fix agy flicker", "done"),
    state: "raised",
    owner: "agent",
    step: "ci_green",
    mr: {iid: 77, ref: "#77", title: "Fix agy flicker", state: "opened", pipeline: "failed", target_branch: "main"},
    moves: [{kind: "ci", repo: "greenlight", prompt: "Fix CI", jobs: ["test-py"]}],
    attempts: {count: 1, same_sha: 1, stuck: true, step: "ci_green", reason: "Tried 1× · 2 uncommitted files"},
  };
  await page.evaluate(s => mc.update(s), {...SNAP, pucks: [base]});
  await page.hover(".cell[data-name='agy-live']");
  await page.waitForSelector("#hcard");
  // Initially idle + stuck -> shows stuck Ask Chief UI
  assert.equal(await page.locator("#hcard .mv.stuck").count(), 1, "idle stuck puck shows stuck card");
  assert.match(await page.textContent("#hcard .mv.stuck"), /Tried 1×/);

  // Live snapshot arrives with a sibling active pane (any_active: true) while card is still open -> refreshes in place
  const withActive = {...base, state: "working", agent: {...base.agent, state: "done", any_active: true, active_panes: 1}};
  await page.evaluate(s => mc.update(s), {...SNAP, pucks: [withActive]});
  assert.equal(await page.locator("#hcard .mv.stuck").count(), 0, "stuck UI suppressed when any live pane is active");
  assert.equal(await page.locator("#hcard .mv .go").isDisabled(), true, "stage action button disabled while live pane is active");
  assert.match(await page.textContent("#hcard .mv .go small"), /Unlocks when the agent stops/);

  // Also suppressed when agent is settling or waiting
  const waitingPuck = {...base, agent: {...base.agent, state: "waiting", any_active: true, active_panes: 1}};
  await page.evaluate(s => mc.update(s), {...SNAP, pucks: [waitingPuck]});
  assert.equal(await page.locator("#hcard .mv.stuck").count(), 0, "stuck UI suppressed while pane is waiting");
  assert.equal(await page.locator("#hcard .mv .go").isDisabled(), true, "stage action button disabled while pane is waiting");
});

test("cleanup-skipped merged puck stays on Done shelf and shows page callout", async page => {
  const merged = {
    name: "oss-phase-1", path: "/r/oss-phase-1", project: "cbarraford/greenlight", repo: "greenlight",
    goal: "OSS phase 1", state: "done", why: "goal reached", step: "done", owner: "done",
    agent: {state: "done", type: "agy", last: ""},
    mr: {iid: 740, ref: "#740", title: "OSS phase 1", state: "merged", target_branch: "main"},
    cleanup_skip: {code: "local_commits", reason: "MR #740 merged, but local commits aren't in the MR head or any remote", commits: ["827f40b9 follow-up tweak"]},
  };
  await page.evaluate(s => {
    mc.bell(1, false, [{id: "q-clean", text: "Finished workspaces cleanup.py won't delete", options: [], ws: ["oss-phase-1"], kind: "cleanup"}]);
    mc.update(s);
  }, {...SNAP, pucks: [merged]});
  assert.equal(await page.locator(".cell[data-name='oss-phase-1']").count(), 0, "cleanup ping does not lift merged puck onto active hex field");
  const chip = page.locator(".shelf .chip").first();
  assert.match(await chip.textContent(), /merged · local commits/);
  await chip.click();
  await page.waitForSelector("#wp-cskip");
  const box = await page.textContent("#wp-cskip");
  assert.match(box, /Cleanup skipped/);
  assert.match(box, /827f40b9 follow-up tweak/);
  assert.match(box, /Inspect diff/);
  assert.match(box, /Discard & remove/);
});

test("full send confidence dial: detents, slider keyboard control, YOLO indicator, persistence and error rollback (#743)", async page => {
  // Visible even when Full send has zero workspaces
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, {ts: 1, scanned: 1, pucks: [puck("plan-a", "Alpha", "working")]});
  assert.ok(await page.isVisible("#fs-dial"), "dial should render on empty Full send view too");
  assert.equal(await page.getAttribute("#fs-dial", "data-zone"), "balanced");
  assert.equal(await page.textContent("#fs-conf-badge"), "75%");
  assert.match(await page.textContent("#fs-conf-desc"), /75%/);
  assert.equal(await page.evaluate(() => document.getElementById("fs-dial").classList.contains("yolo")), false);

  // Switch to a populated Full send snapshot
  await page.evaluate(s => mc.update(s), fsSnap({full_send: {model: "claude-opus-5-5", effort: "high", label: "Opus 5.5 · high", min_confidence: 0.75, zone: "balanced", yolo: false}}));
  assert.equal(await page.getAttribute("#fs-conf-z-balanced", "aria-pressed"), "true");

  // Click Bold detent -> posts confidence command, updates live summary and badge
  await page.click("#fs-conf-z-bold");
  let sent = await posts(page, "fullsend");
  assert.equal(sent.length, 1);
  assert.deepEqual({cmd: sent[0].cmd, op: sent[0].op, value: sent[0].value}, {cmd: "fullsend", op: "confidence", value: 0.5});
  assert.equal(await page.getAttribute("#fs-dial", "data-zone"), "bold");
  assert.equal(await page.textContent("#fs-conf-badge"), "50%");
  assert.match(await page.textContent("#fs-conf-desc"), /50%/);
  await page.evaluate(seq => mc.fullsendConf({ok: true, min_confidence: 0.5, zone: "bold", yolo: false, seq}), sent[0].seq);
  assert.equal(await page.getAttribute("#fs-conf-z-bold", "aria-pressed"), "true");

  // Keyboard ArrowRight on range slider turns dial all the way to YOLO mode
  await page.focus("#fs-conf-dial");
  await page.keyboard.press("ArrowRight");
  sent = await posts(page, "fullsend");
  assert.equal(sent.length, 2);
  assert.deepEqual({cmd: sent[1].cmd, op: sent[1].op, value: sent[1].value}, {cmd: "fullsend", op: "confidence", value: 0});
  assert.equal(await page.evaluate(() => document.getElementById("fs-dial").classList.contains("yolo")), true, "YOLO class missing");
  assert.equal(await page.getAttribute("#fs-dial", "data-zone"), "yolo");
  assert.match(await page.textContent("#fs-conf-badge"), /YOLO · 0%/);
  assert.match(await page.textContent("#fs-conf-desc"), /No confidence pauses.*safety guards/i);
  await page.evaluate(seq => mc.fullsendConf({ok: true, min_confidence: 0, zone: "yolo", yolo: true, seq}), sent[1].seq);

  // Snapshot reload keeps YOLO persisted
  await page.evaluate(s => mc.update(s), fsSnap({ts: 5, full_send: {model: "claude-opus-5-5", effort: "high", label: "Opus 5.5 · high", min_confidence: 0, zone: "yolo", yolo: true}}));
  assert.equal(await page.evaluate(() => document.getElementById("fs-dial").classList.contains("yolo")), true);
  assert.equal(await page.getAttribute("#fs-conf-z-yolo", "aria-pressed"), "true");

  // Save failure shows error toast and rolls dial back to last persisted setting (YOLO)
  await page.click("#fs-conf-z-cautious");
  sent = await posts(page, "fullsend");
  assert.equal(sent.at(-1).value, 0.9);
  assert.equal(await page.getAttribute("#fs-dial", "data-zone"), "cautious");
  await page.evaluate(seq => mc.fullsendConf({ok: false, error: "config.json read-only", seq}), sent.at(-1).seq);
  assert.match(await page.textContent(".toast"), /Confidence dial didn't save.*read-only/);
  assert.equal(await page.getAttribute("#fs-dial", "data-zone"), "yolo", "failed save did not revert dial");
  await page.click(".toast button[aria-label='Dismiss']");

  // Hand-edited custom threshold in config.json displays exact percentage (and tiny > 0 shows <1%)
  await page.evaluate(s => mc.update(s), fsSnap({ts: 6, full_send: {model: "claude-opus-5-5", effort: "high", label: "Opus 5.5 · high", min_confidence: 0.65, zone: "balanced", yolo: false}}));
  assert.equal(await page.getAttribute("#fs-dial", "data-zone"), "balanced");
  assert.equal(await page.textContent("#fs-conf-badge"), "65%");
  await page.evaluate(s => mc.update(s), fsSnap({ts: 7, full_send: {model: "claude-opus-5-5", effort: "high", label: "Opus 5.5 · high", min_confidence: 0.001, zone: "bold", yolo: false}}));
  assert.equal(await page.getAttribute("#fs-dial", "data-zone"), "bold");
  assert.equal(await page.textContent("#fs-conf-badge"), "<1%");
  assert.match(await page.textContent("#fs-conf-desc"), /Proceeds above 0%/);

  // Out-of-order seq replies, heartbeat non-clear, in-flight stream frame hold, multi-window superseding, and TTL expiry
  await page.evaluate(s => mc.update(s), fsSnap({ts: 8, full_send: {model: "claude-opus-5-5", effort: "high", label: "Opus 5.5 · high", min_confidence: 0.75, zone: "balanced", yolo: false}}));
  await page.click("#fs-conf-z-bold");
  await page.click("#fs-conf-z-yolo");
  sent = await posts(page, "fullsend");
  const [seqBold, seqYolo] = sent.slice(-2).map(m => m.seq);
  // Newer YOLO reply arrives first, then a heartbeat, then a stale pre-save snapshot, then stale seqBold: dial stays YOLO!
  await page.evaluate(seq => mc.fullsendConf({ok: true, min_confidence: 0, zone: "yolo", yolo: true, seq, gen: 2}), seqYolo);
  await page.evaluate(() => mc.heartbeat({ts: 9}));
  await page.evaluate(s => mc.update(s), fsSnap({ts: 9, full_send: {model: "claude-opus-5-5", effort: "high", label: "Opus 5.5 · high", min_confidence: 0.75, zone: "balanced", yolo: false}}));
  assert.equal(await page.getAttribute("#fs-dial", "data-zone"), "yolo", "heartbeat + in-flight pre-save snapshot snapped dial back");
  await page.evaluate(seq => mc.fullsendConf({ok: true, min_confidence: 0.5, zone: "bold", yolo: false, seq, gen: 1}), seqBold);
  assert.equal(await page.getAttribute("#fs-dial", "data-zone"), "yolo", "stale out-of-order seq overwrote newer YOLO");
  // Multi-window superseding: local unacked click (saved: false) is cleanly unlocked by authoritative peer broadcast (higher gen, no seq)
  await page.click("#fs-conf-z-bold");
  await page.evaluate(() => mc.fullsendConf({ok: true, min_confidence: 0.9, zone: "cautious", yolo: false, gen: 3}));
  assert.equal(await page.getAttribute("#fs-dial", "data-zone"), "cautious", "peer broadcast failed to unlock superseded window");
  // Bounded TTL with string rev + heartbeats: external CLI edit arrives within 15s hold, then heartbeat after >15s expires hold and syncs dial in place
  await page.evaluate(s => mc.update(s), fsSnap({ts: 10, rev: "boot:2", full_send: {model: "claude-opus-5-5", effort: "high", label: "Opus 5.5 · high", min_confidence: 0.65, zone: "balanced", yolo: false}}));
  assert.equal(await page.getAttribute("#fs-dial", "data-zone"), "cautious", "external edit within 15s still held until grace window expires");
  await page.evaluate(() => mc.heartbeat({ts: 10.5}));
  assert.equal(await page.getAttribute("#fs-dial", "data-zone"), "cautious", "heartbeat within 15s must not clear hold");
  await page.evaluate(() => { ui.fsConfPending.at = Date.now() - 20000; mc.heartbeat({ts: 11}) });
  assert.equal(await page.getAttribute("#fs-dial", "data-zone"), "balanced", "heartbeat after >15s did not expire pending hold");
  assert.equal(await page.textContent("#fs-conf-badge"), "65%", "heartbeat TTL expiry did not sync dial DOM on unchanged rev");
  // Same-gen fallback broadcast followed by error reply keeps confirmed fallback hold; empty rollback clears unacked optimistic hold
  await page.click("#fs-conf-z-yolo");
  const seqErr = (await posts(page, "fullsend")).at(-1).seq;
  await page.evaluate(seq => {
    mc.fullsendConf({ok: true, min_confidence: 0.5, zone: "bold", yolo: false, gen: 4});
    mc.fullsendConf({ok: false, error: "ssh failed", seq, gen: 4});
  }, seqErr);
  assert.equal(await page.getAttribute("#fs-dial", "data-zone"), "bold");
  assert.equal(await page.evaluate(() => ui.fsConfPending?.saved === true && ui.fsConfPending?.val === 0.5), true, "same-gen error wiped confirmed fallback hold");
  await page.click("#fs-conf-z-yolo");
  await page.evaluate(() => mc.fullsendConf({ok: true, gen: 5}));
  assert.equal(await page.evaluate(() => ui.fsConfPending), null, "empty rollback locked failed optimistic value");
  await page.evaluate(s => mc.update(s), fsSnap({ts: 11.5, rev: "boot:3", full_send: {model: "claude-opus-5-5", effort: "high", label: "Opus 5.5 · high", min_confidence: 0.65, zone: "balanced", yolo: false}}));
  assert.equal(await page.textContent("#fs-conf-badge"), "65%");

  // Real pointer drag-and-return on custom 0.65 posts 0 saves and preserves 65%
  const beforeDragN = (await posts(page, "fullsend")).length;
  const rBox = await page.locator("#fs-conf-dial").boundingBox();
  const yMid = rBox.y + rBox.height / 2;
  const xBal = rBox.x + rBox.width * (1 / 3), xYolo = rBox.x + rBox.width - 2;
  await page.mouse.move(xBal, yMid);
  await page.mouse.down();
  await page.mouse.move(xYolo, yMid, {steps: 4});
  await page.mouse.move(xBal, yMid, {steps: 4});
  await page.mouse.up();
  await page.waitForTimeout(30);
  assert.equal((await posts(page, "fullsend")).length, beforeDragN, "drag-and-return on custom 0.65 unexpectedly saved");
  assert.equal(await page.textContent("#fs-conf-badge"), "65%", "drag-and-return clobbered custom 65%");
  assert.equal(await page.evaluate(() => ui.fsConfDrag), null, "drag-and-return left ui.fsConfDrag stuck");

  // Real pointer drag from Balanced to YOLO commits ONCE (no pointerup+change double-post)
  await page.mouse.move(xBal, yMid);
  await page.mouse.down();
  await page.mouse.move(xYolo, yMid, {steps: 5});
  await page.mouse.up();
  await page.waitForTimeout(30);
  const afterDrag = await posts(page, "fullsend");
  assert.equal(afterDrag.length, beforeDragN + 1, "real pointer drag double-posted save RPC");
  assert.equal(afterDrag.at(-1).value, 0);
  await page.evaluate(seq => mc.fullsendConf({ok: true, min_confidence: 0, zone: "yolo", yolo: true, seq, gen: 6}), afterDrag.at(-1).seq);
  await page.evaluate(s => mc.update(s), fsSnap({ts: 12, full_send: {model: "claude-opus-5-5", effort: "high", label: "Opus 5.5 · high", min_confidence: 0, zone: "yolo", yolo: true}}));

  // Cancelled drag (pointercancel) reverts without saving; mid-drag DOM rebuild clears ui.fsConfDrag
  const beforeCancelN = (await posts(page, "fullsend")).length;
  await page.evaluate(() => {
    const r = document.getElementById("fs-conf-dial");
    r.value = "0"; r.dispatchEvent(new Event("input", {bubbles: true}));
    r.dispatchEvent(new Event("pointercancel", {bubbles: true}));
  });
  assert.equal((await posts(page, "fullsend")).length, beforeCancelN, "pointercancel committed cancelled drag");
  assert.equal(await page.getAttribute("#fs-dial", "data-zone"), "yolo");
  assert.equal(await page.evaluate(() => ui.fsConfDrag), null);
  await page.evaluate(() => {
    const r = document.getElementById("fs-conf-dial");
    r.value = "0"; r.dispatchEvent(new Event("input", {bubbles: true}));
  });
  await page.evaluate(s => { s.pucks[2].why = "CI updated mid-drag"; s.pucks[2].sig += ":drag"; mc.update(s) }, fsSnap({ts: 12, full_send: {model: "claude-opus-5-5", effort: "high", label: "Opus 5.5 · high", min_confidence: 0, zone: "yolo", yolo: true}}));
  assert.equal(await page.evaluate(() => ui.fsConfDrag), null, "mid-drag DOM rebuild left ui.fsConfDrag stuck");
  assert.equal(await page.getAttribute("#fs-dial", "data-zone"), "yolo");
});

test("full send confidence dial: explainability popover, Escape/outside-click close, and 480px layout in light and dark (#743)", async page => {
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, fsSnap({full_send: {model: "claude-opus-5-5", effort: "high", label: "Opus 5.5 · high", min_confidence: 0.65, zone: "balanced", yolo: false}}));
  await page.click(".fsrow[data-fs='plan-c']");
  assert.equal(await page.evaluate(() => ui.fsSel), "plan-c");

  // Info button opens explainability popover with all 4 zones, custom indicator, and YOLO boundaries
  await page.click("#fs-conf-info");
  assert.equal(await page.getAttribute("#fs-conf-info", "aria-expanded"), "true");
  assert.ok(await page.isVisible("#fs-conf-pop"));
  const popText = await page.textContent("#fs-conf-pop");
  assert.match(popText, /orchestrator\.min_confidence/);
  assert.match(popText, /Cautious.*Balanced.*Bold.*YOLO/s);
  assert.match(popText, /65% \(custom\)/);
  assert.match(popText, /Always stops, even in YOLO/);
  assert.match(popText, /Human gates:.*sign-offs.*held merges/i);

  // While popover is open, '?' and '/' do not bleed through to shortcuts sheet or search box
  await page.keyboard.press("?");
  assert.equal(await page.locator(".kdlg").count(), 0, "'?' opened shortcuts sheet behind open confidence popover");
  await page.keyboard.press("/");
  assert.notEqual(await page.evaluate(() => document.activeElement?.id), "q", "'/' stole focus to search behind open popover");

  // Snapshot refresh updates popover in place without losing focus on close button
  await page.focus("#fs-conf-pop-close");
  await page.evaluate(s => mc.update(s), fsSnap({ts: 5, full_send: {model: "claude-opus-5-5", effort: "high", label: "Opus 5.5 · high", min_confidence: 0, zone: "yolo", yolo: true}}));
  assert.equal(await page.evaluate(() => document.activeElement?.id), "fs-conf-pop-close", "snapshot refresh dropped focus inside popover");
  assert.equal(await page.locator("#fs-conf-pop li[data-zone=yolo].cur").count(), 1, "popover highlight did not update in place");

  // Escape closes popover and restores focus to info button WITHOUT clearing selected row
  await page.keyboard.press("Escape");
  assert.equal(await page.locator("#fs-conf-pop").count(), 0);
  assert.equal(await page.getAttribute("#fs-conf-info", "aria-expanded"), "false");
  assert.equal(await page.evaluate(() => document.activeElement.id), "fs-conf-info");
  assert.equal(await page.evaluate(() => ui.fsSel), "plan-c", "Esc on popover cleared selected workspace");

  // Selected zone button keeps a visible focus-visible ring when keyboard focused (Tab skips buttons on macOS WebKit without Full Keyboard Access)
  await page.focus("#fs-conf-dial");
  await page.keyboard.press("ArrowLeft"); await page.keyboard.press("ArrowRight");
  await page.focus("#fs-conf-z-yolo");
  const yoloFocus = await page.$eval("#fs-conf-z-yolo", el => ({active: document.activeElement === el, fv: el.matches(":focus-visible"), shadow: getComputedStyle(el).boxShadow}));
  assert.ok(yoloFocus.active, "YOLO zone button was not focused");
  if (ENGINE === "chromium" || yoloFocus.fv) assert.notEqual(yoloFocus.shadow, "none", `selected YOLO zone button lost its focus-visible ring: ${JSON.stringify(yoloFocus)}`);

  // Outside click closes popover
  await page.click("#fs-conf-info");
  assert.ok(await page.isVisible("#fs-conf-pop"));
  await page.click(".fshead h2");
  assert.equal(await page.locator("#fs-conf-pop").count(), 0);

  // CI 1024x642 split-window dashboard viewport (584x642 -> 508x570 .fsv): dial stays single-row (32px), zero overflow, and #fs-grip drags -60 then -40 reach h0+60 and h0+100
  const yoloConf = {model: "claude-opus-5-5", effort: "high", label: "Opus 5.5 · high", min_confidence: 0, zone: "yolo", yolo: true};
  await resizeTo(page, 584, 642);
  let fsTs = 10;
  for (const [label, fsConf] of [
    ["balanced", {model: "claude-opus-5-5", effort: "high", label: "Opus 5.5 · high", min_confidence: 0.75, zone: "balanced", yolo: false}],
    ["yolo", yoloConf],
  ]) {
    await page.evaluate(s => { fsGripReset(); mc.update(s) }, fsSnap({ts: fsTs++, full_send: fsConf}));
    const d0 = await page.evaluate(() => {
      const dial = document.getElementById("fs-dial"), log = document.querySelector(".fslog");
      return {h0: log.offsetHeight, dialH: Math.round(dial.getBoundingClientRect().height), overflow: dial.scrollWidth > dial.clientWidth + 1};
    });
    assert.ok(d0.dialH <= 34 && !d0.overflow, `584x642 ${label} dial wrapped or overflowed: ${JSON.stringify(d0)}`);
    for (const [dy, want] of [[-60, d0.h0 + 60], [-40, d0.h0 + 100]]) {
      const g = await page.locator("#fs-grip").boundingBox();
      const gx = g.x + g.width / 2, gy = g.y + g.height / 2;
      await page.mouse.move(gx, gy); await page.mouse.down(); await page.mouse.move(gx, gy + dy, {steps: 4}); await page.mouse.up();
      const got = await page.evaluate(() => document.querySelector(".fslog").offsetHeight);
      assert.ok(Math.abs(got - want) <= 1, `584x642 ${label} drag ${dy}: expected ${want}, got ${got}`);
    }
  }
  await page.evaluate(() => fsGripReset());

  // Zero horizontal overflow or badge/info collision across every container breakpoint (YOLO active, normal + widened glyphs)
  for (const wideFont of [false, true]) {
    await page.evaluate(on => {
      const v = on ? "0.4px" : "";
      for (const el of document.querySelectorAll("#fs-dial, #fs-dial button")) el.style.letterSpacing = v;
    }, wideFont);
    for (const w of [480, 569, 570, 584, 714, 715, 804, 805, 1003, 1004, 1300]) {
      await resizeTo(page, w, 642);
      const ov = await page.evaluate(() => {
        const dial = document.getElementById("fs-dial"), sum = dial.querySelector(".fsdial-sum");
        const dr = dial.getBoundingClientRect(), br = document.getElementById("fs-conf-badge").getBoundingClientRect(), ir = document.getElementById("fs-conf-info").getBoundingClientRect();
        const sameRow = Math.abs(br.top - ir.top) < br.height;
        return {
          w: innerWidth, sw: dial.scrollWidth, cw: dial.clientWidth,
          sumSw: sum.scrollWidth, sumCw: sum.clientWidth,
          inView: dr.left >= 0 && dr.right <= innerWidth + 1,
          noOverlap: !sameRow || br.right <= ir.left + 0.5,
        };
      });
      assert.ok(ov.sw <= ov.cw + 1 && ov.sumSw <= ov.sumCw + 1 && ov.inView && ov.noOverlap,
        `YOLO dial collision/overflow at ${w}px (wideFont=${wideFont}): ${JSON.stringify(ov)}`);
    }
  }
  await page.evaluate(() => {
    for (const el of document.querySelectorAll("#fs-dial, #fs-dial button")) el.style.letterSpacing = "";
  });

  // Narrow 480px layout in both light and dark modes (YOLO active): zero horizontal overflow and popover stays inside viewport
  await resizeTo(page, 480, 640);
  for (const app of ["light", "dark"]) {
    await page.evaluate(a => document.documentElement.setAttribute("data-appearance", a), app);
    await page.click("#fs-conf-info");
    const fit = await page.evaluate(() => {
      const dial = document.getElementById("fs-dial"), pop = document.getElementById("fs-conf-pop"), btn = document.getElementById("fs-conf-info");
      const dr = dial.getBoundingClientRect(), pr = pop.getBoundingClientRect(), br = btn.getBoundingClientRect();
      return {
        dialScroll: dial.scrollWidth <= dial.clientWidth + 1,
        dialIn: dr.left >= 0 && dr.right <= innerWidth + 1,
        popIn: pr.left >= 8 && pr.right <= innerWidth - 8 && pr.top >= br.bottom && pr.bottom <= innerHeight - 8,
      };
    });
    assert.deepEqual(fit, {dialScroll: true, dialIn: true, popIn: true}, `480px ${app} overflow: ${JSON.stringify(fit)}`);
    await page.keyboard.press("Escape");
  }

  // Leaving Full send closes the popover cleanly
  await page.click("#fs-conf-info");
  assert.ok(await page.isVisible("#fs-conf-pop"));
  await page.click("#bar .seg button[data-view=overview]");
  assert.equal(await page.locator("#fs-conf-pop").count(), 0);
});

test("#650 Center top bar: All clear until, round pending, banner waiting with reason, and clicks", async page => {
  await page.setViewportSize({width: 1280, height: 800});
  const s = structuredClone(SNAP);
  const p1 = structuredClone(s.pucks[0]);
  Object.assign(p1, {name: "work-a", path: "/wt/work-a", state: "working", why: "running tests", agent: {type: "claude", state: "working"}});
  const p2 = structuredClone(s.pucks[0]);
  Object.assign(p2, {name: "work-b", path: "/wt/work-b", state: "working", why: "fixing lint", agent: {type: "codex", state: "working"}});
  s.pucks = [p1, p2];
  await page.evaluate(snap => mc.update(snap), s);

  // 1. Clear state: non-button status text with working count and budget tooltip
  await page.evaluate(() => mc.decisions({
    pings: [], approvals: [], busy: false, claude: true,
    desk: {nextRound: "16:30", budgetLeft: 3, budgetTotal: 3, awayUntil: null, quiet: false},
  }));
  const clearLine = page.locator(".bar .deskline[data-state=clear]");
  assert.equal(await clearLine.count(), 1, "clear deskline rendered");
  assert.equal(await clearLine.evaluate(el => el.tagName), "SPAN", "clear state is non-interactive");
  assert.equal((await clearLine.textContent()).trim(), "All clear until 16:30 · 2 working");
  assert.match(await clearLine.getAttribute("title"), /3 of 3 urgent interrupts left today/);

  // 2. Round pending state (Desk-policy + budget-deferred pings): neutral button opens Decision Queue
  const now = Math.floor(Date.now() / 1000);
  await page.evaluate(ts => mc.decisions({
    pings: [
      {id: "p-desk-1", text: "work-a: review verdict?\nOptions: Approve | Hold", options: ["Approve", "Hold"], ts, ws: ["work-a"], ping: true, delivery: "desk", kind: "review-verdict"},
      {id: "p-bud-2", text: "work-b: watch check?\nOptions: Go | Stop", options: ["Go", "Stop"], ts: ts + 5, ws: ["work-b"], ping: true, delivery: "banner", deferredToRound: true, kind: "watch"},
    ],
    approvals: [], busy: false, claude: true,
    desk: {nextRound: "12:30", budgetLeft: 0, budgetTotal: 3, awayUntil: null, quiet: false},
  }), now);
  const roundBtn = page.locator(".bar button.deskline[data-state=round]");
  assert.equal(await roundBtn.count(), 1, "round deskline button rendered");
  assert.equal((await roundBtn.textContent()).trim(), "2 decisions in the 12:30 round");
  assert.match(await roundBtn.getAttribute("title"), /Daily interrupt budget used \(3\/3\)/);
  await roundBtn.click();
  assert.equal(await page.locator("#dq").count(), 1, "clicking round status opens Decision Queue");
  await page.keyboard.press("Escape");
  assert.equal(await page.locator("#dq").count(), 0);

  // 3. Banner waiting state: highlighted button shows reason, click selects that item in Decision Queue with bannerReason
  await page.evaluate(ts => mc.decisions({
    pings: [
      {id: "p-desk-1", text: "work-a: review verdict?\nOptions: Approve | Hold", options: ["Approve", "Hold"], ts, ws: ["work-a"], ping: true, delivery: "desk", kind: "review-verdict"},
      {id: "p-ci-1", text: "CI outage on main?\nOptions: Pause | Retry", options: ["Pause", "Retry"], ts: ts + 10, ws: [], ping: true, delivery: "banner", kind: "ci-outage",
       bannerReason: "Couldn’t wait: CI outage (always interrupts)", bannerShortReason: "CI outage"},
    ],
    approvals: [], busy: false, claude: true,
    desk: {nextRound: "16:30", budgetLeft: 0, budgetTotal: 3, awayUntil: null, quiet: false},
  }), now);
  const bannerBtn = page.locator(".bar button.deskline[data-state=banner]");
  assert.equal(await bannerBtn.count(), 1, "banner deskline button rendered");
  assert.equal((await bannerBtn.textContent()).trim(), "Needs you · CI outage");
  assert.equal(await bannerBtn.getAttribute("title"), "Couldn’t wait: CI outage (always interrupts)");
  const btnHeight = await bannerBtn.evaluate(el => el.getBoundingClientRect().height);
  assert.ok(btnHeight >= 24, `deskline button hit target must be >= 24px (got ${btnHeight})`);
  await bannerBtn.click();
  assert.equal(await page.locator("#dq").count(), 1, "clicking banner status opens Decision Queue");
  assert.equal(await page.evaluate(() => ui.dq.sel), "q:p-ci-1", "banner item selected in Decision Queue");
  assert.equal((await page.locator("#dq [data-banner-reason=true]").textContent()).trim(), "Couldn’t wait: CI outage (always interrupts)");
  await page.keyboard.press("Escape");

  // 3b. Active Desk round (frozen batch): newly arrived urgent banner still surfaces via dqLive(),
  //     and cleared round with settled > 0 shows settled count while settled == 0 falls back to clear (never stale pr.n).
  await page.evaluate(ts => {
    mc.decisions({
      pings: [{id: "p-desk-1", text: "work-a: review verdict?\nOptions: Approve | Hold", options: ["Approve", "Hold"], ts, ws: ["work-a"], ping: true, delivery: "desk", kind: "review-verdict"}],
      approvals: [], busy: false, claude: true,
      round: {slot: "2026-12-17 12:30", settled: 3},
      desk: {nextRound: "16:30", budgetLeft: 2, budgetTotal: 3, awayUntil: null, quiet: false},
    });
    mc.round({slot: "2026-12-17 12:30", settled: 3});
    mc.decisions({
      pings: [
        {id: "p-desk-1", text: "work-a: review verdict?\nOptions: Approve | Hold", options: ["Approve", "Hold"], ts, ws: ["work-a"], ping: true, delivery: "desk", kind: "review-verdict"},
        {id: "p-mid-ci", text: "Mid-round CI outage?\nOptions: Pause | Retry", options: ["Pause", "Retry"], ts: ts + 20, ws: [], ping: true, delivery: "banner", kind: "ci-outage",
         bannerReason: "Couldn’t wait: CI outage (always interrupts)", bannerShortReason: "CI outage"},
      ],
      approvals: [], busy: false, claude: true,
      round: {slot: "2026-12-17 12:30", settled: 3},
      desk: {nextRound: "16:30", budgetLeft: 2, budgetTotal: 3, awayUntil: null, quiet: false},
    });
  }, now);
  assert.equal((await page.locator(".bar button.deskline[data-state=banner]").textContent()).trim(), "Needs you · CI outage",
    "urgent banner arriving mid-round surfaces in top bar via dqLive()");
  await page.keyboard.press("Escape");
  await page.evaluate(() => mc.decisions({
    pings: [], approvals: [], busy: false, claude: true,
    round: {slot: "2026-12-17 12:30", settled: 3},
    desk: {nextRound: "16:30", budgetLeft: 2, budgetTotal: 3, awayUntil: null, quiet: false},
  }));
  assert.equal((await page.locator(".bar button.deskline[data-state=round]").textContent()).trim(), "12:30 round · 3 settled without you");
  await page.evaluate(() => mc.decisions({
    pings: [], approvals: [], busy: false, claude: true,
    round: {slot: "2026-12-17 12:30", settled: 0},
    desk: {nextRound: "16:30", budgetLeft: 2, budgetTotal: 3, awayUntil: null, quiet: false},
  }));
  assert.equal((await page.locator(".bar .deskline[data-state=clear]").textContent()).trim(), "All clear until 16:30 · 2 working");

  // 4. Icon .ic class, status color preservation on hover (light & dark), and narrow-width non-shrinking under truncation
  await page.evaluate(ts => mc.decisions({
    pings: [
      {id: "p-auto-fail", text: "Nightly automation failed\nOptions: Retry | Skip", options: ["Retry", "Skip"], ts: ts + 30, ws: [], ping: true, delivery: "banner", kind: "automation-failed",
       bannerReason: "Couldn’t wait for 16:30: automation failed (1/3 today)", bannerShortReason: "automation failed"},
    ],
    approvals: [], busy: false, claude: true,
    desk: {nextRound: "16:30", budgetLeft: 2, budgetTotal: 3, awayUntil: null, quiet: false},
  }), now);
  await page.mouse.move(0, 0);
  for (const look of ["light", "dark"]) {
    await page.evaluate(l => { document.documentElement.dataset.appearance = l }, look);
    const bBtn = page.locator(".bar button.deskline[data-state=banner]");
    const restColors = await bBtn.evaluate(el => {
      const svg = el.querySelector("svg");
      return {hasIc: !!svg && svg.classList.contains("ic"), btn: getComputedStyle(el).color, svg: svg ? getComputedStyle(svg).color : ""};
    });
    assert.equal(restColors.hasIc, true, `banner icon has .ic class (${look})`);
    assert.equal(restColors.svg, restColors.btn, `banner icon matches status fg at rest (${look})`);
    await bBtn.hover();
    const hoverColors = await bBtn.evaluate(el => {
      const svg = el.querySelector("svg.ic");
      return {btn: getComputedStyle(el).color, svg: svg ? getComputedStyle(svg).color : ""};
    });
    assert.notEqual(hoverColors.btn, restColors.btn, `banner label shifts to default fg on hover (${look})`);
    assert.equal(hoverColors.svg, restColors.svg, `banner icon keeps amber status fg on hover (${look})`);
    await page.mouse.move(0, 0);
  }
  await page.evaluate(() => { delete document.documentElement.dataset.appearance });

  for (const width of [760, 640, 583, 561]) {
    await page.setViewportSize({width, height: 700});
    const iconGeom = await page.evaluate(() => {
      const bar = document.getElementById("bar");
      const line = bar.querySelector(".deskline[data-state=banner]");
      const svg = line && line.querySelector("svg.ic");
      const dlt = line && line.querySelector(".dlt");
      const seg = bar.querySelector(".seg");
      const search = bar.querySelector(".qwrap .search");
      const dqbtn = bar.querySelector(".dqbtn");
      const r = svg ? svg.getBoundingClientRect() : null;
      const lr = line ? line.getBoundingClientRect() : null;
      const sr = seg ? seg.getBoundingClientRect() : null;
      const qr = search ? search.getBoundingClientRect() : null;
      const dr = dqbtn ? dqbtn.getBoundingClientRect() : null;
      return {
        hasIc: !!svg,
        w: r ? r.width : 0,
        h: r ? r.height : 0,
        lineW: lr ? lr.width : 0,
        lineRight: lr ? lr.right : 0,
        segLeft: sr ? sr.left : 0,
        searchRight: qr ? qr.right : 0,
        dqbtnLeft: dr ? dr.left : 0,
        barScroll: bar.scrollWidth,
        barClient: bar.clientWidth,
        dltScroll: dlt ? dlt.scrollWidth : 0,
        dltClient: dlt ? dlt.clientWidth : 0,
      };
    });
    assert.equal(iconGeom.hasIc, true, `banner svg.ic rendered at ${width}px`);
    assert.ok(iconGeom.w >= 11.9 && iconGeom.h >= 11.9, `banner svg.ic never squashes under truncation at ${width}px: ${JSON.stringify(iconGeom)}`);
    assert.ok(iconGeom.lineW >= 40, `banner deskline stays visible and clickable at ${width}px: ${JSON.stringify(iconGeom)}`);
    assert.ok(iconGeom.lineRight <= iconGeom.segLeft + 0.5, `banner deskline never overlaps .seg at ${width}px: ${JSON.stringify(iconGeom)}`);
    assert.ok(iconGeom.searchRight <= iconGeom.dqbtnLeft + 0.5, `search input never crowds .dqbtn at ${width}px: ${JSON.stringify(iconGeom)}`);
    assert.ok(iconGeom.barScroll <= iconGeom.barClient + 1, `bar never overflows at ${width}px: ${JSON.stringify(iconGeom)}`);
    if (width <= 640) assert.ok(iconGeom.dltScroll > iconGeom.dltClient, `label actually truncates at ${width}px: ${JSON.stringify(iconGeom)}`);
    if (width === 583) {
      // Real click at 583px (1024px window with 440px docked chat) opens Decision Queue with the banner reason visible
      await page.locator(".bar button.deskline[data-state=banner]").click();
      await page.waitForSelector("#dq");
      assert.equal((await page.locator("#dq [data-banner-reason=true]").textContent()).trim(), "Couldn’t wait for 16:30: automation failed (1/3 today)");
      await page.keyboard.press("Escape");
      await page.waitForSelector("#dq", {state: "detached"});
    }
  }
  await page.setViewportSize({width: 640, height: 700});

  // Also verify round and clear state icons keep .ic class, token-distinct colors, and >=12px width at 640px
  await page.evaluate(ts => mc.decisions({
    pings: [{id: "p-desk-2", text: "work-a: review verdict?\nOptions: Approve | Hold", options: ["Approve", "Hold"], ts, ws: ["work-a"], ping: true, delivery: "desk", kind: "review-verdict"}],
    approvals: [], busy: false, claude: true,
    desk: {nextRound: "12:30", budgetLeft: 3, budgetTotal: 3, awayUntil: null, quiet: false},
  }), now);
  const roundGeom = await page.evaluate(() => {
    const line = document.querySelector(".bar button.deskline[data-state=round]");
    const svg = line && line.querySelector("svg.ic");
    const r = svg ? svg.getBoundingClientRect() : null;
    return {hasIc: !!svg, w: r ? r.width : 0, h: r ? r.height : 0, btnColor: line ? getComputedStyle(line).color : "", svgColor: svg ? getComputedStyle(svg).color : ""};
  });
  assert.equal(roundGeom.hasIc, true, "round deskline svg has .ic class");
  assert.ok(roundGeom.w >= 11.9 && roundGeom.h >= 11.9, `round svg.ic never squashes at 640px: ${JSON.stringify(roundGeom)}`);
  assert.notEqual(roundGeom.svgColor, roundGeom.btnColor, "round icon uses muted fg distinct from default label");

  await page.evaluate(() => mc.decisions({
    pings: [], approvals: [], busy: false, claude: true,
    desk: {nextRound: "16:30", budgetLeft: 3, budgetTotal: 3, awayUntil: null, quiet: false},
  }));
  const clearGeom = await page.evaluate(() => {
    const line = document.querySelector(".bar .deskline[data-state=clear]");
    const svg = line && line.querySelector("svg.ic");
    const r = svg ? svg.getBoundingClientRect() : null;
    return {hasIc: !!svg, w: r ? r.width : 0, h: r ? r.height : 0, lineColor: line ? getComputedStyle(line).color : "", svgColor: svg ? getComputedStyle(svg).color : ""};
  });
  assert.equal(clearGeom.hasIc, true, "clear deskline svg has .ic class");
  assert.ok(clearGeom.w >= 11.9 && clearGeom.h >= 11.9, `clear svg.ic never squashes at 640px: ${JSON.stringify(clearGeom)}`);
  assert.notEqual(clearGeom.svgColor, clearGeom.lineColor, "clear icon uses faint fg distinct from muted label");

  // 5. Responsive check at 900px, 641px, 600px, 583px, 561px (deskwrap visible, no overlap even with worst-case two-digit badges), and 560px/480px (deskwrap hidden cleanly)
  const badged = structuredClone(s);
  badged.pucks = Array.from({length: 12}, (_, i) => ({...puck(`need-${i}`, `Need ${i}`, "waiting"), full_send: true}));
  await page.evaluate(snap => mc.update(snap), badged);
  const badges = await page.evaluate(() => ({
    title: (document.querySelector(".bar .title i.count")?.textContent || "").trim(),
    fs: (document.querySelector("#fsbox .fsgc.asks")?.textContent || "").trim(),
    tasksTab: !!document.querySelector(".bar .seg button[data-view=tasks]"),
  }));
  assert.deepEqual(badges, {title: "12", fs: "12", tasksTab: false}, `worst-case badges must render without a tasks tab: ${JSON.stringify(badges)}`);
  for (const width of [900, 641, 600, 583, 561, 560, 480]) {
    await page.setViewportSize({width, height: 700});
    const geom = await page.evaluate(() => {
      const bar = document.getElementById("bar");
      const title = bar.querySelector(".title");
      const dw = bar.querySelector(".deskwrap");
      const dl = bar.querySelector(".deskline");
      const seg = bar.querySelector(".seg");
      const qwrap = bar.querySelector(".qwrap");
      const search = bar.querySelector(".qwrap .search");
      const dqbtn = bar.querySelector(".dqbtn");
      const dlr = dl ? dl.getBoundingClientRect() : null;
      const sr = seg ? seg.getBoundingClientRect() : null;
      const qwr = qwrap ? qwrap.getBoundingClientRect() : null;
      const qr = search ? search.getBoundingClientRect() : null;
      const dr = dqbtn ? dqbtn.getBoundingClientRect() : null;
      return {
        barScroll: bar.scrollWidth, barClient: bar.clientWidth,
        titleRect: title.getBoundingClientRect().width,
        deskHidden: getComputedStyle(dw).display === "none",
        deskRight: dlr ? dlr.right : 0, deskW: dlr ? dlr.width : 0,
        segLeft: sr ? sr.left : 0,
        qwrapRight: qwr ? qwr.right : 0,
        searchRight: qr ? qr.right : 0,
        dqbtnLeft: dr ? dr.left : 0,
      };
    });
    assert.ok(geom.barScroll <= geom.barClient + 1, `bar overflow at ${width}px: ${JSON.stringify(geom)}`);
    assert.ok(geom.titleRect > 40, `title intact at ${width}px`);
    assert.ok(geom.searchRight <= geom.qwrapRight + 0.5 && geom.searchRight <= geom.dqbtnLeft + 0.5, `search stays inside .qwrap without crowding .dqbtn at ${width}px: ${JSON.stringify(geom)}`);
    if (width <= 560) assert.equal(geom.deskHidden, true, `deskwrap hides cleanly at ${width}px`);
    else {
      assert.equal(geom.deskHidden, false, `deskwrap stays visible at ${width}px`);
      assert.ok(geom.deskW >= 40 && geom.deskRight <= geom.segLeft + 0.5, `deskline fits without overlapping .seg at ${width}px: ${JSON.stringify(geom)}`);
    }
  }

  // 6. Empty .deskwrap (:empty { flex-basis: 0 }) never squeezes .qwrap when desk metadata is absent
  await page.evaluate(() => mc.decisions({pings: [], approvals: [], busy: false, claude: true, desk: null}));
  for (const width of [641, 583]) {
    await page.setViewportSize({width, height: 700});
    const emptyGeom = await page.evaluate(() => {
      const dw = document.querySelector(".bar .deskwrap");
      const qw = document.querySelector(".bar .qwrap");
      return {children: dw.children.length, qW: qw.getBoundingClientRect().width, dW: dw.getBoundingClientRect().width};
    });
    assert.equal(emptyGeom.children, 0, `deskwrap is empty at ${width}px`);
    assert.ok(emptyGeom.qW >= 140, `empty deskwrap leaves search wide at ${width}px: ${JSON.stringify(emptyGeom)}`);
  }
});

test("overview hex stays visible while agent works on done/merged workspace; idle done stays on shelf", async page => {
  const mk = (name, state, agentState, extra = {}) => ({
    ...puck(name, `Goal for ${name}`, agentState),
    state,
    step: state === "done" ? "done" : "ci_green",
    steps: ["mr_open", "ci_green", "merge"],
    step_index: state === "done" ? 3 : 1,
    owner: state === "done" ? "done" : "agent",
    why: state === "done" ? "goal reached" : "agent working",
    ...extra,
  });
  const snap = {
    ts: 10, scanned: 10,
    pucks: [
      mk("merged-working", "done", "working", {mr: {iid: 761, ref: "#761", forge: "github", state: "merged", title: "Fix basement toctou"}}),
      mk("merged-done", "done", "done", {mr: {iid: 760, ref: "#760", forge: "github", state: "merged", title: "Earlier fix"}}),
      mk("merged-none", "done", "none", {mr: {iid: 759, ref: "#759", forge: "github", state: "merged", title: "Oldest fix"}}),
      mk("active-work", "working", "working", {mr: {iid: 762, ref: "#762", forge: "github", state: "opened", title: "In flight"}}),
    ],
  };
  await page.evaluate(s => { ui.agentsFolded = false; window.mc.update(s) }, snap);

  // Done+working appears in both Agents strip and honeycomb, NOT on the Done shelf
  assert.equal(await page.locator(".agents .acard[data-name='merged-working']").count(), 1, "done+working card in Agents strip");
  assert.equal(await page.locator("#main .fieldwrap .cell[data-name='merged-working']").count(), 1, "done+working hex on honeycomb");
  assert.equal(await page.locator("#main .shelf .chip:has-text('merged-working')").count(), 0, "done+working not duplicated on Done shelf");

  // Idle done (agent.state === "done" / "none") stays on Done shelf, NOT in honeycomb or Agents strip
  for (const idle of ["merged-done", "merged-none"]) {
    assert.equal(await page.locator(`.agents .acard[data-name='${idle}']`).count(), 0, `${idle} absent from Agents strip`);
    assert.equal(await page.locator(`#main .fieldwrap .cell[data-name='${idle}']`).count(), 0, `${idle} absent from honeycomb`);
    assert.equal(await page.locator(`#main .shelf .chip:has-text('${idle}')`).count(), 1, `${idle} stays on Done shelf`);
  }

  // Visual state: done+working hex renders st-working styling, spinning working glyph, blue abadge, Merged sub-label, full progress
  const hexInfo = await page.$eval("#main .cell[data-name='merged-working'] .hx", hx => ({
    cls: [...hx.classList].sort(),
    glyph: hx.querySelector(".hin svg.hg")?.getAttribute("data-icon"),
    spin: getComputedStyle(hx.querySelector(".hin svg.hg")).animationName,
    sub: hx.querySelector(".hin span")?.textContent,
    abadge: !!hx.querySelector(".abadge"),
    progDash: hx.querySelector(".prog")?.getAttribute("stroke-dasharray"),
  }));
  assert.ok(hexInfo.cls.includes("st-working"), `expected st-working, got ${hexInfo.cls}`);
  assert.equal(hexInfo.glyph, "working", "spinning working glyph on done+working hex");
  assert.equal(hexInfo.spin, "spin", "working glyph spins on done+working hex");
  assert.equal(hexInfo.sub, "Merged", "merged sub-label clarifies post-merge state");
  assert.equal(hexInfo.abadge, true, "top-right working agent dot shown");
  assert.equal(hexInfo.progDash, "0.86 0.14 ".repeat(3) + "0 3", "full progress ring preserved");

  // Counts stay consistent across Agents strip, board legend, and shelf (2 working on board + 2 done on shelf = 4 total)
  assert.deepEqual(await page.$$eval(".agents .shead .pill", es => es.map(e => e.textContent)), ["Working 2"]);
  assert.deepEqual(await page.$$eval(".whead .lg", es => es.map(e => e.textContent)), ["Working2"]);
  assert.deepEqual(await page.$$eval(".shelf .slab", es => es.map(e => e.textContent)), ["Done2"]);

  // Hover highlight and click stay wired between Agents strip and honeycomb hex
  await page.hover(".agents .acard[data-name='merged-working']");
  assert.equal(await page.$eval("#main .cell[data-name='merged-working']", e => e.classList.contains("hl")), true, "hovering agent card highlights done+working hex");
  await page.mouse.move(1, 1);
  assert.equal(await page.$eval("#main .cell[data-name='merged-working']", e => e.classList.contains("hl")), false, "leaving agent card clears hex highlight");
  await page.click("#main .cell[data-name='merged-working']");
  assert.equal(await page.evaluate(() => ui.page && ui.page.name), "merged-working", "clicking done+working hex opens workspace page");
  await page.click("#bar .back");

  // Live transition: active-work merges while agent keeps running -> stays on honeycomb with Merged + st-working;
  // merged-working finishes agent turn -> moves cleanly to Done shelf with zero duplication
  const next = structuredClone(snap);
  next.ts = 11;
  next.pucks[0].agent.state = "done";
  next.pucks[0].sig = "merged-working-done";
  next.pucks[3].state = "done";
  next.pucks[3].step = "done";
  next.pucks[3].step_index = 3;
  next.pucks[3].mr.state = "merged";
  next.pucks[3].sig = "active-work-merged";
  await page.evaluate(s => window.mc.update(s), next);
  assert.equal(await page.locator("#main .fieldwrap .cell[data-name='merged-working']").count(), 0, "finished agent leaves honeycomb");
  assert.equal(await page.locator("#main .shelf .chip:has-text('merged-working')").count(), 1, "finished agent moves to Done shelf");
  assert.equal(await page.locator("#main .fieldwrap .cell[data-name='active-work'] .hx.st-working").count(), 1, "newly merged working workspace stays on honeycomb as st-working");
  assert.equal(await page.$eval("#main .cell[data-name='active-work'] .hin span", e => e.textContent), "Merged");
  assert.deepEqual(await page.$$eval(".whead .lg", es => es.map(e => e.textContent)), ["Working1"]);
  assert.deepEqual(await page.$$eval(".shelf .slab", es => es.map(e => e.textContent)), ["Done3"]);
});

test("quiet workspace stays on honeycomb while agent works, returns to shelf when idle, and stacks/drills cleanly", async page => {
  const mkQuiet = (name, agentState) => ({
    ...puck(name, `Review ${name}`, agentState),
    state: "quiet",
    step: "approved",
    steps: ["mr_open", "approved", "merge"],
    step_index: 1,
    owner: "reviewers",
    why: "waiting on reviewers",
    mr: {iid: 800, ref: "!800", forge: "gitlab", state: "opened", title: `MR ${name}`},
  });
  const mkDoneWork = i => ({
    ...puck(`done-stk-${i}`, `Post-merge cleanup ${i}`, "working"),
    state: "done",
    step: "done",
    steps: ["mr_open", "merge"],
    step_index: 2,
    owner: "done",
    why: "goal reached",
    mr: {iid: 900 + i, ref: `#${900 + i}`, forge: "github", state: "merged", title: `Merged ${i}`},
  });
  const snap = {
    ts: 20, scanned: 20,
    pucks: [
      mkQuiet("quiet-live", "working"),
      mkQuiet("quiet-idle", "none"),
      mkDoneWork(1), mkDoneWork(2), mkDoneWork(3),
    ],
  };
  await page.evaluate(s => { ui.agentsFolded = false; window.mc.update(s) }, snap);

  // Quiet+working is on honeycomb + Agents strip, NOT on Waiting on others shelf; quiet+idle stays on shelf
  assert.equal(await page.locator(".agents .acard[data-name='quiet-live']").count(), 1);
  assert.equal(await page.locator("#main .fieldwrap .cell[data-name='quiet-live'] .hx.st-working").count(), 1);
  assert.equal(await page.locator("#main .shelf .chip:has-text('quiet-live')").count(), 0);
  assert.equal(await page.locator("#main .shelf .chip:has-text('quiet-idle')").count(), 1);

  // 3+ done+working workspaces stack cleanly with working hub styling, glyph, abadge, and Working sub-label
  const hub = await page.$eval("#main .fan .hub .hx", hx => ({
    cls: [...hx.classList].sort(),
    glyph: hx.querySelector(".hin svg.hg")?.getAttribute("data-icon"),
    sub: hx.querySelector(".hin span")?.textContent,
    abadge: !!hx.querySelector(".abadge"),
  }));
  assert.ok(hub.cls.includes("st-working"), `stack hub renders st-working, got ${hub.cls}`);
  assert.equal(hub.glyph, "working");
  assert.equal(hub.sub, "Working");
  assert.equal(hub.abadge, true);
  assert.deepEqual(await page.$$eval(".whead .lg", es => es.map(e => e.textContent)), ["Working4"]);
  assert.deepEqual(await page.$$eval(".shelf .slab", es => es.map(e => e.textContent)), ["Waiting on others1"]);

  // Drilling into the done+working stack shows "Done · Working" breadcrumb and all 3 members
  await page.click("#main .fan .hub");
  assert.match(await page.textContent("#main .whead"), /Done · Working.*3 workspaces/);
  assert.equal(await page.locator("#main .fieldwrap .cell").count(), 3);
  await page.click("#main .whead .crumb");

  // Quiet workspace returns to shelf once agent finishes
  const next = structuredClone(snap);
  next.ts = 21;
  next.pucks[0].agent.state = "done";
  next.pucks[0].sig = "quiet-live-idle";
  await page.evaluate(s => window.mc.update(s), next);
  assert.equal(await page.locator(".agents .acard[data-name='quiet-live']").count(), 0);
  assert.equal(await page.locator("#main .fieldwrap .cell[data-name='quiet-live']").count(), 0);
  assert.equal(await page.locator("#main .shelf .chip:has-text('quiet-live')").count(), 1);
  assert.deepEqual(await page.$$eval(".whead .lg", es => es.map(e => e.textContent)), ["Working3"]);
  assert.deepEqual(await page.$$eval(".shelf .slab", es => es.map(e => e.textContent)), ["Waiting on others2"]);
});

test("done/quiet asking (chatOn), sameMR ranking, and parked hex transitions stay accurate", async page => {
  const sharedA = {iid: 810, ref: "#810", forge: "github", state: "merged", title: "Shared MR A"};
  const sharedB = {iid: 811, ref: "#811", forge: "github", state: "merged", title: "Shared MR B"};
  const snap = {
    ts: 25, scanned: 25,
    pucks: [
      // Done workspace with active chat reply (agent.state === "done" + chatOn -> boardState === "needs")
      {...puck("done-chat", "Chat on merged PR", "done"), state: "done", step: "done", steps: ["mr_open", "merge"], step_index: 2, owner: "done",
        mr: {iid: 809, ref: "#809", forge: "github", state: "merged", title: "Merged chat PR"}},
      // Duplicate MR A: idle queued vs done+working -> done+working must lead the MR hub
      {...puck("dup-queued", "Queued copy", "done"), state: "queued", step: "ci_green", owner: "agent", mr: sharedA},
      {...puck("dup-done-work", "Working copy", "working"), state: "done", step: "done", owner: "done", mr: sharedA},
      // Duplicate MR B: working vs done+chatOn -> done+chatOn must lead and keep st-needs across "mr:..." synthetic name
      {...puck("dup-work", "Working sibling", "working"), state: "working", step: "ci_green", owner: "agent", mr: sharedB},
      {...puck("dup-done-chat", "Chat sibling", "done"), state: "done", step: "done", owner: "done", mr: sharedB},
      // Parked done workspace with live working agent (parkSig must invalidate when agent stops)
      {...puck("parked-done", "Parked merged", "working"), state: "done", step: "done", owner: "done", hidden: true,
        mr: {iid: 812, ref: "#812", forge: "github", state: "merged", title: "Parked PR"}},
    ],
  };
  await page.evaluate(s => {
    const now = Date.now();
    ui.ask[wsKey(s.pucks[0])] = {chat: {thread: [{role: "user", text: "Check logs?"}], at: now}};
    ui.ask[wsKey(s.pucks[4])] = {chat: {thread: [{role: "user", text: "Any left?"}], at: now}};
    ui.agentsFolded = false;
    window.mc.update(s);
  }, snap);

  // done-chat stays off the shelf and renders as Needs you (st-needs, pulse, needs-fill, Answer)
  const chatHex = await page.$eval("#main .cell[data-name='done-chat'] .hx", hx => ({
    cls: [...hx.classList],
    glyph: hx.querySelector(".hin svg.hg")?.getAttribute("data-icon"),
    sub: hx.querySelector(".hin span")?.textContent,
    pulse: !!hx.querySelector(".pulse"),
  }));
  assert.ok(chatHex.cls.includes("st-needs"), `done+chatOn gets st-needs, got ${chatHex.cls}`);
  assert.equal(chatHex.glyph, "needs-fill");
  assert.equal(chatHex.sub, "Answer");
  assert.equal(chatHex.pulse, true);
  assert.equal(await page.locator("#main .shelf .chip:has-text('done-chat')").count(), 0);
  assert.deepEqual(await page.$$eval(".whead .lg", es => es.map(e => e.textContent)), ["Needs you2", "Working2", "Queued1"]);

  // MR stack A (queued vs done+working): done+working leads with st-working, spinning ring, abadge, Merged sub-label
  const hubs = await page.$$eval("#main .fan .hub", es => es.map(hub => {
    const hx = hub.querySelector(".hx");
    return {
      dock: hub.dataset.dock,
      cls: [...hx.classList],
      glyph: hx.querySelector(".hin svg.hg")?.getAttribute("data-icon"),
      sub: hx.querySelector(".hin span")?.textContent,
      abadge: !!hx.querySelector(".abadge"),
    };
  }));
  const hubA = hubs.find(h => h.dock.includes("#810"));
  const hubB = hubs.find(h => h.dock.includes("#811"));
  assert.ok(hubA && hubA.cls.includes("st-working") && hubA.glyph === "working" && hubA.abadge && hubA.sub === "Merged", `MR A hub wrong: ${JSON.stringify(hubA)}`);
  assert.ok(hubB && hubB.cls.includes("st-needs") && hubB.glyph === "needs-fill" && hubB.sub === "Answer", `MR B hub wrong: ${JSON.stringify(hubB)}`);

  // Parked done+working hex starts blue (st-working), then updates to st-done when agent finishes (parkSig invalidates)
  assert.equal(await page.locator("#park .dslot[data-name='parked-done'] .hx.dockhx.st-working").count(), 1, "parked done+working renders st-working");
  const next = structuredClone(snap);
  next.ts = 26;
  next.pucks[5].agent.state = "done";
  next.pucks[5].sig = "parked-done-idle";
  await page.evaluate(s => {
    delete ui.ask[wsKey(s.pucks[0])];  // chat ended -> done-chat returns to Done shelf
    window.mc.update(s);
  }, next);
  assert.equal(await page.locator("#park .dslot[data-name='parked-done'] .hx.dockhx.st-done").count(), 1, "parked hex updates to st-done when agent stops");
  assert.equal(await page.locator("#main .fieldwrap .cell[data-name='done-chat']").count(), 0, "done-chat leaves board once chat ends");
  assert.equal(await page.locator("#main .shelf .chip:has-text('done-chat')").count(), 1, "done-chat returns to Done shelf once chat ends");
});

test("Issues #1126, #1128: same-named workspaces isolate board acting, workspace page controls, Answer sheet move-on, and per-host settle", async page => {
  const mkTwin = (host, runHost, iid, waiting) => ({
    ...puck("twin", `Work on ${host}`, waiting ? "waiting" : "idle"),
    path: `/${host}/twin`,
    host,
    _runHost: runHost,
    state: waiting ? "needs" : "raised",
    sig: `sig-${host}-1`,
    mr: {iid, ref: `!${iid}`, title: `MR ${iid}`, state: "opened", forge: "gitlab", sha: `sha${iid}`},
    moves: waiting ? [] : [{kind: "merge", how: "Squash", target: "main"}],
    ...(waiting ? {agent: {state: "waiting", type: "claude", last: `Question on ${host}?`, since: Date.now() - (host === "mac" ? 120000 : 60000)}} : {}),
  });
  const now = Math.floor(Date.now() / 1000);
  // 1. Board + workspace page isolation while one twin merges
  const macMerge = mkTwin("mac", "local", 71, false), boxMerge = mkTwin("box", "devbox", 72, false);
  await page.evaluate(([pucks, ts]) => {
    ui.acting = {}; ui.ask = {}; ui.view = "list";
    window.mc.update({ts, scanned: ts, halves: [{host: "local", scan_started: ts - 5}, {host: "devbox", scan_started: ts - 5}], pucks});
  }, [[macMerge, boxMerge], now]);
  assert.equal(await page.locator("#main .lrow[data-name='twin']").count(), 2);
  await page.evaluate(() => openPuck(ui.snap.pucks.find(p => p.path === "/mac/twin")));
  await page.click("#wp-merge"); await page.click("#wp-merge");
  assert.equal(await page.isDisabled("#wp-merge"), true, "mac page disables Merge while mac is acting");
  // Open box's workspace page: its Merge button must remain enabled
  await page.evaluate(() => openPuck(ui.snap.pucks.find(p => p.path === "/box/twin")));
  assert.equal(await page.isDisabled("#wp-merge"), false, "box page must not be disabled while mac is acting");
  // Back to List: only box is shown while mac is in flight
  await page.click("#pb-back");
  assert.deepEqual(await page.$$eval("#main .lrow[data-name='twin']", es => es.map(e => e.dataset.path)), ["/box/twin"]);
  // Settle mac via local's newer scan_started while box stays untouched
  await page.evaluate(() => window.mc.merged({op: "merge", path: "/mac/twin", host: "local", ref: "!71", target: "main", how: "Squash", ok: true}));
  await page.evaluate(([pucks, ts]) => {
    window.mc.update({ts: ts + 2, scanned: ts + 2, halves: [{host: "local", scan_started: ts + 5}, {host: "devbox", scan_started: ts - 5}], pucks});
  }, [[macMerge, boxMerge], now]);
  assert.equal(await page.locator("#main .lrow[data-name='twin']").count(), 2, "mac returns after its own host's fresh scan settles");

  // 2. Answer sheet with two same-named waiting agents: answering mac moves straight on to box with separate ui.ask entries
  const macWait = mkTwin("mac", "local", 73, true), boxWait = mkTwin("box", "devbox", 74, true);
  await page.evaluate(([pucks, ts]) => {
    ui.acting = {}; ui.ask = {}; __posts.length = 0;
    window.mc.update({ts, scanned: ts, halves: [{host: "local", scan_started: ts}, {host: "devbox", scan_started: ts}], pucks});
    openAnswer(ui.snap.pucks.find(p => p.path === "/mac/twin"));
    window.mc.asked({name: "twin", host: "local", kind: "prompt", question: "Mac prompt?", options: []});
    window.mc.asked({name: "twin", host: "devbox", kind: "prompt", question: "Box prompt?", options: []});
  }, [[macWait, boxWait], now + 10]);
  assert.match(await page.textContent(".sheet #aq"), /Mac prompt\?/);
  await page.fill(".sheet #areply", "yes mac");
  await page.click(".sheet #asend");
  assert.match(await page.textContent(".sheet .anote"), /Sending “yes mac” to twin…/, "answerNote tracks mac while sheet moves on to box");
  assert.match(await page.textContent(".sheet #aq"), /Box prompt\?/, "sheet moves straight on to same-named twin box");
  await page.evaluate(() => { ui.answerAt = 0 });
  await page.fill(".sheet #areply", "yes box");
  await page.click(".sheet #asend");
  assert.deepEqual((await posts(page, "answer")).map(m => [m.text, m.host]), [["yes mac", "local"], ["yes box", "devbox"]]);
  await page.evaluate(() => {
    window.mc.answered({name: "twin", host: "local", ok: true});
    window.mc.answered({name: "twin", host: "devbox", error: "pane closed"});
  });
  assert.match(await page.textContent(".sheet .anote"), /Sent “yes mac” to twin\./, "mac's success updates mac's banner");
  assert.match(await page.textContent(".sheet .ast.err"), /pane closed/, "box's failure shows inline on box's sheet");

  // 3. Answer-sheet navigation across a third workspace ("other") preserves wsKey for twins (no 2-item loop or reopening answered twin)
  const otherWait = {
    ...puck("other", "Other task", "waiting"),
    path: "/local/other",
    host: "mac",
    _runHost: "local",
    state: "needs",
    sig: "sig-other-1",
    agent: {state: "waiting", type: "claude", last: "Other prompt?", since: Date.now() - 180000},
  };
  const macShort = {...mkTwin("mac", "local", 75, true), agent: {state: "waiting", type: "claude", last: "Mac prompt?", since: Date.now() - 30000}};
  const boxMid = {...mkTwin("box", "devbox", 76, true), agent: {state: "waiting", type: "claude", last: "Box prompt?", since: Date.now() - 90000}};
  await page.evaluate(([pucks, ts]) => {
    closeAnswer(); ui.acting = {}; ui.ask = {}; __posts.length = 0;
    // mac comes first in snap.pucks, so puckOf("twin") returns mac, while waitingQueue order is [other, box, mac]
    window.mc.update({ts, scanned: ts, halves: [{host: "local", scan_started: ts}, {host: "devbox", scan_started: ts}], pucks});
    openAnswer(ui.snap.pucks.find(p => p.name === "other"));
    window.mc.asked({name: "other", host: "local", kind: "prompt", question: "Other prompt?", options: []});
    window.mc.asked({name: "twin", host: "local", kind: "prompt", question: "Mac prompt?", options: []});
    window.mc.asked({name: "twin", host: "devbox", kind: "prompt", question: "Box prompt?", options: []});
  }, [[macShort, boxMid, otherWait], now + 20]);
  assert.match(await page.textContent(".sheet #aq"), /Other prompt\?/);
  await page.click(".sheet #anext");
  assert.match(await page.textContent(".sheet #aq"), /Box prompt\?/, "#anext from other must open box (not mac via name fallback)");
  await page.keyboard.press("j");
  assert.match(await page.textContent(".sheet #aq"), /Mac prompt\?/, "J from box advances to mac");
  await page.keyboard.press("j");
  assert.match(await page.textContent(".sheet #aq"), /Other prompt\?/, "J from mac wraps back to other");
  // Answering mac then other moves straight on to box (never reopening already-answered mac)
  await page.evaluate(() => { openAnswer(ui.snap.pucks.find(p => p.path === "/mac/twin")); ui.answerAt = 0 });
  await page.fill(".sheet #areply", "done mac"); await page.click(".sheet #asend");
  assert.match(await page.textContent(".sheet #aq"), /Other prompt\?/);
  await page.evaluate(() => { ui.answerAt = 0 });
  await page.fill(".sheet #areply", "done other"); await page.click(".sheet #asend");
  assert.match(await page.textContent(".sheet #aq"), /Box prompt\?/, "moveOn from other opens box, not already-answered mac");

  // 4. Failed answer Retry never falls back to same-named twin when the failed workspace left the board
  await page.evaluate(([pucks, ts]) => {
    closeAnswer(); ui.acting = {}; ui.ask = {}; __posts.length = 0;
    window.mc.update({ts, scanned: ts, halves: [{host: "local", scan_started: ts}, {host: "devbox", scan_started: ts}], pucks});
    openAnswer(ui.snap.pucks.find(p => p.path === "/mac/twin"));
    window.mc.asked({name: "twin", host: "local", kind: "prompt", question: "Mac prompt?", options: []});
    window.mc.asked({name: "twin", host: "devbox", kind: "prompt", question: "Box prompt?", options: []});
  }, [[macWait, boxWait], now + 30]);
  await page.fill(".sheet #areply", "only for mac"); await page.click(".sheet #asend");
  assert.match(await page.textContent(".sheet #aq"), /Box prompt\?/);
  // Mac leaves the board before its failure lands
  await page.evaluate(([pucks, ts]) => {
    window.mc.update({ts, scanned: ts, halves: [{host: "local", scan_started: ts}, {host: "devbox", scan_started: ts}], pucks});
    window.mc.answered({name: "twin", host: "local", error: "pane closed"});
  }, [[boxWait], now + 31]);
  assert.match(await page.textContent(".sheet .anote.bad"), /twin didn't get/);
  const sentBeforeRetry = (await posts(page, "answer")).length;
  await page.click(".sheet .anote.bad button:has-text('Retry')");
  assert.equal((await posts(page, "answer")).length, sentBeforeRetry, "Retry must not send mac's answer to box after mac vanished");
  assert.equal(await page.$(".sheet .anote"), null, "stale Retry banner clears cleanly");

  // 5. Keyed workspace disappearing closes the sheet instead of silently swapping to its twin
  await page.evaluate(([pucks, ts]) => {
    closeAnswer(); ui.acting = {}; ui.ask = {};
    window.mc.update({ts, scanned: ts, halves: [{host: "local", scan_started: ts}, {host: "devbox", scan_started: ts}], pucks});
    openAnswer(ui.snap.pucks.find(p => p.path === "/box/twin"));
  }, [[macWait, boxWait], now + 32]);
  assert.ok(await page.$(".sheet"));
  await page.evaluate(([pucks, ts]) => {
    window.mc.update({ts, scanned: ts, halves: [{host: "local", scan_started: ts}, {host: "devbox", scan_started: ts}], pucks});
  }, [[macWait], now + 33]);
  assert.equal(await page.$(".sheet"), null, "removing the keyed twin closes the sheet instead of switching to mac");

  // 6. Same-host twins: mc.ran carries path & kind so a run reply never settles another twin's merge/signoff or run
  const runA = {
    ...puck("twin", "Fix CI on A", "idle"),
    path: "/a/twin", host: "box", _runHost: "devbox", state: "needs", sig: "run-a",
    mr: {iid: 81, ref: "!81", title: "MR 81", state: "opened", forge: "gitlab", sha: "sha81"},
    moves: [{kind: "ci", jobs: ["lint"], prompt: "fix lint", own: true, repo: "repo-a"}],
  };
  const signB = {
    ...puck("twin", "Deploy B", "idle"),
    path: "/b/twin", host: "box", _runHost: "devbox", state: "raised", sig: "sign-b",
    mr: {iid: 82, ref: "!82", title: "MR 82", state: "merged", forge: "gitlab", sha: "sha82"},
    moves: [{kind: "signoff", step: "deploy", run: "make deploy"}],
  };
  await page.evaluate(([pucks, ts]) => {
    closeAnswer(); ui.acting = {}; ui.toast.done = null; __posts.length = 0;
    window.mc.update({ts, scanned: ts, halves: [{host: "devbox", scan_started: ts}], pucks});
  }, [[runA, signB], now + 40]);
  await page.evaluate(() => {
    const a = ui.snap.pucks.find(p => p.path === "/a/twin"), b = ui.snap.pucks.find(p => p.path === "/b/twin");
    act(b, "Deploy didn't finish", {cmd: "signoff", path: b.path, ...onHost(b)});
    act(a, "The agent didn't start", moveRequest(a, a.moves[0]));
  });
  assert.deepEqual((await posts(page, "run")).pop(), {cmd: "run", name: "twin", path: "/a/twin", host: "devbox", prompt: "fix lint", kind: "ci"});
  await page.evaluate(() => window.mc.ran({name: "twin", host: "devbox", path: "/a/twin", error: "launch failed"}));
  assert.deepEqual(await page.evaluate(() => Object.values(ui.acting).map(a => [a.path, a.kind, a.done])), [["/b/twin", "signoff", 0]], "failed run on /a/twin must leave /b/twin signoff in flight");
  assert.equal(await page.textContent(".toast.bad .tmsg b"), "The agent didn't start");
  // Two same-host runs in flight: first ok, second error still reports the second's failure
  const runB = {...runA, path: "/b/twin", sig: "run-b", mr: {...runA.mr, iid: 83, ref: "!83"}};
  await page.evaluate(([pucks, ts]) => {
    ui.acting = {}; ui.toast.done = null;
    window.mc.update({ts, scanned: ts, halves: [{host: "devbox", scan_started: ts}], pucks});
    const a = ui.snap.pucks.find(p => p.path === "/a/twin"), b = ui.snap.pucks.find(p => p.path === "/b/twin");
    act(a, "The agent didn't start", moveRequest(a, a.moves[0]));
    act(b, "The agent didn't start", moveRequest(b, b.moves[0]));
    window.mc.ran({name: "twin", host: "devbox", path: "/a/twin", ok: true});
    window.mc.ran({name: "twin", host: "devbox", path: "/b/twin", error: "second failed"});
  }, [[runA, runB], now + 41]);
  assert.deepEqual(await page.evaluate(() => Object.values(ui.acting).map(a => [a.path, a.done > 0])), [["/a/twin", true]]);
  assert.equal(await page.textContent(".toast.bad .tmsg code"), "second failed", "second same-host run failure must not be swallowed");

  // 7. Unusual path characters (apostrophe, $) still launch cmd:"run" via moveRequest and nextStep
  const oddRun = {...runA, name: "odd-ws", path: "/w/o'brien/my$folder", sig: "odd-1",
    moves: [{kind: "ci", jobs: ["lint"], prompt: "fix lint", own: true, repo: "repo-a"}]};
  const oddSug = {...oddRun, name: "odd-sug", sig: "odd-2", moves: []};
  await page.evaluate(([pucks, ts]) => {
    ui.acting = {}; ui.sug = {"odd-sug": {sig: "odd-2", prompt: "suggested fix"}}; ui.toast.done = null; __posts.length = 0;
    window.mc.update({ts, scanned: ts, halves: [{host: "devbox", scan_started: ts}], pucks});
    const p = ui.snap.pucks.find(x => x.name === "odd-ws");
    act(p, "The agent didn't start", moveRequest(p, p.moves[0]));
    nextStep("odd-sug");
  }, [[oddRun, oddSug], now + 42]);
  assert.deepEqual(await posts(page, "run"), [
    {cmd: "run", name: "odd-ws", path: "/w/o'brien/my$folder", host: "devbox", prompt: "fix lint", kind: "ci"},
    {cmd: "run", name: "odd-sug", path: "/w/o'brien/my$folder", host: "devbox", prompt: "suggested fix", kind: "suggest"},
  ], "unusual path characters must not block run launches");

  // 8. Retry askKey(p) !== n.key guard: new question arrives while another sheet is open (st.key stale) -> Retry must not post
  await page.evaluate(([pucks, ts]) => {
    closeAnswer(); ui.acting = {}; ui.ask = {}; __posts.length = 0;
    window.mc.update({ts, scanned: ts, halves: [{host: "local", scan_started: ts}, {host: "devbox", scan_started: ts}], pucks});
    openAnswer(ui.snap.pucks.find(p => p.path === "/mac/twin"));
    window.mc.asked({name: "twin", host: "local", kind: "prompt", question: "Mac prompt?", options: []});
    window.mc.asked({name: "twin", host: "devbox", kind: "prompt", question: "Box prompt?", options: []});
  }, [[macWait, boxWait], now + 43]);
  await page.fill(".sheet #areply", "old answer"); await page.click(".sheet #asend");
  await page.evaluate(([pucks, ts]) => {
    window.mc.answered({name: "twin", host: "local", error: "transient error"});
    window.mc.update({ts, scanned: ts, halves: [{host: "local", scan_started: ts}, {host: "devbox", scan_started: ts}], pucks});
  }, [[{...macWait, sig: "mac-w2", agent: {...macWait.agent, state_at: now + 44, last: "Brand new question?"}}, boxWait], now + 44]);
  const sentBeforeStaleRetry = (await posts(page, "answer")).length;
  await page.click(".sheet .anote.bad button:has-text('Retry')");
  assert.equal((await posts(page, "answer")).length, sentBeforeStaleRetry, "Retry must refuse once askKey(p) moved to a new question");
  assert.equal(await page.$(".sheet .anote"), null, "stale Retry banner clears after askKey changed");

  // 9. actingKeys kinds filter & mc.answered ansAct guard: pathless mc.ran leaves signoff alone, and late mc.answered leaves run alone
  await page.evaluate(([pucks, ts]) => {
    closeAnswer(); ui.acting = {}; ui.ask = {}; ui.toast.done = null;
    window.mc.update({ts, scanned: ts, halves: [{host: "devbox", scan_started: ts}], pucks});
    const a = ui.snap.pucks.find(p => p.path === "/a/twin"), b = ui.snap.pucks.find(p => p.path === "/b/twin");
    act(b, "Deploy didn't finish", {cmd: "signoff", path: b.path, ...onHost(b)});
    act(a, "The agent didn't start", moveRequest(a, a.moves[0]));
    window.mc.ran({name: "twin", host: "devbox", ok: true});
  }, [[runA, signB], now + 45]);
  assert.deepEqual(await page.evaluate(() => Object.values(ui.acting).map(a => [a.path, a.kind, a.done > 0])),
    [["/b/twin", "signoff", false], ["/a/twin", "run", true]], "pathless mc.ran must settle run without touching same-host signoff");
  await page.evaluate(([pucks, ts]) => {
    ui.acting = {}; ui.ask = {};
    window.mc.update({ts, scanned: ts, halves: [{host: "devbox", scan_started: ts}], pucks});
    const a = ui.snap.pucks.find(p => p.path === "/a/twin");
    ui.ask[wsKey(a)] = {name: "twin", host: "devbox", path: "/a/twin", sending: true, key: "k", id: wsKey(a)};
    act(a, "The agent didn't start", moveRequest(a, a.moves[0]));
    window.mc.answered({name: "twin", host: "devbox", error: "late answer err"});
  }, [[runA], now + 46]);
  assert.deepEqual(await page.evaluate(() => Object.values(ui.acting).map(a => [a.path, a.kind, a.done])),
    [["/a/twin", "run", 0]], "late mc.answered must not cancel an in-flight run on the same workspace");
});

test("done/quiet working hexes render cleanly across desktop and narrow layouts in light and dark themes", async page => {
  const pucks = [
    {...puck("done-mr-work", "Post-merge wrapup", "working"), state: "done", step: "done", steps: ["mr_open", "merge"], step_index: 2, owner: "done",
      mr: {iid: 761, ref: "#761", forge: "github", state: "merged", title: "Fix basement toctou"}},
    {...puck("done-nomr-work", "Local cleanup", "working"), state: "done", step: "done", owner: "done"},
    {...puck("quiet-work", "Waiting review", "working"), state: "quiet", step: "approved", owner: "reviewers",
      mr: {iid: 763, ref: "#763", forge: "github", state: "opened", title: "Review PR"}},
    {...puck("ref-working", "Normal work", "working"), state: "working", step: "ci_green", owner: "agent",
      mr: {iid: 764, ref: "#764", forge: "github", state: "opened", title: "Active PR"}},
    {...puck("done-idle", "Finished", "done"), state: "done", step: "done", owner: "done",
      mr: {iid: 760, ref: "#760", forge: "github", state: "merged", title: "Old PR"}},
  ];

  // Desktop light and dark: working fill/stroke matches st-working and every label meets 4.5:1 contrast
  await page.evaluate(s => { ui.view = "overview"; ui.agentsFolded = false; window.mc.update(s) }, {ts: 30, scanned: 30, pucks});
  for (const look of ["light", "dark"]) {
    await page.emulateMedia({colorScheme: look});
    const res = await page.evaluate(look => {
      document.documentElement.dataset.appearance = look;
      render();
      const cv = document.createElement("canvas").getContext("2d", {willReadFrequently: true});
      const rgb = c => { cv.clearRect(0, 0, 1, 1); cv.fillStyle = "#000"; cv.fillStyle = c; cv.fillRect(0, 0, 1, 1); return [...cv.getImageData(0, 0, 1, 1).data].slice(0, 3) };
      const lum = c => { const [r, g, b] = rgb(c).map(v => { v /= 255; return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4 }); return .2126 * r + .7152 * g + .0722 * b };
      const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((m, n) => n - m); return (x + .05) / (y + .05) };
      const byName = {};
      for (const cell of document.querySelectorAll("#main .cell[data-name]")) {
        const hx = cell.querySelector(".hx"), body = getComputedStyle(hx.querySelector(".body")), fill = body.fill;
        byName[cell.dataset.name] = {
          fill: rgb(fill).join(","),
          stroke: rgb(body.stroke).join(","),
          sub: hx.querySelector(".hin span")?.textContent || "",
          worst: Math.min(...[...hx.querySelectorAll(".hin b, .hin span, .hin svg")].map(e => ratio(getComputedStyle(e).color, fill))),
        };
      }
      return byName;
    }, look);
    for (const n of ["done-mr-work", "done-nomr-work", "quiet-work"]) {
      assert.ok(res[n], `${look}: ${n} missing from desktop board`);
      assert.equal(res[n].fill, res["ref-working"].fill, `${look}: ${n} shares working fill token`);
      assert.equal(res[n].stroke, res["ref-working"].stroke, `${look}: ${n} shares working border token`);
      assert.ok(res[n].worst >= 4.5, `${look}: ${n} contrast ${res[n].worst.toFixed(2)}:1`);
    }
    assert.equal(res["done-nomr-work"].sub, "Done", `${look}: no-MR done+working hex reads Done`);
    assert.equal(res["done-idle"], undefined, `${look}: idle done stays off desktop board`);
  }

  // Narrow (< 560px) falls back to list via real resize: done+working rows remain visible while idle done stays folded behind Show
  await resizeTo(page, 480, 900);
  for (const look of ["light", "dark"]) {
    await page.emulateMedia({colorScheme: look});
    await page.evaluate(look => { document.documentElement.dataset.appearance = look; render() }, look);
    assert.equal(await page.locator("#main .lrow[data-name='done-mr-work']").count(), 1, `${look} narrow: done+working row visible`);
    assert.equal(await page.locator("#main .lrow[data-name='done-nomr-work']").count(), 1, `${look} narrow: no-MR done+working row visible`);
    assert.equal(await page.locator("#main .lrow[data-name='done-idle']").count(), 0, `${look} narrow: idle done row stays folded`);
    assert.equal(await page.locator("#main .lsec .lmore:has-text('Show')").count(), 1, `${look} narrow: Show button offered for folded idle done`);
  }
  await page.click("#main .lsec .lmore");
  assert.equal(await page.locator("#main .lrow[data-name='done-idle']").count(), 1, "narrow: Show reveals idle done row");
});

// CI running with no agent on it is teal (DESIGN.md §2.4, §10.9), on the hexes, the rails, the list, the hover card and the page.
const ciPuck = (name, extra = {}, agent = {}) => { const p = puck(name, "Goal of " + name, "idle");
  return {...p, owner: "ci", why: "CI running", action: "pipeline running", step: "ci_green", steps: ["mr_open", "reviewed", "ci_green", "merge"], step_index: 2, sig: name,
    mr: {iid: 90, ref: "#" + name.length + name.charCodeAt(name.length - 1), title: "Title " + name, state: "opened", pipeline: "running", approvals_required: 0}, ...extra, agent: {...p.agent, type: "", ...agent}} };
const hexClasses = page => page.$$eval("#main .cell[data-name]", es => Object.fromEntries(es.map(e => [e.dataset.name, [...e.querySelector(":scope > .hx").classList].find(c => c.startsWith("st-")).slice(3)])));  // its own face, not the one a flood is leaving

test("CI hex: teal only while a pipeline runs with no agent on the workspace", async page => {
  const cases = {
    "ci-running": [ciPuck("ci-running"), "ci"],
    "ci-pending": [ciPuck("ci-pending", {step: "merge", step_index: 3, mr: {iid: 1, ref: "#1", state: "opened", pipeline: "pending"}}), "ci"],
    "ci-queued-review": [ciPuck("ci-queued-review", {state: "queued", owner: "agent", step: "reviewed", step_index: 1}), "ci"],
    "agent-on-it": [ciPuck("agent-on-it", {}, {state: "working", type: "claude"}), "working"],
    "other-agent-on-it": [ciPuck("other-agent-on-it", {}, {state: "done", type: "claude", any_active: true}), "working"],
    "outside-agent": [ciPuck("outside-agent", {owner: "working"}), "working"],
    "failed-queued": [ciPuck("failed-queued", {state: "queued", owner: "agent", mr: {iid: 2, ref: "#2", state: "opened", pipeline: "failed"}}), "queued"],
    "failed-crashed": [ciPuck("failed-crashed", {state: "crashed", mr: {iid: 3, ref: "#3", state: "opened", pipeline: "failed"}}), "crashed"],
    "passed-checking": [ciPuck("passed-checking", {step: "no_conflicts", mr: {iid: 4, ref: "#4", state: "opened", pipeline: "success"}}), "working"],
    "asks-you": [ciPuck("asks-you", {state: "needs", owner: "me"}, {state: "waiting", type: "claude", last: "Which?"}), "needs"],
    "your-move": [ciPuck("your-move", {state: "raised", owner: "me", step: "merge"}), "raised"],
  };
  await page.evaluate(s => mc.update(s), {...SNAP, ts: 2, pucks: Object.values(cases).map(c => c[0])});
  assert.deepEqual(await hexClasses(page), Object.fromEntries(Object.entries(cases).map(([n, c]) => [n, c[1]])));
  const face = n => page.$eval(`#main .cell[data-name="${n}"]`, e => ({icon: e.querySelector(".hin svg").dataset.icon, sub: e.querySelector(".hin span").textContent, spin: getComputedStyle(e.querySelector(".hin svg")).animationName,
    size: e.querySelector(".hx").offsetWidth, badge: !!e.querySelector(".abadge"), label: e.getAttribute("aria-label")}));
  const ci = await face("ci-running"), work = await face("agent-on-it");
  assert.deepEqual([ci.icon, ci.sub, ci.spin, ci.badge], ["waiting", "CI", "none", false], "a still hourglass and the word CI");
  assert.deepEqual([work.icon, work.sub, work.spin, work.badge], ["working", "CI", "spin", true], "an agent at work keeps the blue ring");
  assert.equal(ci.size, work.size, "the same size");
  assert.equal(ci.label, "ci-running, CI: pipeline running");
  assert.equal((await face("ci-queued-review")).sub, "CI", "labelled CI whichever step is next");
  assert.match(await page.textContent("#main .whead"), /Working4.*CI3/, "the board counts it apart");
});

test("CI hex: board motion floods it in when the agent stops and out when one starts, and only the agent's step breathes", async page => {
  const ci = ciPuck("m-a"), on = ciPuck("m-a", {}, {state: "working", type: "claude"}), b = idleHex("m-b", "raised");
  await boardTo(page, [on, b]); await settled(page);
  assert.equal(await page.locator(".cell[data-name='m-a'] > .hx.st-working > .step").count(), 1);
  const teal = (await boardTo(page, [ci, b])).cell["m-a"];
  assert.ok(teal.oldFirst && teal.floods && teal.step, "blue to teal floods, and the step's light goes out with the old face");
  assert.equal(teal.over, "working", "over the agent's blue");
  assert.deepEqual(await settled(page), CLEAN);
  assert.equal((await hexClasses(page))["m-a"], "ci");
  assert.equal(await page.locator(".cell[data-name='m-a'] .step").count(), 0, "no agent: nothing breathes on a teal hex");
  const blue = (await boardTo(page, [on, b])).cell["m-a"];
  assert.ok(blue.oldFirst && blue.floods && blue.step, "teal to blue floods too");
  assert.equal(blue.over, "ci", "over the teal");
  assert.deepEqual(await settled(page), CLEAN);
});

test("CI hex: it follows the agent and the pipeline, a stack of them is teal too, and the page's fresher pipeline wins", async page => {
  const show = async pucks => { await page.evaluate(s => mc.update(s), {...SNAP, ts: Math.random(), pucks}); await settled(page) };
  await show([ciPuck("x", {}, {state: "working", type: "claude"})]);
  assert.deepEqual(await hexClasses(page), {x: "working"});
  await show([ciPuck("x")]);
  assert.deepEqual(await hexClasses(page), {x: "ci"}, "the agent stopped, CI goes on");
  await show([ciPuck("x", {state: "queued", owner: "agent", mr: {iid: 90, ref: "#90", state: "opened", pipeline: "failed", pipeline_url: "https://ci.example/1", sha: "a"}})]);
  assert.deepEqual(await hexClasses(page), {x: "queued"}, "failed CI looks as it did");
  assert.equal(await page.textContent("#main .cell .hin span"), "Fix CI");
  await page.evaluate(() => { const p = puckOf("x"); rememberCI(p, ciTarget(p), {mr_live: {pipeline: "running", pipeline_url: "https://ci.example/2", jobs: []}}); render() });
  assert.deepEqual(await hexClasses(page), {x: "ci"}, "its page saw the retry run");
  await page.evaluate(() => { ui.view = "list"; render() });
  assert.equal(await page.textContent(".lrow[data-name=x] .sig"), "CI running", "the row's signal says what its hex says");
  await page.evaluate(() => { ui.view = "overview"; render() });
  await show(["a", "b", "c"].map(n => ciPuck(n)));
  assert.equal(await page.locator("#main .fan .hub .hx.st-ci").count(), 1, "three fold into one teal stack");
  assert.equal(await page.textContent("#main .fan .hub .hin span"), "CI");
  assert.equal(await page.locator("#main .fan .fp .hx.st-ci .hin svg[data-icon=waiting]").count(), 3, "its members are too small for the label: the hourglass stays");
});

test("CI in the list: its own group, chip and tag, teal signals; the menu bar's Working count still opens both", async page => {
  await page.evaluate(s => { mc.update(s); ui.view = "list"; render() }, {...SNAP, ts: 2, pucks: [ciPuck("run"), ciPuck("agent", {}, {state: "working", type: "claude"})]});
  const teal = await page.evaluate(() => { const e = document.body.appendChild(document.createElement("i")); e.style.color = "var(--ds-status-ci-solid)"; const a = getComputedStyle(e).color; e.style.color = "var(--ds-status-ci-fg)"; const b = getComputedStyle(e).color; e.remove(); return [a, b] });
  assert.deepEqual(await page.$$eval("#main .lsec", es => es.map(e => e.textContent)), ["Working1", "CI1"]);
  const row = n => page.$eval(`.lrow[data-name="${n}"]`, e => ({hex: getComputedStyle(e.querySelector(".lhex polygon")).stroke, aria: e.querySelector(".lhex").getAttribute("aria-label"), tag: e.querySelector(".ltag").textContent,
    sig: getComputedStyle(e.querySelector(".sig")).color, icon: e.querySelector(".sig svg").dataset.icon}));
  assert.deepEqual(await row("run"), {hex: teal[0], aria: "CI", tag: "CI", sig: teal[1], icon: "waiting"});
  const a = await row("agent");
  assert.ok(a.hex !== teal[0] && a.sig !== teal[1] && a.icon === "working" && a.aria === "Working", JSON.stringify(a));
  const rows = () => page.$$eval("#main .lrow[data-name]", es => es.map(e => e.dataset.name).sort());
  await page.click(".lchip:has-text('CI')");
  assert.deepEqual(await rows(), ["run"]);
  await page.click(".lchip:has-text('CI')");
  await page.click(".lchip:has-text('Working')");
  assert.deepEqual(await rows(), ["agent"]);
  await page.evaluate(() => mc.glance("working"));
  assert.deepEqual(await rows(), ["agent", "run"], "the glance counts a CI run as working, so its click shows as many");
  await page.click(".lchip[aria-pressed=true]");
  const plain = {step: "reviewed", why: "greenlight goes on", action: "on its way", steps: ["mr_open", "reviewed", "merge"], step_index: 1};  // no other word on it says ci
  const failed = ciPuck("quiet-one", {...plain, state: "queued", owner: "agent", mr: {iid: 7, ref: "#7", state: "opened", pipeline: "failed", pipeline_url: "https://e.example/1", sha: "a"}});
  await page.evaluate(s => mc.update(s), {...SNAP, ts: 3, pucks: [ciPuck("run", plain), failed, ciPuck("agent", plain, {state: "working", type: "claude"})]});
  await page.fill("#q", "ci");
  assert.deepEqual(await rows(), ["run"], "the label alone is found");
  await page.evaluate(() => { const p = puckOf("quiet-one"); rememberCI(p, ciTarget(p), {mr_live: {pipeline: "running", pipeline_url: "https://e.example/2", jobs: []}}); render() });
  assert.deepEqual(await rows(), ["quiet-one", "run"], "and once its page sees CI run again");
  await page.fill("#q", "working");
  assert.deepEqual(await rows(), ["agent"], "the state's name lists that state");
});

test("CI on the rails, the hover card and the workspace page", async page => {
  await page.evaluate(s => { mc.update(s); mc.dock("docked") }, {...SNAP, ts: 2, pucks: [ciPuck("docked", {}, {state: "working", type: "claude"}), ciPuck("parked", {hidden: true, auto_parked: true}), ciPuck("by-hand", {hidden: true, state: "quiet", owner: "parked"}), ciPuck("open")]});
  assert.equal(await page.locator("#dock .dockhx.st-working").count(), 1);
  assert.equal(await page.locator("#dock .cimark").count(), 0, "the hourglass is CI's only");
  assert.equal(await page.locator("#park .dockhx.st-ci .cimark svg[data-icon=waiting]").count(), 2, "no room for the label: the hourglass says it");
  assert.equal(await page.getAttribute("#park .dslot.full", "aria-label"), "parked, parked automatically, CI");
  const [num, mark, body] = await page.evaluate(() => { const r = q => document.querySelector("#park " + q).getBoundingClientRect(), t = document.createRange(); t.selectNodeContents(document.querySelector("#park .dlab"));
    return [t.getBoundingClientRect(), r(".cimark svg"), r(".dockhx .body")].map(b => [b.top, b.bottom]) });
  assert.ok(mark[0] >= num[1] - 1 && mark[1] <= body[1], `the hourglass sits under the number, inside the hex: ${JSON.stringify([num, mark, body])}`);
  await page.evaluate(s => mc.update(s), {...SNAP, ts: 3, pucks: [ciPuck("docked"), ciPuck("open")]});
  assert.equal(await page.locator("#dock .dockhx.st-ci .cimark").count(), 1, "the docked hex follows its workspace");
  await page.evaluate(() => document.body.append(hoverCard(puckOf("open"))));
  assert.equal(await page.textContent("#hcard .pill.teal"), "CI");
  await page.evaluate(() => { document.getElementById("hcard").remove(); openPage("open") });
  assert.equal(await page.textContent(".hero .pill.teal"), "CI");
  assert.equal(await page.locator(".hero .hx.st-ci").count(), 1);
  assert.equal(await page.locator(".rail li[aria-current] svg[data-icon=waiting]").count(), 1, "the lifecycle rail's CI step holds the hourglass");
  assert.equal(await page.locator(".wp svg[data-icon=working]").count(), 0, "nothing on its page spins");
  const facts = pipeline => page.evaluate(pl => { const req = window.__posts.filter(m => m.cmd === "page").at(-1).req; mc.page({name: "open", req, facts: {history: [], mr_live: {pipeline: pl, conflicts: null}}}) }, pipeline);
  await facts("failed");
  assert.deepEqual([await page.locator(".hero .hx.st-ci,.hero .pill.teal").count(), await page.locator(".rail li[aria-current] svg[data-icon=close]").count()], [0, 1], "its fresher facts say CI failed: the hero does too");
});

test("CI on the dock: a docked stack follows its members, and a conflict check on a CI page isn't drawn as CI", async page => {
  const three = agent => ["a", "b", "c"].map(n => ciPuck(n, {}, agent));
  await page.evaluate(s => { mc.update(s); dockToggle(Object.values(ui.dk).find(it => it.members)) }, {...SNAP, ts: 2, pucks: three({})});
  assert.equal(await page.locator("#dock .dockhx.st-ci .cimark").count(), 1);
  await page.evaluate(s => mc.update(s), {...SNAP, ts: 3, pucks: three({state: "working", type: "claude"})});
  assert.deepEqual([await page.locator("#dock .dockhx.st-working").count(), await page.locator("#dock .cimark").count(), await page.textContent("#dock .dlab")], [1, 0, "×3"]);
  await page.evaluate(s => { mc.update(s); openPage("z") }, {...SNAP, ts: 4, pucks: [ciPuck("z", {steps: ["mr_open", "ci_green", "no_conflicts"], step_index: 1, mr: {iid: 5, ref: "#5", state: "opened", pipeline: "running", conflicts: null}})]});
  assert.deepEqual(await page.$$eval(".rail li", es => es.map(e => e.querySelector("svg")?.dataset.icon)), ["check", "waiting", "working"], "only the CI step holds the hourglass");
});

test("CI on the dock: a stack keeps each member's own workspace, and its number when its lead loses the MR", async page => {
  const mr = {iid: 90, ref: "#90", title: "T", state: "opened", pipeline: "running", approvals_required: 0};
  const pair = (b, agent) => [ciPuck("same", {path: "/w/one", project: "acme/one"}), ciPuck("same", {path: "/w/two", project: "acme/two", ...b}, agent), ciPuck("third", {path: "/w/three"})];
  await page.evaluate(s => { mc.update(s); dockToggle(Object.values(ui.dk).find(it => it.members)) }, {...SNAP, ts: 2, pucks: pair()});
  await page.evaluate(s => mc.update(s), {...SNAP, ts: 3, pucks: pair({}, {state: "working", type: "claude"})});
  assert.deepEqual(await page.evaluate(() => ui.dock[0].item.members.map(m => m.path).sort()), ["/w/one", "/w/three", "/w/two"], "two projects' workspaces share a name");
  assert.equal(await page.locator("#dock .dockhx.st-working").count(), 1, "the one with the agent leads");
  await page.evaluate(s => { ui.dock = []; mc.update(s); dockToggle(Object.values(ui.dk).find(it => it.dup)) }, {...SNAP, ts: 4, pucks: [ciPuck("a", {mr}), ciPuck("b", {mr})]});
  assert.equal(await page.locator("#dock .dockhx.st-ci").count(), 1);
  await page.evaluate(s => mc.update(s), {...SNAP, ts: 5, pucks: [ciPuck("a", {mr}), ciPuck("b", {mr: {}, state: "needs", owner: "you"}, {state: "waiting", type: "claude", last: "Which?"})]});
  assert.equal(await page.locator("#dock .dockhx.st-needs").count(), 1);
  assert.ok((await page.textContent("#dock")).includes("#90"), "still under its number");
});

test("CI on the workspace page: a remembered reply never turns a finished pipeline teal again", async page => {
  const snap = (ts, pipeline) => ({...SNAP, ts, pucks: [ciPuck("open", {sig: "s" + ts, mr: {iid: 9, ref: "#9", title: "T", state: "opened", sha: "a", pipeline, approvals_required: 0}})]});
  const reply = extra => page.evaluate(x => mc.page({name: "open", req: window.__posts.filter(m => m.cmd === "page").at(-1).req, ...x}), extra);
  const teal = () => page.locator(".hero .hx.st-ci").count();
  const story = () => page.evaluate(() => { const fact = [...document.querySelectorAll(".wp aside.r *")].find(e => !e.children.length && e.textContent === "Pipeline").nextElementSibling, step = document.querySelectorAll(".rail li")[2];
    return {fact: fact.textContent.trim(), factIcon: fact.querySelector("svg")?.dataset.icon, step: step.querySelector(".n").textContent, stepIcon: step.querySelector("svg")?.dataset.icon} });
  const RUNNING = {fact: "running", factIcon: "waiting", step: "running", stepIcon: "waiting"}, DONE = {fact: "passed", factIcon: "done", step: "success", stepIcon: undefined};
  const open = s => page.evaluate(s => { mc.update(s); openPage("open") }, s);
  await open(snap(2, "running"));
  await reply({facts: {history: [], mr_live: {pipeline: "running"}}});
  assert.equal(await teal(), 1);
  assert.deepEqual(await story(), RUNNING);
  await page.evaluate(s => mc.update(s), snap(3, "success"));
  assert.equal(await teal(), 0, "the snapshot moved on: the reply before it doesn't count");
  assert.deepEqual(await story(), DONE);
  await page.evaluate(() => closePage());
  await open(snap(4, "success"));
  assert.equal(await teal(), 0, "reopened on what it remembers");
  await reply({error: "offline"});
  assert.equal(await teal(), 0, "and when the refresh fails");
  await page.evaluate(() => closePage());
  await open(snap(5, "running"));
  await page.evaluate(s => mc.update(s), snap(6, "success"));  // it finishes while the page still waits for its facts
  await reply({facts: {history: [], mr_live: {pipeline: "running"}}});
  assert.equal(await teal(), 0, "a reply asked for before it finished doesn't count either");
  assert.deepEqual(await story(), DONE, "nor anywhere else on the page");
  await page.evaluate(() => closePage());
  await open(snap(7, "success"));
  await page.evaluate(s => mc.update(s), snap(8, "running"));  // the other way: a new run starts while it waits
  await reply({facts: {history: [], mr_live: {pipeline: "success", pipeline_url: "https://e.example/1", jobs: [{name: "lint", status: "success"}, {name: "unit", status: "success"}]}}});
  assert.equal(await teal(), 1);
  assert.deepEqual(await story(), RUNNING, "the hero, the lifecycle and the Pipeline row tell one story");
  assert.equal(await page.locator('.wp a[href="https://e.example/1"]').count(), 0, "and don't link to the run before");
  const own = pipeline => snap(0, pipeline).pucks[0];  // the backend's own snapshot, inside its reply
  const late = async (ts, pipeline) => {  // the snapshot goes pending → running while the page waits; the reply was built on running
    await page.evaluate(() => closePage());
    await open(snap(ts, "pending"));
    await page.evaluate(s => mc.update(s), snap(ts + 1, "running"));
    await reply({facts: {history: [], puck: own("running"), mr_live: {pipeline, pipeline_url: "https://e.example/2", jobs: [{name: "unit", status: pipeline}]}}});
  };
  await late(9, "failed");
  assert.deepEqual([await teal(), (await story()).stepIcon, await page.locator('.wp a[href="https://e.example/2"]').count() > 0], [0, "close", true], "a failure newer than the snapshot counts");
  await late(11, "success");
  assert.deepEqual([await teal(), (await story()).factIcon], [0, "done"], "and so does a pass");
  for (const [at, verdict, fact] of [[21, "failed", "failed"], [31, "success", "1 of 1"]]) {  // closed and opened again before the next scan
    const reopen = async () => { await page.evaluate(() => { closePage(); openPage("open") }); await reply({error: "offline"}); return [await teal(), (await story()).fact.includes(fact)] };
    await late(at, verdict);
    assert.deepEqual(await reopen(), [0, true], verdict + " is remembered while the snapshot is the one it came after");
    await page.evaluate(([a, b]) => { closePage(); mc.update(a); mc.update(b) }, [snap(at + 2, "pending"), snap(at + 3, "running")]);
    await page.evaluate(() => openPage("open"));
    assert.deepEqual([await teal(), await story()], [1, RUNNING], "CI ran again since: " + verdict + " is old");
  }
  const pass = puck => reply({facts: {history: [], ...(puck && {puck}), mr_live: {pipeline: "success", pipeline_url: "https://e.example/1"}}});
  await page.evaluate(() => closePage());
  await open(snap(41, "running"));
  await page.evaluate(ss => ss.forEach(s => mc.update(s)), [snap(42, "success"), snap(43, "running")]);  // one run ends and the next starts while the page waits
  await pass(own("running"));
  assert.deepEqual([await teal(), await story()], [1, RUNNING], "the pass was the run before's");
  await page.evaluate(() => { closePage(); openPage("open") });
  assert.equal(await teal(), 1, "and isn't remembered as this one's");
  await page.evaluate(() => closePage());
  await open(snap(44, "pending"));
  await page.evaluate(s => mc.update(s), snap(45, "success"));  // the board never showed it running; the backend did
  await pass(own("running"));
  await page.evaluate(s => { closePage(); mc.update(s); openPage("open") }, snap(46, "running"));
  assert.deepEqual([await teal(), await story()], [1, RUNNING], "a run the board skipped isn't the one it shows next");
  await page.evaluate(() => closePage());
  await open(snap(47, "failed"));
  await page.evaluate(ss => ss.forEach(s => mc.update(s)), [snap(48, "success"), snap(49, "running")]);  // the board showed that pass itself, then the next run
  await pass(own("running"));
  assert.deepEqual([await teal(), await story()], [1, RUNNING], "a verdict the board has already moved past isn't news");
  const other = own("success"); other.mr = {...other.mr, iid: 10, ref: "#10"};
  await pass(other);
  assert.equal(await teal(), 1, "another MR's pass isn't this one's");
  const rerun = snap(16, "running"), old = own("running");
  rerun.pucks[0].mr.pipeline_url = "https://e.example/3"; old.mr.pipeline_url = "https://e.example/2";
  await page.evaluate(() => closePage());
  await open(snap(15, "pending"));
  await page.evaluate(s => mc.update(s), rerun);
  await reply({facts: {history: [], puck: old, mr_live: {pipeline: "success", pipeline_url: "https://e.example/2"}}});
  assert.deepEqual([await teal(), await story()], [1, RUNNING], "the run before on the same commit passed: this one still runs");
  await late(17, "running");
  assert.equal(await teal(), 1);
  await reply({facts: {history: [], puck: own("running"), mr_live: {pipeline: "running", jobs: [{name: "lint", status: "success"}, {name: "unit", status: "success"}]}}});
  assert.deepEqual([await teal(), await story()], [1, {...RUNNING, fact: "running · 2 of 2", step: "2 of 2"}], "the jobs so far passed, the pipeline still runs");
});

test("CI hex: its words read at 4.5:1 and its outline and track aren't the working blue, in every theme and appearance", async page => {
  await page.evaluate(s => mc.update(s), {...SNAP, ts: 2, pucks: [ciPuck("run"), ciPuck("agent", {}, {state: "working", type: "claude"})]});
  for (const theme of ["", "night", "phosphor"]) for (const look of ["light", "dark"]) {
    const [ci, work] = await page.evaluate(([theme, look]) => {
      const d = document.documentElement.dataset; if (theme) d.theme = theme; else delete d.theme; d.appearance = look;
      const rgb = v => v.match(/[\d.]+/g).slice(0, 3).map(Number), lum = v => { const [r, g, b] = rgb(v).map(x => (x /= 255) <= .04045 ? x / 12.92 : ((x + .055) / 1.055) ** 2.4); return .2126 * r + .7152 * g + .0722 * b };
      const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + .05) / (y + .05) };
      return ["run", "agent"].map(n => { const e = document.querySelector(`#main .cell[data-name="${n}"]`), cs = q => getComputedStyle(e.querySelector(q)), fill = cs(".body").fill;
        return {fill, line: cs(".body").stroke, prog: cs(".prog").stroke, worst: Math.min(...[".hname", ".hin span", ".hin b:not(.hname)", ".hin svg"].map(q => ratio(cs(q).color, fill))), prog_on: ratio(cs(".prog").stroke, fill)} });
    }, [theme, look]);
    const at = `${theme || "forest"} ${look}`;
    assert.ok(ci.worst >= 4.5 && ci.prog_on >= 3, `${at}: ${JSON.stringify(ci)}`);
    for (const k of ["fill", "line", "prog"]) assert.notEqual(ci[k], work[k], `${at} ${k}`);
  }
});

(async () => {
  const browser = await launchBrowser();
  let failed = 0;
  const mine = shard(tests);
  for (const t of mine) {
    const page = await boot(browser);
    try { await t.fn(page); assert.deepEqual(page._errs, [], "page errors: " + page._errs.join("; ")); console.log("ok  ", t.name) }
    catch (e) { failed++; console.log("FAIL", t.name, "\n    ", e.message.split("\n").join("\n     ")) }
    await page.close();
  }
  await browser.close();
  fs.rmSync(TERM_DIR, {recursive: true, force: true});
  console.log(`${mine.length - failed}/${mine.length} passed`);
  process.exit(failed ? 1 : 0);
})();
