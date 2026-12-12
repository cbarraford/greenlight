#!/usr/bin/env python3
"""dash: live data for the Greenlight left pane (app/dashboard.html).

    dash.py snapshot          one JSON line: every workspace as a puck
    dash.py stream [secs] [--trees]  a snapshot every `secs` (default 10); records state changes as history. --trees: each
                              also carries the Basement's `dash.py trees` payload as `basement` (the app's one feed)
    dash.py page <ws> [--fresh] [--quick] [--model M] [--effort E]  one JSON line: facts + an AI-designed layout for that
                              workspace's page. --quick: never waits on the model; a layout due for a redesign comes as
                              cached with stale: true (ask again without --quick for the new one)
    dash.py suggest <ws> [--model M] [--effort E]  one JSON line: the next prompt to give an agent there (the console drawer, the
                                                    hover card's button); cached per state, and snapshots carry it as `suggestion`
    dash.py run <ws> < prompt                       launch an agent in that workspace with the prompt on stdin
    dash.py run <ws> --kind K --saved [--unattended] [< extra]  the same with K's saved prompt (review|threads|ci|conflicts|verify:
                                                    yours, the repo's, else the bundled one, filled for its open MR, on its saved agent pick),
                                                    extra text appended; --unattended: under your Auto-run gate, as orchestrate.py sends it
    dash.py transcript <ws> [--before CURSOR]       one JSON line: the agents' conversation there, newest page first (the agent card's All output)
    dash.py logextras <ws>                          one JSON line: All output's extras: the sessions' tokens and estimated cost
                                                    (log_view.usage), and the files the branch touched (tree diff branch, else head)
    dash.py logshare <ws> [--req N] < text          one JSON line: {text, removed}: the log text with private details taken out
    dash.py board [--all] [--quick]                 the chat's BOARD: each unfinished workspace's step, owner and next move;
                                                    in a chat window only that window's (GREENLIGHT_ONLY), --all every one
                                                    --quick reuses a recent worktree sample and prints its time
    dash.py forge [<owner/repo> | --all]            the user's open MRs/PRs, reviews and issues (in a chat window only its
                                                    projects', --all every one), or everything open in one repo
    dash.py trees                                   one JSON line: every native Worktrunk workspace, for the terminal's sidebar
                                                    (and `usage`, the footer's plan meters: usage.py)
    dash.py stats [--since 7d|30d]                  one JSON line: the Stats sheet (diag.py bench, with this machine's repo names)
    dash.py turn <mc-session>                       one JSON line: how a Basement pane's agent ended its turn (ade_common.agent_state)
    dash.py tree info|rm|goal|cfg|new|diff|feedback|hold <path> [--force]  the sidebar's workspace menu: git facts and listening ports; remove
                                                    the worktree (refuses a dirty, unpushed or pinned one without --force; stdin: the
                                                    teardown to run); set the goal (stdin); write the main checkout's .greenlight.json
                                                    (stdin); a new worktree of path's repo (stdin {name, base, goal, agent, setup, answers, force}: a goal preflight finds ambiguous
                                                    answers {paused, questions}; send answers {id: text}, or force: true to start anyway);
                                                    the diff (stdin: head | branch); feedback: the Diff's review notes (stdin) to the
                                                    agent's live pane, else a new agent; hold: a merge hold in the goal (stdin: on | off)
    dash.py ask <ws> [--model M] [--effort E]       one JSON line: the waiting agent's question and the answers to offer
                                                    (a "done" agent: its last message in full, for a chat's reply)
    dash.py answer <ws> [--chat] [--pick] < text    answer the waiting agent (a menu choice number, or a reply + Enter);
                                                    --chat: talk its question over ("Chat about this"), also once it replied ("done")
    dash.py park <ws> on|off                        add or drop "(parked)" on that workspace's goal (the left dock)
    dash.py fullsend on|off <ws>                    hand a workspace to Chief (full send) or give it back (scripts/fullsend.py)
    dash.py fullsend config [--model M] [--effort E]  the full-send model, as JSON (Settings › Automation)
    dash.py task repos -                            one JSON line: Orca's repos with a GitHub/GitLab remote (Settings)

Pucks join ~/.greenlight/last.json (lifecycle, MR, next step from greenlight.py scan, refreshed by every greenlight run; the interval is in Greenlight Settings → Dashboard)
with live native workspace state (`ade_basement.worktrees()`, agent state, seconds old). Never calls GitLab for the overview.
Page layouts come from the configured LLM (harness.ask) picking widgets out of CATALOG; the page renders only known
widgets, so a bad layout degrades to fewer cards, never to executed output.
"""
import base64
import calendar
import contextlib
import fcntl
import hashlib
import importlib
import json
import math
import os
import re
import select
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from window_scope import in_window, project_in, window_only, window_projects  # noqa: E402


def turn(session):
    """How a Basement pane's agent ended its turn, read off its screen the way greenlight reads any agent's: ade_common.agent_state
    (System One when set up, else the patterns). The page asks once the agent's spinner has stayed gone a few seconds, so its
    "Finished" means finished, not a question in prose, a loop, a usage limit or a logout. Imports its own modules: the
    `dash.py turn` fast path calls it before the rest of dash.py loads."""
    import ade_basement  # noqa: PLC0415 - here: its tmux socket is the app's (GREENLIGHT_TMUX_SOCKET)
    import ade_common  # noqa: PLC0415
    import diag  # noqa: PLC0415
    try:
        raw = ade_basement.tmux("capture-pane", "-p", "-e", "-t", f"={session}:")  # -e: a dim prompt suggestion isn't a draft
    except RuntimeError as e:
        if not ade_basement.is_target_gone(e):
            raise
        raw = ""
    if not raw:  # pane/session closed mid-read or tmux server exited
        with diag.span("turn") as sp:
            sp["provider"], sp["state"] = "local", "gone"
        return {"state": "gone", "prob": 1.0}
    lines = raw.splitlines()
    agent_label = "Claude Code"
    with contextlib.suppress(Exception):
        meta = ade_basement.tmux("display-message", "-p", "-t", f"={session}:", "#{pane_title}\t#{pane_current_command}").strip()
        title, _, cmd = meta.partition("\t")
        kind = ade_basement.agent_type(title, cmd)
        agent_label = {"claude": "Claude Code", "codex": "Codex", "agy": "Antigravity",
                       "gemini": "Gemini CLI", "opencode": "opencode", "pi": "pi"}.get(kind or "", "Claude Code")
    with diag.span("turn") as sp:
        r = ade_common.agent_state(lines, agent_label)
        sp["provider"], sp["state"] = r["provider"], r["state"]
    return {"state": r["state"], "prob": r["prob"]}


def _fast_cli_turn(argv: list[str]) -> bool:
    """Fast-path `dash.py turn <mc-session>` before importing greenlight and 15+ heavy modules."""
    if len(argv) != 2 or argv[0] != "turn" or not re.fullmatch(r"mc-[\w-]{1,64}", argv[1]):
        return False
    import diag  # noqa: PLC0415

    diag.install("dash")
    session = argv[1]
    try:
        out = {"session": session, **turn(session)}
    except Exception as e:  # noqa: BLE001
        diag.event("dash_error", op="turn", sub=None, **diag.failure(e))
        out = {"session": session, "error": str(e)[:200]}
    print(json.dumps(out, separators=(",", ":")))
    return True

if __name__ == "__main__" and _fast_cli_turn(sys.argv[1:]):
    sys.exit(0)

import ade  # noqa: E402
import ade_common  # noqa: E402
import bins  # noqa: E402
import external  # noqa: E402
import fullsend  # noqa: E402
import audit  # noqa: E402
import blocking  # noqa: E402
import conflict_radar  # noqa: E402
import diag  # noqa: E402
import greenlight  # noqa: E402
import host_metrics  # noqa: E402
import last_agent  # noqa: E402
import harness  # noqa: E402
import hook_relay  # noqa: E402
import lifestage  # noqa: E402
import placement  # noqa: E402
import trust  # noqa: E402
import usage  # noqa: E402
import ws_state  # noqa: E402
from _gl import state_io  # noqa: E402

DASH = greenlight.STATE / "dash"
NAME_RE = re.compile(r"^[\w.@+/-]{1,200}$")
SESSION_RE = re.compile(r"^mc-[\w-]{1,64}$")  # a Basement pane's tmux session (the page names them mc-…)
HIST_RE = re.compile(r"^- (\d{4}-\d\d-\d\d \d\d:\d\d) (.*)")

_CACHE_LOCK = threading.Lock()
_FRAME_TLS = threading.local()
_LAST_JSON_CACHE: dict[str, tuple[tuple[int, ...], dict]] = {}
_JSON_FILE_CACHE: dict[str, tuple[tuple[int, ...], str]] = {}
_THUMB_CACHE: dict[str, tuple[tuple[int, ...], dict[str, str]]] = {}
_CACHE_MAX = 256


def clear_caches():
    """Clear in-process stat-keyed caches (used by tests and explicit resets)."""
    with _CACHE_LOCK:
        _LAST_JSON_CACHE.clear()
        _JSON_FILE_CACHE.clear()
        _THUMB_CACHE.clear()


def _stat_key(p: Path) -> tuple[int, ...] | None:
    try:
        return diag.stat_key(p, p.stat())
    except OSError:
        return None


def _clone_last_json(data: dict) -> dict:
    """Fast shallow clone of last.json and its mutable row/agent/next dicts (avoids slow copy.deepcopy)."""
    if not isinstance(data, dict):
        return data
    raw_rows = data.get("rows")
    if not isinstance(raw_rows, list):
        return dict(data)
    rows = [
        {
            **r,
            **({"agent": dict(r["agent"])} if isinstance(r.get("agent"), dict) else {}),
            **({"next": dict(r["next"])} if isinstance(r.get("next"), dict) else {}),
        }
        if isinstance(r, dict) else r
        for r in raw_rows
    ]
    return {**data, "rows": rows}


def _load_last_json(*, copy_data: bool = True) -> dict:
    """Stat-cached reader for `$GREENLIGHT_HOME/last.json` (keyed by path, ino, mtime_ns, size)."""
    p = greenlight.STATE / "last.json"
    st = p.stat()  # raises FileNotFoundError when absent, matching callers
    skey = diag.stat_key(p, st)
    pk = str(p)
    with _CACHE_LOCK:
        hit = _LAST_JSON_CACHE.get(pk)
        if hit and hit[0] == skey:
            return _clone_last_json(hit[1]) if copy_data else hit[1]
    data = json.loads(p.read_text())
    if isinstance(data, dict):
        with _CACHE_LOCK:
            if len(_LAST_JSON_CACHE) >= 8:
                _LAST_JSON_CACHE.clear()
            _LAST_JSON_CACHE[pk] = (skey, data)
    return _clone_last_json(data) if copy_data else data


def _read_cached_json_file(p: Path, *, max_bytes: int | None = None, no_symlink: bool = False) -> dict | None:
    if no_symlink and p.is_symlink():
        return None
    skey = _stat_key(p)
    if skey is None or (max_bytes is not None and skey[2] > max_bytes):
        return None
    pk = str(p)
    with _CACHE_LOCK:
        hit = _JSON_FILE_CACHE.get(pk)
        if hit and hit[0] == skey:
            return json.loads(hit[1])
    try:
        text = p.read_text()
        raw = json.loads(text)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    with _CACHE_LOCK:
        if len(_JSON_FILE_CACHE) >= _CACHE_MAX:
            _JSON_FILE_CACHE.clear()
        _JSON_FILE_CACHE[pk] = (skey, text)
    return raw

# Puck states, most urgent first. Size in the overview follows this order.
STATES = ["needs", "crashed", "raised", "working", "queued", "quiet", "done"]

CATALOG = {
    # widget: (props, when to use). P = also fits inside a puck.
    "text": ('{"text": str}', "P one short line of what is happening"),
    "stat": ('{"value": str, "label": str}', "P one big number or value"),
    "bar": ('{"done": num, "total": num, "label": str}', "P done out of total"),
    "stack": ('{"parts": [{"label": str, "value": num, "tone": tone}]}', "P parts of a whole"),
    "grid": ('{"cells": [tone], "cols": int}', "P many small pass/fail results"),
    "steps": ('{"steps": [str], "current": int}', "P a sequence with a current step (0-based)"),
    "meter": ('{"value": 0-100, "label": str}', "P a level against a target"),
    "spark": ('{"points": [num], "label": str}', "P a trend over time"),
    "kv": ('{"rows": [[str, str]]}', "labelled facts"),
    "list": ('{"items": [{"text": str, "detail": str, "tone": tone}]}', "a short list of things"),
    "ranked": ('{"items": [{"label": str, "value": 0-100}]}', "options or hypotheses ranked by weight"),
    "timeline": ('{"items": [{"ts": "YYYY-MM-DD HH:MM", "text": str, "tone": tone}]}', "dated events, newest first"),
    "files": ('{"files": [{"path": str, "add": int, "del": int}]}', "files changed"),
    "log": ('{"lines": [str]}', "raw output or transcript lines"),
    "checklist": ('{"items": [{"text": str, "done": bool}]}', "things to do with done state"),
    "links": ('{"links": [{"label": str, "url": str}]}', "where to go: MR, pipeline, docs"),
    "callout": ('{"text": str, "tone": tone}', "the one thing that matters most right now"),
    "heatmap": ('{"rows": [{"label": str, "cells": [tone]}]}', "results per item over runs"),
    "table": ('{"columns": [str], "rows": [[str]]}', "small comparisons"),
    "note": ('{"text": str}', "a paragraph of explanation"),
}
TONES = "ok | warn | bad | info | idle"
# The page's only generated part: up to 3 equal tiles plus one wide panel. Everything else on it is fixed markup.
TILES = ("stat", "meter", "bar", "spark", "grid", "stack", "note")
WIDE = ("files", "list")
PAGE_V = 2  # bump when the layout shape changes so cached pages are redesigned


from prompt_store import (
    AUTO as AUTO,
    AUTO_HEAD as AUTO_HEAD,
    COMMON as COMMON,
    CTRL_RE as CTRL_RE,
    DEFER as DEFER,
    FULL_SEND_AUTO as FULL_SEND_AUTO,
    HOLD_RE as HOLD_RE,
    KINDS as KINDS,
    PROMPTS as PROMPTS,
    PUSH_RULE as PUSH_RULE,
    _agents_file as _agents_file,
    _atomic_write as _atomic_write,
    _attach_auto as _attach_auto,
    _set_prompt_agent as _set_prompt_agent,
    _strip_ctrl as _strip_ctrl,
    auto_prompt as auto_prompt,
    autorun as autorun,
    block_of as block_of,
    filled_prompt as filled_prompt,
    full_send_ci as full_send_ci,
    launch_flags as launch_flags,
    move_launch as move_launch,
    moves as moves,
    own_prompt as own_prompt,
    pick_of as pick_of,
    prompt_agent as prompt_agent,
    prompt_agents as prompt_agents,
    prompt_of as prompt_of,
    prompt_vals as prompt_vals,
    workspace_chain,
)

def _live_goal_guard(path, r):
    """Re-read the live goal for `path` before an automatic merge; return an error string if held/parked or changed."""
    live_goals = ade_common.goals()
    live_goal = (live_goals.get(path) or "").strip() if isinstance(live_goals, dict) else ""
    scanned_comment = ((r.get("comment") if "comment" in r else r.get("goal")) or "").strip()
    if live_goal:
        if greenlight.HOLD_RE.search(live_goal) or greenlight.PARKED_RE.search(live_goal) or greenlight.AUTOMATION_RE.search(live_goal):
            return "workspace goal is held or parked"
        ws = {**r, "goal": live_goal, "comment": live_goal}
        ws.pop("_intents", None)
        live_intents = greenlight.intents(ws, r.get("mr") or {})
        if live_intents.get("is_held") or live_intents.get("is_parked"):
            return "workspace goal is held or parked"
    if live_goal != scanned_comment and (live_goal or (not r.get("_goal_backfill") and scanned_comment and ade_common.GOALS.exists())):
        return "workspace goal changed since scan"
    return None


def tree_merge(path, automatic=False):
    """The card's Merge: greenlight's own merge cmd for this workspace's MR, pinned to the head greenlight saw, so a push since
    can't land unseen. The forge still checks everything else; its refusal comes back verbatim."""
    original = json.loads((greenlight.STATE / "last.json").read_text())
    rows = {r["path"]: r for r in original["rows"]}
    r = rows.get(path) or {}
    m = next((x for x in moves(r) if x["kind"] == "merge"), None) if r else None
    if not m or not r["mr"].get("sha") or automatic and not m.get("auto"):
        return {"error": "greenlight doesn't say this can merge now"}
    if automatic and (goal_err := _live_goal_guard(path, r)):
        return {"error": goal_err}
    if automatic:
        import campaigns  # noqa: PLC0415
        if camp_hold := campaigns.active_hold(path, original["rows"]):
            return {"error": f"campaign hold: {camp_hold['hold']}"}
    mr_identity = (r.get("id"), r.get("forge"), r.get("project"), r["mr"].get("iid"), r["mr"].get("sha"))
    if drift_err := audit.check_merge_drift(r.get("forge"), r.get("project"), r["mr"].get("iid"),
                                            r["mr"].get("target_branch") or "", r["mr"].get("sha") or ""):
        return {"error": drift_err}
    cmd = r["next"]["cmd"]
    # The card is a human Merge click even when an unattended auto action is
    # also available. Keep the source-head pin, but leave semantic target
    # gating on greenlight's separate automatic checked-merge command.
    manual = cmd[9:] if cmd[2:3] == ["checked-merge"] else cmd
    if automatic:
        mr = r["mr"]
        if not all((r.get("project"), r.get("forge"), mr.get("iid"), mr.get("target_branch"))):
            return {"error": "automatic merge needs a scoped PR"}
        v = audit.cached(path, mr["sha"], audit.ident(r, mr))
        if not audit.fresh(v) or not v.get("ok") or not v.get("target_oid") or \
           not audit.same_target(v, r["project"], mr["iid"], r["forge"], mr["sha"], mr["target_branch"]):
            return {"error": "the semantic merge audit is no longer current"}
        guarded = [sys.executable, str(audit.HERE / "audit.py"), "checked-merge", r["forge"], r["project"], str(mr["iid"]),
                   mr["target_branch"], mr["sha"], v["target_oid"], *manual]
    else:
        pin = "--match-head-commit" if manual[0] == "gh" else "--sha"
        guarded = manual if manual[-2:] == [pin, r["mr"]["sha"]] else manual + [pin, r["mr"]["sha"]]
    greenlight.run(guarded, timeout=90)
    import campaigns  # noqa: PLC0415
    with contextlib.suppress(Exception):
        campaigns.record_merged_path(path)
    # ponytail: mark it merged in the snapshot so the card stops offering it; greenlight's next scan rewrites the row anyway
    post = greenlight.post_merge(r["project"])  # steps after merge: the next scan asks for them; until then it's not done
    r["mr"]["state"], r["next"] = "merged", {"step": post[0], "owner": "me", "action": f"merged from Greenlight; next: {post[0].replace('_', ' ')}"} \
        if post else {"step": "done", "owner": "done", "action": "merged from Greenlight"}
    r["life"] = lifestage.place(r)
    import ws_state
    with ws_state.lock():
        snap = json.loads((greenlight.STATE / "last.json").read_text())
        current_clock = greenlight.scan_clock_id()
        if snap.get("scan_clock_id") != current_clock:
            snap["dashboard_base_started_ns"] = 0
        else:
            snap.setdefault("dashboard_base_started_ns", snap.get("scan_started_ns", 0))
        # The lifecycle and author role are shared by every checkout of this forge request (one global ME).
        patch = {"request": True, "forge": mr_identity[1], "project": mr_identity[2], "iid": mr_identity[3],
                 "sha": mr_identity[4], "row": {"next": r["next"]}}
        snap["dashboard_merges"] = (snap.get("dashboard_merges") or []) + [patch]
        # A `scan --workspace` row patch for this MR would otherwise replay its open row over the merge (keep()).
        patched = [pt["row"] for pt in snap.get("row_patches") or [] if isinstance(pt, dict) and isinstance(pt.get("row"), dict)]
        for peer in snap["rows"] + patched:
            pmr = peer.get("mr") or {}
            if (peer.get("forge"), peer.get("project"), pmr.get("iid")) != mr_identity[1:4] or \
                    pmr.get("state") == "merged":
                continue
            peer["mr"] = pmr | {"state": "merged"}
            peer["next"] = r["next"].copy()
            peer["life"] = lifestage.place(peer)
        if snap.get("scan_id"):
            snap["scan_id"] = uuid.uuid4().hex
            snap["scan_started_ns"] = time.monotonic_ns()
            snap["scan_clock_id"] = current_clock
            for row in snap["rows"]:
                row["_scan_id"] = snap["scan_id"]
        tmp = greenlight.STATE / f"last.dashboard.{uuid.uuid4().hex}.json"
        marker = greenlight.STATE / f"scan_id.dashboard.{uuid.uuid4().hex}"
        try:
            tmp.write_text(json.dumps(snap))
            tmp.replace(greenlight.STATE / "last.json")
            if snap.get("scan_id"):
                marker.write_text(f"{snap['scan_id']} {(greenlight.STATE / 'last.json').stat().st_ino}")
                marker.replace(greenlight.STATE / "scan_id")
        finally:
            tmp.unlink(missing_ok=True)
            marker.unlink(missing_ok=True)
    return {"ok": True, "ref": r["mr"].get("ref"), "sha": mr_identity[4], "target": r["mr"].get("target_branch"), "how": m["how"]}


def tree_ready(path):
    """The card's Mark ready: greenlight's own ready cmd (gh pr ready / glab mr update --ready) for this workspace's draft."""
    r = {x["path"]: x for x in json.loads((greenlight.STATE / "last.json").read_text())["rows"]}.get(path) or {}
    if not r or not any(x["kind"] == "ready" for x in moves(r)):
        return {"op": "ready", "path": path, "error": "greenlight doesn't say this is waiting to come out of draft"}
    greenlight.run(r["next"]["cmd"], timeout=90)
    return {"op": "ready", "path": path, "ok": True, "ref": r["mr"].get("ref"), "sha": r["mr"].get("sha")}  # ponytail: the next scan shows it out of draft


def tree_signoff(path):
    """The card's Sign-off / Deploy button: runs the step's `Run:` command from the lifecycle on this host, in the
    worktree, then signs the step off. No Run: just signs it off. A failed command signs nothing off; its output comes back."""
    r = {x["path"]: x for x in json.loads((greenlight.STATE / "last.json").read_text())["rows"]}.get(path) or {}
    m = next((x for x in moves(r) if x["kind"] == "signoff"), None) if r else None
    base = {"op": "signoff", "path": path, "ref": (r.get("mr") or {}).get("ref") or r.get("name"), "sha": (r.get("mr") or {}).get("sha"),
            "step": m and m["step"]}
    if not m:
        return {**base, "error": "greenlight doesn't say a sign-off step waits on you"}
    if m["run"]:
        if not os.path.isdir(path):
            return {**base, "error": "worktree folder does not exist"}
        try:
            p = subprocess.run(["bash", "-lc", m["run"]], cwd=path, capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            return {**base, "error": f"`{m['run']}` ran past 10 minutes"}
        if p.returncode:
            return {**base, "error": f"`{m['run']}` exited {p.returncode}: " + (p.stderr or p.stdout).strip()[-600:]}
    greenlight.run(r["next"]["cmd"], timeout=30)
    return {**base, "ok": True, "ran": m["run"]}


class BoardAllow(dict):
    """Card identities plus displayed worktree IDs, in-scope done targets, and the last full scan's timestamp. In a window:
    `projects`, the window's projects (forge paths and bare repo names), and `outside`, every other project the scan knows."""
    members: list
    done: dict
    scanned: int | None = None
    observed: float | None = None
    projects: list | None = None
    outside: list | None = None


def window_scope_projects(only=None):
    """(inside, outside) project names for the chat window (window_scope.window_projects over this host's last scan and the
    peers' cached listings; no ssh, no ADE call), or None with no window. Raises ValueError on a malformed pick."""
    scope = window_only(only)
    if scope is None:
        return None
    try:
        rows = json.loads((greenlight.STATE / "last.json").read_text())["rows"]
    except (OSError, ValueError, KeyError, TypeError):
        rows = []
    import peers  # noqa: PLC0415
    return window_projects([*rows, *peers.cached_rows()], scope)


def board(only=None, with_ids=False, *, quick=False):
    """The chat's view of every workspace: one line each with its lifecycle step, who it waits on, and (when it's on you)
    what to do. Blocks on you first, then your moves, then the rest; finished ones only counted. `only` (else $GREENLIGHT_ONLY,
    JSON the chat sets): the window the user is in, {"paths": its worktrees, "repos": its projects' repos} (a bare list: paths only);
    False (`dash.py board --all`): every workspace on this host, whatever window the chat is in.
    A workspace in one of its repos counts even when the window listed its worktrees before that one existed.
    The scan is joined with a live `worktree ps`. quick reuses a worktree observation up to 15 seconds old."""
    only = window_only(only)
    rows, blk, scanned, observed = _board_rows(unscanned_ok=only is not None, quick=quick)
    identity_counts: dict = {}
    for r in rows:
        ident = (r["name"], (r.get("mr") or {}).get("ref"), r["project"])
        identity_counts[ident] = identity_counts.get(ident, 0) + 1
    lines, done, allowed = [], 0, BoardAllow()
    if only is not None:
        import peers  # noqa: PLC0415
        allowed.projects, allowed.outside = window_projects([*rows, *peers.cached_rows()], only)
        rows = [r for r in rows if in_window(r, only)]
    allowed.members = []
    allowed.done = {}
    allowed.scanned = scanned
    allowed.observed = observed
    for r in rows:
        st, why = state_of(r, blk)
        mr = r.get("mr") or {}
        allowed.members.append((r["id"], r.get("branch"), r.get("forge"), r.get("project"), mr.get("ref"),
                                mr.get("target_branch")))
        if st == "done":
            done += 1
            if r.get("card"):
                import ws_state
                allowed.done[r["card"]] = (r.get("forge") or "", r.get("project") or "", mr.get("ref") or "",
                                           mr.get("sha") or "", r.get("goal") or "", mr.get("target_branch") or "",
                                           r.get("id") or "", r.get("branch") or "", ws_state.stage_of(r))
            continue
        if r.get("card"):
            import ws_state
            allowed[r["card"]] = (r.get("forge") or "", r.get("project") or "", (r.get("mr") or {}).get("ref") or "",
                                  (r.get("mr") or {}).get("sha") or "", r.get("goal") or "",
                                  (r.get("mr") or {}).get("target_branch") or "", r.get("id") or "", r.get("branch") or "",
                                  ws_state.stage_of(r))
        _, steps, i = progress(r)
        mr, nxt, ad = r.get("mr") or {}, r["next"], advice(r)
        ref = f"[{mr['ref']}]({mr['web_url']})" if mr.get("ref") and mr.get("web_url") else mr.get("ref") or "no MR"
        where = f"step {i + 1}/{len(steps)} {nxt['step']}" if steps and i is not None else nxt["step"]
        ident = (r["name"], mr.get("ref"), r["project"])
        location = f", {r['path']}" if identity_counts[ident] > 1 else ""
        detail = why if (r.get("agent") or {}).get("state") == "waiting" else (nxt.get("action") or why)
        lines.append(((st != "needs", st != "raised"), f"- {r['name']} ({ref}, {r['project']}{location}): {where} · on {nxt['owner']} · {detail[:110]}"
                      + (f" · do: {ad}" if ad else "") + (" · agent working" if (r.get("agent") or {}).get("state") == "working" else "")
                      + (f" · overlap: {ov}" if (ov := conflict_radar.short(r.get("overlaps"))) else "")))
    lines.sort(key=lambda x: x[0])
    import peers  # noqa: PLC0415
    far = peers.board_lines(only)  # other hosts' workspaces, from their last listing (#292)
    result = "\n".join([*(l for _, l in lines), *far]) + f"\n({done} more finished)" * bool(done)
    return (result, allowed) if with_ids else result


BOARD_SAMPLE_TTL = 15  # three five-second dashboard frames
BOARD_WORKTREE_FIELDS = ("path", "displayName", "repo", "repoId", "branch", "comment", "isMainWorktree", "isArchived", "lastOutputAt")


def _remember_board_agents(live, observed):
    """Save the worktree fields and prompt excerpts the board displays."""
    path = greenlight.STATE / "dash" / "board-agents.json"
    socket = os.environ.get("GREENLIGHT_TMUX_SOCKET") or "greenlight"
    rows = {}
    for wid, (w, ag) in live.items():
        ag = ag or {}
        agent = {k: ag[k] for k in ("state", "shells") if k in ag}
        if isinstance(asking := ag.get("asking"), dict):
            agent["asking"] = {"kind": asking.get("kind"), "text": greenlight.prompt_text(ag)[:200]}
        rows[wid] = {k: w[k] for k in BOARD_WORKTREE_FIELDS if k in w} | {"agents": [agent] if w.get("agents") else []}
    with contextlib.suppress(OSError), state_io.file_lock(path.with_suffix(".lock"), nonblock=True, mode=0o600):
        prev = _read_cached_json_file(path, no_symlink=True) or {}
        at = prev.get("observed")
        if prev.get("socket") != socket or not isinstance(at, int | float) or not observed < at <= time.time():
            _write_json(path, {"observed": observed, "socket": socket, "rows": rows})


def _recent_board_agents(scan_mtime):
    sample = _read_cached_json_file(greenlight.STATE / "dash" / "board-agents.json", no_symlink=True) or {}
    at, rows = sample.get("observed"), sample.get("rows")
    if (sample.get("socket") != (os.environ.get("GREENLIGHT_TMUX_SOCKET") or "greenlight")
            or not isinstance(at, int | float) or isinstance(at, bool) or not scan_mtime <= at
            or not 0 <= time.time() - at <= BOARD_SAMPLE_TTL or not isinstance(rows, dict)):
        return None, None
    live: dict[str, tuple[dict, dict]] = {}
    for wid, w in rows.items():
        if (not isinstance(w, dict) or not isinstance(w.get("displayName"), str) or not isinstance(w.get("path"), str)
                or any(w.get(k) is not None and not isinstance(w[k], str) for k in ("repo", "repoId", "branch", "comment"))
                or not isinstance(w.get("agents"), list) or any(not isinstance(a, dict) for a in w["agents"])):
            return None, None
        live[wid] = (w, next(iter(w["agents"]), {}))
    return live, at


def _board_rows(unscanned_ok=False, *, quick=False):
    """Join the saved scan with worktrees, the blocking cache and the two sources' timestamps."""
    scan_mtime = 0.0
    try:
        with (greenlight.STATE / "last.json").open() as fh:
            snap = json.load(fh)
            scan_mtime = os.fstat(fh.fileno()).st_mtime
    except FileNotFoundError:
        if not unscanned_ok:
            raise
        snap = {"rows": []}
    rows, blk = snap["rows"], blocking.cached()
    raw_ts = snap.get("ts")
    scanned = int(raw_ts) if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) and math.isfinite(raw_ts) and raw_ts > 0 else None
    with diag.span("board_worktrees") as timing:
        live, observed = _recent_board_agents(scan_mtime) if quick else (None, None)
        timing["name"] = "sample" if live is not None else "live"
        if live is None:
            at = time.time()
            try:
                live = live_agents()
            except Exception:  # noqa: BLE001 - the ADE isn't answering: the scan alone
                timing["name"] = "scan_only"
            if quick and live is not None:
                _remember_board_agents(live, at)
    if live is not None:
        rows = live_rows(rows, live)
        for r in rows:
            w, ag = live[r["id"]]
            if ag:  # the live agent, not the scan's: one started since shows as working
                r["agent"] = {**r["agent"], "state": live_state(r["agent"], ag, w)}
            elif isinstance(w.get("agents"), list):
                r["agent"] = {**r["agent"], "state": "none"}
            live_asking(r["agent"], ag)
    if any(not r.get("card") for r in rows):
        import ws_state
        rows = ws_state.keyed(rows, migrate=False)  # a pre-upgrade scan still needs stable question targets
    return rows, blk, scanned, observed


def board_json():
    """`dash.py board --all --json`: this host's unfinished workspaces as rows, for another host's peers.py (#292).
    No peers' rows: each host lists only its own. A host that never scanned still answers (its live workspaces)."""
    rows, blk, _, _ = _board_rows(unscanned_ok=True)
    out, done = [], 0
    for r in rows:
        st, why = state_of(r, blk)
        if st == "done":
            done += 1
            continue
        _, steps, i = progress(r)
        mr, nxt = r.get("mr") or {}, r["next"]
        out.append({"name": r["name"], "id": r.get("id"), "path": r.get("path"), "repo": r.get("repo") or r.get("repo_id"),
                    "branch": r.get("branch"), "project": r.get("project"), "ref": mr.get("ref"), "url": mr.get("web_url"),
                    "step": f"step {i + 1}/{len(steps)} {nxt['step']}" if steps and i is not None else nxt["step"],
                    "owner": nxt["owner"], "state": st, "agent": (r.get("agent") or {}).get("state"),
                    "detail": why if (r.get("agent") or {}).get("state") == "waiting" else (nxt.get("action") or why)})
    return {"host": greenlight.here(), "rows": out, "done": done}


GH_WORK = """fragment ForgeItems on SearchResultItemConnection { nodes {
  ... on PullRequest { number title url isDraft updatedAt reviewDecision mergeable repository { nameWithOwner }
    commits(last: 1) { nodes { commit { statusCheckRollup { state } } } } }
  ... on Issue { number title url updatedAt repository { nameWithOwner } labels(first: 5) { nodes { name } }
    closedByPullRequestsReferences(first: 1) { totalCount } } } }"""


def gl_item(m, role):
    """A GitLab MR or issue in forge_line's shape."""
    if "iid" in m and "source_branch" in m:
        st = ["draft"] * bool(m.get("draft")) + ["conflicts"] * bool(m.get("has_conflicts")) + [(m.get("detailed_merge_status") or "").replace("draft_status", "").replace("_", " ")]
    else:
        st = [", ".join(m.get("labels") or []), f"due {m['due_date']}" if m.get("due_date") else "", "has an MR" if m.get("merge_requests_count") else "no MR"]
    return {"role": role, "ref": m["references"]["full"], "title": m["title"], "url": m["web_url"], "updated": m.get("updated_at") or "", "status": st}


def gh_item(n, role):
    """A GitHub PR or issue (GH_WORK's nodes) in forge_line's shape."""
    ref = f"{n['repository']['nameWithOwner']}#{n['number']}"
    if "isDraft" in n:
        ci = ((((n.get("commits") or {}).get("nodes") or [{}])[0].get("commit") or {}).get("statusCheckRollup") or {}).get("state")
        st = ["draft"] * n["isDraft"] + ["conflicts"] * (n.get("mergeable") == "CONFLICTING") + [f"CI {ci.lower()}" if ci else "", (n.get("reviewDecision") or "").lower().replace("_", " ")]
    else:
        st = [", ".join(l["name"] for l in n["labels"]["nodes"]), "has a PR" if n["closedByPullRequestsReferences"]["totalCount"] else "no PR"]
    return {"role": role, "ref": ref, "title": n["title"], "url": n["url"], "updated": n.get("updatedAt") or "", "status": st}


def gh_work(*searches):
    """Batch GitHub searches in one request, keeping each role's result limit and search filters."""
    keys = [f"q{i}" for i in range(len(searches))]
    variables = ", ".join(f"${k}: String!" for k in keys)
    fields = " ".join(f"{k}: search(type: ISSUE, first: 50, query: ${k}) {{ ...ForgeItems }}" for k in keys)
    args = [arg for k, (q, _) in zip(keys, searches) for arg in ("-f", f"{k}={q} is:open archived:false")]
    data = greenlight.gh("api", "graphql", "-f", f"query=query({variables}) {{ {fields} }} {GH_WORK}", *args)["data"]
    return [gh_item(n, role) for k, (_, role) in zip(keys, searches) for n in data[k]["nodes"] if n]


def forge_line(it, ws, now):
    """One line for the chat: what it is, its status, how stale, and the workspace already on it."""
    days = (now - calendar.timegm(time.strptime(it["updated"][:19], "%Y-%m-%dT%H:%M:%S"))) / 86400 if it["updated"] else None
    age = "" if days is None else "updated today" if days < 1 else f"updated {int(days)}d ago"
    return (f"- [{it['ref']}]({it['url']}) {it['title'][:90]} · " + " · ".join(x for x in it["status"] + [age] if x)
            + (f" · workspace: {ws[it['ref']]}" if it["ref"] in ws else ""))


def forge(repo=None, only=None):
    """Open issues and MRs/PRs with their statuses, for the chat to suggest what to pick up: mine (to review, authored,
    assigned issues) on both forges, or with repo every open one in that repo. Workspaces already on one are named.
    In a chat window (`only`, else $GREENLIGHT_ONLY; False: `--all`) mine are only the window's projects'; a repo named is
    asked for, so it lists."""
    try:
        rows = json.loads((greenlight.STATE / "last.json").read_text())["rows"]
    except (OSError, ValueError, KeyError):
        rows = []
    ws = {f"{r['project']}{'#' if (r.get('mr') or {}).get('forge', r.get('forge')) == 'github' else '!'}{r['mr']['iid']}": r["name"]
          for r in rows if (r.get("mr") or {}).get("iid")}
    items, errs, me = [], [], greenlight.ME
    if repo:
        forge_of = next((r.get("forge") or (r.get("mr") or {}).get("forge") for r in rows if r["project"] == repo), None)
        try:
            if forge_of != "gitlab":
                items = gh_work((f"repo:{repo} is:pr", "open"), (f"repo:{repo} is:issue", "open"))
        except Exception as e:  # noqa: BLE001 - not a GitHub repo (or gh is out): try GitLab
            errs.append(f"github: {str(e)[:120]}")
        if not items and forge_of != "github":
            try:
                pp = f"projects/{greenlight.pid(repo)}"
                items = [gl_item(m, "open") for m in greenlight.gl(f"{pp}/merge_requests?state=opened&per_page=50")] + \
                        [gl_item(m, "open") for m in greenlight.gl(f"{pp}/issues?state=opened&per_page=50")]
                errs = []
            except Exception as e:  # noqa: BLE001
                errs.append(f"gitlab: {str(e)[:120]}")
    else:
        for name, fetch in (("gitlab", lambda: [gl_item(m, "review") for m in greenlight.gl(f"merge_requests?scope=all&state=opened&reviewer_username={me}&per_page=50")]
                                     + [gl_item(m, "mine") for m in greenlight.gl(f"merge_requests?scope=all&state=opened&author_username={me}&per_page=50")]
                                     + [gl_item(m, "issue") for m in greenlight.gl("issues?scope=assigned_to_me&state=opened&per_page=50")]),
                            ("github", lambda: gh_work(("is:pr review-requested:@me", "review"), ("is:pr author:@me", "mine"),
                                                       ("is:issue assignee:@me", "issue")))):
            try:
                items += fetch()
            except Exception as e:  # noqa: BLE001 - that CLI isn't installed or logged in: the other forge still answers
                errs.append(f"{name}: {str(e)[:120]}")
    items, outside = (items, 0) if repo else _forge_in_window(items, only)
    heads = {"review": "Asked to review", "mine": "Your MRs/PRs", "issue": "Issues assigned to you", "open": f"Open in {repo}"}
    out, now = [], time.time()
    for role, head in heads.items():
        group = sorted((i for i in items if i["role"] == role), key=lambda i: i["updated"], reverse=True)
        if group:
            out += [f"{head} ({len(group)}):"] + [forge_line(i, ws, now) for i in group[:40]]
    if outside:
        out.append(f"({outside} more in projects outside this window: `dash.py forge --all` lists them, only when the user asks past it)")
    return "\n".join(out + [f"(couldn't ask {e})" for e in errs]) or "Nothing open."


def _forge_in_window(items, only=None):
    """(the items in the chat window's projects, how many others) for forge(); every item, 0 with no window."""
    projects = window_scope_projects(only)
    if projects is None:
        return items, 0
    kept = [i for i in items if project_in(re.sub(r"[#!]\d+$", "", i["ref"]), projects[0])]
    return kept, len(items) - len(kept)


def live_state(scanned, ag, w):
    """The live agent's state over the scan's, except a question the scan read (agent_overlay) while only the agent's own
    background shells keep it "working" and the worktree hasn't printed since that row's read (its `out_at`, per row: a
    `scan --workspace` keeps the file's ts). An answer, a new turn or any other output drops the hold until a scan reads it."""
    s = ag.get("state", scanned.get("state"))
    held = s == "working" and ag.get("shells") and scanned.get("state") == "waiting"
    return "waiting" if held and scanned.get("out_at") is not None and w.get("lastOutputAt") == scanned["out_at"] else s


def _scan_of(wid):
    """The last scan's row for worktree wid, or {}."""
    try:
        snap = json.loads((greenlight.STATE / "last.json").read_text())
    except (OSError, ValueError):
        return {}
    rows = snap.get("rows") if isinstance(snap, dict) else None
    return next((r for r in rows if isinstance(r, dict) and r.get("id") == wid), {}) if isinstance(rows, list) else {}


def live_asking(row_agent, ag):
    """The prompt the live agent is stopped on (ade_basement's `asking`) onto the row's agent; an answered one goes."""
    if ag and ag.get("state") == "waiting" and isinstance(ag.get("asking"), dict):
        row_agent["asking"] = ag["asking"]
    elif not ag or ag.get("state") != "waiting" or ade.is_native():
        row_agent.pop("asking", None)


def hold_reply(row_agent, reply, ag):
    """The scan's reply ask (greenlight.reply_ask: a turn that ended on a question for you) onto the row while the live agent
    still sits on that same reply (only its own background shells may run: live_state holds those); it said more since, or
    works again: the ask is gone."""
    if reply and ag and (ag.get("state") == "done" or ag.get("shells")) and reply.get("said_h") == ade_common.said_hash(ag.get("said")):
        row_agent.update(state="waiting", asking=reply)


def held_row(r, reply, ag):
    """r as snapshot() counts it once the scan's reply ask holds (hold_reply: the agent waits on its question). trees()
    keeps its row's agent as the sidebar shows it, but counts the attempts and the advice on this one: a waiting agent's
    newest dispatch is in progress, not failed (stage_attempts), so the Basement card's suggest_key is Center's."""
    if not reply:
        return r
    agent = dict(r["agent"])
    hold_reply(agent, reply, ag)
    return r if agent == r["agent"] else {**r, "agent": agent}


def state_of(r, blk=None):
    """(state, why) from greenlight's next step plus the live agent and what I'm blocking."""
    nxt, ag = r["next"], r["agent"]
    if ag["state"] == "waiting":
        is_trust = isinstance(ag.get("asking"), dict) and ag["asking"].get("kind") == "trust"
        what = greenlight.prompt_text(ag)
        lead = "agent is waiting on a trust prompt" if is_trust else "agent is waiting on your answer"
        return "needs", f"{lead}: {what[:200]}" if what else lead
    if nxt["step"] == "error" or "logged out" in nxt.get("action", ""):
        return "crashed", nxt.get("action", "")
    if b := block_of(r, blk):
        return "needs", f"You're blocking: {b['why']}"
    if nxt["owner"] == "done" and (r.get("mr") or {}).get("state") == "merged":
        return "done", "goal reached"  # merged, nothing left: the shelf, not a hex, even while an agent finishes its turn (cleanup waits on it)
    if ag["state"] == "working" or nxt["owner"] in ("working", "ci"):
        return "working", "agent working" if ag["state"] == "working" else "CI running"
    if nxt["owner"] == "me":
        return "raised", "your move"
    if nxt["owner"] in ("greenlight", "agent"):
        return "queued", "greenlight dispatches next"
    if nxt["owner"] == "done":
        return "done", "goal reached"
    return "quiet", f"waiting on {nxt['owner']}"


def _seed_display_mains(rows, cache):
    """A project's first row may be stale. Prefer real worktrees before caching its checklist."""
    pending: dict[str, list[dict]] = {}
    for r in rows:
        project = r.get("project")
        if isinstance(project, str) and project and r.get("forge") and project not in cache and isinstance(r.get("path"), str):
            pending.setdefault(project, []).append(r)
    for project, candidates in pending.items():
        if greenlight.repo_main(project):
            continue
        # A .git marker only prioritizes candidates. Git resolves the common checkout,
        # and lifecycle_doc still checks trust before reading any repository content.
        roots = [r for r in candidates if os.path.lexists(os.path.join(r["path"], ".git"))]
        for row in roots or candidates[:1]:
            greenlight.seed_row_main(row)
            if greenlight.repo_main(project):
                break


def _display_stages(r, cache):
    """Resolve each project's checklist once per frame. Action prompts still check trust independently."""
    if not r.get("forge"):
        return []
    project = r["project"]
    if project not in cache:
        cache[project] = greenlight.lifecycle_doc(project)["stages"]
    return cache[project]


def progress(r, stages=None):
    """(fraction, steps, index). No MR yet sits on step 0 (`mr_open` is implement, push, open the MR); someone else's MR
    has one step, your review; steps after `merge` are the lifecycle's own post-merge ones."""
    if stages is None:
        steps = greenlight.lifecycle(r["project"])[1] if r.get("forge") else []
    else:
        steps = [s["key"] for s in stages]
    step = r["next"]["step"]
    if (r.get("mr") or {}).get("role") == "review" or step == "review":
        steps = ["review"]
    if r["next"]["owner"] == "done" or step == "done":
        return 1.0, steps, len(steps)
    if step in steps:
        return steps.index(step) / len(steps), steps, steps.index(step)
    if steps and not r.get("mr") and step in ("freeform", "goal", "automation"):
        i = steps.index("mr_open") if step == "freeform" and "mr_open" in steps else 0
        return i / len(steps), steps, i
    return None, steps, None


def _advice_me(r):
    nxt, mr, a = r["next"], r.get("mr") or {}, r["next"].get("action", "")
    step, cmd = nxt["step"], nxt.get("cmd") or []
    if "logged out" in a:
        return "Log the agent back in in its terminal; greenlight re-dispatches once it's back."
    if step == "error":
        return "Usually a forge auth or network blip; the next scan retries. Open the workspace if it sticks."
    if step == "goal":
        return "Give it a goal (the workspace comment), or delete the workspace if it's stale."
    if step == "automation":
        return "Look over what the run left behind, then delete the workspace."
    if step == "review":
        if "re-review" in a:
            return "Read the author's replies, then resolve your threads or follow up."
        return f"CI {mr['pipeline']}, so read the diff, then approve or leave threads for what has to change." \
            if mr.get("pipeline") not in (None, "success") else "Read the diff, then approve or leave threads for what has to change."
    if "signoff" in cmd:
        return f"Once it's true, sign off {step.replace('_', ' ')} in the chat; greenlight records it for this {'MR' if mr else 'branch'}."
    if step == "ready":
        return "If the reason to keep it a draft is gone, take it out of draft; otherwise leave it."
    if step == "milestone":
        return "Pick the release milestone on the MR yourself: two share the latest due date."
    if step == "no_conflicts" and (phase := nxt.get("cascade")):
        if phase == "cycle":
            return "Break the stacked target-branch cycle by retargeting one MR/PR onto the default branch."
        if phase == "rebase":
            return "Confirm the rebase in chat when you're ready to reset existing human approvals or threads."
        return "Confirm the retarget in chat to point this stacked MR/PR at its new base branch."
    if step == "merge":
        if "goal says hold" in a:
            return "Merge from here when the hold is over, or take the hold out of the goal."
        if "nobody else reviews" in a:
            return "Read the diff yourself, then merge from here."
        if "nothing blocks it" in a:
            return "Nothing blocks it: merge from here when you're happy with it."
        if "rebase" in a:
            return "There's no real conflict: say yes to a rebase in the chat and greenlight runs it."
        if "branch protection" in a:
            return "Open the PR and find which protection rule isn't met (a required check or review)."
        if a.startswith("mergeable into"):
            return f"Merge it into {mr.get('target_branch') or 'its base'} yourself, or retarget it at the default branch."
        return "Open the MR to see why the forge won't merge it."
    return None


AGENT_ADVICE = {"ci_green": "No agent is on it: run Fix CI.", "no_conflicts": "No agent is on it: run Fix conflicts.",
                "threads": "No agent is on it: run Resolve threads.", "freeform": "No agent is running: start one on the goal."}


def advice(r, attempts=None):
    """One sentence on what to do, when you're the blocker or the step is an agent's and none is on it. None: no rule
    covers it (your own steps, mostly), so `suggest` writes one; "" for pucks that don't get advice at all."""
    nxt, ag = r["next"], r.get("agent") or {}
    if ag.get("state") == "waiting":
        if isinstance(ag.get("asking"), dict) and ag["asking"].get("kind") == "trust":
            return "Confirm or decline the trust prompt in the workspace."
        return "Answer it from here, or open the workspace if it needs more than a reply."
    if attempts and attempts.get("stuck") and ag.get("state") != "working":
        if local := attempts.get("local"):
            return f"A prior attempt left local work ({ws_state.local_summary(local)}) without advancing this stage — inspect the workspace or push before retrying."
        return f"A prior attempt failed without moving this stage ({attempts['reason'].lower()}) — ask Chief or inspect the last run before retrying."
    if nxt["owner"] == "me":
        return _advice_me(r)
    if nxt["owner"] == "agent" and ag.get("state") != "working":  # owner is the scan's; the agent state is live
        return AGENT_ADVICE.get(nxt["step"])
    return ""


def live_agents():
    out = {}
    for w in greenlight.orca("worktree", "ps", "--limit", "10000")["worktrees"]:
        out[w["worktreeId"]] = (w, greenlight.primary_agent(w.get("agents")))
    return out


def hidden_tree(w, row=None):
    """A scratch checkout (an agent's /tmp scratchpad, a tool's ~/.cache tree) with no goal, agent or MR: listed by git,
    shown nowhere (ade_common.hidden_scratch). row: its scan row, whose MR or goal (a backfill) keeps it. The comment counts
    as the scan reads it: an old "dispatched <date>" status line is no goal (greenlight.goal_with_backfill)."""
    c = (w.get("comment") or "").strip()
    goal = (row or {}).get("goal") or ("" if greenlight.STATUS_LINE_RE.search(c) else c)
    return ade_common.hidden_scratch(w.get("path"), goal=goal, agents=w.get("agents"),
                                     mr=(row or {}).get("mr"), main=bool(w.get("isMainWorktree")))


def live_rows(rows, live):
    """The scan's rows joined with a live `worktree ps`: workspaces deleted since the scan dropped, and ones it hasn't seen added
    as goal-only rows: those on neither GitLab nor GitHub (greenlight.py skips them), and ones created since the scan (a workspace
    `ade worktree create` just started shows up at once, not at the next scan). Each row gets `repo`, the ADE's repo name: what
    a window's projects are made of."""
    bases = greenlight.base_branches([w for w, _ in live.values()])
    rows = [r for r in rows if r["id"] in live and not greenlight.on_base(live[r["id"]][0], bases)  # a scan from before on_base
            and not hidden_tree(live[r["id"]][0], r)]  # a scan from before scratch_row
    known = {r["id"] for r in rows}
    for wid, (w, ag) in live.items():  # with an agent or a goal
        if wid in known or w.get("isMainWorktree") or w.get("isArchived") or not w.get("branch") or greenlight.on_base(w, bases) \
                or not (w.get("agents") or w.get("comment")) or hidden_tree(w):  # the scan dropped it (scratch_row)
            continue
        rows.append({"id": wid, "name": w["displayName"], "path": w["path"], "project": w.get("repo") or "",
                     "goal": (w.get("comment") or "").strip(), "mr": None,
                     "next": {"step": "freeform", "owner": "parked","action": "no lifecycle: goal only"},
                     "agent": {"state": "none", "type": None, "last": ""}})
    for r in rows:
        w = live[r["id"]][0]
        r["repo"] = w.get("repo") or ""
        if not (isinstance(r.get("path"), str) and r["path"]):  # a corrupt scan row: the live worktree knows where it is
            r["path"] = w["path"]
    return rows


def _normalize_row(r):
    """Ensure a scan row's agent/next dicts exist with safe defaults (handles corrupt/partial last.json rows)."""
    if not isinstance(r.get("project"), str):
        r["project"] = ""  # progress(), moves() and the sign-off move read r["project"] once a row has a forge or an MR
    ag = r.get("agent")
    r["agent"] = ag if isinstance(ag, dict) else {"state": "none", "type": None, "last": ""}
    r["agent"].setdefault("state", "none")
    r["agent"].setdefault("type", None)
    last = r["agent"].get("last")
    r["agent"]["last"] = last if isinstance(last, str) else ""
    nx = r.get("next")
    r["next"] = nx if isinstance(nx, dict) else {"step": "freeform", "owner": "parked", "action": ""}
    r["next"].setdefault("step", "freeform")
    r["next"].setdefault("owner", "parked")
    action = r["next"].get("action")
    r["next"]["action"] = action if isinstance(action, str) else ""
    return r


def parked_by_hand(w, r):
    """A "(parked)" in the live goal (not last.json's: a park from the dock shows before the next scan)."""
    return bool(greenlight.PARKED_RE.search(w.get("comment") or "") and (r.get("mr") or {}).get("state") not in ("merged", "closed"))


def auto_parked(r, card):
    """Parked while it waits (on another MR, or a pause in its goal), back on the floor when the wait ends. Never one
    that needs you: an agent waiting at a prompt or a steward drift pause stays out where you can see it."""
    nxt = r.get("next") or {}
    if (r.get("agent") or {}).get("state") == "waiting" or card.get("steward_drift"):
        return False
    return bool(nxt.get("auto") or nxt.get("owner") == "dependency")


def _current_shared() -> dict | None:
    return getattr(_FRAME_TLS, "shared", None)


@contextlib.contextmanager
def _shared_frame_ctx(shared: dict):
    prev = getattr(_FRAME_TLS, "shared", None)
    _FRAME_TLS.shared = shared
    try:
        yield shared
    finally:
        _FRAME_TLS.shared = prev


def snapshot(full=False, live=None, *, only_name=None):  # full: the agent's whole last message (pages); the 5s stream keeps the tail. live: live_agents()
    try:
        snap = _load_last_json(copy_data=True)
    except FileNotFoundError:
        if err := scan_error(0):
            hm = host_metrics_now()
            return {"ts": int(time.time()), "scanned": 0, "scan_started": None, "pucks": [], "trees": [], "usage": usage_now(),
                    **({"hostMetrics": hm} if hm else {}), "scan_error": err}
        raise
    _shared = _current_shared()
    live = live_agents() if live is None else live
    now = time.time() * 1000
    # Keep the full identity set for duplicate card keys and nested tmux ownership.
    # A page/suggestion only needs the requested name (including all its twins).
    fleet = ws_state.keyed(live_rows(snap["rows"], live), migrate=False)
    rows = fleet if only_name is None else [r for r in fleet if r["name"] == only_name]
    pucks, blk = [], blocking.cached()
    members = fullsend.members()
    checklists = _shared.setdefault("checklists", {}) if _shared is not None else {}
    wanted = {r["project"] for r in rows if isinstance(r.get("project"), str)}
    _seed_display_mains((r for r in fleet if isinstance(r.get("project"), str) and r["project"] in wanted), checklists)
    local_cache = _shared["local_work"] if isinstance(_shared, dict) and "local_work" in _shared else {}
    ms = placement.machines()
    home = placement.expected(ms)  # where the agents belong: a workspace elsewhere is flagged `away` (#160)
    main_paths: dict[str, str] = {}
    for w, _ in live.values():
        if w.get("isMainWorktree") and (p := w.get("path")) and (repo := w.get("repo")):
            main_paths[repo] = p
            main_paths.setdefault(repo.rsplit("/", 1)[-1], p)
    repo_targets: dict[tuple[str, str], str] = {}
    for r in rows:
        w, ag = live[r["id"]]
        _normalize_row(r)
        card = ws_state.load(r["card"]) if r.get("card") else ws_state.blank(r["name"])
        repo = r.get("project") or w.get("repo") or ""
        w_repo = w.get("repo") or ""
        mpath = main_paths.get(w_repo) or main_paths.get(repo) or main_paths.get(repo.rsplit("/", 1)[-1]) or ""
        key = (repo, mpath)
        if repo and key not in repo_targets:
            repo_targets[key] = greenlight.resolve_repo_host(repo, path=mpath or None, check_mac=False)["target"]
        repo_target = repo_targets.get(key, "server")
        reply = r["agent"].get("asking") if (r["agent"].get("asking") or {}).get("kind") == "reply" else None  # the scan's reply ask
        if ag:
            r["agent"].update(state=live_state(r["agent"], ag, w), type=greenlight.canonical_agent(ag.get("agentType")) or r["agent"]["type"],
                              last=(ag.get("lastAssistantMessage") or ag.get("said") or r["agent"]["last"] or "")[-(20000 if full else 400):],
                              task=(ag.get("taskTitle") or ag.get("prompt") or "")[:160], tool=ag.get("toolName") or "",
                              input=(ag.get("toolInput") or "")[:160], since=ag.get("stateStartedAt"),
                              run_since=ag.get("runStartedAt"))
        elif isinstance(w.get("agents"), list):
            r["agent"].update(state="none", since=None, run_since=None)
        live_asking(r["agent"], ag)
        hold_reply(r["agent"], reply, ag)
        r["agent"]["idle_h"] = w.get("lastOutputAt") and round((now - w["lastOutputAt"]) / 3.6e6, 1)
        r["agent"]["last_output_at"] = w.get("lastOutputAt")
        state, why = state_of(r, blk)
        stages = _display_stages(r, checklists)
        prog, steps, idx = progress(r, stages)
        membership = _full_send_fields(r, members)
        step_meta = {s["key"]: {k: s[k] for k in ("req", "done", "run", "owner", "phase") if s.get(k)}
                     for s in stages
                     if s["key"] not in greenlight.BUILTIN}
        mr = r.get("mr") or {}
        mr_out = mr and {k: mr.get(k) for k in ("iid", "ref", "forge", "web_url", "title", "role", "draft", "author", "state",
                                                "pipeline", "conflicts", "threads", "approvals", "approvals_required", "mergeable",
                                                "source_branch", "target_branch", "labels", "milestone", "approved_by",
                                                "pipeline_url", "threads_total", "sha", "verify", "updated_at")}
        if isinstance(mr_out, dict) and isinstance(mr_out.get("verify"), dict):
            thumbs, thumbs_hash = _verify_thumbs_with_hash(r.get("path") or "", mr_out["verify"])
            if thumbs:
                mr_out["verify"] = {**mr_out["verify"], "thumbs": thumbs, "thumbs_hash": thumbs_hash}
        page = cached_page(r["name"])
        by_hand = parked_by_hand(w, r)
        auto = not by_hand and auto_parked(r, card)
        pucks.append({
            "name": r["name"], "path": r["path"], "project": r["project"], "repo": r["repo"], "goal": r["goal"], "goal_live": w.get("comment") or "", "state": state, "why": why,
            "progress": prog, "steps": steps, "step_index": idx, "step": r["next"]["step"], **({"step_meta": step_meta} if step_meta else {}),
            # the live goal, not last.json's: a park from the dock shows up before the next scan
            "owner": r["next"]["owner"], "hidden": by_hand or auto, **({"auto_parked": True} if auto else {}),
            "action": r["next"].get("action", ""), "changed": r.get("changed"),
            "agent": r["agent"], "mr": mr_out,
            "branch": (w.get("branch") or "").removeprefix("refs/heads/"),
            "host": placement.host_of(w, ms), "away": placement.is_misplaced(w, ms, home, repo_target=repo_target),
            "steward": bool(card.get("steward")),
            **membership,
            **({"stack": r["stack"]} if r.get("stack") else {}),  # stacks.py: its place in a stack and any cascade in flight
            **({"campaign": r["campaign"]} if r.get("campaign") else {}),  # campaigns.py: its cross-repo campaign's progress
            # conflict_radar.py: sibling workspaces changing the same files ({hunk, file} counts and the scan's entries)
            **({"overlaps": r["overlaps"], "overlap_counts": conflict_radar.counts(r["overlaps"])}
               if isinstance(r.get("overlaps"), list) and r["overlaps"] else {}),
            **({"steward_drift": card["steward_drift"]} if card.get("steward_drift") else {}),
            # a full-send workspace's whole kept log (ws_state.CAPS): its Full send tiles count it, not a recent window
            "activity": ws_state.activity_of(card, limit=ws_state.CAPS["activity"] if membership["full_send"] else 25),
            **({"nativeHost": False} if w.get("hostId") not in (None, "", "local") else {}),
            "puck": page.get("layout", {}).get("puck"),
            "blocking": (block_of(r, blk) or {}).get("reason"),  # the reason I'm blocking its MR, if I am
            # lifestage.py: lifecycle stage and sub-stage, who holds it, the suggested move (the hover card's line and button label),
            # with the agent's state as of now rather than the scan's
            "life": lifestage.now(r.get("life") or lifestage.place(r), r["agent"]["state"], "logged out" in r["next"].get("action", ""), block_of(r, blk),
                                          r["agent"].get("asking")),
        })
        att = ws_state.stage_attempts(card, r, check_local=True, local_cache=local_cache)
        if att:
            pucks[-1]["attempts"] = att
        pucks[-1]["moves"] = moves(r, blk, card=card, attempts=att)  # the hex card's smart button, the same as the Basement card's
        pucks[-1]["sig"] = sig(pucks[-1])
        # its page layout is current (page_key: an agent's turn leaves it so); else the app queues a build
        pucks[-1]["built"] = page_change(page, page_key(pucks[-1]), page_parts(pucks[-1]), whole=pucks[-1]["sig"])[0] == "hit"
        # the hover card's button, written ahead (the app runs `suggest` for a puck whose state moved); None until then
        pucks[-1]["advice"] = advice(r, attempts=att)  # None: the suggestion's advice line stands in
        pucks[-1].update(suggestion_fields(r["name"], r, att, pucks[-1]["advice"], blk, pucks[-1]["sig"]))
    # an agent outside Greenlight has no Basement session: it never replaces the one the button reattaches to (no
    # identity), but any one open in the worktree, idle at its prompt too, keeps it busy (resume_agent's `external`, #364)
    add_resume(pucks, [(r["path"], resume_agent(live[r["id"]][1], live[r["id"]][0])) for r in fleet])
    add_sessions(pucks, [(r["path"], live[r["id"]][1]) for r in rows])
    pucks.sort(key=lambda p: (STATES.index(p["state"]), p["name"]))
    if only_name is not None:
        return {"pucks": pucks}
    return _board_snapshot(snap, live, pucks, ms, blk, _shared)


def _board_snapshot(snap, live, pucks, ms, blk, _shared):
    # every other worktree (default branches first): the console's picker reaches all of them, the map stays goals-only
    have = {p["path"] for p in pucks}
    trees = sorted(({"name": w["displayName"], "path": w["path"], "project": w.get("repo") or "", "main": bool(w.get("isMainWorktree")),
                     "branch": (w.get("branch") or "").removeprefix("refs/heads/"), "agent": (ag or {}).get("state") or "none",
                     "host": placement.host_of(w, ms),
                     **({"nativeHost": False} if w.get("hostId") not in (None, "", "local") else {})}
                    for w, ag in live.values() if w["path"] not in have and not w.get("isArchived") and not hidden_tree(w)),
                   key=lambda x: (not x["main"], x["project"], x["name"]))
    hm = host_metrics_now()
    ug = usage_now(since=snap.get("started") or snap.get("ts") or 0)
    if isinstance(_shared, dict):
        _shared["host_metrics"] = hm
        _shared["usage"] = ug
        _shared["blk"] = blk
    return {"ts": int(time.time()), "scanned": snap["ts"], "scan_started": snap.get("started"), "pucks": pucks, "trees": trees,
            "usage": ug,
            **({"hostMetrics": hm} if hm else {}),
            "full_send": _full_send_conf(),
            **({"scan_error": err} if (err := scan_error(snap["ts"], snap.get("started"))) else {})}


def scan_error(scanned, scan_started=None):
    """greenlight.py's note on why its last scan died (the footer says it), when it's newer than the snapshot we have."""
    try:
        e = json.loads((greenlight.STATE / "scan_error.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(e, dict) or not isinstance(e.get("ts"), int) or isinstance(e.get("ts"), bool):
        return None
    ts, st = e["ts"], e.get("started")
    if (isinstance(st, (int, float)) and not isinstance(st, bool)
            and isinstance(scan_started, (int, float)) and not isinstance(scan_started, bool)):
        if st < scan_started or (st == scan_started and ts <= (scanned or 0)):
            return None
    elif ts <= (scanned or 0):
        return None
    return {k: str(e.get(k) or "") for k in ("msg", "fix")} | {"ts": ts}


def usage_now(since=0):
    """The footer's plan meters (usage.py); a failure there never costs the snapshot. since: a scan that started after the
    last fetch (the footer's ↻) fetches again."""
    try:
        return usage.current(since=since if isinstance(since, (int, float)) else 0)
    except Exception as e:
        oops(["usage"], e)
        return []


def host_metrics_now():
    """Local host resource metrics (host_metrics.py); a failure never costs the snapshot or trees."""
    try:
        return host_metrics.collect()
    except Exception as e:
        oops(["host_metrics"], e)
        return None


def scan_facts():
    """The Basement footer's scan facts, as the snapshot gives Greenlight Center: now (for the clock skew), when greenlight
    last scanned, and why its newest scan died when that's newer."""
    try:
        last = _load_last_json(copy_data=False)
        scanned, started = int(last.get("ts") or 0), last.get("started")
    except (OSError, ValueError, AttributeError, TypeError):
        scanned, started = 0, None
    err = scan_error(scanned, started)
    return {"ts": int(time.time()), "scanned": scanned, **({"scan_error": err} if err else {})}


ADES = None  # a fixed list in place of ades() (tests)


def ades():
    """The native workspaces; other ADEs are available only through Settings → Import."""
    if ADES:
        return tuple(ADES)
    return ("native",)


def ade_call(n):
    """Dispatch live workspace calls to native; the legacy path exists for historical tests only."""
    if n != "native" and (ADES is None or n not in ADES):
        raise RuntimeError(f"{n} is an import source, not a live workspace backend")
    return greenlight.orca_cli if n == "orca" else ade.get(n).call


def _ade_worktrees(name, failed=None):
    """One ADE's worktree listing, [] when its CLI raises (its name appended to `failed`)."""
    try:
        return ade_call(name)("worktree", "ps", "--limit", "10000")["worktrees"]
    except Exception:
        if failed is not None:
            failed.append(name)
        return []


def _git_upstream_sha(ws_path: str) -> str | None:
    """Resolve `@{u}` commit SHA live so `git push`/`fetch` updates are never stale."""
    try:
        h = subprocess.run(["git", "-C", ws_path, "rev-parse", "@{u}"], capture_output=True, text=True, timeout=10)
        return h.stdout.strip() if h.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def trees(failed=None, listings=None):
    """Every installed ADE's worktrees merged, first ADE wins a shared path. An ADE whose CLI is missing or
    app isn't running raises, and is skipped (its name appended to `failed`: the listing is incomplete).
    listings: {ade: its `worktree ps` rows} already in hand (the stream's, shared with Center's snapshot)."""
    out, seen = [], set()
    default_agent = harness.canonical((greenlight.CONFIG.get("agents") or ["claude"])[0])
    _shared = _current_shared()
    local_cache = _shared["local_work"] if isinstance(_shared, dict) and "local_work" in _shared else {}
    checklists = _shared.setdefault("checklists", {}) if _shared is not None else {}
    try:  # greenlight's last scan: the MR, CI, threads and "needs you" for the workspaces it tracks (no API calls here)
        raw_rows = _load_last_json(copy_data=True).get("rows")
        valid_rows = [r for r in (raw_rows if isinstance(raw_rows, list) else []) if isinstance(r, dict) and isinstance(r.get("path"), str) and r["path"]]
        keyed_rows = ws_state.keyed(valid_rows, migrate=False) if all("id" in r and "name" in r for r in valid_rows) else valid_rows
        scan = {r["path"]: r for r in keyed_rows}
        _seed_display_mains(keyed_rows, checklists)
        blk = _shared["blk"] if isinstance(_shared, dict) and "blk" in _shared else blocking.cached()
    except (OSError, ValueError, KeyError, AttributeError):
        scan, blk = {}, None
    for name in ades():
        ws = (listings or {}).get(name)
        ws = _ade_worktrees(name, failed) if ws is None else ws
        bases = greenlight.base_branches(ws)
        for w in ws:
            if w.get("isArchived") or not w.get("path") or w["path"] in seen or hidden_tree(w, scan.get(w["path"])):
                continue
            seen.add(w["path"])
            ag = greenlight.primary_agent(w.get("agents"))
            launch_agent, flags, _ = move_launch(w, None)
            out.append({"ade": name, "project": w.get("repo") or "", "name": w.get("displayName") or Path(w["path"]).name,
                        "path": w["path"], "branch": (w.get("branch") or "").removeprefix("refs/heads/"),
                        "main": bool(w.get("isMainWorktree")), "agent": ag.get("state") or "none",
                        # any outside agent, even behind our own waiting one: the page's auto-run must not start beside it
                        **({"external": True} if any(a.get("external") for a in w.get("agents") or []) else {}),
                        "goal": w.get("comment") or "", "pinned": bool(w.get("isPinned")), "active": w.get("lastOutputAt"),
                        **({"parked": True} if greenlight.PARKED_RE.search(w.get("comment") or "") else {}),  # Center's `hidden`
                        "since": ag.get("runStartedAt") or ag.get("stateStartedAt"), "created": None if w.get("isMainWorktree") else created(w["path"]),
                        **({"nativeHost": False} if w.get("hostId") not in (None, "", "local") else {}),
                        **({"launch_agent": launch_agent} if launch_agent != default_agent else {}),
                        "flags": flags})  # the Basement's own buttons
            if out[-1]["main"] and (c := repo_cfg(w["path"])):
                out[-1]["cfg"] = c
            if not w.get("isMainWorktree") and not greenlight.on_base(w, bases) and (r := scan.get(w["path"])):
                _normalize_row(r)
                out[-1]["puck"] = r.get("name") or out[-1]["name"]  # greenlight's name for it: `suggest` and the dashboard know it by this
                reply = r["agent"].get("asking") if (r["agent"].get("asking") or {}).get("kind") == "reply" else None  # the scan's reply ask
                r["agent"] = {**r["agent"], "state": live_state(r["agent"], {**(ag or {}), "state": out[-1]["agent"]}, w)}  # the live agent, not the scan's
                out[-1]["agent"] = r["agent"]["state"]  # a question held over its background shells: the sidebar asks too
                live_asking(r["agent"], ag)
                rk = held_row(r, reply, ag)
                card = ws_state.load(r["card"]) if r.get("card") else ws_state.blank(r.get("name") or out[-1]["name"])
                att = ws_state.stage_attempts(card, rk, check_local=True, local_cache=local_cache)
                if att:
                    out[-1]["attempts"] = att
                out[-1].update({k: True for k in ("steward", "steward_drift") if card.get(k)})  # as Center's puck: watching to merge, or paused
                out[-1]["state"], out[-1]["why"] = state_of(r, blk)
                _, out[-1]["steps"], out[-1]["step_index"] = progress(r, _display_stages(r, checklists))  # the card's lifecycle checklist
                out[-1]["step"], out[-1]["owner"], out[-1]["advice"] = r["next"]["step"], r["next"]["owner"], advice(rk, attempts=att)  # and what to do, when it's on you
                # the card's next step as cached, under Center's key: the last one shows greyed out while a new one is written
                out[-1].update({k: v for k, v in suggestion_fields(out[-1]["puck"], rk, att, out[-1]["advice"], blk).items() if k != "suggestion"})
                if r.get("life"):
                    life = r["life"]
                    out[-1]["life"] = (lifestage.now(life, r["agent"]["state"], "logged out" in r["next"].get("action", ""), block_of(r, blk),
                                                     r["agent"].get("asking"))
                                       if "pile" in life and "by" in life else life)  # full scan stage refreshed with live state/prompt
                if mv := moves(r, blk, card=card, attempts=att):
                    out[-1]["moves"] = mv
                    if any("auto" in m for m in mv):  # auto-run: has greenlight's scan caught up with what's pushed? (the tab's "needs you")
                        out[-1]["pushed"] = _git_upstream_sha(w["path"])
                if mr := r.get("mr"):
                    if mr.get("state") in ("merged", "closed"):  # done: Center shows it, no longer parked
                        out[-1].pop("parked", None)
                    out[-1]["mr"] = {k: mr.get(k) for k in ("ref", "web_url", "title", "state", "draft", "pipeline", "conflicts",
                                                             "rebase", "threads", "mergeable", "by", "assignees",
                                                             "target_branch", "labels", "milestone", "description", "sha", "verify")}
    mark_external(out)
    return sorted(out, key=lambda x: (x["project"].lower(), not x["main"], x["name"].lower()))


def mark_external(rows):
    """On the native engine, `external` on every row with an agent outside Greenlight's tmux, whichever ADE listed it
    first (Orca's row for an Orca worktree carries no such flag): the sidebar's "Elsewhere"."""
    try:
        if not ade.is_native():
            return
    except RuntimeError:
        return
    ext = external.by_worktree_safe([r["path"] for r in rows])  # a failed scan marks every row: the page's guards hold
    for r in rows:
        if r.get("ade") == "native":
            continue  # its own row already says (primary_agent: Greenlight's own active agent first, then an outside one)
        if ext.get(r["path"].rstrip("/")):
            r["external"] = True
            if r.get("agent") not in ("working", "waiting"):
                r["agent"] = "working"  # every page guard (auto-run, auto-merge, Delete) keys on a working agent


from agent_sessions import (
    _CODEX_HEAD_CACHE as _CODEX_HEAD_CACHE,
    _claude_latest_session as _claude_latest_session,
    _codex_day_dirs as _codex_day_dirs,
    _codex_rollout_head as _codex_rollout_head,
    _explicit_session_id,
    _parse_ts_ms as _parse_ts_ms,
    _valid_session_id as _valid_session_id,
    add_sessions as add_sessions,
    agent_sessions as agent_sessions,
    created as created,
    harness_bin as harness_bin,
)

def resume_agent(ag, w=None):
    """The agent add_resume records: an outside one keeps only its state and `external` (no identity, so it never replaces
    the Basement session the button reattaches to). Any outside agent in the worktree w marks it, in any state: idle at its
    prompt it still holds its session, so the button never continues it beside itself (#364)."""
    out = {"state": ag.get("state")} if ag and ag.get("external") else ag
    ext = any(a.get("external") for a in [ag or {}, *((w or {}).get("agents") or [])])
    return {**(out or {}), "external": True} if ext else out


def add_resume(pucks, agents):
    """Each puck's `resume`, what its page's Basement button opens (last_agent.py): the last agent's own tmux session while it
    still runs there, else its harness to continue there. Records what's running now first: the ADE's agents and the app's
    Claude panes. Returns whether tmux answered (False: no session is listed, but one may well run)."""
    _shared = _current_shared()
    if isinstance(_shared, dict) and "tm_panes" in _shared:
        tm, is_agent, ok = _shared["tm_panes"]
    else:
        try:
            ab = importlib.import_module("ade_basement")
            tm, is_agent, ok = ab.panes(cmd=True), lambda t: ab.state(t) is not None, True
        except Exception:  # no tmux, or no server yet: nothing to attach to
            tm, is_agent, ok = [], lambda t: False, False
        if isinstance(_shared, dict):
            _shared["tm_panes"] = (tm, is_agent, ok)
    with contextlib.suppress(OSError):  # a read-only or full GREENLIGHT_HOME: the button falls back to what it knew
        last_agent.observe(agents, tm, is_agent)
    recs, now = last_agent.load(), dict(agents)  # now: the live agent (a puck's own may be the last scan's)
    running = agent_sessions(tm, [path for path, _ in agents])
    for p in pucks:
        p["agentSessions"] = running.get(p["path"], [])
        rec = recs.get(p["path"])
        ag = now.get(p["path"]) or {}  # busy: at work, waiting on you, or open outside our tmux (resume_agent's external)
        p["resume"] = last_agent.resume(rec, tm, busy=ag.get("state") in ("working", "waiting") or bool(ag.get("external")),
                                        created=created(p["path"]), binary=rec and harness_bin(rec["harness"]))
        if ag.get("external"):  # the Agents view's Connect waits for it too: never `--resume` its session beside it (#432)
            p["outside"] = True
        else:
            p.pop("outside", None)
    return ok



def basement_panes():
    """Live Basement tmux agent pane states ({session: {state, title}}), regardless of GREENLIGHT_ADE."""
    try:
        return importlib.import_module("ade_basement").pane_states()
    except Exception:
        return {}


def pane_events():
    """Pending Basement UI pane events (e.g. agent-initiated splits from `greenlight.py pane split`)."""
    try:
        return importlib.import_module("pane").drain_events(greenlight.STATE)
    except Exception:
        return []



def tree(path, every=False):
    """(ade, worktree) for a path, re-listed now so a stale id from the page can't name another tree. every: also every
    live row at that path (two hosts can share one)."""
    for name in ades():
        try:
            call = ade_call(name)
            ws = call("worktree", "ps", "--limit", "10000")["worktrees"]
        except Exception:
            continue
        rows = [w for w in ws if w.get("path") == path and not w.get("isArchived")]
        if rows:
            return (call, rows[0], rows) if every else (call, rows[0])
    import peers  # noqa: PLC0415
    raise LookupError(f"no workspace at {path}{peers.hint(path)}")


def _tree_info_shortstat(git_fn):
    base = git_fn("merge-base", "HEAD", "origin/HEAD").stdout.strip() or "HEAD"
    return git_fn("diff", "--shortstat", base).stdout


def tree_info(path):
    """The git facts the sidebar's menu shows and Delete checks: uncommitted files, commits no remote has, last commit."""
    git = lambda *a: subprocess.run(["git", "-C", path, *a], capture_output=True, text=True, timeout=20)
    st = git("status", "--porcelain", "--untracked-files=normal")
    if st.returncode:  # the page's Delete then forces past every risk: it must list the agent here, from this answer
        return {"error": (st.stderr.strip() or "not a git checkout")[:200], "outside": outside_agent(path)}
    def _safe_ports():
        try:
            return ports(path)
        except (OSError, subprocess.SubprocessError, ValueError):  # no tmux server or no lsof: no ports, not an error
            return []
    from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_last = pool.submit(lambda: git("log", "-1", "--format=%ct").stdout.strip())
        f_ahead = pool.submit(lambda: git("log", "--format=%h %s", "HEAD", "--not", "--remotes").stdout.splitlines())
        f_sh = pool.submit(_tree_info_shortstat, git)
        f_ports = pool.submit(_safe_ports)
        f_out = pool.submit(outside_agent, path)
        f_cmd = pool.submit(lambda: (repo_cfg(main_of(path)) or {}).get("teardown"))
        last, ahead, sh, lp, out_ag, cmd = f_last.result(), f_ahead.result(), f_sh.result(), f_ports.result(), f_out.result(), f_cmd.result()
    lines = st.stdout.splitlines()
    n = lambda w: int(m[1]) if (m := re.search(rf"(\d+) {w}", sh)) else 0
    # ports/dirty/unpushed as before; the rest is what Delete lists (first 20 files, 10 commits) and the port rows' process names
    return {"dirty": len(lines), "unpushed": len(ahead), "commit": int(last) * 1000 if last.isdigit() else None, "ports": [p for p, _ in lp],
            "procs": {str(p): c for p, c in lp}, "untracked": sum(l[:2] == "??" for l in lines), "files": [[l[:2].strip(), l[3:]] for l in lines[:20]],
            "commits": ahead[:10], "teardown": cmd if isinstance(cmd, str) else "", "outside": out_ag,
            "added": n("insertion"), "removed": n("deletion")}


def tree_session(path):
    """The Basement card's Connect: the worktree's agent session to resume in a new tab (add_sessions), of the harness the
    Basement last ran there (last_agent: not a deleted workspace's at the same path), else the newest of any. Only `tree info`
    asks (a card opening, Delete's pre-check), never the trees poll or tree_info's other callers (`rm`)."""
    rec, born = last_agent.load().get(path) or {}, created(path)
    ag = {"type": None if born and rec.get("used") and rec["used"] < born else rec.get("harness")}
    try:
        add_sessions([{"path": path, "agent": ag}], [(path, None)])
    except Exception:  # noqa: BLE001 - an unreadable session store hides Connect, never the card's facts
        return {}
    return {"session": {"id": ag["session_id"], "harness": ag.get("session_harness") or "", "bin": ag.get("session_bin") or ""}} if ag.get("session_id") else {}


def outside_agent(path):
    """cleanup.outside_agent, for the Basement's Delete: an agent outside Greenlight in the tree is a risk to confirm."""
    import cleanup
    if not native_in_use():
        return None
    p = external.real(path).rstrip("/")  # resolved, as the agents' folders are (a worktree may be listed through a symlink)
    try:  # nothing in or under it, of anyone's: no need for the worktree list (it costs git calls per worktree)
        found = external.agents(fresh=True, strict=True)
        near = [a for a in found
                if any(x and (x == p or x.startswith(p + "/")) for x in (external.real(a["cwd"]), a.get("pane") and external.real(a["pane"])))]
    except external.Unknown:
        return "an agent (the process check failed, so it can't be ruled out)"
    if not near:
        return None
    try:  # every worktree: our agents' ownership depends on the nested ones
        paths = [w["path"] for w in importlib.import_module("ade_basement").worktrees()]
    except Exception:  # noqa: BLE001 - without the list it can't be ruled out: say so, Delete asks first
        return "an agent (the worktree list failed, so it can't be ruled out)"
    # the scan above, not a second one: it began after the page asked, and a removal re-checks afresh right before
    # it deletes (ade_basement.remove → outside(idle_ok=True)); a second full scan here doubled a burst's ps and lsof
    return cleanup.outside_agent(path, paths=paths, found=found)


def tree_rm(path, force=False, teardown=""):
    """Remove the worktree (never its branch). Refuses the main checkout always, and, unless forced, a pinned or dirty
    tree or one with commits no remote has. The repo's teardown runs in it first when the page named it (as tree_new's setup)."""
    call, w = tree(path)
    if w.get("isMainWorktree"):
        return {"error": "the repo's main checkout is never removed"}
    info = tree_info(path)
    risks = [*(["it's pinned"] if w.get("isPinned") else []), *([info["error"]] if "error" in info else []),
             *([f"{info['dirty']} uncommitted file{'s' * (info['dirty'] != 1)}"] if info.get("dirty") else []),
             *([f"{info['unpushed']} commit{'s' * (info['unpushed'] != 1)} no remote has (the local branch keeps them)"] if info.get("unpushed") else []),
             # tree_info's fresh check; it returns early (no "outside") when git status fails: ask here then
             *([f"{ext} runs in it outside Greenlight"] if (ext := info["outside"] if "outside" in info else outside_agent(path)) else [])]
    if risks and not force:
        return {"risks": risks}
    warn = None
    if teardown:  # a failed teardown doesn't stop the delete; the page toasts why
        if teardown != (repo_cfg(main_of(path)) or {}).get("teardown"):
            warn = "Teardown skipped: the repo's .greenlight.json changed"
        elif err := hook(teardown, path):
            warn = f"Teardown failed ({err}); deleted anyway"
    # ponytail: only Orca and the Basement honour --force; the other git-backed ADEs still refuse a dirty tree, and that error reaches the page
    call("worktree", "rm", "--worktree", f"id:{w.get('worktreeId') or w['id']}", *(["--force"] if force else []), *page_hooks(call))
    return {"ok": True, **({"warn": warn} if warn else {})}


def page_hooks(call):
    """The native backend's own (trusted) setup/teardown off: the page showed this one and the user chose, above."""
    return ["--hooks", "off"] if call is ade_call("native") else []


def tree_goal(path, goal):
    call, w, twins = tree(path, every=True)
    goal = " ".join(goal.split())[:500]
    call("worktree", "set", "--worktree", f"id:{w.get('worktreeId') or w['id']}", "--comment", goal)
    if native_in_use() and call is not ade_call("native") and greenlight.is_local(local_twin(w, twins)):  # this machine's
        ade_common.set_goal(path, goal)  # checkout of the same project: the native scan reads goals.json
    return {"ok": True}


def _safe_mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _encode_thumb_cached(rp: Path, mime: str) -> tuple[dict[str, str], tuple[str, int, int, int, int]] | None:
    st = rp.stat()
    if st.st_size > 512 * 1024:
        return None
    skey = diag.stat_key(rp, st)
    pk = str(rp)
    with _CACHE_LOCK:
        hit = _THUMB_CACHE.get(pk)
        if hit and hit[0] == skey:
            return hit[1], (rp.stem, *skey)
    b64 = base64.b64encode(rp.read_bytes()).decode("ascii")
    item = {"label": rp.stem, "data_uri": f"data:{mime};base64,{b64}"}
    with _CACHE_LOCK:
        if len(_THUMB_CACHE) >= 128:
            _THUMB_CACHE.clear()
        _THUMB_CACHE[pk] = (skey, item)
    return item, (rp.stem, *skey)


def _verify_thumbs_with_hash(ws_path, verify_rec=None, limit=4) -> tuple[list[dict[str, str]], str]:
    """Load up to `limit` base64 image thumbnails strictly under $GREENLIGHT_HOME/verify plus a content/stat hash."""
    import ios

    verify_root = (greenlight.STATE / "verify").resolve()
    candidates: list[Path] = []
    if isinstance(verify_rec, dict):
        candidates.extend(Path(s.strip()) for s in (verify_rec.get("screenshots") or []) if isinstance(s, str) and s.strip())
    if ws_path:
        slug = ios.workspace_slug(ios.canonical_ws_path(ws_path))
        for plat in ("ios", "macos", "web"):
            d = verify_root / plat / slug
            with contextlib.suppress(OSError):
                if d.is_dir():
                    candidates.extend(sorted(d.glob("*.png"), key=_safe_mtime, reverse=True))
    mime_map = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
    out: list[dict[str, str]] = []
    sigs: list[tuple[str, int, int, int, int]] = []
    seen: set[Path] = set()
    for p in candidates:
        if len(out) >= limit:
            break
        try:
            rp = p.resolve()
            if not rp.is_relative_to(verify_root) or rp in seen or not rp.is_file():
                continue
            mime = mime_map.get(rp.suffix.lower())
            if not mime:
                continue
            enc = _encode_thumb_cached(rp, mime)
            if not enc:
                continue
            seen.add(rp)
            out.append(enc[0])
            sigs.append(enc[1])
        except OSError:
            continue
    th = hashlib.sha1(json.dumps(sigs).encode()).hexdigest()[:12] if sigs else ""
    return out, th


def _verify_thumbs(ws_path, verify_rec=None, limit=4):
    """Load up to `limit` base64 image thumbnails strictly under $GREENLIGHT_HOME/verify for Center/Basement preview."""
    return _verify_thumbs_with_hash(ws_path, verify_rec=verify_rec, limit=limit)[0]


def _preview_error(out: dict) -> str:
    if out.get("error"):
        return str(out["error"])
    errs = out.get("errors") or []
    if errs and isinstance(errs[0], dict):
        e0 = errs[0]
        loc = f"{e0['file']}:{e0['line']}: " if e0.get("file") else ""
        return f"{loc}{e0.get('message', 'build failed')}"[:300]
    return f"action failed ({out.get('error_count', 0)} errors)"


def tree_preview(path, payload_text=""):
    """Live Apple app preview actions for the Basement drawer: status, run, snap, stop, appearance."""
    import ios
    import macos_app

    try:
        req = json.loads(payload_text) if payload_text.strip() else {}
    except ValueError:
        req = {}
    if not isinstance(req, dict):
        req = {}
    action = str(req.get("action") or "status").strip().lower()
    ios_info = ios.inspect_project(path)
    mac_info = macos_app.inspect_project(path)
    want_plat = str(req.get("platform") or "").strip().lower()
    if want_plat not in ("ios", "macos"):
        want_plat = "ios" if ios_info.get("is_ios") else "macos" if mac_info.get("is_macos") else "none"
    res: dict = {"ok": True, "action": action, "platform": want_plat, "is_ios": bool(ios_info.get("is_ios")),
                 "is_macos": bool(mac_info.get("is_macos")),
                 "scheme": (ios_info if want_plat == "ios" else mac_info).get("scheme") or Path(path).name,
                 "device": ios_info.get("device") if want_plat == "ios" else "macOS Desktop",
                 "sim_udid": ios_info.get("sim_udid") or "", "bundle_id": (ios_info if want_plat == "ios" else mac_info).get("bundle_id") or "",
                 "isolated_bundle_id": mac_info.get("isolated_bundle_id") or ""}
    if want_plat == "none":
        res["shots"] = _verify_thumbs(path)
        return res
    out: dict | None = None
    if action == "run":
        out = ios.run_app(path) if want_plat == "ios" else macos_app.run_app(path)
        res.update({k: out[k] for k in ("ok", "error", "crashes", "sim_udid", "bundle_id") if k in out})
    elif action == "snap":
        out = ios.snap_matrix(path) if want_plat == "ios" else macos_app.snap_windows(path)
        res.update({k: out[k] for k in ("ok", "error", "evidence") if k in out})
    elif action == "stop":
        out = ios.sim_action("shutdown", path) if want_plat == "ios" else macos_app.stop_app(path)
        res.update({k: out[k] for k in ("ok", "error") if k in out})
    elif action == "appearance" and want_plat == "ios":
        mode = str(req.get("mode") or "dark").lower()
        out = ios.ui_action("appearance", path, {"mode": mode})
        if out.get("ok"):
            ios.snap_matrix(path, variants=[mode], name="preview")
        res.update({k: out[k] for k in ("ok", "error", "appearance") if k in out})
    if out and out.get("ok") is False and not res.get("error"):
        res["error"] = _preview_error(out)
    res["shots"] = _verify_thumbs(path)
    crash_bid = mac_info.get("isolated_bundle_id") or "" if want_plat == "macos" else ios_info.get("bundle_id") or ""
    res.setdefault("crashes", ios.find_crashes(path, bundle_id=crash_bid, since_mins=60).get("crashes", [])[:5])
    return res


def native_in_use():
    try:
        return ade.is_native()
    except RuntimeError:
        return False


CFG = ".greenlight.json"  # in a repo's main checkout: {"name", "look", "host", "hosts"}, its project in the terminal (README)


def repo_cfg(path):
    """The checkout's .greenlight.json; None when it's missing, a symlink, over 8 KB or not a JSON object."""
    if not path:
        return None
    return _read_cached_json_file(Path(path) / CFG, max_bytes=8192, no_symlink=True)


def tree_cfg(path, text):
    """Save to repo: write the main checkout's .greenlight.json (you commit it)."""
    _, w = tree(path)
    if not w.get("isMainWorktree"):
        return {"error": "only a repo's main checkout holds .greenlight.json"}
    try:
        o = json.loads(text)
    except ValueError:
        o = None
    if not isinstance(o, dict):
        return {"error": "not a JSON object"}
    f = Path(path) / CFG
    if f.is_symlink():
        return {"error": "refusing to overwrite symlink .greenlight.json"}
    encoded = json.dumps(o, indent=2) + "\n"
    if len(encoded.encode()) > 8192:
        return {"error": ".greenlight.json must be 8 KB or less"}
    f.write_text(encoded)
    return {"ok": True, "cfg": o}


BRANCH_RE = re.compile(r"\w[\w./-]{0,99}")


def main_of(path):
    """The main checkout of path's repo (where .greenlight.json lives), or None if undetermined."""
    return ade_common.git_info(path)["repoId"] or None


def hook(cmd, path):
    """.greenlight.json's setup or teardown, as the page showed it: one shell command, run in the worktree (trust.run_hook,
    the headless hooks' runner too). None when it passed, else why not."""
    return trust.run_hook(cmd, path)


def local_twin(w, twins):
    """This machine's row of twins (worktrees at one path on several hosts) for the same project as w, else w. The
    same project by Orca's projectId when its setups say, else by repo name (placement.local_repo's rule)."""
    proj = {x.get("repoId"): x.get("projectId") for x in greenlight.project_setups(tries=1) or []}
    def same(x):
        mine = proj.get(w.get("repoId"))
        return proj.get(x.get("repoId")) == mine if mine else x.get("repo") == w.get("repo")
    return next((x for x in twins if greenlight.is_local(x) and same(x)), w)


def _launch_available(launch, agent, pick=None, fallback_order=None, defer_agent=None):
    """Start a workspace agent on a configured model with quota left."""
    chain = workspace_chain(pick or (agent, None, None))
    if fallback_order:
        ranks = {name: i for i, name in enumerate(fallback_order)}
        ordered = sorted(chain[1:] if pick else chain,
                         key=lambda item: (item[0] == defer_agent, ranks.get(item[0], len(ranks))))
        chain = [chain[0], *ordered] if pick else ordered  # a saved pick leads; after its failure the builder is last
    ready = harness.available_fallbacks(chain)
    error = "All configured workspace models are at their usage limits."
    for i, (engine, model, effort) in enumerate(ready):
        try:
            result = launch(engine, model, effort, retry=i > 0)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
            error = str(e)[:300]
            failure = str(e).removeprefix("orca agent launch: ")
            why = harness.fallback_reason(failure, missing=isinstance(e, FileNotFoundError))
            if why == "rate_limit":
                harness.record_limit(engine, failure, model=model)
                ready[i + 1:], _ = harness.order_by_availability(ready[i + 1:])
            if not why or i + 1 == len(ready):
                break
            next_engine, next_model, _ = ready[i + 1]
            harness.emit_fallback(engine, next_engine, next_model, why)
        else:
            return engine, result
    return None, {"error": error}


def _tree_new_launch(call, w, new, wid, goal, gate):
    """Start the default harness for tree_new: in Basement's tmux for local worktrees (even under Orca), else via the ADE."""
    agent = (greenlight.CONFIG.get("agents") or ["claude"])[0]
    prompt = (goal + (gate or {}).get("brief", "") + PUSH_RULE
              + f"\n\nIf you implement code, run its tests with `python3 {Path(lifestage.__file__).resolve()} selftest -- <the test command>` "
                "in this worktree before opening a draft PR, so the self-test is on record.") if goal else ""
    if greenlight.is_local(w):
        def launch(engine, model, effort, **_):
            return importlib.import_module("ade_basement").launch(
                new, engine, prompt, **{k: v for k, v in (("model", model), ("effort", effort)) if v},
            )
        return _launch_available(launch, agent)[1]
    if not wid:
        found: dict = next((x for x in call("worktree", "ps", "--limit", "10000")["worktrees"]
                            if x.get("path") == new and x.get("repoId") == w["repoId"]), {})
        wid = found.get("worktreeId") or found.get("id")
    if not wid:
        return {"warn": "The workspace was made, but its ID couldn't be found; no agent started"}
    def launch_remote(engine, model, effort, **_):
        return call("agent", "launch", "--agent", engine, "--worktree", f"id:{wid}",
                    *(["--prompt", prompt] if goal else []), *launch_flags((engine, model, effort)))
    return _launch_available(launch_remote, agent)[1]


def tree_new(path, o):
    """The sidebar's New workspace: branch `name` off `base` as a worktree of path's repo, made by the ADE that holds path;
    then the repo's setup command in it, then the default agent on the goal in Basement's tmux. Setup runs only when the
    page showed it (o.setup) and the file still says the same: a repo can't slip a new command in between."""
    name, base = str(o.get("name") or "").strip(), str(o.get("base") or "").strip()
    if not BRANCH_RE.fullmatch(name) or ".." in name or base and (not BRANCH_RE.fullmatch(base) or ".." in base):
        return {"error": "a branch name is letters, digits, and . _ - /"}
    goal = str(o.get("goal") or "").strip()[:500]
    gate = preflight(goal, "", o) if o.get("agent") and goal else None
    if gate and gate["pause"]:  # 1.3: ask before anything is made, so a dismissed question leaves nothing behind
        return paused(gate)
    call, w, twins = tree(path, every=True)
    if native_in_use() and call is not ade_call("native") and greenlight.is_local(local_twin(w, twins)) and (main := main_of(path)):
        call, w = ade_call("native"), {**w, "repoId": main}  # native: a new workspace is Greenlight's own, whoever lists the repo
        # (this machine's checkout of the same project only; a repo only on another of Orca's hosts, or a different
        # project at the same path here, is made by Orca on that host, as before)
    if call is greenlight.orca_cli and len(twins) > 1:  # the page sends a path, not a host, and shows its first row (w):
        w = local_twin(w, twins)  # of several, this machine's checkout of that same project
    args = ["worktree", "create", "--repo", f"id:{w['repoId']}", "--name", name,
            *(["--base-branch", base] if base else []), *(["--comment", goal] if goal else []), *page_hooks(call)]
    if call is greenlight.orca_cli:  # Orca's own CLI skips greenlight.orca: placed the same way; the row is the user's
        # pick when it's the only one there, or this machine's; else it's checked like any create
        args, why = greenlight.place_here(args, picked=len(twins) == 1 or greenlight.is_local(w))
        if why:
            return {"error": why}
    res = call(*args)
    made = res.get("worktree") or {}
    if not made.get("path"):  # ponytail: Orca's create answer isn't pinned down here; find it by branch instead
        made = next((x for x in call("worktree", "ps", "--limit", "10000")["worktrees"]
                     if x.get("repoId") == w["repoId"] and
                     ((b := (x.get("branch") or "").removeprefix("refs/heads/")) == name or b.endswith("/" + name))), {})
    new, wid = made.get("path"), made.get("worktreeId") or made.get("id")
    if not new:
        return {"error": "the worktree was made but its folder didn't come back; refresh the sidebar"}
    cmd = (repo_cfg(main_of(path)) or {}).get("setup")
    if isinstance(cmd, str) and o.get("setup") and o["setup"] == cmd and (err := hook(cmd, new)):
        return {"ok": True, "path": new, "repo": path, "warn": f"Setup failed ({err}); no agent started"}
    out = {"ok": True, "path": new, "repo": path}  # repo: the checkout it was asked for, so the page files the new row under that repo's project at once
    if o.get("agent"):
        r = _tree_new_launch(call, w, new, wid, goal, gate)
        if r.get("warn"):
            out["warn"] = r["warn"]
        elif r.get("error"):
            out["warn"] = f"The workspace was made, but its agent didn't start: {str(r['error'])[:200]}"
        if gate:
            lifestage.save("preflight", new, gate["record"])
        if s := (r.get("terminal") or {}).get("session"):
            out["session"] = s  # a Basement-made agent: the page opens a tab on its tmux session
    return out


DIFF_CAP = 300_000  # chars of patch: the answer is one JSON line back over ssh


def _untracked_patch(rel: str, mode: str, raw: bytes) -> tuple[int, str]:
    """git diff --no-index's text patch for a new file: lines split on \n only (a \r or \f stays in its line)."""
    lines = raw.split(b"\n")
    if raw.endswith(b"\n"):
        lines.pop()
    n = len(lines)
    body = "".join(f"+{ln.decode('utf-8', errors='replace')}\n" for ln in lines)
    no_nl = "\\ No newline at end of file\n" if not raw.endswith(b"\n") else ""
    rng = "1" if n == 1 else f"1,{n}"
    return n, f"diff --git a/{rel} b/{rel}\nnew file mode {mode}\n--- /dev/null\n+++ b/{rel}\n@@ -0,0 +{rng} @@\n{body}{no_nl}"


def _untracked_diff(root: Path, rel: str, want_patch: bool) -> tuple[str, str, str]:
    """Compute numstat (add, del) and optional unified diff for one untracked file in pure Python (zero git forks), as
    git diff --no-index shows it: a symlink is its target path (mode 120000, never followed), an executable is 100755."""
    fp = root / rel
    try:
        st = fp.lstat()
        if stat.S_ISLNK(st.st_mode):
            n, patch = _untracked_patch(rel, "120000", os.fsencode(os.readlink(fp)))
            return str(n), "0", patch if want_patch else ""
        size = st.st_size
    except OSError:
        return "0", "0", ""
    if size == 0:
        return "0", "0", ""
    mode = "100755" if st.st_mode & 0o111 else "100644"
    binary = f"diff --git a/{rel} b/{rel}\nnew file mode {mode}\nBinary files /dev/null and b/{rel} differ\n" if want_patch else ""
    if size > DIFF_CAP:
        try:
            with fp.open("rb") as fh:
                head = fh.read(8192)
                if b"\x00" in head:
                    return "-", "-", binary
                lines = head.count(b"\n")
                last = head[-1:]
                while chunk := fh.read(65536):
                    lines += chunk.count(b"\n")
                    last = chunk[-1:]
            if last != b"\n":
                lines += 1
        except OSError:
            return "0", "0", ""
        return str(lines), "0", f"diff --git a/{rel} b/{rel}\nnew file\n(file exceeds diff size limit)\n" if want_patch else ""
    try:
        raw = fp.read_bytes()
    except OSError:
        return "0", "0", ""
    if b"\x00" in raw[:8192]:
        return "-", "-", binary
    n, patch = _untracked_patch(rel, mode, raw)
    return str(n), "0", patch if want_patch else ""


def tree_diff(path, mode):
    """The Diff dialog: uncommitted changes (mode head), or everything the branch changes from where it left the default branch."""
    git = lambda *a: subprocess.run(["git", "-C", path, *a], capture_output=True, text=True, timeout=30)
    base, label = "HEAD", "HEAD"
    if mode == "branch":  # ponytail: origin's default branch, else the usual names; a stacked branch diffs against the trunk
        for r in ("origin/HEAD", "origin/main", "origin/master", "origin/develop"):
            if b := git("merge-base", "HEAD", r).stdout.strip():
                base, label = b, git("rev-parse", "--abbrev-ref", r).stdout.strip().removeprefix("origin/") or r  # origin/HEAD names main
                break
        else:
            return {"error": "no origin/HEAD, main, master or develop to compare with"}
    num = git("diff", "--numstat", base)
    if num.returncode:
        return {"error": (num.stderr.strip() or "not a git checkout")[:200]}
    from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_patch = pool.submit(lambda: git("diff", "--no-color", "--no-ext-diff", base).stdout)
        f_ns = pool.submit(lambda: git("diff", "--name-status", base).stdout)
        f_ls = pool.submit(lambda: git("ls-files", "-z", "--others", "--exclude-standard").stdout)
        f_head = pool.submit(lambda: git("rev-parse", "HEAD").stdout.strip()[:40])
        patch_parts = [f_patch.result()]
        ns_out, ls_out, head = f_ns.result(), f_ls.result(), f_head.result()
    patch_len = len(patch_parts[0])
    files = [[f, a, d] for a, d, f in (l.split("\t", 2) for l in num.stdout.splitlines())]  # path, +, − ("-" = binary)
    kind = {x[-1]: x[0][0] for x in (l.split("\t") for l in ns_out.splitlines()) if len(x) > 1}  # M A D R…
    root = Path(path)
    # an agent's new files are untracked, which `git diff` never shows; computed in pure Python (zero per-file git forks)
    for f in [x for x in ls_out.split("\0") if x][:100]:
        a, d, chunk = _untracked_diff(root, f, patch_len <= DIFF_CAP)
        files.append([f, a, d])
        kind[f] = "U"
        if chunk:
            patch_parts.append(chunk)
            patch_len += len(chunk)
    patch = "".join(patch_parts)
    renamed = lambda f: re.sub(r"\{[^{}]* => ([^{}]*)\}", r"\1", f).split(" => ")[-1].replace("//", "/")  # numstat's dir/{old => new}  # noqa: E731
    return {"mode": mode, "base": label, "head": head, "files": files, "status": [kind.get(f) or kind.get(renamed(f), "M") for f, _, _ in files], "patch": patch[:DIFF_CAP], "cut": len(patch) > DIFF_CAP}


FEEDBACK_MAX = 8000  # chars of review notes: a message, not a document
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?")  # CSI and OSC sequences, whole


def _agent_term(w, ag):
    """The terminal handle of the workspace's live agent: its own pane, else its newest agent terminal; None when none is open."""
    pane = (ag or {}).get("paneKey")
    terms = [t for t in greenlight.orca("terminal", "list", "--limit", "10000")["terminals"]
             if t.get("worktreeId") == w["worktreeId"]
             and (f'{t.get("tabId")}:{t.get("leafId")}' == pane if pane else t.get("agentIdentity"))]
    return max(terms, key=lambda t: t.get("lastOutputAt") or 0)["handle"] if terms else None


def _notes_build(w, ag):
    """Notes typed into a live agent's pane on the verified step: it edits, so it built the MR (orchestrate.last_builder),
    and the next fresh verifier runs on another agent. Fails open: the notes are already sent."""
    with contextlib.suppress(Exception):
        row = _scanned_row_for(worktree_id=w["worktreeId"])
        agent = greenlight.canonical_agent(ag.get("agentType"))
        if row and agent and (row.get("next") or {}).get("step") == "verified":
            ws_state.record_activity(row.get("card") or row["name"], ws_state.started_line("notes", agent, "notes"),
                                     kind="attempt", step="verified", sha=(row.get("mr") or {}).get("sha") or "",
                                     agent=agent, role="build")


def feedback(path, text):
    """The Diff's review notes for the workspace's agent, never the clipboard: typed into its live pane (at its prompt, or
    queued behind its turn while it works), else a new agent launched with them (run) when none is live. Refuses while the
    agent waits on a question (the notes would answer it) or has unsent text in its input box."""
    lines = [" ".join(str(_strip_ctrl(ANSI_RE.sub("", x))).split()) for x in str(text or "").splitlines()]
    lines = [x for x in lines if x]
    if not lines:
        return {"error": "no notes to send"}
    n = sum(x.startswith("- ") for x in lines) or 1
    w, ag = next(((w, ag) for w, ag in live_agents().values() if w.get("path") == path and not w.get("isArchived")), (None, None))
    if not w:
        return {"error": f"no workspace at {path}"}
    ag = ag or {}
    state = ag.get("state")
    if state == "waiting":
        return {"error": "its agent is waiting on an answer; answer it first, then send the notes"}
    h = _agent_term(w, ag) if state in ("working", "done") and not ag.get("external") else None
    if h:
        rd = greenlight.orca("terminal", "read", "--terminal", h, "--limit", "60")["terminal"]
        if (rd.get("draft") or "").strip():
            return {"error": "there's unsent text in that agent's input box; send the notes from its workspace"}
        greenlight.orca("terminal", "send", "--terminal", h, "--text", " ".join(lines)[:FEEDBACK_MAX], "--enter")  # one line: a newline submits
        _notes_build(w, ag)
        hf = greenlight.history_file(w["displayName"])
        hf.parent.mkdir(parents=True, exist_ok=True)
        with hf.open("a") as f:
            f.write(f"- {time.strftime('%Y-%m-%d %H:%M')} you sent its agent {n} review note{'s' * (n != 1)} from the Diff\n")
        return {"ok": True, "via": "pane", "queued": state == "working", "notes": n}
    r = run(w["displayName"], "\n".join(lines)[:FEEDBACK_MAX], worktree_id=w["worktreeId"], kind="review", source="notes")  # it edits
    return {**r, "via": "launch", "notes": n} if r.get("ok") else r


def tree_hold(path, on):
    """The page's Hold toggle: a merge hold in the goal (greenlight never merges a held MR), added as "(hold)" or taken out."""
    _, w = tree(path)
    goal = " ".join((w.get("comment") or "").split())
    if on and not greenlight.HOLD_RE.search(goal):
        goal = f"{goal[:493].rstrip()} (hold)".strip()
    elif not on:
        goal = " ".join(re.sub(r"\(\s*\)", "", greenlight.HOLD_RE.sub("", goal)).split())
    goal = goal[:500]
    return {**tree_goal(path, goal), "goal": goal, "hold": bool(greenlight.HOLD_RE.search(goal))}


def listeners(lsof):
    """`lsof -Fpcn` output → {pid: (command, {port})}."""
    out: dict = {}
    pid, cmd = None, ""
    for l in lsof.splitlines():
        if l[:1] == "p":
            pid, cmd = int(l[1:]), ""
        elif l[:1] == "c":
            cmd = l[1:]
        elif l[:1] == "n" and pid and (port := l.rpartition(":")[2]).isdigit():
            out.setdefault(pid, (cmd, set()))[1].add(int(port))
    return out


def under(pairs, roots):
    """pids in the process trees under roots, from (pid, ppid) pairs."""
    kids: dict = {}
    seen, todo = set(), list(roots)
    for p, pp in pairs:
        kids.setdefault(pp, []).append(p)
    while todo:
        p = todo.pop()
        if p not in seen:
            seen.add(p)
            todo += kids.get(p, [])
    return seen


def ports(path):
    """[(port, command)] listening from processes started in this worktree's Basement terminals (tmux panes whose folder is in it)."""
    run = lambda *a: subprocess.run(a, capture_output=True, text=True, timeout=10).stdout
    sock = os.environ.get("GREENLIGHT_TMUX_SOCKET") or "greenlight"
    tmux = bins.find("tmux") or "tmux"
    roots = [int(pid) for pid, _, cwd in (l.partition(" ") for l in run(tmux, "-L", sock, "list-panes", "-a", "-F",
             "#{pane_pid} #{pane_current_path}").splitlines()) if pid.isdigit() and (cwd == path or cwd.startswith(path + "/"))]
    if not roots:
        return []
    pids = under([tuple(map(int, l.split())) for l in run("ps", "-A", "-o", "pid=,ppid=").splitlines() if len(l.split()) == 2], roots)
    # ponytail: lsof on both (Linux shows your own processes without root); `ss -ltnp` if a host lacks lsof
    return sorted({(p, c[:40]) for pid, (c, ps) in listeners(run("lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpcn")).items() if pid in pids for p in ps})


def safe(name):
    return re.sub(r"[^\w.@+-]", "_", name)


def _write_json(path, obj):
    """Write JSON atomically so concurrent dash.py processes never leave a torn or trailing-byte file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False) as tf:
            tmp = Path(tf.name)
            json.dump(obj, tf)
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def record(pucks):
    """Append a history line per puck whose (state, step, owner) moved since the last tick."""
    DASH.mkdir(parents=True, exist_ok=True)
    f = DASH / "state.json"
    loaded = _read_cached_json_file(f)
    prev = loaded if isinstance(loaded, dict) else {}
    cur = {}
    for p in pucks:
        sig = [p["state"], p["step"], p["owner"]]
        cur[p["name"]] = sig
        prev_sig = prev.get(p["name"])
        if isinstance(prev_sig, list) and len(prev_sig) == 3 and prev_sig != sig:
            with open(DASH / f"{safe(p['name'])}.jsonl", "a") as h:
                h.write(json.dumps({"ts": int(time.time()), "from": prev_sig, "to": sig, "action": p["action"][:200]}) + "\n")
    if loaded is None or prev != cur:
        _write_json(f, cur)


def history(name):
    hf = greenlight.history_file(name)
    try:
        hlines = hf.read_text().splitlines() if hf.exists() else []
    except OSError:
        hlines = []
    notes = [{"ts": m[1], "text": m[2]} for line in hlines if (m := HIST_RE.match(line))]
    moves = []
    jf = DASH / f"{safe(name)}.jsonl"
    try:
        jlines = jf.read_text().splitlines() if jf.exists() else []
    except OSError:
        jlines = []
    for line in jlines:
        try:
            e = json.loads(line)
            moves.append({"ts": time.strftime("%Y-%m-%d %H:%M", time.localtime(e["ts"])),
                          "text": f"{e['from'][0]} → {e['to'][0]} ({e['to'][1]}/{e['to'][2]}): {e['action']}", "state": e["to"][0]})
        except (ValueError, KeyError, IndexError, TypeError):
            continue
    return sorted(notes + moves, key=lambda e: e["ts"], reverse=True)[:60]


def git_facts(path):
    try:
        out = subprocess.run(["git", "-C", path, "log", "-15", "--format=@%h\t%cI\t%s", "--numstat"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    commits: list = []
    files: dict = {}
    for line in out.splitlines():
        if line.startswith("@"):
            h, ts, subj = line[1:].split("\t", 2)
            commits.append({"sha": h, "ts": ts[:16].replace("T", " "), "subject": subj})
        elif line.count("\t") == 2:
            a, d, p = line.split("\t")
            f = files.setdefault(p, {"path": p, "add": 0, "del": 0})
            f["add"] += int(a) if a.isdigit() else 0
            f["del"] += int(d) if d.isdigit() else 0
    return {"commits": commits, "files": sorted(files.values(), key=lambda f: -(f["add"] + f["del"]))[:12]}


def mr_facts(project, iid, forge="gitlab"):
    try:
        mr = greenlight.mr_details(project, iid, forge)
        jobs = [{k: c[k] for k in ("name", "stage", "status")} for c in mr.get("_checks", [])]  # GitHub: the head commit's checks
        if (pl := mr.get("head_pipeline")) and pl.get("id"):
            jobs = [{"name": j["name"], "stage": j["stage"], "status": j["status"]}
                    for j in greenlight.gl_all(f"projects/{greenlight.pid(project)}/pipelines/{pl['id']}/jobs?scope[]=failed&scope[]=success&scope[]=running&scope[]=pending")]
        return {"pipeline": (mr.get("head_pipeline") or {}).get("status"), "pipeline_url": (mr.get("head_pipeline") or {}).get("web_url"),
                "jobs": jobs[:60], "unresolved": len(greenlight.unresolved(mr)), "approved_by": mr.get("_approved_by", []),
                "conflicts": mr.get("has_conflicts"), "milestone": (mr.get("milestone") or {}).get("title"),
                "updated": mr.get("updated_at"), "labels": mr.get("labels", [])}
    except Exception as e:
        return {"error": str(e)[:200]}


def facts(name):
    snap = snapshot(full=True, only_name=name)
    p = next((p for p in snap["pucks"] if p["name"] == name), None)
    if not p:
        raise SystemExit(json.dumps({"error": f"no workspace {name}"}))
    f = {"puck": p, "history": history(name), "git": git_facts(p["path"])}
    try:
        card = ws_state.load(ws_state.current_key(name))
        if card.get("failed_approaches"):
            f["failed_approaches"] = card["failed_approaches"][:5]
    except (OSError, ValueError, SystemExit):
        pass
    if p["mr"] and p["mr"].get("iid") and p["mr"].get("state") == "opened":
        f["mr_live"] = mr_facts(p["project"], p["mr"]["iid"], p["mr"].get("forge") or "gitlab")
    if p["mr"] and p["mr"].get("iid"):  # the verify step's receipt, live (the snapshot's is as of the last scan)
        vs = greenlight.verify_status(p["project"], p["mr"]["iid"], p["mr"].get("sha"))
        if isinstance(vs, dict):
            thumbs = _verify_thumbs(p.get("path") or "", vs)
            if thumbs:
                vs = {**vs, "thumbs": thumbs}
        f["verify"] = vs
    return f


def design(f, model=None, effort="low", fallbacks=None):
    pick = lambda ks: "\n".join(f"- {k} {CATALOG[k][0]}: {CATALOG[k][1].removeprefix('P ')}" for k in ks)
    prompt = (
        "You pick the Insights for one workspace's page in a developer's Mac app. The page already shows, as fixed parts: "
        "the MR title and goal, the current step and next action, all lifecycle steps, the agent and its last message, "
        "pipeline status, conflicts, unresolved threads, approvals, milestone, labels, links, history and commits. "
        "NEVER repeat any of those. Insights add what they don't say: e.g. CI jobs as a grid, where the diff is as a stack, "
        f"commit cadence as a spark, one non-obvious finding as a note. Tone is one of {TONES}.\n"
        f"Tile widgets:\n{pick(TILES)}\nWide panel widgets:\n{pick(WIDE)}\n"
        f"Puck widgets (fit inside a small hex on the overview):\n{pick(k for k, v in CATALOG.items() if v[1].startswith('P '))}\n\n"
        "Return ONLY JSON, no prose: {\"puck\": {\"widget\": w, \"props\": {...}}, "
        "\"tiles\": [{\"widget\": w, \"title\": 2-4 words, \"props\": {...}}], \"wide\": {\"widget\": w, \"title\": 2-4 words, \"props\": {...}} or null}.\n"
        "0 to 3 tiles, most useful first. Fewer is better than filler. Build every value from the facts; never invent data.\n\nFacts:\n"
        + json.dumps(f)[:30000])
    answer = ask(prompt, model, effort, fallbacks=fallbacks, slot="page")
    m = re.search(r"\{.*\}", answer, re.S)
    if not m:
        raise ValueError("designer returned no layout")
    return validate(json.loads(m[0]))


def ask(prompt, model, effort, fallbacks=None, slot=None, timing=None):
    """One headless answer from the harness `model` names (harness.route: claude-*, gpt-*, gemini-*, <harness>:<model>);
    an id that names none, or no model, runs on config llm_harness.
    Runs toolless/sandboxed in an empty tempdir so untrusted PR/commit/agent text cannot execute tools.
    A failed run answers "", so an error a CLI prints on stdout never becomes a suggestion sent to an agent as its task.
    timing: a dict harness.ask fills with the run's stages (numbers only)."""
    return harness.ask(prompt, model=model, effort=effort, default=greenlight.CONFIG["llm_harness"],
                       fallbacks=fallbacks, slot=slot, **({"timing": timing} if timing is not None else {}))


def suggest(name, model=None, effort="low", fallbacks=None):
    """The console drawer's ghost prompt: greenlight's next step, written as a task for an agent in that workspace.
    Cached under the puck's suggest_key (what the step is written from), so a state the agent's comings and goings flip
    reuses it. A `suggest` span times the stages: the snapshot, the facts, the model run (harness.ask's timing)."""
    with diag.span("suggest", ws_h=diag.h(name)) as sp:
        t = time.monotonic()
        p = next((p for p in snapshot(full=True, only_name=name)["pucks"] if p["name"] == name), None)  # full: the agent's whole last message
        sp["snap_secs"] = time.monotonic() - t
        if not p:
            sp["op"] = "gone"
            return {"name": name, "error": f"no workspace {name}"}
        cache, s, key = DASH / "suggest" / f"{safe(name)}.json", p["sig"], p.get("suggest_key") or p["sig"]
        cached = cached_suggest(name)
        if fresh_suggest(cached, p):
            sp["op"] = "hit"
            if "key" not in cached and p.get("suggest_key"):  # an entry from before suggest_key: keyed from now on
                with contextlib.suppress(OSError):
                    _write_json(cache, cached | {"key": key})
            return cached | {"sig": s, "key": key}  # the state's sig: the pages match it to the puck in hand
        t = time.monotonic()
        prompt = suggest_prompt(p, suggest_facts(p))
        sp["facts_secs"], sp["prompt_chars"] = time.monotonic() - t, len(prompt)
        timing: dict = {}
        t = time.monotonic()
        label, text = split_label(ask(prompt, model, effort, fallbacks=fallbacks, slot="suggest", timing=timing))
        sp.update(timing, ask_secs=time.monotonic() - t)
        if not text:  # the model run failed: an error makes the card's button a retry instead of "Please wait…" for this state
            sp["op"] = "failed"
            return {"name": name, "sig": s, "key": key,
                    "error": f"{model or greenlight.CONFIG['llm_harness']} gave no answer (a usage limit, or a model this host can't run)"}
        sp["op"] = "asked"
        tip, text = split_advice(text)
        out = {"name": name, "sig": s, "key": key, "prompt": text[:1000], "label": label, "advice": tip[:300]}
        _write_json(cache, out | {"ok": True})  # ask() succeeded: a one-line reply (no label) is real too
        return out


def suggest_prompt(p, f):
    """suggest's instructions for this puck, then its facts (suggest_facts)."""
    want = p.get("advice") is None  # no rule covers this step: the reply carries the advice line too
    retry_hint = ("Prior attempt(s) on this stage failed (see puck.attempts and failed_approaches); do not repeat the same approach — "
                  "diagnose the blocker or suggest a different concrete step. ") if p.get("attempts") else ""
    return (
        f"You are {greenlight.CONFIG['name']}, a developer's agent manager. Write the ONE prompt the developer should send to a fresh coding agent "
        "working in this workspace so it does the next thing toward the workspace goal. Ground it on greenlight's next step "
        "(puck.step, puck.owner, puck.action) and on the move the lifecycle calls for: puck.life says where the change is and who holds it, "
        "and puck.life.do says in plain words what has to happen now, so the prompt must carry out or prepare exactly that move and "
        "nothing else; be concrete (MR number, failing job, file, thread) using only the facts. "
        "If the next move is the developer's own (a review, an approval, an answer), the prompt prepares it for them "
        "(e.g. summarize the diff and open threads, draft a reply) and must not approve, comment or push. "
        + retry_hint +
        "Rules: don't suggest merging (greenlight merges). " + "".join(f"{r.rstrip('.')}. " for r in greenlight.CONFIG["suggest_rules"]) +
        "Reply with a 1 to 4 word button label for the step on the first line (imperative, e.g. Fix failing lint job), " +
        ("then a line starting `Advice:` with one sentence telling the developer what to do next themselves (don't restate "
         "puck.action, they see it), " if want else "") +
        "then the prompt on the next line: 1 to 3 imperative sentences, no quotes, no preamble.\n\nFacts:\n" + json.dumps(f)[:SUGGEST_FACTS_MAX])


# What suggest's prompt reads, by the paths it names (puck.step, puck.life.do, puck.attempts, ...). facts() is the
# workspace page's: whole overlaps, activity, moves, verify screenshots and the last suggestion, which cut at 30 000 chars
# left the failing jobs, the commits and the failed approaches out of most prompts.
SUGGEST_PUCK = ("name", "goal", "state", "why", "step", "owner", "action", "advice", "blocking", "steps", "step_index", "attempts", "branch")
SUGGEST_LIFE = ("stage_name", "sub_name", "holder", "pile", "by", "why", "do")
SUGGEST_MR = ("iid", "ref", "title", "draft", "state", "pipeline", "conflicts", "threads", "threads_total", "approvals",
              "approvals_required", "mergeable", "source_branch", "target_branch", "labels", "milestone", "approved_by")
SUGGEST_VERIFY = ("verdict", "phase", "round", "max_rounds", "stale", "summary", "defects", "unproven")
SUGGEST_FACTS_MAX = 12000


def _clip(v, n=300):
    """A fact cut to size: strings to n chars, lists to their first 6 (each clipped), dicts by value."""
    if isinstance(v, str):
        return v[:n]
    if isinstance(v, list):
        return [_clip(x, n) for x in v[:6]]
    if isinstance(v, dict):
        return {k: _clip(x, n) for k, x in v.items()}
    return v


def suggest_puck(p):
    """The puck as suggest's prompt sees it: its step and move, MR and agent, no page furniture."""
    out = {k: _clip(p[k]) for k in SUGGEST_PUCK if p.get(k) not in (None, "", [], {})}
    if isinstance(p.get("life"), dict):
        out["life"] = {k: _clip(p["life"][k], 600) for k in SUGGEST_LIFE if p["life"].get(k)}
    if isinstance(p.get("step_meta"), dict) and p.get("step") in p["step_meta"]:
        out["step_meta"] = _clip(p["step_meta"][p["step"]])
    ag = p.get("agent") or {}
    out["agent"] = {"type": ag.get("type"), "state": ag.get("state"), "last": (ag.get("last") or "")[-6000:]}  # its newest 6000 chars: often the reason the step is stuck
    if mr := p.get("mr"):
        out["mr"] = {k: _clip(mr[k]) for k in SUGGEST_MR if mr.get(k) not in (None, "", [])}
    return out


def suggest_extras(hist, git, failed, mr_live, verify):
    """facts()'s other parts cut to what suggest reads: recent history, the last commits and most-changed files, the failed
    approaches, the MR's failing or unfinished jobs, and the verifier's verdict with its first defects."""
    f: dict = {"history": [_clip(e, 200) for e in (hist or [])[:8]]}
    if git:
        f["git"] = {"commits": [{"sha": c.get("sha"), "subject": _clip(c.get("subject"), 120)} for c in (git.get("commits") or [])[:5]],
                    "files": (git.get("files") or [])[:6]}
    if failed:
        f["failed_approaches"] = _clip(failed[:5])
    if isinstance(mr_live, dict):
        jobs = [j for j in mr_live.get("jobs") or [] if isinstance(j, dict) and j.get("status") != "success"]
        f["mr_live"] = {**{k: mr_live[k] for k in ("pipeline", "unresolved", "conflicts", "approved_by", "error") if k in mr_live},
                        "jobs": jobs[:12], "jobs_passed": sum(1 for j in mr_live.get("jobs") or [] if isinstance(j, dict) and j.get("status") == "success")}
    if isinstance(verify, dict):
        f["verify"] = {k: _clip(verify[k]) for k in SUGGEST_VERIFY if k in verify}
    return f


def suggest_facts(p):
    """facts() for suggest, built on the puck already in hand (no second snapshot) and cut to what its prompt reads."""
    name, mr = p["name"], p.get("mr") or {}
    failed = None
    with contextlib.suppress(OSError, ValueError, SystemExit):
        failed = ws_state.load(ws_state.current_key(name)).get("failed_approaches")
    mr_live = mr_facts(p["project"], mr["iid"], mr.get("forge") or "gitlab") if mr.get("iid") and mr.get("state") == "opened" else None
    verify = greenlight.verify_status(p["project"], mr["iid"], mr.get("sha")) if mr.get("iid") else None
    return {"puck": suggest_puck(p), **suggest_extras(history(name), git_facts(p["path"]), failed, mr_live, verify)}


def cached_suggest(name):
    return _read_cached_json_file(DASH / "suggest" / f"{safe(name)}.json") or {}


def fresh_suggest(sg, p):
    """The cached suggestion is complete for this state: written under the puck's suggest_key (an entry from before
    there was one: under its sig). An entry from before ask() rejected failed runs (no "ok") with an empty label may be a
    cached model error ("There's an issue with the selected model ..."): ask again."""
    key = p.get("suggest_key")
    same = sg.get("key") == key if key and "key" in sg else sg.get("sig") is not None and sg.get("sig") == p.get("sig")
    return (same and "label" in sg and (bool(sg["label"]) or sg.get("ok") is True)
            and (p.get("advice") is not None or "advice" in sg))


def suggest_key(r, att=None, adv=None, blk=None):
    """What a next step is written from: the step, who holds it and the lifecycle's move (the scan's, before the agent's
    state is laid over it), the MR's state, CI, conflicts, threads and verdict, the attempts on this stage, and the goal.
    Not the agent's state or the puck's colour: those flip as agents come and go while the step stays put (sig has them,
    for the page). CI counts as failed or not, with the failed jobs' names once it has failed (the prompt names the job),
    and threads by which are open (threads_fingerprint; the prompt names the thread), not by count: a pipeline's
    pending -> running -> success after every push moves the step's owner when it matters, not the prompt, while a new
    pipeline failing on other jobs, or reviewers opening other threads, writes the step again.
    r: the scan row; att: its stage attempts; adv: advice(r)."""
    nx, mr, life, att = r.get("next") or {}, r.get("mr") or {}, r.get("life") or {}, att or {}
    v, life = mr.get("verify") or {}, {**life, **(life.get("_was") or {})}
    failed = mr.get("pipeline") == "failed"
    jobs = sorted(str(j.get("name")) for j in mr.get("failed_jobs") or [] if isinstance(j, dict)) if failed else None
    return hashlib.sha1(json.dumps([
        nx.get("step"), nx.get("owner"), "logged out" in (nx.get("action") or ""), life.get("at"), life.get("by"),
        (lifestage.block_of(r, blk) or {}).get("reason"), (r.get("goal") or "").strip(),
        mr.get("iid"), mr.get("state"), mr.get("draft"), failed, jobs, bool(mr.get("conflicts")), bool(mr.get("threads")),
        mr.get("threads_fingerprint") if mr.get("threads") else None,
        v.get("verdict"), v.get("stale"), v.get("round"), att.get("count", 0), bool(att.get("stuck")), adv is None,
    ], default=str).encode()).hexdigest()[:12]


def suggestion_fields(name, r, att, adv, blk, s=None):
    """A card's next step as cached: `suggestion` while it's for this state (suggest_key; s: the puck's sig, for an entry
    from before the key), else the last one written as `suggestion_stale`, which the cards show greyed out and never send
    while the app writes the new one. A dispatch moves the cache aside (_clear_suggest_cache): that one stands in too."""
    key = suggest_key(r, att, adv, blk)
    sg = cached_suggest(name)
    out: dict = {"suggest_key": key, "suggestion": None}
    if isinstance(sg.get("prompt"), str) and sg["prompt"] and fresh_suggest(sg, {"sig": s, "suggest_key": key, "advice": adv}):
        out["suggestion"] = {"label": sg["label"], "prompt": sg["prompt"], "advice": sg.get("advice") or ""}
        return out
    for old in (sg, _read_cached_json_file(DASH / "suggest" / "prev" / f"{safe(name)}.json") or {}):
        if isinstance(old.get("prompt"), str) and old["prompt"] and (old.get("label") or old.get("ok") is True):  # never an old cached model error
            out["suggestion_stale"] = {"label": old.get("label") or "", "prompt": old["prompt"]}
            break
    return out


def split_advice(text):
    """An optional `Advice: ...` line ahead of the prompt -> (advice, prompt)."""
    head, _, rest = text.strip().partition("\n")
    if re.match(r"\W*advice:", head, re.I) and rest.strip():
        return re.sub(r"^\W*advice:\W*", "", head, flags=re.I).strip().rstrip("*").strip(), rest.strip()
    return "", text


def split_label(text):
    """suggest's reply: a 1-4 word label line, then the prompt. A one-line reply is all prompt, no label."""
    head, _, rest = text.strip().partition("\n")
    if not rest.strip():
        return "", head.strip().strip('"')
    return " ".join(head.strip().strip('"*').split()[:4]).rstrip("."), rest.strip().strip('"')


def park(name, on):
    w = next((w for w, _ in live_agents().values() if w["displayName"] == name), None)
    if not w:
        import peers  # noqa: PLC0415
        return {"error": f"no workspace {name}{peers.hint(name)}"}
    if not on and not greenlight.PARKED_RE.search(w.get("comment") or ""):
        return {"error": f"{name} has no (parked) in its goal: nothing to unpark (one greenlight parked while it waits comes back by itself)"}
    goal = " ".join(greenlight.PARKED_RE.sub("", w.get("comment") or "").split())
    goal = f"{goal} (parked)".strip() if on else goal
    greenlight.orca("worktree", "set", "--worktree", f"id:{w['worktreeId']}", "--comment", goal)
    hf = greenlight.history_file(name)
    hf.parent.mkdir(parents=True, exist_ok=True)
    with hf.open("a") as h:
        h.write(f"- {time.strftime('%Y-%m-%d %H:%M')} {'parked' if on else 'unparked'} from the dashboard dock\n")
    return {"ok": True, "goal": goal}


def _scanned_row_for(*, worktree_id=None, path=None):
    """Look up a keyed row from last.json by worktree id or path (empty dict if unavailable)."""
    try:
        rows = json.loads((greenlight.STATE / "last.json").read_text()).get("rows") or []
    except (OSError, ValueError):
        return {}
    valid = [r for r in rows if isinstance(r, dict) and r.get("id") and r.get("name")]
    keyed = ws_state.keyed(valid, migrate=False) if valid else []
    if worktree_id:
        return next((r for r in keyed if r.get("id") == worktree_id), {})
    if path:
        return next((r for r in keyed if r.get("path") == path), {})
    return {}


def _clear_suggest_cache(name):
    """A dispatch or a reset puts the cached next step out of date: it moves to suggest/prev/, where the cards still show
    it greyed out (suggestion_stale) until the next one is written."""
    if name:
        f = DASH / "suggest" / f"{safe(name)}.json"
        with contextlib.suppress(OSError):
            (DASH / "suggest" / "prev").mkdir(parents=True, exist_ok=True)
            os.replace(f, DASH / "suggest" / "prev" / f.name)
        with contextlib.suppress(OSError):
            f.unlink(missing_ok=True)


def _saved_prompt(row, name, kind, extra, unattended=False):
    """(prompt, error): kind's saved prompt filled for the row's open MR, then `extra` as typed (its {vars} left alone).
    unattended: an automation's dispatch, the card's move as orchestrate sends it (your Auto-run gate, holds, author-only pushes)."""
    mr = row.get("mr") or {}
    if kind not in KINDS:
        return "", f"--saved needs --kind {'|'.join(KINDS)}"
    if mr.get("state") != "opened" or not row.get("project"):
        return "", f"no saved {kind} prompt to fill: {name} has no open MR in the last scan"
    if kind == "verify" and (mr.get("verify") or {}).get("phase") == "fix":
        return "", "the verifier's defects go back to the builder: dispatch the fix, not another verifier"
    if kind == "conflicts" and (row.get("next") or {}).get("cascade"):  # a plain rebase or merge would bring the merged parent's commits back
        return "", f"{name} is a stack cascade: dispatch next.action's own rebase brief, not the conflicts prompt"
    if unattended:  # orchestrate.brief's own path: the card's move, under its Auto-run gate (_attach_auto), then _fix_prompt
        import orchestrate  # noqa: PLC0415
        m = next((m for m in moves(row, full_send=fullsend.is_member(row)) if m["kind"] == kind), None)
        if not m:
            return "", f"no {kind} move on {name} now: an unattended dispatch sends only the card's own"
        text = orchestrate._fix_prompt(row, m)
    else:
        text = filled_prompt(row, kind)[0]
    return "\n\n".join(x for x in (text, extra) if x), None


def _attempt_step(row, kind, saved):
    """The stage a run counts as an attempt at: the row's step, but not for an off-stage saved run (a verify during threads)."""
    step = (row.get("next") or {}).get("step")
    if step and saved:
        import orchestrate  # noqa: PLC0415
        return step if orchestrate.FIX_KIND.get(step, step) == kind else None  # review: its own step name
    return step


def verify_sig(row, kind, step):
    """The sig a run is recorded under: a Verify at the verified step is a fresh verifier's try (verified@…), over a failed
    verdict too, never a builder's verified-fix@…"""
    if kind == "verify" and step == "verified":
        import orchestrate  # noqa: PLC0415
        row = orchestrate.as_fresh_verifier(row)
    return ws_state.attempt_sig(row)


def run(name, prompt, worktree_id=None, kind="", source="center", saved=False, unattended=False):
    """Launch an agent in the workspace with `prompt`. Refuses while its agent is working or waiting on an answer.
    saved: start from kind's saved prompt filled for the workspace's MR (the card move's own, filled_prompt), with `prompt`
    appended as extra context: chat and skill dispatches send what the dashboard's buttons send (#446)."""
    w, ag = next(((w, ag) for w, ag in live_agents().values() if w["worktreeId"] == worktree_id), (None, None)) if worktree_id else \
        next(((w, ag) for w, ag in live_agents().values() if w["displayName"] == name), (None, None))
    if not w:
        import peers  # noqa: PLC0415
        return {"error": f"no workspace {name}{peers.hint(worktree_id or name)}"}
    if ag and ag.get("state") == "working":
        return {"error": "its agent is still working; wait for it to finish"}
    if ag and ag.get("state") == "waiting":
        return {"error": "its agent is waiting on an answer; answer it in its workspace or the chat"}
    row = _scanned_row_for(worktree_id=w["worktreeId"])
    if saved:
        prompt, err = _saved_prompt(row, name, kind, prompt, unattended)
        if err:
            return {"error": err}
    card_key = row.get("card") or name
    if row and "Prior attempt failed" not in prompt and (not saved or _attempt_step(row, kind, saved)):  # never another stage's failures
        card = ws_state.load(card_key)
        if note := ws_state.retry_context(card, ws_state.stage_attempts(card, row, check_local=True)):
            prompt = f"{prompt}\n\n{note}"
    pick = fullsend.route() if saved and kind != "verify" and fullsend.is_member(row) else \
        prompt_agent(row["project"].rsplit("/", 1)[-1], kind) if kind in KINDS and row.get("project") else None  # full send: its model first (orchestrate.route_order)
    rest, scan_pick = greenlight.CONFIG["agents"], (row.get("next") or {}).get("agent")  # a usage limit falls through rest
    builder = None
    if kind == "verify":  # a fresh verifier on another agent than the builder's, saved or not, also before that step or over a
        import orchestrate  # noqa: PLC0415 - failed verdict; the builder's only when none is left, the one out of tokens last
        card = ws_state.load(card_key)
        rest, scan_pick = orchestrate.verifier_order(row, card, rest), None  # the card now: a scan's pick goes stale
        builder = harness.canonical(orchestrate.last_builder(orchestrate.as_fresh_verifier(row), card,
                                                             {*harness.H, *greenlight.CONFIG["agents"]}))
    agent = (pick or (None,))[0] or scan_pick or rest[0]  # the prompt's own pick first
    # ponytail: always a new agent tab; reusing the idle one needs greenlight's empty-input-box check first
    def launch(engine, model, effort, *, retry):
        if retry:
            fresh, active = next(((item, worker) for item, worker in live_agents().values()
                                  if item["worktreeId"] == w["worktreeId"]), (None, None))
            if (not fresh or any(fresh.get(k) != w.get(k) for k in ("branch", "comment", "linkedPR", "linkedGitLabMR"))
                    or (active or {}).get("state") in ("working", "waiting")):
                raise RuntimeError("The workspace changed before the fallback could start")
        return greenlight.orca("agent", "launch", "--agent", engine, "--worktree", f"id:{w['worktreeId']}",
                               "--prompt", prompt + PUSH_RULE, *launch_flags((engine, model, effort)))
    a, result = _launch_available(launch, agent, pick, fallback_order=rest if kind == "verify" else None,
                                  defer_agent=builder)
    if a is None:
        return result
    if step := _attempt_step(row, kind, saved):
        mr_row = row.get("mr") or {}
        ws_state.record_attempt(card_key, step=step, sig=verify_sig(row, kind, step), agent=a,
                                source=source, kind=kind, sha=mr_row.get("sha") or "", mr_iid=mr_row.get("iid"))
    elif kind in ws_state.BUILD_KINDS and (row.get("next") or {}).get("step") == "verified":  # a saved fix beside Verify: no
        ws_state.record_activity(card_key, ws_state.started_line(kind, a, source), kind="attempt", step="verified",  # attempt at
                                 sha=(row.get("mr") or {}).get("sha") or "", agent=a, role="build")             # it, but a build
    _clear_suggest_cache(name)
    mr = f"{row['mr'].get('ref') or '!' + str(row['mr']['iid'])} " if row.get("mr") else ""
    hf = greenlight.history_file(name)
    hf.parent.mkdir(parents=True, exist_ok=True)
    with hf.open("a") as h:
        h.write(f"- {time.strftime('%Y-%m-%d %H:%M')} {mr}console → launched {a}: {' '.join(prompt.split())[:300]}\n")
    return {"ok": True, "agent": a}


def tree_attempt(path, raw=""):
    """Record a Basement or auto-run stage attempt against this worktree's unified ws_state card."""
    try:
        info = json.loads(raw) if raw and raw.strip() else {}
    except ValueError:
        info = {}
    if not isinstance(info, dict):
        info = {}
    row = _scanned_row_for(path=path)
    if not row:
        return {"ok": False, "error": "workspace not in latest scan"}
    step = (row.get("next") or {}).get("step") or ""
    if not step:
        return {"ok": False, "error": "no active stage"}
    mr = row.get("mr") or {}
    card_key = row.get("card") or row["name"]
    c = ws_state.record_attempt(
        card_key, step=step, sig=verify_sig(row, str(info.get("kind") or ""), step),  # a Verify: a fresh verifier's try
        agent=str(info.get("agent") or "agent")[:40],
        source=str(info.get("source") or "basement")[:24],
        kind=str(info.get("kind") or "")[:32],
        sha=mr.get("sha") or "", mr_iid=mr.get("iid"),
    )
    _clear_suggest_cache(row.get("name"))
    return {"ok": True, "attempts": ws_state.stage_attempts(c, row)}


def tree_reset_attempts(path):
    """Clear recorded stage attempts for the workspace at path (Center & Basement escape hatch)."""
    row = _scanned_row_for(path=path)
    card_key = row.get("card") or row.get("name") or Path(path).name
    ws_state.reset_attempts(card_key, step=(row.get("next") or {}).get("step") or None)
    _clear_suggest_cache(row.get("name") or Path(path).name)
    return {"ok": True}


MENU_RE = re.compile(r"^\s*(?:[❯›●▸>]\s*)?(\d)\.\s+(\S.*)$")
MENU_KEY_RE = re.compile(r"\d")  # what an option click sends: its digit, nothing else


def waiting_term(name, done_ok=False):
    """(worktree, agent, terminal handle, terminal read) for the workspace's waiting agent, or an error string.
    done_ok: an agent that ended its turn at its prompt ("done") counts too: a chat's reply ends that way."""
    w, ag = next(((w, ag) for w, ag in live_agents().values() if w["displayName"] == name), (None, None))
    if not w:
        return f"no workspace {name}"
    state = (ag or {}).get("state")
    if ag and state == "working" and ag.get("shells"):  # at its prompt over its shells: only a question the scan read and nothing since
        row = _scan_of(w["worktreeId"])
        state = live_state(row.get("agent") if isinstance(row.get("agent"), dict) else {}, ag, w)
    if state != "waiting" and not (done_ok and state == "done"):
        return "its agent isn't waiting on you any more"
    pane = (ag or {}).get("paneKey")
    terms = [t for t in greenlight.orca("terminal", "list", "--limit", "10000")["terminals"]
             if t.get("worktreeId") == w["worktreeId"]
             and (f'{t.get("tabId")}:{t.get("leafId")}' == pane if pane else t.get("agentIdentity"))]
    if not terms:
        return "no terminal found for its waiting agent"
    h = max(terms, key=lambda t: t.get("lastOutputAt") or 0)["handle"]
    return w, ag, h, greenlight.orca("terminal", "read", "--terminal", h, "--limit", "60")["terminal"]


def menu(tail):
    """An agent question menu on screen: [(digit, label)], or [] when the agent waits at its normal prompt."""
    lines = [str(x).rstrip() for x in tail][-30:]
    def composer(x):
        return bool(re.fullmatch(r"(?:[│┃|]\s*)?[❯›>](?:\s*[│┃|])?", x.strip())
                    or re.match(r"^[❯›>]\s*(?!\d\.)\S", x.strip()))
    last = max((i for i, x in enumerate(lines) if MENU_RE.match(x)), default=-1)
    if any(composer(x) for x in lines[last + 1:]):  # composer below the current menu
        return []
    start = max((i + 1 for i, x in enumerate(lines[:last]) if composer(x)), default=0)
    w = rule_width(tail)
    opts = [(m[1], m[2].strip() + (" " + lines[i + 1].strip() if wraps(lines, i, w) else ""))
            for i, x in enumerate(lines) if i >= start and (m := MENU_RE.match(x))]
    return opts if len(opts) >= 2 else []


KEY_HINT_RE = re.compile(r"(?:press\s+)?(?:shift\+tab|ctrl\+\w|esc|tab|enter|↑/↓)\s+to\s", re.I)  # "shift+tab to approve…", "ctrl+g to edit in
# Vim · <plan file>", "↑/↓ to navigate · Enter to select" (Claude 2.1.339), Codex's "Press enter to confirm or esc to cancel"
TYPE_RE = re.compile(r"type something(?: else)?\.?", re.I)  # the picker's free-text row: a second, typed step


def rule_width(tail):
    """The pane's text width, as the picker's last rule spans it (0: a line under it outruns it). With no rule on screen (Codex's
    approval menu draws none): its longest line. ponytail: wrapped prose comes within a word of the width; a screen of short
    lines reads narrower than it is, so a long label can take the description under it as its wrap."""
    lines = [str(x).rstrip() for x in tail]
    j = max((i for i, s in enumerate(lines) if is_rule(s)), default=-1)
    if j < 0:
        return max(map(len, lines), default=0)
    return len(lines[j]) if len(lines[j]) >= max(map(len, lines[j:])) else 0


def is_rule(s):
    return set(str(s).strip()) == {"─"}


def wraps(lines, i, width):
    """lines[i + 1] carries on option line lines[i]: the pane wrapped its label (the next word didn't fit), not a description.
    ponytail: a description under a label that fills the width reads as its wrap; no pane says which it is."""
    nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
    return bool(width and nxt and lines[i + 1][:1].isspace() and not MENU_RE.match(lines[i + 1]) and not is_rule(nxt)
                and len(lines[i]) + 1 + len(nxt.split()[0]) > width)


CHAT_RE = re.compile(r"chat about (?:this|it)\.?", re.I)  # Claude Code's picker: "Chat about this" sets the question aside to talk it over


def chat_key(opts):
    """The digit of the picker's "Chat about this" entry, else None."""
    return next((k for k, label in opts if CHAT_RE.fullmatch(label.strip())), None)


_PICKER_FOOT_PREFIXES = ("─", "enter to select", "enter continue", "↑/↓ navigate", "press enter to", "esc to cancel")


def picker(tail):
    """The on-screen question above a menu and each option's description: (question, {digit: detail})."""
    lines = [str(x).rstrip() for x in tail][-30:]
    q: list[str] = []
    details: dict[str, str] = {}
    cur, opts, top, w = None, False, False, rule_width(tail)
    for i, x in enumerate(lines):
        if (i and MENU_RE.match(lines[i - 1]) and wraps(lines, i - 1, w)) or KEY_HINT_RE.match(x.strip()):
            continue  # its option's wrapped label (menu() has it), or a key hint, never a description
        if x.lstrip().startswith(("☐", "Ask · ")) or TABS_RE.match(x) or (not opts and x.lstrip().startswith("─")):  # the picker's top
            q, details, cur, opts, top = [], {}, None, False, not x.lstrip().startswith("─")  # an AskUserQuestion's header chip or tabs
        elif (m := MENU_RE.match(x)):
            cur, opts = m[1], True
        elif not opts and x.strip() and (top or x.startswith("│")):  # its question: boxed (│) or, under an AskUserQuestion's header as Claude Code draws it now, bare (never a permission prompt's command)
            q.append(x.strip().removeprefix("│").strip())
        elif not x.strip() or x.lstrip().lower().startswith(_PICKER_FOOT_PREFIXES):  # a footer ("enter continue · esc back") ends it
            cur = None if x.strip() else cur
        elif cur and x[:1].isspace() and x.strip():
            details[cur] = (details.get(cur, "") + " " + x.strip()).strip()
    return " ".join(q), details


def _live_ask(ag, tail):
    """The prompt dict for a live waiting agent: live screen reading first, falling back to cached ag['asking'].
    A "done" agent has no prompt, except a trust prompt still on screen: Enter there would accept it."""
    live = ade_common.prompt_ask(tail)
    cached = ag.get("asking") if isinstance(ag.get("asking"), dict) else None
    ask = live or (cached if cached and cached.get("kind") != "hooks" else None)
    if ag.get("state") == "done":
        return ask if isinstance(ask, dict) and ask.get("kind") == "trust" else None
    return ask


def _hooks_key(ask, digit, handle, started, tail):
    """Bind a Hooks button to the verified prompt, not a bare menu digit that could select Trust all later."""
    identity = json.dumps([handle, started, tail, ask.get("text"), ask.get("count"), ask.get("options")], ensure_ascii=True)
    return f"hooks:{hashlib.sha1(identity.encode()).hexdigest()[:12]}:{digit}"


def ask_user(name, model=None, effort="low", fallbacks=None, suggest=False):
    """The waiting agent's question for the answer sheet. A reply suggestion needs a model call, so it never comes with the
    first answer: that says "suggest": True and the sheet asks again with suggest=True, already showing the message."""
    t = waiting_term(name, done_ok=True)  # "done": the page asks only in a chat, for its reply in full (the stream cuts it to 400)
    if isinstance(t, str):
        return {"name": name, "error": t}
    w, ag, h, rd = t
    q = (ag.get("lastAssistantMessage") or ag.get("said") or "").strip()  # said: the native engine's, from the transcript
    tail = rd.get("tail") or []
    asking = _live_ask(ag, tail)  # a "done" agent's only one: a trust prompt still on screen
    ask_q = ade_common.format_prompt_text(asking)  # live screen first, then ADE's cached asking (_live_ask): never a stale command
    if isinstance(asking, dict) and asking.get("kind") == "trust":
        return {"name": name, "question": (ask_q or q)[-4000:], "kind": "trust", "options": []}
    if ag.get("state") == "done":
        return {"name": name, "question": q[-4000:], "kind": "prompt", "options": []}
    plan = isinstance(asking, dict) and asking.get("kind") == "plan"
    hooks = isinstance(asking, dict) and asking.get("kind") == "hooks" and asking.get("options") == list(ade_common.HOOK_OPTIONS)
    if plan:  # a plan's own numbered steps sit above its approval menu: only the rows under the question are options
        i = max((i for i, x in enumerate(tail) if (m := MENU_RE.match(ade_common.plain(str(x)))) and m[1] == "1"), default=0)
        tail = ["─" * rule_width(tail)] + tail[i:]  # from its own "1.", the last one; the rule keeps the pane's width (a wrapped label)
    started = ag.get("stateStartedAt")
    opts = [(_hooks_key(asking, i, h, started, tail), label) for i, label in enumerate(asking["options"], 1)] if hooks and started else ([] if hooks else menu(tail))
    qs = _workspace_questions(w, ag, tail, asking)
    fallback = (qs[0]["question"] if qs else "") or _pane_question(tail)
    if opts:  # "Type something." (2.1.339: "Type something else") needs a second, typed step in the picker; that one is answered in the workspace
        pq, det = ("", {}) if hooks else picker(tail)
        if ag.get("agentType") == "codex" and qs:
            question, opts, details = _codex_labels(opts, qs, tail)
            pq = question or pq
            det.update(details)
        key = chat_key(opts)  # not an answer: the page offers it as a chat about the question (answer(chat=True)),
        chat = key if ag.get("stateStartedAt") and "lastAssistantMessage" in ag else None  # an ADE that says when a turn ends and what was said (not herdr, basement)
        return {"name": name, "question": (ask_q if plan or hooks else pq or ask_q or fallback or q)[-4000:], "kind": "menu", "chat": chat, "said": q[-4000:] if chat else "",  # said: in a chat, its reply
                "questions": qs,
                "options": [{"key": k, "label": l[:200], "detail": det.get(k, "")[:400]} for k, l in opts if not TYPE_RE.fullmatch(l) and k != key]}
    if qs:
        return {"name": name, "question": fallback[-4000:], "questions": qs, "kind": "prompt", "options": []}
    if ask_q or not q:  # a permission prompt names its command, never the narration before it (nor replies made from that)
        return {"name": name, "question": (ask_q or q or fallback)[-4000:], "kind": "prompt", "options": []}
    cache = DASH / "ask" / f"{safe(name)}.json"
    key = hashlib.sha1(q.encode()).hexdigest()[:12]
    try:
        c = json.loads(cache.read_text())
        if c.get("key") == key:
            return c["out"]
    except (OSError, ValueError):
        pass
    out = {"name": name, "question": (q or ask_q)[-4000:], "kind": "prompt", "options": []}
    if not suggest:
        return {**out, "suggest": bool(q)}
    try:
        raw = ask("A coding agent ended its turn with this message to the developer. If it asks the developer to choose or confirm "
                  "something, list up to 3 short replies (each under 12 words, in the developer's voice) that answer it. "
                  "If it asks nothing answerable that way, return []. Return ONLY a JSON array of strings.\n\n" + q[-6000:],
                  model, effort, fallbacks=fallbacks, slot="page")
        m = re.search(r"\[.*\]", raw, re.S)
        out["options"] = [{"key": "", "label": str(o)[:200]} for o in (json.loads(m[0]) if m else []) if str(o).strip()][:3]
        _write_json(cache, {"key": key, "out": out})
    except Exception:  # no suggestions is fine: the free-text reply still works
        pass
    return out


PENDING_TAIL = 4 << 20  # bytes of a transcript read for its pending question: it's the latest tool call, so it sits at the end


def _tail_lines(fh):
    """The lines in the last PENDING_TAIL bytes of an open file; a line cut by the seek is dropped."""
    size = fh.seek(0, os.SEEK_END)
    fh.seek(max(0, size - PENDING_TAIL))
    lines = [x.decode("utf-8", "replace").rstrip("\r") for x in fh.read().split(b"\n")]  # \n only: JSON leaves U+2028 and NEL unescaped
    lines = lines[1:] if size > PENDING_TAIL else lines
    return [x for x in lines if x]


def _claude_pending_questions(f):
    try:
        with f.open("rb") as fh:
            pend = ade_common.claude_scan(_tail_lines(fh))[0]
    except OSError:
        return None
    qs = ((pend or {}).get("input") or {}).get("questions")
    return qs if isinstance(qs, list) and qs else None


def _agy_pending_questions(f):
    pend = None
    try:
        with f.open("rb") as fh:
            for line in _tail_lines(fh):
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(d, dict):
                    continue
                kind = d.get("type")
                if kind in ("USER_INPUT", "GENERIC"):
                    pend = None
                elif kind == "PLANNER_RESPONSE":
                    asked = next((tc for tc in (d.get("tool_calls") or [])
                                  if isinstance(tc, dict) and tc.get("name") == "ask_question"), None)
                    args = asked.get("args") if asked else None
                    raw_qs = args.get("questions") if isinstance(args, dict) else None
                    if isinstance(raw_qs, str):
                        try:
                            raw_qs = json.loads(raw_qs)
                        except ValueError:
                            raw_qs = None
                    pend = raw_qs if isinstance(raw_qs, list) else None
    except OSError:
        return None
    return pend if isinstance(pend, list) and pend else None


def _codex_pending_questions(f):
    """A rollout pairs request_user_input with its own function_call_output by call_id."""
    try:
        with f.open("rb") as fh:
            lines = _tail_lines(fh)
    except OSError:
        return None
    pending = None
    for line in lines:
        with contextlib.suppress(ValueError, AttributeError, TypeError):
            item = json.loads(line).get("payload") or {}
            kind = item.get("type")
            if kind == "function_call" and item.get("name") == "request_user_input":
                pending = item
            elif kind in ("turn_aborted", "task_complete", "task_started", "user_message") or (
                    kind == "function_call_output" and pending and item.get("call_id") == pending.get("call_id")):
                pending = None
    if pending:
        args = pending.get("arguments")
        with contextlib.suppress(ValueError, AttributeError):
            data = json.loads(args) if isinstance(args, str) else args
            return data.get("questions") if isinstance(data, dict) else None
    return None


def _transcript_id(f, kind):
    if kind == "codex":
        with contextlib.suppress(OSError):
            st = f.stat()
            return _codex_rollout_head(f, st.st_ino, st.st_size)[2]
        return None
    return _transcript_stem(f, kind)


def pending_questions(path, agent_type=None, sid=None):
    """Only the waiting pane's harness and, when known, its exact conversation."""
    readers = {"claude": _claude_pending_questions, "agy": _agy_pending_questions, "codex": _codex_pending_questions}
    want = greenlight.canonical_agent(agent_type) if agent_type else None
    if not path or (want and want not in readers):
        return None
    fs = [(f, kind) for f, kind in transcript_files(path) if kind in readers and (not want or kind == want)
          and (not sid or _transcript_id(f, kind) == sid)]
    for f, kind in fs[:5]:
        qs = readers[kind](f)
        if isinstance(qs, list) and qs and all(isinstance(q, dict) and isinstance(q.get("question"), str) for q in qs):
            return qs
    return None


def _workspace_questions(w, ag, tail, asking):
    if asking and asking.get("kind") != "question":
        return []
    qs = pending_questions(ag.get("sessionCwd") or w.get("path"), ag.get("agentType"), _explicit_session_id(ag))
    return qs if _on_screen(qs, tail) else []


def _codex_labels(opts, qs, tail):
    """Keep the live digits. Split off descriptions only for matching rollout options."""
    current = next(((i, m) for i, line in reversed(list(enumerate(tail))) if (m := ade_common.CODEX_QUESTION_RE.fullmatch(line.strip()))), None)
    if not current:
        return "", opts, {}
    start, match = current
    index = int(match[1]) - 1
    end = next((i for i in range(start + 1, len(tail)) if MENU_RE.match(tail[i])), len(tail))
    if len(qs) != int(match[2]) or not 0 <= index < len(qs):
        return "", opts, {}
    question = qs[index]["question"]
    options = qs[index].get("options")
    if not isinstance(options, list) or question.split() != " ".join(tail[start + 1:end]).split():
        return "", opts, {}
    options = [*options, {"label": "None of the above", "description": "Optionally, add details in notes (tab)"}]
    details = {}
    labels = []
    for key, row in opts:
        index = int(key) - 1
        opt = options[index] if 0 <= index < len(options) else None
        if isinstance(opt, dict) and isinstance(opt.get("label"), str) and isinstance(opt.get("description"), str):
            label, detail = opt["label"], opt["description"]
            if label.strip() and not (CHAT_RE.fullmatch(label) or TYPE_RE.fullmatch(label)) and row.split() == (label + " " + detail).split():
                row = label
                details[key] = detail
        labels.append((key, row))
    return ade_common.clean_prompt_str(question), labels, details


def _pane_question(tail):
    """Plain TUI questions without an ADE message or a known permission header."""
    return next((ade_common.clean_prompt_str(x) for raw in reversed(tail) if (x := ade_common.plain(str(raw)).strip()).endswith(
        ("?", "(y/n)", "[y/N]", "[Y/n]"))), "")


def _picker_closed(h):
    """Polls ~8s for the agent's picker to close; False when it's still up."""
    for _ in range(20):  # ponytail
        time.sleep(0.4)
        if not menu(_tail(h)):
            return True
    return False


def _tail(h):
    return greenlight.orca("terminal", "read", "--terminal", h, "--limit", "60")["terminal"].get("tail") or []


def _turn_ended(name, before, secs=90):
    """After "Chat about this" the agent takes a turn of its own ("what would you like to clarify?"): wait for that turn to end,
    so the message is its own turn and the page can tell its reply. A turn ended once the state left the picker's (a newer
    stateStartedAt than `before`, or "working" seen in between, for an ADE without one). Only "done", at its prompt, takes text:
    the agent then; "asked" when it's waiting on a picker or a permission prompt; "busy" when the turn didn't end in time."""
    worked = False
    for _ in range(secs):  # ponytail: polls the ADE once a second, up to 90s
        time.sleep(1)
        ag = next((ag or {} for w, ag in live_agents().values() if w["displayName"] == name), {})
        st, new = ag.get("state"), worked or (before and ag.get("stateStartedAt") not in (None, before))
        worked = worked or st == "working"
        if st in ("done", "waiting") and new:
            return ag if st == "done" else "asked"
    return "busy"


TABS_RE = ade_common.TABS_RE


def _tab_bar(tail):
    return next((str(x) for x in tail if TABS_RE.match(str(x))), None)


def _answered_tabs(tail):
    """How many questions the tab bar on screen marks answered, or None with no tab bar."""
    bar = _tab_bar(tail)
    return None if bar is None else bar.count("☒")


_on_screen = ade_common.on_screen


def clean_batch(answers):
    """The sheet's answers, checked: [{header, question, keys: digits, labels, text, multi}] for 1 to 4 questions, else None."""
    if not isinstance(answers, list) or not 1 <= len(answers) <= 4:
        return None
    out = []
    for a in answers:
        if not isinstance(a, dict):
            return None
        keys = [str(k) for k in a.get("keys") or [] if re.fullmatch(r"[1-9]", str(k))]
        labels = [" ".join(_strip_ctrl(str(x)).split())[:200] for x in a.get("labels") or [] if str(x).strip()]
        text = " ".join(_strip_ctrl(str(a.get("text") or "")).split())[:1000]
        if not (labels or text):
            return None
        out.append({"header": " ".join(_strip_ctrl(str(a.get("header") or "")).split())[:60],
                    "question": " ".join(_strip_ctrl(str(a.get("question") or "")).split())[:400],
                    "keys": keys, "labels": labels, "text": text, "multi": bool(a.get("multi"))})
    return out


def _batch_value(a):
    return ", ".join([*a["labels"], *([a["text"]] if a["text"] else [])])


def batch_text(answers):
    """Every answer as one line for the agent: "Answers to your questions. Backoff: Exponential backoff. Tests: A, B."."""
    def one(a):
        val = _batch_value(a)
        return f"{(a['header'] or a['question'] or 'Answer').rstrip('?:. ')}: {val.rstrip('.')}."
    return "Answers to your questions. " + " ".join(one(a) for a in answers)


def _press_picker(h, keys):
    """Pick one option per question in Claude Code's tabbed picker, then Submit answers. Each key is checked on screen
    (the tab bar marks one more question answered) before the next goes. None when the picker on screen isn't these
    questions (nothing pressed); once a key has gone, whether Submit went and the picker closed."""
    bar = _tab_bar(_tail(h))
    if len(keys) < 2 or bar is None or "☒" in bar or bar.count("☐") != len(keys):  # the sheet's questions are this picker's
        return None
    for i, k in enumerate(keys):
        greenlight.orca("terminal", "send", "--terminal", h, "--text", k)
        for _ in range(15):  # ponytail: polls ~3s per key for the tab bar to catch up
            time.sleep(0.2)
            tail = _tail(h)
            if (_answered_tabs(tail) or 0) > i:
                break
        else:
            return False  # a key went in: Esc and a typed answer on top could answer twice
    sub = next((d for d, label in menu(tail) if label.strip() == "Submit answers"), None)
    if not sub:
        return False
    greenlight.orca("terminal", "send", "--terminal", h, "--text", sub)
    return _picker_closed(h)


def answer_batch(name, answers):
    """Answer every question of one picker. Single picks are pressed in the picker itself, checked key by key; multi-select,
    typed answers, a one-question picker or a screen that doesn't agree go as one message (Esc, then the line), the way a
    typed reply always has. via: "keys" or "text"."""
    answers = clean_batch(answers)
    if not answers:
        return {"error": "no answers to send"}
    t = waiting_term(name)
    if isinstance(t, str):
        return {"error": t}
    w, ag, h, rd = t
    if (rd.get("draft") or "").strip():
        return {"error": "there's unsent text in that agent's input box; answer it in its workspace"}
    if (_live_ask(ag, rd.get("tail") or []) or {}).get("kind") == "trust":  # keys would answer the trust prompt itself
        return {"error": "confirm or decline this trust prompt in the workspace terminal"}
    keys = [a["keys"][0] if len(a["keys"]) == 1 and not a["text"] and not a["multi"] else None for a in answers]
    pressed = _press_picker(h, keys) if all(keys) and menu(rd.get("tail") or []) else None
    if pressed is not None:  # a key went in: never a second answer by text on top
        if not pressed:
            return {"error": "the agent's picker didn't take every answer; check it in its workspace"}
        _note_answer(name, "answered the agent", batch_text(answers))
        _record_batch(name, answers)
        return {"ok": True, "since": ag.get("stateStartedAt"), "via": "keys"}
    if not _on_screen(answers, rd.get("tail") or []):  # Esc and a line would turn down whatever it's asking now
        return {"error": "the agent is asking something else now; open it again to answer that"}
    fresh = waiting_term(name)
    if isinstance(fresh, str):
        return {"error": fresh}
    if fresh[2] != h or not _on_screen(answers, fresh[3].get("tail") or []):
        return {"error": "the agent is asking something else now; open it again to answer that"}
    r = answer(name, batch_text(answers), batch_term=fresh)
    if r.get("ok"):
        _record_batch(name, answers)
    return {**r, "via": "text"} if r.get("ok") else r


def _note_answer(name, what, text):
    hf = greenlight.history_file(name)
    hf.parent.mkdir(parents=True, exist_ok=True)
    with hf.open("a") as f:
        f.write(f"- {time.strftime('%Y-%m-%d %H:%M')} you {what}: {' '.join(text.split())[:300]}\n")


def _record_batch(name, answers):
    import decisions
    decisions.quiet("workspace_answers", name, [(a["question"] or a["header"], [], _batch_value(a)) for a in answers])


def _special_answer(name, text, pick, ag, h, tail, asking):
    hooks = isinstance(asking, dict) and asking.get("kind") == "hooks"
    if pick and hooks:
        started = ag.get("stateStartedAt")
        keys = {_hooks_key(asking, i, h, started, tail): str(i) for i in range(1, 4)} if started else {}
        if text not in keys:
            return {"error": "the hooks choice changed; open the question again"}
        text = keys[text]
        greenlight.orca("terminal", "send", "--terminal", h, "--text", text)
        _record_choice(name, ag, asking, tail, [(str(i), l) for i, l in enumerate(asking["options"], 1)], text)
        _note_answer(name, "answered the agent", text)
        return {"ok": True, "since": started}
    elif pick and text.startswith("hooks:"):
        return {"error": "the hooks menu is no longer on screen; open the question again"}
    if pick and isinstance(ag.get("asking"), dict) and ag["asking"].get("kind") == "hooks" and not hooks:
        return {"error": "the hooks menu is no longer on screen; answer it in its workspace"}
    if isinstance(asking, dict) and asking.get("kind") == "trust":
        return {"error": "confirm or decline this trust prompt in the workspace terminal"}
    return None


def _answer_menu(w, ag, asking, tail):
    if ag.get("state") == "done":
        return "", []  # a numbered list in its reply isn't a picker
    opts = menu(tail)
    if opts and ag.get("agentType") == "codex":
        question, opts, _ = _codex_labels(opts, _workspace_questions(w, ag, tail, asking), tail)
        return question, opts
    return "", opts


def _record_choice(name, ag, asking, tail, opts, text, question=""):
    import decisions
    question = question or ade_common.format_prompt_text(asking) or picker(tail)[0] or _pane_question(tail) or ag.get("said") or ag.get("lastAssistantMessage")
    if question:
        decisions.quiet("workspace_answers", name, [(question, [l for _, l in opts], dict(opts).get(text, text))])


def answer(name, text, chat=False, pick=False, batch_term=None):
    """Answer the waiting agent. Never types over text the user left unsent in that terminal.
    chat: the text talks its question over instead of answering it. Over a picker that offers "Chat about this", that
    entry closes it (the agent hears you want to discuss it, not that you declined), then the text goes in as a message.
    An answer or a chat also reaches an agent that replied and ended its turn at its prompt ("done"), not only one that's
    "waiting": a reply that ends by asking you something (greenlight's reply ask) is answered as a message.
    pick: the text is a menu option's key (a click), not typed words: refused once the menu is gone.
    since: the agent's state start when the text went in; the page takes a later "done" as the agent's reply."""
    t = batch_term or waiting_term(name, done_ok=True)
    if isinstance(t, str):
        return {"error": t}
    w, ag, h, rd = t
    if (rd.get("draft") or "").strip():
        return {"error": "there's unsent text in that agent's input box; answer it in its workspace"}
    tail = rd.get("tail") or []
    asking = _live_ask(ag, tail)
    handled = _special_answer(name, text, pick, ag, h, tail, asking)
    if handled:
        return handled
    question, opts = _answer_menu(w, ag, asking, tail)
    text = " ".join(_strip_ctrl(text).split())  # one line: a newline would submit half the answer
    if pick and MENU_KEY_RE.fullmatch(text) and text not in {k for k, _ in opts}:  # an option click on a picker answered since (whatever state the ADE still reports); a typed "3" answers a reply
        return {"error": "its agent isn't showing that menu any more; answer it in words"}
    key = chat_key(opts) if chat else None
    if chat and opts and not key:  # a permission prompt, say: Esc would turn it down
        return {"error": "the agent is asking something else now; answer that first"}
    if opts and not chat and text in {k for k, _ in opts}:
        greenlight.orca("terminal", "send", "--terminal", h, "--text", text)
    elif opts:  # "Chat about this" (a chat) or Esc closes the picker, then the text goes in as a plain message
        greenlight.orca("terminal", "send", "--terminal", h, "--text", key or "\x1b")
        if not _picker_closed(h):
            return {"error": "the agent's menu didn't close; answer it in its workspace"}
        if chat:
            ended = _turn_ended(name, ag.get("stateStartedAt"))
            if isinstance(ended, str):
                return {"error": "the agent asked something again; answer that first" if ended == "asked" else "the agent is still busy; send it again in a moment"}
            ag = ended
        greenlight.orca("terminal", "send", "--terminal", h, "--text", text, "--enter")
    else:
        greenlight.orca("terminal", "send", "--terminal", h, "--text", text, "--enter")
    if not chat and not batch_term:
        _record_choice(name, ag, asking, tail, opts, text, question)
    _note_answer(name, "asked the agent about its question" if chat else "answered the agent", text)
    return {"ok": True, "since": ag.get("stateStartedAt")}


def validate(layout):
    """Keep only allowed widgets with dict props, at most 3 tiles and 1 wide panel. The page never runs model output."""
    def ok(w, allowed):
        return isinstance(w, dict) and w.get("widget") in allowed and isinstance(w.get("props"), dict)
    def card(w):
        return {"widget": w["widget"], "title": str(w.get("title") or "")[:40], "props": w["props"]}
    tiles = [card(t) for t in layout.get("tiles") or [] if ok(t, TILES)][:3]
    wide = layout.get("wide")
    puck = layout.get("puck")
    puck = puck if ok(puck, CATALOG) and CATALOG[puck["widget"]][1].startswith("P ") else None
    return {"puck": puck and {"widget": puck["widget"], "props": puck["props"]}, "tiles": tiles,
            "wide": card(wide) if ok(wide, WIDE) else None}


# What a puck's sig is made of, by name. The sig is the board's "this workspace moved" (the decision queue, a move's settle,
# suggest's fallback key): it stays what it was. The page's layout keys on PAGE_FIELDS, a subset of it.
SIG_FIELDS = ("state", "step", "owner", "agent", "mr", "verdict", "stale", "round", "attempts", "stuck")
# What a page's layout is built from: the step, the MR's state, the verify verdict and the attempts. Not the agent's working or
# idle, the owner or the puck state they lift: the designer never shows them (the page's fixed parts do), so an agent's turn
# redesigns nothing. Not the head sha or pipeline either: that would redesign on every push. The `page` span's `changed`
# names which of these moved.
PAGE_FIELDS = ("step", "mr", "verdict", "stale", "round", "attempts", "stuck")
_PAGE_OF_SIG = tuple(SIG_FIELDS.index(k) for k in PAGE_FIELDS)


def sig_parts(p):
    v = (p.get("mr") or {}).get("verify") or {}  # a new verdict redraws the page
    att = p.get("attempts") or {}
    return [p["state"], p["step"], p["owner"], p["agent"]["state"], (p["mr"] or {}).get("state"),
            v.get("verdict"), v.get("stale"), v.get("round"), att.get("count", 0), bool(att.get("stuck"))]


def _digest(parts):
    return hashlib.sha1(json.dumps(parts).encode()).hexdigest()[:12]


def sig(p):
    return _digest(sig_parts(p))


def page_parts(p):
    parts = sig_parts(p)
    return [parts[i] for i in _PAGE_OF_SIG]


def page_key(p):
    """The cached layout's key: a hash of page_parts (PAGE_FIELDS)."""
    return _digest(page_parts(p))


def page_sigs(p):
    """(page_key, page_parts, sig) of puck p, from one sig_parts(): what page() and _redesign() check a cached layout with."""
    whole = sig_parts(p)
    parts = [whole[i] for i in _PAGE_OF_SIG]
    return _digest(parts), parts, _digest(whole)


def cached_page(name):
    return _read_cached_json_file(DASH / "pages" / f"{safe(name)}.json") or {}


def _cached_parts(cached):
    """A cached layout's page_parts: as kept, or projected from an entry written before PAGE_FIELDS (keyed on the whole
    sig, its parts SIG_FIELDS long), so the upgrade redesigns only the pages whose layout fields moved. None when unknown."""
    old = cached.get("parts")
    if not isinstance(old, list):
        return None
    if "key" in cached:
        return old if len(old) == len(PAGE_FIELDS) else None
    return [old[i] for i in _PAGE_OF_SIG] if len(old) == len(SIG_FIELDS) else None


def _legacy_hit(cached, parts, whole):
    """An entry from before page_key is current: its parts, projected, are this puck's; or, kept with no parts at all (as
    every page was before the `page` span), its sig is the puck's whole sig (whole), the rule it was written under."""
    old = _cached_parts(cached)
    return old == parts if old is not None else whole is not None and cached.get("sig") == whole


def page_change(cached, key, parts, fresh=False, whole=None):
    """Why page() would design again, as (op, changed): ("hit", None) when the cached layout is current; ("miss", "none") with
    no layout cached; else ("stale", what moved): the PAGE_FIELDS that did, joined by + in that order, "v" for a new PAGE_V,
    "fresh" when asked to, "unknown" for an entry whose parts aren't known. parts: the puck's page_parts(), key: their
    page_key(); whole: the puck's sig(), for an entry from before page_key (_legacy_hit)."""
    if not fresh and cached.get("v") == PAGE_V and (cached.get("key") == key if "key" in cached else _legacy_hit(cached, parts, whole)):
        return "hit", None
    if not isinstance(cached.get("layout"), dict):
        return "miss", "none"
    if fresh:
        return "stale", "fresh"
    if cached.get("v") != PAGE_V:
        return "stale", "v"
    old = _cached_parts(cached)
    if old is None:
        return "stale", "unknown"
    return "stale", "+".join(k for k, a, b in zip(PAGE_FIELDS, old, parts, strict=True) if a != b) or "unknown"


PAGE_LOCK_WAIT = 240  # seconds a page run waits for another run designing the same workspace (harness.ask: 180 s per model run)


@contextlib.contextmanager
def _page_lock(name, wait=None):
    """Single flight per workspace: the app's background build, an open page's follow-up and a reopen never run the designer
    for one workspace at once. Yields True once held (or when no lock file can be made: design anyway, as before the lock),
    False when another run still held it after `wait` seconds."""
    path = DASH / "pages" / f"{safe(name)}.lock"
    end = time.monotonic() + (PAGE_LOCK_WAIT if wait is None else wait)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = path.open("a")
    except OSError:
        yield True
        return
    with fh:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    yield False
                    return
                time.sleep(0.25)
        try:
            yield True
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _hold_signal(signum, frame):
    """_outlive_cancel's handler: drops the signal. A handler, not SIG_IGN: an ignored signal stays ignored
    across exec, so the model's CLI would outlive a real stop; a caught one goes back to the default in the child."""


@contextlib.contextmanager
def _outlive_cancel():
    """The design and its cache write outlive the app cancelling this RPC. A newer page post from the same window terminates
    the one in flight (#482's cancelable RPCs): locally SIGTERM reaches this process (the login shell execs it), and an ssh
    session's end can hang it up. The model's answer still lands in the cache, for the page's next ask and the next open.
    Main thread only (signal.signal's rule); the handlers come back after."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    old = {n: signal.signal(n, _hold_signal) for n in (signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for n, h in old.items():
            signal.signal(n, h)


def _redesign(name, f, at, fresh, sp, designer):
    """The page's layout designed again, under _page_lock. f: the facts, gathered at `at` (wall clock). A run that waited on
    another one designing this workspace uses its layout when that one is current, or was built from facts newer than f
    (result shared): an older run never overwrites a newer layout. One that gave up waiting returns the cached layout stale
    (busy), so the page asks again."""
    key, parts, whole = page_sigs(f["puck"])
    t = time.monotonic()
    with _page_lock(name) as held:
        sp["lock_secs"] = time.monotonic() - t
        cached = cached_page(name)
        if not held:  # stale: the page keeps "updating…" and asks again, for the layout the run holding the lock writes
            sp["result"] = "busy"
            return cached | {"stale": True}
        newer = isinstance(cached.get("at"), int | float) and cached["at"] > at and isinstance(cached.get("layout"), dict)
        if not fresh and (newer or page_change(cached, key, parts, whole=whole)[0] == "hit"):
            sp["result"] = "shared"
            return cached
        t = time.monotonic()
        try:
            with _outlive_cancel():
                cached = {"v": PAGE_V, "key": key, "parts": parts, "at": at, "designed": int(time.time()), "layout": design(f, **designer)}
                _write_json(DASH / "pages" / f"{safe(name)}.json", cached)
        except Exception as e:  # designer down / out of tokens: keep the old layout, say why
            sp["result"] = "failed"
            cached = cached | {"error": f"designer failed: {str(e)[:200]}"}
        sp["design_secs"] = time.monotonic() - t
    return cached


def page(name, fresh=False, quick=False, **designer):
    """facts + the page's layout, designed again (a model run) when its page_key or PAGE_V moved since the cached one, or
    when fresh. quick: never design; a layout that would be is returned as cached (none on a miss) with stale: true, and the
    page asks again without quick for the new one (stale-while-revalidate: the facts don't wait on the model).
    A `page` span times the facts and any design: op hit (the cached layout), miss (none cached) or stale (a cached
    one redesigned), and `changed`, what moved (page_change); result deferred for a quick stale reply."""
    with diag.span("page", ws_h=diag.h(name)) as sp:
        t, at = time.monotonic(), time.time()
        f = facts(name)
        sp["facts_secs"] = time.monotonic() - t
        cached = cached_page(name)
        key, parts, whole = page_sigs(f["puck"])
        sp["op"], sp["changed"] = page_change(cached, key, parts, fresh, whole=whole)
        stale = sp["op"] != "hit" and quick
        if stale:
            sp["result"] = "deferred"
        elif sp["op"] != "hit":
            cached = _redesign(name, f, at, fresh, sp, designer)
        out = {"name": name, "facts": f, **{k: v for k, v in cached.items() if k not in ("parts", "at")}}
        return (out | {"stale": True}) if stale else out


def _claude_entries_ts(f):
    out = []
    try:
        with f.open(errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(d, dict):
                    continue
                m = d.get("message") or {}
                if not isinstance(m, dict) or d.get("type") not in ("user", "assistant") or d.get("isSidechain") or d.get("isMeta"):
                    continue
                ts = _parse_ts_ms(d.get("timestamp"))
                ct = m.get("content")
                for b in [{"type": "text", "text": ct}] if isinstance(ct, str) else ct or []:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "text":
                        t = b.get("text") or ""
                        cmd = re.search(r"<command-name>(.*?)</command-name>", t)
                        if cmd:
                            t = cmd[1] + " " + (re.search(r"<command-args>(.*?)</command-args>", t, re.S) or ["", " "])[1]
                        elif t.lstrip().startswith("<"):  # caveats, reminders, local command output
                            continue
                        out.append(("user" if d["type"] == "user" else "assistant", t.strip(), ts))
                    elif b.get("type") == "tool_use":
                        i = b.get("input") or {}
                        if not isinstance(i, dict):
                            i = {}
                        arg = next((i[k] for k in ("command", "file_path", "pattern", "description", "url", "prompt") if i.get(k)), "")
                        out.append(("tool", f"{b.get('name')} {' '.join(str(arg).split())}", ts))
    except OSError:
        pass
    return out


def _claude_entries(f):
    return [(r, t) for r, t, _ in _claude_entries_ts(f)]


def _codex_entries_ts(f):
    out = []
    try:
        with f.open(errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                    p = (d.get("payload") or {}) if isinstance(d, dict) else {}
                except (ValueError, AttributeError):
                    continue
                if not isinstance(d, dict) or not isinstance(p, dict):
                    continue
                ts = _parse_ts_ms(d.get("timestamp") or p.get("timestamp"))
                if p.get("type") == "message" and p.get("role") in ("user", "assistant"):
                    for b in p.get("content") or []:
                        if not isinstance(b, dict):
                            continue
                        t = b.get("text") or ""
                        if t.strip() and not t.lstrip().startswith("<"):
                            out.append((p["role"], t.strip(), ts))
                elif p.get("type") in ("function_call", "custom_tool_call", "local_shell_call"):
                    out.append(("tool", f"{p.get('name') or 'shell'} {' '.join(str(p.get('arguments') or p.get('input') or '').split())}", ts))
    except OSError:
        pass
    return out


def _codex_entries(f):
    return [(r, t) for r, t, _ in _codex_entries_ts(f)]


_AGY_ARG_KEYS = ("CommandLine", "Path", "AbsolutePath", "FilePath", "TargetFile", "Query", "Pattern", "Url", "Prompt",
                 "command", "file_path", "path", "pattern", "url", "prompt")


def _agy_entries_ts(f):
    out = []
    try:
        with f.open(errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(d, dict):
                    continue
                ts = _parse_ts_ms(d.get("timestamp"))
                kind = d.get("type")
                if kind == "USER_INPUT":
                    t = str(d.get("content") or "").strip()
                    if t and not t.startswith("<"):
                        out.append(("user", t, ts))
                elif kind == "PLANNER_RESPONSE":
                    t = str(d.get("content") or "").strip()
                    if t:
                        out.append(("assistant", t, ts))
                    for tc in d.get("tool_calls") or []:
                        if not isinstance(tc, dict):
                            continue
                        raw_args = tc.get("args")
                        args = raw_args if isinstance(raw_args, dict) else {}
                        arg = next((args[k] for k in _AGY_ARG_KEYS if args.get(k)), "")
                        label = f"{tc.get('name') or 'tool'} {' '.join(str(arg).split())}".strip()
                        out.append(("tool", label, ts))
    except OSError:
        pass
    return out


def _agy_entries(f):
    return [(r, t) for r, t, _ in _agy_entries_ts(f)]


def _agy_transcript_files(path, cutoff):
    from urllib.parse import unquote
    root = Path(os.environ.get("AGY_HOME") or Path.home() / ".gemini/antigravity-cli")
    db_path = root / "conversation_summaries.db"
    if not db_path.is_file():
        return []
    norm = path.rstrip("/")
    encoded_uri = Path(norm).as_uri().rstrip("/") if norm.startswith("/") else f"file://{norm}"
    want = {norm, f"file://{norm}", encoded_uri}
    out = []
    try:
        db = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=2)
        try:
            rows = db.execute("select conversation_id, workspace_uris from conversation_summaries "
                              "where workspace_uris like ? or workspace_uris like ?",
                              (f"%{norm}%", f"%{encoded_uri}%")).fetchall()
        finally:
            db.close()
    except (OSError, sqlite3.Error):
        return []
    for cid, uris_raw in rows:
        cid_s = _valid_session_id(cid)
        if not cid_s:
            continue
        try:
            uris = json.loads(uris_raw) if isinstance(uris_raw, str) else []
        except ValueError:
            uris = []
        if not any(isinstance(u, str) and (u.rstrip("/") in want or unquote(u).rstrip("/") in want) for u in uris):
            continue
        tr = root / "brain" / cid_s / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            mt = tr.stat().st_mtime
            if mt > cutoff:
                out.append((mt, tr, "agy"))
        except OSError:
            pass
    return out


def _transcript_stem(path, kind):
    if kind == "agy" and path.stem == "transcript" and len(path.parents) >= 3:
        return path.parents[2].name
    return path.stem


_ORIG_CLAUDE_ENTRIES = _claude_entries
_ORIG_CODEX_ENTRIES = _codex_entries
_ORIG_AGY_ENTRIES = _agy_entries


def _entries_with_ts(path, kind):
    """Call `_claude_entries`/`_codex_entries`/`_agy_entries` (respecting test mocks), keeping timestamps when available."""
    dispatch = {
        "claude": (_claude_entries, _ORIG_CLAUDE_ENTRIES, _claude_entries_ts),
        "codex": (_codex_entries, _ORIG_CODEX_ENTRIES, _codex_entries_ts),
        "agy": (_agy_entries, _ORIG_AGY_ENTRIES, _agy_entries_ts),
    }
    fn, orig, base_fn = dispatch.get(kind, dispatch["claude"])
    if fn is orig:
        return base_fn(path)
    return [(r, t, None) for r, t in fn(path)]


def _entry_dict(stem, n, role, text, kind, ts):
    d = {"id": f"{stem}:{n}", "role": role, "text": text[:8000], "kind": kind}
    if ts is not None:
        d["ts"] = ts
    return d


def transcript_files(path):
    """Every agent session that ran in `path`, newest first: Claude Code transcripts, Codex rollouts, and agy transcripts."""
    fs = []
    for f in (ade_common.claude_projects() / re.sub(r"[^A-Za-z0-9]", "-", path)).glob("*.jsonl"):
        with contextlib.suppress(OSError):
            fs.append((f.stat().st_mtime, f, "claude"))
    cutoff = time.time() - 30 * 86400
    codex_root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    want_path = path.rstrip("/") or "/"
    for day_dir in _codex_day_dirs(codex_root, cutoff, prune=False):  # by file mtime, below: a resumed rollout's day dir is old
        try:
            ents = list(os.scandir(day_dir))
        except OSError:
            continue
        for ent in ents:
            if not (ent.name.startswith("rollout-") and ent.name.endswith(".jsonl") and ent.is_file()):
                continue
            try:
                st = ent.stat()
            except OSError:
                continue
            if st.st_mtime <= cutoff or st.st_size <= 0:
                continue
            ep = Path(ent.path)
            cwd, _, _ = _codex_rollout_head(ep, st.st_ino, st.st_size, subagents=True)
            if cwd == want_path:
                fs.append((st.st_mtime, ep, "codex"))
    fs.extend(_agy_transcript_files(path, cutoff))
    return [(f, kind) for _, f, kind in sorted(fs, key=lambda x: x[0], reverse=True)[:40]]


RECENT = 300  # seconds


def _agent_pane_sessions(path, live_panes, worktree_paths):
    """Tmux sessions in `path` known to run an agent (last_agent record or active agent pane)."""
    out: set[str] = set()
    with contextlib.suppress(Exception):
        rec = last_agent.load().get(path)
        if isinstance(rec, dict) and rec.get("session"):
            out.add(str(rec["session"]))
    try:
        import ade_basement
    except Exception:
        return out
    all_cmds = {c for cmds in last_agent.CMDS.values() for c in cmds}
    for p in live_panes:
        s = p.get("session") or ""
        if not s:
            continue
        owner = last_agent.owner(p.get("cwd") or "", worktree_paths) if worktree_paths else path
        if owner != path:
            continue
        if ade_basement.state(p.get("title") or "") or last_agent.cmd(p) in all_cmds:
            out.add(s)
    return out


def _pane_transcript(path, before=None, limit=120, worktree_paths=None):
    """Read recorded tmux pane log for an agent session in `path`, else None."""
    if not path:
        return None
    try:
        import ade_basement
        import pane_log

        if before and not pane_log.CURSOR_RE.fullmatch(before):
            return None
        try:
            live_panes = ade_basement.panes(cmd=True)
        except Exception:
            live_panes = []
        agent_sessions = _agent_pane_sessions(path, live_panes, worktree_paths)
        res = pane_log.read_workspace(
            path, live_panes=live_panes, before=before, limit=limit,
            worktree_paths=worktree_paths, agent_sessions=agent_sessions,
        )
        if res:
            return res
        fallback = pane_log.read_workspace(
            path, live_panes=live_panes, before=before, limit=limit, worktree_paths=worktree_paths,
        )
        if fallback and (before or fallback.get("tool")):
            return fallback
        return None
    except Exception:
        return None


def transcript(name, before=None, limit=60):
    """A page of the agent's log in the workspace, oldest first, ending just before `before` ("<stem>:<index>").
    Prefers recorded tmux pane logs (with per-line timestamps); falls back to Claude/Codex transcripts."""
    agents_map = live_agents()
    w = next((w for w, _ in agents_map.values() if w["displayName"] == name), None)
    if not w:
        return {"error": f"no workspace {name}", "before": before}  # before: the page can tell a failed "Load earlier" from a failed refresh
    all_paths = [ww["path"] for ww, _ in agents_map.values() if ww.get("path")]
    if pane := _pane_transcript(w.get("path"), before=before, limit=max(limit, 120), worktree_paths=all_paths):
        if pane.get("more") is None and (older_files := transcript_files(w["path"])):
            pane["more"] = f"{_transcript_stem(*older_files[0])}:999999999"
        return pane
    files = transcript_files(w["path"])
    f, i = 0, None
    if before:
        stem, _, idx = before.rpartition(":")
        f = next((n for n, (x, k) in enumerate(files) if _transcript_stem(x, k) == stem), len(files))
        i = int(idx)
    page: list[dict] = []
    last_ts = None
    while f < len(files) and len(page) < limit:
        path, kind = files[f]
        st = _transcript_stem(path, kind)
        es = _entries_with_ts(path, kind)
        i = len(es) if i is None else min(i, len(es))
        take = max(0, i - (limit - len(page)))
        page[:0] = [_entry_dict(st, n, r, t, kind, ts) for n, (r, t, ts) in enumerate(es[take:i], take)]
        if last_ts is None:
            last_ts = next((ts for _, _, ts in reversed(es) if ts is not None), None)
        if take == 0:
            page.insert(0, {"id": f"{st}:start", "role": "sep",
                            "text": f"{kind} session · {time.strftime('%b %-d %H:%M', time.localtime(path.stat().st_ctime))}"})
            f, i = f + 1, None
        else:
            i = take
            break
    more = f"{_transcript_stem(*files[f])}:{999999999 if i is None else i}" if f < len(files) else None  # 999999999: from that session's end
    # the newest page: also the tails of other sessions written to in the last RECENT seconds (a Codex review the main agent
    # started, say), so a busy newest session never starves them out of All output's refresh
    recent = [] if before else [_entry_dict(_transcript_stem(path, kind), n, r, t, kind, ts)
                                for path, kind in files[1:] if time.time() - path.stat().st_mtime < RECENT
                                for es in [_entries_with_ts(path, kind)]
                                for n, (r, t, ts) in enumerate(es[-20:], max(0, len(es) - 20))]
    if last_ts is None and files:
        with contextlib.suppress(OSError):
            last_ts = int(files[0][0].stat().st_mtime * 1000)
    return {"entries": page, "more": more, "before": before, "recent": recent, "source": "transcript", "last_output_ts": last_ts}


def _ws_path(name):
    return next((w.get("path") for w, _ in live_agents().values() if w["displayName"] == name), None)


def log_extras(name):
    """All output's side data: the sessions' usage and the files touched (what the branch changes, uncommitted included)."""
    import log_view  # noqa: PLC0415

    path = _ws_path(name)
    if not path:
        return {"error": f"no workspace {name}"}
    files = transcript_files(path)
    subs = [(f, "claude-sub") for x, k in files if k == "claude" for f in (x.with_suffix("") / "subagents").glob("*.jsonl")]  # the counted sessions' subagents
    out = {"usage": log_view.usage(files + subs)}
    try:
        d = tree_diff(path, "branch")
        if d.get("error"):  # no trunk to compare with: what's uncommitted
            d = tree_diff(path, "head")
    except (OSError, subprocess.SubprocessError) as e:
        d = {"error": str(e)[:200]}
    out["files"] = d
    return out


# ---------- repos and the new-workspace preflight ----------
def repos():
    """Orca repos with a GitHub/GitLab remote: where an MR can live."""
    out = []
    for r in greenlight.local_first(greenlight.orca("repo", "list")["repos"]):  # a name picks this machine's checkout first
        key = (r.get("gitRemoteIdentity") or {}).get("canonicalKey") or ""
        host, _, path = key.partition("/")
        if host in ("gitlab.com", "github.com") and path:
            out.append({"id": r["id"], "name": r["displayName"], "host": host.split(".")[0], "path": path})
    return out


def preflight(goal, context, o):
    """lifestage.preflight on a New workspace payload: its `answers` ({question id: text}) and `force` (start anyway)."""
    answers = o.get("answers") if isinstance(o.get("answers"), dict) else None
    return lifestage.preflight(goal, context, answers, o.get("force") is True)


def paused(gate):
    """The reply for a goal preflight wants to ask about first: the questions with their options, and the verdict behind them."""
    return {"paused": True, **{k: gate.get(k) for k in ("questions", "p_ambiguous", "clarity", "provider", "why")}}


def _ade_name():
    try:
        return ade.name()
    except RuntimeError:
        return "orca"


def task(op, arg, stdin):
    if op == "repos":
        import ade_basement
        rows = [
            {k: r[k] for k in ("name", "host", "path")}
            | ({"checkout": r["id"]} if str(r.get("id") or "").startswith("/") else {})
            for r in repos()
        ]
        return {"repos": rows, "registered": ade_basement.saved(), "ade": _ade_name()}
    return settings(op, arg, stdin)


MEMORY = greenlight.ROOT / "memory"


def _lifecycle_key(arg):
    """Validate a lifecycle repo or org/repo arg and return its safe filename stem, or None."""
    if not arg or len(arg) > 100 or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*", arg):
        return None
    parts = arg.split("/")
    if any(p.startswith(".") for p in parts):
        return None
    return "__".join(parts)


def _repo_main_paths(tree_rows=None):
    """{repo_name: main_checkout_path} from live worktree rows (or Orca repo list when omitted)."""
    paths: dict[str, str] = {}
    if tree_rows is not None:
        for w in tree_rows:
            if w.get("main") and (repo := w.get("project")) and (p := w.get("path")):
                paths.setdefault(repo, p)
                paths.setdefault(repo.rsplit("/", 1)[-1], p)
        return paths
    try:
        for r in greenlight.orca("repo", "list").get("repos") or []:
            p = r.get("path") or ""
            if not p:
                continue
            if name := r.get("displayName"):
                paths.setdefault(name, p)
            key = (r.get("gitRemoteIdentity") or {}).get("canonicalKey") or ""
            _, _, slug = key.partition("/")
            if slug:
                paths.setdefault(slug, p)
                paths.setdefault(slug.rsplit("/", 1)[-1], p)
    except Exception:
        pass
    return paths


def _find_repo_path(repo):
    paths = _repo_main_paths()
    return paths.get(repo) or paths.get(str(repo or "").rsplit("/", 1)[-1])


def _bundled_lifecycle_opts(project):
    parts = [p for p in str(project or "").strip("/").split("/") if p]
    names = ([f"{'__'.join(parts)}.md"] if len(parts) > 1 else []) + ([f"{parts[-1]}.md"] if parts else [])
    f = next((greenlight.ROOT / "lifecycles" / n for n in names if (greenlight.ROOT / "lifecycles" / n).exists()), None)
    if not f:
        return {}
    m = re.search(r"^Options:(.*)$", f.read_text().partition("\n## Rules")[0], re.M)
    return dict(re.findall(r"`(\w+)=?([^`]*)`", m[1])) if m else {}


def repo_hosts(tree_rows=None):
    """{repo: resolve_repo_host(...)} for every known repo and saved lifecycle."""
    paths = _repo_main_paths(tree_rows)
    names = set(paths)
    for d in (greenlight.STATE / "lifecycles", greenlight.ROOT / "lifecycles"):
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.md")):
            if f.name == "default.md" or (d == greenlight.ROOT / "lifecycles" and f.name in ("ios.md", "macos.md")):
                continue
            names.add(f.stem.replace("__", "/"))
    out = {n: greenlight.resolve_repo_host(n, path=paths.get(n) or paths.get(n.rsplit("/", 1)[-1]))
           for n in sorted(names) if n}
    # If an org/repo lifecycle sets an explicit host while the bare repo name only resolved default "server", align the alias
    for n, info in sorted(out.items()):
        if "/" in n and info["mode"] != "server":
            base = n.rsplit("/", 1)[-1]
            if base in out and out[base]["mode"] == "server":
                out[base] = info
    return out


def _set_repo_host(arg, mode):
    stem = _lifecycle_key(arg)
    if not stem:
        return {"error": "bad repo"}
    if mode not in greenlight.HOST_MODES:
        return {"error": f"bad host {mode!r}: expected server, mac, or auto"}
    doc = greenlight.lifecycle_doc(arg)
    opts = dict(doc.get("options") or {})
    bundled_has_host = "host" in _bundled_lifecycle_opts(arg)
    if mode == "server" and not bundled_has_host:
        opts.pop("host", None)
    else:
        opts["host"] = mode
    md = greenlight.stamped_lifecycle_md(arg, {"options": opts}, unsent=[k for k in greenlight.BASE_PARTS if k != "options"])
    f = greenlight.STATE / "lifecycles" / f"{stem}.md"
    _atomic_write(f, md)
    updated = greenlight.lifecycle_doc(arg)
    return {"repo": arg, **greenlight.resolve_repo_host(arg, path=_find_repo_path(arg), opts=updated["options"]),
            "options": updated["options"], "source": updated["source"]}


def import_op(verb, stdin):
    """detect | preview | apply, for the app's Settings → Import (and its first-launch offer)."""
    import importers
    if verb == "detect":
        return {"sources": importers.detect(), "native": ade.is_native(), "repos": len(importers.ade_basement.saved())}
    if verb not in ("preview", "apply"):
        return {"error": f"no op import-{verb}"}
    try:
        o = json.loads(stdin or "{}")
    except ValueError:
        return {"error": "bad request"}
    if not isinstance(o, dict):
        return {"error": "bad request"}
    picked, paths = o.get("from") or [], o.get("paths") or []
    if not isinstance(picked, list) or not isinstance(paths, list) or any(s not in importers.SOURCES for s in picked):
        return {"error": "bad source"}
    if any(not isinstance(p, str) or not (p.startswith(("/", "~/")) or p == "~") or ".." in p.split("/") for p in paths):
        return {"error": "a folder is a full path (/… or ~/…)"}
    if not picked:
        return {"error": "pick a source"}
    try:
        argv = [verb, *(x for s in picked for x in ("--from", s)), *(x for p in paths for x in ("--path", p))]
        return importers.run(argv)
    except (SystemExit, RuntimeError) as e:  # a usage error, or a repos.json/goals.json it won't overwrite
        return {"error": str(e)}


def _purge_repo_config(arg, stem, forge_path):
    """Remove Greenlight's saved per-repo config (lifecycle, prompts, autorun) for arg; return cleaned category names."""
    removed = []
    same_short = bool(forge_path and forge_path.rsplit("/", 1)[-1] == arg.rsplit("/", 1)[-1])
    forge_stem = _lifecycle_key(forge_path) if same_short else None
    for s in {s for s in (stem, forge_stem) if s}:
        lf = greenlight.STATE / "lifecycles" / f"{s}.md"
        if lf.exists():
            lf.unlink(missing_ok=True)
            if "lifecycle" not in removed:
                removed.append("lifecycle")
    short = arg.rsplit("/", 1)[-1]
    if re.fullmatch(r"[\w.-]{1,100}", short) and not short.startswith("."):
        pdir = greenlight.STATE / "prompts" / short
        if pdir.is_dir():
            for kind in KINDS:
                pf = pdir / f"{kind}.md"
                if pf.exists():
                    pf.unlink(missing_ok=True)
                    if "prompts" not in removed:
                        removed.append("prompts")
            if (af := _agents_file(short)).exists():
                af.unlink(missing_ok=True)
                if "prompts" not in removed:
                    removed.append("prompts")
            with contextlib.suppress(OSError):
                pdir.rmdir()
    a = autorun()
    drop_keys = {arg} | ({forge_path} if same_short else set())
    if any(k in a for k in drop_keys):
        for k in drop_keys:
            a.pop(k, None)
        _atomic_write(greenlight.STATE / "autorun.json", json.dumps(a, indent=1))
        removed.append("autorun")
    return sorted(removed)


def _repo_still_in_ade(arg, forge_path, checkouts):
    """True when the active ADE backend still lists the repo after unregistering (e.g. Orca or an open Basement shell)."""
    try:
        rows = greenlight.orca("repo", "list").get("repos") or []
    except Exception:
        return False
    short = arg.rsplit("/", 1)[-1]
    want_paths = set(checkouts)
    for r in rows:
        if not isinstance(r, dict):
            continue
        rpath = str(r.get("path") or r.get("id") or "")
        if want_paths and rpath in want_paths:
            return True
        key = (r.get("gitRemoteIdentity") or {}).get("canonicalKey") or ""
        _, _, fp = key.partition("/")
        if forge_path and fp == forge_path:
            return True
        if not want_paths and not forge_path and r.get("displayName") == short:
            return True
    return False


def _parse_remove_request(arg, stdin):
    """Validate repo-remove inputs; return (stem, forge_path, checkout) or an error string."""
    stem = _lifecycle_key(arg)
    if not stem:
        return "bad repo"
    try:
        o = json.loads(stdin or "{}")
    except ValueError:
        return "bad request"
    if not isinstance(o, dict):
        return "bad request"
    forge_path = str(o.get("path") or "").strip()
    if forge_path and not _lifecycle_key(forge_path):
        return "bad repo path"
    checkout = str(o.get("checkout") or "").strip()
    if checkout and (not checkout.startswith(("/", "~/")) or ".." in checkout.split("/")):
        return "bad checkout path"
    return stem, forge_path, checkout


def _remove_repo(arg, stdin):
    """Unregister a repo from Greenlight (repos.json) and clear its saved lifecycle, prompts, and autorun config."""
    import ade_basement
    parsed = _parse_remove_request(arg, stdin)
    if isinstance(parsed, str):
        return {"error": parsed}
    stem, forge_path, checkout = parsed
    try:
        match = (ade_basement.resolve_saved(checkout) if checkout
                 else ade_basement.resolve_saved(arg, forge_path=forge_path or None))
    except RuntimeError as e:
        return {"error": str(e)}
    if not forge_path and match:
        forge_path = ade_basement._forge_path(match)
    unregistered = []
    if match:
        ade_basement.forget(match)
        unregistered.append(match)
    removed_config = _purge_repo_config(arg, stem, forge_path or None)
    cur_ade = _ade_name()
    checkouts = unregistered or ([checkout] if checkout else [])
    still_in_ade = _repo_still_in_ade(arg, forge_path or None, checkouts)
    note = ""
    if still_in_ade:
        note = ("Removed from Greenlight. Close any open Basement terminal in it for it to disappear from the sidebar."
                if cur_ade == "native" else
                f"Removed Greenlight's settings for {arg}. It is still registered in {cur_ade.title()} — "
                "hide or remove it there to stop listing its workspaces.")
    diag.event("repo", op="remove", ade=cur_ade, repo_h=diag.h(arg),
               unregistered=len(unregistered), still_in_ade=still_in_ade)
    return {
        "ok": True,
        "repo": arg,
        "unregistered": unregistered,
        "removed_config": removed_config,
        "still_in_ade": still_in_ade,
        "ade": cur_ade,
        **({"note": note} if note else {}),
    }


def settings(op, arg, stdin):
    """The app's Settings: a repo's lifecycle, host preference, standing instructions, and memory notes."""
    import dash_settings  # noqa: PLC0415
    return dash_settings.settings(
        op, arg, stdin,
        repo_hosts_fn=repo_hosts,
        remove_repo_fn=_remove_repo,
        import_op_fn=import_op,
        lifecycle_key_fn=_lifecycle_key,
        set_repo_host_fn=_set_repo_host,
        find_repo_path_fn=_find_repo_path,
        memory_dir=MEMORY,
    )


def steward_op(op, arg):
    """Toggle steward mode, confirm head/target drift, or read per-MR activity on a workspace card."""
    key, row = ws_state.resolve_card_key(arg)
    ping_key = None
    if op in ("on", "off"):
        c, ping_key = ws_state.set_steward(key, op == "on", row=row)
    elif op == "confirm":
        c, ping_key = ws_state.confirm_drift(key)
    elif op == "log":
        c = ws_state.load(key)
    else:
        return {"error": f"unknown steward op: {op}"}
    if ping_key or op == "off":
        with contextlib.suppress(Exception):
            open_pings = greenlight.pinged()
            to_close = ([ping_key] if ping_key and ping_key in open_pings else []) + (
                [k for k in open_pings if k.startswith(f"@rereview:{key}:")] if op == "off" else []
            )
            for pk in dict.fromkeys(to_close):
                greenlight.resolve(pk, f"steward {op}")
    return {"ok": True, "name": (row or {}).get("name") or arg, "card": key,
            "steward": bool(c.get("steward")), "steward_drift": c.get("steward_drift"),
            "activity": ws_state.activity_of(c, limit=40)}


def _full_send_conf():
    c = fullsend.conf()
    return {**c, "label": fullsend.label(c)}


def _full_send_fields(r, members=None):
    """A puck's full-send flag and since-when (scripts/fullsend.py), for the Full send tab."""
    m = fullsend.member(r.get("path"), r.get("card"), r.get("id"), fullsend._branch(r), snapshot=members)
    return {"full_send": bool(m), "full_send_since": (m or {}).get("since")}


def fullsend_op(op, arg):
    """Hand a workspace to Chief (on) or give it back (off). Joining turns Steward on; leaving restores it as it was."""
    key, row = ws_state.resolve_card_key(arg)
    row = row or {}
    name, path = row.get("name") or arg, row.get("path") or ""
    if op == "on" and not path:  # never pre-authorise a name: a workspace made later under it would inherit the merge
        return {"ok": False, "error": f"{arg}: no such workspace in the last scan"}
    if op == "on":
        prev = bool(ws_state.load(key).get("steward"))
        _, changed = fullsend.set_member(path, name, key, True, prev_steward=prev, wid=row.get("id") or "", branch=fullsend._branch(row))
        if changed and not prev:
            ws_state.set_steward(key, True, row=row)
        if changed:
            conf = fullsend.conf()
            ws_state.record_activity(key, "Handed to Chief (full send)", kind="full_send", step=(row.get("next") or {}).get("step") or "",
                                     detail=f"driving it to merge with {fullsend.label(conf)}", model=conf["model"])
    elif op == "off":
        entry, changed = fullsend.set_member(path, name, key, False)
        if changed:
            if entry and not entry.get("prev_steward"):
                steward_op("off", key)
            ws_state.record_activity(key, "Returned to the board", kind="full_send", step=(row.get("next") or {}).get("step") or "")
    else:
        return {"error": f"unknown fullsend op: {op}"}
    c = ws_state.load(key)
    m = fullsend.member(path, key, row.get("id"), fullsend._branch(row))
    return {"ok": True, "name": name, "card": key, "full_send": bool(m), "full_send_since": (m or {}).get("since"),
            "steward": bool(c.get("steward")), "activity": ws_state.activity_of(c, limit=ws_state.CAPS["activity"])}


STATS_WINDOWS = {"7d": 7, "30d": 30}


def _repo_names():
    """{repo_h: "owner/repo"} for the repos this machine knows: the last scan's rows, registered repos, automations' checkouts
    and the decision record. Only for this page: diag.py bench itself stays hashed."""
    projects = set()
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
        projects |= {r["project"] for r in json.loads((greenlight.STATE / "last.json").read_text())["rows"]
                     if isinstance(r, dict) and isinstance(r.get("project"), str) and r["project"]}
    with contextlib.suppress(OSError, ValueError, TypeError):
        raw = json.loads((greenlight.STATE / "repos.json").read_text())
        for path in raw if isinstance(raw, list) else ():
            if isinstance(path, str) and path and (p := diag.repo_of(os.path.expanduser(path))):
                projects.add(p)
    with contextlib.suppress(OSError, ValueError, AttributeError):
        for a in json.loads((greenlight.STATE / "automations.json").read_text()).values():
            if isinstance(a, dict) and a.get("cwd") and (p := diag.repo_of(os.path.expanduser(a["cwd"]))):
                projects.add(p)
    with contextlib.suppress(OSError):
        import decisions  # noqa: PLC0415
        projects |= {r["repo"] for r in decisions.load() if isinstance(r.get("repo"), str) and r["repo"]}
    return {diag.h(p): p for p in projects}


def stats(window):
    """The Stats sheet's payload: diag.py bench over the last 7 or 30 days, each repo_h given its name where it's known."""
    import bench  # noqa: PLC0415
    days = STATS_WINDOWS[window]
    with diag.span("stats", op=window):
        out = bench.compute(time.time() - days * 86400)
    names = _repo_names()
    for rows in (out["spend"]["rows"], out["steps"], out["dwell"]["by_repo"], out["hotspots"]):
        for r in rows:
            r["repo"] = names.get(r.get("repo_h")) if r.get("repo_h") else None
    return {"window": window, **out}


def oops(a, e):
    """A dash op's caught failure, for diag: the op, the exception type and class, never the message."""
    diag.event("dash_error", op=a[0], sub=a[1] if a[0] in ("task", "tree", "steward") else None, **diag.failure(e))


def trees_payload(listings=None, listed_at=None):
    """The Basement's sidebar: every worktree with its live agent and greenlight's state, the tmux panes' states, usage.
    listedAt: when its worktrees were listed, on this host's clock (listed_at: the stream's, taken before its listing), so the app
    never takes an older listing over a newer one that landed first."""
    at = time.time() if listed_at is None else listed_at
    _shared = _current_shared()
    failed: list[str] = []
    ts = trees(failed, listings)
    tmux_ok = add_resume(ts, [(w["path"], {"state": w["agent"]}) for w in ts])
    has_ug = isinstance(_shared, dict) and "usage" in _shared
    has_hm = isinstance(_shared, dict) and "host_metrics" in _shared
    if isinstance(_shared, dict) and has_ug and has_hm:
        ug, hm = _shared["usage"], _shared["host_metrics"]
        bp, rh, sf, pe = basement_panes(), repo_hosts(ts), scan_facts(), pane_events()
    else:
        from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415
        with ThreadPoolExecutor(max_workers=4) as pool:
            f_bp = pool.submit(basement_panes)
            f_rh = pool.submit(repo_hosts, ts)
            f_ug = None if has_ug else pool.submit(usage_now)
            f_hm = None if has_hm else pool.submit(host_metrics_now)
            sf, pe = scan_facts(), pane_events()
            bp, rh = f_bp.result(), f_rh.result()
            ug = _shared["usage"] if has_ug and isinstance(_shared, dict) else (f_ug.result() if f_ug else [])
            hm = _shared["host_metrics"] if has_hm and isinstance(_shared, dict) else (f_hm.result() if f_hm else None)
    # listOk: the listing is complete (tmux and every ADE answered): a worktree or session it lacks may still be there
    return {"trees": ts, "listOk": tmux_ok and not failed, "listedAt": at, "panes": bp, "repoHosts": rh,
            "agents": harness.uncapped_first(greenlight.CONFIG.get("agents") or ["claude", "codex"]),  # the page's default: one with quota
            "usage": ug,
            **({"hostMetrics": hm} if hm else {}), **({"pane_events": pe} if pe else {}), **sf}


# Puck fields the stream leaves out: no app or page code reads them, and on a busy board the radar's entries were over half
# of a frame. snapshot() keeps them for the page's and suggest's facts, the board and the scan's own readers.
_STREAM_DROP = frozenset({"overlaps", "overlap_counts"})


def _stream_snapshot(s):
    """s with its pucks rebuilt without _STREAM_DROP's fields (new dicts: snapshot()'s own are left as they were)."""
    if isinstance(s, dict) and isinstance(s.get("pucks"), list):
        s["pucks"] = [{k: v for k, v in p.items() if k not in _STREAM_DROP} if isinstance(p, dict) else p for p in s["pucks"]]
    return s


def _frame(with_trees):
    """One stream line. with_trees: the Basement's payload rides along as `basement`, built from the same worktree listing as
    Center's pucks, so the two floors never disagree about an agent (one feed, one cadence)."""
    if not with_trees:
        return _stream_snapshot(snapshot())
    at = time.time()
    live = live_agents()
    _remember_board_agents(live, at)
    with _shared_frame_ctx({"local_work": {}}):
        s = _stream_snapshot(snapshot(live=live))
        try:
            native = ADES is None and ade.is_native()
            s["basement"] = trees_payload({"native": [w for w, _ in live.values()]}, at) if native else trees_payload()
        except Exception as e:  # Center's frame still goes out; the app falls back to `dash.py trees` for the sidebar
            oops(["stream"], e)
    return s


_poked = False  # a SIGUSR1 since the last nap: the stream's next frame now (the --uitest suite's, after it changes what a frame reads)
_WAKE_R: int | None = None
_POKE_FD: int | None = None  # the stream's stdin, moved off fd 0: a line from the app (after an action) ends the nap as SIGUSR1 does
_RELAY_SOCK = None
_RELAY_EVENTS: list[dict] = []
_RELAY_LAST: dict[tuple[str, str, str], float] = {}


def _poke(*_):
    global _poked
    _poked = True


def _take_stdin():
    """The stream's stdin as a private fd for the app's pokes, and fd 0 /dev/null: our children (tmux, git, an ADE's CLI) never
    read the app's pipe or wait on it. None when there's no stdin to take."""
    try:
        fd = os.dup(0)
    except OSError:
        return None
    try:
        null = os.open(os.devnull, os.O_RDONLY)
    except OSError:
        os.close(fd)
        return None
    os.dup2(null, 0)
    os.close(null)
    return fd


def _give_stdin(fd):
    """Undo _take_stdin: fd 0 is the stream's stdin again (a test's process, or a stream run by hand)."""
    if fd is not None:
        with contextlib.suppress(OSError):
            os.dup2(fd, 0)
        with contextlib.suppress(OSError):
            os.close(fd)


def _woken(ready):
    """Read what woke the nap: the signal pipe (SIGUSR1 set _poked itself) or the app's poke on stdin. True for a poke; the
    stdin's EOF (an app that closes it, as every caller did before pokes) ends the watch, so the nap never spins on it."""
    global _POKE_FD
    poked = False
    for fd in ready:
        if _RELAY_SOCK is not None and fd == _RELAY_SOCK.fileno():
            events = hook_relay.receive(_RELAY_SOCK)
            now = time.monotonic()
            if len(_RELAY_LAST) > 512:
                _RELAY_LAST.clear()
            for ev in events:
                key = ev["ws"], ev["session"], ev["event"]
                if ev["event"] == "artifact" or now - _RELAY_LAST.get(key, -1e9) >= 0.25:
                    _RELAY_EVENTS.append(ev)
                    _RELAY_LAST[key] = now
                    poked = True
            continue
        try:
            data = os.read(fd, 256)
        except OSError:
            data = b""
        if fd == _POKE_FD:
            if data:
                poked = True
            else:
                _POKE_FD = None
    return poked


def _nap(every):
    """Sleep `every` seconds with 0 idle wakeups via wakeup pipe, cut short immediately on SIGUSR1 or a line on the stream's stdin."""
    global _poked
    end = time.monotonic() + every
    while not _poked:
        rem = end - time.monotonic()
        if rem <= 0:
            break
        fds = [fd for fd in (_WAKE_R, _POKE_FD, _RELAY_SOCK.fileno() if _RELAY_SOCK else None) if fd is not None]
        wait = rem if _WAKE_R is not None else min(0.1, rem)  # no wakeup pipe (not the main thread): poll, still cut short on SIGUSR1
        if not fds:
            time.sleep(wait)
            continue
        try:
            ready, _, _ = select.select(fds, [], [], wait)
        except InterruptedError:
            continue
        except (OSError, ValueError):
            time.sleep(min(0.1, rem))
            continue
        if _woken(ready):
            break
    _poked = False


def _frame_digest(s):
    """Stable digest of board state (excluding per-tick timestamps/usage/metrics/basement) for stream `rev`."""
    core = {k: v for k, v in s.items() if k not in ("ts", "usage", "hostMetrics", "basement", "basement_error", "rev", "seq", "kind", "basement_rev", "base_seq")}
    return hashlib.sha1(json.dumps(core, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _basement_digest(b):
    """Stable digest of Basement sidebar state (excluding volatile timestamps/metrics/one-shot events)."""
    if not isinstance(b, dict):
        return ""
    core = {k: v for k, v in b.items() if k not in ("ts", "listedAt", "usage", "hostMetrics", "pane_events")}
    return hashlib.sha1(json.dumps(core, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _strip_unchanged_thumbs(pucks: list[dict], sent_thumbs: dict[str, str]) -> list[dict]:
    """Return shallow-copied pucks with `mr.verify.thumbs` omitted when `thumbs_hash` matches last sent."""
    out: list[dict] = []
    cur_hashes: dict[str, str] = {}
    for p in pucks:
        mr = p.get("mr")
        v = mr.get("verify") if isinstance(mr, dict) else None
        th = v.get("thumbs_hash") if isinstance(v, dict) else None
        name = p.get("name") or ""
        if isinstance(mr, dict) and th and isinstance(v, dict) and "thumbs" in v:
            cur_hashes[name] = th
            if sent_thumbs.get(name) == th:
                v2 = {k: val for k, val in v.items() if k != "thumbs"}
                out.append({**p, "mr": {**mr, "verify": v2}})
                continue
        out.append(p)
    sent_thumbs.clear()
    sent_thumbs.update(cur_hashes)
    return out


_DELTA_META_KEYS = frozenset({"ts", "usage", "hostMetrics", "basement", "basement_error", "rev", "seq", "kind", "basement_rev", "base_seq", "pane_events"})


def _stream_state() -> dict:
    """One `dash.py stream`'s framing state. boot: a restarted stream's revs never repeat the last one's, so the page keeps its
    skip-render signature (rev) across restarts."""
    return {
        "seq": 0, "rev": 0, "basement_rev": 0, "last_digest": "", "last_basement_digest": "",
        "sent_full": False, "sent_thumbs": {}, "sent_keys": set(), "had_host_metrics": False,
        "boot": f"{os.getpid():x}.{time.time_ns():x}",
    }


def _next_rev(s: dict, st: dict) -> tuple[str, bool]:
    """The frame's rev, "<boot>:<n>" with n bumped when the board changed, and whether it did."""
    digest = _frame_digest(s)
    changed = digest != st["last_digest"]
    if changed:
        st["rev"] += 1
        st["last_digest"] = digest
    return f"{st['boot']}:{st['rev']}", changed


def _encode_delta_frame(s: dict, st: dict, *, with_trees: bool = False) -> dict:
    """Apply GREENLIGHT_STREAM_DELTA=1 heartbeat/delta framing with seq/rev/thumbs_hash tracking."""
    rev, center_changed = _next_rev(s, st)
    b_digest = _basement_digest(s.get("basement")) if "basement" in s else ""
    basement_changed = ("basement" in s) and (b_digest != st["last_basement_digest"])
    if basement_changed:
        st["basement_rev"] += 1
        st["last_basement_digest"] = b_digest
    st["seq"] += 1
    meta = {"seq": st["seq"], "rev": rev, "basement_rev": st["basement_rev"]}
    b_err = {"basement_error": True} if (with_trees and "basement" not in s) else {}
    cur_center_keys = {k for k in s if k not in _DELTA_META_KEYS}
    if not st["sent_full"]:
        st["sent_full"] = True
        st["sent_keys"] = cur_center_keys
        st["had_host_metrics"] = "hostMetrics" in s
        st["sent_thumbs"] = {
            p["name"]: p["mr"]["verify"]["thumbs_hash"]
            for p in s.get("pucks") or []
            if isinstance(p.get("mr"), dict) and isinstance(p["mr"].get("verify"), dict) and p["mr"]["verify"].get("thumbs_hash")
        }
        return {"kind": "full", **meta, **s}
    pane_evs = (s.get("basement") or {}).get("pane_events") or []
    hm_field = {"hostMetrics": s["hostMetrics"]} if "hostMetrics" in s else ({"hostMetrics": None} if st.get("had_host_metrics") else {})
    st["had_host_metrics"] = "hostMetrics" in s
    # listedAt: when this frame listed the worktrees it says are unchanged, so the app can put that listing back over a one-off
    # fetch's older answer (or a failed fetch's listOk false), and never over a newer one
    listed = {"listedAt": s["basement"]["listedAt"]} if not basement_changed and "listedAt" in (s.get("basement") or {}) else {}
    if not center_changed and not basement_changed:
        return {"kind": "heartbeat", **meta, "ts": s["ts"], "usage": s.get("usage", []), **hm_field, **b_err, **listed, "pane_events": pane_evs}
    out: dict = {"kind": "delta", "base_seq": st["seq"] - 1, **meta, "ts": s["ts"], "usage": s.get("usage", []), **hm_field, **b_err, **listed}
    if center_changed:
        for k in st.get("sent_keys", set()) - cur_center_keys:
            out[k] = None
        for k in cur_center_keys:
            out[k] = _strip_unchanged_thumbs(s[k], st["sent_thumbs"]) if k == "pucks" else s[k]
        st["sent_keys"] = cur_center_keys
    if basement_changed:
        out["basement"] = s["basement"]
    elif pane_evs:
        out["pane_events"] = pane_evs
    return out


def _queue_relay_events(pending: dict[tuple[str, str], dict], received: list[dict]) -> None:
    for ev in received:
        pending[(ev["session"], ev["event"])] = ev | {"seen": time.time()}


def _relay_frame(s: dict, pending: dict[tuple[str, str], dict], seen: dict[str, str]) -> None:
    """Only a freshly read pane state may turn a hook wakeup into orchestration work."""
    if "basement" not in s:
        return
    basement = s.get("basement") or {}
    panes = basement.get("panes") or {}
    rows = {r.get("path"): r for r in basement.get("trees") or [] if isinstance(r, dict)}
    now = time.time()
    for key, ev in list(pending.items()):
        session = ev["session"]
        if ev["ws"] not in rows:
            pending.pop(key, None)
            continue
        if ev["event"] == "artifact":
            if session in panes and session in (rows[ev["ws"]].get("agentSessions") or []):
                basement.setdefault("pane_events", []).append({"op": "preview", "path": ev["ws"], "ts": int(now * 1000)})
                pending.pop(key, None)
            elif now - ev["seen"] >= 1.5:
                pending.pop(key, None)
            continue
        state = (panes.get(session) or {}).get("state")
        if state in ("working", "waiting", "done"):
            previous = seen.get(session)
            seen[session] = state
            wanted = "waiting" if ev["event"] in ("permission", "question") else "done" if ev["event"] == "stop" else None
            if wanted == state and previous != state:
                diag.event("relay", op="confirmed", reason=ev["event"], ws_h=diag.h(ev["ws"]),
                           secs=max(0.0, now - ev.get("at", now)))
                try:
                    import microtick  # noqa: PLC0415

                    if microtick.local_enabled():
                        microtick.enqueue(ev["ws"], f"agent_{state}", blocking=False)
                except Exception as err:  # noqa: BLE001 - the stream still carries the fresh state
                    diag.event("relay", op="enqueue", **diag.failure(err))
            if wanted is None or wanted == state:
                pending.pop(key, None)
        if now - ev["seen"] >= 1.5:
            pending.pop(key, None)
    # Keep the prior pane state current even when no hook fired in this frame.
    # A second permission prompt after working is a new transition to waiting.
    seen.clear()
    seen.update({session: pane["state"] for session, pane in panes.items()
                 if isinstance(pane, dict) and pane.get("state") in ("working", "waiting", "done")})


def _stream(every, with_trees=False):
    global _WAKE_R, _POKE_FD, _RELAY_SOCK
    signal.signal(signal.SIGUSR1, _poke)
    poke_fd = _POKE_FD = _take_stdin()
    delta_mode = os.environ.get("GREENLIGHT_STREAM_DELTA") == "1"
    st = _stream_state()
    _RELAY_SOCK = hook_relay.listen() if with_trees else None
    pending: dict[tuple[str, str], dict] = {}
    seen: dict[str, str] = {}
    wake_r = wake_w = None
    prev_wake = -1
    with contextlib.suppress(OSError, ValueError):  # ValueError: set_wakeup_fd off the main thread
        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)
        prev_wake = signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)
        _WAKE_R = wake_r
    try:
        while True:
            received = list(_RELAY_EVENTS)
            _queue_relay_events(pending, received)
            _RELAY_EVENTS.clear()
            try:
                s = _frame(with_trees)
                if isinstance(s, dict) and "ts" in s:
                    _relay_frame(s, pending, seen)
                wire = s
                if isinstance(s, dict) and "ts" in s:
                    if delta_mode:
                        wire = _encode_delta_frame(s, st, with_trees=with_trees)
                    else:
                        s["rev"] = _next_rev(s, st)[0]
                        wire = s
                print(json.dumps(wire, separators=(",", ":")), flush=True)
                for ev in received:
                    diag.event("relay", op="visible", reason=ev["event"], ws_h=diag.h(ev["ws"]),
                               secs=max(0.0, time.time() - ev.get("at", time.time())))
            except BrokenPipeError:
                return
            except Exception as e:
                st["sent_full"] = False
                st["sent_thumbs"].clear()
                oops(["stream"], e)
                try:
                    print(json.dumps({"error": str(e)[:300]}, separators=(",", ":")), flush=True)
                except BrokenPipeError:
                    return
            else:
                try:
                    record(s["pucks"])
                except Exception as e:
                    oops(["stream"], e)
            _nap(min(every, 0.35) if pending else every)
    finally:
        hook_relay.close(_RELAY_SOCK)
        _RELAY_SOCK = None
        _WAKE_R = _POKE_FD = None
        _give_stdin(poke_fd)
        if prev_wake >= 0 or wake_w is not None:
            with contextlib.suppress(OSError, ValueError):
                signal.set_wakeup_fd(prev_wake)
        for fd in (wake_r, wake_w):
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)


def _model_opts(a):
    opt = {k: a[a.index("--" + k) + 1] for k in ("model", "effort") if "--" + k in a[:-1]}
    if ("model" in opt and not re.fullmatch(r"[\w.:/-]{1,80}", opt["model"])) or (
            "effort" in opt and not re.fullmatch(r"[\w.-]{1,40}", opt["effort"])):
        sys.exit("bad --model/--effort")
    try:
        fbs = harness.parse_fallback_flags(a, value_flags=("--model", "--effort"))
    except ValueError:
        sys.exit("bad --fallback")
    if fbs is not None:
        opt["fallbacks"] = fbs
    return opt


def _cli_json(a, fn, base=None, cap=200, err_extra=None):
    base = base or {}
    try:
        out = fn()
        line = json.dumps({**base, **out} if isinstance(out, dict) else out)
    except Exception as e:
        oops(a, e)
        line = json.dumps({**base, **(err_extra or {}), "error": str(e)[:cap]})
    _print_answer(line)


def _print_answer(line):
    """An RPC's one JSON line. The app may have cancelled it (a newer ask from the same window): the pipe is gone and nobody
    reads the answer, so that is no error. stdout goes to /dev/null so the exit's flush doesn't raise again."""
    try:
        print(line, flush=True)
    except BrokenPipeError:
        with contextlib.suppress(OSError):
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def _cli_run(a):
    kind = a[a.index("--kind") + 1] if "--kind" in a[:-1] else ""
    if kind and not re.fullmatch(r"[a-z_]{1,32}", kind):
        sys.exit("bad --kind")
    saved, unattended = "--saved" in a[2:], "--unattended" in a[2:]
    prompt = "" if saved and sys.stdin.isatty() else sys.stdin.read().strip()[:8000]
    _cli_json(a, lambda: run(a[1], prompt, kind=kind, saved=saved, unattended=unattended) if prompt or saved else {"error": "empty prompt"}, {"name": a[1]})


def _cli_ask_answer(a):
    opt = _model_opts(a)
    try:
        if a[0] == "ask":
            sug = "--suggest" in a[2:]
            with diag.span("ask") as sp:
                r = ask_user(a[1], suggest=sug, **opt)
                sp["op"] = "error" if r.get("error") else "suggest" if sug else r.get("kind")
            print(json.dumps(r))
            return
        batch, chat, pick = "--batch" in a[2:], "--chat" in a[2:], "--pick" in a[2:]
        text = sys.stdin.read().strip()[:200000 if batch else 4000]
        with diag.span("answer", op="batch" if batch else "chat" if chat else "answer") as sp:
            if not text:
                r = {"error": "empty answer"}
            elif batch:
                try:
                    r = answer_batch(a[1], (json.loads(text) or {}).get("answers"))
                except (ValueError, AttributeError):
                    r = {"error": "no answers to send"}
            else:
                r = answer(a[1], text, chat=chat, pick=pick)
            sp["result"] = "fail" if r.get("error") else r.get("via") or "pass"
        print(json.dumps({"name": a[1], **r}))
    except Exception as e:
        oops(a, e)
        print(json.dumps({"name": a[1], "error": str(e)[:200]}))


def _cli_log_op(a):
    import log_view  # noqa: PLC0415
    req = int(a[3]) if len(a) == 4 else None
    base = {"name": a[1], **({"req": req} if req is not None else {})}
    fn = (lambda: log_extras(a[1])) if a[0] == "logextras" else (
        lambda: dict(zip(("text", "removed"), log_view.redact(sys.stdin.read(4 << 20), (a[1], _ws_path(a[1]) or ""))))
    )
    _cli_json(a, fn, base)


def _cli_tree(a):
    op, arg = a[1], a[2]
    dispatch = {
        "info": lambda: {**tree_info(arg), **tree_session(arg)},
        "merge": lambda: tree_merge(arg, automatic=False),
        "auto-merge": lambda: tree_merge(arg, automatic=True),
        "ready": lambda: tree_ready(arg),
        "signoff": lambda: tree_signoff(arg),
        "rm": lambda: tree_rm(arg, "--force" in a[3:], sys.stdin.read()[:2000]),
        "goal": lambda: tree_goal(arg, sys.stdin.read()[:2000]),
        "diff": lambda: tree_diff(arg, sys.stdin.read(20).strip()),
        "new": lambda: tree_new(arg, json.loads(sys.stdin.read(8193) or "{}")),
        "attempt": lambda: tree_attempt(arg, sys.stdin.read(2048)),
        "reset-attempts": lambda: tree_reset_attempts(arg),
        "preview": lambda: tree_preview(arg, sys.stdin.read(4096)),
        "feedback": lambda: feedback(arg, sys.stdin.read(FEEDBACK_MAX * 2)),
        "hold": lambda: tree_hold(arg, sys.stdin.read(8).strip() == "on"),
        "cfg": lambda: tree_cfg(arg, sys.stdin.read(8193)),
    }
    _cli_json(a, dispatch[op], {"op": op, "path": arg}, cap=300)


_TREE_OPS = frozenset({"info", "rm", "goal", "cfg", "merge", "auto-merge", "ready", "signoff", "new",
                       "diff", "attempt", "reset-attempts", "preview", "feedback", "hold"})


def _cli_named_ws(a):
    cmd = a[0]
    if cmd == "page":
        _cli_json(a, lambda: page(a[1], "--fresh" in a, "--quick" in a, **_model_opts(a)), {"name": a[1]})
    elif cmd == "suggest":
        _cli_json(a, lambda: suggest(a[1], **_model_opts(a)), {"name": a[1]})
    elif cmd == "run":
        _cli_run(a)
    elif cmd in ("ask", "answer"):
        _cli_ask_answer(a)
    elif cmd == "transcript":
        before = a[a.index("--before") + 1] if "--before" in a[:-1] else None
        if before and not re.fullmatch(r"[\w.-]{1,200}:\d{1,9}", before):
            sys.exit("bad --before")
        _cli_json(a, lambda: transcript(a[1], before), {"name": a[1]})
    else:
        return False
    return True


def _cli_misc(a):
    if a[:1] == ["park"] and len(a) == 3 and NAME_RE.match(a[1]) and a[2] in ("on", "off"):
        _cli_json(a, lambda: park(a[1], a[2] == "on"), {"name": a[1]})
    elif a[:1] == ["task"] and len(a) == 3 and NAME_RE.match(a[2]):
        _cli_json(a, lambda: task(a[1], a[2], sys.stdin.read().strip()[:20 << 20]), {"op": a[1], "arg": a[2]}, cap=300)
    elif a[:1] in (["logextras"], ["logshare"]) and len(a) in (2, 4) and NAME_RE.match(a[1]) and (len(a) == 2 or (a[2] == "--req" and a[3].isdigit())):
        _cli_log_op(a)
    elif a[:1] == ["turn"] and len(a) == 2 and SESSION_RE.match(a[1]):
        _cli_json(a, lambda: turn(a[1]), {"session": a[1]})
    elif a[:1] == ["steward"] and len(a) == 3 and a[1] in ("on", "off", "confirm", "log") and (NAME_RE.match(a[2]) or ws_state.MR_REF_RE.match(a[2])):
        _cli_json(a, lambda: steward_op(a[1], a[2]), {"op": a[1], "name": a[2]}, cap=300)
    elif a[:1] == ["fullsend"] and len(a) == 3 and a[1] in ("on", "off") and (NAME_RE.match(a[2]) or ws_state.MR_REF_RE.match(a[2])):
        _cli_json(a, lambda: fullsend_op(a[1], a[2]), {"op": a[1], "name": a[2]}, cap=300, err_extra={"ok": False})
    elif a[:2] == ["fullsend", "config"]:
        try:
            fullsend.main(a[1:])
        except SystemExit:
            print(json.dumps({"ok": False, "error": "usage: dash.py fullsend config [--model M] [--effort E]", **fullsend.conf()}))
    elif a[:1] == ["tree"] and len(a) >= 3 and a[1] in _TREE_OPS and re.fullmatch(r"/[\w./@+-]{1,300}", a[2]) and ".." not in a[2]:
        _cli_tree(a)
    else:
        return False
    return True


def main():
    a = sys.argv[1:]
    if a[:1] == ["snapshot"]:
        print(json.dumps(snapshot(), separators=(",", ":")))
    elif a[:1] == ["stream"]:
        try:
            every = max(1.0, float(a[1])) if len(a) > 1 else 10.0
        except ValueError:
            every = 10.0
        _stream(every, with_trees="--trees" in a)
    elif a[:1] == ["trees"]:
        print(json.dumps(trees_payload(), separators=(",", ":")))
    elif a[:1] == ["board"] and a[1:] in (["--all", "--json"], ["--json", "--all"]):
        print(json.dumps(board_json()))
    elif a[:1] == ["board"] and a[1:] in ([], ["--all"], ["--quick"], ["--all", "--quick"], ["--quick", "--all"]):
        only = False if "--all" in a else None
        if "--quick" in a:
            body, source = board(only=only, with_ids=True, quick=True)
            for label, ts in (("Last full scan", source.scanned), ("Local worktree sample", source.observed)):
                if ts is not None:
                    print(f"{label} · {time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime(ts))}")
            print(body)
        else:
            print(board(only=only))
    elif a[:1] == ["forge"] and a[1:] == ["--all"]:
        print(forge(only=False))
    elif a[:1] == ["forge"] and (len(a) == 1 or (len(a) == 2 and re.fullmatch(r"[\w.-]+(/[\w.-]+)+", a[1]))):
        print(forge(a[1] if len(a) == 2 else None))
    elif a[:1] == ["stats"] and a[1:] in ([], ["--since", "7d"], ["--since", "30d"]):
        window = a[2] if len(a) == 3 else "7d"
        _cli_json(a, lambda: stats(window), {"window": window})
    elif len(a) > 1 and NAME_RE.match(a[1]) and _cli_named_ws(a):
        return
    elif not _cli_misc(a):
        sys.exit(__doc__)


if __name__ == "__main__":
    diag.install("dash")
    main()
