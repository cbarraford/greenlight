#!/usr/bin/env python3
"""The stacked MR/PR graph and its cascade: what happens to a child once the MR/PR it is stacked on merges.

    stacks.py list [--json]   the remembered parent→child edges (and any cascade in flight)
    stacks.py forget KEY      drop one edge (KEY as `list` prints it: forge:project#iid)

A child is an open MR/PR whose target branch is another open MR/PR's source branch. Each scan (greenlight.py) records
the edges it sees in $GREENLIGHT_HOME/stacks.json, so once the parent merges and drops out of the open listing the
child still knows who its parent was. Cascade, per child, in order (a grandchild waits on its parent as before):

  retarget   the parent merged: point the child at the parent's own target (walking up merged ancestors)
  rebase     the child now targets that branch: drop the parent's commits (`git rebase --onto`), once, unless a human
             already approved it or has open threads on it (then the user confirms first: a force-push resets them)
  orphan     the parent was closed without merging: the user decides
  cycle      a malformed graph (A targets B's branch, B targets A's): never walked, the user untangles it

greenlight.py turns each phase into a lifecycle step; with the `auto_stack` lifecycle option (or config.json
"auto_stack": true) greenlight retargets and dispatches the rebase itself, else every phase asks the user.
This module is pure bookkeeping and graph logic; the forge calls stay in greenlight.py.
"""
import argparse
import contextlib
import fcntl
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402
from _gl import paths as _paths  # noqa: E402


def _state() -> Path:
    return globals().get("STATE") or _paths.home()


def _file() -> Path:
    return globals().get("FILE") or (_state() / "stacks.json")


def __getattr__(name: str):
    if name == "STATE":
        return _paths.home()
    if name == "FILE":
        return _paths.state_path("stacks.json")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
MAX_DEPTH = 32  # walking up merged ancestors stops here, whatever the graph says
TTL = 30 * 86400  # an edge (or a cascade) nobody has seen for this long is forgotten
PARENT_FIELDS = ("parent", "parent_branch", "parent_target", "parent_sha")


def key(forge, project, iid):
    return f"{forge}:{project}#{iid}"


def parse_key(k):
    """Parse `forge:project#iid` -> `(forge, project, iid)`, or None if malformed."""
    if not isinstance(k, str) or ":" not in k or "#" not in k:
        return None
    forge, rest = k.split(":", 1)
    project, iid_s = rest.rsplit("#", 1)
    if not forge or not project or not (iid_s.isascii() and iid_s.isdigit()):
        return None
    return forge, project, int(iid_s)


def load():
    try:
        data = json.loads(_file().read_text())
    except (OSError, ValueError):
        return {"edges": {}}
    if not isinstance(data, dict) or not isinstance(data.get("edges"), dict):
        return {"edges": {}}
    return data | {"edges": {k: e for k, e in data["edges"].items() if isinstance(e, dict)}}


@contextlib.contextmanager
def _lock():
    st = _state()
    st.mkdir(parents=True, exist_ok=True)
    with (st / "stacks.lock").open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def _write(data):
    f = _file()
    tmp = f.with_name(f".{f.name}.{os.getpid()}.tmp")
    with tmp.open("w") as fh:
        json.dump(data, fh, indent=1, sort_keys=True)
    os.replace(tmp, f)


def update(change):
    """change(data) edits the loaded edges in place under the lock; written only when it changed something."""
    with _lock():
        data = load()
        before = json.dumps(data, sort_keys=True)
        change(data)
        if json.dumps(data, sort_keys=True) != before:
            _write(data)
        return data


def parents(listing):
    """{child key: parent key or None} for one scan's open MRs/PRs. listing: [{forge, project, iid, source, target, sha}].
    A parent is the open MR/PR in the same project whose source branch the child targets (never itself)."""
    by_source = {(m["forge"], m["project"], m["source"]): m for m in listing if m.get("source")}
    out = {}
    for m in listing:
        p = by_source.get((m["forge"], m["project"], m.get("target")))
        out[key(m["forge"], m["project"], m["iid"])] = key(p["forge"], p["project"], p["iid"]) if p and p["iid"] != m["iid"] else None
    return out


def order(graph):
    """Topological order of {child: parent|None}, roots first (Kahn's algorithm, so it always terminates).
    -> (ordered keys, {key: depth}, keys on or behind a cycle). A node whose ancestry never reaches a root is never ordered."""
    children: dict[str, list[str]] = {}
    pending: dict[str, int] = {}
    for child, parent in graph.items():
        if parent is not None and parent in graph:
            children.setdefault(parent, []).append(child)
            pending[child] = 1
        else:
            pending[child] = 0
    queue = sorted(k for k, n in pending.items() if n == 0)
    depth = dict.fromkeys(queue, 0)
    ordered = []
    while queue:
        k = queue.pop(0)
        ordered.append(k)
        for c in sorted(children.get(k, [])):
            pending[c] -= 1
            if pending[c] == 0:
                depth[c] = depth[k] + 1
                queue.append(c)
    return ordered, depth, set(graph) - set(ordered)


def cycle_of(graph, start):
    """The keys of the cycle `start` is on or behind, in walk order (bounded: never loops)."""
    seen: list[str] = []
    k = start
    while k is not None and k not in seen and len(seen) <= len(graph):
        seen.append(k)
        k = graph.get(k)
    return seen[seen.index(k):] if k in seen else seen


def _verify_cycle_members(forge, project, members, edges):
    """Validate that `members` is a >=2-node directed cycle in `edges` for `(forge, project)`; return [(key, iid, edge)] or None."""
    if not isinstance(members, list) or len(members) < 2 or len(set(members)) != len(members):
        return None
    out = []
    n = len(members)
    for i, m_key in enumerate(members):
        parsed = parse_key(m_key)
        if not parsed or parsed[:2] != (forge, project):
            return None
        m_edge = edges.get(m_key)
        if not m_edge or not m_edge.get("parent_branch") or not m_edge.get("parent"):
            return None
        if key(forge, project, m_edge["parent"]) != members[(i + 1) % n]:
            return None
        out.append((m_key, parsed[2], m_edge))
    return out


def verify_cycle(k, target_branch, default, edges, members, lookup):
    """Verify a scanned stack cycle (including MRs hanging off the cycle) against live forge state; fail closed."""
    parsed_k = parse_key(k)
    if not parsed_k or (default and target_branch == default):
        return None
    forge, project, _ = parsed_k
    loop = _verify_cycle_members(forge, project, members, edges)
    if not loop:
        return None
    edge = edges.get(k)
    if not edge or not edge.get("parent_branch") or not edge.get("parent") or target_branch != edge["parent_branch"]:
        return None
    member_set = set(members)
    if k not in member_set:
        cur = key(forge, project, edge["parent"])
        visited = {k}
        while cur not in member_set:
            if cur in visited or len(visited) > MAX_DEPTH:
                return None
            visited.add(cur)
            cur_parsed = parse_key(cur)
            cur_edge = edges.get(cur)
            if not cur_parsed or not cur_edge or not cur_edge.get("parent_branch") or not cur_edge.get("parent"):
                return None
            hit = lookup(cur_parsed[2]) or {}
            if hit.get("state") != "opened" or hit.get("target") != cur_edge["parent_branch"]:
                return None
            cur = key(forge, project, cur_edge["parent"])
    for m_key, m_iid, m_edge in loop:
        if m_key == k:
            continue
        hit = lookup(m_iid) or {}
        if hit.get("state") != "opened" or hit.get("target") != m_edge["parent_branch"]:
            return None
    return {"phase": "cycle", "members": list(members)}


def resolve_target(branch, default, is_open, lookup):
    """Where a child goes once the MR/PR from `branch` merged into it: `branch` itself if it's the default branch or an
    open MR/PR's source, else up through merged ancestors. lookup(branch) -> {state, target} of the newest MR/PR from
    that branch, or None. Bounded and cycle-safe: an unknown or looping ancestry lands on the default branch."""
    seen: set[str] = set()
    while branch and branch != default and not is_open(branch) and branch not in seen and len(seen) < MAX_DEPTH:
        seen.add(branch)
        hit = lookup(branch)
        if not hit or hit.get("state") != "merged" or not hit.get("target"):
            return default
        branch = hit["target"]
    return default if not branch or branch in seen or len(seen) >= MAX_DEPTH else branch


def observe(data, listing, scanned_projects, now=None):
    """Remember this scan's edges. A child keeps its cascade across re-parenting; a child no longer open in a scanned
    project is forgotten, and so is anything not seen for TTL."""
    now = int(now or time.time())
    graph = parents(listing)
    by_key = {key(m["forge"], m["project"], m["iid"]): m for m in listing}
    edges = data.setdefault("edges", {})
    for child, parent in graph.items():
        if parent is None:
            continue
        m, p = by_key[child], by_key[parent]
        edges[child] = {**edges.get(child, {}), "forge": m["forge"], "project": m["project"], "iid": m["iid"],
                        "parent": p["iid"], "parent_branch": p["source"], "parent_target": p.get("target"),
                        "parent_sha": p.get("sha"), "seen": now}
    for k in list(edges):
        e = edges[k]
        gone = (e.get("project") in scanned_projects or (e.get("forge"), e.get("project")) in scanned_projects) and k not in by_key
        stale = now - max(e.get("seen", 0), (e.get("cascade") or {}).get("ts", 0)) > TTL
        if gone or stale:
            edges.pop(k)
    return data


def _fill_meta(edge, k):
    """Ensure a cascade-only edge still carries forge/project/iid so observe() can prune it once the child closes."""
    if "project" not in edge and ":" in k and "#" in k:
        forge, rest = k.split(":", 1)
        project, iid_s = rest.rsplit("#", 1)
        edge.setdefault("forge", forge)
        edge.setdefault("project", project)
        if iid_s.isdigit():
            edge.setdefault("iid", int(iid_s))


def apply(data, changes, now=None):
    """changes: [(child key, cascade dict | None)] from a scan: start, advance (None clears) a child's cascade."""
    now = int(now or time.time())
    edges = data.setdefault("edges", {})
    for k, cascade in changes:
        if cascade is None:
            if k in edges:
                old = edges[k].pop("cascade", None)
                if not old or edges[k].get("parent") == old.get("parent"):
                    for f in PARENT_FIELDS:
                        edges[k].pop(f, None)
                if not edges[k].get("parent"):
                    edges.pop(k)
            continue
        e = edges.setdefault(k, {})
        _fill_meta(e, k)
        e["cascade"] = {**cascade, "ts": now}
        e.setdefault("seen", now)
    return data


def human_hold(mr, me, bot):
    """Why a force-push would cost a human something: their approval or their open threads. None when nobody's would."""
    robots = {me, bot, None, ""}
    approvers = sorted(set(mr.get("_approved_by") or []) - robots)
    threads = [d for d in mr.get("_discussions") or [] if d.get("notes") and d["notes"][0].get("resolvable")
               and not d["notes"][0].get("resolved") and d["notes"][0].get("author", {}).get("username") not in robots]
    bits = ([f"{len(approvers)} approval{'s' * (len(approvers) != 1)} ({', '.join(approvers)})"] if approvers else []) + \
           ([f"{len(threads)} open review thread{'s' * (len(threads) != 1)}"] if threads else [])
    return " and ".join(bits) or None


def needs_rebase(mr, merge_method):
    """After a retarget: the parent's commits are already in the target only by a plain merge; squash or rebase rewrote
    them, so the child carries duplicates until it's rebased. A conflict or a forge-asked rebase needs one either way."""
    return bool(mr.get("has_conflicts") or mr.get("detailed_merge_status") in ("need_rebase", "conflict")
                or merge_method in ("squash", "rebase"))


def phase(mr, edge, cycle, lookup):
    """-> (cascade phase dict | None, change for apply() | False). edge: what stacks.json remembers for this child.
    lookup(iid) -> {state, target, sha} of an MR/PR by number (a forge call: made only when the edge says it moved)."""
    base, sha = mr.get("target_branch"), mr.get("sha")
    if cycle:
        return {"phase": "cycle", "members": cycle}, False
    c = (edge or {}).get("cascade")
    if c and base == c.get("target"):  # retargeted (by us or the forge): rebase once, then the cascade is over
        if c.get("sha") and c["sha"] != sha:
            return None, None
        return {**c, "phase": "rebase"}, ({**c, "sha": sha} if not c.get("sha") else False)
    if not edge or not edge.get("parent") or edge.get("parent_branch") == base:
        return None, False
    # it targets something other than the parent we saw: the forge (or someone) retargeted it after the parent went away
    hit = lookup(edge["parent"]) or {}
    if hit.get("state") in ("opened", "closed"):
        return None, None  # retargeted away while the parent wasn't merged: drop the stale edge
    if hit.get("state") != "merged":
        return None, False
    c = {"parent": edge["parent"], "parent_sha": hit.get("sha") or edge.get("parent_sha"), "target": base, "sha": sha}
    return {**c, "phase": "rebase"}, c


def stranded(mr, edge, parent, hit, target):
    """The child targets `parent`'s branch and that MR/PR left the open listing: retarget it (merged) or ask (closed)."""
    if not hit or hit.get("state") not in ("merged", "closed"):
        return None, False
    if hit["state"] == "closed":
        return {"phase": "orphan", "parent": parent, "target": mr.get("_default_branch")}, False
    c = {"parent": parent, "parent_sha": hit.get("sha") or (edge or {}).get("parent_sha"), "target": target, "sha": None}
    return {**c, "phase": "retarget"}, c


def _list(args):
    edges = load()["edges"]
    if args.json:
        print(json.dumps(edges, indent=1, sort_keys=True))
        return 0
    for k, e in sorted(edges.items()):
        c = e.get("cascade")
        parent = e.get("parent") or (c or {}).get("parent")
        branch = f" ({e.get('parent_branch')} → {e.get('parent_target')})" if e.get("parent_branch") else ""
        print(f"{k}  ← #{parent}{branch}"
              + (f"  cascade: onto {c.get('target')}{' (retargeted)' if c.get('sha') else ''}" if c else ""))
    return 0


def _forget(args):
    found = []
    update(lambda d: found.append(d["edges"].pop(args.key, None)))
    print(f"forgot {args.key}" if found[0] else f"no edge {args.key}")
    return 0 if found[0] else 1


def main(argv=None):
    ap = argparse.ArgumentParser(prog="stacks.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=_list)
    p = sub.add_parser("forget")
    p.add_argument("key")
    p.set_defaults(fn=_forget)
    args = ap.parse_args(argv)
    with diag.span("stacks", op=args.cmd):
        return args.fn(args)


if __name__ == "__main__":
    diag.install("stacks")
    sys.exit(main())
