// Run from the repo root. PERF_APP can point to a baseline app directory.
// Measures synchronous receive work through term.feed, excluding IPC and paint.
"use strict";
const fs = require("fs"), os = require("os"), path = require("path");
const {launchBrowser, ENGINE} = require("./js_harness.cjs");

async function measure(browser, url){
  const page = await browser.newPage({viewport: {width: 1200, height: 800}});
  try {
    await page.addInitScript(() => {
      window.webkit = {messageHandlers: {term: {postMessage(m){ if (m.cmd === "ready") window.ready = true }}}};
    });
    await page.goto(url);
    await page.waitForFunction(() => window.ready);
    await page.evaluate(() => { term.restore(null); term.workspaces({trees: []}) });
    await page.waitForTimeout(500);
    return await page.evaluate(() => {
      const t = cur.focus.t, id = cur.focus.id, feed = s => term.feed(id, btoa(s));
      const block = btoa("a".repeat(16384)), times = {};
      for (const mb of [1, 2, 4]) {
        const start = performance.now();
        feed("\x1b]52;c;");
        for (let i = 0; i < 64 * mb; i++) term.feed(id, block);
        feed("\x07");
        times[mb + "MiB"] = Math.round(performance.now() - start);
      }
      const lines = btoa("example output\r\n".repeat(300));
      const start = performance.now();
      for (let i = 0; i < 36; i++) term.feed(id, lines);
      const logMs = Math.round(performance.now() - start), history = t.getScrollbackLength();
      t.scrollToLine(100);
      feed("one more line\r\n");
      return {cols: t.cols, rows: t.rows, osc52Ms: times, logMs, history, viewport: t.viewportY};
    });
  } finally { await page.close() }
}
(async () => {
  const app = process.env.PERF_APP || "app", browser = await launchBrowser();
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "terminal-io-"));
  try {
    for (const file of ["terminal.html", "vendor/ghostty-web.js"]) {
      fs.copyFileSync(path.join(app, file), path.join(dir, path.basename(file)));
    }
    for (let i = 0; i < Number(process.env.PERF_SAMPLES || 3); i++) {
      console.log(JSON.stringify({engine: ENGINE, ...await measure(browser, "file://" + dir + "/terminal.html?side=1")}));
    }
  } finally { await browser.close(); fs.rmSync(dir, {recursive: true}) }
})().catch(e => { console.error(e); process.exitCode = 1 });
