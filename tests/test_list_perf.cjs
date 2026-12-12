// node tests/test_list_perf.cjs — timings are descriptive. DOM churn is the regression gate.
"use strict";
const assert = require("node:assert/strict");
const path = require("node:path");
const { launchBrowser, ENGINE } = require("./js_harness.cjs");

(async () => {
  const browser = await launchBrowser();
  try {
    const page = await browser.newPage({viewport: {width: 1280, height: 860}});
    const errors = [];
    page.on("pageerror", e => errors.push(e.message));
    await page.addInitScript(() => {
      window.webkit = {messageHandlers: {mc: {postMessage() {}}}};
    });
    await page.goto("file://" + path.join(__dirname, "../app/dashboard.html"));
    const result = await page.evaluate(() => {
      ui.view = "list";
      const main = document.getElementById("main");
      const pucks = Array.from({length: 200}, (_, i) => ({
        name: "project-" + i, project: "example/app", path: "/w/" + i,
        state: "working", why: "running tests", step: "ci_green", step_index: 1,
        steps: ["mr_open", "ci_green", "merge"], moves: [],
        agent: {state: "working", type: "claude", tool: "Bash", input: "make test", since: 1700000000000},
        mr: {iid: i + 1, ref: "!" + (i + 1), title: "Work " + i, pipeline: "running", state: "opened"}
      }));
      let rev = 0;
      function update() {
        mc.update({ts: Date.now() / 1000, rev: "stream:" + ++rev, pucks: structuredClone(pucks)});
      }
      update();
      const rows = () => [...main.querySelectorAll("article.lrow")];
      const original = rows();
      main.scrollTop = 180;
      const removed = new Set();
      const observer = new MutationObserver(() => {});
      observer.observe(main, {childList: true, subtree: true});
      function measure(run) {
        const times = [];
        for (let i = 0; i < 11; i++) {
          const start = performance.now();
          run(i);
          void main.scrollHeight;
          if (i > 1) times.push(performance.now() - start);
        }
        times.sort((a,b) => a-b);
        const ms = q => +times[Math.ceil(q * times.length)-1].toFixed(2);
        return {n: times.length, p50: ms(.5), p95: ms(.95), p99: ms(.99), max: ms(1)};
      }
      const updateMs = measure(i => { pucks[0].mr.title = "Updated " + i; update() });
      const searchMs = measure(i => setSearch(i % 2 ? "pro" : "proj"));
      for (const record of observer.takeRecords()) for (const node of record.removedNodes) removed.add(node);
      observer.disconnect();
      const stable = original.slice(1).filter(row => row.isConnected && !removed.has(row)).length;
      const title = main.querySelector("article.lrow .t b").textContent;
      const scroll = main.scrollTop;
      setSearch("project-195");
      const filtered = rows().map(e => e.dataset.name);
      setSearch("");
      const restored = rows()[5] === original[5];
      pucks.pop();
      pucks[1].mr.pipeline = "failed";
      update();
      Object.assign(pucks[2], {state: "quiet", action: "Wait", why: "waiting on CI", agent: {state: "none"}});
      update();
      pucks[2].why = "waiting on review";
      update();
      const reason = main.querySelector('[data-name="project-2"] .lag').textContent;
      return {updateMs, searchMs, stable, title, scroll, filtered, reason, restored, count: rows().length,
        ciFailureVisible: main.querySelector('[data-name="project-1"] .lsig').textContent.includes("CI failed")};
    });
    console.log(ENGINE, "200 rows, milliseconds", result);
    assert.deepEqual(errors, []);
    assert.equal(result.title, "Updated 10");
    assert.equal(result.scroll, 180);
    assert.deepEqual(result.filtered, ["project-195"]);
    assert.equal(result.count, 199);
    assert.ok(result.ciFailureVisible);
    assert.equal(result.reason, "waiting on review");
    assert.equal(result.stable, 199);
    assert.ok(result.restored);
    const last = page.locator("article.lrow").last();
    await last.focus();
    await last.scrollIntoViewIfNeeded();
    assert.equal(await last.evaluate(e => document.activeElement === e && e.getBoundingClientRect().top < innerHeight), true);
    assert.equal(await last.locator(".t b").textContent(), "Work 2");

    // A thousand keyboard targets should not create a thousand sets of clocks and icons up front.
    const initial = await page.evaluate(() => {
      const main = document.querySelector("#main");
      main.scrollTop = 0;
      const pucks = Array.from({length: 1000}, (_, i) => ({
        name: "repo-" + i, project: "example/app", path: "/w/" + i,
        state: "working", step: "ci_green", steps: ["ci_green", "merge"], moves: [],
        agent: {state: "working", type: "claude", since: 1700000000000},
        mr: {iid: i + 1, ref: "!" + (i + 1), title: "Branch " + i, pipeline: "running", state: "opened"}
      }));
      let seq = 0;
      window.refreshList = () => mc.update({ts: Date.now()/1000, rev: "big:" + ++seq, pucks: structuredClone(pucks)});
      window.renameRow = i => { pucks[i].mr.title = "Updated " + i; refreshList() };
      refreshList();
      const rows = [...main.querySelectorAll("article.lrow")];
      const target = rows[750];
      return {count: rows.length, ready: rows.filter(row => row.querySelector(".lmain")).length,
        label: target.getAttribute("aria-label"), keyboard: rows.every(row => row.tabIndex === 0)};
    });
    assert.equal(initial.count, 1000);
    assert.ok(initial.ready > 0 && initial.ready < 80, "initial rendering is bounded by viewport size");
    assert.ok(initial.keyboard);
    assert.match(initial.label, /Branch 750/);
    const deep = page.locator("article.lrow[data-name='repo-750']");
    await page.evaluate(() => renameRow(750));
    await deep.evaluate(el => el.scrollIntoView({block: "center"}));
    await deep.locator(".t b").waitFor({state: "visible"});
    assert.equal(await deep.locator(".t b").textContent(), "Updated 750");
    // Focus must work before the asynchronous observer has a chance to run.
    assert.deepEqual(await page.evaluate(() => {
      const row = document.querySelector("article.lrow[data-name='repo-999']");
      row.focus({preventScroll: true});
      return [document.activeElement === row, row.querySelector(".t b")?.textContent];
    }), [true, "Branch 999"]);
    await page.evaluate(() => { setSearch("repo-750"); renameRow(500); setSearch("") });
    const changed = page.locator("article.lrow[data-name='repo-500']");
    await changed.focus();
    assert.equal(await changed.locator(".t b").textContent(), "Updated 500");
    await page.evaluate(() => { ui.listBy = "step"; renderMain(); setSearch("repo-500") });
    assert.equal(await page.locator("article.lrow").count(), 1);
    assert.equal(await changed.locator(".t b").textContent(), "Updated 500");
    await changed.locator(".t b").hover();
    assert.equal(await changed.evaluate(row => row.classList.contains("hl")), true);
    await changed.locator(".lmeta").hover();
    assert.equal(await changed.evaluate(row => row.classList.contains("hl")), true);
    await page.locator("#q").hover();
    assert.equal(await changed.evaluate(row => row.classList.contains("hl")), false);
    await changed.locator(".t b").click();
    assert.equal(await page.evaluate(() => ui.page.name), "repo-500");
    // Content and focus survive the eager fallback in older web views.
    assert.deepEqual(await page.evaluate(() => {
      const observer = window.IntersectionObserver;
      try {
        window.IntersectionObserver = undefined;
        setSearch(""); closePage();
        const rows = document.querySelectorAll("article.lrow");
        rows[999].focus({preventScroll:true});
        return [rows.length, [...rows].every(row => !!row.firstChild), document.activeElement.dataset.name];
      } finally { window.IntersectionObserver = observer }
    }), [1000, true, "repo-999"]);
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exitCode = 1 });
