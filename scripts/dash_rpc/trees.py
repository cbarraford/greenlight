"""Worktree listing, sidebar state, merge/ready/signoff, diff, preview, and feedback RPCs."""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import importlib
import json
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import phone_origin
from agent_sessions import add_sessions, agent_sessions, created, harness_bin
from dash_rpc.source import (
    DashDataSource,
    _clone_last_json,
    _is_keyable_row,
    _last_rows,
    _scanned_row_for,
    bind_source,
    resolve,
)

_UPSTREAM_SHA_CACHE: dict[str, tuple[str, tuple[Path, ...], tuple[Any, ...], str]] = {}
_GIT_ENV_NOCACHE = ("GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT")
_GIT_SYS_CFG_CACHE: dict[tuple[str, str | None, str | None], tuple[Path, ...]] = {}
_INCLUDE_SECTION_RE = re.compile(r"(?i)\[\s*include(?:if)?\b")
_LAST_PANE_STATES: tuple[float, dict[str, dict[str, str]]] | None = None
CFG = ".greenlight.json"
BRANCH_RE = re.compile(r"\w[\w./-]{0,99}")
DIFF_CAP = 300_000
FEEDBACK_MAX = 8000
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?")


def _default_moves(*args: Any, **kwargs: Any) -> Any:
    from prompt_store import moves  # noqa: PLC0415

    return moves(*args, **kwargs)


def _default_workspace_chain(*args: Any, **kwargs: Any) -> Any:
    from prompt_store import workspace_chain  # noqa: PLC0415

    return workspace_chain(*args, **kwargs)


def _default_preflight(*args: Any, **kwargs: Any) -> Any:
    from dash_rpc.admin import preflight  # noqa: PLC0415

    return preflight(*args, **kwargs)


def _default_repo_hosts(*args: Any, **kwargs: Any) -> Any:
    from dash_rpc.admin import repo_hosts  # noqa: PLC0415

    return repo_hosts(*args, **kwargs)


def _default_display_frame(*, source: DashDataSource | None = None) -> Any:
    from dash_rpc.snapshot import DisplayFrame  # noqa: PLC0415

    return DisplayFrame(source=source)


def _default_live_agents() -> dict[str, Any]:
    from dash_rpc.snapshot import live_agents  # noqa: PLC0415

    return live_agents()


def _default_listed_worktrees(call: Any, frame: Any = None) -> list[dict[str, Any]]:
    from dash_rpc.snapshot import _listed_worktrees  # noqa: PLC0415

    return _listed_worktrees(call, frame)


def _default_seed_display_mains(rows: Any, checklists: Any, remotes: Any) -> None:
    from dash_rpc.snapshot import _seed_display_mains  # noqa: PLC0415

    _seed_display_mains(rows, checklists, remotes)


def _default_display_stages(row: Any, checklists: Any) -> Any:
    from dash_rpc.snapshot import _display_stages  # noqa: PLC0415

    return _display_stages(row, checklists)


def _default_usage_now() -> Any:
    import usage  # noqa: PLC0415
    from dash_rpc.snapshot import usage_now  # noqa: PLC0415

    with usage.nonblocking():
        return usage_now()


def _default_host_metrics_now() -> Any:
    from dash_rpc.snapshot import host_metrics_now  # noqa: PLC0415

    return host_metrics_now()


def _default_scan_facts() -> dict[str, Any]:
    from dash_rpc.snapshot import scan_facts  # noqa: PLC0415

    return scan_facts()


def _default_run(*args: Any, **kwargs: Any) -> dict[str, Any]:
    from dash_rpc.run_ops import run  # noqa: PLC0415

    return run(*args, **kwargs)


def _live_goal_guard(path: str, r: dict[str, Any], push: bool = False) -> str | None:
    """Re-read the live goal before an automatic merge or push. Return an error if held, parked or changed."""
    import ade_common  # noqa: PLC0415
    import greenlight  # noqa: PLC0415

    live_goals = ade_common.goals()
    live_goal = (live_goals.get(path) or "").strip() if isinstance(live_goals, dict) else ""
    scanned_comment = ((r.get("comment") if "comment" in r else r.get("goal")) or "").strip()
    if live_goal:
        ws = {**r, "goal": live_goal, "comment": live_goal}
        stop = greenlight.publish_stop(ws, r.get("mr") or {}) if push else any(
            rx.search(live_goal) for rx in (greenlight.HOLD_RE, greenlight.PARKED_RE, greenlight.AUTOMATION_RE)
        )
        if stop:
            return "workspace goal is held or parked"
        ws.pop("_intents", None)
        live_intents = greenlight.intents(ws, r.get("mr") or {})
        if live_intents.get("is_held") or live_intents.get("is_parked"):
            return "workspace goal is held or parked"
    if live_goal != scanned_comment and (live_goal or (not r.get("_goal_backfill") and scanned_comment and ade_common.GOALS.exists())):
        return "workspace goal changed since scan"
    return None


def _unpushed_ahead_of_mr(path: str, sha: str | None) -> bool:
    """True when ``path`` has local commits not in ``sha`` or any remote ref."""
    if not path or not sha or not os.path.isdir(path):
        return False
    try:
        p = subprocess.run(
            ["git", "-C", path, "rev-list", "-1", "HEAD", "--not", sha, "--not", "--remotes"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return p.returncode == 0 and bool(p.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        return False


def _read_cleanup_skipped() -> dict[str, Any]:
    """Read cleanup.py's persisted skipped-workspace reasons, or {} when absent/unreadable."""
    import greenlight  # noqa: PLC0415

    try:
        raw = json.loads((greenlight.STATE / "cleanup_skipped.json").read_text())
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _cleanup_skip_for(path: str | None, skipped: dict[str, Any] | None) -> dict[str, Any] | None:
    """Sanitized ``cleanup_skip`` payload for one workspace path, or None."""
    if not path or not skipped:
        return None
    entry = skipped.get(os.path.normpath(path))
    if not isinstance(entry, dict) or not isinstance(entry.get("reason"), str) or not entry["reason"]:
        return None
    out: dict[str, Any] = {"code": str(entry.get("code") or "other"), "reason": entry["reason"]}
    if isinstance(entry.get("commits"), list):
        commits = [str(c) for c in entry["commits"] if isinstance(c, str) and c][:10]
        if commits:
            out["commits"] = commits
    if isinstance(entry.get("dirty"), int) and entry["dirty"] > 0:
        out["dirty"] = entry["dirty"]
    if isinstance(entry.get("ts"), int):
        out["ts"] = entry["ts"]
    return out


def _validate_auto_merge(
    path: str,
    r: dict[str, Any],
    *,
    source: DashDataSource | None = None,
) -> str | None:
    goal_guard = resolve("_live_goal_guard", _live_goal_guard, source=source)
    if goal_err := goal_guard(path, r):
        return goal_err
    if (r.get("agent") or {}).get("state") == "working":
        return "an agent is actively working in this workspace; wait for it to finish before merging"
    unpushed_fn = resolve("_unpushed_ahead_of_mr", _unpushed_ahead_of_mr, source=source)
    if unpushed_fn(path, r["mr"].get("sha")):
        return "workspace has unpushed local commits ahead of the MR head; push or discard them before merging"
    return None


def _build_merge_cmd(path: str, r: dict[str, Any], automatic: bool) -> tuple[list[str] | None, str | None]:
    import audit  # noqa: PLC0415
    from dashboard_rows import valid_cmd  # noqa: PLC0415

    cmd = (r.get("next") or {}).get("cmd")
    if not valid_cmd(cmd):
        return None, "merge command unavailable"
    manual = cmd[9:] if cmd[2:3] == ["checked-merge"] else cmd
    if not valid_cmd(manual):
        return None, "merge command unavailable"
    if automatic:
        mr = r["mr"]
        if not all((r.get("project"), r.get("forge"), mr.get("iid"), mr.get("target_branch"))):
            return None, "automatic merge needs a scoped PR"
        v = audit.cached(path, mr["sha"], audit.ident(r, mr))
        if (
            not audit.fresh(v)
            or not v.get("ok")
            or not v.get("target_oid")
            or not audit.same_target(v, r["project"], mr["iid"], r["forge"], mr["sha"], mr["target_branch"])
        ):
            return None, "the semantic merge audit is no longer current"
        return [
            sys.executable,
            str(audit.HERE / "audit.py"),
            "checked-merge",
            r["forge"],
            r["project"],
            str(mr["iid"]),
            mr["target_branch"],
            mr["sha"],
            v["target_oid"],
            *manual,
        ], None
    pin = "--match-head-commit" if manual[0] == "gh" else "--sha"
    return (manual if manual[-2:] == [pin, r["mr"]["sha"]] else manual + [pin, r["mr"]["sha"]]), None


def _record_merged_snapshot(r: dict[str, Any], mr_identity: tuple[Any, ...]) -> None:
    import greenlight  # noqa: PLC0415
    import lifestage  # noqa: PLC0415
    import ws_state  # noqa: PLC0415

    post = greenlight.post_merge(r["project"])
    r["mr"]["state"], r["next"] = (
        "merged",
        {"step": post[0], "owner": "me", "action": f"merged from Greenlight; next: {post[0].replace('_', ' ')}"}
        if post
        else {"step": "done", "owner": "done", "action": "merged from Greenlight"},
    )
    r["life"] = lifestage.place(r)
    with ws_state.lock():
        snap = json.loads((greenlight.STATE / "last.json").read_text())
        current_clock = greenlight.scan_clock_id()
        if snap.get("scan_clock_id") != current_clock:
            snap["dashboard_base_started_ns"] = 0
        else:
            snap.setdefault("dashboard_base_started_ns", snap.get("scan_started_ns", 0))
        patch = {
            "request": True,
            "forge": mr_identity[1],
            "project": mr_identity[2],
            "iid": mr_identity[3],
            "sha": mr_identity[4],
            "row": {"next": r["next"]},
        }
        snap["dashboard_merges"] = (snap.get("dashboard_merges") or []) + [patch]
        patched = [pt["row"] for pt in snap.get("row_patches") or [] if isinstance(pt, dict) and isinstance(pt.get("row"), dict)]
        raw_rows = snap.get("rows")
        snap_rows = [row for row in raw_rows if isinstance(row, dict)] if isinstance(raw_rows, list) else []
        for peer in snap_rows + patched:
            pmr = peer.get("mr")
            if not isinstance(pmr, dict):
                continue
            if (peer.get("forge"), peer.get("project"), pmr.get("iid")) != mr_identity[1:4] or pmr.get("state") == "merged":
                continue
            peer["mr"] = pmr | {"state": "merged"}
            peer["next"] = r["next"].copy()
            peer["life"] = lifestage.place(peer)
        if snap.get("scan_id"):
            snap["scan_id"] = uuid.uuid4().hex
            snap["scan_started_ns"] = time.monotonic_ns()
            snap["scan_clock_id"] = current_clock
            for row in snap_rows:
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


def _validate_expected_merge(r: dict[str, Any], m: dict[str, Any], expected: dict[str, Any]) -> str | None:
    """Reject a confirmed merge when the workspace's eligible MR target drifted since it was armed. The head is never optional."""
    mr = r.get("mr") or {}
    checks = (
        ("project", r.get("project") or "", "project"),
        ("forge", r.get("forge") or mr.get("forge") or "", "forge"),
        ("ref", mr.get("ref") or "", "MR"),
        ("iid", mr.get("iid"), "MR"),
        ("sha", mr.get("sha") or "", "head"),
        ("target", m.get("target") or mr.get("target_branch") or "", "target branch"),
        ("how", m.get("how") or "", "merge action"),
    )
    for key, current, label in checks:
        want = expected.get(key)
        if want is None and key != "sha":
            continue
        if type(want) is not type(current) or want != current:
            now, was = (str(v)[:12] if v and key == "sha" else v or "unknown" for v in (current, want))
            return f"merge target changed: {label} is now {now}, not {was}"
    return None


def _last_row_at(path: str) -> dict[str, Any]:
    from dashboard_rows import _normalize_row  # noqa: PLC0415

    row = {r["path"]: r for r in _last_rows() if isinstance(r.get("path"), str)}.get(path)
    return _normalize_row(dict(row)) if isinstance(row, dict) else {}


def tree_merge(
    path: str,
    automatic: bool = False,
    *,
    expected: dict[str, Any] | None = None,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    """The card's Merge: greenlight's own merge cmd for this workspace's MR, pinned to the head greenlight saw."""
    import audit  # noqa: PLC0415
    import greenlight  # noqa: PLC0415

    if phone_origin.here():
        return {"error": phone_origin.WHY}
    r = _last_row_at(path)
    moves_fn = resolve("moves", _default_moves, source=source)
    m = next((x for x in moves_fn(r) if x["kind"] == "merge"), None) if r and not r.get("_mr_inconclusive") else None
    if not m or not r["mr"].get("sha") or automatic and not m.get("auto"):
        return {"error": "greenlight doesn't say this can merge now"}
    if expected is not None and (drift := _validate_expected_merge(r, m, expected)):
        return {"error": drift}
    if automatic and (err := _validate_auto_merge(path, r, source=source)):
        return {"error": err}
    mr_identity = (r.get("id"), r.get("forge"), r.get("project"), r["mr"].get("iid"), r["mr"].get("sha"))
    if drift_err := audit.check_merge_drift(
        r.get("forge"), r.get("project"), r["mr"].get("iid"), r["mr"].get("target_branch") or "", r["mr"].get("sha") or ""
    ):
        return {"error": drift_err}
    guarded, cmd_err = _build_merge_cmd(path, r, automatic)
    if cmd_err or guarded is None:
        return {"error": cmd_err or "merge command unavailable"}
    greenlight.run(guarded, timeout=90)
    with contextlib.suppress(Exception):
        import orchestrate  # noqa: PLC0415

        orchestrate._stop_merged_agents([r | {"_merged_now": True}], force_attached=True)
    _record_merged_snapshot(r, mr_identity)
    return {"ok": True, "ref": r["mr"].get("ref"), "sha": mr_identity[4], "target": r["mr"].get("target_branch"), "how": m["how"]}


def tree_ready(path: str, *, source: DashDataSource | None = None) -> dict[str, Any]:
    """The card's Mark ready: greenlight's own ready cmd for this workspace's draft."""
    import greenlight  # noqa: PLC0415

    from dashboard_rows import valid_cmd  # noqa: PLC0415

    r = _last_row_at(path)
    moves_fn = resolve("moves", _default_moves, source=source)
    cmd = (r.get("next") or {}).get("cmd")
    if not r or r.get("_mr_inconclusive") or not valid_cmd(cmd) or not any(x["kind"] == "ready" for x in moves_fn(r)):
        return {"op": "ready", "path": path, "error": "greenlight doesn't say this is waiting to come out of draft"}
    greenlight.run(cmd, timeout=90)
    return {"op": "ready", "path": path, "ok": True, "ref": r["mr"].get("ref"), "sha": r["mr"].get("sha")}


def tree_signoff(path: str, *, source: DashDataSource | None = None) -> dict[str, Any]:
    """The card's Sign-off / Deploy button: runs the step's ``Run:`` command, then signs off."""
    import greenlight  # noqa: PLC0415

    if phone_origin.here():
        return {"error": phone_origin.WHY}

    r = _last_row_at(path)
    moves_fn = resolve("moves", _default_moves, source=source)
    m = next((x for x in moves_fn(r) if x["kind"] == "signoff"), None) if r and not r.get("_mr_inconclusive") else None
    base = {
        "op": "signoff",
        "path": path,
        "ref": (r.get("mr") or {}).get("ref") or r.get("name"),
        "sha": (r.get("mr") or {}).get("sha"),
        "step": m and m["step"],
    }
    from dashboard_rows import valid_cmd  # noqa: PLC0415

    cmd = (r.get("next") or {}).get("cmd")
    if not m or not valid_cmd(cmd):
        return {**base, "error": "greenlight doesn't say a sign-off step waits on you"}
    if m["run"]:
        if not os.path.isdir(path):
            return {**base, "error": "worktree folder does not exist"}
        try:
            p = subprocess.run(["bash", "-lc", m["run"]], cwd=path, capture_output=True, text=True, errors="replace", timeout=600)
        except subprocess.TimeoutExpired:
            return {**base, "error": f"`{m['run']}` ran past 10 minutes"}
        if p.returncode:
            return {**base, "error": f"`{m['run']}` exited {p.returncode}: " + (p.stderr or p.stdout).strip()[-600:]}
    greenlight.run(cmd, timeout=30)
    return {**base, "ok": True, "ran": m["run"]}


def _native_worktrees(failed: list[str] | None = None, *, frame: Any = None) -> list[dict[str, Any]]:
    """The native backend's worktree listing, [] when it raises ("native" appended to ``failed``)."""
    import ade  # noqa: PLC0415

    try:
        return _default_listed_worktrees(ade.get("native").call, frame)
    except Exception:
        if failed is not None:
            failed.append("native")
        return []


def _git_dirs(ws_path: str) -> tuple[Path, Path] | None:
    gp = Path(ws_path) / ".git"
    try:
        mode = os.stat(gp).st_mode
        if stat.S_ISREG(mode):
            line = gp.read_text(errors="replace").strip()
            if not line.startswith("gitdir:"):
                return None
            gd = Path(line.split(":", 1)[1].strip())
            gp = gd if gd.is_absolute() else (Path(ws_path) / gd)
            if not gp.is_dir():
                return None
        elif not stat.S_ISDIR(mode):
            return None
        common = gp
        commondir = gp / "commondir"
        if commondir.is_file():
            cd_str = commondir.read_text(errors="replace").strip()
            if cd_str:
                cd = Path(cd_str)
                common = cd if cd.is_absolute() else (gp / cd)
        return gp, common
    except OSError:
        return None


def _git_system_config_paths(ws_path: str) -> tuple[Path, ...]:
    if os.environ.get("GIT_CONFIG_NOSYSTEM", "").strip().lower() in ("1", "true", "yes", "on"):
        return ()
    if "GIT_CONFIG_SYSTEM" in os.environ:
        val = os.environ["GIT_CONFIG_SYSTEM"]
        if not val:
            return ()
        p = Path(val)
        return (p if p.is_absolute() else (Path(ws_path) / p),)
    import shutil  # noqa: PLC0415

    git_bin = shutil.which("git") or "git"
    ckey = (git_bin, os.environ.get("GIT_CONFIG_SYSTEM"), os.environ.get("GIT_CONFIG_NOSYSTEM"))
    if (cached := _GIT_SYS_CFG_CACHE.get(ckey)) is not None:
        return cached
    try:
        h = subprocess.run(
            [git_bin, "var", "GIT_CONFIG_SYSTEM"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return (Path("/etc/gitconfig"),)
    res: tuple[Path, ...] | None = None
    if h.returncode == 0:
        lines = [ln.strip() for ln in h.stdout.splitlines() if ln.strip()]
        if lines and all(os.path.isabs(ln) for ln in lines):
            res = tuple(Path(ln) for ln in dict.fromkeys(lines))
    elif h.returncode == 129:  # git < 2.42 lacks `git var GIT_CONFIG_SYSTEM`; cache fallback to avoid per-hit spawns
        res = (Path("/etc/gitconfig"),)
    elif h.returncode == 1 and os.environ.get("GIT_CONFIG_NOSYSTEM"):
        res = ()
    if res is not None:
        if len(_GIT_SYS_CFG_CACHE) >= 32:
            _GIT_SYS_CFG_CACHE.clear()
        _GIT_SYS_CFG_CACHE[ckey] = res
        return res
    return (Path("/etc/gitconfig"),)


def _git_config_paths(ws_path: str) -> tuple[Path, ...]:
    paths: list[Path] = []
    if "GIT_CONFIG_GLOBAL" in os.environ:
        if val := os.environ["GIT_CONFIG_GLOBAL"]:
            p = Path(val)
            paths.append(p if p.is_absolute() else (Path(ws_path) / p))
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        paths.append((Path(xdg) if xdg else Path.home() / ".config") / "git" / "config")
        paths.append(Path.home() / ".gitconfig")
    paths.extend(_git_system_config_paths(ws_path))
    return tuple(paths)


def _stat_stamp_path(p: Path, *, allow_devnull: bool = False) -> tuple[Any, ...] | None:
    if allow_devnull and str(p) == os.devnull:
        return (str(p), "devnull")
    try:
        st = p.stat()
    except (FileNotFoundError, NotADirectoryError):
        return (str(p), None)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return (str(p), st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def _stat_paths(paths: tuple[Path, ...], *, allow_devnull: bool = False) -> tuple[Any, ...] | None:
    parts: list[Any] = []
    for p in paths:
        token = _stat_stamp_path(p, allow_devnull=allow_devnull)
        if token is None:
            return None
        parts.append(token)
    return tuple(parts)


def _git_refs_stamp(
    ws_path: str,
    symref: str = "",
    dirs: tuple[Path, Path] | None = None,
    extra_paths: tuple[Path, ...] = (),
) -> tuple[Any, ...]:
    if any(k in os.environ for k in _GIT_ENV_NOCACHE):
        return ()
    resolved = dirs if dirs is not None else _git_dirs(ws_path)
    if resolved is None:
        return ()
    gp, common = resolved
    if (common / "reftable").exists():
        return ()
    head_tok = _stat_stamp_path(gp / "HEAD")
    if head_tok is None or head_tok[1] is None:
        return ()
    repo_part = _stat_paths((common / "config", gp / "config.worktree", common / "packed-refs"))
    cfg_part = _stat_paths(_git_config_paths(ws_path), allow_devnull=True)
    extra_part = _stat_paths(extra_paths, allow_devnull=True)  # precedes symref for pre_stamp prefix check
    sym_part = _stat_paths((common / symref,)) if symref else ()  # must stay last
    if repo_part is None or cfg_part is None or extra_part is None or sym_part is None:
        return ()
    return (head_tok, *repo_part, *cfg_part, *extra_part, *sym_part)


def _config_has_includes(ws_path: str, dirs: tuple[Path, Path]) -> bool:
    gp, common = dirs
    for p in (common / "config", gp / "config.worktree", *_git_config_paths(ws_path)):
        if str(p) == os.devnull:
            continue
        try:
            st = p.stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return True
        if not stat.S_ISREG(st.st_mode) or st.st_size > 262_144:
            return True
        try:
            if _INCLUDE_SECTION_RE.search(p.read_text(encoding="utf-8", errors="replace")):
                return True
        except OSError:
            return True
    return False


_UPSTREAM_CACHE_MISS = object()


def _cached_upstream_sha(ws_path: str, dirs: tuple[Path, Path] | None = None) -> Any:
    if (hit := _UPSTREAM_SHA_CACHE.get(ws_path)) is not None:
        symref, extra_paths, prev_stamp, prev_sha = hit
        if prev_stamp and _git_refs_stamp(ws_path, symref, dirs=dirs, extra_paths=extra_paths) == prev_stamp:
            return prev_sha or None
    return _UPSTREAM_CACHE_MISS


def _cache_upstream_sha(
    ws_path: str,
    symref: str,
    sha: str | None,
    dirs: tuple[Path, Path] | None = None,
    pre_stamp: tuple[Any, ...] | None = None,
    extra_paths: tuple[Path, ...] = (),
) -> None:
    if symref and not sha:
        _UPSTREAM_SHA_CACHE.pop(ws_path, None)
        return
    stamp = _git_refs_stamp(ws_path, symref, dirs=dirs, extra_paths=extra_paths)
    if stamp and (pre_stamp is None or (bool(pre_stamp) and stamp[:len(pre_stamp)] == pre_stamp)):
        if len(_UPSTREAM_SHA_CACHE) >= 256:
            _UPSTREAM_SHA_CACHE.clear()
        _UPSTREAM_SHA_CACHE[ws_path] = (symref, extra_paths, stamp, sha or "")
    else:
        _UPSTREAM_SHA_CACHE.pop(ws_path, None)


def _git_upstream_sha(ws_path: str) -> str | None:
    dirs = _git_dirs(ws_path)
    if (cached := _cached_upstream_sha(ws_path, dirs=dirs)) is not _UPSTREAM_CACHE_MISS:
        return cached
    pre_stamp = _git_refs_stamp(ws_path, "", dirs=dirs) if dirs is not None else ()
    try:
        h = subprocess.run(
            ["git", "-C", ws_path, "rev-parse", "@{u}", "--symbolic-full-name", "@{u}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        lines = h.stdout.strip().splitlines() if h.returncode == 0 else []
        sha = lines[0].strip() if lines else None
        symref = lines[1].strip() if len(lines) > 1 and lines[1].strip().startswith("refs/") else ""
    except (OSError, subprocess.TimeoutExpired):
        return None
    if sha and symref and dirs is not None and not _config_has_includes(ws_path, dirs):
        _cache_upstream_sha(ws_path, symref, sha, dirs=dirs, pre_stamp=pre_stamp)
    else:
        _UPSTREAM_SHA_CACHE.pop(ws_path, None)
    return sha


def _git_head_branch(git_dir: Path) -> tuple[bool, str | None]:
    """Return (ok, branch_ref): (True, None) for detached HEAD, (False, None) on unreadable/reftable HEAD."""
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8", errors="surrogateescape").strip()
    except OSError:
        return False, None
    if head == "ref: refs/heads/.invalid":
        return False, None
    return True, (head[5:] if head.startswith("ref: refs/heads/") else None)


def _resolve_include_path(raw_val: str, origin_path: Path) -> Path | None:
    if not raw_val:
        return None
    if raw_val.startswith("~") and "/" in raw_val:
        return Path(os.path.expanduser(raw_val))
    inc = Path(raw_val)
    return inc if inc.is_absolute() else (origin_path.parent / inc)


def _parse_config_extra_paths(raw: bytes, sample_ws: str, base: set[str]) -> tuple[Path, ...] | None:
    parts = raw.split(b"\x00")
    if parts and parts[-1] == b"":
        parts.pop()
    if len(parts) % 2 != 0:
        return None
    extra: list[Path] = []
    for i in range(0, len(parts), 2):
        origin = parts[i].decode("utf-8", "surrogateescape")
        if not origin.startswith("file:"):
            return None
        key_b, sep, val_b = parts[i + 1].partition(b"\n")
        key = key_b.decode("utf-8", "surrogateescape")
        if key.startswith("includeif.") and key.endswith(".path"):
            return None
        orig_p = Path(origin[5:])
        if not orig_p.is_absolute():
            orig_p = Path(sample_ws) / orig_p
        if os.path.normpath(orig_p) not in base:
            extra.append(orig_p)
        if key == "include.path":
            raw_val = val_b.decode("utf-8", "surrogateescape")
            if not sep or raw_val.startswith("%(prefix)/"):
                return None
            inc_p = _resolve_include_path(raw_val, orig_p)
            if inc_p is not None and os.path.normpath(inc_p) not in base:
                extra.append(inc_p)
    return tuple(dict.fromkeys(extra))


def _repo_config_extra_paths(sample_ws: str, dirs: tuple[Path, Path]) -> tuple[Path, ...] | None:
    if any(k in os.environ for k in _GIT_ENV_NOCACHE) or any(
        (v := os.environ.get(k)) and not Path(v).is_absolute()
        for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM")
    ):
        return None
    try:
        h = subprocess.run(
            ["git", "-C", sample_ws, "config", "-z", "--show-origin", "--includes", "--list"],
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if h.returncode != 0:
        return None
    gp, common = dirs
    base = {os.path.normpath(p) for p in (common / "config", gp / "config.worktree", *_git_config_paths(sample_ws))}
    return _parse_config_extra_paths(h.stdout, sample_ws, base)


def _repo_upstreams(
    sample_ws: str,
    dirs: tuple[Path, Path] | None = None,
) -> tuple[dict[str, str], dict[str, str], tuple[Path, ...], tuple[Any, ...]] | None:
    resolved = dirs if dirs is not None else _git_dirs(sample_ws)
    if resolved is None:
        return None
    extra_paths = _repo_config_extra_paths(sample_ws, resolved)
    if extra_paths is None:
        return None
    pre_extra = _stat_paths(extra_paths, allow_devnull=True)
    if pre_extra is None:
        return None
    if extra_paths and _repo_config_extra_paths(sample_ws, resolved) != extra_paths:
        return None
    try:
        h = subprocess.run(
            ["git", "-C", sample_ws, "for-each-ref", "--format=%(refname)%09%(objectname)%09%(upstream)%00", "refs/heads/", "refs/remotes/"],
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if h.returncode != 0:
        return None
    oids: dict[str, str] = {}
    upstreams: dict[str, str] = {}
    for rec in h.stdout.split(b"\x00"):
        rec = rec.removeprefix(b"\n")
        if not rec:
            continue
        parts = rec.split(b"\t")
        ref = parts[0].decode("utf-8", "surrogateescape") if parts else ""
        oid = parts[1].decode("ascii", "ignore") if len(parts) > 1 else ""
        up = parts[2].decode("utf-8", "surrogateescape") if len(parts) > 2 else ""
        if ref and oid:
            oids[ref] = oid
        if ref.startswith("refs/heads/") and up:
            upstreams[ref] = up
    return oids, upstreams, extra_paths, pre_extra


def _apply_repo_upstreams(
    entries: list[tuple[dict[str, Any], str, str, tuple[Path, Path], tuple[Any, ...]]],
    fallback: list[tuple[dict[str, Any], str]],
) -> None:
    res = _repo_upstreams(entries[0][1], entries[0][3]) if len(entries) >= 2 else None
    if res is None:
        fallback.extend((item, ws_path) for item, ws_path, _, _, _ in entries)
        return
    oids, upstreams, extra_paths, pre_extra = res
    for item, ws_path, head_ref, dirs, pre_stamp in entries:
        symref = upstreams.get(head_ref, "")
        if symref and symref not in oids and not symref.startswith(("refs/heads/", "refs/remotes/")):
            fallback.append((item, ws_path))
            continue
        sha = oids.get(symref) if symref else None
        item["pushed"] = sha
        _cache_upstream_sha(
            ws_path,
            symref,
            sha,
            dirs=dirs,
            pre_stamp=pre_stamp + pre_extra if pre_stamp else (),
            extra_paths=extra_paths,
        )


def _populate_pushed_shas(pending: list[tuple[dict[str, Any], str]], *, source: DashDataSource | None = None) -> None:
    upstream_fn = resolve("_git_upstream_sha", _git_upstream_sha, source=source)
    if upstream_fn is not _git_upstream_sha:
        for item, ws_path in pending:
            item["pushed"] = upstream_fn(ws_path)
        return
    grouped: dict[str, list[tuple[dict[str, Any], str, str, tuple[Path, Path], tuple[Any, ...]]]] = {}
    fallback: list[tuple[dict[str, Any], str]] = []
    for item, ws_path in pending:
        dirs = _git_dirs(ws_path)
        if (cached := _cached_upstream_sha(ws_path, dirs=dirs)) is not _UPSTREAM_CACHE_MISS:
            item["pushed"] = cached
            continue
        if dirs is None or (dirs[1] / "reftable").exists() or (dirs[0] / "config.worktree").exists():
            fallback.append((item, ws_path))
            continue
        pre_stamp = _git_refs_stamp(ws_path, "", dirs=dirs)
        ok, head_ref = _git_head_branch(dirs[0])
        if not ok:
            fallback.append((item, ws_path))
            continue
        if head_ref is None:
            item["pushed"] = None
            _cache_upstream_sha(ws_path, "", None, dirs=dirs, pre_stamp=pre_stamp)
            continue
        grouped.setdefault(os.path.realpath(dirs[1]), []).append((item, ws_path, head_ref, dirs, pre_stamp))
    for entries in grouped.values():
        _apply_repo_upstreams(entries, fallback)
    for item, ws_path in fallback:
        item["pushed"] = _git_upstream_sha(ws_path)


def trees(
    failed: list[str] | None = None,
    listings: dict[str, Any] | None = None,
    *,
    frame: Any = None,
    source: DashDataSource | None = None,
) -> list[dict[str, Any]]:
    """Native worktrees for the sidebar. When listing raises, "native" is appended to ``failed``."""
    import greenlight  # noqa: PLC0415
    import harness  # noqa: PLC0415
    from dashboard_rows import hidden_tree  # noqa: PLC0415
    from prompt_store import launch_choice  # noqa: PLC0415

    with bind_source(source):
        frame = frame or _default_display_frame(source=source)
        scan, blocks = _sidebar_scan(frame)
        default_agent = harness.canonical((greenlight.CONFIG.get("agents") or ["claude"])[0])
        choice, _ = launch_choice(resolve("workspace_chain", _default_workspace_chain, source=source)())
        out, seen = [], set()
        pending_pushed: list[tuple[dict[str, Any], str]] = []
        ws = (listings or {}).get("native")
        bases = frame.bases if ws is not None else None
        ws = _native_worktrees(failed, frame=frame) if ws is None else ws
        if bases is None:
            bases = greenlight.base_branches(ws)
        for w in ws:
            path = w.get("path")
            if w.get("isArchived") or not path or path in seen or hidden_tree(w, scan.get(path)):
                continue
            seen.add(path)
            ag = greenlight.primary_agent(w.get("agents"))
            item = _sidebar_tree("native", w, ag, choice, default_agent, source=source)
            if not item["main"] and not greenlight.on_base(w, bases) and (row := scan.get(path)):
                _apply_sidebar_scan(item, row, w, ag, frame, blocks, source=source, pending_pushed=pending_pushed)
            elif _unscannable(w, bases):
                item["noforge"] = True
            out.append(item)
        if pending_pushed:
            _populate_pushed_shas(pending_pushed, source=source)
        resolve("mark_external", mark_external, source=source)(out)
        return sorted(out, key=lambda x: (x["project"].lower(), not x["main"], x["name"].lower()))


def _unscannable(w: dict[str, Any], bases: dict[str, str]) -> bool:
    """A branch worktree no scan will put on the board: no GitHub or GitLab remote, and no goal to track it by."""
    import greenlight  # noqa: PLC0415
    from gl_core.forge import decode_project  # noqa: PLC0415

    return bool(
        w.get("branch")
        and not w.get("isMainWorktree")
        and not (w.get("comment") or "").strip()
        and not greenlight.on_base(w, bases)
        and not decode_project(w.get("projectId"), gl=greenlight)
    )


def _sidebar_scan(frame: Any) -> tuple[dict[str, Any], Any]:
    try:
        raw_rows = _clone_last_json(frame.scan).get("rows")
        valid_rows = [
            r for r in (raw_rows if isinstance(raw_rows, list) else [])
            if isinstance(r, dict) and isinstance(r.get("path"), str) and r["path"]
            and ("id" not in r or (isinstance(rid := r["id"], str) and rid) or (isinstance(rid, int) and not isinstance(rid, bool)))
        ]
        if keyable := [r for r in valid_rows if _is_keyable_row(r)]:
            frame.cards.keyed(keyable)
        scan = {r["path"]: r for r in valid_rows}
        _default_seed_display_mains(valid_rows, frame.checklists, frame.remotes)
        return scan, frame.blocks
    except (OSError, ValueError, KeyError, AttributeError):
        return {}, None


def _sidebar_tree(
    name: str,
    w: dict[str, Any],
    ag: dict[str, Any],
    choice: tuple[Any, Any, Any],
    default_agent: str | None,
    *,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    import greenlight  # noqa: PLC0415
    import harness  # noqa: PLC0415
    from _gl import repo_config  # noqa: PLC0415

    launch_agent, model, effort = choice
    flags = harness.interactive_flags(launch_agent, w["path"], model, effort)
    created_fn = resolve("created", created, source=source)
    item: dict[str, Any] = {
        "ade": name,
        "project": w.get("repo") or "",
        "name": w.get("displayName") or Path(w["path"]).name,
        "path": w["path"],
        "branch": (w.get("branch") or "").removeprefix("refs/heads/"),
        "main": bool(w.get("isMainWorktree")),
        "agent": ag.get("state") or "none",
        **({"external": True} if any(a.get("external") for a in w.get("agents") or []) else {}),
        "goal": w.get("comment") or "",
        "pinned": bool(w.get("isPinned")),
        "active": w.get("lastOutputAt"),
        **({"parked": True} if greenlight.PARKED_RE.search(w.get("comment") or "") else {}),
        "since": ag.get("runStartedAt") or ag.get("stateStartedAt"),
        "created": None if w.get("isMainWorktree") else created_fn(w["path"]),
        **({"nativeHost": False} if w.get("hostId") not in (None, "", "local") else {}),
        **({"launch_agent": launch_agent} if launch_agent != default_agent else {}),
        "flags": flags,
    }
    if item["main"] and (c := resolve("repo_cfg", repo_cfg, source=source)(w["path"])):
        item["cfg"] = c
    if item["main"]:
        item["cfg_file"] = repo_config.save_file(w["path"])
    return item


def _apply_sidebar_scan(
    item: dict[str, Any],
    r: dict[str, Any],
    w: dict[str, Any],
    ag: dict[str, Any],
    frame: Any,
    blk: Any,
    *,
    source: DashDataSource | None = None,
    pending_pushed: list[tuple[dict[str, Any], str]] | None = None,
) -> None:
    import guardrails  # noqa: PLC0415
    import ws_state  # noqa: PLC0415
    from dash_rpc.page_design import suggestion_fields  # noqa: PLC0415
    from dashboard_rows import _normalize_row, advice, held_row, live_asking, live_stage, live_state, progress, scanned_reply, state_of  # noqa: PLC0415

    _normalize_row(r)
    puck_name = r["name"] if isinstance(r.get("name"), str) and r["name"] else item["name"]
    item["puck"] = puck_name
    reply = scanned_reply(r["agent"])
    r["agent"] = {**r["agent"], "state": live_state(r["agent"], {**(ag or {}), "state": item["agent"]}, w)}
    item["agent"] = r["agent"]["state"]
    live_asking(r["agent"], ag)
    guardrails.mark_stalled(r, frame.stalls, ag)
    rk = held_row(r, reply, ag)
    card = frame.card(r, puck_name)
    att = ws_state.stage_attempts(card, rk, check_local=True, local_cache=frame.local_work, live_agents=w.get("agents"))
    if att:
        item["attempts"] = att
    item.update({k: True for k in ("steward", "steward_drift") if card.get(k)})
    item["state"], item["why"] = state_of(r, blk)
    progress_fn = resolve("progress", progress, source=source)
    _, item["steps"], item["step_index"] = progress_fn(r, _default_display_stages(r, frame.checklists))
    item["step"], item["owner"], item["advice"] = r["next"]["step"], r["next"]["owner"], advice(rk, attempts=att)
    item.update({k: v for k, v in suggestion_fields(item["puck"], rk, att, item["advice"], blk, frame=frame, source=source).items() if k != "suggestion"})
    if r.get("life"):
        life = r["life"]
        item["life"] = live_stage(r, life, blk) if "pile" in life and "by" in life else life
    moves_fn = resolve("moves", _default_moves, source=source)
    if mv := moves_fn(r, blk, card=card, attempts=att, autorun_config=frame.auto):
        item["moves"] = mv
        if any("auto" in m for m in mv):
            if pending_pushed is not None:
                pending_pushed.append((item, w["path"]))
            else:
                item["pushed"] = _git_upstream_sha(w["path"])
    if r.get("forge"):
        item["forge"] = r["forge"]  # GitHub's PR or GitLab's MR, before there is one
    if mr := r.get("mr"):
        if mr.get("state") in ("merged", "closed"):
            item.pop("parked", None)
        item["mr"] = {
            k: mr.get(k)
            for k in (
                "ref", "web_url", "title", "state", "draft", "pipeline", "conflicts",
                "rebase", "threads", "mergeable", "by", "assignees", "pipeline_url",
                "target_branch", "labels", "milestone", "description", "sha", "verify",
            )
        }
    if (cs := _cleanup_skip_for(item["path"], frame.cleanup_skipped)) and (
        item["state"] == "done" or (r.get("mr") or {}).get("state") in ("merged", "closed")
    ):
        item["cleanup_skip"] = cs


def mark_external(rows: list[dict[str, Any]]) -> None:
    import external  # noqa: PLC0415

    if all(r.get("ade") == "native" for r in rows):
        return
    ext = external.by_worktree_safe([r["path"] for r in rows])
    for r in rows:
        if r.get("ade") == "native":
            continue
        if ext.get(r["path"].rstrip("/")):
            r["external"] = True
            if r.get("agent") not in ("working", "waiting"):
                r["agent"] = "working"


def resume_agent(ag: dict[str, Any] | None, w: dict[str, Any] | None = None) -> dict[str, Any] | None:
    out = {"state": ag.get("state")} if ag and ag.get("external") else ag
    ext = any(a.get("external") for a in [ag or {}, *((w or {}).get("agents") or [])])
    return {**(out or {}), "external": True} if ext else out


def add_resume(
    pucks: list[dict[str, Any]],
    agents: list[tuple[str, Any]],
    *,
    frame: Any = None,
    source: DashDataSource | None = None,
) -> bool:
    import last_agent  # noqa: PLC0415

    tm, state, ok = (frame or _default_display_frame(source=source)).tmux
    with contextlib.suppress(OSError):
        last_agent.observe(agents, tm, lambda title: state is not None and state(title) is not None)
    recs, now = last_agent.load(), dict(agents)
    sessions_fn = resolve("agent_sessions", agent_sessions, source=source)
    created_fn = resolve("created", created, source=source)
    running = sessions_fn(tm, [path for path, _ in agents])
    for p in pucks:
        p["agentSessions"] = running.get(p["path"], [])
        rec = recs.get(p["path"])
        ag = now.get(p["path"]) or {}
        p["resume"] = last_agent.resume(
            rec,
            tm,
            busy=ag.get("state") in ("working", "waiting") or bool(ag.get("external")),
            created=created_fn(p["path"]) if rec else None,
            binary=rec and harness_bin(rec["harness"]),
        )
        if ag.get("external"):
            p["outside"] = True
        else:
            p.pop("outside", None)
    add_resume_login(pucks, source=source)
    return ok


def add_resume_login(pucks: list[dict[str, Any]], *, source: DashDataSource | None = None) -> None:
    import subscriptions  # noqa: PLC0415

    gone = [
        p
        for p in pucks
        if (r := p.get("resume")) and not r.get("session") and r["harness"] in subscriptions.DIRECTORY and len(subscriptions.directories(r["harness"])) > 1
    ]
    asks = [{"path": p["path"], "agent": {"type": p["resume"]["harness"]}} for p in gone]
    resolve("add_sessions", add_sessions, source=source)(asks, [(a["path"], None) for a in asks])
    for p, a in zip(gone, asks, strict=True):
        if home := a["agent"].get("session_home"):
            p["resume"]["home"] = home


def basement_panes(listing: Any = None) -> dict[str, dict[str, str]]:
    if listing is None and _LAST_PANE_STATES is not None and (time.monotonic() - _LAST_PANE_STATES[0]) < 2.0:
        return dict(_LAST_PANE_STATES[1])
    try:
        return importlib.import_module("ade_basement").pane_states(listing)
    except Exception:
        return {}


def pane_events() -> list[dict[str, Any]]:
    import greenlight  # noqa: PLC0415

    try:
        return importlib.import_module("pane").drain_events(greenlight.STATE)
    except Exception:
        return []


def tree(path: str, every: bool = False) -> Any:
    import ade  # noqa: PLC0415

    call = ade.get("native").call
    try:
        ws = call("worktree", "ps", "--limit", "10000")["worktrees"]
    except Exception:
        ws = []
    rows = [w for w in ws if w.get("path") == path and not w.get("isArchived")]
    if rows:
        return (call, rows[0], rows) if every else (call, rows[0])
    import peers  # noqa: PLC0415

    raise LookupError(f"no workspace at {path}{peers.hint(path)}")


_BARE_DIFF_ERROR = "this is a bare clone, with no files of its own: open one of its worktrees"
_HEX_OID_RE = re.compile(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_ASCII_WS = b" \t\r\n\v\f"
_REF_META_BYTES = frozenset(b" ~^:?*[\\")
_PER_WORKTREE_PREFIXES = (b"refs/bisect/", b"refs/worktree/", b"refs/rewritten/")
_REF_FALLBACK = object()
_PackedCache = list[tuple[tuple[int, int, int] | None, dict[bytes, bytes]]]
_FastGitCtx = tuple[Path, Path, str, _PackedCache]


def _is_bare_repo(path: str, git_fn: Any = None) -> bool:
    """True when ``path`` is a bare git repository (no working tree)."""
    try:
        r = (
            git_fn("rev-parse", "--is-bare-repository")
            if git_fn is not None
            else subprocess.run(
                ["git", "-C", path, "rev-parse", "--is-bare-repository"],
                capture_output=True, text=True, errors="replace", timeout=10,
            )
        )
        return r.returncode == 0 and r.stdout.strip() == "true"
    except (OSError, subprocess.SubprocessError):
        return False


def _non_origin_remotes(path: str, git_fn: Any, *, exclude: set[str] | frozenset[str] = frozenset()) -> list[str]:
    import ade_common  # noqa: PLC0415

    r = git_fn("remote")
    if r.returncode != 0:
        return []
    remotes = [name for line in r.stdout.splitlines() if (name := line.strip()) and name != "origin" and name not in exclude]
    if len(remotes) <= 1:
        return remotes

    def _ok_git(_p: str, *a: str) -> str:
        res = git_fn(*a)
        return res.stdout.strip() if res.returncode == 0 else ""

    ordered: list[str] = []
    base_rem = ade_common.base_remote(path, git_fn=_ok_git)[0]
    if base_rem in remotes:
        ordered.append(base_rem)
    if "upstream" in remotes and "upstream" not in ordered:
        ordered.append("upstream")
    for name in remotes:
        if name not in ordered:
            ordered.append(name)
    return ordered


_BAD_BRANCH_CHARS = frozenset(" ~^:?*[\\")


def _valid_branch_name(name: Any) -> str | None:
    if not isinstance(name, str) or not name or name.startswith(("-", "/")) or name.endswith(("/", ".")):
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in _BAD_BRANCH_CHARS for ch in name):
        return None
    if "//" in name or ".." in name or "@{" in name:
        return None
    if any(part.startswith(".") or part.endswith(".lock") for part in name.split("/")):
        return None
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return name


def _qualify_remote_refs(refs: Iterable[str], remotes: Iterable[str]) -> list[tuple[str, str]]:
    """Qualify abbreviated ``<remote>/<branch>`` refs unconditionally as ``refs/remotes/...``."""
    ordered_rems = sorted(dict.fromkeys(r for r in remotes if r), key=len, reverse=True)
    out: list[tuple[str, str]] = []
    for ref in refs:
        if "\x00" in ref:
            continue
        rem = next((r for r in ordered_rems if ref.startswith(f"{r}/")), ref.partition("/")[0])
        out.append((f"refs/remotes/{ref}", rem))
    return out


def _valid_ref_str(ref: str) -> bool:
    if "\x00" in ref:
        return False
    try:
        ref.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _merge_base_ref(git_fn: Any, ref: str, remote: str) -> tuple[str, str, str] | None:
    r = git_fn("merge-base", "HEAD", ref)
    if r.returncode == 0 and (base := r.stdout.strip()):
        return base, ref, remote
    return None


def _first_merge_base(git_fn: Any, refs: Iterable[tuple[str, str]]) -> tuple[str, str, str]:
    for ref, remote in refs:
        if _valid_ref_str(ref) and (hit := _merge_base_ref(git_fn, ref, remote)) is not None:
            return hit
    return "", "", ""


def _branch_base_label(ref: str, remote: str, git_fn: Any) -> str:
    if ref.startswith("refs/heads/"):
        return ref.removeprefix("refs/heads/")
    if remote:
        prefix = f"refs/remotes/{remote}/"
        target = ref
        if ref == f"{prefix}HEAD":
            sym = git_fn("symbolic-ref", "--quiet", ref)
            if sym.returncode == 0 and (resolved := sym.stdout.strip()):
                target = resolved
        if target.startswith(prefix):
            return target.removeprefix(prefix)
        for pfx in ("refs/remotes/", "refs/heads/"):
            if target.startswith(pfx):
                return target.removeprefix(pfx)
        return target
    return git_fn("rev-parse", "--abbrev-ref", ref).stdout.strip().removeprefix(f"{ref.partition('/')[0]}/") or ref


def _ref_bytes(ref: str | bytes) -> bytes:
    return ref if isinstance(ref, bytes) else os.fsencode(ref)


def _read_packed_refs(common_dir: Path) -> tuple[tuple[int, int, int] | None, dict[bytes, bytes]] | None:
    pf = common_dir / "packed-refs"
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(pf, flags)
    except FileNotFoundError:
        return None, {}
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        fh = os.fdopen(fd, "rb")
        fd = -1
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    try:
        with fh:
            data = fh.read()
    except OSError:
        return None
    packed: dict[bytes, bytes] = {}
    for line in data.split(b"\n"):
        if line and line[0] not in (35, 94):  # '#' or '^'
            oid, sep, name = line.partition(b" ")
            if sep and name:
                packed[name] = oid
    return (st.st_mtime_ns, st.st_size, st.st_ino), packed


def _is_safe_ref_name(cur: bytes) -> bool:
    if cur == b"HEAD":
        return True
    if not cur or not cur.startswith(b"refs/"):
        return False
    if any(b < 0x20 or b == 0x7F or b in _REF_META_BYTES for b in cur) or b"@{" in cur or b".." in cur:
        return False
    return all(part and part not in (b".", b"..") for part in cur.split(b"/"))


def _read_loose_ref(git_dir: Path, common_dir: Path, cur: bytes) -> bytes | None | object:
    if not _is_safe_ref_name(cur):
        return _REF_FALLBACK
    per_wt = cur == b"HEAD" or cur.startswith(_PER_WORKTREE_PREFIXES)
    base_b = os.fsencode(git_dir if per_wt else common_dir)
    target_b = os.path.join(base_b, cur)
    try:
        real_base = os.path.realpath(base_b)
        real_target = os.path.realpath(target_b)
        if os.path.commonpath([real_base, real_target]) != real_base:
            return _REF_FALLBACK
    except (OSError, ValueError):
        return _REF_FALLBACK
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target_b, flags)
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return None
    except OSError:
        return _REF_FALLBACK
    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            return None
        if not stat.S_ISREG(st.st_mode):
            return _REF_FALLBACK
        fh = os.fdopen(fd, "rb")
        fd = -1
    except OSError:
        return _REF_FALLBACK
    finally:
        if fd >= 0:
            os.close(fd)
    try:
        with fh:
            raw = fh.read(4097)
    except OSError:
        return _REF_FALLBACK
    if len(raw) > 4096:
        return _REF_FALLBACK
    return raw.strip(_ASCII_WS)


def _lookup_packed_ref(common_dir: Path, cur: str | bytes, cache: _PackedCache) -> str | None | object:
    cur_b = _ref_bytes(cur)
    pf = common_dir / "packed-refs"
    try:
        st = pf.lstat()
        if not stat.S_ISREG(st.st_mode):
            return _REF_FALLBACK
        stamp: tuple[int, int, int] | None = (st.st_mtime_ns, st.st_size, st.st_ino)
    except FileNotFoundError:
        cache[:] = [(None, {})]
        return None
    except OSError:
        return _REF_FALLBACK
    if not cache or cache[0][0] != stamp:
        loaded = _read_packed_refs(common_dir)
        if loaded is None:
            return _REF_FALLBACK
        cache[:] = [loaded]
    raw = cache[0][1].get(cur_b)
    if raw is None:
        return None
    return raw.decode("ascii") if _HEX_OID_RE.fullmatch(raw) else _REF_FALLBACK


def _resolve_git_ref(git_dir: Path, common_dir: Path, ref: str | bytes, packed_cache: _PackedCache) -> str | None | object:
    cur = _ref_bytes(ref)
    for _ in range(8):
        val = _read_loose_ref(git_dir, common_dir, cur)
        if val is _REF_FALLBACK:
            return _REF_FALLBACK
        if val is None:
            return _lookup_packed_ref(common_dir, cur, packed_cache)
        if not isinstance(val, bytes) or not val:
            return None
        if val.startswith(b"ref:"):
            cur = val[4:].strip(_ASCII_WS)
            continue
        return val.decode("ascii") if _HEX_OID_RE.fullmatch(val) else _REF_FALLBACK
    return _REF_FALLBACK


def _fast_git_ctx(path: str) -> _FastGitCtx | None:
    import ade_common  # noqa: PLC0415

    dirs = ade_common.git_dirs(path)
    if dirs is None or (dirs[1] / "reftable").exists():
        return None
    git_dir, common_dir = dirs
    packed_cache: _PackedCache = []
    head_oid = _resolve_git_ref(git_dir, common_dir, b"HEAD", packed_cache)
    if head_oid is _REF_FALLBACK or not isinstance(head_oid, str):
        return None
    return git_dir, common_dir, head_oid, packed_cache


def _branch_base_fast(
    path: str,
    candidates: Iterable[tuple[str, str]],
    git_fn: Any,
    *,
    ctx: _FastGitCtx | None = None,
) -> tuple[str, str, str] | None:
    resolved_ctx = _fast_git_ctx(path) if ctx is None else ctx
    if resolved_ctx is None:
        return None
    git_dir, common_dir, head_oid, packed_cache = resolved_ctx
    for ref, remote in candidates:
        if not _valid_ref_str(ref):
            continue
        oid = _resolve_git_ref(git_dir, common_dir, ref, packed_cache)
        if oid is _REF_FALLBACK:
            return None
        if not isinstance(oid, str):
            continue
        if oid == head_oid:
            return head_oid, ref, remote
        if (hit := _merge_base_ref(git_fn, ref, remote)) is not None:
            return hit
    return "", "", ""


def _try_merge_base(
    path: str,
    ctx: _FastGitCtx | None,
    git_fn: Any,
    refs: Iterable[tuple[str, str]],
) -> tuple[str, str, str]:
    ref_list = list(refs)
    if not ref_list:
        return "", "", ""
    if ctx is not None and (fast := _branch_base_fast(path, ref_list, git_fn, ctx=ctx)) is not None:
        return fast
    return _first_merge_base(git_fn, ref_list)


def _has_remote_refs(common_dir: Path, packed_cache: _PackedCache) -> bool:
    """True if any loose or packed ref under ``refs/remotes/`` may exist (True conservatively on error)."""
    refs_dir = common_dir / "refs"
    rem_dir = refs_dir / "remotes"
    if os.path.islink(refs_dir) or os.path.islink(rem_dir):
        return True
    try:
        with os.scandir(rem_dir) as it:
            if next(it, None) is not None:
                return True
    except FileNotFoundError:
        pass
    except OSError:
        return True
    if not packed_cache:
        loaded = _read_packed_refs(common_dir)
        if loaded is None:
            return True
        packed_cache[:] = [loaded]
    return any(name.startswith(b"refs/remotes/") for name in packed_cache[0][1])


def _lazy_other_remotes(path: str, ctx: _FastGitCtx | None, tried: set[str], git_fn: Any) -> list[str]:
    if ctx is not None and not _has_remote_refs(ctx[1], ctx[3]):
        return []
    return _non_origin_remotes(path, git_fn, exclude=tried)


def _head_branch_fast(git_dir: Path, common_dir: Path) -> str | None:
    """Current local branch name from ``HEAD`` without spawning git, '' when detached, or None to fall back."""
    cur = b"HEAD"
    for _ in range(8):
        val = _read_loose_ref(git_dir, common_dir, cur)
        if val is _REF_FALLBACK:
            return None
        if val is None:
            return os.fsdecode(cur[len(b"refs/heads/"):]) if cur.startswith(b"refs/heads/") else None
        if not isinstance(val, bytes) or not val:
            return None
        if val.startswith(b"ref:"):
            cur = val[4:].strip(_ASCII_WS)
            continue
        if not _HEX_OID_RE.fullmatch(val):
            return None
        if cur == b"HEAD":
            return ""
        return os.fsdecode(cur[len(b"refs/heads/"):]) if cur.startswith(b"refs/heads/") else None
    return None


def _current_branch(ctx: _FastGitCtx | None, git_fn: Any) -> str:
    if ctx is not None and (cur := _head_branch_fast(ctx[0], ctx[1])) is not None:
        return cur
    cur_res = git_fn("symbolic-ref", "--quiet", "--short", "HEAD")
    return cur_res.stdout.strip() if cur_res.returncode == 0 else ""


def _branch_base(path: str, git_fn: Any) -> tuple[str, str, str]:
    """(commit, ref, remote) a branch's own changes start from: its open MR's target (a stacked MR, a release branch),
    else the remote's default branch (origin, then another remote like upstream), else a local default branch when HEAD
    is on another branch. ("", "", "") when there's no such ref here."""
    import ade_common  # noqa: PLC0415

    mr = _scanned_row_for(path=path).get("mr")
    target_branch = _valid_branch_name(mr.get("target_branch") if isinstance(mr, dict) else None)
    base_rem = ade_common.base_remote_name(path)
    tried = {"origin", base_rem}
    ctx = _fast_git_ctx(path)
    other_remotes: list[str] | None = None

    if target_branch:
        base, ref, remote = _try_merge_base(
            path, ctx, git_fn, _qualify_remote_refs(ade_common.target_refs(path, target_branch), tried),
        )
        if base:
            return base, ref, remote
        other_remotes = _lazy_other_remotes(path, ctx, tried, git_fn)
        base, ref, remote = _try_merge_base(
            path, ctx, git_fn, [(f"refs/remotes/{rem}/{target_branch}", rem) for rem in other_remotes],
        )
        if base:
            return base, ref, remote

    base, ref, remote = _try_merge_base(
        path, ctx, git_fn, _qualify_remote_refs((*ade_common.default_branch_refs(path), "origin/develop"), tried),
    )
    if base:
        return base, ref, remote

    if other_remotes is None:
        other_remotes = _lazy_other_remotes(path, ctx, tried, git_fn)
    for rem in other_remotes:
        base, ref, remote = _try_merge_base(
            path, ctx, git_fn, [(f"refs/remotes/{rem}/{b}", rem) for b in ("HEAD", "main", "master", "develop")],
        )
        if base:
            return base, ref, remote

    cur = _current_branch(ctx, git_fn)
    local_cands = dict.fromkeys(([target_branch] if target_branch else []) + ["main", "master", "develop"])
    return _try_merge_base(path, ctx, git_fn, [(f"refs/heads/{b}", "") for b in local_cands if b != cur])


def _tree_info_shortstat(path: str, git_fn: Any) -> str:
    return git_fn("diff", "--shortstat", _branch_base(path, git_fn)[0] or "HEAD").stdout


def tree_info(path: str, *, source: DashDataSource | None = None) -> dict[str, Any]:
    import external  # noqa: PLC0415

    git = lambda *a: subprocess.run(["git", "-C", path, "-c", "core.quotepath=false", "-c", "log.showSignature=false", *a],
                                    capture_output=True, text=True, errors="replace", timeout=20)
    out_fn = resolve("outside_agent", outside_agent, source=source)

    def _safe_ports() -> list[tuple[int, str]]:
        try:
            return ports(path)
        except (OSError, subprocess.SubprocessError, ValueError):
            return []

    cfg_fn = resolve("repo_cfg", repo_cfg, source=source)
    main_fn = resolve("main_of", main_of, source=source)
    bare = False
    with external.snapshot_scope(), ThreadPoolExecutor(max_workers=7) as pool:
        f_st = pool.submit(git, "status", "--porcelain", "--untracked-files=normal")
        f_last = pool.submit(lambda: git("log", "-1", "--format=%ct").stdout.strip())
        f_ahead = pool.submit(lambda: git("log", "--format=%h %s", "HEAD", "--not", "--remotes").stdout.splitlines())
        f_sh = pool.submit(_tree_info_shortstat, path, git)
        f_ports = pool.submit(contextvars.copy_context().run, _safe_ports)
        f_out = pool.submit(contextvars.copy_context().run, out_fn, path)
        f_cmd = pool.submit(lambda: (cfg_fn(main_fn(path)) or {}).get("teardown"))
        st = f_st.result()
        if st.returncode:
            if not _is_bare_repo(path, git):
                return {"error": (st.stderr.strip() or "not a git checkout")[:200], "outside": f_out.result()}
            bare = True
            last, lp, out_ag, cmd = f_last.result(), f_ports.result(), f_out.result(), f_cmd.result()
            ahead, sh = [], ""
        else:
            last, ahead, sh, lp, out_ag, cmd = f_last.result(), f_ahead.result(), f_sh.result(), f_ports.result(), f_out.result(), f_cmd.result()
    lines = [] if bare else st.stdout.splitlines()
    n = lambda w: int(m[1]) if (m := re.search(rf"(\d+) {w}", sh)) else 0
    return {
        **({"bare": True} if bare else {}),
        "dirty": len(lines),
        "unpushed": len(ahead),
        "commit": int(last) * 1000 if last.isdigit() else None,
        "ports": [p for p, _ in lp],
        "procs": {str(p): c for p, c in lp},
        "untracked": sum(line[:2] == "??" for line in lines),
        "files": [[line[:2].strip(), line[3:]] for line in lines[:20]],
        "commits": ahead[:10],
        "teardown": cmd if isinstance(cmd, str) else "",
        "outside": out_ag,
        "added": n("insertion"),
        "removed": n("deletion"),
    }


def tree_session(path: str, *, source: DashDataSource | None = None) -> dict[str, Any]:
    import last_agent  # noqa: PLC0415

    rec, born = last_agent.load().get(path) or {}, resolve("created", created, source=source)(path)
    ag: dict[str, Any] = {"type": None if born and rec.get("used") and rec["used"] < born else rec.get("harness")}
    try:
        resolve("add_sessions", add_sessions, source=source)([{"path": path, "agent": ag}], [(path, None)])
    except Exception:  # noqa: BLE001
        return {}
    return (
        {
            "session": {
                "id": ag["session_id"],
                "harness": ag.get("session_harness") or "",
                "bin": ag.get("session_bin") or "",
                **({"home": ag["session_home"]} if ag.get("session_home") else {}),
            }
        }
        if ag.get("session_id")
        else {}
    )


def outside_agent(path: str) -> str | None:
    import external  # noqa: PLC0415

    p = external.real(path).rstrip("/")
    try:
        found = external.agents(fresh=True, strict=True)
        near = [
            a
            for a in found
            if any(x and (x == p or x.startswith(p + "/")) for x in (external.real(a["cwd"]), a.get("pane") and external.real(a["pane"])))
        ]
    except external.Unknown:
        return "an agent (the process check failed, so it can't be ruled out)"
    if not near:
        return None
    import cleanup  # noqa: PLC0415

    try:
        ab = importlib.import_module("ade_basement")
        if ab.worktrees is getattr(ab, "_WORKTREES_FN", None):
            paths = ab.worktree_paths(path)
        else:
            paths = [w["path"] for w in ab.worktrees()]
    except Exception:  # noqa: BLE001
        return "an agent (the worktree list failed, so it can't be ruled out)"
    return cleanup.outside_agent(path, paths=paths, found=found)


def tree_rm(path: str, force: bool = False, teardown: str = "", *, source: DashDataSource | None = None) -> dict[str, Any]:
    call, w = resolve("tree", tree, source=source)(path)
    if w.get("isMainWorktree"):
        return {"error": "the repo's main checkout is never removed"}
    info = resolve("tree_info", tree_info, source=source)(path)
    out_fn = resolve("outside_agent", outside_agent, source=source)
    ext = info["outside"] if "outside" in info else out_fn(path)
    risks = [
        *(["it's pinned"] if w.get("isPinned") else []),
        *([info["error"]] if "error" in info else []),
        *([f"{info['dirty']} uncommitted file{'s' * (info['dirty'] != 1)}"] if info.get("dirty") else []),
        *([f"{info['unpushed']} commit{'s' * (info['unpushed'] != 1)} no remote has (the local branch keeps them)"] if info.get("unpushed") else []),
        *([f"{ext} runs in it outside Greenlight"] if ext else []),
    ]
    if risks and not force:
        return {"risks": risks}
    warn = None
    if teardown:
        cfg_fn = resolve("repo_cfg", repo_cfg, source=source)
        main_fn = resolve("main_of", main_of, source=source)
        if teardown != (cfg_fn(main_fn(path)) or {}).get("teardown"):
            warn = "Teardown skipped: the repo's .greenlight.json changed"
        elif err := hook(teardown, path):
            warn = f"Teardown failed ({err}); deleted anyway"
    call("worktree", "rm", "--worktree", f"id:{w.get('worktreeId') or w['id']}", *(["--force"] if force else []), *page_hooks(call))
    with contextlib.suppress(Exception):
        import cleanup  # noqa: PLC0415

        cleanup.drop_skipped(path)
    return {"ok": True, **({"warn": warn} if warn else {})}


def page_hooks(call: Any) -> list[str]:
    import ade  # noqa: PLC0415

    return ["--hooks", "off"] if call is ade.get("native").call else []


def tree_goal(path: str, goal: str, *, source: DashDataSource | None = None) -> dict[str, Any]:
    import parking  # noqa: PLC0415

    call, w = resolve("tree", tree, source=source)(path)
    goal = " ".join(goal.split())[:500]
    wid = w.get("worktreeId") or w["id"]
    with parking.changing(wid, w.get("comment"), goal):
        call("worktree", "set", "--worktree", f"id:{wid}", "--comment", goal)
    return {"ok": True}


def _verify_thumbs_with_hash(ws_path: str, verify_rec: Any = None, limit: int = 4) -> tuple[list[dict[str, str]], str]:
    import dashboard_thumbs  # noqa: PLC0415
    import greenlight  # noqa: PLC0415

    return dashboard_thumbs.Thumbnails(greenlight.STATE / "verify").read(ws_path, verify_rec, limit)


def _verify_thumbs(ws_path: str, verify_rec: Any = None, limit: int = 4) -> list[dict[str, str]]:
    return _verify_thumbs_with_hash(ws_path, verify_rec=verify_rec, limit=limit)[0]


def _preview_error(out: dict[str, Any]) -> str:
    if out.get("error"):
        return str(out["error"])
    errs = out.get("errors") or []
    if errs and isinstance(errs[0], dict):
        e0 = errs[0]
        loc = f"{e0['file']}:{e0['line']}: " if e0.get("file") else ""
        return f"{loc}{e0.get('message', 'build failed')}"[:300]
    return f"action failed ({out.get('error_count', 0)} errors)"


def _resolve_preview_target(path: str, req: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]:
    import ios  # noqa: PLC0415
    import macos_app  # noqa: PLC0415
    import web_env  # noqa: PLC0415

    action = str(req.get("action") or "status").strip().lower()
    ios_info = ios.inspect_project(path)
    mac_info = macos_app.inspect_project(path)
    want_plat = str(req.get("platform") or "").strip().lower()
    if want_plat not in ("ios", "macos"):
        want_plat = "ios" if ios_info.get("is_ios") else "macos" if mac_info.get("is_macos") else "none"
    res: dict[str, Any] = {
        "ok": True,
        "action": action,
        "platform": want_plat,
        "is_ios": bool(ios_info.get("is_ios")),
        "is_macos": bool(mac_info.get("is_macos")),
        "scheme": (ios_info if want_plat == "ios" else mac_info).get("scheme") or Path(path).name,
        "device": ios_info.get("device") if want_plat == "ios" else "macOS Desktop",
        "sim_udid": ios_info.get("sim_udid") or "",
        "bundle_id": (ios_info if want_plat == "ios" else mac_info).get("bundle_id") or "",
        "isolated_bundle_id": mac_info.get("isolated_bundle_id") or "",
        "request": req.get("request"),
    }
    if want_plat == "none" and web_env.is_web_project(path):
        want_plat = "web"
        res.update(platform="web", scheme=Path(path).name, device="Chromium", isolated_bundle_id="")
    return want_plat, ios_info, mac_info, res


def _run_native_preview(
    path: str,
    action: str,
    want_plat: str,
    req: dict[str, Any],
    ios_info: dict[str, Any],
    mac_info: dict[str, Any],
    res: dict[str, Any],
) -> dict[str, Any]:
    import ios  # noqa: PLC0415
    import macos_app  # noqa: PLC0415

    out: dict[str, Any] | None = None
    if action == "run":
        out = ios.run_app(path) if want_plat == "ios" else macos_app.run_app(path)
        res.update({k: out[k] for k in ("ok", "error", "crashes", "sim_udid", "bundle_id") if k in out})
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


def tree_preview(path: str, payload_text: str = "") -> dict[str, Any]:
    """Basement preview controls and reattachable verification runs."""
    import preview_runs  # noqa: PLC0415
    import web_env  # noqa: PLC0415

    try:
        req = json.loads(payload_text) if payload_text.strip() else {}
    except ValueError:
        req = {}
    if not isinstance(req, dict):
        req = {}
    want_plat, ios_info, mac_info, res = _resolve_preview_target(path, req)
    action = res["action"]
    target = f"{res['scheme']} · {res['device']}" if want_plat != "web" else "Chromium"
    if (action == "snap" and want_plat not in ("ios", "macos")) or (action == "verify" and want_plat != "web"):
        return {**res, "ok": False, "error": "Preview target changed"}
    if want_plat == "web":
        if action == "open":
            service = web_env.start(path, claim=True)
            if service.get("ok"):
                res["port"] = service["ports"]["web"]
            else:
                res.update(ok=False, error=service.get("error") or str(service.get("health")))
        elif action == "stop":
            res.update(web_env.stop(path))
    res.update(preview_runs.request(path, action, want_plat, target, str(req.get("id", ""))))
    if action == "result":
        res["shots"] = _verify_thumbs("", res, limit=12)
    if want_plat == "web":
        return res
    if want_plat == "none" or action in ("snap", "log", "result", "cancel") or res["run"] and action == "status":
        if not res["run"]:
            res["shots"] = _verify_thumbs(path)
        return res
    return _run_native_preview(path, action, want_plat, req, ios_info, mac_info, res)


def repo_cfg(path: str | None) -> dict[str, Any] | None:
    """The repo's checked-in defaults at its main checkout path (.greenlight/config.json over the legacy .greenlight.json),
    your per-repo override on top, appearance resolved (cfg.appearance): _gl/repo_config.py's resolved()."""
    from _gl import repo_config  # noqa: PLC0415

    return repo_config.resolved(path) if path else None


def _cfg_write_obj(sent: dict[str, Any], on_disk: dict[str, Any], shown: dict[str, Any]) -> dict[str, Any]:
    """What Save to repo writes: merge only keys that changed from `shown` onto the raw `on_disk` object, preserving
    unrelated/unknown/gated keys and never leaking synthetic `appearance.yours` or untouched override keys.
    `look_edits` ({dark, light}) is the colors you set in the page: they go over the file's own look, whatever is shown.
    `name` only fills in for a repo with none: the page's is its project's, maybe your override's, trimmed or cut."""
    from _gl import repo_config  # noqa: PLC0415

    out = dict(on_disk)
    edits = sent.get("look_edits")
    halves = {m: edits[m] for m in repo_config.MODES if edits.get(m)} if isinstance(edits, dict) else {}
    if halves:
        out["look"] = repo_config.merge(repo_config.look_pair(on_disk.get("look")), halves)
    for k, v in sent.items():
        if k == "look_edits":
            continue
        if k in shown and shown[k] == v or k == "name" and (k in shown or k in on_disk):  # on_disk: a file that fails validation shows none
            continue
        if k == "appearance" and isinstance(v, dict):
            v = {ak: av for ak, av in v.items() if ak != "yours"}
        out[k] = v
    return out


def _read_existing_cfg_for_write(f: Path, path: str, rel: str, cap: int) -> tuple[dict[str, Any] | None, int | None, str | None]:
    """Safely read an existing repo config file for Save to repo: refuse symlinks/escapes/non-files/malformed/oversized.
    Returns (parsed, existing_mode_or_None, err): None for a new file keeps atomic_write_text's private creation mode
    (never bypassing umask 077); existing files preserve their exact mode."""
    import stat as _stat  # noqa: PLC0415
    from _gl import repo_config  # noqa: PLC0415

    if err := repo_config.check_root_path(f, path):
        return None, None, f"refusing to overwrite {rel}: {err}"
    if not os.path.lexists(f):
        return {}, None, None
    st, data, err = repo_config.open_regular_bytes(f, cap)
    if err:
        return None, None, f"refusing to overwrite {rel}: {err}"
    if st is None or data is None:
        return {}, None, None
    file_mode = _stat.S_IMODE(st.st_mode)
    try:
        parsed = json.loads(data)
    except (ValueError, RecursionError):
        return None, None, f"refusing to overwrite invalid JSON in {rel}"
    if not isinstance(parsed, dict):
        return None, None, f"refusing to overwrite non-object JSON in {rel}"
    return parsed, file_mode, None


def tree_cfg(path: str, text: str, *, source: DashDataSource | None = None) -> dict[str, Any]:
    """Save to repo: write the main checkout's .greenlight/config.json when it has one, else the legacy .greenlight.json."""
    from _gl import repo_config, state_io  # noqa: PLC0415

    _, w = resolve("tree", tree, source=source)(path)
    if not w.get("isMainWorktree"):
        return {"error": "only a repo's main checkout holds .greenlight.json"}
    if _is_bare_repo(path):
        return {"error": "this is a bare clone, with no working tree to hold .greenlight.json"}
    try:
        o = json.loads(text)
    except (ValueError, RecursionError):
        o = None
    if not isinstance(o, dict):
        return {"error": "not a JSON object"}
    if "look_edits" not in o and isinstance(o.get("look"), dict) and any(m in o["look"] for m in repo_config.MODES):
        # an older app's whole look: your private colors are in it, and in Light its dark half is the light one
        return {"error": "this version of the app can't save colors without changing the repo's others: update Greenlight, then save again"}
    gl_dir = Path(path) / ".greenlight"
    if gl_dir.is_symlink():
        return {"error": f"refusing to overwrite symlink {repo_config.FILE}"}
    rel = repo_config.save_file(path)
    cap = repo_config.CAP
    f = Path(path) / rel
    on_disk, file_mode, err = _read_existing_cfg_for_write(f, path, rel, cap)
    if err or on_disk is None:
        return {"error": err or f"refusing to overwrite {rel}"}
    obj = _cfg_write_obj(o, on_disk, repo_cfg(path) or {})
    encoded = json.dumps(obj, indent=2) + "\n"
    if len(encoded.encode()) > cap:
        return {"error": f"{rel} must be {cap // 1024} KB or less"}
    state_io.atomic_write_text(f, encoded, mode=file_mode)
    return {"ok": True, "cfg": repo_cfg(path) or {}, "file": rel}


def main_of(path: str) -> str | None:
    import ade_common  # noqa: PLC0415

    return ade_common.git_roots(path)[1] or None


def hook(cmd: str, path: str) -> str | None:
    import trust  # noqa: PLC0415

    return trust.run_hook(cmd, path)


def _launch_available(
    launch: Any,
    agent: str,
    pick: Any = None,
    fallback_order: Any = None,
    defer_agent: Any = None,
    verifier: Any = None,
    local: bool = True,
    *,
    source: DashDataSource | None = None,
) -> tuple[Any, Any]:
    return resolve("_launch_with_login", _launch_with_login, source=source)(
        launch, agent, pick, fallback_order, defer_agent, verifier, local
    )[:2]


def _launch_chain(
    agent: str,
    pick: Any,
    fallback_order: Any,
    defer_agent: Any,
    verifier: Any,
    *,
    source: DashDataSource | None = None,
) -> list[Any]:
    import fullsend  # noqa: PLC0415
    import harness  # noqa: PLC0415

    chain = resolve("workspace_chain", _default_workspace_chain, source=source)(pick or (harness.canonical(agent), None, None))
    if fallback_order:
        ranks = {name: i for i, name in enumerate(fallback_order)}
        ordered = sorted(
            chain[1:] if pick else chain,
            key=lambda item: (item[0] == defer_agent, ranks.get(item[0], len(ranks))),
        )
        chain = [chain[0], *ordered] if pick else ordered
    if verifier is not None:
        chain = fullsend.verifier_candidates(verifier, chain)
    return chain


def _launch_with_login(
    launch: Any,
    agent: str,
    pick: Any = None,
    fallback_order: Any = None,
    defer_agent: Any = None,
    verifier: Any = None,
    local: bool = True,
    *,
    source: DashDataSource | None = None,
) -> tuple[str | None, Any, str | None]:
    import harness  # noqa: PLC0415
    import subscriptions  # noqa: PLC0415

    chain = _launch_chain(agent, pick, fallback_order, defer_agent, verifier, source=source)
    if verifier is not None and not chain:
        return None, {"error": "Choose a verifier model different from the Full send model."}, None
    ready, skips = harness.subscription_eligible(chain, record=True, local=local)
    error = harness.none_ready(skips)
    for i, (keyed, model, effort) in enumerate(ready):
        engine, sub = subscriptions.split(keyed)
        try:
            result = launch(engine, model, effort, retry=i > 0, **({"subscription": sub} if sub != "default" else {}))
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
            error = str(e)[:300]
            failure = str(e).removeprefix("orca agent launch: ")
            why = harness.fallback_reason(failure, missing=isinstance(e, FileNotFoundError))
            if why == "rate_limit":
                harness.record_limit(keyed, failure, model=model)
                ready[i + 1 :], _ = harness.order_by_availability(ready[i + 1 :])
            if not why or i + 1 == len(ready):
                break
            next_keyed, next_model, _ = ready[i + 1]
            next_engine = subscriptions.split(next_keyed)[0]
            harness.emit_fallback(engine, next_engine, next_model, why)
        else:
            return engine, result, sub
    return None, {"error": error}, None


def _tree_new_launch(
    call: Any,
    w: dict[str, Any],
    new: str,
    wid: str | None,
    goal: str,
    gate: dict[str, Any] | None,
    *,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    import greenlight  # noqa: PLC0415
    import lifestage  # noqa: PLC0415
    from orch.briefs import with_test_rig_safety  # noqa: PLC0415
    from prompt_store import PUSH_RULE, launch_flags  # noqa: PLC0415

    agent = (greenlight.CONFIG.get("agents") or ["claude"])[0]
    prompt = with_test_rig_safety(
        goal
        + (gate or {}).get("brief", "")
        + PUSH_RULE
        + f"\n\nIf you implement code, run its tests with `python3 {Path(lifestage.__file__).resolve()} selftest -- <the test command>` "
        "in this worktree before opening a draft PR, so the self-test is on record."
    ) if goal else ""
    if greenlight.is_local(w):
        def launch(engine: str, model: Any, effort: Any, **kw: Any) -> Any:
            return importlib.import_module("ade_basement").launch(
                new,
                engine,
                prompt,
                **{k: v for k, v in (("model", model), ("effort", effort), ("subscription", kw.get("subscription"))) if v},
            )

        return _launch_available(launch, agent, source=source)[1]
    if not wid:
        found: dict[str, Any] = next(
            (x for x in call("worktree", "ps", "--limit", "10000")["worktrees"] if x.get("path") == new and x.get("repoId") == w["repoId"]),
            {},
        )
        wid = found.get("worktreeId") or found.get("id")
    if not wid:
        return {"warn": "The workspace was made, but its ID couldn't be found; no agent started"}

    def launch_remote(engine: str, model: Any, effort: Any, **kw: Any) -> Any:
        return call(
            "agent",
            "launch",
            "--agent",
            engine,
            "--worktree",
            f"id:{wid}",
            *(["--prompt", prompt] if goal else []),
            *launch_flags((engine, model, effort)),
            *(["--subscription", kw["subscription"]] if kw.get("subscription") else []),
        )

    return _launch_available(launch_remote, agent, local=False, source=source)[1]


def _finish_tree_new_agent(
    call: Any,
    w: dict[str, Any],
    new: str,
    wid: str | None,
    goal: str,
    gate: dict[str, Any] | None,
    out: dict[str, Any],
    *,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    import lifestage  # noqa: PLC0415

    r = _tree_new_launch(call, w, new, wid, goal, gate, source=source)
    warn = r.get("warn")
    if not warn and r.get("waiting") == "trust":
        warn = r.get("status") or "sent, waiting on a trust prompt"
        out["waiting"] = "trust"
    elif not warn and r.get("error"):
        warn = f"The workspace was made, but its agent didn't start: {str(r['error'])[:200]}"
    if warn:  # beside the create's own: a git hook that failed
        out["warn"] = f"{out['warn']}. {warn}" if out.get("warn") else warn
    if gate:
        lifestage.save("preflight", new, gate["record"])
    if s := (r.get("terminal") or {}).get("session"):
        out["session"] = s
    return out


def tree_new(path: str, o: dict[str, Any], *, source: DashDataSource | None = None) -> dict[str, Any]:
    """The sidebar's New workspace: branch ``name`` off ``base``, optional setup hook, then launch default agent."""
    from dash_rpc.admin import paused  # noqa: PLC0415

    name, base = str(o.get("name") or "").strip(), str(o.get("base") or "").strip()
    if not BRANCH_RE.fullmatch(name) or ".." in name or base and (not BRANCH_RE.fullmatch(base) or ".." in base):
        return {"error": "a branch name is letters, digits, and . _ - /"}
    goal = str(o.get("goal") or "").strip()[:500]
    gate = resolve("preflight", _default_preflight, source=source)(goal, "", o) if o.get("agent") and goal else None
    if gate and gate["pause"]:
        return paused(gate)
    call, w = resolve("tree", tree, source=source)(path)
    args = [
        "worktree", "create", "--repo", f"id:{w['repoId']}", "--name", name,
        *(["--base-branch", base] if base else []),
        *(["--comment", goal] if goal else []),
        *page_hooks(call),
    ]
    res = call(*args)
    made = res.get("worktree") or {}
    if not made.get("path"):
        made = next(
            (
                x
                for x in call("worktree", "ps", "--limit", "10000")["worktrees"]
                if x.get("repoId") == w["repoId"]
                and ((b := (x.get("branch") or "").removeprefix("refs/heads/")) == name or b.endswith("/" + name))
            ),
            {},
        )
    new, wid = made.get("path"), made.get("worktreeId") or made.get("id")
    if not new:
        return {"error": "the worktree was made but its folder didn't come back; refresh the sidebar"}
    cmd = (resolve("repo_cfg", repo_cfg, source=source)(resolve("main_of", main_of, source=source)(path)) or {}).get("setup")
    out: dict[str, Any] = {"ok": True, "path": new, "repo": path, **({"warn": res["warn"]} if res.get("warn") else {})}
    if isinstance(cmd, str) and o.get("setup") and o["setup"] == cmd and (err := hook(cmd, new)):
        return {**out, "warn": ". ".join(filter(None, [out.get("warn"), f"Setup failed ({err}); no agent started"]))}
    if o.get("agent"):
        return _finish_tree_new_agent(call, w, new, wid, goal, gate, out, source=source)
    return out


def _untracked_patch(rel: str, mode: str, raw: bytes) -> tuple[int, str]:
    lines = raw.split(b"\n")
    if raw.endswith(b"\n"):
        lines.pop()
    n = len(lines)
    body = "".join(f"+{ln.decode('utf-8', errors='replace')}\n" for ln in lines)
    no_nl = "\\ No newline at end of file\n" if not raw.endswith(b"\n") else ""
    rng = "1" if n == 1 else f"1,{n}"
    return n, f"diff --git a/{rel} b/{rel}\nnew file mode {mode}\n--- /dev/null\n+++ b/{rel}\n@@ -0,0 +{rng} @@\n{body}{no_nl}"


def _untracked_diff(root: Path, rel: str, want_patch: bool) -> tuple[str, str, str]:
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


def tree_diff(path: str, mode: str) -> dict[str, Any]:
    git = lambda *a: subprocess.run(["git", "-C", path, "-c", "core.quotepath=false", *a], capture_output=True, text=True, errors="replace", timeout=30)
    base, label = "HEAD", "HEAD"
    if mode == "branch":
        base, ref, remote = _branch_base(path, git)
        if not base:
            if _is_bare_repo(path, git):
                return {"error": _BARE_DIFF_ERROR}
            return {"error": "no origin/HEAD, main, master or develop to compare with"}
        label = _branch_base_label(ref, remote, git)
    elif git("rev-parse", "--verify", "-q", "HEAD").returncode:  # no commit yet: against nothing, git's empty tree
        base = git("hash-object", "-t", "tree", "/dev/null").stdout.strip() or "HEAD"
    num = git("diff", "--numstat", base)
    if num.returncode and _is_bare_repo(path, git):
        return {"error": _BARE_DIFF_ERROR}
    if num.returncode:
        return {"error": (num.stderr.strip() or "not a git checkout")[:200]}
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_patch = pool.submit(lambda: git("diff", "--src-prefix=a/", "--dst-prefix=b/", "--no-color", "--no-ext-diff", base).stdout)
        f_ns = pool.submit(lambda: git("diff", "--name-status", base).stdout)
        f_ls = pool.submit(lambda: git("ls-files", "-z", "--others", "--exclude-standard").stdout)
        f_head = pool.submit(lambda: git("rev-parse", "--verify", "-q", "HEAD").stdout.strip()[:40])
        patch_parts = [f_patch.result()]
        ns_out, ls_out, head = f_ns.result(), f_ls.result(), f_head.result()
    patch_len = len(patch_parts[0])
    files = [[f, a, d] for a, d, f in (line.split("\t", 2) for line in num.stdout.splitlines())]
    kind = {x[-1]: x[0][0] for x in (line.split("\t") for line in ns_out.splitlines()) if len(x) > 1}
    root = Path(path)
    for f in [x for x in ls_out.split("\0") if x][:100]:
        a, d, chunk = _untracked_diff(root, f, patch_len <= DIFF_CAP)
        files.append([f, a, d])
        kind[f] = "U"
        if chunk:
            patch_parts.append(chunk)
            patch_len += len(chunk)
    patch = "".join(patch_parts)
    renamed = lambda f: re.sub(r"\{[^{}]* => ([^{}]*)\}", r"\1", f).split(" => ")[-1].replace("//", "/")  # noqa: E731
    identity = json.dumps([mode, base, label, head, files, ns_out, patch]).encode()
    comparison = mode + ":" + hashlib.sha256(identity).hexdigest()
    return {
        "comparison": comparison,
        "mode": mode,
        "base": label,
        "head": head,
        "files": files,
        "status": [kind.get(f) or kind.get(renamed(f), "M") for f, _, _ in files],
        "patch": patch[:DIFF_CAP],
        "cut": len(patch) > DIFF_CAP,
    }


def _agent_term(w: dict[str, Any], ag: dict[str, Any] | None) -> str | None:
    import greenlight  # noqa: PLC0415

    pane = (ag or {}).get("paneKey")
    terms = [
        t
        for t in greenlight.orca("terminal", "list", "--limit", "10000")["terminals"]
        if t.get("worktreeId") == w["worktreeId"]
        and (f'{t.get("tabId")}:{t.get("leafId")}' == pane if pane else t.get("agentIdentity"))
    ]
    return max(terms, key=lambda t: t.get("lastOutputAt") or 0)["handle"] if terms else None


def _notes_build(w: dict[str, Any], ag: dict[str, Any]) -> None:
    import greenlight  # noqa: PLC0415
    import ws_state  # noqa: PLC0415

    with contextlib.suppress(Exception):
        row = resolve("_scanned_row_for", _scanned_row_for)(worktree_id=w["worktreeId"])
        agent = greenlight.canonical_agent(ag.get("agentType"))
        if row and agent and (row.get("next") or {}).get("step") == "verified":
            ws_state.record_activity(
                row.get("card") or row["name"],
                ws_state.started_line("notes", agent, "notes"),
                kind="attempt",
                step="verified",
                sha=(row.get("mr") or {}).get("sha") or "",
                agent=agent,
                role="build",
            )


def review_feedback(path: str, text: str, comparison: str, *, source: DashDataSource | None = None) -> dict[str, Any]:
    mode = comparison.partition(":")[0]
    diff_fn = resolve("tree_diff", tree_diff, source=source)
    if mode not in ("head", "branch") or diff_fn(path, mode).get("comparison") != comparison:
        return {"error": "The diff changed. Review the current lines before sending", "stale": True}
    if len(text) > FEEDBACK_MAX:
        return {"error": "Send fewer than 8,000 characters at a time"}
    return feedback(path, text, source=source)


def feedback(path: str, text: str, *, source: DashDataSource | None = None) -> dict[str, Any]:
    import greenlight  # noqa: PLC0415
    from prompt_store import _strip_ctrl  # noqa: PLC0415

    lines = [" ".join(str(_strip_ctrl(ANSI_RE.sub("", x))).split()) for x in str(text or "").splitlines()]
    lines = [x for x in lines if x]
    if not lines:
        return {"error": "no notes to send"}
    n = sum(x.startswith("- ") for x in lines) or 1
    live_fn = resolve("live_agents", _default_live_agents, source=source)
    w, ag = next(((w, ag) for w, ag in live_fn().values() if w.get("path") == path and not w.get("isArchived")), (None, None))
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
        greenlight.orca("terminal", "send", "--terminal", h, "--text", " ".join(lines)[:FEEDBACK_MAX], "--enter")
        _notes_build(w, ag)
        hf = greenlight.history_file(w["displayName"])
        hf.parent.mkdir(parents=True, exist_ok=True)
        with hf.open("a") as f:
            f.write(f"- {time.strftime('%Y-%m-%d %H:%M')} you sent its agent {n} review note{'s' * (n != 1)} from the Diff\n")
        return {"ok": True, "via": "pane", "queued": state == "working", "notes": n}
    run_fn = resolve("run", _default_run, source=source)
    r = run_fn(w["displayName"], "\n".join(lines)[:FEEDBACK_MAX], worktree_id=w["worktreeId"], kind="review", source="notes")
    return {**r, "via": "launch", "notes": n} if r.get("ok") else r


def tree_hold(path: str, on: bool, *, source: DashDataSource | None = None) -> dict[str, Any]:
    import greenlight  # noqa: PLC0415

    _, w = resolve("tree", tree, source=source)(path)
    goal = " ".join((w.get("comment") or "").split())
    if on and not greenlight.HOLD_RE.search(goal):
        goal = f"{goal[:493].rstrip()} (hold)".strip()
    elif not on:
        goal = " ".join(re.sub(r"\(\s*\)", "", greenlight.HOLD_RE.sub("", goal)).split())
    goal = goal[:500]
    return {**resolve("tree_goal", tree_goal, source=source)(path, goal), "goal": goal, "hold": bool(greenlight.HOLD_RE.search(goal))}


def tree_tell(path: str, raw: str) -> dict[str, Any]:
    """"Tell me when" on a workspace: {"when": agent|ci|merge, "note", "mr"?: {project, ref, forge?, web_url|host}} asks, {"cancel": task id} takes it back."""
    import tasks  # noqa: PLC0415

    try:
        o = json.loads(raw)
    except ValueError:
        o = None
    if not isinstance(o, dict):
        raise ValueError("invalid tell payload")
    if gone := o.get("cancel"):
        tasks.cancel_tell(str(gone))
        asked, rev = tasks.asked_state()
        return {"ok": True, "cancelled": True, "asked": asked, "asked_rev": rev}
    when = o.get("when")
    note = o.get("note", "")
    if not isinstance(when, str) or not isinstance(note, str):
        raise ValueError("invalid tell payload")
    expected_mr: dict[str, Any] | None = None
    if when in ("ci", "merge"):
        raw_mr = o.get("mr")
        if not isinstance(raw_mr, dict):
            raise ValueError("missing MR target — refresh and try again")
        expected_mr = raw_mr
    elif "mr" in o and o["mr"] is not None:
        raise ValueError("invalid tell payload")
    tasks.ask_to_be_told(path, when, note, expected_mr=expected_mr)
    asked, rev = tasks.asked_state()
    return {"ok": True, "cancelled": False, "asked": asked, "asked_rev": rev}


def tree_back(raw: str) -> dict[str, Any]:
    """Center's "since you were last here": what changed on this host; "seen" makes now the last visit."""
    import brief  # noqa: PLC0415

    s = raw.strip()
    if s.startswith("{"):
        try:
            o = json.loads(s)
        except ValueError as exc:
            raise ValueError("invalid back payload") from exc
        if not isinstance(o, dict) or o.get("op") != "look":
            raise ValueError("invalid back payload")
        return {
            "ok": True,
            **brief.coming_back(
                seen=False,
                paths=o.get("paths") if isinstance(o.get("paths"), list) else None,
                repos=o.get("repos") if isinstance(o.get("repos"), list) else None,
                dirs=o.get("dirs") if isinstance(o.get("dirs"), list) else None,
            ),
        }
    return {"ok": True, **brief.coming_back(seen=s == "seen")}


def listeners(lsof: str) -> dict[int, tuple[str, set[int]]]:
    out: dict[int, tuple[str, set[int]]] = {}
    pid, cmd = None, ""
    for line in lsof.splitlines():
        if line[:1] == "p":
            pid, cmd = int(line[1:]), ""
        elif line[:1] == "c":
            cmd = line[1:]
        elif line[:1] == "n" and pid and (port := line.rpartition(":")[2]).isdigit():
            out.setdefault(pid, (cmd, set()))[1].add(int(port))
    return out


def under(pairs: list[tuple[int, int]], roots: list[int]) -> set[int]:
    kids: dict[int, list[int]] = {}
    seen, todo = set(), list(roots)
    for p, pp in pairs:
        kids.setdefault(pp, []).append(p)
    while todo:
        p = todo.pop()
        if p not in seen:
            seen.add(p)
            todo += kids.get(p, [])
    return seen


def ports(path: str) -> list[tuple[int, str]]:
    import external  # noqa: PLC0415

    tmux_map = external.tmux_roots()
    roots = [pid for pid, cwd in tmux_map.items() if cwd == path or cwd.startswith(path + "/")]
    if not roots:
        return []
    pids = under(external.ps_pairs(), roots)
    ordered = sorted(pids)
    found: set[tuple[int, str]] = set()
    for i in range(0, len(ordered), 256):
        pid_arg = ",".join(str(p) for p in ordered[i : i + 256])
        lsof_out = subprocess.run(
            ["lsof", "-b", "-w", "-nP", "-a", "-iTCP", "-sTCP:LISTEN", "-Fpcn", "-p", pid_arg],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
        found.update((p, c[:40]) for pid, (c, ps) in listeners(lsof_out).items() if pid in pids for p in ps)
    return sorted(found)


def _call_frame(fn: Any, default_fn: Any, *args: Any, active_frame: Any, explicit_frame: bool) -> Any:
    if explicit_frame or fn is default_fn:
        return fn(*args, frame=active_frame)
    return fn(*args)


def trees_payload(
    listings: dict[str, Any] | None = None,
    listed_at: float | None = None,
    *,
    frame: Any = None,
    board: dict[str, Any] | None = None,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    """The Basement's sidebar: every worktree with its live agent and greenlight's state, tmux panes, usage."""
    import greenlight  # noqa: PLC0415
    import harness  # noqa: PLC0415

    at = time.time() if listed_at is None else listed_at
    failed: list[str] = []
    explicit_frame = frame is not None
    with bind_source(source):
        active_frame = frame if frame is not None else _default_display_frame(source=source)
        trees_fn = resolve("trees", trees)
        add_resume_fn = resolve("add_resume", add_resume)
        ts = _call_frame(trees_fn, trees, failed, listings, active_frame=active_frame, explicit_frame=explicit_frame)
        tmux_ok = _call_frame(
            add_resume_fn, add_resume, ts, [(w["path"], {"state": w["agent"]}) for w in ts],
            active_frame=active_frame, explicit_frame=explicit_frame,
        )
        bp_fn = resolve("basement_panes", basement_panes)
        pe_fn = resolve("pane_events", pane_events)
        rh_fn = resolve("repo_hosts", _default_repo_hosts)
        if board is not None and frame is not None:
            ug, hm = board["usage"], board.get("hostMetrics")
            bp = active_frame.pane_states if active_frame.pane_states is not None else bp_fn(active_frame.tmux[0])
            rh, pe = rh_fn(ts), pe_fn()
            sf = {k: board[k] for k in ("ts", "scanned", "scan_error") if k in board}
        else:
            ug_fn = resolve("usage_now", _default_usage_now)
            hm_fn = resolve("host_metrics_now", _default_host_metrics_now)
            sf_fn = resolve("scan_facts", _default_scan_facts)
            reuse_bp = active_frame.pane_states if (bp_fn is basement_panes and active_frame.pane_states is not None) else None
            bp_listing = active_frame.listed_panes if (bp_fn is basement_panes and active_frame.listed_panes is not None) else None
            with ThreadPoolExecutor(max_workers=4) as pool:
                f_bp = None if reuse_bp is not None else pool.submit(
                    contextvars.copy_context().run, bp_fn, *(() if bp_listing is None else (bp_listing,))
                )
                f_rh = pool.submit(contextvars.copy_context().run, rh_fn, ts)
                f_ug = pool.submit(contextvars.copy_context().run, ug_fn)
                f_hm = pool.submit(contextvars.copy_context().run, hm_fn)
                sf, pe = sf_fn(), pe_fn()
                bp = reuse_bp if f_bp is None else f_bp.result()
                rh, ug, hm = f_rh.result(), f_ug.result(), f_hm.result()
    return {
        "trees": ts,
        "listOk": tmux_ok and not failed,
        "listedAt": at,
        "panes": bp,
        "repoHosts": rh,
        "agents": harness.uncapped_first(greenlight.CONFIG.get("agents") or greenlight.DEFAULT_AGENTS),
        "usage": ug,
        **({"hostMetrics": hm} if hm else {}),
        **({"pane_events": pe} if pe else {}),
        **sf,
    }
