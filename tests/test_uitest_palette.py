"""Native Command Palette actions through the real App, including an unrestored page's queue."""
import os
import json
import sys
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


def palette(ui, target, text, selected, command=False):
    open_palette(ui, target)
    if selected == "ws:":
        assert ui.key("palette", "tab")["ok"] and ui.key("palette", "tab")["ok"]
    wait(lambda: ui.action("paletteText", text=text)["ok"], "native palette input")
    try:
        wait(lambda: ui.action("paletteState")["selected"].startswith(selected), f"palette hit {selected}")
    except AssertionError as error:
        raise AssertionError(ui.action("paletteState")) from error
    assert uitest.rpc(ui.socket_path, {"cmd": "nativeKey", "target": "palette", "key": "return", "command": command})["ok"]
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


def notification_route(ui, wid, stale_number):
    target = f"terminal:{wid}"
    assert window_number(ui, wid) != stale_number, "fixture must replace the native window as well as reuse its app id"
    payload = ui.eval(target, "({pane: cur.focus.id, ws: curWs, session: cur.focus.session})")["result"]
    assert ui.action("close", window="dashboard")["ok"]
    assert not ui.state()["windows"]["dashboard"]["visible"]
    assert ui.action("notificationPane", wid=wid, windowNumber=stale_number, **payload)["ok"]
    wait(lambda: ui.state()["windows"]["dashboard"]["visible"], "stale notification fallback")
    assert ui.action("close", window="dashboard")["ok"]
    assert ui.eval(target, "(newTab(), true)")["ok"]
    ui.wait_for(target, f"cur.focus.id !== {payload['pane']}")
    assert ui.action("notificationPane", wid=wid, windowNumber=window_number(ui, wid), **payload)["ok"]
    ui.wait_for(target, f"cur.focus.id === {payload['pane']}")
    assert not ui.state()["windows"]["dashboard"]["visible"]
    print("ok  notification pane route rejects a reused id and selects a current window's pane")


def main():
    if sys.platform != "darwin":
        print("skip test_uitest_palette.py (macOS only)")
        return
    binary = Path(os.environ["UITEST_BINARY"]) if os.environ.get("UITEST_BINARY") else uitest.build_test_binary()
    with uitest.UITestSession(fixture="projects", binary=binary) as ui:
        assert ui.action("floor", to="basement")["ok"]
        ui.wait_for("terminal", "Boolean(window.term && term.isRestored() && tabs.length)")
        wait(lambda: ui.state()["dashPuckCount"] >= 2, "palette workspace data")
        before = tabs(ui, "terminal")
        hold(ui, "terminal")
        palette(ui, "terminal", "fix-auth", "ws:", command=True)
        wait(lambda: pending(ui, 0) == 1, "action held for restore")
        assert tabs(ui, "terminal") == before, "an unrestored page executed the action"
        # A valid empty layout keeps the fixture tabs without restoring duplicates.
        (ui.home / "app-support" / "terminals.json").write_text(json.dumps({"tabs": [], "cur": 0}))
        assert ui.eval("terminal", "(post({cmd: 'ready'}), true)")["ok"]
        wait(lambda: pending(ui, 0) == 0 and tabs(ui, "terminal") == before + 1, "one held action flushed")
        time.sleep(0.3)
        assert tabs(ui, "terminal") == before + 1, "held action ran twice"
        print("ok  native palette action waits for restore and runs exactly once")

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
        hold(ui, target)
        palette(ui, target, "fix-auth", "ws:", command=True)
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

        # A workspace chosen in an extra window changes its tabs, leaving the main Basement alone.
        main_ws = ui.eval("terminal", "curWs")["result"]
        open_palette(ui, target)
        assert ui.key("palette", "tab")["ok"] and ui.key("palette", "tab")["ok"]
        wait(lambda: ui.action("paletteText", text="fix-auth")["ok"], "workspace query input")
        wait(lambda: ui.action("paletteState")["selected"].startswith("ws:"), "workspace hit")
        assert ui.key("palette", "return")["ok"]
        ui.wait_for(target, "curWs.endsWith('/fix-auth')")
        assert ui.eval("terminal", "curWs")["result"] == main_ws
        print("ok  native palette workspace jump stays in its extra window")

        assert ui.action("floor", to="center")["ok"]
        assert not ui.state()["windows"]["terminal"]["visible"]
        before = tabs(ui, target)
        for modifier in ("command", "option"):
            old_panes = ui.eval(target, "paneOf(cur).length")["result"]
            open_palette(ui, target)
            assert ui.key("palette", "tab")["ok"] and ui.key("palette", "tab")["ok"]
            wait(lambda: ui.action("paletteText", text="fix-auth")["ok"], "workspace query input")
            wait(lambda: ui.action("paletteState")["selected"].startswith("ws:"), "workspace hit")
            assert uitest.rpc(ui.socket_path, {"cmd": "nativeKey", "target": "palette", "key": "return", modifier: True})["ok"]
            ui.wait_for(target, "curWs.endsWith('/fix-auth')")
            if modifier == "option":
                ui.wait_for(target, f"paneOf(cur).length === {old_panes + 1}")
            assert not ui.state()["windows"]["terminal"]["visible"], "modified palette action brought up the main Basement"
        assert tabs(ui, target) == before + 1, "Cmd-Return should open exactly one new set"
        print("ok  Cmd/Option-Return workspace actions present their extra window")
        notification_route(ui, wid, old_number)
        for surface in ("terminal", target):
            result = ui.eval(surface, "(window.__uitestErrors || []).concat(window.__uitestConsoleErrors || [])")
            assert result["ok"] and result["result"] == [], (surface, result)


if __name__ == "__main__":
    main()
