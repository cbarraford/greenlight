"""Read-only stdio MCP tool for Chief. Codex's filesystem sandbox can't grant network to just gh/glab."""
import codecs
import contextlib
import errno
import json
import os
import re
import shlex
import stat
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import chief_perms
import diag

PAGE = 32000
TOOL: dict = {"name": "chief_read", "description": "Run cat FILE, ls DIR, or a read-only gh/glab command. "
        "Other shell commands request one-time user approval, without running.",
        "inputSchema": {"type": "object", "properties": {"command": {"type": "string"},
                        "offset": {"type": "integer", "minimum": 0, "description": "Start byte for the next page"}}, "required": ["command"]},
        "annotations": {"readOnlyHint": True, "destructiveHint": False}}
FORGE = {(cli, group, verb) for cli, group, verbs in chief_perms.FORGE_READS for verb in verbs}
OPTIONS = {"--repo", "-R", "--json", "--limit", "-L", "--state", "--author", "--assignee"}


def forge_read(args):
    if tuple(args[:3]) not in FORGE:
        return False
    # Only data arguments. In particular no browser, plugins, templates, or file options.
    rest = iter(args[3:])
    for word in rest:
        if word in OPTIONS:
            if not re.fullmatch(r"[\w@][\w.,/@-]*", next(rest, "")):
                return False
        elif not (word.isdecimal() or word in ("--comments", "--name-only", "--patch", "--log", "--log-failed")):
            return False
    return True


class NeedsApproval(Exception):
    """The command was never executed."""


def page(data, offset):
    if len(data) <= PAGE:
        return data.decode(errors="replace")
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    text = decoder.decode(data[:PAGE])
    consumed = PAGE - len(decoder.getstate()[0])
    return f"{text}\n[More available with offset {offset + consumed}]"


def local_read(action, name, roots, offset, excluded):
    # Check membership before touching the filesystem. Pin every component below
    # the trusted root so a concurrent checkout cannot redirect an open via a link.
    path = Path(os.path.abspath(name))
    root = next((root for root in roots if path.is_relative_to(root)), None)
    if not root or any(path.is_relative_to(other) for other in excluded):
        raise NeedsApproval
    parts = path.relative_to(root).parts
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with contextlib.ExitStack() as stack:
        fd = os.open(root, flags | os.O_DIRECTORY)
        stack.callback(os.close, fd)
        for index, part in enumerate(parts):
            mode = os.O_DIRECTORY if index < len(parts) - 1 or action == "ls" else 0
            fd = os.open(part, flags | mode, dir_fd=fd)
            stack.callback(os.close, fd)
        if action == "ls":
            return page("\n".join(sorted(os.listdir(fd))).encode()[offset:], offset)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise NeedsApproval
        return page(os.pread(fd, PAGE + 1, offset), offset)


def read(command, roots, offset, excluded):
    args = shlex.split(command)
    if len(args) == 2 and args[0] in ("cat", "ls"):
        return local_read(args[0], args[1], roots, offset, excluded)
    if not forge_read(args):
        raise NeedsApproval
    with diag.span("cmd", tool=args[0], sub=args[1]):
        result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                timeout=30, check=True, env=dict(os.environ, GH_PROMPT_DISABLED="1", GH_PAGER="cat", PAGER="cat"))
    return page(result.stdout[offset:], offset)


def call(arguments, roots, excluded=()):
    command = arguments["command"]
    offset = arguments.get("offset", 0)
    if not isinstance(command, str) or not isinstance(offset, int) or offset < 0:
        raise TypeError
    try:
        output = read(command, roots, offset, excluded)
    except NeedsApproval:
        return {"content": [{"type": "text", "text": "Chief approval required"}], "isError": True,
                "structuredContent": {"approval_required": True}}
    except subprocess.CalledProcessError as error:
        message = page(error.stdout, 0) if error.stdout else str(error)
        return {"content": [{"type": "text", "text": message}], "isError": True}
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError) as error:
        message = "Cannot follow a link" if getattr(error, "errno", None) == errno.ELOOP else str(error)
        return {"content": [{"type": "text", "text": message}], "isError": True}
    return {"content": [{"type": "text", "text": output}], "isError": False}


def respond(request, roots, excluded):
    method = request.get("method")
    params = request.get("params") or {}
    if method == "initialize":
        return {"protocolVersion": params["protocolVersion"], "serverInfo": {"name": "chief", "version": "1"},
                "capabilities": {"tools": {}}}
    if method == "tools/list":
        return {"tools": [TOOL | {"description": TOOL["description"] + " Read roots: " + json.dumps(roots)}]}
    if method == "tools/call" and params.get("name") == TOOL["name"]:
        return call(params["arguments"], roots, excluded)
    return None


def serve(roots, excluded):
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            print(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}), flush=True)
            continue
        if not isinstance(request, dict):
            continue
        if "id" not in request:
            continue
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        try:
            result = respond(request, roots, excluded)
            if result is None:
                reply["error"] = {"code": -32601, "message": "Unknown method"}
            else:
                reply["result"] = result
        except (KeyError, TypeError, AttributeError):
            reply["error"] = {"code": -32602, "message": "Invalid parameters"}
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    diag.install("chief_read")
    serve(json.loads(sys.argv[1]), json.loads(sys.argv[2]))
