// Headless checks for dashboard.html's Report a bug (diag.py bug → mc.bug, issue 777): the footer button's three states, the popover's
// exact report and its outcomes, "Don't ask me again", automatic filing once per error, and the three footer widths.
//
//   NODE_PATH=…/node_modules node tests/test_bug_report.cjs       SHOTS=dir: also save each state's picture, light and dark
const path = require("path"), assert = require("assert");
const { launchBrowser } = require("./js_harness.cjs");

const PAGE = "file://" + path.join(__dirname, "../app/", "dashboard.html");
const SNAP = {ts: Date.now() / 1000, scanned: Date.now() / 1000, pucks: []};
const ERR = (o = {}) => ({id: "gle-abcdefghijkl", upto: Date.now() / 1000 - 125, name: "The workspace scan", err: "KeyError", where: "adopt.py:42:rows",
  count: 1, title: "KeyError in adopt.py:rows", body: "Greenlight hit this error.\n\n```json\n{\"version\": \"aaa1111\"}\n```\n", ...o});
const ISSUE = "https://github.com/x/y/issues/12";
const STATUS = (o = {}) => ({op: "status", ok: true, mode: "ask", host: "devbox", pending: ERR(), auto: null, capped: false, ...o});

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
const send = (page, x) => page.evaluate(x => window.mc.bug(x), x);
const asks = page => page.evaluate(() => window.__posts.filter(m => m.cmd === "bug"));
const last = async page => (await asks(page)).at(-1);
const label = page => page.getAttribute("#bug-btn", "aria-label");
const pop = page => page.textContent("#bugpop");
const press = (page, name) => page.click(`#bugpop :is(button,a):text-is("${name}")`);
async function shot(page, name){
  if (!process.env.SHOTS) return;
  for (const colorScheme of ["light", "dark"]) {
    await page.emulateMedia({colorScheme}); await page.waitForTimeout(250);
    await page.screenshot({path: path.join(process.env.SHOTS, `${name}-${colorScheme}.png`)});
  }
}

test("no new error: a plain button that opens a report of your own", async page => {
  assert.deepEqual((await asks(page)).map(m => m.op), ["status"], "the page asks once on its first snapshot");
  await page.evaluate(s => window.mc.update({...s, ts: s.ts + 1}), SNAP);
  assert.equal((await asks(page)).length, 1, "asked again within five minutes");
  for (const st of [STATUS({pending: null}), {op: "status", ok: true, mode: "manual", host: "devbox"}, {op: "status", ok: false}, null]) {
    await send(page, st);
    assert.equal(await label(page), "Report a bug");
  }
  await shot(page, "plain");
  await page.click("#bug-btn");
  assert.equal((await last(page)).op, "report");
  assert.equal(await page.$("#bugpop"), null);
});

test("a new error stays lit until it's filed, and the popover shows the exact report", async page => {
  await send(page, STATUS());
  assert.equal(await label(page), "Report a new error");
  await shot(page, "new-footer");
  await page.click("#bug-btn");
  assert.match(await pop(page), /The workspace scan hit a new error.*KeyError.*adopt\.py:42:rows.*Once, 2m ago/);
  assert.equal(await page.getAttribute("#bug-btn", "aria-expanded"), "true");
  await shot(page, "ask");
  await press(page, "Show the whole report");
  assert.equal(await page.textContent("#bugpop .bugtext"), `${ERR().title}\n\n${ERR().body}`);
  await shot(page, "ask-report");
  await page.keyboard.press("Escape");
  assert.equal(await page.$("#bugpop"), null);
  assert.equal(await page.evaluate(() => document.activeElement.id), "bug-btn", "focus went back to the button");
  assert.equal(await label(page), "Report a new error", "closing isn't an answer");
  await page.click("#bug-btn");
  const wide = await page.$eval("#bugpop .pri", e => e.offsetWidth);
  await press(page, "File on GitHub");
  const m = await last(page);
  assert.equal(m.op, "file"); assert.equal(m.id, ERR().id); assert.equal(m.never, false); assert.ok(m.upto > 0 && !m.auto);
  assert.ok(await page.isDisabled("#bugpop .pri.busy"));
  assert.equal(await page.$eval("#bugpop .pri", e => e.offsetWidth), wide, "the button changed width while filing");
  await page.waitForTimeout(250);
  await shot(page, "filing");
  await send(page, {op: "file", ok: true, filed: true, known: false, url: ISSUE, host: "devbox"});
  assert.match(await pop(page), /Filed as #12.*You won't be asked about this error again/);
  assert.equal(await page.getAttribute("#bugpop a", "href"), ISSUE);
  assert.equal(await label(page), "Report a bug");
  assert.equal((await last(page)).op, "status", "asks for the next one");
  assert.equal(await page.getAttribute("#bug-btn", "aria-expanded"), "true", "looks closed while its popover is open");
  await shot(page, "filed");
});

test("skip closes it and asks for the next", async page => {
  await send(page, STATUS());
  await page.click("#bug-btn"); await page.check("#bugpop input"); await shot(page, "ticked"); await press(page, "Skip this one");
  assert.equal((await last(page)).op, "skip");
  assert.equal((await last(page)).never, false, "skipping turned automatic filing on");
  await send(page, {op: "skip", ok: true});
  assert.equal(await page.$("#bugpop"), null);
  assert.equal(await label(page), "Report a bug");
  await send(page, STATUS({pending: ERR({id: "gle-second", err: "ValueError", count: 3})}));
  await page.click("#bug-btn");
  assert.match(await pop(page), /ValueError.*3 times, last 2m ago/);
});

test("Don't ask me again goes with the report, and says so", async page => {
  await send(page, STATUS());
  await page.click("#bug-btn"); await page.check("#bugpop input"); await press(page, "File on GitHub");
  assert.equal((await last(page)).never, true);
  await send(page, {op: "file", ok: true, filed: true, known: false, url: ISSUE});
  assert.match(await pop(page), /New errors now file themselves/);
  await shot(page, "now-auto");
  await press(page, "Settings");
  assert.equal((await last(page)).op, "settings");
  assert.equal(await page.$("#bugpop"), null);
});

test("already reported, signed out, not checked and failed each say what happened", async page => {
  const file = async (x, name) => {
    await send(page, STATUS());
    await page.click("#bug-btn"); await press(page, "File on GitHub");
    await send(page, {op: "file", host: "devbox", ...x});
    await shot(page, name);
    return pop(page);
  };
  assert.match(await file({ok: true, filed: false, known: true, url: ISSUE}, "known"), /Already reported.*issue #12, and it's open/);
  await page.keyboard.press("Escape");
  assert.match(await file({ok: false, blocked: true, reason: "The privacy check couldn't load."}, "blocked"), /Not sent.*sent nothing/);
  assert.equal(await label(page), "Report a new error");
  await press(page, "Details");
  assert.match(await pop(page), /The privacy check couldn't load/);
  await shot(page, "details");
  await press(page, "Try filing again");
  assert.equal((await last(page)).op, "file");
  await send(page, {op: "file", ok: false, reason: "HTTP 502"});
  assert.match(await pop(page), /Couldn't file it.*Try again/);
  await shot(page, "failed");
  await page.keyboard.press("Escape");
  assert.match(await file({ok: true, filed: false, form: "https://github.com/x/y/issues/new?title=a"}, "form"), /Finish on GitHub.*gh isn't installed or signed in on devbox/);
  await page.keyboard.press("Escape");
  await page.click("#bug-btn"); await page.check("#bugpop input"); await press(page, "File on GitHub");
  await send(page, {op: "file", ok: true, filed: false, host: "devbox", form: "https://github.com/x/y/issues/new?title=a"});
  assert.match(await pop(page), /Automatic filing is still off\. Turn it on in Settings/);
  await shot(page, "form-ticked");
  await page.evaluate(() => document.querySelector("#bugpop a").addEventListener("click", e => e.preventDefault()));
  await press(page, "Open the form");
  assert.equal((await last(page)).op, "skip");
  assert.equal((await last(page)).form, true, "opening the form tells the backend to track it");
  await page.waitForSelector("#bugpop", {state: "detached"});
  assert.equal(await label(page), "Report a bug");
  await send(page, STATUS());
  await page.click("#bug-btn"); await press(page, "File on GitHub");
  await send(page, {op: "file", ok: true, filed: false, form: "javascript:alert(1)"});
  assert.equal(await page.$("#bugpop a"), null, "a link that isn't http(s)");
});

test("automatic: files each error once without asking, and falls back to asking", async page => {
  const files = async () => (await asks(page)).filter(m => m.op === "file");
  await send(page, STATUS({mode: "auto"}));
  assert.equal(await label(page), "Report a bug", "lit while it files itself");
  assert.deepEqual((await files()).map(m => [m.id, m.auto]), [[ERR().id, true]]);
  await send(page, {op: "file", auto: true, ok: true, filed: true, known: false, url: ISSUE});
  await send(page, STATUS({mode: "auto", pending: null, auto: {at: 1, url: ISSUE, name: "The workspace scan"}}));
  assert.equal(await label(page), "Error reported");
  await page.click("#bug-btn");
  assert.match(await pop(page), /Filed a new error as #12.*The workspace scan hit an error/);
  await shot(page, "auto");
  await page.keyboard.press("Escape");
  assert.equal(await label(page), "Report a bug", "seen");
  const next = STATUS({mode: "auto", pending: ERR({id: "gle-other"})});
  await send(page, next);
  await send(page, {op: "file", auto: true, ok: false, reason: "HTTP 502"});
  assert.equal(await label(page), "Report a new error", "couldn't file it: asks");
  await page.click("#bug-btn");
  assert.match(await pop(page), /couldn't file this one by itself/);
  assert.equal(await page.$("#bugpop input"), null, "an empty box while automatic filing is on");
  await shot(page, "auto-failed"); await page.keyboard.press("Escape");
  await send(page, next);
  assert.equal((await files()).length, 2, "tried the same error again by itself");
  await send(page, STATUS({mode: "auto", capped: true, pending: ERR({id: "gle-third"})}));
  assert.equal((await files()).length, 2, "past the day's cap");
  assert.equal(await label(page), "Report a new error");
  await page.click("#bug-btn");
  assert.match(await pop(page), /filed its limit of new errors for today/);
  await shot(page, "auto-capped");
  await page.keyboard.press("Escape");
  await send(page, STATUS({mode: "auto", pending: ERR({id: "gle-early", waiting: true})}));
  assert.equal((await files()).length, 2, "filed one that was waiting before automatic filing was turned on");
  assert.equal(await label(page), "Report a new error");
  await page.click("#bug-btn");
  assert.match(await pop(page), /was here before you turned on automatic filing/);
  await shot(page, "auto-waiting");
});

test("the button survives a footer redraw, narrow windows and both themes", async page => {
  await send(page, STATUS());
  await page.hover("#bug-btn"); await shot(page, "hover"); await page.mouse.move(0, 0);
  await page.keyboard.press("Tab"); await page.focus("#bug-btn"); await shot(page, "focus");
  await send(page, STATUS({pending: null}));
  assert.equal(await page.evaluate(() => document.activeElement.id), "bug-btn", "focus lost in the redraw");
  await send(page, STATUS());
  for (const width of [1280, 900, 480]) {
    await page.setViewportSize({width, height: 700}); await page.waitForTimeout(100);
    await page.click("#bug-btn");
    const [b, p] = [await page.locator("#bug-btn").boundingBox(), await page.locator("#bugpop").boundingBox()];
    assert.ok(b.x >= 0 && b.x + b.width <= width, `button off screen at ${width}`);
    assert.ok(p.x >= 8 && p.x + p.width <= width - 8 && p.y >= 0 && p.y + p.height <= b.y, `popover misplaced at ${width}`);
    await shot(page, `width-${width}`);
    await page.keyboard.press("Escape");
  }
});

test("already-installed fixes announce once in the footer and acknowledge on open", async page => {
  const fix1 = {id: "gle-fixoneabcdef", record_ids: ["gle-fixoneabcdef"], title: "KeyError in adopt.py:rows", issue_number: 42, issue_url: "https://github.com/cbarraford/greenlight/issues/42"};
  const fix2 = {id: "issue:cbarraford/greenlight#51", record_ids: ["issue:cbarraford/greenlight#51"], title: "Sidebar goes blank", issue_number: 51, issue_url: "https://github.com/cbarraford/greenlight/issues/51"};
  await send(page, STATUS({pending: null, fixed_notices: [fix1]}));
  assert.equal(await label(page), "Bug you hit is fixed");
  await send(page, STATUS({pending: null, fixed_notices: [fix1, fix2]}));
  assert.equal(await label(page), "2 bugs you hit are fixed");
  await shot(page, "fixed-footer");
  await page.click("#bug-btn");
  assert.match(await pop(page), /Fixed in this version.*2 problems you ran into are fixed.*KeyError in adopt\.py:rows.*#42.*Sidebar goes blank.*#51/);
  const ack = await last(page);
  assert.equal(ack.op, "ack_fixes");
  assert.deepEqual(ack.ids, ["gle-fixoneabcdef", "issue:cbarraford/greenlight#51"]);
  await shot(page, "fixed-pop");
  await press(page, "Got it");
  assert.equal(await page.$("#bugpop"), null);
  assert.equal(await label(page), "Report a bug", "cleared once acknowledged");

  // Manual mode polls notices op and displays returned fixed_notices
  await send(page, {op: "status", ok: true, mode: "manual", host: "devbox"});
  assert.equal((await last(page)).op, "notices");
  await send(page, {op: "notices", ok: true, fixed_notices: [fix1], reopen: null});
  assert.equal(await label(page), "Bug you hit is fixed");
  await send(page, {op: "status", ok: true, mode: "manual", host: "devbox"});  // the next poll
  assert.equal((await asks(page)).filter(m => m.op === "notices").length, 2, "asked with every poll");
  assert.equal(await label(page), "Bug you hit is fixed", "and it stays up until that answer");
  await send(page, {op: "notices", ok: true, fixed_notices: [{...fix1, title: "x".repeat(200)}], reopen: null});
  await page.click("#bug-btn");
  assert.ok(await page.$eval("#bugpop", p => p.querySelector(".buglist a").getBoundingClientRect().right <= p.getBoundingClientRect().right), "a long title wraps beside its link");
});

test("reopen prompt shows exact public comment first and posts only on confirmation", async page => {
  const comment = "This error happened again on a build that includes the fix.\n\n```json\n{\"version\": \"0.3.0\"}\n```\n\nError signature: `gle-abcdefghijkl`\n";
  const reopen = {id: "gle-abcdefghijkl", upto: Date.now() / 1000 - 60, issue_number: 42, issue_url: "https://github.com/cbarraford/greenlight/issues/42",
    repo: "cbarraford/greenlight", title: "KeyError in adopt.py:rows", err: "KeyError", where: "adopt.py:42:rows", count: 2, version: "0.3.0", comment};
  await send(page, STATUS({mode: "auto", pending: null, reopen}));
  assert.equal(await label(page), "Fixed bug came back");
  assert.equal((await asks(page)).filter(m => m.op === "reopen").length, 0, "never auto-reopens even in auto mode");
  await page.click("#bug-btn");
  assert.match(await pop(page), /Fixed bug came back.*Issue #42 was fixed.*KeyError.*adopt\.py:42:rows.*2 times/);
  assert.equal(await page.textContent("#bugpop .bugtext"), comment, "exact comment visible before clicking Reopen");
  await shot(page, "reopen-ask");

  // Confirm reopen -> sends exact shown text
  await press(page, "Reopen #42 on GitHub");
  const m = await last(page);
  assert.equal(m.op, "reopen"); assert.equal(m.id, reopen.id); assert.equal(m.shown, comment);
  await send(page, {op: "reopen", ok: true, reopened: true, issue_number: 42, url: reopen.issue_url});
  assert.match(await pop(page), /Reopened #42.*Your comment was posted/);
  await shot(page, "reopen-done");
  await page.keyboard.press("Escape");
  assert.equal(await label(page), "Report a bug");

  // Comment-only fallback (403) and form fallback (no gh)
  await send(page, STATUS({pending: null, reopen}));
  await page.click("#bug-btn"); await press(page, "Reopen #42 on GitHub");
  await send(page, {op: "reopen", ok: true, reopened: false, commented: true, issue_number: 42, url: reopen.issue_url});
  assert.match(await pop(page), /Commented on #42/);
  await page.keyboard.press("Escape");

  await send(page, STATUS({pending: null, reopen}));
  await page.click("#bug-btn"); await press(page, "Reopen #42 on GitHub");
  await send(page, {op: "reopen", ok: true, reopened: false, form: true, issue_number: 42, url: reopen.issue_url, comment, host: "devbox"});
  assert.match(await pop(page), /Finish on GitHub.*Copy this comment/);
  await press(page, "Copy comment");
  assert.equal(await page.evaluate(() => window.__posts.at(-1).cmd), "copyText");
  await page.keyboard.press("Escape");

  // Dismiss sends reopen_skip
  await send(page, STATUS({pending: null, reopen}));
  await page.click("#bug-btn"); await press(page, "Dismiss");
  assert.equal((await last(page)).op, "reopen_skip");
  await send(page, {op: "reopen_skip", ok: true});
  assert.equal(await page.$("#bugpop"), null);
  assert.equal(await label(page), "Report a bug");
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
