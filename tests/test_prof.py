"""Tests for scripts/prof.py (pprof-style Python, macOS app, trace, and diff profiler)."""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

_TMP_HOME = tempfile.mkdtemp(prefix="gl-test-prof-")
os.environ["GREENLIGHT_HOME"] = _TMP_HOME

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import diag  # noqa: E402
import prof  # noqa: E402

SAMPLE_FIXTURE = """\
Sampling process 12345 for 2 seconds with 1 millisecond of run time between samples
Analysis of sampling Greenlight (pid 12345) every 1 millisecond
Call graph:
    100 Thread_1001   DispatchQueue_1: com.apple.main-thread  (serial)
    + 100 start  (in dyld) + 2360  [0x190001000]
    +   80 Greenlight.App.render()  (in Greenlight) + 44  [0x100002000]
    +   ! 50 Greenlight.Core.parseJSON()  (in Greenlight) + 12  [0x100003000]
    +   ! 20 Greenlight.Views.layout()  (in Greenlight) + 8  [0x100004000]
    +   20 mach_msg2_trap  (in libsystem_kernel.dylib) + 8  [0x190005000]
Total number in stack (recursive counted multiple, when >=5):
"""

HEAP_FIXTURE = """\
Process 12345: 4 zones
    COUNT      BYTES       AVG   CLASS_NAME                                        TYPE    BINARY
    =====      =====       ===   ==========                                        ====    ======
      420     672000    1600.0   Greenlight.RowState                               Swift   Greenlight
       15      12000     800.0   non-object                                        C       libsystem
"""


class TestProf(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="gl-prof-case-")
        self.old_home = os.environ.get("GREENLIGHT_HOME")
        os.environ["GREENLIGHT_HOME"] = self.td.name
        self.old_app_path = diag.app_path
        diag.app_path = lambda: Path(self.td.name) / "app.jsonl"
        diag._comp = None

    def tearDown(self) -> None:
        diag.app_path = self.old_app_path
        if self.old_home is None:
            os.environ.pop("GREENLIGHT_HOME", None)
        else:
            os.environ["GREENLIGHT_HOME"] = self.old_home
        self.td.cleanup()

    def test_py_subcommand_profiles_script_and_writes_speedscope(self) -> None:
        script = Path(self.td.name) / "work.py"
        script.write_text(
            "def busy(n):\n"
            "    return sum(i * i for i in range(n))\n"
            "if __name__ == '__main__':\n"
            "    data = [busy(400) for _ in range(15)]\n"
            "    assert len(data) == 15\n",
            encoding="utf-8",
        )
        out_file = Path(self.td.name) / "out.prof.json"
        rc = prof.main(["py", "--mem", "--out", str(out_file), "--sort", "cum", str(script)])
        self.assertEqual(rc, 0)
        self.assertTrue(out_file.exists())
        mode = stat.S_IMODE(out_file.stat().st_mode)
        self.assertEqual(mode, 0o600)

        data = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertEqual(data["kind"], "py")
        self.assertEqual(data["exit_code"], 0)
        self.assertGreater(data["total_calls"], 0)
        self.assertGreater(data["mem_peak_b"], 0)
        self.assertTrue(any("busy" in f["func"] for f in data["functions"]))

        ss_path = out_file.with_suffix(".speedscope.json")
        self.assertTrue(ss_path.exists())
        ss = json.loads(ss_path.read_text(encoding="utf-8"))
        self.assertEqual(ss["profiles"][0]["type"], "sampled")

    def test_py_default_cpu_only_and_exit_code_propagation(self) -> None:
        script = Path(self.td.name) / "fail.py"
        script.write_text("import sys\nsys.exit(7)\n", encoding="utf-8")
        out_file = Path(self.td.name) / "fail.prof.json"
        rc = prof.main(["py", "--out", str(out_file), str(script)])
        self.assertEqual(rc, 7)
        data = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertEqual(data["exit_code"], 7)
        self.assertEqual(data["mem_peak_b"], 0)
        self.assertEqual(data["allocs"], [])

    def test_parse_sample_output_and_speedscope(self) -> None:
        parsed = prof.parse_sample_output(SAMPLE_FIXTURE)
        self.assertEqual(parsed["total_samples"], 100)
        by_name = {f["func"]: f for f in parsed["functions"]}
        self.assertEqual(by_name["Greenlight.Core.parseJSON()  (in Greenlight)"]["self_s"], 50.0)
        self.assertEqual(by_name["Greenlight.Views.layout()  (in Greenlight)"]["self_s"], 20.0)
        # render() had 80 total, 50+20 in children -> 10 self samples
        self.assertEqual(by_name["Greenlight.App.render()  (in Greenlight)"]["self_s"], 10.0)
        self.assertEqual(by_name["Greenlight.App.render()  (in Greenlight)"]["cum_s"], 80.0)

        ss = prof._speedscope_from_collapsed("app:Greenlight", parsed["collapsed"])
        self.assertEqual(ss["profiles"][0]["endValue"], 100)
        self.assertGreater(len(ss["shared"]["frames"]), 0)

    def test_parse_heap_output(self) -> None:
        rows = prof.parse_heap_output(HEAP_FIXTURE)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["count"], 420)
        self.assertEqual(rows[0]["bytes"], 672000)
        self.assertIn("Greenlight.RowState", rows[0]["site"])

    def test_trace_exports_perfetto_events_and_hotspots(self) -> None:
        events = [
            {"ts": 1000.5, "comp": "greenlight", "run": "r1", "kind": "cmd", "tool": "git", "secs": 0.4, "ok": True},
            {"ts": 1002.0, "comp": "greenlight", "run": "r1", "kind": "cmd", "tool": "gh", "secs": 1.2, "ok": False, "err": "Timeout"},
            {"ts": 1003.0, "comp": "app", "run": "r2", "kind": "ssh_exit", "verb": "dash.status", "secs": 0.8, "ok": True},
            {"ts": 1003.1, "comp": "greenlight", "run": "r1", "kind": "ping"},  # no secs -> ignored
        ]
        tr_all, summary = prof.build_trace(events)
        self.assertEqual(len(tr_all), 3)
        self.assertEqual(tr_all[0]["ph"], "X")
        self.assertEqual(summary[0]["span"], "cmd.gh")
        self.assertEqual(summary[0]["fail_pct"], 100.0)

        tr_r1, _ = prof.build_trace(events, run_id="r1")
        self.assertEqual(len(tr_r1), 2)

    def test_trace_cli_and_list(self) -> None:
        ev_file = diag.path()
        ev_file.parent.mkdir(parents=True, exist_ok=True)
        ev_file.write_text(
            json.dumps({"ts": 9999999999.0, "comp": "dash", "run": "abc12345", "kind": "cmd", "tool": "git", "secs": 0.25, "ok": True}) + "\n",
            encoding="utf-8",
        )
        out_trace = prof.profiles_dir() / "sample.trace.json"
        rc = prof.main(["trace", "--since", "1h", "--out", str(out_trace)])
        self.assertEqual(rc, 0)
        tr = json.loads(out_trace.read_text(encoding="utf-8"))
        self.assertEqual(len(tr["traceEvents"]), 1)
        self.assertEqual(prof.main(["list"]), 0)

    def test_diff_profiles(self) -> None:
        before = {
            "kind": "py",
            "wall_s": 2.0,
            "cpu_s": 1.5,
            "mem_peak_b": 1000,
            "functions": [
                {"func": "a.py:1:hot", "file": "a.py", "name": "hot", "self_s": 1.0, "cum_s": 1.2},
                {"func": "a.py:2:steady", "file": "a.py", "name": "steady", "self_s": 0.5, "cum_s": 0.5},
            ],
            "allocs": [{"site": "a.py:10", "bytes": 5000}],
        }
        after = {
            "kind": "py",
            "wall_s": 1.2,
            "cpu_s": 0.8,
            "mem_peak_b": 600,
            "functions": [
                # Shifted line number (1 -> 15) should still match `a.py:hot`
                {"func": "a.py:15:hot", "file": "a.py", "name": "hot", "self_s": 0.3, "cum_s": 0.4},
                {"func": "a.py:16:steady", "file": "a.py", "name": "steady", "self_s": 0.5, "cum_s": 0.5},
            ],
            "allocs": [{"site": "a.py:10", "bytes": 1000}],
        }
        d_self = prof.diff_profiles(before, after, by="self")
        self.assertAlmostEqual(d_self["wall_delta"], -0.8)
        self.assertEqual(d_self["rows"][0]["key"], "a.py:hot")
        self.assertAlmostEqual(d_self["rows"][0]["delta"], -0.7)

        d_alloc = prof.diff_profiles(before, after, by="alloc")
        self.assertEqual(d_alloc["rows"][0]["delta"], -4000.0)

        p1 = Path(self.td.name) / "b.prof.json"
        p2 = Path(self.td.name) / "a.prof.json"
        p1.write_text(json.dumps(before), encoding="utf-8")
        p2.write_text(json.dumps(after), encoding="utf-8")
        self.assertEqual(prof.main(["diff", str(p1), str(p2), "--by", "cum"]), 0)

    def test_parse_sample_output_accumulates_across_threads(self) -> None:
        multi = """\
Call graph:
    60 Thread_1001   DispatchQueue_1
    + 60 start  (in dyld) + 10  [0x1000]
    +   60 worker  (in Greenlight) + 20  [0x2000]
    +   ! 40 leaf  (in Greenlight) + 4  [0x3000]
    40 Thread_1002   DispatchQueue_2
    + 40 start  (in dyld) + 10  [0x1000]
    +   40 worker  (in Greenlight) + 20  [0x2000]
    +   ! 30 leaf  (in Greenlight) + 8  [0x3004]
Total number in stack:
"""
        parsed = prof.parse_sample_output(multi)
        self.assertEqual(parsed["total_samples"], 100)
        by_name = {f["func"]: f for f in parsed["functions"]}
        self.assertEqual(by_name["leaf  (in Greenlight)"]["self_s"], 70.0)
        self.assertEqual(by_name["worker  (in Greenlight)"]["self_s"], 30.0)
        self.assertEqual(by_name["worker  (in Greenlight)"]["cum_s"], 100.0)

    def test_top_functions_preserves_high_cum_callers(self) -> None:
        rows = [
            {"func": f"f{i}", "self_s": 0.01 * (i + 1), "cum_s": 0.01 * (i + 1)}
            for i in range(250)
        ]
        rows.append({"func": "orchestrator", "self_s": 0.0, "cum_s": 50.0})
        kept = prof._top_functions(rows, limit=200)
        self.assertTrue(any(r["func"] == "orchestrator" for r in kept))

    def test_write_private_json_tightens_existing_permissions(self) -> None:
        p = Path(self.td.name) / "loose.prof.json"
        p.write_text("{}", encoding="utf-8")
        os.chmod(p, 0o644)
        prof._write_private_json(p, {"ok": True})
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.assertEqual(json.loads(p.read_text(encoding="utf-8")), {"ok": True})

    def test_py_json_isolates_child_stdout_and_preserves_profile_on_error(self) -> None:
        import subprocess

        noisy = Path(self.td.name) / "noisy.py"
        noisy.write_text("print('noisy stdout line')\n", encoding="utf-8")
        out_noisy = Path(self.td.name) / "noisy.prof.json"
        env = {**os.environ, "GREENLIGHT_HOME": self.td.name}
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts/prof.py"), "py", "--json", "--out", str(out_noisy), str(noisy)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        parsed = json.loads(proc.stdout)
        self.assertEqual(parsed["kind"], "py")
        self.assertIn("noisy stdout line", proc.stderr)

        msg_exit = Path(self.td.name) / "msg_exit.py"
        msg_exit.write_text("import sys\nsys.exit('custom boom')\n", encoding="utf-8")
        out_msg = Path(self.td.name) / "msg.prof.json"
        proc2 = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts/prof.py"), "py", "--out", str(out_msg), str(msg_exit)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc2.returncode, 1)
        self.assertIn("custom boom", proc2.stderr)
        self.assertTrue(out_msg.exists())

        boom = Path(self.td.name) / "boom.py"
        boom.write_text("raise RuntimeError('kaboom')\n", encoding="utf-8")
        out_boom = Path(self.td.name) / "boom.prof.json"
        proc3 = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts/prof.py"), "py", "--out", str(out_boom), str(boom)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc3.returncode, 1)
        self.assertTrue(out_boom.exists())
        self.assertEqual(json.loads(out_boom.read_text(encoding="utf-8"))["exit_code"], 1)

        bool_exit = Path(self.td.name) / "bool_exit.py"
        bool_exit.write_text("import sys\nsys.exit(True)\n", encoding="utf-8")
        out_bool = Path(self.td.name) / "bool.prof.json"
        rc_bool = prof.main(["py", "--out", str(out_bool), str(bool_exit)])
        self.assertEqual(rc_bool, 1)
        bool_payload = json.loads(out_bool.read_text(encoding="utf-8"))
        self.assertIs(type(bool_payload["exit_code"]), int)
        self.assertEqual(bool_payload["exit_code"], 1)

    def test_build_trace_rejects_bool_ts_and_nonfinite_and_list_handles_corrupt(self) -> None:
        events = [
            {"ts": True, "secs": 0.5, "kind": "cmd"},
            {"ts": 1000.0, "secs": float("nan"), "kind": "cmd"},
            {"ts": float("inf"), "secs": 0.5, "kind": "cmd"},
            {"ts": 1000.0, "secs": 0.25, "kind": "cmd", "tool": "git"},
        ]
        tr, _ = prof.build_trace(events)
        self.assertEqual(len(tr), 1)

        pdir = prof.profiles_dir()
        (pdir / "broken.json").symlink_to(pdir / "does-not-exist.json")
        (pdir / "bad.prof.json").write_text("[1, 2, 3]\n", encoding="utf-8")
        self.assertEqual(prof.main(["list", "--json"]), 0)

    def test_clean_sample_symbol_strips_grouped_offsets_and_addresses(self) -> None:
        self.assertEqual(
            prof._clean_sample_symbol("__psynch_cvwait  (in libsystem_kernel.dylib) + 8,16  [0x19cbcf50c,0x19cbcf514]"),
            "__psynch_cvwait  (in libsystem_kernel.dylib)",
        )
        self.assertEqual(
            prof._clean_sample_symbol("foo  (in App) + 8,16,...  [0x19cbcf50c,0x19cbcf514,...]"),
            "foo  (in App)",
        )
        run_a = """\
Call graph:
    100 Thread_1
    + 100 start  (in dyld) + 10  [0x1000]
    +   60 __psynch_cvwait  (in libsystem_kernel.dylib) + 8  [0x19cbcf50c]
    +   40 __psynch_cvwait  (in libsystem_kernel.dylib) + 8,16  [0x19cbcf50c,0x19cbcf514]
Total number in stack:
"""
        run_b = """\
Call graph:
    100 Thread_1
    + 100 start  (in dyld) + 10  [0x1000]
    +   100 __psynch_cvwait  (in libsystem_kernel.dylib) + 8,16,...  [0x19cbcf50c,0x19cbcf514,...]
Total number in stack:
"""
        pa = prof.parse_sample_output(run_a)
        pb = prof.parse_sample_output(run_b)
        diff = prof.diff_profiles(
            {"kind": "app", "wall_s": 1.0, "cpu_s": 100.0, "functions": pa["functions"]},
            {"kind": "app", "wall_s": 1.0, "cpu_s": 100.0, "functions": pb["functions"]},
        )
        self.assertEqual(diff["rows"], [])

    def test_py_speedscope_has_multi_frame_call_stacks(self) -> None:
        script = Path(self.td.name) / "stacks.py"
        script.write_text(
            "def leaf(n):\n"
            "    total = 0\n"
            "    for i in range(n):\n"
            "        total += i * i\n"
            "    return total\n"
            "def middle(n):\n"
            "    return leaf(n)\n"
            "def outer(n):\n"
            "    return middle(n)\n"
            "if __name__ == '__main__':\n"
            "    assert outer(50000) > 0\n",
            encoding="utf-8",
        )
        out_file = Path(self.td.name) / "stacks.prof.json"
        rc = prof.main(["py", "--out", str(out_file), str(script)])
        self.assertEqual(rc, 0)
        ss = json.loads(out_file.with_suffix(".speedscope.json").read_text(encoding="utf-8"))
        frames = ss["shared"]["frames"]
        samples = ss["profiles"][0]["samples"]
        self.assertTrue(any(len(s) >= 3 for s in samples), f"expected multi-frame stacks, got {samples}")
        stack_names = [[frames[i]["name"] for i in s] for s in samples]
        self.assertTrue(
            any(
                "outer" in names and "middle" in names and "leaf" in names
                and names.index("outer") < names.index("middle") < names.index("leaf")
                for names in stack_names
            ),
            f"expected outer -> middle -> leaf stack, got {stack_names}",
        )

    def test_diff_errors_and_help_and_app_pid_name(self) -> None:
        import subprocess
        from unittest import mock

        env = {**os.environ, "GREENLIGHT_HOME": self.td.name}
        # 1. --help must not expose _exec or ==SUPPRESS==
        help_proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts/prof.py"), "--help"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(help_proc.returncode, 0)
        self.assertNotIn("_exec", help_proc.stdout)
        self.assertNotIn("==SUPPRESS==", help_proc.stdout)

        # 2. diff on missing, non-JSON, binary, or malformed schema prints one-line error, no traceback
        missing = Path(self.td.name) / "nope.prof.json"
        bad_json = Path(self.td.name) / "bad.prof.json"
        bad_json.write_text("not json{{{", encoding="utf-8")
        bin_file = Path(self.td.name) / "bin.pstats"
        bin_file.write_bytes(b"\x80\x81\xff\xfe\x00not-utf8")
        valid_prof = Path(self.td.name) / "valid.prof.json"
        valid_prof.write_text(json.dumps({"functions": [], "allocs": []}), encoding="utf-8")
        non_list_funcs = Path(self.td.name) / "non-list-funcs.prof.json"
        non_list_funcs.write_text(json.dumps({"functions": "not-a-list"}), encoding="utf-8")
        non_obj_funcs = Path(self.td.name) / "non-obj-funcs.prof.json"
        non_obj_funcs.write_text(json.dumps({"functions": ["bad"]}), encoding="utf-8")
        non_list_allocs = Path(self.td.name) / "non-list-allocs.prof.json"
        non_list_allocs.write_text(json.dumps({"allocs": {"bad": 1}}), encoding="utf-8")
        bad_wall = Path(self.td.name) / "bad-wall.prof.json"
        bad_wall.write_text(json.dumps({"wall_s": "fast", "functions": []}), encoding="utf-8")
        huge_wall = Path(self.td.name) / "huge-wall.prof.json"
        huge_wall.write_text('{"wall_s": ' + ("9" * 400) + ', "functions": []}', encoding="utf-8")
        bad_self = Path(self.td.name) / "bad-self.prof.json"
        bad_self.write_text(json.dumps({"functions": [{"func": "f", "self_s": "fast"}]}), encoding="utf-8")
        bad_bytes = Path(self.td.name) / "bad-bytes.prof.json"
        bad_bytes.write_text(json.dumps({"allocs": [{"site": "x", "bytes": None}]}), encoding="utf-8")
        for pair in (
            [str(missing), str(bad_json)],
            [str(bad_json), str(bad_json)],
            [str(bin_file), str(bad_json)],
            [str(non_list_funcs), str(valid_prof)],
            [str(valid_prof), str(non_obj_funcs)],
            [str(non_list_allocs), str(valid_prof), "--by", "alloc"],
            [str(bad_wall), str(valid_prof)],
            [str(huge_wall), str(valid_prof)],
            [str(bad_self), str(valid_prof)],
            [str(bad_bytes), str(valid_prof), "--by", "alloc"],
        ):
            dp = subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts/prof.py"), "diff", *pair],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(dp.returncode, 1, pair)
            self.assertNotIn("Traceback", dp.stderr, pair)
            self.assertIn("prof.py diff:", dp.stderr, pair)

        # 3. _pid_process_name resolves real PID via ps, and app --pid labels actual process
        self.assertTrue(prof._pid_process_name(os.getpid()))
        self.assertEqual(prof._pid_process_name(999999999), "")
        out_app = Path(self.td.name) / "pid-app.prof.json"
        fake_sample = subprocess.CompletedProcess(["sample"], 0, SAMPLE_FIXTURE, "")
        with (
            mock.patch.object(prof.sys, "platform", "darwin"),
            mock.patch.object(prof, "_pid_process_name", return_value="python3"),
            mock.patch.object(prof.subprocess, "run", return_value=fake_sample),
        ):
            rc = prof.main(["app", "--pid", "4242", "--secs", "1", "--out", str(out_app)])
        self.assertEqual(rc, 0)
        app_data = json.loads(out_app.read_text(encoding="utf-8"))
        self.assertEqual(app_data["target"], "python3 (pid=4242)")
        app_ss = json.loads(out_app.with_suffix(".speedscope.json").read_text(encoding="utf-8"))
        self.assertEqual(app_ss["profiles"][0]["name"], "app:python3")

    def test_speedscope_cprofile_weighting_cap_and_ours_filter(self) -> None:
        from unittest import mock

        our_file = str(REPO_ROOT / "scripts" / "demo.py")
        ext_file = "/usr/lib/python/ext.py"
        leaf = (ext_file, 1, "leaf")
        caller_a = (our_file, 10, "caller_a")
        caller_b = (our_file, 20, "caller_b")
        caller_zero = (our_file, 30, "caller_zero")
        # caller_a has high cum_s (9.0) but low self_s (0.1) in leaf; caller_b has self_s 0.9;
        # caller_zero has 0.0s and 1 call (must NOT steal weight from timed callers).
        fake_stats = {
            leaf: (3, 3, 1.0, 10.0, {
                caller_a: (1, 1, 0.1, 9.0),
                caller_b: (1, 1, 0.9, 1.0),
                caller_zero: (1, 1, 0.0, 0.0),
            }),
            caller_a: (1, 1, 0.0, 9.0, {}),
            caller_b: (1, 1, 0.0, 1.0, {}),
            caller_zero: (1, 1, 0.0, 0.0, {}),
        }

        class _FakeStats:
            def __init__(self, _prof: object) -> None:
                self.stats = fake_stats

        with mock.patch.object(prof.pstats, "Stats", _FakeStats):
            ss = prof._speedscope_from_cprofile("py:demo", mock.MagicMock())
            ss_ours = prof._speedscope_from_cprofile("py:demo", mock.MagicMock(), ours_only=True)

        frames = ss["shared"]["frames"]
        by_stack = {
            tuple(frames[i]["name"] for i in s): w
            for s, w in zip(ss["profiles"][0]["samples"], ss["profiles"][0]["weights"], strict=True)
        }
        self.assertAlmostEqual(by_stack[("caller_b", "leaf")], 0.9, places=4)
        self.assertAlmostEqual(by_stack[("caller_a", "leaf")], 0.1, places=4)
        self.assertNotIn(("caller_zero", "leaf"), by_stack)

        # --ours keeps our callers and drops ext_file frames while preserving weight
        ours_frames = ss_ours["shared"]["frames"]
        ours_by_stack = {
            tuple(ours_frames[i]["name"] for i in s): w
            for s, w in zip(ss_ours["profiles"][0]["samples"], ss_ours["profiles"][0]["weights"], strict=True)
        }
        self.assertAlmostEqual(ours_by_stack[("caller_b",)], 0.9, places=4)
        self.assertAlmostEqual(ours_by_stack[("caller_a",)], 0.1, places=4)

        # >8 callers emit remainder at leaf without inflating top 8, and max_samples preserves total CPU
        many_callers = {(our_file, i, f"c{i}"): (1, 1, 0.1, 0.1) for i in range(12)}
        many_stats: dict[tuple[str, int, str], object] = {
            leaf: (12, 12, 1.2, 1.2, many_callers),
            **{k: (1, 1, 0.0, 0.1, {}) for k in many_callers},
        }

        class _ManyStats:
            def __init__(self, _prof: object) -> None:
                self.stats = many_stats

        with mock.patch.object(prof.pstats, "Stats", _ManyStats):
            ss_many = prof._speedscope_from_cprofile("py:many", mock.MagicMock(), max_samples=3)
            ss_default = prof._speedscope_from_cprofile("py:many", mock.MagicMock())
        self.assertAlmostEqual(ss_many["profiles"][0]["endValue"], 1.2, places=4)
        self.assertLessEqual(len(ss_many["profiles"][0]["samples"]), 4)
        df_frames = ss_default["shared"]["frames"]
        df_stacks = {
            tuple(df_frames[i]["name"] for i in s): w
            for s, w in zip(ss_default["profiles"][0]["samples"], ss_default["profiles"][0]["weights"], strict=True)
        }
        self.assertAlmostEqual(df_stacks[("leaf",)], 0.4, places=4)
        for stack_names, w in df_stacks.items():
            if len(stack_names) == 2:
                self.assertAlmostEqual(w, 0.1, places=4)

    def test_clean_sample_symbol_strips_load_address(self) -> None:
        self.assertEqual(
            prof._clean_sample_symbol(
                "???  (in Greenlight)  load address 0x104a00000 + 0x1234  [0x104a01234]"
            ),
            "???  (in Greenlight)",
        )
        self.assertEqual(
            prof._clean_sample_symbol(
                "???  (in libfoo.dylib)  load address 0x19cb00000 + 0x10,0x20  [0x19cb00010,0x19cb00020]"
            ),
            "???  (in libfoo.dylib)",
        )
        self.assertEqual(
            prof._clean_sample_symbol(
                "???  (in Greenlight)  load address 0x104a00000  [0x104a00000]"
            ),
            "???  (in Greenlight)",
        )
        sample_txt = """\
Call graph:
    20 Thread_1001   DispatchQueue_1
    + 20 ???  (in Greenlight)  load address 0x104a00000 + 0x1234  [0x104a01234]
    +   10 ???  (in Greenlight)  load address 0x104a00000 + 0x5678  [0x104a05678]
Total number in stack:
"""
        parsed = prof.parse_sample_output(sample_txt)
        names = [f["func"] for f in parsed["functions"]]
        self.assertEqual(names, ["???  (in Greenlight)"])

    def test_py_reports_process_cpu_time_separately_from_wall_sleep(self) -> None:
        script = Path(self.td.name) / "sleeper.py"
        script.write_text("import time\ntime.sleep(0.25)\n", encoding="utf-8")
        out_file = Path(self.td.name) / "sleep.prof.json"
        rc = prof.main(["py", "--out", str(out_file), str(script)])
        self.assertEqual(rc, 0)
        data = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertGreaterEqual(data["wall_s"], 0.2)
        self.assertGreaterEqual(data["profiled_s"], 0.2)
        self.assertLess(data["cpu_s"], 0.15)

    def test_trace_excludes_dwell_events_by_default_and_includes_with_flag(self) -> None:
        events = [
            {"ts": 1000.0, "comp": "ws_state", "run": "r1", "kind": "step_move", "secs": 50000.0},
            {"ts": 1001.0, "comp": "ws_state", "run": "r1", "kind": "flow", "secs": 12000.0},
            {"ts": 1001.5, "comp": "app", "run": "r1", "kind": "round", "secs": 2400.0},
            {"ts": 1001.8, "comp": "app", "run": "r1", "kind": "checkin", "secs": 1800.0},
            {"ts": 1002.0, "comp": "microtick", "run": "r1", "kind": "microtick", "op": "enqueue", "secs": 3600.0},
            {"ts": 1002.2, "comp": "app", "run": "r1", "kind": "ssh_exit", "verb": "shell", "secs": 42000.0, "ok": True},
            {"ts": 1002.4, "comp": "app", "run": "r1", "kind": "ssh_exit", "verb": "dash.stream", "secs": 38000.0, "ok": True},
            {"ts": 1002.6, "comp": "app", "run": "r1", "kind": "ssh_exit", "verb": "dash.suggest", "secs": 0.9, "ok": True},
            {"ts": 1003.0, "comp": "microtick", "run": "r1", "kind": "microtick", "op": "run", "secs": 4.2, "ok": True},
            {"ts": 1004.0, "comp": "greenlight", "run": "r1", "kind": "cmd", "tool": "git", "secs": 1.5, "ok": True},
        ]
        tr_default, sum_default = prof.build_trace(events)
        self.assertEqual(len(tr_default), 3)
        self.assertEqual(
            [r["span"] for r in sum_default],
            ["microtick", "cmd.git", "ssh_exit.dash.suggest"],
        )

        tr_all, sum_all = prof.build_trace(events, include_dwell=True)
        self.assertEqual(len(tr_all), 10)
        self.assertEqual(sum_all[0]["span"], "step_move")

        ev_file = diag.path()
        ev_file.parent.mkdir(parents=True, exist_ok=True)
        ev_file.write_text(
            "\n".join(json.dumps({**e, "ts": 9999999999.0 + i}) for i, e in enumerate(events)) + "\n",
            encoding="utf-8",
        )
        out_default = prof.profiles_dir() / "no-dwell.trace.json"
        out_dwell = prof.profiles_dir() / "with-dwell.trace.json"
        self.assertEqual(prof.main(["trace", "--since", "1h", "--out", str(out_default)]), 0)
        self.assertEqual(
            prof.main(["trace", "--since", "1h", "--include-dwell", "--out", str(out_dwell)]), 0
        )
        self.assertEqual(len(json.loads(out_default.read_text(encoding="utf-8"))["traceEvents"]), 3)
        self.assertEqual(len(json.loads(out_dwell.read_text(encoding="utf-8"))["traceEvents"]), 10)

    def test_py_ours_and_diff_keys_are_cwd_independent_for_pseudo_filenames(self) -> None:
        import subprocess

        for pseudo in ("~", "<frozen runpy>", "<string>", "", "nonexistent_pseudo.py"):
            self.assertEqual(prof._repo_rel(pseudo), (pseudo, False))

        env = {**os.environ, "GREENLIGHT_HOME": self.td.name}
        diag_script = str(REPO_ROOT / "scripts" / "diag.py")
        prof_script = str(REPO_ROOT / "scripts" / "prof.py")

        for label, cwd in (
            ("root", REPO_ROOT),
            ("scripts", REPO_ROOT / "scripts"),
            ("outside", Path(self.td.name)),
        ):
            out_ours = Path(self.td.name) / f"ours-{label}.prof.json"
            proc = subprocess.run(
                [sys.executable, prof_script, "py", "--ours", "--mem", "--out", str(out_ours), diag_script, "--", "summary", "--since", "1h"],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(out_ours.read_text(encoding="utf-8"))
            self.assertTrue(data["functions"], f"expected repo functions from {label}")
            for row in data["functions"]:
                self.assertTrue(row["ours"], row)
                self.assertNotEqual(row["file"], "~", row)
                self.assertFalse(row["file"].endswith("/~"), row)
                self.assertFalse(row["file"].startswith("<"), row)
                self.assertTrue((REPO_ROOT / row["file"]).exists(), row)
            self.assertTrue(data["allocs"], f"expected repo allocs from {label}")
            for alloc in data["allocs"]:
                self.assertTrue(alloc["ours"], alloc)
                self.assertFalse(alloc["file"].startswith("<"), alloc)
                self.assertTrue((REPO_ROOT / alloc["file"]).exists(), alloc)
            ss = json.loads(out_ours.with_suffix(".speedscope.json").read_text(encoding="utf-8"))
            for frame in ss["shared"]["frames"]:
                self.assertNotEqual(frame["file"], "~", frame)
                self.assertFalse(frame["file"].startswith("<"), frame)

        out_root = Path(self.td.name) / "full-root.prof.json"
        out_scripts = Path(self.td.name) / "full-scripts.prof.json"
        for out_path, cwd in ((out_root, REPO_ROOT), (out_scripts, REPO_ROOT / "scripts")):
            proc = subprocess.run(
                [sys.executable, prof_script, "py", "--out", str(out_path), diag_script, "--", "summary", "--since", "1h"],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            full_data = json.loads(out_path.read_text(encoding="utf-8"))
            builtin_files = {r["file"] for r in full_data["functions"] if r["name"].startswith("<")}
            self.assertIn("~", builtin_files)
            self.assertNotIn("scripts/~", builtin_files)

        diff_proc = subprocess.run(
            [sys.executable, prof_script, "diff", "--json", str(out_root), str(out_scripts)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(diff_proc.returncode, 0, diff_proc.stderr)
        diff_data = json.loads(diff_proc.stdout)
        self.assertTrue(diff_data["rows"])
        for row in diff_data["rows"]:
            self.assertFalse(row["key"].startswith("scripts/~:"), row)
            self.assertFalse(row["key"].startswith("scripts/<"), row)


if __name__ == "__main__":
    unittest.main()
