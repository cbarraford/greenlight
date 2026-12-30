"""Plan usage per agent provider: the footer's meters in Greenlight Center and the Basement (#193).

  current(agents=None, refresh_ok=True, since=0, force=False) -> [provider], in config `agents` order (installed and signed-in ones only)
  provider: {id, name, state: ok|failed|na, windows: [{label, pct, resets}], plan?, note?, at?, src?}
    pools: display windows including scoped limits. The original windows list remains separate for older clients.
    pct: 0-100 used; resets: epoch seconds or None; at: when the windows were read (a failed refresh keeps the last ones)
  `usage.py [--force]` prints it as JSON.

Each answer is cached in $GREENLIGHT_HOME/usage.json for a minute (5 for Claude's endpoint, and when rate-limited); a scan
that started after the last fetch (the footer's ↻) fetches again, except during a 5-minute wait. Credentials stay where each CLI keeps them: read, never copied, never refreshed.

  claude    GET api.anthropic.com/api/oauth/usage with Claude Code's OAuth token (~/.claude/.credentials.json, or the
            macOS Keychain's "Claude Code-credentials"): 5h, week and per-model weekly pools (Fable, Opus, Sonnet)
  codex     GET chatgpt.com/backend-api/wham/usage with ~/.codex/auth.json; without it, or when that fails, the newest
            session rollout's rate_limits (no network)
  opencode  n/a: OpenCode publishes no usage API (OpenCode Go shows it only in its web console)
  pi        its default provider's plan: anthropic OAuth -> claude's endpoint, openai-codex OAuth -> codex's; else n/a
  agy       `agy --no-server usage --json` (official CLI subcommand: grouped 5h and weekly windows for both Gemini and Claude/GPT
            models) with loadCodeAssist's tier as the plan; falls back to POST daily-cloudcode-pa.googleapis.com/v1internal
            (retrieveUserQuotaSummary + retrieveUserQuota) with ~/.gemini/antigravity-cli/antigravity-oauth-token if the CLI call
            fails or omits Gemini. Gemini windows go in `windows` (the card, glance, footer meter); Claude and GPT windows go in
            `other`, for routing (harness_limits, guardrails), also shown under `pools`. A failed refresh keeps the last reading;
            a partial fallback keeps uncovered summary windows (such as a spent Gemini or Claude week) that haven't reset, for routing
  gemini    the same methods on cloudcode-pa.googleapis.com with Gemini CLI's ~/.gemini/oauth_creds.json: one window per
            model pool; an API-key or Vertex sign-in is n/a (billed, no plan quota)
  others    n/a: no usage source yet
Google's API answers only the client a token belongs to, by User-Agent: each request names agy or Gemini CLI.
"""
import contextlib
import contextvars
import functools
import hashlib
import http.client
import json
import math
import os
import re
import select
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeGuard

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _gl import config_store as _config_store
from _gl import harnesses_gen as _harnesses_gen
from _gl import paths as _paths

_LAZY_MODS = frozenset({"diag", "harness", "harness_limits", "subscriptions"})
_INITIAL_STATE: Path = _paths.home()
STATE: Path = _INITIAL_STATE
_INITIAL_CONFIG: dict[str, Any] = _config_store.active_config()
_INITIAL_CONFIG_SNAPSHOT: dict[str, Any] = dict(_INITIAL_CONFIG)
CONFIG: dict[str, Any] = _INITIAL_CONFIG
DEFAULT_AGENTS: tuple[str, ...] = _config_store.DEFAULT_AGENTS


def _state() -> Path:
    st = globals().get("STATE")
    if isinstance(st, Path) and st != _INITIAL_STATE:
        return st
    return _paths.home()


def _config() -> dict[str, Any]:
    cfg = globals().get("CONFIG")
    if isinstance(cfg, dict):
        if cfg is not _INITIAL_CONFIG or cfg != _INITIAL_CONFIG_SNAPSHOT:
            return cfg
    return _config_store.active_config()


def _load_mod(name: str) -> Any:
    mod = globals().get(name)
    if mod is None:
        mod = __import__(name)
        globals()[name] = mod
    return mod


def _diag() -> Any:
    return _load_mod("diag")


def _harness() -> Any:
    return _load_mod("harness")


def _subscriptions() -> Any:
    return _load_mod("subscriptions")


def _canonical(name: str) -> str:
    low = name.strip().lower()
    return _harnesses_gen.ALIASES.get(low, low) if low in _harnesses_gen.ALIASES or low in _harnesses_gen.HARNESS_SPECS else name


def _harness_conf(name: str) -> dict[str, Any]:
    hs = _config().get("harnesses")
    c = hs.get(name) if isinstance(hs, dict) else None
    return c if isinstance(c, dict) else {}


def __getattr__(name: str) -> Any:
    if name in _LAZY_MODS:
        return _load_mod(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

TTL, RATE_WAIT, KEYCHAIN_WAIT, TIMEOUT, RESET_TIMEOUT = 60, 300, 6 * 3600, 8, 20
PLAN_CACHE_TTL = 12 * 3600
_NONBLOCKING: contextvars.ContextVar[str] = contextvars.ContextVar("usage_nonblocking", default="")
_BG_LOCK = threading.Lock()
_BG_IN_FLIGHT = False
_BG_THREAD: threading.Thread | None = None
_BG_PROC: subprocess.Popen[bytes] | None = None


@contextlib.contextmanager
def nonblocking(detached: bool | None = None):
    """Run usage.current() in non-blocking stale-while-revalidate mode within this scope.
    When `detached=True`, short-lived CLIs spawn a detached `usage.py --bg` process so refresh finishes after exit.
    When `detached=None`, preserves an outer nonblocking mode or defaults to an in-process daemon thread."""
    mode = ("detached" if detached else "thread") if detached is not None else (_NONBLOCKING.get() or "thread")
    tok = _NONBLOCKING.set(mode)
    try:
        yield
    finally:
        _NONBLOCKING.reset(tok)


def wait_background(timeout: float = 5.0) -> bool:
    """Wait for any in-flight background usage refresh thread or detached process. Returns True if none is running."""
    with _BG_LOCK:
        th = _BG_THREAD
        proc = _BG_PROC
    done = True
    if th is not None and th.is_alive():
        th.join(timeout=timeout)
        done = done and not th.is_alive()
    if proc is not None and proc.poll() is None:
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            done = False
    return done


def _parallel_run(calls: list[Callable[[], Any]]) -> list[Any]:
    """Run callables concurrently on daemon threads so interpreter exit never stalls on ThreadPoolExecutor atexit."""
    if len(calls) <= 1:
        return [fn() for fn in calls]
    results: list[Any] = [None] * len(calls)
    errors: list[BaseException | None] = [None] * len(calls)

    def _worker(idx: int, fn: Callable[[], Any]) -> None:
        try:
            results[idx] = fn()
        except BaseException as exc:  # noqa: BLE001 - propagate exact failure to caller
            errors[idx] = exc

    threads = [threading.Thread(target=_worker, args=(i, fn), daemon=True) for i, fn in enumerate(calls)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    for err in errors:
        if err is not None:
            raise err
    return results


def _provider_wait(provider: str, default: int = RATE_WAIT) -> int:
    """Resolve provider poll wait/TTL seconds, honoring explicit config `usage` overrides."""
    ucfg = _config().get("usage")
    if isinstance(ucfg, dict):
        provs = ucfg.get("providers")
        p_cfg = provs.get(provider) if isinstance(provs, dict) else None
        candidates = (
            ucfg.get(f"{provider}_ttl"),
            p_cfg.get("ttl") if isinstance(p_cfg, dict) else None,
            ucfg.get("ttl"),
            ucfg.get("poll_secs"),
        )
        for val in candidates:
            if _num(val) and val > 0:
                return max(10, int(val))
    return default
_CODEX_RPC_MAX_BUF = 4 * 1024 * 1024
_SAFE_TOKEN_RE = re.compile(r"[A-Za-z0-9_.:-]{1,256}\Z")
_HTTP_PREFIX = r"(?:http(?:/\d(?:\.\d)?)?(?:\s+(?:status|error))?|status(?:\s+code|_code)?)"
_HTTP_SEP = r"(?:(?:\s*[:=](?!//)|\s+)[(\s]*|\s*\(\s*)"
_HTTP_CLIENT_ERR_RE = re.compile(
    rf"\b(?:{_HTTP_PREFIX}(?:\s+client\s+error)?{_HTTP_SEP}(?:400|401|403|404|409|422)"
    r"|400\s+bad\s+request|401\s+unauthorized|403\s+forbidden|404\s+not\s+found|409\s+conflict|422\s+unprocessable)\b"
)
_HTTP_SERVER_ERR_RE = re.compile(
    rf"\b(?:{_HTTP_PREFIX}(?:\s+server\s+error)?{_HTTP_SEP}(?:500|502|503|504)"
    r"|500\s+internal\s+server\s+error|502\s+bad\s+gateway|503\s+service\s+unavailable|504\s+gateway\s+timeout)\b"
)
_HTTP_RATE_LIMIT_RE = re.compile(
    rf"\b(?:{_HTTP_PREFIX}{_HTTP_SEP}429|too\s+many\s+requests|rate[-_\s]?limit(?:ed|_error|_exceeded)?)\b"
)
NAMES = {"claude": "Claude", "codex": "Codex", "opencode": "OpenCode", "pi": "Pi", "agy": "Antigravity", "gemini": "Gemini"}
CLAUDE_URL = "https://api.anthropic.com/api/oauth/usage"
CODEX_URL = "https://chatgpt.com/backend-api/wham/usage"
CLAUDE_KEYS = (("five_hour", "5h"), ("seven_day", "Week"), ("seven_day_opus", "Opus"), ("seven_day_sonnet", "Sonnet"))


class SignedOut(Exception):
    """No sign-in at all: the provider is left out of the footer."""


class Unavailable(Exception):
    """Signed in, but nothing reports usage: the row shows n/a with why."""

    def __init__(self, note, plan=None):
        super().__init__(note)
        self.note, self.plan = note, plan


class Failed(Exception):
    """The source answered badly or not at all. code: a diag token; wait: seconds before the next try."""

    def __init__(self, note, code="error", wait=TTL):
        super().__init__(note)
        self.note, self.code, self.wait = note, code, wait


def _num(v: object) -> TypeGuard[int | float]:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _json(p):
    try:
        with open(p) as f:
            d = json.load(f)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as e:
        raise Failed("couldn't read sign-in file", "permission") from e
    except ValueError as e:
        raise Failed("unreadable sign-in file", "parse") from e
    return d if isinstance(d, dict) else None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward OAuth Bearer tokens across HTTP 3xx redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


def _get(url, headers, body=None):
    """GET url, or POST body as JSON when it's given (Google's v1internal methods): its JSON object, or Failed."""
    data = None if body is None else json.dumps(body).encode()
    hdrs = {"Accept": "application/json", "User-Agent": "greenlight-usage", **({"Content-Type": "application/json"} if data else {}), **headers}
    req = urllib.request.Request(url, data=data, headers=hdrs)  # noqa: S310 - fixed https URLs
    try:
        with _OPENER.open(req, timeout=TIMEOUT) as r:
            d = json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise Failed("rate limited: trying again in 5 minutes", "rate_limit", RATE_WAIT) from e
        if e.code in (401, 403):
            raise Failed("signed out or the token expired", "auth") from e
        raise Failed(f"the usage API answered HTTP {e.code}", "http") from e
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as e:
        raise Failed("can't reach the usage API", "network") from e
    except ValueError as e:
        raise Failed("unreadable answer from the usage API", "parse") from e
    if not isinstance(d, dict):
        raise Failed("unreadable answer from the usage API", "parse")
    return d


def _epoch(v):
    """An ISO time or epoch seconds/ms -> epoch seconds (None when it isn't one)."""
    if _num(v):
        return int(v / 1000 if v > 1e12 else v)
    if isinstance(v, str) and v:
        with contextlib.suppress(ValueError):
            s = v[:-1] + "+00:00" if v.endswith(("Z", "z")) else v
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return int(dt.timestamp())
    return None


def _win(label, pct, resets):
    if not _num(pct):
        return None
    return {"label": label, "pct": round(max(0.0, min(100.0, float(pct))), 1), "resets": _epoch(resets)}


def _span_label(secs):
    if not _num(secs) or secs <= 0:
        return "Limit"
    if secs < 3600:
        return f"{max(1, round(secs / 60))}m"
    if abs(secs - 604800) < 3600:
        return "Week"
    return f"{round(secs / 3600)}h" if secs < 86400 * 2 else f"{round(secs / 86400)}d"


def _expired(ms):
    t = _epoch(ms)
    return t is not None and t > 0 and t < time.time()


# claude ---------------------------------------------------------------------------------------------------------------

def claude_windows(d):
    """oauth/usage's answer -> windows: the 5h and weekly ones, then per-model weekly pools (Fable, Opus, Sonnet)."""
    out = [w for k, label in CLAUDE_KEYS
           if isinstance(v := d.get(k), dict) and (w := _win(label, v.get("utilization"), v.get("resets_at")))]
    seen = {w["label"] for w in out}
    for lim in d.get("limits") if isinstance(d.get("limits"), list) else []:
        if not isinstance(lim, dict) or not isinstance(scope := lim.get("scope"), dict):
            continue
        model = scope.get("model")
        name = model.get("display_name") if isinstance(model, dict) else None
        if isinstance(name, str) and name and name not in seen and (w := _win(name, lim.get("percent"), lim.get("resets_at"))):
            seen.add(name)
            out.append(w)
    return out


CLAUDE_ITEM = "Claude Code-credentials"


def claude_service(root):
    """The Keychain item Claude Code keeps a login in: one per CLAUDE_CONFIG_DIR, named after a hash of that string."""
    if _subscriptions().is_default("claude", root):
        return CLAUDE_ITEM
    return f"{CLAUDE_ITEM}-{hashlib.sha256(unicodedata.normalize('NFC', str(root)).encode()).hexdigest()[:8]}"


def _keychain(service=CLAUDE_ITEM):
    if sys.platform != "darwin":
        return None
    try:
        p = subprocess.run(["security", "find-generic-password", "-s", service, "-w"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as e:
        raise Failed("couldn't read Claude Code's Keychain item", "keychain", KEYCHAIN_WAIT) from e
    if p.returncode == 44:  # errSecItemNotFound: no Keychain item
        return None
    if p.returncode:  # Deny (128), locked/non-interactive (36), auth failed (51): back off 6h so it can't nag
        raise Failed("couldn't read Claude Code's Keychain item", "keychain", KEYCHAIN_WAIT)
    try:
        d = json.loads(p.stdout)
    except ValueError as e:
        raise Failed("unreadable Keychain item", "parse", KEYCHAIN_WAIT) from e
    return d if isinstance(d, dict) else None


def _claude_api(token):
    """Read at most every RATE_WAIT: the endpoint answers ~5 calls per 5 min per account, so a 60 s poll hit 429 every ~5 min."""
    return {"windows": claude_windows(_get(CLAUDE_URL, {"Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20"})),
            "src": "api", "wait": _provider_wait("claude", RATE_WAIT)}


def claude(root=None):
    """root: a configured subscription's directory; None is the inherited login."""
    root = root or os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
    o = (_json(Path(root) / ".credentials.json") or {}).get("claudeAiOauth")
    if not (isinstance(o, dict) and o.get("accessToken")) or _expired(o.get("expiresAt")):
        # an expired file can be left from before Claude Code moved its login to the Keychain
        kc = (_keychain(claude_service(root)) or {}).get("claudeAiOauth")
        if isinstance(kc, dict) and kc.get("accessToken"):
            o = kc
    if not (isinstance(o, dict) and o.get("accessToken")):
        if _harness().claude_enterprise_auth(include_oauth_token=False):
            raise Unavailable("billed per use / enterprise auth")
        raise SignedOut()
    if _expired(o.get("expiresAt")):
        raise Failed("token expired: Claude Code renews it on its next run", "expired")
    sub = o.get("subscriptionType")
    plan = {"plan": f"Claude {sub.title()}"} if isinstance(sub, str) and sub else {}
    return {**_claude_api(o["accessToken"]), **plan}


# codex ----------------------------------------------------------------------------------------------------------------

def codex_windows(rl, at=None):
    """A rate-limit object -> windows. The API names them primary_window/secondary_window (window in seconds); a rollout's
    rate_limits names them primary/secondary (window_minutes, resets_at or the older resets_in_seconds, counted from `at`,
    the record's time)."""
    out = []
    for k in ("primary_window", "secondary_window", "primary", "secondary"):
        w = rl.get(k)
        if not isinstance(w, dict):
            continue
        wm = w.get("window_minutes")
        secs = w.get("limit_window_seconds") or w.get("window_seconds") or (wm * 60 if _num(wm) else 0)
        resets = w.get("reset_at") or w.get("resets_at")
        rin = w.get("resets_in_seconds")
        if rin is None:
            rin = w.get("reset_after_seconds")
        if resets is None and _num(rin):
            resets = (at or time.time()) + rin
        if win := _win(_span_label(secs), w.get("used_percent"), resets):
            out.append(win)
    return out


def _plan(p):
    return {"plan": f"ChatGPT {p.title()}"} if isinstance(p, str) and p else {}


def _codex_reset_counts(d):
    """Extract (applicable, total) banked reset credit counts from wham/usage, or (0, 0) when absent/unusable."""
    rlc = d.get("rate_limit_reset_credits")
    if not isinstance(rlc, dict):
        return 0, 0
    raw_avail = rlc.get("available_count")
    avail = max(0, int(raw_avail)) if _num(raw_avail) else 0
    raw_app = rlc.get("applicable_available_count")
    if raw_app is not None:
        applicable = max(0, int(raw_app)) if _num(raw_app) else 0
    else:
        applicable = avail
    return applicable, max(avail, applicable)


def _codex_env(explicit_root=None):
    """Environment for `codex app-server`: isolated to a configured subscription's CODEX_HOME, or inherited when None."""
    env = os.environ.copy()
    if explicit_root is not None:
        if _subscriptions().is_default("codex", explicit_root):
            env.pop("CODEX_HOME", None)
        else:
            env["CODEX_HOME"] = str(explicit_root)
    return env


def _parse_rpc_line(raw, req_id):
    """Parse one JSON-RPC line matching `req_id`, or return None to keep reading."""
    with contextlib.suppress(ValueError, UnicodeDecodeError):
        msg = json.loads(raw.decode("utf-8"))
        if isinstance(msg, dict) and msg.get("id") == req_id:
            if "error" in msg and isinstance(msg["error"], dict):
                return "rpc_error", msg["error"]
            if "result" in msg:
                return "ok", msg["result"]
            return "bad_reply", None
    return None


def _codex_rpc_read(fd, buf, req_id, deadline):
    """Read newline-delimited JSON-RPC frames from unbuffered fd using `buf`, draining buffered lines before select()."""
    while True:
        while (nl := buf.find(b"\n")) != -1:
            raw = bytes(buf[:nl])
            del buf[:nl + 1]
            if (parsed := _parse_rpc_line(raw, req_id)) is not None:
                return parsed
        left = deadline - time.monotonic()
        if left <= 0:
            return "timeout", None
        ready, _, _ = select.select([fd], [], [], min(0.5, left))
        if not ready:
            continue
        chunk = os.read(fd, 4096)
        if not chunk:
            if buf.strip() and (parsed := _parse_rpc_line(bytes(buf), req_id)) is not None:
                buf.clear()
                return parsed
            return "eof", None
        if len(buf) + len(chunk) > _CODEX_RPC_MAX_BUF:
            return "bad_reply", None
        buf.extend(chunk)


def _codex_rpc(env, method, params=None, timeout=15):
    """Run one official `codex app-server` JSON-RPC request scoped to `env`.
    Returns (kind, payload):
      ('ok', result) | ('rpc_error', error_dict) | ('pre_error', note) | ('uncertain', note).
    Failures after `method` is written to stdin are reported as 'uncertain' so callers never misreport a completed reset."""
    cmd = [_harness().binary("codex"), "app-server", "--listen", "stdio://"]
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0, env=env)
    except OSError:
        return "pre_error", "Codex CLI could not be started"
    sent = False
    try:
        assert proc.stdin is not None and proc.stdout is not None
        fd, buf = proc.stdout.fileno(), bytearray()
        deadline = time.monotonic() + timeout
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                      "params": {"clientInfo": {"name": "greenlight", "version": "1.0"}}}) + "\n").encode("utf-8"))
        proc.stdin.flush()
        ikind, ires = _codex_rpc_read(fd, buf, 1, deadline)
        if ikind != "ok":
            msg = ires.get("message") if isinstance(ires, dict) and isinstance(ires.get("message"), str) else ikind
            return "pre_error", f"Codex app-server could not initialize ({msg})"
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", "method": "initialized"}) + "\n").encode("utf-8"))
        req = {"jsonrpc": "2.0", "id": 2, "method": method, "params": {} if params is None else params}
        proc.stdin.write((json.dumps(req) + "\n").encode("utf-8"))
        proc.stdin.flush()
        sent = True
        rkind, rres = _codex_rpc_read(fd, buf, 2, deadline)
        if rkind in ("ok", "rpc_error"):
            return rkind, rres
        why = "timed out waiting for confirmation" if rkind == "timeout" else "closed before confirming" if rkind == "eof" else "sent an unreadable reply"
        return "uncertain", f"Codex {why}"
    except OSError:
        return ("uncertain", "Codex stopped responding before confirming") if sent else ("pre_error", "Codex CLI closed before sending the request")
    finally:
        with contextlib.suppress(OSError):
            if proc.stdin:
                proc.stdin.close()
        with contextlib.suppress(OSError):
            if proc.stdout:
                proc.stdout.close()
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc.terminate()
            proc.wait(timeout=2)
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)


def _codex_reset_meta(explicit_root, applicable, avail):
    """Verify Codex CLI reset support and build disclosure metadata via `account/rateLimits/read`. Returns None if unavailable."""
    if applicable <= 0:
        return None
    kind, res = _codex_rpc(_codex_env(explicit_root), "account/rateLimits/read", {}, timeout=10)
    if kind != "ok" or not isinstance(res, dict):
        return None
    rlc = res.get("rateLimitResetCredits")
    if not isinstance(rlc, dict) or not _num(rlc.get("availableCount")) or int(rlc["availableCount"]) <= 0:
        return None
    credits = rlc.get("credits")
    picked = None
    count = min(applicable, int(rlc["availableCount"]))
    if isinstance(credits, list):
        eligible = [c for c in credits if isinstance(c, dict)
                    and c.get("status") == "available" and c.get("resetType") == "codexRateLimits"]
        if not eligible:
            return None
        if len(credits) >= int(rlc["availableCount"]):
            count = min(count, len(eligible))
        picked = min(eligible, key=lambda c: exp if (exp := _epoch(c.get("expiresAt"))) and exp > 0 else float("inf"))
    noun = "credit" if count == 1 else "credits"
    meta = {
        "supported": True,
        "kind": "banked_credit",
        "available": count,
        "total": max(count, int(rlc["availableCount"]), avail),
        "cost": f"Uses 1 of {count} available reset {noun} (free, cannot be undone).",
        "effect": "Resets eligible Codex usage windows for this subscription and starts a new rolling window.",
    }
    if picked:
        if isinstance(picked.get("id"), str) and _SAFE_TOKEN_RE.fullmatch(picked["id"]):
            meta["credit_id"] = picked["id"]
        if isinstance(picked.get("title"), str) and picked["title"].strip():
            meta["title"] = picked["title"].strip()[:120]
        if isinstance(picked.get("description"), str) and picked["description"].strip():
            meta["description"] = picked["description"].strip()[:240]
        if (exp := _epoch(picked.get("expiresAt"))) and exp > 0:
            meta["expires_at"] = exp
    return meta


def _codex_api(token, account, *, allow_reset=False, explicit_root=None):
    d = _get(CODEX_URL, {"Authorization": f"Bearer {token}", **({"ChatGPT-Account-Id": account} if account else {})})
    rl = d.get("rate_limit") if isinstance(d.get("rate_limit"), dict) else {}
    out = {"windows": codex_windows(rl), "src": "api", "wait": _provider_wait("codex", RATE_WAIT), **_plan(d.get("plan_type"))}
    if allow_reset:
        applicable, avail = _codex_reset_counts(d)
        if applicable > 0 and (meta := _codex_reset_meta(explicit_root, applicable, avail)):
            out["reset"] = meta
    return out


def _mtime(f):
    try:
        return f.stat().st_mtime
    except OSError:  # gone since the glob
        return 0


def _rollouts(root, n=12):
    """The most recently written session rollouts, newest first. Codex files a session under the day it started, so a long one
    lives in an older folder: the last week's folders, by when each file was last written."""
    days = sorted((root / "sessions").glob("[0-9]" * 4 + "/[0-9][0-9]/[0-9][0-9]"), reverse=True)[:7]  # zero-padded: a sort is by date
    return sorted((f for d in days for f in d.glob("rollout-*.jsonl")), key=_mtime, reverse=True)[:n]


def _rate_limits_in(f):
    """The last valid rate_limits a rollout recorded, with its windows and time: (rate_limits, windows, epoch) or None."""
    with open(f, "rb") as fh:
        fh.seek(0, 2)
        fh.seek(max(0, fh.tell() - (512 << 10)))
        lines = fh.read().decode("utf-8", "replace").splitlines()
    for line in reversed(lines):
        if '"rate_limits"' not in line:
            continue
        with contextlib.suppress(ValueError):
            e = json.loads(line)
            p = e.get("payload") if isinstance(e, dict) else None
            rl = p.get("rate_limits") if isinstance(p, dict) else None
            if isinstance(rl, dict):
                at = _epoch(e.get("timestamp")) or int(f.stat().st_mtime)
                if wins := codex_windows(rl, at):
                    return rl, wins, at
    return None


def codex_rollout(root):
    for f in _rollouts(root):
        with contextlib.suppress(OSError):
            if hit := _rate_limits_in(f):
                rl, wins, at = hit
                if not any(not w["resets"] or w["resets"] > time.time() for w in wins):  # no reset time: unknown, not reset
                    continue  # every window it saw has reset since: keep looking in other recent rollouts
                return {"windows": wins, "src": "rollout", "at": at, **_plan(rl.get("plan_type"))}
    return None


def codex(root=None, *, allow_rollout=True):
    explicit_root = root
    root = Path(root) if root is not None else Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        auth = _json(root / "auth.json") or {}
        tok = auth.get("tokens")
    except Failed as e:  # torn mid-write or unreadable: the rollouts still say; without them it's a failed read, not a sign-out
        if allow_rollout and (fall := codex_rollout(root)):
            return {**fall, "note": f"{e.note}; from the last session instead", "_fail": e.note}
        raise
    if isinstance(tok, dict) and tok.get("access_token"):
        try:
            return _codex_api(tok["access_token"], tok.get("account_id"), allow_reset=True, explicit_root=explicit_root)
        except Failed as e:
            if allow_rollout and (fall := codex_rollout(root)):
                return {**fall, "note": f"{e.note}; from the last session instead", "_fail": e.note,
                        **({"wait": e.wait} if e.wait > TTL else {})}
            raise
    if auth.get("OPENAI_API_KEY"):  # before the rollouts: they'd show an earlier plan sign-in's limits
        raise Unavailable("Codex signs in with an API key: that's billed per use, with no plan quota")
    if allow_rollout and (fall := codex_rollout(root)):
        return fall
    raise SignedOut()


# opencode, pi ---------------------------------------------------------------------------------------------------------

def opencode():
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    d = _json(data / "opencode" / "auth.json")
    if not d:
        raise SignedOut()
    plan = "OpenCode Go" if "opencode-go" in d else "OpenCode Zen" if "opencode" in d else None
    raise Unavailable("OpenCode publishes no usage API: its web console shows the plan's usage", plan)


def pi():
    root = Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent")
    auth = _json(root / "auth.json") or {}
    if not auth:
        raise SignedOut()  # signed in to nothing: left out; signed in to a provider with no plan usage: n/a
    raw_prov = (_json(root / "settings.json") or {}).get("defaultProvider")
    prov = raw_prov if isinstance(raw_prov, str) and raw_prov else None
    candidates = [prov] if prov else ["anthropic", "openai-codex"]
    plans = [(p, a) for p in candidates
             if p in ("anthropic", "openai-codex") and isinstance(a := auth.get(p), dict) and a.get("type") == "oauth" and a.get("access")]
    live = [(p, a) for p, a in plans if not _expired(a.get("expires"))]
    if plans and not live:
        raise Failed("token expired: pi renews it on its next run", "expired")
    if live:
        p, a = live[0]
        if p == "anthropic":
            return {**_claude_api(a["access"]), "plan": "Claude plan"}
        return {"plan": "ChatGPT plan", **_codex_api(a["access"], a.get("accountId"))}
    raise Unavailable(f"pi's provider ({prov}) reports no plan usage" if prov
                      else "pi isn't signed in to a Claude or ChatGPT plan")


# agy, gemini (Google) -------------------------------------------------------------------------------------------------

AGY_URL = "https://daily-cloudcode-pa.googleapis.com/v1internal:"
GEMINI_URL = "https://cloudcode-pa.googleapis.com/v1internal:"
AGY_CLI_TIMEOUT = 15
GOOGLE_SPANS = {"5h": "5h", "weekly": "Week", "week": "Week", "1w": "Week", "7d": "Week", "daily": "Day", "day": "Day"}
GOOGLE_META = {"ideType": "IDE_UNSPECIFIED", "platform": "PLATFORM_UNSPECIFIED", "pluginType": "GEMINI"}
OTHERS = ("Claude", "GPT")  # model families that aren't Gemini
ALL_GOOGLE_FAMS = frozenset(("Gemini", *OTHERS))


def _family(model):
    m = model.lower()
    for k, name in (("claude", "Claude"), ("gpt", "GPT"), ("flash-lite", "Lite"), ("flash", "Flash"), ("pro", "Pro")):
        if k in m:
            return name
    return "Gemini"


def _pool_label(fams):
    if len(fams) == 1:
        return next(iter(fams))
    if not fams & set(OTHERS):
        return "Gemini"
    return "Claude" if fams <= set(OTHERS) else "Models"


def google_pools(buckets, covered=frozenset()):
    """retrieveUserQuota's per-model buckets -> one window per pool (the models sharing a quota report the same fraction and
    reset), leaving out the families in `covered` (a summary group already shows them) and the editor's tab models."""
    pools: dict[tuple[float, object], dict[str, set[str]]] = {}
    for b in buckets if isinstance(buckets, list) else []:
        mid = b.get("modelId") if isinstance(b, dict) else None
        if not isinstance(mid, str) or mid.startswith("tab_") or mid.endswith("_vertex") or not _num(f := b.get("remainingFraction")):
            continue
        fam = _family(mid)
        if fam in covered or (fam not in OTHERS and "Gemini" in covered):
            continue
        pool = pools.setdefault((round(float(f), 4), b.get("resetTime")), {"fams": set(), "ids": set()})
        pool["fams"].add(fam)
        pool["ids"].add(mid)
    out = [(w, p) for (f, reset), p in pools.items() if (w := _win(_pool_label(p["fams"]), (1 - f) * 100, reset))]
    labels = [w["label"] for w, _ in out]
    for w, p in out:  # two pools of one family (Gemini CLI's per-model quotas): name each by its model
        if labels.count(w["label"]) > 1:
            w["label"] = min(p["ids"], key=len).removeprefix("gemini-")[:10]
    return sorted((w for w, _ in out), key=lambda w: w["label"])


def _bucket_rem(b):
    rem = b.get("remainingFraction")
    return b.get("remaining_fraction") if rem is None else rem


def _bucket_reset(b):
    reset = b.get("resetTime")
    return b.get("reset_time") if reset is None else reset


def _summary_wins(g):
    order = list(GOOGLE_SPANS)
    bs = [
        (str(b.get("window") or "").strip().lower(), rem, _bucket_reset(b))
        for b in g.get("buckets") or []
        if isinstance(b, dict) and _num(rem := _bucket_rem(b))
    ]
    bs.sort(key=lambda kb: order.index(kb[0]) if kb[0] in order else len(order))
    return [w for k, rem, reset in bs if (w := _win(GOOGLE_SPANS.get(k, "Limit"), (1 - rem) * 100, reset))]


def _scope_fams(text):
    return {fam for fam in (*OTHERS, "Gemini") if fam.lower() in text.lower()}


def _collision_prefix(name, fams, peers):
    words = name.split()
    if not words:
        return ""
    fam_low = {f.lower() for f in fams}
    shared = set.intersection(*({w.strip(":+-").lower() for w in p.split()} for p in peers)) if len(peers) > 1 else set()
    skip = fam_low | shared | {""}
    word = next((w for w in words if w.strip(":+-").lower() not in skip), words[0])
    return f"{word} "


def google_summary(d):
    """Quota summary groups (agy usage --json or retrieveUserQuotaSummary) -> (windows, the model families they cover).
    Each window's `scope` is its group's name and description: the models it counts.
    Groups with distinct family scopes use plain span labels (5h, Week); colliding same-family groups prefix their distinguishing word."""
    groups = [g for g in d.get("groups") if isinstance(g, dict)] if isinstance(d.get("groups"), list) else []
    parsed = []
    fam_names: dict[frozenset[str], list[str]] = {}
    for g in groups:
        name = str(g.get("displayName") or g.get("name") or "")
        desc = g.get("description") or ""
        scope = f"{name} {desc}".strip()  # the models it counts, whether the name or the description says so
        fams = frozenset(_scope_fams(scope))
        if got := _summary_wins(g):
            parsed.append((name, scope, fams, got))
            fam_names.setdefault(fams, []).append(name)
    wins, covered = [], set[str]()
    for name, scope, fams, got in parsed:
        peers = fam_names[fams]
        prefix = _collision_prefix(name, fams, peers) if len(peers) > 1 else ""
        for w in got:
            if prefix:
                w["label"] = prefix + w["label"]
            if scope:
                w["scope"] = scope
        wins += got
        covered |= fams or ALL_GOOGLE_FAMS  # an unscoped group covers every family, matching counts_gemini / _window_applies
    return wins, covered


def counts_gemini(w):
    """Whether a window counts Gemini (agy's card): a summary group naming Gemini (or no family), a pool that isn't Claude or GPT only."""
    if scope := w.get("scope"):
        fams = _scope_fams(scope)
        return not fams or "Gemini" in fams
    return not w["label"].lower().startswith(tuple(f.lower() for f in OTHERS))  # "Claude", "GPT", or a pool named by its model


def _google_plan(lca):
    tier = next((t for k in ("paidTier", "currentTier") if isinstance(t := lca.get(k), dict) and isinstance(t.get("name"), str) and t["name"]), None)
    return {"plan": tier["name"]} if tier else {}


def _google_try(fn):
    try:
        return fn(), None
    except Failed as e:
        return None, e


def _agy_cli_usage():
    """Run `agy --no-server usage --json` and return (windows, covered) from its summary groups, or raise Failed."""
    cmd = [_harness().binary("agy"), "--no-server", "usage", "--json"]
    home = Path.home()
    try:
        p = subprocess.run(
            cmd,
            cwd=home if home.is_dir() else None,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=AGY_CLI_TIMEOUT,
        )
    except subprocess.TimeoutExpired as e:
        raise Failed("agy usage timed out", "timeout") from e
    except OSError as e:
        raise Failed("couldn't run agy usage", "cli") from e
    if p.returncode != 0:
        msg = f"{p.stdout}\n{p.stderr}".lower()
        if _HTTP_RATE_LIMIT_RE.search(msg):
            raise Failed("rate limited: trying again in 5 minutes", "rate_limit", RATE_WAIT)
        raise Failed("agy usage failed", "cli")
    try:
        d = json.loads(p.stdout)
    except ValueError as e:
        raise Failed("unreadable answer from agy usage", "parse") from e
    cmd_obj = d.get("command") if isinstance(d, dict) else None
    data = cmd_obj.get("data") if isinstance(cmd_obj, dict) else None
    if not (isinstance(d, dict) and d.get("status") == "SUCCESS" and isinstance(data, dict) and isinstance(data.get("groups"), list)):
        raise Failed("unreadable answer from agy usage", "parse")
    wins, covered = google_summary(data)
    if not wins:
        raise Failed("agy usage returned no quota windows", "parse")
    return wins, covered


def _token_fp(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:12]


def _cached_plan(cached: Any, fp: str, now: float) -> dict[str, Any] | None:
    if not isinstance(cached, dict):
        return None
    plan = cached.get("plan")
    plan_at = cached.get("plan_at")
    if isinstance(plan, str) and plan and cached.get("plan_fp") == fp and _num(plan_at) and 0 <= now - plan_at < PLAN_CACHE_TTL:
        return {"plan": plan, "plan_at": int(plan_at), "plan_fp": fp}
    return None


def _agy_load_plan(hdr: dict[str, str], fp: str, now: float) -> dict[str, Any]:
    lca, _ = _google_try(lambda: _get(AGY_URL + "loadCodeAssist", hdr, {"metadata": {**GOOGLE_META, "ideType": "ANTIGRAVITY"}}))
    plan = _google_plan(lca or {})
    return {**plan, "plan_at": int(now), "plan_fp": fp} if plan else {}


def agy(cached=None):
    t = (_json(_harness().agy_home() / "antigravity-oauth-token") or {}).get("token")
    if not (isinstance(t, dict) and isinstance(t.get("access_token"), str) and t["access_token"]):
        raise SignedOut()
    if _expired(t.get("expiry")):
        raise Failed("token expired: agy renews it on its next run", "expired")
    tok = t["access_token"]
    fp = _token_fp(tok)
    now = time.time()
    hdr = {"Authorization": f"Bearer {tok}", "User-Agent": "antigravity (greenlight-usage)"}
    cli_summary, e_cli = _google_try(_agy_cli_usage)
    if e_cli and e_cli.code == "rate_limit":
        raise e_cli
    src = "cli" if cli_summary is not None else "api"
    summary, e1 = (cli_summary, None) if cli_summary is not None else _google_try(
        lambda: google_summary(_get(AGY_URL + "retrieveUserQuotaSummary", hdr, {}))
    )
    wins, covered = summary or ([], set())
    has_gemini_summary = any(counts_gemini(w) for w in wins)
    all_covered = covered >= ALL_GOOGLE_FAMS
    plan_info = _cached_plan(cached, fp, now)
    if not all_covered:
        if plan_info is None:
            (quota, e2), plan_info = _parallel_run([
                lambda: _google_try(lambda: _get(AGY_URL + "retrieveUserQuota", hdr, {})),
                lambda: _agy_load_plan(hdr, fp, now),
            ])
        else:
            quota, e2 = _google_try(lambda: _get(AGY_URL + "retrieveUserQuota", hdr, {}))
        if quota is None and not has_gemini_summary:  # without Gemini summary windows or per-model pools, fail and keep the last reading
            raise e1 or e2 or Failed("no answer from the usage API")
        if quota is not None:
            wins = wins + google_pools(quota.get("buckets"), covered)
    elif plan_info is None:
        plan_info = _agy_load_plan(hdr, fp, now)
    # Any family omitted from the summary keeps its last non-reset summary windows via merge() so partial responses never drop caps.
    retain = {} if all_covered else {"_retain_except": sorted(covered)}
    return {
        "windows": [w for w in wins if counts_gemini(w)],
        "other": [w for w in wins if not counts_gemini(w)],
        "src": src,
        "wait": _provider_wait("agy", RATE_WAIT),
        **plan_info,
        **retain,
    }


def _gemini_auth(root):
    sec = (_json(root / "settings.json") or {}).get("security")
    auth = sec.get("auth") if isinstance(sec, dict) else None
    return auth.get("selectedType") if isinstance(auth, dict) else None


def gemini():
    root = Path.home() / ".gemini"
    if _gemini_auth(root) in ("gemini-api-key", "vertex-ai"):
        raise Unavailable("Gemini CLI signs in with an API key: that's billed per use, with no plan quota")
    c = _json(root / "oauth_creds.json") or {}
    if not (isinstance(c.get("access_token"), str) and c["access_token"]):
        raise SignedOut()
    if _expired(c.get("expiry_date")):
        raise Failed("token expired: Gemini CLI renews it on its next run", "expired")
    hdr = {"Authorization": f"Bearer {c['access_token']}", "User-Agent": f"GeminiCLI/greenlight-usage ({sys.platform})"}
    env_proj = os.environ.get("GOOGLE_CLOUD_PROJECT") or None
    lca = _get(GEMINI_URL + "loadCodeAssist", hdr, {"cloudaicompanionProject": env_proj, "metadata": {**GOOGLE_META, "duetProject": env_proj}})
    proj = lca.get("cloudaicompanionProject")
    proj = proj.get("id") if isinstance(proj, dict) else proj
    q = _get(GEMINI_URL + "retrieveUserQuota", hdr, {"project": proj} if isinstance(proj, str) and proj else {})
    return {"windows": google_pools(q.get("buckets")), "src": "api", **_google_plan(lca)}


SOURCES: dict[str, Callable[..., dict]] = {"claude": claude, "codex": codex, "opencode": opencode, "pi": pi, "agy": agy, "gemini": gemini}


# the cache ------------------------------------------------------------------------------------------------------------

def fetch(name, *, allow_rollout=True, cached=None):
    """One provider's usage now: an entry for the cache (state out: leave it out of the footer)."""
    now = int(time.time())
    subs = _subscriptions()
    diag_mod = _diag()
    provider, sub = subs.split(name)
    base = {"id": name, "name": NAMES.get(provider, provider.title()), "tried": now}
    with diag_mod.span("usage_fetch", provider=provider, sub_h=diag_mod.h(sub)) as sp:
        try:
            fn = SOURCES.get(provider)
            if fn is None:
                raise Unavailable("Greenlight has no usage source for this agent yet")
            location = subs.directory(provider, sub)
            if provider == "codex" and not allow_rollout:
                out = codex(location, allow_rollout=False)
            elif provider == "agy" and fn is agy:
                out = agy(cached=cached)
            else:
                out = fn(location) if location else fn()
        except SignedOut:
            sp["state"] = "out"
            return {**base, "state": "out", "next": now + TTL * 5}
        except Unavailable as e:
            sp["state"] = "na"
            return {**base, "state": "na", "note": e.note, **({"plan": e.plan} if e.plan else {}), "next": now + TTL * 5}
        except Failed as e:
            sp.update(state="failed", reason=e.code, ok=False, err="Failed")  # a failed read, counted by `diag.py errors`
            return {**base, "state": "failed", "note": e.note, "next": now + e.wait, "wait": e.wait}
        except Exception as e:  # an answer shaped like nothing we know: this provider fails, the others keep their meters
            sp.update(state="failed", reason="unexpected", **diag_mod.failure(e))
            return {**base, "state": "failed", "note": "unexpected answer from the usage source", "next": now + TTL}
        sp["state"] = "ok"
    wait = out.pop("wait", TTL)
    return {**base, "state": "ok", "at": out.pop("at", now), **out, "next": now + wait, **({"wait": wait} if wait > TTL else {})}


_FETCH_FN = fetch
KEPT = ("windows", "other", "at", "plan", "plan_at", "plan_fp", "src")  # what a failed refresh keeps from the last good one


def _retained_summary(old, now, covered=frozenset()):
    """Non-reset summary windows from `old` whose family scope isn't already covered by the fresh summary."""
    prev = [w for k in ("windows", "other") if isinstance(old.get(k), list) for w in old[k]]
    out = []
    for w in prev:
        if not (isinstance(w, dict) and w.get("scope") and _num(w.get("resets")) and w["resets"] > now):
            continue
        fams = _scope_fams(str(w["scope"]))
        if (fams or ALL_GOOGLE_FAMS) <= covered:
            continue
        out.append({**w, "retained": True})
    return out


def merge(old, new):
    """A failed refresh keeps the last windows it had (shown with their age). An older rollout fallback never clobbers a fresher reading.
    An agy refresh without a full summary keeps the last uncovered summary windows that haven't reset, in `other` (routing and display)."""
    fail_note = new.get("_fail")
    retain_except = new.get("_retain_except")
    clean = {k: v for k, v in new.items() if k not in ("_fail", "_retain_except")}
    if not (isinstance(old, dict) and (old.get("windows") or old.get("other"))):
        return clean
    if clean["state"] == "failed":
        return {**clean, **{k: old[k] for k in KEPT if k in old}}
    if clean.get("src") == "rollout" and _num(old.get("at")) and _num(clean.get("at")) and old["at"] > clean["at"]:
        kept = {**clean, **{k: old[k] for k in KEPT if k in old}}
        if fail_note:
            kept.update(state="failed", note=fail_note)
        return kept
    if isinstance(retain_except, list):
        clean["other"] = _retained_summary(old, time.time(), frozenset(retain_except)) + clean.get("other", [])
    return clean


def due(e, since, now):
    if not isinstance(e, dict):
        return True
    nxt, tried, wait = e.get("next", 0), e.get("tried", 0), e.get("wait", 0)
    if not (_num(nxt) and _num(tried) and _num(wait)):
        return True
    if now >= nxt:
        return True
    return since > tried and now - tried >= 10 and wait <= TTL  # a ↻ scan, not in a backoff


@contextlib.contextmanager
def _lock():
    """One process refreshes at a time (the 5s stream and the Basement's trees both ask); the others read the cache."""
    import fcntl
    st = _state()
    st.mkdir(parents=True, exist_ok=True)
    with open(st / "usage.lock", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def _load():
    try:
        with open(_state() / "usage.json") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    p = d.get("p") if isinstance(d, dict) else None
    return p if isinstance(p, dict) else {}


def _save(d):
    st = _state()
    tmp = st / f"usage.json.{os.getpid()}"
    try:
        with open(tmp, "w") as f:
            json.dump(d, f)
        os.replace(tmp, st / "usage.json")
    finally:
        tmp.unlink(missing_ok=True)


def view(e):
    """Keep the legacy windows for older clients. Expose family names without copying provider descriptions. `pools` (agy only)
    is also what the app's desktop helpers route on (Core.isLocallyCapped): its windows and its Claude and GPT pools (`other`),
    each pool's `family` standing in for the scope harness_limits reads."""
    out = {k: e[k] for k in ("id", "name", "state", "plan", "note", "windows", "at", "src") if k in e}
    reset = e.get("reset")
    if e.get("state") == "ok" and isinstance(reset, dict) and reset.get("supported") is True:
        out["reset"] = dict(reset)
    if e.get("id") == "agy":
        pools = []
        for key in ("windows", "other"):
            for w in e[key] if isinstance(e.get(key), list) else []:
                if not isinstance(w, dict):
                    continue
                pool = {k: w[k] for k in ("label", "pct", "resets", "retained") if k in w}
                families = _scope_fams(str(w.get("scope") or ""))
                if families:
                    pool["family"] = " + ".join(sorted(families))
                pools.append(pool)
        out["pools"] = pools
    if isinstance(out.get("windows"), list):
        out["windows"] = [{k: v for k, v in w.items() if k != "scope"} if isinstance(w, dict) else w for w in out["windows"]]
    return out


def _configured_names(agents=None):
    defaults = _config_store.DEFAULT_AGENTS
    if agents is None:
        cfg = _config().get("agents") or defaults
        raw = [*cfg, *SOURCES] if isinstance(cfg, list | tuple) else list(defaults)
        raw = [a for a in raw if isinstance(a, str) and _harness_conf(_canonical(a)).get("enabled") is not False]
    else:
        raw = list(agents) if isinstance(agents, list | tuple) else list(defaults)
    return list(dict.fromkeys(c for a in raw if isinstance(a, str) and (c := _canonical(a).strip())))


def _format_entries(entries, names):
    subs_mod = _subscriptions()
    harnesses_cfg = _config().get("harnesses") or {}
    result = []
    for name in names:
        subs = subs_mod.for_harness(name)
        if len(subs) == 1 and subs[0]["id"] == "default" and "subscriptions" not in (harnesses_cfg.get(name) or {}):
            entry = entries.get(name)
            if isinstance(entry, dict) and entry.get("state") in ("ok", "failed", "na"):
                result.append(view(entry))
            continue
        shown = []
        for sub in subs:
            entry = entries.get(subs_mod.key(name, sub["id"]))
            if isinstance(entry, dict):
                shown.append({**view(entry), "id": sub["id"], "provider": name, "label": sub["label"]})
        if shown:
            state = next((state for state in ("ok", "failed", "na", "out") if any(s.get("state") == state for s in shown)), "out")
            result.append({"id": name, "name": NAMES.get(name, name.title()), "state": state,
                           "subscriptions": shown})
    return result


def refresh(entries, names, since=0, force=False):
    now = int(time.time())
    todo = [a for a in names if force or due(entries.get(a), since, now)]
    if not todo:
        return False
    subs_mod = _subscriptions()
    h_mod = _harness()
    live = []
    for a in todo:
        provider, _ = subs_mod.split(a)
        if h_mod.installed(provider):
            live.append(a)
        else:
            entries[a] = {"id": a, "name": NAMES.get(provider, provider.title()), "state": "out", "tried": now, "next": now + TTL * 5}
    if live:
        def _run_one(a: str) -> dict[str, Any]:
            if fetch is _FETCH_FN:
                return fetch(a, cached=entries.get(a))
            return fetch(a)

        fetched = _parallel_run([functools.partial(_run_one, a) for a in live])
        for a, new in zip(live, fetched, strict=True):
            entries[a] = merge(entries.get(a), new)
    return True


def _lock_busy() -> bool:
    """Non-blocking probe: True when another process currently holds usage.lock."""
    try:
        with _lock() as mine:
            return not mine
    except OSError:
        return False


def _trigger_detached_refresh(since: float, force: bool) -> bool:
    """Spawn a detached `usage.py --bg` refresh when no other refresh holds usage.lock."""
    global _BG_PROC
    with _BG_LOCK:
        if _BG_PROC is not None and _BG_PROC.poll() is None:
            return False
        _BG_PROC = None
    if _lock_busy():
        return False
    cmd = [sys.executable, str(Path(__file__).resolve()), "--bg"]
    if since:
        cmd += ["--since", str(since)]
    if force:
        cmd.append("--force")
    env = {**os.environ, "GREENLIGHT_HOME": str(_state())}
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            env=env,
        )
    except OSError:
        return False
    with _BG_LOCK:
        _BG_PROC = proc
    return True


def _bg_refresh_worker(keys: list[str], since: float, force: bool) -> None:
    global _BG_IN_FLIGHT
    try:
        with _lock() as mine:
            if mine:
                entries = _load()
                if refresh(entries, keys, since, force):
                    with contextlib.suppress(OSError):
                        _save({"p": entries})
    except Exception:  # noqa: BLE001 - background refresh must never crash host process
        pass
    finally:
        with _BG_LOCK:
            _BG_IN_FLIGHT = False


def _trigger_bg_refresh(keys: list[str], since: float, force: bool) -> bool:
    """Start at most one deduplicated background refresh thread. Returns True if spawned."""
    global _BG_IN_FLIGHT, _BG_THREAD
    with _BG_LOCK:
        if _BG_IN_FLIGHT:
            return False
        _BG_IN_FLIGHT = True
        th = threading.Thread(target=_bg_refresh_worker, args=(list(keys), since, force), name="usage-refresh", daemon=True)
        _BG_THREAD = th
    try:
        th.start()
        return True
    except RuntimeError:
        with _BG_LOCK:
            _BG_IN_FLIGHT = False
        return False


def current(agents=None, refresh_ok=True, since=0, force=False, blocking=None):
    """The footer's providers, in config `agents` order. GREENLIGHT_USAGE=off (the tests) reads nothing."""
    if os.environ.get("GREENLIGHT_USAGE") == "off":
        return []
    subs_mod = _subscriptions()
    names = _configured_names(agents)
    keys = [subs_mod.key(name, sub["id"]) for name in names for sub in subs_mod.for_harness(name)]
    mode = _NONBLOCKING.get()
    is_blocking = (True if force else not mode) if blocking is None else bool(blocking)
    entries = None
    if refresh_ok and not is_blocking:
        entries = _load()
        now = int(time.time())
        if force or any(due(entries.get(a), since or 0, now) for a in keys):
            if mode == "detached" and agents is None and fetch is _FETCH_FN:
                _trigger_detached_refresh(since or 0, force)
            else:
                _trigger_bg_refresh(keys, since or 0, force)
        return _format_entries(entries, names)
    if refresh_ok:
        try:
            with _lock() as mine:
                if mine:
                    entries = _load()
                    if refresh(entries, keys, since or 0, force):
                        with contextlib.suppress(OSError):
                            _save({"p": entries})
        except OSError:
            pass
    if entries is None:
        entries = _load()
    return _format_entries(entries, names)


def _refresh_single(provider, sub_id, *, require_live=False, lock_wait=25.0):
    """Force-refresh ONLY (provider, sub_id) in usage.json, leaving every other subscription untouched.
    Waits up to `lock_wait` seconds for usage.lock so post-reset refreshes serialize behind in-flight polls.
    When `require_live` is True (post-reset), skips stale local rollout fallback so a failed API read is reported accurately."""
    key = _subscriptions().key(provider, sub_id)

    def _run(save):
        entries = _load()
        entries[key] = merge(entries.get(key), fetch(key, allow_rollout=not require_live))
        if save:
            with contextlib.suppress(OSError):
                _save({"p": entries})
        return entries[key], _format_entries(entries, _configured_names())

    deadline = time.monotonic() + max(0.0, float(lock_wait))
    while True:
        try:
            with _lock() as mine:
                if mine:
                    return _run(save=True)
        except OSError:
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    return _run(save=False)


def _is_uncertain_rpc_error(err):
    """Distinguish transient/transport errors after sending a reset from deterministic provider rejections."""
    msg = str(err.get("message") or "").lower() if isinstance(err, dict) else ""
    code = err.get("code") if isinstance(err, dict) else None
    if code in (-32600, -32601, -32602):
        return False
    if any(k in msg for k in ("unauthorized", "forbidden", "invalid", "not found", "method not found",
                              "no credit", "no_credit", "nothing to reset", "not eligible")) or _HTTP_CLIENT_ERR_RE.search(msg):
        return False
    if code == -32603:
        return True
    return any(k in msg for k in ("timeout", "timed out", "network", "connection",
                                  "internal", "unavailable", "reset by peer", "eof", "broken pipe")) or bool(_HTTP_SERVER_ERR_RE.search(msg))


def reset_subscription(provider, sub_id="default", credit_id=None, idempotency_key=None):
    """Execute a provider-supported on-demand usage reset scoped strictly to (provider, sub_id)."""
    subs_mod = _subscriptions()
    diag_mod = _diag()
    canon = _canonical(str(provider or "").strip())
    sub = str(sub_id or "default").strip()
    base = {"provider": canon, "subscription": sub}
    if canon != "codex":
        label = NAMES.get(canon, canon.title() if canon else "This provider")
        return {**base, "ok": False, "status": "unsupported", "uncertain": False,
                "message": f"{label} does not offer a supported on-demand usage reset."}
    try:
        subs = subs_mod.for_harness(canon)
    except subs_mod.ConfigError as e:
        return {**base, "ok": False, "status": "failed", "uncertain": False, "message": str(e)}
    if not any(s["id"] == sub for s in subs):
        return {**base, "ok": False, "status": "failed", "uncertain": False,
                "message": f"Unknown Codex subscription: {sub}."}
    idem = idempotency_key if isinstance(idempotency_key, str) and _SAFE_TOKEN_RE.fullmatch(idempotency_key) else str(uuid.uuid4())
    params: dict[str, object] = {"idempotencyKey": idem}
    if isinstance(credit_id, str) and _SAFE_TOKEN_RE.fullmatch(credit_id):
        params["creditId"] = credit_id
    env = subs_mod.child_env(os.environ, canon, sub)
    with diag_mod.span("usage_reset", provider=canon, sub_h=diag_mod.h(sub)) as sp:
        kind, payload = _codex_rpc(env, "account/rateLimitResetCredit/consume", params, timeout=RESET_TIMEOUT)
        out = _finish_codex_reset(base, canon, sub, idem, kind, payload)
        sp["status"] = out["status"]
        if out.get("outcome"):
            sp["outcome"] = out["outcome"]
        if "refresh_ok" in out:
            sp["refresh_ok"] = bool(out["refresh_ok"])
        if not out["ok"]:
            sp["ok"] = False
            sp["reason"] = out["status"]
        return out


def _finish_codex_reset(base, canon, sub, idem, kind, payload):
    def _uncertain(detail):
        entry, usage_list = _refresh_single(canon, sub, require_live=True)
        ref_ok = entry.get("state") == "ok" and entry.get("src") == "api"
        ref_note = "" if ref_ok else f" Display refresh also failed: {entry.get('note') or 'no answer'}."
        return {**base, "ok": False, "status": "uncertain", "uncertain": True, "idempotency_key": idem,
                "refresh_ok": ref_ok, "usage": usage_list,
                "message": f"Reset outcome is uncertain: {detail}. Check your usage before trying again.{ref_note}"}

    if kind == "pre_error":
        return {**base, "ok": False, "status": "failed", "uncertain": False, "idempotency_key": idem,
                "message": f"Reset failed before reaching Codex: {payload}."}
    if kind == "uncertain":
        return _uncertain(payload)
    if kind == "rpc_error":
        msg = str(payload.get("message") or "provider rejected the reset") if isinstance(payload, dict) else "provider rejected the reset"
        if _is_uncertain_rpc_error(payload):
            return _uncertain(msg)
        entry, usage_list = _refresh_single(canon, sub)
        return {**base, "ok": False, "status": "failed", "uncertain": False, "idempotency_key": idem,
                "refresh_ok": entry.get("state") == "ok", "usage": usage_list, "message": f"Reset failed: {msg}."}
    outcome = payload.get("outcome") if isinstance(payload, dict) else None
    if outcome in ("reset", "alreadyRedeemed"):
        with contextlib.suppress(Exception):
            _load_mod("harness_limits").clear_limit(_subscriptions().key(canon, sub))
        entry, usage_list = _refresh_single(canon, sub, require_live=True)
        if entry.get("state") == "ok" and entry.get("src") == "api":
            return {**base, "ok": True, "status": "reset", "outcome": outcome, "uncertain": False,
                    "idempotency_key": idem, "refresh_ok": True, "usage": usage_list,
                    "message": "Usage reset confirmed and refreshed."}
        err = entry.get("note") or "couldn't read updated usage"
        return {**base, "ok": True, "status": "reset_refresh_failed", "outcome": outcome, "uncertain": False,
                "idempotency_key": idem, "refresh_ok": False, "refresh_error": err, "usage": usage_list,
                "message": f"Usage reset succeeded, but refreshing displayed usage failed: {err}."}
    if outcome == "nothingToReset":
        entry, usage_list = _refresh_single(canon, sub)
        return {**base, "ok": False, "status": "nothing_to_reset", "outcome": outcome, "uncertain": False,
                "idempotency_key": idem, "refresh_ok": entry.get("state") == "ok", "usage": usage_list,
                "message": "Reset not applied: no usage window is currently eligible for reset on this subscription."}
    if outcome == "noCredit":
        entry, usage_list = _refresh_single(canon, sub)
        return {**base, "ok": False, "status": "no_credit", "outcome": outcome, "uncertain": False,
                "idempotency_key": idem, "refresh_ok": entry.get("state") == "ok", "usage": usage_list,
                "message": "Reset not applied: no reset credits are available for this subscription."}
    return _uncertain("Codex returned an unrecognized response")


def _parse_cli_since(args: list[str]) -> float:
    if "--since" in args:
        i = args.index("--since")
        if i + 1 < len(args):
            with contextlib.suppress(ValueError):
                return float(args[i + 1])
    return 0


if __name__ == "__main__":
    _args = sys.argv[1:]
    if any(a in ("-h", "--help") for a in _args):
        print((__doc__ or "").strip())
        sys.exit(0)
    _diag().install("usage")
    _res = current(
        since=_parse_cli_since(_args),
        force="--force" in _args or "--refresh" in _args,
        blocking=True,
    )
    if "--bg" not in _args:
        print(json.dumps(_res, indent=1))
