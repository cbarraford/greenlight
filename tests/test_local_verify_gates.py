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
            mock.patch.object(orchestrate, "launch", side_effect=lambda a, w, p, *_a, **_kw: launched.append((a, p))):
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
            mock.patch.object(orchestrate, "launch", side_effect=lambda a, w, p, *_a, **_kw: launched.append((a, p))):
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


def _act_verified(r, agents=(), act=None):
    """act_one's real dispatch path for a `verified` row; returns (out, launched [(agent, prompt)])."""
    launched = []
    live = {"worktreeId": r["id"], "branch": "feat", "linkedPR": 1, "comment": "", "agents": list(agents)}
    with mock.patch.object(orchestrate, "live_worktree", return_value=live), \
            mock.patch.object(orchestrate, "current_mr_state", side_effect=orchestrate.scanned_mr_state), \
            mock.patch.object(greenlight, "orca", return_value={"worktrees": []}), \
            mock.patch.object(greenlight, "note"), \
            mock.patch.object(orchestrate, "prebake_tryout", return_value=None), \
            mock.patch.object(orchestrate, "launch", side_effect=lambda a, w, p, *_a, **_kw: launched.append((a, p))):
        out = orchestrate.act_one(r, r["name"], act or {"do": "dispatch", "sig": orchestrate.sig(r)}, {})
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


def test_dropped_push_turn_does_not_block_real_verify_as_repeat(signed_in_agents, branch, gl_home, monkeypatch):
    """PR #1225: push-only dispatch at verified -> user drops commit, branch resets to PR head -> real verifier runs."""
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    pr_sha = r["mr"]["sha"]
    _commit_ahead(branch)
    local_sha = _git(branch, "rev-parse", "HEAD")
    ws_state.observe(r)
    # Tick 1: plan + act dispatches the push-only job (no verifier ran)
    act1 = orchestrate.plan([r], {}, judge=False)[0]
    assert act1["do"] == "dispatch" and act1["sig"] == f"verified-push@{local_sha}:{pr_sha}", act1
    out1, launched1 = _act_verified(r)
    assert out1 and "Push 1 local commit via the gate (no verifier ran)" in out1[0], out1
    assert len(launched1) == 1
    d1 = ws_state.load("v")["dispatches"][0]
    assert d1["role"] == "push" and d1["sig"] == f"verified-push@{local_sha}:{pr_sha}", d1
    # Push gate blocked it; user chose to drop the commit; agent reset back to PR head and stopped.
    _git(branch, "reset", "-q", "--hard", pr_sha)
    assert orchestrate.local_ahead(r) is None
    card = ws_state.load("v")
    card["dispatches"][0]["ts"] = int(time.time()) - 600
    ws_state.save(card)
    # Tick 2: no verifier has run on pr_sha — fork() must NOT treat the resolved push job as a failed verify
    assert orchestrate.fork(r, ws_state.load("v")) is None
    assert orchestrate.failed_dispatches(r, ws_state.load("v")) is None
    assert ws_state.stage_attempts(ws_state.load("v"), r, check_local=True) is None
    act2 = orchestrate.plan([r], {}, judge=False)[0]
    assert act2["do"] == "dispatch" and act2["sig"] == f"verified@{pr_sha}", act2
    out2, launched2 = _act_verified(r)
    assert launched2 and "independent verifier" in launched2[0][1] and "Push 1 local commit" not in out2[0], (out2, launched2)
    # Once the real verifier ran on pr_sha, moved_on() credits the prior push even without check_local
    after = ws_state.load("v")
    assert ws_state.moved_on(after["dispatches"][1], r, after["dispatches"])


def test_failed_push_turn_with_commit_still_unpushed_is_caught_as_repeat(signed_in_agents, branch, gl_home, monkeypatch):
    """A push-only dispatch that leaves the same commit unpushed still triggers repeat guard and MAX_SAME_STEP."""
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    pr_sha = r["mr"]["sha"]
    _commit_ahead(branch, "a.py")
    sha1 = _git(branch, "rev-parse", "HEAD")
    ws_state.observe(r)
    out1, _ = _act_verified(r)
    assert out1 and "Push 1 local commit" in out1[0], out1
    card = ws_state.load("v")
    card["dispatches"][0]["ts"] = int(time.time()) - 600
    ws_state.save(card)
    # Same commit still unpushed: repeat guard MUST catch it
    why = orchestrate.fork(r, ws_state.load("v"))
    assert why and "didn't move it" in why and f"verified-push@{sha1}:{pr_sha}" in why, why
    assert orchestrate.failed_dispatches(r, ws_state.load("v")) is not None
    att = ws_state.stage_attempts(ws_state.load("v"), r, check_local=True)
    assert att and att["stuck"], att
    act_repeat = orchestrate.plan([r], {}, judge=False)[0]
    assert act_repeat["do"] == "fork" and "didn't move it" in act_repeat["why"], act_repeat
    # Stale stuck-push question stays open while sha1 is unpushed, and closes automatically if sha1 is dropped
    stuck_sig = act_repeat["sig"]
    card = ws_state.load("v")
    card["forks"][stuck_sig] = {"choice": orchestrate.FORK[-1], "done": True, "ping_key": "@stuck:v", "ts": int(time.time()) - 300}
    ws_state.save(card)
    rec = {"key": "@stuck:v", "ts": int(time.time()) - 300, "step": "verified", "sha": pr_sha}
    assert greenlight.stuck_moot("@stuck:v", rec, r, ws_state.load("v")) == ""
    assert greenlight._held_stuck_agent(r, ws_state.load("v"), [rec])
    # A new local commit (sha2) gets a fresh push attempt; if that also stays unpushed and a 3rd commit lands, MAX_SAME_STEP catches it
    _commit_ahead(branch, "b.py")
    assert greenlight.stuck_moot("@stuck:v", rec, r, ws_state.load("v"))  # old push question superseded by new local commit
    assert orchestrate.fork(r, ws_state.load("v")) is None
    out2, _ = _act_verified(r)
    assert out2 and "Push 2 local commits" in out2[0], out2
    card = ws_state.load("v")
    for d in card["dispatches"]:
        d["ts"] = int(time.time()) - 600
    ws_state.save(card)
    _commit_ahead(branch, "c.py")
    why_cap = orchestrate.fork(r, ws_state.load("v"))
    assert why_cap and "2 dispatches for step verified haven't passed it" in why_cap, why_cap
    # Dropping all local commits resets to pr_sha: resolved pushes no longer trip MAX_SAME_STEP and old stuck question is moot
    _git(branch, "reset", "-q", "--hard", pr_sha)
    assert greenlight.stuck_moot("@stuck:v", rec, r, ws_state.load("v"))
    assert orchestrate.fork(r, ws_state.load("v")) is None


def test_resolved_push_turns_do_not_consume_max_same_step_or_hide_real_verify_repeats(signed_in_agents, branch, gl_home, monkeypatch):
    """Resolved/landed pushes don't eat MAX_SAME_STEP, while real verify repeats on the same commit still fork."""
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    pr_sha = r["mr"]["sha"]
    ws_state.observe(r)
    now = int(time.time())
    # 1 older failed verify at an earlier PR sha + 1 resolved push at current pr_sha (local is clean at pr_sha)
    card = ws_state.load("v")
    card["dispatches"] = [
        {"ts": now - 400, "agent": "agy", "step": "verified", "sig": f"verified-push@deadbeef:{pr_sha}", "sha": pr_sha, "mr_iid": 1, "role": "push", "pending": False},
        {"ts": now - 800, "agent": "claude", "step": "verified", "sig": "verified@00001111", "sha": "00001111", "mr_iid": 1, "role": "verify", "pending": False},
    ]
    ws_state.save(card)
    assert orchestrate.fork(r, ws_state.load("v")) is None  # only 1 unresolved verify (< MAX_SAME_STEP - 1)
    # Landed push (PR head moved off its sha): moved_on is True even without git checks
    moved_row = {**r, "mr": {**r["mr"], "sha": "11112222"}}
    assert ws_state.moved_on(card["dispatches"][0], moved_row, card["dispatches"])
    # Real verify repeat on pr_sha (even after a resolved push) is still caught
    card["dispatches"].insert(1, {"ts": now - 600, "agent": "codex", "step": "verified", "sig": f"verified@{pr_sha}", "sha": pr_sha, "mr_iid": 1, "role": "verify", "pending": False})
    ws_state.save(card)
    why = orchestrate.fork(r, ws_state.load("v"))
    assert why and "codex" in why and "didn't move it" in why, why


def test_legacy_verified_push_dispatch_record_respects_role_both_ways(signed_in_agents, branch, gl_home, monkeypatch):
    """Cards recorded before verified-push@ (sig=verified@<sha>, role=push) preserve forks while ahead and retire them once dropped."""
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    pr_sha = r["mr"]["sha"]
    ws_state.observe(r)
    now = int(time.time())
    card = ws_state.load("v")
    card["dispatches"] = [
        {"ts": now - 30, "agent": "agy", "step": "verified", "sig": f"verified@{pr_sha}", "sha": pr_sha, "mr_iid": 1, "role": "push", "pending": False},
    ]
    ws_state.save(card)
    # Commit already dropped -> no repeat, no settling wait on the finished push, real verify dispatches immediately
    assert orchestrate.fork(r, ws_state.load("v")) is None
    assert orchestrate.plan([r], {}, judge=False)[0]["do"] == "dispatch"
    assert ws_state.stage_attempts(ws_state.load("v"), r, check_local=True) is None
    # Commit still unpushed -> legacy role=push record STILL catches the repeat AND preserves an existing legacy fork decision
    _commit_ahead(branch)
    card = ws_state.load("v")
    card["dispatches"][0]["ts"] = now - 600
    card["forks"][f"verified@{pr_sha}"] = {
        "choice": orchestrate.FORK[-1], "done": True, "provider": "user", "ping_key": "@stuck:v", "ts": now - 500,
    }
    ws_state.save(card)
    rec = {"key": "@stuck:v", "ts": now - 500, "step": "verified", "sha": pr_sha}
    why = orchestrate.fork(r, ws_state.load("v"))
    assert why and "a agy dispatch for this same situation" in why and "didn't move it" in why, why
    assert orchestrate.parked(r, {"v": ws_state.load("v")}, [rec])
    assert greenlight._held_stuck_agent(r, ws_state.load("v"), [rec])
    assert greenlight.stuck_moot("@stuck:v", rec, r, ws_state.load("v")) == ""
    act_held = orchestrate.plan([r], {}, judge=False)[0]
    assert act_held["do"] == "fork" and act_held["verdict"]["done"] and act_held["verdict"]["choice"] == orchestrate.FORK[-1], act_held
    # Dropping the unpushed commit back to pr_sha supersedes the legacy push fork so the fresh verifier runs
    _git(branch, "reset", "-q", "--hard", pr_sha)
    assert greenlight.stuck_moot("@stuck:v", rec, r, ws_state.load("v"))
    assert not greenlight._held_stuck_agent(r, ws_state.load("v"), [rec])
    assert not orchestrate.parked(r, {"v": ws_state.load("v")}, [rec])
    act_verify = orchestrate.plan([r], {}, judge=True)[0]
    assert act_verify["do"] == "dispatch" and act_verify["sig"] == f"verified@{pr_sha}", act_verify
    assert f"verified@{pr_sha}" not in ws_state.load("v")["forks"]


def test_diverged_or_unreadable_checkout_after_failed_push_fails_closed(signed_in_agents, branch, gl_home, monkeypatch):
    """After a failed push turn, a diverged branch, missing PR head, or failed git read must NOT count as resolved."""
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    pr_sha = r["mr"]["sha"]
    _commit_ahead(branch, "a.py")
    ws_state.observe(r)
    out1, _ = _act_verified(r)
    assert out1 and "Push 1 local commit" in out1[0], out1
    card = ws_state.load("v")
    card["dispatches"][0]["ts"] = int(time.time()) - 600
    ws_state.save(card)
    # Failed git status in stage_attempts(check_local=True) must NOT drop the unresolved push attempt
    with mock.patch.object(ws_state, "git", return_value=None):
        att_err = ws_state.stage_attempts(ws_state.load("v"), r, check_local=True)
    assert att_err and att_err["stuck"], att_err
    # Rewrite history so local branch diverges from pr_sha (both ahead and behind: local_ahead returns None)
    _git(branch, "reset", "-q", "--hard", f"{pr_sha}~1")
    _commit_ahead(branch, "rewritten.py")
    assert orchestrate.local_ahead(r) is None
    assert not orchestrate._push_head_cleared(r)
    why = orchestrate.fork(r, ws_state.load("v"))
    assert why and "didn't move it" in why, why
    assert orchestrate.failed_dispatches(r, ws_state.load("v")) is not None
    assert orchestrate.plan([r], {}, judge=False)[0]["do"] == "fork"
    # Missing PR head in local git also fails closed
    missing_pr = {**r, "mr": {**r["mr"], "sha": "0" * 40}}
    assert not orchestrate._push_head_cleared(missing_pr)
    # rereview@ push dispatches are never misclassified as verified-push
    assert not ws_state.is_verified_push({"step": "verified", "sig": f"rereview@{pr_sha}", "role": "push"})


def test_act_one_fails_closed_when_local_ahead_changes_between_plan_and_act(signed_in_agents, branch, gl_home, monkeypatch):
    """Any local-commit drift between plan() and act_one() fails closed instead of rewriting a['sig'] in place."""
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    pr_sha = r["mr"]["sha"]
    _commit_ahead(branch, "a.py")
    sha1 = _git(branch, "rev-parse", "HEAD")
    ws_state.observe(r)
    live = {"worktreeId": r["id"], "branch": "feat", "linkedPR": 1, "comment": "", "agents": []}
    launched = []

    def _run(act):
        with mock.patch.object(orchestrate, "live_worktree", return_value=live), \
                mock.patch.object(orchestrate, "current_mr_state", side_effect=orchestrate.scanned_mr_state), \
                mock.patch.object(greenlight, "orca", return_value={"worktrees": []}), \
                mock.patch.object(greenlight, "note"), \
                mock.patch.object(orchestrate, "prebake_tryout", return_value=None), \
                mock.patch.object(orchestrate, "launch", side_effect=lambda *a: launched.append(a)):
            return orchestrate.act_one(r, r["name"], act, {})

    # 1. Plan saw verified@pr_sha, then a local commit appeared before act_one -> fail closed
    out1 = _run({"do": "dispatch", "sig": f"verified@{pr_sha}"})
    assert "local commits changed" in out1[0] and not launched and not ws_state.load("v")["dispatches"], out1
    # 2. Plan saw verified-push@sha1:pr_sha, then commit was replaced by sha2 -> fail closed
    _commit_ahead(branch, "b.py")
    out2 = _run({"do": "dispatch", "sig": f"verified-push@{sha1}:{pr_sha}"})
    assert "local commits changed" in out2[0] and not launched and not ws_state.load("v")["dispatches"], out2
    # 3. Plan saw verified-push@sha1:pr_sha (or retry verdict v), then commits dropped -> fail closed (never bypasses parked verify)
    _git(branch, "reset", "-q", "--hard", pr_sha)
    out3 = _run({"do": "dispatch", "sig": f"verified-push@{sha1}:{pr_sha}"})
    assert "local commits changed" in out3[0] and not launched, out3
    out4 = _run({"do": "fork", "sig": f"verified-push@{sha1}:{pr_sha}", "why": "retry",
                 "verdict": {"choice": orchestrate.FORK[0], "provider": "user", "confidence": 1.0, "ts": int(time.time())}})
    assert "local commits changed" in out4[0] and not launched and not ws_state.load("v")["forks"], out4


def test_full_send_open_question_push_turn_keeps_consistent_sig_and_repeat_guard(signed_in_agents, branch, gl_home, monkeypatch):
    """Full send ahead + open_question falls through _recover_local to _prepare_verified_turn and must keep repeat/settling/attempts."""
    import fullsend

    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    pr_sha = r["mr"]["sha"]
    ws_state.observe(r)
    fullsend.set_member(str(branch), "v", "v", True, wid=r["id"], branch="feat")
    _commit_ahead(branch)
    local_sha = _git(branch, "rev-parse", "HEAD")
    greenlight.remember_ask(r["id"], "Which schema should I keep?", int(time.time()) * 1000)
    assert orchestrate.open_question(r)
    act1 = orchestrate.plan([r], {}, judge=False)[0]
    assert act1["do"] == "dispatch" and act1["sig"] == f"verified-push@{local_sha}:{pr_sha}", act1
    out1, launched1 = _act_verified(r)
    assert launched1 and "Push 1 local commit" in out1[0], out1
    # Settling guard holds immediately after launch
    act_settle = orchestrate.plan([r], {}, judge=False)[0]
    assert act_settle["do"] == "skip" and "settling" in act_settle["why"], act_settle
    # After settling, repeat guard and attempt count both recognize the same push turn
    card = ws_state.load("v")
    card["dispatches"][0]["ts"] = int(time.time()) - 600
    ws_state.save(card)
    assert orchestrate._attempts(r, ws_state.load("v"), act1["sig"], fullsend.generation(r)) == 1
    act_repeat = orchestrate.plan([r], {}, judge=False)[0]
    assert act_repeat["do"] == "fork" and "didn't move it" in act_repeat["why"], act_repeat


def test_full_send_parked_verified_row_keeps_verified_sig_when_ahead(branch, gl_home, monkeypatch):
    """Full send handles ahead commits via _recover_local; sig() keeps verified@<sha> so parked() stays parked."""
    import fullsend

    r = _row(branch)
    pr_sha = r["mr"]["sha"]
    ws_state.observe(r)
    fullsend.set_member(str(branch), "v", "v", True, wid=r["id"], branch="feat")
    _commit_ahead(branch)
    assert orchestrate.sig(r) == f"verified@{pr_sha}"
    card = ws_state.load("v")
    card["forks"][f"verified@{pr_sha}"] = {"choice": orchestrate.FORK[-1], "done": True, "provider": "rule", "ts": int(time.time()) + 10}
    ws_state.save(card)
    assert orchestrate.parked(r, {"v": ws_state.load("v")}, [])
    # A dropped Full send publish@ dispatch at verified does not count toward MAX_SAME_STEP or stage_attempts once synchronized
    _git(branch, "reset", "-q", "--hard", pr_sha)
    card = ws_state.load("v")
    now = int(time.time())
    card["dispatches"] = [
        {"ts": now - 400, "agent": "claude", "step": "verified", "sig": f"publish@deadbeef:{pr_sha}:base", "sha": pr_sha, "mr_iid": 1, "role": "push", "pending": False},
        {"ts": now - 800, "agent": "codex", "step": "verified", "sig": "verified@00001111", "sha": "00001111", "mr_iid": 1, "role": "verify", "pending": False},
    ]
    ws_state.save(card)
    assert orchestrate.fork(r, ws_state.load("v")) is None
    att = ws_state.stage_attempts(ws_state.load("v"), r, check_local=True)
    assert att and att["count"] == 1 and not att["stuck"], att
    card["dispatches"] = card["dispatches"][:1]
    ws_state.save(card)
    assert ws_state.stage_attempts(ws_state.load("v"), r, check_local=True) is None
    # Missing PR SHA cannot confirm local clearance for publish@
    no_sha = {**r, "mr": {**r["mr"], "sha": ""}}
    assert ws_state.stage_attempts(ws_state.load("v"), no_sha, check_local=True) is not None


def test_round2_regressions_parked_conflict_limit_open_question_clear_legacy_fork_and_drift(signed_in_agents, branch, gl_home, monkeypatch):
    """Cover Round 2 review findings: conflict retry cap in parked(), Full send open_question clear,
    new MAX_SAME_STEP fork on a legacy push card, drop_superseded recheck failure, and reverse post-prep drift."""
    import fullsend

    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    pr_sha = r["mr"]["sha"]
    ws_state.observe(r)
    now = int(time.time())

    # 1. parked() must NOT clear a no_conflicts fork whose MAX_AUTO_ATTEMPTS budget is already spent
    fullsend.set_member(str(branch), "v", "v", True, wid=r["id"], branch="feat")
    _commit_ahead(branch, "a.py")
    local_sha = _git(branch, "rev-parse", "HEAD")
    conflict_row = {
        **r,
        "next": {"step": "no_conflicts", "owner": "agent", "action": "Resolve conflicts"},
        "mr": {**r["mr"], "conflicts": True, "target_branch": "main"},
    }
    card = ws_state.load("v")
    card["forks"][f"no_conflicts@{pr_sha}"] = {
        "choice": orchestrate.FORK[-1], "done": True, "provider": "rule", "human_only": True,
        "conflict_target": "old-target-sha", "ts": now + 10,
    }
    ws_state.save(card)
    with mock.patch.object(fullsend, "conflict_target", return_value="new-target-sha"):
        assert orchestrate.parked(conflict_row, {"v": ws_state.load("v")}, [])

    # 2. Full send verified-push@L:P fork stays parked and open after open_question clears with L still ahead
    card = ws_state.load("v")
    push_key = f"verified-push@{local_sha}:{pr_sha}"
    card["forks"] = {
        push_key: {"choice": orchestrate.FORK[-1], "done": True, "provider": "user", "ping_key": "@stuck:v:push", "ts": now + 10},
    }
    ws_state.save(card)
    rec_push = {"key": "@stuck:v:push", "ts": now + 10, "step": "verified", "sha": pr_sha}
    assert not orchestrate.open_question(r)
    assert orchestrate.sig(r) == f"verified@{pr_sha}"
    assert orchestrate.parked(r, {"v": ws_state.load("v")}, [rec_push])
    assert greenlight._held_stuck_agent(r, ws_state.load("v"), [rec_push])
    assert greenlight.stuck_moot("@stuck:v:push", rec_push, r, ws_state.load("v")) == ""

    # 3. Legacy push card + 2 older no-verdict verifiers: a NEW MAX_SAME_STEP fork at verified@P is NOT retired as a legacy push fork
    fullsend.set_member(str(branch), "v", "v", False)
    _git(branch, "reset", "-q", "--hard", pr_sha)
    card = ws_state.load("v")
    card["dispatches"] = [
        {"ts": now - 300, "agent": "agy", "step": "verified", "sig": f"verified@{pr_sha}", "sha": pr_sha, "mr_iid": 1, "role": "push", "pending": False},
        {"ts": now - 600, "agent": "claude", "step": "verified", "sig": "verified@1111aaaa", "sha": "1111aaaa", "mr_iid": 1, "role": "verify", "pending": False},
        {"ts": now - 900, "agent": "codex", "step": "verified", "sig": "verified@2222bbbb", "sha": "2222bbbb", "mr_iid": 1, "role": "verify", "pending": False},
    ]
    card["forks"] = {}
    ws_state.save(card)
    assert orchestrate.set_fork("v", f"verified@{pr_sha}", {
        "choice": orchestrate.FORK[-1], "done": True, "provider": "user", "ping_key": "@stuck:v:cap",
        "why": "2 dispatches for step verified haven't passed it", "ts": now,
    })
    rec_cap = {"key": "@stuck:v:cap", "ts": now, "step": "verified", "sha": pr_sha}
    assert not orchestrate.fork_superseded(r, ws_state.load("v")["forks"][f"verified@{pr_sha}"], [rec_cap], card=ws_state.load("v"), s=f"verified@{pr_sha}")
    assert greenlight.stuck_moot("@stuck:v:cap", rec_cap, r, ws_state.load("v")) == ""
    act_cap = orchestrate.plan([r], {}, judge=True)[0]
    assert act_cap["do"] == "fork" and act_cap["verdict"]["done"] and act_cap["verdict"]["choice"] == orchestrate.FORK[-1], act_cap

    # 4. drop_superseded fails closed (keeps fork and ping) when second _push_head_cleared check returns False
    card = ws_state.load("v")
    card["forks"] = {
        f"verified@{pr_sha}": {"choice": orchestrate.FORK[-1], "done": True, "provider": "rule", "ping_key": "@stuck:v:leg", "ts": now - 200},
    }
    ws_state.save(card)
    resolved_pings = []
    with mock.patch.object(orchestrate, "_push_head_cleared", return_value=False), \
            mock.patch.object(greenlight, "pinged", return_value={"@stuck:v:leg": now - 200}), \
            mock.patch.object(greenlight, "resolve", side_effect=lambda *a: resolved_pings.append(a)):
        assert not orchestrate.drop_superseded(r, f"verified@{pr_sha}", ws_state.load("v")["forks"][f"verified@{pr_sha}"], ws_state.load("v"))
    assert not resolved_pings and f"verified@{pr_sha}" in ws_state.load("v")["forks"]

    # 5. Post-preparation drift check refuses a planned verified-push@ whose role degraded to verify between checks
    live = {"worktreeId": r["id"], "branch": "feat", "linkedPR": 1, "comment": "", "agents": []}
    launched = []
    with mock.patch.object(orchestrate, "live_worktree", return_value=live), \
            mock.patch.object(orchestrate, "current_mr_state", side_effect=orchestrate.scanned_mr_state), \
            mock.patch.object(greenlight, "orca", return_value={"worktrees": []}), \
            mock.patch.object(orchestrate, "_verified_push_drifted", return_value=False), \
            mock.patch.object(orchestrate, "prebake_tryout", return_value=None), \
            mock.patch.object(orchestrate, "launch", side_effect=lambda *a, **_kw: launched.append(a)):
        out = orchestrate.act_one(r, r["name"], {"do": "dispatch", "sig": push_key}, {})
    assert "local commits changed" in out[0] and not launched, out


def test_round3_regressions_fullsend_parked_verify_dirty_push_forks_and_peer_left(signed_in_agents, branch, gl_home, monkeypatch):
    """Cover Round 3 review findings: Full send parked verified@P stays parked when open_question + clean commit flip sig(),
    dirty/diverged push forks at verified@P clear on reset (both legacy and new-style), and _peer_left_keys uses fork_entry."""
    import fullsend

    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    pr_sha = r["mr"]["sha"]
    ws_state.observe(r)
    now = int(time.time())

    # 1. Full send row parked on an ordinary verified@P fork stays parked when open_question + clean local commit flip sig()
    fullsend.set_member(str(branch), "v", "v", True, wid=r["id"], branch="feat")
    _commit_ahead(branch, "a.py")
    local_sha = _git(branch, "rev-parse", "HEAD")
    greenlight.remember_ask(r["id"], "Which option should I pick?", now * 1000)
    card = ws_state.load("v")
    card["dispatches"] = [
        {"ts": now - 600, "agent": "claude", "step": "verified", "sig": f"verified@{pr_sha}", "sha": pr_sha, "mr_iid": 1, "role": "verify", "pending": False},
    ]
    card["forks"] = {
        f"verified@{pr_sha}": {"choice": orchestrate.FORK[-1], "done": True, "provider": "rule", "ping_key": "@stuck:v:ver", "ts": now + 10},
    }
    ws_state.save(card)
    rec_ver = {"key": "@stuck:v:ver", "ts": now + 10, "step": "verified", "sha": pr_sha}
    assert orchestrate.sig(r) == f"verified-push@{local_sha}:{pr_sha}"
    assert orchestrate.parked(r, {"v": ws_state.load("v")}, [rec_ver])
    assert greenlight._held_stuck_agent(r, ws_state.load("v"), [rec_ver])
    assert greenlight.stuck_moot("@stuck:v:ver", rec_ver, r, ws_state.load("v")) == ""
    act_parked = orchestrate.plan([r], {}, judge=False)[0]
    assert act_parked["do"] != "dispatch", act_parked

    # 2. _peer_left_keys honors a linked peer's "leave it" at verified-push@L:P even after open_question clears
    greenlight.remember_ask(r["id"], None, now * 1000)
    card = ws_state.load("v")
    push_key = f"verified-push@{local_sha}:{pr_sha}"
    card["forks"] = {
        push_key: {"choice": orchestrate.FORK[-1], "done": True, "provider": "user", "ping_key": "@stuck:v:pl", "ts": now + 10},
    }
    ws_state.save(card)
    assert orchestrate.sig(r) == f"verified@{pr_sha}"
    assert orchestrate._peer_left_keys(ws_state.load("v"), r, f"threads@{pr_sha}", True) == [push_key]

    # 3. Stuck-push fork saved at verified@P while dirty clears once reset to P (both legacy role=push AND new verified-push@)
    fullsend.set_member(str(branch), "v", "v", False)
    for dispatch_sig in (f"verified@{pr_sha}", push_key):
        _git(branch, "reset", "-q", "--hard", local_sha)
        (branch / "scripts" / "tool.py").write_text("x = 99\n")  # ahead + tracked edit -> sig() is verified@P
        card = ws_state.load("v")
        card["dispatches"] = [
            {"ts": now - 600, "agent": "agy", "step": "verified", "sig": dispatch_sig, "sha": pr_sha, "mr_iid": 1, "role": "push", "pending": False},
        ]
        card["forks"] = {}
        ws_state.save(card)
        with mock.patch.object(orchestrate, "decide_choice", return_value={"choice": orchestrate.FORK[-1], "confidence": 0.1, "provider": "haiku"}):
            act_dirty = orchestrate.plan([r], {}, judge=True)[0]
        assert act_dirty["do"] == "fork" and act_dirty["sig"] == f"verified@{pr_sha}", (dispatch_sig, act_dirty)
        saved = ws_state.load("v")["forks"][f"verified@{pr_sha}"]
        assert saved.get("push_fork") is True and not saved.get("for_verify"), (dispatch_sig, saved)
        saved["done"] = True
        saved["ping_key"] = "@stuck:v:dp"
        ws_state.save({**ws_state.load("v"), "forks": {f"verified@{pr_sha}": saved}})
        rec_dp = {"key": "@stuck:v:dp", "ts": now, "step": "verified", "sha": pr_sha}
        assert greenlight.stuck_moot("@stuck:v:dp", rec_dp, r, ws_state.load("v")) == ""
        # Drop the commit and tracked edit -> reset to pr_sha -> push fork clears and real verifier dispatches
        _git(branch, "reset", "-q", "--hard", pr_sha)
        assert greenlight.stuck_moot("@stuck:v:dp", rec_dp, r, ws_state.load("v"))
        assert not orchestrate.parked(r, {"v": ws_state.load("v")}, [rec_dp])
        act_after = orchestrate.plan([r], {}, judge=True)[0]
        assert act_after["do"] == "dispatch" and act_after["sig"] == f"verified@{pr_sha}", (dispatch_sig, act_after)


def test_rereview3_regressions_done_retry_bridge_and_verifier_push_fork_carryover(signed_in_agents, branch, gl_home, monkeypatch):
    """Cover Re-review #3 findings: fork_entry bridges only FORK[-1] verdicts, and push_fork never carries onto a real verifier failure."""
    import fullsend

    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    pr_sha = r["mr"]["sha"]
    ws_state.observe(r)
    now = int(time.time())

    # 1. Full send done "dispatch again" verdict at verified@P must NOT stall a verified-push@L:P turn
    fullsend.set_member(str(branch), "v", "v", True, wid=r["id"], branch="feat")
    _commit_ahead(branch, "a.py")
    local_sha = _git(branch, "rev-parse", "HEAD")
    greenlight.remember_ask(r["id"], "Which option should I pick?", now * 1000)
    card = ws_state.load("v")
    card["forks"] = {
        f"verified@{pr_sha}": {"choice": orchestrate.FORK[0], "done": True, "provider": "user", "ts": now - 60},
    }
    ws_state.save(card)
    assert orchestrate.sig(r) == f"verified-push@{local_sha}:{pr_sha}"
    assert orchestrate.fork_entry(r, ws_state.load("v")) == (None, None)
    act_push = orchestrate.plan([r], {}, judge=False)[0]
    assert act_push["do"] == "dispatch" and act_push["sig"] == f"verified-push@{local_sha}:{pr_sha}", act_push

    # 2. Retried diverged push launches a real verifier; when that verifier stalls, its fork must NOT inherit push_fork
    fullsend.set_member(str(branch), "v", "v", False)
    greenlight.remember_ask(r["id"], None, now * 1000)
    _git(branch, "reset", "-q", "--hard", f"{pr_sha}~1")
    _commit_ahead(branch, "div.py")
    assert orchestrate.local_ahead(r) is None
    card = ws_state.load("v")
    card["dispatches"] = [
        {"ts": now - 300, "agent": "claude", "step": "verified", "sig": f"verified@{pr_sha}", "sha": pr_sha, "mr_iid": 1, "role": "verify", "pending": False, "judged": True},
        {"ts": now - 900, "agent": "agy", "step": "verified", "sig": f"verified-push@{local_sha}:{pr_sha}", "sha": pr_sha, "mr_iid": 1, "role": "push", "pending": False},
    ]
    card["forks"] = {
        f"verified@{pr_sha}": {"choice": orchestrate.FORK[0], "done": True, "provider": "user", "push_fork": True, "ts": now - 400},
    }
    ws_state.save(card)
    act_esc = orchestrate.plan([r], {}, judge=True)[0]
    assert act_esc["do"] == "fork" and act_esc["verdict"]["choice"] == orchestrate.FORK[-1], act_esc
    assert not act_esc["verdict"].get("push_fork"), act_esc
    # Once the user leaves that verifier fork and resets to pr_sha, it stays parked (never dropped as a push fork)
    verdict = act_esc["verdict"] | {"done": True, "provider": "user", "ping_key": "@stuck:v:ver2"}
    assert orchestrate.set_fork("v", f"verified@{pr_sha}", verdict)
    _git(branch, "reset", "-q", "--hard", pr_sha)
    rec_v2 = {"key": "@stuck:v:ver2", "ts": now, "step": "verified", "sha": pr_sha}
    assert orchestrate.parked(r, {"v": ws_state.load("v")}, [rec_v2])
    assert not orchestrate.fork_superseded(r, ws_state.load("v")["forks"][f"verified@{pr_sha}"], [rec_v2], card=ws_state.load("v"), s=f"verified@{pr_sha}")
    assert greenlight.stuck_moot("@stuck:v:ver2", rec_v2, r, ws_state.load("v")) == ""


def _stuck_verify_card(now, pr_sha, key, fork_key, dispatches, **fork):
    """A saved card whose stuck question `key` was asked for the fork at `fork_key`."""
    card = ws_state.load("v")
    card["dispatches"] = [{"ts": now - 600 - i, "agent": "claude", "step": "verified", "sig": s, "sha": pr_sha, "mr_iid": 1,
                           "role": role, "pending": False} for i, (s, role) in enumerate(dispatches)]
    card["forks"] = {fork_key: {"choice": orchestrate.FORK[-1], "done": True, "provider": "rule", "why": "it didn't move it",
                                "ping_key": key, "ts": now - 60, **fork}}
    ws_state.save(card)


@pytest.mark.parametrize("answer", [None, 1, 0])
def test_a_clean_local_commit_keeps_an_ordinary_row_parked_on_its_failed_verifier(signed_in_agents, branch, gl_home, monkeypatch, answer):
    """Outside Full send, an unanswered or "leave it" verified@P question outlives a clean local commit that flips sig();
    only "dispatch again" releases it."""
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    pr_sha, now, key = r["mr"]["sha"], int(time.time()), "@stuck:v:ver"
    ws_state.observe(r)
    _stuck_verify_card(now, pr_sha, key, f"verified@{pr_sha}", [(f"verified@{pr_sha}", "verify")])
    greenlight.ping("v: stuck\nOptions: dispatch again | leave it", key=key, ws=[r["id"]], kind="agent-stuck", dedupe="open")
    rec = {"key": key, "ts": now - 60, "step": "verified", "sha": pr_sha} | (
        {} if answer is None else {"answered": now, "choice": answer, "answer_via": "app"})
    monkeypatch.setattr(ws_state, "decision_records", lambda *_a, **_k: [rec])
    _commit_ahead(branch)
    assert orchestrate.sig(r).startswith("verified-push@")

    greenlight.close_moot_stuck(key, rec, r)
    assert f"verified@{pr_sha}" in ws_state.load("v")["forks"] and key in greenlight.pinged()
    held = {**r, "next": dict(r["next"])}
    greenlight.asking_holds([held])
    act = orchestrate.plan([r], {}, judge=True)[0]
    if answer == 0:
        assert held["next"]["owner"] == "agent" and not orchestrate.parked(r, {}, [rec])
        assert act["do"] == "fork" and act["verdict"]["choice"] == orchestrate.FORK[0], act
        out, launched = _act_verified(r, act=act)
        assert launched and "Push 1 local commit" in out[0], out
        card = ws_state.load("v")
        assert list(card["forks"]) == [act["sig"]], card["forks"]  # the one retry is spent on this push
        card["dispatches"][0]["ts"] = now - 600
        # "leave it" on the push that then failed too holds, with the tree clean or edited
        card["forks"][act["sig"]] = {"choice": orchestrate.FORK[-1], "done": True, "provider": "user", "ts": now}
        ws_state.save(card)
        assert orchestrate.parked(r, {}, [rec])
        (branch / "scripts" / "tool.py").write_text("x = 99\n")
        assert orchestrate.sig(r) == f"verified@{pr_sha}" and orchestrate.parked(r, {}, [rec])
        # and neither another commit nor dropping them all launches on the old answer
        with mock.patch.object(orchestrate, "decide_choice", return_value={"choice": orchestrate.FORK[-1], "confidence": 0.1, "provider": "haiku"}):
            _git(branch, "commit", "-qam", "second")
            again = orchestrate.plan([r], {}, judge=True)[0]
            assert (again.get("verdict") or {}).get("provider") != "user", again
            _git(branch, "reset", "-q", "--hard", pr_sha)
            dropped = orchestrate.plan([r], {}, judge=True)[0]
        assert dropped["do"] == "fork" and dropped["verdict"]["provider"] == "haiku", dropped
        return
    assert held["next"]["owner"] == "me" and orchestrate.parked(r, {}, [rec])
    assert act["do"] == "fork" and act["verdict"]["choice"] == orchestrate.FORK[-1] and act["verdict"]["done"], act
    out, launched = _act_verified(r, act=act)
    assert not launched, out


def test_an_interrupted_push_retry_leaves_only_its_own_question(signed_in_agents, branch, gl_home, monkeypatch):
    """A retry whose launch was cut off is asked about again; the old "dispatch again" launches nothing more."""
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    pr_sha, now, key = r["mr"]["sha"], int(time.time()), "@stuck:v:ver"
    ws_state.observe(r)
    _stuck_verify_card(now, pr_sha, key, f"verified@{pr_sha}", [(f"verified@{pr_sha}", "verify")])
    rec = {"key": key, "ts": now - 60, "step": "verified", "sha": pr_sha, "answered": now, "choice": 0, "answer_via": "app"}
    monkeypatch.setattr(ws_state, "decision_records", lambda *_a, **_k: [rec])
    _commit_ahead(branch)
    act = orchestrate.plan([r], {}, judge=True)[0]
    with mock.patch.object(orchestrate, "dispatch", return_value=(None, "orca rpc timed out")):
        out, _ = _act_verified(r, act=act)
    assert "orca rpc timed out" in out[0], out
    card = ws_state.load("v")
    assert card["dispatches"][0]["pending"], card
    card["dispatches"][0]["ts"] = now - 600
    ws_state.save(card)
    asked = orchestrate.plan([r], {}, judge=True)[0]
    out, launched = _act_verified(r, act=asked)
    assert not launched and out[0].startswith("asked about"), (asked, out)
    forks = ws_state.load("v")["forks"]
    assert list(forks) == [act["sig"]] and forks[act["sig"]]["ping_key"] != key, forks
    (branch / "scripts" / "tool.py").write_text("x = 99\n")
    assert orchestrate.sig(r) == f"verified@{pr_sha}" and orchestrate.parked(r, {}, [rec])


@pytest.mark.parametrize("undone", [False, True])
def test_a_push_retry_that_never_launched_keeps_the_verifier_question(signed_in_agents, branch, gl_home, monkeypatch, undone):
    """Throttled or undone before launch, the question stays at verified@P: a replaced commit neither loses it nor launches twice."""
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    pr_sha, now, key = r["mr"]["sha"], int(time.time()), "@stuck:v:ver"
    ws_state.observe(r)
    _stuck_verify_card(now, pr_sha, key, f"verified@{pr_sha}", [(f"verified@{pr_sha}", "verify")])
    rec = {"key": key, "ts": now - 60, "step": "verified", "sha": pr_sha, "answered": now, "choice": 0, "answer_via": "app"}
    records = [rec]
    monkeypatch.setattr(ws_state, "decision_records", lambda *_a, **_k: records)
    _commit_ahead(branch, "one.py")
    first = _git(branch, "rev-parse", "HEAD")
    act = orchestrate.plan([r], {}, judge=True)[0]
    if undone:
        records[:] = [{**rec, "undone": now}]
    with mock.patch.object(orchestrate, "dispatch", return_value=(None, "rejected: quota throttle")), \
            mock.patch.object(orchestrate, "_launch_rejected", return_value=True):
        _act_verified(r, act=act)
    card = ws_state.load("v")
    assert list(card["forks"]) == [f"verified@{pr_sha}"] and len(card["dispatches"]) == 1, card
    assert orchestrate.parked(r, {}, records) is undone
    _commit_ahead(branch, "two.py")
    act = orchestrate.plan([r], {}, judge=True)[0]
    out, launched = _act_verified(r, act=act)
    if undone:
        assert not launched and orchestrate.parked(r, {}, records), out
        return
    assert launched and list(ws_state.load("v")["forks"]) == [act["sig"]], out
    _git(branch, "reset", "-q", "--hard", first)  # the first commit has no copy of the answer to launch on again
    again = orchestrate.plan([r], {}, judge=False)[0]
    assert (again.get("verdict") or {}).get("provider") != "user", again


def test_launching_a_push_spends_only_the_verdict_it_was_launched_on(branch, gl_home):
    """Matched by where it was read, so neither verdict needs a question key."""
    r = _row(branch)
    pr_sha, now = r["mr"]["sha"], int(time.time())
    ws_state.observe(r)
    _commit_ahead(branch)
    push_key, base = orchestrate.sig(r), f"verified@{pr_sha}"
    for bridged in (True, False):
        _stuck_verify_card(now, pr_sha, None, base, [(base, "verify")])
        card = ws_state.load("v")
        read = orchestrate._load_cached_fork(r, card, push_key, [])[0]
        assert read["bridged"]["key"] == base
        verdict = {"choice": orchestrate.FORK[0], "provider": "haiku", "ts": now} | ({"bridged": read["bridged"]} if bridged else {})
        assert orchestrate.record_dispatch(r, push_key, None, verdict, role="push")
        assert orchestrate.record_dispatch(r, push_key, "claude", verdict)
        card = ws_state.load("v")
        assert (base in card["forks"]) is not bridged and "bridged" not in card["forks"][push_key], card["forks"]
        assert "spends" not in card["dispatches"][0], card["dispatches"]


@pytest.mark.parametrize("owner", ["agent", "me"])
@pytest.mark.parametrize("dirty", [False, True])
@pytest.mark.parametrize("kind", ["publish", "verified"])
def test_an_interrupted_full_send_launch_that_committed_is_asked_about_once(signed_in_agents, branch, gl_home, monkeypatch, kind, dirty, owner):
    """A cut-off launch only asks, so the commit it left ahead of the PR is no drift: tick 1 asks, tick 2 waits on the answer."""
    import fullsend

    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    monkeypatch.setattr(ws_state, "decision_records", lambda *_a, **_k: [])
    r = _row(branch)
    r["next"]["owner"] = owner
    pr_sha, now = r["mr"]["sha"], int(time.time())
    ws_state.observe(r)
    fullsend.set_member(str(branch), "v", "v", True, wid=r["id"], branch="feat")
    _commit_ahead(branch)
    local = _git(branch, "rev-parse", "HEAD")
    if dirty:
        (branch / "scripts" / "tool.py").write_text("x = 99\n")
    assert orchestrate.local_ahead(r) and not orchestrate.open_question(r)
    pending_sig = f"publish@{local}:{pr_sha}:{pr_sha}" if kind == "publish" else f"verified@{pr_sha}"
    card = ws_state.load("v")
    card["dispatches"] = [{"ts": now - 600, "agent": "launch pending", "step": "verified", "sig": pending_sig, "sha": pr_sha, "mr_iid": 1,
                           "role": "push" if kind == "publish" else "verify", "pending": True, "assignment": ws_state.situation_token(card)}]
    ws_state.save(card)

    act = orchestrate.plan([r], {}, judge=True)[0]
    assert act.get("pending_sig") == pending_sig, act
    out, launched = _act_verified(r, act=act)
    assert not launched and out[0].startswith("asked about"), out
    card = ws_state.load("v")
    assert not card["dispatches"][0]["pending"] and card["dispatches"][0]["judged"], card["dispatches"]
    asked = [k for k in greenlight.pinged() if k.startswith("@stuck:v")]
    assert len(asked) == 1, asked

    for again in orchestrate.plan([r], {}, judge=True):
        assert not again.get("pending_sig"), again
        _, launched = _act_verified(r, act=again)
        assert not launched, again
    assert [k for k in greenlight.pinged() if k.startswith("@stuck:v")] == asked


@pytest.mark.parametrize("choice", [0, 1])
def test_a_full_send_rejudge_of_a_carried_over_question_is_one_verdict_and_one_launch(signed_in_agents, branch, gl_home, monkeypatch, choice):
    """The model's verdict on a pre-Full-send verified@P question stays at verified@P until a launch takes it: throttled, it is
    neither judged again for the next commit nor left behind for the first one."""
    import fullsend

    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    pr_sha, now, key = r["mr"]["sha"], int(time.time()), "@stuck:v:ver"
    base = f"verified@{pr_sha}"
    ws_state.observe(r)
    _stuck_verify_card(now, pr_sha, key, base, [(base, "verify")], provider="haiku", why="unsure")
    greenlight.ping("v: stuck\nOptions: dispatch again | leave it", key=key, ws=[r["id"]], kind="agent-stuck", dedupe="open")
    rec = {"key": key, "ts": now - 60, "step": "verified", "sha": pr_sha}
    monkeypatch.setattr(ws_state, "decision_records", lambda *_a, **_k: [rec])
    fullsend.set_member(str(branch), "v", "v", True, wid=r["id"], branch="feat")
    greenlight.remember_ask(r["id"], "Which schema should I keep?", now * 1000)
    _commit_ahead(branch, "one.py")
    first = _git(branch, "rev-parse", "HEAD")
    judged = mock.Mock(return_value={"choice": orchestrate.FORK[choice], "confidence": 0.99, "provider": "haiku"})
    monkeypatch.setattr(orchestrate, "decide_choice", judged)

    act = orchestrate.plan([r], {}, judge=True)[0]
    assert act["do"] == "fork" and act["sig"].startswith("verified-push@") and act["verdict"]["choice"] == orchestrate.FORK[choice], act
    with mock.patch.object(orchestrate, "dispatch", return_value=(None, "rejected: quota throttle")), \
            mock.patch.object(orchestrate, "_launch_rejected", return_value=True):
        _, launched = _act_verified(r, act=act)
    forks = ws_state.load("v")["forks"]
    assert not launched and list(forks) == [base] and "bridged" not in forks[base], forks
    assert forks[base]["choice"] == orchestrate.FORK[choice] and not forks[base].get("done"), forks
    greenlight.close_moot_stuck(key, rec, r)
    assert key in greenlight.pinged()  # nothing took the verdict yet, so your answer still counts

    _commit_ahead(branch, "two.py")
    act = orchestrate.plan([r], {}, judge=True)[0]
    assert act["do"] == "fork" and act["verdict"]["choice"] == orchestrate.FORK[choice] and judged.call_count == 1, act
    out, launched = _act_verified(r, act=act)
    forks = ws_state.load("v")["forks"]
    assert launched and list(forks) == [act["sig"]] and forks[act["sig"]]["done"], (out, forks)
    assert "bridged" not in forks[act["sig"]], forks

    _git(branch, "reset", "-q", "--hard", first)
    again = orchestrate.plan([r], {}, judge=False)[0]
    assert not again.get("verdict"), again  # no copy of the spent verdict to launch the first commit on


@pytest.mark.parametrize("answer, rejudged", [(None, True), (None, False), (0, False), (1, True)])
def test_a_stuck_push_verdict_has_one_home_on_an_edited_tree(signed_in_agents, branch, gl_home, monkeypatch, answer, rejudged):
    """The other way round: a tracked edit flips sig() to verified@P, and the push's verdict stays under its own key. One no launch
    took yet, first or re-judged, isn't judged again, "leave it" holds once the edit is undone, and no copy launches a second time."""
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    pr_sha, now, key = r["mr"]["sha"], int(time.time()), "@stuck:v:push"
    ws_state.observe(r)
    _commit_ahead(branch)
    first, push_key = _git(branch, "rev-parse", "HEAD"), orchestrate.sig(r)
    unspent = {} if answer == 0 else {"choice": orchestrate.FORK[0], "rejudged": rejudged, "done": False}
    _stuck_verify_card(now, pr_sha, key, push_key, [(push_key, "push")], provider="haiku", **{"done": True, **unspent})
    rec = {"key": key, "ts": now - 60, "step": "verified", "sha": pr_sha} | (
        {} if answer is None else {"answered": now, "choice": answer, "answer_via": "app"})
    monkeypatch.setattr(ws_state, "decision_records", lambda *_a, **_k: [rec])
    judged = mock.Mock(return_value={"choice": orchestrate.FORK[-1], "confidence": 0.1, "provider": "haiku"})
    monkeypatch.setattr(orchestrate, "decide_choice", judged)

    (branch / "scripts" / "tool.py").write_text("x = 99\n")
    assert orchestrate.sig(r) == f"verified@{pr_sha}"
    act = orchestrate.plan([r], {}, judge=True)[0]
    assert act["verdict"]["push_fork"] and not judged.called, act
    _, launched = _act_verified(r, act=act)
    forks = ws_state.load("v")["forks"]
    assert not launched and list(forks) == [push_key] and "bridged" not in forks[push_key], forks
    if answer == 1:
        _git(branch, "checkout", "-q", "--", "scripts/tool.py")
        assert orchestrate.sig(r) == push_key and orchestrate.parked(r, {}, [rec])
        assert orchestrate._peer_left_keys(ws_state.load("v"), r, f"threads@{pr_sha}", True) == [push_key]
        return
    assert act["verdict"]["choice"] == orchestrate.FORK[0], act

    _git(branch, "commit", "-qam", "second")  # another commit is a push of its own, not a launch on that verdict
    act = orchestrate.plan([r], {}, judge=True)[0]
    assert act["do"] == "dispatch" and not act.get("verdict"), act
    _git(branch, "reset", "-q", "--hard", first)
    act = orchestrate.plan([r], {}, judge=True)[0]
    out, launched = _act_verified(r, act=act)
    assert launched and act["verdict"]["choice"] == orchestrate.FORK[0], out
    card = ws_state.load("v")
    assert list(card["forks"]) == [push_key] and card["forks"][push_key]["done"], card["forks"]
    card["dispatches"][0]["ts"] = now - 600
    ws_state.save(card)
    (branch / "scripts" / "tool.py").write_text("x = 99\n")
    assert orchestrate.fork_entry(r, card) == (None, None)  # spent: it answers nothing more


@pytest.mark.parametrize("legacy, verified_before", [(False, False), (True, False), (False, True)])
def test_retrying_a_stuck_push_on_a_dirty_tree_leaves_no_verifier_fork_behind(signed_in_agents, branch, gl_home, monkeypatch, legacy, verified_before):
    """The "dispatch again" for a stuck push is saved as a push fork where it was asked, so dropping the commit clears it."""
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    r = _row(branch)
    pr_sha, now, key = r["mr"]["sha"], int(time.time()), "@stuck:v:push"
    ws_state.observe(r)
    _commit_ahead(branch)
    push_key = orchestrate.sig(r)
    fork_key = f"verified@{pr_sha}" if legacy else push_key
    _stuck_verify_card(now, pr_sha, key, fork_key,
                       [(fork_key, "push"), *([(f"verified@{pr_sha}", "verify")] if verified_before else [])])
    rec = {"key": key, "ts": now - 60, "step": "verified", "sha": pr_sha, "answered": now, "choice": 0, "answer_via": "app"}
    records = [rec]
    monkeypatch.setattr(ws_state, "decision_records", lambda *_a, **_k: records)
    (branch / "scripts" / "tool.py").write_text("x = 99\n")
    assert orchestrate.sig(r) == f"verified@{pr_sha}"
    act = orchestrate.plan([r], {}, judge=True)[0]
    assert act["do"] == "fork" and act["verdict"]["choice"] == orchestrate.FORK[0], act
    out, launched = _act_verified(r, act=act)
    assert not launched and "until the tree is clean" in out[0], out
    forks = ws_state.load("v")["forks"]
    assert list(forks) == [fork_key], forks  # one home: no second copy to launch on
    saved = forks[fork_key]
    assert saved.get("push_fork") is True and not saved.get("for_verify") and "bridged" not in saved, saved

    _git(branch, "reset", "-q", "--hard", pr_sha)
    records[:] = [{**rec, "undone": now}]  # even with the retry withdrawn, nothing about the push holds the verifier
    assert not orchestrate.parked(r, {}, records)
    with mock.patch.object(orchestrate, "decide_choice", return_value={"choice": orchestrate.FORK[-1], "confidence": 0.1, "provider": "haiku"}):
        after = orchestrate.plan([r], {}, judge=True)[0]
    if verified_before:  # that verifier's own failure is judged afresh, not answered by the push's verdict
        assert after["do"] == "fork" and after["verdict"]["provider"] == "haiku", after
        assert not after["verdict"].get("push_fork"), after
    else:
        assert after["do"] == "dispatch" and after["sig"] == f"verified@{pr_sha}", after
        assert f"verified@{pr_sha}" not in ws_state.load("v")["forks"]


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
