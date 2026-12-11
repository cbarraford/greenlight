"""Local lifecycle and owner-selected, repository-scoped run profiles."""
import argparse
import hashlib
import json
import os
import shlex
import socket
import sys
import time
from pathlib import Path

import ade_common
import diag
import local_gates
from _gl import ssh_util, state_io

HOME = Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")
STATES = {"pause": "paused", "complete": "complete", "archive": "archived", "reopen": "active", "promote": "forge"}


def record_file(path):
    key = hashlib.sha256(os.fsencode(os.path.realpath(path))).hexdigest()
    return HOME / "local-workspaces" / f"{key}.json"


def identity(root):
    # A replacement checkout at the same path must not inherit a completion or a promotion.
    admin = ade_common.git(str(root), "rev-parse", "--absolute-git-dir")
    if not admin:
        raise ValueError("expected a Git checkout")
    st = Path(admin).stat()
    return [admin, st.st_dev, st.st_ino]


def update(path, **changes):
    f = record_file(path)
    with ade_common.locked(f):
        key = identity(path)
        rec = state_io.read_json(f, {})
        if rec.get("identity") != key:
            rec = {"identity": key}
        rec.update(changes)
        state_io.write_json_atomic(f, rec)
        return rec


def local_record(w, forge, save):
    path = w.get("path")
    if not path:
        return None
    f = record_file(path)
    if (forge or not (w.get("comment") or "").strip()) and not f.exists():
        return None
    try:
        rec = state_io.read_json(f, {})
        if rec.get("identity") != identity(path):
            rec = {}
        if (forge or not (w.get("comment") or "").strip()) and rec.get("state", "forge") == "forge":
            return None
        if not rec.get("state") or rec["state"] == "forge":
            rec = update(path, state="active") if save else {**rec, "state": "active"}
        return rec
    except (ValueError, OSError):
        return None


def local_step(rec):
    state = rec["state"]
    action = f"Local · {state}"
    if last := rec.get("last"):
        action += f" · {last['profile']} {last['result']}"
    if rec.get("outcome"):
        action += f" · {rec['outcome']}"
    return {"step": "done" if state == "complete" else "freeform",
            "owner": "local", "hidden": state == "archived", "action": action}


def transition(root, action, outcome):
    import greenlight

    info = ade_common.git_info(str(root))
    if info["isMainWorktree"] or not info["branch"]:
        raise ValueError("choose a branch worktree")
    if action == "promote" and not greenlight.forge_project(info["projectId"]):
        raise ValueError("configure a GitHub or GitLab origin before promotion")
    return update(root, state=STATES[action], **({"outcome": outcome} if outcome else {}))


def profile_plan(root, name):
    import greenlight
    import web_env

    info = ade_common.git_info(str(root))
    main = info["repoId"]
    catalog = state_io.read_json(HOME / "run-profiles.json", {})
    if not isinstance(catalog, dict) or not isinstance(profiles := catalog.get(main, {}), dict):
        raise ValueError("expected profiles grouped by main checkout path")
    if not isinstance(p := profiles.get(name), dict):
        raise ValueError(f"no profile {name!r} for {main}. Available: {', '.join(profiles)}")
    folder = (root / p.get("folder", ".")).resolve()
    if not isinstance(p.get("host", "local"), str):
        raise ValueError("expected a host name")
    host = ssh_util.validate_host(p.get("host", "local"))
    health = p.get("health_url", "http://127.0.0.1:{port}/")
    if not isinstance(health, str) or not health.startswith(("http://", "https://")):
        raise ValueError("expected an HTTP readiness URL")
    if not folder.is_relative_to(root) or not folder.is_dir():
        raise ValueError("profile folder must be inside this checkout")
    pair = greenlight.forge_project(info["projectId"])
    project = pair[1] if pair else main
    if pair:
        greenlight.seed_row_main({"path": str(root), "project": project, "forge": pair[0]})
    declared = local_gates.declared(project, root)
    if declared["invalid"] or declared["untrusted"]:
        raise ValueError("invalid or untrusted Local Checks")
    gates = {g["name"]: g for g in declared["gates"]}
    names = p.get("checks", [])
    if not isinstance(names, list) or not all(isinstance(n, str) and n in gates for n in names):
        raise ValueError("profile checks must name trusted Local Checks")
    pkg = web_env._read_package_json(folder)
    default, _ = web_env._default_start(folder, pkg, web_env._frameworks(folder, pkg), "")
    start = p.get("start", default)
    if start is not None and not (isinstance(start, list) and start and all(isinstance(a, str) and a for a in start)):
        raise ValueError("start must be a nonempty argv list")
    pm = web_env._package_manager(folder)
    return {"root": str(root), "profile": name, "folder": str(folder), "host": host,
            "start": [pm if a == "{pm}" else a for a in start] if start else None,
            "health_url": health,
            "checks": [gates[n] for n in dict.fromkeys(names)]}


def fingerprint(plan, base):
    root = plan["root"]
    tree = local_gates.tree_of(root)
    if not tree:
        raise ValueError("cannot verify workspace tree on the execution host")
    inputs = [plan, tree, local_gates.head_sha(root), local_gates.touched(root, base)]
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def remote(plan, action, base):
    """A shared checkout. The host resolves its own trusted commands and checks the preview before executing."""
    import tryout

    args = [action, plan["profile"], "--cwd", plan["root"], "--base", base, "--expected", fingerprint(plan, base)]
    cmd = 'python3 "$HOME"/.claude/skills/greenlight/scripts/workbench.py ' + shlex.join(args)
    timeout = 180 + sum(g["timeout"] for g in plan["checks"])
    proc = tryout._ssh_run(plan["host"], cmd, timeout=timeout)
    if not proc.stdout:
        raise RuntimeError(f"execution host unavailable or missing Greenlight (exit {proc.returncode})")
    result = json.loads(proc.stdout)
    if proc.returncode and result.get("ok", True):
        raise RuntimeError("remote profile failed")
    return result


def run_profile(root, name, action, base, expected=None):
    import web_env

    plan = profile_plan(root, name)
    if action == "inspect":
        return plan
    print(json.dumps(plan), file=sys.stderr, flush=True)
    if expected:
        if expected != fingerprint(plan, base):
            raise ValueError("execution host checkout or trusted plan differs from preview")
    elif plan["host"] not in (*ssh_util.LOCAL_HOSTS, socket.gethostname(), socket.gethostname().split(".")[0]):
        result = remote(plan, action, base)
        if action == "check" and "result" in result:
            save_result(root, name, result)
        return result
    if action == "start":
        if not plan["start"]:
            raise ValueError("profile has no start command")
        return web_env.start(plan["folder"], profile=plan)
    if action == "stop":
        return web_env.stop(plan["folder"])
    if not plan["checks"]:
        raise ValueError("profile has no checks")
    res = local_gates.run(root, phase="verify", gates=plan["checks"], target=base.removeprefix("origin/"))
    for gate in plan["checks"]:
        if "verify" not in gate["on"]:
            res["outcomes"][gate["name"]] = "not_on_verify"
    result = "failed" if not res["complete"] else "passed" if res["ran"] else "skipped"
    report = {**res, "ok": res["complete"], "result": result, "plan": plan, "sha": local_gates.head_sha(root)}
    if not expected:
        save_result(root, name, report)
    return report


def save_result(root, name, report):
    update(root, last={"profile": name, "result": report["result"], "outcomes": report["outcomes"],
                       "sha": report["sha"], "ts": int(time.time())})


def checkout(cwd):
    root = ade_common.git(str(cwd), "rev-parse", "--show-toplevel")
    if not root:
        raise ValueError("expected a Git checkout")
    return Path(root).resolve()


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=[*STATES, "inspect", "start", "stop", "check", "status"])
    parser.add_argument("profile", nargs="?")
    parser.add_argument("--cwd", default=".")
    parser.add_argument("--base", default="main")
    parser.add_argument("--outcome")
    parser.add_argument("--expected", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        root = checkout(args.cwd)
        with diag.span("workbench", op=args.action):
            if args.action in STATES:
                result = transition(root, args.action, args.outcome)
            elif args.action == "status":
                result = update(root)
            elif args.profile:
                result = run_profile(root, args.profile, args.action, args.base.removeprefix("origin/"), args.expected)
            else:
                parser.error("provide a profile name")
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        result = {"ok": False, "error": str(exc)}
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    diag.install("workbench")
    sys.exit(main(sys.argv[1:]))
