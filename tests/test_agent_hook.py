"""Unit tests for scripts/agent_hook.py: shell segmentation, git bypass detection, and Claude/Antigravity hooks."""
import io
import json
import os
import pwd
import subprocess
import sys
import time
from unittest import mock

import pytest

import agent_hook


def test_split_shell_segments_handles_operators_quotes_continuations_and_unclosed():
    assert agent_hook._split_shell_segments("echo a && git status | cat; ls || true") == [
        ["echo", "a"],
        ["git", "status"],
        ["cat"],
        ["ls"],
        ["true"],
    ]
    assert agent_hook._split_shell_segments('git commit -m "a && b; c" && git push') == [
        ["git", "commit", "-m", "a && b; c"],
        ["git", "push"],
    ]
    assert agent_hook._split_shell_segments("git commit \\\n  --no-verify -m hi") == [
        ["git", "commit", "--no-verify", "-m", "hi"],
    ]
    # Unclosed quote falls back to whitespace split without raising ValueError
    segs = agent_hook._split_shell_segments('git commit --no-verify -m "unterminated')
    assert segs == [["git", "commit", "--no-verify", "-m", '"unterminated']]
    assert agent_hook._split_shell_segments("") == []


def test_strip_env_wrappers_and_parse_git_segment():
    assert agent_hook._strip_env_wrappers(["FOO=1", "BAR=baz", "env", "command", "nohup", "time", "git", "status"]) == [
        "git",
        "status",
    ]
    # sudo is not stripped as an env wrapper
    assert agent_hook._strip_env_wrappers(["sudo", "git", "status"]) == ["sudo", "git", "status"]

    assert agent_hook._parse_git_segment(["echo", "git"]) == (None, [], None)
    assert agent_hook._parse_git_segment(["/usr/bin/git", "-C", "/tmp/r", "--no-pager", "commit", "-m", "hi"]) == (
        "commit",
        ["-m", "hi"],
        None,
    )
    assert agent_hook._parse_git_segment(["git", "--git-dir", ".git"]) == (None, [], None)

    sub, args, reason = agent_hook._parse_git_segment(["git", "-c", "core.hooksPath=/dev/null", "commit"])
    assert sub is None and args == [] and reason and "hooksPath" in reason

    sub2, args2, reason2 = agent_hook._parse_git_segment(["git", "-cCore.HooksPath=/tmp", "push"])
    assert sub2 is None and args2 == [] and reason2 and "hooksPath" in reason2


def test_short_flags_and_detect_hook_bypass_edge_cases():
    assert agent_hook._short_flags_contain_n("-n") is True
    assert agent_hook._short_flags_contain_n("-anm") is True
    assert agent_hook._short_flags_contain_n("-mn") is False  # -m consumes 'n' as message text
    assert agent_hook._short_flags_contain_n("-am") is False

    # Allowed commands: -- terminates options, push -n is --dry-run, -m value contains --no-verify
    assert agent_hook.detect_hook_bypass("git commit -- -n --no-verify") is None
    assert agent_hook.detect_hook_bypass("git push -n origin main") is None
    assert agent_hook.detect_hook_bypass("git commit -m --no-verify") is None
    assert agent_hook.detect_hook_bypass("git status --no-verify") is None

    # Blocked commands via wrappers, pipelines, and short flags
    assert agent_hook.detect_hook_bypass("FOO=1 env git commit -an -m msg") is not None
    assert agent_hook.detect_hook_bypass("ls && /usr/local/bin/git push origin main --no-verify") is not None


def test_deleting_the_real_greenlight_home_is_blocked(tmp_path, monkeypatch):
    """Strings only: nothing here ever runs."""
    home = tmp_path / "home"
    (home / ".greenlight").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    env = {"HOME": str(home), "GREENLIGHT_HOME": str(home / ".greenlight")}
    wiped_a_live_install = """cat > /tmp/t.py <<'E'
print("it's a test")
E
python3 -m pytest -q tests/test_x.py 2>&1 | tail -4; git status --short; rm -rf "$GREENLIGHT_HOME\""""
    blocked = [
        wiped_a_live_install, 'rm -rf "${GREENLIGHT_HOME}"', "rm -rf ${GREENLIGHT_HOME:?}",
        'rm -rf "${GREENLIGHT_HOME:?must be set}"', 'rm -rf "${GREENLIGHT_HOME:-$(mktemp -d)}"',
        'rm -rf "${GREENLIGHT_HOME:-${TMPDIR}}"', 'rm -rf "${GREENLIGHT_HOME}"/*',
        'rm -rf "${GREENLIGHT_HOME}"/**', "rm -rf ~/.greenlight/*/",
        'rm -rf /tmp/foo#bar "$GREENLIGHT_HOME"',
        "rm -fr ~/.greenlight/", "rm -r -f $HOME/.greenlight", "/bin/rm --recursive ~/.greenlight*", "sudo rm -Rf ~", "rm -rf /*",
        f"rm -rf \\\n  {home}/.greenlight", f"rm -rf {home}/.green\\\nlight",
        """bash -c 'rm -rf "$GREENLIGHT_HOME"'""", """bash -c 'rm -rf "${GREENLIGHT_HOME:?must be set}"'""",
        "(cd /tmp && rm -rf $GREENLIGHT_HOME)",
        'export GREENLIGHT_HOME="${GREENLIGHT_HOME:-$(mktemp -d)}"; pytest; rm -rf "$GREENLIGHT_HOME"',
        "( export GREENLIGHT_HOME=$(mktemp -d); pytest )\nrm -rf $GREENLIGHT_HOME",
    ]
    for cmd in blocked:
        assert agent_hook.detect_home_delete(cmd, env), cmd
        assert agent_hook.detect_home_delete(cmd, {"HOME": str(home)}), cmd  # unset: scripts fall back to ~/.greenlight
    for cmd in ("rm -rf /tmp/gl-test", 'T=$(mktemp -d); rm -rf "$T"', 'for d in a b; do rm -rf "$d"/*; done', "rm -f ~/.greenlight/x.json",
                "rm -rf ~/.greenlight/diag/profiles", "rm -rf ~/.greenlight-old", "rm -rf build ./dist", "docker run --rm -it ~", "ls ~/.greenlight",
                "which rm\ncp -r ~/.greenlight /tmp/backup", "# do not use rm\ngrep -r foo ~/.greenlight", ""):
        assert agent_hook.detect_home_delete(cmd, env) is None, cmd

    # Spaces, brackets, custom GREENLIGHT_HOME, symlinked ~/.greenlight, and environ["HOME"] distinct from os.environ["HOME"]
    spaced_home = tmp_path / "Jane Doe"
    (spaced_home / ".greenlight").mkdir(parents=True)
    spaced_env = {"HOME": str(spaced_home), "GREENLIGHT_HOME": str(spaced_home / ".greenlight")}
    assert agent_hook.detect_home_delete(f'rm -rf "{spaced_home}/.greenlight"', spaced_env)
    assert agent_hook.detect_home_delete(f"rm -rf {str(spaced_home).replace(' ', r'\ ')}/.greenlight", spaced_env)
    assert agent_hook.detect_home_delete(f"""bash -c 'rm -rf "{spaced_home}/.greenlight"'""", spaced_env)
    assert agent_hook.detect_home_delete("rm -rf $HOME/.greenlight", {"HOME": str(spaced_home)})
    assert agent_hook.detect_home_delete('rm -rf "/tmp/my home/other"', {"HOME": "/tmp/my"}) is None

    bracket_home = tmp_path / "work[1]" / ".greenlight"
    bracket_home.mkdir(parents=True)
    bracket_env = {"HOME": str(home), "GREENLIGHT_HOME": str(bracket_home)}
    assert agent_hook.detect_home_delete('rm -rf "$GREENLIGHT_HOME"', bracket_env)
    assert agent_hook.detect_home_delete('rm -rf "$GREENLIGHT_HOME"/*', bracket_env)
    assert agent_hook.detect_home_delete(f'rm -rf "{bracket_home}"', bracket_env)

    sym_home = tmp_path / "symhome"
    live_dir = tmp_path / "live_data"
    sym_home.mkdir()
    live_dir.mkdir()
    (sym_home / ".greenlight").symlink_to(live_dir)
    sym_env = {"HOME": str(sym_home), "GREENLIGHT_HOME": str(sym_home / ".greenlight")}
    assert agent_hook.detect_home_delete('rm -rf "$HOME"', sym_env)
    assert agent_hook.detect_home_delete("rm -rf ~", sym_env)
    assert agent_hook.detect_home_delete(f'rm -rf "{live_dir}"', sym_env)
    assert agent_hook.detect_home_delete("rm -rf ~/.greenlight-old", sym_env) is None

    # Symlink + .. in GREENLIGHT_HOME resolves POSIX-style (not lexically via normpath)
    srv_sub = tmp_path / "srv" / "app" / "subdir"
    srv_live = tmp_path / "srv" / "app" / "live"
    srv_sub.mkdir(parents=True)
    srv_live.mkdir(parents=True)
    (tmp_path / "link").symlink_to(srv_sub)
    dotdot_env = {"HOME": str(home), "GREENLIGHT_HOME": f"{tmp_path / 'link'}/../live"}
    assert agent_hook.detect_home_delete('rm -rf "$GREENLIGHT_HOME"', dotdot_env)
    assert agent_hook.detect_home_delete(f'rm -rf "{srv_live}"', dotdot_env)
    assert agent_hook.detect_home_delete(f'rm -rf "{tmp_path / "live"}"', dotdot_env) is None

    # Trailing /. and /.. in GREENLIGHT_HOME resolve to realpath without adding a bogus ancestor prefix
    assert agent_hook.detect_home_delete(f'rm -rf "{srv_live}"', {"HOME": str(home), "GREENLIGHT_HOME": f"{srv_live}/."})
    sub_dotdot_env = {"HOME": str(home), "GREENLIGHT_HOME": f"{srv_sub}/.."}
    assert agent_hook.detect_home_delete(f'rm -rf "{srv_sub.parent}"', sub_dotdot_env)
    assert agent_hook.detect_home_delete(f'rm -rf "{srv_sub}"', sub_dotdot_env) is None

    # ~username expansion still works when environ["HOME"] is set
    pw = pwd.getpwuid(os.getuid())
    user_env = {"HOME": pw.pw_dir, "GREENLIGHT_HOME": os.path.join(pw.pw_dir, ".greenlight")}
    assert agent_hook.detect_home_delete(f"rm -rf ~{pw.pw_name}/.greenlight", user_env)

    monkeypatch.setenv("GREENLIGHT_HOME", env["GREENLIGHT_HOME"])
    code, message = agent_hook.handle_claude_pre_bash({"tool_input": {"command": wiped_a_live_install}})
    assert code == 2 and message.startswith("Blocked: ")
    assert agent_hook.handle_agy_pre_tool({"toolCall": {"args": {"CommandLine": wiped_a_live_install}}})["decision"] == "deny"


def test_read_payload_and_run_cmd_error_handling(tmp_path):
    with mock.patch("sys.stdin", io.StringIO("")):
        assert agent_hook._read_payload() == {}
    with mock.patch("sys.stdin", io.StringIO("{not json")):
        assert agent_hook._read_payload() == {}
    with mock.patch("sys.stdin", io.StringIO("[1, 2]")):
        assert agent_hook._read_payload() == {}
    with mock.patch("sys.stdin", io.StringIO('{"ok": true}')):
        assert agent_hook._read_payload() == {"ok": True}

    with mock.patch.object(agent_hook.subprocess, "run", side_effect=subprocess.TimeoutExpired(["x"], 1)):
        rc, msg = agent_hook._run_cmd(["x"], tmp_path)
    assert rc == 1 and "TimeoutExpired" in msg


def test_fast_lint_checks_all_app_shell_scripts_and_claude_post_edit(tmp_path):
    # BUG-INFRA-15: _fast_lint must shellcheck all app/*.sh (including release.sh), scripts/*.sh, and .githooks/*
    (tmp_path / "app").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / ".githooks").mkdir()
    (tmp_path / "app" / "build.sh").write_text("#!/usr/bin/env bash\nset -euo pipefail\n")
    (tmp_path / "app" / "release.sh").write_text("#!/usr/bin/env bash\nset -euo pipefail\n")
    (tmp_path / "scripts" / "sync.sh").write_text("#!/usr/bin/env bash\nset -euo pipefail\n")
    (tmp_path / ".githooks" / "pre-commit").write_text("#!/usr/bin/env bash\nset -euo pipefail\n")
    (tmp_path / "scripts" / "check_safety.py").write_text("import sys\nsys.exit(0)\n")

    seen: list[list[str]] = []

    def fake_run(cmd, cwd, timeout=25):
        seen.append(list(cmd))
        return 0, ""

    with (
        mock.patch.object(agent_hook.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"),
        mock.patch.object(agent_hook, "_run_cmd", side_effect=fake_run),
    ):
        assert agent_hook._fast_lint(tmp_path) == []

    sc_cmds = [c for c in seen if c[0] == "shellcheck"]
    assert len(sc_cmds) == 1
    assert str(tmp_path / "app" / "build.sh") in sc_cmds[0]
    assert str(tmp_path / "app" / "release.sh") in sc_cmds[0]
    assert str(tmp_path / "scripts" / "sync.sh") in sc_cmds[0]
    assert str(tmp_path / ".githooks" / "pre-commit") in sc_cmds[0]

    # handle_claude_post_edit runs shellcheck on .sh and .githooks/* files and propagates failures
    with (
        mock.patch.object(agent_hook.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"),
        mock.patch.object(agent_hook, "_run_cmd", return_value=(1, "SC2086 quote var")) as m_run,
    ):
        rc1, msg1 = agent_hook.handle_claude_post_edit(
            {"tool_input": {"file_path": "app/release.sh"}, "cwd": str(tmp_path)}, root=tmp_path
        )
        rc2, msg2 = agent_hook.handle_claude_post_edit(
            {"tool_input": {"file_path": ".githooks/pre-commit"}, "cwd": str(tmp_path)}, root=tmp_path
        )
    assert rc1 == 2 and "SC2086" in msg1
    assert rc2 == 2 and "SC2086" in msg2
    assert m_run.call_count == 2
    assert agent_hook.handle_claude_post_edit({"tool_input": {"file_path": "missing.py"}, "cwd": str(tmp_path)}, root=tmp_path) == (0, "")
    assert agent_hook.handle_claude_post_edit({"tool_input": {}}, root=tmp_path) == (0, "")
    assert json.loads(json.dumps(agent_hook.handle_agy_pre_tool({}))) == {"decision": "ask"}


def test_claude_stop_ask_sends_plain_text_questions_back_once():
    ask = lambda m, **kw: agent_hook.handle_claude_stop_ask({"last_assistant_message": m, **kw})  # noqa: E731
    assert ask("Done.\n\nShould I run a fifth verifier, or do you want to look first?")["decision"] == "block"
    assert ask("Two options above. Let me know which.")["decision"] == "block"
    assert ask("It's your call.")["decision"] == "block"
    assert ask("Why did it fail? A race.\n\nFixed and pushed.") == {}  # the question isn't the last paragraph
    assert ask("Pushed: https://x.test/pr?id=3 and `a?b`.\n\n```\nwhat?\n```") == {}  # URLs and code aren't questions
    assert ask("Want me to merge [#5](https://x.test/pull/5)?")["decision"] == "block"  # a "?" ending a URL is still the question
    assert ask("**Merge https://x.test/pull/5?**")["decision"] == "block" and ask('Merge (https://x.test/5?)')["decision"] == "block"
    assert ask("Done.\n\nShould I push?\n\n(Tests: 412 passed.)")["decision"] == "block"  # a note after the ask
    assert ask("Merge (https://x.test/5?)\n\n(note)")["decision"] == "block" and ask("Merge it. Let me know.\n\n(note)")["decision"] == "block"
    assert ask("## What changed?\n\nFixed x and added a test.") == {}  # a heading, answered below
    assert ask("## What changed?\nFixed x.") == {} and ask("## Next\nMerge it?\n\nCI: green.")["decision"] == "block"
    for m in ("#412 is green. Merge it?\n\n(CI: all passed)", "[Merge now?](https://x.test/5)", "_Merge https://x.test/5?_",
              "(Merge https://x.test/5?)."):
        assert ask(m)["decision"] == "block", m
    assert ask("Should I?", stop_hook_active=True) == {}  # once: never loops
    assert ask("") == {} and agent_hook.handle_claude_stop_ask({}) == {}
    with mock.patch.object(agent_hook, "_read_payload", return_value={"last_assistant_message": "OK?"}), \
            mock.patch("sys.stdout", new_callable=io.StringIO) as out:
        assert agent_hook.main(["--claude-stop-ask"]) == 0
    assert json.loads(out.getvalue())["reason"].startswith("You ended your turn on a question")


def test_claude_stop_ask_tells_a_full_send_worker_to_decide(tmp_path, monkeypatch):
    import fullsend
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path / "gl"))
    monkeypatch.setattr(fullsend, "STATE", tmp_path / "gl", raising=False)
    wt, other = tmp_path / "wt", tmp_path / "other"
    nested = wt / "nested"  # another checkout inside the member's
    for d in (wt / "sub", other, wt / ".git", nested / ".git"):
        d.mkdir(parents=True)
    fullsend.set_member(str(wt), "ws", "ws", True, wid="w1", branch="b")
    say = lambda cwd: agent_hook.handle_claude_stop_ask({"cwd": str(cwd), "last_assistant_message": "Use A or B?"})  # noqa: E731
    for d in (wt, wt / "sub"):  # the agent may have cd'd
        assert say(d)["decision"] == "block" and "Take your own recommendation" in say(d)["reason"], d
        assert "Stop only for something irreversible" in say(d)["reason"]
    assert say(other)["reason"] == say(nested)["reason"] == agent_hook.ASK_REASON
    monkeypatch.setattr(fullsend, "members", mock.Mock(side_effect=OSError("unreadable")))
    assert say(wt)["reason"] == agent_hook.ASK_REASON


def test_codex_move_checks_destination_from_tool_cwd(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "check_safety.py").write_text("raise SystemExit('unsafe move')\n")
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "new name.js").write_text("// moved\n")
    patch = ("*** Begin Patch\r\n*** Update File: old.js\r\n*** Move to: new name.js\r\n"
             "@@\r\n-// old\r\n+// moved\r\n*** End Patch")
    payload = {"cwd": str(nested), "tool_input": {"command": patch}}
    code, message = agent_hook.handle_codex_post_edit(payload, root=tmp_path)
    assert code == 2 and "unsafe move" in message


def test_registered_quality_hooks(tmp_path):
    """Run the tracked commands against a synthetic checkout, including paths with spaces."""
    import os
    import re
    import shutil

    repo = tmp_path / "test checkout"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for name in ("agent_hook.py", "rm_guard.py", "hook_relay.py", "diag.py"):
        shutil.copy(agent_hook.ROOT / "scripts" / name, scripts)
    (scripts / "check_safety.py").write_text("raise SystemExit('synthetic safety failure')\n")
    (scripts / "edited file.py").write_text("pass\n")
    env = dict(os.environ, HOME=str(tmp_path), CLAUDE_PROJECT_DIR=str(repo))

    def run(event, tool, args, **extra):
        group, = [g for g in config[event] if re.search(g["matcher"], tool)]
        hook, = group["hooks"]
        assert hook["type"] == "command"
        payload = {"toolCall": {"name": tool, "args": args}} if agy else {"tool_name": tool, "tool_input": args}
        payload.update(cwd=str(scripts), **extra)
        return subprocess.run(["sh", "-c", hook["command"]], input=json.dumps(payload), env=env,
                              cwd=repo / folder if agy else scripts, text=True, capture_output=True)

    for folder, filename, edits in (
        (".claude", "settings.json", ["Edit", "Write"]),
        (".agents", "hooks.json", ["write_file", "edit_file"]),
        (".codex", "hooks.json", ["apply_patch"]),
    ):
        agy = folder == ".agents"
        (repo / folder).mkdir()
        file = repo / folder / filename
        shutil.copy(agent_hook.ROOT / folder / filename, file)
        config = json.loads(file.read_text())["greenlight-quality-guards" if agy else "hooks"]
        for cmd, deny in (("git commit -n", True), ("git status", False)):
            result = run("PreToolUse", "run_command" if agy else "Bash", {"CommandLine" if agy else "command": cmd})
            if agy:
                assert result.returncode == 0 and json.loads(result.stdout)["decision"] == ("deny" if deny else "ask")
            else:
                assert result.returncode == (2 if deny else 0), result.stderr
                assert not result.stdout  # never pre-approve
        for edit in edits:
            args = {"Path" if agy else "file_path": "edited file.py"}
            if edit == "apply_patch":
                args = {"command": "*** Begin Patch\n*** Add File: a.txt\n+ok\n*** Update File: edited file.py\n@@\n+pass\n*** End Patch"}
                crlf = run("PostToolUse", edit, {"command": args["command"].replace("\n", "\r\n")})
                assert crlf.returncode == 2 and "synthetic safety failure" in crlf.stderr
            result = run("PostToolUse", edit, args)
            assert result.returncode == (0 if agy else 2), result.stderr
            if agy:
                assert "synthetic safety failure" in json.loads(result.stdout)["overwriteResult"]
                failed = run("PostToolUse", edit, args, error="write failed")
                assert json.loads(failed.stdout) == {}
            else:
                assert result.stderr.count("synthetic safety failure") == 1


def test_quick_start_skill_discovery(tmp_path):
    import os
    import shutil

    repo = tmp_path / ".claude/skills/greenlight"
    repo.mkdir(parents=True)
    for folder in (".claude/skills", ".agents/skills", "scripts", "prompts"):
        shutil.copytree(agent_hook.ROOT / folder, repo / folder, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(agent_hook.ROOT / "SKILL.md", repo, follow_symlinks=False)
    env = dict(os.environ, HOME=str(tmp_path), CODEX_HOME=str(tmp_path / ".codex"))
    section = (agent_hook.ROOT / "README.md").read_text().split("### Skills and repository checks")[1]
    commands = section.split("```bash\n")[1].split("make setup-hooks")[0]
    subprocess.run(["bash", "-eu", "-c", commands], cwd=repo, env=env, check=True)
    for personal, project, pane in (
        (".claude", ".claude", ".claude"),
        (".agents", ".agents", ".codex"),
        (".gemini/config", ".agents", ".gemini/config"),
    ):
        # Codex traverses directory links but silently skips symlinked SKILL.md files.
        assert (tmp_path / personal / "skills/greenlight").samefile(repo)
        assert (repo / project / "skills/harness").samefile(repo / ".claude/skills/harness")
        for base, name in ((tmp_path / personal, "greenlight"), (repo / project, "harness"),
                           (tmp_path / pane, "greenlight-pane")):
            skill = base / "skills" / name / "SKILL.md"
            assert skill.is_file() and not skill.is_symlink()
            lines = skill.read_text().splitlines()
            assert lines[:2] == ["---", f"name: {name}"] and "---" in lines[3:]
            assert lines[2].startswith("description: ")
            description = lines[2].removeprefix("description: ")
            assert description.strip() and ": " not in description
        installed = tmp_path / pane / "skills/greenlight-pane/SKILL.md"
        assert installed.read_bytes() == (repo / "prompts/pane-skill.md").read_bytes()


def test_detect_unsafe_rm_blocks_incident_and_allows_guarded_variants(tmp_path, monkeypatch):
    """Strings and temp-script files only: nothing destructive ever runs."""
    blocked = [
        # Exact 2026-12-27 incident pattern
        "rm -rf $E/srv /main /wt /gl",
        'rm -rf "$E/srv"',
        'rm -rf "$E"/srv',
        'rm -rf "${E}/srv"',
        'rm -rf "${E?}/srv"',
        'rm -rf "${E:-}/srv"',
        'rm -rf "${E:-/tmp/x}/srv"',
        'rm -rf "$1/srv"',
        'rm -rf "$E"',
        'rm -rf "${E:?}/srv"',  # missing set -u
        'rm -rf "${E:?}/srv"; set -u',  # set -u after rm
        'set -u; set +u; rm -rf "${E:?}/srv"',  # set +u turns nounset off
        'set -o nounset; set +o nounset; rm -rf "${E:?}/srv"',
        '(set -u; echo ok); rm -rf "${E:?}/srv"',  # set -u scoped to subshell
        'false && set -u; rm -rf "${E:?}/srv"',  # conditional set -u never runs
        'false &&\nset -u; rm -rf "${E:?}/srv"',  # conditional set -u across newline
        'if set -u; then rm -rf "${E:?}/srv"; fi',  # conditional clause
        'if false; then set -u; fi; D="$E/srv"; rm -rf "${D:?}"',  # branch body
        'f() { :; set -u; }; D="$E/srv"; rm -rf "${D:?}"',  # uncalled function body
        'function f { :; }; cd /; rm -rf srv',
        'for d in $X; do set -u; done; D="$E/srv"; rm -rf "${D:?}"',
        'case x in x) :; set -u;; esac; D="$E/srv"; rm -rf "${D:?}"',
        'if false; then echo done; set -u; fi; D="$E/srv"; rm -rf "${D:?}"',
        'env set -u; D="$E/srv"; rm -rf "${D:?}"',
        'false && { :; set -u; }; D="$E/srv"; rm -rf "${D:?}"',  # conditional block
        'set -u; E=" "; rm -rf ${E:?}/srv',  # unquoted ${E:?} still word-splits whitespace to /srv
        'E=" "; bash -uc "rm -rf ${E:?}/srv"',
        'set -u; eval "rm -rf ${E:?}/srv"',
        'set -u; rm -rf "$E/srv"',  # missing ${E:?}
        'set -u; rm -rf "${E:?}/$SUB"',  # second variable unguarded
        'set -u; rm -rf "${E?}/srv"',  # ? without : allows empty string
        # Comments and mid-word # must not swallow newlines or following commands
        "E=''; echo cleanup # reset\nrm -rf $E/srv",
        "set -e # strict\nrm -rf $E/srv",
        "echo PR#12; rm -rf $E/srv",
        '[ $# -gt 0 ] && rm -rf "$1/srv"',
        "echo ${P#/}; rm -rf $E/srv",
        # Command substitution (quoted & unquoted) in target or wrapping unsafe rm
        'set -u; rm -rf "$(mktemp -d)/srv"',
        'rm -rf $(printf %s "$E")/srv',
        "rm -rf $(cat /tmp/rigpath)/srv",
        'set -u; rm -rf "`pwd`/srv"',
        'echo "$(rm -rf $E/srv)"',
        'echo > "$(rm -rf /srv; echo out)"',
        'cat <<< "$(rm -rf /srv)"',
        "echo \"$(bash <<'EOF'\nrm -rf /srv\nEOF\n)\"",
        # Literal root, top-level, shared temp roots, and relative targets after cd
        "rm -rf /",
        "rm -rf /*",
        "rm -rf ~",
        "rm -rf ~/*",
        "rm -rf ~/..",
        f"rm -rf {os.path.expanduser('~')}",
        "cd ~ && rm -rf *",
        "cd; rm -rf *",
        "rm -rf /srv",
        "rm -rf /srv/",
        "rm -rf /srv/*",
        "rm -rf /srv/***",
        "rm -rf /srv /main /wt /gl",
        "rm -rf /tmp",
        "rm -rf /tmp/*",
        "rm -rf /var/tmp/*",
        "rm -rf /tmp/verify-abc/..",
        "rm -rf /tmp/a/../../srv",
        "cd / && rm -rf srv",
        "true && cd / && rm -rf srv",
        "true && true\ncd /\nrm -rf srv",
        "if true; then cd /; rm -rf srv; fi",
        "cd /tmp/rig && cd .. && rm -rf *",
        "cd /; pushd -n /tmp/rig; rm -rf srv",
        "cd /; pushd /tmp/rig; popd; rm -rf srv",
        "pushd /; popd +1; rm -rf srv",
        "pushd /; popd +" + ("9" * 4500) + "; rm -rf srv",
        "pushd /; popd -" + ("9" * 4500) + "; rm -rf srv",
        "cd /; pushd -n /nonexistent/rig; popd; rm -rf srv",
        "cd /; pushd -n /nonexistent/rig; pushd; rm -rf srv",
        "cd /; unset OLDPWD; cd -; rm -rf srv",
        "cd /; OLDPWD=; cd -; rm -rf srv",
        "cd /; OLDPWD=/nope cd -; rm -rf srv",
        "unset PWD; cd /; cd -; rm -rf srv",
        "cd /; pushd /tmp/rig; pushd; rm -rf srv",
        "cd /tmp/rig; pushd -n /; popd; rm -rf srv",
        "cd /; cd /tmp/rig; cd -; rm -rf srv",
        "cd /; builtin cd /tmp/no-such-rig; rm -rf srv",
        "time cd /; rm -rf srv",
        "cd /; env cd /tmp/rig; rm -rf srv",
        "cd /srv && rm -rf *",
        "cd /tmp && rm -rf *",
        'cd "$E/srv" && rm -rf *',
        'cd "$E/srv" && cd data && rm -rf *',
        'cd "$E/srv" && cd - && rm -rf *',
        'cd "$E/srv"; false && cd /tmp/rig; rm -rf *',
        'cd "$E/srv" && bash -c "rm -rf *"',
        'cd "$E/srv" && eval "rm -rf *"',
        'cd "$E/srv" && echo "$(rm -rf *)"',
        'pushd "$E/srv" && rm -rf *',
        'CDPATH= cd "$E/srv" && rm -rf *',
        # Wrappers (bare & path-qualified), loops, subshells, find/xargs, eval, trap, outer-expanded single quotes
        "bash -c 'rm -rf $E/srv'",
        'bash -c "rm -rf \'$E/srv\'"',
        'sh -c "rm -rf $E/srv"',
        'set -u; bash -c \'rm -rf "${E:?}/srv"\'',  # child bash does not inherit parent set -u
        "sudo rm -rf $E/srv",
        "/usr/bin/sudo rm -rf $E/srv",
        "/usr/bin/env rm -rf $E/srv",
        "FOO=1 env -u BAR rm -rf $E/srv",
        "timeout 5 rm -rf $E/srv",
        "eval 'rm -rf $E/srv'",
        'eval "rm -rf \'$E/srv\'"',
        'trap \'rm -rf "$E/srv"\' EXIT',
        'trap "rm -rf \'$E/srv\'" EXIT',
        "(cd /tmp && rm -rf $E/srv)",
        'for d in a b; do rm -rf "$d/srv"; done',
        "find /tmp/x -exec rm -rf $E/srv +",
        'find "$E/srv" -mindepth 1 -exec rm -rf {} +',
        'find "$E/srv" -type f -exec rm -f {} +',
        'cd "$E/srv" && find -mindepth 1 -delete',
        "find -O3 /srv -delete",
        "find /srv -delete",
        r"find . -exec sh -c 'rm -rf $E/srv' \;",
        "xargs rm -rf $E/srv",
        "xargs --arg-file /tmp/l rm -rf /srv",
        "echo a | xargs --replace rm -rf {}",
        "echo a | xargs -J % rm -rf %",
        'echo "$E/srv" | xargs rm -rf',
        "echo a | xargs sh -c 'rm -rf $E/srv' _",
        "echo a | xargs -l sh -c 'rm -rf /srv'",
        "xargs -0n 1 rm -rf /srv",
        "echo a | xargs -I % -S 4096 rm -rf %",
        "echo a | xargs -R 2 -I % rm -rf %",
        "env -iC /tmp rm -rf /srv",
        "sudo -nu root rm -rf /srv",
        "timeout -vk 5 10 rm -rf /srv",
        "rm -rf -- \"$E/srv\"",
        "/bin/rm --recursive --force $E/srv",
        # ANSI-C $'...' escapes and unterminated quotes
        r"echo $'it\'s'; rm -rf $E/srv",
        r"bash -c $'echo ok\nrm -rf /srv'",
        # Heredocs (adjacent, >> append, pipelines, tee, groups, multi-line quotes, $(cat <<'EOF'), <<<, ((1<<n)))
        "bash <<'EOF'\nrm -rf $E/srv\nEOF",
        "bash<<'EOF'\nrm -rf /srv\nEOF",
        "bash <<EOF\nrm -rf '$E/srv'\nEOF",
        "bash -s -- arg <<'EOF'\nrm -rf /srv\nEOF",
        "bash /dev/stdin <<'EOF'\nrm -rf /srv\nEOF",
        "bash /dev/./stdin <<'EOF'\nrm -rf /srv\nEOF",
        "bash /proc/self/fd/./0 <<'EOF'\nrm -rf /srv\nEOF",
        "bash --rcfile /dev/null <<'EOF'\nrm -rf /srv\nEOF",
        "bash --init-file /dev/null <<'EOF'\nrm -rf /srv\nEOF",
        "bash -uO extglob <<'EOF'\nrm -rf /srv\nEOF",
        "bash <<< 'rm -rf /srv'",
        "cat <<'EOF' | bash\nrm -rf /srv\nEOF",
        "cat <<'EOF' | (bash)\nrm -rf /srv\nEOF",
        "cat <<'EOF' |& bash\nrm -rf /srv\nEOF",
        "cat <<'EOF' |\nrm -rf /srv\nEOF\nbash",
        "cat <<'EOF' | tee /tmp/rig-tee.sh\nrm -rf $E/srv\nEOF\nbash /tmp/rig-tee.sh",
        "tee /tmp/rig-tee2.sh <<'EOF'\nrm -rf $E/srv\nEOF\nbash /tmp/rig-tee2.sh",
        "if true; then tee /tmp/rig-tee3.sh <<'EOF'\nrm -rf /srv\nEOF\nfi; bash /tmp/rig-tee3.sh",
        "(bash) <<'EOF'\nrm -rf /srv\nEOF",
        "(bash; echo ok) <<'EOF'\nrm -rf /srv\nEOF",
        "{ bash; } <<'EOF'\nrm -rf /srv\nEOF",
        "{ bash; echo ok; } <<'EOF'\nrm -rf /srv\nEOF",
        "{ bash; if true; then :; fi; } <<'EOF'\nrm -rf /srv\nEOF",
        "echo \"a\nb\"\nbash <<'EOF'\nrm -rf /srv\nEOF",
        "echo a \\\n  b\nbash <<'EOF'\nrm -rf /srv\nEOF",
        "((x=1<<2)); bash <<'EOF'\nrm -rf /srv\nEOF",
        "(( x = ((1) + 2) )); rm -rf /srv",
        "((rm -rf /srv); true)",
        "((true) && (rm -rf /srv))",
        "((true); true)\nrm -rf $E/srv",
        'out="$(n=$((x*(y+1))); rm -rf /srv)"',
        "(cd /; n=$((x*(y+1))); rm -rf srv)",
        "echo $((rm -rf /srv); true)",
        'echo "$((rm -rf /srv); true)"',
        "echo $((1 + $(rm -rf /srv; echo 0)))",
        "echo $(( `rm -rf /srv` + 1 ))",
        'echo "$(( $(rm -rf /srv; echo 1) + 1 ))"',
        "cat <<EOF\n$(( $(rm -rf /srv; echo 1) + 1 ))\nEOF",
        "rm -rf /tmp/rig/$((1+$E))",
        'rm -rf "/tmp/rig/$(( $(echo 1) + 1 ))"',
        'x="$(cat <<< EOF\n)"\nrm -rf /srv # "\nEOF\n# )"',
        "cat <<EOF\n# $(rm -rf /srv)\nEOF",
        "cat > /tmp/setup-rig.sh <<'EOF'\nrm -rf $E/srv\nEOF\nbash /tmp/setup-rig.sh",
        "cat >/tmp/setup-rig2.sh <<'EOF'\nrm -rf $E/srv\nEOF\nsh /tmp/setup-rig2.sh",
        "cat >> /tmp/setup-rig3.sh <<'EOF'\nrm -rf $E/srv\nEOF\nbash /tmp/setup-rig3.sh",
        "cat > /tmp/a.sh <<'A'\nrm -rf /srv\nA\ncat >> /tmp/a.sh <<'B'\ntrue\nB\nbash /tmp/a.sh",
        "E=''; echo '<<EOF'\nrm -rf $E/srv",
        "echo '\n<<EOF\n'; rm -rf $E/srv\necho '\nEOF\n'",
        "git commit -m \"$(cat <<'EOF'\nDon't break\nEOF\n)\"\nrm -rf $E/srv",
        'grep -q ok <<< "ready"\nrm -rf $E/srv',
        "echo $((1<<n))\nrm -rf $E/srv",
        "cat <<EOF\n$(rm -rf $E/srv)\nEOF",
        "cat <<EOF\n'$(rm -rf /srv)'\nEOF",
        "cat <<EOF\nrm -rf $E/srv",  # unclosed heredoc must not swallow lines
        "if rm -rf $E/srv; then echo ok; fi",
        'set -u\nrm -rf "$E/srv"',
        'rm -rf "${E:?}/srv"\nset -u',
        # Fail-closed nesting limit
        "sh -c \"sh -c 'sh -c \\\"sh -c \\\\\\\"sh -c \\\\\\\\\\\\\\\"sh -c \\\\\\\\\\\\\\\\\\\\\\\\\\\\\\\"echo hi\\\\\\\\\\\\\\\\\\\\\\\\\\\\\\\"\\\\\\\\\\\\\\\"\\\\\\\"\\\"'\"",
    ]
    for cmd in blocked:
        assert agent_hook.detect_unsafe_rm(cmd), f"expected block: {cmd!r}"

    allowed = [
        'set -u; rm -rf "${E:?}/srv"',
        'set -u && rm -rf "${E:?}/srv"',
        'true && true\nset -u\nrm -rf "${D:?}/x"',
        'function f { :; }; set -u; rm -rf "${D:?}/x"',
        'pushd "$E/srv"; popd; rm -rf build',
        "cd /; ls; cd -; rm -rf build",
        "bash scripts/post.sh <<'EOF'\nrm -rf /srv\nEOF",
        'echo a | xargs echo rm -rf',
        'set -euo pipefail\nE=$(mktemp -d /tmp/verify-XXXXXX)\nrm -rf "${E:?}/srv" "${E:?}"',
        'set -euo pipefail; out="$(rm -rf "${D:?}/sub" 2>&1)"',
        'set -u; trap \'rm -rf "${E:?}/srv"\' EXIT',
        'set -o nounset; rm -rf "${E:?must be set}/${SUB:?}"',
        'set -u; for d in /tmp/a /tmp/b; do rm -rf "${d:?}"; done',
        "bash -eu -c 'E=$(mktemp -d); rm -rf \"${E:?}/srv\"'",
        "sh -c 'set -u; rm -rf \"${E:?}/srv\"'",
        "bash -u <<'EOF'\nrm -rf \"${E:?}/srv\"\nEOF",
        "rm -rf /tmp/verify-abc123",
        "rm -rf /tmp/verify-abc123/srv",
        'cd "$REPO" && rm -rf /tmp/verify-abc/x 2>/dev/null',
        'cd "$REPO" && find /tmp/rig/a -exec rm -rf {} +',
        'set -u\ncat <<EOF\n$(rm -rf "${E:?}/x")\nEOF',
        "rm -rf build ./dist",
        'rm -f "$E/file"',
        "rm -- -rf",
        'git commit -m "forbid rm -rf $E/srv without set -u"',
        'grep -rn "rm -rf" prompts/verify.md',
        "python3 -c 'assert detect_unsafe_rm(\"rm -rf $E/srv\")'",
        "cat > /tmp/test_only.py <<'EOF'\nCMD = 'rm -rf $E/srv'\nEOF",
        "cat <<'EOF'\n$(rm -rf $E/srv)\nEOF",  # quoted heredoc does not expand $(...)
        "",
    ]
    for cmd in allowed:
        assert agent_hook.detect_unsafe_rm(cmd) is None, f"unexpected block: {cmd!r}"

    # Linear-time trailing-slash, arithmetic-shift, xargs, unclosed-heredoc, and conditional-cd handling.
    t0 = time.monotonic()
    assert agent_hook.detect_unsafe_rm("rm -rf /tmp/" + "/" * 8000 + "x") is None
    assert time.monotonic() - t0 < 0.2
    tracer = sys.gettrace()
    sys.settrace(None)  # the nightly's coverage tracer on Python 3.12 doubles the time: time the parser, not the tracer
    t1 = time.monotonic()
    assert agent_hook.detect_unsafe_rm("((1<<X))\n" * 4000) is None
    assert agent_hook.detect_unsafe_rm("xargs echo" + " rm" * 4000) is None
    assert agent_hook.detect_unsafe_rm("cat <<X\n" * 4000) is None
    assert agent_hook.detect_unsafe_rm("x=$(cat <<EOF\nhi\nEOF\n)\n" * 400) is None
    assert agent_hook.detect_unsafe_rm("x=$(echo hi)\n" * 4000) is None
    cond_cds = " && ".join(f"cd d{i}" for i in range(20))
    assert agent_hook.detect_unsafe_rm(f"{cond_cds} && rm -rf /tmp/verify-ok/sub", cwd=tmp_path) is None
    assert agent_hook.detect_unsafe_rm(f"{cond_cds} && rm -rf sub", cwd=tmp_path)  # capped possible_dirs fails closed on relative rm
    assert time.monotonic() - t1 < 1.0
    sys.settrace(tracer)

    # Pre-written temp rig scripts under a temp root are inspected; repo scripts outside temp roots are not.
    rig_dir = tmp_path / "rig"
    rig_dir.mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    bad_script = rig_dir / "setup.sh"
    bad_script.write_text("#!/usr/bin/env bash\nrm -rf $E/srv /main /wt /gl\n")
    shebang_only = rig_dir / "shebang_only.sh"
    shebang_only.write_text('#!/bin/bash -eu\nE=$(mktemp -d)\nrm -rf "${E:?}/srv"\n')
    good_script = rig_dir / "safe.sh"
    good_script.write_text('#!/usr/bin/env bash\nset -euo pipefail\nE=$(mktemp -d)\nrm -rf "${E:?}/srv"\n')
    loop_script = rig_dir / "self.sh"
    loop_script.write_text(f"#!/bin/bash\nsource {loop_script}\n")

    assert agent_hook.detect_unsafe_rm(f"bash {bad_script}")
    assert agent_hook.detect_unsafe_rm("bash setup.sh", cwd=rig_dir)
    assert agent_hook.detect_unsafe_rm(f"cd {rig_dir} && sh setup.sh")
    assert agent_hook.detect_unsafe_rm(str(bad_script))
    # Explicit `bash script` ignores `#!` flags; direct exec or `bash -u` honors nounset.
    assert agent_hook.detect_unsafe_rm(f"bash {shebang_only}")
    assert agent_hook.detect_unsafe_rm(f"bash -u {shebang_only}") is None
    assert agent_hook.detect_unsafe_rm(str(shebang_only)) is None
    assert agent_hook.detect_unsafe_rm(f"bash {good_script}") is None
    assert agent_hook.detect_unsafe_rm(str(good_script)) is None
    assert agent_hook.detect_unsafe_rm(f"bash {loop_script}") is None  # self-source stops cleanly

    # Checking all possible_dirs: a safe script in one candidate dir must not mask an unsafe script in another.
    dir_a, dir_b = tmp_path / "dir_a", tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "run.sh").write_text('#!/bin/bash\nset -euo pipefail\nrm -rf "${E:?}/x"\n')
    (dir_b / "run.sh").write_text("#!/bin/bash\nrm -rf /srv\n")
    assert agent_hook.detect_unsafe_rm(f"cd {dir_a} && cd {dir_b} && bash run.sh")

    # Rewriting an existing unsafe temp script in the same command supersedes its stale disk content.
    rewrite_cmd = f"cat > {bad_script} <<'EOF'\n#!/bin/bash\nset -euo pipefail\nrm -rf \"${{E:?}}/srv\"\nEOF\nbash {bad_script}"
    assert agent_hook.detect_unsafe_rm(rewrite_cmd) is None
    rewrite_direct = f"cat > {bad_script} <<'EOF'\n#!/bin/bash -eu\nrm -rf \"${{E:?}}/srv\"\nEOF\n{bad_script}"
    assert agent_hook.detect_unsafe_rm(rewrite_direct) is None

    # Outside temp roots: repo scripts like app/build.sh are not falsely blocked.
    import rm_guard

    monkeypatch.setattr(rm_guard, "_temp_roots", lambda: (tmp_path / "other-tmp",))
    assert agent_hook.detect_unsafe_rm(f"bash {bad_script}") is None


@pytest.mark.parametrize("feed", [
    # A saved scratch file read as the shell's stdin.
    "bash < {f}", "bash -s < {f}", "bash -s arg < {f}", "sudo sh < {f}", "bash /dev/stdin < {f}", "bash 0< {f}",
    "cat {f} | bash", "cat < {f} | bash", "cat {f} | tee /dev/null | bash", "cat {f} |& sudo bash -s", "head -n 9 {f} | bash",
    "(bash) < {f}", "{{ bash; }} < {f}", "cat {f} | (bash)", "cat {f} | {{ cd /tmp; bash; }}",
    "(echo '#'; cat {f}) | bash", "{{ cat {f}; }} | bash", "if true; then cat {f}; fi | bash",
    # The same text through a substitution, here-string, or process substitution.
    'bash -c "$(cat {f})"', 'bash -c "$(< {f})"', 'eval "$(cat {f})"', 'bash <<< "$(cat {f})"', 'echo "$(cat {f})" | bash',
    "cat <<< \"$(cat {f})\" | bash", "bash <(cat {f})", "bash < <(cat {f})", "source <(cat {f})", ". /dev/stdin < {f}",
    ". {f}", ". <(cat {f})",
    # Copied to a second file in the same command.
    "cat {f} > {d}/copy.sh; bash {d}/copy.sh", "cat {f} | tee {d}/copy.sh; bash < {d}/copy.sh",
    "{{ echo '#!/bin/bash'; cat {f}; }} > {d}/copy.sh; {d}/copy.sh",
])
def test_scratch_script_fed_to_a_shell_is_read(tmp_path, feed):
    """Every way to hand a shell the file is judged like `bash file`: unsafe text is refused, guarded text runs."""
    script = tmp_path / "cleanup.sh"
    cmd = "unset E; " + feed.format(f=script, d=tmp_path)
    script.write_text("rm -rf $E/srv\n")
    assert agent_hook.detect_unsafe_rm(cmd), cmd
    script.write_text('set -euo pipefail\nrm -rf "${E:?}/srv"\n')
    assert agent_hook.detect_unsafe_rm(cmd) is None, cmd
    # The same file written earlier in this command, before it exists on disk.
    script.unlink()
    inline = "cat > {f} <<'EOF'\n{body}\nEOF\n{cmd}"
    assert agent_hook.detect_unsafe_rm(inline.format(f=script, body="rm -rf $E/srv", cmd=cmd)), cmd
    assert agent_hook.detect_unsafe_rm(inline.format(f=script, body='set -u\nrm -rf "${E:?}/srv"', cmd=cmd)) is None, cmd


def test_literal_text_fed_to_a_shell_is_read(tmp_path):
    f = tmp_path / "w.sh"
    blocked = [
        "unset E; echo 'rm -rf $E/srv' | bash",
        'unset E; echo "rm -rf $E/srv" | bash',
        "echo rm -rf /srv | bash",
        "echo -e 'cd /tmp\\nrm -rf /srv' | bash",
        "printf 'rm -rf $E/srv' | bash",
        "printf '%s\\n' 'cd /tmp' 'rm -rf $E/srv' | bash",
        "printf 'rm -rf %s/srv\\n' \"$E\" | bash",
        "printf 'rm -rf %s/srv' | bash",  # a missing argument prints nothing: /srv
        "printf -- 'cd /\\nrm -rf srv\\n' | sh",
        "cat <<< 'rm -rf $E/srv' | bash",
        "{ echo 'rm -rf $E/srv'; echo true; } | bash",
        "(echo 'rm -rf $E/srv' && echo true) | bash",
        "bash <(echo 'rm -rf $E/srv')",
        "source /dev/stdin <<'EOF'\nrm -rf $E/srv\nEOF",
        f"echo 'rm -rf $E/srv' > {f}; bash {f}",
        f"echo '#!/bin/bash' > {f}; echo 'rm -rf $E/srv' >> {f}; bash {f}",
        f"{{ echo '#!/bin/bash'; echo 'rm -rf $E/srv'; }} > {f}; bash {f}",
        f"echo 'rm -rf $E/srv' | tee {f}; bash {f}",
        # The outer shell expands `$E` before the single quotes mean anything.
        f"echo \"rm -rf '$E/srv'\" > {f}; bash {f}",
        f"cat > {f} <<EOF\nrm -rf '$E/srv'\nEOF\n{f}",
        # Guards written to one file don't vouch for the next one.
        f"{{ echo 'set -u'; {{ echo 'rm -rf \"${{E:?}}/srv\"'; }} > {f}; }}; bash {f}",
        "(echo 'rm -rf $E/srv'; { echo true; }; (echo true)) | bash",
        "echo 'rm -rf $E/srv' | { { cd /tmp; bash; }; }",
        "{ echo 'rm -rf $E/srv'; bash -c true; bash /dev/null; } | bash",
    ]
    allowed = [
        "echo 'set -u; rm -rf \"${E:?}/srv\"' | bash",
        "printf '%s\\n' 'set -u' 'rm -rf \"${E:?}/srv\"' | bash",
        "printf 'rm -rf /tmp/%s/srv\\n' rig | bash",
        "echo 'rm -rf $E/srv' | grep rm",  # nothing runs it
        "echo 'rm -rf $E/srv'; bash -s < /dev/null",
        "(echo 'rm -rf $E/srv'); echo true | bash",
        "{ echo 'rm -rf $E/srv'; }; echo true | bash",
        "{ echo 'rm -rf $E/srv'; { echo true; } | bash; }",
        "diff <(echo 'rm -rf $E/srv') <(echo true)",
        "bash -c 'cat \"$1\"' _ <(echo 'rm -rf $E/srv')",
        "printf '%d%%\\n' 5 | bash",
        "printf | bash; echo | bash; printf -v x y | bash",
        f"echo 'rm -rf $E/srv' > {f}; cat {f}",
        f"echo 'rm -rf $E/srv' > {f}; echo true > {f}; bash {f}",
    ]
    for cmd in blocked:
        assert agent_hook.detect_unsafe_rm(cmd), cmd
    for cmd in allowed:
        assert agent_hook.detect_unsafe_rm(cmd) is None, cmd

    # A write that may be skipped doesn't hide what the file already holds, and a script that feeds itself ends.
    f.write_text("rm -rf $E/srv\n")
    assert agent_hook.detect_unsafe_rm(f"[ -f {f} ] || echo true > {f}; bash {f}")
    f.write_text(f"bash < {f}\ncat {f} | bash\n")
    assert agent_hook.detect_unsafe_rm(f"bash < {f}") is None
    deep = "true"
    for _ in range(300):
        deep = f'echo "$({deep})"'
    assert agent_hook.detect_unsafe_rm(f"{deep} | bash")  # too deep to read: refused, not a crash

    start = time.process_time()
    assert agent_hook.detect_unsafe_rm("(" + "echo true; " * 3000 + "echo true) | bash") is None
    assert agent_hook.detect_unsafe_rm("{ " + "echo true; bash; { echo true; }; " * 1500 + "}") is None
    assert time.process_time() - start < 2


def test_shell_text_follows_groups_pipes_and_redirects(tmp_path):
    """What a shell reads is followed through groups, filters, and saved files, and only when it really gets there."""
    bad, new, guarded, brief = (tmp_path / n for n in ("bad.sh", "new.sh", "guarded.sh", "brief.md"))
    bad.write_text("rm -rf $E/srv\n")
    guarded.write_text('rm -rf "${E:?}/srv"\n')
    brief.write_text("Bad example:\nrm -rf $E/srv\nor `rm -rf $E/srv`\n")
    strict = tmp_path / "strict.sh"
    strict.write_text("set -u\necho hi\n")
    (tmp_path / "two").mkdir()
    (tmp_path / "both.sh").write_text("set -u\n")
    (tmp_path / "two" / "both.sh").write_text('rm -rf "${E:?}/srv"\n')
    say = "echo 'rm -rf $E/srv'"
    blocked = [
        # A write that may be skipped doesn't hide what the file holds.
        f"[ -f {bad} ] || (echo true > {bad}); bash {bad}",
        f"[ -f {bad} ] || {{ echo true; }} > {bad}; bash {bad}",
        f"[ -f {bad} ] || echo true | tee {bad}; bash {bad}",
        f"[ -f {bad} ] || cat > {bad} <<'EOF'\ntrue\nEOF\nbash {bad}",
        f"if false; then (echo true > {bad}); fi; bash {bad}",
        f"f() {{ echo true > {bad}; }}; bash {bad}",
        # Redirecting a shell's output leaves its stdin alone.
        f"cat {bad} | {{ cd /tmp; bash 2>&1; }}",
        f"cat {bad} | {{ cd /tmp; bash -s 2>&1 | tee log; }}",
        f"cat {bad} | (cd /tmp && bash > log)",
        f"cat {bad} 2>/dev/null | bash 2>/dev/null",
        # Filters pass text on into a file.
        f"cat {bad} | sed 's/a/b/' > {new}; bash {new}",
        f"cat {bad} | grep -v '^#' > {new}; bash {new}",
        f"{say} | cat > {new}; bash < {new}",
        f"cat <<'EOF' | sed 's/a/b/' >| {new}\nrm -rf $E/srv\nEOF\nbash {new}",
        "cat > /dev/shm/x.sh <<'EOF'\nrm -rf $E/srv\nEOF\nbash /dev/shm/x.sh",
        f"{say} >& {new}; bash < {new}",
        # Another folder's file of the same name is another file.
        "cat > w.sh <<'EOF'\nrm -rf $E/srv\nEOF\n(cd /var/tmp; echo true > w.sh); bash w.sh",
        # A nested shell reads the same stdin.
        f"cat {bad} | bash -c 'source /dev/stdin'",
        f"{say} | bash -c 'cd /tmp; bash -s'",
        # A group's input reaches a shell behind a filter inside it.
        *(f"{g} <<'EOF'\nrm -rf $E/srv\nEOF" for g in (
            "(cat | bash)", "{ tee log | bash; }", "(sed s/a/b/ | sudo bash -s)", "if true; then cat | bash; fi",
            "while true; do cat | bash; done", "{ tr -d x | bash; }", "{ (cat) | bash; }")),
        f"(cat | bash) < {bad}",
        "cat <<'EOF' | { envsubst | bash; }\nrm -rf $E/srv\nEOF",
        f"cat {bad} > >(bash)", f"cat {bad} > /dev/stdout | bash",
        # The old file's `set -u` doesn't vouch for the text that may have replaced it.
        *(f"{w} {strict} <<'EOF'\nrm -rf \"${{E:?}}/srv\"\nEOF\n{end}bash {strict}" for w, end in (
            ("if true; then cat >", "fi; "), ("[ -f x ] || cat >", ""), ("for i in 1; do cat >", "done; "))),
        f"f()\n{{ echo true > {bad}; }}\nbash {bad}",
        # Nor does a write in a shell that may not run, or an append.
        f"trap 'echo true > {bad}' EXIT; bash {bad}",
        f"[ -f {bad} ] || bash -c 'echo true > {bad}'; bash {bad}",
        f"if false; then bash -c 'echo true > {bad}'; fi; bash {bad}",
        f"find /nowhere -exec sh -c 'echo true > {bad}' \\; ; bash {bad}",
        f"echo true &>> {bad}; bash {bad}",
        # `cd` may have failed, so `both.sh` is either file, and one's `set -u` doesn't guard the other.
        f"[ -d {tmp_path}/two ] && cd {tmp_path}/two; bash < both.sh",
        # Process substitutions among other arguments, and nested or piped input.
        f"cat > {new} <(cat {bad}); bash {new}",
        f"tee {new} < <(cat {bad}); bash {new}",
        f"cat <(cat {bad}) /dev/null | bash",
        "cat <(echo 'cd /') <(echo 'rm -rf srv') | bash",
        f"cat {bad} | bash -c \"$(cat)\"",
        "( (bash) ) <<'EOF'\nrm -rf $E/srv\nEOF", "{ (bash); } <<'EOF'\nrm -rf $E/srv\nEOF",
        f"(case x in x) cat {bad};; esac) | bash",
        f"bash <(cat {bad}) /tmp/rig", f"source <(cat {bad}) arg", f"{{ python3 gen.py; }} > {bad}; bash {bad}",
        # A script file reads the same stdin.
        f"echo 'source /dev/stdin' > {new}; cat {bad} | bash {new}",
        f"echo 'source /dev/stdin' > {new}; {new} < {bad}",
        # Pieces of one line.
        "{ echo -n -e 'rm -rf '; echo -e -n /srv; } | bash",
        "{ printf 'rm -rf '; printf '%s\n' /srv; } | bash",
        f"echo -n 'rm -rf ' > {new}; echo /srv >> {new}; bash {new}",
        # A `-c` script that starts like a flag.
        "bash -c '-n; rm -rf $E/srv'",
        # Not syntax-only: an interactive shell ignores -n, and +n turns it off.
        "bash -in -c 'rm -rf $E/srv'",
        f"bash -n +n {bad}",
        # Text from several commands is one script.
        "{ echo 'cd /'; echo 'rm -rf srv'; } | bash",
        "bash <(echo 'cd /'; echo 'rm -rf srv')",
        f"bash <( (true); cat {bad})",
        f"(bash) < <(cat {bad})",
        f"cat <(cat {bad}) | bash",
        f"bash <((cat {bad}))",
        f"echo true | tee -ia {bad}; bash {bad}",
        f"cat {guarded} | {{ false && bash -u; bash; }}",
        f'bash -c "$(cd {tmp_path} && cat bad.sh)"',
        "printf '%b' 'cd /\\nrm -rf srv\\n' | bash",
        # `$(...)` in a heredoc or among other text.
        f"bash <<EOF\n$(cat {bad})\nEOF",
        f"cat > {new} <<EOF\ncd /tmp\n$(cat {bad})\nEOF\nbash {new}",
        f'bash -c "cd /tmp; $(cat {bad})"',
        f"bash -c \"cd /tmp; `cat '{bad}'`\"",
    ]
    allowed = [
        "{ echo 'set -euo pipefail'; echo 'rm -rf \"${E:?}/srv\"'; } | bash",
        f"bash <(echo 'set -u'; cat {guarded})",
        f'bash -c "set -u; $(cat {guarded})"',
        "{ echo true | bash; } <<'EOF'\nrm -rf $E/srv\nEOF",
        f"if true; then cat > {new} <<'EOF'\nset -u\nrm -rf \"${{E:?}}/srv\"\nEOF\nfi; bash {new}",
        "cat '\0' | bash", "echo a > ~x\0", "bash < ~x\0",
        "echo -n -e 'hello'", "echo -n -n -E hello | bash",
        "case x in <(case y in a", "case x in x) cat <(if true; then (case y in", "bash <( ( { while",  # unfinished
        f"bash -o errexit -n {bad}", f"bash -euo pipefail -n {bad}",
        f"{{ bash -n < {bad}; echo true; }} | bash",
        f"echo \"DIR=$TMPDIR\" > {new}; cat >> {new} <<'EOF'\necho 'Never `rm -rf $E/srv`'\nEOF\nbash {new}",
        "{ printf 'echo '; echo 'rm -rf /srv'; } | bash",
        # Text that went elsewhere.
        f"{{ {say} > notes; echo true; }} | bash",
        f"{{ {say} >&2; echo true; }} | bash",
        f"{{ bash -s < /dev/null; {say}; }} > log",
        f"{{ {say}; bash; }}",
        f"{say} > /dev/null; bash -s < /dev/null",
        f"if grep -q rm {bad}; then echo true; fi | bash",
        f"sed -i 's/a/b/' {bad} | bash",
        # A later overwrite.
        f"{say} > {new}; : > {new}; bash {new}",
        f"{say} > {new}; python3 gen.py > {new}; bash {new}",
        f"mkdir -p d && cat > {bad} <<'EOF'\ntrue\nEOF\nbash {bad}",
        # A brief that quotes a bad example, passed as an argument.
        f"bash -c \"codex exec '$(cat {brief})'\"",
        # Reading a script without running it.
        f"bash -n {bad}", f"bash -n < {bad}", f"cat {bad} | sh -n",
        f"cat {bad} | bash -c 'grep -c rm'",
    ]
    for cmd in blocked:
        assert agent_hook.detect_unsafe_rm(cmd, cwd=tmp_path), cmd
    for cmd in allowed:
        assert agent_hook.detect_unsafe_rm(cmd, cwd=tmp_path) is None, cmd
    # A file that keeps growing by its own size, or is printed many times, stays quick to read.
    start = time.process_time()
    new.write_text("echo ok\n" * 7000)
    assert agent_hook.detect_unsafe_rm(f"echo true > {bad}; " + f"cat {bad} >> {bad}; " * 40 + f"bash {bad}") is None
    assert agent_hook.detect_unsafe_rm("{ " + f"cat {new}; " * 40 + "} | bash") is None
    assert agent_hook.detect_unsafe_rm("echo true" + " | (cat; cat)" * 30 + " | bash") is None
    assert time.process_time() - start < 6
    bad.write_text("rm -rf $E/srv\n")
    assert agent_hook.detect_unsafe_rm(f"bash -x {bad}") and agent_hook.detect_unsafe_rm(f"bash {bad} -n")


def test_guard_keeps_unsafe_text_a_skipped_or_misplaced_write_leaves(tmp_path):
    """A write that may not happen, or that lands in another folder, doesn't hide the script already on disk."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    bad = a / "bad.sh"
    bad.write_text("rm -rf $E/srv\n")
    blocked = [
        f"[ -f {bad} ] || x=$(echo true > {bad}); bash {bad}",
        f"if false; then x=$(echo true > {bad}); fi; bash {bad}",
        f"f() {{ x=$(echo true > {bad}); }}; bash {bad}",
        f"[ -f {bad} ] || cat <<EOF >/dev/null\n$(echo true > {bad})\nEOF\nbash {bad}",
        f"printf '' | xargs -r sh -c 'echo true > {bad}' _; bash {bad}",
        f"f() (echo true > {bad}); bash {bad}",
        f"function f\n{{\necho true > {bad}\n}}\nbash {bad}",
        f"cd {a} && [ -d {b} ] && cd {b}; echo true > bad.sh; bash {bad}",
        "cat > w.sh <<'EOF'\nrm -rf $E/srv\nEOF\n(cd /var/tmp; echo true > w.sh); bash w.sh",
        f"bash -n +o noexec {bad}",
    ]
    for cmd in blocked:
        assert agent_hook.detect_unsafe_rm(cmd), cmd
    allowed = [
        f"echo true > {bad}; bash {bad}",
        f"(echo hi)\n(echo true > {bad}; bash {bad})",  # a plain subshell is no function
        f"cd {a} && [ -d {b} ] && cd {b}; echo true > bad.sh; bash bad.sh",  # the same file, whichever folder it's in
        f"bash -o noexec {bad}",
    ]
    for cmd in allowed:
        assert agent_hook.detect_unsafe_rm(cmd) is None, cmd


def test_guard_reads_filters_and_eval_in_the_order_bash_does(tmp_path):
    files = {"bad": "rm -rf $E/srv\n", "rel": "rm -rf srv\n", "strict": "set -u\n", "guarded": 'rm -rf "${E:?}/srv"\n',
             "brief": "Bad example:\nrm -rf $E/srv\nor `rm -rf $E/srv`\n", "big": "echo ok\n" * 6000}
    for name, text in files.items():
        (tmp_path / f"{name}.sh").write_text(text)
    bad, rel, strict, guarded, brief, big = (tmp_path / f"{name}.sh" for name in files)
    blocked = [
        # A `<(...)` argument is a file of its own: the pipe still feeds the command.
        f"cat {bad} | grep -v -f <(echo '^#') | bash", f"cat {bad} | cat - <(echo '# done') | bash", f"cat {bad} | bash -s <(echo ok)",
        f"{{ grep -v -f <(echo '^#') | bash; }} < {bad}", f"bash --rcfile <(echo ok) {bad}",
        f"echo 'cd /' | cat - {rel} | bash", f"echo 'rm -rf \"${{E:?}}/srv\"' | cat - {strict} | bash",
        f'cat {bad} | eval "$(cat)"', f"cat {bad} | eval 'bash'", f"eval 'bash' < {bad}",
        "echo '# note' | { cat; echo 'rm -rf /srv'; cat; } | bash",
    ]
    for cmd in blocked:
        assert agent_hook.detect_unsafe_rm(cmd, cwd=tmp_path), cmd
    allowed = [
        f"echo 'set -u' | cat - {guarded} | bash",
        "echo 'echo hi' | { cat; echo 'set -u'; echo 'rm -rf \"${E:?}/srv\"'; cat; } | bash",
        f"bash -c \"echo $USER; codex exec '$(cat {brief})'\"",
    ]
    for cmd in allowed:
        assert agent_hook.detect_unsafe_rm(cmd, cwd=tmp_path) is None, cmd
    assert agent_hook.detect_unsafe_rm(f"bash -c \"echo $USER '$E' $(cat {brief})\"", cwd=tmp_path)
    start = time.process_time()
    assert agent_hook.detect_unsafe_rm('bash -c "' + f"$(cat {big});" * 20 + '"', cwd=tmp_path) is None
    assert time.process_time() - start < 4


def test_shortened_recursive_flag_is_recursive(tmp_path):
    """GNU rm accepts any unambiguous start of `--recursive`."""
    full = "--recursive"
    for flag in (full[:n] for n in range(3, len(full) + 1)):
        assert agent_hook.detect_unsafe_rm(f'unset E; rm {flag} "$E/srv"'), flag
        assert agent_hook.detect_unsafe_rm(f"rm --force {flag} /srv"), flag
        assert agent_hook.detect_unsafe_rm(f'set -u; rm {flag} "${{E:?}}/srv"') is None, flag
        assert agent_hook.detect_home_delete(f"rm {flag} ~/.greenlight", {"HOME": str(tmp_path)}), flag
    for flag in ("--force", "--verbose", "--", "--recursively", "--no-preserve-root"):
        assert agent_hook.detect_unsafe_rm(f'rm {flag} "$E/srv"') is None, flag


def test_stdin_script_is_blocked_by_every_registered_guard(tmp_path):
    script = tmp_path / "cleanup.sh"
    script.write_text("rm -rf $E/srv\n")
    for cmd in (f"unset E; bash < {script}", f"unset E; cat {script} | bash", 'unset E; rm --rec "$E/srv"'):
        for mode in ("--claude-guard-rm", "--claude-pre-bash", "--agy-guard-rm", "--agy-pre-tool"):
            agy = mode.startswith("--agy")
            payload = {"toolCall": {"args": {"CommandLine": cmd}}} if agy else {"tool_input": {"command": cmd}}
            res = subprocess.run([sys.executable, agent_hook.__file__, mode], input=json.dumps(payload),
                                 text=True, capture_output=True, check=False)
            if agy:
                assert res.returncode == 0 and json.loads(res.stdout)["decision"] == "deny", (mode, cmd)
            else:
                assert res.returncode == 2, (mode, cmd)


def test_guard_rm_modes_and_wired_harness_hooks(tmp_path, monkeypatch):
    """End-to-end check of --claude-guard-rm, --agy-guard-rm, harness.py settings, and hook_setup.py."""
    import harness
    import hook_setup

    home = tmp_path / "home"
    (home / ".greenlight").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GREENLIGHT_HOME", str(home / ".greenlight"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setitem(harness.CONFIG, "harnesses", {"claude": {"bypass": True}})

    # --claude-guard-rm blocks unsafe rm and ~/.greenlight deletion, but leaves git --no-verify to repo hooks.
    code, msg = agent_hook.handle_claude_guard_rm({"tool_input": {"command": "rm -rf $E/srv /main /wt /gl"}})
    assert code == 2 and "set -u" in msg and "${VAR:?}" in msg
    code_h, _ = agent_hook.handle_claude_guard_rm({"tool_input": {"command": 'rm -rf "$GREENLIGHT_HOME"'}})
    assert code_h == 2
    assert agent_hook.handle_claude_guard_rm({"tool_input": {"command": "git commit -n -m x"}}) == (0, "")
    assert agent_hook.handle_claude_guard_rm({"tool_input": {"command": 'set -u; rm -rf "${E:?}/srv"'}}) == (0, "")

    # --agy-guard-rm denies unsafe rm and asks on safe commands.
    deny = agent_hook.handle_agy_guard_rm({"toolCall": {"args": {"CommandLine": "rm -rf $E/srv"}}})
    assert deny["decision"] == "deny" and "${VAR:?}" in deny["reason"]
    assert agent_hook.handle_agy_guard_rm({"toolCall": {"args": {"CommandLine": 'set -u; rm -rf "${E:?}/srv"'}}}) == {"decision": "ask"}

    # Execute the exact PreToolUse Bash guard commands wired by harness.argv (claude -p) and harness.ask_hook (interactive).
    env = dict(os.environ, HOME=str(home), GREENLIGHT_HOME=str(home / ".greenlight"))
    headless_cmd, _ = harness.argv("claude", "verify it")
    headless_settings = json.loads(headless_cmd[headless_cmd.index("--settings") + 1])
    interactive_settings = json.loads(harness.ask_hook("claude")[1])
    for settings in (headless_settings, interactive_settings):
        bash_group = next(g for g in settings["hooks"]["PreToolUse"] if g["matcher"] == "^Bash$")
        hook_cmd = bash_group["hooks"][0]["command"]
        blocked_res = subprocess.run(
            ["sh", "-c", hook_cmd], input=json.dumps({"tool_input": {"command": "rm -rf $E/srv /main /wt /gl"}}),
            env=env, text=True, capture_output=True, check=False,
        )
        assert blocked_res.returncode == 2 and "Blocked:" in blocked_res.stderr
        ok_res = subprocess.run(
            ["sh", "-c", hook_cmd], input=json.dumps({"tool_input": {"command": 'set -euo pipefail; rm -rf "${E:?}/srv"'}}),
            env=env, text=True, capture_output=True, check=False,
        )
        assert ok_res.returncode == 0, ok_res.stderr

    # Execute the exact global Codex and Antigravity guard commands installed by hook_setup.
    hook_setup.main(["install"])
    codex_hooks = json.loads(hook_setup.codex_path().read_text())["hooks"]["PreToolUse"]
    codex_guard = next(g for g in codex_hooks if g["matcher"] == "^Bash$")["hooks"][0]["command"]
    res_codex = subprocess.run(
        ["sh", "-c", codex_guard], input=json.dumps({"tool_input": {"command": "rm -rf $E/srv"}}),
        env=env, text=True, capture_output=True, check=False,
    )
    assert res_codex.returncode == 2 and "Blocked:" in res_codex.stderr

    agy_hooks = json.loads(hook_setup.agy_path().read_text())[hook_setup.AGY_NAME]["PreToolUse"]
    agy_guard = next(g for g in agy_hooks if g["matcher"] == "^run_command$")["hooks"][0]["command"]
    res_agy = subprocess.run(
        ["sh", "-c", agy_guard], input=json.dumps({"toolCall": {"args": {"CommandLine": "rm -rf $E/srv"}}}),
        env=env, text=True, capture_output=True, check=False,
    )
    assert res_agy.returncode == 0 and json.loads(res_agy.stdout)["decision"] == "deny"


def test_all_verifier_reviewer_and_dispatch_prompts_enforce_test_rig_safety(tmp_path, monkeypatch):
    """Every bundled prompt, repo playbook, and dispatch brief builder carries mktemp -d, set -u + ${VAR:?}, and subagent rule."""
    import bughunt
    import greenlight
    import orchestrate
    from orch import briefs

    root = agent_hook.ROOT
    for rel in (
        "prompts/verify.md",
        ".greenlight/prompts/verify.md",
        "prompts/review.md",
        "prompts/ci.md",
        "prompts/conflicts.md",
        "prompts/threads.md",
        ".greenlight/lifecycle.md",
    ):
        assert briefs.TEST_RIG_SAFETY_RULE in (root / rel).read_text(), rel
    for rel in ("SKILL.md", "AGENTS.md"):
        text = (root / rel).read_text()
        assert "mktemp -d" in text and "set -u" in text and "${VAR:?}" in text and "subagent" in text.lower(), rel

    # Python brief builders and idempotency helper.
    for text in (
        briefs.brief_rules({"stages": []}),
        briefs.publish_brief({"mr": {"sha": "abc1234"}}, head_sha="abc1234", generation="g1", audit_script=root / "scripts/audit.py"),
        bughunt._build_llm_explorer_prompt("c1", tmp_path),
        bughunt._build_patch_prompt({"priority": 1, "oracle": "o", "fixture": "f", "title": "t", "summary": "s"}, tmp_path, "origin/main", "b", "r"),
        bughunt._build_repair_prompt({"title": "t"}, tmp_path, "b", "notes", 1, 2),
        bughunt._build_review_repair_prompt({"title": "t"}, tmp_path, "b", "feedback"),
    ):
        assert briefs.TEST_RIG_SAFETY_RULE in text

    # with_test_rig_safety appends once, never duplicates, and is NOT fooled by incidental `${VAR:?}` mentions.
    once = briefs.with_test_rig_safety("Custom verifier prompt")
    assert briefs.TEST_RIG_SAFETY_RULE in once and briefs.with_test_rig_safety(once) == once
    incidental = briefs.with_test_rig_safety("Document `${VAR:?}` handling in the shell guide")
    assert briefs.TEST_RIG_SAFETY_RULE in incidental

    # orchestrate.brief injects the safety rule even when a user overrides verify.md without it.
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path / "gl"))
    monkeypatch.setattr(greenlight, "STATE", tmp_path / "gl")
    custom = tmp_path / "gl" / "prompts" / "widgets" / "verify.md"
    custom.parent.mkdir(parents=True)
    custom.write_text("Custom verify prompt for {mr} at {sha}.")
    row = {
        "id": "w1", "name": "feat", "card": "feat", "project": "acme/widgets", "branch": "feat",
        "path": str(tmp_path), "goal": "Merge #1",
        "next": {"step": "verified", "owner": "agent", "action": "Verify #1"},
        "mr": {"iid": 1, "ref": "#1", "web_url": "https://example.test/1", "title": "t",
               "source_branch": "feat", "target_branch": "main", "sha": "abc1234", "state": "opened", "role": "author"},
    }
    import ws_state

    monkeypatch.setattr(greenlight, "lifecycle_doc", lambda *_: {"file": "default.md", "rules": "", "checklist": "", "stages": []})
    card = ws_state.load("feat")
    out = orchestrate.brief(row, card)
    assert "Custom verify prompt for #1" in out
    assert "mktemp -d" in out and "set -u" in out and "${VAR:?}" in out and "subagent" in out.lower()

    repair = orchestrate._repair_brief({**row, "_repair": {"summary": "fix", "push_only": False, "may_push": False}}, card, "")
    assert "mktemp -d" in repair and "set -u" in repair and "${VAR:?}" in repair and "subagent" in repair.lower()


def test_rm_guard_direct_import_and_tee_passthrough(tmp_path):
    """Issue #1173: rm_guard can be imported directly and `tee` passes stdin through without dead code in PASS_THROUGH_CMDS."""
    import rm_guard

    assert "tee" not in rm_guard.PASS_THROUGH_CMDS
    assert agent_hook.PASS_THROUGH_CMDS is rm_guard.PASS_THROUGH_CMDS
    assert agent_hook.detect_home_delete is rm_guard.detect_home_delete

    bad = tmp_path / "bad.sh"
    bad.write_text("rm -rf $E/srv\n")
    out = tmp_path / "copied.sh"

    assert rm_guard.detect_unsafe_rm("rm -rf $E/srv")
    assert rm_guard.detect_unsafe_rm('set -u; rm -rf "${E:?}/srv"') is None
    assert rm_guard.detect_home_delete('rm -rf "$GREENLIGHT_HOME"', {"HOME": str(tmp_path)})

    # `tee` is not in PASS_THROUGH_CMDS; it falls through to return stdin and still records file writes.
    assert rm_guard.detect_unsafe_rm("echo 'rm -rf $E/srv' | tee /dev/null | bash")
    assert agent_hook.detect_unsafe_rm("echo 'rm -rf $E/srv' | tee /dev/null | bash")
    assert rm_guard.detect_unsafe_rm(f"echo 'rm -rf $E/srv' | tee {out}; bash {out}")
    assert rm_guard.detect_unsafe_rm(f"cat {bad} | tee -a {out} | bash")
    assert rm_guard.detect_unsafe_rm(f"echo 'set -u; rm -rf \"${{E:?}}/srv\"' | tee {out} | bash") is None


def test_hook_modules_stay_python39_compatible():
    """Hook-path modules run under bare macOS `/usr/bin/python3` (3.9.6): forbid 3.10+ AST grammar (`feature_version=(3, 9)`) and runtime constructs."""
    import ast
    from pathlib import Path

    def _runtime_ann_assigns(stmts):
        for stmt in stmts:
            if isinstance(stmt, ast.AnnAssign):
                yield stmt.annotation
            elif not isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
                for field in ("body", "orelse", "finalbody"):
                    sub = getattr(stmt, field, None)
                    if isinstance(sub, list):
                        yield from _runtime_ann_assigns(sub)
                for handler in getattr(stmt, "handlers", ()):
                    yield from _runtime_ann_assigns(handler.body)

    scripts_dir = Path(agent_hook.__file__).resolve().parent
    for name in ("agent_hook.py", "rm_guard.py", "hook_relay.py", "diag.py", "bins.py"):
        src = (scripts_dir / name).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=name, feature_version=(3, 9))
        has_future_ann = any(
            isinstance(n, ast.ImportFrom) and n.module == "__future__" and any(a.name == "annotations" for a in n.names)
            for n in tree.body
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id == "zip":
                    assert not any(kw.arg == "strict" for kw in node.keywords), f"{name}:{node.lineno}: zip(strict=...) requires 3.10+"
                if node.func.id in ("isinstance", "issubclass") and len(node.args) >= 2:
                    assert not any(isinstance(s, ast.BinOp) and isinstance(s.op, ast.BitOr) for s in ast.walk(node.args[1])), (
                        f"{name}:{node.lineno}: {node.func.id}(..., A | B) requires 3.10+"
                    )
            if not has_future_ann:
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                    args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
                    if node.args.vararg is not None:
                        args.append(node.args.vararg)
                    if node.args.kwarg is not None:
                        args.append(node.args.kwarg)
                    anns = [node.returns, *(a.annotation for a in args)]
                elif isinstance(node, ast.Module | ast.ClassDef):
                    anns = list(_runtime_ann_assigns(node.body))
                else:
                    anns = []
                for ann in anns:
                    if ann is not None:
                        assert not any(isinstance(s, ast.BinOp) and isinstance(s.op, ast.BitOr) for s in ast.walk(ann)), (
                            f"{name}:{ann.lineno}: runtime X | Y annotation requires 3.10+ or future annotations"
                        )


def test_full_send_reason_degrades_cleanly_on_python_version_system_exit(tmp_path, monkeypatch):
    """`_full_send_reason` catches SystemExit from `_gl`'s Python 3.12 guard so `--claude-stop-ask` degrades to ASK_REASON."""
    import builtins

    real_import = builtins.__import__
    attempted: list[str] = []

    def fake_import(name, *args, **kwargs):
        if name == "fullsend":
            attempted.append(name)
            raise SystemExit("greenlight requires Python 3.12+")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "fullsend", raising=False)
    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert agent_hook._full_send_reason(str(tmp_path)) == ""
    assert agent_hook.handle_claude_stop_ask({"last_assistant_message": "Should I push?", "cwd": str(tmp_path)}) == {
        "decision": "block",
        "reason": agent_hook.ASK_REASON,
    }
    assert attempted == ["fullsend", "fullsend"]


def test_agent_hook_works_under_system_python3(tmp_path, monkeypatch):
    """Running agent_hook.py directly under /usr/bin/python3 (macOS 3.9.6) preserves exit-2 rm denials and relay hooks."""
    import tempfile
    from pathlib import Path

    import hook_relay

    sys_py = "/usr/bin/python3"
    if not (os.path.isfile(sys_py) and os.access(sys_py, os.X_OK)):
        pytest.skip("/usr/bin/python3 not available")
    ver = subprocess.run([sys_py, "-c", "import sys; print(sys.version_info[:2])"], capture_output=True, text=True, check=False)
    if ver.returncode != 0:
        pytest.skip("/usr/bin/python3 is not a usable interpreter")

    script = str(Path(agent_hook.__file__).resolve())
    base_env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}

    # Unsafe rm (variable-built path + heredoc exercising _attach_pending_heredocs) must deny with exit code 2.
    for cmd in ("rm -rf $FOO/bar", "bash <<'EOF'\nrm -rf $FOO/bar\nEOF"):
        res = subprocess.run(
            [sys_py, script, "--claude-guard-rm"],
            input=json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}}),
            capture_output=True, text=True, env=base_env, check=False,
        )
        assert res.returncode == 2 and "Blocked:" in res.stderr, (cmd, res.returncode, res.stderr)

    # Guarded rm is allowed cleanly (exit 0).
    ok = subprocess.run(
        [sys_py, script, "--claude-guard-rm"],
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": 'set -euo pipefail; rm -rf "${TMPDIR_RIG:?}/sub"'}}),
        capture_output=True, text=True, env=base_env, check=False,
    )
    assert ok.returncode == 0, ok.stderr

    # Antigravity rm guard denies with JSON decision=deny.
    agy = subprocess.run(
        [sys_py, script, "--agy-guard-rm"],
        input=json.dumps({"toolCall": {"args": {"CommandLine": "rm -rf $FOO/bar"}}}),
        capture_output=True, text=True, env=base_env, check=False,
    )
    assert agy.returncode == 0 and json.loads(agy.stdout)["decision"] == "deny", (agy.stdout, agy.stderr)

    # Stop-ask must not crash with SystemExit from _gl's 3.12 check when importing fullsend under Python 3.9.
    stop = subprocess.run(
        [sys_py, script, "--claude-stop-ask"],
        input=json.dumps({"last_assistant_message": "Should I push?", "cwd": str(tmp_path)}),
        capture_output=True, text=True, env=base_env, check=False,
    )
    assert stop.returncode == 0 and json.loads(stop.stdout)["decision"] == "block", (stop.stdout, stop.stderr)

    # Relay hook delivers wakeup packet under /usr/bin/python3.
    with tempfile.TemporaryDirectory(prefix="gl-py39-", dir="/tmp") as home:
        monkeypatch.setenv("GREENLIGHT_HOME", home)
        Path(home, "config.json").write_text(json.dumps({"hook_relay": {"enabled": True}}))
        sock = hook_relay.listen()
        assert sock is not None
        try:
            relay_env = {**base_env, "GREENLIGHT_HOME": home, "GREENLIGHT_WORKSPACE": str(tmp_path), "GREENLIGHT_SESSION": "mc-1234abcd"}
            relay = subprocess.run([sys_py, script, "--relay", "permission"], input="", capture_output=True, text=True, env=relay_env, check=False)
            assert relay.returncode == 0 and relay.stdout == "{}\n", (relay.returncode, relay.stdout, relay.stderr)
            assert [ev["event"] for ev in hook_relay.receive(sock)] == ["permission"]
        finally:
            hook_relay.close(sock)
