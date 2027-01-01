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

const TAB_KEY = ENGINE === "webkit" && process.platform === "darwin" ? "Alt+Tab" : "Tab";

const PATCH = [
  "diff --git a/src/a.py b/src/a.py", "index 1..2 100644", "--- a/src/a.py", "+++ b/src/a.py",
  "@@ -1,3 +1,4 @@", " keep", "-old", "+new", "+more", " tail",
].join("\n") + "\n";

const DIFF = {
  comparison: "branch:fixture", op: "diff", path: "/w/billing", mode: "branch", base: "main", head: "a".repeat(40), cut: false,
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
  pings: [{ id: "p-1", ws: ["auth-login"], title: "Choose callback URL", text: "Which callback URL should we register?", options: ["Use /cb", "Use /oauth/cb"], reply: true, delivery: "desk" }],
  approvals: [],
  desk: { nextRound: "12:30", budgetLeft: 0, budgetTotal: 3, awayUntil: null, quiet: false },
  round: { slot: "2026-12-30 12:30", limit: 3, settled: 0 },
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
    trees: [{ ade: "orca", project: "acme/widgets", name: "billing", path: "/w/billing", branch: "billing", main: false, agent: "none" }],
  });
  if (await page.evaluate(() => document.body.classList.contains("noside"))) await page.evaluate(() => toggleSide());
  await page.waitForFunction(() => !document.body.classList.contains("sliding"));
  return page;
}

async function assertFocusStaysInside(page, selector, steps, label, keys = ["Tab", "Shift+Tab", "Alt+Tab", "Shift+Alt+Tab"]) {
  for (const key of keys) {
    for (let i = 0; i < steps; i++) {
      await page.keyboard.press(key);
      const info = await page.evaluate(sel => {
        const box = document.querySelector(sel), ae = document.activeElement;
        return { inside: !!(box && ae && box.contains(ae)), tag: ae?.tagName, id: ae?.id || "", cls: ae?.className || "" };
      }, selector);
      assert.ok(info.inside, `${label} ${key} step ${i + 1} escaped ${selector}: landed on ${info.tag}#${info.id}.${info.cls}`);
    }
  }
}

async function assertImeTabIgnored(page, inputSel, label) {
  await page.click(inputSel);
  const res = await page.evaluate(sel => {
    const el = document.querySelector(sel);
    if (!el) throw new Error(`Missing IME input ${sel}`);
    const ev1 = new KeyboardEvent("keydown", { key: "Tab", bubbles: true, cancelable: true, isComposing: true });
    const ok1 = el.dispatchEvent(ev1);
    const stays1 = document.activeElement === el;
    const ev2 = new KeyboardEvent("keydown", { key: "Tab", bubbles: true, cancelable: true });
    Object.defineProperty(ev2, "keyCode", { value: 229 });
    const ok2 = el.dispatchEvent(ev2);
    const stays2 = document.activeElement === el;
    return { ok1, stays1, ok2, stays2, after: document.activeElement?.id || document.activeElement?.tagName };
  }, inputSel);
  assert.ok(res.ok1 && res.stays1, `${label}: IME isComposing Tab was hijacked: ${JSON.stringify(res)}`);
  assert.ok(res.ok2 && res.stays2, `${label}: IME keyCode 229 Tab was hijacked: ${JSON.stringify(res)}`);
}

async function tabToAndCheckFocusRing(page, selector, label, maxSteps = 120) {
  let reached = false;
  for (let i = 0; i < maxSteps; i++) {
    await page.keyboard.press(TAB_KEY);
    if (await page.evaluate(sel => !!document.activeElement && document.activeElement.matches(sel), selector)) {
      reached = true;
      break;
    }
  }
  assert.ok(reached, `${label}: real keyboard ${TAB_KEY} never reached ${selector} (ended on ${await page.evaluate(() => document.activeElement?.outerHTML?.slice(0, 140))})`);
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
  assert.ok(st.fv, `${label}: :focus-visible did not engage on ${ENGINE} for ${selector}: ${JSON.stringify(st)}`);
  const hasOutline = st.outlineStyle !== "none" && st.outlineWidth >= 2;
  const hasRingShadow = st.boxShadow !== "none"
    && !/^(?:rgb\([^)]+\)\s+0px\s+-2px\s+0px\s+0px\s+inset|0px\s+-2px\s+0px\s+0px\s+rgb\([^)]+\)\s+inset)$/.test(st.boxShadow.trim())
    && /0px\s+0px\s+0px\s+[2-5]px/.test(st.boxShadow);
  assert.ok(hasOutline || hasRingShadow, `${label}: missing visible focus ring on ${selector} (${ENGINE}): ${JSON.stringify(st)}`);
}

const tests = [];
const test = (name, fn) => tests.push({ name, fn });

test("polish-9: Answer sheet traps Tab/Alt+Tab, preserves IME Tab, and restores trigger focus from Overview and List", async browser => {
  const page = await bootDash(browser);
  try {
    const triggerSel = ".acard .ans";
    await page.waitForSelector(triggerSel);
    const triggerId = await page.getAttribute(triggerSel, "id");
    assert.ok(triggerId, "agent card Answer button should have a stable id");
    await page.click(triggerSel);
    await page.waitForSelector(".sheetbg .sheet[role=dialog]");
    assert.equal(await page.getAttribute(".sheetbg .sheet", "aria-modal"), "true");
    await page.evaluate(() => window.mc.asked({
      name: "auth-login", question: "Which provider?",
      options: [{ label: "Google" }, { label: "GitHub" }],
    }));
    await assertFocusStaysInside(page, ".sheetbg .sheet", 8, "Answer sheet");
    await assertImeTabIgnored(page, "#areply", "Answer sheet #areply");
    // Focus slipped to body/scrim must be recaptured by document keydown Tab fallback
    await page.evaluate(() => document.activeElement?.blur());
    await page.keyboard.press("Tab");
    assert.ok(await page.evaluate(() => document.querySelector(".sheetbg .sheet").contains(document.activeElement)), "Tab from body should re-enter Answer sheet");
    // Background snapshot update while open must not break Escape focus restoration
    await page.evaluate(s => window.mc.update({ ...s, ts: s.ts + 1 }), makeSnap());
    await page.keyboard.press("Escape");
    assert.equal(await page.$(".sheetbg .sheet"), null, "Escape should close Answer sheet");
    const afterId = await page.evaluate(() => document.activeElement?.id || document.activeElement?.tagName);
    assert.equal(afterId, triggerId, `Escape on Answer sheet should restore focus to #${triggerId}, got ${afterId}`);

    // List view listRowAnswerClick -> Escape restores #lb-...
    await page.click("#bar .seg button[data-view=list]");
    const listBtnSel = '.lrow[data-name="auth-login"] .lbtn';
    await page.waitForSelector(listBtnSel);
    const listBtnId = await page.getAttribute(listBtnSel, "id");
    assert.ok(listBtnId && listBtnId.startsWith("lb-"), `expected #lb-... id, got ${listBtnId}`);
    await page.click(listBtnSel);
    await page.waitForSelector(".sheetbg .sheet[role=dialog]");
    await page.keyboard.press("Escape");
    assert.equal(await page.$(".sheetbg .sheet"), null);
    assert.equal(await page.evaluate(() => document.activeElement?.id), listBtnId, "Escape from List Answer sheet should restore focus to List row button");

    // Full send row Answer (#fsans-...) and banner Answer… (#fsf-answer) -> Escape restores trigger focus
    const fsSnap = makeSnap();
    fsSnap.pucks[0].full_send = true;
    fsSnap.pucks[0].full_send_since = fsSnap.ts - 600;
    await page.evaluate(s => { window.mc.update(s); window.mc.paletteAction("view", "fullsend"); }, fsSnap);
    const fsBtnSel = '.fsrow[data-fs="auth-login"] button[id^="fsans-"]';
    await page.waitForSelector(fsBtnSel);
    const fsBtnId = await page.getAttribute(fsBtnSel, "id");
    await page.click(fsBtnSel);
    await page.waitForSelector(".sheetbg .sheet[role=dialog]");
    await page.keyboard.press("Escape");
    assert.equal(await page.$(".sheetbg .sheet"), null);
    assert.equal(await page.evaluate(() => document.activeElement?.id), fsBtnId, "Escape from Full send row Answer sheet should restore focus to #fsans-...");
    await page.waitForSelector("#fsf-answer");
    await page.click("#fsf-answer");
    await page.waitForSelector(".sheetbg .sheet[role=dialog]");
    await page.keyboard.press("Escape");
    assert.equal(await page.$(".sheetbg .sheet"), null);
    assert.equal(await page.evaluate(() => document.activeElement?.id), "fsf-answer", "Escape from Full send banner Answer sheet should restore focus to #fsf-answer");
    assert.deepEqual(page._errs, []);
  } finally { await page.close(); }
});

test("polish-9: Decision Queue (#dq) traps Tab/Alt+Tab, preserves IME Tab, and restores #bar-chat and #bar-desk after renderBar", async browser => {
  const page = await bootDash(browser);
  try {
    await page.evaluate(d => window.mc.decisions(d), DECISIONS);
    await page.focus("#bar-chat");
    await page.keyboard.press("Meta+Shift+U");
    await page.waitForSelector("#dq[role=dialog]");
    await assertFocusStaysInside(page, "#dq", 10, "Decision Queue");
    await assertImeTabIgnored(page, "#dq-reply", "Decision Queue #dq-reply");
    await assertFocusStaysInside(page, "#dq", 4, "Decision Queue from #dq-reply");
    await page.focus("#dq-reply");
    await page.keyboard.press("Escape");
    assert.equal(await page.evaluate(() => document.activeElement?.id), "dq-active", "first Escape from #dq-reply should return focus to #dq-active");
    await page.keyboard.press("Escape");
    assert.equal(await page.$("#dq"), null, "Escape should close Decision Queue");
    assert.equal(await page.evaluate(() => document.activeElement?.id), "bar-chat", "Escape on #dq should restore focus to #bar-chat even after renderBar");

    // #bar-desk round trigger -> dqOpenRound -> Escape restores #bar-desk even after renderBar
    await page.waitForSelector("#bar-desk");
    await page.click("#bar-desk");
    await page.waitForSelector("#dq[role=dialog]");
    await page.evaluate(s => window.mc.update({ ...s, ts: s.ts + 2 }), makeSnap());
    await page.keyboard.press("Escape");
    assert.equal(await page.$("#dq"), null, "Escape should close Decision Queue round");
    assert.equal(await page.evaluate(() => document.activeElement?.id), "bar-desk", "Escape on #dq round should restore focus to #bar-desk");
    assert.deepEqual(page._errs, []);
  } finally { await page.close(); }
});

test("polish-9: Open Projects (#pp) traps Tab/Alt+Tab, preserves IME Tab, recovers from body/detached opener, and stacks over #dq", async browser => {
  const page = await bootDash(browser);
  const projects = [
    { id: "p1", name: "Acme", repos: ["widgets"] },
    { id: "p2", name: "Beta", repos: ["api"] },
  ];
  try {
    // Re-render bar tail while #pp is open so original #bar-chat node is detached; Escape must still restore #bar-chat
    await page.focus("#bar-chat");
    await page.evaluate(ps => window.mc.pickProjects(ps, null, true), projects);
    await page.waitForSelector("#pp:not([hidden]) form[role=dialog]");
    assert.equal(await page.getAttribute("#pp form", "aria-modal"), "true");
    await assertFocusStaysInside(page, "#pp form", 8, "Open Projects (#pp)");
    await assertImeTabIgnored(page, "#pp input[type=text]", "Open Projects filter input");

    // Document-level ppForm Tab fallback when focus slips to body/scrim
    for (const key of ["Tab", "Alt+Tab"]) {
      await page.evaluate(() => document.activeElement?.blur());
      await page.keyboard.press(key);
      assert.ok(await page.evaluate(() => document.querySelector("#pp form").contains(document.activeElement)), `${key} from body should re-enter #pp form`);
    }

    const origOpenerDetached = await page.evaluate(d => {
      const orig = document.getElementById("bar-chat");
      window.mc.decisions(d);
      return !orig.isConnected && !!document.getElementById("bar-chat");
    }, DECISIONS);
    assert.ok(origOpenerDetached, "mc.decisions() should rebuild #bar-chat to exercise detached-opener fallback");
    await page.keyboard.press("Escape");
    assert.equal(await page.evaluate(() => document.getElementById("pp").hidden), true, "Escape should close #pp");
    assert.equal(await page.evaluate(() => document.activeElement?.id), "bar-chat", "Escape on #pp should restore focus to replaced #bar-chat");

    // Stacked #pp over armed #dq: arm a real Bash approval with key "1", open #pp, let the real 5s DQ_ARM timer fire dqDisarm()
    await page.clock.install();
    const armedDecisions = {
      busy: false,
      pings: [],
      approvals: [{ id: "11111111-2222-3333-4444-555555555555", ts: 90, calls: [{ tool: "Bash", what: "git push --force origin main" }] }],
    };
    await page.evaluate(d => window.mc.decisions(d), armedDecisions);
    await page.keyboard.press("Meta+Shift+U");
    await page.waitForSelector("#dq[role=dialog]");
    await page.keyboard.press("1");
    assert.ok(await page.$("#dq .dqarm"), "pressing 1 on a Bash approval should arm confirmation");
    await page.evaluate(ps => window.mc.pickProjects(ps, null, false), projects);
    await page.waitForSelector("#pp:not([hidden]) form[role=dialog]");
    assert.ok(await page.evaluate(() => document.querySelector("#pp form").contains(document.activeElement)), "#pp stacked over #dq must keep initial focus inside #pp");
    await page.clock.runFor(5100);
    assert.equal(await page.$("#dq .dqarm"), null, "real 5s DQ_ARM timer should disarm #dq");
    assert.ok(await page.evaluate(() => document.querySelector("#pp form").contains(document.activeElement)), "DQ_ARM timer expiry while #pp is stacked over #dq must not steal focus behind #pp");
    await assertFocusStaysInside(page, "#pp form", 6, "Stacked #pp over #dq");
    await page.keyboard.press("Escape");
    assert.equal(await page.evaluate(() => document.getElementById("pp").hidden), true, "Escape should close top #pp first");
    assert.ok(await page.evaluate(() => !!document.getElementById("dq") && document.getElementById("dq").contains(document.activeElement)), "Closing #pp over #dq should keep #dq open and return focus to #dq");
    await page.keyboard.press("Escape");
    assert.equal(await page.$("#dq"), null);

    // All output (#aout, ui.out) covering an open #dq: dqFocus() must not steal focus out of #aout
    await page.click("#ol-billing");
    await page.waitForSelector("#aout");
    await page.evaluate(() => window.mc.queue(true));
    await page.waitForSelector("#dq[role=dialog]");
    assert.ok(await page.evaluate(() => document.getElementById("aout").contains(document.activeElement)), "native mc.queue(true) while All output (#aout) is open must not steal focus from #aout");
    await page.keyboard.press(TAB_KEY);
    assert.ok(await page.evaluate(() => document.getElementById("aout").contains(document.activeElement)), "moving focus inside #aout over open #dq must not bounce focus back to #dq");
    await page.keyboard.press("Escape");
    assert.equal(await page.$("#aout"), null, "Escape should close #aout");
    await page.keyboard.press("Escape");
    assert.equal(await page.$("#dq"), null);
    assert.deepEqual(page._errs, []);
  } finally { await page.close(); }
});

test("polish-8: real keyboard Tab reveals visible :focus-visible rings on .wtabs, .wgoal textarea, and .gldiff controls in Chromium and WebKit", async browser => {
  const dash = await bootDash(browser);
  try {
    // Open billing workspace page via real click on its Open button
    await dash.click('.acard .open:not(.ans)');
    await dash.waitForSelector(".wtabs button[aria-selected=true]");
    await tabToAndCheckFocusRing(dash, ".wtabs button[aria-selected=true]", "dashboard active .wtabs");

    // Open Goal editor textarea and walk into it via real keyboard Tab
    await dash.click("#wp-goal");
    await dash.waitForSelector(".wgoal textarea");
    await tabToAndCheckFocusRing(dash, ".wgoal textarea", "dashboard .wgoal textarea");

    // Switch to Diff tab, load diff, and walk via real keyboard Tab to active seg button and Viewed checkbox
    await dash.click("#wp-tab-diff");
    const req = await dash.evaluate(() => window.__posts.filter(m => m.cmd === "tree").pop().req);
    await dash.evaluate(([d, r]) => window.mc.tree({ ...d, req: r }), [DIFF, req]);
    await dash.waitForSelector("#main .gldiff .seg button[aria-checked=true]");
    await tabToAndCheckFocusRing(dash, "#main .gldiff .seg button[aria-checked=true]", "dashboard .gldiff active seg");
    await tabToAndCheckFocusRing(dash, "#main .gldiff input[type=checkbox]", "dashboard .gldiff checkbox");
    // Click a diff line to open a diff-note textarea, Shift+Tab off and real Tab back to verify :focus-visible ring + accent border
    await dash.click("#main .gldiff .dl[data-at]");
    await dash.waitForSelector("#main .gldiff .dn textarea");
    await dash.keyboard.press(TAB_KEY === "Alt+Tab" ? "Shift+Alt+Tab" : "Shift+Tab");
    await tabToAndCheckFocusRing(dash, "#main .gldiff .dn textarea", "dashboard .gldiff .dn textarea");
    const borderCheck = await dash.evaluate(() => {
      const ta = document.querySelector("#main .gldiff .dn textarea");
      const probe = document.createElement("span");
      probe.style.color = "var(--ds-accent-ring)";
      document.body.append(probe);
      const want = getComputedStyle(probe).color;
      probe.remove();
      return { got: getComputedStyle(ta).borderTopColor, want };
    });
    assert.equal(borderCheck.got, borderCheck.want, `dashboard .gldiff .dn textarea:focus-visible border must use --ds-accent-ring: ${JSON.stringify(borderCheck)}`);
    assert.deepEqual(dash._errs, []);
  } finally { await dash.close(); }

  const term = await bootTerm(browser);
  try {
    await term.evaluate(d => { diffs.add("/w/billing"); diffShow(d); }, DIFF);
    await term.waitForSelector("#dlg:not([hidden]) .gldiff .seg button[aria-checked=true]");
    await tabToAndCheckFocusRing(term, "#dlg .gldiff .seg button[aria-checked=true]", "terminal .gldiff active seg");
    await tabToAndCheckFocusRing(term, "#dlg .gldiff input[type=checkbox]", "terminal .gldiff checkbox");
    await term.click("#dlg .gldiff .dl[data-at]");
    await term.waitForSelector("#dlg .gldiff .dn textarea");
    await term.keyboard.press(TAB_KEY === "Alt+Tab" ? "Shift+Alt+Tab" : "Shift+Tab");
    await tabToAndCheckFocusRing(term, "#dlg .gldiff .dn textarea", "terminal .gldiff .dn textarea");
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

test("footer refresh while keys are away (native chat sidebar/composer) defers refocus until keysBack", async browser => {
  const dash = await bootDash(browser);
  try {
    // Open Stats and close via Escape so #stats-btn holds focus, matching verify_native_stats -> verify_run_looks
    await dash.click("#stats-btn");
    await dash.waitForSelector("#stats .sheet");
    await dash.keyboard.press("Escape");
    await dash.waitForSelector("#stats", { state: "detached" });
    assert.equal(await dash.evaluate(() => document.activeElement?.id), "stats-btn");

    // Native chat takes keys (CenterWeb.resignFirstResponder -> keysLeft()); track any illegal focus() call while away
    await dash.evaluate(() => {
      window.__stolen = [];
      const orig = HTMLElement.prototype.focus;
      window.__origFocus = orig;
      HTMLElement.prototype.focus = function(...args) {
        if (window.__trackingSteal) window.__stolen.push(this.id || this.className || this.tagName);
        return orig.apply(this, args);
      };
      window.__trackingSteal = true;
      keysLeft();
    });

    // Trigger a real footer rebuild (scan age / snapshot change) while keys are away
    const s = makeSnap();
    await dash.evaluate(snap => {
      window.mc.update({ ...snap, ts: snap.ts + 60, scanned: snap.scanned - 60 });
    }, s);

    const awayState = await dash.evaluate(() => ({
      stolen: window.__stolen.slice(),
      activeTag: document.activeElement?.tagName,
      activeId: document.activeElement?.id || "",
    }));
    assert.deepEqual(awayState.stolen, [], `footer() called .focus() while keysAway: ${JSON.stringify(awayState.stolen)}`);
    assert.equal(awayState.activeTag, "BODY", `activeElement should drop to BODY while keysAway, got ${awayState.activeTag}#${awayState.activeId}`);

    // A second footer rebuild while still away must not steal focus or clobber the deferred restore
    await dash.evaluate(snap => {
      window.mc.update({ ...snap, ts: snap.ts + 120, scanned: snap.scanned - 120 });
    }, s);
    assert.deepEqual(await dash.evaluate(() => window.__stolen), []);

    // When keys return to CenterWeb (keysBack()), focus restores to #stats-btn
    await dash.evaluate(() => {
      window.__trackingSteal = false;
      HTMLElement.prototype.focus = window.__origFocus;
      keysBack();
    });
    await dash.waitForFunction(() => document.activeElement?.id === "stats-btn");
    assert.deepEqual(dash._errs, []);
  } finally { await dash.close(); }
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
