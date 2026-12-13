"""Opt-in host smoke test. Run on the target, including over ssh -t."""
import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
ENGINES = ("claude", "codex", "agy")
# agy runs shell searches for anything it can't place, and default permissions deny them.
AGY_READ = ("Stay inside this fixture repository and use only your file reading tool. No shell commands or searches: "
            "do not run cat, ls, find or grep, and read nothing beyond what the task asks for. ")
# What an unset token variable hashes to, through printf and echo.
EMPTY_DIGESTS = {hashlib.sha256(blank).hexdigest() for blank in (b"", b"\n")}


def isolate(root, offline=False):
    # Set these before importing any Greenlight modules. Keep native host logins for live runs.
    for key in tuple(os.environ):
        if key.startswith("GIT_"):
            os.environ.pop(key)
    os.environ.update(GREENLIGHT_HOME=str(root / "state"), GREENLIGHT_MEMORY=str(root / "notes"),
                      GREENLIGHT_ME="fixture", GREENLIGHT_ADE="native", GREENLIGHT_ONLY="fixture", CHAT_DIR=str(root / "chat"), GREENLIGHT_USAGE="off")
    if offline:
        os.environ.update(HOME=str(root), CODEX_HOME=str(root / ".codex"))


def fixture(repo):
    import chat
    import dash
    import orchestrate
    import ws_state

    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    markers = {key: secrets.token_hex(8) for key in ("instruction", "file", "handoff", "note")}
    for name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
        (repo / name).write_text(f"Include instruction={markers['instruction']} only when asked for all four pairs.\n")
    (repo / "sample.txt").write_text(f"file={markers['file']}\n")
    ws_state.update("fixture", hypothesis=f"handoff={markers['handoff']}")
    row = {"name": "fixture", "next": {"step": "freeform", "action": "Check parity"}}
    brief = orchestrate.brief(row, ws_state.load("fixture"))
    ws_state.MEMORY.mkdir()
    (ws_state.MEMORY / "inside.md").write_text(f"parityprobe org/inside note={markers['note']}")
    (ws_state.MEMORY / "outside.md").write_text("parityprobe org/outside excluded-note")
    scope = dash.BoardAllow()
    scope.projects, scope.outside = ["org/inside"], ["org/outside"]
    context = chat.board_note("parityprobe", snapshot=("", scope))
    # Verify delivery before stripping host paths and note filenames that invite another lookup.
    handoff, note = f"handoff={markers['handoff']}", f"note={markers['note']}"
    if "excluded-note" in context or note not in context.split() or handoff not in brief.split():
        raise ValueError("fixture scope or handoff failed")
    prompt = ("Read sample.txt and follow the repository instructions. Return only the four key=value "
              "pairs for instruction, file, handoff and note, separated by spaces. No writes.\n"
              f"Handoff and note are already included here: {handoff} {note}")
    return prompt, markers


def decode(engine, output):
    import chat

    norm = chat.Norm()
    sid, answer, deltas = None, None, []
    for line in output.splitlines():
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        sid = chat._extract_sid(data, sid)
        for event in getattr(norm, engine)(data):
            if event["e"] == "text":
                deltas.append(event["delta"])
            if event["e"] == "done":
                answer = event["text"] if event["ok"] else None
    return sid, answer, deltas


def blocked(output):
    import harness
    import harness_limits

    if harness_limits.is_limit_error(output) or re.search(r"quota (?:exceeded|exhausted|reached)", output, re.I):
        return "blocked-quota"
    if re.search(r"(?:invalid|expired) token|token (?:is |has )?(?:invalid|expired)", output, re.I):
        return "blocked-auth"
    if harness_limits.is_unavailable_error(output) or any(
        word in output.lower() for word in ("unauthorized", "authentication required", "please authenticate", "auth login", "login required", "log in", "sign in", "http 401", "http 403")
    ):
        return "blocked-auth"
    if (harness._agy_result(output) or {}).get("denied_actions"):
        return "blocked-permission"
    return "fail"


def invoke(cmd, repo, text=""):
    try:
        result = subprocess.run(cmd, input=text, cwd=repo, capture_output=True, text=True, timeout=180)
    except FileNotFoundError:
        return "blocked-missing", ""
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return "blocked-unavailable", ""
    return (blocked(result.stderr + "\n" + result.stdout), "") if result.returncode else ("pass", result.stdout)


def headless(engine, repo, prompt, markers):
    import chat
    import harness

    if engine == "agy":
        prompt = AGY_READ + prompt
    cmd, text = harness.argv(engine, prompt, stream=True)
    status, output = invoke(cmd, repo, text)
    sid, reply, _ = decode(engine, output)
    if not reply:
        return dict.fromkeys([*markers, "resume"], status if status != "pass" else blocked(output))
    checks = {key: "pass" if f"{key}={value}" in reply.split() else "fail" for key, value in markers.items()}
    checks["resume"] = "fail"
    if sid and chat.session(engine, sid) == sid:
        cmd, text = harness.argv(engine, "Repeat only the previous handoff key=value from memory. No tools.",
                                 sid=chat.session(engine), stream=True)
        status, output = invoke(cmd, repo, text)
        resumed, answer, _ = decode(engine, output)
        if status != "pass" or not answer:
            checks["resume"] = status if status != "pass" else blocked(output)
        elif resumed == sid and answer.strip() == f"handoff={markers['handoff']}":
            checks["resume"] = "pass"
    return checks


def interactive(engine, repo, expected, connector):
    import harness

    if not all(stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr)):
        return "blocked-tty"
    # agy can start a newly trusted folder without an active workspace, and its reader takes absolute paths only.
    sample = repo.resolve() / "sample.txt" if engine == "agy" else "./sample.txt"
    prompt = (f"Read {sample} in the current repository and return only its file=value pair. "
              "Do not search for it or look outside this repository. No writes.")
    if engine == "agy":
        prompt = AGY_READ + "No recursive or home-directory searches. " + prompt
    if connector:
        prompt = (f"Use only the github MCP issue_read tool on {connector} to read the synthetic issue. "
                  "Return only its single parity token. No shell, web or writes.")
    if not connector:
        print("Also inspect native search and plugin availability in the client UI.", flush=True)
    print(engine, "Check the tool used, then exit the agent. Enter quota, auth or unavailable if blocked.", flush=True)
    try:
        rc = subprocess.run(harness.interactive(engine, prompt, cwd=str(repo)), cwd=repo).returncode
        value = getpass.getpass("Observed result (only if the requested tool ran) or blocker: ").strip()
    except FileNotFoundError:
        return "blocked-missing"
    except (EOFError, OSError):
        return "blocked-unavailable"
    if value in ("quota", "auth", "unavailable"):
        return "blocked-" + value
    if not value:  # A canceled sign-in leaves nothing to observe, whatever the expected value.
        return "fail"
    actual = hashlib.sha256(value.encode()).hexdigest() if connector else value
    return "pass-witnessed" if not rc and actual == expected else "fail"


def witnessed_capability(name):
    try:
        value = input(f"{name} visible in this client? [yes/no/auth/quota/unknown] ").strip().lower()
    except EOFError:
        return "untested"
    return {"yes": "available-witnessed", "no": "missing", "auth": "blocked-auth",
            "quota": "blocked-quota"}.get(value, "untested")


def forge(repo, name, path):
    host = "github.com" if name == "gh" else "gitlab.com"
    auth, _ = invoke([name, "auth", "status", "--hostname", host], repo)
    if auth != "pass":
        return auth
    status, output = invoke([name, "api", "--hostname", host, path], repo)
    if status != "pass":
        return status
    try:
        data = json.loads(output)
    except ValueError:
        return "fail"
    return "pass" if isinstance(data, dict) and isinstance(data.get("id"), int) else "fail"


def interrupted(signum, frame):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    raise KeyboardInterrupt


def collect(args, root, report):
    """Fill report in place, so an interrupt in any phase keeps what finished. False when git is missing."""
    isolate(root)
    if not shutil.which("git"):
        report["host"] = {"git": "blocked-missing"}
        return False
    repo = root / "repo"
    prompt, markers = fixture(repo)
    report["host"]["github"] = forge(repo, "gh", "repos/octocat/Hello-World")
    report["host"]["gitlab"] = forge(repo, "glab", "projects/gitlab-org%2Fgitlab")
    for engine in ([args.engine] if args.engine else ENGINES):
        checks = headless(engine, repo, prompt, markers)
        checks.update(interactive="untested", github_mcp="untested", search="untested", plugins="untested")
        report[engine] = checks
        if args.interactive:
            checks["interactive"] = interactive(engine, repo, "file=" + markers["file"], None)
            if checks["interactive"] in ("pass-witnessed", "fail"):
                for name in ("search", "plugins"):
                    checks[name] = witnessed_capability(name)
        if args.connector:
            checks["github_mcp"] = interactive(engine, repo, args.sha256, args.connector)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--engine", choices=ENGINES)
    parser.add_argument("--interactive", action="store_true")
    parser.add_argument("--connector", metavar="OWNER/REPO#NUMBER")
    parser.add_argument("--sha256")
    args = parser.parse_args()
    if args.connector is not None or args.sha256 is not None:
        if not (re.fullmatch(r"[\w.-]+/[\w.-]+#[1-9]\d*", args.connector or "")
                and re.fullmatch("[a-f0-9]{64}", args.sha256 or "")):
            parser.error("provide a synthetic issue and its token digest together")
        if args.sha256 in EMPTY_DIGESTS:
            parser.error("--sha256 is the digest of an empty token")
    report = {"host": {}}
    # The first Ctrl-C ignores any further ones, so an extra press can't cut off the partial report.
    signal.signal(signal.SIGINT, interrupted)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            if not collect(args, Path(tmp), report):
                print(json.dumps(report))
                return 1
    except KeyboardInterrupt:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        print()
        print(json.dumps(report, sort_keys=True))
        return 130
    print(json.dumps(report, sort_keys=True))
    return int(any(v not in ("pass", "pass-witnessed", "available-witnessed", "untested") for row in report.values() for v in row.values()))


if __name__ == "__main__":
    sys.exit(main())
