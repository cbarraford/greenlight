"""The coding-agent CLIs greenlight runs headless: automations, the menubar chat, the dashboard's LLM calls.

  argv(name, text, model=, effort=, sid=, system=, stream=, images=) -> (cmd, stdin text)
  images: files codex gets as images (--image); the others read them from the paths the message names
  allow: permission rules the user approved for this one turn (claude's --allowedTools, e.g. "Bash(orca host list)")
  settings: a JSON settings object for claude (--settings), e.g. the chat's permission profile (chief_perms.profile)
  route(model, default) -> (harness, model or None): which harness runs a model id

Safe by default: claude only accepts edits, codex runs in its workspace-write sandbox, opencode
auto-rejects whatever asks permission, gemini auto-approves edits only (`--approval-mode auto_edit`).
config.json `harnesses.<name>.bypass: true` gives that one full access (unattended greenlight work
needs it: the chat and automations run shell commands).
pi has no permission gate at all, so it runs only once you set its bypass.
`harnesses.<name>.bin` overrides where the binary is, `harnesses.<name>.model` the model it runs when none is asked for
(workspace agents through Orca too: greenlight.orca_agent).

A model id picks its harness everywhere greenlight takes one (chat, automations, dashboard pages, suggestions, System One):
  claude-*                      Claude Code
  gpt-*, codex-*, o<N>          Codex (gpt-oss-* excepted)
  gemini-*, gpt-oss-*           agy (Antigravity)
  <harness>:<model>             that harness, that model: agy:claude-opus-5-5-high, codex:gpt-6-luna, opencode:p/m
  <harness>                     that harness's own default model
`harness.py models` lists what each installed harness offers, as JSON.
"""
import contextlib
import fcntl
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import Any

import ade_common
import bins
import diag
import greenlight
from greenlight import CONFIG

# safe/bypass: permission args. system: has a system-prompt flag (else it rides in the first message).
H: dict[str, dict[str, Any]] = {
    "claude": {"safe": ["--permission-mode", "acceptEdits"], "bypass": ["--permission-mode", "bypassPermissions"], "system": True},
    "codex": {"safe": ["-c", "sandbox_mode=workspace-write"], "bypass": ["--dangerously-bypass-approvals-and-sandbox"], "system": False},
    "opencode": {"safe": [], "bypass": ["--auto"], "system": False},
    "pi": {"safe": None, "bypass": [], "system": True},
    # Gemini CLI: headless when stdin isn't a TTY (the text rides on stdin); no system-prompt or effort flag. Headless in a
    # folder it doesn't trust it refuses to start, so both modes pass --skip-trust (trust loads the folder's .gemini
    # settings; what the agent may do is still the approval mode). An interactive session drops it unless `trust()`
    # gives it back (an own worktree, or bypass on): there Gemini asks, and the board shows the trust prompt.
    "gemini": {"safe": ["--approval-mode", "auto_edit", "--skip-trust"], "bypass": ["--approval-mode", "yolo", "--skip-trust"], "system": False},
    "agy": {"safe": ["--mode", "accept-edits"], "bypass": ["--dangerously-skip-permissions"], "system": False},
}
HAIKU = "claude-haiku-5-5"  # the cheap default for background calls when Claude runs them
EFFORT_SUFFIX = re.compile(r"-(low|medium|high|xhigh|max)$")  # agy bakes effort into its model ids
ALIASES = {"antigravity": "agy", "claude-code": "claude", "claude code": "claude", "gemini-cli": "gemini"}  # ADE-specific agent identifiers -> greenlight's harness name
SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")  # fullmatch: ASCII-only safe session/conversation ID token (matches Swift & JS)
MODEL_RE = re.compile(r"[A-Za-z0-9][\w.:/-]{0,79}")  # fullmatch: a model id passed as --model/-m's value (never a flag)


def canonical(name):
    """Map ADE-specific agent names (e.g. Orca's 'antigravity') to greenlight's harness name."""
    if not isinstance(name, str):
        return name
    low = name.strip().lower()
    return ALIASES.get(low, low) if low in ALIASES or low in H else name


def harness_of(model):
    """The harness a model id runs on, or None when the id doesn't say (see the module docstring)."""
    if not model:
        return None
    if model in H:
        return model
    head, sep, _ = model.partition(":")
    if sep and head in H:
        return head
    if model.startswith(("gemini-", "gpt-oss-")):
        return "agy"
    if model.startswith("claude-"):
        return "claude"
    if model.startswith(("gpt-", "codex-")) or re.fullmatch(r"o\d[\w.-]*", model):
        return "codex"
    return None


def route(model, default="claude"):
    """(harness, model id it gets or None for its default). The id picks the harness; an id that doesn't name one
    goes to `default` (config llm_harness for the dashboard's calls)."""
    h = harness_of(model)
    if h is None:
        return default, model or None
    if model == h:
        return h, None
    if model.startswith(h + ":"):
        return h, model[len(h) + 1:] or None
    return h, "gemini-4-neon-medium" if model == "gemini-4-neon" else model  # gemini-4-neon: an old saved choice


def conf(name):
    return (CONFIG.get("harnesses") or {}).get(name) or {}


def binary(name):
    # harnesses.<name>.bin wins over bins.<name>; systemd/launchd/ssh PATHs miss the per-user install dirs, so bins also
    # looks in ~/.local/bin and the like, then ~/.<name>/bin (codex's, opencode's own installers)
    alt = os.path.expanduser(f"~/.{name}/bin/{name}")
    return bins.find(name, override=conf(name).get("bin")) or (alt if bins.is_executable(alt) else name)


def permissions(name):
    """The permission args for a tool-using run of `name`, headless or interactive: its bypass ones when config.json sets
    harnesses.<name>.bypass to exactly true, else its safe ones (None: it has no sandbox)."""
    h = H[name]
    return h["bypass"] if conf(name).get("bypass") is True else h["safe"]


def argv(name, text, model=None, effort=None, sid=None, system=None, stream=False, images=(), tools=True, allow=(), settings=None):
    if name not in H:
        raise ValueError(f"unknown harness {name!r}: one of {', '.join(H)}")
    h = H[name]
    if tools:
        perms = permissions(name)
        if perms is None:
            raise ValueError(f"{name} has no permission sandbox: set harnesses.{name}.bypass true in config.json to use it")
    else:
        # Pure text/JSON generation (e.g. dashboard layout/suggestions): never enable bypass or edit tools.
        perms = {
            "claude": ["--tools", "", "--no-session-persistence"],
            "codex": ["-c", "sandbox_mode=read-only"],
            "opencode": [],
            # Headless Gemini refuses to start in an untrusted folder (FatalUntrustedWorkspaceError);
            # ask() runs it in a fresh 0700 empty tempdir under STATE so --skip-trust loads no repo .gemini/.env.
            "gemini": ["--approval-mode", "default", "--skip-trust"],
            "agy": [],
            "pi": None,
        }[name]
        if perms is None:
            raise ValueError(f"{name} has no toolless/sandboxed mode for untrusted prompts")
    if system and not h["system"] and not sid:
        text = system + "\n\n" + text
    opt = lambda flag, v: [flag, v] if v else []
    model = model or conf(name).get("model")  # no model asked for: this agent's own default from config.json
    b = binary(name)
    if name == "claude":
        cmd = [b, "-p", *perms, *(["--output-format", "stream-json", "--verbose", "--include-partial-messages"] if stream else []),
               *opt("--append-system-prompt", system), *opt("--model", model), *opt("--effort", effort), *opt("--resume", sid),
               *(["--settings", json.dumps(settings)] if settings and tools else []),
               *(["--allowedTools", *allow] if allow and tools else [])]  # last: it takes every argument after it
    elif name == "codex":
        eff = codex_effort(model, effort)
        cmd = [b, "exec", *(["resume", sid] if sid else []), "--skip-git-repo-check", *perms, *(["--json"] if stream else []),
               *opt("-m", model), *opt("-c", eff and f"model_reasoning_effort={eff}"),
               *[f"--image={p}" for p in images or ()], "-"]  # --image=: its bare form takes every argument after it
    elif name == "opencode":
        cmd = [b, "run", *perms, *(["--format", "json"] if stream else []), *opt("-m", model), *opt("--variant", effort), *opt("-s", sid)]
    elif name == "gemini":
        cmd = [b, *perms, *(["--output-format", "stream-json"] if stream else []), *opt("-m", model), *opt("--resume", sid)]
    elif name == "agy":
        cmd = [b, *perms, "--input-format", "stream-json", "--output-format", "stream-json",
               *opt("--model", model), *opt("--effort", not EFFORT_SUFFIX.search(model or "") and effort), *opt("--conversation", sid)]
        text = json.dumps({"event": "user", "message": {"role": "user", "content": text}}) + "\n"
    else:
        cmd = [b, "-p", *perms, *(["--mode", "json"] if stream else []), *opt("--model", model),
               *opt("--thinking", {"max": "xhigh"}.get(effort, effort)), *opt("--session", sid), *opt("--append-system-prompt", system)]
    return cmd, text


_REVIEW_BRANCH_RE = re.compile(r"^(?:(?:mr|pr)-\d+(?:-.*)?|(?:pull|pr|mr|merge-requests)/\d+(?:/.*)?)$", re.I)
_REVIEW_GOAL_RE = re.compile(r"^\s*review\s+(?:!|#)\d+\b", re.I)
_FOREIGN_REF_RE = re.compile(r"^(?:refs/)?(?:pull|merge-requests|greenlight/adopt)/", re.I)
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$", re.I)
_UNTRUSTED_KEY = "greenlightUntrusted"  # branch.<name>.greenlightUntrusted: mark_untrusted_worktree's verdict, kept with the branch


def _own_worktrees_path() -> Path:
    return greenlight.STATE / "own_worktrees.json"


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


def mark_untrusted_worktree(path: str) -> None:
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
        _save_worktree_ledger(data)
    if unflagged:
        raise unflagged


def flag_untrusted_branch(repo: str, branch: str) -> None:
    """Put the untrusted verdict on `branch`'s git config (it needn't exist yet: a create flags its branch first, so
    one that fails partway can't leave it unflagged). Raises when it didn't stick (a held .git/config.lock)."""
    key = f"branch.{branch}.{_UNTRUSTED_KEY}"
    ade_common.git(repo, "config", key, "true")  # returns "" on success and on failure alike: read it back
    if ade_common.git(repo, "config", "--type=bool", "--get", key) != "true":
        raise OSError(f"couldn't mark branch {branch} untrusted in its git config (is .git/config.lock held?)")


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


def _checked_out_untrusted(repo_path: str, branch: str) -> bool:
    """True when `branch` is checked out in a worktree its ledger, goal or scan verdict marks untrusted (no branch flag
    needed), so a child cut from that branch doesn't get the session trust its checkout is denied."""
    path = ""
    for line in ade_common.git(repo_path, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = line.removeprefix("worktree ")
        elif line == f"branch refs/heads/{branch}" and path and (
                _match_ledger_state(path, "untrusted") or _untrusted_scan_or_goal(path)):
            return True
    return False


def _marked_untrusted(repo_path: str, branch: str) -> bool:
    """`branch`'s own verdict: a review-style name, the untrusted flag, or an untrusted checkout of it."""
    return bool(_REVIEW_BRANCH_RE.match(branch)) or _checked_out_untrusted(repo_path, branch) or ade_common.git(
        repo_path, "config", "--type=bool", "--get", f"branch.{branch}.{_UNTRUSTED_KEY}") == "true"


def _untrusted_branch(repo_path: str, branch: str, _seen: frozenset[str] = frozenset()) -> bool:
    """True when `branch` is a review branch, flagged, checked out in an untrusted worktree, its git tracking config
    points outside origin/refs/heads, or it tracks a local branch (`git branch --track`) that is itself untrusted."""
    if not branch or _marked_untrusted(repo_path, branch):
        return True
    remote = ade_common.git(repo_path, "config", "--get", f"branch.{branch}.remote")
    if remote and remote not in ("origin", "."):
        return True
    push_remote = ade_common.git(repo_path, "config", "--get", f"branch.{branch}.pushRemote")
    if push_remote and push_remote not in ("origin", "."):
        return True
    merge_ref = ade_common.git(repo_path, "config", "--get", f"branch.{branch}.merge")
    if not merge_ref:
        return False
    if not merge_ref.startswith("refs/heads/"):
        return True
    up, seen = merge_ref.removeprefix("refs/heads/"), _seen | {branch}
    if remote == "origin":  # origin/<up>: only its local twin's own verdict, never where that copy tracks
        return up != branch and _marked_untrusted(repo_path, up)
    return up not in seen and _untrusted_branch(repo_path, up, seen)  # `git branch --track <local>`: that branch's verdict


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
            return True
        if ade_common.git(main, "rev-parse", "--verify", "-q", f"{base}^{{commit}}"):
            return True
    return bool(_SHA_RE.fullmatch(base) or _REVIEW_BRANCH_RE.match(base.removeprefix("origin/")))


def _untrusted_git_worktree(path: str) -> bool:
    """True when the live git checkout at `path` is detached, a review branch, or tracks a non-origin/PR ref."""
    if not os.path.isdir(path) or not ade_common.git(path, "rev-parse", "--git-dir"):
        return False
    branch = ade_common.git(path, "symbolic-ref", "--short", "-q", "HEAD")
    return _untrusted_branch(path, branch)


def _matches_any_path(candidate: str, targets: list[str]) -> bool:
    exp = os.path.abspath(os.path.expanduser(candidate))
    return any(_same_path(exp, t) for t in targets)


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
        with open(greenlight.STATE / "last.json") as f:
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
        if (mr.get("role") == "review" or mr.get("fork") is True or review_goal) and _matches_any_path(r["path"], targets):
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


def trust(name, cwd, *, trusted=None):
    """Args that trust cwd for this one session only (never saved to the agent's config).
    Own worktrees created by Greenlight get the override without turning on permission bypass; review workspaces
    and fork branches never do (even with bypass on). Claude's dialog has no session-only flag (only -p skips it)."""
    name = canonical(name)
    if name not in ("agy", "codex", "gemini") or not cwd or trusted is False:
        return []
    if trusted is None and not (is_own_worktree(cwd) or conf(name).get("bypass") is True):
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


def ask_hook(name):
    """claude's --settings for a Stop hook that sends a plain-text question back to AskUserQuestion (agent_hook.py
    --claude-stop-ask), so the app can answer it. Interactive launches only: headless runs (chat.py) have no such tool."""
    if name != "claude":
        return []
    # fail open: a stale agent_hook.py without the flag exits 2, which a Stop hook reads as "keep going"
    cmd = shlex.join(["python3", str(Path(__file__).resolve().parent / "agent_hook.py"), "--claude-stop-ask"]) + " || true"
    return ["--settings", json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": cmd}]}]}})]


def model_args(name, model=None, effort=None):
    """The model and effort args an interactive `name` takes (model: config's harnesses.<name>.model when none is asked for)."""
    model = model or conf(name).get("model")
    out = [{"codex": "-m", "opencode": "-m", "gemini": "-m"}.get(name, "--model"), model] if model else []
    if effort in EFFORTS:  # ponytail: claude, codex, agy only (their --help checked); opencode, gemini, pi keep their own effort
        if name == "codex":
            out += ["-c", f"model_reasoning_effort={codex_effort(model, effort)}"]
        elif name == "claude" or name == "agy" and not EFFORT_SUFFIX.search(model or ""):
            out += ["--effort", effort]
    return out


def interactive(name, prompt, cwd=None, model=None, effort=None, trust_cwd=None):
    """The command line that starts `name` in a terminal (in cwd) with a first prompt (opencode's positional is a project dir;
    gemini's positional runs headless when stdin isn't a TTY, and agy takes -i/--prompt-interactive for an initial prompt).
    It carries the same permission args as a headless run, and trust(name, cwd, trusted=trust_cwd). model (a routed one,
    e.g. config `routing`) wins over harnesses.<name>.model; it must look like a model id, never a flag."""
    name = canonical(name)
    if name not in H:
        raise ValueError(f"unknown harness {name!r}: one of {', '.join(H)}")
    if model is not None and (not isinstance(model, str) or not MODEL_RE.fullmatch(model)):
        raise ValueError(f"invalid model {model!r}")
    b = binary(name)
    perms = list(permissions(name) or [])  # pi has no gate: it runs as it always has, with you watching its terminal
    if name == "gemini" and (trust_cwd is False or cwd):
        perms = [a for a in perms if a != "--skip-trust"]
    base = [b, *perms, *trust(name, cwd, trusted=trust_cwd), *ask_hook(name), *model_args(name, model, effort)]
    if not prompt:
        return base
    flag = {"opencode": ["--prompt"], "gemini": ["-i"], "agy": ["-i"]}.get(name)
    if flag:
        return [*base, *flag, prompt]
    return [*base, "--", prompt]


def resume_cmd(name, sid, binary_override=None):
    """The interactive command line that connects a terminal to a specific session ID for `name`."""
    name = canonical(name)
    if name not in H:
        raise ValueError(f"unknown harness {name!r}: one of {', '.join(H)}")
    if not isinstance(sid, str) or not SESSION_ID_RE.fullmatch(sid):
        raise ValueError(f"invalid session id {sid!r}")
    b = binary_override or binary(name)
    if name == "codex":
        return [b, "resume", sid]
    if name == "opencode":
        return [b, "-s", sid]
    if name == "pi":
        return [b, "--session", sid]
    return [b, "--resume", sid]


CONTINUE = {"claude": ["--continue"], "codex": ["resume", "--last"], "opencode": ["--continue"], "gemini": ["--resume", "latest"],
            "pi": ["--continue"], "agy": ["--continue"]}  # its last session in the folder it starts in: terminal.html's RESUME


def revive(name, cwd, sid=None, launched=True):
    """The command line that brings `name` back in cwd after its terminal died (a tmux server gone with a reboot): the
    permission, trust and model args launch gave it (interactive; launched=False, one you started in a tab: none), then its
    session by id when known, else its own "continue the last one here". Codex's is a subcommand, so it goes before the flags."""
    base = interactive(name, None, cwd=cwd) if launched else [binary(canonical(name))]
    tail = resume_cmd(name, sid)[1:] if sid else CONTINUE[canonical(name)]
    return [base[0], *tail, *base[1:]] if tail[0] == "resume" else [*base, *tail]


EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")


def _codex_cache():
    try:
        with open(Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "models_cache.json") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return []
    ms = d.get("models") if isinstance(d, dict) else d
    return [m for m in ms or [] if isinstance(m, dict) and isinstance(m.get("slug"), str)]


def codex_effort(model, effort):
    """`effort` as `model` takes it: the nearest level at or below it among the levels Codex's model cache lists for
    that model (an unknown model, or no cache, takes it as asked)."""
    if effort not in EFFORTS:
        return effort
    levels = next(([lv.get("effort") for lv in m.get("supported_reasoning_levels") or [] if isinstance(lv, dict)]
                   for m in _codex_cache() if m["slug"] == model), [])
    known = [lv for lv in EFFORTS if lv in levels]
    if not known or effort in known:
        return effort
    below = [lv for lv in known if EFFORTS.index(lv) <= EFFORTS.index(effort)]
    return below[-1] if below else known[0]


CLAUDE_MODELS = [("claude-opus-5-5", "Opus 5.5"), ("claude-sonnet-5-5", "Sonnet 5.5"), ("claude-haiku-5-5", "Haiku 5.5"),
                 ("claude-fable-5-2", "Fable 5.2"), ("claude-fable-5-1", "Fable 5.1")]


def installed(name):
    b = binary(name)
    return bins.is_executable(b) if os.sep in b else bool(shutil.which(b))


def _id(h, slug):
    return slug if harness_of(slug) == h else f"{h}:{slug}"


def _agy_models():
    """`agy models` (slug, tab, name), cached for a day: it asks the network."""
    from greenlight import STATE
    cache = STATE / "models-agy.json"
    try:
        with open(cache) as f:
            d = json.load(f)
        if time.time() - d["t"] < 86400:
            return d["models"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        out = subprocess.run([binary("agy"), "models"], capture_output=True, text=True, timeout=45).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    ms = [line.split("\t", 1) for line in out.splitlines() if "\t" in line]
    ms = [[a.strip(), b.strip()] for a, b in ms if a.strip()]
    if ms:
        STATE.mkdir(parents=True, exist_ok=True)
        with open(cache, "w") as f:
            json.dump({"t": time.time(), "models": ms}, f)
    return ms


def models():
    """Every model the installed harnesses offer: [{id, name, harness}], ids as route() takes them."""
    out = []
    if installed("claude"):
        out += [{"id": i, "name": n, "harness": "claude"} for i, n in CLAUDE_MODELS]
    if installed("codex"):
        out += [{"id": _id("codex", m["slug"]), "name": m.get("display_name") or m["slug"], "harness": "codex"}
                for m in _codex_cache() if m.get("visibility", "list") == "list"]
        out.append({"id": "codex", "name": "Codex default", "harness": "codex"})
    if installed("agy"):
        out += [{"id": _id("agy", s), "name": n if s.startswith("gemini-") else f"{n} · agy", "harness": "agy"} for s, n in _agy_models()]
        out.append({"id": "agy", "name": "Antigravity default", "harness": "agy"})
    for h, n in (("opencode", "OpenCode"), ("pi", "Pi"), ("gemini", "Gemini CLI")):
        if installed(h):
            out.append({"id": h, "name": n, "harness": h})
    return out


def answer(h, out):
    """A toolless run's stdout → its reply text ("" when it failed). agy prints stream-json; the others the reply."""
    if h != "agy":
        return out
    for line in reversed(out.splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("event") == "result":
            result = event.get("result") or {}
            return result.get("response", "") if result.get("status") == "SUCCESS" else ""
    return ""


LIMIT_COOLDOWN = 300  # default 5m cooldown after a runtime cap hit when no reset timestamp is known
MAX_COOLDOWN = 3600  # cap local runtime cooldown at 1h; usage.json tracks longer weekly windows live
USAGE_STALE = 900  # fallback freshness window (15m) when a usage window has no reset timestamp
EXTRA_LIMIT_RE = re.compile(
    r"rate.?limit(?:_error|\s+(?:exceeded|reached|hit))|(?:http(?:/[\d.]+)?|status|error|code)[:\s]+429\b|"
    r"\b429\s+too many requests|\btoo many requests\b|"
    r"hit your (?:5-?hour|weekly|daily|usage|rate)?\s*limit|overloaded_error|capacity exhausted",
    re.I,
)
AUTH_ERR_RE = re.compile(
    r"(?:OAuth access token has been revoked|Please run /login|not logged in|"
    r"Run `?(?:codex|claude|agy|gemini|opencode|pi) login`?|login expired|"
    r"API key (?:has expired|is invalid|not valid|expired)|Invalid API key|authentication_error)",
    re.I | re.M,
)
SPEC_RE = re.compile(r"[A-Za-z0-9_][\w.:/-]{0,79}(?:@[A-Za-z0-9_][\w.-]{0,39})?\Z")
_SHARED_WINDOWS = {"5h", "week", "day", "limit"}
_MODEL_POOLS = {"opus", "sonnet", "fable", "haiku"}


def is_limit_error(text: str | None) -> bool:
    """True when CLI output/stderr indicates a 5-hour, weekly, daily, rate, or quota cap."""
    if not text:
        return False
    return bool(ade_common.LIMIT_RE.search(text) or EXTRA_LIMIT_RE.search(text))


def is_unavailable_error(text: str | None) -> bool:
    """True when CLI output/stderr indicates the provider is logged out or has an expired/invalid credential."""
    if not text:
        return False
    return bool(ade_common.DEAD_RE.search(text) or AUTH_ERR_RE.search(text))


def fallback_reason(text: str | None, *, missing: bool = False) -> str | None:
    """Return a diag token explaining why we should fall back to the next provider, or None."""
    if missing:
        return "missing"
    if is_limit_error(text):
        return "rate_limit"
    if is_unavailable_error(text):
        return "auth"
    return None


def _limits_path() -> Path:
    return greenlight.STATE / "provider-limits.json"


@contextlib.contextmanager
def _limits_lock():
    path = _limits_path().with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _load_limits() -> dict[str, dict[str, Any]]:
    try:
        with open(_limits_path()) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict)} if isinstance(data, dict) else {}


def _save_limits(data: dict[str, dict[str, Any]]) -> None:
    path = _limits_path()
    tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _model_family(model: str | None) -> str:
    low = (model or "").lower()
    for needle, fam in (("claude", "claude"), ("gpt", "gpt"), ("flash-lite", "lite"), ("flash", "flash"), ("pro", "pro")):
        if needle in low:
            return fam
    return "gemini"


def _window_applies(name: str, label: str, note: str, model: str | None) -> bool:
    """Whether a usage.json window label caps (name, model)."""
    low = label.strip().lower()
    tokens = set(re.findall(r"[a-z0-9]+", low))
    if not low or name in ("codex", "opencode"):
        return True
    if name in ("claude", "pi"):
        if tokens & _SHARED_WINDOWS or low not in _MODEL_POOLS:
            return True
        return not model or low in model.lower()
    if name == "agy":
        fam = _model_family(model)
        if tokens & _SHARED_WINDOWS:
            mentioned = {f for f in ("claude", "gpt", "gemini") if f in f"{low} {note.lower()}"}
            if mentioned and model:
                return fam in mentioned or (fam not in ("claude", "gpt") and "gemini" in mentioned)
            return True
        if not model or low == "models":
            return True
        return low == fam or (low == "gemini" and fam not in ("claude", "gpt"))
    if name == "gemini":
        if not model or (tokens & _SHARED_WINDOWS) or low == "models":
            return True
        fam = _model_family(model)
        return low == fam or low == "gemini" or low in model.lower()
    return True


def _usage_entry(name: str) -> dict[str, Any] | None:
    if os.environ.get("GREENLIGHT_USAGE") == "off":
        return None
    try:
        with open(greenlight.STATE / "usage.json") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return None
    providers = raw.get("p") if isinstance(raw, dict) else None
    entry = providers.get(name) if isinstance(providers, dict) else None
    return entry if isinstance(entry, dict) else None


def _capped_usage_reset(name: str, model: str | None, now: float) -> tuple[bool, float | None]:
    """Return (is_capped, reset_epoch_or_None) from cached usage.json (no network I/O)."""
    entry = _usage_entry(name)
    if not entry:
        return False, None
    windows = entry.get("windows")
    if not isinstance(windows, list):
        return False, None
    note = str(entry.get("note") or "")
    at = entry.get("at")
    fresh = isinstance(at, (int, float)) and not isinstance(at, bool) and (now - float(at)) < USAGE_STALE
    best_reset: float | None = None
    capped = False
    for win in windows:
        if not isinstance(win, dict):
            continue
        pct = win.get("pct")
        if not isinstance(pct, (int, float)) or isinstance(pct, bool) or pct < 99.5:
            continue
        if not _window_applies(name, str(win.get("label") or ""), note, model):
            continue
        resets = win.get("resets")
        if isinstance(resets, (int, float)) and not isinstance(resets, bool):
            if resets > now:
                capped = True
                best_reset = resets if best_reset is None else max(best_reset, float(resets))
        elif fresh:
            capped = True
    return capped, best_reset


def is_capped(name: str, model: str | None = None, now: float | None = None) -> str | None:
    """Return 'cooldown' or 'usage_cap' if provider `name` is currently known to be capped, else None."""
    t = time.time() if now is None else now
    rec = _load_limits().get(name)
    if isinstance(rec, dict):
        until = rec.get("until")
        if isinstance(until, (int, float)) and not isinstance(until, bool) and until > t:
            return "cooldown"
    capped, _ = _capped_usage_reset(name, model, t)
    return "usage_cap" if capped else None


def record_limit(name: str, text: str = "", model: str | None = None, now: float | None = None) -> float:
    """Record a runtime rate/usage limit cooldown for provider `name` and return its expiry epoch."""
    t = time.time() if now is None else now
    _, reset = _capped_usage_reset(name, model, t)
    until = min(reset, t + MAX_COOLDOWN) if reset and reset > t else t + LIMIT_COOLDOWN
    with contextlib.suppress(OSError), _limits_lock():
        limits = _load_limits()
        limits[name] = {"until": int(until), "at": int(t), "reason": "rate_limit"}
        _save_limits(limits)
    return until


def clear_limit(name: str) -> None:
    """Clear any active runtime cooldown for provider `name` after a successful call."""
    with contextlib.suppress(OSError), _limits_lock():
        limits = _load_limits()
        if name in limits:
            limits.pop(name, None)
            _save_limits(limits)


def limits_status(now: float | None = None) -> dict[str, dict[str, Any]]:
    """Current cap/cooldown status per harness (for `harness.py limits`)."""
    t = time.time() if now is None else now
    stored = _load_limits()
    out: dict[str, dict[str, Any]] = {}
    for name in H:
        reason = is_capped(name, now=t)
        rec = stored.get(name) if isinstance(stored.get(name), dict) else None
        raw_until = rec.get("until") if rec else None
        until = int(raw_until) if isinstance(raw_until, (int, float)) and not isinstance(raw_until, bool) and raw_until > t else None
        _, usage_reset = _capped_usage_reset(name, None, t)
        if usage_reset and (until is None or usage_reset > until):
            until = int(usage_reset)
        out[name] = {"capped": reason is not None, "reason": reason, "until": until}
    return out


def parse_fallback_spec(spec: Any) -> tuple[str, str | None] | None:
    """Parse a fallback spec ('model', 'model@effort', {'model': m, 'effort': e}, or (m, e)) -> (model, effort)."""
    if isinstance(spec, str):
        s = spec.strip()
        if not s:
            return None
        model, sep, eff = s.partition("@")
        model = model.strip()
        return (model, eff.strip() or None) if model else None
    if isinstance(spec, dict):
        m = spec.get("model")
        if not isinstance(m, str) or not m.strip():
            return None
        e = spec.get("effort")
        return m.strip(), (e.strip() or None) if isinstance(e, str) else None
    if isinstance(spec, (tuple, list)) and len(spec) == 2 and isinstance(spec[0], str) and spec[0].strip():
        e = spec[1]
        return spec[0].strip(), (e.strip() or None) if isinstance(e, str) else None
    return None


def parse_fallback_flags(args: Sequence[str], value_flags: Collection[str] = ()) -> list[str] | None:
    """Extract repeatable `--fallback SPEC` / `--no-fallback` from argv without misreading another option's value.
    Raises ValueError on an invalid SPEC."""
    no_fb = False
    fbs: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--no-fallback":
            no_fb = True
            i += 1
        elif tok == "--fallback" and i + 1 < len(args):
            val = args[i + 1]
            if not SPEC_RE.fullmatch(val):
                raise ValueError(f"bad --fallback: {val!r}")
            fbs.append(val)
            i += 2
        elif tok in value_flags and i + 1 < len(args):
            i += 2
        else:
            i += 1
    if no_fb:
        return []
    return fbs or None


def _parse_config_group(raw: Any) -> list[tuple[str, str | None]]:
    out: list[tuple[str, str | None]] = []
    if isinstance(raw, list):
        out.extend(parsed for item in raw if (parsed := parse_fallback_spec(item)))
    elif isinstance(raw, dict):
        order = list(dict.fromkeys([*(CONFIG.get("agents") or ()), *raw.keys()]))
        for key in order:
            if key not in raw:
                continue
            canon = canonical(key)
            if canon not in H:
                continue
            if parsed := parse_fallback_spec(raw[key]):
                m, e = parsed
                out.append((m if harness_of(m) == canon else f"{canon}:{m}", e))
    return out


def _config_fallbacks(slot: str | None = None) -> list[tuple[str, str | None]]:
    cfg = CONFIG.get("model_fallbacks")
    if not cfg:
        return []
    if isinstance(cfg, list):
        return _parse_config_group(cfg)
    if isinstance(cfg, dict):
        if slot and slot in cfg:
            return _parse_config_group(cfg[slot])
        if "default" in cfg:
            return _parse_config_group(cfg["default"])
        if any(canonical(k) in H for k in cfg):
            return _parse_config_group(cfg)
    return []


def default_model_for(name: str, slot: str | None = None) -> tuple[str | None, str | None]:
    """Default (model, effort) for harness `name` when falling back automatically."""
    c = conf(name)
    m = c.get("model")
    e = c.get("effort")
    if not m and name == "claude" and slot in ("page", "suggest", "naming", "decide"):
        m = HAIKU
    return (m if isinstance(m, str) and m else None), (e if isinstance(e, str) and e else None)


def _route_compat(model: str | None, default: str) -> tuple[str, str | None]:
    return route(model) if default == "claude" else route(model, default)


def fallback_chain(
    model: str | None,
    effort: str | None = None,
    fallbacks: Sequence[Any] | None = None,
    default: str = "claude",
    slot: str | None = None,
    allowed: Collection[str] | None = None,
    exclude: Collection[str] = (),
) -> list[tuple[str, str | None, str | None]]:
    """Ordered [(harness, model_id, effort)] starting with the primary, then at most one fallback per other provider.
    When `fallbacks` is explicitly supplied (including `[]`), only those providers are used after primary;
    when `fallbacks` is None, config `model_fallbacks` and remaining installed `agents`/`harnesses` auto-fill."""
    h0, m0 = _route_compat(model or (HAIKU if default == "claude" else default), default)
    chain: list[tuple[str, str | None, str | None]] = [] if h0 in exclude else [(h0, m0, effort)]
    seen = {h0, *exclude}
    explicit = [p for item in fallbacks if (p := parse_fallback_spec(item))] if fallbacks is not None else _config_fallbacks(slot)
    for fb_m, fb_e in explicit:
        fh, fm = _route_compat(fb_m, default)
        if fh in seen or (allowed is not None and fh not in allowed) or not installed(fh):
            continue
        if fh == "pi" and conf("pi").get("bypass") is not True:
            continue
        seen.add(fh)
        chain.append((fh, fm, fb_e if fb_e is not None else effort))
    if fallbacks is not None:
        return chain
    configured = dict.fromkeys([*(CONFIG.get("agents") or ("claude", "codex")), *(CONFIG.get("harnesses") or {}), default])
    for raw_h in configured:
        fh = canonical(raw_h)
        if fh not in H or fh in seen or (allowed is not None and fh not in allowed) or not installed(fh):
            continue
        if fh == "pi" and conf("pi").get("bypass") is not True:
            continue
        dm, de = default_model_for(fh, slot)
        seen.add(fh)
        chain.append((fh, dm, de if de is not None else effort))
    return chain


def order_by_availability(
    chain: Sequence[tuple[str, str | None, str | None]],
    now: float | None = None,
) -> tuple[list[tuple[str, str | None, str | None]], dict[str, str]]:
    """Put uncapped providers first (preserving order) and append capped ones last so we never falsely block."""
    ready: list[tuple[str, str | None, str | None]] = []
    capped: list[tuple[str, str | None, str | None]] = []
    reasons: dict[str, str] = {}
    for entry in chain:
        why = is_capped(entry[0], entry[1], now=now)
        if why:
            capped.append(entry)
            reasons[entry[0]] = why
        else:
            ready.append(entry)
    return ready + capped, reasons


def _emit_fallback(from_h: str, to_h: str, to_model: str | None, reason: str) -> None:
    tok_model = (to_model or "default").replace("/", ":")
    diag.event("model_fallback", harness=from_h, to=to_h, model=tok_model if diag.token(tok_model) else "custom", reason=reason)


_TOOLLESS_ISOLATE_CWD = frozenset({"opencode", "gemini", "agy"})


def ask(prompt, model=None, effort=None, default="claude", timeout=180, cwd=None, fallbacks=None, slot=None, exclude=()):
    """One toolless headless answer from whichever harness runs `model` (no model: `default` with its cheap default).
    Proactively skips providers known to be at their 5h/weekly cap or in cooldown, and falls back across configured
    providers on usage/rate limits, auth errors, or missing binaries. "" when it fails."""
    chain = fallback_chain(model, effort, fallbacks=fallbacks, default=default, slot=slot, exclude=exclude)
    if not chain:
        return ""
    ordered, skipped = order_by_availability(chain)
    if ordered[0][0] != chain[0][0]:
        _emit_fallback(chain[0][0], ordered[0][0], ordered[0][1], skipped.get(chain[0][0], "usage_cap"))
    tmp_dir = greenlight.STATE / "tmp"
    tmp_root: Path | None = tmp_dir
    try:
        tmp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(tmp_dir, 0o700)
    except OSError:
        tmp_root = None
    with tempfile.TemporaryDirectory(prefix="greenlight-llm-", dir=tmp_root) as empty:
        for idx, (h, m, eff) in enumerate(ordered):
            has_next = idx + 1 < len(ordered)
            try:
                cmd, text = argv(h, prompt, model=m, effort=eff, tools=False)
            except ValueError:
                if has_next:
                    _emit_fallback(h, ordered[idx + 1][0], ordered[idx + 1][1], "unavailable")
                    continue
                raise
            # Harnesses without a native tool-disable flag always run in an isolated empty tempdir.
            run_cwd = empty if h in _TOOLLESS_ISOLATE_CWD else (cwd or empty)
            try:
                p = subprocess.run(cmd, input=text, capture_output=True, text=True, timeout=timeout, cwd=run_cwd)
            except FileNotFoundError:
                if has_next:
                    _emit_fallback(h, ordered[idx + 1][0], ordered[idx + 1][1], "missing")
                    continue
                raise
            if p.returncode == 0:
                ans = answer(h, p.stdout)
                if ans:
                    clear_limit(h)
                    return ans
            combined = f"{p.stderr}\n{p.stdout}"
            why = fallback_reason(combined)
            if why == "rate_limit":
                record_limit(h, combined, model=m)
            if why and has_next:
                _emit_fallback(h, ordered[idx + 1][0], ordered[idx + 1][1], why)
                continue
            return ""
    return ""


if __name__ == "__main__":
    diag.install("harness")
    if sys.argv[1:] == ["models"]:
        print(json.dumps(models()))
    elif sys.argv[1:2] == ["route"] and len(sys.argv) == 3:
        print(json.dumps(route(sys.argv[2])))
    elif sys.argv[1:] == ["limits"]:
        print(json.dumps(limits_status()))
    else:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
