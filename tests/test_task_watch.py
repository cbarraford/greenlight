"""Tests for Chief's task watch (#641): tasks.check in the orchestrator tick closes done tasks with evidence, raises one
task-stalled ping per stall, asks once when a task's workspaces are gone, and resurfaces a time: task at its time.

Most tests pin the "close it with evidence" half: a task closes only on evidence that is its own (its MR, project,
forge and host; an answer given after it started), because a wrong close loses the user's task silently."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import autonomy  # noqa: E402
import decisions  # noqa: E402
import greenlight  # noqa: E402
import orchestrate  # noqa: E402
import tasks  # noqa: E402
from dash_rpc import trees  # noqa: E402

T0 = 1_800_000_000
HOUR = 3600


def row(name, step="ci_green", owner="agent", *, state="opened", pipeline="failed", sha="abc123def", ref="#7", project="octo/app"):
    return {
        "id": f"/wt/{name}", "name": name, "path": f"/wt/{name}", "branch": name, "project": project, "forge": "github",
        "next": {"step": step, "owner": owner, "action": f"{name} action"},
        "mr": {"ref": ref, "state": state, "pipeline": pipeline, "sha": sha, "web_url": f"https://github.com/{project}/pull/{ref.lstrip('#!')}",
               "updated_at": "2027-01-15T08:00:00Z"},
    }


def outbox(home):
    f = home / "outbox.jsonl"
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


NEVER_CALLED: list = []


def never(*a, **kw):
    """A hook that must not run. tasks.check swallows a hook's exception per task, so the call is recorded too and
    _no_unexpected_calls fails the test afterwards."""
    NEVER_CALLED.append(a)
    raise AssertionError(f"unexpected call {a}")


@pytest.fixture(autouse=True)
def _no_unexpected_calls():
    NEVER_CALLED.clear()
    yield
    assert NEVER_CALLED == [], NEVER_CALLED


class Pings:
    def __init__(self, result=None):
        self.calls = []
        self.result = {"asked": "r1"} if result is None else result

    def __call__(self, text, key, ws, kind):
        self.calls.append({"text": text, "key": key, "ws": ws, "kind": kind})
        return self.result


def _answer(key, answered, answered_ns=None, *, question=None, **fields):
    """Record an answered ping or, for a missing key, a main chat answer."""
    decisions.asked(f"{question or key}?\nOptions: Yes | No", "ping" if key else "chat", key=key, infer_ws=False,
                    extra={"answered": answered, "answered_ns": answered_ns, **fields})
    decisions.clear_cache()


def _check(rows, now, forge=lambda *a: None):
    return tasks.check(rows, ping=Pings(), forge=forge, judge=never, now=now)


def _lookups(calls, state="closed"):
    def lookup(*args):
        calls.append(args)
        return state
    return lookup


def test_no_open_tasks_costs_nothing(gl_home):
    assert tasks.check([row("a")], ping=never, forge=never, judge=never, now=T0) == []
    t = tasks.add("old one", done_when="manual", workspaces=["a"], now=T0)
    tasks.close(t["id"], evidence="done", now=T0)
    tasks.add("dropped", done_when="manual", workspaces=["a"], now=T0)
    tasks.drop(tasks.list_tasks()[0]["id"], now=T0)
    assert tasks.check([row("a")], ping=never, forge=never, judge=never, now=T0 + 10 * 24 * HOUR) == []


def test_merged_mr_closes_its_task_with_evidence(gl_home):
    t = tasks.add("get the flaky test merged", done_when="mr_merged", workspaces=["fix-flake"], now=T0)
    assert tasks.check([row("fix-flake")], ping=never, forge=never, judge=never, now=T0 + 60) == []
    # not due yet (next_check pushed an hour out): the row check alone still closes it the tick the merge shows
    assert tasks.show(t["id"])["next_check"] == T0 + 60 + tasks.RECHECK
    merged = row("fix-flake", step="done", owner="done", state="merged", pipeline="success")
    merged["mr"]["merged_at"] = "2027-01-15T07:59:00Z"  # greenlight.mr_summary carries the forge's merge time
    lines = tasks.check([merged], ping=never, forge=never, judge=never, now=T0 + 120)
    got = tasks.show(t["id"])
    assert got["status"] == "done" and got["evidence"] == "octo/app#7 merged at 2027-01-15T07:59:00Z", got
    assert got["next_check"] is None and lines == [f"task {t['id']}: closed ({got['evidence']})"]
    assert got["history"][-1]["note"] == f"closed: {got['evidence']}"


def test_merged_row_without_a_merge_time_asks_the_forge_for_it(gl_home):
    """A last.json written before rows kept merged_at: never its updated_at as the merge time. The forge is asked the tick
    the merge shows (not at the hourly check, by when the folder may carry another MR), and again every tick until it
    gives the merged state; a failed or contradicting lookup leaves the task open."""
    untimed = row("fix-flake", step="done", owner="done", state="merged", pipeline="success")
    t = tasks.add("get the flaky test merged", done_when="mr_merged", workspaces=["fix-flake"], now=T0)
    assert tasks.check([row("fix-flake")], ping=never, forge=never, judge=never, now=T0 + 60) == []
    answers = [None, "opened", ("merged", "2027-01-15T07:59:00Z")]  # a timeout, a stale answer, then the forge's time
    seen = []
    for i in range(3):  # each tick before the hourly check still asks
        tasks.check([untimed], ping=never, forge=lambda *a: (seen.append(a), answers[len(seen) - 1])[1], judge=never,
                    now=T0 + 120 + i)
        assert tasks.show(t["id"])["status"] == ("done" if i == 2 else "open")
    assert seen == [("mr", "octo/app", "7", "github")] * 3
    assert tasks.show(t["id"])["evidence"] == "octo/app#7 merged at 2027-01-15T07:59:00Z"
    # one row merged without a time beside another still open on the same MR: asked too, never skipped
    both = tasks.add("both", done_when="mr_merged", mr="octo/app#7", now=T0)
    stale = row("twin") | {"id": "/wt/twin", "path": "/wt/twin"}
    tasks.check([untimed, stale], ping=never, forge=lambda *a: ("merged", "2027-01-15T07:59:00Z"), judge=never, now=T0 + 200)
    assert tasks.show(both["id"])["evidence"] == "octo/app#7 merged at 2027-01-15T07:59:00Z"
    # no forge hook (a micro-tick test, or a caller without one): it waits, never closes on the row alone
    blind = tasks.add("again", done_when="mr_merged", workspaces=["fix-flake"], now=T0)
    tasks.check([untimed], ping=never, judge=never, now=T0 + 300)
    assert tasks.show(blind["id"])["status"] == "open"


def test_merged_mr_whose_workspace_was_cleaned_up_closes_through_the_forge(gl_home):
    t = tasks.add("merge it", done_when="mr_merged", workspaces=["gone-ws"], mr="octo/app#9", now=T0)
    seen = []

    def forge(kind, project, number, forge_name):
        seen.append((kind, project, number, forge_name))
        return "merged", "2026-12-14T19:48:17Z"  # orchestrate.task_forge_state: the forge's merge time
    tasks.check([row("other", project="octo/app")], ping=never, forge=forge, judge=never, now=T0 + 60)
    assert seen == [("mr", "octo/app", "9", "github")]
    got = tasks.show(t["id"])
    assert got["status"] == "done" and got["evidence"] == "octo/app#9 merged at 2026-12-14T19:48:17Z"
    assert got["history"][-1]["note"] == "closed: octo/app#9 merged at 2026-12-14T19:48:17Z"
    old = tasks.add("merge it", done_when="mr_merged", mr="octo/app#9", now=T0)  # a forge hook with no time to give
    tasks.check([], ping=never, forge=lambda *a: "merged", judge=never, now=T0 + 60)
    assert tasks.show(old["id"])["evidence"] == "octo/app#9 merged (its merge time unknown)"


def test_issue_closed_checks_the_forge_at_most_hourly(gl_home):
    t = tasks.add("close the bug", done_when="issue_closed", issue="#41", workspaces=["bug-ws"], now=T0)
    states = ["opened", "closed"]
    calls = []

    def forge(kind, project, number, forge_name):
        calls.append((kind, project, number, forge_name))
        return states[len(calls) - 1]
    rows = [row("bug-ws")]
    tasks.check(rows, ping=never, forge=forge, judge=never, now=T0 + 60)
    tasks.check(rows, ping=never, forge=forge, judge=never, now=T0 + 120)  # not due: no second lookup
    assert calls == [("issue", "octo/app", "41", "github")]
    tasks.check(rows, ping=never, forge=forge, judge=never, now=T0 + 60 + tasks.RECHECK)
    got = tasks.show(t["id"])
    assert len(calls) == 2 and got["status"] == "done" and got["evidence"] == "issue #41 closed"


def test_stuck_workspace_yields_one_task_stalled_ping_not_one_per_tick(gl_home):
    t = tasks.add("get CI green on the parser", done_when="ci_green", workspaces=["parser"], now=T0)
    stuck = [row("parser", step="ci_green", owner="me")]
    (gl_home / "last.json").write_text(json.dumps({"rows": stuck}))  # the scan the tick just wrote: ping names its workspace
    for h in range(0, 24, 1):  # a tick every hour for a day: nothing moves, nothing pinged yet
        orchestrate_like(stuck, T0 + h * HOUR + 1)
    assert outbox(gl_home) == []
    for h in range(24, 30):  # past stall_after, several more ticks: exactly one ping
        orchestrate_like(stuck, T0 + h * HOUR + 1)
    sent = outbox(gl_home)
    assert len(sent) == 1, sent
    ev = sent[0]
    assert ev["key"] == f"@task:{t['id']}" and ev["kind"] == "task-stalled" and ev["ping_kind"] == "task-stalled"
    assert ev["delivery"] == "desk" and not ev.get("ws")  # no ws: a Full send workspace's asks.compose never rewrites it
    assert "get CI green on the parser" in ev["text"] and "Nothing moved for 24 h" in ev["text"]
    assert "parser at ci_green: parser action" in ev["text"] and "Options: Keep waiting | Drop the task" in ev["text"]
    got = tasks.show(t["id"])
    assert got["status"] == "open" and got["watch"]["stalled_at"] == T0 + 24 * HOUR + 1
    # the ping's decision record names its kind and never the task's workspaces as a question key
    rec = [r for r in decisions.load() if r.get("key") == f"@task:{t['id']}"]
    assert len(rec) == 1 and rec[0]["kind"] == "task-stalled"
    # movement clears the stall and notes it; a fresh stall a day later pings again (a new key day)
    moved = [row("parser", step="ci_green", owner="agent", sha="fff000")]
    orchestrate_like(moved, T0 + 31 * HOUR)
    got = tasks.show(t["id"])
    assert "stalled_at" not in got["watch"] and got["watch"]["moved_at"] == T0 + 31 * HOUR
    assert got["history"][-1]["note"] == "moved: parser at ci_green"


def orchestrate_like(rows, now):
    """orchestrate.phase_tasks with the clock pinned: the real greenlight.ping writes the outbox."""
    return tasks.check(rows, full=True, ping=greenlight.ping, forge=never, judge=never, now=now)


def test_past_due_task_stalls_before_stall_after(gl_home):
    t = tasks.add("ship the fix", done_when="mr_merged", workspaces=["ship"], due="2027-01-15T20:00:00Z", now=T0)
    ping = Pings()
    tasks.check([row("ship")], ping=ping, forge=lambda *a: None, judge=never, now=T0 + 60)
    assert ping.calls == []
    due = tasks.parse_iso("2027-01-15T20:00:00Z")[1]
    tasks.check([row("ship")], ping=ping, forge=lambda *a: None, judge=never, now=due + tasks.RECHECK + 1)
    assert len(ping.calls) == 1 and "It was due 2027-01-15T20:00:00Z" in ping.calls[0]["text"]
    assert ping.calls[0]["ws"] == [] and tasks.show(t["id"])["watch"]["due_pinged"] == "2027-01-15T20:00:00Z"
    # it keeps moving after the due date: the same missed date is never pinged again
    tasks.check([row("ship", sha="new1")], ping=ping, forge=lambda *a: None, judge=never, now=due + 3 * tasks.RECHECK)
    tasks.check([row("ship", sha="new2")], ping=ping, forge=lambda *a: None, judge=never, now=due + 30 * tasks.RECHECK)
    assert len(ping.calls) == 1, ping.calls


def test_skipped_or_held_ping_is_retried_not_marked(gl_home):
    t = tasks.add("x", done_when="ci_green", workspaces=["w"], now=T0)
    held = Pings(result={"held": {}})
    tasks.check([row("w")], ping=held, forge=never, judge=never, now=T0 + 25 * HOUR)
    assert len(held.calls) == 1 and "stalled_at" not in tasks.show(t["id"])["watch"]
    ok = Pings()
    tasks.check([row("w")], ping=ok, forge=never, judge=never, now=T0 + 27 * HOUR)
    assert len(ok.calls) == 1 and tasks.show(t["id"])["watch"]["stalled_at"] == T0 + 27 * HOUR


def test_ping_that_raises_is_retried_and_the_judge_stays_daily(gl_home):
    t = tasks.add("tidy", done_when="manual", workspaces=["w"], now=T0)
    judged = []

    def judge(state, question):
        judged.append(state)
        return {"value": False, "prob": 0.2}

    def broken_ping(*a):
        raise OSError("outbox read-only")
    at = T0 + tasks.JUDGE_EVERY
    tasks.check([row("w")], ping=broken_ping, forge=lambda *a: None, judge=judge, now=at)
    got = tasks.show(t["id"])
    assert "stalled_at" not in got["watch"] and got["watch"]["judged_at"] == at and got["next_check"] == at + tasks.RECHECK
    tasks.check([row("w")], ping=Pings(), forge=lambda *a: None, judge=judge, now=at + tasks.RECHECK)
    assert len(judged) == 1 and tasks.show(t["id"])["watch"]["stalled_at"] == at + tasks.RECHECK


def test_time_task_resurfaces_at_its_time(gl_home):
    t = tasks.add("remind me about the release", done_when="time:2027-01-17T09:00:00Z", now=T0)
    at = tasks.parse_iso("2027-01-17T09:00:00Z")[1]
    assert tasks.show(t["id"])["next_check"] == at
    for now in (T0 + 60, T0 + 30 * HOUR, at - 1):  # long before and just before: no reminder, and no stall ping either
        orchestrate_like([], now)
    assert outbox(gl_home) == []
    lines = orchestrate_like([], at)
    orchestrate_like([], at + HOUR)
    sent = outbox(gl_home)
    assert len(sent) == 1 and sent[0]["kind"] == "task-due" and sent[0]["delivery"] == "banner"
    assert "remind me about the release" in sent[0]["text"]
    got = tasks.show(t["id"])
    assert got["status"] == "done" and got["evidence"].startswith("reminded at ") and lines == [f"task {t['id']}: reminded"]


def test_gone_workspaces_ask_once_and_only_on_a_full_tick(gl_home):
    t = tasks.add("land the refactor", done_when="mr_merged", workspaces=["refactor"], now=T0)
    ping = Pings()
    tasks.check([row("refactor", ref="!3")], ping=ping, forge=never, judge=never, now=T0 + 30)  # seen once: /wt/refactor
    tasks.check([row("other")], full=False, ping=ping, forge=lambda *a: None, judge=never, now=T0 + 60)
    assert ping.calls == []  # a micro-tick's one-row scan never says a workspace is gone
    tasks.check([row("other")], ping=ping, forge=lambda *a: None, judge=never, now=T0 + 2 * HOUR)
    tasks.check([row("other")], ping=ping, forge=lambda *a: None, judge=never, now=T0 + 4 * HOUR)
    tasks.check([row("other")], ping=ping, forge=lambda *a: None, judge=never, now=T0 + 30 * HOUR)
    assert len(ping.calls) == 1, ping.calls  # one ask, and no stall ping on top of it
    assert ping.calls[0]["key"] == f"@task:{t['id']}:gone"  # its own key: a stall ping the day before never dedupes it away
    assert "lost its workspaces" in ping.calls[0]["text"] and "Options: Drop the task | Redo it" in ping.calls[0]["text"]
    assert "refactor: no longer scanned" in ping.calls[0]["text"]
    assert tasks.show(t["id"])["watch"]["gone_at"] == T0 + 2 * HOUR


def test_a_manual_task_whose_prs_all_merged_is_closed_and_not_asked_about(gl_home):
    t = tasks.add("ship both halves", done_when="manual", workspaces=["one", "two"], now=T0)
    ping, looked, state = Pings(), [], {7: ("merged", T0 + 50), 8: "opened"}

    def forge(kind, project, number, name):
        looked.append((kind, project, number, name))
        return state[number]
    tasks.check([row("one"), row("two", ref="#8")], ping=ping, forge=forge, judge=lambda *a, **k: None, now=T0 + 30)
    assert tasks.show(t["id"])["watch"]["mrs"] == {"one": "octo/app#7", "two": "octo/app#8"} and not looked
    tasks.check([row("other")], full=False, ping=ping, forge=forge, judge=lambda *a, **k: None, now=T0 + HOUR)
    assert not looked  # a micro-tick's one-row scan never says a workspace is gone
    state[8] = "merged"
    tasks.check([row("other")], ping=ping, forge=forge, judge=never, now=T0 + 3 * HOUR)
    done = tasks.show(t["id"])
    assert (done["status"], done["evidence"]) == ("done", "octo/app#7, octo/app#8 merged") and ping.calls == []
    assert looked == [("mr", "octo/app", 7, "github"), ("mr", "octo/app", 8, "github")]


@pytest.mark.parametrize("last", ["closed", "opened", None])
def test_a_manual_task_with_a_pr_that_did_not_merge_is_still_asked_about(gl_home, last):
    t = tasks.add("ship it", done_when="manual", workspaces=["one", "two"], now=T0)
    ping = Pings()
    tasks.check([row("one"), row("two", ref="#8")], ping=ping, forge=never, judge=lambda *a, **k: None, now=T0 + 30)
    tasks.check([row("other")], ping=ping, forge=lambda k, p, n, f: "merged" if n == 7 else last, judge=lambda *a, **k: None, now=T0 + 3 * HOUR)
    assert tasks.show(t["id"])["status"] != "done" and len(ping.calls) == 1


@pytest.mark.parametrize(("links", "done"), [({"mr": "octo/app#9"}, False), ({"mr": "#9"}, False), ({"mr": "https://github.com/octo/app/pull/9"}, False),
                                             ({"issue": "octo/app#50"}, False), ({"mr": "octo/app#7"}, True), ({"mr": "#7"}, True)])
def test_a_manual_task_that_names_more_than_its_merged_pr_stays_open(gl_home, links, done):
    t = tasks.add("ship it", done_when="manual", workspaces=["one"], now=T0, **links)
    ping, state = Pings(), {"7": "merged"}
    hooks = {"ping": ping, "forge": lambda k, p, n, f: state.get(str(n), "opened"), "judge": lambda *a, **k: None}
    tasks.check([row("one")], now=T0 + 30, **hooks)
    tasks.check([row("other", ref="#70")], now=T0 + 3 * HOUR, **hooks)
    assert (tasks.show(t["id"])["status"] == "done") is done


def test_a_reopened_manual_task_is_not_closed_again_by_the_same_merge(gl_home):
    t = tasks.add("ship it", done_when="manual", workspaces=["one"], now=T0)
    hooks = {"ping": Pings(), "forge": lambda *a: "merged", "judge": lambda *a, **k: None}
    tasks.check([row("one")], now=T0 + 30, **hooks)
    tasks.check([row("other", ref="#70")], now=T0 + 3 * HOUR, **hooks)
    assert tasks.show(t["id"])["status"] == "done"
    tasks.reopen(t["id"], note="the release still has to go out", now=T0 + 4 * HOUR)
    tasks.check([row("other", ref="#70")], now=T0 + 5 * HOUR, **hooks)
    assert tasks.show(t["id"])["status"] == "open"


def test_row_conditions(gl_home):
    ci = tasks.add("ci", done_when="ci_green", workspaces=["a"], now=T0)
    step = tasks.add("step", done_when="step_reached:verified", workspaces=["b"], now=T0)
    removed = tasks.add("removed", done_when="workspace_removed", workspaces=["c"], now=T0)
    typo = tasks.add("typo", done_when="workspace_removed", workspaces=["never-scanned"], now=T0)
    tasks.check([row("c")], full=False, ping=never, forge=never, judge=never, now=T0 + 30)  # seen once, its folder is gone after
    rows = [row("a", pipeline="success", sha="0123456789"), row("b", step="verified"), row("z")]
    tasks.check(rows, full=False, ping=never, forge=never, judge=never, now=T0 + 60)
    assert tasks.show(ci["id"])["evidence"] == "CI green on octo/app#7 at 01234567"
    assert tasks.show(step["id"])["evidence"] == "b reached verified"
    assert tasks.show(removed["id"])["status"] == "open"  # a micro-tick never decides a workspace was removed
    tasks.check(rows, ping=never, forge=never, judge=never, now=T0 + 120)
    assert tasks.show(removed["id"])["evidence"] == "workspace removed: c"
    assert tasks.show(typo["id"])["status"] == "open"  # a name the watch never saw a folder for is never "removed"
    merged_step = tasks.add("past it", done_when="step_reached:verified", workspaces=["m"], now=T0)
    tasks.check([row("m", step="done", owner="done", state="merged")], ping=never, forge=never, judge=never, now=T0 + 180)
    assert tasks.show(merged_step["id"])["evidence"] == "m finished, past verified"
    # merged but a post-merge step (deploy) still to come: not past `smoke` yet
    deploy = tasks.add("smoke it", done_when="step_reached:smoke", workspaces=["d"], now=T0)
    tasks.check([row("d", step="deploy", owner="agent", state="merged")], full=False, ping=never, forge=never, judge=never, now=T0 + 200)
    assert tasks.show(deploy["id"])["status"] == "open"
    # a pipeline carried over a forge outage never counts
    stale = tasks.add("stale", done_when="ci_green", workspaces=["s"], now=T0)
    stale_row = row("s", pipeline="success")
    stale_row["_stale_forge"] = True  # greenlight.stale_forge_row marks the row itself
    tasks.check([stale_row], full=False, ping=never, forge=never, judge=never, now=T0 + 220)
    assert tasks.show(stale["id"])["status"] == "open"
    merged_at = tasks.add("m2", done_when="mr_merged", workspaces=["m2"], now=T0)
    m2 = row("m2", state="merged")
    m2["mr"]["merged_at"] = "2027-01-15T07:30:00Z"
    tasks.check([m2], full=False, ping=never, forge=never, judge=never, now=T0 + 240)
    assert tasks.show(merged_at["id"])["evidence"] == "octo/app#7 merged at 2027-01-15T07:30:00Z"


def test_a_detached_worktree_still_on_disk_is_not_removed(gl_home, tmp_path):
    folder = tmp_path / "wt" / "rebasing"
    folder.mkdir(parents=True)
    t = tasks.add("removed?", done_when="workspace_removed", workspaces=["rebasing"], now=T0)
    seen = row("rebasing") | {"path": str(folder), "id": str(folder)}
    tasks.check([seen], ping=never, forge=never, judge=never, now=T0 + 60)
    assert tasks.show(t["id"])["watch"]["paths"] == {"rebasing": str(folder)}
    ping = Pings()
    tasks.check([row("other")], ping=ping, forge=lambda *a: None, judge=never, now=T0 + 2 * HOUR)  # mid-rebase: off the scan
    assert tasks.show(t["id"])["status"] == "open" and ping.calls == []
    folder.rmdir()
    tasks.check([row("other")], ping=ping, forge=lambda *a: None, judge=never, now=T0 + 3 * HOUR)
    assert tasks.show(t["id"])["evidence"] == "workspace removed: rebasing"
    other = tasks.add("merge it", done_when="mr_merged", workspaces=[str(tmp_path)], now=T0)  # a path link that still exists
    tasks.check([row("x")], ping=ping, forge=lambda *a: None, judge=never, now=T0 + 4 * HOUR)
    assert ping.calls == [] and "gone_at" not in tasks.show(other["id"])["watch"]


def test_links_never_match_another_project_or_folder(gl_home):
    bare = tasks.add("merge #7", done_when="mr_merged", workspaces=["a-ws"], mr="#7", now=T0)
    a_row = row("a-ws", project="octo/a", ref="#7")
    b_row = row("b-ws", project="octo/b", ref="#7", state="merged")
    tasks.check([b_row, a_row], full=False, only=[b_row], ping=never, forge=never, judge=never, now=T0 + 60)
    _check([b_row, a_row], T0 + 120)
    assert tasks.show(bare["id"])["status"] == "open"  # octo/b#7 merging is not octo/a#7
    lone = tasks.add("merge #7 only", done_when="mr_merged", mr="#7", now=T0)
    _check([b_row, a_row], T0 + 180)
    assert tasks.show(lone["id"])["status"] == "open"  # two projects carry #7: ambiguous, no close
    exact = tasks.add("ci on /a/fix", done_when="ci_green", workspaces=["/a/fix"], now=T0)
    b_fix = row("fix") | {"path": "/b/fix", "id": "/b/fix", "name": "fix-b"}
    b_fix["mr"]["pipeline"] = "success"
    a_fix = row("fix") | {"path": "/a/fix", "id": "/a/fix", "name": "fix-a"}
    tasks.check([b_fix, a_fix], full=False, ping=never, forge=never, judge=never, now=T0 + 240)
    assert tasks.show(exact["id"])["status"] == "open"  # the exact path wins over /b/fix's folder name
    tasks.check([b_fix], full=False, ping=never, forge=never, judge=never, now=T0 + 260)
    assert tasks.show(exact["id"])["status"] == "open"  # /a/fix off the scan: /b/fix still isn't it


def test_answer_given_reads_the_decision_record(gl_home):
    t = tasks.add("wait for the user's call", done_when="answer_given", workspaces=["ws1"], now=T0)
    rid = decisions.asked("Which?\nOptions: a | b", "ping", key="/wt/ws1", ws=["/wt/ws1"], infer_ws=False)
    own = decisions.asked("stalled\nOptions: Keep waiting | Drop the task", "ping", key=f"@task:{t['id']}", infer_ws=False)
    with decisions.book() as recs:
        for r in recs:
            r["answered"], r["answer"] = T0 + 100, "a" if r["id"] == rid else "Keep waiting"
            if r["id"] == rid:
                r["worktree_id"] = "/wt/ws1"
    decisions.clear_cache()
    tasks.check([row("ws1")], ping=never, forge=never, judge=never, now=T0 + 200)
    got = tasks.show(t["id"])
    assert got["status"] == "done" and got["evidence"].endswith(": a"), got
    assert own  # its own stall ping's answer never counts (only the workspace answer did)


def test_answer_given_main_chat_and_reopen(gl_home):
    t = tasks.add("ask me", done_when="answer_given", chat="main", now=T0)
    _answer(None, T0 + 100, question="Which", answer="b")  # the main chat carries no chat id
    tasks.check([], ping=never, forge=never, judge=never, now=T0 + 200)
    assert tasks.show(t["id"])["status"] == "done"
    tasks.reopen(t["id"], now=T0 + 300)
    _check([], T0 + 400, forge=never)
    assert tasks.show(t["id"])["status"] == "open"  # the answer it closed on before is not a new one


def test_answer_to_own_ping_does_not_close(gl_home):
    t = tasks.add("wait", done_when="answer_given", workspaces=["ws2"], now=T0)
    _answer(f"@task:{t['id']}", T0 + 100, worktree_id="/wt/ws2", answer="Keep waiting")
    _check([row("ws2")], T0 + 200, forge=never)
    assert tasks.show(t["id"])["status"] == "open"


def test_manual_task_judged_at_most_daily(gl_home):
    t = tasks.add("tidy the docs", done_when="manual", workspaces=["docs"], now=T0)
    answers = [{"value": False, "prob": 0.3}, {"value": True, "prob": 0.9}]
    asked = []

    def judge(state, question):
        asked.append((state, question))
        return answers[len(asked) - 1]
    rows = [row("docs", step="threads")]
    tasks.check(rows, ping=Pings(), forge=lambda *a: None, judge=judge, now=T0 + 60)  # a fresh task: no model call yet
    assert asked == []
    day = T0 + tasks.JUDGE_EVERY
    tasks.check(rows, ping=Pings(), forge=lambda *a: None, judge=judge, now=day)
    tasks.check(rows, ping=Pings(), forge=lambda *a: None, judge=judge, now=day + 2 * tasks.RECHECK)
    assert len(asked) == 1 and "docs at threads" in asked[0][0] and "tidy the docs" in asked[0][1]
    tasks.check(rows, ping=Pings(), forge=lambda *a: None, judge=judge, now=day + tasks.JUDGE_EVERY)
    got = tasks.show(t["id"])
    assert len(asked) == 2 and got["status"] == "done" and got["evidence"].startswith("System One judged it done (P 0.90)")
    # a manual task with nothing linked is never sent to the model
    bare = tasks.add("think about it", done_when="manual", now=T0)
    _check([], T0 + 60, forge=never)
    assert tasks.show(bare["id"])["status"] == "open"


def test_micro_tick_only_checks_its_own_workspaces_tasks(gl_home):
    mine = tasks.add("mine", done_when="ci_green", workspaces=["mine"], now=T0)
    other = tasks.add("other", done_when="ci_green", workspaces=["other"], now=T0)
    peers = [row("mine"), row("other", pipeline="success")]
    tasks.check(peers, full=False, only=[peers[0]], ping=never, forge=never, judge=never, now=T0 + 60)
    assert tasks.show(other["id"])["status"] == "open" and tasks.show(mine["id"])["next_check"] == T0 + 60 + tasks.RECHECK


def test_task_ended_by_chat_meanwhile_is_left_alone(gl_home, monkeypatch):
    t = tasks.add("x", done_when="ci_green", workspaces=["w"], now=T0)
    real = tasks.linked_rows

    def user_drops_it_mid_check(task, rows):
        tasks.drop(task["id"], reason="user dropped it", now=T0 + 30)
        return real(task, rows)
    monkeypatch.setattr(tasks, "linked_rows", user_drops_it_mid_check)
    assert tasks.check([row("w", pipeline="success")], ping=never, forge=never, judge=never, now=T0 + 60) == []
    got = tasks.show(t["id"])
    assert got["status"] == "dropped" and got["evidence"] is None and got["history"][-1]["note"] == "dropped: user dropped it"


def test_close_after_a_stall_resolves_its_question(gl_home):
    t = tasks.add("x", done_when="ci_green", workspaces=["w"], now=T0)
    _check([row("w")], T0 + 25 * HOUR, forge=never)
    resolved = []
    tasks.check([row("w", pipeline="success")], ping=never, forge=never, judge=never,
                resolve=lambda key, why: resolved.append((key, why)), now=T0 + 26 * HOUR)
    assert resolved == [(f"@task:{t['id']}", "task done: CI green on octo/app#7 at abc123de")]


def test_movement_is_seen_every_tick_not_only_hourly(gl_home):
    t = tasks.add("x", done_when="ci_green", workspaces=["w"], now=T0)
    tasks.check([row("w")], ping=never, forge=never, judge=never, now=T0 + 60)
    tasks.check([row("w", pipeline="running")], ping=never, forge=never, judge=never, now=T0 + 20 * HOUR)  # not due: still seen
    tasks.check([row("w")], ping=never, forge=never, judge=never, now=T0 + 20 * HOUR + 600)
    got = tasks.show(t["id"])
    assert got["watch"]["moved_at"] == T0 + 20 * HOUR + 600 and got["history"][-1]["note"] == "moved: w at ci_green"
    ping = Pings()
    tasks.check([row("w")], ping=ping, forge=never, judge=never, now=T0 + 25 * HOUR)
    assert ping.calls == []  # not 24 h since it last moved


def test_merged_after_cleanup_closes_through_the_remembered_mr(gl_home):
    t = tasks.add("merge it", done_when="mr_merged", workspaces=["ws"], now=T0)
    tasks.check([row("ws", ref="#12")], ping=never, forge=never, judge=never, now=T0 + 60)
    assert tasks.show(t["id"])["watch"]["mr"] == "octo/app#12"
    seen = []

    def forge(*a):
        seen.append(a)
        return "merged", "2027-01-15T09:00:00Z"
    tasks.check([row("other")], ping=never, forge=forge, judge=never, now=T0 + 2 * HOUR)  # merged and cleaned up in one tick
    assert seen == [("mr", "octo/app", "12", "github")] and tasks.show(t["id"])["evidence"] == "octo/app#12 merged at 2027-01-15T09:00:00Z"


def test_issue_urls_and_unknown_forges(gl_home):
    gl = tasks.add("close it", done_when="issue_closed", issue="https://gitlab.com/grp/proj/-/issues/5", now=T0)
    unknown = tasks.add("close that", done_when="issue_closed", issue="grp/other#9", now=T0)
    seen = []

    def forge(*a):
        seen.append(a)
        return "closed"
    _check([], T0 + 60, forge=forge)
    assert seen == [("issue", "grp/proj", "5", "gitlab")]  # grp/other: no scanned row says its forge, so no guess
    assert tasks.show(gl["id"])["status"] == "done" and tasks.show(unknown["id"])["status"] == "open"


def test_races_with_the_cli(gl_home, monkeypatch):
    later = tasks.add("x", done_when="mr_merged", workspaces=["w"], now=T0)
    real = tasks.forge_evidence

    def user_postpones(task, *a):
        tasks.add_note(later["id"], "not before next week", next_check=T0 + 7 * 24 * HOUR, now=T0 + 30)
        return real(task, *a)
    monkeypatch.setattr(tasks, "forge_evidence", user_postpones)
    tasks.check([row("w")], ping=never, forge=lambda *a: None, judge=never, now=T0 + 60)
    assert tasks.show(later["id"])["next_check"] == T0 + 7 * 24 * HOUR  # the user's postpone stands
    monkeypatch.setattr(tasks, "forge_evidence", real)
    first = tasks.add("first", done_when="mr_merged", workspaces=["w"], now=T0)
    remind = tasks.add("remind", done_when="time:2027-01-15T09:00:00Z", now=T0)

    def drop_reminder(task, *a):
        if task["id"] == first["id"]:
            tasks.drop(remind["id"], reason="never mind", now=T0 + 30)
        return None
    monkeypatch.setattr(tasks, "forge_evidence", drop_reminder)
    ping = Pings()
    tasks.check([row("w")], ping=ping, forge=lambda *a: None, judge=never, now=T0 + 2 * HOUR)
    assert all("remind" not in c["text"] for c in ping.calls) and tasks.show(remind["id"])["status"] == "dropped"


def test_malformed_records_never_stop_a_micro_tick(gl_home):
    good = tasks.add("good", done_when="ci_green", workspaces=["b"], now=T0)
    raw = json.loads((gl_home / "tasks.json").read_text())
    raw["tasks"] += [{"id": "t-bad1", "status": "open", "links": "oops", "done_when": "ci_green"}, {"no": "id"}]
    (gl_home / "tasks.json").write_text(json.dumps(raw))
    b = row("b", pipeline="success")
    tasks.check([b], full=False, only=[b], ping=never, forge=never, judge=never, now=T0 + 60)
    assert tasks.show(good["id"])["status"] == "done"
    kept = json.loads((gl_home / "tasks.json").read_text())["tasks"]
    assert any(t.get("id") == "t-bad1" for t in kept)  # a task the watch can't check is still kept


def test_one_broken_task_never_stops_the_rest(gl_home, monkeypatch):
    bad = tasks.add("bad", done_when="ci_green", workspaces=["a"], now=T0)
    good = tasks.add("good", done_when="ci_green", workspaces=["b"], now=T0)
    real = tasks.linked_rows

    def flaky(task, rows):
        if task["id"] == bad["id"]:
            raise RuntimeError("boom")
        return real(task, rows)
    monkeypatch.setattr(tasks, "linked_rows", flaky)
    tasks.check([row("a"), row("b", pipeline="success")], ping=never, forge=never, judge=never, now=T0 + 60)
    assert tasks.show(good["id"])["status"] == "done" and tasks.show(bad["id"])["status"] == "open"


def test_diag_events_carry_no_task_text(gl_home):
    tasks.add("SECRET-TASK-TEXT", done_when="ci_green", workspaces=["secret-ws"], now=T0)
    _check([row("secret-ws")], T0 + 25 * HOUR, forge=never)
    tasks.check([row("secret-ws", pipeline="success")], ping=never, forge=never, judge=never, now=T0 + 26 * HOUR)
    events = [json.loads(x) for x in (gl_home / "diag" / "events.jsonl").read_text().splitlines()]
    task_ev = [e for e in events if e.get("kind") == "task"]
    assert [e["op"] for e in task_ev] == ["add", "stall", "close"]
    blob = json.dumps(events)
    assert "SECRET-TASK-TEXT" not in blob and "secret-ws" not in blob


def test_delivery_policy_and_known_kinds():
    assert autonomy.delivery_policy("task-stalled") == "desk" and autonomy.delivery_policy("task-due") == "banner"
    assert {"task-stalled", "task-due"} <= greenlight._KNOWN_PING_KINDS


def test_phase_tasks_wires_the_real_ping_and_survives_errors(gl_home, monkeypatch):
    seen = {}

    def fake_check(rows, **kw):
        seen.update(kw, rows=rows)
        return ["task t-1: closed (x)"]
    monkeypatch.setattr(tasks, "check", fake_check)
    peers, mine = [row("a"), row("b")], [row("a")]
    assert orchestrate.phase_tasks(peers, peers) == {"ok": True, "done": ["task t-1: closed (x)"]}
    assert seen["full"] is True and seen["only"] is None and seen["ping"] is greenlight.ping and seen["rows"] is peers
    assert seen["forge"] is orchestrate.task_forge_state and seen["judge"] is orchestrate.task_judge
    assert seen["resolve"] is greenlight.resolve
    orchestrate.phase_tasks(peers, mine, "/wt/a")
    assert seen["full"] is False and seen["only"] is mine
    monkeypatch.setattr(tasks, "check", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk")))
    assert orchestrate.phase_tasks(peers, peers) == {"ok": False, "error": "disk"}


@pytest.mark.parametrize(("forge_name", "kind", "payload", "want"), [
    ("github", "mr", {"state": "closed", "merged_at": "2027-01-01T00:00:00Z"}, ("merged", "2027-01-01T00:00:00Z")),
    ("github", "mr", {"state": "open", "merged_at": None}, "opened"),
    ("github", "issue", {"state": "closed"}, "closed"),
])
def test_task_forge_state_github(monkeypatch, forge_name, kind, payload, want):
    argv = []
    monkeypatch.setattr(greenlight, "run", lambda cmd, **kw: (argv.append(cmd), json.dumps(payload))[1])
    assert orchestrate.task_forge_state(kind, "octo/app", "5", forge_name) == want
    assert argv[0][:2] == ["gh", "api"] and argv[0][2] == f"repos/octo/app/{'pulls' if kind == 'mr' else 'issues'}/5"


def test_task_forge_state_gitlab_and_failure(monkeypatch):
    paths = []
    monkeypatch.setattr(greenlight, "gl", lambda path: (paths.append(path), {"state": "merged", "merged_at": "2027-01-02T03:04:05Z"})[1])
    assert orchestrate.task_forge_state("mr", "grp/proj", "3", "gitlab") == ("merged", "2027-01-02T03:04:05Z")
    monkeypatch.setattr(greenlight, "gl", lambda path: {"state": "opened"})
    assert orchestrate.task_forge_state("mr", "grp/proj", "3", "gitlab") == "opened"
    monkeypatch.setattr(greenlight, "gl", lambda path: {"state": "locked"})
    assert orchestrate.task_forge_state("mr", "grp/proj", "3", "gitlab") == "opened"
    assert paths == ["projects/grp%2Fproj/merge_requests/3"]
    monkeypatch.setattr(greenlight, "gl", lambda path: (_ for _ in ()).throw(RuntimeError("401")))
    assert orchestrate.task_forge_state("issue", "grp/proj", "3", "gitlab") is None


def test_closed_unmerged_mr_is_past_no_step(gl_home):
    t = tasks.add("verified", done_when="step_reached:verified", workspaces=["c"], now=T0)
    tasks.check([row("c", step="done", owner="done", state="closed")], full=False, ping=never, forge=never, judge=never, now=T0 + 60)
    assert tasks.show(t["id"])["status"] == "open"


def test_main_chat_answer_given_ignores_ping_answers(gl_home):
    t = tasks.add("ask me", done_when="answer_given", chat="main", now=T0)
    _answer("@cleanup:x", T0 + 100, answer="no")
    _check([], T0 + 200, forge=never)
    assert tasks.show(t["id"])["status"] == "open"


def test_qualified_mr_on_two_rows_and_gitlab_bang_refs(gl_home):
    t = tasks.add("ci", done_when="ci_green", mr="octo/app#7", now=T0)
    tasks.check([row("x", pipeline="success"), row("y", pipeline="success")], full=False, ping=never, forge=never, judge=never,
                now=T0 + 60)
    assert tasks.show(t["id"])["status"] == "done"
    g = tasks.add("merge", done_when="mr_merged", mr="octo/app!7", now=T0)
    seen = []
    _check([row("gh-row", ref="#1")], T0 + 120, forge=_lookups(seen, None))
    assert seen == [("mr", "octo/app", "7", "gitlab")] and tasks.show(g["id"])["status"] == "open"


def test_remembered_mr_keeps_its_forge(gl_home):
    t = tasks.add("merge", done_when="mr_merged", workspaces=["solo"], now=T0)
    tasks.check([row("solo", project="lone/repo", ref="#4")], ping=never, forge=never, judge=never, now=T0 + 60)
    seen = []
    _check([], T0 + 2 * HOUR, forge=_lookups(seen, "merged"))
    assert seen == [("mr", "lone/repo", "4", "github")] and tasks.show(t["id"])["status"] == "done"


def test_idle_then_overdue_is_one_ping(gl_home):
    t = tasks.add("x", done_when="ci_green", workspaces=["w"], due="2027-01-16T20:00:00Z", now=T0)  # due T0 + 36 h
    ping = Pings()
    for h in range(1, 60, 2):
        tasks.check([row("w")], ping=ping, forge=never, judge=never, now=T0 + h * HOUR)
    assert len(ping.calls) == 1 and "Nothing moved" in ping.calls[0]["text"], [c["text"][:40] for c in ping.calls]
    tasks.reopen(t["id"], now=T0 + 61 * HOUR)  # a reopen starts a new run: a fresh stall pings again
    for h in range(62, 90, 2):
        tasks.check([row("w")], ping=ping, forge=never, judge=never, now=T0 + h * HOUR)
    assert len(ping.calls) == 2, [c["text"][:40] for c in ping.calls]


def test_gone_only_when_every_folder_is_gone(gl_home, tmp_path):
    keep = tmp_path / "keep"
    keep.mkdir()
    t = tasks.add("x", done_when="mr_merged", workspaces=["/nowhere/a", str(keep)], now=T0)
    ping = Pings()
    tasks.check([row("other")], ping=ping, forge=lambda *a: None, judge=never, now=T0 + 60)
    assert ping.calls == [] and "gone_at" not in tasks.show(t["id"])["watch"]
    keep.rmdir()
    tasks.check([row("other")], ping=ping, forge=lambda *a: None, judge=never, now=T0 + 2 * HOUR)
    assert len(ping.calls) == 1 and ping.calls[0]["key"].endswith(":gone")


def test_postponed_or_reopened_meanwhile_is_left_for_the_next_tick(gl_home, monkeypatch):
    first = tasks.add("first", done_when="mr_merged", workspaces=["w"], now=T0)
    remind = tasks.add("remind", done_when="time:2027-01-15T09:00:00Z", now=T0)
    answer = tasks.add("answer", done_when="answer_given", workspaces=["w"], now=T0)
    decisions.asked("Which?\nOptions: a | b", "ping", key="/wt/w", ws=["/wt/w"], infer_ws=False)
    with decisions.book() as recs:
        for r in recs:
            r["answered"], r["answer"], r["worktree_id"] = T0 + 10, "a", "/wt/w"
    decisions.clear_cache()
    real = tasks.forge_evidence

    def meanwhile(task, *a):
        if task["id"] == first["id"]:
            tasks.add_note(remind["id"], "later", next_check=T0 + 9 * HOUR, now=T0 + 30)
            tasks.close(answer["id"], evidence="answered", now=T0 + 35)  # the user closes and reopens it mid-loop
            tasks.reopen(answer["id"], now=T0 + 40)
        return real(task, *a)
    monkeypatch.setattr(tasks, "forge_evidence", meanwhile)
    ping = Pings()
    tasks.check([row("w")], ping=ping, forge=lambda *a: None, judge=never, now=T0 + 2 * HOUR)
    assert ping.calls == [] and tasks.show(remind["id"])["status"] == "open"
    assert tasks.show(remind["id"])["next_check"] == T0 + 9 * HOUR
    assert tasks.show(answer["id"])["status"] == "open"  # the answer from before the reopen never closes the new run


def test_reopen_restarts_the_idle_clock_and_keeps_open_questions(gl_home):
    t = tasks.add("x", done_when="ci_green", workspaces=["w"], now=T0)
    ping = Pings()
    tasks.check([row("w")], ping=ping, forge=never, judge=never, now=T0 + 25 * HOUR)
    tasks.close(t["id"], evidence="user says done", now=T0 + 26 * HOUR)  # closed in chat: its question is still open
    tasks.reopen(t["id"], now=T0 + 120 * HOUR)
    tasks.check([row("w")], ping=ping, forge=never, judge=never, now=T0 + 121 * HOUR)
    assert len(ping.calls) == 1  # not "Nothing moved for 121 h" at once
    resolved = []
    tasks.check([row("w", pipeline="success")], ping=never, forge=never, judge=never,
                resolve=lambda k, why: resolved.append(k), now=T0 + 122 * HOUR)
    assert resolved == [f"@task:{t['id']}"]


def test_link_resolution_details(gl_home, monkeypatch):
    slash = tasks.add("slash", done_when="ci_green", workspaces=["/wt/fix/"], now=T0)
    branchy = tasks.add("by name", done_when="ci_green", workspaces=["feat"], now=T0)
    other_branch = row("zzz", pipeline="success") | {"branch": "feat"}  # an unrelated workspace on a branch called "feat"
    named = row("feat")
    tasks.check([row("fix", pipeline="success"), other_branch, named], full=False, ping=never, forge=never, judge=never, now=T0 + 60)
    assert tasks.show(slash["id"])["status"] == "done" and tasks.show(branchy["id"])["status"] == "open"
    bare = tasks.add("bare", done_when="ci_green", mr="#7", now=T0)
    tasks.check([row("p1", pipeline="success"), row("p2", pipeline="success")], full=False, ping=never, forge=never, judge=never,
                now=T0 + 120)
    assert tasks.show(bare["id"])["status"] == "done"  # two workspaces, one project: not ambiguous
    split = tasks.add("split", done_when="ci_green", mr="octo/app#7", now=T0)
    tasks.check([row("p1", pipeline="success"), row("p2", pipeline="failed")], full=False, ping=never, forge=never, judge=never,
                now=T0 + 180)
    assert tasks.show(split["id"])["status"] == "open"  # the rows on the MR disagree: not green yet


def test_removed_while_another_workspace_carries_its_mr(gl_home):
    t = tasks.add("x", done_when="workspace_removed", workspaces=["old"], mr="octo/app#7", now=T0)
    tasks.check([row("old")], full=False, ping=never, forge=never, judge=never, now=T0 + 60)
    tasks.check([row("new")], ping=never, forge=never, judge=never, now=T0 + 120)
    assert tasks.show(t["id"])["evidence"] == "workspace removed: old"


def test_remote_runtime_never_calls_a_workspace_gone(gl_home, monkeypatch):
    t = tasks.add("x", done_when="workspace_removed", workspaces=["/remote/only"], now=T0)
    monkeypatch.setenv("ORCA_ENVIRONMENT", "paired")
    _check([row("other")], T0 + 60)
    assert tasks.show(t["id"])["status"] == "open"


def test_answer_given_by_worktree_id_not_name_twin(gl_home):
    t = tasks.add("wait", done_when="answer_given", workspaces=["fix"], now=T0)  # linked by name; its row is /a/fix
    _answer("/b/fix", T0 + 100, answer="a", workspace="fix", worktree_id="/b/fix")
    a_row = row("fix") | {"id": "/a/fix", "path": "/a/fix"}
    _check([a_row], T0 + 200, forge=never)
    assert tasks.show(t["id"])["status"] == "open"


def test_remembered_forge_beats_a_namesake_and_explicit_links_remember_it(gl_home):
    t = tasks.add("merge", done_when="mr_merged", workspaces=["w"], mr="octo/app#7", now=T0)
    tasks.check([row("w")], ping=never, forge=never, judge=never, now=T0 + 60)
    assert tasks.show(t["id"])["watch"]["mr_forge"] == "github"
    seen = []
    namesake = row("gl") | {"forge": "gitlab", "mr": {"ref": "!1", "state": "opened"}}
    _check([namesake], T0 + 2 * HOUR, forge=_lookups(seen, "merged"))
    assert seen == [("mr", "octo/app", "7", "github")]


def test_reminder_has_its_own_key(gl_home):
    t = tasks.add("remind", done_when="time:2027-01-15T09:00:00Z", now=T0)
    ping = Pings()
    tasks.check([], ping=ping, forge=never, judge=never, now=T0 + HOUR)
    assert ping.calls[0]["key"] == f"@task:{t['id']}:due"


def test_answer_given_follows_its_workspace_off_the_scan(gl_home):
    t = tasks.add("wait", done_when="answer_given", workspaces=["/wt/api"], chat="c1", now=T0)
    tasks.check([row("api")], full=False, ping=never, forge=never, judge=never, now=T0 + 10)
    for q, wt, chat in (("Ship docs?\nOptions: y | n", "/wt/docs", "c1"), ("Hold api?\nOptions: hold | go", "/wt/api", None)):
        decisions.asked(q, "chat" if chat else "ping", key=wt, chat=chat, infer_ws=False)
    with decisions.book() as recs:
        for r in recs:
            r.update(answered=T0 + 100, answer="y" if r["key"] == "/wt/docs" else "hold", worktree_id=r["key"])
            if r["key"] == "/wt/docs":
                r["answered"] = T0 + 50  # the unrelated answer in its chat comes first
    decisions.clear_cache()
    _check([], T0 + 200, forge=never)  # api left the scan
    got = tasks.show(t["id"])
    assert got["status"] == "done" and got["evidence"].endswith(": hold"), got


def test_bare_mr_link_closes_through_the_project_it_was_seen_in(gl_home):
    t = tasks.add("merge", done_when="mr_merged", workspaces=["fix"], mr="!42", now=T0)
    tasks.check([row("fix", ref="!42", project="grp/app")], ping=never, forge=never, judge=never, now=T0 + 60)
    seen = []
    _check([row("other")], T0 + 2 * HOUR, forge=_lookups(seen, "merged"))
    assert seen == [("mr", "grp/app", "42", "gitlab")] and tasks.show(t["id"])["status"] == "done"


def test_a_gone_workspace_is_never_replaced_by_a_namesake_branch(gl_home):
    t = tasks.add("ci", done_when="ci_green", workspaces=["fix-ci"], now=T0)
    tasks.check([row("fix-ci")], full=False, ping=never, forge=never, judge=never, now=T0 + 60)
    impostor = row("zzz", pipeline="success", project="octo/other") | {"branch": "fix-ci"}
    tasks.check([impostor], full=False, ping=never, forge=never, judge=never, now=T0 + 120)
    assert tasks.show(t["id"])["status"] == "open"
    mine = tasks.add("parser", done_when="ci_green", workspaces=["parser"], now=T0)
    dev = row("dev", pipeline="failed") | {"branch": "parser"}
    parser = row("parser", pipeline="success")
    tasks.check([parser, dev], full=False, only=[dev], ping=never, forge=never, judge=never, now=T0 + 180)
    assert tasks.show(mine["id"])["next_check"] == mine["next_check"]  # dev's micro-tick never looks at parser's task


def test_reopen_after_a_first_check_close_and_manual_rejudge(gl_home):
    t = tasks.add("x", done_when="ci_green", workspaces=["w"], now=T0)
    tasks.check([row("w", pipeline="success")], full=False, ping=never, forge=never, judge=never, now=T0 + 60)
    assert tasks.show(t["id"])["status"] == "done" and "sig" in tasks.show(t["id"])["watch"]
    tasks.reopen(t["id"], now=T0 + 72 * HOUR)
    ping = Pings()
    tasks.check([row("w")], ping=ping, forge=never, judge=never, now=T0 + 72 * HOUR + 60)
    assert ping.calls == []
    m = tasks.add("tidy", done_when="manual", workspaces=["w"], now=T0)
    tasks.check([row("w")], ping=Pings(), forge=lambda *a: None, judge=lambda *a: {"value": True, "prob": 0.95},
                now=T0 + tasks.JUDGE_EVERY)
    assert tasks.show(m["id"])["status"] == "done"
    tasks.reopen(m["id"], note="still the index page", now=T0 + tasks.JUDGE_EVERY + 60)
    _check([row("w")], T0 + tasks.JUDGE_EVERY + 120)
    assert tasks.show(m["id"])["status"] == "open"  # no rejudge (and no cached yes) for a day after the reopen


def test_a_note_during_the_ping_keeps_its_bookkeeping(gl_home):
    t = tasks.add("x", done_when="ci_green", workspaces=["w"], now=T0)
    calls = []

    def ping(text, key, ws, kind):
        calls.append(key)
        tasks.add_note(t["id"], "looking into it", now=T0 + 25 * HOUR)
        return {"asked": "r"}
    tasks.check([row("w")], ping=ping, forge=never, judge=never, now=T0 + 25 * HOUR)
    got = tasks.show(t["id"])
    assert got["watch"]["stalled_at"] == T0 + 25 * HOUR and got["watch"]["asked"] == [f"@task:{t['id']}"]
    assert got["history"][-1]["note"] == "looking into it"
    tasks.check([row("w")], ping=ping, forge=never, judge=never, now=T0 + 51 * HOUR)
    assert len(calls) == 1


def test_bare_refs_keep_the_project_they_were_seen_in(gl_home):
    mr_only = tasks.add("merge", done_when="mr_merged", mr="#42", now=T0)
    tasks.check([row("a", ref="#42", project="acme/app")], full=False, ping=never, forge=never, judge=never, now=T0 + 60)
    other = row("o", ref="#42", project="acme/other", state="merged")
    tasks.check([other], full=False, ping=never, forge=never, judge=never, now=T0 + 120)
    assert tasks.show(mr_only["id"])["status"] == "open"  # acme/other#42 is not acme/app#42
    ci = tasks.add("ci", done_when="ci_green", workspaces=["fix"], mr="#7", now=T0)
    tasks.check([row("fix", ref="#7")], full=False, ping=never, forge=never, judge=never, now=T0 + 60)
    tasks.check([row("twin", ref="#7", pipeline="success")], full=False, ping=never, forge=never, judge=never, now=T0 + 120)
    assert tasks.show(ci["id"])["status"] == "done"  # fix left the scan; another workspace on octo/app#7 is green
    issue = tasks.add("issue", done_when="issue_closed", workspaces=["iss"], issue="#41", now=T0)
    seen = []

    def forge(*a):
        if a[0] == "mr":
            return None  # mr_only's own lookup (acme/app#42, the project it was seen in)
        seen.append(a)
        return "opened" if len(seen) == 1 else "closed"
    tasks.check([row("iss")], ping=never, forge=forge, judge=never, now=T0 + 60)
    _check([row("someone-else")], T0 + 2 * HOUR, forge=forge)
    assert seen == [("issue", "octo/app", "41", "github")] * 2 and tasks.show(issue["id"])["status"] == "done"


def test_mr_only_answer_given_matches_the_mr_not_the_chat(gl_home):
    t = tasks.add("approve?", done_when="answer_given", mr="acme/app#42", chat="main", now=T0)
    _answer(None, T0 + 100, question="Unrelated", answer="y")
    _answer("/wt/x", T0 + 150, repo="acme/app", mr="#42", answer="merge")
    _check([], T0 + 200, forge=never)
    got = tasks.show(t["id"])
    assert got["status"] == "done" and got["evidence"].endswith(": merge"), got


def test_github_pr_url_on_an_unscanned_repo_is_looked_up(gl_home):
    t = tasks.add("merge", done_when="mr_merged", links="https://github.com/acme/app/pull/42", now=T0)
    seen = []
    _check([], T0 + 60, forge=_lookups(seen, "merged"))
    assert seen == [("mr", "acme/app", "42", "github")] and tasks.show(t["id"])["status"] == "done"


def test_reopen_during_the_check_stands(gl_home, monkeypatch):
    t = tasks.add("x", done_when="mr_merged", workspaces=["w"], now=T0)
    _check([row("w")], T0 + 25 * HOUR)
    assert tasks.show(t["id"])["watch"]["stalled_at"]
    real = tasks.forge_evidence

    def reopen_meanwhile(task, *a):
        tasks.close(t["id"], evidence="user", now=T0 + 26 * HOUR)
        tasks.reopen(t["id"], now=T0 + 26 * HOUR)
        return real(task, *a)
    monkeypatch.setattr(tasks, "forge_evidence", reopen_meanwhile)
    _check([row("w")], T0 + 26 * HOUR + 60)
    w = tasks.show(t["id"])["watch"]
    assert "stalled_at" not in w and w["moved_at"] == T0 + 26 * HOUR


def test_movement_note_survives_a_cli_note(gl_home, monkeypatch):
    t = tasks.add("x", done_when="mr_merged", workspaces=["w"], now=T0)
    tasks.check([row("w")], ping=never, forge=lambda *a: None, judge=never, now=T0 + 60)
    real = tasks.forge_evidence

    def note_meanwhile(task, *a):
        tasks.add_note(t["id"], "cli note", now=T0 + 2 * HOUR)
        return real(task, *a)
    monkeypatch.setattr(tasks, "forge_evidence", note_meanwhile)
    _check([row("w", step="review")], T0 + 2 * HOUR + 60)
    notes = [h["note"] for h in tasks.show(t["id"])["history"]]
    assert notes[-2:] == ["cli note", "moved: w at review"], notes


def test_a_shared_name_is_not_pinned_by_scan_order(gl_home):
    t = tasks.add("x", done_when="workspace_removed", workspaces=["release"], now=T0)
    r1 = row("release", project="acme/one") | {"id": "/x/r1", "path": "/x/r1"}
    r2 = row("release", project="acme/two") | {"id": "/x/r2", "path": "/x/r2", "branch": "rel-two"}  # r1's branch is "release"
    tasks.check([r1, r2], full=False, ping=never, forge=never, judge=never, now=T0 + 60)
    assert "paths" not in tasks.show(t["id"])["watch"]


def test_bare_mr_with_two_workspaces_follows_the_one_carrying_it(gl_home):
    t = tasks.add("merge", done_when="mr_merged", workspaces=["web", "api"], mr="#42", now=T0)
    web, api = row("web", project="acme/web", ref="#1"), row("api", project="acme/api", ref="#42")
    tasks.check([web, api], full=False, ping=never, forge=never, judge=never, now=T0 + 60)
    w = tasks.show(t["id"])["watch"]
    assert w["mr"] == "acme/api#42" and w["project"] == "acme/api"
    impostor = row("other", project="acme/web", ref="#42", state="merged")
    tasks.check([web, api, impostor], full=False, ping=never, forge=never, judge=never, now=T0 + 120)
    assert tasks.show(t["id"])["status"] == "open"  # acme/web#42 merging is not acme/api#42


def test_answer_given_never_matches_a_shared_name(gl_home):
    t = tasks.add("wait", done_when="answer_given", workspaces=["release"], now=T0)
    r1 = row("release", project="acme/one") | {"id": "/x/r1", "path": "/x/r1", "branch": "r1"}
    r2 = row("release", project="acme/two") | {"id": "/x/r2", "path": "/x/r2", "branch": "r2"}
    _answer("/x/r2", T0 + 100, answer="y", workspace="release", worktree_id="/x/r2")
    tasks.check([r1, r2], full=False, ping=never, forge=never, judge=never, now=T0 + 200)
    assert tasks.show(t["id"])["status"] == "open"


def test_mr_only_answer_given_bare_ref_and_a_chat_record_naming_it(gl_home):
    bare = tasks.add("approve?", done_when="answer_given", mr="#42", now=T0)
    url = tasks.add("ok to merge?", done_when="answer_given", links="https://github.com/acme/app/pull/77", chat="main", now=T0)
    raw = tasks.add("ok?", done_when="answer_given", links="pr:https://github.com/acme/app/pull/78", chat="main", now=T0)
    assert tasks.show(raw["id"])["links"]["mr"].startswith("https://")  # stored as the URL
    _answer("/wt/x", T0 + 100, repo="acme/app", mr="#42", answer="y")
    _answer(None, T0 + 100, question="Is it ready to merge", repo="acme/app", mr="#77", answer="y")
    _answer(None, T0 + 100, question="And that one", repo="Acme/App", mr="#78", answer="y")
    _answer(None, T0 + 100, question="Is PR #88 ready", answer="y")
    _check([], T0 + 200)
    assert tasks.show(bare["id"])["status"] == "done"
    got = tasks.show(url["id"])
    assert got["status"] == "done" and got["evidence"].endswith(": y")
    assert tasks.show(raw["id"])["status"] == "done"
    text_only = tasks.add("other?", done_when="answer_given", links="https://github.com/acme/app/pull/88", chat="main", now=T0)
    _check([], T0 + 300)
    assert tasks.show(text_only["id"])["status"] == "open"  # only the question's text names #88


def test_gone_ask_once_even_when_a_row_carrying_its_mr_comes_and_goes(gl_home):
    t = tasks.add("x", done_when="mr_merged", workspaces=["fix"], mr="acme/app#42", now=T0)
    tasks.check([row("fix", project="acme/app", ref="#42")], full=False, ping=never, forge=never, judge=never, now=T0 + 60)
    ping = Pings()
    tasks.check([row("z")], ping=ping, forge=lambda *a: None, judge=never, now=T0 + 2 * HOUR)
    assert len(ping.calls) == 1
    carrier = row("twin", project="acme/app", ref="#42")
    tasks.check([carrier], ping=ping, forge=lambda *a: None, judge=never, now=T0 + 3 * HOUR + 60)
    tasks.check([row("z")], ping=ping, forge=lambda *a: None, judge=never, now=T0 + 30 * HOUR)
    assert len(ping.calls) == 1 and tasks.show(t["id"])["watch"]["gone_at"] == T0 + 2 * HOUR


def test_a_held_back_ping_is_retried_next_tick(gl_home, monkeypatch):
    t = tasks.add("x", done_when="mr_merged", workspaces=["w"], now=T0)
    real = tasks.forge_evidence
    noted = []

    def note_once(task, *a):
        if not noted:
            noted.append(1)
            tasks.add_note(t["id"], "cli", now=T0 + 25 * HOUR)
        return real(task, *a)
    monkeypatch.setattr(tasks, "forge_evidence", note_once)
    ping = Pings()
    tasks.check([row("w")], ping=ping, forge=lambda *a: None, judge=never, now=T0 + 25 * HOUR)
    assert ping.calls == [] and tasks.show(t["id"])["next_check"] <= T0 + 25 * HOUR
    tasks.check([row("w")], ping=ping, forge=lambda *a: None, judge=never, now=T0 + 25 * HOUR + 600)
    assert len(ping.calls) == 1


def test_bare_mr_answer_is_not_another_repos(gl_home):
    t = tasks.add("approve?", done_when="answer_given", mr="#42", now=T0)
    _answer("/wt/docs", T0 + 100, answer="y", repo="acme/docs", mr="#42")
    rows = [row("app", project="acme/app", ref="#42"), row("docs", project="acme/docs", ref="#42")]
    tasks.check(rows, full=False, ping=never, forge=never, judge=never, now=T0 + 200)
    assert tasks.show(t["id"])["status"] == "open"


def test_bare_issue_stays_in_the_project_first_looked_up(gl_home):
    t = tasks.add("bug", done_when="issue_closed", workspaces=["a", "b"], issue="#41", now=T0)
    a = row("a", project="acme/app") | {"mr": {}}
    b = row("b", project="acme/docs", ref="#9")
    seen = []
    _check([a, b], T0 + 60, forge=_lookups(seen, None))
    _check([b], T0 + 2 * HOUR, forge=_lookups(seen, None))
    _check([], T0 + 4 * HOUR, forge=_lookups(seen, None))
    assert {x[1] for x in seen if x[0] == "issue"} == {"acme/app"}, seen
    assert tasks.show(t["id"])["watch"]["issue_project"] == "acme/app"


def test_movement_at_a_due_check_still_moves_next_check_out(gl_home):
    t = tasks.add("bug", done_when="issue_closed", workspaces=["w"], issue="#41", now=T0)
    calls = []
    due = T0 + 60 + tasks.RECHECK
    for sha, now in (("a1", T0 + 60), ("b2", due), ("c3", due + 60), ("d4", due + 120)):  # it moves at the hourly check
        _check([row("w", sha=sha)], now, forge=_lookups(calls, None))
    assert len(calls) == 2 and tasks.show(t["id"])["next_check"] == due + tasks.RECHECK, calls


@pytest.mark.parametrize("question,record", [
    ("Should I retry the build in 15 minutes", {}),
    ("Should I merge PR #15", {}),
    ("Should I merge acme/app#15", {}),
    ("Is https://github.com/acme/app/pull/15 ready", {}),
    ("Should I give the pull request 15 more minutes for CI", {}),
    ("#15 is still in review. Should I merge #16", {}),
    ("Is #15 ready to ship", {"repo": "acme/docs", "mr": "#15"}),
    ("Should I merge PR #15 to unblock PR #16", {"repo": "acme/app", "mr": "#16"}),
])
def test_chat_answer_needs_the_recorded_repo_and_mr(gl_home, question, record):
    t = tasks.add("ok?", done_when="answer_given", mr="acme/app#15", chat="main", now=T0)
    _answer(None, T0 + 100, question=question, answer="y", **record)
    _check([row("w16", project="acme/app", ref="#16")] if record.get("mr") == "#16" else [], T0 + 200)
    assert tasks.show(t["id"])["status"] == "open"
    _answer(None, T0 + 300, question="Ready", repo="acme/app", mr="#15", answer="ship")
    _check([], T0 + 400)
    assert tasks.show(t["id"])["evidence"].endswith(": ship")


def test_bare_issue_after_its_repos_last_workspace_is_gone(gl_home):
    t = tasks.add("bug", done_when="issue_closed", workspaces=["w"], issue="#41", now=T0)
    local = row("w", project="app") | {"forge": None, "mr": {}}
    _check([local], T0 + 60, forge=never)  # no forge known: nothing pinned
    assert "issue_project" not in tasks.show(t["id"])["watch"]
    seen = []

    def forge(*a):
        seen.append(a)
        return "opened" if len(seen) == 1 else "closed"
    promoted = row("w", project="acme/app")
    _check([promoted], T0 + 2 * HOUR, forge=forge)
    _check([], T0 + 4 * HOUR, forge=forge)  # cleaned up: its forge is remembered
    assert seen == [("issue", "acme/app", "41", "github")] * 2 and tasks.show(t["id"])["status"] == "done"


def test_answer_matching_ignores_repo_case(gl_home):
    t = tasks.add("ok?", done_when="answer_given", links="https://github.com/Acme/App/pull/15", now=T0)
    _answer("/wt/x", T0 + 100, answer="y", repo="acme/app", mr="#15")
    _check([], T0 + 200)
    assert tasks.show(t["id"])["status"] == "done"


def test_a_projects_forge_is_dropped_when_its_project_changes(gl_home):
    t = tasks.add("bug", done_when="issue_closed", workspaces=["app", "gh"], issue="#41", now=T0)
    local = row("app", project="app") | {"forge": None, "mr": {}}
    gh = row("gh", project="acme/app", ref="#12")
    seen = []
    tasks.check([gh, local], full=False, ping=never, forge=never, judge=never, now=T0)  # micro: no lookup yet
    assert tasks.show(t["id"])["watch"]["project_forge"] == "github"
    for n in range(1, 4):
        _check([local], T0 + n * 2 * HOUR, forge=_lookups(seen, None))
    assert all(x[1] != "app" for x in seen), seen
    assert "project_forge" not in tasks.show(t["id"])["watch"]


def test_mr_only_answer_given_follows_the_recorded_mr_not_the_folder(gl_home):
    """An answer is about the MR it was recorded against: a reused folder now carrying another PR never lends it, and the
    PR's own answer counts from whatever folder carries it."""
    first = tasks.add("ok to merge 653?", done_when="answer_given", mr="acme/app#653", now=T0)
    second = tasks.add("ok to merge 659?", done_when="answer_given", mr="acme/app#659", now=T0)
    reused = row("x", project="acme/app", ref="#653")  # /wt/x answered for #659, then switched to #653
    _answer("/wt/x", T0 + 100, answer="y", worktree_id="/wt/x", repo="acme/app", mr="#659")
    tasks.check([reused], full=False, ping=Pings(), forge=lambda *a: None, judge=never, now=T0 + 200)
    assert tasks.show(first["id"])["status"] == "open"
    assert tasks.show(second["id"])["status"] == "done"
    moved = tasks.add("ok to merge 653 now?", done_when="answer_given", mr="acme/app#653", now=T0 + 300)
    _answer("/wt/elsewhere", T0 + 400, answer="ship", worktree_id="/wt/elsewhere", repo="acme/app", mr="#653")
    tasks.check([reused], full=False, ping=Pings(), forge=lambda *a: None, judge=never, now=T0 + 500)
    assert tasks.show(moved["id"])["evidence"].endswith(": ship")
    assert tasks.show(first["id"])["status"] == "done"  # the same PR's answer, from another folder


# #641 "Done: done_when holds ... close it with evidence": the evidence must be this task's own. A close on another
# PR's or project's row, forge or answer (same number, a namesake, another host, a stale or reused folder) is a wrong
# close, so each test below pins one way the evidence could belong to something else.


def test_equivalent_pr_links_see_the_same_green_ci(gl_home):
    """A ref in another case or a PR URL with a fragment is the same PR; a GitLab MR or another repo with the number isn't."""
    links = ["acme/app#653", "Acme/App#653", "https://github.com/acme/app/pull/653#discussion_r1",
             "https://GitHub.com/Acme/App/pull/653/files?w=1"]
    same = [tasks.add("ci", done_when="ci_green", mr=m, now=T0) for m in links]
    gitlab = tasks.add("ci", done_when="ci_green", mr="acme/app!653", now=T0)
    other = tasks.add("ci", done_when="ci_green", mr="Acme/Other#653", now=T0)
    green = row("x", project="acme/app", ref="#653", pipeline="success", sha="d24c7b88aa")
    tasks.check([green], full=False, ping=Pings(), forge=lambda *a: None, judge=never, now=T0 + 60)
    for t in same:
        got = tasks.show(t["id"])
        assert got["status"] == "done" and got["evidence"] == "CI green on acme/app#653 at d24c7b88", (t["links"], got)
    assert tasks.show(gitlab["id"])["status"] == "open" and tasks.show(other["id"])["status"] == "open"


def test_a_suppressed_reminder_keeps_tick_json_stdout_clean(gl_home, capsys):
    """Reopen a delivered reminder within the day: greenlight.ping skips it with a line that goes to stderr, not into
    orchestrate.py tick --json's stdout."""
    t = tasks.add("remind", done_when="time:2020-01-01T00:00:00Z", now=T0)
    assert orchestrate.phase_tasks([], [], None) == {"ok": True, "done": [f"task {t['id']}: reminded"]}
    capsys.readouterr()
    tasks.reopen(t["id"])
    assert orchestrate.phase_tasks([], [], None) == {"ok": True, "done": []}
    out = capsys.readouterr()
    assert out.out == "" and "skipped: situation " in out.err and "already asked (2x)" in out.err, out
    assert tasks.show(t["id"])["status"] == "open"


def test_pr_urls_keep_their_host_and_project(gl_home):
    """A gitlab.com URL is not a self-hosted GitLab's MR with that path, an unknown host's URL matches only itself, and a
    row whose web_url is stale (another project's) never stands for the project it no longer is."""
    corp = row("corp", project="team/app", ref="!9", pipeline="success") | {"forge": "gitlab"}
    corp["mr"]["web_url"] = "https://gitlab.corp.test/team/app/-/merge_requests/9"
    public = tasks.add("ci", done_when="ci_green", mr="https://gitlab.com/team/app/-/merge_requests/9", now=T0)
    own = tasks.add("ci", done_when="ci_green", mr="https://gitlab.corp.test/team/app/-/merge_requests/9", now=T0)
    odd = row("odd", project="x/y", ref="#7", pipeline="success")
    odd["mr"]["web_url"] = "https://forge.example/pr?id=7"
    other_id = tasks.add("ci", done_when="ci_green", mr="https://forge.example/pr?id=8", now=T0)
    tasks.check([corp, odd], full=False, ping=Pings(), forge=lambda *a: None, judge=never, now=T0 + 60)
    assert tasks.show(public["id"])["status"] == "open" and tasks.show(other_id["id"])["status"] == "open"
    assert tasks.show(own["id"])["status"] == "done"
    docs = row("docs", project="acme/docs", ref="#7")  # its web_url still says acme/app's PR 7
    docs["mr"]["web_url"] = "https://github.com/acme/app/pull/7"
    for link in ("acme/app#7", "https://github.com/acme/app/pull/7"):
        assert not tasks._mr_matches(docs, link, None), link
    ans = tasks.add("ok?", done_when="answer_given", mr="https://github.com/acme/app/pull/7", now=T0)
    _answer("/wt/docs", T0 + 100, answer="y", worktree_id="/wt/docs", repo="acme/docs", mr="#7")
    tasks.check([docs], full=False, ping=Pings(), forge=lambda *a: None, judge=never, now=T0 + 200)
    assert tasks.show(ans["id"])["status"] == "open"


def test_an_untimed_merge_lookup_keeps_the_schedule_and_asks_about_its_own_mr(gl_home):
    """The every-tick lookup for a merged row with no time is only that lookup: a postponed next_check, the stall ping and
    the hourly schedule stand. It asks about the MR that row carries, not the first one the watch remembered."""
    t = tasks.add("merge", done_when="mr_merged", workspaces=["api", "web"], now=T0)
    api, web = row("api", project="acme/api", ref="#7"), row("web", project="acme/web", ref="#8", state="merged")
    tasks.check([api, row("web", project="acme/web", ref="#8")], ping=never, forge=lambda *a: None, judge=never, now=T0 + 60)
    tasks.add_note(t["id"], "later", next_check=T0 + 7 * 24 * HOUR, now=T0 + 70)
    seen = []
    tasks.check([api, web], ping=never, forge=_lookups(seen, None), judge=never, now=T0 + 25 * HOUR)
    got = tasks.show(t["id"])
    assert seen == [("mr", "acme/web", "8", "github")] and got["status"] == "open"
    assert got["next_check"] == T0 + 7 * 24 * HOUR and "stalled_at" not in got["watch"]
    tasks.check([api, web], ping=never, forge=lambda *a: ("merged", "2027-01-15T07:59:00Z"), judge=never, now=T0 + 26 * HOUR)
    assert tasks.show(t["id"])["evidence"] == "acme/web#8 merged at 2027-01-15T07:59:00Z"


def test_a_pr_url_sees_every_row_carrying_its_pr(gl_home):
    """A row whose web_url went stale still carries its project's PR: a URL link must count its failed pipeline too."""
    t = tasks.add("ci", done_when="ci_green", mr="https://github.com/acme/docs/pull/7", now=T0)
    green = row("a", project="acme/docs", ref="#7", pipeline="success")
    stale = row("b", project="acme/docs", ref="#7", pipeline="failed")
    stale["mr"]["web_url"] = "https://github.com/acme/app/pull/7"
    tasks.check([green, stale], full=False, ping=Pings(), forge=lambda *a: None, judge=never, now=T0 + 60)
    assert tasks.show(t["id"])["status"] == "open"


def test_an_untimed_merge_is_looked_up_on_its_mrs_own_forge(gl_home):
    t = tasks.add("merge", done_when="mr_merged", workspaces=["w"], now=T0)
    carried = row("w", ref="!7", state="merged")  # a GitLab MR carried on a row the scan now says is GitHub's
    carried["mr"]["forge"] = "gitlab"
    seen = []
    tasks.check([carried], ping=never, forge=_lookups(seen, None), judge=never, now=T0 + 60)
    assert seen == [("mr", "octo/app", "7", "gitlab")] and tasks.show(t["id"])["status"] == "open"


def test_a_bare_mr_stays_in_the_project_and_forge_it_was_seen_in(gl_home):
    """A bare #42 linked with two workspaces is the #42 the watch first saw (acme/api's, on GitHub): another linked
    project's #42 merging, timed or not, or a GitLab !42 never closes it."""
    t = tasks.add("merge", done_when="mr_merged", workspaces=["api", "web"], mr="#42", now=T0)
    api = row("api", project="acme/api", ref="#42")
    tasks.check([api, row("web", project="acme/web", ref="#11")], ping=never, forge=lambda *a: None, judge=never, now=T0 + 60)
    assert tasks.show(t["id"])["watch"]["mr"] == "acme/api#42"
    timed = row("web", project="acme/web", ref="#42", state="merged")
    timed["mr"]["merged_at"] = "2027-01-15T07:00:00Z"
    untimed = row("web", project="acme/web", ref="#42", state="merged")
    seen = []
    for web in (timed, untimed):
        tasks.check([api, web], ping=never, forge=_lookups(seen, ("merged", "2027-01-15T07:00:00Z")),
                    judge=never, now=T0 + 120)
        assert tasks.show(t["id"])["status"] == "open", web
    assert seen == []
    lab = row("api", project="acme/api", ref="!42", state="merged") | {"forge": "gitlab"}
    lab["mr"]["merged_at"] = "2027-01-15T07:00:00Z"
    tasks.check([lab], full=False, ping=never, forge=lambda *a: None, judge=never, now=T0 + 180)
    assert tasks.show(t["id"])["status"] == "open"
    done = row("api", project="acme/api", ref="#42", state="merged")
    done["mr"]["merged_at"] = "2027-01-15T08:00:00Z"
    tasks.check([done, timed], ping=never, forge=lambda *a: None, judge=never, now=T0 + 240)
    assert tasks.show(t["id"])["evidence"] == "acme/api#42 merged at 2027-01-15T08:00:00Z"


def test_a_stale_forge_row_never_reports_a_merge(gl_home):
    """greenlight.stale_forge_row carries the last good scan's MR facts: a reused folder's old merged PR (with its merge
    time) must not close the task for the PR it carries now, nor pin it. The forge's answer decides instead."""
    t = tasks.add("merge", done_when="mr_merged", mr="https://github.com/acme/docs/pull/7", now=T0)
    stale = row("x", project="acme/docs", ref="#7", state="merged")
    stale["mr"].update(merged_at="2027-01-01T00:00:00Z", web_url="https://github.com/acme/app/pull/7")
    stale["_stale_forge"] = True
    seen = []
    tasks.check([stale], ping=never, forge=_lookups(seen, "opened"), judge=never, now=T0 + 60)
    got = tasks.show(t["id"])
    assert got["status"] == "open" and "mr" not in got["watch"], got
    assert seen == [("mr", "acme/docs", "7", "github")]
    untimed = dict(stale, mr=dict(stale["mr"], merged_at=None))
    ws = tasks.add("merge", done_when="mr_merged", workspaces=["x"], now=T0)
    tasks.check([untimed], ping=never, forge=never, judge=never, now=T0 + 60)
    assert tasks.show(ws["id"])["status"] == "open"
    tasks.check([stale], ping=never, forge=lambda *a: ("merged", "2027-01-15T07:00:00Z"), judge=never, now=T0 + 2 * HOUR)
    assert tasks.show(t["id"])["evidence"] == "https://github.com/acme/docs/pull/7 merged at 2027-01-15T07:00:00Z"
    # ci_green as before: a stale row's old failed pipeline still holds a green close back
    ci = tasks.add("ci", done_when="ci_green", mr="acme/docs#7", now=T0)
    failed = dict(stale, mr=dict(stale["mr"], state="opened", pipeline="failed", web_url="https://github.com/acme/docs/pull/7"))
    tasks.check([row("y", project="acme/docs", ref="#7", pipeline="success"), failed], full=False, ping=never,
                forge=lambda *a: None, judge=never, now=T0 + 3 * HOUR)
    assert tasks.show(ci["id"])["status"] == "open"



def test_step_reached_never_closes_on_a_stale_or_other_mr_row(gl_home):
    """A folder that carried another repo's merged #659 keeps that state over a forge outage (_stale_forge) while it now
    holds this repo's open #659; a workspace pinned to #659 that switched to a merged #653, or is mid-rebase with no MR:
    neither row's step is the task's."""
    mr_only = tasks.add("659 at merge", done_when="step_reached:merge", mr="acme/app#659", now=T0)
    ws_stale = tasks.add("deno at merge", done_when="step_reached:merge", workspaces=["deno"], now=T0)
    stale = row("deno", step="done", owner="done", state="merged", ref="#659", project="acme/app") | {"_stale_forge": True}
    stale["mr"]["merged_at"] = "2018-09-03T14:45:59Z"
    _check([stale], T0 + 60)
    assert tasks.show(mr_only["id"])["status"] == "open"
    assert tasks.show(ws_stale["id"])["status"] == "open"  # a workspace-only task never reads a stale row's step either
    pinned = tasks.add("659 ready", done_when="step_reached:ready", workspaces=["switch"], mr="#659", now=T0 + 100)
    rebasing = tasks.add("659 past conflicts", done_when="step_reached:no_conflicts", workspaces=["switch"],
                         mr="acme/app#659", now=T0 + 100)
    ws_only = tasks.add("switch at merge", done_when="step_reached:merge", workspaces=["switch"], now=T0 + 100)
    _check([row("switch", ref="#659", project="acme/app")], T0 + 160)
    _check([row("switch", step="no_conflicts", project="acme/app") | {"mr": {}}], T0 + 190)  # mid-rebase: no MR on the row
    assert tasks.show(rebasing["id"])["status"] == "open"
    other = row("switch", step="done", owner="done", state="merged", ref="#653", project="acme/app")
    other["mr"]["merged_at"] = "2027-01-15T07:00:00Z"
    _check([other], T0 + 220)
    assert tasks.show(pinned["id"])["status"] == "open"
    assert tasks.show(ws_only["id"])["status"] == "done"  # a workspace-only task follows whatever its workspace carries
    _check([row("switch", step="ready", ref="#659", project="acme/app")], T0 + 280)
    assert tasks.show(pinned["id"])["evidence"] == "switch reached ready"
    _check([row("deno", step="merge", ref="#659", project="acme/app")], T0 + 340)
    assert tasks.show(mr_only["id"])["evidence"] == "deno reached merge"
    assert tasks.show(ws_stale["id"])["evidence"] == "deno reached merge"


@pytest.mark.parametrize("pinned_first", [True, False])
@pytest.mark.parametrize("mr", ["acme/app#659", "#659", "https://github.com/acme/app/pull/659"])
def test_an_answer_about_another_pr_on_the_workspace_never_counts(gl_home, mr, pinned_first):
    """pinned_first: the watch saw the workspace carry #659 before it switched; else it only ever saw #653 there."""
    t = tasks.add("ok for 659?", done_when="answer_given", workspaces=["switch"], mr=mr, now=T0)
    switched = row("switch", ref="#653", project="acme/app")
    if pinned_first:
        _check([row("switch", ref="#659", project="acme/app")], T0 + 10)
    _answer("/wt/switch-653", T0 + 100, worktree_id="/wt/switch", repo="acme/app", mr="#653", answer="Yes")
    _answer("/wt/switch-docs", T0 + 101, worktree_id="/wt/switch", repo="acme/docs", mr="#659", answer="Docs")
    _check([switched], T0 + 200)
    assert tasks.show(t["id"])["status"] == "open"
    _answer("/wt/switch-659", T0 + 300, worktree_id="/wt/switch", repo="Acme/App", mr="#659", answer="Ship")
    _check([switched], T0 + 400)
    assert tasks.show(t["id"])["evidence"].endswith(": Ship")


def test_a_self_hosted_mr_link_holds_answers_to_its_number(gl_home):
    t = tasks.add("ok?", done_when="answer_given", workspaces=["w"],
                  mr="https://gitlab.corp.test/acme/app/-/merge_requests/659", now=T0)
    on_653 = row("w", ref="!653", project="acme/app")
    _answer("/wt/w-653", T0 + 100, worktree_id="/wt/w", repo="acme/app", mr="!653", answer="No")
    _check([on_653], T0 + 200)
    assert tasks.show(t["id"])["status"] == "open"
    _answer("/wt/w-659", T0 + 300, worktree_id="/wt/w", repo="acme/app", mr="!659", answer="Yes")
    _check([on_653], T0 + 400)
    assert tasks.show(t["id"])["evidence"].endswith(": Yes")


def test_a_grouped_answer_is_held_to_each_workspaces_own_mr(gl_home):
    """A grouped record's top level holds only what its workspaces share (a name, no MR): each one's own MR decides."""
    t = tasks.add("release ok?", done_when="answer_given", workspaces=["release"], mr="acme/app#659", now=T0)
    group = [{"workspace": "release", "worktree_id": "/wt/r1", "repo": "acme/app", "mr": "#653"},
             {"workspace": "release", "worktree_id": "/wt/r2", "repo": "acme/app", "mr": "#654"}]
    _answer("@group", T0 + 100, workspace="release", repo="acme/app", mr=None, workspaces=group, answer="Go")
    _check([], T0 + 200)
    assert tasks.show(t["id"])["status"] == "open"
    group[1]["mr"] = "#659"
    _answer("@group2", T0 + 300, workspace="release", repo="acme/app", mr=None, workspaces=group, answer="Go 659")
    _check([], T0 + 400)
    assert tasks.show(t["id"])["evidence"].endswith(": Go 659")


# #641 answer_given ("decisions.jsonl answers"): only an answer given after the task started counts, and a hand-edited
# or older ledger/decision record never closes a task or stops the tick.


def _ns(secs, frac_ns=0):
    return secs * 10**9 + frac_ns


def test_an_answer_in_the_second_the_task_started_counts_only_after_it(gl_home):
    _answer("/wt/a-early", T0, _ns(T0, 100_000_000), worktree_id="/wt/a", answer="Early")
    t = tasks.add("wait for a", done_when="answer_given", workspaces=["a"], now=T0 + 0.2)
    _check([row("a")], T0 + 1)
    assert tasks.show(t["id"])["status"] == "open"
    _answer("/wt/a-late", T0, _ns(T0, 500_000_000), worktree_id="/wt/a", answer="Yes")
    _check([row("a")], T0 + 2)
    assert tasks.show(t["id"])["evidence"].endswith(": Yes")
    # a reopen between two answers in one second: the later one counts, not the earlier
    tasks.reopen(t["id"], now=T0 + 100.5)
    _answer("/wt/a-b0", T0 + 100, _ns(T0 + 100, 200_000_000), worktree_id="/wt/a", answer="No")
    _answer("/wt/a-b1", T0 + 100, _ns(T0 + 100, 800_000_000), worktree_id="/wt/a", answer="Later")
    _check([row("a")], T0 + 101)
    assert tasks.show(t["id"])["evidence"].endswith(": Later")


def test_add_answer_and_a_quiet_reopen_within_one_second(gl_home):
    """A reopen of a still-active task adds no history note: its start still holds (watch.since_ns)."""
    t = tasks.add("wait for b", done_when="answer_given", workspaces=["b"], now=T0 + 0.1)
    _answer("/wt/b-0", T0, _ns(T0, 500_000_000), worktree_id="/wt/b", answer="Before")
    tasks.reopen(t["id"], now=T0 + 0.75)
    assert [h["note"] for h in tasks.show(t["id"])["history"]] == ["created"]
    _check([row("b")], T0 + 1)
    assert tasks.show(t["id"])["status"] == "open"
    _answer("/wt/b-1", T0, _ns(T0, 900_000_000), worktree_id="/wt/b", answer="After")
    _check([row("b")], T0 + 2)
    assert tasks.show(t["id"])["evidence"].endswith(": After")


def test_start_nanoseconds_are_exact_for_a_fractional_clock(gl_home):
    t = tasks.add("wait for c", done_when="answer_given", workspaces=["c"], now=T0 + 0.25)
    assert tasks.show(t["id"])["ts_ns"] == _ns(T0, 250_000_000)
    _answer("/wt/c-0", T0, _ns(T0, 250_000_000) - 1, worktree_id="/wt/c", answer="Just before")
    _check([row("c")], T0 + 1)
    assert tasks.show(t["id"])["status"] == "open"
    _answer("/wt/c-1", T0, _ns(T0, 250_000_000) + 1, worktree_id="/wt/c", answer="Just after")
    _check([row("c")], T0 + 2)
    assert tasks.show(t["id"])["evidence"].endswith(": Just after")


def test_legacy_and_malformed_answer_times(gl_home):
    """No answered_ns in the start second: unordered, skipped, and the next answer still counts; a fractional answered
    orders itself; an infinite one is no time and never stops the records after it."""
    t = tasks.add("wait for d", done_when="answer_given", workspaces=["d"], now=T0 + 0.5)
    _answer("/wt/d-legacy", T0, None, worktree_id="/wt/d", answer="Unordered")
    _answer("/wt/d-inf", float("inf"), None, worktree_id="/wt/d", answer="Never")
    _check([row("d")], T0 + 1)
    assert tasks.show(t["id"])["status"] == "open"
    _answer("/wt/d-frac", T0 + 0.75, None, worktree_id="/wt/d", answer="Fractional")
    _check([row("d")], T0 + 2)
    assert tasks.show(t["id"])["evidence"].endswith(": Fractional")
    early = tasks.add("wait for e", done_when="answer_given", workspaces=["e"], now=T0 + 10.5)
    _answer("/wt/e-frac", T0 + 10.25, None, worktree_id="/wt/e", answer="Earlier")
    _check([row("e")], T0 + 11)
    assert tasks.show(early["id"])["status"] == "open"


def test_real_clock_answer_right_after_add_closes(gl_home):
    """No pinned clock: decisions.settle's answered_ns orders an answer given in the second the task was added."""
    t = tasks.add("ok?", done_when="answer_given", mr="acme/app#659")
    rid = decisions.asked("Ok?\nOptions: Yes | No", "ping", key="/wt/q", infer_ws=False)
    with decisions.book() as recs:
        for r in recs:
            if r["id"] == rid:
                r.update(repo="acme/app", mr="#659")
                decisions.settle(r, "Yes", "inbox")
    decisions.clear_cache()
    rec = next(r for r in decisions.load() if r["id"] == rid)
    assert rec["answered_ns"] // 10**9 == rec["answered"] and rec["answered_ns"] > tasks.show(t["id"])["ts_ns"]
    _check([], rec["answered"] + 1)
    assert tasks.show(t["id"])["evidence"].endswith(": Yes")


def test_an_issue_ref_in_another_case_finds_a_scanned_projects_forge(gl_home):
    """No workspace link: only a scanned row spelled in another case tells the forge."""
    t = tasks.add("issue", done_when="issue_closed", issue="Acme/App#640", now=T0)
    seen: list = []
    _check([row("w", project="acme/app")], T0 + 10, forge=_lookups(seen))
    assert seen == [("issue", "Acme/App", "640", "github")]
    assert tasks.show(t["id"])["evidence"] == "issue Acme/App#640 closed"


@pytest.mark.parametrize("issue,first_state", [("ACME/app#640", "opened"), ("Acme/App#640", None)])
def test_an_issue_ref_in_another_case_keeps_its_remembered_forge(gl_home, issue, first_state):
    """Its workspace (GitHub acme/app) is gone; a GitLab project spelled Acme/App is scanned: the remembered forge wins."""
    t = tasks.add("issue", done_when="issue_closed", workspaces=["w"], issue=issue, now=T0)
    seen: list = []
    _check([row("w", project="acme/app")], T0, forge=_lookups(seen, first_state))
    assert tasks.show(t["id"])["watch"]["project_forge"] == "github"
    gitlab = row("gl", project="Acme/App", ref="!3") | {"forge": "gitlab"}
    _check([gitlab], T0 + 2 * HOUR, forge=_lookups(seen, "opened"))
    assert seen == [("issue", issue.split("#")[0], "640", "github")] * 2, seen
    assert tasks.show(t["id"])["status"] == "open"


def test_a_short_stall_reads_in_minutes_or_seconds(gl_home):
    tasks.add("quick", done_when="ci_green", workspaces=["q"], now=T0)
    tasks.add("quicker", done_when="ci_green", workspaces=["q"], now=T0 + 1172)
    with tasks._book() as recs:
        recs[0]["stall_after"], recs[1]["stall_after"] = 600, 30
    ping = Pings()
    tasks.check([row("q")], ping=ping, forge=lambda *a: None, judge=never, now=T0 + 1202)
    texts = {c["text"].split(". ")[0]: c["text"] for c in ping.calls}
    assert len(ping.calls) == 2, ping.calls
    assert [t["watch"].get("stalled_at") for t in tasks.list_tasks()] == [T0 + 1202, T0 + 1202]
    assert "Nothing moved for 20 min." in texts["Chief's task stalled: quick"], ping.calls
    assert "Nothing moved for 30 s." in texts["Chief's task stalled: quicker"], ping.calls


def test_a_start_without_nanoseconds_makes_its_second_unordered(gl_home):
    """A reopen note an older version wrote (no ts_ns) in the creation's second: which came first can't be told."""
    t = tasks.add("wait for f", done_when="answer_given", workspaces=["f"], now=T0 + 0.1)
    with tasks._book() as recs:
        recs[0]["history"].append({"ts": T0, "note": "reopened"})
    _answer("/wt/f-0", T0, _ns(T0, 500_000_000), worktree_id="/wt/f", answer="Same second")
    _check([row("f")], T0 + 1)
    assert tasks.show(t["id"])["status"] == "open"
    _answer("/wt/f-1", T0 + 1, _ns(T0 + 1, 0), worktree_id="/wt/f", answer="Next second")
    _check([row("f")], T0 + 2)
    assert tasks.show(t["id"])["evidence"].endswith(": Next second")


def test_a_seen_self_hosted_mr_keeps_its_project_and_kind(gl_home):
    """Once the watch saw the URL's MR on a workspace, its project counts: a reused folder's acme/docs!659 doesn't."""
    t = tasks.add("ok?", done_when="answer_given", workspaces=["w"],
                  mr="https://gitlab.corp.test/acme/app/-/merge_requests/659", now=T0)
    app = row("w", ref="!659", project="acme/app")
    app["mr"]["web_url"] = "https://gitlab.corp.test/acme/app/-/merge_requests/659"
    _check([app], T0 + 10)
    assert tasks.show(t["id"])["watch"]["mr"] == "acme/app!659"
    _answer("/wt/w-docs", T0 + 100, worktree_id="/wt/w", repo="acme/docs", mr="!659", answer="Docs")
    _check([row("w", ref="!659", project="acme/docs")], T0 + 200)
    assert tasks.show(t["id"])["status"] == "open"
    _answer("/wt/w-app", T0 + 300, worktree_id="/wt/w", repo="acme/app", mr="!659", answer="App")
    _check([row("w", ref="!659", project="acme/docs")], T0 + 400)
    assert tasks.show(t["id"])["evidence"].endswith(": App")


@pytest.mark.parametrize("url,ok,other,repo", [
    ("https://git.corp.test/acme/pull/2026-app/-/merge_requests/659", "!659", "#2026", "acme/pull/2026-app"),
    ("https://ghe.corp.test/acme/app/pull/659/files", "#659", "!659", "acme/app"),
    ("https://git.corp.test/pull/7/app/-/merge_requests/659", "!659", "#7", "pull/7/app"),
    ("https://git.corp.test/Acme/Pull/2026-app/merge_requests/659", "!659", "#2026", "acme/pull/2026-app"),
    ("https://ghe.corp.test/acme/app/pull/659.diff", "#659", "#653", "acme/app"),
])
def test_a_self_hosted_link_reads_its_last_mr_segment_and_kind(gl_home, url, ok, other, repo):
    """The URL's last MR segment is its number and kind, and the path before it its project (never seen on a row)."""
    t = tasks.add("ok?", done_when="answer_given", workspaces=["w"], mr=url, now=T0)
    _answer("/wt/w-other", T0 + 100, worktree_id="/wt/w", repo=repo, mr=other, answer="Other")
    _answer("/wt/w-repo", T0 + 150, worktree_id="/wt/w", repo="other/repo", mr=ok, answer="Other repo")
    _check([row("w", ref="#1", project=repo)], T0 + 200)
    assert tasks.show(t["id"])["status"] == "open"
    _answer("/wt/w-ok", T0 + 300, worktree_id="/wt/w", repo=repo, mr=ok, answer="Right")
    _check([row("w", ref="#1", project=repo)], T0 + 400)
    assert tasks.show(t["id"])["evidence"].endswith(": Right")


def test_a_url_mr_segment_must_end_at_its_number():
    assert tasks._url_mr("https://ghe.corp.test/team/pull/2026-app") is None
    assert tasks._url_mr("https://ghe.corp.test/team/app/pull/7.patch") == "#7"


def test_a_malformed_mr_link_still_gets_its_stall_ping(gl_home):
    t = tasks.add("ok?", done_when="answer_given", workspaces=["w"], mr="https://[bad/acme/app/pull/659", now=T0)
    ping = Pings()
    tasks.check([row("w")], ping=ping, forge=lambda *a: None, judge=never, now=T0 + 25 * HOUR)
    assert len(ping.calls) == 1 and tasks.show(t["id"])["watch"]["stalled_at"] == T0 + 25 * HOUR
    _answer("/wt/w-653", T0 + 26 * HOUR, worktree_id="/wt/w", repo="acme/app", mr="#653", answer="Other PR")
    _check([row("w")], T0 + 27 * HOUR)
    assert tasks.show(t["id"])["status"] == "open"  # a link it can't read lends it no other PR's answer


@pytest.mark.parametrize("order", [["web", "api"], ["api", "web"]])
def test_a_bare_mr_over_two_workspaces_accepts_either_project(gl_home, order):
    t = tasks.add("ok?", done_when="answer_given", workspaces=order, mr="!42", now=T0)
    web = row("web", ref="!1", project="acme/web") | {"forge": "gitlab"}
    api = row("api", ref="!2", project="acme/api") | {"forge": "gitlab"}
    _answer("/wt/api-x", T0 + 100, worktree_id="/wt/api", repo="acme/other", mr="!42", answer="Other repo")
    _check([web, api], T0 + 200)
    assert tasks.show(t["id"])["status"] == "open"
    _answer("/wt/api-42", T0 + 300, worktree_id="/wt/api", repo="acme/api", mr="!42", answer="Api")
    _check([web, api], T0 + 400)
    assert tasks.show(t["id"])["evidence"].endswith(": Api")


def test_a_creation_note_that_says_reopened_is_not_a_reopen(gl_home):
    t = tasks.add("wait for g", done_when="answer_given", workspaces=["g"], note="reopened the PR", now=T0 + 0.25)
    _answer("/wt/g-0", T0, _ns(T0, 750_000_000), worktree_id="/wt/g", answer="Same second")
    _check([row("g")], T0 + 1)
    assert tasks.show(t["id"])["evidence"].endswith(": Same second")


def test_malformed_record_times_never_count_or_stop_the_check(gl_home):
    """answered_ns disagreeing with answered: only the second is trusted; a huge int or a numeric string task ts."""
    t = tasks.add("wait for h", done_when="answer_given", workspaces=["h"], now=T0)
    _answer("/wt/h-mismatch", T0 - 60, _ns(T0 + 1), worktree_id="/wt/h", answer="Before")
    _answer("/wt/h-same", T0, _ns(T0 + 1), worktree_id="/wt/h", answer="Same second, later ns")
    _answer("/wt/h-huge", 10**309, None, worktree_id="/wt/h", answer="Huge")
    _check([row("h")], T0 + 2)
    assert tasks.show(t["id"])["status"] == "open"
    _answer("/wt/h-ok", T0 + 5, _ns(T0 + 5), worktree_id="/wt/h", answer="After")
    _check([row("h")], T0 + 6)
    assert tasks.show(t["id"])["evidence"].endswith(": After")
    s = tasks.add("wait for i", done_when="answer_given", workspaces=["i"], now=T0)
    with tasks._book() as recs:
        recs[-1]["ts"] = str(T0 + 100)
        recs[-1].pop("ts_ns", None)  # a whole-second add has none
    _answer("/wt/i-early", T0 + 50, None, worktree_id="/wt/i", answer="Early")
    _check([row("i")], T0 + 200)
    assert tasks.show(s["id"])["status"] == "open"


def test_an_invalid_reopen_time_changes_nothing(gl_home):
    t = tasks.add("x", done_when="manual", now=T0)
    tasks.close(t["id"], evidence="done", now=T0 + 1)
    with pytest.raises(ValueError):
        tasks.reopen(t["id"], now=float("nan"))
    assert tasks.show(t["id"])["status"] == "done" and tasks.show(t["id"])["evidence"] == "done"


def test_settle_records_exact_answer_nanoseconds(gl_home, monkeypatch):
    rid = decisions.asked("Ok?\nOptions: Yes | No", "ping", key="/wt/s", infer_ws=False)
    monkeypatch.setattr(decisions.time, "time", lambda: T0 + 0.25)
    with decisions.book() as recs:
        for r in recs:
            if r["id"] == rid:
                decisions.settle(r, "Yes", "inbox")
    rec = next(r for r in decisions.load() if r["id"] == rid)
    assert (rec["answered"], rec["answered_ns"]) == (T0, _ns(T0, 250_000_000))


def test_issue_forge_order_own_workspaces_then_exact_then_any_case(gl_home):
    """Its own (second) workspace's project in any case beats a scanned namesake spelled exactly; without one, a
    project spelled exactly beats one in another case."""
    own = tasks.add("issue", done_when="issue_closed", workspaces=["one", "w"], issue="Acme/App#640", now=T0)
    namesake = row("gl", project="Acme/App", ref="!3") | {"forge": "gitlab"}
    seen: list = []
    rows = [row("one", project="acme/one"), row("w", project="acme/app"), namesake]
    for now in (T0, T0 + 2 * HOUR):
        _check(rows, now, forge=_lookups(seen, "opened"))
    assert seen == [("issue", "Acme/App", "640", "github")] * 2
    assert tasks.show(own["id"])["status"] == "open"
    tasks.drop(own["id"], now=T0 + 2 * HOUR)
    tasks.add("issue", done_when="issue_closed", issue="Acme/App#641", now=T0 + 2 * HOUR)
    seen.clear()
    _check([row("lower", project="acme/app") | {"forge": "gitlab"}, row("exact", project="Acme/App")], T0 + 2 * HOUR + 1,
           forge=_lookups(seen, "opened"))
    assert seen == [("issue", "Acme/App", "641", "github")], seen


def test_a_numeric_string_answer_time_or_an_empty_answer_is_refused(gl_home):
    """A hand-edited string time, a null or blank answer, or a bool time never counts as an answer (nor crashes)."""
    t = tasks.add("wait for j", done_when="answer_given", workspaces=["j"], now=T0)
    _answer("/wt/j-str", str(T0 + 1), None, worktree_id="/wt/j", answer="As text")
    _answer("/wt/j-null", T0 + 2, None, worktree_id="/wt/j", answer=None)
    _answer("/wt/j-blank", T0 + 2, None, worktree_id="/wt/j", answer="  ")
    _answer("/wt/j-bool", True, None, worktree_id="/wt/j", answer="Bool")
    _check([row("j")], T0 + 3)
    assert tasks.show(t["id"])["status"] == "open"
    _answer("/wt/j-int", T0 + 4, None, worktree_id="/wt/j", answer="As int")
    _check([row("j")], T0 + 5)
    assert tasks.show(t["id"])["evidence"].endswith(": As int")


def test_an_issues_forge_holds_when_a_namesake_workspace_joins(gl_home):
    """A bare issue over ["gl", "gh"]: first only GitHub Acme/App is scanned; later GitLab acme/app (listed first) is too."""
    t = tasks.add("issue", done_when="issue_closed", workspaces=["gl", "gh"], issue="#640", now=T0)
    gh = row("gh", project="Acme/App")
    gl = row("gl", project="acme/app", ref="!3") | {"forge": "gitlab"}
    seen: list = []
    _check([gh], T0, forge=_lookups(seen, "opened"))
    _check([gl, gh], T0 + 2 * HOUR, forge=_lookups(seen, "opened"))
    _check([gl], T0 + 4 * HOUR, forge=_lookups(seen, "opened"))  # its GitHub workspace left: the forge it used holds
    assert seen == [("issue", "Acme/App", "640", "github")] * 3, seen
    assert tasks.show(t["id"])["status"] == "open"
    both = tasks.add("issue", done_when="issue_closed", workspaces=["gl", "gh"], issue="Acme/App#641", now=T0 + 5 * HOUR)
    seen.clear()
    _check([gl, gh], T0 + 5 * HOUR, forge=_lookups(seen, "opened"))  # its own workspaces: the exact spelling first
    assert ("issue", "Acme/App", "641", "github") in seen and tasks.show(both["id"])["status"] == "open", seen


def test_a_marker_issue_url_keeps_its_forge(gl_home):
    created = tasks.capture_reply("ok\n[task: watch | done when: issue_closed | links: gl, https://github.com/Acme/App/issues/640]",
                                  now=T0)
    assert created and created[0]["links"]["issue"] == "Acme/App#640"  # parse_links' form; the URL's forge rides in the watch
    assert created[0]["watch"] == {"issue_forge": {"project": "acme/app", "forge": "github"}}
    gl = row("gl", project="acme/app", ref="!3") | {"forge": "gitlab"}
    seen: list = []
    _check([gl, row("gh", project="Acme/App")], T0, forge=_lookups(seen, "opened"))
    assert seen == [("issue", "Acme/App", "640", "github")], seen


def test_an_unreadable_task_start_places_no_answer_after_it(gl_home):
    """A millisecond ts, a since_ns past any time, or a ts_ns from another second than its ts."""
    ms = tasks.add("ms", done_when="answer_given", workspaces=["k"], now=T0)
    odd = tasks.add("odd", done_when="answer_given", workspaces=["k"], now=T0)
    off = tasks.add("off", done_when="answer_given", workspaces=["k"], now=T0)
    with tasks._book() as recs:
        recs[0]["ts"], recs[0]["history"][0]["ts"] = T0 * 1000, T0 * 1000
        recs[0].pop("ts_ns", None)  # a whole-second add has none
        recs[1]["watch"] = {"since_ns": 10**40}
        recs[2]["ts_ns"] = (T0 - 1) * 10**9
    _answer("/wt/k-old", T0 - 60, None, worktree_id="/wt/k", answer="Old")
    _answer("/wt/k-same", T0, T0 * 10**9 + 1, worktree_id="/wt/k", answer="Same second")
    errors: list = []
    real = tasks.diag.event
    tasks.diag.event = lambda kind, **kw: (errors.append(kw) if kind == "dash_error" else None, real(kind, **kw))[1]
    try:
        _check([row("k")], T0 + 1)
    finally:
        tasks.diag.event = real
    assert [tasks.show(x["id"])["status"] for x in (ms, odd, off)] == ["open", "open", "open"]
    assert errors == []  # refused, not crashed


@pytest.mark.parametrize("history", [[None, {"ts": T0 + 200, "note": "reopened"}], [{"ts": T0 + 200, "note": "reopened"}]])
def test_a_legacy_reopen_counts_whatever_precedes_it(gl_home, history):
    t = tasks.add("wait for l", done_when="answer_given", workspaces=["l"], now=T0)
    with tasks._book() as recs:
        recs[0]["history"] = history
        recs[0].pop("ts_ns", None)  # a whole-second add has none
    _answer("/wt/l-150", T0 + 150, None, worktree_id="/wt/l", answer="Before the reopen")
    _check([row("l")], T0 + 300)
    assert tasks.show(t["id"])["status"] == "open"


def test_a_qualified_mr_link_beats_a_stale_watched_mr(gl_home):
    t = tasks.add("ok?", done_when="answer_given", workspaces=["m"], mr="acme/app#659", now=T0)
    with tasks._book() as recs:
        recs[0]["watch"] = {"mr": "acme/docs#659", "mr_forge": "github"}  # left by an older watcher
    _answer("/wt/m-docs", T0 + 100, worktree_id="/wt/m", repo="acme/docs", mr="#659", answer="Docs")
    _check([row("m", project="acme/docs", ref="#659")], T0 + 200)
    assert tasks.show(t["id"])["status"] == "open"


def test_a_bare_mr_is_held_to_its_forge_and_remembered_project(gl_home):
    """!42 is a GitLab MR: a GitHub workspace's project lends it nothing; off the scan (or on a projectless row) the
    project the watch remembered still holds."""
    t = tasks.add("ok?", done_when="answer_given", workspaces=["web", "api"], mr="!42", now=T0)
    web = row("web", ref="!1", project="acme/web") | {"forge": "gitlab"}
    api = row("api", ref="#2", project="acme/api")
    _answer("/wt/api-42", T0 + 100, worktree_id="/wt/api", repo="acme/api", mr="!42", forge="gitlab", answer="Api")
    _check([web, api], T0 + 200)
    assert tasks.show(t["id"])["status"] == "open"
    r = tasks.add("ok?", done_when="answer_given", workspaces=["n"], mr="#42", now=T0 + 300)
    _check([row("n", project="acme/app", ref="#1")], T0 + 310)
    _answer("/wt/n-docs", T0 + 400, worktree_id="/wt/n", repo="acme/docs", mr="#42", answer="Docs")
    _check([row("n", project=None) | {"mr": {}}], T0 + 500)
    _check([], T0 + 600)
    assert tasks.show(r["id"])["status"] == "open"
    _answer("/wt/n-app", T0 + 700, worktree_id="/wt/n", repo="acme/app", mr="#42", answer="App")
    _check([], T0 + 800)
    assert tasks.show(r["id"])["evidence"].endswith(": App")


def test_a_whole_second_start_orders_no_answer_in_its_second(gl_home):
    """A whole-second add records no ts_ns (nothing to add to ts): an answer in that second can't be placed after it."""
    t = tasks.add("wait for w", done_when="answer_given", workspaces=["w"], now=T0)
    assert "ts_ns" not in tasks.show(t["id"]) and "watch" not in tasks.show(t["id"])
    _answer("/wt/w-same", T0, _ns(T0, 900_000_000), worktree_id="/wt/w", answer="Same second")
    _check([row("w")], T0 + 1)
    assert tasks.show(t["id"])["status"] == "open"
    _answer("/wt/w-next", T0 + 1, _ns(T0 + 1, 1), worktree_id="/wt/w", answer="Next second")
    _check([row("w")], T0 + 2)
    assert tasks.show(t["id"])["evidence"].endswith(": Next second")


@pytest.mark.parametrize(("url", "forge", "project"), [
    ("https://github.com/Acme/App/issues/640", "github", "Acme/App"),
    ("https://gitlab.com/Acme/App/-/issues/640", "gitlab", "Acme/App"),
])
def test_an_issue_urls_forge_is_held_from_add(gl_home, url, forge, project):
    """links= with an issue URL: the link is parse_links' project#N, and the lookup goes to the URL's forge even when a
    namesake project on the other forge is the only one scanned."""
    t = tasks.add("issue", done_when="issue_closed", links=["gl", url], now=T0)
    assert t["links"]["issue"] == f"{project}#640"
    assert t["watch"] == {"issue_forge": {"project": project.lower(), "forge": forge}}
    other = "gitlab" if forge == "github" else "github"
    seen: list = []
    _check([row("gl", project=project.lower(), ref="!3") | {"forge": other}], T0, forge=_lookups(seen, "closed"))
    assert seen == [("issue", project, "640", forge)], seen
    assert tasks.show(t["id"])["evidence"] == f"issue {project}#640 closed"


def test_an_issue_url_forge_needs_the_url_that_named_it(gl_home):
    """A typed project#N, a dict link or an issue= URL kept as given holds no forge from add; nor does another issue's URL."""
    assert "watch" not in tasks.add("a", done_when="issue_closed", links="Acme/App#640", now=T0)
    assert "watch" not in tasks.add("b", done_when="issue_closed", links={"issue": "https://github.com/a/b/issues/1"}, now=T0)
    assert "watch" not in tasks.add("c", done_when="issue_closed", issue="https://github.com/a/b/issues/2", now=T0)
    d = tasks.add("d", done_when="issue_closed", links=["x/y#9", "https://github.com/a/b/issues/3"], now=T0)
    assert d["links"]["issue"] == "x/y#9" and "watch" not in d
    md = tasks.add("e", done_when="issue_closed", links="[issue](https://github.com/a/b/issues/4)", now=T0)
    assert md["links"]["issue"] == "a/b#4" and md["watch"]["issue_forge"] == {"project": "a/b", "forge": "github"}


# #641 "Done": the evidence's MR, project, forge and host must be the linked one's, live and after cleanup.


def test_an_unseen_self_hosted_url_holds_answers_to_its_own_project(gl_home, tmp_path):
    """A task linked to git.example.org/acme/app/pull/673 (never seen on a row) holds answers to its URL's project:
    an answer about the linked folder naming other/repo#673 is not done_when holding."""
    gone = str(tmp_path / "absent")
    t = tasks.add("ok?", done_when="answer_given", workspaces=[gone], mr="https://git.example.org/acme/app/pull/673", now=T0)
    _answer("/wt/x-other", T0 + 100, worktree_id=gone, repo="other/repo", mr="#673", answer="Other repo")
    _answer("/wt/x-norepo", T0 + 110, worktree_id=gone, mr="#673", answer="No repo")
    _check([], T0 + 200)
    assert tasks.show(t["id"])["status"] == "open"
    _answer("/wt/x-app", T0 + 300, worktree_id=gone, repo="acme/app", mr="#673", answer="App")
    _check([], T0 + 400)
    assert tasks.show(t["id"])["evidence"].endswith(": App")
    assert tasks._url_project("https://[bad/x/pull/1") is None and tasks._url_project("https://h.test/pull/1") is None


@pytest.mark.parametrize("source", ["gitlab", "stale"])
def test_bare_github_ref_rejects_untrusted_workspace_project(gl_home, source):
    """Neither a GitLab workspace nor a failed GitHub scan establishes the project for #673."""
    if source == "gitlab":
        linked = row("w", ref="!659", project="acme/app") | {"forge": "gitlab"}
        linked["mr"]["web_url"] = "https://gitlab.com/acme/app/-/merge_requests/659"
    else:
        linked = row("w", ref="#1", project="acme/app") | {"_stale_forge": True}
    ids = [tasks.add(dw, done_when=dw, workspaces=["w"], mr="#673", now=T0)["id"]
           for dw in ("ci_green", "mr_merged", "answer_given")]
    _check([linked], T0 + 60, forge=never)
    if source == "stale":
        assert tasks.show(ids[1])["watch"]["project_stale"] is True
    other = row("other", ref="#673", project="acme/app", state="merged", pipeline="success")
    other["mr"]["merged_at"] = "2027-01-01T00:00:00Z"
    _answer("/wt/w-673", T0 + 100, worktree_id="/wt/w", repo="acme/app", mr="#673", answer="Yes")
    # A live GitLab workspace cannot authorize GitHub evidence. After cleanup neither source can.
    live = [linked, other] if source == "gitlab" else [linked]
    for rows, elapsed in [([linked], 110), (live, 120), ([other], 2 * HOUR), ([], 4 * HOUR)]:
        _check(rows, T0 + elapsed, forge=never)
        assert [tasks.show(i)["status"] for i in ids] == ["open"] * 3
    assert tasks.linked_rows(tasks.show(ids[0]), [other])[0] == []


@pytest.mark.parametrize("link", ["CBarraford/Greenlight#673", "cbarraford/greenlight#673"])
def test_a_qualified_ref_never_matches_a_self_hosted_row(gl_home, link):
    """A git.example.org row with the same project path and #673 is not a qualified (github.com) ref's evidence for
    its CI, step and merge tasks; the github.com row is."""
    def on(host, **kw):
        r = row("w", ref="#673", project="cbarraford/greenlight", **kw)
        r["mr"]["web_url"] = f"https://{host}/cbarraford/greenlight/pull/673"
        r["mr"]["merged_at"] = "2027-01-01T00:00:00Z"
        return r
    self_hosted = on("git.example.org", step="merge", state="merged", pipeline="success")
    ids = [tasks.add(dw, done_when=dw, mr=link, now=T0)["id"] for dw in ("ci_green", "step_reached:merge", "mr_merged")]
    _check([self_hosted], T0 + 60)
    assert [tasks.show(i)["status"] for i in ids] == ["open"] * 3
    _check([on("github.com", step="merge", state="merged", pipeline="success")], T0 + 120)
    assert [tasks.show(i)["status"] for i in ids] == ["done"] * 3
    no_url = row("n", ref="!5", project="a/b") | {"forge": "gitlab"}
    no_url["mr"]["web_url"] = ""
    assert tasks._mr_matches(no_url, "a/b!5", None) and not tasks._mr_matches(no_url | {"forge": "github"}, "a/b!5", None)
    no_url.pop("forge")
    no_url["mr"]["forge"] = "gitlab"  # the MR's own forge, when the row has none
    assert tasks._mr_matches(no_url, "a/b!5", None)
    assert tasks._url_project("https://ghe.example/acme/-/pull/673") == "acme/-"  # '/-/' is GitLab's separator only
    assert tasks._url_project("https://gl.example/acme/app/-/merge_requests/673") == "acme/app"


def test_a_bare_ref_seen_on_a_self_hosted_row_keeps_following_it(gl_home):
    """The watch pins a bare !9 it saw on a self-hosted GitLab row as team/app!9: that pin still finds the row (the
    public-host check is for refs the user qualified, not the watch's own)."""
    corp = row("corp", project="team/app", ref="!9") | {"forge": "gitlab"}
    corp["mr"]["web_url"] = "https://gitlab.corp.test/team/app/-/merge_requests/9"
    t = tasks.add("ci", done_when="ci_green", mr="!9", now=T0)
    _check([corp], T0 + 60)
    assert tasks.show(t["id"])["watch"]["mr"] == "team/app!9" and tasks.show(t["id"])["status"] == "open"
    corp["mr"]["pipeline"] = "success"
    _check([corp], T0 + 120)
    assert tasks.show(t["id"])["evidence"] == "CI green on team/app!9 at abc123de"


def test_a_bare_ref_remembers_a_project_on_its_own_forge(gl_home):
    """Over ["gl", "gh"] (neither carrying #673) the watch remembers the fresh row on the ref's forge (GitHub
    acme/app), so its forge lookup still runs after cleanup."""
    gl = row("gl", ref="!1", project="acme/docs") | {"forge": "gitlab"}
    gh = row("gh", ref="#2", project="acme/app")
    t = tasks.add("merge", done_when="mr_merged", workspaces=["gl", "gh"], mr="#673", now=T0)
    seen: list = []
    _check([gl, gh], T0 + 60, forge=_lookups(seen, None))
    assert seen == [("mr", "acme/app", "673", "github")]
    assert tasks.show(t["id"])["watch"]["project"] == "acme/app"
    _check([], T0 + 2 * HOUR, forge=_lookups(seen, ("merged", "2027-01-01T00:00:00Z")))
    assert seen[-1] == ("mr", "acme/app", "673", "github") and tasks.show(t["id"])["status"] == "done"


@pytest.mark.parametrize("first_answer", [None, "skip"])
def test_an_issue_still_looks_up_a_stale_workspaces_project_after_it_leaves(gl_home, first_answer):
    """A stale row's project and forge come from its git remote (only its MR is the last good scan's), so an issue
    keeps them after the row leaves: a first lookup with no answer, or a row seen only between checks."""
    stale = row("st", project="acme/app") | {"_stale_forge": True}
    t = tasks.add("issue", done_when="issue_closed", workspaces=["st"], issue="#41", now=T0)
    seen: list = []
    if first_answer is None:
        _check([stale], T0 + 60, forge=_lookups(seen, None))
    else:
        _check([], T0 + 60, forge=_lookups(seen, None))
        _check([stale], T0 + 120, forge=never)  # not due: only its watch moves
    _check([], T0 + 2 * HOUR, forge=_lookups(seen, "closed"))
    assert seen[-1] == ("issue", "acme/app", "41", "github") and tasks.show(t["id"])["status"] == "done"



def test_a_stale_tick_never_downgrades_a_project_a_fresh_row_showed(gl_home):
    """Fresh `k` in acme/app, then `k` stale, then cleanup: the bare #673's GitHub lookup in acme/app still runs and
    closes the task (a stale tick doesn't mark the project project_stale for good)."""
    seen: list = []
    t = tasks.add("merge", done_when="mr_merged", workspaces=["k"], mr="#673", now=T0)
    _check([row("k", ref="#1", project="acme/app")], T0 + 60, forge=_lookups(seen, None))
    assert seen == [("mr", "acme/app", "673", "github")]
    _check([row("k", ref="#1", project="acme/app") | {"_stale_forge": True}], T0 + 120, forge=never)
    assert not tasks.show(t["id"])["watch"].get("project_stale")
    _check([], T0 + 2 * HOUR, forge=_lookups(seen, ("merged", "2027-01-01T00:00:00Z")))
    assert seen[-1] == ("mr", "acme/app", "673", "github") and tasks.show(t["id"])["status"] == "done"


def test_an_issue_task_remembers_its_first_row_not_its_mr_links_forge(gl_home):
    """An issue_closed task that also links a bare #673, over GitLab acme/docs and GitHub acme/app, remembers what an
    immediate lookup would pick (the first row), not the MR link's GitHub preference."""
    gl = row("gl", ref="!1", project="acme/docs") | {"forge": "gitlab"}
    t = tasks.add("issue", done_when="issue_closed", workspaces=["gl", "gh"], mr="#673", issue="#41", now=T0)
    with tasks._book() as recs:
        recs[tasks._find_index(recs, t["id"])]["next_check"] = T0 + HOUR  # scanned only between checks
    _check([gl, row("gh", ref="#1", project="acme/app")], T0 + 60, forge=never)
    assert tasks.show(t["id"])["watch"]["project"] == "acme/docs"
    seen: list = []
    _check([], T0 + 2 * HOUR, forge=_lookups(seen, None))
    assert seen == [("issue", "acme/docs", "41", "gitlab")]


def test_a_stale_row_naming_another_project_replaces_the_fresh_one(gl_home):
    """`x` fresh on GitHub a/app, then stale on GitLab b/app (its remote changed), then gone: the issue's retry looks
    up GitLab b/app, never GitHub b/app (a namesake another workspace shows later)."""
    t = tasks.add("issue", done_when="issue_closed", workspaces=["x"], issue="#41", now=T0)
    with tasks._book() as recs:
        recs[tasks._find_index(recs, t["id"])]["next_check"] = T0 + HOUR  # scanned only between checks
    _check([row("x", project="a/app")], T0 + 60, forge=never)
    _check([row("x", project="b/app") | {"forge": "gitlab", "_stale_forge": True}], T0 + 120, forge=never)
    w = tasks.show(t["id"])["watch"]
    assert (w["project"], w["project_forge"], w["project_stale"]) == ("b/app", "gitlab", True)
    seen: list = []
    _check([row("y", project="b/app")], T0 + 2 * HOUR, forge=_lookups(seen, None))
    assert seen == [("issue", "b/app", "41", "gitlab")]


def test_a_bare_ref_seen_on_a_self_hosted_row_keeps_its_host(gl_home, tmp_path):
    """Bare #673 seen on a self-hosted git.internal.test row: the watch keeps the host it saw. After its workspace
    leaves, no github.com lookup or github.com row for the same project closes it: only that host's row speaks for it."""
    folder = tmp_path / "corp"
    folder.mkdir()

    def on(host, **kw):
        r = row("corp", ref="#673", project="cbarraford/greenlight", **kw) | {"path": str(folder), "id": str(folder)}
        r["mr"]["web_url"] = f"https://{host}/cbarraford/greenlight/pull/673"
        return r
    ci = tasks.add("ci", done_when="ci_green", mr="#673", now=T0)
    merge = tasks.add("merge", done_when="mr_merged", workspaces=[str(folder)], mr="#673", now=T0)
    _check([on("git.internal.test")], T0 + 60, forge=never)
    assert tasks.show(ci["id"])["watch"]["mr_host"] == "git.internal.test"
    _check([on("github.com", pipeline="success")], T0 + 120, forge=never)  # the public namesake's CI: not it
    assert tasks.show(ci["id"])["status"] == "open"
    _check([on("git.internal.test", pipeline="success")], T0 + 180, forge=never)
    assert tasks.show(ci["id"])["status"] == "done"
    folder.rmdir()
    _check([], T0 + 2 * HOUR, forge=never)  # gone: no lookup on github.com stands in for git.internal.test
    assert tasks.show(merge["id"])["status"] == "open"
    public = on("github.com", state="merged") | {"id": "/wt/public", "path": "/wt/public", "name": "public"}
    public["mr"]["merged_at"] = "2027-01-01T00:00:00Z"
    _check([public], T0 + 2 * HOUR + 30, forge=never)
    assert tasks.show(merge["id"])["status"] == "open"
    corp = on("git.internal.test", state="merged")  # merged with no merge time: no github.com lookup for it either
    _check([corp], T0 + 2 * HOUR + 60, forge=never)
    assert tasks.show(merge["id"])["status"] == "open"
    corp["mr"]["merged_at"] = "2027-01-01T00:00:00Z"  # its own host's merged row still closes it
    _check([corp], T0 + 3 * HOUR, forge=never)
    assert tasks.show(merge["id"])["status"] == "done"


@pytest.mark.parametrize("removed", [False, True])
def test_an_answer_without_an_mr_from_another_repo_is_not_the_tasks(gl_home, removed):
    """answer_given linked to org/x#4 and workspace peer: an answer about peer's worktree whose repo is
    completely/different (same forge, no MR) isn't it. A record naming another repo or forge isn't; one naming the
    pinned repo with no MR, or no repo at all, still is."""
    peer = row("peer", ref="#4", project="org/x")
    t = tasks.add("ok?", done_when="answer_given", workspaces=["peer"], mr="org/x#4", now=T0)
    _check([peer], T0 + 60)
    rows = [] if removed else [peer]
    _answer("/wt/peer-other", T0 + 100, worktree_id="/wt/peer", repo="completely/different", forge="github", answer="Other")
    _answer("/wt/peer-gl", T0 + 110, worktree_id="/wt/peer", repo="org/x", forge="gitlab", answer="GitLab namesake")
    _check(rows, T0 + 200)
    assert tasks.show(t["id"])["status"] == "open"
    _answer("/wt/peer-own", T0 + 300, worktree_id="/wt/peer", repo="org/x", forge="github", answer="Own")
    _check(rows, T0 + 400)
    assert tasks.show(t["id"])["evidence"].endswith(": Own")
    assert not tasks._names_other_mr({"worktree_id": "/wt/peer"}, ({"org/x"}, "#4"))  # a record with no repo: legacy


def test_a_host_pinned_bare_ref_still_needs_every_rows_ci(gl_home):
    """With the watch pinned to github.com, a second org/x#7 row with no web_url and failed CI still holds ci_green
    back (it isn't dropped as off-host), and alone it closes no merge."""
    t = tasks.add("ci", done_when="ci_green", mr="#7", now=T0)
    m = tasks.add("merge", done_when="mr_merged", mr="#7", now=T0)
    _check([row("a", project="org/x")], T0 + 60)
    assert tasks.show(t["id"])["watch"]["mr_host"] == "github.com"
    b = row("b", project="org/x", pipeline="failed", state="merged")
    b["mr"]["web_url"], b["mr"]["merged_at"] = "", "2027-01-01T00:00:00Z"
    _check([b, row("a", project="org/x", pipeline="success")], T0 + 120)
    assert tasks.show(t["id"])["status"] == "open" and tasks.show(m["id"])["status"] == "open"


def test_a_hostless_row_neither_unpins_nor_alone_closes_a_self_hosted_ref(gl_home):
    """A hostless org/x#7 listed before the git.internal.test one leaves mr_host set (no github.com lookup closes it
    after cleanup), and a hostless row with green CI alone closes no host-pinned task."""
    def corp(**kw):
        r = row("corp", ref="#7", project="org/x", **kw)
        r["mr"]["web_url"] = "https://git.internal.test/org/x/pull/7"
        return r
    bare = row("bare", ref="#7", project="org/x")
    bare["mr"]["web_url"] = ""
    t = tasks.add("merge", done_when="mr_merged", mr="#7", now=T0)
    c = tasks.add("ci", done_when="ci_green", mr="#7", now=T0)
    _check([bare, corp()], T0 + 60, forge=never)
    assert tasks.show(t["id"])["watch"]["mr_host"] == "git.internal.test"
    _check([], T0 + 2 * HOUR, forge=never)
    assert tasks.show(t["id"])["status"] == "open"
    bare["mr"]["pipeline"] = "success"
    _check([bare], T0 + 2 * HOUR + 60, forge=never)
    assert tasks.show(c["id"])["status"] == "open"
    _check([bare, corp(pipeline="success")], T0 + 2 * HOUR + 120, forge=never)
    assert tasks.show(c["id"])["status"] == "done"


@pytest.mark.parametrize("forge,ref,path", [("github", "#684", "pull/684"), ("gitlab", "!684", "-/merge_requests/684")])
@pytest.mark.parametrize("grouped", [False, True])
def test_answer_keeps_the_host_after_workspace_cleanup(gl_home, forge, ref, path, grouped):
    reused = row("reused", ref=ref) | {"forge": forge}
    private = f"https://internal.example/octo/app/{path}"
    public = f"https://{forge}.com/octo/app/{path}"
    other = row("other", ref=ref) | {"forge": forge}
    other["mr"]["web_url"] = f"https://www.internal.example/octo/app/{path}"
    linked = [reused["id"]]
    targets = [tasks.add("approve?", done_when="answer_given", mr=mr, workspaces=ws)
               for mr in (private, public) for ws in (linked, [])]

    qualified = tasks.add("approve?", done_when="answer_given", mr=f"octo/app{ref}")
    replies = [(public, "Yes"), (private, "No")]
    for url, answer in (replies if grouped else reversed(replies)):
        reused["mr"]["web_url"] = url
        rows = [reused, other] if grouped else [reused]
        (gl_home / "last.json").write_text(json.dumps({"rows": rows}))
        greenlight.ping(f"Proceed on {answer}?\nOptions: Yes | No", key=f"@probe-{answer}", ws=[r["name"] for r in rows], kind="custom")
        decisions.deliver(f'(Replying to your question: "Proceed on {answer}?")\n{answer}')
        (gl_home / "last.json").unlink()
        _check([], decisions.load()[-1]["ts"] + 5)
        if grouped and answer == "Yes":
            assert [tasks.show(t["id"])["status"] for t in targets] == ["open", "open", "done", "done"]
        if not grouped and answer == "No":
            assert [tasks.show(t["id"])["status"] for t in targets] == ["done", "done", "open", "open"]
            assert tasks.show(qualified["id"])["status"] == "open"
    assert tasks.show(qualified["id"])["evidence"].endswith(": Yes")
    assert [tasks.show(t["id"])["evidence"].split(": ")[-1] for t in targets] == ["No", "No", "Yes", "Yes"]


def test_answer_uses_the_watched_host_for_a_bare_ref(gl_home):
    t = tasks.add("approve?", done_when="answer_given", mr="#7", workspaces=["reused"], now=T0)
    r = row("reused")
    r["mr"]["web_url"] = "https://internal.example/octo/app/pull/7"
    _check([r], T0 + 1)
    for i, host in enumerate(["github.com", "", "www.internal.example", "internal.example"], 1):
        _answer(f"@reply-{i}", T0 + i * 10, worktree_id=r["id"], repo="octo/app", mr="#7", mr_host=host, answer="Yes")
        _check([], T0 + i * 10 + 1)
        assert tasks.show(t["id"])["status"] == ("done" if i == 4 else "open")


@pytest.mark.parametrize("grouped", [False, True])
def test_stale_ping_subject_cannot_close_a_task_after_cleanup(gl_home, grouped):
    rows = [row("stale") | {"_stale_forge": True}]
    if grouped:
        rows.append(row("fresh", ref="#8"))
    targets = [tasks.add("approve?", done_when="answer_given", mr="octo/app" + r["mr"]["ref"],
                         workspaces=[r["name"]]) for r in rows]
    (gl_home / "last.json").write_text(json.dumps({"rows": rows}))
    greenlight.ping("Proceed?\nOptions: Yes | No", key="@probe", ws=[r["name"] for r in rows], kind="custom")
    decisions.deliver('(Replying to your question: "Proceed?")\nYes')
    (gl_home / "last.json").unlink()
    _check([], decisions.load()[-1]["ts"] + 5)
    assert tasks.show(targets[0]["id"])["status"] == "open"
    if grouped:
        assert tasks.show(targets[1]["id"])["status"] == "done"
        assert tasks.show(targets[1]["id"])["evidence"].endswith(": Yes")


def test_stale_workspace_cannot_link_a_bare_ref_to_another_host(gl_home):
    task = tasks.add("ready?", done_when="step_reached:ready", mr="#7", workspaces=["w"], now=T0)
    stale = row("w") | {"_stale_forge": True}
    twin = row("other", step="ready")
    twin["mr"]["web_url"] = "https://internal.example/octo/app/pull/7"
    _check([stale], T0 + 1)
    _check([stale, twin], T0 + HOUR)
    assert tasks.show(task["id"])["status"] == "open"


def test_null_history_entry_keeps_one_stall_ping(gl_home):
    tasks.add("waiting", done_when="ci_green", workspaces=["w"], now=T0, note="checked build")
    with tasks._book() as recs:
        recs[0]["history"].append(None)
    for hour in (25, 26):
        orchestrate_like([row("w")], T0 + hour * HOUR)
    sent = outbox(gl_home)
    assert len(sent) == 1 and sent[0]["kind"] == "task-stalled"
    assert "checked build" in sent[0]["text"]


def test_empty_project_cannot_link_a_bare_ref_to_another_workspace(gl_home):
    task = tasks.add("ready?", done_when="step_reached:ready", mr="#7", workspaces=["w"], now=T0)
    rows = [row("w", project="", ref="#8"), row("other", project="", step="ready")]
    _check(rows, T0 + 1)
    assert tasks.show(task["id"])["status"] == "open"


@pytest.mark.parametrize("invalid", [str(T0 + 13), False, True, -1, 10**11, ""])
def test_answer_given_tick_skips_malformed_times_on_the_card_and_task(gl_home, monkeypatch, invalid):
    workspace = row("w") | {"goal": "ship"}
    workspace["mr"]["iid"] = 7
    rows = [workspace]
    monkeypatch.setattr(orchestrate, "_scan_tick", lambda *_: (rows, rows))
    monkeypatch.setattr(orchestrate, "phase_me", lambda *_: [])
    monkeypatch.setattr(orchestrate, "plan_tick", lambda *a, **kw: [])
    monkeypatch.setattr(orchestrate, "act", lambda *_: [])
    monkeypatch.setattr(tasks.time, "time", lambda: T0 + 15)
    task = tasks.add("wait for approval", done_when="answer_given", workspaces=["w"], now=T0)
    valid = {"worktree_id": "/wt/w", "mr": "#7", "question": "Ready?", "answer": "Yes", "answered": T0 + 12}
    bad = valid | {"answered": invalid, "ts": T0 + 13, "answer": "No"}
    fallback = bad | {"answered": None, "ts": invalid, "goal": "ship"}
    legacy = valid | {"answered": 0, "ts": T0 + 11, "answer": "Later"}
    records = [bad, bad | {"goal": "ship"}, fallback, legacy]

    def tick(answers):
        (gl_home / "decisions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in answers))
        decisions.clear_cache()
        result = orchestrate.tick("/wt/w")
        assert "error" not in result and result["phases"]["tasks"]["ok"], result
        return orchestrate.ws_state.load(workspace["card"])["decisions_made"]

    assert tick(records) == ["Ready? → Later"]
    assert tasks.show(task["id"])["status"] == "open"
    assert tick([*records, valid]) == ["Ready? → Yes", "Ready? → Later"]
    assert tasks.show(task["id"])["status"] == "done"
    assert tasks.show(task["id"])["evidence"].endswith(": Yes")


def test_a_bare_date_is_late_after_that_day_and_reminds_in_the_morning(gl_home):
    def at(clock):
        return tasks.parse_iso(f"2027-01-15T{clock}")[1]

    t = tasks.add("ship the fix", done_when="mr_merged", workspaces=["ship"], due="2027-01-15", now=at("00:00") - 60)
    assert not tasks.is_stalled(t, at("20:00")) and tasks.is_stalled(t, at("23:59:59") + 1)
    ping = Pings()
    tasks.check([row("ship")], ping=ping, forge=lambda *a: None, judge=never, now=at("12:00"))
    assert ping.calls == []
    tasks.drop(t["id"])
    tasks.add("call the bank", done_when="time:2027-01-15", now=at("00:00") - 60)
    tasks.check([], ping=ping, forge=never, judge=never, now=at("00:05"))
    assert ping.calls == []
    tasks.check([], ping=ping, forge=never, judge=never, now=at("09:01"))
    assert len(ping.calls) == 1 and "Reminder from Chief: call the bank" in ping.calls[0]["text"]


# "Tell me when": what you asked to be told is said once, with your note, and never becomes a question.


def told(rows, now, *, forge=lambda *a: ("merged", T0 + 100) if any(r["mr"]["state"] == "merged" for r in told.rows) else None, full=True, ping=never):
    """One look at the tasks; the notices it sent."""
    sent, told.rows = [], rows
    tasks.check(rows, full=full, ping=ping, forge=forge, judge=never, tell=sent.append, now=now)
    return sent


def scan(home, *rows):
    (home / "last.json").write_text(json.dumps({"rows": list(rows)}))


def working(name, **kw):
    return row(name, **kw) | {"agent": {"state": "working"}}


def test_told_once_with_the_note_when_it_merges(gl_home):
    scan(gl_home, row("export"))
    t = tasks.ask_to_be_told("/wt/export", "merge", "  Send Priya the\nnew link ", now=T0)
    assert [a["note"] for a in tasks.asked_to_be_told()] == ["Send Priya the new link"]
    assert told([row("export")], T0 + 60) == []
    [n] = told([row("export", state="merged")], T0 + 120)
    assert n["told"] == t["id"] and n["title"] == "export merged" and n["ws"] == ["export"]
    assert n["body"].startswith("Your note: Send Priya the new link\n") and "octo/app#7" in n["body"]
    assert told([row("export", state="merged")], T0 + 180) == [] and tasks.asked_to_be_told() == []


def test_a_pr_closed_without_merging_says_so_with_the_note(gl_home):
    scan(gl_home, row("export"))
    tasks.ask_to_be_told("/wt/export", "merge", "tell Priya", now=T0)
    [n] = told([row("export", state="closed")], T0 + 60)
    assert n["title"] == "export won’t merge" and n["body"] == "Your note: tell Priya\nocto/app#7 was closed without merging."
    assert told([row("export", state="closed")], T0 + 120) == []


@pytest.mark.parametrize(("state", "title"), [("merged", "export merged"), ("closed", "export won’t merge")])
def test_a_workspace_deleted_before_its_pr_ended_is_still_followed(gl_home, state, title):
    scan(gl_home, row("export"))
    tasks.ask_to_be_told("/wt/export", "merge", now=T0)
    assert told([row("export")], T0 + 60) == []
    calls = []
    def forge_open(*a):
        calls.append(a)
        return "opened"
    assert told([row("other")], T0 + 120, forge=forge_open) == []  # immediate check on disappearance; PR still open: silence
    assert len(calls) == 1
    assert told([row("other")], T0 + 180, forge=forge_open) == []  # within RECHECK: does not hammer the forge every tick
    assert len(calls) == 1
    assert told([row("other")], T0 + 120 + HOUR + 1, forge=lambda *a: None) == []  # after RECHECK: forge outage stays silent
    assert [n["title"] for n in told([row("other")], T0 + 120 + 2 * HOUR + 2, forge=lambda *a: state)] == [title]


def test_ci_says_passed_or_failed_and_only_once_it_ended(gl_home):
    for name, end, title in (("a", "success", "CI passed on a"), ("b", "failed", "CI failed on b"), ("c", "canceled", "CI stopped on c")):
        scan(gl_home, row(name, pipeline="running"))
        tasks.ask_to_be_told(f"/wt/{name}", "ci", now=T0)
        assert told([row(name, pipeline="running")], T0 + 60) == [] and told([row(name, pipeline=None)], T0 + 90) == []
        assert [n["title"] for n in told([row(name, pipeline=end)], T0 + 120)] == [title]


def test_an_agent_that_stops_is_told_once(gl_home):
    scan(gl_home, working("a"))
    tasks.ask_to_be_told("/wt/a", "agent", "look at the chart", now=T0)
    assert told([working("a")], T0 + 60) == []
    [n] = told([row("a")], T0 + 120)
    assert n["title"] == "a’s agent stopped" and "look at the chart" in n["body"]


def test_an_agent_never_seen_working_did_not_stop(gl_home):
    tasks.add("tell me", done_when="agent_stopped", workspaces=["a"], tell="", now=T0)
    assert told([row("a")], T0 + 60) == [] and told([working("a")], T0 + 120) == []
    assert len(told([row("a")], T0 + 180)) == 1


def test_a_removed_workspace_ends_what_only_it_could_show(gl_home):
    scan(gl_home, working("a"))
    tasks.ask_to_be_told("/wt/a", "agent", now=T0)
    assert told([working("a")], T0 + 60) == []
    assert told([row("other")], T0 + 90, full=False) == []  # a micro-tick's one-row scan never says a workspace is gone
    assert [(n["title"], n["body"]) for n in told([row("other")], T0 + 120)] == [("a is gone", "Its workspace was removed first.")]


def test_waiting_to_be_told_never_asks_or_stalls(gl_home):
    scan(gl_home, row("a"))
    t = tasks.ask_to_be_told("/wt/a", "merge", now=T0)
    for h in (1, 30, 24 * 30):
        assert told([row("a")], T0 + h * HOUR) == []
    assert not tasks.is_stalled(tasks.show(t["id"]), T0 + 24 * 60 * HOUR)


def test_asking_again_changes_the_note_and_cancel_ends_it(gl_home):
    scan(gl_home, row("a", pipeline="running"), row("b"))
    one = tasks.ask_to_be_told("/wt/a", "merge", "first", now=T0)
    assert tasks.ask_to_be_told("/wt/a", "merge", "second", now=T0)["id"] == one["id"]
    assert tasks.ask_to_be_told("/wt/a", "ci", now=T0)["id"] != one["id"] and tasks.ask_to_be_told("/wt/b", "merge", now=T0)["id"] != one["id"]
    assert [(a["path"], a["when"], a["note"]) for a in tasks.asked_to_be_told()] == [
        ("/wt/b", "merge", ""), ("/wt/a", "ci", ""), ("/wt/a", "merge", "second")]
    out = trees.tree_tell("/wt/a", json.dumps({"cancel": one["id"]}))
    assert out["ok"] and one["id"] not in [a["id"] for a in out["asked"]]
    assert [n["title"] for n in told([row("a", state="merged"), row("b", state="merged")], T0 + 60)].count("a merged") == 0
    with pytest.raises(LookupError):
        trees.tree_tell("/wt/a", json.dumps({"cancel": one["id"]}))


@pytest.mark.parametrize("raw", ["", "[]", "{}", '{"when": "lunch"}', "{" * 9])
def test_tell_refuses_what_it_cannot_watch(gl_home, raw):
    scan(gl_home, row("a"))
    with pytest.raises(ValueError):
        trees.tree_tell("/wt/a", raw)
    assert tasks.load() == []


def test_cancel_only_drops_what_you_asked_to_be_told(gl_home):
    plain = tasks.add("ship it", done_when="mr_merged", workspaces=["a"], now=T0)
    with pytest.raises(LookupError):
        trees.tree_tell("/wt/a", json.dumps({"cancel": plain["id"]}))
    assert tasks.show(plain["id"])["status"] == "open"


def test_a_plain_task_tells_nobody_and_a_chat_marker_carries_the_note(gl_home):
    tasks.add("ship it", done_when="mr_merged", workspaces=["a"], now=T0)
    assert told([row("a", state="merged")], T0 + 60) == []
    tasks.capture_reply("Will do.\n[task: tell me when b merges | done_when: mr_merged | links: b | tell: buy cake]", chat="chat1", now=T0)
    tasks.capture_reply("Will do.\n[task: tell me when c merges | done_when: mr_merged | links: c | tell: yes]", chat="chat1", now=T0)
    sent = told([row("b", state="merged", ref="#8"), row("c", state="merged", ref="#9")], T0 + 120)
    assert sorted((n["title"], "Your note: buy cake" in n["body"], "Your note" in n["body"]) for n in sent) == [
        ("b merged", True, True), ("c merged", False, False)]


def test_settling_agent_is_still_working_and_chat_seeds_ran(gl_home):
    settling = row("a") | {"agent": {"state": "idle", "settling": True}}
    scan(gl_home, settling)
    tasks.ask_to_be_told("/wt/a", "agent", "check output", now=T0)
    assert told([settling], T0 + 60) == []
    [n] = told([row("a")], T0 + 120)
    assert n["title"] == "a’s agent stopped" and "check output" in n["body"]
    # Chat ask while agent is working still fires if the agent stops before the first watcher tick
    scan(gl_home, working("b"))
    tasks.capture_reply("Will do.\n[task: tell me when b stops | done_when: agent_stopped | links: b | tell: ping me]", chat="c1", now=T0)
    [n2] = told([row("b")], T0 + 60)
    assert n2["title"] == "b’s agent stopped" and "ping me" in n2["body"]


def test_editing_note_during_check_delivers_updated_note(gl_home):
    scan(gl_home, row("export"))
    t = tasks.ask_to_be_told("/wt/export", "merge", "old note", now=T0)

    def slow_forge(*_args):
        tasks.ask_to_be_told("/wt/export", "merge", "updated note", now=T0 + 30)
        return ("merged", "2027-01-15T07:59:00Z")

    [n] = told([row("export", state="merged")], T0 + 60, forge=slow_forge)
    assert n["told"] == t["id"] and "Your note: updated note\n" in n["body"] and "old note" not in n["body"]


def test_cancel_tell_is_atomic_and_untruncated_past_50_asks(gl_home):
    scan(gl_home, row("a"))
    first = tasks.ask_to_be_told("/wt/a", "merge", "first", now=T0)
    # Create 51 more active tells so there are 52 active asks in total (past the former 50-item cap)
    for i in range(51):
        tasks.add(f"tell {i}", done_when="mr_merged", workspaces=[f"w{i}"], tell="", now=T0 + i + 1)
    all_asked = tasks.asked_to_be_told()
    assert len(all_asked) == 52 and first["id"] in [a["id"] for a in all_asked]
    # Updating the oldest ask's note persists it and includes it in both tree_tell response and snapshot state
    mr_a = {"project": "octo/app", "ref": "#7", "forge": "github", "host": "github.com"}
    upd = trees.tree_tell("/wt/a", json.dumps({"when": "merge", "note": "updated oldest", "mr": mr_a}))
    assert upd["ok"] and upd["cancelled"] is False and len(upd["asked"]) == 52
    assert any(a["id"] == first["id"] and a["note"] == "updated oldest" for a in upd["asked"])
    snap_asked, snap_rev = tasks.asked_state()
    assert snap_rev == upd["asked_rev"] and any(a["id"] == first["id"] and a["note"] == "updated oldest" for a in snap_asked)
    out = trees.tree_tell("/wt/a", json.dumps({"cancel": first["id"]}))
    assert out["ok"] and out["cancelled"] is True and out["asked_rev"] > upd["asked_rev"]
    assert tasks.show(first["id"])["status"] == "dropped" and first["id"] not in [a["id"] for a in out["asked"]]
    assert len(tasks.asked_to_be_told()) == 51
    # Once completed, cancel_tell refuses without overwriting status="done"
    done_t = tasks.ask_to_be_told("/wt/a", "merge", "done one", now=T0 + 60)
    assert len(told([row("a", state="merged")], T0 + 120)) == 1
    with pytest.raises(LookupError):
        tasks.cancel_tell(done_t["id"])
    assert tasks.show(done_t["id"])["status"] == "done"


def test_repeated_chat_and_dashboard_tells_dedupe_to_one_notice(gl_home):
    scan(gl_home, row("export"))
    tasks.capture_reply("Ok.\n[task: tell me when export merges | done_when: mr_merged | links: export | tell: first]", chat="c1", now=T0)
    tasks.capture_reply("Ok.\n[task: notify on export merge | done_when: mr_merged | links: export | tell: second]", chat="c1", now=T0 + 10)
    tasks.ask_to_be_told("/wt/export", "merge", "third", now=T0 + 20)
    assert len(tasks.asked_to_be_told()) == 1
    [n] = told([row("export", state="merged")], T0 + 60)
    assert "Your note: third\n" in n["body"]


def test_closed_mr_with_running_ci_waits_for_ci_to_finish(gl_home):
    scan(gl_home, row("a", pipeline="running"))
    tasks.ask_to_be_told("/wt/a", "ci", "check logs", now=T0)
    assert told([row("a", state="closed", pipeline="running")], T0 + 60) == []
    [n] = told([row("a", state="closed", pipeline="failed")], T0 + 120)
    assert n["title"] == "CI failed on a" and "check logs" in n["body"]


def test_stale_agent_stop_ask_is_rejected_instead_of_hanging(gl_home):
    scan(gl_home, row("a"))  # agent already idle before the dashboard submit arrives
    with pytest.raises(ValueError, match="No agent is working"):
        tasks.ask_to_be_told("/wt/a", "agent", "check output", now=T0)
    assert tasks.load() == []


def test_dashboard_dedupe_does_not_clobber_multi_workspace_or_other_project_tells(gl_home):
    # Multi-workspace chat tell for a,b must stay separate from a dashboard ask on a alone
    scan(gl_home, row("a"), row("b"))
    [multi] = tasks.capture_reply(
        "Ok.\n[task: tell me when a and b merge | done_when: mr_merged | links: a, b | tell: keep multi]", chat="c1", now=T0)
    single = tasks.ask_to_be_told("/wt/a", "merge", "only a", now=T0 + 10)
    assert single["id"] != multi["id"]
    assert tasks.show(multi["id"])["tell"]["note"] == "keep multi"
    # Same workspace name in two projects: project-scoped chat tell for org/one must not be hijacked by org/two
    r1 = row("dup") | {"path": "/wt/one/dup", "id": "dup-1", "project": "org/one"}
    r2 = row("dup") | {"path": "/wt/two/dup", "id": "dup-2", "project": "org/two"}
    scan(gl_home, r1, r2)
    [p1] = tasks.capture_reply(
        "Ok.\n[task: tell me when dup merges | done_when: mr_merged | links: dup | tell: one note]",
        chat="c1", projects=["org/one"], now=T0 + 20)
    p2 = tasks.ask_to_be_told("/wt/two/dup", "merge", "two note", now=T0 + 30)
    assert p2["id"] != p1["id"]
    assert tasks.show(p1["id"])["tell"]["note"] == "one note"


def test_distinct_manual_tell_tasks_do_not_collapse(gl_home):
    scan(gl_home, row("a"))
    [t1] = tasks.capture_reply("Ok.\n[task: tell me when QA signs off on a | links: a | tell: note 1]", chat="c1", now=T0)
    [t2] = tasks.capture_reply("Ok.\n[task: tell me when docs are updated on a | links: a | tell: note 2]", chat="c1", now=T0 + 10)
    assert t1["id"] != t2["id"]
    assert tasks.show(t1["id"])["tell"]["note"] == "note 1"
    assert tasks.show(t2["id"])["tell"]["note"] == "note 2"


def test_chat_agent_stopped_linked_by_branch_seeds_ran(gl_home):
    br_row = working("ws-br") | {"branch": "feat/unique-branch"}
    scan(gl_home, br_row)
    [t] = tasks.capture_reply(
        "Ok.\n[task: tell me when feat/unique-branch stops | done_when: agent_stopped | links: feat/unique-branch | tell: check it]",
        chat="c1", now=T0)
    assert (t.get("watch") or {}).get("ran") is True
    assert (t.get("watch") or {}).get("paths") == {"feat/unique-branch": "/wt/ws-br"}
    [n] = told([row("ws-br") | {"branch": "feat/unique-branch"}], T0 + 60)
    assert "agent stopped" in n["title"] and "check it" in n["body"]
    # If the original workspace is removed and a different idle workspace takes the branch before the first check,
    # the pinned path prevents falsely firing "agent stopped" on the new workspace (it reports the original gone instead).
    scan(gl_home, br_row)
    tasks.capture_reply(
        "Ok.\n[task: tell me when feat/unique-branch stops | done_when: agent_stopped | links: feat/unique-branch | tell: orig only]",
        chat="c2", now=T0 + 120)
    [gone] = told([row("ws-other") | {"branch": "feat/unique-branch"}], T0 + 150)
    assert "is gone" in gone["title"] and "orig only" in gone["body"]


def test_ci_done_waits_past_stale_pipeline_and_ignores_stale_forge(gl_home):
    scan(gl_home, row("a", pipeline="failed", sha="old11111"))
    tasks.capture_reply("Ok.\n[task: tell me when a CI finishes | done_when: ci_done | links: a | tell: check deploy]", chat="c1", now=T0)
    assert told([row("a", pipeline="failed", sha="old11111")], T0 + 60) == []  # pre-existing finished pipeline does not fire
    assert told([row("a", pipeline="success", sha="new22222") | {"_stale_forge": True}], T0 + 90) == []  # stale forge vetoed
    assert told([row("a", pipeline="running", sha="new22222")], T0 + 120) == []
    [n] = told([row("a", pipeline="success", sha="new22222")], T0 + 180)
    assert n["title"] == "CI passed on a" and "check deploy" in n["body"]
    # Fast CI finishing on a new SHA between scans still fires
    scan(gl_home, row("b", pipeline="failed", sha="old33333"))
    tasks.capture_reply("Ok.\n[task: tell me when b CI finishes | done_when: ci_done | links: b | tell: yes]", chat="c1", now=T0)
    assert told([row("b", pipeline="failed", sha="old33333")], T0 + 60) == []
    assert [n["title"] for n in told([row("b", pipeline="success", sha="new44444")], T0 + 120)] == ["CI passed on b"]
    # Chat ci_done whose first look hits a stale forge outage does not fire on the old pipeline when forge recovers
    tasks.add("tell me", done_when="ci_done", workspaces=["c"], tell="", now=T0)
    assert told([row("c", pipeline="failed", sha="old55555") | {"_stale_forge": True}], T0 + 60) == []
    assert told([row("c", pipeline="failed", sha="old55555")], T0 + 120) == []
    assert [n["title"] for n in told([row("c", pipeline="success", sha="new66666")], T0 + 180)] == ["CI passed on c"]


def test_chat_ci_done_classifies_github_pr_ref_as_mr(gl_home):
    created = tasks.capture_reply(
        "On it.\n[task: tell me when #42 CI finishes | done_when: ci_done | links: octo/app#42 | tell: ping QA]",
        chat="chat1", now=T0,
    )
    assert len(created) == 1 and created[0]["links"]["mr"] == "octo/app#42" and not created[0]["links"].get("issue")


def test_cli_cancel_path_handles_pathless_chat_ask(gl_home):
    pathless = tasks.capture_reply(
        "Sure.\n[task: tell me when #99 merges | done_when: mr_merged | links: octo/app#99 | tell: ship notes]",
        chat="chat1", now=T0,
    )[0]
    assert any(a["id"] == pathless["id"] and a["path"] == "" for a in tasks.asked_to_be_told())
    cp = subprocess.run(
        [sys.executable, str(SCRIPTS / "dash.py"), "tree", "tell", "/cancel"],
        input=json.dumps({"cancel": pathless["id"]}),
        env={**os.environ, "GREENLIGHT_HOME": str(gl_home)},
        capture_output=True, text=True, timeout=30,
    )
    assert cp.returncode == 0, cp.stderr
    res = json.loads(cp.stdout)
    assert res["ok"] is True and res["cancelled"] is True and tasks.show(pathless["id"])["status"] == "dropped"


def test_chat_tell_does_not_mutate_or_expose_ordinary_task(gl_home):
    plain = tasks.add("watch a", done_when="mr_merged", workspaces=["a"], source="promise", now=T0)
    created = tasks.capture_reply(
        "Okay.\n[task: watch a | done_when: mr_merged | links: a | tell: notify me]",
        chat="chat1", now=T0 + 10,
    )
    assert len(created) == 1 and created[0]["id"] != plain["id"]
    assert "tell" not in tasks.show(plain["id"])
    trees.tree_tell("/cancel", json.dumps({"cancel": created[0]["id"]}))
    assert tasks.show(plain["id"])["status"] == "open" and tasks.show(created[0]["id"])["status"] == "dropped"


def test_chat_agent_stopped_linked_only_by_mr_seeds_ran(gl_home):
    scan(gl_home, working("ws-mr", ref="#42"))
    [t] = tasks.capture_reply(
        "Ok.\n[task: tell me when octo/app#42 stops | done_when: agent_stopped | links: octo/app#42 | tell: review PR]",
        chat="c1", now=T0)
    assert (t.get("watch") or {}).get("ran") is True
    [n] = told([row("ws-mr", ref="#42")], T0 + 60)
    assert "review PR" in n["body"] and "agent stopped" in n["body"].lower()


def test_partially_pinned_multi_workspace_or_mr_tell_is_not_clobbered(gl_home):
    # Multi-workspace tell partially pinned (only b present during a tick) must not be matched or corrupted by ask on b
    scan(gl_home, row("b"))
    [multi] = tasks.capture_reply(
        "Ok.\n[task: tell me when a and b merge | done_when: mr_merged | links: a, b | tell: keep multi]", chat="c1", now=T0)
    tasks.check([row("b")], now=T0 + 5)
    assert (tasks.show(multi["id"]).get("watch") or {}).get("paths") == {"b": "/wt/b"}
    single = tasks.ask_to_be_told("/wt/b", "merge", "only b", now=T0 + 10)
    assert single["id"] != multi["id"]
    multi_after = tasks.show(multi["id"])
    assert multi_after["tell"]["note"] == "keep multi"
    assert (multi_after.get("watch") or {}).get("paths") == {"b": "/wt/b"}
    # Single-workspace tell with an MR link, once pinned, must also stay separate from a plain workspace ask
    scan(gl_home, row("c", ref="#9"))
    [with_mr] = tasks.capture_reply(
        "Ok.\n[task: tell me when c #9 merges | done_when: mr_merged | links: c, octo/app#9 | tell: mr note]", chat="c1", now=T0 + 20)
    tasks.check([row("c", ref="#9")], now=T0 + 25)
    assert (tasks.show(with_mr["id"]).get("watch") or {}).get("paths") == {"c": "/wt/c"}
    plain = tasks.ask_to_be_told("/wt/c", "merge", "plain c", now=T0 + 30)
    assert plain["id"] != with_mr["id"]
    assert tasks.show(with_mr["id"])["tell"]["note"] == "mr note"


def test_chat_ci_done_seeds_watch_and_catches_fast_completion(gl_home):
    # CI is running when Chief captures the ask, and finishes on the same SHA before the first watch tick
    scan(gl_home, row("fast", pipeline="running", sha="aaa11111"))
    [t] = tasks.capture_reply(
        "Ok.\n[task: tell me when fast CI finishes | done_when: ci_done | links: fast | tell: check build]",
        chat="c1", now=T0,
    )
    assert (t.get("watch") or {}).get("ci_ran") is True
    [n] = told([row("fast", pipeline="success", sha="aaa11111")], T0 + 30)
    assert n["title"] == "CI passed on fast" and "check build" in n["body"]
    # Old SHA had failed at capture time, and a new SHA finishes before the first watch tick
    scan(gl_home, row("fast2", pipeline="failed", sha="old11111"))
    [t2] = tasks.capture_reply(
        "Ok.\n[task: tell me when fast2 CI finishes | done_when: ci_done | links: fast2 | tell: recheck]",
        chat="c1", now=T0 + 60,
    )
    assert (t2.get("watch") or {}).get("ci_before") == ["old11111", "failed"]
    [n2] = told([row("fast2", pipeline="success", sha="new22222")], T0 + 90)
    assert n2["title"] == "CI passed on fast2" and "recheck" in n2["body"]


def test_capture_reply_ci_pins_path_preserves_existing_pins_and_seeds_duplicate_baseline(gl_home):
    # 1. Chat ci_done linked by branch pins the workspace path so branch reuse before tick 1 cannot fire falsely
    orig = row("ws-ci-orig", pipeline="running", sha="aaa11111") | {"branch": "feat/ci-pin"}
    scan(gl_home, orig)
    [t_ci] = tasks.capture_reply(
        "Ok.\n[task: tell me when feat/ci-pin CI finishes | done_when: ci_done | links: feat/ci-pin | tell: orig note]",
        chat="c1", now=T0,
    )
    assert (t_ci.get("watch") or {}).get("paths") == {"feat/ci-pin": "/wt/ws-ci-orig"}
    other = row("ws-ci-other", pipeline="success", sha="bbb22222") | {"branch": "feat/ci-pin"}
    assert told([other], T0 + 30, full=False) == []  # replacement workspace on same branch does not falsely fire

    # 2. Repeated agent_stopped ask must not overwrite an existing watch's pinned path after branch reuse
    orig_ag = working("ws-ag-orig") | {"branch": "feat/ag-pin"}
    scan(gl_home, orig_ag)
    [t_ag] = tasks.capture_reply(
        "Ok.\n[task: tell me when feat/ag-pin stops | done_when: agent_stopped | links: feat/ag-pin | tell: note 1]",
        chat="c1", now=T0 + 40,
    )
    assert (t_ag.get("watch") or {}).get("paths") == {"feat/ag-pin": "/wt/ws-ag-orig"}
    other_ag = working("ws-ag-other") | {"branch": "feat/ag-pin"}
    scan(gl_home, other_ag)
    tasks.capture_reply(
        "Ok.\n[task: tell me when feat/ag-pin stops | done_when: agent_stopped | links: feat/ag-pin | tell: note 2]",
        chat="c1", now=T0 + 50,
    )
    assert (tasks.show(t_ag["id"]).get("watch") or {}).get("paths") == {"feat/ag-pin": "/wt/ws-ag-orig"}
    assert tasks.show(t_ag["id"])["tell"]["note"] == "note 1"

    # 3. Duplicate chat ci_done ask seeds ci_before when the original ask had no fresh CI data yet
    scan(gl_home)
    [t_dup] = tasks.capture_reply(
        "Ok.\n[task: tell me when late CI finishes | done_when: ci_done | links: late | tell: v1]",
        chat="c1", now=T0 + 60,
    )
    assert not (t_dup.get("watch") or {})
    scan(gl_home, row("late", pipeline="failed", sha="old99999"))
    tasks.capture_reply(
        "Ok.\n[task: notify when late CI finishes | done_when: ci_done | links: late | tell: v2]",
        chat="c1", now=T0 + 70,
    )
    assert (tasks.show(t_dup["id"]).get("watch") or {}).get("ci_before") == ["old99999", "failed"]
    [n_dup] = told([orig, orig_ag, other_ag, row("late", pipeline="success", sha="new88888")], T0 + 80)
    assert n_dup["title"] == "CI passed on late" and "v2" in n_dup["body"]

    # 4. Updating an existing ci_done ask via ask_to_be_told while CI is running seeds ci_ran
    scan(gl_home, row("upd", pipeline="failed", sha="old77777"))
    [t_upd] = tasks.capture_reply(
        "Ok.\n[task: tell me when upd CI finishes | done_when: ci_done | links: upd | tell: n1]",
        chat="c1", now=T0 + 90,
    )
    assert (t_upd.get("watch") or {}).get("ci_before") == ["old77777", "failed"]
    scan(gl_home, row("upd", pipeline="running", sha="new77777"))
    t_upd2 = tasks.ask_to_be_told("/wt/upd", "ci", "n2", now=T0 + 100)
    assert t_upd2["id"] == t_upd["id"] and (t_upd2.get("watch") or {}).get("ci_ran") is True
    [n_upd] = told([orig, orig_ag, other_ag, row("upd", pipeline="success", sha="new77777")], T0 + 110)
    assert n_upd["title"] == "CI passed on upd" and "n2" in n_upd["body"]


def test_branch_reuse_on_new_workspace_does_not_overwrite_pinned_watch(gl_home):
    scan(gl_home, working("ws1") | {"branch": "feat/reused-branch"})
    [first] = tasks.capture_reply(
        "Ok.\n[task: tell me when feat/reused-branch stops | done_when: agent_stopped | links: feat/reused-branch | tell: note1]",
        chat="c1", now=T0,
    )
    scan(gl_home, working("ws2") | {"branch": "feat/reused-branch"})
    [second] = tasks.capture_reply(
        "Ok.\n[task: tell me when feat/reused-branch stops | done_when: agent_stopped | links: feat/reused-branch | tell: note2]",
        chat="c1", now=T0 + 10,
    )
    assert second["id"] != first["id"]
    assert tasks.show(first["id"])["tell"]["note"] == "note1"
    assert (tasks.show(first["id"]).get("watch") or {}).get("paths") == {"feat/reused-branch": "/wt/ws1"}
    assert (tasks.show(second["id"]).get("watch") or {}).get("paths") == {"feat/reused-branch": "/wt/ws2"}


def _gl_row(name, *, ref="!7", project="org/app", state="opened", pipeline="running", sha="aaa11111", merged_at=None):
    mr = {
        "ref": ref, "state": state, "pipeline": pipeline, "sha": sha,
        "web_url": f"https://gitlab.com/{project}/-/merge_requests/{ref.lstrip('!')}",
        "updated_at": "2027-01-15T08:00:00Z",
    }
    if merged_at:
        mr["merged_at"] = merged_at
    return {
        "id": f"/wt/{name}", "name": name, "path": f"/wt/{name}", "branch": name,
        "project": project, "forge": "gitlab",
        "next": {"step": "ci_green", "owner": "agent", "action": f"{name} action"},
        "mr": mr,
    }


def test_tell_pins_original_pr_for_ci_and_merge_when_path_switches_pr(gl_home):
    orig = _gl_row("export", ref="!7", pipeline="running", sha="aaa11111")
    scan(gl_home, orig)
    t_ci = tasks.ask_to_be_told("/wt/export", "ci", "check !7 CI", now=T0)
    t_merge = tasks.ask_to_be_told("/wt/export", "merge", "tell Priya about !7", now=T0)
    assert t_ci["watch"]["mr"] == "org/app!7" and t_ci["watch"]["mr_forge"] == "gitlab" and t_ci["watch"]["mr_pinned"] is True
    assert t_merge["watch"]["mr"] == "org/app!7" and t_merge["watch"]["mr_forge"] == "gitlab" and t_merge["watch"]["mr_pinned"] is True

    # Same workspace path switches to !99 with a different SHA, passing CI and merged state: must NOT satisfy !7 watches
    reused = _gl_row("export", ref="!99", state="merged", pipeline="success", sha="bbb22222", merged_at="2027-01-15T09:00:00Z")
    forge_calls = []

    def forge_open(*args):
        forge_calls.append(args)
        return "opened"

    assert told([reused], T0 + 60, forge=forge_open) == []
    assert tasks.show(t_ci["id"])["status"] == "open"
    assert tasks.show(t_merge["id"])["status"] == "open"
    assert tasks.show(t_ci["id"])["watch"]["mr"] == "org/app!7"
    assert tasks.show(t_merge["id"])["watch"]["mr"] == "org/app!7"
    assert forge_calls == [("mr", "org/app", "7", "gitlab")]

    # A new ask on !99 (open, running CI) creates a separate watch rather than hijacking !7
    reused_open = _gl_row("export", ref="!99", state="opened", pipeline="running", sha="bbb22222")
    scan(gl_home, reused_open)
    t_merge_99 = tasks.ask_to_be_told("/wt/export", "merge", "note for !99", now=T0 + 90)
    assert t_merge_99["id"] != t_merge["id"] and tasks.show(t_merge["id"])["tell"]["note"] == "tell Priya about !7"

    # Only !7's own CI completion / merge closes the !7 watches
    orig_done = _gl_row("export", ref="!7", state="merged", pipeline="success", sha="aaa11111", merged_at="2027-01-15T09:30:00Z")
    sent = told([orig_done], T0 + 120, forge=lambda *a: "opened")
    assert sorted((n["told"], n["title"]) for n in sent) == sorted([
        (t_ci["id"], "CI passed on export"),
        (t_merge["id"], "export merged"),
    ])
    assert all("org/app!7" in n["body"] and "!99" not in n["body"] for n in sent)
    assert tasks.show(t_merge_99["id"])["status"] == "open"


def test_late_ci_and_merge_tell_saves_are_rejected(gl_home):
    mr7 = {"project": "org/app", "ref": "!7", "forge": "gitlab", "host": "gitlab.com"}
    # last.json advanced from running to success on the same SHA before tree_tell arrived
    scan(gl_home, _gl_row("export", ref="!7", pipeline="success", sha="aaa11111"))
    with pytest.raises(ValueError, match="CI already finished"):
        trees.tree_tell("/wt/export", json.dumps({"when": "ci", "note": "ping me", "mr": mr7}))
    assert tasks.load() == []

    # Same when CI has no pipeline or forge read is stale
    scan(gl_home, _gl_row("export", ref="!7", pipeline=None, sha="aaa11111"))
    with pytest.raises(ValueError, match="No CI is running"):
        trees.tree_tell("/wt/export", json.dumps({"when": "ci", "note": "ping me", "mr": mr7}))
    assert tasks.load() == []

    # Same when MR already merged or closed before tree_tell arrived
    scan(gl_home, _gl_row("export", ref="!7", state="merged", pipeline="success", sha="aaa11111"))
    with pytest.raises(ValueError, match="already merged"):
        trees.tree_tell("/wt/export", json.dumps({"when": "merge", "note": "ping me", "mr": mr7}))
    assert tasks.load() == []

    # Same when forge read is stale or MR identity/state is incomplete
    scan(gl_home, _gl_row("export", ref="!7", state="opened") | {"_stale_forge": True})
    with pytest.raises(ValueError, match="No open MR"):
        trees.tree_tell("/wt/export", json.dumps({"when": "merge", "note": "ping me", "mr": mr7}))
    scan(gl_home, _gl_row("export", ref="!7", project="", state="opened", pipeline="running"))
    with pytest.raises(ValueError, match="no longer shows !7"):
        trees.tree_tell("/wt/export", json.dumps({"when": "ci", "note": "ping me", "mr": mr7}))
    with pytest.raises(ValueError, match="no longer shows !7"):
        trees.tree_tell("/wt/export", json.dumps({"when": "merge", "note": "ping me", "mr": mr7}))
    with pytest.raises(ValueError, match="No CI is running"):
        tasks.ask_to_be_told("/wt/export", "ci", "ping me", now=T0)
    with pytest.raises(ValueError, match="No open MR"):
        tasks.ask_to_be_told("/wt/export", "merge", "ping me", now=T0)
    assert tasks.load() == []


def test_tell_rejects_mismatched_displayed_mr_on_create_and_update(gl_home):
    mr7 = {"project": "org/app", "ref": "!7", "forge": "gitlab", "host": "gitlab.com"}
    mr99 = {"project": "org/app", "ref": "!99", "forge": "gitlab", "host": "gitlab.com"}

    # Stale page showing !7 submits CI and merge after last.json already switched to open running !99
    scan(gl_home, _gl_row("export", ref="!99", state="opened", pipeline="running", sha="bbb22222"))
    for when in ("ci", "merge"):
        with pytest.raises(ValueError, match=r"now shows !99, not !7"):
            trees.tree_tell("/wt/export", json.dumps({"when": when, "note": f"for !7 ({when})", "mr": mr7}))
    assert tasks.load() == []
    done99 = _gl_row("export", ref="!99", state="merged", pipeline="success", sha="bbb22222", merged_at="2027-01-15T09:00:00Z")
    assert told([done99], T0 + 60, forge=never) == []

    # Save valid watches on !99, then confirm stale !7 submissions cannot update !99's notes either
    scan(gl_home, _gl_row("export", ref="!99", state="opened", pipeline="running", sha="bbb22222"))
    trees.tree_tell("/wt/export", json.dumps({"when": "ci", "note": "keep !99 ci", "mr": mr99}))
    trees.tree_tell("/wt/export", json.dumps({"when": "merge", "note": "keep !99 merge", "mr": mr99}))
    for when in ("ci", "merge"):
        with pytest.raises(ValueError, match=r"now shows !99, not !7"):
            trees.tree_tell("/wt/export", json.dumps({"when": when, "note": "overwrite from !7", "mr": mr7}))
    assert sorted(a["note"] for a in tasks.asked_to_be_told()) == ["keep !99 ci", "keep !99 merge"]


def test_tell_rejects_project_forge_and_host_mismatches(gl_home):
    mr7 = {"project": "org/app", "ref": "!7", "forge": "gitlab", "host": "gitlab.com"}
    other_proj = _gl_row("export", ref="!7", project="other/app", state="opened", pipeline="running")
    scan(gl_home, other_proj)
    with pytest.raises(ValueError, match=r"now shows other/app!7, not org/app!7"):
        trees.tree_tell("/wt/export", json.dumps({"when": "merge", "note": "proj mismatch", "mr": mr7}))

    other_host = _gl_row("export", ref="!7", project="org/app", state="opened", pipeline="running")
    other_host["mr"]["web_url"] = "https://gitlab.corp.test/org/app/-/merge_requests/7"
    scan(gl_home, other_host)
    with pytest.raises(ValueError, match=r"MR changed \(org/app!7\)"):
        trees.tree_tell("/wt/export", json.dumps({"when": "ci", "note": "host mismatch", "mr": mr7}))
    with pytest.raises(ValueError, match=r"MR changed \(org/app!7\)"):
        trees.tree_tell("/wt/export", json.dumps({"when": "merge", "note": "empty host mismatch", "mr": {**mr7, "host": ""}}))

    no_url = _gl_row("export", ref="!7", project="org/app", state="opened", pipeline="running")
    no_url["mr"]["web_url"] = ""
    scan(gl_home, no_url)
    with pytest.raises(ValueError, match=r"MR changed \(org/app!7\)"):
        trees.tree_tell("/wt/export", json.dumps({"when": "merge", "note": "host vanished", "mr": mr7}))
    # Non-empty malformed scan web_url (including nonnumeric/out-of-range/empty ports) is rejected without mutating watches
    good_row = _gl_row("export", ref="!7", project="org/app", state="opened", pipeline="running")
    scan(gl_home, good_row)
    trees.tree_tell("/wt/export", json.dumps({"when": "merge", "note": "keep valid", "mr": mr7}))
    for bad_url in (
        "not-a-url",
        "https://[bad/org/app/-/merge_requests/7",
        "https://gitlab.com:bad/org/app/-/merge_requests/7",
        "https://gitlab.com:99999/org/app/-/merge_requests/7",
        "https://gitlab.com:/org/app/-/merge_requests/7",
    ):
        bad_row = _gl_row("export", ref="!7", project="org/app", state="opened", pipeline="running")
        bad_row["mr"]["web_url"] = bad_url
        scan(gl_home, bad_row)
        for target in (
            {"project": "org/app", "ref": "!7", "forge": "gitlab", "web_url": ""},
            {"project": "org/app", "ref": "!7", "forge": "gitlab", "host": "gitlab.com"},
        ):
            with pytest.raises(ValueError, match=r"MR changed \(org/app!7\)"):
                trees.tree_tell("/wt/export", json.dumps({"when": "merge", "note": "should reject", "mr": target}))
    assert [(a["when"], a["note"]) for a in tasks.asked_to_be_told() if a["path"] == "/wt/export"] == [("merge", "keep valid")]
    # Both hostless matches cleanly
    scan(gl_home, no_url)
    ok_hostless = trees.tree_tell("/wt/export", json.dumps({"when": "merge", "note": "both hostless", "mr": {**mr7, "host": ""}}))
    assert ok_hostless["ok"] and any(a["note"] == "both hostless" for a in ok_hostless["asked"])


def test_tell_rejects_missing_or_malformed_payload_without_mutating_watches(gl_home):
    mr7 = {"project": "org/app", "ref": "!7", "forge": "gitlab", "host": "gitlab.com"}
    scan(gl_home, _gl_row("export", ref="!7", state="opened", pipeline="running"))
    trees.tree_tell("/wt/export", json.dumps({"when": "merge", "note": "keep original", "mr": mr7}))
    for bad_payload in (
        {"when": "ci", "note": "missing mr"},
        {"when": "merge", "note": "null mr", "mr": None},
        {"when": "merge", "note": "empty mr", "mr": {}},
        {"when": "ci", "note": "empty ref", "mr": {"project": "org/app", "ref": "", "forge": "gitlab", "host": "gitlab.com"}},
        {"when": "merge", "note": "missing host", "mr": {"project": "org/app", "ref": "!7", "forge": "gitlab"}},
        {"when": "merge", "note": "malformed url", "mr": {"project": "org/app", "ref": "!7", "forge": "gitlab", "web_url": "not-a-url"}},
        {"when": "merge", "note": "bad port", "mr": {"project": "org/app", "ref": "!7", "forge": "gitlab", "web_url": "https://gitlab.com:bad/org/app/-/merge_requests/7"}},
        {"when": "merge", "note": "oob port", "mr": {"project": "org/app", "ref": "!7", "forge": "gitlab", "web_url": "https://gitlab.com:99999/org/app/-/merge_requests/7"}},
        {"when": "merge", "note": "empty port", "mr": {"project": "org/app", "ref": "!7", "forge": "gitlab", "web_url": "https://gitlab.com:/org/app/-/merge_requests/7"}},
        {"when": "merge", "note": "bad forge", "mr": {"project": "org/app", "ref": "!7", "forge": "github", "host": "gitlab.com"}},
        {"when": "agent", "note": "agent with mr", "mr": mr7},
        {"when": "merge", "note": None, "mr": mr7},
        {"when": "merge", "note": 123, "mr": mr7},
        {"when": "merge", "note": ["bad"], "mr": mr7},
        {"when": 123, "note": "bad when", "mr": mr7},
    ):
        with pytest.raises(ValueError):
            trees.tree_tell("/wt/export", json.dumps(bad_payload))
    assert [(a["when"], a["note"]) for a in tasks.asked_to_be_told()] == [("merge", "keep original")]


def test_tell_matches_web_url_hosts_without_idn_collision_and_keeps_persisted_watches(gl_home):
    # www. + uppercase host and project case-insensitivity match via web_url and host
    gh_row = row("ghw", project="Octo/App", ref="#7", state="opened", pipeline="running")
    scan(gl_home, gh_row)
    res = trees.tree_tell(
        "/wt/ghw",
        json.dumps({"when": "ci", "note": "norm ok", "mr": {"project": "octo/app", "ref": "#7", "forge": "github",
                                                            "web_url": "https://WWW.GITHUB.COM/Octo/App/pull/7"}}),
    )
    assert res["ok"] and any(a["note"] == "norm ok" for a in res["asked"])

    # Distinct IDN host faß.de must match faß.de and reject stale fass.de (no IDNA2003 ß->ss collision)
    fass_unicode = _gl_row("idn", ref="!7", project="org/app", state="opened", pipeline="running")
    fass_unicode["mr"]["web_url"] = "https://faß.de/org/app/-/merge_requests/7"
    scan(gl_home, fass_unicode)
    with pytest.raises(ValueError, match=r"MR changed \(org/app!7\)"):
        trees.tree_tell("/wt/idn", json.dumps({"when": "merge", "note": "stale fass", "mr": {
            "project": "org/app", "ref": "!7", "forge": "gitlab", "web_url": "https://fass.de/org/app/-/merge_requests/7"}}))
    ok_idn = trees.tree_tell("/wt/idn", json.dumps({"when": "merge", "note": "live faß", "mr": {
        "project": "org/app", "ref": "!7", "forge": "gitlab", "web_url": "https://faß.de/org/app/-/merge_requests/7"}}))
    assert ok_idn["ok"] and any(a["note"] == "live faß" for a in ok_idn["asked"])

    # Expanded IPv6, IPv4-mapped IPv6, and Unicode IDN web_urls match identically and preserve previously persisted watches
    for idx, web_url in enumerate([
        "https://[2001:0db8:0:0:0:0:0:1]/org/app/-/merge_requests/7",
        "https://[::ffff:192.0.2.128]/org/app/-/merge_requests/7",
        "https://münchen.de/org/app/-/merge_requests/7",
    ]):
        name = f"host{idx}"
        r = _gl_row(name, ref="!7", project="org/app", state="opened", pipeline="running")
        r["mr"]["web_url"] = web_url
        scan(gl_home, r)
        mr_target = {"project": "org/app", "ref": "!7", "forge": "gitlab", "web_url": web_url}
        ok_ci = trees.tree_tell(f"/wt/{name}", json.dumps({"when": "ci", "note": f"ci {idx}", "mr": mr_target}))
        ok_m = trees.tree_tell(f"/wt/{name}", json.dumps({"when": "merge", "note": f"merge {idx}", "mr": mr_target}))
        assert ok_ci["ok"] and ok_m["ok"]
        # Updating the persisted watch updates in place rather than duplicating
        upd_m = trees.tree_tell(f"/wt/{name}", json.dumps({"when": "merge", "note": f"merge {idx} v2", "mr": mr_target}))
        assert upd_m["ok"] and sum(1 for a in upd_m["asked"] if a["path"] == f"/wt/{name}" and a["when"] == "merge") == 1


def test_tell_legacy_mixed_case_mr_forge_matches_without_duplicating(gl_home):
    legacy_row = row("legacy", project="Octo/App", ref="#9", state="opened", pipeline="running")
    scan(gl_home, legacy_row)
    with tasks._book() as recs:
        recs.append({
            "id": "t-legacy-forge", "ts": T0, "source": "chat", "text": "Tell me when legacy merges", "status": "open",
            "links": {"workspaces": ["legacy"], "mr": None, "issue": None, "chat": None}, "done_when": "mr_merged",
            "next_check": None, "due": None, "evidence": None, "history": [], "tell": {"note": "old"},
            "watch": {"paths": {"legacy": "/wt/legacy"}, "mr": "Octo/App#9", "mr_forge": "GitHub", "mr_host": "github.com", "mr_pinned": True},
        })
    legacy_target = {"project": "Octo/App", "ref": "#9", "forge": "github", "web_url": legacy_row["mr"]["web_url"]}
    upd_legacy = trees.tree_tell("/wt/legacy", json.dumps({"when": "merge", "note": "updated legacy", "mr": legacy_target}))
    assert upd_legacy["ok"] and [a["id"] for a in upd_legacy["asked"] if a["path"] == "/wt/legacy"] == ["t-legacy-forge"]
    assert tasks.show("t-legacy-forge")["tell"]["note"] == "updated legacy"
    merged_legacy = row("legacy", project="Octo/App", ref="#9", state="merged", pipeline="success")
    merged_legacy["mr"]["merged_at"] = "2027-01-15T09:00:00Z"
    assert [n["told"] for n in told([merged_legacy], T0 + 60)] == ["t-legacy-forge"]


def test_failed_outbox_append_persists_pending_delivery_and_retries_without_duplicates(gl_home):
    scan(gl_home, row("export"))
    t = tasks.ask_to_be_told("/wt/export", "merge", "Send Priya the link", now=T0)
    outbox_path = gl_home / "outbox.jsonl"
    outbox_path.mkdir()

    merged = row("export", state="merged", pipeline="success")
    merged["mr"]["merged_at"] = "2027-01-15T07:59:00Z"
    tasks.check([merged], ping=never, forge=never, judge=never, tell=greenlight.outbox, now=T0 + 60)

    # Task is closed, pending delivery is persisted in tasks.json
    closed = tasks.show(t["id"])
    assert closed["status"] == "done"
    assert isinstance(closed["tell"].get("pending"), dict)
    assert closed["tell"]["pending"]["told"] == t["id"]

    # Restore outbox.jsonl and tick again (even with no remaining active tasks): notice is delivered once
    outbox_path.rmdir()
    tasks.check([merged], ping=never, forge=never, judge=never, tell=greenlight.outbox, now=T0 + 120)
    sent = outbox(gl_home)
    assert len(sent) == 1 and sent[0]["told"] == t["id"]
    assert "Your note: Send Priya the link\n" in sent[0]["body"]
    assert "pending" not in tasks.show(t["id"])["tell"]

    # Next tick writes nothing more
    tasks.check([merged], ping=never, forge=never, judge=never, tell=greenlight.outbox, now=T0 + 180)
    assert len(outbox(gl_home)) == 1

    # Simulate crash after outbox append before clearing pending: deduped by task ID, never written twice
    with tasks._book() as recs:
        recs[0]["tell"]["pending"] = dict(sent[0])
    tasks.check([merged], ping=never, forge=never, judge=never, tell=greenlight.outbox, now=T0 + 240)
    assert len(outbox(gl_home)) == 1
    assert "pending" not in tasks.show(t["id"])["tell"]

    # Reopening a previously delivered tell gets a fresh delivery ID even after editing its note
    tasks.reopen(t["id"], now=T0 + 300)
    tasks.ask_to_be_told("/wt/export", "merge", "Updated note after reopen", now=T0 + 310)
    tasks.check([merged], ping=never, forge=never, judge=never, tell=greenlight.outbox, now=T0 + 360)
    sent2 = outbox(gl_home)
    assert len(sent2) == 2 and sent2[1]["told"] == f"{t['id']}:1"
    assert "Your note: Updated note after reopen\n" in sent2[1]["body"]
    assert "pending" not in tasks.show(t["id"])["tell"]

    # Duplicate capture_reply on a reopened tell also preserves seq so the next completion notifies
    tasks.reopen(t["id"], now=T0 + 400)
    tasks.capture_reply(
        "Ok.\n[task: tell me when export merges | done_when: mr_merged | links: export | tell: Chat note after reopen]",
        chat="c1", now=T0 + 410,
    )
    tasks.check([merged], ping=never, forge=never, judge=never, tell=greenlight.outbox, now=T0 + 460)
    sent3 = outbox(gl_home)
    assert len(sent3) == 3 and sent3[2]["told"] == f"{t['id']}:2"
    assert "Your note: Chat note after reopen\n" in sent3[2]["body"]


def test_pending_tell_clear_failure_does_not_abort_active_watches(gl_home, monkeypatch):
    scan(gl_home, row("a"), row("b"))
    t1 = tasks.ask_to_be_told("/wt/a", "merge", "first", now=T0)
    t2 = tasks.ask_to_be_told("/wt/b", "merge", "second", now=T0)
    merged_a = row("a", state="merged", pipeline="success")
    merged_a["mr"]["merged_at"] = "2027-01-15T07:59:00Z"
    merged_b = row("b", state="merged", pipeline="success")
    merged_b["mr"]["merged_at"] = "2027-01-15T08:00:00Z"
    # Close t1 while outbox is blocked so it has a pending delivery
    (gl_home / "outbox.jsonl").mkdir()
    tasks.check([merged_a, row("b")], ping=never, forge=never, judge=never, tell=greenlight.outbox, now=T0 + 60)
    (gl_home / "outbox.jsonl").rmdir()

    # If clearing t1's pending fails on the next tick, t2 must still be checked and delivered
    real_clear = tasks._clear_pending_tell

    def flaky_clear(tid, told_id):
        if tid == t1["id"]:
            raise OSError("disk busy")
        real_clear(tid, told_id)

    monkeypatch.setattr(tasks, "_clear_pending_tell", flaky_clear)
    tasks.check([merged_a, merged_b], ping=never, forge=never, judge=never, tell=greenlight.outbox, now=T0 + 120)
    assert tasks.show(t2["id"])["status"] == "done"
    assert {e["told"] for e in outbox(gl_home)} == {t1["id"], t2["id"]}


def test_tell_chat_pr_pinning_cross_project_dedupe_and_refless_guard(gl_home):
    pr7 = row("reuse", project="acme/widgets", ref="#7", state="opened", pipeline="running", sha="aaa11111")
    pr8_open = row("reuse", project="acme/widgets", ref="#8", state="opened", pipeline="running", sha="bbb22222")
    pr8_done = row("reuse", project="acme/widgets", ref="#8", state="merged", pipeline="success", sha="bbb22222")
    pr8_done["mr"]["merged_at"] = "2027-01-15T09:00:00Z"
    scan(gl_home, pr7)
    [chat_t7] = tasks.capture_reply(
        "Ok.\n[task: tell me when reuse merges | done_when: mr_merged | links: reuse | tell: chat 7]",
        chat="c1", now=T0,
    )
    assert (chat_t7.get("watch") or {}).get("mr") == "acme/widgets#7"
    scan(gl_home, pr8_open)
    [chat_t8] = tasks.capture_reply(
        "Ok.\n[task: tell me when reuse merges | done_when: mr_merged | links: reuse | tell: chat 8]",
        chat="c1", now=T0 + 10,
    )
    assert chat_t8["id"] != chat_t7["id"] and (chat_t8.get("watch") or {}).get("mr") == "acme/widgets#8"
    assert tasks.show(chat_t7["id"])["tell"]["note"] == "chat 7"
    asked_by_id = {a["id"]: a for a in tasks.asked_to_be_told()}
    assert asked_by_id[chat_t7["id"]]["mr"] == "acme/widgets#7" and asked_by_id[chat_t7["id"]]["mr_host"] == "github.com"
    assert asked_by_id[chat_t8["id"]]["mr"] == "acme/widgets#8"
    # Merging #8 closes only #8's watch, leaving #7 open
    sent = told([pr8_done], T0 + 30, forge=lambda *a: "opened")
    assert [n["told"] for n in sent] == [chat_t8["id"]] and tasks.show(chat_t7["id"])["status"] == "open"
    # Multi-workspace chat asks with reversed link order across different projects still deduplicate to one active ask
    scan(gl_home, row("mw-a", project="acme/widgets", ref="#70"), row("mw-b", project="acme/tools", ref="#71"))
    [mw1] = tasks.capture_reply(
        "Ok.\n[task: tell me when mw-a and mw-b merge | done_when: mr_merged | links: mw-a, mw-b | tell: first]",
        chat="c1", now=T0 + 60,
    )
    mw2 = tasks.capture_reply(
        "Ok.\n[task: notify when both merge | done_when: mr_merged | links: mw-b, mw-a | tell: second]",
        chat="c1", now=T0 + 65,
    )
    assert mw2 == [] and tasks.show(mw1["id"])["tell"]["note"] == "second"
    # A ref-less scan row on a reused workspace must not overwrite an existing PR-pinned ask
    no_mr = row("reuse", project="acme/widgets", ref="#7") | {"mr": {}}
    scan(gl_home, no_mr)
    with pytest.raises(ValueError, match="No open MR"):
        tasks.ask_to_be_told("/wt/reuse", "merge", "should not clobber 7", now=T0 + 70)
    assert tasks.show(chat_t7["id"])["tell"]["note"] == "chat 7"


def test_ci_done_waits_for_known_terminal_pipeline_status(gl_home):
    scan(gl_home, row("ciw", project="acme/widgets", ref="#7", pipeline="running", sha="aaa11111"))
    mr_ciw = {"project": "acme/widgets", "ref": "#7", "forge": "github", "host": "github.com"}
    res = trees.tree_tell("/wt/ciw", json.dumps({"when": "ci", "note": "real terminal only", "mr": mr_ciw}))
    tid = res["asked"][0]["id"]
    for non_terminal in ("nonsense", "canceling", "unknown_state", "", None):
        cur = [row("ciw", project="acme/widgets", ref="#7", pipeline=non_terminal, sha="aaa11111")]
        orchestrate.phase_tasks(cur, cur)
        assert tasks.show(tid)["status"] == "open" and outbox(gl_home) == []
    done_row = [row("ciw", project="acme/widgets", ref="#7", pipeline="success", sha="aaa11111")]
    orchestrate.phase_tasks(done_row, done_row)
    assert tasks.show(tid)["status"] == "done"
    lines = outbox(gl_home)
    assert len(lines) == 1 and lines[0]["title"] == "CI passed on ciw" and "real terminal only" in lines[0]["body"]
    for idx, (st, want) in enumerate([("failed", "CI failed"), ("canceled", "CI stopped"), ("skipped", "CI stopped"), ("manual", "CI stopped")]):
        name = f"term-{idx}"
        scan(gl_home, row(name, project="acme/widgets", ref=f"#{20 + idx}", pipeline="running", sha=f"sha{idx}"))
        tasks.ask_to_be_told(f"/wt/{name}", "ci", now=T0 + idx)
        [n] = told([row(name, project="acme/widgets", ref=f"#{20 + idx}", pipeline=st, sha=f"sha{idx}")], T0 + 60 + idx)
        assert n["title"] == f"{want} on {name}"
    # Unknown initial status (e.g. canceling on SHA A) still catches fast completion on SHA B and terminal transition on SHA A
    scan(gl_home, row("unk-b", project="acme/widgets", ref="#31", pipeline="canceling", sha="shaA"))
    [t_unk_b] = tasks.capture_reply("Ok.\n[task: tell me when unk-b CI finishes | done_when: ci_done | links: unk-b | tell: sha B]", chat="c1", now=T0)
    assert (t_unk_b.get("watch") or {}).get("ci_before") == ["shaA", "canceling"]
    [n_b] = told([row("unk-b", project="acme/widgets", ref="#31", pipeline="success", sha="shaB")], T0 + 30)
    assert n_b["title"] == "CI passed on unk-b" and "sha B" in n_b["body"]
    scan(gl_home, row("unk-a", project="acme/widgets", ref="#32", pipeline="canceling", sha="shaA"))
    tasks.capture_reply("Ok.\n[task: tell me when unk-a CI finishes | done_when: ci_done | links: unk-a | tell: sha A]", chat="c1", now=T0)
    assert told([row("unk-a", project="acme/widgets", ref="#32", pipeline="canceling", sha="shaA")], T0 + 30) == []
    [n_a] = told([row("unk-a", project="acme/widgets", ref="#32", pipeline="canceled", sha="shaA")], T0 + 60)
    assert n_a["title"] == "CI stopped on unk-a" and "sha A" in n_a["body"]


def test_pending_tell_hardening_whitelist_malformed_and_read_error(gl_home, monkeypatch):
    # Reopening an agent_stopped tell clears prior ran/pending so it doesn't immediately re-fire on an idle row
    scan(gl_home, working("r1"))
    res = trees.tree_tell("/wt/r1", json.dumps({"when": "agent", "note": "stale note"}))
    tid = res["asked"][0]["id"]
    ob = gl_home / "outbox.jsonl"
    ob.mkdir()
    orchestrate.phase_tasks([row("r1")], [row("r1")])
    assert "pending" in tasks.show(tid)["tell"]
    tasks.reopen(tid, now=T0 + 100)
    assert "pending" not in tasks.show(tid)["tell"]
    ob.rmdir()
    orchestrate.phase_tasks([row("r1")], [row("r1")])
    assert outbox(gl_home) == []
    tasks.drop(tid, reason="done", now=T0 + 110)

    # Wrong-task pending spoof is stripped without blocking valid delivery, and valid payload strips unauthorized keys
    with tasks._book() as recs:
        recs.append({"id": "t-spoof", "ts": T0, "source": "chat", "text": "spoof", "status": "done",
                     "links": {"workspaces": [], "mr": None, "issue": None, "chat": None}, "done_when": "agent_stopped",
                     "next_check": None, "due": None, "evidence": "done", "history": [],
                     "tell": {"note": "", "pending": {"told": "t-other", "title": "spoof"}}})
        recs.append({"id": "t-extra", "ts": T0, "source": "chat", "text": "extra", "status": "done",
                     "links": {"workspaces": [], "mr": None, "issue": None, "chat": None}, "done_when": "agent_stopped",
                     "next_check": None, "due": None, "evidence": "done", "history": [],
                     "tell": {"note": "", "pending": {"told": "t-extra", "title": "done", "body": "ok",
                                                      "resolve": "k1", "away": True, "ts": 123}}})
    delivered: list[dict] = []
    tasks.check([], tell=delivered.append, now=T0 + 200)
    assert "pending" not in tasks.show("t-spoof")["tell"]
    assert len(delivered) == 1 and set(delivered[0]) == {"told", "title", "body"}

    # A non-ENOENT read error inside the real _outbox_has_told reader fails closed without invoking tell()
    greenlight.outbox({"told": "t-rerr", "title": "already sent", "body": "ok"})
    with tasks._book() as recs:
        recs.append({"id": "t-rerr", "ts": T0, "source": "chat", "text": "rerr", "status": "done",
                     "links": {"workspaces": [], "mr": None, "issue": None, "chat": None}, "done_when": "agent_stopped",
                     "next_check": None, "due": None, "evidence": "done", "history": [],
                     "tell": {"note": "", "pending": {"told": "t-rerr", "title": "already sent", "body": "ok"}}})
    import builtins  # noqa: PLC0415
    real_open = builtins.open

    def fail_outbox_open(path, *args, **kwargs):
        if Path(path) == gl_home / "outbox.jsonl":
            raise OSError("transient EIO")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fail_outbox_open)
    dup_calls: list[dict] = []
    tasks.check([], tell=dup_calls.append, now=T0 + 210)
    assert dup_calls == [] and "pending" in tasks.show("t-rerr")["tell"]
    monkeypatch.setattr(builtins, "open", real_open)
    tasks.check([], tell=dup_calls.append, now=T0 + 220)
    assert dup_calls == [] and "pending" not in tasks.show("t-rerr")["tell"]

    # Hand-edited active asks with non-dict watch / watch.paths never crash asked_to_be_told or block ledger writes
    raw = json.loads((gl_home / "tasks.json").read_text())
    raw["tasks"].append({"id": "t-badw1", "ts": T0, "source": "chat", "text": "bad watch", "status": "open",
                         "links": {"workspaces": ["x"], "mr": None, "issue": None, "chat": None}, "done_when": "mr_merged",
                         "next_check": None, "due": None, "evidence": None, "history": [], "watch": "corrupt", "tell": {"note": ""}})
    raw["tasks"].append({"id": "t-badw2", "ts": T0, "source": "chat", "text": "bad paths", "status": "open",
                         "links": {"workspaces": ["y"], "mr": None, "issue": None, "chat": None}, "done_when": "mr_merged",
                         "next_check": None, "due": None, "evidence": None, "history": [], "watch": {"paths": ["not-a-dict"]}, "tell": {"note": ""}})
    (gl_home / "tasks.json").write_text(json.dumps(raw))
    tasks._TASKS_CACHE = None
    assert len(tasks.asked_to_be_told()) == 2
    assert tasks.cancel_tell("t-badw1")["status"] == "dropped"
    assert tasks.cancel_tell("t-badw2")["status"] == "dropped"


def test_asked_rev_monotonically_orders_save_and_cancel(gl_home):
    scan(gl_home, row("a"))
    assert tasks.asked_state() == ([], 0)
    mr_a = {"project": "octo/app", "ref": "#7", "forge": "github", "host": "github.com"}
    r_save = trees.tree_tell("/wt/a", json.dumps({"when": "merge", "note": "v1", "mr": mr_a}))
    assert r_save["asked_rev"] == 1
    asked1, rev1 = tasks.asked_state()
    assert rev1 == 1 and len(asked1) == 1
    # Unrelated non-tell task writes do NOT bump asked_rev (avoids busting dashboard stream heartbeats)
    tasks.add("plain task", done_when="manual", workspaces=["a"], now=T0)
    assert tasks.asked_state()[1] == rev1
    r_cancel = trees.tree_tell("/wt/a", json.dumps({"cancel": asked1[0]["id"]}))
    assert r_cancel["asked_rev"] == rev1 + 1
    assert tasks.asked_state() == ([], r_cancel["asked_rev"])

