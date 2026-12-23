"""Old and damaged $GREENLIGHT_HOME folders (tests/fixtures/homes) still load: no crash, nothing the user wrote lost.

Every fixture is made up. Each test builds one in a tempdir and runs the real CLIs on it, offline, in a scratch $HOME.
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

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
        return [f"{at}: {o!r}" for o in old if all(lost(o, n) for n in new)]
    return [] if old == new or old is None else [f"{at}: {old!r} -> {new!r}"]  # null held nothing: a default may fill it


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
    assert aside == ({"add-metrics", "retry-queue"} if home.name == "dirty" else set()), "only its cut card and the one that is a list"


@pytest.mark.parametrize("home", NAMES, indirect=True)
def test_scan_reads_the_old_state(home):
    rows = {r["name"]: r for r in json.loads(home.run("greenlight", "scan", "--json").stdout)["rows"]}
    assert set(rows) == set(BRANCHES)
    assert rows["fix-auth"]["goal"] == "Merge !42" and rows["fix-auth"]["mr"]["iid"] == 42
    # the old pass still counts at its commit, whatever fields its receipt lacks: on to the next step, not verified again
    assert (rows["fix-auth"]["next"]["step"], rows["fix-auth"]["next"]["owner"]) == ("ready", "me")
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
    home.run("tasks", "add", "A new task")
    home.run("auto", "add", "new-one", "--schedule", "0 3 31 2 *", "--prompt", "p")
    home.run("ws_state", "set", "fix-auth", "--decision", "A new decision")
    home.run("fullsend", "config", "--effort", "max", "--min-confidence", "0.8")
    home.run("fullsend", "on", "retry-queue")
    after = snapshot(home)
    assert after["goals.json"][str(wt)] == "A new goal"
    assert after["verify.json"]["acme/widgets#44"]["verdict"] == "fail"
    assert "A new task" in [t["text"] for t in after["tasks.json"]["tasks"] if isinstance(t, dict)]
    assert after["automations.json"]["new-one"]["prompt"] == "p"
    assert "A new decision" in after["state/fix-auth.json"]["decisions_made"]
    assert after["config.json"]["full_send"]["effort"] == "max"
    assert str(wt) in after["fullsend.json"]["members"]
    # what these commands replaced on purpose
    before["goals.json"].pop(str(wt), None)
    before["verify.json"].pop("acme/widgets#44", None)
    for key in ("full_send", "orchestrator"):
        before["config.json"].pop(key, None)
    before.pop("state/retry-queue.json", None)
    if before["fullsend.json"]:  # an entry broken by hand is no member (fullsend.load)
        before["fullsend.json"]["members"] = {k: v for k, v in before["fullsend.json"]["members"].items() if isinstance(v, dict) and v}
    for t in (before["tasks.json"] or {}).get("tasks", ()):
        if isinstance(t, dict) and isinstance(t.get("links"), list):
            t["links"] = {"workspaces": t["links"]}  # the one shape that is rewritten: same names, where readers look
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
    assert all(f"{n:24} broken" in listed for n in ("no-schedule", "no-prompt", "text", "nothing"))
    scan = home.run("greenlight", "scan")
    assert "ignoring adopt, audit" in scan.stderr and "my_own_note" not in scan.stderr
    checks = {c["check"]: c for c in json.loads(home.run("diag", "doctor", ok=False).stdout)["checks"]}
    assert checks["config_json"]["ok"] is True and checks["config_schema"]["state"] == "warnings"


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
    for text in (None, "", "{}", '{"a": 1}'):
        if text is not None:
            f.write_text(text)
        assert state_io.set_aside(f) is None
    f.write_text("[1]")
    assert state_io.set_aside(f, list) is None
    kept = state_io.set_aside(f)
    assert kept and kept.read_text() == "[1]" and not f.exists()


def test_a_mistyped_setting_falls_back_to_its_default(gl_home):
    from _gl import config_store
    (gl_home / "config.json").write_text('{"adopt": null, "auto_merge": "yes", "merge_method": "squash", "mine": 1}')
    cfg = config_store.config()
    assert cfg["adopt"] == config_store.DEFAULTS["adopt"] and cfg["auto_merge"] is False
    assert cfg["merge_method"] == "squash" and cfg["mine"] == 1
