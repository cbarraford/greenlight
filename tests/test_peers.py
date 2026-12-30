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
    hosts = ["192.0.2.10", "192.0.2.20", "build.a.example", "build.b.example"]  # alike up to the first dot, and four hosts
    (gl_home / "config.json").write_text(json.dumps({"peers": [*hosts, "BUILD.a.example"]}))
    assert peers.peers() == hosts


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


def test_what_a_peers_bashrc_prints_is_not_its_board(net, tmp_path):
    board = tmp_path / "board.json"
    board.write_text('Welcome back\n{"motd": 1}\n' + board.read_text() + "\n")
    got = peers.fetch("buildbox")
    assert "err" not in got and [r["name"] for r in got["rows"]] == ["far-fix", "far-other"]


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


URL = ROWS[0]["url"]


def _far(tmp_path, rows, sees=()):
    (tmp_path / "board.json").write_text(json.dumps({"rows": rows, "peers": list(sees)}))
    return peers.driver


def test_driver_yields_to_the_host_that_drives_the_pr(net, gl_home, tmp_path):
    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    theirs = [{**ROWS[0], "full_send": 200}, {**ROWS[1], "full_send": ""}]
    driver = _far(tmp_path, theirs)
    assert driver(URL, 100, refresh=True) == ("buildbox", "drives")  # it can't see this host, so it never yields: this one does
    assert driver(URL + "0", 100) is None and driver(None, 100) is None and driver("", 100) is None
    _far(tmp_path, theirs, sees=["devbox.lan"])
    assert driver(URL, 100, refresh=True) is None  # they see each other: the earlier handoff keeps it
    assert driver(URL, 300) == ("buildbox", "drives")
    assert driver(URL) == ("buildbox", "drives")  # this host is only about to take it
    assert driver(URL, 200) == ("buildbox", "drives")  # a tie goes by name, the same way on both hosts
    _far(tmp_path, [{**r, "full_send": ""} for r in ROWS])
    assert driver(URL, 100, refresh=True) is None
    # Multiple Full send rows for the same URL on one peer: the earliest `since` wins even if listed second
    _far(tmp_path, [{**ROWS[0], "full_send": 300}, {**ROWS[0], "name": "far-dup", "full_send": 50}], sees=["devbox.lan"])
    assert driver(URL, 100, refresh=True) == ("buildbox", "drives")
    # Non-ASCII Unicode digit fails closed instead of crashing int()
    _far(tmp_path, [{**ROWS[0], "full_send": "\u00b2"}], sees=["devbox.lan"])
    assert driver(URL, 100, refresh=True) == ("buildbox", "drives")


def test_peer_hold_missing_since_matches_board_fallback(net, gl_home, tmp_path):
    import fullsend
    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    wt = tmp_path / "wt-7"
    wt.mkdir()
    row = {"id": "w1", "name": "ws-7", "card": "ws-7", "path": str(wt), "branch": "b7", "mr": {"web_url": URL}}
    fullsend.set_member(row["path"], row["name"], row["card"], True, wid=row["id"], branch="b7")
    # Corrupt local `since` to 0: peer_hold must fall back to 1 (matching board_json), so buildbox < devbox wins the tie
    data = json.loads((gl_home / "fullsend.json").read_text())
    next(iter(data["members"].values()))["since"] = 0
    (gl_home / "fullsend.json").write_text(json.dumps(data))
    _far(tmp_path, [{**ROWS[0], "full_send": 1}], sees=["devbox.lan"])
    assert "buildbox already drives this PR" in fullsend.peer_hold(row, refresh=True)


def test_driver_waits_on_a_peer_that_cannot_say(net, gl_home, tmp_path):
    for down, why in (("down", "unreachable"), ("old", "old")):
        (gl_home / "config.json").write_text(json.dumps({"peers": [down]}))
        assert peers.driver(URL, 100, refresh=True) == (down, why)
    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    assert _far(tmp_path, ROWS)(URL, 100, refresh=True) == ("buildbox", "old")  # a greenlight from before the field
    (gl_home / "config.json").write_text(json.dumps({"peers": ["down", "buildbox"]}))
    assert _far(tmp_path, [{**ROWS[0], "full_send": 5}])(URL, 100, refresh=True) == ("buildbox", "drives")
    (gl_home / "config.json").write_text("{}")
    assert peers.driver(URL, 100) is None  # no peers: nothing to ask


def test_driver_handles_reciprocal_ssh_aliases_and_malformed_timestamps(net, gl_home, tmp_path):
    """Reciprocal SSH aliases != hostnames resolve via peer_hosts/host, and malformed timestamps fail closed."""
    import dash
    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    theirs = [{**ROWS[0], "full_send": 200}]
    # Peer's real hostname is "alpha-host", and it lists us under alias "laptop" while publishing our hostname in peer_hosts
    (tmp_path / "board.json").write_text(json.dumps({
        "host": "alpha-host", "peers": ["laptop"], "peer_hosts": ["devbox"], "rows": theirs,
    }))
    assert peers.driver(URL, 100, refresh=True) is None  # devbox took it earlier and sees_us resolved via peer_hosts
    assert peers.driver(URL, 200) == ("buildbox", "drives")  # tie broken deterministically by real host: alpha-host < devbox
    assert peers.peer_hosts() == ["alpha-host"]
    assert dash.board_json()["peer_hosts"] == ["alpha-host"]
    # Tie goes the other way when peer's real hostname sorts after ours
    (tmp_path / "board.json").write_text(json.dumps({
        "host": "zeta-host", "peers": ["laptop"], "peer_hosts": ["devbox"], "rows": theirs,
    }))
    assert peers.driver(URL, 200, refresh=True) is None  # devbox < zeta-host
    # Identical short hostname + equal timestamp fails closed instead of letting both hosts drive
    (tmp_path / "board.json").write_text(json.dumps({
        "host": "devbox", "peers": ["devbox"], "rows": theirs,
    }))
    assert peers.driver(URL, 200, refresh=True) == ("buildbox", "drives")
    # Malformed local since ("unknown") or oversized remote digit string (>4300 digits) fails closed without ValueError
    assert peers.driver(URL, "unknown") == ("buildbox", "drives")
    (tmp_path / "board.json").write_text(json.dumps({
        "host": "zeta-host", "peers": ["devbox"], "rows": [{**ROWS[0], "full_send": "9" * 5000}],
    }))
    assert peers.driver(URL, 100, refresh=True) == ("buildbox", "drives")


def test_driver_fails_closed_on_malformed_peer_rows(net, gl_home, tmp_path):
    """Malformed cached or fetched rows wait safely as 'old' instead of crashing or hiding ownership."""
    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    cache = peers._cache_path()
    now = time.time()
    for bad_rows in ([None], "not-a-list", [{"name": "ok", "full_send": ""}, None]):
        cache.write_text(json.dumps({"peers": {"buildbox": {"at": now, "rows": bad_rows}}}))
        before = len(net())
        assert peers.driver(URL, 100, refresh=False) == ("buildbox", "old")
        assert len(net()) == before
    # Fetched board with a full_send row missing name or malformed rows/shapes is rejected as 'old' instead of hiding ownership
    for bad_board in ({"rows": [{"url": URL, "full_send": 50}]}, {"rows": [None]}, {"rows": "not-a-list"}, {}):
        (tmp_path / "board.json").write_text(json.dumps(bad_board))
        assert peers.driver(URL, 100, refresh=True) == ("buildbox", "old")
    # Falsy / non-string / non-int full_send values fail closed as 'old' instead of being coerced to "" (non-membership)
    for bad_fs in (None, False, True, [], {}, "   "):
        (tmp_path / "board.json").write_text(json.dumps({"rows": [{**ROWS[0], "full_send": bad_fs}]}))
        assert peers.driver(URL, 100, refresh=True) == ("buildbox", "old")
        cache.write_text(json.dumps({"peers": {"buildbox": {"at": now, "rows": [{**ROWS[0], "full_send": bad_fs}]}}}))
        before = len(net())
        assert peers.driver(URL, 100, refresh=False) == ("buildbox", "old")
        assert len(net()) == before
    # Nameless row with falsy malformed full_send or epoch 0 (fetched or cached) also fails closed as 'old'
    for bad_nameless in (None, False, 0, 50):
        (tmp_path / "board.json").write_text(json.dumps({"rows": [{"url": URL, "full_send": bad_nameless}]}))
        assert peers.driver(URL, 100, refresh=True) == ("buildbox", "old")
        cache.write_text(json.dumps({"peers": {"buildbox": {"at": now, "rows": [{"full_send": bad_nameless}]}}}))
        before = len(net())
        assert peers.driver(URL, 100, refresh=False) == ("buildbox", "old")
        assert len(net()) == before
    # Epoch 0 on a named row is preserved as active membership rather than coerced to ""
    (tmp_path / "board.json").write_text(json.dumps({"host": "buildbox", "peers": ["devbox"], "rows": [{**ROWS[0], "full_send": 0}]}))
    assert peers.driver(URL, 100, refresh=True) == ("buildbox", "drives")
    cache.write_text(json.dumps({"peers": {"buildbox": {"at": now, "host": "buildbox", "peers": ["devbox"],
                                                        "rows": [{**ROWS[0], "full_send": 0}]}}}))
    before = len(net())
    assert peers.driver(URL, 100, refresh=False) == ("buildbox", "drives")
    assert len(net()) == before


def test_board_json_fails_closed_on_malformed_fullsend_file(gl_home, tmp_path):
    """A malformed fullsend.json (or non-dict/empty member entry) raises from board_json() instead of advertising non-Full-send."""
    import dash
    for bad in (
        "{not-valid-json",
        "[]",
        json.dumps({"members": {"/worktree": None}}),
        json.dumps({"members": {"/worktree": 1}}),
        json.dumps({"members": {"/worktree": {}}}),
    ):
        (gl_home / "fullsend.json").write_text(bad)
        with pytest.raises(ValueError):
            dash.board_json()
    (gl_home / "fullsend.json").unlink()
    assert isinstance(dash.board_json()["rows"], list)


def test_board_json_fails_closed_when_unscanned_with_active_fullsend(gl_home, tmp_path, monkeypatch):
    """Missing, invalid, or incomplete last.json while fullsend.json has active members marks full_send_incomplete without crashing."""
    import dash
    import fullsend
    import greenlight
    monkeypatch.setattr(greenlight, "orca", mock.Mock(side_effect=RuntimeError("no ADE")))
    wt = tmp_path / "wt"
    wt.mkdir()
    (gl_home / "fullsend.json").write_text(json.dumps({"members": {str(wt): {"card": "ws-1", "since": 100}}}))
    assert not (gl_home / "last.json").exists()
    assert dash.board_json().get("full_send_incomplete") is True
    # A valid but incomplete last.json missing an existing active fullsend worktree still marks full_send_incomplete
    (gl_home / "last.json").write_text(json.dumps({"ts": time.time(), "rows": []}))
    assert dash.board_json().get("full_send_incomplete") is True
    # Even when ADE returns a live worktree (synthetic row without scanned MR), board_json() still marks full_send_incomplete
    monkeypatch.setattr(greenlight, "orca", lambda *a, **kw: {"worktrees": [{
        "worktreeId": "w-live", "displayName": "ws-1", "path": str(wt), "branch": "feat-1",
        "repo": "o/g", "comment": "Merge #7", "agents": [],
    }]})
    assert dash.board_json().get("full_send_incomplete") is True
    monkeypatch.setattr(greenlight, "orca", mock.Mock(side_effect=RuntimeError("no ADE")))
    # Once the local worktree directory is gone (awaiting prune), board_json() no longer marks incomplete
    wt.rmdir()
    gone_board = dash.board_json()
    assert gone_board["rows"] == [] and not gone_board.get("full_send_incomplete")
    # A parent component replaced by a regular file (NotADirectoryError) also confirms the worktree is gone
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file")
    (gl_home / "fullsend.json").write_text(json.dumps({"members": {str(blocker / "wt"): {"card": "ws-nad", "since": 100}}}))
    nad_board = dash.board_json()
    assert nad_board["rows"] == [] and not nad_board.get("full_send_incomplete")
    # A remote (local=False) active fullsend member omitted from last.json still marks full_send_incomplete
    (gl_home / "fullsend.json").write_text(json.dumps({"members": {
        "/remote/only/wt": {"card": "ws-remote", "since": 100, "local": False},
    }}))
    assert dash.board_json().get("full_send_incomplete") is True
    # A transitional joining member omitted from last.json does not mark incomplete
    (gl_home / "fullsend.json").write_text(json.dumps({"members": {
        "/remote/only/wt": {"card": "ws-remote", "since": 100, "local": False, "joining": True},
    }}))
    join_board = dash.board_json()
    assert join_board["rows"] == [] and not join_board.get("full_send_incomplete")
    # An unreadable/inaccessible local worktree (PermissionError on os.stat) still marks full_send_incomplete
    (gl_home / "fullsend.json").write_text(json.dumps({"members": {str(wt): {"card": "ws-1", "since": 100}}}))
    real_stat = os.stat
    def _deny_wt(path, *a, **kw):
        if str(path) == str(wt):
            raise PermissionError("denied")
        return real_stat(path, *a, **kw)
    with mock.patch("dash_rpc.snapshot.os.stat", side_effect=_deny_wt):
        assert dash.board_json().get("full_send_incomplete") is True
    # A scan row at the same path on another branch (even with a newer ts) marks incomplete until pruned
    wt.mkdir()
    now = time.time()
    (gl_home / "fullsend.json").write_text(json.dumps({"members": {
        str(wt): {"card": "ws-1", "since": int(now), "branch": "new-b"},
    }}))
    stale_row = {"id": "w-1", "name": "ws-1", "card": "ws-1", "path": str(wt), "branch": "old-b",
                 "project": "o/g", "agent": {"state": "idle"}, "mr": {}, "next": {"step": "mr_open", "owner": "agent"}}
    for ts in (now - 60, now + 10):
        (gl_home / "last.json").write_text(json.dumps({"ts": ts, "rows": [stale_row]}))
        assert dash.board_json().get("full_send_incomplete") is True
    # Inconclusive MR rows mark full_send_incomplete while keeping healthy unrelated rows visible
    base_member_row = {**stale_row, "branch": "new-b", "mr": None, "next": {"step": "mr_open", "owner": "agent"}}
    healthy_other = {"id": "w-other", "name": "ws-other", "card": "ws-other", "path": str(tmp_path / "other"),
                     "branch": "other-b", "project": "o/other", "agent": {"state": "idle"},
                     "mr": {"web_url": "https://github.com/o/other/pull/9", "ref": "#9"},
                     "next": {"step": "ci_green", "owner": "ci"}}
    for bad_row in (
        {**base_member_row, "_stale_forge": "timeout"},
        {**base_member_row, "_stale_lasting": True},
        {**base_member_row, "next": {"step": "error", "owner": "me", "action": "greenlight couldn't evaluate"}},
        {**base_member_row, "mr": {}, "next": {"step": "ci_green", "owner": "ci"}},
        {**base_member_row, "mr": {}, "next": {"step": "verified", "owner": "agent"}},
        {**base_member_row, "mr": {}, "next": {"step": "approved", "owner": "reviewers"}},
        {**base_member_row, "mr": {"iid": 7}, "next": {"step": "ci_green", "owner": "ci"}},
        {**base_member_row, "mr": {"web_url": "   "}, "next": {"step": "ci_green", "owner": "ci"}},
        {**base_member_row, "mr": {"web_url": f" {URL} "}, "next": {"step": "ci_green", "owner": "ci"}},
        {**base_member_row, "mr": {"web_url": "invalid", "ref": "#7"}, "next": {"step": "ci_green", "owner": "ci"}},
        {**base_member_row, "mr": {"web_url": "https:///", "ref": "#7"}, "next": {"step": "ci_green", "owner": "ci"}},
        {**base_member_row, "mr": {"web_url": "https://:443/o/g/pull/7", "ref": "#7"}, "next": {"step": "ci_green", "owner": "ci"}},
        {**base_member_row, "mr": {"web_url": "https://github.com:/o/g/pull/7", "ref": "#7"}, "next": {"step": "ci_green", "owner": "ci"}},
        {**base_member_row, "mr": {"web_url": "https://github.com/o/g", "ref": "#7"}, "next": {"step": "ci_green", "owner": "ci"}},
        {**base_member_row, "mr": {"web_url": f"{URL}/files", "ref": "#7"}, "next": {"step": "ci_green", "owner": "ci"}},
        {**base_member_row, "mr": {"web_url": "https://github.com/o/g/pull/8", "ref": "#7"}, "next": {"step": "ci_green", "owner": "ci"}},
        {**base_member_row, "mr": {"iid": 7, "web_url": "https://github.com/o/g/pull/8", "ref": "#8"}, "next": {"step": "ci_green", "owner": "ci"}},
        {**base_member_row, "mr": [], "next": {"step": "mr_open", "owner": "agent"}},
        {**base_member_row, "mr": ["bad"], "next": {"step": "mr_open", "owner": "agent"}},
        {**base_member_row, "mr": {"web_url": "https://bad host/o/g/pull/7", "ref": "#7"}, "next": {"step": "ci_green", "owner": "ci"}},
        {**base_member_row, "mr": {"web_url": 123, "ref": "#7"}, "next": {"step": "ci_green", "owner": "ci"}},
        {**base_member_row, "mr": {"ref": "garbage"}, "next": {"step": "ci_green", "owner": "ci"}},
        {**base_member_row, "mr": {"ref": "#7 "}, "next": {"step": "ci_green", "owner": "ci"}},
        {**base_member_row, "mr": {"ref": "#²"}, "next": {"step": "ci_green", "owner": "ci"}},
        {**base_member_row, "forge": "github", "mr": {"ref": "!7"}, "next": {"step": "ci_green", "owner": "ci"}},
        {**base_member_row, "project": "/", "mr": {"ref": "#7"}, "next": {"step": "ci_green", "owner": "ci"}},
    ):
        (gl_home / "last.json").write_text(json.dumps({"ts": now + 15, "rows": [bad_row, healthy_other]}))
        inc_board = dash.board_json()
        assert inc_board.get("full_send_incomplete") is True
        assert any(r["name"] == "ws-other" for r in inc_board["rows"])
    # _stale_forge / _stale_lasting / _mr_inconclusive with a populated MR marks the board incomplete
    # while still emitting the row so definite matches (#7) still report drives and replacement PRs (#8) fail closed
    for stale_flag in ("_stale_forge", "_stale_lasting", "_mr_inconclusive"):
        stale_with_mr = {**base_member_row, stale_flag: "timeout" if stale_flag == "_stale_forge" else True,
                         "mr": {"web_url": URL, "ref": "#7"}, "next": {"step": "ci_green", "owner": "ci"}}
        (gl_home / "last.json").write_text(json.dumps({"ts": now + 15.2, "rows": [stale_with_mr]}))
        stale_board = dash.board_json()
        assert stale_board.get("full_send_incomplete") is True and stale_board["rows"][0]["url"] == URL
    # Oversized timestamps (10**400, 10**18, 10**18 + 1) never crash board_json() or slip past float rounding
    for bad_ts in (10**400, 10**18, 10**18 + 1):
        for bad_snap in ({"ts": bad_ts, "rows": [base_member_row]}, {"ts": now + 15.2, "started": bad_ts, "rows": [base_member_row]}):
            (gl_home / "last.json").write_text(json.dumps(bad_snap))
            bad_ts_board = dash.board_json()
            assert bad_ts_board.get("full_send_incomplete") is True
    from dash_rpc import snapshot as _snap
    assert _snap._valid_scan_ts(10**18 - 1) == 10**18 - 1 and _snap._valid_scan_ts(10**18) is None and _snap._valid_scan_ts(10**18 + 1) is None
    # A renamed/transferred repo preserves both canonical URL project and local source_project on the wire
    renamed_row = {**base_member_row, "project": "old-org/old-repo",
                   "mr": {"web_url": "https://github.com/new-org/new-repo/pull/7", "ref": "#7"},
                   "next": {"step": "ci_green", "owner": "ci"}}
    (gl_home / "last.json").write_text(json.dumps({"ts": now + 15.3, "rows": [renamed_row]}))
    renamed_board = dash.board_json()
    assert not renamed_board.get("full_send_incomplete")
    assert renamed_board["rows"][0]["project"] == "new-org/new-repo"
    assert renamed_board["rows"][0]["source_project"] == "old-org/old-repo"
    # A valid project+ref fallback MR row (without web_url) succeeds and advertises ownership
    ref_only_row = {**base_member_row, "mr": {"ref": "#7"}, "next": {"step": "ci_green", "owner": "ci"}}
    (gl_home / "last.json").write_text(json.dumps({"ts": now + 15.5, "rows": [ref_only_row]}))
    ref_board = dash.board_json()
    assert not ref_board.get("full_send_incomplete")
    assert len(ref_board["rows"]) == 1 and ref_board["rows"][0]["ref"] == "#7" and ref_board["rows"][0]["full_send"] == int(now)
    # Real configured lifecycle: custom stage after mr_open (qa_gate) with mr=None marks incomplete; pre-mr_open succeeds
    (gl_home / "lifecycles").mkdir(exist_ok=True)
    (gl_home / "lifecycles" / "g.md").write_text(
        "1. `spec_signoff` — pre-MR signoff. Done: `signoff`\n"
        "2. `mr_open` — PR exists.\n"
        "3. `qa_gate` — post-MR QA. Done: `label=qa`\n"
        "4. `merge` — merge.\n"
    )
    post_mr_row = {**base_member_row, "forge": "github", "mr": None, "next": {"step": "qa_gate", "owner": "agent"}}
    (gl_home / "last.json").write_text(json.dumps({"ts": now + 16, "rows": [post_mr_row]}))
    assert dash.board_json().get("full_send_incomplete") is True
    pre_mr_row = {**base_member_row, "forge": "github", "mr": None, "next": {"step": "spec_signoff", "owner": "me"}}
    (gl_home / "last.json").write_text(json.dumps({"ts": now + 17, "rows": [pre_mr_row]}))
    pre_board = dash.board_json()
    assert not pre_board.get("full_send_incomplete") and pre_board["rows"][0]["full_send"] == int(now)
    # A valid URL-only MR row (even with project key absent and forge set) populates project/ref so peers match it
    url_only_row = {k: v for k, v in base_member_row.items() if k != "project"} | {
        "forge": "github", "mr": {"web_url": URL}, "next": {"step": "ci_green", "owner": "ci"},
    }
    (gl_home / "last.json").write_text(json.dumps({"ts": now + 18, "rows": [url_only_row]}))
    url_board = dash.board_json()
    assert not url_board.get("full_send_incomplete")
    assert len(url_board["rows"]) == 1 and url_board["rows"][0]["url"] == URL and url_board["rows"][0]["full_send"] == int(now)
    assert url_board["rows"][0]["project"] == "o/g" and url_board["rows"][0]["ref"] == "#7"
    assert peers._same_pr(url_board["rows"][0], "", "o/g", "#7")
    mr_named_repo = {**base_member_row, "project": "o/merge_requests",
                     "mr": {"web_url": "https://github.com/o/merge_requests/pull/7", "ref": "#7"},
                     "next": {"step": "ci_green", "owner": "ci"}}
    (gl_home / "last.json").write_text(json.dumps({"ts": now + 19, "rows": [mr_named_repo]}))
    assert not dash.board_json().get("full_send_incomplete")
    # A nested GitLab MR URL without project/ref derives project and !N and matches peers._same_pr
    gl_url = "https://gitlab.com/grp/sub/repo/-/merge_requests/7"
    gl_row = {k: v for k, v in base_member_row.items() if k != "project"} | {
        "forge": "gitlab", "mr": {"web_url": gl_url}, "next": {"step": "ci_green", "owner": "ci"},
    }
    (gl_home / "last.json").write_text(json.dumps({"ts": now + 19.5, "rows": [gl_row]}))
    gl_board = dash.board_json()
    assert gl_board["rows"][0]["project"] == "grp/sub/repo" and gl_board["rows"][0]["ref"] == "!7"
    assert peers._same_pr(gl_board["rows"][0], "", "grp/sub/repo", "!7")
    # A completed ("done") active fullsend member with a real lifecycle and no MR is accounted for, increments done, and is excluded
    done_row = {**stale_row, "forge": "github", "branch": "new-b", "mr": None, "next": {"step": "done", "owner": "done"}}
    (gl_home / "last.json").write_text(json.dumps({"ts": now + 20, "rows": [done_row]}))
    board = dash.board_json()
    assert board["rows"] == [] and board["done"] == 1 and not board.get("full_send_incomplete")
    # peers.driver() reports "drives" for known PRs and "incomplete" (not "old") for other PRs when full_send_incomplete is set
    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    (gl_home / "peers-cache.json").write_text(json.dumps({"peers": {"buildbox": {
        "at": now, "host": "buildbox", "peers": ["devbox.lan"], "peer_hosts": [], "incomplete": True,
        "rows": [{**ROWS[0], "full_send": 50}],
    }}}))
    assert peers.driver(URL, 100, refresh=False) == ("buildbox", "drives")
    assert peers.driver("https://github.com/o/other/pull/99", 100, refresh=False) == ("buildbox", "incomplete")
    assert "incomplete workspace scan" in fullsend.peer_hold_reason("buildbox", "incomplete")


def test_driver_fails_closed_on_malformed_peer_lists(net, gl_home, tmp_path):
    """Corrupt non-list peers/peer_hosts in peers-cache.json fail closed instead of raising TypeError."""
    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    cache = gl_home / "peers-cache.json"
    now = time.time()
    for bad_field in ({"peer_hosts": 42}, {"peers": "devbox"}):
        cache.write_text(json.dumps({"peers": {"buildbox": {
            "at": now, "host": "buildbox", "rows": [{**ROWS[0], "full_send": 50}], **bad_field,
        }}}))
        assert peers.driver(URL, 100, refresh=False) == ("buildbox", "old")


def test_peer_hold_identifies_open_pr_without_web_url(net, gl_home, tmp_path):
    """An open PR missing web_url still checks peers by (project, ref) and fails closed when unidentifiable."""
    import fullsend
    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    wt = tmp_path / "wt-nourl"
    wt.mkdir()
    row = {"id": "w-nu", "name": "ws-nu", "card": "ws-nu", "path": str(wt), "branch": "b-nu",
           "forge": "github", "project": "o/g", "mr": {"iid": 7, "state": "opened"}}
    fullsend.set_member(row["path"], row["name"], row["card"], True, wid=row["id"], branch="b-nu")
    _far(tmp_path, [{**ROWS[0], "url": "", "full_send": 50}], sees=["devbox.lan"])
    assert "buildbox already drives this PR" in fullsend.peer_hold(row, refresh=True)
    # Missing or unknown forge with no web_url/ref fails closed instead of synthesizing a wrong-forge ref
    missing_forge = {**row, "forge": ""}
    assert "Can't identify this PR" in fullsend.peer_hold(missing_forge, refresh=True)
    # Open PR with neither web_url nor (project, ref) fails closed when peers are configured
    unidentifiable = {**row, "project": "", "mr": {"state": "opened"}}
    assert "Can't identify this PR" in fullsend.peer_hold(unidentifiable, refresh=True)
    assert fullsend.peer_hold(unidentifiable, joining=True, refresh=True) == ""
    # Malformed local web_url still matches peer driving via (project, ref) and fails closed when unmatched
    malformed_match = {**row, "mr": {"iid": 7, "state": "opened", "web_url": "invalid"}}
    assert "buildbox already drives this PR" in fullsend.peer_hold(malformed_match, refresh=True)
    assert "buildbox already drives this PR" in fullsend.peer_hold(malformed_match, joining=True, refresh=True)
    malformed_other = {**row, "mr": {"iid": 99, "state": "opened", "web_url": "invalid"}}
    assert "Can't identify this PR" in fullsend.peer_hold(malformed_other, refresh=True)
    # Unkeyed rows (no card) are still peer-held by orchestrate.ours()
    import orchestrate
    unkeyed = {k: v for k, v in row.items() if k != "card"}
    assert orchestrate.ours([unkeyed]) == []


def test_same_pr_normalizes_case_trailing_slash_and_mixed_representations(net, gl_home, tmp_path):
    """_same_pr and peers.driver match PRs across case differences, trailing slashes, default ports, renames, and mixed rows."""
    assert peers._same_pr({"project": "O/G", "ref": "#7"}, "", "o/g", "#7")
    assert peers._same_pr({"url": "https://GitHub.com/O/G/pull/7/"}, "https://github.com/o/g/pull/7", "", "")
    assert peers._same_pr({"url": "https://github.com:443/o/g/pull/7"}, "https://github.com/o/g/pull/7", "", "")
    assert peers._same_pr({"url": "https://github.com/O/G/pull/7"}, "", "o/g", "#7")
    assert peers._same_pr({"project": "O/G", "ref": "#7"}, "https://github.com/o/g/pull/7", "", "")
    # Renamed repo: both directions match across canonical URL project, wire source_project, and project+ref-only peer rows
    assert peers._same_pr({"project": "new-org/new-repo", "ref": "#7"},
                          "https://github.com/new-org/new-repo/pull/7", "old-org/old-repo", "#7")
    assert peers._same_pr({"project": "old-org/old-repo", "ref": "#7"},
                          "https://github.com/new-org/new-repo/pull/7", "old-org/old-repo", "#7")
    assert peers._same_pr({"url": "https://github.com/new-org/new-repo/pull/7", "project": "new-org/new-repo",
                           "source_project": "old-org/old-repo", "ref": "#7"}, "", "old-org/old-repo", "#7")
    # Distinct valid canonical PR URLs never collide even when one repo is a fork of the other
    assert not peers._same_pr({"url": "https://github.com/upstream/repo/pull/7", "project": "upstream/repo",
                               "source_project": "fork/repo", "ref": "#7"},
                              "https://github.com/fork/repo/pull/7", "fork/repo", "#7")
    assert not peers._same_pr({"url": "https://github.com/upstream/a/pull/7", "project": "upstream/a",
                               "source_project": "fork/repo", "ref": "#7"},
                              "https://github.com/upstream/b/pull/7", "fork/repo", "#7")
    assert peers._same_pr({"url": "https://gitlab.com/Grp/Sub/Repo/-/merge_requests/7"}, "", "grp/sub/repo", "!7")
    assert not peers._same_pr({"url": "https://github.com/o/g/pull/7"}, "https://ghe.example.com/o/g/pull/7", "", "")
    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    _far(tmp_path, [{**ROWS[0], "url": "", "project": "O/G", "ref": "#7", "full_send": 50}], sees=["devbox.lan"])
    assert peers.driver(URL, 100, refresh=True) == ("buildbox", "drives")
    # Wire round-trip for repo transfer: peer advertises new URL + source_project, local host with old project yields
    _far(tmp_path, [{**ROWS[0], "url": "https://github.com/new-org/new-repo/pull/7", "project": "new-org/new-repo",
                     "source_project": "old-org/old-repo", "ref": "#7", "full_send": 50}], sees=["devbox.lan"])
    assert peers.driver("", 100, refresh=True, project="old-org/old-repo", ref="#7") == ("buildbox", "drives")


def test_fetch_full_send_incomplete_wire_protocol(net, gl_home, tmp_path):
    """peers.fetch() translates full_send_incomplete (true, false, null, non-bool) end-to-end through driver(refresh=True)."""
    import fullsend
    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    board_file = tmp_path / "board.json"
    # full_send_incomplete: true -> definite match still reports drives; unlisted OR newer-visible PR holds as incomplete
    board_file.write_text(json.dumps({
        "host": "buildbox", "peers": ["devbox.lan"], "peer_hosts": [], "done": 0, "full_send_incomplete": True,
        "rows": [{**ROWS[0], "full_send": 200}],
    }))
    assert peers.driver(URL, 300, refresh=True) == ("buildbox", "drives")
    assert peers.driver(URL, 100, refresh=True) == ("buildbox", "incomplete")
    assert peers.driver("https://github.com/o/other/pull/99", 100, refresh=True) == ("buildbox", "incomplete")
    assert "incomplete workspace scan" in fullsend.peer_hold_reason("buildbox", "incomplete")
    # full_send_incomplete: false -> normal complete board
    board_file.write_text(json.dumps({
        "host": "buildbox", "peers": ["devbox.lan"], "peer_hosts": [], "done": 0, "full_send_incomplete": False,
        "rows": [{**ROWS[0], "full_send": 200}],
    }))
    assert peers.driver(URL, 100, refresh=True) is None
    assert peers.driver("https://github.com/o/other/pull/99", 100, refresh=True) is None
    # Explicit JSON null or non-boolean full_send_incomplete fails closed as malformed ("old")
    for bad_inc in (None, "yes", 1):
        board_file.write_text(json.dumps({
            "host": "buildbox", "peers": ["devbox.lan"], "peer_hosts": [], "done": 0, "full_send_incomplete": bad_inc,
            "rows": [],
        }))
        assert peers.driver(URL, 100, refresh=True) == ("buildbox", "old")


def test_ours_refreshes_peer_ownership_before_acting(net, gl_home, tmp_path):
    """orchestrate.ours() refreshes peer boards and passes the fresh snapshot even if cache writing fails."""
    import fullsend
    import orchestrate
    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    wt = tmp_path / "wt-refresh"
    wt.mkdir()
    row = {"id": "w-ref", "name": "ws-ref", "card": "ws-ref", "path": str(wt), "branch": "b-ref",
           "forge": "github", "project": "o/g", "mr": {"iid": 7, "web_url": URL, "state": "opened"},
           "next": {"step": "ci_green", "owner": "ci"}}
    fullsend.set_member(row["path"], row["name"], row["card"], True, wid=row["id"], branch="b-ref")
    # Seed a fresh-TTL cache showing buildbox does not drive PR #7 yet
    _far(tmp_path, [], sees=["devbox.lan"])
    peers.boards(refresh=True)
    # Buildbox now takes ownership; even when writing peers-cache.json fails, ours() uses the fresh snapshot and holds
    _far(tmp_path, [{**ROWS[0], "full_send": 50}], sees=["devbox.lan"])
    with mock.patch.object(peers, "_write_cache", side_effect=OSError("read-only")):
        assert orchestrate.ours([row]) == []


def test_plain_copy_yields_to_the_host_that_has_the_pr_in_full_send(net, gl_home, tmp_path):
    """A copy that isn't in Full send here is never acted on while a peer drives its PR, and only then."""
    import fullsend
    import orchestrate
    import ws_state
    row = {"id": "w-p", "name": "ws-p", "card": "ws-p", "path": str(tmp_path), "branch": "b-p",
           "forge": "github", "project": "o/g", "mr": {"iid": 7, "web_url": URL, "state": "opened"},
           "next": {"step": "ci_green", "owner": "agent"}}
    closed = {**row, "mr": {**row["mr"], "state": "merged"}}

    def peers_are(*names):
        (gl_home / "config.json").write_text(json.dumps({"peers": list(names)}))

    peers_are()
    assert orchestrate.ours([row]) == [row]
    peers_are("buildbox")
    assert orchestrate.ours([{**row, "mr": None}, closed]) == [{**row, "mr": None}, closed]
    assert net() == []  # no peer, or no open PR: nobody is asked
    _far(tmp_path, [{**ROWS[0], "full_send": 50}])
    assert not fullsend.is_member(row)
    assert "buildbox already drives this PR" in fullsend.peer_hold(row, refresh=True)
    assert orchestrate.ours([row, closed]) == [closed]
    assert not ws_state.load("ws-p").get("full_send_wait")  # nothing would clear it once the peer lets go
    _far(tmp_path, [{**ROWS[0], "full_send": ""}])  # there too it's a plain copy: nobody drives it
    assert orchestrate.ours([row]) == [row]
    for peer in ("down", "old"):  # one that can't say never stops a plain copy
        peers_are(peer)
        assert orchestrate.ours([row]) == [row]


def test_empty_legacy_board_fails_closed_as_old(net, gl_home, tmp_path, monkeypatch):
    """An empty legacy board lacking full_send_incomplete fails closed as 'old', while an explicit false allows ownership."""
    import dash
    import greenlight
    monkeypatch.setattr(greenlight, "orca", mock.Mock(side_effect=RuntimeError("no ADE")))
    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    board_file = tmp_path / "board.json"
    # Legacy empty board (missing full_send_incomplete) must fail closed on both fetch and cache paths
    for legacy in ({"host": "buildbox", "rows": [], "done": 0}, {"rows": []}, {"rows": [], "peers": ["devbox.lan"]}):
        board_file.write_text(json.dumps(legacy))
        assert peers.driver(URL, 100, refresh=True) == ("buildbox", "old")
    cache = peers._cache_path()
    cache.write_text(json.dumps({"peers": {"buildbox": {"at": time.time(), "host": "buildbox", "peers": ["devbox.lan"], "rows": []}}}))
    assert peers.driver(URL, 100, refresh=False) == ("buildbox", "old")
    # Malformed peers / peer_hosts types on fetch fail closed as 'old'
    for bad_meta in ({"peers": "devbox.lan"}, {"peer_hosts": 123}):
        board_file.write_text(json.dumps({
            "host": "buildbox", "peers": ["devbox.lan"], "peer_hosts": [], "done": 0, "full_send_incomplete": False,
            "rows": [{**ROWS[0], "full_send": ""}], **bad_meta,
        }))
        assert peers.driver(URL, 100, refresh=True) == ("buildbox", "old")
    # Modern empty board with explicit full_send_incomplete: false grants ownership, matching board_json()
    local_empty = dash.board_json()
    assert local_empty["rows"] == [] and local_empty["full_send_incomplete"] is False
    board_file.write_text(json.dumps({
        "host": "buildbox", "peers": ["devbox.lan"], "peer_hosts": [], "done": 0, "full_send_incomplete": False, "rows": [],
    }))
    assert peers.driver(URL, 100, refresh=True) is None


def test_board_json_marks_incomplete_when_scan_predates_fullsend_enrollment(gl_home, tmp_path, monkeypatch):
    """A saved scan older than a Full send member's enrollment cannot prove no PR exists yet."""
    import dash
    import greenlight
    monkeypatch.setattr(greenlight, "orca", mock.Mock(side_effect=RuntimeError("no ADE")))
    wt = tmp_path / "wt-pre"
    wt.mkdir()
    now = int(time.time())
    (gl_home / "fullsend.json").write_text(json.dumps({"members": {
        str(wt): {"name": "ws-pre", "card": "ws-pre", "branch": "b-pre", "since": now},
    }}))
    pre_row = {"id": "w-pre", "name": "ws-pre", "card": "ws-pre", "path": str(wt), "branch": "b-pre",
               "project": "o/g", "forge": "github", "mr": None, "agent": {"state": "idle"},
               "next": {"step": "mr_open", "owner": "agent", "action": "open PR"}}
    # Scan predates enrollment: mr_open (and even done) without an MR must mark full_send_incomplete
    for step_next in ({"step": "mr_open", "owner": "agent", "action": "open PR"}, {"step": "done", "owner": "done"}):
        (gl_home / "last.json").write_text(json.dumps({"ts": now - 60, "rows": [{**pre_row, "next": step_next}]}))
        assert dash.board_json()["full_send_incomplete"] is True
    # A scan that started before or during enrollment's second (started <= since < ts) must mark full_send_incomplete,
    # even when the pre-enrollment scan already had an older MR on the same branch
    mr_row = {**pre_row, "mr": {"iid": 7, "web_url": URL, "ref": "#7"}, "next": {"step": "ci_green", "owner": "ci"}}
    for row_case, started_ts in ((pre_row, now - 10), (pre_row, now), (mr_row, now - 10), (mr_row, now)):
        (gl_home / "last.json").write_text(json.dumps({"started": started_ts, "ts": now + 10, "rows": [row_case]}))
        assert dash.board_json()["full_send_incomplete"] is True
    # Once rescanned starting strictly after enrollment's second, a legitimate pre-PR mr_open row is complete
    (gl_home / "last.json").write_text(json.dumps({"started": now + 1, "ts": now + 10, "rows": [pre_row]}))
    fresh_board = dash.board_json()
    assert fresh_board["full_send_incomplete"] is False and len(fresh_board["rows"]) == 1


def _ticks(tmp_path, monkeypatch, gl_home, age, **more):
    """A peer whose board says its last tick was `age` s ago, and the questions a fresh listing of it sends."""
    import greenlight
    monkeypatch.setattr(greenlight, "STATE", gl_home)
    (tmp_path / "board.json").write_text(json.dumps({"host": "buildbox", "rows": [], "full_send_incomplete": False, "tick_age": age, **more}))
    before = len(greenlight.outbox_events())
    peers.boards(refresh=True)
    return greenlight.outbox_events()[before:]


def test_a_peer_that_stopped_ticking_gives_one_ping(net, gl_home, tmp_path, monkeypatch, capsys):
    """A host can't report its own dead timer: one was off for 9 h with nothing said."""
    assert not _ticks(tmp_path, monkeypatch, gl_home, 60)
    ping, = _ticks(tmp_path, monkeypatch, gl_home, 7200)
    assert "buildbox" in ping["text"] and "2 h" in ping["text"] and ping["kind"] == "automation-failed"
    assert not _ticks(tmp_path, monkeypatch, gl_home, 9000)  # one, not one per scan
    import greenlight
    greenlight.resolve(ping["key"], "answered")  # "ignore" is an answer: the next scan doesn't ask it again
    assert not _ticks(tmp_path, monkeypatch, gl_home, 9100)
    (gl_home / "config.json").write_text(json.dumps({"peers": ["down"]}))
    peers.boards(refresh=True)
    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox", "down"]}))
    assert not _ticks(tmp_path, monkeypatch, gl_home, 9200)  # a run that doesn't list it (the app names one by env) forgets nothing
    assert capsys.readouterr().out == ""  # `peers.py boards --json` prints only its JSON


def test_a_peer_that_ticks_again_closes_its_ping(net, gl_home, tmp_path, monkeypatch):
    ping, = _ticks(tmp_path, monkeypatch, gl_home, 7200)
    was = peers.read_cache()["peers"]["buildbox"]
    monkeypatch.setenv("BOARD_JSON", "/nonexistent")  # a listing that fails says nothing about the timer
    peers.boards(refresh=True)
    assert "err" in peers.read_cache()["peers"]["buildbox"] and was["rows"] == []
    monkeypatch.setenv("BOARD_JSON", str(tmp_path / "board.json"))
    assert not _ticks(tmp_path, monkeypatch, gl_home, 7500)
    closed, = _ticks(tmp_path, monkeypatch, gl_home, 5)
    assert closed["resolve"] == ping["key"]
    assert len(_ticks(tmp_path, monkeypatch, gl_home, 7200)) == 1  # stopped a second time: a new question
    assert _ticks(tmp_path, monkeypatch, gl_home, None)[0]["resolve"] == ping["key"]  # its automations were switched off


def test_only_one_of_two_watching_hosts_pings(net, gl_home, tmp_path, monkeypatch):
    late = {"host": "buildbox", "rows": [], "tick_age": 7200}
    other = {"host": "alpha", "rows": [], "peers": ["buildbox"], "tick_age": 30}
    assert peers._told_by_another("buildbox", late, {"buildbox": late, "alpha": other})  # it comes before devbox
    for change in ({"host": "zeta"}, {"peers": []}, {"tick_age": 7200}, {"tick_age": None}):  # later, can't see it, or doesn't tick
        assert not peers._told_by_another("buildbox", late, {"buildbox": late, "alpha": other | change})
    assert not peers._told_by_another("buildbox", late, {"buildbox": late, "alpha": {"at": 1, "err": "unreachable"}})


def test_the_board_says_how_long_ago_this_host_ticked(gl_home, monkeypatch):
    import dash
    import diag
    import greenlight
    monkeypatch.setattr(greenlight, "orca", mock.Mock(side_effect=RuntimeError("no ADE")))
    monkeypatch.setattr(diag, "_awake_secs", lambda: 1e9)
    assert dash.board_json()["tick_age"] is None  # no automation: nothing to miss
    (gl_home / "automations.json").write_text(json.dumps({"a": {"schedule": "* * * * *", "enabled": True}}))
    assert dash.board_json()["tick_age"] < 60  # switched on just now, never ticked yet
    (gl_home / "auto").mkdir()
    beat = gl_home / "auto/last_tick"
    beat.touch()
    os.utime(beat, (time.time() - 7200,) * 2)
    assert 7190 < dash.board_json()["tick_age"] < 7260
    monkeypatch.setattr(diag, "_awake_secs", lambda: 40.0)
    assert dash.board_json()["tick_age"] == 40  # it slept, or just started: no tick was missed
    (gl_home / "automations.json").write_text(json.dumps({"a": {"schedule": "* * * * *", "enabled": False}}))
    assert dash.board_json()["tick_age"] is None


def test_unreachable_refresh_preserves_learned_host(net, gl_home, tmp_path):
    """A transient peer outage must not wipe the peer's learned hostname from peers-cache.json."""
    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    (tmp_path / "board.json").write_text(json.dumps({
        "host": "alpha-host", "peers": ["devbox"], "peer_hosts": [], "full_send_incomplete": False,
        "rows": [{**ROWS[0], "full_send": ""}],
    }))
    peers.boards(refresh=True)
    assert peers.peer_hosts() == ["alpha-host"]
    for outcome, expected_err, driver_state in (
        (subprocess.CompletedProcess(["ssh"], 255, "", "Connection refused"), "unreachable", "unreachable"),
        (subprocess.TimeoutExpired("ssh", 1), "timeout", "unreachable"),
        (subprocess.CompletedProcess(["ssh"], 1, "", "Traceback (most recent call last):\nOSError: disk full\n"), "error", "error"),
    ):
        side_effect = outcome if isinstance(outcome, BaseException) else None
        ret = None if side_effect else outcome
        with mock.patch.object(peers.subprocess, "run", side_effect=side_effect, return_value=ret):
            got = peers.boards(refresh=True)["buildbox"]
        assert got["err"] == expected_err
        assert got.get("host") == "alpha-host"
        assert "rows" not in got
        assert peers.peer_hosts() == ["alpha-host"]
        assert peers.driver(URL, 100, refresh=False) == ("buildbox", driver_state)
    # Once the peer answers with a new hostname, the learned hostname updates.
    (tmp_path / "board.json").write_text(json.dumps({
        "host": "alpha-v2", "peers": ["devbox"], "peer_hosts": [], "full_send_incomplete": False,
        "rows": [{**ROWS[0], "full_send": ""}],
    }))
    peers.boards(refresh=True)
    assert peers.peer_hosts() == ["alpha-v2"]


def test_ssh_options_include_server_alive_keepalives(monkeypatch):
    """peers.SSH must configure ServerAliveInterval/ServerAliveCountMax so frozen peers don't hang or leak."""
    opts = {}
    i = 0
    while i < len(peers.SSH) - 1:
        if peers.SSH[i] == "-o" and "=" in peers.SSH[i + 1]:
            k, v = peers.SSH[i + 1].split("=", 1)
            opts[k] = v
            i += 2
        else:
            i += 1
    assert "ServerAliveInterval" in opts and "ServerAliveCountMax" in opts
    interval = int(opts["ServerAliveInterval"])
    count_max = int(opts["ServerAliveCountMax"])
    assert 0 < interval <= 15 and 0 < count_max <= 3 and interval * count_max <= 30
    monkeypatch.setattr(peers, "peers", lambda: ["buildbox"])
    launched = []
    monkeypatch.setattr(peers.subprocess, "Popen", lambda cmd, **kw: launched.append(cmd) or mock.Mock())
    peers.poke_cleanup()
    assert f"ServerAliveInterval={interval}" in launched[0] and f"ServerAliveCountMax={count_max}" in launched[0]


def test_concurrent_boards_never_regresses_cache_or_duplicates_timer_pings(net, gl_home, monkeypatch):
    """Concurrent boards() calls lock cache updates, never let older fetches overwrite newer ones, and emit one timer ping."""
    import threading
    import greenlight

    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    monkeypatch.setattr(greenlight, "STATE", gl_home)
    # 1. Older fetch must never overwrite a newer cached board or emit stale timer pings.
    newer_at = time.time()
    older_at = newer_at - 5.0
    peers._write_cache({"peers": {"buildbox": {
        "at": newer_at, "host": "buildbox", "peers": ["devbox"], "peer_hosts": [],
        "incomplete": False, "rows": [{**ROWS[0], "step": "newer-step", "full_send": ""}], "tick_age": 10,
    }}, "told": []})
    stale_fetch = {
        "at": older_at, "host": "buildbox", "peers": ["devbox"], "peer_hosts": [],
        "incomplete": False, "rows": [{**ROWS[0], "step": "older-step", "full_send": ""}], "tick_age": 10800,
    }
    before_events = len(greenlight.outbox_events())
    with mock.patch.object(peers, "fetch", return_value=stale_fetch):
        res = peers.boards(refresh=True)
    assert res["buildbox"]["rows"][0]["step"] == "newer-step"
    assert peers.read_cache()["peers"]["buildbox"]["rows"][0]["step"] == "newer-step"
    assert len(greenlight.outbox_events()) == before_events

    # 2. Reverse-order concurrent refreshes: a newer failed fetch without host still learns host from an older success.
    failed_at = time.time()
    peers._write_cache({"peers": {"buildbox": {"at": failed_at, "err": "timeout"}}, "told": []})
    older_ok = {
        "at": failed_at - 5.0, "host": "alpha-box", "peers": ["devbox"], "peer_hosts": [],
        "incomplete": False, "rows": [], "tick_age": 10800,
    }
    before_events = len(greenlight.outbox_events())
    with mock.patch.object(peers, "fetch", return_value=older_ok):
        res = peers.boards(refresh=True)
    assert res["buildbox"]["err"] == "timeout"
    assert res["buildbox"]["host"] == "alpha-box"
    assert peers.peer_hosts() == ["alpha-box"]
    assert len(greenlight.outbox_events()) == before_events

    # 3. Concurrent overlapping refreshes of a late peer emit exactly one @timer ping.
    peers._write_cache({"peers": {}, "told": []})
    barrier = threading.Barrier(3, timeout=10)

    def slow_fetch(peer):
        at = time.time()
        barrier.wait()
        return {"at": at, "host": "buildbox", "peers": ["devbox"], "peer_hosts": [],
                "incomplete": False, "rows": [], "tick_age": 10800}

    before_events = len(greenlight.outbox_events())
    with mock.patch.object(peers, "fetch", side_effect=slow_fetch):
        threads = [threading.Thread(target=peers.boards, kwargs={"refresh": True}) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(15)
            assert not t.is_alive()
    new_pings = [e for e in greenlight.outbox_events()[before_events:] if e.get("key") == "@timer:buildbox"]
    assert len(new_pings) == 1


def test_clock_rollback_recovers_cache_and_refresh_mark(net, gl_home, monkeypatch):
    """Future-dated cache entries and refresh marks recover on clock rollback, while concurrent pre-rollback ordering holds."""
    import greenlight

    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    monkeypatch.setattr(greenlight, "STATE", gl_home)

    future_ts = time.time() + 3600.0
    future_entry = {
        "at": future_ts, "host": "alpha-box", "peers": ["devbox"], "peer_hosts": [],
        "incomplete": False, "rows": [],
    }
    peers._write_cache({"peers": {"buildbox": future_entry}, "told": []})
    mark = gl_home / "peers-refresh.mark"
    mark.touch()
    os.utime(mark, (future_ts, future_ts))
    spawned = []
    with mock.patch.object(peers.subprocess, "Popen", side_effect=lambda cmd, **kw: spawned.append(cmd) or mock.Mock()):
        peers.refresh_later()
    assert len(spawned) == 1

    # Concurrent fetches both stamped before rollback still preserve relative ordering (newer pre-rollback wins).
    older_pre_rollback = {
        "at": future_ts - 5.0, "host": "alpha-box", "peers": ["devbox"], "peer_hosts": [],
        "incomplete": False, "rows": [{**ROWS[0], "step": "older-step", "full_send": ""}], "tick_age": 10800,
    }
    before_events = len(greenlight.outbox_events())
    with mock.patch.object(peers, "fetch", return_value=older_pre_rollback):
        res = peers.boards(refresh=True)
    assert res["buildbox"]["at"] == future_ts and res["buildbox"]["rows"] == []
    assert len(greenlight.outbox_events()) == before_events

    # Post-rollback fetches (at <= now) replace the future-dated entry on both boards(refresh=False) and refresh=True.
    live_err = {"at": time.time(), "err": "error"}
    with mock.patch.object(peers, "fetch", return_value=live_err):
        res = peers.boards(refresh=False)
    assert res["buildbox"]["err"] == "error" and res["buildbox"]["host"] == "alpha-box"
    assert peers.driver(URL, 100, refresh=False) == ("buildbox", "error")
    peers._write_cache({"peers": {"buildbox": future_entry}, "told": []})
    with mock.patch.object(peers, "fetch", return_value={"at": time.time(), "err": "error"}):
        assert peers.driver(URL, 100, refresh=True) == ("buildbox", "error")


def test_lock_failure_skips_unlocked_writes_and_pings(net, gl_home, monkeypatch):
    """Lock acquisition failure still returns fetched boards with learned host, without unlocked writes or timer pings."""
    import greenlight

    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    monkeypatch.setattr(greenlight, "STATE", gl_home)
    disk_before = {"peers": {"buildbox": {
        "at": time.time() - 500.0, "host": "alpha-box", "peers": [], "peer_hosts": [], "rows": [],
    }}, "told": []}
    peers._write_cache(disk_before)
    before_events = len(greenlight.outbox_events())
    late_ok = {
        "at": time.time(), "host": "", "peers": ["devbox"], "peer_hosts": [],
        "incomplete": False, "rows": [], "tick_age": 10800,
    }
    with (mock.patch.object(peers.state_io, "file_lock", side_effect=OSError("lock denied")),
          mock.patch.object(peers, "fetch", return_value=late_ok)):
        res = peers.boards(refresh=True)
    assert res["buildbox"]["tick_age"] == 10800 and res["buildbox"]["host"] == "alpha-box"
    assert peers.read_cache() == disk_before
    assert len(greenlight.outbox_events()) == before_events


def test_malformed_local_cache_does_not_crash_rendering_or_refresh(net, gl_home, monkeypatch):
    """Malformed local cache values (unhashable err, oversized/nonfinite/bool timestamps) never crash."""
    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    monkeypatch.setattr(peers, "refresh_later", lambda: None)
    for bad_at in (10**400, float("nan"), float("inf"), True, "bad", None):
        assert peers._at({"at": bad_at}) == 0.0
    (gl_home / "peers-cache.json").write_text(json.dumps({
        "peers": {"buildbox": {"at": 10**400, "err": ["bad"]}},
    }))
    assert peers.board_lines() == ["(buildbox unreachable: its workspaces aren't listed)"]
    recovered = {"at": time.time(), "host": "alpha-box", "peers": [], "peer_hosts": [], "incomplete": False, "rows": []}
    with mock.patch.object(peers, "fetch", return_value=recovered):
        assert peers.boards(refresh=True)["buildbox"]["host"] == "alpha-box"


def test_fetch_distinguishes_remote_error_from_old_greenlight(net, gl_home, monkeypatch):
    """Non-zero remote dash.py crashes / missing script / missing python3 report err='error', not err='old'."""
    import fullsend

    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    monkeypatch.setattr(peers, "refresh_later", lambda: None)
    for rc, out, err in (
        (1, "", "Traceback (most recent call last):\n  File 'dash.py', line 1\nOSError: [Errno 28] No space left on device\n"),
        (2, "", "python3: can't open file '/srv/gl/.claude/skills/greenlight/scripts/dash.py': [Errno 2] No such file or directory\n"),
        (127, "", "env: python3: No such file or directory\n"),
        (1, "", "disk full\n"),
    ):
        cp = subprocess.CompletedProcess(["ssh"], rc, out, err)
        with mock.patch.object(peers.subprocess, "run", return_value=cp):
            got = peers.boards(refresh=True)["buildbox"]
        assert got["err"] == "error", (rc, err, got)
        lines = peers.board_lines()
        assert lines == ["(buildbox returned an error: its workspaces aren't listed)"]
        assert peers.driver(URL, 100, refresh=False) == ("buildbox", "error")
        assert "returned an error" in fullsend.peer_hold_reason("buildbox", "error")
        assert "older greenlight" not in fullsend.peer_hold_reason("buildbox", "error")

    # Genuine older greenlight CLI usage output still reports err='old'.
    for rc, out, err in (
        (2, "usage: dash.py ...\n", ""),
        (1, "", "dash: live data for the Greenlight left pane.\n    dash.py snapshot\n"),
    ):
        cp = subprocess.CompletedProcess(["ssh"], rc, out, err)
        with mock.patch.object(peers.subprocess, "run", return_value=cp):
            assert peers.fetch("buildbox")["err"] == "old"


def test_clock_rollback_both_sides_in_one_race(net, gl_home, monkeypatch):
    """Cover both sides of clock rollback: post-rollback replaces future disk, and delayed future fetch loses to healthy disk."""
    import greenlight

    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    monkeypatch.setattr(greenlight, "STATE", gl_home)

    now = time.time()
    future_ts = now + 3600.0
    # Side 1: future-dated entry on disk is replaced by a post-rollback healthy refresh.
    peers._write_cache({"peers": {"buildbox": {
        "at": future_ts, "host": "alpha-box", "peers": ["devbox"], "peer_hosts": [],
        "incomplete": False, "rows": [{**ROWS[0], "step": "future-disk", "full_send": ""}], "tick_age": 10800,
    }}, "told": []})
    healthy = {
        "at": now, "host": "alpha-box", "peers": ["devbox"], "peer_hosts": [],
        "incomplete": False, "rows": [{**ROWS[0], "step": "healthy", "full_send": ""}], "tick_age": 10,
    }
    with mock.patch.object(peers, "fetch", return_value=healthy):
        res = peers.boards(refresh=True)
    assert res["buildbox"]["rows"][0]["step"] == "healthy" and res["buildbox"]["tick_age"] == 10
    assert peers.read_cache()["peers"]["buildbox"]["rows"][0]["step"] == "healthy"

    # Side 2: delayed pre-rollback future-dated fetch arrives after the healthy post-rollback refresh and must lose.
    delayed_future = {
        "at": future_ts, "host": "alpha-box", "peers": ["devbox"], "peer_hosts": [],
        "incomplete": False, "rows": [{**ROWS[0], "step": "future-stale", "full_send": ""}], "tick_age": 10800,
    }
    before_events = len(greenlight.outbox_events())
    with mock.patch.object(peers, "fetch", return_value=delayed_future):
        res = peers.boards(refresh=True)
    assert res["buildbox"]["rows"][0]["step"] == "healthy" and res["buildbox"]["tick_age"] == 10
    assert peers.read_cache()["peers"]["buildbox"]["rows"][0]["step"] == "healthy"
    assert len(greenlight.outbox_events()) == before_events

    # Even when the post-rollback winner is an error without host, it still learns host from the delayed future fetch.
    peers._write_cache({"peers": {"buildbox": {"at": time.time(), "err": "timeout"}}, "told": []})
    with mock.patch.object(peers, "fetch", return_value=delayed_future):
        res = peers.boards(refresh=True)
    assert res["buildbox"]["err"] == "timeout" and res["buildbox"]["host"] == "alpha-box"
    assert peers.peer_hosts() == ["alpha-box"]
    assert len(greenlight.outbox_events()) == before_events

    # Corrupt prev_at == 0.0 is still replaced even if got is future-dated.
    best, is_fresh = peers._merge_peer({"at": 10**400, "err": "timeout"}, delayed_future, now=time.time())
    assert is_fresh and best["at"] == future_ts


def test_cache_write_enospc_does_not_repeat_timer_pings(net, gl_home, tmp_path, monkeypatch, capsys):
    """ENOSPC on .peers-cache.json.*.tmp suppresses unpersisted timer pings instead of repeating them; partial ping failures roll back."""
    import errno
    import greenlight

    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    monkeypatch.setattr(greenlight, "STATE", gl_home)
    (tmp_path / "board.json").write_text(json.dumps({
        "host": "buildbox", "rows": [], "full_send_incomplete": False, "tick_age": 10,
    }))
    assert peers.main(["boards", "--refresh", "--json"]) == 0
    capsys.readouterr()

    # Peer becomes late; inject ENOSPC only when opening .peers-cache.json.*.tmp while outbox remains writable.
    (tmp_path / "board.json").write_text(json.dumps({
        "host": "buildbox", "rows": [], "full_send_incomplete": False, "tick_age": 10800,
    }))
    real_open = os.open
    fail_cache_tmp = True

    def flaky_open(path, flags, *a, **kw):
        name = os.path.basename(os.fspath(path))
        if fail_cache_tmp and name.startswith(".peers-cache.json.") and name.endswith(".tmp"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_open(path, flags, *a, **kw)

    before_events = len(greenlight.outbox_events())
    with mock.patch("os.open", side_effect=flaky_open):
        for _ in range(2):
            assert peers.main(["boards", "--refresh", "--json"]) == 0
            out = json.loads(capsys.readouterr().out)
            assert out["buildbox"]["tick_age"] == 10800
        assert [e for e in greenlight.outbox_events()[before_events:] if e.get("key") == "@timer:buildbox"] == []

        # Restore space: the outage alerts once and stays recorded in told.
        fail_cache_tmp = False
        for _ in range(2):
            assert peers.main(["boards", "--refresh", "--json"]) == 0
            capsys.readouterr()

    timer_pings = [e for e in greenlight.outbox_events()[before_events:] if e.get("key") == "@timer:buildbox"]
    assert len(timer_pings) == 1
    assert peers.read_cache()["told"] == ["buildbox"]

    # Partial ping delivery failure rolls back told for the failed peer without duplicating the succeeded peer.
    (gl_home / "config.json").write_text(json.dumps({"peers": ["alpha-p", "beta-p"]}))
    peers._write_cache({"peers": {}, "told": []})
    real_ping = greenlight.ping
    fail_beta = True

    def partial_ping(*a, **kw):
        if fail_beta and kw.get("key") == "@timer:beta-p":
            raise RuntimeError("outbox unavailable")
        return real_ping(*a, **kw)

    def late_fetch(peer):
        return {"at": time.time(), "host": peer, "peers": ["devbox"], "peer_hosts": [],
                "incomplete": False, "rows": [], "tick_age": 10800}

    before_partial = len(greenlight.outbox_events())
    with mock.patch.object(peers, "fetch", side_effect=late_fetch), mock.patch.object(greenlight, "ping", side_effect=partial_ping):
        peers.boards(refresh=True)
        assert peers.read_cache()["told"] == ["alpha-p"]
        fail_beta = False
        peers.boards(refresh=True)
        assert peers.read_cache()["told"] == ["alpha-p", "beta-p"]
    new_keys = [e.get("key") for e in greenlight.outbox_events()[before_partial:] if str(e.get("key", "")).startswith("@timer:")]
    assert new_keys == ["@timer:alpha-p", "@timer:beta-p"]


def test_fetch_isolates_invalid_utf8_stderr_and_stdout(net, gl_home, tmp_path, capsys):
    """Non-UTF-8 bytes from a peer's stderr/stdout never raise UnicodeDecodeError or drop healthy peers."""
    bin_ssh = tmp_path / "bin" / "ssh"
    bin_ssh.write_text(
        "#!/usr/bin/env bash\n"
        'host=""\n'
        'while [ $# -gt 0 ]; do case "$1" in -o) shift 2;; *) host="$1"; shift; break;; esac; done\n'
        'case "$host" in\n'
        '  baderr) printf "\\377" >&2; exit 1;;\n'
        '  badunreach) printf "\\377" >&2; exit 255;;\n'
        '  badold) printf "\\377usage: dash.py ...\\n" >&2; exit 2;;\n'
        '  badbanner) printf "\\377" >&2; printf "\\377banner\\n"; cat "$BOARD_JSON"; exit 0;;\n'
        '  badjson) printf \'{"host":"bad","rows":[{"name":"\\377"}]}\\n\'; exit 0;;\n'
        '  *) cat "$BOARD_JSON"; exit 0;;\n'
        "esac\n"
    )
    bin_ssh.chmod(0o755)
    (gl_home / "config.json").write_text(json.dumps({
        "peers": ["baderr", "badunreach", "badold", "badbanner", "badjson", "buildbox"],
    }))
    assert peers.main(["boards", "--refresh", "--json"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["baderr"]["err"] == "error"
    assert got["badunreach"]["err"] == "unreachable"
    assert got["badold"]["err"] == "old"
    assert got["badjson"]["err"] == "old"
    assert [r["name"] for r in got["badbanner"]["rows"]] == ["far-fix", "far-other"]
    assert [r["name"] for r in got["buildbox"]["rows"]] == ["far-fix", "far-other"]


def test_timer_planning_isolates_malformed_cache_and_recovers_pending_state(net, gl_home, monkeypatch):
    """Malformed cached sibling tick_age/peers never crashes listings, and pending timer delivery recovers across crashes/ENOSPC."""
    import errno
    import greenlight

    monkeypatch.setattr(greenlight, "STATE", gl_home)
    (gl_home / "config.json").write_text(json.dumps({"peers": ["alpha-p", "beta-p"]}))
    now = time.time()
    # 1. Malformed cached sibling (string tick_age, non-list peers/peer_hosts) must not crash when another peer is late.
    peers._write_cache({"peers": {
        "alpha-p": {"at": now, "host": "alpha-p", "tick_age": "10", "peers": 123, "peer_hosts": 456, "rows": []},
    }, "told": []})
    late_beta = {"at": now + 1, "host": "beta-p", "peers": ["devbox"], "peer_hosts": [], "incomplete": False, "rows": [], "tick_age": 10800}
    before = len(greenlight.outbox_events())
    with mock.patch.object(peers, "fetch", return_value=late_beta):
        res = peers.boards(refresh=False)
    assert res["beta-p"]["tick_age"] == 10800
    assert len([e for e in greenlight.outbox_events()[before:] if e.get("key") == "@timer:beta-p"]) == 1

    # Unexpected exception inside _plan_ticks is also isolated from boards().
    with (mock.patch.object(peers, "_plan_ticks", side_effect=RuntimeError("boom")),
          mock.patch.object(peers, "fetch", return_value=late_beta)):
        assert peers.boards(refresh=True)["beta-p"]["tick_age"] == 10800

    # 2. Interrupted delivery (process exits after persisting pending, before ping) recovers and emits the alert next refresh.
    (gl_home / "config.json").write_text(json.dumps({"peers": ["beta-p"]}))
    peers._write_cache({"peers": {}, "told": [], "pending": {"beta-p": "deadbeef01"}})
    before = len(greenlight.outbox_events())
    with mock.patch.object(peers, "fetch", return_value=late_beta):
        peers.boards(refresh=True)
    assert len([e for e in greenlight.outbox_events()[before:] if e.get("key") == "@timer:beta-p"]) == 1
    assert peers.read_cache()["told"] == ["beta-p"] and "pending" not in peers.read_cache()

    # 3. Failed ping + failed post-delivery cache write leaves recoverable pending state (not permanent told) and alerts on recovery.
    peers._write_cache({"peers": {}, "told": []})
    writes = 0
    real_write = peers._write_cache

    def fail_second_write(c):
        nonlocal writes
        writes += 1
        if writes == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(c)

    before = len(greenlight.outbox_events())
    with (mock.patch.object(peers, "_write_cache", side_effect=fail_second_write),
          mock.patch.object(greenlight, "ping", side_effect=RuntimeError("outbox full")),
          mock.patch.object(peers, "fetch", return_value=late_beta)):
        peers.boards(refresh=True)
    disk_after_fail = peers.read_cache()
    assert disk_after_fail.get("told") == [] and "beta-p" in disk_after_fail.get("pending", {})
    assert [e for e in greenlight.outbox_events()[before:] if e.get("key") == "@timer:beta-p"] == []

    # Recovery refresh reconciles the undelivered pending token and delivers once.
    with mock.patch.object(peers, "fetch", return_value=late_beta):
        peers.boards(refresh=True)
    assert len([e for e in greenlight.outbox_events()[before:] if e.get("key") == "@timer:beta-p"]) == 1
    assert peers.read_cache()["told"] == ["beta-p"] and "pending" not in peers.read_cache()

    # 4. Successful ping + failed post-delivery cache write (ENOSPC on Phase 3) reconciles as delivered without duplicating.
    peers._write_cache({"peers": {}, "told": []})
    writes = 0
    before = len(greenlight.outbox_events())
    with (mock.patch.object(peers, "_write_cache", side_effect=fail_second_write),
          mock.patch.object(peers, "fetch", return_value=late_beta)):
        peers.boards(refresh=True)
    assert len([e for e in greenlight.outbox_events()[before:] if e.get("key") == "@timer:beta-p"]) == 1
    assert peers.read_cache().get("told") == [] and "beta-p" in peers.read_cache().get("pending", {})

    with mock.patch.object(peers, "fetch", return_value=late_beta):
        peers.boards(refresh=True)
    assert len([e for e in greenlight.outbox_events()[before:] if e.get("key") == "@timer:beta-p"]) == 1
    assert peers.read_cache()["told"] == ["beta-p"] and "pending" not in peers.read_cache()

    # 5. Interrupted resolve (crash before greenlight.resolve) preserves told so the next refresh still resolves @timer:beta-p.
    healthy_beta = {**late_beta, "at": time.time(), "tick_age": 10}
    before = len(greenlight.outbox_events())
    with (mock.patch.object(greenlight, "resolve", side_effect=RuntimeError("interrupted")),
          mock.patch.object(peers, "fetch", return_value=healthy_beta)):
        peers.boards(refresh=True)
    assert peers.read_cache()["told"] == ["beta-p"]
    with mock.patch.object(peers, "fetch", return_value=healthy_beta):
        peers.boards(refresh=True)
    assert [e for e in greenlight.outbox_events()[before:] if e.get("resolve") == "@timer:beta-p"]
    assert peers.read_cache()["told"] == []

    # 6. Successful resolve + failed Phase 3 cache write (late -> healthy -> Phase 3 ENOSPC -> late again) still alerts on new outage.
    with mock.patch.object(peers, "fetch", return_value={**late_beta, "at": time.time()}):
        peers.boards(refresh=True)
    assert peers.read_cache()["told"] == ["beta-p"]
    writes = 0
    with (mock.patch.object(peers, "_write_cache", side_effect=fail_second_write),
          mock.patch.object(peers, "fetch", return_value={**healthy_beta, "at": time.time()})):
        peers.boards(refresh=True)
    assert peers.read_cache()["told"] == ["beta-p"] and peers.read_cache()["pending"] == {"beta-p": "resolve"}
    before = len(greenlight.outbox_events())
    with mock.patch.object(peers, "fetch", return_value={**late_beta, "at": time.time()}):
        peers.boards(refresh=True)
    assert len([e for e in greenlight.outbox_events()[before:] if e.get("key") == "@timer:beta-p"]) == 1
    assert peers.read_cache()["told"] == ["beta-p"] and "pending" not in peers.read_cache()

    # 7. Outbox failure after decisions.asked() leaves an undelivered open decision; healthy recovery retires it cleanly.
    import decisions
    greenlight.resolve("@timer:beta-p", "reset")
    peers._write_cache({"peers": {}, "told": []})
    before = len(greenlight.outbox_events())
    with (mock.patch.object(greenlight, "outbox", side_effect=OSError(errno.ENOSPC, "outbox full")),
          mock.patch.object(peers, "fetch", return_value={**late_beta, "at": time.time()})):
        peers.boards(refresh=True)
    open_timer = [r for r in decisions.load() if r.get("key") == "@timer:beta-p" and decisions.is_open(r)]
    assert len(open_timer) == 1
    assert [e for e in greenlight.outbox_events()[before:] if e.get("key") == "@timer:beta-p"] == []
    assert peers.read_cache().get("told") == [] and "beta-p" in peers.read_cache().get("pending", {})

    # Healthy refresh retires the undelivered open decision (even if Phase 3 cache write fails, a subsequent outage still alerts).
    writes = 0
    with (mock.patch.object(peers, "_write_cache", side_effect=fail_second_write),
          mock.patch.object(peers, "fetch", return_value={**healthy_beta, "at": time.time()})):
        peers.boards(refresh=True)
    assert [r for r in decisions.load() if r.get("key") == "@timer:beta-p" and decisions.is_open(r)] == []
    before = len(greenlight.outbox_events())
    with mock.patch.object(peers, "fetch", return_value={**late_beta, "at": time.time()}):
        peers.boards(refresh=True)
    assert len([e for e in greenlight.outbox_events()[before:] if e.get("key") == "@timer:beta-p"]) == 1
    assert peers.read_cache()["told"] == ["beta-p"] and "pending" not in peers.read_cache()

    # 8. Retry crash before decisions.asked() and _told_by_another() suppression never orphan an undelivered open decision.
    greenlight.resolve("@timer:beta-p", "reset")
    peers._write_cache({"peers": {}, "told": []})
    with (mock.patch.object(greenlight, "outbox", side_effect=OSError(errno.ENOSPC, "outbox full")),
          mock.patch.object(peers, "fetch", return_value={**late_beta, "at": time.time()})):
        peers.boards(refresh=True)
    tok1 = peers.read_cache()["pending"]["beta-p"]
    # Retry crashes before decisions.asked(), replacing pending token with tok2.
    with (mock.patch.object(greenlight, "ping", side_effect=RuntimeError("interrupted")),
          mock.patch.object(peers, "fetch", return_value={**late_beta, "at": time.time()})):
        peers.boards(refresh=True)
    assert peers.read_cache()["pending"]["beta-p"] != tok1
    # Subsequent healthy refresh still finds and retires the original undelivered open decision (tok1).
    with mock.patch.object(peers, "fetch", return_value={**healthy_beta, "at": time.time()}):
        peers.boards(refresh=True)
    assert [r for r in decisions.load() if r.get("key") == "@timer:beta-p" and decisions.is_open(r)] == []
    assert peers.read_cache()["told"] == [] and "pending" not in peers.read_cache()

    # Same undelivered open decision retired when another earlier-sorting healthy host takes over (_told_by_another).
    (gl_home / "config.json").write_text(json.dumps({"peers": ["alpha-p", "beta-p"]}))
    peers._write_cache({"peers": {}, "told": []})
    with (mock.patch.object(greenlight, "outbox", side_effect=OSError(errno.ENOSPC, "outbox full")),
          mock.patch.object(peers, "fetch", side_effect=lambda p: (
              {**late_beta, "at": time.time()} if p == "beta-p"
              else {"at": time.time(), "host": "alpha-p", "peers": [], "peer_hosts": [], "rows": [], "tick_age": 10}
          ))):
        peers.boards(refresh=True)
    assert len([r for r in decisions.load() if r.get("key") == "@timer:beta-p" and decisions.is_open(r)]) == 1
    with mock.patch.object(peers, "fetch", side_effect=lambda p: (
        {**late_beta, "at": time.time()} if p == "beta-p"
        else {"at": time.time(), "host": "alpha-p", "peers": ["beta-p"], "peer_hosts": [], "rows": [], "tick_age": 10}
    )):
        peers.boards(refresh=True)
    assert [r for r in decisions.load() if r.get("key") == "@timer:beta-p" and decisions.is_open(r)] == []
    assert "pending" not in peers.read_cache()

    # 9. Interrupted resolve followed immediately by a new late outage finishes the overdue resolve and emits a new alert.
    (gl_home / "config.json").write_text(json.dumps({"peers": ["beta-p"]}))
    peers._write_cache({"peers": {}, "told": []})
    with mock.patch.object(peers, "fetch", return_value={**late_beta, "at": time.time()}):
        peers.boards(refresh=True)
    with (mock.patch.object(greenlight, "resolve", side_effect=RuntimeError("interrupted")),
          mock.patch.object(peers, "fetch", return_value={**healthy_beta, "at": time.time()})):
        peers.boards(refresh=True)
    assert peers.read_cache()["told"] == ["beta-p"] and peers.read_cache()["pending"] == {"beta-p": "resolve"}
    before = len(greenlight.outbox_events())
    with mock.patch.object(peers, "fetch", return_value={**late_beta, "at": time.time()}):
        peers.boards(refresh=True)
    new_ev = greenlight.outbox_events()[before:]
    assert any(e.get("resolve") == "@timer:beta-p" for e in new_ev)
    assert len([e for e in new_ev if e.get("key") == "@timer:beta-p" and "text" in e]) == 1
    assert peers.read_cache()["told"] == ["beta-p"] and "pending" not in peers.read_cache()


def test_monotonic_merge_survives_short_rollback_catchup(net, gl_home, monkeypatch):
    """Short clock rollback followed by wall-clock catch-up keeps the newer healthy refresh and emits zero timer alerts."""
    import greenlight

    (gl_home / "config.json").write_text(json.dumps({"peers": ["buildbox"]}))
    monkeypatch.setattr(greenlight, "STATE", gl_home)
    monkeypatch.setattr(peers, "_boot_id", lambda: "boot-1")

    healthy = {
        "at": 1000.2, "boot": "boot-1", "mono_ns": 200, "host": "buildbox", "peers": ["devbox"], "peer_hosts": [],
        "incomplete": False, "rows": [{**ROWS[0], "step": "healthy", "full_send": ""}], "tick_age": 10,
    }
    delayed_pre_rollback = {
        "at": 1003.0, "boot": "boot-1", "mono_ns": 100, "host": "buildbox", "peers": ["devbox"], "peer_hosts": [],
        "incomplete": False, "rows": [{**ROWS[0], "step": "future-inflight", "full_send": ""}], "tick_age": 10800,
    }
    peers._write_cache({"peers": {"buildbox": healthy}, "told": []})
    before_events = len(greenlight.outbox_events())
    with (mock.patch.object(peers.time, "time", return_value=1003.5),
          mock.patch.object(peers.time, "monotonic_ns", return_value=300),
          mock.patch.object(peers, "fetch", return_value=delayed_pre_rollback)):
        res = peers.boards(refresh=True)
    assert res["buildbox"]["rows"][0]["step"] == "healthy" and res["buildbox"]["tick_age"] == 10
    assert peers.read_cache()["peers"]["buildbox"]["rows"][0]["step"] == "healthy"
    assert peers.read_cache().get("told", []) == []
    assert len(greenlight.outbox_events()) == before_events

    # Post-rollback refresh (mono_ns=200) beats a pre-rollback disk entry (mono_ns=100) even after catch-up.
    best, is_fresh = peers._merge_peer(delayed_pre_rollback, healthy, now=1003.5, mono_now=300, boot="boot-1")
    assert is_fresh and best["rows"][0]["step"] == "healthy"

    # Delayed pre-rollback success still lends its learned host to a newer hostless error after catch-up.
    newer_err = {"at": 1000.2, "boot": "boot-1", "mono_ns": 200, "err": "timeout"}
    best, is_fresh = peers._merge_peer(newer_err, delayed_pre_rollback, now=1003.5, mono_now=300, boot="boot-1")
    assert not is_fresh and best["err"] == "timeout" and best["host"] == "buildbox"


def test_monotonic_merge_handles_reboots_corrupt_and_asymmetric_stamps():
    """Reboots and corrupt stamps yield to valid current-boot entries, while unstamped legacy/mixed entries merge symmetrically."""
    healthy = {"at": 1000.2, "boot": "boot-1", "mono_ns": 200, "host": "buildbox", "rows": [{"step": "healthy"}]}
    older = {"at": 1003.0, "boot": "boot-1", "mono_ns": 100, "host": "buildbox", "rows": [{"step": "older"}]}

    # Reboot (different boot id) and corrupt/future monotonic stamps yield to a valid current-boot fetch.
    for stale_prev in (
        {**older, "boot": "boot-0", "mono_ns": 999_999_999},
        {**older, "boot": "boot-1", "mono_ns": 500},
        {**older, "boot": "boot-1", "mono_ns": -1},
        {**older, "boot": "boot-1", "mono_ns": True},
        {**older, "boot": "boot-1", "mono_ns": 10**25},
        {**older, "boot": "", "mono_ns": 100},
    ):
        best, is_fresh = peers._merge_peer(stale_prev, healthy, now=1003.5, mono_now=300, boot="boot-1")
        assert is_fresh and best["rows"][0]["step"] == "healthy", stale_prev

    # Corrupt/wrong-boot got entry never overwrites a valid current-boot prev entry.
    for bad_got in (
        {**older, "boot": "boot-0", "mono_ns": 250},
        {**older, "boot": "boot-1", "mono_ns": 500},
        {**older, "boot": "boot-1", "mono_ns": "bad"},
    ):
        best, is_fresh = peers._merge_peer(healthy, bad_got, now=1003.5, mono_now=300, boot="boot-1")
        assert not is_fresh and best["rows"][0]["step"] == "healthy", bad_got

    # Asymmetric stamped vs unstamped entries (e.g., mixed upgrade or transient boot-id miss) preserve wall-clock order symmetrically.
    newer_unstamped = {"at": 1001.0, "host": "buildbox", "rows": [{"step": "newer-unstamped"}]}
    older_stamped = {"at": 1000.0, "boot": "boot-1", "mono_ns": 100, "host": "buildbox", "rows": [{"step": "older-stamped"}]}
    best_a, fresh_a = peers._merge_peer(newer_unstamped, older_stamped, now=1002.0, mono_now=300, boot="boot-1")
    best_b, fresh_b = peers._merge_peer(older_stamped, newer_unstamped, now=1002.0, mono_now=300, boot="boot-1")
    assert not fresh_a and best_a["rows"][0]["step"] == "newer-unstamped"
    assert fresh_b and best_b["rows"][0]["step"] == "newer-unstamped"

    # Future-dated unstamped legacy cache still yields to a non-future stamped fetch.
    future_unstamped = {"at": 1005.0, "host": "buildbox", "rows": [{"step": "future-legacy"}]}
    best, is_fresh = peers._merge_peer(future_unstamped, healthy, now=1003.5, mono_now=300, boot="boot-1")
    assert is_fresh and best["rows"][0]["step"] == "healthy"

    # Unavailable boot id ("") falls back cleanly to wall-clock comparison without treating "" == "" as same boot.
    best, is_fresh = peers._merge_peer(healthy, older, now=1003.5, mono_now=300, boot="")
    assert is_fresh and best["rows"][0]["step"] == "older"


def test_fetch_stamps_boot_and_mono_ns(net, gl_home, tmp_path, monkeypatch):
    """Real fetch() stamps boot and mono_ns on success and failure and ignores spoofed remote fields."""
    monkeypatch.setattr(peers, "_boot_id", lambda: "boot-1")
    (tmp_path / "board.json").write_text(json.dumps({
        "host": "buildbox", "rows": ROWS, "boot": "spoof", "mono_ns": 10**20,
    }))
    fetched_ok = peers.fetch("buildbox")
    assert fetched_ok["boot"] == "boot-1" and isinstance(fetched_ok["mono_ns"], int) and fetched_ok["mono_ns"] < 10**20
    for failing_peer in ("down", "old"):
        fetched_err = peers.fetch(failing_peer)
        assert fetched_err["boot"] == "boot-1" and isinstance(fetched_err["mono_ns"], int)


def test_boot_id_darwin_bootsessionuuid_and_no_empty_cache(monkeypatch):
    """_boot_id() reads macOS kern.bootsessionuuid when /proc boot_id is absent and never caches transient empty results."""
    import ctypes

    def fake_sysctl(name, buf, size_ptr, newp, newlen):
        assert name == b"kern.bootsessionuuid"
        raw = b"11111111-2222-3333-4444-555555555555\x00"
        ctypes.memmove(buf, raw, len(raw))
        return 0

    fake_lib = mock.Mock()
    fake_lib.sysctlbyname = mock.Mock(side_effect=fake_sysctl)
    monkeypatch.setattr(peers, "_BOOT_ID", None)
    with (mock.patch.object(peers.Path, "read_text", side_effect=FileNotFoundError),
          mock.patch.object(peers.sys, "platform", "darwin"),
          mock.patch.object(ctypes, "CDLL", side_effect=OSError("transient"))):
        assert peers._boot_id() == ""
    # Transient failure must not be cached: subsequent call succeeds and caches the UUID.
    with (mock.patch.object(peers.Path, "read_text", side_effect=FileNotFoundError),
          mock.patch.object(peers.sys, "platform", "darwin"),
          mock.patch.object(ctypes, "CDLL", return_value=fake_lib)):
        assert peers._boot_id() == "11111111-2222-3333-4444-555555555555"
        assert peers._boot_id() == "11111111-2222-3333-4444-555555555555"
    assert fake_lib.sysctlbyname.call_count == 1
