"""python3 tests/test_scratch_worktrees.py: scratch checkouts (an agent's /tmp scratchpad, a tool's ~/.cache trees) stay off
the board unless something makes them a workspace: a goal, an agent in them or an MR. git still lists them; nothing removes them."""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
os.environ.update(GREENLIGHT_HOME=tempfile.mkdtemp(), GREENLIGHT_ME="octo", GREENLIGHT_USAGE="off")  # never the real ~/.greenlight

import contextlib  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest import mock  # noqa: E402

import ade_common  # noqa: E402
import dash  # noqa: E402
import greenlight  # noqa: E402

STATE = greenlight.STATE
greenlight.diag.version()

# ---- the predicate, on the real roots: temp dirs and caches, never the root itself or a workspace folder
_tmp = os.path.realpath(tempfile.gettempdir())
assert ade_common.scratch_path(os.path.join(_tmp, "claude-1000", "s", "1", "scratchpad", "wt-4265"))
assert ade_common.scratch_path("/tmp/x/scratchpad/wt-5050") and ade_common.scratch_path("/var/folders/ab/T/wt-1")
assert ade_common.scratch_path(str(Path.home() / ".cache" / "perf-tool" / "trees" / "land-L1"))
assert ade_common.scratch_path(str(Path.home() / "Library" / "Caches" / "x" / "tree"))
assert not ade_common.scratch_path("/tmp") and not ade_common.scratch_path(str(Path.home() / ".cache"))
assert not ade_common.scratch_path(str(Path.home() / ".worktrees" / "repo" / "feat"))
assert not ade_common.scratch_path(str(Path.home() / "workshop" / "tmp" / "x"))  # a "tmp" folder of your own isn't one
assert not ade_common.scratch_path(str(Path.home() / ".cachet" / "x")) and not ade_common.scratch_path("") and not ade_common.scratch_path(None)
_link = Path(tempfile.mkdtemp(dir=str(Path.home()))) / "ln"  # a symlink into /tmp is scratch by where it lands
try:
    _link.symlink_to(tempfile.mkdtemp())
    assert ade_common.scratch_path(str(_link / "wt"))
finally:
    _link.unlink(missing_ok=True)
    _link.parent.rmdir()
_s = "/tmp/x/scratchpad/wt-4265"
assert ade_common.hidden_scratch(_s)
assert not ade_common.hidden_scratch(_s, goal="land !4748")  # each of these makes it a workspace
assert not ade_common.hidden_scratch(_s, agents=[{"state": "done"}])
assert not ade_common.hidden_scratch(_s, mr={"iid": 4748})
assert not ade_common.hidden_scratch(_s, main=True)
assert ade_common.hidden_scratch(_s, goal="   ") and ade_common.hidden_scratch(_s, agents=[])  # a blank goal is no goal
assert not ade_common.hidden_scratch(str(Path.home() / ".worktrees" / "r" / "f"))
print("scratch predicate ok")

# ---- the scan: a scratch branch with no goal, MR or agent drops out (no "what's this workspace for?"); with any, it stays
SCRATCH, MINE = Path(tempfile.mkdtemp()) / "scratchpad", Path(tempfile.mkdtemp()) / "worktrees"
ade_common.SCRATCH_ROOTS = (str(SCRATCH),)  # the test's own tempdirs stand in: one is scratch, the other isn't


def wt(name, where, branch, comment="", agents=()):
    p = where / name
    p.mkdir(parents=True, exist_ok=True)
    return {"worktreeId": f"id-{name}", "displayName": name, "path": str(p), "repoId": "r1", "branch": f"refs/heads/{branch}",
            "comment": comment, "linkedGitLabMR": None, "agents": list(agents)}


WTS = [wt("wt-4265", SCRATCH, "scratch-a"), wt("wt-4748", SCRATCH, "odin-rb"), wt("wt-5000", SCRATCH, "scratch-g", "land the fix"),
       wt("wt-5001", SCRATCH, "scratch-ag", agents=[{"state": "done", "agentType": "claude", "updatedAt": 0}]),
       wt("feat-x", MINE, "feat-x")]
MR = {"iid": 4748, "state": "opened", "title": "MR", "web_url": "https://gitlab.com/acme/widgets/-/merge_requests/4748",
      "author": {"username": "octo"}, "draft": False, "has_conflicts": False, "assignees": [], "reviewers": [], "milestone": None,
      "head_pipeline": {"id": 9, "status": "success", "web_url": "u"}, "blocking_discussions_resolved": True,
      "detailed_merge_status": "mergeable", "_discussions": [], "_approved_by": [], "sha": "s1", "source_branch": "odin-rb",
      "target_branch": "main", "updated_at": "2026-12-01T00:00:00Z"}


def fake_orca(*a, **kw):
    if a[:2] == ("worktree", "ps"):
        return {"worktrees": WTS}
    if a[:2] == ("worktree", "list"):
        return {"worktrees": [{"id": "r1", "repoId": "r1", "projectId": "git:gitlab.com/acme/widgets"}]}
    return {"terminals": []}


def fake_gl_all(path):
    if "merge_requests?state=opened" in path:
        return [{k: MR[k] for k in ("iid", "source_branch", "updated_at", "sha", "detailed_merge_status", "has_conflicts", "draft")}]
    return []


@contextlib.contextmanager
def forge():
    with mock.patch.object(greenlight, "orca", side_effect=fake_orca), mock.patch.object(greenlight, "gl_all", side_effect=fake_gl_all), \
            mock.patch.object(greenlight, "mr_details", side_effect=lambda *a, **k: json.loads(json.dumps(MR))), \
            mock.patch.object(greenlight, "gl", return_value=[]), mock.patch.object(greenlight, "release_milestone", return_value=None), \
            mock.patch.object(greenlight.lifestage, "blocks", return_value={}):
        yield


with forge():
    res = greenlight.scan(save=True, reuse=False)
got = {r["name"]: r for r in res["rows"]}
assert "wt-4265" not in got, got.keys()  # scratch, no goal, no MR, no agent
assert got["wt-4748"]["mr"]["iid"] == 4748  # scratch with an open MR: kept, even with no goal
assert got["wt-5000"]["goal"] == "land the fix" and got["wt-5001"]["agent"]["state"] == "done"
assert got["feat-x"]["next"]["step"] == "goal"  # not scratch: still asks what it's for
assert all(Path(w["path"]).is_dir() for w in WTS)  # shown, never removed
with forge():  # asked for by name, a scratch checkout is scanned like any other
    assert [r["name"] for r in greenlight.scan(workspace="wt-4265", save=False)["rows"]] == ["wt-4265"]
print("scratch scan ok")

# ---- what the pages list: Center's snapshot (pucks and trees) and the Basement's trees()
DETACHED = wt("land-L1", SCRATCH, "")
DETACHED["branch"] = ""
ROOT = {**wt("repo", MINE, "main"), "isMainWorktree": True, "worktreeId": "id-root"}
LIVE = [*WTS, DETACHED, ROOT]
for w in LIVE:
    w.setdefault("repo", "widgets")
last = json.loads((STATE / "last.json").read_text())
last["rows"].append({"id": "id-wt-4265", "name": "wt-4265", "path": WTS[0]["path"], "project": "acme/widgets", "goal": "", "mr": None,
                     "next": {"step": "goal", "owner": "me", "action": "no MR and no goal"}, "agent": {"state": "none"}})  # a scan from before
(STATE / "last.json").write_text(json.dumps(last))
live = {w["worktreeId"]: (w, greenlight.primary_agent(w.get("agents"))) for w in LIVE}
with mock.patch.object(dash, "host_metrics_now", return_value=None), mock.patch.object(dash, "usage_now", return_value=[]):
    snap = dash.snapshot(live=live)
names = {p["name"] for p in snap["pucks"]} | {t["name"] for t in snap["trees"]}
assert {"wt-4748", "wt-5000", "wt-5001", "feat-x", "repo"} <= names and not names & {"wt-4265", "land-L1"}, names
with mock.patch.object(dash.ade.get("native"), "call", return_value={"worktrees": LIVE}), \
        mock.patch.object(dash, "mark_external"):
    basement = {t["name"] for t in dash.trees([])}
assert {"wt-4748", "wt-5000", "wt-5001", "feat-x", "repo"} <= basement and not basement & {"wt-4265", "land-L1"}, basement
DETACHED["comment"] = "rsi landing tree"  # a goal set on a detached scratch tree brings it back
with mock.patch.object(dash, "host_metrics_now", return_value=None), mock.patch.object(dash, "usage_now", return_value=[]):
    assert "land-L1" in {t["name"] for t in dash.snapshot(live=live)["trees"]}
print("scratch pages ok")

# ---- review fixes: the dash reads the goal as the scan does, a hidden row is never "removed", a home under /tmp hides nothing
row = {"id": "id-wt-4265", "name": "wt-4265", "path": WTS[0]["path"], "goal": "land it (backfilled)", "mr": None}
assert "wt-4265" in {r["name"] for r in dash.live_rows([row], live)}  # a backfilled goal on the scan row keeps it
WTS[0]["comment"] = "dispatched 2026-12-01"  # an old status line is no goal on either side: not re-added as a goal-only puck
assert "wt-4265" not in {r["name"] for r in dash.live_rows([], live)}
with forge():
    res = greenlight.scan(save=True, reuse=False)  # last.json still has the stale wt-4265 row from above
assert "wt-4265" not in {r["name"] for r in res["rows"]} and "wt-4265" not in res["gone"], res["gone"]
WTS[0]["comment"] = ""
_roots, ade_common.SCRATCH_ROOTS = ade_common.SCRATCH_ROOTS, None
_home = tempfile.mkdtemp()  # HOME=/tmp/x (a repro, a container): its worktrees are yours, not scratch
with mock.patch.dict(os.environ, {"HOME": _home, "XDG_CACHE_HOME": _home}):
    assert not ade_common.scratch_path(os.path.join(_home, ".worktrees", "repo", "feat"))
    assert ade_common.scratch_path(os.path.join(_home, ".cache", "tool", "tree"))
# a home reached through a symlinked root (macOS: /var/folders -> /private/var/folders): the unresolved root holds it too
_real = os.path.realpath(tempfile.mkdtemp())
os.symlink(_real, _link := os.path.join(tempfile.mkdtemp(), "link"))
os.mkdir(os.path.join(_real, "home"))
with mock.patch.dict(os.environ, {"HOME": os.path.join(_link, "home"), "XDG_CACHE_HOME": _link}):
    assert not ade_common.scratch_path(os.path.join(_link, "home", ".worktrees", "repo", "feat")), ade_common.scratch_roots()
    assert ade_common.scratch_path("/var/tmp/tool/tree")  # a root that does not hold home still hides
ade_common.SCRATCH_ROOTS = _roots
print("review fixes ok")

# ---- #1063: scratch_roots() must never probe disk via tempfile.gettempdir() (fails with FileNotFoundError on full disk)
import errno  # noqa: E402

_roots, ade_common.SCRATCH_ROOTS = ade_common.SCRATCH_ROOTS, None
_saved_tempdir = tempfile.tempdir
_first, _second = (os.path.realpath(tempfile.mkdtemp(dir=_tmp)) for _ in range(2))
try:
    tempfile.tempdir = None
    with (
        mock.patch.dict(os.environ, {"TMPDIR": _first, "TEMP": "", "TMP": ""}),
        mock.patch("os.open", side_effect=OSError(errno.ENOSPC, "No space left on device")),
    ):
        # Confirm stdlib tempfile.gettempdir() really raises FileNotFoundError under ENOSPC
        try:
            tempfile.gettempdir()
            raise AssertionError("expected tempfile.gettempdir() to fail under ENOSPC")
        except FileNotFoundError:
            pass
        roots = ade_common.scratch_roots()
        assert "/tmp" in roots and _first in roots, roots
        assert ade_common.scratch_path("/tmp/x/scratchpad/wt-1")
        assert ade_common.scratch_path(_first + "/x/wt-1")
    with mock.patch.dict(os.environ, {"TMPDIR": "relative/tmp", "TEMP": "", "TMP": ""}):
        assert not any(r.endswith("relative/tmp") for r in ade_common.scratch_roots())
    # only the folder Python would use: a TMP naming where your checkouts live must not hide them
    with mock.patch.dict(os.environ, {"TMPDIR": _first, "TEMP": _second, "TMP": _second}):
        assert _first in ade_common.scratch_roots() and _second not in ade_common.scratch_roots()
    # ... and like Python, past one that isn't there
    with mock.patch.dict(os.environ, {"TMPDIR": _first + "/gone", "TEMP": _second, "TMP": ""}):
        assert _second in ade_common.scratch_roots() and _first + "/gone" not in ade_common.scratch_roots()
    with mock.patch.dict(os.environ, {"TMPDIR": sys.executable, "TEMP": _second, "TMP": ""}):  # a file is no folder
        assert _second in ade_common.scratch_roots()
    with mock.patch.dict(os.environ, {"TMPDIR": _first, "TEMP": _second, "TMP": ""}), \
            mock.patch.object(ade_common.os, "access", side_effect=lambda p, _m: p != _first):  # nor one you can't write to
        assert _second in ade_common.scratch_roots() and _first not in ade_common.scratch_roots()
    with mock.patch.dict(os.environ, {"TMPDIR": "", "TEMP": os.path.relpath(_second), "TMP": _first}):
        assert _second in ade_common.scratch_roots() and _first not in ade_common.scratch_roots()
    _cwd, _gone = os.getcwd(), tempfile.mkdtemp(dir=_tmp)
    tempfile.tempdir = None  # mkdtemp cached it
    try:
        os.chdir(_gone)
        os.rmdir(_gone)
        with mock.patch.dict(os.environ, {"TMPDIR": ".", "TEMP": _second, "TMP": ""}):  # the folder a scan runs in was deleted
            assert _second in ade_common.scratch_roots()
    finally:
        os.chdir(_cwd)
finally:
    tempfile.tempdir = _saved_tempdir
    ade_common.SCRATCH_ROOTS = _roots
    os.rmdir(_first)
    os.rmdir(_second)
print("full-disk scratch_roots ok")
