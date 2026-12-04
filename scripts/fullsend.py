#!/usr/bin/env python3
"""Full send: the workspaces you hand to Chief. Each one is driven to merge on its own, with one strong model making
Chief's calls for it and running its coding agents, and stops only for what only you can answer (a sign-off, a merge
you held, a forge or repo that requires a human approval, a call Chief isn't sure of).

    fullsend.py on <workspace>             hand a workspace to Chief (name, card key or worktree path)
    fullsend.py off <workspace>            give it back: Chief stops driving it; its agent and work stay
    fullsend.py list [--json]              the workspaces in full send
    fullsend.py config [--model M] [--effort E]   print (or change) the full-send model, as JSON

$GREENLIGHT_HOME/fullsend.json: {"members": {<worktree path>: {"name", "card", "since", "prev_steward"}}}.
config.json "full_send": {"model": "claude-opus-5-5", "effort": "high"}: the model is any id or `harness:model` spec
routing takes (claude-*, gpt-*, gemini-*, `codex:…`); it runs the coding agents dispatched in full-send workspaces
(ahead of config routing and the prompt picks) and answers Chief's calls for them (decide.py, in place of System One).
Joining turns Steward mode on (the drift guard and diff re-review); leaving restores what Steward was before.
"""
import argparse
import contextlib
import fcntl
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402

STATE = Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")
FILE = STATE / "fullsend.json"
DEFAULTS = {"model": "claude-opus-5-5", "effort": "high"}
EFFORTS = ("low", "medium", "high", "xhigh", "max")


def norm(path):
    return os.path.normpath(os.path.expanduser(str(path))) if path else ""


def load():
    try:
        data = json.loads(FILE.read_text())
    except (OSError, ValueError):
        return {"members": {}}
    return data if isinstance(data, dict) and isinstance(data.get("members"), dict) else {"members": {}}


@contextlib.contextmanager
def _lock(name="fullsend.lock"):
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / name).open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def _write(path, data, indent=1):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=f".{path.name}.", delete=False) as tmp:
        json.dump(data, tmp, indent=indent)
        tmp.write("\n")
    os.replace(tmp.name, path)


def members():
    return load()["members"]


def member(path=None, name=None, card=None):
    """The member entry, or None when it isn't in full send. A worktree path, when known, decides alone, then the card key
    (unique fleet-wide); a bare name only when that's all there is (a ping names its workspaces), since two repos can
    share one: a same-named workspace must never inherit another's unattended merge."""
    m = members()
    if path:
        return m.get(norm(path))
    if card:
        return next((v for v in m.values() if v.get("card") == card), None)
    return next((v for v in m.values() if name in (v.get("name"), v.get("card"))), None) if name else None


def is_member(row):
    """A scan row (or puck) is in full send: by its worktree path, else its card key."""
    return member(row.get("path"), row.get("name"), row.get("card")) is not None


def set_member(path, name, card, on, prev_steward=False):
    """Add (on) or remove a workspace (by its worktree path, else its card key). Joining needs the path: it's how a
    merged, cleaned-up workspace leaves (prune). Returns (the entry it had or now has, changed)."""
    if on and not path:
        raise ValueError(f"{name}: no worktree path, so it can't be handed to Chief")
    with _lock():
        data = load()
        m = data["members"]
        key = norm(path) if path and norm(path) in m else next((k for k, v in m.items() if card and v.get("card") == card), None)
        cur = m.get(key) if key else None
        if on:
            if cur:
                return cur, False
            cur = m[norm(path)] = {"name": name, "card": card or name, "since": int(time.time()), "prev_steward": bool(prev_steward)}
        else:
            if not cur:
                return None, False
            del m[key]
        _write(FILE, data)
    diag.event("full_send", did="on" if on else "off", ws_h=diag.h(name))
    return cur, True


def prune(live_paths):
    """Drop members whose worktree is gone (cleaned up after merging): not in the scan and not on disk. Returns the dropped keys."""
    live = {norm(p) for p in live_paths if p}
    with _lock():
        data = load()
        gone = [k for k in data["members"] if k.startswith("/") and k not in live and not os.path.exists(k)]
        for k in gone:
            data["members"].pop(k)
        if gone:
            _write(FILE, data)
    return gone


def conf():
    try:
        c = json.loads((STATE / "config.json").read_text()).get("full_send")
    except (OSError, ValueError, AttributeError):
        c = None
    c = c if isinstance(c, dict) else {}
    out = {**DEFAULTS, **{k: v for k, v in c.items() if k in DEFAULTS and isinstance(v, str) and v.strip()}}
    if out["effort"] not in EFFORTS:
        out["effort"] = DEFAULTS["effort"]
    return out


def route(c=None):
    """(harness, model or None, effort) the full-send model runs as; the default's when the configured one doesn't parse."""
    import guardrails  # noqa: PLC0415 - harness tables load only when a dispatch needs them
    c = c or conf()
    pair = guardrails.parse(c["model"]) or guardrails.parse(DEFAULTS["model"])
    return pair[0], pair[1], c["effort"]


def label(c=None):
    """'Opus 5.5 · high' for the dashboard's chip."""
    c = c or conf()
    out: list[str] = []
    for w in c["model"].split(":", 1)[-1].removeprefix("claude-").split("-"):
        if w.isdigit() and out and out[-1].replace(".", "").isdigit():
            out[-1] += "." + w  # opus-5-5 → Opus 5.5
        elif w:
            out.append("GPT" if w == "gpt" else w if w[:1].isdigit() else w.capitalize())
    return f"{' '.join(out)} · {c['effort']}"


def set_conf(model=None, effort=None):
    """Changes config.json's full_send keys, keeping everything else in the file. Raises ValueError on a bad value."""
    import guardrails  # noqa: PLC0415
    if model is not None and not guardrails.parse(model):
        raise ValueError(f"not a model any harness takes: {model!r}")
    if effort is not None and effort not in EFFORTS:
        raise ValueError(f"effort is one of {', '.join(EFFORTS)}")
    f = STATE / "config.json"
    with _lock("config.lock"):
        try:
            d = json.loads(f.read_text())
        except FileNotFoundError:
            d = {}
        cur = dict(d.get("full_send") or {}) if isinstance(d.get("full_send"), dict) else {}
        cur.update({k: v for k, v in (("model", model), ("effort", effort)) if v is not None})
        d["full_send"] = cur
        _write(f, d, indent=2)  # as decide.set_conf writes it: the user's key order kept
    return conf()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="fullsend.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("on", "off"):
        sub.add_parser(c).add_argument("workspace")
    sub.add_parser("list").add_argument("--json", action="store_true")
    cp = sub.add_parser("config")
    cp.add_argument("--model")
    cp.add_argument("--effort", choices=EFFORTS)
    a = ap.parse_args(argv)
    if a.cmd == "config":
        try:
            c = set_conf(a.model, a.effort) if a.model or a.effort else conf()
        except ValueError as e:
            print(json.dumps({"ok": False, "error": str(e)}))
            return 1
        print(json.dumps({"ok": True, **c, "label": label(c)}))
        return 0
    if a.cmd == "list":
        m = members()
        print(json.dumps(m, indent=1) if a.json else "\n".join(f"{v['name']}\t{k}" for k, v in m.items()) or "(none)")
        return 0
    import dash  # noqa: PLC0415 - resolves the workspace and flips Steward with the card, as the dashboard does
    out = dash.fullsend_op(a.cmd, a.workspace)
    print(json.dumps(out))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    diag.install("fullsend")
    sys.exit(main())
