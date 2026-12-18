#!/usr/bin/env python3
"""diag: Greenlight's local diagnostic trail, structured so an AI can read it and nothing private gets in.

    diag.py tail [-n N] [--kind K] [--since 1h] [--run ID]   the newest events, JSON lines
    diag.py errors [--since 24h]                            failures grouped by (component, kind, error, class, where)
    diag.py summary [--since 24h]                           version, environment, config shape, span timings, recent automations
    diag.py bundle [--since 7d] [--out F|-]                 a bug-report bundle (summary, errors, recent events), re-checked for leaks
    diag.py report --title T [--body-file F|-] [--execute]  preview the GitHub issue for a bug; --execute files it (gh)
    diag.py doctor                                          setup checks: forge auth, agent CLIs, disk, the automations timer
    diag.py doctor --quick                                  the same without network checks (update.py's smoke test)
    diag.py version                                         {version, schema, compat, protocol}: the app checks it matches
    diag.py bench [--since 30d] [--json]                    the outcome scorecard per harness, model, step and repo, decision outcome rates (bench.py)
    diag.py review [--since 7d] [--no-desk] [--json]        weekly fleet review page + one Desk item with up to 3 proposals (fleet_review.py)

Events go to $GREENLIGHT_HOME/diag/events.jsonl, and the app's own events go to ~/Library/Logs/Greenlight/app.jsonl.
Both files rotate at 5 MB and keep three old copies. Nothing is uploaded.

Privacy holds by construction: a field is a number, a bool, or a string under a key in KEYS that matches TOKEN.
Free text (messages, argv, stderr, titles, goals, names) never fits that shape, so it is dropped and counted as
`dropped`. Names that events need to correlate go through h(), a salted hash; the salt never leaves this machine.
Errors are recorded by exception type, script frames and classify()'s class, never by message.
A bundle or report re-checks every string against audit.py's secret and personal-data patterns and leak.re: an event
that hits is left out, and if that check can't run, nothing is exported.
Stdlib only, and no greenlight import, so every script can use it. Writing never raises.
"""
import contextlib
import fcntl
import hashlib
import hmac
import json
import math
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import time
import traceback
import zlib
from pathlib import Path
from typing import Any

try:
    import bins
except ImportError:  # diag.py runs alone too: update.py smoke-tests a new version with just it
    bins = None  # type: ignore[assignment]

HERE = Path(__file__).resolve().parent
MAX = 5 << 20  # ponytail: size rotation, no compression; enough for a local trail
KEEP = 3
TOKEN = re.compile(r"[A-Za-z0-9_.:+-]{1,64}")  # no spaces, slashes or @: not a sentence, path or address
LONG = re.compile(r"[A-Za-z0-9]{25,}")  # a segment this long is a token or hash, not an enum
HASH = re.compile(r"[0-9a-f]{10}")
# string-valued keys. An identifier (a workspace, repo, MR or automation) goes under a key ending in _h, from h().
KEYS = {"kind", "comp", "v", "run", "tool", "sub", "sub_h", "err", "msg_class", "op", "name", "gate", "verdict", "provider",
        "harness", "model", "status", "engine", "did", "reason", "cmd", "page", "to", "forge", "ade", "step", "owner",
        "state", "on", "verb", "host_kind", "macos", "phase", "ping_kind", "role", "check", "outcome", "draw", "by", "card",
        "source", "tier", "runner", "guard", "result", "why", "via", "last", "last2", "last3", "turn_kind", "changed", "delivery", "version"}
# Built-in lifecycle / orchestrator step tokens allowed verbatim under `step`; custom stage names go hashed in `step_h`.
STEPS = frozenset({"mr_open", "ci_green", "no_conflicts", "verified", "review_bot", "milestone", "ready", "threads",
                   "approved", "merge", "plan", "parked", "automation", "goal", "freeform", "review", "done", "error",
                   "custom", "ci", "conflicts", "draft"})
FLOW_STATES = frozenset({"conflicts", "publish", "approval", "audit", "sibling", "ci", "ci_queued", "ci_running",
                         "verify", "human", "working", "parked", "done", "other"})
CLASSES = (  # first match wins: classify()
    ("rate_limit", r"rate.?limit|\b429\b|too many requests|usage limit|limit reached|out of (?:extra )?usage"),
    ("auth", r"\b401\b|\b403\b|unauthori[sz]ed|forbidden|authenticat|not logged in|log ?in|credential|token|publickey|invalid_grant|\boauth"),
    ("permission", r"permission denied|PermissionError|EACCES|operation not permitted|read-only file system"),
    ("timeout", r"timed? ?out|timeout|deadline"),
    ("network", r"could not resolve|name or service not known|no such host|connection (?:reset|refused|closed)|network|unreachable|"
                r"TLS|SSL|unexpected EOF|broken pipe"),
    ("transient", r"\b50[0234]\b|bad gateway|service unavailable"),
    ("not_found", r"\b404\b|not found|no such file|does not exist|unknown command"),
    ("conflict", r"\b409\b|conflict|non-fast-forward|rejected|already exists|\b422\b"),
    ("parse", r"json|decode|parse|expecting value|invalid literal"),
)
CLASS_RES = [(c, re.compile(p, re.I)) for c, p in CLASSES]
_comp = None
_ver = None
_leak: Any = False
KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}\Z")
KNOWN_KINDS = frozenset(  # question kinds safe to name in the trail and bench; any other is "custom"
    STEPS
    | {s.replace("_", "-") for s in STEPS}
    | {"agent-stuck", "agent-stalled", "agent-waiting", "asked", "audit-blocked", "auth-outage", "automation-failed",
       "bughunt-summary", "check-in", "ci-outage", "cleanup", "delete-workspace", "demotion", "eod-handoff", "fleet-review", "forge-outage", "keep-draft",
       "merge-held", "milestone", "morning-brief", "proactive", "promotion", "rereview", "review-request", "review-verdict", "signoff", "task-due", "task-stalled",
       "trust", "trust-prompt", "watch",
       "custom", "other"}
)


def leak(strict=False):
    """The owner's private-terms regex ($GREENLIGHT_HOME/leak.re, one per line), or None.
    When strict=True (used by export gate()), any read/regex error raises so export fails closed."""
    global _leak
    if _leak is False or (strict and _leak is None):
        f = home() / "leak.re"
        try:
            text = f.read_text()
        except FileNotFoundError:
            _leak = None
            return None
        except OSError:
            if strict:
                raise
            return None
        try:
            lines = [x.strip() for x in text.splitlines() if x.strip()]
            rx = re.compile("|".join(f"(?:{x})" for x in lines), re.I) if lines else None
            if rx and rx.search(""):
                raise re.error("leak.re matches empty string")
            _leak = rx
        except re.error:
            if strict:
                raise
            return None
    return _leak


def token(v):
    return bool(TOKEN.fullmatch(v)) and not LONG.search(v) and not (leak() and leak().search(v))


def home():
    return Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")


def path():
    return home() / "diag" / "events.jsonl"


def app_path():
    return Path.home() / "Library" / "Logs" / "Greenlight" / "app.jsonl"


def version():
    global _ver
    if _ver is None:
        root = HERE.parent
        try:
            _ver = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"], capture_output=True,
                                  text=True, timeout=3).stdout.strip() if (root / ".git").exists() else ""
        except (OSError, subprocess.SubprocessError):
            _ver = ""
        if not _ver:
            with contextlib.suppress(OSError):
                _ver = (root / "VERSION").read_text().strip()
        _ver = _ver if TOKEN.fullmatch(_ver or "") else "unknown"
    return _ver


def salt():
    f = home() / "diag" / "salt"
    with contextlib.suppress(OSError):
        s = f.read_bytes()
        if len(s) >= 16:
            return s
    # written whole, then linked in: a reader never sees it half-written, and two first runs agree on one salt
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f"salt.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as w:
        w.write(secrets.token_bytes(32))
    try:
        os.link(tmp, f)
    except FileExistsError:  # another process won, or an empty one is left from a crash mid-write
        if len(f.read_bytes()) < 16:
            os.replace(tmp, f)
    finally:
        tmp.unlink(missing_ok=True)
    return f.read_bytes()


def stat_key(path, st):
    """A file cache's key: (ino, mtime_ns, size, tag). Like git's racy-clean rule, a file changed in the last 2 s also keys on
    a checksum of its head: a same-size rewrite in place within one mtime tick (coarse on Linux) leaves the stat as it was."""
    tag = 0  # ponytail: checksums the first 64 KB only; a same-size in-place rewrite past that within one tick still hits
    if time.time_ns() - st.st_mtime_ns < 2_000_000_000:
        with contextlib.suppress(OSError), open(path, "rb") as fh:
            tag = zlib.crc32(fh.read(65536)) | 1 << 32  # never 0: a fresh entry never matches the settled key
    return (st.st_ino, st.st_mtime_ns, st.st_size, tag)


def h(value):
    """A name as a 10-hex salted hash: the same name matches across events, and the name itself is never written."""
    if value is None or value == "":
        return None
    try:
        d = hmac.new(salt(), str(value).encode(), hashlib.sha256).hexdigest()
        # never all digits: ten of them read as a phone number to the export check, which would leave the events out
        return next((d[i:i + 10] for i in range(len(d) - 9) if not d[i:i + 10].isdigit()), d[:10])
    except OSError:
        return None


def step_token(step):
    """(step, step_h) for an event: a built-in step verbatim, any other name as "custom" plus its hash."""
    if not step:
        return None, None
    return (step, None) if step in STEPS else ("custom", h(step))


REMOTE_RE = re.compile(r"(?:@|://)[^/:]+[:/](.+?)(?:\.git)?/?$")


def repo_of(path):
    """The forge project ("owner/repo") of the checkout at `path`, from its origin remote: what scan rows call `project`,
    so a repo_h from here matches one from a row. None when it isn't a git checkout or has no origin."""
    if not path:
        return None
    try:
        p = subprocess.run(["git", "-C", str(path), "remote", "get-url", "origin"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    m = REMOTE_RE.search(p.stdout.strip()) if p.returncode == 0 else None
    return m[1] if m else None


def toplevel(path="."):
    """The checkout's root, resolved: the worktree a wt_h names (orchestrate.py hashes a row's path the same way)."""
    try:
        p = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return os.path.realpath(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip() else None


# what each agent CLI sets in its tools' environment; the rest (agy, pi) are attributed through the worktree's dispatch instead
HARNESS_ENV = (("CLAUDECODE", "claude"), ("CODEX_THREAD_ID", "codex"), ("CODEX_SANDBOX", "codex"),
               ("GEMINI_CLI", "gemini"), ("OPENCODE", "opencode"))


def harness_env(env=None):
    """The agent CLI this process runs under, from the variable each one sets for its tools; None when it's none of them."""
    env = os.environ if env is None else env
    return next((name for var, name in HARNESS_ENV if env.get(var)), None)


def classify(text):
    """An error message as one class word, so the message itself is never stored."""
    text = str(text or "")
    return next((c for c, r in CLASS_RES if r.search(text)), "other")


def where(tb):
    """This codebase's frames in a traceback, innermost last: ["greenlight.py:112:run", ...]. Library frames are dropped."""
    out = []
    for f in traceback.extract_tb(tb):
        p = Path(f.filename)
        if (p.parent == HERE or p.parent == HERE.parent / "tests") and p.name != "diag.py":
            out.append(f"{p.name}:{f.lineno}:{f.name.strip('<>')}")
    return out[-6:]


def clean(fields):
    """Fields that fit the schema; the number dropped goes in `dropped`."""
    out: dict[str, Any] = {}
    dropped = 0
    lrx = leak()
    for k, v in fields.items():
        if v is None:
            continue
        if not isinstance(k, str) or not KEY_RE.fullmatch(k) or (lrx and lrx.search(k)):
            dropped += 1
            continue
        if isinstance(v, int):  # bool is a subclass of int; both are kept as-is
            out[k] = v
        elif isinstance(v, float):
            if math.isfinite(v):
                out[k] = round(v, 3)
            else:
                dropped += 1
        elif isinstance(v, str) and k.endswith("_h"):
            if HASH.fullmatch(v):
                out[k] = v
            else:
                dropped += 1
        elif isinstance(v, str) and k == "step":
            if v in STEPS:
                out[k] = v
            else:
                dropped += 1
        elif isinstance(v, str) and k in KEYS and token(v):
            out[k] = v
        elif isinstance(v, list) and k == "where" and all(isinstance(x, str) and token(x) for x in v):
            out[k] = v
        else:
            dropped += 1
    if dropped:
        out["dropped"] = out.get("dropped", 0) + dropped
    return out


def rotate(f):
    lock = f.with_name(".rotate.lock")
    with lock.open("a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        with contextlib.suppress(OSError):
            if not f.exists() or f.stat().st_size <= MAX:
                return
        for i in range(KEEP - 1, 0, -1):
            with contextlib.suppress(OSError):
                os.replace(f"{f}.{i}", f"{f}.{i + 1}")
        with contextlib.suppress(OSError):
            os.replace(f, f"{f}.1")


def event(kind, **fields):
    """Append one event. Never raises."""
    try:
        f = path()
        f.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            if f.stat().st_size > MAX:
                rotate(f)
        rec = clean({"ts": round(time.time(), 3), "v": version(), "comp": _comp or Path(sys.argv[0] or "py").stem,
                     "run": os.environ.get("GREENLIGHT_RUN"), "pid": os.getpid(), "kind": kind, **fields})
        line = (json.dumps(rec, separators=(",", ":")) + "\n").encode()
        fd = os.open(f, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)  # one write per line: O_APPEND keeps concurrent writers' lines whole
        finally:
            os.close(fd)
    except Exception:  # noqa: BLE001 - diagnostics must never break the thing they watch
        pass


def failure(e, tb=None):
    """An exception's recordable fields: type, class and frames, never its message."""
    return {"ok": False, "err": type(e).__name__, "msg_class": "timeout" if isinstance(e, subprocess.TimeoutExpired)
            else classify(e), "where": where(tb or e.__traceback__)}


@contextlib.contextmanager
def span(kind, **fields):
    """Time a block: yields a dict the block can add fields to (rc, rows, ...); records secs and ok, or the failure."""
    extra: dict = {}
    t = time.monotonic()
    try:
        yield extra
    except BaseException as e:
        if not isinstance(e, (KeyboardInterrupt, SystemExit, GeneratorExit)):
            event(kind, **{**fields, **failure(e), **extra, "secs": time.monotonic() - t})  # what the block set wins
        raise
    event(kind, **{**fields, "ok": True, **extra, "secs": time.monotonic() - t})


def install(comp):
    """Call once from a script's __main__: names the component, starts or joins a run id, records uncaught exceptions."""
    global _comp
    _comp = comp
    os.environ.setdefault("GREENLIGHT_RUN", secrets.token_hex(4))  # children inherit it: one run id across processes
    if bins:
        bins.ensure_path()  # ssh, launchd and systemd start us without the profile's PATH (~/.local/bin's wt, claude, …)
    prev = sys.excepthook

    def hook(t, e, tb):
        if not issubclass(t, KeyboardInterrupt):
            event("uncaught", **failure(e, tb))
        if t.__name__ == "ConfigError":  # subscriptions.py's: a config.json mistake, and the message says which
            print(e, file=sys.stderr)
            return
        prev(t, e, tb)
    sys.excepthook = hook


# ---- reading

def since(s):
    if not s:
        return 0
    m = re.fullmatch(r"(\d+)([smhd])", s)
    if not m:
        raise SystemExit(f"--since: use like 30m, 2h, 7d (got {s!r})")
    return time.time() - int(m[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m[2]]


def read(after=0, *, include_flow=False):
    """Every event, backend and (when it's on this machine) app, oldest first."""
    out = []
    for base in (path(), app_path()):
        for f in [Path(f"{base}.{i}") for i in range(KEEP, 0, -1)] + [base]:
            with contextlib.suppress(OSError):
                for line in f.read_text(errors="replace").splitlines():
                    with contextlib.suppress(ValueError):
                        e = json.loads(line)
                        if (isinstance(e, dict) and isinstance(e.get("ts", 0), int | float)
                                and (e.get("ts", 0) >= after or include_flow and e.get("kind") == "flow")):
                            out.append(e)
    return sorted(out, key=lambda e: e.get("ts", 0))


def failed(e):
    return e.get("ok") is False or "err" in e or e.get("kind") in ("uncaught", "js_error", "crash", "prev_crash")


def errors(events):
    groups: dict = {}
    for e in filter(failed, events):
        k = (e.get("comp"), e.get("kind"), e.get("err"), e.get("msg_class"), (e.get("where") or [None])[-1])
        g = groups.setdefault(k, {"comp": k[0], "kind": k[1], "err": k[2], "msg_class": k[3], "where": e.get("where"),
                                  "count": 0, "first": e.get("ts"), "last": None, "last_run": None})
        g["count"] += 1
        g["last"], g["last_run"], g["where"] = e.get("ts"), e.get("run"), e.get("where") or g["where"]
    return sorted(groups.values(), key=lambda g: -g["count"])


def pct(xs, p):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(p * len(xs)))], 3)


def unversioned_app(e):
    """An app event from a build with no CFBundleVersion (Diag.swift's v "unknown"): a dev or scratch launch, not a
    release. Such launches once made ~88% of a week's chat.send ssh_exits (~4 s each) and, pooled, hid the real p50 (~29 s)."""
    return e.get("comp") == "app" and e.get("v") == "unknown"


def spans(events):
    """Timing and failure rate per span kind (cmd split by tool, phase by name, audit by gate, the app's ssh_exit by verb)."""
    groups: dict = {}
    for e in events:
        if not isinstance(e.get("secs"), (int, float)) or isinstance(e.get("secs"), bool):
            continue
        label = str(e.get("kind")) + "".join(f".{e[k]}" for k in ("tool", "name", "gate", "verb") if k in e)
        groups.setdefault(label, []).append(e)
    return {k: {"n": len(v), "p50": pct([e["secs"] for e in v], .5), "p95": pct([e["secs"] for e in v], .95),
                "fail": round(sum(failed(e) for e in v) / len(v), 3)} for k, v in sorted(groups.items())}


def config_shape():
    """config.json's keys, with values only where they're enums, bools or numbers (never names or text)."""
    try:
        c = json.loads((home() / "config.json").read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(c, dict):
        return {}
    shape: dict[str, Any] = {}
    for k, v in c.items():
        if isinstance(v, (bool, int, float)) or v is None:
            shape[k] = v
        elif k in ("merge_method", "llm_harness") and isinstance(v, str) and token(v):
            shape[k] = v
        elif k == "agents" and isinstance(v, list):
            shape[k] = [a for a in v if a in _AGENT_CLIS]
        else:
            shape[k] = type(v).__name__
    return shape


def automations(n=10):
    out = []
    with contextlib.suppress(OSError):
        for line in (home() / "auto" / "runs.jsonl").read_text().splitlines()[-n:]:
            with contextlib.suppress(ValueError):
                r = json.loads(line)
                out.append(clean({"ts": r.get("ts"), "name_h": h(r.get("name")), "status": r.get("status"), "engine": r.get("engine"),
                                  "secs": r.get("secs"), **{k: r.get(k) for k in ("in_tokens", "out_tokens", "cost_cents")}}))
    return out


def crash_dir():
    return Path.home() / "Library" / "Logs" / "DiagnosticReports"


def crashes(after, n=5):
    """The app's macOS crash reports since `after`: exception, signal and the crashed thread's frames as image:symbol.
    Images by name, never path; a frame with a slash in it is dropped, and the export gate checks the rest.
    Only this machine's: with a remote host the bundle is built there, so the Mac's reports aren't in it."""
    def _mtime(p):
        try:
            return p.stat().st_mtime
        except OSError:
            return -1
    out = []
    for f in sorted(crash_dir().glob("[Gg]reenlight*.ips"), key=_mtime)[-n:]:
        try:
            mt = f.stat().st_mtime
            if mt < after:
                continue
            head, body = f.read_text(errors="replace").split("\n", 1)
            hd, b = json.loads(head), json.loads(body)
            if not str(b.get("codeSigningID") or "").startswith("dev.greenlight."):
                continue  # another app whose name starts with Greenlight
            imgs = ["greenlight-dev" if str(i.get("name") or "").lower().startswith("greenlight-") else (i.get("name") or "?")
                    for i in b.get("usedImages", [])]
            th = b.get("threads", [])[b.get("faultingThread", 0)]
            frames = []
            for fr in th.get("frames", [])[:12]:
                i = fr.get("imageIndex")
                img = imgs[i] if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < len(imgs) else "?"
                x = f"{img}:{fr.get('symbol', hex(fr.get('imageOffset', 0)))}"[:160]
                if "/" not in x:
                    frames.append(x)
            ex = b.get("exception") or {}
            out.append({"ts": round(mt), "v": str(hd.get("build_version") or "")[:12], "exc": ex.get("type"),
                        "signal": ex.get("signal"), "frames": frames})
        except (OSError, ValueError, IndexError, AttributeError, TypeError):
            continue  # ponytail: an unreadable report is skipped, not reported
    return out


_AGENT_CLIS = ("claude", "codex", "opencode", "pi", "gemini", "agy")  # harness.H's names (tests/test_contracts.py checks)


def _harness_bin_override(name):
    try:
        h = json.loads((home() / "config.json").read_text()).get("harnesses")
    except (OSError, ValueError, AttributeError):
        return None
    entry = h.get(name) if isinstance(h, dict) else None
    return entry.get("bin") if isinstance(entry, dict) else None


def _is_exec(p):
    return bins.is_executable(p) if bins else bool(p) and os.path.isfile(p) and os.access(p, os.X_OK)


def _cli(name):
    """Whether the CLI runs here as greenlight would find it (harnesses.<h>.bin, overrides, PATH, ~/.local/bin, …)."""
    ov = _harness_bin_override(name) if name in _AGENT_CLIS else None
    if bins:
        p = bins.find(name, env="WORKTRUNK_BIN" if name == "wt" else None, override=ov)
    else:
        p = (os.path.expanduser(ov.strip()) if isinstance(ov, str) and ov.strip() else None) or shutil.which(name)
    if not p and name in _AGENT_CLIS:
        alt = os.path.expanduser(f"~/.{name}/bin/{name}")
        if _is_exec(alt):
            return True
    return bool(p) and (_is_exec(p) if os.sep in p else bool(shutil.which(p)))


def _doctor_ade(add):
    try:
        import ade
        n = ade.name(migrate=False)
        add("ade", True, state=n, imported=(home() / "imported.json").exists())
        if not ade.config_ok():  # config.json's "ade" names no backend: ignored, the user's to fix
            add("ade_config", False, state="invalid")
        if n == "native":  # its agents run in tmux, its workspaces are Worktrunk's
            for label, cmd_name in (("tmux", "tmux"), ("git", "git"), ("worktrunk", "wt")):
                found = _cli(cmd_name)
                add(label, found, state=None if found else "missing")
    except RuntimeError:
        add("ade", False, state="invalid")
    except ImportError:
        pass  # standalone diagnostics in an incomplete install


def doctor(quick=False):
    """Setup checks an AI can read: each {check, ok, ...}, numbers and enums only.
    quick: no network (skips glab/gh auth), for update.py's smoke test of a new version."""
    out = []

    def add(check, ok, **kw):
        out.append(clean({"check": check, "ok": ok, **kw}))
    for tool in () if quick else ("glab", "gh"):
        if not (exe := bins.find(tool) if bins else shutil.which(tool)):
            add(f"{tool}_auth", None, state="missing")
            continue
        try:
            with span("cmd", tool=tool, sub="auth") as d:
                p = subprocess.run([exe, "auth", "status"], capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
                cls = classify(p.stderr + p.stdout) if p.returncode else None
                d.update(rc=p.returncode, msg_class=cls, ok=p.returncode == 0)
            add(f"{tool}_auth", p.returncode == 0, rc=p.returncode, msg_class=cls)
        except (OSError, subprocess.SubprocessError) as e:
            add(f"{tool}_auth", False, **{k: v for k, v in failure(e).items() if k != "ok"})
    add("python", sys.version_info >= (3, 12), version=f"{sys.version_info.major}.{sys.version_info.minor}")
    cfg_path = home() / "config.json"
    cfg_raw: dict[str, Any] = {}
    if cfg_path.exists():
        try:
            parsed = json.loads(cfg_path.read_text())
            if isinstance(parsed, dict):
                cfg_raw = parsed
                add("config_json", True)
            else:
                add("config_json", False, state="invalid")
        except (OSError, ValueError):
            add("config_json", False, state="invalid")
    agents = cfg_raw.get("agents")
    if isinstance(agents, list) and agents:
        for a in agents:
            if a in _AGENT_CLIS:
                add(f"agent_{a}", _cli(a))
    else:
        found = [a for a in _AGENT_CLIS if _cli(a)]
        add("agent_cli", bool(found), n=len(found))
    s1 = cfg_raw.get("system_one")
    s1_prov = s1 if isinstance(s1, str) else s1.get("provider", "local") if isinstance(s1, dict) else "local"
    aud_raw = cfg_raw.get("audit")
    aud = aud_raw if isinstance(aud_raw, dict) else {}
    if s1_prov == "local" and aud.get("require_model", True):
        add("system_one", None, state="local")
    with contextlib.suppress(OSError):
        free = shutil.disk_usage(home() if home().exists() else Path.home()).free / 1e9
        add("disk", free > 1, free_gb=round(free, 1))
    add("home_writable", os.access(home(), os.W_OK) if home().exists() else os.access(home().parent, os.W_OK))
    try:
        autos = json.loads((home() / "automations.json").read_text())
    except (OSError, ValueError):
        autos = {}
    if not isinstance(autos, dict):
        autos = {}
    if any(isinstance(a, dict) and a.get("enabled", True) for a in autos.values()):
        tick = home() / "auto" / "last_tick"
        age = time.time() - tick.stat().st_mtime if tick.exists() else None
        add("auto_timer", age is not None and age < 600, state="missing" if age is None else "stale" if age >= 600 else "fresh",
            age_secs=round(age) if age is not None else None)
    dead = 0
    for f in [*(home() / "auto").glob("*.pid"), *home().glob("orchestrator-phase-*.pid")]:
        with contextlib.suppress(OSError, ValueError, TypeError, AttributeError):
            t = f.read_text()
            pid = int(json.loads(t).get("phase") if t.lstrip().startswith("{") else t)
            if pid <= 0:
                continue
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                dead += 1
            except PermissionError:
                pass
    add("stale_pids", dead == 0, n=dead)
    _doctor_driver(add, autos, quick=quick)
    _doctor_ade(add)
    _doctor_ios(add, quick=quick)
    return {"ok": all(c.get("ok") is not False for c in out), "checks": out}


def _etime_secs(t):
    """ps's etime ([[dd-]hh:]mm:ss) in seconds."""
    days, _, hms = t.strip().rpartition("-")
    secs = 0
    for part in hms.split(":"):
        secs = secs * 60 + int(part)
    return secs + int(days or 0) * 86400


def _doctor_driver(add, autos, now=None, quick=False):
    """What moves work along with nobody at the keyboard, and what can stop it: a tick driver (an automation's timer
    or `microtick.py watch`), queued micro-ticks nothing drained, the Mac's tmux server inside an app's coalition (a
    Force Quit of that app ends every agent: tmux_server.py) and --uitest apps left running (each a Dock icon to quit)."""
    now = time.time() if now is None else now
    ps = ""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        if not quick and (exe := shutil.which("ps")):  # quick: no commands at all (update.py's smoke test)
            ps = subprocess.run([exe, "-axo", "pid=,etime=,command="], capture_output=True, text=True, timeout=10).stdout
    watch = bool(re.search(r"python[\w.]*\s+\S*microtick\.py watch", ps, re.I))  # the watcher (Homebrew's is .../Python), not a grep for it
    timed = any(isinstance(a, dict) and a.get("enabled", True) for a in autos.values())  # ponytail: any automation
    late, pending = 0, 0
    for f in (home() / "microticks").glob("*.json"):
        with contextlib.suppress(OSError, ValueError, TypeError, AttributeError):
            rec = json.loads(f.read_text())
            if rec.get("pending"):
                pending += 1
                late += bool(now - float(rec.get("due") or now) > 300)
    if timed or ps:  # no process list (quick, or ps failed): a watcher can't be ruled out
        need_driver = bool(autos) or pending > 0
        ok_driver: bool | None = True if (timed or watch) else (False if need_driver else None)
        add("tick_driver", ok_driver, state="timer" if timed else "watch" if watch else "none")
    add("microticks_overdue", late == 0, n=late)
    stray = 0
    for ln in ps.splitlines():
        with contextlib.suppress(ValueError):
            _pid, etime, cmd = ln.split(None, 2)
            stray += "--uitest" in cmd and "/Greenlight" in cmd and _etime_secs(etime) > 3600  # uitest.py's or macos_app's
    if ps:
        add("stray_uitest_apps", stray == 0, n=stray)
    if sys.platform == "darwin" and not quick:
        with contextlib.suppress(Exception):
            import tmux_server  # noqa: PLC0415

            st = tmux_server.status()
            if st.get("running") and st.get("launchd") is not None:
                add("tmux_server", st["launchd"], state="launchd" if st["launchd"] else "app_coalition")
            if st.get("running") and (fd := tmux_server.fds(st["pid"])):  # past the limit, every new tmux client is dropped
                add("tmux_fds", fd["n"] < fd["limit"] * 0.8, n=fd["n"], limit=fd["limit"])
            # 2+ on the socket's path, or 1 that doesn't answer: launches refuse to start a server until it's sorted out
            add("tmux_servers", st.get("servers", 0) == (1 if st.get("running") else 0), n=st.get("servers", 0))


def _doctor_ios(add, quick=False):
    """Optional iOS toolchain / Mac bridge readiness checks for diag.py doctor."""
    if quick:
        return
    if sys.platform == "darwin":
        exe = shutil.which("xcode-select")
        if not exe:
            add("ios_xcode", None, state="missing")
            return
        try:
            p = subprocess.run([exe, "-p"], capture_output=True, text=True, timeout=10)
            dev_dir = p.stdout.strip()
            has_xcode = p.returncode == 0 and ".app/Contents/Developer" in dev_dir
            add("ios_xcode", True if has_xcode else None, state="xcode" if has_xcode else "clt_only" if p.returncode == 0 else "missing")
        except (OSError, subprocess.SubprocessError):
            add("ios_xcode", None, state="missing")
        return
    try:
        cfg = json.loads((home() / "config.json").read_text())
        mac_host = (cfg.get("ios") or {}).get("mac_host") if isinstance(cfg, dict) else None
    except (OSError, ValueError, AttributeError):
        mac_host = None
    if mac_host:
        try:
            import ios_bridge

            st = ios_bridge.status(str(mac_host))
            add("ios_mac_bridge", bool(st.get("ok")), state="reachable" if st.get("ok") else "unreachable")
        except Exception:  # noqa: BLE001 - doctor never crashes on optional iOS bridge check
            add("ios_mac_bridge", False, state="unreachable")


def usage(events):
    """Chat turns and automation runs per harness.model: counts, tokens in and out, cost (Claude's; the others report none)."""
    out: dict = {}
    for e in events:
        if e.get("kind") in ("chat_turn", "automation") and (e["kind"] == "chat_turn" or e.get("engine") not in (None, "orchestrator")):
            sub = e.get("sub_h")
            sub_key = f".{sub}" if sub and sub != h("default") else ""
            key = f"{e.get('harness') or e.get('engine') or '?'}{sub_key}.{e.get('model') or 'default'}"
            u = out.setdefault(key, {"turns": 0, "runs": 0, "in_tokens": 0, "out_tokens": 0, "cost_usd": 0.0})
            u["turns" if e["kind"] == "chat_turn" else "runs"] += 1
            u["in_tokens"] += e.get("in_tokens") or 0
            u["out_tokens"] += e.get("out_tokens") or 0
            u["cost_usd"] = round(u["cost_usd"] + (e.get("cost_cents") or 0) / 100, 5)
    return out


def stage(events):
    """The voice stage (#208): draws by who asked (chief, fast, dwim, app) and by draw, and per turn the seconds from its start
    to its first card and to its last (a wait card or the turn's held card is neither; a turn with only those isn't timed). `fast_turns` is how many turns the fast model drew in."""
    by: dict[str, int] = {}
    draws: dict[str, int] = {}
    turns: dict[tuple, dict[str, Any]] = {}
    n = 0
    for e in events:
        if e.get("kind") != "stage":
            continue
        n += 1
        by[str(e.get("by"))] = by.get(str(e.get("by")), 0) + 1
        draws[str(e.get("draw"))] = draws.get(str(e.get("draw")), 0) + 1
        at = e.get("at")
        if "turn" not in e or not isinstance(at, (int, float)) or isinstance(at, bool):
            continue
        t = turns.setdefault((e.get("run"), e.get("turn")), {"first": None, "last": None, "fast": False})
        if e.get("draw") not in ("wait", "hold"):  # a wait card ("Listening" after a stop) or the held card isn't the answer
            t["first"] = at if t["first"] is None else min(t["first"], at)
            t["last"] = at if t["last"] is None else max(t["last"], at)
        t["fast"] = t["fast"] or e.get("by") == "fast"
    out: dict[str, Any] = {"draws": n, "by": by, "draw": draws, "turns": len(turns),
                           "fast_turns": sum(t["fast"] for t in turns.values())}
    for name, xs in (("first_draw", [t["first"] for t in turns.values() if t["first"] is not None]),
                     ("last_draw", [t["last"] for t in turns.values() if t["last"] is not None])):
        out[name] = {"n": len(xs), "p50": pct(xs, .5), "p95": pct(xs, .95)} if xs else {"n": 0}
    return out


SAMPLE_FIELDS = ("rss_mb", "footprint_mb", "cpu_pct", "wc_n", "wc_mb", "wc_max_mb", "wc_cpu_pct", "gpu_mb", "gpu_cpu_pct")


def app_health(events):
    """The Mac app's `sample` (p50/p95 per number, the app's and its WebKit helpers', and which page held the biggest WebContent)
    and its `hang`s: how many, awake p50/p95, how many spanned a system sleep, began with the screen off or the app in the
    background, the handler main was stuck in (`op`, with `op_secs` p50/p95; `no_op` counts this build's hangs outside every
    wrapped handler) and the newest breadcrumb (`last`) before them."""
    samples = [e for e in events if e.get("kind") == "sample"]
    hangs = [e for e in events if e.get("kind") == "hang"]

    def nums(xs, k):
        return [e[k] for e in xs if isinstance(e.get(k), int | float) and not isinstance(e.get(k), bool)]

    def tally(xs, k):
        out: dict[str, int] = {}
        for e in xs:
            if isinstance(e.get(k), str):
                out[e[k]] = out.get(e[k], 0) + 1
        return dict(sorted(out.items(), key=lambda kv: -kv[1])[:10])

    sample: dict[str, Any] = {"n": len(samples), "page": tally(samples, "page")}
    for k in SAMPLE_FIELDS:
        if v := nums(samples, k):
            sample[k] = {"n": len(v), "p50": pct(v, .5), "p95": pct(v, .95)}
    secs, op_secs = nums(hangs, "secs"), nums(hangs, "op_secs")
    hang = {"n": len(hangs), "slept": sum(e.get("slept") is True for e in hangs),
            "screen_off": sum(e.get("screen_on") is False for e in hangs), "inactive": sum(e.get("active") is False for e in hangs),
            "op": tally(hangs, "op"), "no_op": sum("wall_secs" in e and "op" not in e for e in hangs), "last": tally(hangs, "last"),
            **({"p50": pct(secs, .5), "p95": pct(secs, .95)} if secs else {}),
            **({"op_secs": {"p50": pct(op_secs, .5), "p95": pct(op_secs, .95)}} if op_secs else {})}
    return {"sample": sample, "hang": hang}


def _round_summary(rounds):
    """Roll up `round {n, settled, answered, secs}` events into counts, per-day distribution, totals and duration."""
    def real(x):  # a finite number, not a bool; an int is always finite (math.isfinite raises OverflowError on a huge one)
        return isinstance(x, (int, float)) and not isinstance(x, bool) and (isinstance(x, int) or math.isfinite(x))

    by_day: dict[str, int] = {}
    for e in rounds:
        if real(ts := e.get("ts")):
            with contextlib.suppress(OverflowError, OSError, ValueError):
                day = time.strftime("%Y-%m-%d", time.gmtime(ts))
                by_day[day] = by_day.get(day, 0) + 1
    daily = list(by_day.values())
    secs = [e["secs"] for e in rounds if real(e.get("secs")) and e["secs"] >= 0]

    def total(k):
        return sum(e[k] for e in rounds if isinstance(e.get(k), int) and not isinstance(e.get(k), bool) and e[k] >= 0)

    return {
        "n": len(rounds),
        "per_day": {"days": len(daily), "median": pct(daily, .5), "p90": pct(daily, .9)} if daily else {"days": 0},
        "decisions": total("n"),
        "settled": total("settled"),
        "answered": total("answered"),
        **({"median_secs": pct(secs, .5), "p90_secs": pct(secs, .9)} if secs else {}),
    }


def _checkin_summary(checkins):
    """Roll up `checkin {via, state, secs, acted}` events into per-day counts and short no-action checks (#650)."""
    def real(x):
        return isinstance(x, (int, float)) and not isinstance(x, bool) and (isinstance(x, int) or math.isfinite(x))

    def tally(k):
        out: dict[str, int] = {}
        for e in checkins:
            v = e.get(k)
            key = v if isinstance(v, str) and token(v) else "other"
            out[key] = out.get(key, 0) + 1
        return dict(sorted(out.items(), key=lambda kv: (-kv[1], kv[0])))

    by_day: dict[str, int] = {}
    secs: list[float] = []
    no_action = 0
    short_no_action = 0
    for e in checkins:
        if real(ts := e.get("ts")):
            with contextlib.suppress(OverflowError, OSError, ValueError):
                day = time.strftime("%Y-%m-%d", time.gmtime(ts))
                by_day[day] = by_day.get(day, 0) + 1
        s = e.get("secs")
        valid_s = real(s) and s >= 0
        if valid_s:
            secs.append(float(s))
        if e.get("acted") is False:
            no_action += 1
            if valid_s and s < 60:
                short_no_action += 1
    daily = list(by_day.values())
    return {
        "n": len(checkins),
        "per_day": {"days": len(daily), "median": pct(daily, .5), "p90": pct(daily, .9)} if daily else {"days": 0},
        "no_action": no_action,
        "short_no_action": short_no_action,
        "via": tally("via"),
        "by_state": tally("state"),
        **({"median_secs": pct(secs, .5), "p90_secs": pct(secs, .9)} if secs else {}),
    }


def attention(events):
    """The app's `notify`, `ping_open`, `round`, and `checkin` trail: banners shown per UTC day (median, p90), suppressed
    by reason, shown by ping_kind, first-open latency (`age_s`, by `via`), Desk rounds per day, and check-ins per day."""
    notifies = [e for e in events if e.get("kind") == "notify"]
    shown = [e for e in notifies if e.get("shown") is True]
    suppressed = [e for e in notifies if e.get("shown") is False]
    opens = [e for e in events if e.get("kind") == "ping_open"]
    rounds = [e for e in events if e.get("kind") == "round"]
    checkins = [e for e in events if e.get("kind") == "checkin"]

    def tally(xs, k, default=None):
        out: dict[str, int] = {}
        for e in xs:
            v = e.get(k)
            if isinstance(v, str) and token(v):
                out[v] = out.get(v, 0) + 1
            elif default is not None:
                out[default] = out.get(default, 0) + 1
        return dict(sorted(out.items(), key=lambda kv: (-kv[1], kv[0])))

    by_day: dict[str, int] = {}
    for e in notifies:
        ts = e.get("ts")
        if isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts):
            with contextlib.suppress(OverflowError, OSError, ValueError):
                day = time.strftime("%Y-%m-%d", time.gmtime(ts))
                by_day[day] = by_day.get(day, 0) + (1 if e.get("shown") is True else 0)
    daily = list(by_day.values())
    ages = [e["age_s"] for e in opens
            if isinstance(e.get("age_s"), (int, float)) and not isinstance(e.get("age_s"), bool)
            and math.isfinite(e["age_s"]) and e["age_s"] >= 0]
    return {
        "shown": len(shown),
        "shown_per_day": {"days": len(daily), "median": pct(daily, .5), "p90": pct(daily, .9)} if daily else {"days": 0},
        "suppressed": tally(suppressed, "why", default="other"),
        "by_kind": tally(shown, "ping_kind", default="other"),
        "open": {
            "n": len(opens),
            "via": tally(opens, "via", default="other"),
            **({"median_age_s": pct(ages, .5), "p90_age_s": pct(ages, .9)} if ages else {}),
        },
        "rounds": _round_summary(rounds),
        "check_ins": _checkin_summary(checkins),
    }


def ade_name():
    """The workspace backend in use (ade.py), or "invalid" when GREENLIGHT_ADE names none."""
    try:
        import ade
        return ade.name(migrate=False)
    except Exception:  # noqa: BLE001 - a bad GREENLIGHT_ADE must not take the summary down
        return "invalid"


def summary(after, events=None):
    """`spans` leaves out unversioned app builds' events (unversioned_app), so ssh_exit.chat.send is real use;
    `spans_unversioned_app` has theirs on their own."""
    events = read(after) if events is None else events
    now = time.time()
    return {
        "version": version(),
        "env": {"os": platform.system(), "os_release": platform.release(), "python": platform.python_version(),
                "ade": ade_name(),
                "clis": {c: _cli(c)
                         for c in ("glab", "gh", "wt", *_AGENT_CLIS)}},
        "config": config_shape(),
        "events": len(events),
        "errors_1h": sum(failed(e) for e in events if e.get("ts", 0) > now - 3600),
        "errors_24h": sum(failed(e) for e in events if e.get("ts", 0) > now - 86400),
        "top_errors": errors(events)[:10],
        "spans": spans([e for e in events if not unversioned_app(e)]),
        "spans_unversioned_app": spans(list(filter(unversioned_app, events))),
        "usage": usage(events),
        "stage": stage(events),
        "app": app_health(events),
        "attention": attention(events),
        "automations": automations(),
        "crashes": crashes(after),
    }


# ---- export: a bug-report bundle and the issue it files. Only ever on the user's say-so.

REPO = os.environ.get("GREENLIGHT_BUG_REPO") or "cbarraford/greenlight"
ISSUE_MAX = 60000  # GitHub's issue body limit is 65536
BUNDLE_EVENTS = 500


def strings(o):
    """Every string in a JSON value, dict keys included."""
    if isinstance(o, str):
        yield o
    elif isinstance(o, dict):
        for k, v in o.items():
            yield str(k)
            yield from strings(v)
    elif isinstance(o, list):
        for v in o:
            yield from strings(v)


def gate():
    """The export check: text -> the kind of thing it leaks, or None. Raises when it can't be built, so nothing exports."""
    import _gl.redaction as redaction  # stdlib-only leaf; late so writing events never needs it
    lrx = leak(strict=True)
    res = [*redaction.SECRET_RES, *redaction.PERSONAL_RES] + ([(lrx, "a private term")] if lrx else [])
    return lambda text: next((why for rx, why in res if rx.search(text)), None)


def bundle(after, app_events=(), hit=None):
    """Summary, errors and the newest events, every event re-cleaned and checked: one that hits the gate is left out."""
    hit = hit or gate()
    seen, kept, left_out = set(), [], 0
    for e in sorted([*read(after), *(x for x in app_events if isinstance(x, dict))], key=lambda e: e.get("ts", 0)):
        key = json.dumps(e, sort_keys=True)
        if key in seen:  # the app's events, when it shares this machine, arrive both ways
            continue
        seen.add(key)
        c = clean(e)  # written by an older version, or by the app: the schema is checked again
        if any(hit(x) for x in strings(c)):
            left_out += 1
        else:
            kept.append(c)
    summ = summary(after, kept)  # over the checked events only, the app's from a remote host included
    summ.pop("top_errors", None)  # the same as errors below
    summ["crashes"] = [c for c in summ["crashes"] if not any(hit(x) for x in strings(c))]
    b = {"manifest": {"format": 1, "created": round(time.time()), "version": version(), "since": round(after),
                      "events": len(kept), "left_out": left_out},
         "summary": summ, "doctor": doctor(), "errors": errors(kept), "events": kept[-BUNDLE_EVENTS:]}
    why = next((w for w in map(hit, strings({k: b[k] for k in ("summary", "doctor", "errors")})) if w), None)
    if why:
        raise SystemExit(f"diag: the summary would export {why}; nothing written")
    return b


def save(b, f=None):
    f = Path(f) if f else home() / "diag" / f"bundle-{time.strftime('%Y%m%d-%H%M%S')}.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as w:
        json.dump(b, w, indent=1)
    return f


def issue_body(text, b):
    """The user's description, then the bundle's summary, errors and as many of the newest events as fit."""
    head = (text.strip() or "_(no description)_") + f"\n\n---\nGreenlight `{b['manifest']['version']}`, diagnostics from `diag.py report`" \
        f" ({b['manifest']['events']} events, {b['manifest']['left_out']} left out by the privacy check).\n\n"

    def render(ev):
        d = {"summary": b["summary"], "doctor": b.get("doctor"), "errors": b["errors"][:20], "events": ev}
        return head + "<details><summary>Diagnostics</summary>\n\n```json\n" + json.dumps(d, indent=1) + "\n```\n</details>\n"
    ev = b["events"][-200:]
    out = render(ev)
    while len(out) > ISSUE_MAX and ev:  # ponytail: drops events in halves, oldest first; fine at 200
        ev = ev[len(ev) // 2 + 1:]
        out = render(ev)
    if len(out) > ISSUE_MAX:  # still too long without events: cut the JSON, and keep the fence and details closed
        tail = "\n…(cut: the full data is in `diag.py bundle`)\n```\n</details>\n"
        out = out[:ISSUE_MAX - len(tail)] + tail
    return out


def report(title, text, app_events=(), execute=False, inline=False, shown=None):
    """Preview (default) or file the bug as an issue on REPO. The title and description are checked like the events.
    `shown`: the body a preview returned, filed as it was seen (checked again) instead of rebuilt with newer events."""
    hit = gate()
    for what, t in (("title", title), ("description", text), ("report", shown)):
        why = hit(t or "")
        if why:
            return {"ok": False, "blocked": what, "reason": f"the {what} contains {why}: take it out and try again"}
    if not (title or "").strip():
        return {"ok": False, "blocked": "title", "reason": "a bug report needs a title"}
    b = bundle(since("7d"), app_events, hit)
    out = {"ok": True, "repo": REPO, "title": title.strip(), "body": shown[:ISSUE_MAX] if execute and shown else issue_body(text or "", b),
           "bundle": str(save(b, home() / "diag" / "bundle-report.json"))}  # one file, overwritten: previews don't pile up
    if inline:
        out["data"] = b
    if not execute:
        return {**out, "preview": True}
    gh = bins.find("gh") if bins else shutil.which("gh")
    if not (gh and (_is_exec(gh) if os.sep in gh else bool(shutil.which(gh)))):
        import urllib.parse
        q = urllib.parse.urlencode({"title": out["title"], "body": (text or "").strip()[:4000] + "\n\n(Attach the diagnostics bundle from `diag.py bundle`.)"})
        return {**out, "filed": False, "url": f"https://github.com/{REPO}/issues/new?{q}"}
    with span("report", tool="gh") as d:
        p = subprocess.run([gh, "issue", "create", "--repo", REPO, "--title", out["title"], "--body-file", "-"],
                           input=out["body"], capture_output=True, text=True, timeout=60)
        d.update(rc=p.returncode, msg_class=classify(p.stderr) if p.returncode else None)
    if p.returncode:
        return {**out, "ok": False, "filed": False, "reason": (p.stderr.strip() or "gh issue create failed")[-500:]}
    return {**out, "filed": True, "url": p.stdout.strip().splitlines()[-1] if p.stdout.strip() else ""}


def _maybe_run_review(raw_args):
    if raw_args[:1] != ["review"]:
        return False
    import fleet_review  # noqa: PLC0415 - lazy so diag.py runs standalone (update.py smoke test)
    if rc := fleet_review.main(raw_args[1:], prog="diag.py review"):
        sys.exit(rc)
    return True


def main(argv=None):
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if _maybe_run_review(raw_args):
        return
    import argparse
    ap = argparse.ArgumentParser(prog="diag.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("tail")
    t.add_argument("-n", type=int, default=50)
    t.add_argument("--kind")
    t.add_argument("--since")
    t.add_argument("--run")
    for name in ("errors", "summary"):
        sub.add_parser(name).add_argument("--since", default="24h")
    b = sub.add_parser("bundle")
    b.add_argument("--since", default="7d")
    b.add_argument("--out", help="a file, or - for stdout (default: a new file in $GREENLIGHT_HOME/diag)")
    sub.add_parser("doctor").add_argument("--quick", action="store_true", help="no network checks")
    sub.add_parser("version")
    bn = sub.add_parser("bench")
    bn.add_argument("--since", default="30d")
    bn.add_argument("--json", action="store_true", help="one JSON object (default: the same, indented)")
    r = sub.add_parser("report")
    r.add_argument("--title", default="")
    r.add_argument("--body-file", help="the description: a file, or - for stdin")
    r.add_argument("--json", action="store_true", help='stdin is {"title", "body", "app_events", "shown"} (the app); the result includes the bundle')
    r.add_argument("--execute", action="store_true", help="file it; without this, only a preview")
    a = ap.parse_args(raw_args)
    if a.cmd == "tail":
        ev = [e for e in read(since(a.since)) if (not a.kind or e.get("kind") == a.kind) and (not a.run or e.get("run") == a.run)]
        for e in (ev[-a.n:] if a.n > 0 else []):
            print(json.dumps(e))
    elif a.cmd == "errors":
        print(json.dumps(errors(read(since(a.since))), indent=1))
    elif a.cmd == "version":
        import update  # lazy: update imports diag
        print(json.dumps(update.version_info()))
    elif a.cmd == "bench":
        import bench  # lazy: diag.py runs alone too (update.py's smoke test)
        with span("bench"):
            out = bench.compute(since(a.since))
        print(json.dumps(out) if a.json else json.dumps(out, indent=1))
    elif a.cmd == "doctor":
        d = doctor(a.quick)
        print(json.dumps(d, indent=1))
        sys.exit(0 if d["ok"] else 1)
    elif a.cmd == "bundle":
        bd = bundle(since(a.since))
        if a.out == "-":
            print(json.dumps(bd, indent=1))
        elif a.out:
            print(save(bd, a.out))
        else:
            print(save(bd))
    elif a.cmd == "report":
        if a.json:
            j = json.loads(sys.stdin.read() or "{}")
            j = j if isinstance(j, dict) else {}
            title, text, app = str(j.get("title") or ""), str(j.get("body") or ""), j.get("app_events") or []
            shown = j.get("shown") if isinstance(j.get("shown"), str) else None
        else:
            title, app, shown = a.title, [], None
            try:
                text = sys.stdin.read() if a.body_file == "-" else Path(a.body_file).read_text() if a.body_file else ""
            except OSError as e:
                print(json.dumps({"ok": False, "reason": f"can't read the description: {e.strerror or type(e).__name__}"}))
                sys.exit(1)
        try:
            res = report(title, text, app if isinstance(app, list) else [], a.execute, inline=a.json, shown=shown)
        except ImportError:  # failed closed: say why, as JSON, so the app can show it
            res = {"ok": False, "reason": "the privacy check (audit.py) couldn't load, so nothing was exported"}
        except SystemExit as e:
            res = {"ok": False, "reason": str(e.code)}
        print(json.dumps(res, indent=1))
        sys.exit(0 if res["ok"] else 1)
    else:
        print(json.dumps(summary(since(a.since)), indent=1))


if __name__ == "__main__":
    install("diag")
    main()
