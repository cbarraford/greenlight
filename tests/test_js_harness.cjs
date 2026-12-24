// Tests for shared Playwright harness helpers (WebKit emulateMedia synchronization, media query mapping).
//   NODE_PATH=…/node_modules node tests/test_js_harness.cjs
const assert = require("assert");
const { launchBrowser, ENGINE, emulatedMediaQueries, wrapEmulateMedia } = require("./js_harness.cjs");

const STYLE_HTML = `<!doctype html><style>
@keyframes spin { to { transform: rotate(360deg); } }
.ring { animation: spin .9s linear infinite; color: rgb(10, 20, 30); border-bottom: 1px dashed rgb(1, 2, 3); }
@media (prefers-reduced-motion: reduce) { .ring { animation: none !important; } }
@media (prefers-contrast: more) { .ring { border-bottom-style: solid; } }
@media (prefers-color-scheme: dark) { .ring { color: rgb(200, 210, 220); } }
</style><div class="ring"></div>`;

(async () => {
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
    // Pages from browser.newPage() and browser.newContext().newPage() both settle @media styles.
    const ctx = await browser.newContext({ viewport: { width: 400, height: 300 } });
    const ctxPage = await ctx.newPage();
    if (ENGINE === "webkit") {
      assert.equal(ctxPage._glEmulateMediaWrapped, true, "WebKit context pages auto-wrap emulateMedia");
    } else {
      wrapEmulateMedia(ctxPage);
      assert.equal(ctxPage._glEmulateMediaWrapped, true, "wrapEmulateMedia marks wrapped page");
      // Calling twice is idempotent and does not double-wrap.
      const fn = ctxPage.emulateMedia;
      assert.equal(wrapEmulateMedia(ctxPage).emulateMedia, fn, "wrapEmulateMedia is idempotent");
    }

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

    // Verify browser.newPage() directly as well (the path used by test_terminal.cjs / test_dashboard.cjs).
    const page = await browser.newPage({ viewport: { width: 400, height: 300 } });
    if (ENGINE === "webkit") {
      assert.equal(page._glEmulateMediaWrapped, true, "WebKit direct pages auto-wrap emulateMedia");
    } else {
      wrapEmulateMedia(page);
    }
    await page.setContent(STYLE_HTML);
    await page.emulateMedia({ reducedMotion: "no-preference" });
    assert.equal((await readRing(page)).anim, "spin");
    await page.emulateMedia({ reducedMotion: "reduce" });
    assert.equal((await readRing(page)).anim, "none");
    await page.close();

    console.log(`ok  js_harness emulateMedia sync (${ENGINE})`);
  } finally {
    await browser.close();
  }
})();
