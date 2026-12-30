#!/usr/bin/env python3
"""Graded verification rubric, diff-driven tier classifier, PNG diff, and HTML dossier renderer.

    verify_grade.py classify [--base REF] [--files F...] [--json]
    verify_grade.py grade <bundle.json> [--out report.json] [--json]
    verify_grade.py diff-png <base.png> <head.png> [--json]

Stdlib only, Python 3.10+. No greenlight.py import at module level so greenlight.py can import this cleanly.
"""
from __future__ import annotations

import argparse
import html
import importlib
import json
import os
import re
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path
from typing import Any

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402

DEFAULT_PASS_AVG = 4.0
DEFAULT_FLOOR = 3.0
SCORE_MIN, SCORE_MAX = 1.0, 5.0

DIMENSIONS: tuple[dict[str, Any], ...] = (
    {
        "key": "goal_fit",
        "title": "Goal & User-Value Fit",
        "always": True,
        "rubric": (
            "Rate how well the tried-out change fulfills the real user goal (not just literal compliance). "
            "1: broken or misses goal; 2: partial or misleading; 3: works for basic case but rough; "
            "4: cleanly solves the goal and feels solid; 5: thorough, crisp, and directly improves the workflow."
        ),
    },
    {
        "key": "surface_realism",
        "title": "Real-Surface & Edge Resilience",
        "always": True,
        "rubric": (
            "Rate whether the change was proven at the real user surface across edge/error paths (empty, cancel, "
            "reload, invalid input, dense data) rather than happy-path or mocks alone. "
            "1: untested or mocked; 2: happy path only; 3: basic surface check with 1 edge; "
            "4: real surface + multiple edges verified; 5: adversarial/stress/reload edges proven clean."
        ),
    },
    {
        "key": "ux_craft",
        "title": "UX & Visual Craft",
        "always": False,
        "rubric": (
            "Rate UI/visual polish against the repository's design spec and UI conventions (visual hierarchy, "
            "light+dark parity, contrast, responsive widths, native feel, clean copy). "
            "1: broken layout or severe regression; 2: noticeable visual/contrast defects; 3: acceptable with minor rough spots; "
            "4: clean, native-feeling, consistent across themes; 5: crisp, restrained, and cohesive."
        ),
    },
    {
        "key": "ergonomics",
        "title": "Ergonomics & Side Effects",
        "always": True,
        "rubric": (
            "Rate responsiveness, keyboard/focus flow, clean state persistence/teardown, and absence of console, "
            "page, crash, or diagnostic side-effect defects. "
            "1: crashes or corrupts state; 2: noticeable lag/errors/stale state; 3: works with minor friction; "
            "4: clean teardown, zero runtime errors, smooth flow; 5: fast, zero side effects, ergonomic."
        ),
    },
    {
        "key": "proof_completeness",
        "title": "Proof Completeness",
        "always": True,
        "rubric": (
            "Rate how completely the touched surfaces were actually exercised vs. left unproven. "
            "1: major touched surfaces skipped; 2: significant unproven gaps; 3: core tested with minor gaps; "
            "4: all touched surfaces exercised with clear evidence; 5: full diff-matched matrix proven with artifacts."
        ),
    },
)

DIM_MAP = {d["key"]: d for d in DIMENSIONS}
DIM_KEYS = tuple(d["key"] for d in DIMENSIONS)
UI_TIERS = frozenset({"web", "ios", "swift", "macos", "full"})
TIERS = frozenset({"docs", "code", "python", *UI_TIERS})
_TIER_RANK = {"docs": 0, "code": 1, "python": 1, "web": 2, "ios": 3, "macos": 4, "swift": 5, "full": 6}
# web_env.py's checks: for a web-tier verdict they stand in for the make targets (a web repo has no `make test-js`).
WEB_ENV_GATES = ("dev_server_health", "screenshots", "console_errors", "page_errors", "network_failures")
PRODUCER_GATES = {"web": frozenset(WEB_ENV_GATES)}  # tier -> the one producer's exact checks that replace its make targets
_MINOR_RE = re.compile(r"\W*(?:minor|nit(?:pick)?|low|cosmetic|trivial)\s*(?:[:)\]]|[-–—]\s)", re.I)  # a tag, not "low-level …"
_NO_DEFECT_RE = re.compile(r"\W*(?:none|n/?a|no defects?(?: found)?)\W*\Z", re.I)
PURE_DOCS_EXTS = frozenset({".md", ".txt", ".rst"})
# Text an agent acts on, so a change to it is a change in behaviour: instruction files, prompts, skills, lifecycles, and hidden folders (CI).
_AGENT_TEXT_RE = re.compile(r"(?:.*/)?(?:\.[^/]+/.*|(?:lifecycles|prompts|skills)/.*|\.?(?:agents|claude|gemini|skill)(?:\.[^/]+)?\.md)", re.I)
# Tests the tier's own gates run: not the app-launching UI suites, which test-py leaves out, nor a nested Swift file, never compiled.
_TEST_FILE_RE = re.compile(r"tests/(?:conftest\.py|test_(?!uitest(?!_unit\.py$))[^/]+\.(?:py|cjs))|app/Tests/[^/]+\.swift")
_SAFE_IMG_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_SCORE_RE = re.compile(r"^([a-z_]+)=([0-9]+(?:\.[0-9]+)?)(?::(.*))?\Z", re.S)


def thresholds(config: dict[str, Any] | None = None) -> dict[str, float]:
    """Active grading thresholds from config['verify'] (clamped to 1.0..5.0)."""
    v = (config or {}).get("verify") if isinstance(config, dict) else None
    v = v if isinstance(v, dict) else {}
    raw_avg = v.get("pass_avg", DEFAULT_PASS_AVG)
    raw_floor = v.get("floor", DEFAULT_FLOOR)
    try:
        pass_avg = max(SCORE_MIN, min(SCORE_MAX, float(raw_avg)))
    except (TypeError, ValueError):
        pass_avg = DEFAULT_PASS_AVG
    try:
        floor = max(SCORE_MIN, min(pass_avg, float(raw_floor)))
    except (TypeError, ValueError):
        floor = min(DEFAULT_FLOOR, pass_avg)
    return {"pass_avg": round(pass_avg, 2), "floor": round(floor, 2)}


def _norm_rel_path(rel: str) -> str:
    p = rel.replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _file_categories(rel: str) -> set[str]:
    p = _norm_rel_path(rel)
    pl = p.lower()
    if p.startswith(("app/Sources/", "app/Tests/", "app/Tools/")) or p in ("app/build.sh", "app/bundle.sh", "app/release.sh"):
        return {"swift"}
    if (p.startswith(("app/", "brand/")) and pl.endswith((".html", ".js", ".css", ".svg", ".md"))) or (p.startswith("tests/") and pl.endswith(".cjs")):
        return {"web"}
    # the iPhone app's own folders whole; of another repo's ios/ only the code: its config never owes a make target it lacks
    if p.startswith(("ios/Greenlight/", "ios/GreenlightTests/", "ios/GreenlightUITests/")) or (
            p.startswith("ios/") and pl.endswith((".swift", ".entitlements"))):
        return {"ios"}
    if pl.endswith((".tsx", ".jsx", ".vue", ".svelte", ".astro", ".html", ".css", ".scss")):
        return {"web"}
    if pl.endswith((".swift", ".entitlements")) or p in ("Package.swift", "project.yml", "Project.swift"):
        return {"macos"}
    if (p.startswith(("scripts/", "tests/")) and pl.endswith(".py")) or p.startswith(("prompts/", "lifecycles/", ".githooks/")) or pl.endswith(".sh"):
        return {"python"}
    if pl.endswith((".md", ".txt", ".rst", ".json", ".toml", ".yml", ".yaml")):
        return {"docs"}
    return {"code"}


def _pick_tier(cats: set[str]) -> str:
    if "swift" in cats:
        return "full" if ("web" in cats or "python" in cats) else "swift"
    for name in ("macos", "ios", "web", "python", "code"):
        if name in cats:
            return name
    return "docs"


def _gates_for(cats: set[str], tier: str) -> list[str]:
    """The hard gates (make targets) a diff in these categories, at this tier, must run."""
    if tier == "code" and not (cats - {"code", "docs"}):
        return []
    gates: list[str] = ["lint"]
    if "python" in cats or tier == "full":
        gates.append("test-py")
    if cats & {"web", "swift"} or tier == "full":
        gates.extend(["test-js", "test-webkit"])
    if "swift" in cats or tier == "full":
        gates.extend(["typecheck", "test-swift", "test-ui"])
    if "ios" in cats:
        gates.append("test-ios")
    if "macos" in cats:
        gates.extend(["macos-test", "macos-snap"])
    return list(dict.fromkeys(gates))


def tier_gates(tier: str) -> list[str]:
    """The least set of hard gates any diff at `tier` requires ([] for an unknown or empty tier)."""
    return _gates_for({tier}, tier) if tier in TIERS else []


def stricter_tier(*tiers: Any) -> str:
    """The tier that asks the most of a verdict, ranked as `_pick_tier` picks them; "" when none is given."""
    known = [str(t) for t in tiers if t]
    return max(known, key=lambda t: _TIER_RANK.get(t, -1)) if known else ""


MAKE_TARGETS = frozenset({"lint", "test-py", "test-js", "test-webkit", "typecheck", "test-swift", "test-ui", "test-ios", "macos-test", "macos-snap"})
_MAKEFILE_TRYOUT_GATES = frozenset({"lint", "test-py", "test-js", "test-webkit", "typecheck", "test-swift", "test-ui", "test-ios"})


def repo_runs_gates(path: str | Path, gates: Any) -> bool:
    """True when the worktree declares `.greenlight-tryout.json` or a `Makefile` with every required tryout target
    (orchestrate's cheap pre-bake check; the verify floor asks make itself, `repo_make_targets`)."""
    root = Path(path)
    req = list(gates or ())
    opted_in = (root / ".greenlight-tryout.json").is_file()
    if opted_in and "test-ios" not in req:
        return True
    try:
        text = (root / "Makefile").read_text(errors="replace")
    except OSError:
        return False
    if opted_in:  # it opted in before test-ios existed: a missing target is no failure to hand the builder
        req = ["test-ios"]
    return bool(req) and all(g in _MAKEFILE_TRYOUT_GATES and re.search(rf"^{re.escape(g)}\s*:", text, re.M) for g in req)


def repo_make_targets(path: str | Path) -> set[str]:
    """The tryout make targets this worktree has (all of them with a `.greenlight-tryout.json` opt-in, as tryout reads it).
    Asks make itself (`make -n`: variables, includes and multi-target rules resolved); only make's own "no rule" counts
    as absent, so when make can't answer every target counts as there. `make -n` parses the Makefile, so its
    `$(shell …)`, remade includes and `+` lines run: only call it in a checkout whose make gates the caller runs anyway."""
    root = Path(path)
    if (root / ".greenlight-tryout.json").is_file():
        return set(MAKE_TARGETS)
    if not any((root / n).is_file() for n in ("GNUmakefile", "makefile", "Makefile")):
        return set()
    try:
        return {t for t in MAKE_TARGETS if not _make_lacks(root, t)}
    except (OSError, subprocess.SubprocessError):
        return set(MAKE_TARGETS)  # ponytail: no make, or it hung: assume present (never pass without a gate it may have)


def _make_lacks(root: Path, target: str) -> bool:
    """True only when make itself says it has no rule for `target` (a dry run: nothing is built)."""
    env = {k: v for k, v in os.environ.items() if k not in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL", "MAKEFILES")}
    p = subprocess.run(["make", "-C", str(root), "-r", "-n", target], capture_output=True, text=True,
                       timeout=20, stdin=subprocess.DEVNULL, env={**env, "LC_ALL": "C"})
    t = re.escape(target)  # the outer make's own line ("make:", never a recursive "make[1]:")
    return p.returncode != 0 and bool(re.search(rf"^\S*make: (?:\*\*\* No rule to make target [`']{t}'\.|don't know how to make "
                                                rf"{t}\b)", p.stderr, re.M))


def producer_profile(declared: Any, tier: str) -> bool:
    """True when `declared` holds every check of the producer that stands in for `tier`'s make targets (plus any the
    repo can run); its list is then the whole requirement."""
    names = frozenset(str(g).strip() for g in (declared or ()) if str(g).strip())
    own = PRODUCER_GATES.get(tier)
    return own is not None and own <= names


def blocking_defects(defects: Any) -> list[str]:
    """Defects that block a pass: every one not marked minor (`minor:`, `nit:`, `low:`, `cosmetic:`, `trivial:`, or `- `/`)`/`]`
    after the tag); untagged ones count as major. A bare "none" or "n/a" is no defect."""
    return [d for d in (str(x).strip() for x in (defects or ())) if d and not _MINOR_RE.match(d) and not _NO_DEFECT_RE.match(d)]


def classify_diff(files: list[str]) -> dict[str, Any]:
    """Classify changed file paths into a verification tier, required gates, and required rubric dimensions."""
    cats: set[str] = set()
    for f in files or ():
        if isinstance(f, str) and f.strip():
            cats.update(_file_categories(f.strip()))
    cats = cats or {"docs"}
    tier = _pick_tier(cats)
    dedup_gates = _gates_for(cats, tier)
    ux_required = tier in UI_TIERS
    req_dims = [d["key"] for d in DIMENSIONS if d["always"] or (ux_required and d["key"] == "ux_craft")]
    return {
        "tier": tier,
        "tiers": sorted(cats),
        "needs_mac": bool(cats & {"swift", "web", "ios", "macos"}),
        "ux_required": ux_required,
        "pure_docs": is_pure_docs_diff(files or []),
        "tests_only": is_tests_only_diff(files or []),
        "required_gates": dedup_gates,
        "required_dimensions": req_dims,
        "file_count": len([f for f in (files or ()) if isinstance(f, str) and f.strip()]),
    }


def is_pure_docs_diff(files: list[str]) -> bool:
    """True when a non-empty diff touches only pure documentation files: .md/.txt/.rst outside app/brand/scripts/tests, never agent instructions."""
    cleaned = [_norm_rel_path(f) for f in (files or ()) if isinstance(f, str) and f.strip()]
    if not cleaned:
        return False
    for p in cleaned:
        if p.startswith(("app/", "brand/", "scripts/", "tests/")) or _AGENT_TEXT_RE.fullmatch(p):
            return False
        if Path(p).suffix.lower() not in PURE_DOCS_EXTS:
            return False
    return True


def is_tests_only_diff(files: list[str]) -> bool:
    """True when a diff changes at least one test the gates run, and beyond such tests only pure docs."""
    cleaned = [_norm_rel_path(f) for f in (files or ()) if isinstance(f, str) and f.strip()]
    rest = [p for p in cleaned if not _TEST_FILE_RE.fullmatch(p)]
    return len(rest) < len(cleaned) and (not rest or is_pure_docs_diff(rest))


DEFAULT_BASE = "origin/main"


def _git_ref_exists(root: str, ref: str) -> bool:
    if not ref or ref.startswith("-"):
        return False
    p = subprocess.run(
        ["git", "-C", root, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"],
        capture_output=True, text=True, timeout=15,
    )
    return p.returncode == 0 and bool(p.stdout.strip())


def _git_symbolic_full_name(root: str, ref: str) -> str:
    if not ref or ref.startswith("-"):
        return ""
    p = subprocess.run(
        ["git", "-C", root, "rev-parse", "--symbolic-full-name", "--verify", "-q", ref],
        capture_output=True, text=True, timeout=15,
    )
    return p.stdout.strip() if p.returncode == 0 else ""


def _git_exact_ref_oid(root: str, full_ref: str) -> str:
    """Return the exact object id for a full refname (`refs/...`) via `show-ref --verify`, or '' if absent."""
    if not full_ref.startswith("refs/"):
        return ""
    p = subprocess.run(
        ["git", "-C", root, "show-ref", "--verify", full_ref],
        capture_output=True, text=True, timeout=15,
    )
    return p.stdout.strip().split(" ", 1)[0] if p.returncode == 0 and p.stdout.strip() else ""


def _git_exact_ref_present_or_bad(root: str, full_ref: str) -> bool:
    """True unless `show-ref --verify -q` confirms clean absence (`rc == 1`).
    Catches valid direct refs (commit/tree/blob) as well as corrupt/missing-object refs (`rc == 128`)."""
    if not full_ref.startswith("refs/"):
        return False
    p = subprocess.run(
        ["git", "-C", root, "show-ref", "--verify", "-q", full_ref],
        capture_output=True, text=True, timeout=15,
    )
    return p.returncode != 1


def _git_symbolic_ref_target(root: str, ref: str) -> tuple[bool, str]:
    """Inspect a ref without recursing (`symbolic-ref --no-recurse -q`).
    Returns `(is_symbolic_or_error, immediate_target)`: `(False, '')` only when `ref` is not a symbolic ref."""
    if not ref or ref.startswith("-"):
        return False, ""
    p = subprocess.run(
        ["git", "-C", root, "symbolic-ref", "--no-recurse", "-q", ref],
        capture_output=True, text=True, timeout=15,
    )
    if p.returncode == 0:
        return True, p.stdout.strip()
    if p.returncode == 1:
        return False, ""
    return True, ""


def _parse_remote_ref_scope(ref: str, remote: str | None) -> tuple[str, str] | None:
    """Normalize a remote-tracking candidate into `(full_ref, remote_prefix)` under `refs/remotes/`, or None."""
    cand = (ref or "").strip()
    if not cand or cand.startswith("-"):
        return None
    if cand.startswith("refs/"):
        if not cand.startswith("refs/remotes/"):
            return None
        full = cand
    else:
        full = f"refs/remotes/{cand}"
    rel = full.removeprefix("refs/remotes/")
    if remote:
        rem_prefix = f"refs/remotes/{remote}/"
        return (full, rem_prefix) if full.startswith(rem_prefix) else None
    if "/" not in rel:
        return None
    return full, f"refs/remotes/{rel.split('/', 1)[0]}/"


def resolve_remote_ref(cwd: str | Path, ref: str, *, remote: str | None = None) -> str | None:
    """Resolve a remote-tracking ref candidate (`origin/main`, `origin/HEAD`, or `refs/remotes/...`)
    strictly within its own remote under `refs/remotes/`. `<remote>/HEAD` must be a single-hop
    symbolic ref to a non-symbolic branch under the same remote; non-HEAD refs must be direct
    (non-symbolic) commits. Returns a short `remote/branch` name when unambiguous, or the full
    `refs/remotes/...` name when a local branch/tag shadows the short name; None otherwise."""
    root = str(cwd)
    parsed = _parse_remote_ref_scope(ref, remote)
    if parsed is None:
        return None
    full, rem_prefix = parsed
    is_sym, imm_target = _git_symbolic_ref_target(root, full)
    if full == f"{rem_prefix}HEAD":
        if not is_sym or not imm_target or imm_target == full or not imm_target.startswith(rem_prefix):
            return None
        if _git_symbolic_ref_target(root, imm_target)[0]:
            return None
        target_full = imm_target
    else:
        if is_sym:
            return None
        target_full = full
    oid = _git_exact_ref_oid(root, target_full)
    if not oid or not _git_ref_exists(root, oid):
        return None
    short = target_full.removeprefix("refs/remotes/")
    if _git_symbolic_full_name(root, short) == target_full:
        return short
    return target_full


def _default_base_candidates(root: str) -> tuple[str, list[str]]:
    """(authoritative_remote, remote-tracking default-branch candidates)."""
    try:
        import ade_common  # noqa: PLC0415
    except ImportError:
        return "origin", ["origin/HEAD", "origin/main", "origin/master"]
    rem = ade_common.base_remote_name(root) or "origin"
    cands = list(ade_common.default_branch_refs(root))
    rem_prefix = f"{rem}/"
    rem_cands = [c for c in cands if c.startswith(rem_prefix)]
    return (rem, rem_cands) if rem_cands else (rem, cands)


def resolve_base_ref(cwd: str | Path = ".", base: str | None = None) -> str:
    """Resolve `base` to a commit-ish present in `cwd`.

    When `base` is `None` (omitted), resolve the repo's configured remote default branch (fork base
    remote via `gh-resolved = base`, `<remote>/HEAD`, `<remote>/main`, `<remote>/master`) strictly
    within its remote under `refs/remotes/`, failing closed if `<remote>/HEAD` is present but
    dangling, cyclic, direct, or cross-remote. When `base` is explicitly supplied (including blank
    strings), resolve only that ref and fail closed with ValueError if invalid or unresolvable.
    """
    root = str(cwd)
    if base is not None:
        req = base.strip()
        if not req or req.startswith("-"):
            raise ValueError(f"invalid git base ref: {base!r}")
        if _git_ref_exists(root, req):
            return req
        raise ValueError(f"cannot resolve git base ref {base!r} in {root} (fetch it or pass --base)")
    rem, cands = _default_base_candidates(root)
    head_full = f"refs/remotes/{rem}/HEAD"
    head_sym, head_target = _git_symbolic_ref_target(root, head_full)
    if head_sym or _git_exact_ref_present_or_bad(root, head_full):
        resolved = resolve_remote_ref(root, head_full, remote=rem)
        if resolved:
            return resolved
        detail = f" -> {head_target!r}" if head_target else ""
        raise ValueError(f"configured remote default {rem}/HEAD{detail} cannot be resolved in {root} (fetch it or pass --base)")
    for cand in cands:
        if cand == f"{rem}/HEAD":
            continue
        resolved = resolve_remote_ref(root, cand, remote=rem)
        if resolved:
            return resolved
    raise ValueError(f"cannot resolve default git base ref in {root} (fetch the remote default branch or pass --base)")


def diff_files_git(cwd: str | Path = ".", base: str | None = None) -> list[str]:
    """List changed files relative to `base` plus uncommitted worktree changes.
    Fails closed (raises ValueError/RuntimeError) if `base` cannot be resolved or git fails."""
    root = str(cwd)
    resolved = resolve_base_ref(root, base)
    out: set[str] = set()
    for argv in (
        ["git", "-C", root, "-c", "core.quotepath=false", "diff", "--name-only", "--no-renames", f"{resolved}...HEAD"],  # a rename counts both sides
        ["git", "-C", root, "-c", "core.quotepath=false", "diff", "--name-only", "--no-renames"],
        ["git", "-C", root, "-c", "core.quotepath=false", "diff", "--cached", "--name-only", "--no-renames"],
        ["git", "-C", root, "-c", "core.quotepath=false", "ls-files", "--others", "--exclude-standard"],
    ):
        p = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        if p.returncode != 0:
            detail = (p.stderr or p.stdout or "").strip()
            raise RuntimeError(f"git {argv[5]} failed (exit {p.returncode}): {detail or 'unknown error'}")
        out.update(line.strip() for line in p.stdout.splitlines() if line.strip())
    return sorted(out)


def deletes_files(cwd: str | Path, base: str) -> bool:
    """Whether the branch's commits, or those plus uncommitted changes, delete, move or retype a file of `base`. Git's word, not the disk's: a leftover
    copy or a case-only rename on a Mac still looks present there. True when git can't say."""
    if not (base or "").strip():
        return True
    argv = ["git", "-C", str(cwd), "diff", "--merge-base", "--name-only", "--no-renames", "--diff-filter=DT", base]
    for head in (["HEAD"], []):
        try:
            p = subprocess.run([*argv, *head, "--"], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return True
        if p.returncode != 0 or p.stdout.strip():
            return True
    return False


def parse_score_arg(item: str) -> tuple[str, dict[str, Any]]:
    """Parse CLI `--score dim=4.5[:optional note]` into `(dim, {'score': 4.5, 'note': ...})`."""
    m = _SCORE_RE.match((item or "").strip())
    if not m:
        raise ValueError(f"bad --score {item!r}: expected <dimension>=<1..5>[:<note>]")
    key, raw_val, note = m.group(1), m.group(2), (m.group(3) or "").strip()
    if key not in DIM_MAP:
        raise ValueError(f"unknown rubric dimension {key!r}: choose from {', '.join(DIM_KEYS)}")
    val = float(raw_val)
    if not (SCORE_MIN <= val <= SCORE_MAX):
        raise ValueError(f"score for {key} out of range ({val}): must be between {SCORE_MIN} and {SCORE_MAX}")
    entry: dict[str, Any] = {"score": round(val, 2)}
    if note:
        entry["note"] = note[:240]
    return key, entry


def normalize_scores(raw: Any) -> dict[str, dict[str, Any]]:
    """Normalize dict or CLI string list into `{dim: {'score': float, 'note'?: str}}`."""
    if not raw:
        return {}
    out: dict[str, dict[str, Any]] = {}
    if isinstance(raw, (list, tuple)):
        for item in raw:
            k, v = parse_score_arg(str(item))
            out[k] = v
        return out
    if not isinstance(raw, dict):
        raise ValueError("scores must be a dict or list of dim=score strings")
    for k, v in raw.items():
        if k not in DIM_MAP:
            raise ValueError(f"unknown rubric dimension {k!r}: choose from {', '.join(DIM_KEYS)}")
        if isinstance(v, dict):
            if "score" not in v:
                raise ValueError(f"missing 'score' for dimension {k}")
            val = float(v["score"])
            note = str(v.get("note") or "").strip()[:240]
        else:
            val, note = float(v), ""
        if not (SCORE_MIN <= val <= SCORE_MAX):
            raise ValueError(f"score for {k} out of range ({val}): must be between {SCORE_MIN} and {SCORE_MAX}")
        out[k] = {"score": round(val, 2), **({"note": note} if note else {})}
    return out


def infrastructure_reason(g: dict[str, Any]) -> str:
    """A test failure printed before a timeout still counts, even when the runner needed killing."""
    detail = str(g.get("detail") or "")
    if g.get("test_failed") or TEST_FAILURE.search(detail):
        return ""
    if g.get("timed_out") or (not g.get("ok") and "simctl list devices failed: xcrun timed out" in detail):
        return "timeout"
    if g.get("infrastructure") in ("simulator boot failed", "host lost", "timeout"):
        return str(g["infrastructure"])
    if not g.get("ok") and re.search(r"simctl boot(?:status)? failed|(?:failed|unable|timed out trying) to boot (?:the )?simulator|simulator failed to boot", detail, re.I):
        return "simulator boot failed"
    return ""


TEST_FAILURE = re.compile(
    r"(?m)^[ \t]*(?:(?:\[gw\d+\]\s+(?:\[\s*\d+%\]\s+)?)?FAILED\b(?!: iPhone tests,)|FAIL[: ]|(?:E\s+)?AssertionError|Test [Cc]ase .+ failed|"
    r"\S+::\S+\s+FAILED\b|[✘×]\s+|[1-9]\d* failed\b|Executed .+ with (?:\d+ tests? skipped and )?[1-9]\d* failures?|.*?\.swift:\d+(?::\d+)?: (?:error:|Expectation failed))"
)


def normalize_gates(raw: Any) -> list[dict[str, Any]]:
    """Normalize hard-gate results into `[{name, ok, secs?, detail?}]`."""
    if not raw:
        return []
    out: list[dict[str, Any]] = []
    for g in raw:
        if not isinstance(g, dict) or not str(g.get("name") or "").strip():
            continue
        item: dict[str, Any] = {"name": str(g["name"]).strip()[:64], "ok": g.get("ok") is True}
        if g.get("timed_out") or g.get("test_failed"):
            item["ok"] = False
        if reason := infrastructure_reason(g):
            item.update(ok=False, infrastructure=reason)
        if g.get("secs") is not None:
            item["secs"] = round(float(g["secs"]), 2)
        if g.get("detail"):
            item["detail"] = str(g["detail"]).strip()[:240]
        out.append(item)
    return out


def _computed_verdict(failed_gates, below_floor, blocking, unp, strict_unproven, avg, missing_dims,
                      req_gates, missing_gates, th, fasttrack):
    """(verdict, reason) from the grade's parts, worst first. A pass needs every required score and every required gate."""
    if failed_gates:
        return "fail", f"hard gate failed: {', '.join(failed_gates[:4])}"
    if below_floor:
        return "fail", f"below floor ({th['floor']:g}): " + ", ".join(f"{k}={s:g}" for k, s in below_floor)
    if blocking:
        return "fail", f"defect blocks pass ({len(blocking)} not marked minor)"
    if unp and strict_unproven:
        return "uncertain", f"unproven gap blocks automerge ({len(unp)} item{'s' if len(unp) != 1 else ''})"
    if avg is not None and avg < th["pass_avg"]:
        return "uncertain", f"borderline grade {avg:.2f}/5 (< {th['pass_avg']:g} ship bar)"
    if missing_dims and not fasttrack:
        return "uncertain", f"incomplete rubric: missing {', '.join(missing_dims)}"
    if not req_gates:
        return "uncertain", "no tier and no required gates: can't tell which hard gates had to run"
    if missing_gates:
        return "uncertain", f"required gates not run: {', '.join(missing_gates[:6])}"
    return "pass", (f"grade {avg:.2f}/5 (all gates green)" if avg is not None else f"all hard gates green ({fasttrack} fast-track)")


def required_scenario_names(required, scenarios) -> list[str]:
    """Keep pins declared by the runner, including placeholders from older bundles."""
    required = required if isinstance(required, list | tuple) else ()
    scenarios = scenarios if isinstance(scenarios, list | tuple) else ()
    legacy = (r.get("name") for r in scenarios if isinstance(r, dict)
              and (r.get("required") is True or r.get("note") == "pinned scenario"))
    return list(dict.fromkeys(name for name in (*required, *legacy) if isinstance(name, str) and name.strip()))


def scenario_outcomes(required, scenarios, sha) -> tuple[list[str], list[str]]:
    """Failure wins over a duplicate pass. A result needs evidence from the requested revision."""
    passed: set[str] = set()
    failed: set[str] = set()
    if not isinstance(scenarios, list | tuple):
        return [], list(required)
    for result in scenarios:
        if not isinstance(result, dict) or result.get("name") not in required or result.get("skipped") is True:
            continue
        revision = result.get("sha")
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{7,40}", revision):
            continue
        if not sha or not (sha.startswith(revision) or revision.startswith(sha)):
            continue
        if result.get("ok") is False:
            failed.add(result["name"])
        elif result.get("ok") is True and (result.get("evidence") or result.get("note")):
            passed.add(result["name"])
    return [name for name in required if name in failed], [name for name in required if name not in passed | failed]


def evaluate_grade(
    scores: Any = None,
    gates: Any = None,
    unproven: Any = (),
    defects: Any = (),
    tier: str = "",
    requested_verdict: str = "auto",
    config: dict[str, Any] | None = None,
    strict_unproven: bool = True,
    required_gates: Any = None,
    docs_fasttrack: bool | str = False,
    gate_floor: bool = True,
    required_scenarios: Any = (),
    scenarios: Any = (),
    sha: str = "",
    revision_verified: bool = True,
) -> dict[str, Any]:
    """Evaluate hard gates + rubric scores + defects + unproven gaps into an enforced verdict and scorecard.
    `required_gates` is the evidence producer's own list (tryout's plan, web_env's checks); else the tier's.
    `docs_fasttrack` (code callers only, never the CLI) lets a docs-tier diff with green gates pass without scores;
    `"tests"` does the same for a tests-only diff, whose tier still sets the gates it needs.
    `gate_floor=False` (code callers only: bughunt's patch review, never a verify receipt) requires only `required_gates`."""
    req = (requested_verdict or "auto").strip().lower()
    if req not in ("auto", "pass", "fail", "uncertain"):
        raise ValueError(f"bad requested verdict {requested_verdict!r}")
    th = thresholds(config)
    norm_scores = normalize_scores(scores)
    norm_gates = normalize_gates(gates)
    unp = [str(u).strip() for u in (unproven or ()) if str(u).strip()]
    defs = [str(d).strip() for d in (defects or ()) if str(d).strip()]
    blocking = blocking_defects(defs)
    infra = {g["name"]: g["infrastructure"] for g in norm_gates if g.get("infrastructure")}
    failed_gates = [g["name"] for g in norm_gates if not g["ok"] and not g.get("infrastructure")]
    vals = [(k, v["score"]) for k, v in norm_scores.items()]
    avg = round(sum(s for _, s in vals) / len(vals), 2) if vals else None
    min_dim, min_score = min(vals, key=lambda x: x[1]) if vals else (None, None)
    below_floor = [(k, s) for k, s in vals if s < th["floor"]]
    req_dims = [d["key"] for d in DIMENSIONS if d["always"] or (tier in UI_TIERS and d["key"] == "ux_craft")]
    missing_dims = [k for k in req_dims if k not in norm_scores]
    declared = [str(g).strip() for g in (required_gates or ()) if str(g).strip()]
    ran = {g["name"] for g in norm_gates}
    # a known producer's exact checks (web_env, bughunt) or a generic code tier replace the tier's make targets; any other list only adds to them
    own = producer_profile(declared, tier) or not gate_floor or tier == "code"
    floor = [] if own else tier_gates(tier)
    req_gates = list(dict.fromkeys([*floor, *declared])) if own or floor else []  # no tier: only a producer's list counts
    missing_gates = [g for g in req_gates if g not in ran]
    fasttrack = "" if vals else "tests" if docs_fasttrack == "tests" else "docs" if docs_fasttrack and tier == "docs" else ""
    computed, reason = _computed_verdict(failed_gates, below_floor, blocking, unp, strict_unproven, avg, missing_dims,
                                         req_gates, missing_gates, th, fasttrack)
    pins = required_scenario_names(required_scenarios or (), scenarios)
    failed_scenarios, missing_scenarios = scenario_outcomes(pins, scenarios, sha)
    if failed_scenarios:
        computed, reason = "fail", f"required scenario failed: {', '.join(failed_scenarios)}"
    elif computed != "fail" and (missing_scenarios or not revision_verified):
        computed = "uncertain"
        reason = (f"required scenarios unproven: {', '.join(missing_scenarios)}" if missing_scenarios
                  else "evidence did not verify the committed revision")
    if computed != "fail" and infra:
        computed, reason = "uncertain", "infrastructure: " + ", ".join(f"{k} ({v})" for k, v in infra.items())
    # auto and pass both take the computed verdict: nobody rubber-stamps a pass the grade doesn't reach.
    verdict = "fail" if req == "fail" or computed == "fail" else "uncertain" if req == "uncertain" else computed

    return {
        "verdict": verdict,
        "computed_verdict": computed,
        "average": avg,
        "min_score": min_score,
        "lowest_dim": min_dim,
        "scores": norm_scores,
        "gates": norm_gates,
        "failed_gates": failed_gates,
        "infrastructure_gates": list(infra),
        "below_floor": [{"dim": k, "score": s} for k, s in below_floor],
        "missing_dims": missing_dims,
        "required_gates": req_gates,
        "missing_gates": missing_gates,
        "required_scenarios": pins,
        "failed_scenarios": failed_scenarios,
        "missing_scenarios": missing_scenarios,
        "unproven_count": len(unp),
        "defect_count": len(defs),
        "blocking_defects": len(blocking),
        "thresholds": th,
        "reason": reason,
    }


def _evidence_context(bundle: dict[str, Any]) -> str:
    """Compact JSON state fed to decide.batch() for calibrated rubric scoring."""
    summary = {
        "goal": str(bundle.get("goal") or "")[:600],
        "tier": bundle.get("tier") or "",
        "diff_files": (bundle.get("diff_files") or [])[:40],
        "gates": normalize_gates(bundle.get("gates")),
        "scenarios": (bundle.get("scenarios") or [])[:15],
        "observations": str(bundle.get("observations") or "")[:3000],
        "defects": (bundle.get("defects") or [])[:20],
        "unproven": (bundle.get("unproven") or [])[:20],
        "telemetry": bundle.get("telemetry") or {},
        "screenshots_count": len(bundle.get("screenshots") or []),
    }
    return json.dumps(summary, indent=1)


def grade_bundle(
    bundle: dict[str, Any],
    decide_mod: Any = None,
    config: dict[str, Any] | None = None,
    gate_floor: bool = True,
) -> dict[str, Any]:
    """Grade an evidence bundle using explicit scores and/or System One (`decide.batch`) calibrated rubrics."""
    diff_files = bundle.get("diff_files") or []
    info = classify_diff(diff_files) if diff_files else {"tier": str(bundle.get("tier") or ""), "required_dimensions": list(DIM_KEYS)}
    tier = str(bundle.get("tier") or info["tier"])
    req_dims = [d["key"] for d in DIMENSIONS if d["always"] or (tier in UI_TIERS and d["key"] == "ux_craft")]
    scores = normalize_scores(bundle.get("scores"))
    provider = str(bundle.get("grader_provider") or ("manual" if scores else ""))
    uncalibrated = False

    norm_gates = normalize_gates(bundle.get("gates"))
    truncated_diff = isinstance(bundle.get("file_count"), int) and bundle["file_count"] > len(diff_files)
    is_docs_bundle = bundle["pure_docs"] is True if isinstance(bundle.get("pure_docs"), bool) else (
        not truncated_diff and is_pure_docs_diff(diff_files)
    )
    is_tests_bundle = bundle.get("tests_only") is True  # make_plan's word only: names alone can't show a deleted test
    clean = (
        not scores
        and not (bundle.get("scenarios") or bundle.get("required_scenarios"))
        and not (bundle.get("defects") or ())
        and not (bundle.get("unproven") or ())
        and bool(norm_gates)
        and all(g["ok"] for g in norm_gates)
    )
    docs_fasttrack: bool | str = clean and ((tier == "docs" and is_docs_bundle) or (is_tests_bundle and "tests"))
    missing = [] if docs_fasttrack else [k for k in req_dims if k not in scores]
    if docs_fasttrack:
        provider = provider or ("tests-fasttrack" if docs_fasttrack == "tests" else "docs-fasttrack")
    if missing and not any(g.get("infrastructure") for g in norm_gates):
        try:
            dec = decide_mod or importlib.import_module("decide")
            qs = {k: {"type": "score", "rubric": DIM_MAP[k]["rubric"]} for k in missing}
            ans = dec.batch(_evidence_context(bundle), qs)
            for k in missing:
                item = ans.get(k) if isinstance(ans, dict) else None
                if not isinstance(item, dict) or item.get("provider") == "local":
                    uncalibrated = True
                    continue
                raw_s = max(0.0, min(1.0, float(item.get("score", 0.5))))
                scores[k] = {"score": round(1.0 + 4.0 * raw_s, 2), "note": f"calibrated ({item.get('provider')})"}
                provider = str(item.get("provider") or provider)
        except Exception:  # noqa: BLE001 - grading degrades to uncalibrated rather than crashing
            uncalibrated = True

    ev = evaluate_grade(
        scores=scores,
        gates=bundle.get("gates"),
        unproven=bundle.get("unproven"),
        defects=bundle.get("defects"),
        tier=tier,
        requested_verdict="auto",
        config=config,
        strict_unproven=True,
        required_gates=bundle.get("required_gates") or info.get("required_gates"),
        docs_fasttrack=docs_fasttrack,
        gate_floor=gate_floor,
        required_scenarios=bundle.get("required_scenarios"),
        scenarios=bundle.get("scenarios"),
        sha=str(bundle.get("sha") or ""),
        revision_verified=bundle.get("revision_verified", True) is True,
    )
    if uncalibrated and ev["verdict"] == "pass":
        ev["verdict"] = "uncertain"
        ev["reason"] = "grader uncalibrated (no System One model configured; supply explicit --score or configure decide.py)"
    return {
        **ev,
        "tier": tier,
        "runner": str(bundle.get("runner") or "local"),
        "provider": provider or ("local" if uncalibrated else "manual"),
        "uncalibrated": uncalibrated,
        "docs_fasttrack": docs_fasttrack,  # in-process callers pass it on to verify_record; the CLI never reads it
        **({"sha": str(bundle["sha"])} if bundle.get("sha") else {}),  # the commit it graded: verify refuses another
        "scenarios": bundle.get("scenarios") or [],
        **({"revision_verified": bundle["revision_verified"]} if "revision_verified" in bundle else {}),
        "telemetry": bundle.get("telemetry") or {},
        "screenshots": bundle.get("screenshots") or [],
        "comparisons": bundle.get("comparisons") or [],
        "defects": bundle.get("defects") or [],
        "unproven": bundle.get("unproven") or [],
        "summary": str(bundle.get("summary") or ev["reason"]),
    }


# ---- Pure-stdlib PNG pixel-diff helper (8-bit RGB / RGBA) ----

def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    return a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)


def _unfilter_scanline(ftype: int, raw: bytes, prev: bytearray, bpp: int) -> bytearray:
    n = len(raw)
    out = bytearray(n)
    if ftype == 0:
        out[:] = raw
    elif ftype == 1:
        for i in range(n):
            out[i] = (raw[i] + (out[i - bpp] if i >= bpp else 0)) & 0xFF
    elif ftype == 2:
        for i in range(n):
            out[i] = (raw[i] + prev[i]) & 0xFF
    elif ftype == 3:
        for i in range(n):
            a = out[i - bpp] if i >= bpp else 0
            out[i] = (raw[i] + ((a + prev[i]) >> 1)) & 0xFF
    elif ftype == 4:
        for i in range(n):
            a = out[i - bpp] if i >= bpp else 0
            c = prev[i - bpp] if i >= bpp else 0
            out[i] = (raw[i] + _paeth(a, prev[i], c)) & 0xFF
    else:
        raise ValueError(f"unsupported PNG filter {ftype}")
    return out


def _decode_png_rgb(path: str | Path) -> tuple[int, int, int, bytes] | None:
    """Decode an 8-bit non-interlaced RGB(2) or RGBA(6) PNG into `(w, h, bpp, pixels)`, or None."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    if len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos, ihdr, idat = 8, None, bytearray()
    while pos + 12 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        chunk = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR" and len(chunk) == 13:
            ihdr = struct.unpack(">IIBBBBB", chunk)
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
    if not ihdr:
        return None
    w, h, depth, ctype_id, comp, filt, interlace = ihdr
    if depth != 8 or ctype_id not in (2, 6) or comp != 0 or filt != 0 or interlace != 0:
        return None
    bpp = 3 if ctype_id == 2 else 4
    stride = w * bpp
    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error:
        return None
    if len(raw) < h * (stride + 1):
        return None
    prev = bytearray(stride)
    pixels = bytearray(h * stride)
    for y in range(h):
        row_off = y * (stride + 1)
        cur = _unfilter_scanline(raw[row_off], raw[row_off + 1 : row_off + 1 + stride], prev, bpp)
        pixels[y * stride : (y + 1) * stride] = cur
        prev = cur
    return w, h, bpp, bytes(pixels)


def png_diff_pct(path_a: str | Path, path_b: str | Path, tol: int = 4) -> float | None:
    """Percent of pixels differing by more than `tol` per channel between two same-size 8-bit RGB/RGBA PNGs."""
    a, b = _decode_png_rgb(path_a), _decode_png_rgb(path_b)
    if not a or not b or a[:3] != b[:3]:
        return None
    w, h, bpp, pa = a
    pb = b[3]
    total = w * h
    if total == 0:
        return 0.0
    if pa == pb:
        return 0.0
    diff = 0
    for off in range(0, len(pa), bpp):
        if any(abs(pa[off + c] - pb[off + c]) > tol for c in range(bpp)):
            diff += 1
    return round(100.0 * diff / total, 2)


# ---- Standalone HTML Try-Out Dossier Renderer ----

def _safe_img(path_str: Any) -> str | None:
    if not isinstance(path_str, str):
        return None
    s = path_str.strip()
    if not s or "://" in s or s.lstrip().startswith(("//", "data:")):
        return None
    return s if Path(s).suffix.lower() in _SAFE_IMG_EXTS else None


def _rel_img(path_str: str, base_dir: Path) -> str:
    return os.path.relpath(path_str, base_dir) if os.path.isabs(path_str) else path_str


def _render_gates_html(gates: list[dict[str, Any]]) -> str:
    if not gates:
        return ""
    e = html.escape
    rows = []
    for g in gates:
        pill = "<span class='pill ok'>PASS</span>" if g.get("ok") else "<span class='pill bad'>FAIL</span>"
        secs = f"{g['secs']:.1f}s" if isinstance(g.get("secs"), (int, float)) else "—"
        detail = e(str(g.get("detail") or ""))
        rows.append(f"<tr><td>{pill}</td><td><code>{e(str(g['name']))}</code></td><td class=num>{secs}</td><td class=mut>{detail}</td></tr>")
    return f"<section><h2>Hard Gates</h2><table><thead><tr><th>Status</th><th>Gate</th><th class=num>Time</th><th>Detail</th></tr></thead><tbody>{''.join(rows)}</tbody></table></section>"


def _render_rubric_html(scores: dict[str, dict[str, Any]], grade_meta: dict[str, Any]) -> str:
    if not scores:
        return ""
    e = html.escape
    floor = float((grade_meta.get("thresholds") or {}).get("floor", DEFAULT_FLOOR))
    rows = []
    for dim in DIMENSIONS:
        k = dim["key"]
        if k not in scores:
            continue
        sc = float(scores[k]["score"])
        note = e(str(scores[k].get("note") or ""))
        pct = max(0.0, min(100.0, (sc / SCORE_MAX) * 100.0))
        bar_col = "#dc2626" if sc < floor else "#ea580c" if sc < DEFAULT_PASS_AVG else "#16a34a"
        rows.append(
            f"<div class=rrow><div class=rhead><span>{e(dim['title'])}</span><strong>{sc:.1f}/5</strong></div>"
            f"<div class=track><div class=fill style='width:{pct:.0f}%;background:{bar_col}'></div></div>"
            + (f"<div class=rnote>{note}</div>" if note else "")
            + "</div>"
        )
    avg = grade_meta.get("average")
    hdr = f"Rubric Scorecard — {avg:.2f}/5" if isinstance(avg, (int, float)) else "Rubric Scorecard"
    return f"<section><h2>{e(hdr)}</h2>{''.join(rows)}</section>"


def _render_scenarios_html(scenarios: list[Any]) -> str:
    if not scenarios:
        return ""
    e = html.escape
    rows = []
    for item in scenarios:
        if isinstance(item, dict):
            ok = None if item.get("skipped") is True else item.get("ok")
            pill = "<span class='pill ok'>PASS</span>" if ok is True else "<span class='pill bad'>FAIL</span>" if ok is False else "<span class='pill mid'>UNPROVEN</span>"
            notes = " · ".join(str(item[k]) for k in ("note", "observed", "evidence", "sha") if item.get(k))
            rows.append(f"<tr><td>{pill}</td><td>{e(str(item.get('name') or item.get('scenario') or ''))}</td><td class=mut>{e(notes)}</td></tr>")
        else:
            rows.append(f"<tr><td><span class='pill mid'>CHECK</span></td><td colspan=2>{e(str(item))}</td></tr>")
    return f"<section><h2>Acceptance Scenarios</h2><table><tbody>{''.join(rows)}</tbody></table></section>"


def _render_telemetry_html(telemetry: dict[str, Any]) -> str:
    if not isinstance(telemetry, dict) or not telemetry:
        return ""
    e = html.escape
    tiles = "".join(
        f"<div class=tile><div class=tval>{e(str(v))}</div><div class=tlbl>{e(str(k).replace('_', ' '))}</div></div>"
        for k, v in telemetry.items()
    )
    return f"<section><h2>Runtime Telemetry</h2><div class=tiles>{tiles}</div></section>"


def _render_shots_html(rec: dict[str, Any], out_dir: Path) -> str:
    e = html.escape
    parts: list[str] = []
    comps = [c for c in (rec.get("comparisons") or []) if isinstance(c, dict)]
    comp_cards = []
    for c in comps:
        base_s, head_s = _safe_img(c.get("base")), _safe_img(c.get("head"))
        if not (base_s and head_s):
            continue
        label = e(str(c.get("label") or Path(head_s).name))
        pct = c.get("diff_pct")
        badge = f" · diff {pct:.2f}%" if isinstance(pct, (int, float)) else ""
        comp_cards.append(
            f"<div class=comp><div class=chead><strong>{label}</strong><span class=mut>{badge}</span></div>"
            f"<div class=cgrid>"
            f"<figure><img src='{e(_rel_img(base_s, out_dir))}' alt='base {label}'><figcaption>Base</figcaption></figure>"
            f"<figure><img src='{e(_rel_img(head_s, out_dir))}' alt='head {label}'><figcaption>Head</figcaption></figure>"
            f"</div></div>"
        )
    if comp_cards:
        parts.append(f"<section><h2>Before vs. After Screenshots</h2>{''.join(comp_cards)}</section>")
    shots = [s for raw in (rec.get("screenshots") or []) if (s := _safe_img(raw))]
    if shots:
        figs = "".join(
            f"<figure><img src='{e(_rel_img(s, out_dir))}' alt='{e(Path(s).name)}'><figcaption>{e(Path(s).name)}</figcaption></figure>"
            for s in shots
        )
        parts.append(f"<section><h2>Screenshots</h2><div class=sgrid>{figs}</div></section>")
    return "".join(parts)


def render_dossier_html(project: str, iid: Any, rec: dict[str, Any], out_path: Path, max_rounds: int = 3) -> str:
    """Write a standalone HTML try-out & verification dossier and return its path string."""
    e = html.escape
    out_path.parent.mkdir(parents=True, exist_ok=True)
    v = str(rec.get("verdict") or "unknown")
    col = {"pass": "#16a34a", "fail": "#dc2626", "uncertain": "#ea580c"}.get(v, "#64748b")
    raw_gm = rec.get("grade")
    grade_meta: dict[str, Any] = raw_gm if isinstance(raw_gm, dict) else {}
    avg = grade_meta.get("average")
    badge_txt = f"{v.upper()} · {avg:.2f}/5" if isinstance(avg, (int, float)) else v.upper()
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(rec.get("ts") or time.time()))
    meta_bits = [when, f"sha <code>{e((rec.get('sha') or 'none')[:12])}</code>", f"round {int(rec.get('round') or 0)}/{max_rounds}"]
    if rec.get("tier"):
        meta_bits.append(f"tier <code>{e(str(rec['tier']))}</code>")
    if rec.get("runner"):
        meta_bits.append(f"runner <code>{e(str(rec['runner']))}</code>")
    if grade_meta.get("provider"):
        meta_bits.append(f"grader <code>{e(str(grade_meta['provider']))}</code>")
    lst = lambda title, xs: f"<section><h2>{title}</h2><ul>{''.join(f'<li>{e(str(x))}</li>' for x in xs)}</ul></section>" if xs else ""
    body = "".join([
        f"<section><h2>Summary</h2><p>{e(rec.get('summary') or '(no summary)')}</p></section>",
        _render_rubric_html(rec.get("scores") or grade_meta.get("scores") or {}, grade_meta),
        _render_gates_html(rec.get("gates") or grade_meta.get("gates") or []),
        _render_scenarios_html(rec.get("scenarios") or []),
        _render_telemetry_html(rec.get("telemetry") or {}),
        _render_shots_html(rec, out_path.parent),
        lst("Defects", rec.get("defects")),
        lst("Could not prove", rec.get("unproven")),
    ])
    out_path.write_text(f"""<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Verification: {e(project)} #{e(str(iid))}</title><style>
:root{{--bg:#fafaf9;--fg:#1c1917;--mut:#78716c;--line:#e7e5e4;--card:#fff;--trk:#e7e5e4}}
@media (prefers-color-scheme:dark){{:root{{--bg:#0c0a09;--fg:#f5f5f4;--mut:#a8a29e;--line:#292524;--card:#1c1917;--trk:#292524}}}}
body{{margin:0;padding:24px 16px;background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,sans-serif}}
main{{max-width:920px;margin:auto}}h1{{margin:0 0 6px;font-size:20px}}.meta{{color:var(--mut);margin-bottom:16px}}
.badge{{display:inline-block;padding:2px 10px;border-radius:999px;font-weight:600;color:#fff;background:{col};margin-right:8px}}
section{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:12px}}
h2{{font-size:15px;margin:0 0 10px}}code{{font-size:12px}}ul{{margin:0;padding-left:18px}}.mut{{color:var(--mut)}}
table{{width:100%;border-collapse:collapse;font-size:13px}}th,td{{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line)}}
.num{{text-align:right;font-variant-numeric:tabular-nums}}.pill{{display:inline-block;padding:1px 7px;border-radius:999px;font-size:11px;font-weight:600}}
.pill.ok{{background:#dcfce7;color:#166534}}.pill.bad{{background:#fee2e2;color:#991b1b}}.pill.mid{{background:#ffedd5;color:#9a3412}}
.rrow{{margin-bottom:10px}}.rhead{{display:flex;justify-content:space-between;font-size:13px;margin-bottom:4px}}
.track{{height:7px;background:var(--trk);border-radius:999px;overflow:hidden}}.fill{{height:100%;border-radius:999px}}
.rnote{{font-size:12px;color:var(--mut);margin-top:3px}}.tiles{{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px}}
.tile{{border:1px solid var(--line);border-radius:8px;padding:8px 10px}}.tval{{font-size:18px;font-weight:600;font-variant-numeric:tabular-nums}}.tlbl{{font-size:12px;color:var(--mut)}}
.sgrid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}}.cgrid{{display:grid;grid-template-columns:1fr 1fr;gap:10px}}
.comp{{margin-bottom:12px}}.chead{{font-size:13px;margin-bottom:6px}}
figure{{margin:0}}figure img{{max-width:100%;border-radius:6px;border:1px solid var(--line)}}figcaption{{font-size:12px;color:var(--mut);margin-top:4px}}
</style></head><body><main>
<h1><span class=badge>{e(badge_txt)}</span>{e(project)} #{e(str(iid))}</h1>
<div class=meta>{' · '.join(meta_bits)}</div>
{body}
</main></body></html>""")
    return str(out_path)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="verify_grade.py", description="Graded verification rubric and diff classifier")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_cl = sub.add_parser("classify")
    p_cl.add_argument("--base", default=None)
    p_cl.add_argument("--cwd", default=".")
    p_cl.add_argument("--files", nargs="*")
    p_cl.add_argument("--json", action="store_true")

    p_gr = sub.add_parser("grade")
    p_gr.add_argument("bundle", help="Path to evidence bundle JSON")
    p_gr.add_argument("--out", default="", help="Optional path to write grade report JSON")
    p_gr.add_argument("--json", action="store_true")

    p_dp = sub.add_parser("diff-png")
    p_dp.add_argument("base_png")
    p_dp.add_argument("head_png")
    p_dp.add_argument("--tol", type=int, default=4)
    p_dp.add_argument("--json", action="store_true")

    a = ap.parse_args(argv)
    if a.cmd == "classify":
        try:
            files = a.files if a.files is not None else diff_files_git(a.cwd, a.base)
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as e:
            print(json.dumps({"ok": False, "error": str(e)}, indent=2))
            return 1
        res = classify_diff(files)
        print(json.dumps(res, indent=2))
        return 0
    if a.cmd == "grade":
        with diag.span("verify_grade", op="grade"):
            bundle = json.loads(Path(a.bundle).read_text())
            res = grade_bundle(bundle)
            if a.out:
                Path(a.out).parent.mkdir(parents=True, exist_ok=True)
                Path(a.out).write_text(json.dumps(res, indent=2))
        print(json.dumps(res, indent=2))
        return 0 if res.get("verdict") == "pass" else 1
    pct = png_diff_pct(a.base_png, a.head_png, tol=a.tol)
    res = {"ok": pct is not None, "diff_pct": pct}
    print(json.dumps(res, indent=2))
    return 0 if pct is not None else 1


if __name__ == "__main__":
    diag.install("verify_grade")
    sys.exit(main())
