"""Worktrunk worktree operations for Greenlight's native workspace engine.

The `wt` CLI owns creation and removal. Greenlight keeps goals and agent sessions
itself; importing another workspace app remains a separate, read-only operation.
"""
import json
import os
import re
import subprocess
from pathlib import Path

import ade_common
import bins
from _gl import repo_config


class _WtMissing(RuntimeError):
    """Raised when bare `wt` is not installed on the system (eligible for git-worktree fallback)."""


class _Failed(RuntimeError):
    """wt or git exited non-zero, or was stopped. `said`: all it printed, where the message keeps 300 characters."""

    def __init__(self, label, said, why=""):
        self.why = why
        self.said = (said.decode(errors="replace") if isinstance(said, bytes) else said or "").strip()  # bytes: a timeout's
        super().__init__(f"{label} {why}" if why else f"{label}: {self.said[:300]}")


def _env():
    """git's messages in English, with no colors and not wrapped (Worktrunk wraps what it quotes to COLUMNS), whatever the user's
    settings: made_branch and hook_said read them."""
    return {**{k: v for k, v in os.environ.items() if k != "COLUMNS"}, "LANGUAGE": "en", "NO_COLOR": "1"}


def _git_wt_dest(repo, branch):
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", branch).strip("-") or "worktree"
    base = Path(os.environ.get("GREENLIGHT_WORKTREES") or Path.home() / ".worktrees").expanduser().resolve()
    root = base / repo_config.repo_name(Path(repo).resolve())
    root.mkdir(parents=True, exist_ok=True)
    return str(root / slug)


def _git_worktree(repo, *args, timeout=120):
    git_bin = bins.find("git") or "git"
    err = subprocess.STDOUT if args[0] == "add" else subprocess.PIPE  # all it says in order, as Worktrunk quotes it
    try:
        p = subprocess.run([git_bin, "-C", repo, "worktree", *args], stdout=subprocess.PIPE, stderr=err, text=True, timeout=timeout, env=_env())
    except subprocess.TimeoutExpired as e:
        raise _Failed("git worktree", e.stderr or e.stdout, f"timed out after {timeout}s") from e
    except OSError as e:
        raise RuntimeError(f"git worktree: {e}") from e
    if p.returncode:
        raise _Failed("git worktree", p.stderr or p.stdout)
    return p.stdout


CHECKOUT_SECS = 600  # a big repo's files or Git LFS downloads. A shorter limit stops wt but not its git: a workspace with no goal

_VALUE_FLAGS = frozenset({"-C", "--config", "--config-set"})
_SHORTCUTS = frozenset({"@", "^", "-"})


def _label(args):
    skip = False
    for arg in args:
        if skip:
            skip = False
            continue
        if arg in _VALUE_FLAGS:
            skip = True
            continue
        if isinstance(arg, str) and arg and not arg.startswith("-"):
            return f"wt {arg}"
    return "wt"


def _valid_ref(ref):
    if not isinstance(ref, str) or not ref:
        return False
    if ref.startswith("-") or ref in _SHORTCUTS or ":" in ref or ".." in ref:
        return False
    return not any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in ref)


def binary_path():
    """wt's absolute path (WORKTRUNK_BIN, config.json's bins.wt, PATH, then ~/.local/bin and the like), else "wt"."""
    return bins.find("wt", env="WORKTRUNK_BIN") or "wt"


def run(repo, *args, timeout=120):
    """Run Worktrunk in a known repo, with no shell or interactive prompt."""
    if not isinstance(repo, str) or not repo or repo.startswith("-"):
        raise RuntimeError("wt: invalid repo path")
    binary = binary_path()
    label = _label(args)
    try:  # no stdin: Worktrunk also wraps to the width of a terminal there
        p = subprocess.run([binary, "-C", repo, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, env=_env())
    except FileNotFoundError:
        if binary != "wt":  # WORKTRUNK_BIN or bins.wt names a binary that isn't there
            raise RuntimeError(f"Worktrunk not found at {binary} (WORKTRUNK_BIN or bins.wt in config.json)") from None
        raise _WtMissing(f"Worktrunk (`wt`) is required to create and remove workspaces: not found on PATH or in "
                         f"{bins.searched()} (set WORKTRUNK_BIN, or bins.wt in config.json, to its path)") from None
    except subprocess.TimeoutExpired as e:
        raise _Failed(label, e.stderr, "timed out") from None
    except OSError as e:  # an override that isn't executable, or is a folder
        detail = f": {e.strerror}" if e.strerror else ""
        raise RuntimeError(f"Worktrunk at {binary} can't run ({type(e).__name__}){detail}: check WORKTRUNK_BIN or bins.wt in config.json") from None
    if p.returncode:
        said = (p.stderr or p.stdout).strip()
        if "unexpected argument" in said and not _CHECKED_OUT.search(said) and "(new branch '" not in said:  # --no-hooks and switch's --format came with 0.35
            raise RuntimeError(f"{label}: Greenlight needs Worktrunk 0.35 or newer, and {binary} doesn't know an option it uses. "
                               f"Update it (brew upgrade worktrunk, or https://worktrunk.dev). It said: {said.splitlines()[0][:120]}")
        raise _Failed(label, said)
    return p.stdout


def items(repo):
    """Worktrees from Worktrunk's schema 2 JSON, excluding branch-only rows."""
    try:
        doc = json.loads(run(
            repo,
            "--config-set", "list.json-schema=2",
            "--config-set", "list.full=false",
            "--config-set", "list.branches=false",
            "--config-set", "list.remotes=false",
            "list", "--format=json",
            timeout=60,
        ))
    except ValueError:
        raise RuntimeError("wt list returned invalid JSON") from None
    if not isinstance(doc, dict) or doc.get("schema") != 2 or not isinstance(doc.get("items"), list):
        raise RuntimeError("wt list requires Worktrunk JSON schema 2")
    return [item for item in doc["items"] if isinstance(item, dict) and
            isinstance(item.get("worktree"), dict) and isinstance(item["worktree"].get("path"), str)]


def _switch_path(repo, branch, stdout):
    try:
        doc = json.loads(stdout)
    except ValueError:
        doc = None
    if isinstance(doc, dict) and isinstance(doc.get("path"), str) and doc["path"]:
        return doc["path"]
    paths = [item["worktree"]["path"] for item in items(repo) if item.get("branch") == branch]
    if len(paths) != 1:
        raise RuntimeError(f"wt switch created {branch!r}, but wt list did not identify one worktree")
    return paths[0]


def _default_base(repo):
    """The default branch, as wt starts a branch with no base from; None (git's HEAD) when the repo names none."""
    remote = repo_config.base_remote_name(repo)
    remotes = (remote, "origin") if remote != "origin" else ("origin",)
    for rem in remotes:
        for ref in (f"{rem}/HEAD", f"{rem}/main", f"{rem}/master"):
            if ade_common.git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"):
                return ref
        if rem != "origin":
            ohead = ade_common.git(repo, "symbolic-ref", "--short", "-q", "refs/remotes/origin/HEAD")
            cands = ([f"{rem}/{ohead.removeprefix('origin/')}"] if ohead and ohead.startswith("origin/") else []) + [f"{rem}/develop"]
            for ref in dict.fromkeys(cands):
                if ade_common.git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"):
                    return ref
            refs = [r for r in ade_common.git(repo, "for-each-ref", "--format=%(refname:short)", f"refs/remotes/{rem}/").splitlines()
                    if r and r != f"{rem}/HEAD"]
            if len(refs) == 1:
                return refs[0]
    for ref in ("main", "master"):
        if ade_common.git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"):
            return ref
    return None


def create(repo, branch, base=None):
    """Create a branch and worktree; return its actual path from Worktrunk (or git worktree fallback)."""
    if not _valid_ref(branch) or (base is not None and not _valid_ref(base)):
        raise RuntimeError("wt switch: invalid branch or base ref")
    if base is None and (remote := repo_config.base_remote_name(repo)) != "origin":
        cand = _default_base(repo)
        if cand and cand.startswith(f"{remote}/"):
            base = cand
    args = ["switch", "--create", "--no-cd", "--no-hooks", "--format=json", branch]
    if base is not None:
        args.extend(["--base", base])
    try:
        return _switch_path(repo, branch, run(repo, *args, timeout=CHECKOUT_SECS))
    except _WtMissing:
        dest = _git_wt_dest(repo, branch)
        git_args = ["add", "--no-track", "-b", branch, dest]  # as wt: the base isn't where it pushes
        if base := base or _default_base(repo):
            git_args.append(base)
        _git_worktree(repo, *git_args, timeout=CHECKOUT_SECS)
        return dest


_CHECKED_OUT = re.compile(r"^\s*HEAD is now at [0-9a-f]{4,}\b.*$", re.M)  # git's last words on a new worktree: after them, only its hook's


def made_branch(e, branch):
    """Whether the create that failed with e made branch itself: git said so, and not that someone else had it, or was just making it."""
    said = _CHECKED_OUT.split(getattr(e, "said", ""), maxsplit=1)[0]
    return f"(new branch '{branch}')" in said and not re.search(
        rf"^\s*fatal: (a branch named '{re.escape(branch)}'|cannot lock ref(erences| 'refs/heads/{re.escape(branch)}'))", said, re.M)


def made_despite_hook(repo, branch, e):
    """The path of branch's worktree when its create failed with e only after git had checked out all its files, else None: what
    failed is the repo's post-checkout hook, which git runs last (Git LFS's exits 2 without git-lfs)."""
    if not made_branch(e, branch) or not _CHECKED_OUT.search(e.said):
        return None
    path = ade_common.git(repo, "for-each-ref", "--format=%(worktreepath)", f"refs/heads/{branch}")
    if not path or not os.path.exists(os.path.join(path, ".git")):  # the hook deleted it. git there could answer for a repo around it
        return None
    lock = ade_common.git(path, "rev-parse", "--path-format=absolute", "--git-path", "locked")
    if not lock or (os.path.isfile(lock) and Path(lock).read_text(errors="replace").strip() == "initializing"):  # git's own, until its files are there
        return None
    return path


def hook_said(e):
    """How the hook ended and what it printed, from a create that made_despite_hook says only it failed."""
    said = _CHECKED_OUT.split(e.said, maxsplit=1)[-1].split("\n↳ Failed command", 1)[0]  # then Worktrunk's own lines
    said = " ".join(ln.strip() for ln in said.splitlines() if ln.strip() and not ln.startswith("✗ Failed to create worktree"))[:200]
    return (e.why or "failed") + (f": {said}" if said else "")


def attach(repo, branch):
    """Attach a worktree to an existing local branch without modifying its commits."""
    if not _valid_ref(branch):
        raise RuntimeError("wt switch: invalid branch or base ref")
    try:
        return _switch_path(repo, branch, run(repo, "switch", "--no-cd", "--no-hooks", "--format=json", branch))
    except _WtMissing:
        dest = _git_wt_dest(repo, branch)
        _git_worktree(repo, "add", dest, branch)
        return dest


def remove(repo, path, force=False):
    """Remove the worktree while preserving its branch for later inspection or recovery."""
    if not isinstance(path, str) or not os.path.isabs(path) or path.startswith("-"):
        raise RuntimeError("wt remove: invalid worktree path")
    args = ["remove", "--foreground", "--no-hooks", "--no-delete-branch"]
    if force:
        args.append("--force")
    try:
        run(repo, *args, "--", path, timeout=300)
    except _WtMissing:
        git_args = ["remove", *(("--force",) if force else ()), "--", path]
        _git_worktree(repo, *git_args, timeout=300)
