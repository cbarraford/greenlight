// Headless checks for terminal.html: restore, the workspace sidebar, the saved layout, ⌘J, auto names.
//
//   NODE_PATH=…/node_modules node tests/test_terminal.cjs     (playwright-core, as test_dashboard.cjs)
//
// The browser is $CHROME, else Playwright's own. No ptys: the app's side is a stub that records what the page posts.
const fs = require("fs"), path = require("path"), os = require("os"), assert = require("assert");
const { launchBrowser, shard, ENGINE, strayNull } = require("./js_harness.cjs");

// the page loads ghostty-web.js beside it, as the app bundle has it
const dir = fs.mkdtempSync(path.join(os.tmpdir(), "term-"));
fs.copyFileSync(path.join(__dirname, "../app/", "terminal.html"), path.join(dir, "terminal.html"));
fs.copyFileSync(path.join(__dirname, "../app/", "vendor", "ghostty-web.js"), path.join(dir, "ghostty-web.js"));
const PAGE = "file://" + path.join(dir, "terminal.html");
const TREES = {trees: [
  {ade: "orca", project: "acme/widgets", name: "widgets", path: "/w/widgets", branch: "main", main: true, agent: "none"},
  {ade: "orca", project: "acme/widgets", name: "fix-login", path: "/w/fix-login", branch: "fix-login", main: false, agent: "working"},
  {ade: "cmux", project: "octo/greenlight", name: "sidebar", path: "/w/sidebar", branch: "term-sidebar", main: false, agent: "waiting",
   state: "needs", why: "agent is waiting on your answer", mr: {ref: "!51", state: "opened", pipeline: "failed", threads: 2, rebase: true}},
  {ade: "cmux", project: "octo/greenlight", name: "shipped", path: "/w/shipped", branch: "old", main: false, agent: "none",
   state: "done", mr: {ref: "!40", state: "merged", pipeline: "failed", threads: 3}},
  {ade: "cmux", project: "octo/greenlight", name: "review", path: "/w/review", branch: "review", main: false, agent: "none", state: "quiet", why: "waiting on bob"}]};

async function boot(browser, saved = null, query = "", trees = TREES, deviceScaleFactor = 1){  // window.__T: the trees it booted with
  const page = await browser.newPage({viewport: {width: 1200, height: 800}, colorScheme: "dark", deviceScaleFactor});
  await page.addInitScript(strayNull);
  await page.addInitScript(() => {
    window.__posts = [];
    window.webkit = {messageHandlers: {term: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}};
  });
  const errs = []; page.on("pageerror", e => errs.push(e.message)); page._errs = errs;
  await page.goto(PAGE + query);
  await page.waitForFunction(() => window.__posts.some(m => m.cmd === "ready"));
  await page.evaluate(s => term.restore(s), saved);
  await page.evaluate(t => { window.__T = t; term.workspaces(t) }, trees);
  if (await page.evaluate(() => document.body.classList.contains("noside"))) await page.evaluate(() => toggleSide());  // it starts hidden (the Pipe)
  await page.waitForFunction(() => !document.body.classList.contains("sliding"));  // the stage moves until the slide ends: a test that measures a pane must not start mid-slide
  return page;
}
const posts = (page, cmd) => page.evaluate(c => window.__posts.filter(m => m.cmd === c), cmd);
const strip = page => page.$$eval("#tabs .tab", b => b.length);
const lastSave = async page => { await page.waitForTimeout(650); return (await posts(page, "save")).pop()?.state };

const tests = [];
const test = (name, fn, query) => tests.push({name, fn, query});

test("workspace host labels always show for native hosts and update on host change", async page => {
  const server = {...TREES.trees[0], _runHost: "build-server", mr: {ref: "#554", state: "opened", pipeline: "failed"}};
  const mac = {...server, _runHost: "local", path: "/mac/widgets", name: "local-widgets", branch: "unique-mac"};
  const remote = {...mac, nativeHost: false, path: "/remote/widgets", name: "remote-widgets", branch: "remote-only"};
  const topic = {...server, branch: "topic", path: "/w/topic", name: "topic"};
  const untagged = {...TREES.trees[1], path: "/w/untagged", name: "untagged"};
  const bare = {ade: "orca", project: "acme/widgets", name: "detached", path: "/w/detached", branch: "", main: false, agent: "none", _runHost: "local"};
  const trees = [server, mac, remote, topic, untagged, bare];
  const show = rows => page.evaluate(trees => term.workspaces({trees}), rows);
  const labels = () => page.$$eval("#tree .ws-host", els => els.map(e => [e.closest(".ws").dataset.k, e.textContent]));
  await show(trees);
  assert.deepEqual(await labels(), [
    ["w/w/widgets", "build-server"],
    ["w/mac/widgets", "Mac"],
    ["w/w/topic", "build-server"],
    ["w/w/untagged", "build-server"],
    ["w/w/detached", "Mac"]
  ]);
  await page.evaluate(() => { $("side").style.width = "200px" });
  assert.ok(await page.$$eval("#tree .ws-host", hosts => hosts.every(host =>
    host.querySelector("span").getBoundingClientRect().width > 0 &&
    host.getBoundingClientRect().right <= host.parentElement.querySelector(".chips").getBoundingClientRect().left)));
  for (const w of [mac, server]) {
    await page.click(`#tree .ws[data-k="w${w.path}"] .ws-host`);
    assert.equal(await page.evaluate(() => curWs), w.path);
  }
  // Row-cache regression: changing _runHost or nativeHost must rebuild the cached row.
  await show([{...topic, _runHost: "local"}, bare]);
  assert.deepEqual(await labels(), [["w/w/topic", "Mac"], ["w/w/detached", "Mac"]]);
  await show([{...topic, _runHost: "local", nativeHost: false}, {...bare, nativeHost: false}]);
  assert.deepEqual(await labels(), []);
  assert.equal(await page.$('#tree .ws[data-k="w/w/detached"] .l2'), null);
}, "?host=build-server");

test("workspace host labels fall back to Mac on single-host local payloads", async page => {
  const labels = () => page.$$eval("#tree .ws-host", els => els.map(e => [e.closest(".ws").dataset.k, e.textContent]));
  assert.ok((await labels()).length > 0 && (await labels()).every(([, txt]) => txt === "Mac"));
  await page.evaluate(() => term.projects([{id: "folder", name: "Folder", repos: [], dirs: ["/tmp/folder"]}]));
  await page.evaluate(row => term.workspaces({trees: [row, {...row, path: "/w/non-native", name: "non-native", nativeHost: false}]}), TREES.trees[0]);
  assert.deepEqual(await labels(), [["w/w/widgets", "Mac"]]);
  await page.click('#tree .ws[data-k="w/w/widgets"] .ws-host');
  await page.evaluate(() => term.workspaces({trees: [], hostsPending: true}));
  assert.ok(await page.$('#tree .ws[data-k="w/w/widgets"]'));
  assert.ok(await page.$('#tree .ws[data-k="w/tmp/folder"]'));
  assert.deepEqual(await labels(), []);
});

test("workspace card: a legacy answer in flight across a key change must be requested again", async page => {
  const tree = key => page.evaluate(suggest_key => term.workspaces({trees:[{ade:"cmux", project:"octo/greenlight",
    name:"sidebar", path:"/w/sidebar", branch:"b", agent:"done", state:"raised", step:"threads", suggest_key}]}), key);
  await tree("old");
  await page.locator(".ws", {hasText:"sidebar"}).first().click({button:"right"});
  await tree("new");
  const asked = (await posts(page, "suggest")).length;
  await page.evaluate(() => term.suggest({name:"sidebar", sig:"previous", prompt:"Old step"}));
  assert.equal((await posts(page, "suggest")).length, asked + 1);
  assert.ok(await page.isDisabled("#card .nx"));
  await page.evaluate(() => term.suggest({name:"sidebar", prompt:"Current step"}));
  await page.click("#card .nx");
  assert.match((await posts(page, "in")).at(-1).d, /Current step/);
});

test("failed CI: stuck retry requires the current key even after a card refresh", async page => {
  const w = {ade:"cmux", project:"octo/greenlight", name:"sidebar", path:"/w/sidebar", branch:"b", agent:"done",
    attempts:{stuck:true, reason:"Failed twice"}, state:"raised", step:"ci_green", suggest_key:"ci", mr:{state:"opened", pipeline:"failed"}};
  const update = () => page.evaluate(w => term.workspaces({trees:[w]}), w);
  await update();
  await page.locator(".ws", {hasText:"sidebar"}).first().click({button:"right"});
  await page.evaluate(() => term.suggest({name:"sidebar", prompt:"Missing key"}));
  await page.click("#card .rv .mn");
  assert.doesNotMatch(await page.textContent("#menu"), /Retry next step anyway/);
  await page.keyboard.press("Escape");
  w.suggest_key = "new";
  await update();
  await page.evaluate(() => term.suggest({name:"sidebar", key:"new", prompt:"Current fix."}));
  await page.click("#card .rv .mn");
  await page.evaluate(() => term.suggest({name:"sidebar", key:"new", prompt:"Current fix."}));
  await page.click("#menu button:has-text('Retry next step anyway')");
  assert.match((await posts(page, "in")).at(-1).d, /Current fix/);
});

test("failed CI: a stuck retry picked after a newer prompt runs nothing and keeps the card and keys", async page => {
  const w = {ade:"cmux", project:"octo/greenlight", name:"sidebar", path:"/w/sidebar", branch:"b", agent:"done",
    attempts:{stuck:true, reason:"Failed twice"}, state:"raised", step:"ci_green", suggest_key:"ci", mr:{state:"opened", pipeline:"failed"}};
  await page.evaluate(w => term.workspaces({trees:[w]}), w);
  await page.locator(".ws", {hasText:"sidebar"}).first().click({button:"right"});
  await page.evaluate(() => term.suggest({name:"sidebar", key:"ci", prompt:"Old fix."}));
  await page.click("#card .rv .mn");
  assert.ok(await page.$("#menu button:focus:has-text('Retry next step anyway')"));
  await page.evaluate(() => term.suggest({name:"sidebar", key:"ci", prompt:"Newer fix."}));  // same key, the menu still offers the old one
  await page.keyboard.press("Enter");
  assert.deepEqual(await posts(page, "in"), []);
  assert.equal(await page.isHidden("#card"), false);
  assert.ok(await page.$("#card .rv .mn:focus"));
  await page.keyboard.press("Enter");  // the ▾ again: the current prompt runs
  await page.click("#menu button:has-text('Retry next step anyway')");
  assert.match((await posts(page, "in")).at(-1).d, /Newer fix/);
});

test("failed CI: delayed facts and suggestions leave the workspace usable, retry prepares a current prompt", async page => {
  const w = {ade:"cmux", project:"octo/greenlight", name:"sidebar", path:"/w/sidebar", branch:"b", agent:"done",
    state:"raised", step:"ci_green", suggest_key:"ci", advice:"", mr:{state:"opened", pipeline:"failed", pipeline_url:"https://ci.example/job"}};
  const update = () => page.evaluate(w => term.workspaces({trees:[w]}), w);
  await update();
  const open = () => page.locator(".ws", {hasText:"sidebar"}).first().click({button:"right"});
  await open();
  assert.match(await page.textContent("#card .nx"), /Preparing fix prompt/);
  await page.click("#card [data-k=ci]");
  assert.equal((await posts(page, "url")).at(-1).url, w.mr.pipeline_url);
  await open();
  await page.focus("#card .df");
  delete w.mr.pipeline_url;
  await update();
  assert.equal(await page.$("#card [data-k=ci]"), null);
  w.mr.pipeline_url = "https://ci.example/current";
  await update();
  assert.ok(await page.$("#card [data-k=ci]"));
  await page.waitForTimeout(10000);
  assert.equal((await posts(page, "suggest")).length, 1);
  assert.equal((await posts(page, "tree")).filter(x => x.op === "info").length, 1);
  await page.evaluate(() => {
    term.tree({op:"info", path:"/w/sidebar", added:7});
    term.suggest({name:"sidebar", key:"old", prompt:"Previous state"});
  });
  assert.ok(await page.$("#card .df:focus"));
  await page.focus("#card .goal");
  await page.keyboard.press("Tab");
  assert.ok(await page.$("#card .nx:focus"));
  await page.keyboard.press("Enter");
  assert.ok(await page.$("#card .nx:focus[aria-disabled=true]"));
  await page.keyboard.press("Enter");
  assert.equal((await posts(page, "suggest")).length, 2);
  await page.keyboard.press("Tab");
  assert.ok(await page.$("#card .acts button:first-child:focus"));
  await page.keyboard.press("Shift+Tab");
  for (const reply of [{error:"Timeout"}, {prompt:""}, {prompt:"   "}, {prompt:7}, {key:null, prompt:"Missing key"}]) {
    await page.evaluate(r => term.suggest({name:"sidebar", key:"ci", ...r}), reply);
    assert.ok(await page.$("#card .nx:focus"));
    await page.getByText("Retry preparing fix prompt").click();
  }
  const n = (await posts(page, "in")).length;
  w.suggest_key = "new";
  await update();
  await page.evaluate(() => {
    term.suggest({name:"sidebar", key:"new", label:"Fix lint", prompt:"Fix lint."});
    term.suggest({name:"sidebar", key:"ci", prompt:"Stale"});
  });
  assert.equal((await posts(page, "in")).length, n);
  await page.click("#card .nx");
  assert.match((await posts(page, "in")).at(-1).d, /Fix lint/);
});

test("footer: live, the last scan with ↻ (a click asks the app, then spins until it's done), why a scan died; the window's workspaces by state in the sidebar's footer; not in the Pipe", async page => {
  const now = Math.floor(Date.now() / 1000);
  page = await boot(page.context().browser(), null, "", {...TREES, ts: now, scanned: now - 3 * 60});
  const f = () => page.textContent("#bfoot"), sf = () => page.textContent("#sfoot");
  assert.match(await f(), /^Live\s*Scanned 3m ago/);
  assert.equal(await page.$$eval("#bfoot .fst", e => e.length), 0, "the counts left the bottom bar");
  await page.evaluate(() => { $("side").style.width = "480px" }); await page.evaluate(() => foot());  // room for the full words
  assert.match(await sf(), /1 needs you.*1 waiting on others.*1 done/, await sf());  // the trees' states; the main checkouts have none
  assert.equal(await page.$$eval("#sfoot .fst.ask", e => e.length), 1, "only Needs you is a count that asks for you");
  const [sb, bb, side] = await page.evaluate(() => ["sfoot", "bfoot", "side"].map(id => $(id).getBoundingClientRect().toJSON()));
  assert.ok(Math.abs(sb.top - bb.top) < 1 && sb.height === bb.height && Math.abs(sb.bottom - side.bottom) < 1, `level with the bottom bar, at the sidebar's foot: ${JSON.stringify([sb, bb])}`);
  assert.ok(Math.abs(sb.left - side.left) < 1 && Math.abs(sb.width - side.width) < 1, "as wide as the sidebar");
  const vis = () => page.$$eval("#sfoot .fst", es => es.filter(e => e.offsetParent).map(e => [e.title, e.innerText.replace(/\s+/g, " ").trim()]));
  const fitAt = async w => { await page.evaluate(w => { Object.assign($("side").style, {width: w + "px", minWidth: w < 200 ? "0" : ""}); foot() }, w); return page.$eval("#sfoot", e => [e.className, e.scrollWidth <= e.clientWidth]) };
  assert.deepEqual(await fitAt(264), ["tight", true], "the default sidebar: short words");
  assert.deepEqual(await vis(), [["Needs you", "1 needs you"], ["Waiting on others", "1 waiting"], ["Done", "1 done"]], "every count, in its short words");
  assert.deepEqual(await fitAt(200), ["tight tighter", true], "the narrowest sidebar: words only where they ask for you");
  assert.deepEqual(await vis(), [["Needs you", "1 needs you"], ["Waiting on others", "1"], ["Done", "1"]], "the rest: status and number, the label on hover");
  assert.deepEqual(await page.$$eval("#sfoot .fst svg", icons => icons.map(i => i.dataset.icon)), ["needs", "waiting", "done"]);
  const bug = await page.$eval("#bfoot .bugb", b => ({say: b.innerText.trim(), aria: b.getAttribute("aria-label"), icon: b.querySelector("svg")?.dataset.icon}));
  assert.deepEqual(bug, {say: "Report a bug", aria: "Report a bug", icon: "alert"}, "Center's button (#844)");
  await page.focus("#bfoot .bugb"); await page.keyboard.press("Enter");
  assert.equal((await posts(page, "bug")).length, 1, "the app opens the report, with its preview");
  await page.evaluate(() => { scanFoot.scanned -= 60; foot() });
  assert.ok(await page.$eval("#bfoot .bugb", b => b === document.activeElement), "a redraw leaves the keys on it");
  await page.evaluate(() => { scanFoot.scanned += 60; foot() });
  await page.click("#bfoot .rescan");
  assert.equal((await posts(page, "rescan")).length, 1);
  assert.match(await f(), /Refreshing…/); assert.ok(await page.$eval("#bfoot .rescan", b => b.disabled && b.classList.contains("on")), "one scan at a time");
  await page.evaluate(() => term.rescanned(0));
  assert.match(await f(), /Scanned 3m ago/); assert.equal(await page.$eval("#bfoot .rescan", b => b.disabled), false);
  await page.evaluate(n => term.workspaces({...window.__T, ts: n, scanned: n - 3 * 3600, scan_error: {msg: "GitLab login expired", fix: "run glab auth login, then ↻", ts: n - 60}}), now);
  assert.match(await f(), /Scanned 3h ago\s*Scan failed: GitLab login expired · run glab auth login, then ↻/);
  assert.equal(await page.$eval("#bfoot .scan", e => e.className), "scan bad", "red past 2h");
  await page.click("#bfoot .rescan"); await page.evaluate(() => term.rescanned(255));  // ssh itself failed: no scan_error.json to say so
  assert.match(await f(), /Scan failed: host unreachable/);
  await page.setViewportSize({width: 560, height: 800});  // narrow: the bar sheds the meters' detail and the scan age, never its width
  await page.waitForTimeout(100);  // the resize handler refits it
  assert.ok(await page.$eval("#bfoot", e => e.scrollWidth <= e.clientWidth), "never past its width");
  assert.deepEqual(await fitAt(200), ["tight tighter", true]);  // the needs-you count in its short words: the room the tightest step needs, measured (it's font-dependent)
  const askW = await page.$eval("#sfoot", f => { const s = getComputedStyle(f); return Math.ceil(f.querySelector(".fst.ask").getBoundingClientRect().width + parseFloat(s.paddingLeft) + parseFloat(s.paddingRight)) + 1 });
  assert.ok(askW < 200, `the needs-you count alone fits in less than the narrowest sidebar: ${askW}px`);
  assert.deepEqual(await fitAt(askW), ["tight tighter tightest", true], `narrower than any real sidebar (${askW}px)`);
  assert.deepEqual(await vis(), [["Needs you", "1 needs you"]], "the count that needs you stays, in its short words");
  assert.deepEqual(await fitAt(askW - 12), ["tight tighter tightest bare", true], "narrower still: the last step");
  assert.deepEqual(await vis(), [["Needs you", "1"]], "its hex and number, the label on hover");
  await page.evaluate(() => toggleSide()); await page.waitForTimeout(400);
  assert.equal(await page.$eval("#bfoot", e => getComputedStyle(e).display), "none", "the Pipe has no footer");
  assert.equal(await page.$eval("#sfoot", e => e.getClientRects().length), 0, "nor the sidebar's counts");
  assert.deepEqual(page._errs, []);
});

test("a sidebar count opens its workspaces as a usage meter opens its windows: repo, MR, step, who it's on and why; a row opens the workspace, ↗ its MR", async page => {
  const now = Math.floor(Date.now() / 1000), w = (name, o) => ({ade: "orca", project: "octo/greenlight", name, path: `/w/${name}`, branch: name, main: false, agent: "none", ...o});
  const trees = [  // a project's main checkout first, as dash.py sends it
    {ade: "orca", project: "octo/greenlight", name: "greenlight", path: "/w/greenlight", branch: "main", main: true, agent: "waiting"},  // a main checkout: no scan, no state, why or step
    w("sidebar", {agent: "waiting", state: "needs", why: "agent is waiting on your answer: which port?", step: "mr_open", owner: "agent",
      mr: {ref: "#51", title: "Sidebar fix", web_url: "https://example.invalid/pr/51", pipeline: "failed"}}),
    w("blocking", {state: "needs", why: "You're blocking: review requested", step: "reviewed", owner: "reviewers"}),
    w("ci-red", {state: "raised", why: "your move", step: "ci_green", owner: "me", mr: {ref: "#52", pipeline: "failed"}}),
    w("busy", {agent: "working", state: "working", why: "agent working", step: "threads", owner: "me"}),
    w("review", {state: "quiet", why: "waiting on reviewers", step: "reviewed", owner: "reviewers"}),
    w("parked", {state: "raised", parked: true, why: "your move", step: "threads", owner: "me"}),
    w("shipped", {state: "done", why: "goal reached", step: "done", owner: "done", mr: {ref: "#40", state: "merged"}}),
    w("asked", {puck: "asked", state: "quiet", why: "waiting on reviewers", step: "reviewed", owner: "reviewers"})];  // greenlight asks about it (term.asked)
  const usage = [{id: "claude", name: "Claude", state: "ok", at: now, windows: [{label: "5h", pct: 30, resets: now + 3600}]}];
  page = await boot(page.context().browser(), null, "", {trees, usage, ts: now, scanned: now - 60});
  await page.evaluate(() => term.asked(["asked"]));
  await page.evaluate(() => { $("side").style.width = "480px"; foot() });
  assert.deepEqual(await page.$$eval("#sfoot .fst", es => es.map(e => [e.tagName, e.dataset.k, e.getAttribute("aria-expanded")])),
    [["BUTTON", "needs", "false"], ["BUTTON", "raised", "false"], ["BUTTON", "working", "false"], ["BUTTON", "quiet", "false"], ["BUTTON", "done", "false"]], "every count is a button that opens a popover");
  assert.deepEqual(await page.$$eval("#sfoot .fst svg", icons => icons.map(i => i.dataset.icon)),
    ["needs", "your-move", "working", "waiting", "done"], "shape also identifies each state at narrow widths");
  await page.click("#sfoot .fst[data-k=needs]");
  assert.equal(await page.$eval("#sfoot .fst[data-k=needs]", e => e.getAttribute("aria-expanded")), "true");
  assert.equal(await page.getAttribute("#fspop .fshd svg", "data-icon"), "needs");
  const rows = () => page.$$eval("#fspop .fsrow", rs => rs.map(r => [r.dataset.ws, ...[...r.querySelector(".fsgo").childNodes].map(c => c.textContent)]));
  assert.match(await page.textContent("#fspop .fshd"), /Needs you\s*4/);
  assert.deepEqual(await rows(), [["/w/greenlight", "greenlight", "on you · octo/greenlight", "agent is waiting on your answer"],
    ["/w/sidebar", "sidebar#51", "Open PR · on you · octo/greenlight", "agent is waiting on your answer: which port?"],
    ["/w/blocking", "blocking", "Reviewed · on you · octo/greenlight", "You're blocking: review requested"],
    ["/w/asked", "asked", "Reviewed · on you · octo/greenlight", "greenlight is asking about it"]], "lifted into Needs you: the row says so, not its scan's owner; nothing reads null");
  assert.equal(await page.$eval("#fspop .fsrow[data-ws='/w/sidebar'] .fsgo", b => b.title), "Open sidebar\nOpen PR · on you · octo/greenlight\nSidebar fix\nagent is waiting on your answer: which port?",
    "its tooltip says the whole of it, the line a long repo ellipsizes too");
  const tone = await page.$eval("#sfoot .fst[data-k=needs]", e => [getComputedStyle(e).color, getComputedStyle(e).getPropertyValue("--tn").trim(), getComputedStyle(e.querySelector("svg")).color]);
  assert.ok(tone[1], "the count has its tone"); assert.equal(tone[0], tone[2], `the count's words keep its tone, as its hex: ${tone}`);
  assert.equal(await page.evaluate(() => document.activeElement.id), "fspop", "focus goes into the popover, as a meter's");
  const box = await page.evaluate(() => { const p = $("fspop").getBoundingClientRect(), c = document.querySelector("#sfoot .fst[data-k=needs]").getBoundingClientRect(); return [innerHeight - parseFloat($("fspop").style.bottom), c.top, parseFloat($("fspop").style.left), c.left] });  // its style: the opening scale moves its box
  assert.ok(box[0] <= box[1] - 7 && Math.abs(box[2] - Math.max(8, box[3])) < 1, `above its count, from its left edge: ${box}`);
  assert.deepEqual(await page.$eval("#fspop", p => p.className), "umpop fspop", "the usage popover's look");
  await page.click("#fspop .fsurl");
  assert.deepEqual((await posts(page, "url")).map(m => m.url), ["https://example.invalid/pr/51"], "↗ opens the MR");
  await page.click("#sfoot .fst[data-k=raised]");  // another count: its own list in the same popover
  assert.deepEqual(await rows(), [["/w/ci-red", "ci-red#52", "Fix CI · on you · octo/greenlight", "your move"]], "a parked workspace counts under waiting, not here");
  await page.click("#sfoot .fst[data-k=quiet]");
  assert.deepEqual(await rows(), [["/w/review", "review", "Reviewed · on reviewers · octo/greenlight", "waiting on reviewers"],
    ["/w/parked", "parked", "Threads · parked · octo/greenlight"]], "a parked row waits: not its scan's \"on you\"");
  await page.click("#sfoot .fst[data-k=working]");
  assert.deepEqual(await rows(), [["/w/busy", "busy", "Threads · on an agent, working · octo/greenlight", "agent working"]], "working: on its agent, not the scan's \"on you\"");
  await page.click("#sfoot .fst[data-k=quiet]");
  await page.click("#sfoot .fst[data-k=quiet]");
  assert.equal(await page.$("#fspop"), null, "its count again closes it");
  await page.click("#sfoot .fst[data-k=done]");
  assert.deepEqual(await rows(), [["/w/shipped", "shipped#40", "Done · octo/greenlight", "goal reached"]], "done: the step, no owner");
  await page.mouse.click(700, 300);
  assert.equal(await page.$("#fspop"), null, "a click outside closes it");
  await page.focus("#sfoot .fst[data-k=quiet]"); await page.keyboard.press("Enter");
  await page.keyboard.press("ArrowDown"); await page.keyboard.press("ArrowDown");
  assert.equal(await page.evaluate(() => document.activeElement.closest(".fsrow")?.dataset.ws), "/w/parked", "↓ walks the rows");
  await page.evaluate(t => term.workspaces(t), {trees: trees.map(x => x.name === "review" ? {...x, why: "waiting on bob"} : x), ts: now, scanned: now - 60});
  assert.equal(await page.textContent("#fspop .fsrow .fswhy"), "waiting on bob", "the list follows the trees while open");
  assert.equal(await page.evaluate(() => document.activeElement.closest(".fsrow")?.dataset.ws), "/w/parked", "and keeps the row you're on");
  await page.evaluate(() => { $("card").hidden = false });  // a sidebar row's hover card up meanwhile
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#fspop"), null, "Esc closes it, even with a hover card up");
  assert.equal(await page.$eval("#card", c => c.hidden), false, "the card is the next Esc's"); await page.evaluate(() => { $("card").hidden = true });
  assert.equal(await page.evaluate(() => document.activeElement.dataset.k), "quiet", "and gives focus back to its count");
  await page.evaluate(t => term.workspaces(t), {trees: trees.filter(x => x.name !== "shipped"), usage, ts: now, scanned: now - 60});
  assert.equal(await page.evaluate(() => document.activeElement.dataset.k), "quiet", "the counts redrawn: focus stays on its count");
  await page.keyboard.press("Enter"); assert.ok(await page.$("#fspop"));
  await page.focus("#bfoot .um[data-id=claude]"); await page.keyboard.press("Enter");
  assert.deepEqual([!!await page.$("#umpop"), !!await page.$("#fspop")], [true, false], "↵ on a usage meter: its popover takes the count's place");
  await page.focus("#sfoot .fst[data-k=quiet]"); await page.keyboard.press("Enter");
  assert.deepEqual([!!await page.$("#umpop"), !!await page.$("#fspop")], [false, true], "↵ on a count: its list takes the meter's place");
  await page.keyboard.press("Escape");
  await page.evaluate(() => find(true)); await page.click("#sfoot .fst[data-k=quiet]"); await page.keyboard.press("Escape");
  assert.deepEqual([!!await page.$("#fspop"), await page.$eval("#find", f => f.hidden)], [false, false], "with the find bar open: Esc closes the list first");
  await page.evaluate(() => find(false));
  await page.click("#sfoot .fst[data-k=quiet]"); await page.evaluate(() => cur.focus.t.focus());
  assert.equal(await page.$("#fspop"), null, "focus leaving for a terminal (a dialog, Tab) closes it");
  // Tab off the last row: the keys go nowhere (body). WebKit's Tab skips buttons (no full keyboard access), so there a blur puts them where Tab would
  const tabOffLast = () => ENGINE !== "webkit" ? page.keyboard.press("Tab") : page.evaluate(() => document.activeElement.blur());
  await page.click("#sfoot .fst[data-k=quiet]"); await page.keyboard.press("ArrowUp"); await tabOffLast();
  assert.ok(await page.$("#fspop"), "Tab off the last row: the keys are nowhere (body), the list still theirs");
  await page.evaluate(() => { $("card").hidden = false }); await page.keyboard.press("Escape");
  assert.deepEqual([!!await page.$("#fspop"), await page.$eval("#card", c => c.hidden)], [false, false], "keys nowhere: Esc is the list's before the card's");
  await page.evaluate(() => { $("card").hidden = true });
  await page.evaluate(() => find(true)); await page.click("#sfoot .fst[data-k=quiet]"); await page.keyboard.press("ArrowUp"); await tabOffLast(); await page.keyboard.press("Escape");
  assert.deepEqual([!!await page.$("#fspop"), await page.$eval("#find", f => f.hidden)], [false, false], "keys nowhere: Esc is the list's before the find bar's");
  await page.evaluate(() => find(false));
  if (ENGINE !== "webkit") {  // Tab on round the page (WebKit's Tab never reaches it)
    await page.click("#sfoot .fst[data-k=quiet]"); await page.keyboard.press("ArrowUp"); await page.keyboard.press("Tab"); await page.keyboard.press("Tab");
    assert.equal(await page.$("#fspop"), null, "Tab on round the page: focus lands outside it and it closes");
  }
  await page.evaluate(() => enterCopyMode(cur.focus)); await page.click("#sfoot .fst[data-k=quiet]"); await page.keyboard.press("ArrowDown"); await page.keyboard.press("ArrowDown");
  assert.deepEqual([await page.evaluate(() => document.activeElement.closest(".fsrow")?.dataset.ws), await page.evaluate(() => cm.on)], ["/w/parked", true], "in a terminal's copy mode the list keeps its keys");
  await page.keyboard.press("Escape");
  assert.deepEqual([!!await page.$("#fspop"), await page.evaluate(() => cm.on)], [false, true], "its Esc closes the list, not copy mode");
  await page.click("#sfoot .fst[data-k=quiet]"); await page.keyboard.press("ArrowUp"); await tabOffLast(); await page.keyboard.press("Escape");
  assert.deepEqual([!!await page.$("#fspop"), await page.evaluate(() => cm.on)], [false, true], "keys nowhere: the same");
  await page.evaluate(() => exitCopyMode());
  await page.evaluate(() => new Promise(r => cur.focus.t.write("\x1b[2J\x1b[Hhello world foo\r\n", r)));
  await page.evaluate(() => enterCopyMode(cur.focus));
  for (const k of ["0", "v", "l", "l", "l", "l"]) await page.keyboard.press(k);
  await page.click("#sfoot .fst[data-k=quiet]"); await page.keyboard.press("Escape"); await page.keyboard.press("y");
  assert.equal((await posts(page, "copy")).pop()?.text, "hello", "a copy-mode selection survives a count's list: y copies it, not the line");
  await page.evaluate(() => enterCopyMode(cur.focus)); for (const k of ["0", "v", "l", "l"]) await page.keyboard.press(k);
  await page.click("#sfoot .fst[data-k=quiet]"); await page.click("#sfoot .fst[data-k=quiet]"); await page.waitForTimeout(50);  // its count's click closes it
  await page.evaluate(() => cur.focus.t.focus()); await page.keyboard.press("y");
  assert.equal((await posts(page, "copy")).pop()?.text, "hel", "closed by its count's click: the selection still");
  await page.evaluate(() => new Promise(r => cur.focus.t.write([...Array(200)].map((_, i) => `line ${i}`).join("\r\n") + "\r\n", r)));
  await page.evaluate(() => enterCopyMode(cur.focus)); await page.click("#sfoot .fst[data-k=quiet]");
  const back = await page.evaluate(() => { cur.focus.t.scrollToLine(40); return Math.floor(cur.focus.t.viewportY) });
  await page.keyboard.press("Escape");
  assert.deepEqual([back > 0, await page.evaluate(() => Math.floor(cur.focus.t.viewportY))], [true, back], "closing the list leaves a scrolled-back view where it is");
  await page.evaluate(() => exitCopyMode());
  await page.click("#sfoot .fst[data-k=needs]");
  await page.click("#fspop .fsrow[data-ws='/w/sidebar'] .fsgo");
  assert.equal(await page.$("#fspop"), null, "a row opens its workspace and closes the list");
  assert.equal(await page.evaluate(() => curWs), "/w/sidebar");
  await page.evaluate(t => term.workspaces(t), {trees, usage, ts: now, scanned: now - 60});
  await page.click("#sfoot .fst[data-k=done]");
  await page.evaluate(() => toggleSide()); await page.waitForTimeout(450);
  assert.equal(await page.$("#fspop"), null, "the Pipe closes it");
  await page.evaluate(() => toggleSide()); await page.waitForTimeout(450);
  await page.click("#sfoot .fst[data-k=done]");
  await page.evaluate(t => term.workspaces(t), {trees: trees.filter(x => x.state !== "done"), ts: now, scanned: now - 60});
  assert.equal(await page.$("#fspop"), null, "its state emptied: it closes");
});

test("the sidebar's counts never cut one off, and a failed scan's long reason gives up its room before any usage meter does", async page => {
  const now = Math.floor(Date.now() / 1000), ws = (name, state, n = 1) => [...Array(n)].map((_, i) => ({ade: "cmux", project: "octo/greenlight", name: `${name}${i}`,
    path: `/w/${name}${i}`, branch: `${name}${i}`, main: false, agent: "none", state}));
  const asks = [...ws("needs", "needs", 12), ...ws("crashed", "crashed", 10), ...ws("raised", "raised", 10)], rest = [...ws("working", "working"), ...ws("quiet", "quiet"), ...ws("done", "done")];
  page = await boot(page.context().browser(), null, "", {trees: [...asks, ...rest], ts: now, scanned: now - 60});
  const at = w => page.evaluate(w => { $("side").style.width = w + "px"; foot();
    const f = $("sfoot"), r = f.getBoundingClientRect(), pad = parseFloat(getComputedStyle(f).paddingRight);
    return {cls: f.className, fits: f.scrollWidth <= f.clientWidth,
      shown: [...f.querySelectorAll(".fst")].filter(e => e.offsetParent).map(e => [e.title, e.innerText.replace(/\s+/g, " ").trim(), e.getBoundingClientRect().right <= r.right - pad + .5])} }, w);
  for (const w of [264, 200]) {  // the default sidebar and the narrowest one a drag can make
    const {cls, fits, shown} = await at(w);
    assert.ok(fits, `${w}px: no count past the sidebar's edge (${cls})`);
    assert.deepEqual(shown.map(([t]) => t), ["Needs you", "Crashed", "Your move"], `${w}px: every count that needs you stays (${cls})`);
    assert.ok(shown.every(([, , whole]) => whole), `${w}px: none of them cut: ${JSON.stringify(shown)}`);
    if (w === 200) assert.deepEqual([cls, shown.map(([, t]) => t)], ["tight tighter tightest bare", ["12", "10", "10"]], "the last step: their hex and number, the label in the tooltip");
  }
  await page.evaluate(t => term.workspaces(t), {trees: asks.slice(0, 2), ts: now, scanned: now - 60});
  assert.deepEqual((await at(264)).shown.map(([, t]) => t), ["2 need you"], "two of them need you");
  await page.evaluate(t => term.workspaces(t), {trees: asks.slice(0, 1), ts: now, scanned: now - 60});
  const one = await at(264); assert.deepEqual(one.shown.map(([, t]) => t), ["1 needs you"], `one count: its full words come back: ${JSON.stringify(one)}`);
  const usage = [{id: "claude", name: "Claude", state: "ok", at: now, windows: [{label: "5h", pct: 81, resets: now + 3600}]},
    {id: "codex", name: "Codex", state: "ok", at: now, windows: [{label: "Week", pct: 40, resets: now + 86400}]},
    {id: "opencode", name: "OpenCode", state: "na", note: "no usage API"}, {id: "pi", name: "Pi", state: "failed", note: "signed out or the token expired"}];
  const scan_error = {msg: "GitLab answered 502 Bad Gateway three times in a row while listing merge requests", fix: "check the GitLab status page, then ↻", ts: now - 60};
  await page.evaluate(t => term.workspaces(t), {trees: asks.slice(0, 1), ts: now, scanned: now - 60, usage, scan_error});
  const bar = (w, side, stale) => page.evaluate(([w, side, stale]) => {
    $("side").style.width = side + "px"; scanFoot.at = Date.now() - (stale ? 12 * 60e3 : 0); foot();  // stale: "Last update 12m ago", wider than "Live"
    const f = $("bfoot"), u = f.querySelector(".ums"), e = f.querySelector(".scanerr"), t = document.createElement("span");
    t.className = "scanerr"; t.style.cssText = "position:absolute;min-width:0"; t.textContent = "Scan failed…"; f.append(t); const floor = t.scrollWidth; t.remove();
    return {w, side, stale, cls: f.className, fits: f.scrollWidth <= f.clientWidth, meters: !!u.getClientRects().length && u.scrollWidth <= u.clientWidth, hidden: !u.getClientRects().length, err: e.clientWidth, min: parseFloat(getComputedStyle(e).minWidth) || 0, cut: e.scrollWidth > e.clientWidth, floor} }, [w, side, stale]);
  for (const [w, side, stale] of [[1100, 264], [900, 264], [800, 264], [700, 264], [560, 264], [480, 264], [480, 264, true], [560, 400], [480, 320], [480, 360]]) {
    await page.setViewportSize({width: w, height: 800});
    const b = await bar(w, side, stale), at = JSON.stringify(b);
    assert.ok(b.fits, `the bar inside its width: ${at}`);
    if (!b.cls.includes("bare")) {
      assert.ok(b.err >= b.floor - 1, `"Scan failed…" shows until the bar has nothing else to give: ${at}`);
      assert.ok(!b.hidden, `the meters stay until the last step: ${at}`);
      if (!b.meters) assert.ok(b.cut && b.err <= b.min + 1, `a meter is cut only once the reason is down to its floor: ${at}`);
    } else assert.ok(b.err >= 16 && b.hidden, `then the meters go, and the reason keeps what is left (at least a letter and the ellipsis): ${at}`);
    if (w >= 800) assert.ok(b.meters, `every meter whole while there's room: ${at}`);
  }
  assert.ok(!(await bar(480, 264)).cls.includes("bare") && (await bar(480, 360)).cls.includes("bare"), "bare only where the floor can't fit");
  assert.deepEqual(page._errs, []);
});

test("a terminal out of sight stops drawing; clicked back, its first frame draws what came meanwhile (a split tab, a zoomed one, a closed pane)", async page => {
  page = await boot(page.context().browser());
  await page.click("#tree .ws:has-text('sidebar')"); await page.keyboard.press("Meta+d"); await page.waitForTimeout(150);  // a split tab
  await page.keyboard.press("Meta+t"); await page.waitForTimeout(300);  // ⌘T: a new tab; the split one goes out of sight
  const loops = () => page.evaluate(() => [...panes.values()].map(p => ({id: p.id, hidden: p.tab.r.hidden, loop: !!p.t.renderLoopActive})));
  const inSightOnly = s => s.every(p => p.loop === !p.hidden);
  let s = await loops(); const split = await page.evaluate(() => paneOf(tabs.find(x => paneOf(x).length === 2)).map(p => p.id));
  assert.equal(s.filter(p => p.hidden && split.includes(p.id)).length, 2, "both split panes are out of sight: " + JSON.stringify(s));
  assert.ok(inSightOnly(s), "only the tab in sight draws: " + JSON.stringify(s));
  // a probe: output reaches the given panes (default: the current tab's others), then their canvases are sampled in the first frame
  // after the next `ev` (a real key or click; the shortcut's key, not its modifiers), or after __snap() for a change the app makes
  await page.evaluate(() => {
    const cv = p => p.box.querySelector("canvas").toDataURL(), mods = ["Meta", "Shift", "Control", "Alt"];
    window.__arm = (ids, ev) => {
      const ps = (ids || paneOf(cur).filter(p => p !== cur.focus).map(p => p.id)).map(id => panes.get(id)), before = ps.map(cv);
      ps.forEach(p => term.feed(p.id, btoa(("meanwhile " + Math.random() + "\r\n").repeat(3))));
      window.__first = null; window.__same = () => ps.every((p, i) => cv(p) === before[i]);
      window.__snap = () => requestAnimationFrame(() => { window.__first = ps.map((p, i) => ({loop: !!p.t.renderLoopActive, drawn: cv(p) !== before[i]})) });
      const on = e => { if (mods.includes(e.key)) return; removeEventListener(ev, on, true); __snap() };
      if (ev) addEventListener(ev, on, true);
    };
  });
  const firstFrame = async (trigger, {ids, ev = "keydown"} = {}) => {
    await page.evaluate(([ids, ev]) => __arm(ids, ev), [ids, ev]);
    await trigger(); await page.waitForFunction(() => window.__first);
    return page.evaluate(() => window.__first);
  };
  const key = k => () => page.keyboard.press(k), focused = () => page.evaluate(() => cur.focus.id);
  const drew = n => Array(n).fill({loop: true, drawn: true});
  // clicked back: the first frame after the click draws both split panes' new output, and nothing was drawn out of sight before it
  assert.deepEqual(await firstFrame(async () => {
    await page.waitForTimeout(150);
    assert.ok(await page.evaluate(() => __same()), "nothing drawn out of sight");
    await page.click("#tabs .tab:has-text('2 panes')");
  }, {ids: split, ev: "click"}), drew(2), "the first frame after the click draws both panes' new output");
  await page.waitForTimeout(150); s = await loops();
  assert.ok(inSightOnly(s), "the tab left behind stops drawing: " + JSON.stringify(s));
  // ⌘⇧↵ zooms the focused pane: the other is out of sight and stops there and then, in the first frame, not a frame later
  assert.deepEqual((await firstFrame(key("Meta+Shift+Enter"))).map(x => x.loop), [false], "zoomed in place: the pane out of sight stops in the first frame");
  s = await loops(); assert.deepEqual(s.filter(p => p.loop).map(p => p.id), [await focused()], "zoomed in place: only the focused pane draws: " + JSON.stringify(s));
  // a pane back in sight with no tab switch draws what came meanwhile in its first frame: ⌘] moves the focus under zoom
  assert.deepEqual(await firstFrame(key("Meta+]")), drew(1), "⌘] under zoom: the pane brought into sight draws in its first frame");
  s = await loops(); assert.deepEqual(s.filter(p => p.loop).map(p => p.id), [await focused()], "⌘] under zoom: the pane it left stops: " + JSON.stringify(s));
  // coming back to the zoomed tab must not start its other pane (no observer change would stop it)
  await page.keyboard.press("Meta+Shift+]"); await page.waitForTimeout(150); await page.keyboard.press("Meta+Shift+["); await page.waitForTimeout(150);
  s = await loops(); assert.deepEqual(s.filter(p => p.loop).map(p => p.id), [await focused()], "zoomed, back on the tab: only its focused pane draws: " + JSON.stringify(s));
  // a banner clicked mid-rename (the app's term.showPane) moves the focus under zoom while render() is held: the pane it shows is
  // the one that draws, never a hidden one while the pane in sight sits stopped; and the rename it ends keeps no other pane's title
  await page.evaluate(() => paneOf(cur).forEach(p => term.feed(p.id, btoa(`\x1b]2;title-${p.id}\x07`)))); await page.waitForTimeout(100);
  await page.dblclick("#tabs .tab:has-text('2 panes')"); await page.waitForTimeout(100);
  assert.ok(await page.evaluate(() => Boolean(editing) && document.activeElement?.tagName === "INPUT"), "the tab's rename is open");
  const other = await page.evaluate(() => paneOf(cur).find(p => p !== cur.focus).id);
  const sight = () => page.evaluate(() => paneOf(cur).map(p => ({id: p.id, seen: p.box.getClientRects().length > 0, loop: !!p.t.renderLoopActive})));
  await page.evaluate(id => term.showPane(id), other);
  s = await sight(); assert.ok(s.every(p => p.loop === p.seen) && s.find(p => p.id === other).seen, "a banner mid-rename: the pane it shows is in sight and draws: " + JSON.stringify(s));
  await page.waitForTimeout(150);
  assert.deepEqual(await page.evaluate(() => [Boolean(editing), cur.name, cur.manual]), [false, "", false], "the rename the banner ended, untouched, names nothing");
  s = await sight(); assert.ok(s.every(p => p.loop === p.seen) && s.filter(p => p.seen).length === 1, "after the rename: one pane in sight, drawing: " + JSON.stringify(s));
  // ⌘⇧↵ again unzooms: the other pane draws in its first frame
  assert.deepEqual(await firstFrame(key("Meta+Shift+Enter")), drew(1), "unzoomed: the other pane draws in its first frame");
  await page.waitForTimeout(150);
  s = await loops(); assert.ok(inSightOnly(s) && split.every(id => s.find(p => p.id === id).loop), "unzoomed, both draw again: " + JSON.stringify(s));
  // key repeats piled into one task (a busy main thread): the tab passed through is shown and hidden before any frame, and stops
  await page.evaluate(() => { for (let i = 0; i < 2; i++) document.activeElement.dispatchEvent(new KeyboardEvent("keydown", {key: "}", code: "BracketRight", metaKey: true, shiftKey: true, bubbles: true, cancelable: true})) });
  await page.waitForTimeout(150);
  s = await loops(); assert.ok(inSightOnly(s), "two switches in one task: only the tab in sight draws: " + JSON.stringify(s));
  // close the zoomed pane by its ×: nothing throws, and the other fills the tab and draws in its first frame
  await page.click("#tabs .tab:has-text('2 panes')"); await page.waitForTimeout(150);
  await page.keyboard.press("Meta+Shift+Enter"); await page.waitForTimeout(150);
  const gone = await focused();
  assert.deepEqual(await firstFrame(() => page.click(".pane.on .ph button[aria-label='Close pane']"), {ev: "click"}), drew(1), "closed under zoom: the pane left draws in its first frame");
  assert.equal(await page.evaluate(id => panes.has(id), gone), false);
  await page.keyboard.press("Meta+Shift+]"); await page.waitForTimeout(150); await page.keyboard.press("Meta+Shift+["); await page.waitForTimeout(150);  // away and back
  s = await loops();
  assert.ok(inSightOnly(s) && s.filter(p => !p.hidden).length === 1, "one pane left in sight, drawing: " + JSON.stringify(s));
  // ⌘D while zoomed ends the zoom: the pane it hid draws in its first frame
  await page.keyboard.press("Meta+d"); await page.waitForTimeout(150); await page.keyboard.press("Meta+Shift+Enter"); await page.waitForTimeout(150);
  assert.deepEqual(await firstFrame(key("Meta+d")), drew(1), "split under zoom: the pane it hid draws in its first frame");
  await page.waitForTimeout(150); s = await loops();
  assert.ok(inSightOnly(s) && s.filter(p => !p.hidden).length === 3, "three panes in sight, all drawing: " + JSON.stringify(s));
  // the app's split (an agent's pane event) into a zoomed tab ends the zoom without moving the focus: the panes it hid draw in its first frame
  await page.keyboard.press("Meta+Shift+Enter"); await page.waitForTimeout(150);
  assert.deepEqual(await firstFrame(() => page.evaluate(t => { term.workspaces({...t, pane_events: [{op: "split", target: cur.focus.session, session: "mc-zoomsplit", direction: "right", ts: Date.now()}]}); __snap() }, TREES), {ev: null}),
    drew(2), "the app's split under zoom: the panes it hid draw in its first frame");
  assert.deepEqual(page._errs, []);
});

test("⌘W, ⌘Q, ⌘M… reach the app's menu: the terminal doesn't swallow them", async page => {
  page = await boot(page.context().browser()); await page.evaluate(() => newTab()); await page.waitForTimeout(200);
  const eat = await page.evaluate(() => ["w", "q", "m", ","].filter(k => { const e = new KeyboardEvent("keydown", {key: k, code: k === "," ? "Comma" : "Key" + k.toUpperCase(), metaKey: true, bubbles: true, cancelable: true});
    document.activeElement.dispatchEvent(e); return e.defaultPrevented }));
  assert.deepEqual(eat, []); assert.deepEqual(page._errs, []);
});

test("a new tab or split starts in the active pane's folder: every way of making one names that pane's session (from); another workspace, an agent or a reconnect doesn't", async page => {
  page = await boot(page.context().browser());
  const open = async () => (await posts(page, "open")).pop(), focused = () => page.evaluate(() => cur.focus.session);
  const made = async (how, go) => { const was = await focused(), n = (await posts(page, "open")).length; await go(); await page.waitForTimeout(150);
    const o = await open(); assert.equal((await posts(page, "open")).length, n + 1, how + ": one pane opened");
    assert.equal(o.from, was, how + ": starts where the pane it came from is"); assert.equal(o.ws, "/w/fix-login", how); assert.notEqual(o.session, was, how); return o };
  await page.click('#tree .ws:has-text("fix-login")'); await page.waitForTimeout(150);
  assert.equal((await open()).from, undefined, "the workspace's first tab: no pane to start from");
  await made("⌘T", () => page.keyboard.press("Meta+t"));
  await made("⌘D", () => page.keyboard.press("Meta+d"));
  await made("⌘⇧D", () => page.keyboard.press("Meta+Shift+d"));
  await made("the strip's +", () => page.click("#newtab"));
  await made("the toolbar's split", () => page.click('#tools [title="Split right  ⌘D"]'));
  await made("a pane head's split down", () => page.click('.pane.on .ph [title="Split down  ⌘⇧D"]:visible'));
  await made("the tab menu's Split right", async () => { await page.click("#tabs .tab.on", {button: "right"}); await page.click("#menu button:has-text('Split right')") });
  await made("the workspace card's Terminal", async () => { await page.click("#tree .ws:has-text('fix-login')", {button: "right"}); await page.click("#card button:has-text('Terminal')") });
  const paletteAction = async title => { await page.keyboard.press("Meta+j"); await page.fill("#pq", ">" + title); await page.keyboard.press("Enter") };
  for (const title of ["New tab", "New set of tabs in this workspace", "Split right", "Split down"])
    await made("the palette's " + title, () => paletteAction(title));
  const first = await page.evaluate(() => paneOf(cur)[0].session);
  const r = await page.evaluate(() => paneOf(cur)[0].box.querySelector(".t").getBoundingClientRect().toJSON());
  await page.mouse.click(r.x + r.width / 2, r.y + r.height / 2); assert.equal(await focused(), first, "a click focuses another pane");
  const o = await made("a split of the pane you clicked", () => page.keyboard.press("Meta+d"));
  // a reconnect attaches its own session: no from again
  await page.evaluate(id => term.exited(id, 255), o.id); await page.evaluate(() => cur.focus.t.input("x", true)); await page.waitForTimeout(100);
  const again = (await posts(page, "open")).filter(m => m.id === o.id).pop(); assert.equal(again.from, undefined, "a reconnect: no from");
  // another workspace's tab starts in its own folder, even with a pane open here
  await page.keyboard.press("Meta+j"); await page.fill("#pq", "widgets"); await page.keyboard.press("Enter"); await page.waitForTimeout(150);
  let x = await open(); assert.equal(x.ws, "/w/widgets"); assert.equal(x.from, undefined, "another workspace: its own folder");
  await page.evaluate(() => newTab(curWs, "claude")); x = await open(); assert.equal(x.from, undefined, "an agent's command starts at the workspace's folder");
  assert.deepEqual(page._errs, []);
});

test("a workspace's + starts its own set of tabs; ⌘T adds to the set you're in; the layout keeps the sets", async page => {
  page = await boot(page.context().browser());
  const plus = () => page.evaluate(() => [...document.querySelectorAll(".ws")].find(r => r._ws === "/w/fix-login").querySelector('[title="New set of tabs here"]').click());
  await plus(); await page.keyboard.press("Meta+t"); assert.equal(await strip(page), 2, "⌘T joins the set");
  await plus(); assert.equal(await strip(page), 1, "+ starts a new set: the strip shows just it");
  assert.equal(await page.$$eval(".tm.ns", r => r.length), 1, "the sidebar marks where a set starts");
  const st = await lastSave(page), sets = st.tabs.filter(t => t.ws === "/w/fix-login").map(t => t.set);
  assert.equal(sets.length, 3); assert.equal(new Set(sets).size, 2);
  const again = await boot(page.context().browser(), st);
  await again.evaluate(() => show(tabs.find(t => t.ws === "/w/fix-login"))); assert.equal(await strip(again), 2, "restored: still two sets");
  await again.close(); await page.close();
});

test("the Basement's footer: the usage meters and their popover; the Pipe has none, and with no agent reporting only the status shows", async page => {
  page = await boot(page.context().browser());
  const now = Math.floor(Date.now() / 1000);
  const usage = [{id: "claude", name: "Claude", state: "ok", at: now, windows: [{label: "5h", pct: 81, resets: now + 3600}, {label: "Week", pct: 40, resets: now + 86400 * 2}]},
    {id: "codex", name: "Codex", state: "ok", at: now, windows: [{label: "Week", pct: 100, resets: now + 86400}]},
    {id: "opencode", name: "OpenCode", state: "na", note: "no usage API"}, {id: "pi", name: "Pi", state: "failed", note: "signed out or the token expired"}];
  assert.equal(await page.$$eval("#bfoot .um", m => m.length), 0, "nothing reported yet: no meters");
  assert.match(await page.textContent("#bfoot"), /^Live/, "the footer's status shows without them");
  await page.evaluate(t => term.workspaces(t), {...TREES, usage});
  const m = () => page.$$eval("#bfoot .um", bs => bs.map(b => [b.dataset.id, b.textContent, b.querySelector(".ubar")?.dataset.tone || ""]));
  assert.deepEqual(await m(), [["claude", "81%1h 0m", "near"], ["codex", "100%1d 0h", "full"], ["opencode", "n/a", ""], ["pi", "Refresh failed", ""]]);
  assert.equal(await page.$eval("#bfoot", f => getComputedStyle(f).display), "flex");
  const stage = await page.$eval("#stage", s => s.getBoundingClientRect().bottom), foot = await page.$eval("#bfoot", f => f.getBoundingClientRect());
  assert.ok(Math.abs(stage - foot.top) < 1 && foot.height === 28, "under the terminals, 28 tall");
  const order = await page.$eval("#bfoot", f => [...f.children].map(c => c.classList[0]));
  assert.deepEqual([order[0], order.at(-1)], ["live", "ums"], "as in Center: Live first, the meters last");
  const ums = await page.$eval("#bfoot .ums", u => u.getBoundingClientRect().right), pad = await page.$eval("#bfoot", f => f.getBoundingClientRect().right - parseFloat(getComputedStyle(f).paddingRight));
  assert.ok(Math.abs(ums - pad) < 1, `the meters sit at the right end: ${ums} vs ${pad}`);
  await page.click("#bfoot .um[data-id=claude]");
  assert.deepEqual(await page.$$eval("#umpop .urow", rs => rs.map(r => r.dataset.id)), ["claude"], "claude meter shows only claude");
  assert.deepEqual(await page.$$eval("#umpop .urow[data-id=claude] .uwin .ul", l => l.map(x => x.textContent)), ["5h", "Week"]);
  await page.click("#bfoot .um[data-id=pi]");
  assert.deepEqual(await page.$$eval("#umpop .urow", rs => rs.map(r => r.dataset.id)), ["pi"], "pi meter switches popover to only pi");
  assert.match(await page.textContent("#umpop .urow[data-id=pi] .unote"), /signed out/);
  await page.keyboard.press("Escape"); assert.equal(await page.$("#umpop"), null);
  await page.click("#bfoot .um[data-id=claude]");
  await page.click("#shead [aria-label='Customize look']");
  assert.equal(await page.$("#umpop"), null, "clicking a stopPropagation toolbar button dismisses #umpop");
  await page.keyboard.press("Escape");
  await page.click("#bfoot .um[data-id=claude]");
  await page.evaluate(() => toggleSide()); await page.waitForTimeout(450);
  assert.equal(await page.$("#umpop"), null, "switching to the Pipe closes an open popover");
  assert.equal(await page.$eval("#bfoot", f => getComputedStyle(f).display), "none", "the Pipe: no footer");
  await page.evaluate(() => toggleSide()); await page.waitForTimeout(450);
  await page.setViewportSize({width: 420, height: 800});
  await page.evaluate(t => term.workspaces(t), {...TREES, usage});
  assert.equal(await page.$eval("#bfoot", f => f.classList.contains("tight")), true, "narrow Basement footer activates tight mode");
  await page.click("#bfoot .um[data-id=claude]");
  await page.setViewportSize({width: 300, height: 800});
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
  const nbox = await page.$eval("#umpop", p => ({left: p.offsetLeft, right: p.offsetLeft + p.offsetWidth, vw: innerWidth}));  // its resting box: the entrance scales it from its meter, at the right end now
  assert.ok(nbox.left >= 8 && nbox.right <= nbox.vw - 7, `Basement popover clamps on resize: ${JSON.stringify(nbox)}`);
  await page.keyboard.press("Escape");
  await page.focus("#bfoot .um[data-id=codex]");
  await page.evaluate(t => term.workspaces(t), {...TREES, usage});
  assert.equal(await page.evaluate(() => document.activeElement?.dataset.id), "codex", "Basement footer rebuild keeps focus on meter");
  await page.setViewportSize({width: 1200, height: 800});
  await page.evaluate(t => term.workspaces(t), TREES);
  assert.equal(await page.$$eval("#bfoot .um", m => m.length), 0, "no agent reports any more: the meters go, the status stays");
  assert.match(await page.textContent("#bfoot"), /^Live/);
  assert.deepEqual(page._errs, []); await page.close();
});

test("the Basement shows separate subscription resets in one provider popover", async page => {
  page = await boot(page.context().browser());
  const now = Math.floor(Date.now() / 1000);
  const usage = [{id: "codex", name: "Codex", state: "ok", subscriptions: [
    {id: "a", provider: "codex", label: "Work", name: "Codex", state: "ok", at: now,
     windows: [{label: "5h", pct: 100, resets: now + 3600}]},
    {id: "b", provider: "codex", label: "Personal", name: "Codex", state: "ok", at: now,
     windows: [{label: "5h", pct: 23, resets: now + 7200}]},
  ]}];
  await page.evaluate(t => term.workspaces(t), {...TREES, usage});
  await page.click("#bfoot .um[data-id=codex]");
  assert.deepEqual(await page.$$eval("#umpop .urow", rows => rows.map(r => [r.dataset.id, r.querySelector(".urh b").textContent])),
    [["a", "Work"], ["b", "Personal"]]);
  assert.deepEqual(await page.$$eval("#umpop .urow .upct", rows => rows.map(r => r.textContent)), ["100%", "23%"]);
  assert.equal(await page.$$eval("#umpop .ureset-btn", b => b.length), 0, "hidden when reset support is absent");
  assert.deepEqual(page._errs, []); await page.close();
});

test("the Basement usage pop-up confirms, executes, and refreshes a supported subscription reset", async page => {
  page = await boot(page.context().browser());
  const now = Math.floor(Date.now() / 1000);
  const usage = [{id: "codex", name: "Codex", state: "ok", _host: "local", subscriptions: [
    {id: "a", provider: "codex", label: "Work", name: "Codex", state: "ok", plan: "ChatGPT Pro", at: now, _host: "local",
     windows: [{label: "5h", pct: 100, resets: now + 1800}],
     reset: {supported: true, available: 1, credit_id: "cred-a",
             cost: "Uses 1 of 1 available reset credit (free, cannot be undone).",
             effect: "Resets eligible Codex usage windows for this subscription."}},
    {id: "b", provider: "codex", label: "Personal", name: "Codex", state: "ok", at: now, _host: "local",
     windows: [{label: "5h", pct: 23, resets: now + 7200}]},
  ]}];
  await page.evaluate(t => term.workspaces(t), {...TREES, usage});
  await page.click("#bfoot .um[data-id=codex]");
  assert.equal(await page.$$eval("#umpop .urow[data-id=a] .ureset-btn", b => b.length), 1);
  assert.equal(await page.$$eval("#umpop .urow[data-id=b] .ureset-btn", b => b.length), 0);
  await page.click("#umpop .urow[data-id=a] .ureset-btn");
  assert.match(await page.textContent("#umpop .uconfirm"), /Subscription: Work \(ChatGPT Pro\)/);
  await page.click("#umpop .ucancel-btn");
  assert.deepEqual(await posts(page, "usageReset"), [], "cancel sends no reset");
  await page.click("#umpop .urow[data-id=a] .ureset-btn");
  await page.click("#umpop .uconfirm-btn");
  assert.equal(await page.$eval("#umpop .uconfirm-btn svg[data-icon=working]", el => getComputedStyle(el).animationName), "spin", "busy spinner must animate in Basement");
  const sent = await posts(page, "usageReset");
  assert.equal(sent.length, 1);
  assert.equal(sent[0].provider, "codex");
  assert.equal(sent[0].subscription, "a");
  assert.equal(sent[0].host, "local");
  // Closing pop-up while reset is in flight preserves unread feedback until viewed
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#umpop"), null);
  const updated = [{id: "codex", name: "Codex", state: "ok", _host: "local", subscriptions: [
    {id: "a", provider: "codex", label: "Work", name: "Codex", state: "ok", plan: "ChatGPT Pro", at: now + 5, _host: "local",
     windows: [{label: "5h", pct: 0, resets: now + 18000}]},
    usage[0].subscriptions[1],
  ]}];
  await page.evaluate(u => term.usageResetResult({ok: true, status: "reset", provider: "codex", subscription: "a",
    message: "Usage reset confirmed and refreshed.", usage: u}), updated);
  await page.click("#bfoot .um[data-id=codex]");
  assert.deepEqual(await page.$$eval("#umpop .urow .upct", rows => rows.map(r => r.textContent)), ["0%", "23%"]);
  assert.match(await page.textContent("#umpop .urow[data-id=a] .uresult.ok"), /Usage reset confirmed/);
  assert.deepEqual(page._errs, []); await page.close();
});

test("this Mac shows by its hostname; Rename tells the app, and the app's answer renames it", async page => {
  page = await boot(page.context().browser(), null, "?localname=cb-mbp");
  const names = () => page.$$eval("#tree .hchip, #tree .hc .ws .wn", e => e.map(x => x.textContent));
  assert.ok((await names()).includes("cb-mbp"), "the hostname, not Local");
  await page.evaluate(() => renameLocal()); await page.fill("#dlg input", "  studio "); await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "localName")).pop(), {cmd: "localName", name: "studio"});
  await page.evaluate(() => term.localName("studio")); assert.ok((await names()).includes("studio"));
  await page.close();
});

test("the sidebar starts hidden (the Pipe); ⌘B opens it (the Basement) and tells the app", async page => {
  page = await boot(page.context().browser(), null, "?nosidebar");
  assert.ok(await page.evaluate(() => document.body.classList.contains("noside")) === false, "boot opened it");
  assert.deepEqual((await posts(page, "side")).pop(), {cmd: "side", open: true});
  await page.keyboard.press("Meta+b"); assert.deepEqual((await posts(page, "side")).pop(), {cmd: "side", open: false});
  const sliding = () => page.evaluate(() => document.body.classList.contains("sliding"));
  assert.equal(await sliding(), true, "it slides out (the 0.32 s drawer by default)"); assert.equal(await page.$eval("#side", e => getComputedStyle(e).display), "flex", "still showing mid-slide");
  await page.waitForTimeout(400); assert.equal(await sliding(), false, "and the slide cleans up");
  assert.equal(await page.$eval("#side", e => getComputedStyle(e).display), "none");
  await page.evaluate(() => term.slide(0)); await page.evaluate(() => toggleSide());
  assert.equal(await sliding(), false, "0 in Settings: no slide, it just appears"); await page.evaluate(() => toggleSide());
  const side = () => page.evaluate(() => !document.body.classList.contains("noside"));
  await page.evaluate(() => term.opens("pipe")); assert.equal(await side(), false, "Windows open to Pipe");
  await page.evaluate(() => term.opens("basement")); assert.equal(await side(), true, "Windows open to Basement");
  await page.evaluate(() => term.opens("basement")); assert.equal(await side(), true, "and stays");
  await page.close();
});

test("no saved layout: one Local shell, on its own tmux session", async page => {
  const [o] = await posts(page, "open");
  assert.match(o.session, /^mc-[\w-]+$/); assert.equal(o.ws, "");
  assert.equal(await strip(page), 1);
});

test("the sidebar: Hosts, then status sections → projects → workspaces; Done starts shut", async page => {
  const rows = () => page.$$eval("#tree .ws, #tree .grp", d => d.map(x => x.className.replace(/ (on|main|shut)/g, "").split(" ").slice(0, 2).join(".") + ":" + x.textContent));
  let r = await rows();
  assert.equal(r[0], "grp.sec:Hosts1"); assert.match(r[1], /^ws:Local/);
  assert.deepEqual(r.filter(x => x.startsWith("grp")).map(x => x.replace(/\d+$/, "")),
    ["grp.sec:Hosts", "grp.sec:Workspaces", "grp.prj:octo/greenlight", "grp.prj:acme/widgets", "grp.sec:Waiting on others", "grp.prj:octo/greenlight", "grp.sec:Done"], "needs-you first; Done shows a count");
  assert.ok(r.indexOf("grp.sec:Waiting on others") < r.findIndex(x => x.startsWith("ws:review")), r.join(" | "));
  assert.ok(r.some(x => x.startsWith("ws:fix-login") && x.includes("Orca")), r.join(" | "));
  assert.ok(!r.some(x => x.startsWith("ws:shipped")), "Done is shut");
  assert.ok(r.some(x => x.startsWith("ws:review") && x.includes("bob")), "a waiting row says who it waits on: " + r.join(" | "));
  assert.deepEqual(await page.$$eval("#tree .box", b => b.map(x => x.className)), ["box s-host", "box s-ws", "box s-quiet", "box s-done shut"]);
  await page.click("#tree .grp.sec:has-text('Done')");
  r = await rows();
  assert.ok(r.some(x => x.startsWith("ws:shipped")), r.join(" | "));
  assert.ok((await lastSave(page)).shut.includes("§done"), "opening Done is remembered");
  await page.click("#tree .grp.sec:has-text('Workspaces')");
  assert.ok(!(await rows()).some(x => x.startsWith("ws:sidebar")), "a section collapses");
});

test("hosts: live hosts are cards, idle ones chips, most used first; × and Close all close shells", async page => {
  page = await boot(page.context().browser(), null, "?host=devbox&hosts=" + encodeURIComponent(JSON.stringify(["mini", "devbox"])));
  const view = () => page.evaluate(() => ({cards: [...document.querySelectorAll("#tree .s-host .hc .ws .wn")].map(x => x.textContent),
    chips: [...document.querySelectorAll("#tree .s-host .hchip")].map(x => x.textContent)}));
  assert.deepEqual(await view(), {cards: ["devbox"], chips: ["Local", "mini"]});
  await page.click("#tree .hchip:has-text('mini')");
  const o = (await posts(page, "open")).pop();
  assert.equal(o.ws, "@mini");
  assert.deepEqual(await view(), {cards: ["devbox", "mini"], chips: ["Local"]}, "a tie keeps the config order");
  for (const r of await page.$$("#tree .ws")) {  // hover controls (+, Close all, ⋯) appear without growing the row
    const h = (await r.boundingBox()).height; await r.hover();
    assert.equal((await r.boundingBox()).height, h, await r.textContent());
  }
  await page.hover("#tree .hc .ws:has-text('mini')"); await page.click("#tree .hc .ws:has-text('mini') .ib");
  assert.deepEqual((await view()).cards, ["mini", "devbox"], "two shells opened on mini: it sorts first");
  assert.equal((await lastSave(page)).uses["@mini"], 2, "the counts are saved with the layout");
  assert.ok(!(await page.$$eval("#tree .grp", d => d.map(x => x.textContent))).some(t => t.startsWith("No Man's Land")), "a host isn't a gone workspace");
  const tm = page.locator("#tree .hc", {hasText: "mini"}).locator(".tm").first();
  await tm.hover(); await tm.locator(".ib").click();
  assert.equal((await posts(page, "close")).pop().ws, "@mini", "a terminal row's × closes it");
  await page.hover("#tree .hc .ws:has-text('mini')"); await page.click("#tree .hc .ws:has-text('mini') .ca");
  assert.deepEqual(await view(), {cards: ["devbox"], chips: ["Local", "mini"]}, "Close all: mini goes back to a chip; Local stays first");
  await page.click("#tree .hchip:has-text('Local')");
  assert.deepEqual((await view()).cards, ["Local", "devbox"], "Local is always the first host, however little it's used");
  assert.deepEqual(page._errs, []); await page.close();
});

test("drag the hosts into your own order: a pill among the pills, a card by its host row among the cards; one order for both, kept as hosts open and close, and across restarts", async page => {
  const q = "?host=devbox&hosts=" + encodeURIComponent(JSON.stringify(["mini", "devbox"]));
  page = await boot(page.context().browser(), null, q);
  const viewOf = p => p.evaluate(() => ({cards: [...document.querySelectorAll("#tree .s-host .hc .ws .wn")].map(x => x.textContent),
    chips: [...document.querySelectorAll("#tree .s-host .hchip")].map(x => x.textContent)})), view = () => viewOf(page);
  const box = async sel => { const r = await (await page.$(sel)).boundingBox(); return [r.x + r.width / 2, r.y + r.height / 2, r] };
  assert.deepEqual(await view(), {cards: ["devbox"], chips: ["Local", "mini"]});
  // mini's pill dragged before Local's: it rides, a bar marks Local's left edge; nothing moves till the drop
  const [mx, my] = await box("#tree .hchip:has-text('mini')"), [, , lr] = await box("#tree .hchip:has-text('Local')");
  await page.mouse.move(mx, my); await page.mouse.down(); await page.mouse.move(lr.x + 4, my, {steps: 10});
  assert.deepEqual(await page.evaluate(() => ({lift: $("tree").querySelector(".hchip.hdrag")?.textContent, bar: $("tree").querySelector(".hchip.dropb")?.textContent})), {lift: "mini", bar: "Local"});
  assert.deepEqual((await view()).chips, ["Local", "mini"], "nothing moves until the drop");
  await page.evaluate(() => render());
  assert.equal(await page.evaluate(() => $("tree").querySelector(".hchip.hdrag")?.textContent), "mini", "a render mid-drag keeps it lifted");
  const opens = (await posts(page, "open")).length;
  await page.mouse.up(); await page.waitForTimeout(100);
  assert.deepEqual(await view(), {cards: ["devbox"], chips: ["mini", "Local"]}, "mini first");
  assert.equal((await posts(page, "open")).length, opens, "the drop isn't a click: no shell opened");
  assert.equal(await page.$$eval("#tree :is(.hdrag,.dropb,.dropa)", n => n.length), 0, "nothing stays marked");
  // a click still opens a shell; a host keeps its place in the one order when it becomes a card
  await page.click("#tree .hchip:has-text('Local')");
  assert.equal((await posts(page, "open")).pop().ws, "@local", "a click on a pill opens a shell there");
  await page.click("#tree .hchip:has-text('mini')");
  assert.deepEqual(await view(), {cards: ["mini", "devbox", "Local"], chips: []}, "the cards follow the one order: the pill drop kept devbox's place between them");
  // Local's card dragged by its host row above mini's
  const [cx, cy] = await box("#tree .hc .ws:has-text('Local') .wn"), [, , mr] = await box("#tree .hc .ws:has-text('mini')");
  await page.mouse.move(cx, cy); await page.mouse.down(); await page.mouse.move(cx, mr.y - 6, {steps: 10});
  assert.equal(await page.evaluate(() => $("tree").querySelector(".hc.dropb .ws .wn")?.textContent), "mini", "a bar above mini's card");
  await page.mouse.up(); await page.waitForTimeout(100);
  assert.deepEqual((await view()).cards, ["Local", "mini", "devbox"], "Local's card first");
  // Close all on Local: back to a pill, and still ahead of the hosts after it
  await page.hover("#tree .hc .ws:has-text('Local')"); await page.click("#tree .hc .ws:has-text('Local') .ca");
  await page.hover("#tree .hc .ws:has-text('devbox')"); await page.click("#tree .hc .ws:has-text('devbox') .ca");
  assert.deepEqual(await view(), {cards: ["mini"], chips: ["Local", "devbox"]}, "closing its last terminal doesn't move it among the pills");
  // Esc mid-drag: nothing moves
  const [dx, dy] = await box("#tree .hchip:has-text('devbox')"), [, , l2] = await box("#tree .hchip:has-text('Local')");
  await page.mouse.move(dx, dy); await page.mouse.down(); await page.mouse.move(l2.x + 4, dy, {steps: 6}); await page.keyboard.press("Escape"); await page.mouse.up();
  assert.deepEqual(await view(), {cards: ["mini"], chips: ["Local", "devbox"]}, "Esc: nothing moves");
  const st = await lastSave(page);
  assert.deepEqual(st.hostOrder, ["@local", "@mini", ""], "the order saves with the layout");
  const again = await boot(page.context().browser(), st, q);
  assert.deepEqual(await viewOf(again), {cards: ["mini"], chips: ["Local", "devbox"]}, "restored in your order");
  // a project window that shows only some hosts: a drag there keeps the hidden ones' places in the order
  await again.hover("#tree .hc .ws:has-text('mini')"); await again.click("#tree .hc .ws:has-text('mini') .ca");
  await again.evaluate(() => { acctCfg.hosts = ["devbox"]; render() });
  assert.deepEqual(await viewOf(again), {cards: [], chips: ["Local", "devbox"]}, "mini hidden");
  { const d = await (await again.$("#tree .hchip:has-text('devbox')")).boundingBox(), l = await (await again.$("#tree .hchip:has-text('Local')")).boundingBox();
    await again.mouse.move(d.x + d.width / 2, d.y + d.height / 2); await again.mouse.down(); await again.mouse.move(l.x + 4, d.y + d.height / 2, {steps: 8}); await again.mouse.up() }
  assert.deepEqual(await again.evaluate(() => hostOrder), ["", "@mini", "@local"], "devbox and Local swap places; mini keeps its own");
  assert.deepEqual(again._errs, []); await again.close();
  assert.deepEqual(page._errs, []); await page.close();
});
test("hosts: a window of 2+ tabs is a row with its tabs indented under it; it folds, and stays folded across refreshes and restarts", async page => {
  page = await boot(page.context().browser(), null, "?host=devbox&hosts=" + encodeURIComponent(JSON.stringify(["mini", "devbox"])));
  const rowsOf = p => p.$$eval("#tree .hc[data-k='hc:@mini'] .grp, #tree .hc[data-k='hc:@mini'] .tm", e => e.map(x => x.className.replace(/ on\b/, ""))), card = () => rowsOf(page);
  await page.click("#tree .hchip:has-text('mini')");
  assert.deepEqual(await card(), ["tm"], "one tab: a plain row, as before");
  await page.keyboard.press("Meta+t"); await page.keyboard.press("Meta+t");
  assert.deepEqual(await card(), ["grp win", "tm in", "tm in", "tm in"], "three tabs: a window row, its tabs indented");
  await page.hover("#tree .hc .ws:has-text('mini')"); await page.click("#tree .hc .ws:has-text('mini') .ib");
  assert.deepEqual(await card(), ["grp win", "tm in", "tm in", "tm in", "tm ns"], "the host's + is its own window: one tab, a plain row");
  const pad = await page.$$eval("#tree .hc[data-k='hc:@mini'] .tm", e => e.map(x => parseFloat(getComputedStyle(x).paddingLeft)));
  assert.ok(pad[0] > pad[3], `a window's tabs sit further in than a lone tab (${pad})`);
  await page.click("#tree .grp.win");
  assert.deepEqual(await card(), ["grp win shut", "tm ns"], "a click folds the window");
  assert.equal(await page.$eval("#tree .grp.win", g => g.getAttribute("aria-expanded")), "false");
  assert.equal(await page.$eval("#tree .grp.win .ct", c => c.textContent), "3", "folded, it says how many tabs");
  assert.ok(await page.$eval("#tree .grp.win .ct", c => { const e = document.createElement("i"); e.style.color = "var(--ds-fg-muted)"; document.body.append(e); const v = getComputedStyle(e).color; e.remove(); return getComputedStyle(c).color === v }), "in the readable muted grey");
  await page.evaluate(() => term.workspaces(window.__T));
  assert.deepEqual(await card(), ["grp win shut", "tm ns"], "a refresh keeps it folded");
  const st = await lastSave(page);
  assert.ok(st.shut.some(k => k.startsWith("win:")), "the fold is saved with the layout");
  const again = await boot(page.context().browser(), st, "?host=devbox&hosts=" + encodeURIComponent(JSON.stringify(["mini", "devbox"])));
  assert.deepEqual(await rowsOf(again), ["grp win shut", "tm ns"], "restored: still folded");
  assert.deepEqual(again._errs, []); await again.close();
  await page.focus("#tree .grp.win"); await page.keyboard.press("ArrowRight");
  assert.equal((await card()).length, 5, "→ unfolds it");
  await page.keyboard.press("ArrowDown"); await page.keyboard.press("ArrowLeft");
  assert.ok(await page.evaluate(() => document.activeElement.classList.contains("win")), "← from a window's tab goes to the window");
  await page.keyboard.press("ArrowLeft");
  assert.equal((await card()).length, 2, "← on the open window folds it");
  await page.evaluate(() => { tabs.find(t => t.ws === "@mini" && t !== cur).focus.bell = true; render() });
  assert.ok(await page.$eval("#tree .grp.win", g => !!g.querySelector(".gn + svg")), "folded, a ringing tab's bell still shows on its window");
  await page.evaluate(() => { tabs.forEach(t => t.focus.bell = false); render() });
  await page.focus("#tree .hc[data-k='hc:'] > .ws"); await page.keyboard.press("ArrowLeft");
  assert.ok(await page.evaluate(() => document.activeElement.classList.contains("sec")), "← on the next host goes to Hosts, not to a window row");
  await page.click("#tree .tm.ns"); await page.keyboard.press("Meta+t");
  assert.deepEqual(await card(), ["grp win shut", "grp win ns", "tm in", "tm in"], "⌘T in the lone tab makes it a window; the folded one stays folded");
  await page.click("#tree .grp.win.ns");
  assert.ok(await page.$eval("#tree .grp.win.ns", g => g.classList.contains("on")), "folded over the open tab: the window row is the selection");
  assert.equal(await page.$eval("#tree .grp.win.ns", g => g.getAttribute("aria-selected")), "true", "and says so to assistive tech");
  assert.equal(await page.$eval("#tree .grp.win:not(.ns)", g => g.getAttribute("aria-selected")), "false", "a folded window without the open tab isn't selected");
  await page.keyboard.press("Meta+t");
  assert.deepEqual(await card(), ["grp win shut", "grp win ns", "tm in", "tm in", "tm in"], "⌘T into a folded window unfolds it");
  const closeIn = async () => { const r = page.locator("#tree .hc[data-k='hc:@mini'] .tm.in").first(); await r.hover(); await r.locator(".ib").click() };
  await closeIn(); await closeIn();
  assert.deepEqual(await card(), ["grp win shut", "tm ns"], "down to one tab: a plain row again, no chevron");
  await page.evaluate(() => { const s = [...shut].find(k => k.startsWith("win:")).slice(4); tabs.filter(t => String(t.set) === s).forEach(closeTab) });
  assert.deepEqual(await card(), ["tm"]);
  assert.deepEqual((await lastSave(page)).shut.filter(k => k.startsWith("win:")), [], "a closed window's fold leaves the saved layout");
  assert.deepEqual(page._errs, []); await page.close();
});

const PROJ = [{id: "p1", name: "Platform", repos: ["acme/widgets"], dirs: ["/notes"]}, {id: "p2", name: "Greenlight", repos: [], dirs: ["/w/review"]}];
const groups = page => page.$$eval("#tree .grp.prj", d => d.map(x => x.querySelector(".gn").textContent));
const names = page => page.$$eval("#tree .ws .wn", d => d.map(x => x.textContent));

test("sidebar animates working badges only when visible", async page => {
  await page.evaluate(() => {
    const trees = Array.from({length: 80}, (_, i) => ({
      name: "w" + i, path: "/w/" + i, project: "org/widgets", ade: "orca", agent: "working"
    }));
    term.workspaces({trees});
  });
  const last = page.locator('#tree .ws svg[data-icon="working"]').last();
  await page.waitForFunction(() => document.querySelector('#tree .ws[data-offscreen] svg[data-icon="working"]'));
  assert.equal(await last.evaluate(el => getComputedStyle(el).animationPlayState), "paused");
  await last.scrollIntoViewIfNeeded();
  await page.waitForFunction(() => ![...document.querySelectorAll('#tree .ws svg[data-icon="working"]')].at(-1).closest("[data-offscreen]"));
  assert.equal(await last.evaluate(el => getComputedStyle(el).animationPlayState), "running");
  await page.evaluate(() => term.workspaces({trees: []}));
  assert.equal(await page.evaluate(() => watchedRows.size), 0);
  assert.deepEqual(page._errs, []);
});

test("sidebar refresh reuses stable rows, updates badges and regroups split repos", async page => {
  const result = await page.evaluate(() => {
    term.projects([{id: "folder", name: "Folder", repos: [], dirs: ["/w/sidebar"]}]);
    const row = name => document.querySelector('.ws[data-k="w/w/' + name + '"]');
    const stable = row("widgets"), changed = row("fix-login");
    const create = document.createElement.bind(document);
    let builds = 0;
    document.createElement = (...args) => { if (args[0] === "div") builds++; return create(...args) };
    try {
      term.workspaces(window.__T);
      const unchanged = builds;
      builds = 0;
      const snap = structuredClone(window.__T);
      snap.trees[1].agent = "none";
      snap.trees[1].state = "crashed";
      term.workspaces(snap);
      return {unchanged, edited: builds, same: row("widgets") === stable && changed === row("fix-login"),
        badge: changed.querySelector(".badge")?.textContent, list: window.__posts.filter(m => m.cmd === "title").at(-1).list};
    } finally { document.createElement = create }
  });
  assert.ok(result.same);
  assert.ok(result.edited > result.unchanged, "only the changed workspace needs fresh markup");
  assert.match(result.badge, /Crashed/);
  assert.deepEqual(result.list[0].paths, ["/w/sidebar"]);
  assert.deepEqual(result.list[1].repos, ["acme/widgets"], "split repo cannot be advertised as wholly unassigned");
  assert.deepEqual(page._errs, []);
});

test("projects: repos and folders group under their project; a repo in none keeps its own header", async page => {
  await page.evaluate(p => term.projects(p), PROJ);
  assert.deepEqual(await groups(page), ["octo/greenlight", "Platform", "Greenlight"]);
  assert.ok((await names(page)).includes("notes"), "a project folder is a row");
  await page.click("#tree .ws:has-text('notes')");
  assert.equal((await posts(page, "open")).pop().ws, "/notes", "it opens a shell in that folder");
  assert.deepEqual(page._errs, []);
});

test("a workspace is in its repo's project wherever its worktree sits, new ones at once", async page => {
  // Platform names no repo: it holds acme/widgets by its main checkout's folder. Orca puts the worktrees somewhere else.
  await page.evaluate(() => term.projects([{id: "p1", name: "Platform", repos: [], dirs: ["/w/widgets"]}, {id: "p2", name: "Elsewhere", repos: [], dirs: ["/orca"]}]));
  const T = [...TREES.trees, {ade: "orca", project: "acme/widgets", name: "far", path: "/orca/acme/far", branch: "far", main: false, agent: "none"}];
  await page.evaluate(t => term.workspaces({trees: t}), T);
  const under = () => page.evaluate(() => Object.fromEntries(sideGroups().flatMap(([, , m]) => [...m].flatMap(([p, ws]) => ws.map(w => [w.name, p])))));
  let u = await under();
  assert.equal(u["fix-login"], "Platform", "a worktree outside the project's folder"); assert.equal(u.far, "Platform", "the repo's project, not the folder's");
  await page.evaluate(() => term.tree({op: "new", path: "/orca/acme/brand-new", repo: "/w/widgets", ok: true}));
  assert.equal((await under())["brand-new"], "Platform", "just made, not listed yet: already under its repo's project");
  assert.deepEqual(page._errs, []);
});
test("new workspace: an ambiguous goal pauses before anything is made; chips answer, the same request goes again with them; Start anyway forces it", async page => {
  await page.click("#shead button[aria-label='New workspace']"); await page.waitForSelector("#dlg:not([hidden]) textarea:focus");
  await page.fill("#dlg textarea", "make it better"); await page.click("#dlg button.pri");
  const sent = async () => (await posts(page, "tree")).filter(m => m.op === "new").map(m => ({path: m.path, ...JSON.parse(m.text)}));
  const [first] = await sent();
  assert.deepEqual([first.path, first.name, first.goal, first.agent], ["/w/widgets", "make-it-better", "make it better", true]);
  const Q = {op: "new", path: "/w/widgets", paused: true, p_ambiguous: 0.9, questions: [
    {id: "done", q: "What does done look like?", options: ["A draft PR with tests", "A working prototype I can try"]},
    {id: "scope", q: "How far should it go?", options: ["The smallest change that works", "Investigate and report back first"]}]};
  await page.evaluate(q => term.tree(q), Q);
  assert.match(await page.textContent("#dlg h3"), /Two questions before Claude starts/);
  assert.match(await page.textContent("#dlg"), /“make it better”, which reads as ambiguous \(90% sure\)/);
  await page.click("#dlg button.pri");
  assert.match(await page.textContent("#dlg .err"), /Pick an answer for each/); assert.equal((await sent()).length, 1, "sent unanswered");
  await page.click("#dlg .opts button:has-text('A draft PR with tests')");
  assert.equal(await page.getAttribute("#dlg .opts button:has-text('A draft PR with tests')", "aria-pressed"), "true");
  await page.fill("#dlg input[aria-label^='How far']", "Only the login page");
  await page.click("#dlg button.pri");
  assert.equal(await page.isHidden("#dlg"), true);
  const again = (await sent())[1];
  assert.deepEqual({...again, answers: undefined}, {...first, answers: undefined}, "not the same request");
  assert.deepEqual(again.answers, {done: "A draft PR with tests", scope: "Only the login page"});
  await page.evaluate(q => term.tree(q), Q);
  await page.click("#dlg button:has-text('Start anyway')");
  assert.equal(await page.isHidden("#dlg"), true); assert.equal((await sent())[2].force, true);
  await page.evaluate(() => term.tree({op: "new", path: "/orca/acme/make-it-better", repo: "/w/widgets", ok: true}));
  await page.evaluate(q => term.tree(q), Q);  // made: a stray late pause asks nothing
  assert.equal(await page.isHidden("#dlg"), true);
  assert.deepEqual(page._errs, []);
});
test("new workspace: two on their way at once: each one's questions, error and answers are its own", async page => {
  const make = async goal => { await page.evaluate(() => newWsDialog()); await page.waitForSelector("#dlg:not([hidden]) textarea:focus"); await page.fill("#dlg textarea", goal); await page.click("#dlg button.pri") };
  const last = async () => JSON.parse((await posts(page, "tree")).filter(m => m.op === "new").pop().text), dlg = () => page.textContent("#dlg");
  const tell = o => page.evaluate(o => term.tree(o), {op: "new", path: "/w/widgets", ...o});
  const Q = name => ({name, paused: true, questions: [{id: "done", q: "Which page?", options: ["Web", "Mobile"]}]});
  await make("improve the login page"); await make("speed up the export");
  await tell(Q("improve-the-login-page")); assert.match(await dlg(), /“improve the login page”/, "the first one's questions name its goal");
  await tell(Q("speed-up-the-export")); assert.match(await dlg(), /“improve the login page”/, "the second's wait for the first's");
  await page.click("#dlg .opts button"); await page.click("#dlg button.pri");
  assert.deepEqual([(await last()).name, (await last()).answers], ["improve-the-login-page", {done: "Web"}], "the answers go with their own goal");
  await page.waitForFunction(() => !$("dlg").hidden); assert.match(await dlg(), /“speed up the export”/, "then the second's");
  await page.click("#dlg button:has-text('Start anyway')"); assert.deepEqual([(await last()).name, (await last()).force], ["speed-up-the-export", true]);
  await tell({path: "/w/made", repo: "/w/widgets", name: "speed-up-the-export", ok: true});
  await tell({name: "improve-the-login-page", error: "no room"});
  assert.equal(await page.inputValue("#dlg textarea"), "improve the login page", "one was made; the other's error brings its own form back");
  assert.deepEqual(page._errs, []);
});
test("⌘J's preview says nothing about an MR for a workspace without one", async page => {
  await page.evaluate(t => term.workspaces({trees: t}), TREES.trees.map(w => ({...w, mr: {}})));
  await page.evaluate(() => palPv({ws: "/w/widgets", w: trees.find(w => w.path === "/w/widgets"), kind: "ws"}));
  const t = await page.textContent("#pv"); assert.ok(t); assert.doesNotMatch(t, /undefined|MR/);
});
test("new workspace in a project window: the repo offered first is one of the window's", async page => {
  page = await boot(page.context().browser(), null, "?only=" + encodeURIComponent('["p2"]'));
  await page.evaluate(() => { term.projects([{id: "p2", name: "Widgets", repos: ["acme/widgets"], dirs: []}]);
    term.workspaces({trees: [{ade: "orca", project: "aaa/first", name: "first", path: "/w/first", branch: "main", main: true, agent: "none"}, ...trees]}) });
  await page.click("#shead button[aria-label='New workspace']"); await page.waitForSelector("#dlg:not([hidden]) textarea:focus");
  assert.equal(await page.$eval("#dlg select", s => s.value), "/w/widgets");
  assert.deepEqual(page._errs, []); await page.close();
});
test("a window of some projects shows only theirs (Hosts stay); No Man's Land is the repos in none", async page => {
  const b = page.context().browser();
  page = await boot(b, null, "?only=" + encodeURIComponent('["p1"]')); await page.evaluate(p => term.projects(p), PROJ);
  let n = await names(page);
  assert.ok(n.includes("Local") && n.includes("fix-login") && n.includes("notes") && !n.includes("sidebar") && !n.includes("review"), n.join(","));
  assert.equal(await page.textContent("#shead .ttl"), "Platform");
  // Chief's BOARD scope: the window's worktrees and their repos, so a workspace `ade worktree create` makes before the next trees is in it
  assert.deepEqual(await page.evaluate(() => { const f = term.focusInfo(); return [f.paths.sort(), f.repos] }), [["/w/fix-login", "/w/widgets"], ["acme/widgets"]]);
  await page.close();
  page = await boot(b, null, "?only=" + encodeURIComponent('[""]')); await page.evaluate(p => term.projects(p), PROJ);
  n = await names(page);
  assert.ok(n.includes("sidebar") && !n.includes("review") && !n.includes("fix-login"), n.join(","));
  assert.deepEqual(page._errs, []); await page.close();
});

test("Jump (⌘J) lists and matches only workspaces and tabs in the window's project selector, and everything when All", async page => {
  await page.evaluate(p => {
    term.projects(p);
    openWs("/w/fix-login");
    openWs("/w/review");
  }, PROJ);
  // Narrow the window to Platform via the real project selector dialog
  await page.click("#shead .ttl");
  await page.click("#dlg label:has-text('Platform') input");
  await page.click("#dlg button.pri");
  assert.equal(await page.textContent("#shead .ttl"), "Platform");
  // Sidebar must not leak out-of-scope open tabs (/w/review) into No Man's Land
  const sideNames = await names(page);
  assert.ok(!sideNames.includes("review"), "out-of-scope open tab hidden from sidebar: " + sideNames.join(","));
  assert.ok(!(await page.$$eval("#tree .grp", d => d.map(x => x.textContent))).some(t => t.startsWith("No Man's Land")), "no leaked No Man's Land group");
  // Real ⌘J shortcut on the narrowed window (Platform: acme/widgets + /notes; excludes octo/greenlight's sidebar & review)
  await page.keyboard.press("Meta+j");
  await page.waitForSelector("#pal:not([hidden])");
  const listed = await page.$$eval("#pres .r .m, #pres .hit .m", els => els.map(e => e.textContent));
  assert.ok(listed.includes("fix-login") && listed.includes("notes"), "selected project's workspaces and dirs listed: " + listed.join(","));
  assert.ok(!listed.includes("sidebar") && !listed.includes("review"), "other project's workspaces and tabs hidden: " + listed.join(","));
  // Typing another project's workspace/tab name must not match it
  await page.fill("#pq", "review");
  assert.equal(await page.$("#pres .hit"), null, "other project's workspace/tab does not match in narrowed Jump");
  await page.keyboard.press("Escape"); await page.keyboard.press("Escape");
  assert.equal(await page.$eval("#pal", p => p.hidden), true);
  // paletteSnapshot carries each tab's repo and setTitle's list carries dirs for Swift project scoping
  const snap = await page.evaluate(() => term.paletteSnapshot());
  assert.equal(snap.tabs.find(t => t.ws === "/w/review")?.repo, "octo/greenlight");
  assert.deepEqual((await posts(page, "title")).pop().list.find(p => p.id === "p1")?.dirs, ["/notes"]);
  // Switching back to All projects via the real project selector restores every workspace and tab in Jump
  await page.click("#shead .ttl");
  await page.click("#dlg label:has-text('All projects') input");
  await page.click("#dlg button.pri");
  await page.keyboard.press("Meta+j");
  await page.fill("#pq", "review");
  assert.equal(await page.$eval("#pres .hit .m", e => e.textContent), "review", "All projects matches every workspace again");
  await page.keyboard.press("Escape"); await page.keyboard.press("Escape");
  assert.deepEqual(page._errs, []);
});

test("Jump (⌘J) in a narrowed window hides an out-of-scope active tab's saved commands and history targets", async page => {
  await page.evaluate(p => {
    term.projects(p);
    term.workspaces({...window.__T, trees: [...window.__T.trees,
      {ade: "cmux", project: "octo/greenlight", name: "gl-main", path: "/w/gl-main", branch: "main", main: true, agent: "none",
       cfg: {commands: [{name: "Deploy greenlight secret", run: "make deploy"}]}}]});
    openWs("/w/fix-login");
    openWs("/w/sidebar");
  }, PROJ);
  const jump = async q => {
    await page.keyboard.press("Meta+j");
    await page.waitForSelector("#pal:not([hidden])");
    await page.fill("#pq", q);
    const got = await page.$$eval("#pres .r .m, #pres .hit .m", els => els.map(e => e.textContent));
    await page.keyboard.press("Escape"); await page.keyboard.press("Escape");
    return got;
  };
  assert.ok((await jump("deploy")).includes("Deploy greenlight secret"), "All projects: the active tab's saved command matches");
  // Narrow to Platform with the real project selector while the octo/greenlight tab stays active
  await page.click("#shead .ttl");
  await page.click("#dlg label:has-text('Platform') input");
  await page.click("#dlg button.pri");
  assert.equal(await page.textContent("#shead .ttl"), "Platform");
  assert.equal(await page.evaluate(() => curWs), "/w/sidebar", "the out-of-scope tab is still the active one");
  const deploy = await jump("deploy");
  assert.ok(!deploy.includes("Deploy greenlight secret"), "an out-of-scope workspace's saved command does not match: " + deploy.join(","));
  assert.ok((await jump("back")).includes("Back"), "Back to fix-login (in Platform) still listed");
  // Go to fix-login by clicking it in the sidebar: now Back points at the out-of-scope sidebar tab
  await page.click("#tree .ws:has(.wn:text-is('fix-login'))");
  assert.equal(await page.evaluate(() => curWs), "/w/fix-login");
  assert.equal(await page.evaluate(() => histNext(-1)?.ws), "/w/sidebar");
  const back = await jump("back");
  assert.ok(!back.includes("Back"), "Back to an out-of-scope tab is not listed: " + back.join(","));
  assert.deepEqual(page._errs, []);
});

test("new window: the picker posts All, or the projects you tick", async page => {
  await page.evaluate(p => term.projects(p), PROJ);
  assert.equal(await page.$("#shead [aria-label='New window']"), null, "the sidebar head has no New window button: ⌘⇧N, or the picker");
  await page.keyboard.press("Meta+Shift+N"); await page.click("#dlg button.pri");
  assert.deepEqual((await posts(page, "window")).pop(), {cmd: "window", only: null});
  await page.click("#shead .ttl"); await page.click("#dlg .seg button:has-text('New window')"); await page.click("#dlg label:has-text('Greenlight') input"); await page.click("#dlg label:has-text(\"No Man's Land\") input");
  await page.click("#dlg button.pri");
  assert.deepEqual((await posts(page, "window")).pop().only, ["p2", ""]);
});

test("edit projects: both buttons open Settings › Projects (the app's one editor); its saves regroup the sidebar", async page => {
  await page.evaluate(p => term.projects(p), PROJ);
  await page.click("#shead .ttl"); assert.equal(await page.textContent("#dlg .seg [aria-pressed=true]"), "This window", "the window's title picks its projects");
  await page.fill("#dlg [aria-label='Filter projects']", "plat"); assert.deepEqual(await page.$$eval("#dlg .tile:not([hidden]) b", b => b.map(x => x.textContent)), ["Platform"], "filtered");
  await page.click("#dlg button:has-text('Edit projects…')");
  assert.deepEqual((await posts(page, "settings")).pop(), {cmd: "settings", tab: "Projects"});
  assert.equal(await page.$eval("#dlg", d => d.hidden), true, "the picker closes: its tiles would be stale");
  await page.click("#shead [aria-label='Edit projects']");
  assert.equal((await posts(page, "settings")).length, 2); assert.equal(await page.$eval("#dlg", d => d.hidden), true, "no dialog in the page");
  assert.deepEqual(await posts(page, "projects"), [], "the page never writes projects.json");
  await page.evaluate(p => term.projects([...p, {id: "pops", name: "Ops", repos: ["octo/greenlight"], dirs: ["/srv/ops"], dir: "/srv/ops/app"}]), PROJ);  // Settings saved
  assert.ok((await groups(page)).includes("Ops"), "the sidebar regroups at once");
  assert.equal(await page.evaluate(() => typeof window.term.picked), "undefined", "the page's folder picker is gone with its dialog");
  assert.deepEqual(page._errs, []);
});

test("a project window's new tabs open in its default folder", async page => {
  const b = page.context().browser();
  page = await boot(b, null, "?only=" + encodeURIComponent('["p1"]')); await page.evaluate(p => term.projects(p), [{...PROJ[0], dir: "/notes/app"}, PROJ[1]]);
  await page.click("[aria-label='New tab']");
  assert.equal((await posts(page, "open")).pop().ws, "/notes/app");
  assert.deepEqual(page._errs, []); await page.close();
});

test("the title changes this window's projects in place", async page => {
  await page.evaluate(p => term.projects(p), PROJ);
  await page.click("#shead .ttl"); await page.click("#dlg label:has-text('Platform') input"); await page.click("#dlg button.pri");
  assert.deepEqual((await posts(page, "only")).pop(), {cmd: "only", only: ["p1"]});
  assert.equal(await page.textContent("#shead .ttl"), "Platform");
  assert.ok(!(await names(page)).includes("sidebar"), "refiltered");
  assert.equal(await strip(page), 1, "its shells stay");
});

test("clearing the last project selects All projects", async page => {
  await page.evaluate(p => term.projects(p), PROJ);
  await page.click("#shead .ttl");
  assert.equal(await page.isChecked("#dlg .tile input >> nth=0"), true, "All starts checked");
  await page.click("#dlg .tile input >> nth=1");
  await page.click("#dlg .tile input >> nth=1");
  assert.equal(await page.isChecked("#dlg .tile input >> nth=0"), true, "no empty selection");
  await page.click("#dlg button.pri");
  assert.deepEqual((await posts(page, "only")).pop(), {cmd: "only", only: null});
  await page.close();
});

test("a vanished selected project shows All without losing the saved pick", async page => {
  const b = page.context().browser();
  page = await boot(b, null, "?only=" + encodeURIComponent('["gone"]'));
  await page.evaluate(p => term.projects(p), PROJ);
  assert.equal(await page.evaluate(() => term.focusInfo().repos), null, "Chief has all repos in scope");
  assert.ok((await names(page)).includes("sidebar"), "terminal still lists workspaces");
  await page.click("#shead .ttl");
  assert.equal(await page.isChecked("#dlg .tile input >> nth=0"), true, "picker shows All");
  await page.click("#dlg button.pri");
  assert.deepEqual((await posts(page, "only")).pop(), {cmd: "only", only: null});
  await page.close();
});

test("L1's project list: each project's paths are the trees this window shows under it, a no-repo or folder-only one too", async page => {
  await page.evaluate(p => term.projects(p), PROJ);
  await page.evaluate(t => term.workspaces({trees: [...t.trees, {ade: "orca", project: "", name: "scratch", path: "/x/scratch", branch: "", main: false, agent: "none"}]}), TREES);
  const list = (await posts(page, "title")).pop().list, paths = id => list.find(p => p.id === id).paths.sort();
  assert.deepEqual(paths("p1"), ["/w/fix-login", "/w/widgets"], "by its repo");
  assert.deepEqual(paths("p2"), ["/w/review"], "by its folder: no repo of its own");
  assert.deepEqual(paths(""), ["/w/shipped", "/w/sidebar", "/x/scratch"], "No Man's Land: a no-repo workspace is in it");
  const at = id => list.find(p => p.id === id);
  assert.deepEqual([at("p1").repos, at("p2").repos, at("").repos], [["acme/widgets"], [], []], "a repo with a tree filed under another project's folder isn't No Man's Land's");
  assert.deepEqual([at("p1").busy, at("p2").busy, at("").busy], [1, 0, 0], "working agents counted where they're shown");
});
// issue 196: a new window shows only once it has drawn, already in its colours and on its floor; a project window's first shell doesn't wait
async function cold(b, query = "", colorScheme = "light"){
  const fresh = await b.newPage({viewport: {width: 1200, height: 800}, colorScheme});
  await fresh.addInitScript(() => { window.__posts = []; window.webkit = {messageHandlers: {term: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}};
    document.addEventListener("readystatechange", () => { if (document.readyState === "interactive" && !window.__early) window.__early = getComputedStyle(document.getElementById("stage")).backgroundColor }) });
  const errs = []; fresh.on("pageerror", e => errs.push(e.message)); fresh._errs = errs;
  await fresh.goto(PAGE + query); await fresh.waitForFunction(() => window.__posts.some(m => m.cmd === "ready")); return fresh;
}
test("a cold window: painted comes once, after the layout is restored (not at ready); the terminal canvas has its colour from the first frame", async page => {
  const look = encodeURIComponent(JSON.stringify({background: "#102030", mode: "dark"}));
  const fresh = await cold(page.context().browser(), "?look=" + look);
  assert.equal((await posts(fresh, "painted")).length, 0, "ready isn't painted: nothing restored yet");
  assert.equal(await fresh.evaluate(() => window.__early), "rgb(16, 32, 48)", "the stage wears the look's background before the body script runs");
  assert.equal(await fresh.evaluate(() => document.documentElement.dataset.appearance), "dark", "and the window's Light/Dark");
  await fresh.evaluate(() => term.restore(null)); await fresh.waitForFunction(() => window.__posts.some(m => m.cmd === "painted"));
  await fresh.evaluate(() => term.restore({})); await fresh.waitForTimeout(150);
  assert.equal((await posts(fresh, "painted")).length, 1, "once");
  assert.deepEqual(fresh._errs, []); await fresh.close();
});
test("a Basement window opens with the sidebar out (?side=1): no slide, and the app is told; term.opens before it shows is a cut", async page => {
  const b = page.context().browser(), fresh = await cold(b, "?side=1");
  assert.equal(await fresh.evaluate(() => document.body.classList.contains("noside")), false);
  assert.deepEqual((await posts(fresh, "side")).pop(), {cmd: "side", open: true, boot: true}, "boot: not an action you took");
  const pipe = await cold(b);
  await pipe.evaluate(() => term.opens("basement"));
  assert.deepEqual(await pipe.evaluate(() => [document.body.classList.contains("noside"), document.body.classList.contains("sliding")]), [false, false], "out at once, not sliding");
  await pipe.evaluate(() => term.restore(null)); await pipe.waitForFunction(() => window.__posts.some(m => m.cmd === "painted"));
  await pipe.evaluate(() => term.opens("pipe"));
  assert.equal(await pipe.evaluate(() => document.body.classList.contains("sliding")), true, "once shown, it slides");
  assert.deepEqual([fresh._errs, pipe._errs], [[], []]); await fresh.close(); await pipe.close();
});
test("a one-project window with a default folder opens its first shell at once, without waiting on the trees", async page => {
  const fresh = await cold(page.context().browser(), "?only=" + encodeURIComponent('["p1"]'));
  await fresh.evaluate(p => term.projects(p), [{...PROJ[0], dir: "/notes/app"}, PROJ[1]]);
  await fresh.evaluate(() => term.restore(null));
  assert.equal((await posts(fresh, "open")).pop()?.ws, "/notes/app", "no 5 s wait");
  const bare = await cold(page.context().browser(), "?only=" + encodeURIComponent('["p1"]'));
  await bare.evaluate(p => term.projects(p), PROJ); await bare.evaluate(() => term.restore(null));
  assert.equal((await posts(bare, "open")).length, 0, "no folder, no host yet: it still waits for the trees");
  await bare.evaluate(t => term.workspaces(t), TREES);
  assert.equal((await posts(bare, "open")).length, 1, "the trees come: it opens");
  assert.deepEqual([fresh._errs, bare._errs], [[], []]); await fresh.close(); await bare.close();
});
test("the app's order at ready (trees, a Basement button's worktree, then the layout): one tab, the worktree's, no stray first shell", async page => {
  const fresh = await cold(page.context().browser(), "?only=" + encodeURIComponent('["p1"]'));
  await fresh.evaluate(p => term.projects(p), PROJ); await fresh.evaluate(t => term.workspaces(t), TREES);
  await fresh.evaluate(() => term.ws("/w/fix-login", {})); await fresh.evaluate(() => term.restore(null));
  await fresh.waitForFunction(() => window.__posts.some(m => m.cmd === "painted"));
  assert.deepEqual((await posts(fresh, "open")).map(m => m.ws), ["/w/fix-login"]);
  assert.ok((await lastSave(fresh))?.tabs?.some(t => t.ws === "/w/fix-login"), "the worktree's tab is saved");
  await fresh.evaluate(() => term.opens("pipe", true));
  assert.equal(await fresh.evaluate(() => document.body.classList.contains("sliding")), false, "out of sight (the app says so): a cut, even after painted");
  const odd = await cold(page.context().browser());  // Chief's [console: …] with a name that matches nothing: the usual first shell
  await odd.evaluate(t => term.workspaces(t), TREES); await odd.evaluate(() => term.ws("no-such-tab", {})); await odd.evaluate(() => term.restore(null));
  assert.equal((await posts(odd, "open")).length, 1, "a first shell, not an empty window");
  assert.deepEqual([fresh._errs, odd._errs], [[], []]); await fresh.close(); await odd.close();
});
test("Center reuses an open session and falls back to its workspace when a named agent is gone", async page => {
  await page.evaluate(t => term.workspaces({trees: t.trees.map(w => ({...w, agentSessions: []}))}), TREES);
  await page.evaluate(() => term.ws("/w/review"));
  const session = (await posts(page, "open")).pop().session, count = (await posts(page, "open")).length;
  await page.evaluate(session => term.ws("/w/review", {session}), session);
  assert.ok(await page.isHidden("#toast"));
  await page.evaluate(() => term.ws("/w/review", {session: "mc-aaaaaaaa"}));
  assert.equal((await posts(page, "open")).length, count);
  assert.equal(await page.evaluate(() => cur.focus.session), session);
  assert.match(await page.innerText("#toast"), /Continue in review/);
  await page.evaluate(t => {
    term.workspaces(t);
    term.ws("/w/review", {session: "mc-bbbbbbbb"});
  }, TREES);
  const attached = (await posts(page, "open")).pop();
  assert.equal(attached.session, "mc-bbbbbbbb");
  await page.evaluate(id => term.feed(id, btoa("\x1b]6973;greenlight-fresh\x07")), attached.id);
  assert.match(await page.innerText("#toast"), /new shell in review/);
  // Stale or partial listings must not reject a live Center session handoff against outdated agentSessions.
  await page.evaluate(t => {
    document.getElementById("toast").hidden = true;
    term.workspaces({_stale: true, trees: t.trees.map(w => ({...w, _runHost: "server", _stale: true, _listOk: false, agentSessions: []}))});
    term.ws("/w/review", {session: "mc-cccccccc", _runHost: "server"});
  }, TREES);
  const live = (await posts(page, "open")).pop();
  assert.equal(live.session, "mc-cccccccc");
  assert.ok(await page.isHidden("#toast"));
  // Only the other host has listed the same path so far: its row neither rejects this host's session nor attaches its own.
  await page.evaluate(() => term.ws("/w/fix-login"));
  const n = (await posts(page, "open")).length;
  await page.evaluate(t => {
    term.workspaces({listOk: false, hostsPending: true, trees: t.trees.map(w => ({...w, _runHost: "local", _listOk: true, _stale: false,
      agentSessions: [], ...(w.path === "/w/review" && {resume: {session: "mc-11111111"}})}))});
    term.ws("/w/review", {session: "mc-dddddddd", _runHost: "server"});
  }, TREES);
  assert.ok(await page.isHidden("#toast"), "no 'no longer listed' from the other host's row");
  assert.ok(!(await posts(page, "open")).slice(n).some(m => m.session === "mc-11111111"), "never the other host's session");
  assert.notEqual(await page.evaluate(() => cur.ws), "/w/review", "nor an older tab on that path while it waits");
  // The same wait when the other host's rows come untagged (a lone host's listing is this page's HOST, here "local").
  await page.evaluate(t => {
    term.workspaces({listOk: false, hostsPending: true, trees: t.trees.map(w => ({...w, agentSessions: [],
      ...(w.path === "/w/review" && {resume: {session: "mc-11111111"}})}))});
    term.ws("/w/review", {session: "mc-dddddddd", _runHost: "server"});
  }, TREES);
  assert.ok(await page.isHidden("#toast"), "no 'no longer listed' from an untagged row");
  assert.ok(!(await posts(page, "open")).slice(n).some(m => m.session === "mc-11111111" || m.session === "mc-dddddddd"), "it waits");
  // This host's listing arrives: the handoff attaches its own session.
  await page.evaluate(t => term.workspaces({trees: t.trees.map(w => ({...w, _runHost: "server", _listOk: true,
    agentSessions: w.path === "/w/review" ? ["mc-dddddddd"] : []}))}), TREES);
  assert.equal((await posts(page, "open")).pop().session, "mc-dddddddd");
  // Every listing is in and only the other host has the path: the app would open it there, so nothing opens under this session.
  const m = (await posts(page, "open")).length;
  await page.evaluate(t => {
    document.getElementById("toast").hidden = true;
    term.workspaces({trees: t.trees.map(w => ({...w, _runHost: "local", _listOk: true, agentSessions: []}))});
    term.ws("/w/review", {session: "mc-eeeeeeee", _runHost: "server"});
  }, TREES);
  assert.ok(!(await posts(page, "open")).slice(m).some(o => o.session === "mc-eeeeeeee"), "never on the other host");
  assert.ok(await page.isHidden("#toast"));
  // A lone, untagged listing of this page's own HOST vouches for a handoff to that host: it attaches without waiting.
  await page.evaluate(t => {
    term.workspaces({trees: t.trees.map(w => ({...w, agentSessions: w.path === "/w/review" ? ["mc-ffffffff"] : []}))});
    term.ws("/w/review", {session: "mc-ffffffff", _runHost: "local"});
  }, TREES);
  assert.equal((await posts(page, "open")).pop().session, "mc-ffffffff");
});
test("Chief's console opens the live agent session by name or worktree, ahead of a plain tab", async page => {
  await page.evaluate(t => term.workspaces(t), {trees: TREES.trees.map(w => w.path === "/w/review"
    ? {...w, resume: {harness: "claude", session: "mc-1a2b3c4d"}} : w)});
  await page.evaluate(() => term.ws("mc-1a2b3c4d"));
  let opens = (await posts(page, "open")).filter(o => o.session === "mc-1a2b3c4d");
  assert.equal(opens.length, 1); assert.equal(opens[0].ws, "/w/review");
  await page.evaluate(() => { newTab("/w/review"); term.ws("/w/review") });
  assert.equal(await page.evaluate(() => cur.focus.session), "mc-1a2b3c4d");
  assert.equal((await posts(page, "open")).filter(o => o.session === "mc-1a2b3c4d").length, 1);
  // closing the agent's own tab detaches (keep), a plain shell's still ends its session; the layout keeps the flag
  assert.equal(await page.evaluate(() => JSON.parse(snap()).tabs.some(t => t.tree.s === "mc-1a2b3c4d" && t.tree.keep === true)), true);
  await page.evaluate(() => closeTab(latestTab(t => paneOf(t).some(p => p.session === "mc-1a2b3c4d"))));
  const closed = (await posts(page, "close")).filter(m => m.session === "mc-1a2b3c4d");
  assert.equal(closed.length, 1); assert.equal(closed[0].keep, true);
  await page.evaluate(() => { newTab("/w/review"); closeTab(cur) });
  assert.equal((await posts(page, "close")).pop().keep, undefined, "a tab's own shell session still ends with it");
  // keep holds only while the agent still runs there: once trees stop listing its session (it quit: a login shell is left), it ends
  const agentTrees = {trees: TREES.trees.map(w => w.path === "/w/review" ? {...w, resume: {harness: "claude", session: "mc-1a2b3c4d"}} : w)};
  await page.evaluate(() => term.ws("mc-1a2b3c4d"));
  await page.evaluate(t => term.workspaces(t), TREES);
  await page.evaluate(() => closeTab(latestTab(t => paneOf(t).some(p => p.session === "mc-1a2b3c4d"))));
  assert.equal((await posts(page, "close")).filter(m => m.session === "mc-1a2b3c4d").pop().keep, undefined, "its agent quit: the leftover shell ends");
  // a second agent in the same worktree: trees now name its session, but this pane still shows its own agent: kept
  await page.evaluate(t => term.workspaces(t), agentTrees);
  await page.evaluate(() => term.ws("mc-1a2b3c4d"));
  await page.evaluate(t => term.workspaces({...t, trees: t.trees.map(w => w.path === "/w/review"
    ? {...w, resume: {harness: "claude", session: "mc-9z9z9z9z"}, agentSessions: ["mc-1a2b3c4d", "mc-9z9z9z9z"]} : w)}), agentTrees);
  await page.evaluate(() => closeTab(latestTab(t => paneOf(t).some(p => p.session === "mc-1a2b3c4d"))));
  assert.equal((await posts(page, "close")).filter(m => m.session === "mc-1a2b3c4d").pop().keep, true, "its agent still runs there: kept");
  // deleting the workspace ends its sessions, agent or not
  await page.evaluate(t => term.workspaces(t), agentTrees);
  await page.evaluate(() => term.ws("mc-1a2b3c4d"));
  await page.evaluate(() => term.tree({op: "rm", path: "/w/review"}));
  assert.equal((await posts(page, "close")).filter(m => m.session === "mc-1a2b3c4d").pop().keep, undefined, "a deleted workspace's agent session ends");
  // deleted elsewhere (greenlight's cleanup): once a complete listing lacks a workspace its tab was listed under, the tab closes
  // and its session ends; an incomplete listing (a failed fetch, a host still out) or a tab still working keeps it
  await page.evaluate(t => term.workspaces(t), agentTrees);
  await page.evaluate(() => term.ws("mc-1a2b3c4d"));
  const gone = {trees: TREES.trees.filter(w => w.path !== "/w/review")}, open = () => page.evaluate(() => wsTabs("/w/review").length);
  await page.evaluate(t => term.workspaces({...t, listOk: false}), gone);
  assert.ok(await open(), "a failed fetch can't say it's gone");
  await page.evaluate(() => { wsTabs("/w/review").forEach(t => paneOf(t).forEach(p => p.st = "work")) });
  await page.evaluate(t => term.workspaces(t), gone);
  assert.ok(await open(), "a tab still working waits");
  await page.evaluate(() => { wsTabs("/w/review").forEach(t => paneOf(t).forEach(p => p.st = "idle")) });
  await page.evaluate(t => term.workspaces(t), gone);
  assert.equal(await open(), 0, "gone from a complete listing: its tabs close");
  assert.equal((await posts(page, "close")).filter(m => m.session === "mc-1a2b3c4d").pop().keep, undefined, "and its agent session ends");
  await page.evaluate(t => term.workspaces(t), agentTrees);
  // the Basement button's resume (its own way to stop an agent: close the tab) is unchanged
  await page.evaluate(() => term.ws("/w/review", {harness: "claude", session: "mc-1a2b3c4d"}));
  await page.evaluate(() => closeTab(latestTab(t => paneOf(t).some(p => p.session === "mc-1a2b3c4d"))));
  assert.equal((await posts(page, "close")).filter(m => m.session === "mc-1a2b3c4d").pop().keep, undefined, "the Basement's agent tab still ends it");
});
const localFirst = {hostsPending: true, listOk: false, trees: TREES.trees.slice(0, 3).map(w => ({...w, _runHost: "local", _listOk: true}))};
const withRemote = {trees: [...localFirst.trees, {...TREES.trees.at(-1), _runHost: "server", resume: {session: "mc-remote"}}]};
test("host switch: ready local shell, restored tab and native session all bypass the missing server", async page => {
  const fresh = await cold(page.context().browser(), "?host=server&side=1");
  await fresh.evaluate(o => term.bootstrap({workspaces: o, ws: {path: "/w/fix-login"}, opens: "basement"}), localFirst);
  assert.deepEqual((await posts(fresh, "open")).map(m => m.ws), ["/w/fix-login"]);
  await fresh.evaluate(() => term.ws("/w/fix-login"));
  await fresh.click('#tree .ws:has-text("sidebar")');
  await fresh.evaluate(o => term.workspaces(o), withRemote);
  assert.deepEqual((await posts(fresh, "open")).map(m => m.ws), ["/w/fix-login", "/w/sidebar"]);
  assert.equal(await fresh.evaluate(() => curWs), "/w/sidebar");
  await fresh.close();
  const restored = await cold(page.context().browser());
  await restored.evaluate(() => {
    term.ws("/w/review");
    term.restore({tabs: [{ws: "/w/sidebar", tree: {s: "mc-other"}}, {ws: "/w/review", tree: {s: "mc-saved"}}], cur: 0});
  });
  assert.equal(await restored.evaluate(() => cur.focus.session), "mc-saved");
  await restored.evaluate(() => { for (let i=0; i<2; i++) term.ws("/w/fix-login", {session: "mc-live"}) });
  assert.deepEqual((await posts(restored, "open")).map(m => m.session), ["mc-other", "mc-saved", "mc-live"]);
  assert.deepEqual([fresh._errs, restored._errs], [[], []]); await restored.close();
});
test("host switch: a later sidebar selection wins before both the retry and the live listing, in either order", async page => {
  for (const timeoutFirst of [false, true]) {
    const fresh = await cold(page.context().browser(), "?host=server&side=1", timeoutFirst ? "dark" : "light");
    await fresh.clock.install();
    await fresh.evaluate(o => term.bootstrap({workspaces: o, opens: "basement", ws: {path: "/w/review"}}), localFirst);
    await fresh.waitForSelector("#resolving");
    assert.match(await fresh.textContent("#resolving"), /review/);
    await fresh.click('#tree .ws:has-text("fix-login")');
    if (timeoutFirst) await fresh.clock.fastForward(5100);
    await fresh.evaluate(o => term.workspaces(o), withRemote);
    if (!timeoutFirst) await fresh.clock.fastForward(5100);
    assert.equal(await fresh.isVisible("#resolving"), false);
    assert.deepEqual((await posts(fresh, "open")).map(m => m.ws), ["/w/fix-login"]);
    assert.equal(await fresh.evaluate(() => curWs), "/w/fix-login");
    assert.deepEqual(fresh._errs, []); await fresh.close();
  }
});
test("host switch: ambiguous, proxy and stale rows wait, a palette jump or floor follow supersedes them", async page => {
  for (const flag of [{_ambiguous: true}, {nativeHost: false}, {_stale: true}]) {
    await page.evaluate(([o, flag]) => {
      Object.assign(o.trees.at(-1), flag);
      term.workspaces(o); term.ws("/w/review");
    }, [withRemote, flag]);
    assert.ok(await page.isVisible("#resolving"));
  }
  await page.keyboard.press("Meta+j"); await page.keyboard.type("fix-login"); await page.keyboard.press("Enter");
  await page.waitForSelector("#resolving", {state: "hidden", timeout: 2000});
  await page.evaluate(() => term.ws("/" + "deep/".repeat(40) + "missing"));
  assert.match(await page.textContent("#resolving b"), /missing/);
  const status = await page.locator("#resolving").boundingBox(), footer = await page.locator("#bfoot").boundingBox();
  assert.ok(status.y + status.height <= footer.y, "pending path clears the footer");
  await page.evaluate(() => term.follow("/w/no-tab"));
  await page.evaluate(o => term.workspaces(o), withRemote);
  assert.equal(await page.isVisible("#resolving"), false);
  assert.deepEqual((await posts(page, "open")).map(m => m.ws), ["", "/w/fix-login"]);
});
test("host switch: an incomplete sidebar row attaches once when its session arrives", async page => {
  await page.evaluate(o => {
    o.trees.at(-1)._listOk = false;
    term.workspaces(o); term.ws("/w/review");
  }, TREES);
  await page.click('#tree .ws:has-text("review")');
  assert.ok(await page.isVisible("#resolving"));
  await page.evaluate(o => term.workspaces(o), withRemote);
  assert.deepEqual((await posts(page, "open")).slice(1).map(m => m.session), ["mc-remote"]);
});
test("host switch: partial suffix, duplicate session and stale session cannot guess a tab", async page => {
  await page.evaluate(o => {
    cur.name = "mc-remote notes";
    term.workspaces({...o, listOk: true}); term.ws("fix-login");
  }, localFirst);
  assert.ok(await page.isVisible("#resolving"));
  await page.evaluate(o => {
    o.trees[0].resume = {session: "mc-remote"};
    term.ws("mc-remote"); term.workspaces(o);
  }, withRemote);
  assert.ok(await page.isVisible("#resolving"));
  await page.evaluate(o => { o.trees.at(-1)._stale = true; term.workspaces(o) }, withRemote);
  assert.ok(await page.isVisible("#resolving"));
  await page.click("#resolving button");
  await page.evaluate(o => term.workspaces(o), withRemote);
  assert.deepEqual((await posts(page, "open")).map(m => m.ws), [""]);
});
test("host switch: a native route unlocks early attachment, a bare session waits and follow creates nothing", async page => {
  const fresh = await cold(page.context().browser(), "?host=server");
  await fresh.evaluate(() => { term.ws("/w/review", {session: "mc-live"}); term.restore(null) });
  assert.ok(await fresh.isVisible("#resolving"), "session without a route");
  await fresh.evaluate(o => {
    o.trees[0].resume = {session: "mc-remote"};
    term.ws("mc-remote"); term.workspaces(o);
  }, localFirst);
  assert.ok(await fresh.isVisible("#resolving"), "bare session name can be present on both hosts");
  await fresh.evaluate(o => { term.follow("/w/no-tab"); term.workspaces(o) }, withRemote);
  assert.deepEqual(await posts(fresh, "open"), []);
  await fresh.evaluate(() => term.ws("/mac/app", {session: "mc-live", _runHost: "local"}));
  assert.deepEqual((await posts(fresh, "open")).map(m => [m.ws, m.session]), [["/mac/app", "mc-live"]]);
  assert.deepEqual(fresh._errs, []); await fresh.close();
});
test("host switch: first palette tab replaces a cold handoff, a pending open survives layout restore", async page => {
  for (const saved of [null, {tabs: [{ws: "/w/sidebar", tree: {s: "mc-saved"}}]}]) {
    const fresh = await cold(page.context().browser());
    await fresh.evaluate(restore => { term.ws("/w/review"); term.restore(restore) }, saved);
    assert.ok(await fresh.isVisible("#resolving"));
    if (!saved) await fresh.evaluate(() => term.runPaletteAction("openWsNewSet", "/w/fix-login"));
    await fresh.evaluate(o => term.workspaces(o), withRemote);
    assert.deepEqual((await posts(fresh, "open")).map(m => m.ws), saved ? ["/w/sidebar", "/w/review"] : ["/w/fix-login"]);
    assert.deepEqual(fresh._errs, []); await fresh.close();
  }
});
test("Chief's console that comes before the first trees waits for them, then attaches the live agent session", async page => {
  const b = page.context().browser(), fresh = await b.newPage({viewport: {width: 1200, height: 800}, colorScheme: "dark"});
  await fresh.addInitScript(() => { window.__posts = []; window.webkit = {messageHandlers: {term: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}} });
  await fresh.goto(page.url()); await fresh.waitForFunction(() => window.__posts.some(m => m.cmd === "ready"));
  await fresh.evaluate(() => { term.ws("review"); term.restore({tabs: []}) });  // the app sends it before the layout
  // The Mac sees the remote worktree but cannot report its sessions. Only the server can.
  await fresh.evaluate(t => term.workspaces({...t, hostsPending: true}), {...TREES, trees: TREES.trees.map(w =>
    w.path === "/w/review" ? {...w, nativeHost: false} : w)});
  assert.equal(await fresh.evaluate(() => tabs.length), 0, "one host's trees: still waiting, no plain shell");
  await fresh.evaluate(() => term.ws("/w/review"));  // a second request while a host is still out: it waits too
  assert.equal(await fresh.evaluate(() => tabs.length), 0, "a later request waits for every host as well");
  assert.equal((await posts(fresh, "open")).filter(o => o.session === "mc-1a2b3c4d").length, 0, "no trees yet: nothing to attach");
  await fresh.evaluate(o => { term.ws("/w/review"); term.workspaces({...o, listOk: false}) }, TREES);
  assert.ok(await fresh.isVisible("#resolving"), "target session listing incomplete");
  await fresh.evaluate(() => term.focus());  // the app focusing the Basement (toWorkspace): the waiting request opens the first tab
  assert.equal(await fresh.evaluate(() => tabs.length), 0, "no home shell while it waits");
  await fresh.evaluate(t => term.workspaces(t), {trees: TREES.trees.map(w => w.path === "/w/review" ? {...w, resume: {harness: "claude", session: "mc-1a2b3c4d"}} : w)});
  assert.equal((await posts(fresh, "open")).filter(o => o.session === "mc-1a2b3c4d").length, 1, "the first trees: the agent's session");
  assert.equal(await fresh.evaluate(() => tabs.length), 1, "no stray first shell beside it");
  // tmux didn't answer (no session listed): a kept pane is kept, not killed
  await fresh.evaluate(t => term.workspaces({...t, listOk: false}), TREES);
  await fresh.evaluate(() => closeTab(cur));
  assert.equal((await posts(fresh, "close")).pop().keep, true, "tmux unknown: keep the agent");
  await fresh.close();
});
// #537 changes the five-second deadline from opening on an unknown host to retrying.
// Check both recovery paths: the requested shell (no session), and an agent that was alive all along.
test("host switch: trees that never come retry every 5 s without opening, then recover exactly once", async page => {
  const b = page.context().browser(), fresh = await b.newPage({viewport: {width: 1200, height: 800}, colorScheme: "dark"});
  await fresh.addInitScript(() => { window.__posts = []; window.webkit = {messageHandlers: {term: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}} });
  await fresh.goto(page.url()); await fresh.waitForFunction(() => window.__posts.some(m => m.cmd === "ready"));
  await fresh.clock.install();
  await fresh.evaluate(() => { term.ws("/w/review"); term.restore({tabs: []}) });
  assert.equal(await fresh.evaluate(() => tabs.length), 0);
  await fresh.clock.fastForward(4000);
  assert.equal((await posts(fresh, "trees")).length, 0);
  for (const [elapsed, retries] of [[1100, 1], [5000, 2]]) {
    await fresh.clock.fastForward(elapsed);
    assert.equal((await posts(fresh, "trees")).length, retries);
    assert.equal((await posts(fresh, "open")).length, 0, "timeout cannot choose the default host");
    assert.equal(await fresh.evaluate(() => tabs.length), 0);
    assert.ok(await fresh.isVisible("#resolving"));
    assert.match(await fresh.textContent("#resolving"), /review/);
  }
  await fresh.evaluate(o => { term.workspaces(o); term.workspaces(o) }, TREES);
  await fresh.waitForFunction(() => tabs.length > 0, null, {timeout: 8000});
  await fresh.waitForTimeout(300);
  assert.deepEqual(await fresh.evaluate(() => tabs.map(t => t.ws)), ["/w/review"], "its own tab, no home shell beside it");
  await fresh.clock.fastForward(5100);
  assert.equal((await posts(fresh, "trees")).length, 2, "retry stops once resolved");
  assert.deepEqual((await posts(fresh, "open")).map(m => m.ws), ["/w/review"]);
  await fresh.close();
  const live = await cold(b, "?host=server");
  await live.clock.install();
  await live.evaluate(() => { term.ws("/w/review"); term.restore(null) });
  await live.clock.fastForward(5100);
  assert.equal((await posts(live, "open")).length, 0);
  await live.evaluate(o => { term.workspaces(o); term.workspaces(o) }, withRemote);
  assert.deepEqual((await posts(live, "open")).map(m => [m.ws, m.session]), [["/w/review", "mc-remote"]]);
  assert.deepEqual(live._errs, []); await live.close();
  // a name that matches nothing, with the Basement focused while it waited: the home shell comes after, not a blank window
  const blank = await b.newPage({viewport: {width: 1200, height: 800}, colorScheme: "dark"});
  await blank.addInitScript(() => { window.__posts = []; window.webkit = {messageHandlers: {term: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}} });
  await blank.goto(page.url()); await blank.waitForFunction(() => window.__posts.some(m => m.cmd === "ready"));
  await blank.evaluate(() => { term.ws("no-such-thing"); term.restore({tabs: []}); term.focus() });
  assert.equal(await blank.evaluate(() => tabs.length), 0);
  await blank.evaluate(t => term.workspaces(t), TREES);
  assert.equal(await blank.evaluate(() => tabs.length), 1, "focus's home shell, once the request opened nothing");
  await blank.close();
});
test("a restored kept pane closed before the first trees keeps its agent", async page => {
  const b = page.context().browser(), fresh = await b.newPage({viewport: {width: 1200, height: 800}, colorScheme: "dark"});
  await fresh.addInitScript(() => { window.__posts = []; window.webkit = {messageHandlers: {term: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}} });
  await fresh.goto(page.url()); await fresh.waitForFunction(() => window.__posts.some(m => m.cmd === "ready"));
  await fresh.evaluate(() => term.restore({cur: 0, tabs: [{ws: "/w/review", tree: {s: "mc-1a2b3c4d", keep: true}}, {ws: "/mac/app", tree: {s: "mc-5e6f7a8b", keep: true}}]}));
  await fresh.evaluate(() => closeTab(cur));
  assert.equal((await posts(fresh, "close")).pop().keep, true);
  // trees came, but without its worktree (that host's fetch failed): still unknown, kept
  await fresh.evaluate(t => term.workspaces(t), TREES);
  await fresh.evaluate(() => closeTab(latestTab(t => t.ws === "/mac/app")));
  assert.equal((await posts(fresh, "close")).pop().keep, true, "its host's trees missing: kept");
  // a worktree listed before and gone from fresh trees (greenlight's cleanup deleted it): its session ends
  await fresh.evaluate(t => term.workspaces(t), {trees: [...TREES.trees, {ade: "orca", project: "acme/app", name: "gone", path: "/w/gone", branch: "b", main: false, agent: "none"}]});
  await fresh.evaluate(() => { newTab("/w/gone", undefined, false, "mc-0d0d0d0d"); cur.focus.keep = true });
  await fresh.evaluate(t => term.workspaces(t), TREES);
  await fresh.evaluate(() => closeTab(latestTab(t => t.ws === "/w/gone")));
  assert.equal((await posts(fresh, "close")).pop().keep, undefined, "a deleted worktree's session ends");
  await fresh.close();
});
test("workspace listing history belongs to open tabs, even when a path is reused", async page => {
  const ws = "/w/review", absent = {trees: TREES.trees.filter(w => w.path !== ws)};
  const saved = () => page.evaluate(path => JSON.parse(snap()).tabs.filter(t => t.ws === path).map(t => !!t.listed), ws);
  const open = session => page.evaluate(({ws, session}) => {
    newTab(ws, undefined, false, session); cur.focus.keep = true; cur.focus.st = "idle";
  }, {ws, session});
  const send = listing => page.evaluate(t => term.workspaces(t), listing);
  await open("mc-1111aaaa");
  assert.deepEqual(await saved(), [true], "the tab opened after its workspace was listed");
  await send(absent);
  assert.deepEqual(await saved(), [], "a complete listing closed the deleted workspace");

  await open("mc-2222bbbb");
  await send(absent);
  assert.deepEqual(await saved(), [false], "the old listing cannot delete a new session at the same path");
  await page.evaluate(() => closeTab(cur));
  assert.equal((await posts(page, "close")).find(m => m.session === "mc-2222bbbb")?.keep, true, "unknown agent detaches safely");

  await open("mc-3333cccc");
  await send({...TREES, hostsPending: true});
  await send({...absent, listOk: false});
  await open("mc-4444dddd");
  assert.deepEqual(await saved(), [true, true], "sibling tabs retain the listing across a partial fetch");
  await send(absent);
  assert.deepEqual(await saved(), [], "both tabs close once all hosts confirm deletion");
});
test("a click in the page (sidebar, palette, card) on a worktree with a live agent still shows your own tab", async page => {
  await page.evaluate(t => term.workspaces(t), {trees: TREES.trees.map(w => w.path === "/w/review" ? {...w, resume: {harness: "claude", session: "mc-1a2b3c4d"}} : w)});
  await page.evaluate(() => { newTab("/w/review"); openWs("/w/review") });
  assert.equal((await posts(page, "open")).filter(o => o.session === "mc-1a2b3c4d").length, 0, "no agent tab from a click");
  assert.notEqual(await page.evaluate(() => cur.focus.session), "mc-1a2b3c4d");
});
test("Chief's console by a worktree's last part attaches only when one live agent's worktree ends that way", async page => {
  const mk = (path, session) => ({ade: "orca", project: "acme/" + path.split("/")[1], name: "api", path, branch: "b", main: false, agent: "working",
    resume: {harness: "claude", session}});
  await page.evaluate(t => term.workspaces(t), {trees: [mk("/a/api", "mc-aaaa1111"), mk("/b/api", "mc-bbbb2222")]});
  await page.evaluate(() => term.ws("api"));
  assert.equal((await posts(page, "open")).filter(o => /^mc-(aaaa1111|bbbb2222)$/.test(o.session)).length, 0, "two …/api: no guess");
  await page.evaluate(() => term.ws("mc-bbbb2222"));
  assert.equal((await posts(page, "open")).filter(o => o.session === "mc-bbbb2222").length, 1, "the session name is exact");
  await page.evaluate(t => term.workspaces(t), {trees: [{...mk("/a/api", "mc-aaaa1111"), agentSessions: ["mc-aaaa1111", "mc-eeee5555"]}]});
  await page.evaluate(() => term.ws("mc-eeee5555"));
  const second = (await posts(page, "open")).filter(o => o.session === "mc-eeee5555");
  assert.equal(second.length, 1, "a worktree's second agent, by its session name"); assert.equal(second[0].ws, "/a/api");
  await page.evaluate(t => term.workspaces(t), {trees: [mk("/c/web", "mc-cccc3333"), {...mk("/d/web", ""), agent: "none", resume: {}}]});
  await page.evaluate(() => term.ws("web"));
  assert.equal((await posts(page, "open")).filter(o => o.session === "mc-cccc3333").length, 0, "…/web twice, one with an agent: still no guess");
});
test("title omits list before term.workspaces arrives so boot never overwrites L1's project list with empty repos/paths", async page => {
  const b = page.context().browser(), fresh = await b.newPage({viewport: {width: 1200, height: 800}, colorScheme: "dark"});
  await fresh.addInitScript(() => { window.__posts = []; window.webkit = {messageHandlers: {term: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}} });
  await fresh.goto(PAGE);
  await fresh.waitForFunction(() => window.__posts.some(m => m.cmd === "ready"));
  await fresh.evaluate(p => term.projects(p), PROJ);
  assert.equal((await posts(fresh, "title")).some(m => "list" in m), false, "no partial list before treesIn");
  await fresh.evaluate(t => term.workspaces(t), TREES);
  const last = (await posts(fresh, "title")).pop();
  assert.ok(Array.isArray(last.list) && last.list.some(p => p.id === "p1" && p.repos.includes("acme/widgets")), "full list once treesIn");
  await fresh.close();
});

test("a repo's .greenlight.json: its project, and a window of it wears its look, hosts and host; Save to repo writes it", async page => {
  const cfg = {name: "Acme", look: {strip: "#112233", bg: "#000"}, host: "mini", hosts: ["mini"]};
  const trees = {trees: TREES.trees.map(w => w.name === "widgets" ? {...w, cfg} : w)};
  await page.evaluate(t => term.workspaces(t), trees);
  assert.ok((await groups(page)).includes("Acme"), "the file makes the project");
  const b = page.context().browser();
  page = await boot(b, null, "?host=devbox&hosts=" + encodeURIComponent('["mini","devbox","gpu"]') + "&only=" + encodeURIComponent('["pacme"]'), trees);
  assert.equal(await page.textContent("#shead .ttl"), "Acme");
  const strip = () => page.evaluate(() => document.documentElement.style.getPropertyValue("--strip"));
  assert.notEqual(await strip(), "#112233", "the app's colors until you say yes");
  assert.match(await page.textContent("#adopt"), /Wear the colors widgets checked in/);
  await page.click("#adopt button:has-text('No')");
  assert.ok(await page.$eval("#adopt", a => a.hidden)); assert.notEqual(await strip(), "#112233"); assert.equal((await lastSave(page)).lights, "default");
  await page.click("#shead [aria-label='Customize look']"); await page.click("#dlg button:has-text('Local Lights')");
  assert.equal(await strip(), "#112233", "the picker wears it after all"); await page.keyboard.press("Escape");
  await page.evaluate(() => { lights = null; offer() }); await page.click("#adopt button:has-text('Yes')");
  assert.equal(await strip(), "#112233"); assert.equal((await lastSave(page)).lights, "local");
  assert.equal(await page.evaluate(() => document.documentElement.style.getPropertyValue("--bg")) !== "#000", true, "never the terminal background");
  assert.equal((await posts(page, "open")).pop().ws, "@mini", "the first shell opens on its host");
  const hosts = await page.evaluate(() => ({cards: [...document.querySelectorAll("#tree .s-host .hc > .ws .wn")].map(x => x.textContent),
    chips: [...document.querySelectorAll("#tree .s-host .hchip")].map(x => x.textContent)}));
  assert.deepEqual(hosts, {cards: ["mini"], chips: ["Local"]}, "its hosts only (and Local, first of the idle ones)");
  await page.click("#shead [aria-label='Customize look']"); await page.fill("#dlg #look-ask", "x"); await page.click("#dlg button:has-text('Restyle')");
  await page.evaluate(() => term.looked('{"dark": {"accent": "#ff0000"}, "light": {"strip": "#f5f3ee", "fg": "url(x)"}}')); await page.keyboard.press("Escape");
  await page.click("#shead [aria-label='Customize look']"); await page.click("#dlg button:has-text('Save to widgets')");
  const w = (await posts(page, "tree")).pop();
  assert.equal(w.op, "cfg"); assert.equal(w.path, "/w/widgets");
  assert.deepEqual(JSON.parse(w.text), {...cfg, look: {dark: {strip: "#112233", accent: "#ff0000"}, light: {strip: "#f5f3ee"}}}, "a pair; the old flat look is its dark half");
  const saved = JSON.parse(w.text); await page.evaluate(o => term.tree(o), {op: "cfg", path: "/w/widgets", ok: true, cfg: saved});
  assert.deepEqual((await lastSave(page)).skin, {}, "the file has it now");
  assert.equal(await page.evaluate(() => document.documentElement.style.getPropertyValue("--accent")), "#ff0000");
  assert.deepEqual(page._errs, []); await page.close();
});

// Save to repo against the real dash.py and a real checkout: what the shared file holds after each click, not only what the page posts
test("Save to repo, on disk: only the palette you changed is written, in Dark and in Light, never your private colors; tooltip and toast name the file", async page => {
  const {execFileSync} = require("child_process");
  const b = page.context().browser(), tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "term-cfg-"))), home = path.join(tmp, "home"), repo = path.join(tmp, "widgets");
  const file = path.join(repo, ".greenlight/config.json"), env = {...process.env, GREENLIGHT_HOME: home, GREENLIGHT_ADE: "native", GREENLIGHT_USAGE: "off", GREENLIGHT_TMUX_SOCKET: "gl-cfg-" + process.pid};
  const dash = (args, input = "") => JSON.parse(execFileSync("python3", [path.join(__dirname, "../scripts/dash.py"), ...args], {env, input, encoding: "utf8"}));
  const LOOK = {dark: {strip: "#112233", o: "#aa5500"}, light: {strip: "#fefefe", g: "#118822"}}, disk = () => JSON.parse(fs.readFileSync(file, "utf8")).look;
  const reset = () => fs.writeFileSync(file, JSON.stringify({name: "Widgets", look: LOOK}));
  const open = async mode => {  // a window of the repo, wearing its colors, in this appearance
    const p = await boot(b, null, "?only=" + encodeURIComponent('["pwidgets"]'), dash(["trees"]));
    await p.emulateMedia({colorScheme: mode}); await p.waitForFunction(m => light === (m === "light"), mode);
    await p.click("#adopt button:has-text('Yes')"); await p.click("#shead [aria-label='Customize look']"); return p;
  };
  const strip = p => p.evaluate(() => document.documentElement.style.getPropertyValue("--strip"));
  const save = async p => {
    const btn = p.locator("#dlg button:has-text('Save to widgets')"), tip = await btn.getAttribute("title"); await btn.click();
    const m = (await posts(p, "tree")).pop(), res = dash(["tree", "cfg", m.path], m.text); assert.ok(res.ok, JSON.stringify(res));
    await p.evaluate(o => term.tree(o), res);
    assert.ok(tip.includes(file + ";"), `the tooltip names the file: ${tip}`); assert.match(await p.textContent("#toast"), /widgets\/\.greenlight\/config\.json/);
    return tip;
  };
  try {
    fs.mkdirSync(home); fs.mkdirSync(path.dirname(file), {recursive: true});
    execFileSync("git", ["init", "-q", "-b", "main", repo]); execFileSync("git", ["-C", repo, "remote", "add", "origin", "https://github.com/acme/widgets.git"]);
    execFileSync("git", ["-C", repo, "-c", "user.name=test", "-c", "user.email=test@localhost", "commit", "-q", "--allow-empty", "-m", "init"]);
    fs.writeFileSync(path.join(home, "repos.json"), JSON.stringify([repo])); fs.writeFileSync(path.join(home, "imported.json"), "{}"); reset();
    const PRES = await page.evaluate(() => ({dark: PRESETS[0].colors, light: PRESETS[0].light}));
    const override = v => dash(["task", "repo-config-set", "widgets"], JSON.stringify(v ? {key: "look", value: v} : {key: "look", reset: true}));
    const saveBtn = "#dlg button:has-text('Save to widgets')", STRIP = "#dlg input[aria-label='sidebar and tab strip background']", TEXT = "#dlg input[aria-label='chrome text']";
    for (const [mode, other, mine, theirs] of [["dark", "light", "#223344", "#abcdef"], ["light", "dark", "#eeddcc", "#0a0b0c"]]) {
      // your private strip in the palette you aren't looking at; the one you are looking at has a private text color
      reset(); override({[other]: {strip: theirs}, [mode]: {fg: "#777777"}});
      let p = await open(mode); assert.equal(await strip(p), LOOK[mode].strip);
      assert.ok(await p.isDisabled(saveBtn), `${mode}: nothing to save before an edit`); assert.match(await p.getAttribute(saveBtn, "title"), /change a color first/);
      await p.click("#dlg button:has-text('Default')"); assert.ok(await p.isDisabled(saveBtn), `${mode}: the app's colors never wipe the repo's`); await p.click("#dlg button:has-text('Local Lights')");
      // one color by hand
      await p.fill(STRIP, mine); assert.equal(await strip(p), mine, "live, and worn");
      const tip = await save(p); assert.ok(tip.includes(`your ${mode} colors`), tip);
      assert.deepEqual(disk(), {...LOOK, [mode]: {...LOOK[mode], strip: mine}}, `${mode}: a color by hand changes that color only`);
      assert.equal(await strip(p), mine, "still worn, from the file now"); assert.ok(await p.isDisabled(saveBtn), "saved: nothing left to write"); await p.close();
      // a premade look
      const PRE = PRES[mode];
      reset(); p = await open(mode); await p.locator("#dlg .dz button").first().click(); assert.equal(await strip(p), PRE.strip, `${mode}: a premade look is worn at once`);
      await save(p); assert.deepEqual(disk(), {...LOOK, [mode]: {...LOOK[mode], ...PRE}}, `${mode}: a premade look leaves the ${other} palette and your private strip alone`); await p.close();
      // an edit in each appearance: the second one doesn't drop the rest of its palette, and your override may change in between
      reset(); p = await open(mode); await p.fill(STRIP, mine); await p.keyboard.press("Escape");
      await p.emulateMedia({colorScheme: other}); await p.waitForFunction(m => light === (m === "light"), other);
      assert.equal(await strip(p), theirs, "the palette you haven't edited is still the repo's, your override over it");
      await p.click("#shead [aria-label='Customize look']"); await p.fill(TEXT, "#808080"); override(null);
      await p.evaluate(t => term.workspaces(t), dash(["trees"])); await save(p);
      assert.deepEqual(disk(), {[mode]: {...LOOK[mode], strip: mine}, [other]: {...LOOK[other], fg: "#808080"}}, `${mode} then ${other}: the two colors you set, nothing dropped, nothing private`);
      assert.deepEqual(p._errs, []); await p.close();
    }
    // a layout from before each half kept its own edits: its colors are worn, but not yours to save, nor after Undo
    reset(); override({dark: {o: "#c0ffee"}});
    const old1 = {lights: "own", skin: {strip: "#fefefe", o: "#c0ffee"}, skinLight: {}, skinHist: [{lights: "own", skin: {o: "#c0ffee"}}]}, only = "?only=" + encodeURIComponent('["pwidgets"]');
    let r = await boot(b, old1, only, dash(["trees"])); assert.equal(await strip(r), "#fefefe");
    await r.click("#shead [aria-label='Customize look']"); assert.ok(await r.isDisabled(saveBtn)); await r.fill(TEXT, "#dddddd"); await save(r);
    assert.deepEqual(disk(), {...LOOK, dark: {...LOOK.dark, fg: "#dddddd"}}); assert.ok(await r.isDisabled(saveBtn));
    assert.deepEqual(await r.evaluate(() => worn()), {strip: "#fefefe", o: "#c0ffee", fg: "#dddddd"}, "a save never changes what you wear"); await r.close();
    r = await boot(b, old1, only, dash(["trees"])); await r.click("#shead [aria-label='Customize look']"); await r.click("#dlg button:has-text('Undo')"); assert.ok(await r.isDisabled(saveBtn)); await r.close();
    r = await boot(b, {skin: {accent: "#008080"}}, only, dash(["trees"]));  // the oldest: only your edits, over the repo's look
    assert.equal(await strip(r), LOOK.dark.strip); reset(); await r.click("#shead [aria-label='Customize look']"); await save(r);
    assert.deepEqual(disk(), {...LOOK, dark: {...LOOK.dark, accent: "#008080"}}); await r.close();
    // a restyle that repeats what you wear, your private color too: only what it changed is yours
    reset(); r = await open("dark"); await r.evaluate(() => term.looked('{"dark": {"strip": "#112233", "o": "#C0FFEE", "accent": "#008080"}, "light": {"strip": "#FEFEFE"}}')); await save(r);
    assert.deepEqual(disk(), {...LOOK, dark: {...LOOK.dark, accent: "#008080"}});
    // the echo is of what you wore when you asked, though you've gone to Default since
    await r.close(); reset(); r = await open("dark"); assert.equal((await r.evaluate(() => worn())).o, "#c0ffee"); await r.fill("#dlg #look-ask", "teal"); await r.click("#dlg button:has-text('Restyle')"); await r.click("#dlg button:has-text('Default')");
    await r.evaluate(() => term.looked('{"dark": {"o": "#c0ffee", "accent": "#118888"}}'));
    assert.deepEqual(await r.evaluate(() => worn()), {o: "#c0ffee", accent: "#118888"}, "worn as answered, all the same"); await save(r); assert.deepEqual(disk(), {...LOOK, dark: {...LOOK.dark, accent: "#118888"}});
    // however your private color is written; and a design picked after you changed looks is worn as previewed
    await r.close(); override({dark: {o: "rgb(192, 255, 238)", r: "#c36"}}); reset(); r = await open("dark"); await r.fill("#dlg #look-ask", "/design teal"); await r.click("#dlg button:has-text('Restyle')");
    await r.click("#dlg .dz button:has-text('Plum')"); await r.evaluate(() => term.looked('[{"name": "Teal", "dark": {"strip": "#112233", "o": "#c0ffee", "r": "#cc3366", "accent": "#118888"}}]'));
    const seen = await r.evaluate(() => ({...preview})); await r.click("#dlg button.pri"); assert.deepEqual(await r.evaluate(() => worn()), seen, "Use this wears the preview"); assert.equal(seen.strip, "#112233");
    await r.click("#shead [aria-label='Customize look']"); await save(r); const {strip: _, ...plum} = await r.evaluate(() => PRESETS.find(o => o.name === "Plum").colors);
    assert.deepEqual(disk(), {...LOOK, dark: {...LOOK.dark, ...plum, accent: "#118888"}}, "neither private color, nor Plum's strip"); await r.close(); override({dark: {o: "#c0ffee"}}); reset(); r = await open("dark");
    // a save that fails keeps your colors, to try again
    await r.fill(TEXT, "#cccccc"); await r.click(saveBtn); assert.ok(await r.isDisabled(saveBtn), "one save at a time");
    await r.evaluate(p => term.tree({op: "cfg", path: p, error: "read-only"}), repo); assert.match(await r.textContent("#dlg"), /read-only/); await r.keyboard.press("Escape");
    await r.click("#shead [aria-label='Customize look']"); assert.equal(await r.isDisabled(saveBtn), false); assert.equal(await r.evaluate(() => skin.fg), "#cccccc");
    await r.click("#dlg button:has-text('Undo')");
    // a color set while the save is on its way stays yours, worn and unsaved
    await r.fill(TEXT, "#dddddd"); await r.click(saveBtn); const sent = (await posts(r, "tree")).pop(); await r.fill("#dlg input[aria-label='secondary text']", "#999999");
    await r.evaluate(o => term.tree(o), dash(["tree", "cfg", sent.path], sent.text));
    assert.deepEqual(await r.evaluate(() => ({lights, skin, skinLight})), {lights: "own", skin: {dim: "#999999"}, skinLight: {}}); assert.equal(await r.isDisabled(saveBtn), false); await r.close(); override(null);
    // no name in the file: Save writes just that, and a window in the app's colors stays in them
    fs.writeFileSync(file, JSON.stringify({look: LOOK})); r = await boot(b, {lights: "default"}, "?only=" + encodeURIComponent('["pteam"]'), dash(["trees"]));
    await r.evaluate(() => term.projects([{id: "pteam", name: "Team", repos: [trees[0].project], dirs: []}])); await r.click("#shead [aria-label='Customize look']");
    assert.match(await save(r), /Write the project's name to/); assert.deepEqual(JSON.parse(fs.readFileSync(file, "utf8")), {look: LOOK, name: "Team"});
    assert.equal(await r.evaluate(() => lights), "default"); await r.close();
    // a repo with a Light look only still offers it, in Dark too
    fs.writeFileSync(file, JSON.stringify({name: "Widgets", look: {light: LOOK.light}}));
    const p = await open("dark"); assert.equal(await p.isDisabled("#dlg button:has-text('Local Lights')"), false); await p.close();
    // the legacy file, when the repo has no other
    fs.rmSync(file); const old = path.join(repo, ".greenlight.json"); fs.writeFileSync(old, JSON.stringify({name: "Widgets", look: {strip: "#112233"}}));
    const l = await open("light"); await l.fill(STRIP, "#eeddcc"); assert.ok((await l.getAttribute(saveBtn, "title")).includes(old + ";"));
    const m = (await l.click(saveBtn), (await posts(l, "tree")).pop()); dash(["tree", "cfg", m.path], m.text);
    assert.deepEqual(JSON.parse(fs.readFileSync(old, "utf8")).look, {dark: {strip: "#112233"}, light: {strip: "#eeddcc"}}); await l.close();
  } finally { fs.rmSync(tmp, {recursive: true, force: true}) }
});

// the whole shared file after a color edit, not just its look: the page's name for the project may be your private one, trimmed or cut
test("Save to repo, on disk: a color edit never touches the project's name, however your private one is written", async page => {
  const {execFileSync} = require("child_process");
  const b = page.context().browser(), tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "term-name-"))), home = path.join(tmp, "home"), repo = path.join(tmp, "widgets");
  const file = path.join(repo, ".greenlight/config.json"), env = {...process.env, GREENLIGHT_HOME: home, GREENLIGHT_ADE: "native", GREENLIGHT_USAGE: "off", GREENLIGHT_TMUX_SOCKET: "gl-name-" + process.pid};
  const dash = (args, input = "") => JSON.parse(execFileSync("python3", [path.join(__dirname, "../scripts/dash.py"), ...args], {env, input, encoding: "utf8"}));
  const LOOK = {dark: {strip: "#112233"}, light: {strip: "#fefefe"}}, saveBtn = "#dlg button:has-text('Save to widgets')", STRIP = "#dlg input[aria-label='sidebar and tab strip background']";
  try {
    fs.mkdirSync(home); fs.mkdirSync(path.dirname(file), {recursive: true});
    execFileSync("git", ["init", "-q", "-b", "main", repo]); execFileSync("git", ["-C", repo, "remote", "add", "origin", "https://github.com/acme/widgets.git"]);
    execFileSync("git", ["-C", repo, "-c", "user.name=test", "-c", "user.email=test@localhost", "commit", "-q", "--allow-empty", "-m", "init"]);
    fs.writeFileSync(path.join(home, "repos.json"), JSON.stringify([repo])); fs.writeFileSync(path.join(home, "imported.json"), "{}");
    // [the file's name, your override's, your own project's in the app]
    for (const [theirs, mine, team] of [["Widgets", "Private Label "], ["Widgets", "Private " + "x".repeat(80)], ["Widgets", "WIDGETS"], ["Widgets ", null], [undefined, "Private Label "], ["Widgets", null, "Team"], ["Widgets", "", "Team"]]) {
      const why = JSON.stringify([theirs, mine, team]), want = {name: theirs, look: LOOK, host: "devbox"};
      fs.writeFileSync(file, JSON.stringify(want));
      dash(["task", "repo-config-set", "widgets"], JSON.stringify(mine == null ? {key: "name", reset: true} : {key: "name", value: mine}));
      const list = dash(["trees"]), p = await boot(b, null, "", list);
      if (team) await p.evaluate(n => term.projects([{id: "pteam", name: n, repos: [trees[0].project], dirs: []}]), team);
      const only = await p.evaluate(() => JSON.stringify([allP.find(p => p.home)?.id])); await p.close();
      const w = await boot(b, null, "?only=" + encodeURIComponent(only), list);
      if (team) await w.evaluate(n => term.projects([{id: "pteam", name: n, repos: [trees[0].project], dirs: []}]), team);
      await w.click("#adopt button:has-text('Yes')"); await w.click("#shead [aria-label='Customize look']");
      assert.ok(await w.isDisabled(saveBtn), `${why}: nothing to save before a color changes`);
      await w.fill(STRIP, "#223344"); assert.doesNotMatch(await w.getAttribute(saveBtn, "title"), /project's name/, why); await w.click(saveBtn);
      const m = (await posts(w, "tree")).pop(), res = dash(["tree", "cfg", m.path], m.text); assert.ok(res.ok, JSON.stringify(res));
      assert.deepEqual(JSON.parse(fs.readFileSync(file, "utf8")), JSON.parse(JSON.stringify({...want, look: {...LOOK, dark: {strip: "#223344"}}})), why);
      await w.evaluate(o => term.tree(o), res); assert.ok(await w.isDisabled(saveBtn), `${why}: nothing left to save`);
      assert.deepEqual(w._errs, []); await w.close();
    }
    // two checkouts with one folder name share a project: its name may come from your private override for the other one
    const other = path.join(tmp, "other/widgets"), want = {look: LOOK, host: "devbox"};
    execFileSync("git", ["clone", "-q", repo, other]); execFileSync("git", ["-C", other, "remote", "set-url", "origin", "https://github.com/other/widgets.git"]);
    fs.rmSync(path.join(home, "repos"), {recursive: true, force: true}); fs.mkdirSync(path.join(home, "repos"));
    fs.writeFileSync(path.join(home, "repos/other__widgets.json"), JSON.stringify({name: "Private Label"}));
    fs.writeFileSync(path.join(home, "repos.json"), JSON.stringify([repo, other])); fs.writeFileSync(file, JSON.stringify(want));
    const w = await boot(b, null, "?only=" + encodeURIComponent(JSON.stringify(["pprivate_label"])), dash(["trees"]));
    assert.deepEqual(await w.evaluate(() => allP.map(p => [p.name, p.home.path, p.home.cfg.name])), [["Private Label", repo, undefined]]);
    await w.click("#adopt button:has-text('Yes')"); await w.click("#shead [aria-label='Customize look']"); await w.fill(STRIP, "#223344"); await w.click(saveBtn);
    const m = (await posts(w, "tree")).pop(), res = dash(["tree", "cfg", m.path], m.text); assert.ok(res.ok, JSON.stringify(res));
    assert.deepEqual(JSON.parse(fs.readFileSync(file, "utf8")), {...want, look: {...LOOK, dark: {strip: "#223344"}}}, "another checkout's private name");
    assert.deepEqual(w._errs, []); await w.close();
  } finally { fs.rmSync(tmp, {recursive: true, force: true}) }
});

test("premade looks read in both appearances: text contrast on their own strip and on the dialogs", async page => {
  const bad = await page.evaluate(() => {
    const lum = c => { const [r, g, b] = [1, 3, 5].map(i => parseInt(c.slice(i, i + 2), 16) / 255).map(v => v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4); return 0.2126 * r + 0.7152 * g + 0.0722 * b };
    const cr = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05) };
    return PRESETS.flatMap(o => [["dark", o.colors, "#303030"], ["light", o.light, "#ffffff"]].flatMap(([m, c, sheet]) =>
      [["fg on strip", cr(c.fg, c.strip), 7], ["dim on strip", cr(c.dim, c.strip), 4.5], ["fg on a dialog", cr(c.fg, sheet), 7]].filter(([, got, min]) => got < min).map(([what, got]) => `${o.name} ${m}: ${what} ${got.toFixed(1)}`)));
  });
  assert.deepEqual(bad, []);
});

test("look in Light: a restyle, /design and Undo work on the light half; a dark edit made earlier is kept", async page => {
  const strip = () => page.evaluate(() => document.documentElement.style.getPropertyValue("--strip")), last = async () => { const {lights, skin, skinLight} = await lastSave(page); return {lights, skin, skinLight} };
  await page.click("#shead [aria-label='Customize look']"); await page.click("#dlg .dz button:has-text('Forest')");
  const forest = await page.evaluate(() => PRESETS[2].colors);
  await page.emulateMedia({colorScheme: "light"}); await page.waitForFunction(() => light);
  await page.fill("#dlg #look-ask", "warmer"); await page.click("#dlg button:has-text('Restyle')");
  assert.match((await posts(page, "look")).pop().text, /light is this window; dark is the same palette for a dark window/);
  await page.evaluate(() => term.looked('{"strip": "#f5f3ee"}'));
  assert.equal(await strip(), "#f5f3ee", "a single set is for the window you see");
  assert.deepEqual(await last(), {lights: "own", skin: forest, skinLight: {strip: "#f5f3ee"}});
  await page.click("#dlg button:has-text('Undo')"); assert.deepEqual(await last(), {lights: "own", skin: forest, skinLight: {}}, "Undo walks the light half back, and only it");
  await page.evaluate(() => term.looked('[{"name": "Fog", "dark": {"strip": "#101214"}, "light": {"strip": "#e8ebee"}}]'));
  assert.equal(await strip(), "#e8ebee", "a design previews its light half"); await page.click("#dlg button.pri");
  assert.deepEqual(await last(), {lights: "own", skin: {...forest, strip: "#101214"}, skinLight: {strip: "#e8ebee"}});
  // the appearance changes with the dialog open, or while a restyle runs: the tiles are the new half's, the answer goes to the half it was asked for
  await page.click("#shead [aria-label='Customize look']"); await page.emulateMedia({colorScheme: "dark"}); await page.waitForFunction(() => !light);
  await page.click("#dlg .dz button:has-text('Nord')"); assert.equal(await strip(), "#232833", "Dark's Nord, in Dark");
  await page.fill("#dlg #look-ask", "calm"); await page.click("#dlg button:has-text('Restyle')"); await page.emulateMedia({colorScheme: "light"}); await page.waitForFunction(() => light);
  await page.evaluate(() => term.looked('{"strip": "#202122"}')); assert.equal(await strip(), "#e8ebee"); assert.equal((await last()).skin.strip, "#202122");
  await page.click("#dlg button:has-text('Undo')"); await page.click("#dlg button:has-text('Undo')"); await page.keyboard.press("Escape");
  // a saved layout brings the pair back, Undo's steps too
  const st = await lastSave(page), again = await boot(page.context().browser(), st); await again.emulateMedia({colorScheme: "light"}); await again.waitForFunction(() => light);
  assert.equal(await again.evaluate(() => document.documentElement.style.getPropertyValue("--strip")), "#e8ebee");
  await again.evaluate(() => term.looked('{"dark": {"strip": "#101010"}}')); assert.match(await again.textContent("#toast"), /Couldn't restyle/, "a dark-only answer isn't put in the light half");
  await again.click("#shead [aria-label='Customize look']"); await again.click("#dlg button:has-text('Undo')");
  assert.deepEqual(await again.evaluate(() => ({lights, skin, skinLight, lookBase})), {lights: "own", skin: forest, skinLight: {}, lookBase: "default"}, "one step back: before the design");
  assert.deepEqual(page._errs, []); await again.close();
});

test("look: a prompt restyles the chrome (not the terminals), undo walks back, and it's saved", async page => {
  const strip = () => page.evaluate(() => document.documentElement.style.getPropertyValue("--strip"));
  const before = await strip(), theme = await page.evaluate(() => JSON.stringify([...panes.values()][0].t.options.theme));
  await page.click("#shead [aria-label='Customize look']"); await page.fill("#dlg #look-ask", "purple and moody"); await page.click("#dlg button:has-text('Restyle')");
  assert.match((await posts(page, "look")).pop().text, /purple and moody/);
  assert.equal(await page.textContent("#dlg button[type=submit]"), "Restyling…", "the dialog stays while Claude thinks, and says so");
  await page.evaluate(() => term.looked('Sure: ```json\n{"strip": "#2a1840", "accent": "#b48cff", "bg": "#000", "fg": "url(x)"}\n```'));
  assert.equal(await strip(), "#2a1840");
  assert.equal(await page.inputValue("#dlg #look-ask"), "purple and moody", "redrawn with the answer, the prompt kept"); assert.equal(await page.isEnabled("#dlg button:has-text('Restyle')"), true);
  assert.equal(await page.evaluate(() => document.documentElement.style.getPropertyValue("--bg")) !== "#000", true, "never the terminal background");
  assert.equal(await page.evaluate(() => JSON.stringify([...panes.values()][0].t.options.theme)), theme, "the terminals keep their colors");
  assert.deepEqual((await lastSave(page)).skin, {strip: "#2a1840", accent: "#b48cff"});
  await page.click("#toast button:has-text('Undo')");
  assert.equal(await strip(), before);
  assert.deepEqual((await lastSave(page)).skin, {});
  await page.evaluate(() => term.looked("no idea"));
  assert.match(await page.textContent("#toast"), /Couldn't restyle/);
  assert.match(await page.textContent("#toast"), /Couldn't restyle\. No usable colors/);
  await page.evaluate(() => term.looked("[]"));
  assert.match(await page.textContent("#toast"), /Couldn't design\. No usable colors/);
  assert.deepEqual(page._errs, []);
});

test("look: premade looks, worn at once; every color by hand, live, and Undo walks back", async page => {
  const v = k => page.evaluate(k => document.documentElement.style.getPropertyValue("--" + k), k);
  const before = await v("strip");
  await page.click("#shead [aria-label='Customize look']"); await page.fill("#dlg #look-ask", "keep me");
  assert.equal(await page.$$eval("#dlg .dz button", b => b.length), 8, "under the prompt");
  await page.click("#dlg .dz button:has-text('Ember')"); await page.click("#dlg .dz button:has-text('Forest')");
  assert.equal(await v("strip"), "#151d18", "worn at once"); assert.equal((await lastSave(page)).skin.strip, "#151d18"); assert.equal((await lastSave(page)).lights, "own");
  assert.equal(await page.inputValue("#dlg #look-ask"), "keep me", "the dialog stays, the prompt with it");
  assert.equal(await page.getAttribute("#dlg .dz button:has-text('Forest')", "aria-pressed"), "true");
  await page.click("#dlg button:has-text('Undo')"); assert.equal(await v("strip"), "#1f1714", "Undo walks back to Ember"); await page.keyboard.press("Escape");
  await page.click("#shead [aria-label='Customize look']"); await page.click("#dlg .dz button:has-text('Forest')");
  assert.equal(await page.$$eval("#dlg input[type=color]", i => i.length), 13);
  assert.equal(await page.inputValue("#dlg input[aria-label='sidebar and tab strip background']"), "#151d18");
  assert.match(await page.inputValue("#dlg input[aria-label='crashed or failed']"), /^#[0-9a-f]{6}$/, "a color-mix or default reads as hex too");
  await page.fill("#dlg input[aria-label='crashed or failed']", "#ff0000"); assert.equal(await v("r"), "#ff0000", "live, and worn");
  await page.click("#dlg button:has-text('Undo')"); assert.notEqual(await v("r"), "#ff0000", "Undo walks it back");
  await page.fill("#dlg input[aria-label='chrome text']", "#fafafa"); await page.click("#dlg button:has-text('Done')");
  assert.deepEqual((await lastSave(page)).skin, {...(await page.evaluate(() => PRESETS[2].colors)), fg: "#fafafa"});
  assert.notEqual(before, "#151d18"); assert.deepEqual(page._errs, []);
});

test("/design: a few options as cards; choosing one previews the whole window, Cancel puts it back, Use this keeps it", async page => {
  const strip = () => page.evaluate(() => document.documentElement.style.getPropertyValue("--strip"));
  const before = await strip();
  await page.click("#shead [aria-label='Customize look']"); await page.fill("#dlg #look-ask", "/design calm"); await page.click("#dlg button:has-text('Restyle')");
  const ask = (await posts(page, "look")).pop().text;
  assert.match(ask, /request: calm/); assert.match(ask, /JSON array/);
  const opts = [{name: "Fog", colors: {strip: "#1b1f24", fg: "#e6e6e6", accent: "#7aa2f7"}}, {name: "Ember <b>", colors: {strip: "#2a1a14", accent: "#ff8a4c", fg: "url(x)"}}, {name: "junk", colors: {nope: 1}}];
  await page.evaluate(o => term.looked("Here:\n" + JSON.stringify(o)), opts);
  assert.deepEqual(await page.$$eval("#dlg .dz button b", b => b.map(x => x.textContent)), ["Fog", "Ember <b>"], "an option with no usable colors is dropped; names are text");
  assert.equal(await strip(), "#1b1f24", "the first option previews at once");
  assert.ok(await page.$eval("#dlg .dz button", c => c.querySelector(".dots").getBoundingClientRect().bottom <= c.getBoundingClientRect().bottom), "the color dots sit inside the card");
  await page.click("#dlg .dz button:nth-child(2)"); assert.equal(await strip(), "#2a1a14");
  await page.click("#dlg button:has-text('Cancel')"); assert.equal(await strip(), before, "Cancel: back as it was");
  assert.deepEqual((await page.evaluate(() => skin)), {});
  await page.click("#shead [aria-label='Customize look']"); await page.fill("#dlg #look-ask", "/design"); await page.click("#dlg button:has-text('Restyle')");
  await page.evaluate(o => term.looked(JSON.stringify(o)), opts);
  await page.click("#dlg .dz button:nth-child(2)"); await page.click("#dlg button.pri");
  assert.deepEqual((await lastSave(page)).skin, {strip: "#2a1a14", accent: "#ff8a4c"});
  await page.click("#toast button:has-text('Undo')"); assert.equal(await strip(), before);
});

test("closeAll (an extra window's red button): every session back to the app, no close or hide posts", async page => {
  await page.keyboard.press("Meta+t"); await page.waitForFunction(() => window.__posts.filter(m => m.cmd === "open").length === 2);
  const sessions = (await posts(page, "open")).map(o => o.session);
  const before = (await page.evaluate(() => window.__posts.length));
  const out = await page.evaluate(() => term.closeAll());
  assert.deepEqual(out.map(o => o.session).sort(), sessions.sort());
  assert.equal(await page.evaluate(() => tabs.length + panes.size), 0, "no tabs or panes left (the window closes next, so the strip DOM is left as is)");
  await page.waitForTimeout(700);
  assert.deepEqual((await page.evaluate(n => window.__posts.slice(n).map(m => m.cmd), before)).filter(c => ["close", "hide", "save"].includes(c)), [], "Swift kills them; the page must not re-enter");
});

test("rows: the most urgent badge, MR/CI/threads/rebase chips (open MRs only)", async page => {
  const row = n => page.$eval(`#tree .ws:has-text('${n}')`, r => ({badge: r.querySelector(".badge")?.textContent || "",
    chips: [...r.querySelectorAll(".chip")].map(c => c.className.split(" ")[1] + ":" + c.textContent + ":" + c.title.split(":")[0])}));
  assert.deepEqual(await row("sidebar"), {badge: "Needs you", chips: ["k-g:!51:opened", "k-r::CI failed", "k-o:2:2 unresolved threads", "k-o::Needs a rebase"]});
  await page.click("#tree .grp.sec:has-text('Done')");
  assert.deepEqual(await row("shipped"), {badge: "", chips: ["k-p:!40:merged"]}, "a merged MR shows only its ref");
  assert.equal((await row("fix-login")).badge, "Working");
});

test("badges: Center's words and order (your move above a red MR, CI running reads as working)", async page => {
  const badge = w => page.evaluate(w => badge(w)?.[0] || "", w);
  assert.equal(await badge({state: "raised", mr: {state: "opened", pipeline: "failed"}}), "Your move");
  assert.equal(await badge({state: "needs", mr: {state: "opened", conflicts: true}}), "Needs you");
  assert.equal(await badge({state: "crashed"}), "Crashed");
  assert.equal(await badge({state: "working", agent: "none"}), "Working", "CI running: Center's working");
  assert.equal(await badge({state: "queued", mr: {state: "opened", conflicts: true}}), "Conflicts");
});

test("Center's parked, steward and asked states reach the sidebar", async page => {
  const badge = w => page.evaluate(w => badge(w)?.[0] || "", w);
  assert.equal(await badge({parked: true, state: "raised"}), "Parked", "parked: Center hides it; here it says so");
  assert.equal(await page.evaluate(() => badge({parked: true})[1]), "dim", "Parked uses the defined neutral tone");
  assert.equal(await badge({parked: true, agent: "waiting"}), "Needs you", "a live question still needs you");
  assert.equal(await badge({puck: "fix-login", state: "quiet"}), "");
  await page.evaluate(() => term.asked(["fix-login", 7]));
  assert.equal(await badge({puck: "fix-login", state: "quiet"}), "Needs you", "greenlight asked about it: lifted, as Center lifts it");
  await page.evaluate(() => term.workspaces({trees: [
    {ade: "orca", project: "p", name: "fix-login", puck: "fix-login", path: "/w/fix-login", branch: "a", state: "quiet"},
    {ade: "orca", project: "p", name: "later", path: "/w/later", branch: "b", state: "raised", parked: true},
    {ade: "orca", project: "p", name: "question", path: "/w/question", branch: "c", agent: "waiting", parked: true}]}));
  const secOf = name => page.evaluate(n => sideGroups().find(([, , m]) => [...m.values()].some(l => l.some(w => w.name === n)))[0], name);
  assert.equal(await secOf("fix-login"), "ws", "asked: listed with your workspaces, not under Waiting on others");
  assert.equal(await secOf("later"), "quiet", "parked: waits, not yours to move now");
  assert.equal(await secOf("question"), "ws", "a parked agent's live question needs you even before the scan gives it a state");
  assert.equal(await page.$eval(".s-ws .ws[data-k='w/w/question'] .badge", e => e.textContent), "Needs you");
  assert.deepEqual(await page.$$eval("#sfoot .fst", es => es.map(e => [e.title, e.firstChild.nextSibling.textContent])),
    [["Needs you", "2"], ["Waiting on others", "1"]], "footer agrees with asked, live waiting, and parked rows");
  const ch = (w) => page.evaluate(w => chips(w.mr, w).map(n => n.outerHTML).join(""), w), mr = {state: "opened", ref: "!1"};
  assert.match(await ch({mr, steward: true}), /Steward watching to merge/);
  assert.match(await ch({mr, steward: true, steward_drift: true}), /Steward paused/);
  assert.doesNotMatch(await ch({mr}), /Steward/);
});

test("step names: the same tables as dashboard.html (STEP_NAMES, STEP_DONE, OWNER_SAY)", async () => {
  const grab = (f, k) => { const m = fs.readFileSync(path.join(__dirname, "../app/", f), "utf8").match(new RegExp(`const ${k} = (\\{[^}]*\\});`));
    assert.ok(m, `${k} in ${f}`); return Function(`return ${m[1]}`)() };
  for (const k of ["STEP_NAMES", "STEP_DONE", "OWNER_SAY"]) assert.deepEqual(grab("terminal.html", k), grab("dashboard.html", k), `${k} drifted`);
});

test("term.follow before the layout is in: restore shows that workspace's tab over the saved one; none: the saved one", async page => {
  const b = page.context().browser(), tab = (ws, s) => ({ws, tree: {s, keep: true}});
  const two = {cur: 0, tabs: [tab("/w/review", "mc-1a2b3c4d"), tab("/mac/app", "mc-5e6f7a8b")]};
  const same = {cur: 1, tabs: [tab("/w/review", "mc-1a2b3c4d"), tab("/w/review", "mc-5e6f7a8b")]};  // the saved tab is that workspace's second
  for (const [saved, want, at] of [[two, "/mac/app", 1], [two, "/w/nowhere", 0], [same, "/w/review", 1]]) {
    const fresh = await b.newPage({viewport: {width: 1200, height: 800}, colorScheme: "dark"});
    await fresh.addInitScript(() => { window.__posts = []; window.webkit = {messageHandlers: {term: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}} });
    await fresh.goto(page.url()); await fresh.waitForFunction(() => window.__posts.some(m => m.cmd === "ready"));
    assert.equal(await fresh.evaluate(p => term.follow(p), want), false, "not restored yet: held");
    await fresh.evaluate(s => term.restore(s), saved);
    assert.equal(await fresh.evaluate(() => tabs.indexOf(cur)), at, want);
    assert.equal(await fresh.evaluate(() => tabs.length), 2, "no new tab");
    await fresh.close();
  }
});

test("term.follow: a plain switch down shows Center's workspace's tab, never opens one", async page => {
  await page.click("#tree .ws:has-text('fix-login')"); await page.waitForFunction(() => cur?.ws === "/w/fix-login");
  await page.click("#tree .ws:has-text('sidebar')"); await page.waitForFunction(() => cur?.ws === "/w/sidebar");
  const opens = (await posts(page, "open")).length;
  assert.equal(await page.evaluate(() => term.follow("/w/fix-login")), true);
  assert.equal(await page.evaluate(() => cur.ws), "/w/fix-login");
  assert.equal(await page.evaluate(() => term.follow("/w/review")), false, "no tab: stays put");
  assert.equal(await page.evaluate(() => [cur.ws, term.follow(""), term.follow(null)].join()), "/w/fix-login,false,false");
  await page.waitForTimeout(100);
  assert.equal((await posts(page, "open")).length, opens, "no new tab or shell");
});

test("a workspace opens a shell in its worktree; the strip shows only that workspace's tabs", async page => {
  await page.click("#tree .ws:has-text('fix-login')");
  const o = (await posts(page, "open")).pop();
  assert.equal(o.ws, "/w/fix-login");
  assert.equal(await strip(page), 1, "Local's tab isn't in fix-login's strip");
  await page.keyboard.press("Meta+t");
  assert.equal(await strip(page), 2);
  await page.click("#tree .ws:has-text('Local')");
  assert.equal(await strip(page), 1);
});

test("after a restart, a restored tab whose workspace was listed before and is gone now closes; one never listed stays", async page => {
  const saved = {tabs: [{ws: "/w/widgets", tree: {s: "mc-aaaa1111"}}, {ws: "/w/deleted", listed: true, tree: {s: "mc-bbbb2222"}},
    {ws: "/x/plain-dir", tree: {s: "mc-cccc3333"}}]};
  const again = await boot(page.context().browser(), saved);
  assert.deepEqual(await again.evaluate(() => tabs.map(t => t.ws)), ["/w/widgets", "/x/plain-dir"]);
  assert.equal((await posts(again, "close")).find(m => m.session === "mc-bbbb2222")?.keep, undefined, "its session ends");
  assert.equal(JSON.parse(await again.evaluate(() => snap())).tabs[0].listed, true, "a listed tab's flag saves with the layout");
  assert.deepEqual(again._errs, []); await again.close();
});
test("drag a tab along the strip to reorder it (issue 331): the sidebar, ⌘1–9 and the saved layout follow; other sets keep their places", async page => {
  page = await boot(page.context().browser(), null, "?side=1");  // sidebar already open: no slide moving the strip while it's measured
  await page.evaluate(() => {  // fix-login's set: a1 a2 a3, with sidebar's tab between a1 and a2 in tabs
    newTab("/w/fix-login"); cur.name = "a1"; newTab("/w/sidebar"); cur.name = "b1"; newTab("/w/fix-login"); cur.name = "a2"; newTab(); cur.name = "a3"; render() });
  const names = () => page.$$eval("#tabs .tab .nm", n => n.map(e => e.textContent));
  const side = () => page.$$eval(".tm .wn", n => n.map(e => e.textContent).filter(t => /^[ab]\d$/.test(t)));
  const order = () => page.evaluate(() => tabs.map(t => t.name).filter(Boolean));
  const at = async name => { const b = await page.$(`#tabs .tab:has(.nm:text-is("${name}"))`), r = await b.boundingBox(); return [r.x + r.width / 2, r.y + r.height / 2, r] };
  const drag = async (from, x, mid, dy = 0) => { const [fx, fy] = await at(from); await page.mouse.move(fx, fy); await page.mouse.down(); await page.mouse.move(x, fy + dy, {steps: 12});
    if (mid) await mid(); await page.mouse.up(); await page.waitForTimeout(250) };  // a drop glides into place over fast (150ms): measure after it
  const inTerm = () => page.evaluate(() => new Promise(r => setTimeout(() => r(!!document.activeElement?.closest("#stage")), 0)));
  assert.deepEqual(await names(), ["a1", "a2", "a3"]);
  const [, , last] = await at("a3");
  await drag("a1", last.x + last.width - 4, async () => {
    assert.equal(await page.$eval("#tabs .tab.drag .nm", e => e.textContent), "a1", "the dragged tab is lifted (elevation 2)");
    assert.deepEqual(await names(), ["a1", "a2", "a3"], "nothing is reordered until the drop");
    const mid = await page.evaluate(() => { const bar = $("tabs"), [a1, a2, a3] = bar.querySelectorAll(".tab");
      return {well: bar.classList.contains("dragging"), wellX: parseFloat(bar.style.getPropertyValue("--well-x")), a3end: a3.offsetLeft + a3.offsetWidth - a1.offsetWidth,
        slid: [a2, a3].every(t => parseFloat(t.style.translate) < 0), lift: getComputedStyle(a1).transform !== "none"} });
    assert.deepEqual({well: mid.well, slid: mid.slid, lift: mid.lift}, {well: true, slid: true, lift: true}, "the others slide aside, a well opens, the dragged tab lifts");
    assert.equal(mid.wellX, mid.a3end, "the well sits where a1 will land: the end of the strip");
    assert.equal(await page.$eval("#tabs .tab.on .nm", e => e.textContent), "a1", "dragging an inactive tab activates it immediately");
    assert.notEqual(await page.$eval("#tabs .tab.drag", e => getComputedStyle(e).backgroundColor), "rgba(0, 0, 0, 0)", "dragged tab keeps solid surface background");
  }, 24);
  assert.deepEqual(await names(), ["a2", "a3", "a1"], "a1 dropped at the end (even off-row)");
  assert.equal(await page.$$eval("#tabs .tab.drag", b => b.length), 0, "dropped: no tab stays lifted");
  assert.deepEqual(await side(), ["b1", "a2", "a3", "a1"], "the sidebar shows the same order");
  assert.deepEqual(await order(), ["a2", "b1", "a3", "a1"], "only the set's own slots in tabs move: b1 keeps its place");
  assert.equal(await page.$eval("#tabs .tab.on .nm", e => e.textContent), "a1", "the dragged tab is the one you're on");
  assert.equal(await inTerm(), true, "terminal keeps keyboard focus after L->R drop");
  assert.match(await page.$eval("#tabs .tab.on", b => b.title), /⌘3/, "⌘1–9 tooltips follow the strip");
  await page.keyboard.press("Meta+1"); assert.equal(await page.$eval("#tabs .tab.on .nm", e => e.textContent), "a2", "⌘1 switches to the new first tab");
  await page.keyboard.press("Meta+3"); assert.equal(await page.$eval("#tabs .tab.on .nm", e => e.textContent), "a1", "⌘3 switches to the new third tab");
  const [, , first] = await at("a2");
  await drag("a1", first.x + 4); assert.deepEqual(await names(), ["a1", "a2", "a3"], "and back to the front");
  assert.equal(await inTerm(), true, "terminal keeps keyboard focus after R->L drop");
  // inactive tab dragged R->L (insertBefore moves the dragged node itself): still activates and focuses terminal
  const [, , a1r] = await at("a1");
  await drag("a3", a1r.x + 4);
  assert.deepEqual(await names(), ["a3", "a1", "a2"], "inactive a3 dragged R->L to front");
  assert.equal(await page.$eval("#tabs .tab.on .nm", e => e.textContent), "a3", "inactive R->L drag still activates the dragged tab");
  assert.equal(await inTerm(), true, "terminal keeps keyboard focus after inactive R->L drag");
  // opening an overlay (⌘J) while pressing an inactive tab cancels the pending drag without stealing focus
  const [a1x, a1y] = await at("a1");
  await page.mouse.move(a1x, a1y); await page.mouse.down(); await page.keyboard.press("Meta+j");
  await page.mouse.move(a1x + 80, a1y, {steps: 6}); await page.mouse.up();
  assert.equal(await page.evaluate(() => !$("pal").hidden && document.activeElement?.id === "pq"), true, "⌘J palette keeps focus; pending drag cancelled");
  assert.deepEqual(await names(), ["a3", "a1", "a2"], "order unchanged when palette cancelled drag");
  await page.keyboard.press("Escape");
  const [a2x, a2y] = await at("a2");  // a press that barely moves is a click: it selects, nothing moves
  await page.mouse.move(a2x, a2y); await page.mouse.down(); await page.mouse.move(a2x + 2, a2y); await page.mouse.up();
  assert.deepEqual(await names(), ["a3", "a1", "a2"]); assert.equal(await page.$eval("#tabs .tab.on .nm", e => e.textContent), "a2");
  // the dragged tab rides under the pointer, and Esc mid-drag puts everything back
  const [a3x, a3y, a3r] = await at("a3");
  await page.mouse.move(a3x, a3y); await page.mouse.down(); await page.mouse.move(a3x + 30, a3y, {steps: 4}); await page.mouse.move(a3x + 200, a3y, {steps: 6});
  const rode = await page.evaluate(() => parseFloat($("tabs").querySelector(".tab.drag").style.translate));
  assert.ok(Math.abs(rode - 200) <= 1, `the dragged tab follows the pointer 1:1: ${rode}`);
  await page.keyboard.press("Escape"); await page.mouse.up();
  assert.deepEqual(await names(), ["a3", "a1", "a2"], "Esc cancels the drag: the order stays");
  assert.deepEqual(await page.evaluate(() => ({drag: !!$("tabs").querySelector(".tab.drag"), well: $("tabs").classList.contains("dragging"), moved: [...$("tabs").querySelectorAll(".tab")].some(t => t.style.translate)})),
    {drag: false, well: false, moved: false}, "and nothing stays lifted or shifted");
  await page.waitForTimeout(250); assert.ok(Math.abs((await at("a3"))[2].x - a3r.x) < 1, "a3 settles back in its slot");
  // save and restore the REORDERED order (different from initial ["a1", "b1", "a2", "a3"])
  const st = await lastSave(page);
  assert.deepEqual(st.tabs.map(t => t.name).filter(Boolean), ["a3", "b1", "a1", "a2"], "the layout saves the reordered order");
  const again = await boot(page.context().browser(), st);
  await again.evaluate(() => show(tabs.find(t => t.name === "a2")));
  assert.deepEqual(await again.$$eval("#tabs .tab .nm", n => n.map(e => e.textContent)), ["a3", "a1", "a2"], "restored in the reordered order");
  assert.deepEqual(await again.$$eval(".tm .wn", n => n.map(e => e.textContent).filter(t => /^[ab]\d$/.test(t))), ["b1", "a3", "a1", "a2"], "restored sidebar keeps the reordered order");
  // a tab switch mid-drag (⌘1) keeps the drag going: the dragged tab is no longer .on but keeps its own lift (.tab.drag's surface + e2)
  const [a1cx, a1cy] = await at("a1");
  await page.mouse.move(a1cx, a1cy); await page.mouse.down(); await page.mouse.move(a1cx + 6, a1cy + 24, {steps: 4});
  await page.keyboard.press("Meta+1");
  const lift = await page.evaluate(() => { const d = $("tabs").querySelector(".tab.drag"), o = $("tabs").querySelector(".tab.on"), cs = d && getComputedStyle(d);
    return !d ? "drag cancelled" : {on: d.classList.contains("on"), bg: cs.backgroundColor === getComputedStyle(o).backgroundColor, shadow: cs.boxShadow !== "none"} });
  await page.mouse.up();
  assert.deepEqual(lift, {on: false, bg: true, shadow: true}, "an inactive dragged tab still wears the surface fill and elevation 2");
  assert.deepEqual(await names(), ["a3", "a1", "a2"], "a drag that never passes a midpoint moves nothing");
  await page.keyboard.press("Meta+3");  // a2 active again for the × check at the end
  const ov = await boot(page.context().browser(), null, "?side=1");  // an overflowing strip
  await ov.evaluate(() => { for (let i = 1; i <= 14; i++) { newTab("/w/fix-login"); cur.name = `t${i}` } render() });
  // a tab pressed inside the left edge zone of a scrolled strip and nudged right doesn't auto-scroll toward the left edge
  const ovNames = () => ov.$$eval("#tabs .tab .nm", n => n.map(e => e.textContent));
  const before = await ovNames(), nb = await ov.evaluate(() => { const bar = $("tabs"), t5 = bar.querySelectorAll(".tab")[4]; bar.scrollLeft += t5.getBoundingClientRect().left - bar.getBoundingClientRect().left; const r = bar.getBoundingClientRect();
    return {x: r.left + 12, y: r.top + r.height / 2, sl: bar.scrollLeft, hit: !!document.elementFromPoint(r.left + 12, r.top + r.height / 2)?.closest(".tab")} });
  assert.ok(nb.sl > 0 && nb.hit, "the strip is scrolled and the press lands on a tab");
  await ov.mouse.move(nb.x, nb.y); await ov.mouse.down(); await ov.mouse.move(nb.x + 6, nb.y, {steps: 3}); await ov.waitForTimeout(300); await ov.mouse.up();
  assert.deepEqual(await ovNames(), before, "a nudge away from the edge zone moves nothing");
  assert.equal(await ov.evaluate(() => $("tabs").scrollLeft), nb.sl, "and nothing scrolls");
  // dragging a tab to the left edge auto-scrolls to the start and keeps it in view
  await ov.evaluate(() => { $("tabs").scrollLeft = $("tabs").scrollWidth });
  const t14b = await (await ov.$('#tabs .tab:has(.nm:text-is("t14"))')).boundingBox();
  const barB = await (await ov.$("#tabs")).boundingBox();
  // the edge scroll steps once a frame: on the page's clock, so 3 s is 3 s of frames however starved a loaded runner's WebKit is
  await ov.clock.install(); await ov.clock.pauseAt(await ov.evaluate(() => Date.now()) + 1000);
  await ov.mouse.move(t14b.x + t14b.width / 2, t14b.y + t14b.height / 2); await ov.mouse.down();
  await ov.mouse.move(barB.x + 6, t14b.y + t14b.height / 2, {steps: 10});
  await ov.clock.runFor(3000);
  assert.equal(await ov.evaluate(() => $("tabs").scrollLeft === 0 && parseFloat($("tabs").style.getPropertyValue("--well-x")) === $("tabs").querySelector(".tab").offsetLeft), true, "within 3 s the strip scrolls to the start, the well first");
  await ov.mouse.up(); await ov.clock.resume(); await ov.waitForTimeout(250);  // the drop settles over fast (150ms)
  const vis = await ov.evaluate(() => { const b = $("tabs").getBoundingClientRect(), t = $("tabs").querySelector(".tab.on").getBoundingClientRect();
    return t.left >= b.left - 1 && t.right <= b.right + 1 && $("tabs").querySelector(".tab .nm").textContent === "t14" });
  assert.equal(vis, true, "overflow drag to left edge auto-scrolls t14 to first and keeps it in view");
  assert.deepEqual(ov._errs, []); await ov.close();
  await page.click("#tabs .tab.on .x"); assert.deepEqual(await names(), ["a3", "a1"], "× still closes");
  assert.deepEqual(page._errs, []); assert.deepEqual(again._errs, []);
  await again.close(); await page.close();
});

test("drag a tab off the strip onto a pane: the half under the pointer lights up and the tab splits in there, layout and running terminals and all; a pane's header back to the strip makes it a tab again", async page => {
  page = await boot(page.context().browser(), null, "?side=1");
  await page.evaluate(() => { newTab("/w/fix-login"); cur.name = "a1"; newTab(); cur.name = "a2"; newTab("/w/fix-login"); cur.name = "a3"; split(cur.focus, false); show(tabs.find(t => t.name === "a2")); render();
    window.__ids = Object.fromEntries(tabs.filter(t => t.name).map(t => [t.name, paneOf(t).map(p => { p.box.__keep = true; return p.id })])) });
  const ids = await page.evaluate(() => window.__ids), opened = async () => (await posts(page, "open")).length, closed = async () => (await posts(page, "close")).length;
  const o0 = await opened(), c0 = await closed();
  const names = () => page.$$eval("#tabs .tab .nm", n => n.map(e => e.textContent));
  const tabAt = async name => { const r = await (await page.$(`#tabs .tab:has(.nm:text-is("${name}"))`)).boundingBox(); return [r.x + r.width / 2, r.y + r.height / 2] };
  const stage = await (await page.$("#stage")).boundingBox();
  const layout = () => page.evaluate(() => { const ser = n => n.classList.contains("pane") ? n._p.id : {col: n.classList.contains("col"), kids: [ser(n.children[0]), ser(n.children[2])]}; return ser(cur.r.firstElementChild) });
  // a1 dragged down over a2's pane, toward its left edge: the stage shows a2, its left half lights up; nothing moves until the drop
  let [fx, fy] = await tabAt("a1");
  await page.mouse.move(fx, fy); await page.mouse.down(); await page.mouse.move(fx, fy + 10, {steps: 3});
  await page.mouse.move(stage.x + 60, stage.y + stage.height / 2, {steps: 10});
  assert.deepEqual(await page.evaluate(() => ({on: cur.name, hint: !$("sph").hidden && $("sph").dataset.side, tabs: tabs.filter(t => t.name).length})), {on: "a2", hint: "left", tabs: 3},
    "off the strip: the tab it would go into shows, the pane's left half is lit, nothing has moved");
  const lit = await page.evaluate(() => { const h = $("sph").getBoundingClientRect(), b = cur.focus.box.getBoundingClientRect(); return Math.abs(h.width - b.width / 2) < 1 && Math.abs(h.left - b.left) < 1 && Math.abs(h.height - b.height) < 1 });
  assert.ok(lit, "the lit area is the pane's left half");
  await page.mouse.move(stage.x + stage.width / 2, stage.y + 40, {steps: 4});
  assert.equal(await page.$eval("#sph", h => h.dataset.side), "up", "toward the top edge: the top half");
  await page.mouse.move(stage.x + 60, stage.y + stage.height / 2, {steps: 4}); await page.mouse.up(); await page.waitForTimeout(200);
  assert.deepEqual(await names(), ["a2", "a3"], "a1 went into a2: its tab is gone");
  assert.deepEqual(await layout(), {col: false, kids: [ids.a1[0], ids.a2[0]]}, "a1's pane on the left, a2's on the right");
  assert.equal(await page.evaluate(() => $("sph").hidden), true, "the hint goes");
  assert.deepEqual([await opened() - o0, await closed() - c0], [0, 0], "no session closed or opened: the terminals kept running");
  assert.ok(await page.evaluate(id => panes.get(id).box.__keep && panes.get(id).tab === cur && cur.focus.id === id, ids.a1[0]), "the very same pane (DOM and terminal), now a2's and focused");
  // a3, already split, dragged onto the top half of a2's right pane: its whole layout goes in above it
  [fx, fy] = await tabAt("a3");
  await page.mouse.move(fx, fy); await page.mouse.down(); await page.mouse.move(fx, fy + 10, {steps: 3});
  const right = await page.evaluate(id => panes.get(id).box.getBoundingClientRect().toJSON(), ids.a2[0]);
  await page.mouse.move(right.x + right.width / 2, right.y + 30, {steps: 10});
  assert.equal(await page.$eval("#sph", h => h.dataset.side), "up"); await page.mouse.up(); await page.waitForTimeout(200);
  assert.deepEqual(await names(), ["a2"]);
  assert.deepEqual(await layout(), {col: false, kids: [ids.a1[0], {col: true, kids: [{col: false, kids: ids.a3}, ids.a2[0]]}]}, "a3's split above a2's pane, as it was");
  assert.deepEqual([await opened() - o0, await closed() - c0], [0, 0], "still no session closed or opened");
  const st = await lastSave(page);
  assert.equal(st.tabs.filter(t => t.name).length, 1, "the layout saves one tab");
  const again = await boot(page.context().browser(), st);
  await again.evaluate(() => show(tabs.find(t => t.name === "a2")));
  assert.equal(await again.evaluate(() => paneOf(cur).length), 4, "restored: all four panes in a2");
  assert.deepEqual(await again.evaluate(() => { const ser = n => n.classList.contains("pane") ? "p" : [n.classList.contains("col"), ser(n.children[0]), ser(n.children[2])]; return ser(cur.r.firstElementChild) }),
    [false, "p", [true, [false, "p", "p"], "p"]], "restored with the same splits");
  assert.deepEqual(again._errs, []); await again.close();
  // a pane's header dragged to the strip's front: its own tab again, first; the pane is the same one
  const head = await (await page.evaluate(id => { const r = panes.get(id).head.getBoundingClientRect(); return [r.x + 40, r.y + r.height / 2] }, ids.a3[1]));
  const front = await (await page.$("#tabs .tab")).boundingBox();
  await page.mouse.move(...head); await page.mouse.down(); await page.mouse.move(head[0] + 10, head[1] - 10, {steps: 3});
  assert.ok(await page.evaluate(id => panes.get(id).box.classList.contains("lift"), ids.a3[1]), "the dragged pane dims");
  await page.mouse.move(front.x + 6, front.y + front.height / 2, {steps: 10});
  assert.ok(await page.evaluate(() => $("tabs").classList.contains("pdrop") && parseFloat($("tabs").style.getPropertyValue("--drop-x")) === $("tabs").querySelector(".tab").offsetLeft), "a bar marks its place: before the first tab");
  await page.mouse.up(); await page.waitForTimeout(200);
  assert.equal(await page.evaluate(() => tabs.filter(t => t.ws === "/w/fix-login").length), 2, "a new tab");
  assert.deepEqual(await page.evaluate(id => { const p = panes.get(id); return {first: setTabs(p.tab)[0] === p.tab, on: cur === p.tab, kept: !!p.box.__keep, only: paneOf(p.tab).length, back: paneOf(tabs.find(t => t.name === "a2")).length} }, ids.a3[1]),
    {first: true, on: true, kept: true, only: 1, back: 3}, "the pane is the new first tab, open, the same pane; a2 keeps the other three");
  assert.deepEqual([await opened() - o0, await closed() - c0], [0, 0], "no session closed or opened");
  assert.equal(await page.evaluate(() => !!$("tabs").classList.contains("pdrop") || !!document.querySelector(".pane.lift")), false, "nothing stays marked");
  // a header dragged anywhere but the strip, or Esc: nothing moves
  await page.evaluate(() => show(tabs.find(t => t.name === "a2")));
  const h2 = await page.evaluate(id => { const r = panes.get(id).head.getBoundingClientRect(); return [r.x + 40, r.y + r.height / 2] }, ids.a2[0]);
  await page.mouse.move(...h2); await page.mouse.down(); await page.mouse.move(h2[0] + 100, h2[1] + 100, {steps: 6}); await page.mouse.up();
  assert.equal(await page.evaluate(() => paneOf(cur).length), 3, "dropped on the terminals: nothing moves");
  await page.mouse.move(...h2); await page.mouse.down(); await page.mouse.move(front.x + 6, front.y + front.height / 2, {steps: 6}); await page.keyboard.press("Escape"); await page.mouse.up();
  assert.equal(await page.evaluate(() => paneOf(cur).length), 3, "Esc on the strip: nothing moves");
  // never across workspaces (the strip is one set, so the drag can't offer it; the move itself refuses too)
  assert.equal(await page.evaluate(() => { newTab("/w/sidebar"); const s = cur; return mergeTab(s, tabs.find(t => t.name === "a2").focus, "left") }), false, "a tab never goes into another workspace's tab");
  // an auto-run's tab is never merged into or out of (autoRun closes it, panes and all, when its move is done); a hand-started job carries over
  const autoT = await page.evaluate(() => { const a2 = tabs.find(t => t.name === "a2"); newTab("/w/fix-login"); const t = cur; t.name = "au"; t.auto = {kind: "ci"}; split(t.focus, false);
    return {into: mergeTab(t, a2.focus, "left"), from: mergeTab(a2, t.focus, "left"), out: !!detachPane(t.focus, 0)} });
  assert.deepEqual(autoT, {into: false, from: false, out: false}, "an auto-run's tab stays whole");
  await page.evaluate(() => show(tabs.find(t => t.name === "a2")));
  const [ax, ay] = await tabAt("au");  // the auto-run's own tab pulled down: no pane lights, the stage stays on it
  await page.mouse.move(ax, ay); await page.mouse.down(); await page.mouse.move(ax, ay + 10, {steps: 3}); await page.mouse.move(stage.x + 60, stage.y + stage.height / 2, {steps: 8});
  assert.deepEqual(await page.evaluate(() => ({on: cur.name, hint: !!$("sph") && !$("sph").hidden})), {on: "au", hint: false}, "an auto-run's tab never goes into another");
  await page.mouse.up();
  assert.deepEqual(await page.evaluate(() => { const a2 = tabs.find(t => t.name === "a2"); newTab("/w/fix-login"); const j = cur; j.job = "ci"; show(a2); return mergeTab(j, a2.focus, "down") && a2.job }), "ci", "a hand-started move's job goes with its panes");
  // a peek at the host while off the strip isn't a visit: Back / Forward and the tabs' last use stay as they were
  await page.evaluate(() => { newTab("/w/fix-login"); cur.name = "pk"; show(tabs.find(t => t.name === "a2")) });
  const h0 = await page.evaluate(() => ({back: hist.back.length, used: tabs.map(t => t.used)}));
  const [px, py] = await tabAt("pk");
  await page.mouse.move(px, py); await page.mouse.down(); await page.mouse.move(px, py + 10, {steps: 3}); await page.mouse.move(stage.x + 60, stage.y + stage.height / 2, {steps: 8});
  assert.equal(await page.evaluate(() => cur.name), "a2", "off the strip: a2 shows");
  await page.keyboard.press("Escape"); await page.mouse.up();
  const h1 = await page.evaluate(() => ({on: cur.name, back: hist.back.length, used: tabs.map(t => t.used)}));
  assert.equal(h1.on, "pk", "Esc: back on the dragged tab");
  assert.equal(h1.back, h0.back + 1, "one visit (the press on pk), not the peek at a2 and back");
  // a lone tab in its set has nowhere to go: pulled down it stays a strip drag, no hint
  const [sx, sy] = await tabAt((await names())[0]);
  await page.mouse.move(sx, sy); await page.mouse.down(); await page.mouse.move(sx, sy + 200, {steps: 8});
  assert.equal(await page.evaluate(() => !$("sph") || $("sph").hidden), true, "no other tab in its set: no pane to light"); await page.mouse.up();
  assert.deepEqual(page._errs, []); await page.close();
});
// the sidebar's own drag (as issue 331's strip): a press on a row and a real mouse drag up or down
const sideRowAt = async (page, name, sel = ".tm:has(.wn:text-is(\"N\")), .grp.win:has(.gn:text-is(\"N\"))") => { const r = await (await page.$(`#tree :is(${sel.replaceAll("N", name)})`)).boundingBox(); return [r.x + r.width / 2, r.y + r.height / 2, r] };
const sideDragTo = async (page, from, y, mid, sel) => { const [fx, fy] = await sideRowAt(page, from, sel); await page.mouse.move(fx, fy); await page.mouse.down();
  await page.mouse.move(fx, y, {steps: 12}); if (mid) await mid(); await page.mouse.up(); await page.waitForTimeout(250) };
test("drag a terminal up or down the sidebar under its workspace: a tab within its set, past another set the whole set; never out of its workspace; it saves", async page => {
  page = await boot(page.context().browser(), null, "?side=1");
  await page.evaluate(() => {  // fix-login: set A (a1 a2) then set B (b1 b2), with sidebar's s1 between them in tabs
    newTab("/w/fix-login"); cur.name = "a1"; newTab(); cur.name = "a2"; newTab("/w/sidebar"); cur.name = "s1";
    newTab("/w/fix-login", undefined, true); cur.name = "b1"; newTab(); cur.name = "b2"; render() });
  const side = () => page.$$eval("#tree .tm .wn", n => n.map(e => e.textContent).filter(t => /^[abs]\d$/.test(t)));
  const order = () => page.evaluate(() => tabs.map(t => t.name).filter(Boolean));
  assert.deepEqual(await side(), ["s1", "a1", "a2", "b1", "b2"]);
  const [, , a1] = await sideRowAt(page, "a1");
  // a2 up over a1: within its set. Mid-drag nothing moves in tabs, a2 is lifted, a1 slides down; a render keeps it so
  await sideDragTo(page, "a2", a1.y + 4, async () => {
    const mid = await page.evaluate(() => { const r = n => [...$("tree").querySelectorAll(".tm")].find(e => e.querySelector(".wn")?.textContent === n);
      return {lifted: [...$("tree").querySelectorAll(".drag .wn")].map(e => e.textContent), a1: parseFloat(r("a1").style.translate.split(" ")[1]) === r("a2").offsetTop - r("a1").offsetTop, b1: r("b1").style.translate} });
    assert.deepEqual(mid, {lifted: ["a2"], a1: true, b1: ""}, "a2 lifts; a1 slides down to open its place; the other set stays");
    assert.deepEqual(await order(), ["a1", "a2", "s1", "b1", "b2"], "nothing moves until the drop");
    await page.evaluate(() => render());
    assert.deepEqual(await page.$$eval("#tree .drag .wn", n => n.map(e => e.textContent)), ["a2"], "a render mid-drag keeps it lifted");
    assert.ok(await page.evaluate(() => [...$("tree").querySelectorAll(".tm")].some(e => e.style.translate.includes("28px"))), "and the others aside");
  });
  assert.deepEqual(await side(), ["s1", "a2", "a1", "b1", "b2"], "a2 dropped above a1");
  assert.deepEqual(await order(), ["a2", "a1", "s1", "b1", "b2"], "only fix-login's slots in tabs changed: s1 keeps its place");
  assert.equal(await page.$$eval("#tree .drag", n => n.length), 0, "dropped: nothing stays lifted");
  await page.evaluate(() => show(tabs.find(t => t.name === "a1")));
  assert.deepEqual(await page.$$eval("#tabs .tab .nm", n => n.map(e => e.textContent)), ["a2", "a1"], "the strip follows");
  await page.keyboard.press("Meta+1"); assert.equal(await page.evaluate(() => cur.name), "a2", "⌘1 is the new first tab");
  // b2 dragged up past set A: the whole set B moves, b1 with it
  const [, , top] = await sideRowAt(page, "a2");
  await sideDragTo(page, "b2", top.y - 30, async () => {
    assert.deepEqual(await page.$$eval("#tree .drag .wn", n => n.map(e => e.textContent)), ["b1", "b2"], "out past its set, the whole set rides");
  });
  assert.deepEqual(await side(), ["s1", "b1", "b2", "a2", "a1"], "set B moved above set A, its own order kept");
  assert.deepEqual(await order(), ["b1", "b2", "s1", "a2", "a1"]);
  // dragged far down, past the workspace's end: it stays in fix-login, last
  await sideDragTo(page, "b1", (await sideRowAt(page, "b2"))[2].y + 300);
  assert.deepEqual(await side(), ["s1", "a2", "a1", "b1", "b2"], "set B at the end of fix-login, not in another workspace (sidebar, listed above it)");
  // Esc mid-drag puts it back; a press that barely moves is a click; double-click still renames
  const [x0, y0] = await sideRowAt(page, "a1");
  await page.mouse.move(x0, y0); await page.mouse.down(); await page.mouse.move(x0, y0 - 40, {steps: 6}); await page.keyboard.press("Escape"); await page.mouse.up();
  assert.deepEqual(await side(), ["s1", "a2", "a1", "b1", "b2"], "Esc: nothing moves");
  assert.deepEqual(await page.evaluate(() => ({drag: !!$("tree").querySelector(".drag"), moved: [...$("tree").querySelectorAll(".tm")].some(t => t.style.translate)})), {drag: false, moved: false}, "and nothing stays aside");
  await page.mouse.move(x0, y0); await page.mouse.down(); await page.mouse.move(x0, y0 + 2); await page.mouse.up();
  assert.equal(await page.evaluate(() => cur.name), "a1", "a press that barely moves is a click: it opens the terminal");
  await page.mouse.move(x0, y0); await page.mouse.down(); await page.mouse.move(x0, y0 - 40, {steps: 6}); await page.keyboard.press("Meta+j"); await page.mouse.up();
  assert.deepEqual(await side(), ["s1", "a2", "a1", "b1", "b2"], "an overlay opened mid-drag (⌘J): the drop doesn't land");
  await page.keyboard.press("Escape");
  await page.dblclick(`#tree .tm:has(.wn:text-is("b2"))`);
  assert.ok(await page.$("#tree .tm input"), "double-click still renames"); await page.keyboard.press("Escape");
  const st = await lastSave(page);
  assert.deepEqual(st.tabs.map(t => t.name).filter(Boolean), ["a2", "a1", "s1", "b1", "b2"], "the layout saves the order");
  const again = await boot(page.context().browser(), st);
  assert.deepEqual(await again.$$eval("#tree .tm .wn", n => n.map(e => e.textContent).filter(t => /^[abs]\d$/.test(t))), ["s1", "a2", "a1", "b1", "b2"], "restored in that order");
  assert.deepEqual(again._errs, []); await again.close();
  assert.deepEqual(page._errs, []); await page.close();
});
test("drag a terminal up or down under a host: a window with its tabs, or a lone tab, among the others; a window's tab within its window", async page => {
  page = await boot(page.context().browser(), null, "?host=devbox&hosts=" + encodeURIComponent(JSON.stringify(["mini", "devbox"])));
  const card = () => page.$$eval("#tree .hc[data-k='hc:@mini'] :is(.grp.win .gn, .tm .wn)", e => e.map(x => (x.closest(".grp") ? "W:" : "") + x.textContent));
  await page.click("#tree .hchip:has-text('mini')"); await page.evaluate(() => { cur.name = "w1" });
  await page.keyboard.press("Meta+t"); await page.evaluate(() => { cur.name = "w2" }); await page.keyboard.press("Meta+t"); await page.evaluate(() => { cur.name = "w3"; render() });
  await page.hover("#tree .hc .ws:has-text('mini')"); await page.click("#tree .hc .ws:has-text('mini') .ib"); await page.evaluate(() => { cur.name = "lone"; render() });
  assert.deepEqual(await card(), ["W:w3", "w1", "w2", "w3", "lone"]);
  // the lone tab above the window
  const [, , w] = await sideRowAt(page, "w3");
  await sideDragTo(page, "lone", w.y - 4, async () => {
    assert.deepEqual(await page.$$eval("#tree .hc .grp.win", g => g.map(x => parseFloat(x.style.translate.split(" ")[1]) > 0)), [true], "the window slides down to open its place");
  });
  assert.deepEqual(await card(), ["lone", "W:w3", "w1", "w2", "w3"], "the lone tab is first");
  // the window by its row, down below the lone tab: its tabs ride with it; the drop isn't a click (it doesn't fold)
  await sideDragTo(page, "w3", (await sideRowAt(page, "w3"))[2].y + 140, async () => {
    assert.deepEqual(await page.$$eval("#tree .hc .drag", n => n.length), 4, "the window's row and its three tabs ride together");
  });
  assert.deepEqual(await card(), ["lone", "W:w3", "w1", "w2", "w3"], "the window is last, its tabs with it");
  assert.equal(await page.$eval("#tree .hc .grp.win", g => g.getAttribute("aria-expanded")), "true", "the drop didn't fold the window");
  // a window's tab moves within its window; pulled far up it stays in it
  await sideDragTo(page, "w3", (await sideRowAt(page, "lone"))[2].y - 200, null, '.tm:has(.wn:text-is("N"))');
  assert.deepEqual(await card(), ["lone", "W:w3", "w3", "w1", "w2"], "w3 first in its window, not out of it");
  assert.deepEqual(await page.evaluate(() => setTabs(tabs.find(t => t.name === "w1")).map(t => t.name)), ["w3", "w1", "w2"], "the strip's order is the window's");
  // folded, the window moves as its one row
  await page.click("#tree .hc .grp.win");
  assert.deepEqual(await card(), ["lone", "W:w3"]);
  await sideDragTo(page, "w3", (await sideRowAt(page, "lone"))[2].y);
  assert.deepEqual(await card(), ["W:w3", "lone"], "a folded window moves too, and stays folded");
  assert.deepEqual(page._errs, []); await page.close();
});
test("the layout saves (splits by session) and a fresh page restores the same sessions", async page => {
  await page.click("#tree .ws:has-text('sidebar')");
  await page.keyboard.press("Meta+d");
  await page.waitForFunction(() => window.__posts.some(m => m.cmd === "save"), {timeout: 3000});
  const st = await lastSave(page);
  assert.equal(st.tabs.length, 2);
  const t = st.tabs[1];
  assert.equal(t.ws, "/w/sidebar"); assert.ok(t.tree.kids && t.tree.kids[0].s && t.tree.kids[1].s, JSON.stringify(t.tree));
  const again = await boot(page.context().browser(), st);
  const opened = (await posts(again, "open")).map(o => o.session).sort();
  assert.deepEqual(opened, [st.tabs[0].tree.s, ...t.tree.kids.map(k => k.s)].sort());
  assert.equal(await again.$$eval("#stage .split", s => s.length), 1);
  const st2 = await lastSave(again);
  assert.equal(st2, undefined, "restoring an unchanged layout doesn't rewrite it");
  await again.close();
});

test("ssh couldn't connect (255): the pane and layout stay, a key reconnects to the same session; a real exit closes it", async page => {
  const [o] = await posts(page, "open"), before = await lastSave(page);
  await page.evaluate(id => term.exited(id, 255), o.id);
  assert.equal(await page.$$eval("#stage .pane", p => p.length), 1);
  await page.click("#stage .t"); await page.keyboard.press("a");
  const again = (await posts(page, "open")).pop();
  assert.equal(again.session, o.session); assert.equal((await posts(page, "in")).length, 0, "the key only reconnects");
  assert.deepEqual(await lastSave(page), before, "the layout is unchanged");
  await page.evaluate(id => term.exited(id, 0), o.id);
  assert.equal((await posts(page, "close")).pop().session, o.session);
});

test("keys stay where you were typing: a shell ending in another tab, a workspace made behind a dialog, ⌘W over a dialog or the palette", async page => {
  const go = ws => page.click(`#tree .ws[data-k$="${ws}"]`), keys = async () => (await posts(page, "in")).filter(m => /^[a-z]$/.test(m.d)).map(m => m.id);
  const cards = () => page.evaluate(() => tabs.length);
  await go("/w/sidebar"); await page.evaluate(() => split(cur.focus));
  const a = await page.evaluate(() => cur.focus.id);
  await go("/w/review"); const here = await page.evaluate(() => cur.focus.id);
  await page.evaluate(id => term.exited(id, 0), a); await page.keyboard.type("ab");
  assert.deepEqual([await page.evaluate(() => cur.ws), (await keys()).slice(-2)], ["/w/review", [here, here]], "a split pane that ends in another tab leaves you where you are");
  await go("/w/sidebar"); assert.ok(await page.evaluate(() => panes.has(cur.focus.id)), "that tab's focus moved to the pane it has left");
  // a dialog keeps the keys when a workspace asked for earlier opens behind it
  await page.click("#shead button[aria-label='New workspace']"); await page.waitForSelector("#dlg:not([hidden]) textarea:focus");
  await page.keyboard.type("fix the "); const n = (await keys()).length, had = await cards();
  await page.evaluate(() => term.tree({op: "new", path: "/w/made", repo: "/w/widgets", ok: true})); await page.waitForTimeout(100);
  await page.keyboard.type("login");
  assert.equal(await page.$eval("#dlg textarea", x => x.value), "fix the login"); assert.equal((await keys()).length, n, "nothing went to a shell");
  assert.equal(await cards(), had + 1, "the new workspace did open");
  // ⌘W
  await page.evaluate(() => term.closeTab()); assert.equal(await cards(), had + 1, "⌘W with a dialog open closes no terminal");
  await page.keyboard.press("Escape"); await page.waitForFunction(() => cur.focus.box.contains(document.activeElement));
  await page.evaluate(() => { palette(true); term.closeTab() }); assert.equal(await cards(), had + 1, "nor with the palette open");
  await page.keyboard.press("Escape"); await page.evaluate(() => term.closeTab()); assert.equal(await cards(), had, "⌘W closes the tab once they're gone");
  // a renamed tab whose shell ends
  await page.evaluate(() => { newTab(cur.ws); term.runPaletteAction("renameTab") }); await page.waitForFunction(() => document.activeElement?.tagName === "INPUT");
  await page.evaluate(() => term.exited(cur.focus.id, 0)); await page.waitForTimeout(50);
  assert.ok(await page.evaluate(() => !editing && cur.focus.box.contains(document.activeElement)), "the next tab has the keys");
});

test("a terminal's deferred refocus doesn't take focus back from what took it next (⌘J, then Find… from the palette)", async page => {
  const after = js => page.evaluate(js => { eval(js); return new Promise(r => setTimeout(() => r(document.activeElement.id), 20)) }, js);
  assert.equal(await after("cur.focus.t.focus(); palette(true)"), "pq", "⌘J right after a pane took focus keeps the palette's input");
  await page.keyboard.press("Escape");
  assert.equal(await after("palette(true); palRun(() => find(true))"), "fq", "the palette's Find… keeps the find box");
  assert.equal(await after("term.focus()"), "fq", "a late term.focus() after a ride down does not steal focus from Find");
  assert.equal(await after("find(false); term.runPaletteAction('renameLocal'); term.focus()"), "", "term.focus() does not steal focus from an open dialog");
  assert.ok(await page.evaluate(() => !$("dlg").hidden && $("dlg").contains(document.activeElement)), "dialog input keeps focus after term.focus()");
  await page.keyboard.press("Escape");
  await page.evaluate(() => term.runPaletteAction("renameTab"));
  await page.waitForFunction(() => Boolean(editing) && document.activeElement?.tagName === "INPUT");
  await after("term.focus()");
  assert.ok(await page.evaluate(() => Boolean(editing) && document.activeElement?.tagName === "INPUT"), "inline tab rename stays open and focused after term.focus()");
  await page.keyboard.press("Escape");
  assert.equal(await after("cur.focus.t.focus()"), "", "a terminal's own focus still lands");
  assert.ok(await page.evaluate(() => cur.focus.box.contains(document.activeElement)));
});

test("⌘J: fuzzy jump to a workspace", async page => {
  await page.keyboard.press("Meta+j");
  assert.equal(await page.$eval("#pal", p => p.hidden), false);
  await page.keyboard.type("fxlg");
  assert.equal(await page.$eval("#pres .sel .m", m => m.textContent), "fix-login");
  await page.keyboard.press("Enter");
  assert.equal(await page.$eval("#pal", p => p.hidden), true);
  assert.equal((await posts(page, "open")).pop().ws, "/w/fix-login");
});

test("⌘J: MR number, title, description and people match; > lists actions; Esc clears, then closes", async page => {
  await page.evaluate(t => { t.trees[2].mr = {...t.trees[2].mr, title: "Sidebar polish", description: "Fixes the flaky devbox reconnect", by: {name: "odin"}, web_url: "https://x/51"}; term.workspaces(t) }, TREES);
  await page.keyboard.press("Meta+j");
  assert.equal(await page.$eval("#pv", p => p.querySelector(".k").textContent + "|" + !!p.querySelector("dt")), "Workspace|true", "preview: kind and facts");
  assert.equal(await page.$eval("#pres .gh", g => g.firstChild.textContent + "|" + g.lastChild.textContent), "Needs you|1", "empty query: what needs you first");
  const top = async q => { await page.fill("#pq", q); return page.$eval("#pres .hit", c => [c.querySelector(".m").textContent, c.querySelector(".sub").textContent]) };
  for (const q of ["51", "!51", "sidebar polish", "devbox reconnect", "odin"]) assert.equal((await top(q))[0], "sidebar", q);
  assert.match((await top("devbox"))[1], /^Description: .*devbox/, "says which field matched");
  assert.equal(await page.$$eval("#pres .hit button", b => b.map(x => x.textContent.split(" ")[0]).join()), "Jump,New,Open", "the top hit's moves");
  await page.keyboard.press("Escape"); assert.equal(await page.$eval("#pq", i => i.value), ""); assert.equal(await page.$eval("#pal", p => p.hidden), false, "Esc clears first");
  await page.keyboard.type(">"); assert.equal(await page.$eval("#pmode", m => m.hidden), false, "> is actions mode");
  await page.keyboard.type("split dow"); assert.equal(await page.$eval("#pres .sel .m", m => m.textContent), "Split down");
  await page.keyboard.press("Enter"); assert.equal(await page.evaluate(() => paneOf(cur).length), 2, "the action ran");
  await page.keyboard.press("Meta+j");
  assert.deepEqual([...new Set(await page.$$eval("#pres .r-ws .ic svg", d => d.map(x => parseFloat(getComputedStyle(x).height) + (x.getAttribute("aria-label") ? "" : " unlabeled"))))], [15], "every workspace row has a 15px, labelled state glyph (no stretched sidebar dots)");
  assert.equal(await page.$eval("#pv", p => getComputedStyle(p).display !== "none" && p.getBoundingClientRect().width), 290, "the preview pane stays beside the results");
  await page.keyboard.press("Tab");
  assert.deepEqual(await page.$$eval("#pres .r", r => [...new Set(r.map(x => x.classList[1]))]), ["r-tab"], "⇥: Terminals only");
  assert.equal(await page.$eval("#pres .r", r => getComputedStyle(r).flexDirection + getComputedStyle(r).height), "row32px", "rows (32, DESIGN.md §10.15) keep their own layout, not the sidebar's .tab/.ws");
  await page.keyboard.press("Escape"); assert.equal(await page.$eval("#pal", p => p.hidden), true, "Esc on empty closes");
});

test("auto names: quiet output asks once; a name you type stops it", async page => {
  const id = (await posts(page, "open"))[0].id;
  await page.evaluate(id => term.feed(id, btoa("\x1b]0;/Users/me/proj\x07$ ls\r\n")), id);
  await page.waitForTimeout(4300);
  const [n] = await posts(page, "name");
  assert.ok(n && n.auto, "an auto run went out");
  await page.evaluate(k => term.named(k, "proj files"), n.tab);
  assert.equal(await page.$eval("#tabs .tab.on .nm", e => e.textContent), "proj files");
  await page.dblclick("#tabs .tab.on .nm");
  await page.waitForSelector("#tabs input:focus");
  await page.keyboard.type("mine"); await page.keyboard.press("Enter");
  await page.evaluate(id => term.feed(id, btoa("\x1b]0;something else\x07more\r\n")), id);
  await page.waitForTimeout(4300);
  assert.equal((await posts(page, "name")).length, 1, "typed name: no more auto runs");
  assert.equal((await lastSave(page)).tabs[0].manual, true);
});

test("Name it with AI: no answer says so and keeps the name", async page => {
  await page.dblclick("#tabs .tab.on .nm");
  await page.waitForSelector("#tabs input:focus");
  await page.keyboard.type("mine"); await page.keyboard.press("Enter");
  await page.dblclick("#tabs .tab.on .nm");
  await page.click('#tabs [title="Name it with AI"], #tabs [aria-label="Name it with AI"]', {delay: 120});  // held as a hand does: the press must not close the field under it
  const n = (await posts(page, "name")).pop();
  assert.equal(n.auto, false);
  await page.evaluate(k => term.named(k, ""), n.tab);
  assert.equal(await page.$eval("#tabs .tab.on .nm", e => e.textContent), "mine");
  await page.waitForFunction(() => document.body.textContent.includes("Couldn’t name the tab with AI"));
  // a name typed while the model thinks stays
  await page.dblclick("#tabs .tab.on .nm");
  await page.click('#tabs [title="Name it with AI"], #tabs [aria-label="Name it with AI"]', {delay: 120});
  const late = (await posts(page, "name")).pop(); assert.equal(late.auto, false);
  await page.dblclick("#tabs .tab.on .nm"); await page.waitForSelector("#tabs input:focus");
  await page.keyboard.press("Meta+a"); await page.keyboard.type("typed since"); await page.keyboard.press("Enter");
  await page.evaluate(k => term.named(k, "the model's idea"), late.tab);
  assert.equal(await page.$eval("#tabs .tab.on .nm", e => e.textContent), "typed since");
});

test("tab icon: Claude's ✳ title, tmux's ⌬ for codex (not shown in the name), else the shell", async page => {
  const id = (await posts(page, "open"))[0].id, icon = () => page.$eval("#tabs .tab.on svg", e => e.outerHTML);
  assert.match(await icon(), /data-icon="terminal"/);
  await page.evaluate(id => term.feed(id, btoa(String.fromCharCode(...new TextEncoder().encode("\x1b]0;⌬ mr-5162\x07")))), id);
  await page.waitForFunction(() => document.querySelector("#tabs .tab.on .nm").textContent === "mr-5162");
  assert.match(await icon(), /data-icon="openai"/);
  await page.evaluate(id => term.feed(id, btoa(String.fromCharCode(...new TextEncoder().encode("\x1b]0;✳ fix it\x07")))), id);
  await page.waitForFunction(() => document.querySelector("#tabs .tab.on .nm").textContent === "fix it");
  assert.match(await icon(), /data-icon="claude"[^>]*|ic-claude/);
  // the sidebar row renames too, and a typed name sticks: titles and auto-naming never overwrite it
  await page.dblclick("#tree .tm.on .wn"); await page.waitForSelector("#tree .tm input:focus");
  await page.keyboard.type("Codex review"); await page.keyboard.press("Enter");
  assert.equal(await page.$eval("#tree .tm.on .wn", e => e.textContent), "Codex review");
  await page.evaluate(id => term.feed(id, btoa("\x1b]0;Codex Agent\x07")), id);
  await page.waitForTimeout(4300);
  assert.equal(await page.$eval("#tabs .tab.on .nm", e => e.textContent), "Codex review");
  assert.equal(await page.$eval("#tree .tm.on .wn", e => e.textContent), "Codex review");
  assert.ok(!(await posts(page, "name")).some(n => n.auto), "a typed name: no auto runs");
  assert.equal((await lastSave(page)).tabs[0].manual, true);
});

test("alerts: Claude's spinner line going away in a tab you're not on marks it Finished and pings once; read as a question, one toast whose Show opens it", async page => {
  const id = (await posts(page, "open"))[0].id, feed = s => page.evaluate(([id, s]) => term.feed(id, btoa(String.fromCharCode(...new TextEncoder().encode(s)))), [id, s]);
  await page.evaluate(() => newTab()); await page.waitForTimeout(200);
  await feed("\x1b]0;✳ Fix it\x07\r\n❯ Write a poem… (2 lines)\r\n"); await page.waitForTimeout(700);
  await feed("✶\x1b[CSkedaddling…\r\n"); await page.waitForTimeout(700);  // as tmux draws it: the space skipped, no timer in its first second
  assert.equal((await posts(page, "notify")).length, 0, "the prompt you typed isn't the spinner; working isn't done");
  await page.evaluate(() => { TURN_QUIET = 300 });
  await feed("\x1b[1A\x1b[2K✻ Churned for 3s · done\r\n"); await page.waitForTimeout(1100);
  const [ask] = await posts(page, "turn");
  assert.ok(ask && /^mc-/.test(ask.session), "a quiet spinner: greenlight is asked how the turn ended");
  assert.ok(await page.$eval("#toast", t => t.hidden), "no ping until it answers");
  await page.evaluate(s => term.turn({session: s, state: "finished", prob: 0.9}), ask.session); await page.waitForTimeout(100);
  assert.deepEqual(await page.evaluate(id => [panes.get(id).bell, panes.get(id).why], id), [true, "Finished"], "its tab says so");
  assert.equal((await posts(page, "notify")).length, 0, "the window has focus: a toast, not a notification");
  assert.equal(await page.$eval("#toast", t => t.hidden ? "" : t.querySelector("b").textContent + "|" + t.querySelector("button").textContent), "Local finished|Show");
  // the page used to send the Dock this count; the Dock now follows the menu bar, and the header still counts it
  assert.equal(await page.$eval("#shead .wait", w => w.hidden ? "" : w.textContent.trim()), "1");
  assert.equal((await posts(page, "badge")).length, 0, "the page sends the Dock no count");
  // the same turn end read as a question: the window has focus, so a toast, not a notification, and its Show goes to that tab
  await page.click("#shead .wait"); assert.equal(await page.evaluate(() => cur.focus.id), id);
  assert.ok(await page.$eval("#shead .wait", w => w.hidden), "visited: nothing waits");
  await page.evaluate(() => newTab()); await page.waitForTimeout(200);
  await feed("✶\x1b[CSkedaddling…\r\n"); await page.waitForTimeout(700);
  await feed("\x1b[1A\x1b[2K✻ Churned for 3s · done\r\n");
  for (let i = 0; i < 100 && (await posts(page, "turn")).length < 2; i++) await page.waitForTimeout(100);
  assert.equal((await posts(page, "turn")).length, 2);
  await page.evaluate(s => term.turn({session: s, state: "waiting_for_user", prob: 0.9}), ask.session); await page.waitForTimeout(100);
  assert.equal((await posts(page, "notify")).length, 0, "the window has focus: a toast, not a notification");
  assert.equal(await page.$eval("#toast", t => t.hidden ? "" : t.querySelector("b").textContent + "|" + t.querySelector("button").textContent), "Local is asking a question|Show");
  assert.equal(await page.$eval("#shead .wait", w => w.hidden ? "" : w.textContent.trim()), "1");
  await page.click("#toast button:has-text('Show')");
  assert.equal(await page.evaluate(() => cur.focus.id), id, "Show opens the tab that asks");
});

test("alerts: a finish is one toast per turn, however often its idle pane rings, and never covers another agent's question", async page => {
  const pane = async ws => { await page.click(`#tree .ws:has-text('${ws}')`); await page.waitForFunction(w => cur?.ws === "/w/" + w, ws); return page.evaluate(() => ({id: cur.focus.id, session: cur.focus.session})) };
  const a = await pane("fix-login"), b = await pane("review"); await pane("sidebar");
  await page.evaluate(() => { TURN_QUIET = 100 });
  const feed = (p, s) => page.evaluate(([id, s]) => term.feed(id, btoa(String.fromCharCode(...new TextEncoder().encode(s)))), [p.id, s]);
  const toastNow = () => page.$eval("#toast", t => t.hidden ? "" : t.querySelector("b").textContent), hide = () => page.evaluate(() => { $("toast").hidden = true });
  const state = (p, state) => page.evaluate(([t, s, state]) => term.workspaces({trees: t, panes: {[s]: {state, agent: "claude", title: "✳ Fix it", msg: state === "waiting" ? "Which one?" : ""}}}), [TREES.trees, p.session, state]);
  const read = async p => { const n = (await posts(page, "turn")).filter(t => t.session === p.session).length; await page.evaluate(s => term.turn({session: s, state: "finished", prob: 0.9}), p.session); return n };
  const finish = async p => { await page.evaluate(id => { panes.get(id).idleAt = 0 }, p.id); await state(p, "working");  // as if idle for over 15 s: a poll sooner is ignored
    await page.waitForTimeout(5); await state(p, "done"); return read(p) };
  assert.equal(await finish(a), 1, "the turn's end is read"); assert.equal(await toastNow(), "fix-login finished");
  await hide(); await feed(a, "\x07");
  assert.equal(await read(a), 2, "a bell in the idle pane is read again"); assert.equal(await toastNow(), "", "the same finish has no second toast");
  assert.equal(await finish(a), 3); assert.equal(await toastNow(), "fix-login finished", "the next turn's finish has its own, unvisited or not");
  await state(b, "working"); await state(b, "waiting"); assert.equal(await toastNow(), "review is asking a question", "a question replaces a finish");
  assert.equal(await finish(a), 4); assert.equal(await toastNow(), "review is asking a question", "another agent's finish leaves the question up");
  assert.equal(await page.evaluate(id => panes.get(id).why, a.id), "Finished", "its tab still says so");
  await page.click("#toast button:has-text('Show')"); assert.equal(await page.evaluate(() => cur.focus.id), b.id, "Show opens the one that asks");
  assert.equal(await finish(a), 5); assert.equal(await toastNow(), "fix-login finished", "once the question's toast is gone, finishes show again");
});

test("alerts: says is silent, a finish is only a toast and only while focused; an agent that can't go on right after still notifies, once", async page => {
  await page.click("#tree .ws:has-text('fix-login')"); await page.waitForFunction(() => cur?.ws === "/w/fix-login");
  const {id, session} = await page.evaluate(() => ({id: cur.focus.id, session: cur.focus.session}));
  await page.click("#tree .ws:has-text('sidebar')"); await page.waitForFunction(() => cur?.ws === "/w/sidebar");
  const feed = s => page.evaluate(([id, s]) => term.feed(id, btoa(String.fromCharCode(...new TextEncoder().encode(s)))), [id, s]), kinds = async () => (await posts(page, "notify")).map(n => n.kind);
  const waiting = () => page.evaluate(([t, s]) => { for (const state of ["working", "waiting"]) term.workspaces({trees: t, panes: {[s]: {state, agent: "claude", msg: "Which one?"}}}) }, [TREES.trees, session]);
  await feed("\x1b]777;notify;Build;all green\x07");
  assert.ok(await page.$eval("#toast", t => t.hidden), "focused: no toast"); assert.ok(await page.evaluate(id => panes.get(id).bell, id), "the tab is marked");
  const toastAfter = what => page.evaluate(([id, what]) => { ping(panes.get(id), what, "x", what === "is asking" ? "Asking" : "Finished"); return $("toast").querySelector("b").textContent }, [id, what]);
  assert.equal(await toastAfter("Claude finished"), "fix-login finished", "focused: a finish is a toast");
  assert.equal(await toastAfter("is asking"), "fix-login is asking a question", "a question right after a finish still gets its toast");
  assert.equal(await toastAfter("Claude finished"), "fix-login is asking a question", "a finish right after a question doesn't cover it");
  assert.equal((await posts(page, "notify")).length, 0, "focused: toasts only");
  await page.evaluate(id => { const p = panes.get(id); p.bell = p.told = p.wait = false; pinged.clear(); $("toast").hidden = true }, id);
  await page.evaluate(() => { document.hasFocus = () => false });
  await feed("\x1b]9;all green\x07"); await page.evaluate(id => ping(panes.get(id), "Claude finished", "x"), id);
  assert.deepEqual(await kinds(), [], "in the background: no notification");
  assert.ok(await page.$eval("#toast", t => t.hidden), "nor a toast");
  await waiting(); assert.deepEqual(await kinds(), ["agent-waiting"], "the bell a silent finish left doesn't swallow it, nor does the 10 s limit");
  await feed("\x1b]9;still here\x07"); await waiting();
  assert.deepEqual(await kinds(), ["agent-waiting"], "told once: the same bell doesn't tell you again");
  // a bare bell on an idle pane: this Mac's or the server's agent asks for a turn reading (silent on finished, notifies on rate_limited); another host notifies right away
  await page.evaluate(id => { const p = panes.get(id); p.bell = p.told = p.wait = false; p.st = "idle"; pinged.clear() }, id);
  const turnsBefore = (await posts(page, "turn")).length;
  await feed("\x1b]0;✳ Fix it\x07\x07");
  assert.deepEqual(await kinds(), ["agent-waiting"], "a bare bell greenlight will read stays silent until classified");
  const turnsAfter = await posts(page, "turn");
  assert.equal(turnsAfter.length, turnsBefore + 1, "an idle pane's bare bell requests a turn classification");
  assert.equal(turnsAfter.at(-1).session, session);
  await page.evaluate(s => term.turn({session: s, state: "rate_limited", prob: 0.9}), session);
  assert.deepEqual(await kinds(), ["agent-waiting", "agent-waiting"], "rate-limited reading after an idle bare bell notifies");
  // a throttled alert inside the 10 s window must not set p.told so a subsequent syncPanes waiting poll after 10 s still notifies
  await page.evaluate(id => { const p = panes.get(id); p.bell = false; p.wait = false; pinged.set(id, Date.now()); ping(p, "is asking", "Q2", "Asking") }, id);
  assert.equal(await page.evaluate(id => panes.get(id).told, id), false, "throttled alert leaves p.told false");
  assert.deepEqual(await kinds(), ["agent-waiting", "agent-waiting"], "throttled alert did not notify");
  await page.evaluate(([id, t, s]) => { pinged.set(id, Date.now() - 15e3); term.workspaces({trees: t, panes: {[s]: {state: "waiting", agent: "claude", msg: "Q2"}}}) }, [id, TREES.trees, session]);
  assert.deepEqual(await kinds(), ["agent-waiting", "agent-waiting", "agent-waiting"], "after throttle expires, syncPanes waiting still notifies");
  // idle supported-host agent receiving OSC 9 asks for a turn reading (silent on finished, notifies on waiting_for_user)
  await page.evaluate(id => { const p = panes.get(id); p.bell = p.told = p.wait = false; p.st = "idle"; pinged.clear() }, id);
  const oscTurnsBefore = (await posts(page, "turn")).length;
  await feed("\x1b]9;Approval requested: git push\x07");
  assert.deepEqual(await kinds(), ["agent-waiting", "agent-waiting", "agent-waiting"], "supported-host OSC 9 stays silent until turn reading classifies it");
  const oscTurnsAfter = await posts(page, "turn");
  assert.equal(oscTurnsAfter.length, oscTurnsBefore + 1, "idle supported-host agent OSC 9 triggers turn classification");
  await page.evaluate(s => term.turn({session: s, state: "waiting_for_user", prob: 0.9}), session);
  assert.deepEqual(await kinds(), ["agent-waiting", "agent-waiting", "agent-waiting", "agent-waiting"], "waiting_for_user after OSC 9 notifies");
  // unread host (@elsewhere): bare bell and OSC 9 notify right away (greenlight cannot read its screen)
  await page.evaluate(id => { const p = panes.get(id); p.bell = p.told = false; p.st = "idle"; pinged.clear(); p.tab.ws = "@elsewhere" }, id);
  await feed("\x07"); assert.deepEqual(await kinds(), ["agent-waiting", "agent-waiting", "agent-waiting", "agent-waiting", "agent-waiting"], "a bell nobody reads: it may be a question");
  await page.evaluate(id => { const p = panes.get(id); p.bell = p.told = false; p.st = "idle"; pinged.clear() }, id);
  await feed("\x1b]9;Approval requested: run tests\x07");
  const oscNote = (await posts(page, "notify")).at(-1);
  assert.deepEqual([oscNote.kind, oscNote.title, oscNote.body], ["agent-waiting", "elsewhere: needs you", "Approval requested: run tests"], "unread-host OSC 9 notifies immediately");
  assert.equal(await page.evaluate(id => panes.get(id).why, id), "Asking");
});

test("alerts: an agent on another host (@mini, no greenlight scripts) notifies as Stopped when its turn ends, and preserves Asking on OSC 9", async page => {
  await page.evaluate(() => { openWs("@mini"); TURN_QUIET = 200 });
  await page.waitForFunction(() => cur?.ws === "@mini");
  const id = await page.evaluate(() => cur.focus.id);
  const feed = s => page.evaluate(([id, s]) => term.feed(id, btoa(String.fromCharCode(...new TextEncoder().encode(s)))), [id, s]);
  await page.click("#tree .ws:has-text('sidebar')"); await page.waitForFunction(() => cur?.ws === "/w/sidebar");
  await page.evaluate(() => { document.hasFocus = () => false });
  await feed("\x1b]0;✳ Fix it\x07\r\n");
  // working -> idle (e.g. stopped at a permission menu) without bell or OSC 9: notifies as Stopped, never silent Finished
  await feed("✶ Skedaddling… (3s)\r\n"); await page.waitForTimeout(700);
  await feed("\x1b[1A\x1b[2KDo you want to proceed?\r\n❯ 1. Yes\r\n"); await page.waitForTimeout(900);
  assert.equal((await posts(page, "turn")).length, 0, "unread host does not post dash.py turn");
  const stopNote = (await posts(page, "notify")).at(-1);
  assert.deepEqual([stopNote.kind, stopNote.title, stopNote.body], ["agent-waiting", "mini: stopped", "Fix it — couldn't read screen"], "unread-host turn end notifies as stopped");
  assert.equal(await page.evaluate(id => [panes.get(id).bell, panes.get(id).why], id).then(JSON.stringify), JSON.stringify([true, "Stopped"]));
  // starting a new working turn on an unvisited unread-host pane clears p.told so a subsequent stop notifies again
  await page.evaluate(id => { pinged.set(id, Date.now() - 15e3) }, id);
  await feed("✶ Skedaddling… (4s)\r\n"); await page.waitForTimeout(700);
  assert.equal(await page.evaluate(id => panes.get(id).told, id), false, "new working turn clears p.told");
  await feed("\x1b[1A\x1b[2K❯ \r\n"); await page.waitForTimeout(900);
  assert.equal((await posts(page, "notify")).length, 2, "second unread-host turn stop notifies again");
  // when OSC 9 already notified during a working->idle stop on an unread host, turnEnded keeps Asking and does not double-notify
  await page.evaluate(id => { const p = panes.get(id); p.bell = p.told = false; pinged.clear() }, id);
  await feed("✶ Skedaddling… (5s)\r\n"); await page.waitForTimeout(700);
  await feed("\x1b]9;Approval requested: deploy\x07\x1b[1A\x1b[2K❯ \r\n"); await page.waitForTimeout(900);
  const allNotes = await posts(page, "notify");
  assert.equal(allNotes.length, 3, "OSC 9 + turnEnded notifies once");
  assert.deepEqual([allNotes.at(-1).title, allNotes.at(-1).body], ["mini: needs you", "Approval requested: deploy"]);
  assert.equal(await page.evaluate(id => panes.get(id).why, id), "Asking", "turnEnded preserves Asking from OSC 9");
  // same-chunk bare bell + OSC 9 on an unread host keeps OSC 9's useful text instead of the bare bell's title
  await page.evaluate(id => { const p = panes.get(id); p.bell = p.told = false; pinged.clear() }, id);
  await feed("\x07\x1b]9;Approval requested: push\x07");
  assert.equal((await posts(page, "notify")).at(-1).body, "Approval requested: push", "OSC 9 text wins over same-chunk bare bell");
  // ConEmu OSC 9 subcommands (e.g. 9;9;cwd, BEL or ST terminated 9;5) on an unread agent pane are not notifications
  await page.evaluate(id => { const p = panes.get(id); p.bell = p.told = false; pinged.clear() }, id);
  const beforeConEmu = (await posts(page, "notify")).length;
  await feed("\x1b]9;9;/tmp\x07\x1b]9;5\x07\x1b]9;5\x1b\\");
  assert.equal((await posts(page, "notify")).length, beforeConEmu, "ConEmu OSC 9 subcommands on unread agent pane stay silent");
  assert.equal(await page.evaluate(id => panes.get(id).bell, id), false, "ConEmu OSC 9 subcommands do not ring the bell");
  // explicit OSC 7501 done followed by OSC 9 completion text on an unread host stays silent and keeps Finished
  await page.evaluate(id => { const p = panes.get(id); p.bell = p.told = false; pinged.clear() }, id);
  const beforeOsc7501 = (await posts(page, "notify")).length;
  await feed("\x1b]7501;state=working:app=claude\x1b\\");
  await feed("\x1b]7501;state=done:app=claude\x1b\\\x1b]9;Agent turn complete\x07");
  assert.equal((await posts(page, "notify")).length, beforeOsc7501, "OSC 7501 done + OSC 9 on unread host stays silent");
  assert.equal(await page.evaluate(id => panes.get(id).why, id), "Finished", "OSC 7501 done preserves Finished over OSC 9");
  // a plain non-agent shell on an unread host stays silent on OSC 9/777 (news, not an agent)
  await page.evaluate(id => { const p = panes.get(id); p.title = "zsh"; p.osc7501 = null; p.osc7501Key = ""; p.bell = p.told = false; pinged.clear() }, id);
  const beforeShellOsc = (await posts(page, "notify")).length;
  await feed("\x1b]777;notify;Build;all green\x07");
  await feed("\x1b]9;9;/tmp\x07\x1b]9;5\x07");
  assert.equal((await posts(page, "notify")).length, beforeShellOsc, "plain shell OSC 9/777 on unread host stays silent");
});

test("working: 80-col truncated Claude footers below ❯ stay idle while real spinners and subagent trays above stay work", async page => {
  const id = (await posts(page, "open"))[0].id;
  const feed = s => page.evaluate(([id, s]) => term.feed(id, btoa(String.fromCharCode(...new TextEncoder().encode(s)))), [id, s]);
  const paneState = () => page.evaluate(() => [...panes.values()][0].st);
  const clearAndFeed = async lines => {
    await feed("\x1b[2J\x1b[H\x1b[3J" + lines.join("\r\n") + "\r\n");
    await page.waitForTimeout(700);
  };
  await page.evaluate(() => { newTab(); TURN_QUIET = 250 }); await page.waitForTimeout(200);
  await feed("\x1b]0;✳ Center basement sync brief\x07");

  const rule = "─".repeat(80);
  const idleCutStatus = [
    "✻ Cooked for 26s · done 3:22 PM",
    "  new task? /clear to save 145.9k to… · ✔ Update installed · /restart to apply",
    rule,
    "❯ ",
    rule,
    "  [Opus 5.5 ⚡high] ░░░░░░░░░░ 9% | 🖥 dev-host1 | 📁 greenlight-…",
    "  -- INSERT -- ⏵⏵ bypass permi…",
    "  ✔ Update installed · /restart to …",
  ];
  await clearAndFeed(idleCutStatus);
  assert.equal(await paneState(), "idle", "80-col cut status/mode/update footer below ❯ must read idle");

  // Real spinner above the ❯ box with the same cut footer reads work, then clearing back to idle triggers turn check
  await clearAndFeed(["✢ Bootstrapping… (3m 30s · ↓ 18.3k tokens)", ...idleCutStatus.slice(2)]);
  assert.equal(await paneState(), "work", "real spinner above ❯ box reads work");
  await clearAndFeed(idleCutStatus);
  await page.waitForTimeout(450);
  assert.equal(await paneState(), "idle", "clearing spinner above cut footer transitions back to idle");
  assert.ok((await posts(page, "turn")).length >= 1, "transitioning from work to idle with 80-col footer asks turn");

  // Subagent tray row above the box keeps work behaviour unchanged
  await clearAndFeed([idleCutStatus[0], "◯ general-purpose  waiting on 1 shell · …", ...idleCutStatus.slice(2)]);
  assert.equal(await paneState(), "work", "subagent tray above ❯ box reads work");

  // Non-empty framed ❯ box (prompt suggestion / draft) with custom/cut footer reads idle
  await clearAndFeed([idleCutStatus[0], rule, "❯ run greenlight", rule, "  ★ custom-status · greenlight-…", "  -- INSERT -- ⏵⏵ bypass permi…"]);
  assert.equal(await paneState(), "idle", "framed non-empty ❯ box with custom/cut footer reads idle");

  // Menu picker with custom/cut footer below its rule stays idle (not work)
  await clearAndFeed(["Pick one", "❯ 1. Yes", "  2. No", rule, "  ★ custom-status · greenlight-…", "  -- VISUAL LINE -- ⏵⏵ bypass permi…"]);
  assert.equal(await paneState(), "idle", "menu picker with custom/cut footer does not flip to work");

  // Scrollback ❯ above a live timerless spinner + lower queued ❯ box still reads work
  await clearAndFeed(["❯ ", "✶ Skedaddling…", rule, "❯ next run lint", rule, idleCutStatus[5]]);
  assert.equal(await paneState(), "work", "scrollback ❯ must not shadow live timerless spinner above lower box");
});

test("Settings' accent and code font reach an open Basement: chrome accent, every terminal's font; odd values are refused", async page => {
  await page.evaluate(() => term.accent("teal"));
  assert.equal(await page.evaluate(() => document.documentElement.dataset.accent), "teal");
  await page.evaluate(() => term.accent("x'];alert(1)//"));
  assert.equal(await page.evaluate(() => document.documentElement.dataset.accent), "teal", "not an accent id");
  await page.evaluate(() => { term.accent(null); term.accent(undefined); term.accent(true); });
  assert.equal(await page.evaluate(() => document.documentElement.dataset.accent), "teal", "non-strings are refused (no regex ToString coercion)");
  await page.evaluate(() => term.font("JetBrains Mono"));
  assert.match(await page.evaluate(() => [...panes.values()][0].t.options.fontFamily), /^"JetBrains Mono", "Symbols Nerd Font"/);
  await page.evaluate(() => term.font('Bad"; x'));
  assert.match(await page.evaluate(() => FONT), /^JetBrains Mono$/, "a name that would break the stack is refused");
});

test("Settings' theme and Advanced colours reach an open Basement: data-theme, then only token names with a hex or a hex mix", async page => {
  const root = () => page.evaluate(() => ({t: document.documentElement.dataset.theme, s: document.documentElement.getAttribute("style") || ""}));
  const bandsBefore = (await posts(page, "band")).length;
  await page.evaluate(() => term.theme("night", {"--ds-bg-canvas": "#102030", "--ds-bg-chrome": "#112233",
    "--ds-accent-on-solid": "#18211A", "--ds-accent-subtle": "color-mix(in srgb, #FFFFFF 16%, var(--ds-bg-surface))",
    "--ds-status-needs-fg": "#FF9F2E", "--ds-status-needs-bg": "color-mix(in srgb, #FF9F2E 16%, var(--ds-bg-surface))",
    "--ds-fg-default": "red; background:url(x)", "--mc-bg": "#000000", "--ds-fg-muted": "#12345"}));
  await page.waitForFunction(n => (window.__posts || []).filter(m => m.cmd === "band").length > n, bandsBefore);
  let r = await root();
  assert.equal(r.t, "night");
  assert.match(r.s, /--ds-bg-canvas: #102030/); assert.match(r.s, /--ds-accent-on-solid: #18211A/);
  assert.match(r.s, /--ds-status-needs-fg: #FF9F2E/); assert.match(r.s, /--ds-status-needs-bg: color-mix/);
  assert.doesNotMatch(r.s, /--ds-fg-default|--mc-bg|--ds-fg-muted|url/, "a value or name outside the two shapes is refused");
  assert.ok(["#F6F9FF", "#151E30"].includes(await page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue("--ds-neutral-2").trim().toUpperCase())), "the theme's own neutrals");
  // Switching to Phosphor (monospace UI) must refit both footers on the same rAF without a resize or manual basementFit().
  const bandsBeforePhosphor = (await posts(page, "band")).length;
  await page.evaluate(() => { $("bfoot").classList.add("bare"); term.theme("phosphor", {}); });
  await page.waitForFunction(n => (window.__posts || []).filter(m => m.cmd === "band").length > n, bandsBeforePhosphor);
  const fit = await page.evaluate(() => ({
    footFitW,
    bare: $("bfoot").classList.contains("bare"),
    bOver: $("bfoot").scrollWidth > $("bfoot").clientWidth,
    sOver: $("sfoot").scrollWidth > $("sfoot").clientWidth,
  }));
  assert.deepEqual(fit, {footFitW: 0, bare: false, bOver: false, sOver: false}, "Phosphor switch must refit both footers immediately");
  r = await root();
  assert.equal(r.t, "phosphor"); assert.doesNotMatch(r.s, /--ds-bg-canvas/, "a colour no longer chosen is dropped");
  await page.evaluate(() => term.theme("x'];alert(1)//", {}));
  assert.equal((await root()).t, "phosphor", "not a theme id");
});

test("a ping's notification names its pane; term.showPane brings that pane back (only if it's still that workspace's)", async page => {
  await page.click("#tree .ws:has-text('fix-login')"); await page.waitForFunction(() => cur?.ws === "/w/fix-login");
  const pid = await page.evaluate(() => cur.focus.id);
  const session = await page.evaluate(() => cur.focus.session);
  await page.click("#tree .ws:has-text('sidebar')"); await page.waitForFunction(() => cur?.ws === "/w/sidebar");
  await page.evaluate(id => { document.hasFocus = () => false; ping(panes.get(id), "is asking", "Which one?") }, pid);
  const n = (await posts(page, "notify")).pop();
  assert.deepEqual([n.pane, n.ws, n.session], [pid, "/w/fix-login", session]);
  assert.equal(await page.evaluate(id => [term.showPane(id, "/w/other"), term.showPane(9999, ""), cur.ws].join(), pid), "false,false,/w/sidebar");
  assert.equal(await page.evaluate(id => [term.showPane(id, "/w/fix-login", "mc-old-session"), cur.ws].join(), pid), "false,/w/sidebar", "a reused pane id must not focus another session");
  assert.equal(await page.evaluate(([id, ws, session]) => term.showPane(id, ws, session) && cur.ws, [pid, "/w/fix-login", session]), "/w/fix-login");
  await page.keyboard.press("Meta+t");
  const saved = await page.evaluate(() => ({...JSON.parse(snap()), cur: 1, tabs: JSON.parse(snap()).tabs.filter(t => t.ws === "/w/fix-login")}));
  await page.reload(); await page.waitForFunction(() => window.__posts.some(m => m.cmd === "ready"));
  await page.evaluate(st => term.restore(st), saved);
  assert.equal(await page.evaluate(id => panes.get(id).tab.ws, n.pane), n.ws, "reload reuses the old pane id in the same workspace");
  assert.notEqual(await page.evaluate(id => panes.get(id).session, n.pane), n.session);
  assert.equal(await page.evaluate(n => term.showPane(n.pane, n.ws, n.session), n), false, "a pre-reload notification cannot select a different session");
});

test("alerts: a spinner that blinks out between tool calls isn't a turn's end", async page => {
  const id = (await posts(page, "open"))[0].id, feed = s => page.evaluate(([id, s]) => term.feed(id, btoa(String.fromCharCode(...new TextEncoder().encode(s)))), [id, s]);
  await page.evaluate(() => { newTab(); TURN_QUIET = 1500 }); await page.waitForTimeout(200);
  await feed("\x1b]0;✳ Fix it\x07\r\n✶ Skedaddling… (3s)\r\n"); await page.waitForTimeout(700);
  await feed("\x1b[1A\x1b[2K⏺ Bash(make test)\r\n"); await page.waitForTimeout(700);  // idle for a moment
  await feed("✶ Skedaddling… (9s)\r\n"); await page.waitForTimeout(1500);  // and back at work before TURN_QUIET
  assert.equal((await posts(page, "turn")).length, 0, "nothing asked");
  assert.ok(await page.$eval("#toast", t => t.hidden), "and nothing pinged");
});

test("alerts: greenlight's reading names how the turn ended; error or timeout notifies as Stopped; back at work drops it", async page => {
  const id = (await posts(page, "open"))[0].id, feed = s => page.evaluate(([id, s]) => term.feed(id, btoa(String.fromCharCode(...new TextEncoder().encode(s)))), [id, s]);
  await page.evaluate(() => { newTab(); TURN_QUIET = 200 }); await page.waitForTimeout(200);
  const end = async () => { await feed("✶ Skedaddling… (3s)\r\n"); await page.waitForTimeout(700); await feed("\x1b[1A\x1b[2K❯ \r\n"); await page.waitForTimeout(1000);
    return (await posts(page, "turn")).pop() };
  const badge = () => page.evaluate(() => { const p = [...panes.values()][0]; return p.bell ? p.why : "" });
  const reset = () => page.evaluate(() => { const p = [...panes.values()][0]; p.bell = false; pinged.clear(); render() });
  await feed("\x1b]0;✳ Fix it\x07\r\n");
  for (const [state, why] of [["waiting_for_user", "Asking"], ["rate_limited", "Rate limited"], ["stuck_looping", "Stuck"], ["logged_out", "Logged out"], ["finished", "Finished"]]) {
    const ask = await end(); await page.evaluate(([s, st]) => term.turn({session: s, state: st, prob: 0.8}), [ask.session, state]);
    assert.equal(await badge(), why, `${state} → ${why}`); await reset();
  }
  let ask = await end(); await page.evaluate(s => term.turn({session: s, state: "working", prob: 0.8}), ask.session);
  assert.equal(await badge(), "", "still working on screen: no ping");
  ask = await end(); await page.evaluate(s => term.turn({session: s, state: "gone", prob: 1.0}), ask.session);
  assert.equal(await badge(), "", "vanished session: no ping");
  ask = await end(); await feed("✶ Skedaddling… (4s)\r\n"); await page.waitForTimeout(700);
  await page.evaluate(s => term.turn({session: s, state: "finished", prob: 0.8}), ask.session);
  assert.equal(await badge(), "", "an answer for a pane that went back to work is dropped");
  // error from dash.py turn, with the window focused: marks Stopped and says so in a toast (never silently Finished)
  await page.evaluate(() => { $("toast").hidden = true });
  await feed("\x1b[1A\x1b[2K❯ \r\n"); await page.waitForTimeout(1000);
  await page.evaluate(s => term.turn({session: s, error: "exit 255"}), (await posts(page, "turn")).pop().session);
  assert.equal(await badge(), "Stopped", "an error answer in a focused window marks Stopped");
  assert.match(await page.textContent("#tree .s-need"), /Stopped/, "and the sidebar says so");
  assert.equal(await page.$eval("#toast", t => t.hidden ? "" : t.querySelector("b").textContent + "|" + t.querySelector("button").textContent), "Local stopped|Show");
  assert.equal((await posts(page, "notify")).length, 0, "the window has focus: a toast, not a notification");
  // an unread screen used to say Finished; only a finished reading does now, and it replaces the Stopped before it
  ask = await end(); await page.evaluate(s => term.turn({session: s, state: "finished", prob: 0.8}), ask.session);
  assert.equal(await badge(), "Finished", "a finished answer: the plain reading");
  assert.match(await page.textContent("#tree .s-need"), /Finished/);
  // the same error in the background notifies
  await reset(); await page.evaluate(() => { document.hasFocus = () => false });
  const beforeErr = (await posts(page, "notify")).length;
  ask = await end(); await page.evaluate(s => term.turn({session: s, error: "exit 255"}), ask.session);
  assert.equal(await badge(), "Stopped", "an error answer marks Stopped");
  assert.equal((await posts(page, "notify")).length, beforeErr + 1, "an error answer notifies");
  assert.equal((await posts(page, "notify")).at(-1).kind, "agent-waiting");
  // timeout waiting for dash.py turn: marks Stopped and notifies
  await reset();
  await page.evaluate(() => { TURN_WAIT = 300 });
  const beforeTimeout = (await posts(page, "notify")).length;
  await feed("✶ Skedaddling… (5s)\r\n"); await page.waitForTimeout(700);
  await feed("\x1b[1A\x1b[2K❯ \r\n"); await page.waitForTimeout(1400);
  assert.equal(await badge(), "Stopped", "a timed-out turn reading marks Stopped");
  assert.equal((await posts(page, "notify")).length, beforeTimeout + 1, "a timed-out turn reading notifies");
  assert.equal((await posts(page, "notify")).at(-1).kind, "agent-waiting");
  // syncPanes waiting -> working -> done clears p.told so a subsequent turn error or timeout on an unvisited pane still notifies
  await reset();
  await page.evaluate(() => { TURN_WAIT = 20e3 });
  const sess = await page.evaluate(id => panes.get(id).session, id);
  const beforeSync = (await posts(page, "notify")).length;
  await page.evaluate(([t, s]) => term.workspaces({trees: t, panes: {[s]: {state: "waiting", agent: "claude", msg: "First?"}}}), [TREES.trees, sess]);
  assert.equal((await posts(page, "notify")).length, beforeSync + 1, "initial syncPanes waiting notifies");
  await page.evaluate(([id, t, s]) => { pinged.set(id, Date.now() - 20e3); panes.get(id).idleAt = Date.now() - 20e3; term.workspaces({trees: t, panes: {[s]: {state: "working", agent: "claude"}}}) }, [id, TREES.trees, sess]);
  assert.equal(await page.evaluate(id => panes.get(id).told, id), false, "syncPanes working clears p.told");
  await page.evaluate(([t, s]) => term.workspaces({trees: t, panes: {[s]: {state: "done", agent: "claude"}}}), [TREES.trees, sess]);
  await page.evaluate(s => term.turn({session: s, error: "exit 255"}), (await posts(page, "turn")).pop().session);
  assert.equal(await badge(), "Stopped", "turn error after syncPanes working marks Stopped");
  assert.equal((await posts(page, "notify")).length, beforeSync + 2, "turn error after syncPanes working notifies");
  // timeout after syncPanes waiting -> working -> done also notifies
  await page.evaluate(([id, t, s]) => { pinged.set(id, Date.now() - 20e3); panes.get(id).idleAt = Date.now() - 20e3; TURN_WAIT = 250; term.workspaces({trees: t, panes: {[s]: {state: "working", agent: "claude"}}}) }, [id, TREES.trees, sess]);
  await page.evaluate(([t, s]) => term.workspaces({trees: t, panes: {[s]: {state: "done", agent: "claude"}}}), [TREES.trees, sess]);
  await page.waitForTimeout(500);
  assert.equal(await badge(), "Stopped", "turn timeout after syncPanes working marks Stopped");
  assert.equal((await posts(page, "notify")).length, beforeSync + 3, "turn timeout after syncPanes working notifies");
});

test("alerts: restored background tabs fire finished and waiting alerts from backend pane states without duplicates", async page => {
  const b = page.context().browser();
  const saved = {
    cur: 1,
    tabs: [
      {ws: "/w/fix-login", set: 1, name: "", manual: false, sig: "", tree: {s: "mc-bg-work", st: "work", title: "✳ Fix login"}},
      {ws: "/w/sidebar", set: 2, name: "", manual: false, sig: "", tree: {s: "mc-fg"}},
      {ws: "/w/review", set: 3, name: "", manual: false, sig: "", tree: {s: "mc-bg-other"}},
    ],
  };
  page = await boot(b, saved, "", {trees: TREES.trees, panes: {
    "mc-bg-work": {state: "done", title: "✳ Fix login"},
    "mc-bg-other": {state: "working", title: "✳ Review PR"},
  }});
  // mc-bg-work was saved while working and backend reports it done at launch -> asks dash.py turn immediately
  const asks1 = await posts(page, "turn");
  assert.deepEqual(asks1.map(a => a.session), ["mc-bg-work"], "saved working pane that finished triggers turn check at restore");
  await page.evaluate(() => term.turn({session: "mc-bg-work", state: "finished", prob: 0.9}));
  assert.equal(await page.$eval("#toast", t => t.hidden ? "" : t.querySelector("b").textContent), "fix-login finished");
  const marked = async () => [await page.$eval("#shead .wait", w => w.hidden ? "" : w.textContent.trim()), await page.evaluate(() => [...panes.values()].filter(p => p.bell).map(p => [p.session, p.why]))];
  assert.deepEqual(await marked(), ["1", [["mc-bg-work", "Finished"]]], "the header counts it, as the Dock message did");
  assert.equal((await posts(page, "badge")).length, 0, "the page sends the Dock no count");
  // repeated done polls do not re-trigger turn or ping
  await page.evaluate(t => term.workspaces({trees: t, panes: {
    "mc-bg-work": {state: "done", title: "✳ Fix login"},
    "mc-bg-other": {state: "done", title: "✳ Review PR"},
  }}), TREES.trees);
  const asks2 = await posts(page, "turn");
  assert.deepEqual(asks2.map(a => a.session), ["mc-bg-work", "mc-bg-other"], "working -> done on background tab triggers turn once; done -> done does not");
  await page.evaluate(() => term.turn({session: "mc-bg-other", state: "finished", prob: 0.9}));
  assert.deepEqual(await marked(), ["2", [["mc-bg-work", "Finished"], ["mc-bg-other", "Finished"]]], "the header counts both, as the Dock message did");
  assert.equal((await posts(page, "badge")).length, 0, "the page sends the Dock no count");
  assert.equal((await posts(page, "notify")).length, 0, "finishes in a focused window: no notification");
  // waiting state pings once and does not repeat on subsequent polls
  await page.evaluate(t => term.workspaces({trees: t, panes: {"mc-bg-other": {state: "waiting", title: "✳ Review PR"}}}), TREES.trees);
  await page.evaluate(() => { const p = [...panes.values()].find(x => x.session === "mc-bg-other"); p.bell = false; pinged.clear(); render() });
  await page.evaluate(t => term.workspaces({trees: t, panes: {"mc-bg-other": {state: "waiting", title: "✳ Review PR"}}}), TREES.trees);
  assert.equal(await page.evaluate(() => [...panes.values()].find(x => x.session === "mc-bg-other").bell), false, "still waiting on next poll: no repeat ping");
  await page.close();
});

test("alerts: with greenlight on a server, a restored @local background tab is driven by the Mac's pane states; another host's isn't", async page => {
  const b = page.context().browser();
  const saved = {cur: 0, tabs: [
    {ws: "/w/sidebar", set: 1, name: "", manual: false, sig: "", tree: {s: "mc-fg3"}},
    {ws: "@local", set: 2, name: "", manual: false, sig: "", tree: {s: "mc-mac-bg", st: "work", title: "✳ Mac job"}},
    {ws: "@mini", set: 3, name: "", manual: false, sig: "", tree: {s: "mc-mini-bg", st: "work", title: "✳ Mini job"}},
    {ws: "@devbox", set: 4, name: "", manual: false, sig: "", tree: {s: "mc-host-bg", st: "work", title: "✳ Old home tab"}},  // saved before greenlight moved to devbox
  ]};
  // the app's merged payload: the server's panes plus the Mac's (mergeTreesPayload); a stray report for the @mini session is ignored
  page = await boot(b, saved, "?host=devbox&hosts=" + encodeURIComponent(JSON.stringify(["mini", "devbox"])), {trees: TREES.trees, panes: {
    "mc-mac-bg": {state: "done", title: "✳ Mac job"}, "mc-mini-bg": {state: "done", title: "✳ Mini job"}, "mc-host-bg": {state: "done", title: "✳ Old home tab"}}});
  assert.deepEqual((await posts(page, "turn")).map(a => [a.session, a.ws]), [["mc-mac-bg", "@local"], ["mc-host-bg", "@devbox"]],
    "the @local pane that finished asks the Mac's dash.py turn; an @<scripts' host> tab asks the server's");
  await page.evaluate(() => term.turn({session: "mc-mac-bg", state: "waiting_for_user", prob: 0.9}));
  const mac = await page.evaluate(() => { const p = [...panes.values()].find(x => x.session === "mc-mac-bg"); return [p.st, p.bell, p.why] });
  assert.deepEqual(mac, ["idle", true, "Asking"], "the Mac's reading labels the alert");
  assert.equal(await page.evaluate(() => [...panes.values()].find(x => x.session === "mc-mini-bg").st), "work", "another host's pane: no backend state applies");
  await page.evaluate(() => term.turn({session: "mc-host-bg", state: "finished", prob: 0.9}));
  assert.equal(await page.$eval("#shead .wait", w => w.hidden ? "" : w.textContent.trim()), "2", "the header counts both, as the Dock message did");
  assert.equal((await posts(page, "badge")).length, 0, "the page sends the Dock no count");
  await page.close();
});

test("alerts: split OSC title in a restored background tab still detects Claude; stale working poll after PTY finish doesn't double-ping", async page => {
  const b = page.context().browser();
  const saved = {
    cur: 1,
    tabs: [
      {ws: "/w/fix-login", set: 1, name: "", manual: false, sig: "", tree: {s: "mc-split-osc"}},
      {ws: "/w/sidebar", set: 2, name: "", manual: false, sig: "", tree: {s: "mc-fg2"}},
    ],
  };
  page = await boot(b, saved);
  await page.evaluate(() => { TURN_QUIET = 200 });
  const bgId = (await posts(page, "open")).find(o => o.session === "mc-split-osc").id;
  const feed = s => page.evaluate(([id, s]) => term.feed(id, btoa(String.fromCharCode(...new TextEncoder().encode(s)))), [bgId, s]);
  await feed("\x1b]0;✳ Split");  // OSC title split across two PTY reads
  await feed(" title\x07\r\n✶ Skedaddling… (3s)\r\n");
  await page.waitForTimeout(700);
  assert.equal(await page.evaluate(id => panes.get(id).st, bgId), "work", "split OSC title recognized as Claude");
  assert.equal((await lastSave(page)).tabs[0].tree.st, "work", "working state persisted in layout");
  await feed("\x1b[1A\x1b[2K✻ Churned for 3s · done\r\n");
  await page.waitForTimeout(1000);
  const [ask] = await posts(page, "turn");
  assert.equal(ask.session, "mc-split-osc");
  await page.evaluate(() => term.turn({session: "mc-split-osc", state: "finished", prob: 0.9}));
  // Stale backend poll captured before PTY saw finish reports working, then next poll reports done -> no second turn check
  await page.evaluate(t => term.workspaces({trees: t, panes: {"mc-split-osc": {state: "working", title: "✳ Split title"}}}), TREES.trees);
  await page.evaluate(t => term.workspaces({trees: t, panes: {"mc-split-osc": {state: "done", title: "✳ Split title"}}}), TREES.trees);
  assert.equal((await posts(page, "turn")).length, 1, "stale working poll after live PTY finish never causes duplicate alert");
  await page.close();
});

test("Retina canvas reset repaints clean rows in both panes without a PTY resize", async original => {
  const page = await boot(original.context().browser(), null, "?side=1", TREES, 2);
  try {
    await page.evaluate(() => split(cur.focus, false));
    await page.waitForFunction(() => paneOf(cur).every(({t}) => t.renderer.canvas.clientWidth < innerWidth / 2));
    const results = await page.evaluate(() => paneOf(cur).map(({t}) => {
      const r = t.renderer, c = r.canvas, ctx = r.ctx;
      const paint = () => r.render(t.wasmTerm, false, t.viewportY, t, t.scrollbarOpacity);
      const pixel = () => [...ctx.getImageData(c.width - 4 * r.metrics.width, c.height - 3 * r.metrics.height, 1, 1).data];
      t.write(`\x1b[${t.rows - 1};${t.cols - 1}H\x1b[48;2;255;50;20m \x1b[0m\x1b[H`);
      paint();
      const before = pixel();
      const sizes = () => __posts.filter(m => m.cmd === "size").length, initial = sizes();
      c.width = c.width;  // clear the bitmap and transform while retaining the same backing size
      paint();
      const after = pixel(), {a, d} = ctx.getTransform();
      paint();
      return {before, after, a, d, resized: sizes() !== initial};
    }));
    assert.equal(results.length, 2);
    for (const result of results) {
      assert.deepEqual(result.before, [255, 50, 20, 255]);
      assert.deepEqual(result.after, result.before);
      assert.equal(result.resized, false);
      assert.deepEqual([result.a, result.d], [2, 2]);
    }
    assert.deepEqual(await posts(page, "canvasReset"), Array(2).fill({cmd: "canvasReset", reason: "scale", scale: 2}));
    assert.deepEqual(page._errs, []);
  } finally { await page.close() }
});

// What WebKit leaves after its GPU process restarts: blank canvases, no event, and a getTransform() that still answers the old scale.
for (const scale of [1, 2]) test(`a canvas lost with its GPU process repaints every row once at ${scale}x, though getTransform() still looks right`, async original => {
  const page = await boot(original.context().browser(), null, "", TREES, scale);
  try {
    const got = await page.evaluate(() => {
      const t = cur.focus.t, r = t.renderer, ctx = r.ctx, c = r.canvas;
      drawLoop(cur.focus, false);  // only the paints below
      const rows = [], scales = [], line = r.renderLine, set = ctx.setTransform;
      r.renderLine = function(cells, y, cols){ rows.push(y); return line.call(this, cells, y, cols) };
      ctx.setTransform = function(...m){ scales.push(m); return set.apply(this, m) };
      const paint = () => { rows.length = scales.length = 0; r.render(t.wasmTerm, false, t.viewportY, t, t.scrollbarOpacity); return {rows: new Set(rows).size, scales: [...scales]} };
      const pixel = () => [...ctx.getImageData(c.width - 2 * r.metrics.width * r.devicePixelRatio, c.height - 1.5 * r.metrics.height * r.devicePixelRatio, 1, 1).data];
      const lose = x => { x.save(); set.call(x, 1, 0, 0, 1, 0, 0); x.clearRect(0, 0, x.canvas.width, x.canvas.height); x.restore() };
      t.write(`\x1b[${t.rows - 1};${t.cols - 8}H\x1b[48;2;255;50;20m        \x1b[0m\x1b[H`);
      r.sentinelAt = -Infinity; paint();
      const before = pixel(), clean = paint();
      lose(ctx); lose(r.sentinel); DITHER.set("stale", null);
      const matrix = ctx.getTransform().a, soon = paint();  // looked at less than 250 ms ago
      // still down: the pixel won't hold, so nothing is repaired or reported yet, and the next frame looks again
      const fill = r.sentinel.fillRect; r.sentinel.fillRect = () => {}; r.sentinelAt = -Infinity;
      const down = paint(), early = __posts.filter(m => m.cmd === "canvasReset").length;
      r.sentinel.fillRect = fill;
      const first = paint(), after = pixel(), stale = DITHER.has("stale");
      r.sentinelAt = -Infinity;
      return {before, clean, matrix, soon, down, early, first, after, stale, second: paint(), height: t.rows};
    });
    assert.deepEqual(got.before, [255, 50, 20, 255]);
    assert.equal(got.matrix, scale, "the JS matrix hides the loss");
    for (const k of ["clean", "soon", "down", "second"]) assert.deepEqual(got[k], {rows: 0, scales: []}, k);
    assert.equal(got.early, 0);
    assert.deepEqual(got.first, {rows: got.height, scales: [[scale, 0, 0, scale, 0, 0]]}, "the first frame after it's back");
    assert.deepEqual(got.after, got.before);
    assert.equal(got.stale, false, "the shade patterns are made again");
    assert.deepEqual(await posts(page, "canvasReset"), [{cmd: "canvasReset", reason: "restored", scale}]);
    assert.deepEqual(page._errs, []);
  } finally { await page.close() }
});

test("block elements are drawn to the cell, not by the font: ░▒▓ a seamless 2×2 device-pixel dither, █▌▄ their exact part", async page => {
  const id = (await posts(page, "open"))[0].id;
  await page.evaluate(([id, s]) => term.feed(id, btoa(String.fromCharCode(...new TextEncoder().encode(s)))), [id, "\x1b[38;2;255;200;0m░░▒▓█▌▄x\x1b[0m"]);
  await page.waitForTimeout(150);
  const cells = await page.evaluate(() => { const r = [...panes.values()][0].t.renderer, d = r.devicePixelRatio, W = r.metrics.width * d, H = r.metrics.height * d;
    return {W, H, lit: [...Array(8)].map((_, i) => { const px = r.ctx.getImageData(i * W, 0, W, H).data, on = [];
      for (let k = 0; k < W * H; k++) if (px[4 * k] === 255 && px[4 * k + 1] === 200 && px[4 * k + 2] === 0) on.push([i * W + k % W, Math.floor(k / W)]);
      return on })} });
  const {W, H, lit} = cells, n = c => lit[c].length, all = (c, ok) => lit[c].every(([x, y]) => ok(x, y, x - c * W));
  assert.ok(Number.isInteger(W) && Number.isInteger(H), "whole device pixels");
  for (const c of [0, 1]) { assert.equal(n(c), Math.ceil(H / 2) * [...Array(W)].filter((_, x) => (c * W + x) % 2 === 0).length, "░: one pixel in four");
    assert.ok(all(c, (x, y) => x % 2 === 0 && y % 2 === 0), "on the canvas's grid, so the next cell continues it") }
  assert.ok(n(2) > 1.8 * n(0) && n(2) < 2.2 * n(0), "▒: two in four"); assert.ok(n(3) > 2.7 * n(0) && n(3) < 3.3 * n(0), "▓: three in four");
  assert.equal(n(4), W * H, "█ fills its cell edge to edge");
  assert.equal(n(5), Math.round(W / 2) * H, "▌: the left half"); assert.ok(all(5, (x, y, dx) => dx < Math.round(W / 2)));
  assert.equal(n(6), W * (H - Math.round(H / 2)), "▄: the lower half"); assert.ok(all(6, (x, y) => y >= Math.round(H / 2)));
  assert.ok(n(7) > 0 && n(7) < W * H / 2, "other text is still the font's");
});

test("a tab not on screen doesn't draw: its loop stops and releases its canvas; shown again, it restores and draws on demand (an app's split into it too)", async page => {
  const first = (await posts(page, "open"))[0];
  await page.evaluate(() => newTab()); await page.waitForTimeout(100);
  // each pane's ghostty-web render() calls, and the page's frames, over ms (optionally writing each frame to active panes)
  const renders = (ms, writeSessions = []) => page.evaluate(([ms, writeSessions]) => new Promise(ok => { const n = {}, undo = []; let frames = 0, done = false;
    for (const p of panes.values()) { const r = p.t.renderer, f = r.render; n[p.session] = 0; r.render = function(...a){ n[p.session]++; return f.apply(this, a) }; undo.push(() => r.render = f) }
    const tick = () => {
      frames++;
      for (const s of writeSessions) { const p = [...panes.values()].find(x => x.session === s); if (p) term.feed(p.id, btoa(".")) }
      if (!done) requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
    setTimeout(() => { done = true; undo.forEach(u => u()); ok({frames, n}) }, ms) }), [ms, writeSessions]);
  const paneState = s => page.evaluate(s => { const p = [...panes.values()].find(x => x.session === s), c = p.t.renderer.canvas;
    return {active: !!p.t.renderLoopActive, w: c.width, h: c.height} }, s);
  const second = await page.evaluate(() => cur.focus.session);
  let r = await renders(300);
  assert.ok(r.frames > 5, "frames ran");
  assert.equal(r.n[first.session], 0, "the hidden tab's terminal draws nothing");
  assert.ok(r.n[second] <= 2, `idle visible pane is demand-driven, not 60fps spinning (${r.n[second]} in ${r.frames} frames)`);
  assert.deepEqual(await paneState(first.session), {active: false, w: 0, h: 0}, "hidden tab releases canvas backing store");
  assert.equal((await paneState(second)).active, true, "shown tab render loop is active");
  r = await renders(220, [second, first.session]);
  assert.equal(r.n[first.session], 0, "written while hidden: still draws nothing");
  assert.ok(r.n[second] >= Math.max(2, Math.floor(r.frames * 0.4)) && r.n[second] <= r.frames + 2, `active writes draw on demand (${r.n[second]} in ${r.frames})`);
  // yellow █ written to the hidden pane: in its buffer, canvas stays 0x0 till it's shown
  const lit = () => page.evaluate(s => { const t = [...panes.values()].find(p => p.session === s).t, r = t.renderer, d = r.devicePixelRatio;
    if (!r.canvas.width || !r.canvas.height) return 0;
    const px = r.ctx.getImageData(0, 0, Math.round(r.metrics.width * d), Math.round(r.metrics.height * d)).data; let on = 0;
    for (let k = 0; k < px.length; k += 4) if (px[k] === 255 && px[k + 1] === 200 && px[k + 2] === 0) on++;
    return on }, first.session);
  await page.evaluate(([id, s]) => term.feed(id, btoa(String.fromCharCode(...new TextEncoder().encode(s)))), [first.id, "\x1b[H\x1b[38;2;255;200;0m\u2588\x1b[0m"]);
  await page.waitForTimeout(100);
  assert.equal(await lit(), 0, "written while hidden: not drawn yet");
  await page.evaluate(() => show(tabs[0]));
  await page.evaluate(() => new Promise(ok => requestAnimationFrame(() => requestAnimationFrame(ok))));
  assert.ok(await lit() > 0, "shown: canvas restored and what was written while hidden is drawn");
  const firstShown = await paneState(first.session);
  assert.ok(firstShown.active && firstShown.w > 0 && firstShown.h > 0, "shown tab restored full canvas dimensions");
  // back and forth: the shown terminal runs one demand-driven loop (not one per show), the hidden one none
  await page.evaluate(() => { show(tabs[1]); show(tabs[0]); show(tabs[1]); show(tabs[0]) });
  r = await renders(250, [first.session]);
  assert.equal(r.n[second], 0, "hidden again: stopped");
  assert.deepEqual(await paneState(second), {active: false, w: 0, h: 0}, "hidden again: canvas released");
  assert.ok(r.n[first.session] >= Math.max(2, Math.floor(r.frames * 0.4)) && r.n[first.session] <= r.frames + 2, `at most one render a frame on writes, not one per show (${r.n[first.session]} in ${r.frames} frames)`);
  // the app splits a pane into the tab not on screen: it doesn't draw either, till its tab is shown
  await page.evaluate(([t, target]) => term.workspaces({...t, pane_events: [{op: "split", target, session: "mc-hidsplit", direction: "right", ts: Date.now()}]}), [TREES, second]);
  r = await renders(250, ["mc-hidsplit"]);
  assert.equal(r.n["mc-hidsplit"], 0, "a split into a hidden tab: no loop");
  assert.deepEqual(await paneState("mc-hidsplit"), {active: false, w: 0, h: 0}, "a split into a hidden tab: canvas released");
  await page.evaluate(() => show(tabs[1]));
  r = await renders(250, ["mc-hidsplit", second]);
  assert.ok(r.n["mc-hidsplit"] >= Math.max(2, Math.floor(r.frames * 0.4)) && r.n[second] >= Math.max(2, Math.floor(r.frames * 0.4)), "shown: both of its panes draw on demand");
  assert.equal(r.n[first.session], 0);
});

test("a restored layout: only the shown tab's terminals stay active, its split's both; the rest stop and release canvases as each is restored", async page => {
  const fresh = await boot(page.context().browser(), {cur: 1, tabs: [
    {ws: "/w/fix-login", tree: {s: "mc-r0"}},
    {ws: "/w/fix-login", tree: {col: false, kids: [{s: "mc-r1a"}, {s: "mc-r1b"}]}},
    {ws: "/w/sidebar", tree: {s: "mc-r2"}}]});
  try {
    await fresh.waitForTimeout(150);
    const states = await fresh.evaluate(() => Object.fromEntries([...panes.values()].map(p => [p.session, {active: !!p.t.renderLoopActive, w: p.t.renderer.canvas.width, h: p.t.renderer.canvas.height}])));
    for (const s of ["mc-r1a", "mc-r1b"]) assert.ok(states[s].active && states[s].w > 0 && states[s].h > 0, `${s}, shown: active with allocated canvas`);
    for (const s of ["mc-r0", "mc-r2"]) assert.deepEqual(states[s], {active: false, w: 0, h: 0}, `${s}, hidden: stopped and canvas released`);
    const idle = await fresh.evaluate(() => new Promise(ok => { const n = {}, undo = []; let frames = 0, done = false;
      for (const p of panes.values()) { const r = p.t.renderer, f = r.render; n[p.session] = 0; r.render = function(...a){ n[p.session]++; return f.apply(this, a) }; undo.push(() => r.render = f) }
      const tick = () => { frames++; if (!done) requestAnimationFrame(tick) }; requestAnimationFrame(tick);
      setTimeout(() => { done = true; undo.forEach(u => u()); ok({frames, n}) }, 300) }));
    assert.ok(idle.frames > 5, "frames ran");
    for (const s of ["mc-r1a", "mc-r1b"]) assert.ok(idle.n[s] <= 2, `${s}, shown idle: demand-driven, not 60fps (${idle.n[s]} in ${idle.frames})`);
    for (const s of ["mc-r0", "mc-r2"]) assert.equal(idle.n[s], 0, `${s}, hidden: none`);
    const active = await fresh.evaluate(() => new Promise(ok => { const n = {}, undo = []; let frames = 0, done = false;
      for (const p of panes.values()) { const r = p.t.renderer, f = r.render; n[p.session] = 0; r.render = function(...a){ n[p.session]++; return f.apply(this, a) }; undo.push(() => r.render = f) }
      const tick = () => {
        frames++;
        for (const p of panes.values()) term.feed(p.id, btoa("."));
        if (!done) requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
      setTimeout(() => { done = true; undo.forEach(u => u()); ok({frames, n}) }, 220) }));
    for (const s of ["mc-r1a", "mc-r1b"]) assert.ok(active.n[s] >= Math.max(2, Math.floor(active.frames * 0.4)) && active.n[s] <= active.frames + 2, `${s}, shown writes: at most one render a frame (${active.n[s]} in ${active.frames})`);
    for (const s of ["mc-r0", "mc-r2"]) assert.equal(active.n[s], 0, `${s}, hidden writes: none`);
    assert.deepEqual(fresh._errs, []);
  } finally { await fresh.close() }
});

test("links: hovering one offers Open / Copy through the app; a click or ⌘-click opens it", async page => {
  const id = (await posts(page, "open"))[0].id, url = "https://gitlab.com/acme/widgets/-/merge_requests/5131";
  await page.evaluate(([id, s]) => term.feed(id, btoa(s)), [id, `see ${url} now\r\n`]);
  await page.waitForTimeout(100);
  const r = await page.$eval("#stage .root:not([hidden]) .pane canvas", c => c.getBoundingClientRect().toJSON());
  const {cw, ch} = await page.evaluate(() => { const t = [...document.querySelectorAll("#stage .pane")][0]._p.t; return {cw: t.renderer.charWidth, ch: t.renderer.charHeight} });
  await page.mouse.move(r.x + 12 * cw, r.y + ch / 2); await page.waitForTimeout(120);
  await page.mouse.move(r.x + 14 * cw, r.y + ch / 2);
  await page.waitForSelector("#lnk:not([hidden])");
  await page.click("#lnkCopy");
  assert.equal((await posts(page, "copy")).pop().text, url);
  assert.equal(await page.$eval("#lnkCopy", b => b.textContent), "Copied");
  await page.click("#lnkOpen");
  assert.equal((await posts(page, "url")).pop().url, url);
  await page.mouse.move(r.x + 14 * cw, r.y + ch / 2); await page.waitForTimeout(80);
  await page.keyboard.down("Meta"); await page.mouse.click(r.x + 14 * cw, r.y + ch / 2); await page.keyboard.up("Meta");
  assert.equal((await posts(page, "url")).length, 2);
  await page.mouse.move(r.x + 13 * cw, r.y + ch / 2); await page.waitForTimeout(80);
  await page.mouse.click(r.x + 13 * cw, r.y + ch / 2);  // a plain click, as the user expects
  assert.deepEqual((await posts(page, "url")).map(m => m.url), [url, url, url]);
  const ws = await page.evaluate(() => cur.focus.tab.ws ?? "none");  // whose localhost a link means: the app tunnels to that host
  assert.deepEqual((await posts(page, "url")).map(m => m.ws), [ws, ws, ws]);
  // longer than a row: it wraps, and Copy still gets all of it
  const long = "https://example.com/" + "abcdefghij".repeat(25) + "/end";
  await page.evaluate(([id, s]) => term.feed(id, btoa(s)), [id, `\x1b[2J\x1b[H${long}.\r\n`]);
  await page.mouse.move(r.x + 30 * cw, r.y + 3 * ch); await page.waitForTimeout(450);
  await page.mouse.move(r.x + 4 * cw, r.y + ch / 2); await page.waitForTimeout(80); await page.mouse.move(r.x + 6 * cw, r.y + ch / 2);
  await page.waitForTimeout(120); await page.click("#lnkCopy");
  assert.equal((await posts(page, "copy")).pop().text, long);
});

test("workspace card: the recommendation when it's on you, and the lifecycle bar opens a checklist with what's after merge", async page => {
  const row = n => page.locator(".ws", {hasText: n}).first();
  const tree = (k) => page.evaluate(k => term.workspaces({trees: [{ade: "cmux", project: "octo/greenlight", name: "sidebar", path: "/w/sidebar", branch: "b", main: false,
    agent: "done", goal: "x", puck: "sidebar", state: "raised", steps: ["mr_open", "merge", "deploy"], step_index: 2, step: "deploy", owner: "me", ...k}]}), k);
  await tree({advice: "Once it's true, sign off deploy in the chat."});
  await row("sidebar").click({button: "right"}); await page.waitForSelector("#card:not([hidden])");
  assert.equal(await page.$eval("#card .rec", d => d.textContent), "RecommendedOnce it's true, sign off deploy in the chat.");
  assert.match(await page.$eval("#card .sbar", d => d.textContent), /Step 3 of 3 · Deploy/);
  assert.equal(await page.$eval("#card .chk", d => d.hidden), true);
  await page.click("#card .sbar");
  assert.equal(await page.getAttribute("#card .sbar", "aria-expanded"), "true");
  assert.deepEqual(await page.$$eval("#card .chk li", l => l.map(e => e.className + ":" + e.textContent)),
    ["ok:✓done: Implement & open MR", "ok:✓done: Merged", "sep:After merge", "cur:●now: Deploy · on you"]);
  await page.keyboard.press("Escape");
  // no rule for the step: the suggestion's advice line, asked for on open; none when it's not on you
  await tree({advice: null, step: "qa", steps: ["mr_open", "qa", "merge"], step_index: 1});
  await row("sidebar").click({button: "right"});
  assert.match(await page.$eval("#card .rec", d => d.textContent), /Working one out/);
  await page.evaluate(() => term.suggest({name: "sidebar", label: "QA", prompt: "Run QA.", advice: "Ask QA to test the build, then sign off."}));
  assert.equal(await page.$eval("#card .rec", d => d.textContent), "RecommendedAsk QA to test the build, then sign off.");
  await page.keyboard.press("Escape");
  // the step it's on reads as Center's (STEP_NAMES): "CI pending", "Fix CI" once it failed; the checklist keeps the done names
  for (const [pipeline, want] of [["running", "CI pending"], ["failed", "Fix CI"]]) {
    await tree({advice: "", step: "ci_green", steps: ["mr_open", "ci_green", "merge"], step_index: 1, mr: {ref: "!5", state: "opened", pipeline}});
    await row("sidebar").click({button: "right"}); await page.waitForSelector("#card:not([hidden])");
    assert.match(await page.$eval("#card .sbar", d => d.textContent), new RegExp(`Step 2 of 3 · ${want}`), pipeline);
    assert.match(await page.$eval("#card .chk", d => d.textContent), /now: CI green/, "the checklist's own name for it");
    await page.keyboard.press("Escape");
  }
  await tree({advice: "", steps: []});
  await row("sidebar").click({button: "right"});
  assert.equal(await page.$("#card .rec"), null); assert.equal(await page.$("#card .sbar"), null);
});

test("workspace card next step: one written for an earlier state shows greyed under Updating…, never starts an agent, and the current one replaces it", async page => {
  const row = n => page.locator(".ws", {hasText: n}).first();
  const tree = k => page.evaluate(k => term.workspaces({trees: [{ade: "cmux", project: "octo/greenlight", name: "sidebar", path: "/w/sidebar", branch: "b", main: false,
    agent: "done", goal: "x", puck: "sidebar", state: "raised", steps: ["mr_open", "ci_green", "merge"], step_index: 1, step: "ci_green", owner: "agent", advice: "", ...k}]}), k);
  const nx = () => page.$eval("#card .nx", b => ({text: b.textContent, disabled: b.disabled, old: b.classList.contains("old"), title: b.title}));
  await tree({suggest_key: "k1", suggestion_stale: {label: "Fix lint job", prompt: "Fix the failing lint job on !51 and push."}});
  await row("sidebar").click({button: "right"}); await page.waitForSelector("#card:not([hidden])");
  let b = await nx();
  assert.match(b.text, /^Fix lint job.*Updating/, "the last step stays up instead of Suggesting a next step…");
  assert.ok(b.disabled && b.old && /^Out of date, updating: Fix the failing lint job/.test(b.title), JSON.stringify(b));
  assert.deepEqual((await posts(page, "suggest")).pop(), {cmd: "suggest", name: "sidebar"}, "asked for the current one");
  const ins = (await posts(page, "in")).length;
  await page.evaluate(() => document.querySelector("#card .nx").click());
  assert.equal((await posts(page, "in")).length, ins, "a step written for an earlier state started an agent");
  await page.evaluate(() => term.suggest({name: "sidebar", key: "k1", label: "Rebase", prompt: "Rebase onto main and push."}));
  b = await nx();
  assert.ok(/^Rebase.*Rebase onto main/.test(b.text) && !b.disabled && !b.old, JSON.stringify(b));
  await page.click("#card .nx");
  assert.match((await posts(page, "in")).pop().d, /^claude -- \$'Rebase onto main and push\.'/);
  // the workspace moves on (a new suggest_key): the answer in hand is for the old state, so it's greyed and asked for again
  await tree({suggest_key: "k2"});
  const asked = (await posts(page, "suggest")).length;
  await row("sidebar").click({button: "right"}); await page.waitForSelector("#card:not([hidden])");
  b = await nx();
  assert.ok(/^Rebase.*Updating/.test(b.text) && b.disabled && b.old, JSON.stringify(b));
  assert.equal((await posts(page, "suggest")).length, asked + 1, "asked for the new state's step");
  // a host's older dash.py answers without a key: taken as current, as before
  await page.evaluate(() => term.suggest({name: "sidebar", label: "Fix CI", prompt: "Fix the CI job."}));
  b = await nx();
  assert.ok(/^Fix CI/.test(b.text) && !b.disabled && !b.old, JSON.stringify(b));
});

test("workspace card next step: an answer under another suggest_key is asked for once per row key, not on every tree push", async page => {
  const row = n => page.locator(".ws", {hasText: n}).first();
  const tree = k => page.evaluate(k => term.workspaces({trees: [{ade: "cmux", project: "octo/greenlight", name: "sidebar", path: "/w/sidebar", branch: "b", main: false,
    agent: "done", goal: "x", puck: "sidebar", state: "raised", steps: ["mr_open", "ci_green", "merge"], step_index: 1, step: "ci_green", owner: "agent", advice: null, ...k}]}), k);
  await tree({suggest_key: "k1"});
  await row("sidebar").click({button: "right"}); await page.waitForSelector("#card:not([hidden])");
  assert.equal((await posts(page, "suggest")).length, 1, "asked for the row's step");
  // dash.py answers under the snapshot puck's key, which this row's doesn't match: greyed, and asking again gets the same
  await page.evaluate(() => term.suggest({name: "sidebar", key: "kX", label: "Fix lint", prompt: "Fix the lint job."}));
  for (let i = 0; i < 4; i++) await tree({suggest_key: "k1", goal: "x" + i});  // tree pushes while the card is open (cardSync)
  await page.keyboard.press("Escape");
  await row("sidebar").click({button: "right"}); await page.waitForSelector("#card:not([hidden])");  // and opening it again
  assert.equal((await posts(page, "suggest")).length, 1, "a mismatched answer re-asked on a tree push or an open");
  // the row's key moves on: asked once for the new one
  await tree({suggest_key: "k2"});
  await tree({suggest_key: "k2", goal: "y"});
  assert.equal((await posts(page, "suggest")).length, 2, "asked once for the new key");
});

test("workspace card from the keyboard: ⇧F10 on a row puts focus in it, Tab cycles its actions and wraps, Esc goes back to the row (issue 365)", async page => {
  await page.evaluate(() => term.workspaces({trees: [{ade: "cmux", project: "octo/greenlight", name: "sidebar", path: "/w/sidebar", branch: "b", main: false,
    agent: "done", goal: "x", steps: ["mr_open", "merge"], step_index: 0, step: "mr_open", owner: "agent"}]}));
  const row = page.locator(".ws", {hasText: "sidebar"}).first();
  await row.focus(); await page.keyboard.press("Shift+F10"); await page.waitForSelector("#card:not([hidden])");
  const at = () => page.evaluate(() => { const a = document.activeElement; return a.id === "card" ? "card" : $("card").contains(a) ? [...$("card").querySelectorAll("button:not(:disabled), textarea")].indexOf(a) : a.className });
  assert.equal(await at(), "card", "opening the card puts focus in it");
  const n = await page.$$eval("#card button:not(:disabled)", b => b.length);
  assert.ok(n >= 4, `the card's actions: ${n}`);
  for (let i = 0; i < n; i++) { await page.keyboard.press("Tab"); assert.equal(await at(), i, `Tab ${i + 1} reaches action ${i}`) }
  await page.keyboard.press("Tab"); assert.equal(await at(), 0, "Tab past the last action wraps to the first, never leaves the card");
  await page.keyboard.press("Shift+Tab"); assert.equal(await at(), n - 1, "⇧Tab from the first wraps to the last");
  await page.focus("#card .sbar"); await page.keyboard.press("Enter");
  assert.equal(await page.getAttribute("#card .sbar", "aria-expanded"), "true", "↵ presses the focused action");
  await page.keyboard.press("Space"); assert.equal(await page.getAttribute("#card .sbar", "aria-expanded"), "false", "so does space");
  await page.click("#card .goal"); await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => document.activeElement.tagName), "BUTTON", "Tab out of the goal box goes on to the next action");
  await page.keyboard.press("Escape");
  assert.equal(await page.$eval("#card", c => c.hidden), true, "Esc closes the card");
  assert.ok(await row.evaluate(r => r === document.activeElement), "and the keys go back to the row that opened it");
  await row.click({button: "right"}); await page.waitForSelector("#card:not([hidden])"); await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => { const a = document.activeElement; return $("card").contains(a) && getComputedStyle(a).boxShadow !== "none" }), true,
    "opened by a right-click, Tab's action still wears the focus ring");
  await page.keyboard.press("Escape");
  assert.ok(await row.evaluate(r => r === document.activeElement), "opened by a right-click too");
  // an action that disables or redraws itself under the keys (Merge: armed, then Merging…) drops focus to body: Tab still stays in the card
  await page.evaluate(() => term.workspaces({trees: [{ade: "cmux", project: "octo/greenlight", name: "mg", path: "/w/mg", branch: "mg", main: false, agent: "done",
    state: "needs", puck: "mg", mr: {ref: "!61", state: "opened"}, moves: [{kind: "merge", how: "Squash", target: "main"}]}]}));
  await page.locator(".ws", {hasText: "mg"}).first().focus(); await page.keyboard.press("Shift+F10"); await page.waitForSelector("#card:not([hidden])");
  await page.focus("#card .mg .go"); await page.keyboard.press("Enter"); await page.keyboard.press("Enter");
  assert.match(await page.$eval("#card .mg", b => b.textContent), /Merging !61/, "Merge armed and pressed from the keyboard");
  await page.evaluate(() => term.tree({op: "merge", path: "/w/mg", ok: true, ref: "!61", target: "main", how: "Squash"}));  // the box redrawn: its button gone
  await page.keyboard.press("Tab");
  assert.ok(await page.evaluate(() => $("card").contains(document.activeElement)), "Tab after the pressed Merge lands back in the card");
  await page.keyboard.press("Escape"); assert.equal(await page.$eval("#card", c => c.hidden), true);
  // the card's own menus (review ▾, Copy ▾): ↓ / ↑ and Tab walk every item, Esc goes back to the ▾ that opened it, the card still up
  await page.evaluate(() => term.workspaces({trees: [{ade: "cmux", project: "octo/greenlight", name: "rv", path: "/w/rv", branch: "rv", main: false, agent: "done",
    state: "needs", puck: "rv", mr: {ref: "!58", state: "opened", web_url: "https://gl/mr/58"}, moves: [{kind: "review", prompt: "rv", own: true, repo: "greenlight"}]}]}));
  const rv = page.locator(".ws", {hasText: "rv"}).first(); await rv.focus(); await page.keyboard.press("Shift+F10"); await page.waitForSelector("#card:not([hidden])");
  for (let i = 0; i < 20 && !await page.evaluate(() => document.activeElement?.matches(".rv .mn")); i++) await page.keyboard.press("Tab");
  await page.keyboard.press("Enter"); await page.waitForSelector("#menu:not([hidden])");
  const items = await page.$$eval("#menu button:not(:disabled)", b => b.map(x => x.textContent)), on = () => page.evaluate(() => document.activeElement.textContent);
  assert.ok(items.length >= 2, `the review menu's items: ${items}`);
  assert.equal(await on(), items[0], "the menu opens on its first item");
  await page.keyboard.press("ArrowDown"); assert.equal(await on(), items[1], "↓ reaches the next item");
  await page.keyboard.press("ArrowUp"); assert.equal(await on(), items[0], "↑ goes back");
  await page.keyboard.press("Tab"); assert.equal(await on(), items[1], "so does Tab");
  await page.keyboard.press("ArrowUp"); await page.keyboard.press("ArrowUp"); assert.equal(await on(), items[items.length - 1], "and wraps");
  await page.keyboard.press("Escape");
  assert.equal(await page.$eval("#menu", m => m.hidden), true);
  assert.equal(await page.evaluate(() => document.activeElement.matches("#card .rv .mn")), true, "Esc in the menu goes back to its ▾, the card still up");
  await page.keyboard.press("Escape"); assert.ok(await rv.evaluate(r => r === document.activeElement), "then Esc to the row");
  // a mouse-opened ▾ (WebKit's click focuses no button: the card keeps the keys) still takes Esc back to that ▾
  await rv.focus(); await page.keyboard.press("Shift+F10"); await page.waitForSelector("#card:not([hidden])");
  await page.$eval("#card .rv .mn", b => b.click()); await page.waitForSelector("#menu:not([hidden])"); await page.keyboard.press("Escape");
  assert.equal(await page.evaluate(() => document.activeElement.matches("#card .rv .mn")), true, "Esc from a clicked ▾'s menu goes back to that ▾");
  await page.keyboard.press("Enter"); await page.waitForSelector("#menu:not([hidden])");  // the menu under a dialog doesn't hold Tab either
  await page.evaluate(() => term.tree({op: "goal", path: "/w/rv", error: "boom"})); await page.waitForSelector("#dlg:not([hidden])");
  await page.focus("#dlg button.pri"); await page.keyboard.press("Shift+Tab");
  assert.equal(await page.evaluate(() => $("dlg").contains(document.activeElement)), true, "⇧Tab stays in a dialog over the menu");
  await page.focus("#menu button"); await page.keyboard.press("ArrowUp");  // keys left behind it all the same: ↑ doesn't walk the menu, Tab goes back to the dialog
  assert.ok(await page.evaluate(() => document.activeElement === document.querySelector("#menu button")), "↑ doesn't walk a menu behind a dialog");
  await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => $("dlg").contains(document.activeElement)), true, "Tab from the menu behind a dialog: back in the dialog");
  await page.focus("#dlg button.pri"); await page.keyboard.press("Escape");
  assert.ok(await page.evaluate(() => $("menu").contains(document.activeElement)), "the dialog closed: the keys are back in the menu under it, not the terminal");
  await page.keyboard.press("Escape");
  assert.deepEqual(await page.evaluate(() => [$("dlg").hidden, $("menu").hidden, document.activeElement.matches("#card .rv .mn")]), [true, true, true], "Esc, Esc: the dialog, then the menu");
  await page.keyboard.press("Enter"); await page.waitForSelector("#menu:not([hidden])");  // closed by a click instead, which hides the menu first: the keys go to its ▾
  await page.evaluate(() => term.tree({op: "goal", path: "/w/rv", error: "boom"})); await page.waitForSelector("#dlg:not([hidden])");
  await page.click("#dlg button.pri"); await page.waitForSelector("#dlg", {state: "hidden"});
  assert.deepEqual(await page.evaluate(() => [$("menu").hidden, document.activeElement.matches("#card .rv .mn")]), [true, true], "a dialog clicked shut over the menu: its ▾ has the keys");
  // a dialog over the card keeps Tab: focus on body under the dialog doesn't fall into the card behind it
  await page.click("#card .goal"); await page.waitForSelector("#card textarea"); await page.fill("#card textarea", "draft");  // the goal box open: WebKit's own ⇧Tab reaches a textarea
  await page.evaluate(() => term.tree({op: "goal", path: "/w/rv", error: "boom"})); await page.waitForSelector("#dlg:not([hidden])");
  await page.evaluate(() => { document.activeElement.blur(); term.tree({op: "goal", path: "/w/rv", error: "boom again"}) }); await page.waitForSelector("#dlg:not([hidden]) p:has-text('boom again')");  // a second replaces it
  await page.evaluate(() => document.activeElement.blur()); await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => $("dlg").contains(document.activeElement)), true, "Tab under an open dialog goes to it, not the card behind it");
  await page.focus("#dlg button.pri"); await page.keyboard.press("Shift+Tab"); await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => $("dlg").contains(document.activeElement)), true, "⇧Tab and Tab stay in a dialog over the card");
  await page.focus("#card textarea"); await page.keyboard.press("Escape");  // keys left behind it, in the goal box
  assert.deepEqual(await page.evaluate(() => [$("dlg").hidden, $("dlg").contains(document.activeElement), document.querySelector("#card textarea")?.value]), [false, true, "draft"],
    "Esc with the keys slipped behind a dialog: back to the dialog, the goal draft kept");
  await page.keyboard.press("Escape");
  assert.deepEqual(await page.evaluate(() => [$("dlg").hidden, $("card").hidden]), [true, false], "then Esc closes the dialog, not the card under it");
  await page.evaluate(() => new Promise(r => setTimeout(r)));  // past the terminal's deferred refocus, were it called
  assert.equal(await page.evaluate(() => document.activeElement === document.querySelector("#card textarea")), true, "and the keys go back to the goal box the first of the two opened over");
  await page.focus("#card textarea"); await page.keyboard.press("Escape");
  await page.evaluate(() => term.tree({op: "goal", path: "/w/rv", error: "boom"})); await page.waitForSelector("#dlg:not([hidden])");  // from the Goal button, which then disables
  await page.evaluate(() => { document.querySelector("#card .goal").disabled = true }); await page.keyboard.press("Escape");
  assert.equal(await page.evaluate(() => document.activeElement === $("card")), true, "what had the keys is disabled now: the card takes them, not a dead body");
  await page.evaluate(() => { document.querySelector("#card .goal").disabled = false });
  // the sidebar hidden (⌘B) under the card: Esc can't go back to a row nobody sees, so the terminal gets the keys
  await page.focus("#card .goal"); await page.keyboard.press("Meta+b"); await page.keyboard.press("Escape");
  assert.equal(await page.evaluate(() => cur.focus.box.contains(document.activeElement)), true, "Esc with the sidebar hidden goes to the terminal");
  await page.keyboard.press("Meta+b");
  // a menu that isn't the card's (a tab's, by ⇧F10): a dialog over it gives the keys back to that menu, not the terminal
  await page.evaluate(() => new Promise(r => setTimeout(r)));  // the terminal's deferred refocus from the Esc above lands first
  await page.focus("#tree .tm"); await page.keyboard.press("Shift+F10"); await page.waitForSelector("#menu:not([hidden])");
  await page.evaluate(() => term.tree({op: "goal", path: "/w/rv", error: "boom"})); await page.waitForSelector("#dlg:not([hidden])");
  await page.keyboard.press("Escape");
  assert.equal(await page.evaluate(() => $("dlg").hidden && $("menu").contains(document.activeElement)), true, "a dialog shut over a tab's menu: the keys back in that menu");
  await page.keyboard.press("Escape");
  // a later card the row didn't open (a host's, on hover) doesn't send the keys back to that old row
  await page.evaluate(() => cur.focus.t.focus());
  await page.locator("#tree .hchip").first().hover(); await page.waitForSelector("#card[data-kind=host]:not([hidden])");
  await page.click("#card"); await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => $("card").contains(document.activeElement)), false, "a host card has no actions: Tab isn't caught in it");
  await page.keyboard.press("Escape");
  assert.equal(await rv.evaluate(r => r === document.activeElement), false, "Esc on the host card: not to the old row");
}, "?hosts=" + encodeURIComponent(JSON.stringify(["mini"])));  // a host chip to hover

test("workspace card Connect: a new tab resumes the agent's session ID, or attaches its live Basement session", async page => {
  const row = n => page.locator(".ws", {hasText: n}).first(), open = async () => { await row("sidebar").click({button: "right"}); await page.waitForSelector("#card:not([hidden])") };
  const tree = x => ({ade: "cmux", project: "octo/greenlight", name: "sidebar", path: "/w/sidebar", branch: "term-sidebar", main: false, agent: "done", ...x});
  await page.evaluate(t => term.workspaces({trees: [t]}), tree({}));
  await open();
  assert.equal(await page.$("#card .acts .conn"), null, "no session known yet: no Connect");
  // tree info's session lands while the card is open: Connect joins the card's actions, untouched otherwise
  await page.evaluate(() => term.tree({op: "info", path: "/w/sidebar", dirty: 0, unpushed: 0, session: {id: "abababab-abab-abab-abab-abababababab", harness: "codex", bin: ""}}));
  assert.equal(await page.$eval("#card .acts .conn", b => b.textContent.trim()), "Connect to agent", "a verb and its object (DESIGN.md 10.2)");
  assert.ok(await page.$("#card .acts .conn [data-icon=openai]"), "the resumed session's harness mark");
  assert.match(await page.$eval("#card .acts .conn", b => b.title), /codex resume abababab-abab-abab-abab-abababababab$/);
  const n0 = await page.evaluate(() => tabs.length);
  await page.click("#card .acts .conn");
  assert.equal(await page.$eval("#card", c => c.hidden), true, "the click closes the card");
  assert.equal(await page.evaluate(() => tabs.length), n0 + 1, "a new tab");
  assert.match((await posts(page, "in")).pop().d, /^codex resume abababab-abab-abab-abab-abababababab\r?$/);
  // a second Connect before trees list that pane's agent attaches to the pane it resumed in: never two copies of one session
  const resumedIn = await page.evaluate(() => cur.focus.session), nIn = (await posts(page, "in")).length;
  await page.evaluate(t => term.workspaces({trees: [t]}), tree({agentSessions: {bad: "mc-other"}}));
  await open(); await page.click("#card .acts .conn");
  assert.equal((await posts(page, "open")).filter(o => o.session === resumedIn).length, 2, "the second tab attaches to the first's session");
  assert.equal((await posts(page, "in")).length, nIn, "nothing resumed again");
  await page.evaluate(() => closeTab(cur));
  assert.equal((await posts(page, "close")).pop().keep, true, "a malformed listing cannot confirm the agent quit");
  assert.equal(await page.evaluate(ws => resolveOpen({ws}), resumedIn), true, "the original pane still opens by session");
  await page.evaluate(t => term.workspaces({trees: [t]}), tree({agentSessions: []}));
  // a minute on, trees list it if it still runs: the pane's own mark lapses, so a quit agent's shell is resumed past, not attached to
  await page.evaluate(() => tabs.forEach(t => paneOf(t).forEach(p => { if (p.resumes) p.resumes.at -= 61e3 })));
  await open(); await page.click("#card .acts .conn");
  assert.match((await posts(page, "in")).pop().d, /^codex resume abababab/, "resumed again after the mark lapses");
  // trees list the first pane's session (no resume record): it's named by what that pane shows running now (codex's ⌬
  // title), past the minute; once another agent runs there (Claude's ✳), by that one, never the harness it was resumed with
  const titled = async t => page.evaluate(([s, t]) => { const p = [...panes.values()].find(p => p.session === s);
    term.feed(p.id, btoa(String.fromCharCode(...new TextEncoder().encode(`\x1b]0;${t}\x07`)))) }, [resumedIn, t]);
  await page.evaluate(t => term.workspaces({trees: [t]}), tree({agentSessions: [resumedIn]}));
  for (const [t, name, mark] of [["⌬ sidebar", "Codex", "openai"], ["✳ sidebar", "Claude", "claude"], ["sidebar", "agent", null]]) {
    await titled(t); await page.waitForFunction(([s, t]) => [...panes.values()].find(p => p.session === s).title === t, [resumedIn, t]);
    await open();
    assert.deepEqual(await page.$eval("#card .acts .conn", b => [b.getAttribute("aria-label").replace(/^.*'s | session.*$/g, ""), b.querySelector("svg")?.dataset.icon ?? null]),
      [name, mark], "named by what runs there now: " + t);
    await page.keyboard.press("Escape");
  }
  await page.evaluate(t => term.workspaces({trees: [t]}), tree({}));
  // a reopen draws it from the last answer (a hover within 30 s asks for no new one); a bad ID or unknown harness draws none
  await open(); assert.ok(await page.$("#card .acts .conn"), "from cached facts"); await page.keyboard.press("Escape");
  await page.evaluate(() => term.tree({op: "info", path: "/w/sidebar", session: {id: "--bad; rm -rf", harness: "claude"}}));
  await open(); assert.equal(await page.$("#card .acts .conn"), null, "bad session ID"); await page.keyboard.press("Escape");
  await page.evaluate(() => term.tree({op: "info", path: "/w/sidebar", session: {id: "abc", harness: "bash"}}));
  await open(); assert.equal(await page.$("#card .acts .conn"), null, "unknown harness"); await page.keyboard.press("Escape");
  // the fresh answer replaces the cached one's button: a newer session, then none
  await page.evaluate(() => term.tree({op: "info", path: "/w/sidebar", session: {id: "11111111-2222", harness: "claude"}}));
  await open();
  await page.evaluate(() => term.tree({op: "info", path: "/w/sidebar", session: {id: "33333333-4444", harness: "claude"}}));
  assert.deepEqual(await page.$$eval("#card .acts .conn", b => b.map(x => x.title)), ["Open a new tab and run: claude --resume 33333333-4444"], "one button, the fresh session");
  await page.evaluate(() => term.tree({op: "info", path: "/w/sidebar"}));
  assert.equal(await page.$("#card .acts .conn"), null, "a fresh answer with no session takes it away"); await page.keyboard.press("Escape");
  // its agent still runs outside our tmux: no second copy resumed beside it, the button says why
  await page.evaluate(t => term.workspaces({trees: [t]}), tree({agent: "working"}));
  await page.evaluate(() => term.tree({op: "info", path: "/w/sidebar", session: {id: "33333333-4444", harness: "claude"}}));
  await open();
  assert.deepEqual(await page.$eval("#card .acts .conn", b => [b.disabled, /still running/.test(b.title)]), [true, true], "busy elsewhere: disabled");
  // a move box makes the agent button plain; disabled (its agent working) it goes faint like any other, not full colour
  assert.equal(await page.evaluate(() => { document.querySelector("#card").append(Object.assign(document.createElement("div"), {className: "mg"}));
    const b = document.querySelector("#card .acts button.pri:disabled"), p = Object.assign(document.createElement("i"), {style: "color:var(--faint)"});
    document.body.append(p); const ok = !!b && getComputedStyle(b).color === getComputedStyle(p).color; p.remove(); document.querySelector("#card > .mg:last-child").remove(); return ok }), true, "disabled primary: faint");
  await page.keyboard.press("Escape");
  // an outside agent in the tree (tree info's outside) with a stopped state disables it too
  await page.evaluate(t => term.workspaces({trees: [t]}), tree({agent: "done"}));
  await page.evaluate(() => term.tree({op: "info", path: "/w/sidebar", outside: "claude", session: {id: "33333333-4444", harness: "claude"}}));
  await open(); assert.equal(await page.$eval("#card .acts .conn", b => b.disabled), true, "outside: disabled");
  // a poll never asks tree info (a background answer would race Delete's): the outside agent's quit shows on a reopen
  const infos = async () => (await posts(page, "tree")).filter(o => o.op === "info" && o.path === "/w/sidebar").length, i0 = await infos();
  await page.evaluate(() => { facts.get("/w/sidebar").at -= 31e3 });
  await page.evaluate(t => term.workspaces({trees: [t]}), tree({agent: "done"}));
  assert.equal(await infos(), i0, "no info from a poll");
  await page.keyboard.press("Escape"); await open();
  assert.equal(await infos(), i0 + 1, "a reopen asks");
  // the card stays open while trees polls: its agent starts (Connect waits, saying why), then stops (Connect comes back)
  await page.evaluate(() => term.tree({op: "info", path: "/w/sidebar", session: {id: "33333333-4444", harness: "claude"}}));
  assert.equal(await page.$eval("#card .acts .conn", b => b.disabled), false);
  await page.focus("#card .acts .conn");
  await page.evaluate(t => term.workspaces({trees: [t]}), tree({agent: "working"}));
  assert.deepEqual(await page.$eval("#card .acts .conn", b => [b.disabled, /still running/.test(b.title)]), [true, true], "a poll: the agent started");
  assert.equal(await page.evaluate(() => document.activeElement.id), "card", "focus stays in the card");
  await page.evaluate(t => term.workspaces({trees: [t]}), tree({agent: "done"}));
  assert.equal(await page.$eval("#card .acts .conn", b => b.disabled), false, "a poll: the agent stopped");
  await page.evaluate(() => { window.connEl = document.querySelector("#card .acts .conn") });
  await page.evaluate(t => term.workspaces({trees: [t]}), tree({agent: "done"}));
  assert.equal(await page.evaluate(() => document.querySelector("#card .acts .conn") === window.connEl), true, "an unchanged poll leaves the button alone");
  // the agent starts between polls: a click goes by what's known now, resumes nothing and says why
  const ins0 = (await posts(page, "in")).length;
  await page.evaluate(() => { wsInfo("/w/sidebar").agent = "working" });
  await page.click("#card .acts .conn");
  assert.equal((await posts(page, "in")).length, ins0, "nothing resumed beside the agent that started");
  assert.equal(await page.$eval("#card .acts .conn", b => b.disabled), true, "the button now says why");
  await page.evaluate(t => term.workspaces({trees: [t]}), tree({agent: "done"}));
  // the workspace leaves trees while the card is open: a partial listing (a host still out) keeps Connect, but a click
  // resumes nothing into the missing worktree; a complete listing takes it away
  const before = (await posts(page, "in")).length, nTabs = await page.evaluate(() => tabs.length);
  await page.evaluate(() => term.workspaces({trees: [], listOk: false}));
  await page.click("#card .acts .conn");
  assert.equal((await posts(page, "in")).length, before, "nothing resumed into a missing worktree");
  assert.equal(await page.evaluate(() => tabs.length), nTabs, "no tab opened");
  assert.equal(await page.$("#card .acts .conn"), null, "the click takes it away");
  await page.evaluate(t => term.workspaces({trees: [t]}), tree({agent: "done"}));
  await page.keyboard.press("Escape"); await open();
  assert.ok(await page.$("#card .acts .conn"), "drawn before the listing drops it");
  await page.evaluate(() => term.workspaces({trees: []}));
  assert.equal(await page.$("#card .acts .conn"), null, "a complete listing without it: no Connect");
  await page.keyboard.press("Escape");
  // its agent still runs in a Basement session: Connect attaches a new tab to it, nothing typed (resume's, else agentSessions')
  // a stale resume record (its agent gone) doesn't name the agentSessions one it attaches to
  await page.evaluate(t => term.workspaces({trees: [t]}), tree({agent: "working", resume: {harness: "codex"}, agentSessions: ["mc-5e6f7a8b"]}));
  // nor tree info's session ID (some other session's harness): agentSessions carry none, so it's "agent", never Claude by default
  await open();
  await page.evaluate(() => term.tree({op: "info", path: "/w/sidebar", dirty: 0, unpushed: 0, session: {id: "claude-sid-1", harness: "claude", bin: ""}}));
  assert.deepEqual(await page.$eval("#card .acts .conn", b => [b.getAttribute("aria-label").replace(/^.*'s /, ""), b.title, b.textContent.trim(),
    b.querySelector("svg")]), ["agent session in a new tab", "Open a new tab on its agent's running session", "Connect to agent", null],
  "an agentSessions-only session: no harness named or marked");
  await page.keyboard.press("Escape");
  // the verifier's repro: no resume record and no tree info answer at all (a fresh worktree, nothing cached)
  await page.evaluate(t => term.workspaces({trees: [t]}), tree({name: "fresh", path: "/w/fresh", agent: "working", agentSessions: ["mc-11223344"]}));
  await row("fresh").click({button: "right"}); await page.waitForSelector("#card:not([hidden])");
  assert.deepEqual(await page.$eval("#card .acts .conn", b => [b.title, b.getAttribute("aria-label"), b.querySelector("svg")]),
    ["Open a new tab on its agent's running session", "Connect to fresh's agent session in a new tab", null], "no harness known: never Claude, no mark");
  await page.click("#card .acts .conn");
  assert.equal((await posts(page, "open")).filter(o => o.session === "mc-11223344").length, 1, "attached the agentSessions one");
  await page.evaluate(t => term.workspaces({trees: [t]}), tree({agent: "working", resume: {harness: "codex", session: "mc-5e6f7a8b"}, agentSessions: ["mc-other", "mc-5e6f7a8b"]}));
  await open(); assert.match(await page.$eval("#card .acts .conn", b => b.getAttribute("aria-label")), /'s Codex session/, "the resume record's own session: its harness");
  assert.ok(await page.$("#card .acts .conn [data-icon=openai]")); await page.keyboard.press("Escape");
  for (const [x, s] of [[{resume: {harness: "claude", session: "mc-1a2b3c4d"}}, "mc-1a2b3c4d"], [{agentSessions: ["mc-5e6f7a8b"]}, "mc-5e6f7a8b"]]) {
    await page.evaluate(t => term.workspaces({trees: [t]}), tree({agent: "working", ...x}));
    const ins = (await posts(page, "in")).length;
    await open(); await page.click("#card .acts .conn");
    assert.equal((await posts(page, "open")).filter(o => o.session === s).length, 1, "attached " + s);
    assert.equal((await posts(page, "in")).length, ins, "no command typed into an attached session");
  }
});

test("workspace card: facts, agent actions, inline goal, delete asks once (or never) and a refusal always asks", async page => {
  const row = n => page.locator(".ws", {hasText: n}).first();
  await page.evaluate(() => { const t = {trees: [{ade: "cmux", project: "octo/greenlight", name: "sidebar", path: "/w/sidebar", branch: "term-sidebar", main: false,
    agent: "done", since: Date.now() - 1500e3, goal: "Right-click menu", puck: "sidebar", state: "raised", created: Date.now() - 2 * 864e5, active: Date.now() - 300e3,
    mr: {ref: "!51", web_url: "https://gl/mr/51", state: "opened", threads: 2, rebase: true,
      by: {name: "sam", avatar: "nope:sam.png"}, assignees: [{name: "me", avatar: null}, {name: "review-bot"}]}}]}; term.workspaces(t) });
  await row("sidebar").click({button: "right"});
  await page.waitForSelector("#card:not([hidden])");
  const card = await page.$eval("#card", d => d.textContent);
  for (const s of ["Agent done · 25m", "term-sidebar", "Right-click menu", "!51", "Needs rebase", "2 threads", "Created 2d ago"]) assert(card.includes(s), s);
  // byline: forge avatars titled with the username; a dead image leaves the initial
  assert.deepEqual(await page.$$eval("#card .by .av", a => a.map(x => x.title)), ["sam", "me", "review-bot"]);
  assert.match(await page.$eval("#card .by", d => d.textContent), /^by s · assigned mr$/);
  assert.match(await page.$eval("#card .goal", d => d.innerHTML), /^<span><em class="lb">Goal<\/em>/);  // a well: the caps label over the goal
  assert.deepEqual((await posts(page, "tree")).pop(), {cmd: "tree", op: "info", path: "/w/sidebar"});
  await page.evaluate(() => term.tree({op: "info", path: "/w/sidebar", dirty: 3, unpushed: 0, commit: Date.now() - 7200e3}));
  assert.equal(await page.$eval("#card .st", d => d.textContent), "3uncommitted0unpushed2hlast commit");
  const labels = await page.$$eval("#card button", b => b.map(x => x.textContent.trim()));
  for (const l of ["Terminal", "Claude", "Open !51", "Copy", "Close 0"]) assert(labels.includes(l), l);
  // the goal edits in place: Enter saves, Escape only leaves the edit
  await page.click("#card .goal"); await page.fill("#card textarea", "Popover card");
  assert.match(await page.$eval("#card .hint", d => d.textContent), /12 \/ 500/);
  await page.$eval("#card textarea", t => t.dispatchEvent(new KeyboardEvent("keydown", {key: "Enter", keyCode: 229, bubbles: true, cancelable: true})));
  assert.equal(await page.$$eval("#card textarea", x => x.length), 1, "WebKit's Enter that ends an IME word doesn't save");
  await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "tree")).pop(), {cmd: "tree", op: "goal", path: "/w/sidebar", text: "Popover card"});
  await page.click("#card .goal"); await page.keyboard.press("Escape");
  assert.equal(await page.$eval("#card", d => d.hidden), false); assert.match(await page.$eval("#card .goal", d => d.textContent), /Popover card/);
  await page.keyboard.press("Escape");
  // greenlight's next step: asked for on open, a click starts Claude with it
  await row("sidebar").click({button: "right"});
  assert.deepEqual((await posts(page, "suggest")).pop(), {cmd: "suggest", name: "sidebar"});
  assert.match(await page.$eval("#card .nx", b => b.textContent), /Suggesting a next step/);
  await page.evaluate(() => term.suggest({name: "sidebar", label: "Fix lint job", prompt: "Fix the failing lint job on !51 and push."}));
  assert.match(await page.$eval("#card .nx", b => b.textContent), /Fix lint job.*Fix the failing lint job/);
  await page.click("#card .nx");
  assert.match((await posts(page, "in")).pop().d, /^claude -- \$'Fix the failing lint job on !51 and push\.'/);
  // Copy opens a small menu
  await row("sidebar").click({button: "right"}); await page.click("#card button:has-text('Copy')"); await page.click("#menu button:text-is('Branch name')");
  assert.equal((await posts(page, "copy")).pop().text, "term-sidebar");
  // delete: reads the worktree first; dirty lists what's lost and forces
  const del = async info => { await row("sidebar").click({button: "right"}); await page.click("#card button.del");
    assert.deepEqual((await posts(page, "tree")).pop(), {cmd: "tree", op: "info", path: "/w/sidebar"});
    await page.evaluate(info => term.tree({op: "info", path: "/w/sidebar", ...info}), info) };
  await del({dirty: 3, untracked: 1, unpushed: 0, files: [["M", "a.js"], ["M", "b.js"], ["??", "new.txt"]]});
  await page.waitForSelector("#dlg:not([hidden]) .lost");
  assert.match(await page.$eval("#dlg .lost", d => d.textContent), /2 uncommitted changesa\.js\nb\.js1 untracked filenew\.txt/);
  assert.equal(await page.$("#dlg input[type=checkbox]"), null, "dirty: no Don't ask again");
  assert.equal(await page.$eval("#dlg button.danger", b => b.textContent), "Delete anyway");
  await page.keyboard.press("Escape"); assert.equal((await posts(page, "tree")).pop().op, "info", "Escape deletes nothing");
  // clean: confirm with "Don't ask again", then the server refuses (dirty since), and that asks to force
  await del({dirty: 0, unpushed: 0});
  await page.waitForSelector("#dlg:not([hidden]) .note");
  await page.evaluate(() => document.activeElement.blur()); await page.keyboard.press("Tab");  // a click beside it, then Tab: back to Cancel, never the checkbox whose ↵ submits Delete
  assert.equal(await page.evaluate(() => document.activeElement.textContent), "Cancel", "Tab after a click beside Delete's dialog: its Cancel");
  const inDlg = () => page.evaluate(() => [$("dlg").contains(document.activeElement), document.activeElement.textContent || document.activeElement.type]);
  const walk = []; for (let i = 0; i < 4; i++) { await page.keyboard.press("Tab"); walk.push(await inDlg()) }
  assert.ok(walk.every(([i]) => i) && walk.some(([, t]) => t === "Cancel"), `Tab wraps inside the dialog, round to Cancel again: ${JSON.stringify(walk)}`);
  await page.focus("#dlg input[type=checkbox]"); await page.evaluate(() => document.activeElement.blur()); await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => document.activeElement.type), "checkbox", "slipped out from its checkbox: back to it");
  await page.keyboard.press("Enter"); assert.equal((await posts(page, "tree")).pop().op, "info", "↵ on Delete's checkbox deletes nothing");
  await page.focus("#dlg button.danger"); await page.evaluate(() => document.activeElement.blur()); await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => document.activeElement.textContent), "Cancel", "slipped out from Delete: Tab goes back to Cancel, not Delete");
  await page.focus("#dlg [data-esc]"); await page.evaluate(() => { const c = document.querySelector("#dlg [data-esc]"); c.disabled = true; c.blur() }); await page.keyboard.press("Escape");
  assert.equal(await page.evaluate(() => $("dlg").contains(document.activeElement) && !document.activeElement.matches(".danger, :disabled")), true, "where it was is disabled now: Esc still lands in the dialog, never dead");
  await page.evaluate(() => { document.querySelector("#dlg [data-esc]").disabled = false });
  await page.check("#dlg input[type=checkbox]"); await page.click("#dlg button.danger"); await page.evaluate(() => new Promise(r => setTimeout(r)));  // the terminal's deferred refocus lands before the next dialog
  assert.deepEqual((await posts(page, "tree")).pop(), {cmd: "tree", op: "rm", path: "/w/sidebar"});
  assert.equal((await lastSave(page)).noAskDel, true);
  await page.evaluate(() => term.tree({op: "rm", path: "/w/sidebar", risks: ["3 uncommitted files", "1 commit no remote has (the local branch keeps them)"]}));
  await page.waitForSelector("#dlg:not([hidden]) li:has-text('3 uncommitted files')");
  assert.match(await page.$eval("#dlg ul", d => d.textContent), /1 commit no remote hasbranch keeps it/);
  assert.equal(await page.evaluate(() => document.activeElement.textContent), "Keep it");
  await page.click("#dlg button.danger");
  assert.deepEqual((await posts(page, "tree")).pop(), {cmd: "tree", op: "rm", path: "/w/sidebar", force: true});
  // next time: no confirm; a success closes its terminals
  await row("sidebar").click({button: "right"}); await page.click("#card button:text-is('Terminal')");
  const opened = (await posts(page, "open")).pop(); assert.equal(opened.ws, "/w/sidebar");
  await del({dirty: 0, unpushed: 0});
  assert.equal(await page.$eval("#dlg", d => d.hidden), true);
  assert.deepEqual((await posts(page, "tree")).pop(), {cmd: "tree", op: "rm", path: "/w/sidebar"});
  await page.evaluate(() => term.tree({op: "rm", path: "/w/sidebar", ok: true}));
  assert.deepEqual((await posts(page, "close")).map(m => m.session).sort(), (await posts(page, "open")).filter(m => m.ws === "/w/sidebar").map(m => m.session).sort());
});

test("workspace card on hover: stays over the sidebar and the card, closes over the terminal, and doesn't flicker between them", async page => {
  await page.evaluate(() => newTab()); await page.waitForTimeout(200);
  const hidden = () => page.$eval("#card", c => c.hidden), box = s => page.$eval(s, e => { const b = e.getBoundingClientRect(); return {x: b.x, y: b.y, w: b.width, h: b.height} });
  const row = await page.locator(".ws", {hasText: "fix-login"}).first().boundingBox(), on = [row.x + 20, row.y + row.height / 2];
  const st = await box("#stage"), term = [st.x + st.w - 80, st.y + st.h - 40], tree = await box("#tree"), gap = [tree.x + 30, tree.y + tree.h - 8];
  let pt0 = on;  // where glide starts from
  const open = async () => { await page.mouse.move(...on, {steps: 4}); pt0 = on; await page.waitForTimeout(450); assert.equal(await hidden(), false, "resting on a row opens its card") };
  // every step of a move is watched, so a close-and-reopen on the way shows up
  const glide = async (to, steps = 10) => { const seen = []; for (let i = 1; i <= steps; i++) { await page.mouse.move(pt0[0] + (to[0] - pt0[0]) * i / steps, pt0[1] + (to[1] - pt0[1]) * i / steps); seen.push(await hidden()) } pt0 = to; return seen };
  await open(); await page.mouse.move(...term, {steps: 8}); await page.waitForTimeout(350);
  assert.equal(await hidden(), true, "row → terminal: the card closes");
  await open(); const c = await box("#card"), inCard = [c.x + 40, c.y + 40];
  assert.deepEqual(await glide(inCard), Array(10).fill(false), "row → card: open the whole way");
  await page.waitForTimeout(350); assert.equal(await hidden(), false, "resting in the card keeps it");
  assert.deepEqual(await glide(on), Array(10).fill(false), "card → row: still open");
  assert.deepEqual(await glide(gap), Array(10).fill(false), "row → the sidebar's empty space: still open");
  await page.waitForTimeout(350); assert.equal(await hidden(), false, "resting on the sidebar keeps it");
  await page.mouse.move(...inCard, {steps: 6}); await page.mouse.move(...term, {steps: 6}); await page.waitForTimeout(350);
  assert.equal(await hidden(), true, "card → terminal: the card closes");
  await open(); await page.mouse.move(st.x + 30, st.y + st.h - 40); await page.mouse.move(...gap); await page.waitForTimeout(350);
  assert.equal(await hidden(), false, "a brush over the terminal and back onto the sidebar doesn't close it");
  await page.mouse.move(...term, {steps: 4}); await page.waitForTimeout(350); assert.equal(await hidden(), true, "sidebar gap → terminal: the card closes");
  await page.locator(".ws", {hasText: "fix-login"}).first().click({button: "right"}); await page.mouse.move(...term, {steps: 4}); await page.waitForTimeout(350);
  assert.equal(await hidden(), false, "a card you opened (right-click) stays until Esc or a click outside");
});

test("workspace card: a long name, branch and next step stay inside the card", async page => {
  const b = "auto-reviewbot-health-check-devbox-run-160-20261111T1100";
  await page.evaluate(b => { term.workspaces({trees: [{ade: "cmux", project: "octo/greenlight", name: b, path: "/w/run160", branch: b, main: false, agent: "done", state: "raised", puck: b}]});
    term.suggest({name: b, label: "Confirm run deletion", prompt: "Check open MR on branch " + b + b}) }, b);
  await page.locator(".ws", {hasText: "auto-reviewbot"}).first().click({button: "right"});
  await page.waitForSelector("#card:not([hidden])");
  const over = await page.$eval("#card", c => [...c.querySelectorAll("*")].filter(e => e.getBoundingClientRect().right > c.getBoundingClientRect().right + 1).map(e => e.className || e.tagName));
  assert.ok(await page.$("#card .nx:not([hidden])"), "the next step shows");
  assert.deepEqual(over, []);
});
test("diff: files and the patch as text; a note on a line goes to the workspace's Claude, sent to it when no pane is open (Copy still copies)", async page => {
  await page.evaluate(() => term.workspaces({trees: [{ade: "basement", project: "octo/g", name: "df", path: "/w/df", branch: "df", main: false, agent: "none"}]}));
  await page.locator(".ws", {hasText: "df"}).first().click({button: "right"});
  await page.waitForSelector("#card:not([hidden])"); await page.click("#card button:has-text('Diff')");
  assert.deepEqual((await posts(page, "tree")).pop(), {cmd: "tree", op: "diff", path: "/w/df", text: "branch"});
  await page.evaluate(() => term.tree({op: "diff", path: "/w/df", mode: "branch", base: "origin/main", cut: false, files: [["a.js", "1", "1"]],
    patch: "diff --git a/a.js b/a.js\nindex 1..2 100644\n--- a/a.js\n+++ b/a.js\n@@ -1,2 +1,2 @@\n keep\n-old <b>\n+new <img src=x onerror=alert(1)>\n"}));
  await page.waitForSelector("#dlg:not([hidden]) .dfb");
  assert.equal(await page.$eval("#dlg .dsum", d => d.textContent), "1 file · +1 −1");
  assert.equal(await page.$("#dlg .dfv img"), null, "patch text is text");
  await page.click("#dlg .dl.ad"); await page.fill("#dlg .dn textarea", "why?");
  assert.equal(await page.$eval("#dlg button.pri", b => b.textContent), "Send 1 note to Claude");
  await page.click("#dlg button:has-text('Copy notes')");
  assert.match((await posts(page, "copy")).pop().text, /^Notes on the diff \(this branch vs origin\/main\):\n- a\.js:2: why\?$/, "Copy notes: copied");
  await page.click("#dlg button.pri");
  const fb = (await posts(page, "tree")).pop();
  assert.equal(fb.op, "feedback", "no Claude open: sent through dash.py, which starts one if idle"); assert.equal(fb.path, "/w/df");
  assert.match(fb.text, /^Notes on the diff \(this branch vs origin\/main\):\n- a\.js:2: why\?$/);
  assert.equal(await page.evaluate(() => dnotes.get("/w/df").length), 1, "kept until dash.py says it landed");
  await page.evaluate(() => term.tree({op: "feedback", path: "/w/df", ok: true, via: "launch", agent: "claude", notes: 1}));
  assert.equal(await page.evaluate(() => dnotes.has("/w/df")), false, "landed: the notes go");
});
test("new workspace: the branch is the goal's slug; a taken branch opens Advanced and says so", async page => {
  await page.click("#shead button[aria-label='New workspace']"); await page.waitForSelector("#dlg:not([hidden]) textarea:focus");
  await page.selectOption("#dlg select", "/w/widgets");
  await page.keyboard.type("Fix login");
  assert.match(await page.$eval("#dlg .note2", d => d.textContent), /^Creates fix-login in acme\/widgets from the default branch$/);
  // the dialog holds Tab (issue 365's trap): past the closed Advanced to Create workspace and round, and ⌥Tab (WebKit's every-control Tab) too
  const walk = []; for (let i = 0; i < 12; i++) { await page.keyboard.press(i % 3 ? "Tab" : "Alt+Tab"); walk.push(await page.evaluate(() => [...$("dlg").querySelectorAll("*")].indexOf(document.activeElement))) }
  const pri = await page.evaluate(() => [...$("dlg").querySelectorAll("*")].indexOf($("dlg").querySelector("button.pri")));
  assert.ok(walk.every((x, i) => x >= 0 && x !== walk[i - 1]) && walk.includes(pri), `every Tab moves on inside the dialog, Advanced closed: ${walk}`);
  assert.ok(await page.evaluate(() => { const t = $("dlg").querySelector("textarea"), ev = new KeyboardEvent("keydown", {key: "Tab", isComposing: true, bubbles: true, cancelable: true});
    t.focus(); t.dispatchEvent(ev); return !ev.defaultPrevented && document.activeElement === t }), "an IME's Tab mid-composition is its own: the trap leaves it be");
  assert.ok(await page.evaluate(() => { const t = $("dlg").querySelector("textarea"), ev = new KeyboardEvent("keydown", {key: "Tab", keyCode: 229, bubbles: true, cancelable: true});
    t.focus(); t.dispatchEvent(ev); return !ev.defaultPrevented }), "so is its committing Tab (keyCode 229, Safari's isComposing false)");
  await page.click("#dlg button.pri");
  assert.equal(await page.$eval("#dlg .err", d => d.textContent), "acme/widgets already has a workspace on fix-login");
  assert.equal(await page.$eval("#dlg details", d => d.open), true);
  await page.fill("#dlg textarea", "Login keeps the page you were on!"); await page.click("#dlg button.pri");
  const p = (await posts(page, "tree")).pop(); assert.equal(p.op, "new"); assert.equal(p.path, "/w/widgets");
  assert.deepEqual(JSON.parse(p.text), {name: "login-keeps-the-page-you", base: "", goal: "Login keeps the page you were on!", agent: true, setup: ""});
});
test("new workspace: one that can't be made comes back with what you typed and why", async page => {
  await page.setViewportSize({width: 480, height: 640});  // the smallest window: the form scrolls
  await page.evaluate(() => newWsDialog()); await page.waitForSelector("#dlg:not([hidden]) textarea:focus");
  await page.fill("#dlg textarea", "Keep the page you were on"); await page.fill('#dlg input[placeholder="the default branch"]', "develop");
  await page.uncheck("#dlg .tile input"); await page.click("#dlg button.pri");
  const sent = JSON.parse((await posts(page, "tree")).pop().text);
  const error = "widgets already has a branch named keep-the-page-you-were: pick another name";
  await page.evaluate(error => term.tree({op: "new", path: "/w/widgets", error}), error);
  assert.equal(await page.$eval("#dlg .err", d => d.textContent), `Couldn't make it: ${error}`);
  assert.equal(await page.evaluate(() => document.activeElement.value), sent.name, "the branch is ready to type over");
  assert.equal(await page.$eval("#dlg .err", d => { const r = d.getBoundingClientRect(); return document.elementFromPoint(r.left + 4, r.bottom - 3) === d }), true, "the reason is in view");
  await page.keyboard.type("keep-page"); await page.keyboard.press("Enter");
  assert.deepEqual(JSON.parse((await posts(page, "tree")).pop().text), {...sent, name: "keep-page"}, "the goal, base and agent choice are kept");
  await page.evaluate(() => term.tree({op: "new", path: "/w/elsewhere", error: "no"}));
  assert.equal(await page.$eval("#dlg h3", d => d.textContent), "Couldn't make the workspace", "not the one asked for here: only the reason");
});
test("an answer that comes back while you're writing in a dialog waits for it to close", async page => {
  const title = () => page.$eval("#dlg h3", d => d.textContent);
  await page.evaluate(() => newWsDialog()); await page.waitForSelector("#dlg:not([hidden]) textarea:focus");
  await page.keyboard.type("A long goal ");
  await page.evaluate(() => { term.tree({op: "goal", path: "/w/widgets", error: "no answer"}); term.tree({op: "ready", path: "/w/widgets", error: "not yours"}) });
  await page.waitForTimeout(100);
  await page.keyboard.type("still being written");
  assert.equal(await page.$eval("#dlg textarea", t => t.value), "A long goal still being written");
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => $("dlg").textContent.includes("Couldn't save the goal"));
  await page.click("#dlg button"); await page.waitForFunction(() => $("dlg").textContent.includes("not yours"));
  assert.match(await title(), /^Didn't mark .* ready$/, "one after the other");
  await page.click("#dlg button"); await page.waitForTimeout(50);
  assert.equal(await page.$eval("#dlg", d => d.hidden), true, "then none");
});
test("a narrow window keeps the strip's + in view, and New workspace's footer whole", async page => {
  await page.setViewportSize({width: 480, height: 640});
  await page.evaluate(() => { for (let i = 0; i < 4; i++) newTab() });
  const at = await page.evaluate(() => { const b = $("newtab").getBoundingClientRect(), s = $("tabs").getBoundingClientRect();
    return {over: $("tabs").scrollWidth > $("tabs").clientWidth, inside: b.left >= s.left && b.right <= s.right + 1, hit: document.elementFromPoint(b.left + 14, b.top + 14)?.closest("#newtab") != null} });
  assert.deepEqual(at, {over: true, inside: true, hit: true}, "the tabs scroll under the +");
  await page.evaluate(() => newWsDialog()); await page.waitForSelector("#dlg:not([hidden]) textarea:focus");
  const whole = () => page.$eval("#dlg .btns .note2", d => d.scrollWidth <= d.clientWidth && d.scrollHeight <= d.clientHeight && getComputedStyle(d).whiteSpace === "normal");
  assert.equal(await whole(), true, "the hint");
  await page.keyboard.type("Fix the login page so it keeps the page you were on");
  assert.equal(await whole(), true, "the sentence with the branch in it");
  assert.doesNotMatch(await page.$eval("#dlg", d => d.textContent), /beside the repo/, "Worktrunk's config picks the folder: the page doesn't guess it");
});
test("new workspace: its row shows at once, and its section and project open if they were shut", async page => {
  const row = () => page.$$eval("#tree .ws", r => r.filter(x => x.querySelector(".wn").textContent === "new-one").map(x => x.querySelector(".br")?.textContent || "bare"));
  await page.click("#tree .grp.prj:has-text('acme/widgets')"); await page.click("#tree .grp.sec:has-text('Workspaces')");
  await page.evaluate(() => term.tree({op: "new", path: "/w/new-one", ok: true}));
  assert.deepEqual(await row(), ["bare"], "before the ADE lists it: a row by its tab, the section opened");
  assert.equal(await page.evaluate(() => curWs), "/w/new-one");
  await page.evaluate(t => term.workspaces({trees: [...t, {ade: "orca", project: "acme/widgets", name: "new-one", path: "/w/new-one", branch: "new-one", main: false, agent: "working"}]}), TREES.trees);
  assert.deepEqual(await row(), ["new-one"], "listed: under its project, which was shut and is opened");
  await page.click("#tree .grp.prj:has-text('acme/widgets')"); await page.evaluate(t => term.workspaces({trees: [...t, {ade: "orca", project: "acme/widgets", name: "new-one", path: "/w/new-one", branch: "new-one", main: false, agent: "working"}]}), TREES.trees);
  assert.deepEqual(await row(), [], "shut it yourself afterwards: it stays shut");
});
test("new workspace: treeDone attaches to the returned Basement tmux session", async page => {
  await page.evaluate(() => term.tree({op: "new", path: "/w/new-sess", repo: "/w/widgets", ok: true, session: "mc-1234abcd"}));
  const opened = (await posts(page, "open")).pop();
  assert.equal(opened.ws, "/w/new-sess");
  assert.equal(opened.session, "mc-1234abcd", "attaches to the returned tmux session");
  await page.evaluate(() => term.tree({op: "new", path: "/w/new-bad", repo: "/w/widgets", ok: true, session: "bad-session"}));
  const fallback = (await posts(page, "open")).pop();
  assert.equal(fallback.ws, "/w/new-bad");
  assert.match(fallback.session, /^mc-/, "invalid session falls back to a fresh mc- session");
});
test("Hosts is the first section, above Needs you and Working", async page => {
  await page.evaluate(() => { newTab("/w/fix-login"); newTab("/w/sidebar"); const [a, b] = [...panes.values()]; a.title = "✳ asks"; a.bell = true; b.title = "⠋ busy"; b.st = "work"; render() });
  assert.deepEqual(await page.$$eval("#tree .box", b => b.map(x => x.className).slice(0, 4)), ["box s-host", "box s-need", "box s-work", "box s-ws"]);
});
test("ports: a remote port tunnels on click; the app's opening / open / failed relabel the row", async page => {
  await page.evaluate(() => term.workspaces({trees: [{ade: "basement", project: "octo/g", name: "pt", path: "/w/pt", branch: "pt", main: false, agent: "none"}]}));
  await page.locator(".ws", {hasText: "pt"}).first().click({button: "right"}); await page.waitForSelector("#card:not([hidden])");
  await page.evaluate(() => term.tree({op: "info", path: "/w/pt", dirty: 0, unpushed: 0, ports: [5173], procs: {5173: "vite"}}));
  const row = () => page.$eval("#card .pr", r => r.querySelector("i").className + "|" + r.querySelector("span").textContent + "|" + r.querySelector("button").textContent);
  assert.match(await page.$eval("#card .pth", d => d.textContent), /on devbox · tunnels on click/);
  assert.equal(await row(), "|vite|Tunnel & open");
  await page.click("#card .pr button"); assert.deepEqual((await posts(page, "port")).pop(), {cmd: "port", port: 5173, ws: "/w/pt"});
  await page.evaluate(() => term.tunnel("devbox:5173", "opening")); assert.equal(await row(), "opening|vite · tunnel opening…|Cancel");
  await page.click("#card .pr button"); assert.deepEqual((await posts(page, "untunnel")).pop(), {cmd: "untunnel", port: 5173, ws: "/w/pt"});
  await page.evaluate(() => term.tunnel("devbox:5173", "failed")); assert.equal(await row(), "failed|vite · tunnel failed|Retry");
  await page.evaluate(() => term.tunnel("devbox:5173", "open")); assert.equal(await row(), "open|vite · tunnel open|Open");
}, "?host=devbox");
test("workspace card: Review runs Claude with the repo's prompt, in place of the next step", async page => {
  const prompt = "Review !58 at abc123.\nIt's\tyours: don't post.";
  await page.evaluate(prompt => term.workspaces({trees: [{ade: "cmux", project: "octo/greenlight", name: "rv", path: "/w/rv", branch: "rv", main: false, agent: "done", state: "needs", puck: "rv",
    mr: {ref: "!58", state: "opened", web_url: "https://gl/mr/58"}, moves: [{kind: "review", prompt, own: true, repo: "greenlight"}]}]}), prompt);
  await page.locator(".ws", {hasText: "rv"}).first().click({button: "right"});
  await page.waitForSelector("#card:not([hidden])");
  assert.equal(await page.$("#card .nx"), null, "Review replaces the next step");
  assert.equal((await posts(page, "suggest")).length, 0);
  assert.equal(await page.$eval("#card .rv .go", b => b.textContent), "Review !58Claude drafts it; nothing posts until you pick");
  assert.equal(await page.$eval("#card .rv", b => b.className), "rv or", "one move: its own color");
  const over = await page.$eval("#card", c => [...c.querySelectorAll("*")].filter(e => e.getBoundingClientRect().right > c.getBoundingClientRect().right + 1).map(e => e.className || e.tagName));
  assert.deepEqual(over, []);
  await page.click("#card .rv .mn"); await page.click("#menu button:text-is('Show the prompt')");
  assert.equal(await page.$eval("#card .rvp", d => d.textContent), prompt);
  await page.click("#card .rv .mn"); await page.click("#menu button:text-is('Copy prompt')");
  assert.equal((await posts(page, "copy")).pop().text, prompt);
  await page.click("#card .rv .mn"); await page.click("#menu button:has-text('Edit greenlight')");
  assert.deepEqual((await posts(page, "settings")).pop(), {cmd: "settings", repo: "greenlight", kind: "review"});
  await page.locator(".ws", {hasText: "rv"}).first().click({button: "right"}); await page.click("#card .rv .go");
  assert.equal((await posts(page, "in")).pop().d, "claude -- $'Review !58 at abc123.\\x0aIt\\'s\\x09yours: don\\'t post.'\r");
});
test("workspace card: the most urgent move on top, the rest under it, Terminal and Claude below", async page => {
  await page.evaluate(() => term.workspaces({trees: [{ade: "cmux", project: "octo/greenlight", name: "fx", path: "/w/fx", branch: "fx", main: false, agent: "done", state: "needs", puck: "fx",
    mr: {ref: "!60", state: "opened", target_branch: "main"}, moves: [{kind: "threads", n: 2, prompt: "fix threads", own: false, repo: "greenlight"}, {kind: "ci", prompt: "fix ci", own: false, repo: "greenlight"}]}]}));
  await page.locator(".ws", {hasText: "fx"}).first().click({button: "right"});
  await page.waitForSelector("#card:not([hidden])");
  const kids = await page.$$eval("#card > *", k => k.map(e => e.className));
  assert.ok(kids.indexOf("rv bl") >= 0 && kids.indexOf("rv bl") < kids.indexOf("also") && kids.indexOf("also") < kids.indexOf("acts"), kids.join(","));
  assert.match(await page.$eval("#card .rv .go", b => b.textContent), /^Resolve 2 threads/, "several fixes: blue");
  assert.equal(await page.$("#card .nx"), null);
  await page.click("#card .also button:text-is('Fix CI')");
  assert.equal((await posts(page, "in")).pop().d, "claude -- $'fix ci'\r");
});
test("workspace card: a trees poll redraws its agent's pill, buttons and held moves; a quiet one leaves the DOM, focus and a half-typed goal alone (#363)", async page => {
  const tree = x => ({ade: "cmux", project: "octo/greenlight", name: "fx", path: "/w/fx", branch: "fx", main: false, agent: "done", state: "needs", puck: "fx",
    resume: {session: "mc-fx-1", harness: "claude"},
    mr: {ref: "!60", state: "opened"}, moves: [{kind: "threads", n: 2, prompt: "fix threads", own: false, repo: "greenlight"}, {kind: "ci", prompt: "fix ci", own: false, repo: "greenlight"}], ...x});
  const poll = x => page.evaluate(t => term.workspaces({trees: [t]}), tree(x));
  const look = () => page.$eval("#card", c => ({pill: c.querySelector(".hd .pill")?.textContent ?? null,
    acts: [...c.querySelectorAll(".acts > button")].slice(0, 2).map(b => `${b.className}|${b.disabled}|${b.textContent.trim()}`),
    move: [c.querySelector(".rv").className, c.querySelector(".rv .go").disabled, c.querySelector(".rv .go small").textContent],
    also: [...c.querySelectorAll(".also button")].map(b => b.disabled)}));
  const open = async () => { await page.locator(".ws", {hasText: "fx"}).first().click({button: "right"}); await page.waitForSelector("#card:not([hidden])") };
  const asks = async () => (await posts(page, "tree")).filter(o => o.op === "info").length + (await posts(page, "suggest")).length;
  await poll({}); await open();
  const idle = {pill: "Agent done", acts: ["|false|Terminal", "pri|false|Claude"], move: ["rv bl", false, "Claude fixes and drafts replies; you OK the push"], also: [false]};
  assert.deepEqual(await look(), idle);
  const a0 = await asks();
  // the agent starts while the card stays open: pill, agent button and moves all say so; the focused agent button hands focus to the card
  await page.focus("#card .acts > :nth-child(2)");
  await poll({agent: "working"});
  assert.deepEqual(await look(), {pill: "Agent working", acts: ["|false|Terminal", "pri|true|Claude"], move: ["rv busy", true, "Unlocks when the agent stops"], also: [true]});
  assert.equal(await page.$eval("#card .acts > :nth-child(2)", b => b.title), "Its agent is working");
  assert.equal(await page.evaluate(() => document.activeElement.id), "card", "focus stays in the card");
  // a poll that changes nothing: every part is the same node, and focus stays on the button you're on
  await page.focus("#card .acts > :nth-child(1)");
  await page.evaluate(() => { window.__k = [".hd", ".acts > :nth-child(1)", ".acts > :nth-child(2)", ".rv", ".rvp", ".also", ".conn"].map(s => document.querySelector("#card " + s)) });
  assert.equal(await page.evaluate(() => window.__k.every(Boolean)), true, "every tracked node exists");
  await poll({agent: "working"});
  assert.deepEqual(await page.evaluate(() => window.__k.map((n, i) => n === document.querySelector("#card " + [".hd", ".acts > :nth-child(1)", ".acts > :nth-child(2)", ".rv", ".rvp", ".also", ".conn"][i]))),
    [true, true, true, true, true, true, true], "an unchanged poll leaves the card alone");
  assert.equal(await page.evaluate(() => document.activeElement.textContent.trim()), "Terminal");
  // it stops: everything comes back, and focus on a redrawn but enabled control follows it to its replacement
  await page.focus("#card .rv .mn");
  await poll({});
  assert.deepEqual(await look(), idle);
  assert.equal(await page.evaluate(() => document.activeElement === document.querySelector("#card .rv .mn")), true, "focus follows the redrawn move's menu");
  assert.equal(await asks(), a0, "a poll asks no tree info and no suggestion");
  // a half-typed goal and a shown prompt survive a poll that redraws the move; the new move's menu hides its own preview
  await page.click("#card .rv .mn"); await page.click("#menu button:text-is('Show the prompt')");
  await page.click("#card .goal"); await page.keyboard.type("half a goal");
  await poll({agent: "working"});
  assert.deepEqual(await page.evaluate(() => [document.activeElement.tagName, document.activeElement.value]), ["TEXTAREA", "half a goal"]);
  assert.equal(await page.$eval("#card .rvp", d => d.hidden), false, "the prompt stays shown");
  await page.keyboard.press("Escape");
  await poll({agent: "working", goal: "Set elsewhere"});
  assert.match(await page.$eval("#card .goal", g => g.textContent), /Set elsewhere/, "not editing: a goal set elsewhere shows");
  await page.click("#card .rv .mn"); await page.click("#menu button:text-is('Hide the prompt')");
  assert.equal(await page.$eval("#card .rvp", d => d.hidden), true, "the redrawn menu drives the preview on screen");
  // it waits on you with a terminal open: Answer becomes the primary
  const n0 = await page.evaluate(() => tabs.length);
  await page.evaluate(() => newTab("/w/fx")); await page.waitForFunction(n => tabs.length > n, n0); await open();
  await poll({agent: "waiting"});
  assert.deepEqual((await look()).acts, ["pri|false|Answer", "|true|Claude"]);
  assert.equal((await look()).pill, "Agent waiting");
  // it finishes: a real click on the agent button the poll re-enabled starts the default agent in a new tab
  await poll({agent: "done"});
  const n = await page.evaluate(() => tabs.length);
  await page.click("#card .acts > :nth-child(2)");
  assert.equal(await page.evaluate(() => tabs.length), n + 1, "a new tab");
  assert.equal(await page.$eval("#card", c => c.hidden), true);
  // a card opened by hover never takes focus from the terminal on a poll
  const before = await page.evaluateHandle(() => document.activeElement);  // the new tab's terminal
  await page.hover("#stage"); await page.locator(".ws", {hasText: "fx"}).first().hover(); await page.waitForSelector("#card:not([hidden])");
  await poll({agent: "working"});
  assert.equal(await page.$eval("#card .hd .pill", p => p.textContent), "Agent working");
  assert.equal(await page.evaluate(b => document.activeElement === b, before), true, "the terminal keeps the keys");
  // the default agent changes in Settings: its button names the new one, never the one the card opened with
  await page.evaluate(t => term.workspaces({trees: [t], agents: ["codex"]}), tree({agent: "done"}));
  assert.equal(await page.$eval("#card .acts > :nth-child(2)", b => b.textContent.trim()), "Codex");
  assert.ok(await page.$("#card .acts > :nth-child(2) [data-icon=openai]"), "and its mark");
});
test("workspace card: after any trees poll the open card matches a fresh reopen: a stuck step, moves that come or go, CI (#363)", async page => {
  const mv = (kind, n) => ({kind, n, prompt: "fix " + kind, own: false, repo: "greenlight"}), stuck = {stuck: true, reason: "Failed 2× on this step"};
  const mr = pipeline => ({ref: "!60", state: "opened", target_branch: "main", pipeline});
  const tree = x => ({ade: "cmux", project: "octo/greenlight", name: "fx", path: "/w/fx", branch: "fx", main: false, agent: "done", state: "needs", puck: "fx", mr: mr("running"), ...x});
  const poll = x => page.evaluate(t => term.workspaces({trees: [t]}), tree(x));
  const open = async () => { await page.locator(".ws", {hasText: "fx"}).first().click({button: "right"}); await page.waitForSelector("#card:not([hidden])") };
  const html = () => page.$eval("#card", c => [...c.children].map(n => n.outerHTML).join("\n"));
  await page.evaluate(() => term.suggest({name: "fx", label: "Next", prompt: "Do the next thing."}));
  await poll({}); await open();
  for (const x of [{agent: "working"}, {attempts: stuck}, {agent: "working", attempts: stuck}, {attempts: stuck}, {agent: "working"}, {},
    {mr: mr("failed"), moves: [mv("ci"), mv("threads", 2)]}, {mr: mr("running"), moves: [mv("threads", 2)]}, {mr: mr("success"), moves: [mv("threads", 3), mv("ci")]},
    {agent: "working", moves: [mv("threads", 3), mv("ci")]}, {moves: [mv("ci")]}, {}]) {
    await poll(x); const live = await html();
    await page.keyboard.press("Escape"); await open();
    assert.equal(live, await html(), "after a poll to " + JSON.stringify(x));
  }
  // focus on the next step when the agent starts goes to the card; on an Also button it follows the redrawn one
  await page.focus("#card .nx"); await poll({agent: "working"});
  assert.equal(await page.evaluate(() => document.activeElement.id), "card", "the disabled next step hands focus to the card");
  await poll({moves: [mv("ci"), mv("threads", 2)]}); await page.keyboard.press("Escape"); await open();
  await page.focus("#card .also button"); await poll({moves: [mv("ci"), mv("threads", 3)]});
  assert.equal(await page.evaluate(() => document.activeElement.textContent), "Resolve 3", "focus follows the Also button");
  // a move's menu left open while a poll redraws the move closes and hands focus back to the card, rather than stranding it on body
  await page.click("#card .rv .mn"); assert.equal(await page.$eval("#menu", m => m.hidden), false);
  assert.equal(await page.evaluate(() => document.querySelector("#menu").contains(document.activeElement)), true, "menu item has focus");
  await poll({agent: "working", moves: [mv("ci"), mv("threads", 3)]});
  assert.equal(await page.$eval("#menu", m => m.hidden), true);
  assert.equal(await page.evaluate(() => document.activeElement.id), "card", "closing the move menu returns focus to the card");
  await page.click("#card .rv .mn"); await page.click("#menu button:text-is('Show the prompt')");
  assert.equal(await page.$eval("#card .rvp", d => d.hidden), false, "the redrawn move's menu shows its preview");
});
test("workspace card: poll edge cases — newly needed suggest, fresh move/footer closures, Copy menu, landing moves, clamp, goal race (#363)", async page => {
  const tree = x => ({ade: "cmux", project: "octo/greenlight", name: "fx", path: "/w/fx", branch: "feat-a", main: false, agent: "done", state: "needs", puck: "fx",
    mr: {ref: "!60", web_url: "https://gl/mr/60", state: "opened"}, moves: [{kind: "verify", prompt: "v1", agent: "claude", own: false, repo: "greenlight"},
      {kind: "ci", prompt: "ci-old", agent: "claude", own: false, repo: "greenlight"}], ...x});
  const poll = x => page.evaluate(t => term.workspaces({trees: [t]}), tree(x));
  const open = async () => { await page.locator(".ws", {hasText: "fx"}).first().click({button: "right"}); await page.waitForSelector("#card:not([hidden])") };
  await poll({}); await open();
  assert.equal((await posts(page, "suggest")).length, 0, "has moves: no suggest yet");
  // F2a: payload-only poll on .also (identical outerHTML, no reopen) runs the updated prompt and agent
  await poll({moves: [{kind: "verify", prompt: "v1", agent: "claude", own: false, repo: "greenlight"},
    {kind: "ci", prompt: "ci-new", agent: "codex", own: false, repo: "greenlight"}]});
  await page.click("#card .also button:text-is('Fix CI')");
  assert.match((await posts(page, "in")).pop().d, /^codex .*ci-new/, "Also runs the updated prompt and agent without reopening");
  // F2c: payload-only poll on .rv (verify agent change, identical outerHTML, no reopen) swaps both .rv and .rvp so menu and click stay live
  await poll({}); await open();
  await poll({moves: [{kind: "verify", prompt: "v1", agent: "codex", own: false, repo: "greenlight"},
    {kind: "ci", prompt: "ci-old", agent: "claude", own: false, repo: "greenlight"}]});
  await page.click("#card .rv .mn"); await page.click("#menu button:text-is('Show the prompt')");
  assert.equal(await page.$eval("#card .rvp", d => d.hidden), false, "paired .rvp still driven by .rv menu after _sig-only swap");
  await page.click("#card .rv .go");
  assert.match((await posts(page, "in")).pop().d, /^codex .*v1/, "top move runs the updated agent without reopening");
  // F2b + F3b: .ft reads polled branch & URL without outerHTML churn; Copy menu stays open and focused across an .rv redraw
  await poll({}); await open();
  await poll({branch: "feat-b", mr: {ref: "!60", web_url: "https://gl/mr/60-new", state: "opened"}});
  await page.click("#card .ft button:has-text('Copy')");
  assert.equal(await page.$eval("#menu", m => m.hidden), false);
  await poll({agent: "working", branch: "feat-b", mr: {ref: "!60", web_url: "https://gl/mr/60-new", state: "opened"}});
  assert.equal(await page.$eval("#menu", m => m.hidden), false, "Copy menu survives an .rv redraw");
  assert.equal(await page.evaluate(() => document.querySelector("#menu").contains(document.activeElement)), true, "Copy menu keeps focus");
  await page.click("#menu button:text-is('Branch name')");
  assert.equal((await posts(page, "copy")).pop().text, "feat-b", "Copy reads the polled branch");
  await page.click("#card .ft button:has-text('Open !60')");
  assert.equal((await posts(page, "url")).pop().url, "https://gl/mr/60-new", "Open MR reads the polled URL");
  // F3a (removal) + F1: poll removes .rv while its menu is open (focus returns to card) AND transitions to no moves + advice:null -> asks suggest once
  await open();
  await page.click("#card .rv .mn"); assert.equal(await page.$eval("#menu", m => m.hidden), false);
  await poll({moves: [], advice: null});
  assert.equal(await page.$eval("#menu", m => m.hidden), true);
  assert.equal(await page.evaluate(() => document.activeElement.id), "card", "removing .rv with its menu open returns focus to the card");
  assert.equal((await posts(page, "suggest")).length, 1, "newly appearing .nx/.rec requests suggest once");
  await poll({moves: [], advice: null});
  assert.equal((await posts(page, "suggest")).length, 1, "a repeat poll does not spam suggest");
  await page.evaluate(() => term.suggest({name: "fx", label: "Ship it", prompt: "Ship now.", advice: "Ready to ship."}));
  assert.match(await page.$eval("#card .nx", b => b.textContent), /Ship it/);
  assert.match(await page.$eval("#card .rec", d => d.textContent), /Ready to ship\./);
  // F4a + F4b: landing moves keyed by kind/step; mg.st, mg.ok (when unreplaced) & mg.no survive a move drop, while a new landing move replaces mg.ok
  await poll({moves: [{kind: "ready"}]});
  await page.click("#card .mg .go");
  assert.match(await page.$eval("#card .mg", d => d.className), /\bst\b/);
  await poll({moves: []});
  assert.match(await page.$eval("#card .mg", d => d.className), /\bst\b/, "in-flight spinner survives a poll without the move");
  await page.evaluate(() => term.tree({op: "ready", path: "/w/fx", ref: "!60"}));
  assert.match(await page.$eval("#card .mg", d => d.className), /\bok\b/);
  await poll({moves: []});
  assert.match(await page.$eval("#card .mg", d => d.className), /\bok\b/, "confirmation stays when poll drops the completed move");
  await poll({moves: [{kind: "merge", how: "Squash", target: "main"}]});
  assert.equal(await page.$$eval("#card .mg", a => a.length), 1, "new landing move replaces old ok without stacking");
  assert.match(await page.$eval("#card .mg .go", b => b.textContent), /Merge !60/, "new Merge replaces completed Ready");
  await page.click("#card .mg .go");
  assert.match(await page.$eval("#card .mg", d => d.className), /\barm\b/);
  await poll({moves: [{kind: "merge", how: "Squash", target: "main"}]});
  assert.match(await page.$eval("#card .mg", d => d.className), /\barm\b/, "armed Merge survives a poll");
  await page.click("#card .mg .go");
  await page.evaluate(() => term.tree({op: "merge", path: "/w/fx", ref: "!60", error: "branch protected"}));
  assert.match(await page.$eval("#card .mg", d => d.className), /\bno\b/);
  await poll({moves: []});
  assert.match(await page.$eval("#card .mg", d => d.textContent), /branch protected/, "refusal stays readable after poll drops the move");
  // F6a + F6b: live goal on Escape after poll, submit back to original value, partial + stale poll hold, palette visibility, and error revert
  await page.keyboard.press("Escape"); await poll({goal: "A", moves: []}); await open();
  await page.click("#card .goal");
  await poll({goal: "B", moves: []});
  await page.keyboard.press("Escape");
  assert.match(await page.$eval("#card .goal", g => g.textContent), /B/, "Escape after a poll shows the polled goal");
  await page.click("#card .goal"); await page.fill("#card textarea", "A"); await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "tree")).pop(), {cmd: "tree", op: "goal", path: "/w/fx", text: "A"});
  await page.evaluate(() => term.workspaces({trees: [], hostsPending: true}));  // partial poll omitting /w/fx must not drop goalHold
  await poll({goal: "B", moves: []});
  assert.match(await page.$eval("#card .goal", g => g.textContent), /A/, "stale in-flight poll after partial listing does not flip a just-saved goal back");
  assert.equal(await page.evaluate(() => goalOf("/w/fx", wsInfo("/w/fx"))), "A", "shared goalOf exposes held goal to other views");
  // two quick saves (B -> A -> A2): a poll reporting intermediate A still holds A2
  await page.click("#card .goal"); await page.fill("#card textarea", "A2"); await page.keyboard.press("Enter");
  await poll({goal: "A", moves: []});
  assert.match(await page.$eval("#card .goal", g => g.textContent), /A2/, "intermediate save landing does not drop the newer goal hold");
  await poll({goal: "A2", moves: []}); await poll({goal: "C", moves: []});
  assert.match(await page.$eval("#card .goal", g => g.textContent), /C/, "a new goal from elsewhere updates once confirmed");
  await page.click("#card .goal"); await page.fill("#card textarea", "D"); await page.keyboard.press("Enter");
  await page.evaluate(() => term.tree({op: "goal", path: "/w/fx", error: "disk full"}));
  await page.click("#dlg button");
  assert.match(await page.$eval("#card .goal", g => g.textContent), /C/, "failed save reverts to the server goal");
  await page.click("#card .goal"); await page.fill("#card textarea", "D <b>2</b>"); await page.keyboard.press("Enter");
  await page.evaluate(() => { goalHold.clear(); term.tree({op: "goal", path: "/w/fx", error: "no answer"}) });  // a dead host's no, after the hold lapsed
  assert.match(await page.$eval("#dlg", d => d.textContent), /no answerYou wrote: “D <b>2<\/b>”/, "what you typed isn't gone");
  await page.click("#dlg button:text-is('Try again')");
  assert.deepEqual((await posts(page, "tree")).pop(), {cmd: "tree", op: "goal", path: "/w/fx", text: "D <b>2</b>"});
  assert.match(await page.$eval("#card .goal", g => g.textContent), /D <b>2/, "shown again while it saves");
  await page.evaluate(() => term.tree({op: "goal", path: "/w/fx", error: "no answer"})); await page.click("#dlg button:text-is('Discard')");
  assert.match(await page.$eval("#card .goal", g => g.textContent), /C/);
  // R3: focus matches buttons by identity, never shifting to an unrelated neighbour when siblings appear/disappear
  await poll({goal: "C", mr: {ref: "!60", state: "opened"}, moves: []});  // no web_url: footer has Copy, Close, Delete
  await page.focus("#card .ft button.del");
  await poll({goal: "C", mr: {ref: "!60", web_url: "https://gl/mr/60", state: "opened"}, moves: []});  // adds Open !60 at front
  assert.equal(await page.evaluate(() => document.activeElement.textContent.trim()), "Delete…", "adding Open MR keeps focus on Delete");
  await poll({goal: "C", moves: [{kind: "threads", n: 2, prompt: "t", own: false, repo: "greenlight"}, {kind: "ci", prompt: "c", own: false, repo: "greenlight"}, {kind: "verify", prompt: "v", own: false, repo: "greenlight"}]});
  await page.focus("#card .also button:text-is('Fix CI')");
  await poll({goal: "C", moves: [{kind: "threads", n: 2, prompt: "t", own: false, repo: "greenlight"}, {kind: "verify", prompt: "v", own: false, repo: "greenlight"}]});
  assert.equal(await page.evaluate(() => document.activeElement.id), "card", "removing the focused Also move hands focus to the card, not to Verify");
  // R2-1: a failed avatar in .by is remembered so quiet polls leave .by untouched
  const badMr = {ref: "!60", state: "opened", by: {name: "bot", avatar: "https://127.0.0.1:1/dead.png"}};
  await poll({goal: "C", moves: [], mr: badMr});
  await page.evaluate(() => { const img = document.querySelector("#card .by img"); if (img) img.dispatchEvent(new Event("error")) });
  assert.equal(await page.$("#card .by img"), null, "dead avatar removed on error");
  await page.evaluate(() => { window.__by = document.querySelector("#card .by") });
  await poll({goal: "C", moves: [], mr: badMr});
  assert.equal(await page.evaluate(() => window.__by === document.querySelector("#card .by") && !document.querySelector("#card .by img")), true, "quiet poll keeps .by node without re-inserting dead avatar");
  // F5: card growing taller on a poll re-clamps inside the viewport
  await page.evaluate(() => { const c = document.getElementById("card"); c.style.top = (innerHeight - c.offsetHeight - 6) + "px" });
  await poll({goal: "C", advice: "Check CI and threads before merging.", steps: ["mr_open", "ci_green", "merge"], step_index: 1, step: "ci_green",
    mr: {ref: "!60", state: "opened", pipeline: "failed", conflicts: true, threads: 3},
    moves: [{kind: "threads", n: 3, prompt: "p", own: false, repo: "greenlight"}, {kind: "ci", prompt: "c", own: false, repo: "greenlight"}]});
  assert.ok(await page.$eval("#card", c => c.getBoundingClientRect().bottom <= innerHeight - 5), "taller card re-clamps on screen");
  // Rebase integration (#365 + #363): cardSync keeps cardBack for Esc-to-row and rebinds menuBack across .ft/.rv swaps
  await page.keyboard.press("Escape");
  const row = page.locator('#tree .ws[data-k="w/w/fx"]');
  await row.focus(); await page.keyboard.press("Shift+F10");
  await page.waitForSelector("#card:not([hidden])");
  await poll({goal: "C", agent: "working", mr: {ref: "!60", state: "opened"}, moves: []});  // no web_url, redraws card
  await page.click("#card .ft button:has-text('Copy')");
  assert.equal(await page.$eval("#menu", m => m.hidden), false);
  await poll({goal: "C", agent: "done", mr: {ref: "!60", web_url: "https://gl/mr/60", state: "opened"}, moves: []});  // swaps .ft (adds Open !60 before Copy)
  await page.keyboard.press("Escape");
  assert.equal(await page.$eval("#menu", m => m.hidden), true);
  assert.equal(await page.evaluate(() => document.activeElement?.dataset?.k), "copy", "Esc from Copy menu after .ft swap returns to the replacement Copy button");
  await page.keyboard.press("Escape");
  assert.equal(await page.$eval("#card", c => c.hidden), true);
  assert.equal(await page.evaluate(() => document.activeElement?.dataset?.k), "w/w/fx", "Esc from polled card still returns focus to the sidebar row");
  // Dialog over the card's move menu while a poll swaps .rv: closing the dialog returns to the replacement ▾ button
  await row.focus(); await page.keyboard.press("Shift+F10");
  await page.waitForSelector("#card:not([hidden])");
  await poll({goal: "C", agent: "done", moves: [{kind: "verify", prompt: "v1", agent: "claude", own: false, repo: "greenlight"}]});
  await page.click("#card .rv .mn"); assert.equal(await page.$eval("#menu", m => m.hidden), false);
  await page.evaluate(() => { window.__d = ask({title: "Notice", text: "hi", cancel: false}) });
  await page.waitForSelector("#dlg:not([hidden])");
  await poll({goal: "C", agent: "working", moves: [{kind: "verify", prompt: "v1", agent: "claude", own: false, repo: "greenlight"}]});
  assert.equal(await page.$eval("#menu", m => m.hidden), true, "poll swapping .rv closes its move menu under the dialog");
  await page.keyboard.press("Escape");
  await page.waitForSelector("#dlg[hidden]", {state: "attached"});
  assert.equal(await page.evaluate(() => document.activeElement === document.querySelector("#card .rv .mn")), true, "closing dialog over redrawn move menu returns to the replacement ▾");
  // Dialog over the card's move menu while a poll removes .rv completely: closing the dialog returns to #card, not the terminal
  await page.click("#card .rv .mn"); assert.equal(await page.$eval("#menu", m => m.hidden), false);
  await page.evaluate(() => { window.__d = ask({title: "Notice 2", text: "hi", cancel: false}) });
  await page.waitForSelector("#dlg:not([hidden])");
  await poll({goal: "C", agent: "working", moves: []});
  assert.equal(await page.$eval("#menu", m => m.hidden), true, "poll removing .rv closes its move menu under the dialog");
  await page.keyboard.press("Escape");
  await page.waitForSelector("#dlg[hidden]", {state: "attached"});
  assert.equal(await page.evaluate(() => document.activeElement.id), "card", "closing dialog after .rv removal returns focus to #card");
});
test("workspace card: Merge asks once more, then merges; the forge's refusal shows verbatim", async page => {
  const t = ok => ({trees: [{ade: "cmux", project: "octo/greenlight", name: "mg", path: "/w/mg", branch: "mg", main: false, agent: "done", state: "needs", puck: "mg",
    mr: {ref: "!61", state: "opened"}, moves: [{kind: "merge", how: "Squash", target: "main"}, {kind: "review", prompt: "rv", own: false, repo: "greenlight"}]}]});
  await page.evaluate(t => term.workspaces(t), t());
  await page.locator(".ws", {hasText: "mg"}).first().click({button: "right"});
  await page.waitForSelector("#card:not([hidden])");
  assert.match(await page.$eval("#card .mg .go", b => b.textContent), /Merge !61Squash into main/);
  await page.click("#card .mg .go");
  assert.match(await page.$eval("#card .mg .go", b => b.textContent), /Confirm merge !61/);
  assert.equal((await posts(page, "tree")).filter(p => p.op === "merge").length, 0, "one click doesn't merge");
  await page.click("#card .mg .lnk");
  assert.match(await page.$eval("#card .mg .go", b => b.textContent), /^Merge !61/, "Cancel puts it back");
  await page.locator("#card .mg .go").dblclick();
  await page.click("#card .mg .lnk"); await page.focus("#card .mg .go");
  for (let i = 0; i < 3; i++) await page.keyboard.down("Enter");
  await page.keyboard.up("Enter");
  assert.equal((await posts(page, "tree")).filter(p => p.op === "merge").length, 0, "a double-click or a held Enter only arms it");
  await page.click("#card .mg .lnk");
  await page.click("#card .mg .go"); await page.click("#card .mg .go");
  assert.deepEqual((await posts(page, "tree")).pop(), {cmd: "tree", op: "merge", path: "/w/mg", text: JSON.stringify({ref: "!61", target: "main", how: "Squash"})});
  assert.match(await page.$eval("#card .mg", b => b.textContent), /Merging !61/);
  await page.evaluate(() => term.tree({op: "merge", path: "/w/mg", error: "405: Branch cannot be merged"}));
  assert.equal(await page.$eval("#card .mg code", b => b.textContent), "405: Branch cannot be merged");
  await page.locator(".ws", {hasText: "mg"}).first().click({button: "right"}); await page.click("#card .mg .go"); await page.click("#card .mg .go");
  await page.evaluate(() => term.tree({op: "merge", path: "/w/mg", ok: true, ref: "!61", target: "main", how: "Squash"}));
  assert.match(await page.$eval("#card .mg.ok", b => b.textContent), /Merged !61 into main/);
});
test("workspace card: Mark ready takes a kept draft out of draft in one click", async page => {
  await page.evaluate(() => term.workspaces({trees: [{ade: "cmux", project: "octo/greenlight", name: "dr", path: "/w/dr", branch: "dr", main: false, agent: "done", state: "raised", puck: "dr",
    mr: {ref: "!62", state: "opened"}, moves: [{kind: "ready"}]}]}));
  await page.locator(".ws", {hasText: "dr"}).first().click({button: "right"}); await page.waitForSelector("#card:not([hidden])");
  assert.match(await page.$eval("#card .mg .go", b => b.textContent), /Mark !62 ready for review/);
  assert.equal(await page.$("#card .nx"), null, "the button replaces the next step");
  await page.click("#card .mg .go");
  assert.deepEqual((await posts(page, "tree")).pop(), {cmd: "tree", op: "ready", path: "/w/dr"});
  await page.evaluate(() => term.tree({op: "ready", path: "/w/dr", ok: true, ref: "!62"}));
  assert.match(await page.$eval("#card .mg.ok", b => b.textContent), /!62 is ready for review/);
});
test("workspace card: Deploy runs a merged MR's step after the merge, then signs it off", async page => {
  await page.evaluate(() => term.workspaces({trees: [{ade: "cmux", project: "octo/greenlight", name: "dp", path: "/w/dp", branch: "dp", main: false, agent: "done", state: "raised", puck: "dp",
    mr: {ref: "#7", state: "merged"}, moves: [{kind: "signoff", step: "deploy", run: "git pull"}]}]}));
  await page.locator(".ws", {hasText: "dp"}).first().click({button: "right"}); await page.waitForSelector("#card:not([hidden])");
  assert.match(await page.$eval("#card .mg .go", b => b.textContent), /Deploy #7.*Runs git pull, then signs it off/);
  await page.click("#card .mg .go");
  assert.deepEqual((await posts(page, "tree")).pop(), {cmd: "tree", op: "signoff", path: "/w/dp"});
  await page.evaluate(() => term.tree({op: "signoff", path: "/w/dp", step: "deploy", error: "`git pull` exited 1: no"}));
  assert.match(await page.$eval("#card .mg.no", b => b.textContent), /Deploy didn't finish.*exited 1: no/);
});
test("workspace card: the main checkout can't be deleted; a busy agent disables the agent actions", async page => {
  await page.locator(".ws", {hasText: "widgets"}).first().click({button: "right"});
  assert.equal(await page.$("#card .nx"), null, "not waiting on you: no next-step button");
  assert.equal((await posts(page, "suggest")).length, 0);
  await page.keyboard.press("Escape");
  await page.locator(".ws", {hasText: "widgets"}).first().click({button: "right"});
  assert.equal(await page.$("#card button.del"), null);
  await page.keyboard.press("Escape"); assert.equal(await page.$eval("#card", d => d.hidden), true);
  await page.locator(".ws", {hasText: "fix-login"}).first().click({button: "right"});
  assert.equal(await page.$eval("#card button:text-is('Claude')", b => b.disabled), true);
});

test("workspace card: hovering a row opens it without taking focus; leaving closes it, a click in it keeps it", async page => {
  const row = page.locator(".ws", {hasText: "fix-login"}).first();
  await row.hover(); await page.waitForSelector("#card:not([hidden])");
  assert.equal(await page.evaluate(() => !!document.activeElement.closest("#card")), false);
  await page.hover("#card .st"); await page.waitForTimeout(400);
  assert.equal(await page.$eval("#card", d => d.hidden), false, "moving into the card keeps it");
  assert.equal(await row.getAttribute("title"), null, "no tooltip over the card");
  await page.locator(".ws", {hasText: "widgets"}).first().hover(); await page.waitForTimeout(60);
  assert.equal(await page.$eval("#card", d => d.getAttribute("aria-label")), "widgets", "with a card up, another row switches at once");
  await page.hover("#stage"); await page.waitForSelector("#card[hidden]", {state: "attached"});
  await row.hover(); await page.waitForSelector("#card:not([hidden])");
  await page.click("#card .st"); await page.hover("#stage"); await page.waitForTimeout(400);
  assert.equal(await page.$eval("#card", d => d.hidden), false, "a click in it keeps it");
});

test("auto-run: the main window runs a marked move once per head, in an unfocused bolt tab that closes when the job is gone", async page => {
  const w = (moves, agent = "none", sha = "s1") => ({trees: [{ade: "cmux", project: "octo/greenlight", name: "ar", path: "/w/ar", branch: "ar", main: false, agent,
    mr: {ref: "!7", state: "opened", sha}, moves}]});
  const ci = {kind: "ci", prompt: "fix", auto: "unattended: fix", sha: "s1", jobs: []};
  const was = await page.evaluate(() => cur.key);
  await page.evaluate(t => term.workspaces(t), w([ci], "working"));
  assert.equal(await page.evaluate(() => tabs.filter(t => t.auto).length), 0, "not beside a working agent");
  await page.evaluate(t => term.workspaces(t), w([ci]));
  assert.deepEqual(await page.evaluate(() => tabs.filter(t => t.auto).map(t => [t.name, t.auto.kind, t.ws])), [["Fix CI · !7", "ci", "/w/ar"]]);
  assert.equal(await page.evaluate(() => cur.key), was, "focus stays where it was");
  assert.equal((await posts(page, "in")).pop().d, "claude -- $'unattended: fix'\r");
  assert.equal(await page.$$eval('#side svg[data-icon="bolt"]', x => x.length), 1, "the bolt");
  await page.evaluate(t => term.workspaces(t), w([ci]));
  assert.equal(await page.evaluate(() => tabs.filter(t => t.auto).length), 1, "once per head");
  await page.evaluate(() => { paneOf(tabs.find(t => t.auto))[0].out = Date.now() });
  await page.evaluate(t => term.workspaces(t), w([ci]));  // working
  await page.evaluate(() => { paneOf(tabs.find(t => t.auto))[0].out = 0 });
  const pushed = (t, h) => (t.trees[0].pushed = h, t);
  await page.evaluate(t => term.workspaces(t), pushed(w([ci]), "s2"));  // idle and pushed, greenlight hasn't scanned it yet: wait
  assert.equal((await posts(page, "notify")).length, 0);
  await page.evaluate(t => term.workspaces(t), pushed(w([ci]), "s1"));  // idle, greenlight has seen it all, still failing: needs you
  assert.match((await posts(page, "notify")).pop().title, /^Fix CI · !7 needs you$/);
  // the Mac app shows no banner for it, so its tab has to say so: a bell in the sidebar, and its reason
  assert.deepEqual(await page.evaluate(() => paneOf(tabs.find(t => t.auto)).map(p => [p.bell, p.why])), [[true, "Stopped"]], "a stopped run is marked");
  assert.ok(await page.$$eval('#side svg[data-icon="bell"], #side svg[data-icon="bell-fill"]', x => x.length), "and the sidebar draws the bell");
  // a restart keeps the mark until you look at the tab, and only until then: told is saved, so nothing would mark it again
  const again = async saved => { const p = await boot(page.context().browser(), saved, "", pushed(w([ci]), "s1"));
    return [p, await p.evaluate(() => paneOf(tabs.find(t => t.auto)).map(x => [x.bell, x.why]))] };
  const [back, marked] = await again(await page.evaluate(() => snapObj()));
  assert.deepEqual(marked, [[true, "Stopped"]], "still marked after a restart");
  assert.deepEqual(await back.evaluate(() => { const s = snapObj(); s.cur = tabs.findIndex(t => t.auto);
    document.hasFocus = () => false; term.closeAll(); term.restore(s);
    return [!!cur.auto, cur.focus.bell, cur.focus.why] }), [true, true, "Stopped"], "its tab was the open one, restored behind Center: still marked");
  await back.evaluate(() => show(tabs.find(t => t.auto)));
  const [seen, clear] = await again(await back.evaluate(() => snapObj()));
  assert.equal(clear[0][0], false, "looked at: a restart doesn't bring the mark back");
  assert.deepEqual([...back._errs, ...seen._errs], []); await back.close(); await seen.close();
  const run = w([], "none", "s2"); run.trees[0].mr.pipeline = "running";
  await page.evaluate(t => term.workspaces(t), run);  // CI running on the fix: not done yet
  assert.equal(await page.evaluate(() => tabs.filter(t => t.auto).length), 1);
  await page.evaluate(t => term.workspaces(t), w([], "none", "s2"));  // CI no longer failing: done, the tab goes
  assert.equal(await page.evaluate(() => tabs.filter(t => t.auto).length), 0);
  const silent = async why => {
    assert.deepEqual((await posts(page, "notify")).map(n => [n.kind, n.title]), [["auto-run-stuck", "Fix CI · !7 needs you"]], `${why}: only the stuck run was told`);
    assert.deepEqual(await page.evaluate(() => ["toast", "dlg"].filter(i => !$(i).hidden)), [], `${why}: no toast, no dialog`);
  };
  // a finished auto-run used to notify "Done: Fix CI · !7"; now its bolt tab goes, and its workspace stays listed with its MR
  await silent("done");
  assert.equal(await page.locator('#side svg[data-icon="bolt"]').count(), 0, "done: the bolt goes");
  const row = page.locator("#tree .ws", {hasText: /^\s*ar/}).first(), card = async () => {
    await row.click({button: "right"}); const text = await page.textContent("#card .tags"); await page.keyboard.press("Escape"); return text };
  assert.equal(await card(), "!7", "done: the card still has the MR, not merged yet");
  await page.evaluate(t => term.workspaces(t), w([{kind: "merge", auto: true, sha: "s2"}], "none", "s2"));
  assert.deepEqual((await posts(page, "tree")).pop(), {cmd: "tree", op: "auto-merge", path: "/w/ar"});
  await page.evaluate(() => term.tree({op: "auto-merge", path: "/w/ar", ok: true, ref: "!7", target: "main", how: "Squash"}));
  // an auto-run's merge used to notify "Merged !7 into main"; now the workspace's card marks !7 merged once greenlight has scanned it
  await silent("merged");
  const merged = w([], "none", "s2"); merged.trees[0].mr.state = "merged";
  await page.evaluate(t => term.workspaces(t), merged);
  assert.equal(await card(), "!7 merged", "merged: the card says so");
  await silent("merged and scanned");
  // a merge that wasn't auto-run's still says it: in a toast when its card has closed
  await page.evaluate(() => term.tree({op: "merge", path: "/w/ar", ok: true, ref: "!7", target: "main", how: "Squash"}));
  assert.equal(await page.$eval("#toast", t => t.hidden ? "" : t.querySelector("b").textContent), "Merged !7 into main", "a toast, not a dialog");
  assert.ok(await page.$eval("#dlg", d => d.hidden));
  await page.evaluate(() => { $("toast").hidden = true });
  await page.evaluate(t => term.workspaces(t), w([], "none", "s2"));
  await page.evaluate(() => term.tree({op: "auto-merge", path: "/w/ar", error: "conflicts with main"}));
  const no = (await posts(page, "notify")).pop(); assert.deepEqual([no.kind, no.title, no.body], ["auto-merge", "Didn't merge ar", "conflicts with main"], "a merge that fails is told");
  assert.deepEqual(await page.evaluate(() => [$("dlg").hidden, $("toast").hidden]), [true, true], "a notification, not a dialog or a toast");
  // the Mac app only logs that post, so the page has to show it: a bell on the workspace's row, and why on its card
  const rowBell = pg => pg.locator('#tree .ws[data-k="w/w/ar"] .l1 svg[data-icon="bell"]').count();
  const why = async pg => { await pg.locator('#tree .ws[data-k="w/w/ar"]').click({button: "right"});
    const t = await pg.$$eval("#card .cskip", x => x.map(e => e.textContent)); await pg.keyboard.press("Escape"); return t };
  assert.equal(await rowBell(page), 1, "its row has a bell");
  assert.deepEqual(await why(page), ["Didn't mergeconflicts with main"], "its card says why");
  const kept = await lastSave(page), later = await boot(page.context().browser(), kept, "", w([], "none", "s2"));
  assert.deepEqual([await rowBell(later), await why(later)], [1, ["Didn't mergeconflicts with main"]], "a restart keeps it: that head isn't tried again");
  assert.deepEqual(later._errs, []); await later.close();
  const bad = await boot(page.context().browser(), {...kept, mergeNo: {"/w/ar|merge|s2": {toString: null}}}, "", w([], "none", "s2"));
  assert.deepEqual([await rowBell(bad), await why(bad), bad._errs], [0, [], []], "a damaged entry is ignored"); await bad.close();
  await page.evaluate(t => term.workspaces(t), merged);
  assert.deepEqual([await rowBell(page), await why(page)], [0, []], "merged after all: gone");
  await page.evaluate(t => term.workspaces(t), w([], "none", "s3"));
  assert.deepEqual([await rowBell(page), await why(page)], [0, []], "a new head: gone");
  await page.evaluate(() => term.tree({op: "auto-merge", path: "/w/ar", error: "too late"}));
  assert.deepEqual([await rowBell(page), await why(page)], [0, []], "an answer for the old head doesn't mark the new one");
  assert.deepEqual((await lastSave(page)).autoDone, ["/w/ar|ci|s1", "/w/ar|merge|s2"]);
  // one auto-merge at a time: a newer head waits for the first answer, which is then that first head's
  const tries = async () => (await posts(page, "tree")).filter(m => m.op === "auto-merge").length, mv = s => w([{kind: "merge", auto: true, sha: s}], "none", s), n0 = await tries();
  await page.evaluate(t => term.workspaces(t), mv("s4")); assert.equal(await tries(), n0 + 1);
  await page.evaluate(t => term.workspaces(t), mv("s5")); assert.equal(await tries(), n0 + 1, "s5 waits while s4's is out");
  await page.evaluate(() => term.tree({op: "auto-merge", path: "/w/ar", error: "s4 is behind"}));
  assert.deepEqual([await rowBell(page), await why(page)], [0, []], "s4's failure isn't s5's");
  await page.evaluate(t => term.workspaces(t), mv("s5")); assert.equal(await tries(), n0 + 2, "then s5 goes");
  await page.evaluate(() => term.tree({op: "auto-merge", path: "/w/ar", error: "s5 is behind"}));
  assert.deepEqual(await why(page), ["Didn't merges5 is behind"]);
  await page.evaluate(t => term.workspaces(t), mv("s4"));
  assert.deepEqual([await tries(), await why(page)], [n0 + 2, ["Didn't merges4 is behind"]], "s4 again: not tried twice, and its own reason");
  // one you started, after auto-run tried the same workspace: you're waiting on it, so it answers in a dialog
  await page.evaluate(() => term.tree({op: "merge", path: "/w/ar", error: "conflicts with main"}));
  await page.waitForFunction(() => !$("dlg").hidden && $("dlg").textContent.includes("conflicts with main"));
  await page.keyboard.press("Escape"); await page.waitForSelector("#dlg[hidden]", {state: "attached"});
}, "?main=1");

test("auto-run: never in a dev copy, its main window included", async page => {
  await page.evaluate(() => term.workspaces({trees: [{ade: "cmux", project: "octo/greenlight", name: "ar", path: "/w/ar", branch: "ar", main: false, agent: "none",
    mr: {ref: "!7", state: "opened", sha: "s1"}, moves: [{kind: "ci", prompt: "fix", auto: "x", sha: "s1"}, {kind: "merge", auto: true, sha: "s1"}]}]}));
  assert.equal(await page.evaluate(() => tabs.filter(t => t.auto).length), 0, "no tab of its own");
  assert.equal((await posts(page, "tree")).filter(m => m.op === "merge").length, 0, "no merge");
  assert.deepEqual((await lastSave(page))?.autoDone || [], [], "nothing marked tried");
}, "?main=1&dev=faster-qa");

test("auto-run: only the main window runs it", async page => {
  await page.evaluate(() => term.workspaces({trees: [{ade: "cmux", project: "octo/greenlight", name: "ar", path: "/w/ar", branch: "ar", main: false, agent: "none",
    mr: {ref: "!7", state: "opened"}, moves: [{kind: "ci", prompt: "fix", auto: "x", sha: "s1"}]}]}));
  assert.equal(await page.evaluate(() => tabs.filter(t => t.auto).length), 0);
});

test("the wheel goes to tmux's history when the app asks for the mouse; typing after a wheel up leaves it; ⇧ scrolls the page's own", async page => {
  await page.evaluate(() => newTab()); await page.waitForTimeout(300);
  const id = await page.evaluate(() => [...panes.keys()].pop());
  const feed = s => page.evaluate(([i, b]) => term.feed(i, b), [id, Buffer.from(s).toString("base64")]);
  const ins = async () => (await posts(page, "in")).filter(m => m.id === id).map(m => m.d);
  const wheel = (dy, shift = false) => page.evaluate(([dy, shift]) => { const h = panes.get([...panes.keys()].pop()).box.querySelector(".t"), r = h.getBoundingClientRect();
    h.querySelector("canvas").dispatchEvent(new WheelEvent("wheel", {deltaY: dy, deltaMode: 1, shiftKey: shift, clientX: r.left + 5, clientY: r.top + 5, bubbles: true, cancelable: true})) }, [dy, shift]);
  await feed(Array.from({length: 60}, (_, i) => `line ${i}\r\n`).join(""));
  await wheel(-3); assert.deepEqual(await ins(), [], "no mouse asked for: ghostty-web scrolls its own, nothing to the pty");
  await feed("\x1b]6973;greenlight-tmux\x07\x1b[?1000h\x1b[?1002h\x1b[?1006h");  // paneCmd's mark, then tmux's mouse on
  await wheel(-3); assert.deepEqual(await ins(), ["\x1b[<64;1;1M".repeat(3)], "three lines up: three SGR wheel-up reports");
  await wheel(2); assert.equal((await ins()).pop(), "\x1b[<65;1;1M".repeat(2));
  await wheel(-5, true); assert.equal((await ins()).length, 2, "⇧-wheel: the page's own scrollback");
  await page.evaluate(() => panes.get([...panes.keys()].pop()).t.input("x", true));
  assert.equal((await ins()).pop(), "\x1b[<93;1;1Mx", "the next key leaves copy-mode first");
  await page.evaluate(() => panes.get([...panes.keys()].pop()).t.input("y", true)); assert.equal((await ins()).pop(), "y", "once");
  await page.evaluate(() => clearPane(panes.get([...panes.keys()].pop())));
  assert.ok((await ins()).includes("\x1b[<93;1;1M\x1b[<92;1;1M"), "⌘K clears tmux's history too");
});

test("the wheel without Greenlight's tmux: an app's mouse modes get no ⌃⌥⇧ events; ⌃ scrolls as the plain wheel; ⇧ sideways scrolls the page", async page => {
  await page.evaluate(() => newTab()); await page.waitForTimeout(300);
  const id = await page.evaluate(() => [...panes.keys()].pop());
  const feed = s => page.evaluate(([i, b]) => term.feed(i, b), [id, Buffer.from(s).toString("base64")]);
  const ins = async () => (await posts(page, "in")).filter(m => m.id === id).map(m => m.d);
  const wheel = o => page.evaluate(o => { const h = panes.get([...panes.keys()].pop()).box.querySelector(".t"), r = h.getBoundingClientRect();
    h.querySelector("canvas").dispatchEvent(new WheelEvent("wheel", {deltaMode: 1, clientX: r.left + 5, clientY: r.top + 5, bubbles: true, cancelable: true, ...o})) }, o);
  await feed(Array.from({length: 80}, (_, i) => `line ${i}\r\n`).join("") + "\x1b[?1000h\x1b[?1006h");  // vim's mouse=a in a plain shell
  await page.evaluate(() => panes.get([...panes.keys()].pop()).t.scrollToBottom());
  await wheel({deltaY: 0, deltaX: -4, shiftKey: true});
  assert.equal(await page.evaluate(() => panes.get([...panes.keys()].pop()).t.getViewportY()), 4, "⇧ and a mouse's wheel (sideways on macOS): the page's scrollback");
  await wheel({deltaY: -3});
  await page.evaluate(() => panes.get([...panes.keys()].pop()).t.input("j", true));
  await page.evaluate(() => clearPane(panes.get([...panes.keys()].pop())));
  assert.deepEqual(await ins(), ["j", "\x0c"], "no wheel reports, no exit before the key, no ⌘K pair");
  await feed("\x1b]6973;greenlight-tmux\x07");
  assert.ok(!(await page.evaluate(() => { const b = panes.get([...panes.keys()].pop()).t.buffer.active; return Array.from({length: b.length}, (_, y) => b.getLine(y)?.translateToString(true)).join("\n") })).includes("greenlight-tmux"), "the mark draws nothing");
  await wheel({deltaY: -2, ctrlKey: true});
  assert.equal((await ins()).pop(), "\x1b[<64;1;1M".repeat(2), "⌃-wheel: plain reports, as tmux binds no modified wheel");
  await page.evaluate(i => term.exited(i, 255), id);  // the connection drops, after a wheel up
  await page.evaluate(() => panes.get([...panes.keys()].pop()).t.input("r", true));  // the key that reconnects
  await page.evaluate(() => panes.get([...panes.keys()].pop()).t.input("k", true));
  assert.equal((await ins()).pop(), "k", "after a reconnect, no exit before the key: the host may have no tmux now");
  await wheel({deltaY: -2});
  assert.equal((await ins()).pop(), "k", "and no wheel reports until the new connection prints the mark");
});

// #344: a mouse selection sticks to its text while output streams in and the pane scrolls
const selPane = async page => {
  await page.evaluate(() => newTab()); await page.waitForTimeout(300);
  const id = await page.evaluate(() => [...panes.keys()].pop());
  const feed = s => page.evaluate(([i, b]) => term.feed(i, b), [id, Buffer.from(s).toString("base64")]);
  const ins = async () => (await posts(page, "in")).filter(m => m.id === id).map(m => m.d);
  const g = await page.evaluate(i => { const t = panes.get(i).t, r = t.renderer.getCanvas().getBoundingClientRect(), m = t.renderer.getMetrics();
    return {x: r.x, y: r.y, w: m.width, h: m.height, rows: t.rows} }, id);
  const at = (col, row, dy = 0) => [g.x + (col - 0.5) * g.w, g.y + (row - 0.5) * g.h + dy];  // the middle of a 1-based cell
  const t = f => page.evaluate(([i, f]) => new Function("t", "p", "return " + f)(panes.get(i).t, panes.get(i)), [id, f]);
  return {id, feed, ins, g, at, t};
};

test("clipboard: clicks never copy a cell, drags and double-clicks still copy", async page => {
  const {feed, at, t} = await selPane(page);
  await t("(window.writes = [], t.selectionManager.copyToClipboard = s => writes.push(s), true)");
  await feed("\x1b[5;1Hhello Cypher X");
  for (const mode of ["plain", "tmux"]) {
    if (mode === "tmux") await feed("\x1b]6973;greenlight-tmux\x07\x1b[?1000h\x1b[?1006h");
    for (const col of [2, 7, 8]) await page.mouse.click(...at(col, 5));
    assert.deepEqual(await t("writes.splice(0)"), [], mode);
    assert.equal(await t("t.getSelection()"), "", "a focus click leaves no text for ⌘E");
    await page.mouse.dblclick(...at(7, 5));
    await page.mouse.dblclick(...at(14, 5));
    assert.deepEqual(await t("writes.splice(0)"), ["Cypher", "X"]);
    await page.keyboard.down("Shift");
    await page.mouse.move(...at(5, 5)); await page.mouse.down(); await page.mouse.move(...at(1, 5)); await page.mouse.up();
    await page.mouse.move(...at(18, 5)); await page.mouse.down(); await page.mouse.move(...at(22, 5)); await page.mouse.up();
    await page.keyboard.up("Shift");
    assert.deepEqual(await t("writes.splice(0)"), ["hello"]);
    await page.keyboard.press("Meta+c");
    assert.deepEqual(await posts(page, "copy"), [], "⌘C over empty cells preserves the clipboard");
  }
});

test("a drag in Greenlight's tmux is tmux's: press, drag and release reports; the wheel and the edges go with it; its OSC 52 copy, once", async page => {
  const {feed, ins, g, at, t} = await selPane(page);
  await feed(Array.from({length: 60}, (_, i) => `line ${i}\r\n`).join("") + "\x1b]6973;greenlight-tmux\x07\x1b[?1000h\x1b[?1002h\x1b[?1006h");
  const sent = async n => (await ins()).slice(n);
  await feed("\x1b]52;;" + Buffer.from("not asked").toString("base64") + "\x07");
  assert.equal((await posts(page, "copy")).length, 0, "an OSC 52 nobody's release asked for (an app's, through allow-passthrough) copies nothing");
  await page.mouse.move(...at(3, 5)); await page.mouse.down();
  await page.mouse.move(...at(3, 5, 3));
  assert.deepEqual(await ins(), [], "still in the press's cell: a click, nothing to tmux");
  await page.mouse.move(...at(6, 7));
  assert.deepEqual(await ins(), ["\x1b[<0;3;5M", "\x1b[<32;6;7M"], "past it: the press where it began, then the drag");
  assert.equal(await t("t.hasSelection() || t.selectionManager.isSelecting"), false, "ghostty-web's own selection is gone");
  await page.mouse.wheel(0, -3 * g.h);
  assert.equal((await ins()).pop(), "\x1b[<64;6;7M".repeat(3), "the wheel mid-drag scrolls tmux's copy-mode, which moves the selection's end");
  let n = (await ins()).length;
  await page.mouse.move(at(6, 1)[0], g.y - 20, {steps: 3});  // past the top: tmux scrolls on its own while it's held there
  assert.deepEqual((await sent(n)).slice(-1), ["\x1b[<32;6;1M"], "out of the pane: the edge row");
  n = (await ins()).length;
  await page.mouse.up();
  assert.deepEqual(await sent(n), ["\x1b[<0;6;1m"], "the release: tmux copies and holds the selection");
  await feed("\x1b]52;;\x07");
  assert.equal((await posts(page, "copy")).length, 0, "an empty copy leaves the clipboard alone");
  const drag = async () => { await page.mouse.move(...at(3, 5)); await page.mouse.down(); await page.mouse.move(...at(6, 7), {steps: 2}); await page.mouse.up() };
  await drag(); await feed("\x1b]52;;" + Buffer.from("\n").toString("base64") + "\x07");
  assert.equal((await posts(page, "copy")).length, 0, "nor vi's copy of blank cells, a lone newline");
  await drag();  // each took its release's turn
  const big = "héllo ✓ " + "x".repeat(30000), b64 = Buffer.from(big + "\n").toString("base64");
  await feed("\x1b[H\x1b]52;;" + b64.slice(0, 20000)); await feed(b64.slice(20000) + "\x07more");
  assert.deepEqual((await posts(page, "copy")).map(m => m.text), [big], "tmux's copy, split across reads and past sniff's 16 KB carry, in UTF-8, without a newline at its end");
  await feed("\x1b]52;;" + Buffer.from("again").toString("base64") + "\x1b\\");
  assert.equal((await posts(page, "copy")).length, 1, "one copy per release");
  await page.evaluate(() => cur.focus.t.input("q", true));
  assert.equal((await ins()).pop(), "\x1b[<93;1;1Mq", "a key after a drag lets its kept selection go: tmux leaves copy-mode first");
  // a press in the top row nudged sideways sends nothing (tmux would scroll a drag begun there); a move to the row under it does
  n = (await ins()).length;
  await page.mouse.move(...at(3, 1)); await page.mouse.down(); await page.mouse.move(...at(5, 1), {steps: 3}); await page.waitForTimeout(300);
  assert.deepEqual(await sent(n), [], "sideways in the top row: ghostty-web's");
  assert.equal(await t("t.getViewportY()"), 0, "and its own edge scroll stays put");
  await page.mouse.move(...at(5, 2));
  assert.deepEqual(await sent(n), ["\x1b[<0;3;1M", "\x1b[<32;5;2M"]);
  await page.mouse.up();
  n = (await ins()).length;
  await page.mouse.move(...at(4, 8)); await page.mouse.down(); await page.mouse.wheel(0, -2 * g.h);
  assert.deepEqual(await sent(n), ["\x1b[<0;4;8M", "\x1b[<32;4;8M", "\x1b[<64;4;8M".repeat(2)], "the wheel before the pointer moves: tmux's, from the press");
  await page.mouse.up();
  n = (await ins()).length;
  const B = g.rows;
  await page.mouse.move(...at(4, B)); await page.mouse.down(); await page.mouse.wheel(0, -2 * g.h); await page.mouse.move(...at(6, B)); await page.mouse.move(...at(6, B - 3));
  assert.deepEqual(await sent(n), [`\x1b[<0;4;${B}M`, `\x1b[<32;4;${B - 1}M`, `\x1b[<64;4;${B}M`.repeat(2), `\x1b[<32;6;${B - 1}M`, `\x1b[<32;6;${B - 3}M`],
    "a press in the bottom row, then the wheel: the drag a row in, where tmux doesn't scroll on its own, till the pointer leaves the row");
  await page.mouse.up();
  n = (await ins()).length;
  await page.keyboard.down("Shift"); await page.mouse.move(...at(2, 9)); await page.mouse.down(); await page.mouse.move(...at(8, 10), {steps: 3}); await page.mouse.up(); await page.keyboard.up("Shift");
  assert.deepEqual(await sent(n), ["\x1b[<93;1;1M"], "⇧-drag stays ghostty-web's: its press only lets the earlier drag's kept selection go");
  assert.equal(await t("t.hasSelection()"), true);
});

test("agent status scans read the viewport once, then pick up writes and resizes", async page => {
  const {id} = await selPane(page);
  const result = await page.evaluate(id => {
    const p = panes.get(id), t = p.t, w = t.wasmTerm, read = w.getViewport.bind(w);
    let reads = 0;
    w.getViewport = () => { reads++; return read() };
    w.write("\x1b[2J\x1b[Hfirst");
    working(p);
    const first = t.buffer.active.getLine(0);
    const scanned = reads;
    w.write("\rsecond");
    const next = t.buffer.active.getLine(0).translateToString(true);
    w.resize(w.cols + 1, w.rows);
    const resized = t.buffer.active.getLine(0).translateToString(true);
    return [scanned, reads, first.translateToString(true), next, resized];
  }, id);
  assert.deepEqual(result, [1, 3, "first", "second", "second"]);
});

test("an agy tab works while its spinner or background tasks show, and only then (#835)", async page => {
  const {id} = await selPane(page);
  const rule = "─".repeat(50), bar = "[Gemini 4 Neon ⚡high] █░░░░░░░░░ 10% | 🖥 devbox | 📁 widgets (main)", box = [rule, ">", rule];
  const st = rows => page.evaluate(([id, rows]) => {
    const p = panes.get(id); p.title = "◈ agy";
    p.t.wasmTerm.write("\x1b[2J\x1b[H" + rows.join("\r\n")); working(p); return p.st;
  }, [id, rows]);
  for (const rows of [
    ["● Edit(a.py)", "⣽ Running command...", ...box, bar], ["  ⠇ Thinking...", ...box, bar], ["⠙ Generating...", rule, "> next, do this", rule, bar],
    ["Working (59s · esc to cancel)", ...box, bar], ["Working (1m 5s · esc to cancel)", ...box, bar], ["Working (1h 2m 5s)", ...box, bar],
    ["Started.", ...box, "● [00:01:23] pytest -q  running", bar], ["Started.", ...box, "  ● Agent(Researcher)  Generating · 15m22s", rule, bar],
    ["Two jobs.", ...box, "● [00:02:10] make lint  done", "● [00:00:45] make test-py", "  running", bar],
    ["⣽ Working..."],  // no box on screen
  ]) assert.equal(await st(rows), "work", rows.join("\n"));
  for (const rows of [
    ["All done.", ...box, bar], ["⠋ Thinking...", "● The spinner row is above, this reply came after it", ...box, bar],
    ["● It says:", "  press (esc to cancel) to stop", ...box, bar], ["Finished.", ...box, "● [00:01:23] check running jobs  exited (0)", bar],
    ["Observed: ● Agent(Researcher) · Generating", "● [00:02:00] make test-py  running", ...box, bar],
    ["⣽ Running command...", "Requesting permission for:", "  make test", "> 1. Yes", "  2. No", "Enter to select · Esc to cancel"],
  ]) assert.equal(await st(rows), "idle", rows.join("\n"));
  const tasks = ["Started.", ...box, "● [00:01:23] serve  running", bar];
  assert.equal(await st(tasks), "work");
  await page.evaluate(id => { panes.get(id).tasksAt -= 2 * 3600e3 }, id);
  assert.equal(await st(tasks), "idle", "a server left running isn't work forever");
  // Codex and the rest: a timer past a minute is still a timer
  assert.deepEqual(await page.evaluate(() => ["• Working (1m 05s • esc to interrupt)", "Working (2h 1m 5s", "Esc to cancel"].map(l => BUSY_OTHER.test(l))), [true, true, false]);
});

test("a full terminal repaint reads the viewport once and skips undecorated spaces", async page => {
  const {id} = await selPane(page);
  const result = await page.evaluate(id => {
    const t = panes.get(id).t, w = t.wasmTerm, r = t.renderer, ctx = r.ctx;
    const read = w.getViewport.bind(w), text = ctx.fillText.bind(ctx), stroke = ctx.stroke.bind(ctx);
    let reads = 0, strokes = 0, glyphs = "";
    w.getViewport = () => { reads++; return read() };
    ctx.fillText = (s, ...args) => { glyphs += s; text(s, ...args) };
    ctx.stroke = () => { strokes++; stroke() };
    const paint = s => {
      term.feed(id, btoa(s));
      r.render(w, true);
    };
    paint("\x1b[?25l\x1b[2J\x1b[HA  B\x1b[4m \x1b[0;9m \x1b[0m\r\nC");
    const first = {reads, glyphs, strokes};
    reads = 0; glyphs = "";
    paint("\x1b[2;1HD");
    return {first, reads, glyphs};
  }, id);
  assert.deepEqual(result.first, {reads: 1, glyphs: "AB  C", strokes: 2});
  assert.equal(result.reads, 1);
  assert.equal(result.glyphs.trim(), "AB  D", "the next paint sees the new cells");
});

test("a stationary cursor only repaints its row when the blink, its visibility, or terminal output changes", async page => {
  const {id} = await selPane(page);
  const paints = await page.evaluate(id => {
    const t = panes.get(id).t, r = t.renderer;
    r.stopCursorBlink();  // control the blink phase inside this task
    const feed = text => term.feed(id, btoa(text));
    const draw = () => r.render(t.wasmTerm);
    feed("\x1b[5;5H");
    draw();
    let rows = 0, cursors = 0;
    const line = r.renderLine.bind(r), cursor = r.renderCursor.bind(r);
    r.renderLine = (...args) => { rows++; line(...args) };
    r.renderCursor = (...args) => { cursors++; cursor(...args) };
    const frame = () => { rows = cursors = 0; draw(); return {rows, cursors} };
    const idle = frame();
    r.cursorVisible = false;
    const blinkOff = frame();
    r.cursorVisible = true;
    const blinkOn = frame();
    feed("\x1b[?25l");
    const hide = frame();
    feed("\x1b[?25h");
    const show = frame();
    feed("x\b");
    const echo = frame();
    return {idle, blinkOff, blinkOn, hide, show, echo};
  }, id);
  assert.deepEqual(paints.idle, {rows: 0, cursors: 0}, "an unchanged frame leaves the canvas alone");
  assert.deepEqual(paints.blinkOff, {rows: 1, cursors: 0}, "the row erases the cursor on the off phase");
  assert.deepEqual(paints.blinkOn, {rows: 1, cursors: 1}, "the row and cursor return on the on phase");
  assert.ok(paints.hide.rows > 0 && paints.hide.cursors === 0, "a terminal hide erases a stationary cursor");
  assert.ok(paints.show.rows > 0 && paints.show.cursors === 1, "a terminal show restores it");
  assert.ok(paints.echo.rows > 0 && paints.echo.cursors === 1, "output on the cursor row redraws both");
});

test("#459: a drag that's tmux's draws no cursor over the text it reported, nor while the selection is kept, late redraws after a key too, till tmux's cancel; a click keeps it", async page => {
  const {feed, ins, at, t} = await selPane(page);
  await feed("\x1b]6973;greenlight-tmux\x07\x1b[?1000h\x1b[?1002h\x1b[?1006h\x1b[7;1H$ x\x1b[5;1Halpha bravo charlie delta\x1b[5;14H");
  // the colours a 1-based cell is drawn in, the blink held on: a block cursor over it is one colour, a character two or more
  const ink = (col, row) => page.evaluate(([col, row]) => { const r = cur.focus.t.renderer; r.stopCursorBlink();
    return new Promise(ok => requestAnimationFrame(() => requestAnimationFrame(() => { const d = r.devicePixelRatio, W = Math.round(r.metrics.width * d), H = Math.round(r.metrics.height * d);
      const px = r.ctx.getImageData((col - 1) * W, (row - 1) * H, W, H).data, c = new Set();
      for (let k = 0; k < px.length; k += 4) c.add(px[k] << 16 | px[k + 1] << 8 | px[k + 2]);
      ok(c.size) }))) }, [col, row]);
  assert.equal(await ink(14, 5), 1, "ghostty-web's block cursor is opaque: the h under it is blank");
  await page.mouse.click(...at(14, 5));
  assert.equal(await ink(14, 5), 1, "a click isn't tmux's: the cursor stays");
  await feed("\x1b[7;3H");  // the shell's cursor, on the prompt's x
  const drag = async (col, row) => { await page.mouse.move(...at(1, 5)); await page.mouse.down(); await page.mouse.move(...at(col, row), {steps: 4}) };
  await drag(14, 5);
  assert.equal(await t("p.dragged"), true, "the drag is tmux's");
  assert.ok(await ink(3, 7) > 1, "held: no cursor, wherever it is");
  await feed("\x1b[5;14H");  // tmux's copy cursor at the drag's end
  assert.ok(await ink(14, 5) > 1, "held: the h at the drag's end is drawn");
  const key = () => page.evaluate(() => cur.focus.t.input("x", true));  // a key lets the kept selection go: tmux cancels
  await page.mouse.up(); await feed("\x1b[5;14H");
  assert.ok(await ink(14, 5) > 1, "released: the selection is kept in tmux's copy-mode, its copy cursor at the end not drawn");
  await feed("\x1b[5;2H");
  assert.ok(await ink(2, 5) > 1, "nor where a short line pulls it along the row (the wheel at the top of the history): it's kept");
  await key(); await feed("\x1b[7;3H");  // tmux's cancel
  assert.equal(await ink(3, 7), 1, "after tmux's cancel the cursor is drawn again");
  // a slow link: the key goes before tmux's redraws of the drag's last moves come back, each moving its copy cursor on
  const n = (await ins()).length;
  await drag(14, 5); await page.mouse.up(); await key();
  const cols = (await ins()).slice(n).map(d => +d.match(/^\x1b\[<32;(\d+);5M$/)?.[1]).filter(c => c && c < 14);
  assert.ok(cols.length >= 2, "the drag reported cells on its way to the h");
  assert.equal(await ink(3, 7), 1, "let go before tmux has redrawn: the shell's cursor, off the drag's text, is drawn");
  for (const c of cols) { await feed(`\x1b[5;${c}H`); assert.ok(await ink(c, 5) > 1, `a late redraw's copy cursor on col ${c}: hidden`) }
  await feed("\x1b[5;14H");
  assert.ok(await ink(14, 5) > 1, "and on the h at the drag's end");
  await feed("\x1b[7;3H");
  assert.equal(await ink(3, 7), 1, "tmux's cancel: drawn again");
  await feed("\x1b[5;14H");
  assert.equal(await ink(14, 5), 1, "the hold is gone once the cursor has left the drag's cells: an app's cursor there is drawn");
  await feed("\x1b[7;3H"); await drag(3, 7); await page.mouse.up(); await key();
  assert.ok(await ink(3, 7) > 1, "a drag that ends on the cursor's own cell: hidden there…");
  await t("p.noCursor.until = 0");
  assert.equal(await ink(3, 7), 1, "…till the hold's 2 s are up, should tmux's cancel leave it there");
});

test("a released drag's selection stays: kept in tmux's copy-mode till a click in the pane, another pane or tab, or a key; ⌘C copies it meanwhile", async page => {
  const {id, feed, ins, at, t} = await selPane(page);
  await feed("\x1b]6973;greenlight-tmux\x07\x1b[?1000h\x1b[?1002h\x1b[?1006h");
  const EXIT = "\x1b[<93;1;1M", copies = async () => (await posts(page, "copy")).map(m => m.text);
  const drag = async () => { await page.mouse.move(...at(3, 5)); await page.mouse.down(); await page.mouse.move(...at(6, 7), {steps: 2}); await page.mouse.up() };
  await drag(); await feed("\x1b]52;;" + Buffer.from("held text\n").toString("base64") + "\x07");
  assert.deepEqual(await copies(), ["held text"], "the release copies");
  assert.equal((await ins()).pop(), "\x1b[<0;6;7m", "the release goes to tmux, and nothing after it: tmux holds the selection (App.tmuxOpts' MouseDragEnd1Pane)");
  assert.equal(await t("p.kept?.text"), "held text");
  await page.keyboard.press("Meta+c");
  assert.deepEqual(await copies(), ["held text", "held text"], "⌘C copies the kept selection again, ghostty-web having none");
  let n = (await ins()).length;
  await drag();
  assert.ok(!(await ins()).slice(n).includes(EXIT), "a new drag over a kept selection is tmux's copy-mode's: it starts another, nothing cancels");
  assert.equal(await t("!!p.kept"), true);
  n = (await ins()).length;
  await page.mouse.click(...at(10, 3));
  assert.deepEqual((await ins()).slice(n), [EXIT], "a click in the pane lets it go: tmux leaves copy-mode");
  assert.equal(await t("p.kept"), null);
  await page.mouse.click(...at(10, 3));
  assert.deepEqual((await ins()).slice(n), [EXIT], "a second click: nothing kept, nothing sent");
  await page.keyboard.press("Meta+c");
  assert.equal((await copies()).length, 2, "⌘C with nothing kept or selected copies nothing");
  await drag(); n = (await ins()).length; await page.keyboard.press("Escape");
  assert.deepEqual((await ins()).slice(n), [EXIT], "Esc clears it, and only that: a running agent isn't interrupted");
  await page.keyboard.press("Escape");
  assert.equal((await ins()).pop(), "\x1b", "nothing kept: Esc is the app's");
  await drag(); await page.evaluate(() => cur.focus.t.input("q", true));
  assert.equal((await ins()).pop(), EXIT + "q", "a key lets it go first, then reaches the app");
  assert.equal(await t("p.kept"), null);
  await drag(); n = (await ins()).length;
  await page.keyboard.down("Shift"); await page.mouse.click(...at(10, 3)); await page.keyboard.up("Shift");
  assert.deepEqual((await ins()).slice(n), [EXIT], "a ⇧-click (ghostty-web's) lets it go too: no two selections at once");
  await drag(); n = (await ins()).length;
  await page.evaluate(() => { const p = cur.focus; split(p); focusPane(p) });  // a split takes the focus; back to the first pane
  assert.deepEqual((await ins()).slice(n), [EXIT], "another pane taking the focus lets it go: its view isn't left frozen");
  await drag(); n = (await ins()).length;
  await page.evaluate(() => newTab()); await page.waitForTimeout(300);
  assert.deepEqual((await ins()).slice(n), [EXIT], "so does another tab");
  assert.equal(await page.evaluate(i => panes.get(i).kept, id), null);
});

test("a kept selection keeps the cursor off wherever tmux's copy cursor goes (the wheel, a resize), till you're done with it", async page => {
  const {feed, ins, at, t} = await selPane(page);
  await feed("\x1b]6973;greenlight-tmux\x07\x1b[?1000h\x1b[?1002h\x1b[?1006h\x1b[5;1Halpha bravo charlie delta\x1b[7;1H$ x");
  await page.mouse.move(...at(1, 5)); await page.mouse.down(); await page.mouse.move(...at(14, 5), {steps: 4}); await page.mouse.up();
  const frame = () => page.evaluate(() => new Promise(ok => requestAnimationFrame(() => requestAnimationFrame(ok))));
  for (const c of ["\x1b[5;14H", "\x1b[2;1H", "\x1b[7;3H"]) {  // the drag's end, then a resize or the top of the history moves it
    await feed(c); await frame();
    assert.equal(await t("!!p.kept && p.noCursor === true"), true, "kept, the cursor off: a drawn block would blank the cell under it");
  }
  const n = (await ins()).length;
  await page.mouse.click(...at(10, 3));
  assert.deepEqual((await ins()).slice(n), ["\x1b[<93;1;1M"], "a click: done with it");
  assert.equal(await t("p.kept === null && p.noCursor !== true"), true, "let go: the cursor isn't kept off wherever tmux's copy cursor goes (#459's test draws it)");
});

test("tmux's copies: one per release, a late one each; a malformed or empty OSC 52 ahead of one loses nothing", async page => {
  const {feed, ins, at, t} = await selPane(page);
  await feed("\x1b]6973;greenlight-tmux\x07\x1b[?1000h\x1b[?1002h\x1b[?1006h");
  const b = s => Buffer.from(s).toString("base64"), copies = async () => (await posts(page, "copy")).map(m => m.text);
  const drag = async () => { await page.mouse.move(...at(3, 5)); await page.mouse.down(); await page.mouse.move(...at(6, 7), {steps: 2}); await page.mouse.up() };
  await feed("\x1b]52;c\x1b[0m");  // an app's, through passthrough: it ends at its ESC, so it can't swallow what follows
  await drag(); await drag(); await drag();  // a slow link: all released before any copy arrives
  assert.equal((await ins()).filter(d => d === "\x1b[<0;6;7m").length, 3);
  await feed(`\x1b]52;;\x07\x1b]52;;${b("A")}\x07`);
  assert.equal(await t("p.kept.text"), "", "a late reply must not supply ⌘C for a newer selection");
  await feed(`\x1b]52;;${b("B")}\x1b\\`);
  assert.deepEqual(await copies(), ["A", "B"], "an empty one (a drag over blank cells) and a copy in one read, then the last release's: the clipboard ends on the last drag");
  await feed(`\x1b]52;;${b("C")}\x07`);
  assert.deepEqual(await copies(), ["A", "B"], "three releases, three copies, the empty one too: none spare for an app's");
});

test("a drag that ends on a link selects; it doesn't open the link. A plain click still does", async page => {
  const {feed, ins, at} = await selPane(page);
  const url = "https://example.com/some/long/path/to/a/page";
  await feed("\x1b]6973;greenlight-tmux\x07\x1b[?1000h\x1b[?1006h" + `see ${url} now\r\n`);
  await page.mouse.move(...at(10, 1)); await page.waitForTimeout(120); await page.mouse.move(...at(12, 1)); await page.waitForTimeout(120);
  await page.mouse.down(); await page.mouse.move(...at(20, 2), {steps: 3}); await page.mouse.move(...at(14, 1), {steps: 3}); await page.waitForTimeout(80); await page.mouse.up();
  assert.ok((await ins()).includes("\x1b[<0;12;1M"), "the drag went to tmux");
  assert.equal((await posts(page, "url")).length, 0, "no link opened");
  await page.mouse.move(...at(13, 1)); await page.waitForTimeout(120);
  await page.mouse.click(...at(13, 1));
  assert.equal((await posts(page, "url")).pop()?.url, url, "a click opens it");
});

// #457: a drag in Greenlight's tmux is tmux's copy-mode, drawn with mode-style fg=default,bg=default,reverse (App.tmuxOpts); ghostty-web's own
// selection (⇧-drag, double-click, a pane without tmux) must look the same: the screen's colours swapped, light or dark, not a fixed light grey
test("a selection looks like tmux's drag: ghostty-web's own is the screen's colours swapped, light and dark; a Ghostty selection colour still wins", async page => {
  const b = page.context().browser(), lookQ = o => "?look=" + encodeURIComponent(JSON.stringify(o)), rgb = h => [1, 3, 5].map(i => parseInt(h.slice(i, i + 2), 16)).join(",");
  const frames = p => p.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
  // row 1 as tmux draws its selection (SGR 7 over the screen's own colours), row 2 the same text selected with a real ⇧-drag
  const open = async (query, scheme) => {
    const p = await cold(b, query, scheme); await p.evaluate(() => term.restore(null));
    const {id, feed, at, t} = await selPane(p);
    await feed("\x1b[7malpha bravo\x1b[0m\r\nalpha bravo\r\n");
    const sel = async () => {
      await p.keyboard.down("Shift"); await p.mouse.move(...at(1, 2)); await p.mouse.down(); await p.mouse.move(...at(11, 2), {steps: 4}); await p.mouse.up(); await p.keyboard.up("Shift");
      assert.equal(await t("t.getSelection()"), "alpha bravo", "the ⇧-drag selected the row"); await frames(p);
    };
    const rows = () => p.evaluate(i => {  // each row's 11 cells: the bar (the most common pixel) and every pixel
      const t = panes.get(i).t, cv = t.renderer.getCanvas(), k = cv.width / cv.getBoundingClientRect().width, m = t.renderer.getMetrics();
      const ctx = cv.getContext("2d"), w = Math.floor(11 * m.width * k), h = Math.floor(m.height * k);
      return [0, 1].map(r => { const d = ctx.getImageData(0, Math.round(r * m.height * k), w, h).data, seen = {};
        for (let j = 0; j < d.length; j += 4) { const c = `${d[j]},${d[j + 1]},${d[j + 2]}`; seen[c] = (seen[c] || 0) + 1 }
        return {bar: Object.entries(seen).sort((x, y) => y[1] - x[1])[0][0], px: Array.from(d)} });
    }, id);
    return {p, sel, rows};
  };
  for (const [why, scheme, query] of [["light, no app colours (the issue's repro)", "light", ""], ["dark, no app colours", "dark", ""],
    ["a light Ghostty theme", "light", lookQ({background: "#FFFFFF", foreground: "#1F2328", mode: "light"})],
    ["the app's dark theme", "dark", lookQ({background: "#111113", foreground: "#F5F5F7", mode: "dark"})]]) {
    const {p, sel, rows} = await open(query, scheme);
    await sel(); const [tmux, own] = await rows();
    assert.equal(own.bar, tmux.bar, `${why}: the selection's bar is tmux's`);
    const off = tmux.px.reduce((n, v, j) => n + Math.abs(v - own.px[j]), 0) / tmux.px.length;
    assert.ok(off < 2, `${why}: the selected text reads as tmux's (mean pixel difference ${off.toFixed(2)})`);
    assert.deepEqual(p._errs, []); await p.close();
  }
  {  // a page the app gave no colours follows macOS live: its chrome goes light, the screen keeps the colours it was made with, and so does its selection
    const {p, sel, rows} = await open("", "dark");
    await p.emulateMedia({colorScheme: "light"}); await frames(p);
    assert.equal(await p.evaluate(() => bg), "#FFFFFF", "the page went light");
    await sel(); const [tmux, own] = await rows();
    assert.equal(own.bar, tmux.bar, `after the switch: still tmux's bar (${own.bar} vs ${tmux.bar})`); assert.equal(own.bar, rgb("#F5F5F7"), "the dark screen's foreground");
    assert.deepEqual(p._errs, []); await p.close();
  }
  {  // your Ghostty theme's selection-background/-foreground are yours: they win over the swap
    const {p, sel, rows} = await open(lookQ({background: "#111113", foreground: "#F5F5F7", selectionBackground: "#3355AA", selectionForeground: "#FFEE00", mode: "dark"}), "dark");
    assert.deepEqual(await p.evaluate(() => [theme().selectionBackground, theme().selectionForeground]), ["#3355AA", "#FFEE00"]);
    await sel(); assert.equal((await rows())[1].bar, rgb("#3355AA"));
    assert.deepEqual(p._errs, []); await p.close();
  }
  {  // Ghostty 1.2's cell-foreground / cell-background (each cell's own colour) reach the page as "#cell-foreground", no colour: the swap stays
    const {p, sel, rows} = await open(lookQ({background: "#FFFFFF", foreground: "#1F2328", selectionBackground: "#cell-foreground", selectionForeground: "#cell-background", mode: "light"}), "light");
    await sel(); const [tmux, own] = await rows(); assert.equal(own.bar, tmux.bar); assert.equal(own.bar, rgb("#1F2328"));
    assert.deepEqual(p._errs, []); await p.close();
  }
});
test("a selection in a pane without tmux: the wheel mid-drag extends it, output streaming in leaves it on its text, the edge zone scrolls only when moved to", async page => {
  const {feed, at, t, g} = await selPane(page);
  await feed(Array.from({length: 200}, (_, i) => `line ${i}\r\n`).join(""));
  await page.evaluate(() => cur.focus.t.scrollToBottom());
  const row = async r => t(`t.buffer.active.getLine(t.selectionManager.viewportRowToAbsolute(${r - 1})).translateToString(true)`);
  const first = await row(10);
  await page.mouse.move(...at(1, 10)); await page.mouse.down(); await page.mouse.move(...at(4, 12), {steps: 3});
  const before = await t("t.getSelection()");
  assert.equal(before.split("\n")[0], first);
  await feed(Array.from({length: 30}, (_, i) => `more ${i}\r\n`).join(""));
  assert.equal(await t("t.getSelection()"), before, "streaming output: the same text stays selected");
  await page.mouse.wheel(0, -80 * g.h); await page.waitForTimeout(50);  // the 30 new lines took it 30 rows up: 50 more past it
  const sel = (await t("t.getSelection()")).split("\n");
  assert.ok(sel.length > 45 && sel.at(-1) === first.slice(0, 1), `the wheel moved its end into the history: ${sel.length} lines`);
  await page.mouse.up();
  // scrolled up: a press inside the top edge zone, nudged down and held, scrolls nothing
  const vy = await t("t.getViewportY()");
  await page.mouse.move(...at(3, 1, -g.h / 4)); await page.mouse.down(); await page.mouse.move(...at(3, 1, g.h / 4), {steps: 2}); await page.waitForTimeout(400);
  assert.equal(await t("t.getViewportY()"), vy, "nudged away from the edge it was pressed at");
  await page.mouse.move(...at(3, 1, -g.h / 3), {steps: 2}); await page.waitForTimeout(400);
  assert.ok(await t("t.getViewportY()") > vy, "moved toward it: it scrolls");
  await page.mouse.up();
});

test("the tree from the keyboard: one tab stop; ↑↓ walk, ← folds or climbs, → unfolds, ↵ opens; row actions show on focus", async page => {
  const stops = () => page.$$eval("#tree [tabindex='0']", x => x.length);
  const at = () => page.evaluate(() => document.activeElement.dataset.k || "");
  assert.equal(await stops(), 1, "one tab stop in the tree");
  await page.evaluate(() => document.querySelector("#tree .grp.sec[data-k='g§ws']").focus());
  await page.keyboard.press("ArrowLeft");
  assert.equal(await page.getAttribute("#tree .grp.sec[data-k='g§ws']", "aria-expanded"), "false", "← folds a section");
  assert.equal(await at(), "g§ws", "and the keyboard stays on it through the re-render");
  await page.keyboard.press("ArrowRight");
  assert.equal(await page.getAttribute("#tree .grp.sec[data-k='g§ws']", "aria-expanded"), "true", "→ unfolds it");
  await page.keyboard.press("ArrowDown"); assert.match(await at(), /^gws\//, "↓: its first project");
  await page.keyboard.press("ArrowDown"); assert.equal(await at(), "w/w/sidebar", "↓: that project's first workspace");
  assert.equal(await page.$eval("#tree .ws[data-k='w/w/sidebar'] .ib", b => getComputedStyle(b).display), "flex", "its + shows on focus, not only on hover");
  await page.keyboard.press("ArrowLeft"); assert.match(await at(), /^gws\//, "← from a row: up to its project");
  await page.keyboard.press("ArrowDown"); await page.keyboard.press("Enter");
  assert.equal((await posts(page, "open")).pop().ws, "/w/sidebar", "↵ opens the workspace");
  assert.equal(await stops(), 1);
});

test("sidebar states: a skeleton until the workspaces come, then none; no workspaces says so and offers New workspace…", async page => {
  const b = page.context().browser(), fresh = await b.newPage({viewport: {width: 1200, height: 800}, colorScheme: "dark"});
  await fresh.addInitScript(() => { window.__posts = []; window.webkit = {messageHandlers: {term: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}} });
  await fresh.goto(PAGE); await fresh.waitForFunction(() => window.__posts.some(m => m.cmd === "ready"));
  await fresh.evaluate(() => { term.restore(null); if (document.body.classList.contains("noside")) toggleSide() });
  assert.equal(await fresh.$$eval("#tree .skel i", x => x.length), 6, "3 rows a section, 2 sections");
  await fresh.evaluate(() => { newWsDialog() });
  assert.equal(await fresh.textContent("#dlg h3"), "Your repositories haven't loaded yet", "not \"none\" before the first list");
  await fresh.keyboard.press("Escape");
  await fresh.evaluate(() => term.workspaces({trees: [], scanned: 0}));  // a new install: its first scan is still running
  assert.match(await fresh.textContent("#tree .nows"), /Looking for your workspaces/);
  assert.equal(await fresh.textContent("#tree .nows button"), "New workspace…");
  await fresh.evaluate(() => term.workspaces({trees: [], scanned: 100, hostsPending: true}));  // local scan finished, remote host still answering
  assert.match(await fresh.textContent("#tree .nows"), /Looking for your workspaces/);
  await fresh.evaluate(() => term.workspaces({trees: [], scanned: 100, hostsPending: false}));
  assert.match(await fresh.textContent("#tree .nows"), /No workspaces yet/, "every host has answered");
  await fresh.evaluate(() => term.workspaces({trees: []}));
  await fresh.click("#tree .nows button");
  assert.equal(await fresh.textContent("#dlg button.pri"), "Add repository…");
  await fresh.keyboard.press("Escape");
  assert.equal(await fresh.evaluate(() => window.__posts.filter(m => m.cmd === "settings").length), 0, "Escape opens nothing");
  await fresh.click("#tree .nows button"); await fresh.keyboard.press("Enter");
  assert.deepEqual(await fresh.evaluate(() => window.__posts.filter(m => m.cmd === "settings")), [{cmd: "settings", tab: "Add repository"}], "Settings opens on its form");
  assert.equal(await fresh.$("#tree .skel"), null);
  assert.match(await fresh.textContent("#tree .nows"), /No workspaces yet/);
  assert.equal(await fresh.textContent("#tree .nows button"), "New workspace…");
  await fresh.evaluate(t => term.workspaces(t), TREES);
  assert.equal(await fresh.$("#tree .nows"), null, "gone once there are some");
  await fresh.close();
});

test("palette footer and stuck workspace card follow each workspace's forge even via mr.ref", async page => {
  // All-GitHub fleet where forge is known only via mr.ref (e.g. older remote host), plus a main worktree with no forge
  await page.evaluate(() => term.workspaces({trees: [
    {ade: "orca", project: "octo/greenlight", name: "main", path: "/w/main", branch: "main", main: true},
    {ade: "orca", project: "octo/greenlight", name: "gh-stuck", path: "/w/gh-stuck", branch: "gh-stuck",
      state: "needs", step: "mr_open", steps: ["mr_open", "merge"], step_index: 0, owner: "me",
      attempts: {stuck: true, count: 3, reason: "3 tries"}, mr: {ref: "#51", state: "opened", title: "Fix MR copy"}},
  ]}));
  await page.keyboard.press("Meta+j");
  await page.fill("#pq", "gh");
  assert.match(await page.textContent("#pft"), /then PR, title/, "all-GitHub palette says PR even when only mr.ref carries forge");
  await page.keyboard.press("Escape"); await page.keyboard.press("Escape");
  // Stuck card on GitHub workspace at mr_open says "Implement & open PR"
  await page.click("#tree .ws[data-k='w/w/gh-stuck']", {button: "right"});
  assert.match(await page.textContent("#card .rv.stuck small"), /Implement & open PR/);
  await page.keyboard.press("Escape");
  // Mixed fleet (local GitHub with top-level forge + older remote GitLab with only mr.ref): palette keeps MR
  await page.evaluate(() => term.workspaces({trees: [
    {ade: "orca", project: "octo/greenlight", name: "gh-only", path: "/w/gh-only", branch: "gh-only", forge: "github"},
    {ade: "orca", project: "acme/core", name: "gl-old", path: "/w/gl-old", branch: "gl-old", mr: {ref: "!7", state: "opened"}},
  ]}));
  await page.keyboard.press("Meta+j");
  await page.fill("#pq", "g");
  assert.match(await page.textContent("#pft"), /then MR, title/, "mixed list with mr.ref-only GitLab row keeps MR");
  await page.keyboard.press("Escape"); await page.keyboard.press("Escape");
  await page.evaluate(t => term.workspaces(t), TREES);
});

test("the footer's open list follows a change of forge alone", async page => {
  const show = forge => page.evaluate(f => term.workspaces({trees: [{ade: "orca", project: "octo/repo", name: "a", path: "/w/a", branch: "a", puck: "a", state: "quiet",
    step: "mr_open", steps: ["mr_open", "merge"], step_index: 0, owner: "dependency", why: "", agent: "idle", mr: {web_url: "https://forge.example/1"}, ...(f ? {forge: f} : {})}]}), forge);
  const text = () => page.locator("#fspop .fsrow").innerText();
  await show(null);
  await page.evaluate(() => fsToggle("quiet"));
  assert.match(await text(), /Open MR[\s\S]*on another MR/);
  await show("github");
  assert.match(await text(), /Open PR[\s\S]*on another PR/);
  assert.equal(await page.getAttribute("#fspop .fsurl", "aria-label"), "Open PR");
  await show("gitlab");
  assert.match(await text(), /Open MR[\s\S]*on another MR/);
  await page.evaluate(() => fsClose());
  await page.evaluate(t => term.workspaces(t), TREES);
});

test("sidebar states: a failed scan can retry in the empty tree and recovers on the same revision", async page => {
  const state = scan => page.evaluate(o => term.workspaces(o), {rev: 71, trees: [], ts: 90, scanned: 10, ...scan});
  const panel = page.locator("#tree .nows");
  await state({scan_error: {ts: 20, msg: "Could not load <b>workspaces</b>"}});
  assert.equal(await panel.locator("[role=status]").textContent(), "Scan failed");
  assert.equal(await panel.locator(".reason").textContent(), "Could not load <b>workspaces</b>");
  assert.equal(await panel.locator("b").count(), 0);
  assert.equal(await panel.locator("button").textContent(), "Retry");
  await panel.locator("button").click();
  assert.equal(await panel.textContent(), "Refreshing…");
  assert.ok(await page.isDisabled("#bfoot .rescan"));
  assert.equal((await posts(page, "rescan")).length, 1);
  await page.evaluate(() => term.rescanned(255));
  assert.equal(await panel.locator(".reason").textContent(), "host unreachable");
  await state({});
  assert.equal(await panel.locator(".reason").textContent(), "host unreachable", "stale snapshot cleared the retry error");
  await state({scanned: 91});
  assert.equal(await page.locator("#bfoot .scanerr").count(), 0);
  assert.equal(await panel.locator("button").textContent(), "New workspace…");
  await state({scanned: 91, scan_error: {ts: 92, msg: "Interrupted"}});
  await panel.locator("button").click();
  await page.evaluate(() => term.rescanned(0));
  await state({scanned: 93});
  assert.match(await panel.textContent(), /No workspaces yet/);
  assert.equal((await posts(page, "rescan")).length, 2);
});

test("sidebar states: a listing that never loaded says why, and isn't Live or empty", async page => {
  const b = page.context().browser(), fresh = await b.newPage({viewport: {width: 1200, height: 800}});
  await fresh.addInitScript(() => { window.webkit = {messageHandlers: {term: {postMessage: () => {}}}} });
  await fresh.goto(PAGE); await fresh.waitForFunction(() => ready);
  await fresh.evaluate(() => { term.restore(null); if (document.body.classList.contains("noside")) toggleSide() });
  const why = "Greenlight needs Python 3.12 or later, and this python3 is 3.9.6";
  await fresh.evaluate(msg => term.workspaces({trees: [], listOk: false, _stale: true, scan_error: {msg, ts: Math.floor(Date.now() / 1000)}}), why);
  assert.equal(await fresh.textContent("#tree .nows [role=status]"), "Scan failed");
  assert.equal(await fresh.textContent("#tree .nows .reason"), why);
  assert.equal(await fresh.textContent("#bfoot .live"), "Not loaded");
  await fresh.evaluate(() => term.workspaces({trees: [], scanned: 1}));
  assert.match(await fresh.textContent("#tree .nows"), /No workspaces yet/);
  assert.equal(await fresh.textContent("#bfoot .live"), "Live");
  await fresh.evaluate(msg => term.workspaces({trees: [], listOk: false, _stale: true, scan_error: {msg, ts: Math.floor(Date.now() / 1000)}}), why);
  assert.equal(await fresh.textContent("#tree .nows .reason"), why, "and once it had loaded");
  await fresh.close();
});

test("sidebar states: the empty tree keeps its action and keyboard focus across scans", async page => {
  const panel = page.locator("#tree .nows"), button = panel.locator("button");
  const update = rev => page.evaluate(rev => term.workspaces({rev, trees: [], ts: 90, scanned: 10}), rev);
  await update(81);
  await button.focus();
  await update(82);
  assert.ok(await button.evaluate(b => b === document.activeElement), "a new frame kept focus on Create");
  await page.click("#bfoot .rescan");
  assert.equal(await panel.locator("[role=status]").textContent(), "Refreshing…");
  assert.equal(await button.count(), 1);
  assert.equal(await button.textContent(), "New workspace…");
  await button.focus();
  await page.evaluate(() => term.rescanned(0));
  assert.ok(await button.evaluate(b => b === document.activeElement), "successful refresh kept focus on Create");
  await page.click("#bfoot .rescan");
  await button.focus();
  await page.keyboard.press("Enter");
  assert.equal(await page.textContent("#dlg h3"), "No repositories yet");
  await page.evaluate(() => term.rescanned(255));
  assert.ok(await page.locator("#dlg").evaluate(d => d.contains(document.activeElement)), "refresh left the dialog focused");
  await page.keyboard.press("Escape");
  assert.equal(await button.textContent(), "Retry");
  assert.ok(await button.evaluate(b => b === document.activeElement), "the dialog returned focus to the empty tree action");
  await page.keyboard.press("Enter");
  assert.ok(await panel.locator("[role=status]").evaluate(s => s === document.activeElement), "focus followed the retry");
  await page.evaluate(() => term.rescanned(255));
  assert.ok(await button.evaluate(b => b === document.activeElement && b.textContent === "Retry"));
  assert.equal((await posts(page, "rescan")).length, 3);
});

test("refresh is busy until the workspaces come back", async page => {
  const busy = () => page.getAttribute("#shead [aria-label='Refresh workspaces']", "aria-busy");
  await page.click("#shead [aria-label='Refresh workspaces']");
  assert.equal((await posts(page, "trees")).length > 0, true);
  assert.equal(await busy(), null, "no flash: it waits 200ms");
  await page.waitForTimeout(260); assert.equal(await busy(), "true");
  await page.evaluate(t => term.workspaces(t), TREES); await page.waitForTimeout(450);
  assert.equal(await busy(), null);
});

test("a host that can't be reached says so on its row; Retry opens its sessions again", async page => {
  page = await boot(page.context().browser(), null, "?host=devbox&hosts=" + encodeURIComponent(JSON.stringify(["mini", "devbox"])));
  await page.click("#tree .hchip:has-text('mini')");
  const o = (await posts(page, "open")).pop();
  await page.evaluate(id => term.exited(id, 255), o.id);
  assert.match(await page.textContent("#tree .hc .lost"), /Can't reach mini/);
  await page.click("#tree .hc .lost button");
  const again = (await posts(page, "open")).pop();
  assert.deepEqual([again.id, again.session, again.ws], [o.id, o.session, "@mini"]);
  assert.equal(await page.$("#tree .lost"), null);
  assert.deepEqual(page._errs, []); await page.close();
});

test("appearance: the chrome follows the system, the window's Light/Dark holds it, and the terminals keep their colors", async page => {
  const look = () => page.evaluate(() => [document.documentElement.dataset.appearance || "", getComputedStyle($("bar")).backgroundColor]);
  const [a0, dark] = await look(); assert.equal(a0, "", "the system's");
  const theme = await page.evaluate(() => JSON.stringify([...panes.values()][0].t.options.theme));
  await page.evaluate(() => term.mode("light")); const [a1, lit] = await look();
  assert.equal(a1, "light"); assert.notEqual(lit, dark, "the strip goes light");
  assert.equal(await page.evaluate(() => JSON.stringify([...panes.values()][0].t.options.theme)), theme, "the terminals keep theirs");
  await page.evaluate(() => term.mode("")); assert.deepEqual(await look(), ["", dark], "Auto: back to the system");
  assert.equal(await page.evaluate(() => document.documentElement.style.getPropertyValue("--strip")), "", "no look worn: the tokens, nothing inline");
});

test("a workspace page's Basement button: its agent's live session, else a tab running it, else the harness continuing (issue 157)", async page => {
  const opens = async () => (await posts(page, "open")).filter(o => o.ws === "/w/review");
  const typed = async id => (await posts(page, "in")).filter(m => m.id === id).map(m => m.d);
  await page.evaluate(() => term.ws("/w/review", {harness: "codex"}));  // exited: a new tab there continuing its last session
  let [o] = await opens(); assert.ok(o, "a tab in the worktree");
  assert.deepEqual(await typed(o.id), ["codex resume --last\r"]);
  await page.evaluate(() => term.ws("/w/review", {harness: "nope; rm -rf ~"}));  // not a harness: the plain button, its latest tab
  assert.equal((await opens()).length, 1, "no command for an unknown harness");
  await page.evaluate(() => term.ws("/w/review", {harness: "claude", session: "mc-1a2b3c4d"}));  // alive: attach to it, type nothing
  const at = (await opens()).pop(); assert.equal(at.session, "mc-1a2b3c4d"); assert.deepEqual(await typed(at.id), []);
  await page.evaluate(() => show(tabs[0]));
  await page.evaluate(() => term.ws("/w/review", {harness: "claude", session: "mc-1a2b3c4d"}));  // its tab is open: show it, no new one
  assert.equal((await opens()).length, 2); assert.equal(await page.evaluate(() => cur.focus.session), "mc-1a2b3c4d");
  await page.evaluate(id => term.feed(id, btoa(String.fromCharCode(...new TextEncoder().encode("\x1b]0;⌬ review\x07")))), at.id);
  await page.evaluate(() => show(tabs[0]));
  await page.evaluate(() => term.ws("/w/review", {harness: "codex"}));  // a tab there runs codex (tmux's ⌬): that one, not a second copy
  assert.equal((await opens()).length, 2); assert.equal(await page.evaluate(() => cur.focus.session), "mc-1a2b3c4d");
  await page.evaluate(id => term.feed(id, btoa(String.fromCharCode(...new TextEncoder().encode("\x1b]0;✳ review\x07")))), at.id);
  await page.evaluate(() => show(tabs[0]));
  await page.evaluate(() => term.ws("/w/review", {harness: "claude"}));  // a ✳ title with no live session is a quit Claude: continue it
  const cl = (await opens()).pop(); assert.equal((await opens()).length, 3); assert.deepEqual(await typed(cl.id), ["claude --continue\r"]);
  await page.evaluate(() => show(tabs[0]));
  await page.evaluate(() => term.ws("/w/review", {harness: "claude"}));  // clicked again before the next snapshot: that tab, no second copy
  assert.equal((await opens()).length, 3); assert.equal(await page.evaluate(() => cur.focus.session), cl.session);
  await page.evaluate(() => term.ws("/w/shipped", {harness: "claude", session: "bad session; x"}));  // a bad session name: ignored
  const sh = (await posts(page, "open")).filter(o => o.ws === "/w/shipped");
  assert.equal(sh.length, 1); assert.notEqual(sh[0].session, "bad session; x"); assert.deepEqual(await typed(sh[0].id), ["claude --continue\r"]);
  await page.evaluate(() => term.ws("/w/fix-login", {}));  // never ran an agent: as before, a plain shell
  const pl = (await posts(page, "open")).filter(o => o.ws === "/w/fix-login");
  assert.equal(pl.length, 1); assert.deepEqual(await typed(pl[0].id), []);
  // /w/review has a newer plain tab than its Claude one: nothing recorded keeps the old button (its latest tab)
  await page.evaluate(() => { newTab("/w/review"); show(tabs[0]) });
  const plain = await page.evaluate(() => latestTab(t => t.ws === "/w/review").focus.session);
  await page.evaluate(() => term.ws("/w/review", {}));
  assert.equal(await page.evaluate(() => cur.focus.session), plain, "the latest tab, not the agent's");
  await page.evaluate(() => show(tabs[0]));
  await page.evaluate(id => term.feed(id, btoa("\x1b]0;zsh\x07")), at.id);  // codex quit there
  await page.evaluate(() => tabs.forEach(t => { if (t.resumed) t.resumed.at -= 61e3 }));  // and the ones this started are a minute old
  await page.evaluate(() => term.ws("/w/review", {harness: "codex", bin: "/opt/cx/codex"}));  // no tab runs codex: continue it
  const cx = (await opens()).pop(); assert.deepEqual(await typed(cx.id), ["/opt/cx/codex resume --last\r"]);
  await page.evaluate(() => term.ws("/w/review", {harness: "pi", bin: "/x/../pi; rm"}));  // a bad bin: the PATH's
  assert.deepEqual(await typed((await opens()).pop().id), ["pi --continue\r"]);
});

test("a codex tab's ⌬ title is saved, so after a relaunch the Basement button shows it rather than start a second codex (issue 157)", async page => {
  await page.evaluate(() => term.ws("/w/review", {harness: "codex"}));
  const o = (await posts(page, "open")).filter(x => x.ws === "/w/review").pop();
  await page.evaluate(id => term.feed(id, btoa(String.fromCharCode(...new TextEncoder().encode("\x1b]0;⌬ review\x07")))), o.id);
  const st = await lastSave(page);
  const again = await boot(page.context().browser(), st);
  const before = (await posts(again, "open")).length;
  await again.evaluate(() => term.ws("/w/review", {harness: "codex"}));  // before any output: the saved title says codex runs there
  assert.equal((await posts(again, "open")).length, before, "no new tab");
  assert.equal(await again.evaluate(() => cur.focus.session), o.session);
  assert.deepEqual(again._errs, []); await again.close();
});

test("a rejected promise posts {cmd: error} with its name, for the app's diag trail", async page => {
  await page.evaluate(() => { Promise.reject(new TypeError("boom")) });
  await page.waitForFunction(() => window.__posts.some(m => m.cmd === "error" && m.name === "TypeError"));
  page._errs.splice(0);  // the rejection is the point
});

test("a command that fits the TTY's line is typed; a longer one the pane's session runs, again on a reconnect until paneCmd has it", async page => {
  // macOS keeps 1024 bytes of a line typed before the shell reads it and drops the rest, Enter too: a 1.3 KB brief sat unsent
  const b64 = s => Buffer.from(s, "utf8").toString("base64");
  const launch = async prompt => {
    await page.evaluate(prompt => term.workspaces({agents: ["agy"], trees: [{ade: "orca", project: "octo/greenlight", name: "fix-agy", path: "/w/fix-agy", branch: "fix-agy", main: false, agent: "none",
      mr: {ref: "!99", state: "opened", sha: "s1", conflicts: true}, moves: [{kind: "conflicts", prompt}]}]}), prompt);
    await page.locator(".ws", {hasText: "fix-agy"}).first().click({button: "right"}); await page.click("#card .rv .go");
    const o = (await posts(page, "open")).pop();
    return {o, cmd: await page.evaluate(p => agentCmd("agy", p), prompt), typed: (await posts(page, "in")).filter(m => m.id === o.id).map(m => m.d)};
  };
  const fit = "x".repeat(1000 - "agy -i $''".length);  // exactly 1000 bytes: typed
  let r = await launch(fit); assert.equal(Buffer.byteLength(r.cmd), 1000);
  assert.equal(r.o.run, undefined); assert.deepEqual(r.typed, [r.cmd + "\r"]);
  r = await launch(fit.slice(2) + "→");  // 999 characters, 1001 bytes: UTF-8 bytes are what the TTY counts
  assert.equal(Buffer.byteLength(r.cmd), 1001); assert.equal(r.o.run, r.cmd); assert.deepEqual(r.typed, [], "nothing typed into the new pane");
  const long = "Fix the merge conflicts on #189 → main. Don't push.\n\n" + "Keep both intents; if they can't both hold, stop and ask me.\n".repeat(30);
  r = await launch(long); const {o} = r; assert.equal(o.run, r.cmd); assert.deepEqual(r.typed, []);
  const reconnect = async () => { await page.evaluate(id => term.exited(id, 255), o.id); await page.evaluate(() => cur.focus.t.input("x", true)) };
  const opens = async () => (await posts(page, "open")).filter(x => x.id === o.id);
  await reconnect(); assert.equal((await opens()).pop().run, o.run, "ssh never connected: the reconnect starts it");
  await page.evaluate(([id, d]) => term.feed(id, d), [o.id, b64("\x1b]6973;greenlight-run\x07")]);  // paneCmd's runMark
  await reconnect(); assert.equal((await opens()).pop().run, undefined, "paneCmd has it: a reconnect only reattaches");
  assert.equal((await opens()).length, 3);
  assert.deepEqual((await posts(page, "in")).filter(m => m.id === o.id && m.d !== "x"), [], "never typed either");
});

test("Basement supports Codex and agy: tab icons, configured default agent launch, and diff notes", async page => {
  const b64 = s => Buffer.from(s, "utf8").toString("base64");
  const id = await page.evaluate(() => cur.focus.id);
  await page.evaluate(([id, data]) => term.feed(id, data), [id, b64("\x1b]0;◈ Antigravity task\x07")]);
  assert.equal(await page.$eval("#tabs .tab.on .nm", e => e.textContent), "Antigravity task", "◈ prefix stripped from title");
  assert.ok(await page.$("#tabs .tab.on svg[data-icon='agy'].ic-agy"), "agy icon uses ds-icons mark with ic-agy class");
  await page.evaluate(() => term.workspaces({
    agents: ["agy", "codex", "claude"],
    trees: [{ade: "orca", project: "octo/greenlight", name: "fix-agy", path: "/w/fix-agy", branch: "fix-agy", main: false, agent: "none",
      flags: ["--dangerously-skip-permissions"], mr: {ref: "!99", state: "opened", sha: "s1"}, moves: [{kind: "ci", prompt: "Fix CI now", jobs: ["lint"]}]}],
  }));
  await page.locator(".ws", {hasText: "fix-agy"}).first().click({button: "right"});
  assert.ok(await page.$("#card button:text-is('Antigravity')"), "primary agent button follows configured default agent");
  await page.click("#card .rv .go");
  assert.equal((await posts(page, "in")).pop().d, "agy -i $'Fix CI now'\r", "agy launches with -i");
  // the default agent's own buttons carry the workspace's launch args (dash.py trees `flags`), as moves do: never a bare agy
  assert.equal(await page.evaluate(() => defCmd("/w/fix-agy", "Next step")), "agy $'--dangerously-skip-permissions' -i $'Next step'");
  await page.evaluate(() => term.runPaletteAction("fixCI", {ws: "/w/fix-agy", prompt: "Fix it"}));
  assert.equal((await posts(page, "in")).pop().d, "agy $'--dangerously-skip-permissions' -i $'Fix it'\r", "Fix CI from the menu bar carries the flags");
  await page.evaluate(() => term.workspaces({
    agents: ["codex", "claude"],
    trees: [{ade: "orca", project: "octo/greenlight", name: "fix-agy", path: "/w/fix-agy", branch: "fix-agy", main: false, agent: "none",
      mr: {ref: "!99", state: "opened", sha: "s1"}, moves: [{kind: "ci", prompt: "Fix CI now", jobs: ["lint"]}]}],
  }));
  await page.locator(".ws", {hasText: "fix-agy"}).first().click({button: "right"});
  assert.ok(await page.$("#card button:text-is('Codex')"), "primary agent button switches to Codex");
  await page.click("#card .rv .go");
  assert.equal((await posts(page, "in")).pop().d, "codex -- $'Fix CI now'\r", "codex launches with -- and positional prompt");
  // Diff note pastes directly into an open Codex or agy pane, not only Claude
  const codexId = await page.evaluate(() => cur.focus.id);
  await page.evaluate(([id, data]) => term.feed(id, data), [codexId, b64("\x1b]0;⌬ Codex session\x07")]);
  await page.evaluate(() => { diffs.add("/w/fix-agy"); diffShow({op: "diff", path: "/w/fix-agy", mode: "branch", base: "origin/main", files: [["a.py", "1", "0"]], status: ["M"],
    patch: "diff --git a/a.py b/a.py\n@@ -1 +1 @@\n+x = 1\n"}); });
  await page.click("#dlg .dl.ad");
  await page.fill("#dlg .dn textarea", "check this");
  assert.match(await page.textContent("#dlg button.pri"), /Paste 1 note into Codex/);
  assert.match(await page.textContent("#dlg .dn .lb"), /Note to Codex on a\.py:1/);
  // syncPanes preserves agy/codex identity even when pane_states sends an unprefixed title + agent field
  const sess = await page.evaluate(() => { cur.focus.out = 0; return cur.focus.session; });
  await page.evaluate(s => term.workspaces({agents: ["agy"], trees: [], panes: {[s]: {state: "working", title: "raw-agy", agent: "agy"}}}), sess);
  assert.equal(await page.evaluate(() => agentOf(cur.focus)), "agy", "syncPanes keeps agy identity via prefix");
});

test("diff notes for an agent whose terminal lost its host aren't pasted into the dead pane: they're sent, and kept until that lands", async page => {
  await page.evaluate(() => { term.workspaces({trees: [{name: "far", path: "/w/far", branch: "far"}]}); newTab("/w/far", "claude") });
  const id = await page.evaluate(() => { cur.focus.osc7501 = {app: "claude"}; return cur.focus.id });
  const diff = () => page.evaluate(() => { diffs.add("/w/far"); diffShow({op: "diff", path: "/w/far", mode: "branch", base: "origin/main", files: [["a.py", "1", "0"]], status: ["M"],
    patch: "diff --git a/a.py b/a.py\n@@ -1 +1 @@\n+x = 1\n"}) });
  await diff();
  await page.click("#dlg .dl.ad");
  await page.fill("#dlg .dn textarea", "check this");
  await page.evaluate(id => { term.exited(id, 255); window.__posts.length = 0 }, id);
  await page.click("#dlg button.pri");
  const sent = (await posts(page, "tree")).pop();
  assert.equal(sent?.op, "feedback", "sent through dash.py, not the dead pane");
  assert.match(sent.text, /check this/);
  assert.equal(await page.evaluate(() => dnotes.get("/w/far").length), 1, "kept until it lands");
  await page.evaluate(() => term.tree({op: "feedback", path: "/w/far", error: "Can't reach the host"}));
  assert.match(await page.textContent("#dlg"), /The notes didn't send/);
}, "?main=1");

// issue 128: ⌘V of a screenshot, a file dropped on a pane, ⌘⇧P's repo Commands and Open in editor, as the page sees them
const unbracket = s => s.replace(/\x1b\[20[01]~/g, "");
const ins = async (page, id) => (await posts(page, "in")).filter(m => m.id === id).map(m => unbracket(m.d));
const filePosts = async (page, n) => { await page.waitForFunction(n => window.__posts.filter(m => m.cmd === "file").length >= n, n); return posts(page, "file") };
// a paste event as WebKit hands it to the page: text, files, or both, on the pane (or a selector)
const paste = (page, o) => page.evaluate(o => { const dt = new DataTransfer();
  if (o.text != null) dt.setData("text/plain", o.text);
  (o.files || []).forEach(([n, type, size]) => dt.items.add(new File([size ? new Uint8Array(size) : "PNGDATA"], n, {type})));
  const e = new ClipboardEvent("paste", {clipboardData: dt, bubbles: true, cancelable: true});
  (o.sel ? document.querySelector(o.sel) : cur.focus.box.querySelector(".t")).dispatchEvent(e); return e.defaultPrevented }, o);
const drag = (page, type, o) => page.evaluate(([type, o]) => { const dt = new DataTransfer();
  (o.files || []).forEach(n => dt.items.add(new File(["x"], n, {type: "text/plain"}))); if (o.text) dt.setData("text/plain", o.text);
  const e = new DragEvent(type, {dataTransfer: dt, bubbles: true, cancelable: true});
  (o.pane ? panes.get(o.pane).box.querySelector(".t") : document.querySelector(o.sel || "#stage")).dispatchEvent(e); return e.defaultPrevented }, [type, o]);
const toastText = page => page.evaluate(() => $("toast").hidden ? null : {b: $("toast").querySelector("b").textContent, sub: $("toast").querySelector("small").textContent});

test("⌘V of a screenshot: the app gets it as pasted-<tag>.png, then its quoted path is typed and the toast says Screenshot (issue 128)", async page => {
  const {id, ws} = await page.evaluate(() => ({id: cur.focus.id, ws: cur.focus.tab.ws}));
  assert.equal(await paste(page, {files: [["image.png", "image/png"]]}), true, "the page takes it from the terminal");
  const [f] = await filePosts(page, 1);
  assert.match(f.name, /^pasted-\w+\.png$/, "WebKit's image.png goes as pasted-<tag>.png");
  assert.deepEqual({...f, name: ""}, {cmd: "file", id, ws, name: "", data: Buffer.from("PNGDATA").toString("base64")});
  assert.deepEqual(await ins(page, id), [], "nothing typed until the app says where it went");
  const at = `/tmp/greenlight-501/ab12cd34-${f.name}`;
  await page.evaluate(([id, at]) => term.filed(id, at), [id, at]);
  assert.deepEqual(await ins(page, id), [`'${at}' `], "the path, shell-quoted, then a space; not sent");
  assert.deepEqual(await toastText(page), {b: "Screenshot sent to this Mac", sub: at});
  await page.click("#toast button:has-text('Copy path')");
  assert.deepEqual((await posts(page, "copy")).pop(), {cmd: "copy", text: at});
  await page.evaluate(([id]) => term.filed(id, "/tmp/greenlight-501/0000-it's.txt"), [id]);
  assert.equal((await ins(page, id)).pop(), "'/tmp/greenlight-501/0000-it'\\''s.txt' ", "a quote in the path can't end the quoting");
  assert.equal((await toastText(page)).b, "File sent to this Mac", "a file that isn't a paste isn't called a screenshot");
  await page.evaluate(([id, at]) => term.filed(id, at), [id, at]);
  assert.equal((await toastText(page)).b, "File sent to this Mac", "a paste's tag counts once");
  await page.evaluate(([id]) => term.filed(id, "/tmp/greenlight-501/0000-pasted-zz.txt"), [id]);
  assert.equal((await toastText(page)).b, "File sent to this Mac", "a dropped file named like one isn't a screenshot");
  await page.evaluate(([id]) => term.filed(id, ""), [id]);
  assert.equal((await toastText(page)).b, "Couldn't copy the file over"); assert.equal((await ins(page, id)).length, 4, "and nothing typed");
});

test("⌘V: a named image keeps its name, a nameless one its type's extension, at most 5 go, over 10 MB is refused (issue 128)", async page => {
  await paste(page, {files: [["diagram.png", "image/png"], ["", "image/jpeg"], ["image.svg", "image/svg+xml"], ["", "image/svg+xml"], ["s0.png", "image/png"], ["s1.png", "image/png"]]});
  await filePosts(page, 5); await page.waitForTimeout(150);
  const names = (await posts(page, "file")).map(f => f.name.replace(/^pasted-\w+/, "pasted-T"));
  assert.deepEqual(names, ["diagram.png", "pasted-T.jpg", "pasted-T.svg", "pasted-T.svg", "s0.png"], "five at most, in order");
  await paste(page, {files: [["image.png", "image/png", 10e6 + 1]]});
  assert.match((await toastText(page)).b, /over 10 MB/); await page.waitForTimeout(150);
  assert.equal((await posts(page, "file")).length, 5, "the big one never went");
});

test("⌘V of text: one block, newlines as ↵, a stray end-of-paste stripped; text beats an image; outside a pane it's the field's (issue 128)", async page => {
  const id = await page.evaluate(() => cur.focus.id);
  assert.equal(await paste(page, {text: "echo a\nrm -rf x\x1b[201~; echo b"}), true);
  assert.deepEqual(await ins(page, id), ["echo a\rrm -rf x; echo b"], "the \\x1b[201~ can't close the paste early");
  await paste(page, {text: "plain", files: [["image.png", "image/png"]]}); await page.waitForTimeout(150);
  assert.equal((await ins(page, id)).pop(), "plain"); assert.deepEqual(await posts(page, "file"), [], "rich text's picture isn't sent");
  await page.evaluate(() => palette(true));
  assert.equal(await paste(page, {text: "jump to", sel: "#pq"}), false, "the palette's field pastes for itself");
  await paste(page, {files: [["image.png", "image/png"]], sel: "#pq"}); await page.waitForTimeout(150);
  assert.deepEqual(await posts(page, "file"), [], "a screenshot pasted outside a terminal isn't sent anywhere");
  assert.equal((await ins(page, id)).length, 2);
});

test("bracketed paste: nested ESC[200~/201~ and C1 0x9b 200~/201~ escapes are stripped to fixed point", async page => {
  const id = await page.evaluate(() => {
    cur.focus.t.write("\x1b[?2004h");
    return cur.focus.id;
  });
  await page.waitForFunction(() => cur.focus.t.wasmTerm.hasBracketedPaste());
  const rawPaste = async text => {
    await page.evaluate(() => { window.__posts = []; });
    assert.equal(await paste(page, {text}), true);
    const msgs = (await posts(page, "in")).filter(m => m.id === id).map(m => m.d);
    assert.equal(msgs.length, 1, "one bracketed paste payload");
    const raw = msgs[0];
    assert.ok(raw.startsWith("\x1b[200~") && raw.endsWith("\x1b[201~"), `outer bracketed paste wrapper intact: ${JSON.stringify(raw)}`);
    const inner = raw.slice("\x1b[200~".length, -"\x1b[201~".length);
    assert.doesNotMatch(inner, /(?:\x1b\[|\x9b)20[01]~/, `inner payload must contain zero bracketed-paste escapes: ${JSON.stringify(inner)}`);
    return raw;
  };
  assert.equal(await rawPaste("a\x1b[201~b\x1b[200~c"), "\x1b[200~abc\x1b[201~", "single 7-bit CSI 201~/200~ stripped");
  assert.equal(await rawPaste("safe\x1b[\x1b[201~201~echo PWNED\n"), "\x1b[200~safeecho PWNED\r\x1b[201~", "nested ESC[ESC[201~201~ stripped to fixed point");
  assert.equal(await rawPaste("pre\x1b[\x1b[\x1b[201~201~201~post"), "\x1b[200~prepost\x1b[201~", "doubly-nested ESC[201~ stripped to fixed point");
  assert.equal(await rawPaste("x\x1b[20\x1b[200~1~y"), "\x1b[200~xy\x1b[201~", "mixed 200~/201~ nesting stripped to fixed point");
  assert.equal(await rawPaste("a\x9b201~b\x9b200~c"), "\x1b[200~abc\x1b[201~", "C1 CSI 0x9b 201~/200~ stripped");
  assert.equal(await rawPaste("safe\x9b\x9b201~201~echo PWNED\n"), "\x1b[200~safeecho PWNED\r\x1b[201~", "nested C1 CSI 0x9b stripped to fixed point");
  assert.equal(await rawPaste("cross\x1b[\x9b201~201~\x9b\x1b[200~201~end"), "\x1b[200~crossend\x1b[201~", "cross-nested 7-bit/C1 CSI stripped to fixed point");
  assert.equal(await rawPaste("hi 🚀\x1b[\x1b[201~201~✨"), "\x1b[200~hi 🚀✨\x1b[201~", "surrogate pairs preserved around stripped nested escapes");
  assert.equal(await rawPaste("line1\nline2\r\nline3"), "\x1b[200~line1\rline2\rline3\x1b[201~", "normal multi-line paste wrapped cleanly");

  // Deeply nested escapes and >65k payloads strip in linear time without UI stall or stack overflow
  const deep7 = "pre" + "\x1b[".repeat(30000) + "201~".repeat(30000) + "post";
  const deepC1 = "a" + "\x9b".repeat(30000) + "200~".repeat(30000) + "b";
  const t0 = Date.now();
  assert.equal(await rawPaste(deep7), "\x1b[200~prepost\x1b[201~", "30k-deep nested 7-bit CSI stripped to fixed point");
  assert.equal(await rawPaste(deepC1), "\x1b[200~ab\x1b[201~", "30k-deep nested C1 CSI stripped to fixed point");
  assert.ok(Date.now() - t0 < 1500, `deeply nested bracketed paste must strip in linear time (took ${Date.now() - t0}ms)`);
  const large = "A".repeat(70000) + "\x1b[\x1b[201~201~B";
  assert.equal(await rawPaste(large), `\x1b[200~${"A".repeat(70000)}B\x1b[201~`, ">65k payload with nested escape stripped without stack overflow");

  // Agent-targeted paste (toAgent) and dropped-file path paste (term.filed) also strip to fixed point
  await page.evaluate(([id, d]) => term.feed(id, d), [id, Buffer.from("\x1b]0;✳ Claude Code\x07").toString("base64")]);
  const ws = await page.evaluate(() => cur.focus.tab.ws);
  await page.evaluate(() => { window.__posts = []; });
  await page.evaluate(([ws]) => toAgent(ws, "review\x1b[\x1b[201~201~ \x9b\x9b201~201~this\nplease"), [ws]);
  assert.deepEqual((await posts(page, "in")).filter(m => m.id === id).map(m => m.d), ["\x1b[200~review this\rplease\x1b[201~"], "toAgent strips nested 7-bit and C1 bracketed-paste escapes cleanly");
  await page.evaluate(() => { window.__posts = []; });
  await page.evaluate(([id]) => term.filed(id, "/tmp/a\x1b[\x1b[201~201~b\x9b201~c"), [id]);
  assert.deepEqual((await posts(page, "in")).filter(m => m.id === id).map(m => m.d), ["\x1b[200~'/tmp/abc' \x1b[201~"], "filed strips nested bracketed-paste escapes from pasted path");
});

test("drop: files over a pane show where they'll land; dropped, each goes for the pane under the pointer (issue 128)", async page => {
  const first = await page.evaluate(() => cur.focus.id); await page.evaluate(() => split(cur.focus));
  const second = await page.evaluate(() => cur.focus.id); assert.notEqual(first, second);
  assert.equal(await drag(page, "dragover", {text: "just text", pane: first}), false, "a text drag is the terminal's own");
  assert.equal(await page.evaluate(() => $("stage").classList.contains("drop")), false);
  assert.equal(await drag(page, "dragover", {files: ["a.log", "b.txt"], pane: first}), true);
  const shown = await page.evaluate(() => ({on: $("stage").classList.contains("drop"), text: $("drop").textContent, n: $("drop").querySelector(".n")?.textContent}));
  assert.ok(shown.on); assert.match(shown.text, /Drop to send to devbox/); assert.match(shown.text, /\/tmp\/greenlight\//); assert.equal(shown.n, "2 files");
  await page.waitForFunction(() => !$("stage").classList.contains("drop"));  // dragging away clears it
  assert.equal(await drag(page, "drop", {files: ["a.log", "b.txt"], pane: first}), true);
  const fs = await filePosts(page, 2);
  assert.deepEqual(fs.map(f => [f.id, f.name, Buffer.from(f.data, "base64").toString()]), [[first, "a.log", "x"], [first, "b.txt", "x"]], "the pane it fell on, not the focused one");
  await page.evaluate(([id]) => term.filed(id, "/tmp/greenlight-1000/9f-a.log"), [first]);
  assert.equal((await ins(page, first)).pop(), "'/tmp/greenlight-1000/9f-a.log' ");
  assert.equal((await toastText(page)).b, "File sent to devbox");
  await drag(page, "drop", {files: Array.from({length: 12}, (_, i) => `f${i}`), sel: "#drop"});
  await filePosts(page, 12); await page.waitForTimeout(150);
  const more = (await posts(page, "file")).slice(2);
  assert.equal(more.length, 10, "ten at most"); assert.ok(more.every(f => f.id === second), "off any pane: the focused one");
}, "?host=devbox");

test("⌘⇧P: the repo's .greenlight.json commands; a shell one runs in a new tab, an agent one is pasted into its agent, not sent (issue 128)", async page => {
  const cfg = {commands: [{name: "Run tests", run: "make test"}, {name: "Ask for review", run: "review this\nplease\x1b[201~\x07", agent: true},
    {name: 5, run: "x"}, {name: "", run: "y"}, {name: "Empty", run: ""}, null, {name: "No run"}]};
  await page.evaluate(t => term.workspaces(t), {trees: TREES.trees.map(w => w.name === "widgets" ? {...w, cfg} : w)});
  await page.evaluate(() => openWs("/w/fix-login"));
  await page.keyboard.press("Meta+Shift+p");
  assert.equal(await page.evaluate(() => !$("pal").hidden && pal.act), true, "it opens on the actions");
  assert.equal(await page.evaluate(async () => { cur.focus.t.focus(); await new Promise(r => setTimeout(r, 30)); return document.activeElement.id }), "pq", "a terminal's late self-focus doesn't take your keys from the palette");
  const cmds = await page.evaluate(() => pal.items.filter(x => x.where === "Commands").map(x => [x.main, x.sub, x.side]));
  assert.deepEqual(cmds, [["Run tests", "make test", "Run in new tab"], ["Ask for review", "review this\nplease\x1b[201~\x07", "Paste into Claude"]], "only well-formed entries");
  assert.match(await page.textContent("#pres .gh.g-act:has-text('Commands')"), /from widgets\/\.greenlight\.json/, "the group says where they came from");
  const before = (await posts(page, "open")).length;
  await page.fill("#pq", "run tests"); await page.keyboard.press("Enter");
  const o = (await posts(page, "open")).slice(before);
  assert.equal(o.length, 1); assert.equal(o[0].ws, "/w/fix-login", "a new tab in the workspace you're in");
  assert.deepEqual(await ins(page, o[0].id), ["make test\r"]);
  await page.keyboard.press("Meta+Shift+p"); await page.fill("#pq", "ask for review"); await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "copy")).pop(), {cmd: "copy", text: "review this\nplease\x1b[201~\x07"}, "no agent open: the clipboard");
  assert.equal((await toastText(page)).b, "No Claude open in fix-login: copied it instead");
  const agent = await page.evaluate(() => cur.focus.id);
  await page.evaluate(([id, d]) => term.feed(id, d), [agent, Buffer.from("\x1b]0;✳ Claude Code\x07").toString("base64")]);
  await page.evaluate(() => newTab()); const other = await page.evaluate(() => cur.focus.id);
  await page.keyboard.press("Meta+Shift+p"); await page.fill("#pq", "ask for review"); await page.keyboard.press("Enter");
  assert.deepEqual((await ins(page, agent)).pop(), "review this\rplease", "into Claude's pane, one block, no ↵ at the end, no escapes");
  assert.equal(await page.evaluate(() => cur.focus.id), agent, "and you're taken to it"); assert.ok(!(await ins(page, other)).length);
  await page.evaluate(() => openWs("/w/sidebar")); await page.keyboard.press("Meta+Shift+p");
  assert.deepEqual(await page.evaluate(() => pal.items.filter(x => x.where === "Commands")), [], "another repo's workspace: none of these");
});

test("Open in editor: the palette, the workspace card and Diff each ask the app to open the workspace, named after its editor (issue 128)", async page => {
  await page.keyboard.press("Meta+Shift+p");
  assert.deepEqual(await page.evaluate(() => pal.items.filter(x => /^Open in/.test(x.main))), [], "a plain shell's tab has no workspace to open");
  await page.keyboard.press("Escape");
  await page.evaluate(() => openWs("/w/fix-login")); await page.keyboard.press("Meta+Shift+p");
  await page.fill("#pq", "open in"); assert.equal(await page.evaluate(() => pal.items[0]?.main), "Open in Zed");
  await page.keyboard.press("Enter");
  assert.deepEqual((await posts(page, "edit")).pop(), {cmd: "edit", ws: "/w/fix-login"});
  await page.locator(".ws", {hasText: "sidebar"}).first().click({button: "right"}); await page.waitForSelector("#card:not([hidden])");
  await page.click("#card button:has-text('Zed')");
  assert.deepEqual((await posts(page, "edit")).pop(), {cmd: "edit", ws: "/w/sidebar"});
  await page.evaluate(() => { diffs.add("/w/review"); diffShow({op: "diff", path: "/w/review", mode: "branch", base: "origin/main", files: [["a.py", "1", "0"]], status: ["M"], patch: "diff --git a/a.py b/a.py\n@@ -1 +1 @@\n+x = 1\n"}) });
  await page.click("#dlg button:has-text('Open in Zed')");
  assert.deepEqual((await posts(page, "edit")).pop(), {cmd: "edit", ws: "/w/review"});
  assert.equal((await posts(page, "edit")).length, 3);
  await page.evaluate(() => { document.getElementById("dlg").hidden = true; term.editor("VS Code") }); await page.keyboard.press("Meta+Shift+p"); await page.fill("#pq", "open in");
  assert.equal(await page.evaluate(() => pal.items[0]?.main), "Open in VS Code", "a new pick in Settings renames it at once");
}, "?editor=Zed");

test("issue 236: spinner titles and refreshes keep tab close button & basement workspace nodes stable so hover doesn't flicker and clicks switch workspaces", async page => {
  await page.evaluate(t => term.workspaces(t), TREES);
  await page.evaluate(() => { if (document.body.classList.contains("noside")) toggleSide(true); openWs("/w/fix-login") });
  const id = await page.evaluate(() => cur.focus.id);
  const feed = s => page.evaluate(([i, d]) => term.feed(i, d), [id, Buffer.from(s).toString("base64")]);
  await feed("\x1b]0;⠋ Working on fix\x07");
  // The spinner makes the pane "work" on its next scan (up to 500 ms on), and after WORK_DWELL that render adds the Working section above the rows.
  // Let it land first: on a loaded CI runner it landed mid-test and moved the hovered row out from under the pointer.
  await page.waitForFunction(i => panes.get(i)?.st === "work" && panes.get(i)?.workShow !== false, id);
  // Pin references to the active tab's close button and another workspace's sidebar row.
  await page.evaluate(() => {
    window.__x = document.querySelector("#tabs .tab.on .x");
    window.__ws = [...document.querySelectorAll("#tree .ws")].find(e => e.dataset.k === "w/w/sidebar");
  });
  await page.hover("#tabs .tab.on .x");
  for (const ch of ["⠙", "⠹", "⠸", "⠼", "⠴"]) await feed(`\x1b]0;${ch} Working on fix\x07`);
  await page.evaluate(t => { render(); term.workspaces(t) }, TREES);
  const sameAfter = await page.evaluate(() => ({
    xSame: document.querySelector("#tabs .tab.on .x") === window.__x && window.__x.isConnected,
    xHover: window.__x.matches(":hover"),
    wsSame: [...document.querySelectorAll("#tree .ws")].find(e => e.dataset.k === "w/w/sidebar") === window.__ws && window.__ws.isConnected,
  }));
  assert.equal(sameAfter.xSame, true, "tab close button DOM node was replaced across spinner/refresh (causes hover flicker)");
  assert.equal(sameAfter.xHover, true, "tab close button lost :hover across spinner/refresh");
  assert.equal(sameAfter.wsSame, true, "basement workspace row DOM node was replaced across spinner/refresh");

  // Hovering and clicking a workspace row in the Basement must switch even if renders/spinners fire between mousedown and mouseup.
  const box = await page.locator('#tree .ws[data-k="w/w/sidebar"]').boundingBox();
  assert.ok(box, "sidebar workspace row should be visible");
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  assert.equal(await page.evaluate(() => window.__ws.matches(":hover")), true, "workspace row should be hovered");
  await page.mouse.down();
  await feed("\x1b]0;⠦ Working on fix\x07");
  await page.evaluate(t => { render(); term.workspaces(t) }, TREES);
  assert.equal(await page.evaluate(() => window.__ws.isConnected && window.__ws.matches(":hover")), true, "workspace row stayed connected and hovered mid-click");
  await page.mouse.up();
  assert.equal(await page.evaluate(() => curWs), "/w/sidebar", "clicking workspace in Basement must switch even when render() fires mid-click");

  // Clicking the idle main host chip (ws === "") must open a shell on "" instead of matching the current tab via "".includes("").
  await page.evaluate(() => { wsTabs("").forEach(closeTab) });
  await page.click('#tree .hchip[data-k="h"]');
  assert.equal(await page.evaluate(() => curWs), "", "clicking idle main host chip must switch to main host");
});

test("stuck stage in Basement escalates smart button to Inspect workspace, with Retry & Reset in menu and attempt recording", async page => {
  const stuckTrees = {
    trees: TREES.trees.map(w => w.path === "/w/fix-login" ? {
      ...w,
      agent: "none",
      state: "needs",
      step: "ci_green",
      owner: "agent",
      advice: "A prior attempt failed without moving this stage.",
      mr: {ref: "!42", state: "opened", pipeline: "failed", target_branch: "main"},
      moves: [{kind: "ci", repo: "widgets", prompt: "Fix CI\n\nPrior attempt failed on this stage.", jobs: ["unit"]}],
      attempts: {count: 1, same_sha: 1, stuck: true, step: "ci_green", reason: "Failed on this commit", last: {ts: 1700000000, agent: "claude", source: "basement", kind: "ci"}},
    } : w),
  };
  await page.evaluate(t => term.workspaces(t), stuckTrees);
  await page.locator(".ws", {hasText: "fix-login"}).first().click({button: "right"});
  await page.waitForSelector("#card:not([hidden]) .rv.stuck");
  assert.equal(await page.textContent("#card .rv.stuck .go b"), "Inspect workspace");
  assert.match(await page.textContent("#card .rv.stuck .go small"), /Fix CI · Failed on this commit/);
  // Clicking Inspect workspace opens/focuses the workspace tab
  await page.click("#card .rv.stuck .go");
  assert.equal(await page.evaluate(() => cur.ws), "/w/fix-login");
  // Menu has Retry Fix CI anyway (which records attempt) and Reset attempts
  await page.locator(".ws", {hasText: "fix-login"}).first().click({button: "right"});
  await page.waitForSelector("#card:not([hidden]) .rv.stuck .mn");
  await page.click("#card .rv.stuck .mn");
  await page.waitForSelector("#menu:not([hidden])");
  assert.match(await page.textContent("#menu"), /Retry Fix CI anyway/);
  assert.match(await page.textContent("#menu"), /Reset attempts/);
  await page.click("#menu button:has-text('Retry Fix CI anyway')");
  const att = (await posts(page, "tree")).filter(m => m.op === "attempt").pop();
  assert.ok(att, "retrying records attempt via tree attempt");
  assert.equal(att.path, "/w/fix-login");
  assert.equal(JSON.parse(att.text).kind, "ci");
  // Reset attempts posts tree reset-attempts
  await page.locator(".ws", {hasText: "fix-login"}).first().click({button: "right"});
  await page.waitForSelector("#card:not([hidden]) .rv.stuck .mn");
  await page.click("#card .rv.stuck .mn");
  await page.click("#menu button:has-text('Reset attempts')");
  const rst = (await posts(page, "tree")).filter(m => m.op === "reset-attempts").pop();
  assert.ok(rst, "Reset attempts sends tree reset-attempts");
  assert.equal(rst.path, "/w/fix-login");
});

test("term.ws with sessionId opens in the workspace and types the session connect command + Return (new terminal window launch)", async page => {
  const sid = "0eb62452-d4f6-4e8d-a381-64ec2d0e3137";
  const cases = [
    [{harness: "claude", sessionId: sid}, `claude --resume ${sid}\r`],
    [{harness: "claude", sessionId: sid, bin: "/opt/bin/claude"}, `/opt/bin/claude --resume ${sid}\r`],
    [{harness: "claude", sessionId: sid, bin: "/opt/bin/claude", home: "/h/.claude-two"}, `env CLAUDE_CONFIG_DIR=/h/.claude-two /opt/bin/claude --resume ${sid}\r`],
    [{harness: "codex", sessionId: sid, home: "/h/café"}, `[ -n "$TMUX" ] && tmux set-environment CODEX_HOME /h/café; env CODEX_HOME=/h/café codex resume ${sid}; [ -n "$TMUX" ] && tmux set-environment -u CODEX_HOME\r`],
    [{harness: "codex", sessionId: sid, home: "~"}, `[ -n "$TMUX" ] && tmux set-environment CODEX_HOME ''; env CODEX_HOME= codex resume ${sid}; [ -n "$TMUX" ] && tmux set-environment -u CODEX_HOME\r`],
    [{harness: "claude", sessionId: sid, home: "~"}, `env CLAUDE_CONFIG_DIR= claude --resume ${sid}\r`],
    [{harness: "codex", sessionId: sid, home: "/h/.codex-two"}, `[ -n "$TMUX" ] && tmux set-environment CODEX_HOME /h/.codex-two; env CODEX_HOME=/h/.codex-two codex resume ${sid}; [ -n "$TMUX" ] && tmux set-environment -u CODEX_HOME\r`],
    [{harness: "codex", sessionId: sid}, `codex resume ${sid}\r`],
    [{harness: "agy", sessionId: sid}, `agy --resume ${sid}\r`],
    [{harness: "opencode", sessionId: "ses_123"}, "opencode -s ses_123\r"],
    [{harness: "gemini", sessionId: sid}, `gemini --resume ${sid}\r`],
    [{harness: "pi", sessionId: sid}, `pi --session ${sid}\r`],
  ];
  for (const [resume, wantCmd] of cases) {
    const before = (await posts(page, "open")).length;
    await page.evaluate(([r]) => term.ws("/w/fix-login", r), [resume]);
    const opened = (await posts(page, "open")).slice(before);
    assert.equal(opened.length, 1, `expected one new pane for ${resume.harness}`);
    assert.equal(opened[0].ws, "/w/fix-login", "pane must open in the requested workspace");
    assert.deepEqual(await ins(page, opened[0].id), [wantCmd], `typed command mismatch for ${resume.harness}`);
  }
  // Unsafe or non-ASCII sessionId on a fresh workspace must never fall through to --continue or type the bad ID
  const beforeBad = (await posts(page, "in")).length;
  await page.evaluate(() => term.ws("/w/sidebar", {harness: "claude", sessionId: "id; touch /tmp/pwn"}));
  await page.evaluate(() => term.ws("/w/review", {harness: "claude", sessionId: "aé"}));
  // a login directory the page can't type: nothing runs, under that login or another
  await page.evaluate(id => term.ws("/w/sidebar", {harness: "claude", sessionId: id, home: "/h/my dir; id"}), sid);
  await page.evaluate(() => term.ws("/w/sidebar", {harness: "claude", home: "/h/$(id)"}));
  const typedBad = (await posts(page, "in")).slice(beforeBad).map(m => m.d).join("");
  assert.equal(typedBad, "", "invalid sessionId must not fall through to --continue or type anything: " + typedBad);
  const opens = (await posts(page, "open")).length;
  await page.evaluate(() => term.ws("/w/sidebar", {harness: "claude", home: "/h/.claude-two"}));
  const cont = (await posts(page, "open")).slice(opens);
  assert.deepEqual(await ins(page, cont[0].id), ['env CLAUDE_CONFIG_DIR=/h/.claude-two claude --continue\r'], "continuing also stays in the session's login");
  // Pre-restore pendingWs path (as App.swift openSessionWindow sends term.ws before term.restore(null))
  const prePage = await page.context().browser().newPage();
  await prePage.addInitScript(() => {
    window.__posts = [];
    window.webkit = {messageHandlers: {term: {postMessage: m => window.__posts.push(m)}}};
  });
  try {
    await prePage.goto("file://" + path.join(dir, "terminal.html?main=0&side=0"));
    await prePage.waitForFunction(() => window.__posts.some(m => m.cmd === "ready"));
    await prePage.evaluate(([id]) => { term.ws("/w/fix-login", {harness: "codex", sessionId: id}); term.restore(null) }, [sid]);
    const opened = await prePage.evaluate(() => window.__posts.filter(m => m.cmd === "open"));
    assert.equal(opened.length, 1, "pre-restore session window opens exactly one pane (no extra blank shell)");
    assert.equal(opened[0].ws, "/w/fix-login");
    assert.deepEqual(await prePage.evaluate(id => window.__posts.filter(m => m.cmd === "in" && m.id === id).map(m => m.d), opened[0].id), [`codex resume ${sid}\r`]);
  } finally { await prePage.close() }
});

test("newTab fits the pane once at its final geometry before posting open", async page => {
  const res = await page.evaluate(() => {
    const orig = GhosttyWeb.FitAddon.prototype.fit;
    let fits = 0;
    GhosttyWeb.FitAddon.prototype.fit = function(...a){ fits++; return orig.apply(this, a) };
    try {
      const before = window.__posts.filter(m => m.cmd === "open").length;
      newTab("/w/fix-login");
      const open = window.__posts.filter(m => m.cmd === "open").slice(before);
      return {fits, open, activeHidden: cur.r.hidden, othersHidden: tabs.filter(t => t !== cur).every(t => t.r.hidden)};
    } finally { GhosttyWeb.FitAddon.prototype.fit = orig }
  });
  assert.equal(res.fits, 1, "mount fits once without a redundant second fit in show()");
  assert.equal(res.open.length, 1);
  assert.ok(res.open[0].cols > 20 && res.open[0].rows > 5, "fitted at real viewport dimensions");
  assert.equal(res.activeHidden, false);
  assert.equal(res.othersHidden, true);
});

test("a new terminal never paints a closed pane's cells, even before its first PTY bytes", async page => {
  const result = await page.evaluate(() => {
    const ctx = CanvasRenderingContext2D.prototype, draw = ctx.fillText;
    const seen = [];
    for (let i = 0; i < 3; i++) {
      newTab();
      const t = cur.focus.t;
      t.write("\x1b[2J\x1b[H" + "previous session\r\n".repeat(t.rows - 1));
      t.renderer.render(t.wasmTerm, true);
      closeTab();
      let ink = 0, fresh, pending;
      ctx.fillText = function(...args) { ink++; return draw.apply(this, args) };
      try {
        $("newtab").click();
        fresh = cur.focus.t;
        pending = fresh.wasmTerm.needsFullRedraw();  // open went out before decoding the fitted grid
        fresh.renderer.render(fresh.wasmTerm);
      } finally { ctx.fillText = draw }
      const cells = fresh.wasmTerm.getViewport().filter(c => c.codepoint > 32).length;
      term.feed(cur.focus.id, btoa("ready"));
      seen.push([pending, ink, cells, fresh.getScrollbackLength(), fresh.buffer.active.getLine(0).translateToString(true)]);
      closeTab();
    }
    return seen;
  });
  for (const opened of result) assert.deepEqual(opened, [true, 0, 0, 0, "ready"]);
});

test("closing a tab releases its document mouse listeners and their terminal buffers", async page => {
  const left = await page.evaluate(() => {
    const listeners = new Map(), add = document.addEventListener, remove = document.removeEventListener;
    document.addEventListener = function(type, fn, ...args) {
      if (type.startsWith("mouse")) listeners.set(fn, type);
      return add.call(this, type, fn, ...args);
    };
    document.removeEventListener = function(type, fn, ...args) {
      if (listeners.get(fn) === type) listeners.delete(fn);
      return remove.call(this, type, fn, ...args);
    };
    try { newTab(); closeTab() }
    finally { document.addEventListener = add; document.removeEventListener = remove }
    return [...listeners.values()];
  });
  assert.deepEqual(left, []);
});

test("the standby follows the focused session within a workspace, including splits and folder changes", async page => {
  const hint = async () => {
    await page.waitForFunction(() => __posts.filter(m => m.cmd === "focusWs").at(-1)?.session === cur.focus.session, null, {timeout: 2000});
    return (await posts(page, "focusWs")).at(-1);
  };
  await page.evaluate(() => newTab("@local"));
  const first = await hint();
  assert.match(first.nextSession || "", /^mc-/, "focusWs carries pre-assigned nextSession");
  await page.click("#newtab");
  const second = await hint();
  assert.equal(second.ws, first.ws);
  assert.equal(second.session, first.nextSession, "new plain tab claims the pre-announced nextSession");
  assert.notEqual(second.session, first.session);
  assert.match(second.nextSession || "", /^mc-/);
  assert.notEqual(second.nextSession, first.nextSession, "nextSession rotates after being claimed");
  const openMsgs = await posts(page, "open");
  const secondOpen = openMsgs.find(m => m.session === second.session);
  assert.equal(secondOpen?.nextSession, second.nextSession, "open message carries rotated nextSession for replenishment");
  await page.evaluate(() => split(cur.focus, false));
  const splitHint = await hint();
  assert.equal(splitHint.session, second.nextSession, "split pane claims the pre-announced nextSession");
  assert.notEqual(splitHint.session, second.session);
  await page.evaluate(() => focusPane(cur._panes[0]));
  assert.equal((await hint()).session, second.session);
  await page.evaluate(() => { __posts.length = 0; cur.focus.t.input("cd ..\r", true) });
  assert.equal((await hint()).session, second.session, "shells without OSC 7 refresh on Enter");
  await page.evaluate(() => {
    __posts.length = 0;
    term.feed(cur.focus.id, btoa("\x1b]7;file://localhost/untrusted/folder\x07"));
  });
  const moved = await hint();
  assert.equal(moved.ws, "@local");
  assert.ok(!JSON.stringify(moved).includes("/untrusted"), "tmux resolves the folder from the session");
  await page.evaluate(() => newTab("@local", "echo " + "x".repeat(1020)));
  const runOpen = (await posts(page, "open")).at(-1);
  assert.ok(runOpen?.run && runOpen.run.length > 1000, "long command sets open.run");
  assert.notEqual(runOpen?.session, splitHint.nextSession, "run command does not consume nextSession");
  assert.equal(runOpen?.nextSession, splitHint.nextSession, "run command preserves nextSession for next plain tab");
});

test("show() debounces focusWs hints and avoids standby thrash on synchronous background tab bounce", async page => {
  await page.evaluate(() => { newTab("/w/fix-login") });
  await page.waitForFunction(() => window.__posts.some(m => m.cmd === "focusWs" && m.ws === "/w/fix-login"), null, {timeout: 2000});
  const countBefore = await page.evaluate(() => window.__posts.filter(m => m.cmd === "focusWs").length);
  // Mirror autoRun(): open a background tab on another workspace and immediately restore the current tab
  await page.evaluate(() => { const was = cur; newTab("/w/sidebar"); show(was) });
  await page.waitForTimeout(120);
  const countAfter = await page.evaluate(() => window.__posts.filter(m => m.cmd === "focusWs").length);
  assert.equal(countAfter, countBefore, "synchronous A -> B -> A bounce must not thrash focusWs");
  await page.evaluate(() => { newTab("/w/sidebar") });
  await page.waitForFunction(() => window.__posts.filter(m => m.cmd === "focusWs").pop()?.ws === "/w/sidebar", null, {timeout: 2000});
});

test("narrow pane controls fit beside the sidebar and App Preview", async page => {
  await page.evaluate(() => { window.__rz = new Promise(r => addEventListener("resize", () => setTimeout(r, 61), {once: true})) });
  await page.setViewportSize({width: 801, height: 520});
  await page.evaluate(() => window.__rz);
  await page.click("#tools [aria-label='Split right']");
  await page.click("#tools [aria-label='Split right']");
  await page.click("#pvbtn");
  assert.ok(await page.isVisible("#side") && await page.isVisible("#preview"));
  const panes = page.locator(".root:not([hidden]) .pane");
  assert.equal(await panes.count(), 3);
  for (const pane of await panes.all()) {
    await pane.hover();
    const box = await pane.boundingBox();
    for (const name of ["Split right", "Split down", "Close pane"]) {
      const button = pane.getByRole("button", {name, exact: true});
      const b = await button.boundingBox();
      assert.ok(b && b.x >= box.x && b.x + b.width <= box.x + box.width, name + " clipped in " + box.width + "px");
      await button.click({trial: true, timeout: 2000});
    }
  }
  await panes.nth(1).hover();
  await panes.nth(1).getByRole("button", {name: "Split down"}).click();
  assert.equal(await panes.count(), 4);
  await panes.nth(2).getByRole("button", {name: "Close pane"}).click();
  assert.equal(await panes.count(), 3);
});

test("Basement Apple preview drawer opens via toolbar button and ⌘⇧I, runs actions, and renders screenshots", async page => {
  await page.evaluate(() => { newTab("/w/fix-login") });
  await page.click("#pvbtn");
  assert.equal(await page.$eval("#preview", e => e.hidden), false, "preview drawer opened");
  const reqs = await posts(page, "tree");
  assert.ok(reqs.some(m => m.op === "preview" && m.path === "/w/fix-login"), "requested preview status for active workspace");
  const tinyPng = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII=";
  await page.evaluate(uri => term.tree({
    op: "preview", ok: true, path: "/w/fix-login", platform: "ios", scheme: "PulseApp", device: "iPhone 16",
    sim_udid: "SIM-12345678", shots: [{label: "home-dark", data_uri: uri}], crashes: [{signal: "SIGABRT"}]
  }), tinyPng);
  assert.match(await page.textContent("#preview"), /PulseApp/);
  assert.match(await page.textContent("#preview"), /SIGABRT/);
  assert.equal(await page.$$eval("#preview .pvshot img", imgs => imgs.length), 1);
  const beforeArtifact = (await posts(page, "tree")).filter(m => m.op === "preview").length;
  await page.evaluate(() => term.workspaces({...window.__T, pane_events: [{op: "preview", path: "/w/other-ws"}]}));
  assert.equal((await posts(page, "tree")).filter(m => m.op === "preview").length, beforeArtifact,
    "another workspace's artifact cannot refresh this preview");
  await page.evaluate(() => term.workspaces({...window.__T, pane_events: [{op: "preview", path: "/w/fix-login"}]}));
  const artifactRequests = (await posts(page, "tree")).filter(m => m.op === "preview");
  assert.equal(artifactRequests.length, beforeArtifact + 1,
    `artifact event refreshes the open workspace preview (${artifactRequests.length} vs ${beforeArtifact + 1})`);
  assert.equal(JSON.parse(artifactRequests.at(-1).text).action, "status");
  await page.evaluate(() => term.workspaces({...window.__T, pane_events: [
    {op: "preview", path: "/w/fix-login"}, {op: "preview", path: "/w/fix-login"}]}));
  assert.equal((await posts(page, "tree")).filter(m => m.op === "preview").length, beforeArtifact + 1,
    "an edit burst waits for the in-flight preview");
  await page.evaluate(uri => term.tree({op: "preview", ok: true, path: "/w/fix-login", platform: "ios", scheme: "PulseApp",
    shots: [{label: "new-artifact", data_uri: uri}]}), tinyPng);
  assert.match(await page.textContent("#preview"), /new-artifact/, "fresh preview response appears in the drawer");
  assert.equal((await posts(page, "tree")).filter(m => m.op === "preview").length, beforeArtifact + 2,
    "the burst schedules one final refresh");
  await page.evaluate(uri => term.tree({op: "preview", ok: true, path: "/w/fix-login", platform: "ios", scheme: "PulseApp",
    shots: [{label: "new-artifact", data_uri: uri}]}), tinyPng);
  await page.click("#preview .pva button:has-text('Capture')");
  assert.equal(await page.$eval("#preview .pva button", b => b.disabled), true, "action buttons disable while preview request is in flight");
  const cap = (await posts(page, "tree")).filter(m => m.op === "preview").pop();
  assert.equal(JSON.parse(cap.text).action, "snap");
  // Stale response for another workspace is ignored and does not overwrite the active workspace's preview
  await page.evaluate(() => term.tree({op: "preview", ok: true, path: "/w/other-ws", platform: "macos", scheme: "WrongApp", shots: []}));
  assert.match(await page.textContent("#preview"), /PulseApp/);
  await page.click("#preview .pvh button[aria-label='Close preview']");
  assert.equal(await page.$eval("#preview", e => e.hidden), true, "close button shuts preview drawer");
  const beforeClosed = (await posts(page, "tree")).filter(m => m.op === "preview").length;
  await page.evaluate(() => term.workspaces({...window.__T, pane_events: [{op: "preview", path: "/w/fix-login"}]}));
  assert.equal((await posts(page, "tree")).filter(m => m.op === "preview").length, beforeClosed,
    "closed preview drawer ignores artifact events");
  await page.keyboard.press("Meta+Shift+I");
  assert.equal(await page.$eval("#preview", e => e.hidden), false, "⌘⇧I reopens preview drawer");
  const active = {op:"preview", path:"/w/fix-login", platform:"ios", scheme:"PulseApp",
    run:{id:"12345678", action:"Capture", target:"iPhone 16", host:"sim", revision:"cdefabcd", phase:"Capturing", active:true}};
  await page.evaluate(o => term.tree(o), active);
  assert.ok(await page.getByRole("button", {name:"Capture", exact:true}).isDisabled());
  await page.getByRole("button", {name:"Cancel verification"}).click();
  const cancel = JSON.parse((await posts(page, "tree")).filter(m => m.op === "preview").pop().text);
  assert.equal(cancel.action, "cancel");
  assert.equal(cancel.id, active.run.id);
});

test("preview polling keeps Enter on the selected run and disclosure", async page => {
  await page.evaluate(() => newTab("/w/fix-login"));
  await page.click("#pvbtn");
  const drawer = page.locator("#preview");
  const history = drawer.locator(".pvhistory");
  const old = {id:"11111111a", host:"test", target:"Chromium", action:"Verify routes", phase:"Finished", revision:"working", result:true};
  const selected = {...old, id:"11111111b"};
  const current = {op:"preview", path:"/w/fix-login", platform:"web", history:[old, selected],
    run:{...old, id:"22222222", phase:"Checking routes", active:true, result:false}};
  const message = async () => JSON.parse((await posts(page, "tree")).filter(m => m.op === "preview").pop().text);
  let answered;
  const reply = async (data = {}) => {
    const request = await message();
    answered = request.request;
    await page.evaluate(o => term.tree(o), {...current, ...request, ...data});
  };
  const poll = async (target, data, after = target) => {
    assert.ok(await target.evaluate(e => e === document.activeElement), "focused before poll");
    await page.waitForFunction(last => JSON.parse(window.__posts.filter(m => m.op === "preview").pop().text).request > last, answered);
    assert.equal((await message()).action, "status");
    await reply(data);
    assert.ok(await after.evaluate(e => e === document.activeElement), "still focused after poll");
  };
  await reply();
  const summary = history.locator("summary");
  await summary.focus();
  await page.keyboard.press("Enter");
  await poll(summary);
  for (const [label, action, tabs] of [["View evidence", "result", 4], ["View log", "log", 3]]) {
    const target = history.getByRole("button", {name:label}).last();
    await summary.focus();
    if (ENGINE === "webkit") await target.focus(); // macOS Tab skips buttons
    else for (let i = 0; i < tabs; i++) await page.keyboard.press("Tab");
    if (action === "log") {
      // Scroll away from the focused row to read the previous result.
      await drawer.locator(".pvb").evaluate(e => { e.scrollTop = 0 });
      assert.ok(await target.evaluate(e => e.getBoundingClientRect().top > innerHeight));
    }
    await poll(target);
    if (action === "log") assert.equal(await drawer.locator(".pvb").evaluate(e => e.scrollTop), 0);
    await page.keyboard.press("Enter");
    const request = await message();
    assert.equal(request.action, action);
    assert.equal(request.id, selected.id);
    await reply({detail_id:selected.id, detail:"Output\n".repeat(80), report:action === "result" ? "Report" : null});
    if (action === "result") {
      const details = drawer.locator(".pvreport summary");
      await details.focus();
      await page.keyboard.press("Enter");
      await poll(details);
      await page.keyboard.press("Enter");
      assert.ok(await drawer.getByText("Report", {exact:true}).isHidden());
    }
  }

  // A second window starts a new run before the next poll.
  await summary.click();
  const log = drawer.getByRole("button", {name:"View log"}).first();
  await log.focus();
  const body = drawer.locator(".pvb");
  await body.evaluate(e => { e.scrollTop = e.scrollHeight });
  const reading = await body.evaluate(e => e.scrollTop);
  assert.ok(reading > 0);
  const replacement = {...current.run, id:"44444444"};
  await poll(log, {run:replacement, history:[{...current.run, active:false}, old, selected]},
    history.getByRole("button", {name:"View log"}).first());
  assert.equal(await body.evaluate(e => e.scrollTop), reading);
  await page.keyboard.press("Enter");
  assert.equal((await message()).action, "log");
  assert.equal((await message()).id, current.run.id);
});

test("preview fits narrow windows and a wide sidebar, and Enter on a run link keeps focus in the drawer", async page => {
  await page.evaluate(() => newTab("/w/fix-login"));
  await page.click("#pvbtn");
  const drawer = page.locator("#preview");
  const run = {id:"33333333", host:"test", target:"Chromium", action:"Verify routes", phase:"Finished", revision:"working",
    revision_verified:false, platform:"web", result:true};
  const state = {op:"preview", path:"/w/fix-login", platform:"web", run, history:[{...run, id:"33333334"}]};
  const message = async () => JSON.parse((await posts(page, "tree")).filter(m => m.op === "preview").pop().text);
  const reply = async (data = {}) => page.evaluate(o => term.tree(o), {...state, ...await message(), ...data});
  await reply();
  await drawer.getByText("Earlier runs").click();
  const clipped = () => drawer.evaluate(box => [...box.querySelectorAll("button, summary")]
    .filter(b => b.getBoundingClientRect().right > innerWidth + 0.5).map(b => b.textContent.trim()));
  await page.setViewportSize({width: 700, height: 700});
  const sdv = await page.locator("#sdv").boundingBox();
  await page.mouse.move(sdv.x + sdv.width / 2, sdv.y + 100);
  await page.mouse.down();
  await page.mouse.move(600, sdv.y + 100, {steps: 5});
  await page.mouse.up();
  assert.ok((await page.locator("#side").boundingBox()).width >= 470, "the sidebar widened to its maximum");
  assert.deepEqual(await clipped(), [], "a wide sidebar never pushes drawer controls off screen");
  for (const width of [420, 480]) {
    await page.setViewportSize({width, height: 700});
    await page.evaluate(() => { $("side").style.width = "" });  // back to the default 264px sidebar
    assert.deepEqual(await clipped(), [], `${width}px window: every drawer control stays on screen`);
  }
  await page.setViewportSize({width: 1200, height: 800});
  assert.ok((await drawer.boundingBox()).width >= 300, "a roomy window keeps the drawer's own width");

  // Run links sit flush with the run they belong to, and a web run names its dev server, not a build.
  const indent = await drawer.locator(".pvb > b").evaluate(b => b.getBoundingClientRect().left - b.parentElement.querySelector(".pvl button").getBoundingClientRect().left);
  assert.equal(Math.round(indent), 0, "View log lines up with the run title");
  assert.match(await drawer.locator(".pvb").textContent(), /served pages may differ/);
  assert.doesNotMatch(await drawer.locator(".pvb").textContent(), /running build/);

  for (const label of ["View log", "View evidence"]) {
    const link = drawer.locator(".pvb > .pvl").getByRole("button", {name: label});
    await link.focus();
    await page.keyboard.press("Enter");
    const request = await message();
    assert.equal(request.id, run.id);
    assert.ok(await drawer.evaluate(e => e.contains(document.activeElement)), `${label}: focus waits in the drawer, not on <body>`);
    await reply({detail_id: run.id, detail: "Output", report: label === "View evidence" ? "Report" : null});
    assert.ok(await link.evaluate(e => e === document.activeElement), `${label}: focus returns to the link once the reply lands`);
  }
});

test("preview scroll and history stay in their workspace", async page => {
  const body = page.locator("#preview .pvb");
  const open = name => page.locator("#tree .ws").filter({hasText:name}).first().click();
  const run = {id:"12345678", action:"Verify routes", revision:"working", phase:"Failed", error:"Long error ".repeat(500)};
  const reply = path => page.evaluate(o => term.tree(o),
    {op:"preview", action:"status", path, platform:"web", run, history:[{...run, id:"87654321"}]});
  await open("fix-login");
  await page.click("#pvbtn");
  await reply("/w/fix-login");
  await open("sidebar");
  await reply("/w/sidebar");
  await body.getByText("Earlier runs").click();
  assert.ok(await body.evaluate(e => e.scrollTop > 0));
  await open("fix-login");
  assert.equal(await body.evaluate(e => e.scrollTop), 0);
  assert.equal(await body.locator(".pvhistory").evaluate(e => e.open), false);
});

test("preview reconciles a late start after reopening and keeps the selected evidence expanded", async page => {
  await page.evaluate(() => newTab("/w/fix-login"));
  await page.click("#pvbtn");
  const drawer = page.locator("#preview");
  const button = name => drawer.getByRole("button", {name, exact:true});
  const message = async () => JSON.parse((await posts(page, "tree")).filter(m => m.op === "preview").pop().text);
  const reply = async (request, data) => page.evaluate(o => term.tree(o),
    {op:"preview", path:"/w/fix-login", platform:"web", ...request, ...data});
  const old = {id:"11111111", host:"test", target:"Chromium", action:"Verify routes", phase:"Finished", revision:"working", active:false, result:true};
  const run = {...old, id:"22222222", phase:"Checking routes", active:true, result:false};
  const current = {run, history:[old, {...old, id:"33333333"}]};
  await reply(await message(), {run:old});
  await button("Verify routes").click();
  const start = await message();
  await button("Close preview").click();
  await page.click("#pvbtn");
  const reopened = await message();
  await reply(reopened, {run:old});
  await reply(start, {run:{...run, phase:"Starting"}});
  const fresh = await message();
  assert.equal(fresh.action, "status");
  assert.ok(fresh.request > reopened.request);
  assert.doesNotMatch(await drawer.textContent(), /Starting/);
  await reply(fresh, current);
  assert.ok(await button("Cancel verification").isEnabled());
  await drawer.getByText("Earlier runs").click();
  await button("View evidence").first().click();
  await reply(await message(), {...current, detail_id:old.id, detail:"Screenshots", report:"First report"});
  await drawer.getByText("Result details").click();
  await page.waitForFunction(() => JSON.parse(window.__posts.filter(m => m.op === "preview").pop().text).action === "status");
  await reply(await message(), current);
  assert.ok(await drawer.getByText("First report").isVisible());
  await button("View evidence").last().click();
  await reply(await message(), {...current, detail_id:"33333333", detail:"Screenshots", report:"Second report"});
  const second = drawer.getByText("Second report");
  assert.equal(await second.count(), 1);
  assert.ok(await second.isHidden());

  // If admission beats the reopened status reply, let that read finish, then reconcile.
  await button("Close preview").click();
  await page.click("#pvbtn");
  await reply(await message(), {platform:"ios", run:old});
  await button("Capture").click();
  const capture = await message();
  await button("Close preview").click();
  await page.click("#pvbtn");
  const pending = await message();
  await reply(capture, {platform:"ios", run});
  assert.deepEqual(await message(), pending);
  await reply(pending, {platform:"ios", run:old});
  const retry = await message();
  assert.equal(retry.action, "status");
  assert.ok(retry.request > pending.request);
  await reply(retry, {platform:"ios", run});
  assert.ok(await button("Cancel verification").isEnabled());

  // A late bridge failure lacks an action. Recheck without replacing the active run.
  await reply({request:capture.request}, {platform:null, error:"offline"});
  assert.ok((await message()).request > retry.request);
  assert.doesNotMatch(await drawer.textContent(), /offline/);
});

test("preview reattaches, ignores late replies and reconciles before retry", async page => {
  await page.evaluate(() => newTab("/w/fix-login"));
  await page.click("#pvbtn");
  const message = async () => JSON.parse((await posts(page, "tree")).filter(m => m.op === "preview").pop().text);
  const reply = async data => page.evaluate(o => term.tree({op:"preview", path:"/w/fix-login", ...o}), data);
  const button = name => page.locator("#preview").getByRole("button", {name, exact:true});
  await reply({platform:"web"});
  await button("Open preview").click();
  assert.equal((await message()).action, "open");
  await reply({platform:"web", action:"open", port:20123});
  assert.equal((await posts(page, "port")).pop().port, 20123);
  await button("Verify routes").click();
  const start = await message();
  assert.equal(start.action, "verify");
  await button("Close preview").click();
  await page.click("#pvbtn");
  const run = {id:"12345678", host:"test", action:"Verify routes", phase:"Checking routes", revision:"working", active:true};
  await reply({platform:"web", run, request:(await message()).request});
  await reply({platform:"web", run:null, request:start.request});
  assert.ok(await button("Verify routes").isDisabled());
  await button("View log").click();
  assert.equal((await message()).id, run.id);
  await reply({platform:"web", run, detail:"Started Chromium"});
  assert.match(await page.textContent("#preview"), /Started Chromium/);
  await button("Cancel verification").click();
  assert.equal((await message()).id, run.id);
  await reply({error:"offline"});
  assert.match(await page.textContent("#preview"), /Status unknown.*Checking routes/s);
  assert.equal(await button("Verify routes").count(), 0);
  await button("Reconnect").click();
  assert.equal((await message()).action, "status");
  await reply({platform:"web", run:{...run, active:false, phase:"Finished", result:true}});
  await button("View evidence").click();
  assert.equal((await message()).action, "result");
  await reply({platform:"web", run:{...run, active:false}, detail:"Four screenshots"});
  assert.match(await page.textContent("#preview"), /Four screenshots/);
  await button("Stop preview").click();
  assert.equal((await message()).action, "stop");
});

test("restore() discards corrupt partial tab trees cleanly without crashing show/render/snap (BUG-UI-4)", async page => {
  const b = page.context().browser();
  // One corrupt split tab (kids missing second child) followed by one valid tab
  const p1 = await boot(b, {
    cur: 0,
    tabs: [
      {ws: "/w/bad", name: "broken", tree: {col: false, kids: [{s: "mc-partial"}, null]}},
      {ws: "/w/fix-login", name: "good", tree: {s: "mc-good"}},
    ],
  });
  try {
    const st = await p1.evaluate(() => ({
      nTabs: tabs.length,
      names: tabs.map(t => t.name),
      stageRoots: document.querySelectorAll("#stage > .root").length,
      hasFocus: !!cur?.focus,
      panesCount: panes.size,
      errs: window.__posts.filter(m => m.cmd === "error" && /restore:/.test(m.text)).length,
      snapOk: JSON.parse(snap()).tabs.length,
    }));
    assert.equal(st.nTabs, 1, "broken tab removed from tabs");
    assert.deepEqual(st.names, ["good"]);
    assert.equal(st.stageRoots, 1, "broken tab DOM removed from #stage");
    assert.equal(st.hasFocus, true);
    assert.equal(st.panesCount, 1, "partial pane disposed");
    assert.equal(st.errs, 1, "restore error posted");
    assert.equal(st.snapOk, 1);
    assert.deepEqual(p1._errs, []);
  } finally { await p1.close() }
  // Layout with ONLY a corrupt tab falls back to a fresh shell instead of crashing
  const p2 = await boot(b, {cur: 0, tabs: [{ws: "/w/bad", tree: {col: true}}]});
  try {
    const ok = await p2.evaluate(() => ({nTabs: tabs.length, hasFocus: !!cur?.focus, snapOk: JSON.parse(snap()).tabs.length}));
    assert.equal(ok.nTabs, 1, "fell back to first shell");
    assert.equal(ok.hasFocus, true);
    assert.equal(ok.snapOk, 1);
    assert.deepEqual(p2._errs, []);
  } finally { await p2.close() }
});

test("dlgClose resolves superseded ask() Promises and runs prior dlgForm onEnd cleanups (BUG-UI-5)", async page => {
  const res = await page.evaluate(async () => {
    const p1 = ask({title: "First", text: "old"});
    let endCount = 0;
    dlgForm("Second", el("div"), "OK", () => true, () => { endCount++ });
    const v1 = await Promise.race([p1, new Promise(r => setTimeout(() => r("HUNG"), 100))]);
    // Opening a third modal triggers Second's onEnd
    const p3 = ask({title: "Third", text: "replaces form"});
    const endAfterAsk = endCount;
    // Open Diff, switch compare mode (same ws keeps ws in diffs), then supersede Diff with ask() (removes ws from diffs)
    diffs.add("/w/fix-login");
    diffShow({op: "diff", path: "/w/fix-login", mode: "branch", base: "main", files: [["a.py", "1", "0"]], status: ["M"], patch: "diff --git a/a.py b/a.py\n@@ -1 +1 @@\n+x\n"});
    const v3 = await Promise.race([p3, new Promise(r => setTimeout(() => r("HUNG"), 100))]);
    const inDiffs1 = diffs.has("/w/fix-login");
    diffShow({op: "diff", path: "/w/fix-login", mode: "head", base: "main", files: [["a.py", "1", "0"]], status: ["M"], patch: "diff --git a/a.py b/a.py\n@@ -1 +1 @@\n+x\n"});
    const inDiffsAfterSwap = diffs.has("/w/fix-login");
    ask({title: "Fourth", text: "supersedes diff", cancel: false});
    const inDiffsAfterReplace = diffs.has("/w/fix-login");
    document.querySelector("#dlg button[type=submit]").click();
    return {v1, endAfterAsk, v3, inDiffs1, inDiffsAfterSwap, inDiffsAfterReplace};
  });
  assert.equal(res.v1, false, "superseded ask() resolves to false instead of hanging");
  assert.equal(res.endAfterAsk, 1, "prior dlgForm onEnd ran when superseded by ask()");
  assert.equal(res.v3, false, "second superseded ask() resolves to false");
  assert.equal(res.inDiffs1, true);
  assert.equal(res.inDiffsAfterSwap, true, "switching diff mode keeps ws in diffs");
  assert.equal(res.inDiffsAfterReplace, false, "superseding Diff runs diffs.delete(ws)");
});

test("workspace card: an armed Merge survives an unchanged poll and expires when its MR, head, target or method changes (#1050)", async page => {
  const poll = (mr = {}, move = {}, row = {}) => page.evaluate(([mr, move, row]) => term.workspaces({trees: [{...row, ade: "cmux", project: "octo/greenlight", forge: "gitlab", name: "mg3", path: "/w/mg3", branch: "mg3",
    main: false, agent: "done", state: "needs", puck: "mg3", mr: {ref: "!42", state: "opened", sha: "aaa111", target_branch: "main", ...mr}, moves: [{kind: "merge", how: "Squash", target: "main", ...move}]}]}), [mr, move, row]);
  const go = () => page.$eval("#card .mg .go b", b => b.textContent), merges = async () => (await posts(page, "tree")).filter(p => p.op === "merge");
  await poll();
  await page.locator(".ws", {hasText: "mg3"}).first().click({button: "right"});
  await page.waitForSelector("#card:not([hidden])");
  for (const [what, mr, move, ref, row] of [["MR", {ref: "!43", sha: "bbb222"}, {}, "!43"], ["head", {sha: "ccc333"}, {}, "!42"],
    ["target", {target_branch: "release"}, {target: "release"}, "!42"], ["method", {}, {how: "Merge"}, "!42"], ["project", {web_url: "https://gl/b/lib/-/merge_requests/42"}, {}, "!42"], ["host", {}, {}, "!42", {_runHost: "other-host"}]]) {
    await poll();
    await page.click("#card .mg .go");
    await poll({title: "reworded"});
    assert.equal(await go(), "Confirm merge !42", "an unchanged target stays armed");
    await poll(mr, move, row);
    assert.equal(await go(), `Merge ${ref}`, `a changed ${what} drops the armed click`);
    await page.click("#card .mg .go");
    assert.deepEqual(await merges(), [], `the next click after a changed ${what} only arms`);
    await page.click("#card .mg .lnk");
  }
  await poll();
  await page.click("#card .mg .go");
  await page.evaluate(() => term.workspaces({trees: []}));
  await poll();
  assert.equal(await go(), "Merge !42", "a workspace gone and back doesn't come back armed");
  await page.click("#card .mg .go"); await page.click("#card .mg .go");
  assert.deepEqual(await merges(), [{cmd: "tree", op: "merge", path: "/w/mg3", text: JSON.stringify({forge: "gitlab", ref: "!42", sha: "aaa111", target: "main", how: "Squash"})}]);
});

test("mergeDone updates only the .mg.st element when multiple .mg landing buttons exist (BUG-UI-8)", async page => {
  await page.evaluate(() => term.workspaces({trees: [{ade: "cmux", project: "octo/greenlight", name: "mg2", path: "/w/mg2", branch: "mg2", main: false, agent: "done", state: "needs", puck: "mg2",
    mr: {ref: "!65", state: "opened"}, moves: [{kind: "merge", how: "Squash", target: "main"}]}]}));
  await page.locator(".ws", {hasText: "mg2"}).first().click({button: "right"});
  await page.waitForSelector("#card:not([hidden])");
  // Inject a non-in-flight .mg element ahead of the real .mg, then trigger merge (making the real one .mg.st)
  await page.evaluate(() => {
    const first = el("div", "mg", el("button", "go", "Other landing action"));
    $("card").querySelector(".mg").before(first);
  });
  await page.locator("#card .mg").nth(1).locator(".go").click();
  await page.locator("#card .mg").nth(1).locator(".go").click();
  assert.equal(await page.locator("#card .mg.st").count(), 1);
  await page.evaluate(() => term.tree({op: "merge", path: "/w/mg2", ok: true, ref: "!65", target: "main", how: "Squash"}));
  assert.equal(await page.locator("#card .mg").first().textContent(), "Other landing action", "first idle .mg left untouched");
  assert.match(await page.locator("#card .mg.ok").textContent(), /Merged !65 into main/);
});

test("tab context menu, split/sidebar drag, nudge() resize, and zoom() clamping (TEST-ADD-11)", async page => {
  // Tab context menu: rename state toggles, split right/down, close
  await page.evaluate(() => { newTab("/w/fix-login"); cur.name = "custom"; render() });
  await page.locator("#tabs .tab.on").click({button: "right"});
  await page.waitForSelector("#menu:not([hidden])");
  const labels1 = await page.$$eval("#menu button", bs => bs.map(b => b.firstChild.textContent));
  assert.ok(labels1.includes("Rename…") && labels1.includes("Name with AI") && labels1.includes("Use the terminal's title") && labels1.includes("Split right") && labels1.includes("Close tab"), labels1.join(", "));
  await page.click("#menu button:text-is('Use the terminal\\'s title')");
  assert.equal(await page.evaluate(() => cur.name === "" && cur.manual === true), true);
  await page.locator("#tabs .tab.on").click({button: "right"});
  await page.click("#menu button:text-is('Name automatically')");
  assert.equal(await page.evaluate(() => cur.manual), false);
  // Split right via context menu, then drag split divider & nudge() keyboard resize
  await page.locator("#tabs .tab.on").click({button: "right"});
  await page.click("#menu button:has-text('Split right')");
  assert.equal(await page.evaluate(() => paneOf(cur).length), 2);
  const dvBox = await page.locator(".root:not([hidden]) .dv").boundingBox();
  await page.mouse.move(dvBox.x + dvBox.width / 2, dvBox.y + dvBox.height / 2);
  await page.mouse.down();
  await page.mouse.move(dvBox.x + 80, dvBox.y + dvBox.height / 2);
  await page.mouse.up();
  const afterDrag = await page.evaluate(() => {
    const s = document.querySelector(".root:not([hidden]) .split");
    return [parseFloat(s.children[0].style.flex), parseFloat(s.children[2].style.flex)];
  });
  assert.ok(afterDrag[0] > afterDrag[1], `split drag widened left pane: ${afterDrag}`);
  await page.evaluate(() => nudge(cur.focus, "ArrowLeft"));
  const afterNudge = await page.evaluate(() => parseFloat(document.querySelector(".root:not([hidden]) .split").children[0].style.flex));
  assert.ok(afterNudge < afterDrag[0], `nudge ArrowLeft shrank left pane: ${afterNudge} vs ${afterDrag[0]}`);
  // Sidebar divider drag clamps between 200 and 520
  const sdv = await page.locator("#sdv").boundingBox();
  await page.mouse.move(sdv.x + sdv.width / 2, sdv.y + 100);
  await page.mouse.down();
  await page.mouse.move(100, sdv.y + 100);
  await page.mouse.up();
  assert.equal(await page.evaluate(() => sideW), 200, "sidebar drag clamps at min 200");
  const sdv2 = await page.locator("#sdv").boundingBox();
  await page.mouse.move(sdv2.x + sdv2.width / 2, sdv2.y + 100);
  await page.mouse.down();
  await page.mouse.move(700, sdv2.y + 100);
  await page.mouse.up();
  assert.equal(await page.evaluate(() => sideW), 520, "sidebar drag clamps at max 520");
  // zoom() clamps font size to [8, 32] and applies to panes
  const z = await page.evaluate(() => {
    zoom(2); const lo = [px, cur.focus.t.options.fontSize, localStorage.getItem("termSize")];
    zoom(99); const hi = [px, cur.focus.t.options.fontSize, localStorage.getItem("termSize")];
    zoom(15); const mid = [px, cur.focus.t.options.fontSize];
    return {lo, hi, mid};
  });
  assert.deepEqual(z.lo, [8, 8, "8"]);
  assert.deepEqual(z.hi, [32, 32, "32"]);
  assert.deepEqual(z.mid, [15, 15]);
});

test("weighted split balancing: 3 panes in a row equalize to equal widths (1:1:1 instead of 50/25/25)", async page => {
  await page.keyboard.press("Meta+d");
  await page.keyboard.press("Meta+d");
  assert.equal(await page.$$eval("#stage .pane", p => p.length), 3);
  await page.keyboard.press("Meta+Control+ArrowLeft");  // a split is already even: move a divider first
  const uneven = await page.$$eval("#stage .pane", ps => ps.map(p => p.getBoundingClientRect().width));
  assert.ok(Math.max(...uneven) - Math.min(...uneven) > 30, `nudged: ${uneven}`);
  await page.keyboard.press("Meta+Control+=");
  await page.waitForTimeout(120);
  const widths = await page.$$eval("#stage .pane", ps => ps.map(p => Math.round(p.getBoundingClientRect().width)));
  assert.ok(Math.abs(widths[0] - widths[1]) <= 4 && Math.abs(widths[1] - widths[2]) <= 4, `expected equal widths, got ${widths}`);
});

test("a split shares its row or column equally, a close shares out what's left, and splits the other way keep their sizes", async page => {
  const sizes = dim => page.evaluate(d => paneOf(cur).map(p => p.box.getBoundingClientRect()[d]), dim);
  const even = async (dim, n, msg) => { const s = await sizes(dim); assert.equal(s.length, n, msg); assert.ok(Math.max(...s) - Math.min(...s) <= 1, `${msg}: ${s}`) };
  await page.keyboard.press("Meta+d"); await even("width", 2, "two side by side");
  await page.keyboard.press("Meta+d"); await even("width", 3, "three side by side");
  await page.evaluate(() => focusPane([...document.querySelectorAll(".root:not([hidden]) .pane")].map(b => paneOf(cur).find(p => p.box === b))[0]));
  await page.keyboard.press("Meta+d"); await even("width", 4, "the first of three split: four side by side");
  await page.evaluate(() => closePane(cur.focus)); await even("width", 3, "one of four closed");
  const st = await lastSave(page), again = await boot(page.context().browser(), st);
  const back = await again.evaluate(() => paneOf(cur).map(p => p.box.getBoundingClientRect().width));
  assert.ok(back.length === 3 && Math.max(...back) - Math.min(...back) <= 1, `restored: ${back}`); await again.close();
  await page.evaluate(() => closePane(cur.focus)); await even("width", 2, "one of three closed");
  // a divider moved by hand, then the row's first pane closed (the outermost split goes): the two left are even, at the top and inside a column
  const closeFirst = async () => {
    await page.keyboard.press("Meta+d"); await page.keyboard.press("Meta+Control+ArrowLeft");
    await page.evaluate(() => { let r = cur.focus.box; while (r.parentElement.matches(".split:not(.col)")) r = r.parentElement; focusPane(r.querySelector(".pane")._p); closePane(cur.focus) });
  };
  await closeFirst(); await even("width", 2, "the first of three closed, a divider moved");
  await page.keyboard.press("Meta+Shift+d"); await page.keyboard.press("Meta+d"); await closeFirst();
  const nested = await page.evaluate(() => [...cur.r.querySelectorAll(".split.col .split .pane")].map(b => b.getBoundingClientRect().width));
  assert.ok(nested.length === 2 && Math.abs(nested[0] - nested[1]) <= 1, `the same in a row inside a column: ${nested}`);
  await page.evaluate(() => { for (const b of [...cur.r.querySelectorAll(".split.col .split .pane")]) closePane(b._p) }); await even("width", 2, "back to two");
  // the row's divider moved by hand: splitting one side down, and closing there again, leaves it where it is
  await page.evaluate(() => nudge(cur.focus, "ArrowLeft"));
  const row = () => page.evaluate(() => [...cur.r.firstElementChild.children].filter(x => !x.matches(".dv")).map(x => Math.round(x.getBoundingClientRect().width)));
  const before = await row(); assert.ok(before[1] - before[0] > 60, `nudged: ${before}`);
  await page.keyboard.press("Meta+Shift+d"); await page.keyboard.press("Meta+Shift+d");
  const hs = await page.evaluate(() => [...cur.focus.box.parentElement.parentElement.querySelectorAll(".pane")].map(b => b.getBoundingClientRect().height));
  assert.ok(hs.length === 3 && Math.max(...hs) - Math.min(...hs) <= 1, `three stacked: ${hs}`);
  assert.deepEqual(await row(), before, "the row keeps its sizes as one side splits down");
  await page.evaluate(() => { closePane(cur.focus); closePane(cur.focus) });
  assert.deepEqual(await row(), before, "and as those panes close");
});

test("a tab dragged onto a pane in a row or column: the lit area is where it lands", async page => {
  for (const down of [false, true]) for (const [i, side] of [[0, 0], [0, 1], [1, 0], [1, 1]]) {
    const at = await page.evaluate(([down, i, side]) => {
      newTab("/w/fix-login", undefined, true); cur.name = "row"; split(cur.focus, down); const row = cur;
      newTab("/w/fix-login"); cur.name = "in"; split(cur.focus, down); show(row); render();  // the tab that goes in is a split itself
      const b = paneOf(row)[i].box.getBoundingClientRect(), t = [...document.querySelectorAll("#tabs .tab")].find(t => t.querySelector(".nm").textContent === "in").getBoundingClientRect(), f = side ? .9 : .1;
      return {from: [t.x + t.width / 2, t.y + t.height / 2], to: [b.x + b.width * (down ? .5 : f), b.y + b.height * (down ? f : .5)]};
    }, [down, i, side]);
    await page.mouse.move(...at.from); await page.mouse.down(); await page.mouse.move(at.from[0], at.from[1] + 10, {steps: 3}); await page.mouse.move(...at.to, {steps: 10});
    const rect = sel => page.evaluate(s => { const rs = (s ? [$(s)] : paneOf(cur).slice(-2).map(p => p.box)).map(e => e.getBoundingClientRect());
      return [Math.min(...rs.map(r => r.left)), Math.min(...rs.map(r => r.top)), Math.max(...rs.map(r => r.right)), Math.max(...rs.map(r => r.bottom))] }, sel);
    const lit = await rect("sph"); await page.mouse.up(); await page.waitForTimeout(150);
    assert.equal(await page.evaluate(() => paneOf(cur).length), 4, "it went in");
    const got = await rect(); assert.ok(lit.every((v, j) => Math.abs(v - got[j]) <= 6), `${down ? "column" : "row"}, pane ${i}, side ${side}: lit ${lit}, landed ${got}`);
  }
});

test("OSC 7501 Program Status Protocol: working, blocked (with kind/msg), done, idle/133;A clearing, and syncPanes", async page => {
  await page.evaluate(() => newTab("/w/fix-login"));
  const p2 = (await posts(page, "open")).pop().id;
  await page.evaluate(() => newTab("/w/sidebar"));  // move focus away so p2 is a background tab
  const msgB64 = Buffer.from("Apply 3 changes?").toString("base64");
  await page.evaluate(([id, s]) => term.feed(id, btoa(s)), [p2, `\x1b]7501;state=working:app=opencode\x1b\\`]);
  assert.ok(await page.locator("#tree .s-work .ws", {hasText: "fix-login"}).count() === 1, "OSC 7501 working shows in Working section");
  await page.evaluate(([id, s]) => term.feed(id, btoa(s)), [p2, `\x1b]7501;state=blocked:kind=permission:app=opencode:msg=${msgB64}\x1b\\`]);
  assert.match(await page.textContent("#tree .s-need"), /fix-login.*Permission/, "blocked kind=permission shows Permission badge");
  assert.match(await page.textContent("#toast"), /Apply 3 changes\?/, "decoded OSC 7501 msg shows in toast");
  // repeated identical blocked status is deduped (does not re-ping)
  const notifyBefore = (await posts(page, "notify")).length;
  await page.evaluate(([id, s]) => term.feed(id, btoa(s)), [p2, `\x1b]7501;state=blocked:kind=permission:app=opencode:msg=${msgB64}\x1b\\`]);
  assert.equal((await posts(page, "notify")).length, notifyBefore, "duplicate blocked status does not re-notify");
  await page.evaluate(([id, s]) => term.feed(id, btoa(s)), [p2, `\x1b]7501;state=working:app=opencode\x1b\\`]);
  await page.evaluate(([id, s]) => term.feed(id, btoa(s)), [p2, `\x1b]7501;state=done:app=opencode\x1b\\`]);
  assert.match(await page.textContent("#tree .s-need"), /Finished/);
  // OSC 133;A clears osc7501 on shell prompt return
  await page.evaluate(([id, s]) => term.feed(id, btoa(s)), [p2, `\x1b]133;A\x07`]);
  assert.equal(await page.evaluate(id => panes.get(id).osc7501, p2), null, "OSC 133;A clears stale osc7501");
  // syncPanes populates custom app osc7501 metadata from backend pane_states
  const p2Sess = await page.evaluate(id => panes.get(id).session, p2);
  await page.evaluate(([t, s]) => term.workspaces({...t, panes: {[s]: {state: "waiting", agent: "terraform", kind: "permission", msg: "Apply plan?"}}}), [TREES, p2Sess]);
  assert.deepEqual(await page.evaluate(id => ({app: panes.get(id).osc7501?.app, kind: panes.get(id).osc7501?.kind}), p2), {app: "terraform", kind: "permission"});
});

test("project filter scopes Needs you, Working, and header waiting badge to in-view projects", async page => {
  const trees = [
    ...TREES.trees,
    {ade: "cmux", project: "acme/other", name: "other-ws", path: "/w/other-ws", branch: "other-ws", main: false, agent: "done", state: "raised"},
    {ade: "cmux", project: "acme/other", name: "other-work", path: "/w/other-work", branch: "other-work", main: false, agent: "working", state: "working"},
  ];
  await page.evaluate(t => {
    term.projects([
      {id: "proj-a", name: "Alpha", repos: ["octo/greenlight", "acme/widgets"], dirs: []},
      {id: "proj-b", name: "Beta", repos: ["acme/other"], dirs: []},
    ]);
    term.workspaces({trees: t});
  }, trees);
  await page.evaluate(() => newTab("/w/other-ws"));
  const pNeed = (await posts(page, "open")).pop().id;
  await page.evaluate(() => newTab("/w/other-work"));
  const pWork = (await posts(page, "open")).pop().id;
  await page.evaluate(() => newTab("/w/fix-login"));
  const pAlpha = (await posts(page, "open")).pop().id;
  await page.evaluate(() => newTab("/w/sidebar"));  // move focus away so other tabs are in background
  await page.evaluate(([a, b]) => {
    term.feed(a, btoa(`\x1b]7501;state=working:app=claude\x1b\\`));
    term.feed(a, btoa(`\x1b]7501;state=done:app=claude\x1b\\`));
    term.feed(b, btoa(`\x1b]7501;state=working:app=claude\x1b\\`));
  }, [pNeed, pWork]);
  assert.equal(await page.locator("#tree .s-need .ws", {hasText: "other-ws"}).count(), 1, "All projects shows other-ws under Needs you");
  assert.equal(await page.locator("#tree .s-work .ws", {hasText: "other-work"}).count(), 1, "All projects shows other-work under Working");
  assert.equal(await page.locator("#shead .wait").isHidden(), false, "header wait badge visible in All projects");
  assert.equal((await page.textContent("#shead .wait")).trim(), "1");
  // Switch to Alpha only: Beta panes disappear from Needs you, Working, and header wait badge
  await page.evaluate(() => term.only(["proj-a"]));
  assert.equal(await page.locator("#tree .s-need").count(), 0, "Needs you hides out-of-project panes");
  assert.equal(await page.locator("#tree .s-work").count(), 0, "Working hides out-of-project panes");
  assert.equal(await page.locator("#shead .wait").isHidden(), true, "header wait badge hides out-of-project bells");
  assert.equal((await page.textContent("#shead .wait")).trim(), "0", "the header's count drops out-of-project bells, as the Dock message did");
  assert.equal((await posts(page, "badge")).length, 0, "the page sends the Dock no count");
  // An Alpha pane finishing appears in Needs you and clicking header wait badge jumps to it, not Beta's
  await page.evaluate(id => {
    term.feed(id, btoa(`\x1b]7501;state=working:app=claude\x1b\\`));
    term.feed(id, btoa(`\x1b]7501;state=done:app=claude\x1b\\`));
  }, pAlpha);
  assert.equal(await page.locator("#tree .s-need .ws", {hasText: "fix-login"}).count(), 1, "in-project pane shows under Needs you");
  assert.equal(await page.locator("#tree .s-need .ws", {hasText: "other-ws"}).count(), 0, "out-of-project pane stays hidden");
  assert.equal((await page.textContent("#shead .wait")).trim(), "1");
  await page.click("#shead .wait");
  assert.equal(await page.evaluate(() => curWs), "/w/fix-login", "header wait badge focuses in-project pane");
  // Switching back to All projects reveals Beta's pending bell and working pane again
  await page.evaluate(() => term.only(null));
  assert.equal(await page.locator("#tree .s-need .ws", {hasText: "other-ws"}).count(), 1, "All projects restores other-ws under Needs you");
  assert.equal(await page.locator("#tree .s-work .ws", {hasText: "other-work"}).count(), 1, "All projects restores other-work under Working");
  assert.equal((await page.textContent("#shead .wait")).trim(), "1");
});

test("OSC 8 hyperlinks and file:line paths show destination preview, require ⌘-click or Open button, and reject HTTP/1.1 false positives", async page => {
  await page.evaluate(() => openWs("/w/fix-login"));
  const id = (await posts(page, "open")).pop().id;
  const seq = `\x1b]8;;https://example.org/docs\x07ReadDocs\x1b]8;;\x07\r\nsrc/app.py:42:5\r\nHTTP/1.1\r\n`;
  await page.evaluate(([id, s]) => term.feed(id, btoa(s)), [id, seq]);
  await page.waitForTimeout(100);
  const r = await page.$eval("#stage .root:not([hidden]) .pane canvas", c => c.getBoundingClientRect().toJSON());
  const {cw, ch} = await page.evaluate(() => { const t = cur.focus.t; return {cw: t.renderer.charWidth, ch: t.renderer.charHeight} });
  // hovering OSC 8 shows destination preview in #lnkDest; plain click does NOT blindly navigate (prevents spoofing)
  await page.mouse.move(r.x + 2 * cw, r.y + ch / 2); await page.waitForTimeout(80);
  assert.equal(await page.textContent("#lnkDest"), "https://example.org/docs");
  await page.mouse.click(r.x + 2 * cw, r.y + ch / 2);
  assert.equal((await posts(page, "url")).length, 0, "plain click on OSC 8 does not open without ⌘");
  await page.keyboard.down("Meta");
  await page.mouse.click(r.x + 2 * cw, r.y + ch / 2);
  await page.keyboard.up("Meta");
  assert.equal((await posts(page, "url")).pop().url, "https://example.org/docs");
  // hover & click file:line:col reference on row 1
  await page.mouse.move(r.x + 3 * cw, r.y + ch * 1.5); await page.waitForTimeout(80);
  assert.match(await page.textContent("#lnkOpen"), /Open in Zed/);
  assert.equal(await page.textContent("#lnkDest"), "src/app.py:42:5");
  await page.click("#lnkOpen");
  const opened = (await posts(page, "openFile")).pop();
  assert.deepEqual({ws: opened.ws, path: opened.path, line: opened.line, col: opened.col}, {ws: "/w/fix-login", path: "src/app.py", line: 42, col: 5});
  // HTTP/1.1 on row 2 is NOT matched as a file link
  await page.mouse.move(r.x + 2 * cw, r.y + ch * 2.5); await page.waitForTimeout(80);
  assert.equal(await page.evaluate(() => $("lnk").hidden || $("lnkDest").textContent !== "HTTP/1.1"), true, "HTTP/1.1 not treated as file link");
}, "?editor=Zed");

test("OSC 8 file://<hostname>/path hyperlinks work across standard tool output and reject unsafe file URIs", async page => {
  await page.evaluate(() => openWs("/w/fix-login"));
  const id = (await posts(page, "open")).pop().id;
  // Direct unit checks on parseFileTarget for valid RFC 8089 hostnames and unsafe inputs
  const parsed = await page.evaluate(() => ({
    localEmpty: parseFileTarget("file:///srv/gl/README.md"),
    localhost: parseFileTarget("file://localhost/srv/gl/README.md"),
    hostname: parseFileTarget("file://workbox.local/srv/gl/README.md"),
    shortHost: parseFileTarget("file://devbox/srv/gl/my%20file.py:42:5"),
    encodedHash: parseFileTarget("file://workbox.local/srv/gl/fix-%231.md"),
    encodedColon: parseFileTarget("file://devbox/srv/report%3A42"),
    encodedParen: parseFileTarget("file://devbox/srv/report%29"),
    proseDot: parseFileTarget("file://workbox.local/srv/gl/README.md.", true),
    proseLineDot: parseFileTarget("file://workbox.local/srv/gl/foo.py:42:5.", true),
    fragment: parseFileTarget("file://workbox.local/srv/gl/README.md#L10"),
    trailingDotHost: parseFileTarget("file://workbox.local./srv/gl/README.md"),
    rejected: [
      parseFileTarget("file://workbox.local/srv/gl/../etc/passwd"),
      parseFileTarget("file://workbox.local/srv/gl/%2e%2e/etc/passwd"),
      parseFileTarget("file://workbox.local/srv/gl/..:10"),
      parseFileTarget("file://localhost/srv/gl/..", true),
      parseFileTarget("file://localhost/srv/gl/..;", true),
      parseFileTarget("file://localhost/srv/gl/..?", true),
      parseFileTarget("file://localhost/srv/gl/...", true),
      parseFileTarget("file://localhost/srv/gl/%2e.", true),
      parseFileTarget("file://localhost/srv/gl/..:10.", true),
      parseFileTarget("file://workbox.local/srv/gl/foo%00bar"),
      parseFileTarget("file://workbox.local/srv/gl/foo%0abar"),
      parseFileTarget("file://workbox.local/srv/gl/a%2fb"),
      parseFileTarget("file://workbox.local/srv/gl/a%5cb"),
      parseFileTarget("file:////server/share/file.txt"),
      parseFileTarget("file://workbox.local\\srv\\gl\\README.md"),
      parseFileTarget("file://workbox.local"),
      parseFileTarget("file://acct@devbox/srv/gl/README.md"),
      parseFileTarget("file://workbox.local:8080/srv/gl/README.md"),
      parseFileTarget("file://a..b/srv/gl/README.md"),
      parseFileTarget("file://_devbox/srv/gl/README.md"),
      parseFileTarget("file://devbox_/srv/gl/README.md"),
      parseFileTarget("file://256.0.0.1/srv/gl/README.md"),
      parseFileTarget("file://bad host/srv/gl/README.md"),
      parseFileTarget("smb://server/share/file.txt"),
      parseFileTarget("javascript:alert(1)"),
    ],
  }));
  assert.deepEqual(parsed.localEmpty, {path: "/srv/gl/README.md", line: null, col: null, uri: "file:///srv/gl/README.md"});
  assert.deepEqual(parsed.localhost, {path: "/srv/gl/README.md", line: null, col: null, uri: "file://localhost/srv/gl/README.md"});
  assert.deepEqual(parsed.hostname, {path: "/srv/gl/README.md", line: null, col: null, uri: "file://workbox.local/srv/gl/README.md"});
  assert.deepEqual(parsed.shortHost, {path: "/srv/gl/my file.py", line: 42, col: 5, uri: "file://devbox/srv/gl/my%20file.py"});
  assert.deepEqual(parsed.encodedHash, {path: "/srv/gl/fix-#1.md", line: null, col: null, uri: "file://workbox.local/srv/gl/fix-%231.md"});
  assert.deepEqual(parsed.encodedColon, {path: "/srv/report:42", line: null, col: null, uri: "file://devbox/srv/report%3A42"});
  assert.deepEqual(parsed.encodedParen, {path: "/srv/report)", line: null, col: null, uri: "file://devbox/srv/report)"});
  assert.deepEqual(parsed.proseDot, {path: "/srv/gl/README.md", line: null, col: null, uri: "file://workbox.local/srv/gl/README.md"});
  assert.deepEqual(parsed.proseLineDot, {path: "/srv/gl/foo.py", line: 42, col: 5, uri: "file://workbox.local/srv/gl/foo.py"});
  assert.deepEqual(parsed.fragment, {path: "/srv/gl/README.md", line: null, col: null, uri: "file://workbox.local/srv/gl/README.md"});
  assert.deepEqual(parsed.trailingDotHost, {path: "/srv/gl/README.md", line: null, col: null, uri: "file://workbox.local./srv/gl/README.md"});
  assert.equal(parsed.rejected.every(v => v === null), true, "all malformed/unsafe file URIs rejected");
  // End-to-end OSC 8 rendering, hover preview, ⌘-click, and Open button for file://<hostname>/path
  const seq = [
    `\x1b]8;;file://workbox.local/srv/gl/README.md\x07README.md\x1b]8;;\x07`,
    `\x1b]8;;file://devbox/srv/gl/my%20file.py:42:5\x07my file.py\x1b]8;;\x07`,
    `\x1b]8;;file://devbox/srv/report%3A42\x07report:42\x1b]8;;\x07`,
    `\x1b]8;;file://devbox/srv/report%29\x07report)\x1b]8;;\x07`,
    `\x1b]8;;file://other.example/srv/gl/config.json\x07foreign\x1b]8;;\x07`,
    `\x1b]8;;file://workbox.local/srv/gl/%2e%2e/etc/passwd\x07badlink\x1b]8;;\x07`,
    `\x1b]8;;file:////server/share/secret.txt\x07unclink\x1b]8;;\x07`,
    `file://localhost/srv/gl/..`,
  ].join("\r\n") + "\r\n";
  await page.evaluate(([id, s]) => term.feed(id, btoa(s)), [id, seq]);
  await page.waitForTimeout(100);
  const r = await page.$eval("#stage .root:not([hidden]) .pane canvas", c => c.getBoundingClientRect().toJSON());
  const {cw, ch} = await page.evaluate(() => { const t = cur.focus.t; return {cw: t.renderer.charWidth, ch: t.renderer.charHeight} });
  // Row 0: file://workbox.local/srv/gl/README.md — hover preview + ⌘-click preserves file://<host> URI for Swift validation
  await page.mouse.move(r.x + 2 * cw, r.y + ch * 0.5); await page.waitForTimeout(80);
  assert.equal(await page.textContent("#lnkDest"), "file://workbox.local/srv/gl/README.md");
  assert.match(await page.textContent("#lnkOpen"), /Open in Zed/);
  await page.keyboard.down("Meta");
  await page.mouse.click(r.x + 2 * cw, r.y + ch * 0.5);
  await page.keyboard.up("Meta");
  let opened = (await posts(page, "openFile")).pop();
  assert.deepEqual({ws: opened.ws, path: opened.path, line: opened.line, col: opened.col}, {ws: "/w/fix-login", path: "file://workbox.local/srv/gl/README.md", line: undefined, col: undefined});
  // Row 1: file://devbox/srv/gl/my%20file.py:42:5 — hover preview + Open button preserves host URI and passes line/col separately
  await page.mouse.move(r.x + 2 * cw, r.y + ch * 1.5); await page.waitForTimeout(80);
  assert.equal(await page.textContent("#lnkDest"), "file://devbox/srv/gl/my%20file.py:42:5");
  await page.click("#lnkOpen");
  opened = (await posts(page, "openFile")).pop();
  assert.deepEqual({ws: opened.ws, path: opened.path, line: opened.line, col: opened.col}, {ws: "/w/fix-login", path: "file://devbox/srv/gl/my%20file.py", line: 42, col: 5});
  // Row 2 & Row 3: encoded colon and paren survive without bogus :line extraction or punctuation stripping
  await page.mouse.move(r.x + 2 * cw, r.y + ch * 2.5); await page.waitForTimeout(80);
  await page.click("#lnkOpen");
  opened = (await posts(page, "openFile")).pop();
  assert.deepEqual({ws: opened.ws, path: opened.path, line: opened.line, col: opened.col}, {ws: "/w/fix-login", path: "file://devbox/srv/report%3A42", line: undefined, col: undefined});
  await page.mouse.move(r.x + 2 * cw, r.y + ch * 3.5); await page.waitForTimeout(80);
  await page.click("#lnkOpen");
  opened = (await posts(page, "openFile")).pop();
  assert.deepEqual({ws: opened.ws, path: opened.path, line: opened.line, col: opened.col}, {ws: "/w/fix-login", path: "file://devbox/srv/report)", line: undefined, col: undefined});
  // Row 4: foreign hostname is preserved across the bridge so TerminalBridge.parseOpenFileURI rejects it against paneHost
  await page.mouse.move(r.x + 2 * cw, r.y + ch * 4.5); await page.waitForTimeout(80);
  await page.keyboard.down("Meta");
  await page.mouse.click(r.x + 2 * cw, r.y + ch * 4.5);
  await page.keyboard.up("Meta");
  opened = (await posts(page, "openFile")).pop();
  assert.deepEqual({ws: opened.ws, path: opened.path, line: opened.line, col: opened.col}, {ws: "/w/fix-login", path: "file://other.example/srv/gl/config.json", line: undefined, col: undefined});
  // Row 5, Row 6, Row 7: unsafe OSC 8 and plain-text traversal file URIs must NOT register as links
  const openCountBefore = (await posts(page, "openFile")).length;
  await page.mouse.move(r.x + 2 * cw, r.y + ch * 5.5); await page.waitForTimeout(80);
  assert.equal(await page.evaluate(() => $("lnk").hidden || !$("lnkDest").textContent.includes("etc/passwd")), true, "traversal OSC 8 ignored");
  await page.mouse.move(r.x + 2 * cw, r.y + ch * 6.5); await page.waitForTimeout(80);
  assert.equal(await page.evaluate(() => $("lnk").hidden || !$("lnkDest").textContent.includes("secret.txt")), true, "UNC OSC 8 ignored");
  await page.mouse.move(r.x + 2 * cw, r.y + ch * 7.5); await page.waitForTimeout(80);
  assert.equal(await page.evaluate(() => $("lnk").hidden || !$("lnkDest").textContent.includes("/srv/gl/..")), true, "plain-text terminal .. ignored");
  await page.keyboard.down("Meta");
  await page.mouse.click(r.x + 2 * cw, r.y + ch * 5.5);
  await page.mouse.click(r.x + 2 * cw, r.y + ch * 6.5);
  await page.mouse.click(r.x + 2 * cw, r.y + ch * 7.5);
  await page.keyboard.up("Meta");
  assert.equal((await posts(page, "openFile")).length, openCountBefore, "unsafe OSC 8 and plain-text traversal links never emit openFile");
}, "?editor=Zed");

test("auto-reconnect: exit 255 backoff is not reset by ssh stderr, resets on TMUX_MARK, and term.networkUp() reconnects immediately", async page => {
  await page.clock.install();
  await page.clock.pauseAt(await page.evaluate(() => Date.now()) + 1000);
  await page.evaluate(() => { RECONN_BASE = 150 });
  const [o] = await posts(page, "open");
  await page.evaluate(id => term.exited(id, 255), o.id);
  // SSH stderr before TMUX_MARK must NOT reset reconnN back to 0
  await page.evaluate(id => term.feed(id, btoa("ssh: connect to host box: Network is unreachable\r\n")), o.id);
  assert.equal(await page.evaluate(id => panes.get(id).reconnN, o.id), 1, "ssh stderr does not reset backoff");
  await page.clock.runFor(149);
  assert.equal((await posts(page, "open")).filter(m => m.session === o.session).length, 1, "no reconnect before backoff");
  await page.clock.runFor(1);
  assert.equal((await posts(page, "open")).filter(m => m.session === o.session).length, 2, "reconnect at the deadline");
  await page.clock.runFor(70);
  assert.equal((await posts(page, "open")).filter(m => m.session === o.session).length, 2, "auto-reconnect fired after backoff");
  // TMUX_MARK proves real session attachment and resets reconnN
  await page.evaluate(id => term.feed(id, btoa("\x1b]6973;greenlight-tmux\x07")), o.id);
  assert.equal(await page.evaluate(id => panes.get(id).reconnN, o.id), 0, "TMUX_MARK resets backoff");
  await page.evaluate(() => { RECONN_BASE = 60000 });
  await page.evaluate(id => term.exited(id, 255), o.id);
  await page.evaluate(() => term.networkUp());
  assert.equal((await posts(page, "open")).filter(m => m.session === o.session).length, 3, "networkUp reconnects dead panes immediately");
  await page.evaluate(id => { panes.get(id).reconnN = RECONN_MAX_TRIES; term.exited(id, 255) }, o.id);
  await page.clock.runFor(120000);
  assert.equal((await posts(page, "open")).filter(m => m.session === o.session).length, 3, "out of tries: it waits for a key, or for the host");
  await page.evaluate(() => term.networkUp());
  assert.equal((await posts(page, "open")).filter(m => m.session === o.session).length, 4, "the host is back (App.onHostBack): a pane out of tries reconnects too");
  await page.clock.resume();
});

test("unified scrollback search (wrapped lines + XSS-safe tmux history), no prompt shortcuts, and keyboard copy mode", async page => {
  const id = (await posts(page, "open"))[0].id;
  const cols = await page.evaluate(() => cur.focus.t.cols);
  const pad = "x".repeat(Math.max(10, cols - 4));
  await page.evaluate(([id, s]) => term.feed(id, btoa(s)), [id, `\x1b]133;A\x07$ first alpha beta\r\n${pad}WRAPTOKEN\r\n\x1b]133;A\x07$ second\r\n`]);
  await page.waitForTimeout(80);
  // wrapped-line ⌘F match
  await page.keyboard.press("Meta+f");
  await page.fill("#fq", "wraptoken");
  assert.equal(await page.textContent("#fn"), "1 of 1", "finds match spanning wrapped rows");
  // full tmux history search — XSS payload in terminal scrollback must render as inert text, never HTML
  await page.click("#fhist");
  const histReq = (await posts(page, "history")).pop();
  assert.equal(histReq.id, id);
  const xssLine = `found WRAPTOKEN <img src=x onerror="window.__xss=1"> in tmux`;
  await page.evaluate(([i, t]) => term.history(i, t), [id, `old line 1\n${xssLine}\nother line`]);
  assert.equal(await page.$eval("#fres", e => e.hidden), false);
  assert.equal(await page.$("#fres img"), null, "history results never interpret HTML");
  assert.equal(await page.evaluate(() => window.__xss || 0), 0, "no XSS execution");
  await page.click("#fres button");
  assert.equal((await posts(page, "copy")).pop().text, xssLine);
  await page.keyboard.press("Escape");
  assert.equal(await page.$eval("#fres", e => e.hidden), true);
  // ⌘⇧↑ and ⌘⇧↓ jumped between prompts: gone, and nothing reaches the shell in their place
  const keysBefore = (await posts(page, "in")).length;
  await page.evaluate(() => { $("toast").hidden = true; cur.focus.t.focus() });
  await page.keyboard.press("Meta+Shift+ArrowUp");
  await page.keyboard.press("Meta+Shift+ArrowDown");
  assert.equal((await posts(page, "in")).length, keysBefore, "the shell gets no keys");
  assert.equal(await page.$eval("#toast", e => e.hidden), true, "no toast");
  await page.keyboard.press("Meta+Shift+p");
  await page.keyboard.type("copy mode");
  assert.match(await page.textContent("#pal"), /Copy mode/);
  await page.keyboard.press("Meta+a");
  await page.keyboard.type("prompt");
  assert.doesNotMatch(await page.textContent("#pal"), /(Previous|Next) prompt/);
  await page.keyboard.press("Escape");  // clears the search, then closes
  await page.keyboard.press("Escape");
  // Keyboard copy mode: visible cursor overlay, key swallowing (unmapped keys don't leak to PTY), word motion, line yank
  const inBefore = (await posts(page, "in")).length;
  await page.keyboard.press("Control+Shift+Space");
  assert.equal(await page.$eval("#cmode", e => e.hidden), false);
  assert.ok(await page.$(".cmcur"), "copy mode renders visible cursor indicator");
  await page.keyboard.press("x");  // unmapped key must be swallowed
  assert.equal((await posts(page, "in")).length, inBefore, "copy mode swallows unmapped keys from PTY");
  await page.keyboard.press("k");
  await page.keyboard.press("0");
  await page.keyboard.press("w");
  assert.ok(await page.evaluate(() => cm.col > 0), "w advances across words");
  await page.keyboard.press("V");
  assert.equal(await page.textContent("#cmode b"), "Copy · Line");
  await page.keyboard.press("y");
  assert.equal(await page.$eval("#cmode", e => e.hidden), true);
  assert.equal(await page.$(".cmcur"), null, "cursor overlay removed on exit");
  assert.ok((await posts(page, "copy")).length >= 2);
});

test("OSC 7577 program resume: strict safe-flag allowlist, rejects unsafe flags, and pastes without Enter on FRESH_MARK", async page => {
  const id = (await posts(page, "open"))[0].id;
  const enc = arr => arr.map(s => Buffer.from(s).toString("base64")).join(",");
  for (const bad of [["bash", "-c", "evil"], ["nvim", "-c", "!id"], ["claude", "--dangerously-skip-permissions"], ["/usr/bin/nvim", "-S", "/tmp/a.vim"]]) {
    await page.evaluate(([id, s]) => term.feed(id, btoa(s)), [id, `\x1b]7577;pid=12:time=1795543200:argv=${enc(bad)}\x1b\\`]);
    assert.equal(await page.evaluate(() => cur.focus.resume || null), null, `disallowed argv rejected: ${bad.join(" ")}`);
  }
  await page.evaluate(([id, s]) => term.feed(id, btoa(s)), [id, `\x1b]7577;pid=12:time=1795543200:argv=${enc(["nvim", "-S", "/tmp/a.vim"])}\x1b\\`]);
  const st = await lastSave(page);
  assert.deepEqual(st.tabs[0].tree.resume.argv, ["nvim", "-S", "/tmp/a.vim"]);
  // restore into a fresh page and simulate post-reboot FRESH_MARK
  const again = await boot(page.context().browser(), st);
  const rid = (await posts(again, "open"))[0].id;
  await again.evaluate(i => term.feed(i, btoa("\x1b]6973;greenlight-fresh\x07")), rid);
  assert.equal(await again.$eval("#toast", e => e.hidden), false);
  assert.match(await again.textContent("#toast"), /Paste resume/);
  await again.click("#toast button");
  const pasted = unbracket((await posts(again, "in")).pop().d);
  assert.equal(pasted, "'nvim' '-S' '/tmp/a.vim'", "pastes resume command without auto-submitting Enter");
  await again.close();
});

test("live agent split events: pane_events attaches sibling split in background tab without stealing focus or closing Find", async page => {
  const first = (await posts(page, "open"))[0];
  await page.evaluate(() => newTab("/w/sidebar"));  // move focus to tab 2 while tab 1 is in background
  const fg = await page.evaluate(() => cur.focus.session);
  await page.keyboard.press("Meta+f");
  assert.equal(await page.$eval("#find", e => e.hidden), false);
  await page.evaluate(([t, target]) => term.workspaces({...t, pane_events: [{op: "split", target, session: "mc-agent9", direction: "right", ts: Date.now()}]}), [TREES, first.session]);
  assert.equal((await posts(page, "open")).pop().session, "mc-agent9");
  assert.equal(await page.evaluate(() => cur.focus.session), fg, "background split does not steal active tab or focus");
  assert.equal(await page.$eval("#find", e => e.hidden), false, "background split does not close Find bar");
  assert.equal(await page.evaluate(() => paneOf(tabs[0]).length), 2, "background tab now has 2 split panes");
});

test("working rings spin on terminal tabs, Elsewhere/Working pills, and sidebar rows, and stop under reduced motion", async page => {
  // Open two tabs on busy-ws so one tab is focused and one is background, both working
  await page.evaluate(() => { newTab("/w/busy-ws"); newTab("/w/busy-ws") });
  const opened = (await posts(page, "open")).slice(-2);
  const panes = Object.fromEntries(opened.map((o, i) => [o.session, {state: "working", title: `✳ Task ${i + 1}`}]));
  await page.evaluate(p => term.workspaces({trees: [
    {ade: "orca", project: "acme/widgets", name: "busy-ws", path: "/w/busy-ws", branch: "busy", main: false, agent: "working", state: "working"},
    {ade: "orca", project: "acme/widgets", name: "ext-ws", path: "/w/ext-ws", branch: "ext", main: false, external: "claude"},
  ], panes: p}), panes);
  const anims = await page.evaluate(() => ({
    tabActive: getComputedStyle(document.querySelector('#tabs .tab.on .dot.working svg[data-icon="working"]')).animationName,
    tabBg: getComputedStyle(document.querySelector('#tabs .tab:not(.on) .dot.working svg[data-icon="working"]')).animationName,
    sideWorking: getComputedStyle(document.querySelector('#tree .ws[data-k="w/w/busy-ws"] .badge.k-b svg[data-icon="working"]')).animationName,
    sideElsewhere: getComputedStyle(document.querySelector('#tree .ws[data-k="w/w/ext-ws"] .badge.k-b svg[data-icon="working"]')).animationName,
    alertDot: getComputedStyle(document.querySelector('#tree .s-work .dot.working svg[data-icon="working"]')).animationName,
  }));
  assert.deepEqual(anims, {tabActive: "spin", tabBg: "spin", sideWorking: "spin", sideElsewhere: "spin", alertDot: "spin"});
  await page.emulateMedia({reducedMotion: "reduce"});
  const reduced = await page.evaluate(() => [...document.querySelectorAll('svg[data-icon="working"]')].map(e => getComputedStyle(e).animationName));
  assert.ok(reduced.length >= 4 && reduced.every(n => n === "none"), `expected all working rings stopped under reduced motion, got ${reduced}`);
});

test("host metrics: hover card on idle pills, active host rows, and header pill + warn/critical pill colorization in dark and light themes", async page => {
  const browser = page.context().browser();
  const hostMetrics = {
    devbox: {
      level: "warn", reasons: ["ram"], ts: Math.floor(Date.now() / 1000),
      cpu: {pct: 42.1, load1: 3.2, cores: 8, level: "ok"},
      mem: {used_gb: 26.4, total_gb: 32.0, pct: 82.5, level: "warn"},
      swap: {used_gb: 1.2, total_gb: 8.0, pct: 15.0, level: "ok"},
      disk: {free_gb: 90.0, total_gb: 500.0, pct: 82.0, level: "ok"},
    },
    local: {
      level: "ok", reasons: [], ts: Math.floor(Date.now() / 1000),
      cpu: {pct: 12.0, load1: 1.1, cores: 10, level: "ok"},
      mem: {used_gb: 10.0, total_gb: 32.0, pct: 31.3, level: "ok"},
      swap: {used_gb: 0.0, total_gb: 0.0, pct: 0.0, level: "ok"},
      disk: {free_gb: 240.0, total_gb: 500.0, pct: 52.0, level: "ok"},
    },
    gpu: {
      level: "critical", reasons: ["disk", "ram"], ts: Math.floor(Date.now() / 1000),
      cpu: {pct: 96.0, load1: 25.0, cores: 8, level: "critical"},
      mem: {used_gb: 60.0, total_gb: 64.0, pct: 93.8, level: "critical"},
      disk: {free_gb: 1.8, total_gb: 500.0, pct: 99.6, level: "critical"},
    },
  };
  const p = await boot(browser, null, `?host=devbox&hosts=${encodeURIComponent(JSON.stringify(["gpu", "idlebox"]))}`, {...TREES, hostMetrics});
  // Verify pill colorization on idle chips and header host pill: ok stays neutral, warn gets k-o + needs-fill, critical gets k-r + crashed-fill
  const pillState = await p.evaluate(() => {
    const chip = h => document.querySelector(`#tree .hchip[data-host="${h}"]`);
    const head = document.querySelector("#shead .host");
    return {
      headText: head?.textContent,
      headWarn: head?.classList.contains("k-o"),
      headIcon: head?.querySelector("svg")?.dataset.icon || "",
      localNeutral: !chip("local")?.classList.contains("k-o") && !chip("local")?.classList.contains("k-r") && chip("local")?.querySelector(".dot")?.innerHTML === "",
      gpuCrit: chip("gpu")?.classList.contains("k-r") && chip("gpu")?.querySelector(".dot svg")?.dataset.icon === "crashed-fill",
      idleNeutral: !chip("idlebox")?.classList.contains("k-o") && !chip("idlebox")?.classList.contains("k-r"),
    };
  });
  assert.deepEqual(pillState, {headText: "devbox", headWarn: true, headIcon: "needs-fill", localNeutral: true, gpuCrit: true, idleNeutral: true});

  // Hover idle critical host chip -> metrics card with CPU/RAM/Disk bars & Critical badge
  await p.hover('#tree .hchip[data-host="gpu"]');
  await p.waitForSelector('#card[data-kind="host"]:not([hidden])');
  const gpuCard = await p.evaluate(() => ({
    text: document.querySelector("#card").textContent,
    tones: [...document.querySelectorAll("#card .ubar")].map(u => u.dataset.tone || ""),
    pillCrit: document.querySelector("#card .pill")?.classList.contains("k-r"),
  }));
  assert.match(gpuCard.text, /gpu.*Critical.*CPU.*96%.*RAM.*94%.*Disk.*100%.*Critical: disk, RAM/s);
  assert.deepEqual(gpuCard.tones, ["full", "full", "full"]);
  assert.equal(gpuCard.pillCrit, true);

  // Hover disconnected host -> fallback prompt
  await p.hover('#tree .hchip[data-host="idlebox"]');
  await p.waitForFunction(() => document.querySelector("#card")?.textContent?.includes("Open a shell to read metrics"));

  // Hover #shead .host -> devbox warn metrics including Swap + near tone bar
  await p.hover('#shead .host');
  await p.waitForFunction(() => document.querySelector("#card")?.textContent?.includes("26.4 / 32.0 GB"));
  assert.match(await p.textContent("#card"), /Swap.*1\.2 \/ 8\.0 GB/);
  assert.equal(await p.$eval('#card .ubar[data-tone="near"] i', el => el.style.width), "82.5%");

  // Open a shell on gpu so it becomes an active .hc > .ws host row; verify colorized badge + hover card
  await p.click('#tree .hchip[data-host="gpu"]');
  const activeRow = await p.evaluate(() => {
    const row = document.querySelector('#tree .hc > .ws[data-host="gpu"]');
    return {
      hasBadge: row?.querySelector(".badge.k-r")?.textContent || "",
      dotIcon: row?.querySelector(".dot svg")?.dataset.icon || "",
      name: row?.querySelector(".wn")?.textContent || "",
    };
  });
  assert.equal(activeRow.name, "gpu");
  assert.equal(activeRow.dotIcon, "crashed-fill");
  assert.match(activeRow.hasBadge, /Disk 100%/);

  // Move pointer over active host row -> opens host metrics card, and live update via term.setHostMetrics refreshes pill + card
  await p.hover('#tree .hc > .ws[data-host="gpu"]');
  await p.waitForFunction(() => document.querySelector("#card")?.textContent?.includes("gpu"));
  await p.evaluate(() => term.setHostMetrics({devbox: {level: "critical", reasons: ["cpu"], ts: 999, cpu: {pct: 98, load1: 28, cores: 8, level: "critical"}}}));
  assert.equal(await p.$eval("#shead .host", el => el.classList.contains("k-r") && el.querySelector("svg")?.dataset.icon === "crashed-fill"), true);

  // Open a shell on secondary host without metrics yet -> card must show "Reading metrics…" (not "Open a shell to read metrics"),
  // show "Unavailable" + Retry on probe failure, show double-encoded "Unreachable" + Retry on disconnect, refresh on reconnect,
  // show live metrics, mark stale on subsequent failure, override cached "Healthy" on post-sample disconnect, and refresh on clean close (#1307)
  await p.click('#tree .hchip[data-host="idlebox"]');
  await p.hover('#tree .hc > .ws[data-host="idlebox"]');
  await p.waitForFunction(() => document.querySelector("#card")?.textContent?.includes("Reading metrics…"));
  assert.equal(await p.$eval("#card", el => el.textContent.includes("Open a shell to read metrics")), false);

  // Probe failure before any reading -> double-encoded Unavailable pill + Retry that posts probeMetrics and flips back to Reading metrics…
  await p.evaluate(() => term.setHostMetrics({idlebox: {error: true, ts: 998}}));
  await p.waitForFunction(() => document.querySelector("#card")?.textContent?.includes("Couldn't read metrics"));
  assert.equal(await p.$eval("#card", el => el.querySelector(".pill.k-o svg")?.dataset.icon === "needs-fill" && el.textContent.includes("Unavailable")), true);
  await p.click('#card .hm-err button');
  await p.waitForFunction(() => document.querySelector("#card")?.textContent?.includes("Reading metrics…"));
  assert.equal(await p.evaluate(() => window.__posts.some(m => m.cmd === "probeMetrics" && m.host === "idlebox")), true);

  // All panes disconnect before metrics -> double-encoded Unreachable pill (k-r + crashed-fill) + Can't reach + Retry button
  await p.evaluate(() => {
    RECONN_BASE = 0;
    const idlePane = wsTabs("@idlebox").flatMap(paneOf)[0];
    term.exited(idlePane.id, 255);
  });
  await p.waitForFunction(() => document.querySelector("#card")?.textContent?.includes("Can't reach idlebox"));
  assert.equal(await p.$eval("#card", el => el.querySelector(".pill.k-r svg")?.dataset.icon === "crashed-fill" && el.textContent.includes("Unreachable") && !!el.querySelector(".hm-err.k-r button")), true);

  // Clicking Retry inside #card triggers reconnect() and transitions card back to "Reading metrics…"
  await p.click('#card .hm-err button');
  await p.waitForFunction(() => document.querySelector("#card")?.textContent?.includes("Reading metrics…"));

  // Live metrics arrive -> Healthy + RAM values
  await p.evaluate(() => term.setHostMetrics({
    idlebox: {
      level: "ok", reasons: [], ts: 1000,
      cpu: {pct: 25.0, load1: 1.0, cores: 4, level: "ok"},
      mem: {used_gb: 8.0, total_gb: 16.0, pct: 50.0, level: "ok"},
      disk: {free_gb: 120.0, total_gb: 250.0, pct: 52.0, level: "ok"},
    },
  }));
  await p.waitForFunction(() => document.querySelector("#card")?.textContent?.includes("8.0 / 16.0 GB"));
  assert.equal(await p.$eval("#card", el => el.textContent.includes("Healthy")), true);

  // Subsequent probe failure marks cached readings Stale (not Healthy) and Stale Retry button posts probeMetrics
  await p.evaluate(() => {
    window.__posts.length = 0;
    term.setHostMetrics({
      idlebox: {
        level: "ok", reasons: [], ts: 1000, stale: true,
        cpu: {pct: 25.0, load1: 1.0, cores: 4, level: "ok"},
        mem: {used_gb: 8.0, total_gb: 16.0, pct: 50.0, level: "ok"},
        disk: {free_gb: 120.0, total_gb: 250.0, pct: 52.0, level: "ok"},
      },
    });
  });
  await p.waitForFunction(() => document.querySelector("#card")?.textContent?.includes("Stale") && document.querySelector("#card")?.textContent?.includes("Couldn't refresh metrics"));
  assert.equal(await p.$eval("#card", el => el.textContent.includes("Healthy")), false);
  await p.click('#card .hm-why button');
  assert.equal(await p.evaluate(() => window.__posts.some(m => m.cmd === "probeMetrics" && m.host === "idlebox")), true);

  // Same-timestamp identical rebroadcast (even with reordered top-level & nested keys) and strictly older snapshot must NOT wipe local stale flag or regress readings
  await p.evaluate(() => term.setHostMetrics({
    idlebox: {
      ts: 1000, reasons: [], level: "ok",
      disk: {level: "ok", pct: 52.0, total_gb: 250.0, free_gb: 120.0},
      mem: {pct: 50.0, level: "ok", total_gb: 16.0, used_gb: 8.0},
      cpu: {level: "ok", cores: 4, load1: 1.0, pct: 25.0},
    },
  }));
  assert.equal(await p.$eval("#card", el => el.textContent.includes("Stale") && !el.textContent.includes("Healthy")), true);
  await p.evaluate(() => term.setHostMetrics({
    idlebox: {
      level: "ok", reasons: [], ts: 900,
      cpu: {pct: 5.0, load1: 0.1, cores: 4, level: "ok"},
      mem: {used_gb: 2.0, total_gb: 16.0, pct: 12.5, level: "ok"},
      disk: {free_gb: 200.0, total_gb: 250.0, pct: 20.0, level: "ok"},
    },
  }));
  assert.equal(await p.$eval("#card", el => el.textContent.includes("Stale") && el.textContent.includes("8.0 / 16.0 GB")), true);

  // Same-timestamp recovery with changed readings arriving via term.workspaces (hidden-window flush, redraw=false) clears Stale back to Healthy
  await p.evaluate(() => term.workspaces({
    ...window.__T,
    hostMetrics: {
      idlebox: {
        level: "ok", reasons: [], ts: 1000,
        cpu: {pct: 30.0, load1: 1.2, cores: 4, level: "ok"},
        mem: {used_gb: 6.0, total_gb: 16.0, pct: 37.5, level: "ok"},
        disk: {free_gb: 120.0, total_gb: 250.0, pct: 52.0, level: "ok"},
      },
    },
  }));
  await p.waitForFunction(() => document.querySelector("#card")?.textContent?.includes("Healthy") && document.querySelector("#card")?.textContent?.includes("6.0 / 16.0 GB"));

  // Disconnecting all panes AFTER metrics arrived must show Unreachable (NOT stale Healthy), and Retry resumes Stale
  await p.evaluate(() => {
    const idlePane = wsTabs("@idlebox").flatMap(paneOf)[0];
    term.exited(idlePane.id, 255);
  });
  await p.waitForFunction(() => document.querySelector("#card")?.textContent?.includes("Can't reach idlebox"));
  assert.equal(await p.$eval("#card", el => el.textContent.includes("Healthy")), false);
  await p.click('#card .hm-err button');
  await p.waitForFunction(() => document.querySelector("#card")?.textContent?.includes("Stale"));

  // Keyboard accessibility: Shift+F10 -> Host metrics…, Tab stays inside #card, live redraw preserves focus in #card, Enter activates Retry, Escape restores focus to host row
  await p.keyboard.press("Escape");
  await p.waitForFunction(() => document.querySelector("#card")?.hidden === true);
  await p.focus('#tree .hc > .ws[data-host="idlebox"]');
  await p.keyboard.press("Shift+F10");
  await p.waitForFunction(() => !document.querySelector("#menu")?.hidden && document.querySelector("#menu")?.textContent?.includes("Host metrics…"));
  await p.keyboard.press("ArrowDown");
  await p.evaluate(() => { window.__posts.length = 0; });
  await p.keyboard.press("Enter");
  await p.waitForFunction(() => !document.querySelector("#card")?.hidden && document.querySelector("#card")?.contains(document.activeElement));
  assert.equal(await p.evaluate(() => document.activeElement?.textContent), "Retry");
  await p.keyboard.press("Tab");
  assert.equal(await p.evaluate(() => document.querySelector("#card")?.contains(document.activeElement) && document.activeElement?.textContent === "Retry"), true);
  await p.keyboard.press("Enter");
  assert.equal(await p.evaluate(() => window.__posts.some(m => m.cmd === "probeMetrics" && m.host === "idlebox")), true);
  // Live redraw removing the Retry button while focused must keep focus on #card (never drop to body)
  await p.evaluate(() => term.setHostMetrics({
    idlebox: {
      level: "ok", reasons: [], ts: 1001,
      cpu: {pct: 20.0, load1: 0.8, cores: 4, level: "ok"},
      mem: {used_gb: 4.0, total_gb: 16.0, pct: 25.0, level: "ok"},
      disk: {free_gb: 120.0, total_gb: 250.0, pct: 52.0, level: "ok"},
    },
  }));
  await p.waitForFunction(() => document.querySelector("#card")?.textContent?.includes("Healthy"));
  assert.equal(await p.evaluate(() => document.querySelector("#card")?.contains(document.activeElement)), true);
  await p.keyboard.press("Escape");
  await p.waitForFunction(() => document.querySelector("#card")?.hidden === true);
  assert.equal(await p.evaluate(() => document.activeElement?.dataset?.host), "idlebox");

  // Closing the last shell on a secondary host with stale metrics replaces dead Retry with "Open shell" guidance, and clicking "Open shell" dismisses #card and opens a shell
  await p.evaluate(() => term.setHostMetrics({
    idlebox: {
      level: "ok", reasons: [], ts: 1001, stale: true,
      cpu: {pct: 20.0, load1: 0.8, cores: 4, level: "ok"},
      mem: {used_gb: 4.0, total_gb: 16.0, pct: 25.0, level: "ok"},
      disk: {free_gb: 120.0, total_gb: 250.0, pct: 52.0, level: "ok"},
    },
  }));
  await p.hover('#tree .hc > .ws[data-host="idlebox"]');
  await p.waitForFunction(() => !document.querySelector("#card")?.hidden && document.querySelector("#card")?.textContent?.includes("Stale"));
  await p.hover("#card");
  await p.evaluate(() => { const idlePane = wsTabs("@idlebox").flatMap(paneOf)[0]; term.exited(idlePane.id, 0); });
  await p.waitForFunction(() => document.querySelector("#card")?.textContent?.includes("Open a shell to refresh metrics") && document.querySelector("#card .hm-why button")?.textContent === "Open shell");
  await p.click('#card .hm-why button');
  await p.waitForFunction(() => document.querySelector("#card")?.hidden === true && wsTabs("@idlebox").length === 1);

  // Clean pane exit while #card is open on a host without metrics refreshes card back to "Open a shell to read metrics"
  await p.evaluate(() => { delete hostMetrics.idlebox; });
  await p.hover('#tree .hc > .ws[data-host="idlebox"]');
  await p.waitForFunction(() => !document.querySelector("#card")?.hidden && document.querySelector("#card")?.textContent?.includes("Reading metrics…"));
  await p.hover("#card");
  await p.evaluate(() => { const idlePane = wsTabs("@idlebox").flatMap(paneOf)[0]; term.exited(idlePane.id, 0); });
  await p.waitForFunction(() => document.querySelector("#card")?.textContent?.includes("Open a shell to read metrics"));

  // Narrow viewport (#card overlaps #side): entering #card over the host row and pressing Escape must keep #card closed even on a 1px nudge, then moving away and back reopens it
  const prevVp = p.viewportSize();
  await p.setViewportSize({width: 480, height: 700});
  await p.keyboard.press("Escape");
  await p.waitForFunction(() => document.querySelector("#card")?.hidden === true);
  await p.mouse.move(10, 680);
  await p.hover('#tree .hc > .ws[data-host="gpu"]');
  await p.waitForFunction(() => !document.querySelector("#card")?.hidden && document.querySelector("#card")?.dataset?.kind === "host");
  const overlap = await p.evaluate(() => {
    const rb = document.querySelector('#tree .hc > .ws[data-host="gpu"]').getBoundingClientRect();
    const cb = document.querySelector("#card").getBoundingClientRect();
    const x1 = Math.max(rb.left, cb.left), x2 = Math.min(rb.right, cb.right);
    const y1 = Math.max(rb.top, cb.top), y2 = Math.min(rb.bottom, cb.bottom);
    return x2 > x1 + 4 && y2 > y1 + 4 ? {x: (x1 + x2) / 2, y: (y1 + y2) / 2} : null;
  });
  assert.ok(overlap, "expected #card to overlap host row at 480px viewport");
  await p.mouse.move(overlap.x, overlap.y);
  await p.keyboard.press("Escape");
  await p.waitForFunction(() => document.querySelector("#card")?.hidden === true);
  await p.mouse.move(overlap.x + 1, overlap.y);
  await p.waitForTimeout(450);
  assert.equal(await p.$eval("#card", el => el.hidden), true);
  await p.mouse.move(10, 680);
  await p.hover('#tree .hc > .ws[data-host="gpu"]');
  await p.waitForFunction(() => !document.querySelector("#card")?.hidden && document.querySelector("#card")?.dataset?.kind === "host");
  if (prevVp) await p.setViewportSize(prevVp);

  // Closing the window's final tab via real keyboard shortcut (⌥⌘W) while a host #card is open hides #card, clears cardHost, and posts hide
  await p.evaluate(() => { window.__posts.length = 0; });
  for (let i = 0; i < 6 && await p.evaluate(() => tabs.length > 0); i++) {
    await p.keyboard.press("Meta+Alt+w");
  }
  assert.equal(await p.evaluate(() => tabs.length === 0 && document.querySelector("#card")?.hidden === true && cardHost === null && window.__posts.some(m => m.cmd === "hide")), true);

  // Verify light and dark themes both compute distinct status colors (no broken token references)
  for (const mode of ["dark", "light"]) {
    await p.evaluate(m => document.documentElement.setAttribute("data-appearance", m), mode);
    const colors = await p.evaluate(() => {
      const h = getComputedStyle(document.querySelector("#shead .host"));
      const l = getComputedStyle(document.querySelector('#tree .hchip[data-host="local"]'));
      return {critBg: h.backgroundColor, critFg: h.color, okBg: l.backgroundColor};
    });
    assert.notEqual(colors.critBg, colors.okBg, `critical host pill must differ visually from healthy pill in ${mode} mode`);
  }
  assert.deepEqual(p._errs, []);
  await p.close();
});

test("command palette bridge: term.paletteSnapshot() and term.runPaletteAction() expose tabs, commands, and Basement actions", async page => {
  await page.evaluate(() => {
    openWs("/w/sidebar");
    newTab("/w/fix-login");
    term.workspaces({
      ...window.__T,
      trees: window.__T.trees.map(w => w.name === "widgets" ? {...w, cfg: {commands: [{name: "Run tests", run: "pytest -q"}]}} : w),
    });
  });
  const snap = await page.evaluate(() => term.paletteSnapshot());
  assert.ok(snap && Array.isArray(snap.tabs) && snap.tabs.length >= 2, "paletteSnapshot returns open tabs");
  assert.equal(snap.curWs, "/w/fix-login");
  assert.equal(snap.commands.length, 1);
  assert.equal(snap.commands[0].name, "Run tests");
  assert.ok(snap.actions.some(a => a.id === "splitRight") && snap.actions.some(a => a.id === "clear"), "includes tab-local actions");

  const sidebarTab = snap.tabs.find(t => t.ws === "/w/sidebar");
  assert.ok(sidebarTab, "snapshot contains sidebar tab");
  assert.equal(await page.evaluate(k => term.runPaletteAction("showTab", k), sidebarTab.key), true);
  assert.equal(await page.evaluate(() => curWs), "/w/sidebar", "showTab activates target tab");

  assert.equal(await page.evaluate(() => term.runPaletteAction("splitRight")), true);
  assert.equal(await page.evaluate(() => paneOf(cur).length), 2, "splitRight adds a split pane");

  assert.equal(await page.evaluate(() => term.runPaletteAction("find")), true);
  assert.equal(await page.$eval("#find", e => e.hidden), false, "find action opens Find bar");
  await page.keyboard.press("Escape");

  assert.equal(await page.evaluate(() => term.runPaletteAction("openWs", "/w/fix-login")), true);
  assert.equal(await page.evaluate(() => term.runPaletteAction("openWs", "")), true, "openWs allows empty string for primary host home");
  assert.equal(await page.evaluate(() => curWs), "", "openWs('') switches to primary host home");
  assert.equal(await page.evaluate(() => term.runPaletteAction("openWs", "/w/fix-login")), true);
  assert.equal(await page.evaluate(() => {
    term.workspaces({trees: [...trees, {ade: "orca", project: "p", name: "live-ag", path: "/w/live-ag", branch: "ag", resume: {session: "mc-live-ag"}}]});
    return term.runPaletteAction("openWs", {ws: "/w/live-ag", app: true}) && cur.focus.session;
  }), "mc-live-ag", "openWs with app: true attaches the workspace's live agent session");
  assert.equal(await page.evaluate(() => term.runPaletteAction("openWs", "/w/fix-login")), true);
  const beforeTabs = await page.evaluate(() => tabs.length);
  assert.equal(await page.evaluate(() => term.runPaletteAction("savedCmd", "cmd:0")), true);
  assert.equal(await page.evaluate(() => tabs.length), beforeTabs + 1, "savedCmd runs command in a new tab");
  assert.equal(await page.evaluate(() => term.runPaletteAction("unknownAction")), false, "unknown action returns false");
});

test("Chief's app requests: chiefTabs lists what's open; chiefAct does each once and answers only when the page shows it", async page => {
  await page.evaluate(() => { openWs("/w/sidebar"); newTab("/w/fix-login") });
  const act = (id, op, arg, opt) => page.evaluate(a => term.chiefAct(...a), [id, op, arg, opt].filter(x => x !== undefined));
  const list = () => page.evaluate(() => term.chiefTabs());
  const tabs0 = await list(), side = tabs0.find(t => t.ws === "/w/sidebar");
  assert.equal(tabs0.filter(t => t.current).length, 1);
  assert.ok(side.tab && side.panes.length === 1 && side.panes[0].focused);

  const shown = await act("a1", "show", side.tab);
  assert.ok(shown.ok && shown.now.tab === side.tab, "show answers with the tab now in front");
  assert.equal((await act("a2", "show", "999")).ok, false);

  assert.ok((await act("b1", "split", "", "down")).ok);
  await act("b1", "split", "", "down");
  assert.equal(await page.evaluate(() => paneOf(cur).length), 2, "the same request asked again splits once");
  assert.equal(await page.evaluate(() => cur.focus.box.matches(".split.col > .dv + .pane")), true, "`down` puts the new pane below");

  const behind = await page.evaluate(() => { const t = tabs.find(t => t !== cur); t.focus.session ||= "mc-behind"; return t.focus.session });
  const beside = await act("b2", "split", behind);
  assert.ok(beside.ok && beside.now.panes.some(p => p.session === behind), "a split in a tab behind brings that tab up");

  const n = (await list()).length;
  assert.ok((await act("c1", "new", "fix-login")).ok);
  assert.equal((await list()).length, n + 1);
  assert.equal(await page.evaluate(() => curWs), "/w/fix-login");
  assert.equal((await act("c2", "new", "no-such-place")).ok, false);
  assert.equal((await list()).length, n + 1, "an unknown workspace opens nothing");

  assert.ok((await act("d1", "open", "sidebar")).ok, "a workspace by its last part");
  assert.equal(await page.evaluate(() => curWs), "/w/sidebar");
  assert.notEqual((await act("d2", "open", "no-such-place"))?.ok, true, "opening something unknown is never confirmed");

  const cur = (await list()).find(t => t.current);
  assert.equal((await act("e1", "rename", cur.tab, "  logs ")).now.name, "logs");
  assert.ok((await act("e2", "close", cur.tab)).ok);
  assert.ok(!(await list()).some(t => t.tab === cur.tab));
  assert.equal((await act("e3", "close", "")).ok, false, "close needs to be told which");
  assert.equal((await act("f1", "quit")).ok, false);

  assert.ok((await act("h0", "split", "")).ok);  // zoom and balance need two panes
  await act("h1", "show", (await list()).find(t => !t.current).tab);  // and back needs somewhere to go
  assert.ok((await act("h2", "back")).ok);
  assert.ok((await act("h3", "forward")).ok);
  assert.ok((await act("h4", "back")).ok);
  for (const op of ["zoom", "zoom", "balance", "clear", "sidebar", "sidebar"]) assert.ok((await act("i" + Math.random(), op)).ok, op);
  assert.ok((await act("j1", "open", "/w/fix-login")).ok);
  assert.ok((await act("j2", "diff")).ok, "diff");
  await page.keyboard.press("Escape");

  assert.ok((await act("k1", "open", "mc-live-ag")) === null, "an agent this page can't place yet: not confirmed");
  const m = (await list()).length;
  assert.ok((await act("k2", "new", "sidebar")).ok);
  await act("k1", "open", "mc-live-ag"); await act("k2", "new", "sidebar"); await act("k1", "open", "mc-live-ag");
  assert.equal((await list()).length, m + 1, "two requests asked in turn each act once");
  await page.evaluate(() => term.workspaces({...window.__T, trees: [...trees, {ade: "orca", project: "p", name: "live-ag", path: "/w/live-ag", branch: "ag", resume: {session: "mc-live-ag"}}]}));
  let live = null;
  for (let i = 0; i < 20 && !live; i++) { live = await act("k3", "open", "mc-live-ag"); if (!live) await page.waitForTimeout(100) }
  assert.ok(live?.ok && live.now.panes.some(p => p.session === "mc-live-ag"), "an agent's session not in a pane yet opens and is confirmed");

  await page.evaluate(() => { window.__fp = focusPane; focusPane = () => { window.__threw = (window.__threw || 0) + 1; throw new Error("x") } });
  const s = (await list()).flatMap(t => t.panes).find(p => p.session)?.session;
  if (s) { await act("g1", "open", s).catch(() => {}); assert.equal((await act("g1", "open", s)).ok, false); assert.equal(await page.evaluate(() => window.__threw), 1, "one that throws isn't tried again") }
  await page.evaluate(() => { focusPane = window.__fp });
});

test("⌥⌘[ / ⌥⌘] (#294): Back and Forward through the terminals you've shown, across workspaces; a new visit drops Forward; a closed tab drops out", async page => {
  const row = n => page.click(`#tree .ws:has(.wn:text-is('${n}'))`);
  const at = () => page.evaluate(() => cur.key);
  const wsOf = () => page.evaluate(() => cur.ws);
  const go = k => page.keyboard.press(`Meta+Alt+${k}`);  // the page answers on keydown, at once
  const start = await at(), inBefore = (await posts(page, "in")).length;
  await go("BracketLeft"); assert.equal(await at(), start, "Back from the first terminal does nothing");
  await go("BracketRight"); assert.equal(await at(), start, "Forward with nothing to redo does nothing");
  await row("fix-login"); const A = await at(); assert.equal(await wsOf(), "/w/fix-login");
  await row("sidebar"); const B = await at(); assert.equal(await wsOf(), "/w/sidebar");
  await go("BracketLeft"); assert.equal(await at(), A, "Back: the tab in the other workspace");
  assert.equal(await wsOf(), "/w/fix-login");
  assert.equal(await page.evaluate(() => tabs.filter(t => !t.r.hidden).map(t => t.key).join()), String(A), "it's the one on screen");
  assert.ok(await page.$eval("#tree .ws.on .wn", e => e.textContent === "fix-login"), "the sidebar follows");
  await go("BracketRight"); assert.equal(await at(), B, "Forward redoes it");
  await go("BracketRight"); assert.equal(await at(), B, "nothing past the end");
  await go("BracketLeft"); await go("BracketLeft"); assert.equal(await at(), start, "back to where it started");
  await go("BracketLeft"); assert.equal(await at(), start);
  assert.equal((await posts(page, "in")).length, inBefore, "the keys never reach the shell");

  await row("review"); const C = await at();  // a new visit after going back: the old Forward goes, as in a browser
  await go("BracketRight"); assert.equal(await at(), C, "a new visit drops Forward");
  await go("BracketLeft"); assert.equal(await at(), start); await go("BracketRight"); assert.equal(await at(), C);

  await page.keyboard.press("Meta+t"); await page.waitForTimeout(50); const C2 = await at();  // tabs in one workspace count too
  assert.notEqual(C2, C); assert.equal(await wsOf(), "/w/review");
  await page.keyboard.press("Control+Tab"); assert.equal(await at(), C, "⌃Tab is a visit");
  await go("BracketLeft"); assert.equal(await at(), C2);
  await go("BracketLeft"); assert.equal(await at(), C);
  await page.hover(`#tabs .tab:nth-child(2)`); await page.click(`#tabs .tab:nth-child(2) .x`);  // close C2, in both lists now, from the strip
  assert.equal(await page.evaluate(k => tabs.some(t => t.key === k), C2), false, "closed");
  await go("BracketRight"); assert.equal(await at(), C, "Forward skips the closed tab: nothing left to redo");
  await go("BracketLeft"); assert.equal(await at(), start, "Back skips it too");
  await go("BracketRight"); assert.equal(await at(), C);

  await row("fix-login"); await page.keyboard.press("Meta+Alt+w"); await page.waitForTimeout(50);  // closing the tab you're on
  assert.equal(await page.evaluate(k => tabs.some(t => t.key === k), A), false);
  const after = await at(); await go("BracketLeft"); assert.notEqual(await at(), after, "Back still works after closing the current tab");
  assert.ok(await page.evaluate(() => tabs.includes(cur)), "and lands on a live tab");
});

test("Back and Forward in both palettes (⌘⇧P and the app's), with their keys, only while there's somewhere to go; ⌘[ / ⌘] still move between panes", async page => {
  const acts = () => page.evaluate(() => term.paletteSnapshot().actions.filter(a => a.id.startsWith("hist")).map(a => `${a.id} ${a.title} ${a.shortcut}`));
  assert.deepEqual(await acts(), [], "nothing to go back to: no entries");
  const start = await page.evaluate(() => cur.key);
  await page.click("#tree .ws:has(.wn:text-is('fix-login'))"); const A = await page.evaluate(() => cur.key);
  assert.deepEqual(await acts(), ["histBack Back ⌥⌘["]);
  assert.match(await page.evaluate(() => term.paletteSnapshot().actions.find(a => a.id === "histBack").desc), /^Back to .+, the terminal you were on\.$/);
  await page.keyboard.press("Meta+Shift+p"); await page.keyboard.type("back");
  assert.equal(await page.$eval("#pres .sel .m", m => m.textContent), "Back");
  assert.equal(await page.$eval("#pv .sc kbd", k => k.textContent), "⌥⌘[", "its shortcut shows");
  await page.keyboard.press("Enter");
  assert.equal(await page.evaluate(() => cur.key), start, "the palette's Back went back");
  assert.deepEqual(await acts(), ["histForward Forward ⌥⌘]"]);
  const fwdDesc = name => page.evaluate(([k, n]) => { tabs.find(t => t.key === k).name = n; return term.paletteSnapshot().actions.find(a => a.id === "histForward").desc }, [A, name]);
  assert.equal(await fwdDesc("shell"), "Forward to shell in fix-login, the terminal you were on.", "where it goes, and in which workspace");
  assert.equal(await fwdDesc("fix-login"), "Forward to fix-login, the terminal you were on.", "a tab named after its workspace says it once");
  assert.equal(await page.evaluate(() => term.runPaletteAction("histForward")), true, "the app's palette runs it");
  assert.equal(await page.evaluate(() => cur.key), A);
  assert.equal(await page.evaluate(() => term.runPaletteAction("histForward")), false, "nothing to redo");
  assert.equal(await page.evaluate(() => term.back()), true, "the app's Window › Back");
  assert.equal(await page.evaluate(() => cur.key), start);
  assert.equal(await page.evaluate(() => term.forward()), true);

  await page.keyboard.press("Meta+d"); await page.waitForTimeout(50);  // two panes: ⌘[ moves between them, ⌥⌘[ doesn't
  const pane = () => page.evaluate(() => paneOf(cur).indexOf(cur.focus));
  const p0 = await pane(); await page.keyboard.press("Meta+BracketLeft"); const p1 = await pane();
  assert.notEqual(p1, p0, "⌘[ moves to the other pane");
  await page.keyboard.press("Meta+Alt+BracketLeft");
  assert.equal(await page.evaluate(() => cur.key), start, "⌥⌘[ goes back a terminal…");
  await page.keyboard.press("Meta+Alt+BracketRight");
  assert.equal(await page.evaluate(() => cur.key), A); assert.equal(await pane(), p1, "…and never moves a pane");
  await page.keyboard.press("Meta+Alt+Control+BracketLeft");  // not history's key (⌃), and ⌥ keeps it off the panes' ⌘[ too
  assert.deepEqual([await page.evaluate(() => cur.key), await pane()], [A, p1], "⌃⌥⌘[ does neither");

  await page.keyboard.press("Meta+Shift+p");  // the app's Window › Back never goes over the palette, a dialog or a goal you're typing
  assert.equal(await page.evaluate(() => term.back()), false, "not over the palette"); await page.keyboard.press("Escape"); await page.keyboard.press("Escape");  // its ">", then it
  assert.deepEqual(await page.evaluate(() => [$("pal").hidden, cur.key]), [true, A]);
  await page.evaluate(() => rename(cur)); assert.equal(await page.evaluate(() => term.back()), false, "not during a rename");
  await page.waitForFunction(() => document.activeElement?.getAttribute("aria-label") === "Tab name"); await page.keyboard.press("Escape");  // the field takes the keys a frame later
  assert.equal(await page.evaluate(() => term.back()), true, "free again");
  await page.locator("#tree .ws:has(.wn:text-is('review'))").focus(); await page.keyboard.press("Shift+F10"); await page.waitForSelector("#card:not([hidden])");
  await page.click("#card .goal"); await page.waitForSelector("#card textarea"); await page.focus("#card textarea");  // a goal being typed keeps its keys
  const here = await page.evaluate(() => cur.key);
  await page.keyboard.press("Meta+Alt+BracketRight"); await page.keyboard.press("Meta+Alt+BracketLeft");
  assert.deepEqual(await page.evaluate(() => [cur.key, histNext(1)?.key, term.forward()]), [here, A, false], "Forward has somewhere to go, yet neither the keys nor the app's menu move it");
});

test("an auto-run's unfocused tab is no visit: Back and Forward stay as you left them", async page => {
  const ar = {ade: "cmux", project: "octo/greenlight", name: "ar", path: "/w/ar", branch: "ar", main: false, agent: "none",
    mr: {ref: "!7", state: "opened", sha: "s1"}, moves: [{kind: "ci", prompt: "fix", auto: "unattended: fix", sha: "s1", jobs: []}]};
  const start = await page.evaluate(() => cur.key);
  await page.click("#tree .ws:has(.wn:text-is('fix-login'))"); const A = await page.evaluate(() => cur.key);
  await page.keyboard.press("Meta+Alt+BracketLeft"); assert.equal(await page.evaluate(() => cur.key), start);  // Forward holds A
  await page.evaluate(w => term.workspaces({...window.__T, trees: [...window.__T.trees, w]}), ar);
  assert.equal(await page.evaluate(() => tabs.filter(t => t.auto).length), 1, "the auto-run ran");
  assert.equal(await page.evaluate(() => cur.key), start, "in the background");
  await page.keyboard.press("Meta+Alt+BracketRight"); assert.equal(await page.evaluate(() => cur.key), A, "Forward still reaches A");
  await page.keyboard.press("Meta+Alt+BracketLeft"); assert.equal(await page.evaluate(() => cur.key), start, "and Back skips the auto-run tab");
  await page.keyboard.press("Meta+Alt+BracketLeft"); assert.equal(await page.evaluate(() => cur.key), start);
}, "?main=1");

test("nativePalette=1 forwards ⌘J, ⌘⇧P, and #jump to Swift while keeping ⌘K clear screen untouched", async page => {
  await page.evaluate(() => openWs("/w/fix-login"));
  await page.click("#jump");
  await page.keyboard.press("Meta+j");
  await page.keyboard.press("Meta+Shift+p");
  assert.equal(await page.$eval("#pal", e => e.hidden), true, "nativePalette=1 does not open web #pal");
  const palPosts = await posts(page, "palette");
  assert.deepEqual(palPosts.map(m => m.mode), ["jump", "jump", "actions"], "forwards jump and actions modes to Swift");

  // ⌘K must still clear screen & scrollback (sends Ctrl+L \x0c to the active terminal pane)
  await page.evaluate(() => cur.focus.t.focus());
  const inBefore = (await posts(page, "in")).length;
  await page.keyboard.press("Meta+k");
  const inAfter = (await posts(page, "in")).slice(inBefore);
  assert.ok(inAfter.some(m => m.d === "\x0c"), "⌘K still clears the terminal pane");
  assert.equal((await posts(page, "palette")).length, palPosts.length, "⌘K never triggers palette");

  // Palette openWs with resume forwards the transcript session-resume command to the workspace tab
  const openBefore = (await posts(page, "open")).length;
  const ran = await page.evaluate(() => term.runPaletteAction("openWs", {
    ws: "/w/fix-login",
    resume: {harness: "claude", sessionId: "11111111-1111-4111-8111-111111111111"},
    app: true,
  }));
  assert.equal(ran, true);
  const openAfter = (await posts(page, "open")).slice(openBefore);
  assert.equal(openAfter.length, 1, "openWs with resume opens one tab");
  assert.equal(openAfter[0].ws, "/w/fix-login");
  assert.deepEqual(await ins(page, openAfter[0].id), ["claude --resume 11111111-1111-4111-8111-111111111111\r"],
    "openWs with resume types the harness session-resume command");
}, "?nativePalette=1");

test("term.bootstrap still runs restore even when an earlier step throws", async page => {
  const before = (await posts(page, "open")).length;
  const restored = await page.evaluate(() => {
    const origWorkspaces = window.term.workspaces;
    window.term.workspaces = () => { throw new Error("boom"); };
    try {
      window.term.bootstrap({
        workspaces: {trees: []},
        restore: {tabs: [{ws: "/w/fix-login", tree: {s: "mc-boot-recover"}}]},
      });
    } finally {
      window.term.workspaces = origWorkspaces;
    }
    return window.term.isRestored();
  });
  assert.equal(restored, true);
  const opens = (await posts(page, "open")).slice(before);
  assert.ok(opens.some(m => m.session === "mc-boot-recover"), "restore opened the saved tab despite workspaces throwing");
});
test("terminal review: OSC 52 spans reads without keeping unsolicited payloads or rescanning a copy", async page => {
  const stats = await page.evaluate(() => {
    const p = cur.focus, feed = s => term.feed(p.id, btoa(s));
    feed(TMUX_MARK + "\x1b]52;c;");
    const block = "a".repeat(16384);
    for (let i = 0; i < 64; i++) feed(block);
    const discarded = !p.c52.parts;
    feed("\x1b"); feed("\\");
    p.clips = 2; p.clipAt = Date.now();
    for (const c of "\x1b]52;c;") feed(c);
    for (let i = 0; i < 8; i++) feed(block);
    const pieces = p.c52.parts.length;
    feed("\x1b"); feed("\\\x1b]52;;Qg==\x07");
    return [discarded, pieces, p.clips, p.c52];
  });
  assert.deepEqual(stats, [true, 8, 0, null]);
  assert.deepEqual((await posts(page, "copy")).map(m => m.text.length), [98304, 1]);
});

test("terminal review: history keeps bounded 1 MiB scrollback, anchors the reader and rebases metadata on eviction", async page => {
  const result = await page.evaluate(() => {
    const p = cur.focus, t = p.t, feed = s => term.feed(p.id, btoa(s));
    let n = 0;
    const lines = count => feed(Array.from({length: count}, () => "line" + n++ + "\r\n").join(""));
    for (let i = 0; i < 36; i++) lines(300);
    const length = t.getScrollbackLength();
    t.scrollToLine(100);
    const top = () => t.buffer.active.getLine(t.getScrollbackLength() - t.viewportY).translateToString(true);
    const first = top(); lines(1); const next = top();
    t.scrollToBottom();
    let prev = t.getScrollbackLength(), lost = 0;
    while (n < 50000) {
      t.scrollToLine(100);
      const mark = prev - 100, sm = t.selectionManager;
      sm.selectionStart = {absoluteRow: mark, col: 0}; sm.selectionEnd = {absoluteRow: mark, col: 3};
      p.osc8Rows = new Map([[0, []], [mark, []]]);
      const old = top(); lines(50);
      const now = t.getScrollbackLength();
      if (now < prev) {
        lost = prev + 50 - now;
        return {length, first, next, lost, anchored: old === top(), expected: mark - lost,
          selected: t.getSelection(), links: [...p.osc8Rows.keys()]};
      }
      t.scrollToBottom(); prev = now;
    }
    throw new Error("history never evicted a page");
  });
  assert.ok(result.length >= 250 && result.length <= 2000 && result.lost > 0);
  assert.equal(result.first, result.next);
  assert.ok(result.anchored);
  assert.equal(result.selected, "line");
  assert.deepEqual(result.links, [result.expected]);
  await page.keyboard.press("a");
  assert.equal(await page.evaluate(() => cur.focus.t.viewportY), 0, "typing follows the live grid");
});

test("terminal review: rapid zoom sends final PTY geometry", async page => {
  await page.waitForTimeout(120);
  await page.evaluate(() => { zoom(16); zoom(17); zoom(18) });
  await page.waitForTimeout(300);
  const {grid, fit, last} = await page.evaluate(() => {
    const p = cur.focus, size = __posts.filter(m => m.cmd === "size" && m.id === p.id).pop();
    return {grid: [p.t.cols, p.t.rows], fit: p.fit.proposeDimensions(), last: [size.cols, size.rows]};
  });
  assert.deepEqual(grid, [fit.cols, fit.rows]);
  assert.deepEqual(last, grid);
});

test("terminal review: OSC 8 spans distinguish identical labels and plain overwrites", async page => {
  const urls = await page.evaluate(() => {
    const p = cur.focus, t = p.t, r = host0(p).getBoundingClientRect();
    const hit = x => cellLinkAt(p, {clientX: r.left + x * r.width / t.cols, clientY: r.top + 4})?.url || null;
    const feed = s => term.feed(p.id, btoa(s)), link = n => "\x1b]8;;https://example.org/" + n + "\x07docs\x1b]8;;\x1b\\";
    for (const c of link(1)) feed(c);
    feed(" " + link(2));
    const first = [hit(1), hit(6)]; feed("\r\x1b[2Kdocs");
    const plain = hit(1);
    feed("\x1b[2J\r" + link(3));
    return [...first, plain, hit(1)];
  });
  assert.deepEqual(urls, ["https://example.org/1", "https://example.org/2", null, "https://example.org/3"]);
});

test("OSC 8 links stay on their text when part of the screen scrolls", async page => {
  // Rows 3, 6 and 9 link the same label to three URLs, row 12 is below the region: after each scroll, every row that still
  // shows the label must open its own number's URL.
  const got = await page.evaluate(() => {
    const p = cur.focus, t = p.t, out = {}, enc = s => btoa(s);
    const link = n => `\x1b[${n};1H\x1b]8;;https://example.org/${n}\x1b\\docs\x1b]8;;\x1b\\ ${n}.`;
    const look = () => {
      const r = host0(p).getBoundingClientRect(), sb = t.getScrollbackLength(), rows = [];
      for (let y = 0; y < t.rows; y++) {
        const text = t.buffer.active.getLine(sb + y).translateToString(true);
        const url = cellLinkAt(p, {clientX: r.left + 1.5 * r.width / t.cols, clientY: r.top + (y + .5) * t.renderer.charHeight})?.url || "";
        if (text.startsWith("docs") || url) rows.push(`${text.slice(5, -1)}=${url.split("/").pop()}@${y + 1}`);
      }
      return rows.join(" ");
    };
    const ops = {"line feeds": "\x1b[10;1H\n\n", "index": "\x1b[10;1H\x1bD", "reverse index": "\x1b[2;1H\x1bM\x1bM", "S": "\x1b[2S", "T": "\x1b[T",
      "insert": "\x1b[5;1H\x1b[2L", "delete": "\x1b[5;1H\x1b[M", "delete over a link": "\x1b[6;1H\x1b[M",
      "line feeds above the bottom": "\x1b[4;1H\n\n", "outside": "\x1b[12;1H\n"};
    for (const [region, top] of [["\x1b[2;10r", ""], ["\x1b[1;10r", " from the top"]]) for (const [name, op] of Object.entries(ops)) for (const bytes of [false, true]) {
      term.feed(p.id, enc("\x1b[r\x1b[2J" + [3, 6, 9, 12].map(link).join("")));
      const s = region + op + "\x1b[r";
      if (bytes) for (const c of s) term.feed(p.id, enc(c)); else term.feed(p.id, enc(s));
      out[name + top + (bytes ? ", a byte at a time" : "")] = look();
    }
    return out;
  });
  const want = {"line feeds": "3=3@1 6=6@4 9=9@7 12=12@12", "index": "3=3@2 6=6@5 9=9@8 12=12@12", "reverse index": "3=3@5 6=6@8 12=12@12",
    "S": "3=3@1 6=6@4 9=9@7 12=12@12", "T": "3=3@4 6=6@7 9=9@10 12=12@12", "insert": "3=3@3 6=6@8 12=12@12", "delete": "3=3@3 6=6@5 9=9@8 12=12@12",
    "delete over a link": "3=3@3 9=9@8 12=12@12", "line feeds above the bottom": "3=3@3 6=6@6 9=9@9 12=12@12", "outside": "3=3@3 6=6@6 9=9@9 12=12@12"};
  for (const [name, at] of Object.entries(got)) {
    let w = want[name.replace(/ from the top|, a byte at a time/g, "")];
    if (!name.includes("from the top")) w = w.replace("3=3@1 ", "");  // row 2 is the region's first: row 1 is outside it
    if (name.includes("from the top") && name.startsWith("reverse index")) w = "3=3@4 6=6@7 9=9@10 12=12@12";  // the second one is at the top
    assert.equal(at, w, name);
  }
});

test("OSC 8 links stay on their text after a resize, a reset, an invalid scroll region and history eviction", async page => {
  // docs 5 lands on row 3, where docs 3 was: a stale region would open 3's URL there.
  const got = await page.evaluate(() => {
    const p = cur.focus, t = p.t, out = {}, feed = s => term.feed(p.id, btoa(s));
    const link = n => `\x1b[${n};1H\x1b]8;;https://example.org/${n}\x1b\\docs\x1b]8;;\x1b\\ ${n}.`;
    const look = () => {
      const r = host0(p).getBoundingClientRect(), sb = t.getScrollbackLength(), rows = [];
      for (let y = 0; y < t.rows; y++) {
        const text = t.buffer.active.getLine(sb + y).translateToString(true);
        const url = cellLinkAt(p, {clientX: r.left + 1.5 * r.width / t.cols, clientY: r.top + (y + .5) * t.renderer.charHeight})?.url || "";
        if (text.startsWith("docs") || url) rows.push(`${text.slice(5, -1)}=${url.split("/").pop()}@${y + 1}`);
      }
      return rows.join(" ");
    };
    const {cols, rows} = t, links = () => feed([3, 5, 9, 12].map(link).join("")), full = () => feed(`\x1b[${rows};1H\n\n`);
    const cases = {
      "narrower": () => { feed("\x1b[2;10r"); t.resize(cols - 10, rows); links(); full() },
      "height there and back": () => { feed("\x1b[2;10r"); t.resize(cols, rows - 2); t.resize(cols, rows); links(); full() },
      "ESC c": () => { feed("\x1b[2;10r\x1bc"); links(); full() },
      "top at bottom": () => { links(); feed("\x1b[5;5r"); full() },
      "top below bottom": () => { links(); feed("\x1b[10;5r"); full() },
      "top off the screen": () => { links(); feed("\x1b[99r"); full() },
      "invalid inside a valid one": () => { links(); feed("\x1b[2;10r\x1b[5;5r\x1b[10;1H\n\n") },
      "more lines than the region": () => { links(); feed("\x1b[1;10r\x1b[99S") }
    };
    for (const [name, go] of Object.entries(cases)) { t.resize(cols, rows); feed("\x1b[r\x1b[2J"); go(); out[name] = look() }
    // One line at a time through a region at the top, until the history drops a page: the rows below stay where they are.
    t.resize(cols, rows); feed("\x1b[r\x1b[2J" + [11, 12].map(link).join("") + "\x1b[1;10r\x1b[10;1H");
    let evicted = 0, last = t.getScrollbackLength();
    out.wrong = [];
    for (let i = 0; i < 30000 && evicted < 2; i++) {
      feed("\n");
      const now = t.getScrollbackLength();
      if (now < last) { evicted++; out.wrong.push(look()) }
      last = now;
    }
    feed("\n"); out.wrong.push(look());
    return out;
  });
  const {wrong, ...cases} = got, scrolled = "3=3@1 5=5@3 9=9@7 12=12@10";
  assert.deepEqual(wrong, Array(3).fill("11=11@11 12=12@12"), "two evictions, then one more line");
  for (const [name, at] of Object.entries(cases)) {
    assert.equal(at, {"invalid inside a valid one": "5=5@3 9=9@7 12=12@12", "more lines than the region": "12=12@12"}[name] || scrolled, name);
  }
});

test("terminal review: Find selects exact wide, single, last-column and wrapped matches", async page => {
  const matches = await page.evaluate(() => {
    const t = cur.focus.t, search = q => {
      $("fq").value = q; findScan();
      return [t.hasSelection(), t.getSelection().replace(/\n/g, "")];
    };
    t.write("A中target!\r\n" + "x".repeat(t.cols - 3) + "界Zwrap");
    return ["target", "A", "Z", "界Zwrap"].map(search);
  });
  assert.deepEqual(matches, ["target", "A", "Z", "界Zwrap"].map(s => [true, s]));
});

test("terminal review: protocol replies preserve history, focus and fresh PTY modes", async page => {
  const result = await page.evaluate(() => {
    const p = cur.focus, t = p.t, feed = s => term.feed(p.id, btoa(s));
    const take = () => __posts.splice(0).filter(m => m.cmd === "in").map(m => [m.d, m.reply]);
    feed("\x1b[?1004h"); t.focus(); take(); t.element.blur(); t.focus();
    const focus = take(), requests = "\x1b[6n\x1b[c\x1b[>c\x1b[18t\x1b]11;?\x07";
    feed("\x1bPignore\x1b[c\x1b\\");
    const ignored = take();
    feed(requests);
    const direct = take();
    feed(TMUX_MARK); p.hist = true; p.restoredResume = {app: "test"};
    for (const c of requests) feed(c);
    const mux = take(), kept = p.hist && !!p.restoredResume;
    feed("\x1b[?1049h\x1b[?2004h\x1b[?1000h\x1b[?1006h");
    term.exited(p.id, 255); reconnect(p, true);
    const reset = [t.hasBracketedPaste(), t.hasMouseTracking(), t.hasFocusEvents(), t.wasmTerm.isAlternateScreen()];
    feed(TMUX_MARK + "\x1b[?2004h");
    return {focus, ignored, direct, mux, kept, reset, reattached: p.tmux && t.hasBracketedPaste()};
  });
  assert.deepEqual(result.focus, [["\x1b[O", true], ["\x1b[I", true]]);
  assert.deepEqual(result.ignored, []);
  assert.equal(result.direct.length, 5);
  assert.ok(result.direct.every(m => m[1]));
  assert.deepEqual(result.direct, result.mux);
  assert.ok(result.kept && result.reattached);
  assert.deepEqual(result.reset, [false, false, false, false]);
});

test("terminal review: live direct SGR mouse handles press, drag, release and wheel with Shift selection", async page => {
  const {feed, at, ins} = await selPane(page);
  await feed("example\x1b[?1002h\x1b[?1006h");
  await page.mouse.move(...at(2, 1)); await page.mouse.down();
  await page.mouse.move(...at(5, 1)); await page.mouse.up();
  await page.mouse.wheel(0, -30); await page.waitForTimeout(100);
  const sent = await ins();
  assert.deepEqual(sent.slice(0, 3), ["\x1b[<0;2;1M", "\x1b[<32;5;1M", "\x1b[<0;5;1m"]);
  assert.match(sent[3], /^\x1b\[<64;5;1M/);
  await page.keyboard.down("Shift"); await page.mouse.move(...at(1, 1)); await page.mouse.down();
  await page.mouse.move(...at(5, 1)); await page.mouse.up(); await page.keyboard.up("Shift");
  assert.deepEqual(await ins(), sent);
  assert.ok(await page.evaluate(() => cur.focus.t.hasSelection()));
});

test("relaunch state: split focus, pane zoom, divider drag persist; removed SSH host drops quietly on restore", async page => {
  const b = page.context().browser();
  await page.evaluate(() => { split(cur.focus, false); focusPane(paneOf(cur)[1]); zoomPane(cur); term.flushSave() });
  const saved = await lastSave(page);
  const t0 = saved.tabs[0];
  assert.ok(t0.focus && t0.focus === t0.tree.kids[1].s, "focused split pane session is saved: " + JSON.stringify(t0));
  assert.equal(t0.zoom, true, "pane zoom state is saved");

  const p2 = await boot(b, saved, "?host=devbox&hosts=" + encodeURIComponent(JSON.stringify(["mini"])));
  try {
    const got = await p2.evaluate(() => ({focus: cur.focus.session, second: paneOf(cur)[1].session, zoomed: cur.r.classList.contains("zoom")}));
    assert.equal(got.focus, got.second, "focused split pane restored");
    assert.equal(got.zoomed, true, "pane zoom state restored");
    assert.deepEqual(p2._errs, []);
  } finally { await p2.close() }

  await page.evaluate(() => { if (cur.r.classList.contains("zoom")) zoomPane(cur); term.flushSave() });
  const dv = page.locator(".dv").first();
  const box = await dv.boundingBox();
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width / 2 + 80, box.y + box.height / 2);
  await page.mouse.up();
  await page.waitForTimeout(350);
  const afterDrag = await lastSave(page);
  assert.ok(Array.isArray(afterDrag.tabs[0].tree.flex) && afterDrag.tabs[0].tree.flex[0], "split divider drag persists flex");

  const stale = {cur: 2, tabs: [
    {ws: "@removed-box", set: 1, name: "removed-box", manual: false, sig: "", tree: {s: "mc-gone-host"}},
    {ws: "@local", set: 2, name: "local", manual: false, sig: "", tree: {s: "mc-local-host"}},
    {ws: "@mini", set: 3, name: "mini", manual: false, sig: "", tree: {s: "mc-keep-host"}},
  ]};
  const p3 = await boot(b, stale, "?host=devbox&hosts=" + encodeURIComponent(JSON.stringify(["mini"])));
  try {
    const got = await p3.evaluate(() => ({wss: tabs.map(t => t.ws), active: cur?.ws}));
    assert.deepEqual(got.wss, ["@local", "@mini"], "removed SSH host dropped quietly on restore");
    assert.equal(got.active, "@mini", "skipping an earlier removed-host tab does not shift active cur to the wrong tab");
    assert.deepEqual(p3._errs, []);
  } finally { await p3.close() }
});

test("standby warm page: quiet until term.bootstrap claims it with only, look, accent, font, editor, hosts in one render (#201)", async page => {
  const b = page.context().browser();
  const standby = await b.newPage({viewport: {width: 1200, height: 800}, colorScheme: "dark"});
  await standby.addInitScript(() => {
    window.__posts = [];
    window.__wasmFetched = false;
    const origFetch = window.fetch;
    window.fetch = function(u, ...rest) {
      if (String(u).startsWith("data:application/wasm")) window.__wasmFetched = true;
      return origFetch ? origFetch.call(this, u, ...rest) : Promise.reject(new Error("no fetch"));
    };
    window.webkit = {messageHandlers: {term: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}};
  });
  const errs = []; standby.on("pageerror", e => errs.push(e.message));
  try {
    await standby.goto(PAGE + "?standby=1&side=0&host=devbox&look=" + encodeURIComponent(JSON.stringify({optAlt: "true", size: "14"})));
    await standby.waitForFunction(() => window.__posts.some(m => m.cmd === "ready"));
    await standby.waitForTimeout(80);
    assert.equal(await standby.evaluate(() => window.__wasmFetched), false, "ghostty-vt.wasm decoded directly without fetch(data:...)");
    assert.equal((await posts(standby, "band")).length, 0, "standby posts no band before claim");
    assert.equal((await posts(standby, "painted")).length, 0, "standby does not paint before claim");
    // Simulate another window updating zoomed font size after standby warmed
    await standby.evaluate(() => { store("termSize", "18") });

    // Count renders during single-shot term.bootstrap claim
    await standby.evaluate(() => {
      window.__renderCalls = 0;
      const origRender = render;
      render = function(...a) { if (!booting) window.__renderCalls++; return origRender.apply(this, a); };
    });
    await standby.evaluate(({proj, trees}) => {
      term.bootstrap({
        main: false,
        only: ["p1"],
        look: {background: "#102030", foreground: "#EEEEEE", mode: "dark", font: "Menlo"},
        accent: "teal",
        font: "Menlo",
        localname: "Studio",
        editor: "Zed",
        hosts: ["mini"],
        asked: [],
        slide: 0.25,
        opens: "basement",
        projects: proj,
        workspaces: trees,
        restore: null,
      });
    }, {proj: PROJ, trees: TREES});
    await standby.waitForFunction(() => window.__posts.some(m => m.cmd === "painted"));
    const st = await standby.evaluate(() => ({
      renders: window.__renderCalls,
      only: ONLY,
      main: MAIN,
      editor: EDITOR,
      localname: LOCALNAME,
      homes: HOMES,
      accent: document.documentElement.dataset.accent,
      font: FONT,
      optAlt,
      px,
      bg: getComputedStyle(document.documentElement).getPropertyValue("--term-bg").trim(),
      noside: document.body.classList.contains("noside"),
      sliding: document.body.classList.contains("sliding"),
      wsNames: [...document.querySelectorAll("#tree .ws")].map(el => el.dataset.k),
    }));
    assert.equal(st.renders, 1, "one term.bootstrap message renders once");
    assert.deepEqual(st.only, ["p1"]);
    assert.equal(st.main, false);
    assert.equal(st.editor, "Zed");
    assert.equal(st.localname, "Studio");
    assert.ok(st.homes.includes("@mini"), "updated hosts applied from bootstrap");
    assert.equal(st.accent, "teal");
    assert.equal(st.font, "Menlo");
    assert.equal(st.optAlt, undefined, "removed optAlt cleared on standby claim");
    assert.equal(st.px, 18, "updated termSize picked up on standby claim");
    assert.equal(st.bg, "#102030");
    assert.equal(st.noside, false, "opens: basement expands sidebar");
    assert.equal(st.sliding, false, "opens on claimed standby is a cut, not a slide");
    assert.ok(st.wsNames.includes("w/w/fix-login") && !st.wsNames.includes("w/w/sidebar"), "only filter applied immediately");
    const sidePosts = await posts(standby, "side");
    assert.ok(sidePosts.length > 0 && sidePosts.every(m => m.boot === true), "boot-time side post marked boot:true");

    // checkFresh flag on open: omitted for plain new shells, sent when attaching or restoring an agent resume
    const plainOpen = (await posts(standby, "open"))[0];
    assert.equal(plainOpen.checkFresh, undefined, "plain new shell omits checkFresh for direct-tmux fast path");
    await standby.evaluate(() => newTab("/w/fix-login", undefined, false, "mc-attach01"));
    const attachOpen = (await posts(standby, "open")).pop();
    assert.equal(attachOpen.checkFresh, true, "attaching to an existing session requests FRESH_MARK check");

    // Reloading a claimed standby page (URL still has ?standby=1) restores main/only/metadata via term.bootstrap
    await standby.reload();
    await standby.waitForFunction(() => window.__posts.some(m => m.cmd === "ready"));
    await standby.evaluate(({proj, trees}) => {
      term.bootstrap({
        main: true,
        only: ["p1"],
        look: {background: "#203040", foreground: "#FFFFFF", mode: "dark", font: "Menlo"},
        accent: "signal",
        font: "Menlo",
        localname: "Studio",
        editor: "Cursor",
        hosts: ["mini"],
        asked: [],
        slide: 0.25,
        opens: "basement",
        projects: proj,
        workspaces: trees,
        restore: null,
      });
    }, {proj: PROJ, trees: TREES});
    const reloaded = await standby.evaluate(() => ({main: MAIN, only: ONLY, editor: EDITOR, bg: getComputedStyle(document.documentElement).getPropertyValue("--term-bg").trim()}));
    assert.deepEqual(reloaded, {main: true, only: ["p1"], editor: "Cursor", bg: "#203040"}, "reloaded standby preserves main, only, editor, and look");
    assert.deepEqual(errs, []);
  } finally { await standby.close() }
});

test("merged cleanup-skipped workspace stays in Done with badge and card callout", async page => {
  await page.evaluate(() => {
    const t = [
      {ade: "native", project: "repo", name: "repo", path: "/r/repo", branch: "main", main: true, agent: "none"},
      {ade: "native", project: "repo", name: "oss-phase-1", puck: "oss-phase-1", path: "/r/oss-phase-1",
       branch: "oss-phase-1", main: false, agent: "done", state: "done", why: "goal reached", step: "done", owner: "done",
       mr: {ref: "#740", state: "merged", title: "OSS phase 1"},
       cleanup_skip: {code: "local_commits", reason: "MR #740 merged, but local commits aren't in the MR head or any remote", commits: ["827f40b9 follow-up tweak"]}},
    ];
    term.asked(["oss-phase-1"]);
    term.workspaces({trees: t});
  });
  // Stays in collapsed Done section (not lifted into Workspaces), with "1 skipped" on Done header
  assert.equal(await page.locator(".box.s-ws .ws[data-k='w/r/oss-phase-1']").count(), 0, "done workspace not lifted into active Workspaces");
  assert.match(await page.textContent(".box.s-done .grp.sec"), /1 skipped/);
  // Expand Done section and verify badge, merged chip, and card callout
  await page.click(".box.s-done .grp.sec");
  const row = page.locator(".box.s-done .ws[data-k='w/r/oss-phase-1']");
  assert.equal(await row.count(), 1, "merged workspace appears under Done when expanded");
  assert.match(await row.textContent(), /Local commits/);
  assert.match(await row.textContent(), /#740/);
  await row.click({button: "right"});
  await page.waitForSelector("#card:not([hidden]) .cskip");
  const cskip = await page.textContent("#card .cskip");
  assert.match(cskip, /Cleanup skipped/);
  assert.match(cskip, /827f40b9 follow-up tweak/);
  assert.match(cskip, /Inspect diff/);
  assert.match(cskip, /Follow-up PR/);
  assert.match(cskip, /Discard & remove/);
});

test("Working section dwells before mounting and ignores stale syncPanes after trailing idle output", async page => {
  await page.evaluate(() => { WORK_DWELL = 400; TURN_QUIET = 5000; openWs("/w/fix-login") });
  const {id, session} = await page.evaluate(() => ({id: cur.focus.id, session: cur.focus.session}));
  const feed = s => page.evaluate(([i, d]) => term.feed(i, d), [id, Buffer.from(s).toString("base64")]);
  // 1. Sub-dwell spinner blip enters st="work" briefly, then returns to idle before WORK_DWELL: Working section never mounts.
  await feed("\x1b]0;⠋ Quick blip\x07");
  await page.waitForFunction(i => panes.get(i)?.st === "work", id);
  assert.equal(await page.locator("#tree .s-work").count(), 0, "Working section stays hidden during WORK_DWELL");
  await feed("\x1b]0;✳ Idle again\x07");
  await page.waitForFunction(i => panes.get(i)?.st === "idle", id);
  await page.waitForTimeout(500);
  assert.equal(await page.locator("#tree .s-work").count(), 0, "transient working blip never mounts Working section");

  // 2. Trailing PTY output after idleAt (bumping p.out > p.idleAt) must not let a stale syncPanes("working") bounce it back.
  await feed("prompt redraw\r\n");
  await page.evaluate(([t, s]) => term.workspaces({...t, panes: {[s]: {state: "working", title: "⠋ Quick blip"}}}), [TREES, session]);
  assert.equal(await page.evaluate(i => panes.get(i)?.st, id), "idle", "stale syncPanes does not override recently-idle live pane with pending scan");
  await page.waitForTimeout(600);
  await page.evaluate(([t, s]) => term.workspaces({...t, panes: {[s]: {state: "working", title: "⠋ Quick blip"}}}), [TREES, session]);
  assert.equal(await page.evaluate(i => panes.get(i)?.st, id), "idle", "stale syncPanes does not override recently-idle live pane already scanned idle");
  assert.equal(await page.locator("#tree .s-work").count(), 0, "stale syncPanes never mounts Working section");

  // 3. Sustained working past WORK_DWELL mounts the Working section.
  await feed("\x1b]0;⠋ Real turn\x07");
  await page.waitForFunction(i => panes.get(i)?.st === "work" && panes.get(i)?.workShow === true, id);
  assert.equal(await page.locator("#tree .s-work .ws", {hasText: "fix-login"}).count(), 1, "sustained working mounts Working section after WORK_DWELL");
});

test("host sidebar row updates bell indicator via _rowSig and OverlayStack handles cascading close", async page => {
  // 1. Capture initial host shell workspace & pane, then switch to a workspace tab so the host tab is in the background.
  const {hostWs, hostId} = await page.evaluate(() => ({hostWs: curWs, hostId: cur.focus.id}));
  await page.locator(".ws", {hasText: "fix-login"}).first().click();
  await page.waitForFunction(() => curWs === "/w/fix-login");
  const hostRow = page.locator("#tree .s-host .hc .ws").first();
  assert.equal(await hostRow.locator("[data-icon=bell]").count(), 0, "no bell badge initially on host row");
  // Ring bell on the background host pane (nothing else changes): host row _rowSig must include bell so patchNode redraws it.
  await page.evaluate(i => { panes.get(i).bell = true; render() }, hostId);
  assert.equal(await hostRow.locator("[data-icon=bell]").count(), 1, "bell badge appears when only bell changes on host row");
  // Clear bell while staying on workspace (only bell changes): patchNode must remove the bell badge.
  await page.evaluate(i => { panes.get(i).bell = false; render() }, hostId);
  assert.equal(await hostRow.locator("[data-icon=bell]").count(), 0, "bell badge clears when only bell changes on host row");
  // Ring again, then click host row to focus it -> bell clears via real user click.
  await page.evaluate(i => { panes.get(i).bell = true; render() }, hostId);
  assert.equal(await hostRow.locator("[data-icon=bell]").count(), 1);
  await hostRow.click();
  await page.waitForFunction(w => curWs === w, hostWs);
  await page.locator(".ws", {hasText: "fix-login"}).first().click();
  await page.waitForFunction(() => curWs === "/w/fix-login");
  assert.equal(await hostRow.locator("[data-icon=bell]").count(), 0, "bell badge stays cleared after focusing host tab");

  // 2. OverlayStack cascading close via real user pointer click and Escape key press never throws.
  await page.evaluate(() => {
    window._ovEvents = [];
    OverlayStack.push({
      id: "test-base",
      outside: true,
      contains: () => false,
      close(why) { window._ovEvents.push("base:" + why); OverlayStack.pop("test-base"); },
    });
    OverlayStack.push({
      id: "test-child",
      outside: true,
      contains: () => false,
      close(why) {
        window._ovEvents.push("child:" + why);
        OverlayStack.pop("test-child");
        OverlayStack.pop("test-base");
      },
    });
  });
  await page.mouse.click(400, 300);
  assert.deepEqual(await page.evaluate(() => ({events: window._ovEvents, size: OverlayStack.size})), {events: ["child:outside"], size: 0});

  await page.evaluate(() => {
    window._ovEscEvents = [];
    OverlayStack.push({
      id: "test-esc-base",
      outside: false,
      close(why) { window._ovEscEvents.push("base:" + why); OverlayStack.pop("test-esc-base"); },
    });
    OverlayStack.push({
      id: "test-esc-child",
      outside: false,
      canEsc() { OverlayStack.pop("test-esc-base"); return false; },
      close(why) { window._ovEscEvents.push("child:" + why); OverlayStack.pop("test-esc-child"); },
    });
  });
  await page.keyboard.press("Escape");
  assert.deepEqual(await page.evaluate(() => ({events: window._ovEscEvents, size: OverlayStack.size})), {events: [], size: 1});
  await page.evaluate(() => { OverlayStack.pop("test-esc-child"); delete window._ovEvents; delete window._ovEscEvents; });
});

test("OSC 8 links reposition across narrowing and widening resize, including wrapped links and open linkStart (1171.1)", async page => {
  const got = await page.evaluate(() => {
    const p = cur.focus, t = p.t, feed = s => term.feed(p.id, btoa(s));
    const linkAt = (absRow, col) => {
      const r = host0(p).getBoundingClientRect(), sb = t.getScrollbackLength();
      const vy = absRow - (sb - Math.floor(t.viewportY || 0));
      if (vy < 0 || vy >= t.rows) return null;
      return cellLinkAt(p, {clientX: r.left + (col + .5) * t.renderer.charWidth, clientY: r.top + (vy + .5) * t.renderer.charHeight})?.url || null;
    };
    const scanAll = () => {
      const sb = t.getScrollbackLength(), total = sb + t.rows, found = [];
      for (let y = 0; y < total; y++) {
        const l = t.buffer.active.getLine(y);
        if (!l) continue;
        const text = l.translateToString(true);
        const urls = (p.osc8Rows?.get(y) || []).map(x => `${x.label}@${x.x0}-${x.x1}=${x.uri.split("/").pop()}`);
        if (urls.length) found.push(`${y}:${text.trim()}[${urls.join(",")}]`);
      }
      return found;
    };
    t.resize(40, 10);
    feed("\x1b[r\x1b[2J\x1b[H");
    feed("A".repeat(30) + "\r\n");
    feed("\x1b]8;;https://example.org/first\x1b\\docs\x1b]8;;\x1b\\ 1\r\n");
    feed("B".repeat(18) + "\x1b]8;;https://example.org/wrapped\x1b\\link2\x1b]8;;\x1b\\\r\n");
    feed("C".repeat(30) + "\r\n");
    feed("\x1b]8;;https://example.org/third\x1b\\docs\x1b]8;;\x1b\\ 3\r\n");
    // Open an unclosed OSC 8 link before narrowing, then close it after narrowing.
    feed("\x1b]8;;https://example.org/open\x1b\\pending");
    t.resize(20, 10);
    feed("Link\x1b]8;;\x1b\\");
    const narrowMap = scanAll();
    const sbNarrow = t.getScrollbackLength();
    const narrowClicks = [
      linkAt(sbNarrow + 2, 1),   // docs 1 moved down below wrapped A line
      linkAt(sbNarrow + 3, 18),  // first half "li" of wrapped link2
      linkAt(sbNarrow + 4, 1),   // second half "nk2" of wrapped link2
      linkAt(sbNarrow + 7, 1),   // docs 3 moved down below wrapped C line
      linkAt(sbNarrow + 8, 2),   // open linkStart repositioned and closed after resize
    ];
    t.resize(40, 10);
    const sbWide = t.getScrollbackLength();
    const wideClicks = [
      linkAt(sbWide + 1, 1),    // docs 1 back on row 1
      linkAt(sbWide + 2, 20),   // link2 rejoined on row 2
      linkAt(sbWide + 4, 1),    // docs 3 back on row 4
      linkAt(sbWide + 5, 2),    // pendingLink on row 5
    ];
    return {narrowMap, narrowClicks, wideClicks};
  });
  assert.deepEqual(got.narrowClicks, [
    "https://example.org/first",
    "https://example.org/wrapped",
    "https://example.org/wrapped",
    "https://example.org/third",
    "https://example.org/open",
  ], "narrowed links remain clickable at their reflowed rows: " + JSON.stringify(got.narrowMap));
  assert.deepEqual(got.wideClicks, [
    "https://example.org/first",
    "https://example.org/wrapped",
    "https://example.org/third",
    "https://example.org/open",
  ], "widened links remain clickable at their unwrapped rows");
});

test("scrollLinks clamps oversized CSI S counts to region height under scrollback growth and eviction (1171.2)", async page => {
  const got = await page.evaluate(() => {
    const p = cur.focus, t = p.t;
    const enc = s => new TextEncoder().encode(s);
    const runCase = (beforeSb, afterSb) => {
      let sb = beforeSb;
      const fake = {
        region: {top: 0, bottom: 9},
        osc8Rows: new Map([
          [50, [{x0: 0, x1: 3, label: "hist", uri: "https://example.org/hist"}]],
          [beforeSb + 2, [{x0: 0, x1: 3, label: "inrg", uri: "https://example.org/inrg"}]],
          [beforeSb + 11, [{x0: 0, x1: 3, label: "belw", uri: "https://example.org/belw"}]],
        ]),
        linkStart: {row: beforeSb + 11, col: 0, uri: "https://example.org/open"},
        t: {
          rows: 14, cols: 40, viewportY: 0,
          getScrollbackLength: () => sb,
          write: () => { sb = afterSb },
          wasmTerm: {getCursor: () => ({x: 0, y: 0}), isAlternateScreen: () => false},
          buffer: {active: {cursorY: 0}},
          selectionManager: {},
        },
      };
      scrollLinks(fake, enc("\x1b[99S"), "SU", 99);
      return {
        rows: [...fake.osc8Rows.entries()].map(([y, ls]) => [y, ls[0].uri.split("/").pop()]),
        linkStartRow: fake.linkStart.row,
      };
    };
    return {
      // 10 lines pushed into scrollback without eviction: in-region row 3 lands at 102, not 13.
      growth: runCase(100, 110),
      // 10 lines pushed and 30 evicted (before=100, after=80): hist 50->20, inrg 102->72, belw 111->91.
      eviction: runCase(100, 80),
    };
  });
  assert.deepEqual(got.growth, {
    rows: [[50, "hist"], [102, "inrg"], [121, "belw"]],
    linkStartRow: 121,
  }, "oversized CSI 99S in 10-row region clamps scrollback shift to 10");
  assert.deepEqual(got.eviction, {
    rows: [[20, "hist"], [72, "inrg"], [91, "belw"]],
    linkStartRow: 91,
  }, "oversized CSI 99S under eviction trims only actual region height, preserving scrollback and in-region links");
});

test("OSC 8 links track auto-wrap, VT/FF, alternate screen scrolling, ESC c reset, and reconnect CSI r (1171.3)", async page => {
  const got = await page.evaluate(() => {
    const p = cur.focus, t = p.t, feed = s => term.feed(p.id, btoa(s));
    const link = n => `\x1b[${n};1H\x1b]8;;https://example.org/${n}\x1b\\docs\x1b]8;;\x1b\\ ${n}.`;
    const look = () => {
      const r = host0(p).getBoundingClientRect(), sb = t.getScrollbackLength(), rows = [];
      for (let y = 0; y < t.rows; y++) {
        const text = t.buffer.active.getLine(sb + y).translateToString(true);
        const url = cellLinkAt(p, {clientX: r.left + 1.5 * t.renderer.charWidth, clientY: r.top + (y + .5) * t.renderer.charHeight})?.url || "";
        if (text.startsWith("docs") || url) rows.push(`${text.slice(5, -1)}=${url.split("/").pop()}@${y + 1}`);
      }
      return rows.join(" ");
    };
    t.resize(20, 12);
    // 1. Auto-wrap at the bottom of a scroll region (2..8): printable bytes wrap twice, scrolling rows 3 & 6 up by 2.
    feed("\x1b[r\x1b[2J" + [3, 6, 10].map(link).join(""));
    feed("\x1b[2;8r\x1b[8;1H" + "x".repeat(42));
    const autoWrap = look();

    // 2. VT (0x0b) and FF (0x0c) scroll a partial region like LF.
    feed("\x1b[r\x1b[2J" + [3, 6, 10].map(link).join(""));
    feed("\x1b[2;8r\x1b[8;1H\x0b\x0c");
    const vtFf = look();

    // 3. Full-screen alternate screen scrolling (scrollback stays 0) via LF, VT/FF, auto-wrap, and CSI S.
    feed("\x1b[r\x1b[?1049h\x1b[2J" + [3, 6, 9].map(link).join(""));
    feed(`\x1b[${t.rows};1H\n\x0b`);
    const altLf = look(), altSb = t.getScrollbackLength();
    feed(`\x1b[${t.rows};1H` + "z".repeat(22));
    const altWrap = look();
    feed("\x1b[?1049l");

    // 4. ESC c (RIS) clears osc8Rows and linkStart completely.
    feed("\x1b[r\x1b[2J" + link(3) + "\x1b]8;;https://example.org/open\x1b\\open");
    const beforeRis = [p.osc8Rows.size > 0, !!p.linkStart];
    feed("\x1bc");
    const afterRis = [p.osc8Rows.size, p.linkStart];

    // 5. reconnect sends CSI r so the WASM core resets any prior partial scroll region.
    feed("\x1b[2;5r\x1b[3;1HROW3");
    term.exited(p.id, 255);
    reconnect(p, true);
    feed("\x1b[5;1H\n");
    const afterReconnectCursorY = t.wasmTerm.getCursor().y;  // row 6 (y=5) if region was reset; stayed y=4 if core kept 2..5r

    return {autoWrap, vtFf, altLf, altSb, altWrap, beforeRis, afterRis, afterReconnectCursorY};
  });
  assert.equal(got.autoWrap, "6=6@4 10=10@10", "auto-wrap at region bottom shifts in-region links and keeps below-region links");
  assert.equal(got.vtFf, "6=6@4 10=10@10", "VT and FF scroll links in a partial region like LF");
  assert.equal(got.altSb, 0, "alternate screen keeps scrollback at 0");
  assert.equal(got.altLf, "3=3@1 6=6@4 9=9@7", "full-screen alternate-screen LF/VT shifts OSC 8 links");
  assert.equal(got.altWrap, "6=6@3 9=9@6", "full-screen alternate-screen auto-wrap shifts OSC 8 links");
  assert.deepEqual(got.beforeRis, [true, true]);
  assert.deepEqual(got.afterRis, [0, null], "ESC c clears osc8Rows and linkStart");
  assert.equal(got.afterReconnectCursorY, 5, "reconnect resets the WASM core's scroll region with CSI r");
});

test("OSC 8 resize does not merge separate same-URI links across unlinked text (1171.4)", async page => {
  const got = await page.evaluate(() => {
    const p = cur.focus, t = p.t, feed = s => term.feed(p.id, btoa(s));
    const linkAt = (absRow, col) => {
      const r = host0(p).getBoundingClientRect(), sb = t.getScrollbackLength();
      const vy = absRow - (sb - Math.floor(t.viewportY || 0));
      if (vy < 0 || vy >= t.rows) return null;
      return cellLinkAt(p, {clientX: r.left + (col + .5) * t.renderer.charWidth, clientY: r.top + (vy + .5) * t.renderer.charHeight})?.url || null;
    };
    const uri = "https://example.org/same";
    t.resize(40, 10);
    feed("\x1b[r\x1b[2J\x1b[H");
    feed(`\x1b]8;;${uri}\x1b\\first\x1b]8;;\x1b\\ plain middle \x1b]8;;${uri}\x1b\\second\x1b]8;;\x1b\\`);
    // Narrow so the row wraps, then widen back to 40 cols.
    t.resize(16, 10);
    const sbNarrow = t.getScrollbackLength();
    const narrow = [
      linkAt(sbNarrow + 0, 1),   // "first"
      linkAt(sbNarrow + 0, 8),   // "plain"
      linkAt(sbNarrow + 1, 0),   // wrapped middle text
      linkAt(sbNarrow + 1, 6),   // "second"
    ];
    t.resize(40, 10);
    const sbWide = t.getScrollbackLength();
    const wide = [
      linkAt(sbWide + 0, 1),     // "first" (cols 0..4)
      linkAt(sbWide + 0, 8),     // "plain" (cols 6..10)
      linkAt(sbWide + 0, 14),    // "middle" (cols 12..17)
      linkAt(sbWide + 0, 21),    // "second" (cols 19..24)
    ];
    // Overwrite/mutate the unlinked middle text in place: both separate links must remain valid and clickable.
    feed("\x1b[1;7HCHANGED TEXT");
    const afterMutate = [
      linkAt(sbWide + 0, 1),     // "first"
      linkAt(sbWide + 0, 8),     // "CHANGED"
      linkAt(sbWide + 0, 21),    // "second"
    ];
    return {uri, narrow, wide, afterMutate};
  });
  assert.deepEqual(got.narrow, [got.uri, null, null, got.uri], "narrowed same-URI links keep unlinked middle unclickable");
  assert.deepEqual(got.wide, [got.uri, null, null, got.uri], "widened same-URI links keep unlinked middle unclickable");
  assert.deepEqual(got.afterMutate, [got.uri, null, got.uri], "mutating unlinked middle text leaves both same-URI links valid");
});

test("OSC 8 resize sequence from #1217 never freezes WASM, strips hyperlinks from WASM, and keeps links clickable across resizes", async page => {
  const got = await page.evaluate(() => {
    const p = cur.focus, t = p.t, feed = s => term.feed(p.id, btoa(s));
    const linkAt = (absRow, col) => {
      const r = host0(p).getBoundingClientRect(), sb = t.getScrollbackLength();
      const vy = absRow - (sb - Math.floor(t.viewportY || 0));
      if (vy < 0 || vy >= t.rows) return null;
      return cellLinkAt(p, {clientX: r.left + (col + .5) * t.renderer.charWidth, clientY: r.top + (vy + .5) * t.renderer.charHeight})?.url || null;
    };
    const anyWasmHyperlink = () => {
      const buf = t.buffer.active, total = t.getScrollbackLength() + t.rows;
      for (let y = 0; y < total; y++) {
        const line = buf.getLine(y);
        if (!line) continue;
        for (const c of line.cells) if (c?.hyperlink_id) return true;
      }
      return false;
    };
    // Exact issue #1217 reproduction sequence: used to loop forever inside ghostty_terminal_resize.
    t.resize(79, 57);
    feed("\x1b[r\x1b[2J\x1b[H");
    feed("\x1b]8;;https://e.x/7\x1b\\" + "k".repeat(72) + "\x1b]8;;\x1b\\");
    const beforeResize = linkAt(t.getScrollbackLength(), 10);
    for (const [c, r] of [[159, 105], [79, 57], [159, 29], [88, 105], [159, 96], [159, 105]]) t.resize(c, r);
    const afterResize = linkAt(t.getScrollbackLength(), 71);
    const afterNarrow = (() => {
      t.resize(40, 20);
      const sb = t.getScrollbackLength();
      return [linkAt(sb, 0), linkAt(sb, 39), linkAt(sb + 1, 0), linkAt(sb + 1, 31), linkAt(sb + 1, 32)];
    })();
    const wasmAfterRepro = anyWasmHyperlink();

    // Pending wrap at the exact right edge (col cols-1) and plain overwrite / partial erases.
    t.resize(20, 10);
    feed("\x1b[r\x1b[2J\x1b[H");
    feed("123456789012345\x1b]8;;https://e.x/edge\x1b\\edges\x1b]8;;\x1b\\\r\n");
    feed("\x1b]8;;https://e.x/left\x1b\\docs\x1b]8;;\x1b\\ \x1b]8;;https://e.x/right\x1b\\docs\x1b]8;;\x1b\\");
    const sb0 = t.getScrollbackLength();
    const edgeBefore = [linkAt(sb0, 14), linkAt(sb0, 15), linkAt(sb0, 19)];
    // Plain overwrite of identical text without CSI K clears only the overwritten span.
    feed("\rdocs");
    const afterPlainOverwrite = [linkAt(sb0 + 1, 1), linkAt(sb0 + 1, 6)];
    // Partial erase CSI 0K from col 5 clears only the right span.
    feed("\x1b[2;1H\x1b]8;;https://e.x/left\x1b\\docs\x1b]8;;\x1b\\ \x1b]8;;https://e.x/right\x1b\\docs\x1b]8;;\x1b\\\x1b[2;6H\x1b[K");
    const afterPartialErase = [linkAt(sb0 + 1, 1), linkAt(sb0 + 1, 6)];

    // Split, aborted, back-to-back, and DCS-wrapped OSC 8 sequences must never leak hyperlink_id into WASM.
    const tricky = [
      "\x1b]8;;https://e.x/a\x1b[32mhi\x1b[0m",
      "\x1b]8;;https://e.x/b\x1b]8;;https://e.x/c\x07ok\x1b]8;;\x07",
      "\x1b]8;;https://e.x/d\x18aborted",
      "\x1bPtmux;\x1b\x1b]8;;https://e.x/e\x07\x1b\\dcs",
    ].join("\r\n");
    for (const ch of tricky) feed(ch);
    const wasmAfterTricky = anyWasmHyperlink();
    for (const [c, r] of [[79, 57], [159, 29], [40, 20]]) t.resize(c, r);
    return {beforeResize, afterResize, afterNarrow, wasmAfterRepro, edgeBefore, afterPlainOverwrite, afterPartialErase, wasmAfterTricky};
  });
  assert.equal(got.beforeResize, "https://e.x/7");
  assert.equal(got.afterResize, "https://e.x/7");
  assert.deepEqual(got.afterNarrow, ["https://e.x/7", "https://e.x/7", "https://e.x/7", "https://e.x/7", null]);
  assert.equal(got.wasmAfterRepro, false, "OSC 8 must never reach Ghostty WASM");
  assert.deepEqual(got.edgeBefore, [null, "https://e.x/edge", "https://e.x/edge"], "pending-wrap link includes last column");
  assert.deepEqual(got.afterPlainOverwrite, [null, "https://e.x/right"], "plain overwrite drops only overwritten link");
  assert.deepEqual(got.afterPartialErase, ["https://e.x/left", null], "CSI K drops only erased link");
  assert.equal(got.wasmAfterTricky, false, "split/aborted/DCS OSC 8 must never leak hyperlink_id into WASM");
});

(async () => {
  const browser = await launchBrowser();
  let failed = 0;
  for (const t of shard(tests).filter(t => t.name.includes(process.env.ONLY || ""))) {
    const page = await boot(browser, null, t.query);
    try { await t.fn(page); assert.deepEqual(page._errs, []); console.log("ok  ", t.name) }
    catch (e) { failed++; console.log("FAIL", t.name, "\n     ", e.message, (e.stack.match(/test_terminal.cjs:\d+/) || [""])[0]) }
    await page.close();
  }
  await browser.close(); fs.rmSync(dir, {recursive: true});
  process.exit(failed ? 1 : 0);
})();
