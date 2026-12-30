"""Lifecycle DSL parser, base-stamp tracker, repo options, and macOS detection.

Stdlib-only: runtime hooks (`STATE`, `ROOT`, `CONFIG`, `BOT`, `UNTRUSTED`,
`repo_main`, trust/git/stat callbacks) are injected via `gl` or explicit kwargs
so `scripts/greenlight.py` monkeypatches keep intercepting calls cleanly.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

BUILTIN: dict[str, str] = {
    "mr_open": "An MR exists for the branch.",
    "ci_green": "The head pipeline succeeded (or there's no CI).",
    "no_conflicts": "No merge conflicts.",
    "verified": "A fresh verifier passed it end to end on the current head commit.",
    "review_bot": "The review bot is assignee and reviewer.",
    "milestone": "A release milestone is set.",
    "ready": "Not a draft.",
    "threads": "No unresolved threads.",
    "approved": "The required approvals are in.",
    "merge": "The forge reports it mergeable.",
}
STAGE_RE = re.compile(r"^\s*\d+\.\s+`(\w+)`[ \t]*(?:—|-)?[ \t]*(.*)$", re.M)
DONE_RE = re.compile(r"\s*Done:\s*`(signoff|(?:label|check)=[^`]+)`")
RUN_RE = re.compile(r"\s*Run:\s*`([^`]+)`")
OWNER_RE = re.compile(r"\s*Owner:\s*`(agent|me|reviewers|ci)`")
PHASE_RE = re.compile(r"\s*Phase:\s*`(define|build|verify|review|land)`")
SECTION_RE = re.compile(r"^##[ \t]+(Rules|Checklist|Local Checks)\b[^\n]*$", re.M)

BASE_RE = re.compile(r"^<!-- greenlight-base: ([^>\n]*) -->[ \t]*(?:\n|\Z)", re.M)
BASE_PARTS: tuple[str, ...] = ("intro", "options", "stages", "rules", "checklist", "local_checks")
REFUSE_STUB: dict[str, Any] = {"stages": [{"key": "merge"}], "options": {}}
REFUSABLE: tuple[str, ...] = tuple(REFUSE_STUB)
REPO_CFG_FILES: tuple[str, str] = (".greenlight.json", ".greenlight/config.json")  # _gl/repo_config.py LEGACY, FILE
TIDY_ROUNDS = 20

REPO_FAIL_TTL = 60
SSH_443_HOSTS: dict[str, str] = {
    "ssh.github.com": "github.com",
    "altssh.gitlab.com": "gitlab.com",
    "altssh.bitbucket.org": "bitbucket.org",
}
FORGE_HOSTS: set[str] = {"github.com", "gitlab.com", "bitbucket.org"}
DEFAULT_PORTS: set[str] = {"22", "80", "443", "9418"}
_SCHEME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9+.-]*://")
_HOST = r"(?:\[[^\]/]*\]|[^/:\[\]]+)"
SSH_SCHEMES: set[str] = {"ssh", "git+ssh", "ssh+git"}

HOST_MODES: tuple[str, ...] = ("server", "mac", "auto")
_MAC_SKIP_DIRS: frozenset[str] = frozenset({
    ".git", "node_modules", "vendor", "target", ".build", "DerivedData",
    "Pods", ".venv", "__pycache__", "dist", "build",
})
_MAC_SWIFT_IMPORTS = re.compile(r"^\s*import\s+(?:AppKit|SwiftUI|UIKit|Cocoa|XCTest|XCUIApplication)\b", re.M)
_MAC_BUILD_RE = re.compile(r"\b(?:xcodebuild|swiftc|xcrun\s+simctl)\b|\.app/Contents/MacOS\b")
_MAC_PKG_RE = re.compile(r"\.(?:macOS|iOS|tvOS|watchOS|visionOS)\s*\(")
_MAC_REASON_TTL = 300.0


def lifecycle_names(project: Any) -> list[str]:
    parts = [p for p in str(project or "").strip("/").split("/") if p]
    if str(project or "").startswith(("/", "~")):
        parts = parts[-1:]
    return ([f"{'__'.join(parts)}.md"] if len(parts) > 1 else []) + ([f"{parts[-1]}.md"] if parts else [])


def repo_lifecycle(project: Any, *, gl: Any) -> tuple[Path, str] | None:
    """(path, text) of the main checkout's .greenlight/lifecycle.md when trusted, else None."""
    trust_mod = gl._mod("trust")
    main = gl.repo_main(project)
    snap, ok = trust_mod.trusted(main) if main else (None, False)
    if not snap or not snap["files"]:
        return None
    if not ok:
        gl.UNTRUSTED[snap["repo"]] = snap
        return None
    rel = snap.get("lifecycle") or trust_mod.LIFECYCLE  # the config's lifecycle.doc, else .greenlight/lifecycle.md
    if rel not in snap["files"]:
        return None
    text = snap["files"][rel].replace("\r\n", "\n").replace("\r", "\n")
    return Path(snap["repo"]) / rel, text


def repo_config_gated(project: Any, *, gl: Any) -> dict[str, Any]:
    """The repo config's lifecycle and automation sections when trust.py approved them, else {} (an unapproved one is
    held back and pinged, as the playbook is)."""
    trust_mod = gl._mod("trust")
    main = gl.repo_main(project)
    snap, ok = trust_mod.trusted(main) if main else (None, False)
    cfg = (snap or {}).get("config") or {}
    secs = {k: dict(cfg[k]) for k in ("lifecycle", "automation") if isinstance(cfg.get(k), dict) and cfg[k]}
    if secs and not ok and snap:
        gl.UNTRUSTED[snap["repo"]] = snap
        return {}
    return secs


def own_lifecycle(project: Any, *, state: Path) -> Path | None:
    """Your own saved copy (~/.greenlight/lifecycles/<org>__<repo>.md or <repo>.md), else None."""
    return next((f for f in (state / "lifecycles" / n for n in lifecycle_names(project)) if f.exists()), None)


def base_source(project: Any, *, repo: bool = True, gl: Any) -> tuple[Path, str, str]:
    """What your own lifecycle overrides: lifecycle_source without it."""
    names = lifecycle_names(project)
    if repo and (found := gl._repo_lifecycle(project)):
        return found[0], found[1], "repo"
    f = next((f for f in (gl.ROOT / "lifecycles" / n for n in names) if f.exists()), gl.ROOT / "lifecycles" / "default.md")
    return f, f.read_text(), "default" if f.name == "default.md" else "bundled"


def lifecycle_source(project: Any, *, gl: Any) -> tuple[Path, str, str]:
    """(file, text, source): user copy, else trusted repo playbook, else bundled, else default.md."""
    if own := gl._own_lifecycle(project):
        return own, own.read_text(), "yours"
    return gl._base_source(project)


def kind_base(project: Any, src: str | None, *, gl: Any) -> tuple[Path, str, str]:
    """The base a copy stamped `src=` follows, or is saved over again."""
    if src == "default":
        f = gl.ROOT / "lifecycles" / "default.md"
        return f, f.read_text(), "default"
    return gl._base_source(project, repo=src in (None, "repo"))


def repo_prompt_entry(project: Any, kind: Any, *, gl: Any) -> str | None:
    trust_mod = gl._mod("trust")
    main = gl.repo_main(project) if re.fullmatch(r"[\w-]{1,64}", str(kind or "")) else None
    snap, ok = trust_mod.trusted(main) if main else (None, False)
    rel = f"{trust_mod.PROMPTS}/{kind}.md"
    inline = ((snap or {}).get("config") or {}).get("prompts") or {}
    if not snap or (rel not in snap["files"] and kind not in inline):
        return None
    if not ok:
        gl.UNTRUSTED[snap["repo"]] = snap
        return None
    text = snap["files"][rel] if rel in snap["files"] else inline[kind]  # the prompt file wins over the config's prompts.<kind>
    return text.strip() or None


def warn_untrusted(*, gl: Any) -> None:
    """Ping once per repo whose committed playbook was held back this run."""
    trust_mod = gl._mod("trust")
    for snap in list(gl.UNTRUSTED.values()):
        trust_mod.warn(snap, "playbook")
    gl.UNTRUSTED.clear()


def clone_lifecycle_doc(doc: dict[str, Any]) -> dict[str, Any]:
    out = dict(doc)
    out["stages"] = [dict(s) for s in doc["stages"]]
    out["options"] = dict(doc["options"])
    for k in ("follows_base", "tracks_base"):
        if k in doc:
            out[k] = list(doc[k])
    if isinstance(doc.get("base"), dict):
        out["base"] = dict(doc["base"])
    for k in ("config_lifecycle", "config_autorun"):
        if isinstance(doc.get(k), dict):
            out[k] = dict(doc[k])
    if isinstance(doc.get("saved"), dict):
        saved = dict(doc["saved"])
        if isinstance(saved.get("stages"), list):
            saved["stages"] = [dict(s) for s in saved["stages"]]
        if isinstance(saved.get("options"), dict):
            saved["options"] = dict(saved["options"])
        out["saved"] = saved
    return out


def file_stat_key(path: Any, *, stat_key_fn: Any) -> tuple[Any, ...] | None:
    if not path:
        return None
    try:
        st = Path(path).stat()
        return (str(path), *stat_key_fn(path, st))
    except OSError:
        return (str(path), 0, 0, -1)


def prompts_stat_key(main: Any, *, stat_key_fn: Any) -> tuple[Any, ...] | None:
    if not main:
        return None
    pdir = Path(main) / ".greenlight" / "prompts"
    try:
        if not pdir.is_dir():
            return ()
        return (
            file_stat_key(pdir, stat_key_fn=stat_key_fn),
            tuple((f.name, file_stat_key(f, stat_key_fn=stat_key_fn)) for f in sorted(pdir.iterdir())),
        )
    except OSError:
        return None


def is_repo_untrusted(main: Any, untrusted: dict[str, Any]) -> bool:
    if not main or not untrusted:
        return False
    if main in untrusted:
        return True
    try:
        return str(Path(main).resolve()) in untrusted
    except OSError:
        return False


def _custom_doc_path(main: Any, *, gl: Any) -> Path | None:
    """Resolve a repo config's custom lifecycle.doc under .greenlight/, else None."""
    if not main:
        return None
    cfg = gl._repo_config.read_repo(main) or {}
    lc = cfg.get("lifecycle") if isinstance(cfg, dict) else None
    doc = lc.get("doc") if isinstance(lc, dict) else None
    return Path(main) / doc if isinstance(doc, str) and doc else None


def lifecycle_cache_key(project: Any, *, gl: Any) -> tuple[Any, ...] | None:
    own = gl._own_lifecycle(project)
    names = lifecycle_names(project)
    default_lc = gl.ROOT / "lifecycles" / "default.md"
    bundled = next((f for f in (gl.ROOT / "lifecycles" / n for n in names) if f.exists()), default_lc)
    trust_mod = gl._mod("trust")
    main = gl.repo_main(project)
    if is_repo_untrusted(main, gl.UNTRUSTED):
        return None
    repo_lc = Path(main) / trust_mod.LIFECYCLE if main else None
    custom_lc = _custom_doc_path(main, gl=gl)
    repo_cfg = Path(main) / REPO_CFG_FILES[0] if main else None
    repo_new = Path(main) / REPO_CFG_FILES[1] if main else None  # its lifecycle.doc and lifecycle section
    return (
        str(gl.STATE), str(gl.ROOT), str(project or ""),
        gl._file_stat_key(own), gl._file_stat_key(bundled), gl._file_stat_key(default_lc),
        str(main or ""), gl._file_stat_key(repo_lc), gl._file_stat_key(custom_lc),
        gl._file_stat_key(repo_cfg), gl._file_stat_key(repo_new),
        gl._base_id(project, "repo") if main else None,
        gl._prompts_stat_key(main), gl._file_stat_key(trust_mod.STORE),
        id(trust_mod.trusted),
    )


def lifecycle_doc(project: Any, *, gl: Any) -> dict[str, Any]:
    """Parse and return the lifecycle document, reusing the stat-keyed cache when fresh."""
    ck = gl._lifecycle_cache_key(project)
    if ck is not None:
        with gl._CACHE_LOCK:
            hit = gl._LIFECYCLE_CACHE.get(ck)
        if hit is not None and all(gl._file_stat_key(f) == k for f, k in hit[1]):
            return clone_lifecycle_doc(hit[0])
    untrusted_before = len(gl.UNTRUSTED)
    f, text, source = gl.lifecycle_source(project)
    doc = parse_lifecycle(f, text, source, root=gl.ROOT)
    gated = repo_config_gated(project, gl=gl)
    if gated.get("lifecycle"):
        doc["config_lifecycle"] = gated["lifecycle"]
    if (gated.get("automation") or {}).get("autorun"):
        doc["config_autorun"] = dict(gated["automation"]["autorun"])
    followed = None
    if source != "yours":
        doc |= {"tracks_base": list(BASE_PARTS), "tracks_src": source}
    else:
        st = stamp(text)
        doc.update(tracks_base=[], tracks_src=st.get("src", ""), host_only=host_only(doc["options"], st))
        if st:
            followed = gl._follow_base(project, doc, st)
    main = gl.repo_main(project)
    if ck is not None and len(gl.UNTRUSTED) == untrusted_before and not is_repo_untrusted(main, gl.UNTRUSTED):
        with gl._CACHE_LOCK:
            if len(gl._LIFECYCLE_CACHE) > 256:
                gl._LIFECYCLE_CACHE.clear()
            gl._LIFECYCLE_CACHE[ck] = (clone_lifecycle_doc(doc), [(x, gl._file_stat_key(x)) for x in (f, followed) if x])
    return doc


def but_host(options: dict[str, Any]) -> str:
    """Hash of the Options other than "Run agents on"."""
    return part_hash({"options": {k: v for k, v in options.items() if k != "host"}}, "options")


def host_only(options: dict[str, Any], st: dict[str, str]) -> bool:
    """Whether a copy's Options differ from the base's by "Run agents on" at most: the stamp's `host_only` is their hash
    when saved so (a hand edit since no longer matches). A copy stamped without one is compared with its base's hash."""
    if st.get("host_only") == but_host(options):
        return True
    rest = {k: v for k, v in options.items() if k != "host"}
    return st.get("options") in {
        part_hash({"options": o}, "options") for o in (rest, *({**rest, "host": h} for m in HOST_MODES for h in (m, m.title(), m.upper())))}


def stamp(text: str) -> dict[str, str]:
    m = BASE_RE.search(text)
    return dict(x.split("=", 1) for x in m[1].split() if "=" in x) if m else {}


def scp_url(remote: str) -> str | None:
    """Parse git's scp-like `[user@]host:path` syntax into an `ssh://` URL, or None."""
    if "://" in remote or not (m := re.match(rf"((?:[^@/:\[]*@)?{_HOST}):(.*)", remote, re.S)):
        return None
    if m[2].startswith("/"):
        return f"ssh://{m[1]}{m[2]}"
    return f"ssh://{m[1]}/{'' if m[2].startswith('~') else '~/'}{m[2]}"


def forge_key(remote: str) -> str:
    """Canonical `host/path` key for a git remote URL, or empty string when local/unrecognized."""
    remote = re.sub(r"^[A-Za-z][A-Za-z0-9+.-]*::", "", remote.strip(), count=1)
    if not _SCHEME_RE.match(remote) and not (remote := scp_url(remote) or ""):
        return ""
    m = re.match(rf"([^:]+)://(?:([^@/:\[]+)[^@/\[]*@)?({_HOST})(?::(\d+))?/(.+)", remote.removesuffix("/").removesuffix(".git"), re.S)
    if not m or "@" in m[3]:
        return ""
    host, path = SSH_443_HOSTS.get(h := m[3].lower(), h), m[5]
    if host in FORGE_HOSTS:
        return f"{host}/{path.removeprefix('~/').lstrip('/').lower()}"
    if m[1].lower() in SSH_SCHEMES and path.startswith("~"):
        if (m[2] or "").startswith("~"):
            return ""
        who, _, path = path.partition("/")
        host = f"{(m[2] or '') if who == '~' else who}@{host}"
    return f"{host}{f':{m[4]}' if m[4] and m[4] not in DEFAULT_PORTS else ''}/{path}"


def base_id(project: Any, kind: str, f: Any = None, *, gl: Any) -> str | None:
    """Stable 8-char hash identifying a lifecycle base (forge project for repos, filename otherwise)."""
    if kind != "repo":
        key = Path(f).name
    elif not (main := gl.repo_main(project)):
        return None
    else:
        hit = gl.REPO_IDS.get(main)
        if not hit or time.monotonic() - hit[0] >= (gl.REPO_MAIN_TTL if hit[1] else REPO_FAIL_TTL):
            try:
                url = gl.ade_common._primary_remote_url(main)
                key = forge_key(url) or (main if url or gl.ade_common.git(main, "rev-parse", "--git-dir") else "")
            except Exception:  # noqa: BLE001 - git timed out or failed: cache failure like an answer
                key = ""
            hit = gl.REPO_IDS[main] = (time.monotonic(), key or (hit[1] if hit else ""))
        if not (key := hit[1]):
            return None
    return hashlib.sha256(key.encode()).hexdigest()[:8]


def part_hash(doc: dict[str, Any], k: str) -> str:
    return hashlib.sha256(json.dumps(doc.get(k), sort_keys=True).encode()).hexdigest()[:12]


def follow_base(project: Any, doc: dict[str, Any], st: dict[str, str], *, gl: Any) -> Path | None:
    """Adopt unchanged base parts that moved since the user's copy was stamped."""
    if not (same := [k for k in BASE_PARTS if st.get(k) == part_hash(doc, k)]):
        return None
    doc["tracks_base"] = same
    src = st.get("src", "")
    if src == "repo" and (not st.get("id") or (bid := gl._base_id(project, "repo")) != st["id"]):
        if st.get("id") and bid:
            doc["restamps"] = True
        return None
    found = gl._kind_base(project, src)
    if found[2] != src or st.get("id") != gl._base_id(project, found[2], found[0]):
        if src != "repo":
            doc["restamps"] = True
        return found[0]
    base, refused = as_saved(project, *found, root=gl.ROOT)
    if moved := [k for k in same if k not in refused and st[k] != part_hash(base, k)]:
        doc["saved"] = {k: doc[k] for k in moved}
        doc.update({k: base[k] for k in moved}, follows_base=moved)
        doc["base"] = {"file": base["file"], "source": base["source"]}
    return found[0]


def stamped_lifecycle_md(project: Any, doc: dict[str, Any], unsent: tuple[str, ...] = (), *, gl: Any) -> str:
    """Render `lifecycle_md` stamped with the base it overrides."""
    was = gl.lifecycle_doc(project)
    cur = was if unsent else {}
    held = {k for k in unsent if k in cur.get("follows_base", ())}
    merged = {**doc, **{k: cur.get(k, "") for k in unsent}, **{k: cur["saved"][k] for k in held}}
    md = settled_md(project, merged, state=gl.STATE, root=gl.ROOT)
    prev = stamp(own.read_text()) if (own := gl._own_lifecycle(project)) else {}
    f, text, kind = gl._kind_base(project, prev.get("src"))
    bid = gl._base_id(project, kind, f)
    same = {but_host(was["options"])} if was.get("host_only") else set()  # Options that leave the repo's knobs on
    if keeps_stamp(project, prev, kind, bid, gl=gl):
        st = {k: prev[k] for k in ("src", "id", *BASE_PARTS) if k in prev}
    else:
        base, refused = as_saved(project, f, text, kind, root=gl.ROOT)
        same.add(but_host(base["options"]))
        kept = refused | held if (prev.get("src"), prev.get("id")) == (kind, bid) else set()
        st = {
            "src": kind,
            **({"id": bid} if bid else {}),
            **{k: prev[k] if k in kept and k in prev else part_hash(base, k) for k in BASE_PARTS},
        }
    if (opts := but_host(parse_lifecycle(f, md, "yours", root=gl.ROOT)["options"])) in same:
        st["host_only"] = opts
    title, _, rest = md.partition("\n")
    return f"{title}\n<!-- greenlight-base: {' '.join(f'{k}={v}' for k, v in st.items())} -->\n{rest}"


def settled_md(project: Any, doc: dict[str, Any], *, state: Path, root: Path | None = None) -> str:
    """Render `lifecycle_md` repeatedly until parsing and re-rendering reaches a fixed point."""
    md = lifecycle_md(project, doc)
    for _ in range(TIDY_ROUNDS):
        try:
            nxt = lifecycle_md(project, parse_lifecycle(state / "lifecycles" / "settle.md", md, "yours", root=root))
        except ValueError:
            return md
        if nxt == md:
            break
        md = nxt
    return md


def as_saved(project: Any, f: Path, text: str, kind: str, *, root: Path | None = None) -> tuple[dict[str, Any], set[str]]:
    """Return `(settled_base, refused_parts)` as a saved copy of `text` reads back."""
    base = parse_lifecycle(f, text, kind, root=root)
    stub = REFUSE_STUB
    cur, refused = base, set()
    for _ in range(TIDY_ROUNDS):
        refused |= {k for k in stub if not writes(project, {**stub, k: cur[k]})}
        nxt = parse_lifecycle(f, lifecycle_md(project, {**cur, **{k: stub[k] for k in refused}}), kind, root=root)
        nxt = {**nxt, **{k: base[k] for k in refused}}
        if all(part_hash(nxt, k) == part_hash(cur, k) for k in BASE_PARTS):
            return nxt, refused
        cur = nxt
    return {**cur, "stages": base["stages"]}, refused | {"stages"}


def writes(project: Any, doc: dict[str, Any]) -> bool:
    try:
        lifecycle_md(project, doc)
    except ValueError:
        return False
    return True


def keeps_stamp(project: Any, prev: dict[str, str], kind: str, bid: str | None, *, gl: Any) -> bool:
    if prev.get("src") != "repo":
        return False
    if kind == "repo":
        return bid is None
    return not prev.get("id") or gl._base_id(project, "repo") in (None, prev["id"])


def parse_lifecycle(f: Path, text: str, source: str, *, root: Path | None = None) -> dict[str, Any]:
    parts = SECTION_RE.split(text)
    head, sections = parts[0], dict[str, str]()
    for i in range(1, len(parts) - 1, 2):
        k = parts[i].lower().replace(" ", "_")
        sections[k] = "\n\n".join(x for x in (sections.get(k, ""), parts[i + 1].strip()) if x)
    stages = []
    for key, rest in STAGE_RE.findall(head):
        m, run, own, ph = DONE_RE.search(rest), RUN_RE.search(rest), OWNER_RE.search(rest), PHASE_RE.search(rest)
        req = PHASE_RE.sub("", OWNER_RE.sub("", RUN_RE.sub("", DONE_RE.sub("", rest)))).strip()
        stage: dict[str, str] = {
            "key": key,
            "req": req,
            "done": m[1] if m else ("" if key in BUILTIN else "signoff"),
            "run": run[1] if run else "",
        }
        if own and key not in BUILTIN:
            stage["owner"] = own[1]
        if ph and key not in BUILTIN:
            stage["phase"] = ph[1]
        stages.append(stage)
    m = re.search(r"^Options:(.*)$", head, re.M)
    first = STAGE_RE.search(head) or m
    is_default = root is not None and f.name == "default.md" and f.parent == root / "lifecycles"
    intro = "" if is_default else re.sub(
        r"^Options:.*$|\A#.*$", "", BASE_RE.sub("", head[:first.start()] if first else head).lstrip(), flags=re.M
    ).strip()
    return {
        "stages": stages,
        "options": dict(re.findall(r"`(\w+)=?([^`]*)`", m[1])) if m else {},
        "rules": sections.get("rules", ""),
        "checklist": sections.get("checklist", ""),
        "local_checks": sections.get("local_checks", ""),
        "intro": intro,
        "file": str(f),
        "source": source,
    }


def _one_line(val: Any) -> str:
    return " ".join(str(val or "").split())


def format_stage(i: int, s: dict[str, Any]) -> str:
    done = "" if s["key"] in BUILTIN else _one_line(s.get("done")) or "signoff"
    if not re.fullmatch(r"|signoff|(?:label|check)=[^`\s][^`]*", done):
        raise ValueError(f"bad Done for {s['key']}: {done}")
    run = _one_line(s.get("run")) if done == "signoff" else ""
    if "`" in run:
        raise ValueError(f"a Run command can't hold a backtick: {s['key']}")
    own = "" if s["key"] in BUILTIN else _one_line(s.get("owner"))
    if own not in ("", "agent", "me", "reviewers", "ci"):
        raise ValueError(f"bad Owner for {s['key']}: {own}")
    phase = "" if s["key"] in BUILTIN else _one_line(s.get("phase"))
    if phase not in ("", "define", "build", "verify", "review", "land"):
        raise ValueError(f"bad Phase for {s['key']}: {phase}")
    return (
        f"{i}. `{s['key']}` — {_one_line(s.get('req'))}"
        + (f" Done: `{done}`" if done else "")
        + (f" Run: `{run}`" if run else "")
        + (f" Owner: `{own}`" if own else "")
        + (f" Phase: `{phase}`" if phase else "")
    )


def format_options(opts: dict[str, Any]) -> str:
    parts = []
    for k, v in opts.items():
        ks, vs = str(k), str(v or "")
        if not re.fullmatch(r"\w+", ks):
            raise ValueError(f"bad option key: {ks}")
        if any(c in vs for c in "`\n\r"):
            raise ValueError(f"option {ks} can't hold backticks or newlines")
        parts.append(f"`{ks}={vs}`" if vs else f"`{ks}`")
    return "Options: " + " ".join(parts)


def _validate_stages(stages: list[dict[str, Any]]) -> None:
    keys = [s["key"] for s in stages]
    if not keys or len(set(keys)) != len(keys) or not all(re.fullmatch(r"\w+", k) for k in keys):
        bad = [k for i, k in enumerate(keys) if k in keys[:i] or not re.fullmatch(r"\w+", k)]
        raise ValueError("each stage needs its own key, of letters, digits and _ only" + (f": {', '.join(bad)}" if any(bad) else ""))
    if late := [k for k in split_merge(keys)[1] if k in BUILTIN]:
        raise ValueError(f"only your own steps can come after merge: {late}")
    by_key = {s["key"]: s for s in stages}
    if late_chk := [k for k in split_merge(keys)[1] if str(by_key[k].get("done") or "").startswith("check=")]:
        raise ValueError(f"CI check stages can't come after merge: {late_chk}")
    if "mr_open" in keys:
        early = [
            k for k in keys[:keys.index("mr_open")]
            if k not in BUILTIN and str(by_key[k].get("done") or "").startswith(("label=", "check="))
        ]
        if early:
            raise ValueError(f"only sign-off stages can come before mr_open: {early}")


def lifecycle_md(repo: Any, doc: dict[str, Any]) -> str:
    """Serialize a lifecycle doc back to markdown. Raises ValueError on invalid metadata."""
    stages = doc["stages"]
    _validate_stages(stages)
    out = [f"# {repo} lifecycle", ""] + ([doc["intro"].strip(), ""] if doc.get("intro", "").strip() else [])
    opts = doc.get("options") or {}
    if opts:
        out += [format_options(opts), ""]
    out += [format_stage(i, s) for i, s in enumerate(stages, 1)]
    for key, heading in (("rules", "## Rules"), ("checklist", "## Checklist"), ("local_checks", "## Local Checks")):
        body = (doc.get(key) or "").strip()
        if body:
            out += ["", heading, "", body]
    return "\n".join(out) + "\n"


def split_merge(steps: list[str]) -> tuple[list[str], list[str]]:
    """(up to and including `merge`, after it). Steps after `merge` run once the MR has merged."""
    i = steps.index("merge") + 1 if "merge" in steps else len(steps)
    return steps[:i], steps[i:]


def opt_val(opts: Any, key: str, default: str = "") -> str:
    """Read an option value from lifecycle_opts() (tolerating mocked set objects in tests)."""
    return opts.get(key, default) if isinstance(opts, dict) else default


def flag_on(opts: Any, key: str) -> bool:
    """Whether a flag is set: bare (`solo`) or with a value that isn't a no (`solo=false` leaves it off)."""
    return key in opts and opt_val(opts, key).strip().lower() not in ("false", "no", "off", "0")


def repo_bot(opts: Any, *, default_bot: str | None) -> str | None:
    if "review_bot" in opts:
        val = opt_val(opts, "review_bot").strip()
        return None if not val or val.lower() == "none" else val
    return default_bot


MERGE_METHODS = ("merge", "squash", "rebase")


def repo_merge_method(opts: Any, *, default_method: str) -> str:
    val = opt_val(opts, "merge_method").strip().lower()
    default = default_method.strip().lower()
    return val if val in MERGE_METHODS else default if default in MERGE_METHODS else default_method


def mr_merge_method(how: str, mr: dict[str, Any]) -> str:
    """`how`, or GitHub's default for you there when the repository doesn't allow `how`. A typo stays, so its merge fails
    instead of using a method nobody chose. Empty string when repo and branch rules leave no allowed method."""
    if mr.get("_merge_methods_blocked"):
        return ""
    allowed = mr.get("_merge_methods") or [how]
    return how if how in allowed or how not in MERGE_METHODS else str(allowed[0])


def _parse_pr_rule(params: Any) -> tuple[int, set[str] | None, bool]:
    """Parse a GitHub `pull_request` ruleset's parameters -> `(approvals, allowed_methods_or_None, valid)`."""
    if not isinstance(params, dict):
        return 0, None, False
    if "required_approving_review_count" in params:
        cnt = params["required_approving_review_count"]
        if type(cnt) is not int or cnt < 0:
            return 0, None, False
        approvals = cnt
    else:
        approvals = 0
    if "allowed_merge_methods" not in params:
        return approvals, None, True
    raw = params["allowed_merge_methods"]
    if not isinstance(raw, list) or not all(isinstance(m, str) for m in raw):
        return approvals, None, False
    return approvals, {m.strip().lower() for m in raw if m.strip().lower() in MERGE_METHODS}, True


def gh_rules_policy(rules: list[Any]) -> dict[str, Any]:
    """Summarize GitHub branch rulesets into approvals, linear-history, merge-method restriction, and validity."""
    approvals, linear, valid = 0, False, True
    restricted: set[str] | None = None
    for r in rules:
        rtype = r.get("type") if isinstance(r, dict) else None
        if not isinstance(rtype, str) or not rtype.strip():
            valid = False
        elif rtype == "required_linear_history":
            linear = True
        elif rtype == "pull_request":
            n, got, ok = _parse_pr_rule(r.get("parameters"))
            approvals, valid = max(approvals, n), valid and ok
            if got is not None:
                restricted = got if restricted is None else (restricted & got)
    methods = None if restricted is None else [m for m in MERGE_METHODS if m in restricted]
    return {"approvals": approvals, "linear": linear, "methods": methods, "valid": valid}


def repo_auto_stack(opts: Any, *, config: dict[str, Any]) -> bool:
    if "auto_stack" in opts:
        return flag_on(opts, "auto_stack")
    return config.get("auto_stack") is True


def repo_auto_opt(opts: Any, key: str, *, config: dict[str, Any]) -> bool:
    for k in (key, "automerge"):
        if k in opts:
            return flag_on(opts, k)
    return config.get(key) is True


def repo_human_approval(opts: Any, *, require_human_approval: bool) -> bool:
    ha = opt_val(opts, "human_approval").strip().lower()
    if ha in ("true", "false"):
        return ha == "true"
    return bool(require_human_approval) and not flag_on(opts, "no_human_approval")


def read_head(path: Path, limit: int = 8192) -> str:
    try:
        with path.open("r", errors="ignore") as fh:
            return fh.read(limit)
    except OSError:
        return ""


def _mac_dir_marker(dirs: list[str], files: list[str]) -> str | None:
    for d in dirs:
        if d.endswith((".xcodeproj", ".xcworkspace")):
            return "Xcode project"
        if d.endswith("UITests"):
            return "GUI tests"
    for f in files:
        if f.endswith(".xctestplan"):
            return "Xcode test plan"
        if f in ("Podfile", "project.yml", "Project.swift"):
            return "Xcode project"
        if (f.startswith("test_uitest") and f.endswith(".py")) or f in ("uitest.py", "vm_test.sh"):
            return "GUI tests"
    return None


def scan_mac_tree(root: Path) -> str | None:
    """Walk up to 2 levels under `root` for Xcode / macOS GUI test markers."""
    for dirpath, dirs, files in os.walk(root):
        rel = Path(dirpath).relative_to(root)
        depth = 0 if str(rel) == "." else len(rel.parts)
        if hit := _mac_dir_marker(dirs, files):
            return hit
        if depth >= 2:
            dirs[:] = []
        else:
            dirs[:] = [d for d in dirs if d not in _MAC_SKIP_DIRS and not d.startswith(".")]
    return None


def _read_repo_cfg(root: Path) -> dict[str, Any]:
    """The repo's own config files in root, newer over legacy (greenlight passes _gl/repo_config.py's read_repo instead)."""
    out: dict[str, Any] = {}
    for rel in REPO_CFG_FILES:
        f = root / rel
        try:
            if f.is_file() and not f.is_symlink() and f.stat().st_size <= 16384:
                raw = json.loads(f.read_text())
                out.update(raw if isinstance(raw, dict) else {})
        except (OSError, ValueError, RecursionError):
            continue
    return out


def _mac_config_reason(root: Path, read_cfg: Any = None) -> str | None:
    cfg_data = (read_cfg or _read_repo_cfg)(root) or {}  # the repo's own files only: your global ios section isn't a marker
    if isinstance(cfg_data.get("ios"), dict):
        return "iOS app"
    if isinstance(cfg_data.get("macos"), dict):
        return "macOS app"
    return None


def _mac_swift_imports_reason(root: Path) -> str | None:
    checked = 0
    for sub in ("app/Sources", "Sources", "macos", "macOS", "ios", "iOS", "."):
        d = root / sub
        if not d.is_dir():
            continue
        for sf in sorted(d.glob("*.swift")):
            if _MAC_SWIFT_IMPORTS.search(read_head(sf, 4096)):
                return "macOS/iOS app"
            checked += 1
            if checked >= 12:
                return None
    return None


def scan_mac_sources(root: Path, read_cfg: Any = None) -> str | None:
    """Check Package.swift, app build scripts, the repo config's ios/macos sections, and Apple UI Swift imports."""
    if hit := _mac_config_reason(root, read_cfg):
        return hit
    pkg = root / "Package.swift"
    if pkg.is_file() and _MAC_PKG_RE.search(read_head(pkg)):
        return "Apple Swift package"
    for rel in ("app/build.sh", "Makefile"):
        if (p := root / rel).is_file() and _MAC_BUILD_RE.search(read_head(p)):
            return "macOS app build"
    return _mac_swift_imports_reason(root)


def needs_mac_reason(
    path: Any,
    *,
    cache: dict[str, tuple[float, str | None]] | None = None,
    scan_tree_fn: Any = scan_mac_tree,
    scan_sources_fn: Any = scan_mac_sources,
) -> str | None:
    """Why a repo checkout needs the Mac (Xcode, macOS/iOS app, GUI tests), or None."""
    if not path:
        return None
    key = str(path)
    now = time.monotonic()
    if cache is not None and (hit := cache.get(key)) and now - hit[0] < _MAC_REASON_TTL:
        return hit[1]
    try:
        root = Path(path)
        if not root.is_dir():
            return None
        reason = scan_tree_fn(root) or scan_sources_fn(root)
    except OSError:
        return None
    if cache is not None:
        cache[key] = (now, reason)
    return reason


def repo_host_mode(opts: Any) -> str:
    """Per-repo host preference (`server` default, `mac`, or `auto`) from its lifecycle `Options:` line."""
    val = opt_val(opts, "host").strip().lower()
    return val if val in HOST_MODES else "server"


def resolve_repo_host(
    mode: str,
    path: Any = None,
    *,
    check_mac: bool = True,
    needs_mac_reason_fn: Any = needs_mac_reason,
) -> dict[str, Any]:
    """Resolved host preference: {mode, target ('server'|'mac'), needs_mac, reason}."""
    reason = needs_mac_reason_fn(path) if (path and (check_mac or mode == "auto")) else None
    mac = bool(reason)
    target = "mac" if (mode == "mac" or (mode == "auto" and mac)) else "server"
    return {"mode": mode, "target": target, "needs_mac": mac, "reason": reason or ""}
