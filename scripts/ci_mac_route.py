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
PRIORITY_LABEL = "ci"
# Ordered forward along GitHub Actions' run lifecycle so a queued->in_progress transition moves into a later query.
_ACTIVE_RUN_STATUSES = ("requested", "pending", "waiting", "queued", "in_progress")
_ACTIVE_RUN_STATUS_SET = frozenset(_ACTIVE_RUN_STATUSES)
_API_ERRORS = (
    urllib.error.URLError,
    http.client.HTTPException,
    TimeoutError,
    OSError,
    ValueError,
    KeyError,
    TypeError,
)
_SELF_GUI_LABELS = frozenset(lab.lower() for lab in SELF_GUI)
_SELF_HEADLESS_LABELS = frozenset(lab.lower() for lab in SELF_HEADLESS)
NATIVE_SHARDS = ("settings", "floors", "multi")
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


def _summary(
    idle_gui: int,
    idle_headless: int,
    *,
    native_self: int = 0,
    swift_self: int = 0,
    iphone_self: int = 0,
) -> dict[str, int]:
    return {
        "idle_gui": idle_gui,
        "idle_headless": idle_headless,
        "native_self": native_self,
        "swift_self": swift_self,
        "iphone_self": iphone_self,
    }


def _iphone_headless_slots(runners: list[Any], idle_slots: int, *, dedicated: bool) -> int:
    """Compute self-hosted mac-headless slots for iPhone routing; dedicated runs can queue behind busy Macs."""
    if not dedicated:
        return idle_slots
    _, headless, dual = _count_macs(runners, include_busy=True)
    online_headless = headless + dual
    if online_headless >= 3:
        return max(min(online_headless, idle_slots + 1), online_headless - 1)
    if not idle_slots and online_headless == 2:
        return 1
    return idle_slots


def _plan_priority_routes(
    runners: list[Any],
    *,
    want_app: bool,
    want_native: bool,
    want_iphone: bool,
    selected: set[str] | None,
    idle_gui: int,
    idle_headless: int,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Route a `ci`-labeled PR's Mac jobs to online self-hosted Macs regardless of current busy state."""
    routes = default_routes()
    gui_only, headless_only, both = _count_macs(runners, include_busy=True)
    online_gui = gui_only + both
    online_headless = headless_only + both

    assigned_native = 0
    if want_native and online_gui > 0:
        for shard in NATIVE_SHARDS:
            routes["native"][shard] = list(SELF_GUI)
            assigned_native += 1

    if want_app and online_headless > 0:
        routes["swift"] = list(SELF_HEADLESS)

    assigned_iphone = 0
    if want_iphone and online_headless > 0:
        if selected is None:
            routes["build"] = list(SELF_HEADLESS)
        else:
            for shard in IPHONE_SHARDS:
                if shard in selected:
                    routes["iphone"][shard] = list(SELF_HEADLESS)
                    assigned_iphone += 1

    return routes, _summary(
        idle_gui,
        idle_headless,
        native_self=assigned_native,
        swift_self=int(routes["swift"] != HOSTED),
        iphone_self=assigned_iphone,
    )


def plan_routes(
    runners: list[Any],
    *,
    want_app: bool = True,
    want_native: bool = True,
    want_iphone: bool = False,
    selected: set[str] | None = None,
    priority: bool = False,
    yield_to_priority: bool = False,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Assign self-hosted macOS runners with `ci`-label priority and without double-booking dual Macs."""
    routes = default_routes()
    gui_only, headless_only, both = _count_macs(runners)
    idle_gui, idle_headless = gui_only + both, headless_only + both

    if priority:
        return _plan_priority_routes(
            runners,
            want_app=want_app,
            want_native=want_native,
            want_iphone=want_iphone,
            selected=selected,
            idle_gui=idle_gui,
            idle_headless=idle_headless,
        )

    if yield_to_priority:
        return routes, _summary(idle_gui, idle_headless)

    # Assign native-ui shards first: consume gui_only before both so dual-capability Macs stay free for headless if unneeded.
    assigned_native = 0
    for shard in NATIVE_SHARDS if want_native else ():
        if gui_only > 0:
            gui_only -= 1
        elif both > 0:
            both -= 1
        else:
            break
        routes["native"][shard] = list(SELF_GUI)
        assigned_native += 1

    # Assign headless jobs (swift first, then longest iPhone shards) to headless_only, then any still-free dual runner.
    headless_slots = headless_only + both
    if want_app and headless_slots > 0:
        routes["swift"] = list(SELF_HEADLESS)
        headless_slots -= 1

    # Build and test routing run separately, after their own prerequisites.
    # Prioritize expensive selected suites, including single-suite PRs.
    assigned_iphone = 0
    if want_iphone:
        headless_slots = _iphone_headless_slots(runners, headless_slots, dedicated=not (want_app or want_native))
        if headless_slots and selected is None:
            routes["build"] = list(SELF_HEADLESS)
        for shard in IPHONE_SHARDS:
            if not selected or shard not in selected:
                continue
            if assigned_iphone >= headless_slots:
                break
            routes["iphone"][shard] = list(SELF_HEADLESS)
            assigned_iphone += 1

    return routes, _summary(
        idle_gui,
        idle_headless,
        native_self=assigned_native,
        swift_self=int(routes["swift"] != HOSTED),
        iphone_self=assigned_iphone,
    )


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


def _api_get_json(
    url: str, token: str, *, origin: tuple[str, str], timeout: float = 10.0,
) -> tuple[Any, str | None]:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    req = urllib.request.Request(url, headers=headers)  # noqa: S310 - caller validated origin
    with _OPENER.open(req, timeout=timeout) as resp:  # noqa: S310 - caller validated origin
        data = json.loads(resp.read().decode("utf-8"))
        next_url = _next_page_url(resp.headers.get("Link"), origin)
    return data, next_url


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
        data, next_url = _api_get_json(url, token, origin=origin, timeout=timeout)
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


def _same_repo_ci_prs(pulls: list[Any], repo: str) -> dict[int, str]:
    """Return `{pr_number: head_branch}` for open same-repo PRs carrying the `ci` label."""
    repo_low = repo.lower()
    out: dict[int, str] = {}
    for pr in pulls:
        if not isinstance(pr, dict):
            continue
        num = pr.get("number")
        if not isinstance(num, int) or isinstance(num, bool):
            continue
        head = pr.get("head")
        head_repo = head.get("repo") if isinstance(head, dict) else None
        full_name = head_repo.get("full_name") if isinstance(head_repo, dict) else None
        if not isinstance(full_name, str) or full_name.lower() != repo_low:
            continue
        if PRIORITY_LABEL not in _labels_of(pr):
            continue
        branch = head.get("ref") if isinstance(head, dict) else None
        out[num] = branch if isinstance(branch, str) else ""
    return out


def _run_matches_prs(run: dict[str, Any], pr_nums: set[int], branches: set[str], repo: str) -> bool:
    prs = run.get("pull_requests")
    if isinstance(prs, list):
        for entry in prs:
            num = entry.get("number") if isinstance(entry, dict) else None
            if isinstance(num, int) and not isinstance(num, bool) and num in pr_nums:
                return True
    head_repo = run.get("head_repository")
    full_name = head_repo.get("full_name") if isinstance(head_repo, dict) else None
    if not isinstance(full_name, str) or full_name.lower() != repo.lower():
        return False
    branch = run.get("head_branch")
    return isinstance(branch, str) and bool(branch) and branch in branches


def _has_active_pr_run(
    api_url: str,
    repo: str,
    token: str,
    *,
    origin: tuple[str, str],
    pr_nums: set[int],
    branches: set[str],
    run_id: int | None,
    timeout: float,
    max_pages: int,
) -> bool:
    base = f"{api_url.rstrip('/')}/repos/{repo}/actions/workflows/tests.yml/runs"
    for status in _ACTIVE_RUN_STATUSES:
        url: str | None = f"{base}?status={status}&per_page=100"
        seen_urls: set[str] = set()
        for _ in range(max_pages):
            if not url or url in seen_urls:
                break
            seen_urls.add(url)
            runs_data, next_url = _api_get_json(url, token, origin=origin, timeout=timeout)
            runs = runs_data.get("workflow_runs") if isinstance(runs_data, dict) else None
            if not isinstance(runs, list):
                break
            for run in runs:
                if not isinstance(run, dict) or run.get("status") not in _ACTIVE_RUN_STATUS_SET:
                    continue
                if run_id is not None and run.get("id") == run_id:
                    continue
                if _run_matches_prs(run, pr_nums, branches, repo):
                    return True
            url = next_url
    return False


def _fetch_open_ci_prs(
    api_url: str,
    repo: str,
    token: str,
    *,
    origin: tuple[str, str],
    pr_number: int | None = None,
    timeout: float = 10.0,
    max_pages: int = 5,
) -> dict[int, str]:
    """Fetch open same-repo `ci`-labeled PRs; if pagination truncates without seeing `pr_number`, check it directly."""
    base = api_url.rstrip("/")
    url: str | None = f"{base}/repos/{repo}/pulls?state=open&per_page=100"
    ci_prs: dict[int, str] = {}
    seen_urls: set[str] = set()
    seen_pr = False
    for _ in range(max_pages):
        if not url or url in seen_urls:
            break
        seen_urls.add(url)
        data, next_url = _api_get_json(url, token, origin=origin, timeout=timeout)
        if isinstance(data, list):
            if pr_number is not None and not seen_pr:
                seen_pr = any(
                    isinstance(pr, dict)
                    and isinstance(pr.get("number"), int)
                    and not isinstance(pr.get("number"), bool)
                    and pr.get("number") == pr_number
                    for pr in data
                )
            ci_prs.update(_same_repo_ci_prs(data, repo))
        url = next_url
    truncated = bool(url and url not in seen_urls)
    if truncated and pr_number is not None and not seen_pr:
        pr_data, _ = _api_get_json(f"{base}/repos/{repo}/pulls/{pr_number}", token, origin=origin, timeout=timeout)
        if isinstance(pr_data, dict) and pr_data.get("state") == "open":
            ci_prs.update(_same_repo_ci_prs([pr_data], repo))
    return ci_prs


def _resolve_ci_priority(
    api_url: str,
    repo: str,
    token: str,
    *,
    event_priority: bool = False,
    pr_number: int | None = None,
    run_id: int | None = None,
    timeout: float = 10.0,
    max_pages: int = 5,
    fail_open: bool = True,
) -> tuple[bool, bool, str]:
    """Resolve `(priority, yield_to_priority, err_name)` with live PR labels isolated from run-lookup failures."""
    if fail_open and not token:
        return event_priority, False, ""
    try:
        if not _REPO_RE.fullmatch(repo):
            raise ValueError("invalid repository name")
        origin = _validate_api_origin(api_url)
        ci_prs = _fetch_open_ci_prs(
            api_url, repo, token, origin=origin, pr_number=pr_number, timeout=timeout, max_pages=max_pages,
        )
    except _API_ERRORS as e:
        if not fail_open:
            raise
        return event_priority, False, type(e).__name__

    priority = (pr_number in ci_prs) if pr_number is not None else event_priority
    if priority:
        return True, False, ""

    other_prs = {n: b for n, b in ci_prs.items() if n != pr_number}
    if not other_prs:
        return False, False, ""
    try:
        active = _has_active_pr_run(
            api_url,
            repo,
            token,
            origin=origin,
            pr_nums=set(other_prs),
            branches={b for b in other_prs.values() if b},
            run_id=run_id,
            timeout=timeout,
            max_pages=max_pages,
        )
        return False, active, ""
    except _API_ERRORS as e:
        if not fail_open:
            raise
        return False, False, type(e).__name__


def fetch_ci_priority_state(
    api_url: str,
    repo: str,
    token: str,
    *,
    pr_number: int | None = None,
    run_id: int | None = None,
    timeout: float = 10.0,
    max_pages: int = 5,
) -> tuple[bool, bool]:
    """Return `(is_self_priority, other_ci_pr_active)` using open same-repo PR labels and active `tests.yml` runs."""
    priority, active, _ = _resolve_ci_priority(
        api_url,
        repo,
        token,
        pr_number=pr_number,
        run_id=run_id,
        timeout=timeout,
        max_pages=max_pages,
        fail_open=False,
    )
    return priority, active


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes")


def _env_int(name: str) -> int | None:
    raw = (os.environ.get(name) or "").strip()
    if raw.isdigit():
        return int(raw)
    return None


def cmd_route() -> int:
    """Compute mac_routes for GITHUB_OUTPUT; never fail the workflow on runner-API errors."""
    same_repo = _env_bool("SAME_REPO", False)
    token = (os.environ.get("RUNNERS_READ_TOKEN") or "").strip()
    gh_token = (os.environ.get("GH_TOKEN") or "").strip()
    repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    api_url = (os.environ.get("GITHUB_API_URL") or "https://api.github.com").strip()
    want_app = _env_bool("WANT_APP", True)
    want_native = _env_bool("WANT_NATIVE", True)
    want_iphone = _env_bool("WANT_IPHONE", False)
    priority = _env_bool("PR_PRIORITY", False)
    pr_number = _env_int("PR_NUMBER")
    run_id = _env_int("RUN_ID")
    yield_to_priority = False
    priority_err = ""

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
                priority, yield_to_priority, priority_err = _resolve_ci_priority(
                    api_url,
                    repo,
                    gh_token,
                    event_priority=priority,
                    pr_number=pr_number,
                    run_id=run_id,
                )
                runners = fetch_runners(api_url, repo, token)
            matrix = os.environ.get("IPHONE_MATRIX")
            selected = {entry["shard"] for entry in json.loads(matrix)} if matrix else None
            routes, summary = plan_routes(
                runners,
                want_app=want_app,
                want_native=want_native,
                want_iphone=want_iphone,
                selected=selected,
                priority=priority,
                yield_to_priority=yield_to_priority,
            )
            reason = "ok"
        except _API_ERRORS as e:
            reason = f"fallback ({type(e).__name__})"

    mode = "ci" if priority else ("yield" if yield_to_priority else "normal")
    priority_note = f"{mode}, priority_fallback={priority_err}" if priority_err else mode
    sys.stderr.write(
        f"::notice::Mac runner routing ({reason}, priority={priority_note}): "
        f"idle_gui={summary['idle_gui']} idle_headless={summary['idle_headless']} "
        f"-> self-hosted swift={summary['swift_self']} native={summary['native_self']}/{len(NATIVE_SHARDS)} "
        f"build={int(routes['build'] != HOSTED)} iphone={summary['iphone_self']}\n"
    )
    print(f"mac_routes={json.dumps(routes, separators=(',', ':'))}")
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
