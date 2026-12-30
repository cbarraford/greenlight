"""Mac job selection. Unrecognized inputs keep the entire affected platform."""
from __future__ import annotations

import fnmatch
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402

NATIVE = {
    "floors": "tests/test_uitest.py:floors",
    "settings": "tests/test_uitest.py:settings",
    "multi": "tests/test_uitest_l1.py tests/test_uitest_palette.py tests/test_uitest_relaunch.py",
}
PHONE = {
    "pair-and-answer": "PairAndAnswer",
    "board": "CenterBoard",
    "chief": "ChiefChat",
    "live": "LiveChat,WithoutTailscale",
}
DESKTOP_PATHS = {
    "app/Sources/Settings*.swift": "settings",
    "app/Sources/CommandPalette.swift": "multi",
    "app/Tests/PaletteTests.swift": "multi",
    "app/terminal.html": "floors",
    "app/stage.html": "floors",
    "app/dashboard.html": "floors multi",
    "tests/test_uitest_palette.py": "multi",
    "tests/test_uitest_relaunch.py": "multi",
    "tests/test_uitest_l1.py": "multi",
}
PHONE_PATHS = {
    "ios/Greenlight/Answer.swift": "pair-and-answer",
    "ios/Greenlight/Chief.swift": "chief live",
    "ios/Greenlight/Center.swift": "board live",
    "scripts/phone_chief.py": "chief live",
    "scripts/phone_center.py": "board live",
    "scripts/phone_live.py": "live chief",
    "scripts/phone_answers.py": "pair-and-answer board chief live",
    "scripts/phone_loft.py": "remaining",
    "scripts/phone_runway.py": "remaining",
    "ios/Greenlight/Runway.swift": "remaining",
    "ios/Greenlight/Goals.swift": "remaining",
    **{f"ios/GreenlightUITests/{name}.swift": shard for shard, names in PHONE.items() for name in names.split(",")},
}


def iphone_matrix() -> list[dict[str, str]]:
    rows = []
    excluded = ["GreenlightUITests/Notifications"]
    for shard, names in PHONE.items():
        tests = [f"GreenlightUITests/{name}" for name in names.split(",")]
        excluded.extend(tests)
        row = dict(shard=shard, flag="--only", tests=",".join(tests))
        if shard in ("chief", "live"):
            row["show_secs"] = "30"
        rows.append(row)
    # Includes unit tests, new UI suites and everything outside the four named shards.
    # Start the longest shard beside pairing so it doesn't run alone at the end of the two-worker queue.
    rows.insert(1, dict(shard="remaining", flag="--skip", tests=",".join(excluded)))
    return rows


def affected(paths: list[str]) -> tuple[set[str], set[str]]:
    native: set[str] = set()
    phone: set[str] = set()
    for path in paths:
        if path.startswith(("ios/", "scripts/phone_")) or path in ("scripts/ios.py", "scripts/away.py", "tests/ios_fixture.py"):
            if path not in PHONE_PATHS:
                phone.update((*PHONE, "remaining"))
            else:
                phone.update(PHONE_PATHS[path].split())
        elif path.startswith(("app/", "tests/test_uitest")):
            for pattern, shards in DESKTOP_PATHS.items():
                if fnmatch.fnmatchcase(path, pattern):
                    native.update(shards.split())
                    break
            else:
                native.update(NATIVE)
        elif path.startswith((".github/", "scripts/", "tests/")) or path == "Makefile":
            return set(NATIVE), {*PHONE, "remaining"}
    return native or set(NATIVE), phone or {*PHONE, "remaining"}


def needs_swift(paths: list[str]) -> bool:
    return not paths or any(p not in DESKTOP_PATHS or p.endswith(".swift") for p in paths)


def matrices(paths: list[str], enabled: set[str]) -> dict[str, list[dict[str, str]]]:
    native, phone = affected(paths)
    ios = [row for row in iphone_matrix() if "ios" not in enabled or row["shard"] in phone]
    if not any(row["shard"] == "remaining" for row in ios):
        # The full matrix runs unit tests in remaining. Keep them in one selected simulator instead.
        ios[0]["tests"] += ",GreenlightTests"
    return {
        "desktop": [dict(name=name, suites=suites) for name, suites in NATIVE.items()
                    if "desktop" not in enabled or name in native],
        "ios": ios,
    }


def emit() -> None:
    paths = []
    if os.environ["GITHUB_EVENT_NAME"] == "pull_request":
        diff = subprocess.run(["git", "diff", "--name-only", "-z", "--no-renames", "HEAD^1..HEAD"], stdout=subprocess.PIPE)
        if diff.returncode == 0:
            paths = os.fsdecode(diff.stdout).split("\0")[:-1]
    native, phone = affected(paths)
    print("Proposed native:", sorted(native), "iPhone:", sorted(phone))
    enabled = {name.strip() for name in os.getenv("CI_AFFECTED", "").split(",")}
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as out:
        print(f"skip_swift={str('desktop' in enabled and not needs_swift(paths)).lower()}", file=out)
        if needs_swift(paths):
            native.add("swift")
        print(f"shadow={','.join(sorted(native))}/{','.join(sorted(phone))}", file=out)
        for platform, rows in matrices(paths, enabled).items():
            print(f"{platform}={json.dumps({'include': rows})}", file=out)


if __name__ == "__main__":
    diag.install("ci_matrix")
    with diag.span("ci_matrix"):
        emit()
