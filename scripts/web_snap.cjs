#!/usr/bin/env node
// Greenlight web evidence driver (spawned by scripts/web_env.py snap): screenshots + console/page/network errors.
// Usage: node web_snap.cjs <plan.json>   → one JSON object on stdout.
// plan: {base_url, routes[], schemes[], viewports{name:{width,height,mobile}}, out_dir, settle_ms, timeout_ms, executable?}
"use strict";
const fs = require("fs"), path = require("path"), os = require("os");

function loadPlaywright() {
  for (const name of ["playwright-core", "playwright"]) {
    try { return require(name); } catch {}
  }
  for (const c of [path.join(os.homedir(), ".cache/ms-playwright/node_modules/playwright-core")]) {
    if (fs.existsSync(c)) return require(c);
  }
  return null;
}

function safeName(s) {
  return String(s).replace(/[^A-Za-z0-9._-]+/g, "-").replace(/^[.-]+|[.-]+$/g, "") || "root";
}

function uniqueFile(outDir, base, used) {
  let name = `${base}.png`;
  for (let n = 2; used.has(name); n++) name = `${base}-${n}.png`;
  used.add(name);
  return path.join(outDir, name);
}

async function snapOne(browser, plan, baseOrigin, route, scheme, vpName, vp, usedFiles, out) {
  const where = { route, scheme, viewport: vpName };
  let resolved;
  try {
    resolved = new URL(route, plan.base_url);
  } catch (e) {
    out.shots.push({ ...where, url: String(route), status: 0, path: "", error: `invalid route: ${e.message}` });
    return;
  }
  if (resolved.origin !== baseOrigin) {
    out.shots.push({ ...where, url: resolved.toString(), status: 0, path: "", error: "route must stay on base_url origin" });
    return;
  }
  let url = resolved.toString();
  const ctx = await browser.newContext({
    viewport: { width: vp.width, height: vp.height }, colorScheme: scheme,
    isMobile: !!vp.mobile, hasTouch: !!vp.mobile, deviceScaleFactor: 1,
  });
  const page = await ctx.newPage();
  page.on("console", m => { if (m.type() === "error") out.console_errors.push({ ...where, text: m.text().slice(0, 500) }); });
  page.on("pageerror", e => out.page_errors.push({ ...where, text: String(e && e.message || e).slice(0, 500) }));
  let pendingResponse = null, status = 0, error = "";
  page.on("request", r => {
    // A redirect cannot commit, even if its destination is slow or fails.
    if (pendingResponse && r.redirectedFrom() === pendingResponse.request()) pendingResponse = null;
  });
  page.on("response", r => {
    // A client-side navigation during settling can replace the document returned by goto.
    if (r.request().isNavigationRequest() && r.frame() === page.mainFrame()) {
      pendingResponse = [204, 205].includes(r.status()) ? null : r;
    }
    if (r.status() >= 400) out.failed_requests.push({ ...where, url: r.url().slice(0, 300), status: r.status(), method: r.request().method() });
  });
  page.on("requestfailed", r => {
    // An aborted navigation must not supply a later history update's status.
    if (pendingResponse?.request() === r) pendingResponse = null;
    out.failed_requests.push({
      ...where, url: r.url().slice(0, 300), status: 0, method: r.method(), error: String((r.failure() || {}).errorText || "failed").slice(0, 120),
    });
  });
  let leftOrigin = false, navigation = 0, committedURL = "";
  page.on("framenavigated", frame => {
    if (frame !== page.mainFrame()) return;
    // History updates can leave both the document and URL unchanged.
    if (pendingResponse || frame.url() !== committedURL) navigation++;
    committedURL = frame.url();
    if (new URL(committedURL).origin !== baseOrigin) leftOrigin = true;
    if (pendingResponse) status = pendingResponse.status();
    pendingResponse = null;
  });
  const file = uniqueFile(plan.out_dir, `${safeName(route)}-${scheme}-${vpName}`, usedFiles);
  try {
    await page.goto(url, { waitUntil: "load", timeout: plan.timeout_ms || 30000 });
    const settle = Number.isFinite(plan.settle_ms) ? Math.max(0, plan.settle_ms) : 500;
    if (settle > 0) await page.waitForTimeout(settle);
    if (leftOrigin) throw new Error("navigation left base_url origin");
    const before = navigation;
    url = page.url();
    const png = await page.screenshot({ fullPage: true });
    if (navigation !== before) throw new Error("navigation during screenshot");
    fs.writeFileSync(file, png);
  } catch (e) {
    error = String(e && e.message || e).split("\n")[0].slice(0, 300);
  }
  await ctx.close();
  out.shots.push({ ...where, url, status, path: error ? "" : file, ...(error ? { error } : {}) });
}

async function main() {
  const plan = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
  const baseOrigin = new URL(plan.base_url).origin;
  const pw = loadPlaywright();
  if (!pw) { process.stdout.write(JSON.stringify({ ok: false, missing: "playwright" })); return; }
  let browser;
  try {
    browser = await pw.chromium.launch(plan.executable ? { executablePath: plan.executable } : {});
  } catch (e) {
    process.stdout.write(JSON.stringify({ ok: false, missing: "browser", error: String(e && e.message || e).split("\n")[0].slice(0, 300) }));
    return;
  }
  fs.mkdirSync(plan.out_dir, { recursive: true });
  const out = { ok: true, shots: [], console_errors: [], page_errors: [], failed_requests: [] };
  const usedFiles = new Set();
  const cancel = plan.cancel_file && setInterval(() => {
    if (fs.existsSync(plan.cancel_file)) {
      out.canceled = true;
      clearInterval(cancel);
      browser.close().catch(() => {});
    }
  }, 200);
  try {
    for (const [vpName, vp] of Object.entries(plan.viewports)) {
      for (const scheme of plan.schemes) {
        for (const route of plan.routes) await snapOne(browser, plan, baseOrigin, route, scheme, vpName, vp, usedFiles, out);
      }
    }
  } catch (e) {
    if (!out.canceled) throw e;
  } finally {
    if (cancel) clearInterval(cancel);
    await browser.close();
  }
  process.stdout.write(JSON.stringify(out));
}

main().catch(e => { process.stdout.write(JSON.stringify({ ok: false, error: String(e && e.message || e).slice(0, 300) })); });
