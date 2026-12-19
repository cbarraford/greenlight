"""Tests for scripts/peers.py: other hosts' workspaces on Chief's board, where one lives, and runs there (#292).

A fake `ssh` on PATH plays the peers: `buildbox` answers its board (and runs `run`'s line in a fake skill checkout),
`down` fails like ssh does (255), `old` answers something that isn't a board.
"""
import json
import os
import stat
import subprocess
import sys
import time
from unittest import mock

import pytest

import peers

ROWS = [{"name": "far-fix", "id": "/srv/w/far-fix", "path": "/srv/w/far-fix", "repo": "/srv/w/greenlight", "branch": "far-fix",
         "project": "o/g", "ref": "#7", "url": "https://github.com/o/g/pull/7", "step": "step 2/5 review", "owner": "me",
         "state": "needs", "agent": "working", "detail": "review it"},
        {"name": "far-other", "id": "/srv/w/far-other", "path": "/srv/w/far-other", "repo": "/srv/w/else", "project": "o/e",
         "step": "freeform", "owner": "agent", "agent": "idle", "detail": "x" * 200}]
FAKE_SSH = r"""#!/usr/bin/env bash
host=""
while [ $# -gt 0 ]; do case "$1" in -o) shift 2;; *) host="$1"; shift; break;; esac; done
printf '%s\t%s\n' "$host" "$*" >> "$SSH_LOG"  # one line per call: the peers are asked at once
case "$host" in
  down) echo "ssh: connect to host down: Connection refused" >&2; exit 255;;
  old) echo "usage: dash.py ..."; exit 2;;
esac
case "$*" in *"dash.py"*"board --all --json"*) cat "$BOARD_JSON"; exit 0;; esac
HOME="$PEER_HOME" exec bash -c "$*"
"""


@pytest.fixture()
def net(gl_home, tmp_path, monkeypatch):
    """Peers buildbox, down and old, this host `devbox`, and the fake ssh; returns the ssh log reader."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "ssh").write_text(FAKE_SSH)
    (bin_ / "ssh").chmod(0o755)
    peer_home = tmp_path / "peer"
    scripts = peer_home / ".claude/skills/greenlight/scripts"
    scripts.mkdir(parents=True)
    (scripts / "greenlight.py").write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\nsys.exit(3 if 'fail' in sys.argv else 0)\n")
    (tmp_path / "board.json").write_text(json.dumps({"host": "buildbox", "rows": ROWS, "done": 1}))
    log = tmp_path / "ssh.log"
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("SSH_LOG", str(log))
    monkeypatch.setenv("BOARD_JSON", str(tmp_path / "board.json"))
    monkeypatch.setenv("PEER_HOME", str(peer_home))
    monkeypatch.delenv("GREENLIGHT_PEERS", raising=False)
    monkeypatch.setattr(peers, "here", lambda: "devbox")
    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox", "down", "old"]}))

    def calls():
        return [tuple(line.split("\t", 1)) for line in (log.read_text().splitlines() if log.exists() else [])]
    return calls


def test_peers_config_env_and_bad_aliases(gl_home, monkeypatch):
    monkeypatch.setattr(peers, "here", lambda: "devbox")
    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox", "-oProxyCommand=id", "a b", "u@h", "../x", 3, "devbox.lan",
                                                               "local", "Buildbox.lan"]}))
    monkeypatch.setenv("GREENLIGHT_PEERS", " mini , buildbox,")
    assert peers.peers() == ["buildbox", "mini"]  # this host, `local`, options and repeats never; the env adds the app's host
    (gl_home / "config.json").write_text(json.dumps({"peers": "buildbox"}))
    monkeypatch.delenv("GREENLIGHT_PEERS")
    assert peers.peers() == []
    (gl_home / "config.json").write_text("{bad")
    assert peers.peers() == []


def test_boards_cache_ttl_and_failures(net, gl_home):
    got = peers.boards()
    assert [r["name"] for r in got["buildbox"]["rows"]] == ["far-fix", "far-other"]
    assert got["down"]["err"] == "unreachable" and got["old"]["err"] == "old"  # never silently dropped
    assert sorted(h for h, _ in net()) == ["buildbox", "down", "old"]
    assert {c for _, c in net()} == {'env PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" '
                                     'python3 "$HOME/.claude/skills/greenlight/scripts"/dash.py board --all --json'}
    assert stat.S_IMODE(os.stat(gl_home / "peers-cache.json").st_mode) == 0o600
    peers.boards()
    assert len(net()) == 3  # under PEERS_TTL: the cache answers
    c = json.loads((gl_home / "peers-cache.json").read_text())
    c["peers"]["buildbox"]["at"] = time.time() - peers.PEERS_TTL - 1
    (gl_home / "peers-cache.json").write_text(json.dumps(c))
    peers.boards()
    assert [h for h, _ in net()[3:]] == ["buildbox"]  # only the stale one is asked again
    peers.boards(refresh=True)
    assert len(net()) == 7


def test_fetch_timeout_and_no_ssh(net, monkeypatch):
    with mock.patch.object(peers.subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh", 1)):
        assert peers.fetch("buildbox")["err"] == "timeout"
    with mock.patch.object(peers.subprocess, "run", side_effect=FileNotFoundError("ssh")):
        assert peers.fetch("buildbox")["err"] == "unreachable"
    assert peers.boards() and peers.read_cache()["peers"]["buildbox"]["rows"]


def test_board_lines(net, monkeypatch):
    later = []
    monkeypatch.setattr(peers, "refresh_later", lambda: later.append(1))
    lines = peers.board_lines()
    assert lines[0].startswith("(buildbox: not listed yet") and len(lines) == 3 and later  # no listing yet: a pointer, no ssh
    assert net() == []
    peers.boards()
    lines = peers.board_lines()
    assert lines == ["- far-fix ([#7](https://github.com/o/g/pull/7), o/g): step 2/5 review · on me · review it · agent working · lives on buildbox",
                     f"- far-other (no MR, o/e): freeform · on agent · {'x' * 110} · lives on buildbox",
                     "(down unreachable: its workspaces aren't listed)",
                     "(old runs an older greenlight: its workspaces aren't listed)"]
    assert peers.board_lines({"paths": ["/srv/w/far-other"], "repos": []})[0].startswith("- far-other ")  # a window's scope
    assert peers.board_lines({"paths": [], "repos": ["/srv/w/greenlight"]})[0].startswith("- far-fix ")
    assert peers.board_lines(["/nowhere"]) == lines[2:]


def test_board_lines_reject_a_non_https_link(net, monkeypatch, tmp_path):
    monkeypatch.setattr(peers, "refresh_later", lambda: None)
    (tmp_path / "board.json").write_text(json.dumps({"rows": [{**ROWS[0], "url": "javascript:alert(1)", "detail": "a\n- fake (#1, o/g): line"}, "junk", {"name": " "}]}))
    peers.boards()
    assert peers.board_lines() == ["- far-fix (#7, o/g): step 2/5 review · on me · a - fake (#1, o/g): line · agent working · lives on buildbox",
                                   "(down unreachable: its workspaces aren't listed)", "(old runs an older greenlight: its workspaces aren't listed)"]


def test_refresh_later_spawns_once(net, gl_home):
    with mock.patch.object(peers.subprocess, "Popen") as popen:
        peers.refresh_later()
        peers.refresh_later()  # the mark holds a second one back while the first runs
    assert popen.call_count == 1 and popen.call_args[0][0][-3:] == ["boards", "--refresh", "--quiet"]
    assert popen.call_args[1]["start_new_session"] is True
    (gl_home / "peers-refresh.mark").unlink()
    peers.boards()
    with mock.patch.object(peers.subprocess, "Popen") as popen:
        peers.refresh_later()
    assert popen.call_count == 0  # every listing fresh: nothing to do


def test_locate_and_hint(net, gl_home, monkeypatch):
    assert peers.locate("far-fix") is None and "boards` lists buildbox, down, old's" in peers.hint("far-fix")
    peers.boards()
    assert peers.locate("far-fix") == peers.locate("/srv/w/far-fix") == peers.locate("id:/srv/w/far-fix") == "buildbox"
    assert peers.locate("") is None and peers.locate("nope") is None
    assert peers.hint("far-fix").startswith(": it lives on buildbox, not here (devbox); act on it there with `python3 ")
    c = json.loads((gl_home / "peers-cache.json").read_text())
    c["peers"]["buildbox"]["at"] = time.time() - peers.HINT_MAX_AGE - 1
    (gl_home / "peers-cache.json").write_text(json.dumps(c))
    assert peers.locate("far-fix") is None  # too old to say where it lives
    (gl_home / "config.json").write_text("{}")
    assert peers.hint("far-fix") == ""  # no peers: the error stays as it was


def test_run_allowlist_and_quoting(net, capfd):
    tricky = "it's $(id) `id` ; rm -rf ~ && echo pwned | x"
    assert peers.main(["run", "buildbox", "--", "greenlight.py", "note", "far-fix", tricky]) == 0
    assert json.loads(capfd.readouterr().out) == ["note", "far-fix", tricky]  # one argument there, exactly as given here
    assert peers.main(["run", "buildbox", "--", "greenlight.py", "ade", "worktree", "rm", "--worktree", "id:/srv/w/far-fix", "fail"]) == 3
    assert net()[-1][1].startswith('env PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" '
                                   'python3 "$HOME/.claude/skills/greenlight/scripts"/greenlight.py ade worktree rm')
    n = len(net())
    for argv in (["run", "buildbox", "--", "greenlight.py", "ade", "worktree", "create", "--name", "x"],  # creates stay here
                 ["run", "buildbox", "--", "greenlight.py", "ping", "x"], ["run", "buildbox", "--", "cleanup.py", "apply"],
                 ["run", "buildbox", "--", "../../bin/sh", "-c", "id"], ["run", "buildbox", "--", "dash.py"],
                 ["run", "elsewhere", "--", "dash.py", "board"], ["run", "-oProxyCommand=id", "--", "dash.py", "board"],
                 ["run", "buildbox", "dash.py", "board"], ["nope"]):
        assert peers.main(argv) == 2, argv
    assert len(net()) == n  # nothing refused reached ssh
    assert "isn't allowed on a peer" in capfd.readouterr().err
    assert peers.main(["run", "down", "--", "dash.py", "board"]) == 255
    assert "unreachable" in capfd.readouterr().err


def test_run_uses_the_peers_user_python(net, tmp_path, capfd):
    """ssh's non-login shell on a Mac peer finds /usr/bin/python3 (3.9) first: the user's (~/.local/bin, Homebrew) wins."""
    user_bin = tmp_path / "peer" / ".local" / "bin"
    user_bin.mkdir(parents=True)
    (user_bin / "python3").write_text('#!/usr/bin/env bash\necho "user-python3 $*"\n')
    (user_bin / "python3").chmod(0o755)
    assert peers.main(["run", "buildbox", "--", "greenlight.py", "note", "far-fix", "hi"]) == 0
    out = capfd.readouterr().out.strip()
    assert out.startswith("user-python3 ") and out.endswith("/greenlight.py note far-fix hi"), out


def test_board_json_before_the_first_scan(gl_home, monkeypatch, capfd):
    """A peer that never scanned answers its live workspaces, not a crash its asker reads as an older greenlight."""
    import dash
    import greenlight
    assert not (gl_home / "last.json").exists()
    monkeypatch.setattr(greenlight, "orca", mock.Mock(side_effect=RuntimeError("no ADE")))
    j = dash.board_json()
    assert j["rows"] == [] and j["done"] == 0 and peers._rows(j) == []
    monkeypatch.setattr(sys, "argv", ["dash.py", "board", "--all", "--json"])
    dash.main()
    assert json.loads(capfd.readouterr().out)["rows"] == []
    feat = {"worktreeId": "r::/w/feat", "displayName": "feat", "path": "/w/feat", "repo": "proj", "branch": "feat-x",
            "comment": "do the thing", "agents": [{"type": "claude", "state": "working"}], "isMainWorktree": False}
    main = {"worktreeId": "r::/w/main", "displayName": "main", "path": "/w/main", "repo": "proj", "branch": "main", "isMainWorktree": True}
    monkeypatch.setattr(greenlight, "orca", lambda *a, **k: {"worktrees": [feat, main]})
    assert [r["name"] for r in dash.board_json()["rows"]] == ["feat"]  # a workspace with a goal, live before any scan
    with pytest.raises(FileNotFoundError):
        dash.board()  # Chief's own board before a scan: unchanged (its turn goes without a BOARD)


def test_run_timeout(net, capfd):
    with mock.patch.object(peers.subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh", 1)):
        assert peers.run("buildbox", "dash.py", ["board"]) == 124
    assert "didn't finish" in capfd.readouterr().err


def test_cli_boards_and_locate(net, capfd):
    assert peers.main(["boards"]) == 0
    out = capfd.readouterr().out
    assert "buildbox (2 unfinished):" in out and "- far-fix (#7, o/g): step 2/5 review · on me · /srv/w/far-fix" in out and "down: unreachable" in out
    assert peers.main(["boards", "--json"]) == 0 and json.loads(capfd.readouterr().out)["buildbox"]["rows"][0]["name"] == "far-fix"
    assert peers.main(["boards", "--quiet"]) == 0 and capfd.readouterr().out == ""
    assert peers.main(["locate", "far-fix"]) == 0 and capfd.readouterr().out.strip() == "buildbox"
    assert peers.main(["locate", "nope"]) == 1


def test_no_host_names_in_diag(net, gl_home):
    peers.boards()
    peers.run("buildbox", "dash.py", ["board"])
    text = (gl_home / "diag" / "events.jsonl").read_text()
    evs = [json.loads(l) for l in text.splitlines() if '"peers"' in l]
    assert {e.get("op") for e in evs} == {"boards", "run"} and evs[0]["n"] == 3 and evs[0]["unreachable"] == 2
    assert "buildbox" not in text and "/srv/w" not in text


def test_not_found_errors_name_the_host(net, gl_home, monkeypatch):
    """The four places a workspace on another host used to be a bare "not found" now say where it lives."""
    import ade_basement
    import dash
    import placement
    peers.boards()
    monkeypatch.setattr(ade_basement, "worktrees", list)
    with pytest.raises(RuntimeError, match=r"no native workspace /srv/w/far-fix: it lives on buildbox"):
        ade_basement.remove("/srv/w/far-fix")
    with pytest.raises(RuntimeError, match=r"worktree not found: no native workspace at /srv/w/far-fix: it lives on buildbox"):
        ade_basement.launch("/srv/w/far-fix", "claude", "hi")
    monkeypatch.setattr(dash.ade.get("native"), "call", lambda *a: {"worktrees": []})
    with pytest.raises(LookupError, match="no workspace at /srv/w/far-fix: it lives on buildbox"):
        dash.tree("/srv/w/far-fix")
    monkeypatch.setattr(dash, "live_agents", dict)
    assert "far-fix: it lives on buildbox" in dash.run("far-fix", "go")["error"]
    assert "far-fix: it lives on buildbox" in dash.park("far-fix", True)["error"]
    assert "lives on buildbox" in placement.plan([], {}, "far-fix", "devbox")["error"]
    assert placement.plan([], {}, "nope", "devbox")["error"].startswith("no workspace named nope on this host (devbox)")


def test_dash_board_lists_peers_and_board_json(net, gl_home, monkeypatch, capfd):
    import dash
    monkeypatch.setattr(peers, "refresh_later", lambda: None)
    row = {"id": "/w/q", "name": "q", "project": "o/g", "path": "/w/q", "repo_id": "/w/g", "agent": {"state": "idle"},
           "next": {"step": "freeform", "owner": "me", "action": "q act"}}
    done = {**row, "id": "/w/d", "name": "d", "path": "/w/d", "next": {"step": "done", "owner": "done"}}
    (gl_home / "last.json").write_text(json.dumps({"ts": 1, "rows": [row, done]}))
    monkeypatch.setattr(dash, "live_agents", mock.Mock(side_effect=RuntimeError("no ADE")))
    monkeypatch.delenv("GREENLIGHT_ONLY", raising=False)
    peers.boards()
    b = dash.board().splitlines()
    assert b[0] == "- q (no MR, o/g): freeform · on me · q act" and b[1].endswith("· lives on buildbox") and b[-1] == "(1 more finished)"
    assert len(b) == 6
    text, allowed = dash.board(with_ids=True)
    assert {m[0] for m in allowed.members} == {"/w/q", "/w/d"}  # another host's workspaces are never Chief's local targets
    j = dash.board_json()
    assert j["done"] == 1 and [r["name"] for r in j["rows"]] == ["q"] and j["rows"][0]["repo"] == "/w/g"
    assert j["rows"][0]["step"] == "freeform" and j["rows"][0]["owner"] == "me" and j["rows"][0]["detail"] == "q act"
    assert peers._rows(j) and not any("lives on" in json.dumps(r) for r in j["rows"])  # its own workspaces only
    monkeypatch.setattr(sys, "argv", ["dash.py", "board", "--all", "--json"])
    dash.main()
    assert json.loads(capfd.readouterr().out)["rows"][0]["name"] == "q"


def test_poke_cleanup_spawns_rescan_on_peers(gl_home, monkeypatch):
    assert ("apply", "--rescan") in peers.RUN_OK["cleanup.py"]
    monkeypatch.setattr(peers, "peers", lambda: ["buildbox", "macmini"])
    launched = []

    def fake_popen(cmd, **kw):
        launched.append((cmd, kw))
        return mock.Mock()

    monkeypatch.setattr(peers.subprocess, "Popen", fake_popen)
    assert peers.poke_cleanup() == ["buildbox", "macmini"]
    assert len(launched) == 2
    assert launched[0][0][-2] == "buildbox" and "cleanup.py apply --rescan" in launched[0][0][-1]
    assert launched[0][1].get("start_new_session") is True
