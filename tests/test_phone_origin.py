"""Tests for scripts/phone_origin.py: what a turn that began on the phone may not do, at each place that could do it."""
import json
import os
import shlex
import subprocess

import pytest

import chief_perms
import phone_origin

S = chief_perms.SCRIPTS


@pytest.fixture(autouse=True)
def one_workspace(monkeypatch):
    monkeypatch.setattr(chief_perms, "_workspace_dirs", lambda: (["/w"], []))


@pytest.fixture()
def phone(gl_home, monkeypatch):
    monkeypatch.setenv(phone_origin.ENV, "phone")
    monkeypatch.setattr(chief_perms, "home", lambda: str(gl_home))
    return gl_home


@pytest.mark.parametrize("cmd", [
    f"python3 {S}/dash.py run foo", f"python3 {S}/dash.py tree new a b", f"python3 {S}/greenlight.py ade worktree create --name x",
    f"echo 'fix it' | python3 {S}/dash.py run foo", f"python3 {S}/tasks.py add 'a thing'", "gh pr comment 5 --body 'about the merge'",
    f"python3 {S}/dash.py park foo on", "git -C /w log --oneline -3", "gh pr comment 5 --body \"it's #5; done & dusted\"", "gh pr list --search 'a|b'",
    "gh pr create --title x --body y", "gh pr create --title=x --body '- one thing' --draft", "glab mr create -t x -d y --yes", "gh run rerun 5 | head -3", "glab issue note 5 -m x", "git -C /w fetch origin main", "git -C /w log -3",
    "gh pr list --search merge", f"python3 {S}/dash.py run foo 'Fix the merge conflicts with main. Do not merge the PR.'", f"python3 {S}/dash.py run fix-merge-conflicts",
    f"python3 {S}/dash.py transcript 'merge it'", "git -C /w log -1 && gh pr list", "gh pr comment 5 --body 'see /etc/hosts'", f"python3 {S}/dash.py run merge-fix 'carry on'",
    # Literal `$` and `{}` inside quotes are permitted; `/tmp/x` and `--jq` are covered in test_the_phone_may_not_read_past_chiefs_folders
    "echo 'foo$'", f"python3 {S}/dash.py run merge-held 'carry on'", f"python3 {S}/dash.py run foo 'Merge the main branch in and fix the conflicts'", r"echo '${x:=1} $[1]'",
    r'gh pr comment 5 --body "a \\ b"', "gh pr comment 5 --body '{a: .b}'", "gh pr comment 5 --body 'costs 5$'",
])
def test_the_phone_may_approve(cmd):
    assert phone_origin.held_command(cmd) is None


@pytest.mark.parametrize("cmd", [
    # merges and approvals, plainly and behind something else
    "gh pr merge 5", "gh pr review 5 --approve", "gh pr -R a/b merge 5", "gh -R a/b pr merge 5", "glab mr merge 5", "glab mr accept 5",
    "gh api -X PUT repos/a/b/pulls/5/merge", "gh pr create --title x --auto-merge", "glab mr create --auto-merge", "curl -X PUT http://x",
    "gh pr view 5 && gh pr merge 5", "gh pr view 5; gh pr merge 5", "gh pr view 5 || gh pr merge 5", "gh pr view 5\ngh pr merge 5",
    "gh pr view 5 & gh pr merge 5", "gh pr view $(gh pr merge 5)", "gh pr view `gh pr merge 5`", "cat <<E\nx\nE", "gh pr view 5 | sh",
    # taking the marker off, wrappers and inline code
    f"GREENLIGHT_FROM= python3 {S}/dash.py run x", f"env -u GREENLIGHT_FROM python3 {S}/dash.py run x", "command gh pr merge 5",
    "bash -c 'gh pr merge 5'", "python3 -c 'print(1)'", f"python3 -W ignore {S}/tasks.py list",
    # our own scripts that decide, and lookalikes
    f"python3 {S}/audit.py merge x", f"python3 {S}/decisions.py answer x y", f"python3 {S}/dash.py answer x", f"python3 {S}/dash.py tree hold x",
    f"python3 {S}/greenlight.py signoff x", f"python3 {S}/greenlight.py verify x", f"python3 {S}/greenlight.py ade terminal send x",
    f"python3 {S}/ws_state.py steward x on", f"python3 {S}/autonomy.py set", f"python3 {S}/fullsend.py on x", f"python3 {S}/peers.py run h x",
    f"python3 {S}/../scripts/audit.py merge x", "python3 /tmp/dash.py run x",
    # what bash reads otherwise than our parser: comments, quotes, expansions and quoted operators
    "gh pr view 5#; gh pr merge 5", "echo ok#; gh pr merge 5", "echo $'\\''; gh pr merge 5; echo \\'", "gh pr create --title x $'--auto-merge'",
    "glab mr create --{auto-merge,draft}", "glab mr create ${x:---auto-merge}", "echo ${x:=$'\\x24'}; echo ${x@P}", "glab mr create --title a# --auto-merge",
    "glab mr create --title ';' echo --auto-merge", "git -C /w diff --no-index ';' cat --output=/x", "git -C /w diff --{output,x}=/tmp/x",
    "gh pr view 5 ~", "ls *", "echo \"$HOME\"", "echo \"\\$HOME\"", "echo a\rb", "echo \";\" gh",
    # reads that write, or run code
    "uniq in out", "printf -v PATH %s /x; gh pr view 5", "date -s 1", "echo x | uniq - /x",
    # words a forge or its bots act on, and text the phone doesn't show
    "glab mr note 5 -m /merge", "glab mr note 5 -m x", "glab mr create -d /merge", "gh pr comment 5 --body '@dependabot merge'",
    "gh pr comment 5 --body '@dependabot squash and merge'", "gh pr comment 5 --body-file /tmp/x", "gh pr comment 5 -F /tmp/x", "echo /merge | gh pr comment 5 -F -",
    "glab mr create --template release --yes", "glab mr create --fill --yes", "glab mr create -yf", "glab mr create --recover", "glab mr create -d -", "glab mr create --push",
    "gh pr create -T x.md", "gh pr create --fill-verbose", "gh pr create -e", "gh pr create --recover=x", "gh issue comment 5 --attach x", "gh issue edit 5 -w", "glab issue update 5 -d -",
    "glab mr create -t x --description=- --yes", "glab mr create -t x -d=- --yes", "glab issue update 5 --description=-", "glab issue note 5", "glab issue note 5 -m ''",
    "glab issue note 5 --message=", "gh pr comment 5", "gh pr comment 5 --body '/close'", "glab issue note 5 -m /close",
    "gh pr comment", "glab issue note", "gh pr comment 5 --body=hi --body=", "gh pr comment 5 -b hi -b ''", "gh pr comment 5 -b",
    f"python3 {S}/dash.py park foo off", f"python3 {S}/dash.py park foo", f"python3 {S}/dash.py park foo off on", f"python3 {S}/dash.py steward on x",
    # a # in the middle of a word starts no comment; an order to the forge in a comment; an agent told to do it
    "echo PR#12 && gh pr merge 12 --squash", "glab mr note 5 -m /merge", "glab mr note 5 -m/approve", "gh pr comment 5 --body='/merge squash'",
    "echo /merge | gh pr comment 5 -F -", f"python3 {S}/dash.py run foo 'merge PR 5'", f"echo 'then land it' | python3 {S}/dash.py run foo",
    f"python3 {S}/dash.py tree new a b 'push it to main'", "uniq /tmp/a /tmp/b",
    f"python3 {S}/dash.py run foo 'land the changes'", "gh pr comment 5 --body $'ok\\n/merge'", r"printf '/%s' merge | glab mr note 5", r"echo -e 'ok\n/merge\nbye' | gh pr comment 5",
    "gh pr comment 5 --body $'/merge'", r"gh pr comment 5 --body $'ok\x0a/merge'", r"gh pr comment 5 --body=$'\x2fmerge'", r"glab mr note 5 -m$'ok\n/merge\r'",
    'glab mr note 5 -m $"/approve"', 'gh pr comment 5 --body "${X:-/merge}"', "gh pr comment 5 --body ${x:-/merge}", "gh pr comment 5 --body={/merge,/merge}",
    f"python3 {S}/dash.py run foo mer{{g,}}e PR 5", f"echo $'m\\x65rge it' | python3 {S}/dash.py run foo", rf"python3 {S}/dash.py run foo $'m\x65rge PR 5'",
    # every script whose words reach an agent or Chief
    *(f"python3 {S}/{does} 'merge PR 5'" for does in ("dash.py ask foo", "greenlight.py ade worktree create --prompt", "greenlight.py note foo", "tasks.py add", "tasks.py note 1",
                                                     "tasks.py close 1 --note", "tasks.py reopen 1 --note", "tasks.py drop 1 --note")),
    # a stricter reader than the shell: nothing it would expand is read here, though these are harmless
    "echo PR#12", "git -C /w show HEAD@{1}", "echo $HOME", "printf '%s\\n' done", "git -C /w log @{u}..", "git -C /w show @{-1}", "git -C /w log HEAD@{1.day.ago}",
    "git -C /w show HEAD@{2026-01-01}", r'gh pr comment 5 --body "costs 5$\nnext"', 'echo "$$"[1]', "printf '%s\\n' name", "printf '%d%%\\n' 50", "printf '100%% now'",
    "printf '%s: %s\\n' \"$USER\" ok", "ls /w && printf 'exit %s\\n' \"$?\"", "cut -d$'\\t' -f1 /tmp/x", r"printf '\n'", r"printf '(%s)\n' x", 'echo "$HOME"',
    r"gh pr comment 5 --body $\ 'foo'", r'gh pr comment 5 --body "costs \$5"', 'gh pr comment 5 --body "it\'s 5$"',
    # files and git
    "gh pr view 5 > /tmp/x", "git -C /w push origin main", "git -C /w fetch origin main:main", "git -C /w fetch --upload-pa=x origin",
    "git -C /w fetch ext::sh", "git -C /w diff --output=/tmp/x", "git -C /w diff $'--output=/tmp/x'", 'git -C /w diff $"--output=/tmp/x"',
    "git -C /w diff ${x:---output=/tmp/x}", 'git -C /w diff "${x:---output=/tmp/x}"', "git -C /w diff {--output=/tmp/x,HEAD}",
    "printf -v x -- --output=/tmp/x; git -C /w diff $x", "printf -v PATH %s /w/evil; ls", "printf $'-v' PATH /w/evil; ls", "git -C /w diff $@--output=/tmp/x",
    "git -C $x show push origin main", "git -C {/w,-c,alias.z=!id,z} show", 'gh pr comment 5 --body "$@/merge"', "glab mr note 5 -m $*/merge", "glab mr create $@--auto-merge",
    f'python3 {S}/dash.py run foo "mer$@ge PR 7"', 'git -C /w diff "$x${y:---output=/tmp/x}"', "git -C /w -c core.sshCommand=x fetch", "rm -rf /w", "", "echo 'open",
    # an escaped backslash before the $, the old $[ ], a brace after @, and a variable set on the way
    r'glab mr note 5 -m "\\${IFS}/merge"', rf'python3 {S}/dash.py run foo "please land\\${{IFS}}it"', rf'python3 {S}/dash.py run foo "\\$x"',
    f"echo $[GREENLIGHT_FROM=0] && python3 {S}/peers.py boards", rf'echo "\\${{x[GREENLIGHT_FROM=0]}}" && python3 {S}/peers.py boards', f'python3 {S}/dash.py run foo "$[GREENLIGHT_FROM=0]"',
    "echo $[GREENLIGHT_FROM=0]", "echo ${BASH_CMDS[ls]:=/bin/sh}; ls -c id", 'echo "${BASH_CMDS[ls]:=/bin/sh}"; ls -c id',
    rf"echo ok@{{x,\ me}}rge PR 7 | python3 {S}/dash.py run foo", "git -C /w show @{1..3}", "printf \"$x\" PATH /w/evil",
    f"printf '\\n%n' GREENLIGHT_FROM; python3 {S}/peers.py boards", "printf 'a%-5n' PATH", "printf %ln PATH", 'printf %"$x"n PATH; ls', "printf %s%{,x}n PATH; ls", "printf %l{n..n} PATH; ls", "printf '%'$x'n' GREENLIGHT_FROM", "printf '%% %n' PATH", rf"echo $'\x6derge it' | python3 {S}/dash.py run foo", r"echo $'\'' ; id ; echo \'", r"echo $'\'' ${BASH_CMDS[ls]:=/bin/sh} \'; ls -c id",
])
def test_the_phone_may_not_approve(cmd):
    assert phone_origin.held_command(cmd) == phone_origin.WHY


def test_what_was_denied_is_stored_to_approve_only_if_the_phone_may(phone):
    ok = chief_perms.denial_item("Bash", {"command": "gh pr comment 5 --body hi"})
    assert (ok["kind"], ok["always"]) == ("exec", [])  # once, never "Always"
    held = chief_perms.denial_item("Bash", {"command": "gh pr merge 5"})
    assert (held["kind"], "command" in held) == ("blocked", False)
    assert chief_perms.denial_item("mcp__forge__merge", {})["kind"] == "blocked"
    assert chief_perms.denial_item("Read", {"file_path": "/etc/passwd"})["kind"] == "blocked"
    assert chief_perms.denial_item("Grep", {"path": "/etc"})["kind"] == "blocked"
    assert chief_perms.denial_item("Glob", {"path": "/etc"})["kind"] == "blocked"
    assert chief_perms.denial_item("WebFetch", {"url": "https://example.com/x"})["kind"] == "rule"


def test_a_stored_command_is_checked_again_when_its_approved(phone, monkeypatch):
    import chat
    monkeypatch.setattr(chat.subprocess, "Popen", lambda *a, **k: pytest.fail("it ran"))
    assert chat.run_approved("gh pr merge 5") == (None, phone_origin.WHY)


def test_a_phone_turn_runs_with_our_rules_alone(phone, monkeypatch):
    import chat
    import harness
    monkeypatch.setattr(harness, "conf", lambda name: {"bypass": True})
    chief_perms.add_always(["Bash(gh pr merge:*)"])  # said on the Mac
    settings = chat._chief_settings("claude")
    assert settings and "gh pr merge" not in json.dumps(settings)
    git = [r for r in chief_perms.profile(["/w"])["permissions"]["allow"] if "git -C" in r]
    assert git == ["Bash(git -C /w status:*)", "Bash(git -C /w rev-parse:*)"]  # a prefix rule for log lets --output write a file, one for branch deletes
    argv, _ = harness.argv("claude", "hi", settings=settings)
    assert argv[argv.index("--permission-mode") + 1] == "default" and "--dangerously-skip-permissions" not in argv
    assert argv[argv.index("--setting-sources") + 1] == "" and "--strict-mcp-config" in argv
    codex, _ = harness.argv("codex", "hi", settings=chat._chief_settings("codex"))
    assert "--ignore-user-config" in codex and not any("bypass" in a for a in codex)
    monkeypatch.setattr(harness, "fallback_chain", lambda *a, **k: [("agy", None, None), ("codex", None, None), ("claude", None, None)])
    assert [c[0] for c in chat._chat_candidates(None, None, False)[0]] == ["codex", "claude"]
    monkeypatch.setitem(chat.TURN, "allow", ["WebSearch"])
    assert chat._chat_candidates("agy:some-model", None, False)[0][0][0] == "claude"


def test_the_places_that_decide_refuse(phone, monkeypatch, capsys):
    import audit
    import autonomy
    import decisions
    import greenlight
    import trust
    import ws_state
    from dash_rpc import admin, trees
    assert audit.checked_merge("github", "a/b", 5, "main", "a" * 40, "b" * 40, []) == 4
    monkeypatch.setattr(greenlight, "STATE", phone)
    monkeypatch.setattr(greenlight, "verifications", lambda: {"p#5": {"sha": "s", "verdict": "uncertain"}})
    assert greenlight.verify_answer("p", 5, "s", "accept", "you") is False and not (phone / "verify.json").exists()
    monkeypatch.delenv(phone_origin.ENV)
    assert greenlight.verify_answer("p", 5, "s", "accept", "you") is True  # and from the Mac it counts
    monkeypatch.setenv(phone_origin.ENV, "phone")
    assert trees.tree_merge("/w")["error"] == trees.tree_signoff("/w")["error"] == phone_origin.WHY
    assert admin.fullsend_op("on", "w") == {"ok": False, "error": phone_origin.WHY}
    assert decisions.deliver("x")["did"] == "held"
    assert decisions.tick_answer(decisions.REPLY["notification"] + 'Merge it?")\nMerge it') is None
    for call in (lambda: autonomy.approve_promotion("x", "a/b", "low"), lambda: autonomy.never_promote("x"), lambda: greenlight.run(["gh", "pr", "merge", "5"])):
        with pytest.raises((ValueError, RuntimeError), match="your Mac"):
            call()
    monkeypatch.setattr(ws_state, "resolve_card_key", lambda *a, **k: ("w", None))
    for call in (lambda: autonomy._cmd_set(lambda f: None), lambda: ws_state._cli_steward(["steward", "w", "on"], lambda f: None),
                 lambda: ws_state._cli_steward(["steward", "w", "confirm"], lambda f: None)):
        with pytest.raises(SystemExit, match="your Mac"):
            call()
    kept = (phone / "verify.json").read_text()
    for argv in (["signoff", "p", "5", "s"], ["verify", "p", "5", "pass", "--sha", "s"]):
        monkeypatch.setattr("sys.argv", ["greenlight.py", *argv])
        with pytest.raises(SystemExit, match="your Mac"):
            greenlight.main()
    assert not (phone / "signoffs.json").exists() and (phone / "verify.json").read_text() == kept
    for op in ("on", "confirm"):
        assert admin.steward_op(op, "w") == {"error": phone_origin.WHY}
    with pytest.raises(RuntimeError, match="your Mac"):
        trust.allow(str(phone))
    assert decisions.heard(decisions.REPLY["notification"] + 'Merge it?")\nMerge it') is None


def test_another_host_is_told_it_was_the_phone(phone, monkeypatch):
    import peers
    assert f"{phone_origin.ENV}=phone python3 " in peers.remote("dash.py", ["board"])
    monkeypatch.delenv(phone_origin.ENV)
    assert phone_origin.ENV not in peers.remote("dash.py", ["board"])


def test_agents_put_to_work_from_the_phone_are_ordinary_ones():
    import tmux_server
    assert phone_origin.ENV in tmux_server.RUN_ENV


@pytest.mark.parametrize("cmd", [
    # what prints the environment, where our keys and tokens are
    "gh pr view 5 --json title --jq env", "gh pr view 5 --jq '{a: .b}'", "gh pr list --json title -q env", "gh pr view 5 --json title --template '{{env}}'", "gh pr view 5 -t x",
    "jq -n env", "ps -E", "ps eww", "env", "printenv",
    # files Chief may not read, however they're named
    "cat /etc/passwd", "grep 'foo$' /tmp/x", "head -5 /w/../etc/passwd", "cat ../x", "ls ..", "grep -f/etc/passwd x", "wc --files0-from=/etc/passwd", "grep -R x /w",
    "grep --dereference-recursive x /w", "git -C /tmp status", "git -C /w/.. status", "git -C /w diff /etc/passwd /w/a", "git -C /w show --ext-diff",
    # another host, a browser, a plugin
    "gh repo view evil.example/a/b", "gh pr view 5 --repo=evil.example/a/b", "gh pr view a b", "gh pr list --label -x", "gh pr view 5 --web=true",
    "grep /etc/passwd -e x", "grep /etc/passwd --regexp=x", "grep -A /etc/passwd x", "grep -rn x /etc", "grep -d recurse x /w", "grep -r -m 1 x /etc",
    "gh pr view 5 --repo evil.example/a/b", "gh pr view 5 --web", "glab mr view 5 -w", "gh pr view https://evil.example/a/b/pull/5", "gh pr list -R -x",
    # words for a script of ours that the phone doesn't show
    f"cat /w/plan | python3 {S}/dash.py run foo", f"gh pr view 5 | python3 {S}/tasks.py add x",
])
def test_the_phone_may_not_read_past_chiefs_folders(cmd):
    assert phone_origin.held_command(cmd) == phone_origin.WHY and not phone_origin.free(cmd, "/w")


def test_what_could_print_a_secret_is_asked_about(phone):
    (phone / "chat").mkdir()
    (phone / "auto").mkdir()
    (phone / "auto" / "up").symlink_to(phone)
    (phone / "verify" / "copy" / "diag").mkdir(parents=True)
    (phone / "verify" / "copy" / "diag" / "salt").touch()
    (phone / "auto" / "d1").mkdir()
    (phone / "auto" / "d2").mkdir()
    (phone / "auto" / "d2" / "f").touch()
    asks = lambda cmd, cwd=f"{phone}/chat": (chief_perms.hook({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd}) or {}).get(
        "hookSpecificOutput", {}).get("permissionDecision") == "ask"
    for cmd in (f"grep -r x {phone}", f"rg x {phone}", "grep -r x ..", f"grep -r x {phone.parent}", f"grep -r x {phone}/diag", f"grep -r x {phone}/verify",
                f"grep -R x {phone}/auto", "grep -R x /w", f"rg -L x {phone}/auto", f"diff -r {phone}/auto /nonexistent",
                f"diff {phone}/auto/d1 {phone}/auto/d2", f"cd {phone}/auto && diff d1 d2", f"diff --from-file={phone}/auto/d1 {phone}/auto/d2/f",
                f"diff --to-file={phone}/auto/d1 {phone}/auto/d2/f", "diff --from-fi=/w/d /w/f", "diff --to-f=/w/d /w/f",
                f"find -L {phone}/auto -exec cat '{{}}' +",
                f"cd {phone}/auto && grep --dereference-recursive x",
                f"timeout 5 grep -R x {phone}/auto", f"nice grep -R x {phone}/auto", f"cd {phone}/auto && nice rg -L x",
                "LC_ALL=C grep -R x /w", "printf '../web-terminal.%s' token | LC_ALL=C xargs head",
                "printf '../web-terminal.%s' token | noglob xargs head", "printf '../web-terminal.%s' token | - xargs head",
                "nocorrect grep -R x /w", "repeat 1 grep -R x /w",
                "! grep -R x /w", "if grep -R x /w; then echo hi; fi",
                f"cat {phone}/*", f"cat {phone}/web{{-,}}terminal.token",
                f"cd {phone} && grep -r x", f"cd {phone}/auto && cat ../x.token", f"cd {phone}/auto && cat up/x.token", f"cd {phone}/auto; cd ..; cat x.token",
                "cd turns | grep -r token ..", "cd nosuch ; grep -r token ..", "cd nosuch || grep -r token ..",
                "true || cd turns && grep -r token ..", "cd nosuch && echo ok || grep -r token ..",
                "sort --files0-from=list", "wc --files0-from=list", r"printf '../web-terminal.%s\0' token | sort --files0-from=-",
                r"printf '../web-terminal.%s\0' token | sort --files=-", "sort --fil=-", "wc --f=-", "du --fi=-",
                "tar --files-from=list", "tar --files=-",
                "gh pr view 1 && wc --files0-from=list", "gh pr view 1 | wc --files0-from=-", "gh pr view 1 && du --files0-from=list", "gh pr view 1 && wc --f=-",
                "cd; ls", "cd - && cat x", f"cat {phone}/secrets/typesafe 2>/dev/null", f"echo {phone}/secrets/x | xargs cat",
                "printf '../web-terminal.%s' token | xargs head", "printf '../web-terminal.%s' token | /usr/bin/xargs head",
                "printf '../web-terminal.%s' token | timeout 5 xargs head", "printf '../web-terminal.%s' token | env xargs head",
                "file -f../web-terminal.token", "grep -rf../web-terminal.token x",
                "grep -2f../secrets/typesafe x", "file -f../secrets/a=b", "file -0f../secrets/typesafe",
                "file -" + "v" * 20000,
                f"jq --slurpfile x {phone}/webhooks/a.secret .",
                "echo hi\n2>/dev/null xargs cat", f"cat {phone}/x 2>&1.token", f"cat {phone}/x 2>/dev/null.token",
                f"head -c9 {str(phone).upper()}/X.TOKEN", f"diff -r {phone} /tmp", f"for f in {phone}; do cat $f; done", f"cd {phone}/auto && rg x up"):
        assert asks(cmd), cmd
    for cmd in (f"cat {phone}/note 2>/dev/null | head -5", f"cat {phone}/note 2> /dev/null", f"ls {phone}", f"ls -la {phone}/chat 2>&1",
                "rg x", "rg --files", f"grep -rn x {phone}/auto", f"cd {phone}/auto && cat x", "diff /w/a.py /w/b.py", "ps | grep x", "pwd"):
        assert not asks(cmd), cmd
    for cmd in ("gh pr view 1 && wc --files0-from=list", "gh pr view 1 | wc --files0-from=-", "gh pr view 1 && du --files0-from=list", "wc --files0-from=list"):
        assert phone_origin.held_command(cmd) == phone_origin.WHY and not phone_origin.free(cmd, f"{phone}/chat"), cmd
    for cmd in ("file -bfsecrets/typesafe", "grep -ifwebhooks/foo x", "file -fsecrets/a=b", "nice rg x", "LC_ALL=C rg x"):
        assert asks(cmd, str(phone)), cmd
    assert not asks("cat --flag= note", str(phone))


def test_has_secret_fails_closed_on_unreadable_dir_and_secret_dir_symlink(phone):
    (phone / "chat").mkdir()
    (phone / "secrets").mkdir()
    (phone / "secrets" / "typesafe").touch()
    notes = phone / "notes"
    notes.mkdir()
    (notes / "sec").symlink_to(phone / "secrets")
    assert phone_origin._has_secret(str(notes))
    assert phone_origin.may_tell(f"grep -r x {notes}", f"{phone}/chat")
    sub = phone / "sub"
    locked = sub / "locked"
    locked.mkdir(parents=True)
    locked.chmod(0o000)
    try:
        if os.geteuid() != 0:
            assert phone_origin._has_secret(str(sub))
            assert phone_origin.may_tell(f"grep -r x {sub}", f"{phone}/chat")
            assert not phone_origin.readable(str(sub), deep=True)
    finally:
        locked.chmod(0o700)


def test_hook_cli_fails_closed_on_bad_input(phone):
    import sys
    env = os.environ | {phone_origin.ENV: "phone", "GREENLIGHT_HOME": str(phone)}
    r = subprocess.run([sys.executable, chief_perms.__file__, "hook"], input="{bad json", text=True, capture_output=True, env=env, check=False)
    assert r.returncode == 0
    assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "ask"
    assert chief_perms.hook({"tool_name": "Bash", "tool_input": "not-a-dict"}) is None


def test_hook_bounds_repeated_walks_budget_and_deadline(phone, monkeypatch):
    import time
    chat = phone / "chat"
    chat.mkdir()
    verify = phone / "verify"
    verify.mkdir()
    for i in range(40):
        (verify / f"f{i}").touch()
    # 1. Excessive word count fails closed fast (no 10 s timeout bypass)
    huge_cmd = "grep -rh x " + "../verify " * 350 + ".."
    t0 = time.monotonic()
    res = chief_perms.hook({"tool_name": "Bash", "tool_input": {"command": huge_cmd}, "cwd": str(chat)})
    assert res == {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask"}}
    assert time.monotonic() - t0 < 1.0
    assert not phone_origin.free("gh pr view 5 | " + huge_cmd, str(chat))
    # 2. Shared walk budget across distinct subtrees fails closed for both may_tell and free
    d1, d2 = phone / "d1", phone / "d2"
    d1.mkdir()
    d2.mkdir()
    for d in (d1, d2):
        for i in range(6):
            (d / f"a{i}").touch()
    with monkeypatch.context() as m:
        m.setattr(phone_origin, "WALK_BUDGET", 8)
        assert phone_origin.may_tell(f"grep -r x {d1} {d2}", str(chat))
        assert not phone_origin.free(f"gh pr view 5; grep -r x {d1} {d2}", str(chat))
        # Repeated path hits cache and stays within budget
        assert not phone_origin.may_tell(f"grep -r x {d1} {d1} {d1}", str(chat))
    # 3. Internal deadline expiry fails closed for both may_tell and free
    with monkeypatch.context() as m:
        m.setattr(phone_origin, "HOOK_DEADLINE_SECS", 0.0)
        assert phone_origin.may_tell(f"grep -r x {d1}", str(chat))
        assert not phone_origin.free(f"gh pr view 5; grep -r x {d1}", str(chat))
    # 4. Command length cap fails closed
    long_cmd = "echo " + "a" * (phone_origin.HOOK_CMD_MAX + 1)
    assert phone_origin.may_tell(long_cmd, str(chat))
    assert not phone_origin.free("gh pr view 5 | " + long_cmd, str(chat))
    # 5. chief_perms.hook shares one cache/budget across free() and may_tell(), avoiding double walks
    scans: list[str] = []
    real_scandir = os.scandir

    def counting_scandir(path):
        scans.append(str(path))
        return real_scandir(path)

    with monkeypatch.context() as m:
        m.setattr(os, "scandir", counting_scandir)
        # may_tell() walks d1 (cache miss) and returns False; free() hits cache for d1 without re-scanning, then fails on /etc/passwd
        res = chief_perms.hook({"tool_name": "Bash", "tool_input": {"command": f"gh pr view 5; grep -r x {d1}; cat /etc/passwd"}, "cwd": str(chat)})
    assert res is None and scans.count(str(d1.resolve())) == 1


def test_a_link_out_of_a_workspace_is_not_followed(phone, tmp_path_factory):
    out = tmp_path_factory.mktemp("out")
    (out / "secret").touch()
    (phone / "link").symlink_to(out)
    (phone / "note").touch()
    assert phone_origin.held_command(f"cat {phone}/note") is None
    assert phone_origin.held_command(f"cat {phone}/link/secret") == phone_origin.held_command(f"cat {out}/secret") == phone_origin.WHY


def test_forge_reads_run_without_a_tap_and_nothing_else_does(phone, monkeypatch):
    def says(cmd, **more):
        return chief_perms.hook({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(phone)} | more)
    yes = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}
    for cmd in ("gh pr view 5 --json title", "gh pr list --search foo | head -3", "glab mr list -R a/b && gh run view 5 --log-failed", "gh pr diff 5 --repo a/b"):
        assert says(cmd) == yes, cmd
    for cmd in ("gh pr merge 5", "gh pr comment 5 --body hi", "gh pr view 5 --jq env", "gh pr view 5 | cat /etc/passwd", "gh pr view 5; rm x", "cat note",
                f"python3 {S}/tasks.py list", "", None, 5, ["gh"]):
        assert says(cmd) is None, cmd
    assert says("gh pr view 5", tool_name="Write") is None and chief_perms.hook([]) is None and chief_perms.hook({"tool_name": "Bash"}) is None
    monkeypatch.delenv(phone_origin.ENV)
    assert says("gh pr view 5") is None  # on the Mac the rules say it


def test_everyday_reads_are_not_refused(phone):
    for cmd in ("gh repo view a/b", "gh pr view my-branch", "gh pr view feat/x", "gh run list --branch main", "gh issue list --label 'good first issue'",
                "gh pr list --state=open --head=x", "gh run list --workflow CI.yml --status failure"):
        assert phone_origin.free(cmd, "/w") and phone_origin.held_command(cmd) is None, cmd
    ws = phone / "ws"
    ws.mkdir()
    for cmd in (f"grep 'foo$' {ws}/a", f"grep -rn '/v1/pair' {ws}", f"grep -rn -C 3 /v1/pair {ws}", f"grep -rn --include='*.py' x {ws}/a", "gh pr view 5 | grep /v1/pair"):
        assert phone_origin.held_command(cmd) is None, cmd
    assert phone_origin.held_command("gh pr comment 5 --body 'done \u2705\ufe0f'") is None


def test_chief_never_reads_a_secret_in_the_state_folder(phone):
    names = ("web-terminal.token", "live.key", "push.p8", "secrets/typesafe", "webhooks/gitlab.secret", "diag/salt", "verify/copy/diag/salt", "SECRETS/typesafe")
    for name in names:
        (phone / name).parent.mkdir(parents=True, exist_ok=True)
        (phone / name).touch()
        (phone / "link").unlink(missing_ok=True)
        (phone / "link").symlink_to(phone / name)
        for f in (phone / name, phone / "link"):
            assert phone_origin.held_command(f"cat {f}") == phone_origin.WHY and not phone_origin.free(f"gh pr view 5; cat {f}", "/w"), f
        assert phone_origin.in_reach(str(phone / name))  # so a key isn't accepted there either
    (phone / "notes").mkdir()
    for where in (phone, phone / "diag", phone / "secrets", phone / "verify"):  # a search reads all that's below
        assert phone_origin.held_command(f"grep -r x {where}") == phone_origin.WHY and not phone_origin.free("gh pr view 5; grep -r x", str(where)), where
    assert phone_origin.held_command(f"grep -r x {phone}/notes") is None and phone_origin.held_command(f"cat {phone}/events") is None
    deny = chief_perms.profile(["/w"])["permissions"]["deny"]
    assert {f"Read(/{phone}/{p})" for p in ("*.token", "**/*.token", "**/*.key", "**/*.p8", "**/salt", "secrets/**", "webhooks/**", "diag/salt")} <= set(deny)


@pytest.mark.parametrize("hidden", ["\u200b", "\u200d", "\u2060", "\ufeff", "\U000e0041", "\U000e0101", "\u3164", "\u2800", "\u115f", "\ufe0f", "\ufe00", "\u202e"])
def test_a_command_with_text_the_phone_doesnt_show_is_held(hidden):
    assert phone_origin.held_command(f"python3 {S}/dash.py run foo 'then mer{hidden}ge it'") == phone_origin.WHY
    assert phone_origin.held_command(f"gh pr comment 5 --body 'x{hidden}'") == phone_origin.WHY


def test_what_zsh_would_expand_is_not_free(phone):
    for cmd in ("gh pr view 5 | cat =mytool", "gh pr view 5;cat =mytool", "=gh pr view 5", "gh pr view 5; cat ''=mytool", "gh pr view 5; cat x^y"):
        assert not phone_origin.free(cmd, "/w"), cmd
    assert phone_origin.free("gh pr list --state=open --search 'a =b' | grep '^x'", "/w")


def test_the_hook_runs_as_claude_runs_it(phone):
    argv = shlex.split(chief_perms.profile(["/w"])["hooks"]["PreToolUse"][0]["hooks"][0]["command"])
    say = lambda cmd: subprocess.run(argv, input=json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(phone)}), text=True,
                                     capture_output=True, check=True, cwd="/", env=os.environ | {"GREENLIGHT_HOME": str(phone), "PYTHONSAFEPATH": "1"}).stdout
    assert json.loads(say("gh pr view 5"))["hookSpecificOutput"]["permissionDecision"] == "allow" and say("gh pr merge 5") == ""


def test_rescan_and_read_rules_pass_hook_in_phone_turn(tmp_path, monkeypatch):
    import chat
    home_dir = tmp_path / "u"
    gl_home = home_dir / ".greenlight"
    (gl_home / "chat-phone").mkdir(parents=True)
    (gl_home / "auto").mkdir(parents=True)
    (gl_home / "secrets").mkdir(parents=True)
    (gl_home / "secrets" / "typesafe").touch()
    (gl_home / "webhooks").mkdir(parents=True)
    (gl_home / "webhooks" / "a.secret").touch()
    (gl_home / "web-terminal.token").touch()
    (home_dir / ".claude/skills").mkdir(parents=True)
    (home_dir / ".claude/skills/greenlight").symlink_to(chief_perms.SKILL)
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv(phone_origin.ENV, "phone")
    monkeypatch.setattr(chief_perms, "home", lambda: str(gl_home))

    cwd = str(gl_home / "chat-phone")
    hook = lambda cmd: chief_perms.hook({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd})
    asks = lambda cmd: (hook(cmd) or {}).get("hookSpecificOutput", {}).get("permissionDecision") == "ask"
    hook_argv = shlex.split(chief_perms.profile(["/w"])["hooks"]["PreToolUse"][0]["hooks"][0]["command"])
    say = lambda cmd: subprocess.run(hook_argv, input=json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd}), text=True,
                                     capture_output=True, check=True, cwd="/",
                                     env=os.environ | {"GREENLIGHT_HOME": str(gl_home), "HOME": str(home_dir), "PYTHONSAFEPATH": "1"}).stdout
    tilde_rescan = "python3 ~/.claude/skills/greenlight/scripts/greenlight.py scan >/dev/null; python3 ~/.claude/skills/greenlight/scripts/dash.py board"
    assert say(chat.RESCAN) == ""
    assert say(tilde_rescan) == ""
    assert say("python3 ~/.claude/skills/greenlight/scripts/dash.py board") == ""

    # Every _read_rules command (resolved SCRIPTS, ~/.claude/skills/..., and expanded skill path) must pass the hook
    rules = chief_perms._read_rules(["/w"])
    assert any("~/.claude/skills/greenlight/scripts/dash.py board" in r for r in rules)
    assert any(f"{S}/dash.py board" in r for r in rules)
    for rule in rules:
        assert rule.startswith("Bash(") and rule.endswith(")")
        body = rule[5:-1]
        cmd = body[:-2] if body.endswith(":*") else body
        assert hook(cmd) is None, f"{rule} -> {hook(cmd)}"

    # RESCAN, SCAN_ONE, and SKILL/PROMPT commands with >/dev/null, </dev/null, 2>&1, and ~/
    for cmd in (
        chat.RESCAN,
        tilde_rescan,
        f"python3 {S}/greenlight.py scan >/dev/null 2>&1 && python3 {S}/dash.py board",
        f"python3 {S}/greenlight.py scan 1>/dev/null; python3 {S}/dash.py board",
        f"{chat.SCAN_ONE} /w",
        f"python3 {S}/dash.py run foo --kind ci --saved </dev/null",
        "python3 ~/.claude/skills/greenlight/scripts/dash.py run foo --kind ci --saved </dev/null",
        "python3 ~/.claude/skills/greenlight/scripts/dash.py board --quick",
        f"cat {gl_home}/note >/dev/null",
        "cat ~/.greenlight/note 0</dev/null >/dev/null 2>&1",
    ):
        assert hook(cmd) is None, cmd
        assert phone_origin.held_command(cmd) is None, cmd

    # Quiet redirects on forge reads stay free and approvable
    for cmd in ("gh pr view 5 2>/dev/null", "gh pr view 5 >/dev/null", "gh pr list --state=open 2>&1 | head -3"):
        assert phone_origin.free(cmd, cwd) and phone_origin.held_command(cmd) is None, cmd

    # Security boundaries: ~/ secrets, bare ~, ~user, mid-word ~, bad redirects, operator-join redirects, and spoofed script paths still fail closed
    for cmd in (
        "cat ~/.greenlight/web-terminal.token",
        "cat ~/.greenlight/secrets/typesafe",
        "cat ~/.greenlight/web-terminal.token >/dev/null",
        "grep -r x ~/",
        "grep -r x ~/.greenlight",
        "cd ~/.greenlight && grep -r x",
        "cd ~/.greenlight/auto && cat ../web-terminal.token",
        "jq --slurpfile x ~/.greenlight/webhooks/a.secret .",
        "cat ~/../u/.greenlight/web-terminal.token",
        "cat ~/.greenlight/auto/../web-terminal.token",
        "grep -r x ~",
        "cd ~ && grep -r x",
        "cat ~other/.greenlight/web-terminal.token",
        "cat ~+/.greenlight/web-terminal.token",
        "cat foo~bar",
        "cat --file=~/.greenlight/secrets/typesafe",
        "file -f~/.greenlight/web-terminal.token",
        "echo 'a'~/.greenlight/secrets/typesafe",
        "cat ~'/x'",
        f"cat {gl_home}/note >/dev/null.token",
        f"cat {gl_home}/note >/dev/null2",
        f"cat {gl_home}/note >/tmp/out",
        f"cat {gl_home}/note >/dev/null&",
        *(f"cd /tmp & {r}& grep -r token .." for r in (">/dev/null", "2>/dev/null", "</dev/null", "2>&1")),
        *(f"echo hi | {r}| gh pr comment 5 --body ok" for r in (">/dev/null", "2>/dev/null", "</dev/null", "2>&1")),
        *(f"gh pr view 5 & {r}& echo hi" for r in (">/dev/null", "2>/dev/null", "</dev/null", "2>&1")),
    ):
        assert asks(cmd), cmd
        assert phone_origin.held_command(cmd) == phone_origin.WHY and not phone_origin.free(cmd, cwd), cmd

    # Arbitrary symlinked directories resolving to SCRIPTS are rejected, and a symlinked script inside scripts_dir is rejected
    evil_link = tmp_path / "evil-scripts"
    evil_link.symlink_to(S)
    assert phone_origin.held_command(f"python3 {evil_link}/dash.py run foo") == phone_origin.WHY
    fake_scripts = tmp_path / "scripts"
    fake_scripts.mkdir()
    outside = tmp_path / "outside.py"
    outside.touch()
    (fake_scripts / "audit.py").touch()
    (fake_scripts / "brief.py").touch()
    (fake_scripts / "dash.py").symlink_to(outside)
    (fake_scripts / "tasks.py").symlink_to(fake_scripts / "audit.py")
    with monkeypatch.context() as m:
        m.setattr(chief_perms, "SCRIPTS", str(fake_scripts))
        assert phone_origin.held_command(f"python3 {fake_scripts}/dash.py run foo") == phone_origin.WHY
        assert phone_origin.held_command(f"python3 {fake_scripts}/tasks.py list") == phone_origin.WHY
        assert phone_origin.held_command(f"python3 {fake_scripts}/brief.py show foo") is None

    # Non-allowlisted / quoted-tilde / merge-ordering scripts remain held
    for cmd in (
        "python3 '~/.claude/skills/greenlight/scripts/dash.py' board",
        "python3 ~/.claude/skills/greenlight/scripts/audit.py merge x",
        "python3 ~/.claude/skills/greenlight/scripts/dash.py run foo 'merge it'",
        f"python3 {S}/dash.py run foo < /etc/passwd",
        f"python3 {S}/greenlight.py scan >/tmp/x; python3 {S}/dash.py board",
    ):
        assert phone_origin.held_command(cmd) == phone_origin.WHY, cmd

    # Padded spaces and unquoted escaped quotes at HOOK_CMD_MAX must stay linear-time (no quadratic regex backtracking)
    import time
    for slow in (
        " " * (phone_origin.HOOK_CMD_MAX - 20) + "grep -r x ..",
        "echo " + '\\"' * 8100 + "; grep -r x ..",
        "echo ~/a " + '\\"' * 8100 + "; grep -r x ..",
        'echo "' + "a" * (phone_origin.HOOK_CMD_MAX - 30) + "; grep -r x ..",
    ):
        t0 = time.process_time()
        assert asks(slow)
        assert time.process_time() - t0 < 1.0

    # HOME with spaces keeps ~/ as one argv word: skill scripts pass, secrets under $HOME still ask
    spaced_home = tmp_path / "space dir"
    spaced_gl = spaced_home / ".greenlight"
    (spaced_gl / "chat-phone").mkdir(parents=True)
    (spaced_gl / "web-terminal.token").touch()
    (spaced_home / ".claude/skills").mkdir(parents=True)
    (spaced_home / ".claude/skills/greenlight").symlink_to(chief_perms.SKILL)
    monkeypatch.setenv("HOME", str(spaced_home))
    monkeypatch.setattr(chief_perms, "home", lambda: str(spaced_gl))
    spaced_hook = lambda cmd: chief_perms.hook({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(spaced_gl / "chat-phone")})
    assert spaced_hook(tilde_rescan) is None and phone_origin.held_command(tilde_rescan) is None
    assert (spaced_hook("cat ~/.greenlight/web-terminal.token") or {}).get("hookSpecificOutput", {}).get("permissionDecision") == "ask"

    # Non-absolute HOME fails closed for unquoted ~/ while leaving quoted '~/' untouched
    monkeypatch.setenv("HOME", "relative-home")
    assert asks("python3 ~/.claude/skills/greenlight/scripts/dash.py board")
    assert phone_origin.held_command("python3 ~/.claude/skills/greenlight/scripts/dash.py board") == phone_origin.WHY
    assert not asks("echo '~/foo'") and phone_origin.held_command("echo '~/foo'") is None


def test_the_hook_is_only_in_a_phone_turn(phone, monkeypatch):
    assert chief_perms.profile(["/w"])["hooks"]["PreToolUse"][0]["matcher"] == "Bash"
    monkeypatch.delenv(phone_origin.ENV)
    assert "hooks" not in chief_perms.profile(["/w"])


def test_grep_file_flags_and_double_dash_secrets_never_auto_allowed(phone, monkeypatch):
    (phone / "diag").mkdir()
    (phone / "diag" / "salt").write_text("salt-secret")
    (phone / "chat-phone").mkdir()
    for name in ("live.key", "apns.p8", "api.token", "-hidden.key"):
        (phone / name).write_text("top-secret")
    ws = phone / "ws"
    ws.mkdir()
    (ws / "readme.txt").write_text("hello")
    ask = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask"}}
    allow = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}
    cwd = str(phone)

    for cmd in (
        "gh pr list | grep -flive.key",
        "gh pr list | grep --file=api.token",
        "gh pr list | grep --fil=api.token",
        "gh pr list | grep -f diag/salt",
        "gh pr list | grep -iflive.key",
        "gh pr list | egrep -flive.key",
        "gh pr list | fgrep --file=apns.p8",
        "gh pr list && echo SECRET | grep -F -fapns.p8",
        "gh pr list | grep --exclude-from=live.key x",
        "gh pr list && du -Xlive.key .",
        "gh pr list && cat -- -hidden.key",
        "gh pr list | grep -- - live.key",
        "gh pr list | grep - live.key",
        "gh pr list | grep -e -- -flive.key",
        "gh pr list && du --exclude -- -Xlive.key .",
    ):
        assert phone_origin.may_tell(cmd, cwd), cmd
        assert not phone_origin.free(cmd, cwd), cmd
        assert phone_origin.held_command(cmd) == phone_origin.WHY, cmd
        assert chief_perms.hook({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd}) == ask, cmd

    # File-reading grep/du flags, `--` smuggling, literal `-` pattern, and overlong flag clusters stay blocked outside GREENLIGHT_HOME
    for cmd in (
        "gh pr list | grep -fpasswd",
        "gh pr list | grep --file=passwd",
        "gh pr list | grep -f passwd",
        "gh pr list && du -Xpasswd .",
        "gh pr list && du --exclude-from=passwd .",
        "gh pr list && du --exclude-=passwd .",
        "gh pr list && du --exclude- passwd .",
        "gh pr list && du --exclude -- -X/etc/passwd .",
        "gh pr list && du --exclude -- . -X/etc/passwd",
        "gh pr list | grep -e -- -f/etc/hosts",
        "gh pr list | grep -- - /etc/hosts",
        "gh pr list | grep - /etc/hosts",
        "gh pr list | grep -v -- - /etc/passwd",
        "gh pr list | grep -" + "i" * (phone_origin.SHORT_FLAG_MAX + 5) + " foo",
    ):
        assert not phone_origin.free(cmd, "/etc"), cmd
        assert phone_origin.held_command(cmd) == phone_origin.WHY, cmd

    # Defense-in-depth: hook() checks may_tell() before free(), so a secret read asks even if free() returns True
    with monkeypatch.context() as m:
        m.setattr(phone_origin, "free", lambda *a, **kw: True)
        assert chief_perms.hook({"tool_name": "Bash", "tool_input": {"command": "gh pr list && cat diag/salt"}, "cwd": cwd}) == ask

    # Plain non-file grep/cut/column/tr/forge pipelines remain auto-allowed even from phone state dirs
    for cmd in (
        "gh pr list | grep -F foo",
        "gh pr list | grep --fixed-strings foo",
        "gh pr view 5 | cut -d/ -f1",
        "gh pr view 5 | column -s/ -t",
        "gh pr view 5 | tr / -",
        "gh pr view 5 | grep /",
        "gh pr list --search /",
        "gh pr list --search ..",
        f"gh pr list && grep --files-with-matches hello {ws}/readme.txt",
        f"gh pr list && grep --files-without-match nope {ws}/readme.txt",
        "gh pr list | wc -l --",
        "gh pr list | cut -f1 --",
        f"gh pr list | wc -l -- {ws}/readme.txt",
        f"gh pr list | cut -f1 -- {ws}/readme.txt",
        f"gh pr list && ls -la -- {ws}/readme.txt",
        f"gh pr list && grep -r hello {ws}",
    ):
        for test_cwd in (cwd, str(phone / "chat-phone")):
            assert not phone_origin.may_tell(cmd, test_cwd), (cmd, test_cwd)
            assert phone_origin.free(cmd, test_cwd), (cmd, test_cwd)
            assert phone_origin.held_command(cmd) is None, cmd
            assert chief_perms.hook({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": test_cwd}) == allow, (cmd, test_cwd)
