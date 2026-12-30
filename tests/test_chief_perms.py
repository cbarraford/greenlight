"""Tests for scripts/chief_perms.py: Chief's permission profile, denial items and Always-allow rules (#292)."""
import json
import os
import stat
import subprocess
import sys
import threading
import time

import pytest

import chief_perms as cp


@pytest.fixture()
def home(gl_home, monkeypatch):
    monkeypatch.setattr(cp, "home", lambda: str(gl_home))
    return gl_home


@pytest.mark.parametrize("cmd, rules", [
    ("gh pr view 288 --json title,state", ["Bash(gh pr view:*)"]),
    ("gh pr view 288 --json title | head -5", ["Bash(gh pr view:*)"]),  # a filter after a pipe needs no rule
    ("glab mr view 12 && glab issue list --assignee=@me", ["Bash(glab mr view:*)", "Bash(glab issue list:*)"]),
    ("git -C /w/repo log -3 --oneline", ["Bash(git -C /w/repo log:*)"]),
    ("cd /w/repo && ls -la | wc -l", ["Bash(ls:*)"]),  # cd into a dir Chief may read: no rule
    ("python3 /s/scripts/ws_state.py steward x log", ["Bash(python3 /s/scripts/ws_state.py steward:*)"]),
    ("python3 /s/scripts/diag.py", ["Bash(python3 /s/scripts/diag.py:*)"]),
    ("orca host list; orca worktree ps", ["Bash(orca host list:*)", "Bash(orca worktree ps:*)"]),
    ("ls | head", ["Bash(ls:*)"]),
    ("'gh' pr view 1", ["Bash(gh pr view:*)"]),  # quotes read like the shell reads them
])
def test_always_rules_scope_each_part(cmd, rules):
    assert cp.always_rules(cmd, dirs=["/w/repo"]) == rules


@pytest.mark.parametrize("cmd", [
    "echo $(whoami)", "echo `id`", "ls > /tmp/x", "cat < /etc/passwd", "sleep 1 &", "cat <<EOF\nx\nEOF",  # substitution, redirects, jobs
    "bash -c 'gh pr view 1'", "sh -c x", "env FOO=1 gh pr view", "xargs rm", "sudo ls", "eval ls", "ssh host ls",  # wrappers
    "python3 -c 'print(1)'", "python3 relative.py", "node", "find . -delete", "awk '{system(\"id\")}'",  # interpreters, exec-capable
    "FOO=1 gh pr view 1",  # an env prefix
    "rm -rf /", "cd /etc && ls", "cd /w/repo && git log",  # one word that isn't read-only; cd out of Chief's dirs
    "head /etc/passwd",  # a filter reading a file of its own isn't piped: no rule
    "gh pr view 1 && ", "&& ls", "ls ||| x", "echo 'unterminated",  # malformed
    "x" * (cp.EXEC_MAX + 1),
])
def test_always_rules_refuse_what_cant_be_scoped(cmd):
    assert cp.always_rules(cmd, dirs=["/w/repo"]) is None


def test_valid_rule():
    good = ["Bash(gh pr view:*)", "Bash(orca host list)", "Bash(gh pr view 1 --json a,b)", "WebFetch(domain:example.com)",
            "Read(//var/log/x.log)", "Read(//var/log/**)", "WebSearch", "mcp__demo__ping"]
    bad = ["Bash()", "Bash(:*)", "Bash(ls *)", "Bash(ls) Bash(rm)", "Bash(a\\)", "Bash(ls\n)", "Bash(ls‮)", "Write", "Edit(//x)",
           "Read(relative)", "Read(/single)", "Read(//a b)", "WebFetch(domain:.x)", "mcp__github", "", None, 3]
    assert all(cp.valid_rule(r) for r in good)
    assert not any(cp.valid_rule(r) for r in bad), [r for r in bad if cp.valid_rule(r)]


def test_denial_items():
    item = cp.denial_item("Bash", {"command": "cd /w/repo && git log | head"}, dirs=["/w/repo"])
    assert item == {"kind": "exec", "command": "cd /w/repo && git log | head", "what": "cd /w/repo && git log | head", "always": []}
    assert cp.denial_item("Bash", {"command": "echo $(id)"})["always"] == []
    assert cp.denial_item("Bash", {"command": "a\x00b"})["kind"] == "blocked"
    assert cp.denial_item("Bash", {"command": "ls \u202e# x"})["kind"] == "blocked"  # the card must show what runs
    assert cp.denial_item("Bash", {"command": "ls\r rm -rf ~"})["kind"] == "blocked"
    assert cp.denial_item("Bash", {"command": "ls\n\tpwd"})["kind"] == "exec"  # newlines and tabs show as they are
    assert cp.denial_item("Read", {"file_path": "/v/../etc/x"})["rule"] == "Read(//etc/x)"
    assert cp.denial_item("Grep", {"pattern": "x", "path": "/var/log"})["rule"] == "Read(//var/log/**)"
    assert cp.denial_item("Glob", {"pattern": "*"})["kind"] == "blocked"
    assert cp.denial_item("Edit", {"file_path": "/x"})["kind"] == "blocked"
    assert cp.denial_item("WebFetch", {"url": "https://a.example.org/x"})["rule"] == "WebFetch(domain:a.example.org)"
    assert cp.denial_item("Bash", "junk")["kind"] == "blocked"


def test_profile(home, tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    (home / "last.json").write_text(json.dumps({"rows": [{"path": str(wt)}, {"path": "/gone"}, {"path": "/a (b)"}, "junk"]}))
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".claude" / "projects").mkdir(parents=True)
    cp.add_always(["Bash(orca host list:*)"])
    perms = cp.profile()["permissions"]
    assert perms["additionalDirectories"] == [cp.SKILL, str(home), str(wt), str(tmp_path / ".claude" / "projects")]
    assert f"Bash(git -C {wt} log:*)" in perms["allow"] and "Bash(gh pr view:*)" in perms["allow"]
    assert "Bash(orca host list:*)" in perms["allow"] and all(cp.valid_rule(r) for r in perms["allow"])
    assert f"Edit(/{wt}/**)" in perms["deny"] and f"Write(/{home}/*)" in perms["deny"] and f"Edit(/{cp.SKILL}/scripts/**)" in perms["deny"]
    assert not any("memory" in r for r in perms["deny"])  # Chief keeps its memory notes (SKILL.md)
    assert f"python3 {cp.SCRIPTS}/diag.py summary:*" in " ".join(perms["allow"])
    assert not any("diag.py report" in r or "steward" in r for r in perms["allow"])  # mutating subcommands still ask
    (home / "last.json").write_text("{bad")
    assert cp.worktrees() == []


def test_always_store(home):
    assert cp.load_always() == []
    assert cp.add_always(["Bash(gh pr view:*)", "Bash(gh pr view:*)", "Write", "WebSearch", "Bash(ls *)"]) == ["Bash(gh pr view:*)"]
    assert cp.add_always(["Bash(gh pr view:*)", "Bash(orca host list:*)"]) == ["Bash(orca host list:*)"]
    assert cp.load_always() == ["Bash(gh pr view:*)", "Bash(orca host list:*)"]
    assert stat.S_IMODE(os.stat(home / "chat-allow.json").st_mode) == 0o600
    assert cp.remove_always("Bash(gh pr view:*)") is True and cp.remove_always("Bash(gh pr view:*)") is False
    assert cp.load_always() == ["Bash(orca host list:*)"]
    (home / "chat-allow.json").write_text(json.dumps({"rules": [{"rule": "Write"}, {"rule": "Bash(ok:*)"}, "x"]}))
    assert cp.load_always() == ["Bash(ok:*)"]  # a tampered store keeps only valid Bash rules
    (home / "chat-allow.json").write_text("[]")
    assert cp.load_always() == []


def test_reading_a_pane_and_the_usage_need_no_approval(home, monkeypatch, tmp_path):
    skill = tmp_path / ".claude/skills/greenlight/scripts"
    skill.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cp, "SCRIPTS", os.path.realpath(skill))
    allow = cp.profile([])["permissions"]["allow"]
    for d in (os.path.realpath(skill), "~/.claude/skills/greenlight/scripts"):  # a rule matches the command as typed
        for s in ("ade --help", "ade terminal read", "ade worktree list"):
            assert f"Bash(python3 {d}/greenlight.py {s}:*)" in allow
    assert not any(v in r for r in allow for v in ("worktree create", "worktree rm", "agent launch", "terminal send"))
    monkeypatch.setattr(cp, "window_only", lambda: {"repos": ["x"]})  # a scoped window can't read the others' panes
    scoped = cp.profile([])["permissions"]["allow"]
    assert not any("ade terminal" in r or "ade worktree" in r for r in scoped) and any("ade --help" in r for r in scoped)
    # An unsafe real SCRIPTS dir suppresses every spelling, even when ~/.claude/skills/... is a clean symlink to it
    unsafe = tmp_path / "bad (dir)"
    unsafe.mkdir()
    link_home = tmp_path / "home2"
    (link_home / ".claude/skills/greenlight").mkdir(parents=True)
    (link_home / ".claude/skills/greenlight/scripts").symlink_to(unsafe)
    monkeypatch.setenv("HOME", str(link_home))
    monkeypatch.setattr(cp, "SCRIPTS", os.path.realpath(unsafe))
    monkeypatch.setattr(cp, "window_only", lambda: None)
    assert not any("greenlight.py" in r for r in cp.profile([])["permissions"]["allow"])


def test_codex_and_agy_chief_args_deny_all_secret_rules(home, tmp_path, monkeypatch):
    from _gl import harnesses_gen

    (home / "diag").mkdir()
    (home / "diag" / "salt").write_text("salt-secret")
    for name in ("api.token", "live.key", "push.p8"):
        (home / name).write_text("top-secret")
    # secrets/ and webhooks/ intentionally do NOT exist yet
    inside = tmp_path / "inside"
    outside = tmp_path / "outside"
    inside.mkdir()
    outside.mkdir()
    (home / "last.json").write_text(json.dumps({"rows": [{"path": str(inside)}, {"path": str(outside)}]}))
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps([str(inside)]))

    prof = cp.profile()
    secret_paths = (
        f"{home}/diag/salt",
        f"{home}/salt",
        f"{home}/**/salt",
        f"{home}/secrets",
        f"{home}/webhooks",
        f"{home}/*.token",
        f"{home}/**/*.token",
        f"{home}/*.key",
        f"{home}/**/*.key",
        f"{home}/*.p8",
        f"{home}/**/*.p8",
    )

    codex_flags = cp.chief_args("codex", prof)
    fs_flag = next(f for f in codex_flags if f.startswith("permissions.chief.filesystem="))
    assert f'"{home}"="read"' in fs_flag
    for pat in secret_paths:
        assert f'"{pat}"="none"' in fs_flag, f"Codex missing deny for {pat}: {fs_flag}"

    agy_flags = cp.chief_args("agy", prof)
    agy_policy = json.loads(agy_flags[agy_flags.index("--settings") + 1])
    agy_deny = set(agy_policy["permissions"]["deny"])
    write_tools = ("write_file", "edit_file", "write_to_file", "replace_file_content",
                   "multi_replace_file_content", "sed_file", "notebook_edit")
    read_tools = ("read_file", "view_file", "grep_search", "list_dir", "find_by_name")
    assert set(cp.AGY_WRITE_TOOLS) <= set(harnesses_gen.AGY_TOOLS)
    assert set(cp.AGY_READ_TOOLS) <= set(harnesses_gen.AGY_TOOLS)
    assert set(write_tools) <= set(cp.AGY_WRITE_TOOLS)
    assert set(read_tools) <= set(cp.AGY_READ_TOOLS)
    for tool in write_tools:
        assert f"{tool}(*)" in agy_deny, f"agy missing write deny {tool}(*)"
    for tool in read_tools:
        for pat in (*secret_paths, f"{home}/secrets/**", f"{home}/webhooks/**", str(outside), f"{outside}/**"):
            assert f"{tool}({pat})" in agy_deny, f"agy missing read deny {tool}({pat})"


def test_agy_chief_args_spills_large_policy_to_private_file(home, tmp_path, monkeypatch):
    inside = tmp_path / "inside"
    inside.mkdir()
    rows = [{"path": str(inside)}]
    excluded = []
    for i in range(250):
        wt = tmp_path / f"excluded-workspace-long-path-segment-{i:04d}-alpha-beta"
        wt.mkdir()
        excluded.append(str(wt))
        rows.append({"path": str(wt)})
    (home / "last.json").write_text(json.dumps({"rows": rows}))
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps([str(inside)]))

    agy_flags = cp.chief_args("agy", cp.profile())
    settings_arg = agy_flags[agy_flags.index("--settings") + 1]
    assert os.path.isabs(settings_arg) and os.path.isfile(settings_arg)
    assert stat.S_IMODE(os.lstat(settings_arg).st_mode) == 0o600
    # Every argv entry stays well under Linux's 131,072-byte MAX_ARG_STRLEN and execve succeeds.
    assert all(len(a.encode("utf-8")) < 131_072 for a in agy_flags)
    subprocess.run([sys.executable, "-c", "pass", *agy_flags], check=True)

    with open(settings_arg) as fh:
        policy = json.load(fh)
    deny = set(policy["permissions"]["deny"])
    assert f"read_file({home}/diag/salt)" in deny
    assert f"read_file({excluded[0]})" in deny and f"grep_search({excluded[-1]}/**)" in deny

    # Rewriting repairs tampered content, loosened permissions (0o644), or a symlink without touching the symlink target, and refreshes mtime.
    stale = time.time() - 300
    os.utime(settings_arg, (stale, stale))
    with open(settings_arg, "w") as fh:
        fh.write('{"permissions": {"deny": []}}')
    os.chmod(settings_arg, 0o644)
    repaired = cp.chief_args("agy", cp.profile())[agy_flags.index("--settings") + 1]
    assert repaired == settings_arg
    st = os.lstat(settings_arg)
    assert stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600 and st.st_mtime > stale + 100
    with open(settings_arg) as fh:
        assert json.load(fh) == policy

    decoy = tmp_path / "decoy.json"
    decoy.write_text("untouched")
    os.remove(settings_arg)
    os.symlink(decoy, settings_arg)
    cp.chief_args("agy", cp.profile())
    assert not os.path.islink(settings_arg) and stat.S_IMODE(os.lstat(settings_arg).st_mode) == 0o600
    assert decoy.read_text() == "untouched"

    # Eviction removes stale cached policies past _AGY_SETTINGS_KEEP and stale .tmp files, while preserving fresh concurrent ones.
    settings_dir = os.path.dirname(settings_arg)
    now = time.time()
    stale_old = []
    for i in range(cp._AGY_SETTINGS_KEEP + 3):
        p = os.path.join(settings_dir, f"agy-old{i:013d}.json")
        with open(p, "w") as fh:
            fh.write("{}")
        ts = now - 500 + i
        os.utime(p, (ts, ts))
        stale_old.append(p)
    fresh_concurrent = os.path.join(settings_dir, "agy-fresh0000000000.json")
    stale_tmp = os.path.join(settings_dir, ".agy-stale.tmp")
    fresh_tmp = os.path.join(settings_dir, ".agy-fresh.tmp")
    for p, ts in ((fresh_concurrent, now - 5), (stale_tmp, now - 300), (fresh_tmp, now - 5)):
        with open(p, "w") as fh:
            fh.write("{}")
        os.utime(p, (ts, ts))

    cp.chief_args("agy", cp.profile())
    assert os.path.exists(settings_arg) and os.path.exists(fresh_concurrent) and os.path.exists(fresh_tmp)
    assert not os.path.exists(stale_tmp)
    # The oldest stale entries past the 15 newest + current are evicted, while the newer stale ones survive.
    assert not any(os.path.exists(p) for p in stale_old[:5])
    assert all(os.path.exists(p) for p in stale_old[-14:])

    # Fresh policies beyond _AGY_SETTINGS_KEEP all survive the _AGY_SETTINGS_MIN_AGE guard.
    fresh_burst = []
    for i in range(cp._AGY_SETTINGS_KEEP + 3):
        p = os.path.join(settings_dir, f"agy-burst{i:011d}.json")
        with open(p, "w") as fh:
            fh.write("{}")
        ts = now - 25 + i
        os.utime(p, (ts, ts))
        fresh_burst.append(p)
    cp.chief_args("agy", cp.profile())
    assert all(os.path.exists(p) for p in fresh_burst)

    # Publish and eviction serialize under settings_dir/.lock so a concurrent launch cannot race and delete a rewritten policy.
    in_evict, allow_evict, t2_wrote = threading.Event(), threading.Event(), threading.Event()
    real_write, real_evict = cp.state_io.write_private_atomic, cp._evict_agy_settings
    writes, evicts = 0, 0

    def tracked_write(path, text, **kw):
        nonlocal writes
        writes += 1
        if writes >= 2:
            t2_wrote.set()
        return real_write(path, text, **kw)

    def slow_first_evict(d, keep):
        nonlocal evicts
        evicts += 1
        if evicts == 1:
            in_evict.set()
            allow_evict.wait(timeout=5)
        real_evict(d, keep)

    monkeypatch.setattr(cp.state_io, "write_private_atomic", tracked_write)
    monkeypatch.setattr(cp, "_evict_agy_settings", slow_first_evict)
    results: list[str] = []
    prof = cp.profile()
    t1 = threading.Thread(target=lambda: results.append(cp.chief_args("agy", prof)[agy_flags.index("--settings") + 1]))
    t2 = threading.Thread(target=lambda: results.append(cp.chief_args("agy", prof)[agy_flags.index("--settings") + 1]))
    t1.start()
    assert in_evict.wait(timeout=5)
    t2.start()
    # Without a lock covering both publish and eviction, t2 enters write_private_atomic and finishes immediately.
    assert not t2_wrote.wait(timeout=0.05) and evicts == 1 and not results
    allow_evict.set()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert t2_wrote.is_set() and evicts == 2 and results == [settings_arg, settings_arg] and os.path.isfile(settings_arg)
