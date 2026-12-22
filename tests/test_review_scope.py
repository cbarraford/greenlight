"""A later review round reads only what changed since the last one (lifestage.review_scope, the `reviewed` step's brief,
prompts/review.md): a plain fix, a rebase, and a merge of the target with a hand-resolved conflict, against a real origin
whose target ref is stale when the brief is written."""
import os, sys; sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
if __name__ != "__main__":
    import pytest
    pytest.skip("standalone test script; CI runs it in its own process", allow_module_level=True)
import tempfile; os.environ.update(GREENLIGHT_HOME=tempfile.mkdtemp(), GREENLIGHT_ME="octo", GREENLIGHT_MEMORY=tempfile.mkdtemp())  # never the real ~/.greenlight
import contextlib, io, re, subprocess
import lifestage, orchestrate, ws_state

repo, up, bare = tempfile.mkdtemp(), tempfile.mkdtemp(), tempfile.mkdtemp()  # the checkout, another clone, origin


def git(*a, at=None):
    return subprocess.run(["git", "-C", at or repo, "-c", "user.name=t", "-c", "user.email=t@example.com", *a],
                          capture_output=True, text=True, check=True).stdout.strip()


def commit(f, msg, at=None):
    with open(os.path.join(at or repo, f), "w") as fh:
        fh.write(msg + "\n")
    git("add", f, at=at)
    git("commit", "-qm", msg, at=at)
    return git("rev-parse", "HEAD", at=at)


def sh(cmd):  # a command line from a brief or the prompt, run as the agent would: it has $(...) in it
    return subprocess.run(cmd, shell=True, cwd=repo, capture_output=True, text=True, check=True).stdout  # noqa: S602


def fails(cmd):  # a command that must exit nonzero with no output (never an empty or the working tree's diff)
    p = subprocess.run(cmd, shell=True, cwd=repo, capture_output=True, text=True)  # noqa: S602 - a brief's or the prompt's command
    assert p.returncode and not p.stdout, (cmd, p.returncode, p.stdout)


def run(scope, head):  # the command the scope tells the reviewers to read, with the base the round's fetch printed
    return sh(scope.split("`")[1].replace("<base>", git("merge-base", "origin/main", head)))


def move_main(f, text):  # main moves on in another clone; this checkout's origin/main stays stale until a fetch
    git("pull", "-q", "origin", "main", at=up)
    commit(f, text, at=up)
    git("push", "-q", "origin", "main", at=up)


git("init", "-q", "--bare", "-b", "main", at=bare)
git("init", "-qb", "main")
git("remote", "add", "origin", bare)
commit("base.txt", "base")
c0 = commit("value.txt", "base value")
git("push", "-q", "origin", "main")
git("fetch", "-q", "origin")
git("clone", "-q", bare, up)
git("checkout", "-qb", "feat")
r1 = commit("feature.txt", "feature")

# first round, or nothing on record: the whole diff
assert "whole diff" in lifestage.review_scope("main", r1, None)
lifestage.reviewed_save("octo/app", 1, r1, "main", c0)
rec = lifestage.record("reviewed", {"name": "octo/app#1"})
assert (rec["sha"], rec["target"], rec["base"]) == (r1, "main", c0), rec
# the round's own head again (nothing to narrow to), another target, or a record with no base: the whole diff
assert "whole diff" in lifestage.review_scope("main", r1, rec)
assert "whole diff" in lifestage.review_scope("main", r1, rec | {"sha": r1[:12]})
r2 = commit("fix.txt", "fix")
assert "whole diff" in lifestage.review_scope("release", r2, rec)
assert "whole diff" in lifestage.review_scope("main", r2, {"sha": r1, "target": "main"})

# a fix pushed on top: only the fix
out = run(lifestage.review_scope("main", r2, rec), r2)
assert "fix.txt" in out and "feature.txt" not in out and "base.txt" not in out, out

# main moves on and the branch is rebased onto it, with one more fix: main's change stays out of the scope
move_main("main-only.txt", "main moved")
git("fetch", "-q", "origin")
git("rebase", "-q", "origin/main")
r3 = commit("fix2.txt", "second fix")
out = run(lifestage.review_scope("main", r3, rec), r3)
# no command handed to the reviewers, its whole-diff fallback included, reads a ref a fetch can move mid-round
assert all("origin/" not in lifestage.review_scope("main", h, x) for h, x in ((r3, rec), (r3, None))), lifestage.review_scope("main", r3, rec)
assert "fix2.txt" in out and "fix.txt" in out and "main-only.txt" not in out and "feature.txt" not in out, out

# validation: a sha, an iid, a project, a target and a base sha, or nothing is recorded
for bad in (("octo/app", 1, "HEAD", "main", c0), ("octo/app", "x", r1, "main", c0), ("", 1, r1, "main", c0), ("octo/app", 1, r1, "", c0),
            ("octo/app", 1, r1, "main", "<base>"), ("octo/app", 1, r1, "main", "")):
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
assert f'git merge-tree --write-tree {r1} "<base>"' in b and f"reviewed octo/app 1 {r3} main" in b, b
b = orchestrate.brief(r | {"next": r["next"] | {"step": "ci_green"}}, ws_state.blank("rv"))
assert "Review scope" not in b  # only the `reviewed` step
# the record command the brief hands the agent, run as it is from the worktree: the next round narrows from the head it recorded
lifestage._file("reviewed", "octo/app#1").unlink()
r4 = commit("value.txt", "feature value")
b = orchestrate.brief(r | {"mr": r["mr"] | {"sha": r4}}, ws_state.blank("rv"))
fetch = b.split("Review scope")[1].split("`")[1]
assert fetch == f"git fetch origin main && git merge-base origin/main {r4}", fetch
read_base = sh(fetch).strip()  # what the round's fetch step prints, kept to the end
rec_cmd = b.split("never one taken again now: `")[1].split("`")[0]
assert rec_cmd.endswith(" <base>"), rec_cmd
rec_cmd = rec_cmd.replace("<base>", read_base)
subprocess.run(rec_cmd, shell=True, cwd=repo, check=True, capture_output=True, env=os.environ)  # noqa: S602 - the brief's own command line
base = lifestage.record("reviewed", {"name": "octo/app#1"})["base"]
assert base == git("rev-parse", "origin/main") != c0, base
# the same CLI in-process (coverage can't see the subprocess): a short or bad argv prints the usage, a good one records
here, argv = os.getcwd(), sys.argv
os.chdir(repo)
try:
    for bad in (["reviewed", "octo/app", "1"], ["reviewed", "octo/app", "1", r4, "main"]):
        sys.argv = ["lifestage.py", *bad]
        try:
            lifestage.main()
            raise AssertionError(bad)
        except SystemExit as e:
            assert "usage: lifestage.py reviewed" in str(e.code), e.code
    sys.argv = ["lifestage.py", "reviewed", "octo/app", "1", r4, "main", base]
    with contextlib.redirect_stdout(io.StringIO()) as so:
        lifestage.main()
    assert f'"reviewed": "{r4}"' in so.getvalue(), so.getvalue()
finally:
    os.chdir(here)
    sys.argv = argv
assert lifestage.record("reviewed", {"name": "octo/app#1"})["base"] == base
# the scope line never fixes the reviewer count: a later round's fix review is one or three by the step's own rule
line = orchestrate._review_round(r, r["mr"])
assert "give the reviewers the step calls for" in line and "three reviewers" not in line, line
# no head sha, target, iid or project on the MR: no scope line at all
assert orchestrate._review_round(r, r["mr"] | {"sha": ""}) == "" == orchestrate._review_round(r | {"project": ""}, r["mr"])
# the round limit (issue 668): the bundled greenlight lifecycle words it, and the `reviewed` brief quotes it once, through
# the step's own action (greenlight._check_custom puts the step's whole text there), so a user copy's own text is what it quotes
import greenlight
(greenlight.STATE / "lifecycles").mkdir(parents=True, exist_ok=True)
(greenlight.STATE / "lifecycles" / "greenlight.md").write_text((greenlight.ROOT / ".greenlight" / "lifecycle.md").read_text())
RULE = ("Three re-reviews is the limit, and it's final: never ask the user for another one. While a re-review confirms a blocking "
        "finding, fix it, push and re-review, up to the third.")
PUSH = "Never ask whether to push a tested fix."
LAST = ("Fix any blocking finding the third confirms too (with a test when it's logic), run the local gates, push through the push gate "
        "without asking, list it in the PR as fixed after the last review, add the label and move on")
ASK = ("Ask the user, once it's pushed and before adding the label, only when the third confirmed a security hole, lost or corrupted "
       "data, or a blocking finding an earlier round had already fixed, and ask about that finding.")
gl = r | {"project": "cbarraford/greenlight"}
owner, action, _ = greenlight._check_custom("reviewed", gl["mr"] | {"labels": []}, gl)
assert owner == "agent" and RULE in action and PUSH in action and "each round's confirmed blocking count" in action, action
gb = orchestrate.brief(gl | {"next": {"step": "reviewed", "owner": owner, "action": action}}, ws_state.blank("rv"))
assert all(gb.count(s) == 1 for s in (RULE, PUSH, LAST, ASK)), gb  # the last round's fix, push and label, and its one question
assert gb.count("Three re-reviews is the limit") == 1 and RULE in gb and "otherwise ask the user" not in gb and "Review scope" in gb, gb
assert greenlight._check_custom("reviewed", gl["mr"] | {"labels": ["reviewed"]}, gl) is None  # labelled: the step is done

# main edits the same line, and the author merges it in elsewhere, resolving the conflict to text in neither parent; this
# checkout fetches only the branch, so origin/main is stale when the brief is written
move_main("value.txt", "main value")
commit("main-only2.txt", "main only again", at=up)
git("push", "-q", "origin", "main", at=up)
git("push", "-q", "origin", "feat")
git("fetch", "-q", "origin", at=up)
git("checkout", "-qb", "feat", "origin/feat", at=up)
subprocess.run(["git", "-C", up, "merge", "-q", "main"], capture_output=True)  # conflicts on value.txt
commit("value.txt", "RESOLVED BY HAND", at=up)
git("push", "-q", "origin", "feat", at=up)
git("fetch", "-q", "origin", "feat")
git("reset", "-q", "--hard", "origin/feat")
r5 = git("rev-parse", "HEAD")
assert git("merge-base", "--is-ancestor", r4, r5) == "" and "main-only2.txt" not in git("ls-tree", "--name-only", "origin/main")
b = orchestrate.brief(r | {"mr": r["mr"] | {"sha": r5}}, ws_state.blank("rv"))
scope = b.split("Review scope")[1]
fetch, raw = scope.split("`")[1], scope.split("`")[3]
assert fetch == f"git fetch origin main && git merge-base origin/main {r5}", scope
assert "origin/" not in raw, raw  # the reviewers read against the printed base, never a ref any fetch can move mid-round
read_base = sh(fetch).strip()  # the base this round read: main's tip, with main-only2.txt
cmd = raw.replace("<base>", read_base)
out = sh(cmd)
assert "RESOLVED BY HAND" in out and "main-only2.txt" not in out and "feature.txt" not in out, out

# the reviewer prompt (dash.py fills it the same way, the base from my last GitLab diff note): the same command, the same scope
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "prompts", "review.md")) as fh:
    review_md = fh.read()


def prompt(last_base):
    filled = {"last_review_sha": r4, "last_review_base": last_base, "sha": r5, "target": "main"}
    text = re.sub(r"\{(\w+)\}", lambda m: filled.get(m[1], m[0]), review_md)
    return text, re.search(r"addressed: (git merge-base --is-ancestor .+? \S+) \(", text)[1]


text, prompt_cmd = prompt(base)
assert prompt_cmd == raw.replace("<base>", f"$(git merge-base origin/main {r5})"), (prompt_cmd, raw)
assert sh(prompt_cmd) == out
assert f"If {r4} is {r5} (nothing pushed since)" in text  # the same head reads empty, so the prompt sends it to the whole diff
# no base on record (a GitHub review carries none; dash.py fills "none"): the command fails, so the reviewer reads the whole diff
fails(prompt("none")[1])

# when a git step fails (the last head force-pushed away, the base unknown, unfilled or empty, the head not fetched) it errors,
# never exits 0 with an empty diff, nor the working tree's diff when the checkout is dirty
with open(os.path.join(repo, "dirty.txt"), "w") as fh:
    fh.write("uncommitted\n")
git("add", "dirty.txt")
for broken in (cmd.replace(r4, "deadbeef" * 5), cmd.replace(read_base, "beef" * 10), cmd.replace(r5, "cafe" * 10), raw,
               raw.replace("<base>", "")):  # the base left out or empty too
    fails(broken)
git("rm", "-qf", "dirty.txt")

# the target rewritten under the last round (a stacked parent force-pushed back): its old commits come back into the PR
# unreviewed, so the command fails rather than hide them
git("push", "-qf", "origin", f"{c0}:main")
git("fetch", "-q", "origin")
for after in (raw.replace("<base>", sh(fetch).strip()), prompt_cmd):  # the brief's and the reviewer prompt's, which would otherwise hide main-only.txt
    fails(after)
assert "main-only.txt" in sh("git diff origin/main...HEAD")  # it is in the PR now

# the target rewound during a round, after its fetch and before its record (the push gate refetches a stale target): the
# round records the base it read, not the rewound one, so the next round's command fails rather than hide main's commits
lifestage.reviewed_save("octo/app", 1, r5, "main", read_base)
r6 = commit("fix3.txt", "third fix")
nxt = lifestage.review_scope("main", r6, lifestage.record("reviewed", {"name": "octo/app#1"})).split("`")[1]
fails(nxt.replace("<base>", sh(fetch.replace(r5, r6)).strip()))
assert "main-only2.txt" in sh(f"git diff origin/main...{r6}")

# the target moves mid-round onto a commit the head already has (a stacked parent pushing what its child was built on), and
# some fetch in the repo picks it up: the reviewers still read against the printed base, so that commit is in their diff
lifestage._file("reviewed", "octo/app#1").unlink()
parent = commit("parent.txt", "parent's commit")
r7 = commit("fix4.txt", "fourth fix")
whole = lifestage.review_scope("main", r7, None).split("`")[1]
printed = sh(fetch.replace(r5, r7)).strip()
git("push", "-q", "origin", f"{parent}:main")
git("fetch", "-q", "origin")
assert "parent.txt" in sh(whole.replace("<base>", printed)) and "parent.txt" not in sh(f"git diff origin/main...{r7}")
assert "the whole diff" in orchestrate.brief(r, ws_state.blank("rv"))

# a round whose fetch fails (origin unreachable) through the unattended lifecycle: each brief says to stop when the fetch prints
# nothing, and it does print nothing; a worker that recorded anyway can't (the record CLI refuses that empty base); the tick
# re-dispatches once, judged, then asks the user once, never a third launch
import types
from unittest import mock
import greenlight
lifestage.reviewed_save("octo/app", 2, r5, "main", read_base)
before = lifestage.record("reviewed", {"name": "octo/app#2"})
git("remote", "set-url", "origin", os.path.join(up, "gone.git"))
f = r | {"id": "id-rvf", "name": "rvf", "linked_mr": 2, "mr": r["mr"] | {"iid": 2, "ref": "#2", "web_url": "https://example.test/pr/2", "sha": r7}}
launched, pings, judged = [], [], []


def orca(*a, **kw):
    if a[:2] == ("worktree", "ps"):
        return {"worktrees": [{"worktreeId": "id-rvf", "branch": "feat", "comment": "", "linkedPR": 2, "agents": []}]}
    if a[:2] == ("agent", "launch"):
        launched.append(a[a.index("--prompt") + 1])
    return {}


def worker(prompt):  # the brief's first step: its fetch, which prints nothing, and the brief says to stop there
    scope = prompt.split("Review scope")[1]
    assert "if it prints nothing, stop and don't review" in scope, scope
    fails(scope.split("`")[1])
    rec_cmd = prompt.split("never one taken again now: `")[1].split("`")[0].replace("<base>", "")
    assert subprocess.run(rec_cmd, shell=True, cwd=repo, capture_output=True).returncode  # noqa: S602 - the brief's own command line
    f["agent"] = {"state": "done", "type": "claude", "last": "The fetch printed nothing: stopped, didn't review."}
    for d in (c := ws_state.load("rvf"))["dispatches"]:
        d["ts"] -= 600  # the launch settled long ago
    ws_state.save(c)


def tick():
    cards, _ = orchestrate.phase_cards([f])
    acts = orchestrate.plan([f], cards)
    assert all(a["do"] != "cmd" for a in acts), acts
    return orchestrate.act([f], cards, acts)


judge = types.SimpleNamespace(choice=lambda *a, **k: (judged.append(1), {"choice": "dispatch again", "index": 0, "probs": {}, "confidence": 0.95, "provider": "haiku"})[1])
with mock.patch.dict(sys.modules, {"decide": judge}), mock.patch.object(greenlight, "orca", orca), \
        mock.patch.object(orchestrate.harness, "unavailable", return_value=None), \
        mock.patch.object(orchestrate, "current_mr_state", orchestrate.scanned_mr_state), \
        mock.patch.object(greenlight, "ping", lambda text, key=None, ws=(), kind=None, **_kw: (pings.append((key, kind)), {"asked": "test"})[1]):
    ws_state.observe(f)
    for n in (1, 2):  # the first dispatch, then one retry of the same situation, judged once
        tick()
        assert len(launched) == n and len(judged) == n - 1 and not pings, (n, launched, judged, pings)
        worker(launched[-1])
    assert "An earlier attempt didn't move the step" in launched[1], launched[1]
    asked = tick()  # the judged retry didn't move it either: the user's, once, by rule (the judge isn't asked again)
    assert any(x.startswith("asked about rvf") and "didn't move it either" in x for x in asked), asked
    assert len(launched) == 2 and len(judged) == 1 and len(pings) == 1 and pings[0][1] == "agent-stuck" and pings[0][0].startswith("@stuck:rvf:"), pings
    assert tick() and len(launched) == 2 and len(pings) == 1, (launched, pings)  # waits on the answer, never a third launch
assert lifestage.record("reviewed", {"name": "octo/app#2"}) == before  # no round recorded for the head it never read
print("ok")
