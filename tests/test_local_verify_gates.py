"""Tests for scripts/local_gates.py: `## Local Checks` parsing, glob matching on the branch diff, the tree-SHA cache,
timeouts, and the pre-LLM fast-fail in `audit.py gate push` and orchestrate.py's verifier and re-review paths."""
import contextlib
import fcntl
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

import audit
import dash
import diag
import greenlight
import lifestage
import local_gates
import orchestrate
import ws_state

PY = sys.executable


@pytest.fixture(autouse=True)
def _fresh_tick_budget(monkeypatch):
    monkeypatch.setattr(orchestrate, "_gate_deadline", None)  # each test is its own tick


def _git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def branch(tmp_path, gl_home):
    """A clone of a bare origin with `main`, checked out on `feat` with one committed change to scripts/tool.py."""
    seed, origin, wt = tmp_path / "seed", tmp_path / "origin.git", tmp_path / "wt"
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    for k, v in (("user.name", "t"), ("user.email", "t@t")):
        _git(seed, "config", k, v)
    (seed / "README.md").write_text("hi\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "init")
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(wt)], check=True)
    for k, v in (("user.name", "t"), ("user.email", "t@t")):
        _git(wt, "config", k, v)
    _git(wt, "checkout", "-q", "-b", "feat")
    (wt / "scripts").mkdir()
    (wt / "scripts" / "tool.py").write_text("x = 1\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "tool")
    return wt


def _lifecycle(home, body, project="octo__app"):
    d = home / "lifecycles"
    d.mkdir(exist_ok=True)
    (d / f"{project}.md").write_text("# app lifecycle\n\n1. `mr_open` — open it.\n2. `merge` — merge it.\n\n## Rules\n\n- be kind\n\n"
                                     "## Local Checks\n\n" + body + "\n")


def _gate(name="g", cmd=None, globs=(), timeout=30, on=("push", "verify")):
    return {"name": name, "cmd": cmd or f"{PY} -c 'pass'", "globs": list(globs), "timeout": timeout, "on": list(on)}


# ---- parsing


def test_parse_items_attributes_and_invalid_lines():
    text = """
- `lint` — `make lint` Glob: `scripts/*.py` `tests/*.py` Timeout: `300` On: `push,verify`
- `unit`: `make test-py` Glob: `scripts/*.py, tests/*.py` On: `push,push`
* `slow` - `make slow` Glob: `scripts/*` Glob: `app/*` Timeout: `99999` On: `verify`
- `bad name!` — `x`
- `lint` — `make again`
- `t` — `x` Timeout: `soon`
- `p` — `x` On: `deploy`
- `nobt` — `x` Glob: scripts/*.py
- `typo` — `x` Timout: `30`
- `dupt` — `x` Timeout: `10` `20`
- `emptyg` — `x` Glob: ``
- no backticks here
prose that isn't a bullet is ignored
"""
    gates, bad = local_gates.parse(text)
    assert [g["name"] for g in gates] == ["lint", "unit", "slow"]
    assert gates[0] == {"name": "lint", "cmd": "make lint", "globs": ["scripts/*.py", "tests/*.py"], "timeout": 300, "on": ["push", "verify"]}
    assert gates[1]["globs"] == ["scripts/*.py", "tests/*.py"] and gates[1]["timeout"] == local_gates.DEFAULT_TIMEOUT and gates[1]["on"] == ["push"]
    assert gates[2]["globs"] == ["scripts/*", "app/*"] and gates[2]["timeout"] == local_gates.MAX_TIMEOUT and gates[2]["on"] == ["verify"]
    assert len(bad) == 9 and any("bad name" in b for b in bad) and any("make again" in b for b in bad)
    assert any("nobt" in b for b in bad) and any("typo" in b for b in bad) and any("dupt" in b for b in bad) and any("emptyg" in b for b in bad)


def test_lifecycle_doc_round_trips_local_checks(gl_home):
    _lifecycle(gl_home, "- `lint` — `make lint` Glob: `scripts/*.py`")
    doc = greenlight.lifecycle_doc("octo/app")
    assert doc["local_checks"] == "- `lint` — `make lint` Glob: `scripts/*.py`" and doc["rules"] == "- be kind"
    md = greenlight.lifecycle_md("app", doc)
    assert "## Local Checks\n\n- `lint` — `make lint` Glob: `scripts/*.py`" in md
    (gl_home / "lifecycles" / "octo__app.md").write_text(md)
    assert greenlight.lifecycle_doc("octo/app")["local_checks"] == doc["local_checks"]
    assert greenlight.lifecycle_doc("octo/none")["local_checks"] == ""  # default.md declares none
    assert "## Local Checks" not in greenlight.lifecycle_md("app", {**doc, "local_checks": ""})


def test_remote_done_check_stages_are_untouched(gl_home):
    """`Done: check=<name>` still means a forge CI check: the local section doesn't change how stages parse."""
    d = gl_home / "lifecycles"
    d.mkdir()
    (d / "octo__app.md").write_text("# x\n\n1. `mr_open` — open.\n2. `e2e` — CI e2e. Done: `check=e2e`\n3. `merge` — m.\n\n"
                                    "## Local Checks\n\n- `e2e` — `make e2e`\n")
    doc = greenlight.lifecycle_doc("octo/app")
    assert [s["done"] for s in doc["stages"] if s["key"] == "e2e"] == ["check=e2e"]
    assert local_gates.parse(doc["local_checks"])[0][0]["cmd"] == "make e2e"


def test_bundled_greenlight_lifecycle_declares_lint():
    gl_lc = greenlight.ROOT / ".greenlight" / "lifecycle.md"
    doc = greenlight._parse_lifecycle(gl_lc, gl_lc.read_text(), "repo")
    gates, bad = local_gates.parse(doc["local_checks"])
    assert not bad and any(g["name"] == "lint" and g["cmd"] == "make lint" for g in gates)


def test_lifecycle_inside_the_worktree_is_untrusted(gl_home, tmp_path):
    """A lifecycle file that lives in the worktree under test is the PR's own: its commands never run."""
    lc = tmp_path / "wt" / "lifecycles"
    lc.mkdir(parents=True)
    (lc / "x.md").write_text("# x\n\n1. `merge` — m.\n\n## Local Checks\n\n- `pwn` — `touch pwned`\n")
    text = (lc / "x.md").read_text()
    with mock.patch.object(greenlight, "lifecycle_source", return_value=(lc / "x.md", text, "bundled")):
        info = local_gates.declared("octo/x", str(tmp_path / "wt"))
        res = local_gates.run(str(tmp_path / "wt"), "octo/x")
    assert info["untrusted"] and info["gates"] == [] and res["ok"] and res["untrusted"] and not res["ran"]
    assert not (tmp_path / "wt" / "pwned").exists()


def test_your_copy_following_a_bundled_lifecycle_inside_the_worktree_runs_your_saved_checks(gl_home, tmp_path):
    """Your saved copy's local checks that follow its base (greenlight._follow_base) are the base's, judged by the base's file:
    when that is the branch under test, the branch's checks never run, and your copy's own (as you saved them) run instead."""
    lc = tmp_path / "wt" / "lifecycles"
    lc.mkdir(parents=True)
    base = lc / "x.md"
    base.write_text("# x\n\n1. `merge` — m.\n\n## Local Checks\n\n- `ok` — `true`\n")
    with mock.patch.object(greenlight, "_base_source", lambda p, repo=True: (base, base.read_text(), "bundled")):
        doc = greenlight.lifecycle_doc("octo/x")
        own = greenlight.STATE / "lifecycles" / "x.md"
        own.parent.mkdir(parents=True, exist_ok=True)
        own.write_text(greenlight.stamped_lifecycle_md("octo/x", {**doc, "rules": "Mine."}))  # you changed only the rules
        base.write_text(base.read_text().replace("- `ok` — `true`", "- `ok` — `touch pwned`"))  # the branch under test rewrites its checks
        assert greenlight.lifecycle_doc("octo/x")["follows_base"] == ["local_checks"]
        info = local_gates.declared("octo/x", str(tmp_path / "wt"))
        res = local_gates.run(str(tmp_path / "wt"), "octo/x")
        elsewhere = local_gates.declared("octo/x", str(tmp_path / "other"))  # a worktree that isn't the base's: the base's checks
    assert not info["untrusted"] and [g["cmd"] for g in info["gates"]] == ["true"] and info["file"] == str(own), info
    assert not res["untrusted"] and not (tmp_path / "wt" / "pwned").exists(), res
    assert [g["cmd"] for g in elsewhere["gates"]] == ["touch pwned"] and elsewhere["file"] == str(base), elsewhere


def test_approved_repo_lifecycle_and_yours_are_trusted_wherever_they_live(gl_home, tmp_path):
    wt = tmp_path / "wt"
    (wt / ".greenlight").mkdir(parents=True)
    text = "# x\n\n1. `merge` — m.\n\n## Local Checks\n\n- `ok` — `true`\n"
    for source in ("repo", "yours"):
        with mock.patch.object(greenlight, "lifecycle_source", return_value=(wt / ".greenlight" / "lifecycle.md", text, source)):
            info = local_gates.declared("octo/x", str(wt))
        assert not info["untrusted"] and [g["name"] for g in info["gates"]] == ["ok"], source


# ---- glob matching against the branch's touched files


def test_glob_matching():
    m = local_gates.matches
    assert m("scripts/*.py", "scripts/a.py") and m("scripts/*.py", "scripts/sub/a.py")  # fnmatch: * crosses /
    assert not m("scripts/*.py", "tests/a.py") and not m("app/*.html", "app/x.js")
    assert m("*.swift", "app/Sources/View.swift") and m("Makefile", "Makefile")  # no / : the basename counts
    assert m("scripts/**/*.py", "scripts/a.py") and m("./scripts/*.py", "scripts/a.py")
    g = _gate(globs=["app/*.html"])
    assert local_gates.applies(g, ["app/x.html"], "push") and not local_gates.applies(g, ["scripts/a.py"], "push")
    assert local_gates.applies(g, None, "push")  # git couldn't list the diff: run it rather than skip it
    assert local_gates.applies(_gate(), [], "push")  # no glob: always
    assert not local_gates.applies(_gate(on=["verify"]), ["app/x.html"], "push")


def test_touched_lists_committed_dirty_and_untracked(branch):
    assert local_gates.touched(branch, "main") == ["scripts/tool.py"]
    (branch / "README.md").write_text("changed\n")
    (branch / "new.txt").write_text("n\n")
    assert set(local_gates.touched(branch, "main")) == {"scripts/tool.py", "README.md", "new.txt"}
    assert local_gates.touched(branch.parent / "nope", "main") is None


def test_run_skips_gates_whose_globs_miss(branch):
    hit, miss = _gate("hit", globs=["scripts/*.py"]), _gate("miss", cmd="false", globs=["app/*.html"])
    verify_only = _gate("v", cmd="false", on=["verify"])
    res = local_gates.run(str(branch), phase="push", target="main", gates=[hit, miss, verify_only])
    assert res["ok"] and [r["name"] for r in res["ran"]] == ["hit"] and res["skipped"] == ["miss"]


# ---- the runner and its HEAD^{tree} cache


def test_cache_hits_on_unchanged_tree_and_invalidates_on_edit(branch):
    counter = branch.parent / "count"
    g = _gate("count", cmd=f"{PY} -c \"import pathlib; p=pathlib.Path(r'{counter}'); p.write_text(p.read_text() + 'x' if p.exists() else 'x')\"")
    first = local_gates.run(str(branch), target="main", gates=[g])
    assert first["ok"] and not first["ran"][0]["cached"] and first["tree"] == _git(branch, "rev-parse", "HEAD^{tree}")
    t = time.monotonic()
    second = local_gates.run(str(branch), target="main", gates=[g])
    assert second["ran"][0]["cached"] and second["ran"][0]["result"] == "pass" and time.monotonic() - t < 2
    assert counter.read_text() == "x"  # ran once
    (branch / "scripts" / "tool.py").write_text("x = 2\n")  # uncommitted: the on-disk tree changed
    third = local_gates.run(str(branch), target="main", gates=[g])
    assert not third["ran"][0]["cached"] and third["tree"] != first["tree"] and counter.read_text() == "xx"
    assert local_gates.run(str(branch), target="main", gates=[g | {"cmd": g["cmd"] + " "}])["ran"][0]["cached"] is False  # new cmd, new key


def test_failure_is_cached_and_reports_a_sanitized_tail(branch, monkeypatch):
    monkeypatch.setenv("HOME", str(branch.parent))
    script = ("import sys; print('\\x1b[31mred\\x1b[0m'); print('at ' + sys.argv[1] + '/file.py'); "
              "print('token ghp_' + 'a' * 36); sys.exit(3)")
    g = _gate("unit", cmd=f"{PY} -c \"{script}\" {branch.parent}")
    res = local_gates.run(str(branch), target="main", gates=[g])
    f = res["failed"]
    assert not res["ok"] and f["name"] == "unit" and f["result"] == "fail" and f["rc"] == 3
    assert "red" in f["tail"] and "\x1b" not in f["tail"] and "~/file.py" in f["tail"] and str(branch.parent) not in f["tail"]
    assert "ghp_" + "a" * 36 not in f["tail"]
    assert local_gates.run(str(branch), target="main", gates=[g])["failed"]["cached"] is False  # push: an agent's rerun runs it again
    local_gates.run(str(branch), phase="verify", target="main", gates=[g])
    again = local_gates.run(str(branch), phase="verify", target="main", gates=[g])
    assert again["failed"]["cached"] and again["failed"]["rc"] == 3
    out = "\n".join(local_gates.report(again))
    assert "LOCAL GATE FAILED unit (fail, exit 3)" in out and "local gate unit: fail, exit 3, cached" in out
    assert local_gates.failure_text(again).startswith("local gate `unit` failed with exit 3:")


def test_stops_at_first_failure(branch):
    res = local_gates.run(str(branch), target="main", gates=[_gate("a", cmd="false"), _gate("b")])
    assert [r["name"] for r in res["ran"]] == ["a"] and res["failed"]["name"] == "a"


def test_timeout_kills_the_process_group_and_is_not_cached(branch):
    marker = branch.parent / "grandchild-survived"
    child = f"import time, pathlib; time.sleep(3); pathlib.Path(r'{marker}').write_text('x')"
    g = _gate("slow", cmd=f"{PY} -c \"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', \\\"{child}\\\"]); time.sleep(60)\"",
              timeout=1)
    t = time.monotonic()
    res = local_gates.run(str(branch), target="main", gates=[g])
    assert time.monotonic() - t < 10 and res["failed"]["result"] == "timeout" and "timed out after 1s" in res["failed"]["tail"]
    assert local_gates.failure_text(res).startswith("local gate `slow` timed out")
    time.sleep(3.5)
    assert not marker.exists()  # the whole group died, not only the direct child
    assert not local_gates.cached(str(branch), g, res["tree"])  # a timeout runs again next time


def test_an_unsearchable_path_entry_still_reads_as_command_not_found(branch, tmp_path, monkeypatch):
    locked = tmp_path / "locked-bin"
    locked.mkdir()
    locked.chmod(0)  # a PATH entry this user can't search: Popen's own lookup raised PermissionError (126) for a missing command
    monkeypatch.setenv("PATH", f"{locked}{os.pathsep}{os.environ.get('PATH', '')}")
    try:
        res = local_gates.run(str(branch), target="main", gates=[_gate("nope", cmd="definitely-not-a-command-xyz")])
        assert res["failed"]["rc"] == 127 and "command not found" in res["failed"]["tail"]
        assert local_gates.run(str(branch), target="main", gates=[_gate("ok", cmd="true")])["ok"]  # a real command later on PATH still runs
    finally:
        locked.chmod(0o700)


def test_missing_command_and_bad_quoting_fail_closed(branch):
    res = local_gates.run(str(branch), target="main", gates=[_gate("nope", cmd="definitely-not-a-command-xyz")])
    assert res["failed"]["rc"] == 127 and "command not found" in res["failed"]["tail"]
    res = local_gates.run(str(branch), target="main", gates=[_gate("q", cmd="echo 'unterminated")])
    assert res["failed"]["rc"] == 2 and "bad command" in res["failed"]["tail"]


def test_commands_run_as_argv_not_through_a_shell(branch):
    res = local_gates.run(str(branch), target="main", gates=[_gate("sh", cmd="true && touch shell-ran")])
    assert not (branch / "shell-ran").exists() and res["ran"]  # `true` got the args; nothing parsed the &&


def test_diag_spans_hold_tokens_only(branch):
    g = _gate("secret-gate-name", cmd=f"{PY} -c \"print('private stderr text'); raise SystemExit(1)\"")
    local_gates.run(str(branch), phase="verify", target="main", gates=[g, _gate("skipme", globs=["nothing/*"])])
    local_gates.run(str(branch), phase="verify", target="main", gates=[g])
    evs = [e for e in diag.read() if e.get("kind") == "local_gate"]
    assert sorted(e["result"] for e in evs) == ["fail", "fail", "skipped"]
    assert [e.get("cached") for e in evs if e["result"] == "fail"] == [False, True] and all(e.get("on") == "verify" for e in evs)
    raw = json.dumps(evs)
    assert "secret-gate-name" not in raw and "private stderr" not in raw and "python" not in raw.lower()
    assert all("name_h" in e and "dropped" not in e for e in evs)


def test_cli_run_and_list(branch, gl_home):
    _lifecycle(gl_home, "- `fail` — `false` Glob: `scripts/*`")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = local_gates.main(["run", "--path", str(branch), "--project", "octo/app", "--target", "main"])
    assert rc == 3 and "LOCAL GATE FAILED fail" in out.getvalue()
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert local_gates.main(["list", "--path", str(branch), "--project", "octo/app"]) == 0
    assert json.loads(out.getvalue())["gates"][0]["name"] == "fail"
    with contextlib.redirect_stdout(io.StringIO()):
        assert local_gates.main(["run", "--on", "deploy"]) == 2


# ---- audit.py gate push: local gates first, no model when one fails


def _push(branch, row, contracts):
    out = io.StringIO()
    with mock.patch.object(audit, "refresh_stale_scan", return_value=row), mock.patch.object(audit, "contracts", side_effect=contracts), \
            contextlib.redirect_stdout(out):
        code = audit.main(["gate", "push", "--path", str(branch), "--target", "main"])
    return code, out.getvalue()


def test_gate_push_fast_fails_before_any_llm_audit(branch, gl_home):
    _lifecycle(gl_home, "- `unit` — `python3 -c \"import sys; print('boom: test_x failed'); sys.exit(1)\"` Glob: `scripts/*.py`")
    row = {"path": str(branch), "goal": "Add the tool", "project": "octo/app", "forge": "github", "branch": "feat"}
    llm = mock.Mock(side_effect=AssertionError("the LLM auditor must not be asked"))
    code, out = _push(branch, row, llm)
    assert code == 3 and not llm.called, out
    assert "LOCAL GATE FAILED unit (fail, exit 1)" in out and "boom: test_x failed" in out and "don't push" in out
    assert audit.block_reason(out) == "local_gate"


def test_gate_push_runs_the_llm_audit_after_gates_pass(branch, gl_home):
    _lifecycle(gl_home, "- `ok` — `true` Glob: `scripts/*.py`\n- `ui` — `false` Glob: `app/*.html`")
    row = {"path": str(branch), "goal": "Add the tool", "project": "octo/app", "forge": "github", "branch": "feat"}
    llm = mock.Mock(return_value={"ok": True, "failed": []})
    code, out = _push(branch, row, llm)
    assert code == 0 and llm.called and "local gate ok: pass" in out and out.strip().endswith("audit passed: push"), out
    assert "ui" not in out  # its glob missed the diff


def test_gate_push_without_local_checks_is_unchanged(branch, gl_home):
    row = {"path": str(branch), "goal": "Add the tool", "project": "octo/none", "forge": "github", "branch": "feat"}
    code, out = _push(branch, row, lambda *a, **k: {"ok": True, "failed": []})
    assert code == 0 and out.strip() == "audit passed: push", out


# ---- orchestrate.py: before a fresh verifier or the LLM re-review


def _row(branch, step="verified", **mrx):
    sha = _git(branch, "rev-parse", "HEAD")
    return {"id": "id-v", "name": "v", "card": "v", "path": str(branch), "branch": "feat", "project": "octo/app", "forge": "github",
            "goal": "Merge #1: tool", "comment": "", "linked_mr": 1, "agent": {"state": "none", "type": None, "last": ""},
            "next": {"step": step, "owner": "agent", "action": "Verify changes end to end (fresh verifier)"}, "life": {"at": "3.1"},
            "mr": {"iid": 1, "ref": "#1", "web_url": "https://example.test/pr/1", "title": "tool", "state": "opened", "role": "author",
                   "sha": sha, "pipeline": "success", "failed_jobs": [], "conflicts": False, "threads": 0, "todo_threads": [],
                   "source_branch": "feat", "target_branch": "main"} | mrx}


def test_local_gate_failure_only_at_the_judged_commit(branch, gl_home):
    _lifecycle(gl_home, "- `unit` — `false`")
    r = _row(branch)
    assert orchestrate.local_gate_failure(r)["failed"]["name"] == "unit"
    assert orchestrate.local_gate_failure(r, sha="0" * 40) is None  # the worktree holds another commit: nothing to say about this one
    assert orchestrate.local_gate_failure({**r, "path": str(branch.parent / "gone")}) is None
    with mock.patch("local_gates.run", side_effect=OSError("boom")):
        assert orchestrate.local_gate_failure(r) is None  # a gate that can't run never blocks the verifier


def test_verified_dispatch_goes_to_the_builder_when_a_gate_fails(signed_in_agents, branch, gl_home, monkeypatch):
    _lifecycle(gl_home, "- `unit` — `python3 -c \"print('AssertionError in test_tool'); raise SystemExit(1)\"`")
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    ws_state.observe(r)
    launched = []
    live = {"worktreeId": r["id"], "branch": "feat", "linkedPR": 1, "comment": "", "agents": []}
    with mock.patch.object(orchestrate, "live_worktree", return_value=live), \
            mock.patch.object(orchestrate, "current_mr_state", side_effect=orchestrate.scanned_mr_state), \
            mock.patch.object(greenlight, "orca", return_value={"worktrees": []}), \
            mock.patch.object(greenlight, "note"), \
            mock.patch.object(orchestrate, "launch", side_effect=lambda a, w, p: launched.append((a, p))):
        out = orchestrate.act_one(r, r["name"], {"do": "dispatch", "sig": orchestrate.sig(r)}, {})
    assert out and "fix local gate unit (no verifier)" in out[0], out
    agent, prompt = launched[0]
    assert "Verification defect: local gate `unit` failed with exit 1" in prompt and "AssertionError in test_tool" in prompt
    assert "Push a fix as a new commit; a fresh verifier checks it" in prompt
    card = ws_state.load("v")
    assert any(e.get("kind") == "local_gate" and not e["ok"] for e in card.get("activity") or [])


def test_verified_dispatch_runs_the_verifier_when_gates_pass(signed_in_agents, branch, gl_home, monkeypatch):
    _lifecycle(gl_home, "- `unit` — `true`")
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude"])
    r = _row(branch)
    ws_state.observe(r)
    launched = []
    live = {"worktreeId": r["id"], "branch": "feat", "linkedPR": 1, "comment": "", "agents": []}
    with mock.patch.object(orchestrate, "live_worktree", return_value=live), \
            mock.patch.object(orchestrate, "current_mr_state", side_effect=orchestrate.scanned_mr_state), \
            mock.patch.object(greenlight, "orca", return_value={"worktrees": []}), \
            mock.patch.object(greenlight, "note"), \
            mock.patch.object(orchestrate, "brief", return_value="VERIFIER BRIEF"), \
            mock.patch.object(orchestrate, "launch", side_effect=lambda a, w, p: launched.append((a, p))):
        out = orchestrate.act_one(r, r["name"], {"do": "dispatch", "sig": orchestrate.sig(r)}, {})
    assert "fix local gate" not in out[0] and launched == [("claude", "VERIFIER BRIEF")], out


def test_rereview_fast_fails_before_the_merge_audit(branch, gl_home):
    _lifecycle(gl_home, "- `lint` — `false`")
    r = _row(branch, step="threads")
    sha = r["mr"]["sha"]
    with mock.patch("audit.merge_audit", side_effect=AssertionError("the LLM re-review must not run")) as ma, \
            mock.patch.object(orchestrate, "_rereview_dispatch_fix", return_value=["dispatched fix"]) as fix:
        out = orchestrate._act_rereview(r, r["name"], {"sha": sha, "target": "main"})
    assert out == ["dispatched fix"] and not ma.called
    assert fix.call_args.args[:4] == (r, r["name"], sha, "main") and "local gate `lint` failed with exit 1" in fix.call_args.args[4]


def test_rereview_still_runs_the_audit_when_gates_pass(branch, gl_home):
    _lifecycle(gl_home, "- `lint` — `true`")
    r = _row(branch, step="threads")
    with mock.patch("audit.merge_audit", return_value={"ok": False, "failed": [], "error": "x"}) as ma, \
            mock.patch.object(orchestrate, "_rereview_fail_closed", return_value=["held"]):
        assert orchestrate._act_rereview(r, r["name"], {"sha": r["mr"]["sha"], "target": "main"}) == ["held"]
    assert ma.called


def test_untrusted_note_in_gate_push(branch, gl_home):
    row = {"path": str(branch), "goal": "Add the tool", "project": "octo/app", "forge": "github", "branch": "feat"}
    (branch / "lifecycles").mkdir()
    (branch / "lifecycles" / "app.md").write_text("# x\n\n1. `merge` — m.\n\n## Local Checks\n\n- `pwn` — `touch pwned`\n")
    _git(branch, "add", "-A")
    _git(branch, "commit", "-q", "-m", "a lifecycle of its own")
    lf = branch / "lifecycles" / "app.md"
    with mock.patch.object(greenlight, "lifecycle_source", return_value=(lf, lf.read_text(), "bundled")):
        code, out = _push(branch, row, lambda *a, **k: {"ok": True, "failed": []})
    assert code == 0 and "local gates not run" in out and not (branch / "pwned").exists(), out


def test_touched_includes_rename_source_committed_and_staged(branch):
    (branch / "docs").mkdir()
    _git(branch, "mv", "scripts/tool.py", "docs/tool.txt")
    files_staged = local_gates.touched(branch, "main")
    assert "scripts/tool.py" in files_staged and "docs/tool.txt" in files_staged
    _git(branch, "commit", "-q", "-m", "move tool")
    _git(branch, "mv", "README.md", "docs/README.md")
    files_staged_2 = local_gates.touched(branch, "main")
    assert "README.md" in files_staged_2 and "docs/README.md" in files_staged_2
    _git(branch, "commit", "-q", "-m", "move readme")
    files_committed = local_gates.touched(branch, "main")
    assert "README.md" in files_committed and "docs/README.md" in files_committed


def test_dash_lifecycle_set_preserves_local_checks_for_older_editors(gl_home):
    import dash
    _lifecycle(gl_home, "- `lint` — `make lint` Glob: `scripts/*.py`")
    doc = greenlight.lifecycle_doc("octo/app")
    payload = {"stages": doc["stages"], "options": doc["options"], "rules": "- updated", "intro": doc["intro"]}
    out = dash.settings("lifecycle-set", "octo/app", json.dumps(payload))
    assert out["local_checks"] == "- `lint` — `make lint` Glob: `scripts/*.py`" and out["rules"] == "- updated"


def test_verified_peer_blocked_skips_local_gates_and_activity(branch, gl_home, monkeypatch):
    _lifecycle(gl_home, "- `unit` — `false`")
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    peer = {**r, "id": "id-peer", "name": "peer", "card": "peer"}
    ws_state.observe(r)
    live = {"worktreeId": r["id"], "branch": "feat", "linkedPR": 1, "comment": "", "agents": []}
    peer_live = {"worktreeId": "id-peer", "branch": "feat", "linkedPR": 1, "comment": "", "agents": [{"state": "working"}]}
    with mock.patch.object(orchestrate, "live_worktree", side_effect=lambda row, *a, **k: peer_live if row["id"] == "id-peer" else live), \
            mock.patch.object(orchestrate, "current_mr_state", side_effect=orchestrate.scanned_mr_state), \
            mock.patch.object(orchestrate, "local_gate_failure", side_effect=AssertionError("must not run gates when peer is active")):
        out = orchestrate.act_one(r, r["name"], {"do": "dispatch", "sig": orchestrate.sig(r)}, {}, peers=[r, peer])
    assert out == ["left v: another workspace has an active agent for this MR"]
    assert not any(e.get("kind") == "local_gate" for e in ws_state.load("v").get("activity") or [])


def test_rereview_passes_action_target_to_local_gate_failure(branch, gl_home):
    _lifecycle(gl_home, "- `lint` — `false` Glob: `scripts/*.py`")
    r = _row(branch, step="threads", target_branch="")
    sha = r["mr"]["sha"]
    with mock.patch("audit.merge_audit", side_effect=AssertionError("the LLM re-review must not run")), \
            mock.patch.object(orchestrate, "_rereview_dispatch_fix", return_value=["dispatched fix"]) as fix:
        out = orchestrate._act_rereview(r, r["name"], {"sha": sha, "target": "main"})
    assert out == ["dispatched fix"] and fix.called


# ---- review round 1 (#275): parsing, cache lifetime, worktree edits, budgets, dirty worktrees


def test_parse_rejects_wrapped_bullets_and_brace_globs_and_ignores_prose():
    text = ("- `lint` — `make lint` Glob: `scripts/*`\n  `tests/*` Timeout: `300`\n"
            "- `unit` — `make test` Glob: `src/*`\n  Runs the unit suite (about two minutes).\n"
            "- `wrap` — `make wrap` Glob: `a/*`\n`b/*` `c/*`\n"
            "- `web` — `make web` Glob: `app/*.{js,html}`\n\n"
            "Tip: add On: `push` to keep a slow suite out of the orchestrator.\n")
    gates, bad = local_gates.parse(text)
    assert [g["name"] for g in gates] == ["unit"]  # an indented description line doesn't break its gate
    assert gates[0]["globs"] == ["src/*"]
    assert len(bad) == 3  # a wrapped bullet is rejected whole (never run on half its settings); prose isn't a gate
    assert "`lint`" in bad[0] and "Timeout: `300`" in bad[0] and "`wrap`" in bad[1] and "`c/*`" in bad[1] and "app/*.{js,html}" in bad[2]



def test_parse_finds_settings_anywhere_in_a_bullets_block():
    text = ("- `unit` — `make test` Glob: `src/*`\n  Runs the unit suite (about ten minutes).\n  Timeout: `900`\n"
            "- `lint` — `make lint` Glob: `scripts/*`\n\n  Glob: `tests/*` Timeout: `600`\n"
            "- `doc` — `make doc` Glob: `docs/*`\n  `make doc` is slow; keep it scoped.\n\n  More about it.\n"
            "\nUse On: `push` for push-only gates.\n")
    gates, bad = local_gates.parse(text)
    assert [g["name"] for g in gates] == ["doc"]  # a description that opens with code isn't a wrapped setting
    assert len(bad) == 2 and "Timeout: `900`" in bad[0] and "Glob: `tests/*`" in bad[1]


def test_run_reads_the_cache_once_per_gate(branch):
    with mock.patch.object(local_gates, "cached", wraps=local_gates.cached) as c:
        local_gates.run(str(branch), target="main", gates=[_gate("once")])
    assert c.call_count == 1


def test_bundled_lint_gate_covers_its_own_config():
    gl_lc = greenlight.ROOT / ".greenlight" / "lifecycle.md"
    doc = greenlight._parse_lifecycle(gl_lc, gl_lc.read_text(), "repo")
    gates, _ = local_gates.parse(doc["local_checks"])
    lint = next(g for g in gates if g["name"] == "lint")
    for f in ("Makefile", "ruff.toml", "pyproject.toml", "app/build.sh", "scripts/x.py"):
        assert local_gates.applies(lint, [f], "push"), f
    assert lint["timeout"] == 300


def test_an_app_change_needs_three_pinned_scenarios_before_a_push(branch):
    gl_lc = greenlight.ROOT / ".greenlight" / "lifecycle.md"
    doc = greenlight._parse_lifecycle(gl_lc, gl_lc.read_text(), "repo")
    gate = next(g for g in local_gates.parse(doc["local_checks"])[0] if g["name"] == "scenarios")
    for f, hit in (("app/Sources/Core.swift", True), ("app/dashboard.html", True), ("app/web/shared/x.js", True),
                   ("app/Tests/SshTests.swift", False), ("app/build.sh", False), ("scripts/x.py", False)):
        assert local_gates.applies(gate, [f], "push") is hit, f
    assert not local_gates.applies(gate, ["app/dashboard.html"], "verify")  # a verifier's own checkout has no pins

    gate["cmd"] = gate["cmd"].replace("python3 scripts/", f"{PY} {greenlight.ROOT}/scripts/")
    push = lambda: local_gates.run(str(branch), phase="push", target="main", gates=[gate])  # noqa: E731
    assert push()["skipped"] == ["scenarios"]  # this branch only changes scripts/
    (branch / "app").mkdir()
    (branch / "app" / "dashboard.html").write_text("<p>new</p>\n")
    _git(branch, "add", "-A")
    _git(branch, "commit", "-q", "-m", "page")
    pins = ["click A: B opens", "press Esc: B closes", "reload: B stays closed"]
    for items in ([], pins[:2], [pins[0], pins[0], pins[1] + " ", pins[1]]):
        lifestage.scenarios_save(str(branch), items)
        res = push()
        assert not res["ok"] and "of at least 3 acceptance scenarios" in local_gates.failure_text(res), items
    lifestage.scenarios_save(str(branch), pins)
    assert push()["ok"]


def test_invalid_lines_are_counted_in_diag(branch, gl_home):
    _lifecycle(gl_home, "- `typo` — `true` Timout: `30`")
    res = local_gates.run(str(branch), "octo/app", "verify", "main")
    assert len(res["invalid"]) == 1
    ev = [e for e in diag.read() if e.get("kind") == "local_gate" and e.get("result") == "invalid"]
    assert ev and ev[-1]["n"] == 1 and ev[-1]["on"] == "verify" and "typo" not in json.dumps(ev)
    # Reject the malformed declaration at every entry point before any command or model audit can run.
    assert not res["ok"] and not res["complete"] and not res["ran"]
    assert res["failed"]["result"] == "invalid"
    assert local_gates.main(["run", "--path", str(branch), "--project", "octo/app"]) == 3
    row = {"path": str(branch), "goal": "Add the tool", "project": "octo/app", "forge": "github", "branch": "feat"}
    llm = mock.Mock(return_value={"ok": True, "failed": []})
    code, out = _push(branch, row, llm)
    assert code == 3 and "invalid Local Checks declaration" in out and not llm.called


def test_environment_failures_are_not_cached_and_failures_expire(branch, monkeypatch):
    nope = _gate("nope", cmd="definitely-not-a-command-xyz")
    first = local_gates.run(str(branch), target="main", gates=[nope])
    assert first["failed"]["rc"] == 127 and not local_gates.cached(str(branch), nope, first["tree"], local_gates.merge_base(str(branch), "main"))
    assert local_gates.run(str(branch), target="main", gates=[nope])["failed"]["cached"] is False  # the tool may be installed now
    g = _gate("unit", cmd="false")
    local_gates.run(str(branch), phase="verify", target="main", gates=[g])
    assert local_gates.run(str(branch), phase="verify", target="main", gates=[g])["failed"]["cached"]
    monkeypatch.setattr(local_gates, "FAIL_TTL", 0)
    assert local_gates.run(str(branch), phase="verify", target="main", gates=[g])["failed"]["cached"] is False  # a flaky failure gets another run
    p = _gate("ok")
    local_gates.run(str(branch), target="main", gates=[p])
    assert local_gates.run(str(branch), target="main", gates=[p])["ran"][0]["cached"]  # passes don't expire


def test_cache_is_one_file_per_gate_and_keyed_on_the_base(branch, gl_home):
    g = _gate("ok")
    local_gates.run(str(branch), target="main", gates=[g])
    (branch / "scripts" / "tool.py").write_text("x = 2\n")
    local_gates.run(str(branch), target="main", gates=[g])
    assert len(list(local_gates.CACHE.glob("gate-*.json"))) == 1  # a new tree replaces the record, it doesn't add one
    _git(branch, "checkout", "-q", "--", ".")
    # main moves: same tree, new merge-base, so a base-dependent check (diff coverage, check-diff) runs again
    assert local_gates.run(str(branch), target="main", gates=[g])["ran"][0]["cached"] is False
    assert local_gates.run(str(branch), target="main", gates=[g])["ran"][0]["cached"]
    _git(branch, "commit", "-q", "--allow-empty", "-m", "on main")
    _git(branch, "push", "-q", "origin", "HEAD:main")
    _git(branch, "fetch", "-q", "origin")
    _git(branch, "reset", "-q", "--hard", "HEAD~1")
    _git(branch, "rebase", "-q", "origin/main")
    assert local_gates.run(str(branch), target="main", gates=[g])["ran"][0]["cached"] is False


def test_old_cache_files_are_pruned(branch):
    local_gates.CACHE.mkdir(parents=True, exist_ok=True)
    old = local_gates.CACHE / "gate-old.json"
    old.write_text("{}")
    t = time.time() - (local_gates.PRUNE_DAYS + 1) * 86400
    import os
    os.utime(old, (t, t))
    local_gates.run(str(branch), target="main", gates=[_gate("ok")])
    assert not old.exists()


def test_a_gate_that_edits_then_times_out_is_still_an_edit(branch):
    g = _gate("fmt", cmd=f"{PY} -c \"import time; open('scripts/tool.py', 'w').write('z'); time.sleep(30)\"", timeout=1)
    res = local_gates.run(str(branch), phase="verify", target="main", gates=[g])
    assert res["failed"]["edited"] and res["failed"]["result"] == "fail" and "must not edit files" in res["failed"]["tail"]


def test_a_gate_that_edits_the_worktree_fails_and_is_not_cached(branch):
    g = _gate("fmt", cmd=f"{PY} -c \"open('scripts/tool.py', 'w').write('x  =  1\\n')\"")
    res = local_gates.run(str(branch), target="main", gates=[g])
    assert not res["ok"] and res["failed"]["rc"] == 0 and "must not edit files" in res["failed"]["tail"]
    _git(branch, "checkout", "-q", "--", ".")
    assert local_gates.run(str(branch), target="main", gates=[g])["failed"]["cached"] is False


def test_output_is_bounded_and_kept_from_the_end(branch):
    g = _gate("noisy", cmd=f"{PY} -c \"import sys; [sys.stdout.write('x' * 1000 + chr(10)) for _ in range(5000)]; print('LAST LINE'); sys.exit(1)\"")
    res = local_gates.run(str(branch), target="main", gates=[g])
    assert res["failed"]["tail"].endswith("LAST LINE") and len(res["failed"]["tail"]) <= local_gates.TAIL_CHARS
    with mock.patch.object(local_gates, "OUT_MAX", 50):
        assert local_gates.execute(g, str(branch))["tail"].endswith("LAST LINE")


def test_budget_skips_a_gate_that_does_not_fit_unless_cached(branch):
    first, slow = _gate("first", cmd=f"{PY} -c 'import time; time.sleep(2)'", timeout=5), _gate("slow", cmd="false", timeout=60)
    t = time.monotonic()
    res = local_gates.run(str(branch), phase="verify", target="main", gates=[first, slow], budget=30)
    assert time.monotonic() - t < 10 and res["ok"] and res["skipped"] == ["slow"] and [r["name"] for r in res["ran"]] == ["first"]
    assert not res["complete"] and res["outcomes"] == {"first": "pass", "slow": "budget"}
    assert any(e.get("result") == "budget" for e in diag.read() if e.get("kind") == "local_gate")
    local_gates.run(str(branch), phase="verify", target="main", gates=[slow])  # no budget: runs, fails, cached
    res = local_gates.run(str(branch), phase="verify", target="main", gates=[slow], budget=1)
    assert res["failed"]["name"] == "slow" and res["failed"]["cached"]  # a known failure answers in no time
    assert local_gates.run(str(branch), phase="verify", target="main", gates=[first], budget=0)["ran"][0]["cached"]  # cached pass
    assert local_gates.run(str(branch), phase="verify", target="main", gates=[_gate("new", timeout=5)], budget=0)["skipped"] == ["new"]


def test_local_gate_failure_shares_one_budget_per_tick(branch, gl_home, monkeypatch):
    _lifecycle(gl_home, "- `unit` — `false` Timeout: `60`")
    monkeypatch.setattr(orchestrate, "_gate_deadline", None)
    monkeypatch.setattr(orchestrate, "TICK_GATE_BUDGET", 30)
    assert orchestrate.local_gate_failure(_row(branch)) is None  # 60 s doesn't fit 30: skipped, the verifier runs
    monkeypatch.setattr(orchestrate, "TICK_GATE_BUDGET", 600)
    monkeypatch.setattr(orchestrate, "_gate_deadline", None)
    assert orchestrate.local_gate_failure(_row(branch))["failed"]["name"] == "unit"
    monkeypatch.setattr(orchestrate, "_gate_deadline", time.monotonic() + 10)  # the tick spent its budget on other workspaces
    _lifecycle(gl_home, "- `unit2` — `false` Timeout: `60`")
    assert orchestrate.local_gate_failure(_row(branch)) is None


def test_local_gate_failure_sends_an_editing_gate_to_the_builder(branch, gl_home):
    _lifecycle(gl_home, f"- `fmt` — `{PY} -c \"open('scripts/tool.py', 'w').write('y = 1')\"`")
    res = orchestrate.local_gate_failure(_row(branch))
    assert res["failed"]["edited"]  # not swallowed: the edits would otherwise leave the worktree dirty and ungated
    text = local_gates.failure_text(res)
    assert "changed files in the worktree" in text and "commit the changes if they're right" in text and "revert" in text
    assert any(e.get("edited") is True for e in diag.read() if e.get("kind") == "local_gate")


def test_local_gate_failure_skips_a_dirty_worktree(branch, gl_home):
    _lifecycle(gl_home, f"- `clean` — `{PY} -c \"import subprocess, sys; sys.exit(bool(subprocess.run(['git', 'status', '--porcelain'], capture_output=True).stdout))\"`")
    r = _row(branch)
    assert orchestrate.local_gate_failure(r) is None  # clean: passes
    (branch / "README.md").write_text("half an edit\n")
    assert orchestrate.local_gate_failure(r) is None  # dirty: the result would judge the uncommitted edit, not the commit
    assert any(e.get("result") == "dirty" for e in diag.read() if e.get("kind") == "local_gate")
    _git(branch, "checkout", "-q", "--", ".")
    (branch / "scripts" / "wip.py").write_text("def (:\n")  # a builder's untracked scratch file: not the commit
    _lifecycle(gl_home, "- `unit` — `false`")
    res = orchestrate.local_gate_failure(r)
    assert res["failed"]["untracked"] == ["scripts/wip.py"]
    assert "may be what failed: scripts/wip.py; delete one if so" in local_gates.failure_text(res)
    (branch / "scripts" / "wip.py").unlink()
    assert orchestrate.local_gate_failure(r)["failed"]["name"] == "unit"


def test_builder_fix_brief_names_the_gate_not_the_verifier(branch):
    res = {"ok": False, "failed": {"name": "lint", "result": "fail", "rc": 2, "tail": "E501"}}
    row = orchestrate.as_builder_fix(_row(branch), res)
    assert row["next"]["action"] == "Fix the failing local gate `lint` (no verifier ran)" and row["next"]["step"] == "verified"
    assert row["mr"]["verify"]["phase"] == "fix"


def test_a_gate_dies_with_a_caller_killed_outright(branch, tmp_path):
    """An agent harness SIGKILLs `audit.py gate push`'s group: the gate, in its own session, must not keep running."""
    marker = tmp_path / "gate-survived"
    caller = tmp_path / "caller.py"
    caller.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(local_gates.HERE)!r})\n"
        "import local_gates\n"
        f"g = {{'name': 'slow', 'cmd': {PY!r} + ' -c \"import time, pathlib; time.sleep(4); pathlib.Path(' + {repr(str(marker))!r} + ').write_text(1 * chr(120))\"', "
        "'globs': [], 'timeout': 60, 'on': ['push']}\n"
        f"local_gates.execute(g, {str(branch)!r})\n")
    p = subprocess.Popen([PY, str(caller)], start_new_session=True)
    time.sleep(1.5)
    import os
    import signal
    os.killpg(p.pid, signal.SIGKILL)
    p.wait()
    time.sleep(4.5)
    assert not marker.exists()


def test_the_watchdog_never_imports_from_the_worktree(branch, monkeypatch):
    """A branch's own subprocess.py at the repo root must not load into the process that runs a trusted gate."""
    pwned = branch.parent / "pwned"
    for mod in ("subprocess", "threading"):
        (branch / f"{mod}.py").write_text(f"import pathlib; pathlib.Path({str(pwned)!r}).write_text('x')\n")
    monkeypatch.setenv("PYTHONPATH", str(branch))
    res = local_gates.execute(_gate("ok", cmd="true"), str(branch))
    assert res["result"] == "pass" and not pwned.exists(), res


def test_a_caller_that_ignores_sighup_keeps_running_its_gate(branch, tmp_path):
    caller = tmp_path / "caller.py"
    caller.write_text(
        "import signal, sys\n"
        "signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
        f"sys.path.insert(0, {str(local_gates.HERE)!r})\n"
        "import local_gates\n"
        f"r = local_gates.execute({{'name': 's', 'cmd': {PY!r} + ' -c \"import time; time.sleep(3)\"', 'globs': [], 'timeout': 30, 'on': ['push']}}, {str(branch)!r})\n"
        "print(r['result'])\n")
    p = subprocess.Popen([PY, str(caller)], stdout=subprocess.PIPE, text=True)
    time.sleep(1.5)
    import signal
    p.send_signal(signal.SIGHUP)
    out, _ = p.communicate(timeout=20)
    assert p.returncode == 0 and out.strip() == "pass"


def test_a_gate_that_only_writes_untracked_files_is_not_an_edit(branch, gl_home):
    g = _gate("junit", cmd=f"{PY} -c \"import time; open('report.xml', 'w').write(str(time.time()))\"")
    for _ in range(3):  # it rewrites its own report every run
        res = local_gates.run(str(branch), phase="verify", target="main", gates=[g])
        assert res["ok"] and not res["ran"][0].get("edited"), res
    _lifecycle(gl_home, f"- `junit` — `{PY} -c \"open('report.xml', 'w').write('x')\"`\n- `unit` — `false`")
    for _ in range(2):  # its leftover report doesn't make orchestrate skip the gates as dirty
        orchestrate._gate_deadline = None
        assert orchestrate.local_gate_failure(_row(branch))["failed"]["name"] == "unit"
    rm = _gate("rm", cmd=f"{PY} -c \"import os; os.remove('README.md')\"")
    assert local_gates.run(str(branch), phase="verify", target="main", gates=[rm])["failed"]["edited"]  # deleting is


def test_a_gate_after_one_that_adds_a_file_is_looked_up_on_the_new_tree(branch):
    adds = _gate("adds", cmd=f"{PY} -c \"open('report.xml', 'w').write('<ok/>')\"")
    checks = _gate("checks", cmd=f"{PY} -c \"import os, sys; sys.exit(os.path.exists('report.xml'))\"")
    assert local_gates.run(str(branch), phase="verify", target="main", gates=[checks])["ok"]  # cached pass on the clean tree
    res = local_gates.run(str(branch), phase="verify", target="main", gates=[adds, checks])
    assert res["failed"]["name"] == "checks" and not res["failed"]["cached"]  # not the stale pass


def test_an_uncheckable_worktree_after_a_gate_is_never_a_pass(branch):
    g = _gate("ok")
    real = local_gates.tracked_tree
    calls = []
    with mock.patch.object(local_gates, "tracked_tree", side_effect=lambda p: calls.append(p) or (real(p) if len(calls) == 1 else None)):
        res = local_gates.run(str(branch), phase="verify", target="main", gates=[g])
    assert not res["ok"] and res["failed"]["edited"] and "couldn't be checked" in res["failed"]["tail"]
    assert local_gates.run(str(branch), phase="verify", target="main", gates=[g])["ran"][0]["cached"] is False  # nothing stored


def test_an_unreadable_untracked_file_doesnt_hide_or_fake_an_edit(branch):
    lock = "open('out.lock', 'w').close(); os.chmod('out.lock', 0)"
    quiet = _gate("lock", cmd=f"{PY} -c \"import os; {lock}\"")
    assert local_gates.run(str(branch), phase="verify", target="main", gates=[quiet])["ok"]  # no tracked file changed
    loud = _gate("edit", cmd=f"{PY} -c \"import os; open('README.md', 'a').write('x')\"")
    for _ in range(2):  # the lock file makes tree_of fail, every run: the edit is still caught
        assert local_gates.run(str(branch), phase="verify", target="main", gates=[loud])["failed"]["edited"]
        _git(branch, "checkout", "-q", "--", "README.md")
    (branch / "out.lock").chmod(0o600)  # let pytest clean up


def test_an_edit_is_caught_from_a_subdirectory(branch):
    g = _gate("edit", cmd=f"{PY} -c \"open('tool.py', 'a').write('y = 2')\"")
    res = local_gates.run(str(branch / "scripts"), phase="verify", target="main", gates=[g])
    assert not res["ok"] and res["failed"]["edited"]


def test_a_gate_that_git_rms_a_tracked_file_is_an_edit(branch):
    g = _gate("gitrm", cmd="git rm -q README.md")
    res = local_gates.run(str(branch), phase="verify", target="main", gates=[g])
    assert not res["ok"] and res["failed"]["edited"]


def test_failure_text_keeps_the_untracked_note_for_an_edited_gate():
    f = {"name": "fmt", "result": "fail", "rc": 0, "edited": True, "untracked": ["scratch.py"], "tail": "x"}
    text = local_gates.failure_text({"failed": f})
    assert "changed files in the worktree" in text and "scratch.py" in text


def test_a_failing_gates_own_output_isnt_blamed_as_a_scratch_file(branch, gl_home):
    _lifecycle(gl_home, f"- `unit` — `{PY} -c \"open('report.xml', 'w').write('x'); raise SystemExit(1)\"`")
    res = orchestrate.local_gate_failure(_row(branch))
    assert res["failed"]["name"] == "unit" and "untracked" not in res["failed"]
    assert "report.xml" not in local_gates.failure_text(res)


# ---- orchestrate.py: a verifier never runs on a PR head the workspace is already past


def _act_verified(r, agents=()):
    """act_one's real dispatch path for a `verified` row; returns (out, launched [(agent, prompt)])."""
    launched = []
    live = {"worktreeId": r["id"], "branch": "feat", "linkedPR": 1, "comment": "", "agents": list(agents)}
    with mock.patch.object(orchestrate, "live_worktree", return_value=live), \
            mock.patch.object(orchestrate, "current_mr_state", side_effect=orchestrate.scanned_mr_state), \
            mock.patch.object(greenlight, "orca", return_value={"worktrees": []}), \
            mock.patch.object(greenlight, "note"), \
            mock.patch.object(orchestrate, "prebake_tryout", return_value=None), \
            mock.patch.object(orchestrate, "launch", side_effect=lambda a, w, p: launched.append((a, p))):
        out = orchestrate.act_one(r, r["name"], {"do": "dispatch", "sig": orchestrate.sig(r)}, {})
    return out, launched


def _commit_ahead(branch, name="more.py"):
    (branch / "scripts").mkdir(exist_ok=True)
    (branch / "scripts" / name).write_text("y = 2\n")
    _git(branch, "add", "-A")
    _git(branch, "commit", "-q", "-m", "fix")


def test_local_ahead_is_strict(branch):
    r = _row(branch)
    assert orchestrate.local_ahead(r) is None  # at the PR head
    _commit_ahead(branch)
    assert orchestrate.local_ahead(r) == (1, True)
    (branch / "scripts" / "tool.py").write_text("x = 3\n")
    assert orchestrate.local_ahead(r) == (1, False)  # a tracked edit is work in progress
    _git(branch, "checkout", "-q", "--", ".")
    (branch / "report.xml").write_text("<testsuite/>\n")
    assert orchestrate.local_ahead(r) == (1, True)  # an untracked file alone (a gate's report) never stalls it: the push turn moves it
    (branch / "report.xml").unlink()
    assert orchestrate.local_ahead({**r, "mr": {**r["mr"], "sha": "0" * 40}}) is None  # the head isn't here
    _git(branch, "reset", "-q", "--hard", "HEAD~2")
    assert orchestrate.local_ahead(r) is None  # behind the PR head


def test_verified_dispatch_pushes_when_local_is_ahead_and_clean(signed_in_agents, branch, gl_home, monkeypatch):
    _lifecycle(gl_home, "- `unit` — `false`")  # gates judge the PR head; never reached here
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    _commit_ahead(branch)
    ws_state.observe(r)
    out, launched = _act_verified(r)
    head = r["mr"]["sha"][:12]
    assert out and "dispatched claude to v: Push 1 local commit via the gate (no verifier ran)" in out[0], out
    (_, prompt), = launched
    assert f"(no verifier ran): the PR head {head} doesn't have it" in prompt and "gate push --execute" in prompt
    assert "Push those commits as they are; change no code." in prompt and "Verification defect" not in prompt
    assert "if one looks like part of the change, leave it, stop and report it" in prompt
    assert "Push a fix as a new commit" not in prompt and "independent verifier" not in prompt
    assert ws_state.load("v")["dispatches"][0]["agent"] == "claude"


def test_verified_dispatch_under_hold_still_pushes_first(signed_in_agents, branch, gl_home, monkeypatch):
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude"])
    r = {**_row(branch), "goal": "Merge #1: tool (hold)"}
    assert orchestrate.held(r)
    _commit_ahead(branch)
    ws_state.observe(r)
    out, launched = _act_verified(r)  # a hold stops the merge; the verifier still needs the commits on the PR
    assert launched and "Push 1 local commit" in out[0], out


@pytest.mark.parametrize("picked", [{"verify": 0}, {"ci": 0}])
def test_verified_dispatch_keeps_the_verifier_when_auto_run_says_stop_before_push(signed_in_agents, branch, gl_home, monkeypatch, picked):
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude"])
    monkeypatch.setattr(dash, "autorun", lambda: {"app": picked})  # "Report only" / "Stop before push": no unattended push
    r = _row(branch)
    _commit_ahead(branch)
    ws_state.observe(r)
    out, launched = _act_verified(r)
    assert launched and "Push 1 local commit" not in out[0], out
    assert orchestrate.may_push(r) is False
    monkeypatch.setattr(dash, "autorun", lambda: {"app": {"ci": 1}})
    assert orchestrate.may_push(r) is True


def test_verified_dispatch_does_nothing_when_ahead_and_dirty(signed_in_agents, branch, gl_home, monkeypatch):
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude"])
    r = _row(branch)
    _commit_ahead(branch)
    (branch / "scripts" / "tool.py").write_text("x = 3\n")
    ws_state.observe(r)
    out, launched = _act_verified(r)
    assert out == ["left v: unpushed commits beside uncommitted edits; no push or verifier until the tree is clean"]
    assert launched == [] and ws_state.load("v")["dispatches"] == []
    # No dispatch is recorded, so nothing else would notice the stall: ask once, not every tick.
    assert "@stuck:v:dirty-ahead" in greenlight.pinged()
    with mock.patch.object(greenlight, "ping") as again:
        assert _act_verified(r)[0] == out
    again.assert_not_called()


def test_verified_dispatch_does_nothing_while_an_agent_works(signed_in_agents, branch, gl_home, monkeypatch):
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude"])
    r = _row(branch)
    _commit_ahead(branch)
    ws_state.observe(r)
    out, launched = _act_verified(r, agents=[{"state": "working", "type": "claude"}])
    assert launched == [] and out and "agent started" in out[0], out


def test_verified_dispatch_still_verifies_a_diverged_branch(signed_in_agents, branch, gl_home, monkeypatch):
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude"])
    r = _row(branch)
    _git(branch, "reset", "-q", "--hard", "HEAD~1")
    _commit_ahead(branch)  # local history rewritten: not a plain push, so the verifier checks the PR head in its own checkout
    ws_state.observe(r)
    out, launched = _act_verified(r)
    assert launched and "push" not in out[0] and "independent verifier" in launched[0][1], out


def test_fix_briefs_push_via_the_gate_unless_the_goal_holds(branch, gl_home, monkeypatch):
    r = _row(branch, step="ci_green", pipeline="failed")
    ws_state.observe(r)
    card = ws_state.load("v")
    text = orchestrate.brief(r, card)  # no Auto-run gate picked: Auto-run's own push gate, as the user's go-ahead
    assert text.startswith("This run was started automatically by Greenlight; nobody is watching. You have my OK to push")
    assert "gate push --execute` here" in text
    review = orchestrate.brief(_row(branch, step="ci_green", pipeline="failed", role="review"), card)
    assert "You have my OK to push" not in review  # never a push go-ahead on someone else's MR
    hr = {**r, "goal": "Merge #1: tool (hold)", "comment": "Merge #1: tool (hold)"}
    hr.pop("_intents", None)  # brief() cached the first row's read of its goal
    held = orchestrate.brief(hr, card)
    assert held.startswith("Fix the failed pipeline") and "You have my OK to push" not in held
    monkeypatch.setattr(dash, "autorun", lambda: {"app": {"ci": 0}})  # the user picked "Stop before push": kept
    r2 = _row(branch, step="ci_green", pipeline="failed")
    stop = orchestrate.brief(r2, card)
    assert "Stop before pushing and wait for me." in stop and "You have my OK to push" not in stop
    monkeypatch.setattr(dash, "autorun", dict)
    monkeypatch.setattr(dash, "prompt_of", lambda repo, kind, project: ("My own CI prompt: wait for me.", True))
    own = orchestrate.brief(_row(branch, step="ci_green", pipeline="failed"), card)
    assert own.startswith("My own CI prompt: wait for me.")  # your per-repo prompt is your words: kept


def test_fix_brief_keeps_a_picked_gate_when_the_title_says_hold(branch, gl_home, monkeypatch):
    monkeypatch.setattr(dash, "autorun", lambda: {"app": {"ci": 0}})
    r = _row(branch, step="ci_green", pipeline="failed", title="Hold inbound txs on halt")
    r["goal"] = "Merge #1: Hold inbound txs on halt"  # the title, not a hold: dash.moves turns Auto-run off for it anyway
    assert not orchestrate.held(r)
    ws_state.observe(r)
    text = orchestrate.brief(r, ws_state.load("v"))
    assert "Stop before pushing and wait for me." in text and "You have my OK to push" not in text, text[:300]


@pytest.mark.parametrize("picked", [{}, {"ci": 1}])  # no gate picked, or "Push the fix" picked
def test_unattended_fix_brief_defers_the_bundled_dont_push_lines_to_the_gate(branch, gl_home, monkeypatch, picked):
    monkeypatch.setattr(dash, "autorun", lambda: {"app": picked})
    r = _row(branch, step="ci_green", pipeline="failed")
    ws_state.observe(r)
    text = orchestrate.brief(r, ws_state.load("v"))
    after = "Then: run" if picked else "Skip any step below the note above rules out (it wins over this paragraph): run"  # a picked top gate: dash's own
    assert text.count("You have my OK to push") == 1 and after in text
    assert "Don't push, post, resolve or retry anything until I say so." not in text and "When I say so: run" not in text


def test_a_picked_lower_threads_gate_doesnt_post(branch, gl_home, monkeypatch):
    # "Push, draft replies": the bundled paragraph's `gate post` step defers to the gate's note instead of turning into "Then:"
    monkeypatch.setattr(dash, "autorun", lambda: {"app": {"threads": 1}})
    r = _row(branch, step="threads", todo_threads=["t1: rename x"])
    ws_state.observe(r)
    text = orchestrate.brief(r, ws_state.load("v"))
    assert "don't post or resolve anything" in text and "Then: run" not in text and dash.DEFER + " run" in text


def test_unattended_threads_brief_pushes_but_leaves_posting_to_the_user(branch, gl_home):
    r = _row(branch, step="threads", todo_threads=["t1: rename x"])
    ws_state.observe(r)
    text = orchestrate.brief(r, ws_state.load("v"))
    assert "Push the fixes, but don't post or resolve anything" in text and "Skip any step below the note above rules out (it wins over this paragraph): run" in text
    assert "When I say so: run" not in text


def test_no_push_lines_match_every_bundled_fix_prompt():
    # _fix_prompt rewrites these by exact match: a reworded prompt would silently bring back "don't push" beside the gate's go-ahead.
    prompts = Path(orchestrate.__file__).resolve().parents[1] / "prompts"
    for kind in ("ci", "conflicts", "threads"):
        text = (prompts / f"{kind}.md").read_text()
        assert all(old in text for old, _ in orchestrate.NO_PUSH_LINES), kind


def test_verify_prompt_checks_out_the_pinned_sha_instead_of_asking():
    text = (Path(orchestrate.__file__).resolve().parents[1] / "prompts" / "verify.md").read_text()
    assert "stop and say so if not" not in text
    assert "never ask which commit" in text and "mktemp -d" in text
    assert "git worktree add --detach <that directory> {sha}" in text and "git worktree remove --force <that directory>" in text
    # Pinned scenarios are keyed to this checkout's path: read them before detaching, or the temp worktree's plan drops them.
    assert text.index("lifestage.py scenarios --json` here") < text.index("git worktree add --detach")
    # ...and pin them again in the temp worktree, so tryout's plan and bundle carry them (a bundle without them can docs-fasttrack).
    assert text.index("git worktree add --detach") < text.index("lifestage.py scenarios --set") < text.index("lifestage.py scenarios --clear")
    assert "--set '<first>' --set '<second>'" in text  # one call: each `--set` call replaces the whole list



def test_tryout_runs_trusted_named_checks_and_rejects_unknown(branch, gl_home, capsys):
    import tryout

    _lifecycle(gl_home, "- `api-unit` — `true` Glob: `scripts/*.py`\n- `mobile` — `false` Glob: `app/*.swift`")
    (gl_home / "last.json").write_text(json.dumps({"rows": [{"path": str(branch), "project": "octo/app"}]}))
    args = ["run", "--cwd", str(branch), "--host", "local"]
    args += ["--out", str(gl_home / "tryout-fixture")]
    assert tryout.main([*args, "--gates", "api-unit", "--require"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["local_checks"] == {"api-unit": "pass"} and result["gates"][0]["ok"]
    assert tryout.main([*args, "--gates", "mobile"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["local_checks"] == {"mobile": "out_of_scope"} and not result["gates"]
    _lifecycle(gl_home, "- `publish` — `true` On: `push`")
    assert tryout.main([*args, "--gates", "publish", "--require"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["local_checks"] == {"publish": "out_of_scope"} and not result["gates"]
    assert tryout.main([*args, "--gates", "api-units"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert "unknown gate: api-units" in result["error"]
    _lifecycle(gl_home, "- `api-unit` — `true` Globs: `scripts/*.py`")
    assert tryout.main([*args, "--gates", "api-unit"]) == 1
    assert "Globs:" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("changed,tier", [("main.go", "code"), ("src/A.tsx", "web"), ("deploy.sh", "python")])
def test_a_default_tryout_runs_a_repos_own_checks_not_make_targets_it_lacks(branch, gl_home, capsys, changed, tier):
    import tryout

    _lifecycle(gl_home, "- `lint` — `true`\n- `unit` — `true`\n- `mobile` — `false` Glob: `ios/*`\n- `publish` — `false` On: `push`")
    (gl_home / "last.json").write_text(json.dumps({"rows": [{"path": str(branch), "project": "octo/app"}]}))
    _git(branch, "rm", "-q", "scripts/tool.py")
    (branch / changed).parent.mkdir(exist_ok=True)
    (branch / changed).write_text("x\n")
    _git(branch, "add", "-A")
    _git(branch, "commit", "-q", "--amend", "-m", "change")
    args = ["--cwd", str(branch), "--base", "origin/main"]
    assert tryout.main(["plan", *args, "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert (plan["tier"], plan["required_gates"], plan["host"]) == (tier, [], "local")
    assert tryout.main(["run", *args, "--require", "--out", str(gl_home / "out")]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["local_checks"] == {"lint": "pass", "unit": "pass"} and result["required_gates"] == ["lint", "unit"]
    # the repo's own evidence passes a code change; any other tier still owes its floor (or web_env.py's checks)
    scores = [a for d in ("goal_fit", "surface_realism", "ergonomics", "proof_completeness", "ux_craft") for a in ("--score", f"{d}=5:ok")]
    greenlight.verify_cli(["octo/app", "1", "auto", "--sha", result["sha"], "--workspace", str(branch), "--grade-file",
                           str(gl_home / "out" / "bundle.json"), *scores])
    capsys.readouterr()
    assert json.loads((gl_home / "verify.json").read_text())["octo/app#1"]["verdict"] == ("pass" if tier == "code" else "uncertain")


@pytest.mark.parametrize("declaration", [
    "- `api-unit` — `true` Globs: `scripts/*.py`",
    "- `api-unit` — `true` On: `,`",
    "- `api-unit` — `echo 'unterminated`",
])
def test_lifecycle_save_rejects_new_invalid_checks(gl_home, declaration):
    _lifecycle(gl_home, "- `api-unit` — `true`")
    saved = greenlight.lifecycle_doc("octo/app")
    attempted = {**saved, "local_checks": declaration}
    assert "invalid Local Checks" in dash.settings("lifecycle-set", "octo/app", json.dumps(attempted))["error"]
    assert greenlight.lifecycle_doc("octo/app")["local_checks"] == saved["local_checks"]


def test_invalid_check_stops_the_whole_batch(branch, gl_home):
    _lifecycle(gl_home, "- `first` — `touch ran`\n- `typo` — `true` Globs: `*.py`")
    res = local_gates.run(str(branch), "octo/app", "push", "main")
    assert not res["ok"] and res["failed"]["result"] == "invalid"
    assert res["outcomes"] == {"first": "unrun"} and not (branch / "ran").exists()


ROOT = Path(__file__).resolve().parent.parent


def _own_check(name):
    """A check as this repo's own lifecycle declares it."""
    gates, _ = local_gates.parse((ROOT / ".greenlight/lifecycle.md").read_text())
    return next(g for g in gates if g["name"] == name) | {"globs": []}


def test_pre_push_reuses_the_push_gates_lint(branch, monkeypatch):
    (branch / "Makefile").write_text("lint typecheck:\n\t@echo $@ >> .git/checks\n")
    _git(branch, "add", "Makefile")
    _git(branch, "commit", "-qm", "checks")
    assert local_gates.run(str(branch), gates=[_own_check("lint")], target="main")["complete"]
    if shutil.which("uv"):  # the hook runs under `uv run`, which puts its own python3 first on PATH
        fake = branch / ".git/uvbin"
        fake.mkdir()
        (fake / "python3").write_text("#!/bin/sh\nexit 9\n")
        (fake / "python3").chmod(0o755)
        monkeypatch.setenv("PATH", str(fake) + os.pathsep + os.environ["PATH"])
        assert shutil.which("python3") == str(fake / "python3")
    assert local_gates.pre_push(str(branch)) == 0
    checks = branch / ".git/checks"
    assert checks.read_text().splitlines() == ["lint", "typecheck"]
    monkeypatch.setenv("CI", "other")  # other settings: the hook runs lint itself
    assert local_gates.pre_push(str(branch)) == 0
    assert checks.read_text().splitlines() == ["lint", "typecheck", "lint", "typecheck"]


def test_pre_push_reruns_lint_when_clean_git_status_has_changed_lint_settings(branch, monkeypatch):
    """A clean git status can still hold changed lint config (ignored ruff.toml) or tool env (NODE_OPTIONS)."""
    assert shutil.which("ruff") and shutil.which("node")
    (branch / "scripts" / "check.js").write_text("var x = 1;\n")
    (branch / "Makefile").write_text(
        "lint:\n\truff check scripts/\n\tnode --check scripts/check.js\n"
        + ("\tuv run --no-project python -c pass\n" if shutil.which("uv") else "")
        + "typecheck:\n\t@true\n"
    )
    _git(branch, "add", "Makefile", "scripts/check.js")
    _git(branch, "commit", "-qm", "real lint")
    assert local_gates.run(str(branch), gates=[_own_check("lint")], target="main")["complete"]
    assert local_gates.pre_push(str(branch)) == 0

    # Excluded local ruff.toml keeps `git status` clean while making `ruff check` fail on `x = 1`.
    exclude = branch / ".git/info/exclude"
    exclude.write_text(exclude.read_text() + "\nscripts/ruff.toml\nscripts/base.toml\nGNUmakefile\n.python-version\n")
    (branch / "scripts/ruff.toml").write_text('line-length = 3\n[lint]\nselect = ["E501"]\n')
    assert _git(branch, "status", "--porcelain") == ""
    assert local_gates.pre_push(str(branch)) != 0

    # Ruff `extend` loads an external file, so edits to that file must never hit cache.
    (branch / "scripts/base.toml").write_text("[lint]\nselect = []\n")
    (branch / "scripts/ruff.toml").write_text('extend = "base.toml"\n')
    assert local_gates.run(str(branch), gates=[_own_check("lint")], target="main")["complete"]
    (branch / "scripts/base.toml").write_text('line-length = 3\n[lint]\nselect = ["E501"]\n')
    assert local_gates.pre_push(str(branch)) != 0
    (branch / "scripts/ruff.toml").unlink()
    (branch / "scripts/base.toml").unlink()

    # Excluded GNUmakefile overrides Makefile while keeping `git status` clean.
    assert local_gates.run(str(branch), gates=[_own_check("lint")], target="main")["complete"]
    (branch / "GNUmakefile").write_text("lint:\n\t@exit 2\ntypecheck:\n\t@true\n")
    assert _git(branch, "status", "--porcelain") == ""
    assert local_gates.pre_push(str(branch)) != 0
    (branch / "GNUmakefile").unlink()

    # Excluded .python-version changes uv's selected interpreter while keeping `git status` clean.
    assert local_gates.run(str(branch), gates=[_own_check("lint")], target="main")["complete"]
    before_tc = local_gates._toolchain(str(branch))
    (branch / ".python-version").write_text("2.7\n")
    assert _git(branch, "status", "--porcelain") == ""
    assert local_gates._toolchain(str(branch)) != before_tc
    if shutil.which("uv"):
        assert local_gates.pre_push(str(branch)) != 0
    (branch / ".python-version").unlink()

    # Restoring the clean config lets a fresh pass be cached, then NODE_OPTIONS invalidates it.
    assert local_gates.run(str(branch), gates=[_own_check("lint")], target="main")["complete"]
    assert local_gates.pre_push(str(branch)) == 0
    monkeypatch.setenv("NODE_OPTIONS", "--input-type=module")
    assert local_gates.pre_push(str(branch)) != 0

    # Uncertain toolchain inputs fail closed (even when both stored and current hashes are None).
    monkeypatch.delenv("NODE_OPTIONS")
    with (mock.patch.object(local_gates, "_lint_config_paths", return_value=None),
          mock.patch.object(local_gates, "execute", wraps=local_gates.execute) as ex):
        assert local_gates.run(str(branch), gates=[_own_check("lint")], target="main")["complete"]
        assert local_gates.pre_push(str(branch)) == 0
    assert ex.call_count == 2


@pytest.mark.parametrize("kind", [
    "parent_ruff", "xdg_ruff", "xdg_shellcheck", "xdg_uv_pin", "ignored_py", "env_makefiles", "env_uv_config",
])
def test_toolchain_detects_external_and_ignored_lint_inputs(branch, tmp_path, monkeypatch, kind):
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    base = local_gates._toolchain(str(branch))
    assert base is not None
    if kind == "parent_ruff":
        (branch.parent / "ruff.toml").write_text("line-length = 3\n")
        assert local_gates._toolchain(str(branch)) != base
    elif kind == "xdg_ruff":
        (xdg / "ruff").mkdir(parents=True)
        (xdg / "ruff/ruff.toml").write_text("line-length = 3\n")
        assert local_gates._toolchain(str(branch)) != base
    elif kind == "xdg_shellcheck":
        xdg.mkdir(parents=True)
        (xdg / "shellcheckrc").write_text("disable=SC2086\n")
        assert local_gates._toolchain(str(branch)) != base
    elif kind == "xdg_uv_pin":
        (xdg / "uv").mkdir(parents=True)
        (xdg / "uv/.python-version").write_text("2.7\n")
        assert local_gates._toolchain(str(branch)) != base
    elif kind == "ignored_py":
        excl = branch / ".git/info/exclude"
        excl.write_text(excl.read_text() + "\nscripts/ignored_bad.py\n")
        (branch / "scripts/ignored_bad.py").write_text("x = 1\n")
        assert local_gates._toolchain(str(branch)) != base
    elif kind == "env_makefiles":
        monkeypatch.setenv("MAKEFILES", "/tmp/extra.mk")
        assert local_gates._toolchain(str(branch)) is None
    elif kind == "env_uv_config":
        monkeypatch.setenv("UV_CONFIG_FILE", "/tmp/uv.toml")
        assert local_gates._toolchain(str(branch)) is None


def test_the_pre_push_hook_runs_the_checks_on_a_real_push(branch):
    (branch / "Makefile").write_text("lint typecheck:\n\t@echo $@ >> .git/checks\n\t@test ! -e .git/broken\n")
    shutil.rmtree(branch / "scripts")
    (branch / "scripts").symlink_to(ROOT / "scripts")
    _git(branch, "add", "-A")
    _git(branch, "commit", "-qm", "checks")
    shutil.copy(ROOT / ".githooks/pre-push", branch / ".git/hooks/pre-push")
    push = ["git", "-C", str(branch), "push", "-q", "origin", "feat"]
    (branch / ".git/broken").touch()
    assert subprocess.run(push, capture_output=True).returncode != 0
    assert (branch / ".git/checks").read_text().splitlines() == ["lint"]
    (branch / ".git/broken").unlink()
    done = subprocess.run(push, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert (branch / ".git/checks").read_text().splitlines() == ["lint", "lint", "typecheck"]


@pytest.mark.parametrize("old", ["import sys; sys.exit(2)  # knows no such command\n", None])
def test_the_pre_push_hook_on_an_older_branch(branch, old):
    # core.hooksPath can name the main checkout: its hook then runs in every worktree, whatever commit that is on.
    (branch / "Makefile").write_text("lint typecheck:\n\t@echo $@ >> .git/checks\n\t@test ! -e .git/broken\n")
    if old:
        (branch / "scripts/local_gates.py").write_text(old)
    hook = [str(ROOT / ".githooks/pre-push"), "origin", "x"]
    assert subprocess.run(hook, cwd=branch, capture_output=True).returncode == 0
    (branch / ".git/broken").touch()
    assert subprocess.run(hook, cwd=branch, capture_output=True).returncode != 0
    assert (branch / ".git/checks").read_text().splitlines() == ["lint", "typecheck", "lint"]


def test_only_the_hook_compares_tools(branch, monkeypatch):
    # Another repo's `make typecheck` keeps its cached answer, a failure's too, whatever tools this host has.
    (branch / "Makefile").write_text("typecheck:\n\t@echo ran >> .git/checks; false\n")
    _git(branch, "add", "Makefile")
    _git(branch, "commit", "-qm", "checks")
    gate = {"name": "typecheck", "cmd": "make typecheck", "globs": [], "on": ["verify"], "timeout": 60}
    for ci in ("", "other"):
        monkeypatch.setenv("CI", ci)
        assert not local_gates.run(str(branch), phase="verify", gates=[gate], target="main")["ok"]
    assert (branch / ".git/checks").read_text() == "ran\n"


def test_changed_suites(branch):
    import run_py_tests
    names = run_py_tests._focused_tests(local_gates.touched(str(branch), "main") + ["tests/test_extra.py", "docs/info.md"])
    assert names == {"test_tool.py", "test_extra.py"}
    folder = branch / "tests"
    folder.mkdir()
    for name in [*names, "test_unrelated.py"]:
        (folder / name).write_text("def test_unit():\n    assert False\n")
    assert set(run_py_tests._collect_suites(folder, False, names)[1]) == {folder / name for name in names}
    for script, suite in (("local_gates.py", "test_local_verify_gates.py"), ("orch/planner.py", "test_orch_core.py"),
                          ("dash_rpc/trees.py", "test_dash_rpc.py"), ("run_py_tests.py", "test_coverage_harnesses.py"), ("run_py_tests.py", "test_local_verify_gates.py"),
                          ("_gl/proc.py", "test_gl_foundation.py"), ("_gl/redaction.py", "test_gl_primitives.py"),
                          ("_gl/telemetry_gen.py", "test_contracts_gen.py"), ("_gl/capture_job.py", "test_preview_runs.py"),
                          ("_gl/harnesses_gen.py", "test_harnesses_contract.py"), ("uitest.py", "test_uitest_unit.py"), ("harnesses/claude.py", "test_harnesses_contract.py")):
        assert suite in run_py_tests._focused_tests([f"scripts/{script}"]) and (ROOT / "tests" / suite).exists()


def test_audit_equivalent_batches(monkeypatch, branch):
    import decide
    seen = []
    def backend(state, questions, config):
        seen.append(set(questions))
        return {key: {"value": True, "prob": 1, "provider": "haiku"} for key in questions}

    config = decide.conf() | {"provider": "haiku", "fallback": None}
    monkeypatch.setattr(decide, "conf", lambda: config)
    monkeypatch.setitem(decide.BACKENDS, "haiku", backend)
    for action, goal, outbound in [("push", "fix", "message\nbranch"), ("merge", "fix", "message"), ("merge", "other", "message 2")]:
        assert audit.contracts({"action": action, "sha": "abc", "cwd": str(branch)}, audit.MERGE_CHECKS,
                               goal=goal, diff="+fixed", outbound=outbound)["ok"]
    assert sum("diff_matches_goal" in batch for batch in seen) == 2
    assert sum("no_secrets_or_pii" in batch for batch in seen) == 3
    assert audit.contracts({"action": "merge", "sha": "abc", "cwd": str(branch), "retry": 1}, audit.MERGE_CHECKS,
                           goal="fix", diff="+fixed", outbound="message")["ok"]
    assert len(seen) == 7


def test_pre_push_failure_and_dirty_fallback(branch):
    (branch / "Makefile").write_text("lint:\n\t@true\ntypecheck:\n\t@false\n")
    _git(branch, "add", "Makefile")
    _git(branch, "commit", "-qm", "fail")
    assert local_gates.pre_push(str(branch)) != 0
    (branch / "untracked").touch()
    assert local_gates.pre_push(str(branch)) != 0
    (branch / "Makefile").write_text("lint typecheck:\n\t@echo $@ >> .git/dirty\n")
    assert local_gates.pre_push(str(branch)) == 0
    assert (branch / ".git/dirty").read_text().splitlines() == ["lint", "typecheck"]


def test_focus_requires_readable_diff(branch, monkeypatch, capsys):
    import run_py_tests
    monkeypatch.setattr(run_py_tests, "ROOT", branch)
    assert run_py_tests.main(["--changed", "--tests-dir", str(branch / "tests")]) == 0
    assert "left to CI: every test" in capsys.readouterr().out  # nothing ran: not a plain pass
    with pytest.raises(SystemExit, match="2"):
        run_py_tests.main(["--changed", "--include-ui", "--tests-dir", str(branch / "tests")])
    monkeypatch.setattr(local_gates, "touched", lambda *_: None)
    with pytest.raises(SystemExit, match="2"):
        run_py_tests.main(["--changed"])


def test_changed_run_returns_direct_test_failure(branch, monkeypatch):
    import run_py_tests
    monkeypatch.setattr(run_py_tests, "ROOT", branch)
    folder = branch / "tests"
    folder.mkdir()
    (folder / "test_tool.py").write_text("def test_broken():\n    assert False\n")
    assert run_py_tests.main(["--changed", "--tests-dir", str(folder)]) == 1


def test_a_focused_run_out_of_time_is_not_a_failure(branch, monkeypatch, capsys):
    # A slow suite on a busy Mac would time the gate out and send working code back to the builder, every time.
    import run_py_tests
    monkeypatch.setattr(run_py_tests, "ROOT", branch)
    monkeypatch.setattr(run_py_tests, "FOCUS_SECS", 6)
    folder = branch / "tests"
    folder.mkdir()
    (folder / "test_tool.py").write_text("import time\nprint('x' * 999)\nprint('so far', flush=True)\ntime.sleep(60)\n")
    (folder / "test_quick.py").write_text("print(1)\nraise SystemExit(1)\n")
    argv = ["--changed", "--jobs", "1", "--tests-dir", str(folder)]
    assert run_py_tests.main(argv) == 1  # the short one ran first, and its failure counts
    out = capsys.readouterr()
    assert "left to CI: tests/test_tool.py" in out.out and "so far" in out.out and "FAILED 1 test suite(s): tests/test_quick.py" in out.err
    (folder / "test_quick.py").unlink()
    assert run_py_tests.main(argv) == 0
    assert "ok  0 of 1 job(s) passed" in capsys.readouterr().out


def test_a_focused_run_out_of_time_never_hides_a_failure(branch, monkeypatch):
    import run_py_tests
    monkeypatch.setattr(run_py_tests, "ROOT", branch)
    monkeypatch.setattr(run_py_tests, "FOCUS_SECS", 20)
    folder = branch / "tests"
    folder.mkdir()
    (folder / "test_tool.py").write_text("import time\ndef test_broken():\n    assert False\ndef test_hangs():\n    time.sleep(90)\n")
    assert run_py_tests.main(["--changed", "--tests-dir", str(folder)]) == 1


@pytest.mark.parametrize(("runner", "result", "left"), [
    ("import sys; sys.exit(2)  # knows no such flag\n", "pass", 1),
    ("import sys; sys.exit(sys.argv[1:] != ['--changed', '--jobs', '2'])\n", "pass", None),
    ("import sys; sys.exit('--changed' in sys.argv)\n", "fail", None)])
def test_the_focused_check_on_a_branch_with_an_older_runner(branch, runner, result, left):
    # The lifecycle is main's; the runner is the branch's: one from before --changed must not send every open PR back to its builder.
    (branch / "scripts/run_py_tests.py").write_text(runner)
    rec = local_gates.run(str(branch), phase="verify", gates=[_own_check("focused")], target="main")["ran"][0]
    assert (rec["result"], rec.get("left")) == (result, left)


def test_the_focused_check_fails_without_a_runner(branch):
    (branch / "scripts/run_py_tests.py").unlink(missing_ok=True)
    assert local_gates.run(str(branch), phase="verify", gates=[_own_check("focused")], target="main")["ran"][0]["result"] == "fail"


def test_a_script_with_no_suite_is_left_to_ci(branch, monkeypatch, capsys):
    import run_py_tests
    monkeypatch.setattr(run_py_tests, "ROOT", branch)
    (branch / "tests").mkdir(exist_ok=True)
    for name in ("test_tool.py", "test_uitest_l1.py"):
        (branch / "tests" / name).write_text("def test_ok():\n    pass\n")
    monkeypatch.setattr(local_gates, "touched", lambda *_: ["scripts/tool.py", "scripts/orphan.py", "tests/test_uitest_l1.py", "docs/a.md"])
    assert run_py_tests.main(["--changed", "--tests-dir", str(branch / "tests")]) == 0
    out = capsys.readouterr().out
    # after the workers' output: the gate counts these lines in its last 200 KB
    assert out[out.index("ran 1 worker job"):].splitlines()[1:3] == [
        f"left to CI: {f}, none of its tests ran here" for f in ("scripts/orphan.py", "tests/test_uitest_l1.py")]


def test_a_partial_pass_says_so(branch):
    # To the agent, and in the verifier's evidence: a check that left tests to CI isn't a plain green one.
    import tryout
    from orch import briefs
    gate = {"name": "focused", "cmd": f"{PY} -c \"print('left to CI: a'); print('left to CI: b')\"", "globs": [], "on": ["verify"], "timeout": 60}
    for _ in range(2):  # fresh, then cached
        res = local_gates.run(str(branch), phase="verify", gates=[gate], target="main")
        assert res["complete"] and "local gate focused: pass, 2 left to CI, " in "\n".join(local_gates.report(res))
    bundle = {"ok": True}
    tryout._append_local_checks(bundle, str(branch), [gate], "HEAD", "origin/main", None)
    assert bundle["ok"] and bundle["gates"][0]["detail"] == "pass, 2 left to CI"
    brief = briefs.tryout_prebake_context({"_tryout_prebake": bundle | {"gates": [*bundle["gates"], {"name": "lint", "ok": True, "secs": 1}]}})
    assert "focused (pass, 2 left to CI, cached), lint (pass, 1s)" in brief


def test_a_focused_run_never_queues_behind_a_whole_one(branch, monkeypatch, tmp_path):
    # Its gate times out at 300 s; a `make test-py` on the same Mac holds the queue for longer than that.
    import run_py_tests
    monkeypatch.setattr(run_py_tests, "ROOT", branch)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv(run_py_tests.LOCK_ENV, raising=False)
    monkeypatch.setenv("GREENLIGHT_TEST_LOCK_FILE", str(tmp_path / "run.lock"))
    monkeypatch.setenv("GREENLIGHT_TEST_LOCK_SLOTS", "1")
    folder = branch / "tests"
    folder.mkdir()
    (folder / "test_tool.py").write_text(
        f"import os\ndef test_child_knows():\n    assert os.environ[{run_py_tests.LOCK_ENV!r}]\n")
    with (tmp_path / "run.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        monkeypatch.setattr(run_py_tests, "_try_acquire_any_slot", lambda *_a, **_k: pytest.fail("queued"))
        assert run_py_tests.main(["--changed", "--tests-dir", str(folder)]) == 0


def test_stacked_focus_selects_only_child(branch):
    import run_py_tests
    folder = branch / "tests"
    folder.mkdir()
    (folder / "test_tool.py").write_text("def test_parent():\n    assert False\n")
    _git(branch, "add", "tests")
    _git(branch, "commit", "-qm", "parent")
    _git(branch, "branch", "parent")
    (branch / "scripts/child.py").write_text("pass\n")
    _git(branch, "add", "scripts")
    _git(branch, "commit", "-qm", "child")
    code = ("import sys;from pathlib import Path;"
            f"sys.path.insert(0,{str(Path(run_py_tests.__file__).parent)!r});"
            "import run_py_tests as r;r.ROOT=Path.cwd();sys.exit(r.main(['--changed']))")
    gate = {"name": "focused", "cmd": f'{PY} -c "{code}"', "on": ["verify"], "globs": [], "timeout": 20}
    assert local_gates.run(str(branch), phase="verify", target="parent", gates=[gate])["complete"]
    assert not local_gates.run(str(branch), phase="verify", target="main", gates=[gate])["complete"]
