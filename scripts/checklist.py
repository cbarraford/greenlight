#!/usr/bin/env python3
"""The checks a change must pass, picked from `.greenlight/checklist.md` by the files it touches.

  checklist.py [--base origin/main] [--all]     from anywhere in the worktree

One item per `- ` line: "- `app/*.html` (when it applies): what to drive and what must hold." The backticked names before
the first colon are its trigger: a path, a glob, `{a,b}`, a folder ending in `/`, or a bare file name. An item whose trigger
names no file of the repo is general, and always printed.

The list is read from the base branch, so a change can't drop the check that would catch it; the items it adds are printed
too. When the diff can't be worked out, every item is printed. The last line is always `end of checklist`: without it, the
output was cut. The file is text for people and agents to read: nothing in it is run, so it needs no approval (trust.py).
Stdlib only.
"""
from __future__ import annotations

import argparse
import fnmatch
import re
import subprocess
import sys
from collections.abc import Collection
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag

FILE = ".greenlight/checklist.md"
END = "end of checklist"


def parse(text: str) -> list[str]:
    """Its items, without their `- `. A wrapped line stays with its item."""
    items: list[str] = []
    for line in text.splitlines():
        if line.startswith("- "):
            items.append(line[2:].strip())
        elif items and line.strip() and not line.startswith("#"):
            items[-1] += "\n  " + line.strip()
    return items


def triggers(item: str) -> list[str]:
    head = re.split(r":(?:\s|$)", item, maxsplit=1)[0]
    out: list[str] = []
    for name in re.findall(r"`([^`]+)`", head):
        name = name.strip().removeprefix("./")
        m = re.search(r"\{([^{}]+)\}", name)
        out += [name[:m.start()] + x.strip() + name[m.end():] for x in m[1].split(",")] if m else [name]
    return [t for t in out if t]


def hits(pattern: str, rel: str) -> bool:
    """Does a trigger name this file (a repo-relative path)?"""
    if pattern.endswith("/"):
        return fnmatch.fnmatchcase(rel, pattern + "*")
    return fnmatch.fnmatchcase(rel, pattern) or ("/" not in pattern and fnmatch.fnmatchcase(rel.rsplit("/", 1)[-1], pattern))


def select(items: list[str], changed: Collection[str], tree: Collection[str]) -> tuple[list[str], list[str]]:
    """(the items changed files trigger, the general ones: their trigger names nothing in the repo)."""
    matched: list[str] = []
    general: list[str] = []
    for item in items:
        pats = triggers(item)
        if any(hits(p, f) for p in pats for f in changed):
            matched.append(item)
        elif not any(hits(p, f) for p in pats for f in tree):
            general.append(item)
    return matched, general


def _git(root: str, *args: str) -> str | None:
    """git's output, or None when it failed."""
    try:
        p = subprocess.run(["git", "-C", root, *args], capture_output=True, text=True, errors="replace", timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


def _names(out: str | None) -> set[str] | None:
    return None if out is None else {x for x in out.split("\0") if x}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    ap.add_argument("--base", default="origin/main", help="the branch the change merges into (default: origin/main)")
    ap.add_argument("--all", action="store_true", help="every item, whatever changed")
    a = ap.parse_args(argv)
    root = (_git(".", "rev-parse", "--show-toplevel") or "").removesuffix("\n")
    if not root:
        print("checklist: not in a git checkout", file=sys.stderr)
        return 1
    here = Path(root) / FILE
    mine = parse(here.read_text(encoding="utf-8", errors="replace")) if here.is_file() else []
    sha = (_git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{a.base}^{{commit}}") or "").strip()
    listed = _git(root, "ls-tree", "--full-tree", "--name-only", sha, "--", FILE) if sha else ""
    text = _git(root, "show", f"{sha}:{FILE}") if listed else ""
    if listed is None or text is None:  # never pass this branch's own list off as the base's
        print(f"checklist: can't read {FILE} on {a.base}", file=sys.stderr)
        return 1
    base = parse(text)
    items = base + [i for i in mine if i not in base]
    if not items:
        print(f"checklist: no items in {FILE}, here or on {a.base}", file=sys.stderr)
        return 1
    changed = _names(_git(root, "diff", "--name-only", "--no-renames", "-z", "--merge-base", sha)) if sha else None
    new = _names(_git(root, "ls-files", "--others", "--exclude-standard", "-z"))
    tree = _names(_git(root, "ls-files", "-z"))
    general: list[str] = []
    if a.all or changed is None or new is None or tree is None:
        if not a.all:
            print(f"checklist: can't compare with {a.base}, so here is every item", file=sys.stderr)
        matched = items
    else:
        matched, general = select(items, changed | new, tree | changed | new)
    print(f"{len(matched) + len(general)} of {len(items)} items: {len(matched)} for the files you changed, {len(general)} general.\n")
    print("\n".join(f"- {i}" for i in matched + general))
    print(f"\n{END}")
    return 0


if __name__ == "__main__":
    diag.install("checklist")
    sys.exit(main())
