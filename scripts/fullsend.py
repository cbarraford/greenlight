#!/usr/bin/env python3
"""Full send: the workspaces you hand to Chief. Each one is driven to merge on its own, with one strong model making
Chief's calls for it and running its coding agents, and stops only for what only you can answer (a sign-off, a merge
you held, a forge or repo that requires a human approval, a call Chief isn't sure of).

    fullsend.py on <workspace>             hand a workspace to Chief (name, card key or worktree path)
    fullsend.py off <workspace>            give it back: Chief stops driving it; its agent and work stay
    fullsend.py list [--json]              the workspaces in full send
    fullsend.py integrate --full-send-generation G --head SHA   update a conflicting branch under forge policy
    fullsend.py config [--model M] [--effort E] [--min-confidence V]   print (or change) the full-send model and confidence threshold, as JSON

$GREENLIGHT_HOME/fullsend.json: {"members": {<worktree path>: {"name", "card", "since", "prev_steward"}}}.
config.json "full_send": {"model": "claude-opus-5-5", "effort": "high"}: the model is any id or `harness:model` spec
routing takes (claude-*, gpt-*, gemini-*, `codex:…`); it runs the coding agents dispatched in full-send workspaces
(ahead of config routing and the prompt picks) and answers Chief's calls for them (decide.py, in place of System One).
Joining turns Steward mode on (the drift guard and diff re-review); leaving restores what Steward was before.
A member stacked on another open MR of yours brings that base in too (bases_to_join, each scheduled tick).
Its fixes push unattended (dash.FULL_SEND_AUTO), Chief confirms a head change (still re-reviewed), and an uncertain verify's
provable gaps go back to the builder once (orchestrate.fullsend_triage); SKILL.md "Full send" lists what stays the user's.
"""
import argparse
import contextlib
import fcntl
import json
import math
import os
import re
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ade_common  # noqa: E402
import decisions  # noqa: E402
import diag  # noqa: E402

from _gl import paths as _paths
from _gl import state_io


def _state() -> Path:
    return globals().get("STATE") or _paths.home()


def _file() -> Path:
    return globals().get("FILE") or (_state() / "fullsend.json")


def __getattr__(name: str):
    if name == "STATE":
        return _paths.home()
    if name == "FILE":
        return _paths.state_path("fullsend.json")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
DEFAULTS = {"model": "claude-opus-5-5", "effort": "high"}
EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_MIN_CONFIDENCE = 0.75
YOLO_THRESHOLD = 0.0
CONFIDENCE_ZONES = {
    "cautious": 0.90,
    "balanced": 0.75,
    "bold": 0.50,
    "yolo": 0.0,
}


def norm(path):
    return os.path.normpath(os.path.expanduser(str(path))) if path else ""


def _is_member(v):
    return isinstance(v, dict) and bool(v)


def _whole(data):
    return isinstance(data, dict) and isinstance(data.get("members"), dict) and all(map(_is_member, data["members"].values()))


def load(*, strict=False):
    try:
        data = json.loads(_file().read_text())
    except FileNotFoundError:
        return {"members": {}}
    except (OSError, ValueError):
        if strict:
            raise
        return {"members": {}}
    if strict and not _whole(data):
        raise ValueError("malformed fullsend.json")
    if not (isinstance(data, dict) and isinstance(data.get("members"), dict)):
        return {"members": {}}
    data["members"] = {k: v for k, v in data["members"].items() if _is_member(v)}  # a hand-broken entry is no member
    return data


@contextlib.contextmanager
def _lock(name="fullsend.lock"):
    st = _state()
    st.mkdir(parents=True, exist_ok=True)
    with (st / name).open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def _write(path, data, indent=1):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=f".{path.name}.", delete=False) as tmp:
        json.dump(data, tmp, indent=indent)
        tmp.write("\n")
    os.replace(tmp.name, path)


def _save(data):
    """Replace fullsend.json. What load() can't use of it (all of a torn one, a broken member) stays recoverable."""
    state_io.set_aside(_file(), _whole)
    _write(_file(), data)


def members(*, strict=False):
    return load(strict=strict)["members"]


def _same(v, wid, branch):
    """The entry is this worktree: a re-created one at the same path (a new id) or one switched to another branch isn't."""
    return not (wid and v.get("id") and v["id"] != wid) and not (branch and v.get("branch") and v["branch"] != branch)


def member(path=None, card=None, wid=None, branch=None, *, snapshot=None, include_joining=False):
    """The member entry, or None when it isn't in full send: by worktree path, else worktree id, else card key (each unique
    fleet-wide), and only while it is still the same worktree on the same branch. Never by a bare name: two repos can share
    one, and a same-named workspace must never inherit another's unattended merge."""
    m = members() if snapshot is None else snapshot
    if path:
        hit = m.get(norm(path))
    elif wid:
        hit = next((v for v in m.values() if v.get("id") == wid), None)
    else:
        hit = next((v for v in m.values() if card and v.get("card") == card), None)
    return hit if hit and (include_joining or not hit.get("joining")) and _same(hit, wid, branch) else None


def entry(row, *, snapshot=None):
    """A scan row's (or puck's) member entry, or None when it isn't in full send."""
    return member(row.get("path"), row.get("card"), row.get("id"), _branch(row), snapshot=snapshot)


def is_member(row):
    """A scan row (or puck) is in full send."""
    return entry(row) is not None


def peer_hold_reason(peer, state):
    """Human-readable reason for a peers.driver() hold state."""
    if state == "drives":
        return f"{peer} already drives this PR"
    if state == "old":
        return f"{peer} runs an older greenlight that can't say whether it drives this PR"
    if state == "incomplete":
        return f"{peer} has an incomplete workspace scan and can't confirm whether it drives this PR"
    if state == "error":
        return f"{peer} returned an error while checking whether it drives this PR"
    return f"Can't reach {peer} to check that it isn't driving this PR" if state else ""


def peer_hold(row, *, joining=False, refresh=False, snapshot=None, boards_map=None):
    """Why this host leaves a PR alone: another host drives it, or one can't be asked. "" when it's this host's.
    A copy that isn't in Full send here yields to the host that has it there too. joining (or not a member): a peer that
    can't be asked doesn't refuse it (each tick asks again before acting)."""
    import peers  # noqa: PLC0415
    m, mr = entry(row, snapshot=snapshot), row.get("mr") or {}
    joining = joining or not m
    if not mr or mr.get("state") in ("merged", "closed"):
        return ""
    url = str(mr.get("web_url") or "").strip()
    bad_url = bool(url) and not peers.valid_pr_url(url)
    project = str(row.get("project") or mr.get("project") or "")
    prefix = {"github": "#", "gitlab": "!"}.get(str(row.get("forge") or mr.get("forge") or ""))
    ref = str(mr.get("ref") or (f"{prefix}{mr['iid']}" if prefix and mr.get("iid") else ""))
    has_peers = bool(boards_map) if boards_map is not None else bool(peers.peers())
    if (not url or bad_url) and not (project and ref):
        return "" if joining or not has_peers else "Can't identify this PR to check whether a peer drives it"
    peer, state = peers.driver("" if bad_url else url, None if joining else (m or {}).get("since") or 1,
                               refresh=refresh, project=project, ref=ref, boards_map=boards_map) or ("", "")
    if state:
        return "" if joining and state != "drives" else peer_hold_reason(peer, state)
    if bad_url and not joining and has_peers:
        return "Can't identify this PR to check whether a peer drives it"
    return ""


def generation(row, *, snapshot=None):
    """Identify one handoff, including memberships written before generation IDs were introduced."""
    m = member(row.get("path"), row.get("card"), row.get("id"), _branch(row), snapshot=snapshot)
    return (m.get("generation") or str(m.get("since") or "legacy")) if m else ""


def queued_member(root, expected):
    """The queue canonicalizes paths. A handoff may use a symlink, so compare the path and generation together."""
    entries = members()
    return any(generation({"path": path}, snapshot=entries) == expected and os.path.realpath(path) == root
               for path in entries)


def wake(row, at=None, *, joined=False):
    """Arrange one fresh scan while the same handoff and orchestrator are active. The schedule is the fallback."""
    if not row.get("path"):
        return
    with contextlib.suppress(OSError, ValueError):
        import microtick  # noqa: PLC0415
        gen = generation(row)
        if gen and gen == row.get("_fs_generation", gen) and microtick.orchestrator_enabled():
            microtick.enqueue(row["path"], "full_send" if joined else "recheck", immediate=at is None,
                              due_at=at, generation=gen)


def _branch(row):
    mr = row.get("mr")
    sb = mr.get("source_branch") if isinstance(mr, dict) else None
    b = sb if isinstance(sb, str) and sb else (row.get("branch") if isinstance(row.get("branch"), str) else "")
    return b.removeprefix("refs/heads/")


def set_member(path, name, card, on, prev_steward=False, wid="", branch="", *, joining=False):
    """Add (on) or remove a workspace (by its worktree path, else its card key). Joining needs the path: it's how a
    merged, cleaned-up workspace leaves (prune). Returns (the entry it had or now has, changed)."""
    if on and not path:
        raise ValueError(f"{name}: no worktree path, so it can't be handed to Chief")
    with _lock():
        data = load()
        m = data["members"]
        key = norm(path) if path and norm(path) in m else next((k for k, v in m.items() if card and v.get("card") == card), None)
        cur = m.get(key) if key else None
        previous = cur
        if on:
            if cur and _same(cur, wid, branch):
                return cur, False
            if cur:  # a stale entry (a re-created worktree or another branch at this path): replaced
                del m[key]
            if joining:
                import ws_state  # noqa: PLC0415
                # Automatic removal restores Steward under this lock, outside dashboard toggle serialization.
                prev_steward = bool(ws_state.load(card or name).get("steward"))
            cur = m[norm(path)] = {"name": name, "card": card or name, "id": wid, "branch": branch, "since": int(time.time()),
                                   "prev_steward": bool(prev_steward), "local": os.path.isdir(norm(path)),
                                   "generation": uuid.uuid4().hex}
            if joining:
                cur["joining"] = True
        else:
            if not cur:
                return None, False
            del m[key]
        _save(data)
        if previous:
            _restore_steward(previous, automatic=False)
    if previous:
        _membership_event(previous, "replaced" if on else "withdrawn")
    if on:
        _membership_event(cur, "on")
    return cur, True


def finish_join(row, expected):
    """Recover a handoff interrupted after membership was saved. Never enable Steward on a replacement card."""
    import ws_state  # noqa: PLC0415
    with _lock():
        data = load()
        m = member(row.get("path"), row.get("card"), row.get("id"), _branch(row), snapshot=data["members"], include_joining=True)
        if not m or m != expected or m.get("card") != row.get("card"):
            return False
        card = ws_state.load(m["card"])
        if card.get("id") and card["id"] != row.get("id"):
            raise ValueError("Full send workspace identity changed")
        repaired = not card.get("steward")
        if repaired:
            ws_state.set_steward(m["card"], True, row=row)
        if m.pop("joining", False):
            _save(data)
            return True
        return repaired


def _restore_steward(entry, *, automatic=True):
    """Close this handoff's clock even when Steward was already on. Manual toggles restore Steward separately."""
    if not entry.get("card"):
        return
    import ws_state  # noqa: PLC0415
    with ws_state.lock():
        card = ws_state.load(entry["card"])
        gen = entry.get("generation") or str(entry.get("since") or "legacy")
        closing = (card.get("flow") or {}).get("generation") == gen
        changed = closing and ws_state.record_flow(card, {"_fs_generation": gen, "_unpublished": False}, "done", int(time.time()))
        if automatic and entry.get("id") and card.get("id") == entry["id"] and not entry.get("prev_steward") and card.get("steward"):
            ws_state._clear_steward_state(card)
            ws_state.append_activity(card, "Steward mode disabled after leaving Full send", kind="steward")
            changed = True
        if changed:
            ws_state.save(card)


def merge_time(value):
    if isinstance(value, str):
        with contextlib.suppress(ValueError, OverflowError, OSError):
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if stamp.tzinfo:
                return stamp.timestamp() * 1000
    return None


def _valid_ms(value):
    return isinstance(value, int | float) and not isinstance(value, bool)


def _membership_event(entry, outcome, merged_ms=None):
    diag.event("full_send", did="on" if outcome == "on" else "off", ws_h=diag.h(entry.get("name")),
               generation_h=diag.h(entry.get("generation") or str(entry.get("since") or "legacy")), enrolled=entry.get("since"), result=outcome,
               merged=merged_ms / 1000 if _valid_ms(merged_ms) else None)


def remove_if_same(path, expected, *, merged_ms=None, closed=False, withdrawn=False, merged=False):
    """Remove only the member captured before a worktree deletion; preserve a replacement at the same path."""
    if not expected:
        return False
    with _lock():
        data = load()
        key = norm(path)
        if data["members"].get(key) != expected:
            return False
        del data["members"][key]
        _save(data)
        _restore_steward(expected)
    outcome = "merged" if (merged or _valid_ms(merged_ms)) else "closed" if closed else "withdrawn" if withdrawn else "removed"
    _membership_event(expected, outcome, merged_ms)
    return True


def remove_at(folder):
    """Remove the member whose worktree is, or was, the folder at this path. Returns its entry, or None when there is none."""
    import ws_state  # noqa: PLC0415
    real = ws_state._real_path(folder)
    entry = None
    for _ in range(5):  # an entry rewritten since it was read (a rebase's record) is read again
        try:
            now = members(strict=entry is not None)  # after a failed removal, a file that can't be read isn't one it has left
        except OSError as e:
            raise ValueError(f"{folder}: can't read fullsend.json, so it may still be on. Try again") from e
        hit = next(((p, m) for p, m in now.items() if real and ws_state._real_path(p) == real), None)
        if hit is None:
            return entry  # not None once seen: a prune took it out meanwhile, so it was this one that was meant
        entry = hit[1]
        if remove_if_same(*hit, withdrawn=True):  # puts Steward back too, only on that workspace's own card
            return entry
    raise ValueError(f"{folder}: its full send entry keeps changing, so it's still on. Try again")


def _rebase_done(record, row):
    """True once the PR head has moved past the recorded rebase (pushed result or advanced off its original remote)."""
    mr_sha = (row.get("mr") or {}).get("sha")
    if not mr_sha or not isinstance(record, dict):
        return False
    result = record.get("result")
    remote = (record.get("identity") or {}).get("remote")
    orig = record.get("original")
    if result and mr_sha == result:
        return True
    if remote:
        return mr_sha != remote
    return bool(orig and mr_sha != orig)


def is_over(key, entry, row):
    """A member whose work is over, given the scan row at its path (None when the scan has none). See prune()."""
    import greenlight  # noqa: PLC0415

    if row is not None:
        return (
            (row.get("mr") or {}).get("state") in ("merged", "closed")
            or bool(greenlight.PARKED_RE.search(row.get("goal") or row.get("comment") or ""))
            or not _same(entry, row.get("id"), _branch(row))
        )
    return bool(entry.get("local", True)) and not os.path.exists(key)


def prune(rows, *, targeted=None):
    """Drop members whose work is over: its scan row shows the MR merged or closed, another worktree or branch now at its path,
    or (a worktree on this Mac's disk) the folder gone. A member on another host is never dropped for missing from one scan
    (an offline host, a detached HEAD). Returns the dropped keys."""
    by_path = {norm(r.get("path")): r for r in rows if r.get("path")}

    with _lock():
        data = load()
        gone = []
        for k, v in data["members"].items():
            row = by_path.get(k)
            if row and (row.get("_stale_forge") or row.get("_mr_inconclusive") or row.get("rebase")):
                continue
            if targeted is not None and (not row or targeted.get(k) != v or not _same(v, row.get("id"), _branch(row))
                                         or (row.get("mr") or {}).get("state") not in ("closed", "merged")):
                continue
            if is_over(k, v, row):
                gone.append(k)
        removed = [data["members"].pop(k) for k in gone]
        cleaned = False
        for k, v in data["members"].items():
            if targeted is None and "rebase" in v and (r := by_path.get(k)) is not None and _rebase_done(v["rebase"], r):
                v.pop("rebase", None)
                cleaned = True
        if gone or cleaned:
            _save(data)
        if gone:
            for entry in removed:
                _restore_steward(entry)
    import greenlight  # noqa: PLC0415
    for k, entry in zip(gone, removed):
        row = by_path.get(k) or {}
        same = bool(row) and _same(entry, row.get("id"), _branch(row))
        mr = (row.get("mr") or {}) if same else {}
        merged_ms = merge_time(mr.get("merged_at")) if mr.get("state") == "merged" else None
        if mr.get("state") in ("merged", "closed"):
            outcome = mr["state"]
        elif same and greenlight.PARKED_RE.search(row.get("goal") or row.get("comment") or ""):
            outcome = "withdrawn"
        else:
            outcome = "removed"
        _membership_event(entry, outcome, merged_ms)
    return gone


def interrupted(path, wid=None, snapshot=None, *, include_merge=False):
    """Only a member's own rebase may stand in for a missing branch."""
    m = member(path, wid=wid, snapshot=snapshot)
    if not m or not m.get("branch"):
        return None
    import local_gates  # noqa: PLC0415
    gitdir = local_gates._git(path, "rev-parse", "--absolute-git-dir")
    if not gitdir:
        return None
    if include_merge and (Path(gitdir.strip()) / "MERGE_HEAD").exists():
        return {"merge": True}  # a resolved merge can have an empty index
    found = rebasing(path, gitdir)
    return found if found and found["branch"] == m["branch"] else None


def rebasing(path, gitdir=None):
    """The branch a stopped rebase in this checkout will come back to, and its conflicted files; None without one."""
    import local_gates  # noqa: PLC0415
    gitdir = gitdir or (local_gates._git(path, "rev-parse", "--absolute-git-dir") if path else None)
    for backend in ("rebase-merge", "rebase-apply") if gitdir else ():
        try:
            ref = (Path(gitdir.strip()) / backend / "head-name").read_text().strip()
        except (OSError, ValueError):
            continue
        if ref.startswith("refs/heads/"):  # else it started on a detached HEAD
            files = local_gates._git(path, "diff", "--name-only", "--diff-filter=U", "-z")
            return {"branch": ref.removeprefix("refs/heads/"), "files": [f for f in (files or "").split("\0") if f]}
    return None


def relation(row):
    """Compare with the exact forge head, never with an upstream inferred from checkout config."""
    import local_gates  # noqa: PLC0415
    path, sha = row.get("path"), (row.get("mr") or {}).get("sha")
    if not path or not sha or not os.path.isdir(path):
        return ""
    if operation := interrupted(path, row.get("id"), include_merge=True):
        return "merging" if operation.get("merge") else "rebase"
    counts = (local_gates._git(path, "rev-list", "--left-right", "--count", f"{sha}...HEAD") or "").split()
    if len(counts) != 2:
        return "unknown"
    if local_gates._git(path, "status", "--porcelain", "--untracked-files=normal") != "":
        return "dirty"
    behind, ahead = map(int, counts)
    if behind:
        return "diverged" if ahead else "behind"
    return "ahead" if ahead else "synchronized"


def rebase_identity(row):
    mr = row.get("mr") or {}
    return {"generation": generation(row), "id": row.get("id"), "branch": _branch(row),
            "project": row.get("project"), "iid": mr.get("iid"), "remote": mr.get("sha"),
            "target": mr.get("target_branch"), "goal": row.get("goal")}


def _patch_ids(path, rng):
    """Each commit's change, in order: a clean rebase keeps every one, and an edit, a drop or a swap doesn't. Nothing
    for a range with a merge in it. No context lines: a target edit near a hunk changes its context, not the commit.
    Whitespace counts (--verbatim): an indent is code."""
    import subprocess  # noqa: PLC0415

    import bins  # noqa: PLC0415
    try:
        # a merge's own resolution has no patch here: a history with one proves nothing (the user is asked instead)
        merges = subprocess.run(bins.argv(["git", "-C", path, "rev-list", "--merges", rng]), capture_output=True, timeout=30, check=False)
        if merges.returncode or merges.stdout.strip():
            return []
        log = subprocess.run(bins.argv(["git", "-C", path, "log", "--topo-order", "-p", "-U0", "--no-color", "--format=commit %H", rng]),
                             capture_output=True, timeout=30, check=False)
        ids = subprocess.run(bins.argv(["git", "-C", path, "patch-id", "--verbatim"]), input=log.stdout,
                             capture_output=True, timeout=30, check=False) if log.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return []
    if not ids or ids.returncode:
        return []
    # an empty commit has no patch: its place in the list still counts
    commits = [ln[7:] for ln in log.stdout.decode(errors="replace").splitlines() if ln.startswith("commit ")]
    patches = {f[1]: f[0] for f in (ln.split() for ln in ids.stdout.decode(errors="replace").splitlines()) if len(f) == 2}
    return [patches.get(c, "empty") for c in commits]


def _merged_parent(row):
    """The head of the PR this one was stacked on, once that one merged and this one moved to its target, else None: its
    commits are in the target already (squashed, maybe), so the rebase the cascade asks for leaves them out."""
    import stacks  # noqa: PLC0415
    mr = row.get("mr") or {}
    edge = stacks.load()["edges"].get(stacks.key(row.get("forge"), row.get("project"), mr.get("iid"))) or {}
    c = edge.get("cascade")
    if not isinstance(c, dict) or not c.get("target") or c["target"] != mr.get("target_branch") or c.get("sha") not in (None, "", mr.get("sha")):
        return None
    parent = c.get("parent_sha")
    return parent if isinstance(parent, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", parent) else None


def _same_commits(path, onto, previous, tip, parent):
    """Whether a rebase of `previous` onto `onto` kept every commit, or left out only those of its merged `parent`."""
    import local_gates  # noqa: PLC0415
    after = _patch_ids(path, f"{onto}..{tip}")
    if not after:
        return False
    if after == _patch_ids(path, f"{onto}..{previous}"):
        return True
    return bool(parent and local_gates._git(path, "merge-base", "--is-ancestor", parent, previous) is not None
                and after == _patch_ids(path, f"{parent}..{previous}"))


def _trace_branch(path, branch, sha, base, target=None, parent=None):
    """Require ordinary commits back to a receipt, or completed rebases onto target history back to the PR tip."""
    import local_gates  # noqa: PLC0415
    git = local_gates._git
    ref = f"refs/heads/{branch}"
    log = git(path, "reflog", "show", "--format=%H%x09%gs", ref)
    entries = [line.partition("\t") for line in (log or "").splitlines()]
    if not entries or entries[0][0] != sha:
        return False
    finish = f"rebase (finish): {ref} onto "
    rebased = False
    for (tip, _, action), (previous, _, _) in zip(entries, entries[1:], strict=False):
        if target and action.startswith(finish):
            onto = action[len(finish):]
            if (len(onto) != len(sha) or not all(c in "0123456789abcdef" for c in onto) or tip == onto
                    or git(path, "merge-base", "--is-ancestor", onto, target) is None
                    or git(path, "merge-base", "--is-ancestor", onto, tip) is None):
                return False
            if not _same_commits(path, onto, previous, tip, parent):
                return False  # a rebase can finish after dropping, swapping or editing commits (a resolution that edits a commit's own lines too)
            rebased = True
        elif not action.startswith("commit: ") or (git(path, "rev-parse", f"{tip}^") or "").strip() != previous:
            return False
        if previous == base:
            return rebased or not target
    return False


def _git_rebase_matches(row, sha, target_oid):
    """Older Full send runs used Git directly. Refuse missing history, reused branches and moved refs."""
    import local_gates  # noqa: PLC0415
    identity, mr, path = rebase_identity(row), row.get("mr") or {}, row.get("path")
    branch, remote, target = identity["branch"], identity["remote"], identity["target"]
    if (not all(identity.values()) or not path or not sha or not target_oid or mr.get("role") != "author"
            or mr.get("state") != "opened" or mr.get("source_branch") != branch or branch == target):
        return False
    git = local_gates._git
    return ((git(path, "branch", "--show-current") or "").strip() == branch
            and (git(path, "rev-parse", "--verify", f"refs/remotes/origin/{branch}") or "").strip() == remote
            and (git(path, "rev-parse", "--verify", ade_common.target_ref(path, target)) or "").strip() == target_oid
            and _trace_branch(path, branch, sha, remote, target_oid, _merged_parent(row)))


def rebase_matches(row, sha, target_oid):
    """Whether `sha` may replace the PR's head: history Full send can prove (its recorded rebase, or Git's rebase trail back to
    the PR head), an independent rewrite receipt or the commit you said to push."""
    import rewrite_review  # noqa: PLC0415
    return bool(sha and target_oid and (_proven(row, sha, target_oid) or push_approval(row, sha)
                                        or rewrite_review.matches(row, sha, target_oid)))


def _includes_onto(path, target, onto):
    """Keep the original rebase base through fast-forwards. Publication still audits the live target."""
    import local_gates  # noqa: PLC0415
    return bool(onto and target and (onto == target or local_gates._git(path, "merge-base", "--is-ancestor", onto, target) is not None))


def _proven(row, sha, target_oid):
    member_entry = entry(row)
    record = (member_entry or {}).get("rebase") or {}
    # A finished record for an earlier PR head says nothing about this one, so the reflog must trace back to the current head.
    used = record.get("result") and (record.get("identity") or {}).get("remote") != (row.get("mr") or {}).get("sha")
    if member_entry and ("rebase" not in member_entry or used):
        return _git_rebase_matches(row, sha, target_oid)
    result, onto = record.get("result"), record.get("onto")
    if (not sha or not result or not target_oid or not onto or not record.get("assignment") or not record.get("original")
            or record.get("identity") != rebase_identity(row)):
        return False
    if not _includes_onto(row["path"], target_oid, onto):
        return False
    return result == sha or _trace_branch(row["path"], _branch(row), sha, result)


PUSH_IT, LEAVE_IT = "Push it", "Leave it"


def hold_key(row, head, status):
    """The key of the question about local work that can't go out by itself: this commit, over this PR head, in this state."""
    return f"@stuck:{row.get('card')}:publish@{head}:{(row.get('mr') or {}).get('sha')}:{status}"


def publish_spent(row, card, head):
    """Non-quota publish dispatches counting toward MAX_AUTO_ATTEMPTS for `head` over the current PR head."""
    import ws_state  # noqa: PLC0415
    mr_sha = (row.get("mr") or {}).get("sha") or ""
    if not (head and mr_sha):
        return []
    dispatches = (card or {}).get("dispatches") or []
    prefix = f"publish@{head}:{mr_sha}:"
    return [
        d for d in dispatches
        if (str(d.get("sig") or "").startswith(prefix)
            or (d.get("one_turn") and len(parts := str(d.get("sig") or "").split(":")) > 1 and parts[1] == mr_sha))
        and not (d.get("quota") or (not d.get("judged") and ws_state.died_on_quota(d, row, dispatches)))
    ]


def publication_identity_matches(row, rec):
    """Non-handoff identity of a publication question (worktree, goal, repo, forge, branch, MR, PR head, target)."""
    mr = row.get("mr") or {}
    return ((rec.get("worktree_id"), rec.get("goal"), rec.get("target_branch")) == (
            row.get("id"), row.get("goal"), mr.get("target_branch"))
            and (rec.get("repo"), rec.get("forge"), rec.get("branch"), rec.get("mr"), rec.get("sha")) ==
            (row.get("project"), row.get("forge"), row.get("branch"), mr.get("ref"), mr.get("sha")))


def publication_current(row, rec):
    """The key binds both heads. A new handoff in the same second must also invalidate the old question."""
    return bool(rec.get("fs_generation") and rec["fs_generation"] == generation(row)
                and publication_identity_matches(row, rec))


def push_approval(row, sha):
    """Your yes to pushing this commit over this PR head, given during this hand-off, or None: "Push it" for exactly that commit, or
    an answer that sends an agent to finish the branch and push it, for that commit and what it adds on top. Your newest answer
    decides: a question still open takes nothing back, since the push you approved may be running behind it."""
    import asks  # noqa: PLC0415
    import local_gates  # noqa: PLC0415
    m, mr = entry(row), row.get("mr") or {}
    if not m or not sha or not mr.get("sha"):
        return None
    # exactly a rewritten branch's question for some head over this PR head, or a later attempt's (":1"): nothing else
    pre, post = hold_key(row, "\0", "diverged").split("\0")  # the head's slot alone: a card name may hold any text
    asked = re.compile(re.escape(pre) + "([0-9a-f]+)" + re.escape(post) + r"(?::\d+)?")
    hit = next(((d, k) for d in reversed(decisions.load()) if (d.get("answer") is not None or d.get("undo_of"))
                and (k := asked.fullmatch(str(d.get("key") or "")))), None)
    if not hit or hit[0].get("did") == "undone" or hit[0].get("undone"):
        return None
    rec, head = hit[0], hit[1][1]
    act = asks.chosen(rec) or {}
    yes = rec.get("choice") == 0 and (rec.get("options") or [""])[0] == PUSH_IT
    covers = head == sha and (yes or act.get("pushes")) or act.get("pushes") and \
        local_gates._git(row["path"], "merge-base", "--is-ancestor", head, sha) is not None
    # its own "auto" only from asks.compose: the Full send model judged this very branch and was sure
    via = rec.get("answer_via") in decisions.REPLY or rec.get("answer_via") == "auto" and rec.get("acts")
    ok = (covers and via and (rec.get("answered") or 0) >= (m.get("since") or 0)
          and publication_current(row, rec))
    return rec if ok else None


def publication_undo(row, sha, status):
    """A withdrawal blocks in-flight pushes until answered, even when the checkout temporarily changes."""
    key = hold_key(row, sha, status)
    rec = next((d for d in reversed(decisions.load()) if str(d.get("key") or "").startswith(key)), None)
    if rec and rec.get("undo_of") and rec.get("answer") is None and publication_current(row, rec):
        return rec
    return None


_PUBLISH_REST_RE = re.compile(r"([0-9a-f]+):([0-9a-f]+):([a-z]+)(?::(\d+))?")


def parse_publish_key(key, card):
    """Parse `@stuck:<card>:publish@<head>:<pr_sha>:<status>[:<n>]` into `(head, pr_sha, status)`,
    or None for non-publish keys or audit-refusal holds (`:audit:...`)."""
    if not card or not isinstance(key, str):
        return None
    prefix = f"@stuck:{card}:publish@"
    if not key.startswith(prefix):
        return None
    m = _PUBLISH_REST_RE.fullmatch(key[len(prefix):])
    return (m[1], m[2], m[3]) if m else None


def publish_answer_covers(row, rec, head, status, *, act=None, allow_same_override=False):
    """Whether an answered `publish@` record applies to `(head, status)` for `row`: exact match on the same commit and
    state, or a fast-forward follow-up commit on top of the answered head (`ahead`, or `diverged` for a `tell` answer)
    with the same PR head, target, goal, branch, and hand-off. Never carries across a rewrite, a changed PR head or
    target, an audit refusal, or an answer that overrides a block, accepts a failed check, or discards work."""
    import asks  # noqa: PLC0415
    import local_gates  # noqa: PLC0415
    if not rec or rec.get("answer") is None or rec.get("undone") or rec.get("did") == "undone":
        return False
    m, mr = entry(row), row.get("mr") or {}
    if not m or not head or not status:
        return False
    parsed = parse_publish_key(rec.get("key"), row.get("card"))
    if not parsed or not publication_current(row, rec):
        return False
    ans_head, ans_pr_sha, ans_status = parsed
    if ans_pr_sha != mr.get("sha") or (rec.get("answered") or 0) < (m.get("since") or 0):
        return False
    chosen_act = act if act is not None else asks.chosen(rec)
    same = head == ans_head and status == ans_status
    if not same:
        if ans_status != status or status not in ("ahead", "diverged") or not row.get("path"):
            return False
        if status == "diverged" and (not chosen_act or chosen_act.get("id") != "tell"):
            return False
        if local_gates._git(row["path"], "merge-base", "--is-ancestor", ans_head, head) is None:
            return False
    return bool((same and allow_same_override) or not asks.is_override_answer(rec, act=chosen_act))


_STOP_PUBLISH_DIDS = frozenset({"unconfirmed", "expired"})
_DEAD_PUBLISH_DIDS = frozenset({"undone", "stale", "failed", "late"}) | _STOP_PUBLISH_DIDS


def newest_publish_record(row, *, recs=None, fs_generation=None):
    """The newest effective publish answer for this workspace, PR head, and hand-off, or None if none, withdrawn,
    or blocked by an unconfirmed/expired claim. Pass `fs_generation` to match records from a specific handoff."""
    card = row.get("card")
    if not card:
        return None
    prefix = f"@stuck:{card}:publish@"
    for d in reversed(recs if recs is not None else decisions.load()):
        if not str(d.get("key") or "").startswith(prefix):
            continue
        if d.get("undone") or d.get("did") == "undone":
            continue
        if fs_generation is not None:
            if d.get("fs_generation") != fs_generation or not publication_identity_matches(row, d):
                continue
        elif not publication_current(row, d):
            continue
        if (d.get("undo_of") and d.get("answer") is None) or d.get("did") in _STOP_PUBLISH_DIDS:
            return None
        if d.get("answer") is None or d.get("did") in _DEAD_PUBLISH_DIDS:
            continue
        return d
    return None


def publish_carried_answer(row, head, status, *, recs=None):
    """The newest effective publish answer covering `(head, status)` for an `ahead` branch (including fast-forward
    follow-up commits on top of the answered head), or None."""
    if status != "ahead" or not head:
        return None
    rec = newest_publish_record(row, recs=recs)
    return rec if rec and publish_answer_covers(row, rec, head, status) else None


def _is_non_pushing_user_reply(row, rec, m):
    import asks  # noqa: PLC0415
    said = " ".join(str((rec or {}).get("answer") or "").split()).lower()
    pushes = bool(rec and (said == PUSH_IT.lower()
                           or rec.get("choice") == 0 and (rec.get("options") or [""])[0] == PUSH_IT
                           or (asks.chosen(rec) or {}).get("pushes")))
    return bool(rec and said and not pushes and rec.get("answer_via") in decisions.REPLY
                and (rec.get("answered") or 0) >= (m.get("since") or 0) and rec.get("worktree_id") in (None, row.get("id"))
                and ("fs_generation" not in rec or publication_current(row, rec)))


def left_local(row, sha, status):
    """Your newest answer about this commit over this PR head, in this state, during this hand-off, was anything that
    doesn't push ("Leave it", "I'll push them myself", or a non-pushing reply): no automatic retry takes it back when the
    target moves, and on an `ahead` branch a leave-it-local choice carries over to fast-forward follow-up commits over
    the same PR head and target (never across a rewrite, a changed PR head or target, a `tell` instruction, or an
    override). Only your reply counts: a model answering for you never stops the work for good."""
    import asks  # noqa: PLC0415
    m, prefix = entry(row), hold_key(row, sha, status)
    if not m or not sha:
        return False
    recs = decisions.load()
    rec = next((d for d in reversed(recs) if d.get("answer") is not None and not d.get("undone")
                and d.get("did") not in _DEAD_PUBLISH_DIDS
                and str(d.get("key") or "").startswith(prefix)), None)
    if rec is not None:
        return _is_non_pushing_user_reply(row, rec, m)
    if status != "ahead":
        return False
    carried = publish_carried_answer(row, sha, status, recs=recs)
    if carried is not None and (asks.chosen(carried) or {}).get("id") in asks.OWN:
        return False  # a non-pushing `tell` sends an agent; never strand its follow-up commits as "left local"
    return _is_non_pushing_user_reply(row, carried, m)


WAITING = "Its agent is waiting on you, or its workspace waits on your answer, so Full send doesn't push it by itself."


def _push_reason(row, head, tried, blocked, waiting=False):
    """Why Full send doesn't push this by itself, in a sentence."""
    record = (entry(row) or {}).get("rebase") or {}
    if blocked:
        return blocked
    if tried:
        return "An agent was already sent to push this and the PR hasn't changed."
    if waiting:
        return WAITING
    if not record.get("result") or record.get("identity") != rebase_identity(row):
        return ("Full send pushes a rewritten branch by itself only when it can prove the rewrite: its own record of the rebase, "
                "or Git's rebase history back to the PR's head. Neither covers this one.")
    if record["result"] != head:
        return "Commits were added after the rebase Full send recorded, so the record no longer covers this branch."
    return f"{(row.get('mr') or {}).get('target_branch')} moved after the rebase Full send recorded."


def _listed(lines, n=5):
    return "".join(f"\n- {x[:120]}" for x in lines[:n]) + (f"\n- and {len(lines) - n} more" if len(lines) > n else "")


def hold_question(row, status, head, tried=0, blocked="", waiting=False):
    """The question about local work Full send can't send out: what happened, why it's yours, what its agent said, and
    answers that do something. `blocked`: a hold or an Auto-run setting that stops Greenlight pushing even with your yes.
    waiting: Full send would push it, but its agent waits on you (or its workspace on your answer), so it asks first."""
    import dash  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    import local_gates  # noqa: PLC0415
    git = lambda *a: [x for x in (local_gates._git(row["path"], *a) or "").splitlines() if x.strip()]  # noqa: E731
    mr, name = row.get("mr") or {}, row["name"]
    ref, sha, target = mr.get("ref") or f"#{mr.get('iid')}", mr.get("sha") or "", ade_common.target_ref(row["path"], mr.get("target_branch"))
    if status == "diverged":
        mine = git("log", "--format=%s", f"{target}..{head}")
        gone = git("log", "--format=%s", "--no-merges", "--cherry-pick", "--right-only", f"{head}...{sha}", f"^{target}")
        parts = [f"{name}: replace the commits on {ref} with the local branch?",
                 f"The branch was rewritten here, usually by a rebase, and isn't pushed. {ref} and its CI still show the old commits "
                 f"({sha[:8]}); the local branch is {head[:8]}, {len(mine)} commit{'' if len(mine) == 1 else 's'} on top of {mr.get('target_branch')}.",
                 "Why you: " + _push_reason(row, head, tried, blocked, waiting)
                 + ("" if blocked else f" “{PUSH_IT}” has Greenlight send an agent to run the checks and the audit on {head[:8]}, then push it."),
                 f"On {ref} but changed or dropped here:{_listed(gone)}" if gone else f"Every commit on {ref} is also here, unchanged."]
        options = f"I'll push it myself | {LEAVE_IT}" if blocked else f"{PUSH_IT} | {LEAVE_IT}"
    elif status == "ahead":
        mine = git("log", "--format=%s", f"{sha}..{head}")
        parts = [f"{name}: push the commits made here to {ref}?",
                 f"{ref} doesn't have them yet:{_listed(mine)}",
                 "Why you: " + (blocked or (WAITING if waiting and not tried else "Full send's push of them didn't land."))]
        options = f"I'll push them myself | {LEAVE_IT}"
    elif status == "merging":
        parts = [f"{name}: finish the merge left in progress?",
                 f"Git still has a merge open for {ref}. Inspect the resolution, run the checks and commit the merge before publishing."]
        options = f"I'll finish it | {LEAVE_IT}"
    elif status == "dirty":
        files = [x[3:] for x in git("-c", "core.quotepath=false", "status", "--porcelain", "--untracked-files=normal")]
        parts = [f"{name}: commit or undo the changes left in its worktree?",
                 f"{ref} can't move: Greenlight won't push, or send another agent, over uncommitted changes.{_listed(files)}"]
        options = f"I'll commit or undo them | {LEAVE_IT}"
    else:
        parts = [f"{name}: finish or abort the rebase left halfway?", f"{ref if mr else 'Its PR'} can't move until the rebase in its worktree is finished or aborted."]
        options = f"I'll finish it | {LEAVE_IT}"
    said = greenlight.prompt_text(row.get("agent")) or (row.get("rebase") or {}).get("question") or ""
    with contextlib.suppress(Exception):  # an unreadable transcript costs the quote, never the question
        said = said or dash.last_said(row["path"])
    parts += [f"Its agent's last message:\n{said}" if said else "", mr.get("web_url") or ""]
    return "\n\n".join(p for p in parts if p) + f"\nOptions: {options}"


def _save_rebase(row, record):
    with _lock():
        data = load()
        m = data["members"].get(norm(row["path"]))
        if not m or m.get("generation") != record["identity"]["generation"]:
            raise ValueError("Full send assignment changed")
        if record.get("result") and (m.get("rebase") or {}).get("assignment") != record["assignment"]:
            raise ValueError("Rebase assignment changed")
        m["rebase"] = record
        _save(data)


def conflict_history(row, card):
    """One PR across head changes. A new goal, retarget, workspace or handoff starts afresh."""
    import conflict_radar  # noqa: PLC0415
    key = conflict_radar.assignment(row, generation(row))
    history = card.get("conflict_recovery") or {}
    if history.get("key") == key:
        return history
    mr = row["mr"]
    return {"key": key, "iid": mr.get("iid"), "target": mr.get("target_branch"), "attempts": 0, "repeats": 0}


def conflict_target(row):
    import local_gates  # noqa: PLC0415
    mr = row["mr"]
    if mr.get("target_oid"):
        return mr["target_oid"]
    return (local_gates._git(row["path"], "rev-parse", "--verify", ade_common.target_ref(row["path"], mr["target_branch"])) or "").strip()


def _github_integration_policy(project, target):
    """Read both classic protection and active rulesets at integration time."""
    from gl_core.lifecycle import gh_rules_policy  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    owner, _, name = project.partition("/")
    query = ("query($owner:String!,$name:String!){repository(owner:$owner,name:$name){"
             "viewerPermission mergeCommitAllowed squashMergeAllowed defaultBranchRef{name branchProtectionRule{requiresLinearHistory}}}}")
    data = greenlight.gh("api", *greenlight._gh_host_flags(project), "graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}")
    repo = (data.get("data") or {}).get("repository") or {}
    ref = repo.get("defaultBranchRef") or {}
    if data.get("errors") or not ref.get("name"):
        raise ValueError("Cannot confirm the default branch")
    classic = ref.get("branchProtectionRule", {})
    rules = greenlight.gh_branch_rules(project, target)
    policy = gh_rules_policy(rules) if isinstance(rules, list) else None
    repo_non_rebase = {m for m, k in (("merge", "mergeCommitAllowed"), ("squash", "squashMergeAllowed")) if repo.get(k) is not False}
    rule_methods = policy["methods"] if policy else None
    non_rebase = bool(repo_non_rebase if rule_methods is None else (repo_non_rebase & set(rule_methods)))
    allowed = (
        repo.get("viewerPermission") == "ADMIN"
        and non_rebase
        and (classic is None or classic.get("requiresLinearHistory") is False)
        and policy is not None
        and policy["valid"]
        and not policy["linear"]
    )
    return ref["name"], allowed


def _own_fork_repo(row):
    """'owner/repo' of this checkout's own fork (`origin`) when `row["mr"]` is a GitHub fork PR from it, else ''."""
    mr, path = row.get("mr") or {}, row.get("path") or ""
    if row.get("forge") != "github" or not mr.get("fork") or not path or not os.path.isdir(path):
        return ""
    fo = ade_common.fork_origin(path)
    if not fo or fo[3].lower() != (row.get("project") or "").lower():
        return ""
    head_repo = mr.get("head_repo") or ""
    return fo[1] if head_repo and head_repo.lower() == fo[1].lower() else ""


def _integration_method(row):
    """Only a same-repo (or own-fork), unprotected PR branch targeting the default branch may take a merge commit."""
    import urllib.parse  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    mr, project = row["mr"], row["project"]
    target, source = mr["target_branch"], mr["source_branch"]
    origin_repo = _own_fork_repo(row)
    if (mr.get("fork") and not origin_repo) or source == target or (row.get("next") or {}).get("cascade"):
        raise ValueError("Cannot integrate a fork, protected target or stack cascade")
    branch = urllib.parse.quote(source, safe="")
    if row["forge"] == "github":
        src_repo = origin_repo or project
        src = greenlight.gh("api", *greenlight._gh_host_flags(project), f"repos/{src_repo}/branches/{branch}")
        if src.get("protected") is not False or (src.get("commit") or {}).get("sha") != mr["sha"]:
            raise ValueError("Source branch protected or changed")
        default, allowed = _github_integration_policy(project, target)
    elif row["forge"] == "gitlab":
        path = "projects/" + urllib.parse.quote(project, safe="")
        repo = greenlight.gl(path)
        src = greenlight.gl(f"{path}/repository/branches/{branch}")
        if src.get("protected") is not False or (src.get("commit") or {}).get("id") != mr["sha"]:
            raise ValueError("Source branch protected or changed")
        default, allowed = repo.get("default_branch"), repo.get("merge_method") == "merge"
    else:
        raise ValueError("Cannot confirm repository policy")
    if not default or source == default:
        raise ValueError("Cannot confirm a non-default source branch")
    if (not allowed or greenlight.repo_merge_method(project) == "rebase"
            or target != default or bool(row.get("stack"))):
        return "rebase"
    return "merge"


def integrate(expected, head, *, recovered_base=None):
    """Bring the target into a conflicting branch, keeping both parents where policy allows. Only updates the local PR checkout."""
    import subprocess  # noqa: PLC0415
    import audit  # noqa: PLC0415
    import dash  # noqa: PLC0415
    import local_gates  # noqa: PLC0415
    import orchestrate  # noqa: PLC0415
    import ws_state  # noqa: PLC0415
    path = os.getcwd()
    row = audit.row_for(path) or {}
    mr = row.get("mr") or {}
    if (not expected or generation(row) != expected or audit.unread_row(row) or row.get("_mr_inconclusive")
            or mr.get("sha") != head or not (mr.get("conflicts") or recovered_base) or not orchestrate.may_push(row)):
        raise ValueError("Need a current, unheld Full send assignment with a conflict")
    target = mr["target_branch"]
    oid = conflict_target(row)
    origin_repo = _own_fork_repo(row)
    method = _integration_method(row)
    if recovered_base and (oid != recovered_base or method != "merge" or mr.get("conflicts") or peer_hold(row, refresh=True)
                           or not local_gates._git(path, "merge-tree", "--write-tree", head, oid)):
        raise ValueError("Recovered target changed or a safe merge is unavailable")
    refs = audit.forge_refs(row["project"], mr["iid"], row["forge"])
    own = {"origin_repo": origin_repo} if origin_repo else {}
    if (not oid or not audit.source_is_origin(row["project"], mr["iid"], row["forge"], **own)
            or not refs or getattr(refs, "closed", False) or refs != (head, target, oid)
            or (local_gates._git(path, "rev-parse", "--verify", ade_common.target_ref(path, target)) or "").strip() != oid):
        raise ValueError("Source or target changed, fetch and rescan before integrating")
    if (dash._live_goal_guard(path, row, push=True) or orchestrate.held(row) or orchestrate.open_question(row)
            or orchestrate.parked(row, {}, ws_state.decision_records()) or generation(row) != expected
            or (local_gates._git(path, "branch", "--show-current") or "").strip() != mr["source_branch"]
            or relation(row) != "synchronized"):
        raise ValueError("Assignment changed or local work needs publication first")
    if method == "rebase":
        print("Repository policy requires a managed rebase")
        return managed_rebase(expected=expected, head=head, onto=oid)
    print("Merging target into PR branch. Use the ordinary audited push after resolving and testing.")
    with diag.span("merge_target"):
        return subprocess.run(["git", "merge", "--no-ff", "--no-edit", "--no-rerere-autoupdate", oid]).returncode


def managed_rebase(resume=False, *, expected=None, head=None, onto=None):
    """Record both ends of the actual Git operation. Never adopt an unrelated detached checkout."""
    import subprocess  # noqa: PLC0415
    import audit  # noqa: PLC0415
    import local_gates  # noqa: PLC0415
    import orchestrate  # noqa: PLC0415
    path = os.getcwd()
    row = audit.row_for(path) or {}
    if resume and row.get("rebase"):
        row = {**row, "mr": ((entry(row) or {}).get("rebase") or {}).get("mr")}
    mr = row.get("mr") or {}
    identity = rebase_identity(row)
    if (not all(identity.values()) or audit.unread_row(row) or mr.get("role") != "author"
            or mr.get("source_branch") != identity["branch"] or orchestrate.held(row)):
        raise ValueError("Need a current, unheld Full send MR assignment")
    if not resume and mr.get("fork") and ade_common.base_remote_name(path) != "origin" and not _own_fork_repo(row):
        raise ValueError("Cannot rebase a PR from a fork that isn't this checkout's origin")
    git = local_gates._git
    target = (git(path, "rev-parse", "--verify", f"{ade_common.target_ref(path, identity['target'])}^{{commit}}") or "").strip()
    if not target:
        raise ValueError("Fetch the target branch first")
    if expected and (identity["generation"], identity["remote"], target) != (expected, head, onto):
        raise ValueError("Full send assignment changed before rebase")
    record = (entry(row) or {}).get("rebase") or {}
    if resume:
        if (not interrupted(path, row["id"]) or record.get("identity") != identity or record.get("result")
                or not _same_rebase(path, record) or not _includes_onto(path, target, record.get("onto"))):
            raise ValueError("Cannot resume an unrecorded or changed rebase")
    else:
        original = local_gates.head_sha(path)
        if (not original or relation(row) not in ("ahead", "synchronized")
                or (git(path, "branch", "--show-current") or "").strip() != identity["branch"]):
            raise ValueError("Clean checkout containing the recorded remote head required")
        record = {"identity": identity, "assignment": uuid.uuid4().hex, "original": original, "onto": target,
                  "mr": {k: mr.get(k) for k in ("iid", "sha", "target_branch", "source_branch", "role", "title")}}
        _save_rebase(row, record)
    with diag.span("rebase"):
        rc = subprocess.run(["git", "rebase", "--continue" if resume else target], env={**os.environ, "GIT_EDITOR": "true"}).returncode
    if not rc and (git(path, "branch", "--show-current") or "").strip() == identity["branch"]:
        _save_rebase(row, record | {"result": local_gates.head_sha(path)})
    return rc


def _same_rebase(path, record):
    import local_gates  # noqa: PLC0415
    root = local_gates._git(path, "rev-parse", "--absolute-git-dir")
    if root:
        for backend in ("rebase-merge", "rebase-apply"):
            folder = Path(root.strip()) / backend
            try:
                return ((folder / "orig-head").read_text().strip() == record["original"]
                        and (folder / "onto").read_text().strip() == record["onto"])
            except OSError:
                continue
    return False


def bases_to_join(rows):
    """[(base row, member row)]: an open MR of yours that a member's MR is stacked on (its target is the base's branch), not in
    full send itself. The member can't land until its base does, so a base left out parks the whole stack on the user."""
    def open_mine(r):
        mr = r.get("mr") or {}
        return mr.get("state") == "opened" and mr.get("role") == "author" and r.get("path")
    by_branch = {(r.get("project"), _branch(r)): r for r in rows if open_mine(r)}
    out, seen = [], set()
    for r in rows:
        if (r.get("mr") or {}).get("state") != "opened" or not is_member(r):
            continue
        b = by_branch.get((r.get("project"), (r["mr"].get("target_branch") or "").removeprefix("refs/heads/")))
        if b is not None and b is not r and norm(b["path"]) not in seen and not is_member(b):
            seen.add(norm(b["path"]))
            out.append((b, r))
    return out


def conf():
    try:
        c = json.loads((_state() / "config.json").read_text()).get("full_send")
    except (OSError, ValueError, AttributeError):
        c = None
    c = c if isinstance(c, dict) else {}
    out = {**DEFAULTS, **{k: v for k, v in c.items() if k in DEFAULTS and isinstance(v, str) and v.strip()}}
    if out["effort"] not in EFFORTS:
        out["effort"] = DEFAULTS["effort"]
    return out


def model(c=None):
    """The configured model id when a harness takes it, else the default's (as route() runs it)."""
    import guardrails  # noqa: PLC0415
    c = c or conf()
    return c["model"] if guardrails.parse(c["model"]) else DEFAULTS["model"]


def route(c=None):
    """(harness, model or None, effort) the full-send model runs as; the default's when the configured one doesn't parse."""
    import guardrails  # noqa: PLC0415 - harness tables load only when a dispatch needs them
    c = c or conf()
    pair = guardrails.parse(c["model"]) or guardrails.parse(DEFAULTS["model"])
    return pair[0], pair[1], c["effort"]


def _model_identity(agent, model):
    """The underlying model, whatever the harness and effort setting; `_same_model` compares two."""
    import harness  # noqa: PLC0415
    slug = (harness.effective_model(agent, model) or "").strip().casefold()
    prefix, sep, rest = slug.partition(":")
    if sep and harness.canonical(prefix) in harness.H:
        slug = rest.strip()
    if slug != "gpt-5.1-codex-max":  # Max is part of this model's name
        slug = harness.EFFORT_SUFFIX.sub("", slug)
    return slug


def _same_model(a, b):
    """Two `_model_identity` results that are, or could be, one model. Which version a bare Claude alias (`opus`) runs
    depends on the installed CLI, so an alias counts as every version of its family."""
    families = [m.split("-")[1] if m.startswith("claude-") else m for m in (a, b)]
    return a == b or (families[0] == families[1] and families[0] in (a, b))


def allow_same_harness_review():
    """Whether single-harness setups opt into letting the builder's harness review/verify."""
    try:
        c = json.loads((_state() / "config.json").read_text()).get("full_send")
    except (OSError, ValueError, AttributeError):
        c = None
    return isinstance(c, dict) and bool(c.get("allow_same_harness_review"))


def verifier_candidates(row, candidates):
    """Remove the Full send model from every fresh-verifier route, including defaults and fallbacks."""
    if not is_member(row):
        return candidates
    import harness  # noqa: PLC0415
    agent, model_id, _ = route()
    blocked = _model_identity(agent, model_id)

    def independent(candidate):
        name = harness.canonical(candidate[0])
        model = _model_identity(name, candidate[1])
        if not blocked or not model:
            return name != agent  # an unknown default on the same harness could be the builder
        return not _same_model(model, blocked)

    filtered = [candidate for candidate in candidates if independent(candidate)]
    if not filtered and allow_same_harness_review():
        return list(candidates)
    return filtered


MULTI_MODEL_VERIFIER_HARNESSES = frozenset({"agy", "opencode"})


def verifier_fallback(row, candidates):
    """When every other verifier harness is quota-capped, pick an independent model on a multi-model Full send harness."""
    if not is_member(row):
        return None
    import harness  # noqa: PLC0415
    agent, model_id, _ = route()
    if agent not in MULTI_MODEL_VERIFIER_HARNESSES and not allow_same_harness_review():
        return None
    blocked = _model_identity(agent, model_id)
    if not blocked or not any(harness.canonical(c[0]) == agent for c in candidates):
        return None
    if not harness.split_capped([(agent, None)])[0]:
        return None
    for entry in harness.models():
        if not isinstance(entry, dict) or harness.canonical(entry.get("harness")) != agent:
            continue
        mid = str(entry.get("id") or "").strip()
        if mid and (ident := _model_identity(agent, mid)) and not _same_model(ident, blocked):
            return (agent, mid)
    return None


def label(c=None):
    """'Opus 5.5 · high' for the dashboard's chip."""
    c = c or conf()
    out: list[str] = []
    for w in c["model"].split(":", 1)[-1].removeprefix("claude-").split("-"):
        if w.isdigit() and out and out[-1].replace(".", "").isdigit():
            out[-1] += "." + w  # opus-5-5 → Opus 5.5
        elif w:
            out.append("GPT" if w == "gpt" else w if w[:1].isdigit() else w.capitalize())
    return f"{' '.join(out)} · {c['effort']}"


def valid_confidence(val):
    """Return float in [0.0, 1.0] when valid (not bool, finite), else None."""
    if isinstance(val, bool) or not isinstance(val, int | float):
        return None
    f = float(val)
    if not (math.isfinite(f) and 0.0 <= f <= 1.0):
        return None
    r = round(f, 4)
    return 0.0 if r == 0 else r


def _resolve_confidence(threshold=None):
    val = min_confidence() if threshold is None else valid_confidence(threshold)
    return DEFAULT_MIN_CONFIDENCE if val is None else val


def parse_confidence(raw):
    """Parse a confidence threshold (0.0-1.0) or named zone (cautious|balanced|bold|yolo). Raises ValueError on bad input."""
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in CONFIDENCE_ZONES:
            return CONFIDENCE_ZONES[s]
        try:
            raw = float(s)
        except ValueError:
            raise ValueError(f"confidence must be 0.0-1.0 or one of {', '.join(CONFIDENCE_ZONES)}") from None
    v = valid_confidence(raw)
    if v is None:
        raise ValueError(f"confidence must be 0.0-1.0 or one of {', '.join(CONFIDENCE_ZONES)}")
    return v


def min_confidence(default=DEFAULT_MIN_CONFIDENCE):
    """Configured orchestrator.min_confidence from config.json (read live), or `default` when absent or invalid."""
    try:
        raw = json.loads((_state() / "config.json").read_text())
    except (OSError, ValueError):
        return default
    orch = raw.get("orchestrator") if isinstance(raw, dict) else None
    val = valid_confidence(orch.get("min_confidence")) if isinstance(orch, dict) else None
    return default if val is None else val


def confidence_zone(threshold=None):
    """Map a confidence threshold in [0.0, 1.0] to its named zone: cautious, balanced, bold, or yolo."""
    val = _resolve_confidence(threshold)
    if val <= YOLO_THRESHOLD:
        return "yolo"
    if val <= 0.60:
        return "bold"
    if val <= 0.85:
        return "balanced"
    return "cautious"


def is_yolo(threshold=None):
    """True when the confidence threshold is at its minimum (0.0), eliminating confidence-based pauses."""
    val = min_confidence() if threshold is None else valid_confidence(threshold)
    return val is not None and val <= YOLO_THRESHOLD


def confidence_info(threshold=None):
    """Public confidence snapshot fields for Full send UI and CLI."""
    val = _resolve_confidence(threshold)
    return {"min_confidence": val, "zone": confidence_zone(val), "yolo": is_yolo(val)}


def set_min_confidence(value):
    """Persist orchestrator.min_confidence in config.json under config.lock, preserving all other keys."""
    val = parse_confidence(value)
    f = _state() / "config.json"
    with _lock("config.lock"):
        try:
            d = json.loads(f.read_text())
        except FileNotFoundError:
            d = {}
        if not isinstance(d, dict):
            raise ValueError("config.json must be a JSON object")
        orch = dict(d.get("orchestrator") or {}) if isinstance(d.get("orchestrator"), dict) else {}
        orch["min_confidence"] = val
        d["orchestrator"] = orch
        _write(f, d, indent=2)
    info = confidence_info(val)
    diag.event("full_send", did="confidence", state=info["zone"], min_confidence=val)
    return info


def set_conf(model=None, effort=None):
    """Changes config.json's full_send keys, keeping everything else in the file. Raises ValueError on a bad value."""
    import guardrails  # noqa: PLC0415
    if model is not None and not guardrails.parse(model):
        raise ValueError(f"not a model any harness takes: {model!r}")
    if effort is not None and effort not in EFFORTS:
        raise ValueError(f"effort is one of {', '.join(EFFORTS)}")
    f = _state() / "config.json"
    with _lock("config.lock"):
        try:
            d = json.loads(f.read_text())
        except FileNotFoundError:
            d = {}
        if not isinstance(d, dict):
            raise ValueError("config.json must be a JSON object")
        cur = dict(d.get("full_send") or {}) if isinstance(d.get("full_send"), dict) else {}
        cur.update({k: v for k, v in (("model", model), ("effort", effort)) if v is not None})
        d["full_send"] = cur
        _write(f, d, indent=2)  # as decide.set_conf writes it: the user's key order kept
    return conf()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="fullsend.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("on", "off"):
        sub.add_parser(c).add_argument("workspace")
    sub.add_parser("list").add_argument("--json", action="store_true")
    sub.add_parser("rebase").add_argument("--continue", dest="resume", action="store_true")
    update = sub.add_parser("integrate")
    update.add_argument("--full-send-generation", required=True)
    update.add_argument("--head", required=True)
    cp = sub.add_parser("config")
    cp.add_argument("--model")
    cp.add_argument("--effort", choices=EFFORTS)
    cp.add_argument("--min-confidence", dest="min_confidence")
    a = ap.parse_args(argv)
    if a.cmd in ("rebase", "integrate"):
        try:
            if a.cmd == "integrate":
                return integrate(a.full_send_generation, a.head)
            return managed_rebase(a.resume)
        except (ValueError, RuntimeError, OSError) as e:
            print(str(e), file=sys.stderr)
            return 1
    if a.cmd == "config":
        try:
            # Validate all supplied inputs before mutating config.json so invalid combined flags never partially write.
            parsed_conf = parse_confidence(a.min_confidence) if a.min_confidence is not None else None
            c = set_conf(a.model, a.effort) if a.model or a.effort else conf()
            ci = set_min_confidence(parsed_conf) if parsed_conf is not None else confidence_info()
        except (ValueError, OSError) as e:
            print(json.dumps({"ok": False, "error": str(e)}))
            return 1
        print(json.dumps({"ok": True, **c, "label": label(c), **ci}))
        return 0
    if a.cmd == "list":
        m = members()
        print(json.dumps(m, indent=1) if a.json else "\n".join(f"{v['name']}\t{k}" for k, v in m.items()) or "(none)")
        return 0
    import dash  # noqa: PLC0415 - resolves the workspace and flips Steward with the card, as the dashboard does
    try:
        out = dash.fullsend_op(a.cmd, a.workspace)
    except (LookupError, ValueError) as e:  # an unknown or ambiguous workspace: said, not a traceback
        out = {"ok": False, "error": str(e)}
    print(json.dumps(out))
    return 0 if out.get("ok") else 1


decisions.register_hooks(fullsend_generation=lambda *a, **kw: generation(*a, **kw))

if __name__ == "__main__":
    diag.install("fullsend")
    sys.exit(main())
