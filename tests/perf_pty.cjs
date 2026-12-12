// node tests/perf_pty.cjs [with PERF_APP pointing to another app/ checkout]
// Headless browser only. No native IPC, shell startup, PTY echo, paint or compositor.
// Timings in ms for synchronous open/switch through layout, keydown capture to
// mock bridge, and base64 batch delivery through Ghostty's synchronous write.
"use strict";
const fs = require("fs"), path = require("path"), os = require("os"), assert = require("assert");
const {pathToFileURL} = require("url");
const {launchBrowser, ENGINE} = require("./js_harness.cjs");
const app = path.resolve(process.env.PERF_APP || path.join(__dirname, "../app"));
const samples = Number(process.env.PERF_SAMPLES || 30);
assert.ok(Number.isSafeInteger(samples) && samples > 0);

async function run(browser, url) {
  const page = await browser.newPage({viewport: {width: 1200, height: 800}, colorScheme: "dark"});
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  await page.addInitScript(() => {
    window.metrics = {open: [], switch: [], key: [], feed32KiB: []};
    window.opens = [];
    window.keys = [];
    let start;
    window.addEventListener("keydown", () => { start = performance.now() }, true);
    window.webkit = {messageHandlers: {term: {postMessage(m) {
      if (m.cmd === "ready") window.ready = true;
      if (m.cmd === "open") window.opens.push(m.id);
      if (m.cmd === "error") throw Error(m.text);
      if (m.cmd === "in") {
        metrics.key.push(performance.now() - start);
        keys.push([m.id, m.d]);
      }
    }}}};
  });
  await page.goto(url + "?side=1");
  await page.waitForFunction(() => window.ready);
  await page.evaluate(() => {
    term.restore(null);
    term.workspaces({trees: Array.from({length: 100}, (_, i) => ({
      ade: "orca", name: "ws"+i, branch: "branch"+i, project: "repo"+Math.floor(i/5),
      main: i%5 === 0, path: "/work/ws"+i, agent: "none"
    }))});
  });
  const id = await page.evaluate(async n => {
    const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
    const live = [];
    for (let i = 0; i < 10; i++) {
      await frame();
      const before = opens.length, start = performance.now();
      newTab("/work/ws1");
      void document.body.offsetHeight;
      metrics.open.push(performance.now() - start);
      if (opens.length !== before+1 || opens.at(-1) !== cur.focus.id || live.includes(cur)) throw Error("open");
      live.push(cur);
      term.feed(cur.focus.id, btoa("shell "+i+" ready\r\n"));
    }
    for (let i = 0; i < n; i++) {
      await frame();
      const tab = live[i % live.length];
      if (tab === cur) throw Error("no switch");
      const start = performance.now();
      show(tab);
      void document.body.offsetHeight;
      metrics.switch.push(performance.now() - start);
      if (cur !== tab || !tab.r.contains(document.activeElement)) throw Error("focus");
    }
    return cur.focus.id;
  }, samples);
  const input = "greenlight".repeat(Math.ceil(samples/10)).slice(0, samples);
  await page.keyboard.type(input);
  assert.deepStrictEqual(await page.evaluate(() => keys), [...input].map(c => [id, c]));
  const timings = await page.evaluate(async n => {
    const p = cur.focus;
    const line = "\x1b[32mPASS\x1b[0m ".padEnd(56, "."); // ASCII bytes
    const body = (line + "    ok\r\n").repeat(64);
    if (body.length !== 4096) throw Error("chunk size");
    const chunk = btoa(body);
    for (let i = 0; i < n; i++) {
      await new Promise(resolve => requestAnimationFrame(resolve));
      const marker = "batch-"+i+"!";
      const batch = Array.from({length: 8}, () => [p.id, chunk]);
      batch[7][1] = btoa(body.slice(0, -64) + marker.padEnd(62) + "\r\n");
      const start = performance.now();
      term.feedBatch(batch);
      metrics.feed32KiB.push(performance.now() - start);
      const b = p.t.buffer.active;
      if (!b.getLine(b.length - 2)?.translateToString(true).includes(marker)) throw Error("missing "+marker);
    }
    return metrics;
  }, samples);
  assert.deepStrictEqual(errors, []);
  for (const [key, values] of Object.entries(timings)) {
    assert.equal(values.length, key === "open" ? 10 : samples);
    assert.ok(values.every(Number.isFinite));
    values.sort((a,b) => a-b);
    const ms = q => +values[Math.ceil(q * values.length)-1].toFixed(2);
    console.log(JSON.stringify({engine: ENGINE, key, n: values.length, p50: ms(.5), p95: ms(.95), p99: ms(.99), max: ms(1)}));
  }
  await page.close();
}
(async () => {
  const browser = await launchBrowser();
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "pty-perf-"));
  try {
    for (const file of ["terminal.html","vendor/ghostty-web.js"]) fs.copyFileSync(path.join(app,file),path.join(dir,path.basename(file)));
    await run(browser, pathToFileURL(path.join(dir,"terminal.html")).href);
  } finally {
    await browser.close();
    fs.rmSync(dir, {recursive:true, force:true});
  }
})().catch(e => { console.error(e); process.exitCode = 1 });
