"""Worktree ownership & untrusted-checkout trust ledger for Greenlight harnesses."""
import contextlib
import fcntl
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import ade_common
import bins
import diag
from _gl import paths as _gl_paths

_REVIEW_BRANCH_RE = re.compile(r"^(?:(?:mr|pr)-\d+(?:-.*)?|(?:pull|pr|mr|merge-requests)/\d+(?:/.*)?)$", re.I)
_REVIEW_GOAL_RE = re.compile(r"^\s*review\s+(?:!|#)\d+\b", re.I)
_FOREIGN_REF_RE = re.compile(r"^(?:refs/)?(?:pull|merge-requests|greenlight/adopt)/", re.I)
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$", re.I)
_UNTRUSTED_KEY = "greenlightUntrusted"  # branch.<name>.greenlightUntrusted: mark_untrusted_worktree's verdict, kept with the branch


def _own_worktrees_path() -> Path:
    return _gl_paths.state_path("own_worktrees.json")


def _canonical_path(path: str) -> str:
    real_p = os.path.realpath(os.path.abspath(os.path.expanduser(path)))
    f_getpath = getattr(fcntl, "F_GETPATH", None)
    if f_getpath is not None and os.path.exists(real_p):
        try:
            fd = os.open(real_p, os.O_RDONLY)
            try:
                raw = fcntl.fcntl(fd, f_getpath, bytes(1024))
                canon = os.fsdecode(raw.split(b"\x00", 1)[0])
                if canon:
                    return canon
            finally:
                os.close(fd)
        except OSError:
            pass
    return real_p


def _same_path(a: str, b: str) -> bool:
    if a == b:
        return True
    if os.path.exists(a) and os.path.exists(b):
        try:
            return os.path.samefile(a, b)
        except OSError:
            pass
    return _canonical_path(a) == _canonical_path(b)


def _worktree_identity(path: str) -> dict[str, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode):
        return None
    ident = {"dev": st.st_dev, "ino": st.st_ino}
    try:
        gst = os.lstat(os.path.join(path, ".git"))
        ident["git_dev"] = gst.st_dev
        ident["git_ino"] = gst.st_ino
    except OSError:
        pass
    return ident


def _is_int_id(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _identity_matches(entry: dict[str, Any], ident: dict[str, int] | None) -> bool:
    if ident is None:
        return False
    dev, ino = entry.get("dev"), entry.get("ino")
    if not (_is_int_id(dev) and _is_int_id(ino)) or (dev, ino) != (ident["dev"], ident["ino"]):
        return False
    gdev, gino = entry.get("git_dev"), entry.get("git_ino")
    if _is_int_id(gdev) and _is_int_id(gino):
        return (gdev, gino) == (ident.get("git_dev"), ident.get("git_ino"))
    return True


_OWN_MARK_FILE = "greenlight-own"


def _git_admin_dir(path: str) -> str | None:
    """The checkout's own git dir: `.git` itself, or the `.git/worktrees/<name>` a linked worktree's `.git` file names.
    `git worktree remove` deletes the latter, so a token kept there dies with the worktree it was written for."""
    dot = os.path.join(path, ".git")
    if os.path.isdir(dot) and not os.path.islink(dot):
        return dot
    try:
        with open(dot) as f:
            line = f.readline().strip()
    except OSError:
        return None
    if not line.startswith("gitdir: "):
        return None
    return os.path.join(path, line.removeprefix("gitdir: "))  # an absolute gitdir stays as is


def _own_token_matches(entry: dict[str, Any], path: str) -> bool:
    """Linux hands a freed inode number straight back, so a checkout recreated at a removed own worktree's path can
    match its dev/ino; the random token mark_own_worktree wrote into the original's git admin dir can't come back."""
    want = entry.get("token")
    if not isinstance(want, str) or not want or not (admin := _git_admin_dir(path)):
        return False
    try:
        with open(os.path.join(admin, _OWN_MARK_FILE)) as f:
            return secrets.compare_digest(f.read().strip(), want)
    except OSError:
        return False


def _write_own_token(path: str) -> str | None:
    if not (admin := _git_admin_dir(path)):
        return None
    token = secrets.token_hex(16)
    try:
        fd = os.open(os.path.join(admin, _OWN_MARK_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(token)
    except OSError:
        return None
    return token


def _load_worktree_ledger() -> dict[str, dict[str, Any]]:
    try:
        with open(_own_worktrees_path()) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict) and v.get("state") in ("own", "untrusted")}


def _prune_worktree_ledger(data: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for k, entry in data.items():
        if os.path.islink(k):
            continue
        ident = _worktree_identity(k)
        if "dev" in entry:
            if not _identity_matches(entry, ident):
                continue
        elif entry.get("state") == "own":
            continue
        out[k] = entry
    return out


def _save_worktree_ledger(data: dict[str, dict[str, Any]]) -> None:
    path = _own_worktrees_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(path.parent, 0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=1)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _worktree_candidates(cwd: str) -> list[str]:
    canon_p = _canonical_path(cwd)
    out = [canon_p]
    if os.path.isdir(canon_p):
        top = ade_common.git(canon_p, "rev-parse", "--show-toplevel")
        if top:
            canon_top = _canonical_path(top)
            if canon_top not in out:
                out.append(canon_top)
    return out


def _ledger_entry_for(data: dict[str, dict[str, Any]], cand: str) -> dict[str, Any] | None:
    entry = data.get(cand)
    if entry is not None and not os.path.islink(cand):
        return entry
    if os.path.exists(cand):
        for k, v in data.items():
            if not os.path.islink(k) and os.path.exists(k):
                with contextlib.suppress(OSError):
                    if os.path.samefile(k, cand):
                        return v
    return None


def _match_ledger_state(cwd: str, want: str) -> bool:
    if not cwd:
        return False
    data = _load_worktree_ledger()
    if not data:
        return False
    for cand in _worktree_candidates(cwd):
        entry = _ledger_entry_for(data, cand)
        if entry is None or entry.get("state") != want:
            continue
        ident = _worktree_identity(cand)
        if want == "own":
            if _identity_matches(entry, ident) and _own_token_matches(entry, cand):
                return True
        elif "dev" not in entry or _identity_matches(entry, ident):
            return True
    return False


def worktree_snapshot(path: str) -> tuple[str, dict[str, int] | None]:
    """Capture canonical path and directory identity before deleting a worktree."""
    if not path:
        return ("", None)
    canon = _canonical_path(path)
    return (canon, _worktree_identity(canon))


def mark_own_worktree(path: str) -> None:
    """Record a worktree Greenlight created for the user's own work so agents can auto-trust it per session."""
    if not path:
        return
    canon = _canonical_path(path)
    ident = _worktree_identity(canon)
    if ident is None or not (token := _write_own_token(canon)):
        return
    store = _own_worktrees_path()
    with contextlib.suppress(OSError), ade_common.locked(store):
        data = _prune_worktree_ledger(_load_worktree_ledger())
        data[canon] = {"state": "own", "ts": int(time.time()), "token": token, **ident}
        _save_worktree_ledger(data)


def mark_untrusted_worktree(path: str | None, *, save_fn=None) -> None:
    """Persist an explicit untrusted verdict for a PR/fork/review worktree (never auto-trusted, even with bypass).
    The verdict goes on the checked-out branch's git config first (shared by every worktree of the repo, so it survives a
    `git worktree move`, the workspace's removal, and a new worktree based on that branch), then in the ledger. A ledger
    write that fails raises: never a silent success that leaves an older `own` entry trusting the checkout. So does a
    branch flag that didn't stick (a held .git/config.lock), after the ledger entry is written: the caller must not leave
    an unflagged branch a child could be based on and trusted."""
    if not path:
        return
    canon = _canonical_path(path)
    branch = ade_common.git(canon, "symbolic-ref", "--short", "-q", "HEAD") if os.path.isdir(canon) else ""
    unflagged = None
    if branch:
        try:
            flag_untrusted_branch(canon, branch)
        except OSError as e:
            unflagged = e
    ident = _worktree_identity(canon)
    entry: dict[str, Any] = {"state": "untrusted", "ts": int(time.time()), **(ident or {})}
    store = _own_worktrees_path()
    with ade_common.locked(store):
        data = _prune_worktree_ledger(_load_worktree_ledger())
        data[canon] = entry
        (save_fn or _save_worktree_ledger)(data)
    if unflagged:
        raise unflagged


def flag_untrusted_branch(repo: str, branch: str) -> bool:
    """Put the untrusted verdict on `branch`'s git config (it needn't exist yet: a create flags its branch first, so
    one that fails partway can't leave it unflagged). Raises when it didn't stick (a held .git/config.lock).
    Returns whether the flag is new: only then may a failed create take it back."""
    key = f"branch.{branch}.{_UNTRUSTED_KEY}"
    new = ade_common.git(repo, "config", "--type=bool", "--get", key) != "true"
    ade_common.git(repo, "config", key, "true")  # returns "" on success and on failure alike: read it back
    if ade_common.git(repo, "config", "--type=bool", "--get", key) != "true":
        raise OSError(f"couldn't mark branch {branch} untrusted in its git config (is .git/config.lock held?)")
    return new


def keep_untrusted_verdict(path: str) -> None:
    """Before removing a worktree (its branch stays), put an untrusted verdict held only by its goal, scan or ledger
    on its branch, so a later workspace cut from that branch isn't trusted. Raises when the flag can't stick. The scan
    matches MRs to workspaces by branch name, so a fork MR row on a workspace Greenlight made as your own, not at that
    MR's head, may just share its name (a fork's `patch-1`): that passing verdict is never made permanent."""
    if not (branch := ade_common.git(path, "symbolic-ref", "--short", "-q", "HEAD")):
        return
    own, head = is_own_worktree(path), ade_common.git(path, "rev-parse", "HEAD")
    if _match_ledger_state(path, "untrusted") or any(
            not own or not v or not v.get("fork") or v.get("sha") == head for v in _untrusted_verdicts(path)):
        flag_untrusted_branch(path, branch)


def unflag_missing_branch(repo: str, branch: str) -> None:
    """Undo flag_untrusted_branch when the create it guarded made no branch; a branch that exists keeps its flag."""
    if not ade_common.git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}"):
        ade_common.git(repo, "config", "--unset", f"branch.{branch}.{_UNTRUSTED_KEY}")


def unmark_own_worktree(path: str, *, snapshot: tuple[str, dict[str, int] | None] | None = None) -> None:
    """Remove a worktree from the trust ledger (on removal or cleanup)."""
    if not path:
        return
    abs_p = os.path.abspath(os.path.expanduser(path))
    real_p = os.path.realpath(abs_p)
    canon = _canonical_path(abs_p)
    targets = {abs_p, real_p, canon}
    snap_ident = None
    if snapshot:
        if snapshot[0]:
            targets.add(snapshot[0])
        snap_ident = snapshot[1]
    cur_ident = snap_ident or _worktree_identity(canon)
    store = _own_worktrees_path()
    with contextlib.suppress(OSError), ade_common.locked(store):
        raw = _load_worktree_ledger()
        data = _prune_worktree_ledger(raw)
        changed = len(data) != len(raw)
        drop = [
            k for k, v in data.items()
            if k in targets
            or (os.path.exists(canon) and not os.path.islink(k) and _same_path(k, canon))
            or (cur_ident is not None and _identity_matches(v, cur_ident))
        ]
        for k in drop:
            data.pop(k, None)
            changed = True
        if changed:
            _save_worktree_ledger(data)


def is_own_worktree(path: str) -> bool:
    """True when `path` (or its git worktree root) is recorded as a worktree Greenlight created for the user's own work."""
    return _match_ledger_state(path, "own")


_GIT_CACHE_LOCK = threading.Lock()
_BRANCH_CFG_CACHE: dict[tuple[str, str], tuple[tuple[Any, ...], dict[str, dict[str, str]]]] = {}
_WT_BRANCHES_CACHE: dict[str, tuple[tuple[Any, ...], dict[str, list[str]]]] = {}
_GIT_VAR_CACHE: dict[tuple[str, str, tuple[str | None, ...]], tuple[Path, ...]] = {}
_INCLUDE_SECTION_RE = re.compile(r"(?i)\[\s*include(?:if)?\b")
_CFG_UNSAFE_ENV = ("GIT_CONFIG", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_DIR", "GIT_COMMON_DIR")


def _git_var_paths(var: str, env_sig: tuple[str | None, ...]) -> tuple[Path, ...] | None:
    """Resolve git config file path(s) via `git var`. Never caches failures; returns None if uncacheable."""
    raw_bin = bins.argv(["git"])[0]
    git_bin = raw_bin if os.path.isabs(raw_bin) else (shutil.which(raw_bin) or raw_bin)
    ckey = (git_bin, var, env_sig)
    with _GIT_CACHE_LOCK:
        cached = _GIT_VAR_CACHE.get(ckey)
    if cached is not None:
        return cached
    try:
        p = subprocess.run(
            [git_bin, "var", var],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:
        return None
    lines = [ln.strip() for ln in p.stdout.splitlines() if ln.strip()]
    if not lines or any(not os.path.isabs(ln) for ln in lines):
        return None
    res = tuple(Path(ln) for ln in dict.fromkeys(lines))
    with _GIT_CACHE_LOCK:
        _GIT_VAR_CACHE[ckey] = res
    return res


def _config_files(common_dir: str, git_dir: str) -> list[Path] | None:
    """Every config file git reads for this repo, or None when env/discovery makes caching unsafe."""
    if any(os.environ.get(k) for k in _CFG_UNSAFE_ENV):
        return None
    files: list[Path] = []
    if not _git_bool(os.environ.get("GIT_CONFIG_NOSYSTEM", "")) and os.environ.get("GIT_CONFIG_SYSTEM") != "":
        sys_paths = _git_var_paths(
            "GIT_CONFIG_SYSTEM",
            (os.environ.get("GIT_CONFIG_SYSTEM"), os.environ.get("GIT_CONFIG_NOSYSTEM")),
        )
        if sys_paths is None:
            return None
        files.extend(sys_paths)
    if os.environ.get("GIT_CONFIG_GLOBAL") != "":
        glob_paths = _git_var_paths(
            "GIT_CONFIG_GLOBAL",
            (os.environ.get("GIT_CONFIG_GLOBAL"), os.environ.get("HOME"), os.environ.get("XDG_CONFIG_HOME")),
        )
        if glob_paths is None:
            return None
        files.extend(glob_paths)
    files.append(Path(common_dir) / "config")
    if git_dir:
        files.append(Path(git_dir) / "config.worktree")
    return files


def _config_file_state(path: Path) -> tuple[bool, tuple[Any, ...] | None]:
    """Return (cacheable, stat_key) for one git config file; uncacheable if it uses [include]/[includeIf]."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return True, None
    except OSError:
        return False, None
    if not stat.S_ISREG(st.st_mode) or st.st_size > 262_144:
        return False, None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False, None
    if _INCLUDE_SECTION_RE.search(text):
        return False, None
    return True, diag.stat_key(path, st)


def _branch_config_key(common_dir: str, git_dir: str) -> tuple[Any, ...] | None:
    files = _config_files(common_dir, git_dir)
    if files is None:
        return None
    parts: list[Any] = []
    for p in files:
        ok, skey = _config_file_state(p)
        if not ok:
            return None
        parts.append((str(p), skey))
    return tuple(parts)


def _git_head_fast(path: str) -> tuple[bool, str, str, str]:
    """Return (is_git, common_dir, git_dir, branch) without spawning git when `path` is a worktree root."""
    if not os.path.isdir(path):
        return False, "", "", ""
    dot_git = Path(path) / ".git"
    git_dir: Path | None = None
    if dot_git.is_dir():
        git_dir = dot_git
    elif dot_git.is_file():
        with contextlib.suppress(OSError):
            lines = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()
            first = lines[0].strip() if lines else ""
            if first.startswith("gitdir:"):
                raw = first.removeprefix("gitdir:").strip()
                cand = Path(raw) if os.path.isabs(raw) else (Path(path) / raw)
                if cand.is_dir():
                    git_dir = cand
    if git_dir is not None:
        common = git_dir
        cd_file = git_dir / "commondir"
        if cd_file.is_file():
            with contextlib.suppress(OSError):
                rel = cd_file.read_text(encoding="utf-8", errors="replace").strip()
                if rel:
                    common = Path(rel) if os.path.isabs(rel) else (git_dir / rel)
        with contextlib.suppress(OSError):
            head = (git_dir / "HEAD").read_text(encoding="utf-8", errors="surrogateescape").strip()
            if head and head != "ref: refs/heads/.invalid":
                branch = head.removeprefix("ref: refs/heads/") if head.startswith("ref: refs/heads/") else ""
                return True, str(common.resolve()), str(git_dir.resolve()), branch
    # Fallback for subdirectories inside a git repo
    gdir = _git_raw(path, "rev-parse", "--git-dir").removesuffix("\n")
    if not gdir:
        return False, "", "", ""
    cdir = _git_raw(path, "rev-parse", "--git-common-dir").removesuffix("\n") or gdir
    branch = _git_raw(path, "symbolic-ref", "--short", "-q", "HEAD").removesuffix("\n")
    common_p = Path(cdir) if os.path.isabs(cdir) else (Path(path) / cdir)
    git_p = Path(gdir) if os.path.isabs(gdir) else (Path(path) / gdir)
    return True, str(common_p.resolve()), str(git_p.resolve()), branch


def _branch_config(repo_path: str, common_dir: str = "", git_dir: str = "") -> dict[str, dict[str, str]] | None:
    """Read all `branch.*` git config entries in a single git call; returns None on git failure (never cached)."""
    cache_key: tuple[Any, ...] | None = None
    slot = (common_dir, git_dir or common_dir)
    if common_dir:
        cache_key = _branch_config_key(common_dir, git_dir)
        if cache_key is not None:
            with _GIT_CACHE_LOCK:
                hit = _BRANCH_CFG_CACHE.get(slot)
                if hit is not None and hit[0] == cache_key:
                    return hit[1]
    try:
        proc = subprocess.run(
            bins.argv(["git", "-C", repo_path, "config", "--null", "--get-regexp", r"^branch\."]),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode not in (0, 1):
        return None
    out: dict[str, dict[str, str]] = {}
    for entry in proc.stdout.split("\0"):
        if not entry:
            continue
        key, sep, val = entry.partition("\n")
        if not key.startswith("branch."):
            continue
        rest = key.removeprefix("branch.")
        if "." not in rest:
            continue
        bname, field = rest.rsplit(".", 1)
        out.setdefault(bname, {})[field.lower()] = val if sep else "true"
    if common_dir and cache_key is not None:
        with _GIT_CACHE_LOCK:
            _BRANCH_CFG_CACHE[slot] = (cache_key, out)
    return out


def _wt_state_key(common_dir: str) -> tuple[Any, ...] | None:
    """Stat key covering main HEAD, worktrees dir, and each linked worktree's HEAD and gitdir."""
    try:
        cd = Path(common_dir)
        if (cd / "reftable").is_dir():
            return None
        parts: list[Any] = [diag.stat_key(cd / "HEAD", (cd / "HEAD").stat())]
        wt_dir = cd / "worktrees"
        if wt_dir.is_dir():
            parts.append(wt_dir.stat().st_mtime_ns)
            for child in sorted(wt_dir.iterdir()):
                for fname in ("HEAD", "gitdir"):
                    f = child / fname
                    if f.is_file():
                        parts.append((child.name, fname, diag.stat_key(f, f.stat())))
        return tuple(parts)
    except OSError:
        return None


def _git_raw(repo_path: str, *args: str) -> str:
    """Run git with surrogateescape so non-UTF-8 branch names or paths never raise UnicodeDecodeError."""
    try:
        proc = subprocess.run(
            bins.argv(["git", "-C", repo_path, *args]),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            timeout=30,
        )
        return proc.stdout if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _worktree_branches(repo_path: str, common_dir: str = "") -> dict[str, list[str]]:
    """Map branch name -> checked-out worktree paths in a single git call, cached by HEAD stat keys."""
    skey = _wt_state_key(common_dir) if common_dir else None
    if common_dir and skey is not None:
        with _GIT_CACHE_LOCK:
            hit = _WT_BRANCHES_CACHE.get(common_dir)
            if hit is not None and hit[0] == skey:
                return hit[1]
    raw = _git_raw(repo_path, "worktree", "list", "--porcelain")
    mapping: dict[str, list[str]] = {}
    path = ""
    for line in raw.splitlines():
        if line.startswith("worktree "):
            path = line.removeprefix("worktree ")
        elif line.startswith("branch refs/heads/") and path:
            bname = line.removeprefix("branch refs/heads/")
            mapping.setdefault(bname, []).append(path)
    if common_dir and skey is not None and raw:
        with _GIT_CACHE_LOCK:
            _WT_BRANCHES_CACHE[common_dir] = (skey, mapping)
    return mapping


def _checked_out_untrusted(repo_path: str, branch: str, common_dir: str = "") -> bool:
    """True when `branch` is checked out in a worktree its ledger, goal or scan verdict marks untrusted (no branch flag
    needed), so a child cut from that branch doesn't get the session trust its checkout is denied."""
    for path in _worktree_branches(repo_path, common_dir).get(branch, ()):
        if _match_ledger_state(path, "untrusted") or _untrusted_scan_or_goal(path):
            return True
    return False


def _git_bool(val: str) -> bool:
    """Match `git config --type=bool` truthiness (true/yes/on or nonzero int with optional k/m/g)."""
    s = val.strip().lower()
    if s in ("true", "yes", "on"):
        return True
    if s in ("false", "no", "off", ""):
        return False
    num = s[:-1] if len(s) > 1 and s[-1] in ("k", "m", "g") else s
    for base in (0, 10):
        try:
            return int(num, base) != 0
        except ValueError:
            pass
    return False


def _marked_untrusted(
    repo_path: str,
    branch: str,
    cfg: dict[str, dict[str, str]] | None = None,
    common_dir: str = "",
    git_dir: str = "",
) -> bool:
    """`branch`'s own verdict: a review-style name, the untrusted flag, or an untrusted checkout of it."""
    if _REVIEW_BRANCH_RE.match(branch) or _checked_out_untrusted(repo_path, branch, common_dir):
        return True
    resolved = cfg if cfg is not None else _branch_config(repo_path, common_dir, git_dir)
    if resolved is None:
        return True
    bcfg = resolved.get(branch, {})
    return _git_bool(bcfg.get(_UNTRUSTED_KEY.lower(), ""))


def _untrusted_branch(
    repo_path: str,
    branch: str,
    _seen: frozenset[str] = frozenset(),
    *,
    cfg: dict[str, dict[str, str]] | None = None,
    common_dir: str = "",
    git_dir: str = "",
) -> bool:
    """True when `branch` is a review branch, flagged, checked out in an untrusted worktree, its git tracking config
    points outside origin/refs/heads, or it tracks a local branch (`git branch --track`) that is itself untrusted."""
    if not branch:
        return True
    if not common_dir:
        _, common_dir, git_dir, _ = _git_head_fast(repo_path)
    if cfg is None:
        cfg = _branch_config(repo_path, common_dir, git_dir)
    if cfg is None:
        return True
    if _marked_untrusted(repo_path, branch, cfg, common_dir, git_dir):
        return True
    bcfg = cfg.get(branch, {})
    allowed_remotes: tuple[str, ...] = ("origin", ".")
    if (bcfg.get("remote", "") not in ("", "origin", ".") or bcfg.get("pushremote", "") not in ("", "origin", ".")) and (
        fo := ade_common.fork_origin(repo_path)
    ):
        allowed_remotes = ("origin", ".", fo[2])
    remote = bcfg.get("remote", "")
    if remote and remote not in allowed_remotes:
        return True
    push_remote = bcfg.get("pushremote", "")
    if push_remote and push_remote not in allowed_remotes:
        return True
    merge_ref = bcfg.get("merge", "")
    if not merge_ref:
        return False
    if not merge_ref.startswith("refs/heads/"):
        return True
    up, seen = merge_ref.removeprefix("refs/heads/"), _seen | {branch}
    if remote and remote != ".":  # <remote>/<up>: only its local twin's own verdict, never where that copy tracks
        return up != branch and _marked_untrusted(repo_path, up, cfg, common_dir, git_dir)
    return up not in seen and _untrusted_branch(repo_path, up, seen, cfg=cfg, common_dir=common_dir, git_dir=git_dir)


def _is_foreign_base(main: str, base: str | None) -> bool:
    if not base:
        return False
    if base.startswith("-") or _FOREIGN_REF_RE.match(base):
        return True
    if main and os.path.isdir(main):
        full = ade_common.git(main, "rev-parse", "--symbolic-full-name", base)
        if full:
            if full == "HEAD":
                return True
            if full.startswith("refs/heads/"):
                return _untrusted_branch(main, full.removeprefix("refs/heads/"))
            if full.startswith("refs/remotes/origin/"):  # a review name, or its local twin is marked untrusted (same code)
                return _marked_untrusted(main, full.removeprefix("refs/remotes/origin/"))
            if full.startswith("refs/remotes/") and (fo := ade_common.fork_origin(main)):
                prefix = f"refs/remotes/{fo[2]}/"
                if full.startswith(prefix):
                    return _marked_untrusted(main, full.removeprefix(prefix))
            return True
        if ade_common.git(main, "rev-parse", "--verify", "-q", f"{base}^{{commit}}"):
            return True
    return bool(_SHA_RE.fullmatch(base) or _REVIEW_BRANCH_RE.match(base.removeprefix("origin/")))


def _untrusted_git_worktree(path: str) -> bool:
    """True when the live git checkout at `path` is detached, a review branch, or tracks a non-origin/PR ref."""
    is_git, common_dir, git_dir, branch = _git_head_fast(path)
    if not is_git:
        return False
    return _untrusted_branch(path, branch, common_dir=common_dir, git_dir=git_dir)


def _matches_any_path(candidate: str, targets: list[str]) -> bool:
    exp = os.path.abspath(os.path.expanduser(candidate))
    return any(_same_path(exp, t) for t in targets)


def _is_own_fork_mr(row: dict, mr: dict) -> bool:
    """True when the scan row's fork PR is one you wrote, from the fork this checkout's `origin` is, into its base repo."""
    head_repo = mr.get("head_repo")
    if mr.get("role") != "author" or not isinstance(head_repo, str) or not head_repo:
        return False
    fo = ade_common.fork_origin(row["path"])
    return bool(fo) and fo[1].lower() == head_repo.lower() and fo[3].lower() == str(row.get("project") or "").lower()


def _untrusted_verdicts(cwd: str) -> list[dict]:
    """The goal store's and latest scan's reasons this worktree is a review workspace or fork MR: a {} for a review
    goal, else the scan row's MR."""
    targets = _worktree_candidates(cwd)
    out: list[dict] = []
    goals = ade_common.goals()
    if isinstance(goals, dict):
        for k, goal in goals.items():
            if isinstance(k, str) and isinstance(goal, str) and _REVIEW_GOAL_RE.match(goal) and _matches_any_path(k, targets):
                out.append({})
    try:
        with open(_gl_paths.state_path("last.json")) as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return out
    rows = raw.get("rows") if isinstance(raw, dict) else None
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict) or not isinstance(r.get("path"), str):
            continue
        raw_mr = r.get("mr")
        mr = raw_mr if isinstance(raw_mr, dict) else {}
        review_goal = bool(_REVIEW_GOAL_RE.match(str(r.get("goal") or "")))
        if not _matches_any_path(r["path"], targets):
            continue
        fork_untrusted = mr.get("fork") is True and not _is_own_fork_mr(r, mr)
        if mr.get("role") == "review" or fork_untrusted or review_goal:
            out.append({} if review_goal else mr)
    return out


def _untrusted_scan_or_goal(cwd: str) -> bool:
    """True when Greenlight's goal store or latest scan marks this worktree as a review workspace or fork MR."""
    return bool(_untrusted_verdicts(cwd))


def is_untrusted_create(main: str, path: str, *, name: str = "", base: str | None = None, comment: str = "") -> bool:
    """True when a newly created worktree looks like a review workspace or fork checkout (never auto-trusted)."""
    if (name and _REVIEW_BRANCH_RE.match(name)) or (comment and _REVIEW_GOAL_RE.match(comment)):
        return True
    if _is_foreign_base(main, base):
        return True
    return bool(path and _untrusted_git_worktree(path))


def is_untrusted_checkout(cwd: str) -> bool:
    """True when `cwd` is a checkout of other people's code (review workspace, fork branch, or marked untrusted)."""
    if not cwd:
        return False
    abs_p = os.path.abspath(os.path.expanduser(cwd))
    return _match_ledger_state(abs_p, "untrusted") or _untrusted_git_worktree(abs_p) or _untrusted_scan_or_goal(abs_p)


def _trust_paths(cwd: str) -> list[str]:
    abs_p = os.path.abspath(os.path.expanduser(cwd))
    real_p = os.path.realpath(abs_p)
    canon_p = _canonical_path(abs_p)
    return list(dict.fromkeys([abs_p, real_p, canon_p]))


def _toml_str(s: str) -> str:
    """Encode a valid TOML basic string (non-BMP Unicode stays literal UTF-8; DEL is \\u007f)."""
    return json.dumps(s, ensure_ascii=False).replace("\x7f", "\\u007f")



def trust_args(name: str, cwd: str | None, *, bypass: bool = False, trusted: bool | None = None) -> list[str]:
    """Args that trust cwd for this one session only (never saved to the agent config).
    Own worktrees created by Greenlight get the override without turning on permission bypass; review workspaces
    and fork branches never do (even with bypass on). Claude has no session-only flag (only -p skips it)."""
    if name not in ("agy", "codex", "gemini") or not cwd or trusted is False:
        return []
    if trusted is None and not (is_own_worktree(cwd) or bypass):
        return []
    if is_untrusted_checkout(cwd):
        return []
    if name == "gemini":
        return ["--skip-trust"]
    paths = _trust_paths(cwd)
    if name == "agy":
        return ["--settings", json.dumps({"trustedWorkspaces": paths})]
    # codex: a TOML inline table: paths have dots, so a dotted -c key can't name them
    entries = ",".join(f'{_toml_str(p)}={{trust_level="trusted"}}' for p in paths)
    return ["-c", "projects={" + entries + "}"]
