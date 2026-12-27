"""GitHub's used-up GraphQL allowance: remembered until its reset, across processes, and what waits meanwhile.

`gh` is a stand-in program on the PATH that answers as GitHub did on 2026-12-24: two GraphQL counters with their own
resets, a request landing on either, and a refusal sent as HTTP 200 with an error in the body.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

import cleanup
import greenlight
import microtick
import orchestrate
from _gl import forge_limit
from _gl import proc as _proc
from orch import briefs

REFUSED = "GraphQL: API rate limit already exceeded for user ID 1."
GH = '''#!{python}
import json, sys
from pathlib import Path
here = Path(__file__).parent
args = sys.argv[1:]
with open(here / "calls", "a") as fh:
    fh.write(json.dumps(args) + "\\n")
plan = json.loads((here / "plan").read_text())
if "-i" in args:  # which counter answers: the next of `probes`, the last one from then on
    left, reset = plan["probes"][0]
    plan["probes"] = plan["probes"][1:] or plan["probes"]
    (here / "plan").write_text(json.dumps(plan))
    print(f"HTTP/2.0 200 OK\\nX-Ratelimit-Limit: 5000\\nX-Ratelimit-Remaining: {{left}}\\nX-Ratelimit-Reset: {{reset}}\\n")
    print('{{"errors":[{{"type":"RATE_LIMIT"}}]}}' if left == 0 else '{{"data":{{}}}}')
    sys.exit(left == 0)
if plan["refuse"] and (args[0] == "pr" or "graphql" in args):
    sys.exit("{refused}")
print("[]")
'''


class Gh:
    def __init__(self, d: Path) -> None:
        self.d = d
        (d / "gh").write_text(GH.format(python=sys.executable, refused=REFUSED))
        (d / "gh").chmod(0o755)
        self.plan(refuse=False)

    def plan(self, *, refuse: bool, probes=((0, 0),)) -> None:
        (self.d / "plan").write_text(json.dumps({"refuse": refuse, "probes": [list(p) for p in probes]}))

    def calls(self) -> list[list[str]]:
        f = self.d / "calls"
        out = [json.loads(ln) for ln in f.read_text().splitlines()] if f.exists() else []
        f.unlink(missing_ok=True)
        return out


@pytest.fixture
def gh(gl_home, tmp_path, monkeypatch) -> Gh:
    d = tmp_path / "bin"
    d.mkdir()
    monkeypatch.setenv("PATH", f"{d}:/usr/bin:/bin")
    monkeypatch.delenv("GH_HOST", raising=False)
    return Gh(d)


def _hold(home: Path, reset: float, until: float | None = None, host: str = "github.com") -> None:
    (home / forge_limit.FILE).write_text(json.dumps({host: {"until": until or reset, "reset": reset}}))


def _refused(cmd: list[str]) -> RuntimeError:
    with pytest.raises(RuntimeError) as e:
        greenlight.run(cmd)
    assert e.value._gl_class == "rate_limit"  # type: ignore[attr-defined]
    return e.value


@pytest.mark.parametrize(("cmd", "host"), [
    (["gh", "pr", "list", "-R", "o/r"], "github.com"),
    (["/opt/bin/gh", "issue", "view", "3"], "github.com"),
    (["gh", "pr", "view", "3", "-R", "git.acme.dev/o/r"], "git.acme.dev"),
    (["gh", "api", "graphql", "-f", "query={viewer{login}}"], "github.com"),
    (["gh", "api", "--hostname", "git.acme.dev", "graphql"], "git.acme.dev"),
    (["gh", "api", "repos/o/graphql/pulls/3"], None),  # REST has its own allowance
    (["gh", "run", "list"], None),
    (["glab", "mr", "list"], None),
    (["git", "fetch"], None),
])
def test_which_commands_spend_the_graphql_allowance(monkeypatch, cmd, host):
    monkeypatch.delenv("GH_HOST", raising=False)
    assert forge_limit.graphql_host(cmd) == host


def test_a_refusal_is_remembered_until_the_reset_of_the_counter_that_refused(gh):
    reset = int(time.time()) + 300
    # the first probe lands on the other counter, which has points left and a reset that isn't ours
    gh.plan(refuse=True, probes=[(1250, reset - 200), (0, reset)])
    _refused(["gh", "pr", "list", "-R", "o/r"])
    assert [c[0] for c in gh.calls()] == ["pr", "api", "api"]
    assert forge_limit.held() == {"until": reset, "reset": reset}

    e = _refused(["gh", "pr", "view", "3", "-R", "o/r"])
    assert forge_limit.clock(reset) in str(e._gl_err)  # type: ignore[attr-defined]
    _refused(["gh", "api", "graphql", "-f", "query={viewer{login}}"])
    assert gh.calls() == []  # nothing was sent

    # another process knows it too
    p = subprocess.run([sys.executable, "-c", "import greenlight; greenlight.run(['gh', 'pr', 'list'])"],
                       capture_output=True, text=True, cwd=Path(greenlight.__file__).parent, check=False)
    assert p.returncode and "not sent" in p.stderr and gh.calls() == []

    # REST and another server still answer
    gh.plan(refuse=False)
    assert greenlight.run(["gh", "api", "repos/o/r/pulls/3"]) and greenlight.run(["gh", "pr", "list", "-R", "git.acme.dev/o/r"])
    assert len(gh.calls()) == 2


def test_the_hold_ends_at_the_reset_and_is_rechecked_every_ten_minutes(gh, gl_home):
    now = int(time.time())
    gh.plan(refuse=True, probes=[(0, now + 3000)])
    _refused(["gh", "pr", "list"])
    hold = forge_limit.held()
    assert hold and hold["reset"] == now + 3000 and now + 590 <= hold["until"] <= now + 610
    assert forge_limit.held(now=hold["until"]) is None  # one call goes out: an account switch frees us early
    _hold(gl_home, reset=now - 1)
    gh.plan(refuse=False)
    assert forge_limit.held() is None and greenlight.run(["gh", "pr", "list"])


@pytest.mark.parametrize("probes", [[(1250, 9_999_999_999)], [(0, 0)], [(0, 9_999_999_999)]])
def test_no_believable_reset_holds_nothing(gh, probes):
    gh.plan(refuse=True, probes=probes)
    _refused(["gh", "pr", "list"])
    assert forge_limit.held() is None
    gh.calls()
    _refused(["gh", "pr", "list"])
    assert gh.calls()[0] == ["pr", "list"]  # asked again, as before


@pytest.mark.parametrize("text", ["", "[]", "{", '{"github.com": 3}', '{"github.com": {"until": "x", "reset": 1}}',
                                  '{"github.com": {"until": 9e12, "reset": 9e12}}'])
def test_a_damaged_file_holds_nothing(gl_home, text):
    (gl_home / forge_limit.FILE).write_text(text)
    assert forge_limit.held() is None


def test_the_footer_says_when_it_resets(gl_home):
    reset = time.time() + 300
    e = greenlight._cmd_error("gh pr list: x", tool="gh", msg_class="rate_limit")
    _hold(gl_home, reset)
    assert forge_limit.clock(reset) in greenlight.scan_failure(e)["fix"]


def test_the_probe_asks_the_server_that_refused(gh, monkeypatch):
    """`GH_HOST` points gh at another server, so a probe of github.com has to name it."""
    monkeypatch.setenv("GH_HOST", "git.acme.dev")
    reset = int(time.time()) + 300
    gh.plan(refuse=True, probes=[(0, reset)])
    _refused(["gh", "api", "--hostname", "github.com", "graphql"])
    assert gh.calls()[1][:3] == ["api", "--hostname", "github.com"] and forge_limit.held()


def test_a_hold_that_appears_before_the_send_stops_it(gh, gl_home):
    """A worker that waited for its turn sees what another worker learned meanwhile."""
    def slot(*_a, **_k):
        _hold(gl_home, time.time() + 300)
        return contextlib.nullcontext()

    with pytest.raises(RuntimeError, match="not sent"):
        _proc.run_with_retries(["gh", "pr", "list"], slot_cm=slot)
    assert gh.calls() == []


# ---- what waits instead of failing


def _rows(home: Path, tmp_path: Path) -> dict[str, str]:
    out = {}
    for name, forge in (("hub", "github"), ("lab", "gitlab")):
        d = tmp_path / name
        d.mkdir()
        (d / ".git").write_text("gitdir: elsewhere\n")
        out[name] = str(d.resolve())
    rows = [{"path": out["hub"], "forge": "github", "project": "o/r", "mr": {"iid": 3, "forge": "github"},
             "next": {"step": "ci_green", "owner": "ci"}},
            {"path": out["lab"], "forge": "gitlab", "project": "o/l", "mr": {"iid": 4}, "next": {"step": "ci_green", "owner": "ci"}}]
    (home / "last.json").write_text(json.dumps({"rows": rows}))
    return out


def test_micro_ticks_of_github_workspaces_wait_and_none_is_lost(gl_home, tmp_path):
    ws, now, ran = _rows(gl_home, tmp_path), time.time(), []
    until = now + 600
    _hold(gl_home, reset=until)
    for p in ws.values():
        microtick.enqueue(p, "ci", now=now - 60)

    def runner(path, _timeout):
        ran.append(path)
        return 0

    for t in (now, now + 60, now + 120, now + 180, now + 240):  # more passes than MAX_FAILURES
        microtick.run_due(t, runner)
    assert ran == [ws["lab"]]
    waiting = next(e for e in microtick.entries() if e["path"] == ws["hub"])
    assert waiting["pending"] and waiting["due"] == until and not waiting.get("failures")
    microtick.enqueue(ws["hub"], "agent_done", now=now + 300, immediate=True)  # a new trigger doesn't jump the wait
    microtick.run_due(now + 300, runner)
    assert ran == [ws["lab"]]
    microtick.run_due(until + 1, runner)
    assert ran == [ws["lab"], ws["hub"]]


def test_each_github_server_has_its_own_wait(gl_home, tmp_path, monkeypatch):
    ws, now, ran = _rows(gl_home, tmp_path), time.time(), []
    data = json.loads((gl_home / "last.json").read_text())
    data["rows"][0]["mr"] = None  # no PR yet: the project says which server
    (gl_home / "last.json").write_text(json.dumps(data))
    monkeypatch.setitem(greenlight.PROJECT_HOST, "o/r", "git.acme.dev")
    microtick.enqueue(ws["hub"], "ci", now=now - 60)
    _hold(gl_home, reset=now + 600, host="git.acme.dev")
    microtick.run_due(now, lambda path, _t: ran.append(path) or 0)
    assert ran == []
    _hold(gl_home, reset=now + 1200)  # only github.com is used up now: the company's server still answers
    microtick.run_due(now + 601, lambda path, _t: ran.append(path) or 0)
    assert ran == [ws["hub"]]


def test_the_poll_asks_github_nothing_and_forgets_nothing(gl_home, tmp_path):
    ws, asked = _rows(gl_home, tmp_path), []
    _hold(gl_home, reset=time.time() + 600)
    rows = {r["path"]: r for r in microtick.scanned_rows()}

    def settled(r):
        asked.append(r["path"])

    out, fired = microtick._ci_edges(rows, {"ci": {ws["hub"]: "sha1"}}, settled)
    assert asked == [ws["lab"]] and out == [] and fired == {ws["hub"]: "sha1"}


def test_the_summary_hides_only_githubs_refusals(gl_home):
    phases = {"scan": {"ok": False, "out": "gh pr list: API rate limit exceeded for user ID 1"},
              "adopt": {"ok": False, "out": "GitLab rate limited: 429 Too Many Requests"}}
    text = briefs.format_show({"limited": True, "skipped": "GitHub", "phases": phases}, state_dir=gl_home, owners=[])
    assert "scan failed" not in text and "adopt failed: GitLab rate limited" in text


def test_a_scheduled_tick_waits_and_a_micro_tick_asks_to_be_kept(gl_home, monkeypatch, capsys):
    reset = time.time() + 600

    def scan(tool: str, err: str) -> tuple[int, str]:
        e = greenlight._cmd_error(f"{tool} x: {err}", tool=tool, msg_class="rate_limit", err=err)
        return 1, greenlight.scan_cause(e, greenlight.scan_failure(e))

    refused = "API rate limit exceeded for this account"
    monkeypatch.setattr(orchestrate, "phase_auth", list)
    monkeypatch.setattr(orchestrate, "script", lambda *a, **k: scan("gh", refused))
    monkeypatch.setattr(sys, "argv", ["orchestrate.py", "tick"])

    with pytest.raises(SystemExit) as e:  # no reset known: a failure, as before
        orchestrate.main()
    assert e.value.code == 1 and "nothing dispatched" in capsys.readouterr().out

    _hold(gl_home, reset)
    with pytest.raises(SystemExit) as e:
        orchestrate.main()
    out = capsys.readouterr().out
    assert not e.value.code and f"skipped: GitHub's hourly limit is used up until {forge_limit.clock(reset)}" in out
    assert "ERROR" not in out and "failed" not in out

    monkeypatch.setattr(sys, "argv", ["orchestrate.py", "tick", "--workspace", "/w/x"])
    with pytest.raises(SystemExit) as e:
        orchestrate.main()
    assert e.value.code == microtick.LOCK_BUSY

    # GitLab's limit while GitHub's is used up: a failure that backs off, not a wait for GitHub
    monkeypatch.setattr(orchestrate, "script", lambda *a, **k: scan("glab", "429 Too Many Requests"))
    with pytest.raises(SystemExit) as e:
        orchestrate.main()
    assert e.value.code == 1

    monkeypatch.setattr(orchestrate, "script", lambda *a, **k: (1, "KeyError: 'rows'"))  # another failure is still one
    with pytest.raises(SystemExit) as e:
        orchestrate.main()
    assert e.value.code == 1


# ---- cleanup: one query for every workspace


def _pr(n: int, branch: str, state: str = "MERGED", login: str = "gh-me") -> dict:
    return {"number": n, "state": state, "headRefOid": f"h{n}", "headRefName": branch, "author": {"login": login},
            "mergedAt": "2026-01-01T00:00:00Z" if state == "MERGED" else None, "closedAt": None, "isCrossRepository": False,
            "baseRefName": "main"}


def _gh_repo() -> cleanup.Repo:
    r = cleanup.Repo.__new__(cleanup.Repo)
    r.path, r.error, r.host, r.project, r.base, r.default = "/r", None, "github.com", "octo/app", "origin/main", "main"
    return r


def _world(prs: list[dict], sent: list[list[str]], fail: bool = False):
    def run(cmd, cwd=None, timeout=60, check=True):
        def ok(out):
            return subprocess.CompletedProcess(cmd, 0, out if isinstance(out, str) else json.dumps(out), "")

        if cmd[0] == "git":
            return ok(f"refs/heads/up-{cmd[4].split('.')[1]}" if cmd[3] == "config" and "renamed" in cmd[4] else "")
        sent.append(cmd)
        if cmd[1:3] == ["api", "user"]:
            return ok({"login": "gh-me"})
        if cmd[1:3] == ["api", "graphql"]:
            if fail:
                raise RuntimeError("502")
            named = dict(a.split("=", 1) for a in cmd if "=" in a and a[0] == "b" and a[1].isdigit())
            return ok({"data": {"repository": {k: {"nodes": [p for p in prs if p["headRefName"] == b]} for k, b in named.items()}}})
        if cmd[1:3] == ["pr", "view"]:
            p = next(p for p in prs if str(p["number"]) == cmd[3])
            return ok({**p, "latestReviews": [{"author": {"login": "gh-me"}, "state": "APPROVED"}]})
        if cmd[1:3] == ["pr", "list"]:
            return ok([{**p, "latestReviews": []} for p in prs if p["headRefName"] == cmd[cmd.index("--head") + 1]])
        raise AssertionError(cmd)
    return run


def _found(prs, wts, fail=False):
    """What scan() hands evaluate() for each workspace, and the gh calls it took."""
    sent: list[list[str]] = []
    repo, got = _gh_repo(), {}
    with mock.patch.object(cleanup, "run", side_effect=_world(prs, sent, fail)), mock.patch.object(cleanup.os.path, "isdir", return_value=True):
        cleanup._prefetch(wts, {"r": repo})
        for w in wts:
            branch = w["branch"].removeprefix("refs/heads/")
            got[branch] = [(m["iid"], m["state"], m["sha"]) for m in
                           repo.mrs(cleanup._lookup_branch(w["path"], branch, repo)[0], [w["linkedPR"]] if w.get("linkedPR") else [])]
    return got, sent


def _wt(branch: str, linked: int | None = None) -> dict:
    return {"id": branch, "repoId": "r", "path": f"/w/{branch}", "branch": f"refs/heads/{branch}", "linkedPR": linked}


def test_cleanup_reads_every_workspaces_prs_in_one_query():
    prs = [_pr(n, f"w{n}") for n in range(1, 41)] + [_pr(90, "up-renamed"), _pr(91, "w1", "CLOSED")]
    wts = [_wt(f"w{n}", linked=n) for n in range(1, 41)] + [_wt("renamed"), _wt("no-pr")]
    got, sent = _found(prs, wts)
    assert [c[1:3] for c in sent] == [["api", "graphql"]]  # it was a `pr view` and a `pr list` for each of the 42
    assert got["w1"] == [(91, "closed", "h91"), (1, "merged", "h1")] and got["w40"] == [(40, "merged", "h40")]
    assert got["renamed"] == [(90, "merged", "h90")] and got["no-pr"] == []
    asked_alone, _ = _found(prs, wts, fail=True)
    assert asked_alone == got  # the same answer as asking for each


def test_a_worktree_git_cannot_read_costs_only_its_own_lookup():
    sent: list[list[str]] = []
    repo, real = _gh_repo(), _world([_pr(1, "w1")], sent)

    def run(cmd, **kw):
        if cmd[0] == "git" and cmd[2] == "/w/sick":
            raise subprocess.TimeoutExpired("git", 60)
        return real(cmd, **kw)

    with mock.patch.object(cleanup, "run", side_effect=run), mock.patch.object(cleanup.os.path, "isdir", return_value=True):
        cleanup._prefetch([_wt("sick"), _wt("w1")], {"r": repo})
        assert [m["iid"] for m in repo.mrs("w1")] == [1] and len(sent) == 1


def test_cleanup_splits_more_than_fifty_branches():
    wts = [_wt(f"w{n}") for n in range(120)]
    got, sent = _found([_pr(119, "w119")], wts)
    assert len(sent) == 3 and got["w119"] == [(119, "merged", "h119")]


def test_cleanup_reads_my_review_only_on_someone_elses_open_pr():
    prs = [_pr(1, "mine", "OPEN"), _pr(2, "theirs", "OPEN", login="al"), _pr(3, "ghost", "OPEN") | {"author": None}]
    got, sent = _found(prs, [_wt("mine"), _wt("theirs"), _wt("ghost")])
    assert got == {"mine": [(1, "open", "h1")], "theirs": [(2, "approved by me", "h2")], "ghost": [(3, "approved by me", "h3")]}
    assert [c[3] for c in sent if c[1:3] == ["pr", "view"]] == ["2", "3"]


def test_cleanup_asks_for_a_pr_the_query_did_not_cover():
    got, sent = _found([_pr(7, "al-fix")], [_wt("mr-7", linked=7)])
    assert got == {"mr-7": [(7, "merged", "h7")]} and sent[-1][1:4] == ["pr", "view", "7"]


def test_cleanup_prefetch_skips_seeded_and_prechecked_workspaces(gl_home, monkeypatch):
    """_prefetch does not query GitHub for workspaces _seeded_mrs or _precheck_worktree already answers."""
    now = time.time()
    rows = [
        {"path": "/w/open-1", "project": "octo/app", "forge": "github", "branch": "open-1",
         "next": {"step": "ci_green", "owner": "agent"},
         "mr": {"iid": 1, "state": "opened", "role": "author", "sha": "h1", "target_branch": "main"}},
        {"path": "/w/just-merged", "project": "octo/app", "forge": "github", "branch": "just-merged",
         "next": {"step": "merge", "owner": "greenlight"},
         "mr": {"iid": 2, "state": "opened", "role": "author", "sha": "h2", "target_branch": "main"}},
        {"path": "/w/cached-merged", "project": "octo/app", "forge": "github", "branch": "cached-merged",
         "next": {"step": "done", "owner": "done"},
         "mr": {"iid": 3, "state": "merged", "role": "author", "sha": "h3", "target_branch": "main"}},
    ]
    (gl_home / "last.json").write_text(json.dumps({"ts": now - 1800, "rows": rows}))
    cleanup.clear_caches()

    # All seeded/prechecked under GREENLIGHT_CLEANUP_TICK=1 -> zero GraphQL calls
    monkeypatch.setenv("GREENLIGHT_CLEANUP_TICK", "1")
    sent: list[list[str]] = []
    repo = _gh_repo()
    pinned = _wt("pinned-ws") | {"isPinned": True}
    planner = _wt("plan-ws") | {"comment": "Plan: roadmap"}
    with mock.patch.object(cleanup, "run", side_effect=_world([], sent)), mock.patch.object(cleanup.os.path, "isdir", return_value=True):
        cleanup._prefetch([_wt("open-1", linked=1), pinned, planner], {"r": repo})
    assert sent == []

    # Fresh-path, cached-merged, and unseeded workspaces are still prefetched; seeded open-1 is not
    monkeypatch.setenv("GREENLIGHT_CLEANUP_FRESH_PATHS", json.dumps(["/w/just-merged"]))
    prs = [_pr(2, "just-merged"), _pr(3, "cached-merged"), _pr(4, "unseeded")]
    sent.clear()
    repo = _gh_repo()
    with mock.patch.object(cleanup, "run", side_effect=_world(prs, sent)), mock.patch.object(cleanup.os.path, "isdir", return_value=True):
        cleanup._prefetch([_wt("open-1", linked=1), _wt("just-merged", linked=2), _wt("cached-merged", linked=3), _wt("unseeded", linked=4)], {"r": repo})
    assert len(sent) == 1
    queried = {a.split("=", 1)[1] for a in sent[0] if "=" in a and a[0] == "b" and a[1].isdigit()}
    assert queried == {"just-merged", "cached-merged", "unseeded"}


def _history(commits: list[str], sent: list[str], fail: str = ""):
    """A GitHub that answers the two history queries and the live commit check, or fails one of them."""
    def run(cmd, cwd=None, timeout=60, check=True):
        q = next(a for a in cmd if a.startswith("query="))
        kind = "timelineItems" if "timelineItems" in q else "commits" if "commits(" in q else "object"
        sent.append(kind)
        if kind == fail:
            raise RuntimeError("502")
        if kind == "object":
            oid = next(a[4:] for a in cmd if a.startswith("oid="))
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"data": {"repository": {"object": {"__typename": "Commit", "oid": oid}}}}), "")
        nodes = [{"commit": {"oid": o}} for o in commits] if kind == "commits" else []
        page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"data": {"repository": {"pullRequest": {kind: page}}}}), "")
    return run


def _safe(tip: str, run, state: str = "merged") -> bool:
    with mock.patch.object(cleanup, "run", side_effect=run):
        return cleanup._pushed_head_safe(_gh_repo(), tip, [{"iid": 5, "state": state}], None)


def test_a_merged_prs_history_is_read_once_and_a_match_is_still_checked_live(gl_home):
    sent: list[str] = []
    run = _history(["c1", "c2"], sent)
    assert not _safe("local", run) and sent == ["timelineItems", "commits"]
    sent.clear()
    assert not _safe("local", run) and sent == []  # the next pass, the same answer
    assert _safe("c2", run) and sent == ["object"]
    assert not _safe("c2", _history([], [], fail="object"))  # known, but GitHub can't show the commit now: kept


@pytest.mark.parametrize("fail", ["timelineItems", "commits"])
def test_an_incomplete_history_is_never_remembered(gl_home, fail):
    assert not _safe("c1", _history(["c0"], [], fail=fail))
    sent: list[str] = []
    assert _safe("c1", _history(["c1"], sent)) and sent == ["timelineItems", "commits", "object"]


def test_an_open_prs_history_is_read_each_time(gl_home):
    assert not _safe("c1", _history(["c0"], []), state="approved by me")
    assert _safe("c1", _history(["c0", "c1"], []), state="approved by me")


def test_the_history_file_keeps_the_newest_and_survives_damage(gl_home, monkeypatch):
    monkeypatch.setattr(cleanup, "PR_HISTORY_MAX", 2)
    (gl_home / cleanup.PR_HISTORY).write_text("{torn")
    for k in ("a", "b", "c"):
        cleanup._save_pr_history(k, [k])
    assert cleanup._load_pr_history() == {"b": ["b"], "c": ["c"]}


def test_a_test_never_reaches_your_github_account(monkeypatch):
    """One suite run once spent an hour's 5,000 points through a background tick a test started."""
    import run_py_tests
    monkeypatch.setenv("GH_TOKEN", "ghp_x")
    for env in (os.environ, run_py_tests._child_env(None, 0), run_py_tests._child_env({"GITHUB_TOKEN": "ghp_x"}, 0)):
        assert not os.path.exists(env["GH_CONFIG_DIR"])
        assert env is os.environ or not {"GH_TOKEN", "GITHUB_TOKEN"} & set(env)
