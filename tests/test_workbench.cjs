// The Diff workbench (app/diff.js, inlined into dashboard.html and terminal.html) and Center's workspace page controls.
//
//   NODE_PATH=…/node_modules node tests/test_workbench.cjs
//
// The browser is $CHROME, else the newest Playwright headless shell under ~/.cache/ms-playwright.
"use strict";
const path = require("path"), assert = require("assert");
const { launchBrowser } = require("./js_harness.cjs");

const PAGE = "file://" + path.join(__dirname, "../app/", "dashboard.html");
const PATCH = [
  "diff --git a/src/a.py b/src/a.py", "index 1..2 100644", "--- a/src/a.py", "+++ b/src/a.py",
  "@@ -1,4 +1,5 @@", " keep", "-old one", "-old two", "+new one", "+new <img src=x onerror=alert(1)>", "+new three", " tail",
  "diff --git a/docs/b.md b/docs/b.md", "new file", "@@ -0,0 +1,2 @@", "+# B", "+text",
].join("\n") + "\n";
const DIFF = {comparison: "branch:fixture", op: "diff", path: "/w/feat-x", mode: "branch", base: "main", head: "a".repeat(40), cut: false,
  files: [["src/a.py", "3", "2"], ["docs/b.md", "2", "0"], ["img.png", "-", "-"]], status: ["M", "A", "A"], patch: PATCH};
const puck = (name, o = {}) => ({name, path: "/w/" + name, project: "acme/widgets", goal: "Ship the feature", goal_live: "Ship the feature", state: "raised", why: "",
  progress: 0, steps: [], step_index: 0, step: "merge", owner: "me", hidden: false, action: "", changed: null, steward: false,
  agent: {state: "done", type: "claude", last: "", since: 1700000000000, task: "", tool: "", input: ""},
  mr: {iid: 7, ref: "!7", state: "opened", draft: false, web_url: "https://gitlab.example/acme/widgets/-/merge_requests/7", target_branch: "main"},
  moves: [{kind: "merge", how: "Squash", target: "main"}], puck: null, sig: name + "s", built: true, ...o});
const SNAP = {ts: 1, scanned: 1, pucks: [puck("feat-x"), puck("draft-y", {mr: {iid: 8, ref: "!8", state: "opened", draft: true}, moves: [{kind: "ready"}], agent: {state: "none", type: "codex"}}),
  puck("deploy-z", {mr: null, moves: [{kind: "signoff", step: "deploy", run: "make deploy"}], goal_live: "Deploy it (hold)", agent: {state: "waiting", type: "claude", last: "Which?"}})]};

const tests = [];
const test = (name, fn) => tests.push({name, fn});
async function boot(browser, store = {}){
  const page = await browser.newPage({viewport: {width: 1300, height: 900}});
  await page.addInitScript(store => {
    for (const [k, v] of Object.entries(store)) localStorage.setItem(k, v);
    window.__posts = [];
    window.webkit = {messageHandlers: {mc: {postMessage: m => window.__posts.push(JSON.parse(JSON.stringify(m)))}}};
  }, store);
  const errs = []; page.on("pageerror", e => errs.push(e.message)); page._errs = errs;
  await page.goto(PAGE);
  await page.evaluate(s => window.mc.update(s), SNAP);
  return page;
}
const posts = (page, cmd) => page.evaluate(c => window.__posts.filter(m => m.cmd === c), cmd);
const lastPost = async (page, cmd) => (await posts(page, cmd)).pop();
async function reply(page, o, req){
  req ??= (await lastPost(page, "tree")).req;
  assert.ok(Number.isInteger(req));
  await page.evaluate(o => window.mc.tree(o), {...o, req});
}
async function openDiff(page, name = "feat-x", o = DIFF){
  await page.evaluate(n => openPage(n), name);
  await page.click("#wp-tab-diff");
  assert.deepEqual(await lastPost(page, "tree"), {cmd: "tree", op: "diff", req: (await lastPost(page, "tree")).req, host: "", path: "/w/" + name, text: o.mode});
  await reply(page, {...o, path: "/w/" + name});
  await page.waitForSelector("#main .gldiff .dfv");
}

/* ---------- app/diff.js on its own ---------- */
test("parse and pairs: files in numstat order, hunks with old and new numbers, a binary file kept with no hunks; side by side pairs runs", async page => {
  const r = await page.evaluate(o => { const f = GLDiff.parse(o); return {paths: f.map(x => x.path), st: f.map(x => x.status), a: f[0].hunks[0].lines.map(l => [l.k, l.o, l.n]),
    pairs: GLDiff.pairs(f[0].hunks[0].lines).map(([x, y]) => [x && x.t, y && y.t]), bin: f[2].hunks.length} }, DIFF);
  assert.deepEqual(r.paths, ["src/a.py", "docs/b.md", "img.png"]); assert.deepEqual(r.st, ["M", "A", "A"]); assert.equal(r.bin, 0);
  assert.deepEqual(r.a, [[" ", 1, 1], ["-", 2, null], ["-", 3, null], ["+", null, 2], ["+", null, 3], ["+", null, 4], [" ", 4, 5]]);
  assert.deepEqual(r.pairs, [["keep", "keep"], ["old one", "new one"], ["old two", "new <img src=x onerror=alert(1)>"], [null, "new three"], ["tail", "tail"]]);
  assert.equal(await page.evaluate(() => GLDiff.payload([{f: "a", at: 2, text: " x "}, {f: "b", at: 4, end: 6, text: "y"}, {f: "c", at: 9, side: "old", text: "z"}, {f: "d", at: 1, text: "  "}],
    {mode: "head"})), "Notes on the diff (uncommitted changes):\n- a:2: x\n- b:4-6: y\n- c:9 (removed): z");
});

test("parse: a removed line that starts with \"-- \" is a line, not a file header", async page => {
  const ls = await page.evaluate(() => GLDiff.parse({files: [["a.sql", "1", "2"]], status: ["M"],
    patch: "diff --git a/a.sql b/a.sql\nindex 1..2 100644\n--- a/a.sql\n+++ b/a.sql\n@@ -1,3 +1,2 @@\n select 1;\n--- drop old rows\n-delete from t;\n+++ x\n"})[0].hunks[0].lines.map(l => l.k + l.t));
  assert.deepEqual(ls, [" select 1;", "--- drop old rows", "-delete from t;", "+++ x"]);
});

/* ---------- the Diff tab on Center's workspace page ---------- */
test("Diff tab: unified by default, patch text stays text, +/− glyphs kept; Split pairs the sides and the choice is kept", async page => {
  await openDiff(page);
  assert.equal(await page.$("#main .dfv img"), null, "patch text is text");
  assert.equal(await page.$eval("#main .dsum", e => e.textContent), "3 files · +5 −2");
  assert.deepEqual(await page.$$eval("#main .dff:first-child .dl:not(.hk)", rs => rs.map(r => r.className.replace("dl", "").trim() + "|" + r.textContent)),
    ["|1 keep", "rm|2−old one", "rm|3−old two", "ad|2+new one", "ad|3+new <img src=x onerror=alert(1)>", "ad|4+new three", "|5 tail"]);
  assert.equal(await page.$eval("#wp-tab-diff small", e => e.textContent), "3");
  assert.match(await page.$eval("#main .dff:nth-child(3)", e => e.textContent), /Binary file: not shown/);
  await page.click("#main .gldiff .seg button[data-layout=split]");
  assert.equal(await page.$$eval("#main .dff:first-child .dl2", rs => rs.length), 5, "5 side-by-side rows");
  assert.deepEqual(await page.$$eval("#main .dff:first-child .dl2", rs => [...rs[3].children].map(r => r.className)), ["dl nil", "dl ad"], "an unpaired addition has an empty left side");
  assert.equal(await page.evaluate(() => localStorage.getItem("gl.diff.layout")), "split");
  await page.evaluate(() => openPage("feat-x")); await page.click("#wp-tab-diff"); await reply(page, DIFF);
  assert.ok(await page.$("#main .gldiff.split .dl2"), "reopened in Split");
  assert.equal(await page.$eval("#main .gldiff .seg button[data-layout=split]", b => b.getAttribute("aria-checked")), "true");
  await page.click("#main .gldiff .seg button[data-layout=unified]");
  assert.equal(await page.$("#main .dl2"), null);
});

test("viewed files: a checkbox per file, an X / Y badge, folded away and kept per workspace and HEAD; a changed patch is unviewed", async page => {
  await openDiff(page);
  assert.equal(await page.$eval("#main .dvw", e => e.textContent), "0 / 3 viewed");
  await page.check("#main .dff:first-child .dvc input");
  assert.equal(await page.$eval("#main .dvw", e => e.textContent), "1 / 3 viewed");
  assert.equal(await page.$$eval("#main .dff:first-child .dl", rs => rs.length), 0, "viewed: folded away");
  assert.ok(await page.$("#main .dfb nav button.vw svg[data-icon=check]"), "the jump list marks it");
  await page.click("#main .dff:first-child .dch");  // opened again by hand
  assert.ok((await page.$$("#main .dff:first-child .dl")).length > 0);
  await page.click("#main .dfold");  // Collapse viewed off: viewed files stay open
  assert.equal(await page.evaluate(() => localStorage.getItem("gl.diff.collapse")), "0");
  await page.click("#main .dfold");
  // a reopen at the same HEAD keeps it; another HEAD, or the file's patch changing, doesn't
  await page.evaluate(() => closePage()); await openDiff(page);
  assert.equal(await page.$eval("#main .dvw", e => e.textContent), "1 / 3 viewed");
  assert.equal(await page.$eval("#main .dff:first-child .dvc input", c => c.checked), true);
  await page.click("[aria-label='Reload the diff']"); await reply(page, {...DIFF, head: "b".repeat(40)});
  assert.equal(await page.$eval("#main .dvw", e => e.textContent), "0 / 3 viewed", "a new HEAD starts over");
  await page.click("[aria-label='Reload the diff']"); await reply(page, {...DIFF, patch: DIFF.patch.replace("+new three", "+new four")});
  assert.equal(await page.$eval("#main .dvw", e => e.textContent), "0 / 3 viewed", "its patch changed since: not viewed");
  await page.click("[aria-label='Reload the diff']"); await reply(page, DIFF);
  for (const i of [1, 2, 3]) if (!(await page.$eval(`#main .dff:nth-child(${i}) .dvc input`, c => c.checked))) await page.check(`#main .dff:nth-child(${i}) .dvc input`);
  assert.equal(await page.$eval("#main .dvw", e => e.textContent), "3 / 3 viewed");
  assert.ok(await page.$("#main .dvw.all"));
  await page.uncheck("#main .dff:nth-child(2) .dvc input");
  assert.equal(await page.$eval("#main .dvw", e => e.textContent), "2 / 3 viewed");
});

test("line notes: a click opens a note, shift-click makes a range, a removed line is marked; Send goes to the agent through dash.py feedback", async page => {
  await openDiff(page);
  assert.equal(await page.$eval("#wp-dsend", b => b.disabled), true, "no notes yet");
  await page.click("#main .dff:first-child .dl.ad >> nth=0");  // new line 2
  await page.fill("#main .dn textarea", "rename this");
  assert.equal(await page.$eval("#wp-dsend", b => b.textContent), "Send 1 note to Claude");
  assert.match(await page.$eval("#main .dn .lb", e => e.textContent), /^Note to Claude on src\/a\.py:2$/);
  assert.equal(await page.$eval("#wp-dhint", e => e.textContent), "Typed into Claude's prompt and sent");
  await page.click("#main .dff:first-child .dl.ad >> nth=1");
  await page.click("#main .dff:first-child .dl.ad >> nth=2", {modifiers: ["Shift"]});
  await page.keyboard.type("split these");  // a new note takes the keyboard
  assert.equal(await page.$$eval("#main .dl.sel", rs => rs.length), 2, "the range is marked");
  await page.click("#main .dff:first-child .dl.rm >> nth=0");
  await page.keyboard.type("why drop it?");
  assert.equal(await page.$eval("#wp-dsend", b => b.textContent), "Send 3 notes to Claude");
  // the page re-renders on a snapshot: notes and their text survive
  await page.evaluate(s => window.mc.update(s), {...SNAP, ts: 2});
  assert.equal(await page.$$eval("#main .dn textarea", ts => ts.map(t => t.value).join("|")), "why drop it?|rename this|split these", "each under its line: " + await page.$$eval("#main .dn textarea", ts => ts.map(t => t.value).join("|")));
  await page.click("#wp-dsend");
  const fb = await lastPost(page, "tree");
  assert.equal(fb.op, "feedback"); assert.equal(fb.path, "/w/feat-x");
  assert.equal(fb.text, "Notes on the diff (this branch vs main):\n- src/a.py:2: rename this\n- src/a.py:3-4: split these\n- src/a.py:2 (removed): why drop it?");
  assert.equal(await page.$eval("#wp-dsend", b => b.textContent), "Sending…");
  await reply(page, {op: "feedback", path: "/w/feat-x", error: "there's unsent text in that agent's input box"});
  assert.equal(await page.$$eval("#main .dn", ns => ns.length), 3, "a failed send keeps the notes");
  assert.match(await page.textContent(".toast"), /The notes didn't send/);
  await page.click(".toast .btn.x");  // a success never covers an error showing
  await page.click("#wp-dsend");
  await reply(page, {op: "feedback", path: "/w/feat-x", ok: true, via: "pane", notes: 3});
  assert.equal(await page.$$eval("#main .dn", ns => ns.length), 0, "sent: the notes go");
  assert.match(await page.textContent(".toast"), /Sent your notes to feat-x's agent/);
});

test("an idle agent: the hint says one starts with the notes; a waiting agent blocks Send until it's answered", async page => {
  await openDiff(page, "draft-y", {...DIFF, mode: "branch"});
  await page.click("#main .dl.ad >> nth=0"); await page.fill("#main .dn textarea", "x");
  assert.equal(await page.$eval("#wp-dhint", e => e.textContent), "Starts Codex in this workspace with them");
  await page.click("#wp-dsend");
  await reply(page, {op: "feedback", path: "/w/draft-y", ok: true, via: "launch", agent: "codex", notes: 1});
  assert.match(await page.textContent(".toast"), /Started an agent in draft-y with your notes/);
  await openDiff(page, "deploy-z", {...DIFF, mode: "branch"});
  await page.click("#main .dl.ad >> nth=0"); await page.fill("#main .dn textarea", "y");
  assert.equal(await page.$eval("#wp-dsend", b => b.disabled), true, "waiting on a question: answer it first");
  assert.match(await page.$eval("#wp-dhint", e => e.textContent), /waiting on a question/);
});

test("compare mode, errors and big diffs: Uncommitted re-asks; an error offers Retry; a cut diff offers Open in the picked editor", async page => {
  await openDiff(page);
  await page.click("#main .wdiff .seg button:has-text('Uncommitted')");
  assert.deepEqual(await lastPost(page, "tree"), {cmd: "tree", op: "diff", req: (await lastPost(page, "tree")).req, host: "", path: "/w/feat-x", text: "head"});
  assert.ok(await page.$("#main .wdload"), "loading");
  await reply(page, {...DIFF, mode: "branch"});  // a late answer for the old mode is dropped
  assert.ok(await page.$("#main .wdload"));
  await reply(page, {op: "diff", path: "/w/feat-x", mode: "head", error: "not a git checkout"});
  assert.match(await page.textContent("#main .wdload.err"), /not a git checkout/);
  await page.click("#main .wdload.err button:has-text('Retry')");
  assert.deepEqual(await lastPost(page, "tree"), {cmd: "tree", op: "diff", req: (await lastPost(page, "tree")).req, host: "", path: "/w/feat-x", text: "head"});
  await page.evaluate(() => mc.editor("Zed"));  // Settings › Editor, as the app sends it
  await reply(page, {...DIFF, mode: "head", cut: true, files: [], status: [], patch: ""});
  assert.match(await page.textContent("#main .dcut.big"), /The rest is cut \(over 300 KB\)/);
  await page.click("#main .dcut.big button:has-text('Open in Zed')");
  assert.deepEqual(await lastPost(page, "edit"), {cmd: "edit", path: "/w/feat-x"});
  await page.evaluate(() => window.mc.tree({op: "edit", path: "/w/feat-x", error: "No Zed, Cursor or VS Code installed"}));
  assert.match(await page.textContent(".toast"), /Didn't open the editor/);
  assert.equal(await page.evaluate(() => localStorage.getItem("gl.diff.compare")), "head", "the compare choice is kept");
  await page.click("#wp-tab-overview");
  assert.equal(await page.$("#main .gldiff"), null, "Overview is back");
});

/* ---------- the workspace page's controls ---------- */
test("lifecycle bar: Merge arms then merges (Cancel and 5s disarm); Mark ready and Sign off follow dash.py's moves; unavailable ones say why", async page => {
  await page.evaluate(() => openPage("feat-x"));
  assert.equal(await page.$eval("#wp-merge", b => b.textContent), "Merge !7");
  assert.equal(await page.$eval("#wp-ready", b => b.disabled), true); assert.equal(await page.$eval("#wp-ready", b => b.title), "Not a draft");
  assert.equal(await page.$eval("#wp-signoff", b => b.disabled), true);
  await page.click("#wp-merge");
  assert.equal(await page.$eval("#wp-merge", b => b.textContent), "Confirm merge !7");
  assert.equal((await posts(page, "merge")).length, 0, "the first click only arms it");
  await page.click("#wp-mergeno");
  assert.equal(await page.$eval("#wp-merge", b => b.textContent), "Merge !7");
  await page.locator("#wp-merge").dblclick();
  await page.click("#wp-mergeno"); await page.focus("#wp-merge");
  for (let i = 0; i < 3; i++) await page.keyboard.down("Enter");
  await page.keyboard.up("Enter");
  assert.equal((await posts(page, "merge")).length, 0, "a double-click or a held Enter only arms it");
  await page.click("#wp-mergeno");
  // Armed merge survives an unchanged refresh, but disarms when MR or head changes (#1050)
  await page.click("#wp-merge");
  assert.equal(await page.$eval("#wp-merge", b => b.textContent), "Confirm merge !7");
  await page.evaluate(s => window.mc.update({...s, ts: s.ts + 1, scanned: s.scanned + 1}), SNAP);
  assert.equal(await page.$eval("#wp-merge", b => b.textContent), "Confirm merge !7", "unchanged refresh keeps workspace page merge armed");
  const drifted = JSON.parse(JSON.stringify(SNAP));
  drifted.pucks[0].mr.sha = "newhead999";
  drifted.pucks[0].sig = "feat-x-drifted";
  await page.evaluate(s => window.mc.update(s), drifted);
  assert.equal(await page.$eval("#wp-merge", b => b.textContent), "Merge !7", "changed head disarms workspace page merge");
  await page.click("#wp-merge");
  assert.equal((await posts(page, "merge")).length, 0, "first click after head drift only arms");
  // gone for a moment (deleted, or a same-named twin in its place), then back: the old confirmation stays spent
  await page.evaluate(s => window.mc.update({...s, pucks: s.pucks.map((p, i) => i ? p : {...p, path: "/w2/feat-x"})}), drifted);
  assert.equal(await page.$("#wp-merge"), null, "the page's own workspace is gone");
  await page.evaluate(s => window.mc.update(s), drifted);
  assert.equal(await page.$eval("#wp-merge", b => b.textContent), "Merge !7", "coming back doesn't revive the armed merge");
  await page.click("#wp-merge");
  await page.click("#wp-merge");
  assert.deepEqual(await lastPost(page, "merge"), {
    cmd: "merge", path: "/w/feat-x",
    expected: {project: "acme/widgets", iid: 7, ref: "!7", sha: "newhead999", target: "main", how: "Squash"},
  });
  assert.equal(await page.$eval("#wp-merge", b => b.disabled), true, "busy while it merges");
  await page.evaluate(() => window.mc.merged({op: "merge", path: "/w/feat-x", ok: true, ref: "!7", target: "main", how: "squash"}));
  assert.match(await page.textContent(".toast"), /Merged !7 into main/);
  await page.evaluate(() => openPage("draft-y"));
  assert.equal(await page.$eval("#wp-merge", b => b.disabled), true);
  await page.click("#wp-ready");
  assert.deepEqual(await lastPost(page, "undraft"), {cmd: "undraft", path: "/w/draft-y"});
  await page.evaluate(() => openPage("deploy-z"));
  assert.equal(await page.$eval("#wp-merge", b => b.title), "No MR yet");
  assert.equal(await page.$eval("#wp-signoff", b => b.textContent), "Deploy");
  await page.click("#wp-signoff");
  assert.deepEqual(await lastPost(page, "signoff"), {cmd: "signoff", path: "/w/deploy-z"});
});

test("Tell me when: offers what can still happen, sends the note, lists the ask and cancels it", async page => {
  await page.evaluate(() => openPage("feat-x"));
  await page.click("#wp-tell");
  const radios = () => page.$$eval(".wtell input[type=radio]", l => l.map(r => [r.value, r.checked, r.disabled]));
  assert.deepEqual(await radios(), [["agent", false, true], ["ci", false, true], ["merge", true, false]], "no agent works and no CI runs");
  await page.fill("#wp-tellnote", "Send Priya the new export link");
  await page.evaluate(s => window.mc.update(s), {...SNAP, ts: 3});
  assert.equal(await page.$eval("#wp-tellnote", t => t.value), "Send Priya the new export link", "a snapshot keeps the draft");
  await page.focus("#wp-tellnote"); await page.keyboard.press("Enter");
  const sent = await lastPost(page, "tree");
  assert.deepEqual([sent.op, sent.path, JSON.parse(sent.text)], ["tell", "/w/feat-x", {
    when: "merge",
    note: "Send Priya the new export link",
    mr: {project: "acme/widgets", ref: "!7", forge: "gitlab", web_url: "https://gitlab.example/acme/widgets/-/merge_requests/7"},
  }]);
  assert.equal(await page.$eval("#wp-tellgo", b => b.disabled), true, "sent once");
  await page.evaluate(req => window.mc.tree({op: "tell", req, path: "/w/feat-x", error: "that workspace isn't in the last scan yet"}), sent.req);
  assert.equal(await page.$eval("#wp-tellnote", t => t.value), "Send Priya the new export link", "kept after an error");
  await page.click(".toast .btn.x");
  await page.click("#wp-tellgo");
  const sent2 = await lastPost(page, "tree");
  const ask = {id: "t1", path: "/w/feat-x", when: "merge", text: "Tell me when feat-x merges", note: "Send Priya <b>the</b> link"};
  // Stale or unknown req is ignored
  await page.evaluate(a => window.mc.tree({op: "tell", req: 999999, path: "/w/feat-x", ok: true, cancelled: false, asked: [a]}), ask);
  assert.ok(await page.$(".wtell"), "unknown req ignored");
  await page.evaluate(([req, a]) => window.mc.tree({op: "tell", req, path: "/w/feat-x", ok: true, cancelled: false, asked: [a]}), [sent2.req, ask]);
  assert.equal(await page.$(".wtell"), null);
  assert.match(await page.textContent(".toast"), /I’ll tell you once/);
  await page.click("#wp-tell");
  assert.equal(await page.textContent(".wtell .asked small"), "Send Priya <b>the</b> link");
  // Cancel failure shows cancel-specific error copy; closing and reopening while in flight keeps the reopened form open
  await page.click(".wtell .asked button");
  const sentCancelFail = await lastPost(page, "tree");
  assert.deepEqual(JSON.parse(sentCancelFail.text), {cancel: "t1"});
  await page.evaluate(req => window.mc.tree({op: "tell", req, path: "/w/feat-x", error: "host offline"}), sentCancelFail.req);
  assert.match(await page.textContent(".toast"), /Couldn’t cancel that/);
  await page.click(".toast .btn.x");
  await page.click(".wtell .asked button");
  const sentCancel = await lastPost(page, "tree");
  await page.click("#wp-tellno");
  await page.click("#wp-tell");
  await page.evaluate(req => window.mc.tree({op: "tell", req, path: "/w/feat-x", ok: true, cancelled: true, asked: []}), sentCancel.req);
  assert.ok(await page.$(".wtell"), "late reply for closed form does not dismiss reopened form");
  assert.equal(await page.$(".wtell .asked"), null);
  await page.focus("#wp-tellnote"); await page.keyboard.press("Escape");
  assert.equal(await page.$(".wtell"), null, "Esc closes it");
  assert.ok(await page.$("#wp-tell"), "and the page stays");
  await page.evaluate(() => openPage("deploy-z"));
  await page.click("#wp-tell");
  assert.equal(await page.$eval("#wp-tellgo", b => b.disabled), true, "nothing here can happen yet");
});

test("Tell me when: preserves radio focus, never silently switches event on refresh, and keeps hosts separate", async page => {
  const live = {
    ...SNAP, ts: 10,
    pucks: [
      {...SNAP.pucks[0], _runHost: "host-a", agent: {state: "working"}, mr: {...SNAP.pucks[0].mr, pipeline: "running"}},
      {...SNAP.pucks[0], name: "feat-b", _runHost: "host-b", agent: {state: "idle"}},
    ],
    asked: [{id: "tb", path: "/w/feat-x", _runHost: "host-b", when: "merge", text: "Tell me when feat-b merges", note: "host-b secret"}],
  };
  await page.evaluate(s => { window.mc.update(s); openPage("feat-x"); }, live);
  await page.click("#wp-tell");
  assert.equal(await page.$(".wtell .asked"), null, "host-b ask does not show on host-a");
  await page.focus("#wp-tell-agent");
  await page.keyboard.press("ArrowRight");
  assert.equal(await page.evaluate(() => document.activeElement.id), "wp-tell-ci", "arrow key keeps focus on radio");
  assert.equal(await page.$eval("#wp-tell-ci", r => r.checked), true);
  // Snapshot arrives where CI finished while user is typing a note: must NOT silently switch to merge
  await page.fill("#wp-tellnote", "check CI logs");
  const ciDone = {...live, ts: 11, pucks: [{...live.pucks[0], mr: {...live.pucks[0].mr, pipeline: "success"}}, live.pucks[1]]};
  await page.evaluate(s => window.mc.update(s), ciDone);
  assert.equal(await page.$eval("#wp-tellgo", b => b.disabled), true, "does not silently flip to another event");
  assert.match(await page.textContent(".wtell small"), /No CI is running/);
  // If every choice becomes disabled while open, say nothing can happen yet (not "Pick another event.")
  const allDone = {...live, ts: 12, pucks: [{...live.pucks[0], agent: {state: "idle"}, mr: {...live.pucks[0].mr, pipeline: "success", state: "merged"}}, live.pucks[1]]};
  await page.evaluate(s => window.mc.update(s), allDone);
  assert.equal(await page.textContent(".wtell small"), "Nothing here can happen yet.");
  await page.evaluate(s => window.mc.update(s), ciDone);
  // Explicitly pick merge and save on host-a: host-b's ask on the same path must stay intact
  await page.click("#wp-tell-merge");
  await page.click("#wp-tellgo");
  await page.evaluate(() => window.mc.tree({op: "tell", host: "host-a", path: "/w/feat-x", ok: true,
    asked: [{id: "ta", path: "/w/feat-x", when: "merge", text: "Tell me when feat-x merges", note: "host-a note"}]}));
  const asked = await page.evaluate(() => ui.snap.asked);
  assert.equal(asked.length, 2, "both hosts' asks kept");
  assert.deepEqual(asked.map(a => [a.id, a._runHost]).sort(), [["ta", "host-a"], ["tb", "host-b"]]);
  // Heartbeat preserves optimistic ui.raw.asked, and asked-only snapshots refresh an open workspace page
  await page.evaluate(() => window.mc.heartbeat({ts: 13}));
  assert.equal(await page.$eval("#wp-tell", b => b.classList.contains("on")), true, "heartbeat keeps ask state");
  await page.click("#wp-tell");
  assert.equal(await page.textContent(".wtell .asked small"), "host-a note");
  await page.evaluate(s => window.mc.update({...s, ts: 14, asked: [{id: "ta", path: "/w/feat-x", _runHost: "host-a", when: "merge", text: "Tell me when feat-x merges", note: "updated externally"}]}), ciDone);
  assert.equal(await page.textContent(".wtell .asked small"), "updated externally", "asked-only snapshot updates open page");
  // A delayed reply from another host sharing the same path does not close this host's open form
  await page.evaluate(() => window.mc.tree({op: "tell", host: "host-b", path: "/w/feat-x", ok: true, cancelled: true, asked: []}));
  assert.ok(await page.$(".wtell"), "other host's reply keeps host-a form open");
  // Correlated req replies: an out-of-order older save reply arriving after a newer cancel must not restore the cancelled ask
  await page.click("#wp-tell-merge");
  await page.fill("#wp-tellnote", "new note");
  await page.click("#wp-tellgo");
  const req1 = (await lastPost(page, "tree")).req;
  assert.ok(Number.isInteger(req1), "tell request carries numeric req");
  await page.click("#wp-tellno");
  await page.click("#wp-tell");
  await page.click(".wtell .asked button");
  const req2 = (await lastPost(page, "tree")).req;
  assert.ok(req2 > req1, "cancel request gets a higher req");
  await page.evaluate(r => window.mc.tree({op: "tell", req: r, host: "host-a", path: "/w/feat-x", ok: true, cancelled: true, asked: []}), req2);
  assert.equal((await page.evaluate(() => ui.snap.asked.filter(a => a._runHost === "host-a"))).length, 0, "cancel cleared host-a ask");
  await page.evaluate(r => window.mc.tree({op: "tell", req: r, host: "host-a", path: "/w/feat-x", ok: true, cancelled: false,
    asked: [{id: "ta", path: "/w/feat-x", when: "merge", text: "Tell me when feat-x merges", note: "stale save"}]}), req1);
  assert.equal((await page.evaluate(() => ui.snap.asked.filter(a => a._runHost === "host-a"))).length, 0, "delayed save does not restore cancelled ask");
  assert.equal((await page.evaluate(() => ui.raw.asked.filter(a => a._runHost === "host-a"))).length, 0, "delayed save does not restore raw asked");
});

test("Tell me when: delayed save reply never overwrites a newer snapshot or heartbeat", async page => {
  // 1. Server-ordered asked_rev: delayed save (asked_rev: 1) after newer snapshot without the ask (asked_rev: 2)
  await page.evaluate(s => { window.mc.update({...s, ts: 20, asked_rev: 0}); openPage("feat-x"); }, SNAP);
  await page.click("#wp-tell");
  await page.fill("#wp-tellnote", "delayed note");
  await page.click("#wp-tellgo");
  const req1 = (await lastPost(page, "tree")).req;
  // Second client cancels the saved ask; snapshot arrives at asked_rev 2 without it
  await page.evaluate(s => window.mc.update({...s, ts: 21, asked_rev: 2, asked: []}), SNAP);
  // Delayed save reply arrives at asked_rev 1, followed by a heartbeat
  await page.evaluate(r => window.mc.tree({op: "tell", req: r, path: "/w/feat-x", ok: true, cancelled: false, asked_rev: 1,
    asked: [{id: "t-stale", path: "/w/feat-x", when: "merge", text: "Tell me when feat-x merges", note: "delayed note"}]}), req1);
  await page.evaluate(() => window.mc.heartbeat({ts: 22}));
  assert.equal(await page.$eval("#wp-tell", b => b.classList.contains("on")), false, "button stays off after delayed save and heartbeat");
  assert.deepEqual(await page.evaluate(() => ui.snap.asked || []), [], "snapshot asked stays empty");
  assert.deepEqual(await page.evaluate(() => ui.raw.asked || []), [], "raw asked stays empty");
  await page.click("#wp-tell");
  assert.equal(await page.$(".wtell .asked"), null, "Cancel does not return for dropped ask");

  // 2. Older periodic snapshot (asked_rev: 2) arriving while save (asked_rev: 3) is in flight does NOT block the newer save
  await page.fill("#wp-tellnote", "fresh note");
  await page.click("#wp-tellgo");
  const req2 = (await lastPost(page, "tree")).req;
  await page.evaluate(s => window.mc.update({...s, ts: 23, asked_rev: 2, asked: []}), SNAP);
  await page.evaluate(r => window.mc.tree({op: "tell", req: r, path: "/w/feat-x", ok: true, cancelled: false, asked_rev: 3,
    asked: [{id: "t-fresh", path: "/w/feat-x", when: "merge", text: "Tell me when feat-x merges", note: "fresh note"}]}), req2);
  await page.evaluate(() => window.mc.heartbeat({ts: 24}));
  assert.equal(await page.$eval("#wp-tell", b => b.classList.contains("on")), true, "newer save reply still lights button over older snapshot");

  // 3. Fixture snapshot without asked_rev: delayed save reply (even carrying asked_rev) after a newer fixture snapshot is ignored
  await page.evaluate(s => window.mc.update({...s, ts: 25, asked: []}), SNAP);
  await page.click("#wp-tell");
  await page.fill("#wp-tellnote", "fixture delayed");
  await page.click("#wp-tellgo");
  const req3 = (await lastPost(page, "tree")).req;
  await page.evaluate(s => window.mc.update({...s, ts: 26, asked: []}), SNAP);
  await page.evaluate(r => window.mc.tree({op: "tell", req: r, path: "/w/feat-x", ok: true, cancelled: false, asked_rev: 4,
    asked: [{id: "t-fix", path: "/w/feat-x", when: "merge", text: "Tell me when feat-x merges", note: "fixture delayed"}]}), req3);
  await page.evaluate(() => window.mc.heartbeat({ts: 27}));
  assert.equal(await page.$eval("#wp-tell", b => b.classList.contains("on")), false, "fixture snapshot wins over delayed save reply");
  await page.click("#wp-tell");
  assert.equal(await page.$(".wtell .asked"), null, "Cancel stays gone on fixture snapshot");
  await page.click("#wp-tellno");

  // 4. Multi-host halves: per-host asked_rev rejects host-a's stale reply without blocking host-b's newer reply
  const dual = {
    ...SNAP, ts: 30,
    pucks: [
      {...SNAP.pucks[0], _runHost: "host-a"},
      {...SNAP.pucks[0], name: "feat-b", path: "/w/feat-b", _runHost: "host-b"},
    ],
    halves: [
      {host: "host-a", ts: 30, scanned: 30, asked_rev: 0},
      {host: "host-b", ts: 30, scanned: 30, asked_rev: 0},
    ],
    asked: [],
  };
  await page.evaluate(s => { window.mc.update(s); openPage("feat-x"); }, dual);
  await page.click("#wp-tell");
  await page.fill("#wp-tellnote", "a delayed");
  await page.click("#wp-tellgo");
  const reqA = (await lastPost(page, "tree")).req;
  const dualAfterCancel = {
    ...dual, ts: 31,
    halves: [
      {host: "host-a", ts: 31, scanned: 31, asked_rev: 2},
      {host: "host-b", ts: 31, scanned: 31, asked_rev: 0},
    ],
    asked: [],
  };
  await page.evaluate(s => window.mc.update(s), dualAfterCancel);
  await page.evaluate(r => window.mc.tree({op: "tell", req: r, host: "host-a", path: "/w/feat-x", ok: true, cancelled: false, asked_rev: 1,
    asked: [{id: "ta-old", path: "/w/feat-x", when: "merge", text: "Tell me when feat-x merges", note: "a delayed"}]}), reqA);
  assert.equal(await page.$eval("#wp-tell", b => b.classList.contains("on")), false, "host-a stale reply ignored under halves");
  await page.evaluate(() => openPage("feat-b"));
  await page.click("#wp-tell");
  await page.fill("#wp-tellnote", "b fresh");
  await page.click("#wp-tellgo");
  const reqB = (await lastPost(page, "tree")).req;
  await page.evaluate(r => window.mc.tree({op: "tell", req: r, host: "host-b", path: "/w/feat-b", ok: true, cancelled: false, asked_rev: 1,
    asked: [{id: "tb-new", path: "/w/feat-b", when: "merge", text: "Tell me when feat-b merges", note: "b fresh"}]}), reqB);
  assert.equal(await page.$eval("#wp-tell", b => b.classList.contains("on")), true, "host-b newer reply applies under halves");

  // 5. Out-of-order replies across two workspaces on the same host preserve BOTH asks
  const twoWs = {
    ...SNAP, ts: 40, asked_rev: 0, asked: [],
    pucks: [
      SNAP.pucks[0],
      {...SNAP.pucks[0], name: "feat-y", path: "/w/feat-y"},
    ],
  };
  await page.evaluate(s => { window.mc.update(s); openPage("feat-x"); }, twoWs);
  await page.click("#wp-tell");
  await page.fill("#wp-tellnote", "note A");
  await page.click("#wp-tellgo");
  const reqWsA = (await lastPost(page, "tree")).req;
  await page.evaluate(() => openPage("feat-y"));
  await page.click("#wp-tell");
  await page.fill("#wp-tellnote", "note B");
  await page.click("#wp-tellgo");
  const reqWsB = (await lastPost(page, "tree")).req;
  const askA = {id: "ta-1", path: "/w/feat-x", when: "merge", text: "Tell me when feat-x merges", note: "note A"};
  const askB = {id: "tb-2", path: "/w/feat-y", when: "merge", text: "Tell me when feat-y merges", note: "note B"};
  // B's revision 2 reply (containing full host asked [askB, askA]) arrives BEFORE A's revision 1 reply
  await page.evaluate(([r, list]) => window.mc.tree({op: "tell", req: r, path: "/w/feat-y", ok: true, cancelled: false, asked_rev: 2, asked: list}), [reqWsB, [askB, askA]]);
  await page.evaluate(([r, list]) => window.mc.tree({op: "tell", req: r, path: "/w/feat-x", ok: true, cancelled: false, asked_rev: 1, asked: list}), [reqWsA, [askA]]);
  assert.deepEqual((await page.evaluate(() => (ui.snap.asked || []).map(a => a.id).sort())), ["ta-1", "tb-2"], "both workspaces' asks preserved when replies reorder");

  // 6. Older in-flight snapshot (asked_rev: 2) arriving AFTER a newer cancel reply (asked_rev: 3) does NOT resurrect the ask
  await page.click("#wp-tell");
  await page.click(".wtell .asked button");
  const reqCancelB = (await lastPost(page, "tree")).req;
  await page.evaluate(([r, list]) => window.mc.tree({op: "tell", req: r, path: "/w/feat-y", ok: true, cancelled: true, asked_rev: 3, asked: list}), [reqCancelB, [askA]]);
  await page.evaluate(([s, list]) => window.mc.update({...s, ts: 41, asked_rev: 2, asked: list}), [twoWs, [askB, askA]]);
  await page.evaluate(() => window.mc.heartbeat({ts: 42}));
  assert.equal(await page.$eval("#wp-tell", b => b.classList.contains("on")), false, "older snapshot cannot resurrect cancelled ask");
  assert.deepEqual((await page.evaluate(() => (ui.snap.asked || []).map(a => a.id))), ["ta-1"], "stale rev-2 snapshot keeps rev-3 state");

  // 7. Delayed unversioned reply after a versioned snapshot is rejected, and reused-workspace PR labels disambiguate Cancel buttons
  await page.evaluate(s => { window.mc.update({...s, ts: 50, asked_rev: 5, asked: []}); openPage("feat-x"); }, SNAP);
  await page.click("#wp-tell");
  await page.click("#wp-tellgo");
  const reqUnver = (await lastPost(page, "tree")).req;
  await page.evaluate(s => window.mc.update({...s, ts: 51, asked_rev: 6, asked: []}), SNAP);
  await page.evaluate(r => window.mc.tree({op: "tell", req: r, path: "/w/feat-x", ok: true, cancelled: false,
    asked: [{id: "t-unver", path: "/w/feat-x", when: "merge", text: "Tell me when feat-x merges", note: "old"}]}), reqUnver);
  assert.equal(await page.$eval("#wp-tell", b => b.classList.contains("on")), false, "unversioned delayed reply rejected after versioned snapshot");
  await page.evaluate(s => window.mc.update({...s, ts: 52, asked_rev: 7, asked: [
    {id: "t-p7", path: "/w/feat-x", when: "merge", text: "Tell me when feat-x merges", note: "", mr: "acme/widgets#7", mr_host: "github.com"},
    {id: "t-p8", path: "/w/feat-x", when: "merge", text: "Tell me when feat-x merges", note: "", mr: "acme/widgets#8", mr_host: "github.com"},
  ]}), SNAP);
  await page.click("#wp-tell");
  const labels = await page.$$eval(".wtell .asked", rows => rows.map(r => [r.querySelector("span").textContent, r.querySelector("button").getAttribute("aria-label")]));
  assert.deepEqual(labels, [["It merges (#7)", "Cancel: It merges (#7)"], ["It merges (#8)", "Cancel: It merges (#8)"]], "reused workspace asks disambiguate by PR");
  // Same org/repo#7 on two different forge hosts disambiguates by forge host
  await page.evaluate(s => window.mc.update({...s, ts: 53, asked_rev: 8, asked: [
    {id: "t-h1", path: "/w/feat-x", when: "merge", text: "Tell me when feat-x merges", note: "", mr: "acme/widgets#7", mr_host: "github.com"},
    {id: "t-h2", path: "/w/feat-x", when: "merge", text: "Tell me when feat-x merges", note: "", mr: "acme/widgets#7", mr_host: "git.corp.test"},
  ]}), SNAP);
  const hostLabels = await page.$$eval(".wtell .asked", rows => rows.map(r => [r.querySelector("span").textContent, r.querySelector("button").getAttribute("aria-label")]));
  assert.deepEqual(hostLabels, [
    ["It merges (acme/widgets#7 \u00b7 github.com)", "Cancel: It merges (acme/widgets#7 \u00b7 github.com)"],
    ["It merges (acme/widgets#7 \u00b7 git.corp.test)", "Cancel: It merges (acme/widgets#7 \u00b7 git.corp.test)"],
  ], "same-project PRs on different forge hosts disambiguate by host");

  // 8. Switching from single-host snapshot to merged halves preserves a cancel reply's revision protection
  const singleAsk = {id: "t-mig", path: "/w/feat-x", when: "merge", text: "Tell me when feat-x merges", note: "drop me"};
  await page.evaluate(([s, a]) => { window.mc.update({...s, ts: 60, asked_rev: 1, asked: [a]}); openPage("feat-x"); }, [SNAP, singleAsk]);
  await page.click("#wp-tell");
  await page.click(".wtell .asked button");
  const reqMig = (await lastPost(page, "tree")).req;
  // Reply carries real host "devbox" while board is still single-host
  await page.evaluate(r => window.mc.tree({op: "tell", req: r, host: "devbox", path: "/w/feat-x", ok: true, cancelled: true, asked_rev: 2, asked: []}), reqMig);
  // Secondary host connects and mergeSnapshots emits devbox's cached rev-1 half beside local
  await page.evaluate(([s, a]) => window.mc.update({
    ...s, ts: 61,
    pucks: [{...s.pucks[0], _runHost: "devbox"}, {...s.pucks[0], name: "loc-w", path: "/w/loc", _runHost: "local"}],
    halves: [{host: "devbox", ts: 61, scanned: 61, asked_rev: 1}, {host: "local", ts: 61, scanned: 61, asked_rev: 0}],
    asked: [{...a, _runHost: "devbox"}],
  }), [SNAP, singleAsk]);
  assert.deepEqual(await page.evaluate(() => ui.snap.asked || []), [], "single-to-merged transition keeps cancelled ask gone in snapshot");
  await page.evaluate(() => openPage("feat-x"));
  assert.equal(await page.$eval("#wp-tell", b => b.classList.contains("on")), false, "single-to-merged transition keeps cancelled ask gone");
});

test("Tell me when: sends displayed MR target for CI and merge (not agent) and keeps form open on mismatch error", async page => {
  const ghLive = {
    ...SNAP, ts: 70, asked_rev: 0, asked: [],
    pucks: [
      puck("feat-x", {
        project: "Octo/Widgets",
        forge: "github",
        agent: {state: "working", type: "claude", last: "", since: 1700000000000, task: "", tool: "", input: ""},
        mr: {iid: 42, ref: "#42", state: "opened", pipeline: "running", web_url: "https://WWW.GITHUB.COM/Octo/Widgets/pull/42"},
      }),
    ],
  };
  await page.evaluate(s => { window.mc.update(s); openPage("feat-x"); }, ghLive);
  await page.click("#wp-tell");
  // Agent watch sends no MR target
  await page.click("#wp-tell-agent");
  await page.fill("#wp-tellnote", "agent note");
  await page.click("#wp-tellgo");
  const sentAgent = await lastPost(page, "tree");
  assert.deepEqual(JSON.parse(sentAgent.text), {when: "agent", note: "agent note"});
  await page.evaluate(r => window.mc.tree({op: "tell", req: r, path: "/w/feat-x", ok: true, cancelled: false, asked_rev: 1,
    asked: [{id: "t-ag", path: "/w/feat-x", when: "agent", text: "Tell me when feat-x’s agent stops", note: "agent note"}]}), sentAgent.req);
  // CI watch sends displayed MR project, ref, forge, and canonicalized host; mismatch error keeps draft and form open
  await page.click("#wp-tell");
  await page.click("#wp-tell-ci");
  await page.fill("#wp-tellnote", "watch #42 CI");
  await page.click("#wp-tellgo");
  const sentCi = await lastPost(page, "tree");
  assert.deepEqual(JSON.parse(sentCi.text), {
    when: "ci",
    note: "watch #42 CI",
    mr: {project: "Octo/Widgets", ref: "#42", forge: "github", web_url: "https://WWW.GITHUB.COM/Octo/Widgets/pull/42"},
  });
  await page.evaluate(r => window.mc.tree({op: "tell", req: r, path: "/w/feat-x", error: "Workspace now shows #99, not #42 — refresh and try again"}), sentCi.req);
  assert.ok(await page.$(".wtell"), "form stays open on mismatch rejection");
  assert.equal(await page.$eval("#wp-tellnote", t => t.value), "watch #42 CI", "draft kept on mismatch rejection");
  assert.match(await page.textContent(".toast"), /Workspace now shows #99, not #42/);
  await page.click(".toast .btn.x");
  // When mr.ref is absent on a GitHub row with iid, tellMrTarget matches the displayed mrRef() rather than fabricating #7
  const noRef = {
    ...SNAP, ts: 71, asked_rev: 1, asked: [],
    pucks: [
      puck("feat-x", {
        project: "Octo/Widgets",
        forge: "github",
        mr: {iid: 7, state: "opened", pipeline: "running", web_url: "https://[2001:0db8::1]/Octo/Widgets/pull/7"},
      }),
    ],
  };
  await page.evaluate(s => window.mc.update(s), noRef);
  await page.click("#wp-tell-merge");
  await page.fill("#wp-tellnote", "displayed ref");
  await page.click("#wp-tellgo");
  const sentNoRef = await lastPost(page, "tree");
  assert.deepEqual(JSON.parse(sentNoRef.text), {
    when: "merge",
    note: "displayed ref",
    mr: {project: "Octo/Widgets", ref: "!7", forge: "github", web_url: "https://[2001:0db8::1]/Octo/Widgets/pull/7"},
  });
});

test("Edit goal: inline, Save sends tree goal, Esc cancels without leaving the page; an error keeps the draft", async page => {
  await page.evaluate(() => openPage("feat-x"));
  await page.click("#wp-goal");
  assert.equal(await page.$eval("#wp-goaltext", t => t.value), "Ship the feature");
  assert.equal(await page.evaluate(() => document.activeElement.id), "wp-goaltext");
  await page.fill("#wp-goaltext", "Ship the feature, then tidy");
  await page.evaluate(s => window.mc.update(s), {...SNAP, ts: 3});  // a snapshot re-renders the page: the draft and focus stay
  assert.equal(await page.$eval("#wp-goaltext", t => t.value), "Ship the feature, then tidy");
  assert.equal(await page.evaluate(() => document.activeElement.id), "wp-goaltext");
  await page.keyboard.press("Control+Enter");
  assert.deepEqual(await lastPost(page, "tree"), {cmd: "tree", op: "goal", path: "/w/feat-x", text: "Ship the feature, then tidy"});
  await page.evaluate(() => window.mc.tree({op: "goal", path: "/w/feat-x", error: "no workspace at /w/feat-x"}));
  assert.equal(await page.$eval("#wp-goaltext", t => t.value), "Ship the feature, then tidy", "kept after an error");
  await page.click(".toast .btn.x");
  await page.click("#wp-goalsave");
  await page.evaluate(() => window.mc.tree({op: "goal", path: "/w/feat-x", ok: true}));
  assert.equal(await page.$("#wp-goaltext"), null);
  assert.match(await page.textContent(".toast"), /Goal saved/);
  await page.click("#wp-goal"); await page.focus("#wp-goaltext"); await page.keyboard.press("Escape");
  assert.equal(await page.$("#wp-goaltext"), null, "Esc cancels the edit");
  assert.ok(await page.$("#wp-goal"), "and the page stays");
  // a half-written goal is there again after a look at another workspace; one that saves meanwhile isn't
  await page.click("#wp-goal"); await page.fill("#wp-goaltext", "Half a thought");
  await page.evaluate(() => { openPage("deploy-z"); openPage("feat-x") });
  assert.equal(await page.$eval("#wp-goaltext", t => t.value), "Half a thought");
  await page.click("#wp-goalsave");
  await page.evaluate(() => { openPage("deploy-z"); window.mc.tree({op: "goal", path: "/w/feat-x", ok: true}); openPage("feat-x") });
  assert.equal(await page.$("#wp-goaltext"), null);
  await page.click("#wp-goal"); assert.equal(await page.$eval("#wp-goaltext", t => t.value), "Half a thought", "saved from another page: the new goal"); await page.keyboard.press("Escape");
});

test("Steward, Park and Hold toggle with their state; Hold goes through tree hold and shows from the goal", async page => {
  await page.evaluate(() => openPage("feat-x"));
  assert.equal(await page.$eval("#wp-steward", b => b.getAttribute("aria-pressed")), "false");
  await page.click("#wp-steward");
  assert.deepEqual(await lastPost(page, "steward"), {cmd: "steward", op: "on", name: "feat-x", path: "/w/feat-x"});
  await page.evaluate(() => window.mc.steward({op: "on", name: "feat-x", steward: true}));
  await page.click("#wp-park");
  assert.deepEqual(await lastPost(page, "park"), {cmd: "park", name: "feat-x", on: true, path: "/w/feat-x"});
  assert.equal(await page.$eval("#wp-park", b => [b.getAttribute("aria-pressed"), b.textContent].join()), "true,Parked");
  assert.equal(await page.$eval("#wp-hold", b => [b.getAttribute("aria-pressed"), b.textContent].join()), "false,Hold");
  await page.click("#wp-hold");
  assert.deepEqual(await lastPost(page, "tree"), {cmd: "tree", op: "hold", path: "/w/feat-x", text: "on"});
  assert.equal(await page.$eval("#wp-hold", b => b.disabled), true, "busy until it answers");
  await page.evaluate(() => window.mc.tree({op: "hold", path: "/w/feat-x", ok: true, goal: "Ship the feature (hold)", hold: true}));
  assert.equal(await page.$eval("#wp-hold", b => [b.getAttribute("aria-pressed"), b.textContent, b.disabled].join()), "true,Held,false");
  await page.evaluate(() => openPage("deploy-z"));  // held in its goal; no open MR: Steward has nothing to watch
  assert.equal(await page.$eval("#wp-hold", b => b.getAttribute("aria-pressed")), "true");
  assert.equal(await page.$eval("#wp-steward", b => b.disabled), true);
  await page.click("#wp-hold");
  assert.deepEqual(await lastPost(page, "tree"), {cmd: "tree", op: "hold", path: "/w/deploy-z", text: "off"});
});

test("Delete: tree info first, its risks listed, Delete anyway forces with the teardown; a clean tree deletes plainly and the page closes", async page => {
  await page.evaluate(() => openPage("feat-x"));
  await page.click("#wp-del");
  assert.deepEqual(await lastPost(page, "tree"), {cmd: "tree", op: "info", path: "/w/feat-x"});
  assert.match(await page.textContent("#main .wdel"), /Checking what would be lost/);
  await page.evaluate(() => window.mc.tree({op: "info", path: "/w/feat-x", dirty: 3, untracked: 1, unpushed: 2, files: [["M", "a.py"], ["M", "b.py"], ["??", "new.txt"]],
    commits: ["abc fix", "def more"], outside: null, teardown: "make down"}));
  assert.deepEqual(await page.$$eval("#main .wdel .lost b", bs => bs.map(b => b.textContent)),
    ["2 uncommitted changes", "1 untracked file", "2 unpushed commits: the branch keeps them"]);
  assert.match(await page.textContent("#main .wdel"), /a\.py, b\.py/);
  assert.match(await page.textContent("#main .wdel"), /make down/);
  await page.click("#wp-delyes");
  assert.deepEqual(await lastPost(page, "tree"), {cmd: "tree", op: "rm", req: (await lastPost(page, "tree")).req, host: "", path: "/w/feat-x", force: true, text: "make down"});
  await reply(page, {op: "rm", path: "/w/feat-x", error: "worktree is locked"});
  assert.match(await page.textContent(".toast"), /Couldn't delete feat-x/);
  assert.equal(await page.$eval("#wp-delyes", b => b.disabled), false, "it can try again");
  await page.click(".toast .btn.x");
  await page.click("#wp-delno");
  assert.equal(await page.$("#main .wdel"), null);
  // clean: a plain Delete; rm then finds a risk (a race): it asks again with rm's words; then it goes and the page closes
  await page.click("#wp-del");
  await page.evaluate(() => window.mc.tree({op: "info", path: "/w/feat-x", dirty: 0, untracked: 0, unpushed: 0, files: [], commits: []}));
  assert.match(await page.textContent("#main .wdel"), /Clean and pushed: nothing is lost/);
  assert.equal(await page.$eval("#wp-delyes", b => b.textContent), "Delete");
  await page.click("#wp-delyes");
  assert.deepEqual(await lastPost(page, "tree"), {cmd: "tree", op: "rm", req: (await lastPost(page, "tree")).req, host: "", path: "/w/feat-x"});
  await reply(page, {op: "rm", path: "/w/feat-x", risks: ["it's pinned"]});
  assert.deepEqual(await page.$$eval("#main .wdel .lost b", bs => bs.map(b => b.textContent)), ["It's pinned"]);
  await page.click("#wp-delyes");
  assert.deepEqual(await lastPost(page, "tree"), {cmd: "tree", op: "rm", req: (await lastPost(page, "tree")).req, host: "", path: "/w/feat-x", force: true});
  await reply(page, {op: "rm", path: "/w/feat-x", ok: true});
  assert.equal(await page.evaluate(() => ui.page), null, "the page closes");
  assert.match(await page.textContent(".toast"), /Deleted feat-x/);
});

test("replies for another workspace's page don't land on this one; dark mode renders the workbench with tokens only", async page => {
  await openDiff(page);
  await page.evaluate(() => window.mc.tree({op: "goal", path: "/w/other", ok: true}));
  await page.evaluate(() => window.mc.tree({op: "info", path: "/w/other", dirty: 1}));
  assert.equal(await page.$("#main .wdel"), null);
  await reply(page, {op: "diff", path: "/w/other", mode: "branch", files: [], patch: ""});
  assert.equal(await page.$$eval("#main .dff", s => s.length), 3, "still feat-x's diff");
  await page.emulateMedia({colorScheme: "dark"});
  const bg = await page.$eval("#main .dl.ad", e => getComputedStyle(e).backgroundColor), fg = await page.$eval("#main .dl.ad", e => getComputedStyle(e).color);
  assert.notEqual(bg, fg); assert.notEqual(bg, "rgba(0, 0, 0, 0)", "diff.add has a fill");
});

test("edge cases: renamed files don't duplicate, split context notes survive layout switch, removing one range keeps others, empty goal/hold clears live state", async page => {
  // renamed file in numstat matches diff --git destination without duplicating the file or viewed count
  const renPatch = "diff --git a/dir/old.py b/dir/new.py\nsimilarity index 80%\nrename from dir/old.py\nrename to dir/new.py\n@@ -1,2 +1,2 @@\n same\n-old\n+new\n";
  const renDiff = {op: "diff", path: "/w/feat-x", mode: "branch", base: "main", head: "c".repeat(40), cut: false,
    files: [["dir/{old.py => new.py}", "1", "1"]], status: ["R"], patch: renPatch};
  await openDiff(page, "feat-x", renDiff);
  assert.equal(await page.$$eval("#main .dff", s => s.length), 1, "renamed file appears once");
  assert.equal(await page.$eval("#main .dff .fp", e => e.textContent), "dir/{old.py => new.py}");
  assert.equal(await page.$eval("#main .dvw", e => e.textContent), "0 / 1 viewed");
  await page.click("#main .dl.ad"); await page.fill("#main .dn textarea", "check rename");
  assert.match(await page.$eval("#main .dn .lb", e => e.textContent), /dir\/new\.py:2$/, "note anchors to destination path");

  // split mode: clicking a context line on the left side anchors as normal line (not removed) and survives switching to Unified
  await openDiff(page, "feat-x", DIFF);
  assert.equal(await page.inputValue(".drafts textarea"), "check rename");
  await page.click(".drafts button:has-text('Remove')");
  await page.click("#main .gldiff .seg button[data-layout=split]");
  await page.click("#main .dff:first-child .dl2 >> nth=0 >> .dl >> nth=0");  // left side of context line 1
  await page.fill("#main .dn textarea", "context note");
  assert.equal(await page.$eval("#main .dn .lb", e => e.textContent), "Note to Claude on src/a.py:1");
  await page.click("#main .gldiff .seg button[data-layout=unified]");
  assert.equal(await page.$$eval("#main .dn textarea", ts => ts.map(t => t.value)).then(a => a.includes("context note")), true, "context note survives Split -> Unified");

  // removing one range note preserves .sel highlight on a second range note
  await page.click("#main .dff:first-child .dl.ad >> nth=0");
  await page.click("#main .dff:first-child .dl.ad >> nth=1", {modifiers: ["Shift"]});
  await page.keyboard.type("range one");
  await page.click("#main .dff:first-child .dl.rm >> nth=0");
  await page.click("#main .dff:first-child .dl.rm >> nth=1", {modifiers: ["Shift"]});
  await page.keyboard.type("range two");
  assert.equal(await page.$$eval("#main .dl.sel", rs => rs.length), 4, "both ranges highlighted");
  await page.click("#main .dn:has(textarea) >> nth=1 >> button:has-text('Remove')");  // remove range one
  assert.equal(await page.$$eval("#main .dl.sel", rs => rs.length), 2, "remaining range stays highlighted");

  // clearing a goal or releasing a hold-only goal clears pageGoal and mrFacts instead of falling back to stale p.goal
  await page.evaluate(() => {
    const p = puckOf("deploy-z"); p.goal = "(hold)"; p.goal_live = "(hold)";
    const raw = puckOf("deploy-z", true); if (raw) { raw.goal = "(hold)"; raw.goal_live = "(hold)" }
    openPage("deploy-z");
  });
  assert.equal(await page.$eval("#wp-hold", b => b.getAttribute("aria-pressed")), "true");
  await page.click("#wp-hold");
  await page.evaluate(() => window.mc.tree({op: "hold", path: "/w/deploy-z", ok: true, goal: "", hold: false}));
  assert.equal(await page.$eval("#wp-hold", b => b.getAttribute("aria-pressed")), "false", "empty goal_live doesn't fall back to stale p.goal");
  assert.match(await page.textContent("#main .facts"), /No goal set/);

  // invalid workspace path fails cleanly with toast instead of hanging
  await page.evaluate(() => {
    const p = puckOf("deploy-z"); p.path = "/w/has;semicolon";
    openPage("deploy-z");
  });
  await page.click("#wp-del");
  assert.equal(await page.$("#main .wdel"), null, "bad path refuses Delete instead of hanging");
  assert.match(await page.textContent(".toast"), /Couldn't delete deploy-z/);
});

test("a note moved twice during a send is a new draft even on the original comparison", async page => {
  await openDiff(page);
  await page.click(".dl.ad >> nth=0");
  await page.fill(".dn textarea", "same text");
  await page.click("#wp-dsend");
  const batch = await lastPost(page, "tree");
  for (const diff of [{...DIFF, comparison: "branch:second"}, DIFF]) {
    await page.click("#wp-tab-overview");
    await page.click("#wp-tab-diff");
    await reply(page, diff);
    await page.click(".drafts button:has-text('Re-anchor')");
    await page.click(".dl.ad >> nth=1");
  }
  await page.evaluate(() => mc.openPage("deploy-z"));
  await reply(page, {op: "feedback", path: DIFF.path, ok: true}, batch.req);
  assert.match(await page.textContent(".toast"), /feat-x/);
  await openDiff(page);
  assert.equal(await page.inputValue(".dn textarea"), "same text");
  assert.match(await page.textContent(".dn .lb"), /a.py:3$/);
});

test("a late delete removes only the originating review, and detached windows forward file targets", async page => {
  await openDiff(page);
  await page.click("#wp-del");
  await page.evaluate(() => mc.tree({op: "info", path: "/w/feat-x", dirty: 0}));
  await page.click("#wp-delyes");
  const rm = await lastPost(page, "tree");
  await openDiff(page, "draft-y");
  await reply(page, {op: "rm", path: DIFF.path, ok: true}, rm.req);
  assert.ok(await page.isVisible(".dfv"));
  await page.evaluate(() => mc.openPage("feat-x"));
  assert.equal(await page.getAttribute("#wp-tab-overview", "aria-selected"), "true");
  const target = {file: "src/a.py", line: 2, host: "local"};
  await page.evaluate(t => { mc.mode({only: "agents"}); mc.openPage("feat-x", t) }, target);
  assert.deepEqual(await lastPost(page, "openPage"), {cmd: "openPage", name: "feat-x", target});
});

test("reopen at file and line, explicit file wins, superseded loads cannot navigate", async page => {
  const files = Array.from({length: 10}, (_, i) => [`f${i}`, "80", "0"]);
  const big = {...DIFF, files, patch: files.map(([f]) => `diff --git a/${f} b/${f}\n@@ -0,0 +1,80 @@\n` + "+a\n".repeat(80)).join("")};
  await page.click("#bar .seg button[data-view=list]");
  await openDiff(page, "feat-x", big);
  await page.locator(".dfb nav button").nth(4).click();
  await page.hover(".dfv");
  await page.mouse.wheel(0, 320);
  const line = page.locator('.dff[data-path="f4"] .dl[data-at="22"]');
  await line.waitFor();
  await page.waitForFunction(() => {
    const row = document.querySelector('.dff[data-path="f4"] .dl[data-at="22"]'), view = document.querySelector(".dfv");
    return row.getBoundingClientRect().top - view.getBoundingClientRect().top < 250;
  });
  // WebKit can still be scrolling when Back is clicked. Measure at the same instant the app saves the view.
  await line.evaluate(row => {
    document.querySelector("#bar .back").addEventListener("click", () => {
      window.__offsetAtBack = row.getBoundingClientRect().top - row.closest(".dfv").getBoundingClientRect().top;
    }, {capture: true, once: true});
  });
  await page.click("#bar .back");
  const before = await page.evaluate(() => window.__offsetAtBack);
  await page.click('#main [data-name="draft-y"]');
  await page.click("#bar .back");
  await page.click('#main [data-name="feat-x"]');
  assert.equal(await page.getAttribute("#wp-tab-diff", "aria-selected"), "true");
  await reply(page, big);
  const after = await line.evaluate(row => row.getBoundingClientRect().top - row.closest(".dfv").getBoundingClientRect().top);
  assert.ok(Math.abs(after - before) < 3, `kept line offset (before ${before}, after ${after})`);
  await page.click('[aria-label="Reload the diff"]');
  const late = await lastPost(page, "tree");
  await page.evaluate(() => mc.openPage("feat-x", {file: "f2", line: 20}));
  await reply(page, big);
  await reply(page, DIFF, late.req);
  const target = await page.locator('.dff[data-path="f2"] .dl[data-at="20"]').boundingBox();
  assert.ok(Math.abs(target.y - (await page.locator(".dfv").boundingBox()).y) < 50);
  await page.click('[aria-label="Reload the diff"]');
  await page.click("#wp-tab-overview");
  await reply(page, big);
  assert.equal(await page.getAttribute("#wp-tab-overview", "aria-selected"), "true");
});

test("reopen where Back left it: the last scroll, not the last one saved, and a removed line, not the new one of its number", async page => {
  const big = {...DIFF, files: [["a.py", "60", "60"]], status: ["M"], patch: "diff --git a/a.py b/a.py\n@@ -1,60 +1,60 @@\n" + "-a\n".repeat(60) + "+b\n".repeat(60)};
  await page.click("#bar .seg button[data-view=list]");
  await openDiff(page, "feat-x", big);
  const top = (n, scroll) => page.evaluate(([n, scroll]) => {
    const view = document.querySelector(".dfv"), row = view.querySelector(`.dl[data-at="${n}"][data-s="old"]`);
    if (scroll) view.scrollTop += row.getBoundingClientRect().top - view.getBoundingClientRect().top - 60;
    return row.getBoundingClientRect().top - view.getBoundingClientRect().top;
  }, [n, scroll]);
  await top(40, true);
  await page.evaluate(() => dashSnapState());  // what a pause in the scrolling saves
  const before = await top(20, true);
  await page.click("#bar .back");
  await page.click('#main [data-name="feat-x"]');
  await reply(page, big);
  const after = await top(20);
  assert.ok(Math.abs(after - before) < 3, `removed line 20 was at ${before}, came back at ${after}`);
});

test("changed head, base, worktree and missing file keep drafts blocked until re-anchored", async page => {
  await openDiff(page);
  await page.click(".dl.ad >> nth=0");
  await page.fill(".dn textarea", "keep me");
  for (const change of [{head: "b"}, {base: "trunk"}, {comparison: "branch:changed", patch: PATCH.replace("+new one", "+edited")},
    {comparison: "branch:removed", files: DIFF.files.slice(1), patch: PATCH.slice(PATCH.indexOf("diff --git a/docs"))}]) {
    await page.click('[aria-label="Reload the diff"]');
    await reply(page, {...DIFF, ...change});
    assert.equal(await page.inputValue(".drafts textarea"), "keep me");
    assert.ok(await page.isDisabled("#wp-dsend"));
  }
  await page.click(".drafts button:has-text('Re-anchor')");
  await page.click(".dl.ad >> nth=0");
  await page.click("#wp-dsend");
  const m = await lastPost(page, "tree");
  assert.equal(m.comparison, "branch:removed");
  assert.match(m.text, /docs\/b.md:1: keep me/);
  await reply(page, {op: "feedback", path: DIFF.path, error: "changed", stale: true});
  assert.equal((await lastPost(page, "tree")).op, "diff");
  await reply(page, DIFF);
  assert.equal(await page.inputValue(".drafts textarea"), "keep me");
  assert.ok(await page.isDisabled("#wp-dsend"));
});

test("late send only removes unchanged submitted drafts, even across host twins", async page => {
  const twin = host => puck("feat-x", {_runHost: host});
  await page.evaluate(s => mc.update(s), {...SNAP, ts: 2, pucks: [twin("local"), twin("remote")]});
  await openDiffHost("local");
  async function openDiffHost(host){
    await page.evaluate(host => mc.openPage("feat-x", {host}), host);
    if (await page.isVisible("#wp-tab-overview[aria-selected=true]")) await page.click("#wp-tab-diff");
    assert.equal((await lastPost(page, "tree")).host, host);
    await reply(page, DIFF);
  }
  async function draft(i, text){
    await page.locator(".dl.ad").nth(i).click();
    await page.keyboard.type(text);
  }
  await draft(0, "submitted"); await draft(1, "edit");
  await page.click("#wp-dsend");
  const batch = await lastPost(page, "tree");
  await page.locator(".dn textarea").nth(1).fill("edited");
  await draft(2, "new");
  await openDiffHost("remote");
  assert.equal(await page.locator(".dn").count(), 0);
  await draft(0, "remote");
  await reply(page, {op: "feedback", path: DIFF.path, ok: true}, batch.req);
  assert.equal(await page.inputValue(".dn textarea"), "remote");
  await openDiffHost("local");
  assert.deepEqual(await page.locator(".dn textarea").evaluateAll(ts => ts.map(t => t.value)), ["edited", "new"]);
});

test("list rows open the clicked host twin and heartbeats keep an open twin page steady", async page => {
  const twin = (host, extra = {}) => puck("feat-x", {_runHost: host, ...extra});
  const baseSnap = {...SNAP, ts: 2, rev: "s:1", pucks: [twin("local"), twin("remote")]};
  await page.evaluate(s => mc.update(s), baseSnap);
  await page.click("#bar .seg button[data-view=list]");
  const remoteRow = page.locator("article.lrow[data-name='feat-x'][data-host='remote']");
  await remoteRow.waitFor({state: "visible"});
  for (const act of [
    () => remoteRow.click(),
    async () => { await remoteRow.focus(); await page.keyboard.press("Enter") },
    async () => { await remoteRow.focus(); await page.keyboard.press("Space") },
  ]) {
    await act();
    const m = await lastPost(page, "page");
    assert.equal(m.name, "feat-x");
    assert.equal(m.host, "remote");
    await page.click("#bar .back");
    await remoteRow.waitFor({state: "visible"});
  }
  await remoteRow.click();
  await page.evaluate(() => {
    const req = window.__posts.filter(m => m.cmd === "page").pop().req;
    mc.page({name: "feat-x", req, kind: "mr", facts: {branch: "feat-x"}, layout: {brief: "Remote twin", sections: []}});
    window.__wpBefore = document.querySelector("#main .wp");
  });
  const before = await page.evaluate(() => window.__posts.filter(m => m.cmd === "page").length);
  await page.evaluate(s => mc.update(s), {...baseSnap, ts: 3, rev: "s:2", pucks: [twin("local", {why: "Local changed", state: "working"}), twin("remote")]});
  await page.evaluate(() => mc.heartbeat({ts: 4}));
  assert.equal(await page.evaluate(() => window.__posts.filter(m => m.cmd === "page").length), before);
  assert.equal(await page.evaluate(() => document.querySelector("#main .wp") === window.__wpBefore), true);
  // Opening a workspace before it appears in a snapshot binds its key once it arrives and refetches.
  await page.click("#bar .back");
  await page.evaluate(() => {
    mc.openPage("arriving-ws");
    const req = window.__posts.filter(m => m.cmd === "page").pop().req;
    mc.page({name: "arriving-ws", req, error: "not found"});
  });
  const preCount = await page.evaluate(() => window.__posts.filter(m => m.cmd === "page").length);
  await page.evaluate(s => mc.update(s), {...baseSnap, ts: 5, rev: "s:3", pucks: [...baseSnap.pucks, puck("arriving-ws", {_runHost: "remote"})]});
  assert.equal(await page.evaluate(() => window.__posts.filter(m => m.cmd === "page").length), preCount + 1);
  assert.equal((await lastPost(page, "page")).host, "remote");
});

test("live CI verdicts stay scoped to the open host twin and unkeyed arrivals never share PAGE_MEMO", async page => {
  const failed = host => puck("feat-x", {
    _runHost: host, step: "ci_green", state: "needs", moves: [],
    mr: {iid: 42, title: "Fix login", state: "opened", draft: false, source_branch: "feat-x",
      target_branch: "main", pipeline: "failed", pipeline_url: `https://ci.example/${host}/old`, sha: "abc123"},
  });
  const baseSnap = {...SNAP, ts: 2, rev: "s:1", pucks: [failed("local"), failed("remote")]};
  await page.evaluate(s => mc.update(s), baseSnap);
  await page.click("#bar .seg button[data-view=list]");
  await page.locator("article.lrow[data-name='feat-x'][data-host='remote']").click();
  // Unchanged remote facts must not compare against local's _runHost and falsely hide Fix CI.
  await page.evaluate(remotePuck => {
    const req = window.__posts.filter(m => m.cmd === "page").pop().req;
    mc.page({name: "feat-x", req, kind: "mr",
      facts: {branch: "feat-x", puck: remotePuck, mr_live: {pipeline: "failed", pipeline_url: "https://ci.example/remote/old"}},
      layout: {brief: "Remote twin", sections: []}});
  }, failed("remote"));
  assert.equal(await page.locator("#wp-next").count(), 1);
  // A newer passing verdict on the remote twin must survive board ticks and heartbeats.
  await page.evaluate(remotePuck => {
    const req = window.__posts.filter(m => m.cmd === "page").pop().req;
    mc.page({name: "feat-x", req, kind: "mr",
      facts: {branch: "feat-x", puck: remotePuck, mr_live: {pipeline: "success", pipeline_url: "https://ci.example/remote/pass"}},
      layout: {brief: "Remote twin", sections: []}});
  }, failed("remote"));
  await page.evaluate(s => mc.update(s), {...baseSnap, ts: 3, rev: "s:2"});
  await page.evaluate(() => mc.heartbeat({ts: 4}));
  assert.equal(await page.locator("#wp-next").count(), 0);
  assert.equal(await page.locator("#ci-link").getAttribute("href"), "https://ci.example/remote/pass");
  // The local twin must still offer its own failed pipeline untouched.
  await page.click("#bar .back");
  await page.locator("article.lrow[data-name='feat-x'][data-host='local']").click();
  assert.equal(await page.locator("#wp-next").count(), 1);
  // Two workspaces opened before appearing in a snapshot must not share PAGE_MEMO under undefined.
  await page.click("#bar .back");
  await page.evaluate(() => {
    mc.openPage("arriving-a");
    const req = window.__posts.filter(m => m.cmd === "page").pop().req;
    mc.page({name: "arriving-a", req, kind: "mr", facts: {branch: "arriving-a"}, layout: {brief: "Only A", sections: []}});
    mc.openPage("arriving-b");
  });
  assert.equal(await page.evaluate(() => ui.page.prev), null);
});

test("a twin opened before its snapshot asks its own host, and Diff opened early loads when it arrives", async page => {
  const baseSnap = {...SNAP, ts: 2, rev: "s:1", pucks: [puck("feat-x", {_runHost: "local"})]};
  await page.evaluate(s => mc.update(s), baseSnap);
  // The remote twin isn't on the board yet: its page request still names the remote host.
  await page.evaluate(() => mc.openPage("feat-x", {host: "remote", tab: "diff"}));
  assert.equal((await lastPost(page, "page")).host, "remote");
  assert.deepEqual(await posts(page, "tree").then(t => t.map(m => m.op)), ["back"]);  // only Center's launch coming-back check; no diff request yet
  await page.evaluate(() => {
    const req = window.__posts.filter(m => m.cmd === "page").pop().req;
    mc.page({name: "feat-x", req, error: "not found"});
  });
  // When it arrives, the Diff tab loads that twin's comparison instead of throwing on a missing diff.
  await page.evaluate(s => mc.update(s), {...baseSnap, ts: 3, rev: "s:2", pucks: [...baseSnap.pucks, puck("feat-x", {_runHost: "remote"})]});
  const tree = await lastPost(page, "tree");
  assert.deepEqual([tree.op, tree.host, tree.path], ["diff", "remote", "/w/feat-x"]);
  assert.equal(await page.locator("#wp-dsend").count(), 1);
  assert.equal((await lastPost(page, "page")).host, "remote");
});

test("Fix CI on a twin's page acts on that twin, not the first row of its name", async page => {
  const failed = host => puck("feat-x", {
    _runHost: host, suggest_key: "ci", step: "ci_green", state: "needs", moves: [],
    mr: {iid: 42, title: "Fix login", state: "opened", draft: false, source_branch: "feat-x",
      target_branch: "main", pipeline: "failed", pipeline_url: `https://ci.example/${host}/old`, sha: "abc123"},
  });
  await page.evaluate(s => mc.update(s), {...SNAP, ts: 2, rev: "s:1", pucks: [failed("local"), failed("remote")]});
  await page.click("#bar .seg button[data-view=list]");
  // The local twin learns its pipeline was replaced by a passing one.
  await page.locator("article.lrow[data-name='feat-x'][data-host='local']").click();
  await page.evaluate(p => {
    const req = window.__posts.filter(m => m.cmd === "page").pop().req;
    mc.page({name: "feat-x", req, kind: "mr", facts: {branch: "feat-x", puck: p, mr_live: {pipeline: "success", pipeline_url: "https://ci.example/local/pass"}},
      layout: {brief: "Local twin", sections: []}});
  }, failed("local"));
  assert.equal(await page.locator("#wp-next").count(), 0);
  await page.click("#bar .back");
  await page.locator("article.lrow[data-name='feat-x'][data-host='remote']").click();
  assert.equal(await page.locator("#wp-next").count(), 1);
  // A passive reply for the name keeps the remote twin's Fix CI (an error offers Retry).
  await page.evaluate(() => mc.suggest({name: "feat-x", key: "ci", error: "boom"}, ""));
  const retry = page.locator("#wp-next", {hasText: "Retry Fix CI"});
  assert.equal(await retry.count(), 1);
  // Retry asks for a fresh prompt, survives a board tick before its reply, then runs once.
  await retry.click();
  const ask = await lastPost(page, "suggest");
  assert.ok(ask.retry, "the retry asks for a fresh prompt");
  await page.evaluate(s => mc.update(s), {...SNAP, ts: 3, rev: "s:2", pucks: [failed("local"), failed("remote")]});
  const runs = (await posts(page, "run")).length;
  await page.evaluate(t => mc.suggest({name: "feat-x", key: "ci", label: "Fix lint", prompt: "Fix lint."}, t), ask.retry);
  assert.equal((await posts(page, "run")).length, runs + 1, "the retried click runs once");
});

test("a board Fix CI click for one twin still runs when the other twin's page is open as its reply comes", async page => {
  const failed = host => puck("feat-x", {
    _runHost: host, suggest_key: "ci", step: "ci_green", state: "needs", moves: [],
    mr: {iid: 42, title: "Fix login", state: "opened", draft: false, source_branch: "feat-x",
      target_branch: "main", pipeline: "failed", pipeline_url: `https://ci.example/${host}/old`, sha: "abc123"},
  });
  const snap = {...SNAP, ts: 2, rev: "s:1", pucks: [failed("local"), failed("remote")]};
  await page.evaluate(s => mc.update(s), snap);
  await page.click("#bar .seg button[data-view=list]");
  // The card's retry (no page open) belongs to the first twin.
  await page.evaluate(() => { mc.suggest({name: "feat-x", key: "ci", error: "boom"}, ""); nextStep("feat-x") });
  const ask = await lastPost(page, "suggest");
  assert.ok(ask.retry);
  await page.locator("article.lrow[data-name='feat-x'][data-host='remote']").click();
  // The remote page learns its own pipeline passed: that expires nothing on the local twin.
  await page.evaluate(p => {
    const req = window.__posts.filter(m => m.cmd === "page").pop().req;
    mc.page({name: "feat-x", req, kind: "mr", facts: {branch: "feat-x", puck: p, mr_live: {pipeline: "success", pipeline_url: "https://ci.example/remote/pass"}},
      layout: {brief: "Remote twin", sections: []}});
  }, failed("remote"));
  assert.equal(await page.locator("#wp-next").count(), 0);
  await page.evaluate(s => mc.update(s), {...snap, ts: 3, rev: "s:2"});
  const runs = (await posts(page, "run")).length;
  await page.evaluate(t => mc.suggest({name: "feat-x", key: "ci", label: "Fix lint", prompt: "Fix lint."}, t), ask.retry);
  assert.equal((await posts(page, "run")).length, runs + 1, "the board click runs once");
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
