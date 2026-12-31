#!/usr/bin/env python3
"""Dynamic capacity-aware routing for macOS GitHub Actions jobs across self-hosted Macs and hosted xcode-27.

Subcommands:
  route                  Query idle self-hosted macOS runners (via RUNNERS_READ_TOKEN) and print `mac_routes=<json>`
                         for GITHUB_OUTPUT. Falls back cleanly to `xcode-27` for forks, missing tokens, or API errors.
  with-lock <gui|ios> -- <cmd...>
                         Hold tryout.py's desktop/simulator slot lock (CI priority) while running a self-hosted job.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402

HOSTED = "xcode-27"
SELF_GUI = ["self-hosted", "macOS", "mac-gui"]
SELF_HEADLESS = ["self-hosted", "macOS", "mac-headless"]
NATIVE_SHARDS = ("settings", "floors", "multi")
IPHONE_SHARDS = ("remaining", "live", "board", "chief", "pair-and-answer")


def default_routes() -> dict[str, Any]:
    """All-hosted fallback routes (used for forks, missing token, API failures, or zero idle local Macs)."""
    return {
        "swift": HOSTED,
        "native": dict.fromkeys(NATIVE_SHARDS, HOSTED),
        "iphone": dict.fromkeys(IPHONE_SHARDS, HOSTED),
    }


def _labels_of(runner: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for item in runner.get("labels") or ():
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            out.add(item["name"])
        elif isinstance(item, str):
            out.add(item)
    return out


def _count_idle_macs(runners: list[dict[str, Any]]) -> tuple[int, int, int]:
    """Return `(gui_only, headless_only, both)` counts of online, non-busy self-hosted macOS runners."""
    gui_only = headless_only = both = 0
    for r in runners:
        if (r.get("os") or "").lower() != "macos" or r.get("status") != "online" or r.get("busy"):
            continue
        labs = _labels_of(r)
        has_gui, has_headless = "mac-gui" in labs, "mac-headless" in labs
        if has_gui and has_headless:
            both += 1
        elif has_gui:
            gui_only += 1
        elif has_headless:
            headless_only += 1
    return gui_only, headless_only, both


def plan_routes(
    runners: list[dict[str, Any]],
    *,
    want_app: bool = True,
    want_native: bool = True,
    want_iphone: bool = False,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Assign idle self-hosted macOS runners without double-booking a runner carrying both gui and headless labels."""
    routes = default_routes()
    gui_only, headless_only, both = _count_idle_macs(runners)
    idle_gui, idle_headless = gui_only + both, headless_only + both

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

    assigned_iphone = 0
    for shard in IPHONE_SHARDS if want_iphone else ():
        if headless_slots <= 0:
            break
        routes["iphone"][shard] = list(SELF_HEADLESS)
        headless_slots -= 1
        assigned_iphone += 1

    summary = {
        "idle_gui": idle_gui,
        "idle_headless": idle_headless,
        "native_self": assigned_native,
        "swift_self": int(routes["swift"] != HOSTED),
        "iphone_self": assigned_iphone,
    }
    return routes, summary


def fetch_runners(api_url: str, repo: str, token: str, *, timeout: float = 10.0) -> list[dict[str, Any]]:
    """Fetch repository self-hosted runners from the GitHub REST API."""
    url = f"{api_url.rstrip('/')}/repos/{repo}/actions/runners?per_page=100"
    if not url.startswith(("https://", "http://")):
        raise ValueError("unsupported API URL scheme")
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    req = urllib.request.Request(url, headers=headers)  # noqa: S310 - scheme validated above
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - scheme validated above
        data = json.loads(resp.read().decode("utf-8"))
    runners = data.get("runners") if isinstance(data, dict) else []
    return runners if isinstance(runners, list) else []


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes")


def cmd_route() -> int:
    """Compute mac_routes for GITHUB_OUTPUT; never fail the workflow on runner-API errors."""
    same_repo = _env_bool("SAME_REPO", False)
    token = (os.environ.get("RUNNERS_READ_TOKEN") or "").strip()
    repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    api_url = (os.environ.get("GITHUB_API_URL") or "https://api.github.com").strip()
    want_app = _env_bool("WANT_APP", True)
    want_native = _env_bool("WANT_NATIVE", True)
    want_iphone = _env_bool("WANT_IPHONE", False)

    routes = default_routes()
    summary = {"idle_gui": 0, "idle_headless": 0, "native_self": 0, "swift_self": 0, "iphone_self": 0}
    reason = "same-repo disabled" if not same_repo else "no RUNNERS_READ_TOKEN" if not token else "missing repo"

    if same_repo and token and repo:
        try:
            with diag.span("ci_mac_route"):
                runners = fetch_runners(api_url, repo, token)
            routes, summary = plan_routes(runners, want_app=want_app, want_native=want_native, want_iphone=want_iphone)
            reason = "ok"
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            reason = f"fallback ({type(e).__name__})"

    sys.stderr.write(
        f"::notice::Mac runner routing ({reason}): idle_gui={summary['idle_gui']} idle_headless={summary['idle_headless']} "
        f"-> self-hosted swift={summary['swift_self']} native={summary['native_self']}/{len(NATIVE_SHARDS)} "
        f"iphone={summary['iphone_self']}/{len(IPHONE_SHARDS)}\n"
    )
    print(f"mac_routes={json.dumps(routes, separators=(',', ':'))}")
    return 0


def cmd_with_lock(pool: str, cmd: list[str]) -> int:
    """Run `cmd` while holding tryout.py's local gui or ios slot lock (CI priority) on a self-hosted Mac."""
    if not cmd:
        return 2
    if os.environ.get("RUNNER_ENVIRONMENT") != "self-hosted":
        return subprocess.run(cmd, check=False).returncode

    import tryout  # noqa: PLC0415

    gui_dir = Path(tryout.REMOTE_GUI_DIR).expanduser()
    folder = gui_dir if pool == "gui" else gui_dir.with_name("ios")
    wait = tryout.GUI_WAIT_SECS if pool == "gui" else tryout.IOS_WAIT_SECS
    sys.stderr.write(f"Waiting for self-hosted {pool} lock ({folder})...\n")
    with contextlib.ExitStack() as stack:
        stack.enter_context(tryout.acquire_slot(folder, wait_secs=wait, label=f"ci-{pool}-{os.getpid()}", first=True))
        if cap := tryout.host_heavy_slots(tryout.load_config(), "local") or tryout._small_mac_slots():
            stack.enter_context(tryout._gui_slot(gui_dir.with_name("heavy"), "", wait, first=True, slots=cap))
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
