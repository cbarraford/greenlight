#!/usr/bin/env python3
"""uitest: parallel-safe background UI test driver for Greenlight (--uitest mode).

Launches isolated Greenlight instances in the background (no Dock activation, no focus steal,
click-through windows, isolated GREENLIGHT_HOME / UserDefaults / tmux socket) and drives them
over an owner-only (0600) AF_UNIX JSON-RPC socket.

CLI usage:
    python3 scripts/uitest.py start [--fixture default|empty|adversarial|scale|chaos|corrupt|projects|dual-host|rich-forge] [--binary PATH]
                              [--server]   (dual-host: greenlight on its remote, the Mac's streams and trees beside it)
    python3 scripts/uitest.py ping       --socket SOCK
    python3 scripts/uitest.py state      --socket SOCK
    python3 scripts/uitest.py action     --socket SOCK <name> [--to FLOOR|SIZE] [--path P] [--text T] [--width W] [--height H]
    python3 scripts/uitest.py eval       --socket SOCK --target dashboard|terminal|stage "<js>"
    python3 scripts/uitest.py click      --socket SOCK --target dashboard|terminal "<css-selector>"
    python3 scripts/uitest.py type       --socket SOCK --target dashboard|terminal "<css-selector>" "<text>"
    python3 scripts/uitest.py nclick     --socket SOCK --target dashboard|terminal "<css-selector>" [--right] [--count 2] [--mod cmd|alt|shift|ctrl ...] [--focus]   (a real AppKit click)
    python3 scripts/uitest.py ndrag      --socket SOCK --target dashboard|terminal [--dx N] [--dy N] ["<css-selector>"] [--hold] [--mod ...]   (a real drag; mods held throughout, set on the press)
    python3 scripts/uitest.py key        --socket SOCK --target dashboard|terminal tab|escape|return|space|<char> [--shift] [--ctrl] [--focus]
    python3 scripts/uitest.py nhover     --socket SOCK --target dashboard|terminal "<css-selector>" [--dx N] [--dy N] | --leave [--mod ...]   (:hover, pointerover)
    python3 scripts/uitest.py nwheel     --socket SOCK --target dashboard|terminal "<css-selector>" [--dx N] [--dy N] [--mod ...]   (a real wheel, whole pixels; dy > 0 scrolls down)
    python3 scripts/uitest.py focus      --socket SOCK --target dashboard|terminal   (the app active, the window key: document.hasFocus())
    python3 scripts/uitest.py screenshot --socket SOCK --window dashboard|terminal|settings|active|titlebar:<window> --out FILE.png
    python3 scripts/uitest.py wait       --socket SOCK --target dashboard|terminal "<js-predicate>" [--timeout 10]
    python3 scripts/uitest.py stop       --socket SOCK

A started app ends itself, its helpers and its tmux servers after 30 minutes without a command (GREENLIGHT_UITEST_IDLE_SECS;
0 turns that off).

Native events stay in the background by default: several --uitest apps run side by side on one Mac, and an active one
steals focus from the others (nhover and nwheel work there too). `focus` (and --focus on nclick/key) is opt-in per call:
it makes the app active and the target's window key, as a user's click would, and so steals focus from every other app
and slot. macOS refuses it on a locked screen: the reply's "active" and "key" (nclick's and key's
"focus": {"active", "key"}) say whether it took.
"""
import argparse
import contextlib
import errno
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable
from typing import Any
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN_CACHE = Path(tempfile.gettempdir()) / f"greenlight-uitest-bin-{os.getuid()}"
XCODE_DEV = Path("/Applications/Xcode.app/Contents/Developer")
CLT_DEV = "/Library/Developer/CommandLineTools"


def swift_env(repo_dir: Path = ROOT) -> dict[str, str]:
    """swiftc's env, as the Makefile and app/build.sh pick it: Xcode's toolchain when it has SwiftUI's macro plugin (the macOS 27
    SDK's @State needs it, and only Xcode ships it) and xcrun resolves its macOS SDK, else the Command Line Tools with app/sdk.sh."""
    plugin = XCODE_DEV / "Platforms/MacOSX.platform/Developer/usr/lib/swift/host/plugins/libSwiftUIMacros.dylib"
    if plugin.exists():
        probe_env = {k: v for k, v in os.environ.items() if k != "SDKROOT"}
        probe_env["DEVELOPER_DIR"] = str(XCODE_DEV)
        p: subprocess.CompletedProcess[str] | None = None
        try:
            p = subprocess.run(["xcrun", "--sdk", "macosx", "--show-sdk-path"], env=probe_env, capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            p = None
        sdk = p.stdout.strip() if p else ""
        if p and p.returncode == 0 and sdk.startswith("/") and "\n" not in sdk:
            return {**probe_env, "SDKROOT": sdk}
    env = {**os.environ, "DEVELOPER_DIR": CLT_DEV}
    picker = repo_dir / "app" / "sdk.sh"
    if env.get("SDKROOT") or not picker.is_file():
        return env
    try:
        p = subprocess.run(["bash", str(picker)], env=env, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return env
    sdk = p.stdout.strip()
    if p.returncode == 0 and sdk.startswith("/") and "\n" not in sdk:
        env["SDKROOT"] = sdk
    return env
FIXTURES = (
    "default", "empty", "adversarial", "scale", "chaos", "corrupt", "projects",
    "dual-host", "rich-forge", "stack",
)
DUAL_HOST_REMOTE = "uitest-remote"
SSH_TOGGLE_NAME = "ssh-mode"
HARNESS_TOGGLE_NAME = "harness-mode"


def swift_sources(include_tests: bool = True):
    d = ROOT / "app" / "Sources"
    if d.is_dir():
        srcs = sorted(d.glob("*.swift"))
        tests_dir = ROOT / "app" / "Tests"
        if include_tests and tests_dir.is_dir():
            srcs.extend(sorted(tests_dir.glob("*.swift")))
        return srcs
    return [ROOT / "app" / "Greenlight.swift"]


def _swift_module_cache() -> Path:
    raw = os.environ.get("GREENLIGHT_SWIFT_MODULE_CACHE", "").strip()
    cache = Path(raw).expanduser() if raw else (Path.home() / ".cache" / "greenlight-swift-module-cache")
    cache.mkdir(parents=True, exist_ok=True)
    return cache


def _opt(mods=(), focus=False):
    """The optional fields a native request carries only when set: mods held, focus taken first."""
    return {**({"mods": list(mods)} if mods else {}), **({"focus": True} if focus else {})}


def click_req(target, selector, right, count=1, mods=(), focus=False):
    """nativeClick's request: a count only past one click, mods only when held, focus only when asked (it steals focus)."""
    return {"cmd": "nativeClick", "target": target, "selector": selector, "right": right,
            **({"count": count} if count > 1 else {}), **_opt(mods, focus)}


def drag_req(target, selector, dy=0, hold=False, mods=(), dx=0):
    """nativeDrag's request: no selector carries on the held press, with its press's mods (so none may be given)."""
    if mods and not selector:
        raise ValueError("a held drag keeps its press's mods: give none to carry it on")
    return {"cmd": "nativeDrag", "target": target, "dy": dy, "hold": hold, **({"dx": dx} if dx else {}),
            **({"selector": selector} if selector else {}), **_opt(mods)}


def key_req(target, key, shift=False, ctrl=False, focus=False):
    """The CLI's nativeKey request: ctrl and focus only when set."""
    return {"cmd": "nativeKey", "target": target, "key": key, "shift": shift, **({"ctrl": True} if ctrl else {}), **_opt(focus=focus)}


def hover_req(target, selector, dx=0, dy=0, leave=False, mods=()):
    """nativeHover's request: the pointer onto selector's centre (dx/dy points off it), or leave: off the page."""
    if not leave and not selector:
        raise ValueError("a selector, or --leave")
    if leave:
        if selector or dx or dy:
            raise ValueError("leave goes off the page: no selector, dx or dy with it")
        return {"cmd": "nativeHover", "target": target, "leave": True, **_opt(mods)}
    return {"cmd": "nativeHover", "target": target, "selector": selector, **({"dx": dx} if dx else {}), **({"dy": dy} if dy else {}), **_opt(mods)}


def wheel_req(target, selector, dx=0, dy=0, mods=()):
    """nativeWheel's request: dx/dy pixels in the page's terms (dy > 0 scrolls down)."""
    return {"cmd": "nativeWheel", "target": target, "selector": selector, "dx": dx, "dy": dy, **_opt(mods)}


def build_test_binary():
    """Compile an unoptimized scratch Greenlight test binary cached by Swift source hash."""
    srcs = swift_sources(include_tests=True)
    h = hashlib.sha256(b"GREENLIGHT_TESTS\n")
    for p in srcs:
        rel = str(p.relative_to(ROOT)) if p.is_relative_to(ROOT) else p.name
        h.update(rel.encode())
        h.update(p.read_bytes())
    key = h.hexdigest()[:16]
    BIN_CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(BIN_CACHE, 0o700)
    out = BIN_CACHE / f"Greenlight-{key}"
    if out.is_file() and os.access(out, os.X_OK):
        return out
    tmp = BIN_CACHE / f"Greenlight-{key}.{os.getpid()}"
    mod_cache = _swift_module_cache()
    cmd = ["swiftc", "-Onone", "-DGREENLIGHT_TESTS", "-module-cache-path", str(mod_cache), *[str(p) for p in srcs], "-o", str(tmp)]
    if platform.machine() == "arm64":
        cmd = ["arch", "-arm64", *cmd]
    p = subprocess.run(cmd, env=swift_env(), capture_output=True, text=True)
    if p.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"swiftc failed:\n{p.stderr or p.stdout}")
    os.replace(tmp, out)
    return out


# A background --uitest window never gets focus, and WebKit freezes a CSS entry animation at its first frame there:
# a sheet that fades in shoots as an empty scrim. Finish the running animations (endless ones can't be) before a shot.
SETTLE_JS = ("(() => { let n = 0; for (const a of document.getAnimations()) "
             "{ try { a.finish(); n++ } catch (e) {} } return n })()")


def shoot(sock_path, window, out_path):
    if window in ("dashboard", "terminal"):
        with contextlib.suppress(OSError, ValueError):
            rpc(sock_path, {"cmd": "eval", "target": window, "js": SETTLE_JS})
    return rpc(sock_path, {"cmd": "screenshot", "window": window, "path": str(Path(out_path).resolve())})


def rpc(sock_path, payload, timeout=30.0):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(sock_path))
        s.sendall((json.dumps(payload) + "\n").encode())
        buf = bytearray()
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if b"\n" in chunk:
                break
        line = bytes(buf).split(b"\n", 1)[0]
        if not line:
            raise ConnectionResetError(f"EOF from --uitest socket {sock_path}")
        try:
            return json.loads(line.decode(errors="replace"))
        except ValueError as e:
            raise ConnectionResetError(f"malformed JSON from --uitest socket {sock_path}: {e}") from e
    finally:
        s.close()


def _install_stub_harnesses(bindir: Path):
    """Install deterministic offline stub agent CLIs so UI fuzzing never spends real API tokens."""
    # Mode-aware Claude stub: emits stream-json when --output-format stream-json is requested (chat.py),
    # valid Insights layout JSON when asked for JSON layout (dash.py design), JSON array for ask_user,
    # and concise 2-line label+prompt for dash.py suggest.
    claude_stub = bindir / "claude"
    claude_stub.write_text(
        "#!/bin/sh\n"
        "emit_stream() {\n"
        "  BODY=\"$1\"; D=''\n"
        "  case \"$BODY\" in\n"
        "    *uitest-chief-acts*) R='Did it.'; mv \"${0%/*}/chief-acts.py\" \"${0%/*}/chief-ran.py\" && python3 \"${0%/*}/chief-ran.py\" >&2 ;;\n"  # what a test has Chief run, once, in its own process and env
        # a prompt asking for a table gets one (the chat canvas, #208)
        "    *uitest-chat-question-one*) R='First run?\\nOptions: yes | no' ;;\n"
        "    *uitest-chat-question-two*) R='Second run?\\nOptions: yes | no' ;;\n"
        "    *uitest-table*) R='Stub Chief reply with a table.\\n\\n| MR | CI |\\n|---|---|\\n| !12 | passed |\\n| !13 | failed |' ;;\n"
        "    *uitest-inline-mixed*) R='Summary first.\\n\\n| Workspace | State |\\n|---|---|\\n| fix-auth | Needs me |\\n\\n```stage\\n{\\\"chart\\\":\\\"line\\\",\\\"title\\\":\\\"CI\\\",\\\"unit\\\":\\\"min\\\",\\\"labels\\\":[\\\"Mon\\\",\\\"Tue\\\"],\\\"series\\\":[{\\\"name\\\":\\\"Build\\\",\\\"values\\\":[10,5]}]}\\n```\\n\\n````markdown\\n```sh\\necho hi\\n```\\n# Literal heading\\n- literal bullet\\n````' ;;\n"
        "    *uitest-inline-lifecycle*) R='Release pipeline status.\\n\\n```stage\\n{\\\"kind\\\":\\\"lifecycle\\\",\\\"title\\\":\\\"Release pipeline\\\",\\\"source\\\":\\\"gitlab-ci\\\",\\\"observed_at\\\":\\\"2027-01-01T10:15:00Z\\\",\\\"partial\\\":true,\\\"partial_note\\\":\\\"Latest checks only\\\",\\\"stages\\\":[{\\\"label\\\":\\\"Check 1\\\",\\\"state\\\":\\\"done\\\",\\\"detail\\\":\\\"ok\\\"},{\\\"label\\\":\\\"Check 2\\\",\\\"state\\\":\\\"done\\\",\\\"detail\\\":\\\"ok\\\"},{\\\"label\\\":\\\"Check 3\\\",\\\"state\\\":\\\"done\\\",\\\"detail\\\":\\\"ok\\\"},{\\\"label\\\":\\\"Check 4\\\",\\\"state\\\":\\\"done\\\",\\\"detail\\\":\\\"ok\\\"},{\\\"label\\\":\\\"Check 5\\\",\\\"state\\\":\\\"done\\\",\\\"detail\\\":\\\"ok\\\"},{\\\"label\\\":\\\"Check 6\\\",\\\"state\\\":\\\"done\\\",\\\"detail\\\":\\\"ok\\\"},{\\\"label\\\":\\\"Check 7\\\",\\\"state\\\":\\\"done\\\",\\\"detail\\\":\\\"ok\\\"},{\\\"label\\\":\\\"Check 8\\\",\\\"state\\\":\\\"done\\\",\\\"detail\\\":\\\"ok\\\"},{\\\"label\\\":\\\"Check 9\\\",\\\"state\\\":\\\"done\\\",\\\"detail\\\":\\\"ok\\\"},{\\\"label\\\":\\\"Check 10\\\",\\\"state\\\":\\\"done\\\",\\\"detail\\\":\\\"ok\\\"},{\\\"label\\\":\\\"Check 11\\\",\\\"state\\\":\\\"done\\\",\\\"detail\\\":\\\"ok\\\"},{\\\"label\\\":\\\"Check 12\\\",\\\"state\\\":\\\"done\\\",\\\"detail\\\":\\\"ok\\\"},{\\\"label\\\":\\\"Blocked\\\",\\\"state\\\":\\\"now\\\",\\\"detail\\\":\\\"pending approval\\\",\\\"tone\\\":\\\"needs\\\"}]}\\n```' ;;\n"
        "    *uitest-inline-filter-table*) R='Six workspaces.\\n\\n| Workspace | State | Age |\\n|---|---|---|\\n| ws-a | Needs me | 1h |\\n| ws-b | Working | 2h |\\n| ws-c | Working | 3h |\\n| ws-d | Working | 4h |\\n| ws-e | Working | 5h |\\n| ws-f | Working | 6h |' ;;\n"
        "    *uitest-inline-ci-chart*) R='CI latency check.\\n\\n```stage\\n{\\\"chart\\\":\\\"line\\\",\\\"title\\\":\\\"CI latency\\\",\\\"unit\\\":\\\"min\\\",\\\"source\\\":\\\"gitlab-ci\\\",\\\"observed_at\\\":\\\"2027-01-01T10:15:00Z\\\",\\\"labels\\\":[\\\"Mon\\\",\\\"Tue\\\",\\\"Wed\\\"],\\\"series\\\":[{\\\"name\\\":\\\"Build\\\",\\\"values\\\":[10,null,0]}]}\\n```' ;;\n"
        "    *uitest-inline-timeline*) R='Merge breakdown.\\n\\n```stage\\n{\\\"kind\\\":\\\"timeline\\\",\\\"title\\\":\\\"Merge !42\\\",\\\"source\\\":\\\"gitlab-ci\\\",\\\"observed_at\\\":\\\"2027-01-01T10:15:00Z\\\",\\\"items\\\":[{\\\"label\\\":\\\"Build\\\",\\\"duration_min\\\":18,\\\"detail\\\":\\\"10:00 -> 10:18\\\"},{\\\"label\\\":\\\"Review wait\\\",\\\"duration_min\\\":47,\\\"tone\\\":\\\"needs\\\",\\\"detail\\\":\\\"10:18 -> 11:05 waiting on reviewer\\\"},{\\\"label\\\":\\\"Merge\\\",\\\"duration_min\\\":11,\\\"detail\\\":\\\"11:05 -> 11:16\\\"}]}\\n```' ;;\n"
        "    *'no longer waiting on them'*) R='Stub Chief: it moved on. Nothing else is blocked.' ;;\n"  # Core.carryOn's turn
        "    *'they approved what your last turn was denied'*) i=0; while [ ! -e \"${0%/*}/approved\" ] && [ $i -lt 300 ]; do sleep 0.1; i=$((i+1)); done; R='Stub Chief: ran it.' ;;\n"  # Approve & run's turn: runs until the test touches bin/approved (30 s cap)
        "    *uitest-console-deny*) R='Type 1 in its terminal, then approve the check.\\n[console: mc-uitest-wait]'\n"  # pointed, with a call to approve
        "      D=',\"permission_denials\":[{\"tool_name\":\"Bash\",\"tool_use_id\":\"uitest-deny\",\"tool_input\":{\"command\":\"echo uitest-approved\"}}]' ;;\n"
        "    *uitest-console*) R='Type 1 in its terminal.\\n[console: mc-uitest-wait]' ;;\n"  # Chief points at a waiting agent
        "    *uitest-l1-console*) R='Over to it.\\n[console: mc-uitest-dq]' ;;\n"  # a second Center's Chief points at the queue test's agent
        "    *) R='Stub Chief reply (uitest offline).' ;;\n"
        "  esac\n"
        "  printf '{\"type\":\"assistant\",\"message\":{\"content\":[{\"type\":\"text\",\"text\":\"%s\"}]}}\\n' \"$R\"\n"
        "  printf '{\"type\":\"result\",\"subtype\":\"success\",\"result\":\"%s\",\"session_id\":\"uitest-stub-sid\"%s}\\n' \"$R\" \"$D\"\n"
        "}\n"
        "case \" $* \" in\n"
        "  *' --input-format '*)\n"
        "    while IFS= read -r LINE || [ -n \"$LINE\" ]; do\n"
        "      [ -n \"$LINE\" ] && emit_stream \"$LINE\"\n"
        "    done\n"
        "    ;;\n"
        "  *' stream-json '*)\n"
        "    emit_stream \"$(cat 2>/dev/null || true)\"\n"
        "    ;;\n"
        "  *)\n"
        "    BODY=$(cat 2>/dev/null || true)\n"
        "    case \"$BODY\" in\n"
        "      *'Return ONLY JSON'*)\n"
        "        printf '{\"puck\":null,\"tiles\":[{\"widget\":\"note\",\"title\":\"Status\",\"props\":{\"text\":\"Stub insight (uitest offline).\",\"tone\":\"muted\"}}],\"wide\":null}\\n'\n"
        "        ;;\n"
        "      *'JSON array of strings'*)\n"
        "        printf '[\"Yes, proceed\",\"Hold off\"]\\n'\n"
        "        ;;\n"
        "      *)\n"
        "        printf 'Check workspace\\nReview the latest changes and run tests.\\n'\n"
        "        ;;\n"
        "    esac\n"
        "    ;;\n"
        "esac\n"
    )
    claude_stub.chmod(0o755)

    codex_stub = bindir / "codex"
    codex_stub.write_text(
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        "  app-server) exit 1 ;;\n"
        "esac\n"
        "cat >/dev/null 2>&1 || true\n"
        "printf '%s\\n' '{\"type\":\"thread.started\",\"thread_id\":\"uitest-codex-sid\"}'\n"
        "printf '{\"type\":\"item.completed\",\"item\":{\"type\":\"agent_message\",\"text\":\"Stub Codex reply (uitest offline).\"}}\\n'\n"
        "printf '{\"type\":\"turn.completed\",\"usage\":{\"input_tokens\":10,\"output_tokens\":5}}\\n'\n"
    )
    codex_stub.chmod(0o755)

    agy_stub = r"""#!/bin/sh
cat >/dev/null 2>&1 || true
case " $* " in
  *' stream-json '*)
    cat <<'EOF'
{"event":"init","init":{"conversation_id":"uitest-agy-sid"}}
{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"Stub agy "}}
{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"reply (uitest offline)."}}
{"event":"result","result":{"status":"SUCCESS","response":"Stub agy reply (uitest offline)."}}
EOF
    ;;
  *) echo 'Stub agy reply (uitest offline).' ;;
esac
"""
    for name in ("gemini", "opencode", "pi", "agy"):
        p = bindir / name
        p.write_text(agy_stub if name == "agy" else
            "#!/bin/sh\n"
            "cat >/dev/null 2>&1 || true\n"
            f"printf 'Stub {name} reply (uitest offline).\\n'\n"
        )
        p.chmod(0o755)


def _native_worktrees(root, home, worktrees, rows):
    """Give the UI fixtures real, isolated Git worktrees for the native backend."""
    root = Path(root).resolve()
    mains, goals, ids = {}, {}, {}
    for i, w in enumerate(worktrees):
        path = Path(w["path"])
        if not path.is_dir():
            continue  # the corrupt fixture intentionally includes a missing checkout
        path = path.resolve()
        name = str(w.get("repo") or "widgets")
        if name not in mains:
            repos_dir = (root / "repos").resolve()
            main = (repos_dir / name).resolve()
            if main == repos_dir or not main.is_relative_to(repos_dir):
                raise ValueError(f"fixture repo escapes repos dir: {name!r}")
            main.mkdir(parents=True, exist_ok=True)
            forge_host = "gitlab.com" if w.get("forge") == "gitlab" else "github.com"
            subprocess.run(["git", "init", "-q", "-b", "main", str(main)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(main), "remote", "add", "origin", f"https://{forge_host}/acme/{name}.git"],
                           check=True, capture_output=True)
            subprocess.run(["git", "-C", str(main), "-c", "user.name=uitest", "-c", "user.email=uitest@localhost",
                            "commit", "-q", "--allow-empty", "-m", "fixture"], check=True, capture_output=True)
            mains[name] = main
        branch = str(w.get("branch") or "").removeprefix("refs/heads/")
        valid = bool(branch) and branch != "@" and subprocess.run(
            ["git", "check-ref-format", "--branch", branch], capture_output=True
        ).returncode == 0
        branch = branch if valid else f"fixture-{i}"
        path.rmdir()
        subprocess.run(["git", "-C", str(mains[name]), "worktree", "add", "-q", "-b", branch, "--", str(path), "main"],
                       check=True, capture_output=True)
        path.mkdir(parents=True, exist_ok=True)  # a mocked git in a unit test does not create it
        real = str(path.resolve())
        ids[w["worktreeId"]] = real
        w.update(id=real, worktreeId=real, path=real, repoId=str(mains[name]), branch=branch)
        if isinstance(w.get("comment"), str) and w["comment"]:
            goals[real] = w["comment"]
    for row in rows:
        if row.get("id") in ids:
            real = ids[row["id"]]
            row["id"] = real
            row["path"] = real
    (home / "repos.json").write_text(json.dumps([str(p) for p in mains.values()]))
    (home / "goals.json").write_text(json.dumps(goals))
    (home / "imported.json").write_text("{}")


_GLAB_STUB_SRC = """#!/usr/bin/env python3
import json, sys, urllib.parse
from pathlib import Path

DATA = json.loads(Path(__DATA_PATH__).read_text())
args = sys.argv[1:]
if len(args) >= 2 and args[0] == "api":
    ep = args[-1]
    if ep == "user":
        print(json.dumps({"username": DATA.get("user", "uitest-user")}))
        sys.exit(0)
    sp = urllib.parse.urlsplit(ep)
    path = sp.path.lstrip("/")
    qs = urllib.parse.parse_qs(sp.query)
    if int((qs.get("page") or ["1"])[0]) > 1:
        print("[]")
        sys.exit(0)
    projs = DATA.get("projects") or {}
    if path == "merge_requests":
        out = [m for p in projs.values() for m in (p.get("mrs") or {}).values() if m.get("state") == "opened"]
        print(json.dumps(out))
        sys.exit(0)
    if path.startswith("projects/"):
        parts = path.split("/")
        proj = urllib.parse.unquote(parts[1]) if len(parts) > 1 else ""
        pd = projs.get(proj) or {}
        if parts[2:] == ["merge_requests"]:
            mrs = list((pd.get("mrs") or {}).values())
            st = (qs.get("state") or [""])[0]
            if st and st != "all":
                mrs = [m for m in mrs if m.get("state") == st]
            br = (qs.get("source_branch") or [""])[0]
            if br:
                mrs = [m for m in mrs if m.get("source_branch") == br]
            print(json.dumps(mrs))
            sys.exit(0)
        if len(parts) == 4 and parts[2] == "merge_requests":
            mr = (pd.get("mrs") or {}).get(parts[3])
            if mr is None:
                sys.stderr.write(f"404 Not Found: {ep}\\n")
                sys.exit(1)
            print(json.dumps(mr))
            sys.exit(0)
        if len(parts) == 5 and parts[2] == "merge_requests":
            iid, sub = parts[3], parts[4]
            if sub == "discussions":
                print(json.dumps((pd.get("discussions") or {}).get(iid, [])))
                sys.exit(0)
            if sub == "approvals":
                default_ap = {"approved_by": [], "approvals_required": 0, "approvals_left": 0, "user_can_approve": True}
                print(json.dumps((pd.get("approvals") or {}).get(iid, default_ap)))
                sys.exit(0)
            if sub == "blocks":
                print(json.dumps((pd.get("blocks") or {}).get(iid, [])))
                sys.exit(0)
        if len(parts) == 5 and parts[2] == "pipelines" and parts[4] == "jobs":
            jobs = (pd.get("jobs") or {}).get(parts[3], [])
            scopes = qs.get("scope[]") or []
            if scopes:
                jobs = [j for j in jobs if j.get("status") in scopes]
            print(json.dumps(jobs))
            sys.exit(0)
    print("[]")
    sys.exit(0)
if args and args[0] == "mr":
    print(json.dumps({"ok": True, "subcmd": args[1] if len(args) > 1 else ""}))
    sys.exit(0)
print("[]")
"""

_GH_STUB_SRC = """#!/usr/bin/env python3
import json, sys, urllib.parse
from pathlib import Path

DATA = json.loads(Path(__DATA_PATH__).read_text())
USER = DATA.get("user", "uitest-user")
REPOS = DATA.get("repos") or {}
args = sys.argv[1:]


def _opt(flag: str, default: str = "") -> str:
    for i, a in enumerate(args):
        if a == flag and i + 1 < len(args):
            return args[i + 1]
    return default


if args[:2] == ["api", "user"]:
    print(json.dumps({"login": USER}))
    sys.exit(0)
if args[:2] == ["api", "graphql"]:
    kv = {}
    for i, a in enumerate(args):
        if a in ("-F", "-f") and i + 1 < len(args) and "=" in args[i + 1]:
            k, v = args[i + 1].split("=", 1)
            kv[k] = v
    if "owner" in kv and "name" in kv and "n" in kv:
        rd = REPOS.get(f"{kv['owner']}/{kv['name']}") or {}
        pr = (rd.get("prs") or {}).get(str(kv["n"]))
        if pr is None:
            sys.stderr.write("Could not resolve to a PullRequest\\n")
            sys.exit(1)
        print(json.dumps({
            "data": {
                "viewer": {"login": USER},
                "repository": {
                    "defaultBranchRef": {"name": rd.get("default_branch", "main")},
                    "pullRequest": pr,
                },
            },
        }))
        sys.exit(0)
    print(json.dumps({"data": {"search": {"nodes": []}}}))
    sys.exit(0)
if args and args[0] == "api":
    ep = args[-1]
    sp = urllib.parse.urlsplit(ep)
    parts = sp.path.lstrip("/").split("/")
    if len(parts) >= 5 and parts[0] == "repos" and parts[3] == "rules":
        rd = REPOS.get(f"{parts[1]}/{parts[2]}") or {}
        req = int(rd.get("required_approvals") or 0)
        rules = [{"type": "pull_request", "parameters": {"required_approving_review_count": req}}] if req else []
        print(json.dumps([rules] if "--slurp" in args else rules))
        sys.exit(0)
    print("[]")
    sys.exit(0)
if args[:2] == ["pr", "list"]:
    repo = _opt("-R")
    st = _opt("--state", "open").lower()
    head = _opt("--head")
    lim = int(_opt("--limit", "500") or "500")
    prs = list(((REPOS.get(repo) or {}).get("prs") or {}).values())
    st_map = {"open": "OPEN", "closed": "CLOSED", "merged": "MERGED"}
    if st in st_map:
        prs = [p for p in prs if p.get("state") == st_map[st]]
    if head:
        prs = [p for p in prs if p.get("headRefName") == head]
    out = [{"number": p["number"], "headRefName": p["headRefName"], "closingIssuesReferences": []} for p in prs[:lim]]
    print(json.dumps(out))
    sys.exit(0)
if args and args[0] == "pr":
    print(json.dumps({"ok": True, "subcmd": args[1] if len(args) > 1 else ""}))
    sys.exit(0)
print("[]")
"""

_SSH_SHIM_SRC = """#!/usr/bin/env python3
import base64, os, re, shlex, signal, subprocess, sys, time
from pathlib import Path

LOCAL_HOME = __LOCAL_HOME__
REMOTE_HOME = __REMOTE_HOME__
REMOTE_HOST = __REMOTE_HOST__
TOGGLE = Path(__TOGGLE__)
COUNTER = Path(__COUNTER__)
BINDIR = __BINDIR__
ALLOWED = {REMOTE_HOST, "@" + REMOTE_HOST, "local", "@local"}
VAL_FLAGS = set("bcDEeFIiJLlmOopQRSWw")


def _parse_argv(argv: list[str]) -> tuple[str, str]:
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            i += 1
            break
        if not a.startswith("-") or a == "-":
            break
        if len(a) == 2 and a[1] in VAL_FLAGS:
            i += 2
            continue
        i += 1
    host = argv[i] if i < len(argv) else ""
    if "@" in host and not host.startswith("@"):
        host = host.rsplit("@", 1)[1]
    cmd = " ".join(argv[i + 1:]) if i + 1 < len(argv) else ""
    return host, cmd


def _mode() -> str:
    env_m = os.environ.get("GREENLIGHT_UITEST_SSH_MODE", "").strip().lower()
    if env_m:
        return env_m
    try:
        return TOGGLE.read_text().strip().lower() or "ok"
    except OSError:
        return "ok"


_REMOTE_SH_BOOTSTRAP = '_gl=$(printf %s "$1" | base64 -d 2>/dev/null || printf %s "$1" | base64 -D) && { shift; eval "$_gl"; }'


def _rewrite_remote(cmd: str, target_home: str, target_tmux: str) -> str:
    try:
        words = shlex.split(cmd) if cmd.startswith("exec /bin/sh -c ") else []
    except ValueError:
        words = []
    if len(words) == 6 and words[3] == _REMOTE_SH_BOOTSTRAP and words[4] == "gl":
        try:
            cmd = base64.b64decode(words[5], validate=True).decode("utf-8")
        except ValueError:
            pass
    # at the start, or after the app's version check (protocolGate), which goes before them
    pat = r"(^|; )(?:\\s*(?:GREENLIGHT_HOME|GREENLIGHT_TMUX_SOCKET)=(?:'[^']*'|\\"[^\\"]*\\"|\\S+))+"
    body = re.sub(pat, r"\\1", cmd).lstrip()
    # the pane's own `tmux -L SOCKET` too, and its recorder's `--socket SOCKET`: else its session lands on the Mac's server, where the remote's scripts never look
    was = re.escape(os.environ.get("GREENLIGHT_TMUX_SOCKET") or "gl-uitest")
    body = re.sub(rf"(tmux -L \\W*|--socket[^\\w/]+|GREENLIGHT_TMUX_SOCKET=\\W*){was}(?![\\w-])", lambda m: m[1] + target_tmux, body)
    if target_home == REMOTE_HOME and LOCAL_HOME in body:
        body = body.replace(LOCAL_HOME, REMOTE_HOME)
    return f"GREENLIGHT_HOME={shlex.quote(target_home)} GREENLIGHT_TMUX_SOCKET={shlex.quote(target_tmux)} {body}"


host, cmd = _parse_argv(sys.argv[1:])
if host not in ALLOWED:
    sys.stderr.write(f"ssh: uitest offline shim refuses non-fixture host {host!r}\\n")
    sys.exit(255)
mode = _mode()
if mode in ("exit255", "255", "error"):
    sys.stderr.write(f"ssh: connect to host {host} port 22: Operation timed out (uitest simulated 255)\\n")
    sys.exit(255)
if mode.startswith("flaky"):
    every = int(mode.split(":", 1)[1]) if ":" in mode else 2
    n = int(COUNTER.read_text().strip() or "0") + 1 if COUNTER.exists() else 1
    COUNTER.write_text(f"{n}\\n")
    if every > 0 and n % every == 0:
        sys.stderr.write(f"ssh: connect to host {host} port 22: Connection reset (uitest flaky #{n})\\n")
        sys.exit(255)
if mode == "hang" or mode.startswith("hang:"):
    secs = min(float(mode.split(":", 1)[1]) if ":" in mode else 60.0, 300.0)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    signal.signal(signal.SIGINT, lambda *_: sys.exit(130))
    time.sleep(max(0.0, secs))
    sys.exit(255)
is_local = host in ("local", "@local")
target_home = LOCAL_HOME if is_local else REMOTE_HOME
base_tmux = os.environ.get("GREENLIGHT_TMUX_SOCKET") or "gl-uitest"
target_tmux = base_tmux if is_local or base_tmux.endswith("-remote") else f"{base_tmux}-remote"
env = {
    **os.environ,
    "GREENLIGHT_HOME": target_home,
    "GREENLIGHT_HOST": "local" if is_local else REMOTE_HOST,
    "GREENLIGHT_HOME_REMOTE": REMOTE_HOME,
    "GREENLIGHT_TMUX_SOCKET": target_tmux,
    "PATH": f"{BINDIR}:{os.environ.get('PATH', '')}",
}
if not cmd:
    sys.exit(0)
rewritten = _rewrite_remote(cmd, target_home, target_tmux)
if mode == "drop_after_first":
    proc = subprocess.Popen(["/bin/sh", "-c", rewritten], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.stdout is not None:
        first = proc.stdout.readline()
        if first == b"greenlight-reply-starts\\n":  # the app's replyMark isn't the command's first line
            first += proc.stdout.readline()
        if first:
            sys.stdout.buffer.write(first)
            sys.stdout.buffer.flush()
    proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
    sys.stderr.write("ssh: connection reset by peer (uitest simulated drop)\\n")
    sys.exit(255)
os.execvpe("/bin/sh", ["/bin/sh", "-c", rewritten], env)
"""

_RICH_CLAUDE_SRC = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

TOGGLE = Path(__TOGGLE__)
args = sys.argv[1:]


def _mode() -> str:
    env_m = os.environ.get("GREENLIGHT_UITEST_HARNESS_MODE", "").strip().lower()
    if env_m:
        return env_m
    try:
        return TOGGLE.read_text().strip().lower() or "ok"
    except OSError:
        return "ok"


def _emit_stream(body: str) -> None:
    mode = _mode()
    is_quota = mode in ("quota", "rate_limit", "both_quota") or "uitest-quota" in body or "uitest-rate-limit" in body
    if is_quota:
        msg = "You've hit your 5-hour usage limit (429 Too Many Requests). Try again later."
        print(json.dumps({"type": "result", "subtype": "error", "is_error": True, "result": msg, "session_id": "uitest-rich-sid"}), flush=True)
        sys.stderr.write(f"Error: {msg}\\n")
        sys.exit(1)
    approved = any("Bash(git status --short)" in a for a in args)
    if (mode == "approval" or "uitest-approval" in body) and not approved:
        reply = "I need approval to run `git status --short` and check the release status endpoint."
        denials = [
            {"tool_name": "Bash", "tool_input": {"command": "git status --short"}},
            {"tool_name": "WebFetch", "tool_input": {"url": "https://example.com/status"}},
        ]
        print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": reply}]}}), flush=True)
        print(json.dumps({
            "type": "result", "subtype": "success", "is_error": False, "result": reply,
            "session_id": "uitest-rich-sid", "duration_ms": 42,
            "usage": {"input_tokens": 120, "output_tokens": 32}, "total_cost_usd": 0.001,
            "permission_denials": denials,
        }), flush=True)
        return
    if approved:
        reply = "Approved command ran cleanly (uitest rich-forge)."
    elif "uitest-table" in body:
        reply = "Stub Chief reply with a table.\\n\\n| MR | CI |\\n|---|---|\\n| !201 | running |\\n| !202 | failed |"
    else:
        reply = "Stub Chief reply (uitest rich-forge offline)."
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": reply}]}}), flush=True)
    print(json.dumps({
        "type": "result", "subtype": "success", "is_error": False, "result": reply,
        "session_id": "uitest-rich-sid", "duration_ms": 35,
        "usage": {"input_tokens": 110, "output_tokens": 24}, "total_cost_usd": 0.001,
        "permission_denials": [],
    }), flush=True)


if "--input-format" in args and "stream-json" in args:
    for _line in sys.stdin:
        if _line.strip():
            _emit_stream(_line)
    sys.exit(0)

body = ""
if not sys.stdin.isatty():
    try:
        body = sys.stdin.read()
    except OSError:
        body = ""

mode = _mode()
is_quota = mode in ("quota", "rate_limit", "both_quota") or "uitest-quota" in body or "uitest-rate-limit" in body
if "stream-json" in args:
    _emit_stream(body)
    sys.exit(0)

if is_quota:
    sys.stderr.write("Error: You've hit your 5-hour usage limit (429 Too Many Requests).\\n")
    sys.exit(1)
if "Return ONLY JSON" in body:
    layout = {
        "puck": {"widget": "bar", "props": {"done": 5, "total": 7, "label": "Lifecycle"}},
        "tiles": [
            {"widget": "stat", "title": "Approvals", "props": {"value": "1 / 1", "label": "Approved"}},
            {"widget": "bar", "title": "Checks", "props": {"done": 4, "total": 5, "label": "CI jobs"}},
            {"widget": "note", "title": "Next move", "props": {"text": "Rich-forge stub insight (uitest offline).", "tone": "info"}},
        ],
        "wide": {
            "widget": "list",
            "title": "Signals",
            "props": {
                "items": [
                    {"text": "Pipeline status verified", "detail": "offline rich-forge stub", "tone": "ok"},
                    {"text": "Review threads tracked", "detail": "2 unresolved on !203", "tone": "warn"},
                ],
            },
        },
    }
    reply = json.dumps(layout)
elif "JSON array of strings" in body:
    reply = json.dumps(["Approve and merge", "Hold for now", "Ask agent to rebase"])
else:
    reply = "Resolve threads & verify\\nAddress the two open review threads and re-run the test suite."
print(json.dumps({"type": "result", "is_error": False, "result": reply}) if "json" in args else reply)
"""

_RICH_CODEX_SRC = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

TOGGLE = Path(__TOGGLE__)
body = ""
if not sys.stdin.isatty():
    try:
        body = sys.stdin.read()
    except OSError:
        body = ""
mode = os.environ.get("GREENLIGHT_UITEST_HARNESS_MODE", "").strip().lower()
if not mode:
    try:
        mode = TOGGLE.read_text().strip().lower() or "ok"
    except OSError:
        mode = "ok"
if mode in ("codex_quota", "both_quota") or "uitest-codex-quota" in body:
    sys.stderr.write("429 Too Many Requests: You've hit your weekly usage limit.\\n")
    sys.exit(1)
if "usage cap" in body or "configured fallback" in body:
    reply = "Stub Codex fallback reply after primary quota cap (uitest rich-forge offline)."
else:
    reply = "Stub Codex reply (uitest rich-forge offline)."
print(json.dumps({"type": "thread.started", "thread_id": "uitest-codex-thread"}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": reply}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 42, "output_tokens": 18}}))
"""


def _write_glab_stub(bindir: Path, data_path: Path) -> Path:
    """Install a deterministic offline Python `glab` stub backed by a JSON dataset inside the tempdir."""
    stub = bindir / "glab"
    stub.write_text(_GLAB_STUB_SRC.replace("__DATA_PATH__", repr(str(data_path))))
    stub.chmod(0o755)
    return stub


def _write_gh_stub(bindir: Path, data_path: Path) -> Path:
    """Install a deterministic offline Python `gh` stub backed by a JSON dataset inside the tempdir."""
    stub = bindir / "gh"
    stub.write_text(_GH_STUB_SRC.replace("__DATA_PATH__", repr(str(data_path))))
    stub.chmod(0o755)
    return stub


def _install_ssh_shim(root: Path, bindir: Path, home: Path, remote_home: Path) -> Path:
    """Install a 100% offline `ssh` shim routing remote commands to `remote_home` with error/hang toggles."""
    toggle = root / SSH_TOGGLE_NAME
    toggle.write_text("ok\n")
    counter = root / "ssh-counter"
    shim = bindir / "ssh"
    src = (
        _SSH_SHIM_SRC
        .replace("__LOCAL_HOME__", repr(str(home)))
        .replace("__REMOTE_HOME__", repr(str(remote_home)))
        .replace("__REMOTE_HOST__", repr(DUAL_HOST_REMOTE))
        .replace("__TOGGLE__", repr(str(toggle)))
        .replace("__COUNTER__", repr(str(counter)))
        .replace("__BINDIR__", repr(str(bindir)))
    )
    shim.write_text(src)
    shim.chmod(0o755)
    return shim


def _install_rich_harnesses(root: Path, bindir: Path) -> Path:
    """Install approval-, quota-fallback-, and Insights-aware offline `claude`/`codex` stubs."""
    toggle = root / HARNESS_TOGGLE_NAME
    toggle.write_text("ok\n")
    for name, tmpl in (("claude", _RICH_CLAUDE_SRC), ("codex", _RICH_CODEX_SRC)):
        p = bindir / name
        p.write_text(tmpl.replace("__TOGGLE__", repr(str(toggle))))
        p.chmod(0o755)
    return toggle


def _gl_mr(
    proj: str, iid: int, branch: str, title: str, *,
    state: str = "opened", draft: bool = False, pipeline: str = "success",
    conflicts: bool = False, status: str = "mergeable", resolved: bool = True,
    pipe_id: int | None = None,
) -> dict[str, Any]:
    """Build a GitLab MR payload matching `greenlight.mr_details()`."""
    return {
        "iid": iid,
        "web_url": f"https://example.invalid/{proj}/-/merge_requests/{iid}",
        "title": title,
        "description": f"Offline uitest fixture MR !{iid} for {branch}.",
        "state": state,
        "draft": draft,
        "updated_at": "2026-11-29T20:00:00Z",
        "author": {"username": "uitest-user", "avatar_url": ""},
        "has_conflicts": conflicts,
        "assignees": [{"username": "uitest-user", "avatar_url": ""}],
        "reviewers": [{"username": "reviewer-alex"}],
        "milestone": None,
        "labels": ["uitest"],
        "head_pipeline": {
            "id": pipe_id or (9000 + iid),
            "status": pipeline,
            "web_url": f"https://example.invalid/{proj}/-/pipelines/{pipe_id or (9000 + iid)}",
        },
        "detailed_merge_status": status,
        "blocking_discussions_resolved": resolved,
        "source_branch": branch,
        "target_branch": "main",
        "sha": f"{iid:040x}",
    }


def _gh_pr_node(
    proj: str, number: int, branch: str, title: str, *,
    state: str = "OPEN", draft: bool = False, rollup: str = "SUCCESS",
    mergeable: str = "MERGEABLE", merge_status: str = "CLEAN",
    decision: str = "APPROVED", approved: bool = False, base: str = "main",
) -> dict[str, Any]:
    """Build a GitHub GraphQL pullRequest node matching `greenlight.GH_PR_QUERY`."""
    reviews = [{"state": "APPROVED", "author": {"login": "reviewer-sam"}}] if approved else []
    check_status = "IN_PROGRESS" if rollup == "PENDING" else "COMPLETED"
    conclusion = None if rollup == "PENDING" else ("FAILURE" if rollup == "FAILURE" else "SUCCESS")
    return {
        "number": number,
        "url": f"https://example.invalid/{proj}/pull/{number}",
        "title": title,
        "body": f"Offline uitest fixture PR #{number} for {branch}.",
        "state": state,
        "isDraft": draft,
        "updatedAt": "2026-11-29T20:00:00Z",
        "author": {"login": "uitest-user", "avatarUrl": ""},
        "headRefName": branch,
        "headRefOid": f"{number:040x}",
        "baseRefName": base,
        "baseRef": {"branchProtectionRule": {"requiredApprovingReviewCount": 1}},
        "mergeable": mergeable,
        "mergeStateStatus": merge_status,
        "reviewDecision": decision,
        "labels": {"nodes": [{"name": "uitest"}]},
        "milestone": None,
        "assignees": {"nodes": [{"login": "uitest-user", "avatarUrl": ""}]},
        "reviewRequests": {"nodes": [] if approved else [{"requestedReviewer": {"login": "reviewer-sam"}}]},
        "latestOpinionatedReviews": {"nodes": reviews},
        "myReviews": {"nodes": []},
        "reviewThreads": {"nodes": []},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {
            "state": rollup,
            "contexts": {"nodes": [{
                "__typename": "CheckRun",
                "name": "ci/test",
                "status": check_status,
                "conclusion": conclusion,
                "detailsUrl": f"https://example.invalid/{proj}/checks/{number}",
                "checkSuite": {"workflowRun": {"workflow": {"name": "CI"}}},
            }]},
        }}}]},
    }


def _dual_host_glab_data() -> dict[str, Any]:
    """Offline GitLab dataset for `dual-host` with overlapping `!42` across local vs remote repos."""
    ap_ok = {"approved_by": [{"user": {"username": "reviewer-alex"}}], "approvals_required": 1, "approvals_left": 0, "user_can_approve": False}
    ap_none = {"approved_by": [], "approvals_required": 1, "approvals_left": 1, "user_can_approve": False}
    return {
        "user": "uitest-user",
        "projects": {
            "acme/widgets": {
                "mrs": {
                    "42": _gl_mr("acme/widgets", 42, "local-auth", "Fix local OAuth refresh", status="mergeable"),
                    "91": _gl_mr("acme/widgets", 91, "remote-sync-worker", "Sync worker batching", status="mergeable"),
                },
                "approvals": {"42": ap_ok, "91": ap_ok},
                "discussions": {},
                "jobs": {},
            },
            "acme/desktop": {
                "mrs": {
                    "88": _gl_mr("acme/desktop", 88, "local-mac-ui", "Polish Mac window bar layout",
                                 pipeline="running", status="ci_still_running"),
                },
                "approvals": {"88": ap_none},
                "discussions": {},
                "jobs": {},
            },
            "acme/payments": {
                "mrs": {
                    "42": _gl_mr("acme/payments", 42, "remote-payments", "Fix ledger settlement retry",
                                 pipeline="failed", status="ci_must_pass", pipe_id=9420),
                    "92": _gl_mr("acme/payments", 92, "remote-grouped-check", "Coordinate grouped schema migration",
                                 status="mergeable"),
                },
                "approvals": {"42": ap_none, "92": ap_ok},
                "discussions": {},
                "jobs": {"9420": [{"name": "settlement-test", "stage": "test", "status": "failed",
                                   "allow_failure": False, "web_url": "https://example.invalid/acme/payments/-/jobs/94201"}]},
            },
        },
    }


def _dual_host_spec(
    local_wsdir: Path, remote_wsdir: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Build divergent local (`@local`) and remote (`@uitest-remote`) worktrees + rows with overlapping MR `!42`."""
    l_auth, l_mac = str(local_wsdir / "local-auth"), str(local_wsdir / "local-mac-ui")
    r_pay = str(remote_wsdir / "remote-payments")
    r_sync = str(remote_wsdir / "remote-sync-worker")
    r_grp = str(remote_wsdir / "remote-grouped-check")
    for p in (l_auth, l_mac, r_pay, r_sync, r_grp):
        Path(p).mkdir(parents=True, exist_ok=True)
    local_wts = [
        {"worktreeId": "wt-local-auth", "displayName": "local-auth", "path": l_auth, "repo": "widgets",
         "forge": "gitlab", "branch": "local-auth", "comment": "@local Fix local OAuth refresh and merge !42",
         "agents": [{"state": "waiting", "agentType": "claude", "lastAssistantMessage": "Ready to merge local !42?"}]},
        {"worktreeId": "wt-local-mac", "displayName": "local-mac-ui", "path": l_mac, "repo": "desktop",
         "forge": "gitlab", "branch": "local-mac-ui", "comment": "@local Polish Mac window bar layout !88",
         "agents": [{"state": "working", "agentType": "codex", "toolName": "Bash", "toolInput": "make typecheck", "lastAssistantMessage": "Checking Swift types"}]},
    ]
    local_rows = [
        {"id": "wt-local-auth", "name": "local-auth", "path": l_auth, "project": "acme/widgets", "forge": "gitlab",
         "host": "@local", "goal": "@local Fix local OAuth refresh and merge !42", "branch": "local-auth",
         "agent": {"state": "waiting", "type": "claude", "last": "Ready to merge local !42?", "since": 1700000000000},
         "mr": {"iid": 42, "ref": "!42", "forge": "gitlab", "title": "Fix local OAuth refresh", "state": "opened",
                "pipeline": "success", "mergeable": True, "web_url": "https://example.invalid/acme/widgets/-/merge_requests/42"},
         "next": {"step": "merge", "owner": "me", "action": "agent is waiting on you: Ready to merge local !42?", "cmd": []}},
        {"id": "wt-local-mac", "name": "local-mac-ui", "path": l_mac, "project": "acme/desktop", "forge": "gitlab",
         "host": "@local", "goal": "@local Polish Mac window bar layout !88", "branch": "local-mac-ui",
         "agent": {"state": "working", "type": "codex", "tool": "Bash", "input": "make typecheck", "last": "Checking Swift types", "since": 1700000000000},
         "mr": {"iid": 88, "ref": "!88", "forge": "gitlab", "title": "Polish Mac window bar layout", "state": "opened",
                "pipeline": "running", "web_url": "https://example.invalid/acme/desktop/-/merge_requests/88"},
         "next": {"step": "ci_green", "owner": "ci", "action": "pipeline running", "cmd": []}},
    ]
    remote_wts = [
        {"worktreeId": "wt-rem-pay", "displayName": "remote-payments", "path": r_pay, "repo": "payments",
         "forge": "gitlab", "branch": "remote-payments", "comment": f"@{DUAL_HOST_REMOTE} Fix ledger settlement retry !42",
         "agents": [{"state": "waiting", "agentType": "claude", "lastAssistantMessage": "Retry failed settlement test on remote?"}]},
        {"worktreeId": "wt-rem-sync", "displayName": "remote-sync-worker", "path": r_sync, "repo": "widgets",
         "forge": "gitlab", "branch": "remote-sync-worker", "comment": f"@{DUAL_HOST_REMOTE} Sync worker batching !91",
         "agents": [{"state": "done", "agentType": "codex", "lastAssistantMessage": "Batching verified."}]},
        {"worktreeId": "wt-rem-grp", "displayName": "remote-grouped-check", "path": r_grp, "repo": "payments",
         "forge": "gitlab", "branch": "remote-grouped-check", "comment": f"@{DUAL_HOST_REMOTE} Coordinate grouped schema migration !92",
         "agents": [{"state": "waiting", "agentType": "claude", "lastAssistantMessage": "Proceed with coordinated migration?"}]},
    ]
    remote_rows = [
        {"id": "wt-rem-pay", "name": "remote-payments", "path": r_pay, "project": "acme/payments", "forge": "gitlab",
         "host": f"@{DUAL_HOST_REMOTE}", "goal": f"@{DUAL_HOST_REMOTE} Fix ledger settlement retry !42", "branch": "remote-payments",
         "agent": {"state": "waiting", "type": "claude", "last": "Retry failed settlement test on remote?", "since": 1700000000000},
         "mr": {"iid": 42, "ref": "!42", "forge": "gitlab", "title": "Fix ledger settlement retry", "state": "opened",
                "pipeline": "failed", "web_url": "https://example.invalid/acme/payments/-/merge_requests/42"},
         "next": {"step": "ci_green", "owner": "me", "action": "agent is waiting on you: Retry failed settlement test on remote?", "cmd": []}},
        {"id": "wt-rem-sync", "name": "remote-sync-worker", "path": r_sync, "project": "acme/widgets", "forge": "gitlab",
         "host": f"@{DUAL_HOST_REMOTE}", "goal": f"@{DUAL_HOST_REMOTE} Sync worker batching !91", "branch": "remote-sync-worker",
         "agent": {"state": "done", "type": "codex", "last": "Batching verified.", "since": 1700000000000},
         "mr": {"iid": 91, "ref": "!91", "forge": "gitlab", "title": "Sync worker batching", "state": "opened",
                "pipeline": "success", "approvals": 1, "approvals_required": 1, "mergeable": True,
                "web_url": "https://example.invalid/acme/widgets/-/merge_requests/91"},
         "next": {"step": "merge", "owner": "greenlight", "action": "merge (approved)", "cmd": []}},
        {"id": "wt-rem-grp", "name": "remote-grouped-check", "path": r_grp, "project": "acme/payments", "forge": "gitlab",
         "host": f"@{DUAL_HOST_REMOTE}", "goal": f"@{DUAL_HOST_REMOTE} Coordinate grouped schema migration !92", "branch": "remote-grouped-check",
         "agent": {"state": "waiting", "type": "claude", "last": "Proceed with coordinated migration?", "since": 1700000000000},
         "mr": {"iid": 92, "ref": "!92", "forge": "gitlab", "title": "Coordinate grouped schema migration", "state": "opened",
                "pipeline": "success", "mergeable": True, "web_url": "https://example.invalid/acme/payments/-/merge_requests/92"},
         "next": {"step": "merge", "owner": "me", "action": "grouped migration decision waiting", "cmd": []}},
    ]
    return local_wts, local_rows, remote_wts, remote_rows


def _seed_dual_host_outbox(target_home: Path) -> None:
    """Seed a realistic grouped `@` question in `outbox.jsonl`, `pinged.json`, and `decisions.jsonl` (after `last.json`)."""
    now = int(time.time())
    key = "@dual-host-sync"
    ws_names = ["local-auth", "remote-grouped-check"]
    text = (
        f"Both @local local-auth (!42) and @{DUAL_HOST_REMOTE} remote-grouped-check (!92) touch auth tokens. "
        "Merge order?\nOptions: Merge local first | Merge remote first | Hold both"
    )
    ev = {"ts": now, "key": key, "ws": ws_names, "text": text, "kind": "merge"}
    (target_home / "outbox.jsonl").write_text(json.dumps(ev) + "\n")
    (target_home / "pinged.json").write_text(json.dumps({key: now}))
    # the record through decisions.asked in that home, so it has every field its readers index (a handwritten one lacked
    # answer/closed/via, and is_open raised KeyError on a clean launch); its situations come from that home's last.json
    code = "import sys, decisions; decisions.asked(sys.argv[1], key=sys.argv[2], ws=sys.argv[3:], kind='merge')"
    out = subprocess.run([sys.executable, "-c", code, text, key, *ws_names], cwd=Path(__file__).resolve().parent,
                         env={**os.environ, "GREENLIGHT_HOME": str(target_home)}, capture_output=True, text=True, timeout=30)
    if out.returncode:
        raise RuntimeError(f"seeding {target_home}/decisions.jsonl failed: {out.stderr}")


def _setup_dual_host(
    root: Path, home: Path, bindir: Path, wsdir: Path, cfg: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build isolated local + remote homes, git worktrees, offline `ssh` shim, and `dual-host.json`."""
    remote_home = root / "home-remote"
    remote_root = root / "remote"
    remote_wsdir = remote_root / "worktrees"
    for d in (remote_home, remote_root, remote_wsdir):
        d.mkdir(parents=True, exist_ok=True)
    local_wts, local_rows, remote_wts, remote_rows = _dual_host_spec(wsdir, remote_wsdir)
    (remote_home / "config.json").write_text(json.dumps(cfg))
    _native_worktrees(remote_root, remote_home, remote_wts, remote_rows)
    (remote_home / "last.json").write_text(json.dumps({"ts": int(time.time()), "rows": remote_rows}))
    _seed_dual_host_outbox(remote_home)

    glab_data = root / "dual-host-glab.json"
    glab_data.write_text(json.dumps(_dual_host_glab_data()))
    _write_glab_stub(bindir, glab_data)
    (bindir / "gh").write_text("#!/bin/sh\necho '[]'\n")
    (bindir / "gh").chmod(0o755)
    shim = _install_ssh_shim(root, bindir, home, remote_home)

    meta = {
        "local_home": str(home),
        "remote_home": str(remote_home),
        "remote_host": DUAL_HOST_REMOTE,
        "local_prefix": "@local",
        "remote_prefix": f"@{DUAL_HOST_REMOTE}",
        "ssh_bin": str(shim),
        "ssh_toggle": str(root / SSH_TOGGLE_NAME),
        "grouped_question_key": "@dual-host-sync",
        "overlapping_mr_ref": "!42",
        "local_workspaces": [r["name"] for r in local_rows],
        "remote_workspaces": [r["name"] for r in remote_rows],
    }
    (root / "dual-host.json").write_text(json.dumps(meta, indent=2))
    return local_wts, local_rows


def _rich_forge_glab_data() -> dict[str, Any]:
    """Offline GitLab dataset covering draft+running, failed CI, unresolved threads, and approved+ready."""
    ap_none = {"approved_by": [], "approvals_required": 1, "approvals_left": 1, "user_can_approve": False}
    ap_ok = {"approved_by": [{"user": {"username": "reviewer-alex"}}], "approvals_required": 1, "approvals_left": 0, "user_can_approve": False}
    disc_203 = [
        {"id": "d-203-1", "notes": [{"resolvable": True, "resolved": False, "author": {"username": "reviewer-alex", "login": "reviewer-alex"},
                                     "body": "Guard empty expiry before parsing.", "created_at": "2026-11-29T19:30:00Z",
                                     "position": {"new_path": "scripts/token.py", "new_line": 44, "head_sha": f"{203:040x}"}}]},
        {"id": "d-203-2", "notes": [{"resolvable": True, "resolved": False, "author": {"username": "reviewer-alex", "login": "reviewer-alex"},
                                     "body": "Add negative-offset unit test.", "created_at": "2026-11-29T19:35:00Z",
                                     "position": {"new_path": "tests/test_token.py", "new_line": 88, "head_sha": f"{203:040x}"}}]},
    ]
    return {
        "user": "uitest-user",
        "projects": {
            "acme/glab-core": {
                "mrs": {
                    "201": _gl_mr("acme/glab-core", 201, "feat/draft-ci", "Streaming retry metrics",
                                  draft=True, pipeline="running", status="draft_status", pipe_id=9201),
                    "202": _gl_mr("acme/glab-core", 202, "fix/ci-failed", "Fix flaky ledger timeout test",
                                  pipeline="failed", status="ci_must_pass", pipe_id=9202),
                    "203": _gl_mr("acme/glab-core", 203, "fix/review-threads", "Harden token parser",
                                  pipeline="success", status="discussions_not_resolved", resolved=False, pipe_id=9203),
                    "204": _gl_mr("acme/glab-core", 204, "feat/ready-merge", "Cache compaction v2",
                                  pipeline="success", status="mergeable", pipe_id=9204),
                },
                "discussions": {"203": disc_203},
                "approvals": {"201": ap_none, "202": ap_none, "203": ap_none, "204": ap_ok},
                "jobs": {"9202": [{"name": "unit-tests", "stage": "test", "status": "failed",
                                   "allow_failure": False, "web_url": "https://example.invalid/acme/glab-core/-/jobs/92021"}]},
            },
        },
    }


def _rich_forge_gh_data() -> dict[str, Any]:
    """Offline GitHub dataset covering held+approved, conflicts, merged-with-stale-workspace, and parked draft."""
    return {
        "user": "uitest-user",
        "repos": {
            "acme/gh-web": {
                "default_branch": "main",
                "required_approvals": 1,
                "prs": {
                    "301": _gh_pr_node("acme/gh-web", 301, "feat/held-release", "Schema v2 migration",
                                       rollup="SUCCESS", mergeable="MERGEABLE", merge_status="CLEAN", decision="APPROVED", approved=True),
                    "302": _gh_pr_node("acme/gh-web", 302, "fix/rebase-conflicts", "Rebase API rate limiter",
                                       rollup="SUCCESS", mergeable="CONFLICTING", merge_status="DIRTY", decision="REVIEW_REQUIRED"),
                    "303": _gh_pr_node("acme/gh-web", 303, "feat/merged-stale", "Migrate telemetry exporter",
                                       state="MERGED", rollup="SUCCESS", mergeable="MERGEABLE", merge_status="CLEAN", decision="APPROVED", approved=True),
                    "304": _gh_pr_node("acme/gh-web", 304, "feat/parked-exp", "Experimental theme switcher",
                                       draft=True, rollup="SUCCESS", mergeable="MERGEABLE", merge_status="BLOCKED", decision="REVIEW_REQUIRED"),
                    "305": _gh_pr_node("acme/gh-web", 305, "feat/stacked-top", "Theme tokens", base="feat/parked-exp",
                                       rollup="SUCCESS", mergeable="MERGEABLE", merge_status="CLEAN", decision="APPROVED", approved=True),
                },
            },
        },
    }


def _rich_forge_spec(wsdir: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build 9 multi-state workspaces covering all lifestages: needs_you, waiting, working, ready, merged, parked, held, auto_parked."""
    specs: list[tuple[str, str, str, str, str, dict[str, Any], dict[str, Any], dict[str, Any]]] = [
        ("rf-draft-ci", "glab-core", "gitlab", "feat/draft-ci", "Streaming retry metrics (keep draft while tuning)",
         {"state": "idle", "type": "claude", "last": "Draft MR !201 opened; CI running."},
         {"iid": 201, "ref": "!201", "forge": "gitlab", "title": "Streaming retry metrics", "state": "opened", "draft": True,
          "pipeline": "running", "web_url": "https://example.invalid/acme/glab-core/-/merge_requests/201"},
         {"step": "ci_green", "owner": "ci", "action": "pipeline running", "cmd": []}),
        ("rf-ci-failed", "glab-core", "gitlab", "fix/ci-failed", "Fix flaky ledger timeout test in !202",
         {"state": "working", "type": "codex", "tool": "Bash", "input": "pytest -q", "last": "Fixing failing unit-tests job"},
         {"iid": 202, "ref": "!202", "forge": "gitlab", "title": "Fix flaky ledger timeout test", "state": "opened",
          "pipeline": "failed", "failed_jobs": [{"name": "unit-tests", "stage": "test"}],
          "web_url": "https://example.invalid/acme/glab-core/-/merge_requests/202"},
         {"step": "ci_green", "owner": "working", "action": "Fix CI (pipeline failed)", "cmd": []}),
        ("rf-threads-needs", "glab-core", "gitlab", "fix/review-threads", "Address review feedback on token parser !203",
         {"state": "waiting", "type": "claude", "last": "Keep backward-compat alias for legacy token format?",
          "asking": {"text": "Keep backward-compat alias for legacy token format?", "options": ["Keep alias", "Drop alias"]}},
         {"iid": 203, "ref": "!203", "forge": "gitlab", "title": "Harden token parser", "state": "opened",
          "pipeline": "success", "threads": 2, "web_url": "https://example.invalid/acme/glab-core/-/merge_requests/203"},
         {"step": "threads", "owner": "me", "action": "agent is waiting on you: Keep backward-compat alias?", "cmd": []}),
        ("rf-ready-approved", "glab-core", "gitlab", "feat/ready-merge", "Ship approved cache compaction !204",
         {"state": "done", "type": "claude", "last": "All checks green and approved by reviewer-alex."},
         {"iid": 204, "ref": "!204", "forge": "gitlab", "title": "Cache compaction v2", "state": "opened",
          "pipeline": "success", "approvals": 1, "approvals_required": 1, "approved_by": ["reviewer-alex"],
          "mergeable": True, "web_url": "https://example.invalid/acme/glab-core/-/merge_requests/204"},
         {"step": "merge", "owner": "greenlight", "action": "merge (approved)", "cmd": []}),
        ("rf-held-approved", "gh-web", "github", "feat/held-release", "Ship schema v2 migration #301 (hold - wait for maintenance window)",
         {"state": "done", "type": "claude", "last": "Approved and mergeable; held per goal."},
         {"iid": 301, "ref": "#301", "forge": "github", "title": "Schema v2 migration", "state": "opened",
          "pipeline": "success", "approvals": 1, "approvals_required": 1, "approved_by": ["reviewer-sam"],
          "mergeable": True, "web_url": "https://example.invalid/acme/gh-web/pull/301"},
         {"step": "merge", "owner": "me", "action": "mergeable, but the goal says hold: merge now?", "cmd": []}),
        ("rf-conflicts", "gh-web", "github", "fix/rebase-conflicts", "Rebase API rate limiter onto main #302",
         {"state": "idle", "type": "codex", "last": "Merge conflict in rate_limiter.py"},
         {"iid": 302, "ref": "#302", "forge": "github", "title": "Rebase API rate limiter", "state": "opened",
          "pipeline": "success", "conflicts": True, "web_url": "https://example.invalid/acme/gh-web/pull/302"},
         {"step": "no_conflicts", "owner": "agent", "action": "Rebase Branch (merge conflicts)", "cmd": []}),
        ("rf-merged-stale", "gh-web", "github", "feat/merged-stale", "Migrate telemetry exporter #303",
         {"state": "done", "type": "claude", "last": "PR #303 merged; worktree ready for cleanup."},
         {"iid": 303, "ref": "#303", "forge": "github", "title": "Migrate telemetry exporter", "state": "merged",
          "pipeline": "success", "web_url": "https://example.invalid/acme/gh-web/pull/303"},
         {"step": "done", "owner": "done", "action": "MR merged: cleanup.py removes it", "cmd": []}),
        ("rf-parked-draft", "gh-web", "github", "feat/parked-exp", "Explore experimental theme switcher #304 (parked)",
         {"state": "idle", "type": "claude", "last": "Parked until next milestone."},
         {"iid": 304, "ref": "#304", "forge": "github", "title": "Experimental theme switcher", "state": "opened",
          "draft": True, "pipeline": "success", "web_url": "https://example.invalid/acme/gh-web/pull/304"},
         {"step": "parked", "owner": "parked", "action": "parked until you unpark it", "hidden": True, "cmd": []}),
        ("rf-stacked-waits", "gh-web", "github", "feat/stacked-top", "Theme tokens on top of #304",
         {"state": "idle", "type": "claude", "last": "Stacked on #304; waits for it to merge."},
         {"iid": 305, "ref": "#305", "forge": "github", "title": "Theme tokens", "state": "opened", "target_branch": "feat/parked-exp",
          "pipeline": "success", "approvals": 1, "approvals_required": 1, "approved_by": ["reviewer-sam"],
          "mergeable": True, "web_url": "https://example.invalid/acme/gh-web/pull/305"},
         {"step": "merge", "owner": "dependency", "action": "targets feat/parked-exp: waiting on #304 to merge first", "cmd": []}),
    ]
    worktrees: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    for i, (name, repo, forge, branch, goal, ag, mr, nxt) in enumerate(specs):
        ws_path = str(wsdir / name)
        Path(ws_path).mkdir(exist_ok=True)
        wid = f"wt-rf-{i:02d}"
        worktrees.append({
            "worktreeId": wid, "displayName": name, "path": ws_path, "repo": repo, "forge": forge,
            "branch": branch, "comment": goal,
            "agents": [{"state": ag["state"], "agentType": ag["type"], "lastAssistantMessage": ag["last"],
                        **({"toolName": ag["tool"], "toolInput": ag["input"]} if "tool" in ag else {})}],
        })
        rows.append({
            "id": wid, "name": name, "path": ws_path, "project": f"acme/{repo}", "forge": forge,
            "goal": goal, "branch": branch,
            "agent": {**ag, "since": 1700000000000 + i * 60000},
            "mr": mr, "next": nxt,
        })
    return worktrees, rows


def _setup_rich_forge(
    root: Path, bindir: Path, wsdir: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Install offline multi-state GitLab/GitHub stubs, approval/quota harnesses, and `rich-forge.json`."""
    worktrees, rows = _rich_forge_spec(wsdir)
    glab_data = root / "rich-forge-glab.json"
    gh_data = root / "rich-forge-gh.json"
    glab_data.write_text(json.dumps(_rich_forge_glab_data()))
    gh_data.write_text(json.dumps(_rich_forge_gh_data()))
    _write_glab_stub(bindir, glab_data)
    _write_gh_stub(bindir, gh_data)
    toggle = _install_rich_harnesses(root, bindir)
    meta = {
        "harness_toggle": str(toggle),
        "glab_data": str(glab_data),
        "gh_data": str(gh_data),
        "lifestages": {
            "needs_you": "rf-threads-needs",
            "waiting": "rf-draft-ci",
            "working": "rf-ci-failed",
            "ready": "rf-ready-approved",
            "merged": "rf-merged-stale",
            "parked": "rf-parked-draft",
            "auto_parked": "rf-stacked-waits",
            "held": "rf-held-approved",
        },
        "workspaces": [r["name"] for r in rows],
    }
    (root / "rich-forge.json").write_text(json.dumps(meta, indent=2))
    return worktrees, rows


def _make_fixture(root: Path, fixture: str):
    root = Path(root).resolve()
    home = root / "home"
    bindir = root / "bin"
    webdir = root / "web"
    wsdir = root / "worktrees"
    for d in (home, bindir, webdir, wsdir):
        d.mkdir(parents=True, exist_ok=True)

    # Copy bundled HTML pages & ghostty-web.js side by side so terminal.html finds ghostty-web.js
    for name in ("dashboard.html", "terminal.html", "stage.html"):
        shutil.copy2(ROOT / "app" / name, webdir / name)
    shutil.copy2(ROOT / "app" / "vendor" / "ghostty-web.js", webdir / "ghostty-web.js")

    _install_stub_harnesses(bindir)
    stub_harnesses = {n: {"bin": str(bindir / n)} for n in ("claude", "codex", "gemini", "opencode", "pi", "agy")}
    cfg: dict[str, Any] = {
        "me": "uitest-user",
        "agents": ["claude", "codex"],
        "llm_harness": "claude",
        "harnesses": stub_harnesses,
    }
    if fixture == "dual-host":
        worktrees, rows = _setup_dual_host(root, home, bindir, wsdir, cfg)
    elif fixture == "rich-forge":
        worktrees, rows = _setup_rich_forge(root, bindir, wsdir)
    elif fixture == "empty":
        worktrees, rows = [], []
    elif fixture == "adversarial":
        xss = '"><img src=x onerror="window.__pwned=1">'
        ws_path = str(wsdir / f"xss-{xss}")
        Path(ws_path).mkdir(exist_ok=True)
        worktrees = [{
            "worktreeId": "wt-xss", "displayName": f"xss-{xss}", "path": ws_path,
            "repo": "widgets", "branch": f"feat/{xss}", "comment": f"Test {xss}",
            "agents": [{"state": "waiting", "agentType": "claude", "lastAssistantMessage": xss}],
        }]
        rows = [{
            "id": "wt-xss", "name": f"xss-{xss}", "path": ws_path, "project": "acme/widgets",
            "goal": f"Test {xss}", "branch": f"feat/{xss}",
            "agent": {"state": "waiting", "type": "claude", "last": xss, "since": 1700000000000},
            "mr": {"ref": "!99", "title": xss, "state": "opened", "web_url": "https://example.invalid/mr/99"},
            "next": {"step": "review", "owner": "me", "action": xss, "cmd": []},
        }]
    elif fixture in ("scale", "stack"):  # stack: scale's first 6, none parked: after a scan, a stack of 4, a working hex, one asking
        repos = ("widgets", "payments", "infra", "console")
        states = ("waiting", "working", "finished", "idle", "rate_limited")
        steps = ("review", "ci", "merge", "draft", "address", "deploy")
        pipes = ("passed", "running", "failed", "pending")
        worktrees, rows = [], []
        for i in range(50 if fixture == "scale" else 6):
            repo = repos[i % len(repos)]
            st = states[i % len(states)]
            step = steps[i % len(steps)]
            pipe = pipes[i % len(pipes)]
            name = f"ws-{repo}-{i:02d}"
            ws_path = str(wsdir / name)
            Path(ws_path).mkdir(exist_ok=True)
            agent_type = "claude" if i % 2 == 0 else "codex"
            last_msg = f"Completed step {step} on {name}; " + ("checking edge cases and logs. " * ((i % 4) + 1))
            goal = f"Ship {name} and merge !{100 + i}" + (" (parked)" if i % 11 == 0 and fixture == "scale" else "")
            worktrees.append({
                "worktreeId": f"wt-{i:02d}", "displayName": name, "path": ws_path,
                "repo": repo, "branch": f"feat/{name}", "comment": goal,
                "agents": [{"state": st, "agentType": agent_type, "lastAssistantMessage": last_msg}],
            })
            rows.append({
                "id": f"wt-{i:02d}", "name": name, "path": ws_path, "project": f"acme/{repo}",
                "goal": goal,
                "branch": f"feat/{name}",
                "agent": {"state": st, "type": agent_type, "last": last_msg, "since": 1700000000000 + i * 60000},
                "mr": {"ref": f"!{100 + i}", "title": f"Change {i:02d}: {name}", "state": "opened",
                       "pipeline": pipe, "draft": step == "draft", "web_url": f"https://example.invalid/mr/{100 + i}"},
                "next": {"step": step, "owner": "me" if i % 3 == 0 else "agent",
                         "action": f"Handle {step} for !{100 + i}", "cmd": []},
            })
    elif fixture == "corrupt":
        rtl_name = "rtl-\u202e-test-\U0001f680-" + ("x" * 90)
        ws_ok = str(wsdir / rtl_name)
        Path(ws_ok).mkdir(exist_ok=True)
        worktrees = [
            {
                "worktreeId": "wt-ok", "displayName": rtl_name, "path": ws_ok,
                "repo": "widgets", "branch": "feat/unicode-\u00e9-\u4e2d\u6587", "comment": "",
                "agents": [{"state": "waiting", "agentType": "claude", "lastAssistantMessage": None}],
            },
            {
                "worktreeId": "wt-missing", "displayName": "ghost-dir", "path": str(wsdir / "does-not-exist"),
                "repo": "widgets", "branch": "", "comment": None, "agents": [],
            },
        ]
        rows = [
            {
                "id": "wt-ok", "name": rtl_name, "path": ws_ok, "project": "acme/widgets",
                "goal": None, "branch": "feat/unicode-\u00e9-\u4e2d\u6587",
                "agent": {"state": "waiting", "type": "claude", "last": None},
                "mr": None,
                "next": {"step": "unknown", "owner": None, "action": ""},
            },
            {
                "id": "wt-missing", "name": "ghost-dir", "path": str(wsdir / "does-not-exist"),
                "project": "", "goal": "broken", "branch": "",
            },
        ]
        state_dir = home / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "wt-ok.json").write_text("{truncated json")
        (state_dir / "ghost-dir.json").write_text("[]")
    else:  # default, chaos or projects
        ws_a = str(wsdir / "fix-auth")
        ws_b = str(wsdir / "add-metrics")
        Path(ws_a).mkdir(exist_ok=True)
        Path(ws_b).mkdir(exist_ok=True)
        worktrees = [
            {
                "worktreeId": "wt-a", "displayName": "fix-auth", "path": ws_a, "repo": "widgets",
                "branch": "fix-auth", "comment": "Fix OAuth token refresh and merge !42",
                "agents": [{"state": "waiting", "agentType": "claude", "lastAssistantMessage": "Tests pass. Ready to mark MR !42 ready?"}],
            },
            {
                "worktreeId": "wt-b", "displayName": "add-metrics", "path": ws_b, "repo": "widgets",
                "branch": "add-metrics", "comment": "Add Prometheus counters for queue latency",
                "agents": [{"state": "working", "agentType": "codex", "toolName": "Bash", "toolInput": "pytest -q", "lastAssistantMessage": "Running test suite"}],
            },
        ]
        rows = [
            {
                "id": "wt-a", "name": "fix-auth", "path": ws_a, "project": "acme/widgets",
                "goal": "Fix OAuth token refresh and merge !42", "branch": "fix-auth",
                "agent": {"state": "waiting", "type": "claude", "last": "Tests pass. Ready to mark MR !42 ready?", "since": 1700000000000},
                "mr": {"ref": "!42", "title": "Fix OAuth token refresh", "state": "opened", "pipeline": "passed", "web_url": "https://example.invalid/mr/42"},
                "next": {"step": "review", "owner": "me", "action": "Approve and merge !42", "cmd": []},
            },
            {
                "id": "wt-b", "name": "add-metrics", "path": ws_b, "project": "acme/widgets",
                "goal": "Add Prometheus counters for queue latency", "branch": "add-metrics",
                "agent": {"state": "working", "type": "codex", "tool": "Bash", "input": "pytest -q", "last": "Running test suite", "since": 1700000000000},
                "mr": {"ref": "!43", "title": "Add queue latency metrics", "state": "opened", "pipeline": "running", "web_url": "https://example.invalid/mr/43"},
                "next": {"step": "ci", "owner": "agent", "action": "Wait for CI", "cmd": []},
            },
        ]

    if fixture == "projects":  # default's two workspaces, each in its own project (by folder), for per-window project picks
        support = home / "app-support"
        support.mkdir(parents=True, exist_ok=True)
        (support / "projects.json").write_text(json.dumps([
            {"id": "pauth", "name": "Auth", "repos": [], "dirs": [ws_a]},
            {"id": "pmetrics", "name": "Metrics", "repos": [], "dirs": [ws_b]},
        ]))

    (home / "config.json").write_text(json.dumps(cfg))
    _native_worktrees(root, home, worktrees, rows)
    (home / "last.json").write_text(json.dumps({"ts": int(time.time()), "rows": rows}))
    if fixture == "dual-host":
        _seed_dual_host_outbox(home)

    if fixture not in ("dual-host", "rich-forge"):
        for stub in ("glab", "gh"):
            p = bindir / stub
            if fixture == "chaos":
                cfile = shlex.quote(str(root / "chaos-counter"))
                p.write_text(
                    "#!/bin/sh\n"
                    f"CFILE={cfile}\n"
                    "N=$(cat \"$CFILE\" 2>/dev/null || echo 0)\n"
                    "N=$((N + 1))\n"
                    "echo \"$N\" > \"$CFILE\"\n"
                    "MOD=$((N % 4))\n"
                    "if [ \"$MOD\" -eq 2 ]; then sleep 0.2; echo '[]'; exit 0; fi\n"
                    "if [ \"$MOD\" -eq 3 ]; then echo 'rate limit 429' >&2; exit 1; fi\n"
                    "echo '[]'\n"
                )
            else:
                p.write_text("#!/bin/sh\necho '[]'\n")
            p.chmod(0o755)

    return home, bindir, webdir


def _kill_tree_pid(pid: int, spare: frozenset[int] = frozenset()) -> None:
    """SIGKILL `pid`'s process group and every descendant not under `spare` (including detached children whose argv
    may not name the tempdir). The tree is taken first: once `pid` dies, nothing links its children to it."""
    if pid <= 1:
        return
    from run_py_tests import _tree

    spared: set[int] = set()
    for sp in spare:
        if sp > 1:
            spared.update(_tree(sp))
    kids = [k for k in _tree(pid)[1:] if k not in spared]  # ponytail: no SIGSTOP first: a stalled ps would leave the app stopped for good
    my_pgrp = os.getpgrp()
    if pid not in spared and pid != my_pgrp:
        with contextlib.suppress(OSError):
            os.killpg(pid, signal.SIGKILL)
    if pid not in spared:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
    _signal_pids(set(kids), signal.SIGKILL, my_pgrp)


def _kill_tree(proc: "subprocess.Popen | None", spare: frozenset[int] = frozenset()) -> None:
    """SIGKILL `proc`'s group and everything under it (excluding `spare`), only while `proc` is still unreaped."""
    if proc is None or proc.poll() is not None:  # a reaped pid may be someone else's group now
        return
    _kill_tree_pid(proc.pid, spare=spare)


SUITE_PREFIX = "dev.greenlight.uitest.s"  # a session's kept UserDefaults suite: this and its id
_LIVE_LOCK = threading.RLock()  # reentrant: _on_kill runs on the main thread, maybe while start() or stop() holds it
_LIVE: set["UITestSession"] = set()  # started and not yet stopped: what a killed driver cuts first
_KILLED = False
_PTMX_PREWARM_SLOTS = 48  # grows XNU's 16-slot /dev/ptmx vector past concurrent --uitest PTY load (avoids ENXIO race on respawn-pane -k)
_PTMX_LOCK = threading.Lock()
_PTMX_PREWARMED = False


def _prewarm_macos_ptmx(slots: int = _PTMX_PREWARM_SLOTS) -> int:
    """Pre-grow macOS XNU's monotonic `/dev/ptmx` slot vector once per process so concurrent PTY closes
    (notably `tmux respawn-pane -k`) do not hit the 16-slot boundary `ptmx_clone`/`ptmx_get_ioctl` ENXIO race."""
    global _PTMX_PREWARMED
    if sys.platform != "darwin" or slots <= 0:
        return 0
    with _PTMX_LOCK:
        if _PTMX_PREWARMED:
            return 0
        flags = os.O_RDWR | os.O_NOCTTY | getattr(os, "O_CLOEXEC", 0)
        fds: list[int] = []
        enxio_streak = 0
        try:
            while len(fds) < slots:
                try:
                    fds.append(os.open("/dev/ptmx", flags))
                    enxio_streak = 0
                except OSError as e:
                    if e.errno == errno.ENXIO and enxio_streak < 2:
                        enxio_streak += 1
                        continue
                    break
            opened = len(fds)
            if opened >= slots:
                _PTMX_PREWARMED = True
            return opened
        finally:
            for fd in fds:
                with contextlib.suppress(OSError):
                    os.close(fd)


def _kill_servers(names) -> None:
    for name in filter(None, names):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["tmux", "-L", name, "kill-server"], capture_output=True, timeout=5)


def _drop_suite(suite: str | None) -> None:
    if not suite:
        return
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(["defaults", "delete", suite], capture_output=True, timeout=5)
    with contextlib.suppress(OSError):
        (Path.home() / "Library" / "Preferences" / f"{suite}.plist").unlink(missing_ok=True)  # `defaults delete` leaves it, empty


def _on_kill(signum, _frame):
    """SIGTERM (a timed-out tryout gate or CI step; make may forward a second) or SIGHUP (a dropped ssh) mid-run.
    A session's tmux server daemonizes, out of every process-group and tree kill, so only this process can stop it,
    and a default SIGTERM skipped every `with`/finally: mini piled up days-old servers. Cut every live session at once
    (a hung app's quit takes longer than the 2-5 s grace before SIGKILL), then unwind for the rest. Once only: a
    second signal must not cut the unwinding short."""
    global _KILLED
    with _LIVE_LOCK:
        if _KILLED:
            return
        live = list(_LIVE)
        if not live:  # no session to stop: die as the signal would have
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
            return
        _KILLED = True
    for s in live:  # every server first: nothing else reaches them, and a slow cut below mustn't hold them up
        _kill_servers(s._sockets())
    for s in live:
        s._cut()
    raise SystemExit(128 + signum)


def _catch_kills() -> None:
    for sig in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(sig) is signal.SIG_DFL:
            with contextlib.suppress(ValueError):  # off the main thread: the caller handles its own signals
                signal.signal(sig, _on_kill)


def _session_markers(root_dir: Path, sockets: Iterable[str | None] = ()) -> list[re.Pattern[str]]:
    """Bounded regex markers identifying processes belonging to this isolated `gl-uitest-*` root or tmux socket."""
    patterns: list[re.Pattern[str]] = []
    if root_dir.name.startswith("gl-uitest-"):
        # Match root_dir.name with path/token boundaries so macOS `/var/...` vs `/private/var/...` both match.
        patterns.append(re.compile(rf"(?:^|[\s/'\":=]){re.escape(root_dir.name)}(?=$|[\s/'\":])"))
    patterns.extend(
        re.compile(rf"(?:^|[\s='\":/]){re.escape(sock)}(?=$|[\s'\":/])")
        for sock in sockets if sock and sock.startswith("gl-uitest-")
    )
    return patterns


def _ps_snapshot() -> list[str]:
    # ww: an inherited COLUMNS (`import readline` exports 80 on Linux) cut the argv, and the root in it, at 80 columns
    p = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,command="], capture_output=True, text=True, errors="replace", timeout=5)
    p.check_returncode()
    return p.stdout.splitlines()


def _find_session_pids(
    root_dir: Path, spare: frozenset[int] = frozenset(), sockets: Iterable[str | None] = (),
    ps_lines: Iterable[str] | None = None,
) -> set[int]:
    """Find PIDs (and their descendants) whose argv references this isolated `gl-uitest-*` root or sockets, never `spare` or
    under it. Raises when `ps` can't say: an empty set means none are left."""
    markers = _session_markers(root_dir, sockets)
    if not markers:
        return set()
    lines = _ps_snapshot() if ps_lines is None else ps_lines
    children: dict[int, list[int]] = {}
    ppid_of: dict[int, int] = {}
    seeds: list[int] = []
    for line in lines:
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        ppid_of[pid] = ppid
        children.setdefault(ppid, []).append(pid)
        cmd = parts[2]
        if any(m.search(cmd) for m in markers):
            seeds.append(pid)
    # Never signal ourselves or any ancestor up to PID 1
    protected: set[int] = set()
    kept = list(spare)  # a kept tmux server and its panes' shells (some name the root too)
    while kept:
        pid = kept.pop()
        if pid not in protected:
            protected.add(pid)
            kept.extend(children.get(pid, ()))
    cur = os.getpid()
    while cur > 1 and cur not in protected:
        protected.add(cur)
        cur = ppid_of.get(cur, 0)
    found: set[int] = set()
    stack = list(seeds)
    while stack:
        pid = stack.pop()
        if pid in found or pid in protected or pid <= 1:
            continue
        found.add(pid)
        stack.extend(children.get(pid, ()))
    return found


def _tmux_server_pid(socket: str) -> int | None:
    """The pid of the tmux server on `socket`, if one runs."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        p = subprocess.run(["tmux", "-L", socket, "list-sessions", "-F", "#{pid}"], capture_output=True, text=True, timeout=5)
        first = (p.stdout.split() or [""])[0]
        if p.returncode == 0 and first.isdigit():  # the server's pid, on every session's line
            return int(first)
    return None


def _try_session_pids(
    root_dir: Path, spare: frozenset[int] = frozenset(), sockets: Iterable[str | None] = (),
    ps_lines: Iterable[str] | None = None,
) -> set[int] | None:
    """The session's PIDs, or None when `ps` failed or timed out: unknown isn't "none left"."""
    try:
        return _find_session_pids(root_dir, spare, sockets=sockets, ps_lines=ps_lines)
    except (OSError, subprocess.SubprocessError):
        return None


def _signal_pids(pids: set[int], sig: int, my_pgrp: int, *, kill_groups: bool = True) -> None:
    """Signal each PID, plus its own process group when it leads one (e.g. Foundation.Process `/bin/sh` + `tail`)."""
    for pid in pids:
        if kill_groups:
            with contextlib.suppress(OSError):
                pgid = os.getpgid(pid)
                if pgid == pid and pgid != my_pgrp:
                    os.killpg(pgid, sig)
        with contextlib.suppress(OSError):
            os.kill(pid, sig)


def _kill_session_pids_now(root_dir: Path, sockets: Iterable[str | None] = ()) -> None:
    """Immediately SIGKILL any remaining processes tied to `root_dir` or `sockets` (used by `_cut()` on signal)."""
    pids = _try_session_pids(root_dir, sockets=sockets) or set()
    _signal_pids(pids, signal.SIGKILL, os.getpgrp())


def _reap_session_processes(
    root_dir: Path, pgid: int | None = None, spare: frozenset[int] = frozenset(),
    sockets: Iterable[str | None] = (),
) -> None:
    """Terminate the app's process group plus detached child sessions (e.g. outbox tail, chat.py) before rmtree;
    `spare` (a tmux server, in a session of its own) and what runs under it live on."""
    my_pgrp = os.getpgrp()
    kill_groups = not spare
    if pgid and pgid > 1 and pgid != my_pgrp:
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGTERM)
    pids = _try_session_pids(root_dir, spare, sockets) or set()
    _signal_pids(pids, signal.SIGTERM, my_pgrp, kill_groups=kill_groups)
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        pg_alive = False
        if pgid and pgid > 1 and pgid != my_pgrp:
            try:
                os.killpg(pgid, 0)
                pg_alive = True
            except OSError:
                pass
        found = _try_session_pids(root_dir, spare, sockets)
        if found is not None:
            pids = found
            if not pg_alive and not pids:
                return
        time.sleep(0.05)
    found = _try_session_pids(root_dir, spare, sockets)
    pids = pids if found is None else found  # before the group dies: a detached child is found only under its app
    if pgid and pgid > 1 and pgid != my_pgrp:
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGKILL)
    _signal_pids(pids, signal.SIGKILL, my_pgrp, kill_groups=kill_groups)
    time.sleep(0.05)
    left = _try_session_pids(root_dir, spare, sockets) or set()  # what one of them started since the last look
    _signal_pids(left - pids, signal.SIGKILL, my_pgrp, kill_groups=kill_groups)


STALE_UITEST_GRACE_SECS = 60.0
STALE_UITEST_MAX_AGE_SECS = 3600.0
_UITEST_ROOT_RE = re.compile(r"^(gl-uitest-[0-9a-f]{8})-[a-z0-9_]{8}\Z")


def _socket_reachable(sock_path: Path) -> bool:
    """Return True if `sock_path` is a live, accepting AF_UNIX socket."""
    if not sock_path.exists() or sock_path.is_symlink():
        return False
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(0.2)
        s.connect(str(sock_path))
        return True
    except OSError:
        return False
    finally:
        with contextlib.suppress(OSError):
            s.close()


def _uitest_root_sockets(root_dir: Path) -> tuple[str | None, ...]:
    meta_path = root_dir / "meta.json"
    if meta_path.is_file() and not meta_path.is_symlink():
        with contextlib.suppress(OSError, ValueError):
            parsed = json.loads(meta_path.read_text())
            if isinstance(parsed, dict):
                raw = (parsed.get("tmux_socket"), parsed.get("remote_tmux_socket"))
                if any(raw):
                    return tuple(s if isinstance(s, str) else None for s in raw)
    return _fallback_tmux_sockets(root_dir)


def _has_uitest_marker(entry: Path, sid_prefix: str) -> bool:
    """True when `entry` carries a verified uitest `meta.json` (matching root/socket) or non-symlink `ui.sock` socket."""
    meta_path = entry / "meta.json"
    if meta_path.is_file() and not meta_path.is_symlink():
        with contextlib.suppress(OSError, ValueError):
            parsed = json.loads(meta_path.read_text())
            if isinstance(parsed, dict):
                if "root" in parsed:
                    raw_root = parsed["root"]
                    if not isinstance(raw_root, str) or not raw_root:
                        return False
                    try:
                        if Path(raw_root).resolve() != entry.resolve():
                            return False
                    except (OSError, RuntimeError):
                        return False
                    return True
                if parsed.get("tmux_socket") == sid_prefix:
                    return True
    sock_path = entry / "ui.sock"
    with contextlib.suppress(OSError):
        if stat.S_ISSOCK(os.lstat(sock_path).st_mode):
            return True
    return False


def _valid_ps_snapshot(lines: Iterable[str]) -> bool:
    """True only when `ps` output includes at least one valid `(pid, ppid, cmd)` line for this process."""
    my_pid = os.getpid()
    for line in lines:
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid, _ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if pid == my_pid:
            return True
    return False


def _is_stale_uitest_candidate(
    entry: Path, *, now: float, eff_grace: float, eff_max: float, protected: set[Path],
) -> bool:
    m = _UITEST_ROOT_RE.match(entry.name)
    if not m or entry.is_symlink() or not entry.is_dir():
        return False
    try:
        if entry.resolve() in protected:
            return False
        age = now - entry.stat().st_mtime
    except (OSError, RuntimeError):
        return False
    if age < eff_grace:
        return False
    if _has_uitest_marker(entry, m.group(1)):
        return True
    if age < eff_max:
        return False
    try:
        return not any(entry.iterdir())
    except OSError:
        return False


def prune_stale_uitest_roots(
    tmp_root: Path | None = None,
    *,
    max_age_secs: float = STALE_UITEST_MAX_AGE_SECS,
    grace_secs: float = STALE_UITEST_GRACE_SECS,
    exclude: Path | None = None,
) -> list[str]:
    """Remove stale, verified-dead `gl-uitest-*` tempdirs left behind after a watchdog or crash exit.

    Skips symlinks, active sessions (live PIDs or reachable `ui.sock`), live in-process sessions, and dirs
    newer than `grace_secs` (so a fresh `mkdtemp` before app launch is never deleted). Verified-dead dirs
    with a valid `meta.json` or `ui.sock` socket are pruned once older than `grace_secs`; empty markerless dirs
    wait for `max_age_secs` (non-empty markerless dirs are never deleted).
    """
    base = Path(tmp_root) if tmp_root is not None else Path(tempfile.gettempdir())
    if not base.is_dir():
        return []
    with _LIVE_LOCK:
        protected = {s.root.resolve() for s in _LIVE}
    if exclude is not None:
        with contextlib.suppress(OSError):
            protected.add(exclude.resolve())
    now = time.time()
    eff_grace = max(0.0, grace_secs)
    eff_max = max(eff_grace, max_age_secs)
    try:
        entries = list(base.iterdir())
    except OSError:
        return []
    candidates = [
        e for e in entries
        if _is_stale_uitest_candidate(e, now=now, eff_grace=eff_grace, eff_max=eff_max, protected=protected)
    ]
    if not candidates:
        return []
    try:
        ps_lines: list[str] | None = _ps_snapshot()
    except (OSError, subprocess.SubprocessError):
        ps_lines = None
    if ps_lines is None or not _valid_ps_snapshot(ps_lines):
        return []
    removed: list[str] = []
    for entry in candidates:
        pids = _try_session_pids(entry, sockets=_uitest_root_sockets(entry), ps_lines=ps_lines)
        if pids is None or pids or _socket_reachable(entry / "ui.sock"):
            continue
        shutil.rmtree(entry, ignore_errors=True)
        if not entry.exists():
            removed.append(entry.name)
    return removed


class UITestSession:
    """Context manager for an isolated background Greenlight --uitest instance."""

    def __init__(self, fixture="default", binary=None, timeout=20.0, record_trace=True, keep_defaults=False, server=False, args=(), detached=False):
        if server and fixture != "dual-host":
            raise ValueError("server=True needs the dual-host fixture (its remote is the server)")
        self.fixture = fixture
        # server: greenlight runs on the fixture's remote (GREENLIGHT_HOST, through its offline ssh shim) and this Mac rides
        # beside it, as a Mac set up with a server does: both hosts' streams and trees
        self.server = server
        self.detached = detached  # CLI `uitest.py start`: launcher exits immediately, so app tracks idle/socket rather than launcher PID
        self.args = list(args)  # extra launch arguments: ["-AppleKeyboardUIMode", "2"] is Full Keyboard Access (Tab reaches buttons)
        self.binary = Path(binary) if binary else None
        self.timeout = timeout
        self.record_trace = record_trace
        self.trace = []
        self.id = uuid.uuid4().hex[:8]
        self.root = Path(tempfile.mkdtemp(prefix=f"gl-uitest-{self.id}-")).resolve()
        self.socket_path = self.root / "ui.sock"
        self.tmux_socket = f"gl-uitest-{self.id}"
        self.remote_tmux_socket: str | None = f"{self.tmux_socket}-remote" if fixture == "dual-host" else None
        self.proc = None
        self.home: Path | None = None
        self.remote_home: Path | None = None
        self.ssh_toggle: Path | None = None
        self.harness_toggle: Path | None = None
        # keep_defaults: one UserDefaults suite for every launch of this session, so relaunch() sees what the last run saved
        self.suite = f"{SUITE_PREFIX}{self.id}" if keep_defaults else None

    def _sockets(self) -> tuple[str | None, ...]:
        return (self.tmux_socket, self.remote_tmux_socket)

    def _write_meta(self, pid: int) -> None:
        meta: dict[str, Any] = {
            "pid": pid, "pgid": pid, "root": str(self.root),
            "tmux_socket": self.tmux_socket, "socket": str(self.socket_path),
        }
        if self.remote_tmux_socket:
            meta["remote_tmux_socket"] = self.remote_tmux_socket
        if self.suite:
            meta["suite"] = self.suite
        tmp = self.root / "meta.json.tmp"
        with contextlib.suppress(OSError):
            tmp.write_text(json.dumps(meta))
            os.replace(tmp, self.root / "meta.json")

    def _write_start_out(self, pid: int) -> None:
        out_file = os.environ.get("GREENLIGHT_UITEST_START_OUT")
        if not out_file:
            return
        payload = {"ok": True, "socket": str(self.socket_path), "pid": pid,
                   "home": str(self.home), "tmux_socket": self.tmux_socket, "root": str(self.root)}
        with contextlib.suppress(OSError):
            Path(out_file + ".tmp").write_text(json.dumps(payload))
            os.replace(out_file + ".tmp", out_file)

    def start(self):
        with _LIVE_LOCK:
            if _KILLED:  # the run is being killed (bughunt's pool may still start a queued session): start nothing more
                shutil.rmtree(self.root, ignore_errors=True)
                raise RuntimeError("uitest run was killed")
            _LIVE.add(self)
        _catch_kills()
        _prewarm_macos_ptmx()
        with contextlib.suppress(OSError):
            prune_stale_uitest_roots(tmp_root=self.root.parent, exclude=self.root)
        try:
            env_bin = os.environ.get("UITEST_BINARY", "").strip()
            env_path = Path(env_bin) if env_bin and Path(env_bin).is_file() and os.access(env_bin, os.X_OK) else None
            binary = self.binary = self.binary or env_path or build_test_binary()
            self.home, bindir, webdir = _make_fixture(self.root, self.fixture)
            if self.fixture == "dual-host":
                self.remote_home = self.root / "home-remote"
                self.ssh_toggle = self.root / SSH_TOGGLE_NAME
            elif self.fixture == "rich-forge":
                self.harness_toggle = self.root / HARNESS_TOGGLE_NAME
            self._seed_fixture_agents()
            return self._launch(binary, bindir, webdir)
        except BaseException:
            self.stop()
            raise

    def set_ssh_mode(self, mode: str = "ok") -> Path:
        """Set the `dual-host` offline `ssh` shim mode (`ok`, `exit255`, `hang[:secs]`, `flaky[:N]`, `drop_after_first`)."""
        p = self.ssh_toggle or (self.root / SSH_TOGGLE_NAME)
        p.write_text(f"{mode.strip() or 'ok'}\n")
        self.ssh_toggle = p
        return p

    def set_harness_mode(self, mode: str = "ok") -> Path:
        """Set the `rich-forge` offline harness mode (`ok`, `approval`, `quota`, `codex_quota`, `both_quota`)."""
        p = self.harness_toggle or (self.root / HARNESS_TOGGLE_NAME)
        p.write_text(f"{mode.strip() or 'ok'}\n")
        self.harness_toggle = p
        return p

    def _seed_pane(self, session: str, ws_path: str, title: str, body: str, wait_for: str | None = None, exe: str = "sleep") -> None:
        cmd = f"printf '\\033]2;{title}\\007{body}'; exec {shlex.quote(exe)} 600"  # exe: a binary named claude reads as an agent's command
        subprocess.run([
            "tmux", "-f", "/dev/null", "-L", self.tmux_socket, "new-session", "-d", "-s", session, "-c", ws_path,
            "sh", "-c", cmd,
        ], check=True, capture_output=True)
        subprocess.run(["tmux", "-L", self.tmux_socket, "select-pane", "-t", session, "-T", title],
                       check=True, capture_output=True)
        if not wait_for:
            return
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            cap = subprocess.run(["tmux", "-L", self.tmux_socket, "capture-pane", "-p", "-t", session],
                                 capture_output=True, text=True)
            if wait_for in cap.stdout:
                break
            time.sleep(0.02)

    def _seed_fixture_agents(self):
        """Start isolated tmux agent panes needed after native rescan (adversarial, scale, stack, dual-host, rich-forge)."""
        if self.fixture not in ("adversarial", "scale", "stack", "dual-host", "rich-forge") or not self.home or not shutil.which("tmux"):
            return
        rows = json.loads((self.home / "last.json").read_text()).get("rows") or []
        if not rows:
            return
        by_name = {r.get("name"): r for r in rows if isinstance(r, dict)}
        wait_row = by_name.get("rf-threads-needs") if self.fixture == "rich-forge" else rows[0]
        if wait_row and Path(wait_row["path"]).is_dir():
            self._seed_pane("uitest-wait", wait_row["path"], "✳ Claude", "  ❯ 1. Proceed\\n    2. Hold\\n", wait_for="❯ 1.")
        work_row = (
            by_name.get("rf-ci-failed") if self.fixture == "rich-forge"
            else rows[1] if self.fixture in ("scale", "stack", "dual-host") and len(rows) > 1 else None
        )
        if work_row and Path(work_row["path"]).is_dir():
            self._seed_pane("uitest-work", work_row["path"], "⠋ Claude", "Working on changes...\\n")

    def relaunch(self, keep_tmux=False, crash=False):
        """Quit (or SIGKILL when crash=True) the app and start it again on the same home, fixture and defaults.
        keep_tmux: the session's tmux server and its shells live through the quit, as a real quit leaves them (else the
        reaping of everything that names this session's root ends it: its first session's argv does)."""
        assert self.suite, "relaunch needs keep_defaults=True"
        server = _tmux_server_pid(self.tmux_socket) if keep_tmux else None
        assert server or not keep_tmux, "keep_tmux: no tmux server to keep"
        with contextlib.suppress(OSError):
            os.utime(self.root, None)
        self._quit(spare=frozenset({server}) if server else frozenset(), crash=crash)
        if self.socket_path.exists():
            self.socket_path.unlink()
        return self._launch(self.binary, self.root / "bin", self.root / "web")

    def _launch(self, binary, bindir, webdir):
        env = {
            **os.environ,
            "GREENLIGHT_HOST": "local",
            "GREENLIGHT_HOME": str(self.home),
            "GREENLIGHT_CODE": str(ROOT),
            "GREENLIGHT_WEB_DIR": str(webdir),
            "GREENLIGHT_TMUX_SOCKET": self.tmux_socket,
            "GREENLIGHT_ADE": "native",
            "GREENLIGHT_USAGE": os.environ.get("GREENLIGHT_USAGE", "off"),
            "GREENLIGHT_BUG_REPO": "github.invalid/uitest/none",  # a test that loses its stub gh finds this Mac's real one: it must reach nothing
            "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
        }
        env.pop("GREENLIGHT_UITEST_SUITE", None)  # never one inherited from the caller's shell: that would share its defaults
        env.pop("GREENLIGHT_UITEST_SERVER", None)  # nor its server mode: only self.server sets it
        env.pop("GREENLIGHT_UITEST_OWNER_PID", None)
        env.pop("GREENLIGHT_REMOTE_TMUX_SOCKET", None)
        if not self.detached:
            env["GREENLIGHT_UITEST_OWNER_PID"] = str(os.getpid())
        if self.remote_tmux_socket:
            env["GREENLIGHT_REMOTE_TMUX_SOCKET"] = self.remote_tmux_socket
        if self.suite:
            env["GREENLIGHT_UITEST_SUITE"] = self.suite
        if self.remote_home is not None:
            env["GREENLIGHT_HOME_REMOTE"] = str(self.remote_home)
            env["GREENLIGHT_REMOTE_HOST"] = DUAL_HOST_REMOTE
            env["GREENLIGHT_SSH_BIN"] = str(bindir / "ssh")
            env["GREENLIGHT_UITEST_SSH_TOGGLE"] = str(self.ssh_toggle or (self.root / SSH_TOGGLE_NAME))
        if self.server:
            env["GREENLIGHT_HOST"] = DUAL_HOST_REMOTE
            env["GREENLIGHT_UITEST_SERVER"] = "1"
        if self.harness_toggle is not None:
            env["GREENLIGHT_UITEST_HARNESS_TOGGLE"] = str(self.harness_toggle)
        if _KILLED:  # killed before Popen (e.g. during fixture seeding): launch nothing more
            self._cut()
            raise RuntimeError("uitest run was killed")
        log = open(self.root / "app.log", "ab")  # noqa: SIM115 -- the app's stdout for its whole run; _quit() closes it
        self._log: Any = log
        self.proc = subprocess.Popen(
            [str(binary), "--uitest", "--uitest-socket", str(self.socket_path), *self.args],
            env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
        )
        if _KILLED:  # killed while this (worker thread's) launch was in Popen: _cut couldn't see the app yet
            self._cut()
            raise RuntimeError("uitest run was killed")
        self._write_meta(self.proc.pid)
        if self.detached:
            self._write_start_out(self.proc.pid)
        deadline = time.time() + self.timeout
        last_err = None
        while time.time() < deadline:
            if self.proc.poll() is not None:
                rc = self.proc.returncode
                log.flush()
                tail = (self.root / "app.log").read_text(errors="replace")[-1000:]
                self.stop()
                raise RuntimeError(f"Greenlight --uitest exited early ({rc}):\n{tail}")
            if self.socket_path.exists():
                try:
                    r = self.ping()
                    if r.get("ok"):
                        return self
                except (OSError, ValueError) as e:
                    last_err = e
            time.sleep(0.1)
        self.stop()
        raise TimeoutError(f"timed out waiting for --uitest socket {self.socket_path}: {last_err}")

    def _record(self, op, args, res, secs):
        if self.record_trace:
            self.trace.append({
                "seq": len(self.trace),
                "ts": round(time.time(), 3),
                "op": op,
                "args": args,
                "ok": bool(res.get("ok")) if isinstance(res, dict) else False,
                "secs": round(secs, 4),
            })

    def save_trace(self, path):
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("w") as f:
            f.write(json.dumps({"meta": True, "fixture": self.fixture}) + "\n")
            for step in self.trace:
                f.write(json.dumps(step) + "\n")
        return p

    def is_alive(self):
        return self.proc is not None and self.proc.poll() is None

    def ping(self):
        return rpc(self.socket_path, {"cmd": "ping"})

    def state(self):
        return rpc(self.socket_path, {"cmd": "state"})

    def action(self, name, **kwargs):
        t0 = time.monotonic()
        res = rpc(self.socket_path, {"cmd": "action", "name": name, **kwargs})
        self._record("action", {"name": name, **kwargs}, res, time.monotonic() - t0)
        return res

    def eval(self, target, js, record=True):
        t0 = time.monotonic()
        res = rpc(self.socket_path, {"cmd": "eval", "target": target, "js": js})
        if record:
            self._record("eval", {"target": target, "js": js}, res, time.monotonic() - t0)
        return res

    def click(self, target, selector):
        t0 = time.monotonic()
        js = f"(() => {{ const el = document.querySelector({json.dumps(selector)}); if (!el) return false; el.click(); return true; }})()"
        res = self.eval(target, js, record=False)
        self._record("click", {"target": target, "selector": selector}, res, time.monotonic() - t0)
        return res

    def type_text(self, target, selector, text):
        t0 = time.monotonic()
        js = (f"(() => {{ const el = document.querySelector({json.dumps(selector)}); if (!el) return false; "
              f"el.focus(); el.value = {json.dumps(text)}; "
              f"el.dispatchEvent(new Event('input', {{bubbles: true}})); "
              f"el.dispatchEvent(new Event('change', {{bubbles: true}})); return true; }})()")
        res = self.eval(target, js, record=False)
        self._record("type", {"target": target, "selector": selector, "text": text}, res, time.monotonic() - t0)
        return res

    def _native(self, op, req):
        """Send a native request and record it as op (its fields but the command)."""
        t0 = time.monotonic()
        res = rpc(self.socket_path, req)
        self._record(op, {k: v for k, v in req.items() if k != "cmd"}, res, time.monotonic() - t0)
        return res

    def native_click(self, target, selector, right=False, count=1, mods=(), focus=False):
        """A real AppKit mouse click (trusted, with WebKit's own focus rules), unlike click()'s el.click(); right: a right click;
        count 2: a double click; mods: modifiers held on the event ("cmd", "alt", "shift", "ctrl"); focus: see focus()."""
        return self._native("nclick", click_req(target, selector, right, count, mods, focus))

    def native_drag(self, target, selector, dy=0, hold=False, mods=(), dx=0):
        """A real AppKit drag: press on selector's centre, move dx px right / dy px down (negative: left / up), release unless
        hold; mods held throughout. selector None: carry on the held press (with its mods)."""
        return self._native("ndrag", drag_req(target, selector, dy, hold, mods, dx=dx))

    def native_hover(self, target, selector=None, dx=0, dy=0, leave=False, mods=()):
        """A real AppKit mouse move onto selector's centre (dx/dy points off it), in the background: the page's :hover,
        pointerover and mouseenter, and pointerout/mouseleave on what it left; leave: the pointer off the page."""
        return self._native("nhover", hover_req(target, selector, dx, dy, leave, mods))

    def native_wheel(self, target, selector, dx=0, dy=0, mods=()):
        """A real scroll-wheel turn over selector's centre: dx/dy pixels, dy > 0 scrolls down (the page's deltaY > 0)."""
        return self._native("nwheel", wheel_req(target, selector, dx, dy, mods))

    def focus(self, target="dashboard"):
        """Make the app active and target's window key (document.hasFocus() true), as a user's click does. Opt in: it steals
        focus from every other app, other --uitest slots on the same Mac too; background is the default."""
        return self._native("focus", {"cmd": "focus", "target": target})

    def key(self, target, key, shift=False, cmd=False, option=False, chars=None, equiv=False, ctrl=False, focus=False):
        """A real key event to the window's web view: one character, or tab/escape/return/space/left/right; cmd adds ⌘, option ⌥,
        ctrl ⌃ (chars: what ⌥ types, e.g. “ for ⌥[). equiv routes it as AppKit does a key equivalent: the page first, then the
        main menu. focus: see focus()."""
        return self._native("key", {"cmd": "nativeKey", "target": target, "key": key, "shift": shift, "meta": cmd, "option": option, "equiv": equiv,
                                    **({"chars": chars} if chars else {}), **({"ctrl": True} if ctrl else {}), **_opt(focus=focus)})

    def screenshot(self, out_path, window="active"):
        return shoot(self.socket_path, window, out_path)

    def wait_for(self, target, js_predicate, timeout=15.0, interval=0.15):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            r = self.eval(target, js_predicate, record=False)
            last = r
            if r.get("ok") and r.get("result"):
                return r["result"]
            time.sleep(interval)
        raise TimeoutError(f"wait_for({target}, {js_predicate!r}) timed out; last={last}")

    def _close_log(self, *, clear: bool = True) -> None:
        log = getattr(self, "_log", None)
        if log:
            with contextlib.suppress(OSError):
                log.close()
            if clear:
                self._log = None

    def _reap_process_group(self, pgid: int | None, spare: frozenset[int] = frozenset()) -> None:
        """Terminate any lingering child processes (e.g. outbox tail, dash.py stream, chat.py) before deleting tempdir."""
        _reap_session_processes(self.root, pgid, spare, sockets=() if spare else self._sockets())

    def _cut(self):
        """Kill now, no quit asked: the tmux servers, the app's group, everything under the app, and any already-orphaned
        helpers referencing the session's root or sockets (e.g. outbox.jsonl tail/sh), then the tempdir."""
        _kill_tree(self.proc)  # read once: a worker thread's _quit may set it to None while _tree's ps runs
        _kill_servers(self._sockets())  # after: the app may start one while its tree is taken
        _kill_session_pids_now(self.root, sockets=self._sockets())
        _kill_servers(self._sockets())
        self._close_log(clear=False)
        shutil.rmtree(self.root, ignore_errors=True)
        _drop_suite(self.suite)  # last: `defaults` may take longer than the grace before a SIGKILL

    def stop(self):
        try:
            _kill_servers(self._sockets())  # first: nothing else reaches them, and a kill may cut what follows
            self._quit()
        finally:  # a kill mid-quit (it already cut this session) still leaves nothing behind
            _kill_servers(self._sockets())  # again: the app may have started one anew as it quit
            _drop_suite(self.suite)
            self._close_log()
            shutil.rmtree(self.root, ignore_errors=True)
            with _LIVE_LOCK:
                _LIVE.discard(self)  # last: until then a first signal here still cuts this session, not the default death
            with contextlib.suppress(OSError):
                prune_stale_uitest_roots(tmp_root=self.root.parent)

    def _quit(self, spare: frozenset[int] = frozenset(), crash: bool = False):
        pgid = self.proc.pid if self.proc is not None else None
        if not crash and self.socket_path.exists():
            try:
                rpc(self.socket_path, {"cmd": "action", "name": "quit"}, timeout=3.0)
            except (OSError, ValueError):
                pass
        if self.proc is not None:
            if crash:
                _kill_tree(self.proc, spare=spare)
                with contextlib.suppress(OSError):
                    self.proc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    self.proc.wait(timeout=3)
            else:
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:  # hung: its detached children outlive a plain kill
                    _kill_tree(self.proc, spare=spare)
                    with contextlib.suppress(OSError):
                        self.proc.kill()
                    self.proc.wait(timeout=2)
            self.proc = None
        self._reap_process_group(pgid, spare)
        self._close_log()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()


MODS = ("cmd", "alt", "shift", "ctrl")
FOCUS_HELP = "make the app active and the window key first: steals focus from other apps and --uitest slots"


def add_native_parsers(sub):
    """The CLI's native-event commands: nclick, ndrag, key, nhover, nwheel and focus."""
    def native(name, help_text=None):
        sp = sub.add_parser(name, help=help_text)
        sp.add_argument("--socket", required=True)
        sp.add_argument("--target", default="dashboard")
        return sp

    def mod(sp):
        sp.add_argument("--mod", action="append", choices=MODS, default=[], help="a modifier held (repeat for more)")

    nc = native("nclick")
    nc.add_argument("--right", action="store_true", help="a right click (the page's contextmenu)")
    nc.add_argument("--count", type=int, default=1, help="2: a double click")
    mod(nc)
    nc.add_argument("--focus", action="store_true", help=FOCUS_HELP)
    nc.add_argument("selector")

    nd = native("ndrag", "a real AppKit drag; no selector carries on a held one")
    nd.add_argument("--dx", type=float, default=0.0, help="points right (negative: left)")
    nd.add_argument("--dy", type=float, default=0.0, help="points down (negative: up)")
    nd.add_argument("--hold", action="store_true", help="keep the button pressed at the end")
    mod(nd)
    nd.add_argument("selector", nargs="?")

    ky = native("key")
    ky.add_argument("key")
    ky.add_argument("--shift", action="store_true")
    ky.add_argument("--ctrl", action="store_true")
    ky.add_argument("--focus", action="store_true", help=FOCUS_HELP)

    nh = native("nhover", "a real AppKit mouse move onto a selector's centre (:hover, pointerover)")
    nh.add_argument("--dx", type=float, default=0, help="points right of the centre")
    nh.add_argument("--dy", type=float, default=0, help="points below the centre")
    nh.add_argument("--leave", action="store_true", help="the pointer off the page (no selector needed)")
    mod(nh)
    nh.add_argument("selector", nargs="?")

    nw = native("nwheel", "a real scroll-wheel turn over a selector's centre")
    nw.add_argument("--dx", type=float, default=0, help="pixels right")
    nw.add_argument("--dy", type=float, default=0, help="pixels down (negative: up)")
    mod(nw)
    nw.add_argument("selector")

    native("focus", "make the app active and the target's window key; steals focus from other apps and --uitest slots")


def native_cli_req(a):
    """The RPC request for a native-event CLI command, None for any other command; a usage error exits."""
    try:
        return _native_cli_req(a)
    except ValueError as e:
        raise SystemExit(f"{a.cmd}: {e}") from None


def _native_cli_req(a):
    if a.cmd == "nclick":
        return click_req(a.target, a.selector, a.right, a.count, a.mod, a.focus)
    if a.cmd == "ndrag":
        return drag_req(a.target, a.selector, a.dy, a.hold, a.mod, dx=a.dx)
    if a.cmd == "key":
        return key_req(a.target, a.key, a.shift, a.ctrl, a.focus)
    if a.cmd == "nhover":
        return hover_req(a.target, a.selector, a.dx, a.dy, a.leave, a.mod)
    if a.cmd == "nwheel":
        return wheel_req(a.target, a.selector, a.dx, a.dy, a.mod)
    if a.cmd == "focus":
        return {"cmd": "focus", "target": a.target}
    return None


def main():
    p = argparse.ArgumentParser(description="Background Greenlight --uitest driver")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("build")

    st = sub.add_parser("start")
    st.add_argument("--fixture", default="default", choices=FIXTURES)
    st.add_argument("--binary", default=None)
    st.add_argument("--server", action="store_true", help="dual-host only: greenlight on the fixture's remote, this Mac beside it")

    for name in ("ping", "state", "stop"):
        sp = sub.add_parser(name)
        sp.add_argument("--socket", required=True)

    act = sub.add_parser("action")
    act.add_argument("--socket", required=True)
    act.add_argument("name")
    act.add_argument("--to", default=None)
    act.add_argument("--path", default=None)
    act.add_argument("--text", default=None)
    act.add_argument("--window", default=None)
    act.add_argument("--width", type=float, default=None)
    act.add_argument("--height", type=float, default=None)

    ev = sub.add_parser("eval")
    ev.add_argument("--socket", required=True)
    ev.add_argument("--target", default="dashboard")
    ev.add_argument("js")

    cl = sub.add_parser("click")
    cl.add_argument("--socket", required=True)
    cl.add_argument("--target", default="dashboard")
    cl.add_argument("selector")

    ty = sub.add_parser("type")
    ty.add_argument("--socket", required=True)
    ty.add_argument("--target", default="dashboard")
    ty.add_argument("selector")
    ty.add_argument("text")

    add_native_parsers(sub)

    sh = sub.add_parser("screenshot")
    sh.add_argument("--socket", required=True)
    sh.add_argument("--window", default="active")
    sh.add_argument("--out", required=True)

    wt = sub.add_parser("wait")
    wt.add_argument("--socket", required=True)
    wt.add_argument("--target", default="dashboard")
    wt.add_argument("js")
    wt.add_argument("--timeout", type=float, default=10.0)

    a = p.parse_args()
    if a.cmd == "build":
        try:
            print(json.dumps({"ok": True, "binary": str(build_test_binary())}))
        except RuntimeError as e:
            print(str(e), file=sys.stderr)
            return 1
        return 0
    if a.cmd == "start":
        sess = UITestSession(fixture=a.fixture, binary=a.binary, server=a.server, detached=True).start()
        out: dict[str, Any] = {
            "ok": True, "socket": str(sess.socket_path), "pid": sess.proc.pid,
            "home": str(sess.home), "tmux_socket": sess.tmux_socket, "root": str(sess.root),
        }
        if sess.remote_home is not None:
            out.update(
                remote_home=str(sess.remote_home),
                remote_host=DUAL_HOST_REMOTE,
                ssh_toggle=str(sess.ssh_toggle or (sess.root / SSH_TOGGLE_NAME)),
                remote_tmux_socket=sess.remote_tmux_socket,
            )
        if sess.harness_toggle is not None:
            out["harness_toggle"] = str(sess.harness_toggle)
        out_file = os.environ.get("GREENLIGHT_UITEST_START_OUT")  # tryout's: a kill after we exit, before it reads stdout, still finds the app
        with contextlib.suppress(OSError):  # never fail a started session over it: stdout still carries it
            if out_file:
                Path(out_file + ".tmp").write_text(json.dumps(out))
                os.replace(out_file + ".tmp", out_file)
        print(json.dumps(out))
        return 0
    if a.cmd == "ping":
        print(json.dumps(rpc(a.socket, {"cmd": "ping"})))
        return 0
    if a.cmd == "state":
        print(json.dumps(rpc(a.socket, {"cmd": "state"})))
        return 0
    if a.cmd == "action":
        extra = {k: v for k, v in (("to", a.to), ("path", a.path), ("text", a.text), ("window", a.window), ("width", a.width), ("height", a.height)) if v is not None}
        print(json.dumps(rpc(a.socket, {"cmd": "action", "name": a.name, **extra})))
        return 0
    if a.cmd == "eval":
        print(json.dumps(rpc(a.socket, {"cmd": "eval", "target": a.target, "js": a.js})))
        return 0
    if a.cmd == "click":
        js = f"(() => {{ const el = document.querySelector({json.dumps(a.selector)}); if (!el) return false; el.click(); return true; }})()"
        print(json.dumps(rpc(a.socket, {"cmd": "eval", "target": a.target, "js": js})))
        return 0
    if a.cmd == "type":
        js = (f"(() => {{ const el = document.querySelector({json.dumps(a.selector)}); if (!el) return false; "
              f"el.focus(); el.value = {json.dumps(a.text)}; "
              f"el.dispatchEvent(new Event('input', {{bubbles: true}})); "
              f"el.dispatchEvent(new Event('change', {{bubbles: true}})); return true; }})()")
        print(json.dumps(rpc(a.socket, {"cmd": "eval", "target": a.target, "js": js})))
        return 0
    if (req := native_cli_req(a)) is not None:
        print(json.dumps(rpc(a.socket, req)))
        return 0
    if a.cmd == "screenshot":
        print(json.dumps(shoot(a.socket, a.window, a.out)))
        return 0
    if a.cmd == "wait":
        deadline = time.time() + a.timeout
        while time.time() < deadline:
            r = rpc(a.socket, {"cmd": "eval", "target": a.target, "js": a.js})
            if r.get("ok") and r.get("result"):
                print(json.dumps(r))
                return 0
            time.sleep(0.15)
        print(json.dumps({"ok": False, "error": "timeout"}))
        return 1
    if a.cmd == "stop":
        _stop_cli(a.socket)
        print(json.dumps({"ok": True}))
        return 0
    return 2


def _fallback_tmux_sockets(root_dir: Path | None) -> tuple[str | None, ...]:
    if root_dir is None:
        return ()
    m = _UITEST_ROOT_RE.match(root_dir.name)
    if not m:
        return ()
    base = m.group(1)
    return (base, f"{base}-remote")


def _groups(pids: Iterable[int]) -> set[int]:
    out = set()
    for pid in pids:
        with contextlib.suppress(OSError):
            out.add(os.getpgid(pid))
    return out


def _stop_cli(socket_path: str | Path) -> None:
    """Stop a session launched via `uitest.py start`, even if `meta.json` is missing or the app is hung."""
    from run_py_tests import _alive

    sock_p = Path(socket_path)
    meta_path = sock_p.parent / "meta.json"
    meta: dict[str, Any] = {}
    if meta_path.is_file():
        with contextlib.suppress(OSError, ValueError):
            parsed = json.loads(meta_path.read_text())
            if isinstance(parsed, dict):
                meta = parsed
    root_str = meta.get("root")
    root_dir: Path | None = None
    if isinstance(root_str, str) and Path(root_str).name.startswith("gl-uitest-"):
        root_dir = Path(root_str)
    elif sock_p.parent.name.startswith("gl-uitest-"):
        root_dir = sock_p.parent.absolute()  # not resolve(): rmtree refuses a symlink, but not where it points
    raw_socks = (meta.get("tmux_socket"), meta.get("remote_tmux_socket"))
    socks = raw_socks if any(raw_socks) else _fallback_tmux_sockets(root_dir)
    _kill_servers(socks)  # first, and again below (see UITestSession.stop)
    with contextlib.suppress(OSError, ValueError):
        rpc(sock_p, {"cmd": "action", "name": "quit"}, timeout=3.0)
    pid = meta.get("pid")
    pgid = meta.get("pgid") or pid
    # The app may be long gone (its watchdog ends an idle one) and its pid, or its group's, another process's: only a
    # process that names this session, and a group one of those is in, is ours to kill. When `ps` can't say, neither is:
    # the reap below asks again, and the root's removal makes the app's own watchdog end it (its socket is gone).
    ours = (_try_session_pids(root_dir, sockets=socks) if root_dir is not None else None) or set()
    if pid not in ours:
        pid = None
    if pgid not in _groups(ours):
        pgid = None
    if isinstance(pid, int) and pid > 1:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and _alive(pid):
            time.sleep(0.05)
        if _alive(pid):  # hung app: kill its tree (including detached children whose argv omits root_dir) before reaping
            _kill_tree_pid(pid)
    if root_dir is not None:
        _reap_session_processes(root_dir, pgid if isinstance(pgid, int) else None, sockets=socks)
    _kill_servers(socks)
    suite = meta.get("suite")
    if isinstance(suite, str) and re.fullmatch(re.escape(SUITE_PREFIX) + "[0-9a-f]+", suite):
        _drop_suite(suite)
    if root_dir is not None:
        shutil.rmtree(root_dir, ignore_errors=True)
    with contextlib.suppress(OSError):
        prune_stale_uitest_roots(tmp_root=root_dir.parent if root_dir is not None else None)


if __name__ == "__main__":
    sys.exit(main())
