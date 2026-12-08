"""Native Command Palette actions through the real App, including an unrestored page's queue; and the Basement sidebar's
asked, parked and steward states from a real scan (light and dark shots at each sidebar width, kept out of the PR: UITEST_SHOT_DIR)."""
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
    ui.wait_for(target, "!document.body.classList.contains('noside')")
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
    """An agent's ping in that window's focused pane while you're in another app (the page has no focus), through the page's own
    ping(): the banner the app would post, as Core.notify builds its userInfo."""
    js = """(() => { const had = document.hasFocus; document.hasFocus = () => false;
      try { pinged.clear(); ping(cur.focus, "says", "uitest ping", "Says") } finally { document.hasFocus = had } return true })()"""
    before = ui.action("lastBanner")["info"]
    assert ui.eval(target, js)["result"] is True
    return wait(lambda: (b := ui.action("lastBanner")["info"]) != before and b, "the ping's banner")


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
    print("ok  a ping's banner, clicked: a reused window id opens Center; the current window's selects its pane")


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
    print("ok  Settings' accent and code font reach the main and an extra Basement window live; Ghostty's font-family wins in the terminal")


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
    assert "need you" in ui.eval("terminal", "$('bfoot').textContent")["result"]
    print("ok  an unscanned parked workspace whose agent waits on you is listed as Needs you, not hidden as parked")

    shoot("needs", (200, 264, 480))
    print(f"ok  sidebar shots, light and dark (Parked at 264 px; Needs you at 200/264/480 px): {shots}")
    subprocess.run(["tmux", "-L", ui.tmux_socket, "kill-session", "-t", "mc-uitest-park"], capture_output=True)


def main():
    if sys.platform != "darwin":
        print("skip test_uitest_palette.py (macOS only)")
        return
    binary = Path(os.environ["UITEST_BINARY"]) if os.environ.get("UITEST_BINARY") else uitest.build_test_binary()
    with (
        tempfile.TemporaryDirectory(prefix="gl-uitest-ghostty-") as _ghostty_dir,  # the app reads Ghostty's config here, never the Mac's own
        uitest.UITestSession(fixture="projects", binary=binary, args=["-ghosttyHome", _ghostty_dir]) as ui,
    ):
        ghostty_home = Path(_ghostty_dir)
        assert ui.action("floor", to="basement")["ok"]
        ui.wait_for("terminal", "Boolean(window.term && term.isRestored() && tabs.length)")
        wait(lambda: ui.state()["dashPuckCount"] >= 2, "palette workspace data")
        before = tabs(ui, "terminal")
        hold(ui, "terminal")
        palette(ui, "terminal", "fix-auth", "ws:", mod="command")
        wait(lambda: pending(ui, 0) == 1, "action held for restore")
        assert tabs(ui, "terminal") == before, "an unrestored page executed the action"
        # A valid empty layout keeps the fixture tabs without restoring duplicates.
        (ui.home / "app-support" / "terminals.json").write_text(json.dumps({"tabs": [], "cur": 0}))
        assert ui.eval("terminal", "(post({cmd: 'ready'}), true)")["ok"]
        wait(lambda: pending(ui, 0) == 0 and tabs(ui, "terminal") == before + 1, "one held action flushed")
        time.sleep(0.3)
        assert tabs(ui, "terminal") == before + 1, "held action ran twice"
        print("ok  native palette action waits for restore and runs exactly once")

        # A page that doesn't restore in time (hung): its held action is dropped, never run late. The hold runs from the pick:
        # the page is busy for 6 s as Return lands, so its "not restored" comes late, and it restores 4.5 s after that.
        hold(ui, "terminal")
        busy = "(setTimeout(() => { const t = Date.now(); while (Date.now() - t < 6000); }, 0), true)"
        palette(ui, "terminal", "fix-auth", "ws:", mod="command", before_return=lambda: ui.eval("terminal", busy))
        wait(lambda: pending(ui, 0) == 1, "the busy page's late answer: held", timeout=20)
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
        for surface in ("terminal", target):
            result = ui.eval(surface, "(window.__uitestErrors || []).concat(window.__uitestConsoleErrors || [])")
            assert result["ok"] and result["result"] == [], (surface, result)


if __name__ == "__main__":
    main()
