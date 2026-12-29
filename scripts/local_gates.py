#!/usr/bin/env python3
"""local_gates: deterministic, diff-triggered local verification run before any LLM audit or fresh verifier.

    local_gates.py list [--path DIR] [--project OWNER/REPO]
    local_gates.py run  [--path DIR] [--project OWNER/REPO] [--target BRANCH] [--on push|verify] [--parallel] [--json]
                        exit 0 every matching gate passed (or none matched), 3 one failed or timed out
    local_gates.py pre-push   this repo's pre-push hook: `make lint`, or the pass the push gate just stored, then `make typecheck`

A lifecycle declares its gates in a `## Local Checks` section, one bullet each:

    ## Local Checks

    - `lint` — `make lint` Glob: `scripts/*.py` `tests/*.py` Timeout: `300` On: `push,verify`
    - `unit` — `make test-py` Glob: `scripts/*.py`

`name` is a short token; the command is split like a shell would (shlex) and run as an argv list in the worktree,
never through a shell, so `&&`, pipes and redirections don't work: point it at a make target or script instead.
`Glob:` (repeatable, fnmatch, `*` crosses `/`, a pattern without `/` also matches a file's basename) limits it to
branches whose diff touches a matching file; without one it always runs. `Timeout:` is seconds (default 120,
capped at 1800). `On:` lists the phases it runs in (`push`, `verify`; default both).

These are not `Done: check=<name>` stages: those wait on the forge's CI. A local gate runs on this machine, before
`audit.py gate push` asks a model anything and before orchestrate.py dispatches a fresh `verified` verifier or an
LLM re-review, so broken lint or tests fail in seconds at no model cost.

Only a lifecycle greenlight trusts is read: the user's ($GREENLIGHT_HOME/lifecycles/), a repo's own
.greenlight/lifecycle.md as the snapshot you approved (trust.py), or the installed skill's bundled one, never a bundled
one inside the worktree under test (a PR branch can't choose the commands run on its behalf).

Each result is cached per (worktree, gate, command) in $GREENLIGHT_HOME/stages/, valid for one tree and base: the
tree is the worktree as it is on disk (HEAD^{tree} when clean, uncommitted and untracked files included otherwise), the
base is the merge-base with the target, so an unchanged tree answers in milliseconds and any edit runs the gate again.
Passes are cached; a failure for FAIL_TTL seconds and only for the orchestrator (`verify`: the push gate, which an agent
reruns by hand, always runs a failed gate again), never a timeout, a command that couldn't start, or a gate that edited
the worktree. A gate must not change or delete a tracked file: one that does fails (untracked output, a report or build dir, is fine).
A passing command that prints `left to CI: <what>` lines passed only in part: the report and the verifier's evidence say how many.
One bullet is one line; a line that can't be parsed is reported and counted in diag, never run, and so is a bullet
wrapped onto a second line (the line after it starts with a backtick or holds `Glob:`/`Timeout:`/`On:`): run with
only its first line's settings, it would skip files or time out early. A caller with a deadline (orchestrate's tick) passes a budget: a gate whose timeout doesn't
fit what's left is skipped, unless the cache answers it.
Diag gets one `local_gate` span per gate with `result` (pass/fail/timeout/skipped/budget), `rc`, `cached` and
`edited`, plus one `invalid` event with `n` per run that met unparsable lines (orchestrate adds `dirty` when it skips a
dirty worktree): never the command, its output or the gate's name (hashed as `name_h`).
"""
import concurrent.futures
import contextlib
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ade_common  # noqa: E402
import diag  # noqa: E402
import lifestage  # noqa: E402

from _gl import paths as _paths


def _state() -> Path:
    return globals().get("STATE") or _paths.home()


def _cache() -> Path:
    return globals().get("CACHE") or (_state() / "stages")


def __getattr__(name: str):
    if name == "STATE":
        return _paths.home()
    if name == "CACHE":
        return _paths.state_path("stages")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
PHASES = ("push", "verify")
DEFAULT_TIMEOUT, MAX_TIMEOUT = 120, 1800
FAIL_TTL, PRUNE_DAYS = 900, 30
OUT_MAX = 200_000
TAIL_LINES, TAIL_CHARS = 30, 3000
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}")
ITEM_RE = re.compile(r"^\s*[-*]\s+`([^`]+)`\s*(?:—|–|-|:)?\s*`([^`]+)`(.*)$")
TICKS_ONLY_RE = re.compile(r"^\s*(?:`[^`]*`[\s,]*)+$")  # a wrapped glob list: `tests/*` `app/*`
ATTR_RE = re.compile(r"(Glob|Timeout|On):\s*((?:`[^`]*`[\s,]*)+)")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def parse(text):
    """A `## Local Checks` section's body -> ([gate], [invalid line]). Each gate: {name, cmd, globs, timeout, on}."""
    gates, bad, seen = [], [], set()
    for line, wrapped in _items(text):
        m = ITEM_RE.match(line)
        if wrapped:
            bad.append(line.strip()[:200])
            continue
        if not m or not NAME_RE.fullmatch(m[1]) or m[1] in seen or not m[2].strip() or ATTR_RE.sub("", m[3]).strip():
            bad.append(line.strip()[:200])
            continue
        attrs: dict[str, list[str]] = {}
        for key, vals in ATTR_RE.findall(m[3]):
            attrs.setdefault(key, []).extend(v.strip() for v in re.findall(r"`([^`]*)`", vals) if v.strip())
        if any(not attrs[k] for k in attrs) or ("Timeout" in attrs and len(attrs["Timeout"]) != 1):
            bad.append(line.strip()[:200])
            continue
        try:
            argv = shlex.split(m[2])
            timeout = int(attrs["Timeout"][0]) if "Timeout" in attrs else DEFAULT_TIMEOUT
        except ValueError:
            bad.append(line.strip()[:200])
            continue
        globs = [p.strip() for v in attrs.get("Glob") or [] for p in v.split(",") if p.strip()]
        on = list(dict.fromkeys(p.strip() for v in attrs.get("On", PHASES) for p in v.split(",") if p.strip()))
        if not on or not argv or not argv[0]:
            bad.append(line.strip()[:200])
            continue
        if timeout <= 0 or any(p not in PHASES for p in on) or ("Glob" in attrs and not globs) or \
                any(c in g for g in globs for c in "{}"):  # fnmatch has no brace expansion: `*.{js,html}` would never match
            bad.append(line.strip()[:200])
            continue
        seen.add(m[1])
        gates.append({"name": m[1], "cmd": m[2].strip(), "globs": globs,
                      "timeout": min(timeout, MAX_TIMEOUT), "on": on})
    return gates, bad


def _items(text):
    """The bullets as [(line, wrapped)]. A bullet's block is the lines after it that are indented, blank, or (Markdown's
    lazy continuation) unindented right under a non-blank one; a block line holding a setting or only backticked tokens
    continues the bullet, so it's joined and parse() rejects the whole bullet. Other prose is ignored."""
    items, in_block, prev_blank = [], False, False
    for line in (text or "").splitlines():
        if re.match(r"^\s*[-*]\s", line):
            items.append((line, False))
            in_block, prev_blank = True, False
        elif not line.strip():
            prev_blank = True
        elif in_block and (line[:1].isspace() or not prev_blank):
            if ATTR_RE.search(line) or TICKS_ONLY_RE.match(line):
                items[-1] = (items[-1][0] + " " + line.strip(), True)
            prev_blank = False
        else:
            in_block = prev_blank = False
    return items


def _inside(f, root):
    f, root = os.path.realpath(f), os.path.realpath(root)
    return f == root or f.startswith(root.rstrip(os.sep) + os.sep)


def declared(project, path):
    """The trusted lifecycle's gates for this project: {"gates", "invalid", "file", "untrusted"}."""
    import greenlight  # noqa: PLC0415 - heavy, and only the callers that have a project need it
    doc = greenlight.lifecycle_doc(project)
    # yours is yours; a repo's own .greenlight/lifecycle.md is the snapshot you approved (trust.py), never the branch's file.
    # A bundled one read from inside the worktree under test means the skill runs from that worktree: its lifecycle is the PR's.
    # Your copy's local checks that follow its base (greenlight._follow_base) are that base's, and that file is the one to judge:
    # when it's the PR's, they're your copy's own text as you saved it (never the PR's, and never none).
    follows = "local_checks" in doc.get("follows_base", ())
    src = doc["base"] if follows else doc
    checks = doc.get("local_checks", "")
    if path and src.get("source") not in ("yours", "repo") and _inside(src["file"], path):
        if not follows:
            return {"gates": [], "invalid": [], "file": src["file"], "untrusted": True}
        src, checks = doc, doc["saved"]["local_checks"]  # that base is the PR's: your checks as you saved them
    gates, bad = parse(checks)
    return {"gates": gates, "invalid": bad, "file": src["file"], "untrusted": False}


def _git(path, *a):
    try:
        r = subprocess.run(["git", "-C", str(path), "-c", "log.showSignature=false", *a], capture_output=True, text=True,
                           errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def head_sha(path):
    return (_git(path, "rev-parse", "HEAD") or "").strip() or None


def base_ref(path, target=None):
    for ref in ([*ade_common.target_refs(path, target), target] if target else []) + ade_common.default_branch_refs(path):
        if ref and (_git(path, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}") or "").strip():
            return ref
    return None


def touched(path, target=None, sha="HEAD"):
    """Files the branch changes against its target (merge-base diff) plus uncommitted and untracked ones, or None if git can't say."""
    base = base_ref(path, target)
    committed = _git(path, "diff", "--name-only", "--no-renames", "-z", f"{base}...{sha}") if base else None
    status = _git(path, "status", "--porcelain", "-z", "--untracked-files=all")
    if committed is None or status is None:
        return None
    files = [x for x in committed.split("\0") if x]
    parts, i = status.split("\0"), 0
    while i < len(parts) and parts[i]:
        if len(parts[i]) > 3:
            files.append(parts[i][3:])
        if "R" in parts[i][:2] and i + 1 < len(parts) and parts[i + 1]:
            files.append(parts[i + 1])  # moving a file out of a globbed dir still triggers that glob
        i += 2 if any(c in parts[i][:2] for c in "RC") else 1  # -z puts a rename's source after its destination
    return list(dict.fromkeys(files))


def matches(glob, f):
    g = glob.removeprefix("./")
    pats = {g, g.replace("**/", "")}
    return any(fnmatch.fnmatchcase(f, p) or ("/" not in p and fnmatch.fnmatchcase(f.rsplit("/", 1)[-1], p)) for p in pats)


def applies(gate, files, phase):
    """Whether a gate runs: its phase, and a touched file under one of its globs (any change counts when git couldn't list them)."""
    if phase not in gate["on"]:
        return False
    return not gate["globs"] or files is None or any(matches(g, f) for g in gate["globs"] for f in files)


def tree_of(path):
    try:
        return lifestage.worktree_tree(path)
    except (OSError, subprocess.SubprocessError):
        return None


_TOOL_ENV_KEYS = frozenset({"CI", "PY", "VIRTUAL_ENV", "CONDA_PREFIX", "HOME", "MFLAGS", "LANG", "LC_ALL", "XDG_CONFIG_HOME", "XDG_CONFIG_DIRS"})
_TOOL_ENV_PREFIXES = ("RUFF_", "NODE_", "PYTHON", "SHELLCHECK", "MAKE", "GNUMAKE", "UV_")
_TOOL_ENV_IGNORE = frozenset({"UV_RUN_RECURSION_DEPTH"})
_TOOL_ENV_UNCERTAIN = ("MAKEFILES", "NODE_OPTIONS", "UV_CONFIG_FILE", "UV_ENV_FILE")
_RUFF_CONFIG_NAMES = frozenset({"ruff.toml", ".ruff.toml", "pyproject.toml"})
_LINT_CONFIG_NAMES = (*sorted(_RUFF_CONFIG_NAMES), ".shellcheckrc", "shellcheckrc", "package.json", ".python-version", ".python-versions", "uv.toml", ".gitignore", ".ignore")
_IGNORED_LINT_SPECS = (
    *(f":(glob)**/{name}" for name in (*_LINT_CONFIG_NAMES, "GNUmakefile", "makefile")),
    "scripts/*.py", "tests/*.py", "scripts/*.sh", "scripts/*.cjs",
    "tests/*.cjs", "tests/*.js", "app/*.html", "app/*.js", "app/web/*.js",
    "app/Sources/*.swift", "ios/*.swift", "brand/*.svg",
    ":(exclude)node_modules/**", ":(exclude)**/node_modules/**",
    ":(exclude).venv/**", ":(exclude)**/.venv/**",
)


def _ruff_extends(data: bytes) -> bool:
    """Whether a ruff TOML config uses `extend` (or can't be parsed, so callers fail closed)."""
    try:
        parsed = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return True
    if "extend" in parsed:
        return True
    tool = parsed.get("tool")
    ruff = tool.get("ruff") if isinstance(tool, dict) else None
    return isinstance(ruff, dict) and "extend" in ruff


def _lint_config_paths(path):
    """Config and ignored lint-input paths that affect `make lint` outside the git tree, or None when uncertain."""
    root = Path(os.path.realpath(str(path)))
    ignored = _git(root, "ls-files", "--others", "--ignored", "--exclude-standard", "-z", "--full-name", "--", *_IGNORED_LINT_SPECS)
    excl = _git(root, "rev-parse", "--git-path", "info/exclude")
    if ignored is None or excl is None:
        return None
    paths = [root / rel for rel in ignored.split("\0") if rel]
    paths.append(root / excl.strip())
    if global_excl := (_git(root, "config", "--path", "core.excludesFile") or "").strip():
        paths.append(Path(global_excl))
    for parent in root.parents:
        paths.extend(parent / name for name in _LINT_CONFIG_NAMES)
    home = Path.home()
    xdg = Path(os.environ["XDG_CONFIG_HOME"]) if os.environ.get("XDG_CONFIG_HOME") else home / ".config"
    for base in (xdg / "ruff", home / "Library/Application Support/ruff"):
        paths.extend(base / name for name in sorted(_RUFF_CONFIG_NAMES))
    paths.extend((xdg / "shellcheckrc", home / ".shellcheckrc", xdg / "git/ignore",
                  xdg / "uv/uv.toml", xdg / "uv/.python-version", xdg / "uv/.python-versions",
                  home / "Library/Application Support/uv/uv.toml", Path("/etc/uv/uv.toml")))
    return paths


def _toolchain(path):
    """The tools, env and external/ignored lint settings `make lint` runs with, or None when uncertain.
    Every lint pass records it; only a gate with `tools` set (the pre-push hook's) compares it."""
    if any(os.environ.get(k) for k in _TOOL_ENV_UNCERTAIN):
        return None  # env vars that can load arbitrary external files: rerun lint rather than guess
    names = ["make", "uv", "ruff", "shellcheck", "node"]
    if not shutil.which("uv"):  # the hook's own `uv run` puts another python3 first on PATH: it would never match the push gate
        names.append("python3")
    tools: list[tuple[str, str | None, int, int]] = []
    for name in names:
        exe = shutil.which(name)
        if exe is None:
            tools.append((name, None, 0, 0))
            continue
        try:
            st = os.stat(exe)
        except OSError:
            return None
        tools.append((name, os.path.realpath(exe), st.st_size, st.st_mtime_ns))
    env = sorted((k, v) for k, v in os.environ.items()
                 if k not in _TOOL_ENV_IGNORE and (k in _TOOL_ENV_KEYS or k.startswith(_TOOL_ENV_PREFIXES)))
    config_paths = _lint_config_paths(path)
    if config_paths is None:
        return None
    configs = []
    for p in sorted({os.path.normpath(str(x)) for x in config_paths}):
        fp = Path(p)
        try:
            if (not fp.exists() and not fp.is_symlink()) or fp.is_dir():
                continue
            if fp.name in _RUFF_CONFIG_NAMES:
                data = fp.read_bytes()
                if _ruff_extends(data):
                    return None  # ruff `extend` loads another file (or config is malformed): rerun lint
                configs.append((p, hashlib.sha256(data).hexdigest()))
            else:
                with fp.open("rb") as fh:
                    configs.append((p, hashlib.file_digest(fh, "sha256").hexdigest()))
        except OSError:
            return None
    return hashlib.sha256(json.dumps([tools, env, configs]).encode()).hexdigest()


def _cache_file(path, gate):
    """One file per (worktree, gate, command): the record names the tree and base it holds, so the files never pile up."""
    cmd_h = hashlib.sha256(gate["cmd"].encode()).hexdigest()[:16]
    k = "\0".join((os.path.realpath(str(path)), gate["name"], cmd_h, str(gate["timeout"])))
    return _cache() / f"gate-{hashlib.sha1(k.encode()).hexdigest()[:20]}.json"


def cached(path, gate, tree, base=None):
    if not tree:
        return None
    try:
        rec = json.loads(_cache_file(path, gate).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict) or rec.get("tree") != tree or rec.get("base") != base:
        return None
    if gate.get("tools"):
        tc = _toolchain(path)
        if not tc or rec.get("toolchain") != tc:
            return None
    if rec.get("result") == "pass":
        return rec
    fresh = time.time() - float(rec.get("ts") or 0) < FAIL_TTL
    return rec if rec.get("result") == "fail" and fresh else None


def _cacheable(rec):
    return rec["result"] == "pass" or (rec["result"] == "fail" and rec.get("rc") not in (126, 127) and not rec.get("edited"))


_PRUNE_LOCK = threading.Lock()
_LAST_PRUNE_BY_DIR: dict[str, float] = {}
_PRUNE_INTERVAL = 60.0


def _prune(*, force=False):
    key = str(_cache())
    now = time.monotonic()
    with _PRUNE_LOCK:
        if not force and now - _LAST_PRUNE_BY_DIR.get(key, 0.0) < _PRUNE_INTERVAL:
            return
        if len(_LAST_PRUNE_BY_DIR) >= 128:
            _LAST_PRUNE_BY_DIR.clear()
        _LAST_PRUNE_BY_DIR[key] = now
    cutoff = time.time() - PRUNE_DAYS * 86400
    for f in _cache().glob("gate-*.json"):
        with contextlib.suppress(OSError):
            if f.stat().st_mtime < cutoff:
                f.unlink()


def store(path, gate, tree, rec, base=None):
    if not tree or not _cacheable(rec):
        return
    try:
        _cache().mkdir(parents=True, exist_ok=True)
        _prune()
        f = _cache_file(path, gate)
        tmp = f.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tc = _toolchain(path) if rec["result"] == "pass" and (gate.get("tools") or (gate["name"] == "lint" and gate["cmd"] == "make lint")) else None
            tmp.write_text(json.dumps(rec | {"base": base, "ts": int(time.time()), "toolchain": tc}))
            tmp.replace(f)
        except OSError:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
    except OSError:
        pass


def sanitize(text):
    """Output an agent may read: no escape codes or control characters, the home directory as ~, credential shapes redacted."""
    text = CTRL_RE.sub("", ANSI_RE.sub("", (text or "")[-OUT_MAX:].replace("\r\n", "\n").replace("\r", "\n")))
    home = str(Path.home())
    if len(home) > 1:
        text = text.replace(home, "~")
    try:
        import audit  # noqa: PLC0415 - audit imports this module; by call time both are loaded
        text = audit.redact_secrets(text)
    except Exception:  # noqa: BLE001 - redaction is best effort; the tail stays bounded either way
        pass
    lines = [x[:300] for x in text.rstrip("\n").splitlines()][-TAIL_LINES:]
    return "\n".join(lines)[-TAIL_CHARS:]


def _kill(p):
    try:
        os.killpg(p.pid, signal.SIGKILL)  # the whole group: make's children, test workers
    except (OSError, ProcessLookupError):
        p.kill()


# Runs each gate (with -I, so nothing in the worktree or PYTHONPATH loads into it) in its own session, so a timeout kills its whole group; the group leader is this watchdog, which kills
# the group when the lifeline closes: a caller killed outright (an agent harness's SIGKILL) never leaves a gate running.
# A bare name resolves with shutil.which, which skips a PATH entry it can't search: Popen's own lookup raises PermissionError
# (exit 126) for a missing command when any PATH directory is untraversable, so a missing tool would read as a broken one.
WATCHDOG = """import os, shutil, subprocess, sys, threading
r, argv = int(sys.argv[1]), sys.argv[2:]
try:
    exe = argv[0] if os.sep in argv[0] else shutil.which(argv[0])
    if exe is None:
        raise FileNotFoundError(argv[0])
    p = subprocess.Popen(argv, executable=exe)
except FileNotFoundError:
    print("command not found: " + argv[0], flush=True)
    sys.exit(127)
except OSError as e:
    print("can't run " + argv[0] + ": " + str(e.strerror), flush=True)
    sys.exit(126)
threading.Thread(target=lambda: os.read(r, 1) or os.killpg(0, 9), daemon=True).start()
rc = p.wait()
sys.exit(rc if rc >= 0 else 128 - rc)
"""


class _Fd:
    def __init__(self, fd):
        self.fd = fd

    def close(self):
        with contextlib.suppress(OSError):
            os.close(self.fd)


def _tail(buf):
    """The last OUT_MAX bytes a gate wrote: its output goes to a file, so a noisy command never fills memory."""
    try:
        size = buf.seek(0, os.SEEK_END)
        buf.seek(max(0, size - OUT_MAX))
        return buf.read().decode("utf-8", "replace")
    except (OSError, ValueError):
        return ""


def execute(gate, path):
    """Run one gate in path with its timeout. -> {result: pass|fail|timeout, rc, secs, tail}."""
    t, limit = time.monotonic(), gate["timeout"]
    try:
        argv = shlex.split(gate["cmd"])
    except ValueError as e:
        return {"result": "fail", "rc": 2, "secs": 0.0, "tail": f"bad command: {e}"}
    if not argv:
        return {"result": "fail", "rc": 2, "secs": 0.0, "tail": "empty command"}
    env = os.environ | {"GREENLIGHT_LOCAL_GATE": gate["name"]}
    if gate.get("target"):
        env["GREENLIGHT_GATE_TARGET"] = gate["target"]
    with tempfile.TemporaryFile() as buf:
        alive_r, alive_w = os.pipe()  # the watchdog's lifeline: EOF on it means we died, even by SIGKILL
        try:
            p = subprocess.Popen([sys.executable, "-I", "-c", WATCHDOG, str(alive_r), *argv], cwd=str(path), stdout=buf,
                                 stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True, env=env,
                                 pass_fds=(alive_r,))
        except OSError as e:
            os.close(alive_w)
            return {"result": "fail", "rc": 126, "secs": round(time.monotonic() - t, 3), "tail": f"can't start the gate: {e.strerror}"}
        finally:
            os.close(alive_r)
        note = ""
        with contextlib.closing(_Fd(alive_w)):  # our death by any signal closes it: the watchdog then kills the gate
            try:
                p.wait(timeout=limit)
                result = "pass" if p.returncode == 0 else "fail"
            except subprocess.TimeoutExpired:
                result, note = "timeout", f"\n(timed out after {limit}s; process group killed)"
            finally:
                _kill(p)  # the group: a passing gate's leftover background children too
                with contextlib.suppress(subprocess.TimeoutExpired):
                    p.wait(timeout=5)
        out = _tail(buf) + note
    left = len(re.findall(r"(?m)^left to CI: ", out)) if result == "pass" else 0
    return {"result": result, "rc": p.returncode, "secs": round(time.monotonic() - t, 3), "tail": sanitize(out)} | ({"left": left} if left else {})


def tracked_tree(path):
    """The tree of the tracked files as they are on disk (HEAD plus edits and deletions, never untracked files, so an
    unreadable lock file a gate leaves can't break it), or None if git can't say."""
    status = _git(path, "status", "--porcelain", "--untracked-files=no")
    if status == "":
        return (_git(path, "rev-parse", "HEAD^{tree}") or "").strip() or None
    with tempfile.TemporaryDirectory() as d:
        env = os.environ | {"GIT_INDEX_FILE": os.path.join(d, "index")}
        for a in (("read-tree", "HEAD"), ("add", "-u", "--", ":/"), ("write-tree",)):
            try:
                r = subprocess.run(["git", "-C", str(path), *a], env=env, capture_output=True, text=True, timeout=60)
            except (OSError, subprocess.SubprocessError):
                return None
            if r.returncode:
                return None
        return r.stdout.strip() or None


def untracked(path):
    """Untracked, unignored files, repo-relative, or None."""
    out = _git(path, "ls-files", "--others", "--exclude-standard", "-z", "--full-name", "--", ":/")
    return None if out is None else {f for f in out.split("\0") if f}


def dirty(path):
    """Whether tracked files have uncommitted edits (untracked files don't count: a gate's reports, build dirs), or None."""
    out = _git(path, "status", "--porcelain", "--untracked-files=no")
    return None if out is None else bool(out.strip())


def _tree_h(tree, base):
    return diag.h((tree, base)) if tree and base else None


def run_gate(gate, path, tree, phase, base, hit_rec):
    """One gate: hit_rec (run()'s cache lookup, None for a miss), else a fresh run. A gate that edits a tracked file fails."""
    with diag.span("local_gate", tree_h=_tree_h(tree, base), on=phase, name_h=diag.h(gate["name"])) as d:
        rec = hit_rec
        hit = rec is not None
        if not hit:
            before = tracked_tree(path)
            rec = {"name": gate["name"], "tree": tree} | execute(gate, path)
            after = tracked_tree(path)
            if before is None or after != before:  # whatever the result: a timed-out formatter leaves its edits too
                why = "changed tracked files in the worktree: a local check must not edit files" if before and after else \
                    "left a worktree git couldn't read, so it couldn't be checked for edits"
                rec |= {"result": "fail", "edited": True, "tail": (rec.get("tail") or "") + f"\n(the gate {why})"}
            store(path, gate, tree, rec, base)
        d.update(result=rec["result"], rc=rec.get("rc"), cached=hit, gate_secs=rec.get("secs"), edited=bool(rec.get("edited")))
    return rec | {"name": gate["name"], "cached": hit}


def lookup(path, gate, tree, base, phase):
    """The cached result this phase may use: the push gate never replays a failure (its agent reruns it to retry a flake)."""
    rec = cached(path, gate, tree, base)
    return None if rec and rec["result"] == "fail" and phase == "push" else rec


def merge_base(path, target=None, sha="HEAD"):
    base = base_ref(path, target)
    return (_git(path, "merge-base", base, sha) or "").strip() or None if base else None


def _exec_parallel_batch(to_exec, path, tree, phase, end):
    """Run up to 4 gates concurrently, checking remaining budget before starting each queued gate."""
    executed: dict[str, dict] = {}
    skipped: list[str] = []
    if not to_exec:
        return executed, skipped
    max_workers = min(4, len(to_exec))
    queue = list(to_exec)
    pending: dict[concurrent.futures.Future, dict] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        while queue or pending:
            while queue and len(pending) < max_workers:
                g = queue.pop(0)
                if end is not None and g["timeout"] > end - time.monotonic():
                    skipped.append(g["name"])
                    diag.event("local_gate", on=phase, name_h=diag.h(g["name"]), result="budget", ok=True)
                    continue
                pending[ex.submit(execute, g, path)] = g
            if not pending:
                break
            done, _ = concurrent.futures.wait(pending, return_when=concurrent.futures.FIRST_COMPLETED)
            for fut in done:
                g = pending.pop(fut)
                executed[g["name"]] = {"name": g["name"], "tree": tree} | fut.result()
    return executed, skipped


def _parallel_edited_note(names, before, after):
    who = f"a parallel check batch ({', '.join(names)})" if len(names) > 1 else "the gate"
    if before and after:
        return f"{who} changed tracked files in the worktree: a local check must not edit files"
    return f"{who} left a worktree git couldn't read, so it couldn't be checked for edits"


def _run_parallel_gates(todo, path, tree, phase, base, end):
    """Run uncached gates concurrently while verifying tracked files remain untouched."""
    active, hits, to_exec = [], {}, []
    for g in todo:
        hit = lookup(path, g, tree, base, phase)
        hits[g["name"]] = hit
        active.append(g)
        if hit is None:
            to_exec.append(g)
        elif hit["result"] != "pass":
            break  # short-circuit on cached failure, matching sequential mode
    before = tracked_tree(path) if to_exec else None
    executed, skipped = _exec_parallel_batch(to_exec, path, tree, phase, end)
    after = tracked_tree(path) if executed else before
    edited = bool(executed) and (before is None or after != before)
    exec_names = [g["name"] for g in active if g["name"] in executed]
    ran, failed = [], None
    for g in active:
        if g["name"] in skipped:
            continue
        hit = hits[g["name"]]
        if hit is not None:
            rec = hit | {"name": g["name"], "cached": True}
            diag.event("local_gate", tree_h=_tree_h(tree, base), on=phase, name_h=diag.h(g["name"]), result=rec["result"],
                       rc=rec.get("rc"), cached=True, secs=0.0, gate_secs=rec.get("secs"),
                       edited=bool(rec.get("edited")), ok=True)
        else:
            rec = executed[g["name"]]
            if edited:
                why = _parallel_edited_note(exec_names, before, after)
                rec |= {"result": "fail", "edited": True, "tail": (rec.get("tail") or "") + f"\n({why})"}
                if len(exec_names) > 1:
                    rec["edited_batch"] = exec_names
            store(path, g, tree, rec, base)
            diag.event("local_gate", tree_h=_tree_h(tree, base), on=phase, name_h=diag.h(g["name"]), result=rec["result"],
                       rc=rec.get("rc"), cached=False, secs=rec.get("secs"), gate_secs=rec.get("secs"),
                       edited=bool(rec.get("edited")), ok=True)
            rec = rec | {"name": g["name"], "cached": False}
        ran.append(rec)
        if failed is None and rec["result"] != "pass":
            failed = rec
    return ran, failed, skipped


def _run_sequential_gates(todo, path, tree, phase, base, end):
    """Run matching gates in declared order, stopping at the first failure."""
    ran, failed, skipped = [], None, []
    for g in todo:
        hit = lookup(path, g, tree, base, phase)
        if end is not None and g["timeout"] > end - time.monotonic() and hit is None:
            skipped.append(g["name"])
            diag.event("local_gate", on=phase, name_h=diag.h(g["name"]), result="budget", ok=True)
            continue
        rec = run_gate(g, path, tree, phase, base, hit)
        if not rec["cached"]:
            tree = tree_of(path) or tree  # a report the gate added is part of what the next gate sees
        ran.append(rec)
        if rec["result"] != "pass":
            failed = rec
            break
    return ran, failed, skipped, tree


def run(path, project=None, phase="push", target=None, sha="HEAD", gates=None, budget=None, parallel=False):
    """Every gate for this phase whose globs match the diff, in order, stopping at the first that doesn't pass.
    With parallel=True and >1 matching gate, runs uncached gates concurrently and reports results in declared order;
    assumes independent read-only gates (pre-batch cache lookup does not refresh tree_of between gates writing untracked files).
    budget: seconds all of them may take (a caller inside a timed tick); a gate whose timeout doesn't fit what's left
    is skipped unless the cache answers it, so nothing is started only to be cut short.
    ok reports command and declaration failures. complete also requires that every applicable gate ran.
    outcomes records the status of each declared gate for this phase."""
    info = {"gates": gates, "invalid": [], "untrusted": False} if gates is not None else declared(project, path)
    out = {"ok": True, "ran": [], "failed": None, "skipped": [], "tree": None,
           "untrusted": info["untrusted"], "invalid": info["invalid"]}
    out.update(complete=not info["invalid"], outcomes={})
    if info["invalid"]:
        diag.event("local_gate", on=phase, result="invalid", n=len(info["invalid"]), ok=False)
        out.update(ok=False, failed={"name": "Local Checks", "result": "invalid",
                                     "tail": sanitize("\n".join(info["invalid"]))})
        out["outcomes"] = {g["name"]: "unrun" for g in info["gates"] if phase in g["on"]}
        return out
    if not info["gates"]:
        return out
    files = touched(path, target, sha)
    todo = []
    for g in info["gates"]:
        if applies(g, files, phase):
            todo.append({**g, "target": target} if target else g)
        elif phase in g["on"]:
            out["skipped"].append(g["name"])
            out["outcomes"][g["name"]] = "out_of_scope"
            diag.event("local_gate", on=phase, name_h=diag.h(g["name"]), result="skipped", ok=True)
    if not todo:
        return out
    out["tree"], base = tree_of(path), merge_base(path, target, sha)
    end = time.monotonic() + budget if budget is not None else None
    if parallel and len(todo) > 1:
        ran, failed, skipped = _run_parallel_gates(todo, path, out["tree"], phase, base, end)
        if any(not r["cached"] for r in ran):
            out["tree"] = tree_of(path) or out["tree"]
    else:
        ran, failed, skipped, out["tree"] = _run_sequential_gates(todo, path, out["tree"], phase, base, end)
    out["skipped"].extend(skipped)
    out["ran"] = ran
    results = {r["name"]: r["result"] for r in ran}
    for g in todo:
        name = g["name"]
        out["outcomes"][name] = results.get(name, "budget" if name in skipped else "unrun")
    if failed is not None:
        out["ok"], out["failed"] = False, failed
    out["complete"] = out["ok"] and all(g["name"] in results for g in todo)
    return out


def outcome(rec):
    """`pass`, `fail`, `timeout`, or how much of a pass was left to CI."""
    return rec["result"] + (f", {rec['left']} left to CI" if rec.get("left") else "")


def report(res, indent=""):
    """The lines an agent reads: one per gate that ran, then the failing gate's output tail."""
    lines = []
    for r in res.get("ran") or []:
        how = outcome(r) + (f", exit {r['rc']}" if r["result"] == "fail" else "") + (", cached" if r.get("cached") else f", {r.get('secs', 0):.1f}s")
        lines.append(f"{indent}local gate {r['name']}: {how}")
    if f := res.get("failed"):
        lines.append(f"{indent}LOCAL GATE FAILED {f['name']} ({f['result']}" + (f", exit {f['rc']}" if f["result"] == "fail" else "") + ")")
        lines += [f"{indent}  {x}" for x in (f.get("tail") or "(no output)").splitlines()]
    for b in res.get("invalid") or []:
        lines.append(f"{indent}invalid Local Checks declaration: {sanitize(b)}")
    for name, result in (res.get("outcomes") or {}).items():
        if result in ("budget", "unrun"):
            lines.append(f"{indent}local gate {name}: {result.replace('_', ' ')}")
    return lines


def failure_text(res, n=1200):
    """The failing gate as one block for a builder's brief or a re-review summary."""
    f = res.get("failed")
    if not f:
        return ""
    if f["result"] == "invalid":
        return f"invalid Local Checks declaration:\n{(f.get('tail') or '')[-n:]}"
    head = f"local gate `{f['name']}` {'timed out' if f['result'] == 'timeout' else 'failed with exit ' + str(f['rc'])}"
    if f.get("edited"):
        batch = f.get("edited_batch") or []
        who = f"a parallel check batch ({', '.join(batch)})" if len(batch) > 1 else f"local gate `{f['name']}`"
        head = (f"{who} changed files in the worktree (a check must not edit files): look at `git status`, "
                "commit the changes if they're right (a formatter's output) or revert them; if the check always edits, "
                "its lifecycle command needs a check-only mode")
    if f.get("untracked"):
        head += (" (untracked files in the worktree, not in the commit, may be what failed: "
                 f"{', '.join(f['untracked'])}; delete one if so, or gitignore it if a tool writes it)")
    return head + (f":\n{f['tail'][-n:]}" if f.get("tail") else "")


def _arg(args, flag, default=None):
    if flag in args:
        i = args.index(flag)
        v = args[i + 1] if i + 1 < len(args) else default
        del args[i:i + 2]
        return v
    return default


def pre_push(root):
    """`make lint`, or the push gate's pass for this tree, base and tools, then `make typecheck`. Whatever the lifecycle says;
    reuse needs a clean checkout with a known base."""
    todo = ["lint", "typecheck"]
    if merge_base(root, "main") and dirty(root) is False and untracked(root) == set():
        # name, command and timeout are the lifecycle's `lint` check: they key the cache
        gate = {"name": "lint", "cmd": "make lint", "timeout": 300, "on": ["push"], "globs": [], "tools": True}
        result = run(root, phase="push", target="main", gates=[gate])
        print("\n".join(report(result)), flush=True)
        if not result["complete"]:
            return 3
        todo = ["typecheck"]
    for name in todo:
        if rc := subprocess.run(["make", name], cwd=root, check=False).returncode:
            return rc
    return 0


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["pre-push"]:
        return pre_push(os.getcwd())
    path = _arg(args, "--path", os.getcwd())
    project, target, phase = _arg(args, "--project"), _arg(args, "--target"), _arg(args, "--on", "push")
    as_json = "--json" in args
    if as_json:
        args.remove("--json")
    parallel = "--parallel" in args
    if parallel:
        args.remove("--parallel")
    if args not in (["list"], ["run"]) or phase not in PHASES:
        print(__doc__.strip())
        return 2
    root = (_git(path, "rev-parse", "--show-toplevel") or "").strip()
    if not root:
        print(f"not a git worktree: {path}")
        return 2
    if project is None:
        import audit  # noqa: PLC0415
        row = audit.row_for(root) or {}
        target, project = target or (row.get("mr") or {}).get("target_branch"), row.get("project")
    if args == ["list"]:
        info = declared(project, root)
        print(json.dumps(info, indent=1))
        return 0
    res = run(root, project, phase, target, parallel=parallel)
    print(json.dumps(res, indent=1) if as_json else "\n".join(report(res)) or "no local gate matched this diff")
    return 0 if res["complete"] else 3


if __name__ == "__main__":
    diag.install("local_gates")
    sys.exit(main())
