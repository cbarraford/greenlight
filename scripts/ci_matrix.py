"""Report proposed Mac job selection without changing any CI checks. Unrecognized inputs keep the entire affected platform."""
from __future__ import annotations

import fnmatch
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402

NATIVE = {"floors", "settings", "multi"}
PHONE = {
    "pair-and-answer": "PairAndAnswer",
    "board": "CenterBoard",
    "widgets": "AnswersOnHome,RunwayOnHome,CenterOnHome,CenterRedraw",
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


def emit() -> None:
    paths = []
    if os.environ["GITHUB_EVENT_NAME"] == "pull_request":
        diff = subprocess.run(["git", "diff", "--name-only", "-z", "--no-renames", "HEAD^1..HEAD"], stdout=subprocess.PIPE)
        if diff.returncode == 0:
            paths = os.fsdecode(diff.stdout).split("\0")[:-1]
    native, phone = affected(paths)
    print("Proposed native:", sorted(native), "iPhone:", sorted(phone))
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as out:
        if needs_swift(paths):
            native.add("swift")
        print(f"shadow={','.join(sorted(native))}/{','.join(sorted(phone))}", file=out)


if __name__ == "__main__":
    diag.install("ci_matrix")
    with diag.span("ci_matrix"):
        emit()
