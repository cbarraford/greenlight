#!/usr/bin/env python3
"""Zero-npm stdlib assembler for shared WebView CSS/JS modules under `app/web/shared/`.

    python3 scripts/web_build.py generate   # sync shared source blocks into app/dashboard.html & app/terminal.html
    python3 scripts/web_build.py check      # fail when any page block drifts from its source file

Preserves strict inline-only CSP (`script-src 'unsafe-inline'`, no `'self'` needed on dashboard/stage),
single-file `stageWeb` sandboxing, V8 JS coverage line mapping, and Playwright global-scope test compatibility.
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class BlockSpec:
    name: str
    source: str
    kind: str  # "css" | "js"
    pages: tuple[str, ...]

    @property
    def start_marker(self) -> str:
        return f"/* {self.name}:start */" if self.kind == "css" else f"// {self.name}:start"

    @property
    def end_marker(self) -> str:
        return f"/* {self.name}:end */" if self.kind == "css" else f"// {self.name}:end"


BLOCKS: tuple[BlockSpec, ...] = (
    BlockSpec("usage-meters", "app/web/shared/usage_meters.css", "css", ("app/dashboard.html", "app/terminal.html")),
    BlockSpec("usage-meters", "app/web/shared/usage_meters.js", "js", ("app/dashboard.html", "app/terminal.html")),
    BlockSpec("lifecycle-shared", "app/web/shared/lifecycle.js", "js", ("app/dashboard.html", "app/terminal.html")),
    BlockSpec("web:sessions", "app/web/shared/sessions.js", "js", ("app/dashboard.html", "app/terminal.html")),
    BlockSpec("footer-fit", "app/web/shared/footer.js", "js", ("app/dashboard.html", "app/terminal.html")),
)


def render_block(spec: BlockSpec, root: Path = ROOT) -> str:
    src = (Path(root) / spec.source).read_text(encoding="utf-8").rstrip()
    if spec.kind == "js" and re.search(r"</script", src, re.I):
        raise ValueError(f"{spec.source} cannot contain a closing </script> tag")
    if spec.kind == "css" and re.search(r"</style", src, re.I):
        raise ValueError(f"{spec.source} cannot contain a closing </style> tag")
    return f"{spec.start_marker}\n{src}\n{spec.end_marker}"


def _pattern(spec: BlockSpec) -> re.Pattern[str]:
    return re.compile(rf"{re.escape(spec.start_marker)}.*?{re.escape(spec.end_marker)}", re.S)


def _replace_once(pat: re.Pattern[str], text: str, replacement: str) -> str:
    return pat.sub(lambda _m: replacement, text, count=1)


def generate(root: Path = ROOT) -> list[str]:
    root = Path(root)
    changed: list[str] = []
    by_page: dict[str, list[BlockSpec]] = {}
    for spec in BLOCKS:
        for page in spec.pages:
            by_page.setdefault(page, []).append(spec)
    for rel, specs in sorted(by_page.items()):
        path = root / rel
        text = path.read_text(encoding="utf-8")
        new_text = text
        for spec in specs:
            pat = _pattern(spec)
            if not pat.search(new_text):
                raise ValueError(f"{rel}: missing markers {spec.start_marker} .. {spec.end_marker}")
            want = render_block(spec, root)
            new_text = _replace_once(pat, new_text, want)
        if new_text != text:
            path.write_text(new_text, encoding="utf-8")
            changed.append(rel)
    return changed


def check(root: Path = ROOT) -> list[str]:
    root = Path(root)
    errs: list[str] = []
    for spec in BLOCKS:
        want = render_block(spec, root)
        pat = _pattern(spec)
        for rel in spec.pages:
            text = (root / rel).read_text(encoding="utf-8")
            found = pat.findall(text)
            if len(found) != 1:
                errs.append(f"{rel}: expected 1 `{spec.name}` ({spec.kind}) block, found {len(found)}")
            elif found[0] != want:
                errs.append(f"{rel}: `{spec.name}` ({spec.kind}) differs from {spec.source}: run `web_build.py generate`")
    return errs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=("generate", "check"))
    ap.add_argument("--root", default=str(ROOT), help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    root = Path(args.root)
    with diag.span("web_build", op=args.cmd) as sp:
        if args.cmd == "generate":
            changed = generate(root)
            sp["rows"] = len(changed)
            print("\n".join(f"wrote {c}" for c in changed) or "ok  web modules already inlined")
            return 0
        errs = check(root)
        sp["rows"] = len(errs)
    for err in errs:
        print(f"WEB_BUILD FAIL: {err}", file=sys.stderr)
    if not errs:
        print(f"ok  {len(BLOCKS)} shared web block(s) match their sources")
    return 1 if errs else 0


if __name__ == "__main__":
    diag.install("web_build")
    sys.exit(main())
