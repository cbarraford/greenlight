// Headless checks for Greenlight Center's keyboard layer (dashboard.html): no New task (Chief starts tasks; n does nothing), j/k between workspaces with
// single-key actions (↵ b a g, Esc), the ? shortcuts sheet, and keys staying out of inputs and dialogs. ⌘J / ⌘⇧P are #269's native palette.
//
//   NODE_PATH=…/node_modules node tests/test_center_keys.cjs
//
// The browser is $CHROME, else the newest Playwright headless shell under ~/.cache/ms-playwright.
const path = require("path"), assert = require("assert");
const { launchBrowser, ENGINE } = require("./js_harness.cjs");

const PAGE = "file://" + path.join(__dirname, "../app/", "dashboard.html");
const puck = (name, goal, state, extra = {}) => ({name, path: "/w/" + name, project: "acme/widgets", goal, state, why: "", progress: 0, steps: [], step_index: 0,
  step: "freeform", owner: "parked", hidden: false, action: "", changed: null, mr: null, branch: "b-" + name, puck: null, sig: name + state, built: true,
  agent: {state: state === "needs" ? "waiting" : "working", type: "claude", last: state === "needs" ? "Which one?" : "", since: 1700000000000, task: "", tool: "", input: ""}, ...extra});
const SNAP = {ts: 1, scanned: 1, pucks: [
  puck("auth-login", "Fix the login flow", "needs", {repo: "auth-service"}),
  puck("billing", "Billing page", "working", {repo: "payments-api"}),
  puck("search-box", "Search box", "working", {repo: "search-web"}),
]};

const tests = [];
const test = (name, fn) => tests.push({name, fn});
async function boot(browser){
  const page = await browser.newPage({viewport: {width: 1300, height: 900}});
  await page.addInitScript(() => {
    window.__posts = [];
    window.webkit = {messageHandlers: {mc: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}};
  });
  const errs = []; page.on("pageerror", e => errs.push(e.message)); page._errs = errs;
  await page.goto(PAGE);
  await page.evaluate(s => window.mc.update(s), SNAP);
  return page;
}
const posts = (page, cmd) => page.evaluate(c => window.__posts.filter(m => m.cmd === c), cmd);
const active = page => page.evaluate(() => ({id: document.activeElement.id, name: document.activeElement.dataset?.name || null}));
const list = async page => { await page.click("#bar .seg button:has-text('List')") };
const taskOpen = page => page.$(".sheet[aria-label='New task']");
const bellHasFocus = page => page.evaluate(() => document.activeElement.matches("#bar .dqbtn"));

test("no New task anywhere: no bar button, n and ⌘N open nothing (⌘N is the menu's New Window), the empty board points at Chief", async page => {
  assert.deepEqual(await page.evaluate(() => ["#newtask", "#pal-btn", "#bar button[aria-label='New task']", "#bar button[aria-label='Command Palette']"].filter(s => document.querySelector(s))),
    [], "the bar still has New task or the ⌘J button");
  await page.keyboard.press("Meta+n"); await page.keyboard.press("n");
  assert.deepEqual([!!(await taskOpen(page)), !!(await page.$(".sheetbg")), (await posts(page, "task")).length], [false, false, 0], "n or ⌘N opened something");
  await page.evaluate(s => mc.update({...s, pucks: []}), SNAP);
  assert.equal(await page.$("#main .empty button"), null, "the empty board still has a button");
  assert.match(await page.textContent("#main .empty .ep"), /Ask Chief in the chat to start a task/);
  await page.keyboard.press("n"); assert.equal(await taskOpen(page), null, "n opened New task on the empty board");
  await page.keyboard.press("Meta+j");
  assert.deepEqual((await posts(page, "palette")).map(m => m.mode), ["jump"], "⌘J stopped opening the palette");
});

test("⌘J and ⌘⇧P stay #269's native palette; ⌘K is not Center's (the Basement keeps it)", async page => {
  await list(page); await page.keyboard.press("j");
  await page.keyboard.press("Meta+j"); await page.keyboard.press("Meta+Shift+p"); await page.keyboard.press("Meta+k");
  assert.deepEqual((await posts(page, "palette")).map(m => m.mode), ["jump", "actions"]);
  assert.deepEqual([await page.$("#cpal"), await page.$(".kdlg"), await taskOpen(page)], [null, null, null], "a ⌘ key opened something in the page");
  assert.equal((await active(page)).name, "auth-login", "a ⌘ key moved the ring");
});

const moved = (s, ts) => ({...s, ts, pucks: s.pucks.map(p => ({...p, sig: p.sig + ts, why: "moved " + ts}))});  // a refresh: every hex rebuilt

test("floor handoff: mc.focus carries the ringed workspace's path; mc.ringPath rings one by path, never over a page or a dialog", async page => {
  await list(page);
  assert.equal(await page.evaluate(() => mc.focus().path), "", "nothing ringed: no path");
  assert.equal(await page.evaluate(() => mc.ringPath("/w/billing")), true);
  assert.equal((await active(page)).name, "billing");
  assert.equal(await page.evaluate(() => mc.focus().path), "/w/billing");
  // rung while Center is still behind the ride (the page without focus), then a refresh: the ring stays
  await page.evaluate(u => { document.hasFocus = () => false; mc.update(u); delete document.hasFocus }, moved(SNAP, 2));
  assert.equal((await active(page)).name, "billing", "a refresh without focus lost the ring");
  assert.equal(await page.evaluate(() => [mc.ringPath("/w/nope"), mc.ringPath(""), mc.ringPath(null)].join()), "false,false,false");
  assert.equal((await active(page)).name, "billing", "an unknown path leaves the ring");
  // the keys went to the chat composer (the app's keysLeft, at once) or another window (the window's blur, below): a refresh
  // never focus()es a hex, which would take the native keys back from the composer; the ring comes back once the page has them again (focus)
  await page.evaluate(u => { keysLeft(); mc.update(u) }, moved(SNAP, 3));
  assert.notEqual((await active(page)).name, "billing", "a refresh with the keys in the composer focused the ringed hex");
  await page.evaluate(u => mc.update(u), moved(SNAP, 4));  // another refresh meanwhile keeps it waiting
  assert.equal(await page.evaluate(() => mc.focus().path), "/w/billing", "the waiting ring isn't what the floor bar's way down follows");
  await page.evaluate(() => dispatchEvent(new Event("focus")));
  assert.equal((await active(page)).name, "billing", "the ring didn't come back with the keys");
  await page.evaluate(u => mc.update(u), moved(SNAP, 5));
  assert.equal((await active(page)).name, "billing", "a refresh with the keys back lost the ring");
  // followUp rings one while the keys are away (Center behind the ride), then a refresh before show(): it waits, then comes back
  await page.evaluate(u => { dispatchEvent(new Event("blur")); mc.ringPath("/w/search-box"); mc.update(u); dispatchEvent(new Event("focus")) }, moved(SNAP, 6));
  assert.equal((await active(page)).name, "search-box", "a ring made while the keys were away was lost to a refresh");
  // something else took the focus meanwhile (the search field): the waiting ring never takes it over
  await page.evaluate(u => { dispatchEvent(new Event("blur")); mc.update(u); document.getElementById("q").focus(); dispatchEvent(new Event("focus")) }, moved(SNAP, 7));
  assert.equal(await page.evaluate(() => document.activeElement.id), "q", "the waiting ring took the focus from the search field");
  // ... even when it has let go of it again before the keys come back
  await page.evaluate(u => { mc.ringPath("/w/billing"); dispatchEvent(new Event("blur")); mc.update(u); document.getElementById("q").focus(); document.getElementById("q").blur(); dispatchEvent(new Event("focus")) }, moved(SNAP, 8));
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "the waiting ring came back after the search field had the focus");
  // a page or the queue opened while it waits goes back to it; its hex gone from the window ends the wait
  await page.evaluate(u => { mc.ringPath("/w/billing"); dispatchEvent(new Event("blur")); mc.update(u) }, moved(SNAP, 9));
  assert.deepEqual(await page.evaluate(() => { mc.queue(); const b = ui.dq.backName; dqClose(true); return [b, document.activeElement.dataset.name] }), ["billing", "billing"], "the queue's way back lost the waiting ring");
  await page.evaluate(u => { dispatchEvent(new Event("blur")); mc.update(u) }, moved(SNAP, 10));
  assert.deepEqual(await page.evaluate(() => { mc.openPage("auth-login"); const b = ui.page.back; closePage(); return [b, document.activeElement.dataset.name] }), ["billing", "billing"], "a page's way back lost the waiting ring");
  await page.evaluate(u => { dispatchEvent(new Event("blur")); mc.update(u); mc.paths(["/w/auth-login", "/w/search-box"], []) }, moved(SNAP, 11));
  assert.equal(await page.evaluate(() => mc.focus().path), "", "a waiting ring outlived its hex (filtered out of view)");
  await page.evaluate(() => { mc.paths(null); dispatchEvent(new Event("focus")) });
  assert.equal(await page.evaluate(() => mc.ringPath("/w/billing")), true);
  await page.keyboard.press("Enter"); await page.waitForFunction(() => ui.page?.name === "billing");
  assert.equal(await page.evaluate(() => mc.focus().path), "/w/billing", "an open page is the focus");
  assert.equal(await page.evaluate(() => mc.ringPath("/w/search-box")), false, "an open page stays");
  assert.equal(await page.evaluate(() => ui.page.name), "billing");
});

test("a refresh or activation keeps the control Tab reached, in the board's views and on a workspace's page, even while the page reads as unfocused", async page => {
  await page.evaluate(() => { document.hasFocus = () => false });  // Center's window isn't key, yet the page has the keys (behind a ride, a background --uitest: #846)
  let ts = 2;
  const kept = async (sel, snap = SNAP) => { await page.focus(sel); await page.evaluate(u => mc.update(u), moved(snap, ts++));
    assert.equal(await page.evaluate(s => document.activeElement === document.querySelector(s), sel), true, `a refresh dropped the focus from ${sel}`) };
  await page.click("#bar .seg button:has-text('List')");
  for (const sel of ["#lc-needs", "#lg-project"]) {
    await kept(sel);
    await page.keyboard.press("Enter");  // keyboard activation rebuilds #main and keeps the control's place
    assert.equal(await page.evaluate(s => document.activeElement === document.querySelector(s), sel), true, `Enter dropped the focus from ${sel}`);
  }
  await page.evaluate(() => { ui.listOnly = "you"; renderMain() });
  await page.focus("#lc-glance"); await page.keyboard.press("Enter");  // removing the glance chip hands focus to a remaining List control
  assert.ok(await page.evaluate(() => !!document.activeElement.closest(".lsum")), "clearing #lc-glance dropped the focus to body");
  const SNAP_FS = {...SNAP, pucks: SNAP.pucks.map((p, i) => i ? p : {...p, full_send: true, full_send_since: 1700000000})};
  await page.evaluate(u => mc.update(u), SNAP_FS); await page.click("#fsbox");
  await kept("#fs-logtog", SNAP_FS);
  await page.evaluate(() => { ui.fsPick = null; renderMain() });  // fleet view: row buttons keep focus across refreshes
  await kept("#" + await page.$eval("button.fsfn", el => el.id), SNAP_FS);
  const SNAP_PG = {...SNAP, pucks: [
    ...SNAP.pucks.map(p => p.name === "billing" ? {...p, state: "needs",
      mr: {iid: 42, web_url: "https://example.com/mr/42", pipeline: "failed", forge: "github"},
      moves: [{kind: "ci", jobs: ["lint"]}],
      agent: {state: "idle", type: "claude", last: "", since: 1700000000000, task: "", tool: "", input: ""}} : p),
    puck("back", "Back workspace", "working", {steps: [{name: "mr_open", status: "done"}]}),
  ]};
  await page.evaluate(u => { mc.update(u); mc.openPage("billing") }, SNAP_PG);
  for (const sel of ["#pb-back", "#pb-mv-ci", "#pb-basement", "#pb-open", "#wp-viewlog", "#wp-mr", "#wp-open", "#wa-commits"]) await kept(sel, SNAP_PG);
  await page.focus("#wa-commits"); await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "wa-commits", "Enter dropped the focus from #wa-commits");
  await page.focus("#pb-mv-ci"); await page.keyboard.press("Enter");  // act() disables #pb-mv-ci on rebuild -> falls back to an enabled toolbar control
  assert.equal((await active(page)).id, "pb-basement", "activating #pb-mv-ci dropped focus to body when disabled");
  await page.evaluate(u => { delete ui.acting.billing; mc.update(u) }, moved(SNAP_PG, ts++));
  await page.focus("#pb-mv-ci");
  const SNAP_PG_NO_MV = {...SNAP_PG, pucks: SNAP_PG.pucks.map(p => p.name === "billing" ? {...p, moves: []} : p)};
  await page.evaluate(u => mc.update(u), moved(SNAP_PG_NO_MV, ts++));  // move vanished on refresh -> falls back in the toolbar
  assert.equal((await active(page)).id, "pb-basement", "removing #pb-mv-ci on refresh dropped focus to body");
  await page.focus("#pb-back"); await page.evaluate(u => { keysLeft(); mc.update(u) }, moved(SNAP_PG_NO_MV, ts++));  // never taken back from the chat composer ...
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "a refresh focus()ed the page's bar with the keys in the composer");
  await page.evaluate(() => dispatchEvent(new Event("focus")));  // ... but there again with the keys
  assert.equal((await active(page)).id, "pb-back");
  // page -> page (synchronous and deferred) never carries toolbar focus to another open page, including a same-named workspace on another host
  await page.focus("#pb-back"); await page.evaluate(() => mc.openPage("auth-login"));
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "synchronous page -> page carried toolbar focus");
  await page.focus("#pb-back"); await page.evaluate(u => { keysLeft(); mc.update(u); mc.openPage("billing"); dispatchEvent(new Event("focus")) }, moved(SNAP_PG_NO_MV, ts++));
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "deferred page -> page inherited toolbar focus");
  const SNAP_PG_REMOTE = {...SNAP_PG_NO_MV, pucks: SNAP_PG_NO_MV.pucks.map(p => p.name === "billing" ? {...p, host: "remote", _runHost: "remote"} : p)};
  await page.focus("#pb-back"); await page.evaluate(([u1, u2]) => { keysLeft(); mc.update(u1); mc.update(u2); mc.openPage("billing"); dispatchEvent(new Event("focus")) }, [moved(SNAP_PG_NO_MV, ts++), moved(SNAP_PG_REMOTE, ts++)]);
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "deferred reopen of same-named workspace on another host inherited toolbar focus");
  // page -> board while focusLater is armed never steals focus onto a board control (including a workspace named "back" with #pg-back)
  await page.focus("#pb-back"); await page.evaluate(u => { keysLeft(); mc.update(u); closePage(); dispatchEvent(new Event("focus")) }, moved(SNAP_PG_REMOTE, ts++));
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "closing a page left a stale bar focusLater armed");
  // board -> page while keysAway is true never captures board-bar #q into focusLater
  await page.focus("#q"); await page.evaluate(() => { keysLeft(); mc.openPage("billing"); closePage(); dispatchEvent(new Event("focus")) });
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "board -> page captured #q into focusLater");
});

// The next tests, down to the composer's, hold one rule: a click or a refresh of the Desk or a workspace's page never drops the keyboard's place, nor
// hands it to a control that acts on something else. The same code keeps it for all that can be on show: renderMain for each view of the Desk (Overview,
// List, Full send, Loft) and the page, refocusIn for the bar, dock, parked rail and footer around them, syncSheet for an answer sheet over them, and
// dqClose as the Decision Queue opened over any of them closes.

const richRig = async page => {  // a board with every kind of control on it, and probeAll: each visible one must keep the focus through a refresh
  await page.evaluate(() => { document.hasFocus = () => false });
  const day = new Date().toISOString().slice(0, 10);
  const richPuck = (name, goal, state, extra = {}) => puck(name, goal, state, {
    why: "waiting on review", progress: 0.4, steps: ["mr_open", "ci_green", "reviewed", "verified", "merge"],
    step_index: 1, step: "ci_green", owner: "agent", action: "Fix CI",
    mr: {iid: 42, ref: "#42", title: goal, state: "opened", web_url: "https://example.com/mr/42",
      pipeline: "failed", pipeline_url: "https://example.com/pipe/1", forge: "github", author: "alice",
      approvals: 1, approvals_required: 2, threads: 1, threads_total: 3, conflicts: false,
      verify: {verdict: "fail", round: 1, max_rounds: 3, defects: ["d1"], unproven: ["u1"],
        summary: "some summary", evidence: "https://example.com/ev/1",
        thumbs: [{label: "light", data_uri: "data:image/png;base64,AAAA"}]}},
    agent: {state: "working", type: "claude", last: "First paragraph.\n\nSecond paragraph.",
      since: 1700000000000, idle_h: 0.5, task: "work", tool: "bash", input: "make test",
      session_id: "session", session_harness: "claude"},
    ...extra,
  });
  const nowSec = Date.now() / 1000;
  const RICH = {
    ts: 100, scanned: 100,
    pucks: [
      richPuck("ask-me", "Waiting question", "needs", {
        mr: {iid: 40, ref: "#40", title: "Waiting question", state: "opened", web_url: "https://example.com/mr/40", pipeline: "success", forge: "github", author: "alice"},
        agent: {state: "waiting", type: "claude", last: "Long question line 1\nLine 2\nLine 3\n" + "x".repeat(150),
          since: 1700000000000, idle_h: 0.2, task: "t", tool: "", input: "", session_id: "session-one", session_harness: "claude"},
      }),
      richPuck("trust-me", "Trust question", "needs", {
        mr: {iid: 41, ref: "#41", title: "Trust question", state: "opened", web_url: "https://example.com/mr/41", pipeline: "success", forge: "github", author: "alice"},
        agent: {state: "waiting", type: "claude", last: "Trust?", asking: {kind: "trust", text: "Trust folder?"},
          since: 1700000000000, idle_h: 0.3, task: "t", tool: "", input: ""},
      }),
      richPuck("crashed-one", "Crashed task", "crashed", {
        mr: {iid: 44, ref: "#44", title: "Crashed task", state: "opened", web_url: "https://example.com/mr/44", pipeline: "failed", forge: "github", author: "alice"},
        agent: {state: "idle", type: "claude", last: "boom", since: 1700000000000, idle_h: 1.5, task: "", tool: "", input: ""},
      }),
      richPuck("merge-me", "Merge ready", "raised", {
        step: "merge", step_index: 4,
        mr: {iid: 43, ref: "#43", title: "Merge ready", state: "opened", web_url: "https://example.com/mr/43",
          pipeline: "success", pipeline_url: "https://example.com/pipe/2", forge: "github", author: "alice"},
        agent: {state: "idle", type: "claude", last: "done", since: 1700000000000, idle_h: 2.0, task: "", tool: "", input: ""},
      }),
      richPuck("working-1", "Working task", "working", {
        moves: [{kind: "ci", jobs: ["lint"]}],
        cleanup_skip: {code: "dirty", reason: "Uncommitted edits", commits: ["abc fix"]},
      }),
      richPuck("done-1", "Done 1", "done", {mr: null, step: "done", step_index: 5, agent: {state: "idle", type: "claude", last: "", since: 1700000000000, idle_h: 4}}),
      richPuck("done-2", "Done 2", "done", {mr: null, step: "done", step_index: 5, agent: {state: "idle", type: "claude", last: "", since: 1700000000000, idle_h: 5}}),
      ...Array.from({length: 12}, (_, i) => richPuck(`quiet-${i}`, `Quiet ${i}`, "quiet", {
        mr: {iid: 50 + i, ref: `#${50 + i}`, title: `Quiet ${i}`, state: "opened", web_url: `https://example.com/mr/${50 + i}`, pipeline: "success", forge: "github", author: "alice"},
        step: "approved", step_index: 3, agent: {state: "idle", type: "claude", last: "", since: 1700000000000, idle_h: 3 + i},
      })),
      richPuck("fs-1", "Full send 1", "needs", {
        full_send: true, full_send_since: 1700000000,
        mr: {iid: 99, ref: "#99", title: "Full send 1", state: "opened", web_url: "https://example.com/mr/99", pipeline: "failed", forge: "github", author: "alice"},
        agent: {state: "waiting", type: "claude", last: "Approve?", since: 1700000000000, idle_h: 0.1, task: "", tool: "", input: ""},
        activity: [
          {ts: nowSec - 300, kind: "stage", summary: "1.1 mr_open/agent -> 1.2 ci_green/agent"},
          {ts: nowSec - 200, kind: "dispatch", summary: "Started claude (claude via claude)", agent: "claude"},
          {ts: nowSec - 150, kind: "stage", summary: "1.2 ci_green/agent → 1.1 mr_open/agent"},
          {ts: nowSec - 100, kind: "stage", summary: "1.1 mr_open/agent → 1.2 ci_green/agent"},
          {ts: nowSec - 60, kind: "stage", summary: "1.2 ci_green/agent → 1.1 mr_open/agent"},
        ],
      }),
      richPuck("parked-1", "Parked (parked)", "quiet", {mr: null, hidden: true, goal: "Paused (parked)", agent: {state: "idle", type: "", last: "", idle_h: 10}}),
    ],
  };
  let tick = 1;
  const tickSnap = snap => {
    tick++;
    return {
      ...snap, ts: 100 + tick * 60, scanned: 100 + tick * 60,
      pucks: snap.pucks.map(p => ({
        ...p, sig: p.sig + ":" + tick, why: `waiting ${tick}`,
        agent: {...p.agent, idle_h: (p.agent.idle_h || 0) + tick * 0.25,
          last: p.agent.last ? p.agent.last + (tick % 2 ? "." : "!") : ""},
      })),
    };
  };
  const probeAll = async (label, snap, expected = []) => {  // expected: ids that must be among them, so a control a fixture no longer draws is missed
    const items = await page.evaluate(() => {
      const sel = 'a[href], button:not(:disabled), input:not(:disabled), textarea:not(:disabled), select:not(:disabled), summary, [tabindex]:not([tabindex="-1"])';
      window.__visFocusables = () => [...document.querySelectorAll(sel)].filter(el => {
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== "hidden";
      });
      return window.__visFocusables().map((el, i) => ({
        i, tag: el.tagName.toLowerCase(), id: el.id || "", name: el.dataset?.name || "", host: el.dataset?.host || "",
        cls: typeof el.className === "string" ? el.className : "",
        text: (el.innerText || el.getAttribute("aria-label") || el.title || "").replace(/\s+/g, " ").trim().slice(0, 40),
      }));
    });
    assert.deepEqual(expected.filter(id => !items.some(it => it.id === id)), [], `${label}: a control to probe isn't on show`);
    const bad = [];
    for (const it of items) {
      const focused = await page.evaluate(item => {
        const el = item.id ? document.getElementById(item.id)
          : window.__visFocusables().find(e => item.name && e.dataset?.name === item.name && (e.dataset?.host || "") === item.host)
            || window.__visFocusables()[item.i];
        if (!el) return false;
        window.__probeEl = el;
        el.focus();
        return document.activeElement === el;
      }, it);
      assert.equal(focused, true, `${label}: failed to focus ${it.tag}#${it.id}.${it.cls}(${it.text})`);
      await page.evaluate(u => window.mc.update(u), tickSnap(snap));
      const after = await page.evaluate(() => {
        const ae = document.activeElement;
        return {isBody: ae === document.body, sameEl: ae === window.__probeEl, id: ae.id || "", name: ae.dataset?.name || "", host: ae.dataset?.host || ""};
      });
      const same = !after.isBody && (it.id ? after.id === it.id : it.name ? after.name === it.name && after.host === it.host : after.sameEl);
      if (!same) bad.push(`${it.tag}#${it.id}.${it.cls}(${it.text}) -> ${after.isBody ? "body" : `#${after.id || after.name}`}`);
    }
    assert.deepEqual(bad, [], `${label}: focus dropped or jumped on refresh: ${bad.join(", ")}`);
  };

  const nextTs = () => 100 + (++tick) * 60;
  const RICH_ASK_DONE = {...RICH, pucks: RICH.pucks.map(p => p.name === "ask-me" ? {...p, state: "working", agent: {...p.agent, state: "working", last: "short"}} : p)};
  return {day, richPuck, nowSec, RICH, RICH_ASK_DONE, tickSnap, nextTs, probeAll};
};

test("the Desk's Overview and List: every visible control keeps the focus through a refresh and its own Enter", async page => {
  const {RICH, RICH_ASK_DONE, tickSnap, probeAll} = await richRig(page);
  // Overview: docked agent cards (Answer/Open/Full question), Hide agents, shelf chips & +N more
  await page.evaluate(s => window.mc.update(s), RICH);
  await probeAll("Overview", RICH, ["ac-sid-ask-me", "ag-fold"]);
  const fullqId = await page.$eval("article.acard[data-name='ask-me'] button.fullq", el => el.id);
  await page.focus("#" + fullqId); await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, fullqId, "Enter dropped focus from agentCard Full question");
  await page.focus("#ag-fold"); await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "ag-fold", "Enter dropped focus from Agents Hide/Show");
  await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "ag-fold", "second Enter dropped focus from Agents Show");
  const shMore = await page.$eval(".shelf .chip.more", el => el.id);
  await page.focus("#" + shMore); await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, shMore, "Enter dropped focus from shelf +N more");
  await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, shMore, "Enter dropped focus from shelf Show less");
  // agentCard Full question vanishing on refresh falls back to that card's Open button
  await page.focus("#" + fullqId);
  await page.evaluate(u => mc.update(u), tickSnap(RICH_ASK_DONE));
  assert.ok((await active(page)).id.startsWith("ac-open-"), "removing Full question dropped focus off the agent card");
  await page.evaluate(u => mc.update(u), tickSnap(RICH));

  // List: Answer, Open (trust), Inspect failure, Review merge, Done Show/Hide, plus Tab forward check & row fallback
  await page.click("#bar .seg button:has-text('List')");
  await probeAll("List", RICH);
  await page.focus("#lm-done");
  await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "lm-done", "Enter dropped focus from Done Show");
  assert.equal(await page.textContent("#lm-done"), "Hide");
  await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "lm-done", "Enter dropped focus from Done Hide");
  const ansBtnId = await page.$eval("article.lrow[data-name='ask-me'] button.lbtn", el => el.id);
  await page.focus("#" + ansBtnId);
  await page.evaluate(u => mc.update(u), tickSnap(RICH));
  assert.equal((await active(page)).id, ansBtnId, "rebuilt List Answer row dropped focus");
  await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => document.activeElement.closest(".lchips")), null, "Tab after rebuilt Answer row restarted at first List chip");
  // When Answer vanishes on refresh (agent resumes working), focus falls back to the row instead of body
  await page.focus("#" + ansBtnId);
  await page.evaluate(u => mc.update(u), tickSnap(RICH_ASK_DONE));
  assert.equal((await active(page)).name, "ask-me", "removing List Answer button dropped focus off its row");
  await page.evaluate(u => mc.update(u), tickSnap(RICH));
});

test("the Desk's Full send view: every control keeps the focus through a refresh, and an incident's button follows its incident", async page => {
  const {richPuck, nowSec, RICH, tickSnap, probeAll} = await richRig(page);
  await page.evaluate(s => window.mc.update(s), RICH);
  // Full send fleet: Open its lanes and all fleet controls survive refresh
  await page.click("#fsbox");
  await probeAll("Full send fleet", RICH);

  // Full send detail & fleet incident IDs follow the incident, not its positional rank
  await page.evaluate(() => toView("fullsend"));
  const fsOffBefore = await page.$eval("#fslog-b .fsoff button", el => el.id);
  await page.focus("#" + fsOffBefore);
  const RICH_FS_MORE = {...RICH, pucks: [...RICH.pucks, richPuck("fs-0", "Urgent fs", "working", {
    full_send: true, full_send_since: 1700000000,
    activity: [
      {ts: nowSec - 500, kind: "dispatch", summary: "Started codex (codex via codex)", agent: "codex"},
      {ts: nowSec - 400, kind: "dispatch", summary: "Started claude (claude via claude)", agent: "claude"},
    ],
  })]};
  await page.evaluate(u => mc.update(u), tickSnap(RICH_FS_MORE));
  assert.equal((await active(page)).id, fsOffBefore, "prepending a higher-rank Full send incident jumped focus to another card");
  await page.evaluate(() => fsSelect("fs-1"));
  await probeAll("Full send detail", RICH_FS_MORE);
  // Full send detail swimlane pin keeps focus even when fsPanelSig rebuilds #fslog-b
  const fsPin = await page.$eval("#fslog-b button.fspin", el => el.id);
  assert.ok(fsPin.startsWith("fst-off-"), `expected fst-off- id, got ${fsPin}`);
  await page.focus("#" + fsPin);
  await page.evaluate(u => mc.update(u), tickSnap({...RICH_FS_MORE, pucks: RICH_FS_MORE.pucks.map(p => p.name === "fs-1" ? {...p, full_send_status: "Updated status"} : p)}));
  assert.equal((await active(page)).id, fsPin, "Full send detail swimlane pin lost focus on rebuild");
  // Non-modal #fs-conf-pop open while focus is outside it must NOT cause refreshes to drop focus
  await page.click("#fs-conf-info");
  await page.waitForSelector("#fs-conf-pop");
  await page.focus("#fs-pret");
  await page.evaluate(u => mc.update(u), tickSnap({...RICH_FS_MORE, pucks: RICH_FS_MORE.pucks.map(p => p.name === "fs-1" ? {...p, full_send_status: "Status while pop open"} : p)}));
  assert.equal((await active(page)).id, "fs-pret", "refresh dropped focus while non-modal #fs-conf-pop was open outside it");
  await page.evaluate(() => fsConfPopClose());
  // Full send detail: pressing Enter on a disabled agent option falls back to #fs-pret (never body)
  await page.evaluate(() => { delete ui.ask["fs-1"]; render(); mc.asked({name: "fs-1", kind: "menu", question: "Approve deploy?", options: [{key: "1", label: "Approve"}, {key: "2", label: "Stop"}]}) });
  const fsAnsOpt = await page.$eval("#fslog-b .aopts button", el => el.id);
  await page.focus("#" + fsAnsOpt);
  await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "aq", "Enter on Full send detail agent option dropped focus to body, or onto Return to the board");
  await page.evaluate(() => { delete ui.ask["fs-1"]; delete ui.acting["fs-1"] });
});

test("a workspace's page: every visible control keeps the focus through a refresh, and one its own Enter turns off or takes away hands it to its neighbour", async page => {
  const {day, RICH, tickSnap, probeAll} = await richRig(page);
  await page.evaluate(s => window.mc.update(s), RICH);
  // Workspace page: Last message, Pipeline, Refresh insights, Evidence, thumbs, quiet-checks fold, cleanup_skip
  const pagePayload = {
    name: "working-1",
    facts: {
      mr_live: {pipeline: "failed", pipeline_url: "https://example.com/pipe/1", jobs: [{name: "lint", status: "failed"}]},
      puck: {agent: {last: "First paragraph.\n\nSecond paragraph."}},
      history: [
        {ts: `${day} 10:09`, text: "CI failed"},
        {ts: `${day} 10:08`, text: "checked: unchanged"},
        {ts: `${day} 10:07`, text: "no action needed"},
        {ts: `${day} 10:06`, text: "CI passed"},
        {ts: `${day} 10:04`, text: "checked: unchanged"},
        {ts: `${day} 10:03`, text: "SKIPPED again"},
      ],
      git: {commits: [{ts: `${day} 10:01`, subject: "fix: thing"}]},
    },
    layout: {tiles: [{title: "T", widget: "stat", props: {value: "1", label: "x"}},
      {title: "Links", widget: "links", props: {links: [{label: "Docs", url: "https://example.com/docs"}]}}]},
    designed: Math.floor(Date.now() / 1000),
  };
  await page.evaluate(() => mc.openPage("working-1"));
  await page.evaluate(r => window.mc.page(r), pagePayload);
  await probeAll("Workspace page", RICH);

  // Verify Tab order after refresh on Pipeline, Last message, Refresh insights, Evidence (never restarts at Open in GitHub)
  for (const id of ["wp-lastmsg", "wp-ins-refresh", "wp-pipe", "wp-evidence"]) {
    await page.focus("#" + id);
    await page.evaluate(u => mc.update(u), tickSnap(RICH));
    assert.equal((await active(page)).id, id, `refresh dropped focus from #${id}`);
    await page.keyboard.press("Tab");
    assert.notEqual((await active(page)).id, "pb-open", `Tab after refresh on #${id} restarted at Open in GitHub`);
  }
  // Thumb zoom: closing via Escape after a background refresh rebuilt or prepended thumbs restores focus to the exact same thumb, never an unrelated one or another page's thumb
  const origThumbId = await page.$eval(".vthumbs button.vthumb", el => el.id);
  await page.focus("#" + origThumbId);
  await page.keyboard.press("Enter");
  await page.waitForSelector(".vzoom");
  await page.evaluate(u => mc.update(u), tickSnap(RICH));
  await page.keyboard.press("Escape");
  assert.equal((await active(page)).id, origThumbId, "Escape from thumb zoom after refresh dropped focus");
  // Prepending a different screenshot while zoomed still restores focus to the original screenshot's thumb
  await page.keyboard.press("Enter");
  await page.waitForSelector(".vzoom");
  const RICH_PREPEND_THUMB = {...RICH, pucks: RICH.pucks.map(p => p.name === "working-1" ? {...p, mr: {...p.mr, verify: {...p.mr.verify,
    thumbs: [{label: "dark", data_uri: "data:image/png;base64,BBBB"}, ...p.mr.verify.thumbs]}}} : p)};
  await page.evaluate(u => mc.update(u), tickSnap(RICH_PREPEND_THUMB));
  await page.keyboard.press("Escape");
  assert.equal((await active(page)).id, origThumbId, "Escape from thumb zoom jumped to prepended screenshot");
  // Switching workspace pages underneath an open zoom does not focus the other page's thumb on Escape
  await page.focus("#" + origThumbId);
  await page.keyboard.press("Enter");
  await page.waitForSelector(".vzoom");
  await page.evaluate(() => mc.openPage("merge-me"));
  await page.keyboard.press("Escape");
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "Escape from thumb zoom focused another page's thumbnail");
  await page.evaluate(() => mc.openPage("working-1"));
  await page.evaluate(u => mc.update(u), tickSnap(RICH));
  await page.evaluate(r => window.mc.page({...r, req: ui.page.req}), pagePayload);
  // Last message: Enter toggles details and stays focused across refresh
  await page.focus("#wp-lastmsg");
  await page.keyboard.press("Enter");
  await page.evaluate(u => mc.update(u), tickSnap(RICH));
  assert.equal((await active(page)).id, "wp-lastmsg", "refresh after toggling Last message dropped focus");
  assert.equal(await page.evaluate(() => document.getElementById("wp-lastmsg").parentElement.open), true);

  // Refresh insights: Enter starts loading (picking...) and keeps focus; a second Enter while loading does NOT fire a duplicate request
  const freshBefore = (await posts(page, "page")).filter(m => m.fresh).length;
  await page.focus("#wp-ins-refresh");
  await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "wp-ins-refresh", "Enter on Refresh insights dropped focus while loading");
  assert.match(await page.textContent(".ins"), /picking for this workspace/);
  await page.keyboard.press("Enter");
  assert.equal((await posts(page, "page")).filter(m => m.fresh).length, freshBefore + 1, "second Enter while loading dispatched a duplicate fresh designer request");
  await page.evaluate(r => window.mc.page({...r, req: ui.page.req}), pagePayload);
  assert.equal((await active(page)).id, "wp-ins-refresh", "page reply dropped focus from Refresh insights");

  // Quiet-checks fold: refresh keeps focus; Enter expands in place (not body) and next Tab lands on the second fold
  const [q1, q2] = await page.$$eval("ol.act button.quiet", els => els.map(e => e.id));
  assert.ok(q1 && q2, "expected two quiet-check folds");
  await page.focus("#" + q1);
  await page.evaluate(u => mc.update(u), tickSnap(RICH));
  assert.equal((await active(page)).id, q1, "refresh dropped focus from quiet-checks fold");
  await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, q1, "Enter on quiet-checks fold dropped focus to body");
  assert.equal(await page.evaluate(id => document.getElementById(id).tagName, q1), "LI");
  await page.evaluate(u => mc.update(u), tickSnap(RICH));
  assert.equal((await active(page)).id, q1, "refresh dropped focus from expanded quiet-checks row");
  await page.keyboard.press(ENGINE === "webkit" && process.platform === "darwin" ? "Alt+Tab" : "Tab");  // Safari's default there: Tab alone skips buttons
  assert.equal((await active(page)).id, q2, "Tab after expanding first quiet-checks fold didn't advance to second fold");

  // Workspace page cancel and Diff-tab fallbacks: wp-mergeno -> wp-merge, wp-goalno -> wp-goal, wp-delno -> wp-del, wp-dmode/dreload/dretry -> wp-tab-diff
  const RICH_MERGE = {...RICH, pucks: RICH.pucks.map(p => p.name === "working-1" ? {...p, moves: [{kind: "merge", how: "squash", target: "main"}]} : p)};
  await page.evaluate(u => mc.update(u), tickSnap(RICH_MERGE));
  await page.focus("#wp-merge"); await page.keyboard.press("Enter");
  await page.focus("#wp-mergeno"); await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "wp-merge", "Cancel merge didn't return focus to #wp-merge");
  await page.focus("#wp-goal"); await page.keyboard.press("Enter");
  await page.focus("#wp-goalno"); await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "wp-goal", "Cancel goal didn't return focus to #wp-goal");
  await page.focus("#wp-del"); await page.keyboard.press("Enter");
  await page.evaluate(() => mc.tree({op: "info", path: "/w/working-1", dirty: 0, untracked: 0, unpushed: 0}));
  await page.focus("#wp-delno"); await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "wp-del", "Keep it didn't return focus to #wp-del");
  await page.click("#wp-tab-diff");
  await page.evaluate(() => mc.tree({op: "diff", req: ui.page.diff.req, path: "/w/working-1", mode: ui.page.diff.mode, error: "git error"}));
  await page.focus("#wp-dretry"); await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "wp-tab-diff", "Diff Retry while loading dropped focus to body");
  await page.evaluate(() => mc.tree({op: "diff", req: ui.page.diff.req, path: "/w/working-1", mode: ui.page.diff.mode, base: "main", head: "abc", files: []}));
  await page.focus("#wp-dmode-head"); await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "wp-tab-diff", "Diff mode switch while loading dropped focus to body");
  await page.evaluate(() => mc.tree({op: "diff", req: ui.page.diff.req, path: "/w/working-1", mode: ui.page.diff.mode, base: "main", head: "abc", files: []}));
  await page.focus("#wp-dreload"); await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "wp-tab-diff", "Diff reload while loading dropped focus to body");
  await page.click("#wp-tab-overview");
});

test("on a workspace's page or in the answer sheet, a question replaced by a refresh or just answered never leaves the focus on another option Enter would send", async page => {
  const {RICH, tickSnap, nextTs} = await richRig(page);
  await page.evaluate(s => window.mc.update(s), RICH);
  await page.evaluate(() => mc.openPage("working-1"));
  // Replaced ping never transfers focus onto the new question's option button; Enter submits nothing
  await page.evaluate(() => mc.bell(1, false, [{id: "ping-1", ws: ["working-1"], text: "Deploy now?\n\nhttps://example.com/runbook", options: ["Yes", "No"], ts: Date.now() / 1000}]));
  const p1Link = await page.$eval(".needs .askwhy a", el => el.id);
  await page.focus("#" + p1Link);
  await page.evaluate(u => mc.update(u), tickSnap(RICH));
  assert.equal((await active(page)).id, p1Link, "ping explanation link lost focus on refresh");
  const p1Opt = await page.$eval(".needs .pchips button", el => el.id);
  await page.focus("#" + p1Opt);
  await page.evaluate(u => mc.update(u), tickSnap(RICH));
  assert.equal((await active(page)).id, p1Opt, "unchanged ping option lost focus on refresh");
  const pingPostsBefore = (await posts(page, "answerPing")).length;
  await page.evaluate(() => mc.bell(1, false, [{id: "ping-2", ws: ["working-1"], text: "Delete prod?", options: ["Yes", "No"], ts: Date.now() / 1000}]));
  const p2Opt = await page.$eval(".needs .pchips button", el => el.id);
  assert.notEqual(p2Opt, p1Opt, "replacement ping reused option id even with identical option labels");
  assert.equal(await page.evaluate(() => document.activeElement.matches(".needs [id^='ap-q-']")), true, "replaced ping focused a new option (or dropped the focus) instead of the question's text");
  await page.keyboard.press("Enter");
  assert.equal((await posts(page, "answerPing")).length, pingPostsBefore, "Enter after ping replacement submitted the replacement option");
  // Even an adversarial 32-bit FNV-1a hash collision (ping-6067 vs ping-28407) must NOT transfer focus onto the replacement option
  await page.evaluate(() => mc.bell(1, false, [{id: "ping-6067", ws: ["working-1"], text: "Deploy build 6067?", options: ["Yes", "No"], ts: Date.now() / 1000}]));
  const colOpt1 = await page.$eval(".needs .pchips button", el => el.id);
  await page.focus("#" + colOpt1);
  await page.evaluate(() => mc.bell(1, false, [{id: "ping-28407", ws: ["working-1"], text: "Deploy build 28407?", options: ["Yes", "No"], ts: Date.now() / 1000}]));
  const colOpt2 = await page.$eval(".needs .pchips button", el => el.id);
  assert.equal(colOpt2, colOpt1, "expected FNV-1a collision pair to share DOM id");
  assert.equal(await page.evaluate(() => document.activeElement.matches(".needs [id^='ap-q-']")), true, "h32-colliding replacement ping stole focus (or dropped the focus) instead of the question's text");
  await page.evaluate(() => mc.bell(0, false, []));

  // Agent answerBox options (aopt-*): refresh keeps focus, question replacement never transfers focus, Enter on workspace page and answerSheet never drops to body
  const RICH_SAME_ASK = {...RICH, ts: nextTs(), scanned: nextTs(), pucks: RICH.pucks.map(p => p.name === "ask-me" ? {...p, why: "updated why"} : {...p, sig: p.sig + ":s"})};
  await page.evaluate(u => { mc.update(u); mc.openPage("ask-me"); mc.asked({name: "ask-me", kind: "menu", question: "Run deploy?", options: [{key: "1", label: "Yes"}, {key: "2", label: "No"}]}) }, RICH_SAME_ASK);
  const a1Opt = await page.$eval(".needs .aopts button", el => el.id);
  await page.focus("#" + a1Opt);
  await page.evaluate(u => mc.update(u), {...RICH_SAME_ASK, ts: nextTs(), scanned: nextTs(), pucks: RICH_SAME_ASK.pucks.map(p => p.name === "ask-me" ? {...p, why: "updated why 2"} : p)});
  assert.equal((await active(page)).id, a1Opt, "unchanged agent option lost focus on refresh");
  const ansPostsBefore = (await posts(page, "answer")).length;
  await page.evaluate(() => mc.asked({name: "ask-me", kind: "menu", question: "Drop database?", options: [{key: "1", label: "Yes"}, {key: "2", label: "No"}]}));
  const a2Opt = await page.$eval(".needs .aopts button", el => el.id);
  assert.notEqual(a2Opt, a1Opt, "replacement agent question reused option id");
  assert.equal(await page.evaluate(() => document.activeElement.matches(".needs #aq")), true, "replaced agent question focused the new option (or dropped the focus) instead of the question's text");
  await page.keyboard.press("Enter");
  assert.equal((await posts(page, "answer")).length, ansPostsBefore, "Enter after agent question replacement submitted the replacement option");
  // Activating an agent option on the workspace page with a bell ping also mounted must NOT jump focus onto the ping's Dismiss button
  await page.evaluate(() => mc.bell(1, false, [{id: "ping-side", ws: ["ask-me"], text: "Unrelated ping?", options: ["Keep", "Drop"], ts: Date.now() / 1000}]));
  const sidePingsBefore = (await posts(page, "answerPing")).length;
  await page.focus("#" + a2Opt);
  await page.keyboard.press("Enter");
  assert.equal(await page.evaluate(() => document.activeElement !== document.body && !!document.activeElement.closest("#main")), true, "Enter on page agent option dropped focus to body when disabled");
  assert.equal(await page.evaluate(() => document.activeElement.id.startsWith("ap-")), false, "Enter on agent option jumped focus into the unrelated bell ping box");
  await page.keyboard.press("Enter");
  assert.equal((await posts(page, "answerPing")).length, sidePingsBefore, "second Enter after agent option dismissed the unrelated bell ping");
  await page.evaluate(() => { mc.bell(0, false, []); delete ui.ask["ask-me"]; closePage(); toView("overview") });
  // Activating an agent option in answerSheet (single waiting agent) disables it and falls back to #ahead so Escape still works
  const SINGLE_WAIT = {ts: nextTs(), scanned: nextTs(), pucks: [RICH.pucks.find(p => p.name === "ask-me")]};
  await page.evaluate(u => { mc.update(u); openAnswer("ask-me"); mc.asked({name: "ask-me", kind: "menu", question: "Ship it?", options: [{key: "1", label: "Ship"}, {key: "2", label: "Wait"}]}) }, SINGLE_WAIT);
  const shOpt = await page.$eval(".sheet .aopts button", el => el.id);
  await page.focus("#" + shOpt);
  await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "ahead", "Enter on answerSheet option dropped focus to body instead of #ahead");
  await page.keyboard.press("Escape");
  assert.equal(await page.$(".sheet"), null, "Escape after answerSheet option Enter didn't close the sheet");
  await page.evaluate(u => { delete ui.ask["ask-me"]; delete ui.acting["ask-me"]; mc.update(u) }, tickSnap(RICH));
});

test("the Desk's Overview and List: a control that goes as it is used, or on a refresh, never hands the focus to an unrelated workspace", async page => {
  const {richPuck, RICH, tickSnap, nextTs} = await richRig(page);
  await page.evaluate(s => window.mc.update(s), RICH);
  // List Done Show/Hide vanishing falls back to the last List row (not top row/chips)
  await page.evaluate(() => toView("list"));
  await page.focus("#lm-done");
  const RICH_NO_DONE = {...RICH, pucks: RICH.pucks.filter(p => p.state !== "done")};
  await page.evaluate(u => mc.update(u), tickSnap(RICH_NO_DONE));
  assert.equal(await page.evaluate(() => { const rows = [...document.querySelectorAll("#main article.lrow")]; return rows.length > 0 && document.activeElement === rows.at(-1) }), true, "vanishing #lm-done didn't fall back to the last List row");
  // Overview <-> List view switch via paletteAction preserves the j/k workspace ring
  await page.evaluate(u => { mc.update(u); toView("overview") }, tickSnap(RICH));
  await page.evaluate(() => ringBack("working-1"));
  assert.equal((await active(page)).name, "working-1");
  await page.evaluate(() => mc.paletteAction("view", "list"));
  assert.equal((await active(page)).name, "working-1", "Overview -> List via paletteAction lost the j/k ring");
  // One-way self-removing controls on Enter: hub-*, ov-crumb, qn-aside, qn-parked, ag-clear, none-clear
  const STACK_SNAP = {...RICH, ts: nextTs(), scanned: nextTs(), pucks: [
    ...RICH.pucks,
    richPuck("stack-a", "Stack A", "working"),
    richPuck("stack-b", "Stack B", "working"),
    richPuck("stack-c", "Stack C", "working"),
  ]};
  await page.evaluate(u => { mc.update(u); toView("overview") }, STACK_SNAP);
  const hubId = await page.$eval("#main .fan .hub", el => el.id);
  await page.focus("#" + hubId);
  await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "ov-crumb", "Enter on stack hub didn't hand focus to #ov-crumb");
  await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, hubId, "Enter on #ov-crumb didn't return focus to the stack hub just left");
  // A passive background refresh dissolving a stack must NOT jump focus onto an unrelated workspace or pop its hover card
  await page.focus("#" + hubId);
  await page.evaluate(u => mc.update(u), tickSnap(RICH));
  assert.equal(await page.evaluate(() => document.activeElement === document.body && !document.getElementById("hcard")), true, "dissolving a stack on refresh jumped focus to an unrelated workspace or opened a hover card");
  await page.evaluate(u => mc.update(u), STACK_SNAP);
  await page.fill("#q", "parked");
  await page.focus("#qn-parked");
  await page.keyboard.press("Enter");
  assert.equal(await page.evaluate(() => document.activeElement !== document.body && !!document.activeElement.closest("#main")), true, "Enter on #qn-parked dropped focus to body");
  await page.evaluate(() => { ui.showParked = false; ui.q = "zzz-nomatch"; ui.listOnly = "needs"; toView("list") });
  await page.evaluate(() => { ui.q = "working"; renderMain() });
  await page.focus("#qn-aside");
  await page.keyboard.press("Enter");
  assert.equal(await page.evaluate(() => document.activeElement !== document.body && !!document.activeElement.closest("#main")), true, "Enter on #qn-aside dropped focus to body");
  await page.evaluate(() => { ui.only = "agents"; ui.q = "zzz-nomatch"; render() });
  await page.focus("#ag-clear");
  await page.keyboard.press("Enter");
  assert.equal(await page.evaluate(() => document.activeElement !== document.body && !!document.activeElement.closest("#main")), true, "Enter on #ag-clear dropped focus to body");
  await page.evaluate(() => { ui.only = null; ui.q = ""; mc.paths(["/w/nonexistent"], []) });
  await page.focus("#none-clear");
  await page.keyboard.press("Enter");
  assert.equal(await page.evaluate(() => document.activeElement !== document.body && !!document.activeElement.closest("#main")), true, "Enter on #none-clear dropped focus to body");
  // When every workspace is in Full send and a filter hides them all, Enter on #none-clear hands focus to #none-fs
  const ALL_FS_SNAP = {...RICH, ts: nextTs(), scanned: nextTs(), pucks: [RICH.pucks.find(p => p.name === "fs-1")]};
  await page.evaluate(u => { mc.update(u); mc.paths(["/w/nonexistent"], []) }, ALL_FS_SNAP);
  await page.focus("#none-clear");
  await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "none-fs", "Enter on #none-clear with all workspaces in Full send didn't hand focus to #none-fs");
  await page.evaluate(u => { ui.showParked = false; mc.update(u); toView("list") }, tickSnap(RICH));
});

test("two workspaces of one name, on two hosts or in two repos: a refresh of the Desk never moves the focus from one to the other", async page => {
  const {richPuck, RICH, nextTs} = await richRig(page);
  await page.evaluate(s => window.mc.update(s), RICH);
  await page.evaluate(() => toView("list"));
  const TWIN_SNAP = {
    ts: nextTs(), scanned: nextTs(),
    pucks: [
      richPuck("twin", "Twin A", "needs", {host: "host-a", _runHost: "host-a", path: "/a/twin",
        agent: {state: "waiting", type: "claude", last: "Long question\n" + "a".repeat(150), since: 1700000000000, idle_h: 0.1}}),
      richPuck("twin", "Twin B", "needs", {host: "host-b", _runHost: "host-b", path: "/b/twin",
        agent: {state: "waiting", type: "claude", last: "Long question\n" + "b".repeat(150), since: 1700000000000, idle_h: 0.2}}),
    ],
  };
  await page.evaluate(u => mc.update(u), TWIN_SNAP);
  const twinBBtn = await page.$eval("article.lrow[data-name='twin'][data-host='host-b'] button.lbtn", el => el.id);
  await page.focus("#" + twinBBtn);
  const TWIN_B_WORK = {...TWIN_SNAP, ts: nextTs(), pucks: TWIN_SNAP.pucks.map(p => p._runHost === "host-b" ? {...p, state: "working", agent: {...p.agent, state: "working", last: "ok"}} : p)};
  await page.evaluate(u => mc.update(u), TWIN_B_WORK);
  assert.equal(await page.evaluate(() => document.activeElement.dataset.host), "host-b", "List twin fallback jumped from host-b to host-a");
  // Consecutive refreshes on the now-focused host-b row must keep focus on host-b (not jump to host-a via name-only ringBack)
  await page.evaluate(u => mc.update(u), {...TWIN_B_WORK, ts: nextTs(), pucks: TWIN_B_WORK.pucks.map(p => ({...p, sig: p.sig + ":2", why: "tick 2"}))});
  assert.equal(await page.evaluate(() => document.activeElement.dataset.host), "host-b", "second refresh on List twin row jumped from host-b to host-a");
  await page.evaluate(u => mc.update(u), {...TWIN_B_WORK, ts: nextTs(), pucks: TWIN_B_WORK.pucks.map(p => ({...p, sig: p.sig + ":3", why: "tick 3"}))});
  assert.equal(await page.evaluate(() => document.activeElement.dataset.host), "host-b", "third refresh on List twin row jumped from host-b to host-a");
  // When host-b disappears completely, focus must NOT jump onto host-a's twin
  await page.evaluate(u => mc.update(u), {...TWIN_B_WORK, ts: nextTs(), pucks: TWIN_B_WORK.pucks.filter(p => p._runHost !== "host-b")});
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "disappearing host-b transferred focus onto host-a's twin");
  // Upgrading a unique single-host workspace to multi-host (_runHost unset -> set) keeps the j/k ring
  const SINGLE_HOST = {ts: nextTs(), scanned: nextTs(), pucks: [richPuck("solo", "Solo", "working", {host: "", _runHost: ""})]};
  await page.evaluate(u => { mc.update(u); ringBack("solo") }, SINGLE_HOST);
  assert.equal((await active(page)).name, "solo");
  await page.evaluate(u => mc.update(u), {ts: nextTs(), scanned: nextTs(), pucks: [richPuck("solo", "Solo", "working", {host: "host-a", _runHost: "host-a"})]});
  assert.equal((await active(page)).name, "solo", "adding _runHost on a unique workspace lost the j/k ring");
  // Two repos on one host sharing a workspace name: when the ringed workspace disappears, focus goes to body, never to the other repo's workspace
  const SAME_HOST_REPOS = {ts: nextTs(), scanned: nextTs(), pucks: [
    richPuck("same", "Repo A", "working", {host: "", _runHost: "", path: "/repo-a/same", repo: "repo-a"}),
    richPuck("same", "Repo B", "working", {host: "", _runHost: "", path: "/repo-b/same", repo: "repo-b"}),
  ]};
  await page.evaluate(u => { mc.update(u); [...document.querySelectorAll("#main article.lrow[data-name='same']")][1].focus() }, SAME_HOST_REPOS);
  assert.equal(await page.evaluate(() => document.activeElement._key?.includes("/repo-b/same")), true);
  await page.evaluate(u => mc.update(u), {ts: nextTs(), scanned: nextTs(), pucks: [SAME_HOST_REPOS.pucks[0]]});
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "disappearing repo-b workspace transferred focus onto repo-a's same-named workspace");
  await page.click("#bar .seg button:has-text('Overview')");
  await page.evaluate(u => mc.update(u), {...TWIN_SNAP, ts: nextTs()});
  const twinBFq = await page.$$eval("article.acard[data-name='twin'] button.fullq", els => els[1].id);
  await page.focus("#" + twinBFq);
  await page.evaluate(u => mc.update(u), {...TWIN_B_WORK, ts: nextTs()});
  assert.equal(await page.evaluate(() => document.activeElement.closest("article.acard")?._cardKey?.includes("host-b")), true, "Overview card twin fallback jumped from host-b to host-a");
});

test("the bar, dock, parked rail and footer around the Desk and a workspace's page keep the focus as they are drawn again", async page => {
  const {richPuck, RICH, tickSnap, nextTs} = await richRig(page);
  await page.evaluate(s => window.mc.update(s), RICH);
  // #bar (bar-desk, bar-dq, bar-chat), #dock (dk-open, dk-rm), #park (pk-*, pk-more), and #foot (rescan-btn) sync & deferred keysAway guards
  await page.evaluate(u => mc.update(u), tickSnap(RICH));
  // #bar: deskSig & tailSig rebuilds keep focus, and keysAway board -> page -> board never leaks stale deferred focus
  await page.evaluate(() => mc.decisions({desk: {nextRound: "14:00", budgetLeft: 2, budgetTotal: 3}, round: {slot: "14:00"}, pings: [{id: "d1", key: "k1", tier: "banner", bannerWaiting: true, bannerShortReason: "Urgent", ws: "ask-me", text: "Need you"}], approvals: []}));
  await page.focus("#bar-desk");
  await page.evaluate(() => mc.decisions({desk: {nextRound: "14:00", budgetLeft: 1, budgetTotal: 3}, round: {slot: "14:00"}, pings: [{id: "d1", key: "k1", tier: "banner", bannerWaiting: true, bannerShortReason: "Still urgent", ws: "ask-me", text: "Need you"}], approvals: []}));
  assert.equal((await active(page)).id, "bar-desk", "deskSig rebuild dropped focus from #bar-desk");
  await page.focus("#bar-chat");
  await page.evaluate(() => mc.chat(false, 2));
  assert.equal((await active(page)).id, "bar-chat", "tailSig rebuild dropped focus from #bar-chat");
  await page.evaluate(() => { keysLeft(); mc.chat(false, 3); mc.openPage("working-1"); closePage(); dispatchEvent(new Event("focus")) });
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "board -> page -> board leaked deferred #bar focusLater");
  await page.evaluate(() => { mc.decisions({pings: [], approvals: []}); mc.chat(false, 0) });

  // #dock: dockSig rebuild keeps focus; Enter on Remove from chat moves to remaining dock item; keysAway board -> page -> board never leaks
  await page.evaluate(() => { ui.dock = [{key: "ask-me", item: puckOf("ask-me")}, {key: "merge-me", item: puckOf("merge-me")}]; dockSync() });
  const dkOpen = await page.$eval("#dock button.dopen", el => el.id);
  await page.focus("#" + dkOpen);
  await page.evaluate(u => mc.update(u), tickSnap({...RICH, pucks: RICH.pucks.map(p => p.name === "ask-me" ? {...p, mr: {...p.mr, iid: 400, ref: "#400"}} : p)}));
  assert.equal((await active(page)).id, dkOpen, "dockSig rebuild dropped focus from #dock item");
  const dkRm = await page.$eval("#dock button.dx", el => el.id);
  await page.focus("#" + dkRm);
  await page.keyboard.press("Enter");
  assert.equal(await page.evaluate(() => !!document.activeElement.closest("#dock") && document.activeElement !== document.body), true, "Enter on dock Remove dropped focus to body while another item remained");
  const dkRem = (await active(page)).id;
  await page.evaluate(u => { keysLeft(); mc.update(u); mc.openPage("working-1"); closePage(); dispatchEvent(new Event("focus")) }, tickSnap({...RICH, pucks: RICH.pucks.map(p => p.name === "merge-me" ? {...p, mr: {...p.mr, iid: 430, ref: "#430"}} : p)}));
  assert.notEqual((await active(page)).id, dkRem, "board -> page -> board leaked deferred #dock focusLater");
  // Removing the LAST dock item hands focus to a surviving chrome control (#bar-chat on board, #pb-basement on workspace page), never body
  const dkLastRm = await page.$eval("#dock button.dx", el => el.id);
  await page.focus("#" + dkLastRm);
  await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "bar-chat", "Enter on last dock Remove dropped focus to body");
  await page.evaluate(() => { ui.dock = [{key: "ask-me", item: puckOf("ask-me")}]; dockSync(); mc.openPage("working-1") });
  const dkPageRm = await page.$eval("#dock button.dx", el => el.id);
  await page.focus("#" + dkPageRm);
  await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "pb-basement", "Enter on last dock Remove on workspace page dropped focus to body");
  await page.evaluate(() => { closePage(); ui.dock = []; dockSync() });

  // #park: parkSig rebuild keeps focus; Enter on #pk-more hands focus to #parked-btn; keysAway board -> page -> board never leaks
  const MANY_PARKED = {...RICH, ts: nextTs(), scanned: nextTs(), pucks: [
    ...RICH.pucks,
    ...Array.from({length: 14}, (_, i) => richPuck(`parked-extra-${i}`, `Parked ${i}`, "quiet", {mr: null, hidden: true, goal: `P${i} (parked)`, agent: {state: "idle", type: "", last: "", idle_h: 10}})),
  ]};
  await page.evaluate(u => mc.update(u), MANY_PARKED);
  const pkBtn = await page.$eval("#park button.dslot.full", el => el.id);
  await page.focus("#" + pkBtn);
  await page.evaluate(u => mc.update(u), {...MANY_PARKED, ts: nextTs(), pucks: MANY_PARKED.pucks.map(p => p.name === "parked-1" ? {...p, action: "changed park action"} : p)});
  assert.equal((await active(page)).id, pkBtn, "parkSig rebuild dropped focus from #park item");
  await page.evaluate(u => { keysLeft(); mc.update(u); mc.openPage("working-1"); closePage(); dispatchEvent(new Event("focus")) }, {...MANY_PARKED, ts: nextTs(), pucks: MANY_PARKED.pucks.map(p => p.name === "parked-1" ? {...p, action: "changed park action 2"} : p)});
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "board -> page -> board leaked deferred #park focusLater");
  await page.focus("#pk-more");
  await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "parked-btn", "Enter on #pk-more didn't hand focus to #parked-btn");
  await page.evaluate(() => { ui.showParked = false; render() });
  // Hiding #park on a view switch (without toggling showParked) must NOT spuriously focus #parked-btn
  await page.focus("#pk-more");
  await page.evaluate(() => toView("loft"));
  assert.notEqual((await active(page)).id, "parked-btn", "switching to Loft from #pk-more spuriously focused #parked-btn");
  // On a workspace page, Enter on #pk-more hands focus to a control that exists on the page (#pb-basement), never body
  await page.evaluate(() => { toView("overview"); mc.openPage("working-1") });
  await page.focus("#pk-more");
  await page.keyboard.press("Enter");
  assert.equal((await active(page)).id, "pb-basement", "Enter on #pk-more on workspace page dropped focus to body");
  await page.evaluate(() => { ui.showParked = false; closePage(); toView("overview") });

  // Footer rescan disables itself on Enter -> hands focus to another footer control (never body)
  await page.evaluate(u => mc.update(u), tickSnap(RICH));
  await page.focus("#rescan-btn");
  await page.keyboard.press("Enter");
  assert.equal(await page.evaluate(() => !!document.activeElement.closest("#foot") && document.activeElement !== document.body), true, "Enter on Refresh now dropped focus to body");
  await page.evaluate(() => { ui.rescan = false; footer() });

  // keysAway screen-change guards: page -> page and board -> page -> board never leak deferred #main or #foot focusLater
  await page.evaluate(() => mc.openPage("working-1"));
  await page.focus("#wp-viewlog");
  await page.evaluate(u => { keysLeft(); mc.update(u); mc.openPage("ask-me"); dispatchEvent(new Event("focus")) }, tickSnap(RICH));
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "page -> page leaked deferred #main focusLater");
  await page.evaluate(() => { closePage(); toView("list") });
  await page.focus("#lm-done");
  await page.evaluate(u => { keysLeft(); mc.update(u); mc.openPage("working-1"); closePage(); dispatchEvent(new Event("focus")) }, tickSnap(RICH));
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "board -> page -> board leaked deferred #main focusLater");
  await page.focus("#parked-btn");
  assert.equal(await page.evaluate(u => { const was = document.getElementById("parked-btn"); keysLeft(); mc.update(u); const rebuilt = was !== document.getElementById("parked-btn"), armed = !!focusLater;
    mc.openPage("working-1"); closePage(); dispatchEvent(new Event("focus")); return rebuilt && armed }, {...tickSnap(RICH), ts: Date.now() / 1000, scanned: Date.now() / 1000}), true, "the refresh didn't rebuild the footer: nothing was deferred");
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "board -> page -> board leaked deferred #foot focusLater");
});

const leaveRig = async page => {
  await page.evaluate(() => { document.hasFocus = () => false });
  let ts = 10;
  const at = () => page.evaluate(() => document.activeElement === document.body ? "body" : document.activeElement.id || document.activeElement.className);
  const upd = pucks => page.evaluate(u => mc.update(u), {ts: ++ts, scanned: ts, pucks: pucks.map(p => ({...p, sig: p.sig + ts}))});
  const press = async (sel, key = "Enter") => { await page.focus(sel); await page.keyboard.press(key) };
  const gone = async (sel, pucks, want, why) => { await page.focus(sel); await upd(pucks); assert.equal(await page.$(sel), null, `${sel} is still there`); assert.equal(await at(), want, why) };
  const agent = (state, last, extra = {}) => ({state, type: "claude", last, since: 1700000000000, task: "", tool: "", input: "", ...extra});
  const fs = (name, extra = {}) => puck(name, name, "working", {full_send: true, full_send_since: 1700000000, ...extra});
  const [A, B, C] = SNAP.pucks;
  const fa = fs("fix", {project: "a/a", path: "/a/fix"}), fb = fs("fix", {project: "b/b", path: "/b/fix"}), other = fs("other");
  return {at, upd, press, gone, agent, fs, fa, fb, other, A, B, C};
};

test("a switch of the Desk's view, or the page on show opened again, keeps the keyboard's place in what comes up", async page => {
  const {at, upd, press, fs, A, B, C} = await leaveRig(page);
  // The view switches: the button goes with its view
  const seg = v => page.evaluate(v => document.activeElement.closest("#bar .seg") && document.activeElement.getAttribute("aria-pressed") === "true" && ui.view === v, v);
  await upd([A, B, C]); await page.evaluate(() => toView("fullsend"));
  await press("#fs-go-ov"); assert.equal(await seg("overview"), true, "Go to Overview dropped the focus");
  await upd([A, fs("login-fs")]); await page.fill("#q", "login");
  await press("#qn-other"); assert.equal(await page.evaluate(() => ui.view === "fullsend" && !!document.activeElement.closest("#main")), true, "N in Full send dropped the focus");
  await page.evaluate(() => toView("overview")); await press("#fsbox"); assert.equal(await page.evaluate(() => ui.view === "fullsend" && !!document.activeElement.closest("#main")), true, "the Full send box dropped the focus");
  await press("#qn-other"); assert.equal(await seg("overview"), true, "N on the board dropped the focus");
  await page.focus("#qn-other"); await upd([A, B]);
  assert.equal(await page.evaluate(() => !document.getElementById("qn-other") && !!document.activeElement.closest("#main")), true, "the search note's switch went on a refresh and dropped the focus");
  await page.fill("#q", ""); await upd([fs("login-fs")]);
  await press("#none-fs"); assert.equal(await page.evaluate(() => ui.view === "fullsend" && !!document.activeElement.closest("#main")), true, "Go to Full send dropped the focus");
  // a view switched from outside #main leaves the focus where it was; a j/k ring waiting for the keys isn't replaced
  await upd([A, B, C]); await page.evaluate(() => { toView("overview"); ringBack("billing"); keysLeft(); toView("list"); dispatchEvent(new Event("focus")) });
  assert.equal((await active(page)).name, "billing", "a view switch with the keys away lost the waiting ring");

  // ... and one that waited for the keys is dropped once another screen came between
  await page.evaluate(() => toView("loft")); await page.evaluate(() => { const b = document.querySelector("#main button"); b.focus(); keysLeft(); toView("overview"); mc.openPage("billing"); closePage(); dispatchEvent(new Event("focus")) });
  assert.equal(await page.evaluate(() => !!document.activeElement.closest("#bar .seg")), false, "a view switch's deferred focus outlived the screen");

  // The page on show, opened again (the inbox's Open): the same place, now and once the keys are back; another workspace's page never inherits it
  await page.evaluate(() => mc.openPage("billing")); await page.focus("#wp-goal");
  await page.evaluate(() => mc.openPage("billing")); assert.equal(await at(), "wp-goal", "reopening the page on show dropped the focus");
  await page.evaluate(() => { keysLeft(); mc.openPage("billing"); dispatchEvent(new Event("focus")) }); assert.equal(await at(), "wp-goal", "reopening the page with the keys away dropped the focus");
  await page.focus("#pb-basement"); await page.evaluate(() => mc.openPage("billing")); assert.equal(await at(), "pb-basement", "reopening the page dropped its bar's focus");
  await page.focus("#wp-goal");
  await page.evaluate(() => mc.openPage("search-box")); assert.equal(await at(), "body", "another page inherited the focus");
  // a page opened before its workspace is known learns its key on a later refresh: still the same page
  await page.evaluate(() => { closePage(); mc.openPage("late") }); await upd([A, B, C, puck("late", "Late", "working")]); await page.focus("#wp-goal");
  await page.evaluate(() => mc.openPage("late")); assert.equal(await at(), "wp-goal", "a page that just learned its key dropped the focus");
});

test("a control that leaves a workspace's page or a Full send log, on a refresh or as it is answered, hands the focus to a safe one there", async page => {
  const {at, upd, press, gone, agent, B} = await leaveRig(page);
  // Page controls a refresh removes
  const V = {verdict: "fail", round: 1, max_rounds: 3, defects: [], unproven: [], summary: "s", evidence: "https://example.com/ev"};
  const mr = {iid: 4, ref: "#4", title: "t", state: "opened", web_url: "https://example.com/4", pipeline: "failed", pipeline_url: "https://example.com/p", forge: "github", verify: V};
  const full = {...B, mr, agent: agent("working", "One.\n\nTwo."), cleanup_skip: {code: "dirty", reason: "Uncommitted edits", commits: ["a b"]}};
  const show = async p => { await upd([p]); await page.evaluate(() => mc.openPage("billing")) };
  await show(full); await gone("#wp-lastmsg", [{...full, agent: agent("working", "Short.")}], "wp-viewlog", "a one-paragraph message dropped the focus");
  await show(full); await gone("#wp-pipe", [{...full, mr: {...mr, pipeline_url: null}}], "wp-goal", "a vanished pipeline link dropped the focus");
  await show(full); await gone("#wp-evidence", [{...full, mr: {...mr, verify: {...V, evidence: "/tmp/ev.html"}}}], "wp-goal", "a vanished Evidence link dropped the focus");
  await show(full); await gone("#wp-cskip-diff", [{...full, cleanup_skip: null}], "wp-goal", "a vanished cleanup box dropped the focus");
  // a quiet-checks fold that scrolls out of the newest activity: the filter it sits under
  const facts = history => page.evaluate(([h, p]) => { ui.page.resp = {ok: true, puck: p, facts: {history: h}}; renderMain() }, [history, full]);
  await show(full); await facts([1, 2, 3].map(i => ({ts: 1700000000 - i, text: "Rescanned: unchanged"})));
  const quiet = await page.$("ol.act button.quiet"); assert.ok(quiet, "no quiet-checks fold"); await quiet.focus(); await facts([]);
  assert.equal(await at(), "wa-all", "a vanished quiet-checks fold dropped the focus");

  // Answers: resolved elsewhere, or End chat
  const waits = {...B, state: "needs", agent: agent("waiting", "Which?")};
  const ask = q => page.evaluate(q => mc.asked({name: "billing", kind: "menu", question: q, options: [{key: "1", label: "Yes"}, {key: "2", label: "No"}]}), q);
  await show(waits); await ask("Ship?"); await page.focus(".aopts button"); await upd([{...B, agent: agent("working", "")}]);
  assert.equal(await at(), "wp-goal", "an answer option that went as the agent resumed dropped the focus");
  await show(waits); await page.evaluate(() => { delete ui.ask.billing; render() }); await ask("Ship?");
  await page.evaluate(() => { const st = ui.ask.billing; st.chat = {thread: [{who: "you", text: "Why?"}, {who: "agent", text: "Because."}]}; render() });
  await press("#aendchat"); assert.equal(await page.evaluate(() => !document.getElementById("aendchat") && document.activeElement.id), "aq", "End chat dropped the focus");
  // every layout of a question takes the focus: a trust prompt, and the next of several
  await show(waits); await page.evaluate(() => { delete ui.ask.billing; render() }); await ask("Ship?"); await page.focus(".aopts button");
  await page.evaluate(() => mc.asked({name: "billing", kind: "trust", question: "Trust this folder?"})); assert.equal(await at(), "aq", "a trust prompt replaced the question and dropped the focus");
  await page.evaluate(() => { delete ui.ask.billing; render() });
  await page.evaluate(() => mc.asked({name: "billing", kind: "menu", question: "One?", options: [], questions: ["One?", "Two?"].map(question => ({question, options: [{key: "1", label: "Yes"}, {key: "2", label: "No"}]}))}));
  await press("#aopt-0-0"); assert.equal(await at(), "aq", "the next of several questions dropped the focus");
  await press("#aopt-1-0"); await press("#arev-0"); assert.equal(await at(), "aq", "Change on the review dropped the focus");
  // a goal being saved turns its own controls off: the keys never land on the button that throws the draft away
  await show(B); await press("#wp-goal"); await page.fill("#wp-goaltext", "my new goal"); await page.keyboard.press("Control+Enter");
  assert.equal(await at(), await page.$eval(".wtabs [aria-selected='true']", el => el.id)); await page.keyboard.press("Enter");
  assert.equal(await page.evaluate(() => ui.page.goal?.draft), "my new goal", "a second Enter while a goal saves lost it"); await page.evaluate(() => { goalEdits.clear(); closePage() });
  // a ping's buttons turn off as it is sent, on a page and in Full send: never the body, and never another button that a second Enter would press
  const ping = (id, ws) => page.evaluate(([id, ws]) => mc.bell(1, false, [{id, ws: [ws], text: "Deploy?", options: ["Yes", "No"], ts: Date.now() / 1000}]), [id, ws]);
  for (const [where, open, want] of [["a page", () => mc.openPage("billing"), "ap-q-"], ["Full send", () => { closePage(); toView("fullsend"); fsSelect("billing") }, "fs-close"]]) {
    await upd([{...B, full_send: where === "Full send", full_send_since: 1700000000}]); await page.evaluate(open); await ping("ping-" + where, "billing");
    const n = (await posts(page, "answerPing")).length; await page.focus("#main .pchips button"); await page.keyboard.press("Enter");
    assert.equal((await posts(page, "answerPing")).length, n + 1, `the ping on ${where} wasn't answered`);
    assert.ok((await at()).startsWith(want), `answering a ping on ${where} dropped the focus`);
    await page.keyboard.press("Enter"); assert.equal((await posts(page, "fullsend")).filter(m => m.op === "off").length, 0, `a second Enter on ${where} sent the workspace back to the board`);
    await page.evaluate(() => { ui.pingAns = {}; ui.ansd = {} }); await upd([{...B, full_send: where === "Full send", full_send_since: 1700000000}]);
    await page.evaluate(open); await ping("again-" + where, "billing"); await page.focus("#main .pchips button"); await page.evaluate(() => mc.bell(0, false, []));  // answered elsewhere
    assert.equal(await at(), where === "Full send" ? "fs-close" : "wp-goal", `a ping leaving ${where} dropped the focus`);
  }
});

test("the Desk's Full send view: a workspace of the same name in another repo comes and goes without taking a row's focus", async page => {
  const {at, upd, agent, fa, fb, other} = await leaveRig(page);
  // Full send's fleet: a same-named workspace of another repo comes and goes; the row's own button keeps the focus, and a vanished one never hands it to the other repo
  await page.evaluate(() => { ui.fsSel = null }); await upd([fa, other]); await page.evaluate(() => { toView("fullsend") });
  const fid = await page.$$eval("button.fsfn", els => els.find(e => e.textContent.includes("fix")).id);
  await page.focus("#" + fid); await upd([fa, fb, other]); assert.equal(await at(), fid, "a twin joining Full send dropped the focus");
  await upd([fa, other]); assert.equal(await at(), fid, "a twin leaving Full send dropped the focus");
  const misrouted = {...fa, activity: [{ts: Date.now() / 1000 - 60, kind: "dispatch", summary: "Started codex", agent: "codex", handoff_from: "agy", routed: "claude"}]};  // sent another agent than the one routed: off
  await upd([misrouted, other]); const lanes = await page.$eval("[id^='fsoff-go-']", el => el.id); await page.focus("#" + lanes);
  await upd([misrouted, fb, other]); assert.equal(await at(), lanes, "a twin joining Full send dropped the focus from Open its lanes");
  await upd([fa, other]); await page.focus("#" + fid);
  await upd([fb, other]); assert.equal(await at(), "fs-conf-info", "a swapped repo took or dropped the focus");
});

test("the Decision Queue closes on the bell it was opened from, and never on another workspace's page or answer box", async page => {
  const {at, upd, press, agent, fa, other, A, B, C} = await leaveRig(page);
  // The queue closes on the bell it was opened from, drawn again meanwhile
  await upd([A, B, C]); await page.evaluate(() => toView("overview"));
  await press("#bar-dq"); assert.equal(await page.evaluate(() => ui.dq.open), true);
  await page.keyboard.press("Escape"); assert.deepEqual([await page.evaluate(() => ui.dq.open), await at()], [false, "bar-dq"], "closing the queue dropped the bell's focus");
  // ... never on another workspace's answer box: an answer typed for one agent would go to the other. The sheet's own field gets it back
  const both = [A, {...B, state: "needs", agent: agent("waiting", "Which?")}], replies = names => page.evaluate(ns => { for (const name of ns) mc.asked({name, question: "Go?", options: []}) }, names);
  await upd(both); await page.evaluate(() => { ui.ask = {}; openAnswer("auth-login") }); await replies(["auth-login"]); await page.focus(".sheet #areply"); await page.evaluate(() => dqOpen());
  await upd([{...A, why: "moved"}, both[1]]); await page.evaluate(() => dqClose()); assert.equal(await at(), "areply", "closing the queue dropped the sheet's focus");
  await page.evaluate(() => dqOpen()); await page.evaluate(() => mc.openPage("billing")); await replies(["billing"]); await page.evaluate(() => { ui.answering = null; render(); dqClose() });
  assert.deepEqual([await page.evaluate(() => [ui.page?.name, !!document.querySelector("#main #areply")].join()), await at()], ["billing,true", "wp-tab-overview"], "one workspace's reply field handed the focus to another's");
  await page.evaluate(() => { ui.ask = {}; closePage() });
  await upd([fa, other]); await page.evaluate(() => { toView("fullsend"); fsSelect("fix") }); await page.focus("#bar-dq"); await page.evaluate(() => dqOpen());
  await upd([other]); await page.evaluate(() => dqClose()); assert.equal(await at(), "bar-dq", "the open log's workspace left under the queue and the bell lost the focus");
  await upd([A, B, C]); await page.evaluate(() => toView("overview"));
  await page.evaluate(() => mc.openPage("billing")); await page.focus("#wp-goal"); await page.evaluate(() => dqOpen()); await page.evaluate(() => mc.openPage("search-box"));
  await page.evaluate(() => dqClose()); assert.notEqual(await at(), "wp-goal", "closing the queue put billing's focus on another workspace's page");
  await page.evaluate(() => { mc.openPage("billing"); document.getElementById("wp-goal").focus(); dqOpen() }); await upd([{...A, state: "working"}, {...B, state: "raised"}, C]);
  await page.evaluate(() => dqClose()); assert.equal(await at(), "wp-goal", "closing the queue over a refreshed page dropped the focus");
  await page.evaluate(() => closePage());
});

test("a Desk card, row, rail or sheet option that goes away never hands the focus to another workspace's or question's", async page => {
  const {at, upd, press, agent, A, B} = await leaveRig(page);
  // An Overview card whose agent stopped: its hex, or its chip on the shelf
  for (const [state, cls] of [["raised", "cell"], ["quiet", "chip"]]) {
    await upd([{...A, agent: agent("waiting", "Q?")}, B]); await page.focus("article.acard[data-name='auth-login'] .open");
    await upd([{...A, state, agent: agent("idle", "")}, B]);
    assert.deepEqual(await page.evaluate(() => [!!document.querySelector("article.acard[data-name='auth-login']"), document.activeElement.classList[0], document.activeElement.outerHTML.includes("auth-login")]), [false, cls, true], `a card that left for a ${cls} dropped the focus`);
  }
  // An untagged (this host's) workspace never hands its ring to the Mac's copy at the same path
  await page.evaluate(() => toView("list")); await upd([B]); await page.evaluate(() => ringBack("billing")); assert.equal((await active(page)).name, "billing");
  await upd([{...B, _runHost: "local", host: "local"}]); assert.equal(await at(), "body", "the ring moved to the other host's copy");
  // The sheet: a colliding question's option never gets the focus of the one it replaced
  await upd([B]); const sheetPing = (id, text) => page.evaluate(([id, text]) => mc.bell(1, false, [{id, ws: ["billing"], text, options: ["Yes", "No"], ts: Date.now() / 1000}]), [id, text]);
  await sheetPing("ping-6067", "Deploy build 6067?"); await page.evaluate(() => openAnswer("billing"));
  const opt = await page.$eval(".sheet [id^='ap-opt-']", el => el.id); await page.focus(".sheet [id^='ap-opt-']");
  await sheetPing("ping-28407", "Deploy build 28407?");
  assert.equal(await page.$eval(".sheet [id^='ap-opt-']", el => el.id), opt, "expected the pair to collide");
  assert.equal(await at(), "ahead", "the sheet's replaced question kept the focus on an option");
  await page.evaluate(() => { closeAnswer(); mc.bell(0, false, []) });

  // Loft: the last dock item removed takes the rail with it
  await upd([A, B]); await page.evaluate(() => { toView("loft"); ui.dock = [{key: "billing", item: puckOf("billing")}]; dockSync() });
  await press("#dock button.dx"); assert.notEqual(await at(), "body", "removing Loft's last dock item dropped the focus");
  // The parked rail emptied by a refresh, not by its own button: the focus never lands on the page's bar
  await page.evaluate(() => { toView("overview"); mc.openPage("billing") });
  const parked = Array.from({length: 14}, (_, i) => puck("pk" + i, "P (parked)", "quiet", {hidden: true}));
  await upd([A, B, ...parked]); await page.focus("#pk-more"); await upd([A, B]); assert.notEqual(await at(), "pb-basement", "an emptied parked rail moved the focus to the page's bar");
});

const queueRig = async page => {
  await page.evaluate(() => { document.hasFocus = () => false });
  let ts = 10; const [A, B, C] = SNAP.pucks;
  const at = () => page.evaluate(() => document.activeElement === document.body ? "body" : document.activeElement.id);
  const upd = pucks => page.evaluate(u => mc.update(u), {ts: ++ts, scanned: ts, pucks: pucks.map(p => ({...p, sig: p.sig + ts}))});
  const queue = async () => { await page.evaluate(() => { ui.dq.t = 0 }); await page.keyboard.press("Meta+Shift+U"); assert.equal(await page.evaluate(() => ui.dq.open), true, "the queue didn't open") };
  const esc = async () => { await page.keyboard.press("Escape"); assert.equal(await page.evaluate(() => ui.dq.open), false, "Escape didn't close the queue"); return at() };
  const asks = (q, extra = {}) => ({state: "waiting", type: "claude", last: q, since: 1700000000000, task: "", tool: "", input: "", ...extra});
  const fix = (r, extra = {}) => puck("fix", "Fix", "needs", {project: `${r}/${r}`, repo: `${r}/${r}`, path: `/${r}/fix`, agent: asks("Q " + r), ...extra});
  const driven = r => fix(r, {full_send: true, full_send_since: 1700000000}), other = puck("other", "Other", "working", {full_send: true, full_send_since: 1700000000});
  const reply = (name, question) => page.evaluate(([name, question]) => mc.asked({name, question, options: []}), [name, question]);
  const batch = first => page.evaluate(first => mc.asked({name: "billing", kind: "menu", question: first, options: [], questions: [first, "Two?"].map(question => ({question, options: [{key: "1", label: "Yes"}, {key: "2", label: "No"}]}))}), first);
  const count = async cmd => (await posts(page, cmd)).length;
  const waits = (q, extra) => ({...B, state: "needs", agent: asks(q, extra)});
  const held = (name, goal) => puck(name, goal, "working", {full_send: true, full_send_since: 1700000000});
  return {at, upd, queue, esc, asks, fix, driven, other, reply, batch, count, waits, held, A, B, C};
};

test("the queue, closed after a refresh of the Desk's Full send view or an answer sheet, gives the focus back only to the same workspace's control", async page => {
  const {upd, queue, esc, asks, fix, driven, other, reply, count, C} = await queueRig(page);
  // Full send: another repo's workspace of the same name takes the row, or the open log
  await upd([driven("a"), other]); await page.evaluate(() => toView("fullsend"));
  await page.focus("#fsret-fix"); await queue(); await upd([other]); await upd([driven("b"), other]);
  assert.equal(await esc(), "fs-conf-info", "another repo's row took the focus"); await page.keyboard.press("Enter"); assert.equal(await count("fullsend"), 0, "Enter sent another repo's workspace back to the board");
  await page.evaluate(() => { ui.fsConfPop = false; render() });
  await upd([driven("a"), other]); await page.evaluate(() => fsSelect("fix")); await page.focus("#fs-pret"); await queue(); await upd([driven("b"), other]);
  assert.equal(await esc(), "fs-close", "another repo's log took the focus"); await page.evaluate(() => { ui.fsSel = null; render() });
  // ... but one that only joins leaves the open log its focus
  await upd([driven("a"), other]); await page.evaluate(() => fsSelect("fix")); await page.focus("#fs-pret"); await queue(); await upd([driven("a"), driven("b"), other]);
  assert.equal(await esc(), "fs-pret", "a twin joining Full send dropped the open log's focus");
  await page.evaluate(() => { ui.fsSel = null; toView("overview") });

  // The answer sheet, by name: a typed answer never goes to the other repo's agent
  await upd([fix("a"), fix("b"), C]); await page.evaluate(() => { ui.ask = {}; openAnswer("fix") }); await reply("fix", "Q a"); await page.focus(".sheet #areply"); await page.keyboard.type("yes");
  await queue(); await upd([fix("b"), C]); await reply("fix", "Q b");
  assert.equal(await esc(), "ahead", "another repo's reply field took the focus"); await page.keyboard.press("Enter"); assert.equal(await count("answer"), 0, "an answer typed for one agent went to another");
  await page.evaluate(() => { closeAnswer(); ui.ask = {} });

  // ... even when both ask the same, so the sheet isn't drawn again
  const same = r => fix(r, {agent: asks("Ship?")});
  await upd([same("a"), C]); await page.evaluate(() => openAnswer("fix")); await reply("fix", "Ship?"); await page.focus(".sheet #areply"); await page.keyboard.type("yes"); await queue(); await upd([same("b"), C]);
  assert.equal(await esc(), "ahead", "another repo's identical question took the focus"); await page.evaluate(() => { closeAnswer(); ui.ask = {} });
});

test("a workspace's page, refreshed with the queue open over it or not, gives the focus back only to the same question's control", async page => {
  const {at, upd, queue, esc, asks, reply, batch, count, waits, A, B, C} = await queueRig(page);
  // A page: its agent asks something else now, or is another agent
  await upd([A, waits("Ship?"), C]); await page.evaluate(() => mc.openPage("billing")); await reply("billing", "Ship?"); await page.focus("#areply"); await page.keyboard.type("yes");
  await queue(); await upd([A, waits("Ship?"), {...C, why: "moved"}]); assert.equal(await esc(), "areply", "the same question's reply field lost the focus");
  await queue(); await upd([A, waits("Delete all?", {type: "codex", since: 1700000900000}), C]); await reply("billing", "Delete all?");
  assert.equal(await esc(), "wp-tab-overview", "a new question's reply field took the focus"); await page.keyboard.press("Enter"); assert.equal(await count("answer"), 0, "an answer typed for one question went to the next");
  await upd([A, waits("One?"), C]); await page.evaluate(() => { ui.ask = {}; render() }); await batch("One?"); await page.focus("#aopt-0-0");
  await queue(); await upd([A, waits("Drop the table?"), C]); await batch("Drop the table?"); assert.equal(await esc(), "wp-tab-overview", "a new question's option took the focus");
  // ... the same agent, asking something else in words
  await upd([A, waits("Ship?"), C]); await page.evaluate(() => { ui.ask = {}; render() }); await reply("billing", "Ship?"); await page.focus("#areply"); await queue(); await upd([A, waits("Delete all?"), C]); await reply("billing", "Delete all?");
  assert.equal(await esc(), "wp-tab-overview", "the same agent's next question took the focus");
  // ... and another agent asking the very same thing
  await upd([A, waits("Ship?"), C]); await page.evaluate(() => { ui.ask = {}; render() }); await reply("billing", "Ship?"); await page.focus("#areply"); await queue(); await upd([A, waits("Ship?", {type: "codex"}), C]);
  assert.equal(await esc(), "wp-tab-overview", "another agent's reply field took the focus");
  await upd([A, waits("Drop the table?"), C]); await page.evaluate(() => { ui.ask = {}; render() }); await batch("Drop the table?");
  // ... and the same without the queue: an option is its question's, not its place, and what it does is part of it
  await page.focus("#aopt-0-0"); await batch("Drop them all?"); assert.equal(await at(), "aq", "a refresh kept the focus on a new question's option");
  const detail = d => page.evaluate(d => { ui.ask.billing.resp = {...ui.ask.billing.resp, questions: ui.ask.billing.resp.questions.map(q => ({...q, options: q.options.map(o => ({...o, description: d}))}))}; render() }, d);
  await detail("on staging"); await page.focus("#aopt-0-0"); await detail("on production"); assert.equal(await at(), "aq", "an option that does something else now kept the focus");
  // ... the field for something else, too: another question's never takes the typing, and sending from it leaves the focus on the question
  await page.focus("#aother"); await queue(); await batch("Keep them all?"); assert.equal(await esc(), "wp-tab-overview", "a new question's own words field took the focus");
  await page.evaluate(() => { const b = bState(ui.ask.billing); b.step = 1; render() }); await page.fill("#aother", "maybe"); await page.keyboard.press("Enter"); assert.equal(await at(), "aq", "going on from the last question's own words dropped the focus");
  // A sent reply leaves the focus on the question
  await upd([A, waits("Ship?"), C]); await page.evaluate(() => { ui.ask = {}; render() }); await reply("billing", "Ship?"); await page.focus("#areply"); await page.keyboard.type("yes"); await page.keyboard.press("Enter");
  assert.deepEqual([await count("answer"), await at()], [1, "aq"], "a sent reply dropped the focus from its question");
  // A page's own control or its bar's, and the page under the queue is another's: a round keeps the same guard
  for (const [id, open] of [["wp-goal", queue], ["pb-basement", queue], ["wp-goal", () => page.evaluate(() => mc.round({slot: "s" + Math.random()}))]]) {
    await page.evaluate(() => { ui.ask = {}; mc.openPage("billing") }); await upd([A, B, C]); await page.focus("#" + id); await open(); await page.evaluate(() => mc.openPage("search-box"));
    assert.equal(await esc(), "wp-tab-overview", `#${id} handed the focus to another workspace's`);
  }

  // ... and a round closed on the same page gives it back, drawn again
  await page.evaluate(() => mc.openPage("billing")); await page.focus("#wp-goal"); await page.evaluate(() => mc.round({slot: "same"})); await upd([A, {...B, state: "raised"}, C]);
  assert.equal(await esc(), "wp-goal", "a round closed over a refreshed page dropped the focus");
  // With the keys in the composer, closing the queue never takes them: the control gets them back with the keys
  await queue(); await upd([A, {...B, state: "needs", agent: asks("Ship?")}, C]); await page.evaluate(() => { document.activeElement.blur(); keysLeft(); ui.dq.t = 0; mc.queue(false) });
  assert.deepEqual([await page.evaluate(() => ui.dq.open), await at()], [false, "body"], "closing the queue took the keys from the composer");
  await page.evaluate(() => dispatchEvent(new Event("focus"))); assert.equal(await at(), "wp-goal", "the keys came back to nothing");
  // greenlight's own question on the page: another ping's reply field is another question's
  const ping = (id, text) => page.evaluate(([id, text]) => mc.bell(1, false, [{id, ws: ["billing"], text, options: [], ts: 1700000000}]), [id, text]);
  await upd([A, B, C]); await ping("p1", "Deploy?"); await page.focus("#preply"); await queue(); await ping("p2", "Delete prod?");
  assert.equal(await esc(), "wp-tab-overview", "a new ping's reply field took the focus"); await page.evaluate(() => mc.bell(0, false, []));
  // ... while the same ping keeps it as its workspace's agent works on, and a question keeps its reply field as its full text arrives
  await ping("p1", "Deploy?"); await page.focus("#preply"); await page.keyboard.type("ye"); await queue(); await upd([A, {...B, agent: {...B.agent, last: "Ran the tests", since: 1700000500000}}, C]);
  assert.equal(await esc(), "preply", "the agent's progress took the focus from greenlight's question"); await page.evaluate(() => { mc.bell(0, false, []); ui.pingAns = {} });
  await upd([A, waits("Ship?"), C]); await page.evaluate(() => { ui.ask = {}; render() }); await page.focus("#areply"); await queue(); await reply("billing", "Ship? All of it."); assert.equal(await esc(), "areply", "a question's reply field lost the focus as it finished loading");
  // Send reply, pressed: its question, as Enter in the field
  await page.evaluate(() => { ui.ask = {}; render() }); await reply("billing", "Ship?"); await page.fill("#areply", "yes"); await page.focus("#asend"); await page.keyboard.press("Enter"); assert.equal(await at(), "aq", "Send reply dropped the focus from its question");
  await page.evaluate(() => { ui.ask = {} });
});

test("the queue, closed after a refresh of the Desk's goals (Loft) or a deleted workspace's page, gives the focus back only to the same goal's and question's control", async page => {
  const {upd, queue, esc, asks, fix, reply, count, held, A, B, C} = await queueRig(page);
  // Loft: another goal's Take back from Chief
  await page.evaluate(() => { closePage(); toView("loft") }); await upd([held("one", "Goal one"), held("two", "Goal two")]); await page.evaluate(() => openGoal(fsTwin(puckOf("one")))); await page.focus("#lft-pause");
  await queue(); await page.evaluate(() => { openGoal(fsTwin(puckOf("two"))); dqFocus() }); assert.ok(await page.$("#lft-pause"), "no second goal"); assert.equal(await esc(), "lft-back", "another goal's Take back took the focus");
  await page.evaluate(() => openGoal(null));

  // A deleted workspace's page, an emptied Loft and the agents' own window: whatever is on show
  await upd([A, B, C]); await page.evaluate(() => mc.openPage("billing")); await page.focus("#wp-goal"); await queue(); await upd([A, C]); assert.equal(await esc(), "pb-back", "a deleted workspace's page dropped the focus");
  await page.evaluate(() => { closePage(); toView("loft") }); await upd([held("one", "Goal one")]); await page.evaluate(() => openGoal(fsTwin(puckOf("one")))); await page.focus("#lft-pause"); await queue(); await upd([]);
  assert.equal(await esc(), "lft-new", "an emptied Loft dropped the focus");
  // ... and a Loft card's choice is its question's: another question on the card, or another repo's workspace, never takes it
  const yes = "[id^='td-'][id$='-0']", card = async (r, q) => { await page.evaluate(() => { ui.ask = {} }); await upd([fix(r, {full_send: true, full_send_since: 1700000000, agent: asks(q)})]); await page.evaluate(q => mc.asked({name: "fix", kind: "menu", question: q, options: [{key: "1", label: "Yes"}, {key: "2", label: "No"}]}), q) };
  for (const [r, q] of [["a", "Drop the prod DB?"], ["b", "Ship it?"]]) {
    await page.evaluate(() => { ui.goal = null; ui.ask = {} }); await card("a", "Ship it?"); assert.ok(await page.$(yes), "no Loft choice to press"); await page.focus(yes);
    await queue(); await upd([fix("a", {full_send: true, full_send_since: 1700000000, agent: asks("Ship it?")})]); assert.match(await esc(), /^td-.*-0$/, "the same Loft choice lost the focus");
    await queue(); await page.evaluate(() => { ui.ask = {} }); await card(r, q); assert.doesNotMatch(await esc(), /-0$|^body$/, `${r}'s "${q}" took the focus from another Loft question`);
  }
  await page.evaluate(() => { ui.ask = {} });
  // ... nor does another agent, or a later decision's Change…
  const card2 = (q, extra) => upd([fix("a", {full_send: true, full_send_since: 1700000000, agent: asks(q, extra)})]);
  await card("a", "Ship it?"); await page.focus(yes); await queue(); await card2("Ship it?", {type: "codex", session_id: "s2"}); assert.doesNotMatch(await esc(), /-0$|^body$/, "another agent's same question took the focus");
  await card("a", "Ship it?"); await page.focus(yes); await queue(); await card2("Ship it?", {session_id: "s3"}); assert.doesNotMatch(await esc(), /-0$|^body$/, "another session's same question took the focus");
  // ... nor the agent's next menu while it goes on waiting; a menu's choice that only moved is another choice
  const menu = (h, text, ...labels) => page.evaluate(([h, text, labels]) => { const p = puckOf("fix"); p.agent.menu_h = h; if (text) p.agent.asking = {kind: "menu", text}; ui.ask.fix = {...ui.ask.fix, key: askKey(p), loading: false, resp: {kind: "menu", question: text, options: labels.map((label, i) => ({key: String(i + 1), label}))}}; render() }, [h, text, labels]);
  const sent = await count("answer"); await card("a", "Ship it?"); await page.focus(yes); await queue(); await menu("m2", "Drop the prod DB?", "Yes", "No"); assert.ok(await page.$(yes)); assert.equal(await esc(), "lft-new", "the agent's next menu took the focus"); await page.keyboard.press("Enter"); assert.equal(await count("answer"), sent, "Enter answered a menu nobody chose from");
  await page.evaluate(() => { ui.ask = {} }); await card("a", "Ship it?"); await page.focus(yes); await queue(); await page.evaluate(() => { ui.ask.fix.resp.options.reverse(); render() }); assert.equal(await esc(), "lft-new", "another choice in its place took the focus");
  await page.evaluate(() => { ui.ask = {} });
  // ... while greenlight's own question, and a card ready for you, keep theirs whatever the agent or the scan does
  const pinged = sid => ({...held("one", "Goal one"), agent: {...B.agent, session_id: sid}});
  await upd([pinged("s1")]); await page.evaluate(() => mc.decisions({pings: [{id: "q1", text: "Which store?", options: ["Redis", "SQLite"], ws: ["one"], ts: 1}]})); await page.focus("#td-q_3a_q1-0"); await queue(); await upd([pinged("s2")]);
  assert.equal(await esc(), "td-q_3a_q1-0", "a restarted agent took the focus from greenlight's question"); await page.evaluate(() => mc.decisions({pings: []}));
  await upd([puck("one", "Goal one", "raised", {why: "Ready"})]); await page.evaluate(() => openGoal(fsTwin(puckOf("one")))); const land = await page.$eval("[id^='td-m_3a_']", el => el.id); await page.focus("#" + land); await queue(); await upd([puck("one", "Goal one", "raised", {why: "Ready"})]); assert.equal(await esc(), land, "a card ready for you lost the focus to a scan"); await page.evaluate(() => openGoal(null));
  // ... and a goal handed to Chief under the queue: its button went, its name is still there
  const own = extra => puck("one", "Goal one", "working", {owner: "agent", ...extra}); await upd([own()]); const th = await page.$eval("[id^='th-']", el => el.id); await page.focus("#" + th); await queue(); await upd([own({full_send: true, full_send_since: 1700000000})]);
  assert.equal(await esc(), th.replace("th-", "tg-"), "a goal handed over dropped the focus from its row");
  // ... and a card that leaves never hands it to the next one, nor a goal's workspace to another repo's of the name
  const w3 = n => puck(n, "Goal " + n, "needs", {agent: asks("Q " + n), full_send: true, full_send_since: 1700000000});
  await upd([w3("one"), w3("two")]); await page.focus("#td-w_3a_one-open"); await queue(); await upd([w3("two")]); assert.equal(await esc(), "lft-new", "a card that left handed the focus to another workspace's");
  const part = r => fix(r, {state: "working", agent: B.agent, campaign: {id: "c1", title: "Camp"}, full_send: true, full_send_since: 1700000000}), third = puck("third", "Third", "working", {campaign: {id: "c1", title: "Camp"}, full_send: true, full_send_since: 1700000000});
  await upd([part("a"), part("b"), third]); await page.evaluate(() => openGoal(fsTwin(puckOf("third")))); await page.focus("#tp-fix"); await queue(); await upd([part("b"), third]); assert.ok(await page.$("#tp-fix")); assert.equal(await esc(), "lft-back", "a goal's workspace handed the focus to another repo's");
  await page.evaluate(() => openGoal(null));
  const chose = (name, summary, ago) => ({...held(name, "Goal " + name), activity: [{ts: Math.floor(Date.now() / 1000) - ago, kind: "decided", step: "ci_green", summary, ok: true}]});
  const one = chose("one", "Chief picked blue", 600), two = chose("two", "Chief dropped the table", 60);
  await upd([one, held("two", "Goal two")]); await page.focus("#lft-ch-0"); await queue(); await upd([{...one, why: "moved"}, held("two", "Goal two")]); assert.equal(await esc(), "lft-ch-0", "the same decision's Change… lost the focus");
  await queue(); await upd([one, two]); assert.notEqual(await esc(), "lft-ch-0", "a later decision's Change… took the focus"); await page.keyboard.press("Enter"); assert.equal(await count("askChief"), 0);
  // ... and a card whose question the queue fetched in full is still the same card
  const w2 = n => puck(n, "Goal " + n, "needs", {agent: asks("Q " + n), full_send: true, full_send_since: 1700000000});
  await page.evaluate(() => { ui.ask = {} }); await upd([w2("one"), w2("two")]); await page.focus("#td-w_3a_two-open"); await queue(); await reply("two", "Q two, and why it matters"); await upd([w2("one"), w2("two")]);
  assert.equal(await esc(), "td-w_3a_two-open", "a question fetched under the queue lost its card the focus");
  await page.evaluate(() => { ui.ask = {} });
});

test("the queue, closed after a refresh of the Desk's Overview, List or Full send, gives the focus back only to the same workspace's control", async page => {
  const {upd, queue, esc, asks, fix, driven, other, held, A, B, C} = await queueRig(page);
  // The agents' own window has nothing that is no workspace's: another agent's Answer never takes the focus
  const cards = [A, {...B, state: "needs", agent: asks("Ship?")}];
  await page.evaluate(() => { ui.goal = null; toView("overview") }); await upd(cards); await page.evaluate(() => mc.mode({only: "agents"})); await page.focus("article.acard[data-name='billing'] .open"); await queue(); await upd([A]);
  assert.equal(await esc(), "body", "another workspace's Answer took the focus"); await page.evaluate(() => mc.mode({}));

  // The board: the ring goes back to its own workspace, never to another repo's of the name; one gone leaves the focus on the view's button
  await page.evaluate(() => { closePage(); toView("list") }); await upd([fix("a"), C]); await page.focus(".lrow[data-name='fix']"); await queue(); await upd([fix("b"), C]);
  await esc(); assert.equal(await page.evaluate(() => document.activeElement.matches("#bar .seg [aria-pressed='true']")), true, "the ring moved to another repo's workspace");
  // ... nor when the ring was waiting for the keys to come back
  await upd([fix("a"), C]); await page.focus(".lrow[data-name='fix']"); await page.evaluate(() => { document.activeElement.blur(); ringLater = "fix"; ringKeyLater = document.querySelector(".lrow[data-name='fix']")._key; mc.queue(true) }); await upd([fix("b"), C]);
  await esc(); assert.notEqual((await active(page)).name, "fix", "a waiting ring moved to another repo's workspace");
  // A List row's own button stays its workspace's as another repo's of the name leaves
  await page.evaluate(() => toView("list")); await upd([fix("a", {state: "working", agent: A.agent && {...B.agent}}), fix("b")]); const lb = await page.$$eval(".lrow button.lbtn", els => els.at(-1).id); await page.focus("#" + lb); await queue(); await upd([fix("b")]);
  assert.equal(await esc(), lb, "a twin leaving took the focus from a row's own button");
  // Full send's own controls are no log's
  await upd([driven("a"), other]); await page.evaluate(() => { toView("fullsend"); fsSelect("fix") }); await page.focus("#fs-conf-dial"); await queue(); await upd([other]); assert.equal(await esc(), "fs-conf-dial", "the open log leaving took the focus from the dial");
  await page.evaluate(() => { ui.fsSel = null });
  // The fleet's Answer… and "more waiting" are the workspace's they name
  const wt = n => puck(n, n, "needs", {full_send: true, full_send_since: 1700000000, agent: asks("Q " + n)});
  for (const [id, before, after] of [["fsf-answer", ["one", "two"], ["two"]], ["fsf-more", ["one", "two", "three"], ["one", "three"]]]) {
    await upd(before.map(wt)); await page.focus("#" + id); await queue(); await upd(after.map(wt)); assert.ok(await page.$("#" + id), `no #${id} for the next workspace`); assert.equal(await esc(), "fs-conf-info", `#${id} handed the focus to another workspace's`);
  }
  // A button hidden, then one turned off, under the queue
  await upd([held("one", "Goal one"), B]); await page.evaluate(() => toView("overview")); await page.focus("#fsbox"); await queue(); await upd([B]); assert.notEqual(await esc(), "body", "a hidden Full send box dropped the focus");
  await page.focus("#bar .seg [aria-pressed='true']"); await queue(); await upd([]); assert.notEqual(await esc(), "body", "a button turned off dropped the focus");
});

test("the queue, closed over a sheet, leaves the focus in that sheet", async page => {
  const {at, upd, queue, esc, A, B, C} = await queueRig(page);
  // The search field is never drawn again: a sheet over it keeps the keys
  await upd([A, B, C]); await page.focus("#q"); await queue(); await page.evaluate(() => { openAnswer("auth-login"); dqFocus() }); assert.equal(await esc(), "ahead", "the search field took the focus from the open sheet"); await page.evaluate(() => closeAnswer());
  // ... and one opened under it that isn't an answer sheet gets the keys itself
  await page.focus("#bar-dq"); await queue(); await page.evaluate(() => { statsOpen(true); dqFocus() }); await esc(); assert.equal(await page.evaluate(() => !!document.activeElement.closest("#stats")), true, "the open sheet didn't get the keys"); await page.evaluate(() => statsOpen(false));
  // All output, open before the queue, gets its own button back
  await page.evaluate(() => openOut("auth-login")); await page.focus("#aout-files-btn"); await page.evaluate(() => { ui.dq.t = 0; mc.queue(true) }); assert.equal(await page.evaluate(() => ui.dq.open), true); await page.evaluate(() => dqClose());
  assert.equal(await at(), "aout-files-btn", "closing the queue took the focus out of All output"); await page.evaluate(() => closeOut(true));
  // A sheet opened over the bell the queue came from keeps the keys
  await upd([A, B, C]); await page.focus("#bar-dq"); await queue(); await page.evaluate(() => openAnswer("auth-login")); await page.evaluate(() => dqFocus());
  assert.equal(await esc(), "ahead", "the bell took the focus from behind the open sheet"); await page.evaluate(() => closeAnswer());
});

test("another agent or session asking the same thing never inherits the focus, the menu or a held click from the one before it, with no queue opened", async page => {
  let ts = 10; const B = SNAP.pucks[1], Q = "Ship it?";
  const at = () => page.evaluate(() => document.activeElement === document.body ? "body" : document.activeElement.id);
  const upd = pucks => page.evaluate(u => mc.update(u), {ts: ++ts, scanned: ts, pucks: pucks.map(p => ({...p, sig: p.sig + ts}))});
  const who = (who, extra = {}) => ({...B, state: "needs", full_send: true, full_send_since: 1700000000, agent: {state: "waiting", type: "claude", last: Q, since: 1700000000000, task: "", tool: "", input: "", ...who}, ...extra});
  const menu = () => page.evaluate(q => mc.asked({name: "billing", kind: "menu", question: q, options: [{key: "1", label: "Yes"}, {key: "2", label: "No"}]}), Q);
  const count = async cmd => (await posts(page, cmd)).length;
  const tabTo = async sel => { for (let i = 0; i < 120; i++) { await page.keyboard.press(ENGINE === "webkit" && process.platform === "darwin" ? "Alt+Tab" : "Tab"); if (await page.evaluate(s => document.activeElement.matches(s), sel)) return } assert.fail(`Tab never reached ${sel}: ${await page.evaluate(() => [ui.view, ui.page?.name, ui.answering, ui.dq.open, document.querySelector(".abox")?.innerText, document.activeElement.outerHTML.slice(0, 200)].join(" | "))}`) };
  const s1 = {session_id: "session-one"}, s2 = {session_id: "session-two"}, sid = n => ({session_id: undefined, sid: "session-" + n});
  const surfaces = {
    "a page": [() => mc.openPage("billing"), "#main .aopts button", /^aq$/],
    "the answer sheet": [() => openAnswer("billing"), ".sheet .aopts button", /^ahead$/],
    "Full send's log": [() => { toView("fullsend"); fsSelect("billing") }, "#main .aopts button", /^aq$/],
    "a Loft card": [() => { ui.goal = null; toView("loft") }, "[id^='td-'][id$='-0']", /-open$/],
  };
  for (const [where, [open, option, safe]] of Object.entries(surfaces)) for (const [how, was, next] of [["session", s1, s2], ["agent", {}, {type: "codex"}], ["session known by its sid", sid(1), sid(2)]]) {
    await page.evaluate(() => { dqClose(); closePage(); closeAnswer(); ui.fsSel = null; toView("overview"); ui.ask = {}; ui.acting = {}; ui.dq.done = {} }); await upd([who(was)]);
    await page.evaluate(() => { askState(puckOf("billing")) }); await menu(); await page.evaluate(open);
    await tabTo(option); const id = await at(), n = await count("answer"), asked = await count("ask");
    await upd([who(was, {why: "moved"})]); assert.equal(await at(), id, `on ${where}, the same ${how}'s option lost the focus on a refresh`);
    await upd([who(next)]); assert.match(await at(), safe, `on ${where}, another ${how} inherited the focus`); assert.equal(await count("ask"), asked + 1, `on ${where}, the new ${how} wasn't asked for its own options`);
    await page.keyboard.press("Enter"); assert.equal(await count("answer"), n, `on ${where}, Enter answered another ${how}`);
    if (where === "a Loft card") await page.evaluate(() => { dqClose(); document.getElementById("lft-new").focus() });  // its Enter opened the queue
    // the new one is asked for its own menu, and its option answers it
    await menu(); assert.doesNotMatch(await at(), /^aopt-|-0$/, `on ${where}, the new ${how}'s menu took the focus`);
    await tabTo(option); await page.waitForTimeout(450); await page.keyboard.press("Enter"); assert.equal(await count("answer"), n + 1, `on ${where}, the new ${how} couldn't be answered`);
  }
  // Send reply, with words typed for the one before: they stay, unsent
  await page.evaluate(() => { dqClose(); closePage(); closeAnswer(); ui.fsSel = null; toView("overview"); ui.ask = {} }); await upd([who(s1)]); await page.evaluate(() => mc.openPage("billing"));
  const words = () => page.evaluate(q => mc.asked({name: "billing", kind: "prompt", question: q, options: []}), Q);
  await words(); await page.click("#areply"); await page.keyboard.type("yes"); await tabTo("#asend"); let n = await count("answer");
  await upd([who(s1, {why: "moved"})]); assert.equal(await at(), "asend", "Send reply lost the focus on a refresh");
  await upd([who(s2)]); assert.equal(await at(), "aq", "Send reply kept the focus for another session"); await page.keyboard.press("Enter");
  assert.deepEqual([await count("answer"), await page.inputValue("#areply")], [n, "yes"], "Enter sent another session the words, or they were lost");
  // ... nor while the first one's options are still being read, or in a chat whose reply ended its turn, on every surface with a reply field
  for (const [where, open, safe] of [["page", () => mc.openPage("billing"), "aq"], ["sheet", () => openAnswer("billing"), "ahead"], ["Full send log", () => { toView("fullsend"); fsSelect("billing") }, "aq"]]) for (const [chat, sel] of [[false, "#asend"], [true, "#asend"], [true, "[id^='aopt-']"]]) {
    const says = w => { const p = who(w); return chat ? {...p, agent: {...p.agent, state: "done"}} : p };
    await page.evaluate(() => { closePage(); closeAnswer(); ui.fsSel = null; toView("overview"); ui.ask = {}; ui.acting = {} }); await upd([who(s1)]);
    if (chat) { await page.evaluate(q => mc.asked({name: "billing", kind: "prompt", question: q, options: [{label: "Go on"}]}), Q); await page.evaluate(() => { ui.ask.billing.chat = {thread: [{who: "you", text: "Why?"}], at: Date.now()} }); await upd([says(s1)]) }
    await page.evaluate(open); await page.focus("#areply"); await page.keyboard.type("yes"); await tabTo(sel); n = await count("answer"); const sel0 = await at();
    await upd([says(s1)]); assert.equal(await at(), sel0, `on the ${where}, ${sel} lost the focus on a refresh`);
    await upd([says(s2)]); assert.equal(await at(), safe, `on the ${where}, ${chat ? "in a chat" : "still loading"}, ${sel} kept the focus for another session`);
    await page.keyboard.press("Enter"); assert.equal(await count("answer"), n, `on the ${where}, ${chat ? "in a chat" : "still loading"}, Enter answered another session`);
  }
  // More agents asking anew at once than are asked ahead: the open log still asks for its own, and draws a menu that reads the same as the last one's
  const crowd = (n, w) => [...[1, 2, 3, 4].map(i => { const p = who({session_id: `crowd-${n}-${i}`}); return {...p, name: "w" + i, path: "/w/w" + i, full_send: false} }), who(w)];
  await page.evaluate(() => { closePage(); closeAnswer(); ui.ask = {}; toView("fullsend"); fsSelect("billing") }); await upd(crowd(1, s1));
  await page.evaluate(() => { for (const i of [1, 2, 3, 4]) mc.asked({name: "w" + i, kind: "prompt", question: "Ship it?", options: []}) }); await menu(); assert.equal(await page.locator("#main .aopts button").count(), 2);
  await upd(crowd(2, s2)); assert.equal(await page.locator("#main .aopts button").count(), 0, "the last session's menu stayed in the log"); await menu(); assert.equal(await page.locator("#main .aopts button").count(), 2, "the new session's menu was never drawn");
  await page.evaluate(() => { ui.fsSel = null; toView("overview"); ui.ask = {}; mc.openPage("billing") }); await upd([who(s2)]);
  // Two hosts' workspaces of one name: refreshes never swap the menu on show for the other's, nor ask again
  const twins = why => [who(s1, {_runHost: "local", host: "local", why}), who(s2, {_runHost: "box", host: "box", why})];
  await page.evaluate(() => { closePage(); ui.ask = {} }); await upd(twins("a")); await page.evaluate(() => mc.openPage("billing")); await menu(); await tabTo("#main .aopts button");
  const kept = await at(), host = await page.evaluate(() => ui.ask.billing.host); n = await count("ask"); await upd(twins("b")); await upd(twins("c"));
  assert.deepEqual([await at(), await page.evaluate(() => ui.ask.billing.host), await count("ask")], [kept, host, n], "a refresh handed the menu to the other host's workspace");
  // An answer that fails once another session asks: the new question's box can't say so, so a note does; the same session's box says it itself
  for (const [next, noted] of [[s1, false], [s2, true]]) {
    await page.evaluate(() => { closePage(); ui.ask = {}; ui.acting = {}; ui.toast.done = null }); await upd([who(s1)]); await page.evaluate(() => mc.openPage("billing")); await menu(); await tabTo("#main .aopts button"); await page.waitForTimeout(450); await page.keyboard.press("Enter");
    await upd([who(next)]); await page.evaluate(() => mc.answered({name: "billing", error: "the session ended"}));
    assert.deepEqual(await page.evaluate(() => [/the session ended/.test(document.querySelector(".toast")?.innerText || ""), /the session ended/.test(document.querySelector("#main .abox").innerText)]), [noted, !noted], "a failed answer wasn't said once");
  }
  await page.evaluate(() => { ui.ask = {}; ui.acting = {}; ui.toast.done = null }); await upd([who(s2)]);
  // A click held down as the session changes
  await page.evaluate(() => { ui.ask = {}; render() }); await menu(); n = await count("answer");
  const box = await page.locator("#main .aopts button").first().boundingBox(); await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2); await page.mouse.down(); await upd([who(s1)]); await page.mouse.up();
  await page.waitForTimeout(100); assert.equal(await count("answer"), n, "a click held through the change answered another session");
  // A Loft choice about a paused steward: the merge request moved again
  const drift = target => ({...B, full_send: true, full_send_since: 1700000000, steward_drift: {kind: "target_changed", target, ts: 1700000000}}), confirm = "[id^='td-d_3a_'][id$='-0']";
  await page.evaluate(() => { closePage(); toView("loft") }); await upd([drift("next")]); await tabTo(confirm); const card = await at(); await upd([{...drift("next"), why: "moved"}]); assert.equal(await at(), card, "the same choice lost the focus");
  await upd([drift("prod")]); assert.doesNotMatch(await at(), /-0$|^body$/, "a choice about another target kept the focus"); await page.keyboard.press("Enter"); assert.equal(await count("steward"), 0, "Enter confirmed another target");
});

test("the Decision Queue and an answer sheet never refocus themselves on a refresh while the keys are in the composer; they get them back with the keys", async page => {
  const inQ = () => page.evaluate(() => !!document.activeElement.closest("#dq"));
  await page.evaluate(() => mc.queue()); assert.ok(await inQ(), "the queue didn't take the focus");
  await page.evaluate(u => { keysLeft(); mc.update(u) }, moved(SNAP, 2));  // focus() would take the native keys back from the composer
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "a refresh refocused the queue with the keys in the composer");
  await page.evaluate(u => mc.update(u), moved(SNAP, 3));
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "a second refresh refocused the queue");
  await page.evaluate(() => dispatchEvent(new Event("focus")));
  assert.ok(await inQ(), "the queue didn't get the focus back with the keys");
  await page.evaluate(u => mc.update(u), moved(SNAP, 4)); assert.ok(await inQ(), "a refresh with the keys in the page lost the queue's focus");
  await page.evaluate(() => { dqClose(); openAnswer("auth-login"); mc.asked({name: "auth-login", question: "Which one?", options: [{label: "Left"}, {label: "Right"}]}); document.getElementById("ahead").focus() });  // where an options sheet's keys wait
  assert.equal((await active(page)).id, "ahead");
  await page.evaluate(() => { keysLeft(); mc.asked({name: "auth-login", question: "Which other one?", options: [{label: "Up"}, {label: "Down"}]}) });  // a changed question: rebuilt
  assert.ok(await page.$("text=Which other one?"), "the sheet wasn't rebuilt");
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "a sheet rebuild refocused it with the keys in the composer");
  await page.evaluate(() => dispatchEvent(new Event("focus")));
  assert.equal((await active(page)).id, "ahead", "the sheet didn't get the focus back with the keys");
});

test("a refresh with the keys in the composer never focus()es the search field, a Full send row or a sheet's control; each gets them back with the keys", async page => {
  const away = async (...us) => { await page.evaluate(us => { keysLeft(); us.forEach(u => mc.update(u)) }, us);  // two refreshes: the second sees the body, not the control
    assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "a refresh focus()ed a control with the keys in the composer");
    await page.evaluate(() => dispatchEvent(new Event("focus"))) };
  await page.click("#q"); await page.keyboard.type("bil"); await page.evaluate(() => document.getElementById("q").setSelectionRange(1, 1));
  await away(moved(SNAP, 2), moved(SNAP, 3));
  assert.deepEqual(await page.evaluate(() => [document.activeElement.id, document.activeElement.value, document.activeElement.selectionStart]), ["q", "bil", 1], "the search field didn't get the keys back, caret and all");
  await page.fill("#q", "");
  const FS = {...SNAP, pucks: SNAP.pucks.map(p => ({...p, full_send: true, full_send_since: 1700000000}))};
  await page.evaluate(u => mc.update(u), FS); await page.click("#fsbox"); await page.focus(".fsrow");
  const row = (await active(page)).id; assert.ok(row.startsWith("fs-"), row);
  await away(moved(FS, 4), moved(FS, 5));
  assert.equal((await active(page)).id, row, "the Full send row didn't get the keys back");
  await page.click("#bar .seg button:has-text('List')");
  const TWO = {...SNAP, ts: 6, pucks: SNAP.pucks.map(p => p.name === "search-box" ? puck("search-box", "Search box", "needs", {repo: "search-web"}) : p)};
  await page.evaluate(u => { mc.update(u); openAnswer("auth-login"); mc.asked({name: "auth-login", question: "Which one?", options: [{label: "Left"}, {label: "Right"}]}); document.getElementById("anext").focus() }, TWO);
  await page.evaluate(() => { keysLeft(); for (const q of ["Which other one?", "And now?"]) mc.asked({name: "auth-login", question: q, options: [{label: "Up"}, {label: "Down"}]}) });  // rebuilt twice
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true, "a sheet rebuild focus()ed it with the keys in the composer");
  await page.evaluate(() => dispatchEvent(new Event("focus")));
  assert.equal((await active(page)).id, "anext", "a second rebuild lost the sheet control the keys left from");
});

test("j/k move a focus ring through the list and the hive; ↵ opens the page; Esc clears it; the ring survives a refresh", async page => {
  await list(page);
  await page.keyboard.press("j"); assert.equal((await active(page)).name, "auth-login");
  await page.keyboard.press("j"); assert.equal((await active(page)).name, "billing");
  await page.keyboard.press("ArrowDown"); assert.equal((await active(page)).name, "search-box");
  await page.keyboard.press("j"); assert.equal((await active(page)).name, "search-box", "j past the end moved");
  await page.keyboard.press("k"); assert.equal((await active(page)).name, "billing");
  assert.equal(await page.evaluate(() => document.activeElement.matches(":focus-visible")), true, "no visible ring");
  await page.evaluate(s => mc.update({...s, ts: 2, pucks: s.pucks.map(p => ({...p, sig: p.sig + "2", why: "moved"}))}), SNAP);
  assert.equal((await active(page)).name, "billing", "a refresh lost the ring");
  await page.keyboard.press("Escape"); assert.equal((await active(page)).name, null, "Esc kept the ring");
  await page.keyboard.press("k"); assert.equal((await active(page)).name, "search-box", "k with no ring didn't start at the end");
  await page.keyboard.press("Enter"); assert.deepEqual((await posts(page, "page")).map(m => m.name), ["search-box"]);
  await page.keyboard.press("Escape");
  await page.click("#bar .seg button:has-text('Overview')");
  await page.keyboard.press("j");
  const first = (await active(page)).name; assert.ok(first, "j found no hex");
  await page.keyboard.press("j"); const second = (await active(page)).name;
  assert.ok(second && second !== first, "j didn't move through the hive");
  await page.keyboard.press("?"); await page.keyboard.press("Escape");
  assert.equal((await active(page)).name, second, "closing ? lost the hex"); assert.equal(await page.$("#hcard"), null, "closing ? popped the hover card back up");
  await page.fill("#q", "login"); await page.evaluate(() => document.activeElement.blur());  // a search dims the rest of the hive: j/k skip them
  await page.keyboard.press("j"); assert.equal((await active(page)).name, "auth-login", "j in a searched Overview landed on a dimmed hex");
  await page.keyboard.press("j"); assert.equal((await active(page)).name, "auth-login", "j moved onto dimmed hexes");
});

test("j/k reach a stack's members in the hive (fanning it out) and walk them in order; Esc from a page gives the ring back", async page => {
  const many = ["w1", "w2", "w3", "w4"].map(n => puck(n, "Stacked " + n, "working"));  // 3+ working/freeform/parked fold into one hex
  await page.evaluate(s => mc.update({...s, pucks: [s.pucks[0], ...s.extra]}), {...SNAP, extra: many});
  assert.ok(await page.$("#main .fan .hub"), "the four didn't stack");
  const seen = [];
  for (let i = 0; i < 5; i++) { await page.keyboard.press("j"); seen.push((await active(page)).name) }
  assert.deepEqual(seen.filter(n => n.startsWith("w")), ["w1", "w2", "w3", "w4"], `j skipped or reordered the stack: ${seen}`);
  assert.equal(new Set(seen).size, 5, `j missed a workspace: ${seen}`);
  await page.keyboard.press("k"); await page.keyboard.press("k");
  const on = (await active(page)).name; assert.ok(on.startsWith("w"), `k left the stack early: ${on}`);
  assert.ok(await page.$("#main .fan.open"), "a ring on a member didn't fan the stack out");
  await page.keyboard.press("Enter"); assert.deepEqual((await posts(page, "page")).map(m => m.name), [on]);
  await page.keyboard.press("Escape");
  assert.equal((await active(page)).name, on, "closing the page lost the ring");
  await page.keyboard.press("n"); assert.equal((await active(page)).name, on, "n moved the ring");
});

test("single keys act on the focused workspace: b Basement, a Answer, g goal (saved through mc.goaled)", async page => {
  await list(page);
  await page.keyboard.press("j");
  await page.keyboard.press("b"); assert.deepEqual((await posts(page, "basement")).map(m => m.path), ["/w/auth-login"]);
  await page.keyboard.press("a"); assert.ok(await page.$(".sheetbg .sheet"), "a didn't open the answer sheet for a waiting agent");
  await page.keyboard.press("Escape");
  assert.equal((await active(page)).name, "auth-login", "closing the answer sheet lost the ring");
  await page.keyboard.press("j");
  await page.keyboard.press("a"); assert.ok((await page.textContent(".toast")).includes("Nothing to answer"), "a on an agent that isn't waiting said nothing");
  await page.keyboard.press("k");
  await page.keyboard.press("g");
  assert.equal((await active(page)).id, "kgoal", "g didn't open the goal with the caret in it");
  assert.equal(await page.inputValue("#kgoal"), "Fix the login flow");
  await page.fill("#kgoal", "Fix the login flow (hold)");
  await page.keyboard.press("Enter");
  assert.deepEqual(await posts(page, "goal"), [{cmd: "goal", path: "/w/auth-login", text: "Fix the login flow (hold)"}]);
  await page.evaluate(() => mc.goaled({path: "/w/auth-login", error: "orca said no"}));
  assert.equal(await page.textContent("#kgoal-err"), "orca said no"); assert.equal(await page.isDisabled(".kdlg .btn.primary"), false);
  await page.keyboard.press("Enter");
  await page.evaluate(() => mc.goaled({op: "goal", path: "/w/auth-login", ok: true}));
  assert.equal(await page.$(".kdlg"), null, "a saved goal left the dialog up");
  assert.equal((await active(page)).name, "auth-login", "the focus didn't go back to the row");
  await page.keyboard.press("g");
  assert.equal(await page.inputValue("#kgoal"), "Fix the login flow (hold)", "the goal just saved, before the next scan has it");
  await page.fill("#kgoal", "Fix the login flow, carefully"); await page.keyboard.press("Enter"); await page.keyboard.press("Escape");
  await page.evaluate(() => mc.goaled({path: "/w/auth-login", error: "host unreachable"}));
  assert.match(await page.evaluate(() => document.body.innerText), /Couldn't save auth-login's goal[^]*host unreachable/, "its dialog was closed: a note says it");
  await page.evaluate(() => document.querySelector("[data-name='auth-login']").focus()); await page.keyboard.press("g");
  assert.equal(await page.inputValue("#kgoal"), "Fix the login flow, carefully", "what you typed is back");
});

test("shortcuts stay out of inputs, textareas, contenteditable and open dialogs", async page => {
  await list(page);
  await page.click("#q");
  await page.keyboard.type("jkn?bga");
  assert.equal(await page.inputValue("#q"), "jkn?bga");
  assert.deepEqual([await page.$(".sheetbg"), await page.$(".kdlg")], [null, null], "a key typed in Search acted");
  assert.equal((await active(page)).id, "q");
  await page.fill("#q", "");
  await page.evaluate(() => { const d = document.createElement("div"); d.contentEditable = "true"; d.id = "ce"; document.body.append(d) });
  await page.focus("#ce"); await page.keyboard.type("jn?");
  assert.deepEqual([await page.$(".sheetbg"), await page.$(".kdlg")], [null, null], "a key typed in contenteditable acted");
  await page.evaluate(() => document.getElementById("ce").remove());
  // over a dialog on the board the probes are j (moves the ring with none set) and ?: b, a and g act on the ringed workspace,
  // and a dialog holding the focus leaves none ringed (a workspace page is the next test's case)
  await page.keyboard.press("?"); assert.ok(await page.$(".kdlg"), "? didn't open the shortcuts sheet");
  await page.keyboard.press("j");
  assert.deepEqual([await page.evaluate(() => !!document.activeElement.closest(".kdlg")), await page.evaluate(() => inDialog())], [true, true],
    "j acted over the shortcuts sheet");
  await page.keyboard.press("?");
  assert.equal(await page.$(".kdlg"), null, "? didn't close the shortcuts sheet");
  await page.click("#stats-btn"); assert.ok(await page.$("#stats .sheet"), "the Stats sheet didn't open");  // #285's sheet is a dialog too
  for (const k of ["?", "j"]) {
    await page.keyboard.press(k);
    assert.deepEqual([!!(await page.$(".kdlg")), (await active(page)).name || ""], [false, ""], `${k} acted over Stats`);
  }
  assert.equal(await page.evaluate(() => inDialog()), true, "open Stats doesn't count as a dialog");
  await page.keyboard.press("Escape"); assert.equal(await page.$("#stats"), null, "Esc didn't close Stats");
  await page.keyboard.press("Meta+Shift+U"); await page.waitForSelector("#dq");  // #281's Decision Queue: its j/k/b are its own
  await page.keyboard.press("?"); assert.equal(await page.$(".kdlg"), null, "? acted over the Decision Queue");
  assert.equal(await page.evaluate(() => inDialog()), true, "the open queue doesn't count as a dialog");
  await page.keyboard.press("Escape"); assert.equal(await page.$("#dq"), null, "Esc didn't close the queue");
  await page.evaluate(() => mc.pickProjects([{id: "p1", name: "Acme", repos: ["widgets"], color: "#3b82f6"}], null, true));
  await page.evaluate(() => document.activeElement.blur());
  await page.keyboard.press("?"); assert.equal(await page.$(".kdlg"), null, "? opened over Open projects");
});

test("over a workspace page a dialog still keeps b, a and g: they'd act on the page's workspace", async page => {
  const png = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII=";
  await page.evaluate(([s, png]) => mc.update({...s, pucks: s.pucks.map((p, i) => i ? p : {...p, mr: {iid: 42, ref: "#42", forge: "github", title: "Login", state: "opened",
    verify: {verdict: "pass", phase: "pass", summary: "ok", thumbs: [{label: "home", data_uri: png}]}}})}), [SNAP, png]);
  await list(page); await page.keyboard.press("j"); await page.keyboard.press("Enter");  // auth-login's page: the keys' workspace wherever the focus is
  assert.equal(await page.evaluate(() => focusedWs()), "auth-login", "Enter didn't open the page");
  // [Basement posts, a sheet or goal dialog opened, the focus still where the dialog left it: in it, or (dlg null) on the body]
  const acted = async dlg => [(await posts(page, "basement")).length, !!(await page.$(".sheetbg, #kgoal")),
    await page.evaluate(d => d ? !!document.activeElement.closest(d) : document.activeElement === document.body, dlg)];
  await page.click("#main .vthumb"); await page.waitForSelector(".vzoom");  // the page's verification screenshot, zoomed
  for (const k of ["b", "a", "g"]) { await page.keyboard.press(k); assert.deepEqual(await acted(".vzoom"), [0, false, true], `${k} acted over the screenshot zoom`) }
  await page.keyboard.press("Escape"); assert.equal(!!(await page.$(".vzoom")), false, "Esc didn't close the zoom");
  await page.keyboard.press("?"); assert.ok(await page.$(".kdlg"), "? didn't open over the page");
  for (const k of ["b", "a"]) { await page.keyboard.press(k); assert.deepEqual(await acted(".kdlg"), [0, false, true], `${k} acted over the shortcuts sheet`) }  // g: goalSheet won't open over a .kdlg anyway
  await page.keyboard.press("Escape");
  await page.keyboard.press("b"); assert.deepEqual((await posts(page, "basement")).map(m => m.path), ["/w/auth-login"], "b didn't act once the dialogs closed");
  // Open projects (⌘⇧N) over the page, the focus outside its form (a click on its scrim): only inDialog() holds the keys
  await page.evaluate(() => mc.pickProjects([{id: "p1", name: "Acme", repos: ["widgets"], color: "#3b82f6"}], null, true));
  await page.evaluate(() => document.activeElement.blur());
  for (const k of ["b", "a", "g"]) { await page.keyboard.press(k); assert.deepEqual(await acted(null), [1, false, true], `${k} acted over Open projects`) }
});

test("? toggles a calm shortcuts sheet: it lists only Center's keys, traps the focus and gives it back", async page => {
  await page.focus("#bar .dqbtn");
  await page.keyboard.press("?");
  const d = await page.$(".kdlg [role=dialog][aria-label='Keyboard shortcuts']");
  assert.ok(d, "? didn't open the sheet");
  const txt = await d.innerText();
  for (const k of ["Move between workspaces", "Open the workspace's page", "Open it in Basement", "Answer its waiting agent", "Edit its goal", "These shortcuts"]) assert.ok(txt.includes(k), k);
  for (const k of ["⌘K", "⌘J", "palette", "New task"]) assert.ok(!txt.includes(k), `the sheet still lists ${k}`);
  assert.equal(await page.evaluate(() => document.activeElement.closest(".kdlg") !== null), true, "the focus isn't in the sheet");
  await page.keyboard.press("Tab"); await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => document.activeElement.closest(".kdlg") !== null), true, "Tab left the sheet");
  assert.equal(await page.evaluate(() => document.activeElement.getAttribute("aria-label")), "Close", "Tab skipped the sheet's only control");
  await page.keyboard.press("?");
  assert.equal(await page.$(".kdlg"), null, "? didn't toggle the sheet closed"); assert.equal(await bellHasFocus(page), true);
  await page.keyboard.press("?"); assert.ok(await page.$(".kdlg"));
  await page.keyboard.press("Escape");
  assert.equal(await page.$(".kdlg"), null); assert.equal(await bellHasFocus(page), true);
});

(async () => {
  const browser = await launchBrowser();
  let failed = 0;
  for (const t of tests) {
    const page = await boot(browser);
    try { await t.fn(page); assert.deepEqual(page._errs, [], "page errors: " + page._errs.join("; ")); console.log("ok  ", t.name) }
    catch (e) { failed++; console.log("FAIL", t.name, "\n    ", e.message.split("\n").join("\n     ")) }
    await page.close();
  }
  await browser.close();
  console.log(`${tests.length - failed}/${tests.length} passed`);
  process.exit(failed ? 1 : 0);
})();
