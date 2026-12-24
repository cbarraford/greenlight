// Headless checks for Greenlight Center's keyboard layer (dashboard.html): no New task (Chief starts tasks; n does nothing), j/k between workspaces with
// single-key actions (↵ b a g, Esc), the ? shortcuts sheet, and keys staying out of inputs and dialogs. ⌘J / ⌘⇧P are #269's native palette.
//
//   NODE_PATH=…/node_modules node tests/test_center_keys.cjs
//
// The browser is $CHROME, else the newest Playwright headless shell under ~/.cache/ms-playwright.
const path = require("path"), assert = require("assert");
const { launchBrowser } = require("./js_harness.cjs");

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
  await kept("#fsfn-auth-login", SNAP_FS);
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
