"""The Basement's wheel against a real tmux: App.tmuxOpts (read out of App.swift) on a pty, fed what terminal.html sends.

tmux repaints only the last screen of a burst, so the page's own scrollback misses most output: the wheel has to reach
tmux's history. Skipped where there's no tmux.
"""
import base64
import contextlib
import fcntl
import json
import os
import re
import select
import shutil
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

import pytest

from pty_client import PtyClient

ROOT = Path(__file__).resolve().parent.parent
UP, DOWN = b"\x1b[<64;10;10M", b"\x1b[<65;10;10M"
EXIT, CLEAR = b"\x1b[<93;1;1M", b"\x1b[<92;1;1M"  # terminal.html's HIST_EXIT, HIST_CLEAR

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="no tmux")


def tmux_opts() -> list[str]:
    src = (ROOT / "app/Sources/App.swift").read_text()
    body = re.search(r"static let tmuxOpts = \[(.*?)\]\n", src, re.S).group(1)
    body = re.sub(r"//[^\n]*", "", body)
    return [re.sub(r"\\(.)", r"\1", s) for s in re.findall(r'"((?:[^"\\]|\\.)*)"', body)]


class Pane:
    def __init__(self, editor: str, sock: str = ""):
        self.sock = sock or f"gl-scroll-test-{os.getpid()}-{editor}"
        cmd = (f"exec tmux -L {self.sock} -f /dev/null start-server \\; "
               + " \\; ".join(tmux_opts()) + " \\; new-session -A -s s1 'PS1=\"$ \" exec /bin/sh -i'")
        self.client = PtyClient(cmd, EDITOR=editor)
        try:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
            # tmux can draw the prompt's trailing space by advancing the cursor: about 1 new pane in 75, and on reattach.
            self.out = self.client.read(30, until=b"$")
            deadline = time.monotonic() + 5
            while (x := self.fmt("#{cursor_x}")) != "2" and time.monotonic() < deadline:
                self.pump(0.02)
            assert x == "2"
            assert self.tmux("capture-pane", "-p", "-t", "s1").splitlines()[-1] == "$"
        except BaseException:
            self.close()
            raise

    @property
    def fd(self):
        return self.client.fd

    def pump(self, secs: float) -> None:
        self.out += self.client.read(secs)

    def fill_history(self, lines: int = 300, *, clear: bool = True) -> None:
        command = ("clear; " if clear else "") + f"seq 1 {lines}\r"
        os.write(self.fd, command.encode())
        # A repaint after clear can repeat the *old* prompt before seq has finished.
        expected = [str(lines), "$"]
        deadline = time.monotonic() + 5
        while True:
            self.pump(0.04)
            tail = self.tmux("capture-pane", "-p", "-t", "s1").splitlines()[-2:]
            if tail == expected or time.monotonic() >= deadline:
                assert tail == expected
                return

    def send(self, b: bytes, secs: float = 0.5) -> None:
        os.write(self.fd, b)
        self.pump(secs)

    def tmux(self, *a: str) -> str:
        return subprocess.run(["tmux", "-L", self.sock, *a], capture_output=True, text=True, timeout=10).stdout.strip()

    def fmt(self, f: str) -> str:
        return self.tmux("display", "-p", "-t", "s1", f)

    def close(self) -> None:
        try:
            subprocess.run(["tmux", "-L", self.sock, "kill-server"], capture_output=True, timeout=10)
        finally:
            self.client.close()


@pytest.fixture(params=["nano", "vim"])  # vim in $EDITOR: tmux would pick its vi table
def pane(request):
    p = Pane(request.param)
    yield p
    p.close()


def test_the_wheel_scrolls_tmux_history_a_line_at_a_time(pane):
    assert all(m in pane.out for m in (b"?1000h", b"?1006h")), "mouse on: the page sees the app asking for the mouse"
    pane.fill_history(300, clear=False)
    pane.send(UP * 10)
    assert pane.fmt("#{pane_in_mode} #{scroll_position}") == "1 9", "the first event enters copy-mode, the rest a line each"
    pane.send(DOWN * 4)
    assert pane.fmt("#{scroll_position}") == "5"
    pane.send(DOWN * 6)
    assert pane.fmt("#{pane_in_mode}") == "0", "down to the bottom leaves copy-mode"


def test_typing_after_a_wheel_up_leaves_copy_mode_and_reaches_the_shell(pane):
    pane.fill_history(100, clear=False)
    pane.send(UP * 3)
    assert pane.fmt("#{pane_in_mode}") == "1"
    pane.send(EXIT + b"echo TYPED\r", 0.8)
    assert pane.fmt("#{pane_in_mode}") == "0"
    assert "TYPED" in pane.tmux("capture-pane", "-p", "-t", "s1").splitlines()
    pane.send(EXIT + b"echo AGAIN\r", 0.8)
    lines = pane.tmux("capture-pane", "-p", "-t", "s1").splitlines()
    assert "AGAIN" in lines and not any("[<" in x for x in lines), "outside copy-mode the exit is a no-op"


def test_clear_drops_tmux_history(pane):
    pane.fill_history(100, clear=False)
    assert int(pane.fmt("#{history_size}")) > 50
    pane.send(UP * 2 + EXIT + CLEAR)
    assert pane.fmt("#{pane_in_mode} #{history_size}") == "0 0"


def test_the_alternate_screen_gets_arrow_keys(pane, tmp_path):
    got = tmp_path / "keys"
    pane.send(f"printf '\\033[?1049h'; od -c > {got}; printf '\\033[?1049l'\r".encode(), 0.8)
    assert pane.fmt("#{alternate_on}") == "1"
    pane.send(UP)
    assert pane.fmt("#{pane_in_mode}") == "0", "no copy-mode on the alternate screen"
    pane.send(b"\r\x04", 0.8)
    assert re.search(r"033\s+\[\s+A", got.read_text()), "the wheel arrived as ↑"


def test_a_reattach_leaves_copy_mode(pane):
    pane.fill_history(100, clear=False)
    pane.send(UP * 3)
    assert pane.fmt("#{pane_in_mode}") == "1"
    pane.tmux("detach-client", "-s", "s1")  # the app quits or reloads: the session lives on, still in copy-mode
    pane.pump(0.5)
    pane.client.close()
    with pytest.raises(ChildProcessError):
        os.waitpid(pane.client.pid, os.WNOHANG)
    again = Pane("nano", pane.sock)  # the next launch: new-session -A, and a page that sent no wheel up
    pane.client = again.client
    assert pane.fmt("#{pane_in_mode}") == "0"
    again.send(b"echo BACK\r", 0.8)
    assert "BACK" in pane.tmux("capture-pane", "-p", "-t", "s1").splitlines(), "the first keys reach the shell"


def test_the_page_and_the_app_agree_on_the_tmux_mark():
    swift = re.search(r'static let tmuxMark = "(.*?)"\n', (ROOT / "app/Sources/App.swift").read_text()).group(1)
    page = re.search(r'const TMUX_MARK = "(.*?)";', (ROOT / "app/terminal.html").read_text()).group(1)
    printed = swift.replace("\\\\", "\\").replace("\\033", "\x1b").replace("\\007", "\x07")  # printf's escapes
    assert printed == page.replace("\\x1b", "\x1b").replace("\\x07", "\x07")
    source = (ROOT / "app/Sources/App.swift").read_text()
    assert "unset TMUX; printf '\\(App.tmuxMark)'; " in source, "printed before attaching or starting tmux"
    assert "exec \\(App.tmux) start-server" in source, "our options apply before -A attaches a live session"


def test_the_page_and_the_app_agree_on_the_run_mark():
    swift = re.search(r'static let runMark = "(.*?)"\n', (ROOT / "app/Sources/App.swift").read_text()).group(1)
    page = re.search(r'const RUN_MARK = "(.*?)";', (ROOT / "app/terminal.html").read_text()).group(1)
    printed = swift.replace("\\\\", "\\").replace("\\033", "\x1b").replace("\\007", "\x07")  # printf's escapes
    assert printed == page.replace("\\x1b", "\x1b").replace("\\x07", "\x07")
    body = re.search(r"func paneCmd\(.*?\n    \}\n", (ROOT / "app/Sources/App.swift").read_text(), re.S).group(0)
    # one runMark, on every path: after the if/elif chain that saves the brief closes, just before this shell would run it
    assert body.count("printf '\\(App.runMark)'") == 1
    pinned = re.search(r'fi; "\s*\+\s*"printf \'\\\(App\.runMark\)\'; \[ -n \\"\$f\\" \] \|\|', body)
    assert pinned and 0 <= body.find('>| \\"$f\\"') < pinned.start(), "the mark after the brief is saved, on every path, before this shell would run it"


def test_pane_cmd_and_launch_skip_outer_login_shells_and_support_ssh_mux():
    src = (ROOT / "app/Sources/App.swift").read_text()
    body = re.search(r"func paneCmd\(.*?\n    \}\n", src, re.S).group(0)
    assert "App.fastPathPrefix" in body, "paneCmd prepends standard tool dirs so sh finds tmux without a login shell"
    assert "remoteShWrap(inner)" in body and '"exec $SHELL -lc "' not in body, "remote paneCmd uses remoteShWrap (sh -c), not a redundant login shell"
    launch = re.search(r"func paneLaunch\(.*?\n    \}\n", src, re.S).group(0)
    # remote panes: ssh, as sshBin (/usr/bin/ssh outside a uitest server session, CoreTests' sshBinary)
    assert '"/bin/sh"' in launch and launch.count("(sshBin, SshMux.") == 2
    cfg = (ROOT / "app/Sources/Config.swift").read_text()
    assert re.search(r'func sshBinary\(.*?"/usr/bin/ssh"\n\}', cfg, re.S), "sshBin is /usr/bin/ssh outside a uitest server session"
    assert "SshMux.slaveArgs" in launch and "SshMux.directArgs" in launch
    runtime_src = (ROOT / "app/Sources/SshMux.swift").read_text()
    assert "final class SshMux" in runtime_src and "NSWorkspace.didWakeNotification" in runtime_src and "NWPathMonitor" in runtime_src


# terminal.html's tmuxDrag: a press where the drag began, a drag report per cell, a release where it ended
def press(x: int, y: int) -> bytes:
    return f"\x1b[<0;{x};{y}M".encode()


def drag(x: int, y: int) -> bytes:
    return f"\x1b[<32;{x};{y}M".encode()


def release(x: int, y: int) -> bytes:
    return f"\x1b[<0;{x};{y}m".encode()


def let_go(pane: Pane) -> None:
    """A released drag's selection is held in copy-mode; the page's next click or key sends HIST_EXIT, which leaves it."""
    assert pane.fmt("#{pane_in_mode} #{selection_present}") == "1 1", "released: the selection is held"
    pane.send(EXIT)
    assert pane.fmt("#{pane_in_mode}") == "0", "a click or a key lets it go"


def copied(pane: Pane) -> str:
    m = re.findall(rb"\x1b\]52;[^;]*;([A-Za-z0-9+/=]*)(?:\x07|\x1b\\)", pane.out)
    assert m, "the copy reached the page as OSC 52"
    return __import__("base64").b64decode(m[-1]).decode()


def test_a_drag_selects_in_tmux_history_and_its_end_copies_to_the_page(pane):
    pane.fill_history()
    rows = pane.tmux("capture-pane", "-p", "-t", "s1").splitlines()  # rows[y - 1] is row y
    pane.send(press(1, 5) + drag(3, 6) + drag(3, 8))
    assert pane.fmt("#{pane_in_mode} #{selection_present}") == "1 1", "a drag starts a copy-mode selection"
    pane.send(release(3, 8))
    assert pane.fmt("#{pane_in_mode} #{selection_present}") == "1 1", "the drag's end copies and holds the selection"
    got = copied(pane).split("\n")
    assert got[:3] == rows[4:7] and got[3] in (rows[7][:2], rows[7][:3]), "from the press to the release (vi's includes its cell)"


def test_the_selection_stays_on_its_text_while_output_streams(pane):
    pane.send(b"clear; i=0; while [ $i -lt 400 ]; do i=$((i+1)); echo tick$i; sleep 0.01; done\r", 0.3)
    end = time.time() + 8  # rows 3 and 4 hold ticks before the press
    while not pane.tmux("capture-pane", "-p", "-t", "s1", "-S", "3", "-E", "3").startswith("tick") and time.time() < end:
        pane.pump(0.1)
    pane.send(press(1, 3) + drag(2, 3))
    end = time.time() + 8  # a tick every 10 ms keeps coming (slower on a busy host): till row 3 shows one 100+ ticks on
    while int(pane.fmt("#{history_size}")) <= 100 and time.time() < end:
        pane.pump(0.2)
    pane.send(drag(6, 4))
    pane.send(release(6, 4))
    first, second = copied(pane).splitlines()
    n = int(first.removeprefix("tick"))
    # to the release's column (tmux 3.4's vi takes the cell under it too)
    assert n < 60 and second in (f"tick{n + 1}"[:5], f"tick{n + 1}"[:6]), "the lines under the press, not what scrolled in meanwhile"
    assert int(pane.fmt("#{history_size}")) > 100


def test_the_wheel_mid_drag_and_the_edges_extend_the_selection_into_history(pane):
    pane.fill_history()
    pane.send(press(1, 10) + drag(2, 10))
    pane.send(UP * 20)
    assert int(pane.fmt("#{scroll_position}")) > 0
    pane.send(drag(2, 11))
    pane.send(release(2, 11))
    assert len(copied(pane).splitlines()) > 15, "the wheel extended it into the history"
    let_go(pane)
    pane.out = b""
    pane.send(press(1, 10) + drag(2, 10) + drag(2, 1), 1.0)  # dragged up to the top row: tmux scrolls on its own
    assert int(pane.fmt("#{scroll_position}")) > 5
    pane.send(release(2, 1))
    assert len(copied(pane).splitlines()) > 15
    let_go(pane)


def test_a_press_in_an_edge_row_nudged_inward_scrolls_nothing(pane):
    # tmux scrolls when a drag starts in its top or bottom row, so the page sends nothing while one stays in its press's
    # edge row (ghostty-web's own selection has it): the first report is the row it moved into
    pane.fill_history()
    for y, inward in ((1, 2), (24, 23)):
        pane.send(UP * 6 + DOWN * 2)  # scrolled into the history, so the bottom row could scroll down too
        assert pane.fmt("#{scroll_position}") == "3"
        pane.send(press(5, y) + drag(7, inward), 1.0)
        assert pane.fmt("#{scroll_position}") == "3", f"row {y}: only a move to the edge scrolls"
        pane.send(release(7, inward))
        let_go(pane)


def test_a_drag_selects_even_when_the_app_asked_for_the_mouse(pane, tmp_path):
    got = tmp_path / "in"
    pane.send(f"printf '\\033[?1000h\\033[?1006h'; seq 1 30; od -c > {got}\r".encode(), 1.0)
    pane.send(press(1, 5) + drag(3, 6))
    pane.send(release(3, 6))  # the page posts each report as the mouse moves: never all in one read
    assert copied(pane).removesuffix("\n") == "12\n13", "the selection is tmux's (3.4's vi adds the newline; the page drops it)"
    let_go(pane)  # else copy-mode eats the ^D and od never writes
    pane.send(b"\x04", 0.8)
    assert "[" not in got.read_text().replace("0000000", ""), "the app saw no clicks or drags"


def test_the_wheel_down_mid_drag_keeps_a_selection_begun_in_history(pane):
    # the wheel up enters copy-mode -e, which leaves at the bottom: a selection being dragged stops a line short of it
    pane.fill_history()
    pane.send(UP * 6)
    pane.send(press(1, 5) + drag(3, 8))
    pane.send(b"\x1b[<65;3;8M" * 8)
    assert pane.fmt("#{pane_in_mode} #{selection_present} #{scroll_position}") == "1 1 1"
    pane.send(release(3, 8))
    let_go(pane)
    assert len(copied(pane).splitlines()) == 8, "from the press to the release, 5 lines further down for the wheel"


def test_a_press_in_an_edge_row_then_the_wheel_scrolls_with_the_wheel(pane):
    # the page reports the drag a row in until the pointer leaves the press's edge row: one held in it, tmux would scroll on its own
    pane.fill_history()
    pane.send(press(5, 24) + drag(5, 23) + b"\x1b[<64;5;24M" * 10 + drag(6, 23), 1.5)
    assert pane.fmt("#{pane_in_mode} #{scroll_position}") == "1 10", "bottom row, wheel up: up it stays"
    pane.send(release(6, 24))
    assert len(copied(pane).splitlines()) > 10
    let_go(pane)
    pane.out = b""
    pane.send(UP * 6 + DOWN * 2)
    pane.send(press(5, 1) + drag(5, 2) + b"\x1b[<65;5;1M" * 2 + drag(6, 2), 1.5)
    assert pane.fmt("#{scroll_position}") == "1", "top row, wheel down: down it stays"
    pane.send(release(6, 1))
    let_go(pane)


def test_a_released_selection_stays_till_a_click_or_a_key_and_the_wheel_leaves_it_alone(pane):
    # the release copies without clearing (MouseDragEnd1Pane copy-pipe-no-clear, stop-selection): the text stays selected
    pane.fill_history()
    sel = "#{pane_in_mode} #{selection_present} #{selection_start_y} #{selection_end_y}"
    pane.send(press(1, 5) + drag(3, 6) + drag(3, 8))
    pane.send(release(3, 8))
    held = pane.fmt(sel)
    assert held.startswith("1 1 "), "released: still tmux's copy-mode, the selection drawn"
    assert len(copied(pane).splitlines()) == 4, "and copied"
    pane.send(UP * 3 + DOWN * 1)
    assert pane.fmt("#{scroll_position}") == "2", "the wheel scrolls (3 up, 1 down)"
    assert pane.fmt(sel) == held, "the selection's end stays put (stopped)"
    pane.out = b""
    pane.send(press(1, 10) + drag(4, 11))
    pane.send(release(4, 11))
    assert pane.fmt("#{pane_in_mode} #{selection_present}") == "1 1" and pane.fmt(sel) != held, "a new drag selects anew"
    assert len(copied(pane).splitlines()) == 2
    pane.send(EXIT + b"echo hi\r", 1.0)  # terminal.html's key (or click) after a drag: HIST_EXIT first
    assert pane.fmt("#{pane_in_mode}") == "0"
    assert pane.tmux("capture-pane", "-p", "-t", "s1").splitlines()[-2:] == ["hi", "$"], "the key reached the shell"


def test_greenlight_s_own_send_gets_through_a_kept_selection(pane, tmp_path, monkeypatch):
    # copy-mode's keys would eat ade_basement.send's Enter (emacs: unbound; vi: copy-pipe-and-cancel) or a menu pick
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import ade_basement

    monkeypatch.setattr(ade_basement, "TMUX_SOCKET", pane.sock)
    handle = pane.fmt("#{pane_id}")
    for text, enter in (("echo sent-brief", True), ("x", False)):
        pane.fill_history()
        pane.send(press(1, 5) + drag(3, 6) + drag(3, 8))
        pane.send(release(3, 8))
        assert pane.fmt("#{pane_in_mode} #{selection_present}") == "1 1", "kept"
        ade_basement.send(handle, text, enter)
        pane.pump(0.8)
        assert pane.fmt("#{pane_in_mode}") == "0", "the send left copy-mode first"
        shown = pane.tmux("capture-pane", "-p", "-t", "s1")
        assert ("sent-brief\n$" in shown) if enter else shown.rstrip().endswith("$ x"), shown[-200:]
        pane.send(b"\x15")  # ⌃U: a clean line for the next pass
    # to another agent's pane, scrolled up in copy-mode, while this one keeps a selection: the cancel is the other's alone
    # (a command `if -t` runs goes to the server's current pane: here this one, its client attached)
    pane.tmux("new-session", "-d", "-s", "other", "sh")
    pane.tmux("copy-mode", "-t", "other")
    pane.send(press(1, 5) + drag(3, 6) + drag(3, 8))
    pane.send(release(3, 8))
    ade_basement.send(pane.tmux("display", "-p", "-t", "other", "#{pane_id}"), "echo to-other", True)
    pane.pump(0.8)
    assert pane.tmux("display", "-p", "-t", "other", "#{pane_in_mode}") == "0", "the other left copy-mode"
    assert pane.fmt("#{pane_in_mode} #{selection_present}") == "1 1", "this one's selection is still kept"
    assert "to-other" in pane.tmux("capture-pane", "-p", "-t", "other")


BADGE = re.compile(rb"\[\d+/\d+\]")  # copy-mode's position indicator, top right


def test_a_drag_shows_no_position_badge_and_the_wheel_still_does(pane):
    # #458: a drag's copy-mode is a selection, not a trip into the history, so it draws no [0/N] over the top row
    pane.fill_history()
    pane.out = b""
    pane.send(press(1, 5) + drag(3, 6) + drag(3, 8))
    assert pane.fmt("#{pane_in_mode} #{selection_present}") == "1 1", "held: still tmux's copy-mode selection"
    # a selected row is padded to its full width with spaces, any other ends in an erase
    assert set(re.findall(rb"(28[234]) {70,}", pane.out)) == {b"282", b"283", b"284"}, "the selected rows were drawn, so the badge had its chance"
    # tmux 3.6 (Ubuntu 26.04's) drops the selection style's attributes, reverse included; 3.6a fixed it (tmux issue 4713)
    if pane.tmux("-V") != "tmux 3.6":
        assert b"\x1b[7m" in pane.out, "the selection is highlighted (mode-style reverse)"
    assert not BADGE.search(pane.out), "a held drag draws no position badge"
    pane.send(release(3, 8))
    let_go(pane)
    pane.out = b""
    pane.send(UP * 5)
    assert pane.fmt("#{pane_in_mode} #{scroll_position}") == "1 4"
    assert BADGE.search(pane.out), "the wheel scrolled into the history still shows where it is"


def test_a_links_url_reaches_the_page():
    """tmux forwards OSC 8 only to a client with the hyperlinks feature; without it the page gets a label and no URL."""
    if _tmux_version() < (3, 4):
        pytest.skip("tmux forwards links from 3.4")
    p = Pane("nano")
    try:
        p.send(b"printf '\\033]8;;https://example.org/%s\\033\\\\docs\\033]8;;\\033\\\\\\n' page\r")
        assert re.search(rb"\x1b\]8;[^;]*;https://example\.org/page(\x07|\x1b\\)docs", p.out)
    finally:
        p.close()


def test_a_wheel_event_that_arrives_in_two_pieces_still_scrolls():
    """With escape-time 0, tmux read the first piece as Escape and typed the rest into the shell."""
    p = Pane("nano")
    try:
        p.fill_history(100, clear=False)
        os.write(p.fd, UP[:1])
        time.sleep(0.005)
        p.send(UP[1:])
        assert p.fmt("#{pane_in_mode}") == "1"
        assert p.tmux("capture-pane", "-p", "-t", "s1").splitlines()[-1] == "$", "nothing was typed"
    finally:
        p.close()


def test_an_arrow_key_that_arrives_in_two_pieces_is_an_arrow():
    """An app that asked for application cursor keys gets ESC O A; with escape-time 0 it got Escape, then the letters [A."""
    p = Pane("nano")
    try:
        p.send(b"printf '\\033[?1h'; cat -v\r")
        os.write(p.fd, b"\x1b")
        time.sleep(0.005)
        p.send(b"[A\r")
        assert "^[OA" in p.tmux("capture-pane", "-p", "-t", "s1").splitlines()
    finally:
        p.close()


def test_a_new_pane_says_it_has_full_colour(monkeypatch):
    monkeypatch.delenv("COLORTERM", raising=False)  # ssh doesn't carry it
    p = Pane("nano")
    try:
        p.send(b"echo colour=$COLORTERM\r")
        assert "colour=truecolor" in p.tmux("capture-pane", "-p", "-t", "s1").splitlines()
    finally:
        p.close()


def test_server_opts_configured_once_apply_to_direct_new_session():
    """#201 local direct-tmux fast path: configure App.tmuxOpts once on start-server, then attach a
    second session via direct `tmux -L <sock> -f /dev/null new-session -A` without repeating tmuxOpts."""
    sock = f"gl-direct-once-{os.getpid()}"
    init_cmd = f"tmux -L {sock} -f /dev/null start-server \\; " + " \\; ".join(tmux_opts()) + " \\; new-session -d -s s1 '/bin/sh'"
    try:
        r = subprocess.run(["/bin/sh", "-c", init_cmd], capture_output=True, text=True, timeout=10)
        assert r.returncode == 0, r.stderr
        # Direct new-session with -N and without repeating any tmuxOpts (matches LocalTmux.directSessionArgs)
        direct_cmd = f"exec tmux -N -L {sock} -f /dev/null new-session -A -s s2 'PS1=\"$ \" exec /bin/sh -i'"
        client = PtyClient(direct_cmd, EDITOR="nano")
        try:
            fcntl.ioctl(client.fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
            out = client.read(30, until=b"$")
            assert all(m in out for m in (b"?1000h", b"?1006h")), "mouse tracking active from once-configured server"

            def tmux(*a: str) -> str:
                return subprocess.run(["tmux", "-L", sock, *a], capture_output=True, text=True, timeout=10).stdout.strip()

            os.write(client.fd, b"seq 1 120\r")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                client.read(0.05)
                if tmux("capture-pane", "-p", "-t", "s2").splitlines()[-2:] == ["120", "$"]:
                    break
            assert tmux("capture-pane", "-p", "-t", "s2").splitlines()[-2:] == ["120", "$"]

            # Wheel scroll + copy-mode exit work identically without per-pane tmuxOpts
            os.write(client.fd, UP * 6)
            client.read(0.4)
            assert tmux("display", "-p", "-t", "s2", "#{pane_in_mode} #{scroll_position}") == "1 5"
            os.write(client.fd, EXIT + b"echo DIRECT_OK\r")
            client.read(0.6)
            assert tmux("display", "-p", "-t", "s2", "#{pane_in_mode}") == "0"
            assert "DIRECT_OK" in tmux("capture-pane", "-p", "-t", "s2").splitlines()
            assert "reverse" in tmux("show-option", "-gv", "mode-style")
        finally:
            client.close()
    finally:
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True, timeout=10)


def _tmux_version() -> tuple[int, int]:
    out = subprocess.run(["tmux", "-V"], capture_output=True, text=True, timeout=5).stdout.strip()
    m = re.search(r"(\d+)\.(\d+)", out)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def _start_tmux(sock: str, opts: list[str], session: str) -> subprocess.CompletedProcess[str]:
    cmd = f"tmux -L {sock} -f /dev/null start-server \\; " + " \\; ".join(opts) + f" \\; new-session -d -s {session} '/bin/sh'"
    return subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, timeout=10)


def _kill_tmux(*socks: str) -> None:
    for s in socks:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["tmux", "-L", s, "kill-server"], capture_output=True, timeout=5)


class _BridgeStream:
    """Deadline-aware JSONL reader over a raw pipe fd so buffered lines are never missed by select()."""

    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.buf = b""

    def read_event(self, timeout: float = 5.0) -> tuple[str, dict | None]:
        end = time.monotonic() + timeout
        while True:
            if b"\n" in self.buf:
                line, self.buf = self.buf.split(b"\n", 1)
                return ("event", json.loads(line.decode("utf-8")))
            rem = end - time.monotonic()
            if rem <= 0:
                return ("timeout", None)
            if not select.select([self.fd], [], [], rem)[0]:
                return ("timeout", None)
            chunk = os.read(self.fd, 65536)
            if not chunk:
                return ("eof", None)
            self.buf += chunk


def _run_bridge_session(tmp_path: Path, sock: str, opts: list[str], session: str) -> None:
    env = os.environ | {"GREENLIGHT_HOME": str(tmp_path), "GREENLIGHT_TMUX_SOCKET": sock, "SHELL": "/bin/sh"}
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts/term_bridge.py")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0, env=env,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        stream = _BridgeStream(proc.stdout.fileno())
        kind, ready = stream.read_event(timeout=5.0)
        assert kind == "event" and ready is not None and ready.get("e") == "ready" and ready.get("tmux") is True, (kind, ready)
        for cmd in (
            {"op": "config", "tmux_opts": opts, "hooks": []},
            {"op": "open", "id": "0:1", "session": session, "cwd": str(tmp_path), "cols": 80, "rows": 24, "run": ""},
        ):
            proc.stdin.write((json.dumps(cmd) + "\n").encode("utf-8"))
        proc.stdin.flush()

        opened, sent, out_buf = False, False, b""
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            kind, ev = stream.read_event(timeout=max(0.05, deadline - time.monotonic()))
            assert kind == "event" and ev is not None, f"bridge {kind} before shell output (opened={opened}, sent={sent})"
            assert ev.get("e") != "exit", f"terminal exited immediately: {ev}"
            if ev.get("e") == "opened":
                opened = True
            elif ev.get("e") == "out":
                out_buf += base64.b64decode(ev["d"])
                if opened and not sent:
                    sent = True
                    # Computed marker so PTY echo of the typed command cannot satisfy the check
                    proc.stdin.write((json.dumps({"op": "in", "id": "0:1", "d": base64.b64encode(b"printf 'TMUX_COMPAT_%s\\n' OK\r").decode()}) + "\n").encode("utf-8"))
                    proc.stdin.flush()
                if b"TMUX_COMPAT_OK" in out_buf:
                    break
        assert opened and b"TMUX_COMPAT_OK" in out_buf, (opened, sent, out_buf[-200:])
        ls = subprocess.run(["tmux", "-L", sock, "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True, timeout=5)
        assert session in ls.stdout.splitlines(), ls.stderr
        ms = subprocess.run(["tmux", "-L", sock, "show-option", "-gv", "mode-style"], capture_output=True, text=True, timeout=5)
        assert "reverse" in ms.stdout, ms.stderr
    finally:
        for pipe in (proc.stdin, proc.stdout):
            if pipe is not None:
                with contextlib.suppress(OSError):
                    pipe.close()
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc.wait(timeout=3)
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc.wait(timeout=2)


def test_tmux_opts_survive_tmux_without_allow_passthrough():
    """#815: Ubuntu 22.04 ships tmux 3.2a, which has no allow-passthrough option (added in 3.3).
    `set -gq allow-passthrough on` must still enable it on tmux >= 3.3 and never abort startup when absent."""
    opts = tmux_opts()
    assert "set -gq allow-passthrough on" in opts

    pid = os.getpid()
    sock_on, sock_ctrl, sock_direct = f"gl-ap-on-{pid}", f"gl-ap-ctrl-{pid}", f"gl-ap-direct-{pid}"
    absent_opts = [o.replace("allow-passthrough", "allow-passthrough-absent") for o in opts]
    ctrl_opts = [o.replace("set -gq allow-passthrough on", "set -g allow-passthrough-absent on") for o in opts]
    try:
        # 1. Real App.tmuxOpts succeeds and enables allow-passthrough on tmux >= 3.3
        r_on = _start_tmux(sock_on, opts, "mc-on")
        assert r_on.returncode == 0, r_on.stderr
        if _tmux_version() >= (3, 3):
            ap = subprocess.run(["tmux", "-L", sock_on, "show-option", "-gv", "allow-passthrough"], capture_output=True, text=True, timeout=5)
            assert ap.stdout.strip() == "on", ap.stderr

        # 2. Control: without -q, an unknown option aborts start-server/new-session with exit 1
        r_ctrl = _start_tmux(sock_ctrl, ctrl_opts, "mc-ctrl")
        assert r_ctrl.returncode != 0 and "invalid option" in r_ctrl.stderr

        # 3. Direct paneCmd path: with -q, an absent allow-passthrough succeeds and applies later opts
        r_dir = _start_tmux(sock_direct, absent_opts, "mc-compat")
        assert r_dir.returncode == 0, r_dir.stderr
        ls = subprocess.run(["tmux", "-L", sock_direct, "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True, timeout=5)
        assert "mc-compat" in ls.stdout.splitlines(), ls.stderr
        ms = subprocess.run(["tmux", "-L", sock_direct, "show-option", "-gv", "mode-style"], capture_output=True, text=True, timeout=5)
        assert "reverse" in ms.stdout, ms.stderr
    finally:
        _kill_tmux(sock_on, sock_ctrl, sock_direct)


def test_term_bridge_tmux_opts_with_and_without_allow_passthrough(tmp_path):
    """#815: term_bridge.py opens a working shell with real App.tmuxOpts (setting allow-passthrough on tmux >= 3.3)
    and also when allow-passthrough is absent (tmux < 3.3)."""
    opts = tmux_opts()
    absent_opts = [o.replace("allow-passthrough", "allow-passthrough-absent") for o in opts]
    pid = os.getpid()
    sock_on, sock_absent = f"gl-ap-bon-{pid}", f"gl-ap-babs-{pid}"
    try:
        _run_bridge_session(tmp_path / "on", sock_on, opts, "mc-bridge-on")
        if _tmux_version() >= (3, 3):
            ap = subprocess.run(["tmux", "-L", sock_on, "show-option", "-gv", "allow-passthrough"], capture_output=True, text=True, timeout=5)
            assert ap.stdout.strip() == "on", ap.stderr
        _run_bridge_session(tmp_path / "absent", sock_absent, absent_opts, "mc-bridge-compat")
    finally:
        _kill_tmux(sock_on, sock_absent)
