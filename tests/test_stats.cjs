// Headless checks for dashboard.html's Stats sheet (dash.py stats → mc.stats): opt-in from the footer, the 7d/30d window,
// the spend chart and scorecard in tabular figures, Claude's exact cost kept apart from other harnesses' tokens, and empty
// or failed telemetry handled without an error.
//
//   NODE_PATH=…/node_modules node tests/test_stats.cjs
const path = require("path"), assert = require("assert");
const { launchBrowser } = require("./js_harness.cjs");

const PAGE = "file://" + path.join(__dirname, "../app/", "dashboard.html");
const SNAP = {ts: Date.now() / 1000, scanned: Date.now() / 1000, pucks: []};
const card = (harness, model, o = {}) => ({harness, model, dispatches: 0, workspaces: 0, retries: 0,
  audit: {n: 0, pass_rate: null, first_n: 0, first_pass_rate: null}, verify: {n: 0, pass_rate: null, score_n: 0, avg_score: null},
  rounds: {n: 0, avg: null}, turns: 0, in_tokens: 0, out_tokens: 0, cost_cents: null, cost_n: 0, ...o});
const DATA = (window = "7d") => ({window, since: 0, until: 1, days: 7, sources: {events: 40, runs: 3, decisions: 2, dispatches: 5},
  spend: {rows: [
    {harness: "claude", model: "opus", repo_h: "ab12cd34ef", repo: "acme/widgets", source: "chat", n: 4, in_tokens: 120000, out_tokens: 8000, cost_cents: 1234.5, cost_n: 4},
    {harness: "codex", model: "gpt-5", repo_h: null, repo: null, source: "chat", n: 2, in_tokens: 900000, out_tokens: 40000, cost_cents: null, cost_n: 0}],
    tokens_by_harness: {claude: {n: 4, in_tokens: 120000, out_tokens: 8000}, codex: {n: 2, in_tokens: 900000, out_tokens: 40000}},
    claude_usd: 12.345, claude_cost_n: 4},
  scorecard: [
    card("claude", "default", {dispatches: 2, workspaces: 1, audit: {n: 1, pass_rate: 1, first_n: 1, first_pass_rate: 1},
      verify: {n: 1, pass_rate: 1, score_n: 1, avg_score: 4.5}, rounds: {n: 1, avg: 2}, turns: 4, in_tokens: 120000, out_tokens: 8000, cost_cents: 1234.5, cost_n: 4}),
    card("codex", "default", {dispatches: 3, workspaces: 1, retries: 2, audit: {n: 2, pass_rate: .5, first_n: 1, first_pass_rate: 0},
      turns: 2, in_tokens: 900000, out_tokens: 40000})],
  steps: [], dwell: {steps: [{step: "threads", n: 2, p50: 3600, p95: 7200, asks: 1, answer: {n: 1}}, {step: "ci_green", n: 1, p50: 1200, p95: 1200, asks: 0, answer: {n: 0}}], by_repo: []},
  hotspots: [{step: "threads", repo_h: "ba12cd34ef", repo: null, harness: "codex", retries: 2, workspaces: 1, worst: 3}]});
const EMPTY = window => ({window, sources: {events: 0, runs: 0, decisions: 0, dispatches: 0}, spend: {rows: [], tokens_by_harness: {}, claude_usd: null, claude_cost_n: 0},
  scorecard: [], steps: [], dwell: {steps: [], by_repo: []}, hotspots: []});

const tests = [];
const test = (name, fn) => tests.push({name, fn});
async function boot(browser){
  const page = await browser.newPage({viewport: {width: 1300, height: 900}});
  await page.addInitScript(() => {
    window.__posts = [];
    window.webkit = {messageHandlers: {mc: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}};
  });
  const errs = []; page.on("pageerror", e => errs.push(e.message)); page._errs = errs;
  await page.goto(PAGE);
  await page.evaluate(s => window.mc.update(s), SNAP);
  return page;
}
const asks = page => page.evaluate(() => window.__posts.filter(m => m.cmd === "stats"));
async function open(page, data = DATA()){
  await page.click("#stats-btn");
  await page.waitForSelector("#stats .sheet[role=dialog]");
  if (data) await page.evaluate(d => window.mc.stats(d), data);
}

test("the sheet is opt-in: nothing asked until the footer's Stats opens it", async page => {
  assert.equal(await page.$("#stats"), null, "the sheet is open on the board");
  assert.deepEqual(await asks(page), []);
  assert.equal(await page.getAttribute("#stats-btn", "aria-expanded"), "false");
  await open(page, null);
  assert.deepEqual((await asks(page)).map(m => m.window), ["7d"]);
  assert.equal(await page.getAttribute("#stats .sheet", "aria-modal"), "true");
  assert.ok(await page.$("#stats [aria-busy=true]"), "no loading state before the answer");
  assert.equal(await page.locator("#stats [aria-busy=true] .ssec").count(), 4, "loading omitted Stats sections");
  for (const colorScheme of ["light", "dark"]) {
    await page.emulateMedia({colorScheme});
    assert.ok(await page.$eval("#stats .ssec i", e =>
      getComputedStyle(e).backgroundColor !== getComputedStyle(e.closest(".sheet")).backgroundColor), "invisible " + colorScheme + " placeholder");
  }
  assert.equal(await page.getAttribute("#stats-btn", "aria-expanded"), "true");
});

test("spend chart, scorecard and lists render in tabular figures", async page => {
  await open(page);
  assert.equal(await page.$$eval("#stats .srow", gs => gs.length), 2, "one bar per repo and harness");
  assert.equal(await page.$eval("#stats .sheet", e => getComputedStyle(e).fontVariantNumeric), "tabular-nums");
  for (const sel of ["#stats-score td", "#stats-steps li", "#stats-usd b"])
    assert.equal(await page.$eval(sel, e => getComputedStyle(e).fontVariantNumeric), "tabular-nums", sel);
  assert.equal(await page.$eval("#stats .schart", e => getComputedStyle(e).fontVariantNumeric), "tabular-nums");
  const rows = await page.$$eval("#stats-score tbody tr", rs => rs.map(r => [...r.children].map(c => c.textContent)));
  assert.equal(rows.length, 2);
  assert.deepEqual(rows[0].slice(0, 5), ["claude", "2", "100%n 1", "4.5 / 5n 1", "2.0n 1"], "every rate carries its n");
  assert.deepEqual(rows[1].slice(2, 5), ["0%n 1", "—", "—"], "no samples: a dash, never a number");
  assert.match(await page.textContent("#stats-steps"), /threads.*p50 1h · p95 2h.*n 2.*1 question/);
  assert.match(await page.textContent("#stats-spots"), /threads.*Unnamed repo · codex.*2 retries.*on 1 workspace/);
});

test("Claude's exact cost is kept apart from other harnesses' tokens", async page => {
  await open(page);
  assert.match(await page.textContent("#stats-usd"), /\$12\.35USD \(Claude exact\)4 runs reported a cost/);
  const bars = await page.$$eval("#stats .srow", gs => Object.fromEntries(gs.map(g => [g.dataset.harness, g.querySelector(".sval").textContent])));
  assert.equal(bars.claude, "128k tokens$12.35");
  assert.equal(await page.textContent('#stats .srow[data-harness="claude"] .scost'), "$12.35");
  assert.equal(bars.codex, "940k tokens", "codex's tokens got a price");
  const cost = await page.$$eval("#stats-score tbody tr", rs => Object.fromEntries(rs.map(r => [r.dataset.harness, r.lastElementChild.textContent])));
  assert.deepEqual(cost, {claude: "$12.35", codex: "—"});
  assert.match(await page.textContent("#stats"), /Only Claude reports its own cost/);
});

test("tiny token totals stay visible without drawing a bar for zero", async page => {
  const d = DATA();
  d.spend.rows.push({harness:"agy", in_tokens:1}, {harness:"gemini", in_tokens:0});
  await open(page, d);
  const widths = await page.$$eval("#stats .srow rect", bars => bars.map(b => Number(b.getAttribute("width"))));
  assert.ok(widths[2] > 0 && widths[2] < 1);
  assert.equal(widths[3], 0);
  assert.deepEqual(await page.$$eval("#stats .srow .sstart", marks => marks.map(m => m.closest(".srow").dataset.harness)), ["agy"]);
  assert.equal(await page.textContent("#stats .srow[data-harness=agy] .sval"), "1 token");
});

test("wait bars share a scale, mark the median and omit question-only times", async page => {
  const d = DATA();
  d.dwell.steps.push({step:"reviewed", n:3, p50:1, p95:10}, {step:"unknown", asks:3, n:0});
  await open(page, d);
  const bars = await page.$$eval("#stats-steps svg", els => els.map(el =>
    ["rect", ".smedian"].map((tag, i) => Number(el.querySelector(tag).getAttribute(i ? "x1" : "width")))));
  assert.deepEqual(bars, [[100, 50], [16.667, 16.667], [1000/7200, 100/7200]]);
  assert.equal(await page.textContent("#stats-steps li:last-child"), "unknown3 questions");
  assert.deepEqual(await page.$$eval(".stats .stile b", els => els.map(e => e.textContent)), ["$12.35","1.07M","2h","2"]);
});

test("a one-second wait beside a week stays distinct from zero", async page => {
  const d = DATA();
  d.dwell.steps = [604800, 1, 0].map((p95, i) => ({step:"step" + i, n:1, p50:p95, p95}));
  await open(page, d);
  const widths = await page.$$eval("#stats-steps rect", bars => bars.map(b => Number(b.getAttribute("width"))));
  assert.equal(widths[1], 100/604800);
  assert.equal(widths[2], 0);
  assert.ok(await page.$eval("#stats-steps li:nth-child(2) .sstart", m =>
    parseFloat(getComputedStyle(m).strokeWidth) > parseFloat(getComputedStyle(m.nextElementSibling).strokeWidth)));
  assert.equal(await page.$("#stats-steps li:last-child .sstart"), null);
  assert.ok(await page.$$eval("#stats-steps svg", bars => bars.every(b =>
    b.querySelector(".smedian").getAttribute("x1") === b.querySelector("rect").getAttribute("width"))), "equal p50 and p95 diverged");
});

test("long model names and large counts leave all scorecard columns visible", async page => {
  const d = DATA();
  const c = d.scorecard[0];
  c.model = "model".repeat(20);
  c.dispatches = 200_000_000;
  c.retries = c.audit.first_n = c.verify.score_n = c.rounds.n = 100_000_000;
  c.in_tokens = 12_345_678_901_234;
  c.cost_cents = 12_345_678_901;
  await open(page, d);
  for (const width of [1280, 900, 821, 480]) {
    await page.setViewportSize({width, height:900});
    assert.ok(await page.$eval(".sheet.stats", e => e.scrollWidth <= e.clientWidth), "sheet overflow at " + width);
    assert.ok(await page.$eval("#stats-score", e => e.getBoundingClientRect().right <= e.closest(".sheet").getBoundingClientRect().right));
    assert.equal(await page.getAttribute("#stats-score td:last-child", "data-label"), "Claude USD");
  }
});

test("the window toggles between 7 and 30 days, and a late answer for the other window is dropped", async page => {
  await open(page);
  await page.click("#stats [data-window='30d']");
  assert.deepEqual((await asks(page)).map(m => m.window), ["7d", "30d"]);
  assert.equal(await page.getAttribute("#stats [data-window='30d']", "aria-pressed"), "true");
  await page.evaluate(d => window.mc.stats(d), DATA("7d"));
  assert.ok(await page.$("#stats [aria-busy=true]"), "the 7-day answer was shown in the 30-day window");
  await page.evaluate(d => window.mc.stats(d), EMPTY("30d"));
  assert.match(await page.textContent("#stats-empty"), /Nothing recorded in the last 30 days/);
});

test("empty telemetry shows a calm empty state, and a failure offers Retry", async page => {
  await open(page, EMPTY("7d"));
  assert.match(await page.textContent("#stats-empty"), /Nothing recorded in the last 7 days/);
  assert.equal(await page.$("#stats .schart"), null);
  await page.evaluate(() => window.mc.stats({window: "7d", error: "this Mac didn't answer (exit 255)"}));
  assert.equal(await page.$("#stats [role=alert]"), null, "an error replaced data it already had");
  await page.keyboard.press("Escape");
  await open(page, {window: "7d", error: "this Mac didn't answer (exit 255)"});
  assert.match(await page.textContent("#stats [role=alert]"), /Couldn't load stats: this Mac didn't answer/);
  await page.click("#stats-retry-btn");
  assert.equal((await asks(page)).length, 3);
  await page.evaluate(d => window.mc.stats(d), DATA());
  assert.equal(await page.$$eval("#stats-score tbody tr", rs => rs.length), 2);
});

test("Escape, the close button and the backdrop close it and focus returns to Stats", async page => {
  await open(page);
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#stats"), null);
  assert.equal(await page.evaluate(() => document.activeElement.id), "stats-btn");
  await open(page);
  await page.click("#stats button[aria-label=Close]");
  assert.equal(await page.$("#stats"), null);
  await open(page);
  await page.mouse.click(5, 5);
  assert.equal(await page.$("#stats"), null);
  await page.evaluate(d => window.mc.stats(d), DATA());  // an answer after it closed: ignored
  assert.equal(await page.$("#stats"), null);
});

test("snapshot refreshes keep the Stats sheet mounted, focus stays trapped and '/' does not steal focus", async page => {
  await open(page);
  await page.evaluate(s => window.mc.update(s), {...SNAP, ts: Date.now() / 1000 + 5});
  assert.ok(await page.$("#stats .sheet"), "snapshot refresh removed the Stats sheet");
  assert.equal(await page.getAttribute("#stats-btn", "aria-expanded"), "true");
  await page.click("#stats [data-window='30d']");
  assert.equal(await page.evaluate(() => document.activeElement?.dataset?.window), "30d", "toggling window dropped focus");
  await page.keyboard.press("/");
  assert.notEqual(await page.evaluate(() => document.activeElement?.id), "q", "'/' stole focus to background search");
  await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => document.activeElement?.getAttribute("aria-label")), "Close", "Tab skipped the close control");
  await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => document.activeElement?.dataset?.window), "7d", "Tab did not wrap within Stats");
  await page.keyboard.press("Shift+Tab");
  assert.equal(await page.evaluate(() => document.activeElement?.getAttribute("aria-label")), "Close", "Shift+Tab did not wrap within Stats");
  await page.evaluate(() => document.body.focus());
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#stats"), null, "global Escape did not close Stats");
});

async function scrollStatsToBottom(page){
  await page.waitForFunction(() => !document.querySelector(".sheet.stats").getAnimations().length);
  await page.mouse.move(240, 300);
  await page.mouse.wheel(0, 10000);
  await page.waitForFunction(() => {
    const s = document.querySelector(".sheet.stats");
    return s.scrollTop > 0 && s.scrollHeight - s.clientHeight - s.scrollTop <= 1;
  });
  await page.waitForTimeout(120); // let WebKit finish the wheel gesture
}

test("changing ranges at the bottom reveals the new summary and keeps focus", async page => {
  await page.setViewportSize({width:480, height:550});
  await open(page);
  for (const w of ["30d", "7d"]) {
    await scrollStatsToBottom(page);
    await page.evaluate(s => window.mc.update(s), SNAP);
    assert.ok(await page.$eval(".sheet.stats", s => s.scrollTop > 0));
    await page.click(`#stats [data-window="${w}"]`);
    const data = DATA(w);
    if (w === "30d") data.dwell.steps[0].p95 = 604800;
    await page.evaluate(d => window.mc.stats(d), data);
    assert.equal(await page.evaluate(() => document.activeElement.dataset.window), w);
    assert.equal(await page.textContent(".stats .stile:nth-child(3) b"), w === "30d" ? "7d" : "2h");
    assert.ok(await page.$eval(".sheet.stats", s => {
      const tiles = s.querySelector(".stiles").getBoundingClientRect();
      return s.scrollTop === 0 && tiles.top >= s.querySelector(".shd").getBoundingClientRect().bottom &&
        tiles.bottom <= s.getBoundingClientRect().bottom;
    }), w + " summary hidden");
  }
});

test("the clipped scorecard header scrolls with the narrow table", async page => {
  await page.setViewportSize({width:480, height:420});
  const data = DATA(); data.scorecard = Array(12).fill(data.scorecard[0]);
  await open(page, data);
  await scrollStatsToBottom(page);
  await page.$eval("#stats-score thead th", th => th.scrollIntoView({block:"center"}));
  assert.ok(await page.$eval("#stats-score tbody tr", row => {
    const top = row.getBoundingClientRect().top;
    return top >= document.querySelector(".stats .shd").getBoundingClientRect().bottom &&
      top < row.closest(".sheet").getBoundingClientRect().bottom;
  }));
});

test("the active window control survives a click and its stats response", async page => {
  await open(page);
  const windowButton = await page.$("#stats [data-window='30d']");
  await page.click("#stats [data-window='30d']");
  assert.equal(await windowButton.evaluate(button => button.isConnected), true, "window click replaced its control");
  assert.equal(await page.evaluate(() => document.activeElement?.dataset?.window), "30d", "window click lost focus");
  await page.evaluate(d => window.mc.stats(d), DATA("30d"));
  assert.equal(await windowButton.evaluate(button => button.isConnected), true, "stats response replaced its control");
  assert.equal(await page.evaluate(() => document.activeElement?.dataset?.window), "30d", "stats response lost focus");
  assert.equal(await page.getAttribute("#stats [data-window='30d']", "aria-pressed"), "true");
  await page.click("#stats [data-window='7d']");
  assert.equal(await page.evaluate(() => document.activeElement?.dataset?.window), "7d", "returning to 7 days lost focus");
});

test("Retry and blurred focus keep Tab trapped inside the Stats sheet", async page => {
  await open(page, {window: "7d", error: "this Mac didn't answer (exit 255)"});
  await page.click("#stats-retry-btn");
  assert.ok(await page.evaluate(() => document.querySelector("#stats .sheet")?.contains(document.activeElement)), "Retry click dropped focus outside Stats");
  await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => document.activeElement?.dataset?.window), "7d", "Tab after Retry escaped Stats");
  await page.evaluate(() => window.mc.stats({window: "7d", error: "still offline"}));
  await page.evaluate(() => { document.activeElement?.blur(); document.getElementById("stats-retry-btn").click() });
  assert.ok(await page.evaluate(() => document.querySelector("#stats .sheet")?.contains(document.activeElement)), "blurred Retry click left focus outside Stats");
  await page.evaluate(d => window.mc.stats(d), DATA());
  await page.evaluate(() => document.activeElement?.blur());
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "blur did not move focus to body");
  await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => document.activeElement?.dataset?.window), "7d", "Tab from body escaped Stats");
  await page.evaluate(() => document.activeElement?.blur());
  await page.keyboard.press("Shift+Tab");
  assert.equal(await page.evaluate(() => document.activeElement?.getAttribute("aria-label")), "Close", "Shift+Tab from body escaped Stats");
});

test("long repo names keep harness labels visible and narrow retry rows do not wrap counts", async page => {
  await page.setViewportSize({width: 480, height: 900});
  const d = DATA();
  d.spend.rows[0].repo = "acme/extremely-long-repository-name-for-testing-truncation";
  d.hotspots[0].repo = "acme/extremely-long-repository-name-for-testing-truncation";
  await open(page, d);
  const harnessBox = await page.locator("#stats .srow[data-harness=claude] .sharn").boundingBox();
  const sheetBox = await page.locator("#stats .sheet").boundingBox();
  assert.ok(harnessBox && harnessBox.width > 20 && harnessBox.x + harnessBox.width <= sheetBox.x + sheetBox.width, "harness label clipped");
  const metHeights = await page.$$eval("#stats-spots .smet", els => els.map(e => e.getBoundingClientRect().height));
  assert.ok(metHeights.every(h => h < 28), "hotspot metrics wrapped across multiple lines: " + metHeights);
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
