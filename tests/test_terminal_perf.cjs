// Regression tests for Terminal + Ghostty WASM/Canvas/rAF + Stage performance optimizations.
// Covers: 1 MiB scrollback cap, canvas backing-store release on hide/dispose, demand-driven rendering,
// scrolled-up clean-frame skip, idle GPU getImageData elimination, feedBatch/renderSide coalescing,
// Stage 30fps rAF cap, and window.glSetPaused / body.paused contract on both pages.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const { launchBrowser } = require("./js_harness.cjs");

const ROOT = path.resolve(__dirname, "..");
const STAGE = pathToFileURL(path.join(ROOT, "app", "stage.html")).href;
const termDir = fs.mkdtempSync(path.join(os.tmpdir(), "gl-term-perf-"));
fs.copyFileSync(path.join(ROOT, "app", "terminal.html"), path.join(termDir, "terminal.html"));
fs.copyFileSync(path.join(ROOT, "app", "vendor", "ghostty-web.js"), path.join(termDir, "ghostty-web.js"));
const TERM = pathToFileURL(path.join(termDir, "terminal.html")).href;

const tests = [];
const test = (name, fn) => tests.push({ name, fn });

async function bootTerm(browser, query = "?side=1", scale = 2) {
  const page = await browser.newPage({ viewport: { width: 1200, height: 800 }, deviceScaleFactor: scale });
  page._errs = [];
  page.on("pageerror", e => page._errs.push(e.message));
  await page.addInitScript(() => {
    window.__posts = [];
    window.webkit = { messageHandlers: { term: { postMessage(m) {
      window.__posts.push(m);
      if (m.cmd === "ready") window.__ready = true;
    } } } };
  });
  await page.goto(TERM + query);
  await page.waitForFunction(() => window.__ready);
  return page;
}

test("terminal: 1 MiB scrollback cap keeps WASM memory bounded", async browser => {
  const page = await bootTerm(browser);
  try {
    await page.evaluate(() => { term.restore(null); term.workspaces({ trees: [] }) });
    const info = await page.evaluate(() => {
      const p = cur.focus, t = p.t;
      const chunk = btoa("perf test line 0123456789\r\n".repeat(300));
      for (let i = 0; i < 40; i++) term.feed(p.id, chunk);
      return {
        scrollbackOpt: t.options.scrollback,
        rows: t.getScrollbackLength(),
        wasmMiB: +(t.wasmTerm.memory.buffer.byteLength / (1024 * 1024)).toFixed(2),
      };
    });
    assert.equal(info.scrollbackOpt, 1 * 1024 * 1024, "scrollback capped at 1 MiB");
    assert.ok(info.rows > 200 && info.rows <= 2000, `bounded local scrollback rows: ${info.rows}`);
    assert.ok(info.wasmMiB <= 10, `WASM linear memory stays bounded (<= 10 MiB), got ${info.wasmMiB} MiB`);
    assert.deepEqual(page._errs, []);
  } finally { await page.close() }
});

test("terminal: hidden/zoomed/disposed panes zero canvas & sentinel backing stores and restore cleanly on reveal", async browser => {
  const page = await bootTerm(browser);
  try {
    await page.evaluate(() => { term.restore(null); term.workspaces({ trees: [] }) });
    const res = await page.evaluate(() => {
      const p1 = cur.focus, c1 = p1.t.renderer.canvas;
      const initial = { w: c1.width, h: c1.height };
      // Initialize sentinel canvas so dispose checks sentinel zeroing too.
      p1.t.renderer.sentinelAt = -Infinity;
      p1.t.renderer.render(p1.t.wasmTerm, false, 0, p1.t, 0);
      const sentinel1 = p1.t.renderer.sentinel?.canvas;

      // Opening a second tab hides tab 0 -> releases c1 backing store immediately.
      newTab();
      const hidden = { w: c1.width, h: c1.height, active: !!p1.t.renderLoopActive };

      // Write while hidden -> stays 0x0.
      const b64 = s => btoa(String.fromCharCode(...new TextEncoder().encode(s)));
      term.feed(p1.id, b64("\x1b[H\x1b[38;2;255;120;0m\u2588\x1b[0m"));
      const afterHiddenWrite = { w: c1.width, h: c1.height };

      // Reveal tab 0 -> restores dimensions & repaints synchronously without spurious canvasReset.
      const resetsBefore = window.__posts.filter(m => m.cmd === "canvasReset").length;
      show(tabs[0]);
      const revealed = {
        w: c1.width,
        h: c1.height,
        active: !!p1.t.renderLoopActive,
        resetsAdded: window.__posts.filter(m => m.cmd === "canvasReset").length - resetsBefore,
      };
      const d = p1.t.renderer.devicePixelRatio;
      const px = p1.t.renderer.ctx.getImageData(0, 0, Math.round(p1.t.renderer.metrics.width * d), Math.round(p1.t.renderer.metrics.height * d)).data;
      let lit = 0;
      for (let k = 0; k < px.length; k += 4) if (px[k] === 255 && px[k + 1] === 120 && px[k + 2] === 0) lit++;

      // Dispose p1 -> zeros both main canvas and sentinel canvas before detaching.
      closeTab(tabs[0]);
      const disposed = {
        w: c1.width,
        h: c1.height,
        connected: c1.isConnected,
        sentinelW: sentinel1 ? sentinel1.width : -1,
        sentinelH: sentinel1 ? sentinel1.height : -1,
      };
      return { initial, hidden, afterHiddenWrite, revealed, lit, disposed };
    });
    assert.ok(res.initial.w > 0 && res.initial.h > 0, "initial visible canvas allocated");
    assert.deepEqual(res.hidden, { w: 0, h: 0, active: false }, "hidden tab zeroes canvas and stops render loop");
    assert.deepEqual(res.afterHiddenWrite, { w: 0, h: 0 }, "writes to hidden tab do not reallocate canvas");
    assert.equal(res.revealed.w, res.initial.w, "reveal restores canvas width");
    assert.equal(res.revealed.h, res.initial.h, "reveal restores canvas height");
    assert.equal(res.revealed.active, true, "reveal reactivates render loop");
    assert.equal(res.revealed.resetsAdded, 0, "reveal does not emit spurious canvasReset");
    assert.ok(res.lit > 0, "reveal paints output written while hidden");
    assert.deepEqual(res.disposed, { w: 0, h: 0, connected: false, sentinelW: 0, sentinelH: 0 }, "dispose zeroes canvas and sentinel");
    assert.deepEqual(page._errs, []);
  } finally { await page.close() }
});

test("terminal: demand-driven idle rendering, zero idle GPU getImageData, and scrolled-up clean-frame skip", async browser => {
  const page = await bootTerm(browser);
  try {
    await page.evaluate(() => { term.restore(null); term.workspaces({ trees: [] }) });
    const res = await page.evaluate(async () => {
      const p = cur.focus, t = p.t, r = t.renderer;
      // Populate scrollback so we can test scrolled-up rendering.
      term.feed(p.id, btoa(Array.from({ length: 120 }, (_, i) => `scroll-line-${i}\r\n`).join("")));
      await new Promise(ok => requestAnimationFrame(() => requestAnimationFrame(ok)));

      // 1. Measure idle renders & GPU sentinel getImageData over 400ms (with cursorBlink enabled).
      let renderCalls = 0, sentinelReads = 0;
      const origRender = r.render.bind(r);
      r.render = function(...a) { renderCalls++; return origRender(...a) };
      if (!r.sentinel) { r.sentinelAt = -Infinity; origRender(t.wasmTerm, false, t.viewportY, t, t.scrollbarOpacity) }
      const origGetImageData = r.sentinel.getImageData.bind(r.sentinel);
      r.sentinel.getImageData = function(...a) { sentinelReads++; return origGetImageData(...a) };

      await new Promise(ok => setTimeout(ok, 400));
      const idle = { renderCalls, sentinelReads };
      // A cursor blink (every 530ms) has its one frame pending at that instant: it clears. A lingering loop never does.
      for (let i = 0; i < 20 && (idle.rafScheduled = !!t.animationFrameId); i++) await new Promise(ok => setTimeout(ok, 20));

      // 2. Disable cursorBlink -> strictly 0 idle rAF renders over 300ms.
      t.options.cursorBlink = false;
      await new Promise(ok => requestAnimationFrame(() => requestAnimationFrame(ok)));
      renderCalls = 0;
      await new Promise(ok => setTimeout(ok, 300));
      const idleNoBlink = { renderCalls, rafScheduled: !!t.animationFrameId };
      r.render = origRender;

      // 3. Scroll up (viewportY > 0): first render redraws all rows, second clean render redraws 0 rows!
      let lineDraws = 0;
      const origRenderLine = r.renderLine.bind(r);
      r.renderLine = function(...a) { lineDraws++; return origRenderLine(...a) };
      t.scrollToLine(20);
      r.render(t.wasmTerm, false, t.viewportY, t, t.scrollbarOpacity);
      const scrollFirst = lineDraws;
      lineDraws = 0;
      r.render(t.wasmTerm, false, t.viewportY, t, t.scrollbarOpacity);
      const scrollSecondClean = lineDraws;
      r.renderLine = origRenderLine;

      return { idle, scrollFirst, scrollSecondClean, idleNoBlink };
    });
    assert.ok(res.idle.renderCalls <= 2, `idle renders with blink should be <=2 in 400ms, got ${res.idle.renderCalls}`);
    assert.equal(res.idle.sentinelReads, 0, "idle cursor-blink frames must not trigger GPU getImageData readback");
    assert.equal(res.idle.rafScheduled, false, "no lingering rAF scheduled while idle");
    assert.ok(res.scrollFirst > 0, "scrolling up repaints viewport");
    assert.equal(res.scrollSecondClean, 0, "scrolled-up clean frame must redraw 0 rows");
    assert.deepEqual(res.idleNoBlink, { renderCalls: 0, rafScheduled: false }, "0 idle renders when cursorBlink is off");
    assert.deepEqual(page._errs, []);
  } finally { await page.close() }
});

test("terminal: feedBatch coalesces noisy bursts and skips renderSide on active title-only changes", async browser => {
  const page = await bootTerm(browser);
  try {
    const trees = Array.from({ length: 40 }, (_, i) => ({
      ade: "orca", name: `ws${i}`, branch: `br-${i}`, project: "acme", main: i === 0, path: `/w/ws${i}`, agent: "none",
    }));
    await page.evaluate(t => { term.restore(null); term.workspaces({ trees: t }) }, trees);
    const res = await page.evaluate(async () => {
      // Drain any pending 250ms debounced save() scheduled by term.restore(null) before measuring title-only bursts.
      flushSave();
      const p = cur.focus;
      let sideCalls = 0;
      const origSide = renderSide;
      renderSide = function(...a) { sideCalls++; return origSide.apply(this, a) };
      const savesBefore = window.__posts.filter(m => m.cmd === "save").length;

      // 25 rapid title-only feedBatch calls for a plain shell: should patch .tm in O(1), 0 renderSide(), 0 saves!
      for (let i = 0; i < 25; i++) {
        term.feedBatch([[p.id, btoa(`\x1b]0;shell-step-${i}\x07output ${i}\r\n`)]]);
      }
      await new Promise(ok => setTimeout(ok, 300));
      const titleOnly = {
        sideCalls,
        tabText: document.querySelector("#tabs .tab.on .nm")?.textContent,
        sideText: document.querySelector(`#tree .tm[data-k="t${p.tab.key}"] .wn`)?.textContent,
        savesAdded: window.__posts.filter(m => m.cmd === "save").length - savesBefore,
      };

      // 10 rapid OSC 7501 status bursts via feedBatch: should coalesce into <= 1 renderSide() call!
      sideCalls = 0;
      for (let i = 0; i < 10; i++) {
        const st = i % 2 ? "working" : "idle";
        term.feedBatch([[p.id, btoa(`\x1b]7501;state=${st}:app=opencode\x1b\\`)]]);
      }
      const syncSideCalls = sideCalls;
      await new Promise(ok => setTimeout(ok, 150));
      const coalescedSideCalls = sideCalls;
      renderSide = origSide;
      return { titleOnly, syncSideCalls, coalescedSideCalls };
    });
    assert.equal(res.titleOnly.sideCalls, 0, "title-only feedBatch burst skips full renderSide()");
    assert.equal(res.titleOnly.tabText, "shell-step-24", "tab header reflects final title");
    assert.equal(res.titleOnly.sideText, "shell-step-24", "sidebar tab label patched in place");
    assert.equal(res.titleOnly.savesAdded, 0, "plain shell title bursts do not trigger save()");
    assert.equal(res.syncSideCalls, 0, "status feedBatch burst does not call renderSide() synchronously");
    assert.equal(res.coalescedSideCalls, 1, "10 status feedBatch bursts coalesce into 1 renderSide()");
    assert.deepEqual(page._errs, []);
  } finally { await page.close() }
});

test("terminal & stage: window.glSetPaused pauses/resumes rAF loops and stage caps active fx at ~30fps", async browser => {
  // 1. Terminal glSetPaused
  const tp = await bootTerm(browser);
  try {
    await tp.evaluate(() => {
      term.restore(null);
      term.workspaces({ trees: [{ ade: "orca", name: "w1", branch: "main", project: "p", main: true, path: "/w/w1", agent: "working" }] });
    });
    const tRes = await tp.evaluate(async () => {
      const p = cur.focus, t = p.t, r = t.renderer;
      let renders = 0;
      const orig = r.render.bind(r);
      r.render = function(...a) { renders++; return orig(...a) };

      window.glSetPaused(true);
      const pausedClass = document.body.classList.contains("paused");
      const animState = getComputedStyle(document.querySelector('#tree svg[data-icon="working"]')).animationPlayState;
      const activeWhilePaused = !!t.renderLoopActive;
      term.feed(p.id, btoa("arrived while paused\r\n"));
      await new Promise(ok => setTimeout(ok, 150));
      const rendersWhilePaused = renders;

      window.glSetPaused(false);
      const resumedClass = document.body.classList.contains("paused");
      const activeAfterResume = !!t.renderLoopActive;
      const rendersOnResume = renders;
      r.render = orig;
      return { pausedClass, animState, activeWhilePaused, rendersWhilePaused, resumedClass, activeAfterResume, rendersOnResume };
    });
    assert.equal(tRes.pausedClass, true, "glSetPaused(true) adds body.paused");
    assert.equal(tRes.animState, "paused", "body.paused pauses CSS animations");
    assert.equal(tRes.activeWhilePaused, false, "glSetPaused(true) stops terminal render loop");
    assert.equal(tRes.rendersWhilePaused, 0, "writes while paused do not render until resume");
    assert.equal(tRes.resumedClass, false, "glSetPaused(false) removes body.paused");
    assert.equal(tRes.activeAfterResume, true, "glSetPaused(false) restarts terminal render loop");
    assert.ok(tRes.rendersOnResume >= 1, "glSetPaused(false) repaints buffered output immediately");
    assert.deepEqual(tp._errs, []);
  } finally { await tp.close() }

  // 2. Stage glSetPaused + ~30fps cap
  const sp = await browser.newPage({ viewport: { width: 800, height: 600 } });
  const errs = [];
  sp.on("pageerror", e => errs.push(e.message));
  try {
    await sp.emulateMedia({ reducedMotion: "no-preference" });
    await sp.goto(STAGE);
    const sRes = await sp.evaluate(async () => {
      const ctx = document.getElementById("fx").getContext("2d");
      let clears = 0;
      const origClear = ctx.clearRect.bind(ctx);
      ctx.clearRect = function(...a) { clears++; return origClear(...a) };

      stage.hold("Thinking");
      await new Promise(ok => setTimeout(ok, 350));
      const activeClears = clears;

      window.glSetPaused(true);
      await new Promise(ok => requestAnimationFrame(ok));
      clears = 0;
      await new Promise(ok => setTimeout(ok, 250));
      const pausedClears = clears;
      const pausedClass = document.body.classList.contains("paused");

      window.glSetPaused(false);
      await new Promise(ok => setTimeout(ok, 200));
      const resumedClears = clears;
      ctx.clearRect = origClear;
      return { activeClears, pausedClears, pausedClass, resumedClears };
    });
    assert.ok(sRes.activeClears >= 3 && sRes.activeClears <= 14, `stage think mode capped around ~30fps (got ${sRes.activeClears} frames in 350ms)`);
    assert.equal(sRes.pausedClass, true, "stage glSetPaused(true) adds body.paused");
    assert.equal(sRes.pausedClears, 0, "stage glSetPaused(true) stops fx canvas draws");
    assert.ok(sRes.resumedClears > 0, "stage glSetPaused(false) resumes fx canvas draws");
    assert.deepEqual(errs, []);
  } finally { await sp.close() }
});

test("terminal: h() applies inline styles via setAttribute under CSP without touching style.cssText", async browser => {
  const page = await bootTerm(browser);
  try {
    const res = await page.evaluate(async () => {
      const violations = [];
      const onViolate = e => violations.push(`${e.violatedDirective}:${e.blockedURI}`);
      document.addEventListener("securitypolicyviolation", onViolate);
      let cssTextSets = 0, styleAttrSets = 0;
      const cssDesc = Object.getOwnPropertyDescriptor(CSSStyleDeclaration.prototype, "cssText");
      const origSetAttr = Element.prototype.setAttribute;
      Object.defineProperty(CSSStyleDeclaration.prototype, "cssText", {
        configurable: true,
        get() { return cssDesc.get.call(this); },
        set(v) { cssTextSets++; return cssDesc.set.call(this, v); },
      });
      Element.prototype.setAttribute = function(k, v) {
        if (k === "style") styleAttrSets++;
        return origSetAttr.call(this, k, v);
      };
      let styled, empty;
      try {
        styled = h("div", {style: "color:rgb(21, 43, 65);--term-var:19px"}, "ok");
        empty = h("div", {style: ""}, "empty");
        document.body.append(styled, empty);
        await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
        const cs = getComputedStyle(styled);
        return {
          cssTextSets, styleAttrSets,
          hasEmptyAttr: empty.hasAttribute("style"),
          color: cs.color,
          customProp: cs.getPropertyValue("--term-var").trim(),
          violations,
        };
      } finally {
        styled?.remove();
        empty?.remove();
        document.removeEventListener("securitypolicyviolation", onViolate);
        Object.defineProperty(CSSStyleDeclaration.prototype, "cssText", cssDesc);
        Element.prototype.setAttribute = origSetAttr;
      }
    });
    assert.equal(res.cssTextSets, 0);
    assert.equal(res.styleAttrSets, 1);
    assert.equal(res.hasEmptyAttr, false);
    assert.equal(res.color, "rgb(21, 43, 65)");
    assert.equal(res.customProp, "19px");
    assert.deepEqual(res.violations, []);
    assert.deepEqual(page._errs, []);
  } finally { await page.close() }
});

(async () => {
  const browser = await launchBrowser();
  let failed = 0;
  try {
    for (const t of tests) {
      try {
        await t.fn(browser);
        console.log("ok  ", t.name);
      } catch (e) {
        failed++;
        console.error("FAIL", t.name, "\n    ", e.message || e);
      }
    }
  } finally {
    await browser.close();
    fs.rmSync(termDir, { recursive: true, force: true });
  }
  console.log(`${tests.length - failed}/${tests.length} passed`);
  process.exit(failed ? 1 : 0);
})();
