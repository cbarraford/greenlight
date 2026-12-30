"""Settings backend handlers for Greenlight (extracted from dash.py).

Handles repo host preferences, prompt templates/agent picks, Auto-run gates,
repository lifecycles, Chief standing instructions / always-allow rules, and memory notes.
"""
import json
import re
from pathlib import Path
from typing import Any

import greenlight
import prompt_store
from _gl import state_io

_REPO_KEY_RE = re.compile(r"[\w.-]+(?:/[\w.-]+)*")
_NOTE_RE = re.compile(r"[\w-]{1,100}")


def _repo_key(arg: str) -> str | None:
    """Validate a repo or org/repo key and return its safe filename stem, or None."""
    if not arg or len(arg) > 100 or not _REPO_KEY_RE.fullmatch(arg):
        return None
    parts = arg.split("/")
    if any(p.startswith(".") for p in parts):
        return None
    return "__".join(parts)


def _handle_host(op: str, arg: str, stdin: str, *, lifecycle_key_fn, set_repo_host_fn, find_repo_path_fn) -> dict[str, Any]:
    if not lifecycle_key_fn(arg):
        return {"error": "bad repo"}
    if op == "host-set":
        return set_repo_host_fn(arg, stdin.strip().lower())
    return {"repo": arg, **greenlight.resolve_repo_host(arg, path=find_repo_path_fn(arg))}


def _handle_prompt(op: str, arg: str, stdin: str, *, lifecycle_key_fn=_repo_key) -> dict[str, Any]:
    repo, sep, kind = arg.rpartition("/")
    stem = lifecycle_key_fn(repo) if sep else None
    if kind not in prompt_store.KINDS or not stem:
        return {"error": "bad repo or kind"}
    f = prompt_store.own_prompt(stem, kind)
    if op == "prompt-agent-set":
        if err := prompt_store._set_prompt_agent(stem, kind, stdin):
            return {"error": err}
    elif op == "prompt-set" and stdin.strip():
        state_io.atomic_write_text(f, stdin.strip() + "\n")
    elif op == "prompt-set":
        f.unlink(missing_ok=True)
    elif op != "prompt-get":
        return {"error": f"no op {op}"}
    own = f.exists()
    c = prompt_store.prompt_agents(stem).get(kind)
    c = c if isinstance(c, dict) else {}
    fb_keys = prompt_store._repo_lookup_keys(repo)[1:]
    fb_prompt = next(((k, pf) for k in fb_keys if (pf := prompt_store.own_prompt(k, kind)).exists()), None) if not own else None
    fb_agent = (
        next(
            ((k, entry) for k in fb_keys if isinstance(entry := prompt_store.prompt_agents(k).get(kind), dict) and prompt_store.pick_of(entry)),
            None,
        )
        if not prompt_store.pick_of(c)
        else None
    )
    out: dict[str, Any] = {
        "kind": kind,
        "text": f.read_text() if own else "",
        "default": greenlight.repo_prompt(repo, kind) or (prompt_store.PROMPTS / f"{kind}.md").read_text().strip(),
        "own": own,
        "vars": prompt_store.COMMON + prompt_store.KINDS[kind],
        "model": str(c.get("model") or ""),
        "effort": str(c.get("effort") or ""),
    }
    if fb_prompt:
        out["inherited_from"] = fb_prompt[0]
        out["inherited_text"] = fb_prompt[1].read_text()
    if fb_agent:
        out["inherited_agent_from"] = fb_agent[0]
        out["inherited_model"] = str(fb_agent[1].get("model") or "")
        out["inherited_effort"] = str(fb_agent[1].get("effort") or "")
    return out


def _handle_autorun(op: str, arg: str, stdin: str, *, lifecycle_key_fn=_repo_key) -> dict[str, Any]:
    if not lifecycle_key_fn(arg):
        return {"error": "bad repo"}
    if op == "autorun-set":
        on = json.loads(stdin or "{}")
        with state_io.file_lock(greenlight.STATE / "autorun.lock"):
            a = prompt_store.autorun()
            a[arg] = {
                k: g
                for k, g in on.items()
                if k in prompt_store.AUTO
                and isinstance(g, int)
                and not isinstance(g, bool)
                and 0 <= g < max(1, len(prompt_store.AUTO[k][1]))
            }
            state_io.atomic_write_text(greenlight.STATE / "autorun.json", json.dumps(a, indent=1))
    else:
        a = prompt_store.autorun()
    return {
        "on": prompt_store.autorun_for(a, arg),
        "kinds": [{"kind": k, "when": w, "gates": [g for g, _ in gs]} for k, (w, gs) in prompt_store.AUTO.items()],
    }


def _lifecycle_set_md(arg: str, data: dict[str, Any]) -> str:
    """lifecycle-set's file text. The app never sends the local gates (nor does an older one the checklist): kept as saved,
    never cleared by it. loaded: the parts the page showed as their base's (tracks_base) as it loaded them, and that base's
    kind (src: tracks_src). One sent back unchanged that is the same kind of base's here too is as unsent, so a base change
    since the page loaded (or one it couldn't see: git failed, a host with this fix on another skill version) doesn't freeze
    it as yours. Any other part is written as sent: a mirrored save still repairs a host whose copy drifted, a playbook the
    page showed is never swapped for the lifecycle standing in while it awaits re-approval, and a save that re-stamps the
    copy (restamps) never lands your file's older text under the new stamp."""
    loaded = data.pop("loaded", None)
    loaded = loaded if isinstance(loaded, dict) else {}
    unsent, kept = [k for k in ("checklist", "local_checks") if k not in data], []
    if loaded and (cur := greenlight.lifecycle_doc(arg))["tracks_src"] == loaded.get("src") and not cur.get("restamps"):
        kept = [k for k in cur["tracks_base"] if k in data and k in loaded and data[k] == loaded[k]]
    try:
        return greenlight.stamped_lifecycle_md(arg, data, unsent=unsent + kept)
    except ValueError:
        rest = [k for k in kept if k not in greenlight.REFUSABLE]
        if rest == kept:
            raise
        return greenlight.stamped_lifecycle_md(arg, data, unsent=unsent + rest)  # the base's steps can't be saved: as sent


def _handle_lifecycle(op: str, arg: str, stdin: str, *, lifecycle_key_fn, find_repo_path_fn) -> dict[str, Any]:
    stem = lifecycle_key_fn(arg)
    if not stem:
        return {"error": "bad repo"}
    f = greenlight.STATE / "lifecycles" / f"{stem}.md"
    if op == "lifecycle-set":
        data = json.loads(stdin)
        if "local_checks" in data:
            import local_gates  # noqa: PLC0415

            _, invalid = local_gates.parse(data["local_checks"])
            if invalid and data["local_checks"] != greenlight.lifecycle_doc(arg)["local_checks"]:
                return {"error": f"invalid Local Checks declaration: {local_gates.sanitize(invalid[0])}"}
        state_io.atomic_write_text(f, _lifecycle_set_md(arg, data))
    elif op == "lifecycle-reset":
        f.unlink(missing_ok=True)
    elif op != "lifecycle-get":
        return {"error": f"no op {op}"}
    doc = greenlight.lifecycle_doc(arg)
    return {
        **doc,
        "builtins": greenlight.BUILTIN,
        "host_info": greenlight.resolve_repo_host(arg, path=find_repo_path_fn(arg)),
    }


_CFG_KEY_RE = re.compile(r"[\w-]{1,64}(?:\.[\w-]{1,64}){0,3}")


def _choose_override_stem(key: str, reset: bool, proj: str, main: str | None) -> tuple[str, tuple[str, ...]]:
    """Pick (target_stem, fallback_stems) for repo-config-set: hooks and ambiguous paths go to by-host/<host_stem>,
    regular keys go to <org>__<repo> (unless by-host/ already defines that key); reset searches all layers top-down, for
    a hook only the ones it's read from (another repository's hook may be in the rest)."""
    from _gl import repo_config  # noqa: PLC0415

    all_stems = repo_config.hook_stems(main) if reset and key in repo_config.HOOKS else repo_config.stems(proj, main=main)
    if not all_stems:
        raise ValueError(f"{proj or 'repo'}: cannot resolve an unambiguous override file without a local git remote")
    if reset:
        return all_stems[0], tuple(all_stems[1:])
    host_ref = all_stems[0] if all_stems[0].startswith(f"{repo_config.HOST_DIR}/") else ""
    if key in repo_config.HOOKS:
        if not host_ref:
            raise ValueError(f"{key}: a setup/teardown override requires a git remote")
        return host_ref, ()
    if host_ref:
        hf = repo_config.override_path(host_ref)
        if hf.is_file():
            hobj, _ = repo_config.read_file(hf)
            if isinstance(hobj, dict) and repo_config.has_key(hobj, key):
                return host_ref, ()
    if q := repo_config.unambiguous_qualified_stem(proj):
        return q, ()
    return (host_ref or all_stems[0]), ()


def _handle_repo_config(op: str, arg: str, stdin: str, *, lifecycle_key_fn, find_repo_path_fn) -> dict[str, Any]:
    """Settings › Repositories › Config: each key of the repo's checked-in .greenlight/config.json (and .greenlight.json),
    its effective value and where it came from; repo-config-set overrides one key for you, or resets it
    ({"key", "value"} or {"key", "reset": true} on stdin), in $GREENLIGHT_HOME/repos/<org>__<repo>.json
    (and $GREENLIGHT_HOME/repos/by-host/<host>__<org>__<repo>.json for hooks/host-specific overrides). Replies carry this
    checkout's "identity"; repo-config-mirror is the same edit copied from a server, refused unless its "identity" matches."""
    import trust  # noqa: PLC0415
    from _gl import repo_config  # noqa: PLC0415

    if not lifecycle_key_fn(arg):
        return {"error": "bad repo"}
    try:
        main = find_repo_path_fn(arg)
    except ValueError as e:
        return {"error": str(e)[:300]}
    proj = repo_config.canonical_project(main, None if "/" in arg else arg) or arg  # the checkout's own spelling of org/repo
    warn: list[str] = []
    identity = repo_config.mirror_identity(main)
    if op in ("repo-config-set", "repo-config-mirror"):
        try:
            req = json.loads(stdin or "{}")
        except ValueError:
            req = None
        if not isinstance(req, dict) or not isinstance(req.get("key"), str) or not _CFG_KEY_RE.fullmatch(req["key"]):
            return {"error": "send {\"key\": \"section.name\", \"value\": …} or {\"key\": …, \"reset\": true}"}
        if op == "repo-config-mirror" and (not identity or req.get("identity") != identity):
            return {"error": "Cannot verify that this Mac has the same repository. No local changes made."}
        reset = req.get("reset") is True
        try:
            stem, fb_stems = _choose_override_stem(req["key"], reset, proj, main)
            _, warn = repo_config.set_override(stem, req["key"], req.get("value"), reset=reset, fallback_stems=fb_stems)
        except ValueError as e:
            return {"error": str(e)[:300]}
    elif op != "repo-config-get":
        return {"error": f"no op {op}"}
    snap, ok = trust.trusted(main) if main else (None, False)
    try:
        doc = greenlight.lifecycle_doc(proj or arg)
    except (OSError, ValueError):
        doc = {"options": {}, "source": ""}
    prompt_keys = prompt_store._repo_lookup_keys(arg, proj)
    own_prompts = {
        k: txt
        for k in prompt_store.KINDS
        if (txt := next(
            (t for pk in prompt_keys if (pf := prompt_store.own_prompt(pk, k)).is_file() and (t := pf.read_text().strip())),
            "",
        ))
    }
    prefix = f"{trust.PROMPTS}/"
    repo_prompt_files = {
        rel[len(prefix):-3]: text.strip()
        for rel, text in ((snap or {}).get("files") or {}).items()
        if rel.startswith(prefix) and rel.endswith(".md") and text.strip()
    }
    ar = prompt_store.autorun()
    main_name = Path(main).name if main and "/" in arg else ""
    ar_keys = list(dict.fromkeys([
        *(k for k in prompt_keys if "/" in k),
        *(prompt_store._repo_lookup_keys(main_name) if main_name else ()),
        *(k for k in prompt_keys if "/" not in k),
    ]))
    ar_own = next((ar[k] for k in ar_keys if k in ar), None)
    out = repo_config.explain(
        main, proj, trusted=ok, opts=doc.get("options") or {}, opts_yours=doc.get("source") == "yours",
        opts_whole=greenlight.own_options(doc),
        prompt_kinds=(*prompt_store.KINDS, "dispatch"), autorun=ar_own,
        own_prompts=own_prompts, repo_prompt_files=repo_prompt_files,
    )
    return {"repo": arg, "path": main or "", "identity": identity, **out, **({"set_warnings": warn} if warn else {})}


def _handle_instructions(op: str, stdin: str) -> dict[str, Any]:
    f = greenlight.STATE / "instructions.md"
    if op == "instructions-set":
        if stdin.strip():
            state_io.atomic_write_text(f, stdin.strip() + "\n")
        else:
            f.unlink(missing_ok=True)
    return {"text": f.read_text() if f.exists() else ""}


def _handle_memory(op: str, arg: str, stdin: str, memory_dir: Path) -> dict[str, Any]:
    index = memory_dir / "MEMORY.md"
    if op != "memory-list":
        if not _NOTE_RE.fullmatch(arg) or arg.casefold() == "memory":
            return {"error": "bad note name"}
        f, link = memory_dir / f"{arg}.md", f"]({arg}.md)"
        with state_io.file_lock(greenlight.STATE / "memory.lock"):
            lines = index.read_text().splitlines() if index.exists() else []
            keep = [ln for ln in lines if link not in ln]
            if op == "memory-set":
                state_io.atomic_write_text(f, stdin.rstrip() + "\n")
                desc = re.search(r"^description:\s*(.+)$", stdin, re.M)
                keep.append(f"- [{arg}]({arg}.md) — {desc[1].strip() if desc else arg}")
            elif op == "memory-delete":
                f.unlink(missing_ok=True)
            else:
                return {"error": f"no op {op}"}
            if memory_dir.exists():
                state_io.atomic_write_text(index, "\n".join(keep) + "\n")
    return {"notes": [{"name": f.stem, "text": f.read_text()} for f in sorted(memory_dir.glob("*.md")) if f.name.casefold() != "memory.md"]}


def settings(
    op: str,
    arg: str,
    stdin: str,
    *,
    repo_hosts_fn,
    remove_repo_fn,
    import_op_fn,
    lifecycle_key_fn,
    set_repo_host_fn,
    find_repo_path_fn,
    memory_dir: Path,
) -> dict[str, Any]:
    """Dispatch Settings operations (repo hosts, prompts, autorun, lifecycles, instructions, memory)."""
    if op == "repo-hosts":
        return {"hosts": repo_hosts_fn()}
    if op == "repo-remove":
        return remove_repo_fn(arg, stdin)
    if op.startswith("import-"):
        return import_op_fn(op.removeprefix("import-"), stdin)
    if op in ("host-get", "host-set"):
        return _handle_host(op, arg, stdin, lifecycle_key_fn=lifecycle_key_fn, set_repo_host_fn=set_repo_host_fn, find_repo_path_fn=find_repo_path_fn)
    if op.startswith("prompt-"):
        return _handle_prompt(op, arg, stdin, lifecycle_key_fn=lifecycle_key_fn)
    if op in ("autorun-get", "autorun-set"):
        return _handle_autorun(op, arg, stdin, lifecycle_key_fn=lifecycle_key_fn)
    if op.startswith("lifecycle-"):
        return _handle_lifecycle(op, arg, stdin, lifecycle_key_fn=lifecycle_key_fn, find_repo_path_fn=find_repo_path_fn)
    if op in ("repo-config-get", "repo-config-set", "repo-config-mirror"):
        return _handle_repo_config(op, arg, stdin, lifecycle_key_fn=lifecycle_key_fn, find_repo_path_fn=find_repo_path_fn)
    if op in ("chat-allow-list", "chat-allow-rm"):
        import chief_perms  # noqa: PLC0415
        if op == "chat-allow-rm":
            chief_perms.remove_always(arg)
        return {"rules": chief_perms.load_always()}
    if op in ("instructions-get", "instructions-set"):
        return _handle_instructions(op, stdin)
    if op.startswith("memory-"):
        return _handle_memory(op, arg, stdin, memory_dir)
    return {"error": f"no task op {op}"}
