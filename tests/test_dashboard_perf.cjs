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

test("h() sets inline styles via setAttribute under CSP without touching style.cssText", async page => {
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
      styled = h("div", {style: "color:rgb(12, 34, 56);--test-var:42px"}, "ok");
      empty = h("div", {style: ""}, "empty");
      document.body.append(styled, empty);
      await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
      const cs = getComputedStyle(styled);
      return {
        cssTextSets,
        styleAttrSets,
        attr: styled.getAttribute("style"),
        hasEmptyAttr: empty.hasAttribute("style"),
        color: cs.color,
        customProp: cs.getPropertyValue("--test-var").trim(),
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
  assert.equal(res.cssTextSets, 0, "dashboard.html: h() must not assign e.style.cssText");
  assert.equal(res.styleAttrSets, 1, "dashboard.html: h() must use setAttribute('style', v) for non-empty style");
  assert.equal(res.hasEmptyAttr, false, "dashboard.html: h() must omit empty style strings");
  assert.equal(res.color, "rgb(12, 34, 56)", "dashboard.html: inline style must apply under page CSP");
  assert.equal(res.customProp, "42px", "dashboard.html: CSS custom property must apply under page CSP");
  assert.deepEqual(res.violations, [], "dashboard.html: zero CSP violations");
});

test("renderOverview reuses .fieldwrap, .fan stacks, .cell, and .acard across redraws, clock skew, and text/tool updates", async page => {
  const now = Math.floor(Date.now() / 1000) - 5;  // 5s behind local clock so hostSkewMs is active (>= 3s) while footer stays Live (< 45s)
  const base = {
    ts: now, scanned: now, rev: "ovm:1",
    pucks: [
      mkPuck("ag-live", "working", {
        mr: {iid: 1, ref: "#1", title: "Live agent", state: "opened", pipeline: "running"},
        agent: {state: "working", type: "claude", tool: "Bash", input: "make lint", since: (now - 120) * 1000, last: "Running lint"},
      }),
      mkPuck("solo-hex", "raised", {why: "ready for review", mr: {iid: 2, ref: "#2", title: "Solo", state: "opened", pipeline: "success"}}),
      // 3 identical (state, step, owner) workspaces fold into a stack fan
      mkPuck("st-1", "queued", {step: "ci_green", owner: "greenlight", why: "waiting 1", mr: {iid: 3, ref: "#3", title: "Stack 1", state: "opened", pipeline: "pending"}}),
      mkPuck("st-2", "queued", {step: "ci_green", owner: "greenlight", why: "waiting 2", mr: {iid: 4, ref: "#4", title: "Stack 2", state: "opened", pipeline: "pending"}}),
      mkPuck("st-3", "queued", {step: "ci_green", owner: "greenlight", why: "waiting 3", mr: {iid: 5, ref: "#5", title: "Stack 3", state: "opened", pipeline: "pending"}}),
    ],
  };
  await page.evaluate(s => { ui.view = "overview"; mc.update(s) }, base);
  const res = await page.evaluate(baseSnap => {
    const main = document.getElementById("main");
    const wrap0 = main.querySelector(":scope > .fieldwrap");
    const fan0 = wrap0.querySelector(":scope > .fan");
    const hub0 = fan0.querySelector(":scope > .hub");
    const backdrop0 = fan0.querySelector(":scope > svg.backdrop");
    const fps0 = [...fan0.querySelectorAll(":scope > .fp")];
    fan0.__reusedFan = true; fps0[0].__reusedFp = true;
    const cell0 = wrap0.querySelector(":scope > .cell[data-name='solo-hex']");
    const card0 = main.querySelector(".acard[data-name='ag-live']");
    const since0 = Number(card0.querySelector("[data-since]").dataset.since);
    const segsHaveNoInlineStyle = [...card0.querySelectorAll(".segs i")].every(i => !i.hasAttribute("style"));

    let createdEl = 0, createdNS = 0, cssTextSets = 0;
    const origCreate = document.createElement.bind(document);
    const origCreateNS = document.createElementNS.bind(document);
    const cssDesc = Object.getOwnPropertyDescriptor(CSSStyleDeclaration.prototype, "cssText");
    document.createElement = (...a) => { createdEl++; return origCreate(...a) };
    document.createElementNS = (...a) => { createdNS++; return origCreateNS(...a) };
    Object.defineProperty(CSSStyleDeclaration.prototype, "cssText", {
      configurable: true,
      get() { return cssDesc.get.call(this); },
      set(v) { cssTextSets++; return cssDesc.set.call(this, v); },
    });

    try {
      // 1. Redraw with shifted snapshot ts (+30s more skew, still < 45s so footer stays Live), updated why/action on cell & fan member, and updated agent tool/input/last
      const s2 = structuredClone(baseSnap);
      s2.rev = "ovm:2";
      s2.ts = baseSnap.ts - 30;  // shifts ui.skew by +30s so data-since & displayed clock must adjust in place
      s2.pucks[0].agent.tool = "Edit";
      s2.pucks[0].agent.input = "app/dashboard.html";
      s2.pucks[0].agent.last = "Updated renderOverview";
      s2.pucks[1].why = "updated solo status";
      s2.pucks[2].why = "updated stack member status";
      mc.update(s2);

      const fps1 = [...fan0.querySelectorAll(":scope > .fp")];
      const since1 = Number(card0.querySelector("[data-since]").dataset.since);
      const clockText1 = card0.querySelector("[data-since]").textContent;
      const afterUpdate = {
        createdEl, createdNS, cssTextSets,
        sameWrap: main.querySelector(":scope > .fieldwrap") === wrap0,
        sameFan: wrap0.querySelector(":scope > .fan") === fan0,
        sameHub: fan0.querySelector(":scope > .hub") === hub0,
        sameBackdrop: fan0.querySelector(":scope > svg.backdrop") === backdrop0,
        sameFps: fps0.length === 3 && fps0.every((el, i) => el === fps1[i]),
        sameCell: wrap0.querySelector(":scope > .cell[data-name='solo-hex']") === cell0,
        sameCard: main.querySelector(".acard[data-name='ag-live']") === card0,
        cellAriaUpdated: cell0.getAttribute("aria-label").includes("updated solo status"),
        fpAriaUpdated: fps1[0].getAttribute("aria-label").includes("updated stack member status"),
        cardLineUpdated: card0.querySelector(".aline .mono").textContent === "Edit: app/dashboard.html",
        freshDockRef: ui.dk["st-1"]?.why === "updated stack member status" && ui.dk["solo-hex"]?.why === "updated solo status",
        skewShiftMs: since1 - since0,
        clockMatches: clockText1 === clock(since1),
      };

      // 2. Search toggle (keeping ag-live matched so strip height stays constant) dims non-matching stacks without rebuilding DOM
      createdEl = createdNS = cssTextSets = 0;
      setSearch("live");
      const searchRes = {
        createdEl, createdNS, cssTextSets,
        sameWrap: main.querySelector(":scope > .fieldwrap") === wrap0,
        sameFan: wrap0.querySelector(":scope > .fan") === fan0,
        cellDim: cell0.classList.contains("dim"),
        hubDim: hub0.classList.contains("dim"),
      };
      setSearch("");
      return {segsHaveNoInlineStyle, afterUpdate, searchRes};
    } finally {
      document.createElement = origCreate;
      document.createElementNS = origCreateNS;
      Object.defineProperty(CSSStyleDeclaration.prototype, "cssText", cssDesc);
    }
  }, base);

  assert.equal(res.segsHaveNoInlineStyle, true, "agentCard .segs i must use CSS classes, not inline width styles");
  const {skewShiftMs: ovSkewMs, ...ovRest} = res.afterUpdate;
  assert.ok(ovSkewMs >= 28_000 && ovSkewMs <= 32_000, `expected ~+30000ms skew shift on reused card, got ${ovSkewMs}`);
  assert.deepEqual(ovRest, {
    createdEl: 0, createdNS: 0, cssTextSets: 0,
    sameWrap: true, sameFan: true, sameHub: true, sameBackdrop: true,
    sameFps: true, sameCell: true, sameCard: true,
    cellAriaUpdated: true, fpAriaUpdated: true, cardLineUpdated: true, freshDockRef: true,
    clockMatches: true,
  });
  assert.equal(res.searchRes.cssTextSets, 0);
  assert.equal(res.searchRes.sameWrap, true);
  assert.equal(res.searchRes.sameFan, true);
  assert.equal(res.searchRes.cellDim, true);
  assert.equal(res.searchRes.hubDim, true);

  // Real click on the SAME original reused stack member (never recreated since initial render) opens its workspace page
  await page.hover("#main .fan .hub");
  await page.waitForSelector("#main .fan.open");
  assert.deepEqual(await page.evaluate(() => [
    !!document.querySelector("#main .fan")?.__reusedFan,
    !!document.querySelector("#main .fan .fp[data-name='st-1']")?.__reusedFp,
  ]), [true, true], "hover and click must target the reused fan and member");
  await page.click("#main .fan .fp[data-name='st-1']");
  assert.equal(await page.evaluate(() => ui.page?.name), "st-1");
  await page.evaluate(() => closePage());

  // Hovering an agent card lights its hex; rebuilding the hex while hovered inherits .hl, and filtering the card out clears stale .hl
  await page.hover(".acard[data-name='ag-live']");
  assert.equal(await page.$eval(".cell[data-name='ag-live']", e => e.classList.contains("hl")), true);
  const rebuiltHl = await page.evaluate(s => {
    const before = document.querySelector(".cell[data-name='ag-live']");
    const sNext = structuredClone(s);
    sNext.rev = "ovm:rebuilt-hl";
    sNext.pucks[0].steward = true;  // forces ag-live's hex cell to rebuild while its .acard stays hovered
    mc.update(sNext);
    const after = document.querySelector(".cell[data-name='ag-live']");
    return {rebuilt: after !== before, hasHl: after?.classList.contains("hl")};
  }, base);
  assert.deepEqual(rebuiltHl, {rebuilt: true, hasHl: true}, "rebuilt hex must inherit .hl while its agent card stays hovered");
  await page.evaluate(() => setSearch("solo-hex"));
  assert.equal(await page.$eval(".cell[data-name='ag-live']", e => e.classList.contains("hl")), false, "stale .hl must clear when hovered source card disappears");
  await page.evaluate(() => setSearch(""));
});

test("renderOverview keeps working-step hstep pulses in phase across rebuilds and pause/resume", async page => {
  const now = Math.floor(Date.now() / 1000);
  const sPulse = {
    ts: now, scanned: now, rev: "pulse:1",
    pucks: [
      mkPuck("w-1", "working", {step_index: 1, mr: {iid: 21, ref: "#21", title: "W1", state: "opened", pipeline: "running"}}),
      mkPuck("w-2", "working", {step_index: 1, mr: {iid: 22, ref: "#22", title: "W2", state: "opened", pipeline: "running"}}),
    ],
  };
  await page.evaluate(s => { ui.view = "overview"; mc.update(s) }, sPulse);
  await page.waitForTimeout(350);
  const pulseSync = await page.evaluate(s => {
    const s2 = structuredClone(s);
    s2.rev = "pulse:2";
    s2.pucks[1].step_index = 2;  // rebuilds w-2's cell inside the reused .fieldwrap
    mc.update(s2);
    const anims = ["w-1", "w-2"].map(n => document.querySelector(`.cell[data-name='${n}'] .step`)?.getAnimations().find(a => a.animationName === "hstep"));
    return {
      both: anims.every(Boolean),
      starts: anims.map(a => a?.startTime),
      diff: anims.every(Boolean) ? Math.abs(anims[0].currentTime - anims[1].currentTime) : Infinity,
    };
  }, sPulse);
  assert.equal(pulseSync.both, true);
  assert.deepEqual(pulseSync.starts, [0, 0], "rebuilt working hex must share startTime = 0");
  assert.ok(pulseSync.diff < 1, `working hex pulses drifted by ${pulseSync.diff}ms`);

  // Hidden/paused redraw followed by resume without another render also resyncs hstep animations
  const resumeSync = await page.evaluate(async s => {
    document.body.classList.add("gl-hidden");
    const s3 = structuredClone(s);
    s3.rev = "pulse:3";
    s3.pucks[1].step_index = 0;  // rebuilt while animations are paused under gl-hidden
    mc.update(s3);
    await new Promise(r => setTimeout(r, 150));
    document.body.classList.remove("gl-hidden");
    window.glSetPaused(true);
    window.glSetPaused(false);
    const anims = ["w-1", "w-2"].map(n => document.querySelector(`.cell[data-name='${n}'] .step`)?.getAnimations().find(a => a.animationName === "hstep"));
    return {
      both: anims.every(Boolean),
      starts: anims.map(a => a?.startTime),
      diff: anims.every(Boolean) ? Math.abs(anims[0].currentTime - anims[1].currentTime) : Infinity,
    };
  }, sPulse);
  // Real visibilitychange resume path (without calling glSetPaused) also resyncs hstep animations after a hidden redraw
  const visResumeSync = await page.evaluate(async s => {
    let hidden = true;
    const origDesc = Object.getOwnPropertyDescriptor(Document.prototype, "hidden");
    Object.defineProperty(document, "hidden", {configurable: true, get: () => hidden});
    try {
      document.dispatchEvent(new Event("visibilitychange"));
      const s4 = structuredClone(s);
      s4.rev = "pulse:4";
      s4.pucks[1].step_index = 2;  // rebuilt while animations are paused under visibilitychange -> gl-hidden
      mc.update(s4);
      await new Promise(r => setTimeout(r, 150));
      hidden = false;
      document.dispatchEvent(new Event("visibilitychange"));
      const anims = ["w-1", "w-2"].map(n => document.querySelector(`.cell[data-name='${n}'] .step`)?.getAnimations().find(a => a.animationName === "hstep"));
      return {
        both: anims.every(Boolean),
        starts: anims.map(a => a?.startTime),
        diff: anims.every(Boolean) ? Math.abs(anims[0].currentTime - anims[1].currentTime) : Infinity,
      };
    } finally {
      Object.defineProperty(document, "hidden", origDesc);
      document.body.classList.remove("gl-hidden");
    }
  }, sPulse);
  assert.equal(visResumeSync.both, true);
  assert.deepEqual(visResumeSync.starts, [0, 0], "visibilitychange resume must resync working hexes to startTime = 0");
  assert.ok(visResumeSync.diff < 1, `visibilitychange resumed working hex pulses drifted by ${visResumeSync.diff}ms`);
});

test("renderList reuses .lsum, .lhead, h2.lsec, and article.lrow across redraws, clock skew, and in-place row updates", async page => {
  const now = Math.floor(Date.now() / 1000) - 5;
  const base = {
    ts: now, scanned: now, rev: "lm:1",
    pucks: [
      mkPuck("row-work", "working", {
        step_index: 1,
        why: "initial working reason",
        mr: {iid: 11, ref: "#11", title: "Work PR", state: "opened", pipeline: "running", conflicts: false, threads: 0, approvals: 0, approvals_required: 2},
        agent: {state: "working", type: "claude", tool: "Bash", input: "make test", since: (now - 90) * 1000, idle_h: 0.5},
      }),
      mkPuck("row-needs", "needs", {
        why: "initial needs reason",
        mr: {iid: 12, ref: "#12", title: "Needs PR", state: "opened", pipeline: "success", conflicts: false, threads: 1, approvals: 1, approvals_required: 2},
        agent: {state: "none", type: "claude", idle_h: 1.0},
      }),
      mkPuck("row-quiet", "quiet", {
        why: "waiting on Alice",
        mr: {iid: 13, ref: "#13", title: "Quiet PR", state: "opened", pipeline: "success"},
        agent: {state: "none", type: "claude", idle_h: 2.0},
      }),
    ],
  };
  await page.evaluate(s => { ui.view = "list"; mc.update(s) }, base);
  const res = await page.evaluate(baseSnap => {
    const main = document.getElementById("main");
    const sum0 = main.querySelector(".lsum");
    const head0 = main.querySelector(".lrow.lhead");
    const secs0 = [...main.querySelectorAll("h2.lsec")];
    const rWork0 = main.querySelector("article.lrow[data-name='row-work']");
    const rNeeds0 = main.querySelector("article.lrow[data-name='row-needs']");
    const rQuiet0 = main.querySelector("article.lrow[data-name='row-quiet']");
    const workSince0 = Number(rWork0.querySelector("[data-since]").dataset.since);
    const needsMineClass = rNeeds0.classList.contains("mine") && !rWork0.classList.contains("mine");
    const doneSegsHaveClass = rWork0.querySelector(".lsegs span")?.classList.contains("done") && !rWork0.querySelector(".lsegs span")?.hasAttribute("style");

    let createdEl = 0, createdNS = 0, cssTextSets = 0;
    const origCreate = document.createElement.bind(document);
    const origCreateNS = document.createElementNS.bind(document);
    const cssDesc = Object.getOwnPropertyDescriptor(CSSStyleDeclaration.prototype, "cssText");
    document.createElement = (...a) => { createdEl++; return origCreate(...a) };
    document.createElementNS = (...a) => { createdNS++; return origCreateNS(...a) };
    Object.defineProperty(CSSStyleDeclaration.prototype, "cssText", {
      configurable: true,
      get() { return cssDesc.get.call(this); },
      set(v) { cssTextSets++; return cssDesc.set.call(this, v); },
    });

    try {
      // 1. Unchanged redraw with shifted clock skew (+30s, still < 45s Live): zero elements allocated, data-since & clock text sync in place
      const s2 = structuredClone(baseSnap);
      s2.rev = "lm:2";
      s2.ts = baseSnap.ts - 30;
      mc.update(s2);
      const workSince1 = Number(rWork0.querySelector("[data-since]").dataset.since);
      const unchanged = {
        createdEl, createdNS, cssTextSets,
        sameSum: main.querySelector(".lsum") === sum0,
        sameHead: main.querySelector(".lrow.lhead") === head0,
        sameSecs: secs0.every((el, i) => el === main.querySelectorAll("h2.lsec")[i]),
        sameRows: main.querySelector("article.lrow[data-name='row-work']") === rWork0
          && main.querySelector("article.lrow[data-name='row-needs']") === rNeeds0
          && main.querySelector("article.lrow[data-name='row-quiet']") === rQuiet0,
        skewShiftMs: workSince1 - workSince0,
        clockMatches: rWork0.querySelector("[data-since]").textContent === clock(workSince1),
      };

      // 2. In-place row updates: title, why, quiet reason, step_index, and age all update with 0 element creations!
      createdEl = createdNS = cssTextSets = 0;
      const s3 = structuredClone(s2);
      s3.rev = "lm:3";
      s3.pucks[0].mr.title = "Work PR v2";
      s3.pucks[0].why = "running final checks";
      s3.pucks[0].step_index = 2;
      s3.pucks[0].agent.idle_h = 3.0;
      s3.pucks[2].why = "waiting on Bob";
      mc.update(s3);
      const patched = {
        createdEl, createdNS, cssTextSets,
        sameWorkRow: main.querySelector("article.lrow[data-name='row-work']") === rWork0,
        sameQuietRow: main.querySelector("article.lrow[data-name='row-quiet']") === rQuiet0,
        title: rWork0.querySelector(".t b").textContent,
        why: rWork0.querySelector(".lwhy").textContent,
        doneSegs: rWork0.querySelectorAll(".lsegs span.done").length,
        age: rWork0.querySelector(".lage").textContent,
        quietLag: rQuiet0.querySelector(".lag").textContent,
      };

      // 3. Empty-string reason transitions ("" -> text -> "") must create and remove .lwhy cleanly
      const s4 = structuredClone(s3);
      s4.rev = "lm:4"; s4.pucks[0].why = ""; s4.pucks[0].action = "";
      mc.update(s4);
      const afterClearWhy = rWork0.querySelector(".lwhy");
      const s5 = structuredClone(s4);
      s5.rev = "lm:5"; s5.pucks[0].why = "Waiting for approval";
      mc.update(s5);
      const afterRestoreWhy = rWork0.querySelector(".lwhy")?.textContent || null;

      // 4. Filter out and restore row-work after a skew shift updates its detached clock too
      setSearch("row-needs");
      ui.skew = (ui.skew || 0) + 40;
      setSearch("");
      const restoredSince = Number(rWork0.querySelector("[data-since]").dataset.since);
      const restoredClockMatches = rWork0.querySelector("[data-since]").textContent === clock(restoredSince);

      // 5. Update row-needs snapshot with a new mr.title while keeping lagSig identical, then verify row._p is fresh
      const s6 = structuredClone(s5);
      s6.rev = "lm:6";
      s6.pucks[1].mr.title = "Needs PR fresh";
      mc.update(s6);
      const freshNeedsPuckTitle = rNeeds0._p?.mr?.title;
      return {needsMineClass, doneSegsHaveClass, unchanged, patched, afterClearWhy: !!afterClearWhy, afterRestoreWhy,
        restoredSkewShiftMs: restoredSince - workSince1, restoredClockMatches, freshNeedsPuckTitle};
    } finally {
      document.createElement = origCreate;
      document.createElementNS = origCreateNS;
      Object.defineProperty(CSSStyleDeclaration.prototype, "cssText", cssDesc);
    }
  }, base);

  assert.equal(res.needsMineClass, true);
  assert.equal(res.doneSegsHaveClass, true);
  const {skewShiftMs: listSkewMs, ...listUnchanged} = res.unchanged;
  assert.ok(listSkewMs >= 28_000 && listSkewMs <= 32_000, `expected ~+30000ms skew shift on reused row, got ${listSkewMs}`);
  assert.deepEqual(listUnchanged, {
    createdEl: 0, createdNS: 0, cssTextSets: 0,
    sameSum: true, sameHead: true, sameSecs: true, sameRows: true,
    clockMatches: true,
  });
  assert.deepEqual(res.patched, {
    createdEl: 0, createdNS: 0, cssTextSets: 0,
    sameWorkRow: true, sameQuietRow: true,
    title: "Work PR v2",
    why: "running final checks",
    doneSegs: 2,
    age: "3h",
    quietLag: "waiting on Bob",
  });
  assert.equal(res.afterClearWhy, false, "clearing why to empty string must remove .lwhy");
  assert.equal(res.afterRestoreWhy, "Waiting for approval", "restoring why from empty string must render .lwhy");
  assert.ok(res.restoredSkewShiftMs >= 38_000 && res.restoredSkewShiftMs <= 42_000, `expected ~+40000ms skew shift on restored row, got ${res.restoredSkewShiftMs}`);
  assert.equal(res.restoredClockMatches, true, "restored list row clock text must match updated data-since");
  assert.equal(res.freshNeedsPuckTitle, "Needs PR fresh", "reused row._p must reference the latest snapshot puck");

  // Real click on a reused row's action button opens the workspace page with the latest puck
  await page.click("article.lrow[data-name='row-needs'] .lbtn");
  assert.deepEqual(await page.evaluate(() => [ui.page?.name, pagePuck()?.mr?.title]), ["row-needs", "Needs PR fresh"]);
});

test("renderRunway skips full .rwy DOM rebuild on unchanged scan refreshes and updates when inputs change (1176.2)", async page => {
  await page.clock.setFixedTime(new Date());
  const now = Math.floor(Date.now() / 1000);
  const base = {
    ts: now, scanned: now, rev: "rwy:1",
    pucks: [
      mkPuck("rwy-1", "working", {full_send: true, full_send_since: now - 600, mr: {iid: 11, ref: "#11", forge: "github", title: "Ship feature", state: "opened", pipeline: "running"}}),
      mkPuck("rwy-2", "working", {full_send: false, mr: {iid: 12, ref: "#12", forge: "github", title: "Manual goal", state: "opened", pipeline: "running"}}),
    ],
    merged: [
      mkPuck("rwy-m1", "done", {mr: {iid: 10, ref: "#10", forge: "github", title: "Merged one", state: "merged", merged_at: new Date((now - 120) * 1000).toISOString()}}),
    ],
  };
  await page.evaluate(s => { ui.view = "runway"; mc.update(s) }, base);
  const res = await page.evaluate(baseSnap => {
    const main = document.getElementById("main");
    const rwy0 = main.querySelector(":scope > .rwy");
    const track0 = rwy0.querySelector("li.rwytrack");
    const merged0 = rwy0.querySelector("li.rwym");
    let created = 0;
    const origCreate = document.createElement.bind(document);
    document.createElement = (...a) => { created++; return origCreate(...a) };
    try {
      // Unchanged scan refresh (new rev, same Runway data): skips .rwy DOM rebuild completely.
      const s2 = structuredClone(baseSnap);
      s2.rev = "rwy:2";
      s2.scanned = baseSnap.scanned + 5;
      mc.update(s2);
      const unchanged = {
        created,
        sameRwy: main.querySelector(":scope > .rwy") === rwy0,
        sameTrack: main.querySelector("li.rwytrack") === track0,
        sameMerged: main.querySelector("li.rwym") === merged0,
      };
      // Mutate a Runway-visible field (MR title): rebuilds .rwy with updated text.
      const s3 = structuredClone(s2);
      s3.rev = "rwy:3";
      s3.pucks[0].mr.title = "Ship feature v2";
      mc.update(s3);
      const rwy3 = main.querySelector(":scope > .rwy");
      const changed = {
        rebuilt: rwy3 !== rwy0,
        title: main.querySelector("li.rwytrack .rwyname")?.textContent,
      };
      // Host swap with identical visible text also invalidates runwaySig so action closures target the new host.
      const s4 = structuredClone(s3);
      s4.rev = "rwy:4";
      s4.pucks[0]._runHost = "box2";
      mc.update(s4);
      const hostSwapped = main.querySelector(":scope > .rwy") !== rwy3;

      // Open the track row and verify full_send_flow.rounds increments refresh #fs-flow while volatile flow.at alone does not.
      const s5 = structuredClone(s4);
      s5.rev = "rwy:5";
      s5.pucks[0].activity = [{ts: baseSnap.scanned - 100, kind: "stage", summary: "mr_open -> ci_green (ci)"}];
      s5.pucks[0].full_send_flow = {state: "working", at: baseSnap.scanned, start: baseSnap.scanned - 120, windows: [[baseSnap.scanned - 120, "working"]], rounds: {verify_fail: 1}};
      ui.goal = fsTwin(s5.pucks[0]);
      mc.update(s5);
      const rwy5 = main.querySelector(":scope > .rwy");
      const flowBefore = main.querySelector("#fs-flow")?.textContent || "";

      const s6 = structuredClone(s5);
      s6.rev = "rwy:6";
      s6.pucks[0].full_send_flow.at = baseSnap.scanned + 10;
      mc.update(s6);
      const sameOnVolatileAt = main.querySelector(":scope > .rwy") === rwy5;

      const s7 = structuredClone(s6);
      s7.rev = "rwy:7";
      s7.pucks[0].full_send_flow.rounds = {verify_fail: 2};
      mc.update(s7);
      const roundsUpdated = {
        rebuilt: main.querySelector(":scope > .rwy") !== rwy5,
        flowBefore,
        flowAfter: main.querySelector("#fs-flow")?.textContent || "",
      };
      ui.goal = null;
      return {unchanged, changed, hostSwapped, sameOnVolatileAt, roundsUpdated};
    } finally {
      document.createElement = origCreate;
    }
  }, base);
  assert.deepEqual(res.unchanged, {created: 0, sameRwy: true, sameTrack: true, sameMerged: true});
  assert.deepEqual(res.changed, {rebuilt: true, title: "Ship feature v2"});
  assert.equal(res.hostSwapped, true, "swapping _runHost with identical text must rebuild .rwy");
  assert.equal(res.sameOnVolatileAt, true, "volatile full_send_flow.at tick must not bust runwaySig");
  assert.equal(res.roundsUpdated.rebuilt, true, "incrementing full_send_flow.rounds must rebuild open Runway row");
  assert.ok(res.roundsUpdated.flowBefore.includes("1 verification round"), res.roundsUpdated.flowBefore);
  assert.ok(res.roundsUpdated.flowAfter.includes("2 verification rounds"), res.roundsUpdated.flowAfter);
});

test("Runway's dot tips are worked out as one opens, not on every refresh: no redraw, and no dates written out per track, for facts only a tip tells", async page => {
  await page.clock.setFixedTime(new Date());
  const now = Math.floor(Date.now() / 1000), steps = ["mr_open", "threads", "ci_green", "verified", "merge"];
  const snap = (n, rev, status) => ({ts: now + rev, scanned: now + rev, rev: `tips:${n}:${rev}`, pucks: Array.from({length: n}, (_, i) => mkPuck("t-" + i, "working", {full_send: true, full_send_since: now - 7200, full_send_status: status,
    steps, step: "ci_green", step_index: 2, activity: [{ts: now - 600, kind: "stage", summary: "2.2 threads/agent → 3.2 ci_green/agent", ok: true}],
    mr: {iid: 100 + i, ref: "#" + (100 + i), forge: "github", title: "Change " + i, state: "opened", pipeline: "running", source_branch: "b-" + i, target_branch: "main", role: "author"}}))});
  const tick = s => page.evaluate(s => {
    const rwy = document.querySelector("#main > .rwy"), saved = ["toLocaleTimeString", "toLocaleDateString", "toLocaleString"].map(k => [k, Date.prototype[k]]);
    let dates = 0;
    for (const [k, f] of saved) Date.prototype[k] = function(...a){ dates++; return f.apply(this, a) };
    try { mc.update(s) } finally { for (const [k, f] of saved) Date.prototype[k] = f }
    return {dates, same: document.querySelector("#main > .rwy") === rwy, dots: document.querySelectorAll(".rwydot").length};
  }, s);
  await page.evaluate(() => { ui.view = "runway" });
  const cost = {};
  for (const n of [5, 100]) {
    await page.evaluate(s => mc.update(s), snap(n, 1, "Writing tests"));
    cost[n] = {unchanged: await tick(snap(n, 2, "Writing tests")), status: await tick(snap(n, 3, "Writing docs"))};
    for (const [what, c] of Object.entries(cost[n])) assert.deepEqual([c.same, c.dots], [true, n], `${what}, ${n} tracks: the page was redrawn`);
  }
  assert.deepEqual(cost[100], {unchanged: {...cost[5].unchanged, dots: 100}, status: {...cost[5].status, dots: 100}}, "dates written out per refresh grow with the number of tracks");
  await page.hover("li.rwytrack:nth-child(3) .rwydot");  // and the page it kept still tells the new facts, about its own row
  await page.waitForSelector("#fstip");
  assert.match(await page.textContent("#fstip"), /Writing docs/);
  assert.equal(await page.textContent("#fstip .fsth b"), await page.textContent("li.rwytrack:nth-child(3) .rwyname"));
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
