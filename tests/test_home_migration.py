"""Old and damaged $GREENLIGHT_HOME folders (tests/fixtures/homes) still load: no crash, nothing the user wrote lost.

Every fixture is made up. Each test builds one in a tempdir and runs the real CLIs on it, offline, in a scratch $HOME.
"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest
from conftest import ROOT, SCRIPTS

HOMES = ROOT / "tests" / "fixtures" / "homes"
NAMES = sorted(p.name for p in HOMES.iterdir() if p.is_dir())
BRANCHES = ("fix-auth", "add-metrics", "retry-queue")
SHAS = {42: f"{42:040x}", 43: f"{43:040x}"}


def _mr(iid, branch):
    return {"iid": iid, "web_url": f"https://example.invalid/acme/widgets/-/merge_requests/{iid}", "title": branch, "description": "",
            "state": "opened", "draft": True, "updated_at": "2026-12-01T00:00:00Z", "author": {"username": "octo"}, "has_conflicts": False,
            "assignees": [], "reviewers": [], "milestone": None, "labels": [], "detailed_merge_status": "mergeable",
            "head_pipeline": {"id": iid, "status": "success", "web_url": "https://example.invalid/p"},
            "blocking_discussions_resolved": True, "source_branch": branch, "target_branch": "main", "sha": SHAS[iid]}


class Home:
    """One fixture, copied to `root`/home beside a real repo with its worktrees and stub CLIs."""

    def __init__(self, root: Path, name: str):
        self.root, self.path, self.name = root, root / "home", name
        shutil.copytree(HOMES / name, self.path)
        for f in self.path.rglob("*"):
            if f.is_file():
                f.write_text(f.read_text().replace("__ROOT__", str(root)))
        bindir, self.user = root / "bin", root / "user"
        bindir.mkdir()
        self.user.mkdir()
        repo = root / "repos" / "widgets"
        repo.mkdir(parents=True)
        self.env = {"PATH": f"{bindir}:{Path(sys.executable).parent}:/usr/bin:/bin", "HOME": str(self.user), "TMPDIR": str(root),
                    "GREENLIGHT_HOME": str(self.path), "GREENLIGHT_USAGE": "off", "GREENLIGHT_WARM_CHIEF": "0", "GREENLIGHT_NO_MICROTICK": "1",
                    "GREENLIGHT_TMUX_SOCKET": f"gl-none-{os.getpid()}", "LANG": "C.UTF-8",
                    **{k: v for k, v in os.environ.items() if k.startswith(("COVERAGE_", "PYTHONPATH"))}}
        git = ("git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@localhost")
        for args in (("init", "-q", "-b", "main"), ("remote", "add", "origin", "https://gitlab.com/acme/widgets.git"),
                     ("commit", "-q", "--allow-empty", "-m", "init"),
                     *(("worktree", "add", "-q", "-b", b, str(self.worktree(b))) for b in BRANCHES)):
            subprocess.run([*git, *args], check=True, capture_output=True, env=self.env)
        mrs = {"42": _mr(42, "fix-auth"), "43": _mr(43, "add-metrics")}
        stubs = {
            "glab": f"#!{sys.executable}\nimport json, re, sys\nmrs = json.loads({json.dumps(mrs)!r})\nurl = sys.argv[-1]\n"
                    "one = re.search(r'/merge_requests/(\\d+)$', url)\n"
                    "listing = re.search(r'/merge_requests\\?', url) and 'page=2' not in url\n"
                    "branch = re.search(r'source_branch=([\\w-]+)', url)\n"
                    "found = [m for m in mrs.values() if not branch or m['source_branch'] == branch[1]]\n"
                    "print(json.dumps(mrs[one[1]] if one else found if listing else\n"
                    "                 {'approved_by': [], 'approvals_left': 0} if url.endswith('/approvals') else []))\n",
            "gh": "#!/bin/sh\necho '[]'\n",
            "tmux": "#!/bin/sh\necho 'no server running' >&2\nexit 1\n",
        }
        for tool, text in stubs.items():
            (bindir / tool).write_text(text)
            (bindir / tool).chmod(0o755)

    def worktree(self, name):
        return self.root / "worktrees" / name

    def run(self, script, *args, ok=True):
        p = subprocess.run([sys.executable, str(SCRIPTS / f"{script}.py"), *args], capture_output=True, text=True,
                           env=self.env, cwd=self.root, timeout=120)
        if ok:
            assert p.returncode == 0 and "Traceback" not in p.stderr, f"{script} {args}: {p.returncode}\n{p.stdout[-2000:]}\n{p.stderr[-4000:]}"
        return p

    def json(self, name):
        return json.loads((self.path / name).read_text())


@pytest.fixture()
def home(tmp_path, request):
    return Home(tmp_path.resolve(), request.param)


# ---- helpers


READS = (
    ("greenlight", "scan"), ("greenlight", "report"),
    ("auto", "tick"),
    ("ws_state", "observe"), ("ws_state", "show", "fix-auth"), ("ws_state", "top", "cookie"),
    ("tasks", "list", "--all"), ("tasks", "list", "--all", "--json"),
    ("fullsend", "list", "--json"), ("fullsend", "config"),
    ("diag", "summary"), ("diag", "errors", "--since", "3650d"), ("diag", "tail", "-n", "50"), ("diag", "bench", "--since", "3650d"),
)
LEDGERS = ("goals.json", "verify.json", "tasks.json", "fullsend.json", "automations.json", "repos.json")
# what no scan can work out again on a card
NOTES = ("id", "decisions_made", "noted_decisions", "failed_approaches", "noted_risks", "dispatches", "ci_retries", "steward")


def lost(old, new, at=""):
    """Every place where `new` lacks something `old` has (new keys and items are fine)."""
    if isinstance(old, dict) and isinstance(new, dict):
        return [x for k, v in old.items() for x in (lost(v, new[k], f"{at}/{k}") if k in new else [f"{at}/{k}"])]
    if isinstance(old, list) and isinstance(new, list):
        left, gone = list(new), []
        for o in sorted(old, key=lambda o: -len(repr(o))):  # each survivor stands for one item only: the fullest choose first
            fits = [i for i, n in enumerate(left) if not lost(o, n)]
            if fits:
                left.pop(next((i for i in fits if left[i] == o), fits[0]))
            else:
                gone.append(f"{at}: {o!r}")
        return gone
    return [] if old is None or (type(old), old) == (type(new), new) else [f"{at}: {old!r} -> {new!r}"]  # null held nothing: a default may fill it


def snapshot(home):
    """The JSON files a user or an agent wrote, parsed; None for one that isn't there or can't be parsed."""
    def read(f):
        try:
            return json.loads(f.read_text())
        except (OSError, ValueError):
            return None
    return {str(f.relative_to(home.path)): read(f)
            for f in [*(home.path / n for n in ("config.json", *LEDGERS)), *(home.path / "state").glob("*.json")]}


def assert_kept(before, after):
    for name, old in before.items():
        if name.startswith("state/"):  # one that isn't a card at all is set aside: test_unreadable_files_are_never_replaced
            old = {k: v for k, v in old.items() if k in NOTES} if isinstance(old, dict) else None
        if name == "config.json":
            old = {k: v for k, v in old.items() if k != "ade"}  # a retired engine's name is migrated: test_config_migrates
        assert not lost(old, after[name]), name


def test_lost_sees_what_went_missing():
    assert lost({"a": [1, {"b": 2}], "c": None}, {"a": [{"b": 2, "x": 1}, 1], "c": [], "d": 1}) == []
    assert lost({"a": 1}, {}) == ["/a"]
    assert lost({"a": [1, 2]}, {"a": [2]}) == ["/a: 1"]
    assert lost({"a": {"b": 1}}, {"a": {"b": 2}}) == ["/a/b: 1 -> 2"]
    assert lost([{"a": 1}, {"a": 1, "b": 2}], [{"a": 1, "b": 2}, {"a": 1}]) == [] == lost([{}, {"a": 1}], [{"a": 1}, {}])
    assert lost([1, 1], [1]) == [": 1"] and lost({"a": True}, {"a": 1}) == ["/a: True -> 1"]


def test_fixtures_cover_the_state_files():
    for name in ("2026-12", "dirty"):
        assert all((HOMES / name / f).is_file() for f in ("config.json", *LEDGERS)), name
    # a first-weeks install has none of what came later, the import marker CI always wrote included
    assert not any((HOMES / "2026-11" / f).exists() for f in ("tasks.json", "fullsend.json", "imported.json"))


# ---- every fixture: load, then use


@pytest.mark.parametrize("home", NAMES, indirect=True)
def test_loads_without_a_crash_or_a_loss(home):
    before, goals = snapshot(home), (home.path / "goals.json").read_bytes()
    for args in READS:
        home.run(*args)
    listed = home.run("auto", "list").stdout
    assert all(f"{name:24} " in listed for name in before["automations.json"])
    assert home.run("auto", "runs").stdout.strip()
    assert_kept(before, snapshot(home))
    assert (home.path / "goals.json").read_bytes() == goals, "reading never rewrites the goals"
    aside = {f.name.split(".json")[0] for f in home.path.rglob("*.unreadable-*")}
    assert aside == ({"add-metrics"} if home.name == "dirty" else set()), "only its card cut in half (the other holds an empty list)"


@pytest.mark.parametrize("home", NAMES, indirect=True)
def test_scan_reads_the_old_state(home):
    rows = {r["name"]: r for r in json.loads(home.run("greenlight", "scan", "--json").stdout)["rows"]}
    assert set(rows) == set(BRANCHES)
    assert rows["fix-auth"]["goal"] == "Merge !42" and rows["fix-auth"]["mr"]["iid"] == 42
    # the old pass still counts at its commit, whatever fields its receipt lacks: on to the next step, not verified again
    # and Full send, which only the later homes have, marks it ready itself
    owner = "greenlight" if (home.path / "fullsend.json").exists() else "me"
    assert (rows["fix-auth"]["next"]["step"], rows["fix-auth"]["next"]["owner"]) == ("ready", owner)
    assert rows["add-metrics"]["next"]["step"] == "verified"  # none, an uncertain one, or a broken one: not a pass
    saved = home.json("last.json")
    assert {r["name"] for r in saved["rows"]} == set(BRANCHES)


@pytest.mark.parametrize("home", NAMES, indirect=True)
def test_writers_keep_what_they_do_not_own(home):
    before = snapshot(home)
    wt = home.worktree("retry-queue")
    home.run("greenlight", "scan")
    home.run("greenlight", "ade", "worktree", "set", "--worktree", f"id:{wt}", "--comment", "A new goal")
    home.run("greenlight", "verify", "acme/widgets", "44", "fail", "--sha", "c" * 40, "--defect", "It crashes")
    home.run("greenlight", "verify", "acme/widgets", "43", "fail", "--sha", SHAS[43], "--defect", "It hangs")
    home.run("tasks", "add", "A new task")
    home.run("auto", "add", "new-one", "--schedule", "0 3 31 2 *", "--prompt", "p")
    home.run("ws_state", "set", "fix-auth", "--decision", "A new decision")
    home.run("fullsend", "config", "--effort", "max", "--min-confidence", "0.8")
    home.run("fullsend", "on", "retry-queue")
    after = snapshot(home)
    assert after["goals.json"][str(wt)] == "A new goal"
    assert {after["verify.json"][f"acme/widgets#{n}"]["verdict"] for n in (43, 44)} == {"fail"}
    assert "A new task" in [t["text"] for t in after["tasks.json"]["tasks"] if isinstance(t, dict)]
    assert after["automations.json"]["new-one"]["prompt"] == "p"
    assert "A new decision" in after["state/fix-auth.json"]["decisions_made"]
    assert after["config.json"]["full_send"]["effort"] == "max"
    assert str(wt) in after["fullsend.json"]["members"]
    # what these commands replaced on purpose
    before["goals.json"].pop(str(wt), None)
    for n in (43, 44):
        before["verify.json"].pop(f"acme/widgets#{n}", None)
    for key in ("full_send", "orchestrator"):
        before["config.json"].pop(key, None)
    before.pop("state/retry-queue.json", None)
    if before["fullsend.json"]:  # an entry broken by hand is no member (fullsend.load)
        before["fullsend.json"]["members"] = {k: v for k, v in before["fullsend.json"]["members"].items() if isinstance(v, dict) and v}
    assert_kept(before, after)


# ---- each file's own migration


@pytest.mark.parametrize("home", NAMES, indirect=True)
def test_config_migrates_the_retired_engine_only(home):
    before = home.json("config.json")
    home.run("greenlight", "scan")
    after = home.json("config.json")
    assert after["ade"] == {"orca": "native", "basement": "basement", "Orca": "native"}[before["ade"]]  # basement: native's old name
    assert {k: v for k, v in after.items() if k not in ("ade", "ade_set_because")} == {k: v for k, v in before.items() if k != "ade"}


@pytest.mark.parametrize("home", ["2026-11"], indirect=True)
def test_cards_without_owner_pointers_are_found(home):
    """A card named before its worktree was: only its id says whose it is."""
    home.run("ws_state", "observe")
    row = next(r for r in home.json("last.json")["rows"] if r["name"] == "add-metrics")
    assert row["card"] == "metrics/v1"
    card = json.loads(home.run("ws_state", "show", "add-metrics", "--json").stdout)
    assert card["decisions_made"] == ["Counters, not gauges"] and card["last_stage"]
    shown = home.run("ws_state", "show", "fix-auth").stdout  # its stage held, so the agent's guess still stands
    assert "Locking the whole session" in shown and "The refresh races the logout" in shown
    assert "card fix-auth" in home.run("ws_state", "top", "cookie").stdout


@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
def test_members_from_before_generations_can_leave(home):
    wt = str(home.worktree("fix-auth"))
    home.run("greenlight", "scan")
    members = json.loads(home.run("fullsend", "list", "--json").stdout)
    assert set(members) == {wt, str(home.worktree("add-metrics"))} and "generation" not in members[wt]
    out = json.loads(home.run("fullsend", "off", "fix-auth").stdout)
    assert out["ok"] and not out["full_send"] and not out["steward"]
    assert set(home.json("fullsend.json")["members"]) == {str(home.worktree("add-metrics"))}


@pytest.mark.parametrize("home", ["2026-12", "dirty"], indirect=True)
def test_old_tasks_go_through_their_life(home):
    tid = "t-0a1b2c3d" if home.name == "2026-12" else "t-4a1b2c3d"  # no watch yet; hand-written, null history and all
    for args in (("show", tid), ("note", tid, "Still on it"), ("close", tid), ("reopen", tid), ("drop", tid)):
        home.run("tasks", *args)
    task = next(t for t in home.json("tasks.json")["tasks"] if isinstance(t, dict) and t.get("id") == tid)
    assert task["status"] == "dropped" and "Still on it" in [h["note"] for h in task["history"]]


@pytest.mark.parametrize("home", ["dirty"], indirect=True)
def test_dirty_entries_are_named_not_run(home):
    listed = home.run("auto", "list").stdout
    assert all(f"{n:24} broken" in listed for n in ("no-schedule", "bad-cron", "no-prompt", "text", "nothing"))
    scan = home.run("greenlight", "scan")
    assert "ignoring adopt, audit" in scan.stderr and "my_own_note" not in scan.stderr
    checks = {c["check"]: c for c in json.loads(home.run("diag", "doctor", ok=False).stdout)["checks"]}
    assert checks["config_json"]["ok"] is True and checks["config_schema"]["state"] == "warnings"


def rows_of(home, *args):
    return {r["name"]: r for r in json.loads(home.run("greenlight", "scan", *args, "--json").stdout)["rows"]}


@pytest.mark.parametrize("scope", ["all", "one"])
@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
def test_a_scan_replaces_a_damaged_last_scan(home, scope):
    home.run("greenlight", "scan")
    good, wt = home.json("last.json"), str(home.worktree("fix-auth"))
    # as if it had been written by a newer scan: it must still not win over a real one
    newer = good | {"scan_started_ns": 2 ** 62}
    whole = next(r for r in good["rows"] if r["name"] == "fix-auth")
    bad_rows = [1, {"id": "x"}, [{"id": ["a"], "name": "w", "next": {"step": "a", "owner": "b"}}],
                *([whole | odd] for odd in ({"name": 7}, {"project": ["a"]}, {"mr": 7}, {"mr": {"iid": ["a"]}}, {"next": "x"}, {"card": ["a"]},
                                             {"agent": None}, {"name": None}, {"agent": None, "next": whole["next"] | {"hidden": True}}, *({"next": whole["next"] | {k: None}} for k in ("step", "action", "owner"))))]
    args = ("--workspace", wt) if scope == "one" else ()
    for rows in bad_rows:
        (home.path / "last.json").write_text(json.dumps(newer | {"rows": rows}))
        assert set(rows_of(home, *args)) >= {"fix-auth"}, rows
        assert {r["name"] for r in home.json("last.json")["rows"]} == set(BRANCHES), rows
    for odd in ({"scan_started_ns": "x"}, {"row_patches": 7}, {"row_patches": [{"id": ["a"]}, 3]}, {"dashboard_merges": [3]}, {"rows": None}):
        (home.path / "last.json").write_text(json.dumps(good | odd))
        rows_of(home, *args)


@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
def test_a_finished_scan_is_reused_only_when_every_row_shows(home):
    (home.path / "config.json").write_text(json.dumps(home.json("config.json") | {"scan_fresh_secs": 3600}))
    home.run("greenlight", "scan")
    good = home.json("last.json")
    assert set(rows_of(home)) == set(BRANCHES) and home.json("last.json")["scan_id"] == good["scan_id"], "a whole one is"
    for drop in ((), ("odd",)):  # the second: a scan.done from before it said so
        good, done = home.json("last.json"), json.loads((home.path / "scan.done").read_text())
        rows = [r | {"next": r["next"] | {"step": None}} if r["name"] == "fix-auth" else r for r in good["rows"]]
        (home.path / "last.json").write_text(json.dumps(good | {"rows": rows}))
        (home.path / "scan.done").write_text(json.dumps({k: v for k, v in done.items() if k not in drop}))
        assert set(rows_of(home)) == set(BRANCHES) and home.json("last.json")["scan_id"] != good["scan_id"], drop


@pytest.mark.parametrize("fresh_secs", [0, 3600])
@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
def test_a_row_saved_twice_hides_no_workspace(home, fresh_secs):
    """Another workspace's row in fix-auth's place, in a file that is reused as fresh or claims to be newer than a real scan."""
    (home.path / "config.json").write_text(json.dumps(home.json("config.json") | {"scan_fresh_secs": fresh_secs}))
    for ns in (2 ** 62, 0):
        for args in ((), ("--workspace", str(home.worktree("retry-queue"))), ("--workspace", "/nowhere")):
            home.run("greenlight", "scan", "--fresh")
            good = home.json("last.json")
            twice = next(r for r in good["rows"] if r["name"] == "add-metrics")
            rows = [twice if r["name"] == "fix-auth" else r for r in good["rows"]]
            (home.path / "last.json").write_text(json.dumps(good | {"rows": rows, "scan_started_ns": ns}))
            assert shown_in(home, *args) == set(BRANCHES), (ns, args)
            assert sorted(r["name"] for r in home.json("last.json")["rows"]) == sorted(BRANCHES), (ns, args)


@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
def test_of_two_rows_with_one_id_the_whole_one_is_read(home, monkeypatch):
    import greenlight
    home.run("greenlight", "scan")
    good = home.json("last.json")
    monkeypatch.setattr(greenlight, "STATE", home.path)
    row = good["rows"][0]
    for twice in ([{"id": row["id"]}, row], [row, {"id": row["id"]}]):
        (home.path / "last.json").write_text(json.dumps(good | {"rows": [*twice, *good["rows"][1:]]}))
        saved, whole = greenlight._saved_scan()
        assert (saved["rows"], whole) == (good["rows"], False)
        assert set(greenlight._previous_scan()[1]) == {r["id"] for r in good["rows"]}


@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
def test_a_patch_with_another_workspaces_row_hides_none(home):
    home.run("greenlight", "scan")
    good = home.json("last.json")
    ids = {r["name"]: r["id"] for r in good["rows"]}
    other = next(r for r in good["rows"] if r["name"] == "add-metrics")
    patch = {"id": ids["fix-auth"], "clock": good["scan_clock_id"], "started_ns": 2 ** 62, "row": other}
    (home.path / "last.json").write_text(json.dumps(good | {"row_patches": [patch]}))
    assert shown_in(home) == set(BRANCHES)
    assert sorted(r["name"] for r in home.json("last.json")["rows"]) == sorted(BRANCHES)


def shown_in(home, *args):
    """The workspaces in the page `report` writes, by name."""
    page = Path(home.run("greenlight", "report", *args).stdout.strip()).read_text()
    return {name for name in BRANCHES if f"<tr><td>{name}<" in page}


@pytest.mark.parametrize("saved_by", ["reuse", "newer", "gone"])
@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
def test_an_odd_hidden_flag_hides_no_workspace(home, saved_by):
    """Whether last.json is reused as fresh, claims to be newer than a real scan, or stands in for a workspace that's gone."""
    if saved_by == "reuse":
        (home.path / "config.json").write_text(json.dumps(home.json("config.json") | {"scan_fresh_secs": 3600}))
    args = ("--workspace", "/nowhere") if saved_by == "gone" else ()

    def flag(value):
        """fix-auth's hidden set to `value` in a real scan's file. -> that scan's id"""
        home.run("greenlight", "scan", "--fresh")
        good = home.json("last.json")
        rows = [r | {"next": r["next"] | {"hidden": value}} if r["name"] == "fix-auth" else r for r in good["rows"]]
        (home.path / "last.json").write_text(json.dumps(good | {"rows": rows} | ({"scan_started_ns": 2 ** 62} if saved_by == "newer" else {})))
        return good["scan_id"]

    for odd in ("false", "true", ["x"], {"a": 1}, 1):
        scan_id = flag(odd)
        assert shown_in(home, *args) == set(BRANCHES), odd
        assert home.json("last.json")["scan_id"] != scan_id, odd
    for value, shown in ((True, {"add-metrics", "retry-queue"}), (False, set(BRANCHES)), (None, set(BRANCHES))):  # these are whole: the file stands
        scan_id = flag(value)
        assert shown_in(home, *args) == shown and home.json("last.json")["scan_id"] == scan_id, value


@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
def test_an_odd_hidden_flag_in_a_patch_or_merge_hides_no_workspace(home):
    home.run("greenlight", "scan")
    good, late = home.json("last.json"), 2 ** 62
    row = next(r for r in good["rows"] if r["name"] == "fix-auth")
    odd = row | {"goal": "Newer", "next": row["next"] | {"hidden": "false"}}
    patch = {"id": row["id"], "clock": good["scan_clock_id"], "started_ns": late, "row": odd}
    merge = {"request": True, "forge": row["forge"], "project": row["project"], "iid": 42,
             "row": {"next": {"step": "done", "owner": "done", "action": "merged", "hidden": "false"}}}
    for extra in ({"row_patches": [patch]}, {"dashboard_merges": [merge], "scan_started_ns": late, "dashboard_base_started_ns": 0}):
        (home.path / "last.json").write_text(json.dumps(good | extra | {"rows": [*good["rows"], {"id": "x"}]}))
        assert shown_in(home) == set(BRANCHES), extra
        assert home.json("last.json")["scan_id"] != good["scan_id"]


@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
def test_an_odd_verify_grade_costs_no_rescan(home):
    """A grade or verdict nobody can print still leaves a row the report shows, so one workspace's scan merges into the last full one."""
    (home.path / "config.json").write_text(json.dumps(home.json("config.json") | {"scan_fresh_secs": 3600}))
    for odd in ({"verdict": "pass", "grade": {"average": 10 ** 400}}, {"verdict": 7}):
        (home.path / "verify.json").write_text(json.dumps({"acme/widgets#42": odd | {"sha": SHAS[42]}}))
        home.run("greenlight", "scan", "--fresh")
        full, wt = home.json("last.json")["scan_id"], home.worktree("retry-queue")
        assert json.loads((home.path / "scan.done").read_text())["odd"] == []
        home.run("greenlight", "ade", "worktree", "set", "--worktree", f"id:{wt}", "--comment", f"Changed {odd['verdict']}")
        assert rows_of(home, "--workspace", str(wt))["retry-queue"]["goal"] == f"Changed {odd['verdict']}"
        assert home.json("last.json")["scan_id"] == full
        assert "fix-auth" in Path(home.run("greenlight", "report").stdout.strip()).read_text()


def test_a_reused_scan_may_miss_only_what_it_never_had(gl_home):
    import greenlight
    whole = {"id": "a", "name": "a", "project": "p", "branch": "a", "goal": "", "mr": None, "agent": {"state": "none", "idle_h": None},
             "next": {"step": "ready", "owner": "me", "action": "x"}}
    odd = {"id": "b", "name": "b"}
    greenlight._mark_scan_done({"scan_id": "s", "rows": [whole, odd]})
    for rows, reused in (([whole, odd], True), ([whole | {"name": None}, odd], False)):
        (gl_home / "last.json").write_text(json.dumps({"scan_id": "s", "rows": rows}))
        assert bool(greenlight._reusable_scan(0, True)) is reused
    done = json.loads((gl_home / "scan.done").read_text())
    (gl_home / "last.json").write_text(json.dumps({"scan_id": "s", "rows": [whole, odd]}))
    for bad in (7, True, "abc", {"b": 1}):  # a damaged list excuses nothing, and crashes nothing
        (gl_home / "scan.done").write_text(json.dumps(done | {"odd": bad}))
        assert greenlight._reusable_scan(0, True) is None, bad


@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
def test_one_odd_fresh_row_does_not_excuse_a_damaged_saved_one(home, monkeypatch):
    import greenlight
    home.run("greenlight", "scan")
    good = home.json("last.json")
    monkeypatch.setattr(greenlight, "STATE", home.path)
    one, two, three = good["rows"]
    def broken(r):
        return r | {"next": r["next"] | {"step": None}}
    older = {"scan_clock_id": "c", "scan_started_ns": 1, "scan_id": "real"}
    for saved, fresh, wins in (([one, broken(two), three], [broken(one), two, three], True), ([one, broken(two), three], [one, three], True), ([broken(one)], [], True),
                               ([broken(one), two, three], [broken(one), two, three], False), ([one, two, three], [one, two, three], False)):
        (home.path / "last.json").write_text(json.dumps(older | {"scan_id": "saved", "scan_started_ns": 2, "rows": saved}))
        assert greenlight.keep(older | {"rows": fresh}) is wins
        assert home.json("last.json")["scan_id"] == ("real" if wins else "saved")


@pytest.mark.parametrize("broken", [[], [{"id": []}], [{"id": "x"}]], ids=["none", "odd-id", "bare"])
@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
def test_newer_facts_outlive_a_damaged_row(home, broken):
    """A workspace's own newer scan and a merge from the dashboard still win over an older full scan when another row is broken."""
    home.run("greenlight", "scan")
    good, late = home.json("last.json"), 2 ** 62
    row = next(r for r in good["rows"] if r["name"] == "fix-auth")
    patch = {"id": row["id"], "clock": good["scan_clock_id"], "started_ns": late, "row": row | {"goal": "Newer"}}
    merge = {"request": True, "forge": row["forge"], "project": row["project"], "iid": 42,
             "row": {"next": {"step": "done", "owner": "done", "action": "merged"}}}
    merged = {"scan_started_ns": late, "dashboard_base_started_ns": 0}
    for odd, goal, state in (({"row_patches": [patch]}, "Newer", "opened"),
                             (merged | {"dashboard_merges": [merge]}, "Merge !42", "merged"),
                             *(({"row_patches": [patch | {"row": bad}]}, "Merge !42", "opened") for bad in (
                                 {"id": row["id"]}, row | {"next": {"owner": "done"}}, row | {"next": {"owner": "done", "step": "done", "hidden": True}}, *({k: v for k, v in row.items() if k != gone} for gone in ("name", "agent")))),
                             (merged | {"dashboard_merges": [merge | {"row": {"next": {"owner": "done"}}}]}, "Merge !42", "merged"),
                             (merged | {"dashboard_merges": [merge | {"row": {"next": 7}}, merge | {"row": 7}]}, "Merge !42", "opened")):
        (home.path / "last.json").write_text(json.dumps(good | {"rows": good["rows"] + broken} | odd))
        if not broken and odd.get("dashboard_merges") and state == "opened":
            rows_of(home)
            assert home.json("last.json")["scan_id"] == good["scan_id"]  # only the merge is damaged: the saved scan, newer, stands
            continue
        home.run("greenlight", "report")
        assert home.json("last.json")["scan_id"] != good["scan_id"], "this scan is saved"
        home.run("greenlight", "scan")  # and reads back what it saved
        got = {r["name"]: r for r in home.json("last.json")["rows"]}["fix-auth"]
        assert (got["goal"], got["mr"]["state"]) == (goal, state), (broken, odd)
        assert state == "opened" or "ready for review" not in got["next"]["action"], "a merged MR asks for nothing"


@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
def test_dropping_a_gone_workspace_loses_no_damaged_one(home):
    home.run("greenlight", "scan")
    good = home.json("last.json")
    gone, damaged = home.worktree("retry-queue"), home.worktree("fix-auth")
    (home.path / "last.json").write_text(json.dumps(good | {"rows": [r | {"goal": 7} if r["name"] == "fix-auth" else r for r in good["rows"]]}))
    subprocess.run(["git", "-C", str(damaged), "worktree", "remove", "--force", str(gone)], check=True, env=home.env)
    assert shown_in(home, "--workspace", str(gone)) == {"fix-auth", "add-metrics"}
    home.run("greenlight", "scan", "--workspace", str(home.worktree("add-metrics")))
    assert {r["name"] for r in home.json("last.json")["rows"]} == {"fix-auth", "add-metrics"}


@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
def test_a_report_for_a_gone_workspace_misses_no_broken_row(home):
    home.run("greenlight", "scan")
    good = home.json("last.json")
    first, *rest = good["rows"]
    for odd in ({"rows": 1}, {"rows": None}, {"ts": "x"}, {"ts": 10 ** 30}, {"gone": [7]}, *({"rows": [first | bad, *rest]} for bad in (
            {"id": ["a"]}, {"name": 7}, {"path": 7}, {"path": "a\0b"}, {"branch": None}, {"agent": None}, {"next": None}, {"mr": {"iid": 42}}, {"card": 7}, {"goal": 7}, {"overlaps": "x"}, {"_base_next": "x"}))):
        (home.path / "last.json").write_text(json.dumps(good | odd))
        assert shown_in(home, "--workspace", "/nowhere") == set(BRANCHES), odd


@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
def test_a_report_says_when_a_damaged_scan_cannot_be_replaced(home):
    home.run("greenlight", "scan")
    good = home.json("last.json")
    (home.path / "last.json").write_text(json.dumps(good | {"rows": [r | {"goal": 7} if r["name"] == "fix-auth" else r for r in good["rows"]]}))
    code = ("import sys, greenlight as g\nreal = g.scan_cli\n"
            "def scan_cli(cmd, workspace=None, reuse=True):\n    if workspace is None: raise OSError('offline')\n    return real(cmd, workspace, reuse)\n"
            "g.scan_cli = scan_cli\ng.scan_main(['report', '--workspace', '/nowhere'])")
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=SCRIPTS, env=home.env, timeout=120)
    page = Path(p.stdout.strip()).read_text()
    assert p.returncode == 0 and "some workspaces may be missing" in p.stderr
    assert "add-metrics" in page and "retry-queue" in page
    assert 7 in [r["goal"] for r in home.json("last.json")["rows"]], "the damaged file stays, so the next scan replaces it"


@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
def test_a_row_carried_over_a_failed_read_comes_from_a_whole_one(home):
    """MR !42's own read fails: its last good row stands in, unless that one is broken."""
    home.run("greenlight", "scan")
    good = home.json("last.json")
    glab = home.root / "bin" / "glab"
    glab.write_text(glab.read_text().replace("url = sys.argv[-1]\n", "url = sys.argv[-1]\nif '/merge_requests/42' in url: sys.exit('HTTP 502 Bad Gateway')\n"))
    for bad, title in (({}, "Kept"), ({"goal": 7}, None), ({"next": {"step": "ready", "owner": None}}, None),
                       ({"next": {"step": "ready", "owner": "agent", "action": None}}, None)):
        (home.path / "mr_cache.json").unlink(missing_ok=True)
        rows = [r | {"mr": r["mr"] | {"title": "Kept"}} | bad if r["name"] == "fix-auth" else r for r in good["rows"]]
        (home.path / "last.json").write_text(json.dumps(good | {"rows": rows}))
        row = rows_of(home)["fix-auth"]
        assert row["_stale_forge"] and (row["mr"] or {}).get("title") == title


@pytest.mark.parametrize("home", ["dirty"], indirect=True)
def test_repairing_an_automation_does_not_start_it(home):
    p = home.run("auto", "edit", "bad-cron", "--schedule", "0 3 * * *")
    assert home.json("automations.json")["bad-cron"] == {"enabled": False, "schedule": "0 3 * * *", "prompt": "x"}
    assert "--enabled" in p.stderr
    assert f"{'bad-cron':24} off" in home.run("auto", "list").stdout
    home.run("auto", "edit", "bad-cron", "--enabled")
    assert home.json("automations.json")["bad-cron"]["enabled"] is True
    before = home.json("automations.json")
    for cron in ("often", "0 99 * * *", "0 3 * *"):
        p = home.run("auto", "edit", "bad-cron", "--schedule", cron, ok=False)
        assert p.returncode and "invalid schedule" in p.stderr and "Traceback" not in p.stderr
    assert home.json("automations.json") == before


@pytest.mark.parametrize("home", ["dirty"], indirect=True)
def test_the_tick_starts_a_repaired_automation_only_when_told(home):
    """`enabled: true` doesn't survive a repair; --enabled in the same edit does it. A whole one keeps its state when its schedule changes."""
    def entry(name, schedule, enabled):
        return {"prompt": "p", "cwd": str(home.root), "precheck": f"touch {home.root / (name + '.ran')}; exit 1", "schedule": schedule, "enabled": enabled}
    (home.path / "automations.json").write_text(json.dumps({n: entry(n, *a) for n, a in {
        "repaired": ("often", True), "told": ("often", True), "told-off-one": ("often", False),
        "whole-on": ("0 3 31 2 *", True), "whole-off": ("0 3 31 2 *", False)}.items()}))
    said = {n: home.run("auto", "edit", n, "--schedule", "* * * * *", *(["--enabled"] if n.startswith("told") else [])).stderr
            for n in home.json("automations.json")}
    assert "repaired was broken, so it is now off: auto.py edit repaired --enabled turns it on" in said.pop("repaired")
    assert not any("--enabled" in text for text in said.values())
    on = {"told", "told-off-one", "whole-on"}
    assert {n: a["enabled"] for n, a in home.json("automations.json").items()} == {n: n in on for n in ("repaired", *said)}
    assert f"{'repaired':24} off" in home.run("auto", "list").stdout
    assert {line.split(":")[0] for line in home.run("auto", "tick").stdout.splitlines()} == on
    deadline = time.monotonic() + 60
    while len(list(home.root.glob("*.ran"))) < len(on) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert {f.stem for f in home.root.glob("*.ran")} == on
    home.run("auto", "edit", "repaired", "--enabled")  # what the message says to do
    assert home.json("automations.json")["repaired"]["enabled"] is True


BAD_FIELDS = {  # field: (values no run can use, a repair)
    "cwd": ((["x"], 7, {"a": 1}, "a\0b", "\ud800", [], {}), "~"),
    "precheck": ((7, ["x"], "a\0b", "\ud800", [], {}), None),  # None: the marker command
    "prompt": ((7, ["x"], "a\0b", None, [], ""), "p"), "effort": ((5, ["x"], [], {}), "high"),
    "model": ((5, ["x"], [], {}), "sonnet"), "provider": ((5, ["x"], [], {}), "claude"),
    "timeout": (("soon", -1, "0", 0.5, 10 ** 30, ["x"], [], {}, True), "5")}


def ran(home, want):
    """The markers there once every automation in `want` ran."""
    deadline = time.monotonic() + 60
    while not want <= (seen := {f.stem for f in home.root.glob("*.ran")}) and time.monotonic() < deadline:
        time.sleep(0.1)
    return seen


@pytest.mark.parametrize("kind", [None, "orchestrator"])
@pytest.mark.parametrize("home", ["dirty"], indirect=True)
def test_a_field_no_run_can_use_starts_no_worker_and_repairs_to_off(home, kind):
    """Listed broken and never started, so no worker crashes; repaired, the real tick starts it only after --enabled."""
    def marker(name):
        return f"touch {home.root / (name + '.ran')}; exit 1"
    whole = {"schedule": "* * * * *", "enabled": True, "prompt": "p", "cwd": str(home.root)} | ({"kind": kind} if kind else {})
    fields = {k: v for k, v in BAD_FIELDS.items() if not kind or k in ("cwd", "precheck", "timeout")}
    bad = {f"{field}-{i}": (field, value) for field, (values, _) in fields.items() for i, value in enumerate(values)}
    (home.path / "automations.json").write_text(json.dumps(
        {n: whole | {"precheck": marker(n), field: value} for n, (field, value) in bad.items()} | {"good": whole | {"precheck": marker("good")}}))
    listed = home.run("auto", "list").stdout
    assert all(f"{n:24} broken: check its {field} (" in listed for n, (field, _) in bad.items()) and f"{'good':24} on " in listed
    assert home.run("auto", "tick").stdout == "good: started\n"
    assert ran(home, {"good"}) == {"good"}
    p = home.run("auto", "run", "cwd-0", ok=False)
    assert p.returncode and "cwd-0 is broken: check its cwd" in p.stderr and "Traceback" not in p.stderr
    home.run("auto", "edit", "good", "--disabled")
    for n, (field, _) in bad.items():
        said = home.run("auto", "edit", n, f"--{field}", fields[field][1] or marker(n)).stderr
        assert f"{n} was broken, so it is now off: auto.py edit {n} --enabled turns it on" in said
    assert home.run("auto", "tick").stdout == ""
    some = {f"{field}-0" for field in fields}
    for n in some:
        home.run("auto", "edit", n, "--enabled")
    assert {line.split(":")[0] for line in home.run("auto", "tick").stdout.splitlines()} == some
    assert ran(home, some | {"good"}) == some | {"good"}
    assert (home.path / "auto" / "errors.log").read_text() == "", "no worker crashed"


def test_an_empty_collection_is_damage_not_unset():
    import auto
    whole = {"schedule": "* * * * *", "prompt": "p"}
    for field in ("cwd", "precheck", "provider", "model", "effort", "timeout", "kind"):
        assert all(auto.runnable(whole | {field: v}) for v in (None, "", False, 0)), field
        assert all(auto.faults(whole | {field: odd}) == [field] for odd in ([], {})), field


@pytest.mark.parametrize("home", ["dirty"], indirect=True)
def test_an_odd_kind_repairs_to_off(home):
    odd = {"schedule": "* * * * *", "prompt": "p", "kind": [], "enabled": True, "precheck": "exit 1"}
    (home.path / "automations.json").write_text(json.dumps({"a": odd, "b": odd}))
    assert home.run("auto", "list").stdout.count("broken: check its kind") == 2
    for name, flag in (("a", "--agentic"), ("b", "--orchestrator")):
        home.run("auto", "edit", name, flag)
        assert home.json("automations.json")[name]["enabled"] is False
    assert home.run("auto", "tick").stdout == ""


@pytest.mark.parametrize("home", ["dirty"], indirect=True)
def test_an_edit_says_what_is_still_broken(home):
    (home.path / "automations.json").write_text(json.dumps({"two": {"schedule": "often", "prompt": "p", "cwd": ["x"], "enabled": True}}))
    assert "two is broken and won't run: check its cwd" in home.run("auto", "edit", "two", "--schedule", "* * * * *", "--enabled").stderr
    assert "two was broken, so it is now off" in home.run("auto", "edit", "two", "--cwd", "~").stderr
    before = home.json("automations.json")
    p = home.run("auto", "edit", "two", "--timeout", "soon", ok=False)
    assert p.returncode and "invalid timeout 'soon'" in p.stderr and home.json("automations.json") == before


@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
def test_a_precheck_that_cannot_finish_is_a_failed_run(home):
    for name, field, why in (("moved", {"precheck": "exit 1", "cwd": str(home.root / "gone")}, "gone"),
                             ("binary", {"precheck": "printf '\\377'; exit 1"}, "can't decode")):
        (home.path / "automations.json").write_text(json.dumps({name: {"schedule": "* * * * *", "prompt": "p"} | field}))
        home.run("auto", "exec", name)
        last = json.loads((home.path / "auto" / "runs.jsonl").read_text().splitlines()[-1])
        assert last["name"] == name and last["status"] == "failed" and why in last["summary"]


def test_a_folder_whose_name_is_not_utf8_still_runs():
    import auto
    whole = {"schedule": "* * * * *", "prompt": "p", "cwd": os.fsdecode(b"/tmp/caf\xe9")}
    assert auto.runnable(whole) and all(auto.runnable(whole | {"effort": e}) for e in ("", None, False, 0, "high"))


@pytest.mark.parametrize("home", ["dirty"], indirect=True)
def test_an_automation_switched_off_by_an_odd_value_stays_off(home):
    """Listed off, repaired off, and the real tick starts none of it; its precheck leaves a mark when it does run."""
    odd = ("false", "off", "1", " TRUE ", None, 0, 7, "", [], ["x"], {"a": 1})
    due = {"prompt": "p", "cwd": str(home.root)}
    def entry(name, **kw):
        return due | {"precheck": f"touch {home.root / (name + '.ran')}; exit 1"} | kw
    (home.path / "automations.json").write_text(json.dumps(
        {f"cut-{i}": entry(f"cut-{i}", schedule="often", enabled=v) for i, v in enumerate(odd + ("true", 1, True))}
        | {f"odd-{i}": entry(f"odd-{i}", schedule="* * * * *", enabled=v) for i, v in enumerate(odd)}
        | {f"on-{i}": entry(f"on-{i}", schedule="* * * * *", enabled=v) for i, v in enumerate((True, "true", 1))}))
    for i in range(len(odd) + 3):
        assert "--enabled" in home.run("auto", "edit", f"cut-{i}", "--schedule", "* * * * *").stderr
        assert home.json("automations.json")[f"cut-{i}"]["enabled"] is False
    home.run("auto", "edit", "odd-0", "--timeout", "5")  # an edit of a whole one turns nothing on either
    listed = [line.split() for line in home.run("auto", "list").stdout.splitlines() if not line.startswith(" ")]
    assert {name for name, state, *_ in listed if state != "off"} == {"on-0", "on-1", "on-2"}
    shown = {n: json.loads(home.run("auto", "show", n).stdout)["enabled"] for n in ("odd-0", "odd-4", "on-1", "on-2")}
    assert shown == {"odd-0": False, "odd-4": False, "on-1": True, "on-2": True}, "what the app draws"
    assert {line.split(":")[0] for line in home.run("auto", "tick").stdout.splitlines()} == {"on-0", "on-1", "on-2"}
    deadline = time.monotonic() + 60
    while len(list(home.root.glob("*.ran"))) < 3 and time.monotonic() < deadline:
        time.sleep(0.1)
    assert {f.stem for f in home.root.glob("*.ran")} == {"on-0", "on-1", "on-2"}


def test_every_reader_agrees_an_odd_value_is_off(gl_home):
    import brief
    import diag
    import microtick
    for value, on in ((True, True), (1, True), ("true", True), ("false", False), (None, False), ("x", False), ([1], False)):
        autos = {"greenlight": {"kind": "orchestrator", "schedule": "*/5 * * * *", "enabled": value}}
        (gl_home / "automations.json").write_text(json.dumps(autos))
        assert microtick.orchestrator_enabled() is on and bool(brief._collect_enabled_automations(autos, int(time.time()))) is on, value
        checks = {c["check"]: c for c in diag.doctor(quick=True)["checks"]}
        assert ("auto_timer" in checks) is on and (checks.get("tick_driver", {}).get("state") == "timer") is on, value


# ---- torn files: a crash mid-write, or JSON of the wrong shape


@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
@pytest.mark.parametrize("damage", ["cut", "list"])
def test_unreadable_files_are_never_replaced(home, damage):
    torn = {}
    for f in [*home.path.glob("*.json"), *(home.path / "state").glob("*.json"), *home.path.glob("*/*.jsonl")]:
        if f.name in ("repos.json", "imported.json") or damage == "list" and f.suffix == ".jsonl":
            continue
        text = f.read_text()
        torn[f] = text[:len(text) // 2] if damage == "cut" else '["x", 1, null]'
        f.write_text(torn[f])
    for args in READS:
        home.run(*args)
    wt = home.worktree("retry-queue")
    home.run("greenlight", "ade", "worktree", "set", "--worktree", f"id:{wt}", "--comment", "A new goal")
    home.run("fullsend", "on", "retry-queue")
    # a ledger refuses the write and says so; nothing is written
    for args in (("tasks", "add", "new"), ("auto", "list"), ("auto", "add", "x", "--schedule", "0 3 31 2 *", "--prompt", "p"),
                 ("fullsend", "config", "--effort", "max"),
                 ("greenlight", "verify", "acme/widgets", "43", "fail", "--sha", SHAS[43], "--defect", "x")):
        p = home.run(*args, ok=False)
        assert p.returncode and "Traceback" not in p.stderr, args
        assert p.stderr.strip() or '"error"' in p.stdout, args
    checks = {c["check"]: c for c in json.loads(home.run("diag", "doctor", ok=False).stdout)["checks"]}
    assert checks["config_json"] == {"check": "config_json", "ok": False, "state": "invalid"}
    del torn[home.path / "last.json"]  # the scan's own output
    for f, text in torn.items():
        kept = [f, *f.parent.glob(f"{f.name}.unreadable-*")]
        assert any(k.exists() and k.read_text().startswith(text) for k in kept), f"{f.name}: its text is gone"


def test_set_aside_keeps_only_what_cannot_be_read(tmp_path):
    from _gl import state_io
    f = tmp_path / "x.json"
    for text in (None, "", "{}", "[]", '{"a": 1}'):
        if text is not None:
            f.write_text(text)
        assert state_io.set_aside(f) is None
    f.write_text("[1]")
    assert state_io.set_aside(f, lambda data: isinstance(data, list)) is None
    for raw in (b"[1]", b"false", b"0", b'{"a": 1', b'{"a": "\xff"}'):  # the last: JSON, but no reader can decode it
        f.write_bytes(raw)
        kept = state_io.set_aside(f)
        assert kept and kept.read_bytes() == raw and f.exists()
    with pytest.raises(IsADirectoryError):  # there but unreadable: the writer stops
        state_io.set_aside(tmp_path)


def test_a_mistyped_setting_falls_back_to_its_default(gl_home):
    from _gl import config_store
    (gl_home / "config.json").write_text('{"adopt": null, "auto_merge": "yes", "merge_method": "squash", "mine": 1}')
    cfg = config_store.config()
    assert cfg["adopt"] == config_store.DEFAULTS["adopt"] and cfg["auto_merge"] is False
    assert cfg["merge_method"] == "squash" and cfg["mine"] == 1


def test_a_full_send_file_of_the_wrong_shape_is_kept(gl_home, tmp_path):
    import fullsend
    f = gl_home / "fullsend.json"
    for text in ('{"members": [{"name": "old"}], "version": 2}', '{"members": {"/old": "yes"}}', '{"members": {"/ol'):
        f.write_text(text)
        fullsend.set_member(str(tmp_path), "new", "new", True)
        assert list(json.loads(f.read_text())["members"]) == [str(tmp_path.resolve())]
        assert text in [k.read_text() for k in gl_home.glob("fullsend.json.unreadable-*")]
    kept = len(list(gl_home.glob("fullsend.json.unreadable-*")))
    fullsend.set_member(str(tmp_path), "new", "new", False)
    assert len(list(gl_home.glob("fullsend.json.unreadable-*"))) == kept, "a whole file leaves no copy"


def test_a_torn_repo_list_is_kept(gl_home, tmp_path):
    import ade_basement
    f = gl_home / "repos.json"
    texts = ['["/old",', '[{"path": "/old"}, 7]']
    for text in texts:
        f.write_text(text)
        ade_basement.remember(str(tmp_path))
        assert json.loads(f.read_text()) == [str(tmp_path)]
    assert sorted(k.read_text() for k in gl_home.glob("repos.json.unreadable-*")) == sorted(texts)


ODD = {"id": "t-12345678", "text": "keep", "history": "called the vendor", "links": ["fix", {"mr": "!42"}], "due": 5}


def test_odd_task_fields_outlive_other_writes(gl_home):
    import tasks
    f = gl_home / "tasks.json"
    f.write_text(json.dumps({"version": 2, "tasks": [ODD, dict(ODD, text="same id"), "a note"]}))
    tasks.add("another")
    data = json.loads(f.read_text())
    assert not lost({"version": 2, "tasks": [ODD, dict(ODD, text="same id"), "a note"]}, data)
    f.write_text(json.dumps({"tasks": [ODD]}))
    tasks.add_note(ODD["id"], "Still on it")  # this one replaces the text that stood where the history goes
    task = json.loads(f.read_text())["tasks"][0]
    assert [h["note"] for h in task["history"]] == ["Still on it"] and task["links"] == ODD["links"]
    assert task["unreadable"] == [{"history": "called the vendor"}]
    for was, kept in ((task["unreadable"], task["unreadable"]), ({"history": "older"}, [{"history": "older"}]), ("x", ["x"])):
        f.write_text(json.dumps({"tasks": [ODD | {"unreadable": was}]}))
        tasks.add_note(ODD["id"], "Again")  # a second repair keeps what the first one kept
        assert json.loads(f.read_text())["tasks"][0]["unreadable"] == [*kept, {"history": "called the vendor"}]


@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
def test_odd_links_inside_a_task_are_listed_and_kept(home):
    odd = [{"id": f"t-0000000{i}", "text": f"Task {i}", "links": links} for i, links in enumerate((
        {"workspaces": 7}, {"workspaces": "fix-auth"}, {"workspaces": [["a"], "fix-auth", None]}, {"workspaces": {"a": 1}, "mr": ["!42"], "issue": {}}))]
    (home.path / "tasks.json").write_text(json.dumps({"tasks": odd}))
    listed = home.run("tasks", "list", "--all").stdout.splitlines()
    assert ["fix-auth" in line for line in listed] == [False, True, True, False]
    assert [t["id"] for t in json.loads(home.run("tasks", "list", "--ws", "fix-auth", "--json").stdout)] == [odd[1]["id"], odd[2]["id"]]
    for t in odd:
        home.run("tasks", "show", t["id"])
        home.run("tasks", "note", t["id"], "Seen")
        home.run("tasks", "close", t["id"])
    assert [t["links"] for t in home.json("tasks.json")["tasks"]] == [t["links"] for t in odd]


@pytest.mark.parametrize("home", ["2026-12"], indirect=True)
def test_odd_projects_of_a_task_are_shown_and_kept(home):
    odd = (7, True, False, 1.5, {"a": 1}, {}, None, [], "acme/widgets", ["acme/widgets", 7, None, ["b"], {"c": 1}])
    recs = [{"id": f"t-0000000{i}", "text": f"Task {i}", "projects": projects} for i, projects in enumerate(odd)]
    (home.path / "tasks.json").write_text(json.dumps({"tasks": recs}))
    for t in recs:
        shown = [line.split()[1:] for line in home.run("tasks", "show", t["id"]).stdout.splitlines() if line.startswith("projects:")]
        assert shown == ([["acme/widgets"]] if "acme/widgets" in str(t["projects"]) else []), t
    home.run("tasks", "note", recs[0]["id"], "Seen")
    assert [t["projects"] for t in home.json("tasks.json")["tasks"]] == list(odd)


def test_no_odd_task_field_stops_a_task_command(gl_home, capsys):
    import tasks
    full = {"id": "t-00000001", "ts": 1, "ts_ns": 1, "source": "chat", "text": "Ship", "status": "open", "done_when": "mr_merged",
            "links": {"workspaces": ["fix-auth"], "mr": "acme/widgets#42", "issue": "#7", "chat": "c"}, "next_check": 5, "due": "2026-12-01T00:00:00Z",
            "evidence": "e", "projects": ["acme/widgets"], "history": [{"ts": 1, "note": "created"}], "unreadable": [], "watch": {"paths": {}}}
    for key in full.keys() - {"id"}:
        for value in (None, 7, True, "x", ["a"], [["a"], None], {"a": 1}, [], {}):
            for args in (["show", full["id"]], ["list", "--all"], ["note", full["id"], "Seen"], ["close", full["id"]]):
                (gl_home / "tasks.json").write_text(json.dumps({"tasks": [full | {key: value}]}))
                assert not tasks.main(args), (key, value, args, capsys.readouterr().err)


def test_a_merge_saved_without_a_step_invents_none(gl_home):
    import greenlight
    row = {"id": "x", "name": "x", "mr": {"iid": 42, "state": "opened"}, "next": {"owner": "me", "step": "ready", "action": "mark ready for review"}}
    scan = {"scan_clock_id": "c", "scan_started_ns": 1, "rows": [row]}
    for said, state in (({"owner": "me"}, "merged"), ({"owner": "done"}, "merged"), ({"owner": "me", "phase": ["land"]}, "opened")):
        merge = {"request": True, "iid": 42, "row": {"next": said}}
        (gl_home / "last.json").write_text(json.dumps(
            scan | {"rows": [row, 7], "scan_started_ns": 2, "dashboard_base_started_ns": 0, "dashboard_merges": [merge]}))
        assert greenlight.keep(scan)
        got = json.loads((gl_home / "last.json").read_text())["rows"][0]
        assert got["mr"]["state"] == state and "sign it off" not in json.dumps(got.get("life")), said
        assert got["next"]["step"] == ("done" if state == "merged" else "ready"), said


def test_a_task_write_stops_when_the_ledger_cannot_be_read_again(gl_home):
    import tasks
    f = gl_home / "tasks.json"
    f.write_text(json.dumps({"tasks": ["keep me"]}))
    before = f.read_bytes()
    real, reads = Path.read_text, []

    def second_read_fails(self, *a, **kw):
        if self == f:
            reads.append(1)
            if len(reads) > 1:
                raise PermissionError("no")
        return real(self, *a, **kw)
    with mock.patch.object(Path, "read_text", second_read_fails), pytest.raises(PermissionError):
        tasks.add("another")
    assert f.read_bytes() == before


def test_tick_starts_only_whole_automations(gl_home):
    import auto
    due = {"schedule": "* * * * *"}
    (gl_home / "automations.json").write_text(json.dumps({
        "no-prompt": due, "text": "off", "nothing": None, "no-schedule": {"prompt": "p"}, "bad-cron": {"schedule": "x", "prompt": "p"},
        "odd-model": due | {"prompt": "p", "model": ["x"]},
        "ticks": due | {"kind": "orchestrator", "model": 5, "provider": ["x"]}, "unset": due | {"prompt": "p", "model": False, "provider": False},
        "good": due | {"prompt": "p"}}))
    with mock.patch.object(auto, "spawn") as spawn:
        auto.tick()
    assert [c.args for c in spawn.call_args_list] == [("ticks",), ("unset",), ("good",)]


def test_an_edit_that_repairs_an_automation_leaves_it_off(gl_home, monkeypatch, capsys):
    import auto
    (gl_home / "automations.json").write_text(json.dumps({
        "daily": False, "half": {"schedule": "* * * * *"}, "nothing": None, "bad-hour": {"schedule": "0 99 * * *", "prompt": "p"},
        "wanted": {"enabled": True}, "mine": {"schedule": "0 3 * * *", "prompt": "p"}}))
    for name in ("daily", "half", "nothing", "bad-hour", "wanted", "mine"):
        monkeypatch.setattr("sys.argv", ["auto.py", "edit", name, "--schedule", "* * * * *", "--prompt", "p"])
        auto.main()
    capsys.readouterr()
    saved = json.loads((gl_home / "automations.json").read_text())
    on = {name for name, a in saved.items() if a["enabled"]}
    assert len(saved) == 6 and on == {"mine"}, "even one whose own entry says it's on"


def test_a_damaged_run_record_hides_no_other(gl_home, monkeypatch, capsys):
    import auto
    (gl_home / "auto").mkdir(exist_ok=True)
    ts = 1796800000
    rows = [{"name": "first", "ts": ts, "status": "ok", "secs": 3, "summary": "fine"}, {"name": "number", "ts": ts, "summary": 42},
            {"name": "far", "ts": 10 ** 30}, *[{"name": "undated", "ts": None}, {"name": "undated", "ts": False}] * 20, {"ts": ts}, {"name": 7, "ts": ts}, ["x"], None,
            {"name": "last", "ts": ts}]
    (gl_home / "auto" / "runs.jsonl").write_bytes(b"\n".join(json.dumps(r).encode() for r in rows) + b'\n{"name": "\xff')
    monkeypatch.setattr("sys.argv", ["auto.py", "runs"])
    auto.main()
    assert [line.split()[2] for line in capsys.readouterr().out.splitlines()] == ["first", "number", "last"]


def test_a_receipt_counts_only_for_a_commit_it_names(gl_home):
    f, head, mr = gl_home / "verify.json", "c" * 40, {"iid": 1, "sha": "c" * 40}
    import greenlight
    from gl_core import verify_store
    for rec in ("pass", None, *({"verdict": "pass", "sha": sha, "round": "unknown"} for sha in (7, 0, False, ["c"]))):
        f.write_text(json.dumps({"a/b#1": rec}))
        assert greenlight.verify_status("a/b", 1, head) is None, rec
        assert (greenlight._check_verify("a/b", dict(mr)) or ["passed"])[0] == "agent", rec
    for odd in ("x", [], float("inf")):  # a round nobody can count is the first one; the commit still holds
        assert verify_store.verify_status("a/b", 1, head, verifications_fn=lambda odd=odd: {
            "a/b#1": {"verdict": "pass", "sha": head, "round": odd}})["phase"] == "pass"


def test_a_scan_file_whose_rows_are_no_list_reads_as_empty(gl_home):
    import ws_state
    for text in ('{"rows": 1}', "[]", '{"rows": ["x", {"id": "1"}, {"id": 7, "name": "a"}, {"id": "1", "name": ["a"]}, {"id": "1", "name": "a", "card": ["x"]}]}'):
        (gl_home / "last.json").write_text(text)
        assert ws_state._scan_rows() == [] and ws_state.current_key("fix-auth") == "fix-auth"
