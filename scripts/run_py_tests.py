#!/usr/bin/env python3
"""Unified Python test runner for Greenlight (`make test-py`, `make coverage`, and CI).

Prevents the silent-pass trap where an agent writes a pytest-style `def test_*()` file
that exits 0 without running any assertions when executed as `python3 tests/test_foo.py`.

For every `tests/test_*.py` (excluding the app-launching `test_uitest*.py` suites unless `--include-ui`):
  - If the file defines top-level `def test_*` functions or `class Test*` / `unittest.TestCase`,
    execute it with `pytest -q` (and also run it as a standalone script if it defines an
    `if __name__ == "__main__":` entrypoint).
  - Otherwise, execute it directly as a standalone script (`python3 <file>`).
  - Syntax errors or empty test files fail loudly without aborting the remaining suites.
  - Run up to `--jobs` workers, each with its own tmux socket. Standalone scripts run separately.
    Parallel runs batch small pytest files and divide the longest suite into complementary selections.
    The whole run holds `host_test_lock` so a second `make test-py` here waits its turn.
  - Under `--coverage`, enables subprocess coverage (`COVERAGE_PROCESS_START` + temporary
    `sitecustomize.py`) so CLI subprocess invocations are measured automatically.
"""
import argparse
import ast
import contextlib
import fcntl
import importlib.util
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

os.environ.setdefault("GREENLIGHT_USAGE", "off")  # usage.py: tests never call the agents' usage APIs with your sign-ins

ROOT = Path(__file__).resolve().parent.parent


def is_ui_suite(name: str) -> bool:
    """True for app-launching macOS UI test suites (`test_uitest*.py` except unit tests)."""
    return name.startswith("test_uitest") and name != "test_uitest_unit.py"

def _is_main_guard(node):
    return isinstance(node, ast.If) and "__main__" in ast.unparse(node.test)


def classify_test_file(path):
    """Return 'pytest', 'script', 'both', or 'empty' for a Python test file."""
    tree = ast.parse(Path(path).read_text(), filename=str(path))
    has_pytest_items = False
    has_top_exec = False
    has_main = False
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith("test_"):
            has_pytest_items = True
        elif isinstance(node, ast.ClassDef):
            if node.name.startswith("Test") or any("TestCase" in ast.unparse(b) for b in node.bases):
                has_pytest_items = True
        elif _is_main_guard(node):
            has_main = True
            has_top_exec = True
        elif isinstance(node, ast.Assert | ast.Expr | ast.For | ast.With | ast.If | ast.Try):
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                continue  # module docstring
            has_top_exec = True
    if has_pytest_items and has_main:
        return "both"
    if has_pytest_items:
        return "pytest"
    return "script" if has_top_exec else "empty"


def _tool_prefix(needs_pytest=False, needs_cov=False):
    has_pytest = not needs_pytest or importlib.util.find_spec("pytest") is not None
    has_cov = not needs_cov or importlib.util.find_spec("coverage") is not None
    if has_pytest and has_cov:
        return [sys.executable]
    if shutil.which("uv"):
        pkgs = []
        if needs_pytest:
            pkgs.extend(["--with", "pytest"])
        if needs_cov:
            pkgs.extend(["--with", "coverage"])
        return ["uv", "run", "--no-project", *pkgs, "python"]
    return [sys.executable]


def _cov_rc_args():
    cfg = ROOT / "pyproject.toml"
    return ["--rcfile", str(cfg)] if cfg.is_file() else []


def pytest_cmd(files, use_cov=False):
    prefix = _tool_prefix(needs_pytest=True, needs_cov=use_cov)
    if use_cov:
        return [*prefix, "-m", "coverage", "run", *_cov_rc_args(), "--parallel-mode", "-m", "pytest", "-q", "-p", "no:cacheprovider", *[str(f) for f in files]]
    return [*prefix, "-m", "pytest", "-q", "-p", "no:cacheprovider", *[str(f) for f in files]]  # no shared .pytest_cache: files run side by side


def script_cmd(path, use_cov=False):
    prefix = _tool_prefix(needs_cov=use_cov)
    if use_cov:
        return [*prefix, "-m", "coverage", "run", *_cov_rc_args(), "--parallel-mode", str(path)]
    return [*prefix, str(path)]


def _prepare_cov_env(cov_dir: Path) -> dict[str, str]:
    """Build an env dict with subprocess coverage auto-start via a temporary sitecustomize.py."""
    site_dir = cov_dir / "site"
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "sitecustomize.py").write_text(
        "try:\n"
        "    import coverage\n"
        "    coverage.process_startup()\n"
        "except Exception:\n"
        "    pass\n"
    )
    cfg = ROOT / "pyproject.toml"
    env = dict(os.environ)
    env.pop("GREENLIGHT_ADE", None)
    env.pop("GREENLIGHT_TMUX_SOCKET", None)
    env["COVERAGE_FILE"] = str(cov_dir / ".coverage")
    if cfg.is_file():
        env["COVERAGE_PROCESS_START"] = str(cfg)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{site_dir}{os.pathsep}{existing_pp}" if existing_pp else str(site_dir)
    return env


def _rel(path):
    return str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)


LOCK_ENV = "GREENLIGHT_TEST_LOCK"  # set: this process tree already holds the host's test lock
_BROWSER_LOCK_TOKENS = ("page tests", "webkit", "chromium", "test-js", "js coverage", "browser")


def _host_ram_gb() -> float | None:
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        if pages > 0 and page_size > 0:
            return round((pages * page_size) / (1 << 30), 2)
    except (AttributeError, ValueError, OSError):
        pass
    return None


def _is_browser_label(label: str) -> bool:
    low = (label or "").lower()
    return any(tok in low for tok in _BROWSER_LOCK_TOKENS)


def default_lock_slots(label: str = "") -> int:
    """Concurrent host test-lock slots: 1 for browser suites, macOS, CI, or <32 GB RAM; up to 4 on high-core Linux."""
    with contextlib.suppress(ValueError):
        raw = os.environ.get("GREENLIGHT_TEST_LOCK_SLOTS", "").strip()
        if raw:
            return max(1, int(raw))
    if _is_browser_label(label):
        return 1
    if sys.platform != "linux" or os.environ.get("CI"):
        return 1
    cpus = os.cpu_count() or 1
    ram_gb = _host_ram_gb() or 0.0
    if cpus >= 16 and ram_gb >= 32.0:
        return min(4, max(2, cpus // 12))
    return 1


def _lock_path(slot: int = 0, browser: bool = False) -> Path:
    """One set of paths per account and host, whatever HOME, TMPDIR or GREENLIGHT_HOME a caller has (a terminal, an SSH
    try-out, the app, an agent's sandbox that writes only its workspace and /tmp): different ones never queue together."""
    suffix_name = "browser" if browser else (str(slot) if slot > 0 else "")
    raw = os.environ.get("GREENLIGHT_TEST_LOCK_FILE", "").strip()  # tests
    base = Path(raw) if raw else Path(f"/tmp/greenlight-test-run-{os.getuid()}.lock")  # noqa: S108
    return base if not suffix_name else base.with_name(f"{base.stem}-{suffix_name}{base.suffix}")


def _try_acquire_any_slot(n_slots: int, browser: bool = False):
    """Try non-blocking flock across slots 0..n_slots-1; return (fh, None) on win or (None, holder_desc)."""
    holder = ""
    for slot in range(n_slots):
        fh = _open_lock(_lock_path(slot, browser=browser))
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh, None
        except BlockingIOError:
            if not holder:
                fh.seek(0)
                holder = fh.read().strip() or "unknown"
            fh.close()
    return None, holder or "unknown"


def _open_lock(path):
    # O_APPEND: after the holder's truncate, its line lands at the start, not after a run of NULs
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        st = os.fstat(fd)
        # never another user's file, nor a hard link someone planted to one of ours (the holder truncates it)
        if st.st_uid != os.getuid() or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise PermissionError(f"{path} is not this account's own lock file")
        os.fchmod(fd, 0o600)  # an older one was 0644: another user could open it and hold the lock forever
        return os.fdopen(fd, "a+")
    except BaseException:
        os.close(fd)
        raise


@contextlib.contextmanager
def host_test_lock(label, slots: int = 1):
    """Queue local test runs on this host (`slots=1` serializes; high-core Linux Python runs pass `default_lock_slots`).

    CI runners skip it (each job is its own run). Browser suites stay serialized at 1 slot; on multi-slot high-core
    Linux hosts browser suites use their own lock file so they don't serialize behind `make test-py`'s slot 0.
    """
    if os.environ.get(LOCK_ENV) or os.environ.get("CI"):
        yield
        return
    n_slots = max(1, int(slots))
    browser_lock = _is_browser_label(label) and default_lock_slots("make test-py") > 1
    try:  # waiting included: a lock file swapped (or fds run out) mid-queue runs unqueued, never crashes the run
        fh, holder = _try_acquire_any_slot(n_slots, browser=browser_lock)
        if fh is None:
            print(f"waiting for another test run on this host ({holder})", file=sys.stderr, flush=True)
            if n_slots == 1:
                fh = _open_lock(_lock_path(0, browser=browser_lock))
                fcntl.flock(fh, fcntl.LOCK_EX)
            else:
                while fh is None:
                    time.sleep(0.25)
                    fh, _ = _try_acquire_any_slot(n_slots, browser=browser_lock)
    except OSError as e:  # nowhere to keep it: run, unqueued, rather than not at all
        print(f"warning: no host test lock ({e}); running without a queue", file=sys.stderr, flush=True)
        yield
        return
    with fh:  # flock: the kernel lets go when the holder dies, so a lock is never stale
        fh.truncate(0)
        fh.write(f"pid {os.getpid()}: {label}\n")
        fh.flush()
        os.environ[LOCK_ENV] = "held"  # our children (a test that calls a runner) must not wait on us
        try:
            yield
        finally:
            os.environ.pop(LOCK_ENV, None)


def run_in_group(cmd, timeout=None, *, stream=False, **kw):
    """`subprocess.run` for a try-out gate, in a session of its own: on a timeout or an interrupt the whole tree goes
    (make, the runner, its jobs, node), so nothing orphaned keeps the host test lock or runs in a deleted tree.
    Unless streamed live, output goes to temp files, so no grandchild holding a pipe can keep it waiting. Returns (rc, out, err, timed_out)."""
    with tempfile.TemporaryFile() as fo, tempfile.TemporaryFile() as fe:
        with subprocess.Popen(cmd, start_new_session=True, stdout=None if stream else fo,
                              stderr=None if stream else fe, **kw) as p:
            try:
                p.wait(timeout)
                timed_out = False
            except subprocess.TimeoutExpired:
                _stop_group(p)
                timed_out = True
            except BaseException:
                _stop_group(p)
                raise
        fo.seek(0)
        fe.seek(0)
        return p.returncode, fo.read().decode(errors="replace"), fe.read().decode(errors="replace"), timed_out


def _stop_group(p, grace=5):
    """Stop a gate's whole tree: SIGTERM first (node closes its browsers, a runner stops its jobs), SIGKILL after `grace`.
    The tree is taken before any signal: a descendant in a session of its own (Playwright's browsers) is outside the
    group, and once its parent dies nothing links it to the gate any more. The group's SIGKILL catches what came later."""
    _stop_trees([p], grace)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(p.pid, signal.SIGKILL)


def _tree(pid):
    """`pid` and every process under it. Taken before a signal: a child's link to a dead parent is gone."""
    try:
        cmd = ["ps", "-A", "-o", "pid=,ppid="]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        # A parent gate can include this very ps in its SIGTERM sweep during teardown.
        # Retry once before losing the links to writers in separate sessions.
        if result.returncode == -signal.SIGTERM:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        rows = result.stdout
    except (OSError, subprocess.SubprocessError):
        return [pid]
    kids: dict[int, list[int]] = {}
    for row in rows.splitlines():
        if len(cols := row.split()) == 2:
            kids.setdefault(int(cols[1]), []).append(int(cols[0]))
    tree = [pid]
    for q in tree:  # grows as it goes: breadth-first
        tree.extend(kids.get(q, ()))
    return tree


def _alive(pid: int) -> bool:
    from _gl.state_io import pid_alive

    return pid_alive(pid, allow_eperm=False)


def _stop_trees(procs, grace=2):
    """Stop jobs that share the runner's process group, each with everything it started: SIGTERM, then SIGKILL."""
    trees = [_tree(p.pid) for p in procs]
    for pids in trees:
        for pid in pids:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    for p in procs:
        with contextlib.suppress(subprocess.TimeoutExpired):
            p.wait(max(0.0, deadline - time.monotonic()))
    rest = [q for pids in trees for q in pids[1:]]
    while time.monotonic() < deadline and any(_alive(q) for q in rest):  # the job's children get the grace too
        time.sleep(0.05)
    reaped = {p.pid for p in procs if p.returncode is not None}  # a reaped pid may already be someone else's
    # ponytail: one snapshot: a process started during the grace (a SIGTERM handler that forks) escapes; rare
    for pid in (q for pids in trees for q in pids if q not in reaped):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    for p in procs:
        p.wait()


def default_jobs():
    """`GREENLIGHT_TEST_JOBS`, else cores/2 (2..4) on CI/macOS, or up to 16 on multi-core non-macOS hosts."""
    with contextlib.suppress(ValueError):
        return max(1, int(os.environ.get("GREENLIGHT_TEST_JOBS", "")))
    cpus = os.cpu_count() or 2
    if os.environ.get("CI") or sys.platform == "darwin":
        return max(2, min(4, cpus // 2))
    return max(2, min(16, cpus // 3))


def _mutates_greenlight_home_at_import(path: Path) -> bool:
    """True when a test file assigns os.environ['GREENLIGHT_HOME'] at module top level (must run solo)."""
    try:
        tree = ast.parse(path.read_text(), filename=str(path))
    except (OSError, SyntaxError):
        return False
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        src = ast.unparse(node)
        if "GREENLIGHT_HOME" in src and ("environ[" in src or "environ.update" in src):
            return True
    return False


def _batch_pytest_files(pytests: list[Path], workers: int) -> list[list[Path]]:
    """Pack clean pytest files into balanced chunks (LPT), isolating files that mutate GREENLIGHT_HOME at import."""
    if not pytests:
        return []
    solo = [p for p in pytests if _mutates_greenlight_home_at_import(p)]
    isolated = set(solo)
    shared = [p for p in pytests if p not in isolated]
    out: list[list[Path]] = [[p] for p in sorted(solo, key=lambda p: -(p.stat().st_size if p.exists() else 0))]
    if shared:
        n = min(len(shared), max(1, int(workers)))
        buckets: list[tuple[int, list[Path]]] = [(0, []) for _ in range(n)]
        sized = sorted(((p.stat().st_size if p.exists() else 0, p) for p in shared), key=lambda x: (-x[0], str(x[1])))
        for sz, path in sized:
            idx = min(range(n), key=lambda i: buckets[i][0])
            cur_sz, items = buckets[idx]
            items.append(path)
            buckets[idx] = (cur_sz + sz, items)
        buckets.sort(key=lambda b: -b[0])
        out.extend(items for _, items in buckets if items)
    return out


def _pytest_batch_label(batch: list[Path], idx: int, total: int) -> str:
    if len(batch) == 1:
        return f"pytest {_rel(batch[0])}"
    preview = ", ".join(p.name for p in batch[:3])
    more = f" +{len(batch) - 3}" if len(batch) > 3 else ""
    return f"pytest [{idx}/{total}] ({preview}{more})"


# Suites far slower than their size says: each runs beside the size-packed batches, never inside one, and starts first.
# With more than one worker the `-k` expressions split it into complementary jobs that run each test once.
OWN_JOBS = {"test_tmux_scroll.py": ("vim", "not vim"),  # each editor uses its own server
            "test_home_migration.py": ("damaged", "odd and not damaged", "not odd and not damaged"),  # some 200 real CLI runs, slow under coverage
            "test_repo_config.py": ("port", "not port")}  # the same: ~6 min of a 9 min batch that ended alone


def _suite_commands(scripts: list[Path], pytests: list[Path], workers: int, use_cov: bool) -> list[tuple[str, list[str]]]:
    """Schedule the slow suites (OWN_JOBS) first, then balance the other suites by size."""
    early: list[tuple[str, list[str]]] = []
    remaining = []
    for path in pytests:
        if path.name in OWN_JOBS and path.resolve() == ROOT / "tests" / path.name:
            cmd = pytest_cmd([path], use_cov=use_cov)
            early.extend((f"pytest {_rel(path)} [{expr}]", [*cmd, "-k", expr]) if expr else (f"pytest {_rel(path)}", cmd)
                         for expr in (OWN_JOBS[path.name] if workers > 1 else ("",)))
        else:
            remaining.append(path)
    jobs = [(_rel(p), script_cmd(p, use_cov=use_cov), p.stat().st_size) for p in scripts]
    batches = _batch_pytest_files(remaining, 4 * max(1, workers))  # with one per worker, two workers got half the tests each: JOB_TIMEOUT
    for idx, batch in enumerate(batches, 1):
        weight = sum(p.stat().st_size for p in batch)
        jobs.append((_pytest_batch_label(batch, idx, len(batches)), pytest_cmd(batch, use_cov=use_cov), weight))
    jobs.sort(key=lambda j: -j[2])
    return early + [(label, cmd) for label, cmd, _ in jobs]


JOB_TIMEOUT = 780  # a hang guard: one shard or pytest batch (a third or more of test-py; ~450 s on mini) fits; fires before CI's 15 min
FOCUS_SECS = 240  # a `--changed` run's whole budget, inside its gate's 300 s: some suites take longer alone on a busy Mac


def run_jobs(jobs, workers, gh, budget=None, left_out=None):
    """Run (label, cmd, env) jobs, `workers` at a time, each one's output printed whole when it ends. Returns failed labels.
    budget: seconds for all of them; the label of a job it cuts short, or never starts, goes on `left_out`, not in the failures.

    Jobs stay in the runner's process group, so a signal to the group (a gate's timeout, Ctrl-C, a closed terminal)
    reaches them all directly; the runner also stops its own on SIGTERM or an interrupt."""
    live: dict[subprocess.Popen, str] = {}
    stop = threading.Event()
    tell = threading.Event()  # stopped by SIGTERM (a gate's timeout): say where it was; Ctrl-C stays one line
    end = None if budget is None else time.monotonic() + budget
    left_out = [] if left_out is None else left_out

    def one(job):
        if stop.is_set():
            return None
        label, cmd, env = job
        t0 = time.monotonic()
        left = JOB_TIMEOUT if end is None else min(JOB_TIMEOUT, end - t0)
        if left <= 0:
            left_out.append(label)
            return None
        # output to a file, not a pipe: waiting on a job is waiting on its process, never on a grandchild that holds a pipe
        with tempfile.TemporaryFile() as log, subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT) as p:
            live[p] = label
            try:
                if stop.is_set():  # it started as the run was stopping
                    _stop_trees([p])
                    return None
                p.wait(left)
                timed_out = False
            except subprocess.TimeoutExpired:
                _stop_trees([p])
                timed_out = True
            finally:
                live.pop(p, None)
            log.seek(0)
            out = log.read().decode(errors="replace") + (f"\ntimed out after {left:.0f}s\n" if timed_out else "")
        if stop.is_set():  # stopped with the run: stderr (all a gate keeps) gets where it was, maybe the test that hung
            if not tell.is_set():
                return None
            print("\n".join([f"STOPPED {label}:", *out.rstrip().splitlines()[-6:]]), file=sys.stderr, flush=True)
            return None
        if timed_out and left < JOB_TIMEOUT:
            left_out.append(label)
            report_output("\n".join([f"--- {label} (cut short)", *out.rstrip().splitlines()[-6:]]))
            return None
        return label, 124 if timed_out else p.returncode, out, time.monotonic() - t0

    failed: list[str] = []
    on_main = threading.current_thread() is threading.main_thread()
    if on_main:  # a gate's timeout sends SIGTERM: take the BaseException path below, which stops every job
        prev = signal.signal(signal.SIGTERM, _raise_exit)
    try:
        _drain(jobs, one, workers, gh, failed, live, stop, tell)
    finally:
        if on_main:
            signal.signal(signal.SIGTERM, prev)
    return failed


def _raise_exit(signum, _frame):
    raise SystemExit(128 + signum)


def _drain(jobs, one, workers, gh, failed, live, stop, tell):
    ex = ThreadPoolExecutor(max(1, workers))
    try:
        for fut in as_completed([ex.submit(one, j) for j in jobs]):
            if (res := fut.result()) is not None:
                label, rc, out, secs = res
                _report(label, rc, out, secs, gh, failed)
    except BaseException as e:  # Ctrl-C or SIGTERM: queued jobs never start, running ones get SIGTERM, then SIGKILL
        if isinstance(e, SystemExit):
            tell.set()
        stop.set()
        ex.shutdown(wait=False, cancel_futures=True)
        running = dict(live)
        _stop_trees(list(running))
        ex.shutdown(wait=True)  # each stopped job's worker prints its tail (output is in files: nothing holds it up)
        if running and tell.is_set():  # last, so it survives a gate's cut to its last lines: which files were still running
            print(f"stopped while running: {', '.join(running.values())}", file=sys.stderr, flush=True)
        raise
    ex.shutdown(wait=True)


def report_output(text: str, *, end: str = "\n") -> None:
    try:
        print(text, end=end, flush=True)
    except BrokenPipeError:
        # Keep running tests and prevent a second failure on Python's shutdown flush.
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())


def _report(label, rc, out, secs, gh, failed):
    report_output(f"::group::{label} ({secs:.0f}s)" if gh else f"--- {label} ({secs:.0f}s)")
    report_output(out, end="" if out.endswith("\n") or not out else "\n")
    if rc != 0:
        # WebKit tryouts only retain a short tail, often many successes after the failing case.
        if not gh and ".cjs" in label:
            case = next((line[5:].strip() for line in out.splitlines() if line.startswith("FAIL ")), "")
            if case:
                label = f"{label} ({case[:70]})"
        failed.append(label)
        if gh:
            report_output(f"::error::{label} failed")
        else:  # stderr is all a try-out gate keeps: the end of the failure, not just its name
            print("\n".join([f"FAIL {label}:", *out.rstrip().splitlines()[-6:]]), file=sys.stderr, flush=True)
    if gh:
        report_output("::endgroup::")


def _child_env(env, n):
    # as conftest.py does for pytest: without a username, `import greenlight` asks the host's glab/gh (network, 20 s each);
    # and every suite uses the native backend and its own tmux socket (suites run side by side) unless `env` says otherwise.
    child_env = dict(os.environ) if env is None else dict(env)
    child_env.setdefault("GREENLIGHT_ME", "octo")
    child_env.setdefault("GREENLIGHT_NO_MICROTICK", "1")
    # gh is signed out (nothing makes this folder): a call a test didn't stub never spends your account's hourly limit
    child_env["GH_CONFIG_DIR"] = os.path.join(tempfile.gettempdir(), f"gl-pytests-no-gh-{os.getpid()}")
    for token in ("GH_TOKEN", "GITHUB_TOKEN"):
        child_env.pop(token, None)
    if env is None or "GREENLIGHT_ADE" not in env:
        child_env["GREENLIGHT_ADE"] = "native"
    if env is None or "GREENLIGHT_TMUX_SOCKET" not in env:
        child_env["GREENLIGHT_TMUX_SOCKET"] = f"gl-pytests-{os.getpid()}-{n}"
    return child_env


# Scripts and packages whose tests go by another name
TESTED_BY = {"local_gates": ("test_local_verify_gates.py",), "run_py_tests": ("test_coverage_harnesses.py", "test_local_verify_gates.py"),
             "orch": ("test_orch_core.py",), "_gl": ("test_gl_foundation.py", "test_gl_primitives.py"), "harnesses": ("test_harnesses_contract.py",), "uitest": ("test_uitest_unit.py",),
             "capture_job": ("test_preview_runs.py",), "harnesses_gen": ("test_harnesses_contract.py",), "telemetry_gen": ("test_contracts_gen.py",)}


def _focused_tests(files):
    """Changed test files and a script's direct test counterpart. CI still runs the whole suite."""
    names = set()
    for f in files:
        path = Path(f)
        if path.suffix == ".py":
            if path.parent == Path("tests"):
                names.add(path.name)
            elif "scripts" in path.parts:
                parts = path.with_suffix("").parts
                names.update(*(TESTED_BY.get(n, (f"test_{n}.py",)) for n in parts[parts.index("scripts") + 1:]))  # its package's tests too
    return names


def _collect_suites(tests_dir, include_ui, selected=None):
    scripts: list[Path] = []
    pytests: list[Path] = []
    bad: list[tuple[Path, str]] = []
    for path in sorted(Path(tests_dir).glob("test_*.py")):
        if (selected is not None and path.name not in selected) or (is_ui_suite(path.name) and not include_ui):
            continue
        try:
            kind = classify_test_file(path)
        except SyntaxError as e:
            bad.append((path, f"syntax error: {e}"))
            continue
        if kind == "empty":
            bad.append((path, "no executable tests found"))
        elif kind == "pytest":
            pytests.append(path)
        elif kind == "both":
            scripts.append(path)
            pytests.append(path)
        else:
            scripts.append(path)
    return scripts, pytests, bad


def parse_coverage_xml(xml_path: Path) -> dict:
    """Parse Cobertura XML into line/branch totals and per-file percentages."""
    root = ET.parse(xml_path).getroot()  # noqa: S314 - local Cobertura XML generated by coverage.py
    files: dict[str, dict[str, float | int]] = {}
    for cls in root.findall(".//class"):
        fn = cls.attrib["filename"]
        lines = cls.findall("./lines/line")
        total = len(lines)
        cov = sum(1 for ln in lines if int(ln.attrib.get("hits", 0)) > 0)
        files[fn] = {
            "covered": cov,
            "total": total,
            "pct": round((cov / total * 100.0) if total else 100.0, 2),
        }
    return {
        "line_pct": round(float(root.attrib.get("line-rate", 0.0)) * 100.0, 2),
        "branch_pct": round(float(root.attrib.get("branch-rate", 0.0)) * 100.0, 2),
        "lines_covered": int(root.attrib.get("lines-covered", 0)),
        "lines_valid": int(root.attrib.get("lines-valid", 0)),
        "branches_covered": int(root.attrib.get("branches-covered", 0)),
        "branches_valid": int(root.attrib.get("branches-valid", 0)),
        "files": files,
    }


def _emit_coverage(xml_path, env, json_path=None, fail_under=None, min_file=None) -> list[str]:
    prefix = _tool_prefix(needs_cov=True)
    rc = _cov_rc_args()
    out_xml = Path(xml_path).resolve()
    report_env = {k: v for k, v in (env or os.environ).items() if k != "COVERAGE_PROCESS_START"}
    subprocess.run([*prefix, "-m", "coverage", "combine", *rc], cwd=ROOT, env=report_env, check=False)
    subprocess.run([*prefix, "-m", "coverage", "xml", *rc, "--ignore-errors", "-o", str(out_xml)], cwd=ROOT, env=report_env, check=True)
    subprocess.run([*prefix, "-m", "coverage", "report", *rc, "--ignore-errors", "--skip-covered"], cwd=ROOT, env=report_env, check=False)
    summary = parse_coverage_xml(out_xml)
    if json_path:
        Path(json_path).write_text(json.dumps(summary, indent=2) + "\n")
    errs: list[str] = []
    if fail_under is not None and summary["line_pct"] < fail_under:
        errs.append(f"Python line coverage {summary['line_pct']:.2f}% < required {fail_under:.2f}%")
    if min_file is not None:
        low = sorted((v["pct"], k) for k, v in summary["files"].items() if v["pct"] < min_file)
        for pct, fn in low:
            errs.append(f"Python file {fn} coverage {pct:.2f}% < per-file floor {min_file:.2f}%")
    return errs


AFFECTED_UNQUEUED_MAX = 25  # small inner-loop slices skip host_test_lock; UI and large hub slices serialize


def _print_affected(selection, tests_dir: str, include_ui: bool) -> int:
    import affected_tests  # noqa: PLC0415

    all_suites = [_rel(p) for p in sorted(Path(tests_dir).glob("test_*.py")) if include_ui or not is_ui_suite(p.name)]
    for line in affected_tests.format_selection_lines(selection, all_suites):
        report_output(line)
    return 0


def _print_suite_list(tests_dir: str, include_ui: bool) -> int:
    suites = [p for p in sorted(Path(tests_dir).glob("test_*.py")) if include_ui or not is_ui_suite(p.name)]
    for p in suites:
        report_output(_rel(p))
    report_output(f"total: {len(suites)} suite(s)")
    return 0


def _resolve_affected_mode(args, ap):
    """Validate and resolve `--affected` / `--list-affected` / `--list` flags.

    Returns `(selected, unqueued_mode, dry_run_rc)`.
    """
    want_affected = bool(args.affected or args.list_affected)
    if (args.files or args.direct or args.base) and not want_affected:
        ap.error("--base, --files, and --direct require --affected or --list-affected")
    if args.failfast and not args.affected:
        ap.error("-x / --failfast requires --affected")
    if want_affected:
        import affected_tests  # noqa: PLC0415
        sel = affected_tests.select_affected_tests(
            ROOT,
            base=args.base,
            tests_dir=Path(args.tests_dir),
            include_ui=args.include_ui,
            changed=args.files,
            direct=args.direct,
        )
        if args.list_affected or args.list:
            return None, None, _print_affected(sel, args.tests_dir, args.include_ui)
        if sel.fallback:
            print(f"note: --affected falling back to full suite ({sel.fallback_reason})", file=sys.stderr, flush=True)
            return None, None, None
        if not sel.tests:
            report_output(f"ok  0 affected Python test suite(s) (base: {sel.base_label}, changed: {len(sel.changed)} file(s))")
            return set(), "affected", 0
        report_output(f"affected: running {len(sel.tests)} suite(s) (base: {sel.base_label}, changed: {len(sel.changed)} file(s))")
        unqueued = None if (args.include_ui or len(sel.tests) > AFFECTED_UNQUEUED_MAX) else "affected"
        return {Path(rel).name for rel in sel.tests}, unqueued, None
    if args.list:
        return None, None, _print_suite_list(args.tests_dir, args.include_ui)
    return None, None, None


def main(argv=None):
    ap = argparse.ArgumentParser(description="Run all Greenlight Python test suites (scripts + pytest).")
    ap.add_argument("--changed", action="store_true", help=f"Only changed tests and tests named after changed scripts, for at most {FOCUS_SECS} s")
    ap.add_argument("--affected", action="store_true", help="Only suites affected by git changes via AST reverse-import graph (falls back to full suite on config/runner/git uncertainty)")
    ap.add_argument("--list", action="store_true", help="Dry-run: print selected suites (and reasons with --affected) without running them")
    ap.add_argument("--list-affected", action="store_true", help="Dry-run: print suites selected by --affected and why, without running them")
    ap.add_argument("--base", default=None, help="Base git ref for --affected / --list-affected (default: origin/main or main)")
    ap.add_argument("--files", nargs="+", default=None, help="Explicit changed paths for --affected (skips git diff)")
    ap.add_argument("--direct", action="store_true", help="With --affected, only direct importers and named counterparts (no transitive script hops)")
    ap.add_argument("-x", "--failfast", action="store_true", help="With --affected, stop each pytest worker on its first failure")
    ap.add_argument("--include-ui", action="store_true", help="Also run the app-launching tests/test_uitest*.py suites")
    ap.add_argument("--tests-dir", default=str(ROOT / "tests"), help="Directory containing test_*.py files")
    ap.add_argument("--coverage", default=None, help="Write combined Cobertura XML coverage report to this path")
    ap.add_argument("--json", default=None, help="Write coverage summary JSON to this path (requires --coverage)")
    ap.add_argument("--fail-under", type=float, default=None, help="Fail if total line coverage is below this %%")
    ap.add_argument("--min-file", type=float, default=None, help="Fail if any tracked file is below this %%")
    ap.add_argument("--jobs", type=int, default=default_jobs(), help="Suites run at once (default: $GREENLIGHT_TEST_JOBS or host-scaled)")
    args = ap.parse_args(argv)

    if args.changed and args.include_ui:
        ap.error("--changed never runs the UI suites: it doesn't queue for the host")
    gh = os.environ.get("GITHUB_ACTIONS") == "true"
    use_cov = bool(args.coverage)
    files, selected = [], None
    unqueued_mode: str | None = None
    if args.changed:
        if args.affected or args.list_affected or args.base or args.list or args.files or args.direct or args.failfast:
            ap.error("--changed cannot be combined with --affected, --list-affected, --list, --base, --files, --direct, or --failfast")
        import local_gates  # noqa: PLC0415
        files = local_gates.touched(ROOT, os.environ.get("GREENLIGHT_GATE_TARGET") or "main")
        if files is None:
            ap.error("cannot determine changed files")
        selected = _focused_tests(files)
        unqueued_mode = "focused"
    else:
        selected, unqueued_mode, early_rc = _resolve_affected_mode(args, ap)
        if early_rc is not None:
            return early_rc
    scripts, pytests, bad = _collect_suites(args.tests_dir, args.include_ui, selected)
    if args.changed and not (scripts or pytests or bad):
        report_output("left to CI: every test, none is named after this diff's files")
        return 0
    ran = {p.name for p in (*scripts, *pytests, *(p for p, _ in bad))}
    untested = [f for f in files if (names := _focused_tests([f])) and not names & ran]
    failed: list[str] = []
    left_out: list[str] = []
    for path, why in bad:
        rel = _rel(path)
        print(f"FAIL {rel}: {why}", file=sys.stderr)
        failed.append(rel)

    cov_errs: list[str] = []
    # Focused / affected runs are small inner-loop slices: queuing behind a whole `make test-py` would stall them.
    lock = contextlib.nullcontext() if unqueued_mode else host_test_lock("make test-py", slots=default_lock_slots("make test-py"))
    unqueued = {LOCK_ENV: unqueued_mode} if unqueued_mode else {}
    with tempfile.TemporaryDirectory(prefix="gl-cov-", ignore_cleanup_errors=True) as cov_dir, lock:
        env = _prepare_cov_env(Path(cov_dir)) if use_cov else None
        jobs = _suite_commands(scripts, pytests, args.jobs, use_cov)
        if args.changed:  # on a budget: the short ones first, and pytest stops at a failure, so a slow test after it never hides one
            jobs = [(lbl, [*cmd, "-x"] if lbl.startswith("pytest ") else cmd) for lbl, cmd in reversed(jobs)]
        elif args.affected and args.failfast:
            jobs = [(lbl, [*cmd, "-x"] if lbl.startswith("pytest ") else cmd) for lbl, cmd in jobs]
        # script suites leave their mkdtemp folders behind (hundreds a run): they go with ours. pytest keeps its own last few.
        script_tmp = Path(cov_dir) / "t"
        script_tmp.mkdir()
        t0 = time.monotonic()
        failed += [lbl.removeprefix("pytest ") for lbl in run_jobs(
            [(lbl, cmd, _child_env(env, i) | ({} if lbl.startswith("pytest ") else {"TMPDIR": str(script_tmp)}) | unqueued)
             for i, (lbl, cmd) in enumerate(jobs)], args.jobs, gh, FOCUS_SECS if args.changed else None, left_out)]
        report_output(f"ran {len(jobs)} worker job(s) ({len(scripts)} script + {len(pytests)} pytest), {args.jobs} at a time, in {time.monotonic() - t0:.0f}s")
        if use_cov and not failed:
            cov_errs = _emit_coverage(args.coverage, env, json_path=args.json, fail_under=args.fail_under, min_file=args.min_file)

    for label in [*left_out, *(f"{f}, none of its tests ran here" for f in untested)]:  # local_gates.py counts these lines, at the end of our output
        report_output(f"left to CI: {label}")
    if failed:
        print(f"FAILED {len(failed)} test suite(s): {', '.join(failed)}", file=sys.stderr)
        return 1
    if cov_errs:
        for e in cov_errs:
            print(f"COVERAGE FAIL: {e}", file=sys.stderr)
        return 1
    if left_out:
        report_output(f"ok  {len(jobs) - len(left_out)} of {len(jobs)} job(s) passed, the rest ran out of time")
        return 0
    report_output(f"ok  {len(scripts)} script suite(s) + {len(pytests)} pytest suite(s) passed")
    return 0


def cli(main_fn):
    """Exit 130 on Ctrl-C with one line, not a traceback (the jobs are already gone: run_jobs)."""
    try:
        return main_fn()
    except KeyboardInterrupt:
        print("interrupted: queued test files not run", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(cli(main))
