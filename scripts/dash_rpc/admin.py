"""Settings, repo lifecycle, steward, fullsend, usage-reset, and stats RPCs."""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import phone_origin
from dash_rpc.source import DashDataSource, resolve

MEMORY = Path(__file__).resolve().parents[2] / "memory"
STATS_WINDOWS = {"7d": 7, "30d": 30}


def oops(a: list[str], e: BaseException) -> None:
    """A dash op's caught failure, for diag: the op, the exception type and class, never the message."""
    import diag  # noqa: PLC0415

    diag.event("dash_error", op=a[0], sub=a[1] if a[0] in ("task", "tree", "steward") else None, **diag.failure(e))


def usage_reset(provider: str, sub_id: str = "default", raw_body: str = "") -> dict[str, Any]:
    """Execute a provider-supported on-demand usage reset for one confirmed subscription (issue 701)."""
    import usage  # noqa: PLC0415

    opts: dict[str, Any] = {}
    if raw_body and raw_body.strip():
        try:
            parsed = json.loads(raw_body)
            if isinstance(parsed, dict):
                opts = parsed
        except ValueError:
            pass
    return usage.reset_subscription(
        provider,
        sub_id=sub_id,
        credit_id=opts.get("credit_id") if isinstance(opts.get("credit_id"), str) else None,
        idempotency_key=opts.get("idempotency_key") if isinstance(opts.get("idempotency_key"), str) else None,
    )


def repos() -> list[dict[str, Any]]:
    """Orca repos with a GitHub/GitLab remote, one in config.json `forges` included: where an MR can live."""
    import greenlight  # noqa: PLC0415

    out = []
    for r in greenlight.orca("repo", "list")["repos"]:
        key = (r.get("gitRemoteIdentity") or {}).get("canonicalKey") or ""
        host, _, path = key.partition("/")
        if path and (forge := greenlight.forge_for_host(host)):
            out.append({"id": r["id"], "name": r["displayName"], "host": forge, "path": path})
    return out


def preflight(goal: str, context: Any, o: dict[str, Any]) -> dict[str, Any]:
    """``lifestage.preflight`` on a New workspace payload: its ``answers`` and ``force``."""
    import lifestage  # noqa: PLC0415

    answers = o.get("answers") if isinstance(o.get("answers"), dict) else None
    return lifestage.preflight(goal, context, answers, o.get("force") is True)


def paused(gate: dict[str, Any]) -> dict[str, Any]:
    """The reply for a goal preflight wants to ask about first."""
    return {"paused": True, **{k: gate.get(k) for k in ("questions", "p_ambiguous", "clarity", "provider", "why")}}


def _ade_name() -> str:
    import ade  # noqa: PLC0415

    try:
        return ade.name()
    except RuntimeError:
        return "orca"


def task(op: str, arg: str, stdin: str, *, source: DashDataSource | None = None) -> dict[str, Any]:
    if op == "repos":
        import ade_basement  # noqa: PLC0415

        repos_fn = resolve("repos", repos, source=source)
        rows = [
            {k: r[k] for k in ("name", "host", "path")}
            | ({"checkout": r["id"]} if str(r.get("id") or "").startswith("/") else {})
            for r in repos_fn()
        ]
        return {"repos": rows, "registered": ade_basement.saved(), "ade": _ade_name()}
    return settings(op, arg, stdin, source=source)


def _lifecycle_key(arg: str) -> str | None:
    """Validate a lifecycle repo or org/repo arg and return its safe filename stem, or None."""
    if not arg or len(arg) > 100 or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*", arg):
        return None
    parts = arg.split("/")
    if any(p.startswith(".") for p in parts):
        return None
    return "__".join(parts)


def _repo_main_paths(tree_rows: list[dict[str, Any]] | None = None) -> dict[str, str]:
    """``{repo_name: main_checkout_path}`` from live worktree rows (or Orca repo list when omitted)."""
    import greenlight  # noqa: PLC0415

    paths: dict[str, str] = {}
    if tree_rows is not None:
        for w in tree_rows:
            if w.get("main") and (repo := w.get("project")) and (p := w.get("path")):
                paths.setdefault(repo, p)
                paths.setdefault(repo.rsplit("/", 1)[-1], p)
        return paths
    try:
        for r in greenlight.orca("repo", "list").get("repos") or []:
            p = r.get("path") or ""
            if not p:
                continue
            if name := r.get("displayName"):
                paths.setdefault(name, p)
            key = (r.get("gitRemoteIdentity") or {}).get("canonicalKey") or ""
            _, _, slug = key.partition("/")
            if slug:
                paths.setdefault(slug, p)
                paths.setdefault(slug.rsplit("/", 1)[-1], p)
    except Exception:
        pass
    return paths


def _find_repo_path(repo: str, *, source: DashDataSource | None = None) -> str | None:
    paths = resolve("_repo_main_paths", _repo_main_paths, source=source)()
    return paths.get(repo) or paths.get(str(repo or "").rsplit("/", 1)[-1])


def _config_checkout(repo: str) -> str:
    """The main checkout Settings › Repositories › Config acts on for repo. Overrides can hold commands (setup, teardown),
    so this never guesses as _find_repo_path does: org/repo must be the checkout's own full project, a bare name the one
    the app lists it by, and either must mean one repository on this host. Else ValueError, saying why."""
    import greenlight  # noqa: PLC0415
    from _gl import repo_config  # noqa: PLC0415

    want, no = repo.strip("/"), "so its config can't be shown or changed"
    try:
        rows = [(r.get("displayName"), r["path"]) for r in greenlight.orca("repo", "list").get("repos") or [] if r.get("path")]
    except Exception as e:
        raise ValueError(f"{repo}: could not list this host's repositories, {no}") from e
    if "/" in want:
        remotes = [(p, forge, proj) for _, p in rows for forge, proj in [repo_config.remote_of(p)] if forge and proj]
        exact = {forge for _, forge, proj in remotes if proj == want}  # these forges have it spelled so: no other case
        hits = [p for p, forge, proj in remotes if (proj == want if forge in exact else
                forge.partition(":")[0] in repo_config.CASELESS_HOSTS and proj.lower() == want.lower())]
    else:
        hits = [p for n, p in rows if n == want]
    if not hits:
        raise ValueError(f"{repo}: no checkout of it on this host, {no}. Clone it there first.")
    if len(names := sorted({repo_config.checkout_identity(p) for p in hits})) > 1:
        raise ValueError(f"{repo} means {len(names)} repositories on this host, {no}: {', '.join(names)}")
    host, proj = repo_config.remote_of(hits[0])
    if not (host and "/" in proj) and ("/" in proj or "__" in want):  # its override would be the file org/repo's own has
        raise ValueError(f"{repo}: its remote names no org/repo on a forge, and its override could be another repository's, {no}")
    return hits[0]


def _bundled_lifecycle_opts(project: str) -> dict[str, str]:
    import greenlight  # noqa: PLC0415

    parts = [p for p in str(project or "").strip("/").split("/") if p]
    names = ([f"{'__'.join(parts)}.md"] if len(parts) > 1 else []) + ([f"{parts[-1]}.md"] if parts else [])
    f = next((greenlight.ROOT / "lifecycles" / n for n in names if (greenlight.ROOT / "lifecycles" / n).exists()), None)
    if not f:
        return {}
    m = re.search(r"^Options:(.*)$", f.read_text().partition("\n## Rules")[0], re.M)
    return dict(re.findall(r"`(\w+)=?([^`]*)`", m[1])) if m else {}


def repo_hosts(tree_rows: list[dict[str, Any]] | None = None, *, source: DashDataSource | None = None) -> dict[str, Any]:
    """``{repo: resolve_repo_host(...)}`` for every known repo and saved lifecycle."""
    import greenlight  # noqa: PLC0415

    paths = resolve("_repo_main_paths", _repo_main_paths, source=source)(tree_rows)
    names = set(paths)
    for d in (greenlight.STATE / "lifecycles", greenlight.ROOT / "lifecycles"):
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.md")):
            if f.name == "default.md" or (d == greenlight.ROOT / "lifecycles" and f.name in ("ios.md", "macos.md", "web.md")):
                continue
            names.add(f.stem.replace("__", "/"))
    out = {
        n: greenlight.resolve_repo_host(n, path=paths.get(n) or paths.get(n.rsplit("/", 1)[-1]))
        for n in sorted(names)
        if n
    }
    for n, info in sorted(out.items()):
        if "/" in n and info["mode"] != "server":
            base = n.rsplit("/", 1)[-1]
            if base in out and out[base]["mode"] == "server":
                out[base] = info
    return out


def _set_repo_host(arg: str, mode: str, *, source: DashDataSource | None = None) -> dict[str, Any]:
    import greenlight  # noqa: PLC0415
    from prompt_store import _atomic_write  # noqa: PLC0415

    stem = _lifecycle_key(arg)
    if not stem:
        return {"error": "bad repo"}
    if mode not in greenlight.HOST_MODES:
        return {"error": f"bad host {mode!r}: expected server, mac, or auto"}
    doc = greenlight.lifecycle_doc(arg)
    opts = dict(doc.get("options") or {})
    base_has_host = "host" in _bundled_lifecycle_opts(arg) or "host" in (doc.get("config_lifecycle") or {})
    if mode == "server" and not base_has_host:
        opts.pop("host", None)
    else:
        opts["host"] = mode
    md = greenlight.stamped_lifecycle_md(arg, {"options": opts}, unsent=[k for k in greenlight.BASE_PARTS if k != "options"])
    f = greenlight.STATE / "lifecycles" / f"{stem}.md"
    _atomic_write(f, md)
    updated = greenlight.lifecycle_doc(arg)
    return {
        "repo": arg,
        **greenlight.resolve_repo_host(arg, path=_find_repo_path(arg, source=source)),
        "options": updated["options"],
        "source": updated["source"],
    }


def import_op(verb: str, stdin: str) -> dict[str, Any]:
    """``detect | preview | apply``, for the app's Settings → Import."""
    import importers  # noqa: PLC0415

    if verb == "detect":
        return {"sources": importers.detect(), "native": True, "repos": len(importers.ade_basement.saved())}
    if verb not in ("preview", "apply"):
        return {"error": f"no op import-{verb}"}
    try:
        o = json.loads(stdin or "{}")
    except ValueError:
        return {"error": "bad request"}
    if not isinstance(o, dict):
        return {"error": "bad request"}
    picked, paths = o.get("from") or [], o.get("paths") or []
    if not isinstance(picked, list) or not isinstance(paths, list) or any(s not in importers.SOURCES for s in picked):
        return {"error": "bad source"}
    if any(not isinstance(p, str) or not (p.startswith(("/", "~/")) or p == "~") or ".." in p.split("/") for p in paths):
        return {"error": "a folder is a full path (/… or ~/…)"}
    if not picked:
        return {"error": "pick a source"}
    try:
        argv = [verb, *(x for s in picked for x in ("--from", s)), *(x for p in paths for x in ("--path", p))]
        out = importers.run(argv)
    except (SystemExit, RuntimeError) as e:
        return {"error": str(e)}
    return {**out, "hints": _import_hints(out["repos"] or out["existing"])} if verb == "apply" else out


def _import_hints(repos: list[str]) -> list[str]:
    """What `greenlight.py repos add` says under a repo that needs something, for the app's note: a few, each once."""
    import greenlight  # noqa: PLC0415
    from _gl import repo_config  # noqa: PLC0415

    found: dict[str, list[str]] = {}
    for path in repos[:20]:  # ponytail: the first 20, a few git calls each; `greenlight.py repos add` checks every one
        with contextlib.suppress(OSError, RuntimeError, subprocess.SubprocessError):  # it's added already: a hint that can't be read must not say it failed
            for hint in greenlight.repo_hints(path):
                found.setdefault(hint, []).append(repo_config.repo_name(path))
    return [f"{names[0]}{f' and {len(names) - 1} more' if len(names) > 1 else ''}: {hint}" for hint, names in found.items()][:3]


def _remote_matches_remove(rpath: str, arg: str, forge_path: str | None) -> bool:
    """True when rpath belongs to the repository targeted by arg / forge_path."""
    if not rpath:
        return False
    rp = rpath.strip("/").lower()
    if forge_path and rp != forge_path.strip("/").lower():
        return False
    a = arg.strip("/").lower()
    return rp == a if "/" in a else rp.rsplit("/", 1)[-1] == a


def _purge_repo_overrides(arg: str, stems: set[str], forge_path: str | None, main: str | None) -> list[str]:
    """Delete per-repo override JSON files in $GREENLIGHT_HOME/repos/ (and by-host/) for the removed repo,
    verifying checkout identity and preserving any flat or host-qualified file still used by another registered clone."""
    import ade_basement  # noqa: PLC0415
    from _gl import repo_config  # noqa: PLC0415

    main_real = os.path.realpath(main) if main else ""
    remaining_stems: set[str] = set()
    for p in ade_basement.saved():
        if main_real and os.path.realpath(p) == main_real:
            continue
        remaining_stems.update(repo_config.stems(repo_config.canonical_project(p), main=p))
    ov_stems = set(stems) - remaining_stems
    if main:
        host, rpath = repo_config.remote_of(main)
        if _remote_matches_remove(rpath, arg, forge_path) and (hs := repo_config.host_stem(host, rpath)):
            if hs not in remaining_stems:
                ov_stems.add(hs)
    elif forge_path and (expected := repo_config.unambiguous_qualified_stem(forge_path)):
        by_host = repo_config.override_dir() / repo_config.HOST_DIR
        if by_host.is_dir():
            hits = [
                f for f in by_host.glob(f"*__{expected}.json")
                if (part := f.stem.partition("__"))[1] == "__"
                and part[0] and not part[0].endswith("_") and part[2] == expected
                and f"{repo_config.HOST_DIR}/{f.stem}" not in remaining_stems
            ]
            # a digest name (a port, an ambiguous path) doesn't say whose it is: with one left over, hits[0] may be another repo's
            unknown = any(f"{repo_config.HOST_DIR}/{f.stem}" not in remaining_stems for f in by_host.glob("*___h_*.json"))
            if len(hits) == 1 and not unknown:
                ov_stems.add(f"{repo_config.HOST_DIR}/{hits[0].stem}")
    removed = False
    for s in ov_stems:
        try:
            of = repo_config.override_path(s)
        except ValueError:
            continue
        if of.exists():
            of.unlink(missing_ok=True)
            removed = True
    return ["config"] if removed else []


def _purge_repo_config(arg: str, stem: str, forge_path: str | None, *, source: DashDataSource | None = None,
                       main: str | None = None) -> list[str]:
    """Remove Greenlight's saved per-repo config (lifecycle, prompts, autorun) for ``arg``."""
    import greenlight  # noqa: PLC0415
    from prompt_store import KINDS, _agents_file, _atomic_write, autorun  # noqa: PLC0415

    removed: list[str] = []
    same_short = bool(forge_path and forge_path.rsplit("/", 1)[-1] == arg.rsplit("/", 1)[-1])
    forge_stem = _lifecycle_key(forge_path) if same_short and forge_path else None
    for s in {s for s in (stem, forge_stem) if s}:
        lf = greenlight.STATE / "lifecycles" / f"{s}.md"
        if lf.exists():
            lf.unlink(missing_ok=True)
            if "lifecycle" not in removed:
                removed.append("lifecycle")
    short = arg.rsplit("/", 1)[-1]
    if re.fullmatch(r"[\w.-]{1,100}", short) and not short.startswith("."):
        pdir = greenlight.STATE / "prompts" / short
        if pdir.is_dir():
            for kind in KINDS:
                pf = pdir / f"{kind}.md"
                if pf.exists():
                    pf.unlink(missing_ok=True)
                    if "prompts" not in removed:
                        removed.append("prompts")
            if (af := _agents_file(short)).exists():
                af.unlink(missing_ok=True)
                if "prompts" not in removed:
                    removed.append("prompts")
            with contextlib.suppress(OSError):
                pdir.rmdir()
    a = resolve("autorun", autorun, source=source)()
    drop_keys = {arg} | ({forge_path} if same_short and forge_path else set())
    if any(k in a for k in drop_keys):
        for k in drop_keys:
            a.pop(k, None)
        _atomic_write(greenlight.STATE / "autorun.json", json.dumps(a, indent=1))
        removed.append("autorun")
    removed.extend(_purge_repo_overrides(arg, {s for s in (stem, forge_stem) if s},
                                         forge_path if same_short else None, main))
    return sorted(removed)


def _repo_still_in_ade(arg: str, forge_path: str | None, checkouts: list[str]) -> bool:
    """True when the active ADE backend still lists the repo after unregistering."""
    import greenlight  # noqa: PLC0415

    try:
        rows = greenlight.orca("repo", "list").get("repos") or []
    except Exception:
        return False
    short = arg.rsplit("/", 1)[-1]
    want_paths = set(checkouts)
    for r in rows:
        if not isinstance(r, dict):
            continue
        rpath = str(r.get("path") or r.get("id") or "")
        if want_paths and rpath in want_paths:
            return True
        key = (r.get("gitRemoteIdentity") or {}).get("canonicalKey") or ""
        _, _, fp = key.partition("/")
        if forge_path and fp == forge_path:
            return True
        if not want_paths and not forge_path and r.get("displayName") == short:
            return True
    return False


def _parse_remove_request(arg: str, stdin: str) -> str | tuple[str, str, str]:
    """Validate repo-remove inputs; return ``(stem, forge_path, checkout)`` or an error string."""
    stem = _lifecycle_key(arg)
    if not stem:
        return "bad repo"
    try:
        o = json.loads(stdin or "{}")
    except ValueError:
        return "bad request"
    if not isinstance(o, dict):
        return "bad request"
    forge_path = str(o.get("path") or "").strip()
    if forge_path and not _lifecycle_key(forge_path):
        return "bad repo path"
    checkout = str(o.get("checkout") or "").strip()
    if checkout and (not checkout.startswith(("/", "~/")) or ".." in checkout.split("/")):
        return "bad checkout path"
    return stem, forge_path, checkout


def _remove_repo(arg: str, stdin: str, *, source: DashDataSource | None = None) -> dict[str, Any]:
    """Unregister a repo from Greenlight (repos.json) and clear its saved lifecycle, prompts, and autorun config."""
    import ade_basement  # noqa: PLC0415
    import diag  # noqa: PLC0415

    parsed = _parse_remove_request(arg, stdin)
    if isinstance(parsed, str):
        return {"error": parsed}
    stem, forge_path, checkout = parsed
    try:
        match = (
            ade_basement.resolve_saved(checkout)
            if checkout
            else ade_basement.resolve_saved(arg, forge_path=forge_path or None)
        )
    except RuntimeError as e:
        return {"error": str(e)}
    if not forge_path and match:
        forge_path = ade_basement._forge_path(match)
    unregistered = []
    if match:
        ade_basement.forget(match)
        unregistered.append(match)
    purge_main = (
        match
        or (os.path.expanduser(checkout) if checkout else None)
        or resolve("_repo_main_paths", _repo_main_paths, source=source)().get(forge_path or arg)
    )
    removed_config = _purge_repo_config(arg, stem, forge_path or None, source=source, main=purge_main)
    cur_ade = _ade_name()
    checkouts = unregistered or ([checkout] if checkout else [])
    still_in_ade = _repo_still_in_ade(arg, forge_path or None, checkouts)
    note = ""
    if still_in_ade:
        note = (
            "Removed from Greenlight. Close any open Basement terminal in it for it to disappear from the sidebar."
            if cur_ade == "native"
            else f"Removed Greenlight's settings for {arg}. It is still registered in {cur_ade.title()} — "
            "hide or remove it there to stop listing its workspaces."
        )
    diag.event(
        "repo",
        op="remove",
        ade=cur_ade,
        repo_h=diag.h(arg),
        unregistered=len(unregistered),
        still_in_ade=still_in_ade,
    )
    return {
        "ok": True,
        "repo": arg,
        "unregistered": unregistered,
        "removed_config": removed_config,
        "still_in_ade": still_in_ade,
        "ade": cur_ade,
        **({"note": note} if note else {}),
    }


def settings(op: str, arg: str, stdin: str, *, source: DashDataSource | None = None) -> dict[str, Any]:
    """The app's Settings: a repo's lifecycle, host preference, standing instructions, and memory notes."""
    import dash_settings  # noqa: PLC0415

    memory_dir = resolve("MEMORY", MEMORY, source=source)
    return dash_settings.settings(
        op,
        arg,
        stdin,
        repo_hosts_fn=lambda rows=None: repo_hosts(rows, source=source),
        remove_repo_fn=lambda a, s: _remove_repo(a, s, source=source),
        import_op_fn=import_op,
        lifecycle_key_fn=_lifecycle_key,
        set_repo_host_fn=lambda a, m: _set_repo_host(a, m, source=source),
        find_repo_path_fn=_config_checkout if op.startswith("repo-config-") else lambda r: _find_repo_path(r, source=source),
        memory_dir=memory_dir,
    )


def _ping_for_card(ping_key: str, prefix: str, card_key: str) -> bool:
    """Exact card match for `@<prefix>:<card_key>:<suffix>` (no prefix collision with `card_key:sub`)."""
    return ping_key.startswith(f"@{prefix}:") and ping_key.rpartition(":")[0] == f"@{prefix}:{card_key}"


def _ping_ts(raw: Any) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    if isinstance(raw, dict):
        ts = raw.get("ts")
        if isinstance(ts, (int, float)) and not isinstance(ts, bool):
            return float(ts)
    return None


def _resolve_steward_pings(op: str, key: str, card: dict[str, Any], ping_key: str | None, started: float) -> None:
    import greenlight  # noqa: PLC0415
    import ws_state  # noqa: PLC0415

    with contextlib.suppress(Exception):
        open_pings = greenlight.pinged()
        to_close: list[str] = []
        if ping_key and ping_key in open_pings:
            to_close.append(ping_key)
        elif op == "confirm" and ping_key is None:
            last_pk = (card.get("steward_confirmed_prev") or {}).get("ping_key")
            if last_pk and last_pk in open_pings:
                to_close.append(last_pk)
            elif not last_pk and not ws_state.load(key).get("steward_drift"):
                for k in open_pings:
                    if not _ping_for_card(k, "drift", key):
                        continue
                    ts = _ping_ts(open_pings.get(k)) if isinstance(open_pings, dict) else None
                    if ts is None or ts < started:
                        to_close.append(k)
        if op == "off":
            to_close.extend(k for k in open_pings if _ping_for_card(k, "rereview", key))
        for pk in dict.fromkeys(to_close):
            greenlight.resolve(pk, f"steward {op}")


def steward_op(op: str, arg: str, *, path: str | None = None) -> dict[str, Any]:
    """Toggle steward mode, confirm head/target drift, or read per-MR activity on a workspace card."""
    import time  # noqa: PLC0415
    import ws_state  # noqa: PLC0415

    if op in ("on", "confirm") and phone_origin.here():
        return {"error": phone_origin.WHY}
    key, row = ws_state.resolve_card_key(arg, ws_path=path)
    started = time.time()
    ping_key: str | None = None
    if op in ("on", "off"):
        c, ping_key = ws_state.set_steward(key, op == "on", row=row)
    elif op == "confirm":
        c, ping_key = ws_state.confirm_drift(key)
    elif op == "log":
        c = ws_state.load(key)
    else:
        return {"error": f"unknown steward op: {op}"}
    if ping_key or op in ("off", "confirm"):
        _resolve_steward_pings(op, key, c, ping_key, started)
    resolved_path = (row or {}).get("path") or path
    return {
        "ok": True,
        "name": (row or {}).get("name") or arg,
        "card": key,
        **({"path": resolved_path} if resolved_path else {}),
        "steward": bool(c.get("steward")),
        "steward_drift": c.get("steward_drift"),
        "activity": ws_state.activity_of(c, limit=40),
    }


def _full_send_conf() -> dict[str, Any]:
    import fullsend  # noqa: PLC0415

    c = fullsend.conf()
    return {**c, "label": fullsend.label(c), **fullsend.confidence_info()}


def _max_concurrent_agents() -> int | None:
    """Configured fleet-wide live-agent cap (config.json orchestrator.max_concurrent_agents), or None."""
    import greenlight  # noqa: PLC0415
    from _gl import config_store  # noqa: PLC0415

    try:
        raw = json.loads((greenlight.STATE / "config.json").read_text())
    except (OSError, ValueError):
        return None
    orch = raw.get("orchestrator") if isinstance(raw, dict) else None
    cap = orch.get("max_concurrent_agents") if isinstance(orch, dict) else None
    return config_store.whole(cap)


def _full_send_fields(r: dict[str, Any], members: Any = None, card: dict[str, Any] | None = None) -> dict[str, Any]:
    """Show the clock only for the handoff and PR it measured."""
    import fullsend  # noqa: PLC0415

    m = fullsend.member(r.get("path"), r.get("card"), r.get("id"), fullsend._branch(r), snapshot=members)
    fields: dict[str, Any] = {"full_send": bool(m), "full_send_since": (m or {}).get("since")}
    flow = (card or {}).get("flow") or {}
    if m and flow.get("generation") == fullsend.generation(r, snapshot=members) and flow.get("iid") == (r.get("mr") or {}).get("iid"):
        fields["full_send_flow"] = {
            k: flow[k]
            for k in (
                "start", "at", "state", "seconds", "windows", "rounds", "attempts", "repeats",
                "published", "unpublished_secs", "unpublished_since",
            )
            if k in flow
        }
    return fields


def _leave_gone(arg: str) -> dict[str, Any] | None:
    """Take the workspace whose worktree was at the path `arg` out of full send, once no scan row has it. None: no member was there."""
    import fullsend  # noqa: PLC0415
    import ws_state  # noqa: PLC0415

    if ws_state._row_at(arg, ws_state._scan_rows()):
        return None
    with fullsend._lock("fullsend-toggle.lock"):
        entry = fullsend.remove_at(arg)
        if entry is None:
            return None
        key = entry.get("card") or ""
        card = ws_state.load(key) if key else {}
        mine = bool(entry.get("id")) and card.get("id") == entry["id"]  # its name may be another workspace's by now
        if mine:
            card = ws_state.record_activity(key, "Returned to the board", kind="full_send")
        return {
            "ok": True,
            "name": entry.get("name") or arg,
            "card": key,
            "full_send": False,
            "full_send_since": None,
            "steward": mine and bool(card.get("steward")),
            "activity": ws_state.activity_of(card, limit=ws_state.CAPS["activity"]) if mine else [],
        }


def fullsend_op(op: str, arg: str, *, path: str | None = None, source: DashDataSource | None = None) -> dict[str, Any]:
    """Hand a workspace to Chief (on) or give it back (off)."""
    import fullsend  # noqa: PLC0415
    import ws_state  # noqa: PLC0415

    if op == "on" and phone_origin.here():
        return {"ok": False, "error": phone_origin.WHY}
    if op == "off" and not path and ws_state.MR_REF_RE.match(arg) and (out := _leave_gone(arg)):
        return out  # a path first here too: another workspace may have the MR of that number
    try:
        key, row = ws_state.resolve_card_key(arg, ws_path=path)
    except LookupError:
        if op != "off" or (out := _leave_gone(path or arg)) is None:
            raise
        return out
    with fullsend._lock("fullsend-toggle.lock"):
        return _toggle_fullsend(op, arg, key, row or {}, source=source)


def _toggle_fullsend(op: str, arg: str, key: str, row: dict[str, Any], *, source: DashDataSource | None = None) -> dict[str, Any]:
    import ade_common  # noqa: PLC0415
    import fullsend  # noqa: PLC0415
    import ws_state  # noqa: PLC0415

    name, path = row.get("name") or arg, row.get("path") or ""
    if op == "on" and not path:
        return {"ok": False, "error": f"{arg}: no such workspace in the last scan"}
    if op == "on":
        mr_state = str((row.get("mr") or {}).get("state") or "").strip().lower()
        nxt = row.get("next") or {}
        if mr_state in ("merged", "closed") or nxt.get("step") == "done" or nxt.get("owner") == "done":
            why = f"MR is already {mr_state}" if mr_state in ("merged", "closed") else "workspace is already done"
            return {"ok": False, "error": f"{name}: {why}"}
        if not fullsend.is_member(row):
            # a row mid-rebase or whose PR lookup failed lists no PR
            if not (any(row.get(k) for k in ("goal", "mr", "rebase", "_mr_inconclusive")) or ade_common.goals().get(path)):
                return {"ok": False, "error": f"{name}: it has no goal and no PR, so there is nothing to drive to merge. "
                                              "Set its goal, then turn on Full send"}
            if why := fullsend.peer_hold(row, joining=True, refresh=True):
                return {"ok": False, "error": f"{name}: {why}"}
        entry, _ = fullsend.set_member(
            path, name, key, True, wid=row.get("id") or "", branch=fullsend._branch(row), joining=True,
        )
        if fullsend.finish_join(row, entry):
            conf = fullsend.conf()
            ws_state.record_activity(
                key,
                "Handed to Chief (full send)",
                kind="full_send",
                step=(row.get("next") or {}).get("step") or "",
                detail=f"driving it to merge with {fullsend.label(conf)}",
                model=conf["model"],
            )
            fullsend.wake(row, joined=True)
    elif op == "off":
        entry, changed = fullsend.set_member(path, name, key, False)
        if changed:
            if entry and not entry.get("prev_steward"):
                resolve("steward_op", steward_op, source=source)("off", key)
            ws_state.record_activity(key, "Returned to the board", kind="full_send", step=(row.get("next") or {}).get("step") or "")
    else:
        return {"error": f"unknown fullsend op: {op}"}
    c = ws_state.load(key)
    m = fullsend.member(path, key, row.get("id"), fullsend._branch(row))
    return {
        "ok": True,
        "name": name,
        "card": key,
        **({"path": path} if path else {}),
        "full_send": bool(m),
        "full_send_since": (m or {}).get("since"),
        "steward": bool(c.get("steward")),
        "activity": ws_state.activity_of(c, limit=ws_state.CAPS["activity"]),
    }


def _repo_names() -> dict[str, str]:
    """``{repo_h: "owner/repo"}`` for the repos this machine knows."""
    import diag  # noqa: PLC0415
    import greenlight  # noqa: PLC0415

    projects: set[str] = set()
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
        projects |= {
            r["project"]
            for r in json.loads((greenlight.STATE / "last.json").read_text())["rows"]
            if isinstance(r, dict) and isinstance(r.get("project"), str) and r["project"]
        }
    with contextlib.suppress(OSError, ValueError, TypeError):
        raw = json.loads((greenlight.STATE / "repos.json").read_text())
        for path in raw if isinstance(raw, list) else ():
            if isinstance(path, str) and path and (p := diag.repo_of(os.path.expanduser(path))):
                projects.add(p)
    with contextlib.suppress(OSError, ValueError, AttributeError):
        for a in json.loads((greenlight.STATE / "automations.json").read_text()).values():
            if isinstance(a, dict) and a.get("cwd") and (p := diag.repo_of(os.path.expanduser(a["cwd"]))):
                projects.add(p)
    with contextlib.suppress(OSError):
        import decisions  # noqa: PLC0415

        projects |= {r["repo"] for r in decisions.load() if isinstance(r.get("repo"), str) and r["repo"]}
    return {diag.h(p): p for p in projects}


def stats(window: str) -> dict[str, Any]:
    """The Stats sheet's payload: ``diag.py bench`` over the last 7 or 30 days, with repo names."""
    import bench  # noqa: PLC0415
    import diag  # noqa: PLC0415

    days = STATS_WINDOWS[window]
    with diag.span("stats", op=window):
        out = bench.compute(time.time() - days * 86400)
    names = _repo_names()
    for rows in (out["spend"]["rows"], out["steps"], out["dwell"]["by_repo"], out["hotspots"]):
        for r in rows:
            r["repo"] = names.get(r.get("repo_h")) if r.get("repo_h") else None
    return {"window": window, **out}
