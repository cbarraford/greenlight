import json
import os
import subprocess
import sys

import chief_perms
import chief_read


def test_read_tool_stdio(gl_home, tmp_path):
    root = tmp_path / "tree"
    root.mkdir()
    (root / "file").write_text("hello")
    (root / "outside").symlink_to(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text('#!/bin/sh\nprintf "%s " "$@"\n')
    gh.chmod(0o700)
    denied = [f"cat {root}/outside/bin/gh", f"ls {root}/..", "gh pr merge 1", "gh pr view 1 ; echo hi",
              "gh pr view --web", "glab mr view -R", "cat '", f"touch {root}/edit", "gh pr view --repo -x"]
    commands = [f"cat {root}/file", f"ls {root}", "gh pr view 544 --repo a/b --json title", *denied]
    requests = [{"method": "initialize", "params": {"protocolVersion": "2025-06-18"}}, {"method": "tools/list"}]
    requests += [{"method": "tools/call", "params": {"name": "chief_read", "arguments": {"command": cmd}}} for cmd in commands]
    requests += [{"method": "unknown"}, {"method": "tools/call", "params": {"name": "chief_read"}}]
    data = ["{broken", "[]"] + [json.dumps({"id": i, **req}) for i, req in enumerate(requests)]
    proc = subprocess.run([sys.executable, chief_read.__file__, json.dumps([str(root)]), "[]"],
                          env=dict(os.environ, PATH=str(bin_dir) + ":" + os.environ["PATH"], GREENLIGHT_HOME=str(gl_home)),
                          input='{"method":"notifications/initialized"}\n' + "\n".join(data), text=True, capture_output=True, check=True)
    results = [json.loads(line) for line in proc.stdout.splitlines()]
    assert results.pop(0)["error"]["code"] == -32700
    assert "tools" in results[0]["result"]["capabilities"] and str(root) in results[1]["result"]["tools"][0]["description"]
    assert [r["result"]["content"][0]["text"] for r in results[2:5]] == ["hello", "file\noutside", commands[2][3:] + " "]
    assert all(r["result"]["isError"] for r in results[5:-2]) and not (root / "edit").exists()
    assert [r["error"]["code"] for r in results[-2:]] == [-32601, -32602]


def test_secrets_in_a_readable_folder_are_refused(gl_home):
    (gl_home / "secrets").mkdir()
    for name in ("web-terminal.token", "secrets/key", "note"):
        (gl_home / name).write_text("s3cret")
    names = ("web-terminal.token", "secrets/key", "note")
    data = [json.dumps({"id": i, "method": "tools/call", "params": {"name": "chief_read", "arguments": {"command": f"cat {gl_home}/{name}"}}})
            for i, name in enumerate(names)]
    proc = subprocess.run([sys.executable, chief_read.__file__, json.dumps([str(gl_home)]), "[]"],
                          env=dict(os.environ, GREENLIGHT_HOME=str(gl_home)), input="\n".join(data), text=True, capture_output=True, check=True)
    token, key, note = [json.loads(line)["result"] for line in proc.stdout.splitlines()]
    assert token["isError"] and key["isError"] and not note.get("isError")
    assert "s3cret" not in json.dumps([token, key]) and note["content"][0]["text"] == "s3cret"


def test_scoped_read_results_and_paging(tmp_path, monkeypatch):
    tree = tmp_path / "worktree"
    tree.mkdir()
    roots = [str(tree)]
    transcript = tree / "session.jsonl"
    transcript.write_text("x" * chief_read.PAGE + "recent")
    args = {"command": f"cat {transcript}"}
    first = chief_read.call(args, roots)
    assert "offset 32000" in first["content"][0]["text"]
    assert chief_read.call(dict(args, offset=32000), roots)["content"][0]["text"] == "recent"
    transcript.write_text("Chief approval required")
    assert not chief_read.call(args, roots)["isError"]
    for path in (tmp_path, tmp_path / "missing"):
        assert chief_read.call({"command": f"ls {path}"}, roots)["structuredContent"] == {"approval_required": True}
    transcript.unlink()
    assert chief_read.call(args, roots)["isError"]
    transcript.symlink_to(tmp_path / "missing")
    assert chief_read.call(args, roots)["isError"]
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\necho unavailable >&2\nexit 3\n")
    gh.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    failure = chief_read.call({"command": "gh pr list"}, roots)
    assert failure["isError"] and "structuredContent" not in failure
    assert "unavailable" in failure["content"][0]["text"]


def test_nested_exclusion_and_utf8_page(gl_home, tmp_path, monkeypatch):
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    (gl_home / "last.json").write_text(json.dumps({"rows": [{"path": str(path)} for path in (parent, child)]}))
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps([str(parent)]))
    monkeypatch.setattr(chief_perms, "home", lambda: str(gl_home))
    profile = chief_perms.profile()
    assert f"Read(/{child}/**)" in profile["permissions"]["deny"]
    flags = chief_perms.chief_args("codex", profile)
    assert f'"{child}"="none"' in " ".join(flags)
    args = next(flag for flag in flags if flag.startswith("mcp_servers.chief.args="))
    _, roots, excluded = json.loads(args.split("=", 1)[1])
    denied = chief_read.call({"command": f"ls {child}"}, json.loads(roots), json.loads(excluded))
    assert denied["structuredContent"]["approval_required"]
    payload = ("x" * (chief_read.PAGE - 1) + "é").encode()
    assert chief_read.page(payload, 0).endswith("offset 31999]")
    assert chief_read.page(payload[31999:], 31999) == "é"


def test_transcript_link_pinned_at_launch(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    logs = tmp_path / "archived"
    logs.mkdir()
    (logs / "turn").write_text("answer")
    link = tmp_path / "sessions"
    link.symlink_to(logs)
    roots = chief_perms.profile([])["permissions"]["additionalDirectories"]
    assert str(logs.resolve()) in roots
    link.unlink()
    assert chief_read.call({"command": f"cat {logs.resolve()}/turn"}, roots)["content"][0]["text"] == "answer"
