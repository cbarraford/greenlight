"""End-to-end: several Greenlight Center (L1) windows, each with its own projects, in a real --uitest app (macOS only).

Proves, against the real WKWebView dashboards and the app's own window bookkeeping:
  1. Two more L1 windows opened with different projects each show only their own workspaces, while the main one shows all.
  2. Open projects in one L1 window (the dialog the app opens, clicked through) changes that window alone; the main
     window's pick changes only the main one (its Basement, terminal window 0, keeps a pick of its own).
  3. Open projects > New window opens another L1 window with the ticked projects, leaving the one it came from as it was.
  4. File > New Window (⌘N) in an L1 window opens another L1 window with that window's projects (All stays All, never
     the main window's pick); in a terminal, a terminal. In a view the main window detached, File > Open Projects… opens
     there and ⌘N makes a full-size L1 window; in a terminal it waits for the palette to close. New windows stay on screen.
  5. Each window's title and Chief scope follow its projects; after a relaunch every L1 window comes back with its
     projects, and one left on a monitor that's gone is put back on a screen.
  6. Its close button forgets it, and its Basement with it.
  7. Its chat pane is the main window's (issue 455): the pane's edge, the header's style, voice and pop-out knobs, its own
     chat toggle and pop-out window.
  Each Center window has floors of its own (issue 450): an L1's floor bar, ⌘⇧T, ⌘⇧G, Decision Queue b, Chief [console:], voice stage and
  palette go down to a Basement of its own, made on its projects in its place, and up again to it; the main window's floors never move.
  Terminal windows too, the main window's Basement included: each has its own projects (Show projects in one changes no
  other window, the main one's pick changes none of them) and gets them back after a relaunch. The Command Palette's
  project items (⌘J) pick for the window it opened over, never another; over Settings or the popped-out chat, for the main
  window's floor that's up, as ⌘N from Settings copies it. UITEST_FULLSCREEN=1 also checks Chief's scope in a full-screen
  Center (opt in: it takes over the display's Spaces).
"""
import contextlib
import json
import re
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import uitest

# What the page's own filter lets through; null until its first snapshot (projectsLoaded can come first: the trees fetch
# may beat the stream's first frame, which builds the Basement's payload too), so an empty board isn't read as an answer.
SHOWN = "ui.snap ? JSON.stringify(arr(ui.snap.pucks).filter(inView).map(p => p.name).sort()) : null"
CELLS = "JSON.stringify([...document.querySelectorAll('#main .cell')].map(e => e.dataset.name).sort())"  # what it drew


def wait(pred, timeout=15.0, what="condition"):
    deadline, last = time.time() + timeout, None
    while time.time() < deadline:
        last = pred()
        if last:
            return last
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}")


def l1(ui):
    r = ui.action("l1State")
    assert r["ok"], r
    return r["l1"]


def shown(ui, target):
    """The workspaces one window shows, by the page's filter and by its drawn hexes, once they agree."""
    def both():
        a, b = ui.eval(target, SHOWN), ui.eval(target, CELLS)
        if a.get("ok") and b.get("ok") and a["result"] and a["result"] == b["result"]:
            return a["result"]
        return None
    return json.loads(wait(both, what=f"{target} to draw its workspaces"))


def other(state, wid):
    return next(o for o in state["others"] if o["id"] == wid)


def pick(ui, target, ids, here=True):
    """Open projects in `target` (its title-bar chip; here=False: ⌘⇧N, on New window), tick exactly `ids`, submit."""
    r = ui.action("openProjects", window=target, here=here)
    assert r["ok"], r
    wait(lambda: ui.eval(target, "Boolean(document.querySelector('#pp form'))").get("result"), what=f"Open projects in {target}")
    want = json.dumps(sorted(ids))
    js = ("(() => { const want = new Set(" + want + "), boxes = [...document.querySelectorAll('#pp .tile input')];"
          " for (const b of boxes) if (b.checked !== want.has(b.value)) b.click();"
          " const on = boxes.filter(b => b.checked).map(b => b.value).sort();"
          " document.querySelector('#pp button.pri').click(); return on; })()")
    r = ui.eval(target, js)
    assert r["ok"] and r["result"] == sorted(ids), r


def term_pick(ui, target, ids):
    """Show projects in a terminal window (its title), tick exactly `ids`, This window."""
    ui.wait_for(target, "Boolean(window.term)", timeout=15)
    assert ui.eval(target, "(pickProjects(true), true)")["ok"]
    ui.wait_for(target, "!$('dlg').hidden && Boolean(document.querySelector('#dlg .tile input'))", timeout=5)
    js = ("(() => { const want = new Set(" + json.dumps(sorted(ids)) + "), boxes = [...document.querySelectorAll('#dlg .tile input')];"
          " for (const b of boxes) if (b.value !== '*' && b.checked !== want.has(b.value)) b.click();"
          " const on = boxes.filter(b => b.checked).map(b => b.value).sort();"
          " document.querySelector('#dlg button.pri').click(); return on; })()")
    r = ui.eval(target, js)
    assert r["ok"] and r["result"] == sorted(ids), r


def terms(ui):
    return {t["id"]: t["only"] for t in l1(ui)["terms"]}


def term_only(ui, target):
    r = ui.eval(target, "ONLY")  # not ok while its page is still loading: compares unequal, so wait() keeps polling
    return r["result"] if r.get("ok") else r


def on_screen(frame, screens):
    x, y, w, h = frame
    return any(sx <= x + 60 and x <= sx + sw - 60 and sy <= y + h - 12 and y + h <= sy + sh + 1 for sx, sy, sw, sh in screens)


def full_screen_scope(ui, up, down):
    """Full screen keeps the Center visible under its Basement: Chief's scope still goes by the floor that's up (upstairs), not visibility."""
    assert ui.action("fullScreen", window="dashboard")["ok"]
    try:
        wait(lambda: ui.state()["windows"]["dashboard"]["fullScreen"], timeout=10, what="Center full screen")
    except AssertionError as err:
        print(f"skip full-screen Chief scope: macOS didn't enter full screen (a locked screen or no GUI session): {err}")  # UNPROVEN
        return
    try:
        time.sleep(1.5)  # the Space's animation
        if not ui.state()["windows"]["dashboard"]["fullScreen"]:  # a locked screen lets it in for a moment, then throws it out
            print("skip full-screen Chief scope: macOS left full screen at once (a locked screen?)")  # UNPROVEN
            return
        assert ui.action("floor", to="basement")["ok"]
        w = ui.state()["windows"]
        assert w["dashboard"]["fullScreen"] and w["dashboard"]["visible"] and w["terminal"]["visible"], w
        assert l1(ui)["main"]["scope"] == down, ("full screen: Chief's scope kept the Center's under its Basement", l1(ui)["main"])
        assert ui.action("floor", to="center")["ok"] and l1(ui)["main"]["scope"] == up, l1(ui)["main"]
        print("ok  full-screen Center: Chief's scope follows the floor that's up, not which window is visible")
    finally:
        assert ui.action("floor", to="center")["ok"]
        if ui.state()["windows"]["dashboard"]["fullScreen"]:
            assert ui.action("fullScreen", window="dashboard")["ok"]
            wait(lambda: not ui.state()["windows"]["dashboard"]["fullScreen"], timeout=10, what="Center out of full screen")
            time.sleep(1.5)


def floors_seen(ui):
    """Which floor of each Greenlight Center window is in front: (Center, Basement) for each L1 by its id, (upstairs, Center, Basement) for the main one."""
    st, s = l1(ui), ui.state()
    return {"main": (s["upstairs"], s["windows"]["dashboard"]["visible"], s["windows"]["terminal"]["visible"]),
            **{o["id"]: (o["visible"], o["basementVisible"]) for o in st["others"]}}


def settle(ui, want, what):
    wait(lambda: floors_seen(ui) == want, what=what)


def own_floors(ui, a, b):
    """Issue 450: each Greenlight Center window has floors of its own. With the main window's Basement on a pick of its own (Auth),
    L1 a (Auth) and L1 b (Metrics) each go down by a real click on its floor bar to a Basement of its own, made on its projects,
    which takes its place (it steps aside; no other window shows or hides), and come up again to themselves, after a workspace jump
    downstairs too. ⌘⇧T and ⌘⇧G in either floor of one switch that window's floors alone. The main Center is closed."""
    term_pick(ui, "terminal", ["pauth"])
    wait(lambda: terms(ui)[0] == ["pauth"], what="the main Basement's own pick")
    assert ui.action("close", window="dashboard")["ok"]
    wait(lambda: not ui.state()["windows"]["dashboard"]["visible"], what="main Center hidden")
    for wid, only, ws in ((a, ["pauth"], "fix-auth"), (b, ["pmetrics"], "add-metrics")):
        target, base, path = f"l1:{wid}", f"l1:{wid}:basement", str(ui.root / "worktrees" / ws)
        was = floors_seen(ui)
        assert was[wid] == (True, False) and was["main"][1:] == (False, False), was
        for jump in (False, True):
            assert ui.action("press", steps=[f"click:Floors#2@{target}"])["ok"]
            settle(ui, {**was, wid: (False, True)}, f"L1 {wid} down to its own Basement, in its place, no other window moved")
            wait(lambda: ui.state()["pendingFloor"] == [], what="its page has the floor it was asked for")
            tid = other(l1(ui), wid)["basement"]
            assert tid not in (None, 0) and terms(ui)[tid] == only, (wid, tid, terms(ui))
            wait(lambda base=base, only=only: term_only(ui, base) == only, what=f"L1 {wid}'s Basement page on its projects")
            ui.wait_for(base, "Boolean(window.term) && !document.body.classList.contains('noside')", timeout=15)  # the Basement, not the Pipe
            if jump:
                ev = ui.eval(base, f"(term.ws({json.dumps(path)}, {{}}), 1)")
                assert ev.get("result") == 1, ev
                ui.wait_for(base, f"term.focusInfo().path === {json.dumps(path)}", timeout=15)
            assert ui.action("press", steps=[f"click:Floors#1@{base}"])["ok"]
            settle(ui, was, f"up again to L1 {wid}, no other window moved")
        for step, down in ((f"toggle@{target}", True), (f"toggle@{base}", False), (f"toggle@{target}", True), (f"up@{base}", False)):
            assert ui.action("press", steps=[step])["ok"]
            settle(ui, {**was, wid: (not down, down)}, f"{step}: L1 {wid}'s own floors")
        assert terms(ui)[0] == ["pauth"] and term_only(ui, "terminal") == ["pauth"], "an L1's trip changed the main Basement's pick"
    assert other(l1(ui), a)["basement"] != other(l1(ui), b)["basement"], "two L1s share a Basement"
    assert ui.action("paletteProject", window="terminal")["ok"] and terms(ui)[0] is None  # the main Basement back on All
    print(f"ok  L1 {a} (Auth) and L1 {b} (Metrics) each go down to a Basement of their own on their projects and up to themselves, by the"
          " floor bar, ⌘⇧T and ⌘⇧G; the main window's floors and its Basement's pick (Auth) never move (issue 450)")


MENU = {"T": "Basement (Terminal)", "G": "Up to Greenlight Center"}  # the Window menu's ⌘⇧T and ⌘⇧G


def keyboard_floors(ui, a):
    """⌘⇧T / ⌘⇧G in L1 a's floors switch that window's alone (⌘⇧G in its Center keeps it up: the main Center never comes over
    it); in the main window's, the main ones. First as Window menu clicks with each window as if key (--uitest never makes
    one key), the palette over L1 a's floors too; then, when macOS lets the app be active, as the keyboard sends them:
    NSApp.sendEvent to the real key window, then the main menu. Run it last before the relaunch, which makes the app an
    inactive one again."""
    def by_menu(win, key):
        r = ui.action("menuItem", text=MENU[key], window=win)
        assert r["ok"] and r["enabled"], (win, key, r)

    def by_keys(win, key):
        r = ui.action("activate", window=win)
        assert r["ok"] and r["key"], (win, r)
        assert ui.action("keyEquivalent", key=key)["ok"]

    def walk(send, how):
        assert ui.action("floor", to="center")["ok"]
        wait(lambda: floors_seen(ui)["main"] == (True, True, False) and floors_seen(ui)[a] == (True, False), what=f"the main Center and L1 {a} up")
        was = floors_seen(ui)
        for win, key, want in ((f"l1:{a}", "T", {**was, a: (False, True)}), (f"l1:{a}:basement", "T", was),
                               (f"l1:{a}", "T", {**was, a: (False, True)}), (f"l1:{a}:basement", "G", was),
                               ("dashboard", "T", {**was, "main": (False, False, True)}), ("terminal", "G", was)):  # G, not T: the main Basement's ⌘⇧T hides it
            send(win, key)
            settle(ui, want, f"{how} ⌘⇧{key} with {win} key: its own floors, no other window moved")
        assert ui.action("close", window="dashboard")["ok"]  # so the main Center coming up over L1 a would show
        closed = wait(lambda: (f := floors_seen(ui))["main"][1:] == (False, False) and f, what="the main Center closed")
        send(f"l1:{a}", "G")
        time.sleep(1)  # the main Center's show() or ride would land in that time
        assert floors_seen(ui) == closed, (f"{how} ⌘⇧G in L1 {a}'s Center brought another floor up", floors_seen(ui), closed)
        assert ui.action("floor", to="center")["ok"]  # the main Center back, as the steps after expect
        wait(lambda: floors_seen(ui) == was, what="the main Center back up")

    walk(by_menu, "Window menu:")
    was = floors_seen(ui)
    for win, button, key, want in ((f"l1:{a}", None, "T", {**was, a: (False, True)}), (f"l1:{a}:basement", "#jump", "G", was)):
        open_palette(ui, win, button)  # the palette panel is the key window
        by_menu("palette", key)
        settle(ui, want, f"Window › {MENU[key]} with the palette over {win} key: that window's floors")
        if ui.action("paletteState")["visible"]:
            assert ui.key("palette", "escape")["ok"]
        wait(lambda: not ui.action("paletteState")["visible"], what="the palette closed")
    print(f"ok  Window › Basement (⌘⇧T) and Up to Greenlight Center (⌘⇧G): in L1 {a}'s Center and Basement, and the palette over"
          " either, its own floors (⌘⇧G in its Center keeps it up); in the main ones the main floors")
    r = ui.action("activate", window=f"l1:{a}")
    assert r["ok"], r
    if not (r["active"] and r["key"]):
        print(f"skip ⌘⇧T/⌘⇧G from the keyboard: macOS didn't make the app active (a locked screen?): {r}")  # UNPROVEN
        return
    walk(by_keys, "keyboard:")
    print(f"ok  ⌘⇧T / ⌘⇧G from the keyboard (the app active, each window key in turn): L1 {a}'s and the main window's own floors")


def palette_center_fresh_l1(ui):
    """The palette's Go to Greenlight Center over a second Center that has never been down (no Basement yet), the main Center
    closed: it stays up, and the main Center stays closed (issue 450)."""
    assert ui.action("floor", to="center")["ok"]
    wait(lambda: floors_seen(ui)["main"] == (True, True, False), what="the main Center up")
    f = ui.action("newL1", only=["pmetrics"])["id"]
    ui.wait_for(f"l1:{f}", "Boolean(document.querySelector('#bar .seg'))", timeout=15)  # its page drew its top bar
    assert ui.action("close", window="dashboard")["ok"]
    was = wait(lambda: (s := floors_seen(ui))["main"][1:] == (False, False) and s[f] == (True, False) and s, what="the main Center closed, the new L1 up")
    palette_jump(ui, f"l1:{f}", None, "action", "Greenlight Center", "appAct:goCenter")
    time.sleep(1)  # the main Center's show() would land in that time
    assert floors_seen(ui) == was, ("the palette's Go to Greenlight Center over a fresh L1 moved another floor", floors_seen(ui), was)
    assert other(l1(ui), f)["basement"] is None, "Go to Greenlight Center made its Basement"
    assert ui.action("close", window=f"l1:{f}")["ok"]
    assert ui.action("floor", to="center")["ok"]
    wait(lambda: floors_seen(ui)["main"] == (True, True, False), what="the main Center back up")
    print("ok  the palette's Go to Greenlight Center over a second Center never down keeps it up; the main Center stays closed")


def queue_to_basement(ui, a):
    """The Decision Queue's b on a waiting agent, by real clicks and keys: down to its own tmux session (the puck's resume, not
    a new tab) in the Basement of the Center it was pressed in, and up again to that Center: a second Center window (the main
    one closed), then the main one."""
    ws = str(ui.root / "worktrees" / "fix-auth")
    fake = ui.root / "fake-agent" / "claude"  # a binary named claude: the board lists its session as the agent's (test_uitest.py)
    fake.parent.mkdir(exist_ok=True)
    subprocess.run(["xcrun", "clang", "-x", "c", "-", "-o", str(fake)], input="#include <unistd.h>\nint main(void){for(;;)pause();}\n",
                   text=True, check=True, capture_output=True)
    ui._seed_pane("mc-uitest-dq", ws, "✳ Claude", "  ❯ 1. Proceed\\n    2. Hold\\n", wait_for="❯ 1.", exe=str(fake))
    resume = f"(p => p?.agent?.state === 'waiting' && p.resume?.session === 'mc-uitest-dq')(ui.snap?.pucks.find(p => p.path === {json.dumps(ws)}))"
    for t in ("dashboard", f"l1:{a}"):
        ui.wait_for(t, resume, timeout=40)
    assert ui.action("pushTrees")["ok"]
    for t in ("terminal", f"l1:{a}:basement"):
        ui.wait_for(t, "trees.some(w => (w.agentSessions || []).includes('mc-uitest-dq'))", timeout=20)

    def down_and_up(target, back):
        base = "terminal" if target == "dashboard" else f"{target}:basement"  # its own Basement (issue 450)
        ui.wait_for(target, "Boolean(document.querySelector('.dqbtn'))", timeout=20)
        assert ui.native_click(target, ".dqbtn")["ok"]
        ui.wait_for(target, "ui.dq.open", timeout=10)
        cur = ui.eval(target, "dqCur(dqItems())?.path")["result"]
        assert cur == ws, (target, cur, ui.eval(target, "dqItems().map(i => i.key)"))
        on_ws = f"tabs.filter(t => t.ws === {json.dumps(ws)}).length"
        had = ui.eval(base, f"window.tabs ? [{on_ws}, tabs.some(t => paneOf(t).some(p => p.session === 'mc-uitest-dq'))] : [0, false]")["result"]
        assert ui.key(target, "b")["ok"]
        key = "main" if target == "dashboard" else int(target[3:])
        wait(lambda: floors_seen(ui)[key][-2:] == (False, True), what=f"{target}: its Basement in its place")  # one floor in front
        ui.wait_for(base, f"term.focusInfo().path === {json.dumps(ws)} && cur.focus.session === 'mc-uitest-dq'", timeout=15)
        n = ui.eval(base, "tabs.filter(t => paneOf(t).some(p => p.session === 'mc-uitest-dq')).length")["result"]
        assert n == 1, f"b opened {n} tabs on the agent's session, not its one"
        assert ui.eval(base, on_ws)["result"] == had[0] + (0 if had[1] else 1), "b opened a tab beside the agent's"  # own_floors left a shell on it
        assert ui.action("floorBar", window=base, to="greenlight")["ok"]
        wait(lambda: back(ui.state()), what=f"{target}: up again to the Center b was pressed in")

    def on_a(s):
        o = other(l1(ui), a)
        return o["visible"] and not o["basementVisible"] and not s["windows"]["terminal"]["visible"] and not s["windows"]["dashboard"]["visible"]

    down_and_up(f"l1:{a}", on_a)
    assert ui.action("floor", to="center")["ok"]
    wait(lambda: (s := ui.state())["upstairs"] and not s["riding"] and s["windows"]["dashboard"]["visible"], what="the ride up landed")
    def on_main(s):  # landed: `upstairs` flips mid-ride, and a way down from L1 a mid-ride would race the ride's end
        return s["upstairs"] and not s["riding"] and s["windows"]["dashboard"]["visible"] and not s["windows"]["terminal"]["visible"]
    down_and_up("dashboard", on_main)
    both_centers_up(ui, a, down_and_up, on_main)
    runway_chat(ui, a)
    l1_ways_down(ui, a, ws, on_a)
    subprocess.run(["tmux", "-L", ui.tmux_socket, "kill-session", "-t", "mc-uitest-dq"], capture_output=True)
    for t in ("dashboard", f"l1:{a}"):  # the board settles before the next step reads it
        ui.wait_for(t, f"ui.snap?.pucks.find(p => p.path === {json.dumps(ws)})?.agent?.state !== 'waiting'", timeout=40)
    print("ok  the Decision Queue's b attaches the agent's own session, and up returns to the Center it came from (second, then main)")


def composer_keys(ui, target, keys):
    """The keys to `target`'s own composer, by a real click. `keys`: who has its keys."""
    for left in (2, 1, 0):  # a click as the page redraws can lose the keys to it (keysAway's async blur: #382)
        assert ui.action("press", steps=[f"click:AppKitTextField@{target}"])["ok"]
        try:
            wait(lambda: keys() == "text", what=f"{target}'s composer has the keys", timeout=3)
            break
        except AssertionError:
            if not left:
                raise


def chief_console(ui, target, keys):
    """Typed in `target`'s own composer (a real click, keys, Return); the stub Chief answers [console: mc-uitest-dq]. `keys`: who has its keys."""
    composer_keys(ui, target, keys)
    r = ui.action("press", steps=[f"key:{c}@{target}" for c in "uitest-l1-console where now"] + [f"key:return@{target}"])
    assert r["ok"], r


def open_palette(ui, target, button=None):
    """⌘J over `target`: a real click on its `button` (a Basement's Jump), or with none (a Center: no palette button since
    New task went, PR 488) the Window menu's Command Palette… (⌘J) with `target` as the key window."""
    if button:
        assert ui.native_click(target, button)["ok"]
    else:
        r = ui.action("menuItem", text="Command Palette…", window=target)
        assert r["ok"] and r["enabled"], (target, r)
    wait(lambda: ui.action("paletteState")["visible"], what=f"⌘J over {target}")


def palette_jump(ui, target, button, scope, text, hit, command=False):
    """⌘J over `target` (`open_palette`: by its `button`, or None for ⌘J's menu item), Tab to `scope`, `text` typed, Return
    (⌘ with `command`) on the `hit`."""
    open_palette(ui, target, button)
    palette_pick(ui, scope, text, hit, command)


def palette_pick(ui, scope, text, hit, command=False):
    """In the open palette: Tab to `scope`, `text` typed, Return (⌘ with `command`) on the `hit`."""
    for _ in range(6):  # Tab steps all → tab → ws → transcript → host → action
        if ui.action("paletteState")["scope"] == scope:
            break
        result = ui.key("palette", "tab")
        assert result["ok"], (result, ui.action("paletteState"))
    assert ui.action("paletteState")["scope"] == scope, ui.action("paletteState")
    # Scope cycling (through transcript) can swap the TextField placeholder; retry paletteText if SwiftUI drops input mid-update.
    def typed():
        st = ui.action("paletteState")
        if st["query"] == text:
            return True
        if st["query"]:
            ui.key("palette", "escape")
            return False
        if not ui.action("paletteText", text=text)["ok"]:
            return False
        return ui.action("paletteState")["query"] == text
    wait(typed, what=f"the palette's input ({text!r})")
    try:
        wait(lambda: ui.action("paletteState")["selected"].startswith(hit), what=f"the palette's {hit} hit")
    except AssertionError as err:
        raise AssertionError(f"{err} (state={ui.action('paletteState')})") from err
    assert uitest.rpc(ui.socket_path, {"cmd": "nativeKey", "target": "palette", "key": "return", "command": command})["ok"]


def both_centers_up(ui, a, down_and_up, on_main):
    """The main Center left on screen beside L1 a, their floors never mix (issue 450): L1 a's trip down to its own Basement leaves
    the main window's floors as they were, and while it's on, the main Center's own b, Chief and floor bar go down to the main Basement
    and up again to the main Center, never touching L1 a's; up from L1 a's Basement lands on L1 a; another window's palette goes up to
    the main Center, never to L1 a."""
    base = f"l1:{a}:basement"

    def from_a():
        was = floors_seen(ui)
        assert ui.action("floorBar", window=f"l1:{a}", to="basement")["ok"]
        settle(ui, {**was, a: (False, True)}, "down from L1 a to its own Basement, the main window's floors as they were")

    def a_down():
        assert floors_seen(ui)[a] == (False, True), ("the main window's trip moved L1 a's floors", floors_seen(ui))

    from_a()
    down_and_up("dashboard", on_main)  # L1 a still down in its own Basement
    a_down()
    was = floors_seen(ui)
    assert ui.action("floorBar", window=base, to="greenlight")["ok"]
    settle(ui, {**was, a: (True, False)}, "up again to L1 a, the main Center as it was")
    assert on_main(ui.state()), "L1 a's floors moved the main window's"
    from_a()  # the main Chief's [console:], typed in the main composer while L1 a's trip is on
    chief_console(ui, "dashboard", lambda: ui.state()["keys"])
    wait(lambda: not ui.state()["windows"]["dashboard"]["visible"], what="the main Chief's [console:]: the main Center steps aside")
    ui.wait_for("terminal", "cur.focus.session === 'mc-uitest-dq'", timeout=20)
    a_down()
    assert ui.action("floorBar", window="terminal", to="greenlight")["ok"]
    wait(lambda: on_main(ui.state()), what="up after the main Chief's [console:]: the main Center, not L1 a")
    a_down()
    metrics = str(ui.root / "worktrees" / "add-metrics")  # the main Center's floor bar while L1 a's trip is on: its ringed workspace's tab
    assert ui.eval("terminal", f"(term.ws({json.dumps(metrics)}, {{}}), 1)")["result"] == 1  # a tab there to follow (followDown opens none)
    ui.wait_for("terminal", f"term.focusInfo().path === {json.dumps(metrics)}", timeout=15)
    assert ui.eval("terminal", "term.follow(" + json.dumps(str(ui.root / "worktrees" / "fix-auth")) + ")")["result"] is True  # off it again
    assert ui.eval("dashboard", f"mc.ringPath({json.dumps(metrics)})")["result"] is True
    assert ui.action("floorBar", window="dashboard", to="basement")["ok"]
    wait(lambda: not ui.state()["windows"]["dashboard"]["visible"], what="the main floor bar: the main Center steps aside")
    ui.wait_for("terminal", f"term.focusInfo().path === {json.dumps(metrics)}", timeout=15)
    a_down()
    assert ui.action("floorBar", window="terminal", to="greenlight")["ok"]
    wait(lambda: on_main(ui.state()), what="up after the main floor bar: the main Center, not L1 a")
    a_down()
    wait(lambda: ui.state().get("standbyReady") is True, what="warm standby terminal WKWebView ready", timeout=20)
    claims_before = ui.state().get("standbyClaims", 0)
    assert ui.action("newWindow", window="terminal")["ok"]
    assert ui.state().get("standbyClaims", 0) == claims_before + 1, "New window claimed the warm standby terminal WKWebView"
    wid = max(t["id"] for t in ui.action("l1State")["l1"]["terms"])
    tw = f"terminal:{wid}"
    ui.wait_for(tw, "Boolean(window.term && term.isRestored())", timeout=20)
    wait(lambda: ui.state().get("standbyReady") is True, what="replacement standby terminal WKWebView warmed in background", timeout=20)
    assert ui.action("floorBar", window=tw, to="basement")["ok"]  # a New window opens on the Pipe: its sidebar holds the Jump button
    # The sidebar drops noside before it slides into view. A native click needs Jump at its final coordinates.
    ui.wait_for(tw, "!document.body.classList.contains('noside') && !document.body.classList.contains('sliding')")
    palette_jump(ui, tw, "#jump", "action", "Greenlight Center", "appAct:goCenter")
    wait(lambda: on_main(ui.state()), what="up from the extra Basement window: the main Center, not L1 a")
    assert ui.action("close", window=tw)["ok"]
    assert ui.action("floorBar", window="dashboard", to="pipe")["ok"]
    wait(lambda: ui.state()["windows"]["terminal"]["visible"] and not ui.state()["windows"]["dashboard"]["visible"], what="main Center to Pipe")
    ui.wait_for("terminal", "document.body.classList.contains('noside')")
    assert ui.action("floorBar", window="terminal", to="greenlight")["ok"]
    wait(lambda: on_main(ui.state()), what="up from Pipe to main Center")
    palette_jump(ui, "dashboard", None, "action", "Basement (Terminal)", "appAct:goBasement")
    wait(lambda: ui.state()["windows"]["terminal"]["visible"] and not ui.state()["windows"]["dashboard"]["visible"], what="palette goBasement over main Center")
    ui.wait_for("terminal", "!document.body.classList.contains('noside')", timeout=15)
    assert ui.action("floorBar", window="terminal", to="greenlight")["ok"]
    wait(lambda: on_main(ui.state()), what="up after palette goBasement over main Center")
    # Runway is the main Center's window on your goals: the floor bar follows its page both ways, and a floor below goes up to either
    at = lambda f: wait(lambda: l1(ui)["main"]["floor"] == f and on_main(ui.state()), what=f"the main window's floor bar on {f}")
    assert ui.action("floorBar", window="dashboard", to="runway")["ok"]
    at("runway"); assert ui.eval("dashboard", "Boolean(document.querySelector('.rwy h1'))")["result"] is True
    assert ui.action("floorBar", window="dashboard", to="basement")["ok"]
    wait(lambda: ui.state()["windows"]["terminal"]["visible"] and not ui.state()["windows"]["dashboard"]["visible"], what="down from Runway")
    assert ui.action("floorBar", window="terminal", to="runway")["ok"]
    at("runway")
    assert ui.action("floorBar", window="dashboard", to="basement")["ok"]
    wait(lambda: ui.state()["windows"]["terminal"]["visible"] and not ui.state()["windows"]["dashboard"]["visible"], what="down from Runway again")
    assert ui.action("floorBar", window="terminal", to="greenlight")["ok"]
    at("greenlight")
    for back in ("palette", "up"):  # "Go to Greenlight Center" and ⌘⇧G name Center: they leave Runway, never just raise its window
        palette_jump(ui, "dashboard", None, "action", "Runway", "appAct:goRunway")
        at("runway")
        if back == "palette":
            palette_jump(ui, "dashboard", None, "action", "Greenlight Center", "appAct:goCenter")
        else:
            assert ui.action("press", steps=["up"])["ok"]
        at("greenlight")
    palette_jump(ui, "dashboard", None, "action", "Runway", "appAct:goRunway")
    at("runway")
    assert ui.eval("dashboard", "(toView('list'), 1)")["result"] == 1  # the page moves off Runway on its own (Show in Center): the bar follows
    at("greenlight")
    assert ui.eval("dashboard", "(toView('overview'), 1)")["result"] == 1
    a_down()
    assert ui.action("floorBar", window=base, to="greenlight")["ok"]
    wait(lambda: floors_seen(ui)[a] == (True, False) and on_main(ui.state()), what="up again to L1 a at last, the main Center as it was")
    print("ok  with both Centers up, L1 a's trip leaves the main window's floors be, and the main Center's b, Chief and floor bar go down to the main"
          " Basement and up to the main Center, leaving L1 a's Basement be; another window's palette goes up to it, and palette Go to Basement opens the sidebar")


def runway_chat(ui, a):
    """On Runway, in each Center: a real click hides that window's chat and another brings it back, and its composer takes what's typed
    and sends it to its own Chief; the other window's chat and draft are left alone. Its floor bar goes to Runway and back."""
    seen = lambda who: l1(ui)["main"] if who == "main" else other(l1(ui), a)
    keys = lambda who: ui.state()["keys"] if who == "main" else seen(who)["keys"]
    for who, target in (("main", "dashboard"), ("a", f"l1:{a}")):
        twin = "a" if who == "main" else "main"
        assert seen(who)["draft"] == "", seen(who)["draft"]
        was = (seen(twin)["draft"], seen(twin)["chat"]["hidden"])
        assert ui.action("floorBar", window=target, to="runway")["ok"]
        ui.wait_for(target, "Boolean(document.querySelector('.rwy h1')?.offsetWidth)", timeout=10)
        if not seen(who)["chat"]["hidden"]:
            assert ui.native_click(target, "#bar [aria-label='Hide the chat']")["ok"]
        wait(lambda: seen(who)["chat"]["hidden"], what=f"{target}'s chat hidden")
        time.sleep(0.35)  # past the app's 0.3 s ⌘⇧C dedupe
        assert ui.native_click(target, "#bar [aria-label^='Show the chat']")["ok"]
        wait(lambda: not seen(who)["chat"]["hidden"], what=f"{target}'s chat back")
        assert ui.action("press", steps=[f"keys@{target}"])["ok"]  # the page has the keys: the click has to move them
        composer_keys(ui, target, lambda: keys(who))
        assert ui.action("press", steps=[f"key:{c}@{target}" for c in "Tidy up"])["ok"]
        wait(lambda: seen(who)["draft"] == "Tidy up", what=f"{target}'s composer holds 'Tidy up', not {seen(who)['draft']!r}")
        assert (seen(twin)["draft"], seen(twin)["chat"]["hidden"]) == was, "the other window's chat is left alone"
        assert ui.action("press", steps=[f"key:return@{target}"])["ok"]  # sent: the composer is empty again for the steps after this one
        wait(lambda: seen(who)["draft"] == "" and seen(who)["chat"]["lastMsg"].startswith("Stub Chief reply"), what=f"{target}'s Chief answers")
        assert ui.action("floorBar", window=target, to="greenlight")["ok"]
        ui.wait_for(target, "!document.querySelector('.rwy')", timeout=10)
    print("ok  on Runway each Center's chat hides, comes back and sends to its own Chief, and the other window's is left alone")


def l1_ways_down(ui, a, ws, on_a):
    """A second Center's other ways down, each by its own entry (its composer's keys, a real click, real palette keys), with the main
    Center closed: its Chief's [console: …], its voice stage's Open in the Basement, and the palette over it (a workspace jump by Return and
    ⌘Return, and Go to Basement) go down to its own Basement (issue 450), and up again lands on that window, never the main one."""
    assert ui.action("close", window="dashboard")["ok"]
    wait(lambda: not ui.state()["windows"]["dashboard"]["visible"], what="the main Center to close")
    target, base, at_ws = f"l1:{a}", f"l1:{a}:basement", f"term.focusInfo().path === {json.dumps(ws)}"

    def via(what, go, focus):
        go()
        wait(lambda: floors_seen(ui)[a] == (False, True) and not ui.state()["windows"]["terminal"]["visible"], what=f"{what}: its own Basement")
        ui.wait_for(base, focus, timeout=20)
        assert ui.action("floorBar", window=base, to="greenlight")["ok"]
        wait(lambda: on_a(ui.state()), what=f"{what}: up again to L1 {a}, not the main Center")

    via("its Chief's [console:], typed in its composer", lambda: chief_console(ui, target, lambda: other(l1(ui), a)["keys"]),
        "cur.focus.session === 'mc-uitest-dq'")

    link = "a.wsa[href^='greenlight-basement:']"  # the idle board's row action (stage.html wsActs): fix-auth needs you

    def stage():
        assert ui.action("voiceDemo", window=target, to="stage", board=True)["ok"]
        ui.wait_for(f"{target}:stage", f"Boolean(document.querySelector({json.dumps(link)}))", timeout=20)
        assert ui.native_click(f"{target}:stage", link)["ok"]
    try:
        via("its voice stage's Open in the Basement", stage, at_ws)
    finally:
        assert ui.action("voiceDemo", window=target, to="off")["ok"]

    def jump(scope, text, hit, command=False):
        return lambda: palette_jump(ui, target, None, scope, text, hit, command)
    via("the palette's Return over it", jump("ws", "fix-auth", "ws:"), at_ws)
    via("the palette's ⌘Return over it", jump("ws", "fix-auth", "ws:", command=True), at_ws)
    via("the palette's Go to Basement over it", jump("action", "Basement (Terminal)", "appAct:goBasement"), "Boolean(window.term)")

    # the main Chief's [console:] lands while you're down from L1 a (a walk-through's next step, a voice turn): the main Basement, L1 a's left be
    assert ui.action("floorBar", window=target, to="basement")["ok"]
    wait(lambda: floors_seen(ui)[a] == (False, True), what="down from L1 a")
    assert ui.action("sendChat", text="uitest-l1-console where now")["ok"]  # the main Center is closed: no composer to type in
    wait(lambda: ui.state()["windows"]["terminal"]["visible"], what="the main Chief's [console:]: the main Basement")
    ui.wait_for("terminal", "cur.focus.session === 'mc-uitest-dq'", timeout=20)
    assert floors_seen(ui)[a] == (False, True), ("the main Chief's [console:] moved L1 a's floors", floors_seen(ui))
    assert ui.action("floorBar", window="terminal", to="greenlight")["ok"]
    wait(lambda: (s := ui.state())["upstairs"] and not s["riding"] and s["windows"]["dashboard"]["visible"], what="the main Center back up")
    assert floors_seen(ui)[a] == (False, True), ("the main window's way up moved L1 a's floors", floors_seen(ui))
    assert ui.action("floorBar", window=base, to="greenlight")["ok"]
    wait(lambda: floors_seen(ui)[a] == (True, False), what="up again to L1 a")
    print(f"ok  L1 {a}'s Chief [console:], voice stage link and palette (Return, ⌘Return, Go to Basement) go down to its own Basement and come"
          " back up to it; the main Chief's [console:] on its trip goes to the main Basement, leaving L1 a's be")


def palette_tabs_over(ui, win):
    """⌘J (the Window menu's Command Palette…) over `win`: the Basement tab items it lists."""
    r = ui.action("menuItem", text="Command Palette…", window=win)
    assert r["ok"] and r["enabled"], r
    wait(lambda: ui.action("paletteState")["visible"], what=f"⌘J over {win}")
    return wait(lambda: sorted(i for i in ui.action("paletteState")["items"] if i.startswith("tab:")) or None, what=f"tab items over {win}")


def palette_over_chat(ui, a, was):
    """The palette over L1 a's popped-out chat is L1 a's (issue 450): its own Basement's tabs, and Go to Basement / Go to
    Greenlight Center switch its floors, never the main window's. `was`: the floors with L1 a up."""
    mine = palette_tabs_over(ui, f"l1:{a}")
    assert ui.action("paletteState")["termWindow"] == f"l1:{a}:basement", ui.action("paletteState")
    assert ui.key("palette", "escape")["ok"]
    wait(lambda: not ui.action("paletteState")["visible"], what="the palette closed")
    assert palette_tabs_over(ui, f"l1:{a}:chat") == mine, "the palette over L1's chat lists another Basement's tabs"
    assert ui.action("paletteState")["termWindow"] == f"l1:{a}:basement", ("the palette over L1's chat is bound to another Basement", ui.action("paletteState"))
    palette_pick(ui, "action", "Basement (Terminal)", "appAct:goBasement")  # over its chat: down to its own Basement
    settle(ui, {**was, a: (False, True)}, f"the palette's Go to Basement over L1 {a}'s chat: its own Basement")
    palette_tabs_over(ui, f"l1:{a}:chat")
    palette_pick(ui, "action", "Basement (Terminal)", "appAct:goBasement")  # L1 down: it stays down, the main Basement stays hidden
    time.sleep(1)  # the main Basement's ride would land in that time
    assert floors_seen(ui) == {**was, a: (False, True)}, ("Go to Basement over L1's chat, L1 down, moved another floor", floors_seen(ui))
    palette_tabs_over(ui, f"l1:{a}:chat")
    palette_pick(ui, "action", "Greenlight Center", "appAct:goCenter")
    settle(ui, was, f"the palette's Go to Greenlight Center over L1 {a}'s chat: up to L1 {a}")


def _clear_button_pixels(shot, capture):
    """Crop the footer's Clear button, anchored at the right edge right of Context, from a window PNG."""
    data = shot.read_bytes()
    assert data.startswith(b"\x89PNG")
    width, height = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    assert width >= 320 and height >= 60, (width, height)
    scale_x, scale_y = width / capture["width"], height / capture["height"]
    assert abs(scale_x - scale_y) < 0.01, (width, height, capture)
    crop_h, crop_w = round(30 * scale_y), round(100 * scale_x)
    crop = shot.with_name(f"{shot.stem}-clear.png")
    subprocess.run(["sips", "-c", str(crop_h), str(crop_w),
                    "--cropOffset", str(height - crop_h), str(width - crop_w),
                    str(shot), "--out", str(crop)], check=True, capture_output=True)
    return crop.read_bytes()


def _capture_clear_hover(ui, a, shots, prefix, chats, check_contrast=False):
    """Capture rest and hover screenshots of L1 a's chat footer and prove Clear's pixels change on hover."""
    assert ui.action("previewChatHover", window=f"l1:{a}", on=False)["ok"]
    time.sleep(0.4)  # SwiftUI repaints its footer after an appearance or mode change
    if check_contrast and os.environ.get("UITEST_REQUIRE_CONTRAST") == "1":
        assert chats()[1]["increaseContrast"] and chats()[1]["reduceTransparency"], (
            "macOS accessibility settings changed before the native footer capture", prefix, chats()[1])
    contrast = "-contrast" if check_contrast and chats()[1]["increaseContrast"] else ""
    shot = shots / f"{prefix}{contrast}.png"
    rest = ui.screenshot(shot, window=f"l1:{a}")
    assert rest["ok"] and shot.read_bytes().startswith(b"\x89PNG"), shot
    rest_pixels = _clear_button_pixels(shot, rest)
    hover = shots / f"{prefix}{contrast}-hover.png"
    hover_pixels = rest_pixels
    for _ in range(3):  # a background Mac window can lose its preview hint before the frame is captured
        assert ui.action("previewChatHover", window=f"l1:{a}", on=True)["ok"]
        preview = ui.screenshot(hover, window=f"l1:{a}")
        assert preview["ok"] and hover.read_bytes().startswith(b"\x89PNG"), hover
        hover_pixels = _clear_button_pixels(hover, preview)
        if hover_pixels != rest_pixels:
            break
    assert hover.read_bytes() != shot.read_bytes(), f"{prefix}: the hovered chat window rendered the same pixels as at rest"
    assert hover_pixels != rest_pixels, f"{prefix}: Clear rendered the same pixels as at rest"
    assert ui.action("previewChatHover", window=f"l1:{a}", on=False)["ok"]


def _assert_footer_order(who, c):
    """Assert footer has model, Context, and Clear (rightmost), fitting with no overlap."""
    assert c["footerControls"] == 3, ("model, Context and Clear in the footer", who, c)
    assert c["footerFits"], ("footer controls fit without clipping or overlap", who, c)
    frames = c["footerFrames"]
    assert len(frames) == 3 and frames[0][0] < frames[1][0] < frames[2][0], ("model < Context < Clear", who, frames)
    clear_right = frames[2][0] + frames[2][2]
    assert c["chatWidth"] - clear_right <= 18, ("Clear sits at the right edge of the footer", who, c["chatWidth"], frames)


def _assert_footer_actions(ui, a, chats, label):
    """Real AppKit clicks on Context (~-2) and Clear (~-1) in L1 a's footer."""
    main_before, mine_before = chats()
    assert ui.action("press", steps=[f"click:ChatView~-2@l1:{a}"])["ok"]  # real AppKit click on Context, left of Clear
    wait(lambda: chats()[1]["ctxOpen"], what=f"{label}: Context button (~-2) opens its popover")
    assert chats()[1]["chatEpoch"] == mine_before["chatEpoch"], f"{label}: clicking Context cleared the chat"
    assert ui.action("press", steps=[f"click:ChatView~-2@l1:{a}"])["ok"]
    wait(lambda: not chats()[1]["ctxOpen"], what=f"{label}: Context popover closes")
    assert ui.action("press", steps=[f"click:ChatView~-1@l1:{a}"])["ok"]  # real AppKit click on Clear, right of Context
    wait(lambda: chats()[1]["chatEpoch"] == mine_before["chatEpoch"] + 1 and chats()[1]["resetComplete"],
         what=f"{label}: Clear (~-1) in L1's footer clears its context and starts a new session")
    assert chats()[0]["chatEpoch"] == main_before["chatEpoch"] and not chats()[0]["resetComplete"], (
        f"{label}: Clear in L1's footer cleared the main chat too")


def chat_pane(ui, a, shots):
    """Issue 455 / #604 / #633: L1 a's chat pane matches main's, its shared footer puts Clear right of Context across
    typed and live views in Default and Phosphor, and header knobs, chat toggle and pop-out work by real clicks."""
    def chats():
        st = l1(ui)
        return st["main"]["chat"], other(st, a)["chat"]

    def knob(back):
        return f"click:ChatView~{chats()[1]['headerKnobs'] - back}@l1:{a}"

    main, mine = chats()
    if os.environ.get("UITEST_REQUIRE_CONTRAST") == "1":
        assert mine["increaseContrast"], "macOS Increase Contrast was not enabled for the chat footer capture"
        assert mine["reduceTransparency"], "macOS Reduce Transparency was not enabled for the contrast capture"
    for who, c in (("main", main), (f"l1:{a}", mine)):
        assert c["inPane"] and not c["paneHidden"] and not c["out"] and c["edgeWidth"] == 1, (who, c)
        assert c["paneWidth"] >= 320 and c["chatWidth"] == c["paneWidth"], ("the chat fills its pane, no wider", who, c)
        _assert_footer_order(who, c)
    assert mine["headerKnobs"] == main["headerKnobs"] >= 4, ("style, voice and pop-out in L1's header too", main, mine)
    knobs = mine["headerKnobs"]
    print(f"ok  L1 {a}'s chat pane matches the main one's: 1px edge, chat {mine['chatWidth']}pt in a {mine['paneWidth']}pt pane, {knobs} header controls")
    _assert_footer_actions(ui, a, chats, "typed chat")
    for mode in ("light", "dark"):
        assert ui.action("setAppearance", mode=mode)["ok"]
        _capture_clear_hover(ui, a, shots, f"l1-chat-footer-{mode}", chats, check_contrast=True)
    typed_default_frames = chats()[1]["footerFrames"]

    # Phosphor look (typed chat): rest + hover, then live voice view sharing the exact same footer
    base_look = chats()[1]["look"]
    assert ui.action("press", steps=[knob(3)])["ok"]
    wait(lambda: chats()[1]["look"] != base_look and chats()[0]["look"] == chats()[1]["look"], what="switch to Phosphor look")
    _capture_clear_hover(ui, a, shots, "l1-chat-footer-phosphor", chats)
    _assert_footer_order(f"l1:{a}:phosphor", chats()[1])
    typed_phosphor_frames = chats()[1]["footerFrames"]

    # Live voice view (#633): keeps StageQuickBar above the exact same shared footer in Phosphor and Default
    assert ui.action("voiceDemo", window=f"l1:{a}", to="stage")["ok"]
    try:
        wait(lambda: chats()[1]["voiceOn"], what="L1 a switched into live voice stage preview")
        time.sleep(0.3)
        live_phosphor = chats()[1]
        _assert_footer_order(f"l1:{a}:live-phosphor", live_phosphor)
        assert live_phosphor["footerFrames"] == typed_phosphor_frames, (
            "live voice Phosphor footer drifted from typed chat", live_phosphor["footerFrames"], typed_phosphor_frames)
        _capture_clear_hover(ui, a, shots, "l1-live-footer-phosphor", chats)

        assert ui.action("press", steps=[knob(3)])["ok"]
        wait(lambda: chats()[1]["look"] == base_look and chats()[0]["look"] == base_look, what="switch back to Default look in live view")
        time.sleep(0.3)
        live_default = chats()[1]
        _assert_footer_order(f"l1:{a}:live-default", live_default)
        assert live_default["footerFrames"] == typed_default_frames, (
            "live voice Default footer drifted from typed chat", live_default["footerFrames"], typed_default_frames)
        _assert_footer_actions(ui, a, chats, "live voice view")
        for mode in ("light", "dark"):
            assert ui.action("setAppearance", mode=mode)["ok"]
            _capture_clear_hover(ui, a, shots, f"l1-live-footer-{mode}", chats, check_contrast=True)
    finally:
        assert ui.action("voiceDemo", window=f"l1:{a}", to="off")["ok"]
        wait(lambda: not chats()[1]["voiceOn"], what="L1 a restored to typed chat")
        if chats()[1]["look"] != base_look:
            assert ui.action("press", steps=[knob(3)])["ok"]
            wait(lambda: chats()[1]["look"] == base_look, what="restored Default look")
        assert ui.action("previewChatHover", window=f"l1:{a}", on=False)["ok"]
        assert ui.action("setAppearance", mode="system")["ok"]
    print(f"ok  L1 {a}'s shared footer (model, Context, Clear) matches across typed and live views in Default (light/dark) and Phosphor")

    caps = chats()[1]["captions"]
    for want in (not caps, caps):  # the main chat's captions knob: every window's voice follows (each window's Voice keeps its own copy)
        assert ui.action("voiceCaptions")["ok"]
        wait(lambda want=want: chats()[0]["captions"] == chats()[1]["captions"] == want, what=f"captions {want} in both windows")
    print(f"ok  voice settings changed in the main chat reach L1 {a}'s voice")

    # the pop-out knob: its own window; closing that window docks it back in L1, never in the main one
    assert ui.action("press", steps=[knob(1)])["ok"]
    wait(lambda: chats()[1]["out"] and chats()[1]["chatInWindow"] and chats()[1]["windowVisible"] and chats()[1]["paneHidden"], what="L1's chat in its own window")
    assert not chats()[0]["out"] and chats()[0]["inPane"], ("the main chat popped out too", chats()[0])
    r = ui.screenshot(shots / "l1-chat-out.png", window=f"l1:{a}:chat")
    assert r["ok"], r
    was = floors_seen(ui)
    for key, down in (("T", True), ("T", False), ("T", True), ("G", False)):  # ⌘⇧T / ⌘⇧G in its popped-out chat: L1's own floors (issue 450)
        r = ui.action("menuItem", text=MENU[key], window=f"l1:{a}:chat")
        assert r["ok"] and r["enabled"], r
        settle(ui, {**was, a: (not down, down)}, f"⌘⇧{key} in L1 {a}'s chat window: its own floors")
    palette_over_chat(ui, a, was)
    print(f"ok  ⌘⇧T / ⌘⇧G and the palette over L1 {a}'s popped-out chat: its own Basement's tabs, its own floors")
    assert ui.action("openProjects", window=f"l1:{a}:chat", here=False)["ok"]  # ⌘⇧N from its popped-out chat: L1's own dialog
    wait(lambda: ui.eval(f"l1:{a}", "Boolean(document.querySelector('#pp form'))").get("result"), what=f"Open projects in L1 {a} from its chat window")
    assert not ui.eval("dashboard", "Boolean(document.querySelector('#pp form'))").get("result"), "the main window opened the dialog"
    assert ui.eval(f"l1:{a}", "([...document.querySelectorAll('#pp button')].find(b => b.textContent === 'Cancel').click(), true)")["ok"]
    assert ui.action("close", window=f"l1:{a}:chat")["ok"]
    wait(lambda: not chats()[1]["out"] and chats()[1]["inPane"] and not chats()[1]["paneHidden"] and not chats()[1]["windowVisible"], what="L1's chat docked back")
    main, mine = chats()
    assert mine["chatWidth"] == mine["paneWidth"] >= 320 and mine["edgeWidth"] == 1 and main["inPane"] and not main["out"], (main, mine)
    print(f"ok  L1 {a}'s pop-out knob gives its chat its own window; closing it docks it back in L1 {a}")

    # the page's chat toggle (a real click): this window's chat hides and comes back; the main one's stays
    toggle = 'button[aria-label^="Hide the chat"], button[aria-label^="Show the chat"]'
    for hide in (True, False):
        time.sleep(0.35)  # past the app's 0.3 s ⌘⇧C dedupe (the menu and the page may both catch one press)
        r = ui.native_click(f"l1:{a}", toggle)
        assert r["ok"], r
        wait(lambda hide=hide: chats()[1]["hidden"] == hide and chats()[1]["paneHidden"] == hide, what=f"L1 {a}'s chat {'hidden' if hide else 'back'}")
        ui.wait_for(f"l1:{a}", f"ui.chat.open === {json.dumps(not hide)}")
        assert not chats()[0]["hidden"] and not chats()[0]["paneHidden"], ("the main window's chat followed L1's toggle", chats()[0])
        if hide:
            r = ui.screenshot(shots / "l1-chat-hidden.png", window=f"l1:{a}")
            assert r["ok"], r
    print(f"ok  L1 {a}'s chat toggle hides and shows its own chat (main's stays)")


# What an earlier run of the same binary left in AppKit's domain (CI's Greenlight-ci, a cached build's Greenlight-<key>): a main window
# resized narrow and a chat divider dragged to a 229pt pane. Restoring either squeezed main's chat pane below 400pt even after --uitest's
# 1300x900 resize, giving main fewer headerKnobs than a fresh L1.
LEAKED_MAIN = ["-NSWindow Frame main", "40 90 801 760 0 0 1920 1050",
               "-NSSplitView Subview Frames chatSplit",
               '("0.000000, 0.000000, 571.000000, 728.000000, NO, NO", "572.000000, 0.000000, 229.000000, 728.000000, NO, NO")']


def main():
    if sys.platform != "darwin":
        print("skip test_uitest_l1.py (macOS only)")
        return
    env_bin = os.environ.get("UITEST_BINARY", "").strip()
    binary = Path(env_bin) if env_bin and Path(env_bin).is_file() and os.access(env_bin, os.X_OK) else uitest.build_test_binary()
    shots = Path(os.environ.get("UITEST_SHOT_DIR") or tempfile.mkdtemp(prefix="gl-uitest-l1-"))
    shots.mkdir(parents=True, exist_ok=True)
    with uitest.UITestSession(fixture="projects", binary=binary, keep_defaults=True, args=[*LEAKED_MAIN, "-rideTime", "<real>0.15</real>"]) as ui:
        wait(lambda: l1(ui)["projectsLoaded"], what="the projects list")
        m = l1(ui)["main"]
        assert m["chat"]["paneWidth"] >= 400, ("the main window took an earlier run's frame or divider", m)
        print(f"ok  the main window ignores the frame and chat divider an earlier run left: a {m['chat']['paneWidth']}pt chat pane")
        assert ui.action("floor", to="center")["ok"]
        both = ["add-metrics", "fix-auth"]
        assert shown(ui, "dashboard") == both
        print("ok  main Greenlight Center shows every project:", both)

        # 1. two more L1 windows, one project each
        a = ui.action("newL1", only=["pauth"])["id"]
        b = ui.action("newL1", only=["pmetrics"])["id"]
        assert a != b
        assert shown(ui, f"l1:{a}") == ["fix-auth"] and shown(ui, f"l1:{b}") == ["add-metrics"]
        assert shown(ui, "dashboard") == both, "opening L1 windows changed the main one"
        st = l1(ui)
        assert other(st, a)["chip"] == "Auth" and other(st, b)["chip"] == "Metrics" and st["main"]["chip"] == "All projects", st

        own_floors(ui, a, b)  # leaves the main Center closed
        queue_to_basement(ui, a)  # leaves the main Center up
        assert other(st, a)["title"].endswith("· Auth") and other(st, b)["title"].endswith("· Metrics"), st
        assert other(st, a)["scope"] and other(st, b)["scope"] and other(st, a)["scope"] != other(st, b)["scope"], "each Chief has its own scope"
        for t, name in (("dashboard", "l1-main.png"), (f"l1:{a}", "l1-auth.png"), (f"l1:{b}", "l1-metrics.png")):
            r = ui.screenshot(shots / name, window=t)
            assert r["ok"] and (shots / name).read_bytes().startswith(b"\x89PNG") and r["bytes"] > 2000, r
        print(f"ok  L1 windows {a} (Auth) and {b} (Metrics) each show only their project; titles {other(st, a)['title']!r}, {other(st, b)['title']!r}")
        chat_pane(ui, a, shots)

        # 2. Open projects in one window changes only it; the main window's pick changes only the main one
        pick(ui, f"l1:{b}", ["pauth", "pmetrics"])
        wait(lambda: other(l1(ui), b)["only"] == ["pauth", "pmetrics"], what="window b's new pick")
        assert shown(ui, f"l1:{b}") == both and shown(ui, f"l1:{a}") == ["fix-auth"] and shown(ui, "dashboard") == both
        assert l1(ui)["main"]["only"] is None
        pick(ui, "dashboard", ["pmetrics"])
        wait(lambda: l1(ui)["main"]["only"] == ["pmetrics"], what="the main window's pick")
        assert shown(ui, "dashboard") == ["add-metrics"] and shown(ui, f"l1:{a}") == ["fix-auth"] and shown(ui, f"l1:{b}") == both
        st = l1(ui)
        assert st["main"]["title"].endswith("· Metrics"), st["main"]
        print("ok  Open projects in one L1 window leaves the others alone (main: Metrics, a: Auth, b: Auth + Metrics)")

        # 3. Open projects > New window: another L1 window with the ticked projects
        before = {o["id"] for o in l1(ui)["others"]}
        pick(ui, f"l1:{a}", ["pmetrics"], here=False)
        c = wait(lambda: ({o["id"] for o in l1(ui)["others"]} - before) or None, what="Open projects' New window").pop()
        assert other(l1(ui), c)["only"] == ["pmetrics"] and other(l1(ui), a)["only"] == ["pauth"]
        assert shown(ui, f"l1:{c}") == ["add-metrics"] and shown(ui, f"l1:{a}") == ["fix-auth"]
        print(f"ok  Open projects > New window from L1 {a} opened L1 {c} (Metrics); {a} still Auth")

        # 4. ⌘N in an L1 window: another L1 window with its projects; in a terminal, a terminal window
        r = ui.action("newWindow", window=f"l1:{a}")
        assert r["ok"] and len(r["newL1"]) == 1 and r["newTerminals"] == 0, r
        d = r["newL1"][0]
        assert other(r["l1"], d)["only"] == ["pauth"] and shown(ui, f"l1:{d}") == ["fix-auth"]
        r = ui.action("newWindow", window="dashboard")
        assert r["ok"] and len(r["newL1"]) == 1 and r["newTerminals"] == 0, r
        e = r["newL1"][0]
        assert other(r["l1"], e)["only"] == ["pmetrics"], "⌘N in the main window copies its projects"
        term_pick(ui, "terminal", ["pauth"])  # the main window's Basement: a pick of its own, apart from its Center's (Metrics)
        wait(lambda: terms(ui)[0] == ["pauth"], what="the main window's Basement's own pick")
        assert l1(ui)["main"]["only"] == ["pmetrics"] and shown(ui, "dashboard") == ["add-metrics"], "the Basement's pick changed its Center"
        up = l1(ui)["main"]["scope"]
        assert ui.action("floor", to="basement")["ok"]
        down = l1(ui)["main"]["scope"]
        assert ui.action("floor", to="center")["ok"]
        assert up and down and up != down and l1(ui)["main"]["scope"] == up, ("Chief's scope follows the main window's floor that's up", up, down)
        if os.environ.get("UITEST_FULLSCREEN"):  # opt in, as test_uitest.py's: it takes over the display's Spaces
            full_screen_scope(ui, up, down)
        assert ui.action("paletteProject", window="terminal")["ok"]  # ⌘J's All projects in the Basement: Chief keeps the Center's scope (its conversation is keyed on having one)
        assert terms(ui)[0] is None, terms(ui)
        assert ui.action("floor", to="basement")["ok"]
        assert l1(ui)["main"]["scope"] == up, ("a ride to a Basement on All dropped Chief's scope", l1(ui)["main"])
        assert ui.action("floor", to="center")["ok"]
        assert ui.action("paletteProject", window="terminal", id="pauth")["ok"] and terms(ui)[0] == ["pauth"], terms(ui)
        before = set(terms(ui))
        r = ui.action("newWindow", window="terminal")
        assert r["ok"] and r["newL1"] == [] and r["newTerminals"] == 1, r
        t = (set(terms(ui)) - before).pop()
        print(f"ok  ⌘N in L1 {a} opened L1 {d} (Auth), in the main one L1 {e} (Metrics), in a terminal a terminal window")
        extra = [d, e]

        # 4a. every terminal window's projects are its own, the main window's Basement's too: Show projects in one changes no other window
        assert terms(ui)[t] == ["pauth"], "⌘N in the main window's Basement copies its projects"
        term_pick(ui, f"terminal:{t}", ["pmetrics"])
        wait(lambda: terms(ui)[t] == ["pmetrics"], what=f"terminal {t}'s own pick")
        assert term_only(ui, f"terminal:{t}") == ["pmetrics"]
        assert l1(ui)["main"]["only"] == ["pmetrics"] and terms(ui)[0] == ["pauth"], l1(ui)
        assert term_only(ui, "terminal") == ["pauth"], "the main window's Basement followed another terminal window"
        assert shown(ui, "dashboard") == ["add-metrics"]
        pick(ui, "dashboard", ["pauth"])
        wait(lambda: l1(ui)["main"]["only"] == ["pauth"], what="the main window's pick")
        assert terms(ui)[t] == ["pmetrics"], ("a terminal window followed the main one", terms(ui))
        pick(ui, "dashboard", ["pmetrics"])
        wait(lambda: l1(ui)["main"]["only"] == ["pmetrics"], what="the main window's pick, back")
        assert shown(ui, "dashboard") == ["add-metrics"]
        assert terms(ui)[0] == ["pauth"] and term_only(ui, "terminal") == ["pauth"], "the main window's Basement followed its Center"
        assert terms(ui)[t] == ["pmetrics"] and term_only(ui, f"terminal:{t}") == ["pmetrics"], "a terminal window followed the main one"
        r = ui.action("newWindow", window=f"terminal:{t}")
        assert r["ok"] and r["newTerminals"] == 1, r
        t2 = max(terms(ui))
        assert terms(ui)[t2] == ["pmetrics"], "⌘N in a terminal window copies its projects, not its Basement's"
        print(f"ok  the main Center (Metrics), its Basement (Auth) and terminal windows {t}, {t2} (Metrics) each keep their own projects")

        # 4f. the Command Palette's project items (⌘J) pick for the window it opened over, never another
        def pal(target, only):  # ⌘J over `target`, then its first project's item (None: All projects)
            r = ui.action("paletteProject", window=target, **({"id": only[0]} if only else {}))
            assert r["ok"], r

        def windows():
            st = l1(ui)
            return {"main": st["main"]["only"], **{f"l1:{o['id']}": o["only"] for o in st["others"]}, **{f"terminal:{k}": v for k, v in terms(ui).items()}}
        for target, key, to in ((f"l1:{a}", f"l1:{a}", "pmetrics"), (f"terminal:{t}", f"terminal:{t}", None),
                                (f"l1:{a}:basement", f"terminal:{other(l1(ui), a)['basement']}", "pmetrics"),  # an L1's own Basement (issue 450)
                                ("terminal", "terminal:0", "pmetrics"), ("dashboard", "main", "pauth")):
            was = windows()
            pal(target, [to] if to else None)
            want = {**was, key: [to] if to else None}
            assert windows() == want, (target, windows(), want)
            if target.startswith("terminal") or target.endswith(":basement"):
                wait(lambda target=target, to=to: term_only(ui, target) == ([to] if to else None), what=f"{target}'s page to show the palette's pick")
            pal(target, was[key])
            assert windows() == was, (target, windows(), was)
        assert ui.action("openSettings")["ok"]  # Settings has no pick of its own: the main window's floor that's up
        for floor, key in (("basement", "terminal:0"), ("center", "main")):
            assert ui.action("floor", to=floor)["ok"]
            was = windows()
            assert was["main"] != was["terminal:0"], was  # the floors differ: a pick routed to the wrong one shows
            pal("settings", ["pmetrics"] if was[key] != ["pmetrics"] else ["pauth"])
            got = windows()
            assert {k for k in got if got[k] != was[k]} == {key}, (floor, got, was)
            pal("settings", was[key])
            assert windows() == was, (floor, windows(), was)
            before = set(terms(ui))  # ⌘N from Settings: a terminal window with the projects of the floor that's up
            r = ui.action("newWindow", window="settings")
            assert r["ok"] and r["newL1"] == [] and r["newTerminals"] == 1, r
            n = (set(terms(ui)) - before).pop()
            assert terms(ui)[n] == was[key], (floor, terms(ui), was)
        ui.action("closeSettings")
        assert ui.action("popChat", out=True)["ok"]  # popped out, the chat serves both floors: ⌘J over it picks for the floor that's up
        try:
            for floor, key in (("basement", "terminal:0"), ("center", "main")):
                assert ui.action("floor", to=floor)["ok"]
                was = windows()
                assert was["main"] and was["terminal:0"], was  # both narrowed: All, unlike both, shows a misrouted pick
                pal("chat", None)
                got = windows()
                assert {k for k in got if got[k] != was[k]} == {key}, ("⌘J over the popped-out chat", floor, got, was)
                pal("chat", was[key])
                assert windows() == was, (floor, windows(), was)
        finally:
            assert ui.action("popChat", out=False)["ok"]
        assert ui.action("floor", to="basement")["ok"]  # the Center itself, while its Basement is the floor that's up: still the Center's
        was = windows()
        pal("dashboard", None if was["main"] else ["pmetrics"])  # All, unlike both floors (Metrics, Auth): a misrouted pick shows
        got = windows()
        assert {k for k in got if got[k] != was[k]} == {"main"}, ("⌘J over Center changed another window", got, was)
        pal("dashboard", was["main"])
        assert ui.action("floor", to="center")["ok"] and windows() == was, (windows(), was)
        assert shown(ui, f"l1:{a}") == ["fix-auth"] and shown(ui, "dashboard") == ["add-metrics"]
        print("ok  ⌘J's project items change only the window the palette opened over (an L1, a terminal window, the Basement, Center;"
              " over Settings or the popped-out chat, the main window's floor that's up); ⌘N from Settings copies the floor that's up")

        # 4b. an L1 window on All projects: ⌘N keeps All, not the main window's pick (Metrics)
        f = ui.action("newL1", only=None)["id"]
        assert other(l1(ui), f)["only"] is None and shown(ui, f"l1:{f}") == both
        r = ui.action("newWindow", window=f"l1:{f}")
        assert r["ok"] and len(r["newL1"]) == 1 and other(r["l1"], r["newL1"][0])["only"] is None, r
        extra += [f, r["newL1"][0]]
        print(f"ok  ⌘N in L1 {f} (All projects) opened another on All projects, not the main window's Metrics")

        # 4g. Issue #603: Jump (⌘J) lists and matches only the window's selected projects (everything when All)
        def pal_check(target, expect_in, expect_out, missing_ws=None, missing_goal=None, wait_tabs=False):
            open_palette(ui, target)
            try:
                if wait_tabs:
                    wait(lambda: any(i.startswith("tab:") for i in ui.action("paletteState")["items"]),
                         what=f"tab snapshot over {target}")
                st = ui.action("paletteState")
                ws_and_tabs = [i for i in st["items"] if i.startswith(("ws:", "tab:"))]
                for want in expect_in:
                    assert any(want in i for i in ws_and_tabs), (target, want, ws_and_tabs)
                for nope in expect_out:
                    assert not any(nope in i for i in ws_and_tabs), (target, nope, ws_and_tabs)
                for query, forbid_all in ((missing_ws, False), (missing_goal, True)):
                    if not query:
                        continue
                    wait(lambda q=query: ui.action("paletteText", text=q)["ok"], what=f"palette input over {target}")
                    wait(lambda q=query: ui.action("paletteState")["query"] == q, what=f"query '{query}'")
                    ranked = ui.action("paletteState")["ranked"]
                    if forbid_all:
                        assert ranked == [], (target, query, ranked)
                    else:
                        assert not any(i.startswith(("ws:", "tab:", "termAct:", "savedCmd:")) for i in ranked), (target, query, ranked)
                    assert ui.key("palette", "escape")["ok"]
                    wait(lambda: ui.action("paletteState")["query"] == "", what="clear query")
            finally:
                if ui.action("paletteState")["query"]:
                    ui.key("palette", "escape")
                    wait(lambda: ui.action("paletteState")["query"] == "", what=f"clear query over {target}")
                if ui.action("paletteState")["visible"]:
                    assert ui.key("palette", "escape")["ok"]
                    wait(lambda: not ui.action("paletteState")["visible"], what=f"close palette over {target}")

        # Open both an Auth tab and a Metrics tab in the Auth-filtered main Basement so cross-project tabs are proven filtered
        metrics_ws = ui.eval("dashboard", "ui.snap.pucks.find(p => p.name === 'add-metrics').path")["result"]
        auth_ws = ui.eval("dashboard", "ui.snap.pucks.find(p => p.name === 'fix-auth').path")["result"]
        assert metrics_ws and auth_ws, (metrics_ws, auth_ws)
        assert ui.eval("terminal", f"(openWs({json.dumps(metrics_ws)}), openWs({json.dumps(auth_ws)}), true)")["result"] is True
        ui.wait_for("terminal", f"tabs.some(t => t.ws === {json.dumps(metrics_ws)}) && tabs.some(t => t.ws === {json.dumps(auth_ws)})")
        auth_tab = "tab:" + ui.eval("terminal", f"String(tabs.find(t => t.ws === {json.dumps(auth_ws)}).key)")["result"]
        metrics_tab = "tab:" + ui.eval("terminal", f"String(tabs.find(t => t.ws === {json.dumps(metrics_ws)}).key)")["result"]
        pal_check(f"l1:{a}", ["fix-auth"], ["add-metrics"], missing_ws="add-metrics", missing_goal="prometheus")
        pal_check("dashboard", ["add-metrics", metrics_tab], ["fix-auth", auth_tab], missing_ws="fix-auth", missing_goal="oauth", wait_tabs=True)
        pal_check("terminal", ["fix-auth", auth_tab], ["add-metrics", metrics_tab], missing_ws="add-metrics", missing_goal="prometheus", wait_tabs=True)
        # The Auth-filtered Basement on an active Metrics tab: its name matches no tab action (Diff, Split right, New tab)
        assert ui.eval("terminal", f"(openWs({json.dumps(metrics_ws)}), curWs === {json.dumps(metrics_ws)})")["result"] is True
        pal_check("terminal", ["fix-auth", auth_tab], ["add-metrics", metrics_tab], missing_ws="add-metrics", wait_tabs=True)
        pal_check(f"terminal:{t}", ["add-metrics"], ["fix-auth"], missing_ws="fix-auth", missing_goal="oauth")
        pal_check(f"l1:{f}", ["fix-auth", "add-metrics"], [])
        print("ok  Jump (⌘J) lists and matches only the window's selected projects across Center, L1, and Basement (and everything on All) (#603)")

        # 4c. a view the main window gave its own window: Open Projects… opens there; ⌘N from it is a full-size L1 window
        assert ui.eval("dashboard", "(post({cmd: 'detach', view: 'agents'}), true)")["ok"]
        wait(lambda: ui.eval("view:agents", "Boolean(window.mc)").get("result"), what="the Agents view's own window")
        before = {o["id"] for o in l1(ui)["others"]}
        pick(ui, "view:agents", ["pauth"], here=False)
        g = wait(lambda: ({o["id"] for o in l1(ui)["others"]} - before) or None, what="New window from the Agents window").pop()
        assert other(l1(ui), g)["only"] == ["pauth"] and l1(ui)["main"]["only"] == ["pmetrics"]
        r = ui.action("newWindow", window="view:agents")
        assert r["ok"] and len(r["newL1"]) == 1, r
        h = other(r["l1"], r["newL1"][0])
        assert h["only"] == ["pmetrics"] and h["frame"][2] >= 480 and h["frame"][3] >= 520, h
        extra += [g, h["id"]]
        assert ui.action("close", window="view:agents")["ok"]
        print(f"ok  Open Projects… in the Agents window opened its dialog there (L1 {g}, Auth); ⌘N there made a full-size L1 {h['id']}: {h['frame']}")

        # 4d. File › Open Projects… in a terminal never opens over its palette
        ui.wait_for("terminal", "Boolean(window.term && document.querySelector('#tabs .tab'))", timeout=15)
        assert ui.eval("terminal", "(term.palette(true), !$('pal').hidden)")["result"] is True
        assert ui.action("openProjects", window="terminal", here=False)["ok"]
        time.sleep(0.5)
        assert ui.eval("terminal", "$('dlg').hidden && !$('pal').hidden")["result"] is True, "Open projects opened over the palette"
        assert ui.eval("terminal", "(term.palette(false), $('pal').hidden)")["result"] is True
        assert ui.action("openProjects", window="terminal", here=False)["ok"]
        ui.wait_for("terminal", "!$('dlg').hidden && /Open projects/.test($('dlg').textContent)", timeout=5)
        print("ok  File › Open Projects… in a terminal waits for its palette to close, then opens")

        # 4e. File › Open Projects… from Settings, Greenlight Center closed: its dialog, in its window, which comes back up
        assert ui.action("close", window="dashboard")["ok"]
        wait(lambda: not ui.state()["windows"]["dashboard"]["visible"], what="the main window to close")
        assert ui.action("openSettings")["ok"]
        assert ui.action("openProjects", window="settings", here=False)["ok"]
        ui.wait_for("dashboard", "Boolean(document.querySelector('#pp form'))", timeout=5)
        assert ui.state()["windows"]["dashboard"]["visible"], "the main window came up"
        assert ui.eval("dashboard", "([...document.querySelectorAll('#pp button')].find(b => b.textContent === 'Cancel').click(), true)")["ok"]
        ui.action("closeSettings")
        print("ok  File › Open Projects… from Settings opens Greenlight Center's dialog in its (visible) window")

        # every L1 window so far, each cascaded off another, is inside the screen
        st = l1(ui)
        def inside(f, s):
            return s[0] <= f[0] and f[0] + f[2] <= s[0] + s[2] and s[1] <= f[1] and f[1] + f[3] <= s[1] + s[3]
        for o in st["others"]:
            assert any(inside(o["frame"], s) for s in st["screens"]), (o["id"], o["frame"], st["screens"])  # each within one screen
        print(f"ok  all {len(st['others'])} L1 windows are each inside a screen {st['screens']}")

        # 5. relaunch: every L1 window back with its projects; one on an unplugged monitor back on a screen
        for wid in extra:
            assert ui.action("close", window=f"l1:{wid}")["ok"]
        palette_center_fresh_l1(ui)
        keyboard_floors(ui, a)  # last before the relaunch: it makes the app active
        st = l1(ui)
        assert sorted(o["id"] for o in st["others"]) == sorted([a, b, c]) and sorted(x["id"] for x in st["saved"]) == sorted([a, b, c]), st
        r = ui.action("setFrame", window=f"l1:{a}", x=-30000, y=-30000, width=1000, height=700)
        assert r["ok"], r
        # A narrow main window in this session is restored by THIS session's isolated session.json (not AppKit's global domain).
        # Fit the target height inside the runner's visible screen (hosted macOS VMs have a 1024x674 visible desktop).
        scr = st["screens"][0]
        want_h = min(760, scr[3] - 40)
        want_y = max(scr[1], min(90, scr[1] + scr[3] - want_h))
        want_frame = [40, want_y, 801, want_h]
        assert ui.action("setFrame", window="dashboard", x=want_frame[0], y=want_frame[1], width=want_frame[2], height=want_frame[3])["ok"]
        kept = other(l1(ui), b)["frame"]
        a_base, b_base = other(l1(ui), a)["basement"], other(l1(ui), b)["basement"]
        shells = "[...panes.values()].filter(p => !p.keep).map(p => p.session)"
        a_sessions = ui.eval(f"l1:{a}:basement", shells)["result"]
        b_sessions = ui.eval(f"l1:{b}:basement", "[...panes.values()].map(p => p.session)")["result"]
        assert b_base and b_sessions and a_sessions, (b_base, a_sessions, b_sessions)
        fix_auth = str(ui.root / "worktrees" / "fix-auth")
        assert a_base and ui.eval(f"l1:{a}:basement", f"tabs.some(t => t.ws === {json.dumps(fix_auth)})")["result"] is True
        def born(s):  # a session's id and start: the same after a relaunch only if it lived through it, not made again by name
            p = subprocess.run(["tmux", "-L", ui.tmux_socket, "display-message", "-p", "-t", "=" + s + ":", "#{session_id} #{session_created}"],
                               capture_output=True, text=True, timeout=5)
            return p.stdout.strip() if p.returncode == 0 else None
        wait(lambda: all(born(s) for s in a_sessions + b_sessions), what="both L1 Basements' shells up before the relaunch")
        was_born = {s: born(s) for s in a_sessions + b_sessions}
        print(f"    before relaunch: a's frame {other(l1(ui), a)['frame']}, screens {st['screens']}")
        # L1 c goes to Runway from the Overview it opened on; the main Center moves to List. Each has its own way back down (one store)
        assert ui.eval(f"l1:{c}", "ui.view")["result"] == "overview"
        assert ui.action("press", steps=[f"click:Floors#0@l1:{c}"])["ok"]
        ui.wait_for(f"l1:{c}", "Boolean(document.querySelector('.rwy h1'))", timeout=10)
        assert ui.native_click("dashboard", "#bar .seg button[data-view=list]")["ok"]
        ui.wait_for("dashboard", "ui.view === 'list'", timeout=10)
        for page in (f"l1:{c}", "dashboard"):  # each page saves its view a moment later (longer in a covered window)
            assert ui.eval(page, "(mc.flushState(), true)")["result"] is True
        def saved_views():
            f = ui.home / "app-support" / "dash-state.json"
            d = json.loads(f.read_text()) if f.exists() else {}
            return [d.get(k, {}).get("view") for k in (f"l1:{c}", "main")]
        wait(lambda: saved_views() == ["runway", "list"], what="both windows' views on disk before the quit")
        ui.relaunch(keep_tmux=True)  # as a real quit, the Basements' shells live on in tmux
        assert {s: born(s) for s in a_sessions + b_sessions} == was_born, "the relaunch's quit ended the L1 Basements' shells"
        wait(lambda: l1(ui)["projectsLoaded"], what="the projects list after relaunch")
        ui.wait_for(f"l1:{c}", "window.mc && Boolean(document.querySelector('.rwy h1'))", timeout=20)
        wait(lambda: other(l1(ui), c)["floor"] == "runway", what=f"L1 {c}'s floor bar on Runway: a click on the floor it shows does nothing")
        assert ui.action("press", steps=[f"click:Floors#1@l1:{c}"])["ok"]
        ui.wait_for(f"l1:{c}", "ui.view !== 'runway'", timeout=10)
        assert ui.eval(f"l1:{c}", "ui.view")["result"] == "overview", "down from Runway on the main window's List, not its own Overview"
        ui.wait_for("dashboard", "window.mc && ui.view === 'list' && Boolean(document.querySelector('#bar .seg button[data-view=list][aria-pressed=true]:not(:disabled)'))", timeout=20)
        assert ui.eval("dashboard", "(() => { const b = document.querySelector('#bar .seg button[data-view=overview]'); return Boolean(b && b.disabled && b.title === 'Widen window for Overview') })()")["result"] is True
        st = l1(ui)
        # Issue #611: relaunching the same session restores dashboard's own saved frame from isolated support/session.json
        # (fresh sessions still ignore LEAKED_MAIN and keep paneWidth >= 400, verified at line 642).
        assert st["main"]["frame"] == want_frame, ("relaunch did not restore main window's saved frame", want_frame, st["main"])
        saved_session = json.loads((ui.home / "app-support" / "session.json").read_text())
        saved_main = next(w for w in saved_session["windows"] if w["id"] == "main")
        assert [int(saved_main["frame"][k]) for k in ("x", "y", "width", "height")] == want_frame, saved_main
        # At want_frame (801pt with chat open -> #main < 560px) Overview is intentionally disabled; widen past 560px so it re-enables.
        scr = st["screens"][0]
        assert ui.action("setFrame", window="dashboard", x=scr[0], y=want_y, width=min(1280, scr[2]), height=want_h)["ok"]
        ui.wait_for("dashboard", "Boolean(document.querySelector('#bar .seg button[data-view=overview]:not(:disabled)'))", timeout=10)
        assert ui.native_click("dashboard", "#bar .seg button[data-view=overview]")["ok"]
        ui.wait_for("dashboard", "ui.view === 'overview'", timeout=10)
        print(f"ok  after relaunch L1 {c} is still on Runway, and its floor bar goes down to its own Overview while the main Center was on List")
        got = {o["id"]: o["only"] for o in st["others"]}
        assert got == {a: ["pauth"], b: ["pauth", "pmetrics"], c: ["pmetrics"]}, got
        assert st["main"]["only"] == ["pmetrics"], st["main"]
        wait(lambda: {0, t, t2} <= set(terms(ui)), what="the terminal windows back (the main Basement is built a moment after launch)")
        assert {k: v for k, v in terms(ui).items() if k in (0, t, t2)} == {0: ["pauth"], t: ["pmetrics"], t2: ["pmetrics"]}, terms(ui)
        wait(lambda: term_only(ui, f"terminal:{t}") == ["pmetrics"], what=f"terminal {t} to come back on its projects")
        wait(lambda: term_only(ui, "terminal") == ["pauth"], what="the main window's Basement to come back on its own projects")
        assert shown(ui, f"l1:{a}") == ["fix-auth"] and shown(ui, f"l1:{b}") == both and shown(ui, f"l1:{c}") == ["add-metrics"]
        fa = other(st, a)["frame"]
        assert on_screen(fa, st["screens"]), (fa, st["screens"])
        assert fa[2:] == [1000, 700] or fa[2] <= st["screens"][0][2], fa
        assert other(st, b)["frame"] == kept, (other(st, b)["frame"], kept)
        assert all(other(st, w)["visible"] for w in (a, b, c))
        print(f"ok  after relaunch L1 {a} (Auth), {b} (Auth + Metrics), {c} (Metrics) are back as they were; {a} was moved back on screen to {fa}")
        assert all(o["basement"] is None for o in st["others"]) and a_base not in terms(ui), "a relaunch made an L1's Basement before its trip down"
        assert ui.action("floorBar", window=f"l1:{a}", to="basement")["ok"]
        wait(lambda: floors_seen(ui)[a] == (False, True), what=f"L1 {a} down after the relaunch")
        assert other(l1(ui), a)["basement"] == a_base and terms(ui)[a_base] == ["pauth"], (other(l1(ui), a), terms(ui))
        ui.wait_for(f"l1:{a}:basement", f"term.isRestored() && tabs.some(t => t.ws === {json.dumps(fix_auth)})", timeout=20)
        assert ui.action("floorBar", window=f"l1:{a}:basement", to="greenlight")["ok"]
        wait(lambda: floors_seen(ui)[a] == (True, False), what=f"L1 {a} up again")
        print(f"ok  after relaunch L1 {a}'s own Basement comes back on its first trip down, the same window ({a_base}) with its tabs")

        # no page errors in any L1 window
        for t in ("dashboard", f"l1:{a}", f"l1:{b}", f"l1:{c}"):
            r = ui.eval(t, "(window.__uitestErrors || []).concat(window.__uitestConsoleErrors || [])")
            assert r["ok"] and r["result"] == [], (t, r)

        # 6. close buttons forget them. An L1's Basement's goes up to it, its shells kept; its Center's closes both floors, ending the
        # Basement's shells, even one a relaunch never made again (its saved layout's)
        def tmux_has(s):
            return subprocess.run(["tmux", "-L", ui.tmux_socket, "has-session", "-t", "=" + s], capture_output=True).returncode == 0
        assert ui.action("floorBar", window=f"l1:{a}", to="basement")["ok"]
        wait(lambda: floors_seen(ui)[a] == (False, True), what=f"L1 {a} down")
        wait(lambda: sorted(ui.eval(f"l1:{a}:basement", shells).get("result") or []) == sorted(a_sessions),
             what=f"L1 {a}'s Basement back on its shells {a_sessions}")
        assert {s: born(s) for s in a_sessions} == {s: was_born[s] for s in a_sessions}, "its tabs made their shells again"
        assert ui.action("close", window=f"l1:{a}:basement")["ok"]
        wait(lambda: floors_seen(ui)[a] == (True, False), what=f"L1 {a}'s Basement's close button: up to L1 {a}")
        time.sleep(2)  # a kill (a bridge message or a tmux process) would land in that time
        assert a_base in terms(ui), ("the red button closed L1 a's Basement", terms(ui))
        assert all(tmux_has(s) for s in a_sessions), ("its shells went", [(s, tmux_has(s)) for s in a_sessions])
        assert other(l1(ui), b)["basement"] is None, "a relaunch made L1 b's Basement before a trip down"
        assert {s: born(s) for s in b_sessions} == {s: was_born[s] for s in b_sessions}, "L1 b's layout's shells went before its close"
        for wid in (a, b, c):
            assert ui.action("close", window=f"l1:{wid}")["ok"]
        wait(lambda: not any(tmux_has(s) for s in a_sessions + b_sessions), what="the closed L1s' Basements' shells to end (made or not)")


        st = l1(ui)
        assert st["others"] == [] and st["saved"] == [], st
        wait(lambda: not any(d.get("l1") for d in l1(ui)["savedTerms"]) and a_base not in terms(ui), what="their Basements to go with them")

        print("ok  closing every extra L1 window forgets it (nothing left to reopen); zero page errors")

        # 7. Issue #664: Notifications follow each window's project selector across two windows (Main=Auth, L1=Metrics)
        project_notifications(ui)
    print(f"all L1 multi-window uitest checks passed (shots in {shots})")


def project_notifications(ui):
    """Issue #664: Two Center windows with different project selections (Main=Auth, L1=Metrics) scope banners,
    banner clicks, Decision Queue items, inbox counts, and menu bar counts; project-less pings show everywhere."""
    _drop_keys = {"ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                  "OPENROUTER_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"}
    env = {
        **{k: v for k, v in os.environ.items() if k not in _drop_keys},
        "GREENLIGHT_HOME": str(ui.home),
        "HOME": str(ui.home),
        "PATH": "/usr/bin:/bin",
        "CODEX_HOME": str(ui.home / "codex"),
        "CLAUDE_CONFIG_DIR": str(ui.home / "claude"),
        "AGY_HOME": str(ui.home / "agy"),
    }
    keys = ["uitest-p664-auth", "uitest-p664-metrics", "uitest-p664-global", "uitest-p664-closed"]

    def cli(*args):
        p = subprocess.run([sys.executable, str(ROOT / "scripts" / "greenlight.py"), *args],
                           env=env, capture_output=True, text=True, timeout=15)
        assert p.returncode == 0, (args, p.stdout, p.stderr)

    def send_ping(key, text, ws=None, kind="agent-stuck", interrupt=True):
        box = ui.home / "outbox.jsonl"
        before = box.stat().st_size if box.exists() else 0
        args = ["ping", "--key", key, "--kind", kind]
        if ws:
            args += ["--ws", ws]
        args.append(f"{text}\nOptions: Ship | Wait")
        cli(*args)
        with open(box, "rb") as f:
            f.seek(before)
            new = [json.loads(b) for b in f.read().splitlines() if b.strip()]
        assert any(e.get("key") == key for e in new), (key, new)
        if interrupt:  # what attention.py adds once other work is stuck behind it
            wait(lambda: any(q["key"] == key for q in ui.state()["inbox"]), what=f"{key} in the inbox")
            time.sleep(0.3)
            assert ui.action("lastBanner")["info"] is None, "a question notified before its host said it can't wait"
            rec = next(e["record"] for e in new if e.get("key") == key)
            with open(box, "a") as f:
                f.write(json.dumps({"ts": time.time(), "interrupt": rec, "why": "blocking", "stuck": 2}) + "\n")
        raw_out = str(next(e for e in new if e.get("key") == key).get("text") or "")
        # Core.swift strips the trailing "Options: ..." line before setting UNNotification body / lastBanner.text.
        return re.sub(r"\nOptions:[^\n]*\Z", "", raw_out)

    # Close leftover standalone terminal windows from earlier sections so only Main (Auth) and L1 (Metrics) are open,
    # and widen Main back from the narrow relaunch-frame test so hex cells render normally.
    for tid in sorted(k for k in terms(ui) if k != 0):
        ui.action("close", window=f"terminal:{tid}")
    wait(lambda: all(k == 0 for k in terms(ui)), what="extra terminal windows closed")
    assert ui.action("setFrame", window="dashboard", x=40, y=90, width=1280, height=800)["ok"]
    pick(ui, "dashboard", ["pauth"])
    wait(lambda: l1(ui)["main"]["only"] == ["pauth"], what="main window scoped to Auth")
    m_id = ui.action("newL1", only=["pmetrics"])["id"]
    wait(lambda: json.loads(ui.eval("dashboard", SHOWN).get("result") or "[]") == ["fix-auth"], what="main dashboard filtered to fix-auth")
    assert shown(ui, f"l1:{m_id}") == ["add-metrics"]
    try:
        # 1. Auth ping: banners, shows in Main (Auth) DQ only, NOT L1 (Metrics) DQ; banner click opens Main inbox
        ui.action("lastBanner", clear=True)
        sent_auth = send_ping(keys[0], "Auth p664: ship fix-auth?", ws="fix-auth")
        assert sent_auth.splitlines()[0] == "fix-auth: Auth p664: ship fix-auth?", sent_auth
        assert "Goal: Fix OAuth token refresh and merge !42" in sent_auth and "Stage:" in sent_auth, sent_auth
        b_auth = wait(lambda: (b := ui.action("lastBanner")["info"]) and b.get("text") == sent_auth and b,
                      what="Auth ping banner")
        ui.wait_for("dashboard", "JSON.stringify(dqItems()).includes('Auth p664: ship fix-auth?')", timeout=15)
        assert not ui.eval(f"l1:{m_id}", "JSON.stringify(dqItems()).includes('Auth p664: ship fix-auth?')")["result"]
        assert ui.action("bannerClick", info=b_auth)["ok"]
        wait(lambda: ui.state()["inboxOpen"] is True, what="Auth banner click opens Main inbox")
        assert ui.action("closeInbox")["ok"]

        # 2. Metrics ping: banners, shows in L1 (Metrics) DQ only, NOT Main (Auth) DQ; banner click opens L1's DQ on that ping
        ui.action("lastBanner", clear=True)
        sent_met = send_ping(keys[1], "Metrics p664: deploy add-metrics?", ws="add-metrics")
        assert sent_met.splitlines()[0] == "add-metrics: Metrics p664: deploy add-metrics?", sent_met
        assert "Goal: Add Prometheus counters for queue latency" in sent_met and "Stage:" in sent_met, sent_met
        b_met = wait(lambda: (b := ui.action("lastBanner")["info"]) and b.get("text") == sent_met and b,
                     what="Metrics ping banner")
        ui.wait_for(f"l1:{m_id}", "JSON.stringify(dqItems()).includes('Metrics p664: deploy add-metrics?')", timeout=15)
        assert not ui.eval("dashboard", "JSON.stringify(dqItems()).includes('Metrics p664: deploy add-metrics?')")["result"]
        assert ui.action("bannerClick", info=b_met)["ok"]
        qid = b_met["questionID"]
        ui.wait_for(f"l1:{m_id}", f"ui.dq.open && dqSel() === 'q:{qid}'", timeout=10)
        assert ui.state()["inboxOpen"] is False, "Metrics banner click must open L1's Decision Queue, not Main's inbox"
        ui.eval(f"l1:{m_id}", "dqClose(true)")

        # 3. Project-less ping: banners and appears in BOTH windows' Decision Queues
        ui.action("lastBanner", clear=True)
        send_ping(keys[2], "Global p664: forge outage?")
        wait(lambda: (b := ui.action("lastBanner")["info"]) and b.get("text") == "Global p664: forge outage?",
             what="project-less ping banner")
        ui.wait_for("dashboard", "JSON.stringify(dqItems()).includes('Global p664: forge outage?')", timeout=15)
        ui.wait_for(f"l1:{m_id}", "JSON.stringify(dqItems()).includes('Global p664: forge outage?')", timeout=15)

        # 4. Close the Metrics L1 window (now only Main=Auth is open): a Metrics ping posts NO banner,
        # does not raise scopedWaitingCount / appScopedWaitingCount / menuBarCount, and stays in inbox (waitingCount)
        assert ui.action("close", window=f"l1:{m_id}")["ok"]
        wait(lambda: not l1(ui)["others"], what="Metrics L1 window closed")
        before_st = ui.state()
        ui.action("lastBanner", clear=True)
        send_ping(keys[3], "Closed metrics p664: still in inbox?", ws="add-metrics", kind="keep-draft")
        wait(lambda: any(q["key"] == keys[3] and not q["answer"] for q in ui.state()["inbox"]),
             what="out-of-scope Metrics ping stays in inbox")
        time.sleep(0.5)
        after_st = ui.state()
        assert ui.action("lastBanner")["info"] is None, "out-of-scope ping must not post a banner"
        assert after_st["waitingCount"] == before_st["waitingCount"] + 1, (before_st, after_st)
        assert after_st["scopedWaitingCount"] == before_st["scopedWaitingCount"], (before_st, after_st)
        assert after_st["appScopedWaitingCount"] == before_st["appScopedWaitingCount"], (before_st, after_st)
        assert after_st["menuBarCount"] == before_st["menuBarCount"], (before_st, after_st)
        assert not ui.eval("dashboard", "JSON.stringify(dqItems()).includes('Closed metrics p664: still in inbox?')")["result"]
        print("ok  #664: two windows (Main=Auth, L1=Metrics) scope banners, click routing, Decision Queues, inbox, and menu bar counts")
    finally:
        for k in keys:
            with contextlib.suppress(AssertionError):
                cli("resolve", k, "uitest cleanup")
        if any(o["id"] == m_id for o in l1(ui)["others"]):
            ui.action("close", window=f"l1:{m_id}")
        pick(ui, "dashboard", ["*"])


if __name__ == "__main__":
    main()
