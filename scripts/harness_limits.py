"""Provider rate-limit cooldowns, usage-cap inspection, and fallback-spec parsing."""
import contextlib
import hashlib
import json
import math
import os
import re
import threading
import time
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import ade_common
import diag
from _gl import config_store as _gl_config_store, paths as _gl_paths
import subscriptions
from _gl import harnesses_gen
from _gl import state_io

LIMIT_COOLDOWN = 300  # default 5m cooldown after a runtime cap hit when no reset timestamp is known
UNLISTED = "~"  # an unkeyed run's own limit key, in an inherited directory no login lists: claude#~<digest>
MAX_COOLDOWN = 3600  # cap local runtime cooldown at 1h; usage.json tracks longer weekly windows live
MAX_KNOWN_RESET = 8 * 86400  # a reset the CLI itself names ("Resets in 58h32m9s") is honored up to 8 days out
RESET_IN_RE = re.compile(r"\b(?:resets?|try again|available again)\s+(?:in|after)\s+((?:\d+\s*(?:d|days?|h|hrs?|hours?|m|mins?|minutes?|s|secs?|seconds?)(?![a-z])[\s,]*(?:and\s+)?)+)", re.I)
_UNIT_SECS = {"d": 86400, "h": 3600, "m": 60, "s": 1}
USAGE_STALE = 900  # fallback freshness window (15m) when a usage window has no reset timestamp
EXTRA_LIMIT_RE = re.compile(
    r"rate.?limit(?:_error|\s+(?:exceeded|reached|hit))|(?:http(?:/[\d.]+)?|status|error|code)[:\s]+429\b|"
    r"\b429\s+too many requests|\btoo many requests\b|"
    r"hit your (?:5-?hour|weekly|daily|usage|rate)?\s*limit|overloaded_error|capacity exhausted|"
    r"\b(?:usage_limit_reached|quota_exceeded|insufficient_quota|model_capacity_exhausted)\b|"
    r"credit balance is too low",
    re.I,
)
MODEL_LIMIT_RE = re.compile(r"\bon this model\b|\bmodel_capacity_exhausted\b|\bcapacity exhausted\b", re.I)
AGY_OAUTH_WAIT_RE = re.compile(r"Authentication required\.\s+Please visit the URL to log in\b", re.I)
AUTH_ERR_RE = re.compile(
    r"(?:OAuth access token has been revoked|Please run /login|not logged in|"
    r"Run `?(?:codex|claude|agy|gemini|opencode|pi) login`?|login expired|"
    r"API key (?:has expired|is invalid|not valid|expired)|Invalid API key|authentication_error|"
    r"Error: authentication required\. Run 'agy'|authentication failed or timed out|"
    r"Authentication required\.\s+Please visit the URL to log in\b)",  # agy signed out: its exact lines, not git's
    re.I | re.M,
)
SPEC_RE = re.compile(r"[A-Za-z0-9_][\w.:/-]{0,79}(?:@[A-Za-z0-9_][\w.-]{0,39})?\Z")
REASON_RES = (ade_common.LIMIT_RE, EXTRA_LIMIT_RE, ade_common.DEAD_RE, AUTH_ERR_RE)  # what fallback_reason reads a reason from
_SHARED_WINDOWS = {"5h", "week", "day", "limit"}
_MODEL_POOLS = {"opus", "sonnet", "fable", "haiku"}
KNOWN_HARNESSES = harnesses_gen.HARNESS_IDS


def is_limit_error(text: str | None) -> bool:
    """True when CLI output/stderr indicates a 5-hour, weekly, daily, rate, or quota cap."""
    if not text:
        return False
    return bool(ade_common.LIMIT_RE.search(text) or EXTRA_LIMIT_RE.search(text))


def is_unavailable_error(text: str | None) -> bool:
    """True when CLI output/stderr indicates the provider is logged out or has an expired/invalid credential."""
    if not text:
        return False
    return bool(ade_common.DEAD_RE.search(text) or AUTH_ERR_RE.search(text))


def cli_never_ran(returncode: int | None, stdout: str | None) -> bool:
    """True when a CLI failed (exit 1..127) without writing to stdout: it never reached a model (missing node, unknown
    flag, or startup crash). Excludes 0 (ok), negative codes and >=128 (signal or ssh 255), and runs that wrote stdout."""
    return (isinstance(returncode, int) and not isinstance(returncode, bool)
            and 1 <= returncode < 128 and isinstance(stdout, str) and not stdout.strip())


def fallback_reason(
    text: str | None, *, missing: bool = False, returncode: int | None = None, stdout: str | None = None,
) -> str | None:
    """Return a diag token explaining why we should fall back to the next provider, or None."""
    if missing:
        return "missing"
    if is_limit_error(text):
        return "rate_limit"
    if is_unavailable_error(text):
        return "auth"
    if cli_never_ran(returncode, stdout):
        return "missing" if returncode == 127 else "unavailable"
    return None


def _limits_path() -> Path:
    return _gl_paths.state_path("provider-limits.json")


def _limits_lock():
    return state_io.file_lock(_limits_path().with_suffix(".lock"))


def _auth_path() -> Path:
    return _gl_paths.state_path("provider-auth.json")


def _auth_lock():
    return state_io.file_lock(_auth_path().with_suffix(".lock"))


AUTH_COOLDOWN = LIMIT_COOLDOWN  # 5m runtime auth outage cooldown unless credential file changes on disk
_CACHE_LOCK = threading.Lock()
_LIMITS_CACHE: tuple[tuple[str, int, int, int, int] | None, dict[str, dict[str, Any]]] = (None, {})
_AUTH_CACHE: tuple[tuple[str, int, int, int, int] | None, dict[str, dict[str, Any]]] = (None, {})
_USAGE_CACHE: tuple[tuple[str, int, int, int, int] | None, dict[str, Any] | None] = (None, None)


def clear_caches() -> None:
    """Reset stat-keyed limits/auth/usage caches (for tests)."""
    global _LIMITS_CACHE, _AUTH_CACHE, _USAGE_CACHE
    with _CACHE_LOCK:
        _LIMITS_CACHE = (None, {})
        _AUTH_CACHE = (None, {})
        _USAGE_CACHE = (None, None)


def _load_auth(*, use_cache: bool = True) -> dict[str, dict[str, Any]]:
    global _AUTH_CACHE
    path = _auth_path()
    key: tuple[str, int, int, int, int] | None = None
    if use_cache:
        try:
            st = path.stat()
            key = (str(path), *diag.stat_key(path, st))
        except OSError:
            return {}
        with _CACHE_LOCK:
            if _AUTH_CACHE[0] == key:
                return {k: dict(v) for k, v in _AUTH_CACHE[1].items()}
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    parsed = {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict)} if isinstance(data, dict) else {}
    if use_cache and key is not None:
        with _CACHE_LOCK:
            _AUTH_CACHE = (key, {k: dict(v) for k, v in parsed.items()})
    return parsed


def _save_auth(data: dict[str, dict[str, Any]]) -> None:
    global _AUTH_CACHE
    with contextlib.suppress(OSError):
        state_io.write_json_atomic(_auth_path(), data)
    with _CACHE_LOCK:
        _AUTH_CACHE = (None, {})


def record_auth_outage(name: str, *, token_sig: Sequence[int] | None = None, now: float | None = None) -> float:
    """Record a runtime auth outage for `name`, invalidated early if the tracked credential file changes on disk."""
    t = time.time() if now is None else now
    until = int(t + AUTH_COOLDOWN)
    entry: dict[str, Any] = {"until": until, "at": t, "token": list(token_sig) if token_sig is not None else None}
    with contextlib.suppress(OSError), _auth_lock():
        auth = _load_auth(use_cache=False)
        auth[name] = entry
        _save_auth(auth)
    return float(until)


def has_auth_outage(name: str, *, token_sig: Sequence[int] | None = None, now: float | None = None) -> bool:
    """True when `name` has a live runtime auth outage for the same credential file (if tracked)."""
    t = time.time() if now is None else now
    rec = _load_auth().get(name)
    if not isinstance(rec, dict) or _until_of(rec, t) <= t:
        return False
    return not ("token" in rec and rec.get("token") != (list(token_sig) if token_sig is not None else None))


def clear_auth_outage(name: str, *, started: float | None = None) -> None:
    """Clear a recorded runtime auth outage for `name` (respecting `started` for concurrent updates)."""
    if name not in _load_auth():
        return
    with contextlib.suppress(OSError), _auth_lock():
        auth = _load_auth(use_cache=False)
        rec = auth.get(name)
        if not isinstance(rec, dict):
            return
        if started is not None and isinstance(at := rec.get("at"), int | float) and at > started:
            return
        del auth[name]
        _save_auth(auth)


def _load_limits(*, use_cache: bool = True) -> dict[str, dict[str, Any]]:
    global _LIMITS_CACHE
    path = _limits_path()
    key: tuple[str, int, int, int, int] | None = None
    if use_cache:
        try:
            st = path.stat()
            key = (str(path), *diag.stat_key(path, st))
        except OSError:
            return {}
        with _CACHE_LOCK:
            if _LIMITS_CACHE[0] == key:
                return {k: dict(v) for k, v in _LIMITS_CACHE[1].items()}
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    parsed = {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict)} if isinstance(data, dict) else {}
    if use_cache and key is not None:
        with _CACHE_LOCK:
            _LIMITS_CACHE = (key, {k: dict(v) for k, v in parsed.items()})
    return parsed


def _save_limits(data: dict[str, dict[str, Any]]) -> None:
    global _LIMITS_CACHE
    with contextlib.suppress(OSError):
        state_io.write_json_atomic(_limits_path(), data)
    with _CACHE_LOCK:
        _LIMITS_CACHE = (None, {})


def _model_family(model: str | None) -> str:
    low = (model or "").lower()
    for needle, fam in (("claude", "claude"), ("gpt", "gpt"), ("flash-lite", "lite"), ("flash", "flash"), ("pro", "pro")):
        if needle in low:
            return fam
    return "gemini"


def _window_applies(name: str, label: str, note: str, model: str | None) -> bool:
    """Whether a usage.json window label caps (name, model)."""
    name, _ = subscriptions.split(name)
    low = label.strip().lower()
    tokens = set(re.findall(r"[a-z0-9]+", low))
    if not low or name in ("codex", "opencode"):
        return True
    if name in ("claude", "pi"):
        if tokens & _SHARED_WINDOWS or low not in _MODEL_POOLS:
            return True
        return bool(model and low in model.lower())
    if name == "agy":
        fam = _model_family(model)
        if tokens & _SHARED_WINDOWS:
            mentioned = {f for f in ("claude", "gpt", "gemini") if f in f"{low} {note.lower()}"}
            if mentioned:
                return fam in mentioned or (fam not in ("claude", "gpt") and "gemini" in mentioned)
            return True
        if low == "models":
            return True
        return low == fam or (low == "gemini" and fam not in ("claude", "gpt"))
    if name == "gemini":
        if (tokens & _SHARED_WINDOWS) or low == "models":
            return True
        fam = _model_family(model)
        return bool(model and (low == fam or low == "gemini" or low in model.lower()))
    return True


def _usage_entry(name: str) -> dict[str, Any] | None:
    global _USAGE_CACHE
    if os.environ.get("GREENLIGHT_USAGE") == "off":
        return None
    path = _gl_paths.state_path("usage.json")
    try:
        st = path.stat()
        key = (str(path), *diag.stat_key(path, st))
    except OSError:
        return None
    raw: Any = None
    hit = False
    with _CACHE_LOCK:
        if _USAGE_CACHE[0] == key:
            raw, hit = _USAGE_CACHE[1], True
    if not hit:
        try:
            with open(path) as f:
                raw = json.load(f)
        except (OSError, ValueError):
            raw = None
        with _CACHE_LOCK:
            _USAGE_CACHE = (key, raw if isinstance(raw, dict) else None)
    providers = raw.get("p") if isinstance(raw, dict) else None
    entry = providers.get(name) if isinstance(providers, dict) else None
    return dict(entry) if isinstance(entry, dict) else None


def usage_windows(entry: dict[str, Any]) -> list[dict[str, Any]] | None:
    """A usage.json entry's windows for routing: the card's plus agy's `other` (windows its card doesn't show: the Claude and
    GPT ones, and the last summary windows while the summary call fails); a summary window names its models in `scope`.
    None when the entry has no window list."""
    windows = entry.get("windows")
    if not isinstance(windows, list):
        return None
    other = entry.get("other")
    return [w for w in windows + (other if isinstance(other, list) else []) if isinstance(w, dict)]


def _capped_usage_reset(name: str, model: str | None, now: float) -> tuple[bool, float | None]:
    """Return (is_capped, reset_epoch_or_None) from cached usage.json (no network I/O)."""
    entry = _usage_entry(name)
    if not entry:
        return False, None
    windows = usage_windows(entry)
    if windows is None:
        return False, None
    note = str(entry.get("note") or "")
    at = entry.get("at")
    fresh = isinstance(at, int | float) and not isinstance(at, bool) and (now - float(at)) < USAGE_STALE
    best_reset: float | None = None
    capped = False
    for win in windows:
        pct = win.get("pct")
        if not isinstance(pct, int | float) or isinstance(pct, bool) or pct < 99.5:
            continue
        if not _window_applies(name, str(win.get("label") or ""), str(win.get("scope") or note), model):
            continue
        resets = win.get("resets")
        if isinstance(resets, int | float) and not isinstance(resets, bool):
            if resets > now:
                capped = True
                best_reset = resets if best_reset is None else max(best_reset, float(resets))
        elif fresh:
            capped = True
    return capped, best_reset


def effective_model(name: str, model: str | None = None) -> str | None:
    name, _ = subscriptions.split(name)
    entry = (_gl_config_store.active_config().get("harnesses") or {}).get(name)
    configured = entry.get("model") if isinstance(entry, dict) else None  # subscriptions.for_harness says what's wrong with it
    return model or (configured if isinstance(configured, str) else None)


def _model_key(name: str, model: str | None) -> str:
    return f"{name}:{model.lower()}" if model else f"{name}:@default"


def _unkeyed(name: str) -> str:
    """The limit key of a run with no subscription environment applied (decide's and bughunt's own CLI calls): the
    listed login in the directory it inherits (a worker's own login, else the CLI's default), else that directory's
    own key, the bare name for the CLI's default."""
    if "#" in name or subscriptions.for_harness(name) == [{"id": "default", "label": "Default"}]:
        return name
    inherited = os.environ.get(subscriptions.DIRECTORY[name][1]) or None
    if sub := subscriptions.legacy_subscription(name, inherited):
        return subscriptions.key(name, sub)
    if inherited and not subscriptions.is_default(name, os.path.expanduser(inherited)):
        # The bare name is the CLI's default directory (its listed login's, `_limit_names`): another keeps its own.
        digest = hashlib.sha256(os.path.realpath(os.path.expanduser(inherited)).encode()).hexdigest()[:12]
        return f"{name}#{UNLISTED}{digest}"
    return name


def is_capped(name: str, model: str | None = None, now: float | None = None, *, inherited: bool = False) -> str | None:
    """Return 'cooldown' or 'usage_cap' if provider `name` is currently known to be capped, else None. A bare name with
    subscriptions configured means every login is capped; `inherited` asks instead about a run that applies none."""
    t = time.time() if now is None else now
    if inherited:
        name = _unkeyed(name)
    elif "#" not in name and (subs := subscriptions.for_harness(name)) != [{"id": "default", "label": "Default"}]:
        reasons = [is_capped(subscriptions.key(name, sub["id"]), model, t) for sub in subs]
        return ("cooldown" if "cooldown" in reasons else "usage_cap") if all(reasons) else None
    model = effective_model(name, model)
    if recorded_until(name, t, model=model) is not None:
        return "cooldown"
    capped, _ = _capped_usage_reset(name, model, t)
    return "usage_cap" if capped else None


def parse_reset_in(text: str | None, now: float) -> float | None:
    """The epoch a limit message's own countdown names ("Resets in 58h32m9s", "try again in 2 days 3 hours"), else None.
    The last one on screen wins: it's the newest."""
    found = RESET_IN_RE.findall(text or "")
    if not found:
        return None
    secs = sum(int(n) * _UNIT_SECS[u[0].lower()] for n, u in re.findall(r"(\d+)\s*([a-z]+)", found[-1], re.I))
    return now + min(secs, MAX_KNOWN_RESET) if secs > 0 else None


def limit_tail(text: str) -> str:
    """The limit message in an agent's output: its last limit line and what follows ("" when no line matches). An
    earlier "try again in 3 days" in the agent's own work isn't the limit's reset."""
    lines = (text or "").splitlines()
    at = max((i for i, x in enumerate(lines) if is_limit_error(x)), default=None)
    return "\n".join(lines[at:]) if at is not None else ""


def _limit_until(name: str, text: str, model: str | None, t: float) -> tuple[float, str]:
    """(end, source): the reset the limit message names ("named"), else usage.json's capped at an hour ("usage"),
    else the 5 min default ("")."""
    _, reset = _capped_usage_reset(name, model, t)
    if named := parse_reset_in(limit_tail(text), t):
        return named, "named"
    return (min(reset, t + MAX_COOLDOWN), "usage") if reset and reset > t else (t + LIMIT_COOLDOWN, "")


def _until_of(rec: dict[str, Any], t: float) -> float:
    """A stored record's end, or 0.0 when missing or not believable (not finite, past MAX_KNOWN_RESET from now)."""
    v = rec.get("until")
    if not isinstance(v, int | float) or isinstance(v, bool) or not math.isfinite(v) or v > t + MAX_KNOWN_RESET:
        return 0.0
    return float(v)


def _streak_of(rec: dict[str, Any]) -> int:
    v = rec.get("streak")
    return min(max(v, 0), 8) if isinstance(v, int) and not isinstance(v, bool) else 0


def _merged(until: float, old: float, t: float, replace: bool = False) -> float:
    """The end to store: `replace` (a headless run's own fresh countdown) corrects what's recorded; anything else
    never shortens a limit still holding (another pane, or another of the agent's model pools, may be out longer)."""
    return until if replace else max(until, old if old > t else 0.0)


def _screen_says(tail: str) -> tuple[str, str]:
    """(what tells one limit screen from another, the limit message): the countdown it names and the text up to it,
    both without line breaks, so a pane resized to another width reads the same. No countdown: its first line for both."""
    found = list(RESET_IN_RE.finditer(tail))
    if not found:  # ponytail: a rewrap still reads as new here, but that only backs off for minutes
        line = tail.partition("\n")[0].strip()
        return line, line
    return " ".join(found[-1].group().lower().split()), " ".join(tail[:found[-1].end()].split())


SEEN_MAX = 64  # limit screens remembered per agent: one per pane that showed it


def _seen(rec: dict[str, Any]) -> list[str]:
    """The limit screens a record remembers (a list; one string from before it was a list)."""
    v = rec.get("seen")
    return [x for x in v if isinstance(x, str)] if isinstance(v, list) else [v] if isinstance(v, str) else []


def note_screen_limit(name: str, text: str, printed: float | None = None, now: float | None = None, pane: str = "",
                      *, model: str | None = None) -> float:
    """Record the limit an agent's screen shows (the scan reads the same screen every tick) and return its end. The
    countdown runs from `printed` (the pane's last output, so the line's print time) when known. The screen is
    remembered by a hash of its pane and the countdown it names, else its limit line (the last SEEN_MAX per agent): the
    same screen read again is the limit already recorded, never a fresh one after its reset, a redraw or a resize (so a
    repeat in the same pane isn't recorded; the next dispatch's new pane is). A hit with no reset known (no countdown, no usage.json reset) within a
    day of the last lapse backs off: 5 min, 10, 20… up to an hour, so an agent out for days is probed at most hourly
    (another pane during a live limit keeps the step). A screen never shortens a recorded limit: another pane, or
    another of the agent's model pools (agy's Gemini and Claude ones), may be out longer."""
    t = time.time() if now is None else now
    base = printed or t
    tail = limit_tail(text) or "\n".join((text or "").splitlines()[-5:])  # the screen reader saw a limit even if no line matched
    screen, said = _screen_says(tail)
    key = _model_key(name, model) if model and MODEL_LIMIT_RE.search(said) else name
    seen = hashlib.sha256(f"{pane}\n{screen}".encode()).hexdigest()[:12]
    until, source = _limit_until(name, text, model, base)
    with contextlib.suppress(OSError), _limits_lock():
        limits = _load_limits(use_cache=False)
        rec: dict[str, Any] = limits.get(key) or {}
        old, screens, streak = _until_of(rec, t), _seen(rec), _streak_of(rec)
        if seen in screens:  # a screen read before: its limit is recorded (a redraw moves the output time, not the reset)
            return old
        if not source:  # nothing names the reset: back off, further when out again within a day of the last lapse
            if old <= base:  # (another pane during a live limit keeps the step)
                streak = streak + 1 if old and base - old < 86400 else 0
            until = base + min(LIMIT_COOLDOWN * 2 ** streak, MAX_COOLDOWN)
        limits[key] = {"until": int(_merged(until, old, t)), "at": t, "reason": "rate_limit",
                        "seen": [*screens, seen][-SEEN_MAX:], "streak": streak}
        _save_limits(limits)
        return float(limits[key]["until"])
    return until


def record_limit(name: str, text: str = "", model: str | None = None, now: float | None = None) -> float:
    """Record a runtime rate/usage limit cooldown for provider `name` and return its expiry epoch. A reset the message
    names itself holds until then (a quota out for days stays out for days) and replaces what's recorded; else
    usage.json's, capped at an hour, which never shortens a limit still holding. The screens and backoff step
    note_screen_limit keeps stay."""
    t = time.time() if now is None else now
    name = _unkeyed(name)
    model = effective_model(name, model)
    tail = limit_tail(text).partition("\n")[0]
    key = _model_key(name, model) if MODEL_LIMIT_RE.search(tail) else name
    until, source = _limit_until(name, text, model, t)
    with contextlib.suppress(OSError), _limits_lock():
        limits = _load_limits(use_cache=False)
        rec: dict[str, Any] = limits.get(key) or {}
        if isinstance(at := rec.get("at"), int | float) and at > t:
            return _until_of(rec, t)
        until = _merged(until, _until_of(rec, t), t, replace=source == "named")
        keep = {"seen": _seen(rec), "streak": _streak_of(rec)}
        limits[key] = {"until": int(until), "at": t, "reason": "rate_limit", **{k: v for k, v in keep.items() if v}}
        _save_limits(limits)
    return until


def _limit_names(name: str) -> tuple[str, ...]:
    """Include pre-profile records only for the login inheriting the old credentials."""
    provider, sub = subscriptions.split(name)
    # Old records have no path. A caller's current environment must not move a cap between logins.
    if sub != "default" and subscriptions.legacy_subscription(provider) == sub:
        return name, provider
    return (name,)


def _limit_keys(name: str, model: str | None) -> set[str]:
    model = effective_model(name, model)
    return {key for login in _limit_names(name) for key in (login, _model_key(login, model))}


def recorded_until(name: str, now: float | None = None, *, model: str | None = None, all_models: bool = False) -> float | None:
    """The end of provider `name`'s recorded limit (provider-limits.json) while it holds, else None. A stored end that
    isn't believable (not finite, past MAX_KNOWN_RESET out) holds nothing."""
    t = time.time() if now is None else now
    limits = _load_limits()
    keys = _limit_keys(name, model)
    if all_models:
        keys.update(key for key in limits if key.partition(":")[0] in keys)
    until = max(_until_of(limits.get(key, {}), t) for key in keys)
    return until if until > t else None


def limit_lapsed(name: str, now: float | None = None, *, model: str | None = None) -> bool:
    """Whether provider `name` had a limit recorded that no longer holds it (its reset passed, or a successful call
    cleared it), and usage.json doesn't cap it either. False when none was ever recorded: then nothing is known."""
    limits = _load_limits()
    return bool(_limit_keys(name, model).intersection(limits)) and cap_until(name, model, now) is None


def cap_until(name: str, model: str | None = None, now: float | None = None) -> float | None:
    """When provider `name`'s known limit lifts (0.0 when capped with no known reset), or None when none holds it now."""
    t = time.time() if now is None else now
    if "#" not in name and (subs := subscriptions.for_harness(name)) != [{"id": "default", "label": "Default"}]:
        ends = [cap_until(subscriptions.key(name, sub["id"]), model, t) for sub in subs]
        return min(end for end in ends if end is not None) if all(end is not None for end in ends) else None
    model = effective_model(name, model)
    best = recorded_until(name, t, model=model)
    capped, reset = _capped_usage_reset(name, model, t)
    if capped:
        best = max(best or 0.0, reset or 0.0)
    return best


def split_capped(order: Sequence[tuple[str, str | None]], now: float | None = None,
                 canon: Any = None) -> tuple[list[tuple[str, str | None]], list[tuple[str, str | None, float]]]:
    """(ready, capped): the (agent, model) candidates no known limit holds, in order, and (agent, model, until) for the rest.
    canon maps an agent name to its harness name (harness.canonical); a lookup that fails never holds a candidate back."""
    ready: list[tuple[str, str | None]] = []
    capped: list[tuple[str, str | None, float]] = []
    for agent, model in order:
        try:
            until = cap_until(canon(agent) if canon else agent, model, now)
        except Exception:  # noqa: BLE001 - an unreadable limit is no limit, never a blocked dispatch
            until = None
        if until is None:
            ready.append((agent, model))
        else:
            capped.append((agent, model, until))
    return ready, capped


def uncapped_first(agents: Sequence[str], now: float | None = None, canon: Any = None) -> list[str]:
    """agents with the ones a known limit holds moved to the end (order kept otherwise): the default pick skips them."""
    ready, capped = split_capped([(a, None) for a in agents], now, canon)
    return [a for a, _ in ready] + [a for a, _, _ in capped]


def until_text(until: float) -> str:
    """A cap's reset for a status line: 'until 12-12 15:04', or 'reset unknown'."""
    return time.strftime("until %m-%d %H:%M", time.localtime(until)) if until else "reset unknown"


def _unlisted_keys(name: str, model: str | None, limits: dict[str, Any], wanted: bool) -> set[str]:
    """The limit keys of unkeyed runs in directories no login lists (`_unkeyed`), for a bare clear on request."""
    if not wanted:
        return set()
    logins = {k.partition(":")[0] for k in limits if k.startswith(f"{name}#{UNLISTED}")}
    return {key for login in logins for key in _limit_keys(login, model)}


def clear_limit(name: str, model: str | None = None, *, started: float | None = None) -> None:
    """Clear a harness on request (a bare name: each of its logins and an unkeyed run's own record), or the successful
    call's applicable limits from before it started. A success proves only the login it ran on: a bare name's is the
    unkeyed run's (`_unkeyed`)."""
    if started is not None:
        name = _unkeyed(name)
    elif "#" not in name and (subs := subscriptions.for_harness(name)) != [{"id": "default", "label": "Default"}]:
        for sub in subs:
            clear_limit(subscriptions.key(name, sub["id"]), model, started=started)
    all_models = model is None and started is None
    keys = _limit_keys(name, model)
    unlisted = started is None and "#" not in name  # and the unkeyed runs' own, in directories no login lists
    current = _load_limits()
    if not all_models and not (keys | _unlisted_keys(name, model, current, unlisted)).intersection(current):
        return
    with contextlib.suppress(OSError), _limits_lock():
        limits = _load_limits(use_cache=False)
        keys |= _unlisted_keys(name, model, limits, unlisted)
        if all_models:
            keys.update(k for k in limits if k.partition(":")[0] in keys)
        removed = False
        for key in keys.intersection(limits):
            rec = limits[key]
            if started is not None and isinstance(at := rec.get("at"), int | float) and at > started:
                continue
            seen = _seen(rec)  # an old limit screen still on a pane must not re-arm it
            if seen:
                limits[key] = {"seen": seen}
            else:
                del limits[key]
            removed = True
        if removed:
            _save_limits(limits)


def limits_status(now: float | None = None) -> dict[str, dict[str, Any]]:
    """Current cap/cooldown status per harness (for `harness.py limits`)."""
    t = time.time() if now is None else now
    out: dict[str, dict[str, Any]] = {}
    for name in KNOWN_HARNESSES:
        reason = is_capped(name, now=t)
        until = cap_until(name, None, t)
        out[name] = {"capped": reason is not None, "reason": reason, "until": int(until) if until else None}
        subs = subscriptions.for_harness(name)
        if subs != [{"id": "default", "label": "Default"}]:
            out[name]["subscriptions"] = {
                sub["id"]: {"capped": (why := is_capped(keyed := subscriptions.key(name, sub["id"]), now=t)) is not None,
                            "reason": why, "until": (int(end) if (end := cap_until(keyed, None, t)) else None)}
                for sub in subs
            }
    return out


def parse_fallback_spec(spec: Any) -> tuple[str, str | None] | None:
    """Parse a fallback spec ('model', 'model@effort', {'model': m, 'effort': e}, or (m, e)) -> (model, effort)."""
    if isinstance(spec, str):
        s = spec.strip()
        if not s:
            return None
        model, sep, eff = s.partition("@")
        model = model.strip()
        return (model, eff.strip() or None) if model else None
    if isinstance(spec, dict):
        m = spec.get("model")
        if not isinstance(m, str) or not m.strip():
            return None
        e = spec.get("effort")
        return m.strip(), (e.strip() or None) if isinstance(e, str) else None
    if isinstance(spec, tuple | list) and len(spec) == 2 and isinstance(spec[0], str) and spec[0].strip():
        e = spec[1]
        return spec[0].strip(), (e.strip() or None) if isinstance(e, str) else None
    return None


def parse_fallback_flags(args: Sequence[str], value_flags: Collection[str] = ()) -> list[str] | None:
    """Extract repeatable `--fallback SPEC` / `--no-fallback` from argv without misreading another option's value.
    Raises ValueError on an invalid SPEC."""
    no_fb = False
    fbs: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--no-fallback":
            no_fb = True
            i += 1
        elif tok == "--fallback" and i + 1 < len(args):
            val = args[i + 1]
            if not SPEC_RE.fullmatch(val):
                raise ValueError(f"bad --fallback: {val!r}")
            fbs.append(val)
            i += 2
        elif tok in value_flags and i + 1 < len(args):
            i += 2
        else:
            i += 1
    if no_fb:
        return []
    return fbs or None




_FALLBACK_SEEN: dict[tuple[str, str, str, str], float] = {}
_FALLBACK_DEDUPE_SECS = 5.0


def emit_fallback(from_h: str, to_h: str, to_model: str | None, reason: str) -> None:
    """Emit a privacy-safe diag event recording a provider/model fallback (deduped within a short burst window)."""
    tok_model = (to_model or "default").replace("/", ":")
    model_tok = tok_model if diag.token(tok_model) else "custom"
    key = (from_h, to_h, model_tok, reason)
    now = time.monotonic()
    prev = _FALLBACK_SEEN.get(key)
    if prev is not None and now - prev < _FALLBACK_DEDUPE_SECS:
        return
    _FALLBACK_SEEN[key] = now
    diag.event("model_fallback", harness=from_h, to=to_h, model=model_tok, reason=reason)


if not TYPE_CHECKING:
    def __getattr__(name: str) -> Any:
        """Lazily expose `greenlight` for callers that reference `harness_limits.greenlight`."""
        if name == "greenlight":
            import greenlight  # noqa: PLC0415
            return greenlight
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
