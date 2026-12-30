#!/usr/bin/env python3
"""Install opt-in Greenlight relay hooks for Codex and Antigravity on this harness host.

Only Greenlight-launched sessions emit events (GREENLIGHT_SESSION is required by the relay).
The installer merges its own entries into the user's hook files; it never replaces other hooks.
Run on each local or SSH host that launches agents. Codex requires /hooks trust afterwards.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bins
import diag
from update import stable_script

MARK = "GREENLIGHT_RELAY=1 "
AGY_NAME = "greenlight-lifecycle-relay"
# Python startup can be delayed by host load; keep the synchronous hook bounded.
CODEX_TIMEOUT = 10
EVENTS = {
    "SessionStart": (None, "start"),
    "UserPromptSubmit": (None, "submit"),
    "PermissionRequest": (None, "permission"),
    "PreToolUse": ("^request_user_input$", "question"),
    "PostToolUse": ("^apply_patch$", "edit"),
    "Stop": (None, "stop"),
    "Interrupt": (None, "interrupt"),
}


def codex_path() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "hooks.json"


def agy_path() -> Path:
    return Path.home() / ".gemini" / "config" / "hooks.json"


def _hook_shell(tail: str) -> str:
    """Wrap an `agent_hook.py` invocation so a missing checkout skips silently and a saved Python falls back to `python3`."""
    script = str(stable_script("agent_hook.py", __file__))
    py = bins.python() or ""
    return MARK + shlex.join([
        "sh", "-c",
        f'if [ -f "$1" ]; then py=python3; if [ -x "$2" ]; then py="$2"; fi; exec "$py" "$1" {tail}; fi',
        "_", script, py,
    ])


def command(event: str) -> str:
    # fail open: these files outlive the checkout, and python exits 2 on a missing script, which stops the agent's tool call
    return _hook_shell(f"--relay {shlex.quote(event)}") + " || true"


def guard_command(flag: str) -> str:
    """Destructive-rm guard hook: skips silently if the checkout was removed, but preserves exit 2 denials when present."""
    return _hook_shell(shlex.quote(flag))


def _read(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as fh:
        try:
            data = json.load(fh)
        except ValueError as e:
            raise ValueError(f"{path} isn't valid JSON ({e}): fix or move it, then run this again. Nothing was changed.") from None
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


def _write(path: Path, data: dict[str, Any]) -> None:
    path = path.resolve()  # a link into a dotfiles repo stays a link
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    fd, name = tempfile.mkstemp(prefix=".hooks-", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _own(group: Any) -> bool:
    if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
        return False
    return any(
        isinstance(h, dict) and str(h.get("command") or "").startswith(MARK)
        for h in group["hooks"]
    )


def _without_own(group: Any) -> dict[str, Any] | None:
    """Remove our commands, retaining other commands in a shared hook group."""
    if not _own(group):
        return group
    remaining = [h for h in group["hooks"] if not (
        isinstance(h, dict) and str(h.get("command") or "").startswith(MARK)
    )]
    return group | {"hooks": remaining} if remaining else None


def _codex(data: dict[str, Any], install: bool) -> dict[str, Any]:
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("Codex hooks must be a JSON object")
    hooks = dict(hooks)
    for event, (matcher, token) in EVENTS.items():
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            raise ValueError(f"Codex {event} hooks must be a JSON array")
        kept = [clean for g in groups if (clean := _without_own(g)) is not None]
        if install:
            if event == "PreToolUse":
                kept.append({"matcher": "^Bash$", "hooks": [{"type": "command", "command": guard_command("--claude-guard-rm"), "timeout": CODEX_TIMEOUT}]})
            group: dict[str, Any] = {"hooks": [{"type": "command", "command": command(token), "timeout": CODEX_TIMEOUT}]}
            if matcher:
                group["matcher"] = matcher
            kept.append(group)
            if event == "PostToolUse":
                kept.append({"matcher": matcher, "hooks": [{"type": "command", "command": command("artifact"), "timeout": CODEX_TIMEOUT}]})
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
    if hooks or install or "hooks" in data:
        data["hooks"] = hooks
    return data


def _agy(data: dict[str, Any], install: bool) -> dict[str, Any]:
    data.pop(AGY_NAME, None)
    if install:
        entry: dict[str, Any] = {}
        for event, matcher, token in (
            ("SessionStart", None, "start"), ("PreInvocation", None, "submit"),
            ("PreToolUse", "^ask_question$", "question"),
            ("PostToolUse", "^(write_file|edit_file)$", "edit"),
            ("Stop", None, "stop"),
        ):
            handler = {"type": "command", "command": command(token), "timeout": 2}
            entry[event] = [{"matcher": matcher, "hooks": [handler]}] if matcher else [handler]
        entry["PreToolUse"].append({
            "matcher": "^run_command$",
            "hooks": [{"type": "command", "command": guard_command("--agy-guard-rm"), "timeout": 10}],
        })
        entry["PostToolUse"][0]["hooks"].append({"type": "command", "command": command("artifact"), "timeout": 2})
        data[AGY_NAME] = entry
    return data


def update(install: bool) -> None:
    files = [(path, _read(path), transform) for path, transform in ((codex_path(), _codex), (agy_path(), _agy))]
    changes = [(path, before, transform(before.copy(), install)) for path, before, transform in files]
    for path, before, after in changes:
        if after != before:
            _write(path, after)
        print(f"{path}: {'installed' if install else 'removed'}")


def _missing(hooks: Any) -> str | None:
    """The script our entries run, when it's no longer there."""
    if isinstance(hooks, dict):
        hooks = list(hooks.values())
    if isinstance(hooks, list):
        return next((m for h in hooks if (m := _missing(h))), None)
    if not isinstance(hooks, str) or not hooks.startswith(MARK):
        return None
    script = next((w for w in shlex.split(hooks) if w.endswith("agent_hook.py")), None)
    return script if script and not os.path.exists(script) else None


def _status(name: str, on: bool, hooks: Any) -> str:
    gone = _missing(hooks) if on else None
    return f"{name}: {'installed' if on else 'absent'}" + (
        f", but {gone} is gone: run `hook_setup.py install` from the checkout you use now, or `remove`" if gone else "")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("action", choices=("install", "remove", "status"))
    args = ap.parse_args(argv)
    if args.action == "status":
        cd, ag = _read(codex_path()), _read(agy_path())
        active = isinstance(cd.get("hooks"), dict) and any(
            _own(g) for groups in cd["hooks"].values() if isinstance(groups, list) for g in groups
        )
        print(_status("Codex", active, cd.get("hooks")))
        print(_status("Antigravity", AGY_NAME in ag, ag.get(AGY_NAME)))
    else:
        update(args.action == "install")
    return 0


if __name__ == "__main__":
    diag.install("hook_setup")
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as e:  # their file, not our bug: no traceback
        raise SystemExit(f"hook_setup.py: {e}") from None
