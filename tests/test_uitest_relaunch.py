"""End-to-end relaunch state persistence under real macOS --uitest (issue #611).

Proves across real quit+relaunch AND SIGKILL crash+relaunch against the real macOS app:
  1. Window frames (main Center, extra L1 Center, standalone Terminal, Settings), stacking order,
     minimized state, zoomed state, and off-screen fallback onto a connected display.
  2. Each window's floor and view: main Center (List view + selection), extra L1 Center (open workspace
     page + Diff tab), Settings open on a specific pane ("Terminal"), and Basement active tab + focused split pane.
  3. Independent unsent chat composer drafts in main Center and an L1 Center (typed via real composer clicks + text input).
  4. Continuous crash-safe persistence: SIGKILL (skipping applicationWillTerminate) preserves floor (main on Basement,
     L1 down on its own Basement), split focus, and composer drafts.
     The terminal's history comes back too: the wheel reaches a line printed 400 lines before the crash.
  5. Hidden main windows stay hidden after relaunch.
  6. Full-screen + shared-Space guest window relaunch (when macOS lets the app activate).
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import uitest  # noqa: E402


def wait(pred, timeout=15.0, what="condition"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        val = pred()
        if val:
            return val
        time.sleep(0.15)
    raise AssertionError(f"timed out waiting for {what}")


def l1_state(ui):
    r = ui.action("l1State")
    assert r["ok"], r
    return r["l1"]


def other(st, wid):
    return next(o for o in st["others"] if o["id"] == wid)


def place(ui, win, x, y, width, height):
    """Set a window's frame, shrunk to fit the screen: a relaunch fits a bigger one (hosted macOS VMs have a 1024x674 visible desktop)."""
    sx, sy, sw, sh = l1_state(ui)["screens"][0]
    width, height = min(width, sw), min(height, sh - 40)  # shorter than the screen (filling it counts as zoomed), as wide as fits: Overview turns to rows in a narrow page
    x, y = max(sx, min(x, sx + sw - width)), max(sy, min(y, sy + sh - height))
    r = ui.action("setFrame", window=win, x=x, y=y, width=width, height=height)
    assert r["ok"], (win, r)


def type_composer(ui, win, text):
    """Click the real native chat composer in `win` and enter text through NSTextInputClient."""
    r = ui.action("press", steps=[f"click:AppKitTextField@{win}"])
    assert r["ok"] and not r.get("errors"), (win, r)
    r = ui.action("composerText", window=win, text=text)
    assert r["ok"], (win, r)


def no_web_errors(ui, targets):
    for t in targets:
        r = ui.eval(t, "(window.__uitestErrors || []).concat(window.__uitestConsoleErrors || [])")
        assert r["ok"] and r["result"] == [], (t, r)


SCREEN = "(() => { const b = cur.focus.t.buffer.active; let s = ''; for (let y = 0; y < b.length; y++) s += (b.getLine(y)?.translateToString(true) || '') + '\\n'; return s })()"


def print_lines(ui, session):
    """400 numbered lines in the focused pane, the first of them far above its screen."""
    tmux = ["tmux", "-L", ui.tmux_socket]
    wait(lambda: subprocess.run([*tmux, "has-session", "-t", f"={session}"], capture_output=True, timeout=10).returncode == 0, what="the split's session")
    subprocess.run([*tmux, "send-keys", "-t", f"={session}:", "for i in $(seq 400); do echo history-line-$i-end; done", "Enter"], check=True, timeout=10)
    wait(lambda: "history-line-400-end" in ui.eval("terminal", SCREEN)["result"], what="400 lines printed")


def wheel_to_first_line(ui):
    """After a relaunch the page holds only the screen; the wheel brings the rest back from tmux."""
    wait(lambda: "history-line-400-end" in ui.eval("terminal", SCREEN)["result"], what="the screen after the relaunch")
    assert "history-line-1-end" not in ui.eval("terminal", SCREEN)["result"], "the first line was already on screen: nothing to scroll for"
    assert ui.eval("terminal", "(() => { cur.focus.t.element.id = 'scroll-probe'; return true })()")["ok"]

    def up():
        assert ui.native_wheel("terminal", "#scroll-probe", dy=-2000)["ok"]
        time.sleep(0.2)
        return "history-line-1-end" in ui.eval("terminal", SCREEN)["result"]
    wait(up, what="the wheel to reach a line from before the relaunch")


def main():
    if sys.platform != "darwin":
        print("macOS only: test_uitest_relaunch.py")
        return
    env_bin = os.environ.get("UITEST_BINARY", "").strip()
    binary = Path(env_bin) if env_bin and Path(env_bin).is_file() and os.access(env_bin, os.X_OK) else uitest.build_test_binary()

    with uitest.UITestSession(fixture="projects", binary=binary, keep_defaults=True, args=["-rideTime", "<real>0"]) as ui:
        wait(lambda: l1_state(ui)["projectsLoaded"], what="initial projects list")

        # 1. Arrange rich multi-window state before normal quit + relaunch
        assert ui.action("floor", to="center")["ok"]
        ui.wait_for("dashboard", "Boolean(window.mc && ui.snap && ui.snap.pucks.length >= 2)", timeout=15)
        place(ui, "dashboard", 80, 90, 1160, 760)

        # Switch main Center to List view via real click and ring a workspace
        assert ui.native_click("dashboard", "#bar .seg button[data-view=list]")["ok"]
        ui.wait_for("dashboard", "ui.view === 'list' && document.querySelectorAll('#main .list .lrow[data-name]').length >= 2", timeout=10)
        assert ui.eval("dashboard", "(() => { const r = document.querySelector('#main .list .lrow[data-name=\"add-metrics\"]'); r.focus(); return document.activeElement === r })()")["result"] is True
        type_composer(ui, "dashboard", "Main draft survives relaunch")

        # L1 A: switch to Overview (independent of main's List view), custom frame, open fix-auth page on Diff tab, independent composer draft
        a = ui.action("newL1", only=["pauth"])["id"]
        ui.wait_for(f"l1:{a}", "Boolean(window.mc && ui.snap && document.querySelector('#bar .seg button[data-view=overview]'))", timeout=15)
        assert ui.native_click(f"l1:{a}", "#bar .seg button[data-view=overview]")["ok"]
        ui.wait_for(f"l1:{a}", "ui.view === 'overview' && Boolean(document.querySelector('#main .cell[data-name=\"fix-auth\"]'))", timeout=15)
        place(ui, f"l1:{a}", 140, 100, 1020, 700)
        assert ui.native_click(f"l1:{a}", "#main .cell[data-name='fix-auth']")["ok"]
        ui.wait_for(f"l1:{a}", "ui.page?.name === 'fix-auth' && Boolean(document.getElementById('wp-tab-diff'))", timeout=10)
        assert ui.native_click(f"l1:{a}", "#wp-tab-diff")["ok"]
        ui.wait_for(f"l1:{a}", "ui.page?.tab === 'diff'", timeout=10)
        type_composer(ui, f"l1:{a}", "L1 A draft stays independent")

        # L1 B: zoomed window
        b = ui.action("newL1", only=["pmetrics"])["id"]
        ui.wait_for(f"l1:{b}", "Boolean(window.mc && ui.snap)", timeout=15)
        place(ui, f"l1:{b}", 120, 110, 920, 640)
        rz = ui.action("zoom", window=f"l1:{b}")
        assert rz["ok"] and rz["window"]["zoomed"] is True, rz

        # Standalone terminal window: split + focus second pane, then miniaturize
        before_terms = {t["id"] for t in l1_state(ui)["terms"]}
        assert ui.action("newWindow", window="terminal")["ok"]
        t1 = next(iter({t["id"] for t in l1_state(ui)["terms"]} - before_terms))
        ui.wait_for(f"term:{t1}", "Boolean(window.term && term.isRestored() && cur && cur.focus)", timeout=15)
        place(ui, f"term:{t1}", 200, 120, 880, 600)
        focused_split = ui.eval(f"term:{t1}", "(() => { split(cur.focus, false); focusPane(paneOf(cur)[1]); term.flushSave(); return cur.focus.session })()")["result"]
        assert focused_split, "could not split standalone terminal"
        rm = ui.action("miniaturize", window=f"term:{t1}")
        assert rm["ok"], rm
        wait(lambda: ui.action("winState", window=f"term:{t1}")["window"]["miniaturized"], what=f"term:{t1} miniaturized")

        # Settings open on Terminal pane at a custom frame
        assert ui.action("openSettings", tab="Terminal")["ok"]
        place(ui, "settings", 240, 140, 900, 580)
        sx, _, sw, _ = l1_state(ui)["screens"][0]  # hanging off the right: macOS pulls such a window onto the screen as it first shows
        assert ui.action("setFrame", window="settings", x=sx + sw - 600, y=140, width=900, height=580)["ok"]

        # Flush debounced JS saves & let continuous persistence settle
        ui.eval("dashboard", "(mc.flushState(), true)")
        ui.eval(f"l1:{a}", "(mc.flushState(), true)")
        time.sleep(0.4)

        main_frame = ui.action("winState", window="dashboard")["window"]
        a_frame = ui.action("winState", window=f"l1:{a}")["window"]
        s_frame = ui.action("winState", window="settings")["window"]
        before_order = [w for w in ui.state()["windowOrder"] if w != f"term:{t1}"]

        # 2. Clean quit + relaunch
        ui.relaunch(keep_tmux=True)
        wait(lambda: l1_state(ui)["projectsLoaded"], what="projects loaded after clean relaunch")
        st = ui.state()
        ls = l1_state(ui)

        # Main Center floor, frame, view, selection, composer draft
        assert st["upstairs"] is True, st
        assert st["windows"]["dashboard"]["visible"] is True, st["windows"]
        for k in ("x", "y", "width", "height"):
            assert abs(st["windows"]["dashboard"][k] - main_frame[k]) <= 2, (k, st["windows"]["dashboard"], main_frame)
        # window.mc / window.term first in each wait after a relaunch: a poll that throws while the page still loads is recorded as its error
        ui.wait_for("dashboard", "window.mc && ui.view === 'list' && (ringNow() || lastRinged) === 'add-metrics'", timeout=15)
        assert st["chatDraft"] == "Main draft survives relaunch", st["chatDraft"]

        # L1 A frame, open workspace page + Diff tab, independent composer draft
        la = other(ls, a)
        assert la["visible"] is True and la["draft"] == "L1 A draft stays independent", la
        assert la["frame"] == [a_frame["x"], a_frame["y"], a_frame["width"], a_frame["height"]], (la["frame"], a_frame)
        ui.wait_for(f"l1:{a}", "window.mc && ui.page?.name === 'fix-auth' && ui.page?.tab === 'diff'", timeout=15)

        # L1 B zoomed state restored
        lb = other(ls, b)
        assert lb["zoomed"] is True, lb

        # Standalone terminal t1 restored minimized + focused split pane intact
        t1_st = ui.action("winState", window=f"term:{t1}")["window"]
        assert t1_st["miniaturized"] is True, t1_st
        assert ui.action("deminiaturize", window=f"term:{t1}")["ok"]
        ui.wait_for(f"term:{t1}", f"window.term && term.isRestored() && cur?.focus?.session === {focused_split!r}", timeout=15)

        # Settings restored open on Terminal pane with saved frame
        assert st["settingsOpen"] is True and st["settingsTab"] == "Terminal", (st["settingsOpen"], st["settingsTab"])
        assert st["windows"]["settings"]["visible"] is True, st["windows"]["settings"]
        for k in ("x", "y", "width", "height"):
            assert abs(st["windows"]["settings"][k] - s_frame[k]) <= 2, (k, st["windows"]["settings"], s_frame)

        # Non-minimized stacking order preserved
        after_order = [w for w in st["windowOrder"] if w in before_order]
        assert after_order == [w for w in before_order if w in after_order], (before_order, after_order)

        no_web_errors(ui, ("dashboard", f"l1:{a}", f"l1:{b}", f"term:{t1}"))
        print("ok  clean quit+relaunch restored frames, zoom, minimize, stacking order, Settings pane, Center views/diff, split focus, and per-window drafts")

        # 3. Crash (SIGKILL) recovery: main on Basement with split focus, L1 A down on its own Basement
        assert ui.action("closeSettings")["ok"]
        assert ui.action("close", window=f"l1:{b}")["ok"]
        assert ui.action("close", window=f"term:{t1}")["ok"]
        assert ui.action("floor", to="basement")["ok"]
        ui.wait_for("terminal", "Boolean(window.term && term.isRestored() && cur && cur.focus)", timeout=15)
        wait(lambda: not ui.state()["upstairs"] and ui.state()["termSide"], what="main window on Basement with sidebar open")
        main_split = ui.eval("terminal", "(() => { split(cur.focus, true); focusPane(paneOf(cur)[1]); return cur.focus.session })()")["result"]
        assert main_split
        print_lines(ui, main_split)
        assert ui.action("floorBar", window=f"l1:{a}", to="basement")["ok"]
        wait(lambda: other(l1_state(ui), a)["basementVisible"] and not other(l1_state(ui), a)["visible"], what=f"l1:{a} down on its Basement")
        # Wait for debounced continuous saves (NO clean quit, NO flushSession call!)
        time.sleep(1.0)

        ui.relaunch(keep_tmux=True, crash=True)
        wait(lambda: l1_state(ui)["projectsLoaded"], what="projects loaded after SIGKILL crash relaunch")
        st2 = ui.state()
        ls2 = l1_state(ui)
        assert st2["upstairs"] is False and st2["termSide"] is True, (st2["upstairs"], st2["termSide"])
        assert st2["windows"]["terminal"]["visible"] is True and st2["windows"]["dashboard"]["visible"] is False, st2["windows"]
        assert st2["settingsOpen"] is False, st2["settingsOpen"]
        ui.wait_for("terminal", f"window.term && term.isRestored() && cur?.focus?.session === {main_split!r}", timeout=15)
        wheel_to_first_line(ui)
        la2 = other(ls2, a)
        assert la2["basementVisible"] is True and la2["visible"] is False, la2
        assert st2["chatDraft"] == "Main draft survives relaunch" and la2["draft"] == "L1 A draft stays independent"
        no_web_errors(ui, ("dashboard", "terminal", f"l1:{a}", f"l1:{a}:basement"))
        print("ok  SIGKILL crash+relaunch recovered Basement floor, split focus, scrollback, L1 Basement floor, and per-window drafts")

        # 4. Hidden main window stays hidden after relaunch
        assert ui.action("close", window="terminal")["ok"]  # hides main Basement (main Center is already hidden)
        wait(lambda: not ui.state()["windows"]["terminal"]["visible"] and not ui.state()["windows"]["dashboard"]["visible"], what="main windows hidden")
        time.sleep(0.4)
        ui.relaunch(keep_tmux=True)
        wait(lambda: l1_state(ui)["projectsLoaded"], what="projects loaded with hidden main window")
        st3 = ui.state()
        assert st3["windows"]["dashboard"]["visible"] is False and st3["windows"]["terminal"]["visible"] is False, st3["windows"]
        print("ok  hidden main windows stay hidden after relaunch")

        # 5. Full-screen + shared guest Space relaunch (opt-in via UITEST_FULLSCREEN=1)
        if os.environ.get("UITEST_FULLSCREEN") == "1":
            assert ui.action("floor", to="center")["ok"]
            act = ui.action("activate", window="dashboard")
            assert act.get("active") and act.get("key"), f"display refused activation: {act}"
            assert ui.action("fullScreen", window="dashboard")["ok"]
            wait(lambda: ui.state()["windows"]["dashboard"]["fullScreen"], timeout=15, what="dashboard full screen")
            assert ui.action("floor", to="basement")["ok"]
            wait(lambda: ui.state()["fsShare"] == {"host": "dashboard", "guest": "terminal"}, timeout=15, what="terminal guest in dashboard Space")
            time.sleep(0.4)
            ui.relaunch(keep_tmux=True)
            wait(lambda: ui.state()["windows"]["dashboard"]["fullScreen"], timeout=20, what="dashboard restored to full screen")
            wait(lambda: ui.state()["fsShare"] == {"host": "dashboard", "guest": "terminal"}, timeout=15, what="terminal guest restored to dashboard Space")
            assert ui.action("fullScreen", window="dashboard")["ok"]
            wait(lambda: not ui.state()["windows"]["dashboard"]["fullScreen"], timeout=15, what="exited full screen")
            print("ok  full-screen window and guest sharing its Space survived relaunch")

    verify_watchdog_cleanup(binary)
    print("all relaunch state uitest checks passed")


def _pid_alive(pid: int) -> bool:
    return subprocess.run(["kill", "-0", str(pid)], capture_output=True).returncode == 0


def verify_watchdog_cleanup(binary: Path) -> None:
    """Real macOS --uitest watchdog: SIGKILLing the driver (its app fine, or stuck on its main thread) or leaving a detached
    `uitest.py start` app idle must end the app, its `outbox.jsonl` tail helper, and its `gl-uitest-*` tmux server."""
    env = {**os.environ, "GREENLIGHT_UITEST_WATCHDOG_POLL_SECS": "0.2"}
    for hung in (False, True):
        _verify_killed_driver(binary, env, hung)
    _verify_idle_start(binary, env)


def _verify_killed_driver(binary: Path, env: dict, hung: bool) -> None:
    # SIGKILLed driver: UITestSession passes GREENLIGHT_UITEST_OWNER_PID; app must exit on its own.
    driver_code = (
        f"import json, sys, time; sys.path.insert(0, {str(ROOT / 'scripts')!r}); import uitest\n"
        f"with uitest.UITestSession(fixture='adversarial', binary={str(binary)!r}) as s:\n"
        "    print(json.dumps({'pid': s.proc.pid, 'sock': s.tmux_socket, 'ui': str(s.socket_path), 'root': str(s.root)}), flush=True)\n"
        "    time.sleep(600)\n"
    )
    drv = subprocess.Popen([sys.executable, "-c", driver_code], stdout=subprocess.PIPE, text=True, env=env)
    info: dict = {}
    try:
        assert drv.stdout is not None
        info = json.loads(drv.stdout.readline() or "{}")
        assert info and _pid_alive(info["pid"]) and uitest._tmux_server_pid(info["sock"]), info
        wait(lambda: any(p != info["pid"] for p in uitest._find_session_pids(Path(info["root"]))),
             timeout=10.0, what="outbox tail helper started")
        if hung:
            assert uitest.rpc(info["ui"], {"cmd": "action", "name": "hang"}).get("ok")
            time.sleep(0.5)
        os.kill(drv.pid, signal.SIGKILL)
        drv.wait(timeout=5)
        try:
            wait(lambda: not _pid_alive(info["pid"]) and uitest._tmux_server_pid(info["sock"]) is None
                 and not uitest._find_session_pids(Path(info["root"]), sockets=(info["sock"],)),
                 timeout=15.0, what="app, outbox tail, and tmux server exit after SIGKILLed driver")
        except AssertionError as exc:
            raise AssertionError(
                f"{exc}: app_alive={_pid_alive(info['pid'])} "
                f"tmux={uitest._tmux_server_pid(info['sock'])} "
                f"session_pids={uitest._find_session_pids(Path(info['root']), sockets=(info['sock'],))}"
            ) from exc
    finally:
        if drv.poll() is None:
            drv.kill()
            drv.wait()
        if info:
            uitest._kill_servers((info["sock"],))
            uitest._reap_session_processes(Path(info["root"]), info["pid"], sockets=(info["sock"],))
            shutil.rmtree(info["root"], ignore_errors=True)
    print(f"ok  SIGKILLed driver triggers --uitest watchdog cleanup (app{', hung' if hung else ''}, outbox tail, tmux server)")


def _verify_idle_start(binary: Path, env: dict) -> None:
    # Detached `uitest.py start` left idle: app exits after GREENLIGHT_UITEST_IDLE_SECS without `uitest.py stop`.
    # 12 s: the idle clock runs from `start`'s last ping, leaving headroom for a slow runner to observe both the app
    # and its outbox tail helper before the idle watchdog fires.
    idle_env = {**env, "GREENLIGHT_UITEST_IDLE_SECS": "12"}
    started = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "uitest.py"), "start", "--fixture", "adversarial", "--binary", str(binary)],
        capture_output=True, text=True, timeout=45, env=idle_env,
    )
    assert started.returncode == 0, started.stderr
    det = json.loads(started.stdout)
    try:
        assert _pid_alive(det["pid"]) and uitest._tmux_server_pid(det["tmux_socket"]), det
        wait(lambda: any(p != det["pid"] for p in uitest._find_session_pids(Path(det["root"]))),
             timeout=10.0, what="outbox tail helper started")
        try:
            wait(lambda: not _pid_alive(det["pid"]) and uitest._tmux_server_pid(det["tmux_socket"]) is None
                 and not uitest._find_session_pids(Path(det["root"]), sockets=(det["tmux_socket"],)),
                 timeout=25.0, what="detached --uitest app, outbox tail, and tmux server exit on idle timeout")
        except AssertionError as exc:
            raise AssertionError(
                f"{exc}: app_alive={_pid_alive(det['pid'])} "
                f"tmux={uitest._tmux_server_pid(det['tmux_socket'])} "
                f"session_pids={uitest._find_session_pids(Path(det['root']), sockets=(det['tmux_socket'],))}"
            ) from exc
    finally:
        uitest._kill_servers((det["tmux_socket"],))
        uitest._reap_session_processes(Path(det["root"]), det["pid"], sockets=(det["tmux_socket"],))
        shutil.rmtree(det["root"], ignore_errors=True)
    print("ok  idle detached --uitest app exits on its own (app, outbox tail, tmux server)")


if __name__ == "__main__":
    main()
