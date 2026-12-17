// End-to-end browser & phone-viewport tests for Greenlight's read-only web terminal (issue 123).
// Drives the real Python server (scripts/web_terminal.py) + real isolated tmux sessions over HTTP/SSE.
// Runs on Chromium (default) or WebKit (BROWSER=webkit).
const fs = require("fs");
const os = require("os");
const path = require("path");
const assert = require("assert");
const { execFileSync, spawn } = require("child_process");
const { launchBrowser, ENGINE } = require("./js_harness.cjs");

const ROOT = path.join(__dirname, "..");
const TOKEN = "test-web-terminal-token-0123456789abcdef";

function hasTmux() {
  try {
    execFileSync("tmux", ["-V"], { stdio: "ignore" });
    return true;
  } catch {
    return false;
  }
}

function startServer({ home, sock, port = 0 }) {
  return new Promise((resolve, reject) => {
    const env = {
      ...process.env,
      GREENLIGHT_HOME: home,
      GREENLIGHT_TMUX_SOCKET: sock,
      GREENLIGHT_WEB_TERMINAL_TOKEN: TOKEN,
      GREENLIGHT_USAGE: "off",
      GREENLIGHT_ADE: "native",
    };
    const proc = spawn(
      "python3",
      [
        path.join(ROOT, "scripts/web_terminal.py"),
        "serve",
        "--bind",
        "127.0.0.1",
        "--port",
        String(port),
        "--socket",
        sock,
        "--poll-ms",
        "150",
      ],
      { env, stdio: ["ignore", "pipe", "pipe"] }
    );
    let out = "";
    let err = "";
    const timer = setTimeout(() => {
      proc.kill("SIGKILL");
      reject(new Error(`web_terminal.py did not listen in time.\nstdout: ${out}\nstderr: ${err}`));
    }, 10000);
    proc.stdout.on("data", (chunk) => {
      out += chunk.toString("utf8");
      const m = out.match(/listening on (http:\/\/127\.0\.0\.1:(\d+))/);
      if (m) {
        clearTimeout(timer);
        resolve({ proc, url: m[1], port: Number(m[2]) });
      }
    });
    proc.stderr.on("data", (chunk) => {
      err += chunk.toString("utf8");
    });
    proc.on("exit", (code) => {
      clearTimeout(timer);
      reject(new Error(`web_terminal.py exited early (${code}).\nstdout: ${out}\nstderr: ${err}`));
    });
  });
}

async function readTermBuffer(page) {
  return page.evaluate(() => {
    if (!cur?.focus?.t?.buffer?.active) return "";
    const b = cur.focus.t.buffer.active;
    const lines = [];
    for (let i = 0; i < b.length; i++) {
      const l = b.getLine(i);
      if (l) lines.push(l.translateToString(true));
    }
    return lines.join("\n");
  });
}

(async () => {
  if (!hasTmux()) {
    console.log("skip test_web_terminal.cjs (tmux unavailable)");
    return;
  }

  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "gl-wt-e2e-")));
  const home = path.join(tmp, "home");
  const repo = path.join(tmp, "demo-repo");
  const idleRepo = path.join(tmp, "idle-repo");
  fs.mkdirSync(home, { recursive: true });
  fs.mkdirSync(repo, { recursive: true });
  fs.mkdirSync(idleRepo, { recursive: true });

  // Initialize two tiny git repos so dash.trees_payload() lists both workspaces
  for (const r of [repo, idleRepo]) {
    execFileSync("git", ["init", "-q", "-b", "main", r]);
    execFileSync("git", ["-C", r, "-c", "user.name=test", "-c", "user.email=test@localhost", "commit", "-q", "--allow-empty", "-m", "init"]);
  }
  fs.writeFileSync(path.join(home, "repos.json"), JSON.stringify([repo, idleRepo]));
  fs.writeFileSync(path.join(home, "imported.json"), "{}");
  fs.writeFileSync(
    path.join(home, "config.json"),
    JSON.stringify({ web_terminal: { enabled: true, bind: "127.0.0.1", port: 0, require_auth: true } })
  );

  const sock = `gl-wt-e2e-${process.pid}-${Date.now() % 100000}`;
  let srv = null;
  let browser = null;

  try {
    // Launch two live tmux sessions: one interactive `cat` in demo-repo (so any stray keystroke would echo), one in tmp
    execFileSync("tmux", [
      "-L", sock, "new-session", "-d", "-s", "mc-work1", "-c", repo, "-x", "120", "-y", "32",
      "seq -f 'scroll-line-%02g' 1 90; printf '\\033[32mWORK_SESSION_ALPHA\\033[0m\\n'; cat",
    ]);
    execFileSync("tmux", [
      "-L", sock, "new-session", "-d", "-s", "mc-shell2", "-c", tmp, "-x", "120", "-y", "32",
      "sh -c \"printf '\\033[36mHOST_SHELL_BETA\\033[0m\\nsecond session ready\\n'; cat\"",
    ]);
    await new Promise((r) => setTimeout(r, 350));

    srv = await startServer({ home, sock, port: 0 });
    browser = await launchBrowser();

    // 1. Desktop viewport: auth flow, live SSE render, read-only guards, session switching, Find + History
    for (const scheme of ["dark", "light"]) {
      const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, colorScheme: scheme });
      const page = await context.newPage();
      const errs = [];
      page.on("pageerror", (e) => errs.push(e.message));

      // Unauthenticated -> redirects to /login
      await page.goto(srv.url + "/");
      assert.ok(page.url().endsWith("/login"), `expected /login redirect, got ${page.url()}`);

      // Wrong token -> error banner
      await page.fill("#token", "wrong-token-attempt");
      await page.click("button[type=submit]");
      await page.waitForSelector(".err");

      // Valid token -> redirects to / and loads terminal.html in read-only mode
      await page.fill("#token", TOKEN);
      await page.click("button[type=submit]");
      await page.waitForSelector("body.web-ro");
      await page.waitForFunction(() => document.querySelector("#ro-pill")?.dataset?.state === "live", null, { timeout: 8000 });

      // Read-only badge & hidden mutation buttons
      const pillText = await page.textContent("#ro-pill");
      assert.ok(pillText.includes("Read-only") && pillText.includes("Live"), `unexpected pill: ${pillText}`);
      const hiddenMutators = await page.evaluate(() => {
        const sels = ["#newtab", ".tab .x", ".tm .ib", ".ws .ib", "#pvbtn", ".ro-hide", "#jump"];
        return sels.every((s) => [...document.querySelectorAll(s)].every((el) => getComputedStyle(el).display === "none"));
      });
      assert.equal(hiddenMutators, true, "mutation controls must be hidden in read-only web mode");

      // Zero horizontal overflow
      const overflow = await page.evaluate(() => document.body.scrollWidth - document.body.clientWidth);
      assert.ok(overflow <= 2, `desktop ${scheme} horizontal overflow: ${overflow}px`);

      // Live terminal content rendered
      await page.waitForFunction(
        () => {
          const b = cur?.focus?.t?.buffer?.active;
          if (!b) return false;
          let txt = "";
          for (let i = 0; i < b.length; i++) txt += b.getLine(i)?.translateToString(true) || "";
          return txt.includes("WORK_SESSION_ALPHA") || txt.includes("HOST_SHELL_BETA");
        },
        null,
        { timeout: 8000 }
      );

      // Typing keys in terminal must never mutate the interactive tmux pane; host must not invite soft keyboard
      const hostAttrs = await page.evaluate(() => {
        const h = document.querySelector("#stage .root:not([hidden]) .t");
        return { ce: h?.getAttribute("contenteditable"), im: h?.getAttribute("inputmode") };
      });
      assert.equal(hostAttrs.ce, null, "terminal host must not have contenteditable in read-only mode");
      assert.equal(hostAttrs.im, "none", "terminal host must have inputmode=none in read-only mode");
      await page.click("#stage");
      await page.keyboard.type("SHOULD_NOT_SEND\n");
      await page.waitForTimeout(150);
      const captured = execFileSync("tmux", ["-L", sock, "capture-pane", "-p", "-t", "=mc-work1:"], { encoding: "utf8" });
      assert.ok(!captured.includes("SHOULD_NOT_SEND"), "read-only terminal leaked keystrokes into tmux!");

      // Read-only tab context menu omits mutating actions (Close/Rename/Split)
      await page.locator("#tabs .tab.on").click({ button: "right" });
      await page.waitForSelector("#menu:not([hidden])");
      const menuText = await page.textContent("#menu");
      assert.ok(menuText.includes("Copy session name") && !menuText.includes("Close tab") && !menuText.includes("Rename"), `unexpected ro tab menu: ${menuText}`);
      await page.keyboard.press("Escape");

      // Switch between both live sessions via sidebar
      const rows = page.locator("#tree .tm");
      assert.equal(await rows.count(), 2, "expected 2 live session rows in sidebar");
      const firstSess = await page.evaluate(() => cur?.focus?.session);
      const otherIdx = (await rows.nth(0).evaluate((el) => el.classList.contains("on"))) ? 1 : 0;
      await rows.nth(otherIdx).click();
      await page.waitForFunction((prev) => cur?.focus?.session && cur.focus.session !== prev, firstSess, { timeout: 5000 });
      await page.waitForFunction(() => document.querySelector("#ro-pill")?.dataset?.state === "live", null, { timeout: 5000 });

      const activeBuf = await readTermBuffer(page);
      assert.ok(
        activeBuf.includes("WORK_SESSION_ALPHA") || activeBuf.includes("HOST_SHELL_BETA"),
        `switched session missing expected output: ${activeBuf.slice(0, 200)}`
      );

      // Find + tmux History search works in read-only mode
      await page.click('button[aria-label="Find in terminal"]');
      await page.waitForSelector("#find:not([hidden])");
      const needle = activeBuf.includes("WORK_SESSION_ALPHA") ? "WORK_SESSION_ALPHA" : "HOST_SHELL_BETA";
      await page.fill("#fq", needle);
      await page.click("#fhist");
      await page.waitForFunction((n) => !document.querySelector("#fres").hidden && document.querySelector("#fres").textContent.includes(n), needle, { timeout: 5000 });
      await page.click("#fx");

      // Clicking an idle workspace with no active session shows calm empty state (never creates a tmux session)
      await page.locator("#tree .ws", { hasText: "idle-repo" }).click();
      await page.waitForSelector("#ro-empty:not([hidden])");
      const emptyTxt = await page.textContent("#ro-empty");
      assert.ok(emptyTxt.includes("No active terminal"), `unexpected empty state: ${emptyTxt}`);

      // Re-selecting the already-active session hides #ro-empty and returns cleanly to the terminal
      await page.locator("#tree .tm.on").click();
      await page.waitForSelector("#ro-empty", { state: "hidden" });

      // Verify tmux pane count is still strictly 2 (no session created!)
      const livePanes = execFileSync("tmux", ["-L", sock, "list-sessions", "-F", "#{session_name}"], { encoding: "utf8" }).trim().split("\n");
      assert.deepEqual(livePanes.sort(), ["mc-shell2", "mc-work1"], "read-only view must never create or kill tmux sessions");

      assert.deepEqual(errs, [], `desktop ${scheme} pageerrors: ${errs.join("; ")}`);
      await context.close();
      console.log(`ok  web terminal desktop (${scheme}, ${ENGINE})`);
    }

    // 2. Phone viewports (iPhone 15 390x844 & iPhone SE 375x667, dark & light)
    for (const [name, width, height, scheme] of [
      ["iphone15-dark", 390, 844, "dark"],
      ["iphone15-light", 390, 844, "light"],
      ["iphonese-dark", 375, 667, "dark"],
    ]) {
      const context = await browser.newContext({
        viewport: { width, height },
        colorScheme: scheme,
        hasTouch: true,
        isMobile: true,
      });
      const page = await context.newPage();
      const errs = [];
      page.on("pageerror", (e) => errs.push(e.message));

      // Sign in
      await page.goto(srv.url + "/login");
      await page.fill("#token", TOKEN);
      await page.click("button[type=submit]");
      await page.waitForSelector("body.web-ro");
      await page.waitForFunction(() => document.querySelector("#ro-pill")?.dataset?.state === "live", null, { timeout: 8000 });

      // On phone, sidebar starts closed so terminal gets full viewport
      assert.equal(await page.evaluate(() => document.body.classList.contains("noside")), true, `${name}: sidebar should start closed on phone`);
      const overflowClosed = await page.evaluate(() => document.body.scrollWidth - document.body.clientWidth);
      assert.ok(overflowClosed <= 2, `${name} overflow (closed): ${overflowClosed}px`);

      // Open drawer via #ro-drawer button -> fixed overlay + scrim visible
      await page.click("#ro-drawer");
      assert.equal(await page.evaluate(() => document.body.classList.contains("noside")), false, `${name}: drawer should open`);
      const scrimVisible = await page.evaluate(() => getComputedStyle(document.querySelector("#side-scrim")).display !== "none");
      assert.equal(scrimVisible, true, `${name}: scrim should be visible when drawer open`);
      const sidePos = await page.evaluate(() => getComputedStyle(document.querySelector("#side")).position);
      assert.equal(sidePos, "fixed", `${name}: sidebar should be fixed overlay on phone`);

      // Pick another session from drawer -> switches session AND auto-closes drawer
      const rows = page.locator("#tree .tm");
      const firstSess = await page.evaluate(() => cur?.focus?.session);
      const otherIdx = (await rows.nth(0).evaluate((el) => el.classList.contains("on"))) ? 1 : 0;
      await rows.nth(otherIdx).click();
      await page.waitForFunction((prev) => cur?.focus?.session && cur.focus.session !== prev, firstSess, { timeout: 5000 });
      assert.equal(await page.evaluate(() => document.body.classList.contains("noside")), true, `${name}: drawer should auto-close after picking session`);

      // Open drawer again and dismiss by tapping scrim
      await page.click("#ro-drawer");
      assert.equal(await page.evaluate(() => document.body.classList.contains("noside")), false);
      await page.click("#side-scrim", { position: { x: width - 10, y: Math.floor(height / 2) } });
      assert.equal(await page.evaluate(() => document.body.classList.contains("noside")), true, `${name}: scrim click should close drawer`);

      // Sign out button on phone is never squashed to 36px
      const signOutWidth = await page.locator('button:has-text("Sign out")').evaluate((el) => el.getBoundingClientRect().width);
      assert.ok(signOutWidth > 44, `${name}: Sign out button squashed (${signOutWidth}px)`);

      // Sign out returns to /login and invalidates session
      await page.click('button:has-text("Sign out")');
      await page.waitForURL("**/login", { timeout: 5000 });
      const apiResp = await context.request.get(srv.url + "/api/state");
      assert.equal(apiResp.status(), 401, `${name}: /api/state should return 401 after sign out`);

      assert.deepEqual(errs, [], `${name} pageerrors: ${errs.join("; ")}`);
      await context.close();
      console.log(`ok  web terminal phone ${name} (${width}x${height}, ${ENGINE})`);
    }

    // 3. Hash deep-link, malformed hash resilience, scroll-up pendingFrame/#ro-jump, session exit, and 0-session empty state
    {
      const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, colorScheme: "dark" });
      const page = await context.newPage();
      const errs = [];
      page.on("pageerror", (e) => errs.push(e.message));

      // Log in via API so we can test direct hash navigation
      const loginResp = await context.request.post(srv.url + "/auth/login", {
        data: { token: TOKEN },
        headers: { "Content-Type": "application/json" },
      });
      assert.equal(loginResp.status(), 200);

      // Malformed #session=%ZZ must not brick boot
      await page.goto(srv.url + "/#session=%ZZ");
      await page.waitForSelector("body.web-ro");
      await page.waitForFunction(() => document.querySelector("#ro-pill")?.dataset?.state === "live", null, { timeout: 8000 });

      // Switch to the other session via same-page hashchange, then deep-link to mc-work1
      const initialSess = await page.evaluate(() => cur?.focus?.session);
      const otherSess = initialSess === "mc-work1" ? "mc-shell2" : "mc-work1";
      await page.goto(srv.url + "/#session=" + otherSess);
      await page.waitForFunction((want) => cur?.focus?.session === want && document.querySelector("#ro-pill")?.dataset?.state === "live", otherSess, { timeout: 8000 });
      if (otherSess !== "mc-work1") {
        await page.goto(srv.url + "/#session=mc-work1");
        await page.waitForFunction(() => cur?.focus?.session === "mc-work1" && document.querySelector("#ro-pill")?.dataset?.state === "live", null, { timeout: 8000 });
      }
      await page.waitForFunction(() => {
        const b = cur?.focus?.t?.buffer?.active;
        return b && b.length > cur.focus.t.rows;
      }, null, { timeout: 5000 });

      // Scroll up, push live output to tmux -> #ro-jump appears, clicking flushes new output
      await page.evaluate(() => cur.focus.t.scrollLines(-10));
      await page.waitForFunction(() => cur.focus.t.getViewportY() > 0, null, { timeout: 3000 });
      execFileSync("tmux", ["-L", sock, "send-keys", "-t", "=mc-work1:", "JUMP_TO_BOTTOM_OK", "Enter"]);
      await page.waitForSelector("#ro-jump:not([hidden])", { timeout: 5000 });
      await page.click("#ro-jump");
      await page.waitForSelector("#ro-jump", { state: "hidden" });
      const flushed = await readTermBuffer(page);
      assert.ok(flushed.includes("JUMP_TO_BOTTOM_OK"), "clicking #ro-jump did not flush pending frame");

      // Killing mc-work1 emits SSE exited -> pill switches to Ended
      execFileSync("tmux", ["-L", sock, "kill-session", "-t", "=mc-work1"]);
      await page.waitForFunction(() => document.querySelector("#ro-pill")?.dataset?.state === "ended", null, { timeout: 5000 });

      // Killing remaining session + refresh -> 0-session "No active terminals" empty state
      execFileSync("tmux", ["-L", sock, "kill-session", "-t", "=mc-shell2"]);
      await page.goto(srv.url + "/");
      await page.waitForSelector("#ro-empty:not([hidden])", { timeout: 5000 });
      const zeroTxt = await page.textContent("#ro-empty");
      assert.ok(zeroTxt.includes("No active terminals"), `expected 0-session empty state, got: ${zeroTxt}`);

      assert.deepEqual(errs, [], `deep-link/scroll/exit pageerrors: ${errs.join("; ")}`);
      await context.close();
      console.log(`ok  web terminal hash deep-link, scroll pause/#ro-jump, exit & 0-session (${ENGINE})`);
    }
  } finally {
    if (browser) await browser.close();
    if (srv) srv.proc.kill("SIGTERM");
    try {
      execFileSync("tmux", ["-L", sock, "kill-server"], { stdio: "ignore" });
    } catch {}
    fs.rmSync(tmp, { recursive: true, force: true });
  }
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
