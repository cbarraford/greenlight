"""A tmux test client needs a controlling terminal and an owner to reap it."""
import contextlib
import errno
import os
import pty
import select
import signal
import time


class PtyClient:
    def __init__(self, command: str, **env: str):
        self.pid, self.fd = pty.fork()
        if not self.pid:
            try:
                os.environ.update(TERM="xterm-256color", PS1="$ ", SHELL="/bin/sh", ENV="/dev/null", **env)
                os.execvp("sh", ["sh", "-c", command])
            finally:
                os._exit(127)

    def read(self, seconds: float, *, until: bytes = b"") -> bytes:
        """Drain the PTY for an interval or until a shell prompt arrives, even across reads."""
        data = bytearray()
        deadline = time.monotonic() + seconds
        while (remaining := deadline - time.monotonic()) > 0:
            if not select.select([self.fd], [], [], remaining)[0]:
                break
            try:
                chunk = os.read(self.fd, 65536)
            except OSError as exc:
                if exc.errno == errno.EIO:  # Linux signals a closed slave with EIO.
                    break
                raise
            if not chunk:
                break
            data.extend(chunk)
            if until and until in data:
                return bytes(data)
        if until:
            raise AssertionError(f"PTY did not produce {until!r} in {seconds}s")
        return bytes(data)

    def close(self):
        """Detach this client only. Closing the PTY leaves its tmux server alive for reattachment."""
        if self.fd < 0:
            return
        os.close(self.fd)
        self.fd = -1
        deadline = time.monotonic() + 2
        with contextlib.suppress(ChildProcessError):
            while not os.waitpid(self.pid, os.WNOHANG)[0]:
                if time.monotonic() >= deadline:
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(self.pid, signal.SIGKILL)
                    os.waitpid(self.pid, 0)
                    break
                time.sleep(0.01)
