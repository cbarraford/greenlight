#!/usr/bin/env python3
"""Confidence-gated autonomy: how sure greenlight is of the answer to a question, from what you answered before,
and what it does about it. Also the anti-slop gate on the questions nobody asked for (idle check-ins, the watch).

A question of a known kind (KINDS) gets a proposal before it's pinged:

    P = how likely you'd pick its top option: past answers to the same kind (decisions.jsonl) plus the
        system-one model's pick (decide.choice, given those answers and memory/MEMORY.md as context),
        capped by how often proposals like it turned out right (calibrate)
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
    autonomy.py set [--auto K on|off]... [--gate 0.35] [--delivery K banner|desk|board]...
    autonomy.py undo <audit id>         # ask again after an auto answer; does not reverse an action
    autonomy.py log [--json]            # autonomy.jsonl: auto answers, held pings, undos

State in $GREENLIGHT_HOME: autonomy.json (settings), autonomy.jsonl (audit). Stdlib only; never imports greenlight.py
at load (undo does, lazily, to ask again). scripts/decide.py (system one) is optional: without it, or when it fails,
proposals rest on past answers alone.
"""
import contextlib
import fcntl
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decisions  # noqa: E402
import diag  # noqa: E402
from _gl import state_io  # noqa: E402

decide: Any
try:
    import decide  # system one: decide.choice / decide.score; optional here
except ImportError:
    decide = None

STATE = decisions.STATE
ROOT = Path(__file__).resolve().parent.parent
MEMORY = ROOT / "memory" / "MEMORY.md"
KINDS = ("delete-workspace", "keep-draft", "merge-held", "milestone", "agent-stuck", "signoff")
GATES = ("signoff", "merge-held")  # the lifecycle's human gates: never answered for you, whatever the history says
PROACTIVE = ("check-in", "watch")  # questions greenlight raises on its own, gated by gate()
DELIVERY_MODES = ("banner", "desk", "board")
DELIVERY_DEFAULT = "banner"
DELIVERY_DEFAULTS: dict[str, str] = {
    "review-verdict": "desk",
    "merge-held": "desk",
    "goal": "desk",
    "audit-blocked": "desk",
    "delete-workspace": "desk",
    "cleanup": "desk",
    "agent-waiting": "desk",
}
DELIVERY_KINDS = tuple(dict.fromkeys((*DELIVERY_DEFAULTS, *KINDS, *PROACTIVE)))
T1, T2 = decisions.T1, decisions.T2
MODEL_WEIGHT = 4      # the model's pick counts as this many past answers
MIN_BAND = 5          # proposals in a tier before its measured accuracy caps P
GRADUATE = 10         # tier-1-strength proposals, right >= T1 of the time, before a kind is suggested for opt-in
HALF_LIFE = 14 * 86400  # the gate forgets a dismissal (and an answer) by half every two weeks
STALE = 24 * 3600     # a proactive question left unanswered this long was ignored
LOOP_WINDOW = 24 * 3600  # window for counting repeated stucks on the same workspace + step
DEFAULTS = {"auto": [], "gate": 0.35, "loop_limit": 2}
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
HIGH_RE = re.compile(r"\b(?:merge[sd]?|deploy(?:ed)?|sign(?:ed)?[ -]?off|approve[sd]?|release[sd]?|publish(?:ed)?|force|ship)\b", re.I)
GONE_RE = re.compile(r"\b(?:delete[sd]?|remove[sd]?|close[sd]?|discard(?:ed)?|drop(?:ped)?|kill(?:ed)?|abandon(?:ed)?|wipe[sd]?|reset|stop)\b", re.I)
LOOP_NON_DISPATCH_RE = re.compile(r"^(?:leave|park|stop|skip|wait|hold|keep|no|cancel|abort)\b", re.I)


def risk(option):
    """low (inert), medium (needs confirmation), or high (a human gate)."""
    if HIGH_RE.search(option):
        return "high"
    if GONE_RE.search(option):
        return "medium"
    return "low" if NOOP_RE.fullmatch(option) else "medium"


def _valid_limit(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _config_loop_limit():
    try:
        cfg = json.loads((STATE / "config.json").read_text())
    except (OSError, ValueError):
        return None
    aut = cfg.get("autonomy") if isinstance(cfg, dict) else None
    return _valid_limit(aut.get("loop_limit")) if isinstance(aut, dict) else None


def _raw_settings():
    try:
        s = json.loads((STATE / "autonomy.json").read_text())
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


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
        else:
            out[k] = v
    return out


def loop_limit(s=None):
    """Configured re-stuck threshold for the loop breaker (0 disables it)."""
    cur = settings() if s is None else s
    lim = _valid_limit(cur.get("loop_limit")) if isinstance(cur, dict) else None
    return DEFAULTS["loop_limit"] if lim is None else lim


def save_settings(s):
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = STATE / f"autonomy.json.{os.getpid()}.{time.time_ns()}.tmp"
    tmp.write_text(json.dumps(s, indent=1))
    os.replace(tmp, STATE / "autonomy.json")


def delivery_overrides(cfg=None, *, state=None):
    """Normalized {kind: policy} overrides from config.json's `delivery` map (or `cfg` when given)."""
    src = state_io.read_json((state or STATE) / "config.json", {}) if cfg is None else cfg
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
    base = state or STATE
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
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "autonomy-settings.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextlib.contextmanager
def audit_lock():
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "autonomy.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def audit(ev):
    STATE.mkdir(parents=True, exist_ok=True)
    ev = {"id": f"{time.time_ns():x}-{os.getpid():x}", "ts": int(time.time())} | ev
    with audit_lock():
        with (STATE / "autonomy.jsonl").open("a") as fh:
            fh.write(json.dumps(ev) + "\n")
    return ev


def audit_log():
    f = STATE / "autonomy.jsonl"
    if not f.exists():
        return []
    out = []
    for line in f.read_text().splitlines():
        if line.strip():
            with contextlib.suppress(ValueError):
                out.append(json.loads(line))
    return out


def amend_audit(aid, **changes):
    with audit_lock():
        log = audit_log()
        e = next(x for x in log if x.get("id") == aid)
        e.update(changes)
        tmp = STATE / "autonomy.jsonl.tmp"
        tmp.write_text("".join(json.dumps(x) + "\n" for x in log))
        os.replace(tmp, STATE / "autonomy.jsonl")
        return e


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
    """Answered by the user (not by autonomy, not dismissed)."""
    return r.get("answer") is not None and r.get("answer_via") != "auto"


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
    out = []
    for kind in KINDS:
        if kind in GATES:
            continue
        b = cal.get(kind, {}).get("bands", {}).get("auto", {})
        if kind not in s["auto"] and b.get("n", 0) >= GRADUATE and b["acc"] >= T1:
            out.append({"kind": kind, "n": b["n"], "right": b["right"], "acc": b["acc"]})
    return out


def _resolve_row(ws=(), text=""):
    """Single scan row matching `ws` (ids or names) or inferred from `text`, else None."""
    scanned = decisions.rows()
    by = {r["id"]: r for r in scanned if r.get("id")} | {r["name"]: r for r in scanned if r.get("name")}
    ws_list = [ws] if isinstance(ws, str) else list(ws or ())
    hit = [by[n] for n in ws_list if n in by]
    if not hit and text:
        hit = [r for r in scanned if r.get("name") and len(r["name"]) > 3
               and re.search(rf"(?<![\w/.-]){re.escape(r['name'])}(?![\w/-])", text)]
    uniq = list({r.get("id") or r.get("name"): r for r in hit}.values())
    return uniq[0] if len(uniq) == 1 else None


def _same_ws(r, wid, ws_name):
    r_wid, r_ws = r.get("worktree_id"), r.get("workspace")
    if wid and r_wid:
        return r_wid == wid
    return bool((wid and r_ws == wid) or (ws_name and r_ws == ws_name))


def _is_dispatch_answer(r):
    """Whether an auto-answered record dispatched work (not undone, not 'leave it' / 'park it')."""
    if r.get("did") == "undone":
        return False
    if r.get("acts"):
        p, acts = r.get("picked"), r.get("acts")
        if isinstance(p, int) and 0 <= p < len(acts):
            aid = acts[p].get("id")
            if aid in ("tell", "fix", "verify", "fresh"):
                return True
            if aid != "o0":
                return False
    return not LOOP_NON_DISPATCH_RE.match(norm(r.get("answer") or ""))


def _last_loop_reset(recs, wid, ws_name, step, cutoff):
    """Newest valid human answer to a loop-breaker ask for this workspace + step within the window, else 0."""
    latest = 0
    for r in recs:
        if not r.get("loop_breaker") or not human(r) or r.get("did") in ("failed", "stale", "late"):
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


def _count_auto_loops(recs, wid, ws_name, step, cutoff, reset_ts=0):
    """Prior auto-answered agent-stuck dispatch records for the same workspace + step within the loop window."""
    n = 0
    for r in recs:
        if r.get("answer_via") != "auto" or r.get("kind") != "agent-stuck":
            continue
        ts = r.get("answered") or r.get("ts") or 0
        if ts < cutoff or (reset_ts and ts <= reset_ts) or not _same_ws(r, wid, ws_name):
            continue
        r_step = r.get("step") or ""
        if (step and r_step != step) or (not step and r_step):
            continue
        if _is_dispatch_answer(r):
            n += 1
    return n


def _count_card_restucks(card_key, wid, step, cutoff, row=None, card=None, reset_ts=0):
    """Re-stucks on `step` within the window from ws_state dispatches (an in-window initial dispatch isn't a re-stuck)."""
    import ws_state  # noqa: PLC0415
    if card is None:
        if not card_key or not ws_state.path(card_key).exists():
            return 0
        card = ws_state.load(card_key)
    if wid and card.get("id") and card["id"] != wid:
        return 0
    dispatches = card.get("dispatches") or []
    in_window = prior = 0
    for d in dispatches:
        if not isinstance(d, dict) or d.get("pending") or d.get("step") != step:
            continue
        if d.get("agent") in ("launch interrupted", "launch pending"):
            continue
        if d.get("quota") or (row and ws_state.died_on_quota(d, row, dispatches)):
            continue
        if row and ws_state.moved_on(d, row, dispatches):
            continue
        ts = d.get("ts") or 0
        if reset_ts and ts <= reset_ts:
            continue
        if ts >= cutoff:
            in_window += 1
        else:
            prior += 1
    return in_window if prior else max(0, in_window - 1)


def loop_state(kind, *, ws=(), text="", step=None, recs=None, s=None, now=None, row=None, card=None):
    """Loop-breaker info when the same workspace + step re-stuck >= loop_limit times in 24h after a dispatch, else None."""
    lim = loop_limit(s)
    if lim <= 0 or decisions.slug(kind or "") != "agent-stuck":
        return None
    ws_list = [ws] if isinstance(ws, str) else list(ws or ())
    row = _resolve_row(ws_list, text) if row is None else row
    wid = (row or {}).get("id") or (ws_list[0] if len(ws_list) == 1 else "")
    ws_name = (row or {}).get("name") or (ws_list[0] if len(ws_list) == 1 else "")
    card_key = (row or {}).get("card") or ws_name
    step = step if step is not None else ((row or {}).get("next") or {}).get("step") or ""
    if not (wid or ws_name):
        return None
    now = time.time() if now is None else now
    cutoff = now - LOOP_WINDOW
    recs = decisions.load() if recs is None else recs
    reset_ts = _last_loop_reset(recs, wid, ws_name, step, cutoff)
    auto_n = _count_auto_loops(recs, wid, ws_name, step, cutoff, reset_ts=reset_ts)
    card_n = (_count_card_restucks(card_key, wid, step, cutoff, row=row, card=card, reset_ts=reset_ts)
              if step and (card is not None or card_key) else 0)
    count = max(auto_n, card_n)
    if count < lim:
        return None
    return {"count": count, "limit": lim, "ws": ws_name or wid, "worktree_id": wid, "card": card_key, "step": step}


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


def propose(kind, text, recs=None, s=None, full_send=None, *, ws=None, step=None, now=None):
    """The proposal for a question of this kind (text may end in an Options line), or None when it isn't one we
    propose for (an unknown kind, no options). full_send: the full-send model (scripts/fullsend.py) when the question is
    about a workspace in full send: it makes the pick, and a sure medium-risk answer is given for you (never a gate's)."""
    question, options = decisions.split_options(text)
    kind = decisions.slug(kind or "")
    if kind not in KINDS or len(options) < 2:
        return None
    recs = decisions.load() if recs is None else recs
    s = settings() if s is None else s
    counts, n = tally(kind, options, recs)
    k = len(options)
    if kind == "agent-stuck" and (loop := loop_state(kind, ws=ws, text=question, step=step, recs=recs, s=s, now=now)):
        post = [(c + 1) / (n + k) for c in counts]
        i = max(range(k), key=lambda j: (post[j], counts[j], -j))
        msg = f"loop breaker: {loop['count']} re-stucks on {loop['step'] or 'step'} in 24h (limit {loop['limit']})"
        return {"kind": kind, "choice": options[i], "index": i, "prob": round(post[i], 3), "tier": 3, "risk": risk(options[i]),
                "provider": "history", "count": n, "agree": counts[i], "why": msg, "loop": loop}
    m = model_choice(question, options, notes(kind, question, recs), model=full_send)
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
    why = []
    cal = calibrate(recs).get(kind)
    for _ in range(2):  # a band whose proposals measured below its floor caps P at what it measured (and re-tiers)
        b = (cal or {}).get("bands", {}).get(decisions.band(p))
        floor = T1 if p >= T1 else T2 if p >= T2 else 0
        if b and b["n"] >= MIN_BAND and b["acc"] < floor:
            why.append(f"capped at {b['acc']:.2f}: {b['right']} of {b['n']} such proposals were right")
            p = b["acc"]
    r = risk(options[i])
    opted = kind in s["auto"] and kind not in GATES
    # full send answers a sure medium-risk pick too, never a gate's, and never one undo can't take back (delete, stop, reset, merge...),
    # whether the option or the question says so ("reset it onto main? yes")
    full = sure and kind != "delete-workspace" and not any(x.search(t) for x in (GONE_RE, HIGH_RE) for t in (options[i], question))
    t = 3 if kind in GATES else tier_of(p, r, opted, full)
    if full and t == 1:
        why.append(f"full send: answered on {full_send}")
    elif r != "low":
        why.append(f"{options[i]!r} is {r} risk: {'always asked' if r == 'high' else 'never answered for you'}")
    elif p >= T1 and not opted:
        why.append(f"{kind} isn't opted in to auto answers")
    return {"kind": kind, "choice": options[i], "index": i, "prob": round(p, 3), "tier": t, "risk": r,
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
                                   "prob": prop["prob"], "provider": prop["provider"], "text": text, "key": key, "ws": list(ws)})
                    break
            else:
                raise ValueError(f"auto answer record {rec_id} is not open")
    except Exception:
        if entry:
            amend_audit(entry["id"], cancelled=int(time.time()))
        raise
    return entry


def undo(aid):
    """Reask an auto answer, then record the user's correction for calibration."""
    hit = [e for e in audit_log() if e.get("id") == aid and e.get("act") == "auto"]
    if not hit:
        sys.exit(f"autonomy.py undo: no auto answer {aid}")
    e = hit[0]
    if e.get("undone"):
        return e
    import greenlight  # lazily: its import reads config
    q, opts = decisions.split_options(e["text"])
    rec = next((r for r in decisions.load() if r["id"] == e["record"] and r.get("acts")), None)  # asks.py's: the same answers, doing the same
    asked = greenlight.ping(f"Undo: greenlight answered {e['choice']!r} for you; it's yours now.\n{q}" + ("" if rec else f"\nOptions: {' | '.join(opts)}"),
                            f"@undo:{aid}", e.get("ws") or (), e["kind"], ask=True, reuse=rec)
    if not asked or not asked.get("asked"):
        raise RuntimeError("re-ask was not recorded")
    if rec:  # the tick hasn't carried it out yet: now it never will (asks.run_answers, fullsend.push_approval)
        with decisions.book() as book:
            for r in book:
                if r["id"] == rec["id"] and not r.get("did"):
                    r.update(did="undone", did_at=int(time.time()))
    return amend_audit(aid, undone=int(time.time()), reasked_record=asked["asked"])


def report(s=None):
    s = settings() if s is None else s
    cal = calibrate()
    recent = [e for e in audit_log() if e.get("act") == "auto" and not e.get("cancelled")][-20:]
    delivery = [{"kind": k, "policy": delivery_policy(k), "default": DELIVERY_DEFAULTS.get(k, DELIVERY_DEFAULT)}
                for k in delivery_kinds()]
    return {"auto": s["auto"], "gate": s["gate"], "loop_limit": s["loop_limit"],
            "kinds": [{"kind": k, "eligible": k not in GATES, "opted": k in s["auto"] and k not in GATES,
                       **{f: cal.get(k, {}).get(f) for f in ("n", "right", "acc")}, "bands": cal.get(k, {}).get("bands")} for k in KINDS],
            "candidates": candidates(cal, s), "recent": recent[::-1], "delivery": delivery}


def _parse_loop_limit(lim_opt):
    if lim_opt is None:
        return None
    try:
        return max(0, int(lim_opt))
    except ValueError:
        sys.exit("autonomy.py set --loop-limit: expected a non-negative integer")


def _cmd_set(opt):
    auto_updates = opt("--auto") or []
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
    if auto_updates or gate_val is not None or lim_val is not None:
        with settings_lock():
            raw, cur = _raw_settings(), settings()
            s: dict[str, Any] = {"auto": list(cur["auto"]), "gate": cur["gate"]}
            if "loop_limit" in raw:
                s["loop_limit"] = cur["loop_limit"]
            for kind, on in auto_updates:
                s["auto"] = sorted(set(s["auto"]) | {kind}) if on == "on" else [k for k in s["auto"] if k != kind]
            if gate_val is not None:
                s["gate"] = gate_val
            if lim_val is not None:
                s["loop_limit"] = lim_val
            save_settings(s)
            out = dict(settings())  # under the lock: a concurrent `set` can't swap in its values
    else:
        out = dict(settings())
    if delivery_updates:
        try:
            out["delivery"] = set_delivery(delivery_updates)
        except (OSError, ValueError) as e:
            sys.exit(f"autonomy.py set --delivery: {e}")
    print(json.dumps(out))


def main():
    a = sys.argv[1:]
    flags: dict[str, Any] = {}
    pos: list[str] = []
    it = iter(a)
    for x in it:
        if x in ("--kind", "--gate", "--key", "--loop-limit"):
            flags[x] = next(it, None)
        elif x in ("--auto", "--delivery"):  # repeatable two-arg flags
            flags.setdefault(x, []).append((next(it, None), next(it, None)))
        elif x.startswith("--"):
            flags[x] = True
        else:
            pos.append(x)
    cmd, pos = (pos[0], pos[1:]) if pos else ("settings", [])
    opt, rest = flags.get, " ".join(pos)
    if cmd == "propose":
        print(json.dumps(propose(opt("--kind"), rest)))
    elif cmd == "gate":
        g = gate(opt("--kind"), rest)
        print(json.dumps(g))
        sys.exit(0 if g["ok"] else 1)
    elif cmd == "calibrate":
        cal = calibrate()
        if opt("--json"):
            return print(json.dumps({"kinds": cal, "candidates": candidates(cal)}, indent=1))
        for k, v in sorted(cal.items()):
            bands = "  ".join(f"{b} {x['right']}/{x['n']}" for b, x in v["bands"].items() if x["n"])
            print(f"{k:18} {v['right']}/{v['n']} right ({v['acc']:.0%})   {bands}")
        for c in candidates(cal):
            print(f"graduate? {c['kind']}: {c['right']} of {c['n']} tier-1 proposals right; `autonomy.py set --auto {c['kind']} on`")
    elif cmd == "set":
        _cmd_set(opt)
    elif cmd == "undo":
        if not pos:
            sys.exit("autonomy.py undo <audit id>")
        print(json.dumps(undo(pos[0])))
    elif cmd == "log":
        log = audit_log()
        if opt("--json"):
            return print(json.dumps(log, indent=1))
        for e in log:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(e["ts"]))
            if e.get("act") == "auto":
                what = f"auto {e['kind']}: {e['choice']} (P {e['prob']}){' UNDONE' if e.get('undone') else ''}"
            elif e.get("why") == "loop":
                what = f"held {e.get('kind')}: loop ({e.get('count')} >= {e.get('limit')} on {e.get('step') or '?'})"
            else:
                what = f"held {e.get('kind')}: score {e.get('score')} < {e.get('threshold')}"
            print(f"{when}  {e['id']}  {what}  {' '.join(str(e.get('text', '')).split())[:70]}")
    else:  # settings
        r = report()
        if opt("--json"):
            return print(json.dumps(r))
        print(f"auto answers: {', '.join(r['auto']) or 'none'}   ping gate: {r['gate']}   loop limit: {r['loop_limit']}")
        for k in r["kinds"]:
            print(f"  {k['kind']:18} {'on ' if k['opted'] else 'off'}  {k['right'] or 0}/{k['n'] or 0} proposals right")
        print("ping delivery:")
        for d in r["delivery"]:
            print(f"  {d['kind']:18} {d['policy']}")


if __name__ == "__main__":
    main()
