#!/usr/bin/env python3
"""Unit tests for scripts/bughunt.py and the extended stress/chaos fixtures in scripts/uitest.py."""
import argparse
import atexit
import contextlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

# Isolate GREENLIGHT_HOME before importing Greenlight modules (AGENTS.md rule).
_TMP_HOME = Path(tempfile.mkdtemp(prefix="gl-test-bughunt-home-"))
atexit.register(shutil.rmtree, _TMP_HOME, True)
os.environ["GREENLIGHT_HOME"] = str(_TMP_HOME)

ROOT = Path(__file__).resolve().parent.parent
# gh 2.106's real stderr for `pr create --label` with no such label (captured live for PR #390).
LABEL_NOT_FOUND = "could not add label: 'nightly-bug-hunter' not found"
sys.path.insert(0, str(ROOT / "scripts"))

import bughunt  # noqa: E402
import diag  # noqa: E402
import uitest  # noqa: E402
from _gl import state_io  # noqa: E402

# diag reads the git SHA once, through subprocess.run: do it before a test mocks that, or a lone test run
# (pytest -k) hands the mock an extra git call and a side_effect list runs dry (StopIteration).
diag.version()


def test_normalize_and_fingerprint():
    a = "TypeError at /var/folders/ab/cd/T/gl-uitest-12ab34cd/web/dashboard.html pid=1234 0xdeadbeef ts=1700000000123"
    b = "TypeError at /tmp/gl-uitest-ff00aa11/web/dashboard.html pid=9876 0x1234abcd ts=1700000099999"
    assert bughunt.normalize_error(a) == bughunt.normalize_error(b), (bughunt.normalize_error(a), bughunt.normalize_error(b))
    assert bughunt.make_fingerprint("js_error", a, "app/dashboard.html") == bughunt.make_fingerprint("js_error", b, "app/dashboard.html")
    assert bughunt.make_fingerprint("js_error", a) != bughunt.make_fingerprint("crash", a)


def test_rank_dedupe_and_top2_selection():
    findings = [
        # Soft visual issue -> never auto-PR
        bughunt.make_finding(
            oracle="visual_issue", track="llm_diff", fixture="default",
            title="Minor alignment glitch", summary="Button 2px off", reproducible=True,
        ),
        # Non-reproducible crash -> digest only, never auto-PR
        bughunt.make_finding(
            oracle="crash", track="fuzz", fixture="chaos",
            title="Flaky exit", summary="One-off exit rc=-11", reproducible=False,
        ),
        # Lower-priority reproducible console error
        bughunt.make_finding(
            oracle="console_error", track="fuzz", fixture="scale",
            title="Console error on scale", summary="console.error: missing key", reproducible=True,
        ),
        # Same JS error discovered on BOTH default and scale -> merged + cross-fixture boost
        bughunt.make_finding(
            oracle="js_error", track="fuzz", fixture="default",
            title="TypeError in dashboard", summary="Cannot read properties of null (reading 'foo')",
            where="app/dashboard.html", files=["app/dashboard.html"], reproducible=True,
        ),
        bughunt.make_finding(
            oracle="js_error", track="fuzz", fixture="scale",
            title="TypeError in dashboard", summary="Cannot read properties of null (reading 'foo')",
            where="app/dashboard.html", files=["app/dashboard.html"], reproducible=True,
        ),
        # High-priority security bug
        bughunt.make_finding(
            oracle="security", track="fuzz", fixture="adversarial",
            title="XSS in dashboard", summary="window.__pwned became 1",
            where="app/dashboard.html", reproducible=True,
        ),
        # High-priority baseline regression (already has open PR -> should be skipped!)
        bughunt.make_finding(
            oracle="baseline_regression", track="baseline", fixture="baseline",
            title="test-py failed", summary="make test-py exited 1", where="test-py", reproducible=True,
        ),
        # Medium-high python exception
        bughunt.make_finding(
            oracle="python_exception", track="fuzz", fixture="corrupt",
            title="KeyError in dash.py", summary="dash_error: KeyError in dash",
            where="scripts/dash.py:412", files=["scripts/dash.py"], reproducible=True,
        ),
    ]

    ranked = bughunt.merge_and_rank_findings(findings, recent_files={"app/dashboard.html"})
    # 8 raw -> 7 unique (the two identical JS errors merged)
    assert len(ranked) == 7, f"expected 7 merged findings, got {len(ranked)}"

    merged_js = next(f for f in ranked if f["oracle"] == "js_error")
    assert merged_js["fixtures"] == ["default", "scale"], merged_js["fixtures"]
    assert merged_js["recent_commit_overlap"] is True

    # Simulate the baseline_regression already having an open PR
    open_fp = next(f["fingerprint"] for f in ranked if f["oracle"] == "baseline_regression")
    candidates = bughunt.select_pr_candidates(ranked, existing_fps={open_fp}, known_fps=set())

    # Only reproducible hard oracles minus existing_fps (console_error is digest-only): security, js_error, python_exception
    assert [c["oracle"] for c in candidates] == ["security", "js_error", "python_exception"], [
        (c["oracle"], c["priority"]) for c in candidates
    ]

    # Verify strict Top-2 cap in open_top_draft_prs (dry-run)
    run_dir = Path(tempfile.mkdtemp(prefix="gl-bughunt-run-"))
    try:
        outcomes = bughunt.open_top_draft_prs(
            ranked, repo_dir=ROOT, base_ref="HEAD", run_dir=run_dir,
            max_prs=2, dry_run=True, existing_fps={open_fp},
        )
        assert len(outcomes) == 2, outcomes
        assert outcomes[0]["fingerprint"] == candidates[0]["fingerprint"]  # security (highest)
        assert outcomes[1]["fingerprint"] == candidates[1]["fingerprint"]  # boosted js_error (2nd highest)

        # If #1 fails verification, fall through to #3 so we still get top 2 valid Draft PRs!
        call_order = []

        def fake_patch(finding, **_kw):
            call_order.append(finding["oracle"])
            if finding["oracle"] == "security":
                return {"fingerprint": finding["fingerprint"], "title": finding["title"], "priority": finding["priority"],
                        "status": "verify_failed", "pr_url": None, "note": "no repro"}
            return {"fingerprint": finding["fingerprint"], "title": finding["title"], "priority": finding["priority"],
                    "status": "opened", "pr_url": f"https://example.invalid/pr/{finding['oracle']}", "note": "ok"}

        with mock.patch.object(bughunt, "patch_and_open_draft_pr", side_effect=fake_patch):
            out2 = bughunt.open_top_draft_prs(
                ranked, repo_dir=ROOT, base_ref="HEAD", run_dir=run_dir,
                max_prs=2, dry_run=False, existing_fps={open_fp},
            )
        assert call_order == ["security", "js_error", "python_exception"], call_order
        assert sum(1 for o in out2 if o["status"] == "opened") == 2
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


def test_shrink_trace_ddmin():
    steps = [{"seq": i, "op": "action", "args": {"name": f"step-{i}"}} for i in range(40)]
    # Bug triggers iff BOTH step-7 and step-29 are present in order
    def triggers(cand):
        names = [s["args"]["name"] for s in cand]
        return "step-7" in names and "step-29" in names and names.index("step-7") < names.index("step-29")

    minimal = bughunt.shrink_trace(steps, triggers, max_attempts=60)
    names = [s["args"]["name"] for s in minimal]
    assert names == ["step-7", "step-29"], f"expected minimal 2-step trace, got {names}"


def test_fixtures_and_offline_stubs():
    for fx in uitest.FIXTURES:
        tmp = Path(tempfile.mkdtemp(prefix=f"gl-fx-{fx}-"))
        try:
            home, bindir, webdir = uitest._make_fixture(tmp, fx)
            assert (home / "config.json").is_file()
            assert (home / "last.json").is_file()
            assert (webdir / "dashboard.html").is_file()
            assert (webdir / "terminal.html").is_file()
            cfg = json.loads((home / "config.json").read_text())
            # Every harness binary must be pinned to the isolated offline stub
            for h_name in ("claude", "codex", "gemini", "opencode", "pi", "agy"):
                stub = Path(cfg["harnesses"][h_name]["bin"])
                assert stub.parent == bindir and os.access(stub, os.X_OK), (fx, h_name, stub)

            if fx == "scale":
                last = json.loads((home / "last.json").read_text())
                assert len(last["rows"]) == 50
            if fx == "stack":  # #419's native stack-hub checks: scale's first 6, none parked
                last = json.loads((home / "last.json").read_text())
                assert len(last["rows"]) == 6 and not any(r["goal"].endswith("(parked)") for r in last["rows"])
            if fx == "corrupt":
                assert (home / "state" / "wt-ok.json").read_text() == "{truncated json"
            if fx == "chaos":
                # Dead orca stub is gone; glab/gh chaos stubs emit rate-limit 429 on cycle 3
                assert not (bindir / "orca").exists()
                glab = str(bindir / "glab")
                r1 = subprocess.run([glab, "mr", "list"], capture_output=True, text=True)
                r2 = subprocess.run([glab, "mr", "list"], capture_output=True, text=True)
                r3 = subprocess.run([glab, "mr", "list"], capture_output=True, text=True)
                assert r1.returncode == 0 and r2.returncode == 0
                assert r3.returncode == 1 and "429" in r3.stderr
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def test_perf_oracles():
    history = [
        {"soak": {"rss_max_mb": 120.0, "rpc_p95_ms": 40.0}},
        {"soak": {"rss_max_mb": 125.0, "rpc_p95_ms": 45.0}},
        {"soak": {"rss_max_mb": 122.0, "rpc_p95_ms": 42.0}},
    ]
    # Healthy metrics -> 0 findings
    healthy = {"rss_start_mb": 115.0, "rss_end_mb": 124.0, "rss_max_mb": 126.0, "rss_delta_mb": 9.0,
               "fds_start": 30, "fds_end": 32, "fds_delta": 2, "rpc_p95_ms": 48.0}
    assert bughunt.evaluate_perf_oracles(healthy, history) == []

    # Leaking & slow metrics -> flags RSS leak, FD leak, baseline RSS jump, RPC p95 jump
    bad = {"rss_start_mb": 120.0, "rss_end_mb": 230.0, "rss_max_mb": 235.0, "rss_delta_mb": 110.0,
           "fds_start": 30, "fds_end": 85, "fds_delta": 55, "rpc_p95_ms": 520.0}
    hits = bughunt.evaluate_perf_oracles(bad, history)
    assert len(hits) == 4, [h["title"] for h in hits]
    assert all(h["oracle"] == "perf_regression" and h["auto_pr"] for h in hits)


def test_diag_reader_and_llm_parser():
    tmp = Path(tempfile.mkdtemp(prefix="gl-diag-test-"))
    try:
        (tmp / "diag").mkdir()
        (tmp / "diag" / "app.jsonl").write_text(
            json.dumps({"kind": "hang", "secs": 3.4, "comp": "app"}) + "\n"
            + json.dumps({"kind": "js_error", "page": "dashboard", "comp": "app"}) + "\n"
        )
        (tmp / "diag" / "events.jsonl").write_text(
            json.dumps({"kind": "dash_error", "err": "KeyError", "msg_class": "other", "comp": "dash", "where": ["dash.py:99:snap"]}) + "\n"
        )
        hits = bughunt._read_isolated_diag_errors(tmp)
        oracles = {h["oracle"] for h in hits}
        assert oracles == {"hang", "js_error", "python_exception"}, hits
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    sample = 'Some prose\n```bughunt-json\n[{"title":"Broken filter","oracle":"commit_regression","summary":"Filter throws"}]\n```\nDone.'
    ok, parsed, _ = bughunt.parse_bughunt_result(sample)
    assert ok and len(parsed) == 1 and parsed[0]["oracle"] == "commit_regression"
    assert bughunt.parse_bughunt_result("no json here") == (False, [], {})
    assert bughunt.parse_bughunt_result("```bughunt-json\n{bad\n```") == (False, [], {})


def test_launchd_plist_and_report_and_trace_io():
    xml = bughunt.build_launchd_plist(ROOT, hour=3, minute=15, max_prs=2, with_vm=True)
    pl = plistlib.loads(xml.encode())
    assert pl["Label"] == bughunt.LAUNCHD_LABEL
    assert pl["StartCalendarInterval"] == {"Hour": 3, "Minute": 15}
    assert pl["ProgramArguments"][:2] == ["/usr/bin/caffeinate", "-dimsu"]
    assert "/opt/homebrew/bin" in pl["EnvironmentVariables"]["PATH"]
    assert ".local/bin" in pl["EnvironmentVariables"]["PATH"]
    assert "--max-prs" in pl["ProgramArguments"] and "--with-vm" in pl["ProgramArguments"]

    run_dir = Path(tempfile.mkdtemp(prefix="gl-report-test-"))
    try:
        tr = [{"seq": 0, "op": "action", "args": {"name": "floor", "to": "center"}}]
        tp = bughunt.save_trace_file(run_dir / "t.jsonl", "scale", tr)
        fx, loaded = bughunt.load_trace_file(tp)
        assert fx == "scale" and len(loaded) == 1 and loaded[0]["args"]["to"] == "center"

        f1 = bughunt.make_finding(
            oracle="js_error", track="fuzz", fixture="default",
            title="Test error", summary="boom", trace_path=str(tp), reproducible=True,
        )
        rp = bughunt.write_report(run_dir, [f1], [{"fingerprint": f1["fingerprint"], "priority": f1["priority"],
                                                   "title": f1["title"], "status": "dry_run", "pr_url": None, "note": "ok"}],
                                  {"soak": {"rss_start_mb": 100, "rss_end_mb": 102, "rss_max_mb": 104, "rss_delta_mb": 2}},
                                  [{"sha": "abc1234", "subject": "feat", "files": ["app/dashboard.html"]}], max_prs=2)
        text = rp.read_text()
        assert "Nightly Bug Hunt Report" in text and "Test error" in text
        assert (bughunt.bughunt_home() / "latest.md").is_file()
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


def test_verify_patch_requires_test_file():
    # Create a tiny temporary git repo with a production edit only (no tests/ edit) -> must fail repro-first gate
    wt = Path(tempfile.mkdtemp(prefix="gl-wt-verify-"))
    try:
        subprocess.run(["git", "init", "-q"], cwd=str(wt), check=True)
        subprocess.run(["git", "config", "user.email", "bughunt-test"], cwd=str(wt), check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(wt), check=True)
        (wt / "scripts").mkdir()
        (wt / "scripts" / "foo.py").write_text("x = 1\n")
        subprocess.run(["git", "add", "."], cwd=str(wt), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(wt), check=True)
        base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(wt), capture_output=True, text=True, check=True).stdout.strip()

        # Modify production file only, no tests/
        (wt / "scripts" / "foo.py").write_text("x = 2\n")
        subprocess.run(["git", "add", "."], cwd=str(wt), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "prod only"], cwd=str(wt), check=True)

        ok, msg = bughunt.verify_patch_worktree(wt, bughunt.make_finding(
            oracle="js_error", track="fuzz", fixture="default", title="t", summary="s", reproducible=True,
        ), base_ref=base_sha)
        assert not ok and "no test file" in msg.lower(), (ok, msg)

        # Multi-commit case: commit 1 adds test, commit 2 edits prod -> base_ref..HEAD MUST detect the test file!
        (wt / "tests").mkdir()
        (wt / "tests" / "test_foo.py").write_text("assert True\n")
        subprocess.run(["git", "add", "."], cwd=str(wt), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add repro test"], cwd=str(wt), check=True)
        (wt / "scripts" / "foo.py").write_text("x = 3\n")
        subprocess.run(["git", "add", "."], cwd=str(wt), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "fix prod"], cwd=str(wt), check=True)

        # Pass Gate 1 (test presence) across 2 commits; fail only at Gate 2 because dummy repo has no check_safety.py
        ok2, msg2 = bughunt.verify_patch_worktree(wt, bughunt.make_finding(
            oracle="js_error", track="fuzz", fixture="default", title="t", summary="s", reproducible=True,
        ), base_ref=base_sha)
        assert not ok2 and "no test file" not in msg2.lower(), (ok2, msg2)
    finally:
        shutil.rmtree(wt, ignore_errors=True)


def test_remote_quoting_plist_escaping_and_pid_lock():
    assert bughunt._quote_remote_path("~/.claude/skills/greenlight") == "~/.claude/skills/greenlight"
    assert bughunt._quote_remote_path("~/my repo; rm -rf /") == "~/'my repo; rm -rf /'"
    assert bughunt._quote_remote_path("/opt/a b&c") == "'/opt/a b&c'"

    # Plist handles XML special chars (&, <, >) safely via plistlib
    tricky = Path("/tmp/a&b<c>/repo")
    xml = bughunt.build_launchd_plist(tricky, hour=0, minute=59, max_prs=2)
    pl = plistlib.loads(xml.encode())
    assert pl["WorkingDirectory"] == str(tricky)

    # Reject invalid schedule times
    assert bughunt.install_schedule(host="local", hour=25, minute=0) == 2
    assert bughunt.install_schedule(host="local", hour=2, minute=60) == 2

    # Atomic PID lock prevents double acquisition by live PID and reclaims dead PID
    tmp = Path(tempfile.mkdtemp(prefix="gl-lock-test-"))
    try:
        lf = tmp / "run.pid"
        assert bughunt._acquire_pid_lock(lf) is True
        assert bughunt._acquire_pid_lock(lf) is False  # our own live PID holds it
        lf.write_text("999999")  # dead PID
        assert bughunt._acquire_pid_lock(lf) is True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_uitest_session_trace_and_methods():
    sess = uitest.UITestSession(fixture="default", record_trace=True)
    try:
        assert sess.is_alive() is False
        with mock.patch.object(uitest, "rpc", return_value={"ok": True, "result": True}):
            assert sess.ping()["ok"] is True
            assert sess.state()["ok"] is True
            assert sess.action("floor", to="center")["ok"] is True
            assert sess.eval("dashboard", "1+1")["ok"] is True
            assert sess.click("dashboard", "#btn")["ok"] is True
            assert sess.type_text("dashboard", "#inp", "hello")["ok"] is True
            assert sess.wait_for("dashboard", "true", timeout=1.0) is True
            assert sess.screenshot(sess.root / "s.png")["ok"] is True
        assert [t["op"] for t in sess.trace] == ["action", "eval", "click", "type"]
        tp = sess.save_trace(sess.root / "out.jsonl")
        fx, steps = bughunt.load_trace_file(tp)
        assert fx == "default" and len(steps) == 4
    finally:
        shutil.rmtree(sess.root, ignore_errors=True)


def test_github_dedupe_commits_and_baseline():
    tmp = Path(tempfile.mkdtemp(prefix="gl-gh-test-"))
    try:
        # load_known_fingerprints (list & dict forms)
        (tmp / "known-issues.json").write_text(json.dumps(["aaa111111111"]))
        assert bughunt.load_known_fingerprints(tmp) == {"aaa111111111"}
        (tmp / "known-issues.json").write_text(json.dumps({"fingerprints": ["bbb222222222"]}))
        assert bughunt.load_known_fingerprints(tmp) == {"bbb222222222"}

        # _gh_repo_args parses SSH & HTTPS remotes
        cp_ssh = subprocess.CompletedProcess([], 0, stdout="git@github.com:acme/greenlight.git\n", stderr="")
        with mock.patch.object(bughunt.subprocess, "run", return_value=cp_ssh):
            assert bughunt._gh_repo_args(ROOT) == ["-R", "acme/greenlight"]

        # fetch_open_pr_fingerprints extracts from body and branch
        pr_json = json.dumps([
            {"number": 1, "body": "footer\nbughunt-fingerprint: deadbeef1234", "headRefName": "other"},
            {"number": 2, "body": "", "headRefName": "bughunt/2026-11-21-cafebabe5678"},
        ])
        with mock.patch.object(bughunt.shutil, "which", return_value="/usr/bin/gh"), \
             mock.patch.object(bughunt, "_gh_repo_args", return_value=["-R", "acme/gl"]), \
             mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=pr_json, stderr="")) as m_run:
            assert bughunt.fetch_open_pr_fingerprints(ROOT) == {"deadbeef1234", "cafebabe5678"}
            # Unlabelled bughunt PRs still count, or a missing label reopens the same bug nightly.
            assert "--label" not in m_run.call_args[0][0]

        # get_recent_commits parses git log
        log_out = "===abc1234\tfix dashboard\napp/dashboard.html\nscripts/dash.py\n\n===def5678\ttweak\nREADME.md\n"
        with mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=log_out, stderr="")):
            commits, files = bughunt.get_recent_commits(ROOT, since_hours=48)
            assert len(commits) == 2 and "app/dashboard.html" in files

        # run_baseline captures failing and timed-out commands
        seq = [
            subprocess.CompletedProcess([], 0, stdout="ok", stderr=""),
            subprocess.CompletedProcess([], 1, stdout="bad", stderr="err"),
            subprocess.TimeoutExpired(["make"], 60, output=b"partial"),
        ]
        idx = {"i": 0}

        def fake_run(*_a, **_k):
            v = seq[min(idx["i"], len(seq) - 1)]
            idx["i"] += 1
            if isinstance(v, Exception):
                raise v
            return v

        with mock.patch.object(bughunt, "_has_playwright", return_value=False), \
             mock.patch.object(bughunt.shutil, "which", return_value="/usr/bin/ruff"), \
             mock.patch.object(bughunt.subprocess, "run", side_effect=fake_run):
            hits = bughunt.run_baseline(ROOT)
            assert len(hits) >= 2 and all(h["oracle"] == "baseline_regression" for h in hits)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class _FakeSession:
    """In-memory stand-in for UITestSession to exercise fuzz, soak, replay, and oracle paths quickly."""

    def __init__(self, fixture="default", binary=None, record_trace=True, alive=True,
                 web_errors=None, console_errors=None, pwned=False, layout_issues=None):
        self.fixture = fixture
        self.binary = binary
        self.record_trace = record_trace
        self.trace = []
        self.root = Path(tempfile.mkdtemp(prefix="gl-fake-sess-"))
        self.home = self.root / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.tmux_socket = "gl-fake-tmux"
        self._alive = alive
        self.proc = mock.Mock(returncode=139 if not alive else None)
        self._web_errors = web_errors or {"dashboard": [], "terminal": []}
        self._console_errors = console_errors or {"dashboard": [], "terminal": []}
        self._pwned = pwned
        self._layout_issues = layout_issues or []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        shutil.rmtree(self.root, ignore_errors=True)

    def is_alive(self):
        return self._alive

    def state(self):
        return {
            "ok": True,
            "webErrors": self._web_errors,
            "consoleErrors": self._console_errors,
            "metrics": {"rssMb": 120.5, "cpuSecs": 0.4, "openFds": 24, "domNodes": {"dashboard": 200, "terminal": 150}},
        }

    def action(self, name, **kwargs):
        if self.record_trace:
            self.trace.append({"seq": len(self.trace), "op": "action", "args": {"name": name, **kwargs}})
        return {"ok": True}

    def eval(self, target, js, record=True):
        if record and self.record_trace:
            self.trace.append({"seq": len(self.trace), "op": "eval", "args": {"target": target, "js": js}})
        if "__pwned" in js:
            return {"ok": True, "result": 1 if self._pwned else None}
        if "scrollWidth" in js:
            return {"ok": True, "result": self._layout_issues}
        if "querySelectorAll('button" in js:
            return {"ok": True, "result": ["#btn-1"]}
        if "textarea" in js:
            return {"ok": True, "result": ["#inp-1"]}
        return {"ok": True, "result": True}

    def click(self, target, selector):
        if self.record_trace:
            self.trace.append({"seq": len(self.trace), "op": "click", "args": {"target": target, "selector": selector}})
        return {"ok": True}

    def type_text(self, target, selector, text):
        if self.record_trace:
            self.trace.append({"seq": len(self.trace), "op": "type", "args": {"target": target, "selector": selector, "text": text}})
        return {"ok": True}

    def wait_for(self, target, pred, timeout=10.0):
        return True

    def screenshot(self, out_path, window="active"):
        Path(out_path).write_bytes(b"\x89PNG\r\n\x1a\nfake")
        return {"ok": True, "path": str(out_path)}

    def save_trace(self, path):
        return bughunt.save_trace_file(Path(path), self.fixture, self.trace)


def test_oracles_fuzz_soak_replay_and_matrix():
    run_dir = Path(tempfile.mkdtemp(prefix="gl-matrix-test-"))
    try:
        # 1. Dead process -> crash oracle
        with _FakeSession(alive=False) as dead:
            (dead.root / "app.log").write_text("Segmentation fault")
            hits, _ = bughunt._check_session_oracles(dead, "default", "fuzz", set())
            assert len(hits) == 1 and hits[0]["oracle"] == "crash"

        # 2. Live session with JS error, console error, XSS, and diag hang
        with _FakeSession(
            web_errors={"dashboard": ["ReferenceError: x is not defined"], "terminal": []},
            console_errors={"dashboard": [], "terminal": ["console fail"]},
            pwned=True,
        ) as sick:
            (sick.home / "diag").mkdir(parents=True, exist_ok=True)
            (sick.home / "diag" / "app.jsonl").write_text(json.dumps({"kind": "hang", "secs": 3.1, "comp": "app"}) + "\n")
            hits, m = bughunt._check_session_oracles(sick, "adversarial", "fuzz", set(), shot_dir=run_dir / "shots")
            oracles = {h["oracle"] for h in hits}
            assert oracles == {"js_error", "console_error", "security", "hang"}, oracles
            assert m["rssMb"] == 120.5

        # 3. fuzz_session + tmux leak detection + layout issue
        def make_fake(fixture="default", binary=None, record_trace=True, keep_defaults=False):
            _ = keep_defaults
            return _FakeSession(
                fixture=fixture, binary=binary, record_trace=record_trace,
                web_errors={"dashboard": ["TypeError: boom"], "terminal": []} if fixture == "default" else None,
                layout_issues=["horizontal overflow: scrollWidth=1500 > innerWidth=1200"],
            )

        with mock.patch.object(bughunt.uitest, "UITestSession", side_effect=make_fake), \
             mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="")), \
             mock.patch.object(bughunt.time, "sleep", return_value=None):
            f_hits, trace, metrics = bughunt.fuzz_session("default", seed=7, steps=80, run_dir=run_dir)
            assert any(h["oracle"] == "js_error" for h in f_hits)
            assert any(h["oracle"] == "layout_issue" for h in f_hits)
            assert len(trace) > 0 and metrics["rss_max_mb"] == 120.5

            # replay_trace confirms the JS error
            ok, r_hits = bughunt.replay_trace(trace[:4], fixture="default", target_oracle="js_error")
            assert ok and any(h["oracle"] == "js_error" for h in r_hits)

            # run_soak exercises churn & metric collection
            s_hits, s_metrics = bughunt.run_soak(soak_secs=1, fixture="scale")
            assert s_metrics.get("rss_max_mb") == 120.5 and isinstance(s_hits, list)

            # run_fuzz_matrix runs parallel fixtures + replays & shrinks hard hits
            with mock.patch.object(bughunt.sys, "platform", "darwin"), \
                 mock.patch.object(bughunt.uitest, "build_test_binary", return_value=Path("/tmp/fake-bin")):
                m_hits, m_metrics = bughunt.run_fuzz_matrix(
                    fixtures=("default", "empty"), seed=1, steps=8, soak_secs=0, workers=2, run_dir=run_dir,
                )
                repro_js = [h for h in m_hits if h["oracle"] == "js_error" and h["reproducible"]]
                assert repro_js and repro_js[0]["trace_path"] is not None
                assert "fuzz" in m_metrics

        # tmux leak helper detects surviving session
        with mock.patch.object(bughunt.subprocess, "run", side_effect=[
            subprocess.CompletedProcess([], 0, stdout="0: 1 windows\n", stderr=""),
            subprocess.CompletedProcess([], 0, stdout="", stderr=""),
        ]):
            leaks = bughunt._check_tmux_leak("gl-leak-sock", "default")
            assert len(leaks) == 1 and leaks[0]["oracle"] == "process_leak"
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


def test_agent_llm_vm_and_patcher_pipeline(signed_in_agents):
    run_dir = Path(tempfile.mkdtemp(prefix="gl-agent-test-"))
    try:
        # Agent fallback on rate limit: claude hits usage limit -> falls back to codex
        with mock.patch.object(bughunt.harness, "argv", side_effect=lambda eng, p, stream=False: ([eng], p)), \
             mock.patch.object(bughunt.subprocess, "run", side_effect=[
                 subprocess.CompletedProcess([], 1, stdout="You've hit your usage limit", stderr=""),
                 subprocess.CompletedProcess([], 0, stdout='```bughunt-json\n[{"title":"Reg","oracle":"commit_regression","summary":"Broken","files":["app/dashboard.html"],"reproducible":true}]\n```', stderr=""),
             ]):
            out, rc, eng = bughunt.run_agent_with_fallback("hi", cwd=ROOT, agents=["claude", "codex"])
            assert rc == 0 and eng == "codex" and "bughunt-json" in out

        # LLM explorer parses structured findings, downgrading unverified self-attested reproducible=True to False
        with mock.patch.object(bughunt.sys, "platform", "darwin"), \
             mock.patch.object(bughunt, "run_agent_with_fallback", return_value=(
                 '```bughunt-json\n[{"title":"Broken tab","oracle":"commit_regression","summary":"Tab blank","files":["app/terminal.html"],"reproducible":true}]\n```',
                 0, "claude",
             )):
            llm_hits = bughunt.run_llm_explorer(ROOT, [{"sha": "abc", "subject": "ui", "files": ["app/terminal.html"]}], {"app/terminal.html"}, run_dir)
            assert len(llm_hits) == 1 and llm_hits[0]["reproducible"] is False and llm_hits[0]["auto_pr"] is False

        # Tier-2 VM HID failure becomes finding
        with mock.patch.object(bughunt.sys, "platform", "darwin"), \
             mock.patch.object(bughunt.shutil, "which", return_value="/opt/homebrew/bin/tart"), \
             mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, stdout="hid fail", stderr="")):
            vm_hits = bughunt.run_vm_hid(ROOT, run_dir)
            assert len(vm_hits) == 1 and vm_hits[0]["oracle"] == "baseline_regression"

        # patch_and_open_draft_pr full happy path (mocked git/gh/agent/verify)
        finding = bughunt.make_finding(
            oracle="js_error", track="fuzz", fixture="default",
            title="Null deref in dashboard", summary="TypeError: null", where="app/dashboard.html", reproducible=True,
        )

        def fake_subproc(cmd, **_kw):
            if cmd[0] == "git" and "rev-list" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr="")
            if cmd[0] == "git" and "status" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[0] == "gh" and cmd[1:3] == ["label", "create"]:
                # No rights to create labels: the labelled retry fails again and the PR opens unlabelled.
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 403: Resource not accessible by personal access token")
            if cmd[0] == "gh" and "--label" in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=LABEL_NOT_FOUND)
            if cmd[0] == "gh":
                return subprocess.CompletedProcess(cmd, 0, stdout="https://github.com/acme/gl/pull/99\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(bughunt, "bq", None), \
             mock.patch.object(bughunt.subprocess, "run", side_effect=fake_subproc) as m_run, \
             mock.patch.object(bughunt, "run_agent_with_fallback", return_value=("fixed", 0, "claude")), \
             mock.patch.object(bughunt, "verify_patch_worktree", return_value=(True, "ruff: PASS\ntest-py: PASS")), \
             mock.patch.object(bughunt, "_gh_repo_args", return_value=["-R", "acme/gl"]):
            res = bughunt.patch_and_open_draft_pr(finding, repo_dir=ROOT, base_ref="origin/main", run_dir=run_dir, dry_run=False)
            assert res["status"] == "opened" and res["pr_url"].endswith("/pull/99"), res
            creates = [c for c in m_run.call_args_list if c[0][0][:3] == ["gh", "pr", "create"]]
            assert len(creates) == 3 and "--label" not in creates[-1][0][0], creates

        # A hung `gh label create` (TimeoutExpired) must not abort the run: the unlabelled fallback still opens the PR.
        def fake_subproc_hang(cmd, **kw):
            if cmd[0] == "gh" and cmd[1:3] == ["label", "create"]:
                raise subprocess.TimeoutExpired(cmd, kw.get("timeout") or 30)
            return fake_subproc(cmd, **kw)

        with mock.patch.object(bughunt, "bq", None), \
             mock.patch.object(bughunt.subprocess, "run", side_effect=fake_subproc_hang) as m_run, \
             mock.patch.object(bughunt, "run_agent_with_fallback", return_value=("fixed", 0, "claude")), \
             mock.patch.object(bughunt, "verify_patch_worktree", return_value=(True, "ruff: PASS\ntest-py: PASS")), \
             mock.patch.object(bughunt, "_gh_repo_args", return_value=["-R", "acme/gl"]):
            res = bughunt.patch_and_open_draft_pr(finding, repo_dir=ROOT, base_ref="origin/main", run_dir=run_dir, dry_run=False)
            assert res["status"] == "opened" and res["pr_url"].endswith("/pull/99"), res
            creates = [c for c in m_run.call_args_list if c[0][0][:3] == ["gh", "pr", "create"]]
            assert len(creates) == 3 and "--label" not in creates[-1][0][0], creates

        # A missing label gets created, and the retry keeps the label so later runs can find the PR. Another run
        # creating it first ("already exists", gh's real stderr) must not drop the label either.
        for create_rc, create_err in ((0, ""), (1, 'label with name "nightly-bug-hunter" already exists; use `--force` to update its color and description')):
            gh_calls: list[list[str]] = []
            made: list[bool] = []

            def fake_subproc_label(cmd, _rc=create_rc, _err=create_err, **_kw):
                if cmd[0] == "gh":
                    gh_calls.append(cmd)
                    if cmd[1:3] == ["label", "create"]:
                        made.append(True)
                        return subprocess.CompletedProcess(cmd, _rc, stdout="", stderr=_err)
                    if "--label" in cmd and not made:
                        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=LABEL_NOT_FOUND)
                    return subprocess.CompletedProcess(cmd, 0, stdout="https://github.com/acme/gl/pull/100\n", stderr="")
                return fake_subproc(cmd)

            with mock.patch.object(bughunt, "bq", None), \
                 mock.patch.object(bughunt.subprocess, "run", side_effect=fake_subproc_label), \
                 mock.patch.object(bughunt, "run_agent_with_fallback", return_value=("fixed", 0, "claude")), \
                 mock.patch.object(bughunt, "verify_patch_worktree", return_value=(True, "ruff: PASS\ntest-py: PASS")), \
                 mock.patch.object(bughunt, "_gh_repo_args", return_value=["-R", "acme/gl"]):
                res = bughunt.patch_and_open_draft_pr(finding, repo_dir=ROOT, base_ref="origin/main", run_dir=run_dir, dry_run=False)
                assert res["status"] == "opened" and res["pr_url"].endswith("/pull/100"), res
                creates = [c for c in gh_calls if c[1:3] == ["pr", "create"]]
                assert made and len(creates) == 2 and "--label" in creates[-1], gh_calls
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


def test_remote_schedule_run_nightly_and_cli():
    # Remote install checks Darwin and delegates over SSH
    with mock.patch.object(bughunt, "_ssh_exec", side_effect=[
        subprocess.CompletedProcess([], 0, stdout="Linux\n", stderr=""),
    ]):
        assert bughunt.install_schedule(host="linux-box") == 1

    with mock.patch.object(bughunt, "_ssh_exec", side_effect=[
        subprocess.CompletedProcess([], 0, stdout="Darwin\n", stderr=""),
        subprocess.CompletedProcess([], 0, stdout="installed\n", stderr=""),
    ]) as ssh_m:
        assert bughunt.install_schedule(host="mac-mini", repo="~/greenlight", hour=3, minute=0, max_prs=2, with_vm=True) == 0
        assert "cd ~/greenlight && python3 scripts/bughunt.py install --host local --hour 3 --minute 0 --max-prs 2 --with-vm" in ssh_m.call_args_list[1][0][1]

    with mock.patch.object(bughunt, "_ssh_exec", return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as ssh_r:
        assert bughunt.run_remote("mac-mini", repo="~/greenlight", extra_args=["--dry-run"]) == 0
        assert "caffeinate -dimsu python3 scripts/bughunt.py run --dry-run" in ssh_r.call_args[0][1]
        assert 'export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"' in ssh_r.call_args[0][1]
        assert bughunt.show_status(host="mac-mini", repo="~/greenlight") == 0

    # Local status + full run_nightly dry-run with mocked tracks
    bughunt.append_perf_history({"ts": 1, "date": "2026-11-21", "findings": 0, "prs_opened": 0, "soak": {"rss_max_mb": 120, "rpc_p95_ms": 5}})
    assert bughunt.show_status() == 0

    bad_args = argparse.Namespace(fixtures="not_a_fixture")
    assert bughunt.run_nightly(bad_args) == 2

    with mock.patch.object(bughunt, "run_baseline", return_value=[]), \
         mock.patch.object(bughunt, "run_fuzz_matrix", return_value=([], {"soak": {}})), \
         mock.patch.object(bughunt, "run_llm_explorer", return_value=[]), \
         mock.patch.object(bughunt, "fetch_open_pr_fingerprints", return_value=set()), \
         mock.patch.object(bughunt.sys, "argv", ["bughunt.py", "run", "--skip-sanitizer", "--skip-diff-fuzz", "--dry-run", "--base", "HEAD", "--fixtures", "default"]):
        assert bughunt.main() == 0


def test_socket_eof_crash_excerpt_and_settle():
    # 1. uitest.rpc raises ConnectionResetError (subclass of OSError) on EOF or malformed JSON
    import socket as _socket

    tmp = Path(tempfile.mkdtemp(prefix="gl-sock-eof-"))
    try:
        sock_p = tmp / "eof.sock"
        srv = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        srv.bind(str(sock_p))
        srv.listen(1)
        import threading

        def accept_and_close():
            conn, _ = srv.accept()
            conn.recv(1024)
            conn.close()

        t = threading.Thread(target=accept_and_close, daemon=True)
        t.start()
        try:
            uitest.rpc(sock_p, {"cmd": "ping"}, timeout=2.0)
            raise AssertionError("expected ConnectionResetError on EOF")
        except ConnectionResetError:
            pass
        finally:
            t.join(timeout=2)
            srv.close()

        # Malformed JSON from socket also raises ConnectionResetError
        sock_bad = tmp / "bad.sock"
        srv2 = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        srv2.bind(str(sock_bad))
        srv2.listen(1)

        def accept_and_garbage():
            conn, _ = srv2.accept()
            conn.recv(1024)
            conn.sendall(b"{not-json\n")
            conn.close()

        t2 = threading.Thread(target=accept_and_garbage, daemon=True)
        t2.start()
        try:
            uitest.rpc(sock_bad, {"cmd": "ping"}, timeout=2.0)
            raise AssertionError("expected ConnectionResetError on malformed JSON")
        except ConnectionResetError:
            pass
        finally:
            t2.join(timeout=2)
            srv2.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 2. Mid-RPC socket EOF during replay_trace still records a reproducible crash once process exits
    class _CrashMidRpcSession(_FakeSession):
        def action(self, name, **kwargs):
            self._alive = False
            self.proc.returncode = -6
            raise ConnectionResetError("EOF from --uitest socket")

    with mock.patch.object(bughunt.uitest, "UITestSession", side_effect=lambda **_k: _CrashMidRpcSession()), \
         mock.patch.object(bughunt.time, "sleep", return_value=None):
        ok, hits = bughunt.replay_trace(
            [{"seq": 0, "op": "action", "args": {"name": "sendChat", "text": "hi"}}],
            fixture="default",
            target_oracle="crash",
        )
        assert ok and len(hits) == 1 and hits[0]["oracle"] == "crash", (ok, hits)

    # 2b. _settle_if_exiting + _check_session_oracles mid-state() crash vs live hang
    with _FakeSession(alive=True) as dying:
        def die_on_wait(timeout=None):
            dying._alive = False
            dying.proc.returncode = -11

        dying.proc.wait.side_effect = die_on_wait
        dying.state = mock.Mock(side_effect=ConnectionResetError("EOF"))
        hits_d, _ = bughunt._check_session_oracles(dying, "default", "fuzz", set())
        assert len(hits_d) == 1 and hits_d[0]["oracle"] == "crash", hits_d

    with _FakeSession(alive=True) as hung:
        hung.state = mock.Mock(side_effect=TimeoutError("rpc timeout"))
        hits_h, _ = bughunt._check_session_oracles(hung, "default", "fuzz", set())
        assert len(hits_h) == 1 and hits_h[0]["oracle"] == "hang", hits_h

    # 3. _extract_crash_excerpt preserves exception header + top frames (Core.notify), and head+tail fallback
    long_log = (
        ("startup log line\n" * 80)
        + "*** Terminating app due to uncaught exception 'NSInternalInconsistencyException', reason: 'bundleProxy nil'\n"
        + "*** First throw call stack:\n(\n"
        + "  0 CoreFoundation 0x1\n  1 Greenlight Core.notify +1972\n"
        + "".join(f"  {i} AppKit boilerplate frame 0x{i:08x}\n" for i in range(2, 90))
        + ")\nlibc++abi: terminating due to uncaught exception of type NSException\n"
    )
    excerpt = bughunt._extract_crash_excerpt(long_log, max_chars=2000)
    assert "NSInternalInconsistencyException" in excerpt, excerpt[:300]
    assert "Core.notify" in excerpt, excerpt[:500]
    assert "libc++abi:" in excerpt, excerpt[-300:]
    plain_long = "HEAD_MARKER " + ("x" * 4000) + " TAIL_MARKER"
    plain_ex = bughunt._extract_crash_excerpt(plain_long, max_chars=2000)
    assert "HEAD_MARKER" in plain_ex and "TAIL_MARKER" in plain_ex and "[truncated]" in plain_ex

    # 4. _reap_session_processes terminates both process group and detached descendants cleanly
    reap_dir = Path("/tmp/gl-uitest-reap1234-test")
    with mock.patch.object(uitest, "_find_session_pids", side_effect=[{50001}, {50001}, set()]), \
         mock.patch.object(uitest.os, "killpg", side_effect=[None, ProcessLookupError(), ProcessLookupError()]) as m_kpg, \
         mock.patch.object(uitest.os, "kill") as m_kill, \
         mock.patch.object(uitest.time, "sleep", return_value=None):
        uitest._reap_session_processes(reap_dir, pgid=50000)
        assert m_kpg.call_count >= 1 and m_kill.call_count >= 1

    # Fallback SIGKILL path when group/pids survive past deadline
    t_vals = iter([0.0, 1.0])
    with mock.patch.object(uitest, "_find_session_pids", return_value={50002}), \
         mock.patch.object(uitest.os, "killpg") as m_kpg2, \
         mock.patch.object(uitest.os, "kill") as m_kill2, \
         mock.patch.object(uitest.time, "monotonic", side_effect=lambda: next(t_vals, 2.0)), \
         mock.patch.object(uitest.time, "sleep", return_value=None):
        uitest._reap_session_processes(reap_dir, pgid=50000)
        assert m_kpg2.call_count == 2 and m_kill2.call_count == 2


def test_uv_no_project_chaos_filter_and_commit_overlap():
    # _python_cmd must pass --no-project when uv is installed so Track 0 never writes uv.lock
    with mock.patch.object(bughunt.shutil, "which", return_value="/opt/homebrew/bin/uv"):
        assert bughunt._python_cmd() == ["uv", "run", "--no-project", "python"]
    with mock.patch.object(bughunt.shutil, "which", return_value=None):
        assert bughunt._python_cmd() == [sys.executable]

    # Chaos fixture ignores expected forge 429 rate_limit RuntimeError in dash/greenlight, but keeps real bugs & non-chaos errors
    tmp = Path(tempfile.mkdtemp(prefix="gl-chaos-diag-"))
    try:
        (tmp / "diag").mkdir()
        (tmp / "diag" / "events.jsonl").write_text(
            json.dumps({
                "kind": "dash_error", "comp": "dash", "err": "RuntimeError", "msg_class": "rate_limit",
                "where": ["dash.py:610:snapshot", "greenlight.py:136:_run"],
            }) + "\n"
            + json.dumps({
                "kind": "uncaught", "comp": "greenlight", "err": "RuntimeError", "msg_class": "rate_limit",
                "where": ["greenlight.py:1147:scan", "greenlight.py:136:_run"],
            }) + "\n"
            + json.dumps({
                "kind": "dash_error", "comp": "dash", "err": "KeyError", "msg_class": "other",
                "where": ["dash.py:620:snapshot"],
            }) + "\n"
        )
        chaos_hits = bughunt._read_isolated_diag_errors(tmp, fixture="chaos")
        assert len(chaos_hits) == 1 and "KeyError" in chaos_hits[0]["summary"], chaos_hits
        default_hits = bughunt._read_isolated_diag_errors(tmp, fixture="default")
        assert len(default_hits) == 3, default_hits
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # _find_session_pids matches descendants referencing gl-uitest-* root and skips current/non-uitest dirs
    fake_ps = (
        f"  {os.getpid()}     1 python3 test_bughunt.py /tmp/gl-uitest-abc12345-xyz\n"
        "  50001     1 /bin/sh -c GREENLIGHT_HOME=/tmp/gl-uitest-abc12345-xyz/home python3 scripts/chat.py\n"
        "  50002 50001 python3 scripts/chat.py\n"
        "  50003     1 /bin/sh -c echo unrelated\n"
    )
    with mock.patch.object(uitest.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=fake_ps, stderr="")):
        assert uitest._find_session_pids(Path("/tmp/gl-uitest-abc12345-xyz")) == {50001, 50002}
        assert uitest._find_session_pids(Path("/tmp/not-uitest-dir")) == set()

    # Track B recent_commit_overlap must NOT be set unconditionally just because commits exist
    run_dir = Path(tempfile.mkdtemp(prefix="gl-overlap-test-"))
    try:
        payload = json.dumps({
            "status": "ok",
            "uitest_started": True,
            "checks_run": 5,
            "fixtures_tested": ["default"],
            "findings": [
                {"title": "Unrelated visual", "oracle": "visual_issue", "summary": "Off by 2px",
                 "where": "app/stage.html", "files": ["app/stage.html"], "reproducible": True},
                {"title": "Touched file", "oracle": "js_error", "summary": "TypeError",
                 "where": "app/dashboard.html", "files": ["app/dashboard.html"], "reproducible": True},
            ],
        })
        with mock.patch.object(bughunt.sys, "platform", "darwin"), \
             mock.patch.object(bughunt, "run_agent_with_fallback", return_value=(f"```bughunt-json\n{payload}\n```", 0, "claude")):
            st: dict = {}
            hits = bughunt.run_llm_explorer(
                ROOT,
                [{"sha": "abc", "subject": "dash", "files": ["app/dashboard.html"]}],
                {"app/dashboard.html"},
                run_dir,
                status_out=st,
            )
            assert st["status"] == "ok" and st["checks_run"] == 5, st
            by_oracle = {h["oracle"]: h for h in hits}
            assert by_oracle["visual_issue"]["recent_commit_overlap"] is False
            assert by_oracle["js_error"]["recent_commit_overlap"] is True
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


def test_track_b_blocked_detection_permissions_and_report():
    # Scoped permissions added for claude in safe mode; explore always disallows Edit/Write
    with mock.patch.object(bughunt.harness, "conf", return_value={}):
        exp_cmd = bughunt._augment_agent_cmd("claude", ["claude", "-p"], mode="explore", add_dirs=[Path("/tmp/shots")])
        assert "--allowedTools" in exp_cmd and "--disallowedTools" in exp_cmd and "--add-dir" in exp_cmd, exp_cmd
        pat_cmd = bughunt._augment_agent_cmd("claude", ["claude", "-p"], mode="patch")
        assert "--allowedTools" in pat_cmd and "--disallowedTools" not in pat_cmd, pat_cmd
    with mock.patch.object(bughunt.harness, "conf", return_value={"bypass": True}):
        byp_cmd = bughunt._augment_agent_cmd("claude", ["claude", "-p"], mode="explore")
        assert "--disallowedTools" in byp_cmd and "--allowedTools" not in byp_cmd, byp_cmd

    # Blocked / false-green detection across all failure modes
    run_dir = Path(tempfile.mkdtemp(prefix="gl-blocked-test-"))
    try:
        # 1. Legacy [] with permission denial prose -> blocked
        denied_out = "Every Bash command was denied. Nothing ran, so this is not a clean result.\n```bughunt-json\n[]\n```"
        st1: dict = {}
        with mock.patch.object(bughunt.sys, "platform", "darwin"), \
             mock.patch.object(bughunt, "run_agent_with_fallback", return_value=(denied_out, 0, "claude")):
            bughunt.run_llm_explorer(ROOT, [], set(), run_dir, status_out=st1)
            assert st1["status"] == "blocked", st1

        # 2. Structured envelope with checks_run=0 -> blocked
        zero_out = '```bughunt-json\n{"status":"ok","uitest_started":false,"checks_run":0,"findings":[]}\n```'
        st2: dict = {}
        with mock.patch.object(bughunt.sys, "platform", "darwin"), \
             mock.patch.object(bughunt, "run_agent_with_fallback", return_value=(zero_out, 0, "claude")):
            bughunt.run_llm_explorer(ROOT, [], set(), run_dir, status_out=st2)
            assert st2["status"] == "blocked", st2

        # 3. Missing bughunt-json block -> error
        st3: dict = {}
        with mock.patch.object(bughunt.sys, "platform", "darwin"), \
             mock.patch.object(bughunt, "run_agent_with_fallback", return_value=("plain text only", 0, "claude")):
            bughunt.run_llm_explorer(ROOT, [], set(), run_dir, status_out=st3)
            assert st3["status"] == "error", st3

        # 4. Report MUST NOT claim clean run when a track is blocked, and must show "15 of 25 recent commits"
        commits = [{"sha": f"c{i:02d}", "subject": f"msg {i}", "files": ["README.md"]} for i in range(25)]
        rp = bughunt.write_report(
            run_dir, [], [], {}, commits, max_prs=2,
            track_status={"baseline": {"status": "ok", "detail": "2s"}, "llm_diff": {"status": "blocked", "detail": "denied"}},
            commits_inspected=15,
        )
        txt = rp.read_text()
        assert "Clean run" not in txt, txt
        assert "15 of 25 recent commits" in txt, txt
        assert "## Track Status" in txt and "`blocked`" in txt, txt
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


def test_verification_gates_and_nightly_fault_isolation():
    # _verification_gates adds test-js & test-ui for app/ edits, omits for scripts-only edits
    with mock.patch.object(bughunt.shutil, "which", return_value="/usr/bin/ruff"), \
         mock.patch.object(bughunt, "_has_playwright", return_value=True), \
         mock.patch.object(bughunt.sys, "platform", "darwin"):
        py_only = [g[0] for g in bughunt._verification_gates(["scripts/dash.py", "tests/test_dash.py"])]
        assert "test-js" not in py_only and "test-ui" not in py_only, py_only
        release_cmd = next(cmd for name, cmd, _ in bughunt._verification_gates([]) if name == "test_release")
        assert release_cmd[-1] == "tests/test_release.py" and "pytest" not in release_cmd, release_cmd  # offline: no PyPI fetch
        release = subprocess.run([sys.executable, "-S", "tests/test_release.py"], capture_output=True, text=True, cwd=ROOT)  # proves it runs without pytest
        assert release.returncode == 0, release.stderr
        app_html = [g[0] for g in bughunt._verification_gates(["app/dashboard.html", "tests/test_dashboard.cjs"])]
        assert "test-js" in app_html and "test-ui" in app_html, app_html
        app_swift = [g[0] for g in bughunt._verification_gates(["app/Sources/Core.swift", "tests/test_uitest.py"])]
        assert "test-js" in app_swift and "test-ui" in app_swift, app_swift

    # run_nightly still writes report.md when one track raises an unexpected exception
    with mock.patch.object(bughunt, "run_baseline", side_effect=RuntimeError("boom baseline")), \
         mock.patch.object(bughunt, "run_fuzz_matrix", return_value=([], {"soak": {}})), \
         mock.patch.object(bughunt, "run_llm_explorer", return_value=[]), \
         mock.patch.object(bughunt, "fetch_open_pr_fingerprints", return_value=set()), \
         mock.patch.object(bughunt.sys, "argv", ["bughunt.py", "run", "--skip-sanitizer", "--skip-diff-fuzz", "--dry-run", "--base", "HEAD", "--fixtures", "default"]):
        assert bughunt.main() == 0
        latest = (bughunt.bughunt_home() / "latest.md").read_text()
        assert "`baseline`:** `error`" in latest and "Clean run" not in latest, latest


def test_upgrades_pull_playwright_stub_backend_fuzz_and_flows():
    import datetime as _dt
    import dash as _dash

    # 1. --pull & NODE_PATH in launchd plist + _pull_repo_if_clean branches
    xml = bughunt.build_launchd_plist(ROOT, hour=2, minute=30, max_prs=1, node_path="/opt/pw/node_modules")
    pl = plistlib.loads(xml.encode())
    assert "--pull" in pl["ProgramArguments"]
    assert pl["EnvironmentVariables"]["NODE_PATH"] == "/opt/pw/node_modules"

    assert bughunt._pull_repo_if_clean(ROOT, "HEAD") == "skip_head"
    with mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="feature\n", stderr="")):
        assert bughunt._pull_repo_if_clean(ROOT, "origin/main") == "skip_branch"
    with mock.patch.object(bughunt.subprocess, "run", side_effect=[
        subprocess.CompletedProcess([], 0, stdout="main\n", stderr=""),
        subprocess.CompletedProcess([], 0, stdout=" M dirty.py\n", stderr=""),
    ]):
        assert bughunt._pull_repo_if_clean(ROOT, "origin/main") == "skip_dirty"
    with mock.patch.object(bughunt.subprocess, "run", side_effect=[
        subprocess.CompletedProcess([], 0, stdout="main\n", stderr=""),
        subprocess.CompletedProcess([], 0, stdout="", stderr=""),
        subprocess.CompletedProcess([], 0, stdout="Already up to date.\n", stderr=""),
    ]):
        assert bughunt._pull_repo_if_clean(ROOT, "origin/main") == "pulled"
    with mock.patch.object(bughunt.subprocess, "run", side_effect=OSError("no git")):
        assert bughunt._pull_repo_if_clean(ROOT, "origin/main") == "pull_failed"

    # 2. Scripted UI flows detect stuck spinners + narrow layout issues cleanly
    class _StuckSpinnerSession(_FakeSession):
        def eval(self, target, js, record=True):
            if "ui.snap.pucks[0]" in js:
                return {"ok": True, "result": "fix-auth"}
            if "ui.page.loading" in js:
                return {"ok": True, "result": ["workspace page still loading"]}
            return super().eval(target, js, record=record)

    t_seq = iter([0.0, 10.0])
    with _StuckSpinnerSession(layout_issues=["empty state clipped under #dock"]) as sess, \
         mock.patch.object(bughunt.time, "monotonic", side_effect=lambda: next(t_seq, 20.0)), \
         mock.patch.object(bughunt.time, "sleep", return_value=None):
        s_hits = bughunt._run_scripted_flows(sess, "default", set(), None)
        oracles = {h["oracle"] for h in s_hits}
        assert "hang" in oracles and "layout_issue" in oracles, s_hits

    # 3. Mode-aware offline claude stub handles stream-json, Insights JSON, ask_user array, and suggest plain text
    tmp_stub = Path(tempfile.mkdtemp(prefix="gl-stub-mode-"))
    try:
        uitest._install_stub_harnesses(tmp_stub)
        cl = str(tmp_stub / "claude")
        p_stream = subprocess.run([cl, "-p", "--output-format", "stream-json"], input="hi", capture_output=True, text=True, check=True)
        lines = [json.loads(ln) for ln in p_stream.stdout.splitlines() if ln.strip()]
        assert len(lines) == 2 and lines[1]["type"] == "result", lines

        p_design = subprocess.run([cl, "-p"], input="Return ONLY JSON for Insights", capture_output=True, text=True, check=True)
        lay = _dash.validate(json.loads(p_design.stdout))
        assert len(lay["tiles"]) == 1 and lay["tiles"][0]["widget"] == "note", lay

        p_ask = subprocess.run([cl, "-p"], input="Return ONLY a JSON array of strings", capture_output=True, text=True, check=True)
        opts = json.loads(p_ask.stdout)
        assert isinstance(opts, list) and len(opts) == 2, opts

        p_sug = subprocess.run([cl, "-p"], input="Write the ONE prompt", capture_output=True, text=True, check=True)
        lbl, body = _dash.split_label(p_sug.stdout)
        assert lbl == "Check workspace" and "tests" in body, (lbl, body)
    finally:
        shutil.rmtree(tmp_stub, ignore_errors=True)

    # 4. Deterministic backend parser/validator fuzzer passes cleanly on real parsers & reports exceptions
    with mock.patch.dict(sys.modules, {"fuzz_backend": None}):
        assert bughunt.run_backend_fuzz(seed=42) == []

    def boom(_x):
        raise ValueError("bad parser state")

    with mock.patch.dict(sys.modules, {"fuzz_backend": None}), \
         mock.patch.object(bughunt, "_backend_fuzz_cases", return_value=[("dash.py:validate", boom, ({},))]):
        bf_hits = bughunt.run_backend_fuzz(seed=1)
        assert len(bf_hits) == 1 and bf_hits[0]["oracle"] == "python_exception" and bf_hits[0]["reproducible"] is True

    # 5. Track B memory (open PR titles), rotating daily focus, and compact diff stat
    with mock.patch.object(bughunt.shutil, "which", return_value="/usr/bin/gh"), \
         mock.patch.object(bughunt, "_gh_repo_args", return_value=["-R", "acme/gl"]), \
         mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess(
             [], 0, stdout=json.dumps([{"title": "[Nightly Bug Hunt] Existing issue"}]), stderr="",
         )):
        titles = bughunt.fetch_open_pr_titles(ROOT)
        assert titles == ["[Nightly Bug Hunt] Existing issue"]

    with mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="abc1234 fix\n a.py | 2 +-\n", stderr="")):
        ds = bughunt._get_recent_diff_stat(ROOT, [{"sha": "abc1234", "subject": "fix", "files": ["a.py"]}])
        assert "abc1234 fix" in ds

    f_d1 = bughunt._daily_llm_focus(_dt.date(2026, 11, 22))
    f_d2 = bughunt._daily_llm_focus(_dt.date(2026, 11, 23))
    assert f_d1 != f_d2
    prompt = bughunt._build_llm_explorer_prompt("- abc fix", Path("/tmp/s"), diff_stat=ds, known_titles=titles, focus_area=f_d1)
    assert "Recent diff summary" in prompt and "Already tracked open bug-hunter PRs" in prompt and f_d1 in prompt

    # 6. Playwright NODE_PATH auto-detection + WebKit browser probe + baseline inclusion
    pw_tmp = Path(tempfile.mkdtemp(prefix="gl-pw-detect-"))
    try:
        (pw_tmp / "node_modules" / "playwright-core").mkdir(parents=True)
        with mock.patch.dict(os.environ, {"NODE_PATH": ""}, clear=False), \
             mock.patch.object(bughunt.shutil, "which", return_value="/usr/local/bin/node"):
            detected = bughunt._detect_playwright_node_path(pw_tmp)
            assert detected == str(pw_tmp / "node_modules"), detected
            env_map = bughunt._playwright_env(pw_tmp)
            assert env_map["NODE_PATH"] == str(pw_tmp / "node_modules")
        assert bughunt._has_playwright_browser("firefox", pw_tmp) is False
        with mock.patch.object(bughunt.shutil, "which", return_value="/usr/local/bin/node"), \
             mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")):
            assert bughunt._has_playwright_browser("webkit", pw_tmp) is True
        seen_cmds = []
        with mock.patch.object(bughunt, "_has_playwright", return_value=True), \
             mock.patch.object(bughunt, "_has_playwright_browser", return_value=True), \
             mock.patch.object(bughunt.sys, "platform", "darwin"), \
             mock.patch.object(bughunt.shutil, "which", return_value="/usr/bin/ruff"), \
             mock.patch.object(bughunt.subprocess, "run", side_effect=lambda cmd, **_k: (seen_cmds.append(cmd), subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""))[1]):
            assert bughunt.run_baseline(ROOT) == []
            assert ["make", "test-js"] in seen_cmds and ["make", "test-webkit"] in seen_cmds, seen_cmds
    finally:
        shutil.rmtree(pw_tmp, ignore_errors=True)


def test_sec7_and_infra_hardening_regressions(tmp_path):
    # SEC-7: _ssh_exec rejects leading-dash host and inserts -- before host
    for bad_host in ("", "-oProxyCommand=evil", "--bad"):
        try:
            bughunt._ssh_exec(bad_host, "true")
        except ValueError:
            pass
        else:
            raise AssertionError(f"_ssh_exec accepted unsafe host: {bad_host!r}")
    with mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess(["ssh"], 0, stdout="", stderr="")) as m_ssh:
        bughunt._ssh_exec("macmini", "uname -s")
    cmd = m_ssh.call_args.args[0]
    assert cmd[cmd.index("--") + 1] == "macmini"

    # SEC-7: _pull_repo_if_clean rejects leading-dash branch and passes -- + refs/heads/<branch>
    assert bughunt._pull_repo_if_clean(tmp_path, "origin/--upload-pack=evil") == "pull_failed"
    with mock.patch.object(bughunt.subprocess, "run", side_effect=[
        subprocess.CompletedProcess([], 0, stdout="main\n", stderr=""),
        subprocess.CompletedProcess([], 0, stdout="", stderr=""),
        subprocess.CompletedProcess([], 0, stdout="", stderr=""),
    ]) as m_pull:
        assert bughunt._pull_repo_if_clean(tmp_path, "origin/main") == "pulled"
    assert m_pull.call_args_list[-1].args[0][-3:] == ["--", "origin", "refs/heads/main"]

    # BUG-INFRA-7: _acquire_pid_lock reclaims pid <= 0 / corrupt / dead, treats PermissionError as active
    lock = tmp_path / "run.pid"
    for bad_pid in ("0", "-1", "corrupt"):
        lock.write_text(bad_pid)
        assert bughunt._acquire_pid_lock(lock) is True
        assert int(lock.read_text()) == os.getpid()
        lock.unlink()
    lock.write_text("424242")
    with mock.patch.object(bughunt.os, "kill", side_effect=PermissionError("EPERM")):
        assert bughunt._acquire_pid_lock(lock) is False
    assert lock.exists()
    with mock.patch.object(bughunt.os, "kill", side_effect=ProcessLookupError("ESRCH")):
        assert bughunt._acquire_pid_lock(lock) is True
    lock.unlink()

    # BUG-INFRA-8: remote install_schedule passes --host local so remote GREENLIGHT_HOST never recurses
    ssh_cmds = []
    def fake_ssh(host, remote_cmd, stream=False):
        ssh_cmds.append((host, remote_cmd, stream))
        return subprocess.CompletedProcess(["ssh"], 0, stdout="Darwin\n", stderr="")
    with mock.patch.object(bughunt, "_ssh_exec", side_effect=fake_ssh):
        assert bughunt.install_schedule(host="macmini", repo="~/gl", hour=3, minute=15, max_prs=1) == 0
    assert "--host local" in ssh_cmds[1][1]

    # BUG-INFRA-9: git add -A failure in patch_and_open_draft_pr sets status="failed" instead of crashing
    finding = bughunt.make_finding(
        oracle="js_error", track="fuzz", fixture="default",
        title="Sample error", summary="boom", details="stack", where="app/dashboard.html", reproducible=True,
    )
    finding["priority"] = 90
    def fake_patch_run(cmd, **kw):
        if "worktree" in cmd and "add" in cmd:
            Path(cmd[-2]).mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "status" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=" M a.py\n", stderr="")
        if "add" in cmd and "--" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="index.lock exists")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    with (
        mock.patch.object(bughunt.subprocess, "run", side_effect=fake_patch_run),
        mock.patch.object(bughunt, "run_agent_with_fallback", return_value=("ok", 0, "claude")),
    ):
        res = bughunt.patch_and_open_draft_pr(finding, repo_dir=tmp_path, base_ref="HEAD", run_dir=tmp_path, dry_run=False)
    assert res["status"] == "failed" and "git add failed" in res["note"]

    # BUG-INFRA-9 + SEC-7: run_nightly suppresses git fetch TimeoutExpired and skips leading-dash base branch
    with (
        mock.patch.object(bughunt.subprocess, "run", side_effect=subprocess.TimeoutExpired(["git"], 30)),
        mock.patch.object(bughunt, "run_baseline", return_value=[]),
        mock.patch.object(bughunt, "run_backend_fuzz", return_value=[]),
        mock.patch.object(bughunt, "run_fuzz_matrix", return_value=([], {})),
        mock.patch.object(bughunt, "run_llm_explorer", return_value=[]),
        mock.patch.object(bughunt, "fetch_open_pr_fingerprints", return_value=set()),
        mock.patch.object(bughunt, "get_recent_commits", return_value=([], set())),
        mock.patch.object(bughunt.sys, "argv", ["bughunt.py", "run", "--skip-sanitizer", "--skip-diff-fuzz", "--dry-run", "--skip-llm", "--base", "origin/main", "--fixtures", "default"]),
    ):
        assert bughunt.main() == 0

    # Real local git repo: rev-parse --verify refs/remotes/origin/main^{commit} succeeds so base_ref stays origin/main (not HEAD)
    g = tmp_path / "real_git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(g / "origin.git")], check=True)
    subprocess.run(["git", "clone", "-q", str(g / "origin.git"), str(g / "repo")], check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init"], cwd=g / "repo", check=True)
    subprocess.run(["git", "push", "-q", "origin", "HEAD:refs/heads/main"], cwd=g / "repo", check=True)
    seen_pull_bases: list[str] = []
    with (
        mock.patch.object(bughunt, "ROOT", g / "repo"),
        mock.patch.object(bughunt, "_pull_repo_if_clean", side_effect=lambda _r, b: seen_pull_bases.append(b) or "ok"),
        mock.patch.object(bughunt, "run_baseline", return_value=[]),
        mock.patch.object(bughunt, "run_backend_fuzz", return_value=[]),
        mock.patch.object(bughunt, "run_fuzz_matrix", return_value=([], {})),
        mock.patch.object(bughunt, "run_llm_explorer", return_value=[]),
        mock.patch.object(bughunt, "fetch_open_pr_fingerprints", return_value=set()),
        mock.patch.object(bughunt, "get_recent_commits", return_value=([], set())),
        mock.patch.object(bughunt.sys, "argv", ["bughunt.py", "run", "--skip-sanitizer", "--skip-diff-fuzz", "--dry-run", "--skip-llm", "--pull", "--base", "origin/main", "--fixtures", "default"]),
    ):
        assert bughunt.main() == 0
    assert seen_pull_bases == ["origin/main"], seen_pull_bases

    # BUG-INFRA-10: _check_tmux_leak suppresses missing/timed-out tmux
    with mock.patch.object(bughunt.subprocess, "run", side_effect=FileNotFoundError("tmux")):
        assert bughunt._check_tmux_leak("gl-test", "default") == []
    with mock.patch.object(bughunt.subprocess, "run", side_effect=subprocess.TimeoutExpired(["tmux"], 5)):
        assert bughunt._check_tmux_leak("gl-test", "default") == []



def test_phase0_auth_fallback_codex_sandbox_and_doctor(signed_in_agents, tmp_path, capsys):
    # 1. Auth-safe fallback: logged-out claude (rc=1, "Please run /login") falls back cleanly to codex
    with mock.patch.object(bughunt.harness, "order_by_availability", side_effect=lambda c: (list(c), {})), \
         mock.patch.object(bughunt.harness, "argv", side_effect=lambda eng, p, stream=False: ([eng, "-"], p)), \
         mock.patch.object(bughunt.harness, "trust", return_value=[]), \
         mock.patch.object(bughunt.subprocess, "run", side_effect=[
             subprocess.CompletedProcess([], 1, stdout="Not logged in. Please run /login", stderr=""),
             subprocess.CompletedProcess([], 0, stdout="fixed by codex", stderr=""),
         ]):
        out, rc, eng = bughunt.run_agent_with_fallback("fix bug", cwd=tmp_path, agents=["claude", "codex"])
        assert rc == 0 and eng == "codex" and out == "fixed by codex", (out, rc, eng)

    # 2. Codex sandbox augmentation: explore & patch preserve workspace-write/bypass and pass --add-dir + tempdir & trust before '-'
    base_codex = ["codex", "exec", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox", "-"]
    with mock.patch.object(bughunt.harness, "trust", return_value=["-c", 'projects={"/w"={trust_level="trusted"}}']):
        exp_cmd = bughunt._augment_agent_cmd("codex", base_codex, mode="explore", add_dirs=[tmp_path / "shots"], cwd=tmp_path)
        assert exp_cmd[-1] == "-"
        assert "--dangerously-bypass-approvals-and-sandbox" in exp_cmd
        assert "sandbox_mode=read-only" not in exp_cmd
        assert "--add-dir" in exp_cmd and str(tmp_path / "shots") in exp_cmd and tempfile.gettempdir() in exp_cmd
        pat_cmd = bughunt._augment_agent_cmd(
            "codex", ["codex", "exec", "-c", "sandbox_mode=workspace-write", "-"],
            mode="patch", add_dirs=[tmp_path / "extra"], cwd=tmp_path,
        )
        assert pat_cmd[-1] == "-"
        assert "--add-dir" in pat_cmd and str(tmp_path / "extra") in pat_cmd
        assert tempfile.gettempdir() in pat_cmd

    # 3. doctor subcommand (local JSON + remote SSH delegation)
    with mock.patch.object(bughunt, "_check_disk_free_gb", return_value=(True, 25.0)), \
         mock.patch.object(bughunt.shutil, "which", return_value="/usr/bin/tool"), \
         mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")), \
         mock.patch.object(bughunt, "_has_playwright", return_value=True), \
         mock.patch.object(bughunt, "_has_playwright_browser", return_value=True), \
         mock.patch.object(bughunt, "_probe_agent_auth", return_value=(True, "installed+auth")):
        rc_doc = bughunt.run_doctor(as_json=True)
        assert rc_doc == 0
        data = json.loads(capsys.readouterr().out)
        assert data["ok"] is True and any(c["name"] == "agents" and c["ok"] for c in data["checks"])

    with mock.patch.object(bughunt, "_ssh_exec", return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as m_ssh:
        assert bughunt.run_doctor(host="mini", repo="~/gl", as_json=True) == 0
        assert "python3 scripts/bughunt.py doctor --json" in m_ssh.call_args[0][1]
        assert "export PATH=" in m_ssh.call_args[0][1]


def test_phase0_privacy_gate_and_prompt_echo_filter(tmp_path):
    # 1. Placeholder template findings are rejected even when rc == 0
    template_json = json.dumps({
        "status": "ok", "uitest_started": True, "checks_run": 1,
        "findings": [{
            "title": "Short bug title",
            "oracle": "commit_regression",
            "summary": "Exact observed failure or error message",
            "where": "app/dashboard.html or scripts/dash.py:123",
            "details": "Exact uitest.py commands that reproduced it and observed output",
            "reproducible": True,
        }],
    })
    ok_blk, parsed_items, _ = bughunt.parse_bughunt_result(f"```bughunt-json\n{template_json}\n```")
    assert ok_blk is True and parsed_items == [], parsed_items

    # 2. Non-zero agent exit NEVER parses echoed prompt JSON as findings
    real_json = json.dumps({
        "status": "ok", "uitest_started": True, "checks_run": 3,
        "findings": [{"title": "Real bug", "oracle": "js_error", "summary": "TypeError: x", "reproducible": True}],
    })
    st_err: dict = {}
    with mock.patch.object(bughunt.sys, "platform", "darwin"), \
         mock.patch.object(bughunt, "run_agent_with_fallback", return_value=(f"Error: login\n```bughunt-json\n{real_json}\n```", 1, "claude")):
        hits_err = bughunt.run_llm_explorer(ROOT, [], set(), tmp_path, status_out=st_err)
        assert hits_err == [] and st_err["status"] == "error", (hits_err, st_err)

    # 3. PR body strips /Users/<name> home paths and blocks push on leak.re / secret match
    finding = bughunt.make_finding(
        oracle="js_error", track="fuzz", fixture="default",
        title="Bug at /Users/alice/project/app.js",
        summary="Crash in /Users/alice/.greenlight/bughunt/runs/r1/trace.jsonl",
        where="/Users/alice/repo/app/dashboard.html",
        trace_path="/Users/alice/.greenlight/bughunt/runs/r1/traces/minimal-default-abc.jsonl",
        reproducible=True,
    )
    pushed_cmds: list[list[str]] = []
    def fake_gh(cmd, **_kw):
        pushed_cmds.append(list(cmd))
        if cmd[0] == "gh":
            return subprocess.CompletedProcess(cmd, 0, stdout="https://github.com/acme/gl/pull/1\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with mock.patch.object(bughunt.subprocess, "run", side_effect=fake_gh), \
         mock.patch.object(bughunt, "_gh_repo_args", return_value=["-R", "acme/gl"]):
        st, url, _ = bughunt._push_and_create_draft_pr(
            tmp_path, finding, "bughunt/2026-11-30-abc", bughunt._pr_replay_hint(finding),
            "trace at /Users/alice/.greenlight/tmp/foo", base_ref="HEAD",
        )
        assert st == "opened" and url.endswith("/pull/1")
        pr_call = next(c for c in pushed_cmds if c[0] == "gh")
        body_arg = pr_call[pr_call.index("--body") + 1]
        assert "/Users/alice" not in body_arg, body_arg
        assert "<run-dir>/traces/minimal-default-abc.jsonl" in body_arg, body_arg

    # leak.re blocks BEFORE git push is called
    leak_file = bughunt._greenlight_home() / "leak.re"
    leak_file.parent.mkdir(parents=True, exist_ok=True)
    leak_file.write_text("SECRET_CORP_TOKEN\n")
    try:
        bad_finding = dict(finding, summary="leaked SECRET_CORP_TOKEN here")
        with mock.patch.object(bughunt.subprocess, "run", side_effect=AssertionError("must not push when privacy blocked")):
            st_b, url_b, note_b = bughunt._push_and_create_draft_pr(
                tmp_path, bad_finding, "bughunt/2026-11-30-abc", "hint", "ok",
            )
            assert st_b == "privacy_blocked" and url_b is None and "leak.re" in note_b
    finally:
        leak_file.unlink(missing_ok=True)


def test_phase0_resource_guardrails_replay_shrink_and_ping(tmp_path):
    # 1. RAM-aware default workers
    with mock.patch.object(bughunt, "_total_ram_gb", return_value=8.0):
        assert bughunt._default_workers() == 1
    with mock.patch.object(bughunt, "_total_ram_gb", return_value=16.0):
        assert bughunt._default_workers() == 2

    # 2. Atomic slot lock acquires (meta.json compatible with tryout.py), blocks live holder, reclaims dead PID
    slot = tmp_path / "slot.lock"
    with bughunt._acquire_slot_lock(slot) as got1:
        assert got1 is True and (slot / "meta.json").is_file()
        meta = json.loads((slot / "meta.json").read_text())
        assert meta["pid"] == os.getpid() and meta["label"] == "bughunt"
        with bughunt._acquire_slot_lock(slot) as got2:
            assert got2 is False
    assert not slot.exists()
    slot.mkdir()
    (slot / "meta.json").write_text(json.dumps({"pid": 999999, "ts": 1, "label": "tryout"}))
    with mock.patch.object(state_io, "pid_alive", return_value=False), bughunt._acquire_slot_lock(slot) as got3:
        assert got3 is True
    assert not slot.exists()

    # 3. Artifact GC prunes old runs (>14d) and old gl-bughunt-wt-* (>1d) while preserving fresh ones
    old_run = tmp_path / "home" / "runs" / "2020-01-01_000000"
    new_run = tmp_path / "home" / "runs" / "2026-11-29_000000"
    old_wt = tmp_path / "tmp" / "gl-bughunt-wt-deadbeef-1"
    fresh_wt = tmp_path / "tmp" / "gl-bughunt-wt-fresh-2"
    other_dir = tmp_path / "tmp" / "unrelated-dir"
    for d in (old_run, new_run, old_wt, fresh_wt, other_dir):
        d.mkdir(parents=True)
    now_ts = 1_800_000_000.0
    os.utime(old_run, (now_ts - 20 * 86400, now_ts - 20 * 86400))
    os.utime(new_run, (now_ts - 2 * 86400, now_ts - 2 * 86400))
    os.utime(old_wt, (now_ts - 2 * 86400, now_ts - 2 * 86400))
    os.utime(fresh_wt, (now_ts - 600, now_ts - 600))
    os.utime(other_dir, (now_ts - 30 * 86400, now_ts - 30 * 86400))
    gc_res = bughunt.gc_bughunt_artifacts(home_dir=tmp_path / "home", tmp_dir=tmp_path / "tmp", now=now_ts)
    assert gc_res == {"runs_pruned": 1, "tmp_pruned": 1}, gc_res
    assert not old_run.exists() and new_run.exists()
    assert not old_wt.exists() and fresh_wt.exists() and other_dir.exists()

    # 4. replay_trace detects stuck spinner (>5s settle), ignores transient spinner, & detects layout issue
    class _SpinnerReplaySession(_FakeSession):
        def __init__(self, transient=False, **kw):
            super().__init__(**kw)
            self._transient = transient
            self._sp_calls = 0

        def eval(self, target, js, record=True):
            if "ui.page.loading" in js:
                self._sp_calls += 1
                if self._transient and self._sp_calls > 1:
                    return {"ok": True, "result": []}
                return {"ok": True, "result": ["workspace page still loading"]}
            return super().eval(target, js, record=record)

    import itertools
    clock = itertools.count(0.0, 3.0)
    with mock.patch.object(bughunt.uitest, "UITestSession", side_effect=lambda **_k: _SpinnerReplaySession(layout_issues=["horizontal overflow"])), \
         mock.patch.object(bughunt.time, "monotonic", side_effect=lambda: next(clock)), \
         mock.patch.object(bughunt.time, "sleep", return_value=None):
        ok_sp, hits_sp = bughunt.replay_trace([{"op": "action", "args": {"name": "floor", "to": "center"}}], target_oracle="hang")
        assert ok_sp is True and any(h["oracle"] == "hang" for h in hits_sp)
        ok_lay, _ = bughunt.replay_trace([{"op": "action", "args": {"name": "floor", "to": "center"}}], target_oracle="layout_issue")
        assert ok_lay is True

    clock2 = itertools.count(0.0, 0.5)
    with mock.patch.object(bughunt.uitest, "UITestSession", side_effect=lambda **_k: _SpinnerReplaySession(transient=True)), \
         mock.patch.object(bughunt.time, "monotonic", side_effect=lambda: next(clock2)), \
         mock.patch.object(bughunt.time, "sleep", return_value=None):
        ok_tr, hits_tr = bughunt.replay_trace([{"op": "action", "args": {"name": "floor", "to": "center"}}], target_oracle="hang")
        assert ok_tr is False and not any(h["oracle"] == "hang" for h in hits_tr), (ok_tr, hits_tr)

    probes: list[int] = []
    steps = [{"seq": i, "op": "action", "args": {"name": f"s{i}"}} for i in range(40)]
    def check_s3(cand):
        probes.append(len(cand))
        return any(s["args"]["name"] == "s3" for s in cand)

    minimal = bughunt._shrink_with_prefix(steps, trigger_step=3, check_fn=check_s3, max_attempts=12)
    assert probes[0] == 4 and len(minimal) == 1 and minimal[0]["args"]["name"] == "s3", (probes, minimal)

    # 5. Track A launch failure -> harness_error (not crash/auto_pr); Track B verified repro_steps confirms
    with mock.patch.object(bughunt.sys, "platform", "darwin"), \
         mock.patch.object(bughunt.uitest, "build_test_binary", return_value=Path("/tmp/b")), \
         mock.patch.object(bughunt, "fuzz_session", side_effect=RuntimeError("launch timeout")):
        h_hits, _ = bughunt.run_fuzz_matrix(fixtures=("default",), soak_secs=0, workers=1, run_dir=tmp_path)
        assert len(h_hits) == 1 and h_hits[0]["oracle"] == "harness_error" and h_hits[0]["auto_pr"] is False

    verified_payload = json.dumps({
        "status": "ok", "uitest_started": True, "checks_run": 2,
        "findings": [{
            "title": "Verified JS err", "oracle": "js_error", "summary": "TypeError: x",
            "where": "app/dashboard.html", "reproducible": True,
            "repro_steps": [{"op": "action", "args": {"name": "floor", "to": "center"}}],
        }],
    })
    observed_js = bughunt.make_finding(
        oracle="js_error", track="replay", fixture="default",
        title="Observed replay JS error", summary="TypeError: cannot read x of null", where="dashboard",
    )
    with mock.patch.object(bughunt.sys, "platform", "darwin"), \
         mock.patch.object(bughunt, "run_agent_with_fallback", return_value=(f"```bughunt-json\n{verified_payload}\n```", 0, "codex")), \
         mock.patch.object(bughunt, "replay_trace", return_value=(True, [observed_js])):
        v_hits = bughunt.run_llm_explorer(ROOT, [], set(), tmp_path)
        assert len(v_hits) == 1 and v_hits[0]["reproducible"] is True and v_hits[0]["auto_pr"] is True
        assert v_hits[0]["verify_fingerprint"] == observed_js["fingerprint"]

    # 6. Signal-only greenlight.ping(): silent on clean run, pings on opened PR or track error
    import greenlight as _gl
    with mock.patch.object(_gl, "ping") as m_ping:
        assert bughunt._notify_run_summary([], {"baseline": {"status": "ok"}}, []) is False
        assert m_ping.call_count == 0
        assert bughunt._notify_run_summary([{"status": "opened", "pr_url": "https://example.invalid/pr/7", "fingerprint": "abc"}], {}, [{}]) is True
        assert m_ping.call_count == 1
        assert "Options:" in m_ping.call_args[0][0]
        assert bughunt._notify_run_summary([], {"llm_diff": {"status": "blocked"}}, []) is True
        assert m_ping.call_count == 2


def test_phase1_red_green_staging_repair_ledger_and_peer_wiring(tmp_path):
    # 1. Explicit staging drops stray untracked artifacts and stages intended files
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@localhost"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "scripts").mkdir()
    (repo / "tests").mkdir()
    (repo / "scripts" / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (repo / "tests" / "test_calc.py").write_text("import sys\nsys.path.insert(0, '.')\nfrom scripts.calc import add\nassert add(2, 0) == 2\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo, check=True)
    base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()

    (repo / "scripts" / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (repo / "tests" / "test_calc.py").write_text("import sys\nsys.path.insert(0, '.')\nfrom scripts.calc import add\nassert add(2, 0) == 2\nassert add(2, 3) == 5\n")
    (repo / "debug.png").write_bytes(b"png")
    ok_st, staged, err_st = bughunt._stage_intended_changes(repo)
    assert ok_st and err_st == "" and "debug.png" not in staged and not (repo / "debug.png").exists(), (ok_st, staged)
    subprocess.run(["git", "commit", "-q", "-m", "fix add"], cwd=repo, check=True)

    # 2. Mechanical Red->Green: passes when test fails on base_ref and passes on HEAD
    ok_red, red_note = bughunt._verify_red_on_base(repo, ["tests/test_calc.py"], base_sha)
    assert ok_red is True and "red-on-base: PASS" in red_note, (ok_red, red_note)

    # Tautological test that already passes on base_ref MUST fail _verify_red_on_base
    (repo / "tests" / "test_noop.py").write_text("assert 1 + 1 == 2\n")
    ok_taut, taut_note = bughunt._verify_red_on_base(repo, ["tests/test_noop.py"], base_sha)
    assert ok_taut is False and "passed on" in taut_note, (ok_taut, taut_note)

    # Swift test file accepted by _is_test_file; GenuineFix catches added skips
    assert bughunt._is_test_file("app/Tests/CoreTests.swift") is True
    (repo / "tests" / "test_calc.py").write_text("import pytest\n@pytest.mark.skip\ndef test_x(): pass\n")
    subprocess.run(["git", "add", "tests/test_calc.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "weaken"], cwd=repo, check=True)
    ok_sig, sig_note = bughunt._check_tests_not_weakened(repo, base_sha)
    assert ok_sig is False and "GenuineFix" in sig_note, (ok_sig, sig_note)

    # 3. Bounded repair loop recovers from initial verify_failed + passes trace_path.parent via add_dirs + max_attempts cap
    trace_file = tmp_path / "run_traces" / "min.jsonl"
    trace_file.parent.mkdir(parents=True, exist_ok=True)
    trace_file.write_text('{"meta": true, "fixture": "default"}\n')
    finding = bughunt.make_finding(
        oracle="python_exception", track="backend_fuzz", fixture="backend",
        title="Fix calc", summary="calc wrong", where="scripts/calc.py",
        trace_path=str(trace_file), reproducible=True,
    )
    def fake_git(cmd, **_kw):
        if cmd[0] == "git" and "rev-list" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr="")
        if cmd[0] == "git" and "status" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "gh":
            return subprocess.CompletedProcess(cmd, 0, stdout="https://github.com/acme/gl/pull/42\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with mock.patch.object(bughunt, "bq", None), \
         mock.patch.object(bughunt.subprocess, "run", side_effect=fake_git), \
         mock.patch.object(bughunt, "run_agent_with_fallback", return_value=("done", 0, "codex")) as m_agent, \
         mock.patch.object(bughunt, "verify_patch_worktree", side_effect=[(False, "ruff failed"), (True, "all PASS")]), \
         mock.patch.object(bughunt, "_gh_repo_args", return_value=["-R", "acme/gl"]):
        res = bughunt.patch_and_open_draft_pr(finding, repo_dir=repo, base_ref="HEAD", run_dir=tmp_path, max_repair_rounds=2)
        assert res["status"] == "opened" and m_agent.call_count == 2, (res, m_agent.call_count)
        assert all(call.kwargs.get("add_dirs") == [trace_file.parent] for call in m_agent.call_args_list), m_agent.call_args_list

    # max_attempts defaults to max_prs + 1 (caps runaway retries)
    cands = [
        bughunt.make_finding(oracle="crash", track="fuzz", fixture="default", title=f"Bug {i}", summary=f"err {i}", reproducible=True)
        for i in range(5)
    ]
    with mock.patch.object(bughunt, "patch_and_open_draft_pr", return_value={"status": "verify_failed", "pr_url": None, "note": "fail"}) as m_p:
        outs = bughunt.open_top_draft_prs(cands, repo_dir=repo, base_ref="HEAD", run_dir=tmp_path, max_prs=2, dry_run=False)
        assert len(outs) == 3 and m_p.call_count == 3, (len(outs), m_p.call_count)

    # 4. Closed-PR suppression ledger suppresses rejected PRs for 30d, auto-unsuppresses on file change,
    #    and stays unsuppressed on subsequent syncs of the SAME old closed PR (only a newer PR re-suppresses)
    ledger_home = tmp_path / "ledger_home"
    now_ts = 1_800_000_000.0
    iso_recent = bughunt.dt.datetime.fromtimestamp(now_ts - 86400, tz=bughunt.dt.timezone.utc).isoformat()
    closed_prs = json.dumps([
        {"number": 10, "mergedAt": None, "closedAt": iso_recent, "body": "bughunt-fingerprint: deadbeef0001",
         "headRefName": "bughunt/2026-11-28-deadbeef0001", "files": [{"path": "scripts/calc.py"}]},
        {"number": 11, "mergedAt": iso_recent, "closedAt": iso_recent, "body": "bughunt-fingerprint: cafebabe0002",
         "headRefName": "bughunt/2026-11-28-cafebabe0002", "files": [{"path": "scripts/calc.py"}]},
    ])
    with mock.patch.object(bughunt.shutil, "which", return_value="/usr/bin/gh"), \
         mock.patch.object(bughunt, "_gh_repo_args", return_value=["-R", "acme/gl"]), \
         mock.patch.object(bughunt, "_git_blob_sha", return_value="blob-v1"), \
         mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=closed_prs, stderr="")):
        sup1 = bughunt.sync_closed_pr_suppressions(repo, home_dir=ledger_home, now=now_ts)
        assert sup1 == {"deadbeef0001"}, sup1  # merged PR is not suppressed
    # When scripts/calc.py blob changes, deadbeef0001 auto-unsuppresses AND stays unsuppressed next night when gh returns PR #10 again
    with mock.patch.object(bughunt.shutil, "which", return_value="/usr/bin/gh"), \
         mock.patch.object(bughunt, "_gh_repo_args", return_value=["-R", "acme/gl"]), \
         mock.patch.object(bughunt, "_git_blob_sha", return_value="blob-v2"), \
         mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=closed_prs, stderr="")):
        sup2 = bughunt.sync_closed_pr_suppressions(repo, home_dir=ledger_home, now=now_ts + 3600)
        assert sup2 == set(), sup2
        sup3 = bughunt.sync_closed_pr_suppressions(repo, home_dir=ledger_home, now=now_ts + 86400)
        assert sup3 == set(), sup3

    # An unlabelled bughunt PR (label missing or refused) closed unmerged is suppressed too, found by its body marker.
    unlabelled = json.dumps([{"number": 12, "mergedAt": None, "closedAt": iso_recent, "body": "bughunt-fingerprint: feedface0003",
                              "headRefName": "bughunt/2026-11-28-feedface0003", "files": [{"path": "scripts/calc.py"}]}])

    def fake_closed_list(cmd, **_kw):
        out = closed_prs if "--label" in cmd else unlabelled if "--search" in cmd else "[]"
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    with mock.patch.object(bughunt.shutil, "which", return_value="/usr/bin/gh"), \
         mock.patch.object(bughunt, "_gh_repo_args", return_value=["-R", "acme/gl"]), \
         mock.patch.object(bughunt, "_git_blob_sha", return_value="blob-v1"), \
         mock.patch.object(bughunt.subprocess, "run", side_effect=fake_closed_list):
        sup4 = bughunt.sync_closed_pr_suppressions(repo, home_dir=tmp_path / "ledger_unlabelled", now=now_ts)
        assert sup4 == {"deadbeef0001", "feedface0003"}, sup4

    # 5. Soft-import wiring for fuzz_backend and bughunt_diag (+ single-bullet diag context injected into Track B prompt)
    fake_fb = mock.Mock()
    fake_fb.run_all.return_value = [{
        "oracle": "python_exception", "track": "backend_fuzz", "fixture": "ws_state",
        "title": "ws_state crash", "summary": "TypeError in load", "details": "trace",
        "where": "ws_state.py:169", "reproducible": True, "repro_cmd": "python3 scripts/fuzz_backend.py --seed 7",
    }]
    with mock.patch.dict(sys.modules, {"fuzz_backend": fake_fb}):
        fb_res = bughunt.run_backend_fuzz(seed=7)
        assert len(fb_res) == 1 and fb_res[0]["reproducible"] is True and fb_res[0]["repro_cmd"].endswith("--seed 7")

    fake_diag = mock.Mock()
    fake_diag.run_diag_hunter.return_value = (
        [{"oracle": "hang", "track": "diag", "fixture": "prod_diag", "title": "Main hang",
          "summary": "hang 4.2s", "details": "run=abc", "where": "app", "reproducible": True}],
        ["- hang app x3 max=4.2s"],
    )
    with mock.patch.dict(sys.modules, {"bughunt_diag": fake_diag}):
        d_hits, d_ctx = bughunt.run_diag_track(since_hours=48, diag_host="mini")
        assert len(d_hits) == 1 and d_hits[0]["reproducible"] is False and d_ctx == ["- hang app x3 max=4.2s"]
    p_with_diag = bughunt._build_llm_explorer_prompt("- abc fix", tmp_path, diag_context=d_ctx)
    assert "Recent production diagnostic clusters" in p_with_diag and "\n- hang app x3 max=4.2s\n" in p_with_diag
    assert "- - " not in p_with_diag


def test_phase1_coverage_edge_cases(tmp_path, capsys):
    # 1. _total_ram_gb (darwin + linux) & _slot_lock_path (custom home vs tryout locks)
    with mock.patch.object(bughunt.sys, "platform", "darwin"), \
         mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=str(8 * 1024**3) + "\n", stderr="")):
        assert bughunt._total_ram_gb() == 8.0
    with mock.patch.object(bughunt.sys, "platform", "linux"), \
         mock.patch.object(bughunt.os, "sysconf", side_effect=[4 * 1024 * 1024, 4096]):
        assert bughunt._total_ram_gb() == 16.0
    assert bughunt._slot_lock_path(tmp_path) == tmp_path / "slot.lock"
    tryout_locks = tmp_path / "fakehome" / ".greenlight-tryout" / "locks"
    tryout_locks.mkdir(parents=True)
    with mock.patch.dict(os.environ, {"GREENLIGHT_HOME": ""}, clear=False), \
         mock.patch.object(bughunt.Path, "home", return_value=tmp_path / "fakehome"):
        assert bughunt._slot_lock_path() == tryout_locks / "slot-1.lock"

    # 2. _check_disk_free_gb & the slot lock's pid_alive branches (bughunt's lock uses _gl.state_io's)
    ok_d, gb_d = bughunt._check_disk_free_gb(tmp_path / "nonexistent" / "child", min_gb=0.0)
    assert ok_d is True and gb_d >= 0.0
    assert state_io.pid_alive(0) is False
    assert state_io.pid_alive(os.getpid()) is True
    with mock.patch.object(state_io.os, "kill", side_effect=PermissionError("EPERM")):
        assert state_io.pid_alive(12345) is True
    with mock.patch.object(state_io.os, "kill", side_effect=ProcessLookupError("ESRCH")):
        assert state_io.pid_alive(12345) is False

    # 3. _probe_agent_auth (codex auth.json, claude logged out/in, capped, missing) + non-JSON doctor output
    with mock.patch.object(bughunt.harness, "installed", return_value=False):
        assert bughunt._probe_agent_auth("codex") == (False, "not installed")
    with mock.patch.object(bughunt.harness, "installed", return_value=True), \
         mock.patch.object(bughunt.harness, "is_capped", return_value="cooldown"):
        assert bughunt._probe_agent_auth("codex") == (False, "capped (cooldown)")
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir()
    (codex_dir / "auth.json").write_text('{"tokens":{"access_token":"fixture"}}')
    with mock.patch.object(bughunt.harness, "installed", return_value=True), \
         mock.patch.object(bughunt.harness, "is_capped", return_value=None), \
         mock.patch.dict(os.environ, {"CODEX_HOME": str(codex_dir)}, clear=False):
        assert bughunt._probe_agent_auth("codex") == (True, "installed+auth")
    with mock.patch.object(bughunt.harness, "installed", return_value=True), \
         mock.patch.object(bughunt.harness, "is_capped", return_value=None), \
         mock.patch.object(bughunt.harness, "binary", return_value="claude"), \
         mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess(
             [], 0, stdout='{"loggedIn": true, "analyticsDisabled": false}\n', stderr="",
         )):
        assert bughunt._probe_agent_auth("claude") == (True, "installed+auth")
    with mock.patch.object(bughunt.harness, "installed", return_value=True), \
         mock.patch.object(bughunt.harness, "is_capped", return_value=None), \
         mock.patch.object(bughunt.harness, "binary", return_value="claude"), \
         mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess(
             [], 0, stdout='{"loggedIn": false}\n', stderr="",
         )):
        assert bughunt._probe_agent_auth("claude") == (False, "logged out")
    with mock.patch.object(bughunt.harness, "installed", return_value=True), \
         mock.patch.object(bughunt.harness, "is_capped", return_value=None), \
         mock.patch.object(bughunt.harness, "binary", return_value="claude"), \
         mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, stdout="Not logged in", stderr="")):
        assert bughunt._probe_agent_auth("claude") == (False, "logged out")
    with mock.patch.object(bughunt.sys, "platform", "darwin"), \
         mock.patch.object(bughunt, "_check_disk_free_gb", return_value=(False, 2.0)), \
         mock.patch.object(bughunt.shutil, "which", return_value="/usr/bin/x"), \
         mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")), \
         mock.patch.object(bughunt, "_has_playwright", return_value=False), \
         mock.patch.object(bughunt, "_probe_agent_auth", return_value=(True, "installed+auth")):
        assert bughunt.run_doctor(as_json=False) == 1
        out_doc = capsys.readouterr().out
        assert "FAIL disk_free" in out_doc and "window_server" in out_doc

    # 4. _check_outbound_privacy blocks secrets in branch diff; _verify_trace_replay skips swiftc for non-Swift patches
    repo = tmp_path / "priv_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@localhost"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "a.py").write_text("x = 1\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()
    assert bughunt._git_blob_sha(repo, "a.py") is not None
    assert bughunt._git_blob_sha(repo, "../escape.py") is None
    (repo / "a.py").write_text('TOKEN = "ghp_' + ("A" * 36) + '"\n')
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "secret"], cwd=repo, check=True)
    ok_p, msg_p = bughunt._check_outbound_privacy("clean body", wt_dir=repo, base_ref=base_sha)
    assert ok_p is False and "branch diff" in msg_p, (ok_p, msg_p)

    tp = bughunt.save_trace_file(tmp_path / "tr.jsonl", "default", [{"op": "action", "args": {"name": "rescan"}}])
    f_tr = bughunt.make_finding(oracle="js_error", track="fuzz", fixture="default", title="t", summary="s", trace_path=str(tp), reproducible=True)
    with mock.patch.object(bughunt.uitest, "build_test_binary", return_value=Path("/tmp/cached-bin")), \
         mock.patch.object(bughunt, "replay_trace", return_value=(False, [])):
        ok_vr, note_vr = bughunt._verify_trace_replay(repo, f_tr, touched_files=["app/dashboard.html", "tests/test_dashboard.cjs"])
        assert ok_vr is True and "PASS" in note_vr

    # 5. run_nightly skips when slot lock busy; low disk blocks fuzz_soak & patch cleanly; doctor CLI routes
    with mock.patch.object(bughunt, "_acquire_slot_lock", return_value=bughunt.contextlib.nullcontext(False)), \
         mock.patch.object(bughunt.sys, "argv", ["bughunt.py", "run", "--skip-sanitizer", "--skip-diff-fuzz", "--dry-run", "--fixtures", "default"]):
        assert bughunt.main() == 0

    with mock.patch.object(bughunt, "_check_disk_free_gb", return_value=(False, 1.5)), \
         mock.patch.object(bughunt, "run_baseline", return_value=[]), \
         mock.patch.object(bughunt, "run_backend_fuzz", return_value=[]), \
         mock.patch.object(bughunt, "run_diag_track", return_value=([], [])), \
         mock.patch.object(bughunt, "fetch_open_pr_fingerprints", return_value=set()), \
         mock.patch.object(bughunt, "sync_closed_pr_suppressions", return_value=set()), \
         mock.patch.object(bughunt, "_notify_run_summary", return_value=True), \
         mock.patch.object(bughunt.sys, "argv", ["bughunt.py", "run", "--skip-sanitizer", "--skip-diff-fuzz", "--skip-llm", "--base", "HEAD", "--fixtures", "default"]):
        assert bughunt.main() == 0
        latest = (bughunt.bughunt_home() / "latest.md").read_text()
        assert "low disk" in latest, latest

    with mock.patch.object(bughunt, "run_doctor", return_value=0) as m_doc, \
         mock.patch.object(bughunt.sys, "argv", ["bughunt.py", "doctor", "--json"]):
        assert bughunt.main() == 0 and m_doc.called


def test_review_fixes_slot_lock_tryout_compat_and_path(tmp_path):
    import tryout

    # HIGH #1a: _slot_lock_path shares ~/.greenlight-tryout/locks/slot-1.lock even when GREENLIGHT_HOME=~/.greenlight
    fake_home = tmp_path / "fakehome"
    default_gl = fake_home / ".greenlight"
    default_gl.mkdir(parents=True)
    expected_shared = fake_home / ".greenlight-tryout" / "locks" / "slot-1.lock"
    with mock.patch.object(bughunt.Path, "home", return_value=fake_home), \
         mock.patch.dict(os.environ, {"GREENLIGHT_HOME": str(default_gl)}, clear=False):
        assert bughunt._slot_lock_path() == expected_shared

    # Custom non-default GREENLIGHT_HOME isolates under bughunt_home()/slot.lock
    custom_gl = tmp_path / "custom-gl"
    with mock.patch.object(bughunt.Path, "home", return_value=fake_home), \
         mock.patch.dict(os.environ, {"GREENLIGHT_HOME": str(custom_gl)}, clear=False):
        assert bughunt._slot_lock_path() == custom_gl / "bughunt" / "slot.lock"

    # HIGH #1b: Mutual exclusion in BOTH directions with tryout.acquire_slot & 30s empty-dir grace window
    locks_dir = tmp_path / "locks"
    slot_path = locks_dir / "slot-1.lock"
    with tryout.acquire_slot(locks_dir, max_slots=1, wait_secs=1, label="tryout-test"):
        with bughunt._acquire_slot_lock(slot_path) as got:
            assert got is False
        assert (slot_path / "meta.json").is_file()  # bughunt must NOT rmtree a live tryout lock

    with bughunt._acquire_slot_lock(slot_path) as got:
        assert got is True
        assert tryout._reclaim_if_dead(slot_path) is False  # tryout must NOT reclaim live bughunt lock
    assert not slot_path.exists()

    # Empty lock dir within 30s grace window is NOT reclaimed; >30s orphaned empty dir IS reclaimed
    slot_path.mkdir(parents=True)
    with bughunt._acquire_slot_lock(slot_path) as got_fresh:
        assert got_fresh is False
    assert slot_path.is_dir()
    old_t = bughunt.time.time() - 60
    os.utime(slot_path, (old_t, old_t))
    with bughunt._acquire_slot_lock(slot_path) as got_stale:
        assert got_stale is True
    assert not slot_path.exists()


def test_review_fixes_explore_worktree_and_llm_verify_fingerprint(tmp_path):
    # HIGH #2: Track B runs inside a detached temporary git worktree (never in repo_dir) and cleans it up
    repo = tmp_path / "exp_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@localhost"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("hi\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    seen_cwds: list[Path] = []

    def fake_agent(_prompt, *, cwd, **_kw):
        seen_cwds.append(cwd)
        (cwd / "explorer_scratch.txt").write_text("dirty inside temp worktree\n")
        return '```bughunt-json\n{"status":"ok","uitest_started":true,"checks_run":1,"findings":[]}\n```', 0, "codex"

    with mock.patch.object(bughunt.sys, "platform", "darwin"), \
         mock.patch.object(bughunt, "run_agent_with_fallback", side_effect=fake_agent):
        bughunt.run_llm_explorer(repo, [], set(), tmp_path / "run1")
    assert len(seen_cwds) == 1
    assert seen_cwds[0].resolve() != repo.resolve()
    assert not seen_cwds[0].exists()  # cleaned up in finally:
    assert not (repo / "explorer_scratch.txt").exists()  # repo_dir stays spotless

    # Non-git repo_dir fails closed (never falls back to running unrestricted explorer in repo_dir)
    non_git = tmp_path / "not_a_repo"
    non_git.mkdir()
    st_fail: dict = {}
    with mock.patch.object(bughunt.sys, "platform", "darwin"):
        res_fail = bughunt.run_llm_explorer(non_git, [], set(), tmp_path / "run2", status_out=st_fail)
    assert res_fail == [] and st_fail["status"] == "error"

    # HIGH #3: _verify_llm_repro_steps requires a matching observed finding and _verify_trace_replay checks verify_fingerprint
    item = {
        "title": "LLM described error", "oracle": "js_error", "summary": "free text description",
        "where": "app/dashboard.html", "repro_steps": [{"op": "action", "args": {"name": "floor", "to": "center"}}],
    }
    with mock.patch.object(bughunt, "replay_trace", return_value=(True, [])):
        assert bughunt._verify_llm_repro_steps(item, "default", "js_error", tmp_path) == (False, None, None)

    obs = bughunt.make_finding(
        oracle="js_error", track="replay", fixture="default",
        title="Observed", summary="TypeError: actual runtime boom", where="dashboard",
    )
    with mock.patch.object(bughunt, "replay_trace", return_value=(True, [obs])):
        ok_v, tr_p, v_fp = bughunt._verify_llm_repro_steps(item, "default", "js_error", tmp_path)
    assert ok_v is True and tr_p is not None and v_fp == obs["fingerprint"]

    finding = bughunt.make_finding(
        oracle="js_error", track="llm_diff", fixture="default",
        title=item["title"], summary=item["summary"], where=item["where"],
        trace_path=tr_p, reproducible=True,
    )
    finding["verify_fingerprint"] = v_fp
    assert finding["fingerprint"] != finding["verify_fingerprint"]
    seen_target_fps: list[str | None] = []

    def fake_replay(_steps, **_kw):
        seen_target_fps.append(_kw.get("target_fingerprint"))
        return True, [obs]

    with mock.patch.object(bughunt.uitest, "build_test_binary", return_value=Path("/tmp/bin")), \
         mock.patch.object(bughunt, "replay_trace", side_effect=fake_replay):
        ok_vr, msg_vr = bughunt._verify_trace_replay(repo, finding, touched_files=["app/dashboard.html"])
    assert seen_target_fps == [v_fp]
    assert ok_vr is False and "still reproduces" in msg_vr


def test_review_fixes_red_on_base_ledger_and_shellcheck(tmp_path):
    # MEDIUM #8: _run_targeted_test_on_base rejects pytest rc=2 (collection error), rc>=3, and ImportError/ModuleNotFoundError
    wt = tmp_path / "red_wt"
    (wt / "tests").mkdir(parents=True)
    (wt / "tests" / "test_pt.py").write_text("def test_x():\n    assert False\n")
    (wt / "tests" / "test_sc.py").write_text("assert False\n")

    with mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 2, stdout="", stderr="ERROR collecting")):
        ok_rc2, msg_rc2 = bughunt._run_targeted_test_on_base(wt, "tests/test_pt.py", {})
    assert ok_rc2 is False and "rc=2" in msg_rc2

    with mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 4, stdout="", stderr="usage error")):
        ok_rc4, _ = bughunt._run_targeted_test_on_base(wt, "tests/test_pt.py", {})
    assert ok_rc4 is False

    with mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, stdout="ImportError: cannot import new_sym", stderr="")):
        ok_imp_pt, msg_imp_pt = bughunt._run_targeted_test_on_base(wt, "tests/test_pt.py", {})
    assert ok_imp_pt is False and "ImportError" in msg_imp_pt

    with mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="ModuleNotFoundError: No module named 'brand_new'")):
        ok_imp_sc, msg_imp_sc = bughunt._run_targeted_test_on_base(wt, "tests/test_sc.py", {})
    assert ok_imp_sc is False and "ImportError" in msg_imp_sc

    with mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, stdout="AssertionError: expected 5", stderr="")):
        ok_real, _ = bughunt._run_targeted_test_on_base(wt, "tests/test_pt.py", {})
    assert ok_real is True

    # LOW #9: fractional-second closedAt does NOT clobber unsuppressed=True, and missing closedAt is skipped
    ledger_home = tmp_path / "ledger_fix"
    now_ts = 1_800_000_000.0
    iso_frac = bughunt.dt.datetime.fromtimestamp(now_ts - 86400 + 0.75, tz=bughunt.dt.timezone.utc).isoformat()
    prs_json = json.dumps([
        {"number": 21, "mergedAt": None, "closedAt": iso_frac, "body": "bughunt-fingerprint: aaaa11112222",
         "headRefName": "bughunt/2026-11-28-aaaa11112222", "files": [{"path": "scripts/calc.py"}]},
        {"number": 22, "mergedAt": None, "closedAt": None, "body": "bughunt-fingerprint: bbbb33334444",
         "headRefName": "bughunt/2026-11-28-bbbb33334444", "files": [{"path": "scripts/calc.py"}]},
        {"number": 23, "mergedAt": None, "closedAt": "", "body": "bughunt-fingerprint: cccc55556666",
         "headRefName": "bughunt/2026-11-28-cccc55556666", "files": [{"path": "scripts/calc.py"}]},
    ])
    with mock.patch.object(bughunt.shutil, "which", return_value="/usr/bin/gh"), \
         mock.patch.object(bughunt, "_gh_repo_args", return_value=["-R", "acme/gl"]), \
         mock.patch.object(bughunt, "_git_blob_sha", return_value="blob-v1"), \
         mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=prs_json, stderr="")):
        sup1 = bughunt.sync_closed_pr_suppressions(ROOT, home_dir=ledger_home, now=now_ts)
        assert sup1 == {"aaaa11112222"}, sup1  # missing/empty closedAt PRs skipped
    with mock.patch.object(bughunt.shutil, "which", return_value="/usr/bin/gh"), \
         mock.patch.object(bughunt, "_gh_repo_args", return_value=["-R", "acme/gl"]), \
         mock.patch.object(bughunt, "_git_blob_sha", return_value="blob-v2"), \
         mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=prs_json, stderr="")):
        assert bughunt.sync_closed_pr_suppressions(ROOT, home_dir=ledger_home, now=now_ts + 100) == set()
        # Next run with same fractional-second closedAt MUST stay unsuppressed
        assert bughunt.sync_closed_pr_suppressions(ROOT, home_dir=ledger_home, now=now_ts + 200) == set()

    # LOW #10: run_baseline runs shellcheck -S warning on shell scripts & hooks when shellcheck is on PATH
    seen_cmds: list[list[str]] = []
    with mock.patch.object(bughunt, "_has_playwright", return_value=False), \
         mock.patch.object(bughunt.sys, "platform", "linux"), \
         mock.patch.object(bughunt.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}" if name in ("ruff", "shellcheck") else None), \
         mock.patch.object(bughunt.subprocess, "run", side_effect=lambda cmd, **_k: (seen_cmds.append(cmd), subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""))[1]):
        assert bughunt.run_baseline(ROOT) == []
    sc_cmds = [c for c in seen_cmds if c and c[0] == "shellcheck"]
    assert len(sc_cmds) == 1
    assert sc_cmds[0][:3] == ["shellcheck", "-S", "warning"]
    assert "app/build.sh" in sc_cmds[0]
    assert ".githooks/pre-commit" in sc_cmds[0] and ".githooks/pre-push" in sc_cmds[0]
    assert any(arg.startswith("scripts/") and arg.endswith(".sh") for arg in sc_cmds[0])


def test_phase2_fixtures_and_full_surface_oracles(tmp_path):
    # Phase 2.1: DEFAULT_FIXTURES includes projects, dual-host, rich-forge
    for fx in ("projects", "dual-host", "rich-forge"):
        assert fx in bughunt.DEFAULT_FIXTURES

    # dual-host scripted flow exercises exit255 -> ok SSH recovery; rich-forge exercises approval/quota/ok; default exercises relaunch
    class _Phase2Session(_FakeSession):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.suite = "dev.greenlight.uitest.fake"
            self.ssh_modes: list[str] = []
            self.harness_modes: list[str] = []
            self.relaunch_calls: int = 0
            self.appearances: list[str] = []

        def set_ssh_mode(self, mode: str):
            self.ssh_modes.append(mode)

        def set_harness_mode(self, mode: str):
            self.harness_modes.append(mode)

        def relaunch(self):
            self.relaunch_calls += 1

        def action(self, name, **kwargs):
            if name == "setAppearance":
                self.appearances.append(str(kwargs.get("mode")))
            return super().action(name, **kwargs)

        def eval(self, target, js, record=True):
            if "low contrast" in js:
                return {"ok": True, "result": ['low contrast (1.80:1 < 2.5:1) on button "Save"']}
            if "window.__glChurnRefs = refs" in js:
                return {"ok": True, "result": 4}
            if "delete window.__glChurnRefs" in js:
                return {"ok": True, "result": {"total": 4, "detached": 4}}
            return super().eval(target, js, record=record)

    with mock.patch.object(bughunt.time, "sleep", return_value=None):
        with _Phase2Session(fixture="dual-host") as s_dh:
            dh_hits = bughunt._run_scripted_flows(s_dh, "dual-host", set(), tmp_path)
            assert s_dh.ssh_modes == ["exit255", "ok", "ok"], s_dh.ssh_modes
            assert s_dh.appearances == ["light", "dark", "system"], s_dh.appearances
            # Contrast finding is digest-only visual_issue (auto_pr=False); DOM churn is layout_issue
            contrast = [h for h in dh_hits if h["oracle"] == "visual_issue"]
            churn = [h for h in dh_hits if h["oracle"] == "layout_issue" and "DOM identity churn" in h["title"]]
            assert contrast and all(not h["auto_pr"] for h in contrast), contrast
            assert len(churn) == 1, churn

        with _Phase2Session(fixture="rich-forge") as s_rf:
            bughunt._run_scripted_flows(s_rf, "rich-forge", set(), tmp_path)
            assert s_rf.harness_modes == ["approval", "quota", "ok", "ok"], s_rf.harness_modes

        with _Phase2Session(fixture="default") as s_def:
            bughunt._run_scripted_flows(s_def, "default", set(), tmp_path)
            assert s_def.relaunch_calls == 1, s_def.relaunch_calls

    # Phase 2.2: Full-surface WebView health checks ALL surfaces (stage, canvas, l1:*, view:*, term:*)
    with _FakeSession(
        web_errors={
            "dashboard": [],
            "terminal": [],
            "stage": ["ReferenceError: stageBad"],
            "l1:1:canvas": ["TypeError: canvasNil"],
            "term:2": ["SyntaxError: term2"],
        },
        console_errors={"l1:1": ["console fail on l1"], "view:git": ["view err"]},
    ) as multi:
        orig_state = multi.state
        def multi_state():
            st = orig_state()
            st["metrics"]["domNodes"] = {"dashboard": 120, "terminal": 80, "stage": 0, "l1:1": 65}
            return st
        multi.state = multi_state  # type: ignore[method-assign]
        probed_xss: list[str] = []
        orig_eval = multi.eval
        def track_eval(target, js, record=True):
            if "__pwned" in js:
                probed_xss.append(target)
            return orig_eval(target, js, record=record)
        multi.eval = track_eval  # type: ignore[method-assign]
        hits, _ = bughunt._check_session_oracles(multi, "default", "fuzz", set(), shot_dir=tmp_path)
    by_where = {(h["oracle"], h["where"]) for h in hits}
    assert ("js_error", "app/stage.html") in by_where
    assert ("js_error", "app/terminal.html") in by_where
    assert ("console_error", "app/dashboard.html") in by_where
    # Only loaded surfaces (count > 0) plus dashboard/terminal are XSS-probed; lazy unloaded stage (0) is NOT woken
    assert "l1:1" in probed_xss and "stage" not in probed_xss, probed_xss


def test_phase2_expanded_soak_diff_fuzz_and_swift_sanitizer(tmp_path):
    # Phase 2.2: Expanded soak detects post-cooldown DOM node growth, zombie/child leak, and idle CPU spike
    ps_out = "  100 1 S\n  101 100 S\n  102 101 Z\n  103 101 Z+\n  104 100 Z\n"
    with mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=ps_out, stderr="")):
        assert bughunt._count_child_and_zombie_procs(100) == (4, 3)

    bad_soak = {
        "rss_start_mb": 100.0, "rss_end_mb": 105.0, "rss_max_mb": 105.0, "rss_delta_mb": 5.0,
        "fds_start": 20, "fds_end": 22, "fds_delta": 2, "rpc_p95_ms": 30.0,
        "dom_total_post_cooldown": 2600, "dom_post_cooldown_delta": 1800,
        "child_procs_delta": 12, "zombie_procs_end": 3, "idle_cpu_pct": 64.5,
    }
    soak_hits = bughunt.evaluate_perf_oracles(bad_soak, [], fixture="scale")
    oracles = [h["oracle"] for h in soak_hits]
    assert oracles.count("perf_regression") == 2 and oracles.count("process_leak") == 1, soak_hits

    # Phase 2.3: Track A2 run_diff_fuzz (missing script, skipped JSON, confirmed finding)
    st_miss: dict = {}
    assert bughunt.run_diff_fuzz(tmp_path, seed=42, status_out=st_miss) == []
    assert st_miss["status"] == "skipped"

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "diff_fuzz.cjs").write_text("// stub\n")
    st_skip: dict = {}
    with mock.patch.object(bughunt.shutil, "which", return_value="/usr/bin/node"), \
         mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess(
             [], 0, stdout='{"seed":42,"skipped":true,"reason":"webkit_missing","findings":[]}\n', stderr="",
         )):
        assert bughunt.run_diff_fuzz(tmp_path, seed=42, status_out=st_skip) == []
    assert st_skip["status"] == "skipped" and st_skip["detail"] == "webkit_missing"

    df_payload = json.dumps({
        "seed": 42, "skipped": False,
        "findings": [{
            "oracle": "js_error", "track": "diff_fuzz", "fixture": "dashboard",
            "title": "WebKit-only TypeError", "summary": "WebKit threw TypeError",
            "details": "stack", "where": "app/dashboard.html", "reproducible": True,
            "repro_cmd": "node tests/diff_fuzz.cjs --seed 42 --json",
        }],
    })
    st_hit: dict = {}
    with mock.patch.object(bughunt.shutil, "which", return_value="/usr/bin/node"), \
         mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, stdout=df_payload, stderr="")):
        df_hits = bughunt.run_diff_fuzz(tmp_path, seed=42, status_out=st_hit)
    assert len(df_hits) == 1 and df_hits[0]["auto_pr"] is True and df_hits[0]["track"] == "diff_fuzz"
    assert st_hit["status"] == "ok"

    # Phase 2.4: Track 0b run_swift_sanitizer (Linux skip, macOS TSan/ASan alternation, Greenlight frame filter)
    st_lin: dict = {}
    with mock.patch.object(bughunt.sys, "platform", "linux"):
        assert bughunt.run_swift_sanitizer(ROOT, status_out=st_lin) == []
    assert st_lin["status"] == "skipped"

    san_repo = tmp_path / "san_repo"
    (san_repo / "app" / "Sources").mkdir(parents=True)
    (san_repo / "app" / "Tests").mkdir(parents=True)
    (san_repo / "scripts").mkdir(parents=True)
    (san_repo / "app" / "Sources" / "App.swift").write_text("// app\n")
    (san_repo / "app" / "Tests" / "Tests.swift").write_text("// test\n")
    (san_repo / "scripts" / "tsan.supp").write_text("race_top:WebCore\n")

    seen_calls: list[tuple[list[str], dict[str, str]]] = []
    def fake_san_run(cmd, *, env=None, **_kw):
        seen_calls.append((list(cmd), dict(env or {})))
        if "--unittest" in cmd:
            return subprocess.CompletedProcess(cmd, 66, stdout="", stderr="WARNING: ThreadSanitizer: data race in Greenlight.Core.tick\n")
        if "--vimtest" in cmd:
            return subprocess.CompletedProcess(cmd, 66, stdout="", stderr="WARNING: ThreadSanitizer: data race in AppKit.NSWindow\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    st_tsan: dict = {}
    with mock.patch.object(bughunt.sys, "platform", "darwin"), \
         mock.patch.object(bughunt.shutil, "which", return_value="/usr/bin/swiftc"), \
         mock.patch.object(bughunt.subprocess, "run", side_effect=fake_san_run):
        san_hits = bughunt.run_swift_sanitizer(san_repo, mode="tsan", status_out=st_tsan)
    # Compile used -sanitize=thread; runs only --unittest/--vimtest/--attachtest (NEVER --uitest); only Greenlight frame emitted
    assert any("-sanitize=thread" in c for c, _ in seen_calls)
    ran_flags = [c[1] for c, _ in seen_calls if len(c) == 2]
    assert ran_flags == ["--unittest", "--vimtest", "--attachtest"], ran_flags
    assert all("TSAN_OPTIONS" in e and "tsan.supp" in e["TSAN_OPTIONS"] for c, e in seen_calls if len(c) == 2)
    assert len(san_hits) == 1 and san_hits[0]["oracle"] == "crash" and "--unittest" in san_hits[0]["title"]
    assert st_tsan["status"] == "ok"

    # --skip-sanitizer and --skip-diff-fuzz flags work cleanly in _run_phase2_tracks
    ts_skip: dict = {}
    ns = argparse.Namespace(skip_sanitizer=True, skip_diff_fuzz=True, seed=7)
    assert bughunt._run_phase2_tracks(ns, ts_skip) == []
    assert ts_skip["sanitizer"]["status"] == "skipped" and ts_skip["diff_fuzz"]["status"] == "skipped"


def test_phase3_track_b_context_and_repro_cmd(tmp_path):
    # 3.1a: Track B injects diff_hunks, uncovered_lines, and checklist_items from bq.build_track_b_context
    fake_bq = mock.Mock()
    fake_bq.build_track_b_context.return_value = {
        "diff_hunks": "@@ -10,2 +10,3 @@\n+foo = bar()\n",
        "uncovered_lines": ["scripts/dash.py:42-50"],
        "checklist_items": ["Verify narrow 700px empty state"],
    }
    captured_prompts: list[str] = []

    def fake_agent(prompt, **_kw):
        captured_prompts.append(prompt)
        return (
            '```bughunt-json\n{"status":"ok","uitest_started":true,"checks_run":3,"findings":[]}\n```',
            0,
            "claude",
        )

    commits = [{"sha": "abc1234", "subject": "feat: dash", "files": ["scripts/dash.py"]}]
    with mock.patch.object(bughunt, "bq", fake_bq), \
         mock.patch.object(bughunt.sys, "platform", "darwin"), \
         mock.patch.object(bughunt, "_get_recent_diff_stat", return_value="abc1234 feat"), \
         mock.patch.object(bughunt, "_detached_explore_worktree") as m_wt, \
         mock.patch.object(bughunt, "run_agent_with_fallback", side_effect=fake_agent):
        m_wt.return_value.__enter__.return_value = tmp_path
        st: dict = {}
        bughunt.run_llm_explorer(tmp_path, commits, {"scripts/dash.py"}, tmp_path, status_out=st)
    assert st["status"] == "ok"
    fake_bq.build_track_b_context.assert_called_once_with(tmp_path, commits, {"scripts/dash.py"})
    assert len(captured_prompts) == 1
    p_txt = captured_prompts[0]
    assert "+foo = bar()" in p_txt
    assert "scripts/dash.py:42-50" in p_txt
    assert "Verify narrow 700px empty state" in p_txt

    # Graceful fallback when bq is None or raises
    with mock.patch.object(bughunt, "bq", None):
        assert bughunt._load_track_b_context(tmp_path, commits, set()) == {}
    fake_bq.build_track_b_context.side_effect = RuntimeError("ctx boom")
    with mock.patch.object(bughunt, "bq", fake_bq):
        assert bughunt._load_track_b_context(tmp_path, commits, set()) == {}

    # 3.1b: Strict per-script allowlist for Track B standalone repro_cmd (no shell, no mutating flags)
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "scripts" / "fuzz_backend.py").write_text("# stub\n")
    (repo / "scripts" / "check_safety.py").write_text("# stub\n")
    (repo / "scripts" / "js_lint.py").write_text("# stub\n")
    (repo / "scripts" / "verify_grade.py").write_text("# stub\n")
    (repo / "scripts" / "tokens.py").write_text("# stub\n")
    (repo / "scripts" / "bughunt.py").write_text("# stub\n")
    (repo / "tests" / "diff_fuzz.cjs").write_text("// stub\n")
    (repo / "tests" / "test_sample.py").write_text("# stub\n")

    ok_py = bughunt._parse_safe_repro_cmd("python3 scripts/fuzz_backend.py --seed 42 --suite dash --json", repo)
    assert ok_py is not None and ok_py[1] == "python3 scripts/fuzz_backend.py --seed 42 --suite dash --json"
    ok_node = bughunt._parse_safe_repro_cmd("node tests/diff_fuzz.cjs --seed 7 --steps 20 --json", repo)
    assert ok_node is not None and ok_node[0][0] == "node"
    assert bughunt._parse_safe_repro_cmd("python3 scripts/check_safety.py", repo) is not None
    assert bughunt._parse_safe_repro_cmd("python3 scripts/js_lint.py --strict", repo) is not None
    assert bughunt._parse_safe_repro_cmd("python3 scripts/tokens.py check", repo) is not None
    assert bughunt._parse_safe_repro_cmd("python3 tests/test_sample.py", repo) is not None

    for bad_cmd in (
        "python3 -c 'import os; os.system(\"id\")'",
        "bash -c 'exit 1'",
        "rm -rf /tmp/foo",
        "python3 scripts/bughunt.py install",
        "python3 scripts/tokens.py generate",
        "python3 scripts/check_safety.py --update-drift --allow-raise",
        "python3 scripts/verify_grade.py grade bundle.json --out evil.html",
        "python3 scripts/fuzz_backend.py --bogus",
        "python3 scripts/fuzz_backend.py --seed notanint",
        "node tests/diff_fuzz.cjs --out evil.json",
        "python3 tests/test_sample.py --extra",
        "node -e 'process.exit(1)'",
        "python3 scripts/fuzz_backend.py --seed 1; touch /tmp/x",
        "python3 scripts/../../etc/passwd",
        "python3 scripts/fuzz_backend.py --out /etc/passwd",
        "node tests/diff_fuzz.cjs --seed $(id)",
    ):
        assert bughunt._parse_safe_repro_cmd(bad_cmd, repo) is None, f"should reject {bad_cmd!r}"

    # 3.1c: _build_llm_findings host-verifies allowlisted repro_cmd in detached worktree + isolated env;
    #       rejects rc==2, argparse usage, ImportError, skipped JSON, and forbidden commands.
    seen_env: list[dict[str, str]] = []
    seen_cwds: list[str] = []
    fake_repro_wt = tmp_path / "detached_repro_wt"
    fake_repro_wt.mkdir()

    def fake_repro_run(cmd, *, cwd=None, env=None, **_kw):
        seen_env.append(dict(env or {}))
        seen_cwds.append(str(cwd))
        if "--seed" in cmd and "99" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="AssertionError: parser crashed\n")
        if "--seed" in cmd and "77" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout='{"skipped": true}\n', stderr="")
        if "--seed" in cmd and "22" in cmd:
            return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="usage: fuzz_backend.py\n")
        if "--seed" in cmd and "33" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="ModuleNotFoundError: No module named 'foo'\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="all good\n", stderr="")

    raw_items = [
        {
            "title": "Fuzz crash seed 99", "oracle": "python_exception", "fixture": "backend",
            "summary": "fuzz_backend crashed on seed 99", "where": "scripts/dash.py:12",
            "reproducible": True, "repro_cmd": "python3 scripts/fuzz_backend.py --seed 99",
        },
        {
            "title": "Passing repro cmd", "oracle": "python_exception", "fixture": "backend",
            "summary": "claimed crash but exits 0", "where": "scripts/dash.py:20",
            "reproducible": True, "repro_cmd": "python3 scripts/fuzz_backend.py --seed 10",
        },
        {
            "title": "Skipped repro cmd", "oracle": "js_error", "fixture": "dashboard",
            "summary": "skipped payload should not confirm", "where": "app/dashboard.html",
            "reproducible": True, "repro_cmd": "python3 scripts/fuzz_backend.py --seed 77",
        },
        {
            "title": "Argparse rc 2 cmd", "oracle": "python_exception", "fixture": "backend",
            "summary": "rc 2 must not confirm", "where": "scripts/dash.py:30",
            "reproducible": True, "repro_cmd": "python3 scripts/fuzz_backend.py --seed 22",
        },
        {
            "title": "ImportError cmd", "oracle": "python_exception", "fixture": "backend",
            "summary": "missing import must not confirm", "where": "scripts/dash.py:31",
            "reproducible": True, "repro_cmd": "python3 scripts/fuzz_backend.py --seed 33",
        },
        {
            "title": "Forbidden shell cmd", "oracle": "security", "fixture": "default",
            "summary": "forbidden command must never run", "where": "scripts/dash.py",
            "reproducible": True, "repro_cmd": "bash -c 'exit 1'",
        },
    ]
    with mock.patch.object(bughunt, "_detached_explore_worktree") as m_det, \
         mock.patch.object(bughunt.subprocess, "run", side_effect=fake_repro_run) as m_run:
        m_det.return_value.__enter__.return_value = fake_repro_wt
        built = bughunt._build_llm_findings(raw_items, {"scripts/dash.py"}, tmp_path, repo_dir=repo)
    assert m_run.call_count == 5  # forbidden bash command was never executed
    assert all(c == str(fake_repro_wt) for c in seen_cwds), seen_cwds
    assert all("gl-bughunt-repro-" in e.get("GREENLIGHT_HOME", "") for e in seen_env)
    assert all(e.get("GREENLIGHT_USAGE") == "off" for e in seen_env)
    by_title = {f["title"]: f for f in built}
    assert by_title["Fuzz crash seed 99"]["reproducible"] is True
    assert by_title["Fuzz crash seed 99"]["auto_pr"] is True
    assert by_title["Fuzz crash seed 99"]["repro_cmd"] == "python3 scripts/fuzz_backend.py --seed 99"
    assert "Host-verified repro_cmd failed" in by_title["Fuzz crash seed 99"]["details"]
    for non_repro in ("Passing repro cmd", "Skipped repro cmd", "Argparse rc 2 cmd", "ImportError cmd", "Forbidden shell cmd"):
        assert by_title[non_repro]["reproducible"] is False and by_title[non_repro]["auto_pr"] is False, non_repro


def test_phase3_tier_review_repair_demote_and_evidence(tmp_path):
    # 3.2a: _verification_gates uses verify_grade.classify_diff for web-tier non-HTML files (e.g. .cjs / brand svg)
    with mock.patch.object(bughunt.shutil, "which", return_value="/usr/bin/ruff"), \
         mock.patch.object(bughunt, "_has_playwright", return_value=True), \
         mock.patch.object(bughunt, "_has_playwright_browser", return_value=True), \
         mock.patch.object(bughunt.sys, "platform", "linux"):
        web_cjs = [g[0] for g in bughunt._verification_gates(["tests/test_dashboard.cjs"])]
        assert "test-js" in web_cjs and "test-webkit" in web_cjs, web_cjs
        py_only = [g[0] for g in bughunt._verification_gates(["scripts/dash.py", "tests/test_dash.py"])]
        assert "test-js" not in py_only and "test-webkit" not in py_only, py_only

    # Shared fake git/gh runner that records PR body and push attempts
    def _make_git_runner(touched_out: str, captured: dict):
        def _fake(cmd, **_kw):
            if cmd[0] == "git" and "rev-list" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr="")
            if cmd[0] == "git" and "diff" in cmd and "--name-only" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=touched_out, stderr="")
            if cmd[0] == "git" and "push" in cmd:
                captured["pushed"] = True
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[0] == "gh" and "pr" in cmd and "create" in cmd:
                if "--body" in cmd:
                    captured["pr_body"] = cmd[cmd.index("--body") + 1]
                return subprocess.CompletedProcess(cmd, 0, stdout="https://github.com/acme/gl/pull/99\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return _fake

    finding_app = bughunt.make_finding(
        oracle="js_error", track="fuzz", fixture="default",
        title="TypeError on narrow layout", summary="Cannot read width",
        where="app/dashboard.html", files=["app/dashboard.html"], reproducible=True,
    )

    # 3.2b: Review pass + app/ try-out evidence embedding + home-path sanitization
    cap_pass: dict = {}
    bq_pass = mock.Mock()
    bq_pass.review_and_grade_patch.return_value = {
        "ok": True, "verdict": "pass", "score": 4.4, "reviewer": "claude",
        "cross_model": True, "gates_failed": 0, "feedback": "",
        "summary_md": "Cross-model grade 4.4/5 checked in /Users/alice/greenlight",
    }
    bq_pass.collect_app_tryout_evidence.return_value = {
        "ran": True,
        "markdown": "| Theme | Diff |\n|---|---|\n| light | 0.12% |",
        "shots": ["light.png", "dark.png"],
        "checklist_suggestion": "- Check narrow 700px rail gutter",
    }
    with mock.patch.object(bughunt, "bq", bq_pass), \
         mock.patch.object(bughunt.subprocess, "run", side_effect=_make_git_runner("app/dashboard.html\ntests/test_dash.cjs\n", cap_pass)), \
         mock.patch.object(bughunt, "run_agent_with_fallback", return_value=("fixed", 0, "codex")), \
         mock.patch.object(bughunt, "verify_patch_worktree", return_value=(True, "all PASS")), \
         mock.patch.object(bughunt, "_gh_repo_args", return_value=["-R", "acme/gl"]):
        res = bughunt.patch_and_open_draft_pr(finding_app, repo_dir=tmp_path, base_ref="HEAD", run_dir=tmp_path)
    assert res["status"] == "opened" and res["score"] == 4.4 and res["evidence"]["ran"] is True, res
    assert cap_pass.get("pushed") is True
    body = cap_pass["pr_body"]
    assert "### Cross-model review & grade" in body and "Cross-model grade 4.4/5" in body
    assert "/Users/alice" not in body and "<home>" in body
    assert "### App try-out evidence" in body and "| light | 0.12% |" in body
    assert "### Suggested checklist addition" in body and "narrow 700px rail gutter" in body
    bq_pass.collect_app_tryout_evidence.assert_called_once()

    # 3.2c: PII / leak.re hit inside evidence/review blocks Draft PR fail-closed before push
    leak_home = tmp_path / "leak_home"
    leak_home.mkdir()
    (leak_home / "leak.re").write_text("TopSecretCodename\n")
    cap_leak: dict = {}
    bq_leak = mock.Mock()
    bq_leak.review_and_grade_patch.return_value = {
        "ok": True, "verdict": "pass", "score": 4.2, "reviewer": "claude",
        "cross_model": True, "gates_failed": 0, "feedback": "", "summary_md": "ok",
    }
    bq_leak.collect_app_tryout_evidence.return_value = {
        "ran": True, "markdown": "Leaked TopSecretCodename in table", "shots": [], "checklist_suggestion": "",
    }
    with mock.patch.dict(os.environ, {"GREENLIGHT_HOME": str(leak_home)}), \
         mock.patch.object(bughunt, "bq", bq_leak), \
         mock.patch.object(bughunt.subprocess, "run", side_effect=_make_git_runner("app/dashboard.html\ntests/test_dash.cjs\n", cap_leak)), \
         mock.patch.object(bughunt, "run_agent_with_fallback", return_value=("fixed", 0, "codex")), \
         mock.patch.object(bughunt, "verify_patch_worktree", return_value=(True, "all PASS")):
        res_leak = bughunt.patch_and_open_draft_pr(finding_app, repo_dir=tmp_path, base_ref="HEAD", run_dir=tmp_path)
    assert res_leak["status"] == "privacy_blocked" and not cap_leak.get("pushed"), res_leak

    # 3.2d: Review verdict == "repair" -> 1 targeted repair + re-verify -> second review passes (non-app skips evidence)
    finding_py = bughunt.make_finding(
        oracle="python_exception", track="backend_fuzz", fixture="backend",
        title="KeyError in dash", summary="missing key", where="scripts/dash.py:10",
        files=["scripts/dash.py"], reproducible=True,
    )
    cap_rep: dict = {}
    bq_rep = mock.Mock()
    bq_rep.review_and_grade_patch.side_effect = [
        {"ok": False, "verdict": "repair", "score": 3.1, "reviewer": "claude", "cross_model": True,
         "gates_failed": 1, "feedback": "Add empty-list boundary test", "summary_md": ""},
        {"ok": True, "verdict": "pass", "score": 4.5, "reviewer": "claude", "cross_model": True,
         "gates_failed": 0, "feedback": "", "summary_md": "Solid after repair 4.5/5"},
    ]
    agent_prompts: list[str] = []

    def _capture_agent(prompt, **_kw):
        agent_prompts.append(prompt)
        return ("done", 0, "codex")

    with mock.patch.object(bughunt, "bq", bq_rep), \
         mock.patch.object(bughunt.subprocess, "run", side_effect=_make_git_runner("scripts/dash.py\ntests/test_dash.py\n", cap_rep)), \
         mock.patch.object(bughunt, "run_agent_with_fallback", side_effect=_capture_agent), \
         mock.patch.object(bughunt, "verify_patch_worktree", return_value=(True, "all PASS")) as m_ver, \
         mock.patch.object(bughunt, "_gh_repo_args", return_value=["-R", "acme/gl"]):
        res_rep = bughunt.patch_and_open_draft_pr(finding_py, repo_dir=tmp_path, base_ref="HEAD", run_dir=tmp_path)
    assert res_rep["status"] == "opened" and res_rep["score"] == 4.5, res_rep
    assert bq_rep.review_and_grade_patch.call_count == 2
    assert m_ver.call_count == 2
    assert len(agent_prompts) == 2 and "Add empty-list boundary test" in agent_prompts[1]
    bq_rep.collect_app_tryout_evidence.assert_not_called()

    # 3.2e: Review verdict == "demote" -> no repair, no push, clean demoted_review outcome
    cap_dem: dict = {}
    bq_dem = mock.Mock()
    bq_dem.review_and_grade_patch.return_value = {
        "ok": False, "verdict": "demote", "score": 2.3, "reviewer": "claude",
        "cross_model": True, "gates_failed": 2, "feedback": "Masks symptom instead of root cause", "summary_md": "",
    }
    with mock.patch.object(bughunt, "bq", bq_dem), \
         mock.patch.object(bughunt.subprocess, "run", side_effect=_make_git_runner("scripts/dash.py\ntests/test_dash.py\n", cap_dem)), \
         mock.patch.object(bughunt, "run_agent_with_fallback", return_value=("fixed", 0, "codex")) as m_ag_dem, \
         mock.patch.object(bughunt, "verify_patch_worktree", return_value=(True, "all PASS")):
        res_dem = bughunt.patch_and_open_draft_pr(finding_py, repo_dir=tmp_path, base_ref="HEAD", run_dir=tmp_path)
    assert res_dem["status"] == "demoted_review" and res_dem["score"] == 2.3 and "Masks symptom" in res_dem["detail"], res_dem
    assert not cap_dem.get("pushed") and m_ag_dem.call_count == 1

    # 3.2f: Review verdict == "repair" that STILL fails on round 2 -> capped at 1 repair, demoted cleanly
    cap_dem2: dict = {}
    bq_dem2 = mock.Mock()
    bq_dem2.review_and_grade_patch.side_effect = [
        {"ok": False, "verdict": "repair", "score": 3.0, "reviewer": "claude", "cross_model": True,
         "gates_failed": 1, "feedback": "First issue", "summary_md": ""},
        {"ok": False, "verdict": "repair", "score": 3.2, "reviewer": "claude", "cross_model": True,
         "gates_failed": 1, "feedback": "Still failing rubric", "summary_md": ""},
    ]
    with mock.patch.object(bughunt, "bq", bq_dem2), \
         mock.patch.object(bughunt.subprocess, "run", side_effect=_make_git_runner("scripts/dash.py\ntests/test_dash.py\n", cap_dem2)), \
         mock.patch.object(bughunt, "run_agent_with_fallback", return_value=("fixed", 0, "codex")) as m_ag2, \
         mock.patch.object(bughunt, "verify_patch_worktree", return_value=(True, "all PASS")):
        res_dem2 = bughunt.patch_and_open_draft_pr(finding_py, repo_dir=tmp_path, base_ref="HEAD", run_dir=tmp_path)
    assert res_dem2["status"] == "demoted_review" and res_dem2["score"] == 3.2 and not cap_dem2.get("pushed"), res_dem2
    assert bq_dem2.review_and_grade_patch.call_count == 2 and m_ag2.call_count == 2

    # A prebuilt command can never be promoted to a review, even with other permission flags.
    for eng, args in (("codex", ["exec", "--dangerously-bypass-approvals-and-sandbox", "-"]),
                      ("codex", ["exec", "-c", "sandbox_mode=workspace-write", "-"]),
                      ("claude", ["-p", "--permission-mode", "bypassPermissions", "--tools", "Bash"]),
                      ("agy", ["--dangerously-skip-permissions"])):
        try:
            bughunt._augment_agent_cmd(eng, [eng, *args], mode="review", add_dirs=[tmp_path], cwd=tmp_path)
        except ValueError as exc:
            assert "fresh restricted command" in str(exc)
        else:
            raise AssertionError(eng)

    # 3.2h: _format_pr_quality_sections does not duplicate ### headings when summary_md/evidence_md already have them
    q_md = bughunt._format_pr_quality_sections(
        tmp_path,
        review_summary_md="### Cross-model review\nScore 4.6/5",
        evidence_md="### App Try-Out Evidence\n| light | 0.0% |",
        checklist_suggestion="- Check narrow rail",
    )
    assert q_md.count("### Cross-model review") == 1
    assert q_md.count("### App Try-Out Evidence") == 1
    assert "### App try-out evidence" not in q_md
    assert "### Suggested checklist addition" in q_md


def test_phase3_reaper_diag_telemetry_and_html_dossier(tmp_path):
    # 3.3a: PR reaper runs BEFORE discovery in run_nightly, --skip-reap bypasses it, and latest.html renders
    diag_home = tmp_path / "gl_home"
    diag_home.mkdir()
    call_order: list[str] = []
    fake_bq = mock.Mock()

    def _fake_reap(repo_dir, *, base_ref, dry_run, label):
        call_order.append("pr_reaper")
        assert label == bughunt.PR_LABEL
        return [{"pr": 12, "action": "would_close" if dry_run else "closed", "reason": "passes on main"}]

    def _fake_render(run_dir, ranked, pr_outcomes, metrics, track_status, *, evidence_map=None, latest_path=None):
        call_order.append("render_html")
        out_p = Path(run_dir) / "report.html"
        out_p.write_text("<html>nightly</html>")
        if latest_path is not None:
            Path(latest_path).write_text("<html>latest</html>")
        return out_p

    fake_bq.reap_fixed_draft_prs.side_effect = _fake_reap
    fake_bq.render_nightly_html.side_effect = _fake_render

    def _fake_baseline(_repo):
        call_order.append("baseline")
        return []

    with mock.patch.dict(os.environ, {"GREENLIGHT_HOME": str(diag_home)}), \
         mock.patch.object(bughunt, "bq", fake_bq), \
         mock.patch.object(bughunt, "run_baseline", side_effect=_fake_baseline), \
         mock.patch.object(bughunt, "run_swift_sanitizer", return_value=[]), \
         mock.patch.object(bughunt, "run_diff_fuzz", return_value=[]), \
         mock.patch.object(bughunt, "run_backend_fuzz", return_value=[]), \
         mock.patch.object(bughunt, "run_diag_track", return_value=([], [])), \
         mock.patch.object(bughunt, "run_fuzz_matrix", return_value=([], {})), \
         mock.patch.object(bughunt, "fetch_open_pr_fingerprints", return_value=set()), \
         mock.patch.object(bughunt, "sync_closed_pr_suppressions", return_value=set()), \
         mock.patch.object(bughunt.sys, "argv", [
             "bughunt.py", "run", "--dry-run", "--skip-llm", "--base", "HEAD", "--fixtures", "default",
         ]):
        assert bughunt.main() == 0

    assert call_order[:2] == ["pr_reaper", "baseline"], call_order
    assert "render_html" in call_order
    assert (diag_home / "bughunt" / "latest.html").is_file()
    latest_md = (diag_home / "bughunt" / "latest.md").read_text()
    assert "`pr_reaper`:** `ok`" in latest_md and "would_close=1" in latest_md, latest_md

    # --skip-reap skips bq.reap_fixed_draft_prs cleanly
    fake_bq.reap_fixed_draft_prs.reset_mock()
    ts: dict = {}
    bughunt._run_reaper_phase(argparse.Namespace(skip_reap=True, dry_run=False), "HEAD", ts)
    assert ts["pr_reaper"]["status"] == "skipped"
    fake_bq.reap_fixed_draft_prs.assert_not_called()

    # Graceful skip when bq is None
    st_none: dict = {}
    with mock.patch.object(bughunt, "bq", None):
        assert bughunt.run_pr_reaper(tmp_path, status_out=st_none) == []
        assert st_none["status"] == "skipped"
        assert bughunt._maybe_render_html_dossier(tmp_path, [], [], {}, {}) is None

    # 3.3b: Granular diag.event telemetry has zero dropped fields and zero free text/paths
    with mock.patch.dict(os.environ, {"GREENLIGHT_HOME": str(diag_home)}):
        bughunt._emit_bughunt_diag(
            "patch",
            status="ok",
            tier="web",
            outcome="opened",
            verdict="pass",
            engine="/Users/alice/bad path",  # must be filtered out, never written
            score=4.5,
            round=1,
            gates_failed=0,
        )
    events_path = diag_home / "diag" / "events.jsonl"
    assert events_path.is_file()
    bughunt_events = [
        json.loads(line)
        for line in events_path.read_text().splitlines()
        if line.strip() and json.loads(line).get("kind") == "bughunt"
    ]
    phases = {ev.get("phase") for ev in bughunt_events}
    assert {"pr_reaper", "baseline", "summary", "patch"} <= phases, phases
    for ev in bughunt_events:
        assert ev.get("dropped") is None, f"unexpected dropped fields in diag event: {ev}"
        raw_ev = json.dumps(ev)
        assert "/Users/" not in raw_ev and "/home/" not in raw_ev, raw_ev
    patch_ev = next(ev for ev in bughunt_events if ev.get("phase") == "patch" and ev.get("outcome") == "opened")
    assert "engine" not in patch_ev and patch_ev["score"] == 4.5 and patch_ev["tier"] == "web"


def test_phase3_review_mode_hardening_repro_isolation_and_disk_gate(signed_in_agents, tmp_path):
    # Former sanitization probes must now be rejected outright, including aliases and attached values.
    for cmd in (
        ["agy", "--mode", "accept-edits", "--mode=auto", "--dangerously-skip-permissions", "--add-dir", "/tmp", "--approve-for-me"],
        ["claude", "-p", "--permission-mode", "bypassPermissions", "--allowedTools", "Bash", "--add-dir", "/tmp"],
        ["gemini", "--approval-mode", "yolo", "--approval-mode=auto_edit", "--skip-trust", "--add-dir", "/tmp"],
        ["opencode", "run", "--auto", "-s", "sess1", "--approve-for-me"],
        ["codex", "exec", "-s", "danger-full-access", "--add-dir", "/tmp", "--approve-for-me", "-"],
        ["pi", "-p"], ["unknown-harness", "-p"],
    ):
        try:
            bughunt._augment_agent_cmd(cmd[0], cmd, mode="review")
        except ValueError as exc:
            assert "fresh restricted command" in str(exc)
        else:
            raise AssertionError(f"accepted a prebuilt review command for {cmd[0]}")

    # Both a hand-picked unsupported runner and a list with no eligible fallback fail closed.
    for agents in (["pi", "agy"], ["codex"], ["opencode", "gemini"], ["unknown-harness"]):
        with mock.patch.object(bughunt.subprocess, "run") as run:
            out, rc, eng = bughunt.run_agent_with_fallback("Review diff", cwd=tmp_path, agents=agents, mode="review")
        assert rc != 0 and eng == "none" and "prompt-only" in out
        run.assert_not_called()

    # Keep NDJSON and restricted argv coverage for a simulated capable runner. Pi is rejected before argv.
    seen_argv_calls: list[tuple[str, bool]] = []
    real_argv = bughunt.harness.argv

    def _spy_argv(name, text, **kw):
        assert kw["review"] is True
        seen_argv_calls.append((name, kw.get("tools", True)))
        return real_argv(name, text, **kw)

    agy_stream = "\n".join([
        json.dumps({"event": "thought", "text": "thinking"}),
        json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": '{"verdict":"pass"}'}}),
    ])
    with mock.patch.dict(bughunt.harness.REVIEW_CONTROLS, {"agy": ["--synthetic-no-tools"]}), \
         mock.patch.object(bughunt.harness, "argv", side_effect=_spy_argv), \
         mock.patch.object(bughunt.subprocess, "run", return_value=subprocess.CompletedProcess(["agy"], 0, agy_stream, "")):
        out, rc, eng = bughunt.run_agent_with_fallback("Review diff", cwd=tmp_path, agents=["pi", "agy"], mode="review")
    assert rc == 0 and eng == "agy" and out == '{"verdict":"pass"}', (out, rc, eng)
    assert seen_argv_calls == [("agy", False)], seen_argv_calls

    # 3. _run_reaper_phase blocks cleanly on disk_ok=False without invoking reap_fixed_draft_prs
    fake_bq = mock.Mock()
    ts: dict = {}
    with mock.patch.object(bughunt, "bq", fake_bq):
        res_disk = bughunt._run_reaper_phase(
            argparse.Namespace(skip_reap=False, dry_run=False), "HEAD", ts, disk_ok=False, free_gb=1.25,
        )
    assert res_disk == [] and ts["pr_reaper"]["status"] == "blocked" and "1.25" in ts["pr_reaper"]["detail"]
    fake_bq.reap_fixed_draft_prs.assert_not_called()

    # 4. _validate_repro_target excludes UI_SUITES; _verify_llm_repro_cmd isolates env + kills tmux
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    for fname in ("test_uitest.py", "test_uitest_l1.py", "test_uitest_palette.py", "test_repro_iso.py"):
        (repo / "tests" / fname).write_text("import sys; sys.exit(1)\n")
    assert bughunt._parse_safe_repro_cmd("python3 tests/test_uitest.py", repo_dir=repo) is None
    assert bughunt._parse_safe_repro_cmd("python3 tests/test_uitest_l1.py", repo_dir=repo) is None
    assert bughunt._parse_safe_repro_cmd("python3 tests/test_uitest_palette.py", repo_dir=repo) is None
    assert bughunt._parse_safe_repro_cmd("python3 tests/test_repro_iso.py", repo_dir=repo) is not None

    captured_env: dict[str, str] = {}
    captured_dirs: dict[str, bool] = {}
    tmux_killed: list[str] = []

    @contextlib.contextmanager
    def _fake_wt(_repo):
        yield repo

    def _fake_repro_run(cmd, *, cwd, env, capture_output, text, timeout):
        captured_env.update(env)
        captured_dirs["home"] = Path(env["GREENLIGHT_HOME"]).is_dir()
        captured_dirs["dev"] = Path(env["GREENLIGHT_DEV_HOME"]).is_dir()
        return subprocess.CompletedProcess(cmd, 1, "", "AssertionError: boom")

    with mock.patch.dict(os.environ, {"GREENLIGHT_RUN": "parent-run"}), \
         mock.patch.object(bughunt, "_detached_explore_worktree", side_effect=_fake_wt), \
         mock.patch.object(bughunt.subprocess, "run", side_effect=_fake_repro_run), \
         mock.patch.object(bughunt, "_kill_tmux_socket", side_effect=lambda s: tmux_killed.append(s)):
        ok_rep, disp, detail = bughunt._verify_llm_repro_cmd({"repro_cmd": "python3 tests/test_repro_iso.py"}, repo_dir=repo)
    assert ok_rep is True and disp == "python3 tests/test_repro_iso.py" and "AssertionError" in detail
    assert captured_dirs == {"home": True, "dev": True}
    assert "GREENLIGHT_RUN" not in captured_env
    assert captured_env["GREENLIGHT_ME"] == "octo" and captured_env["GREENLIGHT_ADE"] == "native"
    assert captured_env["GREENLIGHT_USAGE"] == "off"
    assert captured_env["GREENLIGHT_TMUX_SOCKET"].startswith("gl-repro-")
    assert tmux_killed == [captured_env["GREENLIGHT_TMUX_SOCKET"]]

    # 5. _detached_explore_worktree cleans up with remove --force + prune on add timeout
    wt_calls: list[list[str]] = []

    def _fake_wt_timeout(cmd, *a, **kw):
        wt_calls.append(list(cmd))
        if "add" in cmd:
            raise subprocess.TimeoutExpired(cmd, 60)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with mock.patch.object(bughunt.subprocess, "run", side_effect=_fake_wt_timeout):
        try:
            with bughunt._detached_explore_worktree(tmp_path):
                pass
        except subprocess.TimeoutExpired:
            pass
        else:
            raise AssertionError("expected TimeoutExpired")
    assert any("remove" in c and "--force" in c for c in wt_calls), wt_calls
    assert any("prune" in c for c in wt_calls), wt_calls


def test_swift_env_picks_xcode_with_the_plugin_else_clt_with_app_sdk_sh(tmp_path):
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    xcode = tmp_path / "Xcode.app" / "Contents" / "Developer"
    with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(bughunt.uitest, "XCODE_DEV", xcode):
        os.environ.pop("SDKROOT", None)
        # No picker (an old checkout): the plain Command Line Tools env
        env = bughunt.uitest.swift_env(repo)
        assert env["DEVELOPER_DIR"] == "/Library/Developer/CommandLineTools" and "SDKROOT" not in env
        (repo / "app" / "sdk.sh").write_text("echo /fake/SDKs/MacOSX26.5.sdk\n")
        assert bughunt.uitest.swift_env(repo)["SDKROOT"] == "/fake/SDKs/MacOSX26.5.sdk"
        # A failing or odd picker leaves SDKROOT unset rather than wrong
        (repo / "app" / "sdk.sh").write_text("echo nonsense\n")
        assert "SDKROOT" not in bughunt.uitest.swift_env(repo)
        (repo / "app" / "sdk.sh").write_text("exit 3\n")
        assert "SDKROOT" not in bughunt.uitest.swift_env(repo)
        # An explicit SDKROOT wins without running the picker
        (repo / "app" / "sdk.sh").write_text("echo /fake/other.sdk\n")
        os.environ["SDKROOT"] = "/mine.sdk"
        assert bughunt.uitest.swift_env(repo)["SDKROOT"] == "/mine.sdk"
        # Xcode with SwiftUI's macro plugin + xcrun success: picks Xcode's SDKROOT, strips stale SDKROOT from probe
        plugin = xcode / "Platforms/MacOSX.platform/Developer/usr/lib/swift/host/plugins/libSwiftUIMacros.dylib"
        plugin.parent.mkdir(parents=True)
        plugin.write_bytes(b"")
        seen_probe_envs: list[dict[str, str]] = []
        real_run = subprocess.run

        def _fake_run(cmd, *a, **kw):
            if cmd[:1] == ["xcrun"]:
                seen_probe_envs.append(dict(kw.get("env") or {}))
                return subprocess.CompletedProcess(cmd, 0, "/fake/Xcode/MacOSX27.0.sdk\n", "")
            return real_run(cmd, *a, **kw)

        os.environ["SDKROOT"] = "/stale/clt.sdk"
        with mock.patch.object(bughunt.uitest.subprocess, "run", side_effect=_fake_run):
            env = bughunt.uitest.swift_env(repo)
        assert env["DEVELOPER_DIR"] == str(xcode) and env["SDKROOT"] == "/fake/Xcode/MacOSX27.0.sdk"
        assert seen_probe_envs and "SDKROOT" not in seen_probe_envs[0] and seen_probe_envs[0]["DEVELOPER_DIR"] == str(xcode)

        # Xcode plugin present but xcrun fails (e.g. unaccepted Xcode license): falls back to CLT + app/sdk.sh
        os.environ.pop("SDKROOT", None)
        (repo / "app" / "sdk.sh").write_text("echo /fake/SDKs/MacOSX26.5.sdk\n")

        def _fake_run_fail(cmd, *a, **kw):
            if cmd[:1] == ["xcrun"]:
                return subprocess.CompletedProcess(cmd, 69, "", "Xcode license not accepted")
            return real_run(cmd, *a, **kw)

        with mock.patch.object(bughunt.uitest.subprocess, "run", side_effect=_fake_run_fail):
            env = bughunt.uitest.swift_env(repo)
        assert env["DEVELOPER_DIR"] == "/Library/Developer/CommandLineTools" and env["SDKROOT"] == "/fake/SDKs/MacOSX26.5.sdk"


def test_nightly_pull_aborts_on_a_diverged_copy(tmp_path):
    # A copy that has diverged from origin (here: a rewritten history) can't fast-forward; hunting it would test stale code.
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(tmp_path / "origin.git")], check=True)
    for name in ("repo", "other"):
        subprocess.run(["git", "clone", "-q", str(tmp_path / "origin.git"), str(tmp_path / name)], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "init"], cwd=tmp_path / "repo", check=True)
    subprocess.run(["git", "push", "-q", "origin", "HEAD:refs/heads/main"], cwd=tmp_path / "repo", check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "rewritten"], cwd=tmp_path / "other", check=True)
    subprocess.run(["git", "push", "-q", "-f", "origin", "HEAD:refs/heads/main"], cwd=tmp_path / "other", check=True)
    baseline = mock.Mock(return_value=[])
    argv = ["bughunt.py", "run", "--skip-sanitizer", "--skip-diff-fuzz", "--dry-run", "--skip-llm", "--pull", "--base", "origin/main", "--fixtures", "default"]
    with (
        mock.patch.object(bughunt, "ROOT", tmp_path / "repo"),
        mock.patch.object(bughunt, "run_baseline", baseline),
        mock.patch.object(bughunt, "run_backend_fuzz", return_value=[]),
        mock.patch.object(bughunt, "run_fuzz_matrix", return_value=([], {})),
        mock.patch.object(bughunt, "run_llm_explorer", return_value=[]),
        mock.patch.object(bughunt, "fetch_open_pr_fingerprints", return_value=set()),
        mock.patch.object(bughunt, "get_recent_commits", return_value=([], set())),
        mock.patch.object(bughunt.sys, "argv", argv),
    ):
        assert bughunt.main() == 1
    baseline.assert_not_called()


def test_patch_cleanup_survives_a_broken_worktree_so_a_retry_can_reuse_the_branch(tmp_path):
    # The patch agent can leave its worktree without a .git file (even with unmerged commits on the branch);
    # teardown must still drop the registration and the branch, or the next attempt dies with rc 128.
    git = ["git", "-C", str(tmp_path / "repo"), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path / "repo")], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    seen = {}

    def break_worktree(*_a, **kw):
        seen["wt"], seen["branch"] = kw["cwd"], subprocess.run(
            ["git", "-C", str(kw["cwd"]), "branch", "--show-current"], capture_output=True, text=True, check=True,
        ).stdout.strip()
        wt_git = ["git", "-C", str(kw["cwd"]), "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run([*wt_git, "commit", "-q", "--allow-empty", "-m", "unmerged fix"], check=True)
        (kw["cwd"] / ".git").unlink()
        raise RuntimeError("agent crashed")

    finding = {"fingerprint": "face1234cafe", "title": "t", "priority": 1, "oracle": "o", "track": "t", "fixture": "none", "summary": "s", "where": "x"}
    with mock.patch.object(bughunt, "run_agent_with_fallback", side_effect=break_worktree), contextlib.suppress(RuntimeError):
        bughunt.patch_and_open_draft_pr(finding, repo_dir=tmp_path / "repo", base_ref="main", run_dir=tmp_path)
    porcelain = subprocess.run([*git, "worktree", "list", "--porcelain"], capture_output=True, text=True, check=True).stdout
    assert seen["wt"].name not in porcelain, porcelain
    assert not subprocess.run([*git, "branch", "--list", seen["branch"]], capture_output=True, text=True, check=True).stdout.strip()
    retry = subprocess.run([*git, "worktree", "add", "-B", seen["branch"], str(tmp_path / "retry"), "main"], capture_output=True, text=True)
    assert retry.returncode == 0, retry.stderr


def test_patch_cleanup_healthy_teardown_drops_branch_without_repo_wide_prune(tmp_path):
    # When `worktree remove --force` succeeds, teardown drops the fix worktree and its local branch
    # without running repo-wide `git worktree prune` (matching `_detached_explore_worktree`).
    git = ["git", "-C", str(tmp_path / "repo"), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path / "repo")], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    other_wt = tmp_path / "other-wt"
    subprocess.run([*git, "worktree", "add", "-q", "--detach", str(other_wt), "main"], check=True)
    shutil.rmtree(other_wt)  # simulate an unrelated missing worktree (e.g. unmounted path)
    seen = {}

    def healthy_no_fix(*_a, **kw):
        seen["wt"], seen["branch"] = kw["cwd"], subprocess.run(
            ["git", "-C", str(kw["cwd"]), "branch", "--show-current"], capture_output=True, text=True, check=True,
        ).stdout.strip()
        return ("no changes", 0, "claude")

    finding = {"fingerprint": "abcd1234beef", "title": "t", "priority": 1, "oracle": "o", "track": "t", "fixture": "none", "summary": "s", "where": "x"}
    with mock.patch.object(bughunt, "run_agent_with_fallback", side_effect=healthy_no_fix):
        res = bughunt.patch_and_open_draft_pr(finding, repo_dir=tmp_path / "repo", base_ref="main", run_dir=tmp_path)
    assert res["status"] == "no_fix"
    porcelain = subprocess.run([*git, "worktree", "list", "--porcelain"], capture_output=True, text=True, check=True).stdout
    assert seen["wt"].name not in porcelain, porcelain
    assert other_wt.name in porcelain, porcelain  # unrelated missing worktree was NOT pruned
    assert not subprocess.run([*git, "branch", "--list", seen["branch"]], capture_output=True, text=True, check=True).stdout.strip()


def test_agy_fallback_passes_valid_model_flag_for_explorer_and_patcher(gl_home, signed_in_agents, tmp_path, monkeypatch):
    # Nightly bughunt falling back to agy (claude/codex capped) with no harnesses.agy.model configured
    # must pass a valid --model flag for both explore (llm_diff) and patcher invocations.
    monkeypatch.setattr(bughunt, "CONFIG", bughunt.harness.CONFIG)
    agy_reply = '```bughunt-json\n{"findings": [], "meta": {"checks_run": 1, "fixtures_tested": ["default"]}}\n```'
    agy_ok = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": agy_reply}})
    seen_cmds: list[list[str]] = []

    def _fake_run(cmd, **_kw):
        if Path(cmd[0]).name == "agy":
            seen_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, agy_ok, "")
        return subprocess.CompletedProcess(cmd, 1, "", "")

    with mock.patch.dict(bughunt.CONFIG, {
        "agents": ["claude", "codex", "agy"],
        "harnesses": {"claude": {"bypass": True}, "codex": {"bypass": True}, "agy": {"bypass": True}},
        "model_fallbacks": {},
    }), mock.patch.object(bughunt.harness, "installed", side_effect=lambda name: name in ("claude", "codex", "agy")):
        bughunt.harness.record_limit("claude", "You've hit your usage limit")
        bughunt.harness.record_limit("codex", "You've hit your weekly usage limit")

        for mode in ("explore", "patch"):
            cands = bughunt.agent_candidates(None, mode)
            assert cands == [("agy", bughunt.harness.DEFAULT_AGY_MODEL, None)], (mode, cands)
            seen_cmds.clear()
            with mock.patch.object(bughunt.subprocess, "run", side_effect=_fake_run):
                out, rc, eng = bughunt.run_agent_with_fallback(f"run {mode}", cwd=tmp_path, mode=mode)
            assert rc == 0 and eng == "agy" and out == agy_reply, (mode, rc, eng, out)
            assert len(seen_cmds) == 1 and "--model" in seen_cmds[0], seen_cmds
            model_val = seen_cmds[0][seen_cmds[0].index("--model") + 1]
            assert model_val == bughunt.harness.DEFAULT_AGY_MODEL
            assert bughunt.harness.MODEL_RE.fullmatch(model_val)

        # Bare "agy" in model_fallbacks.bughunt also resolves to a valid model without duplicates
        bughunt.CONFIG["model_fallbacks"] = {"bughunt": ["agy"]}
        assert bughunt.agent_candidates(None, "explore") == [("agy", bughunt.harness.DEFAULT_AGY_MODEL, None)]

        # Explicit model_fallbacks.bughunt pin is respected
        bughunt.CONFIG["model_fallbacks"] = {"bughunt": ["agy:claude-opus-5-5-high"]}
        seen_cmds.clear()
        with mock.patch.object(bughunt.subprocess, "run", side_effect=_fake_run):
            _, rc, eng = bughunt.run_agent_with_fallback("run pinned", cwd=tmp_path, mode="patch")
        assert rc == 0 and eng == "agy"
        assert seen_cmds[0][seen_cmds[0].index("--model") + 1] == "claude-opus-5-5-high"

        # Explicit harnesses.agy.model is respected
        bughunt.CONFIG["model_fallbacks"] = {}
        bughunt.CONFIG["harnesses"]["agy"]["model"] = "gemini-4-neon-high"
        seen_cmds.clear()
        with mock.patch.object(bughunt.subprocess, "run", side_effect=_fake_run):
            _, rc, eng = bughunt.run_agent_with_fallback("run configured", cwd=tmp_path, agents=["agy"], mode="explore")
        assert rc == 0 and eng == "agy"
        assert seen_cmds[0][seen_cmds[0].index("--model") + 1] == "gemini-4-neon-high"

        # End-to-end through run_llm_explorer (Track B llm_diff) when falling back to agy without harnesses.agy.model
        del bughunt.CONFIG["harnesses"]["agy"]["model"]
        run_dir = tmp_path / "run"
        run_dir.mkdir()
        status_out: dict = {}
        seen_cmds.clear()

        @contextlib.contextmanager
        def _fake_explore_wt(_repo):
            yield tmp_path

        with mock.patch.object(bughunt.sys, "platform", "darwin"), \
             mock.patch.object(bughunt, "_detached_explore_worktree", side_effect=_fake_explore_wt), \
             mock.patch.object(bughunt, "_get_recent_diff_stat", return_value=""), \
             mock.patch.object(bughunt, "_load_track_b_context", return_value=""), \
             mock.patch.object(bughunt.subprocess, "run", side_effect=_fake_run):
            findings = bughunt.run_llm_explorer(tmp_path, [], set(), run_dir, status_out=status_out)
        assert findings == [] and status_out.get("status") == "ok", status_out
        assert len(seen_cmds) == 1 and "--model" in seen_cmds[0], seen_cmds
        assert seen_cmds[0][seen_cmds[0].index("--model") + 1] == bughunt.harness.DEFAULT_AGY_MODEL
        log_text = (run_dir / "llm-explorer.log").read_text()
        assert "engine=agy rc=0 status=ok" in log_text, log_text


def test_run_backend_fuzz_uses_fresh_subprocess_when_not_in_sys_modules(tmp_path):
    """Nightly --pull updates scripts/ on disk after bughunt.py already imported greenlight/ade_common;
    run_backend_fuzz must run fuzz_backend.py in a real fresh subprocess so stale parent sys.modules never leak."""
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "ade_common.py").write_text("def agent_said():\n    return 'fresh-from-disk'\n", encoding="utf-8")
    stub = scripts_dir / "fuzz_backend.py"
    stub.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parent))\n"
        "import ade_common\n"
        "assert ade_common.agent_said() == 'fresh-from-disk'\n"
        "mode = os.environ.get('STUB_MODE', 'finding')\n"
        "seed = sys.argv[sys.argv.index('--seed') + 1]\n"
        "assert '--json' in sys.argv\n"
        "if mode == 'clean':\n"
        "    print('[]')\n"
        "    sys.exit(0)\n"
        "if mode == 'empty_fail':\n"
        "    print('[]')\n"
        "    sys.stderr.write('unexpected exit 1\\n')\n"
        "    sys.exit(1)\n"
        "if mode == 'bad_json':\n"
        "    print('x' * 2000 + 'partial-stdout-payload')\n"
        "    sys.stderr.buffer.write(b'\\xff\\xfeImportError: boom\\n')\n"
        "    sys.exit(2)\n"
        "print(json.dumps([{\n"
        "    'oracle': 'python_exception', 'track': 'backend_fuzz', 'fixture': 'tmux_bridge',\n"
        "    'title': f'TOCTOU crash seed={seed}', 'summary': 'boom', 'details': 'tb',\n"
        "    'where': 'scripts/ade_basement.py:152:tmux', 'reproducible': True,\n"
        "    'repro_cmd': f'python3 scripts/fuzz_backend.py --seed {seed} --suite tmux_bridge',\n"
        "}]))\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )

    saved_fb = sys.modules.pop("fuzz_backend", None)
    # Plant a stale ade_common in parent sys.modules (simulating pre-pull import) without agent_said
    stale_ade_common = type(sys)("ade_common")
    try:
        with mock.patch.object(bughunt, "ROOT", tmp_path), \
             mock.patch.dict(sys.modules, {"ade_common": stale_ade_common}):
            # Real subprocess: ignores stale parent ade_common, parses exit-1 JSON findings
            with mock.patch.dict(os.environ, {"STUB_MODE": "finding"}):
                hits = bughunt.run_backend_fuzz(seed=20261218)
            assert len(hits) == 1 and hits[0]["title"] == "TOCTOU crash seed=20261218" and hits[0]["reproducible"] is True
            assert "fuzz_backend" not in sys.modules  # stayed out-of-process

            # Real subprocess: clean exit 0 with empty JSON list -> no findings
            with mock.patch.dict(os.environ, {"STUB_MODE": "clean"}):
                assert bughunt.run_backend_fuzz(seed=7) == []

            # Real subprocess: exit 1 with empty JSON list -> harness_error (never silently dropped)
            with mock.patch.dict(os.environ, {"STUB_MODE": "empty_fail"}):
                empty_fail = bughunt.run_backend_fuzz(seed=8)
            assert len(empty_fail) == 1 and empty_fail[0]["oracle"] == "harness_error"
            assert "unexpected exit 1" in empty_fail[0]["details"]

            # Real subprocess: abnormal exit with both stderr and stdout -> harness_error keeps both
            with mock.patch.dict(os.environ, {"STUB_MODE": "bad_json"}):
                err_hits = bughunt.run_backend_fuzz(seed=9)
            assert len(err_hits) == 1 and err_hits[0]["oracle"] == "harness_error"
            assert "ImportError: boom" in err_hits[0]["details"]
            assert "partial-stdout-payload" in err_hits[0]["details"]

            # TimeoutExpired -> harness_error with decoded partial output
            with mock.patch.object(
                bughunt.subprocess, "run",
                side_effect=subprocess.TimeoutExpired(["python3"], 180, output=b"partial-out", stderr=b"partial-err"),
            ):
                to_hits = bughunt.run_backend_fuzz(seed=10)
            assert len(to_hits) == 1 and to_hits[0]["oracle"] == "harness_error"
            assert "timed out" in to_hits[0]["title"]
            assert "partial-err" in to_hits[0]["details"] and "partial-out" in to_hits[0]["details"]

            # Real OSError (missing executable) -> harness_error
            with mock.patch.object(bughunt.sys, "executable", str(tmp_path / "no-such-python")):
                os_hits = bughunt.run_backend_fuzz(seed=11)
            assert len(os_hits) == 1 and os_hits[0]["oracle"] == "harness_error"
            assert "FileNotFoundError" in os_hits[0]["title"]
    finally:
        if saved_fb is not None:
            sys.modules["fuzz_backend"] = saved_fb


def test_baseline_check_runs_again_before_it_calls_main_broken(tmp_path):
    no_net = "error: Request failed after 3 retries in 9.2s\n  Caused by: Failed to fetch: `https://pypi.org/simple/mypy/`"
    timeout = subprocess.TimeoutExpired(["make"], 1200, output=b"partial")

    def check(*results):
        runs = [r if isinstance(r, Exception) else subprocess.CompletedProcess([], r[0], stdout=r[1], stderr="") for r in results]
        with mock.patch.object(bughunt.subprocess, "run", side_effect=runs) as m:
            rc, outcome, broken, _out = bughunt._check_twice(["make", "x"], tmp_path, {"A": "1"}, 1200)
        return rc, outcome, broken, [c.kwargs["env"].get("UV_OFFLINE") for c in m.call_args_list]

    assert check((0, "ok"))[0] == 0
    assert check((2, "boom"), (2, "boom")) == (2, "failed on main (exit 2)", True, [None, None])
    assert check((2, "boom"), (0, "ok")) == (2, "failed once, then passed", False, [None, None])
    assert check(timeout) == (124, "didn't finish in 20 min", False, [None])
    # No network at night: the second run uses uv's cache, and only its result counts.
    assert check((2, no_net), (0, "ok"))[0] == 0
    assert check((2, no_net), (1, "FAIL tests/test_x.py")) == (1, "failed on main (exit 1)", True, [None, "1"])
    assert check((2, no_net), (2, "hint: Packages were unavailable because the network was disabled."))[1:3] == ("couldn't run without a network", False)


def test_nightly_pings_only_about_what_no_earlier_night_found(tmp_path):
    def finding(title, oracle="baseline_regression"):
        return bughunt.make_finding(oracle=oracle, track="t", title=title, summary=title, reproducible=True)

    for run, found in (("night1", [finding("179 hangs of 3s or more, p95 51.7s", "hang")]), ("night2", [finding("Mine")])):
        (tmp_path / run).mkdir()
        (tmp_path / run / "findings.json").write_text(json.dumps({"findings": found}))
    (tmp_path / "night0").mkdir()
    (tmp_path / "night0" / "findings.json").write_text("{cut off")
    ranked = [finding("181 hangs of 3s or more, p95 48s", "hang"), finding("Mine"), finding("Row 3 clipped", "layout_issue")]
    new = bughunt._new_findings(tmp_path / "night2", ranked)
    assert [f["title"] for f in new] == ["Mine"], new  # the hangs are old news, the layout one isn't worth a ping

    import greenlight as _gl
    with mock.patch.object(_gl, "ping") as m_ping:
        assert bughunt._notify_run_summary([], {}, ranked, []) is False and not m_ping.called
        assert bughunt._notify_run_summary([], {}, ranked, new) is True
        assert "1 new: Mine" in m_ping.call_args[0][0]


def test_nightly_opens_no_prs_unless_asked():
    args = plistlib.loads(bughunt.build_launchd_plist(ROOT, hour=2, minute=30).encode())["ProgramArguments"]
    assert args[args.index("--max-prs") + 1] == "0"
