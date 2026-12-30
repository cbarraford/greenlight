// Regression tests for keyboard focus traps, focus restoration, :focus-visible rings, and Refresh hit-target stability
// across dashboard.html, terminal.html, and app/diff.js (polish-8, polish-9, polish-10).
"use strict";
const fs = require("fs"), path = require("path"), os = require("os"), assert = require("assert");
const { launchBrowser, ENGINE, strayNull } = require("./js_harness.cjs");

const DASH_PAGE = "file://" + path.join(__dirname, "../app/", "dashboard.html");
const termDir = fs.mkdtempSync(path.join(os.tmpdir(), "term-a11y-"));
fs.copyFileSync(path.join(__dirname, "../app/", "terminal.html"), path.join(termDir, "terminal.html"));
fs.copyFileSync(path.join(__dirname, "../app/", "vendor", "ghostty-web.js"), path.join(termDir, "ghostty-web.js"));
const TERM_PAGE = "file://" + path.join(termDir, "terminal.html");

const PATCH = [
  "diff --git a/src/a.py b/src/a.py", "index 1..2 100644", "--- a/src/a.py", "+++ b/src/a.py",
  "@@ -1,3 +1,4 @@", " keep", "-old", "+new", "+more", " tail",
].join("\n") + "\n";

const DIFF = {
  comparison: "branch:fixture", op: "diff", path: "/w/auth-login", mode: "branch", base: "main", head: "a".repeat(40), cut: false,
  files: [["src/a.py", "2", "1"]], status: ["M"], patch: PATCH,
};

function makeSnap() {
  const now = Math.floor(Date.now() / 1000);
  return {
    ts: now, scanned: now,
    pucks: [
      {
        name: "auth-login", path: "/w/auth-login", project: "acme/widgets",
        goal: "Ship OAuth login", goal_live: "Ship OAuth login",
        state: "needs", why: "agent is waiting on your answer",
        progress: 0.4, steps: [], step_index: 1, step: "build", owner: "me",
        hidden: false, action: "", changed: null, steward: false, built: true, sig: "auth-1",
        agent: { state: "waiting", type: "claude", last: "Which provider?", since: Date.now() - 60000, task: "OAuth", tool: "", input: "" },
        mr: { iid: 12, ref: "!12", state: "opened", draft: false, web_url: "https://gitlab.example/acme/widgets/-/merge_requests/12", target_branch: "main" },
        moves: [], puck: null,
      },
      {
        name: "billing", path: "/w/billing", project: "acme/widgets",
        goal: "Fix invoice totals", goal_live: "Fix invoice totals",
        state: "working", why: "",
        progress: 0.6, steps: [], step_index: 2, step: "test", owner: "agent",
        hidden: false, action: "", changed: null, steward: false, built: true, sig: "bill-1",
        agent: { state: "working", type: "codex", last: "Running tests", since: Date.now() - 30000, task: "Invoice", tool: "bash", input: "" },
        mr: { iid: 14, ref: "!14", state: "opened", draft: false, web_url: "https://gitlab.example/acme/widgets/-/merge_requests/14", target_branch: "main" },
        moves: [], puck: null,
      },
    ],
  };
}

const DECISIONS = {
  pings: [{ id: "p-1", ws: "auth-login", title: "Choose callback URL", text: "Which callback URL should we register?", options: ["Use /cb", "Use /oauth/cb"], reply: true }],
  approvals: [],
};

async function bootDash(browser) {
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
  await page.addInitScript(strayNull);
  await page.addInitScript(() => {
    window.__posts = [];
    window.webkit = { messageHandlers: { mc: { postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m))) } } };
  });
  const errs = []; page.on("pageerror", e => errs.push(e.message)); page._errs = errs;
  await page.goto(DASH_PAGE);
  await page.evaluate(s => window.mc.update(s), makeSnap());
  return page;
}

async function bootTerm(browser) {
  const page = await browser.newPage({ viewport: { width: 1200, height: 800 }, colorScheme: "dark" });
  await page.addInitScript(strayNull);
  await page.addInitScript(() => {
    window.__posts = [];
    window.webkit = { messageHandlers: { term: { postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m))) } } };
  });
  const errs = []; page.on("pageerror", e => errs.push(e.message)); page._errs = errs;
  await page.goto(TERM_PAGE);
  await page.waitForFunction(() => window.__posts.some(m => m.cmd === "ready"));
  const now = Math.floor(Date.now() / 1000);
  await page.evaluate(s => term.restore(s), null);
  await page.evaluate(t => term.workspaces(t), {
    ts: now, scanned: now,
    trees: [{ ade: "orca", project: "acme/widgets", name: "auth-login", path: "/w/auth-login", branch: "auth-login", main: false, agent: "none" }],
  });
  if (await page.evaluate(() => document.body.classList.contains("noside"))) await page.evaluate(() => toggleSide());
  await page.waitForFunction(() => !document.body.classList.contains("sliding"));
  return page;
}

async function assertFocusStaysInside(page, selector, steps, label) {
  for (let i = 0; i < steps; i++) {
    await page.keyboard.press("Tab");
    const info = await page.evaluate(sel => {
      const box = document.querySelector(sel), ae = document.activeElement;
      return { inside: !!(box && ae && box.contains(ae)), tag: ae?.tagName, id: ae?.id || "", cls: ae?.className || "" };
    }, selector);
    assert.ok(info.inside, `${label} Tab step ${i + 1} escaped ${selector}: landed on ${info.tag}#${info.id}.${info.cls}`);
  }
  for (let i = 0; i < steps; i++) {
    await page.keyboard.press("Shift+Tab");
    const info = await page.evaluate(sel => {
      const box = document.querySelector(sel), ae = document.activeElement;
      return { inside: !!(box && ae && box.contains(ae)), tag: ae?.tagName, id: ae?.id || "", cls: ae?.className || "" };
    }, selector);
    assert.ok(info.inside, `${label} Shift+Tab step ${i + 1} escaped ${selector}: landed on ${info.tag}#${info.id}.${info.cls}`);
  }
}

async function checkFocusRing(page, selector, label) {
  // Trigger keyboard modality first so :focus-visible engages on subsequent keyboard focus
  await page.keyboard.press("Tab");
  await page.evaluate(sel => {
    const el = document.querySelector(sel);
    if (!el) throw new Error(`Missing element ${sel}`);
    el.focus();
  }, selector);
  const st = await page.evaluate(sel => {
    const el = document.querySelector(sel);
    const cs = getComputedStyle(el);
    return {
      active: document.activeElement === el,
      fv: el.matches(":focus-visible"),
      outlineStyle: cs.outlineStyle,
      outlineWidth: parseFloat(cs.outlineWidth) || 0,
      boxShadow: cs.boxShadow,
    };
  }, selector);
  assert.ok(st.active, `${label}: failed to focus ${selector}`);
  if (ENGINE === "chromium" || st.fv) {
    const hasOutline = st.outlineStyle !== "none" && st.outlineWidth >= 2;
    const hasRingShadow = st.boxShadow !== "none" && !/^(?:rgb\([^)]+\)\s+0px\s+-2px\s+0px\s+0px\s+inset|0px\s+-2px\s+0px\s+0px\s+rgb\([^)]+\)\s+inset)$/.test(st.boxShadow.trim())
      && /0px\s+0px\s+0px\s+[2-5]px/.test(st.boxShadow);
    assert.ok(hasOutline || hasRingShadow, `${label}: missing visible focus ring on ${selector}: ${JSON.stringify(st)}`);
  }
}

const tests = [];
const test = (name, fn) => tests.push({ name, fn });

test("polish-9: Answer sheet Escape restores trigger focus (without trapping Tab)", async browser => {
  const page = await bootDash(browser);
  try {
    const triggerSel = ".acard .ans";
    await page.waitForSelector(triggerSel);
    const triggerId = await page.getAttribute(triggerSel, "id");
    assert.ok(triggerId, "agent card Answer button should have a stable id");
    await page.click(triggerSel);
    await page.waitForSelector(".sheetbg .sheet[role=dialog]");
    await page.evaluate(() => window.mc.asked({
      name: "auth-login", question: "Which provider?",
      options: [{ label: "Google" }, { label: "GitHub" }],
    }));
    // Background snapshot update while open must not break Escape focus restoration
    await page.evaluate(s => window.mc.update({ ...s, ts: s.ts + 1 }), makeSnap());
    await page.keyboard.press("Escape");
    assert.equal(await page.$(".sheetbg .sheet"), null, "Escape should close Answer sheet");
    const afterId = await page.evaluate(() => document.activeElement?.id || document.activeElement?.tagName);
    assert.equal(afterId, triggerId, `Escape on Answer sheet should restore focus to #${triggerId}, got ${afterId}`);
    assert.deepEqual(page._errs, []);
  } finally { await page.close(); }
});

test("polish-9: Decision Queue (#dq) traps Tab/Shift+Tab (including reply input) and Escape restores #bar-dq after renderBar", async browser => {
  const page = await bootDash(browser);
  try {
    await page.evaluate(d => window.mc.decisions(d), DECISIONS);
    await page.click("#bar-dq");
    await page.waitForSelector("#dq[role=dialog]");
    await assertFocusStaysInside(page, "#dq", 14, "Decision Queue");
    // Also verify Tab stays trapped when focused in #dq-reply, then Escape exits reply and Escape closes #dq
    await page.focus("#dq-reply");
    await assertFocusStaysInside(page, "#dq", 6, "Decision Queue from #dq-reply");
    await page.keyboard.press("Escape");
    assert.equal(await page.evaluate(() => document.activeElement?.id), "dq-active", "first Escape from #dq-reply should return focus to #dq-active");
    await page.keyboard.press("Escape");
    assert.equal(await page.$("#dq"), null, "Escape should close Decision Queue");
    const after = await page.evaluate(() => ({ tag: document.activeElement?.tagName, id: document.activeElement?.id || "" }));
    assert.equal(after.id, "bar-dq", `Escape on #dq should restore focus to #bar-dq even after renderBar, got ${JSON.stringify(after)}`);
    assert.deepEqual(page._errs, []);
  } finally { await page.close(); }
});

test("polish-9: Open Projects (#pp) traps Tab/Shift+Tab and Escape restores trigger focus", async browser => {
  const page = await bootDash(browser);
  try {
    await page.focus("#stats-btn");
    await page.evaluate(() => window.mc.pickProjects([
      { id: "p1", name: "Acme", repos: ["widgets"] },
      { id: "p2", name: "Beta", repos: ["api"] },
    ], null, true));
    await page.waitForSelector("#pp:not([hidden]) form[role=dialog]");
    assert.equal(await page.getAttribute("#pp form", "aria-modal"), "true");
    await assertFocusStaysInside(page, "#pp form", 12, "Open Projects (#pp)");
    await page.keyboard.press("Escape");
    assert.equal(await page.evaluate(() => document.getElementById("pp").hidden), true, "Escape should close #pp");
    const afterId = await page.evaluate(() => document.activeElement?.id || document.activeElement?.tagName);
    assert.equal(afterId, "stats-btn", `Escape on #pp should restore focus to #stats-btn, got ${afterId}`);
    assert.deepEqual(page._errs, []);
  } finally { await page.close(); }
});

test("polish-8: visible focus rings on active .wtabs, .wgoal textarea, and .gldiff controls in dashboard.html and terminal.html", async browser => {
  const dash = await bootDash(browser);
  try {
    await dash.evaluate(() => openPage("auth-login"));
    await dash.waitForSelector(".wtabs button[aria-selected=true]");
    await checkFocusRing(dash, ".wtabs button[aria-selected=true]", "dashboard active .wtabs");
    // Open Goal editor textarea
    await dash.click("#wp-goal");
    await dash.waitForSelector(".wgoal textarea");
    await checkFocusRing(dash, ".wgoal textarea", "dashboard .wgoal textarea");
    // Switch to Diff tab and load diff
    await dash.click("#wp-tab-diff");
    const req = await dash.evaluate(() => window.__posts.filter(m => m.cmd === "tree").pop().req);
    await dash.evaluate(([d, r]) => window.mc.tree({ ...d, req: r }), [DIFF, req]);
    await dash.waitForSelector("#main .gldiff .seg button[aria-checked=true]");
    await checkFocusRing(dash, "#main .gldiff .seg button[aria-checked=true]", "dashboard .gldiff active seg");
    await checkFocusRing(dash, "#main .gldiff input[type=checkbox]", "dashboard .gldiff checkbox");
    assert.deepEqual(dash._errs, []);
  } finally { await dash.close(); }

  const term = await bootTerm(browser);
  try {
    await term.evaluate(d => { diffs.add("/w/auth-login"); diffShow(d); }, DIFF);
    await term.waitForSelector("#dlg:not([hidden]) .gldiff .seg button[aria-checked=true]");
    await checkFocusRing(term, "#dlg .gldiff .seg button[aria-checked=true]", "terminal .gldiff active seg");
    await checkFocusRing(term, "#dlg .gldiff input[type=checkbox]", "terminal .gldiff checkbox");
    assert.deepEqual(term._errs, []);
  } finally { await term.close(); }
});

test("polish-10: clicking Refresh keeps Refresh button stable so double-click never hits Stats or Report a bug", async browser => {
  const dash = await bootDash(browser);
  try {
    const before = await dash.$eval("#rescan-btn", el => el.getBoundingClientRect().toJSON());
    await dash.click("#rescan-btn");
    assert.equal(await dash.textContent("#foot .scan"), "Refreshing…");
    const after = await dash.$eval("#rescan-btn", el => el.getBoundingClientRect().toJSON());
    assert.ok(Math.abs(after.x - before.x) <= 1, `dashboard #rescan-btn shifted horizontally: ${before.x} -> ${after.x}`);
    assert.ok(Math.abs(after.width - before.width) <= 1, `dashboard #rescan-btn changed width: ${before.width} -> ${after.width}`);

    // Reset and double-click Refresh: must never open Stats or post stats/bug
    await dash.evaluate(s => { window.__posts.length = 0; window.mc.rescanned(0); ui.rescan = 0; window.mc.update({ ...s, ts: s.ts + 2, scanned: s.scanned + 2 }); }, makeSnap());
    await dash.locator("#rescan-btn").dblclick();
    const cmds = await dash.evaluate(() => window.__posts.map(m => m.cmd));
    assert.deepEqual(cmds, ["rescan"], `dashboard dblclick on Refresh posted unexpected commands: ${JSON.stringify(cmds)}`);
    assert.equal(await dash.$("#stats"), null, "dashboard dblclick on Refresh must not open #stats");
    assert.deepEqual(dash._errs, []);
  } finally { await dash.close(); }

  const term = await bootTerm(browser);
  try {
    await term.evaluate(() => { window.__posts.length = 0; });
    const before = await term.$eval("#bfoot .rescan", el => el.getBoundingClientRect().toJSON());
    await term.click("#bfoot .rescan");
    assert.equal(await term.textContent("#bfoot .scan"), "Refreshing…");
    const after = await term.$eval("#bfoot .rescan", el => el.getBoundingClientRect().toJSON());
    assert.ok(Math.abs(after.x - before.x) <= 1, `terminal #bfoot .rescan shifted horizontally: ${before.x} -> ${after.x}`);
    assert.ok(Math.abs(after.width - before.width) <= 1, `terminal #bfoot .rescan changed width: ${before.width} -> ${after.width}`);

    // Reset and double-click Refresh: must never click Report a bug
    await term.evaluate(() => { window.__posts.length = 0; term.rescanned(0); });
    await term.locator("#bfoot .rescan").dblclick();
    const cmds = await term.evaluate(() => window.__posts.map(m => m.cmd));
    assert.deepEqual(cmds, ["rescan"], `terminal dblclick on Refresh posted unexpected commands: ${JSON.stringify(cmds)}`);
    assert.deepEqual(term._errs, []);
  } finally { await term.close(); }
});

(async () => {
  const browser = await launchBrowser();
  let bad = 0;
  try {
    for (const t of tests) {
      try { await t.fn(browser); console.log("ok ", t.name); }
      catch (e) { bad++; console.error("FAIL", t.name, "\n", e.stack || e); }
    }
  } finally {
    await browser.close();
    fs.rmSync(termDir, { recursive: true, force: true });
  }
  if (bad) process.exit(1);
})();
