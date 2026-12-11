"""Self-contained Mac capture supervisor. The bridge sends these functions to the execution host."""
from __future__ import annotations


def capture(folder, argv):
    import json
    import os
    import signal
    import subprocess
    from pathlib import Path

    dest = Path(folder)
    canceled = {"ok": False, "canceled": True}
    if (dest / "cancel").exists():
        return canceled
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True) as child:
        while True:
            try:
                stdout, stderr = child.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                if (dest / "cancel").exists() and child.poll() is None:
                    os.killpg(child.pid, signal.SIGTERM)
                    try:
                        child.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        os.killpg(child.pid, signal.SIGKILL)
                    return canceled
    try:
        return json.loads(stdout)
    except ValueError:
        return {"ok": False, "error": (stderr or stdout).decode(errors="replace")[:500] or "Capture returned no result"}


def remote_poll(folder, cancel, program, argv):
    """On SSH retry, read the same task. A lost acknowledgment cannot spawn a second capture."""
    import fcntl
    import json
    import subprocess
    import sys

    folder.mkdir(parents=True, exist_ok=True)
    if cancel:
        (folder / "cancel").touch()
    with (folder / "lease").open("a") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"active": True}
        result = folder / "result"
        if result.exists():
            return json.loads(result.read_text())
        if (folder / "started").exists():
            return {"ok": False, "error": "Capture exited without a result"}
        (folder / "started").touch()
        with (folder / "log").open("a") as log:
            subprocess.Popen([sys.executable, "-c", program, str(folder), *argv],
                             pass_fds=(lease.fileno(),), start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=log, stderr=log)
        return {"active": True}


def save_capture():
    import json
    import sys
    from pathlib import Path

    dest = Path(sys.argv[1])
    out = capture(dest, sys.argv[2:] + ["--out", str(dest)])
    (dest / "tmp").write_text(json.dumps(out))
    (dest / "tmp").replace(dest / "result")
