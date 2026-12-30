#!/usr/bin/env python3
"""Confidence-gated autonomy: how sure greenlight is of the answer to a question, from what you answered before,
and what it does about it. Also the anti-slop gate on the questions nobody asked for (idle check-ins, the watch).

A question of a known kind (KINDS) gets a proposal before it's pinged:

    P = how likely you'd pick its top option: past answers to the same kind (decisions.jsonl) plus the
        system-one model's pick (decide.choice, given those answers and memory/MEMORY.md as context),
        capped by how often proposals like it turned out right (calibrate), and by how often decisions like it moved
        the work on within 24 h (their outcome rate, once 10 are known: decisions.py outcomes)
    Tier 1  P >= 0.95, the option is inert, and you opted the kind in (Settings → Autonomy):
            greenlight answers it itself, logs it in autonomy.jsonl, and the app can ask you again
    Tier 2  0.65 <= P < 0.95 (or 0.95+ but not opted in): asked, with that option preselected and a badge
            ("you chose it 6 of 7 times")
    Tier 3  P < 0.65, or the option is high risk (a merge you held, a sign-off, a deploy): asked as before

A sign-off, a held merge's "merge" and the like are never answered for you or preselected, and the signoff and merge-held
kinds can't be opted in at all (not even their "not yet"): the lifecycle's human gates stay human.

    autonomy.py propose --kind K <text ending in an Options line>   # the proposal, JSON (nothing saved)
    autonomy.py calibrate [--json]      # per kind: how often proposals were right, by tier; graduation candidates
    autonomy.py gate --kind K [<text>]  # may a proactive question go out now? JSON {ok, score, ...}; exit 1 when held
    autonomy.py settings [--json]       # opted-in kinds, gate threshold, calibration, candidates, recent auto acts, delivery policy
    autonomy.py set [--auto K on|off]... [--deadline K on|off]... [--round-times CSV|off] [--tz TZ] [--gate 0.35] [--delivery K banner|desk|board]...
    autonomy.py set --written-bar <0.5-1.0|off> [--repo OWNER/REPO] [--kinds k1,k2] [--answers tell,fix,verify]
    autonomy.py promotions [--run] [--json]  # weekly kind x repo promotion cases, active promotions, and demotion check
    autonomy.py undo <audit id>         # ask again after an auto answer; does not reverse an action
    autonomy.py log [--json]            # autonomy.jsonl: auto answers, held pings, undos

Full send's own answers (asks.py) have a bar of their own: how sure the question's writer must be before Greenlight gives
its recommended answer for you. It's 0.9 (asks.SURE); a `written_bar` entry {repo?, kinds?, answers?, min} moves it for the
answers that send an agent (tell, fix, verify) in its scope, the first matching entry winning. `set --written-bar` adds an
entry, or replaces the one with exactly that scope (min 0.5 to 1.0; 1.0 asks you always), and `off` removes it. It never
covers the kinds Full send doesn't answer (sign-offs, held merges, goals) nor accept, override or merge answers. `settings
--json` carries the entries with their evidence (of your answers in an entry's scope between its min and 0.9, how many took
the writer's pick), the kinds and repos they can name, and the agreement per confidence band per kind (Settings → Autonomy →
Full send answers).

State in $GREENLIGHT_HOME: autonomy.json (settings, `written_bar` among them), autonomy.jsonl (audit). Stdlib only; never imports greenlight.py
at load (undo does, lazily, to ask again). scripts/decide.py (system one) is optional: without it, or when it fails,
proposals rest on past answers alone.
"""
import contextlib
import datetime
import fcntl
import json
import math
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decisions  # noqa: E402
import diag  # noqa: E402
import phone_origin  # noqa: E402
from _gl import state_io  # noqa: E402
import _gl.telemetry_gen as telemetry_gen  # noqa: E402

decide: Any
try:
    import decide  # system one: decide.choice / decide.score; optional here
except ImportError:
    decide = None

from _gl import paths as _paths


def _state() -> Path:
    return globals().get("STATE") or _paths.home()


def __getattr__(name: str):
    if name == "STATE":
        return _paths.home()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
ROOT = Path(__file__).resolve().parent.parent
MEMORY = ROOT / "memory" / "MEMORY.md"
KINDS = ("delete-workspace", "keep-draft", "merge-held", "milestone", "agent-stuck", "signoff")
GATES = ("signoff", "merge-held")  # the lifecycle's human gates: never answered for you, whatever the history says
DEADLINE_EXTRA_KINDS = ("review-verdict", "agent-waiting", "task-stalled")
DEFAULT_ROUND_TIMES = ("08:30", "12:30", "16:30", "00:30")
DEADLINE_UNDO_SECS = 24 * 3600
PROACTIVE = ("check-in", "watch")  # questions greenlight raises on its own, gated by gate()
DELIVERY_MODES = telemetry_gen.DELIVERY_MODES
DELIVERY_DEFAULT = telemetry_gen.DELIVERY_DEFAULT
DELIVERY_DEFAULTS: dict[str, str] = dict(telemetry_gen.DELIVERY_DEFAULTS)
DELIVERY_KINDS = tuple(dict.fromkeys((*DELIVERY_DEFAULTS, *KINDS, *PROACTIVE)))
T1, T2 = decisions.T1, decisions.T2
MODEL_WEIGHT = 4      # the model's pick counts as this many past answers
MIN_BAND = 5          # proposals in a tier before its measured accuracy caps P
PICK_KINDS = ("agent-waiting", "agent-stuck")  # Full send answers these by how often you take its pick (pick_holds), not by outcome
PICK_WINDOW = 7 * 24 * 3600
MIN_OUTCOMES = 10     # carried-out decisions with a known +24 h outcome before their outcome rate caps P
GRADUATE = 10         # tier-1-strength proposals, right >= T1 of the time, before a kind is suggested for opt-in
PROMOTE_COOLDOWN = 7 * 86400  # at most one promotion desk item per eligible kind x repo per week
PROMOTE_BAR = T1      # agreement and outcome rate bar for promotion cases and demotion
DEMOTE_WINDOW = 10    # last 10 known-outcome decisions checked for demotion
PROMOTE_RISKS = ("low", "medium")
_RISK_RANK = {"low": 0, "medium": 1}
KIND_LABELS = dict(telemetry_gen.KIND_LABELS)
HALF_LIFE = 14 * 86400  # the gate forgets a dismissal (and an answer) by half every two weeks
STALE = 24 * 3600     # a proactive question left unanswered this long was ignored
LOOP_WINDOW = 24 * 3600  # window for counting repeated stucks on the same workspace + step
LOOP_MAX = 11  # the highest limit the state card can show: ws_state keeps its 12 newest dispatches
DEFAULTS: dict[str, Any] = {
    "auto": [], "deadline": [], "round_times": list(DEFAULT_ROUND_TIMES), "round_tz": "",
    "gate": 0.35, "written_bar": [], "loop_limit": 2, "promotions": [], "never_promote": [],
}  # written_bar: asks.bar (Full send's own answers), set_written_bar
RUBRIC = ("Is this message worth interrupting the user for right now? 1 when it is concrete and new: it names a "
          "specific workspace or MR, says what changed, and asks for one decision only they can make. 0 when it is "
          "filler, a status recap, a repeat, or something greenlight could do or wait out by itself.")
PREFLIGHT_RUBRICS = {
    "check-in": "Given this idle interval and the user's recent response to check-ins, is it useful to ask what work to do next? "
                "The board-based question has not been drafted yet. Score the timing, not whether this description names a workspace.",
    "watch": "Do these newly changed workspaces appear to need a decision only the user can make now? "
             "This is a preflight list, not the final question. Do not require an Options line.",
}

# Only these complete answers are inert enough to answer without the user. Other actions still get a suggestion.
NOOP_RE = re.compile(r"^\s*(?:keep draft|keep it a draft|keep workspace|keep the workspace)\s*[.!]?\s*$", re.I)
DEADLINE_NOOP_RE = re.compile(r"^\s*(?:keep draft|keep it a draft|keep workspace|keep the workspace|keep waiting|leave it|ignore)\s*[.!]?\s*$", re.I)
HIGH_RE = re.compile(r"\b(?:merge[sd]?|deploy(?:ed)?|sign(?:ed)?[ -]?off|approve[sd]?|release[sd]?|publish(?:ed)?|force|ship)\b", re.I)
GONE_RE = re.compile(r"\b(?:delete[sd]?|remove[sd]?|close[sd]?|discard(?:ed)?|drop(?:ped)?|kill(?:ed)?|abandon(?:ed)?|wipe[sd]?|reset(?:s|ting)?|stop(?:s|ped|ping)?)\b", re.I)
LOOP_NON_DISPATCH_RE = re.compile(r"^(?:leave|park|stop|skip|wait|hold|keep|no|cancel|abort|i['\u2019]ll|i will)\b", re.I)  # I'll / I’ll
_DEADLINE_EXCLUDED_KIND_RE = re.compile(
    r"(?:^|-)(?:delete|deletes|remove|cleanup|stop|stops|reset|resets|merge|merges|signoff|sign-off|trust|asked|goal)(?:-|$)", re.I,
)
_DEADLINE_RISKY_ACT_RE = re.compile(
    r"(?<![\w-])--force(?:-with-lease)?\b|\b(?:git\s+push|gh\s+pr\s+close|glab\s+mr\s+close|git\s+branch\s+-[dD]|rm\s+-[a-z]*r[a-z]*f|"
    r"merge[sd]?|deploy(?:ed)?|sign(?:ed)?[ -]?off|approve[sd]?|publish(?:ed)?|delete[sd]?|discard(?:ed)?|wipe[sd]?|reset(?:s|ting)?|stop(?:s|ped|ping)?)\b", re.I,
)
_BARE_AFFIRM_RE = re.compile(r"^\s*(?:yes|y|ok|okay|sure|proceed|confirm|continue|do it|go ahead)\s*[.!]?\s*$", re.I)
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def deadline_eligible(kind):
    """Whether a ping kind may be opted in to deadline defaults.
    Never gates (signoff, merge-held), deletes, stops, resets, merges, trust prompts, proactive pings, or asks.NEVER_AUTO."""
    import asks  # noqa: PLC0415
    slug = decisions.slug(kind or "")
    if not slug or slug in asks.NEVER_AUTO or slug in PROACTIVE:
        return False
    return not _DEADLINE_EXCLUDED_KIND_RE.search(slug)


def deadline_option_allowed(option, question="", *, first_act=None, raw="", native_option=None):
    """Whether a ping's first option is safe to carry out automatically at a deadline.
    Never gates, deletes, stops, resets, merges, overrides, pushes, or risky instructions."""
    import asks  # noqa: PLC0415
    opt = str(option or "").strip()
    if not opt:
        return False
    texts = (opt, str(native_option).strip()) if native_option else (opt,)
    for text in texts:
        if GONE_RE.search(text) or (norm(text) != "use latest release" and HIGH_RE.search(text)):
            return False
    if _BARE_AFFIRM_RE.fullmatch(opt) and (HIGH_RE.search(question or "") or GONE_RE.search(question or "")):
        return False
    if first_act is not None:
        if not isinstance(first_act, dict) or first_act.get("id") not in (*asks.ACTING, "o0", "leave"):
            return False
        does, say = str(first_act.get("does") or ""), str(first_act.get("say") or "")
        if first_act.get("pushes") or asks.overrides(first_act, raw or question or "") or asks.risky_say(say):
            return False
        if _DEADLINE_RISKY_ACT_RE.search(does) or re.search(r"\bpush(?:es|ed|ing)?\b", does, re.I) or asks.risky_say(say, pattern=_DEADLINE_RISKY_ACT_RE):
            return False
    return True


def _parse_time_token(tok):
    m = _TIME_RE.fullmatch(str(tok or "").strip())
    if not m:
        return None
    h, mi = int(m[1]), int(m[2])
    return (h, mi, f"{h:02d}:{mi:02d}") if 0 <= h <= 23 and 0 <= mi <= 59 else None


def parse_round_times(raw, *, strict=False):
    """Parse HH:MM round times (list or CSV/whitespace string) into sorted, deduplicated 'HH:MM' strings."""
    if isinstance(raw, str):
        s = raw.strip()
        if not s or s.lower() == "off":
            return []
        tokens = [t for t in re.split(r"[,\s]+", s) if t]
    elif isinstance(raw, list):
        tokens = [str(t).strip() for t in raw if str(t).strip()]
    else:
        if strict:
            raise ValueError("round times must be comma-separated HH:MM values or 'off'")
        return list(DEFAULT_ROUND_TIMES)
    seen: set[int] = set()
    parsed: list[tuple[int, str]] = []
    bad: list[str] = []
    for tok in tokens:
        hit = _parse_time_token(tok)
        if not hit:
            bad.append(tok)
            continue
        mins = hit[0] * 60 + hit[1]
        if mins not in seen:
            seen.add(mins)
            parsed.append((mins, hit[2]))
    if strict and bad:
        raise ValueError(f"invalid round time(s): {', '.join(bad)} (expected HH:MM, 00:00–23:59)")
    return [label for _, label in sorted(parsed)]


def round_times(s=None):
    """Configured Desk round times as sorted 'HH:MM' strings; empty list turns rounds off."""
    cur = settings() if s is None else s
    raw = cur.get("round_times") if isinstance(cur, dict) else None
    if isinstance(raw, list | str):
        return parse_round_times(raw)
    return list(DEFAULT_ROUND_TIMES)


def _round_tz(tz_name=None):
    """ZoneInfo for configured IANA timezone, or None to use DST-aware local time per candidate date."""
    if isinstance(tz_name, str) and tz_name.strip():
        with contextlib.suppress(ZoneInfoNotFoundError, ValueError):
            return ZoneInfo(tz_name.strip())
    return None


def _cand_timestamps(day, h, mi, tz):
    """Epoch timestamps for a local wall time (fold=0, plus fold=1 only on a genuine DST fall-back repeat)."""
    def _mk(fold):
        if tz is not None:
            return datetime.datetime(day.year, day.month, day.day, h, mi, fold=fold, tzinfo=tz).timestamp()
        return datetime.datetime(day.year, day.month, day.day, h, mi, fold=fold).astimezone().timestamp()
    t0, t1 = _mk(0), _mk(1)
    return (t0, t1) if t1 > t0 else (t0,)


def next_round_at(now=None, s=None):
    """(epoch_seconds, 'HH:MM') of the next scheduled Desk round strictly after `now`, or None when rounds are off."""
    cur = settings() if s is None else s
    times = round_times(cur)
    if not times:
        return None
    tz = _round_tz(cur.get("round_tz") if isinstance(cur, dict) else None)
    now_ts = time.time() if now is None else float(now)
    now_dt = datetime.datetime.fromtimestamp(now_ts, tz=tz) if tz is not None else datetime.datetime.fromtimestamp(now_ts).astimezone()
    best: tuple[float, str] | None = None
    for day_offset in range(3):
        day = now_dt.date() + datetime.timedelta(days=day_offset)
        for label in times:
            h, mi = int(label[:2]), int(label[3:])
            for cand_ts in _cand_timestamps(day, h, mi, tz):
                if cand_ts > now_ts and (best is None or cand_ts < best[0]):
                    best = (cand_ts, label)
    return (int(best[0]), best[1]) if best else None


def risk(option):
    """low (inert), medium (needs confirmation), or high (a human gate)."""
    if HIGH_RE.search(option):
        return "high"
    if GONE_RE.search(option):
        return "medium"
    return "low" if NOOP_RE.fullmatch(option) else "medium"


def _valid_limit(v):
    """A loop limit from config: an int >= 0, capped at LOOP_MAX (the card keeps 12 dispatches, so 11 re-stucks at most)."""
    return min(v, LOOP_MAX) if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _config_loop_limit():
    try:
        cfg = json.loads((_state() / "config.json").read_text())
    except (OSError, ValueError):
        return None
    aut = cfg.get("autonomy") if isinstance(cfg, dict) else None
    return _valid_limit(aut.get("loop_limit")) if isinstance(aut, dict) else None


def _raw_settings():
    try:
        s = json.loads((_state() / "autonomy.json").read_text())
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def _promo_valid(e):
    """Whether a promotion entry in autonomy.json is valid: non-gate kind in KINDS, non-empty repo, low or medium risk."""
    if not isinstance(e, dict):
        return False
    kind = decisions.slug(e.get("kind") or "") if isinstance(e.get("kind"), str) else ""
    repo = e.get("repo")
    return kind in KINDS and kind not in GATES and isinstance(repo, str) and bool(repo.strip()) and e.get("risk") in PROMOTE_RISKS


def _live_promotions(listed):
    """Valid promotion entries, deduplicated by (kind, repo.lower())."""
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, Any]] = []
    for e in listed if isinstance(listed, list) else ():
        if not _promo_valid(e):
            continue
        kind, repo = decisions.slug(e["kind"]), e["repo"].strip()
        key = (kind, repo.lower())
        if key in seen:
            continue
        seen.add(key)
        item: dict[str, Any] = {"kind": kind, "repo": repo, "risk": e["risk"]}
        approved_at = decisions._num(e.get("approved_at"))
        if approved_at is not None:
            item["approved_at"] = int(approved_at)
        out.append(item)
    return out


def _clean_never_promote(listed):
    if not isinstance(listed, list):
        return []
    return sorted({slug for k in listed if isinstance(k, str) and (slug := decisions.slug(k))})


def _promo_match(kind, repo, risk_, s):
    """Matching approved promotion entry covering (kind, repo, risk_), else None."""
    if not isinstance(repo, str) or not repo.strip() or kind in GATES or risk_ not in _RISK_RANK:
        return None
    want, repo_l = _RISK_RANK[risk_], repo.strip().lower()
    for e in _live_promotions((s or {}).get("promotions")):
        if e["kind"] == kind and e["repo"].lower() == repo_l and _RISK_RANK[e["risk"]] >= want:
            return e
    return None


def _promo_covers(kind, repo, risk_, s):
    """Whether (kind, repo, risk_) is already covered by global auto opt-in (low risk) or a repo promotion."""
    if risk_ == "low" and kind in ((s or {}).get("auto") or ()) and kind not in GATES:
        return True
    return _promo_match(kind, repo, risk_, s) is not None


def settings():
    s = _raw_settings()
    out = dict(DEFAULTS)
    if (cfg_limit := _config_loop_limit()) is not None:
        out["loop_limit"] = cfg_limit
    for k, v in s.items():
        if k not in DEFAULTS:
            continue
        if k == "loop_limit":
            if (lim := _valid_limit(v)) is not None:
                out[k] = lim
        elif k == "deadline":
            if isinstance(v, list):
                out[k] = sorted({decisions.slug(x) for x in v if isinstance(x, str) and deadline_eligible(x)})
        elif k == "round_times":
            if isinstance(v, list | str):
                out[k] = parse_round_times(v)
        elif k == "round_tz":
            if isinstance(v, str):
                out[k] = v.strip()
        elif k == "promotions":
            out[k] = _live_promotions(v)
        elif k == "never_promote":
            out[k] = _clean_never_promote(v)
        else:
            out[k] = v
    return out


def loop_limit(s=None):
    """Configured re-stuck threshold for the loop breaker (0 disables it)."""
    cur = settings() if s is None else s
    lim = _valid_limit(cur.get("loop_limit")) if isinstance(cur, dict) else None
    return DEFAULTS["loop_limit"] if lim is None else lim


def save_settings(s):
    st = _state()
    st.mkdir(parents=True, exist_ok=True)
    tmp = st / f"autonomy.json.{os.getpid()}.{time.time_ns()}.tmp"
    tmp.write_text(json.dumps(s, indent=1))
    os.replace(tmp, st / "autonomy.json")


def delivery_overrides(cfg=None, *, state=None):
    """Normalized {kind: policy} overrides from config.json's `delivery` map (or `cfg` when given)."""
    src = state_io.read_json((state or _state()) / "config.json", {}) if cfg is None else cfg
    raw_map = src.get("delivery") if isinstance(src, dict) else None
    if not isinstance(raw_map, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw_map.items():
        slug = decisions.slug(k)
        if slug and isinstance(v, str) and v in DELIVERY_MODES:
            out[slug] = v
    return out


def delivery_policy(kind, cfg=None, *, state=None):
    """Delivery policy ('banner', 'desk', or 'board') for a ping kind. Unknown kinds default to 'banner'."""
    slug = decisions.slug(kind) if kind else ""
    if not slug:
        return DELIVERY_DEFAULT
    overrides = delivery_overrides(cfg, state=state)
    if slug in overrides:
        return overrides[slug]
    return DELIVERY_DEFAULTS.get(slug, DELIVERY_DEFAULT)


def delivery_kinds(cfg=None, *, state=None):
    """Ordered ping kinds shown in Settings: standard kinds plus any custom overrides in config.json."""
    extra = sorted(k for k in delivery_overrides(cfg, state=state) if k not in DELIVERY_KINDS)
    return [*DELIVERY_KINDS, *extra]


def _validate_delivery(updates):
    normalized: list[tuple[str, str]] = []
    for kind, mode in updates:
        slug = decisions.slug(kind or "")
        if not slug or mode not in DELIVERY_MODES:
            raise ValueError(f"delivery policy must be <kind> {'|'.join(DELIVERY_MODES)}")
        normalized.append((slug, mode))
    return normalized


def set_delivery(updates, *, state=None):
    """Update config.json's `delivery` map atomically under config.lock, preserving all other keys."""
    base = state or _state()
    cfg_path = base / "config.json"
    normalized = _validate_delivery(updates)
    with state_io.file_lock(cfg_path.with_suffix(".lock"), mode=0o600):
        if cfg_path.exists():
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("config.json must contain a JSON object")
        else:
            data = {}
        cur = data.get("delivery")
        delivery = dict(cur) if isinstance(cur, dict) else {}
        for slug, mode in normalized:
            for existing in [k for k in delivery if k != slug and decisions.slug(k) == slug]:
                del delivery[existing]
            delivery[slug] = mode
        data["delivery"] = delivery
        state_io.write_json_atomic(cfg_path, data, indent=2, mode=0o600, trailing_newline=True)
    return delivery


@contextlib.contextmanager
def settings_lock():
    st = _state()
    st.mkdir(parents=True, exist_ok=True)
    with (st / "autonomy-settings.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextlib.contextmanager
def promotions_lock():
    with state_io.file_lock(_state() / "autonomy-promotions.lock"):
        yield


@contextlib.contextmanager
def audit_lock():
    st = _state()
    st.mkdir(parents=True, exist_ok=True)
    with (st / "autonomy.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def audit(ev):
    st = _state()
    st.mkdir(parents=True, exist_ok=True)
    ev = {"id": f"{time.time_ns():x}-{os.getpid():x}", "ts": int(time.time())} | ev
    with audit_lock():
        with (st / "autonomy.jsonl").open("a") as fh:
            fh.write(json.dumps(ev) + "\n")
    return ev


def audit_log():
    f = _state() / "autonomy.jsonl"
    if not f.exists():
        return []
    out = []
    for line in f.read_text(errors="replace").splitlines():  # one bad byte mustn't hide (or block copies to) every entry
        if line.strip():
            with contextlib.suppress(ValueError):
                out.append(json.loads(line))
    return [r for r in out if isinstance(r, dict)]


def amend_audit(aid, **changes):
    with audit_lock():
        log = audit_log()
        e = next(x for x in log if x.get("id") == aid)
        e.update(changes)
        st = _state()
        tmp = st / "autonomy.jsonl.tmp"
        tmp.write_text("".join(json.dumps(x) + "\n" for x in log))
        os.replace(tmp, st / "autonomy.jsonl")
        return e


def record_outcomes(outcomes, marker=None, owe=False):
    """Copy +24 h outcomes ({record id: (outcome, outcome_at)}, or a function returning them, called under the lock) from
    decisions.jsonl onto the auto answers in autonomy.jsonl that don't have one yet. Returns how many entries it wrote.
    marker: a file saying a copy is owed. owe: create it first, under the lock, so a concurrent caller's clean-up can't
    drop it; it's removed once the copy has landed (a failure raises and leaves it)."""
    f = _state() / "autonomy.jsonl"
    with audit_lock():
        if marker is not None and owe:
            marker.touch()
        got = outcomes() if callable(outcomes) else outcomes
        log = audit_log() if got and f.exists() else []
        n = 0
        for e in log:
            hit = got.get(e["record"]) if isinstance(e, dict) and e.get("act") in ("auto", "deadline") and not e.get("cancelled") \
                and isinstance(e.get("record"), str) and e.get("outcome") is None else None
            if hit:
                e["outcome"], e["outcome_at"] = hit
                n += 1
        if n:
            tmp = _state() / "autonomy.jsonl.tmp"
            tmp.write_text("".join(json.dumps(x) + "\n" for x in log))
            os.replace(tmp, f)
        if marker is not None:
            marker.unlink(missing_ok=True)
    return n


def norm(s):
    return " ".join(str(s).lower().split())


def picked(r):
    """The option a past record's answer chose, as text, or None (typed something else, dismissed, unanswered)."""
    if r.get("answer") is None:
        return None
    c, opts = r.get("choice"), r.get("options") or []
    if isinstance(c, int) and 0 <= c < len(opts):
        return opts[c]
    return None


def match(label, options):
    """Index of a past option label among this question's options: same text, else the same first word ("delete" ~ "delete all 3")."""
    low = [norm(o) for o in options]
    lab = norm(label)
    if lab in low:
        return low.index(lab)
    first = lab.split(" ")[0] if lab else ""
    hits = [i for i, o in enumerate(low) if o.split(" ")[0] == first]
    return hits[0] if len(hits) == 1 else None


def human(r):
    """Answered by the user (not by autonomy or deadline default, not dismissed)."""
    return r.get("answer") is not None and r.get("answer_via") not in ("auto", "deadline")


def tally(kind, options, recs):
    """Past answers to this kind, as counts per current option, plus how many there were in all (incl. typed answers)."""
    counts, n = [0] * len(options), 0
    for r in recs:
        if r.get("kind") != kind or not human(r):
            continue
        n += 1
        label = picked(r)
        i = match(label, options) if label is not None else None
        if i is not None:
            counts[i] += 1
    return counts, n


def notes(kind, question, recs, limit=8):
    """What the model is told: the last answers to this kind, and memory/MEMORY.md lines that mention it."""
    past = [r for r in recs if r.get("kind") == kind and human(r)][-limit:]
    lines = [f"Past {kind} questions and the user's answers (oldest first):"]
    lines += [f"- {' '.join(r['question'].split())[:200]} → {r['answer']}" for r in past] or ["- none yet"]
    try:
        mem = MEMORY.read_text() if MEMORY.exists() else ""
    except OSError:
        mem = ""
    words = {w for w in re.findall(r"[a-z][a-z-]{3,}", f"{kind} {question}".lower())} - {"this", "that", "with", "from", "have"}
    hits = [l.strip() for l in mem.splitlines() if l.strip() and (kind in l.lower() or len(words & set(re.findall(r"[a-z][a-z-]{3,}", l.lower()))) >= 2)]
    if hits:
        lines += ["The user's standing decisions (memory/MEMORY.md):"] + [f"- {h[:200]}" for h in hits[:limit]]
    return "\n".join(lines)


def model_choice(question, options, context, model=None):
    """decide.choice (on `model` when given: full send's), or None when system one isn't installed, fails, or is the
    unconfigured local fallback."""
    if decide is None:
        return None
    try:
        d = decide.choice(context, question, options, **({"model": model} if model else {}))
    except Exception as e:
        print(f"autonomy: decide.choice: {e}", file=sys.stderr)
        return None
    try:
        i = int(d["index"])
        p = float((d.get("probs") or {}).get(options[i], d.get("confidence", 0)))
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    if not 0 <= i < len(options) or d.get("provider") == "local":
        return None  # the local fallback is a guess by design: the past answers decide alone
    return {"index": i, "prob": max(0.0, min(1.0, p)), "provider": d.get("provider") or "?"}


def tier_of(p, risk_, opted, full=False):
    """full: a full-send workspace's question, where Chief answers a medium-risk one too when it's sure (never a high one)."""
    if risk_ == "high" or p < T2:
        return 3
    return 1 if p >= T1 and (risk_ == "low" and opted or full) else 2


calibrate = decisions.calibrate


def candidates(cal=None, s=None):
    """Kinds worth opting in: not yet, and their tier-1-strength proposals were right at least T1 of the time."""
    cal, s = calibrate() if cal is None else cal, settings() if s is None else s
    never = set(_clean_never_promote(s.get("never_promote")))
    out = []
    for kind in KINDS:
        if kind in GATES or kind in never:
            continue
        b = cal.get(kind, {}).get("bands", {}).get("auto", {})
        # never one whose outcome rate keeps it below tier 1: opting it in would answer nothing
        if kind not in s["auto"] and b.get("n", 0) >= GRADUATE and b["acc"] >= T1 and not outcome_holds(kind, cal):
            out.append({"kind": kind, "n": b["n"], "right": b["right"], "acc": b["acc"]})
    return out


def resolve_row(ws=(), text=""):
    """Single scan row matching `ws` (ids or names) or inferred from `text`, else None."""
    scanned, whole = decisions.scan()
    ws_list = [w for w in ([ws] if isinstance(ws, str) else (ws or ())) if isinstance(w, str) and w]
    hit = [r for r in scanned if r.get("id") and r["id"] in ws_list]
    # An ID disambiguates its own display name, but a different name still makes this a group.
    names = set(ws_list) - {v for r in hit for v in (r["id"], r.get("name")) if v}
    hit.extend(r for r in scanned if r.get("name") and r["name"] in names)
    if not hit and text and whole:  # as decisions.situations
        hit = [r for r in scanned if r.get("name") and len(r["name"]) > 3
               and re.search(rf"(?<![\w/.-]){re.escape(r['name'])}(?![\w/-])", text)]
    uniq = list({(r.get("id") or id(r)): r for r in hit}.values())
    return uniq[0] if len(uniq) == 1 else None


def _same_ws(r, wid, ws_name):
    r_wid, r_ws = r.get("worktree_id"), r.get("workspace")
    if wid and r_wid:
        return r_wid == wid
    return bool((wid and r_ws == wid) or (ws_name and r_ws == ws_name))


def _is_dispatch_answer(r):
    """Whether an auto-answered record dispatched work (not undone, not 'leave it' / 'park it')."""
    if r.get("did") in ("undone", "failed", "stale", "late"):  # withdrawn, or nothing launched
        return False
    if r.get("acts"):
        p, acts = r.get("picked"), r.get("acts")
        if isinstance(p, int) and 0 <= p < len(acts):
            aid = acts[p].get("id")
            if aid in ("tell", "fix", "verify", "fresh"):
                return True
            if aid != "o0":
                return False
            return norm((r.get("options") or [r.get("answer")])[0]) == "dispatch again"
    return not LOOP_NON_DISPATCH_RE.match(norm(r.get("answer") or ""))


def _last_loop_reset(recs, wid, ws_name, step, cutoff):
    """Newest valid human answer to a loop-breaker ask for this workspace + step within the window, else 0."""
    import asks  # noqa: PLC0415
    latest = 0
    for r in recs:
        if not r.get("loop_breaker") or not human(r) or r.get("did") in ("failed", "stale", "late"):
            continue
        action = (asks.chosen(r) or {}).get("id")
        if action == "hint" or (action in ("fresh", "park") and r.get("did") not in ("done", "over")):
            # The hint button asks for input. Only a typed reply actually supplies it.
            continue
        if not _same_ws(r, wid, ws_name):
            continue
        r_step = r.get("step") or ""
        if (step and r_step != step) or (not step and r_step):
            continue
        ts = int(r.get("answered") or r.get("ts") or 0)
        if ts >= cutoff and ts > latest:
            latest = ts
    return latest


def _auto_dispatch_times(recs, wid, ws_name, step, cutoff, reset_ts=0):
    """Prior auto-answered agent-stuck dispatch records for the same workspace + step within the loop window."""
    candidates = []
    for r in recs:
        if r.get("answer_via") not in ("auto", "deadline") or r.get("kind") != "agent-stuck":
            continue
        ts = r.get("answered") or r.get("ts") or 0
        if ts < cutoff or (reset_ts and ts <= reset_ts) or not _same_ws(r, wid, ws_name):
            continue
        r_step = r.get("step") or ""
        if (step and r_step != step) or (not step and r_step):
            continue
        if _is_dispatch_answer(r):
            candidates.append((r.get("id"), ts))
    if not candidates:
        return []
    # Plain answers have no queued action, so undo records their withdrawal only in the audit.
    undone = {e["record"] for e in audit_log() if isinstance(e, dict) and e.get("act") in ("auto", "deadline")
              and e.get("undone") and isinstance(e.get("record"), str)}
    return [ts for rid, ts in candidates if rid not in undone]


def eligible_dispatch(d, step, row, dispatches):
    """A real attempt on this step, still relevant to the current workspace."""
    import ws_state  # noqa: PLC0415
    if not isinstance(d, dict) or d.get("pending") or (step and d.get("step") != step):
        return False
    if d.get("agent") in ("launch interrupted", "launch pending") or d.get("quota"):
        return False
    return not row or not (ws_state.died_on_quota(d, row, dispatches) or ws_state.moved_on(d, row, dispatches))


def _restucks(card, step, cutoff, row, reset_ts, times):
    """Pair each decision with its next launch, once. Keep decision-only evidence where card history is missing."""
    dispatches = card.get("dispatches") or []
    in_window = prior = 0
    launches = []
    for d in dispatches:
        if not isinstance(d, dict) or d.get("step") != step:
            continue
        ts = d.get("ts") or 0
        eligible = eligible_dispatch(d, step, row, dispatches)
        if not d.get("source") or d["source"] in ("orchestrate", "ask"):  # never pair a manual launch
            launches.append((ts, eligible))
        if not eligible:
            continue
        if reset_ts and ts <= reset_ts:
            continue
        if ts >= cutoff:
            in_window += 1
        else:
            prior += 1
    # Both journals use integer seconds. Give simultaneous answers the same window. A launch
    # stamped at its start may be the preceding attempt, so prefer the next launch when available.
    auto_n = len(times)
    until = float("inf")
    for answered, n in sorted(Counter(times).items(), reverse=True):
        candidates = [run for run in launches if answered <= run[0] <= until]
        candidates.sort(key=lambda run: (run[0] == answered, run[0]))
        for run in candidates[:n]:
            launches.remove(run)
            auto_n -= int(not run[1])
        until = answered
    return max(auto_n, in_window if prior else max(0, in_window - 1))


def loop_applies(text, ask=False):
    """Replace the stuck fork or a bare stuck notification, preserving callers' own choices."""
    options = decisions.split_options(text or "")[1]
    return (not ask and not options) or [norm(o) for o in options] == ["dispatch again", "leave it"]


def loop_state(kind, *, ws=(), text="", step=None, recs=None, s=None, now=None, row=None, card=None):
    """Loop-breaker info when the same workspace + step re-stuck >= loop_limit times in 24h after a dispatch, else None."""
    lim = loop_limit(s)
    if lim <= 0 or decisions.slug(kind or "") != "agent-stuck":
        return None
    ws_list = [ws] if isinstance(ws, str) else list(ws or ())
    row = decisions.clean_row(resolve_row(ws_list, text) if row is None else row)
    wid = row.get("id") or (ws_list[0] if len(ws_list) == 1 else "")
    ws_name = row.get("name") or (ws_list[0] if len(ws_list) == 1 else "")
    card_key = row.get("card") or ws_name
    step = step if step is not None else (row.get("next") or {}).get("step") or ""
    if not (wid or ws_name):
        return None
    now = time.time() if now is None else now
    cutoff = now - LOOP_WINDOW
    recs = decisions.load() if recs is None else recs
    reset_ts = _last_loop_reset(recs, wid, ws_name, step, cutoff)
    times = _auto_dispatch_times(recs, wid, ws_name, step, cutoff, reset_ts=reset_ts)
    if step and card is None and card_key:
        import ws_state  # noqa: PLC0415
        card = ws_state.load(card_key) if ws_state.path(card_key).exists() else {}
    count = len(times)
    if step and card and not (wid and card.get("id") and card["id"] != wid):
        count = _restucks(card, step, cutoff, row, reset_ts, times)
    if count < lim:
        return None
    return {"count": count, "limit": lim, "ws": ws_name or wid, "worktree_id": wid, "card": card_key, "step": step,
            "sha": (row.get("mr") or {}).get("sha"), "goal": row.get("goal")}


def record_loop_hold(info, kind, text, key=None, ws=()):
    """Record a loop-breaker hold in the diagnostic trail and autonomy.jsonl."""
    slug = decisions.slug(kind or "") or "agent-stuck"
    step_tok, step_h = diag.step_token(info.get("step") or "")
    ev_fields: dict[str, Any] = {
        "guard": "loop", "did": "held", "ping_kind": slug,
        "ws_h": diag.h(info.get("ws") or info.get("worktree_id")),
        "n": info["count"], "limit": info["limit"],
    }
    if step_tok:
        ev_fields["step"] = step_tok
    if step_h:
        ev_fields["step_h"] = step_h
    diag.event("guard", **ev_fields)
    return audit({"act": "held", "why": "loop", "kind": slug, "step": info.get("step") or "",
                  "count": info["count"], "limit": info["limit"], "ws": list(ws), "key": key, "text": text})


def outcome_cap(cal, p, why):
    """P capped at the outcome rate (advanced + merged over known +24 h outcomes) of P's band and of the whole kind, each once
    it has MIN_OUTCOMES: answers you'd agree with that don't move the work on never reach tier 1. Exact counts, never the
    rounded rate (113 of 119 is below T1)."""
    cal = cal or {}
    rates = [(x["outcome_good"] / x["outcome_n"], x) for x in (cal.get("outcome_bands", {}).get(decisions.band(p)), cal)
             if x and x.get("outcome_n", 0) >= MIN_OUTCOMES]
    rate, src = min(rates, key=lambda rx: rx[0], default=(p, None))
    if src and rate < p:
        shown = src["outcome_good"] * 100 // src["outcome_n"] / 100  # rounded down, so 113/119 (0.949) never reads as 0.95 (T1)
        why.append(f"capped at {shown:.2f}: {src['outcome_good']} of {src['outcome_n']} such decisions moved the work on")
        return rate
    return p


def outcome_holds(kind, cal=None):
    """Whether this kind's outcome rate (tier 1's band, or the whole kind) keeps any answer to it below tier 1: then nothing
    answers it for you, Full send's written answers included."""
    cal = calibrate() if cal is None else cal
    # the kind exactly as its decisions record it (decisions.kind_of): one spelling per kind, as propose and calibrate key it
    return bool(kind) and outcome_cap(cal.get(kind), 1.0, []) < T1


def pick_holds(kind, recs):
    """Whether you take Full send's own pick too rarely (under asks.SURE) for it to answer this kind (PICK_KINDS) itself. Judged on
    your answers of the last PICK_WINDOW, or the newest MIN_OUTCOMES when it has fewer, so the evidence doesn't lapse once Full send
    answers most of them; an answer of its own that you undid counts against it. Fewer than MIN_OUTCOMES in all never holds."""
    import asks  # noqa: PLC0415
    undone = {e.get("record") for e in decisions._read_strict(_state() / "autonomy.jsonl") if e.get("undone")}  # unreadable: raises
    took: list[tuple[float, bool]] = []
    for r in recs:
        if r.get("kind") == kind:
            ts = decisions._num(r.get("answered")) or 0
            took += [(ts, False)] if r.get("id") in undone else [(ts, x[-1]) for x in _bar_answers([r], (*asks.ACTING, "o0"))]  # o0: the caller's own
    took.sort(key=lambda x: x[0])
    recent = [x for x in took if x[0] >= time.time() - PICK_WINDOW]
    judged = recent if len(recent) >= MIN_OUTCOMES else took[-MIN_OUTCOMES:]
    return len(judged) >= MIN_OUTCOMES and sum(t for _, t in judged) / len(judged) < asks.SURE


def _apply_caps(p, cal, out_cal, why):
    """Apply outcome (`out_cal`) and band-agreement (`cal`) caps until P settles across bands."""
    for _ in range(len(decisions.BANDS) + 1):
        before = p
        b = (cal or {}).get("bands", {}).get(decisions.band(p))
        floor = T1 if p >= T1 else T2 if p >= T2 else 0
        # both caps of P's band apply to P as it entered that band: the agreement cap moving P down first must never skip it
        caps = [outcome_cap(out_cal, before, why)]
        if b and b["n"] >= MIN_BAND and b["acc"] < floor:  # a band whose proposals measured below its floor caps P at that
            why.append(f"capped at {b['right'] * 100 // b['n'] / 100:.2f}: {b['right']} of {b['n']} such proposals were right")
            caps.append(b["acc"])
        p = min(caps)
        if p == before:
            break
    return p


def _single_repo(projects):
    """Single non-empty repo shared by all entries in `projects` (case-insensitive), else None."""
    if not projects or any(not isinstance(p, str) or not p.strip() for p in projects):
        return None
    repos = {p.strip().lower(): p.strip() for p in projects if isinstance(p, str)}
    return next(iter(repos.values())) if len(repos) == 1 else None


def _resolve_repo(ws=(), text=""):
    """Single repo shared by every workspace named in `ws` (or inferred from `text`), else None (fail closed)."""
    ws_list = ([ws] if ws else []) if isinstance(ws, str) else [w for w in (ws or ()) if isinstance(w, str) and w]
    scanned = [r for r in decisions.rows() if isinstance(r, dict)]
    if ws_list:
        by_id = {r["id"]: r for r in scanned if isinstance(r.get("id"), str) and r["id"]}
        by_name: dict[str, list[dict[str, Any]]] = {}
        for r in scanned:
            if isinstance(r.get("name"), str) and r["name"]:
                by_name.setdefault(r["name"], []).append(r)
        projects: list[Any] = []
        for w in ws_list:
            if w in by_id:
                projects.append(by_id[w].get("project"))
            elif w in by_name:
                projects.extend(r.get("project") for r in by_name[w])
            else:
                return None
        return _single_repo(projects)
    if not text:
        return None
    hits = [r for r in scanned if isinstance(r.get("name"), str) and len(r["name"]) > 3
            and re.search(rf"(?<![\w/.-]){re.escape(r['name'])}(?![\w/-])", text)]
    return _single_repo([r.get("project") for r in hits])


def propose(kind, text, recs=None, s=None, full_send=None, *, ws=None, step=None, now=None, repo=None):
    """The proposal for a question of this kind (text may end in an Options line), or None when it isn't one we
    propose for (an unknown kind, no options). full_send: the full-send model (scripts/fullsend.py) when the question is
    about a workspace in full send: it makes the pick, and a sure medium-risk answer is given for you (never a gate's)."""
    question, options = decisions.split_options(text)
    kind = decisions.slug(kind or "")
    if kind not in KINDS or len(options) < 2:
        return None
    recs = decisions.load() if recs is None else recs
    s = settings() if s is None else s
    if repo is None:
        repo = _resolve_repo(ws, question)
    repo_promo = _promo_match(kind, repo, "low", s)
    repo_recs = ([r for r in recs if isinstance(r.get("repo"), str) and r["repo"].strip().lower() == repo.strip().lower()]
                 if repo_promo and isinstance(repo, str) else None)
    tally_recs = repo_recs if repo_recs is not None else recs
    counts, n = tally(kind, options, tally_recs)
    k = len(options)
    if kind == "agent-stuck" and (loop := loop_state(kind, ws=ws, text=question, step=step, recs=recs, s=s, now=now)):
        post = [(c + 1) / (n + k) for c in counts]
        i = max(range(k), key=lambda j: (post[j], counts[j], -j))
        msg = f"loop breaker: {loop['count']} re-stucks on {loop['step'] or 'step'} in 24h (limit {loop['limit']})"
        return {"kind": kind, "choice": options[i], "index": i, "prob": round(post[i], 3), "tier": 3, "risk": risk(options[i]),
                "provider": "history", "count": n, "agree": counts[i], "why": msg, "loop": loop}
    m = model_choice(question, options, notes(kind, question, tally_recs), model=full_send)
    w = MODEL_WEIGHT if m else 0
    # the past answers as a Dirichlet(1) posterior, with the model's pick worth w answers of its own
    post = [(c + 1 + (w * m["prob"] if m and i == m["index"] else w * (1 - m["prob"]) / (k - 1) if m else 0)) / (n + k + w)
            for i, c in enumerate(counts)]
    i = max(range(k), key=lambda j: (post[j], counts[j], -j))
    p = post[i]
    # full send: the strong model's pick stands when it is sure itself and your past answers don't say otherwise (band caps still apply)
    sure = bool(full_send and m and kind not in GATES and m["prob"] >= T1 and counts[m["index"]] == max(counts))
    if sure:
        i, p = m["index"], max(post[m["index"]], m["prob"])
    why: list[str] = []
    cal = calibrate(repo_recs, verdicts=recs).get(kind) if repo_recs is not None else calibrate(recs).get(kind)
    out_cal = cal if (repo_recs is None or (cal or {}).get("outcome_n", 0) >= MIN_OUTCOMES) else calibrate(recs).get(kind)
    p = _apply_caps(p, cal, out_cal, why)
    r = risk(options[i])
    promo = _promo_match(kind, repo, r, s)
    opted = kind in s["auto"] and kind not in GATES
    promoted = bool(promo) and _promo_text_risk(options[i], question) in PROMOTE_RISKS
    # full send answers a sure medium-risk pick too, never a gate's, and never one undo can't take back (delete, stop, reset, merge...),
    # whether the option or the question says so ("reset it onto main? yes")
    full = sure and kind != "delete-workspace" and not any(x.search(t) for x in (GONE_RE, HIGH_RE) for t in (options[i], question))
    t = 3 if kind in GATES else tier_of(p, r, opted, full or promoted)
    if full and t == 1:
        why.append(f"full send: answered on {full_send}")
    elif promoted and t == 1 and promo:
        why.append(f"promoted: {kind} in {promo['repo']} ({promo['risk']} risk)")
    elif r != "low" and not promoted:
        why.append(f"{options[i]!r} is {r} risk: {'always asked' if r == 'high' else 'never answered for you'}")
    elif p >= T1 and not opted and not promoted:
        why.append(f"{kind} isn't opted in to auto answers")
    prob = round(p, 3) if decisions.band(round(p, 3)) == decisions.band(p) else math.floor(p * 1000) / 1000  # 0.9496 is no 0.95
    return {"kind": kind, "choice": options[i], "index": i, "prob": prob, "tier": t, "risk": r,
            "provider": m["provider"] if m else "history", "count": n, "agree": counts[i], "why": "; ".join(why)}


def quiet_propose(kind, text, full_send=None, *, ws=None, step=None):
    """propose() that never fails its caller: a ping still goes out, plain, when this breaks."""
    try:
        return propose(kind, text, full_send=full_send, ws=ws, step=step)
    except Exception as e:
        print(f"autonomy: {e}", file=sys.stderr)
        return None


def outcome(r, now):
    """A proactive question's end: 'acted' (answered), 'dismissed' (closed with ✕, cleared, superseded or left a day), None (still waiting)."""
    if r.get("answer") is not None:
        return "acted"
    if r.get("closed") or now - r["ts"] > STALE:
        return "dismissed"
    return None


def gate(kind, text="", recs=None, s=None, now=None):
    """May a proactive question of this kind (an idle check-in, the watch, a --proactive ping) interrupt the user now?
    Score: acted-on versus dismissed history of the kind (decayed, Beta(1,1)), halved per one still waiting
    unanswered, and with the system-one model's read of the text (decide.score against RUBRIC) when there is text."""
    now = time.time() if now is None else now
    recs = decisions.load() if recs is None else recs
    s = settings() if s is None else s
    kind = decisions.slug(kind or "")
    acted = dismissed = 0.0
    waiting = 0
    for r in recs:
        if r.get("kind") != kind or r.get("closed") == "cleared":  # the inbox's Clear all is housekeeping, not a verdict
            continue
        o = outcome(r, now)
        w = 0.5 ** (max(0, now - r["ts"]) / HALF_LIFE)
        if o == "acted":
            acted += w
        elif o == "dismissed":
            dismissed += w
        else:
            waiting += 1
    hist = (acted + 1) / (acted + dismissed + 2)
    score = hist * 0.5 ** waiting
    provider = "history"
    if text and decide is not None:
        try:
            d = decide.score(text, PREFLIGHT_RUBRICS.get(kind, RUBRIC))
            if d.get("provider") != "local":
                model_score = max(0.0, min(1.0, float(d["score"])))
                score = min(score, (score + model_score) / 2)  # content may hold a ping; repeated dismissals still veto it
                provider = d.get("provider") or "?"
        except Exception as e:
            print(f"autonomy: decide.score: {e}", file=sys.stderr)
    ok = score >= s["gate"]
    return {"ok": ok, "kind": kind, "score": round(score, 3), "threshold": s["gate"], "acted": round(acted, 2),
            "dismissed": round(dismissed, 2), "waiting": waiting, "provider": provider, "delivery": delivery_policy(kind)}


def act(rec_id, prop, text, key=None, ws=()):
    """Tier 1: answer the record for the user, and log it with what undo needs. Returns the audit entry."""
    if not rec_id:
        raise ValueError("auto answer has no saved decision record")
    entry = None
    try:
        with decisions.book() as recs:
            for r in recs:
                if r["id"] == rec_id and decisions.is_open(r):
                    decisions.settle(r, prop["choice"], "auto")
                    entry = audit({"act": "auto", "record": rec_id, "kind": prop["kind"], "choice": prop["choice"],
                                   "prob": prop["prob"], "provider": prop["provider"], "text": text, "key": key, "ws": list(ws)}
                                  | ({"raw": prop["raw"]} if prop.get("raw") else {}))
                    break
            else:
                raise ValueError(f"auto answer record {rec_id} is not open")
    except Exception:
        if entry:
            amend_audit(entry["id"], cancelled=int(time.time()))
        raise
    return entry


def undo(aid, *, now=None):
    """Reask an auto or deadline answer, then record the user's correction for calibration.
    Deadline answers may be undone within 24 h (DEADLINE_UNDO_SECS)."""
    hit = [e for e in audit_log() if e.get("id") == aid and e.get("act") in ("auto", "deadline")]
    if not hit:
        sys.exit(f"autonomy.py undo: no auto or deadline answer {aid}")
    e = hit[0]
    if e.get("undone"):
        return e
    now_ts = time.time() if now is None else float(now)
    is_dl = e.get("act") == "deadline"
    if is_dl and now_ts - float(e.get("ts") or 0) > DEADLINE_UNDO_SECS:
        sys.exit(f"autonomy.py undo: deadline undo window (24h) expired for {aid}")
    import greenlight  # lazily: its import reads config
    q, opts = decisions.split_options(e["text"])
    rec_all = next((r for r in decisions.load() if r["id"] == e["record"]), None)
    rec = rec_all if rec_all and rec_all.get("acts") else None  # asks.py's: the same answers, doing the same
    lead = (f"Undo: deadline default carried out {e['choice']!r}; it's yours now." if is_dl
            else f"Undo: greenlight answered {e['choice']!r} for you; it's yours now.")
    asked = greenlight.ping(f"{lead}\n{q}" + ("" if rec else (f"\nOptions: {' | '.join(opts)}" if opts else "")),
                            f"@undo:{aid}", e.get("ws") or (), e["kind"], ask=True, reuse=rec)
    if not asked or not (asked.get("asked") or asked.get("superseded")):
        raise RuntimeError("re-ask was not recorded")
    if rec_all:  # mark original record undone; if tick hasn't carried it out yet, it never will
        with decisions.book() as book:
            for r in book:
                if r["id"] == rec_all["id"]:
                    r["undone"] = True
                    if not r.get("did"):
                        r.update(did="undone", did_at=int(now_ts))
    return amend_audit(aid, undone=int(now_ts), reasked_record=asked.get("asked"))


BAR_MIN = 0.5  # the lowest written_bar `min` the setter takes: below it the writer is guessing
BAR_BANDS = ((0.0, 0.5), (0.5, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 1.0))  # the writer's confidence, as bar_bands reports agreement by it
SET_FLAGS = ("--auto", "--deadline", "--round-times", "--tz", "--loop-limit", "--gate", "--delivery", "--written-bar", "--repo", "--kinds", "--answers")  # what `set` reads
REPO_RE = re.compile(r"^[\w.-]+(?:/[\w.-]+)+$")  # owner/repo, or a GitLab group/subgroup/repo


def bar_kinds():
    """The question kinds a written_bar entry may name (slugged, as asks.bar compares them): the ping kinds greenlight knows, and every
    stage of the bundled and your own lifecycles as greenlight reads them, less the kinds Full send never answers (asks.NEVER_AUTO)."""
    import asks  # noqa: PLC0415 - imports only decisions; asks imports this module lazily too
    import greenlight  # noqa: PLC0415 - its ping kinds and lifecycle reader; lazily, as undo does
    steps = set()
    for d in (ROOT / "lifecycles", _state() / "lifecycles"):
        for f in sorted(d.glob("*.md")) if d.is_dir() else ():
            with contextlib.suppress(OSError, UnicodeDecodeError, ValueError):
                steps |= {st["key"] for st in greenlight._parse_lifecycle(f, f.read_text(), "bundled")["stages"]}
    return sorted({decisions.slug(k) for k in (*greenlight._KNOWN_PING_KINDS, *steps)} - {"custom", *asks.NEVER_AUTO})


def _bar_scope(e):
    """An entry's scope as asks.bar reads it: (repo or None, kinds or None, answers or None). Kinds are slugged and answers kept to the
    acting ones, string members only; an answers list naming every acting answer is any (None), as it is to asks.bar."""
    import asks  # noqa: PLC0415
    kinds, answers = e.get("kinds"), e.get("answers")
    ks = frozenset(decisions.slug(k) for k in kinds if isinstance(k, str)) - {""} if isinstance(kinds, list) else None  # "!!!" names no kind
    acts = frozenset(a for a in answers if isinstance(a, str)) & frozenset(asks.ACTING) if isinstance(answers, list) else None
    return e.get("repo"), ks, None if acts == frozenset(asks.ACTING) else acts


def _bar_valid(e):
    """Whether asks.bar can honour this entry: an object of its known keys, a confidence for its min, a string repo, and lists for kinds and
    answers that leave at least one kind and one acting answer to match. Any other (a hand-edited typo) is never matched or rewritten by
    the setter, and the report counts it (bar_ignored) rather than listing it."""
    import asks  # noqa: PLC0415
    if not (isinstance(e, dict) and not set(e) - asks.BAR_KEYS and isinstance(e.get("min"), int | float) and not isinstance(e["min"], bool)
            and 0 < e["min"] <= 1 and isinstance(e.get("repo", ""), str) and all(isinstance(e.get(k, []), list) for k in ("kinds", "answers"))):
        return False
    _repo, kinds, answers = _bar_scope(e)
    return kinds != frozenset() and answers != frozenset()


def _live_bars(listed):
    """The entries asks.bar can reach, in order: valid ones, the first of each scope (a later one with the same scope never matches)."""
    seen, out = set(), []
    for e in listed if isinstance(listed, list) else ():
        if _bar_valid(e) and (sc := _bar_scope(e)) not in seen:
            seen.add(sc)
            out.append(e)
    return out


def _covers(wide, narrow):
    """Whether scope `wide` covers all of `narrow`: each of its parts is any (None), or holds narrow's."""
    return all(w is None or n is not None and (w == n if isinstance(w, str) else n <= w) for w, n in zip(wide, narrow, strict=True))


def _bar_inputs(m, repo, kinds, answers):
    """set_written_bar's inputs, checked: (min or "off", repo, kinds slugged and sorted, answers in asks.ACTING order, or None for every
    acting answer). ValueError. Removing ("off") checks no kind against today's list, so a bar for a stage since gone can still go."""
    import asks  # noqa: PLC0415
    if m != "off":
        try:
            m = float(m)
        except (TypeError, ValueError):
            m = -1.0
        if not BAR_MIN <= m <= 1.0:
            raise ValueError(f"the bar is a number from {BAR_MIN} to 1.0, or off")
    if repo is not None and not REPO_RE.match(repo):
        raise ValueError(f"--repo {repo!r}: an owner/repo")
    if kinds is not None:
        kinds = sorted({decisions.slug(k) for k in kinds if k.strip()} - {""})
        if not kinds:
            raise ValueError("--kinds: name at least one kind")
        if m != "off" and (never := [k for k in kinds if k in asks.NEVER_AUTO]):
            raise ValueError(f"--kinds {', '.join(never)}: Full send never answers these for you")
        known = bar_kinds() if m != "off" else []
        if m != "off" and (unknown := [k for k in kinds if k not in known]):
            raise ValueError(f"--kinds {', '.join(unknown)}: unknown; one of {', '.join(known)}")
    if answers is not None:
        if not answers or not set(answers) <= set(asks.ACTING):
            raise ValueError(f"--answers: only answers that send an agent ({', '.join(asks.ACTING)}); never accept, override or merge")
        answers = None if set(answers) == set(asks.ACTING) else [a for a in asks.ACTING if a in answers]
    return m, repo, kinds, answers


def _settings_for_edit():
    """autonomy.json as written, every key kept: {} when there's none. ValueError when it can't be read as an object,
    so `autonomy.py set` never replaces a file you're halfway through editing by hand."""
    f = _state() / "autonomy.json"
    if not f.exists():
        return {}
    try:
        raw = json.loads(f.read_text())
    except (OSError, ValueError) as e:
        raise ValueError(f"autonomy.json can't be read ({type(e).__name__}); fix it by hand first") from None
    if not isinstance(raw, dict):
        raise ValueError("autonomy.json isn't an object; fix it by hand first")
    return raw


def _settings_for_bar_edit():
    """autonomy.json as written, every key kept: {} when there's none. ValueError when it can't be read as an object with a written_bar
    list, so a bar edit never replaces a file you're halfway through editing by hand."""
    raw = _settings_for_edit()
    if not isinstance(raw.get("written_bar", []), list):
        raise ValueError("autonomy.json isn't an object with a written_bar list; fix it by hand first")
    return raw


def set_written_bar(m, repo=None, kinds=None, answers=None):
    """Sets the written_bar entry with exactly this scope to min `m` (0.5 to 1.0), or removes it (m "off"). A scope with no entry gets a new
    one, before the first entry that covers all of its scope so that one doesn't shadow it (asks.bar takes the first match). Hand-made
    duplicates of the scope go with it, so none left behind takes over. ValueError on a bad input, or "off" with no entry of that scope.
    Every other key and entry in autonomy.json stays as it was. Returns the entries."""
    m, repo, kinds, answers = _bar_inputs(m, repo, kinds, answers)
    entry = {k: v for k, v in (("repo", repo), ("kinds", kinds), ("answers", answers)) if v is not None}
    scope = _bar_scope(entry)
    with settings_lock():
        raw = _settings_for_bar_edit()
        bars = list(raw.get("written_bar", []))
        same = [i for i, e in enumerate(bars) if _bar_valid(e) and _bar_scope(e) == scope]
        if m == "off" and not same:
            raise ValueError("no entry has that scope (give the same --repo, --kinds and --answers it was set with)")
        if same:
            gone = same if m == "off" else same[1:]  # off: every entry of the scope; a new min: the first takes it, its duplicates go
            bars = [entry | {"min": m} if i == same[0] else e for i, e in enumerate(bars) if i not in gone]
        else:
            bars.insert(next((i for i, e in enumerate(bars) if _bar_valid(e) and _covers(_bar_scope(e), scope)), len(bars)), entry | {"min": m})
        raw["written_bar"] = bars
        save_settings(raw)
    return bars


def _bar_answers(recs=None, acting=None):
    """The Full send questions you answered yourself where the writer's own pick led and sent an agent: (repo, kind, its answer id, the
    writer's confidence in it, whether you took it). `sure` on the record is that confidence; a record without it (the plain form, a pick
    the filter dropped or an override reordered, or one asked before #682) says nothing about the writer. Nor does a question no bar
    could ever answer for you: a NEVER_AUTO kind, or a pick whose instructions asks.risky_say flags. acting: the answer ids that count."""
    import asks  # noqa: PLC0415
    out, acting = [], acting or asks.ACTING
    for r in decisions.load() if recs is None else recs:
        acts, conf = r.get("acts"), r.get("sure")
        if (not isinstance(acts, list) or not acts or not isinstance(acts[0], dict) or acts[0].get("id") not in acting
                or isinstance(conf, bool) or not isinstance(conf, int | float) or not 0 <= conf <= 1
                or r.get("answer") is None or r.get("answer_via") in ("auto", "deadline")
                or decisions.slug(r.get("kind") or "") in asks.NEVER_AUTO or not isinstance(acts[0].get("say") or "", str)  # a hand edit
                or asks.risky_say(acts[0].get("say"))):  # never given for you
            continue
        out.append((r.get("repo"), decisions.slug(r.get("kind") or ""), acts[0]["id"], float(conf), r.get("picked") == 0))
    return out


def bar_bands(answered):
    """Per kind, how often you took the writer's recommendation, by its confidence (BAR_BANDS; the last band takes 1.0 too)."""
    out: dict[str, list[dict[str, Any]]] = {}
    for _repo, kind, _a, conf, took in answered:
        bands = out.setdefault(kind, [{"lo": lo, "hi": hi, "n": 0, "took": 0} for lo, hi in BAR_BANDS])
        b = next(b for b in bands if b["lo"] <= conf < b["hi"] or conf == b["hi"] == 1.0)
        b["n"] += 1
        b["took"] += took
    return out


def bar_evidence(m, answered):
    """What a bar of `m` says about the answers it governs: of them, those with the writer's confidence between m and the default
    (SURE), whichever is lower first, or from SURE up when they're equal, and how many of those took its recommendation."""
    import asks  # noqa: PLC0415
    lo, hi = (min(m, asks.SURE), max(m, asks.SURE)) if m != asks.SURE else (asks.SURE, 1.0)
    hits = [took for _repo, _kind, _a, conf, took in answered if lo <= conf < hi or conf == hi == 1.0]
    return {"lo": lo, "hi": hi, "n": len(hits), "took": sum(hits)}


def written_bar_report(s=None, recs=None):
    """Settings' Full send answers box: the entries asks.bar can reach, as it reads them, each with the evidence of the answers it's the
    first match for; the default's, from the answers none matches; the kinds and repos to scope to; the agreement by band per kind; and how
    many entries are ignored (malformed, or a later duplicate of a scope)."""
    import asks  # noqa: PLC0415
    s = settings() if s is None else s
    recs = decisions.load() if recs is None else recs
    listed = s["written_bar"] if isinstance(s["written_bar"], list) else []
    live, answered = _live_bars(listed), _bar_answers(recs)
    scopes = [_bar_scope(e) for e in live]
    mine: list[list[Any]] = [[] for _ in live]
    rest: list[Any] = []
    for x in answered:
        i = next((i for i, sc in enumerate(scopes) if _covers(sc, (x[0], frozenset((x[1],)), frozenset((x[2],))))), None)
        (rest if i is None else mine[i]).append(x)
    view = [{k: v for k, v in (("repo", sc[0]), ("kinds", sc[1] and sorted(sc[1])), ("answers", sc[2] and [a for a in asks.ACTING if a in sc[2]]))
             if v is not None} | {"min": float(e["min"]), "evidence": bar_evidence(e["min"], mine[i])} for i, (e, sc) in enumerate(zip(live, scopes, strict=True))]
    repos = {r.get("repo") for r in recs if r.get("acts") and isinstance(r.get("repo"), str)} | {sc[0] for sc in scopes if sc[0]}
    return {"written_bar": view, "bar_default": asks.SURE, "bar_default_evidence": bar_evidence(asks.SURE, rest), "bar_kinds": bar_kinds(),
            "bar_repos": sorted(repos), "bar_bands": bar_bands(answered), "bar_ignored": len(listed) - len(live)}


def deadline_kinds(s=None):
    """Per-kind eligibility and opt-in state for Settings → Autonomy → Defaults with a deadline."""
    cur = settings() if s is None else s
    opted = set(cur.get("deadline") or ())
    ordered = list(dict.fromkeys((*KINDS, *DEADLINE_EXTRA_KINDS, *sorted(opted))))
    return [{"kind": k, "eligible": deadline_eligible(k), "opted": deadline_eligible(k) and k in opted} for k in ordered]


def _is_open_safe(r):
    """Open check that tolerates partial/hand-edited decision dicts without KeyError."""
    return isinstance(r, dict) and r.get("answer") is None and not r.get("closed")


def _promo_scope_key(obj):
    """Extract normalized (slug(kind), repo.strip().lower()) from a dict, or None."""
    if not isinstance(obj, dict):
        return None
    k, repo = obj.get("kind"), obj.get("repo")
    pk = decisions.slug(k) if isinstance(k, str) and k else ""
    pr = repo.strip().lower() if isinstance(repo, str) and repo.strip() else ""
    return (pk, pr) if pk and pr else None


def _promo_sort_key(r, idx):
    """Exact integer nanosecond sort key (ns, idx) from answered_ns, else answered, else ts."""
    raw_ns = r.get("answered_ns")
    if isinstance(raw_ns, int) and not isinstance(raw_ns, bool):
        return (raw_ns, idx)
    ts = decisions._num(r.get("answered"))
    if ts is None:
        ts = decisions._num(r.get("ts"))
    return (round(ts * 1_000_000_000) if ts is not None else 0, idx)


def _recent_known_outcomes(recs):
    """Chronologically newest DEMOTE_WINDOW known-outcome decisions from `recs` (list of (sort_key, rec))."""
    known = [(_promo_sort_key(r, idx), r) for idx, r in enumerate(recs)
             if isinstance(r, dict) and r.get("answer") is not None
             and isinstance(r.get("outcome"), str) and r["outcome"] in decisions.KNOWN_OUTCOMES]
    return sorted(known, key=lambda x: x[0])[-DEMOTE_WINDOW:]


def _promo_blocked_scopes(valid_recs, audit_entries, now):
    """(kind, repo.lower()) pairs that already have an open promotion ping or hit the 7-day cooldown."""
    blocked: set[tuple[str, str]] = set()
    for r in valid_recs:
        if r.get("kind") != "promotion" or not (scope := _promo_scope_key(r.get("promotion"))):
            continue
        times = [t for t in (decisions._num(r.get("ts")), decisions._num(r.get("answered")), decisions._num(r.get("closed_ts"))) if t is not None]
        last_ts = max(times, default=0.0)
        if _is_open_safe(r) or now - last_ts < PROMOTE_COOLDOWN:
            blocked.add(scope)
    for e in audit_entries:
        if not isinstance(e, dict) or e.get("act") not in ("demote", "promote_defer"):
            continue
        if not (scope := _promo_scope_key(e)):
            continue
        ts = decisions._num(e.get("ts")) or 0.0
        if now - ts < PROMOTE_COOLDOWN:
            blocked.add(scope)
    return blocked


def _promo_text_risk(option_text, question):
    """Risk level of an option+question pair for promotion scoping ('low', 'medium', or 'high').
    Fails closed to 'high' when option text is missing, when HIGH_RE matches option or question,
    or when a non-low option or its question matches GONE_RE (irreversible actions undo cannot take back)."""
    q = str(question or "")
    if HIGH_RE.search(q) or not isinstance(option_text, str) or not option_text.strip():
        return "high"
    r = risk(option_text)
    if r != "low" and (GONE_RE.search(option_text) or GONE_RE.search(q)):
        return "high"
    return r


def _promo_choice_risk(r, prop):
    """Risk level of a proposal's chosen option for promotion eligibility ('low', 'medium', or 'high')."""
    choice_text = prop.get("choice")
    if not isinstance(choice_text, str) or not choice_text.strip():
        opts = r.get("options") if isinstance(r.get("options"), list) else []
        idx = prop.get("index")
        choice_text = opts[idx] if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(opts) else ""
    return _promo_text_risk(choice_text, r.get("question"))


def _promo_outcome_risk(r):
    """Risk level of a carried-out decision's actual answer for scoping outcome evidence ('low', 'medium', or 'high')."""
    return _promo_text_risk(picked(r) or r.get("answer"), r.get("question"))


def _eval_promo_group(kind, repo, group_recs, by_id, reasked, s):
    """Evaluate one (kind, repo) group per risk level (medium then low) for promotion eligibility. None if ineligible."""
    agree: dict[str, list[int]] = {"low": [0, 0], "medium": [0, 0]}
    auto_out: dict[str, list[int]] = {"low": [0, 0], "medium": [0, 0]}
    known_by_risk: dict[str, list[dict[str, Any]]] = {"low": [], "medium": []}
    for r in group_recs:
        prop = r.get("proposal") if isinstance(r.get("proposal"), dict) else None
        rid = r.get("id") if isinstance(r.get("id"), str) else None
        prob = decisions._num(prop.get("prob")) if prop else None
        bname = decisions.band(prob) if prob is not None else ("auto" if r.get("answer_via") == "auto" else None)
        verdict = (by_id.get(reasked.get(rid)) if r.get("answer_via") in ("auto", "deadline") else r) if prop else None
        if (prop and bname == "auto" and verdict is not None and verdict.get("answer") is not None
                and isinstance(prop.get("index"), int) and not isinstance(prop["index"], bool)):
            c_risk = _promo_choice_risk(r, prop)
            if c_risk in PROMOTE_RISKS:
                agree[c_risk][0] += 1
                agree[c_risk][1] += int(verdict.get("choice") == prop["index"])
        out_val = r.get("outcome")
        if isinstance(out_val, str) and out_val in decisions.KNOWN_OUTCOMES:
            o_risk = _promo_outcome_risk(r)
            if o_risk in PROMOTE_RISKS:
                known_by_risk[o_risk].append(r)
                if bname == "auto":
                    auto_out[o_risk][0] += 1
                    auto_out[o_risk][1] += int(out_val in decisions.GOOD_OUTCOMES)
    all_recent = [r for _, r in _recent_known_outcomes(group_recs)]
    if len(all_recent) >= DEMOTE_WINDOW and sum(1 for r in all_recent if r["outcome"] in decisions.GOOD_OUTCOMES) / len(all_recent) < PROMOTE_BAR:
        return None
    for promo_risk in ("medium", "low"):
        a_n, a_right = agree[promo_risk]
        if a_n < GRADUATE or a_right / a_n < PROMOTE_BAR or _promo_covers(kind, repo, promo_risk, s):
            continue
        r_known = known_by_risk[promo_risk]
        if len(r_known) < MIN_OUTCOMES:
            continue
        o_n = len(r_known)
        o_good = sum(1 for r in r_known if r["outcome"] in decisions.GOOD_OUTCOMES)
        ao_n, ao_good = auto_out[promo_risk]
        if o_good / o_n < PROMOTE_BAR or (ao_n >= MIN_OUTCOMES and ao_good / ao_n < PROMOTE_BAR):
            continue
        r_recent = [r for _, r in _recent_known_outcomes(r_known)]
        if sum(1 for r in r_recent if r["outcome"] in decisions.GOOD_OUTCOMES) / len(r_recent) < PROMOTE_BAR:
            continue
        return {
            "kind": kind, "repo": repo, "risk": promo_risk,
            "agree_n": a_n, "agree_right": a_right, "agree_rate": round(a_right / a_n, 3),
            "outcome_n": o_n, "outcome_good": o_good, "outcome_rate": round(o_good / o_n, 3),
        }
    return None


def promotion_candidates(recs=None, s=None, now=None):
    """Eligible (kind, repo) promotion cases with both high agreement and high +24 h outcome evidence, respecting weekly cooldown."""
    recs = decisions.load() if recs is None else recs
    s = settings() if s is None else s
    now_ts = time.time() if now is None else float(now)
    never = set(_clean_never_promote(s.get("never_promote")))
    audit_entries = audit_log()
    reasked = {e["record"]: e.get("reasked_record") for e in audit_entries
               if isinstance(e, dict) and e.get("undone") and isinstance(e.get("record"), str)
               and isinstance(e.get("reasked_record"), str | type(None))}
    valid_recs = [r for r in recs if isinstance(r, dict)]
    blocked = _promo_blocked_scopes(valid_recs, audit_entries, now_ts)
    by_id = {r["id"]: r for r in valid_recs if isinstance(r.get("id"), str) and r["id"]}
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    display_repo: dict[tuple[str, str], str] = {}
    for r in valid_recs:
        kind = r.get("kind")
        repo = r.get("repo")
        if (r.get("answer") is None or not isinstance(kind, str) or kind not in KINDS or kind in GATES
                or kind in never or not isinstance(repo, str) or not repo.strip()):
            continue
        key = (kind, repo.strip().lower())
        groups.setdefault(key, []).append(r)
        display_repo[key] = repo.strip()
    out: list[dict[str, Any]] = []
    for key, group_recs in sorted(groups.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        if key in blocked:
            continue
        if cand := _eval_promo_group(key[0], display_repo[key], group_recs, by_id, reasked, s):
            out.append(cand)
    return out


def promotion_text(cand):
    """Desk item text and options for a weekly promotion case."""
    label = KIND_LABELS.get(cand["kind"], cand["kind"])
    return (
        f"{cand['repo']}: I matched you {cand['agree_right']} of {cand['agree_n']} times on {label} "
        f"({cand['kind']}, {cand['risk']} risk), and {cand['outcome_good']} of {cand['outcome_n']} advanced or merged. "
        f"Let me take these, with a daily list?\n"
        f"Options: Approve ({cand['risk']} risk) | Not yet | Never for this kind"
    )


def demotion_text(kind, repo, risk_, good, n):
    """Desk round notice when Chief demotes a promoted kind after its last-10 outcome rate drops below the bar."""
    label = KIND_LABELS.get(kind, kind)
    return (
        f"{repo}: Demoted {label} ({kind}, {risk_} risk) back to asking you — "
        f"only {good} of the last {n} decisions advanced or merged.\n"
        f"Options: Got it | Never for this kind"
    )


def propose_promotions(recs=None, s=None, ping=None, now=None):
    """Send at most one desk item per eligible kind x repo (weekly cooldown), serialized under promotions_lock."""
    with promotions_lock():
        cands = promotion_candidates(recs=recs, s=s, now=now)
        if not cands:
            return []
        if ping is None:
            import greenlight  # noqa: PLC0415 - lazy import: greenlight reads config on load
            ping = greenlight.ping
        sent: list[dict[str, Any]] = []
        for c in cands:
            meta = {"promotion": {k: c[k] for k in ("kind", "repo", "risk", "agree_n", "agree_right", "outcome_n", "outcome_good")}}
            res = ping(promotion_text(c), key=f"@promote:{c['kind']}:{c['repo']}", ws=(), kind="promotion",
                       ask=True, dedupe=False, meta=meta, infer_ws=False)
            if res:
                sent.append(c | ({"record": res["asked"]} if isinstance(res, dict) and res.get("asked") else {}))
        return sent


def _settings_for_promo_edit(field):
    """autonomy.json as written, keeping every key; ValueError when unreadable or `field` isn't a list."""
    raw = _settings_for_edit()
    if not isinstance(raw.get(field, []), list):
        raise ValueError(f"autonomy.json {field} isn't a list; fix it by hand first")
    return raw


def _matches_promo_entry(e, slug, repo_l):
    return _promo_valid(e) and decisions.slug(e["kind"]) == slug and e["repo"].strip().lower() == repo_l


def approve_promotion(kind, repo, risk_, now=None, record_id=None):
    """Persist an approved (kind, repo, risk) promotion to autonomy.json under settings_lock, preserving untouched entries."""
    if phone_origin.here():
        raise ValueError(phone_origin.WHY)
    slug = decisions.slug(kind or "")
    if slug not in KINDS or slug in GATES:
        raise ValueError(f"promotion kind {kind!r} is not eligible")
    if not isinstance(repo, str) or not repo.strip():
        raise ValueError("promotion repo must be a non-empty string")
    if risk_ not in PROMOTE_RISKS:
        raise ValueError(f"promotion risk must be one of {', '.join(PROMOTE_RISKS)}")
    clean_repo, repo_l = repo.strip(), repo.strip().lower()
    now_ts = int(time.time() if now is None else now)
    entry: dict[str, Any] = {"kind": slug, "repo": clean_repo, "risk": risk_, "approved_at": now_ts}
    with settings_lock():
        raw = _settings_for_promo_edit("promotions")
        cur = [e for e in raw.get("promotions", []) if not _matches_promo_entry(e, slug, repo_l)]
        cur.append(entry)
        raw["promotions"] = cur
        if isinstance(raw.get("never_promote"), list):
            raw["never_promote"] = [k for k in raw["never_promote"] if not (isinstance(k, str) and decisions.slug(k) == slug)]
        save_settings(raw)
    audit({"act": "promote", "kind": slug, "repo": clean_repo, "risk": risk_}
          | ({"ts": now_ts} if now is not None else {}) | ({"record": record_id} if record_id else {}))
    diag.event("guard", guard="promotion", did="approved", ping_kind=slug, repo_h=diag.h(clean_repo))
    return entry


def never_promote(kind, repo=None, record_id=None, now=None):
    """Remember 'never for this kind' in autonomy.json['never_promote'] under settings_lock, preserving untouched entries."""
    if phone_origin.here():
        raise ValueError(phone_origin.WHY)
    slug = decisions.slug(kind or "")
    if slug not in KINDS or slug in GATES:
        raise ValueError(f"promotion kind {kind!r} is not eligible")
    with settings_lock():
        raw = _settings_for_promo_edit("never_promote")
        cur = list(raw.get("never_promote", []))
        if not any(isinstance(k, str) and decisions.slug(k) == slug for k in cur):
            cur.append(slug)
        raw["never_promote"] = sorted(cur) if all(isinstance(k, str) for k in cur) else cur
        save_settings(raw)
    clean_repo = repo.strip() if isinstance(repo, str) and repo.strip() else None
    audit({"act": "promote_never", "kind": slug}
          | ({"ts": int(now)} if now is not None else {}) | ({"repo": clean_repo} if clean_repo else {})
          | ({"record": record_id} if record_id else {}))
    diag.event("guard", guard="promotion", did="never", ping_kind=slug,
               **({"repo_h": diag.h(clean_repo)} if clean_repo else {}))
    return _clean_never_promote(raw["never_promote"])


def _demote_and_audit(kind, repo, good=None, n=None, now=None, notified=None):
    """Remove a promoted (kind, repo) from autonomy.json and log audit + diag. Returns (removed, audit_entry) or (None, None)."""
    slug = decisions.slug(kind or "")
    if not slug or not isinstance(repo, str) or not repo.strip():
        return None, None
    repo_l = repo.strip().lower()
    removed = None
    with settings_lock():
        raw = _settings_for_promo_edit("promotions")
        kept: list[Any] = []
        for e in raw.get("promotions", []):
            if _matches_promo_entry(e, slug, repo_l):
                if removed is None:
                    removed = {"kind": slug, "repo": e["repo"].strip(), "risk": e["risk"]}
            else:
                kept.append(e)
        if removed is None:
            return None, None
        raw["promotions"] = kept
        save_settings(raw)
    ev: dict[str, Any] = {"act": "demote", "kind": slug, "repo": removed["repo"], "risk": removed["risk"]}
    if now is not None:
        ev["ts"] = int(now)
    if notified is not None:
        ev["notified"] = bool(notified)
    good_ok = isinstance(good, int) and not isinstance(good, bool)
    n_ok = isinstance(n, int) and not isinstance(n, bool) and n > 0
    if good_ok and n_ok:
        ev |= {"outcome_good": good, "outcome_n": n, "outcome_rate": round(good / n, 3)}
    entry = audit(ev)
    diag.event("guard", guard="promotion", did="demoted", ping_kind=slug, repo_h=diag.h(removed["repo"]),
               **({"n": n} if n_ok else {}))
    return removed, entry


def demote_promotion(kind, repo, good=None, n=None, now=None):
    """Remove a promoted (kind, repo) from autonomy.json['promotions'] under settings_lock. Returns the removed entry or None."""
    return _demote_and_audit(kind, repo, good=good, n=n, now=now)[0]


def close_open_promotions(kind, exclude_id=None, resolve=None, *, recs=None):
    """Close any other open promotion desk items for `kind` (called outside decisions.book after 'never for this kind')."""
    slug = decisions.slug(kind or "")
    if not slug:
        return 0
    src = decisions.load() if recs is None else recs
    keys = [r["key"] for r in src if _is_open_safe(r) and r.get("kind") == "promotion"
            and r.get("id") != exclude_id and isinstance(r.get("promotion"), dict)
            and decisions.slug(r["promotion"].get("kind") or "") == slug and isinstance(r.get("key"), str) and r["key"]]
    if not keys:
        return 0
    if resolve is None:
        import greenlight  # noqa: PLC0415
        resolve = greenlight.resolve
    for k in dict.fromkeys(keys):
        resolve(k, f"never promote {slug}")
    return len(keys)


def promotion_never_kind(rec_kind, meta, choice_idx):
    """Slugged kind to close open siblings for when `choice_idx` is 'Never for this kind', else None."""
    if not isinstance(meta, dict) or not isinstance(meta.get("kind"), str):
        return None
    if (rec_kind == "promotion" and choice_idx == 2) or (rec_kind == "demotion" and choice_idx == 1):
        return decisions.slug(meta["kind"]) or None
    return None


def promotion_said(rec_kind, meta, choice_idx):
    """Confirmation text for a promotion or demotion option pick, or None if not a handled option."""
    if not isinstance(meta, dict):
        return None
    kind, repo, risk_ = meta.get("kind"), meta.get("repo"), meta.get("risk")
    slug = decisions.slug(kind) if isinstance(kind, str) and kind else ""
    if slug not in KINDS or slug in GATES or not isinstance(repo, str) or not repo.strip():
        return None
    clean_repo = repo.strip()
    if rec_kind == "promotion":
        if choice_idx == 0 and risk_ in PROMOTE_RISKS:
            return f"Approved: Chief will handle {slug} ({risk_} risk) in {clean_repo}."
        if choice_idx == 1:
            return f"Noted: keeping {slug} in {clean_repo} manual for now."
        if choice_idx == 2:
            return f"Remembered: won't propose {slug} promotions again."
    elif rec_kind == "demotion":
        if choice_idx == 0:
            return f"Noted: {slug} in {clean_repo} stays manual."
        if choice_idx == 1:
            return f"Remembered: won't propose {slug} promotions again."
    return None


def apply_promotion_choice(meta, choice_idx, *, rec_kind="promotion", record_id=None, now=None):
    """Apply a user's option pick on a promotion or demotion desk item. Returns (said, close_never_kind)."""
    said = promotion_said(rec_kind, meta, choice_idx)
    if said is None:
        return None, None
    kind, repo = meta["kind"], meta["repo"]
    if rec_kind == "promotion":
        if choice_idx == 0:
            approve_promotion(kind, repo, meta["risk"], now=now, record_id=record_id)
            return said, None
        if choice_idx == 1:
            risk_ = meta.get("risk")
            audit({"act": "promote_defer", "kind": decisions.slug(kind), "repo": repo.strip()}
                  | ({"risk": risk_} if risk_ in PROMOTE_RISKS else {})
                  | ({"ts": int(now)} if now is not None else {}) | ({"record": record_id} if record_id else {}))
            return said, None
        never_promote(kind, repo=repo, record_id=record_id, now=now)
        return said, decisions.slug(kind)
    if choice_idx == 1:
        never_promote(kind, repo=repo, record_id=record_id, now=now)
        return said, decisions.slug(kind)
    return said, None


def apply_promotion_answers(resolve=None, now=None):
    """Idempotently apply any answered promotion/demotion records not yet marked did='done', one transaction per record."""
    now_ts = int(time.time() if now is None else now)
    pending = [(idx, r) for idx, r in enumerate(decisions.load())
               if isinstance(r, dict) and isinstance(r.get("id"), str) and r["id"]
               and r.get("kind") in ("promotion", "demotion") and r.get("answer") is not None and not r.get("did")
               and not r.get("closed")]
    pending.sort(key=lambda pair: _promo_sort_key(pair[1], pair[0]))
    pending_ids = [r["id"] for _, r in pending]
    applied: list[str] = []
    for rid in pending_ids:
        never_kind = None
        with decisions.book() as recs:
            r = next((x for x in recs if isinstance(x, dict) and x.get("id") == rid), None)
            if not r or r.get("answer") is None or r.get("did") or r.get("closed"):
                continue
            rk, c = r.get("kind"), r.get("choice")
            meta = r.get(rk) if rk in ("promotion", "demotion") else None
            if not isinstance(meta, dict) or not isinstance(c, int) or isinstance(c, bool):
                continue
            said, never_kind = apply_promotion_choice(meta, c, rec_kind=rk, record_id=rid, now=now_ts)
            if said is None:
                continue
            r["did"], r["did_at"] = "done", now_ts
            applied.append(said)
        if never_kind:
            close_open_promotions(never_kind, exclude_id=rid, resolve=resolve)
    return applied


def _valid_unnotified_demote(ev):
    """Whether an audit entry is a well-formed unnotified demotion safe to retry."""
    return (isinstance(ev, dict) and ev.get("act") == "demote" and ev.get("notified") is False
            and isinstance(ev.get("id"), str) and bool(ev["id"]) and _promo_scope_key(ev) is not None)


def _send_demotion_notice(ev, ping, *, existing_keys=None):
    """Deliver a demotion notice for audit entry `ev` and mark `notified=True` on success. Returns info dict or None."""
    kind, repo = decisions.slug(ev["kind"]), ev["repo"].strip()
    risk_ = ev["risk"] if ev.get("risk") in PROMOTE_RISKS else "low"
    raw_good, raw_n = decisions._num(ev.get("outcome_good")), decisions._num(ev.get("outcome_n"))
    good = int(raw_good) if raw_good is not None and raw_good >= 0 else 0
    n = int(raw_n) if raw_n is not None and raw_n >= 1 else DEMOTE_WINDOW
    ts = int(decisions._num(ev.get("ts")) or time.time())
    key = f"@demote:{kind}:{repo}:{ts}"
    info: dict[str, Any] = {"kind": kind, "repo": repo, "risk": risk_, "outcome_good": good, "outcome_n": n,
                            "outcome_rate": round(good / n, 3)}
    if existing_keys is not None and key in existing_keys:
        amend_audit(ev["id"], notified=True)
        return info
    if ping is None:
        import greenlight  # noqa: PLC0415
        ping = greenlight.ping
    meta = {"demotion": {"kind": kind, "repo": repo, "risk": risk_, "outcome_good": good, "outcome_n": n}}
    res = ping(demotion_text(kind, repo, risk_, good, n), key=key,
               ws=(), kind="demotion", ask=True, dedupe=False, meta=meta, infer_ws=False)
    if not res:
        return None
    rec_id = res.get("asked") if isinstance(res, dict) else None
    amend_audit(ev["id"], notified=True, **({"record": rec_id} if rec_id else {}))
    if rec_id:
        info["record"] = rec_id
    return info


def check_demotions(recs=None, s=None, ping=None, now=None):
    """Demote any promoted (kind, repo) whose last DEMOTE_WINDOW known outcomes dropped below PROMOTE_BAR,
    requiring at least one post-approval outcome when approved_at is set, and retrying unnotified demotions."""
    with promotions_lock():
        cur_recs = decisions.load() if recs is None else recs
        valid_recs = [r for r in cur_recs if isinstance(r, dict)]
        existing_keys = {r["key"] for r in valid_recs if r.get("kind") == "demotion" and isinstance(r.get("key"), str)}
        demoted: list[dict[str, Any]] = [
            sent for ev in audit_log() if _valid_unnotified_demote(ev)
            and (sent := _send_demotion_notice(ev, ping, existing_keys=existing_keys)) is not None
        ]
        cur_s = settings() if s is None else s
        promos = _live_promotions(cur_s.get("promotions"))
        if not promos:
            return demoted
        now_ts = int(time.time() if now is None else now)
        for entry in promos:
            kind, repo, max_rank = entry["kind"], entry["repo"], _RISK_RANK[entry["risk"]]
            repo_l = repo.lower()
            matched = [r for r in valid_recs if r.get("kind") == kind and isinstance(r.get("repo"), str)
                       and r["repo"].strip().lower() == repo_l
                       and _RISK_RANK.get(_promo_outcome_risk(r), 99) <= max_rank]
            window = _recent_known_outcomes(matched)
            if len(window) < DEMOTE_WINDOW:
                continue
            approved_at = entry.get("approved_at")
            if isinstance(approved_at, int) and not any(key[0] >= approved_at * 1_000_000_000 for key, _ in window):
                continue
            good = sum(1 for _, r in window if r["outcome"] in decisions.GOOD_OUTCOMES)
            if good / len(window) >= PROMOTE_BAR:
                continue
            removed, ev = _demote_and_audit(kind, repo, good=good, n=len(window), now=now_ts, notified=False)
            if removed and ev and (sent := _send_demotion_notice(ev, ping)) is not None:
                demoted.append(sent)
        return demoted


def run_promotions(ping=None, resolve=None, now=None):
    """Run one promotions cycle: apply pending answers, close orphaned never-promote items, check demotions, propose cases."""
    applied = apply_promotion_answers(resolve=resolve, now=now)
    never = settings().get("never_promote") or ()
    if never:
        snap = decisions.load()
        for kind in never:
            close_open_promotions(kind, resolve=resolve, recs=snap)
    demoted = check_demotions(ping=ping, now=now)
    proposed = propose_promotions(ping=ping, now=now)
    return {"applied": applied, "demoted": demoted, "proposed": proposed}


def report(s=None):
    s = settings() if s is None else s
    cal = calibrate()
    recent = [e for e in audit_log() if e.get("act") in ("auto", "deadline") and not e.get("cancelled")][-20:]
    delivery = [{"kind": k, "policy": delivery_policy(k), "default": DELIVERY_DEFAULTS.get(k, DELIVERY_DEFAULT)}
                for k in delivery_kinds()]
    return {"auto": s["auto"], "deadline": s["deadline"], "deadline_kinds": deadline_kinds(s),
            "round_times": round_times(s), "round_tz": s.get("round_tz") or "",
            "gate": s["gate"], "loop_limit": s["loop_limit"],
            "promotions": s["promotions"], "never_promote": s["never_promote"],
            "promotion_candidates": promotion_candidates(s=s),
            "kinds": [{"kind": k, "eligible": k not in GATES, "opted": k in s["auto"] and k not in GATES,
                       **{f: cal.get(k, {}).get(f) for f in ("n", "right", "acc", "outcome_n", "outcome_rate")},
                       "bands": cal.get(k, {}).get("bands"),
                       "outcome_bands": cal.get(k, {}).get("outcome_bands")} for k in KINDS],
            "candidates": candidates(cal, s), "recent": recent[::-1], "delivery": delivery} | written_bar_report(s)


def _parse_loop_limit(lim_opt):
    if lim_opt is None:
        return None
    try:
        lim = int(lim_opt)
    except ValueError:
        lim = -1
    if not 0 <= lim <= LOOP_MAX:
        sys.exit(f"autonomy.py set --loop-limit: expected an integer from 0 to {LOOP_MAX}")
    return lim


def _parse_deadline_updates(updates):
    """Validate repeatable `--deadline <kind> on|off` updates; rejects excluded or unknown kinds on 'on'."""
    out: list[tuple[str, str]] = []
    known: set[str] | None = None
    for kind, on in updates:
        slug = decisions.slug(kind or "")
        if not slug or on not in ("on", "off"):
            sys.exit("autonomy.py set --deadline: <kind> on|off")
        if on == "on":
            if not deadline_eligible(slug):
                sys.exit(f"autonomy.py set --deadline: {slug!r} cannot be opted in (gates, deletes, stops, resets, merges and NEVER_AUTO are excluded)")
            if known is None:
                known = set(KINDS) | set(DELIVERY_KINDS) | set(bar_kinds())
            if slug not in known:
                sys.exit(f"autonomy.py set --deadline: unknown kind {slug!r}")
        out.append((slug, on))
    return out


def _parse_round_opts(times_opt, tz_opt):
    """Validate optional --round-times and --tz flags."""
    times_val: list[str] | None = None
    if times_opt is not None:
        if times_opt is True:
            sys.exit("autonomy.py set --round-times: expected comma-separated HH:MM or 'off'")
        try:
            times_val = parse_round_times(times_opt, strict=True)
        except ValueError as e:
            sys.exit(f"autonomy.py set --round-times: {e}")
    tz_val: str | None = None
    if tz_opt is not None:
        if tz_opt is True:
            sys.exit("autonomy.py set --tz: expected an IANA timezone name or 'local'")
        tz_s = str(tz_opt).strip()
        if tz_s.lower() in ("", "local"):
            tz_val = ""
        else:
            try:
                ZoneInfo(tz_s)
            except (ZoneInfoNotFoundError, ValueError):
                sys.exit(f"autonomy.py set --tz: unknown timezone {tz_s!r}")
            tz_val = tz_s
    return times_val, tz_val


def _apply_settings_updates(auto_updates, deadline_updates, times_val, tz_val, gate_val, lim_val):
    with settings_lock():
        try:
            raw = _settings_for_edit()
        except ValueError as e:
            sys.exit(f"autonomy.py set: {e}")
        cur = settings()
        s = {k: v for k, v in (raw | cur).items() if k != "loop_limit"}
        if _valid_limit(raw.get("loop_limit")) is not None:  # keep only a valid explicit override
            s["loop_limit"] = cur["loop_limit"]
        for kind, on in auto_updates:
            s["auto"] = sorted(set(s["auto"]) | {kind}) if on == "on" else [k for k in s["auto"] if k != kind]
        for kind, on in deadline_updates:
            s["deadline"] = sorted(set(s["deadline"]) | {kind}) if on == "on" else [k for k in s["deadline"] if k != kind]
        if times_val is not None:
            s["round_times"] = times_val
        if tz_val is not None:
            s["round_tz"] = tz_val
        if gate_val is not None:
            s["gate"] = gate_val
        if lim_val is not None:
            s["loop_limit"] = lim_val
        save_settings(s)
        return dict(settings())  # under the lock: a concurrent `set` can't swap in its values


def _cmd_set(opt):
    phone_origin.refuse()
    auto_updates = opt("--auto") or []
    deadline_updates = _parse_deadline_updates(opt("--deadline") or [])
    times_val, tz_val = _parse_round_opts(opt("--round-times"), opt("--tz"))
    gate_opt = opt("--gate")
    delivery_updates = opt("--delivery") or []
    for kind, on in auto_updates:
        if kind not in KINDS or kind in GATES or on not in ("on", "off"):
            sys.exit(f"autonomy.py set --auto: one of {', '.join(k for k in KINDS if k not in GATES)}, then on|off")
    gate_val = max(0.0, min(1.0, float(gate_opt))) if gate_opt is not None else None
    lim_val = _parse_loop_limit(opt("--loop-limit"))
    if delivery_updates:
        try:
            _validate_delivery(delivery_updates)
        except ValueError as e:
            sys.exit(f"autonomy.py set --delivery: {e}")
    bar_opt = opt("--written-bar")
    if bar_opt is not None and (stray := [f for f in opt("--given") or () if f not in SET_FLAGS] + list(opt("--pos") or ())):
        sys.exit(f"autonomy.py set --written-bar: {' '.join(stray)}: not an option of set (scope it with --repo, --kinds, --answers)")
    if bar_opt is None and any(opt(f) is not None for f in ("--repo", "--kinds", "--answers")):
        sys.exit("autonomy.py set: --repo, --kinds and --answers scope a --written-bar")
    if bar_opt is not None:
        split = {f: [x.strip() for x in opt(f).split(",")] if isinstance(opt(f), str) else opt(f) for f in ("--kinds", "--answers")}
        if bar_opt is True or any(v is True for v in (opt("--repo"), *split.values())):
            sys.exit("autonomy.py set --written-bar <0.5-1.0|off> [--repo OWNER/REPO] [--kinds k1,k2] [--answers tell,fix,verify]")
        try:
            set_written_bar(bar_opt, opt("--repo"), split["--kinds"], split["--answers"])
        except ValueError as e:
            sys.exit(f"autonomy.py set --written-bar: {e}")
    if auto_updates or deadline_updates or times_val is not None or tz_val is not None or gate_val is not None or lim_val is not None:
        out = _apply_settings_updates(auto_updates, deadline_updates, times_val, tz_val, gate_val, lim_val)
    else:
        out = dict(settings())
    if delivery_updates:
        try:
            out["delivery"] = set_delivery(delivery_updates)
        except (OSError, ValueError) as e:
            sys.exit(f"autonomy.py set --delivery: {e}")
    print(json.dumps(out))


def _cmd_promotions(opt):
    if opt("--run"):
        res = run_promotions()
        if opt("--json"):
            return print(json.dumps(res, indent=1))
        for s_line in res["applied"]:
            print(f"applied: {s_line}")
        for d in res["demoted"]:
            print(f"demoted: {d['kind']} in {d['repo']} ({d['outcome_good']}/{d['outcome_n']} ok)")
        for c in res["proposed"]:
            print(f"proposed: {c['kind']} in {c['repo']} ({c['risk']} risk, {c['agree_right']}/{c['agree_n']} agree, {c['outcome_good']}/{c['outcome_n']} ok)")
        return None
    cur = settings()
    data = {"promotions": cur["promotions"], "never_promote": cur["never_promote"], "candidates": promotion_candidates(s=cur)}
    if opt("--json"):
        return print(json.dumps(data, indent=1))
    for p in data["promotions"]:
        print(f"promoted: {p['kind']} in {p['repo']} ({p['risk']} risk)")
    if data["never_promote"]:
        print(f"never promote: {', '.join(data['never_promote'])}")
    for c in data["candidates"]:
        print(f"candidate: {c['kind']} in {c['repo']} ({c['risk']} risk) — {c['agree_right']}/{c['agree_n']} agree, {c['outcome_good']}/{c['outcome_n']} ok")
    return None


def _format_audit_what(e):
    act_name = e.get("act")
    if act_name == "auto":
        return f"auto {e['kind']}: {e['choice']} (P {e['prob']}){' UNDONE' if e.get('undone') else ''}"
    if act_name == "deadline":
        return f"deadline {e['kind']}: {e['choice']}{' UNDONE' if e.get('undone') else ''}"
    if act_name == "promote":
        return f"promoted {e.get('kind')} in {e.get('repo')} ({e.get('risk')} risk)"
    if act_name == "promote_defer":
        return f"deferred promotion {e.get('kind')} in {e.get('repo')}"
    if act_name == "promote_never":
        return f"never promote {e.get('kind')}"
    if act_name == "demote":
        stats = f" ({e['outcome_good']}/{e['outcome_n']} ok)" if e.get("outcome_good") is not None and e.get("outcome_n") is not None else ""
        return f"demoted {e.get('kind')} in {e.get('repo')}{stats}"
    if e.get("why") == "loop":
        return f"held {e.get('kind')}: loop ({e.get('count')} >= {e.get('limit')} on {e.get('step') or '?'})"
    return f"held {e.get('kind')}: score {e.get('score')} < {e.get('threshold')}"


_ONE_ARG_FLAGS = frozenset({"--kind", "--gate", "--key"})
_OPT_ARG_FLAGS = frozenset({"--written-bar", "--repo", "--kinds", "--answers", "--round-times", "--tz"})
_TWO_ARG_FLAGS = frozenset({"--auto", "--deadline", "--delivery"})
_CMD_VALUE_FLAGS: dict[str, frozenset[str]] = {
    "propose": frozenset({"--kind"}),
    "gate": frozenset({"--kind"}),
    "set": frozenset(SET_FLAGS),
}


def _parse_cli(argv: list[str]) -> tuple[dict[str, Any], list[str], list[tuple[str, tuple[Any, ...]]]]:
    flags: dict[str, Any] = {}
    pos: list[str] = []
    consumed: list[tuple[str, tuple[Any, ...]]] = []
    it = iter(argv)
    for x in it:
        if x == "--loop-limit":
            val: Any = next(it, "")
            flags[x] = val
            consumed.append((x, (val,)))
        elif x in _ONE_ARG_FLAGS:
            val = next(it, None)
            flags[x] = val
            consumed.append((x, (val,)))
        elif x in _OPT_ARG_FLAGS:
            val = next(it, True)  # True: given with no value, a usage error rather than "any"
            flags[x] = val
            consumed.append((x, (val,)))
        elif x in _TWO_ARG_FLAGS:  # repeatable two-arg flags
            pair = (next(it, None), next(it, None))
            flags.setdefault(x, []).append(pair)
            consumed.append((x, pair))
        elif x.startswith("--"):
            flags[x] = True
        else:
            pos.append(x)
    return flags, pos, consumed


def _wants_help(argv: list[str]) -> bool:
    if not argv:
        return False
    flags, pos, consumed = _parse_cli(argv)
    if "--help" in flags:
        return True
    cmd, rest = (pos[0], pos[1:]) if pos else ("settings", [])
    if cmd == "-h":
        return True
    accepted = _CMD_VALUE_FLAGS.get(cmd, frozenset())
    if any(tok in ("-h", "--help") for flag, vals in consumed if flag not in accepted for tok in vals):
        return True
    if cmd in ("propose", "gate"):
        return rest == ["-h"]
    return "-h" in rest


def _cmd_calibrate(opt):
    cal = calibrate()
    if opt("--json"):
        print(json.dumps({"kinds": cal, "candidates": candidates(cal)}, indent=1))
        return
    for line in decisions.format_calibrate(cal):
        print(line)
    for c in candidates(cal):
        print(f"graduate? {c['kind']}: {c['right']} of {c['n']} tier-1 proposals right; `autonomy.py set --auto {c['kind']} on`")


def _cmd_log(opt):
    log = audit_log()
    if opt("--json"):
        print(json.dumps(log, indent=1))
        return
    for e in log:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(e["ts"]))
        print(f"{when}  {e['id']}  {_format_audit_what(e)}  {' '.join(str(e.get('text', '')).split())[:70]}")


def _cmd_settings(opt):
    r = report()
    if opt("--json"):
        print(json.dumps(r))
        return
    print(f"auto answers: {', '.join(r['auto']) or 'none'}   deadline defaults: {', '.join(r['deadline']) or 'none'}   "
          f"ping gate: {r['gate']}   loop limit: {r['loop_limit']}")
    for k in r["kinds"]:
        print(f"  {k['kind']:18} {'on ' if k['opted'] else 'off'}  {k['right'] or 0}/{k['n'] or 0} proposals right")
    print("ping delivery:")
    for d in r["delivery"]:
        print(f"  {d['kind']:18} {d['policy']}")


def main():
    a = sys.argv[1:]
    if _wants_help(a):
        print((__doc__ or "").strip())
        return
    flags, pos, _ = _parse_cli(a)
    cmd, pos = (pos[0], pos[1:]) if pos else ("settings", [])
    flags |= {"--given": [x for x in a if x.startswith("--")], "--pos": pos}  # set --written-bar refuses what it doesn't take
    opt, rest = flags.get, " ".join(pos)
    if cmd == "propose":
        print(json.dumps(propose(opt("--kind"), rest)))
    elif cmd == "gate":
        g = gate(opt("--kind"), rest)
        print(json.dumps(g))
        sys.exit(0 if g["ok"] else 1)
    elif cmd == "calibrate":
        _cmd_calibrate(opt)
    elif cmd == "set":
        _cmd_set(opt)
    elif cmd == "undo":
        if not pos:
            sys.exit("autonomy.py undo <audit id>")
        print(json.dumps(undo(pos[0])))
    elif cmd == "promotions":
        _cmd_promotions(opt)
    elif cmd == "log":
        _cmd_log(opt)
    else:  # settings
        _cmd_settings(opt)


decisions.register_hooks(
    promotion_said=lambda *a, **kw: promotion_said(*a, **kw),
    promotion_never_kind=lambda *a, **kw: promotion_never_kind(*a, **kw),
    apply_promotion_choice=lambda *a, **kw: apply_promotion_choice(*a, **kw),
    close_open_promotions=lambda *a, **kw: close_open_promotions(*a, **kw),
    record_autonomy_outcomes=lambda *a, **kw: record_outcomes(*a, **kw),
)

if __name__ == "__main__":
    if not _wants_help(sys.argv[1:]):
        diag.check_state()
    main()
