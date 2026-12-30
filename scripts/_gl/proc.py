"""Centralized subprocess runner with cross-process forge concurrency slots and retry/backoff.

Stdlib-only leaf module (Tier 0): must not import any top-level `scripts/*.py` module.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import random
import re
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from . import config_store, paths
from . import forge_limit
from . import glab_http
from .telemetry_gen import ERROR_CLASSES

TRANSIENT_RE = re.compile(
    r"\b50[0234]\b|bad gateway|service unavailable|gateway time-?out|timed? ?out|"
    r"connection (?:reset|refused)|unexpected EOF|TLS handshake",
    re.I,
)
RATE_LIMIT_RE = re.compile(
    r"too many requests|rate limit (?:exceeded|reached)|exceeded (?:a|the|your) (?:secondary )?rate limit|"
    r"secondary rate limit|API rate limit|requested too many times|(?:^|\s):\s*429\b",
    re.I,
)
# GitHub's hourly allowance is used up ("already" is GraphQL's wording): it resets up to an hour later, so no retry helps
HOURLY_LIMIT_RE = re.compile(r"API rate limit (?:already )?exceeded for ", re.I)
URL_RE = re.compile(r"(?<![a-z0-9+.-])[a-z][a-z0-9+.-]*://\S+?(?=:?(?:\s|$))", re.I)
FORGE_NAME_RE = re.compile(r"(?<![A-Za-z])'[^'\s]*'|\"[^\"\s]*\"|[!#]\d+\b")
REPO_PATH_RE = re.compile(r"(?<![\w.-])[\w.-]+(?:/[\w.-]+)+")
SCRUB_MAX_CHARS = 16384
OFFLINE_RE = re.compile(
    r"error connecting to|check your internet connection|"
    r"\b(?:GET|POST|PUT|PATCH|DELETE|HEAD)\s+\"?https?://\S+?\"?:\s.*\bEOF\s*$",
    re.I | re.M,
)
STATUS_CLASS: dict[int, str] = {
    401: "auth",
    404: "not_found",
    429: "rate_limit",
    500: "transient",
    502: "transient",
    503: "transient",
    504: "transient",
}
RETRY_AFTER_RE = re.compile(r"retry.?after\W{0,3}(\d{1,4})", re.I)
HTTP_STATUS_RE = re.compile(
    r"\bHTTP(?:/[\d.]+)?\s+([45]\d\d)\b|\bstatus(?:\s+code)?[:\s]+([45]\d\d)\b|"
    r"\b([45]\d\d)\s+(?:Too Many Requests|Bad Gateway|Service Unavailable|Gateway Time-?out|"
    r"Unauthori[sz]ed|Forbidden|Not Found|Conflict|Internal Server Error|Method Not Allowed|Gone|Bad Request|"
    r"Unprocessable Entity|Request Time-?out)\b|"
    r":\s*([45]\d\d)\s*\{",
    re.I,
)
FORGE_TOOLS: frozenset[str] = frozenset({"glab", "gh"})
RATE_LIMIT_TRIES = 6
RATE_LIMIT_MAX_WAIT = 30.0
RATE_LIMIT_BUDGET = 120.0
SLOT_BUSY_TRIES = 2

CLASS_RES: list[tuple[str, re.Pattern[str]]] = [(c, re.compile(p, re.I)) for c, p in ERROR_CLASSES]

_backoff: dict[str, float] = {"spent": 0.0}
_backoff_lock = threading.Lock()
_slots: dict[str, bool] = {"starved": False}


class SlotBusy(RuntimeError):
    """`forge_slot` waited out its timeout: the command never ran."""


def classify_error(err: Any) -> str:
    """Classify an exception or error string into a coarse diagnostic token."""
    if isinstance(err, OSError) and err.errno in (errno.ENOSPC, errno.EDQUOT):
        return "disk_full"
    text = f"{type(err).__name__}: {err}" if isinstance(err, BaseException) else str(err or "")
    return next((c for c, r in CLASS_RES if r.search(text)), "other")


_HOST_TOKEN_RE = re.compile(r"^[a-z0-9\[][a-z0-9._:\[\]-]*$")


def _normalize_host(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    h = re.sub(r"^https?://", "", raw.strip().lower()).rstrip("/")
    return h if h and _HOST_TOKEN_RE.fullmatch(h) else ""


def _flag_value(cmd: Sequence[str], *names: str) -> str:
    for i, a in enumerate(cmd):
        if a in names and i + 1 < len(cmd):
            return str(cmd[i + 1])
        for n in names:
            if a.startswith(f"{n}="):
                return str(a.split("=", 1)[1])
    return ""


def cmd_host(cmd: Sequence[str], tool: str, *, use_env: bool = False) -> str | None:
    """Target forge hostname for a `gh`/`glab` command, or None when using the CLI's default server."""
    if tool not in FORGE_TOOLS:
        return None
    if h := _normalize_host(_flag_value(cmd[1:], "--hostname")):
        return h
    repo = _flag_value(cmd[1:], "-R", "--repo")
    if repo.count("/") >= 2:
        first = _normalize_host(repo.split("/", 1)[0])
        if first and (tool == "gh" or "." in first or ":" in first or first == "localhost"):
            return first
        if first and tool == "glab":
            custom = config_store.config().get("forges")
            if isinstance(custom, dict) and any(_normalize_host(k) == first for k in custom):
                return first
    if use_env:
        env_vars = ("GH_HOST",) if tool == "gh" else ("GITLAB_HOST", "GITLAB_URI", "GL_HOST")
        for var in env_vars:
            if h := _normalize_host(os.environ.get(var, "")):
                return h
    return None


def cmd_error(
    msg: str,
    tool: str = "",
    msg_class: str | None = None,
    rc: int | None = None,
    err: str = "",
    host: str | None = None,
) -> RuntimeError:
    """RuntimeError carrying tool metadata (`_gl_tool`, `_gl_class`, `_gl_rc`, `_gl_err`, optional `_gl_host`)."""
    exc = RuntimeError(msg)
    exc._gl_tool = tool  # type: ignore[attr-defined]
    exc._gl_class = msg_class  # type: ignore[attr-defined]
    exc._gl_rc = rc  # type: ignore[attr-defined]
    exc._gl_err = err  # type: ignore[attr-defined]
    if host:
        exc._gl_host = host  # type: ignore[attr-defined]
    return exc


def retry_wait(i: int, err: str = "", rate_limited: bool = False) -> float:
    """Seconds before try i+2: exponential with jitter; a rate limit waits longer, honouring Retry-After, capped."""
    if not rate_limited:
        return 2 * 2 ** i + random.uniform(0, 0.5)
    m = RETRY_AFTER_RE.search(err or "")
    base = float(m[1]) if m else 5.0 * 2 ** i
    return min(RATE_LIMIT_MAX_WAIT, base + random.uniform(0, min(5.0, base / 2 + 1)))


def spend_backoff(secs: float) -> bool:
    """Take `secs` from this process's rate-limit budget; False when exhausted."""
    with _backoff_lock:
        if _backoff["spent"] + secs > RATE_LIMIT_BUDGET:
            return False
        _backoff["spent"] += secs
        return True


def scrub(err: str | None) -> str:
    """Remove URLs, quoted repo/branch names, and `!N`/`#N` refs from stderr before classification."""
    return FORGE_NAME_RE.sub(" ", URL_RE.sub(" ", (err or "")[:SCRUB_MAX_CHARS]))


def http_status(err: str | None) -> int | None:
    """Extract a 4xx/5xx HTTP status integer from tool stderr, or None."""
    m = HTTP_STATUS_RE.search(err or "")
    return int(next(g for g in m.groups() if g)) if m else None


def is_rate_limited(err: str | None) -> bool:
    """True when stderr indicates HTTP 429 or forge rate-limiting wording on `scrub(err)`."""
    bare = scrub(err)
    return http_status(bare) == 429 or bool(RATE_LIMIT_RE.search(bare))


def forge_class(err: str | None, *, class_res: Sequence[tuple[str, re.Pattern[str]]] | None = None) -> str:
    """Classify forge stderr from its HTTP status or wording (without URLs or repo names)."""
    raw = (err or "")[:SCRUB_MAX_CHARS]
    bare = scrub(raw)
    code = http_status(bare)
    if code in STATUS_CLASS:
        return STATUS_CLASS[code]
    if code and code >= 500:
        return "transient"
    if code == 408:
        return "timeout"
    if code and 400 <= code < 500 and code != 403:
        return "auth" if re.search(r"invalid_grant|invalid_token|bad credentials", URL_RE.sub(" ", raw), re.I) \
            else "rejected"
    if re.search(r"could not resolve to an? ", bare, re.I):
        return "not_found"
    words = REPO_PATH_RE.sub(" ", bare)
    if OFFLINE_RE.search(raw) or re.search(r"\bGOAWAY\b|stream error: stream ID", words):
        return "network"
    if is_rate_limited(raw):
        return "rate_limit"
    patterns = CLASS_RES if class_res is None else class_res
    return next((c for c, r in patterns if c != "rate_limit" and r.search(words)), "other")


def try_slot(slot_dir: Path, cap: int) -> int | None:
    """Acquire one of `cap` flock'd slot files without blocking; returns locked fd or None."""
    start = random.randrange(cap)
    for off in range(cap):
        fd = os.open(slot_dir / f"slot-{(start + off) % cap}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            os.close(fd)
        except BaseException:
            os.close(fd)
            raise
    return None


def _acquire_slot_fd(sdir: Path, eff_cap: int, tool: str, wait: float) -> int | None:
    t0, fd = time.monotonic(), None
    while fd is None:
        try:
            fd = try_slot(sdir, eff_cap)
        except OSError:
            return None
        if fd is not None:
            _slots["starved"] = False
            return fd
        if time.monotonic() - t0 > wait:
            raise SlotBusy(f"{tool}: all {eff_cap} forge slots busy for {wait:.0f}s")
        time.sleep(0.05)
    return None


@contextlib.contextmanager
def forge_slot(
    tool: str,
    wait: float = 60.0,
    *,
    cap: int | None = None,
    slot_dir: Path | None = None,
    ensure_dir: Callable[[], Any] | None = None,
):
    """Cross-process concurrency cap for `glab`/`gh` calls; released before any retry sleep."""
    if cap is None:
        raw_cap = config_store.config().get("forge_concurrency", 8) if tool in FORGE_TOOLS else 0
        eff_cap = int(raw_cap or 0)
    else:
        eff_cap = int(cap) if tool in FORGE_TOOLS else 0
    if eff_cap <= 0:
        yield
        return
    try:
        if ensure_dir is not None:
            ensure_dir()
        else:
            paths.ensure_home()
        sdir = paths.state_path("forge_slots") if slot_dir is None else slot_dir
        sdir.mkdir(parents=True, exist_ok=True)
    except OSError:
        yield
        return
    fd = _acquire_slot_fd(sdir, eff_cap, tool, wait)
    try:
        yield
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)


def _failed_try(p: subprocess.CompletedProcess[str], d: dict[str, Any]) -> tuple[str, str]:
    err = (p.stderr or p.stdout).strip()
    cls = forge_class(err)
    d.update(rc=p.returncode, msg_class=cls)
    if (code := http_status(err)) is not None:
        d["http_status"] = code
    return err, cls


def _classify_os_error(e: OSError, tool: str, cwd: Any, classify_exc: Callable[[BaseException], str]) -> str:
    gone_cwd = cwd is not None and not os.path.isdir(cwd)
    if gone_cwd:
        return "other"
    if tool in FORGE_TOOLS and isinstance(e, FileNotFoundError):
        return "missing"
    return classify_exc(e)


def _raise_if_held(cmd: Sequence[str], tool: str, span_d: dict[str, Any]) -> None:
    """Fail a GraphQL call at once, without sending it, while GitHub's hourly allowance is known to be used up."""
    host = forge_limit.graphql_host(cmd)
    if hold := forge_limit.held(host):
        err = f"API rate limit exceeded for this account until {forge_limit.clock(hold['reset'])} (not sent)"
        span_d.update(tries=0, held=True, msg_class="rate_limit")
        failure = cmd_error(f"{' '.join(cmd)}: {err}", tool=tool, msg_class="rate_limit", rc=1, err=err)
        failure._gl_host = host  # type: ignore[attr-defined]
        raise failure


def run_with_retries(
    cmd: Sequence[str],
    timeout: float | None = 120,
    tries: int = 1,
    d: dict[str, Any] | None = None,
    *,
    cwd: str | os.PathLike[str] | None = None,
    pass_fds: Sequence[int] = (),
    resolve_argv: Callable[[Sequence[str]], Sequence[str]] | None = None,
    slot_cm: Callable[..., Any] | None = None,
    retry_wait_fn: Callable[[int, str, bool], float] | None = None,
    classify_exc: Callable[[BaseException], str] | None = None,
    limit_tries: int = RATE_LIMIT_TRIES,
) -> str:
    """Run one command with retries, rate-limit backoff, and forge concurrency slots."""
    span_d: dict[str, Any] = {} if d is None else d
    tool = Path(cmd[0]).name
    fails = limited = busy = 0
    starved = _slots["starved"]
    slot_wait = min(float(timeout or 60), 5.0 if starved else 60.0)
    acquire_slot = forge_slot if slot_cm is None else slot_cm
    wait_fn = retry_wait if retry_wait_fn is None else retry_wait_fn
    exc_cls = classify_error if classify_exc is None else classify_exc
    _raise_if_held(cmd, tool, span_d)

    while True:
        span_d["tries"] = fails + limited + busy + 1
        span_d.pop("rc", None)
        span_d.pop("msg_class", None)
        span_d.pop("http_status", None)
        span_d.pop("via", None)
        try:
            with acquire_slot(tool, wait=slot_wait):
                _raise_if_held(cmd, tool, span_d)  # another worker may have been refused while this one waited
                p = None
                attempted_http = tool == "glab" and cwd is None and not pass_fds
                try_t0 = time.monotonic() if attempted_http else 0.0
                if attempted_http:
                    p = glab_http.try_request(cmd, timeout=timeout, resolve_argv=resolve_argv)
                if p is not None:
                    span_d["via"] = "http"
                else:
                    rem_timeout = timeout
                    if attempted_http and timeout is not None:
                        rem_timeout = timeout - (time.monotonic() - try_t0)
                        if rem_timeout <= 0:
                            raise subprocess.TimeoutExpired(list(cmd), timeout)
                    argv = resolve_argv(cmd) if resolve_argv is not None else list(cmd)
                    p = subprocess.run(
                        argv,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=rem_timeout,
                        cwd=cwd,
                        pass_fds=tuple(pass_fds or ()),
                    )
        except SlotBusy as e:
            busy += 1
            span_d["slot_busy"] = busy
            if busy >= (1 if starved else SLOT_BUSY_TRIES):
                _slots["starved"] = True
                span_d["msg_class"] = "busy"
                raise cmd_error(f"{' '.join(cmd)}: {e}", tool=tool, msg_class="busy", err=str(e)) from None
            continue
        except subprocess.TimeoutExpired as e:
            fails += 1
            if fails >= max(1, tries):
                e._gl_tool = tool  # type: ignore[attr-defined]
                raise
            time.sleep(wait_fn(fails - 1, "", False))
            continue
        except OSError as e:
            cls = _classify_os_error(e, tool, cwd, exc_cls)
            span_d.update(msg_class=cls)
            err_msg = e.strerror or type(e).__name__
            raise cmd_error(f"{cmd[0]}: {err_msg}", tool=tool, msg_class=cls, err=f"{tool}: {err_msg}") from None

        if p.returncode == 0:
            return p.stdout
        err, cls = _failed_try(p, span_d)
        failure = cmd_error(
            f"{' '.join(cmd)}: {err[:2000]}",
            tool=tool,
            msg_class=cls,
            rc=p.returncode,
            err=err[:2000],
            host=cmd_host(cmd, tool, use_env=True),
        )
        if tool in FORGE_TOOLS and is_rate_limited(err):
            limited += 1
            span_d["rate_limited_tries"] = limited
            wait = wait_fn(limited - 1, err, True)
            hourly = bool(HOURLY_LIMIT_RE.search(scrub(err)))
            if hourly or limited >= limit_tries or not spend_backoff(wait):
                span_d["backoff_spent"] = (not hourly and limited < limit_tries) or None
                span_d["msg_class"] = failure._gl_class = "rate_limit"  # type: ignore[attr-defined]
                if hourly:
                    forge_limit.note(cmd, resolve_argv)
                    failure._gl_host = forge_limit.graphql_host(cmd)  # type: ignore[attr-defined]
                raise failure
        else:
            fails += 1
            if fails >= max(1, tries) or not (
                TRANSIENT_RE.search(scrub(err))
                or (tool in FORGE_TOOLS and cls in ("transient", "timeout", "network"))
            ):
                raise failure
            wait = wait_fn(fails - 1, "", False)
        time.sleep(wait)


def run(
    cmd: Sequence[str],
    timeout: float | None = 120,
    tries: int = 1,
    cwd: str | os.PathLike[str] | None = None,
    pass_fds: Sequence[int] = (),
) -> str:
    """Run a command with centralized retry/backoff and cross-process forge concurrency caps."""
    return run_with_retries(cmd, timeout=timeout, tries=tries, cwd=cwd, pass_fds=pass_fds)


_PROC_PIDTBSDINFO = 3
_darwin_lib: Any = None
_darwin_bsdinfo_cls: Any = None


def _init_darwin_proc() -> tuple[Any, Any]:
    global _darwin_lib, _darwin_bsdinfo_cls
    if _darwin_lib is not None:
        return _darwin_lib, _darwin_bsdinfo_cls
    import ctypes  # noqa: PLC0415

    class _ProcBsdInfo(ctypes.Structure):
        _fields_ = [
            ("pbi_flags", ctypes.c_uint32),
            ("pbi_status", ctypes.c_uint32),
            ("pbi_xstatus", ctypes.c_uint32),
            ("pbi_pid", ctypes.c_uint32),
            ("pbi_ppid", ctypes.c_uint32),
            ("pbi_uid", ctypes.c_uint32),
            ("pbi_gid", ctypes.c_uint32),
            ("pbi_ruid", ctypes.c_uint32),
            ("pbi_rgid", ctypes.c_uint32),
            ("pbi_svuid", ctypes.c_uint32),
            ("pbi_svgid", ctypes.c_uint32),
            ("rfu_1", ctypes.c_uint32),
            ("pbi_comm", ctypes.c_char * 16),
            ("pbi_name", ctypes.c_char * 32),
            ("pbi_nfiles", ctypes.c_uint32),
            ("pbi_pgid", ctypes.c_uint32),
            ("pbi_pjobc", ctypes.c_uint32),
            ("e_tdev", ctypes.c_uint32),
            ("e_tpgid", ctypes.c_uint32),
            ("pbi_nice", ctypes.c_int32),
            ("pbi_start_tvsec", ctypes.c_uint64),
            ("pbi_start_tvusec", ctypes.c_uint64),
        ]

    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidinfo.restype = ctypes.c_int
    _darwin_lib, _darwin_bsdinfo_cls = lib, _ProcBsdInfo
    return lib, _ProcBsdInfo


def darwin_process_start(pid: int) -> str | None:
    """Fast macOS process birth identity via `proc_pidinfo` (~1 us, zero subprocess forks)."""
    import sys  # noqa: PLC0415

    if sys.platform != "darwin" or pid <= 0:
        return None
    try:
        import ctypes  # noqa: PLC0415

        lib, cls = _init_darwin_proc()
        info = cls()
        size = ctypes.sizeof(info)
        if lib.proc_pidinfo(int(pid), _PROC_PIDTBSDINFO, 0, ctypes.byref(info), size) == size:
            return f"{info.pbi_start_tvsec}.{info.pbi_start_tvusec:06d}"
    except (OSError, AttributeError, ValueError, TypeError):
        pass
    return None


def process_start(pid: int) -> str | None:
    """Process birth identity for verifying a PID marker despite PID reuse."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[19]
    except (OSError, IndexError):
        pass
    if birth := darwin_process_start(pid):
        return birth
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return None
    except (PermissionError, OSError, ValueError, TypeError):
        pass
    try:
        return subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        ).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None
