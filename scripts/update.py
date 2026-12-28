#!/usr/bin/env python3
"""Versioned backend installs for over-the-air updates (docs/UPDATES.md, step 1). JSON on stdout.

    update.py version                   this copy's {version, protocol, serves, schema, compat, state}
    update.py status                    how the skill is installed (versions, git, copy, none) and what's there
    update.py install SRC [--version V] unpack a backend (a folder or a .tar.gz) into versions/V; doesn't switch
    update.py swap V [--wait SECS]      switch `current` to V under the tick lock, smoke-test it, switch back on failure
    update.py rollback [--wait SECS]    swap to the previous version
    update.py adopt [--wait SECS]       turn a copied install (scripts/sync.sh) into the versioned layout
    update.py deploy [--wait SECS]      bring a copied install up to its source checkout's ref (config "self_update"), or
                                        fast-forward a git checkout that is its own source; auto.py runs it

Layout ($GREENLIGHT_HOME, default ~/.greenlight):
    code/versions/<v>/      one backend per version, each with memory -> ../../memory
    code/current            symlink to versions/<v>, switched with rename(2)
    code/memory/            the notes every version shares
    ~/.claude/skills/greenlight -> code/current   (GREENLIGHT_SKILL overrides the path)

`status` reports a git checkout as managed by git, and `swap`/`adopt` refuse it: only `deploy` moves it, and only forward.
Running processes keep the version folder they started in, since every script resolves its own path with realpath.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import gzip
import hashlib
import json
import lzma
import os
import re
import shutil
import subprocess
import sys
import zlib
import tarfile
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import diag  # noqa: E402

from diag import COMPAT, SCHEMA, state_schema  # noqa: E402

ESSENTIAL = ("scripts/greenlight.py", "scripts/update.py", "scripts/diag.py", "SKILL.md")
SKIP = {".git", "memory", "__pycache__", "app", "node_modules", ".pytest_cache"}
VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}\Z")
MAX_EXTRACT_BYTES = 200 << 20
RETIRE_SECS = 24 * 3600  # an old version stays this long after it's replaced: a long automation may still run from it
SMOKE_SECS = 30


class UpdateError(Exception):
    """A refusal with an enum-like reason (it goes into the diag trail)."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(detail or reason)
        self.reason = reason


def serves(root: Path) -> list[int]:
    """The app protocols the backend at root serves, from its PROTOCOLS file; [1] for one from before the file."""
    try:
        return sorted(int(ln) for ln in (root / "PROTOCOLS").read_text().splitlines() if ln.strip().isdigit()) or [1]
    except OSError:
        return [1]


SERVES = serves(Path(__file__).resolve().parent.parent)
PROTOCOL = SERVES[-1]  # the newest: what this version's own app speaks


def code_dir() -> Path:
    return diag.home() / "code"


def versions_dir() -> Path:
    return code_dir() / "versions"


def current_link() -> Path:
    return code_dir() / "current"


def skill_path() -> Path:
    return Path(os.environ.get("GREENLIGHT_SKILL") or Path.home() / ".claude" / "skills" / "greenlight").expanduser()


def state_file() -> Path:
    return code_dir() / "state.json"


def update_lock_path() -> Path:
    return code_dir() / ".update.lock"


def read_json(p: Path, default: Any) -> Any:
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return default


def _replace_text(p: Path, text: str) -> None:
    """Write p in one step: a write that fails leaves p as it was, and nothing beside it."""
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text)
        os.replace(tmp, p)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def write_json(p: Path, obj: Any) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    _replace_text(p, json.dumps(obj, indent=1))


def version_info(root: Path | None = None) -> dict[str, Any]:
    """This copy's version and the contracts it speaks. diag.py version prints it."""
    if root is None:
        ver = diag.version()
    else:
        try:
            ver = (root / "VERSION").read_text().strip()
        except OSError:
            ver = "unknown"
    return {"version": ver, "protocol": PROTOCOL, "serves": SERVES, "schema": SCHEMA, "compat": list(COMPAT), "state": state_schema()}


def stable_script(name: str, here: str | None = None) -> Path:
    """The path to write down for later (a scheduler unit, an agent's hook, a brief): through `current` when this copy is a versioned install (so the next
    swap is picked up), else this file's real path (a git checkout or a copy)."""
    p = Path(os.path.realpath(here or __file__)).parent / name
    with contextlib.suppress(OSError, ValueError):
        if p.is_relative_to(versions_dir().resolve()):
            return current_link() / "scripts" / name
    return p


def managed() -> str:
    """How the skill path is installed: versions (a link into code/), git, copy, or none."""
    s = skill_path()
    if s.is_symlink():
        return "versions" if Path(os.path.realpath(s)).is_relative_to(code_dir().resolve()) else "link"
    if not s.exists():
        return "none"
    return "git" if (s / ".git").exists() else "copy"


def active() -> str | None:
    try:
        return Path(os.readlink(current_link())).name
    except OSError:
        return None


def status() -> dict[str, Any]:
    st = read_json(state_file(), {})
    vs = sorted(p.name for p in versions_dir().iterdir() if p.is_dir() and not p.name.startswith(".")) if versions_dir().is_dir() else []
    return {"managed": managed(), "current": active(), "previous": st.get("previous"), "versions": vs,
            "state_schema": state_schema(), **{k: v for k, v in version_info().items() if k != "version"}}


def _members_ok(tf: tarfile.TarFile, dest: Path) -> None:
    total = 0
    for m in tf.getmembers():
        parts = Path(m.name).parts
        if not m.name or m.name.startswith("/") or ".." in parts:
            raise UpdateError("unsafe_archive", m.name)
        if m.isdev() or m.isfifo() or m.islnk() or m.issym():
            raise UpdateError("unsafe_archive", m.name)
        total += m.size if m.isfile() else 0
        if total > MAX_EXTRACT_BYTES:
            raise UpdateError("archive_too_big")


def _unpack(src: Path, dest: Path) -> None:
    """A folder is copied (without .git, memory, app and caches); a .tar.gz is checked, then extracted."""
    if src.is_dir():
        shutil.copytree(src, dest, symlinks=True, ignore=lambda d, names: [n for n in names if n in SKIP])
        return
    dest.mkdir(parents=True)
    try:
        with tarfile.open(src, "r:*") as tf:
            _members_ok(tf, dest.resolve())
            tf.extractall(dest, filter="data")  # noqa: S202 - members checked above
    except (tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile, lzma.LZMAError):
        raise UpdateError("bad_archive") from None
    kids = [p for p in dest.iterdir()]
    if len(kids) == 1 and kids[0].is_dir() and not (dest / "SKILL.md").exists():  # a single top folder: lift it
        for p in kids[0].iterdir():
            p.rename(dest / p.name)
        kids[0].rmdir()
    for name in SKIP & {p.name for p in dest.iterdir()}:
        p = dest / name
        shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()


def _link_memory(root: Path) -> None:
    """root is staged and then renamed to versions/<v>: the link is relative to there, not to where it's made."""
    (code_dir() / "memory").mkdir(parents=True, exist_ok=True)
    (root / "memory").symlink_to(Path("..") / ".." / "memory")


def install(src: Path, version: str | None = None) -> dict[str, Any]:
    if not src.exists():
        raise UpdateError("no_source")
    versions_dir().mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".stage-", dir=versions_dir()))
    try:
        root = stage / "v"
        _unpack(src, root)
        missing = [f for f in ESSENTIAL if not (root / f).is_file()]
        if missing:
            raise UpdateError("incomplete", ",".join(missing))
        ver_file = root / "VERSION"
        if ver_file.is_symlink():
            raise UpdateError("unsafe_archive", "VERSION")
        ver = version
        if not ver and ver_file.is_file():
            ver = ver_file.read_text().strip()
        if not ver or not VERSION_RE.fullmatch(ver):
            raise UpdateError("bad_version")
        ver_file.write_text(ver + "\n")
        _link_memory(root)
        dest = versions_dir() / ver
        if dest.exists():
            return {"ok": True, "version": ver, "installed": "existing"}
        root.rename(dest)
        return {"ok": True, "version": ver, "installed": "new"}
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _flock_until(fh: IO[str], deadline: float) -> None:
    while True:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise UpdateError("busy") from None
            time.sleep(min(0.05, rem))


@contextlib.contextmanager
def update_lock(deadline: float) -> Iterator[None]:
    """Serialize versioned updates from version selection through smoke, rollback and metadata commit."""
    code_dir().mkdir(parents=True, exist_ok=True)
    with open(update_lock_path(), "a+") as fh:
        _flock_until(fh, deadline)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


@contextlib.contextmanager
def drained(wait: float) -> Iterator[None]:
    """Hold the orchestrator's tick lock and the workspace-state lock: no tick is mid-way while `current` moves."""
    home = diag.home()
    (home / "state").mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait
    with open(home / "orchestrate.lock", "w") as tick, open(home / "state" / ".lock", "w") as st:
        for fh in (tick, st):
            _flock_until(fh, deadline)
        yield


def _point(ver: str) -> None:
    """Switch `current` with one rename, and link the skill path to it when nothing else is there."""
    tmp = code_dir() / f".current.{os.getpid()}"
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    tmp.symlink_to(Path("versions") / ver)
    os.replace(tmp, current_link())
    s = skill_path()
    if not s.exists() and not s.is_symlink():
        s.parent.mkdir(parents=True, exist_ok=True)
        s.symlink_to(current_link())


def smoke(root: Path) -> str | None:
    """None when the version at root runs: its scripts compile, and `diag.py doctor --quick` answers with JSON.
    The checks' own verdicts (auth, disk) are the machine's, not the version's, so they don't fail it."""
    py = [sys.executable, "-I"]
    try:
        c = subprocess.run([*py, "-m", "compileall", "-q", "-x", "__pycache__", str(root / "scripts")],
                           capture_output=True, text=True, timeout=SMOKE_SECS, cwd=root)
        if c.returncode:
            return "compile"
        d = subprocess.run([*py, str(root / "scripts" / "diag.py"), "doctor", "--quick"], capture_output=True, text=True,
                           timeout=SMOKE_SECS, cwd=root, env=os.environ | {"GREENLIGHT_HOME": str(diag.home())})
        return None if isinstance(json.loads(d.stdout).get("checks"), list) else "doctor"
    except subprocess.TimeoutExpired:
        return "timeout"
    except (OSError, ValueError, AttributeError):
        return "doctor"


def _target_info(root: Path) -> dict[str, Any]:
    try:
        p = subprocess.run([sys.executable, "-I", str(root / "scripts" / "update.py"), "version"], capture_output=True,
                           text=True, timeout=SMOKE_SECS, cwd=root)
        info = json.loads(p.stdout)
        lo, hi = info["compat"]
        return {"compat": (int(lo), int(hi)), "schema": int(info["schema"])}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        raise UpdateError("unreadable_version") from None


def _check_swap(ver: str) -> Path:
    kind = managed()
    if kind not in ("versions", "none"):
        raise UpdateError(f"managed_{kind}")
    if not VERSION_RE.fullmatch(ver):
        raise UpdateError("bad_version")
    root = versions_dir() / ver
    if not all((root / f).is_file() for f in ESSENTIAL):
        raise UpdateError("not_installed")
    lo, hi = _target_info(root)["compat"]
    if not lo <= state_schema() <= hi:
        raise UpdateError("schema", "a newer Greenlight saved the data here, and this version can't read it")
    return root


def _restore(prev: str | None, wait: float) -> None:
    """Take a version that failed smoke() out of use. A failed first install doesn't wait for a tick: a busy one would leave
    the broken version live, and `swap --fresh` then refuses every retry."""
    if not prev:  # none, or a `current` that names no version
        current_link().unlink(missing_ok=True)
        return
    with drained(wait):
        _point(prev)


def _swap_locked(ver: str, wait: float, deadline: float, fresh: bool = False) -> dict[str, Any]:
    root = _check_swap(ver)
    if fresh:
        with drained(max(0.0, deadline - time.monotonic())):
            if managed() not in ("none", "versions") or active() is not None:
                raise UpdateError("already_installed", active() or managed())
            _point(ver)
        prev = None
    else:
        prev = active()
        if prev == ver:
            return {"ok": True, "current": ver, "changed": False}
        with drained(max(0.0, deadline - time.monotonic())):
            _point(ver)
    try:
        why = smoke(root)
    except BaseException:
        with contextlib.suppress(UpdateError):
            _restore(prev, wait)
        raise
    if why:
        _restore(prev, wait)
        raise UpdateError("smoke_failed", why)
    st = read_json(state_file(), {})
    retired = {**st.get("retired", {}), **({prev: int(time.time())} if prev else {})}
    retired.pop(ver, None)
    write_json(state_file(), {"previous": prev, "retired": retired})
    prune()
    return {"ok": True, "current": ver, "previous": prev, "changed": True, "scheduler": reschedule()}


def swap(ver: str, wait: float = 120.0, fresh: bool = False) -> dict[str, Any]:
    deadline = time.monotonic() + wait
    with update_lock(deadline):
        return _swap_locked(ver, wait, deadline, fresh=fresh)


def prune(now: float | None = None) -> list[str]:
    """Remove versions that are neither current nor previous and were replaced over RETIRE_SECS ago. Call under update_lock()."""
    st = read_json(state_file(), {})
    keep = {active(), st.get("previous")}
    now = time.time() if now is None else now
    gone = []
    for name, at in list(st.get("retired", {}).items()):
        if name not in keep and now - at > RETIRE_SECS and VERSION_RE.fullmatch(name):
            shutil.rmtree(versions_dir() / name, ignore_errors=True)
            st["retired"].pop(name)
            gone.append(name)
    if gone:
        write_json(state_file(), st)
    return gone


def scheduler_units() -> list[Path]:
    home = Path.home()
    return [p for p in (home / ".config/systemd/user/greenlight-auto.service", home / "Library/LaunchAgents/greenlight-auto.plist")
            if p.exists()]


def reschedule() -> str:
    """Rerun `auto.py install` from `current` when a scheduler unit runs a version folder or a copy that is gone.
    Call under update_lock(): it runs `current`, which another update may point at a version still in its smoke test."""
    target = current_link() / "scripts" / "auto.py"
    for unit in scheduler_units():
        text = unit.read_text(errors="replace")
        if str(target) in text or (str(code_dir()) not in text and str(skill_path()) not in text):
            continue  # already through current, or not ours to move (a git checkout's own unit)
        try:
            p = subprocess.run([sys.executable, str(target), "install"], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return "failed"
        return "reinstalled" if p.returncode == 0 else "failed"
    return "unchanged"


def rollback(wait: float = 120.0) -> dict[str, Any]:
    deadline = time.monotonic() + wait
    with update_lock(deadline):
        prev = read_json(state_file(), {}).get("previous")
        if not prev or not (versions_dir() / prev).is_dir():
            raise UpdateError("no_previous")
        return _swap_locked(prev, wait, deadline)


def _merge_memory(src: Path) -> None:
    mem = code_dir() / "memory"
    mem.mkdir(parents=True, exist_ok=True)
    for p in src.iterdir():
        if not (mem / p.name).exists():
            shutil.move(str(p), mem / p.name)
    shutil.rmtree(src, ignore_errors=True)  # what's left already had a copy in code/memory


def adopt(wait: float = 120.0) -> dict[str, Any]:
    """A copy (sync.sh) becomes versions/<its VERSION>: its notes move to code/memory, and the skill path links to current."""
    deadline = time.monotonic() + wait
    with update_lock(deadline):
        if managed() != "copy":
            raise UpdateError(f"managed_{managed()}")
        s = skill_path()
        with drained(max(0.0, deadline - time.monotonic())):  # the version is read under the lock: a deploy may be changing this copy, or have died doing it
            ver = (s / "VERSION").read_text().strip() if (s / "VERSION").exists() else "legacy"
            if ver.startswith(PARTIAL):  # half old, half new: as a version it would go live, and self_update no longer mend it
                raise UpdateError("partial")
            ver = ver if VERSION_RE.fullmatch(ver) else "legacy"
            dest = versions_dir() / ver
            if dest.exists():
                raise UpdateError("exists")
            versions_dir().mkdir(parents=True, exist_ok=True)
            if (s / "memory").is_dir() and not (s / "memory").is_symlink():
                _merge_memory(s / "memory")
            shutil.move(str(s), dest)
            _link_memory(dest)
            _point(ver)
        return {"ok": True, "current": ver, "adopted": True, "scheduler": reschedule()}


def _git(src: Path, *args: str, out: bool = True) -> str:
    try:
        p = subprocess.run(["git", "-C", str(src), *args], capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        raise UpdateError("git", f"git {args[0]} took over 2 minutes: check the network, or git {args[0]} by hand in {src}") from None
    if p.returncode:
        raise UpdateError("git", p.stderr.strip()[-200:])
    return p.stdout.strip() if out else ""


def _self_update_config() -> tuple[Path, str] | None:
    """config.json's self_update as (source, ref), source with its ~ as written; None when it's off."""
    conf = read_json(diag.home() / "config.json", {})
    conf = conf.get("self_update") if isinstance(conf, dict) else None
    if not (isinstance(conf, dict) and isinstance(conf.get("source"), str) and conf["source"].strip()):
        return None
    return Path(conf["source"]), str(conf.get("ref") or "origin/main")


def _git_ref_target(ref: str) -> tuple[str, str, str]:
    """(remote, branch, full_ref) for a self_update ref such as 'origin/main'."""
    remote, _, branch = ref.partition("/")
    # in full: a local branch or tag may be called "origin/main" too, and git would take that one
    return (remote if branch else ""), (branch or ref), (f"refs/remotes/{ref}" if branch else ref)


def _last_deploy() -> Path:
    return diag.home() / "deploy.json"


def _record_deploy(cfg: tuple[Path, str], failed: str | None) -> None:
    """What the last deploy came to, for self_update_status(): the timer runs it with nobody reading its output."""
    with contextlib.suppress(OSError):  # a full disk never fails the deploy itself
        write_json(_last_deploy(), {"source": str(cfg[0]), "ref": cfg[1], "failed": failed})


def deploy(wait: float = 600.0) -> dict[str, Any]:
    """_deploy(), with its outcome kept for doctor. A busy tick or a skip finished no update, so the last outcome stands."""
    cfg = _self_update_config()
    if cfg is None:
        return {"ok": True, "did": "off"}
    try:
        out = _deploy(cfg, wait)
    except Exception as e:
        reason = e.reason if isinstance(e, UpdateError) else "error"
        if reason != "busy":
            _record_deploy(cfg, reason)
        raise
    if out["did"] != "skip":
        _record_deploy(cfg, None)
    return out


PARTIAL = "partial-"  # a copied install's VERSION starts with it while its files are being changed


def _mark_copy(ver: str) -> None:
    """Set a copied install's VERSION."""
    _replace_text(skill_path() / "VERSION", ver + "\n")


def _left_partial() -> bool:
    """A copy whose deploy died partway, or had too full a disk to record that it failed. One under a minute old may still
    be copying. (The tick lock would tell, but trying it here could turn a real tick away.)"""
    if not version_info(skill_path())["version"].startswith(PARTIAL):
        return False
    return time.time() - (skill_path() / "VERSION").stat().st_mtime > 60


_BLOB_MODES = frozenset({"100644", "100755", "120000"})


def _git_blob_oid(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def _parse_raw_blobs(raw: str) -> dict[Path, set[tuple[bool, str]]]:
    """Parse `git log -z --no-renames --raw --no-abbrev --format=` output into {rel_path: {(is_symlink, blob_oid)}}."""
    blobs: dict[Path, set[tuple[bool, str]]] = {}
    for row in raw.split("\0:"):
        meta, sep, rest = row.partition("\0")
        name = rest.rstrip("\0")
        if not sep or not name:
            continue
        parts = meta.lstrip("\n:").split()
        if len(parts) < 4:
            continue
        rel = Path(name)
        for mode, oid in ((parts[0], parts[2]), (parts[1], parts[3])):
            if mode in _BLOB_MODES:
                blobs.setdefault(rel, set()).add((mode == "120000", oid))
    return blobs


def _copy_entry_blob(at: Path, base: Path) -> tuple[bool, str] | None:
    """(is_symlink, git_blob_oid) for a file or symlink contained in base, else None (never follows symlinks)."""
    try:
        if not at.parent.resolve().is_relative_to(base):
            return None
        if at.is_symlink():
            return (True, _git_blob_oid(os.fsencode(os.readlink(at))))
        if not at.is_file() or not at.resolve().is_relative_to(base):
            return None
        return (False, _git_blob_oid(at.read_bytes()))
    except (OSError, RuntimeError, ValueError):
        return None


def _deleted_blobs(src: Path, sha: str, root: Path) -> dict[Path, set[tuple[bool, str]]]:
    """Paths sha's history deleted that aren't in root, mapped to their pre-deletion (is_symlink, blob_oid) set."""
    raw = _git(src, "log", "-m", "-z", "--no-renames", "--diff-filter=D", "--raw", "--no-abbrev", "--format=", sha)
    return {
        rel: blobs for rel, blobs in _parse_raw_blobs(raw).items()
        if not rel.is_absolute() and ".." not in rel.parts and not (SKIP & set(rel.parts)) and not os.path.lexists(root / rel)
    }


def _dropped_candidates(src: Path, sha: str, deleted: dict[Path, set[tuple[bool, str]]]) -> list[tuple[Path, set[tuple[bool, str]]]]:
    """The copy's files and symlinks whose path sha's history deleted and whose current bytes match any historical repo
    version of that path (so skipped releases still clean up, while edited files and the user's own stay; emptied parent
    directories stay). Only queries full per-path history when the installed copy doesn't match a pre-deletion blob."""
    skill = skill_path()
    base = skill.resolve()
    present: list[tuple[Path, Path, tuple[bool, str]]] = []
    need_history: list[str] = []
    for rel, blobs in deleted.items():
        at = skill / rel
        cur_blob = _copy_entry_blob(at, base)
        if cur_blob is None:
            continue
        present.append((rel, at, cur_blob))
        if cur_blob not in blobs:
            need_history.append(rel.as_posix())
    for i in range(0, len(need_history), 200):
        raw = _git(src, "--literal-pathspecs", "log", "-m", "-z", "--no-renames", "--raw", "--no-abbrev", "--format=",
                   sha, "--", *need_history[i:i + 200])
        for rel, hist in _parse_raw_blobs(raw).items():
            if rel in deleted:
                deleted[rel].update(hist)
    return [(at, deleted[rel]) for rel, at, cur_blob in present if cur_blob in deleted[rel]]


def _deploy(cfg: tuple[Path, str], wait: float) -> dict[str, Any]:
    """A copied install (managed() == "copy") brought up to config.json "self_update": {"source": "<a git checkout>",
    "ref": "origin/main"}: fetch, and when the ref isn't the copy's VERSION, smoke-test that tree and copy it over under the
    tick lock. Files only the copy has (local worktrees, design files) stay, as scripts/sync.sh leaves them; ones the repo
    deleted go (_deleted_blobs/_dropped_candidates). Never for a versioned install (it updates itself). A git checkout whose
    "source" is the checkout itself fast-forwards instead (_deploy_git)."""
    src, ref = cfg[0].expanduser(), cfg[1]
    if managed() == "git" and src.resolve() == skill_path().resolve():
        return _deploy_git(src, ref, wait)
    if managed() != "copy":
        return {"ok": True, "did": "skip", "managed": managed()}
    if "/" in ref:
        _git(src, "fetch", "-q", ref.split("/", 1)[0], out=False)
    sha = _git(src, "rev-parse", "--short=8", f"{ref}^{{commit}}")
    cur = version_info(skill_path())["version"]
    if cur and cur != "unknown" and (sha.startswith(cur) or cur.startswith(sha)):
        return {"ok": True, "did": "current", "version": sha}
    with tempfile.TemporaryDirectory(prefix="gl-deploy-") as t:
        tar, root = Path(t) / "tree.tar", Path(t) / "tree"
        _git(src, "archive", "--format=tar", "-o", str(tar), sha, out=False)
        with tarfile.open(tar) as tf:  # a local checkout's own tree, not a download: its in-tree links (GEMINI.md -> AGENTS.md)
            tf.extractall(root, filter="data")  # stay; the data filter still refuses any link or path that leaves the tree
        (root / "VERSION").write_text(sha + "\n")
        if why := smoke(root):
            raise UpdateError("smoke", why)
        deleted = _deleted_blobs(src, sha, root)  # full-history walk stays outside drained(wait)
        with drained(wait):
            dropped = _dropped_candidates(src, sha, deleted)  # before the copy is marked partial: a git failure here changes nothing
            # no version until every file is in: a copy that fails partway is then never "current", and a tick that waited
            # for the lock (orch/phases.py take_tick_lock) sees the code changed under it
            _mark_copy(PARTIAL + sha)
            for link in (p for p in root.rglob("*") if p.is_symlink()):  # copytree can't overwrite a link (EEXIST): the copy's goes first
                with contextlib.suppress(FileNotFoundError):
                    if (old := skill_path() / link.relative_to(root)).is_symlink():
                        old.unlink()
            shutil.copytree(root, skill_path(), symlinks=True, dirs_exist_ok=True,
                            ignore=lambda d, names: [n for n in names if n in SKIP or n == ".gitignore"
                                                     or n == "VERSION" and Path(d) == root])
            base = skill_path().resolve()
            for at, allowed in dropped:
                if _copy_entry_blob(at, base) in allowed:  # re-verify right before unlink so concurrent edits survive
                    at.unlink(missing_ok=True)
            _mark_copy(sha)
    return {"ok": True, "did": "deployed", "version": sha, "previous": cur}


def self_update_status() -> str | None:
    """For diag.py doctor: None when self_update is off, "ok", or why deploy() leaves this install as it is."""
    cfg = _self_update_config()
    if cfg is None:
        return None
    how = managed()
    if how not in ("git", "copy"):
        return how
    try:
        src, ref = cfg[0].expanduser(), cfg[1]
        if how == "git":
            if src.resolve() != skill_path().resolve():
                return "other_checkout"
            remote, branch, target = _git_ref_target(ref)
            if not remote:
                return "no_remote"
            if why := _git_blocked(src, branch, target):
                return why
        else:
            _git(src, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
            if _left_partial():
                return "deploy_failed"
    except (UpdateError, OSError, RuntimeError, ValueError):  # RuntimeError: ~nobody; ValueError: a NUL in the path
        return "git"
    last = read_json(_last_deploy(), {})  # what only trying shows: a failed fetch, an untracked file in the way, a bad version
    if isinstance(last, dict) and last.get("failed") and (last.get("source"), last.get("ref")) == (str(cfg[0]), cfg[1]):
        return "deploy_failed"
    return "ok"


def _git_blocked(src: Path, branch: str, rev: str) -> str | None:
    """Why the checkout can't be fast-forwarded to rev: not on branch ("" when detached), edited, or with commits of its own."""
    if _git(src, "branch", "--show-current") != branch:
        return "branch"
    if _git(src, "status", "--porcelain", "--untracked-files=no"):
        return "dirty"
    sha = _git(src, "rev-parse", f"{rev}^{{commit}}")  # after the branch check: a checkout on another branch may not have rev
    try:
        _git(src, "merge-base", "--is-ancestor", "HEAD", sha, out=False)
    except UpdateError:
        return "diverged"
    return None


def _deploy_git(src: Path, ref: str, wait: float) -> dict[str, Any]:
    """The skill's own git checkout, fast-forwarded to ref once that tree passes smoke(). Only a clean checkout on ref's
    branch moves, and only forward: local commits or edits are someone's work, so it reports "skip" and leaves them.
    Every commit on main came in through a PR whose CI gate passed (the repo is squash-only), so ff-only takes only those."""
    remote, branch, target = _git_ref_target(ref)
    if remote:
        _git(src, "fetch", "-q", remote, out=False)
    if why := _git_blocked(src, branch, target):
        return {"ok": True, "did": "skip", "managed": "git", "why": why}
    head, sha = (_git(src, "rev-parse", f"{r}^{{commit}}") for r in ("HEAD", target))
    if head == sha:
        return {"ok": True, "did": "current", "version": sha[:8]}
    with tempfile.TemporaryDirectory(prefix="gl-deploy-") as t:
        tar, root = Path(t) / "tree.tar", Path(t) / "tree"
        _git(src, "archive", "--format=tar", "-o", str(tar), sha, out=False)
        with tarfile.open(tar) as tf:  # our own checkout's tree; the data filter still refuses links or paths that leave it
            tf.extractall(root, filter="data")
        if why := smoke(root):
            raise UpdateError("smoke", why)
    with drained(wait):
        if why := _git_blocked(src, branch, sha):  # it may have changed during the smoke test and the wait
            return {"ok": True, "did": "skip", "managed": "git", "why": why}
        _git(src, "merge", "--ff-only", "--no-overwrite-ignore", "-q", sha, out=False)
    return {"ok": True, "did": "deployed", "version": sha[:8], "previous": head[:8]}


def run(a: argparse.Namespace) -> dict[str, Any]:
    if a.cmd == "version":
        return version_info()
    if a.cmd == "status":
        return status()
    if a.cmd == "install":
        return install(Path(a.src).expanduser(), a.version)
    if a.cmd == "swap":
        return swap(a.ver, a.wait, fresh=a.fresh)
    if a.cmd == "rollback":
        return rollback(a.wait)
    if a.cmd == "deploy":
        return deploy(a.wait)
    return adopt(a.wait)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="update.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("version")
    sub.add_parser("status")
    i = sub.add_parser("install")
    i.add_argument("src")
    i.add_argument("--version")
    for name in ("swap", "rollback", "adopt", "deploy"):
        p = sub.add_parser(name)
        if name == "swap":
            p.add_argument("ver")
            p.add_argument("--fresh", action="store_true", help="only install when no active backend is in place")
        p.add_argument("--wait", type=float, default=600.0 if name == "deploy" else 120.0, help="seconds to wait for a running tick")
    a = ap.parse_args(argv)
    t0 = time.monotonic()
    try:
        out = run(a)
    except UpdateError as e:
        out = {"ok": False, "reason": e.reason, "detail": str(e)}
    if a.cmd in ("install", "swap", "rollback", "adopt") or a.cmd == "deploy" and out.get("did") not in ("off", "skip", "current"):
        kind = "rollback" if a.cmd == "rollback" else "update_apply"
        diag.event(kind, op=a.cmd, outcome="ok" if out.get("ok") else out["reason"], secs=round(time.monotonic() - t0, 2))
    print(json.dumps(out, indent=1))
    return 0 if out.get("ok", True) else 1


if __name__ == "__main__":
    diag.install("update")
    sys.exit(main())
