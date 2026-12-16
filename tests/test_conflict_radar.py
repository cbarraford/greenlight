"""Tests for scripts/conflict_radar.py: the hunk parser, sibling overlaps over real git worktrees, ignore globs, the
state card, the dispatch brief, the board line, and the orchestrator's merge/dispatch ordering."""
import json
import os
import subprocess
from pathlib import Path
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


def test_progress_landing_and_deferrals():
    lead = merge_row("lead", 1)
    low = row("low", "/nonexistent", 2, at="2.1", overlaps=[overlap("lead")])
    lead["overlaps"] = [overlap("low")]
    assert cr.landing(lead) == "merging" and cr.landing(low) == "" and cr.progress(lead) > cr.progress(low)
    assert cr.landing(row("v", "/n", 3, step="verified")) == "verifying"
    d = cr.deferrals([lead, low])
    assert set(d) == {"id-low"} and "hunk conflict with sibling lead (#1) while it is merging" in d["id-low"]
    assert cr.deferrals([lead, low], {"conflict_radar": {"defer": False}}) == {}
    low_file = {**low, "overlaps": [overlap("lead", cr.FILE)]}
    assert cr.deferrals([lead, low_file]) == {}  # a disjoint file overlap is advisory only
    idle_sib = {**lead, "next": {"step": "ci_green", "owner": "agent", "action": "x"}, "life": {"at": "2.1"}}
    assert cr.deferrals([idle_sib, low]) == {}  # the sibling isn't landing: nothing to protect
    # two verifying siblings with a hunk conflict: only the one behind waits; a tie defers the later name
    va = row("va", "/n", 4, step="verified", at="4.2", overlaps=[overlap("vb")])
    vb = row("vb", "/n", 5, step="verified", at="4.1", overlaps=[overlap("va")])
    assert set(cr.deferrals([va, vb])) == {"id-vb"}
    vb["life"] = {"at": "4.2"}
    assert set(cr.deferrals([va, vb])) == {"id-vb"}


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


def test_orchestrator_plan_defers_and_orders(gl_home):
    import greenlight
    import orchestrate
    lead = merge_row("lead", 1)
    low = row("low", "/nonexistent", 2, at="2.1", step="ci_green", owner="agent")
    other = row("other", "/nonexistent", 3, at="3.1", step="ci_green", owner="agent")
    lead["overlaps"], low["overlaps"] = [overlap("low")], [overlap("lead")]
    with mock.patch.object(greenlight, "CONFIG", {**greenlight.CONFIG, "agents": ["claude"]}):
        acts = orchestrate.plan_tick([low, other, lead], {}, judge=False)
        by = {a["ws"]: a for a in acts}
        assert by["low"]["do"] == "skip" and by["low"]["why"].startswith("deferred: hunk conflict with sibling lead")
        assert by["other"]["do"] == "dispatch" and by["lead"]["do"] == "cmd"
        # act()'s one-row re-plan (an unused dispatch slot) still holds it: the deferral is on the row
        assert orchestrate.plan([low], {}, judge=False)[-1]["do"] == "skip"
        low["overlaps"] = []
        assert orchestrate.plan_tick([low, other, lead], {}, judge=False)[0]["do"] == "dispatch"  # the radar cleared: it goes
        # both merging: the further-along merges first, whatever the scan's order
        behind, ahead = merge_row("behind", 4, at="5.0"), merge_row("ahead", 5, at="5.2")
        behind["overlaps"], ahead["overlaps"] = [overlap("ahead")], [overlap("behind")]
        assert [a["ws"] for a in orchestrate.plan([behind, ahead], {}, judge=False) if a["do"] == "cmd"] == ["behind", "ahead"]
        assert [a["ws"] for a in orchestrate.plan_tick([behind, ahead], {}, judge=False) if a["do"] == "cmd"] == ["ahead", "behind"]
        # a micro-tick plans only its target row: the landing sibling it defers to is in peers, not in rows
        low["overlaps"] = [overlap("lead")]
        acts = orchestrate.plan_tick([low], {}, judge=False, peers=[low, other, lead])
        assert [(a["ws"], a["do"]) for a in acts] == [("low", "skip")] and acts[0]["why"].startswith("deferred: hunk conflict")
        assert orchestrate.plan_tick([low], {}, judge=False)[0]["do"] == "dispatch"  # without peers the sibling is unseen


def test_a_sibling_parked_on_the_user_holds_no_one(gl_home):
    """A sibling owed a verifier (step verified, no agent) that asked the user and got no answer isn't verifying: its
    hunk-conflict sibling isn't deferred behind it. Answered 'dispatch again', its verifier is on the way: the deferral holds."""
    import greenlight
    import orchestrate
    ver = row("ver", "/nonexistent", 1, step="verified", at="4.1", overlaps=[overlap("low")])
    low = row("low", "/nonexistent", 2, at="2.1", overlaps=[overlap("ver")])
    with mock.patch.object(greenlight, "CONFIG", {**greenlight.CONFIG, "agents": ["claude"]}):
        assert orchestrate.plan_tick([ver, low], {}, judge=False)[-1]["why"].startswith("deferred: hunk conflict with sibling ver")
        c = ws_state.load("ver")
        c["forks"][orchestrate.sig(ver)] = {"choice": "ask the user", "provider": "rule", "ts": 100, "done": True, "ping_key": "@stuck:ver:q"}
        ws_state.save(c)
        acts = {a["ws"]: a for a in orchestrate.plan_tick([ver, low], {}, judge=False)}
        assert acts["low"]["do"] == "dispatch" and acts["ver"]["do"] == "fork"
        with mock.patch.object(ws_state, "decision_records", lambda: [{"key": "@stuck:ver:q", "answered": 200, "choice": 0}]):
            acts = {a["ws"]: a for a in orchestrate.plan_tick([ver, low], {}, judge=False)}
        assert acts["low"]["why"].startswith("deferred: hunk conflict with sibling ver")
        # a model's question from before ver joined full send: its model judges it this tick, so low still waits
        import fullsend
        c["forks"][orchestrate.sig(ver)] |= {"provider": "haiku"}
        ws_state.save(c)
        fullsend.set_member(ver["path"], "ver", "ver", True, wid="id-ver", branch="ver")
        assert {a["ws"]: a for a in orchestrate.plan_tick([ver, low], {}, judge=False)}["low"]["why"].startswith("deferred: hunk")
        c["forks"][orchestrate.sig(ver)] |= {"rejudge_fails": 1}  # one model blip: it may still dispatch, low still waits
        ws_state.save(c)
        assert {a["ws"]: a for a in orchestrate.plan_tick([ver, low], {}, judge=False)}["low"]["why"].startswith("deferred: hunk")
        c["forks"][orchestrate.sig(ver)] |= {"rejudge_fails": orchestrate.REJUDGE_TRIES, "rejudged": True}  # given back to the user
        ws_state.save(c)
        assert {a["ws"]: a for a in orchestrate.plan_tick([ver, low], {}, judge=False)}["low"]["do"] == "dispatch"

def test_one_read_of_the_answers_per_plan(gl_home):
    """parked() and plan() see the same answers: a reply landing mid-plan can't both release low and launch ver's verifier."""
    import greenlight
    import orchestrate
    ver = row("ver", "/nonexistent", 1, step="verified", at="4.1", overlaps=[overlap("low")])
    low = row("low", "/nonexistent", 2, at="2.1", overlaps=[overlap("ver")])
    c = ws_state.load("ver")
    c["forks"][orchestrate.sig(ver)] = {"choice": "ask the user", "provider": "rule", "ts": 100, "done": True, "ping_key": "@stuck:ver:q"}
    ws_state.save(c)
    later = [{"key": "@stuck:ver:q", "answered": 200, "choice": 0}]
    reads = iter([[]])  # unanswered at the first read, "dispatch again" by any later one
    with mock.patch.object(greenlight, "CONFIG", {**greenlight.CONFIG, "agents": ["claude"]}), \
            mock.patch.object(ws_state, "decision_records", lambda: next(reads, later)):
        acts = {a["ws"]: a for a in orchestrate.plan_tick([ver, low], {}, judge=False)}
    assert acts["low"]["do"] == "dispatch" and acts["ver"]["verdict"]["choice"] == "ask the user"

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
    assert cr.landing(checked) == "merging" and set(cr.deferrals([checked, low])) == {"id-low"}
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


def test_parked_and_deferred_verifiers_do_not_chain_across_ticks(gl_home):
    import orchestrate
    first = row("first", "/nonexistent", 1, step="verified", at="4.1", overlaps=[overlap("middle")])
    middle = row("middle", "/nonexistent", 2, step="verified", at="4.1", overlaps=[overlap("first"), overlap("last")])
    last = row("last", "/nonexistent", 3, at="2.1", overlaps=[overlap("middle")])
    fleet = [last, middle, first] + [row(f"other{i}", "/nonexistent", i, owner="me") for i in range(4, 13)]
    card = ws_state.load("first")
    cards = {"first": card}
    orchestrate.plan_tick(fleet, cards, judge=False)
    assert middle["_deferred"] and not last["_deferred"]
    card["rereview_hold"] = {"sha": "abc", "target": "main", "ping_key": "review"}
    orchestrate.plan_tick(fleet, cards, judge=False)
    assert not middle["_deferred"] and last["_deferred"]
    with mock.patch.object(ws_state, "decision_records", return_value=[{"key": "review", "answered": 200, "choice": 0}]):
        orchestrate.plan_tick(fleet, cards, judge=False)
    assert middle["_deferred"] and not last["_deferred"]


def _join(*rows):
    import fullsend
    for r in rows:
        fullsend.set_member(r["path"], r["name"], r["card"], True, wid=r["id"], branch=r["branch"])


def test_target_updates_and_fresh_competitors_cannot_keep_the_same_pr_waiting(repo, gl_home, monkeypatch):
    """A busy merge queue rolls the target forward during each attempt. Restart the planner after every tick."""
    import orchestrate
    contender, rival, alone, base = (repo(k) for k in ("contender", "rival", "alone", "base"))
    edit(contender, 10, 12)
    edit(rival, 11, 13)
    edit(alone, 30, 31)
    a = row("contender", contender, 1, step="no_conflicts", mrx={"conflicts": True})
    b = merge_row("rival", 2) | {"path": str(rival)}
    c = row("alone", alone, 3, step="verified")
    for r in (a, b, c):
        r["mr"]["sha"] = git(r["path"], "rev-parse", "HEAD").strip()
    _join(a, b, c)
    now = start = 1_800_000_000
    monkeypatch.setattr(orchestrate.time, "time", lambda: now)
    cr.annotate([a, b, c])
    assert a["overlaps"][0]["severity"] == cr.HUNK
    assert c["overlaps"][0]["severity"] == cr.FILE
    orchestrate.plan_tick([a, b, c], {}, judge=False)
    orchestrate.plan_tick([c], {}, peers=[a, b, c])
    assert not ws_state.load("contender").get("hunk_priority")
    assert not ws_state.load("rival").get("hunk_priority")

    for elapsed in (0, 300, 700, 1200):
        now = start + elapsed
        edit(base, 50, 51)
        git(base, "push", "-q", "origin", "HEAD:main")
        git(contender, "rebase", "origin/main")
        previous = a["mr"]["sha"]
        a["mr"]["sha"] = git(contender, "rev-parse", "HEAD").strip()
        assert previous != a["mr"]["sha"]
        cr.annotate([a, c, b])
        acts = {act["ws"]: act for act in orchestrate.plan_tick([a, c, b], {})}
        assert acts["contender"]["why"].startswith("deferred: hunk conflict")
        assert acts["alone"]["do"] == "dispatch" and acts["rival"]["do"] == "cmd"
        checking = a | {"_mr_inconclusive": elapsed == 300, "next": a["next"] | {"owner": "ci"},
                        "mr": a["mr"] | {"conflicts": None}}
        orchestrate.plan_tick([checking], {}, peers=[b, checking])
        assert ws_state.load("contender")["hunk_priority"]["since"] == start
    now = start + cr.TURN
    acts = {act["ws"]: act for act in orchestrate.plan_tick([b, a, c], {})}
    assert acts["rival"]["do"] == "skip" and acts["contender"]["do"] == "dispatch"
    assert acts["alone"]["do"] == "dispatch"
    # A new scan after a real conflict. The protected turn survives the rebase and a fresh merge-ready rival.
    now += 60
    source = base / "a.py"
    source.write_text(source.read_text().replace("return 5", "return 5  # upstream", 1))
    git(base, "commit", "-qam", "target edits the contested line")
    git(base, "push", "-q", "origin", "HEAD:main")
    git(contender, "fetch", "-q", "origin", "main")
    got = subprocess.run(["git", "-C", str(contender), "rebase", "origin/main"], capture_output=True)
    assert got.returncode and git(contender, "diff", "--name-only", "--diff-filter=U").strip()
    combined = source.read_text().splitlines(True)
    for i in range(9, 12):
        combined[i] = combined[i].rstrip() + "  # edited\n"
    (contender / "a.py").write_text("".join(combined))
    git(contender, "add", "-u")
    git(contender, "-c", "core.editor=true", "rebase", "--continue")
    a = row("contender", contender, 1, step="no_conflicts", mrx={"sha": git(contender, "rev-parse", "HEAD").strip()})
    other = repo("replacement")
    edit(other, 11, 13)
    b = merge_row("replacement", 4) | {"path": str(other)}
    b["mr"]["sha"] = git(other, "rev-parse", "HEAD").strip()
    _join(b)
    cr.annotate([a, b, c])
    assert orchestrate.plan_tick([b], {}, peers=[b, c, a])[0]["do"] == "skip"
    assert ws_state.load("contender")["hunk_priority"]["since"] == start + cr.TURN
    for step, owner in (("no_conflicts", "ci"), ("ci_green", "ci"), ("verified", "agent"), ("ready", "greenlight"), ("merge", "ci")):
        now += 60
        a["next"].update(step=step, owner=owner)
        if step == "merge":
            a["next"]["cmd"] = ["gh", "pr", "merge", "1"]
        a["mr"]["pipeline"] = "running" if owner == "ci" else "success"
        # A targeted tick and the final merge guard have to agree with the whole-fleet plan.
        assert orchestrate.plan_tick([b], {}, peers=[b, c, a])[0]["do"] == "skip"
        assert orchestrate._guard_merge_prechecks(b, b["mr"]["sha"], [b, c, a], merging=True, readying=False).startswith("deferred")
    a["next"] = merge_row("contender", 1)["next"]
    assert [x["ws"] for x in orchestrate.plan_tick([b, a], {}) if x["do"] == "cmd"] == ["contender"]
    a["mr"]["state"] = "merged"
    assert orchestrate.plan_tick([b], {}, peers=[a, b])[0]["do"] == "cmd"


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


def test_full_send_priority_uses_pr_age_attempts_and_releases_blocked_rows(gl_home):
    import fullsend
    import greenlight
    import orchestrate
    a = row("z", "/z", 651, step="verified", overlaps=[overlap("a")])
    b = row("a", "/a", 676, step="verified", overlaps=[overlap("z")])
    _join(a, b)
    a["mr"]["created_at"] = "2026-12-14T00:00:00Z"
    b["mr"]["created_at"] = "2026-12-15T00:00:00Z"
    assert "createdAt" in greenlight.GH_PR_QUERY
    assert greenlight.mr_summary(a, a["mr"] | {"author": {"username": "octo"}})["created_at"] == a["mr"]["created_at"]
    assert set(orchestrate._deferrals([b, a], {})[0]) == {"id-a"}
    a["mr"]["created_at"] = "unknown"
    assert set(orchestrate._deferrals([b, a], {})[0]) == {"id-z"}
    card = ws_state.load("z")
    card["conflict_recovery"] = fullsend.conflict_history(a, card) | {"attempts": 3}
    ws_state.save(card)
    other = {"conflict_recovery": fullsend.conflict_history(b, {}) | {"attempts": 2, "repeats": 1}}
    assert set(orchestrate._deferrals([a, b], {"a": other})[0]) == {"id-z"}
    orchestrate.plan_tick([a, b], {})
    assert b["_deferred"] and not a["_deferred"]
    assert ws_state.load("z")["hunk_priority"]
    for owner in ("me", "parked", "dependency", "reviewers"):
        a["next"]["owner"] = owner
        assert not orchestrate._deferrals([a, b], {})[0].get("id-a")
    a["next"]["owner"] = "agent"
    for flag in ("_card_error", "_stale_forge", "_mr_inconclusive", "_watchdog"):
        assert not orchestrate._deferrals([a | {flag: True}, b], {})[0].get("id-a")
    for state in ("human", "approval", "audit"):
        hold = {"state": state, "step": "verified", "sha": "abc"}
        assert not orchestrate._deferrals([a, b], {"z": card | {"full_send_wait": hold}})[0].get("id-a")
    a["mr"]["verify"] = {"phase": "fix"}
    assert not orchestrate._deferrals([a, b], {})[0].get("id-a")
    del a["mr"]["verify"]
    fullsend.set_member(a["path"], "z", "z", False)
    assert orchestrate.plan_tick([b], {}, peers=[a, b])[0]["do"] == "dispatch"


def test_overdue_work_gets_the_only_slot_even_before_required_approvals(gl_home, monkeypatch):
    import orchestrate
    monkeypatch.setitem(orchestrate.OPTS, "max_dispatch", 1)
    now = 1_800_000_000
    monkeypatch.setattr(orchestrate.time, "time", lambda: now)
    a = row("a", "/a", 651, step="no_conflicts", mrx={"approvals_required": 1, "approvals": 0}, overlaps=[overlap("b")])
    b = row("b", "/b", 652, step="verified", overlaps=[overlap("a")])
    c = row("alone", "/c", 653)
    _join(a, b)
    orchestrate.plan_tick([b, a], {})
    assert a["_deferred"]
    now += cr.TURN
    assert orchestrate.plan_tick([c, a], {}, judge=False, peers=[a, b, c])[0]["ws"] == "a"
    acts = {x["ws"]: x for x in orchestrate.plan_tick([c, a, b], {})}
    assert acts["a"]["do"] == "dispatch" and "dispatch cap" in acts["alone"]["why"]
    assert acts["b"]["do"] == "skip"


def test_active_verifier_still_holds_its_other_neighbor_after_withdrawal(gl_home):
    import fullsend
    import orchestrate
    a = merge_row("a", 1) | {"overlaps": [overlap("b")]}
    b = row("b", "/b", 2, owner="working", step="verified", overlaps=[overlap("a"), overlap("c")])
    c = row("c", "/c", 3, overlaps=[overlap("b")])
    _join(a, b, c)
    orchestrate.plan_tick([a, b, c], {})
    assert b["_deferred"] and c["_deferred"]
    fullsend.set_member(b["path"], "b", "b", False)
    orchestrate.plan_tick([a, b, c], {})
    assert c["_deferred"] and not ws_state.load("b").get("hunk_priority")
    b["next"]["owner"] = "me"
    assert not orchestrate._deferrals([a, b, c], {})[0].get(c["id"])


def test_handoff_does_not_resurrect_a_superseded_turn(gl_home, monkeypatch):
    import fullsend
    import orchestrate
    now = 1_800_000_000
    monkeypatch.setattr(orchestrate.time, "time", lambda: now)
    a = merge_row("a", 1) | {"overlaps": [overlap("b")]}
    b = row("b", "/b", 2, step="verified", overlaps=[overlap("a")])
    _join(a, b)
    orchestrate.plan_tick([a, b], {})
    now += 0.25  # a second targeted tick in the same wall-clock second
    held = a | {"campaign": {"hold": True}}
    assert orchestrate.plan_tick([b], {}, peers=[held, b])[0]["do"] == "dispatch"
    now += 60
    assert orchestrate.plan_tick([a.copy()], {}, peers=[a, b])[0]["do"] == "skip"
    turn = ws_state.load("b")["hunk_priority"]
    assert not turn["waiting"] and fullsend.generation(b)
    stale = b | {"_fs_generation": "earlier"}
    orchestrate.plan_tick([stale], {}, peers=[a, stale])
    assert ws_state.load("b")["hunk_priority"] == turn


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


def test_three_merges_rotate_even_past_the_display_cap(repo, gl_home, monkeypatch):
    import orchestrate
    monkeypatch.setattr(cr, "MAX_OVERLAPS", 1)
    rows = []
    for iid, name in enumerate(("a", "b", "z"), 1):
        tree = repo(name)
        edit(tree, 10, 12)
        rows.append(merge_row(name, iid) | {"path": str(tree)})
        rows[-1]["mr"]["sha"] = git(tree, "rev-parse", "HEAD").strip()
    _join(*rows)
    cr.annotate(rows)
    assert rows[0]["overlaps"][1]["files"] == []
    rows[2]["mr"]["approvals"] = 1
    now = 1_800_000_000
    monkeypatch.setattr(orchestrate.time, "time", lambda: now)
    for winner in ("z", "a", "b", "z"):
        acts = orchestrate.plan_tick(rows, {})
        assert [a["ws"] for a in acts if a["do"] == "cmd"] == [winner]
        assert sum(a["do"] == "skip" for a in acts) == 2
        rows.reverse()
        now += cr.TURN


def test_new_goal_target_or_handoff_and_exhausted_quota_release_priority(gl_home, monkeypatch):
    import fullsend
    import greenlight
    import orchestrate
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["codex"])
    a = row("a", "/a", 651, step="verified", overlaps=[overlap("b")])
    b = row("b", "/b", 676, step="verified", overlaps=[overlap("a")])
    _join(a, b)
    orchestrate.plan_tick([a, b], {})
    stale = ws_state.load("a") | {"goal_source": "earlier assignment"}
    cr.record_priority(a, stale, True, stale["hunk_priority"]["since"])
    assert not ws_state.load("a")["hunk_priority"]["waiting"]
    b["next"] = merge_row("b", 676)["next"]
    assert "id-b" in orchestrate._deferrals([a, b], {})[0]
    for changed in (a | {"goal": "Replace the previous goal"}, a | {"mr": a["mr"] | {"target_branch": "another"}}):
        assert "id-b" not in orchestrate._deferrals([changed, b], {})[0]
    orchestrate.harness.record_limit("codex")
    assert "id-b" not in orchestrate._deferrals([a, b], {})[0]
    orchestrate.harness.clear_limit("codex")
    assert "id-b" in orchestrate._deferrals([a, b], {})[0]
    busy = row("busy", "/busy", 677, owner="working", agent={"state": "working"})
    monkeypatch.setitem(orchestrate.OPTS, "max_concurrent_agents", 1)
    assert "id-b" not in orchestrate._deferrals([a, b, busy], {})[0]
    assert "id-b" in orchestrate._deferrals([a, b], {})[0]
    fullsend.set_member(a["path"], "a", "a", False)
    _join(a)
    assert "id-b" not in orchestrate._deferrals([a, b], {})[0]


def test_hunk_deferrals_never_complete_a_stack_cycle(gl_home):
    a = row("x", "/x", 1, mrx={"target_branch": "y"})
    b = row("y", "/y", 2, mrx={"target_branch": "z"})
    c = row("z", "/z", 3, mrx={"target_branch": "x"})
    assert cr.deferrals([a, b, c]) == {}
    c["mr"]["target_branch"] = "main"
    a["next"]["step"] = "verified"
    a["overlaps"] = [overlap("z")]
    c["overlaps"] = [overlap("x")]
    assert set(cr.deferrals([c, b, a])) == {"id-x", "id-y"}


def test_a_parked_base_releases_even_a_child_with_no_shared_hunks(gl_home):
    import orchestrate
    a = row("a", "/a", 651, step="verified")
    b = row("b", "/b", 652, mrx={"target_branch": "a"})
    _join(a, b)
    assert set(orchestrate._deferrals([a, b], {})[0]) == {"id-b"}
    card = ws_state.load("a") | {"full_send_wait": {"state": "human", "sha": "abc", "step": "verified"}}
    assert orchestrate._deferrals([{}, b, a], {"a": card})[0] == {}


def test_eligible_fixes_cannot_be_held_forever_by_a_series_of_fresh_merges(gl_home, monkeypatch):
    import orchestrate
    a = row("a", "/a", 651, step="verified", overlaps=[overlap("b")], mrx={"verify": {"phase": "fix"}})
    b = merge_row("b", 652) | {"overlaps": [overlap("a")]}
    _join(a, b)
    now = 1_800_000_000
    monkeypatch.setattr(orchestrate.time, "time", lambda: now)
    orchestrate.plan_tick([a, b], {})
    assert a["_deferred"]
    now += cr.TURN
    assert orchestrate.plan_tick([a], {}, peers=[a, b])[0]["do"] == "dispatch"
    assert not ws_state.load("a").get("hunk_priority")  # a fix alone cannot lead the queue


def test_overlapping_turns_started_at_different_times_cannot_starve_the_middle(gl_home, monkeypatch):
    import orchestrate
    a = merge_row("a", 650) | {"overlaps": [overlap("b")]}
    b = row("b", "/b", 651, step="no_conflicts", overlaps=[overlap("a")])
    c = merge_row("c", 652) | {"overlaps": [overlap("b")]}
    _join(a, b, c)
    now = 1_800_000_000
    monkeypatch.setattr(orchestrate.time, "time", lambda: now)
    orchestrate.plan_tick([a, b], {})
    b["overlaps"].append(overlap("c"))
    for _ in range(2):
        now += cr.TURN // 2
        acts = orchestrate.plan_tick([a, b, c], {})
        assert {act["ws"] for act in acts if act["do"] == "cmd"} == {"a", "c"}
    now += cr.TURN // 2
    acts = orchestrate.plan_tick([c, b, a], {})
    assert [act["ws"] for act in acts if act["do"] != "skip"] == ["b"]


@pytest.mark.parametrize("rejected", [False, True])
def test_full_plan_excludes_merges_and_rebases_during_fix_and_live_verification(repo, gl_home, monkeypatch, rejected):
    import orchestrate
    now = 1_800_000_000
    monkeypatch.setattr(orchestrate.time, "time", lambda: now)
    a = row("a", repo("a"), 1, step="verified", mrx={"verify": {"phase": "fix"}})
    b = merge_row("b", 2) | {"path": str(repo("b"))}
    c = row("c", repo("c"), 3, step="verified")
    rows = [b, c, a]
    for r, line in zip(rows, (11, 40, 10), strict=True):
        edit(Path(r["path"]), line, line + 2)
        r["mr"]["sha"] = git(r["path"], "rev-parse", "HEAD").strip()
    _join(*rows)
    cr.annotate(rows)

    def plan():
        return {x["ws"]: x["do"] for x in orchestrate.plan_tick(rows, {})}

    def guard():
        return orchestrate._guard_merge_prechecks(b, b["mr"]["sha"], rows, merging=True, readying=False)

    assert plan() == {"a": "skip", "b": "cmd", "c": "dispatch"}
    now += cr.TURN + 1
    assert plan() == {"a": "dispatch", "b": "skip", "c": "dispatch"}
    assert guard().startswith("deferred")
    now += 60
    sig = orchestrate.sig(a)
    assignment = orchestrate.record_dispatch(a, sig)
    now += 61
    assert plan()["b"] == "skip" and guard().startswith("deferred")
    if rejected:
        orchestrate.clear_pending(a, sig, "stale")
        assert guard().startswith("deferred")
        orchestrate.clear_pending(a, sig, assignment)
        assert guard() is None and plan()["b"] == "cmd"
        return
    assert orchestrate.record_dispatch(a, sig, "codex", expected=assignment)
    assert plan()["b"] == "skip" and guard().startswith("deferred")
    a["next"]["owner"] = "working"
    a["agent"]["state"] = "working"
    now += cr.TURN + 1
    assert plan()["b"] == "skip"
    del a["mr"]["verify"]
    assert plan() == {"b": "skip", "c": "dispatch"}
    assert guard().startswith("deferred")
    merge = b["next"]
    b["next"] = row("b", b["path"], 2, step="no_conflicts")["next"]
    assert plan() == {"b": "skip", "c": "dispatch"}
    b["next"] = merge
    a["next"]["owner"] = "me"
    a["agent"]["state"] = "done"
    assert plan()["b"] == "cmd" and guard() is None


def test_running_verifier_excludes_new_work_without_renewing_an_expired_turn(gl_home, monkeypatch):
    import orchestrate
    now = 1_800_000_000
    monkeypatch.setattr(orchestrate.time, "time", lambda: now)
    a = row("a", "/a", 1, step="verified", overlaps=[overlap("b")])
    b = row("b", "/b", 2, step="no_conflicts", overlaps=[overlap("a")])
    _join(a, b)
    assert [x["ws"] for x in orchestrate.plan_tick([b, a], {}) if x["do"] == "dispatch"] == ["a"]
    assert not ws_state.load("a")["hunk_priority"]["waiting"]
    a["next"]["owner"] = "working"
    now += cr.TURN + 1
    assert orchestrate.plan_tick([b, a], {})[0]["do"] == "skip"
    assert a["id"] not in orchestrate._deferrals([a, b], {})[0]
    b["next"] = merge_row("b", 2)["next"]
    assert orchestrate.plan_tick([a, b], {})[0]["do"] == "skip"
    assert orchestrate._guard_merge_prechecks(b, "abc", [a, b], merging=True, readying=False).startswith("deferred")
    a["next"] = merge_row("a", 1)["next"]
    assert [x["ws"] for x in orchestrate.plan_tick([a, b], {}) if x["do"] == "cmd"] == ["b"]


@pytest.mark.parametrize("replacement", [{"ts": 9_999_999_999}, {"key": "another-generation"}])
def test_rejected_dispatch_cannot_clear_a_replacement_reservation(gl_home, replacement):
    import fullsend
    import orchestrate
    a = row("a", "/a", 1, step="verified", mrx={"verify": {"phase": "fix"}})
    _join(a)
    sig = orchestrate.sig(a)
    assignment = orchestrate.record_dispatch(a, sig)
    card = ws_state.load("a")
    launch = {"sig": sig, "key": cr.assignment(a, fullsend.generation(a)), "ts": card["dispatches"][0]["ts"]}
    card["hunk_launch"] = launch | replacement
    ws_state.save(card)
    orchestrate.clear_pending(a, sig, assignment)
    saved = ws_state.load("a")
    assert not saved["dispatches"] and saved["hunk_launch"] == launch | replacement


@pytest.mark.parametrize("step", ["verified", "no_conflicts", "ci_green"])
@pytest.mark.parametrize("outcome", ["pending", "accepted", "rejected"])
def test_chain_launch_survives_the_other_workers_exit(repo, gl_home, monkeypatch, step, outcome):
    import guardrails
    import orchestrate
    now = 1_800_000_000
    monkeypatch.setattr(orchestrate.time, "time", lambda: now)
    monkeypatch.setitem(orchestrate.OPTS, "max_dispatch", 1)
    a = row("a", repo("a"), 1, step="verified", owner="working", agent={"state": "working"})
    b = merge_row("b", 2) | {"path": str(repo("b"))}
    c = row("c", repo("c"), 3, step=step, mrx={"conflicts": step == "no_conflicts"})
    rows = [a, b, c]
    edit(Path(b["path"]), 40, 42)
    for r, line in zip(rows, (10, 11, 39), strict=True):
        edit(Path(r["path"]), line, line + 2)
        r["mr"]["sha"] = git(r["path"], "rev-parse", "HEAD").strip()
    _join(*rows)
    cr.annotate(rows)
    assert [x["ws"] for x in orchestrate.plan_tick(rows, {}) if x["do"] != "skip"] == ["c"]
    sig = orchestrate.sig(c)
    token = orchestrate.record_dispatch(c, sig)
    assert token
    if outcome == "accepted":
        assert orchestrate.record_dispatch(c, sig, "codex", expected=token)
    elif outcome == "rejected":
        orchestrate.clear_pending(c, sig, token)
    a["next"]["owner"], a["agent"]["state"] = "me", "done"

    def check(allowed):
        guard = orchestrate._guard_merge_prechecks(b, b["mr"]["sha"], rows, merging=True, readying=False)
        assert (guard is None) == allowed
        assert (orchestrate.plan_tick([b], {}, peers=rows)[0]["do"] == "cmd") == allowed
        assert [x["ws"] for x in orchestrate.plan_tick(rows, {}) if x["do"] == "cmd"] == (["b"] if allowed else [])

    now += guardrails.SETTLE - 1
    check(outcome == "rejected")
    if outcome == "accepted":
        assert not ws_state.load("c").get("hunk_priority")
        now += 1
        check(True)


@pytest.mark.parametrize("side", ["a", "c"])
def test_overdue_middle_gets_next_turn_when_workers_finish_apart(gl_home, monkeypatch, side):
    import orchestrate
    now = 1_800_000_000
    monkeypatch.setattr(orchestrate.time, "time", lambda: now)
    monkeypatch.setitem(orchestrate.OPTS, "max_dispatch", 4)
    a = row("a", "/a", 1, step="verified", owner="working", overlaps=[overlap("b")])
    b = merge_row("b", 2) | {"overlaps": [overlap("a"), overlap("c")]}
    c = row("c", "/c", 3, step="no_conflicts", overlaps=[overlap("b")])
    d = row("d", "/d", 4, step="verified")
    rows = [c, b, a, d]
    _join(*rows)

    def active():
        return {x["ws"]: x["do"] for x in orchestrate.plan_tick(rows, {}) if x["do"] != "skip"}

    assert active() == {"c": "dispatch", "d": "dispatch"}
    c["next"]["owner"] = "working"
    now += cr.TURN
    assert active() == {"d": "dispatch"}
    first, last = (a, c) if side == "a" else (c, a)
    first["next"]["owner"] = "agent"
    for tip in ("1", "2"):
        now += 180
        first["mr"]["target_oid"] = tip * 40
        assert active() == {"d": "dispatch"}
        assert orchestrate.plan_tick([first], {}, peers=rows)[0]["do"] == "skip"
    last["next"]["owner"] = "me"
    assert active() == {"b": "cmd", "d": "dispatch"}


@pytest.mark.parametrize("state", ["human", "approval", "audit"])
def test_cached_wait_does_not_hide_a_resumed_verifier(gl_home, state):
    import orchestrate
    a = row("a", "/a", 1, step="verified", owner="working", agent={"state": "working"}, overlaps=[overlap("b")])
    b = merge_row("b", 2) | {"overlaps": [overlap("a")]}
    _join(a, b)
    card = ws_state.load("a")
    card["full_send_wait"] = {"state": state, "sha": a["mr"]["sha"], "step": "verified"}
    ws_state.save(card)
    assert orchestrate._guard_merge_prechecks(b, "abc", [a, b], merging=True, readying=False).startswith("deferred")
    assert orchestrate.plan_tick([b], {}, peers=[a, b])[0]["do"] == "skip"
    assert orchestrate.plan_tick([b, a], {})[0]["do"] == "skip"
    a["agent"]["state"], a["next"]["owner"] = "waiting", "me"
    assert orchestrate.plan_tick([b], {}, peers=[a, b])[0]["do"] == "cmd"


@pytest.mark.parametrize("retry", [None, "dispatch again", "hand it to the next agent"])
def test_overdue_waiter_blocks_restarts_while_neighbor_launch_settles(gl_home, monkeypatch, retry):
    import guardrails
    import orchestrate
    now = 1_800_000_000
    monkeypatch.setattr(orchestrate.time, "time", lambda: now)
    a = row("a", "/a", 1, step="verified", owner="working", overlaps=[overlap("b"), overlap("d")])
    b = merge_row("b", 2) | {"overlaps": [overlap("a"), overlap("c")]}
    c = row("c", "/c", 3, step="no_conflicts", overlaps=[overlap("b")])
    d = row("d", "/d", 4, step="no_conflicts", overlaps=[overlap("a")])
    _join(a, b, c, d)
    orchestrate.plan_tick([a, b], {})
    now += cr.TURN - 10
    sig = orchestrate.sig(c)
    if retry:
        card = ws_state.load("c")
        card["forks"][sig] = {"choice": retry, "provider": "rule", "done": False}
        ws_state.save(card)
    acts = {x["ws"]: x for x in orchestrate.plan_tick([a, b, c], {})}
    assert acts["c"]["do"] == ("fork" if retry else "dispatch")
    assert ws_state.load("c")["hunk_launch"]["sig"] == sig
    token = orchestrate.record_dispatch(c, sig)
    assert orchestrate.record_dispatch(c, sig, "codex", verdict=acts["c"].get("verdict"), expected=token)
    now += 15
    a["next"]["owner"] = "agent"
    rows = [d, c, b, a]
    assert orchestrate._guard_merge_prechecks(b, "abc", rows, merging=True, readying=False).startswith("deferred")
    # C is still starting, B is overdue, A cannot restart. D overlaps only A and stays eligible.
    assert [x["ws"] for x in orchestrate.plan_tick(rows, {}) if x["do"] != "skip"] == ["d"]
    now += guardrails.SETTLE
    assert orchestrate.plan_tick([b], {}, peers=rows)[0]["do"] == "cmd"


def test_chain_launch_in_a_reclaimed_slot_protects_pending_worker(gl_home, monkeypatch):
    import orchestrate
    monkeypatch.setitem(orchestrate.OPTS, "max_dispatch", 1)
    a = row("a", "/a", 1, step="verified", owner="working", overlaps=[overlap("b")])
    b = merge_row("b", 2) | {"overlaps": [overlap("a"), overlap("c")]}
    c = row("c", "/c", 3, step="verified", overlaps=[overlap("b")])
    d = row("d", "/d", 4, step="verified")
    _join(a, b, c, d)
    acts = {x["ws"]: x for x in orchestrate.plan_tick([d, a, b, c], {})}
    assert acts["c"]["why"].startswith("dispatch cap")
    assert not ws_state.load("c").get("hunk_launch")
    # act() replans the capped row when D fails to start.
    launch = orchestrate.plan([c], {})[-1]
    assert launch["do"] == "dispatch" and orchestrate.record_dispatch(c, launch["sig"])
    a["next"]["owner"] = "me"
    assert orchestrate.plan_tick([b], {}, peers=[a, b, c])[0]["do"] == "skip"
