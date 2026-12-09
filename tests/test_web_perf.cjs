// Performance, incremental DOM, and cross-layer protocol regression tests for
// app/dashboard.html, app/terminal.html, app/stage.html, and app/diff.js.
//
//   NODE_PATH=…/node_modules node tests/test_web_perf.cjs
"use strict";
const fs = require("fs"), os = require("os"), path = require("path"), assert = require("assert");
const { launchBrowser } = require("./js_harness.cjs");

const APP = path.join(__dirname, "../app");
const DASH = "file://" + path.join(APP, "dashboard.html");
const STAGE = "file://" + path.join(APP, "stage.html");
const termDir = fs.mkdtempSync(path.join(os.tmpdir(), "term-perf-"));
fs.copyFileSync(path.join(APP, "terminal.html"), path.join(termDir, "terminal.html"));
fs.copyFileSync(path.join(APP, "vendor", "ghostty-web.js"), path.join(termDir, "ghostty-web.js"));
const TERM = "file://" + path.join(termDir, "terminal.html");
const TINY_PNG = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==";

const mkPuck = (name, o = {}) => ({
  name, path: "/w/" + name, project: "acme/app", goal: "Goal " + name, state: "working",
  why: "working", progress: 0.4, steps: ["mr_open", "ci_green", "merge"], step_index: 1, step: "ci_green",
  owner: "agent", hidden: false, action: "", changed: null, steward: false,
  agent: { state: "working", type: "claude", last: "running", since: 1700000000000, task: "", tool: "Bash", input: "make test" },
  mr: { iid: 10, ref: "!10", state: "opened", draft: false, pipeline: "running", title: "MR " + name, web_url: "https://gitlab.example/acme/app/-/merge_requests/10" },
  moves: [], puck: null, sig: name + "-sig", built: true, ...o,
});

const tests = [];
const test = (name, fn) => tests.push({ name, fn });

async function bootDash(browser) {
  const page = await browser.newPage({ viewport: { width: 1280, height: 860 } });
  await page.addInitScript(() => {
    window.__posts = [];
    window.webkit = { messageHandlers: { mc: { postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m))) } } };
  });
  const errs = [];
  page.on("pageerror", e => errs.push(e.message));
  page._errs = errs;
  await page.goto(DASH);
  return page;
}

async function bootTerm(browser) {
  const page = await browser.newPage({ viewport: { width: 1280, height: 860 } });
  await page.addInitScript(() => {
    window.__posts = [];
    window.webkit = { messageHandlers: { term: { postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m))) } } };
  });
  const errs = [];
  page.on("pageerror", e => errs.push(e.message));
  page._errs = errs;
  await page.goto(TERM + "?side=1");
  await page.waitForFunction(() => window.__posts.some(m => m.cmd === "ready"));
  return page;
}

test("dashboard: mc.patch delta upsert/remove, heartbeat no-rebuild, and rev-mismatch resync", async browser => {
  const page = await bootDash(browser);
  const p1 = mkPuck("alpha", { state: "raised", step: "merge" });
  const p2 = mkPuck("beta", { state: "working", mr: { iid: 11, ref: "!11", state: "opened", pipeline: "running", title: "Beta" } });
  await page.evaluate(s => mc.update(s), { ts: 1000, scanned: 1000, rev: 1, seq: 1, pucks: [p1, p2] });

  // Tag existing DOM nodes so we can prove node reuse across heartbeat and partial delta updates.
  await page.evaluate(() => {
    document.getElementById("q").__keepQ = true;
    document.querySelector(".cell[data-name='alpha']").__keepAlpha = true;
  });

  // Heartbeat updates ts without tearing down main hexes or #q.
  await page.evaluate(() => mc.update({ kind: "heartbeat", seq: 2, rev: 1, ts: 1005, usage: [] }));
  const afterHb = await page.evaluate(() => ({
    sameQ: document.getElementById("q").__keepQ === true,
    sameAlpha: document.querySelector(".cell[data-name='alpha']")?.__keepAlpha === true,
    ts: ui.raw.ts,
  }));
  assert.deepEqual(afterHb, { sameQ: true, sameAlpha: true, ts: 1005 });

  // Delta upsert + remove updates changed pucks while keeping unchanged alpha cell & #q alive.
  const p3 = mkPuck("gamma", { state: "needs", mr: { iid: 12, ref: "!12", state: "opened", pipeline: "failed", title: "Gamma" } });
  await page.evaluate(d => mc.patch(d), { base_rev: 1, base_seq: 2, rev: 2, seq: 3, ts: 1010, upsert: [p3], remove: ["beta"] });
  const afterDelta = await page.evaluate(() => ({
    sameQ: document.getElementById("q").__keepQ === true,
    names: [...document.querySelectorAll(".cell[data-name]")].map(e => e.dataset.name).sort(),
    rev: ui.rev,
    seq: ui.seq,
  }));
  assert.deepEqual(afterDelta, { sameQ: true, names: ["alpha", "gamma"], rev: 2, seq: 3 });

  // Sequence/rev gap triggers full resync via ready, and cooldown throttles immediate duplicates.
  const readyBefore = await page.evaluate(() => window.__posts.filter(m => m.cmd === "ready").length);
  await page.evaluate(() => mc.update({ kind: "delta", base_rev: 99, rev: 100, upsert: [] }));
  await page.evaluate(() => mc.update({ kind: "heartbeat", seq: 99, rev: 2, ts: 1015 }));
  const afterGap = await page.evaluate(() => ({
    readyCount: window.__posts.filter(m => m.cmd === "ready").length,
    seq: ui.seq,
    rev: ui.rev,
  }));
  assert.equal(afterGap.readyCount, readyBefore + 1, "rev/seq mismatch must request resync with cooldown");
  assert.equal(afterGap.seq, 3, "gapped heartbeat must not advance ui.seq");

  // Heartbeat with rev mismatch (after clearing cooldown) requests resync and does not advance seq.
  await page.evaluate(() => { ui.lastResyncAt = 0; mc.update({ kind: "heartbeat", seq: 4, rev: 99, ts: 1020 }) });
  assert.equal(await page.evaluate(() => window.__posts.filter(m => m.cmd === "ready").length), readyBefore + 2, "heartbeat rev mismatch must request resync");
  assert.equal(await page.evaluate(() => ui.seq), 3, "rev-mismatched heartbeat must not advance ui.seq");

  // mc.patch propagates scan_started, hostMetrics, and deletes null-cleared optional keys like scan_error.
  await page.evaluate(() => mc.patch({ base_rev: 2, base_seq: 3, rev: 3, seq: 4, ts: 1025, scan_error: "oops", scan_started: 1024, hostMetrics: { server: { level: "warn" } }, upsert: [] }));
  assert.deepEqual(await page.evaluate(() => ({ err: ui.raw.scan_error, started: ui.raw.scan_started, lvl: ui.raw.hostMetrics?.server?.level })), { err: "oops", started: 1024, lvl: "warn" });
  await page.evaluate(() => mc.patch({ base_rev: 3, base_seq: 4, rev: 4, seq: 5, ts: 1030, scan_error: null, upsert: [] }));
  assert.equal(await page.evaluate(() => "scan_error" in ui.raw), false, "null scan_error in delta must delete key");

  // honey() preserves exact largest fitting R across non-monotonic aspect transitions.
  assert.equal(await page.evaluate(() => honey(5, 938, 260).R), 96, "honey(5, 938, 260) must keep R=96");

  // cellSig invalidates when steps.length changes.
  await page.evaluate(u => mc.patch(u), { base_rev: 4, base_seq: 5, rev: 5, seq: 6, ts: 1035, upsert: [mkPuck("alpha", { state: "raised", step: "merge", steps: ["mr_open", "ci_green", "merge", "deploy"] })] });
  assert.equal(await page.evaluate(() => document.querySelector(".cell[data-name='alpha'] polygon.prog")?.getAttribute("pathLength")), "4", "steps.length change must repaint cell progress ring");
  assert.deepEqual(page._errs, []);
  await page.close();
});

test("dashboard: verify thumbs_hash cache hydrates omitted thumbs and requests resync on unknown hash", async browser => {
  const page = await bootDash(browser);
  const withThumb = mkPuck("v-app", {
    state: "raised",
    mr: {
      iid: 20, ref: "!20", state: "opened", title: "Verify UI",
      verify: { phase: "pass", verdict: "pass", thumbs_hash: "h-abc", thumbs: [{ label: "home", data_uri: TINY_PNG }] },
    },
  });
  await page.evaluate(s => mc.update(s), { ts: 2000, scanned: 2000, rev: 10, pucks: [withThumb] });

  // Next frame omits thumbs payload but sends matching thumbs_hash.
  const omittedThumb = mkPuck("v-app", {
    state: "raised",
    mr: {
      iid: 20, ref: "!20", state: "opened", title: "Verify UI",
      verify: { phase: "pass", verdict: "pass", thumbs_hash: "h-abc" },
    },
  });
  await page.evaluate(s => mc.update(s), { ts: 2005, scanned: 2000, rev: 11, pucks: [omittedThumb] });
  const hydrated = await page.evaluate(() => puckOf("v-app")?.mr?.verify?.thumbs?.[0]?.label);
  assert.equal(hydrated, "home", "cached thumbs should hydrate when thumbs_hash matches");

  // Unknown thumbs_hash triggers ready resync once (including on multi-host snaps where snap.rev is undefined).
  const readyBefore = await page.evaluate(() => window.__posts.filter(m => m.cmd === "ready").length);
  const unknownThumb = mkPuck("v-app", {
    state: "raised",
    mr: { iid: 20, ref: "!20", state: "opened", title: "Verify UI", verify: { phase: "pass", verdict: "pass", thumbs_hash: "h-missing" } },
  });
  await page.evaluate(s => mc.update(s), { ts: 2010, scanned: 2000, halves: [{ host: "server", rev: 12 }], pucks: [unknownThumb] });
  const readyAfter = await page.evaluate(() => window.__posts.filter(m => m.cmd === "ready").length);
  assert.equal(readyAfter, readyBefore + 1, "unknown thumbs_hash must request full resync even when snap.rev is undefined");
  // Same missing hash does not re-trigger resync.
  await page.evaluate(s => mc.update(s), { ts: 2012, scanned: 2000, halves: [{ host: "server", rev: 13 }], pucks: [unknownThumb] });
  assert.equal(await page.evaluate(() => window.__posts.filter(m => m.cmd === "ready").length), readyBefore + 1);
  assert.deepEqual(page._errs, []);
  await page.close();
});

test("dashboard: multi-host halves rev short-circuit and body.paused animation pause", async browser => {
  const page = await bootDash(browser);
  const p1 = mkPuck("srv-1", { _runHost: "server" });
  const p2 = mkPuck("mac-1", { _runHost: "local", state: "raised", mr: { iid: 21, ref: "!21", state: "opened", title: "Mac" } });
  const snap = { ts: 3000, scanned: 3000, halves: [{ host: "server", label: "server", ts: 3000, scanned: 3000, rev: 5 }, { host: "local", label: "Mac", ts: 3000, scanned: 3000, rev: 2 }], pucks: [p1, p2] };
  await page.evaluate(s => mc.update(s), snap);
  await page.evaluate(() => { document.querySelector(".cell[data-name='srv-1']").__keep = true });
  // Identical halves revs must short-circuit full render().
  await page.evaluate(s => mc.update({ ...s, ts: 3005, halves: s.halves.map(h => ({ ...h, ts: 3005 })) }), snap);
  assert.equal(await page.evaluate(() => document.querySelector(".cell[data-name='srv-1']")?.__keep === true), true);

  // body.paused pauses infinite working spinners.
  await page.evaluate(() => document.body.classList.add("paused"));
  const playState = await page.evaluate(() => {
    const svg = document.querySelector('svg[data-icon="working"]');
    return svg ? getComputedStyle(svg).animationPlayState : "none";
  });
  assert.equal(playState, "paused");
  assert.deepEqual(page._errs, []);
  await page.close();
});

test("diff.js: chunked large diff paints immediately, nav jumps render on demand, and viewed toggle patches in place", async browser => {
  const page = await bootDash(browser);
  const p = mkPuck("big-diff", { state: "raised" });
  await page.evaluate(s => mc.update(s), { ts: 1, scanned: 1, rev: 1, pucks: [p] });
  await page.evaluate(() => openPage("big-diff"));
  await page.click("#wp-tab-diff");

  const files = [], status = [], patchParts = [];
  for (let i = 0; i < 12; i++) {
    const name = `src/mod_${i}.js`;
    files.push([name, "40", "0"]);
    status.push("M");
    patchParts.push(`diff --git a/${name} b/${name}\n@@ -1,1 +1,41 @@\n keep`);
    for (let j = 1; j <= 40; j++) patchParts.push(`+const v_${i}_${j} = ${j};`);
  }
  const bigDiff = { op: "diff", path: "/w/big-diff", mode: "branch", base: "main", head: "b".repeat(40), cut: false, files, status, patch: patchParts.join("\n") + "\n" };
  await page.evaluate(d => mc.tree(d), bigDiff);

  // All 12 file sections and nav buttons exist immediately.
  assert.equal(await page.locator("#main .gldiff .dff").count(), 12);
  assert.equal(await page.locator("#main .gldiff nav button").count(), 12);

  // Clicking nav button for file 9 (while files 10-11 remain queued) flushes 0..9 synchronously and keeps file 9 pinned after rAF chunks finish.
  await page.locator("#main .gldiff nav button").nth(9).click();
  const jumpCheck = await page.evaluate(() => {
    const secs = [...document.querySelectorAll("#main .gldiff .dff")];
    const viewTop = document.querySelector("#main .gldiff .dfv").getBoundingClientRect().top;
    return {
      built0to9: secs.slice(0, 10).every(s => s.querySelectorAll(".dl").length >= 40),
      deltaTop: Math.abs(secs[9].querySelector(".dfh").getBoundingClientRect().top - viewTop),
    };
  });
  assert.equal(jumpCheck.built0to9, true, "nav jump must flush preceding files 0..target synchronously");
  assert.ok(jumpCheck.deltaTop <= 4, `nav target header should align to viewport top, got delta=${jumpCheck.deltaTop}`);

  // Wait for background rAF chunks to finish rendering all files, and verify scroll did not drift.
  await page.waitForFunction(() => document.querySelectorAll("#main .gldiff .dff .dl").length >= 480);
  const afterDrift = await page.evaluate(() => {
    const viewTop = document.querySelector("#main .gldiff .dfv").getBoundingClientRect().top;
    const h9 = document.querySelectorAll("#main .gldiff .dff")[9].querySelector(".dfh").getBoundingClientRect().top;
    return Math.abs(h9 - viewTop);
  });
  assert.ok(afterDrift <= 4, `background rAF pump must not shift target header, got delta=${afterDrift}`);

  // Toggling Viewed on file 0 patches only file 0 without recreating file 1's DOM node.
  await page.evaluate(() => { document.querySelectorAll("#main .gldiff .dff")[1].__keepDff = true });
  await page.locator("#main .gldiff .dff").nth(0).locator(".dvc input").check();
  assert.equal(await page.locator("#main .gldiff .dff").nth(0).locator(".dl").count(), 0, "file 0 folded");
  assert.equal(await page.evaluate(() => document.querySelectorAll("#main .gldiff .dff")[1].__keepDff === true), true, "file 1 DOM preserved");

  // Hover lazily populates title and delegated click opens a note.
  const firstLine = page.locator("#main .gldiff .dff").nth(1).locator(".dl[data-at]").first();
  await firstLine.hover();
  assert.match(await firstLine.getAttribute("title"), /Leave .* a note/);
  await firstLine.click();
  assert.equal(await page.locator("#main .gldiff .dn textarea").count(), 1);
  assert.deepEqual(page._errs, []);
  await page.close();
});

test("terminal: term.feedBatch coalesces chunks, workspaces rev short-circuits, and spinner titles don't re-trigger save", async browser => {
  const page = await bootTerm(browser);
  const treesPayload = {
    rev: 7, ts: Math.floor(Date.now() / 1000), scanned: Math.floor(Date.now() / 1000),
    trees: [{ path: "/w/app", name: "app", project: "acme", branch: "main", main: true, ade: "native", state: "working" }],
  };
  await page.evaluate(t => { term.bootstrap({ workspaces: t, restore: null }); term.focus() }, treesPayload);
  await page.waitForFunction(() => window.__posts.some(m => m.cmd === "open"));
  const paneId = await page.evaluate(() => window.__posts.find(m => m.cmd === "open").id);

  // term.feedBatch coalesces multiple chunks for the same pane (OSC title + plain text).
  await page.evaluate(([id, c1, c2]) => term.feedBatch([[id, c1], [id, c2]]), [
    paneId,
    Buffer.from("\x1b]0;\u280b Working task\x07hello ").toString("base64"),
    Buffer.from("batch world\r\n").toString("base64"),
  ]);
  const snapAfter = await page.evaluate(() => {
    const p = panes.get(cur.focus.id), b = p.t.buffer.active, lines = [];
    for (let y = 0; y < b.length; y++) { const s = b.getLine(y)?.translateToString(true); if (s?.trim()) lines.push(s) }
    return { title: p.title, text: lines.join("\n") };
  });
  assert.match(snapAfter.text, /hello batch world/);
  assert.equal(snapAfter.title, "\u280b Working task");

  // ST-terminated OSC split right between ESC (\x1b) and backslash (\\) across chunks still parses cleanly.
  await page.evaluate(([id, c1, c2]) => { term.feed(id, c1); term.feed(id, c2) }, [
    paneId,
    Buffer.from("\x1b]0;\u280b Split ST Title\x1b").toString("base64"),
    Buffer.from("\\after-st").toString("base64"),
  ]);
  assert.equal(await page.evaluate(() => panes.get(cur.focus.id).title), "\u280b Split ST Title", "OSC split between ESC and \\\\ must parse");

  // Wait for working() (500ms) + first save (500ms) to settle, then feed a new Braille spinner frame and confirm no redundant save fires,
  // and that the saved title preserves a Braille working glyph rather than an idle glyph.
  await page.waitForTimeout(1200);
  const savedTitle = await page.evaluate(() => [...window.__posts].reverse().find(m => m.cmd === "save")?.state?.tabs?.[0]?.tree?.title);
  assert.match(savedTitle || "", /^[\u2800-\u28ff]/, "saved working title must keep Braille glyph for restore");
  const savesBefore = await page.evaluate(() => window.__posts.filter(m => m.cmd === "save").length);
  await page.evaluate(([id, c]) => term.feed(id, c), [paneId, Buffer.from("\x1b]0;\u2819 Split ST Title\x07").toString("base64")]);
  await page.waitForTimeout(650);
  const savesAfter = await page.evaluate(() => window.__posts.filter(m => m.cmd === "save").length);
  assert.equal(savesAfter, savesBefore, "spinner-only title frame must not trigger redundant terminal.save");

  // Workspaces rev short-circuit preserves sidebar row node identity when hostMetrics is unchanged,
  // and still redraws host chip severity when hostMetrics changes on the same rev.
  await page.evaluate(() => { document.querySelector("#tree .ws[data-k='w/w/app']").__keepRow = true });
  await page.evaluate(t => term.workspaces({ ...t, ts: t.ts + 5 }), treesPayload);
  assert.equal(await page.evaluate(() => document.querySelector("#tree .ws[data-k='w/w/app']")?.__keepRow === true), true);
  assert.equal(await page.evaluate(() => !!document.querySelector("#tree [data-host='local'] .badge.k-r")), false);
  await page.evaluate(t => term.workspaces({ ...t, ts: t.ts + 10, hostMetrics: { level: "critical", reasons: ["ram"], mem: { pct: 95 } } }), treesPayload);
  assert.equal(await page.evaluate(() => !!document.querySelector("#tree [data-host='local'] .badge.k-r")), true, "sameRev workspaces with changed hostMetrics must update host badge");

  // Fast findScan on unwrapped lines finds the batched output.
  await page.evaluate(() => find(true, "batch world"));
  assert.equal(await page.textContent("#fn"), "1 of 1");
  assert.deepEqual(page._errs, []);
  await page.close();

  // term.bootstrap with hostsPending:true flushes bootDirty so #tree renders instead of staying blank.
  const page2 = await bootTerm(browser);
  await page2.evaluate(t => term.bootstrap({ workspaces: { ...t, hostsPending: true }, restore: null }), treesPayload);
  assert.ok((await page2.locator("#tree .ws").count()) >= 1, "bootstrap with hostsPending:true must still render #tree");
  assert.deepEqual(page2._errs, []);
  await page2.close();
});

test("stage: voice energy ticks stay smooth without thrashing, paused stops animations, and still previews render", async browser => {
  const page = await browser.newPage({ viewport: { width: 800, height: 600 } });
  const errs = [];
  page.on("pageerror", e => errs.push(e.message));
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await page.goto(STAGE);

  // Rapid 60Hz voice energy ticks keep ambient active without throwing or resetting mode.
  await page.evaluate(() => {
    stage.voice("listen", 0.2);
    for (let i = 0; i < 60; i++) stage.voice("listen", (i % 10) / 10);
  });
  assert.equal(await page.evaluate(() => document.body.dataset.fx), "listen");

  // body.paused halts CSS infinite cursor blink and pauses fx; removing body.paused resumes fx so reveal never stalls in .born.
  await page.evaluate(() => document.body.classList.add("paused"));
  assert.equal(await page.$eval(".cursor", e => getComputedStyle(e).animationPlayState), "paused");
  await page.evaluate(() => document.body.classList.remove("paused"));
  await page.evaluate(() => stage.hold("Working"));
  await page.waitForFunction(() => document.body.dataset.fx === "think");
  await page.waitForTimeout(120);
  await page.evaluate(() => {
    stage.text({ lead: "Resumed cleanly after pause", md: "Body line one\n\nBody line two" });
    document.body.classList.add("paused");
  });
  await page.waitForTimeout(80);
  await page.evaluate(() => document.body.classList.remove("paused"));
  await page.waitForFunction(() => {
    const s = document.getElementById("s");
    return s && !s.classList.contains("born") && s.textContent.includes("Resumed cleanly");
  }, null, { timeout: 4000 });

  // Bucketed still previews (phyllotaxis & sieve) paint cleanly without errors.
  for (const vis of ["phyllotaxis", "sieve"]) {
    const pv = await browser.newPage({ viewport: { width: 240, height: 160 } });
    const pvErrs = [];
    pv.on("pageerror", e => pvErrs.push(e.message));
    await pv.goto(`${STAGE}#preview=${vis}&still=1`);
    const painted = await pv.evaluate(() => {
      const c = document.getElementById("fx"), d = c.getContext("2d").getImageData(0, 0, c.width, c.height).data;
      let nonZero = 0;
      for (let i = 3; i < d.length; i += 4) if (d[i] > 0) nonZero++;
      return nonZero;
    });
    assert.ok(painted > 0, `${vis} preview should paint pixels`);
    assert.deepEqual(pvErrs, []);
    await pv.close();
  }
  assert.deepEqual(errs, []);
  await page.close();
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
