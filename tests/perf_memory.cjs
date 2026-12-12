// Chromium only. PERF_APP can point at a different checkout's app directory.
// PERF_REFRESHES extends the default 60 refreshes for longer retention checks.
// CDP counts detached nodes too. Post-GC growth catches row handlers retaining
// prior snapshots even when the visible row count stays constant.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs"), path = require("node:path"), os = require("node:os");
const {pathToFileURL} = require("node:url");
const {launchBrowser, ENGINE} = require("./js_harness.cjs");
const app = path.resolve(process.env.PERF_APP || path.join(__dirname, "../app"));
const refreshes = Number(process.env.PERF_REFRESHES || 60);
assert.ok(Number.isSafeInteger(refreshes) && refreshes >= 60, "PERF_REFRESHES must be an integer of at least 60");

async function sample(cdp) {
  await cdp.send("HeapProfiler.collectGarbage");
  const {nodes, jsEventListeners} = await cdp.send("Memory.getDOMCounters");
  const {usedSize} = await cdp.send("Runtime.getHeapUsage");
  return {nodes, listeners: jsEventListeners, heapKiB: Math.round(usedSize / 1024)};
}

async function metrics(cdp) {
  const {metrics} = await cdp.send("Performance.getMetrics");
  return Object.fromEntries(metrics.map(({name, value}) => [name, value]));
}

async function run(browser, file, terminal, rowCount = 50) {
  const page = await browser.newPage({viewport: {width: 1200, height: 800}});
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  await page.addInitScript(() => {
    window.webkit = {messageHandlers: {
      mc: {postMessage() {}},
      term: {postMessage(m) { if (m.cmd === "ready") window.ready = true }}
    }};
  });
  await page.goto(pathToFileURL(file).href + (terminal ? "?side=1" : ""));
  if (terminal) await page.waitForFunction(() => window.ready);
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("Performance.enable");
  await page.evaluate(({terminal, rowCount}) => {
    if (terminal) term.restore(null);
    else ui.view = "list";
    const data = Array.from({length: rowCount}, (_, i) => ({
      name: "ws" + i, path: "/work/ws" + i, ade: "orca", project: "repo", branch: "feature-" + i,
      state: "working", why: "running tests", step: "ci_green", steps: ["mr_open", "ci_green"], moves: [],
      agent: terminal ? "working" : {state: "working", type: "claude", tool: "Bash"},
      mr: {iid: i+1, ref: "!" + (i+1), title: "Work " + i, pipeline: "running", state: "opened"}
    }));
    let rev = 0;
    window.refreshBench = () => {
      // Preserve the original small-list churn. On the long board, replace a row in
      // view and a deferred row, and regularly detach and restore the filtered set.
      const row = data[rev++ % (rowCount > 50 ? 8 : rowCount)];
      row.name = "ws-replacement-" + rev;
      row.path = "/work/" + row.name;
      row.branch = row.mr.title = "change-" + rev;
      if (terminal) term.workspaces({trees: structuredClone(data)});
      else {
        if (rowCount > 50) data.at(-1).mr.title = "hidden-" + rev;
        if (rowCount > 50 && rev % 5 === 0) setSearch("replacement");
        mc.update({ts: Date.now()/1000, rev: "stream:" + rev, pucks: structuredClone(data)});
        if (ui.q) setSearch("");
      }
      const rows = document.querySelectorAll(terminal ? "#tree .ws:not([data-host])" : "#main article.lrow");
      if (rows.length !== data.length || ![...rows].some(r => r.textContent.includes(row.branch)))
        throw Error("Missing refresh " + rev + ", rows " + rows.length);
      if (rowCount > 50 && !rows[rows.length-1].getAttribute("aria-label")?.includes("hidden-" + rev))
        throw Error("Stale deferred row " + rev);
      void document.body.offsetHeight;
    };
  }, {terminal, rowCount});
  const samples = [];
  for (let i = -5; i <= refreshes; i++) {
    await page.evaluate(() => window.refreshBench());
    if (i % 20 === 0) samples.push(await sample(cdp));
  }
  const start = await metrics(cdp);
  await page.waitForTimeout(3100);
  const end = await metrics(cdp);
  const ms = key => Math.round(1000 * (end[key] - start[key]));
  const idle = {elapsedMs: ms("Timestamp"), scriptMs: ms("ScriptDuration"),
    taskMs: ms("TaskDuration"), layouts: end.LayoutCount - start.LayoutCount};
  const afterIdle = await sample(cdp);
  console.log(JSON.stringify({page: path.basename(file), rowCount, refreshes, samples, idle, afterIdle}));
  await page.close();
  assert.deepEqual(errors, []);
  return {before: samples[0], afterIdle, idle};
}

(async () => {
  assert.equal(ENGINE, "chromium");
  const browser = await launchBrowser();
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gl-memory-"));
  try {
    for (const file of ["terminal.html", "vendor/ghostty-web.js"])
      fs.copyFileSync(path.join(app, file), path.join(dir, path.basename(file)));
    const results = [
      await run(browser, path.join(dir, "terminal.html"), true),
      await run(browser, path.join(app, "dashboard.html"), false),
      await run(browser, path.join(app, "dashboard.html"), false, 1000)
    ];
    assert.ok(results[2].afterIdle.listeners < 100, "long list installed per-row handlers");
    for (const {before, afterIdle, idle} of results) {
      // Allow JIT warmup and timer ticks. Timing varies with host load.
      assert.ok(idle.layouts < 10, "repeated idle layout");
      assert.ok(afterIdle.heapKiB < before.heapKiB + 1024, "retained JS heap growth >= 1 MiB");
      assert.ok(afterIdle.nodes < before.nodes * 1.25, "retained DOM growth >= 25%");
      assert.ok(afterIdle.listeners < before.listeners * 1.25, "retained listener growth >= 25%");
    }
  } finally {
    await browser.close();
    fs.rmSync(dir, {recursive: true, force: true});
  }
})().catch(e => { console.error(e); process.exitCode = 1 });
