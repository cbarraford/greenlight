"""external.py: agents outside greenlight's tmux, by worktree, and what the scan, cleanup and native rows do with them (#195)."""
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

import ade_basement
import cleanup
import external
import greenlight


def test_agent_of():
    assert external.agent_of(["claude", "--resume"]) == "claude"
    assert external.agent_of(["/srv/bin/codex"]) == "codex"
    assert external.agent_of(["node", "/usr/lib/node_modules/@openai/codex/bin/codex.js"]) == "codex"
    assert external.agent_of(["node", "/srv/x/node_modules/@anthropic-ai/claude-code/cli.js"]) == "claude"
    assert external.agent_of(["node", "/srv/x/node_modules/@google/gemini-cli/dist/index.js"]) == "gemini"
    assert external.agent_of(["agy"]) == "agy" and external.agent_of(["opencode", "run"]) == "opencode"
    assert external.agent_of(["/opt/antigravity/antigravity", "."]) is None  # the editor, open for days, isn't an agent
    assert external.agent_of(["/Applications/Claude.app/Contents/MacOS/Claude"]) is None  # a desktop app: its CLI children count
    assert external.agent_of(["/opt/x/codex", "--type=renderer"]) is None
    assert external.agent_of(["vim", "codex.md"]) is None  # an argument naming an agent isn't one
    assert external.agent_of(["zsh"]) is None and external.agent_of([]) is None
    assert external.agent_of(["env", "-i", "claude"]) == "claude"  # a launcher's flags are skipped
    assert external.agent_of(["env", "FOO=1", "claude"]) == "claude"  # and its VAR=value
    assert external.agent_of(["bun", "run", "/srv/n/@anthropic-ai/claude-code/cli.js"]) == "claude"
    assert external.agent_of(["deno", "run", "-A", "/srv/n/@google/gemini-cli/dist/index.js"]) == "gemini"
    assert external.agent_of(["node", "--require", "/srv/hook.js", "/srv/n/@anthropic-ai/claude-code/cli.js"]) == "claude"
    assert external.agent_of(["node", "--a", "--b", "/srv/n/@openai/codex/bin/codex.js"]) == "codex"
    assert external.agent_of(["/Applications/Foo.app/Contents/Resources/bin/claude", "-p", "x"]) == "claude"  # shipped in an app
    assert external.agent_of(["node", "/srv/server.js", "claude"]) is None  # a script's argument naming an agent isn't one
    assert external.agent_of(["claude", "-p", "fix the crash in Greenlight.app/Contents/MacOS"]) == "claude"  # a prompt isn't the program
    assert external.agent_of(["claude", "mcp", "serve"]) is None  # a server that never edits a folder
    assert external.agent_of(["opencode", "serve"]) == "opencode"  # an ADE's per-worktree opencode server runs its sessions
    assert external.agent_of(["codex", "app-server"]) == "codex"  # T3's and VS Code's per-session codex: an agent
    assert external.agent_of(["/srv/.codex/bin/codex", "app-server", "daemon", "pid-update-loop"]) is None  # the machine-wide daemon
    assert external.agent_of(["codex", "app-server", "--listen", "unix://x"]) is None
    assert external.agent_of(["codex", "app-server", "--listen", "stdio://"]) == "codex"  # a session's, spelled out
    assert external.agent_of(["codex", "app-server", "--listen=stdio://"]) == "codex"
    assert external.agent_of(["codex", "app-server", "-c", "k=v", "--listen", "stdio://"]) == "codex"  # past the first words
    assert external.agent_of(["node", "/srv/n/@anthropic-ai/claude-agent-sdk/cli.js", "--output-format", "stream-json"]) == "claude"  # T3's Claude
    assert external.agent_of(["/Applications/T3.app/Contents/MacOS/T3", "/srv/n/@anthropic-ai/claude-agent-sdk/cli.js"]) == "claude"  # as node
    assert external.agent_of(["node", "/srv/n/@anthropic-ai/claude-code/cli.js", "mcp", "serve"]) is None
    framework = "/opt/homebrew/Frameworks/Python.framework/Versions/3.13/Resources/Python.app/Contents/MacOS/Python"  # macOS's python3 in ps
    assert external.agent_of([framework, "/srv/bin/claude"]) == "claude"
    assert external.agent_of([framework, "-m", "http.server", "claude"]) is None
    assert external.agent_of(["codex", "mcp-server"]) is None and external.agent_of(["codex", "exec", "fix it"]) == "codex"


PROCS = {
    1: {"ppid": 0, "argv": ["init"]},
    10: {"ppid": 1, "argv": ["tmux", "-L", "greenlight"]},
    11: {"ppid": 10, "argv": ["zsh"]},                    # a greenlight pane
    12: {"ppid": 11, "argv": ["claude"]},                 # ours: under that pane
    20: {"ppid": 1, "argv": ["orca-terminal"]},
    21: {"ppid": 20, "argv": ["claude"]},                 # Orca's: external
    22: {"ppid": 21, "argv": ["node", "/srv/mcp/server.js"]},
    23: {"ppid": 21, "argv": ["claude", "mcp"]},          # a claude's own child claude: not another agent
    30: {"ppid": 1, "argv": ["node", "/srv/n/@openai/codex/bin/codex.js"]},  # a plain terminal's codex
    31: {"ppid": 30, "argv": ["codex"]},                  # its native binary: the same agent
    40: {"ppid": 39, "argv": ["gemini"], "start": 1700000000},  # parent gone
    50: {"ppid": 21, "argv": ["codex", "exec"]},          # the Orca claude runs codex in another worktree: its own agent
}
CWD = {21: "/srv/w/app-feat", 22: "/srv/w/app-feat", 23: "/srv/w/app-feat", 30: "/srv/w/app-feat/sub",
       31: "/srv/w/app-feat/sub", 40: "/srv/w/elsewhere", 12: "/srv/w/app-mine", 50: "/srv/w/app-other"}


def test_scan_finds_only_outside_agents():
    got = external.scan(procs=PROCS, roots={11}, cwd_of=CWD.get)
    assert got == [{"pid": 21, "agent": "claude", "cwd": "/srv/w/app-feat", "start": None},
                   {"pid": 30, "agent": "codex", "cwd": "/srv/w/app-feat/sub", "start": None},
                   {"pid": 40, "agent": "gemini", "cwd": "/srv/w/elsewhere", "start": 1700000000},
                   {"pid": 50, "agent": "codex", "cwd": "/srv/w/app-other", "start": None}]
    assert external.scan(procs=PROCS, roots=set(), cwd_of=CWD.get)[0]["pid"] == 12  # no greenlight tmux: every agent is external
    # one of our pane's agents running another in a different worktree (`cd ../B && codex exec`): that one is outside
    ours = {11: {"ppid": 1, "argv": ["zsh"]}, 12: {"ppid": 11, "argv": ["claude"]}, 13: {"ppid": 12, "argv": ["bash"]},
            14: {"ppid": 13, "argv": ["codex", "exec"]}}
    got = external.scan(procs=ours, roots={11: "/w/mine"}, cwd_of={12: "/w/mine/src", 14: "/w/other"}.get)
    assert [(a["pid"], a.get("pane")) for a in got] == [(12, "/w/mine"), (14, "/w/mine")]
    owned = external.by_worktree(["/w/mine", "/w/other"], got)
    assert {k: [a["pid"] for a in v] for k, v in owned.items()} == {"/w/other": [14]}  # ours stays ours; the other counts there
    nested = external.scan(procs=ours, roots={11: "/w/mine"}, cwd_of={12: "/w/mine", 14: "/w/mine/.wt/b"}.get)
    owned = external.by_worktree(["/w/mine", "/w/mine/.wt/b"], nested)  # a worktree nested in the pane's folder
    assert {k: [a["pid"] for a in v] for k, v in owned.items()} == {"/w/mine/.wt/b": [14]}
    # the reverse: our pane is in the nested worktree, its agent works in the parent. Asked about the parent alone, the
    # pane looks like the parent's (wrongly ours); only the whole list shows the agent is outside there
    rev = external.scan(procs=ours, roots={11: "/w/mine/.wt/b"}, cwd_of={12: "/w/mine/.wt/b", 14: "/w/mine"}.get)
    assert external.by_worktree(["/w/mine"], rev) == {}
    assert [a["pid"] for a in external.by_worktree(["/w/mine", "/w/mine/.wt/b"], rev)["/w/mine"]] == [14]
    launched = {11: {"ppid": 1, "argv": ["zsh"]}, 15: {"ppid": 11, "argv": ["opencode"]}}  # Greenlight launches opencode too
    assert external.by_worktree(["/w/b"], external.scan(procs=launched, roots={11: "/w/b"}, cwd_of={15: "/w/b"}.get)) == {}
    kid = {11: {"ppid": 1, "argv": ["zsh"]}, 12: {"ppid": 11, "argv": ["claude"]}, 13: {"ppid": 12, "argv": ["bash"]},
           16: {"ppid": 13, "argv": ["gemini", "-p", "x"]}}  # our claude's gemini in another worktree: outside there
    got = external.by_worktree(["/w/a", "/w/b"], external.scan(procs=kid, roots={11: "/w/a"}, cwd_of={12: "/w/a", 16: "/w/b"}.get))
    assert {k: [a["pid"] for a in v] for k, v in got.items()} == {"/w/b": [16]}
    assert external.scan(procs={5: {"ppid": 6, "argv": ["claude"]}, 6: {"ppid": 5, "argv": ["sh"]}}, roots=set(),
                         cwd_of=lambda p: "/x") == [{"pid": 5, "agent": "claude", "cwd": "/x", "start": None}]  # a ppid loop ends


def test_by_worktree_deepest_wins():
    found = external.scan(procs=PROCS, roots={11}, cwd_of=CWD.get)
    got = external.by_worktree(["/srv/w/app-feat/", "/srv/w/app-feat/sub", "/srv/w/app"], found)
    assert {k: [a["pid"] for a in v] for k, v in got.items()} == {"/srv/w/app-feat": [21], "/srv/w/app-feat/sub": [30]}
    assert "/srv/w/app" not in external.by_worktree(["/srv/w/app"], found)  # /srv/w/app-feat isn't inside /srv/w/app


def test_agents_cache_and_failure(monkeypatch):
    monkeypatch.setattr(external, "_CACHE", {"at": 0.0, "val": None, "failed": 0.0})
    calls = []
    monkeypatch.setattr(external, "scan", lambda: calls.append(1) or [{"pid": 1}])
    assert external.agents() == [{"pid": 1}] and external.agents() == [{"pid": 1}] and len(calls) == 1
    external.agents(fresh=True)
    assert len(calls) == 2

    def boom():
        raise external.subprocess.TimeoutExpired("lsof", 10)
    monkeypatch.setattr(external, "scan", boom)
    assert external.agents(fresh=True) == []  # listing and dispatch carry on
    with pytest.raises(external.Unknown):
        external.agents(fresh=True, strict=True)  # cleanup must not
    with pytest.raises(external.Unknown):
        external.agents(strict=True)  # a failed scan is never cached as "no agents"
    monkeypatch.setattr(external, "scan", lambda: calls.append(1) or [{"pid": 2}])
    n = len(calls)
    assert external.agents() == [] and len(calls) == n  # right after a failure: no pile-up of scans
    assert external.agents(fresh=True) == [] and len(calls) == n  # even a fresh ask waits out the failure backoff
    monkeypatch.setitem(external._CACHE, "failed", 0.0)
    assert external.agents(fresh=True) == [{"pid": 2}] and len(calls) == n + 1


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="Linux /proc")
def test_linux_proc_table_reads_this_process():
    procs = external._proc_linux()
    assert os.getpid() in procs and procs[os.getpid()]["ppid"] == os.getppid()
    assert external._cwd_linux(os.getpid()) == os.getcwd()


def test_mac_parsers(monkeypatch):
    monkeypatch.setattr(external, "_read_mac_native", lambda: None)
    monkeypatch.setattr(external, "_cwds_mac_native", lambda pids: None)
    monkeypatch.setattr(external.time, "time", lambda: 1000000)
    sup = "/opt/Application Support/x/claude"  # spaces in the path (as under ~/Library): whitespace-split args lose it
    out = {"pid=,args=": f" 101 {sup} --resume\n 102 node x\n",
           "pid=,ppid=,etime=,uid=,tdev=,comm=": f" 101  1   01:02:03 {os.getuid()} 16/4 {sup}\n 102 101 2-00:00:05 0 ?? node\nbad line\n",
           "lsof": "p101\nfcwd\nn/srv/w/app\np102\nn/srv/w/b\n"}
    monkeypatch.setattr(external, "_tty_names", lambda: {os.makedev(16, 4): "/dev/ttys004"})  # ps's tdev, by /dev's st_rdev
    monkeypatch.setattr(external.subprocess, "run",
                        lambda cmd, **k: mock.Mock(stdout=out["lsof" if "lsof" in cmd[0] else cmd[-1]], returncode=0))
    assert external._proc_mac() == {101: {"ppid": 1, "argv": [sup, "--resume"], "start": 1000000 - 3723, "other": False, "tty": "/dev/ttys004"},
                                    102: {"ppid": 101, "argv": ["node", "x"], "start": 1000000 - 172805, "other": True, "tty": None}}
    assert external.agent_of(external._proc_mac()[101]["argv"]) == "claude"
    assert external._cwds_mac([101, 102]) == {101: "/srv/w/app", 102: "/srv/w/b"} and external._cwds_mac([]) == {}


def test_etime():
    assert external.etime_secs("05") == 5 and external.etime_secs("01:05") == 65 and external.etime_secs("3-01:00:00") == 262800
    assert external.etime_secs("x") is None


def test_native_rows_carry_external_agents(monkeypatch):
    monkeypatch.setattr(ade_basement, "panes", lambda cmd=False: [])
    monkeypatch.setattr(ade_basement, "saved", lambda: ["/srv/w/app"])
    monkeypatch.setattr(ade_basement, "git", lambda repo, *a: "worktree /srv/w/app\nworktree /srv/w/app-feat\n")
    monkeypatch.setattr(ade_basement, "git_info", lambda p: {"path": p, "branch": "refs/heads/x", "isMainWorktree": p == "/srv/w/app",
                                                             "repoId": "/srv/w/app", "repo": "app", "projectId": None})
    monkeypatch.setattr(external, "agents", lambda fresh=False, strict=False: [{"pid": 21, "agent": "claude", "cwd": "/srv/w/app-feat/src", "start": 1700}])
    rows = {w["path"]: w for w in ade_basement.worktrees()}
    assert rows["/srv/w/app"]["agents"] == []
    (ag,) = rows["/srv/w/app-feat"]["agents"]
    assert ag["state"] == "working" and ag["external"] and ag["agentType"] == "claude" and ag["pid"] == 21 and ag["stateStartedAt"] == 1700000
    assert greenlight.primary_agent(rows["/srv/w/app-feat"]["agents"]) is ag
    mine = {"state": "waiting", "agentType": "claude", "updatedAt": 5}  # an agent of ours waiting here still shows first
    assert greenlight.primary_agent([ag, mine]) is mine


def test_scan_keeps_off_an_external_agent():
    ws = {"next": {"owner": "agent", "step": "mr_open", "action": "x"}, "agent": {"state": "working", "type": "claude", "external": True, "ext_type": "claude"}}
    greenlight.agent_overlay(ws, {})
    assert ws["next"]["owner"] == "working" and "outside Greenlight" in ws["next"]["action"]
    ws = {"next": {"owner": "greenlight", "step": "merge", "action": "x"}, "agent": {"state": "working", "type": "codex", "external": True, "ext_type": "codex"}}
    greenlight.agent_overlay(ws, {})
    assert ws["next"]["owner"] == "working"  # no merge under it either
    ws = {"next": {"owner": "me", "step": "merge", "action": "sign off"}, "agent": {"state": "working", "external": True}}
    greenlight.agent_overlay(ws, {})
    assert ws["next"]["owner"] == "me" and ws["next"]["action"] == "sign off"  # the user's move stays theirs
    old = greenlight.NOW_MS - (greenlight.EXTERNAL_STALE_H + 1) * 3.6e6
    ws = {"next": {"owner": "greenlight", "step": "merge", "action": "x"}, "agent": {"state": "working", "type": "claude", "external": True, "since": old, "ext_type": "codex"}}
    greenlight.agent_overlay(ws, {})
    assert ws["next"]["owner"] == "me" and ws["next"]["action"].startswith("codex has been running here outside Greenlight for over 6h")  # yours to close
    # (no hour count: the action is the question's marker, so it must not change every hour and re-ask)
    ws = {"next": {"owner": "agent", "step": "ci_green", "action": "x"}, "agent": {"state": "working", "type": "claude", "external": True, "ext_type": None}}
    greenlight.agent_overlay(ws, {})  # a failed process check (by_worktree_safe's placeholder): held, and says so
    assert ws["next"]["owner"] == "working" and "process check failed" in ws["next"]["action"]


def test_cleanup_never_deletes_under_an_external_agent(monkeypatch, tmp_path):
    monkeypatch.setattr(external, "agents", lambda fresh=False, strict=False: [{"pid": 7, "agent": "codex", "cwd": "/srv/w/app-feat"}])
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    assert cleanup.outside_agent("/srv/w/app-feat") == "codex" and cleanup.outside_agent("/srv/w/app-other") is None
    # evaluate(): a merged MR's worktree, clean and idle, is still kept while the agent runs in it
    wt = tmp_path / "w"
    wt.mkdir()
    repo = mock.Mock(error=None, default="main", base="origin/main", project="g/p")
    repo.mrs.return_value = [{"state": "merged", "label": "!4", "sha": "abc", "iid": 4}]
    monkeypatch.setattr(cleanup, "git", lambda path, *a, check=True: "abc" if a[:1] == ("rev-parse",) else "")
    monkeypatch.setattr(cleanup, "post_merge_left", lambda *a: None)
    monkeypatch.setattr(external, "agents", lambda fresh=False, strict=False: [{"pid": 7, "agent": "codex", "cwd": str(wt)}])
    w = {"path": str(wt), "branch": "refs/heads/feat", "id": "w", "comment": ""}
    assert cleanup.evaluate(w, repo, set()) == ("skip", "MR !4 merged, but codex runs in it outside Greenlight")

    def unknown(fresh=False, strict=False):
        assert strict, "cleanup must ask strictly: a lenient scan answers [] on failure"
        raise external.Unknown("TimeoutExpired")
    monkeypatch.setattr(external, "agents", unknown)  # the process check failed: never a candidate
    assert cleanup.evaluate(w, repo, set())[0] == "skip"
    monkeypatch.setattr(external, "agents", lambda fresh=False, strict=False: [{"pid": 8, "agent": "claude", "cwd": str(wt / ".wt" / "b")}])
    assert cleanup.outside_agent(str(wt), paths=[str(wt), str(wt / ".wt" / "b")]) == "claude"  # nested: removing wt removes it too
    rev = [{"pid": 14, "agent": "codex", "cwd": str(wt), "pane": str(wt / ".wt" / "b")}]  # our nested pane's codex in wt
    monkeypatch.setattr(external, "agents", lambda fresh=False, strict=False: rev)
    monkeypatch.setattr(cleanup, "ALL_PATHS", [str(wt), str(wt / ".wt" / "b")])  # scan() fills it with every worktree
    assert cleanup.outside_agent(str(wt)) == "codex"
    monkeypatch.setattr(cleanup, "ALL_PATHS", [])
    assert cleanup.outside_agent(str(wt)) is None  # (what asking about wt alone would have said)
    assert cleanup.evaluate(w, repo, set()) == ("candidate", "MR !4 merged")


def test_tty_of_names_a_device_as_ps_did():
    names = {os.makedev(16, 4): "/dev/ttys004"}
    assert external._tty_of("16/4", names) == "/dev/ttys004"
    assert external._tty_of("??", names) is None  # no terminal
    assert external._tty_of("16/5", names) is None  # not in /dev (closed since): no out_at, so it counts as at work
    assert external._tty_of("16", names) is None and external._tty_of("a/b", names) is None and external._tty_of("", names) is None
    if os.path.exists("/dev/tty"):  # the one tty every system has: /dev's st_rdev, by name
        assert external._tty_names()[os.stat("/dev/tty").st_rdev] == "/dev/tty"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS ptys are /dev/ttys*")
def test_tty_names_finds_a_live_pty():
    import pty
    main, sub = pty.openpty()
    try:
        name, rdev = os.ttyname(sub), os.fstat(sub).st_rdev
        names = external._tty_names()
        assert names[rdev] == name and name.startswith("/dev/tty")
        assert external._tty_of(f"{os.major(rdev)}/{os.minor(rdev)}", names) == name  # what `ps -o tdev=` prints
    finally:
        os.close(sub)
        os.close(main)


def test_orchestrate_rechecks_afresh():
    src = (Path(__file__).resolve().parent.parent / "scripts" / "orchestrate.py").read_text()
    main = src[src.index('diag.install("orchestrate")'):]
    assert "external.TTL = 0" in main[:300]  # its re-check before a dispatch never reuses the tick's scan


def test_basement_delete_warns(monkeypatch, tmp_path):
    import dash
    monkeypatch.setattr(dash, "outside_agent", lambda path: "codex")
    monkeypatch.setattr(dash, "tree", lambda p: (None, {"isPinned": False}))
    info = dash.tree_info(str(tmp_path))  # not a git checkout: git status fails
    assert info["error"] and info["outside"] == "codex"  # the page's dialog (which then forces) still lists the agent
    monkeypatch.setattr(dash, "tree_info", lambda p: {"error": "not a git checkout"})  # an older answer with no "outside"
    assert dash.tree_rm("/srv/w/x") == {"risks": ["not a git checkout", "codex runs in it outside Greenlight"]}
    monkeypatch.setattr(dash, "tree_info", lambda p: {"dirty": 0, "unpushed": 0, "outside": dash.outside_agent(p)})
    assert dash.tree_rm("/srv/w/x") == {"risks": ["codex runs in it outside Greenlight"]}  # asks first (the page lists it, tree_info's "outside")
    monkeypatch.undo()
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    ab = dash.importlib.import_module("ade_basement")
    monkeypatch.setattr(external, "agents", lambda fresh=False, strict=False: [{"pid": 14, "agent": "codex", "cwd": "/srv/w/x", "pane": "/srv/w/x/.wt/b"}])
    monkeypatch.setattr(ab, "worktrees", lambda: [{"path": "/srv/w/x"}, {"path": "/srv/w/x/.wt/b"}])
    assert dash.outside_agent("/srv/w/x") == "codex"  # the Delete check passes the whole worktree list
    monkeypatch.setattr(ab, "worktrees", lambda: 1 / 0)
    assert "can't be ruled out" in dash.outside_agent("/srv/w/x")  # no worktree list: Delete asks rather than guess
    listed = []
    monkeypatch.setattr(ab, "worktrees", lambda: listed.append(1) or [])
    assert dash.outside_agent("/srv/w/quiet") is None and listed == []  # nothing near it: no costly listing


def test_basement_delete_check_scans_once(monkeypatch):
    """Delete's check reads the one fresh scan it ran: a second full ps and lsof doubled a burst's (#482 perf)."""
    import dash
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    ab = dash.importlib.import_module("ade_basement")
    calls = []
    monkeypatch.setattr(external, "agents", lambda fresh=False, strict=False: calls.append((fresh, strict)) or
                        [{"pid": 14, "agent": "codex", "cwd": "/srv/w/x", "pane": "/srv/w/x/.wt/b"}])
    monkeypatch.setattr(ab, "worktrees", lambda: [{"path": "/srv/w/x"}, {"path": "/srv/w/x/.wt/b"}])
    assert dash.outside_agent("/srv/w/x") == "codex"
    assert calls == [(True, True)]  # one scan, fresh (begun after the page asked) and strict
    monkeypatch.setattr(ab, "worktrees", lambda: [{"path": "/srv/w/x"}])
    calls.clear()
    assert dash.outside_agent("/srv/w/x") is None and calls == [(True, True)]  # its own pane's agent: ours, still one scan
    assert cleanup.outside_agent("/srv/w/x", paths=["/srv/w/x", "/srv/w/x/.wt/b"], found=[]) is None and calls == [(True, True)]


def test_dash_marks_rows_any_ade_listed(monkeypatch):
    import dash
    rows = [{"path": "/srv/w/orca-made", "ade": "orca", "agent": "done"}, {"path": "/srv/w/quiet", "ade": "orca", "agent": "done"}]
    monkeypatch.setattr(external, "agents", lambda fresh=False, strict=False: [{"pid": 3, "agent": "claude", "cwd": "/srv/w/orca-made/src"}])
    failed = [{"path": "/srv/w/a", "ade": "orca", "agent": "done"}]
    monkeypatch.setattr(external, "by_worktree_safe", lambda paths: {"/srv/w/a": [{"agent": None}]})
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    dash.mark_external(failed)
    assert failed[0]["agent"] == "working"  # a failed scan: every row busy, so the page starts nothing beside an agent
    monkeypatch.undo()
    monkeypatch.setattr(external, "agents", lambda fresh=False, strict=False: [{"pid": 3, "agent": "claude", "cwd": "/srv/w/orca-made/src"}])
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    dash.mark_external(rows)
    assert rows[0]["external"] and rows[0]["agent"] == "working" and "external" not in rows[1] and rows[1]["agent"] == "done"
    mine = [{"path": "/srv/w/orca-made", "ade": "native", "agent": "waiting"}]  # a native row already says (primary_agent)
    dash.mark_external(mine)
    assert "external" not in mine[0]
    assert dash.resume_agent({"state": "working", "agentType": "codex", "external": True}) == {"state": "working", "external": True}
    assert dash.resume_agent(None) is None and dash.resume_agent({"state": "done", "agentType": "claude"})["agentType"] == "claude"
    # (the page's auto-run, auto-merge and Delete guards key on a working agent)


def test_symlinked_listings(monkeypatch, tmp_path):
    import dash
    tree = tmp_path / "tree"
    (tree / ".wt" / "child").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tree)
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    monkeypatch.setattr(external, "agents", lambda fresh=False, strict=False: [{"pid": 9, "agent": "claude", "cwd": str(tree / ".wt" / "child")}])
    link, child = str(tmp_path / "link"), str(tree / ".wt" / "child")
    assert cleanup.outside_agent(link, paths=[link, child]) == "claude"  # the parent listed through a symlink, the child not
    monkeypatch.setattr(dash.importlib.import_module("ade_basement"), "worktrees", lambda: [{"path": link}, {"path": child}])
    assert dash.outside_agent(link) == "claude"  # the Delete check's "anything near it?" resolves too


def test_tmux_roots_and_symlinks(monkeypatch, tmp_path):
    run = lambda rc, out="", err="": monkeypatch.setattr(external.subprocess, "run", lambda *a, **k: mock.Mock(returncode=rc, stdout=out, stderr=err))
    run(0, "11\t/w/a\n12\t/w/b c\n")
    assert external._tmux_roots() == {11: "/w/a", 12: "/w/b c"}
    run(1, err="no server running on /tmp/tmux-1/greenlight")
    assert external._tmux_roots() == {}  # no server: nothing of ours runs
    run(1, err="server exited unexpectedly")
    with pytest.raises(OSError):
        external._tmux_roots()  # can't tell ours from theirs: never "all of them are outside"
    real = tmp_path / "real"
    (real / "src").mkdir(parents=True)
    (tmp_path / "link").symlink_to(real)
    got = external.by_worktree([str(tmp_path / "link")], [{"pid": 1, "agent": "claude", "cwd": str(real / "src")}])
    assert list(got) == [str(tmp_path / "link")]  # keyed by the path as given


def test_linux_cwd_unreadable(monkeypatch):
    def denied(path):
        raise PermissionError(path)
    monkeypatch.setattr(external.os, "readlink", denied)
    monkeypatch.setattr(external.os, "stat", lambda p: mock.Mock(st_uid=os.getuid()))
    with pytest.raises(PermissionError):
        external._cwd_linux(1)  # ours and unreadable: the scan fails (closed), never "no agent here"
    monkeypatch.setattr(external.os, "stat", lambda p: mock.Mock(st_uid=os.getuid() + 1))
    assert external._cwd_linux(1) is None  # another user's: skipped (a known limit)
    monkeypatch.setattr(external.os, "readlink", lambda p: (_ for _ in ()).throw(FileNotFoundError(p)))
    assert external._cwd_linux(1) is None  # exited


def test_failures_fail_closed(monkeypatch):
    def unknown(fresh=False, strict=False):
        raise external.Unknown("OSError")
    monkeypatch.setattr(external, "agents", unknown)
    got = external.by_worktree_safe(["/srv/w/a/", "/srv/w/b"])  # dispatch waits a tick instead of landing in a live session
    assert set(got) == {"/srv/w/a", "/srv/w/b"} and got["/srv/w/a"][0]["agent"] is None
    monkeypatch.setattr(external.platform, "system", lambda: "Darwin")  # lsof gave no cwd for a live agent: not "none here"
    monkeypatch.setattr(external, "_alive", lambda pid: True)
    with pytest.raises(OSError, match="no cwd"):
        external.scan(procs={7: {"ppid": 1, "argv": ["claude"]}}, roots=set(), cwd_of=lambda p: None)
    deep = {11: {"ppid": 1, "argv": ["zsh"]}, 12: {"ppid": 11, "argv": ["claude"]}, 13: {"ppid": 12, "argv": ["bash"]},
            14: {"ppid": 13, "argv": ["codex", "exec"]}}
    with pytest.raises(OSError, match="no cwd"):  # our claude's codex, maybe in another worktree, with no cwd: fails closed
        external.scan(procs=deep, roots={11: "/w/a"}, cwd_of={12: "/w/a"}.get)
    assert external.scan(procs=deep, roots={11: "/w/a"}, cwd_of={14: "/w/a"}.get)[0]["pid"] == 14  # the pane's own claude missed: fine
    # another user's agent (root's, a second account's): skipped, not a failure that holds every worktree
    assert external.scan(procs={8: {"ppid": 1, "argv": ["claude"], "other": True}}, roots=set(), cwd_of=lambda p: None) == []
    assert external.scan(procs={9: {"ppid": 1, "argv": ["claude"]}}, roots=set(), cwd_of=lambda p: "") == []  # lsof listed it, no path (its folder was deleted): seen
    monkeypatch.setattr(external, "_alive", lambda pid: False)  # it exited mid-scan: nothing to find
    assert external.scan(procs={7: {"ppid": 1, "argv": ["claude"]}}, roots=set(), cwd_of=lambda p: None) == []


# --- an outside agent idle at its prompt: seen by its terminal's last output, no longer "working" for as long as it lives ---

def _at(tmp_path, name, ago):
    """A stand-in terminal device whose last output was `ago` seconds back."""
    f = tmp_path / name
    f.write_text("")
    t = external.time.time() - ago
    os.utime(f, (t, t))
    return str(f)


def test_scan_reads_each_agents_terminal_output_time(tmp_path):
    procs = {21: {"ppid": 1, "argv": ["claude"], "tty": _at(tmp_path, "idle", 3600)},
             30: {"ppid": 1, "argv": ["codex"], "tty": _at(tmp_path, "busy", 2)},
             40: {"ppid": 1, "argv": ["gemini"], "tty": None},                         # no terminal (a pipe, an editor's)
             50: {"ppid": 1, "argv": ["agy"], "tty": str(tmp_path / "gone")}}          # its device can't be read
    got = {a["pid"]: a for a in external.scan(procs=procs, roots=set(), cwd_of=lambda p: f"/w/{p}")}
    assert abs(external.time.time() - got[21]["out_at"] - 3600) < 5 and abs(external.time.time() - got[30]["out_at"]) < 7
    assert "out_at" not in got[40] and "out_at" not in got[50]
    assert external.quiet(got[21], 1800) and not external.quiet(got[21], 7200)
    assert not external.quiet(got[30], 60)
    assert not external.quiet(got[40], 60) and not external.quiet(got[50], 0)  # unknown is never quiet: it holds, as before
    assert not external.quiet({"pid": None, "agent": None, "cwd": "/w", "start": None}, 0)  # by_worktree_safe's failed check


def test_terminal_of_a_process():
    assert external._tty_linux(0x8803) == "/dev/pts/3" and external._tty_linux(0x10884B) == "/dev/pts/331"
    assert external._tty_linux(0) is None and external._tty_linux(0x0401) is None  # none; a console, not a pty
    if os.path.isdir("/proc/self"):
        assert "tty" in external._proc_linux()[os.getpid()]


def test_native_rows_tell_an_idle_external_agent_from_a_working_one(monkeypatch):
    monkeypatch.setattr(ade_basement, "panes", lambda cmd=False: [])
    monkeypatch.setattr(ade_basement, "saved", lambda: ["/srv/w/app"])
    monkeypatch.setattr(ade_basement, "git", lambda repo, *a: "worktree /srv/w/app\nworktree /srv/w/idle\nworktree /srv/w/busy\nworktree /srv/w/blind\n")
    monkeypatch.setattr(ade_basement, "git_info", lambda p: {"path": p, "branch": "refs/heads/x", "isMainWorktree": p == "/srv/w/app",
                                                             "repoId": "/srv/w/app", "repo": "app", "projectId": None})
    now = external.time.time()
    monkeypatch.setattr(external, "agents", lambda fresh=False, strict=False: [
        {"pid": 21, "agent": "claude", "cwd": "/srv/w/idle", "start": 1700, "out_at": now - 3600},  # at its prompt for an hour
        {"pid": 22, "agent": "codex", "cwd": "/srv/w/busy", "start": 1700, "out_at": now - 3},      # its spinner just drew
        {"pid": 23, "agent": "agy", "cwd": "/srv/w/blind", "start": 1700}])                         # no terminal to read
    rows = {w["path"]: w for w in ade_basement.worktrees()}
    (idle,), (busy,), (blind,) = (rows[f"/srv/w/{n}"]["agents"] for n in ("idle", "busy", "blind"))
    # the bug: every outside agent was "working" for as long as its process lived, so a finished workspace's hex kept
    # its spinner and its Agents card (both key on agent.state == "working")
    assert idle["state"] == "done" and idle["external"] and idle["agentType"] == "claude"  # still external: no dispatch beside it
    assert busy["state"] == "working" and blind["state"] == "working"  # unknown stays working, as before
    row = greenlight.primary_agent(rows["/srv/w/idle"]["agents"])
    assert row["state"] == "done" and row["external"]


def test_cleanup_removes_a_finished_workspace_under_a_quiet_external_agent(monkeypatch, tmp_path):
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    wt = tmp_path / "w"
    wt.mkdir()
    repo = mock.Mock(error=None, default="main", base="origin/main", project="g/p")
    repo.mrs.return_value = [{"state": "merged", "label": "!4", "sha": "abc", "iid": 4}]
    monkeypatch.setattr(cleanup, "git", lambda path, *a, check=True: "abc" if a[:1] == ("rev-parse",) else "")
    monkeypatch.setattr(cleanup, "post_merge_left", lambda *a: None)
    w = {"path": str(wt), "branch": "refs/heads/feat", "id": "w", "comment": ""}
    now, found = external.time.time(), []
    monkeypatch.setattr(external, "agents", lambda fresh=False, strict=False: found)
    # the bug: merged, clean and pushed, yet kept for as long as the outside session stayed open (days)
    found[:] = [{"pid": 7, "agent": "claude", "cwd": str(wt), "out_at": now - cleanup.ACTIVE_MINUTES * 60 - 60}]
    assert cleanup.evaluate(w, repo, set()) == ("candidate", "MR !4 merged")
    assert cleanup.outside_agent(str(wt)) == "claude"  # asked plainly (the Delete dialog, a launch): it is still there
    found[:] = [{"pid": 7, "agent": "claude", "cwd": str(wt), "out_at": now - 300}]  # printed 5 min ago: kept, like our own terminals
    assert cleanup.evaluate(w, repo, set()) == ("skip", "MR !4 merged, but claude runs in it outside Greenlight")
    found[:] = [{"pid": 7, "agent": "claude", "cwd": str(wt), "out_at": now - 7200},
                {"pid": 8, "agent": "codex", "cwd": str(wt / "sub"), "out_at": now - 5}]  # one of two is at work
    assert cleanup.evaluate(w, repo, set()) == ("skip", "MR !4 merged, but codex runs in it outside Greenlight")

    # the native engine's own guards: a removal goes ahead under a quiet one, a launch never starts beside it
    removed = []
    trees = [{"id": str(wt), "path": str(wt), "isMainWorktree": False, "repoId": "/srv/repo"}]
    monkeypatch.setattr(ade_basement, "worktrees", lambda: trees)
    monkeypatch.setattr(ade_basement.worktrunk, "remove", lambda repo, path, force=False: removed.append(path))
    monkeypatch.setattr(ade_basement.ade_common, "set_goal", lambda path, goal: None)
    with pytest.raises(RuntimeError, match="isn't removed under it"):
        ade_basement.remove(str(wt))  # the codex at work
    found[:] = found[:1]
    with pytest.raises(RuntimeError, match="no second agent beside it"):
        ade_basement.launch(str(wt), "claude", "")
    ade_basement.remove(str(wt))
    assert removed == [str(wt)]


def test_unified_ps_snapshot_shared_between_external_and_kids(monkeypatch):
    """external.ps_snapshot(), ade_basement._kids(), and external.ps_pairs() share one short-TTL ps pass."""
    external.clear_ps_cache()
    monkeypatch.setattr(external, "_read_mac_native", lambda: None)
    monkeypatch.setattr(ade_basement, "_KIDS", ade_basement._KIDS_INIT)
    ps_calls = []

    def fake_ps(fields):
        ps_calls.append(fields)
        if fields == "pid=,args=":
            return [" 201 zsh", " 202 /usr/bin/claude --resume"]
        if fields == "pid=,ppid=,etime=,uid=,tdev=,comm=":
            return [f" 201 1 00:10 {os.getuid()} ?? zsh", f" 202 201 00:05 {os.getuid()} ?? /usr/bin/claude"]
        return [" 201 1 00:10 zsh", " 202 201 00:05 /usr/bin/claude --resume"]

    monkeypatch.setattr(external, "_ps", fake_ps)
    monkeypatch.setattr(external, "_tty_names", dict)
    try:
        snap = external.ps_snapshot()
        count_after_first = len(ps_calls)
        assert count_after_first >= 1
        kids = ade_basement._kids()
        pairs = external.ps_pairs()
        assert len(ps_calls) == count_after_first, "ade_basement._kids and ps_pairs must reuse unified ps snapshot"
        assert 201 in kids and kids[201][0][0] == 202
        assert (202, 201) in pairs and snap["kids"] == kids
        # fresh=True forces a new ps read
        external.ps_snapshot(fresh=True)
        assert len(ps_calls) > count_after_first
    finally:
        external.clear_ps_cache()
        monkeypatch.setattr(ade_basement, "_KIDS", ade_basement._KIDS_INIT)


@pytest.mark.parametrize(
    "exc_cls",
    [subprocess.TimeoutExpired, OSError],
    ids=["timeout", "oserror"],
)
def test_snapshot_scope_bounds_failed_ps_and_retries_next_scope(monkeypatch, exc_cls):
    """Within one snapshot_scope(), a failed ps read is cached and replayed with fresh error instances; the next scope retries."""
    external.clear_ps_cache()
    calls = 0

    def fake_read(mac):
        nonlocal calls
        calls += 1
        if calls == 1:
            if exc_cls is subprocess.TimeoutExpired:
                raise subprocess.TimeoutExpired(["ps"], 10)
            raise OSError("ps exited 1")
        return {"at": 1.0, "procs": {}, "kids": {1: [(2, "00:01", "sleep 1")]}, "pairs": [(2, 1)]}

    monkeypatch.setattr(external, "_read_ps_snapshot", fake_read)
    try:
        with external.snapshot_scope():
            with pytest.raises(exc_cls) as e1:
                external.ps_kids()
            with pytest.raises(exc_cls) as e2:
                external.ps_pairs()
            with external.snapshot_scope(), pytest.raises(exc_cls) as e3:  # nested scope shares the outer scope's failure
                external.ps_snapshot()
            assert calls == 1
            assert e1.value is not e2.value and e2.value is not e3.value

        # Next scope retries and succeeds
        with external.snapshot_scope():
            assert external.ps_kids() == {1: [(2, "00:01", "sleep 1")]}
            assert external.ps_pairs() == [(2, 1)]
            assert calls == 2
    finally:
        external.clear_ps_cache()


def test_darwin_native_fallback_failure_cached_in_snapshot_scope_and_strict_unknown(monkeypatch):
    """On Darwin, _read_mac_native() -> None falling back to a failing ps is bounded per snapshot_scope and fails strict agents()."""
    external.clear_ps_cache()
    saved_cache = dict(external._CACHE)
    external._CACHE.update(at=0.0, val=None, failed=0.0)
    native_calls = 0
    ps_calls = 0

    def fake_native():
        nonlocal native_calls
        native_calls += 1
        return None

    def fake_ps(_fields):
        nonlocal ps_calls
        ps_calls += 1
        raise OSError("ps exited 1")

    monkeypatch.setattr(external.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(external, "_read_mac_native", fake_native)
    monkeypatch.setattr(external, "_ps", fake_ps)
    monkeypatch.setattr(external, "_tty_names", dict)
    monkeypatch.setattr(external, "tmux_roots", lambda fresh=False: {})
    try:
        with external.snapshot_scope():
            with pytest.raises(OSError, match="ps exited 1") as e1:
                external.ps_kids()
            with pytest.raises(OSError, match="ps exited 1") as e2:
                external.ps_pairs()
            with pytest.raises(external.Unknown):
                external.agents(fresh=True, strict=True)
            assert e1.value is not e2.value
            assert native_calls == 1
            assert 1 <= ps_calls <= 2
    finally:
        external._CACHE.update(saved_cache)
        external.clear_ps_cache()


def test_outside_agent_uses_fast_worktree_paths_without_fleet_scan(monkeypatch):
    """dash.outside_agent uses fast ade_basement.worktree_paths() instead of full ade_basement.worktrees() scan."""
    import dash

    monkeypatch.setattr(external, "agents", lambda fresh=False, strict=False: [
        {"pid": 14, "agent": "codex", "cwd": "/srv/w/x", "pane": "/srv/w/x/.wt/b"}
    ])
    fast_calls = []
    monkeypatch.setattr(ade_basement, "worktree_paths", lambda path=None: fast_calls.append(path) or ["/srv/w/x", "/srv/w/x/.wt/b"])
    monkeypatch.setattr(ade_basement, "_worktrees", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("full fleet scan called")))
    assert dash.outside_agent("/srv/w/x") == "codex"
    assert fast_calls == ["/srv/w/x"]


def test_parse_procargs2_and_fmt_etime():
    import struct

    sup = "/opt/Application Support/x/claude"
    raw = struct.pack("=i", 2) + sup.encode() + b"\x00\x00\x00" + sup.encode() + b"\x00--resume\x00"
    exec_path, argv = external._parse_procargs2(raw)
    assert exec_path == sup and argv == [sup, "--resume"]
    assert external.agent_of(argv) == "claude"
    assert external._parse_procargs2(b"") == ("", [])
    # Missing NUL after exec_path
    assert external._parse_procargs2(struct.pack("=i", 1) + b"/bin/sh") == ("", [])
    # argc == 0 still preserves exec_path
    assert external._parse_procargs2(struct.pack("=i", 0) + sup.encode() + b"\x00") == (sup, [])
    # argc > 4096 clamps rather than discarding exec_path and argv
    huge = struct.pack("=i", 5000) + sup.encode() + b"\x00" + sup.encode() + b"\x00--flag"
    assert external._parse_procargs2(huge) == (sup, [sup, "--flag"])
    assert external._parse_procargs2(struct.pack("=i", 3) + b"/bin/x\x00\x00x\x00") == ("/bin/x", ["x"])
    # _fmt_etime round-trips with etime_secs
    assert external._fmt_etime(-5) == "00:00:00"
    assert external._fmt_etime(3723) == "01:02:03" and external.etime_secs(external._fmt_etime(3723)) == 3723
    assert external._fmt_etime(172805) == "2-00:00:05" and external.etime_secs(external._fmt_etime(172805)) == 172805


def _make_fake_mac_env(
    monkeypatch,
    proc_specs,
    cwd_specs=None,
    argmax=65536,
    fail_all_pidinfo=False,
    truncate_pids=False,
    retry_list=False,
):
    import ctypes
    import errno
    import struct
    from _gl import proc as gl_proc

    class FakeBsdInfo(ctypes.Structure):
        _fields_ = [
            ("pbi_flags", ctypes.c_uint32),
            ("pbi_status", ctypes.c_uint32),
            ("pbi_xstatus", ctypes.c_uint32),
            ("pbi_pid", ctypes.c_uint32),
            ("pbi_ppid", ctypes.c_uint32),
            ("pbi_uid", ctypes.c_uint32),
            ("pbi_gid", ctypes.c_uint32),
            ("pbi_ruid", ctypes.c_uint32),
            ("pbi_rgid", ctypes.c_uint32),
            ("pbi_svuid", ctypes.c_uint32),
            ("pbi_svgid", ctypes.c_uint32),
            ("rfu_1", ctypes.c_uint32),
            ("pbi_comm", ctypes.c_char * 16),
            ("pbi_name", ctypes.c_char * 32),
            ("pbi_nfiles", ctypes.c_uint32),
            ("pbi_pgid", ctypes.c_uint32),
            ("pbi_pjobc", ctypes.c_uint32),
            ("e_tdev", ctypes.c_uint32),
            ("e_tpgid", ctypes.c_uint32),
            ("pbi_nice", ctypes.c_int32),
            ("pbi_start_tvsec", ctypes.c_uint64),
            ("pbi_start_tvusec", ctypes.c_uint64),
        ]

    cwd_specs = cwd_specs or {}
    pids = list(proc_specs)

    def _pack_args(exec_path, argv):
        return struct.pack("=i", len(argv)) + exec_path.encode() + b"\x00\x00" + b"".join(a.encode() + b"\x00" for a in argv)

    class _Fn:
        def __init__(self, fn):
            self._fn = fn
            self.argtypes = None
            self.restype = None

        def __call__(self, *a, **kw):
            return self._fn(*a, **kw)

    class FakeLib:
        def __init__(self):
            self._list_calls = 0
            self.proc_listallpids = _Fn(self._proc_listallpids)
            self.proc_pidinfo = _Fn(self._proc_pidinfo)
            self.sysctl = _Fn(self._sysctl)

        def _proc_listallpids(self, arr, nbytes):
            if arr is None:
                return len(pids)
            self._list_calls += 1
            cap = nbytes // ctypes.sizeof(ctypes.c_int)
            if truncate_pids or (retry_list and self._list_calls == 1):
                return cap
            for idx, pid in enumerate(pids):
                arr[idx] = pid
            return len(pids)

        def _proc_pidinfo(self, pid, flavor, arg, buf_ptr, size):
            if flavor == external._PROC_PIDVNODEPATHINFO:
                if pid not in cwd_specs:
                    return 0
                raw_path = cwd_specs[pid]
                ctypes.memset(buf_ptr, 0, size)
                if raw_path:
                    ctypes.memmove(ctypes.addressof(buf_ptr) + external._VNODE_CWD_OFF, raw_path, len(raw_path))
                return external._VNODE_PATH_SIZE
            if flavor == external._PROC_PIDT_SHORTBSDINFO:
                spec = proc_specs.get(pid)
                if fail_all_pidinfo or not spec:
                    ctypes.set_errno(errno.EPERM if fail_all_pidinfo else errno.ESRCH)
                    return 0
                if spec.get("short_err"):
                    ctypes.set_errno(spec["short_err"])
                    return 0
                short = buf_ptr._obj
                short.pbsi_pid = pid
                short.pbsi_ppid = spec["ppid"]
                short.pbsi_uid = spec["uid"]
                short.pbsi_ruid = spec.get("ruid", spec["uid"])
                short.pbsi_svuid = spec.get("svuid", spec["uid"])
                short.pbsi_status = spec.get("status", 2)
                short.pbsi_comm = spec.get("name", "proc").encode()[:15]
                return size
            if fail_all_pidinfo or pid not in proc_specs:
                ctypes.set_errno(errno.EPERM if fail_all_pidinfo else errno.ESRCH)
                return 0
            spec = proc_specs[pid]
            if spec.get("pidinfo_err"):
                ctypes.set_errno(spec["pidinfo_err"])
                return 0
            info = buf_ptr._obj
            info.pbi_pid = pid
            info.pbi_ppid = spec["ppid"]
            info.pbi_uid = spec["uid"]
            info.pbi_ruid = spec.get("ruid", spec["uid"])
            info.pbi_svuid = spec.get("svuid", spec["uid"])
            info.pbi_status = spec.get("status", 2)
            info.pbi_comm = spec.get("name", "proc").encode()[:15]
            info.pbi_name = spec.get("name", "proc").encode()[:31]
            info.e_tdev = spec.get("tdev", external._NODEV)
            info.pbi_start_tvsec = spec.get("start", 1000)
            return size

        def _sysctl(self, mib, namelen, oldp, oldlenp, newp, newlen):
            if namelen == 2 and mib[1] == external._KERN_ARGMAX:
                oldp._obj.value = argmax
                return 0
            pid = mib[2]
            spec = proc_specs.get(pid)
            if not spec:
                ctypes.set_errno(errno.ESRCH)
                return -1
            if spec.get("sysctl_err"):
                if spec["sysctl_err"] == errno.ENOMEM and oldlenp._obj.value >= external._MAX_ARG_BUF:
                    pass  # succeeds on retry with larger buffer
                else:
                    ctypes.set_errno(spec["sysctl_err"])
                    return -1
            payload = spec.get("raw")
            if payload is None:
                payload = _pack_args(spec.get("exec", "/bin/sh"), spec.get("argv", ["/bin/sh"]))
            ctypes.memmove(oldp, payload, len(payload))
            oldlenp._obj.value = len(payload)
            return 0

    fake_lib = FakeLib()
    monkeypatch.setattr(external.sys, "platform", "darwin")
    monkeypatch.setattr(external, "_MAC_NATIVE", None)
    monkeypatch.setattr(gl_proc, "_init_darwin_proc", lambda: (fake_lib, FakeBsdInfo))
    monkeypatch.setattr(external.ctypes, "CDLL", lambda *_a, **_kw: fake_lib)
    monkeypatch.setattr(external, "_tty_names", lambda: {42: "/dev/ttys001"})
    return fake_lib


def test_mac_native_proc_snapshot_app_filtering_and_fallbacks(monkeypatch):
    """_read_mac_native preserves .app bundle paths, retries ENOMEM, skips ESRCH, and falls back to ps on failure."""
    import errno

    me_pid, uid = os.getpid(), os.getuid()
    p = me_pid + 10000
    p_app, p_cli, p_zomb, p_suid, p_other, p_exec, p_gone, p_eperm = (p + i for i in range(1, 9))
    specs = {
        me_pid: {"ppid": 1, "uid": uid, "exec": "/usr/bin/python3", "argv": ["python3", "dash.py"], "tdev": 42},
        p_app: {"ppid": 1, "uid": uid, "exec": "/Applications/Claude.app/Contents/MacOS/Claude", "argv": ["Claude"], "name": "Claude"},
        p_cli: {"ppid": 1, "uid": uid, "exec": "/usr/local/bin/claude", "argv": ["/usr/local/bin/claude", "--resume"], "sysctl_err": errno.ENOMEM},
        p_zomb: {"ppid": 1, "uid": uid, "name": "Claude", "status": external._SZOMB},
        p_suid: {"ppid": 1, "uid": uid, "ruid": uid + 1, "name": "Codex"},
        p_other: {"ppid": 1, "uid": uid + 1, "name": "Claude"},
        p_exec: {"ppid": 1, "uid": uid, "exec": "/opt/bin/codex", "argv": []},
        p_gone: {"ppid": 1, "uid": uid, "sysctl_err": errno.ESRCH},
    }
    _make_fake_mac_env(monkeypatch, specs, retry_list=True)
    monkeypatch.setattr(external, "_alive", lambda pid: pid != p_gone)
    res = external._read_mac_native()
    assert res is not None
    procs, kids, pairs = res
    assert me_pid in procs and procs[me_pid]["tty"] == "/dev/ttys001"
    # Desktop Claude.app with overridden argv[0]="Claude" keeps exec_path so APP_RE filters it out
    assert external.agent_of(procs[p_app]["argv"]) is None
    # ENOMEM retried with 1 MiB buffer and succeeded
    assert external.agent_of(procs[p_cli]["argv"]) == "claude"
    # Zombie & setuid & other-user processes are parenthesized and never false-match agent_of
    assert procs[p_zomb]["argv"] == ["(Claude)"] and external.agent_of(procs[p_zomb]["argv"]) is None
    assert procs[p_suid]["argv"] == ["(Codex)"] and external.agent_of(procs[p_suid]["argv"]) is None
    assert procs[p_other]["other"] is True and procs[p_other]["argv"] == ["(Claude)"]
    # argc == 0 still falls back to exec_path
    assert procs[p_exec]["argv"] == ["/opt/bin/codex"] and external.agent_of(procs[p_exec]["argv"]) == "codex"
    # Vanished PID skipped
    assert p_gone not in procs
    assert (p_cli, 1) in pairs and any(pid == p_cli for pid, _, _ in kids[1])

    # EPERM on a live own-UID process must NOT silently degrade to pbi_name: returns None to fall back to ps
    specs_eperm = {
        me_pid: {"ppid": 1, "uid": uid, "exec": "/usr/bin/python3", "argv": ["python3"]},
        p_eperm: {"ppid": 1, "uid": uid, "name": "node", "sysctl_err": errno.EPERM},
    }
    _make_fake_mac_env(monkeypatch, specs_eperm)
    monkeypatch.setattr(external, "_alive", lambda _p: True)
    assert external._read_mac_native() is None

    # All proc_pidinfo failing -> returns None (not empty snapshot), so strict agents() fails closed when ps also fails
    _make_fake_mac_env(monkeypatch, specs_eperm, fail_all_pidinfo=True)
    assert external._read_mac_native() is None
    external.clear_ps_cache()
    monkeypatch.setattr(external.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(external, "_ps", lambda _f: (_ for _ in ()).throw(OSError("ps failed")))
    saved_cache = dict(external._CACHE)
    try:
        with pytest.raises(external.Unknown):
            external.agents(fresh=True, strict=True)
    finally:
        external._CACHE.update(saved_cache)
        external.clear_ps_cache()

    # Truncated proc_listallpids retry -> returns [] and falls back to ps
    _make_fake_mac_env(monkeypatch, specs_eperm, truncate_pids=True)
    assert external._read_mac_native() is None


def test_mac_native_pidinfo_partial_failure_strict_and_other_uid(monkeypatch):
    """Live own-UID PROC_PIDTBSDINFO failure falls back to ps/Unknown; other-UID EPERM uses SHORTBSDINFO."""
    import errno

    me_pid, uid = os.getpid(), os.getuid()
    p_codex = me_pid + 20001
    p_root = 1 if me_pid != 1 else me_pid + 20002
    p_gone = me_pid + 20003
    other_uid = 0 if uid != 0 else 65534

    # 1) Root/other-UID process returning EPERM on PROC_PIDTBSDINFO succeeds via SHORTBSDINFO without ps fallback,
    #    and vanished PID returning ESRCH is skipped cleanly.
    specs_other = {
        me_pid: {"ppid": p_root, "uid": uid, "exec": "/usr/bin/python3", "argv": ["python3"]},
        p_root: {"ppid": 0, "uid": other_uid, "name": "launchd", "pidinfo_err": errno.EPERM},
        p_gone: {"ppid": p_root, "uid": uid, "pidinfo_err": errno.ESRCH},
    }
    _make_fake_mac_env(monkeypatch, specs_other)
    monkeypatch.setattr(external, "_alive", lambda pid: pid != p_gone)
    res = external._read_mac_native()
    assert res is not None
    procs, kids, pairs = res
    assert p_root in procs and procs[p_root]["other"] is True and procs[p_root]["argv"] == ["(launchd)"]
    assert (p_root, 0) in pairs and p_gone not in procs and any(pid == p_root for pid, _, _ in kids[0])

    # 2) Live own-UID Codex PID fails PROC_PIDTBSDINFO with EPERM (both with SHORTBSDINFO failing and succeeding)
    #    -> native returns None so strict agents() falls back to ps or raises Unknown, never returning [].
    for short_err in (errno.EPERM, None):
        specs_partial = {
            me_pid: {"ppid": 1, "uid": uid, "exec": "/usr/bin/python3", "argv": ["python3"]},
            p_codex: {"ppid": 1, "uid": uid, "name": "codex", "pidinfo_err": errno.EPERM, "short_err": short_err},
        }
        _make_fake_mac_env(monkeypatch, specs_partial)
        monkeypatch.setattr(external, "_alive", lambda _p: True)
        assert external._read_mac_native() is None

        external.clear_ps_cache()
        monkeypatch.setattr(external.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(external, "_ps", lambda _f: (_ for _ in ()).throw(OSError("ps unavailable")))
        monkeypatch.setattr(external, "_tmux_roots", dict)
        saved_cache = dict(external._CACHE)
        try:
            with pytest.raises(external.Unknown):
                external.agents(fresh=True, strict=True)
        finally:
            external._CACHE.update(saved_cache)
            external.clear_ps_cache()

        # When ps fallback succeeds, strict agents() finds the live Codex PID
        def fake_ps(fields, _codex=p_codex, _me=me_pid, _uid=uid):
            if fields == "pid=,args=":
                return [f"{_me} python3", f"{_codex} /usr/local/bin/codex --resume"]
            return [f"{_me} 1 00:05 {_uid} ?? python3", f"{_codex} 1 00:10 {_uid} ?? /usr/local/bin/codex"]

        monkeypatch.setattr(external, "_ps", fake_ps)
        monkeypatch.setattr(external, "_cwds_mac", lambda pids, _codex=p_codex: {_codex: "/srv/wt"} if _codex in pids else {})
        saved_cache = dict(external._CACHE)
        try:
            found = external.agents(fresh=True, strict=True)
            assert len(found) == 1 and found[0]["pid"] == p_codex and found[0]["agent"] == "codex"
        finally:
            external._CACHE.update(saved_cache)
            external.clear_ps_cache()


def test_cwds_mac_native_empty_path_and_partial_lsof_fallback(monkeypatch):
    """_cwds_mac_native ignores empty/non-absolute vip_path so _cwds_mac falls back to lsof for live missing PIDs."""
    me_pid, uid = os.getpid(), os.getuid()
    specs = {me_pid: {"ppid": 1, "uid": uid}}
    cwds = {
        10: b"/srv/work/a\x00",
        11: b"\x00",           # empty vip_path (e.g. vnode evicted) -> must NOT count as valid
        12: b"relative/path\x00",  # non-absolute -> must NOT count as valid
        # 13: missing from native (alive -> falls back to lsof)
        # 14: missing from native (dead -> skipped)
    }
    _make_fake_mac_env(monkeypatch, specs, cwd_specs=cwds)
    monkeypatch.setattr(external, "_alive", lambda pid: pid != 14)
    lsof_calls: list[list[int]] = []

    def fake_lsof(missing):
        lsof_calls.append(list(missing))
        return {11: "/srv/work/b", 12: "/srv/work/c", 13: "/srv/work/d"}

    monkeypatch.setattr(external, "_cwds_mac_lsof", fake_lsof)
    got = external._cwds_mac([10, 11, 12, 13, 14])
    assert got == {10: "/srv/work/a", 11: "/srv/work/b", 12: "/srv/work/c", 13: "/srv/work/d"}
    assert lsof_calls == [[11, 12, 13]]

    # If lsof also omits an empty-vip_path live agent, scan() fails closed instead of silently dropping it
    monkeypatch.setattr(external.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(external, "_cwds_mac_lsof", lambda _m: {})
    with pytest.raises(OSError, match="no cwd for 1 live agent"):
        external.scan(procs={11: {"ppid": 1, "argv": ["claude"], "start": 1}}, roots={})


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS libproc + sysctl")
def test_mac_native_proc_and_cwd_zero_subprocesses(monkeypatch):
    monkeypatch.setattr(external.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("unexpected subprocess")))
    res = external._read_mac_native()
    assert res is not None
    procs, kids, pairs = res
    me = os.getpid()
    assert me in procs and procs[me]["ppid"] == os.getppid() and procs[me]["other"] is False
    assert (me, os.getppid()) in pairs
    assert any(pid == me for pid, _, _ in kids.get(os.getppid(), []))
    if os.getuid() != 0:
        assert 1 in procs and procs[1]["other"] is True
    cwds = external._cwds_mac([me])
    assert cwds == {me: os.path.realpath(os.getcwd())}
