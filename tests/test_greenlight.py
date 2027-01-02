"""python3 test_greenlight.py: lifecycle decisions on canned MRs (no network)."""
import os, sys; sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import os, tempfile; _tmp = tempfile.mkdtemp(); os.environ.update(GREENLIGHT_HOME=_tmp, GLAB_CONFIG_DIR=os.path.join(_tmp, "no-glab-cfg"), GREENLIGHT_ME="octo")  # before greenlight: never the real ~/.greenlight or glab
for _v in ("GITLAB_TOKEN", "GITLAB_ACCESS_TOKEN", "OAUTH_TOKEN"):
    os.environ.pop(_v, None)
import shutil, sys
import greenlight
import audit
# a graded pass: every required score and the docs tier's one gate (an ungraded "pass" files as uncertain)
GRADED = {"scores": {d: 4.5 for d in ("goal_fit", "surface_realism", "ergonomics", "proof_completeness")},
          "gates": [{"name": "lint", "ok": True}], "tier": "docs"}
assert greenlight.primary_agent([]) == {}
assert greenlight.primary_agent([{"state": "working", "updatedAt": 1}, {"state": "done", "updatedAt": 2}])["state"] == "working"
assert greenlight.primary_agent([{"state": "waiting", "updatedAt": 1}, {"state": "working", "updatedAt": 2}])["state"] == "working"
# Two active native panes tie-break on stable runStartedAt (not updatedAt, which redraws every second and ping-pongs)
assert greenlight.primary_agent([
    {"state": "working", "handle": "%1", "runStartedAt": 1000, "updatedAt": 9999},
    {"state": "working", "handle": "%2", "runStartedAt": 2000, "updatedAt": 5000},
])["handle"] == "%2"
assert greenlight.primary_agent([
    {"state": "working", "handle": "%1", "runStartedAt": 1000, "updatedAt": 5000},
    {"state": "working", "handle": "%2", "runStartedAt": 2000, "updatedAt": 9999},
])["handle"] == "%2"
# Idle panes: the newest session (the last dispatch) stands for the worktree, not the one whose status line repainted last
assert greenlight.primary_agent([
    {"state": "done", "handle": "%9", "createdAt": 1000, "updatedAt": 9999},  # yesterday's session, redrawn a moment ago
    {"state": "done", "handle": "%91", "createdAt": 5000, "updatedAt": 6000},
])["handle"] == "%91"
assert greenlight.primary_agent([  # an active one still comes first, however old
    {"state": "waiting", "handle": "%9", "createdAt": 1000, "runStartedAt": 1000},
    {"state": "done", "handle": "%91", "createdAt": 5000},
])["handle"] == "%9"
# Non-string handle tie-break never raises TypeError
assert greenlight.primary_agent([
    {"state": "working", "handle": 1, "runStartedAt": 1000},
    {"state": "working", "handle": "%2", "runStartedAt": 1000},
])["handle"] == 1
# waiting vs working both active: newer runStartedAt wins regardless of updatedAt
assert greenlight.primary_agent([
    {"state": "waiting", "handle": "%1", "runStartedAt": 2000, "updatedAt": 3000},
    {"state": "working", "handle": "%2", "runStartedAt": 1000, "updatedAt": 9999},
])["handle"] == "%1"
# Mixed panes with and without runStartedAt fall back to updatedAt / stateStartedAt cleanly
assert greenlight.primary_agent([
    {"state": "working", "handle": "%1", "updatedAt": 3000},
    {"state": "working", "handle": "%2", "runStartedAt": 2000, "updatedAt": 9999},
])["handle"] == "%1"
# Native active agent beats an external active agent even with an older runStartedAt
assert greenlight.primary_agent([
    {"state": "working", "handle": "%1", "runStartedAt": 1000},
    {"state": "working", "external": True, "pid": 42, "runStartedAt": 9000},
])["handle"] == "%1"
real_merge_verdict = audit.merge_verdict
audit.merge_verdict = lambda ws, mr: {"ok": True, "failed": [], "target_oid": "base1"}

greenlight.BOT = "review-bot"  # the release-train example has a review bot step
(greenlight.STATE / "lifecycles").mkdir()
shutil.copy(greenlight.ROOT / "examples/lifecycles/release-train.md", greenlight.STATE / "lifecycles/widgets.md")

U = lambda n: {"username": n}
def mr(**kw):
    base = {"iid": 1, "state": "opened", "author": U(greenlight.ME), "draft": False, "has_conflicts": False,
            "assignees": [U(greenlight.BOT)], "reviewers": [U(greenlight.BOT)], "milestone": {"title": "R"},
            "head_pipeline": {"status": "success", "web_url": "u"}, "blocking_discussions_resolved": True,
            "detailed_merge_status": "mergeable", "_discussions": [], "_approved_by": ["alice"],
            "sha": "abc", "target_branch": "main", "_default_branch": "main"}
    return base | kw
ws = lambda goal="": {"project": "acme/widgets", "goal": goal, "branch": "b"}
nxt = lambda m, w=None: (lambda r: (r["step"], r["owner"]))(greenlight.evaluate(w or ws(), m, {"title": "Release-9.9.9"}))
thread = lambda who, last: {"notes": [{"resolvable": True, "resolved": False, "author": U(who)}, {"author": U(last)}]}

# By default, auto_ready and auto_merge are opt-in (off): greenlight asks before marking ready or merging
assert nxt(mr()) == ("merge", "me")
assert nxt(mr(draft=True)) == ("ready", "me")
greenlight.CONFIG["auto_ready"] = True
greenlight.CONFIG["auto_merge"] = True
assert nxt(mr()) == ("merge", "greenlight")
assert nxt(mr(), ws("hold until release")) == ("merge", "me")
# a hold is something I wrote in the goal, never words in the MR title that "Merge !N: <title>" copies in
held = lambda title, goal, **kw: nxt(mr(title=title, **kw), ws(goal))[1] == "me"
t290 = "code_audit: dedupe against closed security-hold issues"
assert not held(t290, f"Merge !290: {t290}")  # was once held for its title
assert nxt(mr(title="Document the (parked) label"), ws("Merge !1: Document the (parked) label")) != ("parked", "parked")
assert nxt(mr(title="Document the (parked) label"), ws("Merge !1: Document the (parked) label.")) != ("parked", "parked")
assert nxt(mr(title="Document the (parked) label"), ws("Merge !1: Document the (parked) label. (parked)")) == ("parked", "parked")
t187 = "Batch: security-hold fixes for #11, #12, #13 (priority::0)"
assert not held(t187, f"Merge !187: {t187}")  # a batch MR
for t in ["feat: hold inbounds on solvency-gated chains until a solvent report covers them",
          "feat(acme): keep gas in vaults for the tokens they hold (VaultTokenGasReserve)",
          "ci: don't merge-train forks", "fix: keep draft_status in sync"]:
    assert not held(t, f"Merge !5: {t}") and not held(t, f"Merge !5: {t.upper()}"), t
assert not held("x", "Merge !5: x (security_hold, on-hold-list)")  # joined by - or _: a name, not an instruction
assert greenlight.intents({"comment": "Hold"}, {"title": "Hold"})["is_held"]  # ambiguous standalone comment stays an explicit safety hold
for extra in [" (hold)", " hold", " (hold until 3.22)", " — don't merge", " (do not merge)", " (don’t merge)", " (HOLD)"]:
    assert held(t290, f"Merge !290: {t290}{extra}"), extra
assert held("renamed since", f"Merge !290: {t290} (hold)")  # title edited after the goal was written: still held
assert held("Hold", "Merge !290: Hold\nHold until #67 merges")  # a second occurrence is an instruction
assert held("Hold", "Merge !12: Hold until QA signs off")  # a title prefix must not erase an explicit hold
assert held("Fix parser (hold until QA)", "Merge !66: Fix parser (hold until QA)")  # edited title must not absorb a goal's hold
assert not greenlight.intents({"goal": "Merge !12: Document the (parked) label (keep draft)", "comment": ""},
                              {"title": "Document the (parked) label"})["is_parked"]
assert not greenlight.intents({"goal": "Merge !12: Document the (parked) label (hold until QA)", "comment": ""},
                              {"title": "Document the (parked) label"})["is_parked"]
assert not greenlight.intents({"goal": "Merge !1: Hold inbound transactions.\nRun the smoke tests", "comment": ""},
                              {"title": "Hold inbound transactions"})["is_held"]
assert not greenlight.intents({"goal": "Merge #12: Document the (parked) label (run smoke tests first)", "comment": ""},
                              {"title": "Document the (parked) label"})["is_parked"]
assert not greenlight.intents({"goal": "Merge !12: Document the (parked) label — run smoke tests", "comment": ""},
                              {"title": "Document the (parked) label"})["is_parked"]
assert not greenlight.intents({"goal": "Merge !12: Hold inbound transactions — run smoke tests", "comment": ""},
                              {"title": "Hold inbound transactions"})["is_held"]
assert not greenlight.said({"goal": "Merge #1: Hold inbound transactions", "comment": "", "_goal_backfill": True},
                           {"title": "Throttle inbound transactions"}).strip()  # renamed generated title is not the user's hold
assert nxt(mr(title=t290), ws() | {"comment": f"Merge !290: {t290} (hold) — dispatched 2026-10-17"}) == ("merge", "me")  # old status line
assert nxt(mr(title="keep draft PRs as drafts", draft=True), ws("Merge !9: keep draft PRs as drafts")) == ("ready", "greenlight")
assert nxt(mr(title="x", draft=True), ws("Merge !9: x (stay draft)")) == ("ready", "me")
# every goal that says hold still holds, whatever its title
for goal in ["Merge !101: fix(app): SEC-001 - widget count overflows (hold)",
             "Merge !102: fix(core): SEC-002 - typo in the greeting (hold)",
             "Merge !103: fix(ui): SEC-003 - button is the wrong blue (hold)",
             "Merge !104: fix(docs): SEC-004 - broken link in the README (hold)",
             "Merge !105: fix(tools): SEC-005 - script prints twice (hold)"]:
    assert held(goal.split(": ", 1)[1].removesuffix(" (hold)"), goal), goal
for goal in ["Merge !106: feat(cart): add a coupon field (stay draft)",
             "Merge !107: chore: bump the base image (CVE-2000-0001) (stay draft)",
             "Merge !108: fix: upgrade the web server (CVE-2000-0002 and 5 more) (stay draft)"]:
    assert nxt(mr(title=goal.split(": ", 1)[1].removesuffix(" (stay draft)"), draft=True), ws(goal)) == ("ready", "me"), goal
assert nxt(mr(head_pipeline={"status": "failed", "web_url": "u"})) == ("ci_green", "agent")
assert nxt(mr(head_pipeline={"status": "running", "web_url": "u"})) == ("ci_green", "ci")
assert nxt(mr(has_conflicts=True)) == ("no_conflicts", "agent")
assert nxt(mr(reviewers=[])) == ("review_bot", "greenlight")
assert nxt(mr(milestone=None)) == ("milestone", "greenlight")
assert nxt(mr(draft=True)) == ("ready", "greenlight")
assert nxt(mr(draft=True), ws("Merge !1 (stay draft)")) == ("ready", "me")
remembered = {"wid": {"comment": "", "goal": "Merge !1: x (stay draft)"}}
assert greenlight.goal_with_backfill("", "wid", remembered) == ("Merge !1: x (stay draft)", False)
assert greenlight.goal_with_backfill("Review !1 — dispatched 2026-11-21", "wid", remembered) == ("Merge !1: x (stay draft)", False)
assert greenlight.goal_with_backfill("new user goal", "wid", remembered) == ("new user goal", True)
remembered = {"wid": {"comment": "", "goal": "Merge !12: old", "branch": "feature", "linked_mr": 12}}
assert greenlight.goal_with_backfill("", "wid", remembered, "feature", 34) == ("", True)
assert greenlight.goal_with_backfill("", "wid", remembered, "other-branch", 12) == ("", True)
scoped_backfill = {"wid": remembered["wid"] | {"forge": "github", "project": "octo/a"}}
# A paired host's worktree keeps its host in the scan row (its agents run there); this machine's leave the key out.
_wt = {"worktreeId": "wid", "displayName": "x", "path": "/x", "repoId": "r", "agents": []}
assert greenlight.workspace_row(_wt | {"hostId": "paired"}, "x", "github", "octo/a", {})[0]["hostId"] == "paired"
assert not greenlight.is_local(greenlight.workspace_row(_wt | {"hostId": "paired"}, "x", "github", "octo/a", {})[0])
for _local in ({}, {"hostId": "local"}, {"hostId": None}):
    assert "hostId" not in greenlight.workspace_row(_wt | _local, "x", "github", "octo/a", {})[0]
assert greenlight.goal_with_backfill("", "wid", scoped_backfill, "feature", 12, "github", "octo/a")[1] is False
assert greenlight.goal_with_backfill("", "wid", scoped_backfill, "feature", 12, "github", "octo/b")[1] is True
assert greenlight.goal_with_backfill("", "wid", remembered, "feature", 12, "github", "octo/a")[1] is True
greenlight.backfills_update(lambda d: d.update({"old": {"goal": "old"}}))
snapshot = greenlight.backfills_load()["old"]
greenlight.backfills_update(lambda d: d.update({"new": {"goal": "new"}}))
greenlight.backfills_update(lambda d: d.pop("old", None) if d.get("old") == snapshot else None)
assert "new" in greenlight.backfills_load()  # pruning an old snapshot must not lose a concurrent new goal
assert nxt(mr(blocking_discussions_resolved=False)) == ("threads", "agent")
assert nxt(mr(detailed_merge_status="not_approved")) == ("approved", "reviewers")
assert nxt(mr(detailed_merge_status="merge_request_blocked", _approvals_left=2)) == ("approved", "reviewers")  # !5217
assert nxt(mr(detailed_merge_status="merge_request_blocked", _blocked_by=[5187])) == ("merge", "dependency")
assert nxt(mr(state="merged")) == ("done", "done")
other = dict(author=U("someone"))
assert nxt(mr(**other)) == ("review", "me")
assert nxt(mr(**other, _can_approve=False)) == ("review", "reviewers")  # my commits in it
assert nxt(mr(**other, _approved_by=[greenlight.ME])) == ("done", "done")
assert nxt(mr(**other, _discussions=[thread(greenlight.ME, greenlight.ME)])) == ("review", "author")
assert nxt(mr(**other, _discussions=[thread(greenlight.ME, "someone")])) == ("review", "me")
assert nxt(None) == ("goal", "me") and nxt(None, ws("build x")) == ("freeform", "agent")
assert nxt(mr(draft=True), ws() | {"comment": "Rebase !5008 (stay draft) — dispatched 2026-10-17"}) == ("ready", "me")
assert nxt(mr(_approved_by=[greenlight.BOT], _approvals_required=1)) == ("merge", "reviewers")  # a required approval met only by the bot
assert nxt(mr(_approved_by=[greenlight.BOT])) == ("merge", "me")  # the repo requires none: no reviewer to wait on, the merge is mine
assert "approv" not in greenlight.evaluate(ws(), mr(_approved_by=[greenlight.BOT]), None)["action"]
assert nxt(mr(draft=True), ws("Merge !5008 (stay draft, revisit 2999-01-01)")) == ("parked", "parked")
assert nxt(mr(draft=True), ws("Merge !5008 (stay draft, revisit 2000-01-01)")) == ("ready", "me")
# threads: only my reply hands a thread back to the reviewer; whoever else spoke last (a person or the review bot) waits on an agent
assert nxt(mr(_discussions=[thread("bob", "bob")])) == ("threads", "agent")  # human-opened, unanswered
assert nxt(mr(_discussions=[thread("bob", greenlight.BOT)])) == ("threads", "agent")  # the bot chimed in on a person's thread
bot_only = {"notes": [{"resolvable": True, "resolved": False, "author": U(greenlight.BOT)}]}
assert nxt(mr(_discussions=[bot_only])) == ("threads", "agent")  # bot-opened finding nobody answered
bot_again = {"notes": bot_only["notes"] + [{"author": U(greenlight.ME)}, {"author": U(greenlight.BOT)}]}
assert nxt(mr(_discussions=[bot_again])) == ("threads", "agent")  # the bot replied after me: still not fixed
assert nxt(mr(_discussions=[thread(greenlight.BOT, greenlight.ME)])) == ("threads", "reviewers")  # I answered the bot
assert nxt(mr(_discussions=[thread("bob", greenlight.ME)])) == ("threads", "reviewers")  # I answered the person
both = mr(_discussions=[thread("bob", greenlight.ME), bot_only])
assert nxt(both) == ("threads", "agent")
assert "(1 unresolved)" in greenlight.check("threads", both, ws(), None)[1]  # counts only the one waiting on me
pushed = {"notes": bot_only["notes"] + [{"author": U(greenlight.ME), "system": True}]}
assert nxt(mr(_discussions=[pushed])) == ("threads", "reviewers")  # GitLab's "changed this line" note for my push: as before, mine
assert nxt(None, ws("nightly loop (automation)")) == ("freeform", "working")
assert nxt(None, ws("Goal met: agy bypass already on")) == ("done", "done")  # its agent found nothing to ship
assert nxt(None, ws("build x; goal met: later")) == ("freeform", "agent")  # only the marker at the start counts
assert nxt(mr(), ws("Merge !5131 (parked)")) == ("parked", "parked")
assert nxt(mr(state="merged"), ws("Merge !5131 (parked)")) != ("parked", "parked")  # a finished MR still gets cleaned up
print("ok")
audit.merge_verdict = real_merge_verdict

# stale questions: a pinged workspace closes once it's gone or no longer waiting on me
import json
greenlight.ping("ws-a: merge?", "ws-a"); greenlight.ping("ws-b: goal?", "ws-b"); greenlight.ping("ws-c: delete?", "ws-c"); greenlight.ping("fyi"); greenlight.ping("blocking: review?", "@review-x!147")
row = lambda name, owner: {"id": name + "-id", "name": name, "next": {"owner": owner, "action": "x"}}
greenlight.close_stale([row("ws-a", "ci"), row("ws-b", "me")])
out = [json.loads(l) for l in (greenlight.STATE / "outbox.jsonl").read_text().splitlines()]
assert [o.get("key") for o in out[:5]] == ["ws-a", "ws-b", "ws-c", None, "@review-x!147"]
assert {o["resolve"]: o["why"] for o in out[5:]} == {"ws-a": "now ci: x", "ws-c": "workspace removed"}
assert set(greenlight.pinged()) == {"ws-b", "@review-x!147"}
greenlight.resolve("@review-x!147", "no longer blocking")
greenlight.ping("blocking: review again?", "@review-x!147")  # back within a day: deduped into existing record, no new banner
greenlight.ping("ws-b: changed again", "ws-b")  # same situation fingerprint: deduped, no new banner
greenlight.ping("ws-b: merge now?\nOptions: merge | hold", "ws-b", kind="merge-held")  # different kind/options: new banner
out = [json.loads(l) for l in (greenlight.STATE / "outbox.jsonl").read_text().splitlines()]
assert [o.get("text") for o in out[-2:]] == [None, "ws-b: merge now?\nOptions: merge | hold"]
greenlight.ping("ws-dup: merge?", "ws-dup")
before = len((greenlight.STATE / "outbox.jsonl").read_text().splitlines())
greenlight.pinged({k: v for k, v in greenlight.pinged().items() if k != "ws-dup"})  # crash after outbox, before key write
greenlight.ping("ws-dup: merge?", "ws-dup")
assert len((greenlight.STATE / "outbox.jsonl").read_text().splitlines()) == before and "ws-dup" in greenlight.pinged()
greenlight.resolve("ws-dup", "question resolved")
greenlight.ping("ws-dup: merge?", "ws-dup")  # recently resolved without answer: silently reopens record in place, no new banner
dup_banners = [e for e in greenlight.outbox_events() if e.get("key") == "ws-dup" and "text" in e]
dup_reopens = [e for e in greenlight.outbox_events() if e.get("reopen") == "ws-dup"]
assert len((greenlight.STATE / "outbox.jsonl").read_text().splitlines()) == before + 2  # resolve + silent reopen
assert len(dup_banners) == 1 and len(dup_reopens) == 1
dup_rec = next(r for r in reversed(greenlight.decisions.load()) if r.get("key") == "ws-dup")
assert dup_rec["asked"] == 3 and greenlight.decisions.is_open(dup_rec)
greenlight.decisions.heard('(Replying to your question: "ws-dup: merge?")\nyes')
greenlight.ping("ws-dup: merge?", "ws-dup")  # answered and came back: re-asks and counts repeat
assert len((greenlight.STATE / "outbox.jsonl").read_text().splitlines()) == before + 4  # resolve + silent reopen + answered resolve_record + re-ask
assert len([e for e in greenlight.outbox_events() if e.get("key") == "ws-dup" and "text" in e]) == 2
assert [r for r in greenlight.decisions.load() if r.get("key") == "ws-dup"][-1]["repeat"] == 1
head_row = row("head-dup", "me") | {"project": "octo/app", "mr": {"ref": "#42", "sha": "head-a"}}
(greenlight.STATE / "last.json").write_text(json.dumps({"rows": [head_row]}))
greenlight.ping("head-dup: merge #42?", "head-dup")
head_row["mr"]["sha"] = "head-b"
(greenlight.STATE / "last.json").write_text(json.dumps({"rows": [head_row]}))
greenlight.pinged({k: v for k, v in greenlight.pinged().items() if k != "head-dup"})
greenlight.ping("head-dup: merge #42?", "head-dup")
head_row["mr"]["sha"] = "head-c"
(greenlight.STATE / "last.json").write_text(json.dumps({"rows": [head_row]}))
greenlight.ping("head-dup: merge #42?", "head-dup")
head_events = [e for e in greenlight.outbox_events() if e.get("key") == "head-dup" and e.get("text")]
head_recs = [r for r in greenlight.decisions.load() if r.get("key") == "head-dup"]
assert len(head_events) == 1 and len(head_recs) == 1 and head_recs[0]["asked"] == 3

# ping --ws: the workspaces a ping is about (the app lifts their hexes); names or ids, checked against the last scan
from unittest import mock
(greenlight.STATE / "last.json").write_text(json.dumps({"rows": [row(n, "reviewers") for n in ("feat-025", "fix-001", "fix-018")]}))
def cli(*args):
    n = len((greenlight.STATE / "outbox.jsonl").read_text().splitlines())
    with mock.patch.object(greenlight.sys, "argv", ["greenlight.py", "ping", *args]):
        try:
            greenlight.main(); code = 0
        except SystemExit as e:
            code = e.code
    new = (greenlight.STATE / "outbox.jsonl").read_text().splitlines()[n:]
    return code, [json.loads(l) for l in new]
O = "\nOptions: a | b"
code, out = cli("--key", "@t", "--ws", "feat-025", "--ws", "fix-001-id", "x" + O)  # an id comes out as its name
assert code == 0 and len(out) == 1 and out[0]["ws"] == ["feat-025", "fix-001"] and out[0]["key"] == "@t" and out[0]["text"] == "x" + O
code, out = cli("--key", "@t2", "--ws", "feat-025", "--ws", "nope", "x" + O)
assert code and "nope" in str(code) and out == [] and "@t2" not in greenlight.pinged()  # unknown: nothing sent, nothing recorded
code, out = cli("--key", "fix-018", "y" + O)
assert code == 0 and out[0]["ws"] == ["fix-018"] and out[0]["key"] == "fix-018"
code, out = cli("--key", "fix-018-id", "--ws", "fix-018", "y2\nOptions: c | d")  # different options avoid deduping against fix-018 above; id key stays the key
assert out[0]["ws"] == ["fix-018"] and out[0]["key"] == "fix-018-id"
code, out = cli("--ws", "fix-001", "--key", "@t3", "two words" + O)  # flags in any order before the text
assert out[0]["ws"] == ["fix-001"] and out[0]["key"] == "@t3" and out[0]["text"] == "two words" + O
code, out = cli("just", "text" + O)
assert code == 0 and "ws" not in out[0] and "key" not in out[0] and out[0]["text"] == "just text" + O
code, out = cli("--key", "@grouped", "z" + O)
assert "ws" not in out[0]  # an @ key isn't a workspace
code, out = cli("--key", "@t4", "a question with no buttons")  # the app would show only "Reply"
assert code and "Options" in str(code) and out == []

# glab retries: timeouts and transient 5xx/reset retry (3 tries); real errors fail fast
import subprocess
ok = subprocess.CompletedProcess([], 0, "[1]", "")
bad = lambda err: subprocess.CompletedProcess([], 1, "", err)
slow = subprocess.TimeoutExpired("glab", 45)
def gl_with(*results):
    with mock.patch.object(greenlight.subprocess, "run", side_effect=list(results)) as r, mock.patch.object(greenlight.time, "sleep"):
        try:
            return greenlight.gl("x"), r.call_count
        except Exception as e:
            return type(e).__name__, r.call_count
assert gl_with(slow, ok) == ([1], 2)
assert gl_with(bad("HTTP 502 Bad Gateway"), bad("read: connection reset by peer"), ok) == ([1], 3)
assert gl_with(slow, slow, slow) == ("TimeoutExpired", 3)
assert gl_with(bad("HTTP 503"), bad("HTTP 504"), bad("HTTP 502")) == ("RuntimeError", 3)
assert gl_with(bad("HTTP 404 Not Found")) == ("RuntimeError", 1)
assert gl_with(bad("HTTP 401 Unauthorized")) == ("RuntimeError", 1)

# precheck keeps last.json only when no run follows (an actionable run's report diffs against the old one)
import adopt
import cleanup
import session_reaper
def precheck(owner, adoptions=0, deletable=0, scan=None):
    (greenlight.STATE / "last.json").write_text("old")
    res = {"rows": [row("ws-a", owner)]}
    with mock.patch.object(greenlight, "scan", **({"side_effect": scan} if scan else {"return_value": res})), \
            mock.patch.object(greenlight.sys, "argv", ["greenlight.py", "precheck"]), \
            mock.patch.object(adopt, "plan", return_value={"create": [{}] * adoptions}), \
            mock.patch.object(cleanup, "scan", return_value=[{"verdict": "candidate"}] * deletable + [{"verdict": "keep"}]), \
            mock.patch.object(session_reaper, "count_if_enabled", return_value=0):  # not this computer's own idle sessions
        try:
            greenlight.main()
        except SystemExit as e:
            return e.code, (greenlight.STATE / "last.json").read_text()
code, snapshot = precheck("ci")
saved = json.loads(snapshot)
assert code == 1 and saved["rows"][0] == row("ws-a", "ci") | {"_scan_id": saved["scan_id"]}
assert precheck("agent") == (0, "old")
assert precheck("ci", adoptions=2) == (0, "old")  # MRs with no workspace wake the automation too
# a finished workspace wakes it too: the precheck is one command, no `|| cleanup.py precheck` to hide its exit code
code, snapshot = precheck("ci", deletable=1)
assert code == 0 and json.loads(snapshot)["rows"][0]["name"] == "ws-a", "nothing actionable: the snapshot is still kept"
with mock.patch.object(cleanup, "scan", side_effect=RuntimeError("orca: not running")), \
        mock.patch.object(greenlight, "scan", return_value={"rows": [row("ws-a", "ci")]}), \
        mock.patch.object(greenlight.sys, "argv", ["greenlight.py", "precheck"]), mock.patch.object(adopt, "plan", return_value={"create": []}):
    try:  # a cleanup check that fails counts as none to delete
        greenlight.main()
    except SystemExit as e:
        assert e.code == 1
# a scan that dies is exit 2 (not 1, "nothing to do"), its one-line cause last on stdout and in scan_error.json; last.json untouched
import contextlib as _cl, io as _io
_out = _io.StringIO()
with _cl.redirect_stdout(_out), _cl.redirect_stderr(_io.StringIO()):
    code, snapshot = precheck("ci", scan=RuntimeError('glab api projects/acme%2Fx/merge_requests: ERROR\n  Oauth2: "invalid_grant" "grant expired"'))
assert (code, snapshot) == (2, "old")
assert _out.getvalue().strip().splitlines()[-1] == \
    'scan failed (GitLab sign-in needed; run glab auth login --hostname gitlab.com, then ↻): Oauth2: "invalid_grant" "grant expired"', _out.getvalue()
assert json.loads((greenlight.STATE / "scan_error.json").read_text())["class"] == "auth"
assert precheck("ci")[0] == 1 and not (greenlight.STATE / "scan_error.json").exists(), "a good precheck scan clears the error"
with _cl.redirect_stdout(_out), _cl.redirect_stderr(_io.StringIO()):
    assert precheck("ci", scan=KeyError("rows"))[0] == 2
assert _out.getvalue().strip().splitlines()[-1] == "scan failed (crashed): 'rows'"
_gl_err = greenlight._cmd_error(
    "glab api projects/acme%2Fsecret/merge_requests: ERROR: Oauth2: invalid_grant",
    tool="glab", msg_class="auth", err="ERROR: Oauth2: invalid_grant",
)  # as run() raises it: the argv before ": " stays out of the line
assert greenlight.scan_cause(_gl_err, {"msg": "GitLab sign-in needed"}) == "scan failed (GitLab sign-in needed): ERROR: Oauth2: invalid_grant"
(greenlight.STATE / "scan_error.json").unlink()
# precheck_cli formats adopt.plan's real signed-out gh failure in one line without leaking GraphQL query (which has ": ")
_out, _err = _io.StringIO(), _io.StringIO()
_pre_row = row("ws-a", "ci") | {"id": "w1", "project": "acme/widgets", "branch": "main"}
_gh_calls = []
def _fake_gh_run(cmd, *_a, **_kw):
    _gh_calls.append(list(cmd))
    return subprocess.CompletedProcess(cmd, 4, "", "To get started with GitHub CLI, please run:  gh auth login\n")
with _cl.redirect_stdout(_out), _cl.redirect_stderr(_err), \
        mock.patch.object(greenlight, "scan", return_value={"rows": [_pre_row], "ts": 1}), \
        mock.patch.object(greenlight.sys, "argv", ["greenlight.py", "precheck"]), \
        mock.patch.object(adopt, "repo_map", return_value={"acme/widgets": {"id": "r-gh", "path": "/w/widgets", "forge": "github"}}), \
        mock.patch.object(greenlight.subprocess, "run", side_effect=_fake_gh_run), \
        mock.patch.object(cleanup, "scan", return_value=[{"verdict": "keep"}]), \
        mock.patch("session_reaper.count_if_enabled", return_value=0):
    try:
        greenlight.main()
        raise AssertionError("must exit")
    except SystemExit as _e:
        assert _e.code == 1, _e.code
assert _gh_calls and "graphql" in _gh_calls[0], _gh_calls
assert _err.getvalue().strip() == (
    "adopt plan failed (GitHub sign-in needed; run gh auth login, then ↻): "
    "To get started with GitHub CLI, please run:  gh auth login"
), _err.getvalue()
assert "0 actionable workspace(s) or adoption(s)" in _out.getvalue(), _out.getvalue()
# scan_cause uses _gl_err (not partition(": ")) so real GraphQL queries with ": " never leak on empty stderr or timeout
_gql_cmd = ["gh", "api", "graphql", "-f", f"query={greenlight.GH_PR_QUERY}"]
with mock.patch.object(greenlight.subprocess, "run", return_value=subprocess.CompletedProcess(["gh"], 4, "", "")):
    try:
        greenlight.run(_gql_cmd)
        raise AssertionError("must raise")
    except RuntimeError as _e:
        assert greenlight.scan_cause(_e, what="adopt plan failed") == "adopt plan failed (GitHub failed): exit 4"
with mock.patch.object(greenlight.subprocess, "run", side_effect=subprocess.TimeoutExpired(_gql_cmd, 30)):
    try:
        greenlight.run(_gql_cmd)
        raise AssertionError("must raise")
    except subprocess.TimeoutExpired as _tmo:
        assert getattr(_tmo, "_gl_tool", None) == "gh"
        assert greenlight.scan_cause(_tmo, what="adopt plan failed") == "adopt plan failed (GitHub timed out; try ↻ again): timed out after 30s"
# SlotBusy, OSError, and orca_cli also populate _gl_err so args with ": " never leak through scan_cause
with mock.patch.object(greenlight._proc, "forge_slot", side_effect=greenlight._proc.SlotBusy("all slots busy")), \
        mock.patch.dict(greenlight._proc._slots, {"starved": False}):
    try:
        greenlight.run(_gql_cmd)
        raise AssertionError("must raise")
    except RuntimeError as _e:
        assert greenlight.scan_cause(_e, what="adopt plan failed") == (
            "adopt plan failed (GitHub calls queued too long on this machine; try ↻ again): all slots busy"
        )
with mock.patch.object(greenlight.subprocess, "run", side_effect=FileNotFoundError(2, "No such file or directory")):
    try:
        greenlight.run(["/opt/private/bin/gh", "api", "graphql", "-f", f"query={greenlight.GH_PR_QUERY}"])
        raise AssertionError("must raise")
    except RuntimeError as _e:
        assert greenlight.scan_cause(_e, what="adopt plan failed") == (
            "adopt plan failed (GitHub CLI isn't installed (or not on PATH); "
            "install it or put it on the scan's PATH, then ↻): gh: No such file or directory"
        )
with mock.patch.object(greenlight, "run", return_value=json.dumps({"ok": False, "error": "daemon stopped"})):
    try:
        greenlight.orca_cli("worktree", "set", "--comment", "a: b")
        raise AssertionError("must raise")
    except RuntimeError as _e:
        assert greenlight.scan_cause(_e) == "scan failed (Orca failed; check Orca is running, then ↻): daemon stopped"
# a scan that dies says why in scan_error.json (the dashboard footer shows it): tool, class and fix only, never the argv; a good scan clears it
def scan_dies(exc):
    with mock.patch.object(greenlight, "scan", side_effect=exc), mock.patch.object(greenlight.sys, "argv", ["greenlight.py", "scan"]):
        try:
            greenlight.main()
        except type(exc):
            pass
    return json.loads((greenlight.STATE / "scan_error.json").read_text())
e = scan_dies(RuntimeError('glab api projects/acme%2Fsecret/merge_requests?state=opened: ERROR\n  Oauth2: "invalid_grant" "The provided authorization grant is invalid, expired"'))
assert (e["msg"], e["class"], e["fix"]) == ("GitLab sign-in needed", "auth", "run glab auth login --hostname gitlab.com, then ↻") and "secret" not in json.dumps(e)
# run() attaches _gl_tool + _gl_class directly on RuntimeError, so argv containing ": " or "login" (GraphQL queries) never misclassifies
with mock.patch.object(greenlight.subprocess, "run", return_value=subprocess.CompletedProcess(["gh"], 1, "", "HTTP 502 Bad Gateway")):
    try:
        greenlight.run(["gh", "api", "graphql", "-f", f"query={greenlight.GH_PR_QUERY}"])
    except RuntimeError as _run_exc:
        assert type(_run_exc).__name__ == "RuntimeError"
        e = scan_dies(_run_exc)
assert (e["msg"], e["class"], e["fix"]) == ("GitHub server error", "transient", "try ↻ again")
# argv words like "token" or "login" must not misclassify a non-auth stderr failure as auth even for plain RuntimeError
e = scan_dies(RuntimeError("glab api projects/acme%2Ftoken-login/merge_requests?state=opened: HTTP 502 Bad Gateway"))
assert (e["msg"], e["class"], e["fix"]) == ("GitLab server error", "transient", "try ↻ again") and "token-login" not in json.dumps(e)
e = scan_dies(RuntimeError("gh api x: HTTP 429 Too Many Requests"))
assert (e["msg"], e["fix"]) == ("GitHub rate limited", "its hourly limit can take up to an hour to reset, then ↻")
e = scan_dies(RuntimeError("glab api x: HTTP 429 Too Many Requests"))
assert (e["msg"], e["fix"]) == ("GitLab rate limited", "wait a few minutes, then ↻")
e = scan_dies(subprocess.TimeoutExpired(["glab", "api", "x"], 45))
assert (e["msg"], e["fix"]) == ("GitLab timed out", "try ↻ again")
e = scan_dies(RuntimeError("/usr/local/bin/orca-ide worktree ps: connection refused"))
assert (e["msg"], e["class"], e["fix"]) == ("Orca unreachable", "network", "check Orca is running, then ↻")
e = scan_dies(RuntimeError("orca-ide worktree ps: socket not found"))
assert (e["msg"], e["class"], e["fix"]) == ("Orca failed", "not_found", "check Orca is running, then ↻")
assert scan_dies(KeyError("rows"))["msg"] == "crashed"
# overlapping scans: an older scan succeeding or failing must not clobber a newer scan's failure
t0_ns = greenlight.time.time_ns() + 100_000_000_000
greenlight.scan_failed(RuntimeError("gh api x: HTTP 429 Too Many Requests"), started_ns=t0_ns)
greenlight.scan_failed(None, started_ns=t0_ns - 50_000_000_000)
assert json.loads((greenlight.STATE / "scan_error.json").read_text())["msg"] == "GitHub rate limited"
greenlight.scan_failed(KeyError("stale"), started_ns=t0_ns - 40_000_000_000)
assert json.loads((greenlight.STATE / "scan_error.json").read_text())["msg"] == "GitHub rate limited"
# an OSError on unlink during cleanup never crashes a successful scan
with mock.patch.object(greenlight.Path, "unlink", side_effect=PermissionError("ro")):
    greenlight.scan_failed(None, started_ns=t0_ns + 10_000_000_000)
greenlight.scan_failed(None, started_ns=t0_ns + 10_000_000_000)
assert not (greenlight.STATE / "scan_error.json").exists()
with mock.patch.object(greenlight, "scan", return_value={"rows": []}), mock.patch.object(greenlight.sys, "argv", ["greenlight.py", "scan"]):
    greenlight.main()
assert not (greenlight.STATE / "scan_error.json").exists()
newer = {"scan_id": "newer", "scan_started_ns": 20, "rows": [row("snapshot", "ci")]}
assert greenlight.keep(newer) is True
old_revision = greenlight.backfill_revision()
greenlight.backfills_update(lambda data: data.__setitem__("snapshot-id", {"goal": "generated"}))
try:
    greenlight.keep({"scan_id": "stale-overlay", "scan_started_ns": 21, "rows": [row("stale-overlay", "ci")]},
                    expected_backfill_revision=old_revision)
    assert False, "a scan with an old goal overlay must be recomputed"
except greenlight.BackfillChanged:
    pass
assert json.loads((greenlight.STATE / "last.json").read_text())["scan_id"] == "newer"
assert greenlight.keep({"scan_id": "older", "scan_started_ns": 10, "rows": [row("stale", "ci")]}) is False
assert json.loads((greenlight.STATE / "last.json").read_text())["scan_id"] == "newer"
assert greenlight.keep({"scan_id": "clock-a", "scan_started_ns": 100, "scan_clock_id": "boot-a", "rows": [row("clock-a", "ci")]})
assert not greenlight.keep({"scan_id": "clock-old", "scan_started_ns": 99, "scan_clock_id": "boot-a", "rows": [row("clock-old", "ci")]})
assert greenlight.keep({"scan_id": "clock-b", "scan_started_ns": 1, "scan_clock_id": "boot-b", "rows": [row("clock-b", "ci")]})
assert json.loads((greenlight.STATE / "last.json").read_text())["scan_id"] == "clock-b"
merged_row = row("merged", "done") | {"id": "original", "forge": "github", "project": "octo/app", "path": "/merged",
                                      "mr": {"iid": 1, "sha": "head", "state": "merged"}}
open_row = merged_row | {"mr": {"iid": 1, "sha": "head", "state": "opened"}, "next": {"owner": "ci", "action": "wait"}}
(greenlight.STATE / "last.json").write_text(json.dumps({"scan_id": "dashboard", "scan_started_ns": 30, "rows": [merged_row],
    "dashboard_base_started_ns": 10, "dashboard_merges": [{"request": True, "path": "/merged", "id": "original", "forge": "github",
        "project": "octo/app", "iid": 1, "sha": "head", "row": merged_row}]}))
assert not greenlight.keep({"scan_id": "too-old", "scan_started_ns": 5, "rows": [open_row]})
peer = open_row | {"id": "peer", "path": "/peer", "mr": open_row["mr"] | {"sha": "stale-head"}}
assert greenlight.keep({"scan_id": "older-but-useful", "scan_started_ns": 20, "rows": [open_row, peer, row("unrelated", "ci")]})
reconciled = json.loads((greenlight.STATE / "last.json").read_text())
assert len(reconciled["rows"]) == 3 and all(x["mr"]["state"] == "merged" for x in reconciled["rows"][:2])
assert reconciled["dashboard_base_started_ns"] == 10 and reconciled["accepted_scan_started_ns"] == 20
other_fork = open_row | {"id": "replacement", "project": "other/app"}
assert greenlight.keep({"scan_id": "other-fork", "scan_started_ns": 21, "rows": [other_fork]})
assert json.loads((greenlight.STATE / "last.json").read_text())["rows"][0]["mr"]["state"] == "opened"
fresher = open_row | {"agent": {"state": "working"}, "mr": open_row["mr"] | {"pipeline": "success"}}
assert greenlight.keep({"scan_id": "fresher", "scan_started_ns": 25, "rows": [fresher]})
reconciled = json.loads((greenlight.STATE / "last.json").read_text())
assert reconciled["accepted_scan_started_ns"] == 25 and reconciled["rows"][0]["mr"] == fresher["mr"] | {"state": "merged"}
assert reconciled["rows"][0]["agent"] == {"state": "working"}
assert not greenlight.keep({"scan_id": "stale-after-merge", "scan_started_ns": 22, "rows": [open_row]})
post_merge = merged_row | {"next": {"owner": "me", "step": "deploy", "action": "deploy now"}, "life": {"at": "9.1"}}
assert greenlight.keep({"scan_id": "post-merge", "scan_started_ns": 27, "rows": [post_merge]})
assert json.loads((greenlight.STATE / "last.json").read_text())["rows"][0]["next"] == post_merge["next"]
with mock.patch.object(greenlight.decisions, "asked", return_value="record-id") as record, mock.patch.object(greenlight, "outbox", side_effect=OSError("outbox stopped")):
    try:
        greenlight.ping("Fix it?\nOptions: retry | leave it", "@stuck:test", kind="agent-stuck")
        assert False
    except OSError:
        assert record.called  # persist the keyed question before publishing its answerable notification
with mock.patch.object(greenlight.decisions, "asked", return_value="record-id") as record, mock.patch.object(greenlight, "outbox"):
    greenlight.ping("Coordinate these workspaces?", "workspace-a", ws=["workspace-b"], ask=True)
    assert record.call_args.args[3] == ["workspace-a", "workspace-b"]
greenlight.ping("Agent stuck?\nOptions: retry | leave it", "@stuck:snapshot:one", ws=["snapshot-id"], kind="agent-stuck")
greenlight.close_stale([row("renamed", "me") | {"id": "snapshot-id"}])
assert "@stuck:snapshot:one" in greenlight.pinged()
greenlight.close_stale([])
assert "@stuck:snapshot:one" not in greenlight.pinged()
# a grouped question closes once every workspace it names, unfinished when asked, has merged or gone (it kept a merged PR's hex on "Needs you")
last_json = greenlight.STATE / "last.json"; kept_scan = last_json.read_text()
twin = lambda i, owner: row("grp-twin", owner) | {"id": f"twin-{i}"}  # two workspaces under one name (the same branch in two repos)
last_json.write_text(json.dumps({"rows": [row("grp-a", "me"), row("grp-b", "agent"), row("grp-old", "done"), twin(1, "me"), twin(2, "ci"),
                                             row("grp-auto", "greenlight"), row("grp-skip", "me") | {"id": f"repo::{greenlight.STATE}"},
                                             row("grp-pair", "me") | {"id": f"repo::{greenlight.STATE}/"}, row("grp-pair", "me") | {"id": "pair-2"},
                                             row("grp-dup", "me") | {"id": "dup-1"}, row("grp-dup", "me") | {"id": "dup-2"}]}))
greenlight.ping("Trust the agent in these?\nOptions: yes | no", "@grp-open", ws=["grp-a", "grp-b"])
greenlight.ping("Deploy these?\nOptions: yes | no", "@grp-done", ws=["grp-a", "grp-old"])
greenlight.ping("Merge this one?\nOptions: yes | no", "@grp-one", ws=["grp-a"])
greenlight.ping("Merge the twins?\nOptions: yes | no", "@grp-twins", ws=["twin-1", "twin-2"])
greenlight.ping("Hold this one?\nOptions: yes | no", "@grp-again", ws=["grp-a"])
greenlight.ping("Hold grp-a and grp-b?\nOptions: yes | no", "@grp-again", ask=True)  # asked again with no --ws: the old --ws says nothing now
greenlight.ping("Deploy what greenlight merged?\nOptions: yes | no", "@grp-auto", ws=["grp-auto"])  # asked after its merge: the record still reads unfinished
greenlight.ping("Rebase this?\nOptions: yes | no", "@grp-skip", ws=["grp-skip"])  # missing from the scans below, its folder still there
greenlight.ping("Rebase the pair?\nOptions: yes | no", "@grp-pair", ws=[f"repo::{greenlight.STATE}/", "pair-2"])  # one skipped, its twin done
greenlight.ping("Merge it?\nOptions: yes | no", "@grp-dup", ws=["grp-dup"])  # a name two share: the record holds one, the dashboard lifts both
last_json.write_text(kept_scan)
greenlight.close_stale([row("grp-a", "done"), row("grp-b", "ci"), row("grp-old", "done"), twin(1, "me"), twin(2, "done"),
                        row("grp-pair", "done") | {"id": "pair-2"}, row("grp-dup", "me") | {"id": "dup-1"}, row("grp-dup", "done") | {"id": "dup-2"}])
closed = greenlight.outbox_events()[-1]
assert (closed.get("resolve"), closed.get("why")) == ("@grp-one", "workspaces finished or removed")  # one --ws: the record itself holds it
assert {"@grp-open", "@grp-done", "@grp-twins", "@grp-again", "@grp-auto", "@grp-skip", "@grp-pair", "@grp-dup"} <= set(greenlight.pinged())  # grp-b and one twin are still open
greenlight.close_stale([row("grp-a", "done"), row("grp-b", "ci") | {"id": "grp-b-again"}, twin(2, "done")])  # grp-b recreated under its name
assert "@grp-open" in greenlight.pinged() and "@grp-twins" not in greenlight.pinged()
greenlight.close_stale([row("grp-a", "done"), row("grp-auto", "done")])  # grp-b and grp-old removed
assert "@grp-open" not in greenlight.pinged() and "@grp-dup" not in greenlight.pinged()
assert {"@grp-done", "@grp-again", "@grp-auto", "@grp-skip", "@grp-pair"} <= set(greenlight.pinged())  # @grp-done was asked about a finished one
assert greenlight.grouped_moot(["w"], [{"workspace": "w", "worktree_id": "repo::/nowhere/w", "owner": "me"}], [])  # gone: its folder is not on disk
os.environ["ORCA_ENVIRONMENT"] = "paired"  # a paired runtime: its folders are not on this machine, so missing is not gone
assert not greenlight.grouped_moot(["w"], [{"workspace": "w", "worktree_id": "repo::/nowhere/w", "owner": "me"}], [])
del os.environ["ORCA_ENVIRONMENT"]
for k in ("@grp-done", "@grp-again", "@grp-auto", "@grp-skip", "@grp-pair"):
    greenlight.resolve(k, "test over")

# an agent-stuck question closes once its workspace moves on: a new head or step, its agent working again, or a dispatch since
# (2026-12-10: three Full send rows read "Needs you" for hours while their re-dispatched agents worked). Its 'ask the user'
# verdict goes with it, so asking_holds doesn't keep the row the user's on a question that's gone.
import signal
import orchestrate
import ws_state
SIG = f"ci_green@{'a' * 40}"
class Hung(BaseException):  # past the code's own `except Exception`
    pass
def hung(*_):
    raise Hung("closing a stuck question hung: a second ws_state.lock() under keep()'s")
signal.signal(signal.SIGALRM, hung)
signal.alarm(60)
WORKING = {"state": "working", "screen": {"state": "working", "prob": 0.75, "provider": "local"}}
def stuck_row(name, step="ci_green", sha="a" * 40, agent=None, owner="agent"):
    return {"id": f"/wt/{name}", "name": name, "card": name, "project": "o/r", "forge": "github", "branch": name, "goal": "Fix it",
            "mr": {"ref": "#7", "iid": 7, "sha": sha, "target_branch": "main", "state": "opened"},
            "next": {"step": step, "owner": owner, "action": "Fix CI"}, "agent": agent or {"state": "done"}}
def ask_stuck(name, tail="q1", fork=True, row=None):
    r = row or stuck_row(name)
    last_json.write_text(json.dumps({"rows": [r]}))  # the record takes its situation (step, sha) from the last scan
    key = f"@stuck:{name}:{tail}"
    greenlight.ping(f"{name}: greenlight won't continue on its own\nOptions: dispatch again | leave it", key, ws=[r["id"]], kind="agent-stuck")
    rec = next(d for d in reversed(greenlight.decisions.load()) if d.get("key") == key)
    with ws_state.lock():
        card = ws_state.load(name)
        card["forks"] = {"other@sig": {"choice": orchestrate.FORK[0], "done": True}} | \
            ({SIG: {"choice": orchestrate.FORK[-1], "done": True, "ping_key": key, "ts": rec["ts"]}} if fork else {})
        card["dispatches"] = [{"ts": rec["ts"] - 60, "sig": SIG, "step": "ci_green", "judged": True}]
        ws_state.save(card)
    return key, rec
def closed_why(key):
    return next((e.get("why") for e in reversed(greenlight.outbox_events()) if e.get("resolve") == key), None)
def close(*rows):
    with ws_state.lock():  # as keep()/keep_rows() call it
        greenlight.close_stale(list(rows))
def closed(key, name, why):
    assert key not in greenlight.pinged() and closed_why(key) == why, closed_why(key)
    assert set(ws_state.load(name)["forks"]) == {"other@sig"}  # only the verdict that asked it goes
key, rec = ask_stuck("st-idle")
close(stuck_row("st-idle"))  # nothing moved: still the user's, and still held as theirs
assert key in greenlight.pinged() and ws_state.load("st-idle")["forks"][SIG]["ping_key"] == key
held = [stuck_row("st-idle")]
greenlight.asking_holds(held)
assert held[0]["next"]["owner"] == "me" and held[0]["next"]["asked"] == key
close(stuck_row("st-idle", step="error", sha="b" * 40))  # a forge blip's error row says nothing
close(stuck_row("st-idle", agent=WORKING) | {"_stale_forge": True}, )
close(stuck_row("st-idle", step="reviewed") | {"mr": {}})  # no MR head (a moment's miss, or none yet): no situation to compare
close(stuck_row("st-idle", step="reviewed") | {"_mr_inconclusive": True})
close(stuck_row("st-idle", agent={"state": "working"}))  # Orca's flag alone: the screen didn't prove it
close(stuck_row("st-idle", agent={"state": "working", "screen": {"state": "working", "prob": 0.4}}))
with ws_state.lock():
    card = ws_state.load("st-idle")
    card["dispatches"] = [{"ts": rec["ts"] + 5, "sig": SIG, "pending": True}] + card["dispatches"]  # a launch that may still fail
    ws_state.save(card)
close(stuck_row("st-idle"))
assert key in greenlight.pinged() and SIG in ws_state.load("st-idle")["forks"]
close(stuck_row("st-idle", agent=WORKING, owner="working"))  # re-dispatched: the screen shows its agent at work again
closed(key, "st-idle", "an agent is working on it again")
held = [stuck_row("st-idle")]
greenlight.asking_holds(held)  # its agent stopped again: the tick's, not a question nobody can answer
assert held[0]["next"]["owner"] == "agent" and "asked" not in held[0]["next"]
key, _ = ask_stuck("st-head")
close(stuck_row("st-head", sha="b" * 40))
closed(key, "st-head", f"situation changed: new head {'b' * 12}")
key, _ = ask_stuck("st-step")
close(stuck_row("st-step", step="reviewed"))
closed(key, "st-step", "situation changed: reviewed")
key, rec = ask_stuck("st-disp")
with ws_state.lock():
    card = ws_state.load("st-disp")
    card["dispatches"] = [{"ts": rec["ts"] + 5, "sig": SIG, "step": "ci_green"}] + card["dispatches"]
    ws_state.save(card)
close(stuck_row("st-disp"))  # sent again (the inbox, Chief, a hand-over) and already stopped
closed(key, "st-disp", "dispatched again since it was asked")
key, _ = ask_stuck("st-fallback", fork=False)  # no verdict on the card: the record's own step@sha
close(stuck_row("st-fallback", sha="d" * 40))
assert closed_why(key) == f"situation changed: new head {'d' * 12}"
key, _ = ask_stuck("st-dirty", tail="dirty-ahead", fork=False)  # about the tree: an agent at work or a new step doesn't settle it
close(stuck_row("st-dirty", agent=WORKING, owner="working"), )
close(stuck_row("st-dirty", step="reviewed"))
assert key in greenlight.pinged()
close(stuck_row("st-dirty", sha="c" * 40))  # a push does
assert key not in greenlight.pinged()
key, rec = ask_stuck("st-nomr", fork=False, row=stuck_row("st-nomr", step="freeform") | {"mr": None})  # no MR yet (a free-form goal)
assert rec.get("sha") is None and rec["step"] == "freeform"
close(stuck_row("st-nomr", step="freeform") | {"mr": None})  # nothing to compare: it stays
assert key in greenlight.pinged()
close(stuck_row("st-nomr", step="freeform", agent=WORKING, owner="working") | {"mr": None})  # its agent at work again closes it
closed(key, "st-nomr", "an agent is working on it again")
key, _ = ask_stuck("st-gone")
close()
assert closed_why(key) == "workspace removed"
# through the real save path: keep_rows() calls close_stale under ws_state.lock() (a second lock there hung the scan)
key, _ = ask_stuck("st-keep")
last_json.write_text(json.dumps({"scan_id": "s1", "scan_started_ns": 1, "scan_clock_id": "c", "rows": [stuck_row("st-keep")]}))
assert greenlight.keep_rows([stuck_row("st-keep", sha="e" * 40)], 2, "c")
signal.alarm(0)
closed(key, "st-keep", f"situation changed: new head {'e' * 12}")
last_json.write_text(kept_scan)
with (greenlight.STATE / "outbox.jsonl").open("ab") as interrupted:
    interrupted.write(b'{"text":"incomplete"')
greenlight.outbox({"text": "after partial append"})
assert greenlight.outbox_events()[-1]["text"] == "after partial append"

# --- GitHub repos: projectId forms, the PR → MR-shape adapter, gh commands, stacked PRs, lookup, cleanup ---
assert greenlight.forge_project("github:octo/greenlight") == ("github", "octo/greenlight")
assert greenlight.forge_project("git:github.com/octo/greenlight") == ("github", "octo/greenlight")
assert greenlight.forge_project("git:gitlab.com/acme/ops/relay") == ("gitlab", "acme/ops/relay")
assert greenlight.forge_project("repo:e749bc1b") is None and greenlight.forge_project(None) is None

def gh_raw(**kw):
    """A canned `gh api graphql` answer for one PR (viewer = octo)."""
    pr = {"number": 23, "url": "https://github.com/octo/greenlight/pull/23", "title": "Console button", "state": "OPEN",
          "isDraft": False, "updatedAt": "2026-11-04T21:09:04Z", "author": {"login": "octo"},
          "headRefName": "octo/plan-x", "headRefOid": "abc", "baseRefName": "main", "mergeable": "MERGEABLE",
          "mergeStateStatus": "CLEAN", "reviewDecision": None, "labels": {"nodes": [{"name": n} for n in ("ui", "reviewed", "tried")]}, "milestone": None,
          "assignees": {"nodes": []}, "reviewRequests": {"nodes": [{"requestedReviewer": {"login": "bob"}}]},
          "latestOpinionatedReviews": {"nodes": []}, "reviewThreads": {"nodes": []},
          "commits": {"nodes": [{"commit": {"statusCheckRollup": None}}]}} | kw
    return json.dumps({"data": {"viewer": {"login": "octo"},
                                "repository": {"defaultBranchRef": {"name": "main"}, "pullRequest": pr}}})

def gh_pr(**kw):
    with mock.patch.object(greenlight, "run", return_value=gh_raw(**kw)):
        return greenlight.gh_pr("octo/greenlight", 23)

p = gh_pr()
# the outcome ledger dates a merge by GitHub's own mergedAt (never updatedAt), through mr_summary into last.json
merged = gh_pr(state="MERGED", mergedAt="2026-11-05T10:00:00Z")
assert p["merged_at"] is None and merged["merged_at"] == "2026-11-05T10:00:00Z" and merged["updated_at"] == "2026-11-04T21:09:04Z"
assert greenlight.mr_summary({"forge": "github", "project": "octo/greenlight"}, merged)["merged_at"] == "2026-11-05T10:00:00Z"
assert "mergedAt" in greenlight.GH_PR_QUERY
assert p["author"] == {"username": greenlight.ME, "login": "octo", "avatar_url": None} and p["state"] == "opened" and p["iid"] == 23
assert p["head_pipeline"] is None and p["detailed_merge_status"] == "mergeable" and not p["_can_approve"]
assert p["target_branch"] == "main" and p["_default_branch"] == "main" and p["labels"] == ["ui", "reviewed", "tried"]
assert p["reviewers"] == [{"username": "bob"}]
assert gh_pr(isDraft=True)["detailed_merge_status"] == "draft_status"
assert gh_pr(state="MERGED")["state"] == "merged" and gh_pr(state="CLOSED")["state"] == "closed"
# the merge time rides into last.json's row (tasks.py's mr_merged evidence names it), for both forges; open: None
assert "mergedAt" in greenlight.GH_PR_QUERY and p["merged_at"] is None
_merged = gh_pr(state="MERGED", mergedAt="2026-12-14T19:48:17Z")
assert greenlight.mr_summary({"forge": "github", "project": "octo/greenlight"}, _merged)["merged_at"] == "2026-12-14T19:48:17Z"
assert greenlight.mr_summary({"forge": "gitlab", "project": "g/p"}, {"iid": 1, "state": "merged", "merged_at": "2026-12-14T10:00:00Z",
                              "author": {"username": "x"}})["merged_at"] == "2026-12-14T10:00:00Z"
assert gh_pr(mergeable="CONFLICTING", mergeStateStatus="DIRTY")["has_conflicts"]
assert gh_pr(mergeable="UNKNOWN", mergeStateStatus="UNKNOWN")["detailed_merge_status"] == "checking"
assert gh_pr(reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED")["_approvals_left"] == 1
# rulesets: the base branch's pull_request rule count, cached per repo and branch; unknown (an error) is never cached
(greenlight.STATE / "approval_rules.json").unlink(missing_ok=True)
_rules = json.dumps([[{"type": "required_signatures"}], [{"type": "pull_request", "parameters": {"required_approving_review_count": 2}}]])  # two pages
with mock.patch.object(greenlight, "run", return_value=_rules) as _r:
    assert greenlight.gh_required_approvals("octo/rules", "main") == 2
    assert greenlight.gh_required_approvals("octo/rules", "main") == 2 and _r.call_count == 1  # second read is the cache
with mock.patch.object(greenlight, "run", return_value="[]"):
    assert greenlight.gh_required_approvals("octo/none", "main") == 0
with mock.patch.object(greenlight, "run", side_effect=RuntimeError("404")) as _r:
    assert greenlight.gh_required_approvals("octo/err", "main") is None
    assert greenlight.gh_required_approvals("octo/err", "main") is None and _r.call_count == 1  # a miss waits 5 minutes
_c = json.loads((greenlight.STATE / "approval_rules.json").read_text())
_c["octo/err@main"]["at"] -= greenlight.APPROVAL_RULES_MISS_TTL + 1
(greenlight.STATE / "approval_rules.json").write_text(json.dumps(_c))
with mock.patch.object(greenlight, "run", return_value=_rules):
    assert greenlight.gh_required_approvals("octo/err", "main") == 2  # then asks again: an unknown never sticks as 0
with mock.patch.object(greenlight, "run", return_value="[]") as _r:
    greenlight.gh_required_approvals("octo/slash", "rel/1#x")
assert _r.call_args.args[0][2:] == ["--paginate", "--slurp", "repos/octo/slash/rules/branches/rel%2F1%23x?per_page=100"]  # the branch is one path segment
assert gh_pr()["_approvals_required"] == 0  # the PR query's JSON isn't a rule list: unknown counts as 0, the decision still rules
with mock.patch.object(greenlight, "gh_branch_policy", return_value={"n": 1, "linear": False, "methods": None}):
    assert gh_pr()["_approvals_required"] == 1
with mock.patch.object(greenlight, "gh_branch_policy", return_value=None):  # count unreadable, GitHub still says required
    assert gh_pr(reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED")["_approvals_required"] == 1  # the rail says "0 of 1"
# 8 scan threads saving at once lose no entry
import threading as _th
with mock.patch.object(greenlight, "run", return_value="[]"):
    _ts = [_th.Thread(target=greenlight.gh_required_approvals, args=(f"octo/t{i}", "main")) for i in range(8)]
    [t.start() for t in _ts]; [t.join() for t in _ts]
assert all(f"octo/t{i}@main" in json.loads((greenlight.STATE / "approval_rules.json").read_text()) for i in range(8))
roll = lambda state, *ctx: {"nodes": [{"commit": {"statusCheckRollup": {"state": state, "contexts": {"nodes": list(ctx)}}}}]}
run_ = lambda name, status, concl=None: {"__typename": "CheckRun", "name": name, "status": status, "conclusion": concl,
                                         "checkSuite": {"workflowRun": {"workflow": {"name": "test"}}}}
p = gh_pr(commits=roll("FAILURE", run_("unit", "COMPLETED", "FAILURE"), run_("lint", "COMPLETED", "SUCCESS")))
assert p["head_pipeline"] == {"status": "failed", "web_url": "https://github.com/octo/greenlight/pull/23/checks"}
assert [(c["name"], c["status"], c["stage"]) for c in p["_checks"]] == [("unit", "failed", "test"), ("lint", "success", "test")]
assert gh_pr(commits=roll("PENDING", run_("unit", "IN_PROGRESS")))["head_pipeline"]["status"] == "running"
# review threads: first and last commenter, with the gh viewer as ME
th = lambda first, last, done=False: {"isResolved": done, "first": {"nodes": [{"author": {"login": first}}]},
                                      "last": {"nodes": [{"author": {"login": last}}]}}
p = gh_pr(reviewThreads={"nodes": [th("alice", "alice"), th("alice", "octo"), th("alice", "alice", True)]})
assert len(greenlight.unresolved(p)) == 2 and not p["blocking_discussions_resolved"]
assert [d["notes"][-1]["author"]["username"] for d in greenlight.unresolved(p)] == ["alice", greenlight.ME]
# more than 100 threads: the unresolved one is on the last page, and still counts
_page = lambda nodes, after: {"nodes": nodes, "pageInfo": {"hasNextPage": bool(after), "endCursor": after}}
_more = [json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": t}}}}) for t in (_page([th("alice", "bob", True)] * 100, "c2"), _page([th("alice", "alice")], None))]
with mock.patch.object(greenlight, "run", side_effect=[gh_raw(reviewThreads=_page([th("alice", "bob", True)] * 100, "c1")), *_more]) as _r:
    p = greenlight.gh_pr("octo/greenlight", 23)
assert len(p["_discussions"]) == 201 and len(greenlight.unresolved(p)) == 1 and not p["blocking_discussions_resolved"]
assert [a for c in _r.call_args_list for a in c.args[0] if a.startswith("after=")] == ["after=c1", "after=c2"]
# {threads} and {failed_jobs}: who, where, the first line; GitHub's failed checks with their links
p = gh_pr(reviewThreads={"nodes": [{"isResolved": False, "first": {"nodes": [{"author": {"login": "alice"}, "body": "\n Why this?\nmore", "path": "a.py", "line": 3}]},
                                    "last": {"nodes": [{"author": {"login": "alice"}}]}}]})
assert greenlight.thread_line(greenlight.unresolved(p)[0]) == 'alice, a.py:3: "Why this?"'
assert greenlight.thread_line({"notes": [{"author": {"username": "bob"}, "body": "", "position": None}]}) == "bob"
p = gh_pr(commits=roll("FAILURE", {**run_("unit", "COMPLETED", "FAILURE"), "detailsUrl": "https://x/1"}, run_("lint", "COMPLETED", "SUCCESS")))
assert [(j["name"], j["url"]) for j in p["_failed_jobs"]] == [("unit", "https://x/1")]
p = gh_pr(latestOpinionatedReviews={"nodes": [{"state": "APPROVED", "author": {"login": "alice"}},
                                              {"state": "CHANGES_REQUESTED", "author": {"login": "bob"}}]})
assert p["_approved_by"] == ["alice"] and {"username": "alice"} in p["reviewers"]

# lifecycle on GitHub: gh commands, solo repo asks me to merge, stacked PRs never auto-merge into their base
gws = lambda goal="Merge MR for #20", project="octo/greenlight": {"project": project, "forge": "github", "goal": goal, "branch": "b"}
for checks, phase in [
    ([run_("unit", "QUEUED")], "ci_queued"),
    ([run_("unit", "QUEUED"), run_("lint", "IN_PROGRESS")], "ci_running"),
    ([{"__typename": "StatusContext", "state": "PENDING", "context": "external"}], None),
]:
    assert greenlight.mr_summary(gws(), gh_pr(commits=roll("PENDING", *checks)))["ci_phase"] == phase
for _status, _phase in [("pending", "ci_queued"), ("running", "ci_running"), ("failed", None)]:
    assert greenlight.mr_summary(gws() | {"forge": "gitlab"}, gh_pr() | {"head_pipeline": {"status": _status}})["ci_phase"] == _phase
ev = lambda m, w=None: greenlight.evaluate(w or gws(), m, None)
(greenlight.STATE / "lifecycles").mkdir(parents=True, exist_ok=True)
(greenlight.STATE / "lifecycles" / "greenlight.md").write_text((greenlight.ROOT / ".greenlight" / "lifecycle.md").read_text())
# greenlight.md puts reviewed before verified (review fixes are commits, which would void a passed verify's SHA pin):
# an unreviewed PR stops at reviewed, a reviewed one without a SHA-pinned verify pass at verified
e_unr = ev(gh_pr(labels={"nodes": []}))
assert (e_unr["step"], e_unr["owner"], e_unr["lifecycle"]) == ("reviewed", "agent", "greenlight.md")
e_unv = ev(gh_pr(labels={"nodes": [{"name": "reviewed"}]}))
assert (e_unv["step"], e_unv["owner"], e_unv["lifecycle"]) == ("verified", "agent", "greenlight.md")
# A target update can leave GitHub recomputing the same draft's conflicts between two conflicting scans.
for draft in (False, True):
    recalculating = gh_pr(isDraft=draft, mergeable="UNKNOWN", mergeStateStatus="UNKNOWN")
    waiting = ev(recalculating)
    assert (waiting["step"], waiting["owner"], waiting["cmd"]) == ("no_conflicts", "ci", None)
    assert greenlight.mr_summary(gws(), recalculating)["conflicts"] is None
    assert not greenlight.mr_reusable(recalculating, "github")
    for mergeable, status in (("CONFLICTING", "UNKNOWN"), ("UNKNOWN", "DIRTY")):
        conflicted = gh_pr(isDraft=draft, mergeable=mergeable, mergeStateStatus=status)
        assert conflicted["has_conflicts"] and (ev(conflicted)["step"], ev(conflicted)["owner"]) == ("no_conflicts", "agent")
    assert ev(gh_pr(isDraft=draft))["step"] == "verified"
# verified comes after every step that can push a commit: the reviews don't wait on CI, a conflict and a running CI come first
pending, dirty, open_th = roll("PENDING", run_("unit", "IN_PROGRESS")), {"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}, {"nodes": [th("alice", "alice")]}
assert ev(gh_pr(labels={"nodes": []}, commits=pending))["step"] == "reviewed"
assert ev(gh_pr(labels={"nodes": []}, **dirty))["step"] == "reviewed"
assert ev(gh_pr(commits=pending, **dirty))["step"] == "no_conflicts"
assert ev(gh_pr(commits=pending, reviewThreads=open_th))["step"] == "ci_green"
assert ev(gh_pr(reviewThreads=open_th))["step"] == "threads"  # unverified, so threads precede verified
assert ev(gh_pr(isDraft=True))["step"] == "verified"  # and verified precedes ready
greenlight.verify_record("octo/greenlight", 23, "pass", sha="abc", summary="verified end to end", **GRADED)
assert ev(gh_pr(isDraft=True, reviewThreads=open_th))["step"] == "threads"  # threads still precede ready after a verify pass
assert ev(gh_pr(isDraft=True, labels={"nodes": []}))["step"] == "reviewed"  # a verify pass never skips the reviews
e = ev(gh_pr(isDraft=True))
assert (e["step"], e["owner"], e["cmd"]) == ("ready", "greenlight", ["gh", "pr", "ready", "23", "-R", "octo/greenlight"])
assert e["lifecycle"] == "greenlight.md"
assert (ev(gh_pr(isDraft=True), gws("Merge MR for #20 (stay draft)"))["owner"]) == "me"
import audit
with mock.patch.object(audit, "merge_verdict", return_value={"ok": True, "failed": [], "target_oid": "base1"}) as mv:
    e = ev(gh_pr())
assert (e["step"], e["owner"], e["cmd"][2:9], e["cmd"][9:]) == ("merge", "greenlight", ["checked-merge", "github", "octo/greenlight", "23", "main", "abc", "base1"],
                                                                          ["gh", "pr", "merge", "23", "-R", "octo/greenlight", "--merge"])  # live target checked, head pinned by wrapper
assert mv.call_count == 1 and mv.call_args.args[1]["sha"] == "abc"  # after the semantic audit of the head passed
approved = gh_pr(latestOpinionatedReviews={"nodes": [{"state": "APPROVED", "author": {"login": "alice"}}]})
with mock.patch.object(audit, "merge_verdict", return_value={"ok": True, "failed": [], "target_oid": "base1"}) as mv:
    assert ev(approved)["cmd"][2] == "checked-merge" and mv.call_count == 1  # approval does not bypass semantic audit
with mock.patch.object(audit, "merge_verdict", return_value={"ok": False, "failed": [], "pending": True}):
    assert ev(approved)["owner"] == "ci"
old_config = greenlight.CONFIG
greenlight.CONFIG = {**old_config, "require_human_approval": False}
with mock.patch.object(audit, "merge_verdict", return_value={"ok": False, "failed": [], "pending": True}):
    assert ev(gh_pr())["owner"] == "ci"  # disabling approval still keeps the audit gate
greenlight.CONFIG = old_config
with mock.patch.object(audit, "merge_verdict", return_value={"ok": False, "failed": [], "pending": True}):
    e = ev(gh_pr())  # the audit runs in the background: the scan doesn't wait on it, and nothing merges meanwhile
assert (e["owner"], e["cmd"][:3]) == ("ci", ["gh", "pr", "merge"]) and e["action"] == "automerge waits on the semantic audit of abc", e
_blk = {"ok": False, "failed": [{"check": "tests_not_weakened", "contract": "GenuineFix", "p_broken": 0.93}]}
with mock.patch.object(audit, "merge_verdict", return_value=_blk):
    e = ev(gh_pr())  # a broken contract holds the automerge for the user, with the merge cmd attached and the contract named
assert (e["owner"], e["cmd"][:3], e["cmd"][-2:]) == ("me", ["gh", "pr", "merge"], ["--match-head-commit", "abc"]) \
    and "GenuineFix (tests_not_weakened, p=0.93)" in e["action"], e
with mock.patch.object(audit, "merge_verdict", return_value={"ok": False, "failed": [], "error": "RuntimeError: no diff"}):
    assert ev(gh_pr())["owner"] == "me"  # an audit that couldn't run holds it too
e = ev(gh_pr(labels={"nodes": []}))
assert (e["step"], e["owner"]) == ("reviewed", "agent") and "`reviewed`" in e["action"]  # even with a recorded verify pass, an unlabelled PR still stops at reviewed
# a new head commit invalidates the SHA-pinned verification even if `reviewed` was already labeled
assert ev(gh_pr(headRefOid="def9999", labels={"nodes": [{"name": "reviewed"}]}))["step"] == "verified"
greenlight.verify_record("octo/greenlight", 23, "reset")
with mock.patch.object(greenlight, "lifecycle_opts", return_value={"solo"}):
    greenlight.verify_record("octo/greenlight", 23, "pass", sha="abc", **GRADED)
    assert ev(gh_pr())["owner"] == "me"  # solo without automerge: the user reviews, then merges
    greenlight.verify_record("octo/greenlight", 23, "reset")
with mock.patch.object(greenlight, "lifecycle_opts", return_value={"automerge"}):
    assert ev(gh_pr(), gws(project="someone/tool"))["owner"] == "me"  # automerge with no checking steps (default.md) merges nothing by itself
greenlight.verify_record("octo/greenlight", 23, "pass", sha="abc", **GRADED)
assert ev(gh_pr(), gws("Merge MR for #20 (hold)"))["action"].endswith("merge now?")
with mock.patch.object(audit, "merge_verdict", return_value={"ok": True, "failed": [], "target_oid": "base1"}):
    e = ev(gh_pr(latestOpinionatedReviews={"nodes": [{"state": "APPROVED", "author": {"login": "alice"}}]}), gws(project="someone/tool"))
assert (e["owner"], e["cmd"][2], e["lifecycle"]) == ("greenlight", "checked-merge", "default.md")  # approved default merge is audited too
with mock.patch.object(audit, "merge_verdict", return_value={"ok": False, "failed": [], "pending": True}):
    assert ev(gh_pr(latestOpinionatedReviews={"nodes": [{"state": "APPROVED", "author": {"login": "alice"}}]}), gws(project="someone/tool"))["owner"] == "ci"
with mock.patch.object(audit, "merge_verdict", return_value={"ok": False, "failed": [], "error": "model unavailable"}):
    assert ev(gh_pr(latestOpinionatedReviews={"nodes": [{"state": "APPROVED", "author": {"login": "alice"}}]}), gws(project="someone/tool"))["owner"] == "me"
# a repo that requires no approvals (empty reviewDecision, no protection or ruleset count): approvals are no blocker
e = ev(gh_pr(), gws(project="someone/tool"))
assert (e["owner"], e["cmd"][:3]) == ("me", ["gh", "pr", "merge"]) and "approv" not in e["action"], e  # the merge is yours, nothing says "approval"
assert not greenlight.approvals_needed(gh_pr())
# one required approval: GitHub says REVIEW_REQUIRED, and the step waits on reviewers
need = gh_pr(reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED")
assert greenlight.approvals_needed(need) and ev(need, gws(project="someone/tool"))["step"] == "approved"
assert ev(need, gws(project="someone/tool"))["owner"] == "reviewers"
# one required (a ruleset), met only by a bot: still a human approval to wait for, with an empty decision
with mock.patch.object(greenlight, "gh_branch_policy", return_value={"n": 1, "linear": False, "methods": None}):
    botted = gh_pr(latestOpinionatedReviews={"nodes": [{"state": "APPROVED", "author": {"login": greenlight.BOT or "bot"}}]})
assert botted["_approvals_required"] == 1 and greenlight.approvals_needed(botted)
with mock.patch.object(greenlight, "repo_bot", return_value=greenlight.BOT or "bot"):
    assert ev(botted, gws(project="someone/tool"))["owner"] == "reviewers"
# GitLab: approvals_required 0 and none left is no blocker; 1 required is
assert not greenlight.approvals_needed({"_approvals_required": 0, "_approvals_left": 0, "detailed_merge_status": "mergeable"})
assert greenlight.approvals_needed({"_approvals_required": 1, "_approvals_left": 0, "detailed_merge_status": "mergeable"})
assert greenlight.approvals_needed({"_approvals_required": 1, "_approvals_left": 1, "detailed_merge_status": "not_approved"})
stacked = gh_pr(baseRefName="plan-view") | {"_base_mr": 13}
assert (ev(stacked)["owner"], ev(stacked)["action"]) == ("dependency", "targets plan-view: waiting on #13 to merge first")
assert ev(gh_pr(baseRefName="plan-view"))["owner"] == "me" and not ev(gh_pr(baseRefName="plan-view")).get("cmd")
with mock.patch.object(greenlight, "lifecycle_opts", return_value={"merge_any_base"}):
    with mock.patch.object(audit, "merge_verdict", return_value={"ok": True, "failed": [], "target_oid": "base1"}):
        assert ev(gh_pr(baseRefName="plan-view", latestOpinionatedReviews={"nodes": [{"state": "APPROVED", "author": {"login": "a"}}]}))["owner"] == "greenlight"
assert (ev(gh_pr(commits=roll("FAILURE")))["step"], ev(gh_pr(commits=roll("FAILURE")))["owner"]) == ("ci_green", "agent")
assert ev(gh_pr(mergeable="CONFLICTING", mergeStateStatus="DIRTY"))["step"] == "no_conflicts"
assert ev(gh_pr(reviewThreads={"nodes": [th("alice", "alice")]}))["step"] == "threads"
assert greenlight.post_merge("octo/greenlight") == []  # greenlight.md has no deploy: nothing comes after the merge
e = ev(gh_pr(state="MERGED"))
assert (e["step"], e["owner"], e.get("cmd")) == ("done", "done", None), e  # merged is done, and no sign-off is asked
assert ev(gh_pr(state="CLOSED"))["owner"] == "done"
assert ev(gh_pr(author={"login": "alice"}))["action"] == "review it"  # someone else's PR is a review
assert ev(gh_pr(mergeable="UNKNOWN", mergeStateStatus="UNKNOWN"))["owner"] == "ci"
assert ev(gh_pr(mergeStateStatus="BLOCKED"))["owner"] == "me"
greenlight.verify_record("octo/greenlight", 23, "reset")
# GitLab rows keep glab commands
assert greenlight.evaluate(ws(), mr(draft=True), None)["cmd"][:3] == ["glab", "mr", "update"]

# scan: GitHub workspaces are tracked; the PR comes from Orca's linked PR, else the head branch,
# else the open PR closing the goal's issue, else the newest PR of any state on the branch
def wt(name, goal, branch=None, linked=None, issue=None):
    return {"worktreeId": name, "id": name, "displayName": name, "path": "/nonexistent/" + name, "repoId": "gh",
            "branch": "refs/heads/" + (branch or name), "comment": goal, "linkedPR": linked, "linkedIssue": issue, "agents": []}
WTS = [wt("ws-linked", "Merge MR for #14", linked=17),
       wt("ws-linked-obj", "Merge MR for #39", linked={"number": 39, "url": "https://github.com/octo/greenlight/pull/39"}), wt("ws-branch", "Merge MR for #21"),
       wt("ws-issue", "Merge MR for #20", branch="renamed"), wt("ws-old", "Merge MR for #9"),
       wt("ws-none", "Merge MR for #30"),
       {"worktreeId": "gl", "displayName": "gl", "path": "/x", "repoId": "other", "branch": "refs/heads/x", "comment": "y", "agents": []},
       {**wt("gh-main", ""), "branch": "refs/heads/main", "isMainWorktree": True},
       wt("voice-echo", "Rebase it - merge conflicts with base", branch="main")]  # a copy of the base branch: no lifecycle
FULL = [{"id": "gh", "repoId": "gh", "projectId": "github:octo/greenlight"},
        {"id": "other", "repoId": "other", "projectId": "repo:e749bc1b"}]
def fake_orca(*a):
    if a[:2] == ("worktree", "ps"):
        return {"worktrees": WTS}
    if a[:2] == ("worktree", "list"):
        return {"worktrees": FULL}
    return {"terminals": []}
OPEN = [{"number": 22, "headRefName": "ws-branch", "closingIssuesReferences": []},
        {"number": 23, "headRefName": "elsewhere", "closingIssuesReferences": [{"number": 20}]},
        {"number": 13, "headRefName": "plan-view", "closingIssuesReferences": []}]
def fake_pr(project, n, forge="gitlab"):
    assert forge == "github" and project == "octo/greenlight" and isinstance(n, int), n  # gh rejects `$n: Int!` = a dict
    bot_th = {"isResolved": False, "first": {"nodes": [{"author": {"login": greenlight.BOT}, "body": "Critical: leak"}]},
              "last": {"nodes": [{"author": {"login": greenlight.BOT}}]}}
    mine_th = {"isResolved": False, "first": {"nodes": [{"author": {"login": "alice"}, "body": "why?"}]}, "last": {"nodes": [{"author": {"login": "octo"}}]}}
    return gh_pr(number=n, state="MERGED" if n == 9 else "OPEN", baseRefName="plan-view" if n == 22 else "main",
                 **({"reviewThreads": {"nodes": [bot_th, mine_th]}} if n == 23 else {}))
def fake_gh(*a):
    return [{"number": 9}] if "ws-old" in a else []
(greenlight.STATE / "last.json").unlink(missing_ok=True)  # the precheck test above leaves a non-JSON snapshot
greenlight.verify_record("octo/greenlight", 22, "pass", sha="abc", **GRADED)
with mock.patch.object(greenlight, "orca", side_effect=fake_orca), mock.patch.object(greenlight, "gh_open_prs", return_value=OPEN), \
        mock.patch.object(greenlight, "mr_details", side_effect=fake_pr), mock.patch.object(greenlight, "gh", side_effect=fake_gh), \
        mock.patch.object(greenlight, "gl", side_effect=AssertionError("GitHub rows must not call GitLab")):
    greenlight.PROJECT_HOST["octo/greenlight"] = "old.test"
    res = greenlight.scan(save=False)
    assert greenlight.PROJECT_HOST["octo/greenlight"] == ""
    WTS[2]["comment"] = ""
    greenlight.backfills_update(lambda d: d.__setitem__("ws-branch", {"comment": "", "branch": "ws-branch", "linked_mr": None,
                                                            "resolved_mr": 21, "goal": "Merge #21: old PR", "forge": "github", "project": "octo/greenlight"}))
    replaced = greenlight.scan(save=False)
    assert next(r for r in replaced["rows"] if r["name"] == "ws-branch")["goal"] == ""
    (greenlight.STATE / "last.json").write_text(json.dumps({"scan_started_ns": 9999999999999999999, "rows": []}))
    with mock.patch.object(greenlight, "keep", return_value=False):
        greenlight.scan(save=True)
    assert greenlight.backfills_load()["ws-branch"]["resolved_mr"] == 21  # rejected stale scan cannot prune it
    WTS[2]["comment"] = "Merge MR for #21"
    greenlight.backfills_update(lambda d: d.pop("ws-branch", None))
by = {r["name"]: r for r in res["rows"]}
assert not greenlight.on_base(WTS[-2], greenlight.base_branches(WTS)) and greenlight.on_base(WTS[-1], greenlight.base_branches(WTS))
assert res["skipped"] == 3 and set(by) == {"ws-linked", "ws-linked-obj", "ws-branch", "ws-issue", "ws-old", "ws-none"}
assert {n: r["mr"] and r["mr"]["ref"] for n, r in by.items()} == {"ws-linked": "#17", "ws-linked-obj": "#39", "ws-branch": "#22", "ws-issue": "#23",
                                                                   "ws-old": "#9", "ws-none": None}
assert by["ws-issue"]["mr"]["threads"] == 2 and by["ws-issue"]["mr"]["todo_threads"] == [f'{greenlight.BOT}: "Critical: leak"']  # the bot's finding, not my answered one
assert by["ws-branch"]["next"]["owner"] == "dependency" and "#13" in by["ws-branch"]["next"]["action"]  # stacked on plan-view
assert by["ws-old"]["next"]["step"] == "done" and by["ws-none"]["next"]["step"] == "freeform"
assert by["ws-issue"]["mr"]["forge"] == "github" and by["ws-issue"]["mr"]["author"] == "octo"
assert by["ws-issue"]["mr"]["updated_at"] == "2026-11-04T21:09:04Z"  # idle board age (#208 phase 6)
assert by["ws-issue"]["project"] == "octo/greenlight" and by["ws-issue"]["forge"] == "github"
page = greenlight.report(res)
assert ">#23</a>" in page and "Waiting on another MR/PR" in page and "!23" not in page
greenlight.verify_record("octo/greenlight", 22, "reset")

# cleanup: a merged or closed GitHub PR finishes the workspace like a merged/closed MR; an open one keeps it
import cleanup
repo = cleanup.Repo.__new__(cleanup.Repo)
repo.path, repo.error, repo.host, repo.project, repo.base, repo.default = "/r", None, "github.com", "octo/greenlight", "origin/main", "main"
def gh_cleanup(state, linked=None):
    pr = {"number": 23, "state": state, "headRefOid": "tip", "author": {"login": "octo"}, "latestReviews": []}
    def fake_run(cmd, cwd=None, timeout=60, check=True):
        if cmd[:2] == ["gh", "api"]:
            return subprocess.CompletedProcess(cmd, 0, '{"login": "octo"}', "")
        if cmd[0] == "gh":  # the linked PR is viewed; the branch is always looked up too (a newer PR may exist)
            assert cmd[2] == "list" or linked, cmd
            return subprocess.CompletedProcess(cmd, 0, json.dumps(pr if cmd[2] == "view" else [pr]), "")
        out = {"config": "refs/heads/b", "rev-parse": "tip", "status": ""}.get(cmd[3], "")
        return subprocess.CompletedProcess(cmd, 0, out, "")
    with mock.patch.object(cleanup, "run", side_effect=fake_run), mock.patch.object(cleanup.os.path, "isdir", return_value=True):
        return cleanup.evaluate({"id": "w", "path": "/w", "branch": "refs/heads/b", "linkedPR": linked}, repo, set())
with mock.patch.object(greenlight, "post_merge", return_value=[]):  # a lifecycle with nothing after merge
    assert gh_cleanup("MERGED") == ("candidate", "MR #23 merged")
    assert gh_cleanup("MERGED", linked=23) == ("candidate", "MR #23 merged")
assert gh_cleanup("CLOSED") == ("candidate", "MR #23 closed")
assert cleanup.mr_numbers({"linkedPR": {"number": 39}}, "b", repo) == [39]  # newer Orca links a PR as an object
assert gh_cleanup("OPEN")[0] == "keep"
# a merged PR whose lifecycle has steps after merge stays until greenlight's scan says they're done
with mock.patch.object(greenlight, "post_merge", return_value=["deploy"]):
    (greenlight.STATE / "last.json").write_text(json.dumps({"rows": [{"path": "/w", "next": {"step": "deploy", "owner": "me"}}]}))
    assert gh_cleanup("MERGED") == ("keep", "MR #23 merged, still to do: deploy")
    (greenlight.STATE / "last.json").write_text(json.dumps({"rows": []}))  # not scanned since the merge: keep
    assert gh_cleanup("MERGED") == ("keep", "MR #23 merged, still to do: deploy")
    (greenlight.STATE / "last.json").write_text(json.dumps({"rows": [{"path": "/w", "next": {"step": "done", "owner": "done"}}]}))
    cleanup.clear_caches()
    assert gh_cleanup("MERGED") == ("keep", "MR #23 merged, still to do: deploy")  # path-only done row is ambiguous
    (greenlight.STATE / "last.json").write_text(json.dumps({"rows": [{
        "path": "/w", "project": "octo/greenlight", "forge": "github",
        "mr": {"iid": 23, "state": "merged", "sha": "tip"},
        "next": {"step": "done", "owner": "done"},
    }]}))
    cleanup.clear_caches()
    assert gh_cleanup("MERGED") == ("candidate", "MR #23 merged")
print("github ok")

# --- config.json knobs
(greenlight.STATE / "config.json").write_text('{"merge_method": "squash", "auto_merge": true}')
assert greenlight.config()["merge_method"] == "squash" and greenlight.config()["agents"] == ["claude", "codex", "agy"]
cfg, greenlight.CONFIG = greenlight.CONFIG, greenlight.config()
with mock.patch.object(audit, "merge_verdict", return_value={"ok": True, "failed": [], "target_oid": "base1"}):
    assert greenlight.evaluate(ws(), mr(), None)["cmd"][-1] == "--squash"
greenlight.BOT = None  # no review bot: the step passes
with mock.patch.object(audit, "merge_verdict", return_value={"ok": True, "failed": [], "target_oid": "base1"}):
    assert nxt(mr(assignees=[], reviewers=[])) == ("merge", "greenlight")
greenlight.CONFIG = {**greenlight.CONFIG, "require_human_approval": False}
with mock.patch.object(audit, "merge_verdict", return_value={"ok": True, "failed": [], "target_oid": "base1"}):
    assert nxt(mr(_approved_by=[])) == ("merge", "greenlight")
greenlight.CONFIG, greenlight.BOT = cfg, "review-bot"
(greenlight.STATE / "lifecycles/opts.md").write_text("Options: `solo` `milestone=v`\n")
assert greenlight.lifecycle_opts("x/opts") == {"solo": "", "milestone": "v"}
# GitHub release-train repo: the review bot and milestone steps edit the PR with gh
gw = {"project": "octo/widgets", "forge": "github", "goal": "", "branch": "b"}
shutil.copy(greenlight.ROOT / "examples/lifecycles/release-train.md", greenlight.STATE / "lifecycles/widgets.md")
e = greenlight.evaluate(gw, mr(assignees=[]), {"title": "Release-9.9.9"})
assert e["cmd"] == ["gh", "pr", "edit", "1", "-R", "octo/widgets", "--add-assignee", "review-bot", "--add-reviewer", "review-bot"], e
e = greenlight.evaluate(gw, mr(milestone=None), {"title": "Release-9.9.9"})
assert e["cmd"] == ["gh", "pr", "edit", "1", "-R", "octo/widgets", "--milestone", "Release-9.9.9"], e
with mock.patch.object(greenlight, "gh", return_value=[{"title": "Release-1.2.3", "due_on": "2033-01-02T00:00:00Z"},
                                                  {"title": "Backlog", "due_on": None}]):
    assert greenlight.release_milestone("octo/widgets", "github")["title"] == "Release-1.2.3"
print("config ok")
# --- custom stages: a label, or the user's sign-off (remembered per MR); the doc round-trips through the writer
doc = greenlight.lifecycle_doc("acme/release-train")
doc = {**doc, "stages": [{"key": "ci_green", "req": "green"}, {"key": "qa", "req": "QA\npassed", "done": "label=qa-ok"},
                         {"key": "security", "req": "Security looked.", "done": "signoff"}, {"key": "merge", "req": ""}],
       "options": {"solo": "", "milestone": "v"}, "rules": "1. `nope` never a stage.\nNo force-push.",
       "checklist": "- `app/*.html`: run Playwright\n1. `also_nope` never a stage."}
(greenlight.STATE / "lifecycles/custom.md").write_text(greenlight.lifecycle_md("custom", doc))
back = greenlight.lifecycle_doc("acme/custom")
assert [(s["key"], s["done"]) for s in back["stages"]] == [("ci_green", ""), ("qa", "label=qa-ok"), ("security", "signoff"), ("merge", "")], back
assert back["stages"][1]["req"] == "QA passed" and back["options"] == doc["options"] and back["rules"] == doc["rules"] and back["source"] == "yours"
assert back["checklist"] == doc["checklist"], back
# checklist first, rules second: both sections still parse, and neither leaks a stage
(greenlight.STATE / "lifecycles/rev.md").write_text("# rev\n\n1. `merge` — merge\n\n## Checklist\n\n- `a.py`: test a\n\n## Rules\n\nBe careful.\n")
rev = greenlight.lifecycle_doc("acme/rev")
assert [s["key"] for s in rev["stages"]] == ["merge"] and rev["checklist"] == "- `a.py`: test a" and rev["rules"] == "Be careful.", rev
gl_doc = greenlight.lifecycle_doc("octo/greenlight")  # the bundled one carries both, with no stray template braces
from orch.briefs import TEST_RIG_SAFETY_RULE as _TEST_RIG_SAFETY_RULE
assert gl_doc["rules"] and gl_doc["checklist"] and _TEST_RIG_SAFETY_RULE in gl_doc["rules"], gl_doc
assert "{" not in (gl_doc["rules"] + gl_doc["checklist"]).replace(_TEST_RIG_SAFETY_RULE, ""), gl_doc
assert greenlight.lifecycle_doc("acme/release-train")["checklist"] == ""  # a lifecycle with none
# your saved copy follows each part of its base you never changed (#417's reorder reached no one with an old full copy)
_bf = greenlight.STATE / "base-follow.md"
_base = lambda: (_bf, _bf.read_text(), "bundled")
_v = lambda order, rules: ("# follow\n\nWhy.\n\nOptions: `automerge`\n\n" + "\n".join(
    f"{i}. `{k}` — {k}." + (" Done: `label=reviewed`" if k == "reviewed" else "") for i, k in enumerate(order, 1)) + f"\n\n## Rules\n\n{rules}\n")
_own = greenlight.STATE / "lifecycles/follow.md"
_keys = lambda: [s["key"] for s in greenlight.lifecycle_doc("acme/follow")["stages"]]
with mock.patch.object(greenlight, "_base_source", lambda p, repo=True: _base()):
    _bf.write_text(_v(["ci_green", "verified", "reviewed", "merge"], "r1"))
    _d = greenlight.lifecycle_doc("acme/follow")
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", {**_d, "options": {"solo": ""}}))  # you changed only the options
    _d = greenlight.lifecycle_doc("acme/follow")
    assert (_d["source"], _d["intro"], _d.get("follows_base")) == ("yours", "Why.", None), _d  # the stamp is no part of the intro
    _bf.write_text(_v(["ci_green", "verified", "reviewed", "milestone", "merge"], "r1"))  # the base adds a step: yours follows
    _d = greenlight.lifecycle_doc("acme/follow")
    assert _keys() == ["ci_green", "verified", "reviewed", "milestone", "merge"] and _d["follows_base"] == ["stages"], _d
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", {**_d, "stages": [s for s in _d["stages"] if s["key"] != "milestone"]}))
    assert _keys() == ["ci_green", "verified", "reviewed", "merge"]  # you took it back out, as it was: that edit is yours and stays
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", _d))  # saved equal to the base again: it follows again
    _bf.write_text(_v(["ci_green", "verified", "reviewed", "merge"], "r1"))
    assert _keys() == ["ci_green", "verified", "reviewed", "merge"]
    _bf.write_text(_v(["ci_green", "reviewed", "verified", "merge"], "r2"))  # the base reorders and rewrites its rules
    _d = greenlight.lifecycle_doc("acme/follow")
    assert _keys() == ["ci_green", "reviewed", "verified", "merge"] and _d["rules"] == "r2" and _d["options"] == {"solo": ""}, _d
    assert _d["follows_base"] == ["stages", "rules"] and _d["base"] == {"file": str(_bf), "source": "bundled"}, _d
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", {**_d, "stages": _d["stages"][::-1][1:] + [_d["stages"][-1]]}))
    _mine = _keys()  # you reordered the steps yourself: a later base change never takes that back
    assert _mine == ["verified", "reviewed", "ci_green", "merge"], _mine
    _bf.write_text(_v(["ci_green", "verified", "merge"], "r3"))
    assert _keys() == _mine and greenlight.lifecycle_doc("acme/follow")["rules"] == "r3"
    _own.write_text(_v(["ci_green", "verified", "reviewed", "merge"], "old"))  # a copy saved before stamps: all yours, as before
    _bf.write_text(_v(["ci_green", "reviewed", "verified", "merge"], "r4"))
    assert _keys() == ["ci_green", "verified", "reviewed", "merge"] and "follows_base" not in greenlight.lifecycle_doc("acme/follow")
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", greenlight.lifecycle_doc("acme/follow")))
    _bf = _bf.rename(_bf.with_name("other-follow.md"))  # another bundled file is the base now (by name)
    _bf.write_text(_v(["merge"], "r5").replace("Why.", "Because."))
    assert greenlight.lifecycle_doc("acme/follow")["intro"] == "Why."  # the intro you never changed doesn't follow that file
_own.unlink()
# a save that doesn't send a part (the app never sends local checks; the host picker sends only options) keeps your saved text
# of one that follows its base, and it keeps following: a dev copy's base is the PR's, and its checks never land in your file
with mock.patch.object(greenlight, "_base_source", lambda p, repo=True: _base()):
    _lc = lambda c: _v(["ci_green", "merge"], "r1") + f"\n## Local Checks\n\n- `lint`: {c}\n"
    _bf.write_text(_lc("make lint"))
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", {**greenlight.lifecycle_doc("acme/follow"), "intro": "Mine."}))
    _bf.write_text(_lc("make lint2"))  # the base under test (a PR's) changes its checks
    _d = greenlight.lifecycle_doc("acme/follow")
    assert _d["follows_base"] == ["local_checks"] and "lint2" in _d["local_checks"], _d
    _sent = {k: v for k, v in _d.items() if k != "local_checks"}
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", {**_sent, "rules": "Mine."}, unsent=["local_checks"]))
    assert "lint2" not in _own.read_text() and "make lint" in _own.read_text(), _own.read_text()
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", {"options": {"solo": ""}},
                                                    unsent=[k for k in greenlight.BASE_PARTS if k != "options"]))
    _d = greenlight.lifecycle_doc("acme/follow")  # still following, and what you set stayed yours
    assert "lint2" not in _own.read_text() and "lint2" in _d["local_checks"] and _d["follows_base"] == ["local_checks"], _d
    assert (_d["rules"], _d["intro"], _d["options"]) == ("Mine.", "Mine.", {"solo": ""}), _d
    _bf.write_text(_lc("make lint"))  # an unsent part of yours that the base later matches follows, like a sent one
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", {"options": {}}, unsent=["intro", "stages", "rules", "checklist", "local_checks"]))
    _bf.write_text(_lc("make lint3"))
    assert "lint3" in greenlight.lifecycle_doc("acme/follow")["local_checks"]
_own.unlink()
# a copy saved over a bundled lifecycle keeps it as its base after a repo playbook is approved: a save never freezes what followed it
_play = greenlight.STATE / "base-play.md"
with mock.patch.object(greenlight, "_base_source", lambda p, repo=True: (_play, _play.read_text(), "repo") if repo and _play.exists() else _base()):
    _bf.write_text(_v(["ci_green", "merge"], "b1"))
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", {**greenlight.lifecycle_doc("acme/follow"), "intro": "Mine."}))
    _bf.write_text(_v(["ci_green", "merge"], "b2"))
    assert greenlight.lifecycle_doc("acme/follow")["rules"] == "b2"
    _play.write_text(_v(["ci_green", "qa", "merge"], "p1"))  # the repo's playbook, approved
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", {**greenlight.lifecycle_doc("acme/follow"), "options": {"solo": ""}}))
    assert "src=bundled " in _own.read_text()
    _bf.write_text(_v(["ci_green", "merge"], "b3"))
    _d = greenlight.lifecycle_doc("acme/follow")
    assert (_d["rules"], _d["intro"], _d["options"], _d["follows_base"]) == ("b3", "Mine.", {"solo": ""}, ["rules"]), _d
_own.unlink()
_play.unlink()
# a base's steps no save could write (a check step after merge) aren't followed, so your copy still saves; its rules are, and
# once its steps are fixed they follow again
with mock.patch.object(greenlight, "_base_source", lambda p, repo=True: _base()):
    _bf.write_text(_v(["ci_green", "merge"], "b1"))
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", {**greenlight.lifecycle_doc("acme/follow"), "intro": "Mine."}))
    _bf.write_text(_v(["ci_green", "merge"], "b2").replace("2. `merge` — merge.", "2. `merge` — merge.\n3. `deploy` — d. Done: `check=deploy`"))
    _d = greenlight.lifecycle_doc("acme/follow")
    assert [s["key"] for s in _d["stages"]] == ["ci_green", "merge"] and (_d["rules"], _d["follows_base"]) == ("b2", ["rules"]), _d
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", {**_d, "options": {"solo": ""}}))  # saves, keeping the stamp
    _bf.write_text(_v(["ci_green", "deploy", "merge"], "b3"))
    _d = greenlight.lifecycle_doc("acme/follow")
    assert [s["key"] for s in _d["stages"]] == ["ci_green", "deploy", "merge"] and _d["rules"] == "b3", _d
_own.unlink()
# a save through another repo by the same name stamps that repo's base, even one whose steps no save could write
_ids = {"orgx/app": "idx", "orgy/app": "idy"}
_own = greenlight.STATE / "lifecycles/app.md"
with mock.patch.object(greenlight, "_base_source", lambda p, repo=True: (_bf, _bf.read_text(), "repo")), \
        mock.patch.object(greenlight, "_base_id", lambda p, k, f=None: _ids[p]):
    _bf.write_text(_v(["ci_green", "merge"], "x1"))
    _own.write_text(greenlight.stamped_lifecycle_md("orgx/app", {**greenlight.lifecycle_doc("orgx/app"), "intro": "Mine."}))
    assert " id=idx " in _own.read_text()
    _bf.write_text(_v(["merge", "ci_green"], "y1"))  # orgy's playbook: a step after merge no save could write
    _own.write_text(greenlight.stamped_lifecycle_md("orgy/app", greenlight.lifecycle_doc("orgy/app")))
    assert " id=idy " in _own.read_text(), _own.read_text()
    _bf.write_text(_v(["ci_green", "qa", "merge"], "y2"))  # orgy fixes it: your steps were orgx's, so they're no part of orgy's
    assert [s["key"] for s in greenlight.lifecycle_doc("orgy/app")["stages"]] == ["ci_green", "merge"]
_own.unlink()
_own = greenlight.STATE / "lifecycles/follow.md"
_cr = _v(["ci_green", "merge"], "c1").replace("Options: `automerge`", "Options: `automerge` `milestone=a\rb`")  # a playbook's raw bytes
assert greenlight._as_saved("acme/follow", _bf, _cr, "repo")[1] == {"options"}  # a guard: no parsed file holds such an option
# a step a save rewrites again on the next save (a dropped Owner: joins Run: to a command) is read as it settles, so it follows
_nest = lambda extra: f"# n\n\n1. `ci_green` — CI. Run: Owner: `me` `make ci`\n2. `qa` — QA.\n{extra}3. `merge` — m.\n"
with mock.patch.object(greenlight, "_base_source", lambda p, repo=True: _base()):
    _bf.write_text(_v(["ci_green", "qa", "merge"], "n1"))
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", {**greenlight.lifecycle_doc("acme/follow"), "intro": "Mine."}))
    _bf.write_text(_nest(""))
    _d = greenlight.lifecycle_doc("acme/follow")
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", {**_d, "options": {"solo": ""}}))
    _bf.write_text(_nest("3. `docs` — Docs.\n").replace("3. `merge`", "4. `merge`"))
    assert [s["key"] for s in greenlight.lifecycle_doc("acme/follow")["stages"]] == ["ci_green", "qa", "docs", "merge"]
    _own.unlink()  # a first save over such a base (the page shows it as read) follows it too, however deep it nests
    _bf.write_text(_nest("").replace("Run: Owner:", "Run: Owner: Phase:").replace("`me` `make ci`", "`build` `me` `make ci`"))
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", {**greenlight.lifecycle_doc("acme/follow"), "intro": "Mine."}))
    _bf.write_text(_bf.read_text().replace("3. `merge`", "3. `docs` — Docs.\n4. `merge`"))
    assert greenlight.lifecycle_doc("acme/follow")["follows_base"] == ["stages"]
    _deep = "# d\n\n1. `merge` — m.\n2. `deploy` — d. Done: Run: `x` `check=b`\n"  # settles into a check step after merge
    assert greenlight._as_saved("acme/follow", _bf, _deep, "bundled")[1] == {"stages"}
_own.unlink()
# a playbook committed with CRLF line endings (trust reads its raw bytes) parses as read_text reads any other lifecycle: its
# multi-line parts still follow, and a bare CR is a line break in the copy-less reading and in your copy's alike
_raw = []  # the playbook's text lives here, not in a file: each change must drop the stat-keyed lifecycle cache by hand
_trusted = lambda m: ({"repo": str(greenlight.STATE), "files": {greenlight.trust.LIFECYCLE: _raw[-1]}}, True)
with mock.patch.object(greenlight, "repo_main", lambda p: "/srv/crlf"), mock.patch.object(greenlight.trust, "trusted", _trusted), \
        mock.patch.object(greenlight, "_base_id", lambda p, k, f=None: "idc"):
    _raw.append(_v(["ci_green", "merge"], "Rule one.\nRule two.").replace("\n", "\r\n"))
    greenlight.clear_caches()
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", {**greenlight.lifecycle_doc("acme/follow"), "options": {"solo": ""}}))
    _raw.append(_v(["ci_green", "merge"], "Rule one.\nRule two.\nRule three.").replace("\n", "\r\n"))
    greenlight.clear_caches()
    _d = greenlight.lifecycle_doc("acme/follow")
    assert (_d["rules"], _d["follows_base"]) == ("Rule one.\nRule two.\nRule three.", ["rules"]), _d
    _raw.append(_raw[-1].replace("Why.", "Why.\r1. `merge` — see below."))  # the playbook now reads with merge twice
    greenlight.clear_caches()
    _own.unlink()
    assert [s["key"] for s in greenlight.lifecycle_doc("acme/follow")["stages"]] == ["merge", "ci_green", "merge"]
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", {**_d, "intro": "Mine."}))  # your copy keeps its own steps
    _d = greenlight.lifecycle_doc("acme/follow")
    assert [s["key"] for s in _d["stages"]] == ["ci_green", "merge"] and "stages" not in _d.get("follows_base", []), _d
    greenlight.stamped_lifecycle_md("acme/follow", _d)  # and your copy still saves
_own.unlink()
# a copy saved over default.md keeps following it when a bundled lifecycle for the repo ships later, and a save keeps that base
_dflt = greenlight.ROOT / "lifecycles/default.md"
with mock.patch.object(greenlight, "ROOT", greenlight.STATE / "skill"):
    (greenlight.ROOT / "lifecycles").mkdir(parents=True)
    _dm = greenlight.ROOT / "lifecycles/default.md"
    _dm.write_text(_dflt.read_text() + "\n## Rules\n\nD1.\n")
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", {**greenlight.lifecycle_doc("acme/follow"), "options": {"solo": ""}}))
    assert "src=default " in _own.read_text()
    (greenlight.ROOT / "lifecycles/follow.md").write_text(_v(["ci_green", "merge"], "B1."))  # the skill ships one for this repo
    _dm.write_text(_dm.read_text().replace("D1.", "D2."))
    assert "D2." in greenlight.lifecycle_doc("acme/follow")["rules"]
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", greenlight.lifecycle_doc("acme/follow")))
    _dm.write_text(_dm.read_text().replace("D2.", "D3."))
    assert "src=default " in _own.read_text() and "D3." in greenlight.lifecycle_doc("acme/follow")["rules"]
_own.unlink()
# a hand-written base a save tidies (a step's double space, a Run: off a sign-off) still follows in the parts you never changed
_hw = lambda extra: f"# hw\n\n1. `ci_green` — CI green.  Then wait.\n2. `qa` — QA. Done: `label=qa` Run: `make qa`\n{extra}3. `merge` — m.\n"
with mock.patch.object(greenlight, "_base_source", lambda p, repo=True: _base()):
    _bf.write_text(_hw(""))
    _own.write_text(greenlight.stamped_lifecycle_md("acme/follow", {**greenlight.lifecycle_doc("acme/follow"), "intro": "Mine."}))
    assert "follows_base" not in greenlight.lifecycle_doc("acme/follow")  # unchanged, so nothing to take from it
    _bf.write_text(_hw("3. `docs` — Docs.\n").replace("3. `merge`", "4. `merge`"))
    _d = greenlight.lifecycle_doc("acme/follow")
    assert [s["key"] for s in _d["stages"]] == ["ci_green", "qa", "docs", "merge"] and _d["follows_base"] == ["stages"], _d
_own.unlink()
# a copy follows only the kind of base it was saved over: a repo playbook whose trust lapsed is no reason to take default.md's steps
from pathlib import Path as _Path
_rp = _Path(tempfile.mkdtemp()) / "followapp"
(_rp / ".greenlight").mkdir(parents=True)
subprocess.run(["git", "init", "-q", str(_rp)], check=True)
_rl = _rp / ".greenlight/lifecycle.md"
_rl.write_text("# app\n\nOptions: `automerge`\n\n1. `ci_green` — CI.\n2. `qa` — QA. Done: `signoff`\n3. `merge` — m.\n\n## Rules\n\nRepo rule.\n")
import trust
trust.allow(str(_rp))
_own = greenlight.STATE / "lifecycles/followapp.md"
_own.write_text(greenlight.stamped_lifecycle_md(str(_rp), {**greenlight.lifecycle_doc(str(_rp)), "intro": "Mine."}))
assert "src=repo " in _own.read_text()
_rl.write_text(_rl.read_text() + "More.\n")  # an upstream edit: the playbook waits for your approval again
greenlight.UNTRUSTED.clear()
_d = greenlight.lifecycle_doc(str(_rp))
assert [s["key"] for s in _d["stages"]] == ["ci_green", "qa", "merge"] and _d["rules"] == "Repo rule." and "follows_base" not in _d, _d
assert len(greenlight.UNTRUSTED) == 1  # and you're asked to approve it again
_own.write_text(greenlight.stamped_lifecycle_md(str(_rp), {**_d, "options": {"solo": ""}}))  # a Settings save meanwhile
assert "src=repo " in _own.read_text()  # keeps the playbook as its base, not default.md
trust.allow(str(_rp))  # approved: the playbook's new rules reach your copy, your intro stays
_d = greenlight.lifecycle_doc(str(_rp))
assert (_d["rules"], _d["intro"], _d["follows_base"], _d["base"]["source"]) == ("Repo rule.\nMore.", "Mine.", ["rules"], "repo"), _d
assert _d["options"] == {"solo": ""} and [s["key"] for s in _d["stages"]] == ["ci_green", "qa", "merge"], _d
_own.write_text(greenlight.stamped_lifecycle_md(str(_rp), _d))  # a save while trusted takes the playbook's current hashes
_rl.write_text(_rl.read_text() + "Most.\n")
trust.allow(str(_rp))
assert greenlight.lifecycle_doc(str(_rp))["rules"] == "Repo rule.\nMore.\nMost.", _own.read_text()  # so its next edit arrives too
_rb = _Path(tempfile.mkdtemp()) / "followapp"  # another repo by the same name shares that copy, never its stamp
(_rb / ".greenlight").mkdir(parents=True)
subprocess.run(["git", "init", "-q", str(_rb)], check=True)
(_rb / ".greenlight/lifecycle.md").write_text(_rl.read_text().replace("Repo rule.", "Other rule.").replace("3. `merge`", "3. `qa2` — Q.\n4. `merge`"))
greenlight.UNTRUSTED.clear()
assert greenlight.lifecycle_doc(str(_rb))["rules"] == "Repo rule.\nMore."  # its playbook awaits approval: your file's text
assert not greenlight.UNTRUSTED  # and reading it never asks you to approve a playbook your copy wouldn't follow anyway
_own.write_text(greenlight.stamped_lifecycle_md(str(_rb), greenlight.lifecycle_doc(str(_rb))))  # saved meanwhile: re-stamped
assert "src=default " in _own.read_text()
_own.write_text(greenlight.stamped_lifecycle_md(str(_rp), greenlight.lifecycle_doc(str(_rp))))  # saved on the first repo
assert "src=default " in _own.read_text()  # keeps default.md, the base it was saved over last: no playbook's parts frozen
trust.allow(str(_rb))
_d = greenlight.lifecycle_doc(str(_rb))  # approved, the other repo's playbook is still not the base you saved over
assert [s["key"] for s in _d["stages"]] == ["ci_green", "qa", "merge"] and "follows_base" not in _d, _d  # its qa2 never comes in
_own.unlink()
_rl.write_text(_rl.read_text() + "Again.\n")  # untrusted again; a copy saved over default.md never reads (nor pings about) it
greenlight.UNTRUSTED.clear()
_own.write_text(greenlight.stamped_lifecycle_md(str(_rp), {**greenlight.lifecycle_doc(str(_rp)), "intro": "Mine."}))
assert "src=default " in _own.read_text()
greenlight.UNTRUSTED.clear()
assert greenlight.lifecycle_doc(str(_rp))["intro"] == "Mine." and not greenlight.UNTRUSTED
_own.unlink()
# two clones of one forge project are one base: Settings (by folder name) and the scan (by forge path) may pick either
_clones = [_Path(tempfile.mkdtemp()) / n for n in ("cloneapp", "cloneapp-review")]
for _c in _clones:
    (_c / ".greenlight").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(_c)], check=True)
    subprocess.run(["git", "-C", str(_c), "remote", "add", "origin", "https://example.invalid/acme/cloneapp.git"], check=True)
    (_c / ".greenlight/lifecycle.md").write_text("# app\n\n1. `ci_green` — CI.\n2. `merge` — m.\n\n## Rules\n\nR.\n")
    trust.allow(str(_c))
greenlight.REPO_MAIN.update({"cloneapp": (greenlight.time.monotonic(), str(_clones[0])), "acme/cloneapp": (greenlight.time.monotonic(), str(_clones[1]))})
_own = greenlight.STATE / "lifecycles/cloneapp.md"
_own.write_text(greenlight.stamped_lifecycle_md("cloneapp", {**greenlight.lifecycle_doc("cloneapp"), "intro": "Mine."}))
(_clones[1] / ".greenlight/lifecycle.md").write_text("# app\n\n1. `ci_green` — CI.\n2. `merge` — m.\n\n## Rules\n\nR2.\n")
trust.allow(str(_clones[1]))
assert greenlight.lifecycle_doc("acme/cloneapp")["rules"] == "R2."  # the scan's clone: the same playbook, so it follows
with mock.patch.object(greenlight, "repo_main", lambda p: None):  # a save that can't tell which repo this is keeps the stamp
    _own.write_text(greenlight.stamped_lifecycle_md("cloneapp", greenlight.lifecycle_doc("cloneapp")))
assert "src=repo " in _own.read_text() and greenlight.lifecycle_doc("acme/cloneapp")["rules"] == "R2."
greenlight.REPO_IDS.clear()  # a git that fails to answer: no id (for a TTL, not 30 s per call), nothing follows, a save keeps the stamp
_stamped = _own.read_text().splitlines()[1]
_cfg = _clones[1] / ".git/config"
_cfg.write_text(_cfg.read_text() + "[broken\n")  # git runs but fails (exit 128): no id either, never the checkout's path
assert greenlight._base_id("acme/cloneapp", "repo") is None
_cfg.write_text(_cfg.read_text().replace("[broken\n", ""))
greenlight.REPO_IDS.clear()
with mock.patch.object(greenlight.ade_common, "git", side_effect=subprocess.TimeoutExpired("git", 30)):
    assert greenlight._base_id("acme/cloneapp", "repo") is None and greenlight.ade_common.git.call_count == 1
    assert greenlight._base_id("acme/cloneapp", "repo") is None and greenlight.ade_common.git.call_count == 1
    _d = greenlight.lifecycle_doc("cloneapp")
    assert "follows_base" not in _d, _d
    _own.write_text(greenlight.stamped_lifecycle_md("cloneapp", _d))  # saves your copy's own, older text
assert _own.read_text().splitlines()[1] == _stamped
greenlight.REPO_IDS.clear()  # its TTL is up
(_clones[1] / ".greenlight/lifecycle.md").write_text("# app\n\n1. `ci_green` — CI.\n2. `merge` — m.\n\n## Rules\n\nR3.\n")
trust.allow(str(_clones[1]))
assert greenlight.lifecycle_doc("acme/cloneapp")["rules"] == "R3."  # which still follows once git answers
_main = greenlight.repo_main("acme/cloneapp")
greenlight.REPO_IDS[_main] = (greenlight.time.monotonic() - greenlight.REPO_MAIN_TTL - 1, "stale")  # a long-lived process
assert greenlight._base_id("acme/cloneapp", "repo") == greenlight._base_id("cloneapp", "repo") and greenlight.REPO_IDS[_main][1] == "example.invalid/acme/cloneapp"
_good = greenlight._base_id("acme/cloneapp", "repo")
greenlight.REPO_IDS[_main] = (greenlight.time.monotonic() - greenlight.REPO_MAIN_TTL - 1, "example.invalid/acme/cloneapp")
with mock.patch.object(greenlight.ade_common, "git", side_effect=subprocess.TimeoutExpired("git", 30)):
    assert greenlight._base_id("acme/cloneapp", "repo") == _good  # a git that fails later keeps the key it gave before
greenlight.REPO_IDS[_main] = (greenlight.time.monotonic() - greenlight.REPO_FAIL_TTL - 1, "")  # a failure is asked again sooner
assert greenlight._base_id("acme/cloneapp", "repo") == _good
_own.unlink()  # a first save while git can't answer: a stamp without its id, which follows nothing while unsure
greenlight.REPO_IDS.clear()
with mock.patch.object(greenlight.ade_common, "git", side_effect=subprocess.TimeoutExpired("git", 30)):
    _own.write_text(greenlight.stamped_lifecycle_md("cloneapp", greenlight.lifecycle_doc("cloneapp")))
    assert "src=repo " in _own.read_text() and " id=" not in _own.read_text()
    (_clones[1] / ".greenlight/lifecycle.md").write_text("# app\n\n1. `ci_green` — CI.\n2. `merge` — m.\n\n## Rules\n\nR5.\n")
    trust.allow(str(_clones[1]))
    assert greenlight.lifecycle_doc("acme/cloneapp")["rules"] == "R."  # the first clone's text, as saved: R5. never arrives
greenlight.REPO_IDS.clear()  # its TTL is up
assert greenlight.lifecycle_doc("acme/cloneapp")["rules"] == "R."  # nor once git answers, until a save that knows the id
(_clones[1] / ".greenlight/lifecycle.md").write_text("# app\n\n1. `ci_green` — CI.\n2. `merge` — m.\n\n## Rules\n\nR6.\n")  # unapproved
_own.write_text(greenlight.stamped_lifecycle_md("acme/cloneapp", greenlight.lifecycle_doc("acme/cloneapp")))  # a save meanwhile
assert "src=repo " in _own.read_text() and " id=" not in _own.read_text()  # keeps the playbook as its base, not default.md
subprocess.run(["git", "-C", str(_clones[0]), "remote", "remove", "origin"], check=True)  # no origin at all: its checkout
greenlight.REPO_IDS.clear()
assert greenlight._base_id("cloneapp", "repo") == greenlight.hashlib.sha256(str(_clones[0]).encode()).hexdigest()[:8]
assert greenlight._stamp("# t\n<!-- greenlight-base: src=default\nWhy. -->\n") == {}  # a stamp is one line (no scan to the end)
# a stamp line with trailing blanks, or moved above the title, is still the stamp, and never part of the intro
_txt = "# t lifecycle\n<!-- greenlight-base: src=default -->\n\nWhy.\n\n1. `merge` — m.\n"
for _t in (_txt.replace("-->", "-->  "), "<!-- greenlight-base: src=default -->\n" + _txt.replace("<!-- greenlight-base: src=default -->\n", ""),
           "<!-- greenlight-base: src=default -->\n\n" + _txt.replace("<!-- greenlight-base: src=default -->\n", "")):
    assert greenlight._stamp(_t) == {"src": "default"} and greenlight._parse_lifecycle(_Path("t.md"), _t, "yours")["intro"] == "Why.", _t
# one forge project however its remote is written
_at = "@"  # fixtures spell the remotes' user part apart, so no scan reads them as an address
assert {greenlight._forge_key(r) for r in ("git" + _at + "GitHub.com:acme/app.git", "https://github.com/acme/app",
        "ssh://git" + _at + "github.com/acme/app.git", "ssh://git" + _at + "ssh.github.com:443/acme/app.git", "git" + _at + "SSH.GitHub.com:acme/app",
        "https://token" + _at + "github.com/acme/app.git/", "ssh://git" + _at + "github.com:22/acme/app")} == {"github.com/acme/app"}
assert greenlight._forge_key("git" + _at + "github.com:1234/app.git") == "github.com/1234/app" != greenlight._forge_key("git" + _at + "github.com:5678/app")
assert greenlight._forge_key("git" + _at + "ssh.example.com:team/app") != greenlight._forge_key("git" + _at + "example.com:team/app")
assert greenlight._forge_key("https://git.example.com:3000/acme/app.git") == "git.example.com:3000/acme/app" != greenlight._forge_key("https://git.example.com/acme/app")
assert greenlight._forge_key("ssh://git" + _at + "altssh.bitbucket.org:443/team/repo.git") == greenlight._forge_key("https://bitbucket.org/team/repo") == "bitbucket.org/team/repo"
assert greenlight._forge_key("../app.git") == greenlight._forge_key("sibling/app.git") == "" and greenlight._forge_key("git" + _at + "srv:/git/App.git") != greenlight._forge_key("git" + _at + "srv:/git/app.git")
assert greenlight._forge_key("ssh://git" + _at + "git.example.com:2222/acme/app.git") == "git.example.com:2222/acme/app"
assert {greenlight._forge_key(r) for r in ("git" + _at + "h:2222/x://y", "git" + _at + "h:x://y", "y:x://h.example:3000/a")} == {""}  # git refuses them
assert greenlight._forge_key("/srv/repos/app") == ""
assert greenlight._forge_key("git" + _at + "gitlab.com:acme/ops/app.git") == "gitlab.com/acme/ops/app" == greenlight._forge_key("ssh://git" + _at + "ALTSSH.GitLab.com:443/acme/ops/app.git")
# #462: a forge's path case, a leading slash in its scp path, its port, an upper-case scheme and a helper:: prefix don't count
assert {greenlight._forge_key(r) for r in ("https://GitHub.com/Acme/App", "git" + _at + "github.com:/acme/app.git", "HTTPS://github.com/acme/app",
        "persistent-https::https://github.com/acme/app", "https://github.com:8443/acme/app", "Git+SSH://git" + _at + "github.com/acme/app")} == {"github.com/acme/app"}
assert greenlight._forge_key("git" + _at + "srv:/git/app.git") == greenlight._forge_key("ssh://git" + _at + "srv/git/app") == "srv/git/app"  # both absolute
assert greenlight._forge_key("HTTPS://git.example.com/Acme/App") == "git.example.com/Acme/App"  # a self-hosted path keeps its case
# a home-relative path (scp's host:repo, ssh's /~/repo) is keyed by user@host: two users' repos on one server never share one
assert greenlight._forge_key("alice" + _at + "srv:app") == greenlight._forge_key("ssh://alice" + _at + "srv/~/app.git") == greenlight._forge_key("alice" + _at + "srv:~/app") == "alice@srv/app"
assert [greenlight._forge_key(r) for r in ("alice" + _at + "srv:app", "bob" + _at + "srv:app", "srv:app", "srv:/app")] == [
    "alice@srv/app", "bob@srv/app", "@srv/app", "srv/app"]
assert greenlight._forge_key("git" + _at + "gitlab.example.com:team/app") != greenlight._forge_key("https://gitlab.example.com/team/app")  # only stops a follow
# ~ is a home only over ssh (git's rule): https's and git://'s ~/ is a literal path, never the scp repo's
assert {greenlight._forge_key(r) for r in ("https://alice" + _at + "srv/~/app", "https://srv/~/app", "git://srv/~/app")} == {"srv/~/app"}
assert greenlight._forge_key("srv:/~/app") == greenlight._forge_key("Git+SSH://srv/~/app") == "@srv/app"  # git strips scp's / before ~
assert greenlight._forge_key("ssh://alice" + _at + "srv:2222/~/app") == "alice@srv:2222/app"
# ~bob over ssh is bob's home, whoever logs in (no login starts with ~): never https's or git://'s ~bob userdir, nor bob's own login
assert {greenlight._forge_key(r) for r in ("srv:~bob/app", "alice" + _at + "srv:/~bob/app", "ssh://srv/~bob/app")} == {"~bob@srv/app"}
assert len({greenlight._forge_key(r) for r in ("srv:~bob/app", "https://srv/~bob/app", "bob" + _at + "srv:app")}) == 3
assert greenlight._forge_key("ssh://~bob" + _at + "srv/~/app") == greenlight._forge_key("~bob" + _at + "srv:app") == ""  # no such login
assert {greenlight._forge_key(r) for r in ("file:///srv/app", "https://srv", "ssh://" + _at + "srv/~/app")} == {""}  # no host or path, or an empty user
# an IPv6 literal is one host: no hextet is a port, and a real port stays
assert greenlight._forge_key("ssh://git" + _at + "[2001:db8::1]/team/app") == "[2001:db8::1]/team/app" == greenlight._forge_key("git" + _at + "[2001:db8::1]:/team/app")
assert greenlight._forge_key("ssh://git" + _at + "[2001:db8::1]:2222/team/app") == "[2001:db8::1]:2222/team/app"
assert greenlight._forge_key("[git" + _at + "srv:22]:team/app") == ""  # git's [user@host:port]:path form: no key (its checkout is the id)
_own.unlink()
cw = {"project": "acme/custom", "goal": "", "branch": "b"}
assert greenlight.evaluate(cw, mr(labels=[]), None)["step"] == "qa"
e = greenlight.evaluate(cw, mr(labels=["qa-ok"]), None)
assert (e["step"], e["owner"], e["cmd"][-3:]) == ("security", "me", ["acme/custom", "1", "security"]), e
with mock.patch.object(sys, "argv", ["greenlight.py"] + e["cmd"][2:]):
    greenlight.main()
assert greenlight.evaluate(cw, mr(labels=["qa-ok"]), None)["step"] == "merge"
for bad in [{"stages": [{"key": "a b"}]}, {"stages": [{"key": "x"}, {"key": "x"}]}, {"stages": [{"key": "x", "done": "label=`"}]}]:
    try:
        greenlight.lifecycle_md("r", bad); raise AssertionError(bad)
    except ValueError:
        pass
# steps after `merge` run once the MR has merged (your own ones only); a built-in there is refused by the writer
(greenlight.STATE / "lifecycles/post.md").write_text(greenlight.lifecycle_md("post", {**doc, "stages": doc["stages"] + [
    {"key": "deploy", "req": "Deployed.", "done": "signoff", "run": "make  deploy"}]}))
assert greenlight.lifecycle_doc("acme/post")["stages"][-1] == {"key": "deploy", "req": "Deployed.", "done": "signoff", "run": "make deploy"}
pw = {"project": "acme/post", "goal": "", "branch": "b"}
assert greenlight.split_merge(["a", "merge", "deploy"]) == (["a", "merge"], ["deploy"]) and greenlight.post_merge("acme/post") == ["deploy"]
assert greenlight.evaluate(pw, mr(labels=["qa-ok"]), None)["step"] == "security"  # open: deploy isn't checked yet
e = greenlight.evaluate(pw, mr(state="merged"), None)
assert (e["step"], e["owner"], e["cmd"][-1]) == ("deploy", "me", "deploy"), e
with mock.patch.object(sys, "argv", ["greenlight.py"] + e["cmd"][2:]):
    greenlight.main()
assert greenlight.evaluate(pw, mr(state="merged"), None)["step"] == "done"
assert greenlight.evaluate(pw, mr(state="closed"), None)["step"] == "done"  # closed unmerged: nothing to deploy
try:
    greenlight.lifecycle_md("r", {"stages": [{"key": "merge"}, {"key": "ci_green"}]}); raise AssertionError("built-in after merge")
except ValueError:
    pass
# --- per-repo customization: qualified org__repo lookup, per-repo options, custom Done/Owner/Phase, pre-PR signoff
(greenlight.STATE / "lifecycles/org-a__api.md").write_text(greenlight.lifecycle_md("org-a/api", {
    "options": {"merge_method": "squash", "review_bot": "bot-a", "human_approval": "false", "auto_rebase": ""},
    "stages": [
        {"key": "rfc", "req": "RFC approved.", "done": "signoff", "phase": "define"},
        {"key": "mr_open", "req": "PR open."},
        {"key": "review_bot", "req": "Bot assigned."},
        {"key": "e2e", "req": "E2E green.", "done": "check=e2e-suite", "phase": "verify"},
        {"key": "qa", "req": "QA verified.", "done": "label=qa-ok", "owner": "reviewers", "phase": "review"},
        {"key": "threads", "req": "Threads resolved."},
        {"key": "merge", "req": "Merge."},
    ],
}))
(greenlight.STATE / "lifecycles/org-b__api.md").write_text(greenlight.lifecycle_md("org-b/api", {
    "options": {"merge_method": "rebase", "review_bot": "none"},
    "stages": [{"key": "mr_open", "req": ""}, {"key": "review_bot", "req": ""}, {"key": "merge", "req": ""}],
}))
assert greenlight.lifecycle_file("org-a/api").name == "org-a__api.md"
assert greenlight.lifecycle_file("org-b/api").name == "org-b__api.md"
doc_a = greenlight.lifecycle_doc("org-a/api")
assert doc_a["stages"][0]["phase"] == "define" and doc_a["stages"][3]["done"] == "check=e2e-suite" and doc_a["stages"][4]["owner"] == "reviewers"
assert greenlight.repo_bot("org-a/api") == "bot-a" and greenlight.repo_bot("org-b/api") is None
assert greenlight.repo_merge_method("org-a/api") == "squash" and greenlight.repo_merge_method("org-b/api") == "rebase"
wa = {"project": "org-a/api", "forge": "github", "goal": "Add rate limiter", "branch": "feat-rl"}
# pre-PR custom signoff stage runs before mr_open (keyed per branch)
pre = greenlight.evaluate(wa, None, None)
assert (pre["step"], pre["owner"], pre["phase"], pre["cmd"][-3:]) == ("rfc", "me", "define", ["org-a/api", "@feat-rl", "rfc"]), pre
with mock.patch.object(sys, "argv", ["greenlight.py"] + pre["cmd"][2:]):
    greenlight.main()
assert greenlight.evaluate(wa, None, None)["step"] == "freeform"
# per-repo review_bot, check= stage, custom owner/phase, auto_rebase, merge_method, human_approval=false
assert greenlight.evaluate(wa, mr(assignees=[], reviewers=[]), None)["cmd"][-1] == "bot-a"
assert greenlight.evaluate(wa, mr(assignees=[U("bot-a")], reviewers=[U("bot-a")], _checks=[{"name": "e2e-suite", "status": "running"}]), None)["owner"] == "ci"
assert greenlight.evaluate(wa, mr(assignees=[U("bot-a")], reviewers=[U("bot-a")], _checks=[{"name": "e2e-suite", "status": "failed"}]), None)["step"] == "e2e"
qa_e = greenlight.evaluate(wa, mr(assignees=[U("bot-a")], reviewers=[U("bot-a")], _checks=[{"name": "e2e-suite", "status": "success"}], labels=[]), None)
assert (qa_e["step"], qa_e["owner"], qa_e["phase"]) == ("qa", "reviewers", "review"), qa_e
assert greenlight.evaluate(wa, mr(assignees=[U("bot-a")], reviewers=[U("bot-a")], _checks=[{"name": "e2e-suite", "status": "success"}], labels=["qa-ok"], detailed_merge_status="need_rebase"), None)["owner"] == "agent"
with mock.patch.object(audit, "merge_verdict", return_value={"ok": True, "failed": [], "target_oid": "base1"}):
    ma = greenlight.evaluate(wa, mr(assignees=[U("bot-a")], reviewers=[U("bot-a")], _checks=[{"name": "e2e-suite", "status": "success"}], labels=["qa-ok"], _approved_by=[]), None)
    assert ma["owner"] == "greenlight" and ma["cmd"][-1] == "--squash", ma
wb = {"project": "org-b/api", "forge": "github", "goal": "", "branch": "b"}
with mock.patch.object(audit, "merge_verdict", return_value={"ok": True, "failed": [], "target_oid": "base1"}):
    mb = greenlight.evaluate(wb, mr(assignees=[], reviewers=[], _approved_by=["alice"]), None)
    assert mb["owner"] == "greenlight" and mb["cmd"][-1] == "--rebase", mb
for bad_meta in [
    {"stages": [{"key": "x", "owner": "bogus"}]}, {"stages": [{"key": "x", "phase": "bogus"}]}, {"stages": [{"key": "x", "done": "bogus"}]},
    {"stages": [{"key": "x", "done": "label="}]}, {"stages": [{"key": "x", "done": "check="}]},
    {"stages": [{"key": "x", "done": "label=a"}, {"key": "mr_open"}]}, {"stages": [{"key": "merge"}, {"key": "e2e", "done": "check=e2e"}]},
    {"stages": [{"key": "merge"}], "options": {"review_bot": "bot` `automerge"}},
    {"stages": [{"key": "merge"}], "options": {"milestone": "Release-\n1. `pwn` — x"}},
    {"stages": [{"key": "merge"}], "options": {"bad key": "x"}},
]:
    try:
        greenlight.lifecycle_md("r", bad_meta); raise AssertionError(bad_meta)
    except ValueError:
        pass
# GitLab mr_details populates _checks when the repo has a `Done: check=...` stage
with mock.patch.object(greenlight, "gl", side_effect=[
    {"iid": 9, "state": "opened", "head_pipeline": {"id": 77, "status": "success"}, "detailed_merge_status": "mergeable"},
    {"approved_by": [], "approvals_required": 0, "approvals_left": 0, "user_can_approve": True},
]), mock.patch.object(greenlight, "gl_all", side_effect=lambda path, *a, **kw:  # keyed: discussions and jobs are fetched in parallel
        [{"name": "e2e-suite", "stage": "test", "status": "success"}] if "/jobs" in path else []):
    gl_mr = greenlight.mr_details("org-a/api", 9, "gitlab")
    assert gl_mr["_checks"] == [{"name": "e2e-suite", "stage": "test", "status": "success"}], gl_mr["_checks"]
# my newest diff note gives the review prompt both the head I last reviewed and its merge-base with the target
note = lambda at, head, base: {"author": {"username": greenlight.ME}, "created_at": at, "position": {"head_sha": head, "base_sha": base}}
with mock.patch.object(greenlight, "gl", side_effect=[{"iid": 9, "state": "opened"}, {"approved_by": []}]), \
        mock.patch.object(greenlight, "gl_all", return_value=[{"notes": [note("2026-01-02", "h2", "b2"), note("2026-01-01", "h1", "b1")]}]):
    gl_mr = greenlight.mr_details("org-a/api", 9, "gitlab")
    assert (gl_mr["_reviewed_sha"], gl_mr["_reviewed_base"]) == ("h2", "b2"), gl_mr
# pre-MR signoff carries over even when local branch differs from remote source_branch, and handles empty branch cleanly
assert greenlight.evaluate(wa, mr(source_branch="remote-rl", assignees=[], reviewers=[]), None)["step"] == "review_bot"
empty_br = {"project": "org-a/api", "forge": "github", "goal": "No branch", "name": "nb", "branch": ""}
pre_nb = greenlight.evaluate(empty_br, None, None)
assert pre_nb["step"] == "rfc" and pre_nb["cmd"][-2] == "@nb"
with mock.patch.object(sys, "argv", ["greenlight.py"] + pre_nb["cmd"][2:]):
    greenlight.main()
assert greenlight.evaluate(empty_br, None, None)["step"] == "freeform"
# per-repo review_bot in threads: bot-a spoke last -> an agent answers it, not the reviewers
th_e = greenlight.evaluate(wa, mr(assignees=[U("bot-a")], reviewers=[U("bot-a")], _checks=[{"name": "e2e-suite", "status": "success"}],
                                  labels=["qa-ok"], _discussions=[thread("alice", "bot-a")]), None)
assert (th_e["step"], th_e["owner"]) == ("threads", "agent"), th_e
(greenlight.STATE / "lifecycles/strict.md").write_text(greenlight.lifecycle_md("strict", {
    "options": {"human_approval": "true"}, "stages": [{"key": "mr_open"}, {"key": "merge"}]}))
old_cfg = greenlight.CONFIG
greenlight.CONFIG = {**old_cfg, "require_human_approval": False}
assert greenlight.evaluate({"project": "acme/strict", "goal": "", "branch": "b"}, mr(_approved_by=[]), None)["owner"] == "reviewers"
greenlight.CONFIG = old_cfg
print("custom stages ok")

# --- the built-in verify step: SHA-pinned receipts, a 3-round builder <-> verifier loop, escalation, an evidence page
(greenlight.STATE / "lifecycles/verified.md").write_text("# verified\n\n1. `ci_green` — ci\n2. `verified` — verified\n3. `ready` — ready\n4. `merge` — merge\n")
assert [s["done"] for s in greenlight.lifecycle_doc("acme/verified")["stages"]] == ["", "", "", ""]  # built in: no Done
vw = {"project": "acme/verified", "goal": "ship it", "branch": "feat"}
ev_v = lambda sha, **kw: greenlight.evaluate(vw, mr(sha=sha, draft=True, **kw), None)
e = ev_v("aaaaaa1")  # no receipt yet: a fresh verifier
assert (e["step"], e["owner"]) == ("verified", "agent") and "fresh verifier" in e["action"], e
with mock.patch.object(sys, "argv", ["greenlight.py", "verify", "acme/verified", "1", "fail", "--sha", "aaaaaa1",
                                     "--summary", "cancel kept state", "--defect", "Cancel leaves dialog dirty", "--unproven", "Safari"]):
    greenlight.main()
st1 = greenlight.verify_status("acme/verified", 1, "aaaaaa1")
assert st1["phase"] == "fix" and st1["round"] == 1 and not st1["stale"] and os.path.exists(st1["evidence"]), st1
ev_html = greenlight.Path(st1["evidence"]).read_text()
assert "FAIL" in ev_html and "Cancel leaves dialog dirty" in ev_html and "Safari" in ev_html
greenlight.verify_record("acme/verified", 1, "fail", sha="aaaaaa1", summary="cancel kept state")  # recorded again on the same commit: still round 1
assert greenlight.verify_status("acme/verified", 1, "aaaaaa1")["round"] == 1
e = ev_v("aaaaaa1")  # round 1 failed on aaaaaa1: the builder fixes it
assert (e["step"], e["owner"]) == ("verified", "agent") and "Fix verification defects (round 1/3): cancel kept state" in e["action"], e
e = ev_v("aaaaaa2")  # the fix landed: a fresh verifier, round 2
assert (e["step"], e["owner"]) == ("verified", "agent") and "Re-verify after fixes (round 2/3)" in e["action"], e
greenlight.verify_record("acme/verified", 1, "fail", sha="aaaaaa2", summary="still broken")
assert ev_v("aaaaaa3")["action"].startswith("Re-verify after fixes (round 3/3)")
greenlight.verify_record("acme/verified", 1, "fail", sha="aaaaaa3", summary="third strike")
e = ev_v("aaaaaa3")  # the third failure: the user's
assert (e["step"], e["owner"]) == ("verified", "me") and "failed 3/3 rounds" in e["action"], e
assert ev_v("aaaaaa4")["owner"] == "me"  # a push after the third strike still waits on the user
greenlight.verify_record("acme/verified", 1, "pass", sha="aaaaaa4", summary="all flows green", **GRADED)
assert greenlight.verifications()["acme/verified#1"]["round"] == 0  # a pass starts the count over
assert ev_v("aaaaaa4")["step"] == "ready"
e = ev_v("aaaaaa5")  # a new commit invalidates the pass
assert (e["step"], e["owner"]) == ("verified", "agent") and "new commits since verified aaaaaa4" in e["action"], e
greenlight.verify_record("acme/verified", 1, "uncertain", sha="aaaaaa5", summary="needs prod key")
e = ev_v("aaaaaa5")
assert (e["step"], e["owner"]) == ("verified", "me") and "verifier uncertain: needs prod key" in e["action"], e
assert ev_v("aaaaaa6")["owner"] == "agent"  # uncertain, then a new commit: try again
assert greenlight.verify_status("acme/verified", 1, "aaaaaa5")["phase"] == "escalated"  # sanity: same record
greenlight.verify_record("acme/verified", 7, "pass", sha="abc1234", **GRADED)  # recorded with a short sha: the head it names isn't "new commits"
assert greenlight.verify_status("acme/verified", 7, "abc1234deadbeef")["phase"] == "pass" and greenlight.verify_status("acme/verified", 7, "fff0000")["stale"]
greenlight.verify_record("acme/verified", 1, "reset")
assert greenlight.verify_status("acme/verified", 1, "aaaaaa5") is None and ev_v("aaaaaa5")["action"].endswith("(fresh verifier)")
assert greenlight.verify_record("acme/verified", 2, "pass", sha="s", evidence="https://ci/run/7", **GRADED)["evidence"] == "https://ci/run/7"
try:
    greenlight.verify_record("acme/verified", 1, "maybe")
    raise AssertionError("bad verdict accepted")
except ValueError:
    pass
for bad in (["acme/verified", "1", "pass"], ["acme/verified", "1", "pass", "--sha", "abcdef1"], ["acme/verified", "1", "pass", "--sha", "abcdef1", "--score", "goal_fit=5"], ["acme/verified", "1", "pass", "--sha", "HEAD"], ["acme/verified", "1", "maybe", "--sha", "x"], ["acme/verified", "1", "pass", "--sha", "x", "--nope", "y"]):
    try:
        with mock.patch("sys.stderr"):
            greenlight.verify_cli(bad)  # no --sha, a bad verdict, an unknown flag: usage, nothing recorded
        raise AssertionError(bad)
    except SystemExit as x:
        assert x.code == 2, bad
assert "acme/verified#1" not in greenlight.verifications()
vf = greenlight.STATE / "verify.json"
for torn in ("{oops", "[]"):
    vf.write_text(torn)
    assert greenlight.verifications() == {} and greenlight.verify_status("acme/verified", 1, "x") is None  # a torn file reads as none
    try:
        greenlight.verify_record("acme/verified", 9, "pass", sha="s")
        raise AssertionError("wrote over a file it couldn't read")
    except ValueError:
        assert vf.read_text() == torn  # the other MRs' receipts, if any, are still there to recover
vf.unlink()
rec = greenlight.verify_record("acme/verified", 1, "pass", sha="aaaaaa4", summary="ok", **GRADED)  # report() names the verdict and links its evidence
rep = greenlight.report({"ts": 1, "skipped": 0, "gone": [], "rows": [
    {"name": "w", "project": "acme/verified", "branch": "feat", "goal": "ship", "agent": {"state": "idle", "idle_h": 1},
     "mr": {"iid": 1, "ref": "!1", "web_url": "https://x/1", "role": "author", "verify": greenlight.verify_status("acme/verified", 1, "aaaaaa4")},
     "next": {"step": "ready", "owner": "greenlight", "action": "ready"}}]})
assert f'file://{rec["evidence"]}' in rep and "verify: pass" in rep
greenlight.verify_record("acme/verified", 1, "pass", sha="aaaaaa4", evidence="javascript://x%0aalert(1)", **GRADED)
rep = greenlight.report({"ts": 1, "skipped": 0, "gone": [], "rows": [
    {"name": "w", "project": "acme/verified", "branch": "feat", "goal": "ship", "agent": {"state": "idle", "idle_h": 1},
     "mr": {"iid": 1, "ref": "!1", "web_url": "https://x/1", "role": "author", "verify": greenlight.verify_status("acme/verified", 1, "aaaaaa4")},
     "next": {"step": "ready", "owner": "greenlight", "action": "ready"}}]})
assert 'href="javascript' not in rep and "evidence javascript://x%0aalert(1)" in rep  # named, never a link
# `verify` is still a name for your own step: a post-merge sign-off called verify keeps the merged workspace until you sign it off
(greenlight.STATE / "lifecycles/ownverify.md").write_text("# ownverify\n\n1. `ci_green` — ci\n2. `merge` — merge\n3. `verify` — QA on staging. Done: `signoff`\n")
e = greenlight.evaluate({"project": "acme/ownverify", "goal": "", "branch": "b"}, mr(state="merged"), None)
assert (e["step"], e["owner"]) == ("verify", "me") and "signoff" in e["cmd"], e
assert "## Rules" not in greenlight.lifecycle_md("ownverify", greenlight.lifecycle_doc("acme/ownverify"))  # and it still saves
# the old partition's loose headings still parse: "## Rules (all agents)", "## Rules:", CRLF; a section given twice keeps both
(greenlight.STATE / "lifecycles/loose.md").write_text("# loose\r\n\r\n1. `merge` — merge\r\n\r\n## Rules (all agents)\r\n\r\nBe kind.\r\n\r\n## Checklist:\r\n- `a`: b\r\n\r\n## Rules\r\nNo force-push.\r\n")
lo = greenlight.lifecycle_doc("acme/loose")
assert [s["key"] for s in lo["stages"]] == ["merge"] and "Be kind." in lo["rules"] and "No force-push." in lo["rules"] and lo["checklist"] == "- `a`: b", lo
# a pass survives a rebase that left the PR's own lines alone (real git: main moves under it), once the new head's CI is green
_cr = tempfile.mkdtemp()
def _g(*a):
    return subprocess.run(["git", "-C", _cr, "-c", "user.name=t", "-c", "user.email=t@example.com", *a],
                          capture_output=True, text=True, check=True).stdout.strip()
def _commit(f, text, msg):
    with open(os.path.join(_cr, f), "w") as h:
        h.write(text)
    _g("add", f)
    _g("commit", "-qm", msg)
    return _g("rev-parse", "HEAD")
_g("init", "-qb", "main")
_commit("a.txt", "one\ntwo\nthree\n", "base")
_commit("b.txt", "keep\n", "base b")
_g("switch", "-qc", "feat")
_old = _commit("a.txt", "one\ntwo\nthree\nfour\n", "feat")
_g("switch", "-q", "main")
_commit("b.txt", "keep\nmain moved\n", "main moves")
_g("update-ref", "refs/remotes/origin/main", "main")
_g("switch", "-q", "feat")
_g("rebase", "-q", "main")
_new = _g("rev-parse", "HEAD")
_cws = {"project": "octo/carry", "path": _cr}
_cmr = lambda sha, ci="success": {"iid": 7, "sha": sha, "target_branch": "main", "head_pipeline": {"status": ci, "web_url": "u"}}
import lifestage
lifestage.scenarios_save(_cr, ["it counts to four"])
greenlight.verify_record("octo/carry", 7, "pass", sha=_old, summary="tried it", workspace=_cr,
                         scenarios=[{"name": "it counts to four", "ok": True, "sha": _old, "note": "counted"}], **GRADED)
assert greenlight._check_verify("octo/carry", _cmr(_old), _cws) is None
_w = greenlight._check_verify("octo/carry", _cmr(_new, "running"), _cws)
assert _w[0] == "ci" and "carries the verified pass" in _w[1], _w  # CI still running on the new head: wait for it, no verifier
assert greenlight.verifications()["octo/carry#7"]["sha"] == _old
assert greenlight._check_verify("octo/carry", _cmr(_new), _cws) is None  # green: the pass moved, its scenarios still count
_cv = greenlight.verifications()["octo/carry#7"]
assert _cv["sha"] == _new and _cv["carried"]["from"] == _old and _cv["verdict"] == "pass", _cv
assert _cv["checked"][0][0] == _old  # the verifier sent to _old passed: ws_state.moved_on still credits it after the carry
import ws_state
assert ws_state.moved_on({"sig": f"verified@{_old}", "ts": 1}, {"mr": {"sha": "f" * 40, "verify": _cv}})
assert greenlight._carry_verify("octo/carry", _cmr(_new), _cws) is None  # already at the head: nothing to carry
_cv2 = dict(_cv, sha=_old)  # a second scan that read _old before the first one's write: the carry it lost still counts
with mock.patch.object(greenlight, "verifications", side_effect=[{"octo/carry#7": _cv2}, greenlight.verifications()]):
    assert greenlight._carry_verify("octo/carry", _cmr(_new), _cws) == "moved"
_life = lifestage.place({"mr": {"ref": "!7"}, "next": {"step": "verified", "owner": "ci", "action": "waiting on CI"}})
assert _life["pile"] == "waiting" and _life["blocker"] == "ci", _life  # waiting on CI to carry the pass is not the user's to start
lifestage.scenarios_save(_cr, ["it counts to four", "it counts to five"])  # a pin added since: a verifier proves it
assert greenlight._check_verify("octo/carry", _cmr(_new), _cws)[1].startswith("Verify required scenarios")
lifestage.scenarios_save(_cr, ["it counts to four"])
# a line whose own text starts like a file header ("++ x" added, "-- x" removed) still counts
_d1 = _commit("c.txt", "++ one\n", "c1")
_d2 = _commit("c.txt", "++ two\n", "c2")
assert greenlight._change_lines(_cr, _d1, "origin/main") != greenlight._change_lines(_cr, _d2, "origin/main")
assert not greenlight._same_change(_cr, "--output=x", _d2, "origin/main")  # never a git option
_g("reset", "-q", "--hard", _new)
# no CI, or a run that ended any way but green, vouches for nothing: verify again rather than wait for a run that won't come
for _st in (None, "skipped", "manual", "failed"):
    greenlight.verify_record("octo/carry", 8, "pass", sha=_old, summary="tried it", workspace=_cr,
                             scenarios=[{"name": "it counts to four", "ok": True, "sha": _old, "note": "counted"}], **GRADED)
    _v8 = greenlight._check_verify("octo/carry", dict(_cmr(_new), iid=8, head_pipeline=_st and {"status": _st}), _cws)
    assert _v8[0] == "agent" and "Re-verify" in _v8[1], (_st, _v8)
    assert greenlight.verifications()["octo/carry#8"]["sha"] == _old, _st
_g("reset", "-q", "--hard", _new)
# a reordered line, or one moved into another function, is a new change; and with no rebase only the same tree carries
_g("switch", "-q", "-c", "shape", "main")
_commit("f.py", "def f():\n    pass\n\n\ndef g():\n    pass\n", "funcs")
_g("update-ref", "refs/remotes/origin/main", "shape")
_s1 = _commit("f.py", "def f():\n    pass\n    lock()\n    work()\n\n\ndef g():\n    pass\n", "s1")
_g("reset", "-q", "--hard", "HEAD~1")
_s2 = _commit("f.py", "def f():\n    pass\n    work()\n    lock()\n\n\ndef g():\n    pass\n", "s2")
assert not greenlight._same_change(_cr, _s1, _s2, "origin/main")  # same lines, reordered
_g("reset", "-q", "--hard", "HEAD~1")
_s3 = _commit("f.py", "def f():\n    pass\n\n\ndef g():\n    pass\n    lock()\n    work()\n", "s3")
assert not greenlight._same_change(_cr, _s1, _s3, "origin/main")  # same lines, another function
_g("reset", "-q", "--hard", "HEAD~1")
_g("commit", "-q", "--allow-empty", "-m", "nothing")
_s4 = _commit("f.py", "def f():\n    pass\n    lock()\n    work()\n\n\ndef g():\n    pass\n", "s1 again")
assert greenlight._same_change(_cr, _s1, _s4, "origin/main")  # same base, same tree: carries
_g("switch", "-q", "feat")
# a submodule summary or a textconv driver from the user's git config never hides part of the change
_g("config", "diff.submodule", "log")
_g("config", "diff.hide.textconv", "true")
with open(os.path.join(_cr, ".git/info/attributes"), "w") as h:
    h.write("*.bin diff=hide\n")
_t1 = _commit("t.bin", "\0one", "bin one")
_g("reset", "-q", "--hard", "HEAD~1")
_t2 = _commit("t.bin", "\0two", "bin two")
assert greenlight._change_lines(_cr, _t1, "origin/main") is None and not greenlight._same_change(_cr, _t1, _t2, "origin/main")
_g("config", "--unset", "diff.submodule")
_g("reset", "-q", "--hard", _new)
# a conflict resolution that changed the PR's own lines is a new change: verified again
_g("switch", "-q", "main")
_commit("a.txt", "one\nTWO\nthree\n", "main edits the same spot")
_g("update-ref", "refs/remotes/origin/main", "main")
_g("switch", "-q", "feat")
_g("reset", "-q", "--hard", "main")
_resolved = _commit("a.txt", "one\nTWO\nthree\nfour, resolved\n", "feat, resolved")
_v = greenlight._check_verify("octo/carry", _cmr(_resolved), _cws)
assert _v[0] == "agent" and "Re-verify" in _v[1], _v
assert greenlight.verifications()["octo/carry#7"]["sha"] == _new  # untouched: the next verify records its own
assert not greenlight._same_change(_cr, "0" * 40, _new, "origin/main")  # a commit this checkout doesn't have never carries
print("verify ok")


# Read-only requests get answered, not a workspace (the gpt-live-24h-cost bug; tests/test_chat.py runs it end to end)
asks = ["How much has GPT-Live cost us in the last 24 hours?", "what's !101's status", "Is !42 merged?",
        "Check the 24h GPT-Live spend", "why is CI red on #12?", "what's running", "look up our OpenAI bill",
        "Does !42 have conflicts?", "What's the status of fix-001?", "Can you check the 24h spend?",
        "Could you tell me why CI is red?", "Please check the 24h GPT-Live spend", "What did gpt-live-24h-cost find?",
        "Can you check if the token expired?", "Why is it so slow?", "Is it also failing on main?", "Is CI ok?",
        "Could you check the 24h spend, please?", "What are the cost and latency of GPT-Live?", "Compare GPT-Live and Realtime costs", "List my open MRs", "How much did GPT-Live cost?" + greenlight.ASKED + "Last 24h:\n- **Realtime sessions**: $9\n- **Agent runs**: $3\n- **Test calls**: $0.40\n\nWhich account?" + greenlight.ANSWER + "prod", "How much did GPT-Live cost?" + greenlight.ASKED + "Here's the split:\n- Agent runs: $3\n- Deploy: 4 min\nAnything else?" + greenlight.ANSWER + "no",
        "How much did GPT-Live cost?" + greenlight.ASKED + "Breakdown:\n- Test runs cost $3\n- Review bot cost $2\nWhich account?" + greenlight.ANSWER + "last week", "How much did GPT-Live cost?" + greenlight.ASKED + "Breakdown:\n- Agent runs $3\n- Workspace hosting $2\nWant the daily split?" + greenlight.ANSWER + "last week",
        "How much did GPT-Live cost?" + greenlight.ASKED + "Costs by item:\n- Build minutes $4\n- Release jobs $1\nWhich week?" + greenlight.ANSWER + "last week", "How much did GPT-Live cost?" + greenlight.ASKED + "Would you like me to check staging too?" + greenlight.ANSWER + "yes", "How much did GPT-Live cost?" + greenlight.ASKED + "Should I look at fix-001 or fix-002?" + greenlight.ANSWER + "the first", "How much did GPT-Live cost?" + greenlight.ASKED + "Last 24h by line item:\n- Realtime sessions: $9\n- Agent runs: $3\n- Test calls: $0.40\n\nWhich account do you mean?" + greenlight.ANSWER + "prod",
        "How much did GPT-Live cost?" + greenlight.ASKED + "It cost $12. The spike started after Tuesday's deploy.\n\nWhich account?\n`Options: prod | staging`" + greenlight.ANSWER + "prod",
        "How much did GPT-Live cost?" + greenlight.ASKED + "I can see $12 in prod since the deploy.\n\nDo you also want staging?" + greenlight.ANSWER + "prod",
        "Check the 24h spend and tell me why it spiked", "What did fix-001 and fix-002 find?", "What is !42 and !43 status?", "How much did GPT-Live cost?" + greenlight.ASKED + "Should I look at prod or staging?" + greenlight.ANSWER + "prod", "What docs cover the API?",
        "How much has GPT-Live cost us in the last 24 hours?" + greenlight.ASKED + "Do you mean prod or staging?" + greenlight.ANSWER + "prod",
        "How much did GPT-Live cost?" + greenlight.ASKED + "Which account should I use?\n`Options: prod | staging`" + greenlight.ANSWER + "prod",
        "How much did GPT-Live cost?" + greenlight.ASKED + "Prod or staging?" + greenlight.ANSWER + "prod" + greenlight.ASKED + "Which window?" + greenlight.ANSWER + "the last 24h"]
# wrongly refusing a change is the worse mistake: requests, answers and anything unclear may create
changes = ["Add a 24h cost meter", "fix the failing CI on #12", "Can you rebase !42?", "Merge !42", "do it", "go ahead",
           "check the spend and then update the dashboard", "/greenlight (automation run: nobody is watching, don't ask questions)",
           '(Replying to your question: "Workspace for !55 is gone; recreate?")\nyes', "yes", "",
           '(Replying to your question: "Two options:\n- recreate it ("fresh")\n- or keep it?")\nyes',
           '(Replying to your notification: "Automation x failed")\nlook into it and fix it', "Create a workspace to check the bill",
           "Can you take over !88?", "Could you get !42 green?", "Can we get this merged?", "Can you finish !42?",
           "Can you address the review comments on !42?", "Could you respond to the review?", "Can you port auto.py to Swift?",
           "Should we wire the cost API into dash.py?", "Can you file an issue for it?", "Do the same for !43",
           "Show the 24h cost on the dashboard", "Show me the 24h cost on the dashboard", "Why is CI red on #12? Get an agent on it.", "Can you review !42?",
           "Look into the keychain prompts and sort it out", "yes please, how long will it take?",
           "Check for flaky tests and get them fixed", "Check the security tracker and triage new issues",
           "Can you grant a teammate access to the dashboard?", "Why did CI fail on !42? Re-run it.", "Is !42 merged? If so auto-merge !43", "What is the 24h cost? e-mail it to me", "Have codex look at !42", "Check off the completed lifecycle step for !42", "Please list our app on Product Hunt", "Who's on call? Page them.", "Is the token expired? Roll it.",
           "Check whether the cert expired and renew it", "Has anyone started on the cost meter? Spin one up otherwise",
           "What about adding a cost meter to the dashboard?", "Is !42 on main? cherry-pick it onto release-1.2",
           "How much did GPT-Live cost?" + greenlight.ANSWER + "sure", "How much did GPT-Live cost?" + greenlight.ASKED + "Want me to add a cost meter to the dashboard?" + greenlight.ANSWER + "the dashboard",
           "How much did GPT-Live cost?" + greenlight.ASKED + "Anything else?" + greenlight.ANSWER + "put a cost meter on the dashboard",
           "Check in the hotfix to main", "Check the invoice and refund the customer", "Check the invoice and refund Alice", "Check the invoice and refund $10", "Can you check !42 and sign off?", "How much did GPT-Live cost?" + greenlight.ASKED + "Which?\n1. Add a meter $2/mo\n2. Skip" + greenlight.ANSWER + "1", "How much did GPT-Live cost?" + greenlight.ASKED + "Which?\n1. Add it: $2/mo\n2. Skip" + greenlight.ANSWER + "1", "How much did GPT-Live cost?" + greenlight.ASKED + "Which?\n1. **Fix it**: recommended\n2. Skip" + greenlight.ANSWER + "1", "How much did GPT-Live cost?" + greenlight.ASKED + "Which?\n1. **Add a meter**: $2/mo\n2. Skip" + greenlight.ANSWER + "1", "How much did GPT-Live cost?" + greenlight.ASKED + "Should I:\n1. Add a cost meter: $2/mo\n2. File an issue: free\nWhich?" + greenlight.ANSWER + "1",
           "How much did GPT-Live cost?" + greenlight.ASKED + "Should I:\n- add a meter: cheap\n- skip it\nWhich one?" + greenlight.ANSWER + "the first",
           "How much did GPT-Live cost?" + greenlight.ASKED + "Options:\n1. Add a cost meter (recommended): cheap\n2. Skip\nWhich?" + greenlight.ANSWER + "1",
           "How much did GPT-Live cost?" + greenlight.ASKED + "It was $12.\n\n1. **Add a cost meter** to the dashboard\n2. **File an issue**\n\nWhich would you like?" + greenlight.ANSWER + "1", "How much did GPT-Live cost?" + greenlight.ASKED + "Which would you like?\n1. Add a cost meter: dashboard\n2. Skip" + greenlight.ANSWER + "1", "How much did GPT-Live cost?" + greenlight.ASKED + "Should I edit greenlight.py?" + greenlight.ANSWER + "the config", "How much did GPT-Live cost?" + greenlight.ASKED + "Next steps:\n- add a meter\n- file an issue\nWhich?" + greenlight.ANSWER + "the first", "How much did GPT-Live cost?" + greenlight.ASKED + "Add a cost meter to the dashboard?" + greenlight.ANSWER + "yes", "How much did GPT-Live cost?" + greenlight.ASKED + "Fix it now?" + greenlight.ANSWER + "ok",
           "How much did GPT-Live cost?" + greenlight.ASKED + "Should a cost alert be set up?" + greenlight.ANSWER + "sure", "How much did GPT-Live cost?" + greenlight.ASKED + "Would you like a cost meter on the dashboard?" + greenlight.ANSWER + "yes",
           "How much did GPT-Live cost?" + greenlight.ASKED + "Next steps?\n- add a meter\n- file an issue" + greenlight.ANSWER + "the first", "How much did GPT-Live cost?" + greenlight.ASKED + "Which would you like?\n1. Add a cost meter\n2. File an issue" + greenlight.ANSWER + "1",
           "How much did GPT-Live cost?" + greenlight.ASKED + "I can:\n\n1. add a meter\n2. file an issue" + greenlight.ANSWER + "1", "How much did GPT-Live cost?" + greenlight.ASKED + "Options\n1. add a meter\n2. skip" + greenlight.ANSWER + "1", "How much did GPT-Live cost?" + greenlight.ASKED + "Should I merge !42?" + greenlight.ANSWER + "!42", "How much did GPT-Live cost?" + greenlight.ASKED + "Should I deploy v1.2 or v1.3?" + greenlight.ANSWER + "v1.3",
           "How much did GPT-Live cost?" + greenlight.ASKED + "Should I set up a $12.50 alert or a $20 one?" + greenlight.ANSWER + "the second", "How much did GPT-Live cost?" + greenlight.ASKED + "Should I:\n- add a meter\n- skip it\nWhich one?" + greenlight.ANSWER + "the first",
           "How much did GPT-Live cost?" + greenlight.ASKED + "I can:\n1. add a meter\n2. file an issue\n\nWhich?" + greenlight.ANSWER + "1", "How much did GPT-Live cost?" + greenlight.ASKED + "Want that on the dashboard?" + greenlight.ANSWER + "the dashboard",
           "How much did GPT-Live cost?" + greenlight.ASKED + "Should I set an alert at $50?" + greenlight.ANSWER + "go for it", "Summarize the changes in the MR description",
           "Summarize it in the changelog", "Summarize the incident in a report", "Summarize it in a Google Doc", "How much did GPT-Live cost?" + greenlight.ASKED + "Can I add a cost meter?" + greenlight.ANSWER + "the dashboard", "Check CI and open !42", "Check the logs and open PRs for the fixes", "Explain the architecture in our README",
           "How much did GPT-Live cost?" + greenlight.ASKED + "Add a cost meter?\nOptions: Dashboard | Weekly report | No" + greenlight.ANSWER + "Dashboard",
           "How much did GPT-Live cost?" + greenlight.ASKED + "`Options: add a meter | skip`" + greenlight.ANSWER + "first one",
           "How much did GPT-Live cost?" + greenlight.ASKED + "Should I file an issue for it?" + greenlight.ANSWER + "the backlog",
           "How much did GPT-Live cost?" + greenlight.ASKED + "Want a cost meter on the dashboard?" + greenlight.ANSWER + "the dashboard", "Summarize the incident in the docs",
           "How much did GPT-Live cost?" + greenlight.ASKED + "Which?\nOptions: Add a cost meter | Skip" + greenlight.ANSWER + "the first",
           "How much did GPT-Live cost?" + greenlight.ASKED + "Should I set up an alert?" + greenlight.ANSWER + "prod",
           "How much did GPT-Live cost?" + greenlight.ASKED + "I can add a cost meter.\n\nWhere should it go?" + greenlight.ANSWER + "dashboard", "How much did GPT-Live cost?" + greenlight.ASKED + "Should I add a meter for it?" + greenlight.ANSWER + "the dashboard", "What is the 24h cost, the dashboard needs a meter for it", "Why is CI red on #12, I want it green before lunch",
           "How much did GPT-Live cost?" + greenlight.ASKED + "Want me to add a cost meter to the dashboard?\nOptions: Dashboard | Weekly report | No thanks" + greenlight.ANSWER + "Dashboard", "How much did GPT-Live cost?" + greenlight.ASKED + "I can add a cost meter.\nWhere should it go?" + greenlight.ANSWER + "dashboard", "Check out a new branch for the cost meter", "Is it possible to put a meter on the dashboard?",
           "Summarize the incident in a doc", "Explain the architecture in the README", "How much did GPT-Live cost?" + greenlight.ANSWER + "Have codex look into it", "Investigate the flake and put up an MR", "Who should review !42? Spin up a workspace for it"]
for t in asks:
    assert greenlight.read_only(t), t
for t in changes:
    assert not greenlight.read_only(t), t
os.environ["GREENLIGHT_REQUEST"] = "How much did GPT-Live cost in the last 24h?"
assert greenlight.create_refused(["worktree", "create", "--name", "gpt-live-24h-cost"])
assert not greenlight.create_refused(["worktree", "create", "--name", "x", "--change", "adds the cost meter"])  # the model's override
assert not greenlight.create_refused(["worktree", "create", "--change=adds it"]) and greenlight.without_change(["--change=adds it", "--name", "x"]) == ["--name", "x"]
assert greenlight.without_change(["worktree", "create", "--change", "why", "--name", "x"]) == ["worktree", "create", "--name", "x"]
assert not greenlight.create_refused(["worktree", "ps"])  # reading state is the answer
assert not greenlight.create_refused(["agent", "launch", "--worktree", "id:w1"])
os.environ["GREENLIGHT_REQUEST"] = "Add a 24h cost meter"
assert not greenlight.create_refused(["worktree", "create", "--name", "cost-meter"])
del os.environ["GREENLIGHT_REQUEST"]  # no request (a person at a terminal, adopt.py): never refused
assert not greenlight.create_refused(["worktree", "create", "--name", "x"])
print("read-only ok")

# --- SEC-10, SEC-11, BUG-CORE-7, TEST-ADD-8 (gl_all, whoami, scan backfill race & pruning) ---
from pathlib import Path as _Path
import stat as _stat
from unittest import mock as _mock

# SEC-10: report() guards mr.web_url against non-http(s) schemes and emits CSP meta tag
_rep_sec = greenlight.report({"ts": 1700000000, "skipped": 0, "gone": [], "rows": [
    {"name": "bad-url", "project": "acme/x", "branch": "b", "goal": "g", "agent": {"state": "none", "idle_h": None},
     "mr": {"iid": 9, "ref": "!9", "role": "author", "web_url": "javascript:alert(1)"},
     "next": {"step": "ready", "owner": "me", "action": "check"}},
    {"name": "ok-url", "project": "acme/x", "branch": "b2", "goal": "g", "agent": {"state": "none", "idle_h": None},
     "mr": {"iid": 10, "ref": "!10", "role": "author", "web_url": "https://gitlab.com/acme/x/-/merge_requests/10"},
     "next": {"step": "ready", "owner": "me", "action": "check"}},
]})
assert 'content="default-src \'none\'; style-src \'unsafe-inline\'"' in _rep_sec
assert 'href="javascript:' not in _rep_sec and ">!9<" in _rep_sec
assert 'href="https://gitlab.com/acme/x/-/merge_requests/10"' in _rep_sec

# SEC-11: STATE dir is 0700, last.json and outbox.jsonl are 0600
with tempfile.TemporaryDirectory(prefix="gl-sec11-") as _sec_tmp:
    _sec_state = _Path(_sec_tmp) / "nested-state"
    with _mock.patch.object(greenlight, "STATE", _sec_state):
        assert greenlight.keep({"scan_started_ns": 1, "scan_clock_id": "c1", "rows": []})
        greenlight.outbox({"text": "hello", "key": "k"})
        assert _stat.S_IMODE(_sec_state.stat().st_mode) == 0o700
        assert _stat.S_IMODE((_sec_state / "last.json").stat().st_mode) == 0o600
        assert _stat.S_IMODE((_sec_state / "outbox.jsonl").stat().st_mode) == 0o600

# TEST-ADD-8: gl_all pagination (multiple pages + query separator handling)
_pages = {1: [{"id": i} for i in range(100)], 2: [{"id": 100}]}
_seen_urls = []
def _fake_gl(u):
    _seen_urls.append(u)
    pg = int(u.split("&page=")[1])
    return _pages[pg]
with _mock.patch.object(greenlight, "gl", side_effect=_fake_gl):
    _all = greenlight.gl_all("merge_requests?state=opened")
assert len(_all) == 101 and "&per_page=100&page=1" in _seen_urls[0] and "&per_page=100&page=2" in _seen_urls[1]

# TEST-ADD-8: whoami() falls back glab -> gh -> caches me.json -> returns "" when both fail
with tempfile.TemporaryDirectory(prefix="gl-who-") as _who_tmp:
    _who_state = _Path(_who_tmp)
    with _mock.patch.object(greenlight, "STATE", _who_state):
        with _mock.patch.object(greenlight, "run", side_effect=[RuntimeError("no glab"), json.dumps({"login": "gh-user"})]):
            assert greenlight.whoami() == "gh-user"
        with _mock.patch.object(greenlight, "run", side_effect=AssertionError("should read me.json cache")):
            assert greenlight.whoami() == "gh-user"
        (_who_state / "me.json").unlink()
        with _mock.patch.object(greenlight, "run", side_effect=RuntimeError("offline")):
            assert greenlight.whoami() == ""

# BUG-CORE-7 + TEST-ADD-8: scan() clears _goal_backfill on mismatched remembered MR, prunes superseded backfill, and retries on BackfillChanged
with tempfile.TemporaryDirectory(prefix="gl-bf-") as _bf_tmp:
    _bf_state = _Path(_bf_tmp)
    with _mock.patch.object(greenlight, "STATE", _bf_state), \
         _mock.patch.object(greenlight.decisions, "STATE", _bf_state), \
         _mock.patch.object(greenlight.autonomy, "STATE", _bf_state), \
         _mock.patch.object(greenlight.lifestage, "STATE", _bf_state), \
         _mock.patch.object(greenlight.lifestage, "CHECKS", _bf_state / "checks"), \
         _mock.patch.object(greenlight, "orca", side_effect=lambda *a: (
             {"worktrees": [{"id": "w1", "worktreeId": "w1", "repoId": "r1", "displayName": "feat", "branch": "refs/heads/feat", "path": "/tmp/nonexistent", "projectId": "github:octo/app", "comment": "", "agents": []}]}
             if a[:2] in (("worktree", "ps"), ("worktree", "list")) else {"terminals": []}
         )), \
         _mock.patch.object(greenlight, "gh_open_prs", return_value=[{"headRefName": "feat", "number": 20}]), \
         _mock.patch.object(greenlight, "mr_details", return_value={
             "iid": 20, "web_url": "https://github.com/octo/app/pull/20", "title": "New PR", "state": "opened", "draft": False,
             "updated_at": "2026-11-27T00:00:00Z", "author": {"username": greenlight.ME, "login": greenlight.ME},
             "source_branch": "feat", "target_branch": "main", "sha": "sha20", "has_conflicts": False,
             "detailed_merge_status": "mergeable", "_approved_by": [], "_discussions": [],
         }), \
         _mock.patch.object(greenlight, "release_milestone", return_value=None), \
         _mock.patch.object(greenlight.lifestage, "blocks", return_value={}):
        greenlight.backfills_update(lambda d: d.__setitem__("w1", {
            "goal": "Merge #10: Old PR", "comment": "", "branch": "feat", "linked_mr": None,
            "resolved_mr": 10, "forge": "github", "project": "octo/app",
        }))
        _res_bf = greenlight.scan(save=True)
        assert _res_bf["rows"][0]["_goal_backfill"] is False and _res_bf["rows"][0]["goal"] == ""
        assert "w1" not in greenlight.backfills_load()  # superseded backfill pruned

        # BackfillChanged triggers retry, and fails after 2 retries
        _orig_keep = greenlight.keep
        _attempts = {"n": 0}
        def _flaky_keep(res, expected_backfill_revision=greenlight.ANY_BACKFILL_REVISION):
            _attempts["n"] += 1
            if _attempts["n"] == 1:
                raise greenlight.BackfillChanged()
            return _orig_keep(res, expected_backfill_revision=expected_backfill_revision)
        with _mock.patch.object(greenlight, "keep", side_effect=_flaky_keep):
            greenlight.scan(save=True)
        assert _attempts["n"] == 2
# "(after #N)" in a goal: while #N is another workspace's open MR in the same repo, reviews, review fixes and
# verification fixes still go out; conflict work, a new verify, mark-ready and merge wait on #N, then carry on
def _ar(name, iid, goal="", owner="agent", project="o/r", state="opened", step="merge", verify=None):
    mr = {"iid": iid, "state": state, **({"verify": verify} if verify is not None else {})}
    return {"name": name, "project": project, "forge": "github", "goal": goal, "mr": mr,
            "next": {"step": step, "owner": owner, "action": f"do {step}", "cmd": ["x"]}}
_dep, _base = _ar("cleanup", 326, "Clean up redraws (after #346)"), _ar("bg", 346)
greenlight.after_holds([_dep, _base])
assert _dep["next"]["owner"] == "dependency" and _dep["next"]["cmd"] is None and "#346" in _dep["next"]["action"], _dep["next"]
assert _dep["next"]["step"] == "merge" and _base["next"]["owner"] == "agent"
for _step, _verify in (("review_bot", None), ("reviewed", None), ("threads", None), ("verified", {"phase": "fix"})):
    _prep = _ar("cleanup", 326, "Clean up redraws (after #346)", step=_step, verify=_verify)
    greenlight.after_holds([_prep, _ar("bg", 346)])
    assert _prep["next"]["owner"] == "agent" and _prep["next"]["cmd"] == ["x"], (_step, _verify, _prep["next"])
for _step, _verify in (("no_conflicts", None), ("verified", None), ("verified", {"phase": "verify"}), ("ready", None), ("merge", None)):
    _wait = _ar("cleanup", 326, "Clean up redraws (after #346)", step=_step, verify=_verify)
    greenlight.after_holds([_wait, _ar("bg", 346)])
    assert _wait["next"]["owner"] == "dependency" and _wait["next"]["cmd"] is None, (_step, _verify, _wait["next"])
for _goal, _rows in (("x (after #346)", [_ar("bg", 346, state="merged")]),  # merged: go on
                     ("x (after #346)", []),  # its workspace is gone: go on
                     ("x (after #346)", [_ar("bg", 346, project="o/other")]),  # another repo's #346 is not this one
                     ("seen after #346 shipped", [_ar("bg", 346)])):  # prose that only mentions an MR is no dependency
    _r = _ar("w", 1, _goal)
    greenlight.after_holds([_r, *_rows])
    assert _r["next"]["owner"] == "agent", (_goal, _r["next"])
for _goal in ("x, land #346 first", "x after #346 merges"):
    _r = _ar("w", 1, _goal)
    greenlight.after_holds([_r, _ar("bg", 346)])
    assert _r["next"]["owner"] == "dependency", _goal
_solo = _ar("w", 1, "x (after #346)")  # a one-workspace scan (a micro-tick): #346 is only in the last full scan's rows
greenlight.after_holds([_solo], [_ar("bg", 346), {**_ar("w", 1), "next": {}}])
assert _solo["next"]["owner"] == "dependency", _solo["next"]
_solo = _ar("w", 1, "x (after #346)")  # this scan says #346 merged: that beats the last scan's "opened"
greenlight.after_holds([_solo, _ar("bg", 346, state="merged")], [_ar("bg", 346)])
assert _solo["next"]["owner"] == "agent"
_busy = _ar("w", 1, "x (after #346)", owner="working")  # an agent at work is left alone
greenlight.after_holds([_busy, _ar("bg", 346)])
assert _busy["next"]["owner"] == "working"

print("hardening & backfill ok")

# auto-park: "pause until !12 merges" parks it while !12 is open and brings it back when !12 merges or closes
assert greenlight.paused_on_mr("Pause until !12 merges") == 12
assert greenlight.paused_on_mr("don't work on this until https://github.com/o/r/pull/77 is merged.") == 77
assert greenlight.paused_on_mr("leave the merge until !12 lands") is None  # about the merge, not a pause of the work
assert greenlight.paused_on_mr("hold until !12 merges") is None  # "hold" is a merge hold (HOLD_RE), never a park
assert greenlight.paused_on_mr("pause until Friday. Then merge !12") is None
assert greenlight.paused_on_mr("pause until !12 is reviewed") is None
# the words people write: "Paused …", "Parked …", "pause all work …"
for t in ("Paused until !12 merges", "Parked until !12 lands", "Park this until !12 is merged", "Pause all work until !12 merges"):
    assert greenlight.paused_on_mr(t) == 12, t
# a part of the work deferred is a step of the goal, never a pause of the whole workspace
for t in ("Rebase onto main #302; leave the docs until !12 merges", "Add a pause button until !12 merges", "Fix bug; leave tests until !12 merges"):
    assert greenlight.paused_on_mr(t) is None, t
assert greenlight.paused_on_mr("leave the docs until !3 merges; pause until !12 merges") == 12
real_mr_state, real_configured, real_batch = greenlight.mr_state, greenlight.decide.configured, greenlight.decide.batch
for st, parked in (("opened", True), (None, True), ("merged", False), ("closed", False)):  # a forge that can't say keeps it parked
    greenlight.mr_state = lambda forge, proj, n, st=st: {"state": st} if st else None
    e = greenlight.evaluate(ws("Fix the widget. Pause until !12 merges"), mr(), None)
    assert (e["step"] == "parked") == parked, (st, e)
    assert not parked or (e["auto"] and e["action"] == "parked until !12 merges"), e
    # the model reading "pause" as a park doesn't outlive the MR it waited on
    greenlight.decide.configured = lambda: "anthropic"
    greenlight.decide.batch = lambda text, asked: {k: {"provider": "anthropic", "prob": 1.0 if k.startswith("is_parked") else 0.0} for k in asked}
    for goal in ("Fix the widget. Pause until !12 merges", "Fix the widget. Paused until !12 merges", "Fix the widget. Parked until !12 lands"):
        w = ws(goal)
        assert greenlight.intents(w, mr())["is_parked"] == parked, (st, goal)
        assert (greenlight.evaluate(w, mr(), None)["step"] == "parked") == parked, (st, goal)
    greenlight.decide.configured, greenlight.decide.batch = real_configured, real_batch
# a satisfied pause leaves no hold behind (#685): the goal is re-read without the pause, a hold the rest asks for stays
assert greenlight.without_pause("Fix the widget. Pause until !12 merges.", 12) == "Fix the widget."
assert greenlight.without_pause("Hold the merge and pause until !12 is merged, then don't merge before QA", 12) == "Hold the merge and , then don't merge before QA"
assert greenlight.without_pause("don't work on this until https://github.com/o/r/pull/77 is merged. Ship it", 77) == "Ship it"
assert greenlight.without_pause("Fix the widget", 12) == "Fix the widget"
# every plain pause on !12 goes (a goal and a status comment can both say it), a pause on another MR stays
assert greenlight.without_pause("Pause until !12 merges. Fix the widget. Paused until !12 merges!", 12) == "Fix the widget."
assert greenlight.without_pause("Pause until !12 merges. Then park until !13 lands.", 12) == "Then park until !13 lands."
# a pause with anything else inside it stays whole: a hold, a draft or another condition is not the pause's to drop
for goal in ("Pause until !12 is resolved, but don't merge before QA.", "Pause until !12 is reviewed, then keep draft until QA approves the merge.",
             "Pause until QA signs off and !12 merges.", "Pause until !12 (keep draft) merges."):
    assert greenlight.without_pause(goal, 12) == goal, goal
greenlight.decide.configured = lambda: "anthropic"
asks = []
# the model reads the pause sentence (and only it) as a hold, the way System One did on 12-15
def pause_model(text, asked):
    asks.append(text)
    return {k: {"provider": "anthropic", "prob": 0.9 if k.startswith("is_held") and "until !12" in text else 0.05} for k in asked}


greenlight.decide.batch = pause_model
for st, held in (("opened", True), (None, True), ("merged", False), ("closed", False)):
    greenlight.mr_state = lambda forge, proj, n, st=st: {"state": st} if st else None
    w = ws("Fix the widget. Pause until !12 merges.")
    got = greenlight.intents(w, mr())
    assert got["is_held"] == held and not got["is_parked"] and got["paused_on"] == (12, st), (st, got)
    assert (greenlight.evaluate(ws("Fix the widget. Pause until !12 merges."), mr(), None)["step"] == "parked") == held, st
    if not held:
        assert asks[-1] == "Fix the widget.", asks[-1]  # the model was asked about the rest of the goal only
        for goal in ("Fix the widget (pause until !12 merges).", "Fix the widget. Paused until !12 merges", "Fix the widget; parked until !12 lands",
                     "Fix the widget. Don't work on this until !12 is merged."):  # the words people write
            assert not (i := greenlight.intents(ws(goal), mr()))["is_held"] and not i["is_parked"], (st, goal)
    # a hold the rest of the goal asks for outlives the pause, from the patterns and from the model
    assert greenlight.intents(ws("Fix the widget, but hold the merge. Pause until !12 merges."), mr())["is_held"], st
    greenlight.decide.batch = lambda text, asked: {k: {"provider": "anthropic", "prob": 0.9 if k.startswith("is_held") and "QA" in text else 0.05} for k in asked}
    assert greenlight.intents(ws("Fix the widget, wait for QA's sign-off first. Pause until !12 merges."), mr())["is_held"], st
    if not held:
        for confidence in (1.0, 0.5):  # even an uncertain confirmation cannot dismiss an independent park
            greenlight.decide.batch = lambda text, asked, confidence=confidence: {
                k: {"provider": "anthropic", "prob": confidence if k == "independent_park" else
                    float(k.startswith(("is_parked", "is_held")) and "Pause until" in text)} for k in asked}
            for goal in ("Pause until !12 merges and QA signs off.", "Pause until QA signs off. Pause until !12 merges."):
                assert greenlight.without_pause(goal, 12) == "Pause until QA signs off."
                assert greenlight.evaluate(ws(goal), mr(), None)["step"] == "parked", (st, goal)
            condition = "Pause until !12 merges and deploy to staging succeeds."
            assert greenlight.without_pause(condition, 12) == "Pause until deploy to staging succeeds."
            assert greenlight.evaluate(ws(condition), mr(), None)["step"] == "parked", st
            for clause in ("staging.example.com succeeds", "staging.example.com. succeeds", "staging.example.com. SUCCEEDS",
                           "staging.example.com. Merge checks pass", "staging.example.com. deploy succeeds"):
                condition = f"Pause until !12 merges and deploy to {clause}."
                assert greenlight.without_pause(condition, 12) == f"Pause until deploy to {clause}."
                pending = ws(condition)
                assert greenlight.evaluate(pending, mr(), None)["step"] == "parked", (st, clause)
                flags = greenlight.intents(pending, mr())
                assert flags["is_held"] and flags["is_parked"], (st, clause, flags)
            for action in ("ship it", "then run the tests", "resume work", "then deploy to staging",
                           "then deploy to staging.example.com", "deploy to staging.example.com. Then run the tests",
                           "deploy to staging. Run the tests", "then deploy to staging.example.com. Run the tests",
                           "deploy to staging.example.com. Resume work", "deploy to staging. Ship it",
                           "deploy to staging.example.com. Merge it", "deploy to staging. Push to production"):
                w = ws(f"Pause until !12 merges and {action}.")
                assert greenlight.evaluate(w, mr(), None)["step"] != "parked", (st, action)
                flags = greenlight.intents(w, mr())
                assert not flags["is_held"] and not flags["is_parked"], (st, action, flags)
                assert greenlight.without_pause(w["goal"], 12) == f"{action}."
    greenlight.decide.batch = pause_model
greenlight.decide.configured = lambda: "local"  # patterns alone: the same
for st in ("merged", "closed"):
    greenlight.mr_state = lambda forge, proj, n, st=st: {"state": st}
    assert not greenlight.intents(ws("Fix the widget. Pause until !12 merges."), mr())["is_held"], st
    assert greenlight.intents(ws("Fix the widget, but hold the merge. Pause until !12 merges."), mr())["is_held"], st
    assert greenlight.intents(ws("Pause until !12 is in, then don't merge before QA."), mr())["is_held"], st  # "don't merge" inside the pause
    assert greenlight.intents(ws("Pause until !12 (keep draft) merges."), mr())["stay_draft"], st
    greenlight.mr_state = lambda forge, proj, n, st=st: {"state": st if n == 12 else "opened"}
    other = greenlight.evaluate(ws("Pause until !12 merges. Pause until !13 lands."), mr(), None)
    assert other["step"] == "parked" and "!13" in other["action"], other
greenlight.mr_state, greenlight.decide.configured, greenlight.decide.batch = real_mr_state, real_configured, real_batch
# a model-only hold or park must survive a second, separate ask: one flaky cached "yes" held #622 for a day
greenlight.decide.configured = lambda: "anthropic"
for k in ("is_held", "is_parked"):
    seen = []
    greenlight.decide.batch = lambda text, asked, k=k, seen=seen: seen.append(set(asked)) or {
        q: {"provider": "anthropic", "prob": 0.9 if q == k and len(seen) == 1 else 0.05} for q in asked}
    assert not greenlight.intents({"goal": "Fix #614 and merge its PR", "comment": ""}, {})[k], k
    assert seen[1] == {f"{k}_confirm"}, seen  # distinct key avoids cache collision even when len(asked) == 1
    # transient local fallback on the second ask fails closed so a real hold/park isn't dropped mid-outage
    greenlight.decide.batch = lambda text, asked, k=k: {
        q: {"provider": "local" if q == f"{k}_confirm" else "anthropic", "prob": 0.5 if q == f"{k}_confirm" else 0.9 if q == k else 0.05}
        for q in asked}
    assert greenlight.intents({"goal": "Fix the widget, wait for QA before merging", "comment": ""}, {})[k], k
greenlight.decide.batch = lambda text, asked: {q: {"provider": "anthropic", "prob": 0.9 if q.startswith("is_held") else 0.05} for q in asked}
assert greenlight.intents({"goal": "Fix the widget, wait for QA before merging", "comment": ""}, {})["is_held"]  # both agree: held
greenlight.decide.configured, greenlight.decide.batch = real_configured, real_batch
greenlight.mr_state = lambda *a: {"state": "merged"}
e = greenlight.evaluate(ws("Pause until !12 merges (parked)"), mr(), None)
assert e["step"] == "parked" and not e.get("auto") and e["hidden"]  # a park by hand wins
calls = []
greenlight.mr_state = lambda *a: calls.append(a) or {"state": "opened"}
greenlight.evaluate(ws("Fix the widget, then pause"), mr(), None)
e = greenlight.evaluate(ws("Rebase onto main #302; leave the docs until !12 merges"), mr(), None)
assert not calls and e["step"] != "parked"  # no pause on an MR (a part of the work deferred is none): no forge call, not parked
greenlight.mr_state = real_mr_state
assert greenlight.evaluate(ws("Merge !5008 (stay draft, revisit 2999-01-01)"), mr(draft=True), None)["auto"]  # a dated pause too
