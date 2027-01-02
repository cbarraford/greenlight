#!/usr/bin/env python3
"""Select which iPhone CI shards a PR diff needs, failing closed to the full matrix on shared or unrecognized inputs.

    python3 scripts/iphone_ci.py [--base REF] [--head REF] [--repo OWNER/REPO] [--event EVENT] [--github-output PATH]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402

WORKFLOW_PATH = ".github/workflows/tests.yml"
WORKFLOW_IPHONE_JOBS = frozenset({"changes", "iphone-build-route", "iphone-build", "iphone-test-route", "iphone", "iphone-self", "ci-gate"})

SHARDS: dict[str, dict[str, Any]] = {
    "unit": {
        "shard": "unit",
        "flag": "--only",
        "tests": "GreenlightTests",
        "show_secs": 15,
    },
    "pair-and-answer": {
        "shard": "pair-and-answer",
        "flag": "--only",
        "tests": "GreenlightUITests/PairAndAnswer",
        "show_secs": 15,
    },
    "board": {
        "shard": "board",
        "flag": "--only",
        "tests": "GreenlightUITests/CenterBoard",
        "show_secs": 15,
    },
    "chief": {
        "shard": "chief",
        "flag": "--only",
        "tests": "GreenlightUITests/ChiefChat",
        "show_secs": 30,
    },
    "live": {
        "shard": "live",
        "flag": "--only",
        "tests": "GreenlightUITests/LiveChat,GreenlightUITests/WithoutTailscale",
        "show_secs": 30,
    },
    "widgets": {
        "shard": "widgets",
        "flag": "--only",
        "tests": (
            "GreenlightUITests/AnswersOnHome,GreenlightUITests/RunwayOnHome,"
            "GreenlightUITests/CenterOnHome,GreenlightUITests/CenterRedraw"
        ),
        "show_secs": 15,
    },
    "remaining": {
        "shard": "remaining",
        "flag": "--skip",
        "tests": (
            "GreenlightUITests/PairAndAnswer,GreenlightUITests/CenterBoard,"
            "GreenlightUITests/ChiefChat,GreenlightUITests/LiveChat,"
            "GreenlightUITests/WithoutTailscale,GreenlightUITests/AnswersOnHome,"
            "GreenlightUITests/RunwayOnHome,GreenlightUITests/CenterOnHome,"
            "GreenlightUITests/CenterRedraw,GreenlightUITests/Notifications"
        ),
        "show_secs": 15,
    },
}

ALL_UI_SHARDS: tuple[str, ...] = ("remaining", "pair-and-answer", "board", "chief", "live", "widgets")
SHARD_ORDER: tuple[str, ...] = ("unit", *ALL_UI_SHARDS)

# Files whose changes require the full iPhone matrix.
ALL_SHARDS_EXACT: frozenset[str] = frozenset({
    "app/Sources/Tokens.swift",
    "ios/project.yml",
    "ios/.greenlight.json",
    "ios/Greenlight/App.swift",
    "ios/Greenlight/API.swift",
    "ios/Greenlight/Store.swift",
    "ios/Greenlight/Known.swift",
    "ios/Greenlight/Theme.swift",
    "ios/Greenlight/Icons.swift",
    "ios/Greenlight/Vault.swift",
    "ios/Greenlight/Pair.swift",
    "ios/Greenlight/Loft.swift",
    "ios/GreenlightUITests/PhoneTest.swift",
    "scripts/ci_mac_route.py",
    "scripts/ci_matrix.py",
    "scripts/ios.py",
    "scripts/iphone_ci.py",
    "scripts/phone_api.py",
    "scripts/phone_answers.py",
    "scripts/phone_origin.py",
    "tests/ios_fixture.py",
})

# Scoped files whose changes only affect specific iPhone shards.
SCOPED_EXACT: dict[str, tuple[str, ...]] = {
    "app/Sources/LiveWebSocket.swift": ("unit", "live"),
    "app/Sources/GeminiLive.swift": ("unit", "live"),
    "ios/Greenlight/Answer.swift": ("pair-and-answer", "board", "chief", "remaining"),
    "ios/Greenlight/Hosts.swift": ("pair-and-answer", "board", "remaining"),
    "ios/Greenlight/Center.swift": ("board", "live", "remaining"),
    "ios/Greenlight/Workspace.swift": ("board", "live", "remaining"),
    "ios/Greenlight/Chief.swift": ("board", "chief", "live", "remaining"),
    "ios/Greenlight/Live.swift": ("live",),
    "ios/Greenlight/Goals.swift": ("pair-and-answer", "board", "live", "remaining"),
    "ios/Greenlight/Runway.swift": ("remaining",),
    "ios/Greenlight/ProjectFilter.swift": ("remaining",),
    "ios/Greenlight/Lock.swift": ("remaining",),
    "ios/Greenlight/Alerts.swift": ("unit", "pair-and-answer"),
    "ios/Greenlight/Push.swift": ("unit", "pair-and-answer", "widgets"),
    "ios/Greenlight/Face.swift": ("remaining",),
    "ios/Greenlight/RunwayFace.swift": ("unit", "widgets"),
    "ios/Greenlight/CenterFace.swift": ("unit", "widgets"),
    "ios/Greenlight/Hex.swift": ("unit", "board", "widgets"),
    "ios/GreenlightUITests/PairAndAnswer.swift": ("pair-and-answer",),
    "ios/GreenlightUITests/CenterBoard.swift": ("board",),
    "ios/GreenlightUITests/ChiefChat.swift": ("chief",),
    "ios/GreenlightUITests/LiveChat.swift": ("live",),
    "ios/GreenlightUITests/WithoutTailscale.swift": ("live",),
    "ios/GreenlightUITests/AnswersOnHome.swift": ("widgets",),
    "ios/GreenlightUITests/RunwayOnHome.swift": ("widgets",),
    "ios/GreenlightUITests/CenterRedraw.swift": ("widgets",),
    "ios/GreenlightUITests/AwayHours.swift": ("remaining",),
    "ios/GreenlightUITests/Locking.swift": ("remaining",),
    "ios/GreenlightUITests/LoftGoals.swift": ("remaining",),
    "ios/GreenlightUITests/ProjectFilter.swift": ("remaining",),
    "ios/GreenlightUITests/RunwayTab.swift": ("remaining",),
    "ios/GreenlightUITests/Notifications.swift": ("unit",),
    "scripts/phone_center.py": ("board", "live", "remaining"),
    "scripts/phone_chief.py": ("chief", "live"),
    "scripts/phone_live.py": ("live",),
    "scripts/phone_loft.py": ("board", "live", "remaining"),
    "scripts/phone_runway.py": ("remaining",),
    "scripts/phone_push.py": ("pair-and-answer", "remaining"),
    "scripts/away.py": ("remaining",),
    "tests/chief_standin.py": ("chief", "live"),
    "tests/voice_standin.py": ("live",),
}

SCOPED_PREFIXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ios/GreenlightTests/", ("unit",)),
    ("ios/Live/", ("unit", "live")),
    ("ios/Notify/", ("unit", "pair-and-answer")),
    ("ios/Widget/", ("remaining",)),
)

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)
_JOB_RE = re.compile(r"^  ([A-Za-z0-9_-]+):\s*$")


def _job_ranges(text: str) -> dict[str, tuple[int, int]]:
    """Map top-level job names in a GitHub Actions workflow to inclusive 1-based line ranges."""
    lines = text.splitlines()
    in_jobs = False
    starts: list[tuple[str, int]] = []
    for idx, line in enumerate(lines, start=1):
        if not in_jobs:
            if line.strip() == "jobs:":
                in_jobs = True
            continue
        if line and not line[0].isspace() and not line.startswith("#"):
            break
        if m := _JOB_RE.match(line):
            starts.append((m.group(1), idx))
    ranges: dict[str, tuple[int, int]] = {}
    for pos, (name, start) in enumerate(starts):
        end = starts[pos + 1][1] - 1 if pos + 1 < len(starts) else len(lines)
        ranges[name] = (start, end)
    return ranges


def _overlaps(start: int, count: int, span: tuple[int, int]) -> bool:
    if count <= 0:
        return False
    hi = start + count - 1
    return start <= span[1] and hi >= span[0]


def workflow_diff_affects_iphone(old_text: str, new_text: str, unified_diff: str) -> bool:
    """True when a tests.yml diff touches top-level config or any iPhone-relevant job block, or when structure cannot be verified."""
    old_ranges = _job_ranges(old_text)
    new_ranges = _job_ranges(new_text)
    if not (set(new_ranges) >= WORKFLOW_IPHONE_JOBS) or not (set(old_ranges) >= WORKFLOW_IPHONE_JOBS):
        return True
    hunks = list(_HUNK_RE.finditer(unified_diff))
    if not hunks:
        return bool(unified_diff.strip())
    old_header = (1, min(s for s, _ in old_ranges.values()) - 1)
    new_header = (1, min(s for s, _ in new_ranges.values()) - 1)
    old_spans = (old_header, *(old_ranges[j] for j in WORKFLOW_IPHONE_JOBS))
    new_spans = (new_header, *(new_ranges[j] for j in WORKFLOW_IPHONE_JOBS))
    for m in hunks:
        old_start, old_cnt = int(m.group(1)), int(m.group(2) or "1")
        new_start, new_cnt = int(m.group(3)), int(m.group(4) or "1")
        if any(_overlaps(old_start, old_cnt, span) for span in old_spans):
            return True
        if any(_overlaps(new_start, new_cnt, span) for span in new_spans):
            return True
    return False


def _git_workflow_affects_iphone(cwd: Path, base: str, head: str) -> bool:
    old = subprocess.run(["git", "show", f"{base}:{WORKFLOW_PATH}"], cwd=cwd, capture_output=True, text=True)
    new = subprocess.run(["git", "show", f"{head}:{WORKFLOW_PATH}"], cwd=cwd, capture_output=True, text=True)
    diff = subprocess.run(
        ["git", "diff", "-U0", "--no-renames", f"{base}..{head}", "--", WORKFLOW_PATH],
        cwd=cwd, capture_output=True, text=True,
    )
    if old.returncode != 0 or new.returncode != 0 or diff.returncode != 0:
        return True
    return workflow_diff_affects_iphone(old.stdout, new.stdout, diff.stdout)


def select_shards(paths: list[str], *, workflow_affects_iphone: bool = True) -> list[str]:
    """Return ordered iPhone CI shard names affected by `paths` (empty list means skip iPhone CI)."""
    selected: set[str] = set()
    for path in paths:
        if path == WORKFLOW_PATH:
            if workflow_affects_iphone:
                selected.update(ALL_UI_SHARDS)
            continue
        if path in ALL_SHARDS_EXACT:
            selected.update(ALL_UI_SHARDS)
            continue
        if path in SCOPED_EXACT:
            selected.update(SCOPED_EXACT[path])
            continue
        matched_prefix = next((shards for prefix, shards in SCOPED_PREFIXES if path.startswith(prefix)), None)
        if matched_prefix is not None:
            selected.update(matched_prefix)
            continue
        if path.startswith("ios/"):
            if not path.endswith((".md", ".txt")):
                selected.update(ALL_UI_SHARDS)
            continue
        if path.startswith("scripts/phone_") and path.endswith(".py"):
            selected.update(ALL_UI_SHARDS)
    # `remaining` runs GreenlightTests too, so a standalone `unit` shard is redundant whenever `remaining` runs.
    if "remaining" in selected:
        selected.discard("unit")
        # Keep the old catch-all coverage, but let SpringBoard failures retry independently.
        selected.add("widgets")
    return [s for s in SHARD_ORDER if s in selected]


def matrix_for(shards: list[str]) -> list[dict[str, Any]]:
    return [SHARDS[s] for s in shards if s in SHARDS]


def changed_paths(cwd: Path, base: str, head: str) -> list[str] | None:
    p = subprocess.run(
        ["git", "diff", "--name-only", "-z", "--no-renames", f"{base}..{head}"],
        cwd=cwd, capture_output=True,
    )
    if p.returncode != 0:
        return None
    raw = os.fsdecode(p.stdout)
    return [item for item in raw.split("\0") if item]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", default="HEAD^1")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--cwd", default=".")
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    ap.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    ap.add_argument("--cron", default=os.environ.get("CRON", ""))
    ap.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT", ""))
    a = ap.parse_args(argv)
    if a.repo != "cbarraford/greenlight":
        shards: list[str] = []
    elif a.event == "schedule" and a.cron == "17 5 * * *":
        shards = list(ALL_UI_SHARDS)
    elif a.event != "pull_request":
        shards = []
    else:
        cwd = Path(a.cwd).resolve()
        paths = changed_paths(cwd, a.base, a.head)
        if paths is None:
            shards = list(ALL_UI_SHARDS)
        else:
            wf_hits = WORKFLOW_PATH in paths and _git_workflow_affects_iphone(cwd, a.base, a.head)
            shards = select_shards(paths, workflow_affects_iphone=wf_hits)
    run_iphone = "true" if shards else "false"
    matrix_json = json.dumps(matrix_for(shards), separators=(",", ":"))
    if a.github_output:
        with Path(a.github_output).open("a", encoding="utf-8") as fh:
            fh.write(f"iphone={run_iphone}\n")
            fh.write(f"iphone_matrix={matrix_json}\n")
    else:
        print(json.dumps({"iphone": bool(shards), "shards": shards, "matrix": matrix_for(shards)}))
    return 0


if __name__ == "__main__":
    diag.install("iphone_ci")
    sys.exit(main())
