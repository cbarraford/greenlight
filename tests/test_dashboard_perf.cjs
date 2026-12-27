// Regression tests for dashboard UI optimizations:
// - footer() primitive signature skip (0 DOM allocations, 0 .outerHTML reads on unchanged ticks)
// - renderOverview keyed DOM reconciliation for agentsStrip, .whead, and shelfEl
// - renderFullSend keyed DOM reconciliation for .fsv, #fs-dial, .fssec, .fsrow, and .fslog
// - window.glSetPaused + body.paused animation/timer pausing and clean unpause flush
"use strict";
const assert = require("node:assert/strict");
const path = require("node:path");
const { launchBrowser, ENGINE } = require("./js_harness.cjs");

const PAGE = "file://" + path.join(__dirname, "../app/dashboard.html");

const mkPuck = (name, state, extra = {}) => ({
  name,
  path: "/w/" + name,
  project: "acme/app",
  repo: "app",
  goal: "Goal " + name,
  state,
  why: state === "working" ? "running tests" : state === "quiet" ? "waiting on review" : "",
  progress: 0.5,
  steps: ["mr_open", "ci_green", "merge"],
  step_index: 1,
  step: "ci_green",
  owner: state === "needs" ? "me" : "greenlight",
  hidden: false,
  action: "",
  changed: null,
  mr: {iid: 10, ref: "#10", forge: "github", title: "Title " + name, state: "opened", pipeline: "running"},
  branch: name,
  puck: null,
  sig: "sig-" + name,
  built: true,
  moves: [],
  agent: state === "working"
    ? {state: "working", type: "claude", tool: "Bash", input: "make test", since: Date.now() - 60_000, last: "Running"}
    : {state: "none", type: null, last: ""},
  ...extra,
});

const tests = [];
const test = (name, fn) => tests.push({name, fn});

async function boot(browser) {
  const page = await browser.newPage({viewport: {width: 1280, height: 860}});
  await page.addInitScript(() => {
    window.__posts = [];
    window.webkit = {messageHandlers: {mc: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}};
  });
  const errs = [];
  page.on("pageerror", e => errs.push(e.message));
  page._errs = errs;
  await page.goto(PAGE);
  return page;
}

test("footer() skips DOM allocation and outerHTML serialization when state is unchanged", async page => {
  const now = Math.floor(Date.now() / 1000);
  const snap = {
    ts: now, scanned: now, rev: "s:1",
    pucks: [mkPuck("ws-a", "working")],
    usage: [{id: "claude", name: "Claude", state: "ok", at: now, windows: [{label: "5h", pct: 42, resets: now + 3600}]}],
  };
  await page.evaluate(s => mc.update(s), snap);
  const res = await page.evaluate(() => {
    const foot = document.getElementById("foot");
    const firstChildren = [...foot.children];
    let created = 0, replaced = 0, outerReads = 0;
    const origCreate = document.createElement.bind(document);
    const origReplace = foot.replaceChildren.bind(foot);
    const outerDesc = Object.getOwnPropertyDescriptor(Element.prototype, "outerHTML");
    document.createElement = (...a) => { created++; return origCreate(...a) };
    foot.replaceChildren = (...a) => { replaced++; return origReplace(...a) };
    Object.defineProperty(Element.prototype, "outerHTML", {
      configurable: true,
      get() { outerReads++; return outerDesc.get.call(this) },
      set(v) { return outerDesc.set.call(this, v) },
    });
    try {
      footer();
      footer();
      footer();
      const unchanged = {
        created, replaced, outerReads,
        sameNodes: firstChildren.length === foot.children.length && firstChildren.every((el, i) => el === foot.children[i]),
      };
      // Now mutate a footer-visible state (stats dialog flag) and confirm rebuild still avoids outerHTML.
      ui.stats = true;
      footer();
      const afterChange = {
        replaced, outerReads,
        expanded: document.getElementById("stats-btn")?.getAttribute("aria-expanded"),
      };
      return {unchanged, afterChange};
    } finally {
      document.createElement = origCreate;
      foot.replaceChildren = origReplace;
      Object.defineProperty(Element.prototype, "outerHTML", outerDesc);
    }
  });
  assert.deepEqual(res.unchanged, {created: 0, replaced: 0, outerReads: 0, sameNodes: true});
  assert.equal(res.afterChange.replaced, 1);
  assert.equal(res.afterChange.outerReads, 0);
  assert.equal(res.afterChange.expanded, "true");
});

test("renderOverview reconciles agentsStrip, .whead, and shelfEl without full DOM rebuilds", async page => {
  const now = Math.floor(Date.now() / 1000);
  const base = {
    ts: now, scanned: now, rev: "ov:1",
    pucks: [
      mkPuck("ag-1", "working", {mr: {iid: 1, ref: "#1", title: "Agent 1", state: "opened", pipeline: "running"}}),
      mkPuck("ag-2", "working", {mr: {iid: 2, ref: "#2", title: "Agent 2", state: "opened", pipeline: "running"}}),
      mkPuck("hx-1", "raised", {mr: {iid: 3, ref: "#3", title: "Hex 1", state: "opened", pipeline: "success"}}),
      mkPuck("sh-1", "quiet", {why: "waiting on review", mr: {iid: 4, ref: "#4", title: "Shelf 1", state: "opened"}}),
      mkPuck("sh-2", "done", {why: "merged", mr: {iid: 5, ref: "#5", title: "Shelf 2", state: "merged"}}),
    ],
  };
  await page.evaluate(s => { ui.view = "overview"; mc.update(s) }, base);
  const check = await page.evaluate(baseSnap => {
    const main = document.getElementById("main");
    const strip0 = main.querySelector(":scope > section.agents");
    const card1_0 = strip0.querySelector(".acard[data-name='ag-1']");
    const card2_0 = strip0.querySelector(".acard[data-name='ag-2']");
    const head0 = main.querySelector(":scope > .whead");
    const shelf0 = main.querySelector(":scope > .shelf");
    const chip0 = shelf0.querySelector(".chip");

    // 1. Change only a non-agent honeycomb hex: strip, both agent cards, whead, shelf and chip must stay identical.
    const s2 = structuredClone(baseSnap);
    s2.rev = "ov:2";
    s2.pucks[2].why = "updated hex reason";
    mc.update(s2);
    const hexOnly = {
      sameStrip: main.querySelector(":scope > section.agents") === strip0,
      sameCard1: main.querySelector(".acard[data-name='ag-1']") === card1_0,
      sameCard2: main.querySelector(".acard[data-name='ag-2']") === card2_0,
      sameHead: main.querySelector(":scope > .whead") === head0,
      sameShelf: main.querySelector(":scope > .shelf") === shelf0,
      sameChip: main.querySelector(".shelf .chip") === chip0,
    };

    // 2. Change only ag-1's tool: section.agents and ag-2's card stay identical; ag-1 updates.
    const s3 = structuredClone(s2);
    s3.rev = "ov:3";
    s3.pucks[0].agent.tool = "Edit";
    s3.pucks[0].agent.input = "README.md";
    mc.update(s3);
    const oneAgent = {
      sameStrip: main.querySelector(":scope > section.agents") === strip0,
      sameCard2: main.querySelector(".acard[data-name='ag-2']") === card2_0,
      card1Updated: main.querySelector(".acard[data-name='ag-1'] .aline").textContent.includes("Edit"),
      sameShelf: main.querySelector(":scope > .shelf") === shelf0,
    };
    return {hexOnly, oneAgent};
  }, base);
  assert.deepEqual(check.hexOnly, {
    sameStrip: true, sameCard1: true, sameCard2: true, sameHead: true, sameShelf: true, sameChip: true,
  });
  assert.deepEqual(check.oneAgent, {
    sameStrip: true, sameCard2: true, card1Updated: true, sameShelf: true,
  });
});

test("renderFullSend reconciles .fsv, #fs-dial, groups, rows, and .fslog without full rebuilds", async page => {
  await page.clock.setFixedTime(new Date());  // the log is drawn again each minute: none may pass between the updates
  const now = Math.floor(Date.now() / 1000);
  const base = {
    ts: now, scanned: now, rev: "fs:1",
    full_send: {model: "claude-opus-4-6", effort: "high", label: "Opus 4.6 · high", min_confidence: 0.7, zone: "balanced", yolo: false},
    pucks: [
      mkPuck("fs-1", "working", {full_send: true, full_send_since: now - 600, activity: [{ts: now - 300, kind: "stage", step: "ci_green", summary: "ci"}]}),
      mkPuck("fs-2", "working", {full_send: true, full_send_since: now - 400, activity: [{ts: now - 200, kind: "stage", step: "ci_green", summary: "ci"}]}),
      mkPuck("other-1", "raised", {full_send: false}),
    ],
  };
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, base);
  const check = await page.evaluate(baseSnap => {
    const main = document.getElementById("main");
    const fsv0 = main.querySelector(".fsv");
    const fsMain0 = main.querySelector(".fsmain");
    const dial0 = document.getElementById("fs-dial");
    const sec0 = main.querySelector("section.fssec");
    const row1_0 = document.getElementById("fs-fs-1");
    const row2_0 = document.getElementById("fs-fs-2");
    const log0 = main.querySelector("aside.fslog");

    // 1. Update only an unrelated non-fullsend workspace: all Full Send subtrees (including .fsv) stay identical.
    const s2 = structuredClone(baseSnap);
    s2.rev = "fs:2";
    s2.pucks[2].why = "unrelated change";
    mc.update(s2);
    const unrelated = {
      sameFsv: main.querySelector(".fsv") === fsv0,
      sameFsMain: main.querySelector(".fsmain") === fsMain0,
      sameDial: document.getElementById("fs-dial") === dial0,
      sameSec: main.querySelector("section.fssec") === sec0,
      sameRow1: document.getElementById("fs-fs-1") === row1_0,
      sameRow2: document.getElementById("fs-fs-2") === row2_0,
      sameLog: main.querySelector("aside.fslog") === log0,
    };

    // 2. Update only fs-1's full_send_status: .fsv, .fsmain, #fs-dial, .fssec, and fs-2 stay identical; fs-1 updates.
    const s3 = structuredClone(s2);
    s3.rev = "fs:3";
    s3.pucks[0].full_send_status = "Waiting for test Mac · Position 1";
    mc.update(s3);
    const oneRow = {
      sameFsv: main.querySelector(".fsv") === fsv0,
      sameFsMain: main.querySelector(".fsmain") === fsMain0,
      sameDial: document.getElementById("fs-dial") === dial0,
      sameSec: main.querySelector("section.fssec") === sec0,
      sameRow2: document.getElementById("fs-fs-2") === row2_0,
      row1Updated: document.getElementById("fs-fs-1")?.textContent.includes("Waiting for test Mac"),
    };
    return {unrelated, oneRow};
  }, base);
  assert.deepEqual(check.unrelated, {
    sameFsv: true, sameFsMain: true, sameDial: true, sameSec: true, sameRow1: true, sameRow2: true, sameLog: true,
  });
  assert.deepEqual(check.oneRow, {
    sameFsv: true, sameFsMain: true, sameDial: true, sameSec: true, sameRow2: true, row1Updated: true,
  });
});

test("renderFullSend keeps focus on #fs-logtog and .fsmain controls across unchanged and log-rebuilding refreshes when unfocused", async page => {
  await page.clock.setFixedTime(new Date());
  const now = Math.floor(Date.now() / 1000);
  const base = {
    ts: now, scanned: now, rev: "fs-focus:1",
    full_send: {model: "claude-opus-4-6", effort: "high", label: "Opus 4.6 · high", min_confidence: 0.7, zone: "balanced", yolo: false},
    pucks: [
      mkPuck("fs-1", "working", {full_send: true, full_send_since: now - 600, activity: [{ts: now - 300, kind: "stage", step: "ci_green", summary: "ci"}]}),
      mkPuck("other-1", "raised", {full_send: false}),
    ],
  };
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, base);
  const res = await page.evaluate(baseSnap => {
    const origHasFocus = document.hasFocus.bind(document);
    document.hasFocus = () => false;  // background window (e.g. --uitest): renderMain must not drop focus by detaching .fsv or .fslog
    try {
      const fsv0 = document.querySelector(".fsv");
      const log0 = document.querySelector("aside.fslog");
      const tog0 = document.getElementById("fs-logtog");
      const fsum0 = document.getElementById("fs-fsum");
      tog0.focus();
      const s2 = structuredClone(baseSnap);
      s2.rev = "fs-focus:2";
      s2.pucks[1].why = "background tick";
      mc.update(s2);
      const afterUnchangedLog = {
        sameFsv: document.querySelector(".fsv") === fsv0,
        sameLog: document.querySelector("aside.fslog") === log0,
        sameFsum: document.getElementById("fs-fsum") === fsum0,
        activeId: document.activeElement?.id || "",
        sameTog: document.activeElement === tog0,
      };

      // Activity update changes fsPanelSig: #fslog-b's body rebuilds, while .fsv, aside.fslog and #fs-logtog stay attached and focused.
      const s3 = structuredClone(s2);
      s3.rev = "fs-focus:3";
      s3.pucks[0].activity = [...s3.pucks[0].activity, {ts: baseSnap.ts - 60, kind: "dispatch", step: "ci_green", summary: "Started claude"}];
      mc.update(s3);
      const fsum1 = document.getElementById("fs-fsum");
      const afterLogRebuildOnToggle = {
        sameFsv: document.querySelector(".fsv") === fsv0,
        sameLog: document.querySelector("aside.fslog") === log0,
        rebuiltBody: fsum1 !== null && fsum1 !== fsum0,
        activeId: document.activeElement?.id || "",
        sameTog: document.activeElement === tog0,
      };

      // Folding via click mutates ui.fsLogOpen (so next refresh's fsPanelSig differs); focus stays on #fs-logtog across the refresh.
      tog0.click();
      tog0.focus();
      const s4 = structuredClone(s3);
      s4.rev = "fs-focus:4";
      s4.pucks[1].why = "after fold";
      mc.update(s4);
      const afterFoldThenRefresh = {
        sameLog: document.querySelector("aside.fslog") === log0,
        folded: document.getElementById("fslog-b")?.hidden === true,
        activeId: document.activeElement?.id || "",
        sameTog: document.activeElement === tog0,
      };

      // Focus in .fsmain also stays intact across a log body rebuild.
      const boldBtn = document.getElementById("fs-conf-z-bold");
      boldBtn.focus();
      const s5 = structuredClone(s4);
      s5.rev = "fs-focus:5";
      s5.pucks[0].activity = [...s5.pucks[0].activity, {ts: baseSnap.ts - 30, kind: "agent_done", step: "ci_green", summary: "claude finished"}];
      mc.update(s5);
      const afterLogRebuildOnDial = {
        sameFsv: document.querySelector(".fsv") === fsv0,
        sameLog: document.querySelector("aside.fslog") === log0,
        activeId: document.activeElement?.id || "",
        sameBtn: document.activeElement === boldBtn,
      };

      // Switching from a scrolled fleet log to a workspace log resets #fslog-b.scrollTop to 0.
      tog0.click();  // reopen
      const pb = document.getElementById("fslog-b");
      pb.style.maxHeight = "60px"; pb.style.overflowY = "auto";
      pb.scrollTop = 40;
      const fleetScrollBefore = pb.scrollTop;
      document.getElementById("fs-fs-1").click();
      const wsScrollAfterSwitch = document.getElementById("fslog-b").scrollTop;

      // Scroll workspace log while open, fold it, then pick the same workspace row: opens visible from the top (scrollTop 0).
      const pbWs = document.getElementById("fslog-b");
      pbWs.style.maxHeight = "60px"; pbWs.style.overflowY = "auto";
      pbWs.scrollTop = 40;
      const wsScrollBeforeFold = pbWs.scrollTop;
      tog0.click();  // fold
      document.getElementById("fs-fs-1").click();  // re-select same workspace
      const pbResel = document.getElementById("fslog-b");
      const wsScrollAfterReselect = {hidden: pbResel.hidden, scrollTop: pbResel.scrollTop};
      return {
        afterUnchangedLog, afterLogRebuildOnToggle, afterFoldThenRefresh, afterLogRebuildOnDial,
        fleetScrollBefore, wsScrollAfterSwitch, wsScrollBeforeFold, wsScrollAfterReselect,
      };
    } finally {
      document.hasFocus = origHasFocus;
    }
  }, base);
  assert.deepEqual(res.afterUnchangedLog, {sameFsv: true, sameLog: true, sameFsum: true, activeId: "fs-logtog", sameTog: true});
  assert.deepEqual(res.afterLogRebuildOnToggle, {sameFsv: true, sameLog: true, rebuiltBody: true, activeId: "fs-logtog", sameTog: true});
  assert.deepEqual(res.afterFoldThenRefresh, {sameLog: true, folded: true, activeId: "fs-logtog", sameTog: true});
  assert.deepEqual(res.afterLogRebuildOnDial, {sameFsv: true, sameLog: true, activeId: "fs-conf-z-bold", sameBtn: true});
  assert.ok(res.fleetScrollBefore > 0, `expected fleet log to scroll before switch, got ${res.fleetScrollBefore}`);
  assert.equal(res.wsScrollAfterSwitch, 0, "switching to workspace log should reset #fslog-b scrollTop to 0");
  assert.ok(res.wsScrollBeforeFold > 0, `expected workspace log to scroll before fold, got ${res.wsScrollBeforeFold}`);
  assert.deepEqual(res.wsScrollAfterReselect, {hidden: false, scrollTop: 0}, "re-selecting a folded workspace row should open visible at scrollTop 0");

  // Load with log already folded (fsLog="0"): pick workspace, scroll, fold, close back to fleet, then unfold -> fleet opens visible at 0.
  const foldedFleet = await page.evaluate(baseSnap => {
    const sty = document.createElement("style");
    sty.textContent = "#fslog-b{max-height:60px !important;overflow-y:auto !important}";
    document.head.append(sty);
    try {
      ui.fsSel = null; ui.fsPb = null; ui.fsFleetTop = null; ui.fsLogOpen = false; localSet("fsLog", "0");
      mc.update({...structuredClone(baseSnap), rev: "fs-folded-start:1"});
      document.getElementById("fs-fs-1").click();
      const pb = document.getElementById("fslog-b");
      pb.scrollTop = 40;
      const scrolledWs = pb.scrollTop;
      document.getElementById("fs-logtog").click();  // fold (saves ws scroll in ui.fsPb)
      document.getElementById("fs-close").click();   // back to fleet while folded
      document.getElementById("fs-logtog").click();  // unfold fleet
      const pbFleet = document.getElementById("fslog-b");
      return {scrolledWs, hidden: pbFleet.hidden, scrollable: pbFleet.scrollHeight > pbFleet.clientHeight, fleetScrollAfterUnfold: pbFleet.scrollTop};
    } finally {
      sty.remove();
    }
  }, base);
  assert.ok(foldedFleet.scrolledWs > 0, `expected workspace log to scroll, got ${foldedFleet.scrolledWs}`);
  assert.deepEqual(
    {hidden: foldedFleet.hidden, scrollable: foldedFleet.scrollable, scrollTop: foldedFleet.fleetScrollAfterUnfold},
    {hidden: false, scrollable: true, scrollTop: 0},
    "closing a scrolled folded workspace log must open Chief's moves visible at scrollTop 0",
  );
});

test("renderFullSend preserves unfocused focus when a row, its buttons, stage header, or model chip rebuilds, never crosses workspaces or steals composer keys", async page => {
  const now = 1700000000;
  await page.clock.setFixedTime(new Date(now * 1000));
  const base = {
    ts: now, scanned: now, rev: "fs-ctrl:1",
    full_send: {model: "claude-opus-4-6", effort: "high", label: "Opus 4.6 · high", min_confidence: 0.7, zone: "balanced", yolo: false},
    pucks: [
      mkPuck("fs-1", "working", {
        repo: "acme/app", project: "acme/app", path: "/w/app/fs-1", full_send: true,
        full_send_since: now - 300, step: "ci_green", steps: ["mr_open", "ci_green", "merge"], step_index: 1,
        activity: [{ts: now - 120, kind: "stage", step: "ci_green", summary: "ci"}],
      }),
      mkPuck("other-1", "raised", {repo: "acme/app", project: "acme/app", path: "/w/app/other-1", full_send: false}),
    ],
  };
  await page.evaluate(s => { mc.update(s); mc.paletteAction("view", "fullsend") }, base);
  const res = await page.evaluate(baseSnap => {
    const origHasFocus = document.hasFocus.bind(document);
    document.hasFocus = () => false;
    let rev = 1, cur = structuredClone(baseSnap);
    const step = mut => { mut(cur); cur.rev = `fs-ctrl:${++rev}`; mc.update(structuredClone(cur)) };
    const focusAfter = (id, mut) => {
      const before = document.getElementById(id);
      before.focus();
      step(mut);
      const after = document.getElementById(id);
      return {rebuilt: before !== after, activeId: document.activeElement?.id || ""};
    };
    try {
      // 1. Row itself rebuilt by activity, full_send_status, why, and age text ticking over.
      const rowActivity = focusAfter("fs-fs-1", s => { s.pucks[0].activity.push({ts: baseSnap.ts - 30, kind: "dispatch", step: "ci_green", summary: "Started claude"}) });
      const rowStatus = focusAfter("fs-fs-1", s => { s.pucks[0].full_send_status = "Waiting for test Mac · Position 1" });
      const rowWhy = focusAfter("fs-fs-1", s => { s.pucks[0].full_send_status = ""; s.pucks[0].why = "CI rerunning" });
      const rowAge = focusAfter("fs-fs-1", s => { s.pucks[0].full_send_since = baseSnap.ts - 7200 });

      // 2. Row's Jump and Return buttons rebuilt when the row changes.
      const jumpBtn = focusAfter("fsans-fs-1", s => { s.pucks[0].full_send_status = "Retrying CI" });
      const retBtn = focusAfter("fsret-fs-1", s => { s.pucks[0].full_send_status = "Checking review" });

      // 3. Stage header rebuilt when another workspace moves into its stage, and model chip rebuilt when driving count changes.
      const stageHead = focusAfter("fsgt-step_3a_ci_5f_green", s => {
        s.pucks[1].full_send = true; s.pucks[1].full_send_since = baseSnap.ts - 60;
        s.pucks[1].state = "working"; s.pucks[1].step = "ci_green"; s.pucks[1].steps = ["mr_open", "ci_green", "merge"]; s.pucks[1].step_index = 1;
      });
      const modelChip = focusAfter("fs-model", s => { s.pucks[1].full_send = false });

      // 4. Same-named workspace from a different repo with identical path/basename/render inputs must rebuild and NOT inherit focus.
      const prevRow = document.getElementById("fs-fs-1");
      document.getElementById("fsret-fs-1").focus();
      step(s => {
        s.pucks[0] = {...s.pucks[0], repo: "other/app", project: "other/app"};
      });
      const crossRepo = {rebuilt: document.getElementById("fs-fs-1") !== prevRow, activeId: document.activeElement?.id || ""};

      // 5. Duplicate-name transition: a second repo adds fs-1 (id changes to twin id), focus follows the original row via fsKeysFor.
      document.getElementById("fs-fs-1").focus();
      step(s => {
        s.pucks.push({...structuredClone(s.pucks[0]), repo: "second/repo", project: "second/repo", path: "/w/second/fs-1", full_send_since: baseSnap.ts - 60});
      });
      const dupFollowed = {
        activeId: document.activeElement?.id || "",
        activeFocusKey: document.activeElement?._focusKey || "",
      };

      // 6. Row moving into a folded group hands focus to that group's #fsgt-* header.
      const mergeRowId = dupFollowed.activeId;
      ui.fsFold.add("step:merge");
      document.getElementById(mergeRowId).focus();
      step(s => { s.pucks[0].step = "merge"; s.pucks[0].step_index = 2 });
      const foldedHeaderId = document.activeElement?.id || "";
      ui.fsFold.delete("step:merge");
      step(s => { s.pucks.pop(); s.pucks[0].step = "ci_green"; s.pucks[0].step_index = 1 });

      // 7. While chat composer holds the keys (keysLeft), a row rebuild must NOT call focus() synchronously.
      document.getElementById("fs-fs-1").focus();
      keysLeft();
      let focusedWhileAway = false;
      const origFocus = HTMLElement.prototype.focus;
      HTMLElement.prototype.focus = function(...a){ focusedWhileAway = true; return origFocus.apply(this, a) };
      try {
        step(s => { s.pucks[0].full_send_status = "Composer keeps keys" });
      } finally {
        HTMLElement.prototype.focus = origFocus;
      }
      dispatchEvent(new Event("focus"));
      const afterReturn = document.activeElement?.id || "";

      return {rowActivity, rowStatus, rowWhy, rowAge, jumpBtn, retBtn, stageHead, modelChip, crossRepo, dupFollowed, foldedHeaderId, focusedWhileAway, afterReturn};
    } finally {
      document.hasFocus = origHasFocus;
    }
  }, base);
  for (const [k, want] of [
    ["rowActivity", "fs-fs-1"], ["rowStatus", "fs-fs-1"], ["rowWhy", "fs-fs-1"], ["rowAge", "fs-fs-1"],
    ["jumpBtn", "fsans-fs-1"], ["retBtn", "fsret-fs-1"], ["stageHead", "fsgt-step_3a_ci_5f_green"], ["modelChip", "fs-model"],
  ]) {
    assert.deepEqual(res[k], {rebuilt: true, activeId: want}, `${k}: ${JSON.stringify(res[k])}`);
  }
  assert.deepEqual(res.crossRepo, {rebuilt: true, activeId: ""}, "identical-path cross-repo swap must rebuild row and drop focus");
  assert.equal(res.dupFollowed.activeFocusKey, "other/app\nfs-1", "duplicate-name transition must keep focus on the original workspace");
  assert.ok(res.dupFollowed.activeId.startsWith("fs-") && res.dupFollowed.activeId !== "fs-fs-1", res.dupFollowed);
  assert.equal(res.foldedHeaderId, "fsgt-step_3a_merge", "row moving into a folded group should hand focus to its stage header");
  assert.equal(res.focusedWhileAway, false, "refresh while chat composer has the keys must not call focus()");
  assert.equal(res.afterReturn, "fs-fs-1", "focus should return to the row once the page gets the keys back");
});

test("window.glSetPaused pauses animations & periodic timers, defers updates, and flushes cleanly on unpause", async page => {
  const now = Math.floor(Date.now() / 1000);
  const snap1 = {
    ts: now, scanned: now, rev: "p:1",
    pucks: [mkPuck("ws-live", "working", {mr: {iid: 1, ref: "#1", title: "Before pause", state: "opened", pipeline: "running"}})],
  };
  await page.evaluate(s => { ui.view = "list"; mc.update(s) }, snap1);
  const res = await page.evaluate(s1 => {
    const typeOk = typeof window.glSetPaused === "function";
    const spin = document.querySelector('svg[data-icon="working"]');
    const beforeState = spin ? getComputedStyle(spin).animationPlayState : null;

    window.glSetPaused(true);
    const pausedClass = document.body.classList.contains("paused");
    const pausedAnim = spin ? getComputedStyle(spin).animationPlayState : null;
    const timersCleared = clockTimer === 0 && footTimer === 0;

    // Send a board update while paused: DOM should defer rendering until unpaused.
    const s2 = structuredClone(s1);
    s2.rev = "p:2";
    s2.pucks[0].mr.title = "After pause";
    mc.update(s2);
    const titleWhilePaused = document.querySelector("article.lrow .t b")?.textContent;

    window.glSetPaused(false);
    const unpausedClass = document.body.classList.contains("paused");
    const spinAfter = document.querySelector('svg[data-icon="working"]');
    const resumedAnim = spinAfter ? getComputedStyle(spinAfter).animationPlayState : null;
    const timersResumed = clockTimer !== 0 && footTimer !== 0;
    const titleAfterUnpause = document.querySelector("article.lrow .t b")?.textContent;
    return {typeOk, beforeState, pausedClass, pausedAnim, timersCleared, titleWhilePaused, unpausedClass, resumedAnim, timersResumed, titleAfterUnpause};
  }, snap1);

  assert.equal(res.typeOk, true);
  assert.equal(res.pausedClass, true);
  assert.equal(res.pausedAnim, "paused");
  assert.equal(res.timersCleared, true);
  assert.equal(res.titleWhilePaused, "Before pause");
  assert.equal(res.unpausedClass, false);
  assert.equal(res.resumedAnim, res.beforeState);
  assert.equal(res.timersResumed, true);
  assert.equal(res.titleAfterUnpause, "After pause");
});

test("hover card loads verification screenshots on demand and caches them across hovers", async page => {
  const now = Math.floor(Date.now() / 1000);
  const pngUri = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==";
  const snap = {
    ts: now, scanned: now, rev: "th:1",
    pucks: [mkPuck("ws-thumb", "raised", {
      mr: {
        iid: 9, ref: "#9", title: "Verified PR", state: "opened", pipeline: "success",
        verify: {verdict: "pass", sha: "abc123", ts: now, screenshots: ["/tmp/shot.png"]},
      },
    })],
  };
  await page.evaluate(s => { ui.view = "overview"; mc.update(s) }, snap);
  const res = await page.evaluate(uri => {
    window.__posts.length = 0;
    const cell = document.querySelector(".cell[data-name='ws-thumb']");
    const p = puckOf("ws-thumb");
    showCard(cell, p);
    const req1 = window.__posts.find(m => m.cmd === "page" && m.name === "ws-thumb" && m.quick === true);
    const beforeImgs = document.querySelectorAll("#hcard .vthumbs img").length;
    mc.page({
      name: "ws-thumb", req: req1.req,
      facts: {
        puck: {
          ...p,
          mr: {...p.mr, verify: {...p.mr.verify, thumbs: [{label: "shot.png", data_uri: uri}]}},
        },
      },
    });
    const afterImgs = document.querySelectorAll("#hcard .vthumbs img").length;
    // Hovering again must hit hoverThumbs cache without sending a second page RPC
    hideCard();
    window.__posts.length = 0;
    showCard(cell, p);
    const req2 = window.__posts.find(m => m.cmd === "page");
    const cachedImgs = document.querySelectorAll("#hcard .vthumbs img").length;
    return {gotReq1: !!req1, beforeImgs, afterImgs, gotReq2: !!req2, cachedImgs};
  }, pngUri);
  assert.deepEqual(res, {gotReq1: true, beforeImgs: 0, afterImgs: 1, gotReq2: false, cachedImgs: 1});
});

test("renderFullSend syncs #fs-logtog aria-expanded, title, and chevron when reopening a folded log", async page => {
  const now = Math.floor(Date.now() / 1000);
  const snap = {
    ts: now, scanned: now, rev: "fsl:1",
    pucks: [mkPuck("fs-1", "working", {full_send: true, full_send_since: now - 30, mr: {iid: 1, ref: "#1", title: "One", state: "opened", pipeline: "running"}})],
  };
  await page.evaluate(s => { ui.view = "fullsend"; mc.update(s) }, snap);
  const res = await page.evaluate(() => {
    fsSelect("fs-1");
    document.getElementById("fs-logtog").click();
    const folded = {
      hidden: document.getElementById("fslog-b")?.hidden,
      expanded: document.getElementById("fs-logtog")?.getAttribute("aria-expanded"),
      title: document.getElementById("fs-logtog")?.title,
      icon: document.querySelector("#fs-logtog svg")?.getAttribute("data-icon"),
    };
    fsSelect("fs-1");
    const reopened = {
      hidden: document.getElementById("fslog-b")?.hidden,
      expanded: document.getElementById("fs-logtog")?.getAttribute("aria-expanded"),
      title: document.getElementById("fs-logtog")?.title,
      icon: document.querySelector("#fs-logtog svg")?.getAttribute("data-icon"),
    };
    return {folded, reopened};
  });
  assert.equal(res.folded.hidden, true);
  assert.equal(res.folded.expanded, "false");
  assert.match(res.folded.title, /Show the log/);
  assert.equal(res.folded.icon, "chevron-up");
  assert.equal(res.reopened.hidden, false);
  assert.equal(res.reopened.expanded, "true");
  assert.match(res.reopened.title, /Hide the log/);
  assert.equal(res.reopened.icon, "chevron-down");
});

(async () => {
  const browser = await launchBrowser();
  let passed = 0;
  try {
    for (const t of tests) {
      const page = await boot(browser);
      try {
        await t.fn(page);
        assert.deepEqual(page._errs, [], "unexpected pageerror: " + page._errs.join("; "));
        console.log("ok  ", t.name);
        passed++;
      } catch (e) {
        console.error("FAIL", t.name, "\n    ", e.message);
        process.exitCode = 1;
      } finally {
        await page.close();
      }
    }
  } finally {
    await browser.close();
  }
  console.log(`${passed}/${tests.length} passed (${ENGINE})`);
})().catch(e => { console.error(e); process.exitCode = 1 });
