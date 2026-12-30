"""Board, forge, DisplayFrame, and dashboard snapshot domain module."""

from __future__ import annotations

import calendar
import contextlib
import importlib
import json
import os
import re
import time
from collections import Counter
from collections.abc import Sequence
from functools import cached_property
from typing import Any

from _gl import state_io
from _gl.state_io import write_json_atomic as _write_json
from agent_sessions import add_sessions
from dash_rpc.admin import _full_send_conf, _full_send_fields, _max_concurrent_agents, oops
from dash_rpc.page_design import STATES, cached_page, page_change, page_sigs, suggestion_fields
from dash_rpc.source import (
    DashDataSource,
    _clone_last_json,
    _is_keyable_row,
    _last_rows,
    _load_last_json,
    _read_cached_json_file,
    current_source,
    dash_dir,
    resolve,
)
from dashboard_rows import (
    NEXT_SCAN,
    WorkspaceHosts,
    _normalize_row,
    advice,
    auto_parked,
    hidden_tree,
    live_asking,
    live_rows,
    live_stage,
    live_state,
    parked_by_hand,
    progress,
    state_of,
    update_agent,
)
from prompt_store import autorun, block_of, moves
from window_scope import in_window, project_in, window_only, window_projects

BOARD_SAMPLE_TTL = 15  # three five-second dashboard frames
BOARD_WORKTREE_FIELDS = ("path", "displayName", "repo", "repoId", "branch", "comment", "isMainWorktree", "isArchived", "lastOutputAt")

GH_WORK = """fragment ForgeItems on SearchResultItemConnection { nodes {
  ... on PullRequest { number title url isDraft updatedAt reviewDecision mergeable repository { nameWithOwner }
    commits(last: 1) { nodes { commit { statusCheckRollup { state } } } } }
  ... on Issue { number title url updatedAt repository { nameWithOwner } labels(first: 5) { nodes { name } }
    closedByPullRequestsReferences(first: 1) { totalCount } } } }"""


class BoardAllow(dict):
    """Card identities plus displayed worktree IDs, in-scope done targets, and the last full scan's timestamp."""

    members: list[Any]
    done: dict[str, Any]
    scanned: int | None = None
    observed: float | None = None
    projects: list[Any] | None = None
    outside: list[Any] | None = None


def _default_add_resume(*args: Any, **kwargs: Any) -> bool:
    from dash_rpc.trees import add_resume  # noqa: PLC0415

    return add_resume(*args, **kwargs)


def _default_resume_agent(ag: Any, w: Any = None) -> Any:
    from dash_rpc.trees import resume_agent  # noqa: PLC0415

    return resume_agent(ag, w)


def _default_read_cleanup_skipped() -> dict[str, Any]:
    from dash_rpc.trees import _read_cleanup_skipped  # noqa: PLC0415

    return _read_cleanup_skipped()


def _default_cleanup_skip_for(path: str | None, skipped: dict[str, Any] | None) -> dict[str, Any] | None:
    from dash_rpc.trees import _cleanup_skip_for  # noqa: PLC0415

    return _cleanup_skip_for(path, skipped)


def window_scope_projects(only: Any = None) -> tuple[list[str], list[str]] | None:
    """``(inside, outside)`` project names for the chat window, or None with no window."""
    import peers  # noqa: PLC0415

    scope = window_only(only)
    if scope is None:
        return None
    return window_projects([*_last_rows(), *peers.cached_rows()], scope)


def board(
    only: Any = None,
    with_ids: bool = False,
    *,
    quick: bool = False,
    source: DashDataSource | None = None,
) -> str | tuple[str, BoardAllow]:
    """The chat's view of every workspace: one line each with its lifecycle step, owner, and next move."""
    import conflict_radar  # noqa: PLC0415
    import peers  # noqa: PLC0415
    import ws_state  # noqa: PLC0415

    only = window_only(only)
    rows, blk, scanned, observed = _board_rows(unscanned_ok=only is not None, quick=quick, source=source)
    identity_counts: dict[tuple[Any, ...], int] = {}
    for r in rows:
        mr_ref = (r.get("mr") or {}).get("ref")
        ident = (r["name"], mr_ref if isinstance(mr_ref, str) else None, r["project"])
        identity_counts[ident] = identity_counts.get(ident, 0) + 1
    lines, done, allowed = [], 0, BoardAllow()
    if only is not None:
        allowed.projects, allowed.outside = window_projects([*rows, *peers.cached_rows()], only)
        rows = [r for r in rows if in_window(r, only)]
    allowed.members = []
    allowed.done = {}
    allowed.scanned = scanned
    allowed.observed = observed
    progress_fn = resolve("progress", progress, source=source)
    for r in rows:
        st, why = state_of(r, blk)
        mr = r.get("mr") or {}
        allowed.members.append((r["id"], r.get("branch"), r.get("forge"), r.get("project"), mr.get("ref"), mr.get("target_branch")))
        if st == "done":
            done += 1
            if r.get("card"):
                allowed.done[r["card"]] = (
                    r.get("forge") or "", r.get("project") or "", mr.get("ref") or "", mr.get("sha") or "",
                    r.get("goal") or "", mr.get("target_branch") or "", r.get("id") or "", r.get("branch") or "",
                    ws_state.stage_of(r),
                )
            continue
        if r.get("card"):
            allowed[r["card"]] = (
                r.get("forge") or "", r.get("project") or "", (r.get("mr") or {}).get("ref") or "",
                (r.get("mr") or {}).get("sha") or "", r.get("goal") or "",
                (r.get("mr") or {}).get("target_branch") or "", r.get("id") or "", r.get("branch") or "",
                ws_state.stage_of(r),
            )
        _, steps, i = progress_fn(r)
        mr, nxt, ad = r.get("mr") or {}, r["next"], advice(r)
        ref_str = mr["ref"] if isinstance(mr.get("ref"), str) else None
        url_str = mr["web_url"] if isinstance(mr.get("web_url"), str) else None
        ref = f"[{ref_str}]({url_str})" if ref_str and url_str else ref_str or "no MR"
        where = f"step {i + 1}/{len(steps)} {nxt['step']}" if steps and i is not None else nxt["step"]
        ident = (r["name"], ref_str, r["project"])
        location = f", {r['path']}" if identity_counts[ident] > 1 else ""
        detail = why if (r.get("agent") or {}).get("state") == "waiting" else (nxt.get("action") or why)
        if r.get("local"):
            detail += " · " + r["goal"]
        lines.append((
            (st != "needs", st != "raised"),
            f"- {r['name']} ({ref}, {r['project']}{location}): {where} · on {nxt['owner']} · {detail[:110]}"
            + (f" · do: {ad}" if ad else "")
            + (" · agent working" if (r.get("agent") or {}).get("state") == "working" else "")
            + (f" · overlap: {ov}" if (ov := conflict_radar.short(r.get("overlaps"))) else ""),
        ))
    lines.sort(key=lambda x: x[0])
    far = peers.board_lines(only)
    result = "\n".join([*(line for _, line in lines), *far]) + f"\n({done} more finished)" * bool(done)
    return (result, allowed) if with_ids else result


def _remember_board_agents(live: dict[str, tuple[dict[str, Any], dict[str, Any] | None]], observed: float) -> None:
    """Save the worktree fields and prompt excerpts the board displays."""
    import greenlight  # noqa: PLC0415

    path = greenlight.STATE / "dash" / "board-agents.json"
    socket = os.environ.get("GREENLIGHT_TMUX_SOCKET") or "greenlight"
    rows = {}
    for wid, (w, ag) in live.items():
        ag = ag or {}
        agent = {k: ag[k] for k in ("state", "shells") if k in ag}
        if isinstance(asking := ag.get("asking"), dict):
            agent["asking"] = {"kind": asking.get("kind"), "text": greenlight.prompt_text(ag)}
        rows[wid] = {k: w[k] for k in BOARD_WORKTREE_FIELDS if k in w} | {"agents": [agent] if w.get("agents") else []}
    with contextlib.suppress(OSError), state_io.file_lock(path.with_suffix(".lock"), nonblock=True, mode=0o600):
        prev = _read_cached_json_file(path, no_symlink=True) or {}
        at = prev.get("observed")
        if prev.get("socket") != socket or not isinstance(at, int | float) or not observed < at <= time.time():
            _write_json(path, {"observed": observed, "socket": socket, "rows": rows})


def _recent_board_agents(scan_mtime: float) -> tuple[dict[str, tuple[dict[str, Any], dict[str, Any]]] | None, float | None]:
    import greenlight  # noqa: PLC0415

    sample = _read_cached_json_file(greenlight.STATE / "dash" / "board-agents.json", no_symlink=True) or {}
    at, rows = sample.get("observed"), sample.get("rows")
    if (
        sample.get("socket") != (os.environ.get("GREENLIGHT_TMUX_SOCKET") or "greenlight")
        or not isinstance(at, int | float)
        or isinstance(at, bool)
        or not scan_mtime <= at
        or not 0 <= time.time() - at <= BOARD_SAMPLE_TTL
        or not isinstance(rows, dict)
    ):
        return None, None
    live: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for wid, w in rows.items():
        if (
            not isinstance(w, dict)
            or not isinstance(w.get("displayName"), str)
            or not isinstance(w.get("path"), str)
            or any(w.get(k) is not None and not isinstance(w[k], str) for k in ("repo", "repoId", "branch", "comment"))
            or not isinstance(w.get("agents"), list)
            or any(not isinstance(a, dict) for a in w["agents"])
        ):
            return None, None
        live[wid] = (w, next(iter(w["agents"]), {}))
    return live, at


def _valid_scan_ts(raw: Any) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int | float) or not (0 < raw < 10**18):
        return None
    return int(raw)


def _scan_floor(snap: dict[str, Any], scanned: int | None) -> int | None:
    if "started" not in snap:
        return scanned
    started = _valid_scan_ts(snap.get("started"))
    return min(started, scanned) if started is not None and scanned is not None else None


def _load_board_snap(unscanned_ok: bool) -> tuple[dict[str, Any], float]:
    import greenlight  # noqa: PLC0415

    p = greenlight.STATE / "last.json"
    scan_mtime = 0.0
    try:
        with p.open() as fh:
            snap = json.load(fh)
            scan_mtime = os.fstat(fh.fileno()).st_mtime
    except (FileNotFoundError, ValueError):
        if not unscanned_ok:
            raise FileNotFoundError(f"{p} is missing or damaged; the next scan writes it again") from None
        return {"rows": []}, 0.0
    if not isinstance(snap, dict) or not isinstance(snap.get("rows"), list):
        if not unscanned_ok:
            raise FileNotFoundError(f"{p} is damaged; the next scan writes it again")
        return {"rows": []}, 0.0
    return snap, scan_mtime


def _read_board_rows(
    unscanned_ok: bool = False,
    *,
    quick: bool = False,
    source: DashDataSource | None = None,
) -> tuple[list[dict[str, Any]], Any, int | None, float | None, int | None, Any]:
    """Join the saved scan with worktrees, the blocking cache, scan timestamps, observation start floor, and the live listing (None: it failed)."""
    import blocking  # noqa: PLC0415
    import diag  # noqa: PLC0415
    import guardrails  # noqa: PLC0415
    import parking  # noqa: PLC0415

    snap, scan_mtime = _load_board_snap(unscanned_ok)
    rows = [r for r in snap["rows"] if isinstance(r, dict)]
    blk = blocking.cached()
    scanned = _valid_scan_ts(snap.get("ts"))
    scan_floor = _scan_floor(snap, scanned)
    live_fn = resolve("live_agents", live_agents, source=source)
    with diag.span("board_worktrees") as timing:
        live, observed = _recent_board_agents(scan_mtime) if quick else (None, None)
        timing["name"] = "sample" if live is not None else "live"
        if live is None:
            at = time.time()
            try:
                live = live_fn()
            except Exception:  # noqa: BLE001
                timing["name"] = "scan_only"
            if quick and live is not None:
                _remember_board_agents(live, at)
    if live is not None:
        scanned_ids = {
            r["id"] for r in rows
            if isinstance(r.get("id"), str | int) and not isinstance(r.get("id"), bool) and r["id"]
        }
        rows = live_rows(rows, live)
        for r in rows:
            _normalize_row(r)
            if r.get("id") not in scanned_ids:
                r["_live_only"] = True
            w, ag = live[r["id"]]
            if ag:
                r["agent"] = {**r["agent"], "state": live_state(r["agent"], ag, w)}
            elif isinstance(w.get("agents"), list):
                r["agent"] = {**r["agent"], "state": "none"}
            live_asking(r["agent"], ag)
            nxt = r.get("next") or {}
            if (nxt.get("step") == "parked" and not nxt.get("auto")
                    and parking.says_parked(r.get("comment")) and not parking.says_parked(w.get("comment"))):
                r["next"] = {"step": "freeform", "owner": "greenlight", "action": NEXT_SCAN}  # unparked since that scan: it's worked on again
    else:
        rows = [_normalize_row(r) for r in rows if _is_keyable_row(r)]
    if any(not r.get("card") for r in rows):
        import ws_state  # noqa: PLC0415

        rows = ws_state.keyed(rows, migrate=False)
    if stalls := guardrails.stalls():
        for r in rows:
            guardrails.mark_stalled(r, stalls, live[r["id"]][1] if live is not None else None)
    return rows, blk, scanned, observed, scan_floor, live


def _board_rows(
    unscanned_ok: bool = False,
    *,
    quick: bool = False,
    source: DashDataSource | None = None,
) -> tuple[list[dict[str, Any]], Any, int | None, float | None]:
    """Join the saved scan with worktrees, the blocking cache and the two sources' timestamps."""
    rows, blk, scanned, observed, _, _ = _read_board_rows(unscanned_ok=unscanned_ok, quick=quick, source=source)
    return rows, blk, scanned, observed


def _valid_project(v: Any) -> bool:
    return isinstance(v, str) and bool(re.fullmatch(r"[\w.][\w.-]*(?:/[\w.-]+)+", v)) and ".." not in v


def _valid_ref(v: Any) -> bool:
    return isinstance(v, str) and bool(re.fullmatch(r"[#!][0-9]+", v))


def _url_parts(v: Any) -> tuple[str, str, str] | None:
    from urllib.parse import urlsplit  # noqa: PLC0415

    if not isinstance(v, str) or not v or any(ch.isspace() for ch in v):
        return None
    try:
        u = urlsplit(v)
        _ = u.port
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or not u.hostname or u.netloc.endswith(":") or u.query or u.fragment:
        return None
    m = re.fullmatch(r"/([^/]+(?:/[^/]+)+?)/(?:(?:-/)?(merge_requests)|(pull))/([0-9]+)", u.path)
    if not m:
        return None
    return m.group(1), ("!" if m.group(2) else "#"), m.group(4)


def _path_gone(p: str) -> bool:
    try:
        os.stat(p)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def _board_mr_check(
    r: dict[str, Any], mr: dict[str, Any], progress_fn: Any, mr_required_steps: set[str],
) -> tuple[Any, Any, list[str], int | None, bool]:
    """Validate a board row's MR identity and return (project, ref, steps, idx, mr_inconclusive)."""
    url_p = _url_parts(mr.get("web_url"))
    bad_url = mr.get("web_url") is not None and url_p is None
    url_conflict = url_p is not None and (mr.get("ref") is not None and mr.get("ref") != f"{url_p[1]}{url_p[2]}")
    ref_num = url_p[2] if url_p else (mr["ref"][1:] if _valid_ref(mr.get("ref")) else None)
    ref_prefix = url_p[1] if url_p else (mr["ref"][0] if _valid_ref(mr.get("ref")) else None)
    forge = r.get("forge") or mr.get("forge")
    forge_prefix = {"github": "#", "gitlab": "!"}.get(forge) if isinstance(forge, str) else None
    forge_conflict = bool(forge_prefix and ref_prefix and ref_prefix != forge_prefix)
    iid = mr.get("iid")
    iid_conflict = iid is not None and (isinstance(iid, bool) or not isinstance(iid, int) or str(iid) != ref_num)
    mr_ident = not bad_url and not url_conflict and not iid_conflict and not forge_conflict and (
        url_p is not None or (_valid_project(r.get("project")) and _valid_ref(mr.get("ref")))
    )
    proj = url_p[0] if url_p else r.get("project")
    _, steps, i = progress_fn(r if "project" in r else {**r, "project": proj or ""})
    step = (r.get("next") or {}).get("step")
    mr_needed = step != "done" and (
        step in mr_required_steps or ("mr_open" in steps and i is not None and i > steps.index("mr_open"))
    )
    stale = bool(r.get("_stale_forge")) or bool(r.get("_stale_lasting")) or bool(r.get("_mr_inconclusive"))
    inconclusive = (not mr_ident or stale) if mr else (mr_needed or stale)
    ref = mr.get("ref") or (f"{url_p[1]}{url_p[2]}" if url_p else None)
    return proj, ref, steps, i, inconclusive


def board_json(*, source: DashDataSource | None = None) -> dict[str, Any]:
    """``dash.py board --all --json``: this host's unfinished workspaces as rows, and the peers it can ask in turn."""
    import attention  # noqa: PLC0415
    import decisions  # noqa: PLC0415
    import diag  # noqa: PLC0415
    import fullsend  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    import parking  # noqa: PLC0415
    import peers  # noqa: PLC0415
    from gl_core.lifecycle import BUILTIN  # noqa: PLC0415

    rows, blk, scanned, _, scan_floor, live = _read_board_rows(unscanned_ok=True, source=source)
    progress_fn = resolve("progress", progress, source=source)
    out, done, members = [], 0, fullsend.members(strict=True)
    incomplete = scanned is None and bool(members)
    mr_required_steps = (set(BUILTIN) - {"mr_open"}) | {"error", "review"}
    seen_members: set[int] = set()
    wakes: set[str] = set()
    parked = {r.get("id") for r in rows if r["next"]["step"] == "parked" or parking.says_parked((r if live is None else live[r["id"]][0]).get("comment"))}
    if parked:
        with contextlib.suppress(Exception):  # unknown: the other hosts don't wait for this one
            wakes = parking.wakes(live)
    stalled = attention.stalled(decisions.load()) | {r.get("id") for r in rows if r.get("_watchdog")}
    for r in rows:
        raw_mr = r.get("mr")
        bad_mr = raw_mr is not None and not isinstance(raw_mr, dict)
        mr = raw_mr if isinstance(raw_mr, dict) else {}
        safe_r = {**r, "mr": mr} if bad_mr else r
        entry = fullsend.member(r.get("path"), r.get("card"), r.get("id"), fullsend._branch(safe_r), snapshot=members)
        proj, ref, steps, i, mr_inconclusive = _board_mr_check(safe_r, mr, progress_fn, mr_required_steps)
        if bad_mr:
            mr_inconclusive = True
        if entry is not None:
            enrolled = peers._epoch(entry.get("since"))
            if scan_floor is None or enrolled is None or scan_floor <= enrolled:
                mr_inconclusive = True
        if entry is not None and not r.get("_live_only") and not mr_inconclusive:
            seen_members.add(id(entry))
        st, why = state_of(safe_r, blk)
        if st == "done":
            done += 1
            continue
        nxt = r["next"]
        item: dict[str, Any] = {
            "name": r["name"],
            "id": r.get("id"),
            "path": r.get("path"),
            "repo": r.get("repo") or r.get("repo_id"),
            "branch": r.get("branch"),
            "project": proj,
            "ref": ref,
            "url": mr.get("web_url"),
            "step": f"step {i + 1}/{len(steps)} {nxt['step']}" if steps and i is not None else nxt["step"],
            "owner": r.get("_scan_owner") or nxt["owner"],  # other hosts read a stall from `stalled`, below
            "state": st,
            "agent": (r.get("agent") or {}).get("state"),
            "detail": why if (r.get("agent") or {}).get("state") == "waiting" else (nxt.get("action") or why),
            "full_send": (entry.get("since") or 1) if entry else "",  # when it was handed to Chief here; "": it isn't
        }
        for k, ids in (("parked", parked), ("wakes", wakes), ("stalled", stalled)):  # parked: a workspace with no forge never has that step
            if r.get("id") in ids:
                item[k] = True
        raw_proj = r.get("project")
        if isinstance(raw_proj, str) and _valid_project(raw_proj) and isinstance(proj, str) and raw_proj.casefold() != proj.casefold():
            item["source_project"] = raw_proj
        out.append(item)
    if any(not v.get("joining") and id(v) not in seen_members and (not v.get("local", True) or not _path_gone(p))
           for p, v in members.items()):
        incomplete = True
    return {
        "host": greenlight.here(), "peers": peers.peers(), "peer_hosts": peers.peer_hosts(), "rows": out, "done": done,
        "full_send_incomplete": incomplete, "tick_age": diag.tick_age(),
    }


def gl_item(m: dict[str, Any], role: str) -> dict[str, Any]:
    """A GitLab MR or issue in ``forge_line``'s shape."""
    if "iid" in m and "source_branch" in m:
        st = (
            ["draft"] * bool(m.get("draft"))
            + ["conflicts"] * bool(m.get("has_conflicts"))
            + [(m.get("detailed_merge_status") or "").replace("draft_status", "").replace("_", " ")]
        )
    else:
        st = [
            ", ".join(m.get("labels") or []),
            f"due {m['due_date']}" if m.get("due_date") else "",
            "has an MR" if m.get("merge_requests_count") else "no MR",
        ]
    return {"role": role, "ref": m["references"]["full"], "title": m["title"], "url": m["web_url"], "updated": m.get("updated_at") or "", "status": st}


def gh_item(n: dict[str, Any], role: str) -> dict[str, Any]:
    """A GitHub PR or issue (``GH_WORK``'s nodes) in ``forge_line``'s shape."""
    ref = f"{n['repository']['nameWithOwner']}#{n['number']}"
    if "isDraft" in n:
        ci = ((((n.get("commits") or {}).get("nodes") or [{}])[0].get("commit") or {}).get("statusCheckRollup") or {}).get("state")
        st = (
            ["draft"] * n["isDraft"]
            + ["conflicts"] * (n.get("mergeable") == "CONFLICTING")
            + [f"CI {ci.lower()}" if ci else "", (n.get("reviewDecision") or "").lower().replace("_", " ")]
        )
    else:
        st = [", ".join(label["name"] for label in n["labels"]["nodes"]), "has a PR" if n["closedByPullRequestsReferences"]["totalCount"] else "no PR"]
    return {"role": role, "ref": ref, "title": n["title"], "url": n["url"], "updated": n.get("updatedAt") or "", "status": st}


def gh_work(*searches: tuple[str, str], host: Sequence[str] = ()) -> list[dict[str, Any]]:
    """Batch GitHub searches in one request, keeping each role's result limit and search filters. `host`: a self-hosted
    repo's `--hostname` flags."""
    import greenlight  # noqa: PLC0415

    keys = [f"q{i}" for i in range(len(searches))]
    variables = ", ".join(f"${k}: String!" for k in keys)
    fields = " ".join(f"{k}: search(type: ISSUE, first: 50, query: ${k}) {{ ...ForgeItems }}" for k in keys)
    args = [arg for k, (q, _) in zip(keys, searches, strict=True) for arg in ("-f", f"{k}={q} is:open archived:false")]
    data = greenlight.gh("api", *host, "graphql", "-f", f"query=query({variables}) {{ {fields} }} {GH_WORK}", *args)["data"]
    return [gh_item(n, role) for k, (_, role) in zip(keys, searches, strict=True) for n in data[k]["nodes"] if n]


def forge_line(it: dict[str, Any], ws: dict[str, str], now: float) -> str:
    """One line for the chat: what it is, its status, how stale, and the workspace already on it."""
    days = (now - calendar.timegm(time.strptime(it["updated"][:19], "%Y-%m-%dT%H:%M:%S"))) / 86400 if it["updated"] else None
    age = "" if days is None else "updated today" if days < 1 else f"updated {int(days)}d ago"
    return (
        f"- [{it['ref']}]({it['url']}) {it['title'][:90]} · "
        + " · ".join(x for x in it["status"] + [age] if x)
        + (f" · workspace: {ws[it['ref']]}" if it["ref"] in ws else "")
    )


def _forge_in_window(items: list[dict[str, Any]], only: Any = None) -> tuple[list[dict[str, Any]], int]:
    projects = window_scope_projects(only)
    if projects is None:
        return items, 0
    kept = [i for i in items if project_in(re.sub(r"[#!]\d+$", "", i["ref"]), projects[0])]
    return kept, len(items) - len(kept)


def forge(repo: str | None = None, only: Any = None) -> str:
    """Open issues and MRs/PRs with their statuses, for the chat to suggest what to pick up."""
    import greenlight  # noqa: PLC0415

    rows = _last_rows()
    ws = {
        f"{r['project']}{'#' if r['mr'].get('forge', r.get('forge')) == 'github' else '!'}{r['mr']['iid']}": r["name"]
        for r in rows
        if isinstance(r.get("mr"), dict) and r["mr"].get("iid") and isinstance(r.get("project"), str) and isinstance(r.get("name"), str)
    }
    items, errs, me = [], [], greenlight.ME
    if repo:
        forge_of = next(
            (r.get("forge") or (r["mr"].get("forge") if isinstance(r.get("mr"), dict) else None) for r in rows if r.get("project") == repo),
            None,
        )
        try:
            if forge_of != "gitlab":
                items = gh_work((f"repo:{repo} is:pr", "open"), (f"repo:{repo} is:issue", "open"), host=greenlight._gh_host_flags(repo))
        except Exception as e:  # noqa: BLE001
            errs.append(f"github: {str(e)[:120]}")
        if not items and forge_of != "github":
            try:
                pp = f"projects/{greenlight.pid(repo)}"
                items = [gl_item(m, "open") for m in greenlight.gl(f"{pp}/merge_requests?state=opened&per_page=50")] + [
                    gl_item(m, "open") for m in greenlight.gl(f"{pp}/issues?state=opened&per_page=50")
                ]
                errs = []
            except Exception as e:  # noqa: BLE001
                errs.append(f"gitlab: {str(e)[:120]}")
    else:
        for name, fetch in (
            (
                "gitlab",
                lambda: [gl_item(m, "review") for m in greenlight.gl(f"merge_requests?scope=all&state=opened&reviewer_username={me}&per_page=50")]
                + [gl_item(m, "mine") for m in greenlight.gl(f"merge_requests?scope=all&state=opened&author_username={me}&per_page=50")]
                + [gl_item(m, "issue") for m in greenlight.gl("issues?scope=assigned_to_me&state=opened&per_page=50")],
            ),
            (
                "github",
                lambda: gh_work(("is:pr review-requested:@me", "review"), ("is:pr author:@me", "mine"), ("is:issue assignee:@me", "issue")),
            ),
        ):
            try:
                items += fetch()
            except Exception as e:  # noqa: BLE001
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


def _scan_of(wid: str) -> dict[str, Any]:
    """The last scan's row for worktree ``wid``, or {}."""
    return next((r for r in _last_rows() if r.get("id") == wid), {})


def _seed_display_mains(rows: Any, cache: dict[str, Any], remotes: dict[str, str] | None = None) -> None:
    import greenlight  # noqa: PLC0415

    pending: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        project = r.get("project")
        if not isinstance(project, str) or not project or project in cache:
            continue
        if r.get("forge") and isinstance(r.get("path"), str):
            pending.setdefault(project, []).append(r)
        elif "/" in project and not project.startswith(("/", "~")):
            pending.setdefault(project, [])
    for project, candidates in pending.items():
        if greenlight.repo_main(project, remotes=remotes) or not candidates:
            continue
        roots = [r for r in candidates if os.path.lexists(os.path.join(r["path"], ".git"))]
        for row in roots or candidates[:1]:
            greenlight.seed_row_main(row)
            if greenlight.repo_main(project):
                break


def _display_stages(r: dict[str, Any], cache: dict[str, Any]) -> list[dict[str, Any]]:
    import greenlight  # noqa: PLC0415

    if not r.get("forge"):
        return []
    project = r["project"]
    if project not in cache:
        cache[project] = greenlight.lifecycle_doc(project)["stages"]
    return cache[project]


def _listed_worktrees(call: Any, frame: Any) -> list[dict[str, Any]]:
    import dash_rpc.trees as trees_mod  # noqa: PLC0415

    flags = ["--display"] if frame is not None else []
    listing = call("worktree", "ps", "--limit", "10000", *flags)
    if frame is not None:
        if isinstance(listing.get("panes"), list):
            frame.listed_panes = listing["panes"]
        if isinstance(listing.get("pane_states"), dict):
            frame.pane_states = listing["pane_states"]
            trees_mod._LAST_PANE_STATES = (time.monotonic(), listing["pane_states"])
    return listing["worktrees"]


def live_agents(*, frame: Any = None) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    import greenlight  # noqa: PLC0415

    out = {}
    for w in _listed_worktrees(greenlight.orca, frame):
        out[w["worktreeId"]] = (w, greenlight.primary_agent(w.get("agents")))
    return out


class DisplayFrame:
    """Read-only inputs shared for one dashboard refresh. A new frame sees new files."""

    def __init__(self, *, source: DashDataSource | None = None) -> None:
        import ws_state  # noqa: PLC0415

        self._source = source if source is not None else current_source()
        self.cards = ws_state.CardSnapshot()
        self.local_work: dict[str, Any] = {}
        self.checklists: dict[str, Any] = {}
        self.remotes: dict[str, str] = {}
        self.suggestions: dict[str, dict[str, Any]] = {}
        self.previous: dict[str, dict[str, Any]] = {}
        self.bases: dict[str, Any] | None = None
        self.shared: set[str] = set()  # names more than one workspace has
        self.listed_panes: list[dict[str, Any]] | None = None
        self.pane_states: dict[str, dict[str, str]] | None = None

    @cached_property
    def thumbnails(self) -> Any:
        import dashboard_thumbs  # noqa: PLC0415
        import greenlight  # noqa: PLC0415

        return dashboard_thumbs.Thumbnails(greenlight.STATE / "verify")

    @cached_property
    def scan(self) -> dict[str, Any]:
        return resolve("_load_last_json", _load_last_json, source=self._source)(copy_data=False)

    @cached_property
    def has_pages(self) -> bool:
        return os.path.isdir(dash_dir(source=self._source) / "pages")

    @cached_property
    def has_suggestions(self) -> bool:
        return os.path.isdir(dash_dir(source=self._source) / "suggest")

    @cached_property
    def blocks(self) -> Any:
        import blocking  # noqa: PLC0415

        return blocking.cached()

    @cached_property
    def questions(self) -> dict[str, dict[str, bool]]:
        import parking  # noqa: PLC0415

        return parking.open_questions()

    @cached_property
    def stalls(self) -> dict[str, Any]:
        import guardrails  # noqa: PLC0415

        return guardrails.stalls()

    @cached_property
    def parks(self) -> dict[str, dict[str, Any]]:
        import parking  # noqa: PLC0415

        return parking.records()

    @cached_property
    def cleanup_skipped(self) -> dict[str, Any]:
        return _default_read_cleanup_skipped()

    @cached_property
    def auto(self) -> dict[str, Any]:
        return resolve("autorun", autorun, source=self._source)()

    @cached_property
    def tmux(self) -> tuple[list[dict[str, Any]], Any, bool]:
        try:
            ab = importlib.import_module("ade_basement")
            listing = self.listed_panes if self.listed_panes is not None else ab.panes(cmd=True)
            return listing, ab.state, True
        except Exception:
            return [], None, False

    def card(self, row: dict[str, Any], name: str) -> dict[str, Any]:
        import ws_state  # noqa: PLC0415

        return self.cards.load(row["card"]) if row.get("card") else ws_state.blank(name)


def snapshot(
    full: bool = False,
    live: dict[str, Any] | None = None,
    *,
    only_name: str | None = None,
    include_thumbs: bool | None = None,
    frame: DisplayFrame | None = None,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    import fullsend  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    import guardrails  # noqa: PLC0415

    frame = frame or DisplayFrame(source=source)
    try:
        snap = _clone_last_json(frame.scan)
    except FileNotFoundError:  # a new install, its first scan still running: the live workspaces alone
        snap = {"ts": 0, "rows": []}
    live_fn = resolve("live_agents", live_agents, source=source)
    live = live_fn(frame=frame) if live is None else live
    now = time.time() * 1000
    frame.bases = greenlight.base_branches([w for w, _ in live.values()])
    fleet = frame.cards.keyed(live_rows(snap.get("rows"), live, bases=frame.bases))
    frame.shared = {n for n, k in Counter(r["name"] for r in fleet).items() if k > 1}
    rows = fleet if only_name is None else [r for r in fleet if r["name"] == only_name]
    members = fullsend.members()
    wanted = {r["project"] for r in rows if isinstance(r.get("project"), str)}
    _seed_display_mains((r for r in fleet if isinstance(r.get("project"), str) and r["project"] in wanted), frame.checklists, frame.remotes)
    hosts = WorkspaceHosts(live)
    pucks = []
    failed = None
    with_thumbs = bool(full or only_name is not None) if include_thumbs is None else include_thumbs
    for r in rows:
        w, ag = live[r["id"]]
        _normalize_row(r)
        update_agent(r, w, ag, now, full)
        guardrails.mark_stalled(r, frame.stalls, ag)
        card = frame.card(r, r["name"])
        if only_name is not None and len(rows) == 1:
            failed = card.get("failed_approaches")
        pucks.append(_dashboard_puck(r, w, frame, hosts, members, card, include_thumbs=with_thumbs, source=source))
    add_resume_fn = resolve("add_resume", _default_add_resume, source=source)
    resume_agent_fn = resolve("resume_agent", _default_resume_agent, source=source)
    add_resume_fn(pucks, [(r["path"], resume_agent_fn(live[r["id"]][1], live[r["id"]][0])) for r in fleet], frame=frame)
    resolve("add_sessions", add_sessions, source=source)(pucks, [(r["path"], live[r["id"]][1]) for r in rows])
    pucks.sort(key=lambda p: (STATES.index(p["state"]), p["name"]))
    if only_name is not None:
        return {"pucks": pucks, "failed_approaches": failed}
    return _board_snapshot(snap, live, pucks, hosts.machines, source=source)


def _clone_row(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        **raw,
        **({"agent": dict(raw["agent"])} if isinstance(raw.get("agent"), dict) else {}),
        **({"next": dict(raw["next"])} if isinstance(raw.get("next"), dict) else {}),
        **({"mr": dict(raw["mr"])} if isinstance(raw.get("mr"), dict) else {}),
    }


def _quick_row_worktree(
    r: dict[str, Any],
    ws_path: str,
    live_goals: dict[str, Any],
    board_sample: dict[str, tuple[dict[str, Any], dict[str, Any]]] | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    fallback_repo = r.get("repo") or (r.get("project") or "").rsplit("/", 1)[-1]
    if board_sample and r["id"] in board_sample:
        sw, sag = board_sample[r["id"]]
        w = dict(sw)
        if not isinstance(w.get("repo"), str) or not w["repo"]:
            w["repo"] = fallback_repo
        raw_goal = live_goals.get(ws_path)
        if isinstance(raw_goal, str):
            w["comment"] = raw_goal
        return w, sag
    raw_mr = r.get("mr")
    mr: dict[str, Any] = raw_mr if isinstance(raw_mr, dict) else {}
    raw_rebase = r.get("rebase")
    rebase: dict[str, Any] = raw_rebase if isinstance(raw_rebase, dict) else {}
    branch = r.get("branch") or mr.get("source_branch") or rebase.get("branch") or ""
    if isinstance(branch, str) and branch and not branch.startswith("refs/"):
        branch = f"refs/heads/{branch}"
    raw_goal = live_goals.get(ws_path)
    comment = raw_goal if isinstance(raw_goal, str) else (r.get("goal") or "")
    raw_ag = r.get("agent")
    ag_row: dict[str, Any] = raw_ag if isinstance(raw_ag, dict) else {}
    w = {
        "id": r["id"],
        "worktreeId": r["id"],
        "displayName": r["name"],
        "path": ws_path,
        "repo": fallback_repo if isinstance(fallback_repo, str) else "",
        "branch": branch if isinstance(branch, str) else "",
        "comment": comment,
        "lastOutputAt": ag_row.get("read_at") or ag_row.get("out_at"),
    }
    return w, None


def _find_quick_match(
    frame: DisplayFrame,
    name: str,
    path: str | None,
) -> tuple[list[dict[str, Any]], int, str] | None:
    try:
        raw_snap = frame.scan
    except (OSError, ValueError):
        return None
    raw_rows = raw_snap.get("rows") if isinstance(raw_snap, dict) else None
    if not isinstance(raw_rows, list):
        return None
    matches = [r for r in raw_rows if isinstance(r, dict) and r.get("name") == name and isinstance(r.get("id"), str) and r["id"]]
    if not matches:
        return None
    idx = next((i for i, r in enumerate(matches) if r.get("path") == path), None) if path else (0 if len(matches) == 1 else None)
    if idx is None:
        return None
    ws_path = matches[idx].get("path")
    if not isinstance(ws_path, str) or not ws_path or not os.path.exists(ws_path):
        return None
    return matches, idx, ws_path


def quick_puck_snapshot(
    name: str,
    *,
    path: str | None = None,
    source: DashDataSource | None = None,
) -> dict[str, Any] | None:
    """Build a single-workspace puck directly from ``last.json`` + local files without a fleet ``live_agents()`` scan.

    Returns ``None`` when hooks are overridden or the workspace is missing, ambiguous, or deleted on disk so the
    caller falls back to the full ``snapshot(full=True, only_name=name)``.
    """
    import fullsend  # noqa: PLC0415
    import greenlight  # noqa: PLC0415

    custom_live = resolve("live_agents", None, source=source)
    if custom_live is not None and custom_live is not live_agents:
        return None
    frame = DisplayFrame(source=source)
    found = _find_quick_match(frame, name, path)
    if found is None:
        return None
    matches, idx, ws_path = found

    cloned = [_clone_row(m) for m in matches]
    for m in cloned:
        if not isinstance(m.get("card"), str | None):
            m.pop("card", None)
    r = frame.cards.keyed(cloned)[idx]
    _normalize_row(r)
    r.setdefault("goal", "")
    said = r["agent"].get("said")
    if isinstance(said, str) and len(said) > len(r["agent"]["last"]):
        if r["agent"].get("state") == "waiting" or len(said) <= 20000:
            r["agent"]["last"] = said
            r["agent"].pop("last_truncated", None)
        else:
            r["agent"]["last"] = said[-20000:]
            r["agent"]["last_truncated"] = True

    live_goals = _read_cached_json_file(greenlight.STATE / "goals.json") or {}
    scan_mtime = 0.0
    with contextlib.suppress(OSError):
        scan_mtime = (greenlight.STATE / "last.json").stat().st_mtime
    board_sample, _ = _recent_board_agents(scan_mtime)
    w, sag = _quick_row_worktree(r, ws_path, live_goals, board_sample)
    r["repo"] = w["repo"]
    if sag is not None:
        update_agent(r, w, sag, time.time() * 1000, full=True)
    elif w.get("lastOutputAt") is not None:
        r["agent"]["last_output_at"] = w["lastOutputAt"]

    if len(matches) > 1:
        frame.shared = {name}
    project = r.get("project")
    if isinstance(project, str) and project and r.get("forge") and project not in greenlight.REPO_MAIN:
        greenlight.seed_row_main(r)
    hosts = WorkspaceHosts({r["id"]: (w, sag or {})})
    if isinstance(project, str) and project and (main_path := greenlight.repo_main(project)):
        hosts.main_paths[project] = main_path
        if w["repo"]:
            hosts.main_paths[w["repo"]] = main_path
    members = fullsend.members()
    card = frame.card(r, r["name"])
    failed = card.get("failed_approaches") if len(matches) == 1 else None
    puck = _dashboard_puck(r, w, frame, hosts, members, card, include_thumbs=True, source=source)
    return {"pucks": [puck], "failed_approaches": failed}


def _puck_mr(r: dict[str, Any], frame: DisplayFrame, *, include_thumbs: bool = True) -> Any:
    mr = r.get("mr") or {}
    mr_out = mr and {
        k: mr.get(k)
        for k in (
            "iid", "ref", "forge", "web_url", "title", "role", "draft", "author", "state",
            "pipeline", "conflicts", "threads", "approvals", "approvals_required", "mergeable",
            "source_branch", "target_branch", "labels", "milestone", "approved_by",
            "pipeline_url", "threads_total", "sha", "verify", "updated_at", "merged_at",
        )
    }
    if isinstance(mr_out, dict):
        if isinstance(mr_out.get("verify"), dict):
            verify = {k: v for k, v in mr_out["verify"].items() if k not in ("thumbs", "thumbs_hash")}
            mr_out["verify"] = verify
            if include_thumbs:
                thumbs, thumbs_hash = frame.thumbnails.read(r.get("path") or "", verify)
                if thumbs:
                    verify.update(thumbs=thumbs, thumbs_hash=thumbs_hash)
        elif mr_out.get("verify") is not None:
            mr_out["verify"] = None
    return mr_out


def _printed_since_scan(agent: dict[str, Any]) -> bool:
    read, now = agent.get("read_at"), agent.get("last_output_at")
    return agent.get("state") == "none" or bool(read and now and read != now)


def _live_wait(row: dict[str, Any], agent: dict[str, Any]) -> str:
    import greenlight  # noqa: PLC0415

    action, state = (row.get("next") or {}).get("action") or "", agent.get("state")
    scanned = action if (row.get("next") or {}).get("owner") == "me" and action.startswith("agent is waiting") else ""
    asks = greenlight.prompt_text(agent)[:300] if state == "waiting" else ""
    if state == "working" or not (asks or scanned):
        return ""
    if asks:
        return scanned if scanned.endswith(": " + asks) else greenlight.waiting_action(agent)
    if not _printed_since_scan(agent):
        return scanned
    note = greenlight.DIVERGED_NOTE if scanned.endswith(greenlight.DIVERGED_NOTE) else ""
    return greenlight.waiting_action(agent) + note if state == "waiting" else ""


def _full_send_status(row: dict[str, Any], card: dict[str, Any], agent: dict[str, Any]) -> str:
    import fullsend  # noqa: PLC0415

    mr = row.get("mr") or {}
    wait = _live_wait(row, agent)
    if rebase := row.get("rebase"):
        files = [str(f) for f in rf] if isinstance(rf := rebase.get("files"), list) else []
        prefix = "Rebasing" if agent.get("state") == "working" else "Rebase interrupted"
        if wait:
            return f"Decision required · {wait} · {prefix} · {', '.join(files)}"
        if rebase.get("question") and agent.get("state") != "working" and not _printed_since_scan(agent):
            return f"Decision required · {rebase['question']} · {prefix} · {', '.join(files)}"
        risks = [s for s in card.get("open_risks") or [] if isinstance(s, str)]
        if agent.get("last"):
            risks.append(agent["last"][-500:])
        detail = " · ".join([", ".join(files), *risks[-2:]])
        return f"{prefix} · {len(files)} unresolved file{'s' * (len(files) != 1)} · {detail}".rstrip(" ·")
    if wait:
        return "Decision required · " + wait
    hold = card.get("rereview_hold") or {}
    mr_sha = mr["sha"] if isinstance(mr.get("sha"), str) else ""
    if hold.get("sha") and mr_sha and hold["sha"] == mr_sha and hold.get("target") == mr.get("target_branch"):
        detail = hold.get("summary") or next(
            (
                e.get("detail")
                for e in card.get("activity") or []
                if e.get("kind") == "rereview"
                and e.get("ok") is False
                and e.get("sha") == mr_sha[:12]
                and e.get("target") == hold.get("target")
            ),
            "",
        )
        return "Audit blocked · " + (detail or "Review the audit and choose whether to retry")
    queue = card.get("gui_queue") or {}
    if time.time() - queue.get("ts", 0) < 20 and queue.get("generation") == fullsend.generation(row):
        return f"Waiting for test Mac · Position {queue['position']}"
    gui = card.get("gui_wait") or {}
    if gui.get("sha") == mr.get("sha") and time.time() - gui.get("ts", 0) < 300:
        return "Waiting for test Mac · GUI slot busy"
    note = card.get("full_send_wait") or {}
    if note.get("generation") and note["generation"] != fullsend.generation(row):
        return ""
    if note.get("sha") == mr.get("sha") and note.get("step") == row["next"]["step"] and (agent.get("state") != "working" or row.get("_watchdog")):
        return note.get("why", "")
    return ""


def _parked(r: dict[str, Any], w: dict[str, Any], frame: DisplayFrame, card: dict[str, Any]) -> tuple[bool, bool]:
    """(parked by hand, parked by greenlight). One that needs you is on the floor, unless that's what you parked it with (parking.py)."""
    import parking  # noqa: PLC0415

    if parked_by_hand(w, r):
        return not parking.new_need(parking.needs(r, frame.blocks, card, frame.questions), frame.parks.get(r["id"])), False
    if (r.get("local") or {}).get("state") == "archived":
        return False, True
    return False, auto_parked(r, card) and not parking.needs(r, frame.blocks, card, frame.questions)


def _puck_waiting_on(r: dict[str, Any], full_send_status: str = "") -> dict[str, Any] | None:
    """Structured `waiting_on` metadata for Runway: sibling deferral takes priority over scan `next.waiting_on`."""
    from orch.planner import waiting_on_sibling  # noqa: PLC0415

    if sib := waiting_on_sibling(full_send_status) or waiting_on_sibling(r.get("_deferred")):
        return sib
    nxt = r.get("next") or {}
    if nxt.get("owner") not in ("dependency", "parked"):
        return None
    w = nxt.get("waiting_on")
    return dict(w) if isinstance(w, dict) and w.get("kind") else None


def _dashboard_puck(
    r: dict[str, Any],
    w: dict[str, Any],
    frame: DisplayFrame,
    hosts: Any,
    members: Any,
    card: dict[str, Any],
    *,
    include_thumbs: bool = False,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    import conflict_radar  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    import lifestage  # noqa: PLC0415
    import placement  # noqa: PLC0415
    import ws_state  # noqa: PLC0415
    import yolo  # noqa: PLC0415

    blk = frame.blocks
    state, why = state_of(r, blk)
    stages = _display_stages(r, frame.checklists)
    prog, steps, idx = resolve("progress", progress, source=source)(r, stages)
    membership = _full_send_fields(r, members, card)
    deciding = bool(membership["full_send"]) and yolo.deciding(r, parked=parked_by_hand(w, r))
    if deciding:
        state, why = "queued", "Chief is deciding"  # not yours: the watch, the menu bar and the board all go by the state
    if membership["full_send"]:
        membership["full_send_status"] = "Chief is deciding" if deciding else _full_send_status(r, card, r["agent"])
    step_meta = {
        s["key"]: {k: s[k] for k in ("req", "done", "run", "owner", "phase") if s.get(k)}
        for s in stages
        if s["key"] not in greenlight.BUILTIN
    }
    page_id = f"{r['name']}@{ws_state.digest(r['path'])}" if r["name"] in frame.shared else r["name"]  # two repos' workspaces of one name: a layout each
    page_data = resolve("cached_page", cached_page, source=source)(page_id) if frame.has_pages else {}
    by_hand, auto = _parked(r, w, frame, card)
    import asks as _asks  # noqa: PLC0415
    pr_state = _asks.pr_state(r)
    waiting_on = _puck_waiting_on(r, str(membership.get("full_send_status") or ""))
    puck: dict[str, Any] = {
        "name": r["name"],
        "path": r["path"],
        **({"page_id": page_id} if page_id != r["name"] else {}),
        "project": r["project"],
        "repo": r["repo"],
        "goal": r["goal"],
        "goal_live": w.get("comment") or "",
        "state": state,
        "why": why,
        "progress": prog,
        "steps": steps,
        "step_index": idx,
        "step": r["next"]["step"],
        **({"pr_state": pr_state} if pr_state else {}),
        **({"step_meta": step_meta} if step_meta else {}),
        "owner": r["next"]["owner"],
        "hidden": by_hand or auto,
        **({"auto_parked": True} if auto else {}),
        **({"waiting_on": waiting_on} if waiting_on else {}),
        "action": r["next"].get("action", ""),
        "changed": r.get("changed"),
        "agent": {k: v for k, v in r["agent"].items() if k != "said"},  # `last` has it when it matters; twice is twice the stream
        "mr": _puck_mr(r, frame, include_thumbs=include_thumbs),
        **({"forge": r["forge"]} if r.get("forge") else {}),
        "branch": (w.get("branch") or (r.get("rebase") or {}).get("branch") or "").removeprefix("refs/heads/"),
        "host": placement.host_of(w, hosts.machines),
        "away": hosts.misplaced(r, w),
        "steward": bool(card.get("steward")),
        **membership,
        **({"deciding": True} if deciding else {}),
        **({"stack": r["stack"]} if r.get("stack") else {}),
        **({"overlaps": r["overlaps"], "overlap_counts": conflict_radar.counts(r["overlaps"])} if isinstance(r.get("overlaps"), list) and r["overlaps"] else {}),
        **({"steward_drift": card["steward_drift"]} if card.get("steward_drift") else {}),
        "activity": ws_state.activity_of(card, limit=ws_state.CAPS["activity"] if membership["full_send"] else 25),
        **({"nativeHost": False} if w.get("hostId") not in (None, "", "local") else {}),
        "puck": page_data.get("layout", {}).get("puck"),
        "blocking": (block_of(r, blk) or {}).get("reason"),
        "life": live_stage(r, life if isinstance(life := r.get("life"), dict) and "pile" in life and "by" in life else lifestage.place(r), blk),
    }
    cleanup_skip_fn = resolve("_cleanup_skip_for", _default_cleanup_skip_for, source=source)
    if (cs := cleanup_skip_fn(r["path"], frame.cleanup_skipped)) and (
        state == "done" or (r.get("mr") or {}).get("state") in ("merged", "closed")
    ):
        puck["cleanup_skip"] = cs
    att = ws_state.stage_attempts(card, r, check_local=True, local_cache=frame.local_work, live_agents=w.get("agents"))
    if att:
        puck["attempts"] = att
    puck["moves"] = resolve("moves", moves, source=source)(r, blk, card=card, attempts=att, autorun_config=frame.auto)
    key, parts, puck["sig"] = page_sigs(puck, source=source)
    puck["built"] = page_change(page_data, key, parts, whole=puck["sig"])[0] == "hit"
    puck["advice"] = advice(r, attempts=att)
    puck.update(suggestion_fields(r["name"], r, att, puck["advice"], blk, puck["sig"], frame=frame, source=source))
    return puck


def _board_snapshot(
    snap: dict[str, Any],
    live: dict[str, Any],
    pucks: list[dict[str, Any]],
    ms: Any,
    *,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    import greenlight  # noqa: PLC0415
    import placement  # noqa: PLC0415

    have = {p["path"] for p in pucks}
    trees_list = sorted(
        (
            {
                "name": w["displayName"],
                "path": w["path"],
                "project": w.get("repo") or "",
                "main": bool(w.get("isMainWorktree")),
                "branch": (w.get("branch") or "").removeprefix("refs/heads/"),
                "agent": (ag or {}).get("state") or "none",
                "host": placement.host_of(w, ms),
                **({"nativeHost": False} if w.get("hostId") not in (None, "", "local") else {}),
            }
            for w, ag in live.values()
            if w["path"] not in have and not w.get("isArchived") and not hidden_tree(w)
        ),
        key=lambda x: (not x["main"], x["project"], x["name"]),
    )
    scanned_ts = _valid_scan_ts(snap.get("ts")) or 0
    hm = resolve("host_metrics_now", host_metrics_now, source=source)()
    ug = resolve("usage_now", usage_now, source=source)(since=snap.get("started") or scanned_ts)
    cap = _max_concurrent_agents()
    merged = greenlight.merged_rows()
    return {
        "ts": int(time.time()),
        "scanned": scanned_ts,
        "scan_started": snap.get("started"),
        "pucks": pucks,
        "trees": trees_list,
        **({"merged": merged} if merged else {}),
        "usage": ug,
        **({"hostMetrics": hm} if hm else {}),
        "full_send": _full_send_conf(),
        **({"max_concurrent_agents": cap} if cap is not None else {}),
        **({"scan_error": err} if (err := resolve("scan_error", scan_error, source=source)(scanned_ts, snap.get("started"))) else {}),
    }


def scan_error(scanned: Any, scan_started: Any = None) -> dict[str, Any] | None:
    """``greenlight.py``'s note on why its last scan died, when it's newer than the snapshot we have."""
    import greenlight  # noqa: PLC0415

    try:
        e = json.loads((greenlight.STATE / "scan_error.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(e, dict) or not isinstance(e.get("ts"), int) or isinstance(e.get("ts"), bool):
        return None
    ts, st = e["ts"], e.get("started")
    if (
        isinstance(st, int | float)
        and not isinstance(st, bool)
        and isinstance(scan_started, int | float)
        and not isinstance(scan_started, bool)
    ):
        if st < scan_started or (st == scan_started and ts <= (scanned or 0)):
            return None
    elif ts <= (scanned or 0):
        return None
    return {k: str(e.get(k) or "") for k in ("msg", "fix")} | {"ts": ts}


_last_usage: list[Any] = []  # a failed read shows these, so the meters and their open popover stay


def usage_now(since: Any = 0, *, source: DashDataSource | None = None) -> list[Any]:
    import usage  # noqa: PLC0415

    global _last_usage
    try:
        with usage.nonblocking():
            _last_usage = usage.current(since=since if isinstance(since, int | float) else 0)
        return _last_usage
    except Exception as e:
        resolve("oops", oops, source=source)(["usage"], e)
        return _last_usage


def host_metrics_now(*, source: DashDataSource | None = None) -> dict[str, Any] | None:
    import host_metrics  # noqa: PLC0415

    try:
        return host_metrics.collect()
    except Exception as e:
        resolve("oops", oops, source=source)(["host_metrics"], e)
        return None


def scan_facts(*, source: DashDataSource | None = None) -> dict[str, Any]:
    load_fn = resolve("_load_last_json", _load_last_json, source=source)
    try:
        last = load_fn(copy_data=False)
        scanned, started = int(last.get("ts") or 0), last.get("started")
    except (OSError, ValueError, AttributeError, TypeError):
        scanned, started = 0, None
    err = resolve("scan_error", scan_error, source=source)(scanned, started)
    return {"ts": int(time.time()), "scanned": scanned, **({"scan_error": err} if err else {})}
