"""app/update.sh, the swap: with folders for apps and a stand-in for `open`."""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS's ps names a process by its path")


def bundle(at: Path, name: str, body: str) -> Path:
    exe = at / "Contents" / "MacOS" / "Greenlight"
    exe.parent.mkdir(parents=True)
    exe.write_text(name)
    (at / "body.sh").write_text(body)
    return at


@pytest.fixture
def box(tmp_path):
    """An installed app, a downloaded one, and an `open` that logs which it was asked for and runs its body.sh."""
    state = tmp_path / "state"
    state.mkdir()
    opener = tmp_path / "open"
    opener.write_text(f'#!/bin/sh\ncat "$1/Contents/MacOS/Greenlight" >> "{tmp_path}/opened"; echo >> "{tmp_path}/opened"\n'
                      f'STATE="{state}" sh "$1/body.sh"\n')
    opener.chmod(0o755)
    apps = tmp_path / "My Apps"
    return tmp_path, bundle(apps / "Greenlight.app", "old", ""), state, opener


def swap(box, new: Path, pid: int = 2 ** 22, timeout: float = 60):
    tmp, app, state, opener = box
    r = subprocess.run([str(ROOT / "app" / "update.sh"), str(pid), str(app), str(new), str(state), "7", str(opener)],
                       capture_output=True, text=True, timeout=timeout)
    opened = (tmp / "opened").read_text().split() if (tmp / "opened").exists() else []
    return r, (app / "Contents" / "MacOS" / "Greenlight").read_text(), opened, sorted(os.listdir(app.parent))


def test_a_good_update_takes_the_old_ones_place(box):
    new = bundle(box[0] / "dl" / "Greenlight.app", "new", 'echo 7 > "$STATE/launched"')
    (box[2] / "failed").write_text("6")
    r, now, opened, left = swap(box, new)
    assert (r.returncode, now, opened, left) == (0, "new", ["new"], ["Greenlight.app"]), r.stderr
    assert not (box[2] / "failed").exists()


def test_one_crash_is_tried_again(box):
    new = bundle(box[0] / "dl" / "Greenlight.app", "new", '[ -e "$STATE/once" ] && echo 7 > "$STATE/launched"; touch "$STATE/once"')
    r, now, opened, left = swap(box, new)
    assert (r.returncode, now, opened, left) == (0, "new", ["new", "new"], ["Greenlight.app"]), r.stderr


def test_two_crashes_bring_the_old_one_back(box):
    (box[2] / "launched").write_text("6")  # an older build's word doesn't count
    r, now, opened, left = swap(box, bundle(box[0] / "dl" / "Greenlight.app", "new", "exit 1"))
    assert (r.returncode, now, opened, left) == (0, "old", ["new", "new", "old"], ["Greenlight.app"]), r.stderr
    assert (box[2] / "failed").read_text() == "7\n"


def test_a_slow_start_is_not_a_crash(box, monkeypatch):
    """It runs, and takes longer to say so than two crashes do. `ps` names it first of many: a reader that stops there breaks the pipe."""
    tmp, app, _, _ = box
    ps = tmp / "bin" / "ps"
    ps.parent.mkdir()
    ps.write_text(f"#!{sys.executable}\nprint({str(app / 'Contents/MacOS/Greenlight')!r})\nprint('/usr/libexec/something\\n' * 9000)\n")
    ps.chmod(0o755)
    monkeypatch.setenv("PATH", f"{ps.parent}:{os.environ['PATH']}")
    new = bundle(tmp / "dl" / "Greenlight.app", "new", '(sleep 13; echo 7 > "$STATE/launched") >/dev/null 2>&1 &')
    r, now, opened, left = swap(box, new)
    assert (r.returncode, now, opened, left) == (0, "new", ["new"], ["Greenlight.app"]), r.stderr


def test_it_waits_for_the_app_to_quit(box):
    new = bundle(box[0] / "dl" / "Greenlight.app", "new", 'echo 7 > "$STATE/launched"')
    p = subprocess.Popen(["sleep", "2"])
    t0 = time.monotonic()
    threading.Thread(target=p.wait).start()  # a zombie still answers kill -0
    _, now, _, _ = swap(box, new, pid=p.pid)
    assert now == "new" and time.monotonic() - t0 >= 1.9


def test_a_download_that_went_missing_leaves_the_old_one_open(box):
    r, now, opened, left = swap(box, box[0] / "nothing.app")
    assert (now, opened, left) == ("old", ["old"], ["Greenlight.app"]) and r.returncode


def test_a_run_cut_off_between_its_renames_is_put_right(box):
    app = box[1]
    app.rename(app.parent / ".Greenlight.app.old")
    r, now, opened, left = swap(box, box[0] / "nothing.app")
    assert (now, opened, left) == ("old", ["old"], ["Greenlight.app"]) and r.returncode
