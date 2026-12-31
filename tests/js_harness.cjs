// Shared Playwright browser launcher and optional Chromium V8 JS coverage recorder.
// Usage:
//   const { launchBrowser, ENGINE, pw } = require("./js_harness.cjs");
// When JS_COV_DIR is set (and ENGINE === "chromium"), every page opened on the launched browser
// automatically collects V8 JS coverage and writes raw JSON chunks to JS_COV_DIR on close.
const fs = require("fs"), path = require("path"), os = require("os");

const ENGINE = (process.env.BROWSER || "chromium").toLowerCase();

function _glPwDirs(home, engine = ENGINE) {
  const cacheDir = path.join(home, ".cache");
  let entries;
  try { entries = fs.readdirSync(cacheDir); } catch { return []; }
  const parseVer = name => {
    const m = /^gl-pw-(\d+)\.(\d+)\.(\d+)/.exec(name);
    return m ? [+m[1], +m[2], +m[3]] : [0, 0, 0];
  };
  return entries
    .filter(d => d.startsWith("gl-pw-"))
    .sort((a, b) => {
      const aMatch = a.endsWith(`-${engine}`) ? 1 : 0;
      const bMatch = b.endsWith(`-${engine}`) ? 1 : 0;
      if (aMatch !== bMatch) return bMatch - aMatch;
      const av = parseVer(a), bv = parseVer(b);
      for (let i = 0; i < 3; i++) if (av[i] !== bv[i]) return bv[i] - av[i];
      return b.localeCompare(a);
    })
    .map(d => path.join(cacheDir, d, "node_modules/playwright-core"));
}

function loadPlaywright(opts = {}) {
  const req = opts.requireFn || require;
  const home = opts.home || os.homedir();
  const engine = (opts.engine || ENGINE).toLowerCase();
  const base = opts.baseCandidates || [
    "/tmp/pw/node_modules/playwright-core",
    path.join(home, ".cache/ms-playwright/node_modules/playwright-core"),
  ];
  try { return req("playwright-core"); } catch {}
  try { return req("playwright"); } catch {}
  const candidates = [...base, ..._glPwDirs(home, engine)];
  for (const c of candidates) {
    if (!fs.existsSync(c)) continue;
    try { return req(c); } catch {}
  }
  if (opts.noExit) throw new Error("playwright-core not found");
  console.error("needs playwright-core: npm i playwright-core, then run with NODE_PATH=<that>/node_modules");
  process.exit(2);
}

const pw = loadPlaywright();
const { chromium, webkit } = pw;

function browserPath() {
  if (process.env.CHROME) return process.env.CHROME;
  const root = path.join(os.homedir(), ".cache", "ms-playwright");
  const dirs = fs.existsSync(root)
    ? fs.readdirSync(root).filter(d => /^chromium(_headless_shell)?-\d+$/.test(d)).sort().reverse()
    : [];
  for (const d of dirs) {
    for (const rel of [
      "chrome-headless-shell-linux64/chrome-headless-shell",
      "chrome-linux/chrome",
      "chrome-headless-shell-mac-arm64/chrome-headless-shell",
      "chrome-mac/Chromium.app/Contents/MacOS/Chromium",
    ]) {
      const p = path.join(root, d, rel);
      if (fs.existsSync(p)) return p;
    }
  }
  return undefined;
}

let covSeq = 0;

function emulatedMediaQueries(opts) {
  if (!opts || typeof opts !== "object") return [];
  const qs = [];
  if (opts.media === "screen" || opts.media === "print") qs.push(opts.media);
  if (opts.colorScheme === "light" || opts.colorScheme === "dark") qs.push(`(prefers-color-scheme: ${opts.colorScheme})`);
  if (opts.reducedMotion === "reduce" || opts.reducedMotion === "no-preference") qs.push(`(prefers-reduced-motion: ${opts.reducedMotion})`);
  if (opts.forcedColors === "active" || opts.forcedColors === "none") qs.push(`(forced-colors: ${opts.forcedColors})`);
  if (opts.contrast === "more" || opts.contrast === "no-preference") qs.push(`(prefers-contrast: ${opts.contrast})`);
  return qs;
}

// WebKit's Page.overrideUserPreference resolves before its WebProcess finishes
// RenderingUpdateStep::MediaQueryEvaluation and Style::Scope invalidation, so an immediate
// getComputedStyle() can read stale @media rules. Wait until matchMedia agrees, plus two frames when
// stylesheets are loaded. waitForFunction polls on the real requestAnimationFrame, so a test's paused
// page.clock can't stall it, and it has a timeout. Playwright passes every poll the same `w`: it counts them.
function wrapEmulateMedia(page) {
  if (page._glEmulateMediaWrapped) return page;
  page._glEmulateMediaWrapped = true;
  const orig = page.emulateMedia.bind(page);
  page.emulateMedia = async opts => {
    await orig(opts);
    if (!opts || page.isClosed()) return;
    await page.waitForFunction(
      w => w.queries.every(q => matchMedia(q).matches) && (!document.styleSheets.length || w.frames++ >= 2),
      { queries: emulatedMediaQueries(opts), frames: 0 },
    );
  };
  return page;
}

async function launchBrowser() {
  const browser = ENGINE === "webkit"
    ? await webkit.launch()
    : await chromium.launch({ executablePath: browserPath() });

  if (ENGINE === "webkit") {
    // Every page starts in a context (browser.newPage() makes its own), and "page" also fires for popups.
    const origNewContext = browser.newContext.bind(browser);
    browser.newContext = async (...args) => {
      const ctx = await origNewContext(...args);
      ctx.on("page", wrapEmulateMedia);
      return ctx;
    };
    return browser;
  }

  const covDir = process.env.JS_COV_DIR;
  if (!covDir || ENGINE !== "chromium") return browser;

  fs.mkdirSync(covDir, { recursive: true });
  const activePages = new Set();
  const origNewPage = browser.newPage.bind(browser);
  const origClose = browser.close.bind(browser);

  async function flushPage(page) {
    if (!activePages.has(page)) return;
    activePages.delete(page);
    try {
      const entries = await page.coverage.stopJSCoverage();
      const out = path.join(covDir, `v8-${process.pid}-${++covSeq}.json`);
      fs.writeFileSync(out, JSON.stringify(entries));
    } catch {}
  }

  browser.newPage = async (...args) => {
    const page = await origNewPage(...args);
    try {
      await page.coverage.startJSCoverage({ resetOnNavigation: false });
      activePages.add(page);
      const origPageClose = page.close.bind(page);
      page.close = async (...cArgs) => {
        await flushPage(page);
        return origPageClose(...cArgs);
      };
    } catch {}
    return page;
  };

  browser.close = async (...args) => {
    for (const page of [...activePages]) {
      await flushPage(page);
    }
    return origClose(...args);
  };

  return browser;
}

// SHARD=k/n (scripts/run_js_tests.py): run only the k-th of n contiguous slices of a file's tests, so a long file runs in parallel
function shard(tests) {
  const m = /^(\d+)\/(\d+)$/.exec(process.env.SHARD || "");
  if (!m) return tests;
  const [k, n] = [+m[1], +m[2]], size = Math.ceil(tests.length / n);
  if (k >= n) throw new Error(`SHARD=${k}/${n}: slices count from 0, so the last is ${n - 1}/${n}`);  // it would run nothing and pass
  return tests.slice(k * size, (k + 1) * size);
}

// An init script: append(null) and its kin write the word "null" on the page, so they fail the test as an uncaught error.
function strayNull() {
  for (const P of [Element.prototype, DocumentFragment.prototype]) for (const m of ["append", "prepend", "replaceChildren"]) {
    const was = P[m];
    P[m] = function (...kids) {
      if (kids.some(k => k == null)) { const e = new Error(`${m}() writes a stray "${kids.find(k => k == null)}"`); setTimeout(() => { throw e }) }
      return was.apply(this, kids);
    };
  }
}

// Open Center's Full send view as a person does: "Go to Full send" when that's where everything is, else search for one Chief
// drives, click the note's "N in Full send", and clear the field.
async function openFullSend(page) {
  if (await page.isVisible("#none-fs")) await page.click("#none-fs");
  else {
    const name = await page.evaluate(() => fsPucks()[0]?.name);
    if (!name) throw new Error("nothing is in full send, so no control opens its view");
    await page.click("#q"); await page.keyboard.press("ControlOrMeta+a"); await page.keyboard.type(name);
    await page.click("#qn-other");
    await page.click("#q"); await page.keyboard.press("Escape"); await page.keyboard.press("Escape");  // clears the field, then leaves it
  }
  const at = await page.evaluate(() => [ui.view, ui.q]);
  if (at.join() !== "fullsend,") throw new Error(`Full send didn't open: ${at}`);
}

module.exports = {
  openFullSend, strayNull,
  pw,
  chromium,
  webkit,
  ENGINE,
  browserPath,
  launchBrowser,
  loadPlaywright,
  shard,
  emulatedMediaQueries,
  wrapEmulateMedia,
};
