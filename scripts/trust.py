"""Trust-on-first-use for what a repo commits for Greenlight to run: direnv's `allow`, by SHA-256.

A repo's main checkout may hold a playbook, `.greenlight/lifecycle.md` and `.greenlight/prompts/<step>.md`, and its
`.greenlight/config.json` (or the legacy `.greenlight.json` beneath it) may name `setup` and `teardown` shell commands
and hold prompts, lifecycle knobs, Auto-run gates, dev-server settings and build-host settings (its `lifecycle`,
`prompts`, `automation`, `web`, `ios` and `macos` sections). All of them are code, commands, host targets or
instructions the repo's authors give this machine to run, so none is used until you approve the exact bytes:

  trust.py status [repo]     what the checkout holds, its digest, and whether you approved it (default: the current dir)
  trust.py allow <repo> [--sha HEX]   approve what it holds now (--sha: only if it still matches what you reviewed)
  trust.py revoke <repo>     forget the approval
  trust.py list              every approval

The digest covers every playbook file, the two hook strings and the config's gated sections (not the rest of the
config: a name or a look changes nothing it runs; a repo without gated sections keeps the digest it had). Any byte changed, added or removed is a new digest, and the old approval stops counting at
once: the playbook isn't read and the hooks don't run until you allow it again. Files are read only from the main
checkout (never a worktree's branch), never through a symlink out of it, and only under the size caps. Approvals live
in $GREENLIGHT_HOME/trusted_playbooks.json, keyed by the main checkout's path. Stdlib only.
"""
import argparse
import contextlib
import hashlib
import json
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ade_common
import diag
import phone_origin
from _gl import paths as _paths
from _gl import repo_config, state_io


def _home() -> Path:
    return globals().get("HOME") or _paths.home()


def _store() -> Path:
    return globals().get("STORE") or (_home() / "trusted_playbooks.json")


def __getattr__(name: str):
    if name == "HOME":
        return _paths.home()
    if name == "STORE":
        return _paths.state_path("trusted_playbooks.json")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
CFG = repo_config.LEGACY  # dash.py's repo_cfg: {"name", "look", "host", "hosts", "setup", "teardown"}
CONFIG = repo_config.FILE  # .greenlight/config.json, over CFG key by key (_gl/repo_config.py)
LIFECYCLE = repo_config.DEFAULT_DOC  # or the config's lifecycle.doc
PROMPTS = ".greenlight/prompts"
CFG_CAP = repo_config.CAP  # as repo_config's readers
FILE_CAP = 64 * 1024  # one playbook file
MAX_PROMPTS = 64
PROMPT_RE = re.compile(r"[\w-][\w.-]{0,99}\.md")
HOOKS = ("setup", "teardown")
HOOK_TIMEOUT = 600  # seconds a setup or teardown may run (dash.py's page hook, the same)


def main_of(path):
    """The main checkout (absolute, resolved) of the repo `path` is in, else None. Never a linked worktree."""
    try:
        p = Path(path).expanduser()
        if not p.is_dir():
            return None
        _, repo = ade_common.git_roots(str(p.resolve()))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return str(Path(repo).resolve()) if repo else None


def _read(main, rel, cap):
    """rel's bytes under main; None when missing. ValueError when it isn't safe: a symlink out of the checkout (or, for
    the config files, any symlink, as repo_cfg), not a regular file, or over cap."""
    root = Path(main).resolve()
    f = root / rel
    if not os.path.lexists(f):
        return None
    if rel in (CFG, CONFIG) and f.is_symlink():
        raise ValueError("symlink")
    real = f.resolve()
    if real != root and root not in real.parents:
        raise ValueError("escapes")
    st = os.stat(real)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("not a file")
    if st.st_size > cap:
        raise ValueError("too big")
    with open(real, "rb") as fh:
        data = fh.read(cap + 1)
    if len(data) > cap:
        raise ValueError("too big")
    return data


def _config(main, rejected):
    """The config files (.greenlight.json, then .greenlight/config.json over it) as one valid object, read once here."""
    merged: dict = {}
    for rel in (CFG, CONFIG):
        try:
            raw = _read(main, rel, CFG_CAP)
            cfg = json.loads(raw) if raw is not None else None
        except RecursionError:
            rejected[rel] = "too deep"
            continue
        except ValueError as e:  # json errors are ValueErrors too
            rejected[rel] = str(e) if str(e) in ("symlink", "escapes", "not a file", "too big") else "not json"
            continue
        except OSError:
            rejected[rel] = "unreadable"
            continue
        if cfg is not None:
            if repo_config.too_deep(cfg):
                rejected[rel] = "too deep"
                continue
            merged = repo_config.merge(merged, repo_config.validate_repo_config(cfg)[0])
    return merged


def _hooks(cfg):
    """{setup, teardown} strings from the config (only those that are strings)."""
    return {k: cfg[k] for k in HOOKS if isinstance(cfg.get(k), str) and cfg[k].strip()}


def _gated(cfg):
    """The config's sections that steer or run agents ({} when none): hashed, and used only once approved."""
    return {k: cfg[k] for k in repo_config.GATED if cfg.get(k)}


def _prompt_names(main, rejected):
    d = Path(main).resolve() / PROMPTS
    try:
        real = d.resolve()
        if not d.is_dir() or Path(main).resolve() not in real.parents:
            if d.is_dir():
                rejected[PROMPTS] = "escapes"
            elif d.is_symlink():  # to nothing, or to a file
                rejected[PROMPTS] = "unreadable"
            return []
        names = sorted(n for n in os.listdir(real) if n.endswith(".md"))
    except (OSError, RuntimeError):  # RuntimeError: a symlink to itself, before Python 3.13
        rejected[PROMPTS] = "unreadable"
        return []
    for n in [n for n in names if not PROMPT_RE.fullmatch(n)]:
        rejected[f"{PROMPTS}/{n}"] = "bad name"
    names = [n for n in names if PROMPT_RE.fullmatch(n)]
    for n in names[MAX_PROMPTS:]:
        rejected[f"{PROMPTS}/{n}"] = "too many"
    return names[:MAX_PROMPTS]


def snapshot(main):
    """What main holds for Greenlight, read once: {repo, files: {rel: text}, hooks: {setup?, teardown?}, config: {gated
    sections}, lifecycle: the lifecycle document's rel, rejected: {rel: why}, sha}. sha is "" when it holds nothing.
    Callers use these texts, never a second read, so what runs is what was hashed."""
    files: dict[str, str] = {}
    rejected: dict[str, str] = {}
    main = str(Path(main).resolve())
    cfg = _config(main, rejected)
    gated = _gated(cfg)
    doc = (gated.get("lifecycle") or {}).get("doc") or LIFECYCLE
    rels = [doc] + [f"{PROMPTS}/{n}" for n in _prompt_names(main, rejected)]
    for rel in rels:
        try:
            data = _read(main, rel, FILE_CAP)
            if data is not None:
                files[rel] = data.decode("utf-8")
        except UnicodeDecodeError:
            rejected[rel] = "not utf-8"
        except ValueError as e:
            rejected[rel] = str(e)
        except (OSError, RuntimeError):  # no permission, or a symlink to nothing or (RuntimeError, before Python 3.13) to itself
            rejected[rel] = "unreadable"
    hooks = _hooks(cfg)
    return {"repo": main, "files": files, "hooks": hooks, "config": gated, "lifecycle": doc, "rejected": rejected,
            "sha": digest(files, hooks, gated)}


def digest(files, hooks, config=None):
    """The canonical SHA-256 over every file's bytes (by path), the hook strings and the config's gated sections; "" for
    nothing at all. The gated sections join the body only when there are some, so a digest approved before they existed
    still matches."""
    if not files and not hooks and not config:
        return ""
    body = {"files": {rel: hashlib.sha256(t.encode()).hexdigest() for rel, t in sorted(files.items())},
            "hooks": {k: hooks[k] for k in HOOKS if k in hooks}, "v": 1}
    if config:
        body["config"] = config
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# ---- the allowlist

def load():
    try:
        d = json.loads(_store().read_text())
    except (OSError, ValueError):
        return {}
    return d.get("repos", {}) if isinstance(d, dict) and isinstance(d.get("repos"), dict) else {}


def _save(repos):
    store = _store()
    state_io.set_aside(store, lambda d: isinstance(d, dict) and isinstance(d.get("repos"), dict))
    tmp = store.with_name(f".{store.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps({"repos": repos}, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, store)


def state(snap):
    """none (nothing to trust), trusted, changed (approved once, different now) or untrusted (never approved)."""
    if not snap["sha"]:
        return "none"
    rec = load().get(snap["repo"])
    if not isinstance(rec, dict) or not rec.get("sha"):
        return "untrusted"
    return "trusted" if rec["sha"] == snap["sha"] else "changed"


def trusted(main):
    """(snapshot, True) when main's playbook and hooks are exactly what you approved; (snapshot, False) otherwise.
    A main checkout that can't be read is a None snapshot, never trusted."""
    if not main or not Path(main).is_dir():
        return None, False
    snap = snapshot(main)
    return snap, state(snap) == "trusted"


def allow(main, sha=None):
    if phone_origin.here():
        raise RuntimeError(phone_origin.WHY)
    snap = snapshot(main)
    if not snap["sha"]:
        raise RuntimeError("nothing to trust: no .greenlight/ playbook, and no setup/teardown, prompts, lifecycle, "
                           "automation, web, ios or macos in .greenlight/config.json or .greenlight.json")
    if sha and sha != snap["sha"]:
        raise RuntimeError(f"it changed since you reviewed it: now {snap['sha'][:12]}, not {sha[:12]}")
    with ade_common.locked(_store()):
        repos = load()
        repos[snap["repo"]] = {"sha": snap["sha"], "at": int(time.time()), "files": sorted(snap["files"]),
                               "hooks": sorted(snap["hooks"]), **({"config": sorted(snap["config"])} if snap["config"] else {})}
        _save(repos)
    diag.event("trust", op="allow", state="trusted", repo_h=diag.h(snap["repo"]))
    try:
        import greenlight  # noqa: PLC0415
        prefix = f"@untrusted-playbook:{diag.h(snap['repo'])}:"
        for k in list(greenlight.pinged()):
            if k.startswith(prefix):
                greenlight.resolve(k, "playbook approved")
    except Exception as e:  # noqa: BLE001 - ping resolution never blocks trust approval
        diag.event("trust", op="resolve", err=type(e).__name__)
    return snap


def revoke(main):
    main = str(Path(main).resolve())
    with ade_common.locked(_store()):
        repos = load()
        had = repos.pop(main, None) is not None
        _save(repos)
    diag.event("trust", op="revoke", state="untrusted", repo_h=diag.h(main))
    return had


def warn(snap, why):
    """Tell the user a repo's playbook or hooks were held back: one diag event, and a ping (once per FLAP per digest)."""
    st = state(snap)
    diag.event("trust", op="blocked", state=st, reason=why, repo_h=diag.h(snap["repo"]))
    text = (f"{Path(snap['repo']).name}'s committed Greenlight playbook "
            f"{'changed since you approved it' if st == 'changed' else 'is not approved yet'}: its {why} "
            f"didn't run, and its .greenlight/ lifecycle, prompts, Run: commands, web/ios/macos config and automerge stay off. Review "
            f"`python3 {shlex.quote(str(Path(__file__).resolve()))} status {shlex.quote(snap['repo'])}`, then `allow` it to turn them on.")
    with contextlib.suppress(Exception), contextlib.redirect_stdout(sys.stderr):  # ping's "skipped" note mustn't pollute JSON stdout
        import greenlight
        greenlight.ping(
            text,
            key=f"@untrusted-playbook:{diag.h(snap['repo'])}:{snap['sha'][:12]}",
            kind="trust",
            meta={"valid_while": {"playbook_repo": snap["repo"], "playbook_sha": snap["sha"]}},
        )
    print(f"trust: {text}", file=sys.stderr)


# ---- running a hook

def _timeout_label(timeout):
    return f"{timeout // 60} minute{'s' * (timeout != 60)}" if timeout >= 60 and timeout % 60 == 0 else f"{timeout}s"


def warn_rejected(snap):
    """Tell the user which committed playbook files can't load (too big, a symlink out, ...): one ping per set of reasons."""
    bad = snap["rejected"]
    diag.event("trust", op="rejected", n=len(bad), repo_h=diag.h(snap["repo"]))
    why = "; ".join(f"{rel}: {reason}" for rel, reason in sorted(bad.items())[:5])
    digest_of = hashlib.sha256(json.dumps(bad, sort_keys=True).encode()).hexdigest()
    text = (f"{Path(snap['repo']).name}'s committed Greenlight playbook has {len(bad)} file{'s' * (len(bad) != 1)} that can't load ({why}). "
            f"This host uses your saved copy or the default instead, so changes to it have no effect. "
            f"A playbook file may be up to {FILE_CAP // 1024} KB (a config file {CFG_CAP // 1024} KB) and must be a regular file in the checkout.")
    with contextlib.suppress(Exception), contextlib.redirect_stdout(sys.stderr):  # as warn
        import greenlight
        greenlight.ping(
            text,
            key=f"@rejected-playbook:{diag.h(snap['repo'])}:{digest_of[:12]}",
            kind="trust",
            meta={"valid_while": {"playbook_repo": snap["repo"], "playbook_rejected": bad}},
            infer_ws=False,  # it's about the repo: a workspace of that name has questions of its own
        )


def run_hook(cmd, cwd, timeout=None):
    """One setup or teardown shell command, run in cwd, its whole process group killed past timeout.
    None when it passed, else why not (its exit code and the last of its output)."""
    timeout = HOOK_TIMEOUT if timeout is None else timeout
    try:
        p = subprocess.Popen(cmd, shell=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,  # noqa: S602 - the owner's approved hook
                             stdin=subprocess.DEVNULL, text=True, errors="replace", start_new_session=True)
    except OSError as e:
        return f"it couldn't start: {type(e).__name__}"
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)
        try:
            p.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            for stream in (p.stdout, p.stderr):
                with contextlib.suppress(OSError):
                    if stream:
                        stream.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                p.wait(timeout=2)
        return f"it ran over {_timeout_label(timeout)}"
    return None if p.returncode == 0 else f"exit {p.returncode}: " + (err or out).strip()[-300:]


def _has_git_marker(path: Path) -> bool:
    """True when `path` or any ancestor contains a `.git` entry (main checkout, linked worktree, or subdir)."""
    return any(os.path.lexists(folder / ".git") for folder in (path, *path.parents))


def section_trust_root(root: str | Path, main: str | Path | None = None) -> Path | None:
    """The checkout whose trust.py approval governs `root`'s gated config sections, or None to fail closed."""
    if main is not None and str(main).strip():
        return Path(main).resolve()
    root_p = Path(root).resolve()
    if not root_p.is_dir():
        return None
    if _has_git_marker(root_p):
        resolved = main_of(root_p)
        return Path(resolved).resolve() if resolved else None
    return root_p


def repo_section(
    name: str,
    root: str | Path,
    main: str | Path | None = None,
    project: str | None = None,
    *,
    also: tuple[str, ...] = (),
    warn_untrusted: bool = False,
    repo_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One trust-gated object section (web, ios, macos) for `root`: approved main-checkout repo config (never a
    linked worktree's branch), then ~/.greenlight/config.json, then your per-repo override.

    When `repo_override` is supplied (e.g. an originating host's bridge payload, including `{}`), it is authoritative
    for the repo layer and bypasses mirror disk trust checks.
    """
    root_p = Path(root).resolve()
    if repo_override is not None:
        return repo_config.section(name, root_p, None, project, also=also, repo=repo_override)
    trust_root = section_trust_root(root_p, main)
    snap, ok = trusted(trust_root) if trust_root is not None else (None, False)
    names = (*also, name)
    if warn_untrusted and snap and not ok and any(n in snap["config"] for n in names):
        warn(snap, name)
    repo_cfg = snap["config"] if (snap and ok) else {}
    return repo_config.section(name, root_p, trust_root, project, also=also, repo=repo_cfg)


def repo_hook(kind, path, main=None, timeout=None):
    """Run main's trusted `kind` hook (setup | teardown) in the worktree at path. Returns (ran, error): (False, None)
    when there's no hook, (False, "untrusted") when there's one you haven't approved (pinged), (True, err|None) else."""
    main = main or main_of(path)
    has_own, own = repo_config.hook_override(main, kind) if main else (False, None)
    if has_own:  # your own unambiguous override: empty disables the repo's hook; non-empty runs without approval
        if not (isinstance(own, str) and own.strip()):
            return False, None
        with diag.span("hook", op=kind) as sp:
            err = run_hook(own, path, timeout)
            sp["outcome"] = "fail" if err else "pass"
        return True, err
    snap, ok = trusted(main)
    if not snap or kind not in snap["hooks"]:
        return False, None
    if not ok:
        warn(snap, kind)
        return False, "untrusted"
    with diag.span("hook", op=kind) as sp:
        err = run_hook(snap["hooks"][kind], path, timeout)
        sp["outcome"] = "fail" if err else "pass"
    return True, err


# ---- the CLI

def _resolve(ref, allow_stored=False):
    main = main_of(ref)
    if not main:
        with contextlib.suppress(Exception):
            import ade_basement
            main = ade_basement.resolve_saved(ref)
            main = main and str(Path(main).resolve())
    if not main:
        p = Path(ref).expanduser()
        if p.is_dir():
            rp = p.resolve()
            if not _has_git_marker(rp) and (snapshot(rp)["sha"] or str(rp) in load()):
                return str(rp)
    if not main and allow_stored:
        stored = load()
        for cand in (str(ref), str(Path(ref).expanduser().resolve())):
            if cand in stored:
                return cand
    if not main:
        raise RuntimeError(f"not a git checkout or a registered repo: {ref}")
    return main


def status(main):
    snap = snapshot(main)
    rec = load().get(snap["repo"]) or {}
    return {"repo": snap["repo"], "state": state(snap), "sha": snap["sha"], "approved_sha": rec.get("sha", ""),
            "files": sorted(snap["files"]), "hooks": snap["hooks"], "config": snap["config"], "rejected": snap["rejected"]}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="trust.py", description=__doc__.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status").add_argument("repo", nargs="?", default=".")
    a = sub.add_parser("allow")
    a.add_argument("repo")
    a.add_argument("--sha", help="approve only if the digest still matches this one")
    sub.add_parser("revoke").add_argument("repo")
    sub.add_parser("list")
    args = ap.parse_args(argv)
    try:
        with diag.span("trust_cli", op=args.cmd):
            if args.cmd == "list":
                out = load()
            elif args.cmd == "status":
                out = status(_resolve(args.repo))
            elif args.cmd == "allow":
                target = _resolve(args.repo)
                allow(target, args.sha)
                out = status(target)
            else:
                target = _resolve(args.repo, allow_stored=True)
                out = {"repo": target, "revoked": revoke(target)}
    except RuntimeError as e:
        print(f"trust.py: {e}", file=sys.stderr)
        return 1
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    diag.install("trust")
    sys.exit(main())
