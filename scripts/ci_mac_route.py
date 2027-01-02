#!/usr/bin/env python3
"""Dynamic capacity-aware routing for macOS GitHub Actions jobs across self-hosted Macs and hosted xcode-27.

Subcommands:
  route                  Query online self-hosted macOS runners (via RUNNERS_READ_TOKEN) and print `mac_routes=<json>`
                         for GITHUB_OUTPUT. Falls back cleanly to `xcode-27` for forks, missing tokens, or API errors.
  with-lock <gui|ios> -- <cmd...>
                         Hold tryout.py's desktop/simulator slot lock (CI priority) while running a self-hosted job.
"""
from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402

HOSTED = "xcode-27"
SELF_GUI = ["self-hosted", "macOS", "mac-gui"]
SELF_HEADLESS = ["self-hosted", "macOS", "mac-headless"]
_SELF_GUI_LABELS = frozenset(lab.lower() for lab in SELF_GUI)
_SELF_HEADLESS_LABELS = frozenset(lab.lower() for lab in SELF_HEADLESS)
NATIVE_SHARDS = ("multi", "floors", "settings")
IPHONE_SHARDS = ("remaining", "live", "board", "chief", "pair-and-answer", "unit")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_LINK_NEXT_RE = re.compile(r'<([^>]+)>;\s*rel="next"')
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def default_routes() -> dict[str, Any]:
    """All-hosted fallback routes (used for forks, missing token, API failures, or no eligible local Macs)."""
    return {
        "swift": HOSTED,
        "build": HOSTED,
        "native": dict.fromkeys(NATIVE_SHARDS, HOSTED),
        "iphone": dict.fromkeys(IPHONE_SHARDS, HOSTED),
    }


def _labels_of(runner: dict[str, Any]) -> set[str]:
    raw = runner.get("labels")
    if not isinstance(raw, list):
        return set()
    out: set[str] = set()
    for item in raw:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            out.add(item["name"].lower())
        elif isinstance(item, str):
            out.add(item.lower())
    return out


def _count_macs(runners: list[Any], *, include_busy: bool = False) -> tuple[int, int, int]:
    """Return `(gui_only, headless_only, both)` counts of eligible online self-hosted macOS runners."""
    gui_only = headless_only = both = 0
    for r in runners:
        if not isinstance(r, dict):
            continue
        os_name = r.get("os")
        if not isinstance(os_name, str) or os_name.lower() != "macos":
            continue
        if r.get("status") != "online" or not isinstance(r.get("busy"), bool) or (r["busy"] and not include_busy):
            continue
        labs = _labels_of(r)
        has_gui, has_headless = labs >= _SELF_GUI_LABELS, labs >= _SELF_HEADLESS_LABELS
        if has_gui and has_headless:
            both += 1
        elif has_gui:
            gui_only += 1
        elif has_headless:
            headless_only += 1
    return gui_only, headless_only, both


def _plan_native(
    avail_gui_only: int,
    avail_both: int,
    *,
    online_gui: int,
    gui_queue_busy: bool,
    want_native: bool,
) -> tuple[dict[str, Any], int, int]:
    """Assign native-ui shards longest-first, with at most 1 bounded local queue slot when >=2 gui Macs are online."""
    native: dict[str, Any] = dict.fromkeys(NATIVE_SHARDS, HOSTED)
    if not want_native:
        return native, avail_both, 0
    queue_allowance = 1 if online_gui >= 2 and not gui_queue_busy else 0
    assigned = 0
    for shard in NATIVE_SHARDS:
        if avail_gui_only > 0:
            avail_gui_only -= 1
        elif avail_both > 0:
            avail_both -= 1
        elif queue_allowance > 0:
            queue_allowance -= 1
        else:
            break
        native[shard] = list(SELF_GUI)
        assigned += 1
    return native, avail_both, assigned


def plan_routes(
    runners: list[Any],
    *,
    want_app: bool = True,
    want_native: bool = True,
    want_iphone: bool = False,
    selected: set[str] | None = None,
    queued_gui: int = 0,
    queued_headless: int = 0,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Assign self-hosted macOS runners with bounded queueing and cross-run queued-job awareness."""
    routes = default_routes()
    gui_only, headless_only, both = _count_macs(runners)
    online_gui_only, online_headless_only, online_both = _count_macs(runners, include_busy=True)
    idle_gui, idle_headless = gui_only + both, headless_only + both
    online_gui, online_headless = online_gui_only + online_both, online_headless_only + online_both

    # Reserve existing queued demand from both pools before assigning new work: dedicated Macs first, then dual Macs.
    q_gui, q_headless = max(0, queued_gui), max(0, queued_headless)
    avail_gui_only = max(0, gui_only - q_gui)
    avail_headless_only = max(0, headless_only - q_headless)
    q_gui_overflow = max(0, q_gui - gui_only)
    q_headless_overflow = max(0, q_headless - headless_only)
    avail_both = max(0, both - q_gui_overflow - q_headless_overflow)

    gui_queue_busy = q_gui > 0 or (online_both > 0 and q_headless_overflow > 0)
    headless_queue_busy = q_headless > 0 or (online_both > 0 and q_gui_overflow > 0)

    native, both_left, assigned_native = _plan_native(
        avail_gui_only, avail_both, online_gui=online_gui, gui_queue_busy=gui_queue_busy, want_native=want_native,
    )
    routes["native"] = native

    # Assign headless jobs (swift first, then longest selected iPhone shards) from remaining headless + dual slots.
    headless_slots = avail_headless_only + both_left
    if want_app and headless_slots > 0:
        routes["swift"] = list(SELF_HEADLESS)
        headless_slots -= 1

    # Build and test routing run separately, after their own prerequisites.
    # Prioritize expensive selected suites, including single-suite PRs.
    assigned_iphone = 0
    if want_iphone:
        # Only a dedicated iPhone dispatch can queue 1 job behind >=2 busy Macs when nothing is already queued locally.
        if not headless_slots and not (want_app or want_native) and not headless_queue_busy and online_headless >= 2:
            headless_slots = 1
        if headless_slots and selected is None:
            routes["build"] = list(SELF_HEADLESS)
        for shard in IPHONE_SHARDS:
            if not selected or shard not in selected:
                continue
            if assigned_iphone >= headless_slots:
                break
            routes["iphone"][shard] = list(SELF_HEADLESS)
            assigned_iphone += 1

    summary = {
        "idle_gui": idle_gui,
        "idle_headless": idle_headless,
        "queued_gui": q_gui,
        "queued_headless": q_headless,
        "native_self": assigned_native,
        "swift_self": int(routes["swift"] != HOSTED),
        "iphone_self": assigned_iphone,
    }
    return routes, summary


def partition_iphone_matrix(
    matrix_entries: list[dict[str, Any]], routes: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split selected iPhone matrix entries into self-hosted and hosted pools so each pool keeps its own cap."""
    self_entries: list[dict[str, Any]] = []
    hosted_entries: list[dict[str, Any]] = []
    iphone_routes = routes.get("iphone") if isinstance(routes, dict) else None
    for entry in matrix_entries:
        shard = entry.get("shard") if isinstance(entry, dict) else None
        if isinstance(shard, str) and isinstance(iphone_routes, dict) and iphone_routes.get(shard, HOSTED) != HOSTED:
            self_entries.append(entry)
        else:
            hosted_entries.append(entry)
    return self_entries, hosted_entries


def _validate_api_origin(api_url: str) -> tuple[str, str]:
    parsed = urllib.parse.urlsplit(api_url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host:
        return parsed.scheme, parsed.netloc
    if parsed.scheme == "http" and host in _LOOPBACK_HOSTS:
        return parsed.scheme, parsed.netloc
    raise ValueError("unsupported API URL scheme or host")


def _next_page_url(link_header: str | None, expected_origin: tuple[str, str]) -> str | None:
    if not link_header:
        return None
    m = _LINK_NEXT_RE.search(link_header)
    if not m:
        return None
    candidate = m.group(1)
    parsed = urllib.parse.urlsplit(candidate)
    if (parsed.scheme, parsed.netloc) != expected_origin:
        return None
    return candidate


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward Bearer tokens across HTTP 3xx redirects."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


def fetch_runners(
    api_url: str, repo: str, token: str, *, timeout: float = 10.0, max_pages: int = 10,
) -> list[Any]:
    """Fetch repository self-hosted runners from the GitHub REST API, following same-origin pagination."""
    if not _REPO_RE.fullmatch(repo):
        raise ValueError("invalid repository name")
    origin = _validate_api_origin(api_url)
    url: str | None = f"{api_url.rstrip('/')}/repos/{repo}/actions/runners?per_page=100"
    all_runners: list[Any] = []
    seen_urls: set[str] = set()
    seen_ids: set[int] = set()
    for _ in range(max_pages):
        if not url or url in seen_urls:
            break
        seen_urls.add(url)
        data, link = _get_json(url, token, timeout=timeout)
        next_url = _next_page_url(link, origin)
        page = data.get("runners") if isinstance(data, dict) else None
        if isinstance(page, list):
            for entry in page:
                rid = entry.get("id") if isinstance(entry, dict) else None
                if isinstance(rid, int) and not isinstance(rid, bool):
                    if rid in seen_ids:
                        continue
                    seen_ids.add(rid)
                all_runners.append(entry)
        url = next_url
    return all_runners


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes")


def _get_json(url: str, token: str, *, timeout: float = 10.0) -> tuple[Any, str | None]:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    req = urllib.request.Request(url, headers=headers)  # noqa: S310 - caller validates origin
    with _OPENER.open(req, timeout=timeout) as resp:  # noqa: S310 - caller validates origin
        return json.loads(resp.read().decode("utf-8")), resp.headers.get("Link")


def _remaining_timeout(deadline: float, per_call: float) -> float:
    return min(per_call, deadline - time.monotonic())


def _collect_active_run_ids(
    base: str,
    repo: str,
    token: str,
    *,
    exclude_run_id: int | None,
    timeout: float,
    deadline: float,
    max_runs: int,
) -> tuple[list[int], bool]:
    run_ids: list[int] = []
    seen: set[int] = set()
    for status in ("in_progress", "queued"):
        rem = _remaining_timeout(deadline, timeout)
        if rem <= 0:
            return run_ids, True
        try:
            data, _ = _get_json(
                f"{base}/repos/{repo}/actions/workflows/tests.yml/runs?status={status}&per_page={max_runs}",
                token,
                timeout=rem,
            )
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 429):
                return run_ids, True
            continue
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError):
            continue
        runs = data.get("workflow_runs") if isinstance(data, dict) else None
        if not isinstance(runs, list):
            continue
        for entry in runs:
            rid = entry.get("id") if isinstance(entry, dict) else None
            if not isinstance(rid, int) or isinstance(rid, bool) or rid == exclude_run_id or rid in seen:
                continue
            seen.add(rid)
            run_ids.append(rid)
            if len(run_ids) >= max_runs:
                return run_ids, False
    return run_ids, False


def fetch_queued_mac_demand(
    api_url: str,
    repo: str,
    token: str,
    *,
    exclude_run_id: int | None = None,
    timeout: float = 4.0,
    total_timeout: float = 10.0,
    max_runs: int = 12,
) -> tuple[int, int]:
    """Count already-queued self-hosted macOS jobs across other active tests.yml runs."""
    if not token or not _REPO_RE.fullmatch(repo):
        return 0, 0
    _validate_api_origin(api_url)
    base = api_url.rstrip("/")
    deadline = time.monotonic() + max(0.1, total_timeout)
    run_ids, stopped = _collect_active_run_ids(
        base, repo, token, exclude_run_id=exclude_run_id, timeout=timeout, deadline=deadline, max_runs=max_runs,
    )
    if stopped:
        return 0, 0
    queued_gui = queued_headless = 0
    for rid in run_ids:
        rem = _remaining_timeout(deadline, timeout)
        if rem <= 0:
            break
        try:
            data, _ = _get_json(f"{base}/repos/{repo}/actions/runs/{rid}/jobs?per_page=100", token, timeout=rem)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 429):
                break
            continue
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError):
            continue
        jobs = data.get("jobs") if isinstance(data, dict) else None
        if not isinstance(jobs, list):
            continue
        for job in jobs:
            if not isinstance(job, dict) or job.get("status") != "queued":
                continue
            labs = _labels_of(job)
            if labs >= _SELF_GUI_LABELS:
                queued_gui += 1
            elif labs >= _SELF_HEADLESS_LABELS:
                queued_headless += 1
    return queued_gui, queued_headless


def _safe_queued_demand(api_url: str, repo: str, token: str, run_id_raw: str) -> tuple[int, int]:
    """Fail-open wrapper around fetch_queued_mac_demand so transient API errors never break routing."""
    if not token:
        return 0, 0
    exclude = int(run_id_raw) if run_id_raw.isdigit() else None
    try:
        return fetch_queued_mac_demand(api_url, repo, token, exclude_run_id=exclude)
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError):
        return 0, 0


def _parse_iphone_matrix(raw: str | None) -> list[dict[str, Any]] | None:
    if not raw:
        return None
    parsed = json.loads(raw)
    if not isinstance(parsed, list) or not all(isinstance(e, dict) and isinstance(e.get("shard"), str) for e in parsed):
        raise ValueError("invalid IPHONE_MATRIX")
    return parsed


def cmd_route() -> int:
    """Compute mac_routes (and partitioned iPhone matrices) for GITHUB_OUTPUT; never fail on API errors."""
    same_repo = _env_bool("SAME_REPO", False)
    token = (os.environ.get("RUNNERS_READ_TOKEN") or "").strip()
    gh_token = (os.environ.get("GH_TOKEN") or "").strip()
    repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    api_url = (os.environ.get("GITHUB_API_URL") or "https://api.github.com").strip()
    run_id_raw = (os.environ.get("GITHUB_RUN_ID") or "").strip()
    want_app = _env_bool("WANT_APP", True)
    want_native = _env_bool("WANT_NATIVE", True)
    want_iphone = _env_bool("WANT_IPHONE", False)
    matrix_raw = (os.environ.get("IPHONE_MATRIX") or "").strip()
    matrix_entries: list[dict[str, Any]] | None = None
    with contextlib.suppress(ValueError, TypeError):
        matrix_entries = _parse_iphone_matrix(matrix_raw)

    routes, summary = plan_routes([], want_app=False, want_native=False, want_iphone=False)
    if not same_repo:
        reason = "same-repo disabled"
    elif not (want_app or want_native or want_iphone):
        reason = "no mac jobs"
    elif not token:
        reason = "no RUNNERS_READ_TOKEN"
    elif not repo:
        reason = "missing repo"
    else:
        try:
            with diag.span("ci_mac_route"):
                runners = fetch_runners(api_url, repo, token)
                queued_gui, queued_headless = _safe_queued_demand(api_url, repo, gh_token, run_id_raw)
            if matrix_raw and matrix_entries is None:
                raise ValueError("invalid IPHONE_MATRIX")
            selected = {entry["shard"] for entry in matrix_entries} if matrix_entries is not None else None
            routes, summary = plan_routes(
                runners,
                want_app=want_app,
                want_native=want_native,
                want_iphone=want_iphone,
                selected=selected,
                queued_gui=queued_gui,
                queued_headless=queued_headless,
            )
            reason = "ok"
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, KeyError, TypeError) as e:
            reason = f"fallback ({type(e).__name__})"

    sys.stderr.write(
        f"::notice::Mac runner routing ({reason}): idle_gui={summary['idle_gui']} idle_headless={summary['idle_headless']} "
        f"queued_gui={summary['queued_gui']} queued_headless={summary['queued_headless']} "
        f"-> self-hosted swift={summary['swift_self']} native={summary['native_self']}/{len(NATIVE_SHARDS)} "
        f"build={int(routes['build'] != HOSTED)} iphone={summary['iphone_self']}\n"
    )
    print(f"mac_routes={json.dumps(routes, separators=(',', ':'))}")
    if matrix_entries is not None:
        self_entries, hosted_entries = partition_iphone_matrix(matrix_entries, routes)
        print(f"iphone_self_matrix={json.dumps(self_entries, separators=(',', ':'))}")
        print(f"iphone_hosted_matrix={json.dumps(hosted_entries, separators=(',', ':'))}")
    return 0


def cmd_with_lock(pool: str, cmd: list[str]) -> int:
    """Run `cmd` while holding tryout.py's local gui or ios slot lock on a self-hosted Mac.

    Follows tryout.py's deadlock-free lock-order DAG (`flat < gui < heavy < {cpu, ios}`):
    `gui` acquires `gui` (CI priority) then `heavy`; `ios` acquires `heavy` (CI priority) then `ios` (FIFO).
    """
    if not cmd:
        return 2
    if os.environ.get("RUNNER_ENVIRONMENT") != "self-hosted":
        return subprocess.run(cmd, check=False).returncode

    import tryout  # noqa: PLC0415

    gui_dir = Path(tryout.REMOTE_GUI_DIR).expanduser()
    folder = gui_dir if pool == "gui" else gui_dir.with_name("ios")
    heavy = gui_dir.with_name("heavy")
    wait = tryout.GUI_WAIT_SECS if pool == "gui" else tryout.IOS_WAIT_SECS
    sys.stderr.write(f"Waiting for self-hosted {pool} lock...\n")
    with tryout._unwind_on_kill(), contextlib.ExitStack() as stack:
        t0 = time.monotonic()
        cap = tryout.host_heavy_slots(tryout.load_config(), "local") or tryout._small_mac_slots()
        heavy_first = bool(cap) and pool == "ios"
        if heavy_first:
            stack.enter_context(tryout._gui_slot(heavy, "", wait, first=True, slots=cap))
        left = max(0.0, wait - (time.monotonic() - t0)) if heavy_first else wait
        stack.enter_context(
            tryout.acquire_slot(folder, wait_secs=left, label=f"ci-{pool}-{os.getpid()}", first=(pool == "gui"))
        )
        if cap and not heavy_first:
            left = max(0.0, wait - (time.monotonic() - t0))
            stack.enter_context(tryout._gui_slot(heavy, "", left, first=True, slots=cap))
        return subprocess.run(cmd, check=False).returncode


def main(argv: list[str] | None = None) -> int:
    diag.install("ci_mac_route")
    ap = argparse.ArgumentParser(description="Dynamic macOS GitHub Actions runner router and local lock wrapper.")
    sub = ap.add_subparsers(dest="sub", required=True)
    sub.add_parser("route", help="Emit mac_routes=<json> for GITHUB_OUTPUT")
    lk = sub.add_parser("with-lock", help="Run a command while holding tryout's gui or ios slot lock")
    lk.add_argument("pool", choices=("gui", "ios"))
    lk.add_argument("cmd", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    if args.sub == "route":
        return cmd_route()
    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    return cmd_with_lock(args.pool, cmd)


if __name__ == "__main__":
    raise SystemExit(main())
