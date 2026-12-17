#!/usr/bin/env python3
"""Cross-worktree overlap radar: which active sibling workspaces of one repo edit the same files, and the same lines.

    conflict_radar.py show [--json]   the radar over ~/.greenlight/last.json's rows (read-only git diffs)

Each active workspace (not parked, done or being planned; its MR not merged or closed; its worktree on disk) is diffed
against the merge base with its target branch: `git diff-index -p --unified=0 <merge-base>` covers its commits and its
uncommitted tracked edits in one pass, in the base's line numbers, so two siblings' hunks compare directly. Untracked
files count as new files (an add/add collision). Workspaces are grouped by repository (Orca's repoId, else forge and
project); two worktrees of one MR or branch are the same work, not siblings.

For each sibling pair, the files both change (minus config.json "conflict_radar.ignore" globs; DEFAULT_IGNORE else) are:
    hunk_conflict   some pair of hunks lies within `buffer` lines of each other (default 3): a likely merge conflict
    file_overlap    the edits are disjoint: advisory, the second to merge may still need a rebase

greenlight.py's scan puts the result on each row as `overlaps`; ws_state.observe keeps it on the card; orchestrate.py
warns dispatched agents (brief_warning), orders launches and merges, and gives overlapping Full send PRs bounded
turns to get through verification and merge. A turn follows the PR across commits and changes to the target tip.

config.json "conflict_radar": {"enabled": true, "ignore": [...globs], "buffer": 3, "defer": true}
Never writes to a working tree or an index. Stdlib only; never imports greenlight.py (the CLI does, for its config).
"""
import fnmatch
import json
import os
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402
import stacks  # noqa: E402
import ws_state  # noqa: E402

DEFAULT_IGNORE = ("*.lock", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "Cargo.lock",
                  "go.sum", "poetry.lock", "uv.lock", "Gemfile.lock", "composer.lock", "Pipfile.lock", "CHANGELOG.md")
BUFFER = 3
HUNK, FILE = "hunk_conflict", "file_overlap"
INACTIVE_OWNERS = {"parked", "done"}
INACTIVE_STEPS = {"parked", "plan", "done", "error"}
VERIFYING_OWNERS = {"agent", "working"}
TURN = 30 * 60  # one scheduled tick at the default cadence
MAX_OVERLAPS, MAX_FILES, MAX_RANGES = 8, 10, 6
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$")


def options(config=None):
    """The radar's settings from config.json's "conflict_radar" block, with defaults."""
    conf = (config or {}).get("conflict_radar") or {}
    conf = conf if isinstance(conf, dict) else {}
    ignore = conf.get("ignore")
    try:
        buffer = max(0, int(conf.get("buffer", BUFFER)))
    except (TypeError, ValueError):
        buffer = BUFFER
    return {"enabled": conf.get("enabled", True) is not False,
            "ignore": tuple(str(g) for g in ignore) if isinstance(ignore, list) else DEFAULT_IGNORE,
            "buffer": buffer, "defer": conf.get("defer", True) is not False}


def ignored(path, globs):
    """A boilerplate file (a lockfile, the changelog) whose overlaps are noise: matched on the path or its basename."""
    base = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatchcase(path, g) or fnmatch.fnmatchcase(base, g) for g in globs)


def active(row):
    """Work that can still collide: not parked/done/planned, the MR still open, the worktree on disk."""
    nxt, mr = row.get("next") or {}, row.get("mr") or {}
    if nxt.get("owner") in INACTIVE_OWNERS or nxt.get("step") in INACTIVE_STEPS:
        return False
    if mr.get("state") in ("merged", "closed"):
        return False
    return bool(row.get("path")) and os.path.isdir(row["path"])


def repo_key(row):
    if row.get("repo_id"):
        return str(row["repo_id"])
    return f"{row.get('forge') or ''}:{row['project']}" if row.get("project") else ""


def work_key(row):
    """Two worktrees of one MR (or one branch) are the same work, never each other's siblings."""
    mr = row.get("mr") or {}
    return (repo_key(row), f"mr:{mr['iid']}" if mr.get("iid") else f"branch:{row.get('branch') or row.get('id')}")


def _unquote(p):
    if len(p) > 1 and p[0] == p[-1] == '"':
        p = p[1:-1].encode().decode("unicode_escape").encode("latin-1").decode("utf-8", "replace")
    return p


def _file_path(line):
    """`--- a/x` / `+++ b/x` → x; /dev/null → None."""
    p = _unquote(line[4:].rstrip("\t").strip())
    return None if p == "/dev/null" else p[2:] if p[:2] in ("a/", "b/") else p


def _binary_path(line):
    """`Binary files a/x and b/x differ` (or /dev/null on either side) → x."""
    body = line[len("Binary files "):-len(" differ")]
    if body.startswith("/dev/null and "):
        p = _unquote(body[len("/dev/null and "):])
        return p[2:] if p.startswith("b/") else p
    if body.endswith(" and /dev/null"):
        p = _unquote(body[:-len(" and /dev/null")])
        return p[2:] if p.startswith("a/") else p
    mid = body.find(" and ")
    while mid != -1:
        left, right = _unquote(body[:mid]), _unquote(body[mid + 5:])
        lp = left[2:] if left.startswith("a/") else left
        rp = right[2:] if right.startswith("b/") else right
        if lp == rp and lp:
            return lp
        mid = body.find(" and ", mid + 5)
    return None


def _step_hunk(line, rem_old, rem_new):
    """Consume one body line of an active hunk. Returns (consumed, rem_old, rem_new)."""
    if line.startswith("-"):
        return True, max(0, rem_old - 1), rem_new
    if line.startswith("+"):
        return True, rem_old, max(0, rem_new - 1)
    if line.startswith("\\"):
        return True, rem_old, rem_new
    if line.startswith(" "):
        return True, max(0, rem_old - 1), max(0, rem_new - 1)
    return False, 0, 0  # malformed/truncated: stop counting and parse this line as a header


def parse_hunks(diff_text):
    """{path: [(start, end, context)]} in the old (base) side's line numbers, from a --unified=0 diff.
    A pure insertion after line N is (N, N); a new file's hunk is (0, 0); a binary diff is (0, 0, 'binary')."""
    out: dict[str, list[tuple[int, int, str]]] = {}
    old, new, rem_old, rem_new = None, None, 0, 0
    for line in (diff_text or "").splitlines():
        if rem_old > 0 or rem_new > 0:
            consumed, rem_old, rem_new = _step_hunk(line, rem_old, rem_new)
            if consumed:
                continue
        if line.startswith("diff --git "):
            old = new = None
        elif line.startswith("--- "):
            old = _file_path(line)
        elif line.startswith("+++ "):
            new = _file_path(line)
        elif line.startswith("Binary files ") and line.endswith(" differ"):
            if bname := _binary_path(line):
                out.setdefault(bname, []).append((0, 0, "binary"))
        elif (m := HUNK_RE.match(line)) and (name := new or old):
            start, count = int(m[1]), 1 if m[2] is None else int(m[2])
            rem_old, rem_new = count, 1 if m[4] is None else int(m[4])
            end = start if count == 0 else start + count - 1
            out.setdefault(name, []).append((start, end, " ".join(m[5].split())[:80]))
    return out


def changes(row, *, base_cache=None, base_lock=None):
    """{path: [(start, end, context)]} for one workspace (commits + uncommitted + untracked), or None when git can't say."""
    p = row.get("path") or ""
    mr = row.get("mr") or {}
    if base_cache is not None and base_lock is not None:
        bkey = (repo_key(row), mr.get("target_branch") or "")
        with base_lock:
            base = base_cache.get(bkey, _MISSING)
        if base is _MISSING:
            base = ws_state.base_ref(p, mr)
            with base_lock:
                base_cache.setdefault(bkey, base)
    else:
        base = ws_state.base_ref(p, mr)
    if not base:
        return None
    mb = (ws_state.git(p, "merge-base", base, "HEAD") or "").strip()
    if not mb:
        return None
    # Plumbing diff-index, not `git diff`: the porcelain refreshes stat-dirty entries and rewrites the index.
    diff_args = ("-c", "core.quotepath=false", "diff-index", "-p", "--unified=0", "--no-color", "--no-ext-diff",
                 "--no-renames", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", mb)
    ls_args = ("ls-files", "--others", "--exclude-standard", "-z")
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_diff = ex.submit(ws_state.git, p, *diff_args)
        f_ls = ex.submit(ws_state.git, p, *ls_args)
        diff, untracked = f_diff.result(), f_ls.result()
    if diff is None or untracked is None:
        return None
    hunks = parse_hunks(diff)
    for f in untracked.split("\0"):
        if f:
            hunks.setdefault(f, []).append((0, 0, ""))
    return hunks


_MISSING = object()


def near(a, b, buffer=BUFFER):
    return a[0] <= b[1] + buffer and b[0] <= a[1] + buffer


def _ranges(rs):
    return [[s, e] for s, e in sorted(set(rs))[:MAX_RANGES]]


def compare(mine, theirs, globs=DEFAULT_IGNORE, buffer=BUFFER):
    """Files both sides change: [{path, severity, lines, sibling_lines, context}], hunk conflicts first."""
    files = []
    for path in sorted(set(mine) & set(theirs)):
        if ignored(path, globs):
            continue
        hits = [(a, b) for a in mine[path] for b in theirs[path] if near(a, b, buffer)]
        ctx = list(dict.fromkeys(c for a, b in hits for c in (a[2], b[2]) if c))[:3]
        files.append({"path": path, "severity": HUNK if hits else FILE,
                      "lines": _ranges((a[0], a[1]) for a, _ in hits) if hits else _ranges((s, e) for s, e, _ in mine[path]),
                      "sibling_lines": _ranges((b[0], b[1]) for _, b in hits) if hits else _ranges((s, e) for s, e, _ in theirs[path]),
                      **({"context": ctx} if ctx else {})})
    files.sort(key=lambda f: (f["severity"] != HUNK, f["path"]))
    return files


def _flip(files):
    return [{**f, "lines": f["sibling_lines"], "sibling_lines": f["lines"]} for f in files]


def _entry(sibling, files):
    mr, nxt = sibling.get("mr") or {}, sibling.get("next") or {}
    n_hunk = sum(f["severity"] == HUNK for f in files)
    return {"ws": sibling.get("name") or "", "card": sibling.get("card") or "", "id": sibling.get("id") or "",
            "branch": sibling.get("branch") or "", "mr": mr.get("ref") or "", "step": nxt.get("step") or "",
            "severity": HUNK if n_hunk else FILE, "n_files": len(files), "n_hunk_files": n_hunk, "files": files[:MAX_FILES]}


def radar(rows, config=None):
    """{row id: [overlap entries]} for every active row that shares files with an active sibling in its repo."""
    opts = options(config)
    if not opts["enabled"]:
        return {}
    groups: dict[str, list[dict]] = {}
    for r in rows:
        if r.get("id") and active(r) and (rk := repo_key(r)):
            groups.setdefault(rk, []).append(r)
    todo = [r for g in groups.values() if len({work_key(r) for r in g}) > 1 for r in g]
    if todo:
        base_cache: dict = {}
        base_lock = threading.Lock()
        with ThreadPoolExecutor(min(8, len(todo))) as ex:
            diffs = dict(zip(
                [r["id"] for r in todo],
                ex.map(lambda r: changes(r, base_cache=base_cache, base_lock=base_lock), todo),
                strict=True,
            ))
    else:
        diffs = {}
    out: dict[str, list[dict]] = {}
    for g in groups.values():
        g = [r for r in g if diffs.get(r["id"])]
        for i, a in enumerate(g):
            for b in g[i + 1:]:
                if work_key(a) == work_key(b):
                    continue
                files = compare(diffs[a["id"]], diffs[b["id"]], opts["ignore"], opts["buffer"])
                if files:
                    out.setdefault(a["id"], []).append(_entry(b, files))
                    out.setdefault(b["id"], []).append(_entry(a, _flip(files)))
    for k, v in out.items():
        v.sort(key=lambda e: (e["severity"] != HUNK, -e["n_hunk_files"], -e["n_files"], e["ws"]))
        # Cap the expensive file details, but the planner needs every hunk edge, even in a busy repo.
        out[k] = v[:MAX_OVERLAPS] + [{**o, "files": []} for o in v[MAX_OVERLAPS:] if o["severity"] == HUNK]
    return out


def annotate(rows, config=None):
    """Set each row's `overlaps` (a scan row field). Returns counts; a failed radar leaves rows without the field."""
    with diag.span("radar") as sp:
        found = radar(rows, config)
        for r in rows:
            r["overlaps"] = found.get(r.get("id"), [])
        n = counts_of(rows)
        sp.update(rows=len(rows), flagged=n["rows"], hunk=n["hunk"], file=n["file"])
    return n


def counts_of(rows):
    out = {"rows": 0, "hunk": 0, "file": 0}
    for r in rows:
        c = counts(r.get("overlaps"))
        out["rows"] += bool(c["hunk"] or c["file"])
        out["hunk"] += c["hunk"]
        out["file"] += c["file"]
    return out


def counts(overlaps):
    """{hunk, file}: siblings this workspace has a hunk conflict / only a file overlap with."""
    ov = overlaps if isinstance(overlaps, list) else []
    return {"hunk": sum(isinstance(o, dict) and o.get("severity") == HUNK for o in ov),
            "file": sum(isinstance(o, dict) and o.get("severity") == FILE for o in ov)}


def _lines(rs):
    return ", ".join("new file" if s == e == 0 else f"L{s}" if s == e else f"L{s}-{e}" for s, e in rs or [])


def short(overlaps):
    """One phrase for a board line: "hunk conflict with a, b; file overlap with c"."""
    ov = [o for o in overlaps or [] if isinstance(o, dict)]
    parts = []
    for sev, label in ((HUNK, "hunk conflict"), (FILE, "file overlap")):
        names = [o.get("ws") or "?" for o in ov if o.get("severity") == sev]
        if names:
            parts.append(f"{label} with {', '.join(names[:3])}" + (f" (+{len(names) - 3})" if len(names) > 3 else ""))
    return "; ".join(parts)


def _file_summary(f):
    if f.get("severity") != HUNK:
        return f"{f['path']} (disjoint edits)"
    if f.get("context") == ["binary"]:
        return f"{f['path']} (binary)"
    ctx = f", in {' / '.join(f['context'][:2])}" if f.get("context") else ""
    return f"{f['path']} (yours {_lines(f.get('lines'))} vs theirs {_lines(f.get('sibling_lines'))}{ctx})"


def brief_warning(overlaps, cap=1200):
    """The block a dispatch prompt carries so the agent avoids (or coordinates) colliding edits. "" when there's none."""
    ov = [o for o in overlaps or [] if isinstance(o, dict) and o.get("files")]
    if not ov:
        return ""
    out = ["SIBLING OVERLAP RADAR: other active workspaces in this repo change the same files. Keep your edits clear of "
           "their lines; where you must touch them, keep the change minimal and expect to rebase onto the sibling when it "
           "merges first. Don't copy or redo the sibling's change here."]
    for o in ov:
        label = "HUNK CONFLICT" if o.get("severity") == HUNK else "file overlap"
        who = ", ".join(x for x in (o.get("mr"), o.get("branch") and f"branch {o['branch']}", o.get("step") and f"at {o['step']}") if x)
        files = "; ".join(_file_summary(f) for f in o["files"][:4])
        more = f" (+{o['n_files'] - 4} more files)" if (o.get("n_files") or 0) > 4 else ""
        out.append(f"- {label} with {o.get('ws') or '?'}" + (f" ({who})" if who else "") + f": {files}{more}")
    text = "\n".join(out)
    return text if len(text) <= cap else text[:cap - 1] + "…"


# ---- orchestrator ordering


def _at(row):
    try:
        return tuple(int(x) for x in str((row.get("life") or {}).get("at") or "0").split("."))
    except ValueError:
        return (0,)


def merging_cmd(cmd):
    return isinstance(cmd, list) and any(tok in ("merge", "checked-merge") for tok in cmd)


def assignment(row, generation):
    mr = row.get("mr") or {}
    return ws_state.digest(json.dumps([generation, row.get("id"), repo_key(row), row.get("branch"), mr.get("iid"),
                                       mr.get("target_branch"), row.get("goal")]))


def priority(row, card, generation, now):
    """A Full send turn is local to one assignment. Keep the clock running when either tip changes."""
    mr = row.get("mr") or {}
    key = assignment(row, generation)
    old = card.get("hunk_priority") or {}
    if old.get("key") != key:
        old = {}
    since = old.get("since", now)
    elapsed = now - since if isinstance(since, int | float) and 0 <= since <= now else 0
    wait = elapsed if old.get("waiting") else 0
    running = bool(old and not old.get("waiting") and elapsed < TURN)
    conflicts = card.get("conflict_recovery") or {}
    if conflicts.get("key") != key:
        conflicts = {}
    try:
        created: tuple[float, ...] = (-datetime.fromisoformat(mr["created_at"]).timestamp(),)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        created = ()
    return {"key": key, "running": running, "wait": wait, "since": now - elapsed,
            "rank": (running, since if running else wait if wait >= TURN else 0),
            "ties": (conflicts.get("repeats", 0), conflicts.get("attempts", 0), wait, created)}


def record_priority(row, card, deferred, now, launch=None):
    """Record only a change of turn, under the same lock as other card updates."""
    turn = row.get("_hunk")
    old = card.get("hunk_priority")
    new = None
    if turn and (deferred or landing(row) and not launch and not turn.get("behind")):
        since = turn["since"] if (turn["wait"] and deferred or turn["running"] and not deferred) else now
        new = {"key": turn["key"], "waiting": deferred, "since": since}
    prior = card.get("hunk_launch")
    if old == new and prior == launch:
        return
    with ws_state.lock():
        current = ws_state.load(row["card"])
        if (current.get("id") not in (None, row["id"]) or current.get("hunk_priority") != old
                or current.get("hunk_launch") != prior
                or ws_state.situation_token(current) != ws_state.situation_token(card)):
            return
        if launch:
            current["hunk_launch"] = card["hunk_launch"] = launch
        else:
            current.pop("hunk_launch", None)
            card.pop("hunk_launch", None)
        if new:
            current["hunk_priority"] = card["hunk_priority"] = new
        else:
            current.pop("hunk_priority", None)
            card.pop("hunk_priority", None)
        ws_state.save(current)


def landing(row):
    """An actionable attempt to land the change. Full send also protects its rebase, CI and final checks."""
    nxt, mr = row.get("next") or {}, row.get("mr") or {}
    owner, step = nxt.get("owner"), nxt.get("step")
    if owner == "greenlight" and merging_cmd(nxt.get("cmd")) and not (row.get("_intents") or {}).get("is_held"):
        return "merging"
    if step == "verified" and owner in VERIFYING_OWNERS and (mr.get("verify") or {}).get("phase") != "fix":
        return "verifying"
    if row.get("_hunk"):
        if step == "ready" and owner == "greenlight":
            return "marking ready"
        if (step == "no_conflicts" or step == "merge" and mr.get("rebase")) and owner in VERIFYING_OWNERS:
            return "resolving conflicts"
        if step == "merge" and owner == "ci" and merging_cmd(nxt.get("cmd")):
            return "awaiting the merge audit"
        if step == "no_conflicts" and owner == "ci":
            return "checking for conflicts"
        if owner == "ci" and step in ("ci_green", "verified", "merge") and mr.get("pipeline") not in ("failed", "canceled"):
            return "waiting on CI"
    return ""


def progress(row):
    """Protect the current turn, then serve overdue PRs oldest wait first. Break readiness ties by work and age."""
    mr = row.get("mr") or {}
    turn = row.get("_hunk") or {}
    rank = {"merging": 4, "awaiting the merge audit": 3, "marking ready": 3, "verifying": 2,
            "waiting on CI": 1, "resolving conflicts": 1, "checking for conflicts": 1}.get(landing(row), 0)
    return (bool(turn.get("launch")), turn.get("rank", (False, 0)), rank, _at(row), bool(mr.get("mergeable")), int(mr.get("approvals") or 0),
            not mr.get("conflicts"), mr.get("pipeline") == "success", turn.get("ties", (0, 0, 0, ())))


def _tie(row):
    return (row.get("name") or "", row.get("id") or "")


def _busy_defers(sib, row):
    """A ready-to-merge PR is not deferred behind an earlier-stage working sibling that isn't merging or verifying."""
    if landing(row) != "merging":
        return True
    return bool(landing(sib)) or (sib.get("next") or {}).get("step") == "verified"


def deferrals(rows, config=None, held_ids=None, *, stack_edges=None):
    """Resolve stacks first, then let an overdue sibling drain the workers on its hunks."""
    if not options(config)["defer"]:
        return {}
    held = set(held_ids or ())
    out: dict[str, str] = {}
    if stack_edges is None:
        stack_edges = stacked(rows)
    for r, base in stack_edges:
        if base["id"] in held:
            continue
        ref = (base.get("mr") or {}).get("ref")
        r["_defer_merge"] = True
        out.setdefault(r["id"], f"deferred: stacked on {base.get('name')}{f' ({ref})' if ref else ''}, which an agent is still "
                                f"changing; rebasing or re-verifying now would only be redone after it")
    # A turn can expire while its worker is still running. Reserve those lines before
    # ranking new work, without granting the worker another turn when it finishes.
    busy = {r["id"]: r for r in rows if r.get("id") and r["id"] not in held and (r.get("next") or {}).get("owner") == "working"}
    contenders: dict[str, dict] = dict(busy)
    overdue = set()
    for r in sorted(sorted(rows, key=_tie), key=progress, reverse=True):
        if not r.get("id"):
            continue
        if r["id"] in busy:
            if r.get("_hunk") and not r["_hunk"]["running"]:
                r["_hunk"]["behind"] = True
            continue
        neighbors = {o.get("id") for o in r.get("overlaps") or [] if isinstance(o, dict) and o.get("severity") == HUNK}
        ahead = [s for k, s in contenders.items() if k in neighbors and repo_key(s) == repo_key(r)
                 and (_busy_defers(s, r) if k in busy else not _stacked_on(s, r))]
        if ahead and r.get("_hunk"):
            # A–B–C: C can work while B waits for A, but renewing C's turn could starve B forever.
            r["_hunk"]["behind"] = True

        if r["id"] not in out and (sib := next((s for s in ahead if s["id"] not in out or s["id"] in busy or s["id"] in overdue), None)):
            # Once B has waited a turn for A, stop C from restarting before A finishes.
            # Only a direct wait on running work qualifies, so this cannot cascade to D.
            active = sib["id"] in busy or (sib.get("_hunk") or {}).get("launch")
            if active and (r.get("_hunk") or {}).get("wait", 0) >= TURN:
                overdue.add(r["id"])
            ref = (sib.get("mr") or {}).get("ref")
            r["_defer_merge"] = bool(sib.get("_hunk") or r.get("_hunk") or sib["id"] in busy)
            reason = "waiting for active work to finish" if sib["id"] in overdue else landing(sib) or "working"
            out[r["id"]] = (f"deferred: hunk conflict with sibling {sib.get('name')}{f' ({ref})' if ref else ''} while it is "
                            f"{reason}. Resume after its turn to avoid another rebase.")
        if r["id"] not in held and (landing(r) or r.get("_hunk") and r["next"]["owner"] == "agent"):
            contenders[r["id"]] = r
    return out


def _stacked_on(child, base):
    mr = child.get("mr") or {}
    return bool(base.get("branch")) and repo_key(child) == repo_key(base) != "" and mr.get("target_branch") == base.get("branch")


def stacked(rows):
    """(row, base row) for each open MR whose target branch is another open MR's branch (a stack: #319 on #318 on
    #317) while an agent still works the base: the base goes first, so its child isn't rebased and verified twice."""
    open_mr = lambda r: (r.get("mr") or {}) and (r.get("mr") or {}).get("state") not in ("merged", "closed")  # noqa: E731
    by_branch = {(repo_key(r), r.get("branch")): r for r in rows if r.get("branch") and repo_key(r) and open_mr(r)}
    parents = {}
    by_id = {r["id"]: r for r in rows if r.get("id")}
    for r in by_id.values():
        base = by_branch.get((repo_key(r), (r.get("mr") or {}).get("target_branch"))) if open_mr(r) and r.get("id") else None
        if base and base is not r and base.get("id") and (base.get("next") or {}).get("owner") in VERIFYING_OWNERS:
            parents[r["id"]] = base["id"]
    for child in stacks.order(parents)[0]:  # malformed cycles have no safe wait order
        yield by_id[child], by_id[parents[child]]


def order_rows(rows):
    """Order siblings among their own positions. A starved winner must also get a real dispatch slot."""
    slots = [i for i, r in enumerate(rows) if r.get("overlaps")]
    if not slots:
        return rows
    by_name = sorted((rows[i] for i in slots), key=_tie)
    ordered = sorted(by_name, key=progress, reverse=True)
    out = list(rows)
    for i, r in zip(slots, ordered, strict=True):
        out[i] = r
    return sorted(out, key=lambda r: not r.get("_deferred") and (r.get("_hunk") or {}).get("wait", 0) >= TURN, reverse=True)


def order_acts(acts, rows):
    """Merge and dispatch the further-along of overlapping siblings first: acts on rows with overlaps are re-sorted by
    progress among their own positions; every other act keeps its place."""
    by_id = {r.get("id"): r for r in rows if r.get("id")}
    slots = [i for i, a in enumerate(acts) if a.get("do") in ("cmd", "dispatch") and (by_id.get(a.get("id")) or {}).get("overlaps")]
    if len(slots) < 2:
        return acts

    def key(a):
        r = by_id[a["id"]]
        if a.get("do") == "cmd" and merging_cmd(a.get("cmd")):
            r = {**r, "next": {**(r.get("next") or {}), "owner": "greenlight", "cmd": a["cmd"]}}
        return progress(r)

    by_name = sorted((acts[i] for i in slots), key=lambda a: _tie(by_id[a["id"]]))
    ordered = sorted(by_name, key=key, reverse=True)  # stable: a tie keeps the alphabetical order
    out = list(acts)
    for i, a in zip(slots, ordered, strict=True):
        out[i] = a
    return out


# ---- CLI


def main():
    args = sys.argv[1:]
    if args[:1] != ["show"]:
        sys.exit(__doc__)
    import greenlight  # noqa: PLC0415 - its config only; the radar itself stays free of the forge
    last = ws_state.STATE / "last.json"
    rows = json.loads(last.read_text()).get("rows") or [] if last.exists() else []
    rows = ws_state.keyed([dict(r) for r in rows], migrate=False)
    with diag.span("radar_cli"):
        found = radar(rows, greenlight.CONFIG)
    if "--json" in args:
        print(json.dumps(found, indent=1))
        return
    names = {r["id"]: r["name"] for r in rows}
    for wid, ov in found.items():
        print(f"{names.get(wid, wid)}: {short(ov)}")
        for o in ov:
            for f in o["files"]:
                print(f"    {o['ws']}: {f['path']} {f['severity']} {_lines(f['lines'])} vs {_lines(f['sibling_lines'])}")
    if not found:
        print("no overlaps between active sibling workspaces")


if __name__ == "__main__":
    diag.install("conflict_radar")
    main()
