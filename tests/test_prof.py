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


if __name__ == "__main__":
    unittest.main()
