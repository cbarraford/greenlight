#!/usr/bin/env node
// Cross-Engine Differential Fuzzer (Playwright Chromium vs WebKit) for Greenlight's HTML/JS surfaces.
//
// Usage:
//   node tests/diff_fuzz.cjs [--seed N] [--steps 12] [--json] [--browsers chromium,webkit] [--pages dashboard,terminal,stage]
//
// Runs engines strictly sequentially (Chromium -> close -> WebKit -> close) so peak RSS stays well
// under ~350 MB on 8 GB hosts. Replays identical seeded interactions across dashboard.html,
// terminal.html, and stage.html at 2 viewports (682x520 narrow, 1300x900 wide) and 2 themes
// (light, dark). Any detected divergence is re-run a 2nd time on the same seed and ONLY reported
// when it reproduces 2/2 times.
"use strict";

const fs = require("fs");
const os = require("os");
const path = require("path");

const DEFAULT_SEED = 42;
const DEFAULT_STEPS = 12;
const DEFAULT_BROWSERS = ["chromium", "webkit"];
const DEFAULT_PAGES = ["dashboard", "terminal", "stage"];
const LAYOUT_DELTA_PX = 12;
const ACTION_TIMEOUT_MS = 3000;

const VIEWPORTS = [
  { name: "narrow", width: 682, height: 520 },
  { name: "wide", width: 1300, height: 900 },
];
const THEMES = ["light", "dark"];

const PAGE_FILE = {
  dashboard: "app/dashboard.html",
  terminal: "app/terminal.html",
  stage: "app/stage.html",
};

// Landmarks to track per surface. `chrome: true` checks full 4-axis bounds + viewport fit;
// `chrome: false` checks position, width, visibility, and collapse/horizontal-overflow parity.
const LANDMARKS = {
  dashboard: [
    { sel: "#bar", chrome: true },
    { sel: "#bar .title", chrome: true },
    { sel: "#bar .seg", chrome: true },
    { sel: "#bar #q", chrome: true },
    { sel: "#bar .back", chrome: true },
    { sel: "#main", chrome: false },
    { sel: "#foot", chrome: true },
    { sel: "#hcard", chrome: true },
    { sel: ".sheet", chrome: true },
    { sel: "#umpop", chrome: true },
    { sel: ".toast", chrome: true },
  ],
  terminal: [
    { sel: "#side", chrome: true },
    { sel: "#shead", chrome: true },
    { sel: "#shead .ttl", chrome: true },
    { sel: "#jump", chrome: true },
    { sel: "#tree", chrome: false },
    { sel: "#main", chrome: false },
    { sel: "#bar", chrome: true },
    { sel: "#tabs", chrome: true },
    { sel: "#stage", chrome: true },
    { sel: "#bfoot", chrome: true },
    { sel: "#sfoot", chrome: true },
    { sel: "#pal .pbox", chrome: true },
    { sel: "#dlg form", chrome: true },
    { sel: "#umpop", chrome: true },
  ],
  stage: [
    { sel: "#s", chrome: false },
    { sel: "#s h1", chrome: true },
    { sel: "#status", chrome: true },
    { sel: "table.grid", chrome: false },
    { sel: "svg.chart", chrome: true },
    { sel: "ol.life", chrome: false },
    { sel: ".foot", chrome: true },
    { sel: ".options", chrome: true },
    { sel: "iframe", chrome: true },
  ],
};

function parseListArg(raw, fallback) {
  const parts = String(raw || "")
    .split(",")
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean);
  return parts.length ? [...new Set(parts)] : [...fallback];
}

function parseArgs(argv) {
  const opts = {
    seed: DEFAULT_SEED,
    steps: DEFAULT_STEPS,
    json: false,
    browsers: [...DEFAULT_BROWSERS],
    pages: [...DEFAULT_PAGES],
    help: false,
  };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--json") {
      opts.json = true;
    } else if (a === "--help" || a === "-h") {
      opts.help = true;
    } else if (a === "--seed" && i + 1 < argv.length) {
      const n = Number.parseInt(argv[++i], 10);
      opts.seed = Number.isFinite(n) ? n : DEFAULT_SEED;
    } else if (a.startsWith("--seed=")) {
      const n = Number.parseInt(a.slice(7), 10);
      opts.seed = Number.isFinite(n) ? n : DEFAULT_SEED;
    } else if (a === "--steps" && i + 1 < argv.length) {
      const n = Number.parseInt(argv[++i], 10);
      opts.steps = Number.isFinite(n) && n >= 1 ? n : DEFAULT_STEPS;
    } else if (a.startsWith("--steps=")) {
      const n = Number.parseInt(a.slice(8), 10);
      opts.steps = Number.isFinite(n) && n >= 1 ? n : DEFAULT_STEPS;
    } else if (a === "--browsers" && i + 1 < argv.length) {
      opts.browsers = parseListArg(argv[++i], DEFAULT_BROWSERS);
    } else if (a.startsWith("--browsers=")) {
      opts.browsers = parseListArg(a.slice(11), DEFAULT_BROWSERS);
    } else if (a === "--pages" && i + 1 < argv.length) {
      opts.pages = parseListArg(argv[++i], DEFAULT_PAGES).filter((p) => Object.hasOwn(PAGE_FILE, p));
      if (!opts.pages.length) opts.pages = [...DEFAULT_PAGES];
    } else if (a.startsWith("--pages=")) {
      opts.pages = parseListArg(a.slice(8), DEFAULT_PAGES).filter((p) => Object.hasOwn(PAGE_FILE, p));
      if (!opts.pages.length) opts.pages = [...DEFAULT_PAGES];
    }
  }
  return opts;
}

// Mulberry32 deterministic PRNG (pure 32-bit integer arithmetic).
function createRng(seed) {
  let a = (Number(seed) || 0) >>> 0;
  return function next() {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function hashString(str) {
  let h = 2166136261 >>> 0;
  for (let i = 0; i < str.length; i++) {
    h ^= str.charCodeAt(i);
    h = Math.imul(h, 16777619) >>> 0;
  }
  return h;
}

const DASH_ACTIONS = [
  "view_list",
  "view_overview",
  "search_query",
  "search_clear",
  "hover_card",
  "hover_card_hide",
  "open_page",
  "close_page",
  "usage_popover",
  "new_task_open",
  "new_task_close",
  "escape_key",
];

const TERM_ACTIONS = [
  "toggle_side",
  "palette_open",
  "palette_search",
  "palette_close",
  "new_tab",
  "switch_tab",
  "close_tab",
  "picker_open",
  "new_ws_open",
  "dialog_close",
  "toggle_section",
  "usage_popover",
];

const STAGE_ACTIONS = [
  "wait_listening",
  "spec_table",
  "spec_lifecycle",
  "spec_diff",
  "spec_timeline",
  "spec_steps",
  "chart_bar",
  "chart_line",
  "chart_pie",
  "text_doc",
  "status_on",
  "status_off",
  "options_on",
  "history_back",
  "history_forward",
  "look_cycle",
  "html_sandbox",
];

const SEARCH_QUERIES = ["auth", "review", "billing", "zzz-none", ""];
const PALETTE_QUERIES = ["auth", "review", "local", "shipped", ""];
const STAGE_LOOKS = ["default", "phosphor", "orb"];
const DASH_PUCK_NAMES = ["auth-retry", "billing-cache", "review-ready", "ci-flaky-spec"];
const TERM_SECTIONS = ["Done", "Workspaces", "Waiting on others"];

function generateScenarioActions(surface, viewportName, theme, seed, steps) {
  const subSeed = (hashString(`${surface}|${viewportName}|${theme}`) ^ ((seed >>> 0) * 2654435761)) >>> 0;
  const rng = createRng(subSeed);
  const catalog = surface === "dashboard" ? DASH_ACTIONS : surface === "terminal" ? TERM_ACTIONS : STAGE_ACTIONS;
  const actions = [];
  for (let i = 0; i < steps; i++) {
    const op = catalog[Math.floor(rng() * catalog.length)];
    const action = { step: i + 1, op };
    if (op === "search_query") action.query = SEARCH_QUERIES[Math.floor(rng() * SEARCH_QUERIES.length)];
    if (op === "palette_search") action.query = PALETTE_QUERIES[Math.floor(rng() * PALETTE_QUERIES.length)];
    if (op === "hover_card" || op === "open_page") {
      action.target = DASH_PUCK_NAMES[Math.floor(rng() * DASH_PUCK_NAMES.length)];
    }
    if (op === "toggle_section") {
      action.section = TERM_SECTIONS[Math.floor(rng() * TERM_SECTIONS.length)];
    }
    if (op === "look_cycle") {
      action.look = STAGE_LOOKS[Math.floor(rng() * STAGE_LOOKS.length)];
    }
    if (op === "usage_popover") {
      action.provider = rng() < 0.5 ? "claude" : "codex";
    }
    actions.push(action);
  }
  return actions;
}

function generatePlan(seed, steps, pages = DEFAULT_PAGES) {
  const scenarios = [];
  for (const surface of pages) {
    for (const vp of VIEWPORTS) {
      for (const theme of THEMES) {
        scenarios.push({
          id: `${surface}:${vp.name}:${theme}`,
          surface,
          viewport: { ...vp },
          theme,
          actions: generateScenarioActions(surface, vp.name, theme, seed, steps),
        });
      }
    }
  }
  return scenarios;
}

function loadPlaywright() {
  if (process.env.DIFF_FUZZ_NO_PLAYWRIGHT === "1") return null;
  try {
    return require("playwright-core");
  } catch {}
  try {
    return require("playwright");
  } catch {}
  const home = os.homedir();
  const candidates = [
    "/tmp/greenlight-playwright/node_modules/playwright-core",
    "/tmp/pw/node_modules/playwright-core",
    path.join(home, "node_modules/playwright-core"),
    path.join(home, ".cache/ms-playwright/node_modules/playwright-core"),
    path.join(home, "Library/Caches/ms-playwright/node_modules/playwright-core"),
  ];
  for (const c of candidates) {
    if (fs.existsSync(c)) {
      try {
        return require(c);
      } catch {}
    }
  }
  return null;
}

function cacheRoots() {
  const home = os.homedir();
  const roots = [
    process.env.PLAYWRIGHT_BROWSERS_PATH,
    path.join(home, ".cache", "ms-playwright"),
    path.join(home, "Library", "Caches", "ms-playwright"),
  ].filter(Boolean);
  return [...new Set(roots)].filter((r) => fs.existsSync(r));
}

function findChromiumExecutable(pw) {
  if (process.env.DIFF_FUZZ_CHROMIUM_EXE) {
    return fs.existsSync(process.env.DIFF_FUZZ_CHROMIUM_EXE) ? process.env.DIFF_FUZZ_CHROMIUM_EXE : null;
  }
  if (process.env.CHROME && fs.existsSync(process.env.CHROME)) return process.env.CHROME;
  try {
    const def = pw.chromium.executablePath();
    if (def && fs.existsSync(def)) return def;
  } catch {}
  const rels = [
    "chrome-headless-shell-linux64/chrome-headless-shell",
    "chrome-linux64/chrome",
    "chrome-linux/chrome",
    "chrome-headless-shell-mac-arm64/chrome-headless-shell",
    "chrome-headless-shell-mac-x64/chrome-headless-shell",
    "chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
    "chrome-mac/Chromium.app/Contents/MacOS/Chromium",
  ];
  for (const root of cacheRoots()) {
    const dirs = fs
      .readdirSync(root)
      .filter((d) => /^chromium(_headless_shell)?-\d+$/.test(d))
      .sort()
      .reverse();
    for (const d of dirs) {
      for (const rel of rels) {
        const full = path.join(root, d, rel);
        if (fs.existsSync(full)) return full;
      }
    }
  }
  return null;
}

function findWebkitExecutable(pw) {
  if (process.env.DIFF_FUZZ_WEBKIT_EXE) {
    return fs.existsSync(process.env.DIFF_FUZZ_WEBKIT_EXE) ? process.env.DIFF_FUZZ_WEBKIT_EXE : null;
  }
  if (process.env.WEBKIT && fs.existsSync(process.env.WEBKIT)) return process.env.WEBKIT;
  try {
    const def = pw.webkit.executablePath();
    if (def && fs.existsSync(def)) return def;
  } catch {}
  const rels = ["pw_run.sh", "Playwright.app/Contents/MacOS/Playwright"];
  for (const root of cacheRoots()) {
    const dirs = fs
      .readdirSync(root)
      .filter((d) => /^webkit-\d+$/.test(d))
      .sort()
      .reverse();
    for (const d of dirs) {
      for (const rel of rels) {
        const full = path.join(root, d, rel);
        if (fs.existsSync(full)) return full;
      }
    }
  }
  return null;
}

async function launchEngine(pw, engineName) {
  if (engineName === "chromium") {
    const exe = findChromiumExecutable(pw);
    if (!exe) return { browser: null, reason: "chromium_missing", detail: "chromium binary not found" };
    try {
      const browser = await pw.chromium.launch({ executablePath: exe });
      return { browser, reason: null, detail: null };
    } catch (err) {
      return { browser: null, reason: "chromium_missing", detail: String(err && err.message ? err.message : err) };
    }
  }
  if (engineName === "webkit") {
    const exe = findWebkitExecutable(pw);
    if (!exe) return { browser: null, reason: "webkit_missing", detail: "webkit binary not found" };
    try {
      const launchOpts = {};
      if (process.env.DIFF_FUZZ_WEBKIT_EXE || process.env.WEBKIT) {
        launchOpts.executablePath = exe;
      } else {
        let defPath = "";
        try {
          defPath = pw.webkit.executablePath();
        } catch {}
        if (!defPath || !fs.existsSync(defPath)) {
          launchOpts.executablePath = exe;
        }
      }
      const browser = await pw.webkit.launch(launchOpts);
      return { browser, reason: null, detail: null };
    } catch (err) {
      return { browser: null, reason: "webkit_missing", detail: String(err && err.message ? err.message : err) };
    }
  }
  return { browser: null, reason: `${engineName}_unsupported`, detail: `unsupported browser: ${engineName}` };
}

// Fast preflight so missing binaries or missing host WebKit libs skip in <0.5s without running Chromium first.
async function preflightBrowsers(pw, browsers) {
  for (const engineName of browsers) {
    if (engineName === "chromium") {
      if (!findChromiumExecutable(pw)) return { ok: false, reason: "chromium_missing" };
    } else if (engineName === "webkit") {
      if (!findWebkitExecutable(pw)) return { ok: false, reason: "webkit_missing" };
    } else {
      return { ok: false, reason: `${engineName}_unsupported` };
    }
  }
  // On Linux, WebKit may have a cached binary but lack host shared libs (e.g. libgstreamer). Probe launchability once.
  if (browsers.includes("webkit") && process.platform === "linux") {
    const probe = await launchEngine(pw, "webkit");
    if (!probe.browser) return { ok: false, reason: probe.reason || "webkit_missing" };
    await probe.browser.close().catch(() => {});
  }
  return { ok: true, reason: null };
}

function makeDashboardSnap(nowSec) {
  const nowMs = nowSec * 1000;
  const base = (name, goal, state, extra = {}) => ({
    name,
    path: "/w/" + name,
    project: extra.project || "acme/widgets",
    goal,
    state,
    why: extra.why || "",
    progress: extra.progress || 0.5,
    steps: extra.steps || ["mr_open", "ci_green", "verified", "ready", "merge"],
    step_index: extra.stepIndex || 1,
    step: extra.step || "ci_green",
    owner: extra.owner || "agent",
    hidden: false,
    action: extra.action || "",
    changed: nowSec - 120,
    agent: {
      state: extra.agentState || "idle",
      type: extra.agentType || "claude",
      last: extra.agentLast || "",
      since: nowMs - 180000,
      task: extra.agentTask || goal,
      tool: extra.agentTool || "",
      input: "",
    },
    mr: extra.mr || null,
    branch: "feat/" + name,
    puck: null,
    sig: name + "-" + state,
    built: extra.built !== undefined ? extra.built : true,
    moves: extra.moves || [],
  });

  return {
    ts: nowSec,
    scanned: nowSec - 180,
    usage: [
      {
        id: "claude",
        name: "Claude",
        state: "ok",
        at: nowSec,
        windows: [
          { label: "5h", pct: 42, resets: nowSec + 5400 },
          { label: "Week", pct: 28, resets: nowSec + 172800 },
        ],
      },
      {
        id: "codex",
        name: "Codex",
        state: "ok",
        at: nowSec,
        windows: [{ label: "Week", pct: 84, resets: nowSec + 86400 }],
      },
    ],
    pucks: [
      base("auth-retry", "Retry transient token refresh errors", "needs", {
        why: "Agent is waiting on your choice",
        agentState: "waiting",
        agentType: "claude",
        agentLast: "Should refresh tokens expire after 7 or 30 days?",
        mr: {
          iid: 101,
          ref: "!101",
          state: "opened",
          title: "Retry token refresh",
          target_branch: "main",
          pipeline: "failed",
          threads: 2,
          web_url: "https://example.invalid/mr/101",
        },
        moves: [
          { kind: "threads", n: 2, prompt: "resolve threads", own: false, repo: "widgets" },
          { kind: "review", prompt: "review diff", own: true, repo: "widgets" },
        ],
      }),
      base("billing-cache", "Add read-through cache for invoice lookup", "working", {
        agentState: "working",
        agentType: "codex",
        agentTool: "shell",
        mr: {
          iid: 104,
          ref: "!104",
          state: "opened",
          title: "Invoice cache",
          target_branch: "main",
          pipeline: "running",
          threads: 0,
          web_url: "https://example.invalid/mr/104",
        },
      }),
      base("ci-flaky-spec", "Stabilize retry backoff timing test", "crashed", {
        why: "Pipeline failed on retry assertion",
        mr: {
          iid: 108,
          ref: "!108",
          state: "opened",
          title: "Fix retry flake",
          target_branch: "main",
          pipeline: "failed",
          threads: 1,
          web_url: "https://example.invalid/mr/108",
        },
        moves: [{ kind: "ci", jobs: ["unit"], prompt: "fix ci", own: true, repo: "widgets" }],
      }),
      base("review-ready", "Ready for maintainer review", "raised", {
        project: "octo/greenlight",
        why: "Waiting for approval",
        mr: {
          iid: 112,
          ref: "!112",
          state: "opened",
          title: "Maintainer review",
          target_branch: "main",
          pipeline: "success",
          threads: 0,
          web_url: "https://example.invalid/mr/112",
        },
        moves: [{ kind: "merge", how: "Squash", target: "main" }],
      }),
      base("docs-polish", "Clarify CLI flag defaults", "queued", { project: "octo/greenlight" }),
      base("shipped-cleanup", "Remove deprecated flag aliases", "done", { project: "acme/widgets" }),
    ],
  };
}

const DASH_REPOS = {
  op: "repos",
  arg: "-",
  repos: [
    { name: "widgets", host: "gitlab", path: "acme/widgets" },
    { name: "greenlight", host: "github", path: "octo/greenlight" },
  ],
};

function makeTermTrees(nowSec) {
  return {
    ts: nowSec,
    scanned: nowSec - 180,
    usage: [
      {
        id: "claude",
        name: "Claude",
        state: "ok",
        at: nowSec,
        windows: [
          { label: "5h", pct: 42, resets: nowSec + 5400 },
          { label: "Week", pct: 28, resets: nowSec + 172800 },
        ],
      },
      {
        id: "codex",
        name: "Codex",
        state: "ok",
        at: nowSec,
        windows: [{ label: "Week", pct: 84, resets: nowSec + 86400 }],
      },
    ],
    trees: [
      { ade: "orca", project: "acme/widgets", name: "widgets", path: "/w/widgets", branch: "main", main: true, agent: "none" },
      { ade: "orca", project: "acme/widgets", name: "auth-retry", path: "/w/auth-retry", branch: "feat/auth-retry", main: false, agent: "working", state: "working" },
      {
        ade: "cmux",
        project: "octo/greenlight",
        name: "layout-checks",
        path: "/w/layout-checks",
        branch: "feat/layout-checks",
        main: false,
        agent: "waiting",
        state: "needs",
        why: "waiting on answer",
        mr: { ref: "!51", state: "opened", pipeline: "failed", threads: 2, rebase: true },
      },
      { ade: "cmux", project: "octo/greenlight", name: "review-ready", path: "/w/review-ready", branch: "feat/review", main: false, agent: "none", state: "quiet", why: "waiting on reviewer" },
      { ade: "cmux", project: "octo/greenlight", name: "shipped-cleanup", path: "/w/shipped-cleanup", branch: "feat/done", main: false, agent: "none", state: "done", mr: { ref: "!40", state: "merged", pipeline: "success", threads: 0 } },
    ],
  };
}

const TERM_PROJECTS = [
  { id: "p1", name: "Platform", repos: ["acme/widgets"], dirs: [] },
  { id: "p2", name: "Greenlight", repos: ["octo/greenlight"], dirs: [] },
];

function makeTermStageDir() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gl-diff-fuzz-term-"));
  fs.copyFileSync(path.join(__dirname, "../app/terminal.html"), path.join(dir, "terminal.html"));
  fs.copyFileSync(path.join(__dirname, "../app/vendor/ghostty-web.js"), path.join(dir, "ghostty-web.js"));
  return dir;
}

// Finish finite entry/exit CSS animations and wait 2 rAFs so both engines measure settled layout.
async function settleFrames(page) {
  await page.evaluate(
    () =>
      new Promise((resolve) => {
        if (typeof document.getAnimations === "function") {
          for (const anim of document.getAnimations()) {
            try {
              const timing = anim.effect && anim.effect.getTiming ? anim.effect.getTiming() : null;
              if (timing && timing.iterations !== Infinity) anim.finish();
            } catch {}
          }
        }
        requestAnimationFrame(() => requestAnimationFrame(resolve));
      })
  );
}

async function captureProbe(page, surface) {
  await settleFrames(page);
  const defs = LANDMARKS[surface] || [];
  return page.evaluate(
    ({ defs: landmarkDefs, surf }) => {
      const doc = document.documentElement;
      const body = document.body;
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      const sbX = Math.max(0, vw - doc.clientWidth);
      const sbY = Math.max(0, vh - doc.clientHeight);
      const docOverflow = doc.scrollWidth - doc.clientWidth;
      const bodyOverflow = body.scrollWidth - body.clientWidth;

      function isVisibleEl(el) {
        if (!el) return false;
        for (let cur = el; cur && cur.nodeType === 1; cur = cur.parentElement) {
          if (cur.hidden) return false;
          const cs = getComputedStyle(cur);
          if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity) === 0) {
            return false;
          }
        }
        return true;
      }

      const landmarks = {};
      for (const item of landmarkDefs) {
        const el = document.querySelector(item.sel);
        if (!el) {
          landmarks[item.sel] = { present: false, visible: false, chrome: item.chrome };
          continue;
        }
        const vis = isVisibleEl(el);
        const r = el.getBoundingClientRect();
        const nonZero = r.width > 0.5 && r.height > 0.5;
        const inViewport =
          vis &&
          nonZero &&
          r.left >= -2 &&
          r.top >= -2 &&
          r.right <= vw + 2 &&
          r.bottom <= vh + 2;
        const hClipped = vis && nonZero && (r.left < -4 || r.right > vw + 4);
        const vClipped = item.chrome && vis && nonZero && (r.top < -4 || r.bottom > vh + 4);
        landmarks[item.sel] = {
          present: true,
          visible: vis && nonZero,
          chrome: item.chrome,
          left: Math.round(r.left * 10) / 10,
          top: Math.round(r.top * 10) / 10,
          right: Math.round(r.right * 10) / 10,
          bottom: Math.round(r.bottom * 10) / 10,
          width: Math.round(r.width * 10) / 10,
          height: Math.round(r.height * 10) / 10,
          inViewport,
          offViewport: hClipped || vClipped,
        };
      }

      let state = {};
      if (surf === "dashboard") {
        const activeBtn = document.querySelector("#bar .seg button[aria-pressed='true']");
        const bcrumb = document.querySelector("#bar .bcrumb");
        const q = document.getElementById("q");
        state = {
          view: activeBtn ? activeBtn.textContent.trim() : "",
          onPage: Boolean(bcrumb && isVisibleEl(bcrumb)),
          pageName: bcrumb && isVisibleEl(bcrumb) ? bcrumb.textContent.trim() : "",
          sheetOpen: Boolean(document.querySelector(".sheet") && isVisibleEl(document.querySelector(".sheet"))),
          hoverCardOpen: Boolean(document.getElementById("hcard") && isVisibleEl(document.getElementById("hcard"))),
          usagePopoverOpen: Boolean(document.getElementById("umpop") && isVisibleEl(document.getElementById("umpop"))),
          toastVisible: Boolean(document.querySelector(".toast") && isVisibleEl(document.querySelector(".toast"))),
          searchValue: q ? q.value : "",
        };
      } else if (surf === "terminal") {
        const pal = document.getElementById("pal");
        const dlg = document.getElementById("dlg");
        const umpop = document.getElementById("umpop");
        const tabs = Array.from(document.querySelectorAll("#tabs .tab"));
        const activeIdx = tabs.findIndex(
          (t) => t.classList.contains("on") || t.getAttribute("aria-selected") === "true"
        );
        const shutBoxes = Array.from(document.querySelectorAll("#tree .box.shut"))
          .map((b) => b.className.split(/\s+/).filter((c) => c.startsWith("s-")).join(","))
          .sort();
        state = {
          sidebarOpen: !body.classList.contains("noside"),
          paletteOpen: Boolean(pal && !pal.hidden && isVisibleEl(pal)),
          dialogOpen: Boolean(dlg && !dlg.hidden && isVisibleEl(dlg)),
          usagePopoverOpen: Boolean(umpop && isVisibleEl(umpop)),
          tabCount: tabs.length,
          activeTabIdx: activeIdx,
          collapsedSections: shutBoxes,
        };
      } else if (surf === "stage") {
        const s = document.getElementById("s");
        const status = document.getElementById("status");
        const cls = s
          ? s.className
              .split(/\s+/)
              .filter((c) => c && c !== "fresh" && c !== "born")
              .sort()
              .join(" ")
          : "";
        const rawMaxW = s && s.classList.contains("doc") ? parseFloat(getComputedStyle(s).maxWidth) : 0;
        const docMeasurePx = Number.isFinite(rawMaxW) ? Math.round(rawMaxW * 10) / 10 : 0;
        state = {
          stageClass: cls,
          look: doc.dataset.look || "default",
          statusVisible: Boolean(status && isVisibleEl(status)),
          hasChart: Boolean(document.querySelector("svg.chart")),
          hasTable: Boolean(document.querySelector("table.grid")),
          hasIframe: Boolean(document.querySelector("iframe")),
          optionCount: document.querySelectorAll(".options .option").length,
        };
        return { vw, vh, sbX, sbY, docMeasurePx, docOverflow, bodyOverflow, landmarks, state };
      }

      return { vw, vh, sbX, sbY, docMeasurePx: 0, docOverflow, bodyOverflow, landmarks, state };
    },
    { defs, surf: surface }
  );
}

function attachErrorCollectors(page) {
  const bag = { pageerrors: [], consoleErrors: [] };
  page.on("pageerror", (err) => {
    bag.pageerrors.push(String(err && err.message ? err.message : err));
  });
  page.on("console", (msg) => {
    if (msg.type() === "error") {
      const txt = msg.text();
      if (txt && !/favicon\.ico/i.test(txt)) bag.consoleErrors.push(txt);
    }
  });
  return bag;
}

async function bootDashboard(browser, viewport, theme, nowSec) {
  const page = await browser.newPage({
    viewport: { width: viewport.width, height: viewport.height },
    colorScheme: theme,
    reducedMotion: "reduce",
  });
  page.setDefaultTimeout(ACTION_TIMEOUT_MS);
  await page.addInitScript((mode) => {
    window.__posts = [];
    window.webkit = {
      messageHandlers: { mc: { postMessage: (m) => window.__posts.push(JSON.parse(JSON.stringify(m))) } },
    };
    document.addEventListener("DOMContentLoaded", () => {
      document.documentElement.dataset.appearance = mode;
    });
  }, theme);
  const errors = attachErrorCollectors(page);
  await page.goto("file://" + path.join(__dirname, "../app/dashboard.html"));
  await page.evaluate(
    ({ snap, mode }) => {
      document.documentElement.dataset.appearance = mode;
      window.mc.bell(2, false, []);
      window.mc.chat(false, 1);
      window.mc.update(snap);
    },
    { snap: makeDashboardSnap(nowSec), mode: theme }
  );
  await settleFrames(page);
  return { page, errors };
}

async function bootTerminal(browser, termPageUrl, viewport, theme, nowSec) {
  const page = await browser.newPage({
    viewport: { width: viewport.width, height: viewport.height },
    colorScheme: theme,
    reducedMotion: "reduce",
  });
  page.setDefaultTimeout(ACTION_TIMEOUT_MS);
  await page.addInitScript(() => {
    window.__posts = [];
    window.webkit = {
      messageHandlers: { term: { postMessage: (m) => window.__posts.push(JSON.parse(JSON.stringify(m))) } },
    };
  });
  const errors = attachErrorCollectors(page);
  await page.goto(termPageUrl);
  await page.waitForFunction(() => window.__posts.some((m) => m.cmd === "ready"), null, { timeout: 10000 });
  await page.evaluate(
    ({ trees, projects, mode }) => {
      term.slide(0);
      term.restore(null);
      term.projects(projects);
      term.workspaces(trees);
      if (document.body.classList.contains("noside")) toggleSide(true);
      term.mode(mode, mode === "dark" ? "#0d1117" : "#ffffff", mode === "dark" ? "#e6edf3" : "#1f2328");
      document.documentElement.dataset.appearance = mode;
    },
    { trees: makeTermTrees(nowSec), projects: TERM_PROJECTS, mode: theme }
  );
  await settleFrames(page);
  return { page, errors };
}

async function bootStage(browser, viewport, theme) {
  const page = await browser.newPage({
    viewport: { width: viewport.width, height: viewport.height },
    colorScheme: theme,
    reducedMotion: "reduce",
  });
  page.setDefaultTimeout(ACTION_TIMEOUT_MS);
  const errors = attachErrorCollectors(page);
  await page.goto("file://" + path.join(__dirname, "../app/stage.html"));
  await page.evaluate((mode) => {
    document.documentElement.dataset.appearance = mode;
    document.documentElement.dataset.motion = "off";
  }, theme);
  await settleFrames(page);
  return { page, errors };
}

async function dismissPalette(page) {
  for (let tries = 0; tries < 2; tries++) {
    const open = await page.evaluate(() => {
      const p = document.getElementById("pal");
      return Boolean(p && !p.hidden);
    });
    if (!open) break;
    await page.keyboard.press("Escape");
    await settleFrames(page);
  }
}

async function execDashboardAction(page, action) {
  const hasSheet = await page.$(".sheet");
  if (hasSheet && action.op !== "new_task_close" && action.op !== "escape_key") {
    await page.keyboard.press("Escape");
    await settleFrames(page);
  }
  switch (action.op) {
    case "view_list": {
      if (await page.$("#bar .back")) await page.click("#bar .back");
      const btn = await page.$("#bar .seg button:has-text('List')");
      if (btn && !(await btn.isDisabled())) await btn.click();
      break;
    }
    case "view_overview": {
      if (await page.$("#bar .back")) await page.click("#bar .back");
      const btn = await page.$("#bar .seg button:has-text('Overview')");
      if (btn && !(await btn.isDisabled())) await btn.click();
      break;
    }
    case "search_query": {
      if (await page.$("#bar .back")) await page.click("#bar .back");
      const q = await page.$("#q");
      if (q) await q.fill(action.query || "");
      break;
    }
    case "search_clear": {
      const q = await page.$("#q");
      if (q) await q.fill("");
      break;
    }
    case "hover_card": {
      if (await page.$("#bar .back")) await page.click("#bar .back");
      await page.evaluate((name) => {
        if (typeof hideCard === "function") hideCard();
        if (typeof puckOf !== "function") return;
        const p = puckOf(name);
        if (!p) return;
        const cell = document.querySelector(`#main .cell[data-name='${name}']`);
        if (cell && typeof showCard === "function") {
          showCard(cell, p);
        } else if (typeof hoverCard === "function") {
          document.body.append(hoverCard(p));
        }
      }, action.target);
      break;
    }
    case "hover_card_hide": {
      await page.evaluate(() => {
        if (typeof hideCard === "function") hideCard();
      });
      break;
    }
    case "open_page": {
      await page.evaluate((name) => {
        if (typeof hideCard === "function") hideCard();
        if (typeof openPage === "function") openPage(name);
      }, action.target);
      break;
    }
    case "close_page": {
      const back = await page.$("#bar .back");
      if (back) await back.click();
      break;
    }
    case "usage_popover": {
      const pop = await page.$("#umpop");
      if (pop) {
        await page.keyboard.press("Escape");
      } else {
        const meter = await page.$(`#foot .um[data-id='${action.provider || "claude"}']`);
        if (meter && (await meter.isVisible())) await meter.click();
      }
      break;
    }
    case "new_task_open": {
      if (await page.$("#bar .back")) await page.click("#bar .back");
      await page.evaluate((repos) => {
        if (typeof hideCard === "function") hideCard();
        window.mc.tasked({ op: "new", arg: "widgets", error: "simulated retry" });
        const reopen = document.querySelector(".toast button");
        if (reopen && /Reopen/.test(reopen.textContent || "")) reopen.click();
        window.mc.tasked(repos);
      }, DASH_REPOS);
      const taskInput = await page.$("#ps-task");
      if (taskInput && (await taskInput.isVisible())) await taskInput.fill("Fuzz check task");
      break;
    }
    case "new_task_close": {
      if (await page.$(".sheet")) await page.keyboard.press("Escape");
      const dismiss = await page.$(".toast button[aria-label='Dismiss']");
      if (dismiss && (await dismiss.isVisible())) await dismiss.click();
      break;
    }
    case "escape_key": {
      await page.keyboard.press("Escape");
      break;
    }
    default:
      break;
  }
}

async function execTerminalAction(page, action) {
  if (action.op !== "palette_search" && action.op !== "palette_close") {
    await dismissPalette(page);
  }
  const dlgOpen = await page.evaluate(() => {
    const d = document.getElementById("dlg");
    return Boolean(d && !d.hidden);
  });
  if (dlgOpen && action.op !== "dialog_close") {
    await page.keyboard.press("Escape");
    await settleFrames(page);
  }

  switch (action.op) {
    case "toggle_side": {
      await page.evaluate(() => toggleSide(true));
      break;
    }
    case "palette_open": {
      await page.keyboard.press("Meta+j");
      break;
    }
    case "palette_search": {
      const open = await page.evaluate(() => {
        const p = document.getElementById("pal");
        return Boolean(p && !p.hidden);
      });
      if (!open) await page.keyboard.press("Meta+j");
      const pq = await page.$("#pq");
      if (pq && (await pq.isVisible())) {
        await pq.fill(action.query || "");
        await page.keyboard.press("ArrowDown");
      }
      break;
    }
    case "palette_close": {
      await dismissPalette(page);
      break;
    }
    case "new_tab": {
      const count = await page.$$eval("#tabs .tab", (es) => es.length);
      if (count < 4) await page.keyboard.press("Meta+t");
      break;
    }
    case "switch_tab": {
      const count = await page.$$eval("#tabs .tab", (es) => es.length);
      if (count > 1) {
        const idx = action.step % count;
        await page.locator("#tabs .tab").nth(idx).click();
      }
      break;
    }
    case "close_tab": {
      await page.evaluate(() => {
        if (typeof tabs !== "undefined" && tabs.length > 1 && typeof closeTab === "function") {
          closeTab(cur);
        }
      });
      break;
    }
    case "picker_open": {
      const sideOpen = await page.evaluate(() => !document.body.classList.contains("noside"));
      if (!sideOpen) await page.evaluate(() => toggleSide(true));
      const ttl = await page.$("#shead .ttl");
      if (ttl && (await ttl.isVisible())) {
        await ttl.click();
        const filt = await page.$("#dlg [aria-label='Filter projects']");
        if (filt && (await filt.isVisible())) await filt.fill("plat");
      }
      break;
    }
    case "new_ws_open": {
      const sideOpen = await page.evaluate(() => !document.body.classList.contains("noside"));
      if (!sideOpen) await page.evaluate(() => toggleSide(true));
      const btn = await page.$("#shead button[aria-label='New workspace']");
      if (btn && (await btn.isVisible())) await btn.click();
      break;
    }
    case "dialog_close": {
      await page.keyboard.press("Escape");
      break;
    }
    case "toggle_section": {
      const sideOpen = await page.evaluate(() => !document.body.classList.contains("noside"));
      if (!sideOpen) await page.evaluate(() => toggleSide(true));
      const sec = await page.$(`#tree .grp.sec:has-text('${action.section || "Done"}')`);
      if (sec && (await sec.isVisible())) await sec.click();
      break;
    }
    case "usage_popover": {
      const pop = await page.$("#umpop");
      if (pop) {
        await page.keyboard.press("Escape");
      } else {
        const sideOpen = await page.evaluate(() => !document.body.classList.contains("noside"));
        if (!sideOpen) await page.evaluate(() => toggleSide(true));
        const meter = await page.$(`#bfoot .um[data-id='${action.provider || "claude"}']`);
        if (meter && (await meter.isVisible())) await meter.click();
      }
      break;
    }
    default:
      break;
  }
}

async function execStageAction(page, action) {
  switch (action.op) {
    case "wait_listening":
      await page.evaluate(() => stage.wait("Listening", "Say something."));
      break;
    case "spec_table":
      await page.evaluate(() =>
        stage.spec({
          kind: "table",
          eyebrow: "Board summary",
          title: "3 active workspaces",
          columns: ["Workspace", "MR", "CI", "Next"],
          rows: [
            ["auth-retry", "!101", "failed", "answer question"],
            ["billing-cache", "!104", "running", "wait for CI"],
            ["review-ready", "!112", "passed", "merge"],
          ],
          tones: ["bad", "now", "ok"],
        })
      );
      break;
    case "spec_lifecycle":
      await page.evaluate(() =>
        stage.spec({
          kind: "lifecycle",
          eyebrow: "auth-retry",
          title: "Verify in progress",
          at: "3.2",
          holder: "your agent",
          stages: [
            { label: "Define", state: "done" },
            { label: "Build", state: "done" },
            { label: "Verify", state: "now", detail: "Running checks" },
            { label: "Review", state: "todo" },
            { label: "Land", state: "todo" },
          ],
        })
      );
      break;
    case "spec_diff":
      await page.evaluate(() =>
        stage.spec({
          kind: "diff",
          title: "2 files changed",
          files: [
            { path: "scripts/dwim.py", add: 18, del: 4 },
            { path: "app/stage.html", add: 9, del: 2 },
          ],
          lines: [
            { t: "@", s: "@@ -10,4 +10,6 @@" },
            { t: "+", s: "const safe = true;" },
            { t: "-", s: "const safe = false;" },
          ],
        })
      );
      break;
    case "spec_timeline":
      await page.evaluate(() =>
        stage.spec({
          kind: "timeline",
          title: "Recent activity",
          items: [
            { at: "11-20 14:02", label: "Pipeline failed", detail: "lint job", tone: "bad" },
            { at: "11-20 13:55", label: "Pushed fix", detail: "2 commits" },
          ],
        })
      );
      break;
    case "spec_steps":
      await page.evaluate(() =>
        stage.spec({
          kind: "steps",
          eyebrow: "Ship checklist",
          title: "2 MRs ready",
          items: [
            { label: "Merge !112", detail: "pipeline green" },
            { label: "Answer !101", detail: "agent waiting" },
          ],
        })
      );
      break;
    case "chart_bar":
      await page.evaluate(() =>
        stage.chart({
          chart: "bar",
          stacked: true,
          title: "CI outcomes",
          sub: "Last 7 days",
          labels: ["Mon", "Tue", "Wed", "Thu"],
          series: [
            { name: "passed", values: [14, 18, 12, 20], color: "green" },
            { name: "failed", values: [2, 1, 3, 1], color: "red" },
          ],
          note: "All repos",
        })
      );
      break;
    case "chart_line":
      await page.evaluate(() =>
        stage.chart({
          chart: "line",
          title: "Turn latency",
          labels: ["10:00", "11:00", "12:00", "13:00"],
          series: [{ name: "p50", values: [120, 95, 110, 88], color: "blue" }],
        })
      );
      break;
    case "chart_pie":
      await page.evaluate(() =>
        stage.chart({
          chart: "pie",
          title: "MR states",
          labels: ["ready", "wip", "blocked"],
          series: [{ values: [5, 3, 2] }],
        })
      );
      break;
    case "text_doc":
      await page.evaluate(() =>
        stage.text({
          lead: "Two reviews need you.",
          md: "## Waiting\n- **!101** fixes `ws_state.py`\n- [!112](https://example.invalid/112) is green\n\n| MR | CI |\n|---|---|\n| !101 | failed |\n| !112 | passed |",
        })
      );
      break;
    case "status_on":
      await page.evaluate(() => stage.status("Checking CI status…"));
      break;
    case "status_off":
      await page.evaluate(() => stage.status(""));
      break;
    case "options_on":
      await page.evaluate(() => stage.options(["Merge !112", "Hold", "Show diff"]));
      break;
    case "history_back":
      await page.evaluate(() => stage.back());
      break;
    case "history_forward":
      await page.evaluate(() => stage.forward());
      break;
    case "look_cycle":
      await page.evaluate((look) => {
        if (look === "default") delete document.documentElement.dataset.look;
        else document.documentElement.dataset.look = look;
      }, action.look || "default");
      break;
    case "html_sandbox":
      await page.evaluate(() => stage.html("<article><h2>Report</h2><p>Sandboxed HTML card.</p></article>"));
      await page.waitForTimeout(80);
      break;
    default:
      break;
  }
}

async function runScenariosOnEngine(pw, engineName, scenarios, termPageUrl, nowSec) {
  const launched = await launchEngine(pw, engineName);
  if (!launched.browser) {
    return { skipped: true, reason: launched.reason, detail: launched.detail, results: null };
  }
  const browser = launched.browser;
  const results = {};
  try {
    for (const sc of scenarios) {
      let booted;
      if (sc.surface === "dashboard") {
        booted = await bootDashboard(browser, sc.viewport, sc.theme, nowSec);
      } else if (sc.surface === "terminal") {
        booted = await bootTerminal(browser, termPageUrl, sc.viewport, sc.theme, nowSec);
      } else {
        booted = await bootStage(browser, sc.viewport, sc.theme);
      }
      const { page, errors } = booted;
      const stepsTrace = [];
      try {
        stepsTrace.push({ step: 0, op: "boot", probe: await captureProbe(page, sc.surface) });
        for (const action of sc.actions) {
          try {
            if (sc.surface === "dashboard") await execDashboardAction(page, action);
            else if (sc.surface === "terminal") await execTerminalAction(page, action);
            else await execStageAction(page, action);
          } catch (actErr) {
            // Keep real pageerrors separate from driver timeouts; record step action error as state divergence.
            stepsTrace.push({
              step: action.step,
              op: action.op,
              actionError: normalizeErr(actErr && actErr.message ? actErr.message.split("\n")[0] : String(actErr)),
              probe: await captureProbe(page, sc.surface),
            });
            continue;
          }
          stepsTrace.push({
            step: action.step,
            op: action.op,
            probe: await captureProbe(page, sc.surface),
          });
        }
      } finally {
        await page.close().catch(() => {});
      }
      results[sc.id] = {
        scenario: sc,
        pageerrors: [...errors.pageerrors],
        consoleErrors: [...errors.consoleErrors],
        steps: stepsTrace,
      };
    }
  } finally {
    await browser.close().catch(() => {});
  }
  return { skipped: false, reason: null, detail: null, results };
}

function normalizeErr(msg) {
  return String(msg || "")
    .replace(/file:\/\/\/[^\s)'"]+/g, "file://<path>")
    .replace(/\/tmp\/[^\s)'"]+/g, "<tmp>")
    .replace(/\/var\/folders\/[^\s)'"]+/g, "<tmp>")
    .replace(/\s+/g, " ")
    .trim()
    .slice(0, 200);
}

function formatReproCmd(opts) {
  let cmd = `node tests/diff_fuzz.cjs --seed ${opts.seed}`;
  if (opts.steps !== DEFAULT_STEPS) cmd += ` --steps ${opts.steps}`;
  if (opts.browsers.join(",") !== DEFAULT_BROWSERS.join(",")) {
    cmd += ` --browsers ${opts.browsers.join(",")}`;
  }
  if (opts.pages.join(",") !== DEFAULT_PAGES.join(",")) {
    cmd += ` --pages ${opts.pages.join(",")}`;
  }
  return `${cmd} --json`;
}

function compareRuns(baseResults, targetResults, opts) {
  const divergences = [];
  const seenKeys = new Set();
  const reproCmd = formatReproCmd(opts);

  for (const scId of Object.keys(baseResults)) {
    const ch = baseResults[scId];
    const wk = targetResults[scId];
    if (!ch || !wk) continue;
    const sc = ch.scenario;
    const where = PAGE_FILE[sc.surface] || `app/${sc.surface}.html`;

    const addDiv = (key, finding) => {
      if (seenKeys.has(key)) return;
      seenKeys.add(key);
      divergences.push({ key, scenarioId: scId, finding });
    };

    // 1. WebKit-only pageerrors and console errors
    const chPageNorms = new Set(ch.pageerrors.map(normalizeErr));
    for (const rawErr of wk.pageerrors) {
      const norm = normalizeErr(rawErr);
      if (chPageNorms.has(norm)) continue;
      addDiv(`${scId}|js_error|pageerror|${norm}`, {
        oracle: "js_error",
        track: "diff_fuzz",
        fixture: sc.surface,
        title: `WebKit-only pageerror on ${sc.surface} (${sc.viewport.name}/${sc.theme}): ${norm.slice(0, 72)}`,
        summary: `WebKit threw uncaught pageerror not seen in Chromium: ${norm}`,
        details: `Scenario: ${scId} (${sc.viewport.width}x${sc.viewport.height}, theme=${sc.theme})\nWebKit error: ${rawErr}\nChromium errors: ${ch.pageerrors.length}`,
        where,
        reproducible: true,
        repro_cmd: reproCmd,
      });
    }

    const chConsoleNorms = new Set(ch.consoleErrors.map(normalizeErr));
    for (const rawErr of wk.consoleErrors) {
      const norm = normalizeErr(rawErr);
      if (chConsoleNorms.has(norm)) continue;
      addDiv(`${scId}|js_error|console|${norm}`, {
        oracle: "js_error",
        track: "diff_fuzz",
        fixture: sc.surface,
        title: `WebKit-only console error on ${sc.surface} (${sc.viewport.name}/${sc.theme}): ${norm.slice(0, 72)}`,
        summary: `WebKit logged fatal console error not seen in Chromium: ${norm}`,
        details: `Scenario: ${scId} (${sc.viewport.width}x${sc.viewport.height}, theme=${sc.theme})\nWebKit console.error: ${rawErr}\nChromium console.errors: ${ch.consoleErrors.length}`,
        where,
        reproducible: true,
        repro_cmd: reproCmd,
      });
    }

    // 2. Step-by-step layout & DOM state parity
    const nSteps = Math.min(ch.steps.length, wk.steps.length);
    for (let i = 0; i < nSteps; i++) {
      const chStep = ch.steps[i];
      const wkStep = wk.steps[i];
      const cp = chStep.probe;
      const wp = wkStep.probe;
      const sbDeltaX = Math.abs((wp.sbX || 0) - (cp.sbX || 0));
      const sbDeltaY = Math.abs((wp.sbY || 0) - (cp.sbY || 0));
      const tolX = LAYOUT_DELTA_PX + sbDeltaX;
      const tolY = LAYOUT_DELTA_PX + sbDeltaY;

      // 2a. WebKit-only unactionable UI / interaction failure
      if (wkStep.actionError && !chStep.actionError) {
        addDiv(`${scId}|layout_issue|action|${chStep.op}`, {
          oracle: "layout_issue",
          track: "diff_fuzz",
          fixture: sc.surface,
          title: `WebKit-only interaction failure on ${sc.surface}: ${chStep.op} (${sc.viewport.name}/${sc.theme})`,
          summary: `Action '${chStep.op}' failed only in WebKit at step ${chStep.step}: ${wkStep.actionError}`,
          details: `Scenario: ${scId} (${sc.viewport.width}x${sc.viewport.height}, theme=${sc.theme})\nStep ${chStep.step}: ${chStep.op}\nWebKit failure: ${wkStep.actionError}`,
          where,
          reproducible: true,
          repro_cmd: reproCmd,
        });
      }

      // 2b. WebKit-only horizontal overflow
      if (wp.docOverflow > 4 + sbDeltaX && cp.docOverflow <= 2) {
        addDiv(`${scId}|layout_issue|overflow|doc`, {
          oracle: "layout_issue",
          track: "diff_fuzz",
          fixture: sc.surface,
          title: `WebKit-only horizontal overflow on ${sc.surface} (${sc.viewport.name}/${sc.theme}) after ${chStep.op}`,
          summary: `WebKit document overflows horizontally by ${wp.docOverflow}px (Chromium: ${cp.docOverflow}px) at step ${chStep.step} (${chStep.op})`,
          details: `Scenario: ${scId} (${sc.viewport.width}x${sc.viewport.height}, theme=${sc.theme})\nStep ${chStep.step}: ${chStep.op}\nWebKit docOverflow=${wp.docOverflow}px (sbX=${wp.sbX}px), Chromium docOverflow=${cp.docOverflow}px (sbX=${cp.sbX}px)`,
          where,
          reproducible: true,
          repro_cmd: reproCmd,
        });
      }

      // 2c. Landmark visibility, occlusion/off-viewport, and bounding-box deltas > 12px
      const sels = new Set([...Object.keys(cp.landmarks || {}), ...Object.keys(wp.landmarks || {})]);
      for (const sel of sels) {
        const cl = cp.landmarks[sel];
        const wl = wp.landmarks[sel];
        if (!cl || !wl) continue;

        if (cl.visible !== wl.visible) {
          addDiv(`${scId}|layout_issue|vis|${sel}`, {
            oracle: "layout_issue",
            track: "diff_fuzz",
            fixture: sc.surface,
            title: `Landmark visibility mismatch on ${sc.surface}: ${sel} (${sc.viewport.name}/${sc.theme})`,
            summary: `${sel} visible=${wl.visible} in WebKit vs visible=${cl.visible} in Chromium at step ${chStep.step} (${chStep.op})`,
            details: `Scenario: ${scId} (${sc.viewport.width}x${sc.viewport.height}, theme=${sc.theme})\nStep ${chStep.step}: ${chStep.op}\nChromium: ${JSON.stringify(cl)}\nWebKit: ${JSON.stringify(wl)}`,
            where,
            reproducible: true,
            repro_cmd: reproCmd,
          });
          continue;
        }
        if (!cl.visible || !wl.visible) continue;

        if (!cl.offViewport && wl.offViewport) {
          addDiv(`${scId}|layout_issue|offvp|${sel}`, {
            oracle: "layout_issue",
            track: "diff_fuzz",
            fixture: sc.surface,
            title: `WebKit-only off-viewport landmark on ${sc.surface}: ${sel} (${sc.viewport.name}/${sc.theme})`,
            summary: `${sel} clipped/off-viewport only in WebKit at step ${chStep.step} (${chStep.op})`,
            details: `Scenario: ${scId} (${sc.viewport.width}x${sc.viewport.height}, theme=${sc.theme})\nStep ${chStep.step}: ${chStep.op}\nChromium box: ${JSON.stringify(cl)}\nWebKit box: ${JSON.stringify(wl)}`,
            where,
            reproducible: true,
            repro_cmd: reproCmd,
          });
          continue;
        }

        const measureDeltaX =
          !cl.chrome && cp.docMeasurePx > 0 && wp.docMeasurePx > 0
            ? Math.min(24, Math.abs(wp.docMeasurePx - cp.docMeasurePx))
            : 0;
        const dLeft = Math.abs(wl.left - cl.left);
        const dTop = Math.abs(wl.top - cl.top);
        const dWidth = Math.abs(wl.width - cl.width);
        const dHeight = cl.chrome ? Math.abs(wl.height - cl.height) : 0;
        const deltas = [];
        if (dLeft > tolX) deltas.push(`left Δ=${dLeft.toFixed(1)}px`);
        if (dTop > tolY) deltas.push(`top Δ=${dTop.toFixed(1)}px`);
        if (dWidth > tolX + measureDeltaX) deltas.push(`width Δ=${dWidth.toFixed(1)}px`);
        if (dHeight > tolY) deltas.push(`height Δ=${dHeight.toFixed(1)}px`);

        if (deltas.length) {
          addDiv(`${scId}|layout_issue|bbox|${sel}`, {
            oracle: "layout_issue",
            track: "diff_fuzz",
            fixture: sc.surface,
            title: `Layout divergence (>12px) on ${sc.surface}: ${sel} (${sc.viewport.name}/${sc.theme})`,
            summary: `${sel} diverged between WebKit and Chromium (${deltas.join(", ")}) at step ${chStep.step} (${chStep.op})`,
            details: `Scenario: ${scId} (${sc.viewport.width}x${sc.viewport.height}, theme=${sc.theme})\nStep ${chStep.step}: ${chStep.op}\nTolerance: X=${tolX}px, Y=${tolY}px (sbDeltaX=${sbDeltaX}px, sbDeltaY=${sbDeltaY}px)\nChromium: left=${cl.left}, top=${cl.top}, w=${cl.width}, h=${cl.height}\nWebKit: left=${wl.left}, top=${wl.top}, w=${wl.width}, h=${wl.height}`,
            where,
            reproducible: true,
            repro_cmd: reproCmd,
          });
        }
      }

      // 2d. DOM state / active-state parity
      const stateKeys = new Set([...Object.keys(cp.state || {}), ...Object.keys(wp.state || {})]);
      for (const sk of stateKeys) {
        const cv = JSON.stringify(cp.state[sk]);
        const wv = JSON.stringify(wp.state[sk]);
        if (cv !== wv) {
          addDiv(`${scId}|layout_issue|state|${sk}`, {
            oracle: "layout_issue",
            track: "diff_fuzz",
            fixture: sc.surface,
            title: `DOM state mismatch on ${sc.surface}: ${sk} (${sc.viewport.name}/${sc.theme})`,
            summary: `State '${sk}' diverged after step ${chStep.step} (${chStep.op}): WebKit=${wv} vs Chromium=${cv}`,
            details: `Scenario: ${scId} (${sc.viewport.width}x${sc.viewport.height}, theme=${sc.theme})\nStep ${chStep.step}: ${chStep.op}\nChromium state: ${JSON.stringify(cp.state)}\nWebKit state: ${JSON.stringify(wp.state)}`,
            where,
            reproducible: true,
            repro_cmd: reproCmd,
          });
        }
      }
    }
  }
  return divergences;
}

function collectSingleEngineErrors(engineName, engineResults, opts) {
  const divergences = [];
  const seenKeys = new Set();
  const reproCmd = formatReproCmd(opts);
  for (const scId of Object.keys(engineResults)) {
    const res = engineResults[scId];
    const sc = res.scenario;
    const where = PAGE_FILE[sc.surface] || `app/${sc.surface}.html`;
    for (const rawErr of res.pageerrors) {
      const norm = normalizeErr(rawErr);
      const key = `${scId}|js_error|pageerror|${norm}`;
      if (seenKeys.has(key)) continue;
      seenKeys.add(key);
      divergences.push({
        key,
        scenarioId: scId,
        finding: {
          oracle: "js_error",
          track: "diff_fuzz",
          fixture: sc.surface,
          title: `Uncaught pageerror in ${engineName} on ${sc.surface} (${sc.viewport.name}/${sc.theme}): ${norm.slice(0, 72)}`,
          summary: `${engineName} threw uncaught pageerror: ${norm}`,
          details: `Scenario: ${scId}\nError: ${rawErr}`,
          where,
          reproducible: true,
          repro_cmd: reproCmd,
        },
      });
    }
  }
  return divergences;
}

function intersectPassFindings(pass1, pass2) {
  const pass2Keys = new Set(pass2.map((d) => d.key));
  const confirmed = [];
  const dedup = new Set();
  for (const d of pass1) {
    if (!pass2Keys.has(d.key)) continue;
    const f = d.finding;
    const fp = `${f.oracle}|${f.fixture}|${f.title}`;
    if (dedup.has(fp)) continue;
    dedup.add(fp);
    confirmed.push({ ...f, reproducible: true });
  }
  return confirmed;
}

async function runDiffFuzz(opts) {
  const pw = loadPlaywright();
  if (!pw) {
    return {
      seed: opts.seed,
      browsers: opts.browsers,
      skipped: true,
      reason: "playwright_missing",
      findings: [],
    };
  }

  const pre = await preflightBrowsers(pw, opts.browsers);
  if (!pre.ok) {
    return {
      seed: opts.seed,
      browsers: opts.browsers,
      skipped: true,
      reason: pre.reason,
      findings: [],
    };
  }

  const plan = generatePlan(opts.seed, opts.steps, opts.pages);
  const nowSec = Math.floor(Date.now() / 1000);
  const termDir = makeTermStageDir();
  const termPageUrl = "file://" + path.join(termDir, "terminal.html");

  try {
    // Run Pass 1 strictly sequentially across requested browsers (close browser before launching next).
    const pass1ByEngine = {};
    for (const engineName of opts.browsers) {
      const run = await runScenariosOnEngine(pw, engineName, plan, termPageUrl, nowSec);
      if (run.skipped) {
        return {
          seed: opts.seed,
          browsers: opts.browsers,
          skipped: true,
          reason: run.reason,
          findings: [],
        };
      }
      pass1ByEngine[engineName] = run.results;
    }

    const candidates =
      opts.browsers.length >= 2
        ? compareRuns(pass1ByEngine[opts.browsers[0]], pass1ByEngine[opts.browsers[1]], opts)
        : collectSingleEngineErrors(opts.browsers[0], pass1ByEngine[opts.browsers[0]], opts);

    if (!candidates.length) {
      return {
        seed: opts.seed,
        browsers: opts.browsers,
        skipped: false,
        findings: [],
      };
    }

    // False-positive guardrail: re-run ONLY scenarios that diverged a 2nd time on the same seed.
    const suspectIds = new Set(candidates.map((c) => c.scenarioId));
    const recheckPlan = plan.filter((sc) => suspectIds.has(sc.id));
    const pass2ByEngine = {};
    for (const engineName of opts.browsers) {
      const run = await runScenariosOnEngine(pw, engineName, recheckPlan, termPageUrl, nowSec);
      if (run.skipped) {
        return {
          seed: opts.seed,
          browsers: opts.browsers,
          skipped: true,
          reason: run.reason,
          findings: [],
        };
      }
      pass2ByEngine[engineName] = run.results;
    }

    const pass2Candidates =
      opts.browsers.length >= 2
        ? compareRuns(pass2ByEngine[opts.browsers[0]], pass2ByEngine[opts.browsers[1]], opts)
        : collectSingleEngineErrors(opts.browsers[0], pass2ByEngine[opts.browsers[0]], opts);

    const confirmed = intersectPassFindings(candidates, pass2Candidates);
    return {
      seed: opts.seed,
      browsers: opts.browsers,
      skipped: false,
      findings: confirmed,
    };
  } finally {
    fs.rmSync(termDir, { recursive: true, force: true });
  }
}

async function main(argv = process.argv.slice(2)) {
  const opts = parseArgs(argv);
  if (opts.help) {
    console.log(
      "Usage: node tests/diff_fuzz.cjs [--seed N] [--steps 12] [--json] [--browsers chromium,webkit] [--pages dashboard,terminal,stage]"
    );
    return 0;
  }
  const report = await runDiffFuzz(opts);
  if (opts.json) {
    process.stdout.write(JSON.stringify(report, null, 2) + "\n");
  } else if (report.skipped) {
    console.log(`diff_fuzz: skipped (${report.reason}) seed=${report.seed} browsers=${report.browsers.join(",")}`);
  } else {
    console.log(
      `diff_fuzz: seed=${report.seed} browsers=${report.browsers.join(",")} findings=${report.findings.length}`
    );
    for (const f of report.findings) {
      console.log(`  [${f.oracle}] (${f.fixture}) ${f.title} @ ${f.where}`);
    }
  }
  return report.skipped ? 0 : report.findings.length > 0 ? 1 : 0;
}

if (require.main === module) {
  main().then(
    (code) => process.exit(code),
    (err) => {
      console.error(err);
      process.exit(1);
    }
  );
}

module.exports = {
  DEFAULT_SEED,
  DEFAULT_STEPS,
  DEFAULT_BROWSERS,
  DEFAULT_PAGES,
  LAYOUT_DELTA_PX,
  VIEWPORTS,
  THEMES,
  parseArgs,
  createRng,
  generatePlan,
  compareRuns,
  intersectPassFindings,
  formatReproCmd,
  normalizeErr,
  runDiffFuzz,
  main,
};
