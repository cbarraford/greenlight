// Tests for shared Playwright harness helpers (WebKit emulateMedia synchronization, media query mapping).
//   NODE_PATH=…/node_modules node tests/test_js_harness.cjs
const assert = require("assert");
const fs = require("fs");
const os = require("os");
const path = require("path");
const { launchBrowser, loadPlaywright, ENGINE, emulatedMediaQueries, wrapEmulateMedia } = require("./js_harness.cjs");

const STYLE_HTML = `<!doctype html><style>
@keyframes spin { to { transform: rotate(360deg); } }
.ring { animation: spin .9s linear infinite; color: rgb(10, 20, 30); border-bottom: 1px dashed rgb(1, 2, 3); }
@media (prefers-reduced-motion: reduce) { .ring { animation: none !important; } }
@media (prefers-contrast: more) { .ring { border-bottom-style: solid; } }
@media (prefers-color-scheme: dark) { .ring { color: rgb(200, 210, 220); } }
</style><div class="ring"></div>`;

(async () => {
  // Playwright cache discovery: prefers matching engine and numeric semver, survives broken candidates and unreadable ~/.cache.
  const tmpHome = fs.mkdtempSync(path.join(os.tmpdir(), "gl-pw-disc-"));
  try {
    const mkStub = (dir, tag, body = null) => {
      const mod = path.join(dir, "node_modules", "playwright-core");
      fs.mkdirSync(mod, { recursive: true });
      fs.writeFileSync(path.join(mod, "index.js"), body ?? `module.exports = { tag: ${JSON.stringify(tag)} };\n`);
      return mod;
    };
    const cache = path.join(tmpHome, ".cache");
    const reqNoGlobal = id => {
      if (id === "playwright-core" || id === "playwright") throw new Error("not on NODE_PATH");
      return require(id);
    };
    // Semver ordering (1.65.1 > 1.9.0) and engine preference (chromium over webkit when engine=chromium).
    mkStub(path.join(cache, "gl-pw-1.9.0-chromium"), "1.9.0-chromium");
    mkStub(path.join(cache, "gl-pw-1.65.1-chromium"), "1.65.1-chromium");
    mkStub(path.join(cache, "gl-pw-1.65.1-webkit"), "1.65.1-webkit");
    assert.equal(loadPlaywright({ home: tmpHome, engine: "chromium", baseCandidates: [], requireFn: reqNoGlobal, noExit: true }).tag, "1.65.1-chromium");
    assert.equal(loadPlaywright({ home: tmpHome, engine: "webkit", baseCandidates: [], requireFn: reqNoGlobal, noExit: true }).tag, "1.65.1-webkit");

    // Broken/partial first candidate falls through to the next working gl-pw-* directory.
    mkStub(path.join(cache, "gl-pw-2.0.0-webkit"), "broken", "throw new Error('partial install');\n");
    assert.equal(loadPlaywright({ home: tmpHome, engine: "webkit", baseCandidates: [], requireFn: reqNoGlobal, noExit: true }).tag, "1.65.1-webkit");

    // Non-directory ~/.cache does not crash; falls through to baseCandidates.
    const fileHome = path.join(tmpHome, "file-home");
    fs.mkdirSync(fileHome, { recursive: true });
    fs.writeFileSync(path.join(fileHome, ".cache"), "not-a-dir");
    const fallback = mkStub(path.join(tmpHome, "fallback"), "fallback-ok");
    assert.equal(loadPlaywright({ home: fileHome, engine: "webkit", baseCandidates: [fallback], requireFn: reqNoGlobal, noExit: true }).tag, "fallback-ok");
    assert.throws(() => loadPlaywright({ home: fileHome, engine: "webkit", baseCandidates: [], requireFn: reqNoGlobal, noExit: true }), /not found/);
  } finally {
    fs.rmSync(tmpHome, { recursive: true, force: true });
  }

  // Pure query extraction covers all supported options and ignores null/no-override values.
  assert.deepEqual(emulatedMediaQueries(null), []);
  assert.deepEqual(emulatedMediaQueries({ colorScheme: null, reducedMotion: null, contrast: null }), []);
  assert.deepEqual(
    emulatedMediaQueries({
      media: "print",
      colorScheme: "dark",
      reducedMotion: "reduce",
      forcedColors: "active",
      contrast: "more",
    }),
    [
      "print",
      "(prefers-color-scheme: dark)",
      "(prefers-reduced-motion: reduce)",
      "(forced-colors: active)",
      "(prefers-contrast: more)",
    ],
  );
  assert.deepEqual(
    emulatedMediaQueries({ media: "screen", colorScheme: "light", reducedMotion: "no-preference", contrast: "no-preference" }),
    ["screen", "(prefers-color-scheme: light)", "(prefers-reduced-motion: no-preference)", "(prefers-contrast: no-preference)"],
  );

  const browser = await launchBrowser();
  try {
    // WebKit pages are wrapped however they open: context.newPage(), a popup, browser.newPage(). Chromium's are left alone.
    const ctx = await browser.newContext({ viewport: { width: 400, height: 300 } });
    const ctxPage = await ctx.newPage();
    const [popup] = await Promise.all([ctxPage.waitForEvent("popup"), ctxPage.evaluate(() => { window.open("about:blank"); })]);
    const page = await browser.newPage({ viewport: { width: 400, height: 300 } });
    for (const [how, p] of Object.entries({ "context.newPage()": ctxPage, popup, "browser.newPage()": page })) {
      assert.equal(Boolean(p._glEmulateMediaWrapped), ENGINE === "webkit", `${how} on ${ENGINE}`);
    }
    await popup.close();
    const settled = wrapEmulateMedia(ctxPage).emulateMedia;
    assert.equal(wrapEmulateMedia(ctxPage).emulateMedia, settled, "wrapping twice changes nothing");

    // Pre-navigation about:blank emulateMedia works without stylesheets.
    await ctxPage.emulateMedia({ reducedMotion: "reduce", colorScheme: "light" });
    assert.equal(await ctxPage.evaluate(() => matchMedia("(prefers-reduced-motion: reduce)").matches), true);

    await ctxPage.setContent(STYLE_HTML);
    const readRing = p => p.evaluate(() => {
      const s = getComputedStyle(document.querySelector(".ring"));
      return { anim: s.animationName, border: s.borderBottomStyle, color: s.color };
    });

    // Rapid back-to-back media toggles must settle computed styles on every iteration.
    for (let i = 0; i < 8; i++) {
      await ctxPage.emulateMedia({ reducedMotion: "no-preference", contrast: "no-preference", colorScheme: "light" });
      assert.deepEqual(await readRing(ctxPage), { anim: "spin", border: "dashed", color: "rgb(10, 20, 30)" }, `iter ${i} plain`);
      await ctxPage.emulateMedia({ reducedMotion: "reduce", contrast: "more", colorScheme: "dark" });
      assert.deepEqual(await readRing(ctxPage), { anim: "none", border: "solid", color: "rgb(200, 210, 220)" }, `iter ${i} reduced+contrast+dark`);
    }

    // Resetting media overrides with null does not throw and keeps the page responsive.
    await ctxPage.emulateMedia({ colorScheme: null, reducedMotion: null, contrast: null });
    assert.ok(await ctxPage.evaluate(() => Boolean(document.querySelector(".ring"))));
    await ctx.close();

    // The race itself is rare, so force it: an emulateMedia that resolves 200 ms before its change lands.
    await page.setContent(STYLE_HTML);
    await page.emulateMedia({ reducedMotion: "no-preference" });
    let late;
    const real = page.emulateMedia.bind(page);
    const early = {
      emulateMedia: async ({ reducedMotion, ...now }) => {  // the other changes land at once: it must wait for every one
        await real(now);
        late = new Promise(r => setTimeout(r, 200)).then(() => real({ reducedMotion }));
      },
      isClosed: () => page.isClosed(),
      waitForFunction: (...args) => page.waitForFunction(...args),
    };
    await wrapEmulateMedia(early).emulateMedia({ colorScheme: "dark", reducedMotion: "reduce" });
    assert.equal((await readRing(page)).anim, "none", "waits for the change to land");
    await late;

    // Once the query matches it is checked on two more frames, the time WebKit needs to restyle.
    await page.evaluate(() => {
      const was = window.matchMedia.bind(window);
      window.matchMedia = q => { const m = was(q); if (m.matches) window.matches++; return m; };
    });
    let polls;
    const counted = {
      emulateMedia: real,
      isClosed: () => false,
      waitForFunction: async (...args) => {
        await page.evaluate(() => { window.matches = 0; });
        await page.waitForFunction(...args);
        polls = await page.evaluate(() => window.matches);
      },
    };
    await wrapEmulateMedia(counted).emulateMedia({ reducedMotion: "no-preference" });
    assert.equal(polls, 3, "one match, then two frames");
    polls = null;
    await counted.emulateMedia({ reducedMotion: null });
    assert.equal(polls, 0, "a reset has no query to match, but still waits for the restyle");

    // A paused page.clock fakes requestAnimationFrame; the wait must not hang on it.
    await page.clock.install();
    await page.clock.pauseAt(Date.now() + 60000);
    wrapEmulateMedia(page);
    for (const reducedMotion of ["reduce", null]) {
      let timer;
      const hung = new Promise((_, no) => { timer = setTimeout(() => no(new Error(`emulateMedia(${reducedMotion}) hangs on a paused clock`)), 10000); });
      await Promise.race([page.emulateMedia({ reducedMotion }), hung]);
      clearTimeout(timer);
    }
    await page.close();
    await page.emulateMedia({ reducedMotion: "reduce" }).then(() => assert.fail("a closed page can't be emulated"), e => assert.match(e.message, /closed/));

    console.log(`ok  js_harness emulateMedia sync (${ENGINE})`);
  } finally {
    await browser.close();
  }
})();
