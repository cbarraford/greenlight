// PERF_APP=app PERF_SAMPLES=100 node tests/perf_journeys.cjs
// Synthetic dashboard journeys. Fresh contexts in a warm browser, immediate mock replies.
// Frame intervals include scheduling and rendering opportunities, not actual display time.
// No native chat, IPC, backend, or real input latency. Timings are descriptive only.
"use strict";
const assert = require("node:assert/strict");
const path = require("node:path");
const {pathToFileURL} = require("node:url");
const {launchBrowser, ENGINE} = require("./js_harness.cjs");
const app = path.resolve(process.env.PERF_APP || path.join(__dirname, "../app"));
const samples = Number(process.env.PERF_SAMPLES || 100);
assert.ok(Number.isSafeInteger(samples) && samples > 0);

function report(key, values) {
  values.sort((a,b) => a-b);
  const ms = q => +values[Math.ceil(q * values.length)-1].toFixed(2);
  console.log(JSON.stringify({engine: ENGINE, key, n: values.length, unit: "ms",
    p50: ms(.5), p95: ms(.95), p99: ms(.99), max: ms(1)}));
}

async function boot(browser, errors) {
  const page = await browser.newPage({viewport: {width: 1280, height: 860}});
  page.on("pageerror", e => errors.push(e.message));
  await page.addInitScript(() => {
    window.webkit = {messageHandlers: {mc: {postMessage(m) {
      if (m.cmd === "page") window.lastPage = m;
    }}}};
    window.addEventListener("load", () => {
      ui.view = "list";
      const pucks = Array.from({length: 200}, (_, i) => ({
        name: "project-" + i, project: "example/app", path: "/w/" + i,
        state: "working", why: "running tests", step: "ci_green", step_index: 1,
        steps: ["mr_open", "ci_green", "merge"], moves: [],
        agent: {state: "working", type: "claude", tool: "Bash", input: "make test", since: 1700000000000},
        mr: {iid: i + 1, ref: "!" + (i + 1), title: "Work " + i, pipeline: "running", state: "opened"}
      }));
      mc.update({ts: Date.now()/1000, pucks});
      requestAnimationFrame(() => requestAnimationFrame(() => {
        const q = document.getElementById("q");
        q.focus();
        if (q === document.activeElement && document.querySelectorAll("article.lrow").length === 200)
          window.listReadyMs = performance.now();
      }));
    });
  });
  await page.goto(pathToFileURL(path.join(app, "dashboard.html")).href);
  await page.waitForFunction(() => window.listReadyMs, null, {timeout: 5000});
  return page;
}

async function journeys(n) {
  const timings = {};
  const check = (ok, msg) => { if (!ok) throw new Error(msg) };
  const frame = () => new Promise(resolve => requestAnimationFrame(() => resolve(performance.now())));
  async function measure(key, act, verify) {
    const work = [], intervals = [];
    await frame();
    for (let i = 0; i < n; i++) {
      const start = performance.now();
      act(i);
      void document.body.offsetHeight;
      work.push(performance.now() - start);
      intervals.push(await frame() - start);
      verify(i);
    }
    timings[key + "_layout"] = work;
    timings[key + "_frame"] = intervals;
  }
  const main = document.getElementById("main");
  const q = document.getElementById("q");
  await measure("search", i => {
    q.value = i % 2 ? "" : "project-195";
    q.dispatchEvent(new Event("input", {bubbles: true}));
  }, i => {
    const rows = main.querySelectorAll("article.lrow");
    check(i % 2 ? rows.length === 200 : rows.length === 1 && rows[0].dataset.name === "project-195", "search");
  });
  setSearch("");
  await measure("scroll", i => { main.scrollTop = 80 * (1 + i % 50) },
    i => check(main.scrollTop === 80 * (1 + i % 50), "scroll"));
  await measure("switch", i => {
    const name = "project-" + i % 2;
    openPage(name);
    check(window.lastPage.name === name, "workspace request");
    mc.page({name, req: window.lastPage.req, designed: i+1, facts: {history: []},
      layout: {tiles: [{widget: "stat", title: "Run", props: {value: "result-" + i}}]}});
  }, i => check(main.querySelector(".ins").textContent.includes("result-" + i), "workspace content"));
  closePage();
  const name = "project-0";
  const entry = i => ({id: "s1:" + i, role: "assistant", text: "Task output " + i});
  const history = Array.from({length: 500}, (_, i) => entry(i));
  openOut(name);
  mc.transcript({name, entries: history.slice(), before: null});
  const list = document.getElementById("aout-list"), log = document.getElementById("aout-log");
  await measure("transcript", i => {
    pollOut();
    history.push(entry(500+i));
    mc.transcript({name, entries: history.slice(-20), before: null});
  }, i => {
    check(list.children.length === 500 && list.lastElementChild.textContent.includes(entry(500+i).text), "append");
    check(log.scrollHeight - log.scrollTop - log.clientHeight <= 2, "follow");
  });
  return timings;
}

(async () => {
  const browser = await launchBrowser(), errors = [], opens = [];
  try {
    const navigations = Math.min(samples, 12);
    for (let i = 0; i < navigations; i++) {
      const page = await boot(browser, errors);
      opens.push(await page.evaluate(() => window.listReadyMs));
      if (i === navigations-1) {
        report("navigation_to_focus", opens);
        const timings = await page.evaluate(journeys, samples);
        for (const [key, values] of Object.entries(timings)) report(key, values);
      }
      await page.close();
      assert.deepEqual(errors, []);
    }
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exitCode = 1 });
