#!/usr/bin/env python3
"""local_gates: deterministic, diff-triggered local verification run before any LLM audit or fresh verifier.

    local_gates.py list [--path DIR] [--project OWNER/REPO]
    local_gates.py run  [--path DIR] [--project OWNER/REPO] [--target BRANCH] [--on push|verify] [--json]
                        exit 0 every matching gate passed (or none matched), 3 one failed or timed out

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
Passes are cached; a failure for FAIL_TTL seconds (a flaky test or a missing tool gets another run), never a timeout,
a command that couldn't start, or a gate that edited the worktree. A gate must not change files: one that does fails.
A bullet may wrap onto indented lines; a line that can't be parsed is reported (and counted in diag), never run.
Diag gets one `local_gate` span per gate with `result` (pass/fail/timeout/skipped), `rc` and `cached`: never the
command, its output or the gate's name (hashed as `name_h`).
"""
import contextlib
import fnmatch
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import diag  # noqa: E402
import lifestage  # noqa: E402

STATE = Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")
CACHE = STATE / "stages"
PHASES = ("push", "verify")
DEFAULT_TIMEOUT, MAX_TIMEOUT = 120, 1800
FAIL_TTL, PRUNE_DAYS = 900, 30
OUT_MAX = 200_000
TAIL_LINES, TAIL_CHARS = 30, 3000
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}")
ITEM_RE = re.compile(r"^\s*[-*]\s+`([^`]+)`\s*(?:—|–|-|:)?\s*`([^`]+)`(.*)$")
ATTR_RE = re.compile(r"(Glob|Timeout|On):\s*((?:`[^`]*`[\s,]*)+)")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def parse(text):
    """A `## Local Checks` section's body -> ([gate], [invalid line]). Each gate: {name, cmd, globs, timeout, on}."""
    gates, bad, seen = [], [], set()
    for line in _items(text):
        m = ITEM_RE.match(line)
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
            timeout = int(attrs["Timeout"][0]) if "Timeout" in attrs else DEFAULT_TIMEOUT
        except ValueError:
            bad.append(line.strip()[:200])
            continue
        globs = [p.strip() for v in attrs.get("Glob") or [] for p in v.split(",") if p.strip()]
        on = list(dict.fromkeys(p.strip() for v in attrs.get("On") or [] for p in v.split(",") if p.strip())) or list(PHASES)
        if timeout <= 0 or any(p not in PHASES for p in on) or ("Glob" in attrs and not globs) or \
                any(c in g for g in globs for c in "{}"):  # fnmatch has no brace expansion: `*.{js,html}` would never match
            bad.append(line.strip()[:200])
            continue
        seen.add(m[1])
        gates.append({"name": m[1], "cmd": m[2].strip(), "globs": globs,
                      "timeout": min(timeout, MAX_TIMEOUT), "on": on})
    return gates, bad


def _items(text):
    """Each bullet as one line: an indented line under a bullet continues it (a wrapped long line)."""
    items = []
    for line in (text or "").splitlines():
        if re.match(r"^\s*[-*]\s", line):
            items.append(line)
        elif line.strip() and items and items[-1] is not None and line[:1].isspace():
            items[-1] += " " + line.strip()
        elif line.strip():
            items.append(None)  # prose between bullets ends the one above
    return [x for x in items if x]


def _inside(f, root):
    f, root = os.path.realpath(f), os.path.realpath(root)
    return f == root or f.startswith(root.rstrip(os.sep) + os.sep)


def declared(project, path):
    """The trusted lifecycle's gates for this project: {"gates", "invalid", "file", "untrusted"}."""
    import greenlight  # noqa: PLC0415 - heavy, and only the callers that have a project need it
    doc = greenlight.lifecycle_doc(project)
    # yours is yours; a repo's own .greenlight/lifecycle.md is the snapshot you approved (trust.py), never the branch's file.
    # A bundled one read from inside the worktree under test means the skill runs from that worktree: its lifecycle is the PR's.
    if path and doc.get("source") not in ("yours", "repo") and _inside(doc["file"], path):
        return {"gates": [], "invalid": [], "file": doc["file"], "untrusted": True}
    gates, bad = parse(doc.get("local_checks", ""))
    return {"gates": gates, "invalid": bad, "file": doc["file"], "untrusted": False}


def _git(path, *a):
    try:
        r = subprocess.run(["git", "-C", str(path), *a], capture_output=True, text=True, errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def head_sha(path):
    return (_git(path, "rev-parse", "HEAD") or "").strip() or None


def base_ref(path, target=None):
    for ref in ([f"origin/{target}", target] if target else []) + ["origin/HEAD", "origin/main", "origin/master"]:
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


def _cache_file(path, gate, tree=None):
    """One file per (worktree, gate, command): the record names the tree and base it holds, so the files never pile up."""
    cmd_h = hashlib.sha256(gate["cmd"].encode()).hexdigest()[:16]
    k = "\0".join((os.path.realpath(str(path)), gate["name"], cmd_h, str(gate["timeout"])))
    return CACHE / f"gate-{hashlib.sha1(k.encode()).hexdigest()[:20]}.json"


def cached(path, gate, tree, base=None):
    if not tree:
        return None
    try:
        rec = json.loads(_cache_file(path, gate).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict) or rec.get("tree") != tree or rec.get("base") != base:
        return None
    if rec.get("result") == "pass":
        return rec
    fresh = time.time() - float(rec.get("ts") or 0) < FAIL_TTL
    return rec if rec.get("result") == "fail" and fresh else None


def _cacheable(rec):
    return rec["result"] == "pass" or (rec["result"] == "fail" and rec.get("rc") not in (126, 127) and not rec.get("edited"))


def _prune():
    cutoff = time.time() - PRUNE_DAYS * 86400
    for f in CACHE.glob("gate-*.json"):
        with contextlib.suppress(OSError):
            if f.stat().st_mtime < cutoff:
                f.unlink()


def store(path, gate, tree, rec, base=None):
    if not tree or not _cacheable(rec):
        return
    try:
        CACHE.mkdir(parents=True, exist_ok=True)
        _prune()
        f = _cache_file(path, gate)
        tmp = f.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_text(json.dumps(rec | {"base": base, "ts": int(time.time())}))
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


def _tail(buf):
    """The last OUT_MAX bytes a gate wrote: its output goes to a file, so a noisy command never fills memory."""
    try:
        size = buf.seek(0, os.SEEK_END)
        buf.seek(max(0, size - OUT_MAX))
        return buf.read().decode("utf-8", "replace")
    except (OSError, ValueError):
        return ""


@contextlib.contextmanager
def _reap_on_term(p):
    """A SIGTERM to us (an agent's shell timeout, a stopped tick) kills the gate's group too: it runs in its own session."""
    import threading  # noqa: PLC0415
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def on_term(signum, _frame):
        _kill(p)
        raise SystemExit(128 + signum)
    prev = signal.signal(signal.SIGTERM, on_term)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, prev)


def execute(gate, path, timeout=None):
    """Run one gate in path with its timeout (or a shorter one). -> {result: pass|fail|timeout, rc, secs, tail}."""
    t, limit = time.monotonic(), timeout or gate["timeout"]
    try:
        argv = shlex.split(gate["cmd"])
    except ValueError as e:
        return {"result": "fail", "rc": 2, "secs": 0.0, "tail": f"bad command: {e}"}
    if not argv:
        return {"result": "fail", "rc": 2, "secs": 0.0, "tail": "empty command"}
    env = os.environ | {"GREENLIGHT_LOCAL_GATE": gate["name"]}
    with tempfile.TemporaryFile() as buf:
        try:
            p = subprocess.Popen(argv, cwd=str(path), stdout=buf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 start_new_session=True, env=env)
        except FileNotFoundError:
            return {"result": "fail", "rc": 127, "secs": round(time.monotonic() - t, 3), "tail": f"command not found: {argv[0]}"}
        except OSError as e:
            return {"result": "fail", "rc": 126, "secs": round(time.monotonic() - t, 3), "tail": f"can't run {argv[0]}: {e.strerror}"}
        note = ""
        with _reap_on_term(p):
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
    return {"result": result, "rc": p.returncode, "secs": round(time.monotonic() - t, 3), "tail": sanitize(out)}


def run_gate(gate, path, tree, phase, base=None, timeout=None):
    """One gate, from the cache when this exact tree and base already ran it. A gate that edits the worktree fails."""
    with diag.span("local_gate", on=phase, name_h=diag.h(gate["name"])) as d:
        rec = cached(path, gate, tree, base)
        hit = rec is not None
        if not hit:
            rec = {"name": gate["name"], "tree": tree} | execute(gate, path, timeout)
            if tree and rec["result"] != "timeout" and tree_of(path) != tree:
                rec |= {"result": "fail", "edited": True,
                        "tail": (rec.get("tail") or "") + "\n(the gate changed files in the worktree: a local check must not edit files)"}
            if timeout and rec["result"] == "timeout":
                rec["budget"] = True  # cut short by the caller's budget, not the gate's own timeout
            store(path, gate, tree, rec, base)
        d.update(result=rec["result"], rc=rec.get("rc"), cached=hit, gate_secs=rec.get("secs"))
    return rec | {"name": gate["name"], "cached": hit}


def merge_base(path, target=None, sha="HEAD"):
    base = base_ref(path, target)
    return (_git(path, "merge-base", base, sha) or "").strip() or None if base else None


def run(path, project=None, phase="push", target=None, sha="HEAD", gates=None, budget=None):
    """Every gate for this phase whose globs match the diff, in order, stopping at the first that doesn't pass.
    budget: seconds all of them may take (a caller inside a timed tick); a gate that doesn't fit is skipped, and one cut
    short by it is a timeout marked `budget` (the caller can't tell it from a pass, so it shouldn't block on it).
    -> {ok, ran: [result], failed: result|None, skipped: [name], tree, untrusted, invalid}."""
    info = {"gates": gates, "invalid": [], "untrusted": False} if gates is not None else declared(project, path)
    out = {"ok": True, "ran": [], "failed": None, "skipped": [], "tree": None,
           "untrusted": info["untrusted"], "invalid": info["invalid"]}
    if info["invalid"]:
        diag.event("local_gate", on=phase, result="invalid", n=len(info["invalid"]), ok=False)
    if not info["gates"]:
        return out
    files = touched(path, target, sha)
    todo = []
    for g in info["gates"]:
        if applies(g, files, phase):
            todo.append(g)
        elif phase in g["on"]:
            out["skipped"].append(g["name"])
            diag.event("local_gate", on=phase, name_h=diag.h(g["name"]), result="skipped", ok=True)
    if not todo:
        return out
    out["tree"], base = tree_of(path), merge_base(path, target, sha)
    end = time.monotonic() + budget if budget else None
    for g in todo:
        left = int(end - time.monotonic()) if end else None
        if left is not None and left < 5:
            out["skipped"].append(g["name"])
            diag.event("local_gate", on=phase, name_h=diag.h(g["name"]), result="skipped", ok=True)
            continue
        rec = run_gate(g, path, out["tree"], phase, base, left if left is not None and left < g["timeout"] else None)
        out["ran"].append(rec)
        if rec["result"] != "pass":
            out["ok"], out["failed"] = False, rec
            break
    return out


def report(res, indent=""):
    """The lines an agent reads: one per gate that ran, then the failing gate's output tail."""
    lines = []
    for r in res.get("ran") or []:
        how = f"{r['result']}" + (f", exit {r['rc']}" if r["result"] == "fail" else "") + (", cached" if r.get("cached") else f", {r.get('secs', 0):.1f}s")
        lines.append(f"{indent}local gate {r['name']}: {how}")
    if f := res.get("failed"):
        lines.append(f"{indent}LOCAL GATE FAILED {f['name']} ({f['result']}" + (f", exit {f['rc']}" if f["result"] == "fail" else "") + ")")
        lines += [f"{indent}  {x}" for x in (f.get("tail") or "(no output)").splitlines()]
    for b in res.get("invalid") or []:
        lines.append(f"{indent}local gate ignored (can't parse): {b}")
    return lines


def failure_text(res, n=1200):
    """The failing gate as one block for a builder's brief or a re-review summary."""
    f = res.get("failed")
    if not f:
        return ""
    head = f"local gate `{f['name']}` {'timed out' if f['result'] == 'timeout' else 'failed with exit ' + str(f['rc'])}"
    return head + (f":\n{f['tail'][-n:]}" if f.get("tail") else "")


def _arg(args, flag, default=None):
    if flag in args:
        i = args.index(flag)
        v = args[i + 1] if i + 1 < len(args) else default
        del args[i:i + 2]
        return v
    return default


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    path = _arg(args, "--path", os.getcwd())
    project, target, phase = _arg(args, "--project"), _arg(args, "--target"), _arg(args, "--on", "push")
    as_json = "--json" in args
    if as_json:
        args.remove("--json")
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
    res = run(root, project, phase, target)
    print(json.dumps(res, indent=1) if as_json else "\n".join(report(res)) or "no local gate matched this diff")
    return 0 if res["ok"] else 3


if __name__ == "__main__":
    diag.install("local_gates")
    sys.exit(main())
