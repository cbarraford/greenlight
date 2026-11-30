#!/usr/bin/env python3
"""Campaigns: one change across several repos, merged in order.

    campaigns.py create ID --title T                    a new, empty campaign
    campaigns.py add ID PATH [--depends-on PATH ...]    a workspace joins it (again: its depends_on is replaced)
    campaigns.py status [ID] [--json]                   each member's MR, step and what it waits on (as of the last scan)
    campaigns.py list [--json]                          the campaigns, with merged / total
    campaigns.py remove ID [PATH]                       a member leaves (no PATH: the whole campaign goes)

$GREENLIGHT_HOME/campaigns.json: {"campaigns": [{"id", "title", "members": [{"path", "depends_on": [path, ...]}],
"merged": {path: ts}}]}. A member is a workspace (its worktree path); depends_on names other members of the same
campaign. greenlight.py's scan holds a member's merge (owner `dependency`) until every member it depends on has merged,
asks the user when one was closed without merging or the depends_on graph has a cycle, and puts each member's campaign
progress on its scan row (`campaign`). A member seen merged is remembered here, so cleanup removing its workspace never
releases or blocks the rest.
"""
import argparse
import contextlib
import fcntl
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402

STATE = Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")
FILE = STATE / "campaigns.json"
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def norm(path):
    return os.path.normpath(os.path.expanduser(str(path)))


def load():
    try:
        data = json.loads(FILE.read_text())
    except (OSError, ValueError):
        return {"campaigns": []}
    return data if isinstance(data, dict) and isinstance(data.get("campaigns"), list) else {"campaigns": []}


@contextlib.contextmanager
def _lock():
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "campaigns.lock").open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def update(change):
    """change(data) edits the campaigns in place under the lock; written only when it changed something."""
    with _lock():
        data = load()
        before = json.dumps(data, sort_keys=True)
        out = change(data)
        if json.dumps(data, sort_keys=True) != before:
            tmp = FILE.with_name(f".{FILE.name}.{os.getpid()}.tmp")
            with tmp.open("w") as fh:
                json.dump(data, fh, indent=1, sort_keys=True)
            os.replace(tmp, FILE)
        return out


def find(data, cid):
    return next((c for c in data["campaigns"] if c.get("id") == cid), None)


def _need(data, cid):
    c = find(data, cid)
    if c is None:
        raise ValueError(f"no campaign {cid}")
    return c


def order(camp):
    """Members' paths, upstream first (Kahn: always terminates) -> (ordered, paths on or behind a cycle).
    A depends_on naming a path outside the campaign is ignored here (status shows it)."""
    members = [norm(m["path"]) for m in camp.get("members") or []]
    deps = {norm(m["path"]): [d for d in map(norm, m.get("depends_on") or []) if d in members] for m in camp.get("members") or []}
    left = {p: len(deps.get(p, [])) for p in members}
    queue, ordered = [p for p in members if left[p] == 0], []
    while queue:
        p = queue.pop(0)
        ordered.append(p)
        for q in members:
            if p in deps.get(q, []):
                left[q] -= 1
                if left[q] == 0:
                    queue.append(q)
    return ordered, set(members) - set(ordered)


def create(data, cid, title):
    if not ID_RE.fullmatch(cid or ""):
        raise ValueError("a campaign id is letters, digits, '.', '_' or '-' (up to 64)")
    if find(data, cid):
        raise ValueError(f"campaign {cid} exists")
    data["campaigns"].append({"id": cid, "title": title or cid, "created": int(time.time()), "members": [], "merged": {}})
    return data


def add(data, cid, path, depends_on=()):
    """Add (or re-add) a member. Every depends_on must already be a member; a cycle is refused."""
    c, path = _need(data, cid), norm(path)
    have = {norm(m["path"]) for m in c["members"]}
    deps = list(dict.fromkeys(norm(d) for d in depends_on))
    if path in deps:
        raise ValueError("a member can't depend on itself")
    if missing := [d for d in deps if d not in have]:
        raise ValueError(f"not in campaign {cid} (add it first): {', '.join(missing)}")
    members = [m for m in c["members"] if norm(m["path"]) != path] + [{"path": path, "depends_on": deps}]
    if order({"members": members})[1]:
        raise ValueError("that depends_on would make a cycle")
    c["members"] = members
    return data


def remove(data, cid, path=None):
    """A member leaves (and leaves every depends_on), or with no path the campaign goes."""
    c = _need(data, cid)
    if path is None:
        data["campaigns"].remove(c)
        return data
    path = norm(path)
    if path not in {norm(m["path"]) for m in c["members"]}:
        raise ValueError(f"{path} isn't in campaign {cid}")
    c["members"] = [{**m, "depends_on": [d for d in m.get("depends_on") or [] if norm(d) != path]}
                    for m in c["members"] if norm(m["path"]) != path]
    c.get("merged", {}).pop(path, None)
    return data


def _by_path(rows):
    return {norm(r["path"]): r for r in rows if isinstance(r, dict) and r.get("path")}


def _mr_state(r):
    return ((r or {}).get("mr") or {}).get("state")


def merged_of(camp, rows_by_path):
    """Members that have merged: remembered in campaigns.json, or merged in the given scan rows."""
    paths = {norm(m["path"]) for m in camp.get("members") or []}
    return {p for p in paths if p in (camp.get("merged") or {}) or _mr_state(rows_by_path.get(p)) == "merged"}


def _label(path, rows_by_path):
    return (rows_by_path.get(path) or {}).get("name") or os.path.basename(path)


def hold_of(camp, path, rows_by_path):
    """{hold, ask} when this member's merge must wait, else None. ask: it needs the user (a closed upstream, a cycle)."""
    title, cyclic = camp.get("title") or camp["id"], order(camp)[1]
    if path in cyclic:
        return {"hold": f"campaign {title}'s depends_on forms a cycle: fix it (campaigns.py remove/add) before merging", "ask": True}
    member: dict = next((m for m in camp["members"] if norm(m["path"]) == path), {})
    merged = merged_of(camp, rows_by_path)
    waiting = [d for d in map(norm, member.get("depends_on") or []) if d not in merged]
    if not waiting:
        return None
    closed = [d for d in waiting if _mr_state(rows_by_path.get(d)) == "closed"]
    if closed:
        names = ", ".join(_label(d, rows_by_path) for d in closed)
        return {"hold": f"upstream {names} was closed without merging (campaign {title}): merge anyway, "
                        f"or drop it from the campaign (campaigns.py remove {camp['id']} …)?", "ask": True}
    return {"hold": f"waiting on {', '.join(_label(d, rows_by_path) for d in waiting)} to merge first (campaign {title})", "ask": False,
            "waiting_on": [_label(d, rows_by_path) for d in waiting]}


def annotate(rows, data, prev_rows):
    """Before the scan evaluates: r["_campaign"] = the hold on each member's merge, judged from the previous scan's rows
    (and campaigns.json's merged record), so a merge waits at least one scan after its upstream lands, never less."""
    if not data["campaigns"]:
        return rows
    prev = _by_path(prev_rows)
    for r in rows:
        path = norm(r.get("path") or "")
        holds = [h for c in data["campaigns"] if path in {norm(m["path"]) for m in c.get("members") or []}
                 if (h := hold_of(c, path, prev))]
        if holds:
            ask = next((h for h in holds if h["ask"]), None)  # a question beats a wait
            if ask or len(holds) == 1:
                r["_campaign"] = ask or holds[0]
            else:  # in two campaigns, waiting in both
                r["_campaign"] = {"hold": "; ".join(h["hold"] for h in holds), "ask": False,
                                  "waiting_on": [w for h in holds for w in h.get("waiting_on", [])]}
    return rows


def rollup(rows, data):
    """After the scan: r["campaign"] on every member's row (progress, place, what it waits on). -> {campaign id: [paths
    merged in this scan that campaigns.json doesn't remember yet]}."""
    now, newly = _by_path(rows), {}
    for c in data["campaigns"]:
        ordered, cyclic = order(c)
        merged = merged_of(c, now)
        newly[c["id"]] = sorted(p for p in merged if p not in (c.get("merged") or {}))
        for r in rows:
            path = norm(r.get("path") or "")
            if path not in ordered and path not in cyclic:
                continue
            h = (r.get("_campaign") or {}) if path in ordered else {"hold": "depends_on cycle", "ask": True}
            r["campaign"] = {"id": c["id"], "title": c.get("title") or c["id"], "members": len(c.get("members") or []),
                             "merged": len(merged), "position": ordered.index(path) + 1 if path in ordered else None,
                             "hold": h.get("hold"), "ask": bool(h.get("ask"))}
    return {k: v for k, v in newly.items() if v}


def mark_merged(data, newly, now=None):
    now = int(now or time.time())
    for cid, paths in newly.items():
        if c := find(data, cid):
            c.setdefault("merged", {}).update(dict.fromkeys(paths, now))
    return data


def status(data, rows, cid=None):
    """[{id, title, merged, members: [{path, name, mr, state, step, owner, depends_on, hold}]}] in merge order."""
    by = _by_path(rows)
    out = []
    for c in data["campaigns"]:
        if cid and c["id"] != cid:
            continue
        ordered, cyclic = order(c)
        merged, members = merged_of(c, by), []
        deps = {norm(m["path"]): [norm(d) for d in m.get("depends_on") or []] for m in c["members"]}
        for p in ordered + sorted(cyclic):
            r = by.get(p) or {}
            members.append({"path": p, "name": _label(p, by), "mr": (r.get("mr") or {}).get("ref"),
                            "state": "merged" if p in merged else _mr_state(r) or ("gone" if not r else "no MR"),
                            "step": (r.get("next") or {}).get("step"), "owner": (r.get("next") or {}).get("owner"),
                            "depends_on": [_label(d, by) for d in deps.get(p, [])],
                            "hold": (hold_of(c, p, by) or {}).get("hold")})
        out.append({"id": c["id"], "title": c.get("title") or c["id"], "merged": len(merged), "total": len(c["members"]),
                    "members": members})
    return out


def _last_rows():
    try:
        return json.loads((STATE / "last.json").read_text()).get("rows") or []
    except (OSError, ValueError, AttributeError):
        return []


def _print_status(camps):
    for c in camps:
        print(f"{c['id']}  {c['title']}  ({c['merged']}/{c['total']} merged)")
        for m in c["members"]:
            print(f"  {m['name']}  {m['mr'] or '-'}  {m['state']}" + (f"  {m['step']}/{m['owner']}" if m["step"] else "")
                  + (f"  after {', '.join(m['depends_on'])}" if m["depends_on"] else "") + (f"\n    holding: {m['hold']}" if m["hold"] else ""))


def _run(args):
    if args.cmd == "create":
        update(lambda d: create(d, args.id, args.title))
        print(f"created {args.id}")
    elif args.cmd == "add":
        update(lambda d: add(d, args.id, args.path, args.depends_on))
        print(f"added {norm(args.path)} to {args.id}")
    elif args.cmd == "remove":
        update(lambda d: remove(d, args.id, args.path))
        print(f"removed {norm(args.path) if args.path else args.id}")
    elif args.cmd == "list":
        camps = status(load(), _last_rows())
        if args.json:
            print(json.dumps([{k: c[k] for k in ("id", "title", "merged", "total")} for c in camps], indent=1))
        for c in [] if args.json else camps:
            print(f"{c['id']}  {c['title']}  ({c['merged']}/{c['total']} merged)")
    else:
        camps = status(load(), _last_rows(), args.id)
        if args.id and not camps:
            raise ValueError(f"no campaign {args.id}")
        if args.json:
            print(json.dumps(camps, indent=1))
        else:
            _print_status(camps)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="campaigns.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("create")
    p.add_argument("id")
    p.add_argument("--title", default="")
    p = sub.add_parser("add")
    p.add_argument("id")
    p.add_argument("path")
    p.add_argument("--depends-on", action="append", default=[])
    p = sub.add_parser("remove")
    p.add_argument("id")
    p.add_argument("path", nargs="?")
    for name in ("status", "list"):
        p = sub.add_parser(name)
        if name == "status":
            p.add_argument("id", nargs="?")
        p.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    with diag.span("campaigns", op=args.cmd):
        try:
            return _run(args)
        except ValueError as e:
            print(f"campaigns.py: {e}", file=sys.stderr)
            return 2


if __name__ == "__main__":
    diag.install("campaigns")
    sys.exit(main())
