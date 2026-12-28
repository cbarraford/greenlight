"""Tests for scripts/phone_origin.py: what a turn that began on the phone may not do, at each place that could do it."""
import json

import pytest

import chief_perms
import phone_origin

S = chief_perms.SCRIPTS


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
    "grep 'foo$' /tmp/x", f"python3 {S}/dash.py run merge-held 'carry on'", f"python3 {S}/dash.py run foo 'Merge the main branch in and fix the conflicts'", r"echo '${x:=1} $[1]'",
    r'gh pr comment 5 --body "a \\ b"', "gh pr view 5 --jq '{a: .b}'", "gh pr comment 5 --body 'costs 5$'",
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
