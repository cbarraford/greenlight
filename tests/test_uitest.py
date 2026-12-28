"""End-to-end parallel background UI test suite for Greenlight (--uitest mode).

Two parts, `floors` and `settings` (see `PARTS`): CI runs each on its own Mac, and no argument runs both.

Proves:
  1. Two isolated Greenlight --uitest instances run concurrently with zero cross-talk
     (separate AF_UNIX sockets, GREENLIGHT_HOME, UserDefaults, and tmux servers) and zero focus theft.
  2. Real macOS WKWebView + SwiftUI floor transitions (Pipe -> Basement -> Greenlight Center -> Settings)
     produce valid non-blank PNG screenshots via App.snap().
  3. Real local PTY in the isolated tmux server executes commands and tears down cleanly on stop.
  4. Terminal ⌘J command palette (`openPalette` / `closePalette`), multi-tab operations (new, switch, close),
     and `openWorkspace` work cleanly inside WKWebView.
  5. Real dash.py snapshot data renders in dashboard.html with `rescan`, viewport `resize` (small/large),
     and Settings open/close.
  6. Chat E2E (`sendChat` -> deterministic stub reply -> `chatClear` -> `toggleChat`) and Inbox E2E
     (`inboxPing` -> `openInbox` -> `inboxConfirm` -> `clearInbox` -> `closeInbox`) complete cleanly.
  7. Adversarial XSS fixture renders safely inside the real macOS WKWebView with zero execution.
  8. Center, Basement and Pipe share one window frame (issue 177); with UITEST_FULLSCREEN=1, a full-screen floor's
     Space is shared by every floor too.
  9. Every way between floors carries the workspace: by real clicks (AppKit's hit-testing, in-process) on the floor bars
     (an L1 Center's and an extra Basement window's too) and the glance; Center takes the keys natively, out of
     the chat composer, and a click there keeps them through redraws (the Decision Queue open too); ⌘⇧U goes by where a ride is headed.
  10. Zero `webErrors`, zero `consoleErrors`, valid non-blank screenshots, and zero leaked tmux servers
     or Greenlight child processes on teardown.
"""
import base64
import contextlib
import json
import os
import pty
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import uitest  # noqa: E402

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def assert_png(path: Path, min_bytes: int = 2000) -> None:
    data = path.read_bytes()
    assert data.startswith(PNG_MAGIC), f"{path} is not a valid PNG"
    assert len(data) >= min_bytes, f"{path} looks blank/tiny ({len(data)} bytes)"


def wait_state(ui: uitest.UITestSession, predicate, desc: str, timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    last: dict = {}
    while time.time() < deadline:
        last = ui.state()
        if last.get("ok") and predicate(last):
            return last
        time.sleep(0.15)
    raise AssertionError(f"timed out waiting for state ({desc}); last={last}")


def assert_clean_web(ui: uitest.UITestSession, label: str) -> dict:
    st = ui.state()
    assert st["ok"], f"{label}: state() failed: {st}"
    assert not st["webErrors"].get("dashboard"), f"{label}: dashboard webErrors={st['webErrors']}"
    assert not st["webErrors"].get("terminal"), f"{label}: terminal webErrors={st['webErrors']}"
    assert not st["consoleErrors"].get("dashboard"), f"{label}: dashboard consoleErrors={st['consoleErrors']}"
    assert not st["consoleErrors"].get("terminal"), f"{label}: terminal consoleErrors={st['consoleErrors']}"
    return st


def verify_terminal_pty_and_tabs(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """Verify Pipe -> Basement floor transition, real PTY echo, ⌘J palette, multi-tab ops, and openWorkspace."""
    ui1.wait_for("terminal", "Boolean(window.term && document.querySelector('#tabs .tab'))", timeout=15)
    s_pipe = shot_dir / "pipe.png"
    r = ui1.screenshot(s_pipe, window="terminal")
    assert r["ok"], r
    assert_png(s_pipe)
    print(f"ok  Pipe screenshot captured ({r['width']}x{r['height']}, {r['bytes']} bytes)")

    r = ui1.action("floor", to="basement")
    assert r["ok"], r
    ui1.wait_for(
        "terminal",
        "!document.body.classList.contains('noside') && !document.body.classList.contains('sliding')",
        timeout=10,
    )
    time.sleep(0.15)
    s_base = shot_dir / "basement.png"
    r = ui1.screenshot(s_base, window="terminal")
    assert r["ok"], r
    assert_png(s_base)
    print(f"ok  Basement screenshot captured ({r['width']}x{r['height']}, {r['bytes']} bytes)")

    # Verify isolated tmux server holds a live session for ui1's terminal tab and echoes commands
    deadline = time.time() + 10
    pane_id = ""
    while time.time() < deadline:
        cp = subprocess.run(
            ["tmux", "-L", ui1.tmux_socket, "list-panes", "-a", "-F", "#{pane_id}"],
            capture_output=True, text=True,
        )
        if cp.returncode == 0 and cp.stdout.strip():
            pane_id = cp.stdout.strip().splitlines()[0]
            break
        time.sleep(0.2)
    assert pane_id, f"expected a live PTY pane in isolated tmux server {ui1.tmux_socket}"
    subprocess.run(
        ["tmux", "-L", ui1.tmux_socket, "send-keys", "-t", pane_id, "echo UITEST_PTY_OK", "Enter"],
        check=True,
    )
    captured = ""
    deadline = time.time() + 8
    while time.time() < deadline:
        cap = subprocess.run(
            ["tmux", "-L", ui1.tmux_socket, "capture-pane", "-p", "-t", pane_id],
            capture_output=True, text=True,
        )
        captured = cap.stdout
        if "UITEST_PTY_OK" in captured:
            break
        time.sleep(0.2)
    assert "UITEST_PTY_OK" in captured, f"PTY echo did not land in pane: {captured[-200:]!r}"
    print(f"ok  isolated PTY round-trip verified on tmux -L {ui1.tmux_socket}")

    # Terminal ⌘J palette open -> query filter -> screenshot -> close
    assert ui1.action("openPalette")["ok"]
    ui1.wait_for("terminal", "Boolean(document.querySelector('#pal') && !document.querySelector('#pal').hidden)", timeout=10)
    assert ui1.type_text("terminal", "#pq", "fix-auth")["result"] is True
    s_pal = shot_dir / "palette.png"
    r = ui1.screenshot(s_pal, window="terminal")
    assert r["ok"], r
    assert_png(s_pal)
    assert ui1.action("closePalette")["ok"]
    ui1.wait_for("terminal", "Boolean(document.querySelector('#pal') && document.querySelector('#pal').hidden)", timeout=10)
    print(f"ok  Terminal ⌘J palette open/filter/close verified ({r['width']}x{r['height']}, {r['bytes']} bytes)")

    # Multi-tab operations: open a second tab via #newtab, switch back to first tab, then close extra tab
    initial_tabs = ui1.eval("terminal", "document.querySelectorAll('#tabs .tab').length")["result"]
    assert isinstance(initial_tabs, int) and initial_tabs >= 1, initial_tabs
    assert ui1.click("terminal", "#newtab")["result"] is True
    ui1.wait_for("terminal", f"document.querySelectorAll('#tabs .tab').length === {initial_tabs + 1}", timeout=10)
    assert ui1.eval(
        "terminal",
        "(() => { document.querySelectorAll('#tabs .tab')[0].click();"
        " return document.querySelectorAll('#tabs .tab')[0].classList.contains('on'); })()",
    )["result"] is True
    assert ui1.eval("terminal", "(window.term.closeTab(), true)")["ok"]
    ui1.wait_for("terminal", f"document.querySelectorAll('#tabs .tab').length === {initial_tabs}", timeout=10)
    print(f"ok  Terminal multi-tab open/switch/close verified ({initial_tabs} -> {initial_tabs + 1} -> {initial_tabs})")

    # openWorkspace switches Basement to the requested worktree path
    ws_fix = str(ui1.root / "worktrees" / "fix-auth")
    ws_metrics = str(ui1.root / "worktrees" / "add-metrics")
    assert ui1.action("openWorkspace", path=ws_fix)["ok"]
    ui1.wait_for("terminal", f"window.term && window.term.focusInfo().path === {ws_fix!r}", timeout=10)
    assert ui1.action("openWorkspace", path=ws_metrics)["ok"]
    ui1.wait_for("terminal", f"window.term && window.term.focusInfo().path === {ws_metrics!r}", timeout=10)
    print("ok  openWorkspace switched terminal focus between fix-auth and add-metrics")


def verify_card_keys(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """Issue 365: the Basement's workspace card from the keyboard, in an instance without Full Keyboard Access (where WebKit's
    own Tab skips buttons): a real right-click on a row puts focus in the card, native Tab reaches every enabled action and
    wraps, ⇧Tab goes back, Space presses one, and Escape closes the card with the keys back on the row."""
    ws_fix = str(ui1.root / "worktrees" / "fix-auth")
    row = f"[...document.querySelectorAll('#tree .ws')].find(r => r._ws === {ws_fix!r})"
    ui1.wait_for("terminal", f"{BASEMENT} && Boolean({row}) && Boolean(wsInfo({ws_fix!r})?.ade)", timeout=15)
    tagged = ui1.eval("terminal", f"(() => {{ document.getElementById('uitest-row')?.removeAttribute('id'); {row}.id = 'uitest-row'; window.__cardT = Date.now(); return true }})()")
    assert tagged["result"] is True, tagged
    assert ui1.native_click("terminal", "#uitest-row", right=True)["ok"]
    ui1.wait_for("terminal", "!$('card').hidden && document.activeElement === $('card')", timeout=5)
    with contextlib.suppress(TimeoutError):  # the card's own tree info lands (it can add Connect or port rows); no answer, no redraw
        ui1.wait_for("terminal", f"(facts.get({ws_fix!r})?.at || 0) > window.__cardT", timeout=8)
    acts = "[...$('card').querySelectorAll('button:not(:disabled), textarea')].filter(x => x.getClientRects().length)"
    at = f"{acts}.indexOf(document.activeElement)"

    def focused(js: str, why: str) -> None:  # native keys reach the web process asynchronously
        try:
            ui1.wait_for("terminal", js, timeout=3)
        except TimeoutError:
            seen = ui1.eval("terminal", "(document.activeElement?.className || document.activeElement?.tagName || '')").get("result")
            raise AssertionError(f"{why} (focus on {seen!r})") from None

    # each Tab goes to the next action of the card as it is now (a trees poll may still add Connect), until it wraps to the first
    seen = 0
    for i in range(40):
        ui1.eval("terminal", "(window.__prev = document.activeElement, true)")
        assert ui1.key("terminal", "tab")["ok"]
        focused(f"(() => {{ const f = {acts}, p = f.indexOf(window.__prev); return f.indexOf(document.activeElement) === (p + 1) % f.length }})()",
                f"Tab {i + 1} did not reach the card's next action")
        if ui1.eval("terminal", f"{at} === 0")["result"] and i:
            break
        seen += 1
    n = ui1.eval("terminal", f"{acts}.length")["result"]
    assert isinstance(n, int) and n >= 3 and seen == n, f"Tab walked {seen} of the card's {n} actions before wrapping"
    assert ui1.key("terminal", "tab", shift=True)["ok"]
    focused(f"{at} === {acts}.length - 1", "⇧Tab from the first action did not wrap to the last")
    shot = shot_dir / "card-keys.png"
    r = ui1.screenshot(shot, window="terminal")
    assert r["ok"], r
    assert_png(shot)
    assert ui1.key("terminal", "tab")["ok"]
    focused("document.activeElement === $('card').querySelector('.goal')", "Tab did not come back round to the goal")
    assert ui1.key("terminal", "space")["ok"]
    focused("document.activeElement === $('card').querySelector('textarea')", "Space on the goal did not open its box")
    assert ui1.key("terminal", "escape")["ok"]
    focused("document.activeElement === $('card').querySelector('.goal')", "Esc in the goal box did not hand the keys back to the goal")
    assert ui1.key("terminal", "escape")["ok"]
    focused("$('card').hidden && document.activeElement?.id === 'uitest-row'", "Esc did not close the card back to its row")
    pane = ui1.eval("terminal", "(() => { document.getElementById('uitest-pane')?.removeAttribute('id'); cur.focus.box.id = 'uitest-pane'; return true })()")
    assert pane["result"] is True and ui1.native_click("terminal", "#uitest-pane .t")["ok"]  # the keys back in the terminal for what follows
    print(f"ok  workspace card by native keys: right-click focuses it, Tab walks its {n} actions and wraps, Space presses, Esc back to the row")


def verify_chat_and_inbox(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """Verify Chat send -> stub reply -> clear -> toggleChat, and full Inbox ping -> confirm -> clear -> close flow."""
    # Chat toggle hide -> show
    r_hide = ui1.action("toggleChat")
    assert r_hide["ok"] and r_hide["chatShown"] is False, r_hide
    r_show = ui1.action("toggleChat")
    assert r_show["ok"] and r_show["chatShown"] is True, r_show

    # Chat send -> wait for offline stub reply -> clear -> wait for cleared state
    r_send = ui1.action("sendChat", text="Summarize open MRs for uitest")
    assert r_send["ok"], r_send
    st = wait_state(
        ui1,
        lambda s: not s["coreBusy"] and "Stub Chief reply" in s.get("lastChatText", ""),
        desc="stub chat reply",
        timeout=20.0,
    )
    assert st["lastChatRole"] == "greenlight" and st["lastChatFailed"] is False, st
    assert st["chatMsgCount"] >= 2, st
    s_chat = shot_dir / "chat-reply.png"
    r_shot = ui1.screenshot(s_chat, window="dashboard")
    assert r_shot["ok"], r_shot
    assert_png(s_chat)
    verify_run_looks(ui1, shot_dir)
    # the chat canvas (issue 208 phase 7): no canvas for prose; a typed reply with a table draws it above the transcript and says
    # so under the reply; the header collapses it, and the choice is kept
    st = ui1.state()
    assert st["canvasShown"] is False and st["lastChatCanvas"] is False, st
    assert ui1.action("sendChat", text="Show the MRs as a uitest-table")["ok"]
    st = wait_state(ui1, lambda s: not s["coreBusy"] and s.get("lastChatCanvas") is True, desc="a reply that draws the canvas", timeout=20.0)
    assert st["canvasShown"] is True and "| !12 | passed |" in st["lastChatText"], st
    drawn = None
    for _ in range(40):  # the canvas page loads, then draws the reply's table (its own web view, the stage's page): read its DOM
        r = ui1.eval("canvas", "JSON.stringify([...document.querySelectorAll('#s table.grid td')].map(t => t.textContent))")
        cells = r.get("result") if r.get("ok") else None
        drawn = json.loads(cells) if isinstance(cells, str) and cells.startswith("[") else cells if isinstance(cells, list) else None
        if drawn and "!12" in drawn:
            break
        time.sleep(0.25)
    assert drawn and drawn[:4] == ["!12", "passed", "!13", "failed"], (drawn, r)
    s_canvas = shot_dir / "chat-canvas.png"  # the panel and the marker (a background instance doesn't paint the canvas's page: see above)
    assert ui1.screenshot(s_canvas, window="dashboard")["ok"]
    assert_png(s_canvas)
    was = st["canvasCollapsed"]
    r_tog = ui1.action("toggleCanvas")
    assert r_tog["ok"] and r_tog["collapsed"] is (not was), r_tog
    assert ui1.state()["canvasCollapsed"] is (not was)
    s_canvas_c = shot_dir / "chat-canvas-collapsed.png"
    assert ui1.screenshot(s_canvas_c, window="dashboard")["ok"]
    assert ui1.action("toggleCanvas")["collapsed"] is was
    print(f"ok  chat canvas: a reply with a table draws it, marked under the reply; collapsing toggles and is kept ({s_canvas.stat().st_size} bytes)")

    assert ui1.action("sendChat", text="uitest-chat-question-one")["ok"]
    wait_state(ui1, lambda s: not s["coreBusy"] and any(q["text"] == "First run?" for q in s["chatQuestions"]), "first chat question", 20)
    assert ui1.action("sendChat", text="(Greenlight's watch, not typed by the user: uitest-chat-question-two)")["ok"]
    st = wait_state(ui1, lambda s: not s["coreBusy"] and s["waitingCount"] == 2, "two chat questions", 20)
    assert [q["answer"] for q in st["chatQuestions"][-2:]] == ["", ""], st

    # SwiftUI registers keyboard controls after showing the overlay. The folded row
    # disappears once the older question is answered, changing the button order.
    def wait_inbox_controls(waiting, keys):
        wait_state(ui1, lambda s: s["inboxShown"] and s["waitingCount"] == waiting and s["inboxKeys"] == keys,
                   f"inbox with {waiting} questions and {keys} controls")

    assert ui1.action("openInbox")["ok"]
    # The AUTO-CLEARED disclosure header is a real Button when resolved items are present.
    auto_cleared = sum(1 for q in st.get("inbox", []) if str(q.get("answer", "")).startswith("(resolved:"))
    assert auto_cleared > 0, st
    wait_inbox_controls(waiting=2, keys=8)
    press(ui1, "click:InboxOverlay~1@dashboard")  # a real click on the older card's first choice
    st = wait_state(ui1, lambda s: not s["coreBusy"] and s["waitingCount"] == 1, "older chat question answered", 20)
    assert [q["answer"] for q in st["chatQuestions"][-2:]] == ["yes", ""], st
    wait_inbox_controls(waiting=1, keys=7)
    press(ui1, "click:InboxOverlay~1@dashboard")
    st = wait_state(ui1, lambda s: not s["coreBusy"] and s["waitingCount"] == 0, "newer chat question answered", 20)
    assert [q["answer"] for q in st["chatQuestions"][-2:]] == ["yes", "yes"], st
    # Exercise expanding and collapsing the AUTO-CLEARED disclosure button via real native clicks.
    wait_inbox_controls(waiting=0, keys=2)
    press(ui1, "click:InboxOverlay~1@dashboard")
    wait_inbox_controls(waiting=0, keys=2 + min(auto_cleared, 5))
    press(ui1, "click:InboxOverlay~1@dashboard")
    wait_inbox_controls(waiting=0, keys=2)
    assert ui1.action("closeInbox")["ok"]
    print("ok  two chat questions: native clicks answer each inbox card independently")

    r_clear = ui1.action("chatClear")
    assert r_clear["ok"], r_clear
    st_cleared = wait_state(
        ui1,
        lambda s: s.get("clearing") == 0 and s.get("chatMsgCount") == 1 and "Context cleared" in s.get("lastChatText", ""),
        desc="chat cleared",
        timeout=15.0,
    )
    assert st_cleared["lastChatRole"] == "note", st_cleared
    print(f"ok  Chat send -> stub reply -> chatClear -> toggleChat verified ({r_shot['bytes']} bytes)")

    # Inbox flow: ping x2 -> openInbox -> inboxConfirm -> clearInbox -> closeInbox
    ws_fix = str(ui1.root / "worktrees" / "fix-auth")
    ws_metrics = str(ui1.root / "worktrees" / "add-metrics")
    p1 = ui1.action("inboxPing", text="fix-auth: merge !42 now?\nOptions: merge | hold", path=ws_fix)
    assert p1["ok"] and p1["waiting"] == 1, p1
    p2 = ui1.action("inboxPing", text="add-metrics: enable alert rules?\nOptions: yes | later", path=ws_metrics)
    assert p2["ok"] and p2["waiting"] == 2, p2

    r_open = ui1.action("openInbox")
    assert r_open["ok"] and r_open["waiting"] == 2, r_open
    st_inbox = wait_state(ui1, lambda s: s.get("inboxOpen") is True and s.get("waitingCount") == 2, desc="inbox open")
    assert st_inbox["waitingCount"] == 2, st_inbox
    s_inbox = shot_dir / "inbox.png"
    r_ishot = ui1.screenshot(s_inbox, window="dashboard")
    assert r_ishot["ok"], r_ishot
    assert_png(s_inbox)

    r_conf = ui1.action("inboxConfirm")
    assert r_conf["ok"], r_conf
    wait_state(ui1, lambda s: s.get("inboxConfirm") is True, desc="inbox confirm")

    r_clr = ui1.action("clearInbox")
    assert r_clr["ok"] and r_clr["waiting"] == 0, r_clr
    wait_state(ui1, lambda s: s.get("waitingCount") == 0 and s.get("inboxConfirm") is False, desc="inbox cleared")

    r_close = ui1.action("closeInbox")
    assert r_close["ok"] and r_close["waiting"] == 0, r_close
    wait_state(ui1, lambda s: s.get("inboxOpen") is False and s.get("waitingCount") == 0, desc="inbox closed")
    print(f"ok  Inbox ping -> openInbox -> inboxConfirm -> clearInbox -> closeInbox verified ({r_ishot['bytes']} bytes)")


RESUMED = "Stub Chief: it moved on. Nothing else is blocked."  # the stub's reply to Core.carryOn's turn


def poke_stream(ui1: uitest.UITestSession) -> None:
    """The board's next snapshot now, not up to 5 s on: SIGUSR1 to this app's own `dash.py stream` (dash._poke)."""
    rows = [r.split(None, 2) for r in subprocess.run(["ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True).stdout.splitlines()]
    mine = {ui1.proc.pid}
    for _ in range(4):  # the app, its sh -c, python
        mine |= {int(r[0]) for r in rows if len(r) == 3 and int(r[1]) in mine}
    streams = [int(r[0]) for r in rows if len(r) == 3 and int(r[0]) in mine and "dash.py stream" in r[2]
               and os.path.basename(r[2].split()[0]).lower().startswith("python")]  # never its sh -c: USR1 would end it
    assert streams, "no dash.py stream under this app"
    for pid in streams:
        os.kill(pid, signal.SIGUSR1)


def rescan(ui: uitest.UITestSession) -> None:
    """A refresh (the footer's ↻): its greenlight.py scan, then the stream's frame that carries it now, not up to 5 s on."""
    assert ui.action("rescan")["ok"]
    wait_state(ui, lambda st: not st["trees"]["rescanning"], "the refresh's scan ends", timeout=30)
    poke_stream(ui)


def _resume_agent(ui1: uitest.UITestSession, st: str) -> None:
    """The seeded Claude's title glyph: ✳ with a menu waits, a braille spinner works."""
    title = "✳ Claude" if st == "waiting" else "⠋ Claude"
    subprocess.run(["tmux", "-L", ui1.tmux_socket, "select-pane", "-t", "mc-uitest-wait", "-T", title], check=True)
    poke_stream(ui1)
    wait_state(ui1, lambda s: s.get("agentStates", {}).get("fix-auth") == st, f"fix-auth's agent {st} on the board", timeout=30)


def _resume_point(ui1: uitest.UITestSession, tag: str, ask: str = "uitest-console") -> None:
    """Chief's reply says [console: fix-auth]; the user answers with real keys in the pane it opened."""
    ws_fix = str(ui1.root / "worktrees" / "fix-auth")
    _resume_agent(ui1, "waiting")
    # the Basement's own trees (dash.py trees, every 30-60 s while it's hidden, apart from the board's) list the agent's session, as
    # they would for one not just seeded: openWs only waits for them on a cold start
    assert ui1.action("pushTrees")["ok"]
    ui1.wait_for("terminal", "trees.some(w => (w.agentSessions || []).includes('mc-uitest-wait'))", timeout=15)
    assert ui1.action("sendChat", text=f"{ask} {tag}: walk me through what's blocked")["ok"]
    wait_state(ui1, lambda s: s.get("pointed", {}).get("name") == "fix-auth" and not s["coreBusy"], f"{tag}: Chief pointed at fix-auth")
    ui1.wait_for("terminal", f"window.term && term.focusInfo().path === {ws_fix!r}", timeout=10)
    assert ui1.action("floor", to="basement")["ok"]
    tagged = ui1.eval("terminal", "(() => { document.getElementById('uitest-pane')?.removeAttribute('id'); cur.focus.box.id = 'uitest-pane'; return true })()")
    assert tagged["result"] is True, tagged
    assert ui1.native_click("terminal", "#uitest-pane .t")["ok"]
    time.sleep(1)  # the attach's terminal replies and the click's focus report are in: none of them is the user answering
    assert ui1.state().get("pointed", {}).get("typed") is False, f"{tag}: typed before any key"
    assert ui1.key("terminal", "1")["ok"]
    wait_state(ui1, lambda s: s.get("pointed", {}).get("typed") is True, f"{tag}: the keys in fix-auth's pane count as answering", timeout=5)


def _resume_carried(ui1: uitest.UITestSession, n0: int) -> dict:
    s = wait_state(ui1, lambda s: s["chatMsgCount"] >= n0 + 2 and s["lastChatText"] == RESUMED and not s["coreBusy"], "Chief carried on", timeout=30)
    assert not s.get("pointed"), s.get("pointed")
    _two_more_snapshots(ui1)  # with the agent still working
    again = ui1.state()
    assert again["chatMsgCount"] == s["chatMsgCount"], "Chief carried on twice"
    return again


def _two_more_snapshots(ui1: uitest.UITestSession) -> None:
    """The board's next two snapshots with nothing changed, through the real handler at once (they'd land 5 s apart)."""
    assert ui1.action("snapshots", n=2)["ok"]


def _resume_silent(ui1: uitest.UITestSession, why: str) -> None:
    """Let go: the agent works again and Chief says nothing over two more snapshots."""
    assert not ui1.state().get("pointed"), f"{why}: still pointed"
    _resume_agent(ui1, "working")
    _two_more_snapshots(ui1)
    s = ui1.state()
    assert s["lastChatText"] != RESUMED and not s["coreBusy"] and not s.get("pointed"), f"{why}: Chief carried on ({s['lastChatText']!r})"


def fake_claude(ui: uitest.UITestSession) -> str:
    """A binary named claude (macOS names a script's interpreter, and kills a copied system binary): the board lists a pane
    running it as an agent's."""
    fake = ui.root / "fake-agent" / "claude"
    if not fake.exists():
        fake.parent.mkdir(exist_ok=True)
        subprocess.run(["xcrun", "clang", "-x", "c", "-", "-o", str(fake)], input="#include <unistd.h>\nint main(void){for(;;)pause();}\n",
                       text=True, check=True, capture_output=True)
    return str(fake)


def verify_agent_resume(ui1: uitest.UITestSession) -> None:
    """Chief's [console: …] on a waiting agent: the user's real keys in that worktree's pane, then the agent working again,
    and Chief carries on by itself, once; held while voice mode hears the user (Core.carryOn)."""
    ws_fix = str(ui1.root / "worktrees" / "fix-auth")
    ui1._seed_pane("mc-uitest-wait", ws_fix, "✳ Claude", "  ❯ 1. Proceed\\n    2. Hold\\n", wait_for="❯ 1.", exe=fake_claude(ui1))

    # treesHold cuts the real stream. Its restart takes 10 s, so let it publish the newly seeded
    # pane before _resume_point sends SIGUSR1 to the Python process.
    wait_state(ui1, lambda s: s.get("agentStates", {}).get("fix-auth") == "waiting", "the stream lists the new waiting pane", timeout=30)
    _resume_point(ui1, "plain")
    n0 = ui1.state()["chatMsgCount"]
    _resume_agent(ui1, "working")
    _resume_carried(ui1, n0)
    print("ok  Chief carried on once after the user answered the waiting agent it pointed at")

    _resume_point(ui1, "held")
    assert ui1.action("voiceDemo", to="stage", text="wait, one more thing\n")["ok"]  # voice mode, mid-sentence
    n0 = ui1.state()["chatMsgCount"]
    _resume_agent(ui1, "working")
    _two_more_snapshots(ui1)
    s = ui1.state()
    assert s["chatMsgCount"] == n0 and s.get("pointed", {}).get("moved") == "working", (s["chatMsgCount"], n0, s.get("pointed"))
    assert ui1.action("voiceDemo", to="off")["ok"]
    poke_stream(ui1)  # the next snapshot tries again
    _resume_carried(ui1, n0)
    print("ok  Chief held the carry-on while voice mode heard the user, then went once")

    verify_resume_holds(ui1)
    verify_resume_lets_go(ui1)
    subprocess.run(["tmux", "-L", ui1.tmux_socket, "kill-session", "-t", "mc-uitest-wait"], capture_output=True)
    assert ui1.action("floor", to="center")["ok"]  # the steps after this one start upstairs, as before


CHIEF_ACTS = r"""
import json, pathlib, subprocess, sys, time
PANE, OUT = @PANE@, @OUT@
log = []

def pane(*a):
    r = subprocess.run([sys.executable, PANE, *a], capture_output=True, text=True)  # the env chat.py gave Chief, nothing added
    log.append([list(a), r.returncode, r.stdout, r.stderr[-600:]])
    pathlib.Path(OUT + ".tmp").write_text(json.dumps(log))  # how far it got
    return r.returncode, r.stdout

def tabs():
    return [t for w in json.loads(pane("app", "ls")[1])["windows"] for t in w["tabs"]]

def read(ses, seen):  # the terminal's text once `seen` is in it (or after 10 s)
    for _ in range(40):
        rc, text = pane("on", @HOST@, "capture", ses, "--unwrap")
        if rc == 0 and seen in text:
            break
        time.sleep(0.25)

try:
    first = tabs()[0]["tab"]
    new = json.loads(pane("app", "new", @WS@)[1])["now"]
    tab, ses = new["tab"], new["panes"][0]["session"]
    pane("app", "rename", tab, "audit tab")
    pane("app", "show", first)
    pane("app", "open", ses)
    pane("app", "split", ses, "--down")
    pane("app", "show", "0:99999")
    pane("app", "open", "no-such-place")
    read(ses, "")  # the page names a session before tmux has it
    pane("on", @HOST@, "send", ses, "--text", "echo up$((3+4))", "--enter")
    read(ses, "up7")  # its shell takes commands now: a prompt can show long before that
    pane("on", @HOST@, "send", ses, "--text", "echo one$((1+1));")
    read(ses, "$((1+1));")
    time.sleep(1)  # a ready shell that got an Enter has run it by then
    pane("on", @HOST@, "capture", ses, "--unwrap")
    pane("on", @HOST@, "key", ses, "Enter")
    read(ses, "one2")
    pane("on", "nowhere", "ls")
    pane("app", "ls")
    pane("app", "close", tab)
    pane("app", "ls")
except Exception as e:
    log.append([["crashed"], 1, "", repr(e)])
pathlib.Path(OUT + ".tmp").write_text(json.dumps(log))
pathlib.Path(OUT + ".tmp").rename(OUT)
"""


def verify_chief_acts(ui1: uitest.UITestSession, ws: str = "fix-auth", host: str = "local") -> None:
    """Chief works the Basement for real (#961): the agent chat.py started runs `pane.py app …` and `pane.py on HOST …`, the app
    does each and answers with what its terminal page shows, and one that can't be done fails the command."""
    bindir, out = ui1.root / "bin", ui1.root / "chief-acts.json"
    code = CHIEF_ACTS.replace("@PANE@", repr(str(ROOT / "scripts" / "pane.py"))).replace("@OUT@", repr(str(out)))
    code = code.replace("@WS@", repr(ws)).replace("@HOST@", repr(host))
    (bindir / "chief-acts.py").write_text(code)
    part = Path(f"{out}.tmp")
    for f in (out, part):
        f.unlink(missing_ok=True)
    assert ui1.action("sendChat", text="uitest-chief-acts: try the Basement")["ok"]
    began = moved = time.time()
    while not out.exists() and time.time() - moved < 60 and time.time() - began < 600:  # 60 s since its last command: a loaded Mac is slow, not stuck
        time.sleep(0.2)
        with contextlib.suppress(FileNotFoundError):  # not there yet, or just renamed to `out`
            moved = max(moved, part.stat().st_mtime)
    assert out.exists(), f"Chief's commands stopped: {part.read_text()[-3000:] if part.exists() else ui1.state().get('lastChatText')!r}"
    log = json.loads(out.read_text())
    shown = "\n".join(f"{' '.join(a)} -> {rc} {o[-300:]} {e}" for a, rc, o, e in log)
    print(shown, flush=True)

    def of(*a: str) -> tuple[int, str, str]:
        return next((rc, o, e) for args, rc, o, e in log if args[:len(a)] == list(a))

    assert log[-1][0] == ["app", "ls"], shown
    assert all(of("app", op)[0] == 0 for op in ("new", "rename", "show", "open", "split", "close")), shown
    now = json.loads(of("app", "new")[1])["now"]
    assert now["ws"].endswith("/" + ws) and now["host"] == host, shown
    assert now["tab"] not in [t["tab"] for w in json.loads(log[0][2])["windows"] for t in w["tabs"]], shown
    assert json.loads(of("app", "rename")[1])["now"]["name"] == "audit tab", shown
    asked = next(a[2] for a, *_ in log if a[:2] == ["app", "show"])
    assert json.loads(of("app", "show")[1])["now"]["tab"] == asked != now["tab"], shown
    assert json.loads(of("app", "open")[1])["now"]["tab"] == now["tab"], shown
    both = json.loads(of("app", "split")[1])["now"]
    assert both["tab"] == now["tab"] and len(both["panes"]) == 2, shown
    assert of("app", "show", "0:99999")[0] == 1 and "no tab has that id" in of("app", "show", "0:99999")[2], shown
    assert of("app", "open", "no-such-place")[0] == 1 and "within 8 s" in of("app", "open", "no-such-place")[2], shown
    assert of("on", "nowhere")[0] == 1 and "no such host" in of("on", "nowhere")[2], shown
    assert all(rc == 0 for a, rc, _, _ in log if a[:3] in (["on", host, "send"], ["on", host, "key"])), shown
    entered = next(i for i, (a, *_) in enumerate(log) if a[:3] == ["on", host, "key"])
    waiting, ran = ([o for a, _, o, _ in half if a[:3] == ["on", host, "capture"]][-1] for half in (log[:entered], log[entered:]))
    assert "up7" in waiting and "$((1+1));" in waiting and "one2" not in waiting, waiting  # typed whole, its `;` too, and left for the user to check
    assert "$((1+1));" in ran and "one2" in ran, ran  # and run by the Enter
    last = [json.loads(o) for a, _, o, _ in log if a == ["app", "ls"]][-2:]
    ids = [[t["tab"] for w in ls["windows"] for t in w["tabs"]] for ls in last]
    assert now["tab"] in ids[0] and now["tab"] not in ids[1], shown
    wait_state(ui1, lambda s: s["lastChatText"] == "Did it." and not s["coreBusy"], "Chief's reply ends")
    assert ui1.action("floor", to="center")["ok"]  # the steps after this one start upstairs, as before
    print("ok  Chief listed, opened, named, split, typed in and closed Basement terminals, and was told what failed")


def _outside_claude(ui1: uitest.UITestSession, ws: str) -> tuple[int, int]:
    """A claude on a terminal of its own (another ADE's, a plain one), not under our tmux, idle at its prompt: its tty last
    printed 2 minutes ago (past ade_basement.EXTERNAL_BUSY_S). Only this driver holds its pty: a killed driver hangs it up."""
    fake = fake_claude(ui1)
    pid, fd = pty.fork()
    if pid == 0:  # pragma: no cover - the child
        os.chdir(ws)
        os.execv(fake, [fake])
    tty = ""
    for _ in range(50):
        tty = subprocess.run(["ps", "-o", "tty=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        if tty.startswith("tty"):
            break
        time.sleep(0.1)
    then = time.time() - 120
    os.utime(f"/dev/{tty}", (then, then))
    return pid, fd


def _typed(ui1: uitest.UITestSession, ws: str) -> dict:
    """{pane id: what it shows} for the Basement's tmux panes in the worktree: a resume or continue is typed at the shell's
    prompt (a short command never sits in the page's p.run)."""
    tm = ["tmux", "-L", ui1.tmux_socket]
    rows = subprocess.run([*tm, "list-panes", "-a", "-F", "#{pane_id}\t#{pane_current_path}"], capture_output=True, text=True).stdout
    ids = [i for i, _, d in (r.partition("\t") for r in rows.splitlines()) if os.path.realpath(d) == ws]
    return {i: subprocess.run([*tm, "capture-pane", "-pJ", "-t", i], capture_output=True, text=True).stdout for i in ids}


def verify_run_looks(ui: uitest.UITestSession, shot_dir: Path) -> None:
    """A run's steps (RunLooks.swift): dots before the first, a card stack however long a step runs, a line map for steps at the same
    time and the agents' screens it read; a real click on the map shows the step under it."""
    n = ui.state()["chatMsgCount"]
    runs = (("stack", "stack", ()), ("parallel", "stack", ()), ("long", "stack", ()), ("reply", "", ()))
    # Phosphor lists its steps whatever they are; "asked" and "count" are the reply to the run before them
    new = (("think", "stack", ()), ("parallel", "line", (2, 3)), ("screens", "screens", ()), ("ask", "screens", ()), ("asked", "", ()), ("ask", "screens", ()), ("count", "", ()))
    for style, to, look, picks in [("default", *r) for r in (*new, *(r for r in runs if r[0] != "parallel"))] + [("phosphor", *r) for r in runs]:
        if to not in ("reply", "asked", "count"):  # a reply ends the run on show
            assert ui.action("runDemo", to="off", look=style)["ok"]
        assert ui.action("runDemo", to=to)["ok"]
        wait_state(ui, lambda s, look=look: s["runLook"] == look and s["runPicked"] == -1, f"the {to} look, {style}")
        time.sleep(1.3 if look == "screens" else 0.5)  # the cards settle (drawer, 320 ms), the four windows come up 240 ms apart
        if picks:  # the map's middle is between two stops
            press(ui, "click:id:runLine@dashboard")
            wait_state(ui, lambda s, picks=picks: s["runPicked"] in picks, f"a click on the {to} run picks one of {picks}")
        shot = shot_dir / f"chat-run-{to}{"" if style == "default" else "-" + style}.png"
        assert ui.screenshot(shot, window="dashboard")["ok"], shot.name
        assert_png(shot)
        if picks:
            press(ui, "key:escape@dashboard")
            wait_state(ui, lambda s: s["runPicked"] == -1, "Escape puts the picked step away")
    assert ui.action("runDemo", to="off", look="default")["ok"]
    assert ui.action("runDemo", to="ask")["ok"]
    wait_state(ui, lambda s: s["runLook"] == "screens", "the agents' screens again")
    time.sleep(1.3)
    assert ui.action("floor", to="center")["ok"]
    landed(ui, True, "Center, before the windows are clicked")
    press(ui, "click:id:runPane@dashboard")  # a bare tmux pane's window: only a picture
    time.sleep(0.5)
    assert ui.state()["runLook"] == "screens"
    landed(ui, True, "still in Center after a click on a bare pane's window")
    press(ui, "click:id:runAsk@dashboard")  # the window of the agent that asks: down to its terminal
    landed(ui, False, "down to the Basement from an agent's window")
    ui.wait_for("terminal", f"window.term && term.focusInfo().path === {str(ui.root / 'worktrees' / 'fix-auth')!r}", timeout=10)
    assert ui.action("floor", to="center")["ok"]
    landed(ui, True, "Center, at rest")
    assert ui.action("runDemo", to="off", look="default")["ok"]
    wait_state(ui, lambda s: s["chatMsgCount"] == n and not s["coreBusy"], "the chat as it was")
    print("ok  a run shows as a card stack, and stays one when a step runs long")
    print("ok  dots before a run's first step, a line map for steps at the same time, and an agent's window opens its terminal")


def _wait_typed(ui1: uitest.UITestSession, ws: str, text: str, why: str) -> None:
    deadline = time.time() + 10
    while not any(text in t for t in _typed(ui1, ws).values()):
        assert time.time() < deadline, f"{why}: {_typed(ui1, ws)!r}"
        time.sleep(0.2)


def _basement_click(ui1: uitest.UITestSession, name: str, ws: str, tip: str) -> dict:
    """A real click on the workspace page's Basement button (its tooltip says what it'll do), down to the Basement on that
    worktree; its panes there before the click."""
    assert ui1.action("floor", to="center")["ok"]
    landed(ui1, True, "Center, to click its Basement button")
    before = _typed(ui1, ws)
    ui1.eval("dashboard", f"openPage({name!r})")
    sel = f"#bar button[title={json.dumps(tip)}]"
    ui1.wait_for("dashboard", f"Boolean(document.querySelector({sel!r}))", timeout=15)
    assert ui1.native_click("dashboard", sel)["ok"]
    landed(ui1, False, "down to the Basement")
    ui1.wait_for("terminal", f"window.term && term.focusInfo().path === {ws!r}", timeout=10)
    ui1.eval("dashboard", "closePage()")
    return before


def _connect(ui1: uitest.UITestSession, ws: str) -> dict:
    """The card's Connect, from a real right click on the workspace's sidebar row (its tree info asked anew): {disabled, title}."""
    row = f"#tree .ws[data-k={json.dumps('w' + ws)}]"
    ui1.wait_for("terminal", f"Boolean(document.querySelector({row!r}))", timeout=10)
    asked = ui1.eval("terminal", "Date.now()")["result"]
    assert ui1.native_click("terminal", row, right=True)["ok"]
    ui1.wait_for("terminal", f"cardWs === {ws!r} && (facts.get({ws!r})?.at || 0) >= {asked} && Boolean(document.querySelector('#card .conn'))", timeout=15)
    return ui1.eval("terminal", "(() => { const b = document.querySelector('#card .conn'); return {disabled: b.disabled, title: b.title} })()")["result"]


def _page_connect(ui1: uitest.UITestSession, name: str) -> tuple[str, dict]:
    """The workspace page's Connect (the Agents view's session controls, issue 432), upstairs: (its selector, {disabled, title})."""
    assert ui1.action("floor", to="center")["ok"]
    landed(ui1, True, "Center, to click its page's Connect")
    ui1.eval("dashboard", f"openPage({name!r})")
    sel = "#wp-conn-" + ui1.eval("dashboard", f"cssId({name!r})")["result"]
    ui1.wait_for("dashboard", f"Boolean(document.querySelector({sel!r}))", timeout=15)
    return sel, ui1.eval("dashboard", f"(() => {{ const b = document.querySelector({sel!r}); return {{disabled: b.disabled, title: b.title}} }})()")["result"]


def verify_outside_idle_agent(ui1: uitest.UITestSession) -> None:
    """#364: the Basement ran claude in add-metrics before, and a claude open outside our tmux sits idle at its prompt there.
    The Center's Basement button (a real click) never types `claude --continue` beside it, and our own live session there
    still attaches; the card's Connect is disabled. Once it exits, the button continues it at the next snapshot, and
    Connect resumes it the next time the card opens."""
    name, sid = "add-metrics", "36400000-0000-4000-8000-000000000364"  # sid: Connect's, the newest claude transcript there
    ws, ctl = ui1.eval("dashboard", f"[pathOf({name!r}), pathOf('fix-auth')]")["result"]
    rec = ui1.home / "last_agent.json"
    orig = json.loads(rec.read_text()) if rec.exists() else {}
    seed = {"harness": "claude", "used": int(time.time() * 1000)}
    recs = {**orig, ctl: {**seed, "harness": "codex"}}  # the control: only this seed gives fix-auth a codex continue
    proj = Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", ws)  # dash.py _claude_latest_session's
    tm = ["tmux", "-L", ui1.tmux_socket]
    try:
        pid, fd = _outside_claude(ui1, ws)
        try:
            rec.write_text(json.dumps({**recs, ws: seed}))
            proj.mkdir(parents=True, exist_ok=True)
            (proj / f"{sid}.jsonl").write_text("{}\n")
            poke_stream(ui1)
            # one snapshot with the seeds in, the outside claude idle (`done`, not working: the old guard) and no continue
            ui1.wait_for("dashboard", f"puckOf('fix-auth').resume?.harness === 'codex' && puckOf({name!r}).agent?.state === 'done'"
                                      f" && JSON.stringify(puckOf({name!r}).resume) === '{{}}'", timeout=20)
            before = _basement_click(ui1, name, ws, "Open this workspace in the Basement (B1)")
            time.sleep(2)  # a continue is typed as its tab opens
            after = _typed(ui1, ws)
            assert after and not any("claude" in t for t in after.values()), f"claude typed beside the idle outside one: {after!r}"
            print(f"ok  an idle outside claude: the Basement button (a real click) shows a plain shell ({len(after.keys() - before.keys())} new"
                  " pane(s)), never `claude --continue` beside it")

            c = _connect(ui1, ws)
            assert c["disabled"] and c["title"].startswith("Its agent is still running outside"), c
            tabs = ui1.eval("terminal", "tabs.length")["result"]
            assert ui1.native_click("terminal", "#card .conn")["ok"]
            time.sleep(0.5)
            assert ui1.eval("terminal", "tabs.length")["result"] == tabs, "a disabled Connect opened a tab"
            assert ui1.key("terminal", "escape")["ok"]
            print("ok  the card's Connect (a real right click, then a click): disabled while the outside claude is open")

            ui1.wait_for("dashboard", f"puckOf({name!r}).agent?.session_id === {sid!r} && puckOf({name!r}).outside === true", timeout=20)
            sel, pc = _page_connect(ui1, name)
            assert pc["disabled"] and pc["title"].startswith("Its agent is still open outside Greenlight"), pc
            before = _typed(ui1, ws)
            assert ui1.native_click("dashboard", sel)["ok"]
            time.sleep(1)
            landed(ui1, True, "a disabled Connect stays upstairs")
            after = _typed(ui1, ws)
            assert not any("--resume" in t for t in after.values()) and after.keys() == before.keys(), f"Connect resumed beside it: {after!r}"
            ui1.eval("dashboard", "closePage()")
            print("ok  the Agents view's Connect (its page, a real click): disabled while the outside claude is open, nothing resumed")

            ui1._seed_pane("mc-uitest-own", ws, "✳ Claude", "  ❯ \\n", wait_for="❯", exe=fake_claude(ui1))
            rec.write_text(json.dumps({**recs, ws: {**seed, "session": "mc-uitest-own"}}))
            poke_stream(ui1)
            ui1.wait_for("dashboard", f"puckOf({name!r}).resume?.session === 'mc-uitest-own'", timeout=20)
            # first: the Basement's focus is still the plain shell the button opened above, so this wait is Connect's own
            assert ui1.eval("terminal", "cur.focus?.session")["result"] != "mc-uitest-own"
            sel, pc = _page_connect(ui1, name)
            assert not pc["disabled"] and "running session in the Basement" in pc["title"], pc
            assert ui1.native_click("dashboard", sel)["ok"]
            landed(ui1, False, "Connect: down to the Basement")
            ui1.wait_for("terminal", "cur.focus?.session === 'mc-uitest-own'", timeout=10)
            assert not any("--resume" in t for t in _typed(ui1, ws).values()), "Connect resumed beside our own live session"
            ui1.eval("dashboard", "closePage()")
            print("ok  our own live session: the Agents view's Connect (a real click) attaches to it in the Basement")
            _basement_click(ui1, name, ws, "Attach to its Claude Code session in the Basement (B1)")
            ui1.wait_for("terminal", "cur.focus?.session === 'mc-uitest-own'", timeout=10)
            subprocess.run([*tm, "kill-session", "-t", "mc-uitest-own"], capture_output=True)
            rec.write_text(json.dumps({**recs, ws: seed}))
            print("ok  our own live session beside the idle outside claude: the Basement button still attaches")
        finally:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            os.close(fd)
        poke_stream(ui1)
        ui1.wait_for("dashboard", f"puckOf({name!r}).resume?.harness === 'claude' && !puckOf({name!r}).resume.session", timeout=20)
        ui1.wait_for("dashboard", f"!puckOf({name!r}).outside", timeout=20)
        _, pc = _page_connect(ui1, name)  # before anything is typed there: no agent of ours runs in it yet
        assert not pc["disabled"] and pc["title"].endswith(f"claude --resume {sid}"), pc
        ui1.eval("dashboard", "closePage()")
        print("ok  once it exits, the Agents view's Connect offers `claude --resume` again")
        _basement_click(ui1, name, ws, "Continue its last Claude Code session in the Basement (B1)")
        _wait_typed(ui1, ws, "claude --continue", "once the outside claude exited, the button didn't continue it")
        print("ok  once the outside claude exits, the next snapshot's Basement button continues it (`claude --continue`)")
        c = _connect(ui1, ws)
        assert not c["disabled"] and c["title"].endswith(f"claude --resume {sid}"), c
        assert ui1.native_click("terminal", "#card .conn")["ok"]
        _wait_typed(ui1, ws, f"claude --resume {sid}", "Connect didn't resume its session")
        print("ok  the card opened again: Connect resumes its session in a new tab")
    finally:
        shutil.rmtree(proj, ignore_errors=True)  # named for this run's tempdir, in the real ~/.claude: first
        with contextlib.suppress(OSError):  # gone when a killed driver's teardown took the tempdir
            rec.write_text(json.dumps(orig))
    assert ui1.action("floor", to="center")["ok"]


def verify_resume_holds(ui1: uitest.UITestSession) -> None:
    """Chief's pointing reply also had a call denied: the carry-on waits while that approval is pending, then while
    Approve & run's turn runs (a real click in the Decision Queue), and goes once that turn ends."""
    _resume_point(ui1, "approval", ask="uitest-console-deny")
    s = wait_state(ui1, lambda s: s.get("pendingApproval") is True, "the denied call waits for approval")
    n0 = s["chatMsgCount"]
    _resume_agent(ui1, "working")
    _two_more_snapshots(ui1)
    s = ui1.state()
    assert s["chatMsgCount"] == n0 and s["pendingApproval"] and s.get("pointed", {}).get("moved") == "working", (s["chatMsgCount"], n0, s.get("pointed"))
    print("ok  the carry-on held while Chief's denied call waited for approval")

    assert ui1.action("floor", to="center")["ok"]
    press(ui1, "queue")
    row = '.dqrow[data-key^="a:"]'
    ui1.wait_for("dashboard", f"ui.dq.open && Boolean(document.querySelector({row!r}))", timeout=10)
    assert ui1.native_click("dashboard", row)["ok"]
    ui1.wait_for("dashboard", "(document.getElementById('dq-active')?.dataset.key || '').startsWith('a:')", timeout=5)
    for _ in range(2):  # a risky call arms first: the second click confirms
        assert ui1.native_click("dashboard", '#dq-active .dqa button[data-i="0"]')["ok"]
        time.sleep(0.5)
        if not ui1.state()["pendingApproval"]:
            break
    s = wait_state(ui1, lambda s: s["coreBusy"] and not s["pendingApproval"], "Approve & run's turn runs")
    _two_more_snapshots(ui1)  # while the stub's turn waits for its release file
    s = ui1.state()
    assert s["coreBusy"] and s["lastChatText"] != RESUMED and s.get("pointed", {}).get("moved") == "working", (s["lastChatText"], s.get("pointed"))
    (ui1.root / "bin" / "approved").touch()  # the turn ends
    ui1.eval("dashboard", "dqClose(true)")
    _resume_carried(ui1, n0)
    print("ok  the carry-on held behind Approve & run's turn (clicked in the queue), then went once it ended")


def verify_resume_lets_go(ui1: uitest.UITestSession) -> None:
    """Each after the user answered in the pane: a pointer 10 minutes old, a newer message typed in the composer that dwim
    answers itself, and one spoken (a voice command alone keeps it): Chief never carries on."""
    _resume_point(ui1, "aged")
    assert ui1.action("agePointed", secs=601)["pointed"] is True  # the clock, not a real 10-minute wait
    poke_stream(ui1)
    wait_state(ui1, lambda s: not s.get("pointed"), "a 10-minute-old pointer lets go on the next snapshot")
    _resume_silent(ui1, "10 minutes on")
    print("ok  a pointer 10 minutes old lets go: no carry-on")

    nothing = ("Nothing to do", "Applying: unpark")  # dwim.py's own answer (a no-op: add-metrics isn't parked), never Chief's
    _resume_point(ui1, "composer")
    assert ui1.action("floor", to="center")["ok"]
    landed(ui1, True, "Center, at rest")
    for left in (2, 1, 0):  # a click landing as the ride settles can lose the keys to the page (keysAway's async blur, on main too)
        try:
            composer_keys(ui1)
            break
        except AssertionError:
            if not left:
                raise
            time.sleep(1)
    press(ui1, *[f"key:{c}@dashboard" for c in "unpark add-metrics"], "key:return@dashboard")
    s = wait_state(ui1, lambda s: s["lastChatText"].startswith(nothing), "dwim answered the composer's board command")
    assert not s["coreBusy"], "the board command went to Chief"
    _resume_silent(ui1, "a newer message typed in the composer")
    print("ok  a board command typed in the composer (Return; dwim answers it alone) lets go: no carry-on")

    _resume_point(ui1, "voice")
    captions = ui1.action("voiceDemo", to="off")["captions"]
    r = ui1.action("voiceTurn", text="captions off")  # a voice command isn't a newer message
    assert r["ok"] and ui1.state().get("pointed", {}).get("typed") is True, ui1.state().get("pointed")
    if r["captions"] != captions:
        ui1.action("voiceCaptions")
    assert ui1.action("voiceTurn", text="unpark add-metrics")["ok"]
    s = wait_state(ui1, lambda s: s["lastChatText"].startswith(nothing), "dwim answered the spoken board command")
    assert not s["coreBusy"], "the spoken board command went to Chief"
    _resume_silent(ui1, "a newer message said")
    print("ok  a voice command keeps the pointer; a spoken board command dwim answers lets go: no carry-on")


def verify_dashboard_min_width(ui1: uitest.UITestSession) -> None:
    """Dashboard keeps 801pt min-width with chat open, shrinks to 682pt with chat hidden, and widens again when chat reopens."""
    r = ui1.action("resize", window="dashboard", width=682, height=520)
    assert r["ok"] and r["width"] >= 801, f"dashboard shrank below 801pt with chat open: {r}"
    r = ui1.action("toggleChat")
    assert r["ok"] and not r["chatShown"], r
    r = ui1.action("resize", window="dashboard", width=682, height=520)
    assert r["ok"] and r["width"] == 682, f"dashboard failed to shrink with chat hidden: {r}"
    r = ui1.action("toggleChat")
    assert r["ok"] and r["chatShown"], r
    st = ui1.state()
    assert st["ok"] and st["windows"]["dashboard"]["width"] >= 801, f"dashboard did not expand when chat reopened: {st['windows']['dashboard']}"
    ui1.action("resize", window="dashboard", width=1280, height=800)
    print("ok  dashboard min-width protects 320pt chat pane when open and allows 682pt when hidden")


def verify_resize_rescan_and_settings(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """Verify dashboard viewport resize (small -> large), rescan, and Settings open/screenshot/close."""
    r_small = ui1.action("resize", window="dashboard", width=860, height=520)
    assert r_small["ok"] and r_small["width"] <= 900 and r_small["height"] <= 560, r_small
    time.sleep(0.15)
    s_small = shot_dir / "center-small.png"
    r_ss = ui1.screenshot(s_small, window="dashboard")
    assert r_ss["ok"], r_ss
    assert_png(s_small)

    r_large = ui1.action("resize", window="dashboard", width=1360, height=900)
    # Headless macOS CI displays clamp window height to the visible screen (~674px on 1024x768).
    assert r_large["ok"] and r_large["width"] >= 1300 and r_large["height"] > r_small["height"], r_large
    time.sleep(0.15)

    assert ui1.action("rescan")["ok"]
    ui1.wait_for("dashboard", "document.querySelectorAll('#main .cell').length >= 2", timeout=15)
    print(f"ok  Viewport resize ({r_small['width']}x{r_small['height']} -> {r_large['width']}x{r_large['height']}) + rescan verified")

    r_open = ui1.action("openSettings")
    assert r_open["ok"] and r_open["settingsOpen"], r_open
    time.sleep(0.3)
    s_settings = shot_dir / "settings.png"
    r_set = ui1.screenshot(s_settings, window="settings")
    assert r_set["ok"], r_set
    assert_png(s_settings)
    for tab, slug in (("Chat & voice", "chat"), ("Terminal", "terminal"), ("Automation", "automation")):
        r_tab = ui1.action("openSettings", tab=tab)
        assert r_tab["ok"] and r_tab.get("tab") == tab, r_tab
        time.sleep(0.2)
        s_tab = shot_dir / f"settings-{slug}.png"
        assert ui1.screenshot(s_tab, window="settings")["ok"]
        assert_png(s_tab)
    for to, want in (("17", 17), (15, 15), ("99", 17), ("12.6", 13), ("13", 13)):  # Text size: string or number, whole, clamped
        r_ts = ui1.action("textSize", to=to)
        assert r_ts["ok"] and r_ts["size"] == want, (to, r_ts)
    assert not ui1.action("textSize", to="abc")["ok"]
    # Microphone & speakers: a mic that's unplugged keeps its name and gives way to the default; the fake device list is --uitest's
    # A long name: a pop-up is as wide as its longest item, so the picker cuts it (pickName) rather than widen the window
    r_pick = ui1.action("audioPick", to="input", text="gone-uid\nConference headset with a deliberately long device name")
    assert r_pick["ok"] and r_pick["route"] == "missing", r_pick
    assert ui1.action("audioPick", to="output", text="test-spk")["route"] == "picked"
    assert ui1.action("openSettings", tab="Chat & voice")["ok"]
    assert ui1.action("scroll", window="settings", height=700)["ok"]  # the section sits below the Model box
    time.sleep(0.2)
    s_audio = shot_dir / "settings-chat-audio-unplugged.png"
    assert ui1.screenshot(s_audio, window="settings")["ok"]
    assert_png(s_audio)
    r_narrow = ui1.action("resize", window="settings", width=560, height=460)
    assert r_narrow["ok"] and r_narrow["width"] == SETTINGS_MIN_W, r_narrow  # minSize 820x460
    assert ui1.action("openSettings", tab="Chat & voice")["ok"]
    time.sleep(0.2)
    s_narrow = shot_dir / "settings-narrow.png"
    assert ui1.screenshot(s_narrow, window="settings")["ok"]
    assert_png(s_narrow)
    assert ui1.action("audioPick", to="input", text="")["route"] == "system"
    assert ui1.action("audioPick", to="output", text="")["route"] == "system"
    r_close = ui1.action("closeSettings")
    assert r_close["ok"] and r_close["settingsOpen"] is False, r_close
    wait_state(ui1, lambda s: s.get("settingsOpen") is False, desc="settings closed")
    print(f"ok  Settings open/tabs/screenshot/close verified ({r_set['width']}x{r_set['height']}, {r_set['bytes']} bytes)")


GEMINI_MISSING = "A saved Gemini voice Google has since dropped from its voice list"


def verify_gemini_settings(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """Settings › Chat & voice with Gemini Live (#333): its key and voice rows at the minimum width and 900pt, light and dark, with the longest
    voice picked, the default, and a saved voice no longer listed (it reads as the default). The window never grows past its width."""
    states = (("Zubenelgenubi", "Zubenelgenubi", "longest"), ("Puck", "Puck", "default"), (GEMINI_MISSING, "Puck", "missing"))
    for width in (SETTINGS_MIN_W, 900):
        for theme in ("light", "dark"):
            assert ui1.action("setAppearance", to=theme)["ok"]
            for saved, shown, slug in states:
                r = ui1.action("speechPick", to="gemini", text=saved)
                assert r["ok"] and r["kind"] == "gemini" and r["voice"] == shown, r
                assert ui1.action("openSettings", tab="Chat & voice")["ok"]
                r = ui1.action("resize", window="settings", width=width, height=720)
                assert r["ok"] and r["width"] == width, r
                assert ui1.action("scroll", window="settings", height=GEMINI_ROWS_Y)["ok"]
                time.sleep(0.3)
                shot = shot_dir / f"settings-gemini-{width}-{theme}-{slug}.png"
                r = ui1.screenshot(shot, window="settings")
                assert r["ok"] and r["width"] == width, (shot.name, r)  # a pop-up as wide as its longest item never widens the window
                assert_png(shot)
    assert ui1.action("speechPick", to="apple")["ok"]
    assert ui1.action("setAppearance", to="system")["ok"]
    assert ui1.action("closeSettings")["ok"]
    print(f"ok  Settings › Gemini Live key and voice rows at {SETTINGS_MIN_W}/900pt, light and dark: longest, default and missing voice")


LIVE_MISSING = "A saved GPT-Live voice OpenAI no longer lists"
LIVE_ROWS_Y = 1150  # frames Speaking voice, the GPT-Live 1.2 hint, OpenAI key, and GPT-Live voice rows


def verify_live_settings(ui: uitest.UITestSession, shot_dir: Path) -> None:
    """Settings › Chat & voice with OpenAI GPT-Live 1.2: pick via the real Speaking voice menu, check voice fallback, and capture light/dark."""
    def wait_fit(why: str, predicate) -> dict:
        deadline = time.monotonic() + 15
        while True:
            fit = ui.action("settingsFit")
            if fit["ok"] and fit["controls"] > 0 and predicate(fit):
                assert fit["width"] == SETTINGS_MIN_W and not fit["outside"], (why, fit)
                return fit
            assert time.monotonic() < deadline, (why, fit)
            time.sleep(0.1)

    assert ui.action("speechPick", to="apple")["ok"]
    assert ui.action("openSettings", tab="Chat & voice")["ok"]
    r = ui.action("resize", window="settings", width=SETTINGS_MIN_W, height=720)
    assert r["ok"] and r["width"] == SETTINGS_MIN_W, r
    wait_fit("Chat & voice rendered on Apple", lambda s: s["tab"] == "Chat & voice" and s["speech"] == "apple" and s["formKeys"] >= 7)

    # Real click on the Speaking voice picker (below the fold: id:speakingVoicePicker scrolls into the clip before opening the menu).
    press(ui, "pick:id:speakingVoicePicker=OpenAI GPT-Live 1.2@settings")
    wait_fit("picked OpenAI GPT-Live 1.2", lambda s: s["speech"] == "live" and s["speechVoice"] == "marin")

    # Longest voice ("meridian") and a dropped/stale saved liveVoice (falls back to default "marin").
    for saved, shown in (("meridian", "meridian"), (LIVE_MISSING, "marin"), ("marin", "marin")):
        r = ui.action("speechPick", to="live", text=saved)
        assert r["ok"] and r["kind"] == "live" and r["voice"] == shown, (saved, r)
    wait_fit("restored marin voice", lambda s: s["speech"] == "live" and s["speechVoice"] == "marin")

    for theme in ("light", "dark"):
        assert ui.action("setAppearance", to=theme)["ok"]
        assert ui.action("scroll", window="settings", height=LIVE_ROWS_Y)["ok"]
        time.sleep(0.3)
        wait_fit(f"GPT-Live 1.2 {theme}", lambda s: s["speech"] == "live" and s["speechVoice"] == "marin")
        shot = shot_dir / f"settings-live-{theme}.png"
        r = ui.screenshot(shot, window="settings")
        assert r["ok"] and r["width"] == SETTINGS_MIN_W, (shot.name, r)
        assert_png(shot)

    # Switch back via the real picker.
    press(ui, "pick:id:speakingVoicePicker=Apple@settings")
    wait_fit("switched back to Apple", lambda s: s["speech"] == "apple")
    assert ui.action("setAppearance", to="system")["ok"]
    assert ui.action("closeSettings")["ok"]
    print(f"ok  Settings › GPT-Live 1.2 real picker selection, voice fallback, and light/dark screenshots at {SETTINGS_MIN_W}pt")


GEMINI_ROWS_Y = 1250  # points down the Chat & voice pane to Voice mode's Speaking voice row (at 900pt it wraps less, so sits higher)
SETTINGS_MIN_W = 820  # app/Sources/App.swift settingsWindow.minSize: Repositories' three columns (#372)
SETTINGS_PANES = ("General", "Appearance", "Chat & voice", "Keyboard", "Terminal", "Hosts", "Updates",
                  "Automation", "Autonomy", "Projects", "Repositories", "Instructions", "Import", "Memory")
LONG_MODEL = ("OpenRouter Anthropic Claude Sonnet 5.5 Thinking Extended Beta", "opencode:openrouter/anthropic/claude-sonnet-5-5-thinking-extended-beta")
PICKER_MODELS = (("Claude Opus 5.5 (High) · agy", "agy:claude-opus-5-5-high"), ("Claude Opus 5.5 (Low) · agy", "agy:claude-opus-5-5-low"),
                 ("opencode/claude-opus-5-5", "opencode:opencode/claude-opus-5-5"), ("Claude Opus 4.8", "claude-opus-4-8"),
                 ("cloudflare-ai-gateway/deepseek/deepseek-v4-pro", "opencode:cloudflare-ai-gateway/deepseek/deepseek-v4-pro"))
GONE_MODEL = "opencode:gone/a-saved-model-opencode-no-longer-lists-under-a-long-id"
LONG_PROJECT = "WORKFLOW AUTOMATION PLATFORM INFRASTRUCTURE MONITORING SUITE"
SAVED_NARROW_SETTINGS = ["-NSWindow Frame settings", "100 100 620 600 0 0 1024 768"]  # the frame autosave, as the old 620 minimum let it be
LEGACY_SCROLLERS = ["-AppleShowScrollBars", "Always"]  # the scroll bar takes its width out of the pane; Automatic follows the pointing device
CUSTOM_STAGES = """# widgets lifecycle

1. `mr_open` — An MR exists for the branch.
2. `qa` — QA passed on a long-named check. Done: `label=qa-passed-on-the-staging-cluster`
3. `e2e` — The end-to-end suite passed. Done: `check=e2e-suite-on-every-supported-browser`
4. `demo` — You watched a demo. Done: `signoff` Run: `python3 scripts/demo.py --record --open-when-done` Owner: `reviewers` Phase: `verify`
5. `merge` — Mergeable.
"""  # Repositories' detail with your own stages: their fields are the pane's widest rows
FALLBACKS_Y = 0  # points down the Chat & voice pane to the chat model's row and its failovers: the pane's first


def settings_fit(ui: uitest.UITestSession, left: float, what: str) -> dict:
    """Nothing cut off: the sidebar's search field sits where it does in a wide window (content wider than the window is
    centred, so it starts left of the edge) and no native control runs past the window or its scroll clip's right edge."""
    r = ui.action("settingsFit")
    assert r["ok"] and r["controls"] > 0 and r["width"] == SETTINGS_MIN_W, (what, r)
    assert abs(r["minX"] - left) <= 0.5 and not r["outside"], (what, r)
    return r


def settings_panes_fit(ui: uitest.UITestSession, how: str) -> float:
    """Every pane at the minimum width, light and dark; the sidebar search field's x in a wide window, for settings_fit."""
    assert ui.action("openSettings", tab="General")["ok"]
    assert ui.action("resize", window="settings", width=1000, height=720)["width"] == 1000
    time.sleep(0.3)
    left = ui.action("settingsFit")["minX"]
    r = ui.action("resize", window="settings", width=400, height=720)
    assert r["ok"] and r["width"] == SETTINGS_MIN_W, r
    for theme in ("light", "dark"):
        assert ui.action("setAppearance", to=theme)["ok"]
        for tab in SETTINGS_PANES:
            assert ui.action("openSettings", tab=tab)["ok"]
            time.sleep(0.3)
            settings_fit(ui, left, f"{tab} {theme} {how}")
            if tab == "Automation":  # its scan schedule loads over dash.py; a failed load adds a banner (that pushed it 1pt wide)
                time.sleep(1.5)
                settings_fit(ui, left, f"{tab} {theme} {how}, schedule loaded")
            if tab == "Hosts" and theme == "dark":
                r_off = settings_fit(ui, left, f"{tab} {theme} {how}, test host off")
                assert "testHostToggle" in r_off["tags"] and r_off["testHostEnabled"] is False, r_off
                press(ui, "click:id:testHostToggle@settings")
                r_on = settings_fit(ui, left, f"{tab} {theme} {how}, test host on")
                assert r_on["testHostEnabled"] is True and "copyWakeCmd" in r_on["tags"], r_on
                press(ui, "click:id:copyWakeCmd@settings")
                settings_fit(ui, left, f"{tab} {theme} {how}, wake command copied")
                press(ui, "click:id:toggleWakeCmds@settings")
                settings_fit(ui, left, f"{tab} {theme} {how}, wake commands shown")
                press(ui, "click:id:toggleWakeCmds@settings")
                press(ui, "click:id:testHostToggle@settings")
                assert ui.action("settingsFit")["testHostEnabled"] is False
    return left


def verify_repo_subviews(ui: uitest.UITestSession, left: float, shot_dir: Path | None, how: str) -> None:
    """Repositories at the minimum width across every sub-view: custom stages, Auto-run with Resolve threads enabled,
    Rules, Prompts, Add repository, and a wide uppercase project name in the Project picker."""
    assert ui.home
    files = {
        ui.home / "lifecycles" / "widgets.md": CUSTOM_STAGES,
        ui.home / "autorun.json": json.dumps({"widgets": {"threads": 0}}),
        ui.home / "app-support" / "projects.json": json.dumps([{"id": "p-wide", "name": LONG_PROJECT, "repos": ["widgets"], "dirs": []}]),
    }
    saved = {p: (p.read_text() if p.exists() else None) for p in files}
    try:
        for p, text in files.items():
            p.parent.mkdir(exist_ok=True)
            p.write_text(text)
        assert ui.action("closeSettings")["ok"]  # drops the page, so these files load: an open repo isn't fetched again (#1054)
        assert ui.action("openSettings", tab="General")["ok"]
        assert ui.action("openSettings", path="widgets/stages")["ok"]
        deadline = time.time() + 15  # search field + each custom stage's key, requirement and done field
        while (r := ui.action("settingsFit"))["fields"] < 10 and time.time() < deadline:
            time.sleep(0.3)
        assert r["fields"] >= 10, (f"custom stages did not load ({how})", r)
        for y in (0, 400, 800):
            assert ui.action("scroll", window="settings", height=y)["ok"]
            time.sleep(0.3)
            settings_fit(ui, left, f"Repositories › widgets stages ({how}), {y}pt down")
            if shot_dir and y == 400:
                shot = shot_dir / f"settings-repo-stages-{SETTINGS_MIN_W}.png"
                assert ui.screenshot(shot, window="settings")["width"] == SETTINGS_MIN_W, shot.name
                assert_png(shot)
        # Auto-run with Resolve threads enabled (3 long gate options in Then)
        assert ui.action("openSettings", path="widgets/auto")["ok"]
        deadline = time.time() + 10
        while (r := ui.action("settingsFit"))["switches"] < 5 and time.time() < deadline:
            time.sleep(0.3)
        assert r["switches"] >= 5, (f"auto-run Resolve threads did not load ({how})", r)
        settings_fit(ui, left, f"Repositories › widgets auto-run ({how})")
        if shot_dir:
            shot = shot_dir / f"settings-repo-autorun-{SETTINGS_MIN_W}.png"
            assert ui.screenshot(shot, window="settings")["width"] == SETTINGS_MIN_W, shot.name
            assert_png(shot)
        # Rules tab
        assert ui.action("openSettings", path="widgets/rules")["ok"]
        time.sleep(0.3)
        settings_fit(ui, left, f"Repositories › widgets rules ({how})")
        # Prompts tab (5-option Button picker + Your own/Default picker)
        assert ui.action("openSettings", path="widgets/review")["ok"]
        time.sleep(0.3)
        settings_fit(ui, left, f"Repositories › widgets prompts ({how})")
        if shot_dir:
            shot = shot_dir / f"settings-repo-prompts-{SETTINGS_MIN_W}.png"
            assert ui.screenshot(shot, window="settings")["width"] == SETTINGS_MIN_W, shot.name
            assert_png(shot)
        # Config tab (.greenlight/config.json effective values & overrides)
        assert ui.action("openSettings", path="widgets/config")["ok"]
        deadline = time.time() + 10
        while (r := ui.action("settingsFit"))["fields"] < 3 and time.time() < deadline:
            time.sleep(0.3)
        assert r["fields"] >= 3, (f"repo config tab did not load ({how})", r)
        settings_fit(ui, left, f"Repositories › widgets config ({how})")
        if shot_dir:
            shot = shot_dir / f"settings-repo-config-{SETTINGS_MIN_W}.png"
            assert ui.screenshot(shot, window="settings")["width"] == SETTINGS_MIN_W, shot.name
            assert_png(shot)
        # Add repository form (Project picker + New project… button)
        assert ui.action("openSettings", path="+")["ok"]
        time.sleep(0.3)
        r = settings_fit(ui, left, f"Repositories › add repo ({how})")
        assert r["fields"] >= 2, (f"add repo form did not render ({how})", r)
        if shot_dir:
            shot = shot_dir / f"settings-repo-add-{SETTINGS_MIN_W}.png"
            assert ui.screenshot(shot, window="settings")["width"] == SETTINGS_MIN_W, shot.name
            assert_png(shot)
    finally:
        for p, prev in saved.items():
            if prev is None:
                p.unlink(missing_ok=True)
            else:
                p.write_text(prev)


def reflowed() -> None:
    """A change that moves a window's rows shows in its state a moment before SwiftUI takes clicks at the new places: a click in between
    is lost (7 failed CI jobs, 2026-12). Nobody clicks that fast."""
    time.sleep(0.5)


def verify_settings_controls(ui: uitest.UITestSession, shot_dir: Path) -> None:
    """Drive the native choices, links, disclosures and search by their actual hit targets and keyboard commands."""
    def wait_for_settings(why, predicate):
        deadline = time.monotonic() + 15
        while True:
            state = ui.action("settingsFit")
            if state["ok"] and predicate(state):
                assert not state["outside"], (why, state)
                return state
            assert time.monotonic() < deadline, (why, state)
            time.sleep(0.1)

    def click_form(n):
        press(ui, f"click:SettingsForm~{n}@settings")

    def capture(name):
        shot = shot_dir / f"settings-{name}.png"
        assert ui.screenshot(shot, window="settings")["ok"]
        assert_png(shot)

    assert ui.action("openSettings", tab="General")["ok"]
    assert ui.action("resize", window="settings", width=1000, height=720)["ok"]
    wait_for_settings("General rendered", lambda s: s["fields"] >= 2 and s["formKeys"] >= 6)
    for n, floor in enumerate(("greenlight", "basement", "pipe")):
        click_form(n)
        wait_for_settings(f"launch into {floor}", lambda s: s["launch"] == floor)
        if floor == "basement":
            assert ui.action("closeSettings")["ok"]
            assert ui.action("openSettings", tab="General")["ok"]
            wait_for_settings("reopen with Basement selected", lambda s: s["formKeys"] >= 6 and s["launch"] == "basement")
    capture("launch")
    click_form(-1)  # Keyboard shortcuts
    wait_for_settings("Keyboard link", lambda s: s["tab"] == "Keyboard" and s["fields"] == 1)
    press(ui, "click:SettingsSidebar~1@settings")
    wait_for_settings("Appearance rendered", lambda s: s["tab"] == "Appearance" and s["formKeys"] >= 10)
    click_form(2)  # Dark
    wait_for_settings("Dark selected", lambda s: s["appearance"] == "dark")
    click_form(5)  # Phosphor, after Forest and Night shift (§2.6)
    wait_for_settings("Phosphor selected", lambda s: s["theme"] == "phosphor")
    capture("appearance-phosphor-dark")
    click_form(8)  # Teal, after the three themes, Advanced colours and Signal
    picked = wait_for_settings("Teal selected", lambda s: s["accent"] == "teal")
    capture("appearance-dark")
    click_form(6)  # Advanced colours: a light and a dark well per key colour
    wait_for_settings("Advanced colours open", lambda s: s["formHeight"] >= picked["formHeight"] + 300)  # colour wells aren't key views
    # Low-contrast custom colours trigger the 4.5:1 warning; "Use the theme's colours" clears them via a real click.
    assert ui.action("restyle", colors=json.dumps({"dark": {"fg": "111111", "canvas": "121212"}}))["ok"]
    wait_for_settings("contrast warning shown", lambda s: "dark" in s.get("contrastWarning", "") and s["custom"])
    capture("appearance-advanced")
    press(ui, "click:id:resetCustomColors@settings")  # "Use the theme's colours" inside Advanced colours
    wait_for_settings("Use the theme's colours clears overrides", lambda s: not s["custom"] and not s.get("contrastWarning"))
    click_form(6)  # and closed again
    wait_for_settings("Advanced colours closed", lambda s: s["formHeight"] == picked["formHeight"] and s["formKeys"] == picked["formKeys"])
    reflowed()
    click_form(-3)  # Fonts, immediately before Terminal theme and Dashboard
    expanded = wait_for_settings("both font menus open", lambda s: s["formKeys"] >= picked["formKeys"] + 2)
    click_form(10)  # Show preview
    wait_for_settings("preview shown", lambda s: s["formHeight"] > expanded["formHeight"])
    assert ui.action("scroll", window="settings", height=260)["ok"]
    capture("appearance-preview")
    assert ui.action("textSize", to=17)["ok"]
    assert ui.action("restyle", colors=json.dumps({"dark": {"canvas": "102030"}}))["ok"]
    wait_for_settings("custom colour populated before reset", lambda s: s["custom"] == {"dark": {"canvas": "102030"}})
    reflowed()
    press(ui, "click:SettingsWindowView~0@settings")  # Reset appearance stays pinned while scrolling
    wait_for_settings("reset appearance", lambda s: s["accent"] == "signal" and s["appearance"] == "auto" and s["size"] == 13
                      and s["theme"] == "forest" and not s["custom"])

    press(ui, "find@settings")
    press(ui, *[f"key:{c}@settings" for c in "xyzzy"])
    wait_for_settings("only Clear search remains", lambda s: s["paneKeys"] == 1)
    capture("empty-search")
    press(ui, "key:return@settings")
    assert ui.action("settingsFit")["tab"] == "Appearance"
    press(ui, "key:escape@settings")
    wait_for_settings("Escape restores the list", lambda s: s["paneKeys"] == len(SETTINGS_PANES))
    press(ui, *[f"key:{c}@settings" for c in "dock"])
    wait_for_settings("only General matches", lambda s: s["paneKeys"] == 1)
    press(ui, "key:return@settings")
    wait_for_settings("Return opens the first result and clears search", lambda s: s["tab"] == "General" and s["paneKeys"] == len(SETTINGS_PANES))

    press(ui, "find@settings")
    press(ui, *[f"key:{c}@settings" for c in "subscriptions"])
    wait_for_settings("only Automation matches subscriptions", lambda s: s["paneKeys"] == 1)
    press(ui, "key:return@settings")
    wait_for_settings("subscriptions search opens Automation", lambda s: s["tab"] == "Automation" and s["paneKeys"] == len(SETTINGS_PANES))

    assert ui.action("openSettings", tab="Projects")["ok"]
    wait_for_settings("empty Projects has no form", lambda s: s["tab"] == "Projects" and s["paneKeys"] == len(SETTINGS_PANES) and not s["formKeys"])
    assert ui.action("openSettings", path="widgets/stages")["ok"]
    # all 13: Save and the host picker are off until every call is back, and a click by index before that means another stage after it
    closed = wait_for_settings("built-in stages loaded", lambda s: s["tab"] == "Repositories" and s["formKeys"] >= 13 and s["switches"] >= 4)
    click_form(2)  # a built-in lifecycle stage in the default fixture
    wait_for_settings("stage requirement and actions shown", lambda s: s["formHeight"] > closed["formHeight"] and s["buttons"] >= closed["buttons"] + 3)
    capture("stage-requirement")
    click_form(2)
    wait_for_settings("stage collapsed", lambda s: s["formHeight"] == closed["formHeight"] and s["buttons"] == closed["buttons"])
    assert ui.action("openSettings", path="not-cloned/config")["ok"]  # no checkout of it here: the tab says so and offers nothing to edit
    wait_for_settings("config refused", lambda s: "configRefused" in s["tags"] and s["fields"] == 1 and s["switches"] == 0)
    for theme in ("light", "dark"):
        assert ui.action("setAppearance", to=theme)["ok"]
        time.sleep(0.3)
        capture(f"repo-config-refused-{theme}")
    assert ui.action("setAppearance", to="auto")["ok"]

    assert ui.action("openSettings", path="+")["ok"]
    wait_for_settings("first repository without a project", lambda s: s["fields"] == 2 and s["formKeys"] == 3)
    press(ui, "find@settings", *[f"key:{c}@settings" for c in "repositories"])
    wait_for_settings("only Repositories matches", lambda s: s["paneKeys"] == 1)
    press(ui, "key:return@settings")
    wait_for_settings("reselecting keeps Add repository open", lambda s: s["paneKeys"] == len(SETTINGS_PANES) and s["fields"] == 2 and s["formKeys"] == 3)
    capture("first-repository")
    click_form(1)  # New project: after Choose…, which opens the system's folder picker and would block here
    wait_for_settings("new project appears in the picker", lambda s: s["formKeys"] == 4)
    assert ui.home
    projects = json.loads((ui.home / "app-support" / "projects.json").read_text())
    assert len(projects) == 1 and projects[0]["name"] == "New project", projects
    verify_add_repository(ui)
    assert ui.action("closeSettings")["ok"]
    print("ok  Settings launch and appearance choices, links, fonts, preview, reset, search, built-in stages and first project")


def verify_add_repository(ui: uitest.UITestSession) -> None:
    """The open Add repository form takes a folder and registers it, or no scan ever looks in it; a bare name is refused."""
    assert ui.home and ui.root
    repo = ui.root / "repos" / "first-repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    registered = ui.home / "repos.json"
    projects_file = ui.home / "app-support" / "projects.json"
    before = json.loads(registered.read_text())
    before_projects = projects_file.read_text()

    def submit(text: str) -> None:
        press(ui, "find@settings")
        time.sleep(0.5)  # Find moves the keyboard on a later turn: a Tab right behind it is lost
        press(ui, "key:tab@settings")  # to the form's first text field, its text selected
        time.sleep(0.5)
        press(ui, *[f"key:{c}@settings" for c in text], "key:return@settings")

    try:
        submit("first-repo")
        time.sleep(1.5)
        assert ui.action("settingsFit")["fields"] == 2, "a bare name closed the form"
        assert json.loads(registered.read_text()) == before
        submit(str(repo))
        deadline = time.time() + 20
        now, projects = [], []
        while time.time() < deadline:
            now = json.loads(registered.read_text())
            projects = json.loads(projects_file.read_text())
            if str(repo.resolve()) in now and projects and projects[0].get("repos") == ["first-repo"]:
                break
            time.sleep(0.3)
        assert set(now) == {*before, str(repo.resolve())}, now
        assert projects[0]["repos"] == ["first-repo"], projects
    finally:
        registered.write_text(json.dumps(before))
        projects_file.write_text(before_projects)


def verify_repo_config_typing(ui: uitest.UITestSession, shot_dir: Path) -> None:
    """Settings › Repositories › Config typed a key at a time (#785): Save, then Reset, appear beside the field without it losing
    the keyboard or its text. 1000pt is the one width of the three where their room once decided the row's layout."""
    assert ui.home and ui.root
    main = ui.root / "repos" / "widgets" / ".greenlight"
    main.mkdir(exist_ok=True)
    (main / "config.json").write_text(json.dumps({"name": "Widgets"}))

    def saved() -> list:
        return [json.loads(f.read_text()).get("name") for f in (ui.home / "repos").glob("*.json")]

    def focus_name(width: int) -> None:
        press(ui, "find@settings")
        time.sleep(0.5)  # Find moves the keyboard on a later turn: a Tab right behind it is lost
        press(ui, "key:tab@settings")  # to the form's first text field, `name`, its text selected
        time.sleep(0.5)
        assert ui.action("composerText", window="settings", text="")["ok"], f"Tab reached no field at {width}pt"

    def type_and_save(text: str, how: str) -> None:
        for n, c in enumerate(text, 1):
            press(ui, f"key:{c}@settings")
            time.sleep(0.4)  # a SwiftUI pass between two keys, as between a person's
            assert ui.action("composerText", window="settings", text="")["ok"], f"the field lost the keyboard after {text[:n]!r} ({how})"
        assert ui.action("settingsFit")["paneKeys"] == len(SETTINGS_PANES), f"typed into the search field, not the form ({how})"
        shot = shot_dir / f"settings-repo-config-typing-{how}.png"
        assert ui.screenshot(shot, window="settings")["ok"]
        assert_png(shot)
        deadline = time.time() + 20
        while saved() != [text] and time.time() < deadline:
            press(ui, "key:return@settings")  # again if it was ignored: the store takes no save while another call is out
            time.sleep(1.5)
        assert saved() == [text], (how, saved())

    try:
        for width in (1000, SETTINGS_MIN_W, 1400):
            assert ui.action("closeSettings")["ok"]  # drops the page, so each width loads the repo afresh: an open one isn't fetched again (#1054)
            assert ui.action("openSettings", tab="General")["ok"]
            assert ui.action("resize", window="settings", width=width, height=720)["width"] == width
            assert ui.action("openSettings", path="widgets/config")["ok"]
            deadline = time.time() + 25
            while (r := ui.action("settingsFit"))["switches"] < 4 and time.time() < deadline:
                time.sleep(0.2)
            assert r["switches"] >= 4, (f"repo config tab did not load at {width}pt", r)
            rest = r["formHeight"]
            focus_name(width)
            type_and_save("Mine", f"{width}-first")
            deadline = time.time() + 15  # the host's answer: the "Saved your name." note above the rows, and Reset in this one
            while (r := ui.action("settingsFit"))["formHeight"] <= rest and time.time() < deadline:
                time.sleep(0.2)
            assert r["formHeight"] > rest, (f"the save was never reported at {width}pt", rest, r)
            focus_name(width)
            type_and_save("Ours", f"{width}-again")
            for f in (ui.home / "repos").glob("*.json"):
                f.unlink()
    finally:
        shutil.rmtree(main, ignore_errors=True)
        shutil.rmtree(ui.home / "repos", ignore_errors=True)
    assert ui.action("closeSettings")["ok"]
    print("ok  Settings › Repositories › Config keeps the keyboard and the text while Save and Reset appear, at 1000, 820 and 1400pt")


def verify_repo_config_layered_edit(ui: uitest.UITestSession, shot_dir: Path) -> None:
    """Settings › Repositories › Config, `look` set in the repo and in your override: the field edits only your part (#785), so
    typing into it and saving never writes the repo's colors into your override."""
    assert ui.home and ui.root
    main, own = ui.root / "repos" / "widgets" / ".greenlight", ui.home / "repos" / "acme__widgets.json"
    main.mkdir(exist_ok=True)
    own.parent.mkdir(exist_ok=True)
    (main / "config.json").write_text(json.dumps({"name": "Widgets", "look": {"dark": {"strip": "#112233"}, "light": {"strip": "#fefefe"}}}))
    own.write_text(json.dumps({"look": {"dark": {"accent": "#c0ffee"}}}))

    def looks() -> list:
        return [json.loads(f.read_text()).get("look") for f in own.parent.glob("*.json")]

    try:
        assert ui.action("openSettings", tab="General")["ok"]
        assert ui.action("resize", window="settings", width=1000, height=720)["width"] == 1000
        assert ui.action("openSettings", path="widgets/config")["ok"]
        deadline = time.time() + 25
        while (r := ui.action("settingsFit"))["switches"] < 4 and time.time() < deadline:
            time.sleep(0.2)
        assert r["switches"] >= 4, ("repo config tab did not load", r)
        press(ui, "find@settings")
        time.sleep(0.5)
        for _ in ("name", "host", "setup", "teardown", "look"):  # the form's text fields, in order
            press(ui, "key:tab@settings")
            time.sleep(0.3)
        press(ui, "key:right@settings", "key:left@settings", "key:left@settings")  # to the end of its text, then inside its last two braces
        assert ui.action("composerText", window="settings", text=',"strip":"#223344"')["ok"]
        time.sleep(0.5)
        shot = shot_dir / "settings-repo-config-layered-look.png"
        assert ui.screenshot(shot, window="settings")["ok"]
        assert_png(shot)
        want = [{"dark": {"accent": "#c0ffee", "strip": "#223344"}}]
        deadline = time.time() + 20
        while looks() != want and time.time() < deadline:
            press(ui, "key:return@settings")
            time.sleep(1.5)
        assert looks() == want, looks()
    finally:
        shutil.rmtree(main, ignore_errors=True)
        shutil.rmtree(own.parent, ignore_errors=True)
    assert ui.action("closeSettings")["ok"]
    print("ok  Settings › Repositories › Config edits only your part of a look the repo sets too")


def verify_settings_fit(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """Issue 372: at Settings' minimum width every pane fits inside the window (light and dark, and every Repositories sub-view),
    and a ~60-character failover in the chat model's row (in the list, picked, saved but no longer listed) never pushes it
    past the edge, light and dark. Then the model picker's window."""
    left = settings_panes_fit(ui1, "the Mac's scroll bars")
    verify_repo_subviews(ui1, left, shot_dir, "the Mac's scroll bars")
    assert not ui1.action("models", fallbacks=[["opencode"]])["ok"]  # malformed short fallback entry fails cleanly
    for _ in range(40):  # the list `harness.py models` gives replaces one added while it loads
        r = ui1.action("models", text="\n".join("\t".join(m) for m in (LONG_MODEL, *PICKER_MODELS)))
        if not r["loading"]:
            break
        time.sleep(0.25)
    assert r["ok"] and not r["loading"] and r["loaded"], r
    assert ui1.action("openSettings", tab="Chat & voice")["ok"]
    try:
        for slug, fallbacks in (("unpicked", [["opencode", "opencode"]]), ("picked", [["opencode", LONG_MODEL[1]]]), ("missing", [["opencode", GONE_MODEL]])):
            assert ui1.action("models", fallbacks=fallbacks)["ok"]
            for theme in ("light", "dark"):
                assert ui1.action("setAppearance", to=theme)["ok"]
                assert ui1.action("scroll", window="settings", height=FALLBACKS_Y)["ok"]
                time.sleep(0.3)
                settings_fit(ui1, left, f"fallbacks {slug} {theme}")
                shot = shot_dir / f"settings-fallbacks-{SETTINGS_MIN_W}-{theme}-{slug}.png"
                assert ui1.screenshot(shot, window="settings")["width"] == SETTINGS_MIN_W, shot.name
                assert_png(shot)
        verify_model_picker(ui1, shot_dir)
    finally:
        with contextlib.suppress(Exception):
            ui1.action("modelPicker", reset=True, favorites=[])
            ui1.action("models", resetFallbacks=True)
    assert ui1.action("setAppearance", to="system")["ok"]
    assert ui1.action("closeSettings")["ok"]
    print(f"ok  Settings fits at its {SETTINGS_MIN_W}pt minimum: every pane, Repositories sub-views, and long failovers, light and dark")


def picker_draws(ui1: uitest.UITestSession, *chain: str) -> dict:
    """The window shows `chain` in order, and each of its models' rows a check or a number in place of the plus: what's drawn, not what's saved."""
    keys = [re.sub(r"(?<=-)(\d)-(\d)$", r"\1.\2", m.split("/")[-1]) for m in chain]
    want = {f"entry:{i}:{m}" for i, m in enumerate(chain, 1)} | {f"number:{i}:{k}" if i > 1 else f"used:{k}" for i, k in enumerate(keys, 1)}
    deadline = time.time() + 5
    while True:
        r = ui1.action("modelPicker")
        drawn = {t for t in r["drawn"] if t.startswith(("entry:", "used:", "number:"))}
        if drawn == want and not any(f"add:{k}" in r["drawn"] for k in keys):
            return r
        assert time.time() < deadline, ("the picker draws another chain than", sorted(want), sorted(drawn), r["chain"])
        time.sleep(0.2)


def verify_picker_clicks(ui1: uitest.UITestSession) -> None:
    """Real clicks, through the settings' own bindings: the row's button opens the window, a plus adds, a row and a favorite are used."""
    def clicked(what: str, window: str = "modelPicker") -> dict:
        deadline = time.time() + 5  # the window's list draws a moment after it opens
        while (r := ui1.action("press", steps=[f"click:id:{what}@{window}"])).get("errors") == [f"no control: id:{what}"] and time.time() < deadline:
            time.sleep(0.2)
        assert r["ok"], r
        time.sleep(0.3)
        return ui1.action("modelPicker")

    # Stars: a model in the chain is starred as the chain has it, and each effort is its own favorite
    assert ui1.action("models", fallbacks=[["claude", "claude-sonnet-5-5", "low"]])["ok"]
    r = ui1.action("modelPicker", path="chat")
    model, effort = r["chain"][0]
    other = [model, "low" if effort != "low" else "high"]
    # In the maker's own list the rows stay put (the Favorites section moves them)
    assert model == "claude-opus-5-5" and ui1.action("modelPicker", favorites=[other], to="anthropic")["ok"], r
    time.sleep(0.5)
    r = clicked("star:claude-sonnet-5.5")
    assert r["favorites"] == [other, ["claude-sonnet-5-5", "low"]], r
    r = clicked("star:claude-opus-5.5")
    assert r["favorites"] == [other, ["claude-sonnet-5-5", "low"], [model, effort]], r
    r = clicked("star:claude-opus-5.5")
    assert r["favorites"] == [other, ["claude-sonnet-5-5", "low"]], r
    assert ui1.action("modelPicker", to="favorites")["ok"]
    r = clicked("unstar:claude-sonnet-5.5")
    assert r["favorites"] == [other] and len(r["chain"]) == 2, r

    assert ui1.action("modelPicker", reset=True, favorites=[["claude-opus-5-5", "high"]])["ok"]
    assert ui1.action("models", fallbacks=[])["ok"]
    r = clicked("model:Chat model", "settings")
    assert r["open"] and r["visible"] and r["title"] == "Chat model" and len(r["chain"]) == 1, r
    # Each click shows at once, in the same open window
    opus, sonnet, haiku = "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"
    picker_draws(ui1, opus)
    ui1.action("modelPicker", more=True)  # an older version than the family's newest is under "Show more models"
    clicked("add:claude-sonnet-5.5")
    ui1.action("modelPicker", more=False)  # in the chain, its row stays
    picker_draws(ui1, opus, sonnet)
    r = clicked("add:claude-haiku-5.5")
    picker_draws(ui1, opus, sonnet, haiku)
    assert [m for m, _ in r["chain"]] == ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"], r
    r = clicked("use:claude-haiku-5.5")
    assert [m for m, _ in r["chain"]] == ["claude-haiku-5-5", "claude-opus-5-5", "claude-sonnet-5-5"], r
    picker_draws(ui1, haiku, opus, sonnet)
    r = clicked("favorite:claude-opus-5.5")
    assert r["chain"][0] == ["claude-opus-5-5", "high"] and len(r["chain"]) == 3 and not r["automatic"], r
    assert ui1.action("modelPicker", favorites=[])["ok"]  # a favorite of a model in the chain draws its own check or number
    picker_draws(ui1, opus, haiku, sonnet)
    reflowed()
    clicked("drop:claude-haiku-5.5")
    picker_draws(ui1, opus, sonnet)
    assert ui1.action("models", fallbacks=[["claude", haiku, "low"]])["ok"]  # changed elsewhere while the picker is open
    picker_draws(ui1, opus, haiku)

    # A failover on a route no tool offers now: its model's row takes the route on offer
    gone = "opencode:gone/claude-sonnet-5-5"
    assert ui1.action("models", fallbacks=[["opencode", gone, "low"]])["ok"]
    r = picker_draws(ui1, opus, gone)
    assert r["missing"] == [gone], r
    r = clicked("use:claude-sonnet-5.5")
    assert [m for m, _ in r["chain"]] == [sonnet, opus] and not r["missing"], r
    picker_draws(ui1, sonnet, opus)
    clicked("use:claude-opus-5.5")
    assert ui1.action("models", fallbacks=[])["ok"]
    # Escape: with nothing focused it closes; in the search field it clears the search first
    def escape() -> dict:
        assert ui1.action("press", steps=["key:escape@modelPicker"])["ok"]
        time.sleep(0.5)
        return ui1.action("modelPicker")

    assert not escape()["visible"]
    assert clicked("model:Chat model", "settings")["visible"]
    assert ui1.action("close", window="modelPicker")["ok"]  # its title bar's close button
    r = ui1.action("modelPicker")
    assert not r["visible"] and not r["open"], r
    assert clicked("model:Chat model", "settings")["visible"]
    assert ui1.action("press", steps=["find@modelPicker"])["ok"]
    time.sleep(0.3)
    assert ui1.action("press", steps=["key:z@modelPicker"])["ok"]
    time.sleep(0.5)
    r = ui1.action("modelPicker")
    assert r["query"] == "z", r
    r = escape()
    assert r["visible"] and r["query"] == "", r
    r = escape()
    assert not r["visible"] and not r["open"], r
    print("ok  Model picker by hand: the Settings button opens it; star, plus, row and favorite clicks save and show at once, two failovers from one provider; Escape clears, then closes")


def verify_picker_effort(ui1: uitest.UITestSession) -> None:
    """Real clicks on the effort control, whose action runs inside a view update: right after a model was added, and after a reorder.
    The window draws what was clicked, and so does the picker opened again."""
    low, medium, high = range(3)

    def step(what: str, *want: tuple[str, str], window: str = "modelPicker") -> None:
        deadline = time.time() + 5  # the window draws a moment after it opens
        while not (r := ui1.action("press", steps=[f"click:{what}@{window}"]))["ok"] and time.time() < deadline:
            time.sleep(0.2)
        assert r["ok"], r
        time.sleep(0.3)
        r = picker_draws(ui1, *(m for m, _ in want))
        assert r["chain"] == [list(w) for w in want], (what, r["chain"], want)
        drawn = sorted(t for t in r["drawn"] if t.startswith("effort:"))
        assert drawn == [f"effort:{i}:{e}" for i, (_, e) in enumerate(want, 1)], (what, drawn, want)

    def reopen(*want: tuple[str, str]) -> None:
        assert ui1.action("press", steps=["key:escape@modelPicker"])["ok"]
        time.sleep(0.5)
        assert not ui1.action("modelPicker")["visible"]
        step("id:model:Chat model", *want, window="settings")

    opus, sonnet = "claude-opus-5-5", "claude-sonnet-5-5"
    assert ui1.action("modelPicker", reset=True, favorites=[])["ok"]
    assert ui1.action("models", fallbacks=[])["ok"]
    was = ui1.action("modelPicker", path="chat")["chain"][0][1]
    if was != "medium":  # as the checks before left it
        step(f"segment:{medium}", (opus, "medium"))
    reopen((opus, "medium"))
    ui1.action("modelPicker", more=True)
    step("id:add:claude-sonnet-5.5", (opus, "medium"), (sonnet, "medium"))
    ui1.action("modelPicker", more=False)
    step(f"id:entry:2:{sonnet}", (opus, "medium"), (sonnet, "medium"))  # opens its effort
    step(f"segment:{high}", (opus, "medium"), (sonnet, "high"))
    reopen((opus, "medium"), (sonnet, "high"))
    step("id:use:claude-sonnet-5.5", (sonnet, "high"), (opus, "medium"))
    step(f"id:entry:2:{opus}", (sonnet, "high"), (opus, "medium"))
    step(f"segment:{high}", (sonnet, "high"), (opus, "high"))
    step(f"segment:{low}", (sonnet, "high"), (opus, "low"))
    reopen((sonnet, "high"), (opus, "low"))
    # Back to what the window opened with: the model, its effort, then the failover's
    step("id:use:claude-opus-5.5", (opus, "low"), (sonnet, "high"))
    step(f"segment:{high}", (opus, "high"), (sonnet, "high"))
    step(f"segment:{medium}", (opus, "medium"), (sonnet, "high"))
    step(f"id:entry:2:{sonnet}", (opus, "medium"), (sonnet, "high"))
    step(f"segment:{low}", (opus, "medium"), (sonnet, "low"))
    step(f"segment:{high}", (opus, "medium"), (sonnet, "high"))
    reopen((opus, "medium"), (sonnet, "high"))
    assert ui1.action("modelPicker", reset=True)["ok"] and ui1.action("models", fallbacks=[])["ok"]
    print("ok  Model picker effort: clicks on the segmented control after an add and a reorder are drawn, saved and there on reopening")


def verify_prompt_picker(ui1: uitest.UITestSession) -> None:
    """A repository prompt's picker closes when Settings goes to the same prompt in another repository: its clicks would go there."""
    assert ui1.home
    files = {ui1.home / "prompts" / r / "agents.json": m for r, m in (("widgets", "claude-opus-5-5"), ("gadgets", "claude-sonnet-5-5"))}
    try:
        for f, m in files.items():
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps({"review": {"model": m, "effort": "high"}}))
        assert ui1.action("closeSettings")["ok"]  # drops the page, so these files load: an open repo isn't fetched again (#1054)
        assert ui1.action("openSettings", path="widgets/review")["ok"]
        deadline, y = time.time() + 20, 0  # the row is under the prompt, there once `prompt-get` answers
        while not (r := ui1.action("modelPicker"))["open"] and time.time() < deadline:
            assert ui1.action("scroll", window="settings", height=y)["ok"]
            time.sleep(0.4)
            ui1.action("press", steps=["click:id:model:Review model@settings"])
            time.sleep(0.3)
            y = (y + 150) % 900
        assert r["title"] == "Review model" and r["chain"] == [["claude-opus-5-5", "high"]], r
        assert ui1.action("press", steps=["click:id:use:claude-haiku-5.5@modelPicker"])["ok"]
        picker_draws(ui1, "claude-haiku-5-5")
        widgets = ui1.home / "prompts" / "widgets" / "agents.json"
        assert json.loads(widgets.read_text())["review"]["model"] == "claude-opus-5-5"  # part of the form until it's saved
        assert ui1.action("press", steps=["click:id:Save prompt@settings"])["ok"]
        deadline = time.time() + 20
        while (saved := json.loads(widgets.read_text())["review"]) != {"model": "claude-haiku-5-5", "effort": "high"} and time.time() < deadline:
            time.sleep(0.2)
        assert saved == {"model": "claude-haiku-5-5", "effort": "high"}, saved
        picker_draws(ui1, "claude-haiku-5-5")
        assert ui1.action("openSettings", path="gadgets/review")["ok"]
        deadline = time.time() + 10
        while (r := ui1.action("modelPicker"))["open"] and time.time() < deadline:
            time.sleep(0.2)
        assert not r["open"] and not r["visible"], ("the picker closes with its repository", r)
    finally:
        for f in files:
            f.unlink(missing_ok=True)
    print("ok  Model picker: a repository prompt's saves with Save prompt, and closes when Settings goes to another repository")


def verify_setup(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """The first install's window, every state in light and dark, against a host that answers what the test says
    (app/Tests/SetupTests.swift checks the probe, SshTests.swift installs for real)."""
    archive = ui1.root / "backend.tar.gz"
    archive.write_bytes(b"tar")
    tools = "".join(f"{n} /opt/homebrew/bin/{n}\n" for n in ("brew", "tmux", "git", "wt", "gh", "claude"))
    ready = f"os Darwin\npython3 /opt/homebrew/bin/python3\nbare yes\n{tools}auth gh\n"

    def until(what: str, ok) -> dict:
        deadline = time.time() + 20
        while not ok(r := ui1.action("setup")):
            assert time.time() < deadline, (what, r)
            time.sleep(0.15)
        return r

    def glsetup_facts(facts: str) -> str:
        return "".join(f"GLSETUP {ln}\n" for ln in facts.splitlines() if ln) + "GLSETUP end yes\n" if facts else ""

    def found(facts: str, **more) -> dict:
        ui1.action("setup", stage="check", open=True, archive=str(archive), facts=glsetup_facts(facts), **more)
        return until("checked", lambda r: not r["busy"])

    def click(tag: str) -> None:
        until(tag, lambda r: tag in r["drawn"])
        r = ui1.action("press", steps=[f"click:id:{tag}@setup"])
        assert r["ok"], (tag, r)

    def shot(name: str) -> None:
        for theme in ("light", "dark"):
            assert ui1.action("setAppearance", to=theme)["ok"]
            time.sleep(0.4)
            p = shot_dir / f"setup-{name}-{theme}.png"
            assert ui1.screenshot(p, window="setup")["ok"], p.name
            assert_png(p)

    r = found("os Darwin\noldpython /usr/bin/python3\n")
    assert r["missing"] == ["python", "tmux", "git", "wt", "auth", "agent"] and not r["canInstall"], r
    shot("new-mac")
    r = found(ready.replace("auth gh\n", ""))
    assert r["missing"] == ["auth"] and r["canInstall"] and r["command"].endswith("gh auth login"), r
    shot("almost")
    assert found("os Linux\n")["command"] == ""
    shot("other-linux")
    speaks = 'code {}\nspeaks {{"protocol": {}, "serves": [{}], "compat": [1, 1], "state": 1}}\n'
    r = found(ready + speaks.format("git", 2, "1, 2"))
    assert r["code"] == "git" and not r["canInstall"], r
    until("Done in Install's place", lambda r: "setup:close" in r["drawn"] and "setup:install" not in r["drawn"])
    shot("checkout")
    assert not found(ready + "code other\n")["canInstall"]
    shot("in-the-way")
    r = found("")
    assert r["error"] and r["detail"] and not r["canInstall"], r
    shot("no-answer")
    ui1.action("setup", stage="check", open=True, facts=glsetup_facts(ready), secs=3)
    until("checking", lambda r: r["busy"] and not r["error"])
    shot("checking")
    until("checked", lambda r: not r["busy"])
    found(ready, installs='{"ok": false, "reason": "smoke_failed", "detail": "doctor gave no answer"}')
    click("setup:install")
    until("refused", lambda r: r["detail"] == "smoke_failed: doctor gave no answer")
    shot("failed")
    found(ready, installs='{"ok": true}', secs=3)
    click("setup:install")
    until("installing", lambda r: r["busy"] and not r["canInstall"])
    shot("installing")
    until("installed", lambda r: r["stage"] == "done" and "setup:reopen" in r["drawn"])
    shot("done")

    r = found(ready + speaks.format("versions", 1, 1), protocol=2, installs='{"ok": true}', secs=2)
    assert r["canInstall"], r
    until("Update", lambda r: "setup:install" in r["drawn"])
    shot("older-there")
    click("setup:install")
    until("updating", lambda r: r["busy"])
    shot("updating")
    until("updated", lambda r: r["stage"] == "done")
    shot("updated")
    found(ready + speaks.format("versions", 1, 1), protocol=2, installs='{"ok": false, "reason": "smoke_failed", "detail": "doctor gave no answer"}')
    until("Update again", lambda r: "setup:install" in r["drawn"])
    click("setup:install")
    until("not updated", lambda r: r["detail"] == "smoke_failed: doctor gave no answer" and "setup:install" in r["drawn"])
    shot("update-failed")
    r = found(ready + speaks.format("git", 1, 1), protocol=2)
    assert not r["canInstall"], r
    until("only its owner updates a checkout", lambda r: "setup:close" in r["drawn"] and "setup:install" not in r["drawn"])
    shot("older-checkout")
    r = found(ready + speaks.format("versions", 3, "2, 3"), protocol=1)
    assert not r["canInstall"], r
    until("an older app never replaces a newer install", lambda r: "setup:releases" in r["drawn"] and "setup:install" not in r["drawn"])
    shot("older-app")
    assert found(ready + speaks.format("versions", 2, "1, 2"), protocol=1)["visible"]
    until("one that serves both fits", lambda r: "setup:close" in r["drawn"])

    ui1.action("setup", stage="move", protocol=2)
    until("move it", lambda r: "setup:quit" in r["drawn"])
    shot("move")
    click("setup:stay")
    until("checks here instead", lambda r: r["stage"] == "check" and not r["busy"])
    assert ui1.action("press", steps=["key:escape@setup"])["ok"]
    until("closed", lambda r: not r["visible"])


def verify_update(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """The update prompt and Settings › Updates, every state in light and dark, with an updater that checks nothing here
    (app/Tests/UpdaterTests.swift runs it for real, tests/test_app_update.py swaps real apps)."""
    def until(what: str, ok) -> dict:
        deadline = time.time() + 20
        while not ok(r := ui1.action("update")):
            assert time.time() < deadline, (what, r)
            time.sleep(0.15)
        return r

    def click(tag: str) -> None:
        until(tag, lambda r: tag in r["drawn"])
        r = ui1.action("press", steps=[f"click:id:{tag}@update"])
        assert r["ok"], (tag, r)

    def shot(name: str, window: str = "update") -> None:
        for theme in ("light", "dark"):
            assert ui1.action("setAppearance", to=theme)["ok"]
            time.sleep(0.4)
            p = shot_dir / f"{window}-{name}-{theme}.png"
            assert ui1.screenshot(p, window=window)["ok"], p.name
            assert_png(p)

    notes = "\n".join(["Changes since v0.1.0:", "", "- Greenlight updates itself, and asks first.", "- Terminals reopen faster (#812)."] + [f"- Fixed: a thing that went wrong, number {n}." for n in range(1, 16)])
    asking = {"update:later", "update:idle", "update:now"}
    r = ui1.action("update", stage="ready", version="0.2.0", notes=notes)
    assert r["visible"], r
    until("asks", lambda r: asking | {"update:notes"} <= set(r["drawn"]))
    assert "update:fixes" not in r["drawn"], r
    shot("ready")
    fixes = [
        {"id": "gle-fixoneabcdef", "title": "KeyError in adopt.py:rows", "issue_number": 42, "issue_url": "https://github.com/cbarraford/greenlight/issues/42"},
        {"id": "issue:cbarraford/greenlight#51", "title": "The sidebar goes blank after renaming a project", "issue_number": 51, "issue_url": "https://github.com/cbarraford/greenlight/issues/51"},
    ]
    ui1.action("update", stage="ready", version="0.2.0", notes=notes, fixes=fixes)
    until("asks with fixed bugs", lambda r: asking | {"update:notes", "update:fixes"} <= set(r["drawn"]))
    shot("ready-fixes")
    ui1.action("update", stage="ready", version="main-1234-abcdef0", forwards=1,
               notes="A build of main at abcdef0: Terminals reopen faster (#812)\n\nCommit: https://github.com/cbarraford/greenlight/commit/abcdef0\n")
    until("asks for a main build", lambda r: asking | {"update:notes"} <= set(r["drawn"]))
    shot("ready-main")
    click("update:later")
    until("Later closes it and keeps the update", lambda r: not r["visible"] and r["stage"] == "ready")
    ui1.action("update", stage="ready", version="0.2.0", notes=notes, forwards=2)
    shot("ready-forwards")
    click("update:idle")
    until("When idle waits for you to go", lambda r: "inUse" in r["stage"] and "update:cancel" in r["drawn"])
    shot("waiting")
    click("update:cancel")
    until("called off", lambda r: not r["visible"] and r["stage"] == "ready")
    ui1.action("update", stage="applying", version="0.2.0")
    until("no way out halfway", lambda r: not [t for t in r["drawn"] if t.startswith("update:")])
    shot("applying")
    ui1.action("update", stage="ready", version="0.2.0")
    click("update:now")  # there's no download behind it: the check just before the swap turns it down
    until("turned down", lambda r: "changed after it was checked" in r["stage"] and {"update:close", "update:again"} <= set(r["drawn"]))
    shot("failed")
    click("update:close")
    until("closed", lambda r: not r["visible"])

    assert ui1.action("openSettings", tab="Updates")["ok"]
    for name, more in (("current", {"stage": "idle"}), ("downloading", {"stage": "idle", "version": "0.2.0", "busy": "Downloading Greenlight 0.2.0…"}),
                       ("offline", {"stage": "idle", "title": "Couldn’t check for updates", "note": "GitHub didn’t answer. Greenlight tries again later."}),
                       ("ready", {"stage": "ready", "version": "0.2.0"}), ("waiting", {"stage": "voice", "version": "0.2.0"}), ("applying", {"stage": "applying", "version": "0.2.0"}),
                       ("failed", {"stage": "failed", "version": "0.2.0", "note": "Couldn’t update Greenlight’s scripts on mybox (no space left on the disk)."})):
        ui1.action("update", **more)
        time.sleep(0.2)
        shot(f"updates-{name}", "settings")
    ui1.action("update", stage="idle")
    assert ui1.action("closeSettings")["ok"]
    print("ok  Update: the prompt's buttons, every state of it and of Settings › Updates")


def verify_bug_report(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """Your own bug report in its window: real clicks through form, preview and filing, with a stub gh that can upload; what the host
    received; Escape and the close button ask before anything written is lost."""
    ui1.action("closeSettings")
    log, gh, pic = ui1.root / "gh.log", ui1.root / "bin" / "gh", ui1.root / "Private plans.png"
    was = gh.read_text() if gh.exists() else None
    if gh.is_symlink() or gh.exists():
        gh.unlink()
    gh.write_text(f"""#!/bin/sh
case "$1 $2" in
  "issue create") case "$*" in *--help*) echo "--attach <file>"; exit 0;; esac
    printf '%s\\n' "$@" > {shlex.quote(str(log))}; ls >> {shlex.quote(str(log))}; cat >> {shlex.quote(str(log))}; echo https://github.com/o/r/issues/7;;
  "repo view") echo ADMIN;;
esac
""")
    gh.chmod(0o755)
    pic.write_bytes(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="))

    def until(what: str, ok) -> dict:
        deadline = time.time() + 20
        while not ok(r := ui1.action("bugReport")):
            assert time.time() < deadline, (what, r)
            time.sleep(0.15)
        return r

    def click(tag: str) -> None:
        until(tag, lambda r: tag in r["drawn"])
        r = ui1.action("press", steps=[f"click:id:{tag}@bugReport"])
        assert r["ok"], (tag, r)

    def shot(name: str) -> None:
        for theme in ("light", "dark"):
            assert ui1.action("setAppearance", to=theme)["ok"]
            time.sleep(0.4)
            p = shot_dir / f"bug-report-{name}-{theme}.png"
            assert ui1.screenshot(p, window="bugReport")["ok"], p.name
            assert_png(p)

    def dash_bug_hangs() -> list[dict]:
        return [e for e in _jsonl(ui1.home / "diag" / "app.jsonl") if e.get("kind") == "hang" and e.get("op") == "dash:bug"]

    try:
        # #1102: the first click on #bug-btn must open Report a bug promptly without blocking the main thread
        # past the 2 s hang threshold or logging a dash:bug hang.
        ui1.wait_for("dashboard", "Boolean(document.querySelector('#bug-btn'))", timeout=10)
        t0 = time.monotonic()
        assert ui1.click("dashboard", "#bug-btn")["ok"]
        r = until("Report a bug opened from #bug-btn", lambda r: r["visible"])
        first_open_s = time.monotonic() - t0
        assert first_open_s < 2.0, f"first #bug-btn click blocked for {first_open_s:.2f}s (hang limit 2.0s)"
        assert r["visible"] and r["stage"] == "edit" and not r["files"], r
        shot("empty")
        click("bug:preview")
        r = until("a title is needed", lambda r: r["titleError"])
        assert r["stage"] == "edit", r
        shot("no-title")
        ui1.action("bugReport", title="The sidebar goes blank", text="I renamed a project. The list stayed empty until I restarted.", files=[str(pic)])
        until("the picture is ready", lambda r: r["files"] == ["screenshot-1.png"] and not r["busy"])
        shot("files")
        assert ui1.action("press", steps=["key:escape@bugReport"])["ok"]
        r = until("Escape asks first", lambda r: r["sheet"])
        assert r["visible"] and r["title"], r
        assert ui1.action("press", steps=["click:id:bug:keep@bugReport"])["ok"]  # the question is a sheet, in front
        until("the question is gone", lambda r: not r["sheet"])
        click("bug:looked")
        until("ticked", lambda r: r["looked"])
        click("bug:preview")
        r = until("the preview", lambda r: r["stage"] == "preview")
        assert r["can"] == "attach" and not log.exists(), r
        for tab in ("words", "diagnostics", "attachments"):
            ui1.action("bugReport", tab=tab)
            shot(f"preview-{tab}")
        click("bug:file")
        until("filed", lambda r: r["stage"] == "filed")
        sent = log.read_text()
        assert "github.invalid/uitest/none" in sent, "a UI test must never be able to file on the real repo"
        assert "screenshot-1.png#Screenshot 1" in sent and "The list stayed empty" in sent and "Private plans" not in sent, sent
        assert not list((ui1.home / "diag").glob("attach-*")), "the host keeps no copy"
        shot("filed")
        click("bug:done")
        until("closed", lambda r: not r["visible"])

        gh.write_text(gh.read_text().replace("ADMIN", "READ"))  # signed in, but GitHub takes no uploads from them
        ui1.action("bugReport", open=True, title="From someone else", files=[str(pic)])
        until("the picture is ready", lambda r: r["files"] == ["screenshot-1.png"] and not r["busy"])
        click("bug:looked")
        until("ticked", lambda r: r["looked"])
        click("bug:preview")
        assert until("the preview", lambda r: r["stage"] == "preview")["can"] == "file"
        click("bug:file")
        until("drag them in", lambda r: r["stage"] == "drag")
        sent = log.read_text()
        assert "From someone else" in sent and "--attach" not in sent, sent
        shot("drag")
        click("bug:done")
        until("closed", lambda r: not r["visible"])

        gh.write_text("#!/bin/sh\nexit 1\n")  # nobody signed in
        r = ui1.action("bugReport", open=True, title="Again")
        assert r["visible"] and r["stage"] == "edit" and not r["files"], r
        click("bug:preview")
        assert until("the preview", lambda r: r["stage"] == "preview")["can"] == "form"
        shot("preview-form")
        click("bug:file")
        until("GitHub's form", lambda r: r["stage"] == "form")
        shot("form")
        assert ui1.action("close", window="bugReport")["ok"]
        until("its close button", lambda r: not r["visible"])

        ui1.action("bugReport", open=True, title="Never mind")
        assert ui1.action("close", window="bugReport")["ok"]
        until("closing asks first", lambda r: r["sheet"])
        assert ui1.action("press", steps=["click:id:bug:discard@bugReport"])["ok"]
        r = until("discarded", lambda r: not r["visible"])
        assert not r["title"], r
        assert not (hangs := dash_bug_hangs()), f"bug report triggered hang detector: {hangs}"
    finally:
        gh.unlink(missing_ok=True)
        if was is not None:
            gh.write_text(was)
            gh.chmod(0o755)
        ui1.action("setAppearance", to="system")
    print(f"ok  Bug report: first open {first_open_s:.2f}s, title needed, Escape asks, ticked picture sent under a neutral name and removed from the host, GitHub's form without gh")


def verify_model_picker(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """The picker's own window: it opens on a setting, keeps two failovers from one provider, shows every state in light and dark,
    and closes with Settings."""
    verify_picker_clicks(ui1)
    verify_picker_effort(ui1)
    verify_prompt_picker(ui1)
    assert ui1.action("openSettings", tab="Chat & voice")["ok"]
    chain = [["claude", "claude-sonnet-5-5", "medium"], ["claude", "claude-haiku-5-5", "low"], ["codex", "gpt-6.2-sol", "high"]]
    states = {
        "chain": {"path": "chat"}, "automatic": {"path": "chat"}, "favorites": {"path": "chat", "to": "favorites"}, "more": {"path": "chat", "to": "anthropic", "more": True},
        "search": {"path": "chat", "text": "opus"}, "nomatch": {"path": "chat", "text": "zzz"}, "nofavorites": {"path": "chat", "to": "favorites", "favorites": []},
        "one": {"path": "fullsend"}, "limited": {"path": "pages"}, "none": {"path": "chat"}, "missing": {"path": "chat", "favorites": [[GONE_MODEL, ""], ["claude-opus-5-5", "high"]]},
        "failed": {"path": "chat"},
    }
    for slug, how in states.items():
        saved = {"resetFallbacks": True} if slug == "automatic" else {"fallbacks": {"none": [], "missing": [["opencode", GONE_MODEL], *chain[:1]]}.get(slug, chain)}
        assert ui1.action("models", **saved, failed=slug == "failed")["ok"]
        favorites = [["claude-opus-5-5", "high"], ["gpt-6.2-sol", "high"], ["claude-haiku-5-5", "low"]]
        r = ui1.action("modelPicker", **{"favorites": favorites, **how})
        assert r["open"] and r["visible"] and r["title"], r
        assert r["automatic"] == (slug in ("automatic", "limited")), (slug, r)
        assert (GONE_MODEL in r["missing"]) == (slug == "missing") and "claude-sonnet-5-5" not in r["missing"], (slug, r)
        if slug == "chain":
            assert [m for m, _ in r["chain"]][1:] == [m for _, m, _ in chain], r
        for theme in ("light", "dark"):
            assert ui1.action("setAppearance", to=theme)["ok"]
            time.sleep(0.3)
            assert ("caption:failed" in ui1.action("modelPicker")["drawn"]) == (slug == "failed"), slug
            shot = shot_dir / f"model-picker-{slug}-{theme}.png"
            assert ui1.screenshot(shot, window="modelPicker")["width"] == 880, shot.name
            assert_png(shot)
    assert ui1.action("models", failed=False)["ok"]
    assert ui1.action("closeSettings")["ok"]
    for _ in range(20):
        r = ui1.action("modelPicker")
        if not r["visible"]:
            break
        time.sleep(0.25)
    assert not r["visible"] and not r["open"], ("the picker closes with Settings", r)
    print("ok  Model picker: its own window, two failovers from one provider, every state in light and dark, closed with Settings")


FRAME = ("x", "y", "width", "height")


def frames(ui: uitest.UITestSession) -> tuple:
    w = ui.state()["windows"]
    return tuple(w["dashboard"][k] for k in FRAME), tuple(w["terminal"][k] for k in FRAME)


def verify_shared_frame(ui1: uitest.UITestSession) -> None:
    """Issue 177: Center, the Basement and the Pipe keep one frame; a resize on any floor carries to the others."""
    assert ui1.action("floor", to="basement")["ok"]
    r = ui1.action("resize", window="terminal", width=960, height=600)
    assert r["ok"], r
    for to in ("center", "pipe", "basement", "center"):
        assert ui1.action("floor", to=to)["ok"]
        center, term = frames(ui1)
        assert center == term, f"switching to {to} changed the window's frame: Center {center}, terminal {term}"
    assert center[2:] == (960, 600), f"the terminal's size didn't carry to Center: {center}"
    r = ui1.action("resize", window="dashboard", width=1000, height=620)
    assert r["ok"], r
    assert ui1.action("floor", to="pipe")["ok"]
    center, term = frames(ui1)
    assert center == term and term[2:] == (r["width"], r["height"]), f"Center's resize didn't carry to the Pipe: {center} vs {term}"
    r = ui1.action("resize", window="terminal", width=500, height=300)  # below Center's minimum: the floors share it
    assert r["ok"] and r["width"] >= 801 and r["height"] >= 520, f"the terminal went below Center's minimum: {r}"
    assert ui1.action("floor", to="center")["ok"]
    center, term = frames(ui1)
    assert center == term, f"a minimum-size terminal and Center differ: {center} vs {term}"
    print(f"ok  Center, Basement and Pipe share one frame across switches and resizes ({center})")


def verify_shared_full_screen(ui1: uitest.UITestSession) -> None:
    """Issue 177: out of a full-screen floor, the next one joins its Space (no second full-screen window), and back out."""
    assert ui1.action("floor", to="center")["ok"]
    normal = frames(ui1)[0]
    assert ui1.action("fullScreen", window="dashboard")["ok"]
    try:
        wait_state(ui1, lambda s: s["windows"]["dashboard"]["fullScreen"], desc="Center full screen", timeout=10)
    except AssertionError:
        print("skip full-screen floors: macOS didn't enter full screen (a locked screen or no GUI session)")
        return
    time.sleep(1.5)  # the Space's animation
    if not ui1.state()["windows"]["dashboard"]["fullScreen"]:  # a locked screen lets it in for a moment, then throws it out
        print("skip full-screen floors: macOS left full screen at once (a locked screen?)")
        return
    for to in ("basement", "pipe"):
        assert ui1.action("floor", to=to)["ok"]
        s = ui1.state()
        d, t = s["windows"]["dashboard"], s["windows"]["terminal"]
        assert s["fsShare"] == {"host": "dashboard", "guest": "terminal"}, (s["fsShare"], s["upstairs"], s["windows"])
        assert t["visible"] and t["aux"] and not t["fullScreen"] and t["onActiveSpace"], f"{to} isn't in Center's Space: {t}"
        assert d["fullScreen"] and tuple(t[k] for k in FRAME) == tuple(d[k] for k in FRAME), (d, t)
    assert ui1.action("floor", to="center")["ok"]
    s = ui1.state()
    assert s["fsShare"] == {} and not s["windows"]["terminal"]["visible"] and not s["windows"]["terminal"]["aux"], s
    assert ui1.action("floor", to="basement")["ok"]
    assert ui1.action("fullScreen", window="dashboard")["ok"]  # out of full screen from the Basement: it stays the floor you see
    wait_state(ui1, lambda s: not s["windows"]["dashboard"]["fullScreen"] and not s["windows"]["dashboard"]["visible"], desc="Center out of full screen", timeout=10)
    s = ui1.state()
    t = s["windows"]["terminal"]
    assert t["visible"] and not t["aux"] and s["fsShare"] == {}, s
    assert tuple(t[k] for k in FRAME) == normal, f"the Basement didn't come back at the floors' frame: {t} vs {normal}"
    assert ui1.action("floor", to="center")["ok"]
    print("ok  full-screen Center: the Basement and Pipe join its Space and come back out at the shared frame")


def assert_process_gone(pid: int, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            return
        time.sleep(0.1)
    raise AssertionError(f"leaked --uitest process survived teardown: pid={pid}")


def verify_native_stats(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """Real AppKit clicks and keys (nativeClick/nativeKey) drive the Stats sheet: a clicked window control keeps focus
    in WKWebView through its stats response, Tab wraps inside the sheet, Escape closes it, and the shot draws the sheet."""
    focus = "(() => { const a = document.activeElement; return a?.dataset?.window || a?.getAttribute('aria-label') || a?.id || '' })()"

    def focused(want: str, why: str) -> None:  # native events reach the web process asynchronously: give it a moment
        try:
            ui1.wait_for("dashboard", f"{focus} === {json.dumps(want)}", timeout=3)
        except TimeoutError:
            raise AssertionError(f"{why} (focus on {ui1.eval('dashboard', focus).get('result')!r})") from None

    # Give both ranges enough rows to scroll even in a fresh test home.
    events = ui1.home / "diag" / "events.jsonl"
    events.parent.mkdir(exist_ok=True)
    with events.open("a") as out:
        for step, secs in (("threads", 7200), ("verified", 7200), ("ready", 59.7)):
            print(json.dumps(dict(ts=time.time(), kind="step_move", step=step, secs=secs)), file=out)
    width, height = frames(ui1)[0][2:]
    assert ui1.action("resize", window="dashboard", width=860, height=550)["ok"]
    ui1.wait_for("dashboard", "Boolean(document.querySelector('button[title^=Spend]'))", timeout=8)
    assert ui1.native_click("dashboard", "button[title^=Spend]")["ok"]
    ui1.wait_for("dashboard", "Boolean(document.querySelector('#stats .sheet .shd'))", timeout=8)
    sheet = "document.querySelector('.sheet.stats')"
    ui1.wait_for("dashboard", "!!document.querySelector('#stats-steps')")
    for window in ("30d", "7d"):
        assert ui1.native_wheel("dashboard", ".sheet.stats", dy=10000)["ok"]
        ui1.wait_for("dashboard", f"((s) => s.scrollTop > 0 && s.scrollHeight - s.clientHeight - s.scrollTop <= 1)({sheet})")
        if window == "30d":  # the loaded 7-day sheet, scrolled to the wait times
            shot = shot_dir / "stats.png"
            r = ui1.screenshot(shot, window="dashboard")
            assert r["ok"], r
            assert_png(shot)
            op = ui1.eval("dashboard", "getComputedStyle(document.querySelector('#stats .sheet')).opacity")
            assert op["ok"] and op["result"] == "1", f"the shot caught the sheet mid-entry (opacity {op})"
        assert ui1.native_click("dashboard", f"#stats [data-window='{window}']")["ok"]
        focused(window, f"a native click on {window} lost focus")
        ui1.wait_for("dashboard", f"ui.stats.window === '{window}' && ui.stats.status === 'ok'")
        focused(window, f"the {window} response took focus away")
        ready = ui1.eval("dashboard", """[...document.querySelectorAll('#stats-steps li')]
            .find(row => row.querySelector('b').textContent === 'ready')?.querySelector('.smet')?.firstChild?.textContent""")
        assert ready["ok"] and ready.get("result") == "p50 1m · p95 1m", (window, ready)
        ui1.wait_for("dashboard", f"""((s) => s.scrollTop === 0 &&
            s.querySelector('.stiles').getBoundingClientRect().bottom <= s.getBoundingClientRect().bottom)({sheet})""")
    assert ui1.action("resize", window="dashboard", width=width, height=height)["ok"]
    assert ui1.native_click("dashboard", "#stats [data-window='30d']")["ok"]
    focused("30d", "a native click on 30 days lost focus")
    ui1.wait_for("dashboard", "Boolean(ui.stats && ui.stats.window === '30d' && ui.stats.status !== 'loading')", timeout=15)
    focused("30d", "the 30d stats response took focus away")
    for shift, want in ((False, "Close"), (False, "7d"), (True, "Close")):
        assert ui1.key("dashboard", "tab", shift=shift)["ok"]
        focused(want, f"{'Shift+' if shift else ''}Tab did not reach {want}")
    assert ui1.key("dashboard", "escape")["ok"]
    ui1.wait_for("dashboard", "!document.getElementById('stats')", timeout=3)
    print("ok  Stats sheet driven by native clicks and keys: focus kept, Tab wraps, Escape closes, shot drawn")


def verify_floor_handoff(ui1: uitest.UITestSession) -> None:
    """A plain floor switch carries the workspace: up rings the Basement tab's workspace in Center; down shows the tab of
    the one Center has ringed, and opens nothing for one without a tab."""
    pucks = ui1.eval("dashboard", "ui.snap.pucks.map(p => [p.name, p.path])")["result"]
    path_of = dict(pucks)
    fix, metrics = path_of["fix-auth"], path_of["add-metrics"]
    for ws in (fix, metrics):  # each gets a tab; the Basement ends on add-metrics's
        assert ui1.action("openWorkspace", path=ws)["ok"]
        ui1.wait_for("terminal", f"window.term.focusInfo().path === {ws!r}", timeout=10)
    wait_state(ui1, lambda st: not st["upstairs"] and not st["riding"], "down to the Basement, the ride landed")
    assert ui1.action("floor", to="center")["ok"]
    ui1.wait_for("dashboard", "document.activeElement?.dataset?.name === 'add-metrics'", timeout=10)
    print("ok  up: Center rings the Basement tab's workspace (add-metrics)")
    assert ui1.eval("dashboard", f"mc.ringPath({fix!r})")["result"] is True
    assert ui1.action("floor", to="basement")["ok"]
    ui1.wait_for("terminal", f"window.term.focusInfo().path === {fix!r}", timeout=10)
    print("ok  down: the Basement shows the ringed workspace's tab (fix-auth)")
    bare = metrics  # close add-metrics's tabs, so a workspace has none (reopened below)
    ui1.eval("terminal", f"tabs.filter(t => t.ws === {bare!r}).forEach(t => closeTab(t))")
    assert ui1.action("floor", to="center")["ok"]
    count = ui1.eval("terminal", "tabs.length")["result"]
    assert ui1.eval("dashboard", f"mc.ringPath({bare!r})")["result"] is True
    assert ui1.action("floor", to="basement")["ok"]
    time.sleep(1)  # nothing must happen: no wait to end on
    assert ui1.eval("terminal", "[term.focusInfo().path, tabs.length]")["result"] == [fix, count], "a workspace with no tab opened one"
    print("ok  down: a ringed workspace with no tab opens nothing")
    assert ui1.action("openWorkspace", path=bare)["ok"]
    ui1.wait_for("terminal", f"window.term.focusInfo().path === {bare!r}", timeout=10)
    wait_state(ui1, lambda st: not st["upstairs"] and not st["riding"], "down, the ride landed")
    assert ui1.action("floor", to="center")["ok"]


def press(ui1: uitest.UITestSession, *steps: str, timeout: float = 0.0) -> dict:
    """The `press` action; with a timeout, retried while its window isn't shown yet (a level shows once its ride lands)."""
    deadline = time.time() + timeout
    while True:
        r = ui1.action("press", steps=list(steps))
        if r["ok"] or time.time() > deadline or r["errors"] != ["window not visible"]:
            assert r["ok"], f"{steps}: {r}"
            return r
        time.sleep(0.15)


def landed(ui1: uitest.UITestSession, up: bool, desc: str) -> dict:
    return wait_state(ui1, lambda st: st["upstairs"] is up and not st["riding"] and st["rideNext"] == "", desc)


def two_tabbed(ui1: uitest.UITestSession) -> tuple[dict, str, str]:
    """{path: name} of the pucks, and two workspaces with a Basement tab each."""
    names = {p: n for n, p in ui1.eval("dashboard", "ui.snap.pucks.map(p => [p.name, p.path])")["result"]}
    tabbed = [p for p in dict.fromkeys(ui1.eval("terminal", "tabs.map(t => t.ws)")["result"]) if p in names][:2]
    assert len(tabbed) == 2, f"two workspaces with tabs: {tabbed}"
    return names, tabbed[0], tabbed[1]


def ringed(ui1: uitest.UITestSession) -> str | None:
    return ui1.eval("dashboard", "document.activeElement?.dataset?.name")["result"]


def ring_moves(ui1: uitest.UITestSession, name: str) -> str:
    """A key typed to whatever has Center's window's keys (j, or k from the last hex) moves the ring off `name`."""
    order = ui1.eval("dashboard", "navEls().map(e => e.dataset.name)")["result"]
    k = "k" if order.index(name) == len(order) - 1 else "j"  # visual reading order (navEls), matching navMove()
    press(ui1, f"key:{k}@dashboard")
    try:
        ui1.wait_for("dashboard", f"Boolean(document.activeElement?.dataset?.name) && document.activeElement.dataset.name !== {name!r}", timeout=5)
    except TimeoutError:
        diag = ui1.eval("dashboard", "({active: document.activeElement?.tagName, name: document.activeElement?.dataset?.name, hasFocus: document.hasFocus(), page: ui.page?.name || null, view: ui.view, keysAway})")
        raise AssertionError(f"ring_moves({name!r}) key={k!r} order={order} state.keys={ui1.state()['keys']!r} diag={diag}") from None
    return k


def composer_keys(ui1: uitest.UITestSession) -> None:
    """A real click in Center's chat composer: the native text field has the window's keys."""
    press(ui1, "click:AppKitTextField@dashboard")
    wait_state(ui1, lambda st: st["keys"] == "text", "the composer has the keys")


BASEMENT = "window.term && !document.body.classList.contains('noside')"  # the Basement, not the Pipe


def be_on(ui1: uitest.UITestSession, up: bool, desc: str) -> dict:
    """On that floor, at rest: the palette's way there if it's not."""
    if ui1.state()["upstairs"] is not up:
        press(ui1, "palette:center" if up else "palette:basement")
    return landed(ui1, up, desc)


def verify_floor_ways(ui1: uitest.UITestSession) -> None:
    """Every way between floors a user takes (⌘⇧T, ⌘⇧G, the floor bars, the glance, the palette) carries the
    workspace; a way asked mid-ride runs when the ride lands (headedUp)."""
    names, a, b = two_tabbed(ui1)
    be_on(ui1, True, "up to start")
    for i, way in enumerate(["toggle", "floorBar:basement", "glance:basement", "palette:basement"]):
        ws = (a, b)[i % 2]
        assert ui1.eval("dashboard", f"mc.ringPath({ws!r})")["result"] is True
        press(ui1, way)
        landed(ui1, False, f"{way} goes down")
        ui1.wait_for("terminal", f"window.term.focusInfo().path === {ws!r}", timeout=10)
        print(f"ok  down by {way}: the Basement shows Center's workspace's tab")
        if way != "palette:basement":
            be_on(ui1, True, "back up")
    for i, way in enumerate(["up", "floorBar:center", "glance:center", "palette:center"]):
        ws = (a, b)[i % 2]
        assert ui1.eval("terminal", f"term.follow({ws!r})")["result"] is True  # the Basement on that workspace's tab
        press(ui1, way)
        landed(ui1, True, f"{way} goes up")
        ui1.wait_for("dashboard", f"document.activeElement?.dataset?.name === {names[ws]!r}", timeout=10)
        print(f"ok  up by {way}: Center rings the tab's workspace")
        if way != "palette:center":
            be_on(ui1, False, "back down")
    for steps in (["floorBar:basement", "toggle"], ["toggle", "up"], ["toggle", "glance:center"]):  # down, then back up mid-ride
        assert ui1.eval("dashboard", f"mc.ringPath({a!r})")["result"] is True
        assert ui1.eval("terminal", f"term.follow({b!r})")["result"] is True  # the Basement on another workspace's tab
        r = ui1.action("press", steps=steps)
        assert r["riding"] is True and r["rideNext"] == "up", f"{steps}: {r}"
        landed(ui1, True, f"{steps}: back up once the ride lands")
        time.sleep(0.5)  # a late ring would land now
        assert ringed(ui1) == names[a], f"{steps}: Center's ring moved"
        print(f"ok  {' then '.join(steps)} mid-ride: down, then up as asked; Center's ring as it was")
    r = ui1.action("press", steps=["toggle", "toggle", "toggle"])  # down; back up, then down again, both asked mid-ride
    assert r["riding"] is True and r["rideNext"] == "down", r
    st = wait_state(ui1, lambda st: not st["upstairs"] and not st["riding"] and st["rideNext"] == "", "down, as last asked")
    assert st["keysOnShow"] is False, "a way up turned back left Center to take the keys on its next show"
    print("ok  toggle ×3 mid-ride: down as last asked, and Center won't take the keys on a later show")
    be_on(ui1, True, "up again")


def verify_real_clicks(ui1: uitest.UITestSession) -> None:
    """A real mouse click on the floor bars and the glance's rows carries the workspace both ways. The click is an
    AppKit mouse-down/up that NSWindow.sendEvent hit-tests to the control (in-process: --uitest's windows ignore the
    window server's mouse, and posting HID events needs an Accessibility grant); the glance is GlanceView in a panel."""
    names, a, b = two_tabbed(ui1)
    be_on(ui1, True, "up to start")
    assert ui1.state()["waitingCount"] == 0, "a waiting question puts its buttons before the glance's Center and Basement"
    ways = [("Center's floor bar", ["click:Floors#2@dashboard"], ["click:Floors#1@terminal"]),
            ("the glance", ["glance", "click:GlanceView#5@glance"], ["glance", "click:GlanceView#4@glance"])]
    for what, down, up in ways:
        assert ui1.eval("dashboard", f"mc.ringPath({a!r})")["result"] is True
        assert ui1.eval("terminal", f"term.follow({b!r})")["result"] is True  # so the way down has to move it
        for step in down:
            press(ui1, step, timeout=5)
        landed(ui1, False, f"a click on {what} goes down")
        ui1.wait_for("terminal", f"{BASEMENT} && window.term.focusInfo().path === {a!r}", timeout=10)
        assert ui1.eval("terminal", f"term.follow({b!r})")["result"] is True
        for step in up:
            press(ui1, step, timeout=5)
        landed(ui1, True, f"a click on {what} goes up")
        ui1.wait_for("dashboard", f"document.activeElement?.dataset?.name === {names[b]!r}", timeout=10)
        print(f"ok  real clicks on {what}: down shows Center's workspace's tab, up rings the tab's workspace")


def glance_rows(controls: list) -> list:
    """The glance's controls (glanceControls: [x, y, w, h] window frames, y up) as rows top to bottom, each its indices in
    reading order; a control joins a row when its centre is within 2 pt of the row's first (much as viewFrame's ~n reading order)."""
    rows: list = []
    for i, (x, y, w, h) in sorted(enumerate(controls), key=lambda c: (-(c[1][1] + c[1][3] / 2), c[1][0])):
        mid = y + h / 2
        if rows and abs(rows[-1][0] - mid) <= 2:
            rows[-1][1].append(i)
        else:
            rows.append((mid, [i]))
    return [r for _, r in rows]


def verify_glance_triggers(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """The glance's trigger row holds Center and Basement alone, each half the row (New task went: tasks start from Chief,
    #488). GlanceView#4 and #5 are the ones verify_real_clicks clicks through (Center up, Basement down); this pins that
    nothing sits beside them, then shoots the glance light and dark."""
    st = ui1.state()
    assert st["waitingCount"] == 0, "a waiting question puts its buttons before the triggers"
    assert "waiting" not in st["agentStates"].values(), "a waiting agent's prompt puts its Answer… before the triggers"
    r = ui1.action("glanceControls")
    assert r["ok"], r
    rows, ctl, width = glance_rows(r["controls"]), r["controls"], r["width"]
    assert rows and rows[0] == [0, 1, 2, 3], f"the status strip's four chips come first: {rows}"
    row = next((rw for rw in rows if 4 in rw), None)
    assert row == [4, 5], f"the trigger row is Center and Basement alone, no New task: {rows} {ctl}"
    # the glance's only wide buttons (two share a row at half each; a third beside them leaves each a third, and one on
    # its own row is wide too): Center and Basement
    wide = [i for i, c in enumerate(ctl) if c[2] > 0.4 * width]
    assert wide == [4, 5], f"wide controls {wide} of {width:.0f} pt, not Center and Basement alone: {rows} {ctl}"
    for theme in ("light", "dark"):
        assert ui1.action("setAppearance", to=theme)["ok"]
        shot = shot_dir / f"glance-{theme}.png"
        s = ui1.screenshot(shot, window="glance")
        assert s["ok"], s
        assert_png(shot)
    assert ui1.action("setAppearance", to="system")["ok"]
    print(f"ok  the glance's trigger row is Center and Basement alone ({len(ctl)} controls in rows {rows}); shot light and dark")


def verify_native_keys(ui1: uitest.UITestSession) -> None:
    """A way up hands Center the keys natively (its WKWebView first responder), even out of the chat composer, so a key
    typed next moves the ring, not the composer's text; ⌘⇧U takes them out of the composer for the queue too."""
    names, a, b = two_tabbed(ui1)

    def up_from_composer(way: list) -> bool:
        be_on(ui1, True, "up")
        assert ui1.eval("dashboard", f"mc.ringPath({a!r})")["result"] is True
        composer_keys(ui1)
        press(ui1, "toggle")
        landed(ui1, False, "down")
        assert ui1.eval("terminal", f"term.follow({b!r})")["result"] is True
        seen = ui1.state()["keysShown"]
        press(ui1, *way, timeout=5)
        landed(ui1, True, f"{way} goes up")
        shown = ui1.state()["keysShown"] > seen
        by = "keysOnShow, then show()" if shown else "makeFirstResponder at once"
        for settle in ("at once", "settled"):  # the handoff, then nothing taking it back (the card's #q focus)
            wait_state(ui1, lambda st: st["keys"] == "page", f"{way}: Center's page has the keys ({settle})")
            ui1.wait_for("dashboard", f"document.activeElement?.dataset?.name === {names[b]!r}", timeout=10)
            time.sleep(0.5)
        k = ring_moves(ui1, names[b])
        assert ui1.state()["keys"] == "page"
        print(f"ok  {way[0]} out of the composer: Center's page takes the keys natively ({by}); {k} moves the ring")
        return shown

    # Which hands the keys over is a race: the ring's reply landing before Center's show() (keysOnShow, the usual one on a
    # ride) or after (at once). Each way once, then ⌘⇧G again until show() has handed them over; the extra Basement
    # window's way up (verify_window_floor_bars) always hands them at once.
    shown = any([up_from_composer(way) for way in (["up"], ["click:Floors#1@terminal"])])  # a list: every way runs
    for _ in range(8):
        if shown:
            break
        shown = up_from_composer(["up"])
    assert shown, "show() never handed the keys over in 10 ways up"
    composer_keys(ui1)
    press(ui1, "queue")
    ui1.wait_for("dashboard", "ui.dq.open && document.getElementById('dq').contains(document.activeElement)", timeout=5)
    wait_state(ui1, lambda st: st["keys"] == "page", "⌘⇧U takes the keys out of the composer")
    ui1.eval("dashboard", "dqClose(true)")
    print("ok  ⌘⇧U out of the composer: the queue opens with the page's keys")


def verify_refresh_keys(ui1: uitest.UITestSession) -> None:
    """A refresh (rescan) re-rings the ringed hex only while Center's page has the keys: with them in the chat composer
    it never focuses a hex (which would take them back natively; the page re-rings it on its focus, test_center_keys.cjs),
    and with them in the page the ring stays and j moves it."""
    names, a, b = two_tabbed(ui1)
    be_on(ui1, True, "up")

    def refreshed() -> None:  # #main rendered, not just asked to be (unchanged cells and .fieldwrap are reused, main._ov is fresh)
        ui1.eval("dashboard", "document.getElementById('main')._ov.__old = 1")
        rescan(ui1)
        ui1.wait_for("dashboard", "Boolean(document.getElementById('main')._ov && !document.getElementById('main')._ov.__old)", timeout=10)
        time.sleep(0.5)

    assert ui1.eval("dashboard", f"mc.ringPath({a!r})")["result"] is True
    composer_keys(ui1)
    refreshed()
    for settle in ("at once", "settled"):
        assert ui1.state()["keys"] == "text", f"a refresh took the keys out of the composer ({settle})"
        time.sleep(0.5)
    assert ringed(ui1) != names[a], "a refresh focused the ringed hex with the keys in the composer"
    assert ui1.eval("dashboard", "mc.focus().path")["result"] == a, "the ring waiting for the keys isn't Center's focus"
    print("ok  refresh with the keys in the composer: they stay there, no hex focused; the ring still reads as Center's")
    press(ui1, "keys")  # natively, as show() hands them over: CenterWeb's keysBack / focus event rings it again
    wait_state(ui1, lambda st: st["keys"] == "page", "the page has the keys")
    try:
        ui1.wait_for("dashboard", f"document.activeElement?.dataset?.name === {names[a]!r}", timeout=5)
    except TimeoutError as e:
        if not str(e).startswith("wait_for("):
            raise
        def _probe(fn, label):
            try:
                return fn()
            except Exception as err:
                return f"<{label} failed: {err}>"
        diag = _probe(lambda: ui1.eval("dashboard", "({active: document.activeElement?.tagName, id: document.activeElement?.id || null, name: document.activeElement?.dataset?.name || null, hasFocus: document.hasFocus(), keysAway, ringLater, page: ui.page?.name || null})"), "eval")
        st = _probe(ui1.state, "state")
        keys = st.get("keys", st) if isinstance(st, dict) else st
        raise TimeoutError(f"{e}; state.keys={keys!r} diag={diag}") from e
    print("ok  the keys back in the page (natively): the ring comes back with them")
    refreshed()
    assert ringed(ui1) == names[a] and ui1.state()["keys"] == "page", "a refresh with the page's keys lost the ring"
    ring_moves(ui1, names[a])
    print("ok  refresh with the page's keys: the ring stays, and j moves it")
    assert ui1.eval("dashboard", f"mc.ringPath({a!r})")["result"] is True
    composer_keys(ui1)
    refreshed()  # the ring waits for the keys; the floor bar's way down still follows it
    assert ui1.eval("terminal", f"term.follow({b!r})")["result"] is True  # the Basement on another workspace first
    press(ui1, "click:Floors#2@dashboard")
    landed(ui1, False, "the floor bar goes down")
    ui1.wait_for("terminal", f"{BASEMENT} && window.term.focusInfo().path === {a!r}", timeout=10)
    print("ok  the floor bar's way down after a refresh with the keys in the composer: the Basement follows the ring")


FS_TOG = "document.getElementById('fs-logtog')"


def fs_folded(ui1: uitest.UITestSession) -> bool | None:
    """The Full send log's fold, as its toggle and body both say it (None: they disagree)."""
    r = ui1.eval("dashboard", f"[{FS_TOG}.getAttribute('aria-expanded'), document.getElementById('fslog-b').hidden]")["result"]
    return {("false", True): True, ("true", False): False}.get(tuple(r))


FS_H = "document.querySelector('.fslog').offsetHeight"


def fs_h(ui1: uitest.UITestSession) -> int:
    return ui1.eval("dashboard", FS_H)["result"]


def fs_click(ui1: uitest.UITestSession, folded: bool) -> None:
    """A real click on the log's toggle, until it reads `folded` (a click as the view lands can hit the page it replaces)."""
    for _ in range(3):
        if fs_folded(ui1) is folded:
            return
        assert ui1.native_click("dashboard", "#fs-logtog")["ok"]
        time.sleep(0.3)
    assert fs_folded(ui1) is folded, f"a click didn't {'fold' if folded else 'open'} the log"


def verify_fullsend_tips(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """A real pointer on an agent's bar opens its tip (issue 767), whole and inside the window; off the page, it goes."""
    bar = ".fsl[data-lane=agents] .fsbar"
    for look in ("light", "dark"):
        ui1.action("setAppearance", mode=look)
        assert ui1.native_hover("dashboard", bar)["ok"]
        ui1.wait_for("dashboard", "Boolean(document.getElementById('fstip'))", timeout=5)
        tip = ui1.eval("dashboard", "(() => { const t = document.getElementById('fstip'), r = t.getBoundingClientRect();"
                                    " return {text: t.textContent, inside: r.left >= 0 && r.top >= 0 && r.right <= innerWidth && r.bottom <= innerHeight}; })()")["result"]
        assert tip["inside"] and " on " in tip["text"] and "Started by" in tip["text"], tip
        time.sleep(0.4)
        assert ui1.screenshot(shot := shot_dir / f"fullsend-tip-{look}.png", window="dashboard")["ok"]
        assert_png(shot)
        assert ui1.native_hover("dashboard", leave=True)["ok"]
        ui1.wait_for("dashboard", "!document.getElementById('fstip')", timeout=5)
    print("ok  a native hover opens a timeline bar's tip, and leaving puts it away")


def verify_fullsend_timeline_drag(
    ui1: uitest.UITestSession, name: str, path: str, branch: str, home: Path, shot_dir: Path, refreshed,
) -> None:
    """Native WKWebView drag checks on the Full send workspace log timeline (issue 692): left/right edge resize,
    inside scrubbing with fixed duration, live updates during held drag, survival across refresh, and release."""
    now = int(time.time())
    state_dir = home / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    card_path = state_dir / f"{urllib.parse.quote(name, safe='')}.json"
    prev_card = card_path.read_text() if card_path.exists() else None
    fs_path = home / "fullsend.json"
    prev_fs = fs_path.read_text() if fs_path.exists() else None
    acts = [
        {"ts": now - 9 * 3600 - 1800, "kind": "stage", "step": "mr_open", "summary": "(new) → 1.0 mr_open/agent", "ok": True},
        {"ts": now - 9 * 3600, "kind": "dispatch", "step": "mr_open", "summary": "Dispatched claude for mr_open", "agent": "claude", "ok": True},
        {"ts": now - 8 * 3600, "kind": "agent_done", "step": "mr_open", "summary": "claude finished mr_open", "agent": "claude", "secs": 3600, "ok": True},
        {"ts": now - 7 * 3600, "kind": "decided", "step": "ci_green", "summary": "Chief answered for you: rerun CI", "ok": True},
        {"ts": now - 6 * 3600, "kind": "stage", "step": "ci_green", "summary": "1.0 mr_open/agent → 2.0 ci_green/ci", "ok": True},
        {"ts": now - 5 * 3600, "kind": "dispatch", "step": "verified", "summary": "Dispatched codex for verified", "agent": "codex", "ok": True},
        {"ts": now - 4 * 3600, "kind": "agent_done", "step": "verified", "summary": "codex finished verified", "agent": "codex", "secs": 3600, "ok": True},
        {"ts": now - 3 * 3600, "kind": "decided", "step": "verified", "summary": "Chief answered for you: keep going", "ok": True},
        {"ts": now - 2 * 3600, "kind": "dispatch", "step": "verified", "summary": "Dispatched claude for verified", "agent": "claude", "ok": True},
        {"ts": now - 3600, "kind": "agent_done", "step": "verified", "summary": "claude finished verified", "agent": "claude", "secs": 3600, "ok": True},
        {"ts": now - 600, "kind": "decided", "step": "merge", "summary": "Chief answered for you: ready to merge", "ok": True},
    ]
    br_js = (
        "(() => { const br = document.getElementById('fs-brush'); if (!br) return null;"
        " return {w0: Number(br.dataset.w0), w1: Number(br.dataset.w1), r0: Number(br.dataset.r0), r1: Number(br.dataset.r1),"
        " range: document.getElementById('fs-wrange')?.textContent || '',"
        " rows: document.querySelectorAll('.fslog .fse').length,"
        " nowLines: document.querySelectorAll('.fslanes .fsnowl').length,"
        " scrub: document.body.classList.contains('fsscrub'), edge: document.body.classList.contains('fsedge')}; })()"
    )
    try:
        fs_path.write_text(json.dumps({"members": {path: {"name": name, "card": name, "since": now - 10 * 3600, "branch": branch}}}))
        card_path.write_text(json.dumps({"ws": name, "activity": list(reversed(acts))}))
        refreshed()
        row_sel = f".fsrow[data-fs={json.dumps(name)}]"
        assert ui1.native_drag("dashboard", row_sel, hold=True)["ok"]  # a press, and a snapshot that changed the board before its release
        assert ui1.eval("dashboard", "(() => { mc.update({...ui.raw, rev: 'mid-press', halves: null}); return press.owed.length > 0 })()")["result"] is True
        assert ui1.native_drag("dashboard", None, 0)["ok"]
        ui1.wait_for("dashboard", "Boolean(document.getElementById('fs-brush')) && !press.owed.length", timeout=5)
        print("ok  a snapshot landing between a native press and its release keeps the click")
        assert ui1.native_click("dashboard", "#fs-close")["ok"]
        ui1.wait_for("dashboard", "!document.getElementById('fs-brush')", timeout=5)
        assert ui1.native_click("dashboard", row_sel)["ok"]
        ui1.wait_for("dashboard", "Boolean(document.getElementById('fs-brush'))", timeout=10)

        s0 = ui1.eval("dashboard", br_js)["result"]
        assert s0 and s0["nowLines"] == 5 and s0["range"].endswith(" to now"), s0

        assert ui1.native_drag("dashboard", "#fs-brush-l", hold=True, dx=-120)["ok"]
        ui1.wait_for("dashboard", f"document.body.classList.contains('fsedge') && Number(document.getElementById('fs-brush').dataset.w0) < {s0['w0'] - 600}", timeout=5)
        l_mid = ui1.eval("dashboard", br_js)["result"]
        assert abs(l_mid["w1"] - s0["w1"]) <= 5 and l_mid["rows"] > s0["rows"], (s0, l_mid)
        assert ui1.native_drag("dashboard", None, dx=0)["ok"]
        ui1.wait_for("dashboard", "!document.body.classList.contains('fsedge')", timeout=5)
        l_rel = ui1.eval("dashboard", br_js)["result"]
        assert abs(l_rel["w0"] - l_mid["w0"]) <= 2 and abs(l_rel["w1"] - l_mid["w1"]) <= 5, (l_mid, l_rel)
        print("ok  native drag on left timeline edge widens live with right edge fixed and holds on release")

        assert ui1.native_drag("dashboard", "#fs-brush-r", hold=True, dx=-90)["ok"]
        ui1.wait_for("dashboard", f"document.body.classList.contains('fsedge') && Number(document.getElementById('fs-brush').dataset.w1) < {l_rel['w1'] - 600}", timeout=5)
        r_mid = ui1.eval("dashboard", br_js)["result"]
        assert abs(r_mid["w0"] - l_rel["w0"]) <= 2 and r_mid["nowLines"] == 0 and not r_mid["range"].endswith(" to now"), (l_rel, r_mid)
        assert ui1.native_drag("dashboard", None, dx=0)["ok"]
        ui1.wait_for("dashboard", "!document.body.classList.contains('fsedge')", timeout=5)
        r_rel = ui1.eval("dashboard", br_js)["result"]
        assert abs(r_rel["w0"] - l_rel["w0"]) <= 2 and abs(r_rel["w1"] - r_mid["w1"]) <= 2, (r_mid, r_rel)
        print("ok  native drag on right timeline edge narrows live with left edge fixed and holds on release")

        dur = r_rel["w1"] - r_rel["w0"]
        assert ui1.native_drag("dashboard", "#fs-brush", hold=True, dx=-90)["ok"]
        ui1.wait_for("dashboard", f"document.body.classList.contains('fsscrub') && Number(document.getElementById('fs-brush').dataset.w0) < {r_rel['w0'] - 600}", timeout=5)
        sc_mid = ui1.eval("dashboard", br_js)["result"]
        assert abs((sc_mid["w1"] - sc_mid["w0"]) - dur) <= 5, (dur, sc_mid)
        refreshed()
        assert ui1.native_drag("dashboard", None, dx=30)["ok"]
        ui1.wait_for("dashboard", "!document.body.classList.contains('fsscrub')", timeout=5)
        sc_rel = ui1.eval("dashboard", br_js)["result"]
        assert sc_rel["w0"] > sc_mid["w0"] + 100 and abs((sc_rel["w1"] - sc_rel["w0"]) - dur) <= 5, (sc_mid, sc_rel)
        print("ok  native drag inside timeline scrubs live with fixed duration, survives refresh, and holds on release")

        for look in ("light", "dark"):
            ui1.action("setAppearance", mode=look)
            time.sleep(0.4)
            assert ui1.screenshot(shot := shot_dir / f"fullsend-timeline-{look}.png", window="dashboard")["ok"]
            assert_png(shot)
        verify_fullsend_tips(ui1, shot_dir)
        ui1.action("setAppearance", mode="system")
        assert ui1.native_click("dashboard", "#fs-close")["ok"]
        ui1.wait_for("dashboard", "!document.getElementById('fs-brush')", timeout=5)
    finally:
        ui1.native_drag("dashboard", None, 0)
        if prev_card is None:
            card_path.unlink(missing_ok=True)
        else:
            card_path.write_text(prev_card)
        if prev_fs is not None:
            fs_path.write_text(prev_fs)


TAB_WAIT_PRED = (
    "(window.__tabSeq || 0) > window.__tabBefore"
    " && document.activeElement !== window.__prev"
    " && (!window.__prev?.id || document.activeElement?.id !== window.__prev.id)"
)


def tab_to_id(ui: uitest.UITestSession, target: str, want_id: str, *, limit: int = 40, what: str = "") -> list[str]:
    """Press native Tab until `document.activeElement.id == want_id`, waiting for each async WebKit Tab keydown
    and focus move before reading again (issue 846). Returns the visited activeElement trail and includes it in any failure."""
    label = what or f"#{want_id}"
    seen: list[str] = []
    read_js = (
        "(() => {"
        " if (!window.__tabTrack) { window.__tabSeq = 0; window.__tabTrack = true;"
        "   window.addEventListener('keydown', e => { if (e.key === 'Tab') window.__tabSeq++ }, true); }"
        " window.__prev = document.activeElement; window.__tabBefore = window.__tabSeq;"
        " const e = window.__prev;"
        " return [e?.id || '', e ? (e.id || e.tagName + (e.className ? '.' + String(e.className).split(' ')[0] : '')) : 'null']; })()"
    )
    for i in range(limit + 1):
        cur = ui.eval(target, read_js)
        assert cur.get("ok"), cur
        cur_id, desc = cur["result"]
        seen.append(desc)
        if cur_id == want_id:
            return seen
        if i == limit:
            break
        assert ui.key(target, "tab")["ok"]
        try:  # native keys reach WebKit asynchronously; require Tab keydown so an intervening focus reset can't satisfy the wait
            ui.wait_for(target, TAB_WAIT_PRED, timeout=3)
        except TimeoutError as e:
            if not str(e).startswith("wait_for("):
                raise
            at = ui.eval(target, "(document.activeElement?.id || document.activeElement?.className || document.activeElement?.tagName || '')")
            raise AssertionError(f"Tab stalled on {at.get('result', at)!r} before reaching {label} (visited: {seen})") from e
    raise AssertionError(f"Tab never reaches {label} after {limit} presses (visited: {seen})")


def verify_fullsend_panel(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """Full send's log panel along the bottom (fsLog), in the real WKWebView: a real click folds and opens it; a real drag on
    its top edge resizes it, a drag held across a refresh carries on, and a double click restores the default; Tab reaches
    its toggle (with Full Keyboard Access, `ui1`'s launch argument), and Return and Space open and fold it with the keys
    kept; a refresh keeps the fold and the keys where they were (the page, or the chat composer); ⌘R's reload brings it
    back folded. With the Decision Queue open a refresh takes the composer's keys in every view, on main too: not this one's. The toggle's own focus across a refresh is test_dashboard.cjs's:
    a --uitest instance is never the active app (document.hasFocus() is false), so renderMain restores no #main focus here."""
    be_on(ui1, True, "up")
    home = Path(ui1.ping()["greenlightHome"])
    name, path, branch = ui1.eval("dashboard", "[ui.raw.pucks[0].name, ui.raw.pucks[0].path, ui.raw.pucks[0].branch || '']")["result"]
    fs = home / "fullsend.json"  # the fixture's workspace handed to Chief, as fullsend.py keeps it: every rescan reads it
    fs.write_text(json.dumps({"members": {path: {"name": name, "card": name, "since": time.time() - 7200, "branch": branch}}}))

    def refreshed() -> None:  # a rescan: a newer snapshot landed and ran renderMain (keeping .fsv in place)
        prev = ui1.eval("dashboard", "(() => { const v = document.querySelector('.fsv'); if (v) v.__keep = 1; return ui.lastSnapSig })()")["result"]
        rescan(ui1)
        ui1.wait_for("dashboard", f"Boolean(document.querySelector('.fsv') && ui.lastSnapSig !== {prev!r})", timeout=30)
        assert ui1.eval("dashboard", "Boolean(document.querySelector('.fsv')?.__keep)")["result"] is True, "a refresh replaced .fsv instead of updating it in place"
        time.sleep(0.5)

    try:
        rescan(ui1)
        ui1.wait_for("dashboard", f"ui.raw.pucks.some(p => p.name === {name!r} && p.full_send)", timeout=30)  # one feed (#318): the stream's next frame, ~5 s apart, slower under the suite's load
        assert ui1.native_click("dashboard", "#fsbox")["ok"]
        ui1.wait_for("dashboard", "Boolean(document.getElementById('fs-logtog'))", timeout=5)
        for look in ("light", "dark"):
            ui1.action("setAppearance", mode=look)
            time.sleep(0.4)
            for folded in (False, True):
                fs_click(ui1, folded)
                shot = shot_dir / f"fullsend-panel-{'folded' if folded else 'open'}-{look}.png"
                assert ui1.screenshot(shot, window="dashboard")["ok"]
                assert_png(shot)
        assert ui1.state()["keys"] == "page"
        print("ok  real clicks open and fold Full send's log")

        fs_click(ui1, False)  # the grip shows on the open log only
        h0 = fs_h(ui1)
        bad = ui1.native_drag("dashboard", "#fs-grip", 1e20)  # refused before the press: no trap, no button left down
        assert not bad["ok"] and "out of range" in bad["error"] and fs_h(ui1) == h0, bad
        assert ui1.native_drag("dashboard", "#fs-grip", -60)["ok"]  # its top edge up 60 points: 60 taller
        ui1.wait_for("dashboard", f"Math.abs({FS_H} - {h0 + 60}) <= 1 && !document.body.classList.contains('fsrsz')", timeout=5)
        print(f"ok  a native drag on the log's top edge resizes it ({h0} → {fs_h(ui1)} px)")
        h1 = fs_h(ui1)
        assert ui1.native_drag("dashboard", "#fs-grip", -40, hold=True)["ok"]
        ui1.wait_for("dashboard", f"Math.abs({FS_H} - {h1 + 40}) <= 1 && document.body.classList.contains('fsrsz')", timeout=5)
        refreshed()  # a snapshot lands with the button still down: renderMain reconciles Full send under the pointer
        assert abs(fs_h(ui1) - (h1 + 40)) <= 1, "a refresh mid-drag lost the dragged height"
        assert ui1.native_drag("dashboard", None, 30)["ok"]  # carry on down, then let go
        ui1.wait_for("dashboard", f"Math.abs({FS_H} - {h1 + 10}) <= 1 && !document.body.classList.contains('fsrsz')", timeout=5)
        assert ui1.eval("dashboard", "localStorage.getItem('fsLogH')")["result"] == str(fs_h(ui1)), "the dragged height isn't kept"
        h2 = fs_h(ui1)
        assert ui1.native_drag("dashboard", "#fs-grip", 2)["ok"]  # a jitter on the grip: no resize
        time.sleep(0.3)
        assert fs_h(ui1) == h2, "a 2-point jitter resized the log"
        print("ok  a held native drag carries on across a refresh, and a jitter keeps the height")
        assert ui1.native_click("dashboard", "#fs-grip", count=2)["ok"]  # a native double click: the default again, nothing kept
        ui1.wait_for("dashboard", f"Math.abs({FS_H} - {h0}) <= 1 && !localStorage.getItem('fsLogH')", timeout=5)
        print(f"ok  a native double click on the log's top edge restores its default ({h2} → {fs_h(ui1)} px)")
        fs_click(ui1, True)  # folded again, for the keys below

        tab_to_id(ui1, "dashboard", "fs-logtog", limit=40, what="the log's toggle")
        for k, folded in (("return", False), ("space", True)):
            assert ui1.key("dashboard", k)["ok"]
            ui1.wait_for("dashboard", f"{FS_TOG}.getAttribute('aria-expanded') === {str(not folded).lower()!r}", timeout=5)
            assert fs_folded(ui1) is folded and ui1.eval("dashboard", "document.activeElement?.id")["result"] == "fs-logtog", f"{k}: the keys left the toggle"
            print(f"ok  native {k} {'folds' if folded else 'opens'} the log; the keys stay on its toggle")
        refreshed()
        assert fs_folded(ui1) is True and ui1.state()["keys"] == "page", "a refresh opened the folded log, or took the page's keys"
        print("ok  refresh with the page's keys: still folded, the keys still the page's")

        composer_keys(ui1)
        refreshed()
        for settle in ("at once", "settled"):
            assert ui1.state()["keys"] == "text", f"a refresh took the keys out of the composer ({settle})"
            time.sleep(0.5)
        assert fs_folded(ui1) is True
        print("ok  refresh in Full send with the keys in the composer: they stay there")

        press(ui1, "keys")
        ui1.eval("dashboard", "(() => { window.__old = 1; return true })()")  # on window, not .fsv: only a reload clears it, never a re-render
        press(ui1, "reload")  # ⌘R: Window › Reload Dashboard
        ui1.wait_for("dashboard", "Boolean(document.getElementById('fs-logtog') && !window.__old)", timeout=15)
        assert fs_folded(ui1) is True, "a reload opened the folded log"
        print("ok  ⌘R reloads Center on Full send with the log still folded")
        fs_click(ui1, False)
        verify_fullsend_timeline_drag(ui1, name, path, branch, home, shot_dir, refreshed)

        # Issue 421: the row's right-hand button (Jump here: the fixture's agent isn't asking) goes down to its session
        go = "#fsans-" + ui1.eval("dashboard", f"cssId({name!r})")["result"]
        for look in ("light", "dark"):
            ui1.action("setAppearance", mode=look)
            time.sleep(0.4)
            assert ui1.screenshot(shot := shot_dir / f"fullsend-jump-{look}.png", window="dashboard")["ok"]
            assert_png(shot)
        ui1.action("setAppearance", mode="system")
        assert ui1.eval("dashboard", f"document.querySelector({go!r})?.textContent")["result"] == "Jump"
        assert ui1.native_click("dashboard", go)["ok"]
        landed(ui1, False, "the Full send row's Jump goes down")
        ui1.wait_for("terminal", f"window.term && term.focusInfo().path === {path!r}", timeout=10)
        print("ok  a real click on a Full send row's Jump opens its workspace in the Basement")
        be_on(ui1, True, "back up")
    finally:
        fs.unlink(missing_ok=True)
        ui1.action("setAppearance", mode="system")
        ui1.native_drag("dashboard", None, 0)  # a drag a failure left held lets go
        ui1.eval("dashboard", "(() => { if (ui.dq?.open) dqClose(true); fsGripReset(); return mc.paletteAction('view', 'overview') })()")
        rescan(ui1)
        ui1.wait_for("dashboard", "document.querySelectorAll('#main .cell').length >= 2", timeout=15)


def fs_members(home: Path) -> list[str]:
    """The names fullsend.py keeps handed to Chief, as the real `dash.py fullsend` wrote them."""
    try:
        return [m.get("name") for m in json.loads((home / "fullsend.json").read_text())["members"].values()]
    except (OSError, ValueError, KeyError):
        return []


def fs_wait(home: Path, name: str, on: bool, how: str) -> None:
    """fullsend.json holds `name` (on) or not, as the real dash.py fullsend left it after a click."""
    end = time.monotonic() + 30
    while (name in fs_members(home)) is not on and time.monotonic() < end:
        time.sleep(0.3)
    assert (name in fs_members(home)) is on, f"{how}: dash.py fullsend {'on' if on else 'off'} never landed"


def board_shots(ui: uitest.UITestSession, shot_dir: Path, tag: str, still: str = "true") -> None:
    """Light and dark shots of the dashboard; `still`: a predicate that must hold after each (a toast still up)."""
    for look in ("light", "dark"):
        ui.action("setAppearance", mode=look)
        time.sleep(0.4)
        shot = shot_dir / f"{tag}-{look}.png"
        assert ui.screenshot(shot, window="dashboard")["ok"]
        assert_png(shot)
        assert ui.eval("dashboard", still)["result"] is True, f"{tag}-{look}: the shot missed what it's of"


def toast_shots(ui: uitest.UITestSession, shot_dir: Path, tag: str, toast: str) -> None:
    """Pause dismissal while two appearance changes and PNG captures can take longer than the toast's lifetime."""
    assert ui.eval("dashboard", f"Boolean({toast}) && (clearTimeout(ui.toast.t), true)")["result"] is True
    try:
        board_shots(ui, shot_dir, tag, still=f"Boolean({toast})")
    finally:
        ui.eval("dashboard", "ui.toast.done && (toastTimer(NOTE_MS), true)")


def fs_cmd_click(ui: uitest.UITestSession, home: Path, name: str, sel: str, tag: str, shot_dir: Path) -> None:
    """A native ⌘-click on `sel` hands `name` to Chief: the toast, the real fullsend.json, nothing opened or docked; then back."""
    toast = "/Sent to Full send/.test(document.querySelector('.toast')?.textContent || '')"
    assert ui.native_click("dashboard", sel, mods=("cmd",))["ok"]
    ui.wait_for("dashboard", toast, timeout=5)
    toast_shots(ui, shot_dir, tag, toast)
    fs_wait(home, name, True, f"a native ⌘-click on {sel}")
    assert ui.eval("dashboard", "ui.page ?? null")["result"] is None and name not in ui.state()["attached"], "⌘-click opened it or docked it"
    rescan(ui)
    ui.wait_for("dashboard", f"ui.raw.pucks.some(p => p.name === {name!r} && p.full_send)", timeout=30)
    assert ui.eval("dashboard", f"!document.querySelector({sel!r})")["result"] is True, "it came back on the next snapshot"
    ui.eval("dashboard", f"(() => {{ fullSend([{name!r}], false); return true }})()")  # back to the board for the next check
    fs_wait(home, name, False, "giving it back")
    rescan(ui)
    ui.wait_for("dashboard", f"Boolean(document.querySelector({sel!r}))", timeout=30)


def verify_board_click_modifiers(ui: uitest.UITestSession, shot_dir: Path) -> None:
    """#419 through real AppKit clicks with the modifier flags on the event: ⌘⌥ on a hex docks it in the main chat's context
    (Core.attached) and again takes it out; ⌘ on a hex, then on a List row, hands it to Chief: the real dash.py fullsend
    writes fullsend.json, the toast says so, and the next snapshot keeps it off the board. Neither opens the page.
    A stack hub, a double-click and a row's Answer button: verify_board_click_edges, on the `stack` fixture."""
    home = Path(ui.ping()["greenlightHome"])
    # Settle on a real scan first, as verify_board_click_edges does: last.json's seeded steps put fix-auth in review (raised,
    # first on the board), and the scan's frame re-derives every step from the stubbed forge (queued), which re-sorts the board.
    # Landing mid-check, it slid the hex away from the resting pointer, the other hex's hover card opened over it, and the
    # second ⌘⌥-click hit the card.
    rescan(ui)
    ui.wait_for("dashboard", "(ui.raw?.pucks || []).length >= 2 && ui.raw.pucks.every(p => p.step === 'freeform')", timeout=30)
    # Re-sorted, the hexes slide to their new places: a click on the way lands on whichever is passing, or leaves its card open.
    ui.wait_for("dashboard", "!oneShots(document.getElementById('main')).length", timeout=10)
    name = ui.eval("dashboard", "document.querySelector('#main .cell[data-dock]').dataset.dock")["result"]
    hexsel, rowsel = f'#main .cell[data-dock="{name}"]', f'.lrow[data-dock="{name}"] .lmain'
    try:
        assert ui.native_click("dashboard", hexsel, mods=("cmd", "alt"))["ok"]
        wait_state(ui, lambda st: name in st["attached"], "a native ⌘⌥-click docks the hex in the chat's context")
        assert ui.eval("dashboard", "ui.page ?? null")["result"] is None and name not in fs_members(home), "⌘⌥-click opened it or sent it"
        board_shots(ui, shot_dir, "board-dock-cmd-alt", still=f"Boolean(document.querySelector({hexsel!r} + '.indock'))")
        assert ui.native_click("dashboard", hexsel, mods=("cmd", "alt"))["ok"]
        wait_state(ui, lambda st: name not in st["attached"], "a second native ⌘⌥-click takes it out")
        print("ok  native ⌘⌥-click docks a hex into chat context and takes it out again, opening nothing")

        fs_cmd_click(ui, home, name, hexsel, "board-fullsend-cmd-hex", shot_dir)
        print("ok  native ⌘-click hands a hex to Full send: fullsend.json has it, the toast says so, the next snapshot keeps it off")
        assert ui.native_click("dashboard", "#bar .seg button[data-view=list]")["ok"]
        ui.wait_for("dashboard", f"Boolean(document.querySelector({rowsel!r}))", timeout=10)
        fs_cmd_click(ui, home, name, rowsel, "board-fullsend-cmd-row", shot_dir)
        print("ok  native ⌘-click on a List row hands it to Full send the same way")

        assert ui.key("dashboard", "?")["ok"]
        ui.wait_for("dashboard", "/⌘⌥-click/.test(document.querySelector('.kdlg')?.textContent || '')", timeout=5)
        board_shots(ui, shot_dir, "board-keys-sheet", still="Boolean(document.querySelector('.kdlg'))")
        assert ui.key("dashboard", "escape")["ok"]
        print("ok  ? lists ⌘-click and ⌘⌥-click")
    finally:  # never an assert here: it would hide the failure that got us here
        for undo in (
            lambda: (home / "fullsend.json").unlink(missing_ok=True) if name in fs_members(home) else None,
            lambda: ui.eval("dashboard", "(() => { document.querySelector('.kdlg') && document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'})); return mc.paletteAction('view', 'overview') })()"),
            lambda: ui.action("setAppearance", mode="system"),
            lambda: rescan(ui),
            lambda: ui.wait_for("dashboard", f"Boolean(document.querySelector({hexsel!r}))", timeout=30),
        ):
            with contextlib.suppress(Exception):
                undo()


LAYOUTS = {"min": 480, "1280": 1280, "wide": 2200}  # window widths: Center's minimum (clamped up), a 1280pt
# window (the page is ~810 beside the chat, under the page's 900 breakpoint), and one whose page is past 1280: the chat
# keeps ~a third of a window's width, so a 2000pt one left the page at 1268 on mini (1920px screen); 2200 gives ~1396


def page_width(ui: uitest.UITestSession, window_width: int) -> int:
    """Resize the dashboard's window (clamped to Center's minimum) and return the page's own width."""
    assert ui.action("resize", window="dashboard", width=window_width, height=760)["ok"]
    time.sleep(0.4)
    return ui.eval("dashboard", "innerWidth")["result"]


def verify_board_click_edges(ui: uitest.UITestSession, shot_dir: Path) -> None:
    """#419's edges through real AppKit clicks, on the `stack` fixture once its launch scan has settled (a stack of 4, a
    working hex, a waiting agent's row):
    ⌘⌥ on a stack hub docks the stack and ⌘ sends every member, neither drilling in; a native double ⌘-click
    (clickCount 1, then 2) on a List row sends only that row, not the one that slides up under the pointer; ⌘ on a
    row's Answer button keeps the button's own click. Light and dark shots: the ? sheet at each of LAYOUTS, the
    stack's toast at `wide` and the row's at `min` (verify_board_click_modifiers shoots the hex's at `1280`).
    The hub goes first: the driver doesn't move the pointer between clicks, and a pointer left on a hub fans it out over
    its neighbours, as one left on a hex keeps its card up."""
    home = Path(ui.ping()["greenlightHome"])
    toast = "/Sent to Full send/.test(document.querySelector('.toast')?.textContent || '')"
    unopened = "!ui.page && !ui.drill"  # a hub under the pointer fans out (ui.openStack): that's hover; a click drills in
    hub = "document.querySelector('#main .hub[data-dock]')?.dataset.dock"
    give = lambda names: ui.eval("dashboard", f"(() => {{ fullSend({json.dumps(names)}, false); return true }})()")  # noqa: E731  the rows' return buttons
    try:
        rescan(ui)  # the app's launch scan re-derives every step from the stubbed forge: settle on it first
        ui.wait_for("dashboard", "(ui.raw?.pucks || []).some(p => p.step === 'freeform')", timeout=30)  # no MRs: a real scan's step
        assert page_width(ui, LAYOUTS["wide"]) >= 1280, "no window wide enough for a 1280 page beside the chat"
        ui.wait_for("dashboard", f"Boolean({hub})", timeout=20)
        stack, members = ui.eval("dashboard", f"(() => {{ const s = {hub}; return [s, ui.dk[s].members.map(p => p.name)] }})()")["result"]
        hubsel = f'#main .hub[data-dock="{stack}"]'
        assert len(members) >= 3, members
        assert ui.native_click("dashboard", hubsel, mods=("cmd", "alt"))["ok"]
        wait_state(ui, lambda st: stack in st["attached"], "a native ⌘⌥-click docks the stack in the chat's context")
        assert ui.eval("dashboard", unopened)["result"] is True and not fs_members(home), "⌘⌥ on a hub drilled in or sent it"
        board_shots(ui, shot_dir, "board-dock-cmd-alt-stack", still=f"Boolean(document.querySelector({hubsel!r} + '.indock'))")
        assert ui.native_click("dashboard", hubsel, mods=("cmd", "alt"))["ok"]
        wait_state(ui, lambda st: stack not in st["attached"], "a second native ⌘⌥-click takes the stack out")
        print("ok  native ⌘⌥-click docks a stack hub into chat context and takes it out, without drilling in")

        assert ui.native_click("dashboard", hubsel, mods=("cmd",))["ok"]
        ui.wait_for("dashboard", f"/{len(members)} workspaces/.test(document.querySelector('.toast')?.textContent || '')", timeout=5)
        toast_shots(ui, shot_dir, "board-fullsend-cmd-stack-wide", toast)
        for n in members:
            fs_wait(home, n, True, f"a native ⌘-click on the stack hub ({n})")
        assert sorted(fs_members(home)) == sorted(members), f"the hub sent more than its stack: {fs_members(home)}"
        assert ui.eval("dashboard", f"{unopened} && !document.querySelector({hubsel!r})")["result"] is True, "the hub drilled in or stayed"
        assert stack not in ui.state()["attached"], "⌘ on a hub docked it"
        print(f"ok  native ⌘-click on a stack hub hands all {len(members)} members to Full send, without drilling in")
        give(members)
        for n in members:
            fs_wait(home, n, False, "giving the stack back")
        ui.wait_for("dashboard", f"Boolean(document.querySelector({hubsel!r})) && !({toast})", timeout=15)

        page_width(ui, LAYOUTS["min"])
        # List by its button, not the page's < 560 fallback: the chat pane keeps a share of the wide window's growth, so
        # back at Center's minimum the page can be ~574 wide, an overview (CI run 48039026555)
        assert ui.native_click("dashboard", "#bar .seg button[data-view=list]")["ok"]
        ui.wait_for("dashboard", "document.querySelectorAll('#main .lrow[data-dock]').length >= 2", timeout=10)
        # Two adjacent rows in the 4-row Queued section: removing `one` keeps the section and its .lsum chip intact, so `below` always slides right under click 2
        one, below = ui.eval("dashboard", f"[...document.querySelectorAll('#main .lrow[data-dock]')].map(e => e.dataset.dock).filter(n => {json.dumps(members)}.includes(n)).slice(0, 2)")["result"]
        assert ui.eval("dashboard", "(() => { window.__det = []; addEventListener('click', e => __det.push([e.detail, e.target.closest && e.target.closest('[data-dock]')?.dataset.dock || null]), true); return true })()")["result"]
        assert ui.native_click("dashboard", f'#main .lrow[data-dock="{one}"] .lmain', mods=("cmd",), count=2)["ok"]
        ui.wait_for("dashboard", toast, timeout=5)
        toast_shots(ui, shot_dir, "board-fullsend-cmd-row-min", toast)
        fs_wait(home, one, True, "a native double ⌘-click on a List row")
        time.sleep(1)  # a second send would be a second dash.py fullsend, landing after the first
        assert ui.eval("dashboard", "__det")["result"] == [[1, one], [2, below]], "click 2 never reached the slid-up row as detail 2"
        assert fs_members(home) == [one], f"a double ⌘-click sent more than the row aimed at ({below} slid up): {fs_members(home)}"
        print("ok  native double ⌘-click on a List row (Center's narrowest) sends only that row, not the one that slides up")
        give([one])
        fs_wait(home, one, False, "giving it back")
        # Widen off LAYOUTS["min"] before switching back: below 560px of #main, Overview is intentionally disabled.
        page_width(ui, LAYOUTS["1280"])
        ui.wait_for("dashboard", "Boolean(document.querySelector('#bar .seg button[data-view=overview]:not(:disabled)'))", timeout=10)
        assert ui.native_click("dashboard", "#bar .seg button[data-view=overview]")["ok"]  # the ? sheet's shots over the overview
        ui.wait_for("dashboard", "ui.view === 'overview'", timeout=5)

        for label, size in LAYOUTS.items():
            page_width(ui, size)
            assert ui.key("dashboard", "?")["ok"]
            ui.wait_for("dashboard", "/⌘⌥-click/.test(document.querySelector('.kdlg')?.textContent || '')", timeout=5)
            board_shots(ui, shot_dir, f"board-keys-sheet-{label}", still="Boolean(document.querySelector('.kdlg'))")
            assert ui.key("dashboard", "escape")["ok"]
            ui.wait_for("dashboard", "!document.querySelector('.kdlg')", timeout=5)
        print("ok  ? lists ⌘-click and ⌘⌥-click at Center's narrowest, a 1280pt window and a 1280px page, light and dark")

        assert ui.native_click("dashboard", "#bar .seg button[data-view=list]")["ok"]
        ui.wait_for("dashboard", "Boolean(document.querySelector('.lrow[data-dock] .lbtn'))", timeout=10)  # the seeded waiting agent's row
        asked = ui.eval("dashboard", "document.querySelector('.lrow[data-dock] .lbtn').closest('.lrow').dataset.dock")["result"]
        btn = f'.lrow[data-dock="{asked}"] .lbtn'
        assert ui.eval("dashboard", f"document.querySelector({btn!r}).textContent")["result"] == "Answer"
        assert ui.native_click("dashboard", btn, mods=("cmd",))["ok"]
        ui.wait_for("dashboard", f"ui.answering === {asked!r} && Boolean(document.querySelector('.sheet[role=dialog]'))", timeout=10)
        time.sleep(1)  # a send would be a dash.py fullsend landing about now
        assert not fs_members(home) and asked not in ui.state()["attached"], "⌘ on the Answer button sent or docked its row"
        assert ui.eval("dashboard", f"!({toast})")["result"] is True, "⌘ on the Answer button showed the Full send toast"
        print("ok  native ⌘-click on a List row's Answer button opens its answer sheet, sends nothing")
    finally:
        if fs_members(home):
            give(fs_members(home))
        ui.eval("dashboard", "(() => { ui.answering && closeAnswer(); ui.page && closePage(); document.querySelector('.kdlg') && document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'})); return mc.paletteAction('view', 'overview') })()")
        ui.action("resize", window="dashboard", width=1280, height=820)
        ui.action("setAppearance", mode="system")


def verify_composer_keeps_keys(ui1: uitest.UITestSession) -> None:
    """A click in the chat composer keeps the keys while Center's page redraws: renders that land before the page hears
    the keys left (its window `blur` comes late) must not focus the ringed hex, which would take them back natively.
    The main Center and an L1's (CenterWindow, each with its own composer)."""
    be_on(ui1, True, "up")
    names = {p: n for n, p in ui1.eval("dashboard", "ui.snap.pucks.map(p => [p.name, p.path])")["result"]}
    a = next(iter(names))
    lid = ui1.action("newL1")["id"]
    l1 = f"l1:{lid}"
    ui1.wait_for(l1, f"Boolean(window.mc) && [...document.querySelectorAll('#main .cell')].some(e => e.dataset.name === {names[a]!r})", timeout=15)

    def keys(page: str) -> str:
        if page == "dashboard":
            return ui1.state()["keys"]
        return next(o["keys"] for o in ui1.action("l1State")["l1"]["others"] if o["id"] == lid)

    try:
        for page in ("dashboard", l1):
            assert ui1.eval(page, f"mc.ringPath({a!r})")["result"] is True
            press(ui1, f"keys@{page}")
            deadline = time.time() + 5
            while keys(page) != "page":
                assert time.time() < deadline, f"{page}: the page never took the keys"
                time.sleep(0.1)
            ui1.wait_for(page, f"document.activeElement?.dataset?.name === {names[a]!r}", timeout=5)
            storm = "(() => { const t = setInterval(renderMain, 0); setTimeout(() => clearInterval(t), 1500); return true })()"
            assert ui1.eval(page, storm)["result"] is True  # the stream's frames, a rescan, a resize: redraws, all the time
            press(ui1, f"click:AppKitTextField@{page}")
            for i in range(12):
                k = keys(page)
                assert k == "text", f"{page}, {i / 10:.1f} s: a redraw took the keys out of the composer (to {k})"
                time.sleep(0.1)
            print(f"ok  {page}: a click in the composer keeps the keys through a redraw storm")
    finally:
        ui1.action("close", window=l1)


def verify_queue_keeps_composer_keys(ui1: uitest.UITestSession) -> None:
    """With the Decision Queue open, a click in the chat composer keeps the keys through snapshots: syncQueue's rebuild
    never focus()es the queue (which would take them back natively); the queue gets its focus back with the keys."""
    be_on(ui1, True, "up")
    press(ui1, "queue")
    ui1.wait_for("dashboard", "ui.dq.open && document.getElementById('dq').contains(document.activeElement)", timeout=5)
    try:
        composer_keys(ui1)
        assert ui1.action("snapshots", n=2)["ok"]  # the stream's frames, through the real handler: the queue rebuilt twice
        for i in range(10):
            k = ui1.state()["keys"]
            assert k == "text", f"{i / 10:.1f} s: a Decision Queue refresh took the keys out of the composer (to {k})"
            time.sleep(0.1)
        press(ui1, "keys")
        wait_state(ui1, lambda st: st["keys"] == "page", "the page has the keys")
        ui1.wait_for("dashboard", "ui.dq.open && document.getElementById('dq').contains(document.activeElement)", timeout=5)
        print("ok  the Decision Queue open: a click in the composer keeps the keys through snapshots; the queue's focus comes back with them")
    finally:
        ui1.eval("dashboard", "dqClose(true)")


def verify_sheet_keeps_control(ui: uitest.UITestSession) -> None:
    """An answer sheet's own control (Next agent, reached by Tab) keeps its place while a click in the composer has the keys:
    the sheet rebuilt meanwhile (its agent's screen changed: a refetch, then its reply) never focus()es it back natively, and
    the rebuild after the first, with the focus dropped to the body, keeps Next agent as the target, not the heading.
    Needs Full Keyboard Access (Tab reaches buttons; a click never focuses one)."""
    be_on(ui, True, "up")
    fake, names = fake_claude(ui), ("fix-auth", "add-metrics")

    def menu(sess: str, opts: str) -> None:  # the agent's screen: a picker (a respawn, as a new question repaints it)
        body = "".join(f"{'  ❯' if i == 0 else '   '} {i + 1}. {o}\\n" for i, o in enumerate(opts.split("/")))
        cmd = f"printf '\\033]2;✳ Claude\\007{body}'; exec {fake} 600"
        cp = subprocess.run(["tmux", "-L", ui.tmux_socket, "respawn-pane", "-k", "-t", f"={sess}:", "sh", "-c", cmd], capture_output=True, text=True)
        assert cp.returncode == 0, f"tmux respawn-pane failed (rc={cp.returncode}, sess={sess!r}): {cp.stderr.strip()}"

    for n in names:
        ui._seed_pane(f"uitest-ask-{n}", str(ui.root / "worktrees" / n), "✳ Claude", "  ❯ 1. Proceed\\n    2. Hold\\n", wait_for="❯ 1.", exe=fake)
    try:
        poke_stream(ui)
        wait_state(ui, lambda s: all(s.get("agentStates", {}).get(n) == "waiting" for n in names), "both agents wait on the user", timeout=30)
        assert ui.native_click("dashboard", "button.open.ans")["ok"]  # a real click on Answer
        ui.wait_for("dashboard", "Boolean(ui.answering && document.getElementById('anext') && !askOf(answeringPuck())?.loading)", timeout=15)
        for _ in range(20):  # Tab, as the user reaches it
            cur = ui.eval("dashboard", "(() => { window.__prev = document.activeElement; return window.__prev?.id })()")
            assert cur.get("ok"), cur
            if cur["result"] == "anext":
                break
            assert ui.key("dashboard", "tab")["ok"]
            try:  # native keys reach WebKit asynchronously; a sheet rebuild refocuses a new node by the same id, not a Tab
                ui.wait_for("dashboard", "document.activeElement !== window.__prev && (!window.__prev?.id || document.activeElement?.id !== window.__prev.id)", timeout=2)
            except TimeoutError as e:
                if not str(e).startswith("wait_for("):
                    raise
                seen = ui.eval("dashboard", "(document.activeElement?.id || document.activeElement?.className || document.activeElement?.tagName || '')")
                raise AssertionError(f"Tab stalled on {seen.get('result', seen)!r} before reaching Next agent") from e
        assert ui.eval("dashboard", "document.activeElement?.id")["result"] == "anext", "Tab never reached Next agent"
        sess = f"uitest-ask-{ui.eval('dashboard', 'ui.answering')['result']}"
        builds = "(() => { window.__sheets = 0; new MutationObserver(ms => { for (const m of ms) for (const n of m.addedNodes) if (n.classList?.contains('sheetbg')) window.__sheets++ }).observe(document.body, {childList: true}); return true })()"
        assert ui.eval("dashboard", builds)["result"] is True  # counts the rebuilds; never causes one
        composer_keys(ui)
        for i, opts in enumerate(("Up/Down", "Yes/No/Later")):
            menu(sess, opts)
            poke_stream(ui)
            ui.wait_for("dashboard", f"window.__sheets >= {2 * i + 2} && !askOf(answeringPuck())?.loading", timeout=20)  # its refetch, then its reply
            for t in range(5):
                k = ui.state()["keys"]
                assert k == "text", f"rebuild {i + 1}, {t / 10:.1f} s: the sheet took the keys out of the composer (to {k})"
                time.sleep(0.1)
        press(ui, "keys")
        wait_state(ui, lambda st: st["keys"] == "page", "the page has the keys")
        try:  # the page refocuses it on its window focus event, which WebKit sends after the native handover
            ui.wait_for("dashboard", "document.activeElement?.id === 'anext'", timeout=5)
        except TimeoutError as e:
            if not str(e).startswith("wait_for("):
                raise
            got = ui.eval("dashboard", "document.activeElement?.id")
            sheets = ui.eval("dashboard", "window.__sheets")
            got_v = got["result"] if got.get("ok") else got
            sheets_v = sheets["result"] if sheets.get("ok") else sheets
            raise AssertionError(f"after {sheets_v} rebuilds the keys came back to {got_v!r}, not Next agent") from e
        print("ok  an answer sheet's Next agent keeps its place through rebuilds while the composer has the keys, and gets them back")
    finally:
        ui.eval("dashboard", "(() => { ui.answering = null; render(); return true })()")
        for n in names:
            subprocess.run(["tmux", "-L", ui.tmux_socket, "kill-session", "-t", f"uitest-ask-{n}"], capture_output=True)
        poke_stream(ui)


ANSWER_PROBE = (ROOT / "tests" / "answer_probe.js").read_text()
BATCH = "batch-probe"


def open_answer_sheet(ui1: uitest.UITestSession, name: str) -> None:
    """A real click on the probe card's Answer, then its sheet open with the ask's reply in. A timeout says which part
    didn't come: the sheet (ui.answering, a page over it, what's now under the click) or the reply (ui.ask's state)."""
    click = ui1.native_click("dashboard", f".acard[data-name={name}] .open")
    assert click["ok"], click
    try:
        ui1.wait_for("dashboard", f"Boolean(document.querySelector('.sheet') && askOf({name!r}) && !askOf({name!r}).loading)", timeout=15)
    except TimeoutError:
        where = ui1.eval("dashboard", f"(() => {{ const a = askOf({name!r}), e = document.elementFromPoint({click.get('x', 0)}, {click.get('y', 0)}); "
                         "return {sheet: Boolean(document.querySelector('.sheet')), answering: ui.answering, page: ui.page && ui.page.name, "
                         f"card: Boolean(document.querySelector('.acard[data-name={name}] .open.ans')), hit: e && (e.id || String(e.className) || e.tagName), "
                         "ask: a ? {loading: Boolean(a.loading), err: a.err || null, sending: Boolean(a.sending)} : null} })()")
        raise AssertionError(f"{name}: the answer sheet didn't open with its ask loaded (click {click}; now {where})") from None


def verify_batch_keys(ui1: uitest.UITestSession) -> None:
    """The answer sheet's batch picker through real keys: → and ← move between its questions, digits pick, ⌘↵ sends nothing
    while a question is unanswered and sends every answer at once when all are (uitest's nativeKey left/right and ⌘)."""
    be_on(ui1, True, "up")
    agent = {"state": "waiting", "type": "codex", "last": "Pick one", "since": int(time.time() * 1000) - 60000}
    probe = {"name": BATCH, "path": f"/w/{BATCH}", "project": "acme/widgets", "goal": "Batch keys probe", "state": "needs", "steps": [],
             "step": "freeform", "owner": "parked", "hidden": False, "agent": agent, "mr": None, "branch": BATCH, "built": True}

    def ok(body: str) -> None:  # statements, so an IIFE (uitest's eval takes one expression)
        r = ui1.eval("dashboard", f"(() => {{ {body}; return true }})()")
        assert r["ok"] and r["result"] is True, f"{body[:80]}: {r}"

    def wait_step(want: int, why: str) -> None:  # native key events reach the web process asynchronously
        try:
            ui1.wait_for("dashboard", f"bState(askOf({BATCH!r})).step === {want}", timeout=3)
        except TimeoutError:
            where = (f"[bState(askOf({BATCH!r})).step, document.activeElement && (document.activeElement.id || document.activeElement.tagName), "
                     "Boolean(document.activeElement && document.activeElement.closest('.sheet')), keysAway, window.__sent && __sent.length]")
            raise AssertionError(f"{why} ({ui1.eval('dashboard', where)})") from None

    def sent() -> list:
        return ui1.eval("dashboard", "__sent")["result"]

    try:  # the stream keeps sending frames: each one gets the probe; answers are kept, never sent to a workspace that isn't there
        ok(f"window.__probe = {json.dumps(probe)}; window.__upd = mc.update; "
           f"{ANSWER_PROBE}"
           "window.__sent = []; window.__post = post; post = m => m.cmd === 'answer' ? __sent.push(m) : __post(m); mc.update(ui.raw)")
        ui1.wait_for("dashboard", f"Boolean(document.querySelector('.acard[data-name={BATCH}] .open.ans'))", timeout=10)
        # Let the initial ask RPC settle before clicking so mc.asked cannot re-render and replace the button mid-click.
        ui1.wait_for("dashboard", f"Boolean(askOf({BATCH!r}) && !askOf({BATCH!r}).loading)", timeout=15)
        open_answer_sheet(ui1, BATCH)
        ok(f"mc.asked({{name: {BATCH!r}, kind: 'menu', question: 'Pick one', options: [{{key: '1', label: 'A'}}, {{key: '2', label: 'B'}}], "
           "questions: [{header: 'Q1', question: 'First?', options: ['A', 'B']}, {header: 'Q2', question: 'Second?', options: ['C', 'D']}]})")
        ui1.wait_for("dashboard", "Boolean(document.querySelector('.sheet .aopts button'))", timeout=5)
        assert ui1.native_click("dashboard", "#ahead")["ok"]
        ui1.wait_for("dashboard", "document.activeElement?.id === 'ahead'", timeout=3)
        wait_step(0, "initial step wasn't 0")
        assert ui1.key("dashboard", "right")["ok"]
        wait_step(1, "→ didn't move to the second question")
        assert ui1.key("dashboard", "left")["ok"]
        wait_step(0, "← didn't move back to the first")
        assert ui1.key("dashboard", "1")["ok"]
        wait_step(1, "1 didn't pick and move to the second question")
        assert ui1.key("dashboard", "return", cmd=True)["ok"]
        assert ui1.key("dashboard", "2")["ok"]
        wait_step(2, "2 didn't pick and move to Review")  # keys land in order: the ⌘↵ before it has been handled
        assert not sent(), f"⌘↵ sent a batch with a question unanswered: {sent()}"
        assert ui1.key("dashboard", "return")["ok"]  # a plain Return on Review isn't ⌘↵
        assert ui1.key("dashboard", "left")["ok"]
        wait_step(1, "← on Review didn't move back to the second question")  # so the Return has been handled
        assert not sent(), f"Return without ⌘ sent the batch: {sent()}"
        assert ui1.key("dashboard", "right")["ok"]
        wait_step(2, "→ didn't move back to Review")
        assert ui1.key("dashboard", "return", cmd=True)["ok"]
        ui1.wait_for("dashboard", "__sent.length === 1", timeout=5)
        m = sent()[0]
        assert m["name"] == BATCH and m.get("batch") is True, m
        assert [a["keys"] for a in json.loads(m["text"])["answers"]] == [["1"], ["2"]], m
        print("ok  the batch picker: → and ← step its questions, ⌘↵ waits for every answer, then sends them all at once")
    finally:  # never an assert here: it would hide the failure that got us here; a throw in one undo still runs the rest
        ui1.eval("dashboard", "(() => { try { if (window.__upd) { mc.update = __upd; post = __post } } "
                 "finally { try { if (ui.answering) closeAnswer() } "
                 f"finally {{ mc.update({{...ui.raw, pucks: ui.raw.pucks.filter(p => p.name !== {BATCH!r})}}) }} }} return true }})()")


TRUST = "trust-probe"


def verify_trust_prompt(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """A trust prompt is confirmed or declined in the workspace, never answered from Center (#341). Through real clicks and keys:
    the answer sheet's batch picker turns into the trust sheet when the agent's prompt turns trust under it, and digits pick
    and send nothing (the stale batch still sits in its ask state) while Return opens the workspace; its card's button
    and the Decision Queue item open the workspace, and the queue's r, 2, 3 send nothing. Light and dark shots of the sheet and the queue."""
    be_on(ui1, True, "up")
    agent = {"state": "waiting", "type": "codex", "last": "Pick one", "since": int(time.time() * 1000) - 60000}
    probe = {"name": TRUST, "path": f"/w/{TRUST}", "project": "acme/widgets", "goal": "Trust prompt probe", "state": "needs", "steps": [],
             "step": "freeform", "owner": "parked", "hidden": False, "agent": agent, "mr": None, "branch": TRUST, "built": True}

    def ok(body: str) -> None:  # statements, so an IIFE (uitest's eval takes one expression)
        r = ui1.eval("dashboard", f"(() => {{ {body}; return true }})()")
        assert r["ok"] and r["result"] is True, f"{body[:80]}: {r}"

    def sent() -> list:
        return ui1.eval("dashboard", "__sent.filter(m => m.cmd === 'answer')")["result"]

    def shots(tag: str) -> None:
        for look in ("light", "dark"):
            assert ui1.action("setAppearance", mode=look)["ok"]
            ui1.eval("dashboard", uitest.SETTLE_JS)
            time.sleep(0.4)
            shot = shot_dir / f"trust-{tag}-{look}.png"
            assert ui1.screenshot(shot, window="dashboard")["ok"]
            assert_png(shot)
            print(f"ok  trust screenshot: {shot}", flush=True)

    trusting = ("__probe.agent = {...__probe.agent, last: '', asking: {agent: 'codex', kind: 'trust', "
                "text: 'Do you trust the files in this folder?', cmd: ''}}; mc.update(ui.raw)")
    trust_sheet = "Boolean(document.querySelector('.sheet #atrust') && !document.querySelector('.sheet .aopts, .sheet textarea'))"
    on_page = f"Boolean(ui.page && ui.page.name === {TRUST!r} && !ui.answering)"
    # the stream keeps sending frames: each one gets the probe (set up in the page; every step after this is a real click or key)
    try:
        ok(f"window.__probe = {json.dumps(probe)}; window.__upd = mc.update; "
           f"{ANSWER_PROBE}"
           "window.__sent = []; window.__post = post; post = m => { __sent.push(m); __post(m) }; mc.update(ui.raw)")
        ui1.wait_for("dashboard", f"Boolean(document.querySelector('.acard[data-name={TRUST}] .open.ans'))", timeout=10)
        open_answer_sheet(ui1, TRUST)
        ok(f"mc.asked({{name: {TRUST!r}, kind: 'menu', question: 'Pick one', options: [{{key: '1', label: 'Old A'}}, {{key: '2', label: 'Old B'}}], "
           "questions: [{header: 'Q1', question: 'First?', options: ['A', 'B']}, {header: 'Q2', question: 'Second?', options: ['C', 'D']}]})")
        ui1.wait_for("dashboard", "Boolean(document.querySelector('.sheet .aopts button'))", timeout=5)  # the picker, about to go stale
        ok(f"Object.assign(bState(askOf({TRUST!r})), {{step: 2, picks: {{0: [0], 1: [0]}}}})")  # both answered, not sent: on a question sheet ⌘↵ would send it
        ok(trusting)  # the puck turns trust under the stale batch (the ask's reply still holds it)
        ui1.wait_for("dashboard", trust_sheet, timeout=5)
        assert ui1.eval("dashboard", f"Boolean(batchQs(askOf({TRUST!r})))")["result"] is True, "no stale batch left to guard"
        assert ui1.eval("dashboard", "document.querySelector('.sheet').getAttribute('aria-label')")["result"].startswith("Trust prompt")
        shots("sheet")
        assert ui1.native_click("dashboard", "#ahead")["ok"]
        ok("window.__keys = []; document.addEventListener('keydown', window.__kd = e => __keys.push((e.metaKey ? 'Meta+' : '') + e.key), true)")
        for k, cmd in (("1", False), ("right", False), ("2", False), ("left", False), ("return", True)):  # real keys: ←/→ and ⌘↵ (nativeKey's meta)
            assert ui1.key("dashboard", k, cmd=cmd)["ok"]
        ui1.wait_for("dashboard", "__keys.length >= 5", timeout=5)  # AppKit → WebKit delivery is async
        keys = ui1.eval("dashboard", "(() => { document.removeEventListener('keydown', __kd, true); return __keys })()")["result"]
        assert keys == ["1", "ArrowRight", "2", "ArrowLeft", "Meta+Enter"], f"the page saw {keys}"
        step, picks = ui1.eval("dashboard", f"(b => [b.step || 0, Object.keys(b.picks || {{}}).length])(askOf({TRUST!r}).b || {{}})")["result"]
        assert ui1.eval("dashboard", trust_sheet)["result"] is True and not sent() and (step, picks) == (2, 2), \
            f"the trust sheet took an answer: step {step}, {picks} picks, {sent()}"
        opens = "[...document.querySelectorAll('.sheet button')].filter(b => b.textContent.trim() === 'Open workspace').length"
        assert ui1.eval("dashboard", opens)["result"] == 1, "one Open workspace on the trust sheet"
        print("ok  a stale batch picker under a trust prompt: digits, ←/→ and ⌘↵ pick, step and send nothing, the sheet stays")
        assert ui1.key("dashboard", "return")["ok"]
        ui1.wait_for("dashboard", on_page, timeout=5)
        assert not sent()
        print("ok  Return on the trust sheet opens the workspace")

        ok("closePage()")
        btn = f".acard[data-name={TRUST}] .open"
        ui1.wait_for("dashboard", f"document.querySelector({btn!r})?.textContent === 'Open'", timeout=5)
        assert ui1.native_click("dashboard", btn)["ok"]
        ui1.wait_for("dashboard", on_page, timeout=5)
        print("ok  the card of an agent at a trust prompt says Open, and opens the workspace")
        ok("closePage()")
        assert ui1.eval("dashboard", "(window.mc.queue(true), true)")["ok"]  # what the menu's ⌘⇧U sends
        ui1.wait_for("dashboard", "ui.dq.open && Boolean(document.querySelector('#dq'))", timeout=5)
        ui1.wait_for("dashboard", f"dqItems().some(i => i.key === 'w:{TRUST}')", timeout=5)
        for k in "j" * 12 + "k" * 24:  # j (then k) to the probe's item
            if ui1.eval("dashboard", "document.querySelector('#dq .dqsel')?.dataset.key")["result"] == f"w:{TRUST}":
                break
            assert ui1.key("dashboard", k)["ok"]
        assert ui1.eval("dashboard", "document.querySelector('#dq .dqsel')?.dataset.key")["result"] == f"w:{TRUST}", "j never reached the trust item"
        for k in ("r", "2", "3"):
            assert ui1.key("dashboard", k)["ok"]
        time.sleep(0.4)
        assert not ui1.eval("dashboard", "Boolean(document.querySelector('#dq textarea, #dq input, #dq-reply'))")["result"], "a reply box on a trust item"
        assert not sent() and ui1.eval("dashboard", "ui.dq.open")["result"] is True
        assert "reply" not in ui1.eval("dashboard", "document.querySelector('#dq .dqft').textContent")["result"], "the footer offers R reply"
        shots("queue")
        assert ui1.key("dashboard", "1")["ok"]
        ui1.wait_for("dashboard", f"{on_page} && !ui.dq.open", timeout=5)
        assert not sent()
        print("ok  the queue's trust item: r, 2, 3 send nothing and open no reply; 1 opens the workspace")
    finally:  # never an assert here: it would hide the failure that got us here
        ui1.action("setAppearance", mode="system")
        ui1.eval("dashboard", "(() => { if (ui.dq.open) dqClose(true); if (ui.answering) closeAnswer(); if (ui.page) closePage(); "
                 "if (window.__upd) { mc.update = __upd; post = __post } "
                 "mc.update({...ui.raw, pucks: ui.raw.pucks.filter(p => p.name !== 'trust-probe')}); return true })()")


def verify_queue_mid_ride(ui1: uitest.UITestSession) -> None:
    """⌘⇧U goes by where the floors are headed (headedUp): mid-ride down it turns the ride back up, mid-ride up it rides
    along, at rest down it rides up; each time the queue is open, focused, with Center's keys, once it lands."""
    cases = [("down, then ⌘⇧U mid-ride", True, ["toggle", "queue"], "up"),
             ("up, then ⌘⇧U mid-ride", False, ["up", "queue"], ""),
             ("⌘⇧U at rest down", False, ["queue"], "")]
    for what, start_up, steps, after in cases:
        be_on(ui1, True, f"{what}: up")
        composer_keys(ui1)  # so the queue has to take the keys
        be_on(ui1, start_up, f"{what}: start")
        time.sleep(0.4)  # appQueue and dqToggle count presses 300 ms apart as one
        r = press(ui1, *steps)
        assert r["riding"] is True and r["rideNext"] == after, f"{what}: {r}"
        landed(ui1, True, f"{what}: lands up")
        ui1.wait_for("dashboard", "ui.dq.open && document.getElementById('dq').contains(document.activeElement)", timeout=5)
        time.sleep(0.5)
        assert ui1.eval("dashboard", "ui.dq.open")["result"] is True, f"{what}: the queue shut"
        assert ui1.state()["keys"] == "page", f"{what}: {ui1.state()['keys']}"
        ui1.eval("dashboard", "dqClose(true)")
        print(f"ok  {what}: lands up with the queue open and the keys")


def verify_away_hours(ui1: uitest.UITestSession) -> None:
    """Issue 643, through real `greenlight.py ping` calls (the outbox with each kind's delivery), the interrupt attention.py adds and
    the banner router: one that can't wait makes no banner at 04:00 but waits in the Decision Queue, and so does a CI outage; a
    crashed automation that stops nothing never banners; after 08:00 the held one is shown; several held become one round-up whose
    click opens the Decision Queue with them in it; a Desk control waits in the queue and is never replayed.
    The pinned clock is reset however it ends."""
    assert ui1.home
    run = uuid.uuid4().hex[:6]  # greenlight.py ping skips a key asked in the last day: a rerun in this session gets its own
    keys = tuple(f"@away-uitest-{n}-{run}" for n in ("1", "2", "3", "ci", "auto", "desk"))

    def line(ev: dict) -> None:
        with open(ui1.home / "outbox.jsonl", "a") as f:
            f.write(json.dumps({"ts": time.time(), **ev}) + "\n")

    def cli(*args: str) -> None:  # the CLI the backend uses (greenlight.py), under this session's home
        out = subprocess.run([sys.executable, str(ROOT / "scripts" / "greenlight.py"), *args],
                             env={**os.environ, "GREENLIGHT_HOME": str(ui1.home)}, capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr

    def put(text: str, key: str, kind: str, delivery: str = "banner", interrupt: bool = True) -> None:  # each kind with its own delivery, as the backend sends it
        box = ui1.home / "outbox.jsonl"
        before = box.stat().st_size if box.exists() else 0
        cli("ping", "--key", key, "--kind", kind, f"{text}\nOptions: ok | later")
        with open(box, "rb") as f:
            f.seek(before)
            new = [json.loads(b) for b in f.read().splitlines() if b.strip()]
        sent = [e for e in new if e.get("key") == key]
        assert sent and sent[-1].get("delivery") == delivery and sent[-1].get("ping_kind") == kind, (key, new)
        if interrupt and delivery == "banner":
            line({"interrupt": sent[-1]["record"], "why": "blocking", "stuck": 2})

    def queued(texts: list[str]) -> None:  # rows in the Decision Queue itself (dqItems), not just asked
        js = f"(() => {{ const all = JSON.stringify(dqItems()); return {json.dumps(texts)}.every(t => all.includes(t)) }})()"
        ui1.wait_for("dashboard", js, timeout=20)

    try:
        st = ui1.action("awayClock", hour=4, clearBanner=True)
        assert st["ok"] and st["away"] and st["enabled"] and (st["start"], st["end"]) == (180, 480), st
        assert st["interrupt"] == ["automation-failed"], st
        put("away-one: agent stuck?", keys[0], "agent-stuck")
        put("away-ci: CI is down on fix-auth?", keys[3], "ci-outage")
        queued(["away-one: agent stuck?", "away-ci: CI is down on fix-auth?"])
        time.sleep(0.5)
        assert ui1.action("lastBanner")["info"] is None, "a ping (or a CI outage) at 04:00 made a banner"
        cli("resolve", keys[3], "uitest: CI back")
        put("uitest nightly crashed?", keys[4], "automation-failed", interrupt=False)
        queued(["uitest nightly crashed?"])
        time.sleep(0.5)
        assert ui1.action("lastBanner")["info"] is None, "a crashed automation that stops nothing made a banner"
        cli("resolve", keys[4], "uitest done")
        print("ok  away hours: a 04:00 interrupt, a CI outage and a crashed automation wait in the Decision Queue with no banner")

        st = ui1.action("awayClock", hour=8, minute=30, clearBanner=True)
        one = st["lastBanner"]
        assert not st["away"] and st["flushed"] == 1 and one and one["text"] == "away-one: agent stuck?" and one.get("questionID"), st
        assert ui1.action("awayClock", hour=8, minute=31)["flushed"] == 0, "presented twice"
        print("ok  away hours: at 08:30 the held ping is shown once, as its own banner (the resolved CI outage isn't)")

        ui1.action("awayClock", hour=5, clearBanner=True)
        put("away-two: stuck again?", keys[1], "agent-stuck")
        put("away-three: keep draft?", keys[2], "keep-draft")
        put("away-desk: goal?", keys[5], "goal", delivery="desk")
        queued(["away-two: stuck again?", "away-three: keep draft?", "away-desk: goal?"])
        st = ui1.action("awayClock", hour=8)
        summary = st["lastBanner"]
        assert st["flushed"] == 2 and summary and summary.get("openQueue") is True and "away-two: stuck again?" in summary["text"], st
        assert "away-three: keep draft?" in summary["text"] and "away-desk" not in summary["text"], ("the round-up's two, not the Desk ping", summary)
        ui1.eval("dashboard", "ui.dq.open && dqClose(true)")
        time.sleep(0.4)  # dqToggle counts presses 300 ms apart as one
        assert ui1.action("bannerClick", info=summary)["ok"]
        ui1.wait_for("dashboard", "ui.dq.open && ['away-two: stuck again?', 'away-three: keep draft?', 'away-desk: goal?']"
                     ".every(t => JSON.stringify(dqItems()).includes(t))", timeout=10)
        ui1.eval("dashboard", "dqClose(true)")
        print("ok  away hours: two held become one round-up at 08:00; clicking it opens the Decision Queue with them; the Desk one waits there unreplayed")

        # #688: a scheduled Desk round fires silently: Center's round line opens it, with its slot and settled count
        for k in keys[:3]:  # their banners would hold that line
            cli("resolve", k, "uitest done")
        ui1.wait_for("dashboard", "!['away-one', 'away-two', 'away-three'].some(t => JSON.stringify(dqItems()).includes(t))", timeout=20)
        ui1.action("awayClock", hour=4, minute=5, clearBanner=True)
        rs = ui1.action("deskRound", times=["04:00"], settled=2)
        pending = rs.get("pendingRound")
        assert rs["ok"] and pending and pending["slot"].endswith(" 04:00") and pending["settled"] == 2 and rs["lastBanner"] is None, rs
        st = ui1.action("awayClock", hour=8, minute=5, clearBanner=True)
        assert st["flushed"] == 0 and st["lastBanner"] is None, f"a round posts no banner, then or later: {st}"

        def round_open(slot: str) -> str:
            return (f"ui.dq.open && ui.dq.round && ui.dq.round.slot === {json.dumps(slot)} && ui.dq.round.settled === 2 "
                    "&& (document.querySelector('#dq[data-mode=\"round\"] .dqm')?.textContent || '').includes('2 settled without you')")

        round_line = '.bar button.deskline[data-state="round"]'
        ui1.eval("dashboard", "ui.dq.open && dqClose(true)")
        ui1.wait_for("dashboard", f"(document.querySelector({json.dumps(round_line)})?.textContent || '').includes('04:00 round')", timeout=10)
        assert ui1.native_click("dashboard", round_line)["ok"]
        ui1.wait_for("dashboard", round_open(pending["slot"]), timeout=10)
        ui1.eval("dashboard", "dqClose(true)")
        # #688: a round banner held before the update replays with roundMeta intact, and its click opens that round
        pending = {**pending, "slot": pending["slot"].replace(" 04:00", " 03:45")}  # its own slot: the one just opened is spent
        ui1.action("awayClock", hour=4, minute=5, clearBanner=True)
        assert ui1.action("olderBanner", kind="round", slot=pending["slot"], settled=2, text="Round: 0 decisions, 2 settled without you")["info"] is None
        st = ui1.action("awayClock", hour=8, minute=5, clearBanner=True)
        rb = st["lastBanner"]
        assert st["flushed"] == 1 and rb and rb.get("pingKind") == "round", st
        assert rb.get("round") == {"slot": pending["slot"], "settled": 2}, rb
        time.sleep(0.4)
        assert ui1.action("bannerClick", info=rb)["ok"]
        ui1.wait_for("dashboard", round_open(pending["slot"]), timeout=10)
        ui1.eval("dashboard", "dqClose(true)")
        # one already sitting in Notification Center opens its own round
        older = pending["slot"].replace(" 03:45", " 03:30")
        time.sleep(0.4)
        assert ui1.action("bannerClick", info={"pingKind": "round", "round": {"slot": older, "settled": 2}})["ok"]
        ui1.wait_for("dashboard", round_open(older), timeout=10)
        ui1.eval("dashboard", "dqClose(true)")
        print("ok  away hours: a scheduled round posts no banner; a real click on Center's round line opens #dq on it with settled=2; a round held before the update replays at 08:05 and its click opens it too")
    finally:
        for k in keys:  # greenlight.py resolve: the backend's decisions and pinged.json close too, not just the app's rows
            try:
                cli("resolve", k, "uitest done")
            except Exception as e:  # noqa: BLE001 - cleanup: never mask the failure that got us here
                print(f"warn: away-hours resolve {k}: {e}")
                with contextlib.suppress(Exception):
                    line({"resolve": k, "why": "uitest done"})
        try:  # the resolves land before the clock moves on, so a ping left held by a failure isn't presented
            texts = ["away-one", "away-ci", "away-two", "away-three", "away-desk", "uitest nightly crashed"]  # no --ws: rows in the queue, not ui.bell.asked
            ui1.wait_for("dashboard", f"(() => {{ const all = JSON.stringify(dqItems()); return !{json.dumps(texts)}.some(t => all.includes(t)) }})()",
                         timeout=20)
        except Exception as e:  # noqa: BLE001 - cleanup: never mask the failure that got us here
            print(f"warn: away-hours cleanup: {e}")
        ui1.action("deskRound", reset=True)
        ui1.action("awayClock", reset=True, clearBanner=True)


def verify_morning_brief(ui1: uitest.UITestSession) -> None:
    """#645: First day round runs scripts/brief.py, appends Morning brief to Center's chat and posts no banner;
    a click on an older brief's banner still opens Center's chat."""
    def main_chat() -> dict:
        return ui1.action("l1State")["l1"]["main"]["chat"]

    was_hidden = main_chat()["hidden"]
    try:
        # Start with Center's chat closed so clicking the brief banner proves openChat opens it.
        if not was_hidden:
            assert ui1.action("toggleChat")["ok"]
        ui1.action("deskRound", reset=True)
        ui1.action("awayClock", hour=8, minute=30, clearBanner=True)
        rs = ui1.action("deskRound", times=["08:30", "17:00"], briefsEnabled=True)
        assert rs["ok"], rs

        deadline = time.monotonic() + 15
        chat_st: dict = {}
        while time.monotonic() < deadline:
            chat_st = main_chat()
            if "**Morning brief**" in (chat_st.get("lastMsg") or ""):
                break
            time.sleep(0.25)

        assert "**Morning brief**" in (chat_st.get("lastMsg") or ""), f"Morning brief missing from Center chat: {chat_st}"
        assert ui1.action("lastBanner").get("info") is None, "the morning brief must not post a banner"
        # a brief's banner from before the update, as the app built it
        banner = ui1.action("olderBanner", kind="morning-brief", text="Nothing needs you")["info"]
        assert isinstance(banner, dict) and banner.get("pingKind") == "morning-brief", f"Expected morning-brief banner: {banner}"
        assert banner.get("openChat") is True, f"Expected openChat=true on morning-brief banner: {banner}"
        assert chat_st.get("hidden") is True and chat_st.get("missed", 0) >= 1, f"Expected missed count while chat hidden: {chat_st}"

        assert ui1.action("bannerClick", info=banner)["ok"]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and main_chat()["hidden"]:
            time.sleep(0.15)
        opened = main_chat()
        assert opened["hidden"] is False and "**Morning brief**" in (opened.get("lastMsg") or ""), opened
        print("ok  morning brief: first day round runs brief.py, posts to Center chat with no banner; an older banner's click opens chat")
    finally:
        ui1.action("deskRound", reset=True)
        ui1.action("awayClock", reset=True, clearBanner=True)
        if main_chat()["hidden"] != was_hidden:
            ui1.action("toggleChat")


def verify_silence_promise(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """Silence as the promise: an answer picked on the notification settles its question and clears the icon; a click opens the
    glance on that question with every answer; a machine that stops answering changes the icon and nothing else; the glance's
    question, quiet and can't-see states, light and dark."""
    run = uuid.uuid4().hex[:6]
    keys = [f"@silence-{n}-{run}" for n in ("two", "many", "scroll", "free1", "free2")]
    box, scan = ui1.home / "outbox.jsonl", ui1.home / "last.json"
    orig = scan.read_text()

    def cli(*args: str) -> None:
        out = subprocess.run([sys.executable, str(ROOT / "scripts" / "greenlight.py"), *args],
                             env={**os.environ, "GREENLIGHT_HOME": str(ui1.home)}, capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr

    def wait_decision_answer(rec_id: str, expected: str, timeout: float = 15.0) -> dict:
        deadline = time.monotonic() + timeout
        last: dict = {}
        while time.monotonic() < deadline:
            out = subprocess.run([sys.executable, str(ROOT / "scripts" / "decisions.py"), "list", "--json"],
                                 env={**os.environ, "GREENLIGHT_HOME": str(ui1.home)}, capture_output=True, text=True, timeout=30)
            assert out.returncode == 0, out.stderr
            matches = [r for r in json.loads(out.stdout) if r.get("id") == rec_id]
            last = matches[-1] if matches else {}
            if last.get("answer") == expected:
                return last
            time.sleep(0.2)
        raise AssertionError(f"decision {rec_id!r} never recorded {expected!r}: {last!r}")

    def ask(key: str, text: str, options: str = "", ws: str = "", prev_qid: str = "", suggest: dict | None = None) -> dict:
        """A question whose host says it can't wait: its notification."""
        ui1.action("lastBanner", clear=True)
        if options and suggest is not None:
            rec = _in_home(str(ui1.home), SEED_ASK, f"{text}\nOptions: {options}", key, ws or "ws-1").strip()
            ev = {"ts": time.time(), "text": f"{text}\nOptions: {options}", "key": key, "record": rec,
                  "ping_kind": "goal", "delivery": "banner", "suggest": suggest}
            if ws:
                ev["ws"] = [ws]
            with open(box, "a") as f:
                f.write(json.dumps(ev) + "\n")
        elif options:
            args = ["ping", "--key", key, "--kind", "goal"]
            if ws:
                args += ["--ws", ws]
            args.append(f"{text}\nOptions: {options}")
            cli(*args)
            rec = [e for e in map(json.loads, box.read_text().splitlines()) if e.get("key") == key and e.get("record")][-1]["record"]
        else:
            rec = f"free-{uuid.uuid4().hex[:8]}"
            with open(box, "a") as f:
                f.write(json.dumps({"ts": time.time(), "text": text, "key": key, "record": rec, "ping_kind": "goal", "delivery": "banner"}) + "\n")
        with open(box, "a") as f:
            f.write(json.dumps({"ts": time.time(), "interrupt": rec, "why": "blocking", "stuck": 2}) + "\n")
        got: dict = {}

        def shown(_s: dict) -> bool:
            got.clear()
            got.update(ui1.action("lastBanner")["info"] or {})
            return text in got.get("text", "") and (not prev_qid or got.get("questionID") != prev_qid)
        wait_state(ui1, shown, f"the notification of {text!r}", timeout=20)
        got["record"] = rec
        return got

    def shoot(tag: str) -> dict:
        last: dict = {}
        for theme in ("light", "dark"):
            assert ui1.action("setAppearance", to=theme)["ok"]
            r = ui1.action("glanceControls")
            assert r["ok"], r
            last = r
            shot = shot_dir / f"glance-{tag}-{theme}.png"
            assert ui1.screenshot(shot, window="glance")["ok"]
            assert_png(shot)
        assert ui1.action("setAppearance", to="system")["ok"]
        return last

    try:
        before = wait_state(ui1, lambda s: s["waitingCount"] == 0 and s["menuBarMark"] in ("idle", "lit"), "nothing waiting to start", timeout=20)
        o = json.loads(orig)  # one of the fixture's workspaces is waiting on you: without it, nothing is
        clear_rows = [r for r in o["rows"] if (r.get("next") or {}).get("owner") != "me"]
        shared_ws = [r["name"] for r in clear_rows if r.get("name")]
        assert len(shared_ws) >= 2, shared_ws
        # Seed one auto-handled decision today so the quiet glance proves both last-heard timestamp and handled-today count
        auto_key = f"@auto-today-{run}"
        with open(box, "a") as f:
            f.write(json.dumps({"ts": time.time(), "text": "Auto-merged clean PR?\nOptions: Merge | Hold", "key": auto_key,
                                "record": f"auto-{run}", "ws": [shared_ws[0]],
                                "auto": {"id": f"aud-{run}", "choice": "Merge", "prob": 0.97}}) + "\n")
        scan.write_text(json.dumps(o | {"rows": clear_rows}))
        poke_stream(ui1)
        wait_state(ui1, lambda s: s["deskStatus"]["state"] == "clear" and ui1.action("glanceControls").get("handledToday", 0) >= 1,
                   "no decision left and auto-handled counted", timeout=20)
        quiet_res = shoot("quiet")
        assert "glance:quiet" in quiet_res["tags"], quiet_res["tags"]
        quiet_texts = quiet_res.get("texts") or []
        quiet_blob = "\n".join(quiet_texts)
        assert quiet_res.get("heard") is not None and quiet_res.get("handledToday", 0) >= 1, f"quiet_res={quiet_res!r}"
        assert "Nothing needs you" in quiet_blob, f"quiet_blob={quiet_blob!r}"
        assert any("is answering: " in t and t.split("is answering: ", 1)[1].strip() for t in quiet_texts), f"quiet_texts={quiet_texts!r}"
        assert f"Handled without you today: {quiet_res['handledToday']}" in quiet_blob, f"quiet_blob={quiet_blob!r}"
        quiet = len(quiet_res["controls"])

        b = ask(keys[0], "Drop the old orders table?", "Keep it | Drop it", ws=shared_ws[0],
                suggest={"choice": "Drop it", "prob": 0.9, "count": 5, "agree": 4})
        assert b["answers"] == ["Drop it", "Keep it"], b  # recommendation first
        assert b["title"] == "Drop the old orders table?" and "I’d say “Drop it”." in b["body"] and shared_ws[0] in b["body"], b
        assert ui1.state()["menuBarMark"] == "needs"
        assert ui1.action("bannerClick", info=b, action="answer.0")["answered"] is True
        st = wait_state(ui1, lambda s: s["waitingCount"] == 0 and s["menuBarMark"] == before["menuBarMark"], "answered: the mark clears", timeout=20)
        assert [q["answer"] for q in st["inbox"] if q["key"] == keys[0]][-1] == "Drop it", st["inbox"]
        wait_decision_answer(b["record"], "Drop it")
        r = ui1.action("bannerClick", info=b, action="answer.1", glance=True)  # its other button, pressed after: nothing left to answer
        assert r["answered"] is False and r["glance"] == "", r
        ui1.action("closeInbox")

        # Same key, text, and options moving to a new record & workspace must get a new questionID so an old banner cannot answer the replacement
        shared_key = f"@shared-{run}"
        keys.append(shared_key)
        b_old = ask(shared_key, "Proceed with shared rollout?", "Yes | No", ws=shared_ws[0])
        assert b_old["answers"] == ["Yes", "No"], b_old
        b_new = ask(shared_key, "Proceed with shared rollout?", "Yes | No", ws=shared_ws[1], prev_qid=b_old["questionID"])
        assert b_new["questionID"] != b_old["questionID"], (b_old, b_new)
        r_stale = ui1.action("bannerClick", info=b_old, action="answer.0", glance=True)
        assert r_stale["answered"] is False, r_stale
        st_untouched = ui1.state()
        assert st_untouched["waitingCount"] == 1 and [q["answer"] for q in st_untouched["inbox"] if q["key"] == shared_key][-1] == "", st_untouched["inbox"]
        ui1.action("closeInbox")
        assert ui1.action("bannerClick", info=b_new, action="answer.1")["answered"] is True
        st_new = wait_state(ui1, lambda s: s["waitingCount"] == 0 and s["menuBarMark"] == before["menuBarMark"], "replacement answered", timeout=20)
        assert [q["answer"] for q in st_new["inbox"] if q["key"] == shared_key][-1] == "No", st_new["inbox"]

        b = ask(keys[1], "Which export format should it use?", "CSV | JSON | Parquet | Excel", ws=shared_ws[0],
                suggest={"choice": "Parquet", "prob": 0.9, "count": 7, "agree": 6})
        assert "answers" not in b, "three or more answers don't fit a notification"
        r = ui1.action("bannerClick", info=b, glance=True)
        assert r["answered"] is False and r["glance"] == b["questionID"], r
        # CSV (#0), JSON (#1), Parquet (#2), Excel (#3), Open (#4)
        q_res = shoot("question")
        assert len(q_res["controls"]) == quiet + 5, "the glance shows every answer and Open"
        q_blob = "\n".join(q_res.get("texts") or [])
        assert shared_ws[0] in q_blob and "I’d say “Parquet”: you picked it 6 of 7 times." in q_blob, f"q_blob={q_blob!r}"
        assert all(opt in q_blob for opt in ("CSV", "JSON", "Parquet", "Excel")), f"q_blob={q_blob!r}"
        # Real-click the 4th option (Excel, #3): settles the question with Excel on disk too
        press(ui1, "click:GlanceView#3@glance", timeout=5)
        st = wait_state(ui1, lambda s: s["waitingCount"] == 0 and s["menuBarMark"] == before["menuBarMark"],
                        "4th option clicked in glance settles question", timeout=20)
        assert [q["answer"] for q in st["inbox"] if q["key"] == keys[1]][-1] == "Excel", st["inbox"]
        wait_decision_answer(b["record"], "Excel")

        # Attention state: a crashed workspace with .clear desk shows glance:attention (never "All clear") in light and dark
        crashed_rows = [
            {**r, "hidden": False, "agent": {"state": "idle"}, "next": {"step": "error", "owner": "agent", "action": "agent crashed"}}
            if i == 0 else r for i, r in enumerate(clear_rows)
        ]
        scan.write_text(json.dumps(o | {"rows": crashed_rows}))
        poke_stream(ui1)
        wait_state(ui1, lambda s: s["deskStatus"]["state"] == "clear" and "glance:attention" in ui1.action("glanceControls")["tags"],
                   "crashed row renders glance:attention", timeout=20)
        att_res = shoot("attention")
        assert "glance:attention" in att_res["tags"] and "glance:quiet" not in att_res["tags"], att_res["tags"]
        scan.write_text(json.dumps(o | {"rows": clear_rows}))
        poke_stream(ui1)
        wait_state(ui1, lambda s: s["deskStatus"]["state"] == "clear" and "glance:quiet" in ui1.action("glanceControls")["tags"],
                   "back to quiet", timeout=20)

        # Scrolling question (10 options > 240pt viewport): verify the 10th option starts clipped outside the scroll view, then scroll-click it
        opts10 = " | ".join(f"Opt {i}" for i in range(1, 11))
        bs = ask(keys[2], "Which config format should it emit?", opts10)
        assert ui1.action("bannerClick", info=bs, glance=True)["glance"] == bs["questionID"]
        scroll_res = shoot("question-scroll")
        assert "glance:ans:9" in scroll_res["clippedTags"], f"Opt 10 must start outside the 240pt scroll clip: {scroll_res['clippedTags']}"
        press(ui1, "click:id:glance:ans:9@glance", timeout=5)
        st = wait_state(ui1, lambda s: s["waitingCount"] == 0 and s["menuBarMark"] == before["menuBarMark"],
                        "10th option scrolled and clicked in glance settles question", timeout=20)
        assert [q["answer"] for q in st["inbox"] if q["key"] == keys[2]][-1] == "Opt 10", st["inbox"]

        # Two freeform questions: clicking the 2nd's notification then Answer… (#0) focuses the 2nd question in the inbox
        ask(keys[3], "First freeform question?")
        b2 = ask(keys[4], "Second freeform question?")
        assert ui1.action("bannerClick", info=b2, glance=True)["glance"] == b2["questionID"]
        press(ui1, "click:GlanceView#0@glance", timeout=5)
        st = wait_state(ui1, lambda s: s["inboxOpen"] and s["inboxFocusID"] == b2["questionID"],
                        "Answer… focuses the clicked freeform question in the inbox", timeout=15)
        assert st["inboxFocusID"] == b2["questionID"], st
        ui1.action("closeInbox")
        for k in (keys[3], keys[4]):
            with open(box, "a") as f:
                f.write(json.dumps({"ts": time.time(), "resolve": k, "why": "uitest done"}) + "\n")
        wait_state(ui1, lambda s: s["waitingCount"] == 0, "freeform questions resolved", timeout=20)

        ui1.action("lastBanner", clear=True)
        assert ui1.action("loseHost", secs=10)["lost"] == [], "a dropped connection gets time to come back"
        conn_res = shoot("connecting")
        assert "glance:connecting" in conn_res["tags"], conn_res["tags"]
        lost_names = ui1.action("loseHost", secs=360)["lost"]
        assert len(lost_names) == 1, lost_names
        st = ui1.state()
        assert st["menuBarMark"] == "lost" and st["menuBarCount"] == 0 and ui1.action("lastBanner")["info"] is None, st["menuBarMark"]
        cant_res = shoot("cant-see")
        assert len(cant_res["controls"]) == quiet + 1, "Try again"
        cant_blob = "\n".join(cant_res.get("texts") or [])
        assert "I can’t promise quiet" in cant_blob and lost_names[0] in cant_blob and "No answer for 6m" in cant_blob and "Try again" in cant_blob, f"cant_blob={cant_blob!r}"
        # Real click on Try again (#0): exercises retryLostHosts -> tailOutbox -> #start recovery
        press(ui1, "click:GlanceView#0@glance", timeout=5)
        wait_state(ui1, lambda s: s["menuBarMark"] == before["menuBarMark"], "Try again reconnects and restores the mark", timeout=15)
        print("ok  silence: answered on notification, 4th/10th-scroll/Answer…/Try again real clicks, glance shot in 5 states")
    finally:
        scan.write_text(orig)
        poke_stream(ui1)
        ui1.action("setAppearance", to="system")
        ui1.action("loseHost", secs=0)
        ui1.action("dropQuestion", key=f"@auto-today-{run}")
        for k in keys:
            with contextlib.suppress(Exception):
                cli("resolve", k, "uitest done")
            with contextlib.suppress(Exception), open(box, "a") as f:
                f.write(json.dumps({"ts": time.time(), "resolve": k, "why": "uitest done"}) + "\n")


def verify_coming_back(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """Coming back after two hours: the card lists what merged since, through the real dash.py; Got it moves the last visit
    on the host and the card stays gone. There's no bell in the top bar."""
    scan, visit = ui1.home / "last.json", ui1.home / "visit.json"
    orig, name = scan.read_text(), "fix-auth"
    on = "document.body.classList.contains('hascback')"
    arrive = "(() => { dispatchEvent(new Event('blur')); ui.back.left = Date.now() - 7200e3; dispatchEvent(new Event('focus')); return true })()"
    try:
        ui1.wait_for("dashboard", "ui.back.begun && !ui.back.reqs.size", timeout=20)
        ui1.eval("dashboard", "ui.back.told = Date.now()")  # leaving saves a last visit of its own: not over the one written here
        time.sleep(1)
        shown = f"{on} && document.getElementById('cback').innerText.includes('{name} merged')"
        for _ in range(5):  # the scan just after launch may write last.json over the merge: put it back and arrive again
            o = json.loads(orig)
            row = next(r for r in o["rows"] if r["name"] == name)
            row["mr"] = {**(row["mr"] or {}), "state": "merged", "merged_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 600))}
            scan.write_text(json.dumps(o))
            visit.write_text(json.dumps({"seen": int(time.time()) - 7200}))
            assert ui1.eval("dashboard", arrive)["ok"]
            with contextlib.suppress(TimeoutError):
                ui1.wait_for("dashboard", shown, timeout=5)
                break
        ui1.wait_for("dashboard", shown, timeout=5)
        assert ui1.eval("dashboard", "!document.getElementById('bar-dq')")["result"] is True, "the bell is back"
        for theme in ("light", "dark"):
            assert ui1.action("setAppearance", to=theme)["ok"]
            shot = shot_dir / f"coming-back-{theme}.png"
            assert ui1.screenshot(shot, window="dashboard")["ok"]
            assert_png(shot)
        assert ui1.native_click("dashboard", "#cback-ok")["ok"]
        ui1.wait_for("dashboard", f"!({on})", timeout=5)
        wait_state(ui1, lambda _s: json.loads(visit.read_text())["seen"] > time.time() - 120, "Got it is the last visit now", timeout=20)
        assert ui1.eval("dashboard", arrive)["ok"]
        ui1.wait_for("dashboard", "!ui.back.reqs.size", timeout=20)
        assert ui1.eval("dashboard", on)["result"] is False, "the card came back after Got it"
        print("ok  coming back: what changed, once, until Got it; no bell in the top bar")
    finally:
        scan.write_text(orig)
        ui1.eval("dashboard", "backDone()")


def verify_tell_me_when(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """Tell me when: asked on a workspace's page with a note, listed in the glance, told once with the note when it merges;
    Cancel in the glance forgets it. Real clicks, dash.py and task watch."""
    book, scan = ui1.home / "tasks.json", ui1.home / "last.json"
    name, note = "fix-auth", "Send Priya the new export link"
    rescan(ui1)  # the launch's own scan is over: a later one would drop the MR put on the row below
    base = json.loads(scan.read_text())
    next(r for r in base["rows"] if r["name"] == name)["mr"] = {
        "iid": 42, "ref": "!42", "title": "Fix OAuth token refresh", "state": "opened", "web_url": "https://example.invalid/mr/42"}
    orig = json.dumps(base)

    def asks() -> list:
        return [t for t in (json.loads(book.read_text())["tasks"] if book.exists() else []) if t.get("tell") and t["status"] in ("open", "waiting")]

    def tick(merged: bool) -> None:
        """The tick's task watch, over a scan where the workspace's change merged or is still open."""
        o = json.loads(orig)
        if merged:
            row = next(r for r in o["rows"] if r["name"] == name)
            row["mr"] |= {"state": "merged", "merged_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 1))}
        scan.write_text(json.dumps(o))
        time.sleep(1.5)
        code = ("import json, greenlight, tasks; "
                "tasks.check(json.loads((greenlight.STATE / 'last.json').read_text())['rows'], tell=greenlight.outbox)")
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT / "scripts", env={**os.environ, "GREENLIGHT_HOME": str(ui1.home)},
                             capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr

    def ask() -> None:
        ready = "document.querySelector('#wp-tell') && pagePuck()?.mr?.state === 'opened'"
        for _ in range(5):  # that scan may still land over this one
            scan.write_text(orig)
            poke_stream(ui1)
            ui1.eval("dashboard", f"openPage({name!r})")
            with contextlib.suppress(TimeoutError):
                ui1.wait_for("dashboard", ready, timeout=5)
                break
        ui1.wait_for("dashboard", ready, timeout=5)
        assert ui1.native_click("dashboard", "#wp-tell")["ok"]
        ui1.wait_for("dashboard", "document.querySelector('.wtell input:checked')?.value === 'merge'", timeout=10)
        ui1.eval("dashboard", f"(() => {{ const t = document.getElementById('wp-tellnote'); t.value = {note!r}; t.dispatchEvent(new Event('input')) }})()")

    def cancel_control() -> str:
        """Cancel sits alone at the right of its row in the glance."""
        r = ui1.action("glanceControls")
        ctl, rows = r["controls"], glance_rows(r["controls"])
        i = next(rw[0] for rw in rows if len(rw) == 1 and ctl[rw[0]][0] > 0.5 * r["width"])
        return f"click:GlanceView#{i}@glance"

    try:
        ui1.action("lastBanner", clear=True)
        ask()
        for theme in ("light", "dark"):
            assert ui1.action("setAppearance", to=theme)["ok"]
            shot = shot_dir / f"tell-ask-{theme}.png"
            assert ui1.screenshot(shot, window="dashboard")["ok"]
            assert_png(shot)
        assert ui1.native_click("dashboard", "#wp-tellgo")["ok"]
        ui1.wait_for("dashboard", "!document.querySelector('.wtell') && document.querySelector('#wp-tell').classList.contains('on')", timeout=20)
        assert [t["tell"]["note"] for t in asks()] == [note], asks()
        tick(merged=False)
        assert ui1.action("lastBanner")["info"] is None and len(asks()) == 1, "nothing happened yet: nothing said"
        poke_stream(ui1)
        wait_state(ui1, lambda _s: ui1.action("glanceControls")["asked"] == [note], "the glance lists the ask with its note", timeout=20)
        for theme in ("light", "dark"):
            assert ui1.action("setAppearance", to=theme)["ok"]
            ui1.action("glanceControls")
            shot = shot_dir / f"glance-asked-{theme}.png"
            assert ui1.screenshot(shot, window="glance")["ok"]
            assert_png(shot)

        tick(merged=True)
        wait_state(ui1, lambda _s: note in ((ui1.action("lastBanner")["info"] or {}).get("body") or ""), "told, with the note", timeout=20)
        assert "merged" in ui1.action("lastBanner")["info"]["title"] and not asks()
        ui1.action("lastBanner", clear=True)
        tick(merged=True)
        time.sleep(1)
        assert ui1.action("lastBanner")["info"] is None, "told once"

        scan.write_text(orig)
        poke_stream(ui1)
        ui1.wait_for("dashboard", "!askedOf(pagePuck()).length && pagePuck().mr.state === 'opened'", timeout=20)
        ui1.eval("dashboard", "closePage()")
        ask()
        assert ui1.native_click("dashboard", "#wp-tellgo")["ok"]
        wait_state(ui1, lambda _s: len(asks()) == 1, "asked again", timeout=20)
        poke_stream(ui1)
        wait_state(ui1, lambda _s: ui1.action("glanceControls")["asked"] == [note], "listed again", timeout=20)
        press(ui1, cancel_control())
        wait_state(ui1, lambda _s: not asks(), "Cancel in the glance forgets it", timeout=20)
        wait_state(ui1, lambda _s: ui1.action("glanceControls")["asked"] == [], "and no longer lists it", timeout=20)
        tick(merged=True)
        time.sleep(1)
        assert ui1.action("lastBanner")["info"] is None, "cancelled: nothing arrives"
        print("ok  tell me when: asked with a note, told once with it, and cancelled from the glance")
    finally:
        scan.write_text(orig)
        ui1.action("setAppearance", to="system")
        ui1.action("lastBanner", clear=True)
        ui1.eval("dashboard", "closePage()")
        poke_stream(ui1)


def verify_all_clear_until(ui1: uitest.UITestSession, shot_dir: Path) -> None:
    """#650: 'All clear until …' in Glance and Center's top bar, menu bar mark semantics, promise-breaker banner reason,
    and light/dark Glance screenshots across clear, round pending, and banner waiting states."""
    run = uuid.uuid4().hex[:6]
    keys = tuple(f"@clear-uitest-{n}-{run}" for n in ("d1", "d2", "ci", "now"))

    def line(ev: dict) -> None:
        with open(ui1.home / "outbox.jsonl", "a") as f:
            f.write(json.dumps({"ts": time.time(), **ev}) + "\n")

    def cli(*args: str) -> None:
        out = subprocess.run([sys.executable, str(ROOT / "scripts" / "greenlight.py"), *args],
                             env={**os.environ, "GREENLIGHT_HOME": str(ui1.home)}, capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr

    def put(text: str, key: str, kind: str, delivery: str) -> str:
        box = ui1.home / "outbox.jsonl"
        before = box.stat().st_size if box.exists() else 0
        cli("ping", "--key", key, "--kind", kind, f"{text}\nOptions: Proceed | Hold")
        with open(box, "rb") as f:
            f.seek(before)
            new = [json.loads(b) for b in f.read().splitlines() if b.strip()]
        sent = [e for e in new if e.get("key") == key]
        assert sent and sent[-1].get("delivery") == delivery and sent[-1].get("ping_kind") == kind, (key, new)
        return sent[-1]["record"]

    def wait_deskline(sel: str, check: str) -> None:
        ui1.wait_for(
            "dashboard",
            f"(() => {{ const el = document.querySelector({json.dumps(sel)}); if (!el) return false; "
            f"const r = el.getBoundingClientRect(); const t = (el.textContent || '').trim(); "
            f"return r.width > 0 && r.height > 0 && ({check}); }})()",
            timeout=10,
        )

    def shoot_glance(tag: str) -> None:
        for theme in ("light", "dark"):
            assert ui1.action("setAppearance", to=theme)["ok"]
            assert ui1.action("glanceControls")["ok"]
            shot = shot_dir / f"glance-{tag}-{theme}.png"
            s = ui1.screenshot(shot, window="glance")
            assert s["ok"], s
            assert_png(shot)

    try:
        assert ui1.action("floor", to="center")["ok"]
        ui1.wait_for("dashboard", "document.querySelectorAll('#main .cell').length >= 2", timeout=15)
        ui1.action("deskRound", reset=True)
        ui1.action("awayClock", hour=14, minute=0, clearBanner=True)
        rs = ui1.action("deskRound", times=["08:30", "12:30", "16:30", "00:30"], budget=2, resetBudget=True)
        assert rs["ok"], rs

        # 1. Clear state: "All clear until 16:30..." in Glance + Center top bar, menu bar mark is lit/idle (never needs)
        wait_state(ui1, lambda s: s.get("deskStatus", {}).get("state") == "clear", "clear desk status", timeout=10)
        st = ui1.state()
        ds = st["deskStatus"]
        assert ds["line"].startswith("All clear until 16:30"), ds
        assert st["menuBarCount"] == 0 and st["menuBarMark"] in ("idle", "lit"), st
        if ds["working"] > 0:
            assert st["menuBarMark"] == "lit", st
        wait_deskline('.bar .deskline[data-state="clear"]', "t.startsWith('All clear until 16:30')")
        shoot_glance("clear")
        for theme in ("light", "dark"):
            assert ui1.action("setAppearance", to=theme)["ok"]
            cs = shot_dir / f"center-clear-{theme}.png"
            assert ui1.screenshot(cs, window="dashboard")["ok"]
            assert_png(cs)
        assert ui1.action("setAppearance", to="system")["ok"]

        # 2. Round pending state: 2 Desk-policy pings -> "2 decisions in the 16:30 round", no banner, menu bar stays calm
        ui1.action("lastBanner", clear=True)
        put("clear-d1: set goal?", keys[0], "goal", "desk")
        put("clear-d2: review verdict?", keys[1], "review-verdict", "desk")
        ui1.wait_for("dashboard", "(() => { const all = JSON.stringify(dqItems()); return all.includes('clear-d1') && all.includes('clear-d2'); })()",
                     timeout=20)
        wait_state(ui1, lambda s: s.get("deskStatus", {}).get("state") == "round", "round pending desk status", timeout=10)
        st = ui1.state()
        assert ui1.action("lastBanner")["info"] is None, "Desk items must not post a banner"
        assert st["deskStatus"]["line"] == "2 decisions in the 16:30 round", st["deskStatus"]
        assert st["menuBarCount"] == 0 and st["menuBarMark"] != "needs", st
        wait_deskline('.bar button.deskline[data-state="round"]', "t === '2 decisions in the 16:30 round'")
        shoot_glance("round")
        assert ui1.action("setAppearance", to="system")["ok"]

        # 3. Banner waiting state: always-interrupt CI outage explains why it couldn't wait, lights needs-you mark
        ui1.action("lastBanner", clear=True)
        put("clear-ci: CI outage on main?", keys[2], "ci-outage", "banner")
        # an app from before this rule held it overnight: that one still notifies in the morning, without a mark from its host
        wait_state(ui1, lambda _s: ui1.action("olderHeld", key=keys[2])["ok"], "the question an older app held", timeout=20)
        wait_state(ui1, lambda _s: (b := ui1.action("lastBanner")["info"]) and b.get("pingKind") == "ci-outage",
                   "ci-outage banner with promise-breaker subtitle", timeout=20)
        b = ui1.action("lastBanner")["info"]
        assert b.get("subtitle") == "Couldn’t wait: CI outage (always interrupts)", b
        wait_state(ui1, lambda s: s.get("deskStatus", {}).get("state") == "banner" and s.get("menuBarMark") == "needs",
                   "banner waiting desk status and needs-you menu bar mark", timeout=10)
        st = ui1.state()
        assert st["menuBarCount"] == 1 and st["deskStatus"]["line"] == "Needs you · CI outage", st
        wait_deskline('.bar button.deskline[data-state="banner"]', "t === 'Needs you · CI outage'")
        # Real user click on Center's top bar banner button opens Decision Queue with the promise-breaker reason visible
        assert ui1.native_click("dashboard", ".bar button.deskline[data-state=\"banner\"]")["ok"]
        ui1.wait_for("dashboard", "ui.dq.open && (document.querySelector('#dq [data-banner-reason=\"true\"]')?.textContent || '') === 'Couldn’t wait: CI outage (always interrupts)'",
                     timeout=10)
        ui1.eval("dashboard", "dqClose(true)")
        cli("resolve", keys[2], "uitest done")
        wait_state(ui1, lambda s: s["menuBarCount"] == 0, "the older question closed", timeout=20)

        # 4. The same wait, as a host sends it now: a question in silence, then its host says two workspaces are stuck behind it
        ui1.action("lastBanner", clear=True)
        rec = put("clear-now: CI outage on main?", keys[3], "ci-outage", "banner")
        wait_state(ui1, lambda s: s["menuBarCount"] == 1 and s["menuBarMark"] == "needs", "the silent question's needs-you mark", timeout=20)
        time.sleep(0.5)
        assert ui1.action("lastBanner")["info"] is None, "a question notified before its host said it can't wait"
        line({"interrupt": rec, "why": "blocking", "stuck": 2})
        wait_state(ui1, lambda _s: (b := ui1.action("lastBanner")["info"]) and b.get("pingKind") == "ci-outage",
                   "the interrupt's banner", timeout=20)
        b = ui1.action("lastBanner")["info"]
        assert b.get("subtitle") == "2 workspaces are stuck behind this", b
        st = wait_state(ui1, lambda s: s.get("deskStatus", {}).get("line") == "Needs you · 2 stuck behind it" and s.get("menuBarMark") == "needs",
                        "the reason in the desk status, and the needs-you menu bar mark", timeout=10)
        assert st["menuBarCount"] == 1 and st["deskStatus"]["state"] == "banner", st
        wait_deskline('.bar button.deskline[data-state="banner"]', "t === 'Needs you · 2 stuck behind it'")
        # Real user click on Center's top bar banner button opens Decision Queue with its reason visible
        assert ui1.native_click("dashboard", ".bar button.deskline[data-state=\"banner\"]")["ok"]
        ui1.wait_for("dashboard", "ui.dq.open && (document.querySelector('#dq [data-banner-reason=\"true\"]')?.textContent || '') === '2 workspaces are stuck behind this'",
                     timeout=10)
        ui1.eval("dashboard", "dqClose(true)")
        shoot_glance("banner")
        for theme in ("light", "dark"):
            assert ui1.action("setAppearance", to=theme)["ok"]
            cb = shot_dir / f"center-banner-{theme}.png"
            assert ui1.screenshot(cb, window="dashboard")["ok"]
            assert_png(cb)
        print("ok  #650: All clear until, round pending, and banner waiting verified across Glance, Center top bar, menu bar mark, and light/dark screenshots")
    finally:
        ui1.action("setAppearance", to="system")
        for k in keys:
            try:
                cli("resolve", k, "uitest done")
            except Exception as e:  # noqa: BLE001 - cleanup
                print(f"warn: all-clear resolve {k}: {e}")
                with contextlib.suppress(Exception):
                    line({"resolve": k, "why": "uitest done"})
        with contextlib.suppress(Exception):
            ui1.wait_for("dashboard", "(() => { const all = JSON.stringify(dqItems()); return !['clear-d1', 'clear-d2', 'clear-ci', 'clear-now'].some(t => all.includes(t)); })()",
                         timeout=20)
        ui1.action("deskRound", reset=True)
        ui1.action("awayClock", reset=True, clearBanner=True)


def verify_away_settings(ui: uitest.UITestSession, shot_dir: Path) -> None:
    """Settings › Autonomy › Away hours, by real clicks: its last switch (Agent stuck) joins the always-interrupt list and leaves it.
    The clicks start with the form at its top, the switch below the fold: SettingsSwitch has to scroll it into the clip first."""
    def fit(why, predicate):
        deadline = time.monotonic() + 15
        while True:
            state = ui.action("settingsFit")
            if state["ok"] and predicate(state):
                assert not state["outside"], (why, state)
                return state
            assert time.monotonic() < deadline, (why, state)
            time.sleep(0.1)

    assert ui.action("openSettings", tab="Autonomy")["ok"]
    tall = ui.state()["windows"]["settings"]["height"] + 300  # the host's report loaded above it: Agent stuck, the form's last row, is below the fold at its top
    st = fit("Autonomy with away hours", lambda s: s["tab"] == "Autonomy" and s["awayEnabled"] is True and s["switches"] >= 7 and s["formHeight"] > tall)
    assert "agent-stuck" not in st["awayKinds"], st
    assert ui.action("scroll", window="settings", height=1200)["ok"]
    shot = shot_dir / "settings-away-hours.png"
    assert ui.screenshot(shot, window="settings")["ok"]
    assert_png(shot)
    assert ui.action("scroll", window="settings", height=0)["ok"]
    press(ui, "click:SettingsSwitch~-1@settings")  # the last switch: Agent stuck
    fit("Agent stuck always interrupts", lambda s: "agent-stuck" in s["awayKinds"])
    press(ui, "click:SettingsSwitch~-1@settings")
    fit("Agent stuck back off", lambda s: "agent-stuck" not in s["awayKinds"])
    assert ui.action("closeSettings")["ok"]
    print("ok  Settings › Autonomy › Away hours: a real click on an always-interrupt switch saves it, and again clears it")


SEED_BAR_ANSWERS = """import sys, time, decisions
# Full send questions the writer recommended `tell` for, answered by you: the evidence beside each bar's scope
with decisions.book() as recs:
    for i, (kind, conf, took) in enumerate([("agent-waiting", 0.72, True), ("agent-waiting", 0.78, True), ("agent-waiting", 0.85, False),
                                            ("agent-waiting", 0.86, True), ("review-verdict", 0.8, True), ("agent-waiting", 0.95, True)]):
        r = decisions.record(f"uitest-bar {i}: what now?", "ping", kind=kind) | {"repo": "acme/web"}
        r["id"] += f"-bar-{i}"
        r |= {"acts": [{"id": "tell", "label": "Do it"}, {"id": "leave", "label": "Leave it"}], "shown": ["Do it", "Leave it"], "confidence": conf, "sure": conf,
              "answer": "Do it" if took else "Leave it", "answered": int(time.time()), "answer_via": "inbox", "picked": 0 if took else 1}
        recs.append(r)"""


def verify_full_send_bar(ui: uitest.UITestSession, shot_dir: Path) -> None:
    """Settings › Autonomy › Full send answers (#682), by real clicks and pop-up picks on its own controls: the (?) popover opens,
    Add writes an all-scope bar, a repo and kind picked in the add row write a narrower one ahead of it, the bar pop-up changes it
    and the trash removes it, each read back from autonomy.json on the host. Screenshots: no entries, one, several, and the popover,
    in light and dark. The form's key views in reading order (Full Keyboard Access): the (?) first, then each entry's bar and trash,
    then the add row's repo, kind and Add."""
    home = str(ui.home)
    _in_home(home, SEED_BAR_ANSWERS)
    on_disk = lambda: json.loads((Path(home) / "autonomy.json").read_text()).get("written_bar") if (Path(home) / "autonomy.json").exists() else []  # noqa: E731

    def fit(why, predicate):
        deadline = time.monotonic() + 20
        while True:
            state = ui.action("settingsFit")
            if state["ok"] and predicate(state):
                assert not state["outside"], (why, state)
                return state
            assert time.monotonic() < deadline, (why, state)
            time.sleep(0.1)

    def ids(s):
        return [(b["id"], round(b["min"], 2)) for b in s["bars"]]

    def shots(name, window="settings"):
        for theme in ("light", "dark"):
            assert ui.action("setAppearance", to=theme)["ok"]
            time.sleep(0.3)
            shot = shot_dir / f"settings-fullsend-bar-{name}-{theme}.png"
            assert ui.screenshot(shot, window=window)["ok"], (name, theme)
            assert_png(shot)
        assert ui.action("setAppearance", to="system")["ok"]

    assert ui.action("openSettings", tab="Autonomy")["ok"]
    assert ui.action("scroll", window="settings", height=0)["ok"]
    fit("Full send answers, no entries", lambda s: s["tab"] == "Autonomy" and s["bars"] == [] and s["formKeys"] >= 4)
    shots("empty")

    press(ui, "click:SettingsForm~0@settings")  # the (?)
    fit("the (?) popover is up", lambda s: s["barHelpOpen"] is True and s["popoverShown"] is True)
    shot = shot_dir / "settings-fullsend-bar-help-light.png"
    assert ui.action("setAppearance", to="light")["ok"]
    assert ui.screenshot(shot, window="popover")["ok"]
    assert_png(shot)
    press(ui, "click:SettingsForm~0@settings")  # the (?) again (Escape to the popover's own window doesn't reach it under --uitest)
    fit("a second click closes the popover", lambda s: s["barHelpOpen"] is False and s["popoverShown"] is False)
    assert ui.action("setAppearance", to="dark")["ok"]
    press(ui, "click:SettingsForm~0@settings")
    fit("the (?) popover is up again", lambda s: s["barHelpOpen"] is True and s["popoverShown"] is True)
    shot = shot_dir / "settings-fullsend-bar-help-dark.png"
    assert ui.screenshot(shot, window="popover")["ok"]
    assert_png(shot)
    press(ui, "click:SettingsForm~0@settings")
    fit("closed", lambda s: s["barHelpOpen"] is False and s["popoverShown"] is False)
    assert ui.action("setAppearance", to="system")["ok"]

    press(ui, "click:SettingsForm~3@settings")  # Add, with All repos and All questions
    fit("an all-scope bar at Balanced", lambda s: ids(s) == [("*|*|*", 0.8)])
    assert on_disk() == [{"min": 0.8}], on_disk()
    shots("one")

    # with one entry, the keys in reading order: (?) 0, its bar 1 and trash 2, the add row's repo 3, kind 4, Add 5
    press(ui, "pick:SettingsForm~3=acme/web@settings")
    fit("the add row's repo", lambda s: s["barDraft"] == ["acme/web", ""])
    press(ui, "pick:SettingsForm~4=Agent waiting@settings")
    fit("the add row's kind", lambda s: s["barDraft"] == ["acme/web", "agent-waiting"])
    press(ui, "click:SettingsForm~5@settings")
    fit("the narrower bar goes first", lambda s: ids(s) == [("acme/web|agent-waiting|*", 0.8), ("*|*|*", 0.8)])
    press(ui, "pick:SettingsForm~1=Lenient (0.7)@settings")
    fit("its bar moves to Lenient", lambda s: ids(s) == [("acme/web|agent-waiting|*", 0.7), ("*|*|*", 0.8)])
    assert on_disk() == [{"repo": "acme/web", "kinds": ["agent-waiting"], "min": 0.7}, {"min": 0.8}], on_disk()
    # a third, All repos · Review verdict: (?) 0, bars 1/3, trash 2/4, repo 5, kind 6, Add 7
    press(ui, "pick:SettingsForm~5=All repos@settings")
    fit("the add row's repo back to all", lambda s: s["barDraft"] == ["", "agent-waiting"])
    press(ui, "pick:SettingsForm~6=Review verdict@settings")
    fit("the add row's new scope", lambda s: s["barDraft"] == ["", "review-verdict"])
    press(ui, "click:SettingsForm~7@settings")
    fit("several entries, the new one ahead of the all-scope bar", lambda s: [i for i, _ in ids(s)] == ["acme/web|agent-waiting|*", "*|review-verdict|*", "*|*|*"])
    shots("several")

    press(ui, "click:SettingsForm~4@settings")  # the second entry's trash
    fit("the second is removed", lambda s: [i for i, _ in ids(s)] == ["acme/web|agent-waiting|*", "*|*|*"])
    press(ui, "click:SettingsForm~4@settings", "click:SettingsForm~2@settings")
    fit("all removed", lambda s: s["bars"] == [])
    assert on_disk() == [], on_disk()

    # a hand-set 0.9995 is its own Custom item, not Ask me always: picking Ask me always writes 1.0 (presets match exactly)
    (Path(home) / "autonomy.json").write_text(json.dumps({"written_bar": [{"min": 0.9995}]}))
    assert ui.action("closeSettings")["ok"]
    assert ui.action("openSettings", tab="Autonomy")["ok"]
    fit("the hand-set bar", lambda s: [b["min"] for b in s["bars"] or []] == [0.9995])
    press(ui, "pick:SettingsForm~1=Ask me always (1.0)@settings")
    fit("Ask me always picked over 0.9995", lambda s: [b["min"] for b in s["bars"] or []] == [1.0])
    assert on_disk() == [{"min": 1.0}], on_disk()
    press(ui, "click:SettingsForm~2@settings")
    fit("removed", lambda s: s["bars"] == [])
    assert ui.action("closeSettings")["ok"]
    print("ok  Settings › Autonomy › Full send answers: (?) popover, add, narrow-first add, bar change, a Custom 0.9995 to Ask me always, "
          "and remove by real clicks and menu picks, in autonomy.json")


def l1_floors(ui1: uitest.UITestSession, lid: int) -> tuple[bool, bool]:
    """(Center, Basement): which of L1 `lid`'s floors is in front."""
    o = next(o for o in ui1.action("l1State")["l1"]["others"] if o["id"] == lid)
    return o["visible"], o["basementVisible"]


def main_floors(ui1: uitest.UITestSession) -> tuple:
    st = ui1.state()
    return st["upstairs"], st["windows"]["dashboard"]["visible"], st["windows"]["terminal"]["visible"]


def verify_window_floor_bars(ui1: uitest.UITestSession) -> None:
    """The other windows' floor bars, by real clicks: an L1 Center's way down goes to a Basement of its own (issue 450), on the L1's
    workspace (ring or open page), opening nothing for one without a tab, and up again to the L1, whichever floor the main window is on,
    which never moves; an extra Basement window's way up (followUp(web), show(from:)) rings that window's tab's workspace in Center."""
    names, a, b = two_tabbed(ui1)
    lid = ui1.action("newL1")["id"]
    l1, base = f"l1:{lid}", f"l1:{lid}:basement"
    ui1.wait_for(l1, f"Boolean(window.mc) && [...document.querySelectorAll('#main .cell')].some(e => e.dataset.name === {names[a]!r})", timeout=15)

    def down(main_was: tuple, focus: str) -> None:
        press(ui1, f"click:Floors#2@{l1}")
        wait_state(ui1, lambda st: l1_floors(ui1, lid) == (False, True), "the L1's floor bar goes down to its own Basement")
        ui1.wait_for(base, f"{BASEMENT} && {focus}", timeout=10)
        wait_state(ui1, lambda st: st["pendingFloor"] == [], "pendingFloor cleared once its page has the floor")
        assert main_floors(ui1) == main_was, "an L1's way down moved the main window's floors"


    def up(main_was: tuple) -> None:
        press(ui1, f"click:Floors#1@{base}")
        wait_state(ui1, lambda st: l1_floors(ui1, lid) == (True, False), "its Basement's floor bar goes up to the L1")
        assert main_floors(ui1) == main_was, "an L1's way up moved the main window's floors"
    try:
        down(main_floors(ui1), "term.isRestored()")  # its Basement, made now: a tab on each workspace
        for p in (a, b):
            ui1.eval(base, f"term.ws({p!r}, {{}})")
            ui1.wait_for(base, f"window.term.focusInfo().path === {p!r}", timeout=10)
        up(main_floors(ui1))
        for main_up in (True, False):
            be_on(ui1, main_up, "start")
            was, main_tab = main_floors(ui1), ui1.eval("terminal", "term.focusInfo().path")["result"]
            assert ui1.eval(base, f"term.follow({b!r})")["result"] is True
            assert ui1.eval(l1, f"mc.ringPath({a!r})")["result"] is True
            down(was, f"window.term.focusInfo().path === {a!r}")
            assert ui1.eval("terminal", "term.focusInfo().path")["result"] == main_tab, "the main Basement followed the L1"
            up(was)
            print(f"ok  L1 floor bar down (main {'up' if main_up else 'down'}): its own Basement shows its ringed workspace's tab, and up again to it")
        was = main_floors(ui1)
        ui1.eval(l1, f"mc.openPage({names[b]!r})")
        ui1.wait_for(l1, f"ui.page?.name === {names[b]!r}", timeout=10)
        down(was, f"window.term.focusInfo().path === {b!r}")
        print("ok  L1 floor bar down from an open page: its Basement shows the page's workspace's tab")
        up(was)
        ui1.eval(l1, "closePage()")
        count = ui1.eval(base, "tabs.length")["result"]
        ui1.eval(base, f"tabs.filter(t => t.ws === {a!r}).forEach(t => closeTab(t))")
        ui1.wait_for(base, f"tabs.length < {count} && window.term.focusInfo().path === {b!r}", timeout=5)
        count = ui1.eval(base, "tabs.length")["result"]
        assert ui1.eval(l1, f"mc.ringPath({a!r})")["result"] is True
        down(was, "true")
        time.sleep(1)  # nothing must happen: no wait to end on
        assert ui1.eval(base, "[term.focusInfo().path, tabs.length]")["result"] == [b, count], "a workspace with no tab opened one"
        print("ok  L1 floor bar down for a workspace with no tab: opens nothing")
        up(was)
        assert ui1.action("openWorkspace", path=a)["ok"]
        ui1.wait_for("terminal", f"window.term.focusInfo().path === {a!r}", timeout=10)
    finally:
        ui1.action("close", window=l1)

    r = ui1.action("newWindow", window="terminal")
    assert r["newTerminals"] == 1, r
    tid = max(t["id"] for t in r["l1"]["terms"])
    tw = f"term:{tid}"
    ui1.wait_for(tw, "Boolean(window.term)", timeout=15)
    try:
        ui1.eval(tw, f"term.ws({a!r}, {{}})")
        ui1.wait_for(tw, f"window.term.focusInfo().path === {a!r}", timeout=10)
        for main_up in (False, True):
            be_on(ui1, True, "up")
            assert ui1.eval("dashboard", f"mc.ringPath({b!r})")["result"] is True
            composer_keys(ui1)  # so the way up has to take the keys
            be_on(ui1, main_up, "start")
            assert ui1.eval("terminal", f"term.follow({b!r})")["result"] is True  # the main Basement on another workspace
            shown = ui1.state()["keysShown"]
            press(ui1, f"click:Floors#1@{tw}")
            landed(ui1, True, "the extra Basement's floor bar goes up")
            ui1.wait_for("dashboard", f"document.activeElement?.dataset?.name === {names[a]!r}", timeout=10)
            wait_state(ui1, lambda st: st["keys"] == "page", "Center's page has the keys")
            assert ui1.state()["keysShown"] == shown, "show(from:) runs before the ring: followUp hands the keys at once"
            print(f"ok  extra Basement floor bar up (main {'up' if main_up else 'down'}): Center rings that window's tab's workspace, "
                  "and takes the keys from the composer at once (makeFirstResponder)")
    finally:
        ui1.action("close", window=tw)


def verify_trees_and_ride_queues(ui1: uitest.UITestSession) -> None:
    """The real App's queued and in-flight guards, each with a second request mid-flight: a trees fetch asked for while one
    runs runs once after it (treesAgain), a hung one is killed after 60 s, going down refreshes a list whose stream went quiet
    (no frame in 3 intervals) and is over 5 s old, a floor switch asked mid-ride runs when it lands (rideNext), and the floor
    action clears wantFloor."""
    def trees() -> dict:
        return ui1.state()["trees"]

    def settle(desc: str, pred) -> dict:
        return wait_state(ui1, lambda st: pred(st["trees"]), desc)["trees"]

    assert ui1.action("floor", to="basement")["ok"]
    wait_state(ui1, lambda st: st["wantFloor"] == "", "the floor action clears wantFloor once the page has it")
    print("ok  floor action: wantFloor cleared once the page applied it")
    try:
        assert ui1.action("treesHold", on=True)["ok"]
        settle("no fetch in flight", lambda t: not t["inFlight"])
        assert ui1.action("pushTrees")["ok"]
        t = settle("a held fetch in flight", lambda t: t["inFlight"])
        assert ui1.action("pushTrees")["again"] is True, "a fetch asked mid-flight is queued"
        time.sleep(0.5)
        assert trees()["asks"] == t["asks"], "a fetch asked mid-flight ran at once"
        assert ui1.action("treesEnd")["ok"]
        t2 = settle("the queued fetch runs after the first", lambda x: x["ends"] > t["ends"] and x["asks"] == t["asks"] + 1)
        assert not t2["again"] and t2["inFlight"], t2
        assert ui1.action("treesEnd")["ok"]  # control: nothing queued, the list fresh: no fetch follows
        t3 = settle("the held fetch ends", lambda x: x["ends"] > t2["ends"] and not x["inFlight"])
        time.sleep(2.5)
        assert trees()["asks"] == t3["asks"], "a fetch ran with nothing queued"
        print("ok  trees: a fetch asked mid-flight runs once after it (treesAgain), never at once or twice")

        assert ui1.action("pushTrees")["ok"]
        t = settle("a held fetch in flight", lambda x: x["inFlight"])
        assert ui1.action("ageTrees", secs=61)["ok"]
        settle("the tick kills a fetch hung over 60 s", lambda x: x["ends"] > t["ends"])
        print("ok  trees: a fetch hung over 60 s is killed on the tick")
        assert ui1.action("treesEnd")["ok"]  # the tick asked again: let it go
        settle("no fetch in flight", lambda x: not x["inFlight"])

        assert ui1.action("floor", to="center")["ok"]
        n = trees()["asks"]
        assert ui1.action("floor", to="basement")["ok"]
        time.sleep(1)
        assert trees()["asks"] == n, "going down refetched a fresh list"
        assert ui1.action("floor", to="center")["ok"]
        assert ui1.action("ageTrees", secs=16)["ok"]  # the stream quiet past its 3 intervals (15 s): a live one's list is current
        assert ui1.action("floor", to="basement")["ok"]
        settle("going down refetches a list whose stream went quiet", lambda x: x["asks"] == n + 1)
        print("ok  trees: going down refetches a list whose stream went quiet, not a fresher one")

        # one feed (the stream is quiet while held: these frames are the only ones). A frame's basement is the sidebar, and a fetch
        # that started before it lands can't overwrite it, not even by failing
        assert ui1.action("treesEnd")["ok"]
        settle("no fetch in flight", lambda x: not x["inFlight"])
        assert ui1.action("pushTrees")["ok"]
        t = settle("a held fetch in flight", lambda x: x["inFlight"])
        assert ui1.action("frame", server=True, mark="mid")["ok"]
        settle("the frame's basement is the sidebar", lambda x: x["mark"] == "mid" and x["listOk"] and x["streamAge"] < 2)
        assert ui1.action("treesEnd")["ok"]
        t = settle("the held fetch ends", lambda x: x["ends"] > t["ends"] and not x["inFlight"])
        assert t["mark"] == "mid" and t["listOk"], f"a fetch older than the frame overwrote it: {t}"
        assert ui1.action("pushTrees")["ok"]  # control: no frame since the fetch started: its failure marks the list stale
        t = settle("a held fetch in flight", lambda x: x["inFlight"])
        assert ui1.action("treesEnd")["ok"]
        t = settle("the held fetch ends", lambda x: x["ends"] > t["ends"] and not x["inFlight"])
        assert not t["listOk"], f"a failed fetch left the list marked complete: {t}"
        print("ok  one feed: a frame is the sidebar; a fetch that started before it can't overwrite it")

        assert ui1.action("floor", to="center")["ok"]
        assert ui1.action("ageTrees", secs=40)["ok"]
        assert ui1.action("frame", server=True, mark="fresh")["ok"]
        n = trees()["asks"]
        assert ui1.action("floor", to="basement")["ok"]
        time.sleep(2)
        t = trees()
        assert t["asks"] == n and t["mark"] == "fresh", f"a fetch while the frames are fresh: {t}"
        print("ok  one feed: fresh frames keep the fetches away, going down and on the tick")

        assert ui1.action("pushTrees")["ok"]
        t = settle("a held fetch in flight", lambda x: x["inFlight"])
        assert ui1.action("ageTrees", secs=61, stream=False)["ok"]
        assert ui1.action("frame", server=True)["ok"]
        settle("a fresh frame doesn't keep a hung fetch alive", lambda x: x["ends"] > t["ends"])
        # one asked for meanwhile runs next and is held too (#854): let it go, whenever it starts
        settle("no fetch in flight", lambda x: not x["inFlight"] or ui1.action("treesEnd") is None)
        print("ok  one feed: a fetch hung over 60 s is still killed while frames come")

        assert ui1.action("frame", server=True)["ok"]
        t = trees()
        assert ui1.action("ageTrees", secs=31, stream=False)["ok"]
        t2 = settle("the tick asks the bridges for metrics every 30 s", lambda x: x["metricsAsks"] > t["metricsAsks"])
        assert t2["asks"] == t["asks"], f"the metrics ask came with a fetch: {t2}"
        print("ok  one feed: the bridges' metrics are asked for on the tick, no trees fetch needed")

        # ordered by when each was listed (listedAt, the host's clock), not by when it landed: an older listing landing second
        # (a slow frame after a tree op's fetch) never replaces the newer one, so its missing workspace can't close a tab
        now = time.time()
        assert ui1.action("frame", server=True, mark="listed-new", listedAt=now - 1)["ok"]
        settle("the newer listing is the sidebar", lambda x: x["mark"] == "listed-new")
        assert ui1.action("frame", server=True, mark="listed-old", listedAt=now - 5)["ok"]
        time.sleep(0.5)
        assert trees()["mark"] == "listed-new", f"an older listing landing second replaced the newer one: {trees()}"
        assert ui1.action("frame", server=True, mark="listed-newer", listedAt=now)["ok"]  # control: a newer one is taken
        settle("a newer listing replaces it", lambda x: x["mark"] == "listed-newer")
        print("ok  one feed: an older listing landing second never replaces the newer one (listedAt)")

        assert ui1.action("frame", server=False, mark="mac")["ok"]
        t = settle("the Mac's frame lands", lambda x: x["localStreamAge"] < 2)
        assert t["mark"] != "mac", f"a Mac frame replaced the sidebar on a host that lists only itself: {t}"
        print("ok  one feed: the Mac's frames take their own path (takeTrees(server: false))")
    finally:
        ui1.action("treesHold", on=False)
        ui1.action("treesEnd")

    wait_state(ui1, lambda st: not st["upstairs"] and not st["riding"], "down, no ride")
    r = ui1.action("ride", up=[True])
    assert r["riding"] is True, f"no ride to test (a cut): {r}"
    wait_state(ui1, lambda st: st["upstairs"] and not st["riding"], "a lone ride up lands upstairs")
    r = ui1.action("ride", up=[False, False, True])
    assert r["riding"] is True and r["rideNext"] == "up", r  # asked mid-ride: the last one is kept
    wait_state(ui1, lambda st: not st["upstairs"], "the ride lands down")
    wait_state(ui1, lambda st: st["upstairs"] and not st["riding"] and st["rideNext"] == "", "then rides up, as asked mid-ride")
    print("ok  ride: a switch asked mid-ride runs when it lands, the last one asked (rideNext)")


def verify_two_host_feed(ui: uitest.UITestSession) -> None:
    """The real App as a Mac whose greenlight runs on a server (dual-host, server=True): the server's stream (through the
    fixture's ssh shim) and the Mac's own run at once, and Center and the Basement show both hosts' workspaces. Fresh frames
    from both keep the tick's trees fetch away; a Mac-stream outage brings it back while the server's frames keep coming, and
    the Mac's stream recovers on its own."""
    names = {"local": "local-auth", uitest.DUAL_HOST_REMOTE: "remote-payments"}  # one waiting workspace per host

    FRESH = 15  # s: a frame every ~5-7 s on a busy test Mac, well under the tick's 30 s

    def settle(desc: str, pred, timeout: float = 15.0) -> dict:
        return wait_state(ui, lambda st: pred(st["trees"]), desc, timeout)["trees"]

    assert ui.action("macStream", on=True)["macSide"] is True, "a server's run without the Mac's side"
    settle("both hosts' streams send frames", lambda x: x["macStreaming"] and x["streamAge"] < FRESH and x["localStreamAge"] < FRESH, 60)
    settle("the sidebar has both hosts' trees", lambda x: x["hosts"] == sorted(names) and x["listOk"], 20)
    assert ui.action("floor", to="center")["ok"]
    cells = "[...document.querySelectorAll('#main .cell')].map(e => e.dataset.name).join(' ')"
    ui.wait_for("dashboard", f"(c => {json.dumps(list(names.values()))}.every(n => c.includes(n)))({cells})", timeout=20)
    assert ui.action("floor", to="basement")["ok"]  # the Basement up: the tick's fetch is due 30 s after the list was fresh
    side = "(document.getElementById('side')?.innerText || '').replace(/[-\\s]+/g, ' ')"
    ui.wait_for("terminal", f"(t => {json.dumps([n.replace('-', ' ') for n in names.values()])}.every(n => t.includes(n)))({side})",
                timeout=20)
    print("ok  two hosts: the server's and the Mac's streams run at once; Center and the Basement show both hosts' workspaces")
    verify_two_host_pings(ui, names["local"])
    # the Basement's first pane is on the server: it runs through the fixture's ssh shim (sshBin), never a real ssh on this Mac
    shim = os.path.realpath(ui.root / "bin" / "ssh")  # the session's GREENLIGHT_SSH_BIN
    exes = wait_state(ui, lambda st: shim in {os.path.realpath(e) for e in st["ptyExes"]}, "the Basement's server pane is open", 20)["ptyExes"]
    assert "/usr/bin/ssh" not in exes, f"a pane outside the fixture's shim: {exes}"
    print("ok  two hosts: the Basement's server pane runs through the fixture's ssh shim, never the real ssh")

    # The tick fetches once the sidebar is 30 s stale (the Basement up): with the last fetch 40 s ago, both hosts' frames
    # must keep it fresh. Read at once: a rescan's end may ask for a list of its own at any time (its own trigger).
    assert ui.action("ageTrees", secs=40, stream=False)["ok"]
    t = ui.state()["trees"]
    assert t["age"] >= 39 and t["freshAge"] < FRESH, f"the last fetch long ago, yet the sidebar isn't fresh from both hosts' frames: {t}"
    n, n_mac = t["asks"], t["macAsks"]
    print("ok  two hosts: fresh frames from both keep the tick's fetch away")

    assert ui.action("macStream", on=False)["ok"]
    settle("the Mac's stream is down", lambda x: not x["macStreaming"])
    assert ui.action("ageTrees", secs=40, stream="mac")["ok"]  # its last frame 40 s ago, as an outage that long leaves it
    t = ui.state()["trees"]
    assert t["freshAge"] >= 39 or t["macAsks"] > n_mac, f"the Mac's frame 40 s old, yet the sidebar counts as fresh: {t}"  # (or the tick fetched the Mac's already)
    t = settle("the Mac's stream down: the tick fetches the Mac's trees again", lambda x: x["macAsks"] > n_mac)
    assert t["streamAge"] < FRESH, f"the server's frames stopped too: {t}"
    assert t["asks"] == n, f"the Mac's outage refetched the server's trees, whose stream is live: {t}"
    # the Mac's fetch landed (the server's isn't fetched: inFlight stays false) and left a good list with both hosts in it
    t = settle("the fetch freshens the sidebar, both hosts in it", lambda x: x["macAsks"] > n_mac and not x["macInFlight"]
               and not x["inFlight"] and x["freshAge"] < FRESH and x["listOk"] and x["hosts"] == sorted(names))
    assert t["localStreamAge"] > 30 and t["streamAge"] < FRESH, f"the Mac's frames came back during the outage: {t}"
    print("ok  two hosts: a Mac-stream outage brings the tick's fetch of the Mac's trees back, the server's stays on its frames")

    assert ui.action("macStream", on=True)["ok"]
    settle("the Mac's stream recovers on its own", lambda x: x["macStreaming"] and x["localStreamAge"] < FRESH, 30)
    assert_clean_web(ui, "two hosts")
    print("ok  two hosts: the Mac's stream restarts on its own after the outage, no page errors")


def verify_two_host_pings(ui: uitest.UITestSession, mac_ws: str) -> None:
    """Both hosts' outboxes are tailed: a ping in this Mac's lifts its Mac workspace on the page with the Mac as its host,
    the server's resolve of the same key leaves it open, and the Mac's own resolve closes it."""
    meta = json.loads((ui.root / "dual-host.json").read_text())
    key = f"@stuck:{mac_ws}"

    def put(home: str, ev: dict) -> None:
        with open(Path(home) / "outbox.jsonl", "a") as f:
            f.write(json.dumps(ev) + "\n")

    # its own question by text: the Mac's tick may ask its own about the same workspace (key = its name) beside it
    asked = f"(ui.bell.asked || []).some(q => q.host === 'local' && q.text === {json.dumps(mac_ws + ': stuck?')} && (q.ws || []).includes({json.dumps(mac_ws)}))"
    # and it lifts the Mac's card: askedHere of this question, not the card's .asked (the tick's own ping may hold that)
    mine = f"(ui.bell.asked || []).find(q => q.host === 'local' && q.text === {json.dumps(mac_ws + ': stuck?')})"
    lifted = f"((q, p) => !!q && !!p && !!p.asked && p.state === 'needs' && askedHere(q, p))({mine}, puckOf({json.dumps(mac_ws)}))"
    put(meta["local_home"], {"ts": time.time(), "text": f"{mac_ws}: stuck?\nOptions: dispatch again | stop", "key": key, "ws": [mac_ws]})
    assert ui.wait_for("dashboard", f"{asked} && {lifted}", timeout=20)
    put(meta["remote_home"], {"ts": time.time(), "resolve": key, "why": "the server's own"})
    # a later line on the server: once it shows, its tail has read the resolve before it
    put(meta["remote_home"], {"ts": time.time(), "text": "sentinel: read?", "key": "@sentinel", "ws": [mac_ws]})
    ui.wait_for("dashboard", "(ui.bell.asked || []).some(q => q.text === 'sentinel: read?' && q.primary)", timeout=20)
    assert ui.eval("dashboard", asked)["result"], "the server's resolve closed this Mac's ping"
    put(meta["local_home"], {"ts": time.time(), "resolve": key, "why": "done"})
    ui.wait_for("dashboard", f"!({asked})", timeout=20)
    put(meta["remote_home"], {"ts": time.time(), "resolve": "@sentinel"})
    print("ok  two hosts: this Mac's outbox lifts its workspace; only the Mac's own resolve closes it")


def _in_home(home: str, code: str, *args: str) -> str:
    """Runs `code` with the checkout's scripts under that host's GREENLIGHT_HOME (the real decisions/autonomy writers)."""
    out = subprocess.run([sys.executable, "-c", code, *args], cwd=ROOT / "scripts", env={**os.environ, "GREENLIGHT_HOME": home},
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return out.stdout


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


SEED_AUTO = """import json, sys, decisions, autonomy
text, key, ws = sys.argv[1:4]
rid = decisions.asked(text, "ping", key, [ws], "merge")
a = autonomy.act(rid, {"choice": "Merge now", "kind": "merge", "prob": 0.97, "provider": "uitest"}, text, key, [ws])
print(json.dumps({"rid": rid, "aid": a["id"]}))"""
SEED_DECOY = SEED_AUTO.replace('print(json.dumps({"rid": rid, "aid": a["id"]}))', "autonomy.amend_audit(a['id'], id=sys.argv[4])")
assert SEED_DECOY != SEED_AUTO, "the decoy keeps its own audit id"
SEED_ASK = "import sys, decisions; print(decisions.asked(sys.argv[1], 'ping', sys.argv[2], [sys.argv[3]], 'merge'))"


def verify_two_host_inbox(ui: uitest.UITestSession) -> None:
    """The inbox's own Ask again and Clear all buttons (real AppKit clicks on the SwiftUI controls) with the same questions
    asked on both hosts: each Ask again undoes the auto answer only on the host that gave it (its audit, its re-ask in its
    outbox, back in the app from that host), and Clear all closes each host's questions in that host's decisions.jsonl."""
    meta = json.loads((ui.root / "dual-host.json").read_text())
    homes = {"local": meta["local_home"], "server": meta["remote_home"]}
    ws = {"local": "local-auth", "server": "remote-payments"}
    side = lambda h: "local" if h.lstrip("@") == "local" else "server" if h.lstrip("@") == uitest.DUAL_HOST_REMOTE else h  # noqa: E731
    auto_text, twin_text = "Merge the twin MR now?\nOptions: Merge now | Hold", "Rebase the twin MR?\nOptions: Rebase | Merge main in"
    auto_key, twin_key = "@twin-auto", "@twin-ask"

    def put(who: str, ev: dict) -> None:
        with open(Path(homes[who]) / "outbox.jsonl", "a") as f:
            f.write(json.dumps({"ts": time.time(), **ev}) + "\n")

    def inbox(st: dict, who: str, key: str) -> list[dict]:
        return [q for q in st["inbox"] if side(q["host"]) == who and q["key"] == key]

    aid = {}
    for who in ("local", "server"):  # the Mac's auto answer lands first, so it's the last Ask again (Answered lists newest first)
        got = json.loads(_in_home(homes[who], SEED_AUTO, auto_text, auto_key, ws[who]))
        aid[who] = got["aid"]
        put(who, {"record": got["rid"], "text": auto_text, "key": auto_key, "ws": [ws[who]], "auto": {"id": got["aid"], "choice": "Merge now", "prob": 0.97}})
        wait_state(ui, lambda st, w=who: any(q["auto"] == aid[w] for q in inbox(st, w, auto_key)), f"the {who} auto answer arrives", 20)
    for who, other in (("local", "server"), ("server", "local")):  # a decoy: the other host's audit id, never sent to the app,
        _in_home(homes[who], SEED_DECOY, "Decoy?\nOptions: Merge now | Hold", "@decoy", ws[who], aid[other])  # an undo run here re-asks it
    for who in ("local", "server"):  # the same question, same key, waiting on both
        rid = _in_home(homes[who], SEED_ASK, twin_text, twin_key, ws[who]).strip()
        put(who, {"record": rid, "text": twin_text, "key": twin_key, "ws": [ws[who]]})
    wait_state(ui, lambda st: all(any(not q["answer"] for q in inbox(st, w, twin_key)) for w in homes), "both twins wait", 20)
    # a bystander: the server holds the same open question as one the Mac asks, which the app never got from the server
    # (not in its outbox): only a dismissal sent to the wrong host closes it
    only_text, only_key = "Ship the Mac-only fix?\nOptions: Ship | Wait", "@mac-only"
    _in_home(homes["server"], SEED_ASK, only_text, only_key, ws["server"])
    rid = _in_home(homes["local"], SEED_ASK, only_text, only_key, ws["local"]).strip()
    put("local", {"record": rid, "text": only_text, "key": only_key, "ws": [ws["local"]]})
    wait_state(ui, lambda st: any(not q["answer"] for q in inbox(st, "local", only_key)), "the Mac-only question waits", 20)

    assert ui.action("floor", to="center")["ok"]
    assert ui.action("openInbox")["ok"]
    wait_state(ui, lambda st: st["inboxShown"] and st["inboxKeys"] >= 4, "the inbox shows its rows, Ask agains and Clear all")

    def audit(who: str) -> dict:
        return next(e for e in _jsonl(Path(homes[who]) / "autonomy.jsonl") if e.get("id") == aid[who])

    def undo_lines(who: str) -> list[dict]:
        return [e for e in _jsonl(Path(homes[who]) / "outbox.jsonl") if str(e.get("key", "")).startswith("@undo:")]

    undone: set[str] = set()
    for who in ("local", "server"):  # the last Ask again sits just above the footer's Clear all
        press(ui, "click:InboxOverlay~-2@dashboard")
        st = wait_state(ui, lambda st, w=who: any(not q["answer"] for q in inbox(st, w, f"@undo:{aid[w]}"))
                        and not any(q["auto"] for q in inbox(st, w, auto_key)), f"Ask again re-asks on {who}", 20)
        undone.add(who)
        for w in homes:
            a, lines = audit(w), undo_lines(w)
            if w in undone:
                assert a.get("undone") and [e["key"] for e in lines] == [f"@undo:{aid[w]}"], f"{w}: {a} {lines}"
                reasked = [r for r in _jsonl(Path(homes[w]) / "decisions.jsonl") if r["id"] == a.get("reasked_record")]
                assert reasked and reasked[0]["key"] == f"@undo:{aid[w]}", f"{w}'s re-ask isn't in its own decisions: {a}"
            else:
                assert not a.get("undone") and not lines, f"Ask again on {who} reached {w}: {a} {lines}"
                assert any(q["auto"] == aid[w] for q in inbox(st, w, auto_key)), f"{w}'s Ask again went with {who}'s"
    assert ui.action("undoAuto", key=auto_key) == {"ok": False, "error": "no auto answer"}, "an auto answer is left to ask again"
    print("ok  two hosts: each Ask again undoes only its own host's auto answer and re-asks there")

    assert not inbox(ui.state(), "server", only_key), "the app got the server's copy of the Mac-only question"
    press(ui, "click:InboxOverlay~-1@dashboard")  # Clear all, then its confirm (Cancel, Clear all)
    wait_state(ui, lambda st: st["inboxConfirm"], "Clear all asks to confirm")
    press(ui, "click:InboxOverlay~-1@dashboard")
    wait_state(ui, lambda st: st["waitingCount"] == 0, "Clear all empties the inbox")

    def cleared(who: str) -> bool:
        recs = [r for r in _jsonl(Path(homes[who]) / "decisions.jsonl") if r["key"] in (twin_key, f"@undo:{aid[who]}", only_key)]
        mine = [r for r in recs if not (who == "server" and r["key"] == only_key)]
        return len(recs) == 3 and all(r["closed"] == "cleared" and r["answer"] is None for r in mine)
    deadline = time.time() + 20
    while not all(cleared(w) for w in homes) and time.time() < deadline:
        time.sleep(0.2)
    assert all(cleared(w) for w in homes), {w: [r for r in _jsonl(Path(h) / "decisions.jsonl") if r["key"] != "@dual-host-sync"] for w, h in homes.items()}
    # an undo the second click also ran on the other host has landed by now (ponytail: it would have to outlast the whole
    # Clear all, seconds; a stray slower than that slips by): one re-ask each, never the decoy's
    for w in homes:
        assert [e["key"] for e in undo_lines(w)] == [f"@undo:{aid[w]}"], f"{w}: {undo_lines(w)}"
    bystander = [r for r in _jsonl(Path(homes["server"]) / "decisions.jsonl") if r["key"] == only_key]
    assert len(bystander) == 1 and bystander[0]["closed"] is None, f"the Mac's Clear all reached the server: {bystander}"
    assert ui.action("closeInbox")["ok"]
    for w, h in homes.items():  # nothing on either host tripped over a record (the fixture's own included)
        errs = [e for e in _jsonl(Path(h) / "diag" / "events.jsonl") if e.get("err") == "KeyError"]
        assert not errs, f"{w}: {errs}"
    print("ok  two hosts: Clear all closes each host's twin and re-ask in that host's decisions.jsonl")


# Settings › Ride animation, shorter than the 0.6 s default: the same animated ride (riding, rideNext, a press mid-ride), in a
# quarter of the time; the suite rides ~60 times
RIDE = ["-rideTime", "<real>0.15</real>"]  # typed: a bare 0.15 is a string, which `as? Double` drops


PROBE_JS = """(() => {
  document.getElementById('uitest-probe')?.remove();
  const box = document.createElement('div'), log = window.__probe = [];
  box.id = 'uitest-probe';
  box.style.cssText = 'position:fixed;left:40px;top:140px;z-index:99999;display:flex;gap:20px';
  for (const id of ['up-a', 'up-b', 'up-s']) {
    const el = box.appendChild(document.createElement('div'));
    el.id = id;
    el.style.cssText = 'width:100px;height:100px;background:#8888;overflow:auto';
    if (id === 'up-s') el.appendChild(document.createElement('div')).style.cssText = 'width:400px;height:1000px';
    for (const t of ['pointerover', 'pointerout', 'mouseenter', 'mouseleave', 'wheel', 'mousedown', 'mousemove', 'mouseup', 'click', 'dragstart'])
      el.addEventListener(t, e => log.push({id, t, shift: e.shiftKey, b: e.buttons, dx: e.deltaX || 0, dy: e.deltaY || 0, x: e.clientX, y: e.clientY}), {passive: true});
  }
  document.body.appendChild(box);
  // The DOM can receive wheel events before WebKit commits its new scroll layer.
  requestAnimationFrame(() => requestAnimationFrame(() => { box.dataset.painted = 'yes' }));
  return true;
})()"""


def probe_seen(ui: uitest.UITestSession, pred: str, what: str) -> list:
    """Wait for a probe event matching pred (a JS expression over e: {id, t, shift, dx, dy, x, y}); the matching events."""
    try:
        return ui.wait_for("dashboard", f"(() => {{ const m = window.__probe.filter(e => {pred}); return m.length ? m : null }})()", timeout=5)
    except TimeoutError:
        raise AssertionError(f"{what}: no probe event ({pred}); saw {ui.eval('dashboard', 'JSON.stringify(window.__probe)')['result']}") from None


def verify_native_pointer(ui: uitest.UITestSession) -> None:
    """The background harness's hover, wheel, modifier drag and ⌃ key reach WebKit as the user's would, the window never key:
    nativeHover's move gives :hover and pointerover with no button down, no press, click or drag (and, moved off by dx,
    pointerout; leave, mouseleave); nativeWheel's wheel event lands on the element under the selector's centre with the
    page's deltas (dy > 0: down) and scrolls it; a ⇧ nativeDrag holds shiftKey from the press to the release (a plain one
    doesn't); nativeKey's ctrl gives ctrlKey."""
    hover = "(id) => document.getElementById(id).matches(':hover')"
    assert ui.eval("dashboard", PROBE_JS)["result"] is True
    try:
        ui.wait_for("dashboard", "document.getElementById('uitest-probe').dataset.painted === 'yes'", timeout=5)
        ui.wait_for("dashboard", """(() => {
          const s = document.getElementById('up-s');
          return s.scrollHeight > s.clientHeight && s.scrollWidth > s.clientWidth;
        })()""", timeout=5)
        assert ui.native_hover("dashboard", "#up-a")["ok"]
        probe_seen(ui, "e.id === 'up-a' && e.t === 'pointerover'", "a hover onto #up-a")
        ui.wait_for("dashboard", f"({hover})('up-a')", timeout=5)
        pressed = ui.eval("dashboard", "JSON.stringify(window.__probe.filter(e => e.b || /^(mousedown|mouseup|click|dragstart)$/.test(e.t)))")["result"]
        assert pressed == "[]", f"a hover pressed the button: {pressed}"
        print("ok  nativeHover: pointerover and :hover on the element under the pointer, no button, in the background")
        assert ui.native_hover("dashboard", "#up-a", dx=120)["ok"]  # 100 wide, a 20 gap: #up-b's centre
        probe_seen(ui, "e.id === 'up-a' && e.t === 'pointerout'", "moved off #up-a by dx")
        ui.wait_for("dashboard", f"({hover})('up-b') && !({hover})('up-a')", timeout=5)
        assert ui.native_hover("dashboard", leave=True)["ok"]
        probe_seen(ui, "e.id === 'up-b' && e.t === 'mouseleave'", "--leave off the page")
        ui.wait_for("dashboard", f"!({hover})('up-b')", timeout=5)
        print("ok  nativeHover dx moves it off onto its neighbour (pointerout); leave takes it off the page (mouseleave)")

        assert ui.native_hover("dashboard", "#up-s")["ok"]  # settle the pointer over the scroll target before turning the wheel
        ui.wait_for("dashboard", f"({hover})('up-s')", timeout=5)
        r = ui.native_wheel("dashboard", "#up-s", dy=120)
        assert r["ok"], r
        down = probe_seen(ui, "e.id === 'up-s' && e.t === 'wheel'", "a wheel over #up-s")
        assert all(e["dy"] > 0 and e["dx"] == 0 for e in down), f"dy 120 should scroll down: {down}"
        assert abs(down[0]["x"] - r["x"]) <= 1 and abs(down[0]["y"] - r["y"]) <= 1, f"the wheel landed off the selector's centre: {down[0]} vs {r}"
        ui.wait_for("dashboard", "document.getElementById('up-s').scrollTop > 0", timeout=5)
        assert ui.native_wheel("dashboard", "#up-s", dx=80)["ok"]
        rightward = probe_seen(ui, "e.id === 'up-s' && e.t === 'wheel' && e.dx > 0", "a wheel right over #up-s")
        assert all(e["dy"] == 0 for e in rightward), f"dx 80 should scroll only horizontally: {rightward}"
        right = ui.wait_for("dashboard", """(() => {
          const x = document.getElementById('up-s').scrollLeft, prev = window.__wheelRightSample;
          if (!prev || prev.x !== x) { window.__wheelRightSample = {x, at: Date.now()}; return false }
          return x > 0 && Date.now() - prev.at >= 150 ? x : false;
        })()""", timeout=5)
        assert ui.native_wheel("dashboard", "#up-s", dx=-40, mods=("shift",))["ok"]
        left = probe_seen(ui, "e.id === 'up-s' && e.t === 'wheel' && e.dx < 0", "a ⇧ wheel left over #up-s")
        assert all(e["shift"] for e in left), f"⇧ not held on the wheel: {left}"
        ui.wait_for("dashboard", f"document.getElementById('up-s').scrollLeft < {right}", timeout=5)
        tiny = ui.native_wheel("dashboard", "#up-s", dy=0.25)
        assert not tiny["ok"] and "no wheel turn" in tiny["error"], f"a sub-pixel wheel rounds to no turn: refused, not ok: {tiny}"
        print(f"ok  nativeWheel: wheel at the selector's centre, deltaY {down[0]['dy']} for dy 120 (it scrolls), ⇧ and deltaX < 0 for dx -40; dy 0.25 refused")

        for mods, shift in (((), False), (("shift",), True)):
            ui.eval("dashboard", "(() => { window.__probe.length = 0; return true })()")
            assert ui.native_drag("dashboard", "#up-a", 30, mods=mods)["ok"]
            probe_seen(ui, "e.id === 'up-a' && e.t === 'mouseup'", f"a {mods} drag's release")
            seen = ui.eval("dashboard", "window.__probe.filter(e => /^mouse(down|move|up)$/.test(e.t)).map(e => [e.t, e.shift])")["result"]
            assert {"mousedown", "mousemove", "mouseup"} <= {t for t, _ in seen}, f"a {mods} drag: a press, a move and a release: {seen}"
            assert all(s is shift for _, s in seen), f"a {mods} drag: shiftKey not {shift} throughout: {seen}"
        print("ok  nativeDrag mods: ⇧ held on the press, the moves and the release (a plain drag none)")
        assert ui.native_drag("dashboard", "#up-a", 10, hold=True)["ok"]
        try:  # raw requests: the Python builders refuse these before they're sent
            r = uitest.rpc(ui.socket_path, {"cmd": "nativeDrag", "target": "dashboard", "dy": 10, "hold": True, "mods": ["shift"]})
            assert not r["ok"] and "keeps its press's mods" in r["error"], f"a carry-on's mods were dropped unseen: {r}"
        finally:
            ui.eval("dashboard", "(() => { window.__probe.length = 0; return true })()")
            released = ui.native_drag("dashboard", None, 0)  # not asserted here: a failure in finally would hide the one above
        assert released["ok"], f"the held drag released: {released}"
        probe_seen(ui, "e.id === 'up-a' && e.t === 'mouseup'", "the held drag's release")
        ui.eval("dashboard", "(() => { window.__probe.length = 0; return true })()")
        assert ui.native_drag("dashboard", "#up-a", 10, dx=20)["ok"]
        up = probe_seen(ui, "e.id === 'up-a' && e.t === 'mouseup'", "a dx/dy drag's release")[-1]
        down = probe_seen(ui, "e.id === 'up-a' && e.t === 'mousedown'", "a dx/dy drag's press")[0]
        assert abs((up["x"] - down["x"]) - 20) <= 1 and abs((up["y"] - down["y"]) - 10) <= 1, (down, up)
        r = uitest.rpc(ui.socket_path, {"cmd": "nativeDrag", "target": "dashboard", "selector": "#up-a", "dx": 1e20})
        assert not r["ok"] and "out of range" in r["error"], f"an out-of-range drag dx wasn't refused: {r}"
        r = uitest.rpc(ui.socket_path, {"cmd": "nativeHover", "target": "dashboard", "leave": True, "selector": "#up-a"})
        assert not r["ok"] and "leave goes off the page" in r["error"], f"leave dropped its selector unseen: {r}"
        print("ok  nativeDrag moves dx/dy accurately; refused, not dropped: mods on a carried-on drag, huge dx, a selector with leave")

        ui.eval("dashboard", "(() => { addEventListener('keydown', window.__probeKey = e => window.__probe.push({t: 'key', key: e.key, ctrl: e.ctrlKey}), true); return true })()")
        k = ui.key("dashboard", "x", ctrl=True)
        assert k["ok"] and k["ctrl"] and "focus" not in k, k
        probe_seen(ui, "e.t === 'key' && e.key === 'x' && e.ctrl", "a ⌃x key")
        print("ok  nativeKey ctrl: ctrlKey on the page's keydown, in the background")
    finally:
        ui.native_hover("dashboard", leave=True)  # the pointer off the page: nothing left under it takes :hover once the probe goes
        ui.eval("dashboard", "(() => { document.getElementById('uitest-probe')?.remove(); removeEventListener('keydown', window.__probeKey, true); return true })()")


SEED_PLAIN = "import sys, decisions; print(decisions.asked(sys.argv[1], 'ping', sys.argv[2], [sys.argv[3]], 'agent-waiting'))"
RESOLVE = "import sys, decisions; decisions.resolve(sys.argv[1], sys.argv[2])"


def verify_answer_round_trip(ui: uitest.UITestSession) -> None:
    """A Full send answer through the real app (Core.answer → decisions.py answer on the host that asked → mc.answerState): one
    whose question its host closed meanwhile comes back stale and stays unrecorded; one that can't reach the server comes back
    failed with the question waiting again, and its Retry lands in the server's decisions.jsonl after Sending and Sent."""
    meta = json.loads((ui.root / "dual-host.json").read_text())
    homes = {"local": meta["local_home"], "server": meta["remote_home"]}
    assert ui.wait_for("dashboard", "typeof mc === 'object' && !!mc.answerState && !!ui.raw", timeout=30)  # on its own, the page may not be up yet
    assert ui.eval("dashboard", "(() => { const f = mc.answerState; window.__ans = []; mc.answerState = r => { window.__ans.push([r.state, (r.ws || []).join(), Date.now()]); "
                   "return f(r) }; return true })()")["result"]

    def ask(who: str, ws: str, said: str, key: str) -> str:
        rid = _in_home(homes[who], SEED_PLAIN, said, key, ws).strip()
        with open(Path(homes[who]) / "outbox.jsonl", "a") as f:
            f.write(json.dumps({"ts": time.time(), "record": rid, "text": f"{said}\nOptions: Keep them | Leave it", "key": key, "ws": [ws]}) + "\n")
        ui.wait_for("dashboard", f"(ui.bell.asked || []).some(q => q.text === {json.dumps(said)})", timeout=20)
        return rid

    def answer(said: str) -> None:
        q = f"(ui.bell.asked || []).find(q => q.text === {json.dumps(said)})"
        assert ui.eval("dashboard", f"(q => !!q && (ansPost(q, 'Keep them'), true))({q})")["result"]

    def states(ws: str) -> list[str]:
        return [s for s, w, _ in ui.eval("dashboard", "window.__ans")["result"] if w == ws]

    def record(who: str, rid: str) -> dict:
        return next(r for r in _jsonl(Path(homes[who]) / "decisions.jsonl") if r["id"] == rid)

    said = "local-auth: keep the old assertions and re-run the gate?"
    rid = ask("local", "local-auth", said, "@ans-stale")
    _in_home(homes["local"], RESOLVE, "@ans-stale", "now working: Rebase Branch")  # closed there, the app not told yet
    answer(said)
    ui.wait_for("dashboard", "(window.__ans || []).some(([s, w]) => s === 'stale' && w === 'local-auth')", timeout=20)
    assert states("local-auth") == ["sending", "stale"] and record("local", rid)["answer"] is None
    ui.wait_for("dashboard", f"!(ui.bell.asked || []).some(q => q.text === {json.dumps(said)})", timeout=10)  # closed here too, never offered again

    said = "remote-payments: keep the old assertions and re-run the gate?"
    rid = ask("server", "remote-payments", said, "@ans-retry")
    assert ui.ssh_toggle is not None
    ui.ssh_toggle.write_text("exit255\n")
    try:
        answer(said)
        ui.wait_for("dashboard", "(window.__ans || []).some(([s, w]) => s === 'failed' && w === 'remote-payments')", timeout=20)
    finally:
        ui.ssh_toggle.write_text("ok\n")
    ui.wait_for("dashboard", f"(ui.bell.asked || []).some(q => q.text === {json.dumps(said)})", timeout=10)  # waiting again, to Retry
    assert record("server", rid)["answer"] is None
    answer(said)
    deadline = time.time() + 20
    while record("server", rid)["answer"] != "Keep them" and time.time() < deadline:
        time.sleep(0.2)
    assert record("server", rid)["answer"] == "Keep them", "the Retry never reached the server"
    ui.wait_for("dashboard", "(window.__ans || []).filter(([s, w]) => w === 'remote-payments').length >= 4", timeout=20)
    got = [x for x in ui.eval("dashboard", "window.__ans")["result"] if x[1] == "remote-payments"]
    assert [s for s, _, _ in got][:4] == ["sending", "failed", "sending", "sent"], got
    print(f"ok  answers: stale comes back unrecorded; a failed one waits again and its Retry lands, Sent {got[3][2] - got[2][2]} ms after the click")


def verify_native_focus(ui: uitest.UITestSession) -> None:
    """Background is the default (document.hasFocus() false); a key with focus: true, opt-in, first makes the app active and
    the window key from the background, so the page has focus, and its reply's "focus" says so; the focus RPC reports the
    same. Run last: it steals focus from every other app, other --uitest slots too, and leaves the app a regular one."""
    assert ui.eval("dashboard", "document.hasFocus()")["result"] is False, "a --uitest window had focus before it was asked to"
    k = ui.key("dashboard", "escape", focus=True)
    assert k["ok"] and k["key"] == "escape" and set(k["focus"]) == {"active", "key"}, k
    if not k["focus"]["active"]:
        print(f"skip focus: macOS didn't make the app active (a locked screen?): {k}")  # UNPROVEN
        return
    assert k["focus"]["key"] is True, f"the app went active but Center's window isn't key: {k}"
    ui.wait_for("dashboard", "document.hasFocus()", timeout=5)
    r = ui.focus("dashboard")
    assert r["ok"] and r["active"] is True and r["key"] is True, r
    print("ok  focus: a key with focus: true makes the app active and Center's window key from the background (document.hasFocus()); the focus RPC reports both")


def verify_dual_host(binary: Path) -> None:
    # A Mac whose greenlight runs on a server: both hosts' streams through the real App (#318's one feed)
    with uitest.UITestSession(fixture="dual-host", binary=binary, server=True) as ui3:
        verify_two_host_feed(ui3)
        verify_two_host_inbox(ui3)
        verify_answer_round_trip(ui3)
        verify_chief_acts(ui3, "remote-payments", uitest.DUAL_HOST_REMOTE)  # Chief on the server, the app here
        verify_chief_acts(ui3, "local-auth")  # and that Chief in a terminal on this Mac


def verify_gone(*sessions: tuple[int, str, Path]) -> None:
    """Clean teardown killed each session's isolated tmux server, process and tempdir."""
    for pid, sock, _ in sessions:
        check = subprocess.run(["tmux", "-L", sock, "list-sessions"], capture_output=True, text=True)
        assert check.returncode != 0, f"isolated tmux server {sock} survived stop()"
        assert_process_gone(pid)
    time.sleep(0.5)
    leaked = [str(root) for _, _, root in sessions if root.exists()]
    assert not leaked, f"leaked uitest tempdirs: {leaked}"
    print("ok  isolated tmux servers, child processes & temp directories cleaned up")


def floors(binary: Path, shot_dir: Path) -> None:
    """Terminal, floors, chat and the queue; then Full send's board and the two-host app."""
    with uitest.UITestSession(fixture="default", binary=binary, args=RIDE) as ui1:
        # 1. Terminal: Pipe -> Basement, PTY round-trip, ⌘J palette, multi-tab ops, openWorkspace
        verify_terminal_pty_and_tabs(ui1, shot_dir)
        verify_card_keys(ui1, shot_dir)

        # 2. Ride up to Greenlight Center (dashboard.html + SwiftUI Chat) and verify live dash.py snapshot
        r = ui1.action("floor", to="center")
        assert r["ok"] and r["upstairs"], r
        ui1.wait_for("dashboard", "document.querySelectorAll('#main .cell').length >= 2", timeout=15)
        names = ui1.eval("dashboard", "[...document.querySelectorAll('#main .cell')].map(e => e.dataset.name)")
        assert names["ok"] and set(names["result"]) >= {"fix-auth", "add-metrics"}, names
        s_center = shot_dir / "center.png"
        r = ui1.screenshot(s_center, window="dashboard")
        assert r["ok"], r
        assert_png(s_center)
        print(f"ok  Greenlight Center rendered live dash.py pucks & captured screenshot ({r['width']}x{r['height']}, {r['bytes']} bytes)")

        verify_floor_handoff(ui1)
        verify_floor_ways(ui1)
        verify_real_clicks(ui1)
        verify_glance_triggers(ui1, shot_dir)
        verify_native_keys(ui1)
        verify_refresh_keys(ui1)
        verify_composer_keeps_keys(ui1)
        verify_queue_keeps_composer_keys(ui1)
        verify_queue_mid_ride(ui1)
        verify_away_hours(ui1)
        verify_morning_brief(ui1)
        verify_all_clear_until(ui1, shot_dir)
        verify_silence_promise(ui1, shot_dir)
        verify_tell_me_when(ui1, shot_dir)
        verify_coming_back(ui1, shot_dir)
        verify_window_floor_bars(ui1)
        verify_trees_and_ride_queues(ui1)
        verify_native_stats(ui1, shot_dir)

        # 3. Chat send -> stub reply -> clear -> toggleChat, plus Inbox ping -> confirm -> clear -> close
        verify_chat_and_inbox(ui1, shot_dir)
        verify_agent_resume(ui1)
        verify_chief_acts(ui1)
        verify_outside_idle_agent(ui1)
        verify_dashboard_min_width(ui1)
        verify_batch_keys(ui1)
        verify_trust_prompt(ui1, shot_dir)
        assert_clean_web(ui1, "ui1")
        gone = (int(ui1.ping()["pid"]), ui1.tmux_socket, ui1.root)
    verify_gone(gone)

    # Both fixtures run in the background. Join before the stack test takes focus.
    with (
        ThreadPoolExecutor(max_workers=1) as executor,
        uitest.UITestSession(fixture="default", binary=binary, args=["-AppleKeyboardUIMode", "2", *RIDE]) as ui3,
    ):
        dual_host = executor.submit(verify_dual_host, binary)
        assert ui3.action("floor", to="center")["ok"]
        ui3.wait_for("dashboard", "document.querySelectorAll('#main .cell').length >= 2", timeout=15)
        verify_board_click_modifiers(ui3, shot_dir)
        verify_fullsend_panel(ui3, shot_dir)
        verify_sheet_keeps_control(ui3)
        verify_settings_controls(ui3, shot_dir)
        verify_away_settings(ui3, shot_dir)
        verify_full_send_bar(ui3, shot_dir)
        verify_live_settings(ui3, shot_dir)
        assert_clean_web(ui3, "ui3")
        dual_host.result()


def settings(binary: Path, shot_dir: Path) -> None:
    """Settings and the app's own windows, beside an adversarial instance; then a stack's board clicks."""
    # Launch TWO concurrent instances simultaneously (default + adversarial) to verify parallel isolation
    with (
        uitest.UITestSession(fixture="default", binary=binary, args=RIDE) as ui1,
        uitest.UITestSession(fixture="adversarial", binary=binary, args=SAVED_NARROW_SETTINGS + LEGACY_SCROLLERS) as ui2,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        p1, p2 = ui1.ping(), ui2.ping()
        assert p1["ok"] and p2["ok"]
        assert p1["pid"] != p2["pid"]
        assert p1["tmuxSocket"] != p2["tmuxSocket"]
        assert p1["greenlightHome"] != p2["greenlightHome"]
        pid1, pid2 = int(p1["pid"]), int(p2["pid"])
        print(f"ok  two parallel --uitest instances running (pids {pid1}, {pid2})")
        assert ui1.action("floor", to="center")["upstairs"]
        ui1.wait_for("dashboard", "document.querySelectorAll('#main .cell').length >= 2", timeout=15)

        # 4. Viewport resize (small/large) + rescan + Settings open/close
        verify_resize_rescan_and_settings(ui1, shot_dir)
        verify_bug_report(ui1, shot_dir)
        verify_setup(ui1, shot_dir)
        verify_update(ui1, shot_dir)
        verify_gemini_settings(ui1, shot_dir)
        verify_repo_config_typing(ui1, shot_dir)
        verify_repo_config_layered_edit(ui1, shot_dir)
        # The two Settings passes use separate app instances and can overlap.
        primary_settings = executor.submit(verify_settings_fit, ui1, shot_dir)

        # 5. Second concurrent instance (adversarial XSS fixture): saved 620pt Settings frame + always-on scroll bars,
        # then real macOS WKWebView stays clean & localStorage is isolated (running Settings first lets dash.py finish before stop)
        assert ui2.action("openSettings")["ok"]  # its frame was saved 620 wide, under the old minimum (#372)
        assert ui2.state()["windows"]["settings"]["width"] == SETTINGS_MIN_W, ui2.state()["windows"]["settings"]
        left2 = settings_panes_fit(ui2, "always-on scroll bars")
        verify_repo_subviews(ui2, left2, None, "always-on scroll bars")
        assert ui2.action("setAppearance", to="system")["ok"]
        assert ui2.action("closeSettings")["ok"]
        print(f"ok  Settings fits at {SETTINGS_MIN_W}pt with always-on scroll bars: every pane and Repositories sub-views, light and dark")
        primary_settings.result()
        verify_shared_frame(ui1)
        if os.environ.get("UITEST_FULLSCREEN"):  # opt in: it takes over the display's Spaces
            verify_shared_full_screen(ui1)
        ui1.eval("dashboard", "localStorage.setItem('uitest_iso', 'from_ui1')")
        r = ui2.action("floor", to="center")
        assert r["ok"], r
        ui2.wait_for("dashboard", "document.querySelectorAll('#main .cell').length >= 1", timeout=15)
        iso = ui2.eval("dashboard", "localStorage.getItem('uitest_iso')")
        assert iso["ok"] and iso["result"] is None, f"localStorage leaked across --uitest instances: {iso}"
        pwn = ui2.eval("dashboard", "window.__pwned || null")
        assert pwn["ok"] and pwn["result"] is None, f"XSS executed in real WKWebView: {pwn}"
        # Opening a workspace whose name fails App.swift's shell-safe regex must error cleanly, never spin forever
        ui2.eval("dashboard", "(() => { const p = ui.snap.pucks[0]; openPage(p.name); return p.name; })()")
        ui2.wait_for("dashboard", "Boolean(ui.page && !ui.page.loading && ui.page.resp && ui.page.resp.error)", timeout=8)
        ui2.wait_for("dashboard", "Boolean(askOf(pagePuck()) && !askOf(pagePuck()).loading && askOf(pagePuck()).err)", timeout=8)
        print("ok  invalid workspace name returns error cleanly instead of hanging page/ask")

        # 6. Exercise clearErrors RPC and verify zero webErrors and zero consoleErrors in both instances
        assert_clean_web(ui1, "ui1")
        assert_clean_web(ui2, "ui2")
        assert ui1.action("clearErrors")["ok"]
        assert_clean_web(ui1, "ui1-after-clear")
        print(f"ok  zero WKWebView page/console errors across both parallel instances (shots in {shot_dir})")
        gone = ((pid1, ui1.tmux_socket, ui1.root), (pid2, ui2.tmux_socket, ui2.root))
    verify_gone(*gone)

    # 9. #419's board-click edges natively: a stack hub, a double-click, a row's Answer button
    with uitest.UITestSession(fixture="stack", binary=binary, args=RIDE) as ui4:
        assert ui4.action("floor", to="center")["ok"]
        verify_board_click_edges(ui4, shot_dir)
        verify_native_pointer(ui4)
        verify_native_focus(ui4)  # last: it makes the app active
        assert_clean_web(ui4, "ui4")


PARTS = {"floors": floors, "settings": settings}  # CI runs each on its own Mac; no argument runs both


def main() -> None:
    parts = sys.argv[1:] or list(PARTS)
    assert set(parts) <= set(PARTS), f"unknown part in {parts}: {', '.join(PARTS)}"
    if sys.platform != "darwin":
        print("skip test_uitest.py (macOS only)")
        return

    shot_dir = Path(os.environ.get("UITEST_SHOT_DIR") or tempfile.mkdtemp(prefix="gl-uitest-shots-"))
    shot_dir.mkdir(parents=True, exist_ok=True)
    env_bin = os.environ.get("UITEST_BINARY", "").strip()
    binary = Path(env_bin) if env_bin and Path(env_bin).is_file() and os.access(env_bin, os.X_OK) else uitest.build_test_binary()
    for part in parts:
        PARTS[part](binary, shot_dir)
    print("all uitest checks passed")


if __name__ == "__main__":
    main()
