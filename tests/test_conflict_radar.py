"""Tests for scripts/conflict_radar.py: the hunk parser, sibling overlaps over real git worktrees, ignore globs, the
state card, the dispatch brief, the board line, and the orchestrator's merge/dispatch ordering."""
import json
import os
import subprocess
from unittest import mock

import pytest

import conflict_radar as cr
import ws_state


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture()
def repo(git_repo, tmp_path):
    """An origin with main, a clone, and a factory for sibling worktrees branched off origin/main."""
    origin, src = git_repo("origin.git", bare=True), git_repo("src")  # conftest's fixture sets the committer identity
    git(src, "remote", "add", "origin", str(origin))
    (src / "a.py").write_text("".join(f"def f{i}():\n    return {i}\n" for i in range(60)))
    (src / "b.py").write_text("x = 1\n")
    (src / "Cargo.lock").write_text("".join(f"dep{i}\n" for i in range(20)))
    git(src, "add", ".")
    git(src, "commit", "-qm", "init")
    git(src, "push", "-q", "origin", "main")

    def worktree(name):
        p = tmp_path / name
        git(src, "worktree", "add", "-q", "-b", name, str(p), "origin/main")
        return p
    return worktree


def edit(p, lo, hi, file="a.py", commit=True):
    lines = (p / file).read_text().splitlines(True)
    for i in range(lo - 1, hi):
        lines[i] = lines[i].rstrip("\n") + "  # edited\n"
    (p / file).write_text("".join(lines))
    if commit:
        git(p, "commit", "-qam", f"edit {file} {lo}-{hi}")


def row(name, p, iid, step="ci_green", owner="agent", **kw):
    return {"id": f"id-{name}", "name": name, "card": name, "path": str(p), "branch": name, "forge": "github",
            "project": "octo/app", "repo_id": "repo-1", "goal": f"Merge #{iid}: {name}", "comment": "", "linked_mr": iid,
            "agent": {"state": "none", "type": None, "last": ""}, "life": {"at": kw.pop("at", "2.1")},
            "next": {"step": step, "owner": owner, "action": f"{step} {name}", **kw.pop("nxt", {})},
            "mr": {"iid": iid, "ref": f"#{iid}", "title": name, "state": "opened", "role": "author", "sha": "abc",
                   "target_branch": "main", "source_branch": name, "pipeline": "success", "conflicts": False,
                   "threads": 0, "failed_jobs": [], "todo_threads": [], **kw.pop("mrx", {})}} | kw


# ---- parsing


def test_parse_hunks_ranges_contexts_and_tricky_lines():
    diff = "\n".join([
        "diff --git a/x.py b/x.py", "index 1..2 100644", "--- a/x.py", "+++ b/x.py",
        "@@ -10,3 +10,2 @@ def build():", "-a", "--- not a header", "-c", "+A", "+B",
        "@@ -40 +39 @@ class K:", "-z", "+Z",
        "@@ -50,0 +50,2 @@", "+new1", "+++ not a header either",
        "diff --git a/gone.py b/gone.py", "deleted file mode 100644", "--- a/gone.py", "+++ /dev/null", "@@ -1,2 +0,0 @@", "-1", "-2",
        "diff --git a/new.py b/new.py", "new file mode 100644", "--- /dev/null", "+++ b/new.py", "@@ -0,0 +1 @@", "+hi",
        "\\ No newline at end of file",
        'diff --git "a/sp ace\\303\\251.py" "b/sp ace\\303\\251.py"', '--- "a/sp ace\\303\\251.py"', '+++ "b/sp ace\\303\\251.py"',
        "@@ -5 +5 @@", "-q", "+Q",
    ])
    h = cr.parse_hunks(diff)
    assert h["x.py"] == [(10, 12, "def build():"), (40, 40, "class K:"), (50, 50, "")]
    assert h["gone.py"] == [(1, 2, "")]
    assert h["new.py"] == [(0, 0, "")]
    assert h["sp aceé.py"] == [(5, 5, "")]
    assert set(h) == {"x.py", "gone.py", "new.py", "sp aceé.py"}  # "--- not a header" was a removed line, not a file
    assert cr.parse_hunks("") == {} and cr.parse_hunks(None) == {}


def test_near_buffer_and_compare_classification():
    assert cr.near((10, 12), (15, 20), 3) and not cr.near((10, 12), (16, 20), 3)
    assert cr.near((10, 12), (12, 12), 0) and not cr.near((10, 12), (13, 13), 0)
    mine = {"a.py": [(10, 12, "def f")], "b.py": [(1, 1, "")], "c.py": [(5, 5, "")], "Cargo.lock": [(1, 1, "")]}
    theirs = {"a.py": [(14, 14, "def g")], "b.py": [(40, 41, "")], "Cargo.lock": [(1, 1, "")], "d.py": [(5, 5, "")]}
    files = cr.compare(mine, theirs, cr.DEFAULT_IGNORE, 3)
    assert [(f["path"], f["severity"]) for f in files] == [("a.py", cr.HUNK), ("b.py", cr.FILE)]
    assert files[0]["lines"] == [[10, 12]] and files[0]["sibling_lines"] == [[14, 14]] and files[0]["context"] == ["def f", "def g"]
    assert files[1]["lines"] == [[1, 1]] and files[1]["sibling_lines"] == [[40, 41]]
    assert cr.compare(mine, theirs, (), 0)[0]["path"] == "Cargo.lock"  # an empty ignore list compares lockfiles too


def test_options_ignore_globs_and_bad_config():
    assert cr.options({})["ignore"] == cr.DEFAULT_IGNORE and cr.options({})["buffer"] == 3
    o = cr.options({"conflict_radar": {"ignore": ["docs/*", "*.snap"], "buffer": "5", "defer": False, "enabled": False}})
    assert o == {"enabled": False, "ignore": ("docs/*", "*.snap"), "buffer": 5, "defer": False}
    assert cr.options({"conflict_radar": {"buffer": "x"}})["buffer"] == 3
    assert cr.options({"conflict_radar": "nonsense"})["enabled"] is True
    for p in ("Cargo.lock", "web/package-lock.json", "go.sum", "CHANGELOG.md", "sub/poetry.lock", "x/y.lock"):
        assert cr.ignored(p, cr.DEFAULT_IGNORE), p
    assert not cr.ignored("src/lock.py", cr.DEFAULT_IGNORE) and not cr.ignored("CHANGELOG.md.bak", cr.DEFAULT_IGNORE)
    assert cr.ignored("docs/a.md", ("docs/*",)) and not cr.ignored("src/docs.md", ("docs/*",))


# ---- real worktrees


def test_overlapping_vs_disjoint_hunks_dirty_and_untracked(repo):
    one, two, three = repo("one"), repo("two"), repo("three")
    edit(one, 10, 12)
    edit(two, 14, 15, commit=False)  # uncommitted: still in the diff against the merge base
    edit(three, 100, 102)
    (two / "new.py").write_text("print(1)\n")  # untracked on two and three: add/add
    (three / "new.py").write_text("print(2)\n")
    rows = [row("one", one, 1), row("two", two, 2), row("three", three, 3)]
    found = cr.radar(rows)
    by = {k: {o["ws"]: o for o in v} for k, v in found.items()}
    assert by["id-one"]["two"]["severity"] == cr.HUNK  # 10-12 vs 14-15: within the 3-line buffer
    assert by["id-one"]["two"]["files"][0]["lines"] == [[10, 12]] and by["id-one"]["two"]["files"][0]["sibling_lines"] == [[14, 15]]
    assert by["id-two"]["one"]["files"][0]["lines"] == [[14, 15]]  # each side sees its own lines first
    assert by["id-one"]["three"]["severity"] == cr.FILE  # same file, far apart
    assert {(f["path"], f["severity"]) for f in by["id-two"]["three"]["files"]} == {("a.py", cr.FILE), ("new.py", cr.HUNK)}
    assert by["id-two"]["three"]["severity"] == cr.HUNK and by["id-two"]["three"]["n_hunk_files"] == 1
    assert [o["ws"] for o in found["id-one"]] == ["two", "three"]  # hunk conflicts first
    assert by["id-one"]["two"]["files"][0]["context"]  # the hunk header's function context


def test_disjoint_files_ignore_globs_and_config_override(repo):
    one, two = repo("one"), repo("two")
    edit(one, 1, 3, file="Cargo.lock")
    edit(two, 2, 4, file="Cargo.lock")
    edit(one, 1, 1, file="b.py")
    edit(two, 50, 52)
    rows = [row("one", one, 1), row("two", two, 2)]
    assert cr.radar(rows) == {}  # only the lockfile is shared: boilerplate
    found = cr.radar(rows, {"conflict_radar": {"ignore": []}})
    assert found["id-one"][0]["files"][0]["path"] == "Cargo.lock" and found["id-one"][0]["severity"] == cr.HUNK
    assert cr.radar(rows, {"conflict_radar": {"enabled": False, "ignore": []}}) == {}
    assert cr.radar(rows, {"conflict_radar": {"ignore": [], "buffer": 0}})["id-one"][0]["severity"] == cr.HUNK  # 1-3 vs 2-4


def test_siblings_need_same_repo_active_rows_and_distinct_work(repo, tmp_path):
    one, two, same = repo("one"), repo("two"), repo("same-mr")
    for p in (one, two, same):
        edit(p, 10, 12)
    base = [row("one", one, 1), row("two", two, 2)]
    assert set(cr.radar(base)) == {"id-one", "id-two"}
    assert cr.radar([base[0], {**base[1], "repo_id": "repo-2"}]) == {}  # another repository
    assert cr.radar([base[0], row("two", two, 2, step="parked", owner="parked")]) == {}
    assert cr.radar([base[0], row("two", two, 2, mrx={"state": "merged"})]) == {}
    assert cr.radar([base[0], row("two", two, 2, path=str(tmp_path / "missing"))]) == {}
    assert cr.radar([base[0], row("same-mr", same, 1)]) == {}  # two worktrees of one MR are the same work
    no_mr = [{**row("one", one, 1), "mr": None}, {**row("two", two, 2), "mr": None, "branch": "two"}]
    assert set(cr.radar(no_mr)) == {"id-one", "id-two"}  # free-form work: siblings by branch
    assert cr.radar([{**no_mr[0], "repo_id": None}, {**no_mr[1], "repo_id": None}])  # falls back to forge+project


def tree_state(p):
    index = git(p, "rev-parse", "--path-format=absolute", "--git-path", "index").strip()
    return (git(p, "--no-optional-locks", "status", "--porcelain=v2", "--untracked-files=all"), git(p, "rev-parse", "HEAD"),
            os.stat(index).st_mtime_ns, (p / "a.py").read_text())


def test_radar_is_read_only(repo):
    one, two = repo("one"), repo("two")
    edit(one, 10, 12)
    edit(two, 11, 11, commit=False)
    (two / "untracked.txt").write_text("u\n")
    for p in (one, two):  # b.py is stat-dirty but unchanged: a refreshing `git diff` would rewrite the index
        os.utime(p / "b.py", ns=(os.stat(p / "b.py").st_mtime_ns - 10**9,) * 2)
    before = {p: tree_state(p) for p in (one, two)}
    assert cr.radar([row("one", one, 1), row("two", two, 2)])
    assert {p: tree_state(p) for p in (one, two)} == before


def test_changes_without_a_base_or_git_is_inconclusive(tmp_path):
    (tmp_path / "plain").mkdir()
    assert cr.changes({"path": str(tmp_path / "plain"), "mr": {"target_branch": "main"}}) is None
    with mock.patch.object(ws_state, "git", return_value=None):
        assert cr.changes({"path": str(tmp_path), "mr": {}}) is None


# ---- scan rows, the card, the brief, the board


def test_annotate_sets_rows_and_card_persists(repo, gl_home):
    one, two = repo("one"), repo("two")
    edit(one, 10, 12)
    edit(two, 12, 13)
    rows = [row("one", one, 1), row("two", two, 2), row("idle", one, 3, step="parked", owner="parked")]
    n = cr.annotate(rows)
    assert n == {"rows": 2, "hunk": 2, "file": 0}
    assert rows[2]["overlaps"] == [] and rows[0]["overlaps"][0]["ws"] == "two"
    events = [json.loads(line) for line in (gl_home / "diag" / "events.jsonl").read_text().splitlines()]
    span = next(e for e in events if e["kind"] == "radar")
    assert span["ok"] and span["hunk"] == 2 and span["flagged"] == 2 and span["rows"] == 3
    assert "two" not in json.dumps(span) and str(one) not in json.dumps(span)  # counts only: no names or paths in the trail
    c, _ = ws_state.observe(rows[0], recs=[])
    assert c["overlaps"][0]["ws"] == "two" and c["overlaps"][0]["severity"] == cr.HUNK
    assert ws_state.load(rows[0]["card"])["overlaps"] == rows[0]["overlaps"]
    assert "overlaps: hunk_conflict with two" in ws_state.summary(ws_state.load(rows[0]["card"]))
    stale = {k: v for k, v in rows[0].items() if k != "overlaps"}  # a scan where the radar failed keeps the last radar
    assert ws_state.observe(stale, recs=[])[0]["overlaps"] == rows[0]["overlaps"]
    rows[0]["overlaps"] = []
    assert ws_state.observe(rows[0], recs=[])[0]["overlaps"] == []
    assert ws_state.blank("x")["overlaps"] == []


def test_scan_finish_runs_radar_on_full_scans_and_keeps_it_on_one_row_scans(repo, gl_home):
    import greenlight
    one, two = repo("one"), repo("two")
    edit(one, 10, 12)
    edit(two, 12, 13)
    rows = [row("one", one, 1), row("two", two, 2)]
    greenlight._finish_rows(rows, {}, None, save=False)  # a full scan compares siblings
    flagged = {r["id"]: r["overlaps"] for r in rows}
    assert flagged["id-one"][0]["ws"] == "two" and flagged["id-two"][0]["ws"] == "one"
    prev = {r["id"]: r for r in rows}
    single = [row("one", one, 1)]  # a --workspace scan sees one row: no siblings, so it keeps the full scan's radar
    with mock.patch.object(cr, "annotate", side_effect=AssertionError("radar ran on a one-row scan")):
        greenlight._finish_rows(single, prev, "id-one", save=False)
    assert single[0]["overlaps"] == flagged["id-one"]
    fresh = [row("three", one, 3)]  # nothing from a full scan yet: no `overlaps` key, not a fake empty list
    greenlight._finish_rows(fresh, prev, "id-three", save=False)
    assert "overlaps" not in fresh[0]


def test_annotate_survives_a_failing_radar(gl_home):
    rows = [{"id": "a"}]
    with mock.patch.object(cr, "radar", side_effect=RuntimeError("boom")), pytest.raises(RuntimeError):
        cr.annotate(rows)
    events = [json.loads(line) for line in (gl_home / "diag" / "events.jsonl").read_text().splitlines()]
    assert next(e for e in events if e["kind"] == "radar")["err"] == "RuntimeError"
    assert "overlaps" not in rows[0]


def overlap(sib, severity=cr.HUNK, path="a.py"):
    f = {"path": path, "severity": severity, "lines": [[10, 12]], "sibling_lines": [[13, 14]], "context": ["def f4():"]}
    return {"ws": sib, "card": sib, "id": f"id-{sib}", "branch": sib, "mr": "#9", "step": "verified", "severity": severity,
            "n_files": 6, "n_hunk_files": 1 if severity == cr.HUNK else 0, "files": [f, {**f, "path": "b.py", "severity": cr.FILE}]}


def test_brief_warning_short_and_counts():
    assert cr.brief_warning([]) == "" and cr.brief_warning(None) == "" and cr.short(None) == ""
    text = cr.brief_warning([overlap("two"), overlap("three", cr.FILE)])
    assert text.startswith("SIBLING OVERLAP RADAR")
    assert "- HUNK CONFLICT with two (#9, branch two, at verified): a.py (yours L10-12 vs theirs L13-14, in def f4():); b.py (disjoint edits) (+2 more files)" in text
    assert "- file overlap with three" in text
    assert len(cr.brief_warning([overlap(f"s{i}") for i in range(40)], cap=500)) == 500
    assert cr.short([overlap("two"), overlap("three", cr.FILE), overlap("four")]) == "hunk conflict with two, four; file overlap with three"
    assert cr.short([overlap(f"s{i}") for i in range(5)]) == "hunk conflict with s0, s1, s2 (+2)"
    assert cr.counts([overlap("a"), overlap("b", cr.FILE), "junk"]) == {"hunk": 1, "file": 1} and cr.counts("x") == {"hunk": 0, "file": 0}
    assert cr._lines([[0, 0], [4, 4], [5, 9]]) == "new file, L4, L5-9"


def test_dispatch_brief_carries_the_overlap_warning(gl_home):
    import orchestrate
    r = {"id": "id-x", "name": "x", "card": "x", "project": "", "goal": "do x", "next": {"step": "freeform", "owner": "agent", "action": "work"},
         "overlaps": [overlap("two")]}
    text = orchestrate.brief(r, ws_state.blank("x"))
    assert "SIBLING OVERLAP RADAR" in text and "HUNK CONFLICT with two" in text
    assert text.index("SIBLING OVERLAP RADAR") < text.index("WORKSPACE STATE")
    card = ws_state.blank("x") | {"overlaps": [overlap("card-sib", cr.FILE)]}
    assert "file overlap with card-sib" in orchestrate.brief({**r, "overlaps": None}, card)  # the card's when the row has none
    assert "SIBLING OVERLAP RADAR" not in orchestrate.brief({**r, "overlaps": []}, card)  # the scan's (newer) empty radar wins


def test_board_and_snapshot_puck_show_overlaps(gl_home):
    import dash
    import greenlight
    rows = [{"id": n, "name": n, "project": "o/g", "path": "/w/" + n, "branch": n, "goal": f"do {n}", "agent": {"state": "idle", "idle_h": None},
             "next": {"step": "freeform", "owner": "me", "action": n + " act"}, "overlaps": ov}
            for n, ov in (("q", [overlap("m")]), ("m", []))]
    (gl_home / "last.json").write_text(json.dumps({"ts": 1, "rows": rows}))
    live = {n: ({"worktreeId": n, "displayName": n, "path": "/w/" + n, "repo": "g", "branch": "refs/heads/" + n}, {}) for n in ("q", "m")}
    with mock.patch.object(dash, "live_agents", return_value=live):
        lines = dash.board().splitlines()
        snap = dash.snapshot()
    assert any(line.startswith("- q ") and line.endswith(" · overlap: hunk conflict with m") for line in lines), lines
    assert not any("overlap" in line for line in lines if line.startswith("- m "))
    pucks = {p["name"]: p for p in snap["pucks"]}
    assert pucks["q"]["overlap_counts"] == {"hunk": 1, "file": 0}
    assert pucks["q"]["overlaps"][0]["ws"] == "m"
    assert "overlaps" not in pucks["m"] and "overlap_counts" not in pucks["m"]
    # report.html also renders overlap warnings and escapes sibling names
    rows[0]["overlaps"] = [overlap("m<tag>")]
    html = greenlight.report({"ts": 1, "rows": rows, "skipped": 0, "gone": []})
    assert "overlap: hunk conflict with m&lt;tag&gt;" in html and "m<tag>" not in html


# ---- orchestrator ordering


def merge_row(name, iid, at="5.1"):
    return row(name, "/nonexistent", iid, step="merge", owner="greenlight", at=at, nxt={"cmd": ["gh", "pr", "merge", str(iid), "--squash"]})


def test_progress_landing_and_no_hunk_deferrals():
    lead = merge_row("lead", 1)
    low = row("low", "/nonexistent", 2, at="2.1", overlaps=[overlap("lead")])
    lead["overlaps"] = [overlap("low")]
    assert cr.landing(lead) == "merging" and cr.landing(low) == "" and cr.progress(lead) > cr.progress(low)
    assert cr.landing(row("v", "/n", 3, step="verified")) == "verifying"
    assert cr.deferrals([lead, low]) == {}  # hunk overlaps never defer siblings
    low_file = {**low, "overlaps": [overlap("lead", cr.FILE)]}
    assert cr.deferrals([lead, low_file]) == {}
    va = row("va", "/n", 4, step="verified", at="4.2", overlaps=[overlap("vb")])
    vb = row("vb", "/n", 5, step="verified", at="4.1", overlaps=[overlap("va")])
    assert cr.progress(va) > cr.progress(vb) and cr.deferrals([va, vb]) == {}


def test_order_acts_puts_the_further_along_sibling_first():
    a, b, c = merge_row("a-behind", 1, at="5.0"), merge_row("b-ahead", 2, at="5.1"), row("c-alone", "/n", 3)
    a["overlaps"], b["overlaps"] = [overlap("b-ahead")], [overlap("a-behind")]
    b["mr"]["approvals"] = 2
    acts = [{"ws": "c-alone", "id": "id-c-alone", "do": "dispatch"},
            {"ws": "a-behind", "id": "id-a-behind", "do": "cmd", "cmd": a["next"]["cmd"]},
            {"ws": "x", "id": "id-x", "do": "skip"},
            {"ws": "b-ahead", "id": "id-b-ahead", "do": "cmd", "cmd": b["next"]["cmd"]}]
    out = cr.order_acts(acts, [a, b, c])
    assert [x["ws"] for x in out] == ["c-alone", "b-ahead", "x", "a-behind"]
    assert cr.order_acts(acts, [a, c]) == acts  # one overlapping act: nothing to order
    b["life"] = {"at": "5.0"}
    b["mr"]["approvals"] = 0
    assert [x["ws"] for x in cr.order_acts(acts, [a, b, c])] == ["c-alone", "a-behind", "x", "b-ahead"]  # a tie: by name


def test_orchestrator_plan_orders_without_hunk_deferrals(gl_home):
    import greenlight
    import orchestrate
    lead = merge_row("lead", 1)
    low = row("low", "/nonexistent", 2, at="2.1", step="ci_green", owner="agent")
    other = row("other", "/nonexistent", 3, at="3.1", step="ci_green", owner="agent")
    lead["overlaps"], low["overlaps"] = [overlap("low")], [overlap("lead")]
    with mock.patch.object(greenlight, "CONFIG", {**greenlight.CONFIG, "agents": ["claude"]}):
        acts = orchestrate.plan_tick([low, other, lead], {}, judge=False)
        by = {a["ws"]: a for a in acts}
        assert by["low"]["do"] == "dispatch" and by["other"]["do"] == "dispatch" and by["lead"]["do"] == "cmd"
        assert [a["ws"] for a in acts] == ["lead", "other", "low"]  # further-along sibling ordered first
        # both merging: the further-along merges first, whatever the scan's order
        behind, ahead = merge_row("behind", 4, at="5.0"), merge_row("ahead", 5, at="5.2")
        behind["overlaps"], ahead["overlaps"] = [overlap("ahead")], [overlap("behind")]
        assert [a["ws"] for a in orchestrate.plan([behind, ahead], {}, judge=False) if a["do"] == "cmd"] == ["behind", "ahead"]
        assert [a["ws"] for a in orchestrate.plan_tick([behind, ahead], {}, judge=False) if a["do"] == "cmd"] == ["ahead", "behind"]


def test_a_parked_stack_base_holds_no_child(gl_home):
    """A stack base parked on an unanswered user fork releases its child; answered 'dispatch again', the wait holds."""
    import fullsend
    import greenlight
    import orchestrate
    base = row("base", "/nonexistent", 1, step="verified", at="4.1")
    child = row("child", "/nonexistent", 2, at="2.1", mrx={"target_branch": "base"})
    with mock.patch.object(greenlight, "CONFIG", {**greenlight.CONFIG, "agents": ["claude"]}):
        assert orchestrate.plan_tick([base, child], {}, judge=False)[-1]["why"].startswith("deferred: stacked on base")
        c = ws_state.load("base")
        c["forks"][orchestrate.sig(base)] = {"choice": "ask the user", "provider": "rule", "ts": 100, "done": True, "ping_key": "@stuck:base:q"}
        ws_state.save(c)
        acts = {a["ws"]: a for a in orchestrate.plan_tick([base, child], {}, judge=False)}
        assert acts["child"]["do"] == "dispatch" and acts["base"]["do"] == "fork"
        with mock.patch.object(ws_state, "decision_records", lambda: [{"key": "@stuck:base:q", "answered": 200, "choice": 0}]):
            acts = {a["ws"]: a for a in orchestrate.plan_tick([base, child], {}, judge=False)}
        assert acts["child"]["why"].startswith("deferred: stacked on base")
        c["forks"][orchestrate.sig(base)] |= {"provider": "haiku"}
        ws_state.save(c)
        fullsend.set_member(base["path"], "base", "base", True, wid="id-base", branch="base")
        assert {a["ws"]: a for a in orchestrate.plan_tick([base, child], {}, judge=False)}["child"]["why"].startswith("deferred: stacked on")
        c["forks"][orchestrate.sig(base)] |= {"rejudge_fails": orchestrate.REJUDGE_TRIES, "rejudged": True}
        ws_state.save(c)
        assert {a["ws"]: a for a in orchestrate.plan_tick([base, child], {}, judge=False)}["child"]["do"] == "dispatch"


def test_one_read_of_the_answers_per_plan(gl_home):
    """parked() and plan() see the same answers: a reply landing mid-plan can't both release child and launch base."""
    import greenlight
    import orchestrate
    base = row("base", "/nonexistent", 1, step="verified", at="4.1")
    child = row("child", "/nonexistent", 2, at="2.1", mrx={"target_branch": "base"})
    c = ws_state.load("base")
    c["forks"][orchestrate.sig(base)] = {"choice": "ask the user", "provider": "rule", "ts": 100, "done": True, "ping_key": "@stuck:base:q"}
    ws_state.save(c)
    later = [{"key": "@stuck:base:q", "answered": 200, "choice": 0}]
    reads = iter([[]])  # unanswered at the first read, "dispatch again" by any later one
    with mock.patch.object(greenlight, "CONFIG", {**greenlight.CONFIG, "agents": ["claude"]}), \
            mock.patch.object(ws_state, "decision_records", lambda: next(reads, later)):
        acts = {a["ws"]: a for a in orchestrate.plan_tick([base, child], {}, judge=False)}
    assert acts["child"]["do"] == "dispatch" and acts["base"]["verdict"]["choice"] == "ask the user"

def test_parse_hunks_binary_and_malformed_recovery(repo):
    diff = "\n".join([
        "diff --git a/trunc.py b/trunc.py", "--- a/trunc.py", "+++ b/trunc.py", "@@ -1,3 +1,3 @@", "-only-one",
        "diff --git a/ok.py b/ok.py", "--- a/ok.py", "+++ b/ok.py", "@@ -5,1 +5,1 @@ def f():", " ctx", "-a", "+b",
        "diff --git a/a and b.png b/a and b.png", "Binary files a/a and b.png and b/a and b.png differ",
        "diff --git a/new.bin b/new.bin", "Binary files /dev/null and b/new.bin differ",
        "diff --git a/old.bin b/old.bin", "Binary files a/old.bin and /dev/null differ",
    ])
    h = cr.parse_hunks(diff)
    assert h["trunc.py"] == [(1, 3, "")]
    assert h["ok.py"] == [(5, 5, "def f():")]  # recovered immediately after truncated hunk
    assert h["a and b.png"] == [(0, 0, "binary")]
    assert h["new.bin"] == [(0, 0, "binary")] and h["old.bin"] == [(0, 0, "binary")]
    # real worktrees modifying a binary file flag a hunk_conflict and format cleanly in brief_warning
    one, two = repo("bin-one"), repo("bin-two")
    (one / "img.bin").write_bytes(b"\x00\x01\x02")
    (two / "img.bin").write_bytes(b"\x00\x09\x08")
    git(one, "add", "img.bin")
    git(one, "commit", "-qm", "add bin 1")
    git(two, "add", "img.bin")
    git(two, "commit", "-qm", "add bin 2")
    found = cr.radar([row("bin-one", one, 10), row("bin-two", two, 11)])
    assert found["id-bin-one"][0]["severity"] == cr.HUNK
    assert found["id-bin-one"][0]["files"][0]["context"] == ["binary"]
    assert "img.bin (binary)" in cr.brief_warning(found["id-bin-one"])


def test_missing_repo_identity_never_groups_unrelated_rows(repo):
    one, two = repo("u1"), repo("u2")
    edit(one, 10, 12)
    edit(two, 10, 12)
    a = {**row("u1", one, 1), "repo_id": "", "forge": "", "project": ""}
    b = {**row("u2", two, 2), "repo_id": None, "forge": None, "project": None}
    assert cr.repo_key(a) == "" and cr.repo_key(b) == ""
    assert cr.radar([a, b]) == {}


def test_landing_ignores_held_waiting_and_escalated_siblings(gl_home):
    import greenlight
    import orchestrate
    low = row("low", "/nonexistent", 2, at="2.1", step="ci_green", owner="agent", overlaps=[overlap("lead")])
    # merge waiting on human (hold/solo/blocked) or reviewers or dependency is NOT actively landing
    for owner in ("me", "reviewers", "dependency", "agent"):
        waiting = row("lead", "/nonexistent", 1, step="merge", owner=owner, at="5.1",
                      nxt={"cmd": ["gh", "pr", "merge", "1", "--squash"]}, overlaps=[overlap("low")])
        assert cr.landing(waiting) == "" and cr.deferrals([waiting, low]) == {}
    # checked-merge command IS actively merging unless held
    checked = row("lead", "/nonexistent", 1, step="merge", owner="greenlight", at="5.1",
                  nxt={"cmd": ["python3", "audit.py", "checked-merge", "github", "o/r", "1", "main", "sha", "oid", "gh", "pr", "merge"]},
                  overlaps=[overlap("low")])
    assert cr.landing(checked) == "merging" and cr.deferrals([checked, low]) == {}
    held_intent = {**checked, "_intents": {"is_held": True}}
    assert cr.landing(held_intent) == "" and cr.deferrals([held_intent, low]) == {}
    # verified escalated to human or back to builder (phase=fix) is NOT actively verifying; working IS
    assert cr.landing(row("v", "/n", 3, step="verified", owner="me")) == ""
    assert cr.landing(row("v", "/n", 3, step="verified", owner="agent", mrx={"verify": {"phase": "fix"}})) == ""
    assert cr.landing(row("v", "/n", 3, step="verified", owner="working")) == "verifying"
    # plan_tick respects (hold) in goal text even without _intents cached on the row
    held_goal = {**merge_row("lead", 1), "goal": "Merge #1 (hold)", "overlaps": [overlap("low")]}
    with mock.patch.object(greenlight, "CONFIG", {**greenlight.CONFIG, "agents": ["claude"]}):
        acts = orchestrate.plan_tick([low, held_goal], {}, judge=False)
        by = {a["ws"]: a for a in acts}
        assert by["lead"]["do"] == "skip" and "hold" in by["lead"]["why"]
        assert by["low"]["do"] == "dispatch"


def test_plan_tick_orders_overlapping_dispatches_before_cap(gl_home):
    import greenlight
    import orchestrate
    # alphabetically earlier "a-behind" must not steal the sole dispatch slot from further-along "b-ahead"
    behind = row("a-behind", "/nonexistent", 1, at="2.1", step="ci_green", owner="agent", overlaps=[overlap("b-ahead", cr.FILE)])
    ahead = row("b-ahead", "/nonexistent", 2, at="4.2", step="threads", owner="agent", overlaps=[overlap("a-behind", cr.FILE)])
    with mock.patch.object(greenlight, "CONFIG", {**greenlight.CONFIG, "agents": ["claude"]}), \
         mock.patch.dict(orchestrate.OPTS, {"max_dispatch": 1}):
        acts = orchestrate.plan_tick([behind, ahead], {}, judge=False)
    by = {a["ws"]: a for a in acts}
    assert by["b-ahead"]["do"] == "dispatch"
    assert by["a-behind"]["do"] == "skip" and "dispatch cap" in by["a-behind"]["why"]


def test_ws_state_overlaps_indexed_and_cleared_on_branch_switch(repo, gl_home):
    one = repo("one")
    r = row("one", one, 1, overlaps=[overlap("two")])
    card, _ = ws_state.observe(r, recs=[])
    assert "hunk_conflict" in ws_state.text_of(card) and "two" in ws_state.text_of(card)
    # switching branch when radar didn't run (overlaps omitted) clears stale overlaps
    r2 = {k: v for k, v in r.items() if k != "overlaps"} | {"branch": "other-branch"}
    card2, _ = ws_state.observe(r2, recs=[])
    assert card2["overlaps"] == []


def test_cli_show_json_and_missing_snapshot(repo, gl_home, capsys, monkeypatch):
    # missing last.json prints cleanly instead of crashing
    monkeypatch.setattr("sys.argv", ["conflict_radar.py", "show"])
    cr.main()
    assert "no overlaps" in capsys.readouterr().out
    # invalid subcommand exits with usage docstring
    monkeypatch.setattr("sys.argv", ["conflict_radar.py", "bogus"])
    with pytest.raises(SystemExit):
        cr.main()
    # populated last.json renders both human and --json output
    one, two = repo("cli-one"), repo("cli-two")
    edit(one, 10, 12)
    edit(two, 11, 13)
    rows = [row("cli-one", one, 1), row("cli-two", two, 2)]
    (gl_home / "last.json").write_text(json.dumps({"ts": 1, "rows": rows}))
    monkeypatch.setattr("sys.argv", ["conflict_radar.py", "show"])
    cr.main()
    out = capsys.readouterr().out
    assert "cli-one: hunk conflict with cli-two" in out and "a.py hunk_conflict" in out
    monkeypatch.setattr("sys.argv", ["conflict_radar.py", "show", "--json"])
    cr.main()
    data = json.loads(capsys.readouterr().out)
    assert data["id-cli-one"][0]["ws"] == "cli-two" and data["id-cli-one"][0]["severity"] == cr.HUNK


def test_a_stacked_pr_waits_while_an_agent_still_changes_its_base():
    base = row("single-feed", "/n", 318, owner="agent")
    child = row("floor-followups", "/n", 319, mrx={"target_branch": "single-feed"})
    d = cr.deferrals([base, child])
    assert set(d) == {"id-floor-followups"} and "stacked on single-feed (#318)" in d["id-floor-followups"]
    assert cr.deferrals([{**base, "next": {**base["next"], "owner": "me"}}, child]) == {}  # base settled: the child moves
    merged = {**base, "mr": {**base["mr"], "state": "merged"}}
    assert cr.deferrals([merged, child]) == {}  # a merged base is the cascade's job, not a wait


def test_a_stack_is_matched_within_one_repo():
    base = row("feature", "/n", 10, owner="agent") | {"project": "octo/other", "repo_id": "repo-2"}
    child = row("child", "/n", 11, mrx={"target_branch": "feature"})
    assert cr.deferrals([base, child]) == {}  # another repo's `feature` isn't this PR's base
    base |= {"project": "octo/app", "repo_id": None, "forge": "gitlab"}
    child |= {"repo_id": None}
    assert cr.deferrals([base, child]) == {}  # nor is the same path's on another forge
    base |= {"forge": "github"}
    assert set(cr.deferrals([base, child])) == {"id-child"}


def test_a_stack_and_a_hunk_conflict_never_hold_each_other():
    base = row("base", "/n", 20, owner="agent")
    child = row("child", "/n", 21, step="verified", mrx={"target_branch": "base"}, overlaps=[overlap("base")])
    base["overlaps"] = [overlap("child")]
    d = cr.deferrals([base, child])
    assert set(d) == {"id-child"} and "stacked on base" in d["id-child"]  # the base moves; its child waits
    a = row("a", "/n", 30, owner="agent", mrx={"target_branch": "b"})
    b = row("b", "/n", 31, owner="agent", mrx={"target_branch": "a"})
    assert cr.deferrals([a, b]) == {}  # a cycle holds neither




def _join(*rows):
    import fullsend
    for r in rows:
        fullsend.set_member(r["path"], r["name"], r["card"], True, wid=r["id"], branch=r["branch"])


def test_only_accepted_conflict_workers_count_across_revisions_and_restarts(gl_home, repo, monkeypatch):
    import fullsend
    import orchestrate
    work = repo("test-pr")
    a = row("test-pr", work, 651, step="no_conflicts", mrx={"conflicts": True})
    _join(a)
    now = 1_800_000_000
    monkeypatch.setattr(orchestrate.time, "time", lambda: now)
    def history():
        return fullsend.conflict_history(a, ws_state.load(a["card"]))
    def launch(role="build"):
        nonlocal now
        now += 1
        sig = orchestrate.sig(a)
        before = history()["attempts"]
        assignment = orchestrate.record_dispatch(a, sig, role=role)
        assert history()["attempts"] == before
        assert orchestrate.record_dispatch(a, sig, agent="codex", expected=assignment)
    ws_state.observe(a)
    launch("push")
    assert history()["attempts"] == 0
    launch()
    assert history()["attempts"] == 1 and history()["onto"] == git(work, "rev-parse", "origin/main").strip()
    a["mr"]["conflicts"] = None
    a["next"]["owner"] = "ci"
    ws_state.observe(a)
    a["mr"].update(sha="new-head", target_oid="new-target", conflicts=True)
    a["next"]["owner"] = "agent"
    ws_state.observe(a)
    launch()
    assert (history()["attempts"], history()["repeats"]) == (2, 1)
    a["agent"].update(type="codex", state="done")
    a["next"]["action"] = "out of tokens"
    orchestrate.phase_cards([a])
    assert (history()["attempts"], history()["repeats"]) == (1, 0)
    a["next"]["action"] = "Fix conflicts"
    launch()
    assert (history()["attempts"], history()["repeats"]) == (2, 1)
    monkeypatch.setattr(fullsend, "conflict_target", lambda r: "")
    launch()
    assert history()["onto"] == "new-target" and history()["repeats"] == 1
    a["mr"]["sha"] = "third-head"
    launch()
    assert history()["onto"] == "" and history()["repeats"] == 2
    monkeypatch.setattr(fullsend, "conflict_target", lambda r: "third-target")
    launch()
    assert history()["onto"] == "third-target" and history()["repeats"] == 2
    a["goal"] = "A different goal"
    assert history()["attempts"] == 0



def test_stack_wait_stops_a_merge_even_with_a_higher_priority_neighbor(gl_home):
    import orchestrate
    a = row("base", "/base", 1, owner="working", mrx={"approvals_required": 1})
    b = merge_row("child", 2) | {"overlaps": [overlap("ahead")]}
    b["mr"]["target_branch"] = "base"
    c = merge_row("ahead", 3) | {"overlaps": [overlap("child")]}
    _join(a, b, c)
    acts = {x["ws"]: x for x in orchestrate.plan_tick([a, b, c], {})}
    assert acts["child"]["do"] == "skip" and "stacked on" in acts["child"]["why"]
    assert acts["ahead"]["do"] == "cmd"


def test_a_parked_base_releases_even_a_child_with_no_shared_hunks(gl_home):
    import orchestrate
    a = row("a", "/a", 651, step="verified")
    b = row("b", "/b", 652, mrx={"target_branch": "a"})
    _join(a, b)
    assert set(orchestrate._deferrals([a, b], {})[0]) == {"id-b"}
    card = ws_state.load("a") | {"full_send_wait": {"state": "human", "sha": "abc", "step": "verified"}}
    assert orchestrate._deferrals([{}, b, a], {"a": card})[0] == {}


def test_hunk_conflicts_never_defer_siblings_or_write_turn_state(gl_home):
    """Overlapping siblings (merging, verifying, working, or idle Full Send) all proceed without deferring or ping-pong."""
    import greenlight
    import orchestrate
    a = row("fix-764", "/a", 764, step="verified", owner="agent", at="4.1",
            overlaps=[overlap("feat-768"), overlap("ref-763")])
    b = row("feat-768", "/b", 768, step="verified", owner="agent", at="4.1",
            overlaps=[overlap("fix-764"), overlap("ref-763")])
    c = row("ref-763", "/c", 763, step="no_conflicts", owner="agent", at="3.1",
            overlaps=[overlap("fix-764"), overlap("feat-768")])
    d = merge_row("merge-765", 765, at="5.1") | {"overlaps": [overlap("fix-764")]}
    _join(a, b, c, d)
    with mock.patch.object(greenlight, "CONFIG", {**greenlight.CONFIG, "agents": ["claude"]}):
        acts = orchestrate.plan_tick([c, b, a, d], {}, judge=True)
    by = {x["ws"]: x for x in acts}
    assert by["merge-765"]["do"] == "cmd"
    assert by["fix-764"]["do"] == "dispatch"
    assert by["feat-768"]["do"] == "dispatch"
    assert by["ref-763"]["do"] == "dispatch"
    for name in ("fix-764", "feat-768", "ref-763", "merge-765"):
        card = ws_state.load(name)
        assert "hunk_priority" not in card and "hunk_launch" not in card
    # Merge guard also never defers for hunk overlaps alone.
    with mock.patch.object(orchestrate.fullsend, "relation", return_value="synchronized"):
        assert orchestrate._guard_merge_prechecks(d, "abc", [a, b, c, d], merging=True, readying=False) is None


def test_stacked_cycles_mixed_owners_descendants_and_same_work_key():
    """Circular stack dependencies (including mixed owners and nodes behind a cycle) and same-MR worktrees never defer."""
    # 3-node cycle
    x = row("x", "/x", 1, mrx={"target_branch": "y"})
    y = row("y", "/y", 2, mrx={"target_branch": "z"})
    z = row("z", "/z", 3, mrx={"target_branch": "x"})
    assert cr.deferrals([x, y, z]) == {}
    # Breaking the cycle restores normal stack deferrals (even with hunk overlaps)
    z["mr"]["target_branch"] = "main"
    x["next"]["step"] = "verified"
    x["overlaps"] = [overlap("z")]
    z["overlaps"] = [overlap("x")]
    assert set(cr.deferrals([z, y, x])) == {"id-x", "id-y"}

    # Mixed-owner cycle: A (owner=me) <-> B (owner=agent) plus C -> A and D -> B must defer none of them
    a = row("a", "/a", 10, owner="me", mrx={"target_branch": "b"})
    b = row("b", "/b", 11, owner="agent", mrx={"target_branch": "a"})
    c = row("c", "/c", 12, owner="agent", mrx={"target_branch": "a"})
    d = row("d", "/d", 13, owner="agent", mrx={"target_branch": "b"})
    assert cr.deferrals([a, b, c, d]) == {}

    # Two worktrees for the same MR / branch never defer each other
    w1 = row("dup-1", "/w1", 20, owner="agent", branch="feat", mrx={"target_branch": "feat"})
    w2 = row("dup-2", "/w2", 20, owner="agent", branch="feat", mrx={"target_branch": "feat"})
    assert cr.deferrals([w1, w2]) == {}

    # defer: False disables stack deferrals too
    base = row("base", "/base", 30, owner="agent")
    child = row("child", "/child", 31, owner="agent", mrx={"target_branch": "base"})
    assert set(cr.deferrals([base, child])) == {"id-child"}
    assert cr.deferrals([base, child], {"conflict_radar": {"defer": False}}) == {}


def test_microtick_defers_stacked_child_from_peers(gl_home):
    import greenlight
    import orchestrate
    base = row("base", "/base", 40, owner="agent")
    child = row("child", "/child", 41, owner="agent", mrx={"target_branch": "base"})
    with mock.patch.object(greenlight, "CONFIG", {**greenlight.CONFIG, "agents": ["claude"]}):
        acts = orchestrate.plan_tick([child], {}, judge=False, peers=[base, child])
        assert [(a["ws"], a["do"]) for a in acts] == [("child", "skip")] and acts[0]["why"].startswith("deferred: stacked on base")
        assert orchestrate.plan_tick([child], {}, judge=False)[0]["do"] == "dispatch"
