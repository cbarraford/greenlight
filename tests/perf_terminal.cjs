// Synchronous WebView work through layout, excluding native IPC and compositor time.
"use strict";
const fs = require("fs"), path = require("path"), os = require("os"), assert = require("assert");
const {launchBrowser} = require("./js_harness.cjs");
const app = path.resolve(process.env.PERF_APP || path.join(__dirname, "../app"));
const samples = Number(process.env.PERF_SAMPLES || 30);
assert.ok(Number.isSafeInteger(samples) && samples > 0);
async function run(browser, url, size) {
  const page = await browser.newPage({viewport: {width: 1200, height: 800}});
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  await page.addInitScript(() => {
    window.webkit = {messageHandlers: {term: {postMessage(m) {
      if (m.cmd === "ready") window.ready = true;
      if (m.cmd === "title") window.latest = structuredClone(m);
    }}}};
  });
  await page.goto(url + "?side=1");
  await page.waitForFunction(() => window.ready);
  const result = await page.evaluate(({size, samples}) => {
    term.restore(null);
    const projects = Array.from({length: 12}, (_, i) => ({id: "p"+i, name: "Group "+i, dirs: ["/group/"+i], repos: []}));
    const rows = Array.from({length: size}, (_, i) => {
      const repo = Math.floor(i / 5), main = i % 5 === 0;
      return {ade: "orca", name: "ws"+i, branch: "branch"+i, project: "repo"+repo, main,
        path: (main ? "/group/"+(repo%12) : "/work")+"/ws"+i, agent: main ? "working" : "none"};
    });
    term.projects(projects);
    const timings = {};
    function measure(key, fn) {
      const t = performance.now();
      fn();
      void document.body.offsetHeight;
      (timings[key] ||= []).push(performance.now()-t);
    }
    measure("first", () => term.workspaces({trees: structuredClone(rows)}));
    for (let i = 0; i < samples; i++) {
      rows[1].agent = i%2 ? "none" : "working";
      const snapshot = structuredClone(rows);
      measure("refresh", () => term.workspaces({trees: snapshot}));
      measure("title", setTitle);
      measure("picker", () => pickProjects(true));
      $("dlg").querySelector("[data-esc]").click();
      void document.body.offsetHeight;
    }
    return {timings, list: window.latest.list, nodes: document.getElementsByTagName("*").length};
  }, {size, samples});
  assert.deepStrictEqual(errors, []);
  for (let i = 0; i < 12; i++) {
    const expected = Array.from({length: size/5}, (_, j) => j).filter(j => j%12 === i);
    assert.deepEqual(result.list[i].repos, expected.map(j => "repo"+j));
    assert.equal(result.list[i].paths.length, expected.length*5);
  }
  assert.equal(result.list.at(-1).paths.length, 0);
  assert.equal(result.list.reduce((n,p) => n+p.paths.length,0), size);
  assert.equal(result.list.reduce((n,p) => n+p.repos.length,0), size/5);
  assert.equal(result.list.reduce((n,p) => n+p.busy,0), size/5 + samples%2);
  for (const [key, values] of Object.entries(result.timings)) {
    values.sort((a,b) => a-b);
    const ms = q => +values[Math.ceil(q * values.length)-1].toFixed(2);
    console.log(JSON.stringify({size, key, nodes: result.nodes, n: values.length, p50: ms(.5), p95: ms(.95), p99: ms(.99), max: ms(1)}));
  }
  await page.close();
}
(async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "terminal-perf-"));
  const browser = await launchBrowser();
  try {
    for (const file of ["terminal.html","vendor/ghostty-web.js"]) fs.copyFileSync(path.join(app,file),path.join(dir,path.basename(file)));
    for (const size of [100,500]) await run(browser, "file://"+dir+"/terminal.html", size);
  } finally {
    await browser.close();
    fs.rmSync(dir, {recursive:true, force:true});
  }
})().catch(e => { console.error(e); process.exitCode = 1 });
