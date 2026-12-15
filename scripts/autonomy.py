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
    autonomy.py set --written-bar <0.5-1.0|off> [--repo OWNER/REPO] [--kinds k1,k2] [--answers tell,fix,verify]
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
DEFAULTS: dict[str, Any] = {"auto": [], "gate": 0.35, "written_bar": []}  # written_bar: asks.bar (Full send's own answers), set_written_bar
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


def risk(option):
    """low (inert), medium (needs confirmation), or high (a human gate)."""
    if HIGH_RE.search(option):
        return "high"
    if GONE_RE.search(option):
        return "medium"
    return "low" if NOOP_RE.fullmatch(option) else "medium"


def settings():
    try:
        s = json.loads((STATE / "autonomy.json").read_text())
    except (OSError, ValueError):
        s = {}
    return DEFAULTS | {k: v for k, v in s.items() if k in DEFAULTS}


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


def propose(kind, text, recs=None, s=None, full_send=None):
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
    m = model_choice(question, options, notes(kind, question, recs), model=full_send)
    w = MODEL_WEIGHT if m else 0
    k = len(options)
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


def quiet_propose(kind, text, full_send=None):
    """propose() that never fails its caller: a ping still goes out, plain, when this breaks."""
    try:
        return propose(kind, text, full_send=full_send)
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


BAR_MIN = 0.5  # the lowest written_bar `min` the setter takes: below it the writer is guessing
BAR_BANDS = ((0.0, 0.5), (0.5, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 1.0))  # the writer's confidence, as bar_bands reports agreement by it
SET_FLAGS = ("--auto", "--gate", "--delivery", "--written-bar", "--repo", "--kinds", "--answers")  # what `set` reads
REPO_RE = re.compile(r"^[\w.-]+(?:/[\w.-]+)+$")  # owner/repo, or a GitLab group/subgroup/repo


def bar_kinds():
    """The question kinds a written_bar entry may name (slugged, as asks.bar compares them): the ping kinds greenlight knows, and every
    stage of the bundled and your own lifecycles as greenlight reads them, less the kinds Full send never answers (asks.NEVER_AUTO)."""
    import asks  # noqa: PLC0415 - imports only decisions; asks imports this module lazily too
    import greenlight  # noqa: PLC0415 - its ping kinds and lifecycle reader; lazily, as undo does
    steps = set()
    for d in (ROOT / "lifecycles", STATE / "lifecycles"):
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


def _raw_settings():
    """autonomy.json as written, every key kept: {} when there's none. ValueError when it can't be read as an object with a written_bar
    list, so a bar edit never replaces a file you're halfway through editing by hand."""
    f = STATE / "autonomy.json"
    if not f.exists():
        return {}
    try:
        raw = json.loads(f.read_text())
    except (OSError, ValueError) as e:
        raise ValueError(f"autonomy.json can't be read ({type(e).__name__}); fix it by hand first") from None
    if not isinstance(raw, dict) or not isinstance(raw.get("written_bar", []), list):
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
        raw = _raw_settings()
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


def _bar_answers(recs=None):
    """The Full send questions you answered yourself where the writer's own pick led and sent an agent: (repo, kind, its answer id, the
    writer's confidence in it, whether you took it). `sure` on the record is that confidence; a record without it (the plain form, a pick
    the filter dropped or an override reordered, or one asked before #682) says nothing about the writer. Nor does a question no bar
    could ever answer for you: a NEVER_AUTO kind, or a pick whose instructions asks.risky_say flags."""
    import asks  # noqa: PLC0415
    out = []
    for r in decisions.load() if recs is None else recs:
        acts, conf = r.get("acts"), r.get("sure")
        if (not isinstance(acts, list) or not acts or not isinstance(acts[0], dict) or acts[0].get("id") not in asks.ACTING
                or isinstance(conf, bool) or not isinstance(conf, int | float) or not 0 <= conf <= 1
                or r.get("answer") is None or r.get("answer_via") == "auto"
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


def report(s=None):
    s = settings() if s is None else s
    cal = calibrate()
    recent = [e for e in audit_log() if e.get("act") == "auto" and not e.get("cancelled")][-20:]
    delivery = [{"kind": k, "policy": delivery_policy(k), "default": DELIVERY_DEFAULTS.get(k, DELIVERY_DEFAULT)}
                for k in delivery_kinds()]
    return {"auto": s["auto"], "gate": s["gate"], "kinds": [{"kind": k, "eligible": k not in GATES, "opted": k in s["auto"] and k not in GATES,
            **{f: cal.get(k, {}).get(f) for f in ("n", "right", "acc")}, "bands": cal.get(k, {}).get("bands")} for k in KINDS],
            "candidates": candidates(cal, s), "recent": recent[::-1], "delivery": delivery} | written_bar_report(s)


def _cmd_set(opt):
    auto_updates = opt("--auto") or []
    gate_opt = opt("--gate")
    delivery_updates = opt("--delivery") or []
    for kind, on in auto_updates:
        if kind not in KINDS or kind in GATES or on not in ("on", "off"):
            sys.exit(f"autonomy.py set --auto: one of {', '.join(k for k in KINDS if k not in GATES)}, then on|off")
    gate_val = max(0.0, min(1.0, float(gate_opt))) if gate_opt is not None else None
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
    if auto_updates or gate_val is not None:
        with settings_lock():
            s = settings()
            for kind, on in auto_updates:
                s["auto"] = sorted(set(s["auto"]) | {kind}) if on == "on" else [k for k in s["auto"] if k != kind]
            if gate_val is not None:
                s["gate"] = gate_val
            save_settings(s)
    else:
        s = settings()
    out = dict(s)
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
        if x in ("--kind", "--gate", "--key"):
            flags[x] = next(it, None)
        elif x in ("--written-bar", "--repo", "--kinds", "--answers"):
            flags[x] = next(it, True)  # True: given with no value, a usage error rather than "any"
        elif x in ("--auto", "--delivery"):  # repeatable two-arg flags
            flags.setdefault(x, []).append((next(it, None), next(it, None)))
        elif x.startswith("--"):
            flags[x] = True
        else:
            pos.append(x)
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
            what = (f"auto {e['kind']}: {e['choice']} (P {e['prob']}){' UNDONE' if e.get('undone') else ''}" if e.get("act") == "auto"
                    else f"held {e.get('kind')}: score {e.get('score')} < {e.get('threshold')}")
            print(f"{when}  {e['id']}  {what}  {' '.join(str(e.get('text', '')).split())[:70]}")
    else:  # settings
        r = report()
        if opt("--json"):
            return print(json.dumps(r))
        print(f"auto answers: {', '.join(r['auto']) or 'none'}   ping gate: {r['gate']}")
        for k in r["kinds"]:
            print(f"  {k['kind']:18} {'on ' if k['opted'] else 'off'}  {k['right'] or 0}/{k['n'] or 0} proposals right")
        print("ping delivery:")
        for d in r["delivery"]:
            print(f"  {d['kind']:18} {d['policy']}")


if __name__ == "__main__":
    main()
