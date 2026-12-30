"""Native Command Palette actions through the real App, including an unrestored page's queue; and the Basement sidebar's
asked, parked and steward states from a real scan (light and dark shots at each sidebar width, kept out of the PR: UITEST_SHOT_DIR);
and a selection in a real tmux pane looking like tmux's drag (issue 457)."""
import os
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import uitest


def wait(pred, what, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := pred():
            return result
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}")


def open_palette(ui, target):
    assert ui.action("floorBar", window=target, to="basement")["ok"]
    # The sidebar slides in: a click before Jump is under the pointer lands off the window.
    ui.wait_for(target, """!document.body.classList.contains('noside') && (r =>
      document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)?.closest('#jump'))(document.querySelector('#jump').getBoundingClientRect()) != null""")
    assert ui.native_click(target, "#jump")["ok"]
    try:
        wait(lambda: ui.action("paletteState")["visible"], "native panel opening", timeout=2)
    except AssertionError:
        assert ui.click(target, "#jump")["result"], "Jump button activation failed"
        wait(lambda: ui.action("paletteState")["visible"], f"Jump button's native panel ({ui.action('paletteState')})")


def palette(ui, target, text, selected, mod=None, before_return=None):
    """⌘J over `target`, `text` typed, Return (⌘ or ⌥ with `mod`) on the `selected` hit; `before_return` runs just before the key."""
    open_palette(ui, target)
    if selected == "ws:":
        assert ui.key("palette", "tab")["ok"] and ui.key("palette", "tab")["ok"]
    wait(lambda: ui.action("paletteText", text=text)["ok"], "native palette input")
    try:
        wait(lambda: ui.action("paletteState")["selected"].startswith(selected), f"palette hit {selected}")
    except AssertionError as error:
        raise AssertionError(ui.action("paletteState")) from error
    if before_return:
        before_return()
    assert uitest.rpc(ui.socket_path, {"cmd": "nativeKey", "target": "palette", "key": "return", **({mod: True} if mod else {})})["ok"]
    wait(lambda: not ui.action("paletteState")["visible"], "palette closing")


def keys_taken(ui, binary, ghostty_home):
    """Another app takes the keys while the palette is up (here a second --uitest app opens its own): it stays, and still works."""
    with uitest.UITestSession(fixture="projects", binary=binary, timeout=60, args=["-ghosttyHome", str(ghostty_home)]) as other:
        assert other.action("floor", to="basement")["ok"]
        other.wait_for("terminal", "Boolean(window.term && term.isRestored() && tabs.length)")
        open_palette(ui, "terminal")
        open_palette(other, "terminal")
        time.sleep(0.3)
        assert ui.action("paletteState")["visible"], "another app took the keys and closed the palette"
        assert ui.action("paletteText", text="fix-auth")["ok"]
        wait(lambda: ui.action("paletteState")["query"] == "fix-auth", "text typed after the keys went")
        assert ui.key("palette", "escape")["ok"] and ui.key("palette", "escape")["ok"]  # clears the text, then closes
        wait(lambda: not ui.action("paletteState")["visible"], "Escape closing the palette")
    print("ok  the palette stays up and usable when another app takes the keys")


def pending(ui, wid):
    return ui.action("paletteState")["pending"].get(str(wid), 0)


def tabs(ui, target):
    return ui.eval(target, "tabs.length").get("result")


def hold(ui, target):
    # Fixture state only: actions still enter through the native panel and App.paletteRun.
    assert ui.eval(target, "(restored = false, true)")["result"]


def window_number(ui, wid):
    return next(t["windowNumber"] for t in ui.action("l1State")["l1"]["terms"] if t["id"] == wid)


def banner(ui, target):
    """An agent's question in that window's focused pane while you're in another app (the page has no focus), through the page's
    own ping(): it marks the tab and posts nothing. Returns the banner an earlier version posted for that pane, which can still
    sit in Notification Center."""
    js = """(() => { const had = document.hasFocus; document.hasFocus = () => false;
      try { pinged.clear(); ping(cur.focus, "is asking", "uitest ping", "Asking") } finally { document.hasFocus = had } return true })()"""
    ui.action("lastBanner", clear=True)
    assert ui.eval(target, js)["result"] is True
    ui.wait_for(target, "cur.focus.bell === true")
    time.sleep(0.5)
    assert ui.action("lastBanner")["info"] is None, "an agent's question in the Basement posted a banner"
    pane = json.loads(ui.eval(target, "JSON.stringify({pane: cur.focus.id, session: cur.focus.session, ws: cur.focus.tab.ws || ''})")["result"])
    wid = int(target.split(":")[1])
    return {"text": "uitest ping", "pingKind": "agent-waiting", "pane": {**pane, "wid": wid, "windowNumber": window_number(ui, wid)}}


def notification_route(ui, wid, stale):
    """A banner clicked through the notification delegate's own router (App.bannerClicked): one from a window closed since,
    whose app id a new window reuses, opens Center; one from the current window selects its pane again, the main Center closed."""
    target = f"terminal:{wid}"
    assert window_number(ui, wid) != stale["pane"]["windowNumber"], "fixture must replace the native window as well as reuse its app id"
    assert ui.action("close", window="dashboard")["ok"]
    assert not ui.state()["windows"]["dashboard"]["visible"]
    assert ui.action("bannerClick", info=stale)["ok"]
    wait(lambda: ui.state()["windows"]["dashboard"]["visible"], "stale notification fallback")
    assert ui.action("close", window="dashboard")["ok"]
    fresh = banner(ui, target)
    pane = fresh["pane"]["pane"]
    assert fresh["pane"]["wid"] == wid and fresh["pane"]["windowNumber"] == window_number(ui, wid), fresh
    assert ui.eval(target, "(newTab(), true)")["ok"]
    ui.wait_for(target, f"cur.focus.id !== {pane}")
    assert ui.action("bannerClick", info=fresh)["ok"]
    ui.wait_for(target, f"cur.focus.id === {pane}")
    assert not ui.state()["windows"]["dashboard"]["visible"]
    print("ok  an agent's question posts no banner; an older one, clicked: a reused window id opens Center; the current window's selects its pane")


def settings_look(ui, target, ghostty_home):
    """Settings' accent and code font reach every open Basement window live (main and an extra one), through the setter the
    accent swatch and the font pick call; a Ghostty font-family keeps the terminals' font (as at load), the app's chrome still follows."""
    pages = ("terminal", target)

    def look(accent, font):
        js = f"""(() => document.documentElement.dataset.accent === {json.dumps(accent)} && FONT === {json.dumps(font)}
          && [...panes.values()].every(p => p.t.options.fontFamily.startsWith({json.dumps(f'"{font}"')})))()"""
        for t in pages:
            ui.wait_for(t, js, timeout=10)

    assert ui.action("restyle", accent="teal", codeFont="Menlo")["ok"]
    look("teal", "Menlo")
    cfg = ghostty_home / ".config" / "ghostty" / "config"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("font-family = Courier New\n")
    try:
        assert ui.action("restyle", accent="graphite", codeFont="Monaco")["ok"]
        look("graphite", "Courier New")
        ui.wait_for("dashboard", "getComputedStyle(document.documentElement).getPropertyValue('--mono').includes('Monaco')", timeout=10)
    finally:
        cfg.unlink()
    assert ui.action("restyle", accent="signal", codeFont="SF Mono")["ok"]
    look("signal", "SF Mono")
    # Settings › Appearance › Theme and its Advanced colours (DESIGN.md §2.6): Center and every Basement window, live.
    # Also verify Teal + white custom accent gives computed --accent=#FFFFFF and dark --on-accent (not shadowed by --mc-accent).
    colors = {"dark": {"canvas": "102030", "accent": "FFFFFF"}, "light": {"canvas": "F0F4FA", "accent": "FFFFFF"}, "nope": {"canvas": "zz"}}
    expected = {"dark": {"canvas": "102030", "accent": "FFFFFF"}, "light": {"canvas": "F0F4FA", "accent": "FFFFFF"}}
    assert ui.action("restyle", accent="teal", theme="night", colors=json.dumps(colors))["custom"] == expected
    worn = """(() => {
      const cs = getComputedStyle(document.documentElement);
      const bg = cs.getPropertyValue("--ds-bg-canvas").trim().toUpperCase();
      const acc = cs.getPropertyValue("--accent").trim().toUpperCase();
      const onAcc = cs.getPropertyValue("--on-accent").trim().toUpperCase();
      return document.documentElement.dataset.theme === "night"
        && (bg === "#102030" || bg === "#F0F4FA")
        && acc === "#FFFFFF" && onAcc !== "#FFFFFF" && /^#[0-9A-F]{6}$/.test(onAcc);
    })()"""
    for t in (*pages, "dashboard"):
        ui.wait_for(t, worn, timeout=10)
    assert ui.action("restyle", accent="signal", theme="forest", colors="{}")["ok"]
    for t in (*pages, "dashboard"):
        ui.wait_for(t, """document.documentElement.dataset.theme === "forest"
          && !(document.documentElement.getAttribute("style") || "").includes("--ds-bg-canvas")""", timeout=10)
    print("ok  Settings' accent, code font, theme and custom colours reach the main and an extra Basement window and Center live; "
          "Ghostty's font-family wins in the terminal")


def drag_and_double_click(ui, target):
    """issue 457 in the app's WKWebView: a held drag in a real tmux pane (tmux's copy-mode, mode-style reverse) and a double-click
    (ghostty-web's own selection) over the same word draw the same pixels. Returns {fg, tmux, ghostty, off}: the screen's
    foreground, each selection's bar colour, the mean pixel difference."""
    assert ui.eval(target, "(newTab(), true)")["ok"]
    ui.wait_for(target, "cur.focus.tmux === true && Boolean(cur.focus.session)")
    sess = ui.eval(target, "cur.focus.session")["result"]

    def tm(*a, check=False):
        return subprocess.run(["tmux", "-L", ui.tmux_socket, *a], capture_output=True, text=True, check=check).stdout.strip()

    def fmt(f="#{pane_in_mode}"):
        return tm("display", "-p", "-t", f"={sess}:", f)

    # the page hears tmux's mark before tmux makes the session; then the pane's screen: six rows of text, no shell (a loaded
    # Mac's login shell can take seconds to read typed keys)
    wait(lambda: subprocess.run(["tmux", "-L", ui.tmux_socket, "has-session", "-t", f"={sess}"], capture_output=True).returncode == 0, "the tab's tmux session")
    tm("respawn-pane", "-k", "-t", f"={sess}:", "sh", "-c", "for i in 1 2 3 4 5 6; do echo alpha bravo charlie; done; exec sleep 600", check=True)
    # the screen's rows (1-based) that print it: the drag presses on the second (never tmux's edge row) and ends three rows down
    rows = wait(lambda: len(r := ui.eval(target, """(() => { const t = cur.focus.t, b = t.buffer.active, top = t.getScrollbackLength() - t.getViewportY(), out = [];
      for (let i = 0; i < t.rows; i++) if (b.getLine(top + i)?.translateToString().startsWith('alpha bravo charlie')) out.push(i + 1);
      return out })()""")["result"] or []) >= 5 and r, "the printed rows")
    g = ui.eval(target, """(() => { const t = cur.focus.t, r = t.renderer.getCanvas().getBoundingClientRect(), m = t.renderer.getMetrics();
      return {x: r.x, y: r.y, w: m.width, h: m.height} })()""")["result"]
    # "bravo" (cols 7-11 of the third printed row, inside the drag): every cell drawn reversed, as tmux sends its selection
    rev = f"""(() => {{ const t = cur.focus.t, l = t.buffer.active.getLine(t.getScrollbackLength() - t.getViewportY() + {rows[2] - 1});
      return [6, 7, 8, 9, 10].every(x => l?.getCell(x)?.isInverse()) }})()"""

    def mark(col, row):  # a point for nativeDrag / nativeClick to press on: its centre is the cell's (measured live)
        js = f"""(() => {{ const t = cur.focus.t, r = t.renderer.getCanvas().getBoundingClientRect(), w = r.width / t.cols, h = r.height / t.rows;
          document.querySelectorAll('#sel457').forEach(e => e.remove());
          const d = document.createElement('div'); d.id = 'sel457';
          const lx = r.x + ({col} - 0.5) * w - 1, ty = r.y + ({row} - 0.5) * h - 1;
          d.style.cssText = `position:fixed;pointer-events:none;width:2px;height:2px;left:${{lx}}px;top:${{ty}}px`;
          document.body.append(d);
          const b = d.getBoundingClientRect(); return [b.left + 1, b.top + 1, lx + 1, ty + 1] }})()"""
        got = ui.eval(target, js)["result"]
        assert got and abs(got[0] - got[2]) < 2 and abs(got[1] - got[3]) < 2, (col, row, got)

    def bravo():  # those cells as drawn: ghostty-web's own render, now (an unfocused --uitest window gets no animation frames)
        js = f"""(() => {{ const t = cur.focus.t; t.renderer.render(t.wasmTerm, true, t.viewportY, t, t.scrollbarOpacity);
          const cv = t.renderer.getCanvas(), k = cv.width / cv.getBoundingClientRect().width, m = t.renderer.getMetrics(), seen = {{}};
          let d;
          try {{
            d = cv.getContext('2d').getImageData(Math.round(6 * m.width * k), Math.round({rows[2] - 1} * m.height * k), Math.floor(5 * m.width * k), Math.floor(m.height * k)).data;
          }} catch (e) {{
            if (String(e).includes('InvalidStateError')) return null;  // virtualized macOS WebKit GPU refuses canvas readback
            throw e;
          }}
          for (let j = 0; j < d.length; j += 4) {{ const c = d[j] + ',' + d[j + 1] + ',' + d[j + 2]; seen[c] = (seen[c] || 0) + 1 }}
          return {{bar: Object.entries(seen).sort((a, b) => b[1] - a[1])[0][0], px: Array.from(d)}} }})()"""
        return ui.eval(target, js)["result"]

    mark(1, rows[1])
    try:
        assert ui.native_drag(target, "#sel457", 3 * g["h"], hold=True)["ok"]
        ui.wait_for(target, rev, timeout=10)  # tmux's selection over "bravo" has reached the page
        assert fmt("#{pane_in_mode}#{selection_present}") == "11", "the held drag is tmux's copy-mode selection"
        assert ui.eval(target, "cur.focus.t.hasSelection()")["result"] is False, "no ghostty-web selection under tmux's"
        drag = bravo()
    finally:
        let_go = ui.native_drag(target, None, 0)  # the release (tmux copies and keeps the selection); never hides an error above
    assert let_go["ok"], let_go
    assert fmt("#{pane_in_mode}#{selection_present}") == "11", "released: the selection is kept, still tmux's copy-mode"
    assert ui.eval(target, rev)["result"] is True, "and still drawn on the page"
    assert ui.native_click(target, "#sel457")["ok"]  # a click in the pane lets it go: the page's HIST_EXIT
    wait(lambda: fmt() == "0", "tmux leaving copy-mode")
    ui.wait_for(target, f"!{rev}", timeout=10)  # tmux's redraw out of copy-mode has reached the page
    mark(9, rows[2])
    click2 = ui.native_click(target, "#sel457", count=2)
    assert click2["ok"], click2
    try:
        ui.wait_for(target, "cur.focus.t.getSelection() === 'bravo'", timeout=5)  # the double-click is ghostty-web's word selection
    except TimeoutError:
        sel = ui.eval(target, "(() => { const t = cur.focus.t, r = t.renderer.getCanvas().getBoundingClientRect(), m = t.renderer.getMetrics(); return {sel: t.getSelection(), has: t.hasSelection(), rx: r.x, rw: r.width, cols: t.cols, mw: m.width, sideW, iw: innerWidth} })()")
        raise AssertionError(f"double-click did not select 'bravo': click2={click2} fmt={fmt()!r} sel={sel}") from None
    assert fmt() == "0" and ui.eval(target, rev)["result"] is False, "the double-click stayed out of tmux"
    own = bravo()
    fg = ui.eval(target, "fg")["result"]
    sel_bg = ui.eval(target, "cur.focus.t.options.theme.selectionBackground")["result"]
    assert ui.eval(target, "(cur.focus.t.clearSelection(), document.getElementById('sel457').remove(), true)")["result"]
    if drag is None or own is None:
        return {"fg": fg, "sel_bg": sel_bg, "no_readback": True}
    off = sum(abs(a - b) for a, b in zip(drag["px"], own["px"])) / len(drag["px"])
    return {"fg": fg, "tmux": drag["bar"], "ghostty": own["bar"], "off": off}


def selection_like_drag(ui, ghostty_home):
    """issue 457: every selection in a pane is tmux's drag, in the app's own (dark) screen and under a light Ghostty theme with no
    selection colours, as a new Basement window loads it."""
    def check(why, target):
        r = drag_and_double_click(ui, target)
        if r.get("no_readback"):
            assert r["sel_bg"] and r["sel_bg"].lower() == r["fg"].lower(), (why, r)
            print(f"ok  {why}: tmux drag + double-click verified (canvas readback unavailable; selectionBackground={r['sel_bg']})")
            return
        assert r["ghostty"] == r["tmux"] == ",".join(str(int(r["fg"][i:i + 2], 16)) for i in (1, 3, 5)), (why, r)
        assert r["off"] < 2, (why, r)
        print(f"ok  {why}: a held tmux drag and a double-click over one word draw alike (bar {r['tmux']}, mean pixel difference {r['off']:.2f})")

    assert ui.action("floor", to="basement")["ok"]
    check("the app's dark screen", "terminal")
    cfg = ghostty_home / ".config" / "ghostty" / "config"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("background = FFFFFF\nforeground = 1F2328\n")
    try:
        assert ui.action("newWindow", window="terminal")["ok"]
        wid = max(t["id"] for t in ui.action("l1State")["l1"]["terms"])
        lit = f"terminal:{wid}"
        ui.wait_for(lit, "Boolean(window.term && term.isRestored() && tabs.length) && bg === '#FFFFFF'")
        check("a light Ghostty theme", lit)
        errs = ui.eval(lit, "(window.__uitestErrors || []).concat(window.__uitestConsoleErrors || [])")
        assert errs["ok"] and errs["result"] == [], errs
        assert ui.action("close", window=lit)["ok"]
    finally:
        cfg.unlink()


def history(ui):
    """⌥⌘[ / ⌥⌘] (issue 294) through AppKit's key-equivalent path (the page, then the main menu): one press is one step back
    across workspaces, never two; then the native palette's Back, shot with its entries up (UITEST_SHOT_DIR)."""
    at = lambda: ui.eval("terminal", "cur.key")["result"]  # noqa: E731
    go = lambda k, ch: ui.key("terminal", k, cmd=True, option=True, chars=ch, equiv=True)  # noqa: E731

    x = at()
    palette(ui, "terminal", "add-metrics", "ws:")
    ui.wait_for("terminal", "curWs.endsWith('/add-metrics')")
    y = at()
    assert ui.key("terminal", "t", cmd=True)["ok"]  # ⌘T: a second tab there, another visit
    ui.wait_for("terminal", f"cur.key !== {y}")
    z = at()
    assert len({x, y, z}) == 3, (x, y, z)
    assert go("[", "\u201c")["ok"]
    ui.wait_for("terminal", f"cur.key === {y}")
    time.sleep(0.3)
    assert at() == y, "one ⌥⌘[ went back more than one step (the page and the menu both took it)"
    assert go("]", "\u2018")["ok"]
    ui.wait_for("terminal", f"cur.key === {z}")
    assert go("[", "\u201c")["ok"] and go("[", "\u201c")["ok"]
    ui.wait_for("terminal", f"cur.key === {x} && !curWs.endsWith('/add-metrics')")
    print("ok  ⌥⌘[ / ⌥⌘] through the key-equivalent path: one step per press, across workspaces")

    res = ui.action("menuItem", text="Forward", window="terminal")  # Window › Forward, clicked: y, then Back to x again
    assert res["ok"] and res["enabled"], res
    ui.wait_for("terminal", f"cur.key === {y}")
    res = ui.action("menuItem", text="Back", window="terminal")
    assert res["ok"] and res["enabled"], res
    ui.wait_for("terminal", f"cur.key === {x}")
    res = ui.action("menuItem", text="Back", window="dashboard")
    assert res["ok"] and not res["enabled"], ("Back is off over Greenlight Center", res)
    print("ok  Window › Back / Forward, clicked, go there in the key Basement window; off over Center")

    shots = Path(os.environ.get("UITEST_SHOT_DIR") or tempfile.mkdtemp(prefix="gl-uitest-history-"))
    shots.mkdir(parents=True, exist_ok=True)

    def shoot():
        for mode in ("light", "dark"):
            assert ui.action("setAppearance", mode=mode)["ok"]
            time.sleep(0.4)
            out = shots / f"palette-history-{mode}.png"
            res = ui.screenshot(out, window="palette")
            assert res["ok"] and out.read_bytes().startswith(b"\x89PNG"), res

    palette(ui, "terminal", ">Forward", "termAct:histForward", before_return=shoot)
    ui.wait_for("terminal", f"cur.key === {y}")
    palette(ui, "terminal", ">Back", "termAct:histBack")
    ui.wait_for("terminal", f"cur.key === {x}")
    assert ui.action("setAppearance", mode="system")["ok"]
    print(f"ok  the native palette's Forward and Back (with ⌥⌘] / ⌥⌘[) go there; shots: {shots}")


def side(ui, name):
    """The Basement sidebar's row for a workspace, as drawn: its section, pill and chips' titles, and the scan's state."""
    js = f"""(() => {{ const n = {json.dumps(name)}, w = trees.find(t => t.name === n), k = sideGroups().find(g => [...g[2].values()].flat().includes(w))?.[0];
      const r = [...document.querySelectorAll('#side .ws')].find(e => e.querySelector('.wn')?.textContent === n);
      return w && r && {{sec: k, pill: r.querySelector('.badge')?.textContent || '', chips: [...r.querySelectorAll('.chip')].map(c => c.title), state: w.state ?? null}} }})()"""
    return ui.eval("terminal", js)["result"]


def sidebar_states(ui):
    """Center's asked, parked and steward marks reach the Basement's rows through the real data paths: a (parked) goal set
    the native ADE's way, a steward card, greenlight's own question in outbox.jsonl, and an unscanned parked workspace whose
    agent waits on you; then a light and dark shot at each sidebar width (DESIGN §13)."""
    home, wt = ui.home, ui.root / "worktrees"
    env = {**os.environ, "GREENLIGHT_HOME": str(home)}

    def goal(path, text):
        subprocess.run([sys.executable, "-c", "import sys, ade_basement; ade_basement.set_goal(sys.argv[1], sys.argv[2])", str(path), text],
                       cwd=ROOT / "scripts", env=env, check=True, capture_output=True)

    shots = Path(os.environ.get("UITEST_SHOT_DIR") or tempfile.mkdtemp(prefix="gl-uitest-side-"))
    shots.mkdir(parents=True, exist_ok=True)

    def shoot(tag, widths):  # never in the public PR: a Basement shows the machine's hosts
        for mode in ("light", "dark"):
            assert ui.action("setAppearance", mode=mode)["ok"]
            for px in widths:
                assert ui.eval("terminal", f"(sideW = {px}, $('side').style.width = '{px}px', basementFit(), true)")["result"]
                time.sleep(0.4)
                out = shots / f"side-{tag}-{mode}-{px}.png"
                res = ui.screenshot(out, window="terminal")
                assert res["ok"] and out.read_bytes().startswith(b"\x89PNG"), res

    def scan(pred, what):
        def ok():
            assert ui.action("pushTrees")["ok"]
            return pred()
        return wait(ok, what, timeout=30)

    # the app's startup rescan has written its rows (each keyed to a card); with no forge here, fix-auth's open MR is added to
    # its row as a forge would have it, and add-metrics leaves the scan: a workspace greenlight hasn't scanned
    rows = wait(lambda: (r := json.loads((home / "last.json").read_text()).get("rows")) and all(x.get("card") for x in r) and r, "the startup rescan")
    fix = next(r for r in rows if r["name"] == "fix-auth")
    fix["mr"] = {"ref": "!42", "title": "Fix OAuth token refresh", "state": "opened", "pipeline": "success", "web_url": "https://example.invalid/mr/42"}
    (home / "last.json").write_text(json.dumps({"ts": int(time.time()), "rows": [r for r in rows if r["name"] != "add-metrics"]}))
    subprocess.run([sys.executable, "-c", "import sys, ws_state; c = ws_state.load(sys.argv[1]); c.update(steward=True, steward_drift="
                    "{'kind': 'head_changed', 'sha': 'deadbeef1234', 'target': 'main'}); ws_state.save(c)", fix["card"]],
                   cwd=ROOT / "scripts", env=env, check=True, capture_output=True)
    goal(wt / "fix-auth", "Fix OAuth token refresh (parked)")
    r = scan(lambda: (x := side(ui, "fix-auth")) and x["pill"] == "Parked" and x, "fix-auth parked")
    assert r["sec"] == "quiet" and "Steward paused: the head or the target moved" in r["chips"], r
    print("ok  a scanned (parked) workspace waits in Waiting on others, Parked, with its steward's paused chip")
    shoot("parked", (264,))

    with open(home / "outbox.jsonl", "a") as f:  # greenlight's own question naming it: the app's bell, then the Basement's
        f.write(json.dumps({"ts": int(time.time()), "key": "uitest-ask", "ws": ["fix-auth"], "text": "Merge !42 now?\nOptions: Merge | Hold", "kind": "merge"}) + "\n")
    r = scan(lambda: (x := side(ui, "fix-auth")) and x["pill"] == "Needs you" and x, "fix-auth asked")
    assert r["sec"] == "ws", r
    print("ok  greenlight's question lifts the parked workspace to Needs you")

    fake = ui.root / "fake-agent" / "claude"
    fake.parent.mkdir(exist_ok=True)
    subprocess.run(["xcrun", "clang", "-x", "c", "-", "-o", str(fake)], input="#include <unistd.h>\nint main(void){for(;;)pause();}\n",
                   text=True, check=True, capture_output=True)
    goal(wt / "add-metrics", "Add metrics (parked)")
    ui._seed_pane("mc-uitest-park", str(wt / "add-metrics"), "✳ Claude", "  ❯ 1. Proceed\\n    2. Hold\\n", wait_for="❯ 1.", exe=str(fake))
    r = scan(lambda: (x := side(ui, "add-metrics")) and x["pill"] == "Needs you" and x, "unscanned add-metrics waiting")
    assert r["sec"] == "ws" and r["state"] is None, r
    assert "2 need you need you" in ui.eval("terminal", "$('sfoot').textContent")["result"], "fix-auth and add-metrics, in the full label and the short one"
    print("ok  an unscanned parked workspace whose agent waits on you is listed as Needs you, not hidden as parked")

    shoot("needs", (200, 264, 480))
    assert ui.eval("terminal", "(sideW = 264, $('side').style.width = '264px', basementFit(), true)")["result"]
    print(f"ok  sidebar shots, light and dark (Parked at 264 px; Needs you at 200/264/480 px): {shots}")
    subprocess.run(["tmux", "-L", ui.tmux_socket, "kill-session", "-t", "mc-uitest-park"], capture_output=True)


def transcript_search(ui, tr_root):
    """Issue #125: real end-to-end transcript search in ⌘J (Claude + Codex fixtures -> transcript_search.py -> native
    CommandPaletteView): Transcripts scope tab, full-text snippet match, light/dark screenshots, and Return jump."""
    wt = ui.root / "worktrees"
    add_ws = wt / "add-metrics"
    fix_ws = wt / "fix-auth"
    claude_sid = "11111111-1111-4111-8111-111111111111"
    codex_sid = "22222222-2222-4222-8222-222222222222"

    proj = tr_root / "claude" / "projects" / ("-" + str(add_ws).lstrip("/").replace("/", "-"))
    proj.mkdir(parents=True, exist_ok=True)
    with (proj / f"{claude_sid}.jsonl").open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "user", "cwd": str(add_ws), "timestamp": "2026-12-17T10:00:00Z",
            "message": {"role": "user", "content": "Add Prometheus histogram buckets for latency telemetry"},
        }) + "\n")
        fh.write(json.dumps({
            "type": "assistant", "cwd": str(add_ws), "timestamp": "2026-12-17T10:00:05Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Wired histogram_quasar_bucket telemetry into the metrics collector."}]},
        }) + "\n")

    now = time.gmtime()
    cdir = tr_root / "codex" / "sessions" / f"{now.tm_year:04d}" / f"{now.tm_mon:02d}" / f"{now.tm_mday:02d}"
    cdir.mkdir(parents=True, exist_ok=True)
    with (cdir / f"rollout-2026-12-17T11-00-00-{codex_sid}.jsonl").open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"timestamp": "2026-12-17T11:00:00Z", "type": "session_meta", "payload": {"id": codex_sid, "cwd": str(fix_ws)}}) + "\n")
        fh.write(json.dumps({"timestamp": "2026-12-17T11:00:05Z", "payload": {"type": "agent_message", "message": "Patched oauth_nebula_verifier token refresh race."}}) + "\n")

    # 1. Open ⌘J, cycle 3x Tab to Transcripts scope, verify recent sessions load, then search and shoot light/dark.
    open_palette(ui, "terminal")
    for _ in range(3):
        assert ui.key("palette", "tab")["ok"]
    wait(lambda: ui.action("paletteState")["scope"] == "transcript", "Transcripts scope active")
    wait(lambda: ui.action("paletteState")["transcriptCount"] >= 2, "recent transcripts loaded", timeout=15)

    wait(lambda: ui.action("paletteText", text="histogram_quasar_bucket")["ok"], "palette transcript query")
    wait(
        lambda: (st := ui.action("paletteState")) and st["selected"].startswith(f"tr:local:claude:{claude_sid}") and not st["transcriptSearching"],
        "Claude transcript hit selected",
        timeout=15,
    )

    shots = Path(os.environ.get("UITEST_SHOT_DIR") or tempfile.mkdtemp(prefix="gl-uitest-transcript-"))
    shots.mkdir(parents=True, exist_ok=True)
    for mode in ("light", "dark"):
        assert ui.action("setAppearance", mode=mode)["ok"]
        time.sleep(0.4)
        out = shots / f"palette-transcript-{mode}.png"
        res = ui.screenshot(out, window="palette")
        assert res["ok"] and out.read_bytes().startswith(b"\x89PNG"), res
    assert ui.action("setAppearance", mode="system")["ok"]

    assert uitest.rpc(ui.socket_path, {"cmd": "nativeKey", "target": "palette", "key": "return"})["ok"]
    wait(lambda: not ui.action("paletteState")["visible"], "palette closing after transcript pick")
    ui.wait_for("terminal", "curWs.endsWith('/add-metrics')")

    # 2. Search from All scope for a Codex transcript phrase not in any workspace name; Return jumps to fix-auth.
    open_palette(ui, "terminal")
    wait(lambda: ui.action("paletteText", text="oauth_nebula_verifier")["ok"], "palette All-scope transcript query")
    wait(
        lambda: (st := ui.action("paletteState")) and st["selected"].startswith(f"tr:local:codex:{codex_sid}") and not st["transcriptSearching"],
        "Codex transcript promoted to Top Hit in All scope",
        timeout=15,
    )
    assert uitest.rpc(ui.socket_path, {"cmd": "nativeKey", "target": "palette", "key": "return"})["ok"]
    wait(lambda: not ui.action("paletteState")["visible"], "palette closing after Codex transcript pick")
    ui.wait_for("terminal", "curWs.endsWith('/fix-auth')")
    print(f"ok  ⌘J transcript search finds Claude & Codex sessions, shows snippets, and jumps to workspace; shots: {shots}")


def main():
    if sys.platform != "darwin":
        print("skip test_uitest_palette.py (macOS only)")
        return
    binary = Path(os.environ["UITEST_BINARY"]) if os.environ.get("UITEST_BINARY") else uitest.build_test_binary()
    with (
        tempfile.TemporaryDirectory(prefix="gl-uitest-ghostty-") as _ghostty_dir,  # the app reads Ghostty's config here, never the Mac's own
        tempfile.TemporaryDirectory(prefix="gl-uitest-transcripts-") as _tr_dir,
    ):
        tr_root = Path(_tr_dir)
        for sub in ("claude", "codex", "agy", "opencode", "gemini", "pi"):
            (tr_root / sub).mkdir(parents=True, exist_ok=True)
        prev_env = {k: os.environ.get(k) for k in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "AGY_HOME", "OPENCODE_DATA_HOME", "GEMINI_HOME", "PI_CODING_AGENT_DIR")}
        os.environ.update({
            "CLAUDE_CONFIG_DIR": str(tr_root / "claude"),
            "CODEX_HOME": str(tr_root / "codex"),
            "AGY_HOME": str(tr_root / "agy"),
            "OPENCODE_DATA_HOME": str(tr_root / "opencode"),
            "GEMINI_HOME": str(tr_root / "gemini"),
            "PI_CODING_AGENT_DIR": str(tr_root / "pi"),
        })
        try:
            with uitest.UITestSession(fixture="projects", binary=binary, args=["-ghosttyHome", _ghostty_dir]) as ui:
                _run_suite(ui, Path(_ghostty_dir), tr_root)
                keys_taken(ui, binary, _ghostty_dir)
        finally:
            for k, v in prev_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def _run_suite(ui, ghostty_home, tr_root):
        assert ui.action("floor", to="basement")["ok"]
        ui.wait_for("terminal", "Boolean(window.term && term.isRestored() && tabs.length)")
        wait(lambda: ui.state()["dashPuckCount"] >= 2, "palette workspace data")
        before = tabs(ui, "terminal")
        hold(ui, "terminal")
        palette(ui, "terminal", "fix-auth", "ws:", mod="command")
        wait(lambda: pending(ui, 0) == 1, "action held for restore")
        assert tabs(ui, "terminal") == before, "an unrestored page executed the action"
        # The page saved its layout (as any tab change does) before the file below changed: a reload restores the file, never
        # an in-memory copy of that save (which would restore the fixture tabs a second time).
        assert ui.eval("terminal", "(post({cmd: 'save', state: snapObj()}), true)")["ok"]
        time.sleep(0.5)  # past the app's 0.15 s write coalescing: the save is on disk before the fixture replaces it
        # A valid empty layout keeps the fixture tabs without restoring duplicates.
        (ui.home / "app-support" / "terminals.json").write_text(json.dumps({"tabs": [], "cur": 0}))
        assert ui.eval("terminal", "(post({cmd: 'ready'}), true)")["ok"]
        wait(lambda: pending(ui, 0) == 0 and tabs(ui, "terminal") == before + 1, "one held action flushed")
        time.sleep(0.3)
        assert tabs(ui, "terminal") == before + 1, "held action ran twice"
        print("ok  native palette action waits for restore and runs exactly once")

        # A page that doesn't restore in time (hung): its held action is dropped, never run late. The hold runs from the pick:
        # the page is busy for 6 s answering the pick's own "restored?", so its "not restored" comes late, and it restores 4.5 s
        # after that. The spin is inside that answer (the next isRestored call, once), not a timer set before Return: a throttled
        # page can run such a timer after the pick's question, answer it at once, and so restore inside the hold (CI on PR 488).
        hold(ui, "terminal")
        busy = "(o => (term.isRestored = () => (term.isRestored = o, (t => { while (Date.now() - t < 6000); })(Date.now()), o()), true))"
        picked = []
        palette(ui, "terminal", "fix-auth", "ws:", mod="command",
                before_return=lambda: (ui.eval("terminal", f"{busy}(term.isRestored)"), picked.append(time.monotonic())))
        wait(lambda: pending(ui, 0) == 1, "the busy page's late answer: held", timeout=20)
        assert time.monotonic() - picked[0] >= 6, "the page answered the pick before its 6 s spin: not the late answer this checks"
        time.sleep(4.5)  # App.paletteHoldSecs (10) from the pick, but not from that answer
        (ui.home / "app-support" / "terminals.json").write_text(json.dumps({"tabs": [], "cur": 0}))  # as above: no duplicates
        assert ui.eval("terminal", "(post({cmd: 'ready'}), true)")["ok"]
        wait(lambda: pending(ui, 0) == 0 and ui.eval("terminal", "term.isRestored()")["result"], "the late restore")
        time.sleep(0.5)
        assert tabs(ui, "terminal") == before + 1, ("a held action ran after the hold cutoff", ui.eval("terminal", "tabs.map(t => t.ws)"))
        print("ok  a held palette action past the cutoff (counted from the pick) is dropped when the page finally restores")

        # A restored page whose action throws after it started (a tab opened, then an error): it never runs again
        wrap = "(o => (window.__orig = o, term.runPaletteAction = (...a) => { window.__ran = (window.__ran || 0) + 1; o(...a); throw new Error('uitest') }, true))"
        assert ui.eval("terminal", f"{wrap}(term.runPaletteAction)")["result"]
        n_errs = [len(ui.eval("terminal", f"window.{k} || []")["result"]) for k in ("__uitestErrors", "__uitestConsoleErrors")]
        try:
            palette(ui, "terminal", "fix-auth", "ws:", mod="command")
            wait(lambda: ui.eval("terminal", "window.__ran")["result"] == 1, "the action ran")
            time.sleep(0.5)
            assert ui.eval("terminal", "window.__ran")["result"] == 1 and pending(ui, 0) == 0, "an action that threw ran again"
            assert tabs(ui, "terminal") == before + 2, ui.eval("terminal", "tabs.map(t => t.ws)")
        finally:
            ui.eval("terminal", "(term.runPaletteAction = window.__orig, true)")
        new = [e for k, n in zip(("__uitestErrors", "__uitestConsoleErrors"), n_errs) for e in ui.eval("terminal", f"window.{k} || []")["result"][n:]]
        assert set(new) <= {"Script error."}, new  # only the throw this check made; drop it, so the suite's zero-errors check still sees the rest
        ui.eval("terminal", f"(window.__uitestErrors?.splice({n_errs[0]}), window.__uitestConsoleErrors?.splice({n_errs[1]}), true)")
        print("ok  a palette action that throws mid-run on a restored page runs once, never queued again")

        palette(ui, "terminal", ">Find", "termAct:find")
        ui.wait_for("terminal", "!$('find').hidden && document.activeElement.id === 'fq'")
        time.sleep(0.1)  # ghostty's deferred focus must not steal the native palette's Find handoff
        assert ui.eval("terminal", "document.activeElement.id")["result"] == "fq"
        assert ui.key("terminal", "q")["ok"]
        assert ui.eval("terminal", "$('fq').value")["result"] == "q"
        print("ok  native palette Find handoff keeps keyboard focus after deferred pane focus")
        assert ui.key("terminal", "escape")["ok"]
        history(ui)
        transcript_search(ui, tr_root)

        assert ui.action("newWindow", window="terminal")["ok"]
        wid = max(t["id"] for t in ui.action("l1State")["l1"]["terms"])
        old_number = window_number(ui, wid)
        target = f"terminal:{wid}"
        ui.wait_for(target, "Boolean(window.term && term.isRestored() && tabs.length)")
        old_banner = banner(ui, target)
        assert old_banner["pane"]["wid"] == wid and old_banner["pane"]["windowNumber"] == old_number, old_banner
        hold(ui, target)
        palette(ui, target, "fix-auth", "ws:", mod="command")
        wait(lambda: pending(ui, wid) == 1, "extra window's held action")
        assert ui.action("close", window=target)["ok"]
        wait(lambda: all(t["id"] != wid for t in ui.action("l1State")["l1"]["terms"]), "extra window closing")
        assert pending(ui, wid) == 0, "closed window left an action queued for its reused id"
        assert ui.action("newWindow", window="terminal")["ok"]
        assert max(t["id"] for t in ui.action("l1State")["l1"]["terms"]) == wid
        ui.wait_for(target, "Boolean(window.term && term.isRestored() && tabs.length)")
        time.sleep(0.3)
        assert tabs(ui, target) == 1, "closed window's queued action replayed in its replacement"
        print("ok  closing a window discards its held action before the id is reused")

        # A workspace chosen in an extra window changes its tabs (even if unrestored yet), leaving the main Basement alone.
        main_ws = ui.eval("terminal", "curWs")["result"]
        hold(ui, target)
        palette(ui, target, "fix-auth", "ws:")
        wait(lambda: pending(ui, wid) == 1, "extra window's plain-Return workspace jump held")
        (ui.home / "app-support" / f"terminals-{wid}.json").write_text(json.dumps({"tabs": [], "cur": 0}))
        assert ui.eval(target, "(post({cmd: 'ready'}), true)")["ok"]
        wait(lambda: pending(ui, wid) == 0, "extra window's held workspace jump flushed")
        ui.wait_for(target, "curWs.endsWith('/fix-auth')")
        assert ui.eval("terminal", "curWs")["result"] == main_ws
        print("ok  native palette workspace jump stays in its extra window (and queues if unrestored)")

        assert ui.action("floor", to="center")["ok"]
        assert not ui.state()["windows"]["terminal"]["visible"]
        before = tabs(ui, target)
        for modifier in ("command", "option"):
            old_panes = ui.eval(target, "paneOf(cur).length")["result"]
            palette(ui, target, "fix-auth", "ws:", mod=modifier)
            ui.wait_for(target, "curWs.endsWith('/fix-auth')")
            if modifier == "option":
                ui.wait_for(target, f"paneOf(cur).length === {old_panes + 1}")
            assert not ui.state()["windows"]["terminal"]["visible"], "modified palette action brought up the main Basement"
        assert tabs(ui, target) == before + 1, "Cmd-Return should open exactly one new set"
        print("ok  Cmd/Option-Return workspace actions present their extra window")
        notification_route(ui, wid, old_banner)
        settings_look(ui, target, ghostty_home)
        sidebar_states(ui)
        selection_like_drag(ui, ghostty_home)
        for surface in ("terminal", target):
            result = ui.eval(surface, "(window.__uitestErrors || []).concat(window.__uitestConsoleErrors || [])")
            assert result["ok"] and result["result"] == [], (surface, result)


if __name__ == "__main__":
    main()
