"""A later review round reads only what changed since the last one (lifestage.review_scope, the `reviewed` step's brief)."""
import os, sys; sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
if __name__ != "__main__":
    import pytest
    pytest.skip("standalone test script; CI runs it in its own process", allow_module_level=True)
import tempfile; os.environ.update(GREENLIGHT_HOME=tempfile.mkdtemp(), GREENLIGHT_ME="octo", GREENLIGHT_MEMORY=tempfile.mkdtemp())  # never the real ~/.greenlight
import subprocess
import lifestage, orchestrate, ws_state

repo = tempfile.mkdtemp()


def git(*a):
    return subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.com", *a],
                          capture_output=True, text=True, check=True).stdout.strip()


def commit(f, msg):
    with open(os.path.join(repo, f), "w") as fh:
        fh.write(msg)
    git("add", f)
    git("commit", "-qm", msg)
    return git("rev-parse", "HEAD")


def run(scope):  # the command the scope tells the reviewers to read, run for real
    cmd = scope.split("`")[1].split()
    return subprocess.run(cmd[:1] + ["-C", repo] + cmd[1:], capture_output=True, text=True, check=True).stdout


git("init", "-qb", "main")
main1 = commit("base.txt", "base")
git("update-ref", "refs/remotes/origin/main", main1)
git("checkout", "-qb", "feat")
r1 = commit("feature.txt", "feature")

# first round, or nothing on record: the whole diff
assert "whole diff" in lifestage.review_scope(repo, "main", r1, None)
lifestage.reviewed_save("octo/app", 1, r1, "main")
rec = lifestage.record("reviewed", {"name": "octo/app#1"})
assert rec["sha"] == r1 and rec["target"] == "main", rec
# the round's own head again (its findings may be lost), another target, or a commit this checkout lacks: the whole diff
assert "whole diff" in lifestage.review_scope(repo, "main", r1, rec)
assert "whole diff" in lifestage.review_scope(repo, "main", r1, {"sha": r1[:12], "target": "main"})
r2 = commit("fix.txt", "fix")
assert "whole diff" in lifestage.review_scope(repo, "release", r2, rec)
assert "whole diff" in lifestage.review_scope(repo, "main", r2, {"sha": "deadbeef" * 5, "target": "main"})

# a fix pushed on top: only the fix
s = lifestage.review_scope(repo, "main", r2, rec)
assert f"git diff {r1}..{r2}" in s, s
out = run(s)
assert "fix.txt" in out and "feature.txt" not in out and "base.txt" not in out, out

# main moves on and the branch is rebased onto it, with one more fix: main's commit stays out of the scope
git("checkout", "-q", "main")
main2 = commit("main-only.txt", "main moved")
git("update-ref", "refs/remotes/origin/main", main2)
git("checkout", "-q", "feat")
git("rebase", "-q", "main")
r3 = commit("fix2.txt", "second fix")
s = lifestage.review_scope(repo, "main", r3, rec)
assert f"git range-diff origin/main {r1} {r3}" in s, s
out = run(s)
assert "main moved" not in out and "second fix" in out and "> " in out, out  # main's commit isn't listed; the new fix is

# validation: a sha, an iid, a project and a target, or nothing is recorded
for bad in (("octo/app", 1, "HEAD", "main"), ("octo/app", "x", r1, "main"), ("", 1, r1, "main"), ("octo/app", 1, r1, "")):
    try:
        lifestage.reviewed_save(*bad)
        raise AssertionError(bad)
    except ValueError:
        pass

# the `reviewed` step's brief: the scope since the recorded round, and the command that records the next one
r = {"id": "id-rv", "name": "rv", "path": repo, "branch": "feat", "project": "octo/app", "forge": "github", "goal": "Merge #1: rv",
     "comment": "", "linked_mr": 1, "agent": {"state": "none", "type": None, "last": ""}, "life": {"at": "2.1"},
     "next": {"step": "reviewed", "owner": "agent", "action": "Run the three reviews"},
     "mr": {"iid": 1, "ref": "#1", "web_url": "https://example.test/pr/1", "title": "rv", "state": "opened", "role": "author",
            "sha": r3, "pipeline": "success", "failed_jobs": [], "conflicts": False, "threads": 0, "todo_threads": [],
            "source_branch": "feat", "target_branch": "main"}}
b = orchestrate.brief(r, ws_state.blank("rv"))
assert f"git range-diff origin/main {r1} {r3}" in b and f"reviewed octo/app 1 {r3} main" in b, b
b = orchestrate.brief(r | {"next": r["next"] | {"step": "ci_green"}}, ws_state.blank("rv"))
assert "Review scope" not in b  # only the `reviewed` step
# the record command the brief hands the agent, run as it is: the next round narrows from the head it recorded
lifestage._file("reviewed", "octo/app#1").unlink()
rec_cmd = orchestrate.brief(r, ws_state.blank("rv")).split("record the head they read: `")[1].split("`")[0]
r4 = commit("fix3.txt", "third fix")
subprocess.run(rec_cmd, shell=True, check=True, capture_output=True, env=os.environ)  # noqa: S602 - the brief's own command line
b = orchestrate.brief(r | {"mr": r["mr"] | {"sha": r4}}, ws_state.blank("rv"))
assert f"git diff {r3}..{r4}" in b and "git fetch origin main" in b, b
lifestage._file("reviewed", "octo/app#1").unlink()
assert "the whole diff" in orchestrate.brief(r, ws_state.blank("rv"))
print("ok")
