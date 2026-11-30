"""python3 tests/test_incremental_scan.py: single-flight scans, `scan --workspace`, the updated_at MR cache, 429 backoff,
per-project forge outages (`_stale_forge`), strict CLI args, and forge calls routed through greenlight.run(). No network."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
os.environ.update(GREENLIGHT_HOME=tempfile.mkdtemp(), GREENLIGHT_ME="octo")  # before greenlight: never the real ~/.greenlight

import contextlib  # noqa: E402
import fcntl  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import types  # noqa: E402
from unittest import mock  # noqa: E402

import greenlight  # noqa: E402
import audit  # noqa: E402
import cleanup  # noqa: E402
import orchestrate  # noqa: E402

STATE = greenlight.STATE
greenlight.diag.version()  # diag reads the git SHA once: do it before subprocess.run is mocked
audit.merge_verdict = lambda ws, mr: {"ok": True, "failed": [], "target_oid": "base1"}


def reset_state():
    for name in ("last.json", "mr_cache.json", "scan.done", "scan_id", "scan_error.json"):
        (STATE / name).unlink(missing_ok=True)
    greenlight._backoff["spent"] = 0.0


def proc(rc=0, out="", err=""):
    return types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)


# ---- 429 / rate-limit retry with backoff + jitter
reset_state()
waits = []
with mock.patch.object(greenlight.subprocess, "run", side_effect=[proc(1, err="HTTP 429 Too Many Requests"),
                                                                    proc(1, err="glab: 429 rate limit exceeded"),
                                                                    proc(0, out="[]")]) as ran, \
        mock.patch.object(greenlight.time, "sleep", side_effect=waits.append):
    assert greenlight.run(["glab", "api", "projects"], tries=1) == "[]"  # a 429 retries even when the caller asked for 1 try
assert ran.call_count == 3 and len(waits) == 2
assert all(0 < w <= greenlight.RATE_LIMIT_MAX_WAIT for w in waits), waits
assert waits[0] >= 5 and waits[1] >= 10, "rate-limit waits back off exponentially from 5 s"
assert ran.call_args.kwargs["encoding"] == "utf-8" and ran.call_args.kwargs["errors"] == "replace"

waits.clear()
with mock.patch.object(greenlight.subprocess, "run", side_effect=[proc(1, err="429 Too Many Requests\nRetry-After: 7"), proc(0, out="ok")]), \
        mock.patch.object(greenlight.time, "sleep", side_effect=waits.append):
    assert greenlight.run(["gh", "api", "user"]) == "ok"
assert 7 <= waits[0] <= greenlight.RATE_LIMIT_MAX_WAIT, "Retry-After is honoured (bounded)"
with mock.patch.object(greenlight.random, "uniform", return_value=0):
    assert greenlight.retry_wait(0, "Retry-After: 999", True) == greenlight.RATE_LIMIT_MAX_WAIT  # capped
    assert greenlight.retry_wait(3, "429", True) == greenlight.RATE_LIMIT_MAX_WAIT
    assert greenlight.retry_wait(1) == 4  # plain transient backoff unchanged: 2 s, 4 s, ...
assert len({greenlight.retry_wait(0, "429", True) for _ in range(20)}) > 1, "jittered"

# the rate limit keeps retrying up to RATE_LIMIT_TRIES, then fails with msg_class rate_limit
greenlight._backoff["spent"] = 0.0  # the checks above spent some of this process's budget
with mock.patch.object(greenlight.subprocess, "run", return_value=proc(1, err="429 Too Many Requests")) as ran, \
        mock.patch.object(greenlight.time, "sleep"):
    try:
        greenlight.run(["glab", "api", "x"])
        raise AssertionError("must fail")
    except RuntimeError as e:
        assert e._gl_class == "rate_limit" and e._gl_rc == 1 and e._gl_err.startswith("429")
assert ran.call_count == greenlight.RATE_LIMIT_TRIES

# the process-wide budget: once spent, a 429 fails at once instead of sleeping out a tick
greenlight._backoff["spent"] = greenlight.RATE_LIMIT_BUDGET
with mock.patch.object(greenlight.subprocess, "run", return_value=proc(1, err="429")) as ran, \
        mock.patch.object(greenlight.time, "sleep") as slept, contextlib.suppress(RuntimeError):
    greenlight.run(["glab", "api", "x"], tries=3)
assert ran.call_count == 1 and not slept.called
greenlight._backoff["spent"] = 0.0

# not a forge, not retried on a 429 unless the caller asked for tries; a 5xx with tries=1 isn't retried either
with mock.patch.object(greenlight.subprocess, "run", return_value=proc(1, err="429")) as ran, mock.patch.object(greenlight.time, "sleep"), \
        contextlib.suppress(RuntimeError):
    greenlight.run(["orca", "worktree", "ps"])
assert ran.call_count == 1
with mock.patch.object(greenlight.subprocess, "run", return_value=proc(1, err="502 Bad Gateway")) as ran, mock.patch.object(greenlight.time, "sleep"), \
        contextlib.suppress(RuntimeError):
    greenlight.run(["glab", "mr", "merge", "1"])
assert ran.call_count == 1
assert greenlight.TRANSIENT_RE.search("HTTP 429") and greenlight.TRANSIENT_RE.search("Too Many Requests")
print("429 backoff ok")


# ---- strict CLI args: --help prints usage and exits 0; unknown subcommands and flags exit 2 and never scan
def cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(greenlight, "scan", side_effect=AssertionError("must not scan")), \
            mock.patch.object(greenlight.sys, "argv", ["greenlight.py", *argv]), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            greenlight.main()
        except SystemExit as e:
            return e.code, out.getvalue(), err.getvalue()
    return None, out.getvalue(), err.getvalue()


for flag in ("--help", "-h", "help"):
    code, out, _ = cli(flag)
    assert code == 0 and "greenlight.py scan" in out and "--workspace" in out, (flag, code)
code, out, _ = cli("scan", "--help")
assert code == 0 and "greenlight.py report" in out
for argv in (("bogus",), ("--bogus",), ("scan", "--jsn"), ("report", "extra"), ("precheck", "--workspace", "x"),
             ("report", "--workspace", "x"), ("scan", "--workspace")):
    code, _, err = cli(*argv)
    assert code == 2 and "greenlight.py" in err, (argv, code, err)
assert "unknown subcommand 'bogus'" in cli("bogus")[2]
assert greenlight.scan_args([]) == ("scan", {"json": False, "workspace": None, "fresh": False})
assert greenlight.scan_args(["--json"]) == ("scan", {"json": True, "workspace": None, "fresh": False})  # bare flags still mean scan
assert greenlight.scan_args(["scan", "--workspace", "."]) == ("scan", {"json": False, "workspace": ".", "fresh": False})
assert greenlight.scan_args(["scan", "--ws=abc", "--fresh", "--json"]) == ("scan", {"json": True, "workspace": "abc", "fresh": True})
assert greenlight.scan_args(["precheck"])[0] == "precheck" and greenlight.scan_args(["report"])[0] == "report"

# scan --workspace reaches scan() as workspace=..., and a name that matches nothing exits 2, not a scan failure note
calls = []
with mock.patch.object(greenlight, "scan", side_effect=lambda **kw: calls.append(kw) or {"rows": []}), \
        mock.patch.object(greenlight.sys, "argv", ["greenlight.py", "scan", "--workspace", "ws-a", "--fresh"]), \
        contextlib.redirect_stdout(io.StringIO()):
    greenlight.main()
assert calls == [{"save": True, "workspace": "ws-a", "reuse": False}]
with mock.patch.object(greenlight, "scan", side_effect=greenlight.WorkspaceNotFound("nope")), \
        mock.patch.object(greenlight.sys, "argv", ["greenlight.py", "scan", "--workspace", "nope"]), \
        contextlib.redirect_stderr(io.StringIO()):
    try:
        greenlight.main()
        raise AssertionError("must exit")
    except SystemExit as e:
        assert e.code == 2
assert not (STATE / "scan_error.json").exists()
print("cli ok")


# ---- a fake GitLab with two projects and three workspaces
def wt(name, project_repo, branch, linked=None):
    return {"worktreeId": f"id-{name}", "displayName": name, "path": os.path.join(str(STATE), "wt", name), "repoId": project_repo,
            "branch": f"refs/heads/{branch}", "comment": f"Merge !{linked}: {name}" if linked else "", "linkedGitLabMR": linked,
            "agents": []}


WTS = [wt("ws-a", "r1", "feat-a", 1), wt("ws-b", "r1", "feat-b", 2), wt("ws-c", "r2", "feat-c", 3)]
FULL = [{"id": "r1", "repoId": "r1", "projectId": "git:gitlab.com/acme/widgets"},
        {"id": "r2", "repoId": "r2", "projectId": "git:gitlab.com/acme/gadgets"}]
for w in WTS:
    os.makedirs(w["path"], exist_ok=True)


def fake_orca(*a, **kw):
    if a[:2] == ("worktree", "ps"):
        return {"worktrees": WTS}
    if a[:2] == ("worktree", "list"):
        return {"worktrees": FULL}
    return {"terminals": []}


def mk_mr(iid, project, **kw):
    return {"iid": iid, "state": "opened", "title": f"MR {iid}", "web_url": f"https://gitlab.com/{project}/-/merge_requests/{iid}",
            "author": {"username": "octo"}, "draft": False, "has_conflicts": False, "assignees": [], "reviewers": [],
            "milestone": None, "head_pipeline": {"id": 9, "status": "success", "web_url": "u"}, "blocking_discussions_resolved": True,
            "detailed_merge_status": "mergeable", "_discussions": [], "_approved_by": ["alice"], "sha": f"sha{iid}",
            "source_branch": f"feat-{'abc'[iid - 1]}", "target_branch": "main", "updated_at": "2026-11-30T00:00:00Z"} | kw


FORGE = {"acme/widgets": {1: mk_mr(1, "acme/widgets"), 2: mk_mr(2, "acme/widgets")}, "acme/gadgets": {3: mk_mr(3, "acme/gadgets")}}
DOWN = set()  # projects whose listing fails
details_calls = []


def fake_gl_all(path):
    proj = next(p for p in FORGE if greenlight.pid(p) in path)
    if proj in DOWN:
        raise greenlight._cmd_error(f"glab api {path}: 503 Service Unavailable", tool="glab", msg_class="transient", rc=1, err="503")
    assert "merge_requests?state=opened" in path, path
    return [{k: m[k] for k in ("iid", "source_branch", "updated_at", "sha", "detailed_merge_status", "has_conflicts", "draft")}
            for m in FORGE[proj].values()]


def fake_details(project, iid, forge="gitlab"):
    details_calls.append((project, iid))
    return json.loads(json.dumps(FORGE[project][iid]))


@contextlib.contextmanager
def fake_forge():
    with mock.patch.object(greenlight, "orca", side_effect=fake_orca), \
            mock.patch.object(greenlight, "gl_all", side_effect=fake_gl_all), \
            mock.patch.object(greenlight, "mr_details", side_effect=fake_details), \
            mock.patch.object(greenlight, "gl", side_effect=AssertionError("no per-branch lookups expected")), \
            mock.patch.object(greenlight, "release_milestone", return_value=None), \
            mock.patch.object(greenlight.lifestage, "blocks", return_value={}):
        yield


def rows_by_name(res):
    return {r["name"]: r for r in res["rows"]}


# ---- updated_at cache: an unchanged MR reuses its details; a change, a live pipeline, the TTL or the Nth scan refetch
reset_state()
with fake_forge():
    first = greenlight.scan(save=False)
    assert sorted(details_calls) == [("acme/gadgets", 3), ("acme/widgets", 1), ("acme/widgets", 2)]
    details_calls.clear()
    again = greenlight.scan(save=False)
    assert details_calls == [], "nothing changed: every MR's details come from the cache"
    assert {n: r["mr"]["sha"] for n, r in rows_by_name(again).items()} == {n: r["mr"]["sha"] for n, r in rows_by_name(first).items()}
    FORGE["acme/widgets"][2]["updated_at"] = "2026-11-30T01:00:00Z"
    FORGE["acme/widgets"][2]["title"] = "MR 2 renamed"
    res = greenlight.scan(save=False)
    assert details_calls == [("acme/widgets", 2)] and rows_by_name(res)["ws-b"]["mr"]["title"] == "MR 2 renamed"
    details_calls.clear()
    FORGE["acme/gadgets"][3]["head_pipeline"] = {"id": 10, "status": "running", "web_url": "u"}
    FORGE["acme/gadgets"][3]["updated_at"] = "2026-11-30T02:00:00Z"
    greenlight.scan(save=False)
    details_calls.clear()
    greenlight.scan(save=False)
    assert details_calls == [("acme/gadgets", 3)], "a running pipeline changes without updated_at: never served from cache"
    FORGE["acme/gadgets"][3]["head_pipeline"] = {"id": 10, "status": "success", "web_url": "u"}
    details_calls.clear()
    greenlight.scan(save=False)  # caches the finished pipeline
    cache = json.loads((STATE / "mr_cache.json").read_text())
    for e in cache["mrs"].values():
        e["at"] -= 10_000  # older than the TTL
    (STATE / "mr_cache.json").write_text(json.dumps(cache))
    details_calls.clear()
    greenlight.scan(save=False)
    assert len(details_calls) == 3, "past the TTL every MR is refetched"
    # every Nth full scan ignores the cache: approvals that don't bump updated_at are never missed for long
    c = greenlight.MrCache(full_scan=True, ttl=600, every=3)
    scans = c.scans
    details_calls.clear()
    with mock.patch.dict(greenlight.CONFIG, {"mr_cache_full_every": 3}):
        for _ in range(3):
            greenlight.scan(save=False)
    assert len(details_calls) == 3, ("one of three scans refetched all three MRs", details_calls, scans)
cache = greenlight.MrCache(full_scan=False, ttl=600, every=0)
assert cache.get("gitlab", "p", 1, None) is None, "no fingerprint, no cache"
cache.put("gitlab", "p", 1, ["gitlab", "t"], {"state": "opened", "head_pipeline": {"status": "pending"}})
assert cache.get("gitlab", "p", 1, ["gitlab", "t"]) is None, "a pending pipeline isn't cached"
cache.put("gitlab", "p", 1, ["gitlab", "t"], {"state": "opened", "head_pipeline": {"status": "success"}, "x": [1]})
hit = cache.get("gitlab", "p", 1, ["gitlab", "t"])
hit["x"].append(2)
assert cache.get("gitlab", "p", 1, ["gitlab", "t"])["x"] == [1], "hits are copies"
assert cache.get("gitlab", "p", 1, ["gitlab", "other"]) is None
assert greenlight.mr_fingerprint({"updatedAt": "t", "headRefOid": "s"})[0] == "github"
assert greenlight.mr_fingerprint({"iid": 1}) is None
assert greenlight.MrCache(full_scan=False, ttl=0).refresh, "ttl 0 turns the cache off"
print("mr cache ok")

# ---- single-workspace scan: only that row is rescanned and merged; scan_id, ts and the other rows stay
reset_state()
with fake_forge():
    full = greenlight.scan(save=True)
    saved = json.loads((STATE / "last.json").read_text())
    assert {r["name"] for r in saved["rows"]} == {"ws-a", "ws-b", "ws-c"}
    before = rows_by_name(saved)
    FORGE["acme/widgets"][2] |= {"title": "MR 2 pushed", "sha": "sha2b", "updated_at": "2026-11-30T03:00:00Z"}
    details_calls.clear()
    with mock.patch.object(greenlight, "gl_all", side_effect=lambda path: (fake_gl_all(path), None)[0] if "widgets" in path
                           else (_ for _ in ()).throw(AssertionError("another project's listing"))):
        one = greenlight.scan(workspace=WTS[1]["path"])
    assert details_calls == [("acme/widgets", 2)], details_calls
    assert [r["name"] for r in one["rows"]] == ["ws-b"] and one["rows"][0]["mr"]["sha"] == "sha2b"
    merged = json.loads((STATE / "last.json").read_text())
    after = rows_by_name(merged)
    assert merged["scan_id"] == saved["scan_id"] and merged["ts"] == saved["ts"] and merged["scan_started_ns"] == saved["scan_started_ns"]
    assert after["ws-a"] == before["ws-a"] and after["ws-c"] == before["ws-c"], "other rows untouched"
    assert after["ws-b"]["mr"]["sha"] == "sha2b" and after["ws-b"]["_scan_id"] == saved["scan_id"]
    assert after["ws-b"]["card"] == before["ws-b"]["card"], "its card key is the full scan's"
    assert [p["id"] for p in merged["row_patches"]] == ["id-ws-b"]
    assert (STATE / "scan_id").read_text().split()[0] == saved["scan_id"]
    # by name, by worktree id and from a directory inside the worktree
    os.makedirs(os.path.join(WTS[0]["path"], "sub"), exist_ok=True)
    for target in ("ws-a", "id-ws-a", os.path.join(WTS[0]["path"], "sub")):
        assert [r["name"] for r in greenlight.scan(workspace=target, save=False)["rows"]] == ["ws-a"], target
    for bad in ("nope", "", os.path.dirname(WTS[0]["path"])):
        try:
            greenlight.scan(workspace=bad, save=False)
            raise AssertionError(bad)
        except greenlight.WorkspaceNotFound:
            pass
    # a full scan that started before the one-row refresh can't put the older facts back
    stale_full = {**full, "scan_started_ns": merged["row_patches"][0]["started_ns"] - 1}
    stale_full["rows"] = [r | ({"mr": r["mr"] | {"sha": "sha2"}} if r["name"] == "ws-b" else {}) for r in full["rows"]]
    prev = json.loads((STATE / "last.json").read_text())
    prev["scan_started_ns"] = stale_full["scan_started_ns"] - 1  # the file's own full scan is older still
    (STATE / "last.json").write_text(json.dumps(prev))
    assert greenlight.keep(stale_full)
    kept = json.loads((STATE / "last.json").read_text())
    assert rows_by_name(kept)["ws-b"]["mr"]["sha"] == "sha2b" and [p["id"] for p in kept["row_patches"]] == ["id-ws-b"]
    # a full scan that started after it supersedes the patch
    greenlight.scan(save=True)
    newer = json.loads((STATE / "last.json").read_text())
    assert newer["row_patches"] == [] and rows_by_name(newer)["ws-b"]["mr"]["sha"] == "sha2b"
    # nothing to merge into yet: the first scan is a full one
    (STATE / "last.json").unlink()
    res = greenlight.scan(workspace="ws-a")
    assert {r["name"] for r in json.loads((STATE / "last.json").read_text())["rows"]} == {"ws-a", "ws-b", "ws-c"}
print("workspace scan ok")

# ---- one project's listing fails: its rows keep their last good state, flagged _stale_forge, never acted on
reset_state()
FORGE["acme/gadgets"][3] |= {"draft": True}
with fake_forge():
    good = greenlight.scan(save=True)
    prev_c = rows_by_name(good)["ws-c"]
    assert prev_c["next"].get("cmd"), "the draft MR's next step has a command (mark ready)"
    DOWN.add("acme/gadgets")
    details_calls.clear()
    res = greenlight.scan(save=True)
    by = rows_by_name(res)
    assert ("acme/gadgets", 3) not in details_calls
    assert by["ws-c"]["_stale_forge"] is True and by["ws-c"]["_stale_class"] == "transient"
    assert by["ws-c"]["mr"] == prev_c["mr"] and by["ws-c"]["next"]["owner"] == prev_c["next"]["owner"]
    assert "cmd" not in by["ws-c"]["next"] and "cmd" not in (by["ws-c"].get("_base_next") or {})
    assert not by["ws-a"].get("_stale_forge") and not by["ws-b"].get("_stale_forge")
    # a workspace in the down project with no earlier row is an error row, still flagged
    (STATE / "last.json").unlink()
    res = greenlight.scan(save=False)
    c = rows_by_name(res)["ws-c"]
    assert c["_stale_forge"] and c["mr"] is None and c["next"]["step"] == "error" and "couldn't list" in c["next"]["action"]
    # every project down: the forge is down for this scan, and the scan still fails (precheck exits 2, scan_error.json)
    DOWN.add("acme/widgets")
    try:
        greenlight.scan(save=False)
        raise AssertionError("must raise")
    except RuntimeError as e:
        assert e._gl_class == "transient"
    DOWN.clear()

# orchestrate: a stale row is skipped in plan(), refused in act(), and never pinged about
stale_row = {"id": "id-x", "name": "x", "path": "/x", "project": "acme/gadgets", "forge": "gitlab", "goal": "Merge !3: x",
             "comment": "", "_stale_forge": True, "card": "x",
             "mr": {"iid": 3, "ref": "!3", "sha": "s"}, "agent": {"state": "none"},
             "next": {"step": "merge", "owner": "greenlight", "action": "merge", "cmd": ["glab", "mr", "merge", "3"]}}
with mock.patch.object(orchestrate, "keyed", side_effect=lambda rows, migrate=True: rows):
    acts = orchestrate.plan([stale_row], {"x": orchestrate.ws_state.blank("x")})
    assert acts == [{"ws": "x", "id": "id-x", "do": "skip",
                     "why": "forge listing failed this scan; the row is stale, so nothing is merged or dispatched"}], acts
    with mock.patch.object(orchestrate, "act_one", side_effect=AssertionError("must not act")), \
            mock.patch.object(greenlight, "orca", return_value={"worktrees": []}):
        done = orchestrate.act([stale_row], {}, [{"ws": "x", "id": "id-x", "do": "cmd", "cmd": stale_row["next"]["cmd"], "action": "merge"}])
    assert done and done[0].startswith("left x: its forge facts are stale"), done
with mock.patch.object(greenlight, "orca", return_value={"worktrees": []}), mock.patch.object(greenlight, "ping") as pinged:
    orchestrate.phase_me([stale_row | {"next": {"step": "merge", "owner": "me", "action": "merge?"}}], {})
assert not pinged.called

# precheck: a stale actionable row doesn't wake a paid tick
with mock.patch.object(greenlight.sys, "argv", ["greenlight.py", "precheck"]), \
        mock.patch.object(greenlight, "scan", return_value={"rows": [stale_row]}), \
        mock.patch("adopt.plan", return_value={"create": []}), mock.patch("cleanup.scan", return_value=[]), \
        contextlib.redirect_stdout(io.StringIO()):
    try:
        greenlight.main()
    except SystemExit as e:
        assert e.code == 1, e.code
# the dashboard never auto-runs a fix on a stale row (it would push on facts the forge didn't confirm this scan)
import dash  # noqa: E402
(STATE / "autorun.json").write_text(json.dumps({"widgets": {"conflicts": 0}}))
fixable = {"project": "acme/widgets", "forge": "gitlab", "name": "w", "path": "/x", "goal": "Merge !1: x",
           "mr": {"iid": 1, "state": "opened", "role": "author", "conflicts": True, "sha": "s", "ref": "!1", "target_branch": "main",
                  "source_branch": "b", "web_url": "u"}, "next": {"step": "no_conflicts", "owner": "agent", "action": "rebase"}}
assert [bool(m.get("auto")) for m in dash.moves(fixable)] == [True]
assert [bool(m.get("auto")) for m in dash.moves(fixable | {"_stale_forge": True})] == [False]
(STATE / "autorun.json").unlink()
print("stale forge ok")

# ---- single-flight: a scan queued behind another reuses its saved result instead of scanning again
reset_state()
assert not (STATE / "scan.done").exists()
with greenlight.scan_flight() as waited:
    assert waited is False
held = threading.Event()
release = threading.Event()


def leader(finish_scan=True):
    with (STATE / "scan.lock").open("a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        held.set()
        release.wait(5)
        if finish_scan:
            (STATE / "last.json").write_text(json.dumps({"scan_id": "lead", "rows": [{"id": "r"}]}))
            greenlight._mark_scan_done({"scan_id": "lead"})
        fcntl.flock(fh, fcntl.LOCK_UN)


t = threading.Thread(target=leader)
t.start()
held.wait(5)
threading.Timer(0.4, release.set).start()
with mock.patch.object(greenlight, "_scan", side_effect=AssertionError("must reuse the leader's scan")):
    got = greenlight.scan(save=True)
t.join()
assert got == {"scan_id": "lead", "rows": [{"id": "r"}]}

# not queued (no one else scanning): it scans, and doesn't reuse an old finished scan
with mock.patch.object(greenlight, "_scan", return_value={"scan_id": "mine", "rows": []}) as scanned:
    assert greenlight.scan(save=True)["scan_id"] == "mine"
assert scanned.call_count == 1
assert json.loads((STATE / "scan.done").read_text())["scan_id"] == "mine"
# scan_fresh_secs > 0 also reuses a scan that finished that recently
(STATE / "last.json").write_text(json.dumps({"scan_id": "mine", "rows": []}))
with mock.patch.dict(greenlight.CONFIG, {"scan_fresh_secs": 60}), \
        mock.patch.object(greenlight, "_scan", side_effect=AssertionError("fresh enough")):
    assert greenlight.scan(save=False)["scan_id"] == "mine"
# reuse=False (--fresh) waits for the leader but scans anyway
held.clear(), release.clear()
t = threading.Thread(target=leader)
t.start()
held.wait(5)
threading.Timer(0.3, release.set).start()
with mock.patch.object(greenlight, "_scan", return_value={"scan_id": "forced", "rows": []}) as scanned:
    assert greenlight.scan(save=True, reuse=False)["scan_id"] == "forced"
t.join()
assert scanned.call_count == 1
# a leader that didn't save (a precheck) leaves nothing to reuse: the waiter scans
held.clear(), release.clear()
(STATE / "scan.done").unlink()
t = threading.Thread(target=leader, args=(False,))
t.start()
held.wait(5)
threading.Timer(0.3, release.set).start()
with mock.patch.object(greenlight, "_scan", return_value={"scan_id": "own", "rows": []}) as scanned:
    assert greenlight.scan(save=True)["scan_id"] == "own"
t.join()
# the lock is released after a scan that raised
with mock.patch.object(greenlight, "_scan", side_effect=RuntimeError("boom")), contextlib.suppress(RuntimeError):
    greenlight.scan(save=True)
with (STATE / "scan.lock").open("a+") as fh:
    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises BlockingIOError if it was leaked
    fcntl.flock(fh, fcntl.LOCK_UN)
# a wedged leader: after `wait` seconds the waiter scans anyway
held.clear(), release.clear()
t = threading.Thread(target=leader, args=(False,))
t.start()
held.wait(5)
t0 = time.monotonic()
with greenlight.scan_flight(wait=0.3) as waited:
    assert waited is True and time.monotonic() - t0 < 3
release.set()
t.join()
# --workspace never takes the full-scan lock (a push isn't stuck behind a full scan)
with (STATE / "scan.lock").open("a+") as fh:
    fcntl.flock(fh, fcntl.LOCK_EX)
    with mock.patch.object(greenlight, "_scan", return_value={"rows": []}) as scanned:
        greenlight.scan(workspace="ws-a")
    assert scanned.call_args.kwargs["only"] == "ws-a"
    fcntl.flock(fh, fcntl.LOCK_UN)
print("single-flight ok")

# ---- forge calls from cleanup, audit and orchestrate go through greenlight.run()
with mock.patch.object(greenlight, "run", return_value='{"iid": 1}') as routed:
    p = cleanup.run(["glab", "api", "projects/x/merge_requests/1"])
    assert p.returncode == 0 and json.loads(p.stdout) == {"iid": 1}
    assert routed.call_args.kwargs["tries"] == 3
fail = greenlight._cmd_error("glab api x: 404 Not Found", tool="glab", msg_class="not_found", rc=1, err="404 Not Found")
with mock.patch.object(greenlight, "run", side_effect=fail):
    assert cleanup.run(["glab", "api", "x"], check=False).returncode == 1
    try:
        cleanup.run(["gh", "pr", "view", "1"])
        raise AssertionError("check=True raises")
    except RuntimeError as e:
        assert "404 Not Found" in str(e)
with mock.patch.object(greenlight, "run", side_effect=AssertionError("git isn't a forge call")), \
        mock.patch.object(cleanup.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "x", "")):
    assert cleanup.run(["git", "status"]).stdout == "x"

with mock.patch.object(greenlight, "run", return_value="{}") as routed:
    assert audit._run(["glab", "mr", "view", "1", "-R", "a/b", "-F", "json"]) == "{}"
    assert routed.call_args.kwargs["tries"] == 2, "reads retry a blip"
    audit._run(["glab", "api", "-X", "POST", "projects/x/notes", "-f", "body=hi"])
    assert routed.call_args.kwargs["tries"] == 1, "writes aren't re-sent on a 5xx"
    audit._run(["gh", "api", "graphql", "-f", "query=mutation($id:ID!){x}", "-f", "id=1"])
    assert routed.call_args.kwargs["tries"] == 1
with mock.patch.object(greenlight, "run", side_effect=fail):
    assert audit._run(["glab", "api", "x"]) is None
assert audit.forge_write(["glab", "mr", "merge", "1"]) and audit.forge_write(["gh", "pr", "create", "--draft"])
assert not audit.forge_write(["glab", "mr", "view", "1"]) and not audit.forge_write(["glab", "api", "-X", "GET", "x"])

with mock.patch.object(greenlight, "run", return_value="https://gitlab.com/a/b/-/merge_requests/9\n") as routed, \
        contextlib.redirect_stdout(io.StringIO()) as out:
    assert audit.create_draft_pr("/tmp", "a/b", "gitlab", "feat", "main", "T", "B") == 0
assert routed.call_args.args[0][:3] == ["glab", "mr", "create"] and routed.call_args.kwargs["cwd"] == "/tmp"
assert "merge_requests/9" in out.getvalue()
with mock.patch.object(greenlight, "run", side_effect=greenlight._cmd_error("glab mr create --title T: boom", tool="glab", rc=3, err="boom")), \
        contextlib.redirect_stdout(io.StringIO()) as out:
    assert audit.create_draft_pr("/tmp", "a/b", "gitlab", "feat", "main", "T", "B") == 3
assert out.getvalue().strip() == "boom", "the tool's error, not the argv"

with mock.patch.object(audit, "forge_refs", return_value=("abc", "main", "base1")), \
        mock.patch.object(audit, "check_merge_drift", return_value=None), \
        mock.patch.object(greenlight, "run", return_value="merged\n") as routed, contextlib.redirect_stdout(io.StringIO()):
    assert audit.checked_merge("gitlab", "a/b", "5", "main", "abc", "base1", ["glab", "mr", "merge", "5", "-R", "a/b", "--yes"]) == 0
assert routed.call_args.args[0][-2:] == ["--sha", "abc"]
with mock.patch.object(audit, "forge_refs", return_value=("abc", "main", "base1")), \
        mock.patch.object(audit, "check_merge_drift", return_value=None), \
        mock.patch.object(greenlight, "run", side_effect=greenlight._cmd_error("x: 405", tool="glab", rc=1, err="405 Method Not Allowed")), \
        contextlib.redirect_stdout(io.StringIO()):
    assert audit.checked_merge("gitlab", "a/b", "5", "main", "abc", "base1", ["glab", "mr", "merge", "5", "-R", "a/b", "--yes"]) == 1

with mock.patch.object(audit.subprocess, "run") as ran:
    audit.rescan(WTS[0]["path"])
assert ran.call_args.args[0][-3:] == ["scan", "--workspace", os.path.realpath(WTS[0]["path"])], "the gate refreshes one row"

with mock.patch.object(greenlight, "run", return_value="ok") as routed:
    orchestrate.TICK_LOCK_FD = 55
    try:
        assert orchestrate.run_cmd(["glab", "mr", "update", "1", "--ready"]) == (True, "ok")
    finally:
        orchestrate.TICK_LOCK_FD = None
assert routed.call_args.kwargs["pass_fds"] == (55,) and routed.call_args.kwargs.get("tries", 1) == 1
with mock.patch.object(greenlight, "run", side_effect=greenlight._cmd_error("glab mr merge 1: 409", tool="glab", rc=1, err="409 Conflict")):
    assert orchestrate.run_cmd(["glab", "mr", "merge", "1"]) == (False, "409 Conflict")
with mock.patch.object(greenlight, "run", side_effect=AssertionError("not a forge tool")), \
        mock.patch.object(orchestrate.subprocess, "run", return_value=proc(0, "fine", "")):
    assert orchestrate.run_cmd([sys.executable, "audit.py", "checked-merge"]) == (True, "fine")
print("routed forge calls ok")
print("test_incremental_scan ok")
