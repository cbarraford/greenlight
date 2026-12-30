"""python3 test_find_mr.py: RowScanner.find_mr on a real git checkout whose branch tracks origin/main (wt's default), with
only the forge calls stubbed. A merged PR must stay found by the branch's own name; main is never looked up as a head; an
older finished PR from a reused branch name isn't taken for this workspace's work."""
import os, sys; sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
if __name__ != "__main__":
    import pytest
    pytest.skip("standalone test script; CI runs it in its own process", allow_module_level=True)
import os, tempfile; os.environ.update(GREENLIGHT_HOME=tempfile.mkdtemp(), GREENLIGHT_ME="octo")  # never the real ~/.greenlight
import subprocess
import greenlight, orchestrate

T = tempfile.mkdtemp()
ID = "tester"  # a bare name, not an address: the push gate blocks anything shaped like an email
ENV = {**os.environ, "GIT_AUTHOR_NAME": ID, "GIT_AUTHOR_EMAIL": ID, "GIT_COMMITTER_NAME": ID, "GIT_COMMITTER_EMAIL": ID,
       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def git(path, *a):
    return subprocess.run(["git", "-C", path, *a], capture_output=True, text=True, check=True, env=ENV).stdout.strip()


def commit(path, msg):
    git(path, "commit", "-q", "--allow-empty", "-m", msg)
    return git(path, "rev-parse", "HEAD")


origin, main = f"{T}/origin.git", f"{T}/main"
subprocess.run(["git", "init", "-q", "--bare", "-b", "main", origin], check=True, env=ENV)
subprocess.run(["git", "clone", "-q", origin, main], check=True, env=ENV, capture_output=True)
commit(main, "base")
git(main, "push", "-q", "origin", "main")
git(main, "remote", "set-head", "origin", "main")


def workspace(name, commits=1, track="main"):
    """A worktree like wt makes: branch from origin/main, tracking it; `commits` of its own."""
    path = f"{T}/{name}"
    git(main, "worktree", "add", "-q", "-b", name, path, "origin/main")
    git(path, "config", f"branch.{name}.merge", f"refs/heads/{track}")
    for i in range(commits):
        commit(path, f"{name} {i}")
    return path


def row(name, path, forge="github"):
    return {"id": name, "path": path, "branch": name, "forge": forge, "project": "octo/app", "linked_mr": None,
            "comment": "", "goal": "", "_base_branch": "main"}


calls = []
PRS = {}  # head branch -> newest PR number of any state; number -> (state, sha)


COMMITS = {}  # PR number -> its commits (GitHub)


def fake_gh(*a):
    if a[:3] == ("api", "--paginate", "--slurp"):  # a PR's commits, 100 a page
        cs = [{"sha": c} for c in COMMITS.get(int(a[3].split("/")[-2]), [])]
        return [cs[i:i + 100] for i in range(0, len(cs), 100)] or [[]]
    calls.append(("gh", a))
    head = a[a.index("--head") + 1]
    return [{"number": PRS[head]}] if head in PRS else []


VERSIONS = {}  # iid -> GitLab pushed heads


def fake_gl(path):
    if path.endswith("/versions?per_page=100"):
        return [{"head_commit_sha": h} for h in VERSIONS.get(int(path.split("/")[-2]), [])]
    calls.append(("gl", path))
    head = path.split("source_branch=")[1].split("&")[0]
    return [{"iid": PRS[head]}] if head in PRS else []


EXTRA = {}  # number -> more of its details


def fake_details(project, iid, forge="gitlab"):
    state, sha = PRS[iid]
    return {"iid": iid, "state": state, "sha": sha, "target_branch": "main", "_default_branch": "main",
            "author": {"username": "octo"}, **EXTRA.get(iid, {})}


greenlight.gh, greenlight.gl, greenlight.mr_details = fake_gh, fake_gl, fake_details


def scanner(open_by_branch=None):
    return greenlight.RowScanner(({} if open_by_branch is None else open_by_branch, {}, {}, {}), None, {}, {}, {}, False)


def heads():
    out = [c[1][c[1].index("--head") + 1] if c[0] == "gh" else c[1].split("source_branch=")[1].split("&")[0] for c in calls]
    calls.clear()
    return out


# 1. Squash-merged PR (the live #327 shape): the branch tracks main, the PR's head is the local tip. Found by its own
# name, and main is never asked for as a head, even with someone's open PR from main in the listing.
p = workspace("merged")
PRS.update({"merged": 327, 327: ("merged", git(p, "rev-parse", "HEAD"))})
mr = scanner({("octo/app", "main"): 99}).find_mr(row("merged", p))
assert mr and mr["iid"] == 327, mr
assert heads() == ["merged"]

# The real scan step: the board shows the merged PR, not "step 1 freeform, no MR".
r = row("merged", p) | {"name": "merged", "agent": {"state": "none", "type": None, "last": ""}, "linked_issue": None}
scanner({("octo/app", "main"): 99}).one(r)
assert (r.get("mr") or {}).get("iid") == 327 and r["next"]["step"] != "freeform", (r.get("mr"), r.get("next"))
assert r["branch_gone"] is False
heads()

# 2. Open PR from the branch, and an open PR from main in the listing: ours is taken, by the listing, no lookup.
p = workspace("open-one")
PRS.update({5: ("opened", "x")})
mr = scanner({("octo/app", "main"): 99, ("octo/app", "open-one"): 5}).find_mr(row("open-one", p))
assert mr["iid"] == 5 and heads() == []

# 3. Local tip behind the pushed head (pushed from elsewhere, squash-merged): still this workspace's work.
p = workspace("behind", commits=2)
ahead = git(p, "rev-parse", "HEAD")
git(p, "reset", "-q", "--hard", "HEAD~1")
PRS.update({"behind": 7, 7: ("merged", ahead)})
assert scanner().find_mr(row("behind", p))["iid"] == 7

# 4. Committed again after the merge: the PR head is in the branch's history, not on main. Still its PR.
p = workspace("after", commits=1)
PRS.update({"after": 8, 8: ("merged", git(p, "rev-parse", "HEAD"))})
commit(p, "follow-up")
assert scanner().find_mr(row("after", p))["iid"] == 8

# 5. Reused name, fresh branch with no commits of its own: an old merged PR of that name (head never on main, a squash)
# isn't this workspace's.
old = workspace("old-squash")
PRS.update({"reused": 9, 9: ("merged", git(old, "rev-parse", "HEAD"))})
p = workspace("reused", commits=0)
assert scanner().find_mr(row("reused", p)) is None
assert heads()[-1] == "reused"

# 6. Reused name with new commits of its own; the old PR was closed, its head unknown here.
p = workspace("reused2")
PRS.update({"reused2": 10, 10: ("closed", "0" * 40)})
assert scanner().find_mr(row("reused2", p)) is None

# 7. An old PR merged with a merge commit (its head is on main) and a fresh branch of the same name on top: not ours.
m = workspace("mc-old")
PRS.update({"mc": 11, 11: ("merged", git(m, "rev-parse", "HEAD"))})
git(main, "merge", "-q", "--no-ff", "mc-old", "-m", "merge")
git(main, "push", "-q", "origin", "main")
git(main, "fetch", "-q", "origin")
p = workspace("mc", commits=0)
assert scanner().find_mr(row("mc", p)) is None
p2 = workspace("mc2")  # and one with work of its own after that merge
PRS.update({"mc2": 12, 12: ("merged", git(m, "rev-parse", "HEAD"))})
assert scanner().find_mr(row("mc2", p2)) is None

# ... while the workspace whose PR that merge commit merged keeps it after committing a follow-up: its own reflog has the
# PR's head (it committed it), where mc's has main's commit only as the entry it was made from. Fetched or not, the same.
PRS.update({"mc-old": 17, 17: ("merged", git(m, "rev-parse", "HEAD"))})
assert scanner().find_mr(row("mc-old", m))["iid"] == 17
commit(m, "follow-up after the merge")
assert scanner().find_mr(row("mc-old", m))["iid"] == 17

# Review (#345): an old PR fast-forwarded onto main, then a fresh branch of its name made from main at its head with new
# work of its own: not that PR's.
f = workspace("ff-old")
git(main, "merge", "-q", "--ff-only", "ff-old")
git(main, "push", "-q", "origin", "main")
git(main, "fetch", "-q", "origin")
PRS.update({"ff": 20, 20: ("merged", git(f, "rev-parse", "HEAD"))})
p = workspace("ff")
assert scanner().find_mr(row("ff", p)) is None
commit(f, "follow-up after the fast-forward")  # the PR's own workspace, though, keeps it
PRS.update({"ff-old": 20})
assert scanner().find_mr(row("ff-old", f))["iid"] == 20

# Review (#345): GitHub, a commit made on the forge (a suggestion, "Update branch") is the PR's head and was never fetched:
# the local tip is one of the PR's commits, so it's this work. A reused name's tip isn't among the old PR's commits.
p = workspace("forge-commit")
PRS.update({"forge-commit": 21, 21: ("merged", "c" * 40)})
assert scanner().find_mr(row("forge-commit", p)) is None
COMMITS[21] = [git(p, "rev-parse", "HEAD"), "c" * 40]
assert scanner().find_mr(row("forge-commit", p))["iid"] == 21
COMMITS[9] = [git(old, "rev-parse", "HEAD")]
assert scanner().find_mr(row("reused", f"{T}/reused")) is None

# Review (#345, 3820bad3): an old PR A -> B squash-merged, its name reused for A -> C (built on its first commit): A is
# behind the tip and off main, but a listed commit behind the tip proves nothing. The tip behind a listed commit does.
a = workspace("shared-old")
b = commit(a, "B")
PRS.update({"shared": 23, 23: ("merged", "a" * 40)})
COMMITS[23] = [git(a, "rev-parse", "HEAD~1"), b]
p = f"{T}/shared"
git(main, "worktree", "add", "-q", "-b", "shared", p, git(a, "rev-parse", "HEAD~1"))
git(p, "config", "branch.shared.merge", "refs/heads/main")
commit(p, "C")
assert scanner().find_mr(row("shared", p)) is None
git(p, "reset", "-q", "--hard", "HEAD~1")  # the tip is A, behind B, the only commit listed (B was pushed from elsewhere)
COMMITS[23] = [b]
assert scanner().find_mr(row("shared", p))["iid"] == 23

# ... and the tip is found past GitHub's first page of 100 commits.
p = workspace("long-pr")
PRS.update({"long-pr": 24, 24: ("merged", "9" * 40)})
COMMITS[24] = [f"{i:040x}" for i in range(150)] + [git(p, "rev-parse", "HEAD")]
assert scanner().find_mr(row("long-pr", p))["iid"] == 24

# Review (#345): an open PR the listing missed (opened mid-scan), pushed from elsewhere: taken without the commit check.
p = workspace("open-late")
PRS.update({"open-late": 22, 22: ("opened", "b" * 40)})
assert scanner().find_mr(row("open-late", p))["iid"] == 22
heads()

# 8. Pushed under another name (branch.<b>.merge names it): looked up by that name, trusted as before.
p = workspace("local-name", track="pushed-name")
PRS.update({"pushed-name": 13, 13: ("merged", "f" * 40)})
assert scanner().find_mr(row("local-name", p))["iid"] == 13 and heads()[-1] == "pushed-name"

# 9. GitLab: the same merged case through the GitLab lookup (source_branch, never main).
p = workspace("gl-merged")
PRS.update({"gl-merged": 14, 14: ("merged", git(p, "rev-parse", "HEAD"))})
assert scanner().find_mr(row("gl-merged", p, forge="gitlab"))["iid"] == 14
assert heads() == ["gl-merged"]

# GitLab rebased the MR before merging: its final sha is new, but a pushed version is the local tip.
p = workspace("gl-rebased")
PRS.update({"gl-rebased": 16, 16: ("merged", "e" * 40)})
assert scanner().find_mr(row("gl-rebased", p, forge="gitlab")) is None  # no version holds the tip: not this work
VERSIONS[16] = ["e" * 40, git(p, "rev-parse", "HEAD")]
assert scanner().find_mr(row("gl-rebased", p, forge="gitlab"))["iid"] == 16
heads()

# A comment's !N is the workspace's own MR, but not one it only waits for: that falls through to the branch lookup.
p = workspace("gl-waits")
PRS.update({n: ("opened", f"{n:040x}") for n in (5, 6, 129)})
for text in ("Fix the parser (after !5)", "Fix the parser (after !5, !6)", "Depends on MR !5 and !6: fix the parser", "Fix the parser; blocked by !5",
             "Fix the parser once !5 merges", "Pause until !5 merges", "Wait for both !5 and !6 to merge, then rebase",
             "Fix the parser after !5 merges and !6 lands", "Pause until !5 is merged and !6 merges",
             "Fix the parser; don't merge until !5 lands", "Pause until CI is fixed and !5 merges", "Land !5 first"):
    assert scanner().find_mr(row("gl-waits", p, forge="gitlab") | {"comment": text, "goal": text}) is None, text
PRS.update({"gl-waits": 26, 26: ("merged", git(p, "rev-parse", "HEAD"))})
assert scanner().find_mr(row("gl-waits", p, forge="gitlab") | {"comment": "Fix the parser (after !5)"})["iid"] == 26
for text in ("Thread !129 — dispatched 2026-01-02", "Merge !129 (after !5)", "Pause until !5 merges. Merge !129", "(after !5) Review !129: fix",
             "Wait for !5 to merge, then rebase !129", "Pause until !5 merges and merge !129", "Once !5 merges, !129 can go",
             "Waiting on !129 CI", "Once !129 is green, merge it", "Wait for 2 approvals on !129, then merge"):
    assert scanner().find_mr(row("gl-waits", p, forge="gitlab") | {"comment": text})["iid"] == 129, text
heads()

# No upstream at all, or a path git can't read (uitest's rich-forge fixture is a plain folder): its own name, trusted as
# before, with no commit check.
p = workspace("untracked")
git(p, "config", "--unset", "branch.untracked.merge")
PRS.update({"untracked": 19, 19: ("merged", "d" * 40)})
assert scanner().find_mr(row("untracked", p))["iid"] == 19
os.makedirs(f"{T}/plain")
assert scanner().find_mr(row("untracked", f"{T}/plain"))["iid"] == 19
assert greenlight.lookup_branch(row("untracked", f"{T}/plain")) == ("untracked", True)
heads()

# 10. origin/HEAD unset and no _base_branch: main is still never a lookup head.
git(main, "remote", "set-head", "origin", "-d")
p = workspace("no-head")
PRS.update({"no-head": 15, 15: ("merged", git(p, "rev-parse", "HEAD"))})
assert scanner().find_mr(row("no-head", p) | {"_base_branch": ""})["iid"] == 15 and heads() == ["no-head"]
assert greenlight.lookup_branch(row("no-head", p) | {"path": "/missing"}) == ("no-head", True)

# The verifier's repro (no origin/HEAD, no _base_branch): a fresh branch at an older main commit that an old squash-merged
# PR of its name was built on (the tip is an ancestor of that head) is still not that PR's. main is found by name.
old_base = git(main, "rev-parse", "HEAD")
o = workspace("stale-old")
git(main, "commit", "-q", "--allow-empty", "-m", "squash of stale-old")
git(main, "push", "-q", "origin", "main")
git(main, "fetch", "-q", "origin")
PRS.update({"stale": 18, 18: ("merged", git(o, "rev-parse", "HEAD"))})
p = f"{T}/stale"
git(main, "worktree", "add", "-q", "-b", "stale", p, old_base)
git(p, "config", "branch.stale.merge", "refs/heads/main")
assert scanner().find_mr(row("stale", p) | {"_base_branch": ""}) is None
# No default branch on the remote at all: only the exact tip counts, so the same row still isn't adopted, and an exact
# match still is.
main_sha = git(main, "rev-parse", "refs/remotes/origin/main")
git(main, "update-ref", "-d", "refs/remotes/origin/main")
assert scanner().find_mr(row("stale", p) | {"_base_branch": ""}) is None
assert scanner().find_mr(row("no-head", f"{T}/no-head") | {"_base_branch": ""})["iid"] == 15
git(main, "update-ref", "refs/remotes/origin/main", main_sha)
heads()

# 11. orchestrate's "did a PR open since the scan?" never asks for main either.
orchestrate.greenlight.gh = lambda *a: calls.append(("gh", a)) or []
assert orchestrate.branch_has_open_mr(row("merged", f"{T}/merged")) is False
assert heads() == ["merged"]

greenlight.gh = fake_gh  # 11 stubbed it to list nothing

# 12. GitLab rebased the branch's head H to H' and merged; the workspace then committed a follow-up on H. H is a listed
# version behind the tip, and the branch committed at H itself (its own reflog), so the MR stays this workspace's.
w = workspace("gl-rb")
H = git(w, "rev-parse", "HEAD")
commit(main, "main moves")
commit(main, "gl-rb 0 rebased")
git(main, "push", "-q", "origin", "main")
git(main, "fetch", "-q", "origin")
PRS.update({"gl-rb": 30, 30: ("merged", git(main, "rev-parse", "HEAD"))})
VERSIONS[30] = [H, git(main, "rev-parse", "HEAD")]
commit(w, "follow-up")
assert scanner().find_mr(row("gl-rb", w, forge="gitlab"))["iid"] == 30

# 13. A reused name made at an old fast-forward-merged head under another name, then renamed: the rename's reflog entry
# sits at that head, but it isn't the branch's own work, so the old PR isn't adopted.
f = workspace("ff2-old")
git(main, "merge", "-q", "--ff-only", "ff2-old")
git(main, "push", "-q", "origin", "main")
git(main, "fetch", "-q", "origin")
PRS.update({"ff2": 31, 31: ("merged", git(f, "rev-parse", "HEAD"))})
p = f"{T}/ff2"
git(main, "worktree", "add", "-q", "-b", "tmpname", p, "origin/main")
git(p, "branch", "-m", "tmpname", "ff2")
git(p, "config", "branch.ff2.merge", "refs/heads/main")
commit(p, "new work")
assert scanner().find_mr(row("ff2", p)) is None

# 14. A reused name made from an older main that then pulled (fast-forward) onto an old PR's merged head: pulling main
# isn't the branch's own work either.
old_main = git(main, "rev-parse", "origin/main")
p = f"{T}/ff3"
git(main, "worktree", "add", "-q", "-b", "ff3", p, old_main)
git(p, "config", "branch.ff3.merge", "refs/heads/main")
f3 = workspace("ff3-old")
git(main, "merge", "-q", "--ff-only", "ff3-old")
git(main, "push", "-q", "origin", "main")
git(main, "fetch", "-q", "origin")
PRS.update({"ff3": 32, 32: ("merged", git(f3, "rev-parse", "HEAD"))})
git(p, "merge", "-q", "--ff-only", "origin/main")
commit(p, "new work")
assert scanner().find_mr(row("ff3", p)) is None

# 15. The branch merged updated main into its work (a merge commit, not a fast-forward), pushed that head H, and the PR
# was merged with a merge commit; a local follow-up on H keeps it: H is on main and behind the tip, but the branch made it.
w = workspace("mergeup")
commit(main, "main moves on")
git(main, "push", "-q", "origin", "main")
git(w, "fetch", "-q", "origin")
git(w, "merge", "-q", "--no-ff", "--no-edit", "origin/main")
H = git(w, "rev-parse", "HEAD")
git(main, "fetch", "-q", f"{T}/mergeup", "mergeup")
git(main, "merge", "-q", "--no-ff", "--no-edit", "FETCH_HEAD")
git(main, "push", "-q", "origin", "main")
git(w, "fetch", "-q", "origin")
PRS.update({"mergeup": 33, 33: ("merged", H)})
commit(w, "follow-up")
assert scanner().find_mr(row("mergeup", w))["iid"] == 33

# 16. The branch's last commit is a revert (reflog "revert: ..."), merged with a merge commit, then a follow-up: still its own.
w = workspace("reverted", commits=0)
with open(f"{w}/f.txt", "w") as fh:
    fh.write("x\n")
git(w, "add", "f.txt")
commit(w, "add f")
git(w, "revert", "--no-edit", "HEAD")
H = git(w, "rev-parse", "HEAD")
git(main, "fetch", "-q", f"{T}/reverted", "reverted")
git(main, "merge", "-q", "--no-ff", "--no-edit", "FETCH_HEAD")
git(main, "push", "-q", "origin", "main")
git(w, "fetch", "-q", "origin")
PRS.update({"reverted": 34, 34: ("merged", H)})
commit(w, "follow-up")
assert scanner().find_mr(row("reverted", w))["iid"] == 34

# 17. A commit whose own message ends in ": Fast-forward" is still the branch's work (only a merge or pull's is a fast-forward).
w = workspace("ffmsg", commits=0)
H = commit(w, "Fix merge mode: Fast-forward")
assert H in greenlight._own_reflog(w, "ffmsg")

# 18. Moves that make no commit never count: a fetch into the branch, a lowercase fast-forward, a push into it.
assert not greenlight._made_commit("fetch origin main:foo: storing head") and not greenlight._made_commit("fetch: fast-forward")
assert not greenlight._made_commit("push") and not greenlight._made_commit("")
assert not greenlight._made_commit("merge origin/main: Fast-forward (no commit created; -m option ignored)")
assert not greenlight._made_commit("cherry-pick: fast-forward") and not greenlight._made_commit("pull --rebase origin main: Fast-forward")
assert greenlight._made_commit("pull --rebase (finish): refs/heads/x onto abc") and greenlight._made_commit("am: fix")

# 19. A name reused with `checkout -B` keeps the old branch's reflog: only entries since it was reset count, so its last
# PR (merged with a merge commit) isn't adopted.
w = workspace("resetreuse", commits=0)
H = commit(w, "old work")
git(main, "fetch", "-q", f"{T}/resetreuse", "resetreuse")
git(main, "merge", "-q", "--no-ff", "--no-edit", "FETCH_HEAD")
git(main, "push", "-q", "origin", "main")
git(w, "fetch", "-q", "origin")
PRS.update({"resetreuse": 35, 35: ("merged", H)})
git(w, "checkout", "-q", "-B", "resetreuse", "origin/main")
commit(w, "new work")
assert scanner().find_mr(row("resetreuse", w)) is None

# 20. The same with `git reset --hard origin/main`: entries before the reset aren't this branch's work any more.
w = workspace("hardreuse", commits=0)
H = commit(w, "old work")
git(main, "fetch", "-q", f"{T}/hardreuse", "hardreuse")
git(main, "merge", "-q", "--no-ff", "--no-edit", "FETCH_HEAD")
git(main, "push", "-q", "origin", "main")
git(w, "fetch", "-q", "origin")
PRS.update({"hardreuse": 36, 36: ("merged", H)})
git(w, "reset", "-q", "--hard", "origin/main")
commit(w, "new work")
assert scanner().find_mr(row("hardreuse", w)) is None

# 21. GitHub: the branch pushed H1, "Update branch" made H2 on the forge (never fetched), and it merged with a merge
# commit; a follow-up on H1 keeps the PR: H1 is a listed commit the branch made, now on main.
w = workspace("updbranch", commits=0)
H1 = commit(w, "work")
commit(main, "main moves")
git(main, "fetch", "-q", f"{T}/updbranch", "updbranch")
git(main, "merge", "-q", "--no-ff", "--no-edit", "FETCH_HEAD")
H2 = git(main, "rev-parse", "HEAD")  # stands in for the forge's head, which this checkout never fetched
git(main, "push", "-q", "origin", "main")
git(w, "fetch", "-q", "origin")
PRS.update({"updbranch": 37, 37: ("merged", "f" * 40)})
COMMITS[37] = [H1, "e" * 40]
commit(w, "follow-up")
assert scanner().find_mr(row("updbranch", w))["iid"] == 37
calls.clear()
print("ok")

# 14. A name reused after its PR ended, by a branch with no upstream (Greenlight's own worktrees): not that PR's work,
# commits or not. The same PR merged after the branch was made still is, pushed without an upstream.
for n, commits in (("again-fresh", 0), ("again-work", 1)):
    p = workspace(n, commits)
    git(p, "config", "--unset", f"branch.{n}.merge")
    PRS.update({n: 40, 40: ("merged", "d" * 40)})
    EXTRA[40] = {"merged_at": "2024-01-02T03:04:05Z"}
    assert scanner().find_mr(row(n, p)) is None, n
    EXTRA[40] = {"closed_at": "2024-01-02T03:04:05Z"}
    assert scanner().find_mr(row(n, p)) is None, n
    EXTRA[40] = {"merged_at": "2099-01-02T03:04:05Z"}
    assert scanner().find_mr(row(n, p))["iid"] == 40, n
    git(p, "config", f"branch.{n}.merge", f"refs/heads/{n}")  # a merged PR's branch checked out later pushes to it
    EXTRA[40] = {"merged_at": "2024-01-02T03:04:05Z"}
    assert scanner().find_mr(row(n, p))["iid"] == 40, n

# 15. A stranger's PR from their fork that shares the branch's name isn't this workspace's; checked out here, it is.
p = workspace("fix-typo")
git(p, "config", "--unset", "branch.fix-typo.merge")
PRS.update({"fix-typo": 41, 41: ("opened", "c" * 40)})
EXTRA[41] = {"fork": True, "author": {"username": "stranger"}}
assert scanner().find_mr(row("fix-typo", p)) is None
PRS[41] = ("opened", git(p, "rev-parse", "HEAD"))
assert scanner().find_mr(row("fix-typo", p))["iid"] == 41
EXTRA[41] = {"fork": True}
PRS[41] = ("opened", "c" * 40)
assert scanner().find_mr(row("fix-typo", p))["iid"] == 41  # my own fork's

greenlight.gh_open_prs = lambda proj: [
    {"number": 51, "headRefName": "mine", "isCrossRepository": True, "author": {"login": "octo"}},
    {"number": 52, "headRefName": "theirs", "isCrossRepository": True, "author": {"login": "stranger"}},
    {"number": 53, "headRefName": "team", "isCrossRepository": False, "author": {"login": "mate"}}]
assert greenlight._list_one_project(("github", "octo/app"))[1] == {("octo/app", "mine"): 51, ("octo/app", "team"): 53}
greenlight.gl_all = lambda path: [
    {"iid": 61, "source_branch": "theirs", "source_project_id": 9, "target_project_id": 1, "author": {"username": "stranger"}},
    {"iid": 62, "source_branch": "team", "source_project_id": 1, "target_project_id": 1, "author": {"username": "mate"}}]
assert greenlight._list_one_project(("gitlab", "octo/app"))[1] == {("octo/app", "team"): 62}

# 16. A branch cut from origin/develop, tracking it: the open develop -> main PR isn't its own.
p = workspace("feature", track="develop")
assert greenlight.lookup_branch(row("feature", p)) == ("feature", False)
assert scanner({("octo/app", "develop"): 50}).find_mr(row("feature", p)) is None

# 17. Stacked branch cut from origin/parent-feat (git autoSetupMerge sets branch.<child>.merge=refs/heads/parent-feat):
# pushed under its own name without -u -> looked up by its own name, prefers its own open PR, never adopts parent's PR,
# and isn't marked branch_gone when only origin/parent-feat is deleted.
parent_p = workspace("parent-feat")
git(parent_p, "push", "-q", "-u", "origin", "parent-feat")
child_p = f"{T}/child-feat"
git(main, "worktree", "add", "-q", "-b", "child-feat", child_p, "origin/parent-feat")
commit(child_p, "child work")
git(child_p, "push", "-q", "origin", "child-feat")  # no -u: still tracks refs/heads/parent-feat
assert greenlight.lookup_branch(row("child-feat", child_p)) == ("child-feat", True)
PRS.update({400: ("opened", git(parent_p, "rev-parse", "HEAD")), 500: ("opened", git(child_p, "rev-parse", "HEAD"))})
assert scanner({("octo/app", "parent-feat"): 400, ("octo/app", "child-feat"): 500}).find_mr(row("child-feat", child_p))["iid"] == 500
PRS.update({"parent-feat": 400, 400: ("merged", git(parent_p, "rev-parse", "HEAD"))})
assert scanner().find_mr(row("child-feat", child_p)) is None
git(main, "push", "-q", "origin", ":parent-feat")
git(main, "fetch", "-q", "--prune", "origin")
assert greenlight.upstream_gone(row("child-feat", child_p)) is False

# A branch cut from a different non-base branch AFTER that branch's PR ended isn't matched to that old PR.
after_p = workspace("cut-after", commits=0, track="parent-feat")
EXTRA[400] = {"merged_at": "2024-01-02T03:04:05Z"}
assert greenlight.born_after(after_p, "cut-after", "2024-01-02T03:04:05Z") is True
assert scanner().find_mr(row("cut-after", after_p)) is None

# 18. Review regressions: local-only remote=".", fork-clone upstream ref, unpushed stacked child not adopting
# merged parent PR, open_br > open_up when upstream != branch, rejected branch PR falling back to upstream, and
# look_up_branches batching both branch and upstream.
# 18a. Local-only tracking (branch.<local>.remote == "."): keeps own branch name, untrusted (holds_tip required).
dot_p = f"{T}/child-dot"
git(main, "worktree", "add", "-q", "--track", "-b", "child-dot", dot_p, "parent-feat")
assert git(dot_p, "config", "branch.child-dot.remote") == "."
assert greenlight.lookup_branch(row("child-dot", dot_p)) == ("child-dot", False)

# 18b. Unpushed stacked child (local commits on top of origin/parent-feat, no origin/unpushed-child):
# MUST NOT adopt parent-feat's merged PR #400 (neither when parent merged at parent_sha nor when parent was amended).
p2 = workspace("parent-unpushed")
git(p2, "push", "-q", "-u", "origin", "parent-unpushed")
p2_sha = git(p2, "rev-parse", "HEAD")
unpushed_child = f"{T}/child-unpushed"
git(main, "worktree", "add", "-q", "-b", "child-unpushed", unpushed_child, "origin/parent-unpushed")
commit(unpushed_child, "child local work")
PRS.update({"parent-unpushed": 401, 401: ("merged", p2_sha)})
assert scanner().find_mr(row("child-unpushed", unpushed_child)) is None
PRS[401] = ("merged", "e" * 40)  # parent amended/rebased before merge
assert scanner().find_mr(row("child-unpushed", unpushed_child)) is None

# 18c. Fresh 0-commit stacked child (before parent merged): MUST NOT adopt parent-unpushed's merged PR #401.
fresh_child = f"{T}/child-fresh-scan"
git(main, "worktree", "add", "-q", "-b", "child-fresh-scan", fresh_child, "origin/parent-unpushed")
PRS[401] = ("merged", p2_sha)
assert scanner().find_mr(row("child-fresh-scan", fresh_child)) is None

# 18d. upstream != r["branch"]: open_br preferred over open_up; own merged PR preferred when valid; rejected own PR
# falls back to valid upstream PR instead of returning None!
ren_p = workspace("pushed-ren")
git(ren_p, "push", "-q", "-u", "origin", "pushed-ren")
ren_sha = git(ren_p, "rev-parse", "HEAD")
git(ren_p, "branch", "-m", "pushed-ren", "local-ren")
assert greenlight.lookup_branch(row("local-ren", ren_p)) == ("pushed-ren", True)
PRS.update({501: ("opened", ren_sha), 502: ("opened", ren_sha)})
assert scanner({("octo/app", "pushed-ren"): 501, ("octo/app", "local-ren"): 502}).find_mr(row("local-ren", ren_p))["iid"] == 502
# Own PR #503 matches tip -> preferred over upstream PR #504
PRS.update({"local-ren": 503, 503: ("merged", ren_sha), "pushed-ren": 504, 504: ("merged", ren_sha)})
assert scanner().find_mr(row("local-ren", ren_p))["iid"] == 503
# Own PR #505 is an unrelated older merged PR (fails born_after) -> falls back to upstream PR #504!
PRS.update({"local-ren": 505, 505: ("merged", "d" * 40)})
EXTRA[505] = {"merged_at": "2024-01-02T03:04:05Z"}
assert scanner().find_mr(row("local-ren", ren_p))["iid"] == 504

# 18e. look_up_branches batches BOTH r["branch"] and upstream when upstream != r["branch"].
seen_batches = []
orig_gh_branch_prs = greenlight.gh_branch_prs


class _MissCache:
    def get_branch(self, *_a):
        return greenlight._BRANCH_MISS


try:
    greenlight.gh_branch_prs = lambda proj, branches, head_repo="": (seen_batches.append(set(branches)), {})[1]
    sc = greenlight.RowScanner(({}, {}, {}, {}), _MissCache(), {}, {}, {}, False)
    sc.look_up_branches([row("local-ren", ren_p)])
    assert seen_batches == [{"local-ren", "pushed-ren"}], seen_batches
finally:
    greenlight.gh_branch_prs = orig_gh_branch_prs

# 18f. Fork clone: refs/remotes/upstream/<branch> MUST NOT fool upstream_gone or lookup_branch when origin/<branch> is gone!
upstream_bare = f"{T}/upstream.git"
subprocess.run(["git", "init", "-q", "--bare", "-b", "main", upstream_bare], check=True, env=ENV)
git(main, "remote", "add", "upstream", upstream_bare)
git(main, "push", "-q", "upstream", "main")
fork_br = workspace("fork-gone")
git(fork_br, "push", "-q", "-u", "origin", "fork-gone")
git(fork_br, "push", "-q", "upstream", "fork-gone")
git(main, "push", "-q", "origin", ":fork-gone")
git(main, "fetch", "-q", "--prune", "origin")
git(main, "fetch", "-q", "upstream")
fork_row = row("fork-gone", fork_br) | {"_base_remote": "upstream", "_head_repo": "octo/app"}
assert greenlight.upstream_gone(fork_row) is True
org_child = f"{T}/org-child"
git(main, "worktree", "add", "-q", "-b", "org-child", org_child, "origin/parent-unpushed")
git(org_child, "push", "-q", "upstream", "org-child")
git(main, "fetch", "-q", "upstream")
assert greenlight.lookup_branch(row("org-child", org_child) | {"_base_remote": "upstream", "_head_repo": "octo/app"}) == (
    "parent-unpushed", True,
)

# 18g. Stacked child reset onto origin/parent (with OR without a later commit) or created from a commit SHA:
# MUST NOT adopt parent's merged PR (neither at parent_sha nor when parent was amended/rebased)!
reset_zero = f"{T}/child-reset-zero"
git(main, "worktree", "add", "-q", "-b", "child-reset-zero", reset_zero, "origin/parent-unpushed")
commit(reset_zero, "wip")
git(reset_zero, "reset", "-q", "--hard", "origin/parent-unpushed")
PRS.update({"parent-unpushed": 402, 402: ("merged", p2_sha)})
assert scanner().find_mr(row("child-reset-zero", reset_zero)) is None

reset_child = f"{T}/child-reset"
git(main, "worktree", "add", "-q", "-b", "child-reset", reset_child, "origin/parent-unpushed")
commit(reset_child, "wip")
git(reset_child, "reset", "-q", "--hard", "origin/parent-unpushed")
commit(reset_child, "child after reset")
PRS.update({"parent-unpushed": 402, 402: ("merged", "e" * 40)})
assert scanner().find_mr(row("child-reset", reset_child)) is None

switch_child = f"{T}/child-from-head"
git(main, "worktree", "add", "-q", "-b", "child-from-head", switch_child, p2_sha)
git(switch_child, "branch", "-q", "-u", "origin/parent-unpushed")
commit(switch_child, "child from sha")
assert scanner().find_mr(row("child-from-head", switch_child)) is None

# 18h. Slash-named parent ending in a BASE_NAMES segment (`feat/next`): unpushed child with local commit MUST NOT
# be treated as created from base and adopt the amended merged parent PR!
slash_parent = workspace("feat/next")
git(slash_parent, "push", "-q", "-u", "origin", "feat/next")
slash_child = f"{T}/child-slash-next"
git(main, "worktree", "add", "-q", "-b", "child-slash-next", slash_child, "origin/feat/next")
commit(slash_child, "child on feat/next")
PRS.update({"feat/next": 404, 404: ("merged", "d" * 40)})
assert scanner().find_mr(row("child-slash-next", slash_child)) is None

# 18i. Branch cut from origin/feat under another local name (e.g. local alias), committed and pushed to origin/feat,
# where GitLab rebased before merging -> VERSIONS holds local tip -> MUST still resolve!
gl_feat = workspace("gl-up-feat")
git(gl_feat, "push", "-q", "-u", "origin", "gl-up-feat")
gl_alias = f"{T}/gl-local-alias"
git(main, "worktree", "add", "-q", "-b", "gl-local-alias", gl_alias, "origin/gl-up-feat")
alias_tip = commit(gl_alias, "alias work pushed to gl-up-feat")
PRS.update({"gl-up-feat": 403, 403: ("merged", "a" * 40)})
VERSIONS[403] = ["a" * 40, alias_tip]
assert scanner().find_mr(row("gl-local-alias", gl_alias, forge="gitlab"))["iid"] == 403
# Negative: unpushed stacked child whose parent was rebased before merge (VERSIONS only has parent's commit, not child's)
gl_unpushed = f"{T}/gl-stacked-unpushed"
git(main, "worktree", "add", "-q", "-b", "gl-stacked-unpushed", gl_unpushed, "origin/gl-up-feat")
commit(gl_unpushed, "unpushed stacked child work")
assert scanner().find_mr(row("gl-stacked-unpushed", gl_unpushed, forge="gitlab")) is None
