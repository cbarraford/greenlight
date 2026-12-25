"""A stand-in for the claude CLI, for tests that run the real chat.py: tests/test_phone_chief.py and tests/ios_fixture.py."""
import os
import sys
from pathlib import Path

# It writes down what it was asked, then does what the message says: "please wait" holds the reply until the file `go` is there,
# "add a task" is refused a command, and "where are we" gets a longer reply after two steps
CLAUDE = """#!{py}
import json, os, pathlib, sys, time
here = pathlib.Path({here!r})
if "--help" in sys.argv: sys.exit()
said = sys.stdin.read()
with open(here / "heard", "a") as f:
    f.write(json.dumps([said, os.environ.get("GREENLIGHT_FROM"), sys.argv[1:]]) + "\\n")
def say(**e): print(json.dumps(e | {{"session_id": "s-1"}}), flush=True)
def words(t): say(type="stream_event", event={{"type": "content_block_delta", "index": 0, "delta": {{"type": "text_delta", "text": t}}}})
def step(i, cmd, what):
    say(type="assistant", message={{"content": [{{"type": "tool_use", "id": i, "name": "Bash", "input": {{"command": cmd, "description": what}}}}]}})
    say(type="user", message={{"content": [{{"type": "tool_result", "tool_use_id": i, "content": "ok"}}]}})
say(type="system", subtype="init")
long = "where are we" in said.lower()
if long:
    step("u1", "echo board", "Read the board")
    step("u2", "echo checks", "Check the search index")
if (here / "limit").exists():
    say(type="result", result="Claude usage limit reached", is_error=True)
    sys.exit(1)
words("Looking at ")
if (here / "break").exists(): sys.exit(1)
if "please wait" in said:
    while not (here / "go").exists(): time.sleep(0.02)
reply, denied = "Looking at it. [hexes: a] Run it?\\nOptions: Yes | No", []
if long:
    reply = ("**Sign-in** waits on you, and two goals are moving:\\n\\n- Search has passed its checks and is in review\\n- Receipts stopped when its agent did\\n\\n"
             "Should I start the receipts agent again?\\nOptions: Start it again | Leave it")
if "add a task" in said and "(Greenlight, not typed" not in said:
    reply, denied = "I need your OK.", [{{"tool_name": "Bash", "tool_use_id": "t1", "tool_input": {{"command": "echo hello-from-run"}}}}]
say(type="result", result=reply, is_error=False, permission_denials=denied)
"""


def install(here: Path) -> str:
    """Write it into `here`, where it keeps `heard`; the PATH that finds it first."""
    f = here / "claude"
    f.write_text(CLAUDE.format(py=sys.executable, here=str(here)))
    f.chmod(0o755)
    for other in ("codex", "agy", "opencode", "pi", "gemini"):  # or a turn claude can't take would go to the real one
        (here / other).write_text("#!/bin/sh\necho not signed in >&2\nexit 1\n")
        (here / other).chmod(0o755)
    return f"{here}{os.pathsep}{os.environ['PATH']}"
