import os, sys; sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
if __name__ != "__main__":
    import pytest
    pytest.skip("standalone test script; CI runs it in its own process", allow_module_level=True)
import tempfile; os.environ.update(GREENLIGHT_HOME=tempfile.mkdtemp(), GREENLIGHT_ME="octo", GREENLIGHT_MEMORY=tempfile.mkdtemp())  # never the real ~/.greenlight
import contextlib, copy, io, json, pathlib, subprocess, time
from unittest import TestCase, mock
import ci_intel, ws_state

HOME = pathlib.Path(os.environ["GREENLIGHT_HOME"])
assert ci_intel.STATE == HOME and ws_state.STATE == HOME


def reset():
    ci_intel.LEDGER.unlink(missing_ok=True)
    for f in ci_intel.LOGS.glob("*.log") if ci_intel.LOGS.exists() else []:
        f.unlink()
    (HOME / "config.json").unlink(missing_ok=True)
    (HOME / "decisions.jsonl").unlink(missing_ok=True)


# ---- normalization & signature stability

a = """2026-11-30T10:01:02.123Z Running tests on runner-abc1234
ERROR at /tmp/pytest-of-ci/pytest-7/test_x0/conf.py:41: connection to localhost:51234 failed, object at 0x7ffd1234abcd
  sha 3f9c2e1a7b and request 9b2c3d4e-1111-2222-3333-444455556666 took 1532ms
FAILED tests/test_api.py::test_fetch[case1] - AssertionError: assert 1 == 2
Cleaning up project directory"""
b = """2026-12-01T22:59:59Z Running tests on runner-ffe9876
ERROR at /tmp/pytest-of-ci/pytest-99/test_x3/conf.py:58: connection to localhost:40001 failed, object at 0x55aa0000beef
  sha 77aa88bb99 and request 00000000-aaaa-bbbb-cccc-ddddeeeeffff took 12ms
FAILED tests/test_api.py::test_fetch[case1] - AssertionError: assert 1 == 2
Cleaning up project directory"""
assert ci_intel.normalize("12:01:02 at 0xdeadbeef /tmp/abc/x.py:12 localhost:8080 3f9c2e1a7b took 15ms") == \
    ci_intel.normalize("23:59:00 at 0x1 /tmp/zzz/x.py:999 localhost:1234 abcdef1234 took 2s")
assert ci_intel.normalize("line 12 of x.go:44:7") == "line <n> of x.go:<n>"
ca, cb = ci_intel.classify("unit 1/4", a), ci_intel.classify("unit 3/4", b)
assert ca["sig"] == cb["sig"], (ca, cb)  # the same failure on another run, runner, shard and commit
assert ca["kind"] == "test" and ca["tests"] == ["tests/test_api.py::test_fetch[case1]"] and ca["infra"] is None
assert "tests/test_api.py" in ca["paths"]
other = ci_intel.classify("unit 1/4", a.replace("test_fetch[case1]", "test_store"))
assert other["sig"] != ca["sig"]
assert ci_intel.classify("lint", a)["sig"] != ca["sig"]  # the job is part of the signature
assert ci_intel.classify("unit", a) == ci_intel.classify("unit", a)  # deterministic
assert ci_intel.job_key("test 2/4") == ci_intel.job_key("test 3/4") == "test"

# infra vs test classes
for log, cls in (("make test\nKilled\nERROR: Job failed: exit code 137", "oom"),
                 ("ERROR: Job failed: execution took longer than 1h0m0s seconds", "runner"),
                 ("ERROR: Job failed (system failure): runner system failure", "runner"),
                 ('"error": "all 1 tryout slot(s) busy in /tmp/runner/.greenlight-tryout/locks/gui after 600s"', "runner"),
                 ("fatal: unable to access 'https://x/': The requested URL returned error: 502 Bad Gateway", "network"),
                 ("error: RPC failed; curl 56 unexpected EOF", "network"),
                 ("ERROR: Job failed: failed to pull image \"registry/x:1\": toomanyrequests", "registry")):
    c = ci_intel.classify("build", log)
    assert c["kind"] == "infra" and c["infra"] == cls, (log, c)
# Old, unknown classifications can recover from local evidence without another forge call.
job = {"name": "native", "url": "https://example.net/actions/runs/12/job/34"}
busy_log = '"error": "all 1 tryout slot(s) busy in /opt/ci/.greenlight-tryout/locks/gui after 600s"'
cached = {"jobs": {"proj|34": {"sig": "old"}},
          "sigs": {"old": {"kind": "unknown", "line": ci_intel.normalize(busy_log)}}}
ci_intel._cache_log("proj", "34", busy_log)
assert ci_intel._job_info(cached, "github", "proj", job, ci_intel.Budget(0), None, 1)["infra"] == "runner"
go = ci_intel.classify("go-test", "=== RUN TestPool\n--- FAIL: TestPool/sub_case (0.31s)\n    pool_test.go:88: want 3 got 2\nFAIL\tgitlab.com/o/r/x/pool\t0.4s")
assert go["kind"] == "test" and "TestPool/sub_case" in go["tests"] and "gitlab.com/o/r/x/pool" in go["tests"], go
assert "x/pool" in go["paths"] and "pool_test.go" in go["paths"], go["paths"]
# GitHub Actions `<job>\t<step>\t<ISO-Z> ` and timestamped GitLab prefixes still extract failing tests cleanly
gh_log = ("unit\tRun pytest\t2026-11-30T10:01:02.1234567Z FAILED tests/test_api.py::test_fetch[case1] - AssertionError\n"
          "unit\tRun pytest\t2026-11-30T10:01:03.0000000Z 1 failed, 99 passed")
gh_c = ci_intel.classify("unit", gh_log)
assert gh_c["kind"] == "test" and gh_c["tests"] == ["tests/test_api.py::test_fetch[case1]"] and gh_c["sig"] == ca["sig"], gh_c
gh_go = ci_intel.classify("go-test", "go-test\tTest\t2026-11-30T10:01:02Z --- FAIL: TestPool/sub_case (0.31s)\n"
                                     "go-test\tTest\t2026-11-30T10:01:02Z FAIL\tgitlab.com/o/r/x/pool\t0.4s")
assert gh_go["sig"] == go["sig"], (gh_go, go)
oom_in_tests = ci_intel.classify("t", "FAILED tests/test_mem.py::test_big\nexit code 137")
assert oom_in_tests["kind"] == "test" and oom_in_tests["infra"] is None  # a named failing test is never "infra"
unk = ci_intel.classify("t", "$ make\nsection_start:1:build\nerror: something odd at 12:00:01\nmore")
assert unk["kind"] == "unknown" and unk["line"] == "error: something odd at <ts>", unk

# GitHub's step header (`##[group]Run <script>` … `##[endgroup]`) is the step's source: a guard's echoed `::error::` there is
# never the failure, and a passing case's `ok  … error …` line isn't either. A script-style test's traceback names it.
def gh(step, *ls):
    return "".join(f"mac\t{step}\t\ufeff2026-12-08T18:30:15.1Z {ln}\n" if i == 0 else f"mac\t{step}\t2026-12-08T18:30:15.1Z {ln}\n"
                   for i, ln in enumerate(ls))


HEADER = ("##[group]Run if ! command -v tmux; then brew install tmux; fi",
          "\x1b[36;1mcommand -v tmux || { echo \"::error::tmux is not on the runner PATH\"; exit 1; }\x1b[0m",
          "shell: /bin/bash -e {0}", "##[endgroup]", "ok  invalid workspace name returns error cleanly")


def tb(fn, line, err, helper_in_test=False):
    inner = ('  File "/w/app/tests/test_ui.py", line 58, in wait_state' if helper_in_test
             else '  File "/w/app/scripts/ui.py", line 9, in wait_for')
    return gh("E2E", *HEADER, "Traceback (most recent call last):",
              '  File "/w/app/tests/test_ui.py", line 1648, in <module>', "    main()",
              '  File "/w/app/tests/test_ui.py", line 1600, in main', f"    {fn}()",
              f'  File "/w/app/tests/test_ui.py", line {line}, in {fn}', "    assert got",
              inner, err, "##[error]Process completed with exit code 1.")


one, two = ci_intel.classify("mac", tb("verify_sheet", 1185, "AssertionError: came back to ''")), ci_intel.classify("mac", tb("verify_log", 700, "RuntimeError: timed out"))
assert one["kind"] == "test" and one["tests"] == ["tests/test_ui.py::verify_sheet"] and "tests/test_ui.py" in one["paths"], one
assert "tmux" not in one["line"] and not one["line"].startswith("ok"), one["line"]  # the header and a passing case are skipped
assert one["sig"] != two["sig"] and two["tests"] == ["tests/test_ui.py::verify_log"], (one, two)  # two failures, two signatures
assert ci_intel.classify("mac", tb("verify_sheet", 1190, "AssertionError: x"))["sig"] == one["sig"]  # line numbers move; same test
# Shared helpers inside tests/test_*.py don't collapse unrelated verify_* callers onto the helper's name
h1, h2 = ci_intel.classify("mac", tb("verify_sheet", 1185, "AssertionError: a", True)), ci_intel.classify("mac", tb("verify_log", 700, "AssertionError: b", True))
assert h1["tests"] == ["tests/test_ui.py::verify_sheet"] and h2["tests"] == ["tests/test_ui.py::verify_log"] and h1["sig"] != h2["sig"], (h1, h2)
# Direct asserts in main() / <module> stay unknown, and different exceptions still get different error lines and signatures
in_main = ci_intel.classify("mac", gh("E2E", "Traceback (most recent call last):",
                                      '  File "/w/tests/test_uitest_l1.py", line 200, in main', "    assert a == b", "AssertionError: nope"))
in_main2 = ci_intel.classify("mac", gh("E2E", "Traceback (most recent call last):",
                                       '  File "/w/tests/test_uitest_l1.py", line 205, in main', "    x[k]", "KeyError: other"))
assert in_main["kind"] == "unknown" and in_main["tests"] == [] and in_main["line"] == "AssertionError: nope", in_main
assert in_main["sig"] != in_main2["sig"] and in_main2["line"] == "KeyError: other", (in_main, in_main2)
# Multi-line Python 3.13 call sites (>4 lines under a frame) still attribute to verify_*, not the helper or unknown
ml_tb = gh("E2E", "Traceback (most recent call last):",
           '  File "/w/tests/test_ui.py", line 50, in verify_multi',
           "    wait_state(", "        a,", "        b,", "        c,", "        d,", "        e,", "    )",
           '  File "/w/tests/test_ui.py", line 58, in wait_state', "    raise AssertionError('x')", "AssertionError: x")
assert ci_intel.classify("mac", ml_tb)["tests"] == ["tests/test_ui.py::verify_multi"]
# Bare Exception, module.Error, socket.gaierror, TimeoutExpired, StopIteration close tracebacks
for exc in ("Exception: sheet did not open", "shutil.Error: copy failed", "socket.gaierror: dns",
            "subprocess.TimeoutExpired: Command timed out after 30 seconds", "StopIteration"):
    c_exc = ci_intel.classify("mac", tb("verify_sheet", 1185, exc))
    assert c_exc["kind"] == "test" and c_exc["tests"] == ["tests/test_ui.py::verify_sheet"], (exc, c_exc)
# Stale frames clear on a new Traceback header (and on >20 non-frame lines), never blaming an unrelated OSError
stale = ci_intel.classify("mac", gh("E2E", '  File "/w/tests/test_ui.py", line 10, in verify_stale', "    x()",
                                    "debug done", "Traceback (most recent call last):",
                                    '  File "/w/scripts/server.py", line 50, in serve', "    write()",
                                    "OSError: no space left on device"))
assert stale["kind"] == "infra" and stale["infra"] == "runner" and stale["tests"] == [], stale
# unittest FAIL:/ERROR: (including setUp/tearDown failures) isn't duplicated into two test ids
ut = ci_intel.classify("py", "ERROR: test_foo (tests.test_bar.MyCase)\n------\nTraceback (most recent call last):\n"
                             '  File "/w/tests/test_bar.py", line 8, in setUp\n    raise RuntimeError("bad")\nRuntimeError: bad')
assert ut["kind"] == "test" and ut["tests"] == ["test_foo::tests.test_bar.MyCase"], ut
# Step header edge cases: real tmux failure after header IS kept; unclosed header, user ::group::Run (incl. infra / env: errors) aren't swallowed
bare = ci_intel.classify("mac", gh("E2E", *HEADER, "##[error]Process completed with exit code 1."))
assert bare["kind"] == "unknown" and "tmux" not in bare["line"], bare  # nothing else failed: the header still isn't the error
real_tmux = ci_intel.classify("mac", gh("E2E", *HEADER, "##[error]tmux is not on the runner PATH"))
assert "tmux is not on the runner PATH" in real_tmux["line"], real_tmux
unclosed = ci_intel.classify("mac", "##[group]Run make test\nmake test\n##[error]real failure here")
assert "real failure here" in unclosed["line"], unclosed
user_grp = ci_intel.classify("unit", "##[group]Run unit tests\nFAILED tests/test_api.py::test_x\n##[endgroup]")
assert user_grp["kind"] == "test" and user_grp["tests"] == ["tests/test_api.py::test_x"], user_grp
user_infra = ci_intel.classify("build", "##[group]Run docker pull\nERROR: failed to pull image: toomanyrequests\n##[endgroup]")
assert user_infra["kind"] == "infra" and user_infra["infra"] == "registry", user_infra
user_env = ci_intel.classify("unit", "##[group]Run unit tests\nenv: python3: No such file or directory\n##[error]exit 127\n##[endgroup]")
assert "##[error]exit" in user_env["line"], user_env
grp_title = ci_intel.classify("unit", "##[group]Check error handling (1s)\nerror: actual failure\n##[endgroup]")
assert grp_title["line"] == "error: actual failure", grp_title
# .cjs FAIL <case> vs Go (both tabs and spaces): long names, prose `/` excluded from paths, noise filtered from error_lines
ok_spam = [f"ok   case {i}: returns error cleanly" for i in range(45)]
cjs = ci_intel.classify("js", gh("JS", *ok_spam, "FAIL full send: ↑/↓ move between rows", "##[error]tests/test_dash.cjs failed"))
assert cjs["kind"] == "test" and cjs["tests"] == ["full send: ↑/↓ move between rows"] and cjs["paths"] == ["tests/test_dash.cjs"], cjs
jk1 = ci_intel.classify("js", "FAIL j/k move a focus ring through the list")
jk2 = ci_intel.classify("js", "FAIL j/k reach a stack's members in the hive")
assert jk1["tests"] == ["j/k move a focus ring through the list"] and jk1["sig"] != jk2["sig"] and jk1["paths"] == [], (jk1, jk2)
go_sp1, go_sp2 = ci_intel.classify("go", "FAIL github.com/a/b 0.12s"), ci_intel.classify("go", "FAIL github.com/a/b 0.31s")
assert go_sp1["tests"] == ["github.com/a/b"] and go_sp1["sig"] == go_sp2["sig"], (go_sp1, go_sp2)
long_case = "two hosts: " + "x" * 170
assert ci_intel.classify("js", f"FAIL {long_case}")["tests"] == [long_case]
# TAP sequence numbers, bare numbers, # TODO/# SKIP; local runner headers, /tmp decoys and infra FAIL lines don't hijack kind="test"
assert ci_intel.classify("tap", "not ok 3 - parses rows")["sig"] == ci_intel.classify("tap", "not ok 4 - parses rows")["sig"]
assert ci_intel.classify("tap", "not ok 3 - ok")["tests"] == ["ok"]
assert ci_intel.classify("tap", "not ok 100")["tests"] == []
assert ci_intel.classify("tap", "not ok 2 - future # TODO pending\nexit code 137")["kind"] == "infra"
assert ci_intel.classify("py", "FAIL tests/test_ci_intel.py:\nexit code 137")["kind"] == "infra"
assert ci_intel.classify("py", "FAIL /tmp/tmpab12cd/test_empty.py: no executable tests found\nexit code 137")["kind"] == "infra"
assert ci_intel.classify("py", "FAIL could not reach registry: manifest unknown")["infra"] == "registry"
# NOISE_RE only skips lowercase `ok ` / `ok\t`, not `ok.py:`, `ok=False`, or `OK, error:`
for real_err in ("ok.py:12: error: bad syntax", "ok=False: assertion failed", "OK, error: connection refused"):
    assert ci_intel.classify("t", real_err)["line"], real_err
# Basis normalizes temp paths in test names without collapsing parameterized status codes or durations
tmp = [ci_intel.classify("py", f"FAIL saves /tmp/tmp{s}/out.json")["sig"] for s in ("ab12cd", "zz9yx8")]
assert tmp[0] == tmp[1], tmp
assert ci_intel.classify("py", "FAILED tests/test_http.py::test_status[404]")["sig"] != ci_intel.classify("py", "FAILED tests/test_http.py::test_status[500]")["sig"]
assert ci_intel.classify("js", "FAIL waits 5s")["sig"] != ci_intel.classify("js", "FAIL waits 30s")["sig"]

# XCTest failures and 127.0.0.1 loopback connection resets
loopback_tb = (
    "Exception occurred during processing of request from ('127.0.0.1', 51234)\n"
    "Traceback (most recent call last):\n"
    '  File "/usr/lib/python3.12/socketserver.py", line 317, in _handle_request_noblock\n'
    "    self.process_request(request, client_address)\n"
    "ConnectionResetError: [Errno 54] Connection reset by peer\n"
)
xc1 = ci_intel.classify(
    "iphone-chief",
    loopback_tb + "iPhone tests failed: -[GreenlightPhoneUITests.ChiefTests testReply] : XCTAssertTrue failed",
)
xc2 = ci_intel.classify(
    "iphone-chief",
    loopback_tb + "iPhone tests failed: -[GreenlightPhoneUITests.ChiefTests testScroll] : XCTAssertEqual failed",
)
assert xc1["kind"] == "test" and xc1["infra"] is None and xc1["tests"] == ["-[GreenlightPhoneUITests.ChiefTests testReply]"], xc1
assert xc2["kind"] == "test" and xc2["infra"] is None and xc2["tests"] == ["-[GreenlightPhoneUITests.ChiefTests testScroll]"], xc2
assert xc1["sig"] != xc2["sig"], (xc1, xc2)
# Loopback connection reset alone is never network infra evidence (same-line, traceback, chained, or non-traceback);
# an unrelated 127.0.0.1 health check never suppresses a real remote network failure
lb_only = ci_intel.classify("iphone-chief", loopback_tb)
assert lb_only["kind"] == "unknown" and lb_only["infra"] is None, lb_only
lb_inline = ci_intel.classify("iphone-chief", "ERROR: 127.0.0.1:8080: connection reset by peer")
assert lb_inline["kind"] == "unknown" and lb_inline["infra"] is None, lb_inline
lb_direct = ci_intel.classify("iphone-chief", "Connecting to 127.0.0.1:8080\nConnectionResetError: Connection reset by peer")
assert lb_direct["kind"] == "unknown" and lb_direct["infra"] is None, lb_direct
lb_conn_err = ci_intel.classify(
    "iphone-chief",
    "ConnectionError: HTTPConnectionPool(host='127.0.0.1', port=8080)\nConnectionResetError: Connection reset by peer",
)
assert lb_conn_err["kind"] == "unknown" and lb_conn_err["infra"] is None, lb_conn_err
lb_chained = ci_intel.classify(
    "iphone-chief",
    loopback_tb + "During handling of the above exception, another exception occurred:\nTraceback (most recent call last):\n"
    '  File "/usr/lib/python3.12/socketserver.py", line 320, in close\n    pass\n'
    "ConnectionResetError: [Errno 54] Connection reset by peer\n",
)
assert lb_chained["kind"] == "unknown" and lb_chained["infra"] is None, lb_chained
real_net = ci_intel.classify("iphone-chief", loopback_tb + "curl: (56) Recv failure: Connection reset by peer")
assert real_net["kind"] == "infra" and real_net["infra"] == "network", real_net
lb_then_remote_url = ci_intel.classify(
    "iphone-chief",
    "Exception occurred during processing of request from ('127.0.0.1', 54321)\n"
    "fatal: unable to access 'https://github.com/org/repo.git/': Recv failure: Connection reset by peer\n",
)
assert lb_then_remote_url["kind"] == "infra" and lb_then_remote_url["infra"] == "network", lb_then_remote_url
health_then_remote = ci_intel.classify(
    "iphone-chief",
    "GET http://127.0.0.1:8080/health 200 OK\nTraceback (most recent call last):\n"
    '  File "/w/client.py", line 10, in fetch\n    get("https://api.example.com")\n'
    "ConnectionResetError: [Errno 104] Connection reset by peer\n",
)
assert health_then_remote["kind"] == "infra" and health_then_remote["infra"] == "network", health_then_remote
last_err_then_ssh = ci_intel.classify(
    "iphone-chief",
    "GET http://127.0.0.1/health 200 OK last_error=null\nssh: connect to host github.com port 22: Connection reset by peer\n",
)
assert last_err_then_ssh["kind"] == "infra" and last_err_then_ssh["infra"] == "network", last_err_then_ssh
# XCTest raw Test Case / Swift Testing Test case lines
xc_raw = ci_intel.classify("iphone-chief", "Test Case '-[GreenlightPhoneUITests.ChiefTests testFoo]' failed (0.123 seconds).")
assert xc_raw["kind"] == "test" and xc_raw["tests"] == ["-[GreenlightPhoneUITests.ChiefTests testFoo]"], xc_raw
xc_pass = ci_intel.classify("iphone-chief", "Test Case '-[GreenlightPhoneUITests.ChiefTests testFoo]' passed (0.123 seconds).")
assert xc_pass["tests"] == [], xc_pass
xc_swift = ci_intel.classify("iphone-chief", "Test case 'ChiefTests.testBeta()' failed on 'iPhone 16'")
assert xc_swift["kind"] == "test" and xc_swift["tests"] == ["ChiefTests.testBeta()"], xc_swift


# ---- rows

def row(name, branch=None, sha="a1b2c3d4e5f6a7", jobs=None, forge="gitlab", step="ci_green", pipeline="failed", project="octo/app"):
    return {"id": f"id-{name}", "name": name, "card": name, "project": project, "forge": forge, "branch": branch or name,
            "next": {"step": step, "owner": "agent", "action": "Fix CI (pipeline failed: u)"},
            "mr": {"iid": 1, "sha": sha, "pipeline": pipeline, "source_branch": branch or name, "target_branch": "main",
                   "failed_jobs": jobs if jobs is not None else [{"name": "unit", "stage": "test", "url": "u", "id": 101}]}}


class FakeRun:
    def __init__(self, logs, fail=None):
        self.logs, self.calls, self.fail = logs, [], fail

    def __call__(self, cmd, timeout=None, tries=1):
        self.calls.append(cmd)
        if self.fail:
            raise self.fail
        jid = cmd[3] if cmd[0] == "gh" else cmd[2].split("/jobs/")[1].split("/")[0]
        return self.logs[jid]


OOM = "Running on runner-1\nKilled\nERROR: Job failed: exit code 137"
FLAKY = "FAILED tests/test_net.py::test_retry - TimeoutError\n1 failed, 99 passed"

# ---- cross-worktree outage detection + one grouped ping

reset()
r1 = row("alpha", jobs=[{"name": "unit", "stage": "test", "url": "u1", "id": 1}])
r2 = row("beta", sha="ffff0000aaaa11", jobs=[{"name": "unit", "stage": "test", "url": "u2", "id": 2}])
run = FakeRun({"1": OOM, "2": OOM})
res = ci_intel.phase([r1, r2], run=run)
assert len(run.calls) == 2 and run.calls[0] == ["glab", "api", "projects/octo%2Fapp/jobs/1/trace"], run.calls
assert res["red"] == 2 and res["fetched"] == 2 and len(res["outages"]) == 1, res
g1, g2 = ci_intel.gate(r1, ws_state.load("alpha")), ci_intel.gate(r2, ws_state.load("beta"))
assert g1["do"] == g2["do"] == "ci_hold" and g1["group"] == g2["group"] and g1["class"] == "infra_outage", (g1, g2)
groups = ci_intel.outage_groups([r1, r2])
assert list(groups) == [g1["group"]] and groups[g1["group"]]["ws"] == ["id-alpha", "id-beta"]
assert "2 workspace(s)" in ci_intel.ping_text(groups[g1["group"]]) and "\nOptions: Keep holding | Dispatch agents anyway" in ci_intel.ping_text(groups[g1["group"]])
assert ws_state.load("alpha")["ci_intel"][0].startswith("unit: infra (oom) [sig ") and "infra_outage across 2 branches" in ws_state.load("alpha")["ci_intel"][0]
assert "CI intel" in ws_state.brief(ws_state.load("alpha"))
# one ping for N held rows, through orchestrate's act phase
import greenlight, orchestrate  # noqa: E402
pinged, sent = {}, []
def fake_ping(text, key=None, ws=(), kind=None, **kw):
    sent.append((key, list(ws), kind))
    pinged[key] = 1
    return {"asked": "r1"}
with mock.patch.object(greenlight, "pinged", side_effect=lambda: dict(pinged)), mock.patch.object(greenlight, "ping", side_effect=fake_ping), \
        mock.patch.object(orchestrate, "log"):
    out = orchestrate._act_ci_hold(r1, "alpha", g1, [r1, r2]) + orchestrate._act_ci_hold(r2, "beta", g2, [r1, r2])
assert len(sent) == 1 and sent[0] == (g1["group"], ["id-alpha", "id-beta"], "ci-outage"), sent
assert out[0].startswith("held alpha") and "pinged once for 2" in out[0] and out[1].startswith("held beta"), out
# the plan holds both instead of dispatching two agents
for r in (r1, r2):
    r["linked_mr"] = 1
    r["agent"] = {"state": "none"}
    r["goal"] = "Merge !1"
    r["comment"] = ""
with mock.patch.object(orchestrate, "backfill_goal", return_value=None), mock.patch.object(orchestrate, "_steward_plan_guard", return_value=None), \
        mock.patch.object(orchestrate, "keyed", side_effect=lambda rows, migrate=True: rows):
    acts = orchestrate.plan([r1, r2], {"alpha": ws_state.load("alpha"), "beta": ws_state.load("beta")}, judge=False)
assert [a["do"] for a in acts] == ["ci_hold", "ci_hold"], acts
# a stale outage ping is resolved once nothing is held behind it
resolved = []
with mock.patch.object(greenlight, "pinged", return_value={g1["group"]: 1, "@other": 1}), \
        mock.patch.object(greenlight, "resolve", side_effect=lambda k, why: resolved.append(k)), \
        mock.patch.object(ci_intel, "phase", return_value={"red": 0, "fetched": 0, "verified": 0, "outages": [], "rate_limited": False}):
    assert orchestrate.phase_ci([], {}, full=False)["ok"]
    assert resolved == []  # a micro-tick sees one workspace: it never closes other groups' pings
    assert orchestrate.phase_ci([], {})["ok"]
assert resolved == [g1["group"]], resolved
# the user can override the hold
assert ci_intel.wait_for_ci(r1)
mixed = {**r1, "_ci": {"jobs": [*r1["_ci"]["jobs"], {"name": "build", "sig": "other", "red_on": "main"}]}}
assert ci_intel.wait_for_ci(mixed)
with open(HOME / "decisions.jsonl", "w") as fh:
    fh.write(json.dumps({"key": g1["group"], "answered": int(time.time()), "choice": 1}) + "\n")
g = ci_intel.gate(r1, ws_state.load("alpha"))
assert g is None or g["do"] == "ci_retry", g  # no hold: the infra failure is retried (or dispatched)
assert not ci_intel.wait_for_ci({**r1, "_ci": None})
assert not ci_intel.wait_for_ci(mixed)
(HOME / "decisions.jsonl").unlink()
# a broken phase never stops the tick: red rows dispatch as before
with mock.patch.object(ci_intel, "phase", side_effect=RuntimeError("boom")):
    r1["_ci"] = {"jobs": []}
    assert orchestrate.phase_ci([r1], {})["ok"] is False and "_ci" not in r1

# a lone failure on one branch is not an outage; the same signature on the base branch is
reset()
lone = row("lone", jobs=[{"name": "unit", "stage": "test", "url": "u", "id": 7}])
ci_intel.phase([lone], run=FakeRun({"7": "FAILED tests/test_a.py::test_a"}))
assert ci_intel.gate(lone, ws_state.load("lone")) is None and not lone["_ci"]["jobs"][0]["outage"]
basebr = row("base", branch="main", jobs=[{"name": "unit", "stage": "test", "url": "u", "id": 8}])
basebr["_base_branch"] = "main"
ci_intel.phase([basebr], run=FakeRun({"8": "FAILED tests/test_a.py::test_a"}))
assert basebr["_ci"]["jobs"][0]["outage"]["class"] == "base_broken"
# a release branch targeted by an open MR (not itself the source of an open PR) still counts as base
reset()
rel = row("rel", branch="develop", jobs=[{"name": "unit", "stage": "test", "url": "u", "id": 15}])
rel["mr"]["target_branch"] = None
feat = row("feat", branch="feat-x", pipeline="running", step="ci_green")
feat["mr"]["target_branch"] = "develop"
ci_intel.phase([rel, feat], run=FakeRun({"15": "FAILED tests/test_a.py::test_a"}))
assert rel["_ci"]["jobs"][0]["outage"]["class"] == "base_broken"
# a stacked parent (itself the source of an open PR) is NOT a base branch: one failing test on it is not base_broken
reset()
parent = row("parent", branch="parent", sha="11111111111111", jobs=[{"name": "unit", "stage": "test", "url": "u", "id": 18}])
child = row("child", branch="child", sha="22222222222222", pipeline="running", step="ci_green")
child["mr"]["target_branch"] = "parent"
ci_intel.phase([parent, child], run=FakeRun({"18": "FAILED tests/test_a.py::test_a"}))
assert parent["_ci"]["jobs"][0]["outage"] is None, parent["_ci"]
# once both parent and child fail the same test, the normal 2-branch threshold still flags an outage
child_red = row("child", branch="child", sha="22222222222222", jobs=[{"name": "unit", "stage": "test", "url": "u2", "id": 19}])
child_red["mr"]["target_branch"] = "parent"
ci_intel.phase([parent, child_red], run=FakeRun({"19": "FAILED tests/test_a.py::test_a"}))
assert parent["_ci"]["jobs"][0]["outage"]["class"] == "base_broken" and child_red["_ci"]["jobs"][0]["outage"]["class"] == "base_broken"
# a signature that names no failing test (job + "Traceback ..." in one suite's file) is never an outage, even on a base branch:
# two unrelated uitest failures shared it and held every branch while main was green
reset()
u1 = row("u1", branch="stack-parent", jobs=[{"name": "macos", "stage": "test", "url": "u", "id": 21}])
u2 = row("u2", branch="other", jobs=[{"name": "macos", "stage": "test", "url": "u", "id": 22}])
kid = row("kid", branch="kid-x", pipeline="running", step="ci_green")
kid["mr"]["target_branch"] = "stack-parent"
ci_intel.phase([u1, u2, kid], run=FakeRun({"21": "Traceback (most recent call last):\n  File \"tests/test_uitest_l1.py\", line 9\nAssertionError", "22": "Traceback (most recent call last):\n  File \"tests/test_uitest_l1.py\", line 9\nAssertionError"}))
assert u1["_ci"]["jobs"][0]["sig"] == u2["_ci"]["jobs"][0]["sig"] and u1["_ci"]["jobs"][0]["kind"] == "unknown" and u1["_ci"]["jobs"][0]["paths"], u1["_ci"]
assert not u1["_ci"]["jobs"][0]["outage"] and not u2["_ci"]["jobs"][0]["outage"] and ci_intel.gate(u2, ws_state.load("u2")) is None
# an ongoing outage past window_hours stays held as long as branches are still failing
reset()
t0 = 1_700_000_000.0
o1 = row("oa", sha="11111111111111", jobs=[{"name": "unit", "stage": "test", "url": "u1", "id": 16}])
o2 = row("ob", sha="22222222222222", jobs=[{"name": "unit", "stage": "test", "url": "u2", "id": 17}])
ci_intel.phase([o1, o2], run=FakeRun({"16": OOM, "17": OOM}), now=t0)
assert o1["_ci"]["jobs"][0]["outage"] and o2["_ci"]["jobs"][0]["outage"]
res_late = ci_intel.phase([o1, o2], run=FakeRun({}), now=t0 + 7 * 3600)
assert len(res_late["outages"]) == 1 and ci_intel.gate(o1, ws_state.load("oa"), now=t0 + 7 * 3600)["do"] == "ci_hold"
# other repos don't count toward an outage
reset()
x1, x2 = row("x1", jobs=[{"name": "b", "stage": "build", "url": "u", "id": 11}]), row("x2", project="octo/other", jobs=[{"name": "b", "stage": "build", "url": "u", "id": 12}])
ci_intel.phase([x1, x2], run=FakeRun({"11": OOM, "12": OOM}))
assert not x1["_ci"]["jobs"][0]["outage"] and not x2["_ci"]["jobs"][0]["outage"]

# a stale-forge row (its repo's listing failed this scan) gets no log fetch, no _ci and no outage group
reset()
st1, st2 = row("st1", jobs=[{"name": "b", "stage": "build", "url": "u", "id": 13}]), row("st2", sha="eeee0000aaaa11", jobs=[{"name": "b", "stage": "build", "url": "u", "id": 14}])
st1["_stale_forge"] = st2["_stale_forge"] = True
srun = FakeRun({"13": OOM, "14": OOM})
sres = ci_intel.phase([st1, st2], run=srun)
assert srun.calls == [] and sres["red"] == 0 and sres["outages"] == [] and "_ci" not in st1 and "_ci" not in st2, sres

# A real pass at the same commit releases other branches held by the same infrastructure failure. Simply
# observing an old red job again is no fresh outage. A stale scan cannot supply a pass.
reset()
t = time.time()
ci_intel.phase([o1, o2], run=FakeRun({"16": OOM, "17": OOM}), now=t)
hold = ci_intel.gate(o1, {}, now=t)
passed_one = row("oa", sha=o1["mr"]["sha"], pipeline="success", jobs=[])
assert not ci_intel.phase([passed_one | {"_stale_forge": True}], now=t + 1)["recovered"]
res = ci_intel.phase([passed_one, o2], run=FakeRun({}), now=t + 2)
assert res["recovered"] == [hold["group"]]
assert list(ci_intel.recovered_rows([o2, passed_one], res["recovered"])) == [o2]
assert ci_intel.gate(o2, {}, now=t + 2)["do"] == "ci_retry"
(HOME / "decisions.jsonl").write_text(json.dumps({"key": hold["group"], "answered": t + 2, "choice": 0}) + "\n")
assert not list(ci_intel.recovered_rows([o2], res["recovered"]))
ci_intel.phase([o2], run=FakeRun({}), now=t + 3)
assert ci_intel.gate(o2, {}, now=t + 3)["do"] == "ci_hold"

# Two parallel shards with the same signature must not manufacture a new incident on every scan.
led = ci_intel.load()
info = ci_intel.classify("unit", OOM)
for at, jid in [(t, "10"), (t, "20"), (t + 4, "10"), (t + 4, "20")]:
    ci_intel.record_failure(led, "octo/shards", "feature", "aaaa", info, now=at, job_id=jid)
seen = led["sigs"][info["sig"]]["seen"][-1]
assert seen["failed_at"] == t and seen["ts"] == t + 4
ci_intel.record_failure(led, "octo/shards", "feature", "aaaa", info, now=t + 5, job_id="21")
assert seen["failed_at"] == t + 5

# ---- retry cap per (sha, job)

reset()
infra = row("gamma", jobs=[{"name": "unit", "stage": "test", "url": "u", "id": 21}])
ci_intel.phase([infra], run=FakeRun({"21": OOM}))
g = ci_intel.gate(infra, ws_state.load("gamma"))
assert g["do"] == "ci_retry" and g["why"] == "infra (oom)" and g["jobs"][0]["id"] == 21, g
assert ci_intel.retry_cmd("gitlab", "octo/app", g["jobs"][0]) == ["glab", "ci", "retry", "21", "-R", "octo/app"]
calls = []
with mock.patch.object(greenlight, "run", side_effect=lambda cmd, timeout=None: calls.append(cmd) or ""), mock.patch.object(orchestrate, "log") as logged:
    first = orchestrate._act_ci_retry(infra, "gamma", g)
    second = orchestrate._act_ci_retry(infra, "gamma", g)
assert first == ["ci-retried gamma: unit (infra (oom))"] and len(calls) == 1, (first, calls)
assert "cap (1) reached" in second[0], second
assert logged.call_args.kwargs["row"] is infra  # log() takes the repo from it
assert ws_state.load("gamma")["ci_retries"] == {"a1b2c3d4e5f6:unit": 1}
g = ci_intel.gate(infra, ws_state.load("gamma"))  # a micro-tick right after the retry: the forge still shows job 21
assert g["do"] == "skip" and "just retried" in g["why"], g
scheduler_wait_action = g["do"]  # Same scheduler action for forge lag and pending confirmation, different reasons.
assert list(ws_state.load("gamma")["ci_rerun"]) == ["21"]
later = time.time() + ci_intel.RETRY_SETTLE + 1
assert ci_intel.gate(infra, ws_state.load("gamma"), now=later) is None  # retried once at this commit: an agent takes it now
rerun = copy.deepcopy(infra)
rerun["_ci"]["jobs"][0]["id"] = 22  # the re-run (a new job id) failed too, within the settle window
assert ci_intel.gate(rerun, ws_state.load("gamma")) is None  # not forge lag: an agent takes it now
infra["mr"]["sha"] = infra["_ci"]["sha"] = "bbbbbbbbbbbbbb"
infra["_ci"]["jobs"][0]["id"] = 23  # a new commit's pipeline has new job ids
assert ci_intel.gate(infra, ws_state.load("gamma"))["do"] == "ci_retry"  # a new commit gets its own retry
# the cap is configurable 1-2 and never more
(HOME / "config.json").write_text(json.dumps({"ci_intel": {"retry_cap": 9}}))
assert ci_intel.opts()["retry_cap"] == 2
(HOME / "config.json").write_text(json.dumps({"ci_intel": {"retry_cap": 0, "min_branches": 1}}))
assert ci_intel.opts()["retry_cap"] == 1 and ci_intel.opts()["min_branches"] == 2
(HOME / "config.json").unlink()
# the card counter trims to the newest
for i in range(ws_state.CI_RETRY_CAP + 5):
    ws_state.record_ci_retry("trim", [f"s{i}:j"])
assert len(ws_state.load("trim")["ci_retries"]) == ws_state.CI_RETRY_CAP and "s0:j" not in ws_state.load("trim")["ci_retries"]
# a failed retry call is still counted (no loop) and reported
infra["mr"]["sha"] = infra["_ci"]["sha"] = "cccccccccccccc"
infra["_ci"]["jobs"][0]["id"] = 24
g = ci_intel.gate(infra, ws_state.load("gamma"))
with mock.patch.object(greenlight, "run", side_effect=RuntimeError("glab: 500")), mock.patch.object(orchestrate, "log"):
    out = orchestrate._act_ci_retry(infra, "gamma", g)
assert out[0].startswith("FAILED CI retry of unit on gamma") and ws_state.load("gamma")["ci_retries"]["cccccccccccc:unit"] == 1
assert ci_intel.gate(infra, ws_state.load("gamma")) is None  # the forge refused the retry: nothing to wait for
# parallel shards retried in one tick share one job_key and count once toward retry_cap
reset()
(HOME / "config.json").write_text(json.dumps({"ci_intel": {"retry_cap": 2}}))
sharded = row("shards", sha="dddddddddddddd", jobs=[
    {"name": "unit 1/4", "stage": "test", "url": "u1", "id": 25},
    {"name": "unit 2/4", "stage": "test", "url": "u2", "id": 26},
])
ci_intel.phase([sharded], run=FakeRun({"25": OOM, "26": OOM}))
gs = ci_intel.gate(sharded, ws_state.load("shards"))
assert gs["do"] == "ci_retry" and len(gs["jobs"]) == 2
with mock.patch.object(greenlight, "run", return_value=""), mock.patch.object(orchestrate, "log"):
    orchestrate._act_ci_retry(sharded, "shards", gs)
assert ws_state.load("shards")["ci_retries"]["dddddddddddd:unit"] == 1  # not 2: still 1 retry left under cap=2
assert ci_intel.gate(sharded, ws_state.load("shards"))["do"] == "skip"  # the same jobs still red: lag, not a second retry
assert ci_intel.gate(sharded, ws_state.load("shards"), now=time.time() + ci_intel.RETRY_SETTLE + 1)["do"] == "ci_retry"
(HOME / "config.json").unlink()
# a retry the forge only partly accepted: the job it re-ran is left out, never retried twice in the lag window
reset()
(HOME / "config.json").write_text(json.dumps({"ci_intel": {"retry_cap": 2}}))
part = row("part", sha="ffffffffffffff", jobs=[{"name": "unit", "stage": "test", "url": "u1", "id": 61},
                                                {"name": "build", "stage": "build", "url": "u2", "id": 62}])
ci_intel.phase([part], run=FakeRun({"61": OOM, "62": "ERROR: Job failed (system failure): runner system failure"}))
gp = ci_intel.gate(part, ws_state.load("part"))
calls = []
def refuse_62(cmd, timeout=None):
    calls.append(cmd)
    if "62" in cmd:
        raise RuntimeError("forge: 500")
with mock.patch.object(greenlight, "run", side_effect=refuse_62), mock.patch.object(orchestrate, "log"):
    orchestrate._act_ci_retry(part, "part", gp)
assert [c[3] for c in calls] == ["61", "62"]  # both tried, 62 refused
gp = ci_intel.gate(part, ws_state.load("part"))  # the scan still shows 61 (lag) and 62 (refused)
assert gp["do"] == "ci_retry" and [j["id"] for j in gp["jobs"]] == [62], gp  # only the refused one, under cap 2
assert "oom" not in gp["why"] and "runner" in gp["why"], gp  # the why names only the job it retries
with mock.patch.object(greenlight, "run", return_value=""), mock.patch.object(orchestrate, "log"):
    orchestrate._act_ci_retry(part, "part", gp)  # accepted this time
assert sorted(ws_state.load("part")["ci_rerun"]) == ["61", "62"]  # both stay in their lag window
assert ws_state.CI_RERUN_KEEP >= ci_intel.RETRY_SETTLE  # pruning never drops an id still inside gate's window
assert ws_state.ci_reruns({"ci_rerun": {"a": 1000, "b": 1290, "c": "x"}}, 300, now=1310) == {"b": 1290}  # each on its own time
assert "61" not in ws_state.ci_reruns({"ci_rerun": {"jobs": ["61"], "at": 1300}}, 300, now=1310)  # an older shape's ids: ignored
assert ci_intel.gate(part, ws_state.load("part"))["do"] == "skip"  # never 61 a second time
(HOME / "config.json").unlink()
later = time.time() + ci_intel.RETRY_SETTLE + 1
assert ci_intel.gate(part, ws_state.load("part"), now=later) is None  # past the window, the cap's spent: an agent


def assert_confirmation_wait(workspace, plan, jid, status):
    name = workspace["card"]
    card = ws_state.load(name)
    receipt = card["ci_receipts"][jid]
    assert receipt["status"] == status
    deadline = receipt["ts"] + ci_intel.RETRY_SETTLE
    expected = {"do": scheduler_wait_action, "why": "waiting for the forge to confirm a CI retry",
                "recheck_at": deadline}
    assert ci_intel.gate(workspace, card) == expected
    assert ci_intel.gate(workspace, card, now=deadline - 1) == expected
    # With room for a second retry, the deadline still hands off to an agent. A stale plan cannot write again.
    with mock.patch.object(ci_intel, "opts", return_value={**ci_intel.opts(), "retry_cap": 2}), \
            mock.patch.object(greenlight, "run") as write:
        for now in (deadline - 1, deadline, deadline + 1):
            with mock.patch.object(time, "time", return_value=now):
                assert ci_intel.gate(workspace, card) == (expected if now < deadline else None)
                orchestrate._act_ci_retry(workspace, name, plan)
        write.assert_not_called()
    assert ws_state.load(name)["ci_receipts"] == card["ci_receipts"]
    assert ws_state.load(name)["ci_retries"] == card["ci_retries"]


# All job IDs and commit prefixes below come from the synthetic row() and FakeRun fixtures.
# Use a path from the isolated test home as the command argument or stderr. Even a failed retry
# must preserve its outcome without copying this path to the card or a later worker's brief.
marker = str(HOME / "job output")
for kind, status, reason in (
    ("busy", "unsent", "request not sent"),
    ("network", "unknown", "request outcome unknown"),
    ("timeout", "unknown", "request outcome unknown"),
    ("other", "rejected", "retry rejected"),
    ("argv", "unknown", "request outcome unknown"),
):
    reset()
    name = f"retry-output-{kind}"
    workspace = row(name)
    ci_intel.phase([workspace], run=FakeRun({"101": OOM}))
    plan = ci_intel.gate(workspace, {})
    error = (subprocess.TimeoutExpired(["glab", marker], 60) if kind == "argv" else
             greenlight._cmd_error(marker, msg_class=kind, err=marker))
    assert marker in str(error)
    with mock.patch.object(greenlight, "run", side_effect=error):
        result = orchestrate._act_ci_retry(workspace, name, plan)
    card = ws_state.load(name)
    assert marker not in json.dumps([result, card]), kind
    assert result == [f"FAILED CI retry of unit on {name}: {reason}"]
    assert card["ci_receipts"]["101"]["status"] == status
    if status == "unknown":
        assert_confirmation_wait(workspace, plan, "101", status)
    elif status == "unsent":
        assert not card["ci_retries"] and ci_intel.gate(workspace, card)["do"] == "ci_retry"
    else:
        assert card["ci_retries"] == {"a1b2c3d4e5f6:unit": 1} and ci_intel.gate(workspace, card) is None

# No slot means the write never ran. A timeout is ambiguous, so retain the allowance and re-read before acting.
reset()
busy = row("busy", jobs=[{"name": "unit", "id": 71}])
ci_intel.phase([busy], run=FakeRun({"71": OOM}))
gb = ci_intel.gate(busy, {})
with mock.patch.object(greenlight, "run", side_effect=greenlight._cmd_error("no slot", msg_class="busy")):
    assert orchestrate._act_ci_retry(busy, "busy", gb)[0].startswith("FAILED")
bc = ws_state.load("busy")
assert not bc["ci_retries"] and not bc["activity"][0]["ok"] and "unsent" in bc["activity"][0]["summary"]
assert ci_intel.gate(busy, bc)["do"] == "ci_retry"
with mock.patch.object(greenlight, "run", side_effect=TimeoutError("outcome unknown")):
    assert orchestrate._act_ci_retry(busy, "busy", gb)[0].startswith("FAILED")
bc = ws_state.load("busy")
assert bc["ci_retries"] == {"a1b2c3d4e5f6:unit": 1} and not bc["ci_rerun"] and not bc["activity"][0]["ok"]
assert "unknown" in bc["activity"][0]["summary"]
assert_confirmation_wait(busy, gb, "71", "unknown")
assert ci_intel.gate(busy, bc, now=time.time() + ci_intel.RETRY_SETTLE + 1) is None
with mock.patch.object(ci_intel, "opts", return_value={"retry_cap": 2}), mock.patch.object(greenlight, "run") as write:
    orchestrate._act_ci_retry(busy, "busy", gb)
    assert not write.called
with mock.patch.object(orchestrate, "_intake_context", return_value=""), mock.patch.object(greenlight, "asked", return_value={}):
    assert "Do not issue another retry" in orchestrate.brief(busy, bc)
# Unsent shard can reuse its group's single reservation. The accepted shard is never sent twice.
reset()
split = row("split", jobs=[{"name": "unit 1/2", "id": 72}, {"name": "unit 2/2", "id": 73}])
ci_intel.phase([split], run=FakeRun({"72": OOM, "73": OOM}))
gsplit = ci_intel.gate(split, {})
with mock.patch.object(greenlight, "run", side_effect=["ok", greenlight.SlotBusy("busy"), "ok"]) as send:
    orchestrate._act_ci_retry(split, "split", gsplit)
    retry = ci_intel.gate(split, ws_state.load("split"))
    assert [j["id"] for j in retry["jobs"]] == [73]
    orchestrate._act_ci_retry(split, "split", retry)
assert [a.args[0][3] for a in send.call_args_list] == ["72", "73", "73"]
assert ws_state.load("split")["ci_retries"] == {"a1b2c3d4e5f6:unit": 1}

# The scheduler needs the nonzero exit to recover an interrupted batch. Neither returning early
# nor translating the interruption into a successful exit is an acceptable outcome.
WORKER_FAILURE = 42


@contextlib.contextmanager
def expect_worker_exit(interrupted=True):
    if not interrupted:
        yield
        return
    with TestCase().assertRaises(SystemExit) as stopped:
        yield
    assert stopped.exception.code == WORKER_FAILURE


# Crash or timeout on the first shard must not strand its unsent sibling or repeat the ambiguous write.
for error in (SystemExit(WORKER_FAILURE), TimeoutError()):
    reset()
    interrupted = type(error).__name__
    split = row(interrupted, jobs=[{"name": "unit 1/2", "id": 74}, {"name": "unit 2/2", "id": 75}])
    ci_intel.phase([split], run=FakeRun({"74": OOM, "75": OOM}))
    original_plan = ci_intel.gate(split, {})
    with mock.patch.object(greenlight, "run", side_effect=[error, greenlight.SlotBusy("busy"), "ok"]) as send:
        with expect_worker_exit(isinstance(error, SystemExit)):
            orchestrate._act_ci_retry(split, interrupted, original_plan)
        for _ in range(3 - len(send.call_args_list)):
            retry = ci_intel.gate(split, ws_state.load(interrupted))
            assert [j["id"] for j in retry["jobs"]] == [75]
            orchestrate._act_ci_retry(split, interrupted, retry)
    assert [a.args[0][3] for a in send.call_args_list] == ["74", "75", "75"]
    assert ws_state.load(interrupted)["ci_retries"] == {"a1b2c3d4e5f6:unit": 1}
    assert_confirmation_wait(split, original_plan, "74", "reserved" if isinstance(error, SystemExit) else "unknown")

# A replacement job on the same commit still has its allowance if the worker never began a write.
reset()
old = row("renumbered", jobs=[{"name": "unit", "id": 76}])
ci_intel.phase([old], run=FakeRun({"76": OOM}))
old_plan = ci_intel.gate(old, {})
with mock.patch.object(ws_state, "start_ci_job", side_effect=SystemExit(WORKER_FAILURE)), mock.patch.object(greenlight, "run") as send:
    with expect_worker_exit():
        orchestrate._act_ci_retry(old, "renumbered", old_plan)
    send.assert_not_called()
queued = ws_state.load("renumbered")
assert queued["ci_receipts"]["76"]["status"] == "queued" and not queued["ci_retries"]
new = row("renumbered", jobs=[{"name": "unit", "id": 77}])
ci_intel.phase([new], run=FakeRun({"77": OOM}))
replacement = ci_intel.gate(new, queued)
assert replacement["do"] == "ci_retry"
with mock.patch.object(greenlight, "run", return_value="ok") as send:
    orchestrate._act_ci_retry(new, "renumbered", replacement)
    orchestrate._act_ci_retry(old, "renumbered", old_plan)
    assert [call.args[0][3] for call in send.call_args_list] == ["77"]

# Even a crash between a local refusal and the next reservation must leave replacement shards eligible.
start_job = ws_state.start_ci_job


def stop_before_second(name, jid, *args):
    if jid == "72":
        raise SystemExit(WORKER_FAILURE)
    return start_job(name, jid, *args)


for name in ("refunded", "interrupted-refund"):
    reset()
    pair = row(name, jobs=[{"name": "unit 1/2", "id": 71}, {"name": "unit 2/2", "id": 72}])
    ci_intel.phase([pair], run=FakeRun({"71": OOM, "72": OOM}))
    start = stop_before_second if name == "interrupted-refund" else start_job
    with mock.patch.object(ws_state, "start_ci_job", start), \
            mock.patch.object(greenlight, "run", side_effect=greenlight.SlotBusy("busy")) as send, \
            expect_worker_exit(start == stop_before_second):
        orchestrate._act_ci_retry(pair, name, ci_intel.gate(pair, {}))
    refunded = ws_state.load(name)
    assert send.call_count == (1 if start == stop_before_second else 2)
    assert refunded["ci_receipts"]["72"]["status"] == ("queued" if start == stop_before_second else "unsent")
    assert not refunded["ci_retries"] and all("credit" not in rec for rec in refunded["ci_receipts"].values())
    pair = row(name, jobs=[{"name": "unit 1/2", "id": 71}, {"name": "unit 2/2", "id": 73}])
    ci_intel.phase([pair], run=FakeRun({"71": OOM, "73": OOM}))
    with mock.patch.object(greenlight, "run", return_value="ok") as send:
        orchestrate._act_ci_retry(pair, name, ci_intel.gate(pair, refunded))
        assert [call.args[0][3] for call in send.call_args_list] == ["71", "73"]
    assert list(ws_state.load(name)["ci_retries"].values()) == [1]

# A later write recharges the group and restores the earlier unsent shard's credit.
for outcome, status in (("ok", "accepted"), (TimeoutError(), "unknown"), (SystemExit(WORKER_FAILURE), "reserved")):
    reset()
    pair = row(status, jobs=[{"name": "unit 1/2", "id": 71}, {"name": "unit 2/2", "id": 72}])
    ci_intel.phase([pair], run=FakeRun({"71": OOM, "72": OOM}))
    with mock.patch.object(greenlight, "run", side_effect=[greenlight.SlotBusy("busy"), outcome]), expect_worker_exit(status == "reserved"):
        orchestrate._act_ci_retry(pair, status, ci_intel.gate(pair, {}))
    saved = ws_state.load(status)
    assert saved["ci_receipts"]["72"]["status"] == status
    assert list(saved["ci_retries"].values()) == [1]
    retry = ci_intel.gate(pair, saved)
    assert [job["id"] for job in retry["jobs"]] == [71]
    with mock.patch.object(greenlight, "run", return_value="ok") as send:
        orchestrate._act_ci_retry(pair, status, retry)
        assert [call.args[0][3] for call in send.call_args_list] == ["71"]
    assert ws_state.load(status)["ci_retries"] == saved["ci_retries"]

# A crash in the middle of a retry leaves three different outcomes on disk. Recover from the saved card
# with a new scan and a different job order, just as a restarted worker would.
reset()
batch = [{"name": f"unit {i}/3", "id": 80 + i} for i in range(1, 4)]
middle = row("middle", jobs=batch)
ci_intel.phase([middle], run=FakeRun({str(j["id"]): OOM for j in batch}))
before_crash = ci_intel.gate(middle, {})
with mock.patch.object(greenlight, "run", side_effect=["ok", SystemExit(WORKER_FAILURE)]) as send:
    with expect_worker_exit():
        orchestrate._act_ci_retry(middle, "middle", before_crash)
    assert [call.args[0][3] for call in send.call_args_list] == ["81", "82"]
saved = ws_state.load("middle")
assert {k: v["status"] for k, v in saved["ci_receipts"].items()} == {
    "81": "accepted", "82": "reserved", "83": "queued",
}
rescan = row("middle", jobs=list(reversed(batch)))
ci_intel.phase([rescan], run=FakeRun({str(j["id"]): OOM for j in batch}))
remaining = ci_intel.gate(rescan, saved)
assert [j["id"] for j in remaining["jobs"]] == [83]
with mock.patch.object(greenlight, "run", return_value="ok") as send:
    orchestrate._act_ci_retry(rescan, "middle", remaining)
    send.assert_called_once_with(["glab", "ci", "retry", "83", "-R", "octo/app"], timeout=60)
recovered = ws_state.load("middle")
assert sorted(recovered["ci_rerun"]) == ["81", "83"]
assert recovered["ci_retries"] == saved["ci_retries"] and list(recovered["ci_retries"].values()) == [1]
assert_confirmation_wait(rescan, before_crash, "82", "reserved")

# A 40-job pipeline is classified in four waves, each needing two default fetch budgets.
reset()
matrix = [{"name": "unit-" + chr(97 + i // 26) + chr(97 + i % 26), "id": 1000 + i} for i in range(40)]
logs = FakeRun({str(j["id"]): OOM for j in matrix} | {"2000": OOM})
with mock.patch.object(greenlight, "run", return_value="ok") as send:
    for offset in range(0, 40, 10):
        wave = row("waves", jobs=matrix[offset:])
        ci_intel.phase([wave], run=logs)
        assert ci_intel.gate(wave, ws_state.load("waves"))["do"] == "skip"
        ci_intel.phase([wave], run=logs)
        plan = ci_intel.gate(wave, ws_state.load("waves"))
        assert plan["do"] == "ci_retry" and len(plan["jobs"]) == 10
        orchestrate._act_ci_retry(wave, "waves", plan)
    assert send.call_count == 40
    settled = time.time() + ci_intel.RETRY_SETTLE + 5
    for jid in (1000, 2000):
        again = row("waves", jobs=[matrix[0] | {"id": jid}])
        ci_intel.phase([again], run=logs)
        assert ci_intel.gate(again, ws_state.load("waves"), now=settled) is None
        stale = ci_intel.gate(again, {})
        orchestrate._act_ci_retry(again, "waves", stale)
        assert send.call_count == 40
    saved = ws_state.load("waves")
    assert len(saved["ci_retries"]) == 40
    (HOME / "config.json").write_text(json.dumps({"ci_intel": {"retry_cap": 2}}))
    second_wave = ci_intel.gate(again, saved, now=settled)
    assert second_wave["do"] == "ci_retry"
    orchestrate._act_ci_retry(again, "waves", second_wave)
    assert send.call_count == 41 and ci_intel.gate(again, ws_state.load("waves"), now=settled) is None
    # Old cards could drop a charged key. Neither a fresh ID nor a stale plan restores its allowance.
    legacy = ws_state.load("waves")
    lost = ci_intel.retry_key(again["_ci"]["sha"], matrix[0])
    del legacy["ci_retries"][lost]
    ws_state.save(legacy)
    again["_ci"]["jobs"][0]["id"] = 3000
    assert ci_intel.gate(again, legacy, now=settled) is None
    stale = ci_intel.gate(again, {})
    orchestrate._act_ci_retry(again, "waves", stale)
    assert send.call_count == 41
    legacy["ci_receipts"]["3000"] = {"key": lost, "status": "queued"}
    ws_state.save(legacy)
    assert not ws_state.start_ci_job("waves", "3000", {"3000": lost}, {}, 2)
    again["_ci"]["sha"] = "e" * 14
    assert ci_intel.gate(again, legacy)["do"] == "ci_retry"

# When space runs out, retire an older head. Never drop a same-head charge for another group.
bounded = ws_state.load("bounded")
bounded["ci_retries"] = {"previous:job": 1} | {f"head:{i}": 1 for i in range(ws_state.CI_RETRY_CAP - 1)}
ws_state.save(bounded)
last_group = {"501": "head:last"}
assert ws_state.record_ci_retry("bounded", jobs=last_group) == {}
assert ws_state.start_ci_job("bounded", "501", last_group, {}, 1)
counts = ws_state.load("bounded")["ci_retries"]
assert len(counts) == ws_state.CI_RETRY_CAP and "previous:job" not in counts
assert ws_state.record_ci_retry("bounded", jobs={"502": "head:overflow"}) is None
assert ws_state.load("bounded")["ci_retries"] == counts

# A crash before writing, followed by a partial scan, must preserve the missing sibling's credit.
reset()
pair = row("partial", jobs=[{"name": "unit 1/2", "id": 71}, {"name": "unit 2/2", "id": 72}])
ci_intel.phase([pair], run=FakeRun({"71": OOM, "72": OOM}))
with mock.patch.object(ws_state, "start_ci_job", side_effect=SystemExit(WORKER_FAILURE)), expect_worker_exit():
    orchestrate._act_ci_retry(pair, "partial", ci_intel.gate(pair, {}))
with mock.patch.object(greenlight, "run", return_value="ok") as send:
    for shard in pair["_ci"]["jobs"]:
        one = pair | {"_ci": pair["_ci"] | {"jobs": [shard]}}
        partial_plan = ci_intel.gate(one, ws_state.load("partial"))
        assert partial_plan and partial_plan["do"] == "ci_retry"
        orchestrate._act_ci_retry(one, "partial", partial_plan)
    assert [call.args[0][3] for call in send.call_args_list] == ["71", "72"]
    assert list(ws_state.load("partial")["ci_retries"].values()) == [1]

# A replacement before the first reservation still shares the original batch with omitted shards.
for scenario in ("distinct", "extra", "identical", "legacy"):
    reset()
    name = f"before-start-{scenario}"
    names = ["unit", "unit"] if scenario == "identical" else ["unit 1/2", "unit 2/2"]
    pair = row(name, jobs=[{"name": title, "id": 71 + i} for i, title in enumerate(names)])
    ci_intel.phase([pair], run=FakeRun({"71": OOM, "72": OOM}))
    with mock.patch.object(ws_state, "start_ci_job", side_effect=SystemExit(WORKER_FAILURE)), expect_worker_exit():
        orchestrate._act_ci_retry(pair, name, ci_intel.gate(pair, {}))
    card = ws_state.load(name)
    if scenario == "legacy":
        for rec in card["ci_receipts"].values():
            del rec["slot"]
            del rec["batch"]
        ws_state.save(card)
    incoming = [{"name": names[0], "id": 73}]
    if scenario == "extra":
        incoming.append({"name": "unit 3/3", "id": 74})
    replacement = row(name, jobs=incoming)
    ci_intel.phase([replacement], run=FakeRun({"73": OOM, "74": OOM}))
    plan = ci_intel.gate(replacement, card)
    with mock.patch.object(greenlight, "run", return_value="ok") as send:
        if scenario in ("distinct", "extra"):
            orchestrate._act_ci_retry(replacement, name, plan)
            remaining = [pair["_ci"]["jobs"][1]]
        else:
            # A single replacement cannot identify which sibling to retire, even under lock.
            assert plan is None
            stale = ci_intel.gate(replacement, {})
            stale["observed"] = {jid: rec.get("batch") for jid, rec in card["ci_receipts"].items()}
            orchestrate._act_ci_retry(replacement, name, stale)
            send.assert_not_called()
            assert ws_state.load(name)["ci_receipts"] == card["ci_receipts"]
            remaining = [pair["_ci"]["jobs"][1], replacement["_ci"]["jobs"][0]]
        follow = pair | {"_ci": pair["_ci"] | {"jobs": remaining}}
        resume = ci_intel.gate(follow, ws_state.load(name))
        assert resume and resume["do"] == "ci_retry", scenario
        orchestrate._act_ci_retry(follow, name, resume)
        expected = ["72", "73", "74"] if scenario == "extra" else ["72", "73"]
        assert sorted(call.args[0][3] for call in send.call_args_list) == expected
        saved = ws_state.load(name)
        assert saved["ci_receipts"]["71"]["status"] == "superseded"
        assert list(saved["ci_retries"].values()) == [1]

# At cap two, a replacement supersedes the absent shard only if it has that shard's name.
for replaced in (1, 2):
    reset()
    (HOME / "config.json").write_text(json.dumps({"ci_intel": {"retry_cap": 2}}))
    name = f"replacement-{replaced}"
    pair = row(name, jobs=[{"name": "unit 1/2", "id": 71}, {"name": "unit 2/2", "id": 72}])
    ci_intel.phase([pair], run=FakeRun({"71": OOM, "72": OOM}))
    with mock.patch.object(ws_state, "start_ci_job", side_effect=SystemExit(WORKER_FAILURE)), expect_worker_exit():
        orchestrate._act_ci_retry(pair, name, ci_intel.gate(pair, {}))
    with mock.patch.object(greenlight, "run", return_value="ok") as send:
        first_only, absent = [pair | {"_ci": pair["_ci"] | {"jobs": [j]}} for j in pair["_ci"]["jobs"]]
        orchestrate._act_ci_retry(first_only, name, ci_intel.gate(first_only, ws_state.load(name)))
        stale = ci_intel.gate(absent, ws_state.load(name))
        assert stale["do"] == "ci_retry"
        replacement = row(name, jobs=[{"name": f"unit {replaced}/2", "id": 73}])
        ci_intel.phase([replacement], run=FakeRun({"73": OOM}))
        orchestrate._act_ci_retry(replacement, name, ci_intel.gate(replacement, ws_state.load(name)))
        assert (ci_intel.gate(absent, ws_state.load(name)) is None) == (replaced == 2)
        orchestrate._act_ci_retry(absent, name, stale)
        assert [call.args[0][3] for call in send.call_args_list] == (["71", "73"] if replaced == 2 else ["71", "73", "72"])
        assert list(ws_state.load(name)["ci_retries"].values()) == [2]
reset()

# A partial snapshot of two same-named jobs must not mistake a known sibling for a replacement.
reset()
twins = row("twins", jobs=[{"name": "unit", "stage": "checks", "id": i} for i in (71, 72)])
ci_intel.phase([twins], run=FakeRun({"71": OOM, "72": OOM}))
with mock.patch.object(ws_state, "start_ci_job", side_effect=SystemExit(WORKER_FAILURE)), expect_worker_exit():
    orchestrate._act_ci_retry(twins, "twins", ci_intel.gate(twins, {}))
with mock.patch.object(greenlight, "run", return_value="ok") as send:
    for shard in twins["_ci"]["jobs"]:
        one = twins | {"_ci": twins["_ci"] | {"jobs": [shard]}}
        current = ci_intel.gate(one, ws_state.load("twins"))
        assert current and current["do"] == "ci_retry"
        orchestrate._act_ci_retry(one, "twins", current)
    assert [call.args[0][3] for call in send.call_args_list] == ["71", "72"]

# Only a plan that observed an older job can replace it, even on a card predating shard identity.
reset()
(HOME / "config.json").write_text(json.dumps({"ci_intel": {"retry_cap": 2}}))
older = row("ordering", jobs=[{"name": "unit", "id": 70}])
newer = row("ordering", jobs=[{"name": "unit", "id": 71}])
for snapshot in (older, newer):
    ci_intel.phase([snapshot], run=FakeRun({"70": OOM, "71": OOM}))
stale = ci_intel.gate(older, {})
with mock.patch.object(ws_state, "start_ci_job", side_effect=SystemExit(WORKER_FAILURE)), expect_worker_exit():
    orchestrate._act_ci_retry(newer, "ordering", ci_intel.gate(newer, {}))
with mock.patch.object(greenlight, "run", return_value="ok") as send:
    orchestrate._act_ci_retry(older, "ordering", stale)
    send.assert_not_called()
    legacy = ws_state.load("ordering")
    assert legacy["ci_receipts"]["71"]["status"] == "queued"
    del legacy["ci_receipts"]["71"]["slot"]
    ws_state.save(legacy)
    replacement = row("ordering", jobs=[{"name": "unit", "id": 73}])
    ci_intel.phase([replacement], run=FakeRun({"73": OOM}))
    orchestrate._act_ci_retry(replacement, "ordering", ci_intel.gate(replacement, legacy))
    orchestrate._act_ci_retry(newer, "ordering", ci_intel.gate(newer, legacy))
    mixed = row("ordering", jobs=[{"name": "unit", "id": 71}, {"name": "other", "id": 88}])
    ci_intel.phase([mixed], run=FakeRun({"71": OOM, "88": OOM}))
    current = ci_intel.gate(mixed, ws_state.load("ordering"))
    assert [job["id"] for job in current["jobs"]] == [88]
    orchestrate._act_ci_retry(mixed, "ordering", current)
    assert [call.args[0][3] for call in send.call_args_list] == ["73", "88"]
reset()

# A local refusal still refunds its batch if a sibling was superseded before completion.
original = {"71": "head:unit", "72": "head:unit"}
assert ws_state.record_ci_retry("refund-race", jobs=original, slots={"71": "a", "72": "b"}, cap=2) == {}
charged = {}
assert ws_state.start_ci_job("refund-race", "71", original, charged, 2)
batch_id = ws_state.load("refund-race")["ci_receipts"]["72"]["batch"]
assert ws_state.record_ci_retry("refund-race", jobs={"73": "head:unit"}, slots={"73": "b"},
                                observed={"72": batch_id}, cap=2) == {}
ws_state.finish_ci_retry("refund-race", original, charged, {"71": "unsent"}, "71")
assert not ws_state.load("refund-race")["ci_retries"]
assert not ws_state.start_ci_job("refund-race", "72", original, charged, 2)

# unretryable job (no forge id/url) falls back to None (agent dispatch) instead of deadlocking
no_id = row("noid", jobs=[{"name": "unit", "stage": "test", "url": "https://example.test/x"}])
no_id["_ci"] = {"jobs": [{"name": "unit", "stage": "test", "url": "https://example.test/x", "sig": "s1", "kind": "infra", "infra": "oom", "outage": None}], "sha": "aaaaaaaaaaaa"}
assert ci_intel.gate(no_id, ws_state.load("noid")) is None

# ---- verified flakes, and never retrying a test the branch touched

reset()
f1 = row("delta", sha="d" * 14, jobs=[{"name": "unit", "stage": "test", "url": "u", "id": 31}])
ci_intel.phase([f1], run=FakeRun({"31": FLAKY}))
assert ci_intel.gate(f1, ws_state.load("delta")) is None  # an unverified test failure: an agent's
sig = f1["_ci"]["jobs"][0]["sig"]
passed = row("delta", sha="d" * 14, pipeline="success", step="review")
assert ci_intel.phase([passed])["verified"] == 1 and ci_intel.load()["sigs"][sig]["verified"]
assert [f["sig"] for f in ci_intel._flakes(ci_intel.load())] == [sig]
f2 = row("eps", sha="e" * 14, jobs=[{"name": "unit", "stage": "test", "url": "u", "id": 32}])
ci_intel.phase([f2], run=FakeRun({"32": FLAKY}))
assert f2["_ci"]["jobs"][0]["verified"] and not f2["_ci"]["jobs"][0]["outage"]
ws_state.update("eps")
card = ws_state.load("eps") | {"touched_files": ["scripts/other.py"]}
g = ci_intel.gate(f2, card)
assert g["do"] == "ci_retry" and g["why"] == "verified flake", g
card = ws_state.load("eps") | {"touched_files": ["tests/test_net.py", "scripts/other.py"]}
assert ci_intel.gate(f2, card) is None  # the failing test is in the diff: never auto-retried
assert ci_intel.gate(f2, ws_state.load("eps") | {"touched_files": []}) is None  # unknown diff: fail safe
assert ci_intel.touches(["x/pool"], ["x/pool/pool.go"]) and ci_intel.touches(["tests/a.py"], ["tests/a.py"])
assert not ci_intel.touches(["tests/a.py"], ["tests/b.py"])
# a flaky test hitting two branches is a flake, not a broken base
f3 = row("zeta", sha="f" * 14, jobs=[{"name": "unit", "stage": "test", "url": "u", "id": 33}])
ci_intel.phase([f3], run=FakeRun({"33": FLAKY}))
assert not f3["_ci"]["jobs"][0]["outage"]

# ---- verified and audit stages are never retried or held

reset()
for stage, name in (("verified", "unit"), ("audit", "unit"), ("test", "audit-gate")):
    p = row(f"prot-{stage}", jobs=[{"name": name, "stage": stage, "url": "u", "id": 41}])
    ci_intel.phase([p], run=FakeRun({"41": OOM}))
    assert ci_intel.gate(p, ws_state.load(p["card"])) is None, stage
    assert ci_intel.retryable(p["_ci"]["jobs"][0], ["a"]) is None
# even across >=2 branches, a protected job name (audit-gate) is never held or emitted as an outage group
reset()
pa = row("prot-a", jobs=[{"name": "audit-gate", "stage": "test", "url": "u1", "id": 42}])
pb = row("prot-b", sha="eeee1111222233", jobs=[{"name": "audit-gate", "stage": "test", "url": "u2", "id": 43}])
pres = ci_intel.phase([pa, pb], run=FakeRun({"42": OOM, "43": OOM}))
assert pres["outages"] == [] and ci_intel.outage_groups([pa, pb]) == {}
assert ci_intel.gate(pa, ws_state.load("prot-a")) is None and ci_intel.gate(pb, ws_state.load("prot-b")) is None
# a row with an already-working agent is not counted in outage_groups
pa["next"]["owner"] = "working"
assert ci_intel.outage_groups([pa]) == {}
not_ci = row("notci", step="verified")
not_ci["_ci"] = {"jobs": [{"name": "unit", "sig": "x", "kind": "infra", "infra": "oom", "outage": None}], "sha": "a"}
assert ci_intel.gate(not_ci, ws_state.load("notci")) is None
# empty paths/touched do not false-match
assert not ci_intel.touches(["", "/"], ["a.py"]) and not ci_intel.touches(["a.py"], [""])

# ---- rate-limit-bounded log fetching

reset()
(HOME / "config.json").write_text(json.dumps({"ci_intel": {"max_fetch": 2}}))
many = [row(f"m{i}", sha=f"{i:014d}", jobs=[{"name": "unit", "stage": "test", "url": "u", "id": 100 + i}]) for i in range(5)]
run = FakeRun({str(100 + i): OOM for i in range(5)})
res = ci_intel.phase(many, run=run)
assert len(run.calls) == 2 and res["fetched"] == 2, run.calls
deferred = [r for r in many if "sig" not in r["_ci"]["jobs"][0]]
assert len(deferred) == 3 and all(r["_ci"]["deferred_since"] for r in deferred)
assert ci_intel.gate(deferred[0], ws_state.load(deferred[0]["card"]))["do"] == "skip"  # waits for its log, a few ticks at most
assert ci_intel.gate(deferred[0], ws_state.load(deferred[0]["card"]), now=time.time() + 3600) is None  # then dispatched as before
res = ci_intel.phase(many, run=run)  # cached: only the 3 deferred ones, 2 of them this tick
assert len(run.calls) == 4 and res["fetched"] == 2
ci_intel.phase(many, run=run)
assert len(run.calls) == 5 and all("sig" in r["_ci"]["jobs"][0] for r in many)
ci_intel.phase(many, run=run)
assert len(run.calls) == 5  # every log cached by (project, job id): no more forge calls
assert len(list(ci_intel.LOGS.glob("*.log"))) == 5
# a rate-limited fetch spends the rest of the tick's budget
reset()
(HOME / "config.json").write_text(json.dumps({"ci_intel": {"max_fetch": 6}}))
err = RuntimeError("glab: 429 Too Many Requests")
err._gl_class = "rate_limit"
run = FakeRun({}, fail=err)
res = ci_intel.phase([row(f"rl{i}", jobs=[{"name": "unit", "stage": "test", "url": "u", "id": 200 + i}]) for i in range(4)], run=run)
assert len(run.calls) == 1 and res["rate_limited"], run.calls
# a failure that isn't a rate limit doesn't stop the others, and leaves the job unclassified
run = FakeRun({}, fail=RuntimeError("glab: 404 Not Found"))
ci_intel.phase([row(f"nf{i}", jobs=[{"name": "unit", "stage": "test", "url": "u", "id": 300 + i}]) for i in range(3)], run=run)
assert len(run.calls) == 3
missing = row("unavailable", jobs=[{"name": "unit", "id": 399}])
ci_intel.phase([missing], run=run)
assert ci_intel.gate(missing, {})["recheck_at"] > time.time()
ci_intel.phase([missing], run=FakeRun({"399": OOM}))
assert ci_intel.gate(missing, {})["do"] == "ci_retry"
(HOME / "config.json").unlink()
# per-row job cap
lots = row("lots", jobs=[{"name": f"j{i}", "stage": "test", "url": "u", "id": 400 + i} for i in range(30)])
ci_intel.phase([lots], run=FakeRun({str(400 + i): OOM for i in range(30)}))
assert len(lots["_ci"]["jobs"]) == ci_intel.JOBS_PER_ROW
# GitHub: a job id from the Actions URL
gh_job = {"name": "build", "stage": "CI", "url": "https://github.com/o/r/actions/runs/555/job/777"}
assert ci_intel.fetch_cmd("github", "o/r", gh_job) == ["gh", "run", "view", "--job", "777", "--log-failed", "-R", "o/r"]
assert ci_intel.retry_cmd("github", "o/r", gh_job) == ["gh", "run", "rerun", "--job", "777", "-R", "o/r"]
assert ci_intel.fetch_cmd("github", "o/r", {"name": "x", "url": "https://example.test/checks"}) is None

# ---- ledger: bounded, atomic, private

reset()
led = ci_intel.blank()
now = time.time()
for i in range(ci_intel.MAX_SIGS + 50):
    ci_intel.record_failure(led, "octo/app", f"b{i}", f"{i:012d}", ci_intel.classify("j", f"FAILED tests/t.py::t{i}"), now=now + i)
ci_intel.record_failure(led, "octo/app", "old", "0", ci_intel.classify("j", "FAILED tests/t.py::old"), now=now - ci_intel.TTL - 10)
ci_intel.save(led)
led = ci_intel.load()
assert len(led["sigs"]) == ci_intel.MAX_SIGS and len(led["pending"]) <= ci_intel.MAX_PENDING
assert oct(ci_intel.LEDGER.stat().st_mode)[-3:] == "600"
assert not list(HOME.glob("ci_intel.*.tmp"))
raw = ci_intel.LEDGER.read_text()
# A salted hex hash can contain "b12" by chance. Check the actual branch for every retained sighting.
for signature in json.loads(raw)["sigs"].values():
    assert signature["seen"]
    for sighting in signature["seen"]:
        branch = f"b{int(sighting['sha'])}"
        assert sighting["b"] != branch and sighting["b"] == ci_intel.branch_h(branch)
ci_intel.LEDGER.write_text("{not json")
assert ci_intel.load() == ci_intel.blank()
ci_intel.LEDGER.write_text("[]")
assert ci_intel.load() == ci_intel.blank()

# ---- notes for the Fix CI prompt outside a tick (dashboard button) & card sync/clear

reset()
nr = row("notes", jobs=[{"name": "unit", "stage": "test", "url": "u", "id": 501}, {"name": "lint", "stage": "test", "url": "u", "id": 502}])
nr2 = row("notes2", sha="99998888777766", jobs=[{"name": "unit", "stage": "test", "url": "u2", "id": 503}])
cards_map = {"notes": ws_state.load("notes"), "notes2": ws_state.load("notes2")}
ci_intel.phase([nr, nr2], cards=cards_map, run=FakeRun({"501": OOM, "502": FLAKY, "503": OOM}))
assert cards_map["notes"]["ci_intel"] and "infra_outage across 2 branches" in cards_map["notes"]["ci_intel"][0]
plain = {k: v for k, v in nr.items() if k != "_ci"}
lines = ci_intel.notes_for(plain)
assert len(lines) == 2 and lines[0].startswith("unit: infra (oom)") and "infra_outage across 2 branches" in lines[0] and "test failure: tests/test_net.py::test_retry" in lines[1], lines
assert ci_intel.notes_for(row("nothing", jobs=[{"name": "unit", "stage": "test", "url": "u", "id": 999}])) == []
assert "{ci_notes}" in (pathlib.Path(__file__).resolve().parent.parent / "prompts" / "ci.md").read_text()
# once the pipeline passes, card["ci_intel"] is cleared on disk and in the in-memory cards dict
nr_ok = row("notes", sha=nr["mr"]["sha"], pipeline="success", step="review")
ci_intel.phase([nr_ok], cards=cards_map)
assert cards_map["notes"]["ci_intel"] == [] and ws_state.load("notes")["ci_intel"] == []
# empty sha never verifies a flake
led_e = ci_intel.blank()
ci_intel.record_failure(led_e, "octo/app", "b", "", ci_intel.classify("j", FLAKY))
assert led_e["pending"] == {} and ci_intel.record_pass(led_e, "octo/app", "") == []

# ---- CLI

buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert ci_intel.main(["summary"]) == 0
s = json.loads(buf.getvalue())
assert s["signatures"] == 2 and s["by_kind"] == {"infra": 1, "test": 1} and s["verified_flakes"] == 2, s
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert ci_intel.main(["flakes"]) == 0
assert "test_net.py::test_retry" in buf.getvalue()
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert ci_intel.main(["flakes", "--json"]) == 0
assert len(json.loads(buf.getvalue())) == 2
reset()
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert ci_intel.main(["flakes"]) == 0
assert "no verified flakes" in buf.getvalue()
logf = HOME / "job.log"
logf.write_text(OOM)
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert ci_intel.main(["classify", str(logf), "--job", "unit"]) == 0
assert json.loads(buf.getvalue())["infra"] == "oom"
buf = io.StringIO()
with contextlib.redirect_stdout(buf), mock.patch("sys.stdin", io.StringIO(FLAKY)):
    assert ci_intel.main(["classify"]) == 0
assert json.loads(buf.getvalue())["kind"] == "test"

# ---- an aggregate gate job and a job that's red on the target branch too

def gh_forge(logs, runs=(), main_jobs=(), list_fail=None):
    """A fake greenlight.run for GitHub: job logs, the target's `gh run list`, and its run's jobs."""
    calls = []
    def run(cmd, timeout=None, tries=1):
        calls.append(cmd)
        if cmd[:3] == ["gh", "run", "view"] and "--job" in cmd:
            return logs[cmd[cmd.index("--job") + 1]]
        if cmd[:3] == ["gh", "run", "list"]:
            if list_fail:
                raise list_fail
            return json.dumps(list(runs))
        if cmd[:3] == ["gh", "run", "view"]:
            return json.dumps({"jobs": list(main_jobs)})
        raise AssertionError(cmd)
    run.calls = calls
    return run


def gh_row(name, sha="a1b2c3d4e5f6a7", gate=True):
    jobs = [{"name": "macos-swift", "stage": "tests", "url": "https://github.com/octo/app/actions/runs/9/job/31"}]
    if gate:
        jobs.append({"name": "ci-gate", "stage": "tests", "url": "https://github.com/octo/app/actions/runs/9/job/32"})
    return row(name, sha=sha, forge="github", jobs=jobs)


GATE_LOG = "Verify all required checks passed\nmacos-swift:     failure\n##[error]Process completed with exit code 1."
UITEST = "Traceback (most recent call last):\n  File \"scripts/uitest.py\", line 80, in main\nTimeoutError: app did not answer"
MAIN_RED = [{"databaseId": 77, "conclusion": "failure"}]
assert ci_intel.signal_jobs([{"name": "macos-swift"}, {"name": "ci-gate"}], "github") == [{"name": "macos-swift"}]
assert ci_intel.signal_jobs([{"name": "ci-gate"}], "github") == [{"name": "ci-gate"}]  # alone, the gate's failure is its own
# GitLab's retry leaves an already-failed gate job failed: there it stays a failure of its own
assert ci_intel.signal_jobs([{"name": "unit"}, {"name": "ci-gate"}], "gitlab") == [{"name": "unit"}, {"name": "ci-gate"}]
reset()
glg = row("glgate", jobs=[{"name": "unit", "stage": "test", "url": "u", "id": 101}, {"name": "ci-gate", "stage": "test", "url": "u", "id": 102}])
ci_intel.phase([glg], run=FakeRun({"101": OOM, "102": GATE_LOG}), cards={})
assert ci_intel.gate(glg, ws_state.load("glgate")) is None  # an agent's, as before: no retry that leaves the pipeline red
# the gate job beside an infra failure no longer blocks its retry, and isn't re-run itself (GitHub re-runs it as a dependent)
reset()
ag = gh_row("agg")
ci_intel.phase([ag], run=gh_forge({"31": OOM, "32": GATE_LOG}))
g = ci_intel.gate(ag, ws_state.load("agg"))
assert g and g["do"] == "ci_retry" and [j["name"] for j in g["jobs"]] == ["macos-swift"] and g["why"] == "infra (oom)", g
# a job that main's latest finished run failed too is retried once at a commit, never twice
reset()
fr = gh_forge({"31": UITEST, "32": GATE_LOG}, runs=[{"databaseId": 78, "conclusion": "cancelled"}, *MAIN_RED],
              main_jobs=[{"name": "macos-swift", "conclusion": "failure"}, {"name": "ci-gate", "conclusion": "failure"}])
rm = gh_row("redmain")
ci_intel.phase([rm], run=fr)
assert ["gh", "run", "list", "-R", "octo/app", "--branch", "main", "--workflow", "tests", "--event", "push", "--status", "completed", "--limit", "5",
        "--json", "databaseId,conclusion"] in fr.calls and ["gh", "run", "view", "77", "-R", "octo/app", "--json", "jobs"] in fr.calls, fr.calls
assert rm["_ci"]["jobs"][0]["red_on"] == "main" and "red_on" not in rm["_ci"]["jobs"][1], rm["_ci"]
assert ci_intel.wait_for_ci({**rm, "_ci": None})  # YOLO reads the scan saved before phase()
assert "it failed in main's latest run too" in ws_state.load("redmain")["ci_intel"][0]
g = ci_intel.gate(rm, ws_state.load("redmain"))
assert g["do"] == "ci_retry" and g["why"] == "red on main" and [j["name"] for j in g["jobs"]] == ["macos-swift"], g
calls = []
with mock.patch.object(greenlight, "run", side_effect=lambda cmd, timeout=None: calls.append(cmd) or ""), mock.patch.object(orchestrate, "log"):
    assert orchestrate._act_ci_retry(rm, "redmain", g) == ["ci-retried redmain: macos-swift (red on main)"]
assert calls == [["gh", "run", "rerun", "--job", "31", "-R", "octo/app"]], calls
n = len(fr.calls)
ci_intel.phase([rm], run=fr)  # the next tick: main's run is read once per TARGET_TTL, not every tick
assert [c for c in fr.calls[n:] if c[:3] == ["gh", "run", "list"]] == [] and rm["_ci"]["jobs"][0]["red_on"] == "main"
assert ci_intel.gate(rm, ws_state.load("redmain"), now=time.time() + ci_intel.RETRY_SETTLE + 1) is None  # retried at this commit: an agent's
# main green on that job, and no verified flake: an agent takes it, no retry
reset()
gr = gh_row("greenmain", gate=False)
ci_intel.phase([gr], run=gh_forge({"31": UITEST}, runs=[{"databaseId": 79, "conclusion": "success"}]))
assert "red_on" not in gr["_ci"]["jobs"][0] and ci_intel.gate(gr, ws_state.load("greenmain")) is None
# main's run can't be read: no retry, and the failed read is cached too (no call every tick)
reset()
fl = gh_row("failmain")
ff = gh_forge({"31": UITEST, "32": GATE_LOG}, list_fail=RuntimeError("gh: HTTP 502"))
ci_intel.phase([fl], run=ff)
assert "red_on" not in fl["_ci"]["jobs"][0] and ci_intel.gate(fl, ws_state.load("failmain")) is None
n = len(ff.calls)
ci_intel.phase([fl], run=ff)
assert not [c for c in ff.calls[n:] if c[:3] == ["gh", "run", "list"]], ff.calls[n:]
# a verify/audit stage is never read against main or retried
reset()
pv = row("protv", forge="github", jobs=[{"name": "verify", "stage": "verify", "url": "https://github.com/octo/app/actions/runs/9/job/33"}])
pf = gh_forge({"33": UITEST}, runs=MAIN_RED, main_jobs=[{"name": "verify", "conclusion": "failure"}])
ci_intel.phase([pv], run=pf)
assert not [c for c in pf.calls if c[:3] == ["gh", "run", "list"]] and ci_intel.gate(pv, ws_state.load("protv")) is None
# GitLab: the target's latest finished pipeline's failed jobs (allow_failure ones don't count)
glr = {"projects/octo%2Fapp/pipelines?ref=main&scope=finished&per_page=5": [{"id": 5, "status": "canceled"}, {"id": 4, "status": "failed"}],
       "projects/octo%2Fapp/pipelines/4/jobs?scope[]=failed&per_page=100": [{"name": "unit 2/4"}, {"name": "lint", "allow_failure": True}]}
assert ci_intel.target_red("gitlab", "octo/app", "main", "", lambda cmd, timeout=None: json.dumps(glr[cmd[2]])) == ["unit"]
# an old target read is never an answer: a key left unread this tick (read cap, or after a refusal) tags nothing
reset()
st = gh_row("stale")
with ci_intel.locked() as led:
    led["targets"]["github|octo/app|main|tests"] = {"ts": time.time() - ci_intel.TARGET_TTL - 5, "red": ["macos-swift"]}
sf = gh_forge({"31": UITEST, "32": GATE_LOG})
with mock.patch.object(ci_intel, "MAX_TARGETS", 0):
    ci_intel.phase([st], run=sf)
assert "red_on" not in st["_ci"]["jobs"][0] and not [c for c in sf.calls if c[:3] == ["gh", "run", "list"]], st["_ci"]
assert ci_intel.gate(st, ws_state.load("stale")) is None
# an outage beside the aggregate gate job: gate() holds the rows, and outage_groups() groups them for the one ping
reset()
oh = [gh_row(f"outg{i}", sha=f"{i}1b2c3d4e5f6a7") for i in range(3)]
ci_intel.phase(oh, run=gh_forge({"31": OOM, "32": GATE_LOG}))
holds = [ci_intel.gate(r, ws_state.load(r["card"])) for r in oh]
assert all(h and h["do"] == "ci_hold" for h in holds), holds
grp = ci_intel.outage_groups(oh)
assert list(grp) == [holds[0]["group"]] and sorted(grp[holds[0]["group"]]["ws"]) == sorted(r["id"] for r in oh), grp

# ---- GitHub Actions runner cancellation fallback (check-run annotations when --log-failed is empty)
reset()
ann_calls = []


def gh_cancel_run(cmd, timeout=None, tries=1):
    ann_calls.append(cmd)
    if cmd[:3] == ["gh", "run", "view"] and "--log-failed" in cmd:
        return ""
    if cmd[:2] == ["gh", "api"] and cmd[2].endswith("/check-runs/31/annotations"):
        return json.dumps([{"annotation_level": "failure", "message": "The operation was canceled."}])
    raise AssertionError(cmd)


canceled = gh_row("canceled", gate=False)
ci_intel.phase([canceled], run=gh_cancel_run)
assert ["gh", "api", "repos/octo/app/check-runs/31/annotations"] in ann_calls, ann_calls
cj = canceled["_ci"]["jobs"][0]
assert cj["kind"] == "infra" and cj["infra"] == "runner", cj
cg = ci_intel.gate(canceled, ws_state.load("canceled"))
assert cg and cg["do"] == "ci_retry" and cg["why"] == "infra (runner)", cg
# rate-limited annotations fallback stops budget and does not cache empty log
reset()
rl_err = RuntimeError("gh: 429 Too Many Requests")
rl_err._gl_class = "rate_limit"


def gh_cancel_rl(cmd, timeout=None, tries=1):
    if cmd[:3] == ["gh", "run", "view"] and "--log-failed" in cmd:
        return ""
    raise rl_err


rl_budget = ci_intel.Budget(3)
assert ci_intel.fetch_log("github", "octo/app", canceled["mr"]["failed_jobs"][0], rl_budget, run=gh_cancel_rl) is None
assert rl_budget.stopped and not ci_intel._log_file("octo/app", "31").exists()

# transient non-404 annotations error (timeout / 502) does not poison the empty log cache
reset()
tr_err = RuntimeError("gh: HTTP 502 Bad Gateway")
tr_err._gl_class = "transient"


def gh_cancel_502(cmd, timeout=None, tries=1):
    if cmd[:3] == ["gh", "run", "view"] and "--log-failed" in cmd:
        return ""
    raise tr_err


tr_budget = ci_intel.Budget(3)
assert ci_intel.fetch_log("github", "octo/app", canceled["mr"]["failed_jobs"][0], tr_budget, run=gh_cancel_502) is None
assert not tr_budget.stopped and not ci_intel._log_file("octo/app", "31").exists()

# ---- false base_broken avoided when main already has a recent green pass
reset()
import datetime as _dt  # noqa: E402
t_now = time.time()
main_passed_ts = _dt.datetime.fromtimestamp(t_now - 600, _dt.UTC).isoformat()
TEST_FAIL = "FAILED tests/test_dash.py::test_layout - AssertionError: wrong height\n1 failed"
bb1 = row("bb1", sha="1111aaaa2222bb", forge="github",
          jobs=[{"name": "macos-swift", "stage": "tests", "url": "https://github.com/octo/app/actions/runs/10/job/401"}])
bb2 = row("bb2", sha="3333cccc4444dd", forge="github",
          jobs=[{"name": "macos-swift", "stage": "tests", "url": "https://github.com/octo/app/actions/runs/11/job/402"}])
green_main = gh_forge(
    {"401": TEST_FAIL, "402": TEST_FAIL},
    runs=[{"databaseId": 88, "headSha": "main-green-sha", "conclusion": "success"}],
    main_jobs=[{"name": "macos-swift", "conclusion": "success", "completedAt": main_passed_ts}],
)
res_gm = ci_intel.phase([bb1, bb2], run=green_main, now=t_now)
assert res_gm["outages"] == [], res_gm
assert bb1["_ci"]["jobs"][0]["outage"] is None and bb1["_ci"]["jobs"][0]["target_pass"] == "main-green-sha"
assert bb2["_ci"]["jobs"][0]["outage"] is None and bb2["_ci"]["jobs"][0]["target_pass"] == "main-green-sha"
assert ci_intel.gate(bb1, {}, now=t_now) is None and ci_intel.gate(bb2, {}, now=t_now) is None

# stale main pass (older than window_hours and before failure) still holds suspected base_broken
reset()
stale_ts = _dt.datetime.fromtimestamp(t_now - 14 * 86400, _dt.UTC).isoformat()
sb1 = row("sb1", sha="1111aaaa2222bb", forge="github",
          jobs=[{"name": "macos-swift", "stage": "tests", "url": "https://github.com/octo/app/actions/runs/12/job/403"}])
sb2 = row("sb2", sha="3333cccc4444dd", forge="github",
          jobs=[{"name": "macos-swift", "stage": "tests", "url": "https://github.com/octo/app/actions/runs/13/job/404"}])
stale_main = gh_forge(
    {"403": TEST_FAIL, "404": TEST_FAIL},
    runs=[{"databaseId": 89, "headSha": "old-main-sha", "conclusion": "success"}],
    main_jobs=[{"name": "macos-swift", "conclusion": "success", "completedAt": stale_ts}],
)
res_sm = ci_intel.phase([sb1, sb2], run=stale_main, now=t_now)
assert len(res_sm["outages"]) == 1 and ci_intel.gate(sb1, {}, now=t_now)["do"] == "ci_hold", res_sm

# when base itself failed, only a pass strictly after base's failure lifts the hold (even if a stale feature branch failed later)
reset()
led_b = ci_intel.blank()
info_b = ci_intel.classify("macos-swift", TEST_FAIL)
ci_intel.record_failure(led_b, "octo/app", "main", "base111", info_b, base=True, now=t_now - 200, job_id="501")
ci_intel.record_failure(led_b, "octo/app", "feat", "feat111", info_b, base=False, now=t_now - 50, job_id="502")
job_b = {"name": "macos-swift", "sig": info_b["sig"], "outage": {"class": "base_broken"}}
old_pass = {"passes": {"macos-swift": {"sha": "before", "ts": t_now - 300}}}
assert ci_intel._apply_target_pass(led_b, "octo/app", job_b, old_pass, t_now) is None and job_b["outage"]
new_pass = {"passes": {"macos-swift": {"sha": "fixed-sha", "ts": t_now - 100}}}
assert ci_intel._apply_target_pass(led_b, "octo/app", job_b, new_pass, t_now) == new_pass["passes"]["macos-swift"]
assert job_b["outage"] is None and job_b["target_pass"] == "fixed-sha"

# ---- "Keep holding" (choice=0) still auto-recovers base_broken once main passes
reset()
kh1 = row("kh1", sha="aaaa1111bbbb22", forge="github",
          jobs=[{"name": "macos-swift", "stage": "tests", "url": "https://github.com/octo/app/actions/runs/20/job/601"}])
kh2 = row("kh2", sha="cccc3333dddd44", forge="github",
          jobs=[{"name": "macos-swift", "stage": "tests", "url": "https://github.com/octo/app/actions/runs/21/job/602"}])
red_main = gh_forge(
    {"601": TEST_FAIL, "602": TEST_FAIL},
    runs=[{"databaseId": 90, "headSha": "broken-sha", "conclusion": "failure"}],
    main_jobs=[{"name": "macos-swift", "conclusion": "failure"}],
)
res_kh = ci_intel.phase([kh1, kh2], run=red_main, now=t_now)
assert len(res_kh["outages"]) == 1, res_kh
kh_group = res_kh["outages"][0]
(HOME / "decisions.jsonl").write_text(json.dumps({"key": kh_group, "answered": int(t_now), "choice": 0}) + "\n")
ci_intel.clear_caches()
# while main is still red, Keep holding keeps both held
res_still = ci_intel.phase([kh1, kh2], run=red_main, now=t_now + 10)
assert res_still["outages"] == [kh_group] and ci_intel.gate(kh1, {}, now=t_now + 10)["do"] == "ci_hold"
# once main passes (after TARGET_TTL), _recover_targets and recovered_rows lift the hold despite choice=0
t_fixed = t_now + ci_intel.TARGET_TTL + 10
fixed_ts = _dt.datetime.fromtimestamp(t_fixed - 5, _dt.UTC).isoformat()
fixed_main = gh_forge(
    {"601": TEST_FAIL, "602": TEST_FAIL},
    runs=[{"databaseId": 91, "headSha": "main-fixed-sha", "conclusion": "success"}],
    main_jobs=[{"name": "macos-swift", "conclusion": "success", "completedAt": fixed_ts}],
)
res_rec = ci_intel.phase([kh1, kh2], run=fixed_main, now=t_fixed)
assert res_rec["outages"] == [] and res_rec["recovered"] == [kh_group], res_rec
assert ci_intel.gate(kh1, {}, now=t_fixed) is None and ci_intel.gate(kh2, {}, now=t_fixed) is None
assert list(ci_intel.recovered_rows([kh1, kh2], res_rec["recovered"])) == [kh1, kh2]
# saved_hold() / _cached_ci() also sees the target pass despite choice=0
plain_kh1 = {k: v for k, v in kh1.items() if k != "_ci"}
with mock.patch.object(time, "time", return_value=t_fixed + 1):
    assert ci_intel.saved_hold(plain_kh1) is None

# _cached_ci / saved_hold must NOT clear infra_outage when a recent passes|... entry is cached on main
reset()
inf_rows = [row(f"inf{i}", sha=f"{i}111aaaa2222bb", forge="github",
                jobs=[{"name": "macos-swift", "stage": "tests", "url": f"https://github.com/octo/app/actions/runs/3{i}/job/70{i}"}])
            for i in range(3)]
ci_intel.phase(inf_rows, run=gh_forge({"700": OOM, "701": OOM, "702": OOM}), now=t_now)
with ci_intel.locked() as led_i:
    led_i["targets"]["passes|github|octo/app|main|tests"] = {
        "ts": t_now + 5, "passes": {"macos-swift": {"sha": "main-green", "ts": t_now + 4}},
    }
plain_inf = {k: v for k, v in inf_rows[0].items() if k != "_ci"}
with mock.patch.object(time, "time", return_value=t_now + 6):
    assert ci_intel.saved_hold(plain_inf) is not None, "infra_outage must not be cleared by target pass"
# recovered_rows() also refuses infra signatures even if target_passes is populated under Keep holding
inf_sig = inf_rows[0]["_ci"]["jobs"][0]["sig"]
inf_grp = ci_intel.outage_key("octo/app", inf_sig)
with ci_intel.locked() as led_i2:
    led_i2["sigs"][inf_sig]["target_passes"] = {inf_grp: {"sha": "main-green", "ts": t_now + 4}}
(HOME / "decisions.jsonl").write_text(json.dumps({"key": inf_grp, "answered": int(t_now), "choice": 0}) + "\n")
ci_intel.clear_caches()
assert list(ci_intel.recovered_rows(inf_rows, [inf_grp])) == []

# _cached_ci skips _protected(job) even when a recent passes|... entry exists on main
reset()
prot_rows = [row(f"pr{i}", sha=f"{i}222aaaa3333bb", forge="github",
                 jobs=[{"name": "verify", "stage": "verify", "url": f"https://github.com/octo/app/actions/runs/5{i}/job/75{i}"}])
             for i in range(2)]
ci_intel.phase(prot_rows, run=gh_forge({"750": TEST_FAIL, "751": TEST_FAIL}), now=t_now)
with ci_intel.locked() as led_pr:
    led_pr["targets"]["passes|github|octo/app|main|verify"] = {
        "ts": t_now + 5, "passes": {"verify": {"sha": "main-green", "ts": t_now + 4}},
    }
plain_pr = {k: v for k, v in prot_rows[0].items() if k != "_ci"}
assert "target_pass" not in ci_intel._cached_ci(plain_pr, now=t_now + 6)["jobs"][0]

# stale pre-breakage TARGET_TTL passes|... cache (item["ts"] < last_fail) must NOT clear a new base_broken outage
reset()
with ci_intel.locked() as led_p:
    led_p["targets"]["passes|github|octo/app|main|tests"] = {
        "ts": t_now - 60, "passes": {"macos-swift": {"sha": "pre-break-sha", "ts": t_now - 120}},
    }
nb1 = row("nb1", sha="aaaa9999bbbb11", forge="github",
          jobs=[{"name": "macos-swift", "stage": "tests", "url": "https://github.com/octo/app/actions/runs/41/job/801"}])
nb2 = row("nb2", sha="cccc9999dddd22", forge="github",
          jobs=[{"name": "macos-swift", "stage": "tests", "url": "https://github.com/octo/app/actions/runs/42/job/802"}])
broken_now = gh_forge(
    {"801": TEST_FAIL, "802": TEST_FAIL},
    runs=[{"databaseId": 99, "headSha": "broken-now", "conclusion": "failure"}],
    main_jobs=[{"name": "macos-swift", "conclusion": "failure"}],
)
res_nb = ci_intel.phase([nb1, nb2], run=broken_now, now=t_now)
assert len(res_nb["outages"]) == 1 and ci_intel.gate(nb1, {}, now=t_now)["do"] == "ci_hold", res_nb
# Direct _apply_target_pass / _cached_ci check with stale item["ts"] < last_fail (no phase() refresh)
with ci_intel.locked() as led_st:
    led_st["targets"]["passes|github|octo/app|main|tests"] = {
        "ts": t_now - 60, "passes": {"macos-swift": {"sha": "pre-break-sha", "ts": t_now - 120}},
    }
plain_nb1 = {k: v for k, v in nb1.items() if k != "_ci"}
with mock.patch.object(time, "time", return_value=t_now + 5):
    assert ci_intel.saved_hold(plain_nb1) is not None
# fresh record_failure (both new branch and new job_id on existing hit) clears stale target_passes;
# recovered_rows stays held under Keep holding, and prune() drops expired/malformed target_passes
led_rec = ci_intel.load()
sig_nb = nb1["_ci"]["jobs"][0]["sig"]
grp_nb = res_nb["outages"][0]
led_rec["sigs"][sig_nb]["target_passes"] = {grp_nb: {"sha": "old-recovery", "ts": t_now - 10}}
ci_intel.record_failure(led_rec, "octo/app", nb1["branch"], nb1["mr"]["sha"], ci_intel.classify("macos-swift", TEST_FAIL), now=t_now + 10, job_id="801b")
assert grp_nb not in (led_rec["sigs"][sig_nb].get("target_passes") or {})
led_rec["sigs"][sig_nb]["target_passes"] = {grp_nb: {"sha": "old-recovery", "ts": t_now - 10}}
ci_intel.record_failure(led_rec, "octo/app", "new-branch", "ffff1111222233", ci_intel.classify("macos-swift", TEST_FAIL), now=t_now + 20, job_id="803")
assert grp_nb not in (led_rec["sigs"][sig_nb].get("target_passes") or {})
ci_intel.save(led_rec)
(HOME / "decisions.jsonl").write_text(json.dumps({"key": grp_nb, "answered": int(t_now), "choice": 0}) + "\n")
ci_intel.clear_caches()
assert list(ci_intel.recovered_rows([nb1, nb2], [grp_nb])) == []
led_rec["sigs"][sig_nb]["target_passes"] = {
    "expired": {"sha": "old", "ts": t_now - ci_intel.TTL - 5},
    "bad": "not-a-dict",
    "fresh": {"sha": "ok", "ts": t_now},
}
ci_intel.prune(led_rec, now=t_now)
assert list(led_rec["sigs"][sig_nb]["target_passes"]) == ["fresh"]

# privacy: the diag trail carries no names, paths or log text
ev = (HOME / "diag" / "events.jsonl").read_text() if (HOME / "diag" / "events.jsonl").exists() else ""
assert "octo/app" not in ev and "test_net" not in ev and "alpha" not in ev
assert '"kind":"ci_fetch"' in ev and '"kind":"ci_intel"' in ev
assert all("dropped" not in json.loads(line) for line in ev.splitlines() if '"ci_' in line), ev[-500:]


# Parallel shards share a normalized name, but a different shard proves nothing about this test.
reset()
shard = gh_row("shard", gate=False)
shard["mr"]["failed_jobs"][0]["name"] = "unit 2/4"
other = gh_forge({"31": TEST_FAIL}, runs=MAIN_RED,
                 main_jobs=[{"databaseId": 701, "name": "unit 3/4", "conclusion": "failure"}])
ci_intel.phase([shard], run=other)
assert not ci_intel.wait_for_ci(shard)
assert not ci_intel.wait_for_ci({**shard, "_ci": None})

# A matching job name with unrelated failure evidence is not a base outage.
reset()
different = gh_row("different", gate=False)
unrelated = gh_forge({"31": TEST_FAIL, "701": FLAKY}, runs=MAIN_RED,
                     main_jobs=[{"databaseId": 701, "name": "macos-swift", "conclusion": "failure"}])
ci_intel.phase([different], run=unrelated)
assert not different["_ci"]["jobs"][0].get("outage")
assert ci_intel.gate(different, {}, now=t_now) is None
assert not ci_intel.wait_for_ci({**different, "_ci": None})
ci_intel._log_file("octo/app", "701").unlink()
assert not ci_intel.wait_for_ci({**different, "_ci": None})

# A push run on main proves an inherited test failure even on the first affected PR.
reset()
inherited = gh_row("inherited", gate=False)
broken = gh_forge({"31": TEST_FAIL, "701": TEST_FAIL}, runs=MAIN_RED,
                  main_jobs=[{"databaseId": 701, "name": "macos-swift", "conclusion": "failure"}])
ci_intel.phase([inherited], run=broken, now=t_now)
held = ci_intel.gate(inherited, {}, now=t_now)
assert held and held["do"] == "ci_hold" and held["class"] == "base_broken", held
sibling = gh_row("sibling", sha="a9b8c7d6", gate=False)
sibling["mr"]["failed_jobs"][0]["url"] = "https://github.com/octo/app/actions/runs/12/job/702"
broken = gh_forge({"702": TEST_FAIL, "701": TEST_FAIL}, runs=MAIN_RED,
                  main_jobs=[{"databaseId": 701, "name": "macos-swift", "conclusion": "failure"}])
ci_intel.phase([inherited, sibling], run=broken, now=t_now + 2)
auto_answer = [{"key": held["group"], "answered": t_now, "choice": 1, "answer_via": "auto"}]
pinged_fs: dict = {}
with mock.patch.object(ci_intel, "_load_decisions_cached", return_value=auto_answer), \
        mock.patch.object(orchestrate.fullsend, "is_member", return_value=True), \
        mock.patch.object(greenlight, "pinged", side_effect=lambda: dict(pinged_fs)), \
        mock.patch.object(greenlight, "ping", side_effect=lambda *a, **kw: pinged_fs.setdefault(kw["key"], 1) and {"asked": "r1"}) as ping:
    for _ in range(3):
        for impacted in [inherited, sibling]:
            assert ci_intel.gate(impacted, {}, now=t_now + 2)["do"] == "ci_hold"
            orchestrate._act_ci_hold(impacted, impacted["name"], held, [inherited, sibling])
    ping.assert_called_once()
    assert ping.call_args.kwargs.get("never_auto") is True and ping.call_args.kwargs.get("verbatim") is True
with mock.patch.dict(inherited["_ci"], jobs=[*inherited["_ci"]["jobs"], {"name": "own", "sig": "other", "kind": "test"}]):
    assert ci_intel.gate(inherited, {}, now=t_now + 2) is None
# Seeing the same cached red run after a fix neither refetches its log nor advances the last failure time.
n = len(broken.calls)
ci_intel.phase([inherited, sibling], run=broken, now=t_now + 120)
assert len(broken.calls) == n
passed_at = _dt.datetime.fromtimestamp(t_now + 60, _dt.UTC).isoformat()
fixed = gh_forge({}, runs=[{"databaseId": 89, "headSha": "fixed", "conclusion": "success"}],
                 main_jobs=[{"name": "macos-swift", "conclusion": "success", "completedAt": passed_at}])
ci_intel.phase([inherited, sibling], run=fixed, now=t_now + ci_intel.TARGET_TTL + 5)
for impacted in [inherited, sibling]:
    retry = ci_intel.gate({**impacted, "_fs_generation": "one"}, {}, now=t_now + ci_intel.TARGET_TTL + 5)
    assert retry and retry["do"] == "ci_retry" and retry["recovered_base"] == "fixed", retry
print("test_ci_intel ok")

# GitLab detects matching log evidence and ignores optional failures in both target reads.
reset()
def gl_target(cmd, **kw):
    url = cmd[2]
    if url.endswith("/trace"):
        return TEST_FAIL if "/jobs/101/" in url or "/jobs/201/" in url else FLAKY
    if "scope[]=failed" in url:
        return json.dumps([{"name": "unit", "id": 201}, {"name": "flaky", "id": 202, "allow_failure": True}])
    if "/jobs?" in url:
        return json.dumps([{"name": "unit", "status": "success", "finished_at": passed_at}])
    return json.dumps([{"status": gl_status, "id": 7, "sha": "fixed"}])


gl_status = "failed"
gl_row = row("affected")
ci_intel.phase([gl_row], run=gl_target, now=t_now)
assert ci_intel.gate(gl_row, {}, now=t_now)["do"] == "ci_hold"
ci_intel.phase([gl_row], run=gl_target, now=t_now + 2)
assert all(x["failed"] == {"unit": 201} for x in ci_intel.load()["targets"].values())
gl_status = "success"
ci_intel.phase([gl_row], run=gl_target, now=t_now + ci_intel.TARGET_TTL + 5)
assert ci_intel.gate({**gl_row, "_fs_generation": "handed-off"}, {})["recovered_base"] == "fixed"


# ---- GitHub step timeout infra, in-progress REST log fetch & in-progress retry hold

step_to = ci_intel.classify("macos-swift (swift)", "##[error]The action 'Swift --unittest' has timed out after 9 minutes.")
assert ci_intel.classify("deploy", "ERROR: database migration has timed out after 2 minutes")["kind"] == "unknown"
assert ci_intel.classify("deploy", "The action 'deploy' failed: 'migration' has timed out after 2 minutes")["kind"] == "unknown"
assert step_to["kind"] == "infra" and step_to["infra"] == "runner", step_to
assert ci_intel.classify("macos-swift (swift)", "##[error]The action 'Swift --unittest' has timed out after 360 minutes.")["kind"] == "infra"
assert any(rx.search("##[error]The action 'Swift --unittest' has timed out after <n> minutes.") for _, rx in ci_intel.INFRA_RES)

reset()
ip_job = {"name": "js-playwright (webkit)", "url": "https://github.com/octo/app/actions/runs/55/job/881"}
api_calls: list[list[str]] = []
def fake_ip_run(cmd, **kw):
    api_calls.append(cmd)
    if cmd[:3] == ["gh", "api", "--allow-escape-sequences"]:
        return "\ufeff2026-12-31T09:42:26Z FAIL host metrics\n2026-12-31T09:42:26Z ##[error]tests/test_terminal.cjs [3/3] failed\n"
    raise AssertionError(f"unexpected cmd for in_progress=True: {cmd}")


got_ip = ci_intel.fetch_log("github", "octo/app", ip_job, ci_intel.Budget(4), fake_ip_run, in_progress=True)
assert got_ip and "test_terminal.cjs" in got_ip and len(api_calls) == 1
assert api_calls[0] == ["gh", "api", "--allow-escape-sequences", "repos/octo/app/actions/jobs/881/logs"]

# Fallback from `gh run view --log-failed` on "still in progress", plus older-gh fallback without --allow-escape-sequences
reset()
fb_job = {"name": "js-playwright (webkit)", "url": "https://github.com/octo/app/actions/runs/55/job/882"}
fb_calls: list[list[str]] = []
def fake_fb_run(cmd, **kw):
    fb_calls.append(cmd)
    if cmd[:3] == ["gh", "run", "view"]:
        raise RuntimeError("run 55 is still in progress; logs will be available when it is complete")
    if "--allow-escape-sequences" in cmd:
        raise RuntimeError("unknown flag: --allow-escape-sequences")
    return "2026-12-31T09:42:26Z ##[error]The action 'Swift --unittest' has timed out after 9 minutes.\n"


got_fb = ci_intel.fetch_log("github", "octo/app", fb_job, ci_intel.Budget(4), fake_fb_run, in_progress=False)
assert got_fb and "timed out after 9 minutes" in got_fb
assert [c[:3] for c in fb_calls] == [["gh", "run", "view"], ["gh", "api", "--allow-escape-sequences"], ["gh", "api", "repos/octo/app/actions/jobs/882/logs"]]

# In-progress GitHub workflow: retryable infra/red_on jobs wait cleanly instead of retrying or dispatching; PR test failures still dispatch
reset()
running_infra = gh_row("running-infra", gate=False)
running_infra["mr"]["ci_phase"] = "ci_running"
running_infra["mr"]["failed_jobs"][0]["url"] = "https://github.com/octo/app/actions/runs/55/job/883"
ip_phase_calls: list[list[str]] = []
def fake_phase_ip(cmd, **kw):
    ip_phase_calls.append(cmd)
    if cmd[:2] == ["gh", "api"] and "/actions/jobs/883/logs" in cmd[-1]:
        return "2026-12-31T09:42:26Z ##[error]The action 'Swift --unittest' has timed out after 9 minutes.\n"
    raise AssertionError(f"unexpected cmd: {cmd}")


ci_intel.phase([running_infra], run=fake_phase_ip, now=t_now)
assert any("/actions/jobs/883/logs" in c[-1] for c in ip_phase_calls)
skip_ip = ci_intel.gate(running_infra, {}, now=t_now)
assert skip_ip and skip_ip["do"] == "skip" and "in progress" in skip_ip["why"], skip_ip
spent_key = ci_intel.retry_key(running_infra["mr"]["sha"], running_infra["mr"]["failed_jobs"][0])
assert ci_intel.gate(running_infra, {"ci_retries": {spent_key: 99}}, now=t_now) is None
running_infra["mr"]["ci_phase"] = None
ready_retry = ci_intel.gate(running_infra, {}, now=t_now)
assert ready_retry and ready_retry["do"] == "ci_retry", ready_retry

reset()
running_pr_fail = gh_row("running-pr-fail", gate=False)
running_pr_fail["mr"]["ci_phase"] = "ci_running"
running_pr_fail["mr"]["failed_jobs"][0]["url"] = "https://github.com/octo/app/actions/runs/55/job/884"
ci_intel.phase([running_pr_fail], run=lambda cmd, **kw: TEST_FAIL if "/actions/jobs/884/logs" in cmd[-1] else "[]", now=t_now)
assert ci_intel.gate(running_pr_fail, {}, now=t_now) is None
# Mixed outage entry without `sig` does not crash wait_for_ci's override check
assert ci_intel.wait_for_ci({**running_infra, "_ci": {"jobs": [
    {"name": "unit", "outage": {"class": "infra_outage"}},
    {"name": "build", "sig": "other", "red_on": "main"},
]}})
