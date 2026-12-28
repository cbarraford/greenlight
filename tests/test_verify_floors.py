"""The verify grade's floors, so a verifier can record its own verdict: a pass needs every required score, every
required gate run and green, and no defect not marked minor; there is no ungraded pass. Through the real
verify_grade.evaluate_grade and `greenlight.py verify` paths."""
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

import greenlight
import tryout
import verify_grade as vg

ROOT = Path(__file__).resolve().parents[1]
DIMS = ("goal_fit", "surface_realism", "ergonomics", "proof_completeness")
SCORES = {d: 4.5 for d in DIMS}
PY_GATES = [{"name": "lint", "ok": True}, {"name": "test-py", "ok": True}]


def grade(**kw):
    return vg.evaluate_grade(**{"scores": SCORES, "gates": PY_GATES, "tier": "python", **kw})


def test_a_full_grade_passes_and_names_its_required_gates():
    g = grade()
    assert g["verdict"] == "pass" and g["required_gates"] == ["lint", "test-py"] and g["missing_gates"] == []


def test_scores_without_the_tiers_gates_are_uncertain():
    assert grade(gates=None)["verdict"] == "uncertain"  # every score, nothing run
    g = grade(gates=[{"name": "lint", "ok": True}])  # python needs test-py too
    assert g["verdict"] == "uncertain" and g["missing_gates"] == ["test-py"] and "test-py" in g["reason"]
    full = grade(tier="full", scores={**SCORES, "ux_craft": 4.5})
    assert full["verdict"] == "uncertain" and {"test-ui", "typecheck", "test-webkit"} <= set(full["missing_gates"])
    # an unrelated gate doesn't stand in for a required one
    assert grade(gates=[*PY_GATES[:1], {"name": "bughunt-fuzz", "ok": True}])["verdict"] == "uncertain"


def test_no_tier_and_no_declared_gates_is_uncertain():
    g = grade(tier="")
    assert g["verdict"] == "uncertain" and "no tier" in g["reason"]
    assert grade(tier="bogus")["verdict"] == "uncertain"


def test_a_producer_declares_its_own_required_gates():
    web = [{"name": n, "ok": True} for n in ("dev_server_health", "screenshots", "console_errors", "page_errors", "network_failures")]
    ux = {**SCORES, "ux_craft": 4.5}
    names = [g["name"] for g in web]
    assert grade(tier="web", scores=ux, gates=web, required_gates=names)["verdict"] == "pass"  # web_env's checks, not make targets
    g = grade(tier="web", scores=ux, gates=web[:1], required_gates=names)
    assert g["verdict"] == "uncertain" and g["missing_gates"] == names[1:]
    assert grade(tier="web", scores=ux, gates=web)["verdict"] == "uncertain"  # undeclared: the tier's own (lint, test-js, ...)


def test_gates_without_scores_are_not_a_pass():
    g = grade(scores=None)
    assert g["verdict"] == "uncertain" and g["missing_dims"] == list(DIMS) and "incomplete rubric" in g["reason"]
    assert grade(scores=None, tier="docs", gates=[{"name": "lint", "ok": True}])["verdict"] == "uncertain"
    assert grade(scores=None, requested_verdict="pass")["verdict"] == "uncertain"


def test_any_defect_not_marked_minor_fails():
    for d in ("major: Save loses the draft", "blocker: crash on open", "Save loses the draft"):
        g = grade(defects=[d])
        assert g["verdict"] == "fail" and g["blocking_defects"] == 1 and "defect" in g["reason"], d
    assert grade(defects=["major: x"], requested_verdict="pass")["verdict"] == "fail"
    for d in ("minor: label is 1px off", "Minor - spacing", "nit: wording", "(minor) copy"):
        assert grade(defects=[d])["verdict"] == "pass", d
    assert grade(defects=["minor: a", "major: b"])["blocking_defects"] == 1


def test_no_ungraded_pass_but_fail_and_uncertain_may_be_ungraded():
    assert vg.evaluate_grade(requested_verdict="pass")["verdict"] == "uncertain"
    assert vg.evaluate_grade(requested_verdict="pass", unproven=["x"])["verdict"] == "uncertain"
    assert vg.evaluate_grade(requested_verdict="fail")["verdict"] == "fail"
    assert vg.evaluate_grade(requested_verdict="uncertain")["verdict"] == "uncertain"
    assert grade(requested_verdict="uncertain")["verdict"] == "uncertain"  # a verifier may hold back a pass


def test_the_docs_fasttrack_is_for_code_callers_only(gl_home):
    lint = [{"name": "lint", "ok": True}]
    assert vg.evaluate_grade(gates=lint, tier="docs", docs_fasttrack=True)["verdict"] == "pass"
    assert vg.evaluate_grade(gates=lint, tier="python", docs_fasttrack=True)["verdict"] == "uncertain"  # docs tier only
    rec = greenlight.verify_record("acme/docs", 1, "auto", sha="abcdef1", gates=lint, tier="docs", provider="docs-fasttrack",
                                   docs_fasttrack=True, trigger_microtick=False)
    assert rec["verdict"] == "pass"
    gf = gl_home / "grade.json"  # the CLI never sets it: a grade file claiming the fast-track is graded like any other
    gf.write_text(json.dumps({"tier": "docs", "provider": "docs-fasttrack", "gates": lint, "docs_fasttrack": True}))
    greenlight.verify_cli(["acme/docs", "2", "auto", "--sha", "abcdef1", "--grade-file", str(gf)])
    assert greenlight.verifications()["acme/docs#2"]["verdict"] == "uncertain"


def test_a_tests_only_diff_with_a_gate_the_repo_lacks_gets_a_verifier(gl_home, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("repo")

    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-qb", "main")
    (tmp_path / "tests").mkdir()
    (tmp_path / "Makefile").write_text("lint test-js test-webkit:\n\t@true\n")
    git("add", ".")
    git("commit", "-qm", "base")
    git("checkout", "-qb", "feat")
    for name in ("test_a.py", "test_b.cjs"):
        (tmp_path / "tests" / name).write_text("")
    assert tryout.make_plan(tmp_path, "main")["tests_only"] is True
    plan = tryout.make_plan(tmp_path, "main", runnable=True)
    assert "test-py" not in plan["required_gates"] and plan["tests_only"] is False
    (tmp_path / "Makefile").write_text("lint test-py:\n\t@true\n")
    (tmp_path / "tests/test_b.cjs").unlink()  # its test-webkit gate only counts on a Mac
    git("commit", "-qam", "gates")
    git("branch", "-qf", "main")
    for i in range(61):  # more than the bundle lists
        (tmp_path / "tests" / f"test_n{i}.py").write_text("")
    git("add", ".")
    git("commit", "-qm", "tests")
    out = tryout.run_tryout(cwd=tmp_path, host="local", base="main", use_cache=False, record_target="acme/w#9",
                            gates_override=["lint", "test-py"], out_dir=str(gl_home / "out"))
    assert (out["recorded"]["verdict"], out["grade_report"]["docs_fasttrack"]) == ("pass", "tests"), out["recorded"]


def test_a_diff_that_deletes_or_moves_a_test_gets_a_verifier(tmp_path):
    wt, git, commit = _repo(tmp_path)
    commit("tests/test_a.py", "a suite")
    git("update-ref", "refs/remotes/origin/main", "HEAD")

    def tests_only():
        return tryout.make_plan(wt, "origin/main")["tests_only"]

    commit("tests/test_b.py", "another suite")
    commit("tests/test_c.py", "and a third")
    git("rm", "-q", "tests/test_c.py")
    git("commit", "-qm", "changed our mind")  # added and removed on the branch: nothing is lost
    assert tests_only() is True
    git("rm", "-q", "tests/test_a.py")
    assert tests_only() is False  # not committed yet
    git("commit", "-qm", "one suite gone")
    assert tests_only() is False
    git("reset", "-q", "--hard", "HEAD~1")
    assert tests_only() is True
    for new in ("tests/test_moved.py", "tests/test_A.py"):  # a Mac's disk still finds test_a.py after the second
        git("mv", "tests/test_a.py", new)
        git("commit", "-qm", "moved")
        assert tests_only() is False, new
        git("reset", "-q", "--hard", "HEAD~1")
    (wt / "tests/test_a.py").unlink()
    (wt / "tests/test_a.py").symlink_to("test_b.py")
    assert tests_only() is False
    git("reset", "-q", "--hard")
    git("rm", "-q", "--cached", "tests/test_a.py")
    git("commit", "-qm", "gone, but still on disk")
    assert (wt / "tests/test_a.py").is_file() and tests_only() is False
    git("add", "tests/test_a.py")  # put back, but not committed
    assert tests_only() is False
    git("reset", "-q", "--hard", "HEAD~1")
    assert tests_only() is True
    assert vg.deletes_files(wt, "refs/remotes/origin/no-such-branch") is True  # unavailable ref fails closed
    assert vg.deletes_files(tmp_path / "missing-dir", "origin/main") is True  # unreadable checkout fails closed
    real_run = vg.subprocess.run

    def timeout_on_delete_check(argv, *a, **kw):
        if "--diff-filter=DT" in argv:
            raise subprocess.TimeoutExpired(argv, 30)
        return real_run(argv, *a, **kw)

    with mock.patch.object(vg.subprocess, "run", side_effect=timeout_on_delete_check):
        assert tests_only() is False  # git timeout fails closed instead of crashing make_plan
    with mock.patch.object(vg.subprocess, "run", side_effect=OSError("no git")):
        assert vg.deletes_files(wt, "origin/main") is True


def test_a_tests_only_diff_needs_its_own_tiers_gates_and_no_scores(gl_home):
    for files, want in ((["tests/test_a.py"], True), (["tests/conftest.py", "tests/test_a.cjs", "app/Tests/A.swift", "README.md"], True),
                        (["README.md"], False), ([], False), (["tests/test_a.py", "scripts/a.py"], False),
                        (["tests/test_uitest_l1.py"], False), (["tests/test_uitest.py"], False), (["tests/test_uitest_unit.py"], True),
                        (["app/Tests/Fixtures/A.swift"], False), (["tests/js_harness.cjs"], False), (["tests/perf_baseline.json"], False),
                        (["tests/test_a.py", ".github/workflows/tests.yml"], False), (["tests/../scripts/test_a.py"], False)):
        assert vg.is_tests_only_diff(files) is vg.classify_diff(files)["tests_only"] is want, files

    def bundle(**kw):
        info = vg.classify_diff(["tests/test_a.py"])
        gates = [{"name": g, "ok": True} for g in info["required_gates"]]
        return {**info, "diff_files": ["tests/test_a.py"], "gates": gates, **kw}

    got = vg.grade_bundle(bundle())
    assert (got["verdict"], got["provider"], got["docs_fasttrack"]) == ("pass", "tests-fasttrack", "tests")
    many = [f"tests/test_{i}.py" for i in range(60)]
    for worse in ({"gates": bundle()["gates"][:-1]}, {"unproven": ["x"]}, {"defects": ["major: x"]}, {"scenarios": [{"name": "s", "ok": True}]},
                  {"tests_only": False}, {"tests_only": None}, {"tests_only": None, "diff_files": many, "file_count": 61}):
        assert vg.grade_bundle(bundle(**worse), decide_mod=mock.Mock(batch=lambda *a, **k: []))["verdict"] != "pass", worse
    gf = gl_home / "grade.json"  # nor can a grade file claim it
    gf.write_text(json.dumps({"tier": "python", "gates": bundle()["gates"], "docs_fasttrack": "tests", "tests_only": True}))
    greenlight.verify_cli(["acme/docs", "3", "auto", "--sha", "abcdef1", "--grade-file", str(gf)])
    assert greenlight.verifications()["acme/docs#3"]["verdict"] == "uncertain"


def test_verify_record_grades_a_pass(gl_home):
    assert greenlight.verify_record("acme/r", 1, "pass", sha="abcdef1", trigger_microtick=False)["verdict"] == "uncertain"
    rec = greenlight.verify_record("acme/r", 2, "pass", sha="abcdef1", scores=SCORES, tier="python", trigger_microtick=False)
    assert rec["verdict"] == "uncertain" and rec["grade"]["missing_gates"] == ["lint", "test-py"]
    rec = greenlight.verify_record("acme/r", 3, "pass", sha="abcdef1", scores=SCORES, gates=PY_GATES, tier="python",
                                   defects=["major: cancel keeps state"], trigger_microtick=False)
    assert rec["verdict"] == "fail"
    rec = greenlight.verify_record("acme/r", 4, "uncertain", sha="abcdef1", summary="needs a prod key", trigger_microtick=False)
    assert rec["verdict"] == "uncertain" and "grade" not in rec  # an ungraded uncertain stays as given


def _cli(home, *args):
    env = {**os.environ, "GREENLIGHT_HOME": str(home), "GREENLIGHT_NO_MICROTICK": "1"}
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "greenlight.py"), "verify", *args],
                          capture_output=True, text=True, env=env, timeout=60)


def test_greenlight_py_verify_refuses_a_bare_pass_and_records_a_graded_one(gl_home):
    p = _cli(gl_home, "acme/cli", "5", "pass", "--sha", "abcdef1", "--summary", "looks good")
    assert p.returncode == 2 and "a pass is graded" in p.stderr
    p = _cli(gl_home, "acme/cli", "5", "pass", "--sha", "abcdef1", *(f"--score={d}=5" for d in DIMS))
    assert p.returncode == 2  # scores but no grade file: still refused
    assert not (gl_home / "verify.json").exists()

    p = _cli(gl_home, "acme/cli", "5", "auto", "--sha", "abcdef1", *(f"--score={d}=5" for d in DIMS))
    assert p.returncode == 0 and json.loads(p.stdout)["verdict"] == "uncertain"  # scores, nothing run

    gf = gl_home / "bundle.json"
    gf.write_text(json.dumps({"tier": "python", "gates": PY_GATES, "required_gates": ["lint", "test-py"]}))
    p = _cli(gl_home, "acme/cli", "5", "auto", "--sha", "abcdef1", "--grade-file", str(gf), *(f"--score={d}=5" for d in DIMS))
    assert p.returncode == 0 and json.loads(p.stdout)["verdict"] == "pass"
    p = _cli(gl_home, "acme/cli", "5", "auto", "--sha", "abcdef1", "--grade-file", str(gf), "--defect", "Save loses the draft",
             *(f"--score={d}=5" for d in DIMS))
    assert json.loads(p.stdout)["verdict"] == "fail"
    gf.write_text(json.dumps({"tier": "python", "gates": PY_GATES, "required_gates": ["lint", "test-py", "test-js"]}))
    p = _cli(gl_home, "acme/cli", "5", "auto", "--sha", "abcdef1", "--grade-file", str(gf), *(f"--score={d}=5" for d in DIMS))
    out = json.loads(p.stdout)
    assert out["verdict"] == "uncertain" and out["grade"]["missing_gates"] == ["test-js"]


def test_receipts_recorded_before_the_floors_still_load(gl_home):
    old = {"acme/old#1": {"sha": "abcdef1", "verdict": "pass", "round": 0, "ts": 1, "summary": "ok", "evidence": "",
                          "defects": [], "unproven": []},
           "acme/old#2": {"sha": "abcdef2", "verdict": "pass", "round": 0, "ts": 1, "summary": "graded", "evidence": "",
                          "defects": [], "unproven": [], "grade": {"average": 4.4, "reason": "all hard gates green",
                                                                   "computed_verdict": "pass", "missing_dims": []}}}
    (gl_home / "verify.json").write_text(json.dumps(old))
    assert greenlight.verify_status("acme/old", 1, "abcdef1")["phase"] == "pass"  # never regraded on read
    assert greenlight.verify_status("acme/old", 2, "abcdef2")["phase"] == "pass"
    assert greenlight._check_verify("acme/old", {"iid": 2, "sha": "abcdef2"}) is None
    greenlight.verify_record("acme/new", 1, "fail", sha="abcdef3", summary="x", trigger_microtick=False)
    assert set(greenlight.verifications()) == {"acme/old#1", "acme/old#2", "acme/new#1"}  # recording keeps them


def test_web_env_and_tryout_bundles_declare_their_required_gates():
    import web_env
    ev = web_env.build_evidence({"routes": ["/"], "ports": {}}, "http://x", {"ok": True, "secs": 0.1},
                                {"ok": True, "shots": [], "console_errors": [], "page_errors": [], "failed_requests": []})
    assert ev["required_gates"] == list(web_env.WEB_GATES) and {g["name"] for g in ev["gates"]} == set(web_env.WEB_GATES)


@pytest.mark.parametrize("tier,gates", [("docs", ["lint"]), ("python", ["lint", "test-py"]),
                                        ("swift", ["lint", "test-js", "test-webkit", "typecheck", "test-swift", "test-ui"]),
                                        ("ios", ["lint", "test-ios"]),
                                        ("macos", ["lint", "macos-test", "macos-snap"]), ("", [])])
def test_tier_gates_match_the_diff_classifier(tier, gates):
    assert vg.tier_gates(tier) == gates
    if tier:  # a one-file diff at that tier asks for at least these
        f = {"docs": "README.md", "python": "scripts/x.py", "swift": "app/Sources/X.swift", "ios": "ios/Greenlight/X.swift",
             "macos": "Pkg/X.swift"}[tier]
        assert set(gates) <= set(vg.classify_diff([f])["required_gates"])


def test_a_declared_list_never_drops_the_tiers_make_targets():
    g = grade(gates=PY_GATES[:1], required_gates=["lint"])  # python, test-py never ran: the file can't wave it off
    assert g["verdict"] == "uncertain" and g["missing_gates"] == ["test-py"]
    g = grade(gates=[*PY_GATES, {"name": "custom", "ok": True}], required_gates=["custom"])
    assert g["verdict"] == "pass" and g["required_gates"] == ["lint", "test-py", "custom"]


def test_tryout_record_keeps_a_docs_fasttrack_pass(gl_home):
    import tryout
    bundle = {"ok": True, "tier": "docs", "runner": "local", "gates": [{"name": "lint", "ok": True}], "required_gates": ["lint"],
              "diff_files": ["README.md"], "defects": [], "unproven": []}
    rep = vg.grade_bundle(bundle)
    assert rep["verdict"] == "pass" and rep["docs_fasttrack"] is True
    rec = tryout._record_tryout_result("acme/docs#3", "abcdef1", "docs", "local", bundle, rep)
    assert rec["verdict"] == "pass"
    code = {**bundle, "diff_files": ["scripts/x.py"], "tier": "python"}  # not pure docs: no fast-track, and no scores
    rep = vg.grade_bundle(code, decide_mod=type("D", (), {"batch": staticmethod(lambda *a: {})})())
    assert rep["docs_fasttrack"] is False
    assert tryout._record_tryout_result("acme/docs#4", "abcdef1", "python", "local", code, rep)["verdict"] == "uncertain"


def test_minor_tags_and_a_minor_defect_with_a_waived_gap(gl_home, monkeypatch):
    for d in ("nitpick: rename x", "low: spacing", "Cosmetic: 1px", "trivial - typo"):
        assert grade(defects=[d])["verdict"] == "pass", d
    monkeypatch.setitem(greenlight.CONFIG, "verify", {"waivers": ["no macos vm"]})
    kw = {"scores": SCORES, "gates": PY_GATES, "tier": "python", "unproven": ["no macOS VM"], "trigger_microtick": False}
    assert greenlight.verify_record("acme/w", 1, "auto", sha="abcdef1", defects=["minor: copy"], **kw)["verdict"] == "pass"
    assert greenlight.verify_record("acme/w", 2, "auto", sha="abcdef1", defects=["major: crash"], **kw)["verdict"] == "fail"


def test_a_tier_flag_that_conflicts_with_the_grade_file_is_refused(gl_home):
    gf = gl_home / "g.json"
    scores = [f"--score={d}=5" for d in DIMS]
    for file_tier, flag in (("python", "docs"), ("docs", "full")):  # neither side may shrink the other's gates
        gf.write_text(json.dumps({"tier": file_tier, "gates": [{"name": "lint", "ok": True}]}))
        with pytest.raises(SystemExit) as e:
            greenlight.verify_cli(["acme/t", "1", "auto", "--sha", "abcdef1", "--tier", flag, "--grade-file", str(gf), *scores])
        assert e.value.code == 2
    assert "acme/t#1" not in greenlight.verifications()
    gf.write_text(json.dumps({"tier": "python", "gates": PY_GATES[:1]}))  # the same tier is fine, and still needs test-py
    greenlight.verify_cli(["acme/t", "1", "auto", "--sha", "abcdef1", "--tier", "python", "--grade-file", str(gf), *scores])
    assert greenlight.verifications()["acme/t#1"]["grade"]["missing_gates"] == ["test-py"]


def test_only_web_envs_exact_checks_on_a_web_tier_replace_its_gates():
    custom = [{"name": "custom", "ok": True}]
    g = grade(gates=custom, required_gates=["custom"])  # a made-up check never stands in for lint and test-py
    assert g["verdict"] == "uncertain" and g["required_gates"] == ["lint", "test-py", "custom"]
    full = grade(tier="full", scores={**SCORES, "ux_craft": 5}, gates=custom, required_gates=["custom"])
    assert full["verdict"] == "uncertain" and "test-ui" in full["missing_gates"]
    web = list(vg.WEB_ENV_GATES)
    ux = {**SCORES, "ux_craft": 5}
    web_ok = [{"name": n, "ok": True} for n in web]
    assert grade(tier="web", scores=ux, gates=web_ok, required_gates=web)["verdict"] == "pass"
    assert grade(tier="web", scores=ux, gates=web_ok[:2], required_gates=web[:2])["missing_gates"] == \
        ["lint", "test-js", "test-webkit"]  # a subset isn't web_env's set
    swift = grade(tier="swift", scores=ux, gates=web_ok, required_gates=web)  # web evidence never covers a Swift change
    assert swift["verdict"] == "uncertain" and {"typecheck", "test-swift", "test-ui"} <= set(swift["missing_gates"])
    assert grade(tier="", gates=custom, required_gates=["custom"])["verdict"] == "uncertain"  # no tier, made-up list
    assert grade(gates=[{"name": "audit_contracts", "ok": True}], required_gates=["audit_contracts"])["verdict"] == "uncertain"
    bh = grade(gates=[{"name": "audit_contracts", "ok": True}], required_gates=["audit_contracts"], gate_floor=False)
    assert bh["verdict"] == "pass" and bh["required_gates"] == ["audit_contracts"]  # bughunt's in-process review only


def test_a_minor_tag_needs_its_delimiter():
    for d in ("minor version parser crashes on 1.0", "minor/major: Save loses the draft", "nitty-gritty parse fails", "lowered limit drops rows"):
        assert grade(defects=[d])["verdict"] == "fail", d


def test_orchestrate_docs_fasttrack_leaves_no_receipt_when_a_required_gate_is_missing(gl_home):
    import orchestrate
    r = {"project": "acme/d", "mr": {"iid": 5, "sha": "abcdef1"}, "path": ""}
    bundle = {"ok": True, "gates": [{"name": "custom", "ok": True}], "required_gates": ["lint"], "defects": [], "unproven": []}
    assert orchestrate._try_docs_fasttrack(r, "ws", "k", "#5", bundle) is None
    assert "acme/d#5" not in greenlight.verifications()  # a fresh verifier's turn, not an uncertain round


def _repo(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()

    def git(*a):
        return subprocess.run(["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(rel, msg):
        (wt / rel).parent.mkdir(parents=True, exist_ok=True)
        (wt / rel).write_text("x\n")
        git("add", "-A")
        git("commit", "-qm", msg)
        return git("rev-parse", "HEAD")
    git("init", "-q")
    commit("README.md", "base")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    return wt, git, commit


def _record(wt, sha, gf_body, gl_home, iid="1"):
    gf = gl_home / "g.json"
    gf.write_text(json.dumps(gf_body))
    greenlight.verify_cli(["acme/d", iid, "auto", "--sha", sha, "--workspace", str(wt), "--grade-file", str(gf),
                           *(f"--score={d}=5" for d in (*DIMS, "ux_craft"))])
    return greenlight.verifications()[f"acme/d#{iid}"]


def test_the_commits_own_diff_sets_the_tier_and_its_gates(gl_home, tmp_path):
    wt, _git, commit = _repo(tmp_path)
    sha = commit("scripts/x.py", "python change")  # the file claims docs: lint alone would pass a docs diff
    r = _record(wt, sha, {"tier": "docs", "gates": [{"name": "lint", "ok": True}]}, gl_home)
    assert r["tier"] == "python" and r["verdict"] == "uncertain" and r["grade"]["missing_gates"] == ["test-py"]
    sha = commit("app/dashboard.html", "and a page")  # mixed: the web tier, plus the python diff's test-py
    web = [{"name": n, "ok": True} for n in ("lint", "test-js", "test-webkit")]
    r = _record(wt, sha, {"tier": "web", "gates": web}, gl_home, iid="2")
    assert r["tier"] == "web" and r["verdict"] == "uncertain" and r["grade"]["missing_gates"] == ["test-py"]
    r = _record(wt, sha, {"tier": "web", "gates": [*web, {"name": "test-py", "ok": True}]}, gl_home, iid="3")
    assert r["verdict"] == "pass"
    sha = commit("scripts/y.py", "python only on top")
    r = _record(wt, sha, {"tier": "full", "gates": web}, gl_home, iid="4")  # a deliberate full try-out: the diff never lowers it
    assert r["tier"] == "full" and "test-ui" in r["grade"]["missing_gates"]


def test_stricter_tier_and_a_verifier_in_its_own_checkout(gl_home, tmp_path, monkeypatch):
    assert vg.stricter_tier("python", "docs") == "python" and vg.stricter_tier("web", "python") == "web"
    assert vg.stricter_tier("full", "swift", "web") == "full" and vg.stricter_tier("", None) == ""
    assert vg.stricter_tier("web", "ios") == vg.stricter_tier("ios", "web") == "ios"
    assert vg.stricter_tier("web", "macos") == vg.stricter_tier("macos", "web") == "macos"  # never argument order
    wt, _git, commit = _repo(tmp_path)
    sha = commit("scripts/x.py", "python change")
    monkeypatch.chdir(wt)  # no --workspace and no last.json row: the checkout it runs in
    assert greenlight._diff_plan("acme/z", "9", sha)["tier"] == "python"
    real_run = subprocess.run

    def slow_diff(argv, *a, **k):
        if "diff" in argv:
            raise subprocess.TimeoutExpired("git", 30)
        return real_run(argv, *a, **k)
    monkeypatch.setattr(greenlight.subprocess, "run", slow_diff)
    assert greenlight._diff_plan("acme/z", "9", sha) == {}  # a slow or missing git never crashes the record


def test_the_diff_is_taken_against_the_mrs_own_target(gl_home, tmp_path):
    wt, git, commit = _repo(tmp_path)
    commit("app/Sources/X.swift", "release-only Swift")
    git("update-ref", "refs/remotes/origin/release", "HEAD")
    sha = commit("scripts/x.py", "python fix for release")
    (gl_home / "last.json").write_text(json.dumps({"rows": [{"project": "acme/d", "path": str(wt),
                                                             "mr": {"iid": 1, "target_branch": "release"}}]}))
    assert greenlight._diff_plan("acme/d", "1", sha)["tier"] == "python"  # not main's Swift: the PR only touches python
    r = _record(wt, sha, {"tier": "python", "gates": PY_GATES}, gl_home)
    assert r["verdict"] == "pass"


def test_a_web_env_file_keeps_its_own_checks(gl_home, tmp_path):
    wt, _git, commit = _repo(tmp_path)
    sha = commit("src/App.tsx", "a web repo's change")  # the classifier would call it python and ask for make test-py
    web = list(vg.WEB_ENV_GATES)
    r = _record(wt, sha, {"tier": "web", "gates": [{"name": n, "ok": True} for n in web], "required_gates": web}, gl_home)
    assert r["verdict"] == "pass" and r["tier"] == "web"


def test_hyphenated_words_and_none_entries():
    for d in ("low-level crash loses data", "trivial-looking change deletes rows", "Minor-version bump breaks import",
              "cosmetic-only refactor drops auth check"):
        assert grade(defects=[d])["verdict"] == "fail", d
    for d in ("none", "None.", "n/a", "No defects found"):
        assert grade(defects=[d])["verdict"] == "pass", d


def test_in_a_repo_with_the_make_targets_web_evidence_never_hides_the_diffs_gates(gl_home, tmp_path):
    wt, git, commit = _repo(tmp_path)
    (wt / "Makefile").write_text("".join(f"{t}:\n\ttrue\n" for t in ("lint", "test-py", "test-js", "test-webkit")))
    git("add", "-A")
    git("commit", "-qm", "make targets")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    commit("app/dashboard.html", "a page")
    sha = commit("scripts/x.py", "and the backend")
    web = list(vg.WEB_ENV_GATES)
    body = {"tier": "web", "gates": [{"name": n, "ok": True} for n in web], "required_gates": web}
    r = _record(wt, sha, body, gl_home)  # genuine web_env evidence on a mixed greenlight-layout change
    assert r["verdict"] == "uncertain" and set(r["grade"]["missing_gates"]) == {"lint", "test-py", "test-js", "test-webkit"}
    assert vg.repo_runs_gates(wt, ["lint", "test-py"]) and not vg.repo_runs_gates(wt, ["lint", "typecheck"])


def test_web_env_evidence_never_passes_a_native_change_and_a_tier_tie_keeps_both(gl_home, tmp_path):
    wt, git, commit = _repo(tmp_path)
    sha = commit("app/Sources/X.swift", "a native change in a web repo")  # no make targets here
    web = list(vg.WEB_ENV_GATES)
    body = {"tier": "web", "gates": [{"name": n, "ok": True} for n in web], "required_gates": web}
    r = _record(wt, sha, body, gl_home)
    assert r["tier"] == "swift" and r["verdict"] == "uncertain" and "test-swift" in r["grade"]["missing_gates"]
    (tmp_path / "two").mkdir()
    wt2, _g2, commit2 = _repo(tmp_path / "two")
    sha2 = commit2("app/x.html", "a page")
    gates = [{"name": n, "ok": True} for n in ("lint", "test-js", "test-webkit")]
    r = _record(wt2, sha2, {"tier": "macos", "gates": gates}, gl_home, iid="2")  # web diff, a deliberate macos try-out
    assert r["verdict"] == "uncertain" and {"macos-test", "macos-snap"} <= set(r["grade"]["missing_gates"])


def test_the_iphone_app_needs_test_ios_and_never_the_mac_apps_gates(gl_home, tmp_path):
    for f in ("ios/Greenlight/API.swift", "ios/GreenlightTests/Parsing.swift", "ios/Widget/Widget.swift", "ios/App.entitlements",
              "ios/Greenlight/Assets.xcassets/AppIcon.appiconset/AppIcon.png", "ios/Greenlight/Help.html"):
        info = vg.classify_diff([f])
        assert (info["tier"], info["required_gates"]) == ("ios", ["lint", "test-ios"]), f
        assert info["needs_mac"] and info["ux_required"] and "ux_craft" in info["required_dimensions"], f
    for f in ("ios/Podfile.lock", "ios/project.yml", "ios/Config/App.xcconfig"):  # may be another repo's: no make target asked of it
        assert "test-ios" not in vg.classify_diff([f])["required_gates"], f
    other = tmp_path / "other"
    other.mkdir()
    (other / ".greenlight-tryout.json").write_text("{}")  # opted in, with no test-ios of its own
    assert vg.repo_runs_gates(other, ["lint", "test-py"]) and not vg.repo_runs_gates(other, ["lint", "test-ios"])
    (other / "Makefile").write_text("test-ios:\n\ttrue\n")
    assert vg.repo_runs_gates(other, ["lint", "test-ios"])
    (other / ".greenlight-tryout.json").unlink()
    assert vg.repo_make_targets(other) == {"test-ios"} and not vg.repo_runs_gates(other, ["lint", "test-ios"])
    (other / "Makefile").write_text("lint:\n\ttrue\ntest-ios:\n\ttrue\n")
    assert vg.repo_runs_gates(other, ["lint", "test-ios"])
    for files, tier in ((["ios/A.swift", "app/x.html"], "ios"), (["ios/A.swift", "Pkg/A.swift"], "macos"),
                        (["ios/A.swift", "app/Sources/A.swift"], "swift")):
        assert vg.classify_diff(files)["tier"] == tier and "test-ios" in vg.classify_diff(files)["required_gates"], files
    wt, _git, commit = _repo(tmp_path)
    commit("ios/Greenlight/API.swift", "the phone app")
    sha = commit("scripts/x.py", "and the backend")
    gates = [{"name": n, "ok": True} for n in ("lint", "test-py")]
    r = _record(wt, sha, {"tier": "ios", "gates": gates}, gl_home)
    assert r["tier"] == "ios" and r["verdict"] == "uncertain" and r["grade"]["missing_gates"] == ["test-ios"]
    r = _record(wt, sha, {"tier": "ios", "gates": [*gates, {"name": "test-ios", "ok": True}]}, gl_home, iid="2")
    assert r["verdict"] == "pass" and r["grade"]["missing_gates"] == []


def test_this_repo_has_the_iphone_suites_make_target():
    root = Path(vg.__file__).resolve().parent.parent
    assert vg.repo_runs_gates(root, ["lint", "test-ios"]) and "test-ios" in vg.repo_make_targets(root)


def test_a_rename_counts_both_sides(gl_home, tmp_path):
    wt, git, commit = _repo(tmp_path)
    commit("scripts/x.py", "code")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("mv", "scripts/x.py", "docs.md")
    git("commit", "-qm", "code to docs")
    assert greenlight._diff_plan("acme/r", "1", git("rev-parse", "HEAD"), str(wt))["tier"] == "python"  # not docs: test-py still runs


def test_a_partial_makefile_keeps_the_diffs_gates(gl_home, tmp_path):
    wt, git, commit = _repo(tmp_path)
    (wt / "Makefile").write_text("".join(f"{t}:\n\ttrue\n" for t in ("lint", "test-py", "test-js")))  # no test-webkit
    git("add", "-A")
    git("commit", "-qm", "make targets")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    commit("app/dashboard.html", "a page")
    sha = commit("scripts/x.py", "and the backend")
    web = list(vg.WEB_ENV_GATES)
    r = _record(wt, sha, {"tier": "web", "gates": [{"name": n, "ok": True} for n in web], "required_gates": web}, gl_home)
    assert r["verdict"] == "uncertain" and r["grade"]["missing_gates"] == ["lint", "test-py", "test-js"]  # never test-webkit
    assert vg.repo_make_targets(wt) == {"lint", "test-py", "test-js"} and vg.repo_make_targets(tmp_path) == set()


def test_tryouts_own_diff_counts_both_sides_of_a_rename(tmp_path):
    wt, git, commit = _repo(tmp_path)
    commit("scripts/x.py", "code")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("mv", "scripts/x.py", "docs.md")
    git("commit", "-qm", "code to docs")
    files = vg.diff_files_git(wt, "origin/main")
    assert "scripts/x.py" in files and vg.classify_diff(files)["tier"] == "python"
    assert not vg.is_pure_docs_diff(files)  # no docs fast-track for a deleted script


def test_a_file_name_with_an_accent_is_read_as_it_is_written(tmp_path):
    """git quotes one as "src/\\303\\234ber.tsx" by default: no rule on endings or folders matches that, and no one can read it."""
    import audit  # noqa: PLC0415
    import dash  # noqa: PLC0415
    import local_gates  # noqa: PLC0415
    from gl_core import verify_store  # noqa: PLC0415
    wt, git, commit = _repo(tmp_path)
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    sha = commit("src/Über.tsx", "code")
    assert vg.diff_files_git(wt, "origin/main") == ["src/Über.tsx"]
    assert verify_store.diff_files(str(wt), "main", sha, local_gates_mod=local_gates) == ["src/Über.tsx"]
    assert vg.classify_diff(["src/Über.tsx"])["tier"] == "web"
    assert "src/Über.tsx" in [f["path"] for f in dash.git_facts(str(wt))["files"]]
    (wt / "tests").mkdir(exist_ok=True)
    (wt / "tests/test_é b.py").write_text("x")
    git("add", "-A")
    assert dash.tree_info(str(wt))["files"] == [["A", '"tests/test_é b.py"']]  # quoted for its space only
    git("commit", "-qm", "fix a test\n\nBaseline-fix: main fails")
    assert audit.baseline_fixes(str(wt), "main", "HEAD") == ["tests/test_é b.py"]


def test_a_web_repo_with_only_a_lint_target_needs_lint_and_its_web_checks(gl_home, tmp_path):
    wt, git, commit = _repo(tmp_path)
    (wt / "Makefile").write_text("lint:\n\ttrue\n")
    git("add", "-A")
    git("commit", "-qm", "lint target")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    sha = commit("src/locales/en.json", "copy")
    web = list(vg.WEB_ENV_GATES)
    body = {"tier": "web", "gates": [{"name": n, "ok": True} for n in web], "required_gates": web}
    r = _record(wt, sha, body, gl_home)
    assert r["verdict"] == "uncertain" and r["grade"]["missing_gates"] == ["lint"]  # never test-js/test-webkit it can't run
    body["gates"].append({"name": "lint", "ok": True})
    assert _record(wt, sha, body, gl_home, iid="2")["verdict"] == "pass"


def test_a_claimed_tier_below_the_diffs_still_adds_its_own_gates(gl_home, tmp_path):
    wt, _git, commit = _repo(tmp_path)
    sha = commit("app/Sources/X.swift", "swift")
    swift = [{"name": n, "ok": True} for n in vg.tier_gates("swift")]
    r = _record(wt, sha, {"tier": "macos", "gates": swift}, gl_home)  # the diff's swift outranks macos; macos's gates stay
    assert r["tier"] == "swift" and r["grade"]["missing_gates"] == ["macos-test", "macos-snap"]


def test_a_stale_workspace_falls_back_to_the_checkout(gl_home, tmp_path, monkeypatch):
    wt, _git, commit = _repo(tmp_path)
    sha = commit("scripts/x.py", "python")
    monkeypatch.chdir(wt)
    assert greenlight._diff_plan("acme/s", "1", sha, str(tmp_path / "gone"))["tier"] == "python"


@pytest.mark.parametrize("makefile,want", [
    ("lint test-py test-js test-webkit:\n\ttrue\n", {"lint", "test-py", "test-js", "test-webkit"}),
    ("lint:: \n\ttrue\ntest-py : deps\n\ttrue\n", {"lint", "test-py"}),
    ("PY := python3\nlint = x\n", set()),
    ("CHECKS = lint test-py test-js test-webkit\n$(CHECKS):\n\ttrue\n", {"lint", "test-py", "test-js", "test-webkit"}),
    ("include settings.mk\nlint:\n\ttrue\n", {"lint"}),  # the included file only sets variables
    ("lint: missing-dep\n\ttrue\n", {"lint"}),  # a rule whose prerequisite is missing still exists
    ("-include .env\ncheck:\n\tnpm run lint:fix\n", set()),  # an env include and a recipe line name no target
    ("lint test-py &: x\n\ttrue\nx:\n\ttrue\n", {"lint", "test-py"}),
    ("test-py:\n\t$(MAKE) -C sub test-py\n", {"test-py"}),  # the child's "no rule" isn't the outer target's
])
def test_make_targets_asks_make(tmp_path, makefile, want):
    (tmp_path / "Makefile").write_text(makefile)
    (tmp_path / "settings.mk").write_text("X = 1\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "Makefile").write_text("other:\n\ttrue\n")
    assert vg.repo_make_targets(tmp_path) == want


def test_make_targets_when_make_cant_answer_assume_all(tmp_path, monkeypatch):
    (tmp_path / "Makefile").write_text("up:\n\ttrue\n")
    monkeypatch.setattr(vg, "_make_lacks", lambda *a: (_ for _ in ()).throw(FileNotFoundError("make")))
    assert vg.repo_make_targets(tmp_path) == set(vg.MAKE_TARGETS)  # never "absent" on a guess


def test_make_targets_ignore_the_callers_make_env(tmp_path, monkeypatch):
    (tmp_path / "Makefile").write_text("lint:\n\ttrue\n")
    monkeypatch.setenv("MAKEFLAGS", "-k -j4 --no-print-directory")
    monkeypatch.setenv("MAKELEVEL", "2")
    assert vg.repo_make_targets(tmp_path) == {"lint"}


def test_joined_files_each_keep_their_own_tiers_gates(gl_home):
    a, b = gl_home / "a.json", gl_home / "b.json"
    a.write_text(json.dumps({"tier": "macos", "gates": [{"name": "lint", "ok": True}]}))
    b.write_text(json.dumps({"tier": "swift", "gates": [{"name": n, "ok": True} for n in vg.tier_gates("swift")]}))
    joined = greenlight._load_grade_files([str(a), str(b)])
    assert joined["tier"] == "swift" and {"macos-test", "macos-snap"} <= set(joined["required_gates"])


def test_a_web_repo_with_only_lint_passes_with_bundle_and_evidence(gl_home, tmp_path):
    wt, git, commit = _repo(tmp_path)
    (wt / "Makefile").write_text("lint:\n\ttrue\n")
    git("add", "-A")
    git("commit", "-qm", "lint target")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    sha = commit("app/dashboard.html", "a page")
    web = list(vg.WEB_ENV_GATES)
    (gl_home / "e.json").write_text(json.dumps({"tier": "web", "gates": [{"name": n, "ok": True} for n in web], "required_gates": web}))
    (gl_home / "b.json").write_text(json.dumps({"tier": "web", "sha": sha, "gates": [{"name": "lint", "ok": True}],
                                                "required_gates": ["lint", "test-js", "test-webkit"]}))  # tryout's unfiltered list
    greenlight.verify_cli(["acme/w", "1", "auto", "--sha", sha, "--workspace", str(wt), "--grade-file", str(gl_home / "b.json"),
                           "--grade-file", str(gl_home / "e.json"), *(f"--score={d}=5" for d in (*DIMS, "ux_craft"))])
    assert greenlight.verifications()["acme/w#1"]["verdict"] == "pass"  # test-js/test-webkit: no such targets here


def test_a_grade_file_from_another_commit_is_refused(gl_home):
    gf = gl_home / "old.json"
    gf.write_text(json.dumps({"tier": "python", "sha": "0123456789abcdef", "gates": PY_GATES}))
    with pytest.raises(SystemExit) as e:
        greenlight.verify_cli(["acme/o", "1", "auto", "--sha", "fedcba9", "--grade-file", str(gf), *(f"--score={d}=5" for d in DIMS)])
    assert e.value.code == 2 and "acme/o#1" not in greenlight.verifications()
    greenlight.verify_cli(["acme/o", "1", "auto", "--sha", "0123456", "--grade-file", str(gf), *(f"--score={d}=5" for d in DIMS)])
    assert greenlight.verifications()["acme/o#1"]["verdict"] == "pass"  # its own commit, short or long


def test_an_unreadable_given_worktree_falls_back_to_the_checkout(gl_home, tmp_path, monkeypatch):
    wt, _git, commit = _repo(tmp_path)
    sha = commit("scripts/x.py", "python")
    other = tmp_path / "other"
    other.mkdir()  # exists, but isn't this repo
    monkeypatch.chdir(wt)
    assert greenlight._diff_plan("acme/s", "1", sha, str(other))["tier"] == "python"
    monkeypatch.chdir(other)
    assert greenlight._diff_plan("acme/s", "1", sha, str(other)) == {}  # nothing here can read it: the claimed tier stands


def test_a_claimed_tier_is_filtered_like_the_diffs_and_a_stale_flag_finds_last_json(gl_home, tmp_path, monkeypatch):
    wt, git, commit = _repo(tmp_path)
    (wt / "Makefile").write_text("test-py:\n\ttrue\nlint := eslint .\n")  # a lint variable, not a target
    git("add", "-A")
    git("commit", "-qm", "targets")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    assert vg.repo_make_targets(wt) == {"test-py"}
    sha = commit("app/dashboard.html", "a page")
    web = list(vg.WEB_ENV_GATES)
    body = {"tier": "python", "gates": [{"name": n, "ok": True} for n in web], "required_gates": web}
    r = _record(wt, sha, body, gl_home)  # claimed python on a web diff: its test-py stays, the repo has it
    assert r["verdict"] == "uncertain" and r["grade"]["missing_gates"] == ["test-py"]
    (gl_home / "last.json").write_text(json.dumps({"rows": [{"project": "acme/d", "path": str(wt), "mr": {"iid": 1}}]}))
    monkeypatch.chdir(tmp_path)  # not a repo
    assert greenlight._diff_plan("acme/d", "1", sha, str(tmp_path / "gone"))["tier"] == "web"  # stale flag: last.json's path


def test_make_targets_come_from_a_checkout_at_the_verified_commit(gl_home, tmp_path):
    wt, git, commit = _repo(tmp_path)
    (wt / "Makefile").write_text("lint test-py test-js test-webkit:\n\ttrue\n")
    commit("app/dashboard.html", "a page")  # commit() stages everything: the Makefile lands with the MR
    sha = commit("scripts/x.py", "and the backend")
    git("checkout", "-q", "origin/main")  # the checkout sits at the base: no Makefile here
    web = list(vg.WEB_ENV_GATES)
    r = _record(wt, sha, {"tier": "web", "gates": [{"name": n, "ok": True} for n in web], "required_gates": web}, gl_home)
    assert r["verdict"] == "uncertain" and {"lint", "test-py", "test-js", "test-webkit"} <= set(r["grade"]["missing_gates"])


def test_a_stale_grade_file_still_records_a_fail(gl_home, capsys):
    gf = gl_home / "old.json"
    gf.write_text(json.dumps({"tier": "python", "sha": " 0123456789ABCDEF ", "gates": PY_GATES}))
    with pytest.raises(SystemExit) as e:  # normalised before the check: still another commit
        greenlight.verify_cli(["acme/f", "1", "auto", "--sha", "fedcba9", "--grade-file", str(gf), *(f"--score={d}=5" for d in DIMS)])
    assert e.value.code == 2 and "was made at" in capsys.readouterr().err
    greenlight.verify_cli(["acme/f", "1", "fail", "--sha", "fedcba9", "--grade-file", str(gf), "--defect", "major: broke x"])
    assert greenlight.verifications()["acme/f#1"]["verdict"] == "fail"
    with pytest.raises(SystemExit) as e:  # an uncertain could still be waived into a pass
        greenlight.verify_cli(["acme/f", "2", "uncertain", "--sha", "fedcba9", "--grade-file", str(gf)])
    assert e.value.code == 2 and "was made at" in capsys.readouterr().err and "acme/f#2" not in greenlight.verifications()


def test_a_grade_json_keeps_its_commit_and_an_unpinned_one_never_passes(gl_home, capsys):
    rep = vg.grade_bundle({"sha": "0123456789abcdef", "tier": "python", "gates": PY_GATES, "scores": dict.fromkeys(DIMS, 5)},
                          None, {})
    assert rep["sha"] == "0123456789abcdef"
    gf = gl_home / "w.json"
    gf.write_text(json.dumps({"tier": "python", "sha": "working", "gates": PY_GATES}))
    with pytest.raises(SystemExit) as e:
        greenlight.verify_cli(["acme/u", "1", "auto", "--sha", "0123456", "--grade-file", str(gf), *(f"--score={d}=5" for d in DIMS)])
    assert e.value.code == 2 and "was made at" in capsys.readouterr().err and "acme/u#1" not in greenlight.verifications()
    gf.write_text(json.dumps({"tier": "python", "sha": None, "gates": PY_GATES}))  # no stamp at all: nothing to check
    greenlight.verify_cli(["acme/u", "2", "auto", "--sha", "0123456", "--grade-file", str(gf), *(f"--score={d}=5" for d in DIMS)])
    assert greenlight.verifications()["acme/u#2"]["verdict"] == "pass"


def test_make_targets_skip_builtin_rules(tmp_path):
    (tmp_path / "Makefile").write_text("dev:\n\ttrue\n")
    (tmp_path / "lint.sh").write_text("echo\n")  # make's built-in %: %.sh would "make" lint
    assert vg.repo_make_targets(tmp_path) == set()


def test_a_dirty_checkout_counts_every_make_target(gl_home, tmp_path):
    wt, git, commit = _repo(tmp_path)
    (wt / ".greenlight-tryout.json").write_text("{}")
    sha = commit("app/dashboard.html", "a page")  # the commit opts into every make target
    (wt / ".greenlight-tryout.json").unlink()  # locally gone: the tree no longer matches the commit
    assert not greenlight._verify_store.checkout_at(str(wt), sha)
    web = list(vg.WEB_ENV_GATES)
    r = _record(wt, sha, {"tier": "web", "gates": [{"name": n, "ok": True} for n in web], "required_gates": web}, gl_home)
    assert r["verdict"] == "uncertain" and {"lint", "test-js", "test-webkit"} <= set(r["grade"]["missing_gates"])


def test_a_subdirectory_or_an_off_commit_workspace_still_reads_the_repos_targets(gl_home, tmp_path, monkeypatch):
    wt, git, commit = _repo(tmp_path)
    (wt / "Makefile").write_text("lint test-py test-js test-webkit:\n\ttrue\n")
    git("add", "-A")
    git("commit", "-qm", "targets")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    (wt / "Makefile").write_text("lint test-py test-js test-webkit typecheck:\n\ttrue\n")  # the MR adds typecheck
    sha = commit("web/app/index.html", "a page")
    want = ["lint", "test-js", "test-py", "test-webkit", "typecheck"]
    (wt / "web" / "notes.txt").write_text("scratch\n")  # an untracked file doesn't make the tree another commit's
    monkeypatch.chdir(wt / "web")  # the verifier runs from a subdirectory
    assert greenlight._diff_plan("acme/r", "1", sha)["make_targets"] == want
    other = tmp_path / "other"
    git("worktree", "add", "-q", "--detach", str(other), "origin/main")  # --workspace at another commit; cwd is at the sha
    assert vg.repo_make_targets(other) != set(want)
    assert greenlight._diff_plan("acme/r", "1", sha, str(other))["make_targets"] == want


@pytest.mark.parametrize(("outcome", "revision", "expected"), [
    (True, "current", "pass"),
    (False, "current", "fail"),
    (None, "current", "uncertain"),
    ("skipped", "current", "uncertain"),
    ("missing", "current", "uncertain"),
    (True, "other", "uncertain"),
])
def test_required_scenarios_in_bundle_and_receipt(gl_home, tmp_path, outcome, revision, expected):
    import lifestage

    wt, _, commit = _repo(tmp_path)
    sha = commit("scripts/x.py", "python change")
    name = "Cancel preserves the draft"
    lifestage.scenarios_save(wt, [name])
    results = [] if outcome == "missing" else [
        {"name": name, "ok": outcome, "sha": sha if revision == "current" else "f" * 40,
         "note": "Checked the draft after cancelling"},
    ]
    bundle = {"sha": sha, "tier": "python", "gates": PY_GATES, "scores": SCORES,
              "required_scenarios": [name], "scenarios": results}
    assert vg.grade_bundle(bundle)["verdict"] == expected
    receipt = _record(wt, sha, {k: v for k, v in bundle.items() if k != "required_scenarios"}, gl_home)
    assert receipt["verdict"] == expected
    assert receipt.get("scenarios", []) == results
    if expected == "uncertain":
        assert not greenlight.fs_acceptable(receipt)
        assert greenlight._check_verify("acme/d", {"iid": 1, "sha": sha}) is not None



def test_dirty_tryout_pass_cannot_verify_the_commit(gl_home, tmp_path):
    import tryout

    wt, _, commit = _repo(tmp_path)
    (wt / "Makefile").write_text("lint:\n\t@true\ntest-py:\n\t@grep -qx passing scripts/fixture.py\n")
    sha = commit("scripts/fixture.py", "test-py fails on this commit")
    opts = {"cwd": wt, "host": "local", "use_cache": False, "require": True}
    clean = tryout.run_tryout(**opts, out_dir=str(gl_home / "clean"))
    assert not clean["ok"] and clean["revision_verified"] and clean["sha"] == sha
    (wt / "scripts" / "fixture.py").write_text("passing\n")
    dirty = tryout.run_tryout(**opts, out_dir=str(gl_home / "dirty"))
    assert dirty["ok"] and dirty["sha"] == sha and dirty["tree"] != clean["tree"]
    assert dirty["revision_verified"] is False
    receipt = _record(wt, sha, json.loads(Path(dirty["bundle_path"]).read_text()), gl_home)
    assert receipt["verdict"] == "uncertain" and not greenlight.fs_acceptable(receipt)



def test_new_pin_requires_reverification_on_the_same_head(gl_home, tmp_path):
    import lifestage

    wt, _, commit = _repo(tmp_path)
    sha = commit("scripts/x.py", "python change")
    bundle = {"sha": sha, "tier": "python", "gates": PY_GATES, "scores": SCORES}
    assert _record(wt, sha, bundle, gl_home)["verdict"] == "pass"
    workspace = {"path": str(wt), "project": "acme/d", "forge": "github"}
    mr = {"iid": 1, "sha": sha}
    assert greenlight.check("verified", mr, workspace, None) is None

    lifestage.scenarios_save(wt, ["Cancel keeps the draft"])
    assert greenlight.check("verified", mr, workspace, None) == ("agent", "Verify required scenarios (fresh verifier)", None)
    bundle["scenarios"] = [{"name": "Cancel keeps the draft", "sha": sha, "ok": True, "note": "Draft remained after cancel"}]
    assert _record(wt, sha, bundle, gl_home)["verdict"] == "pass"
    assert greenlight.check("verified", mr, workspace, None) is None
