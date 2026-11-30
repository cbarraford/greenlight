"""Unit & contract tests for tests/diff_fuzz.cjs (Cross-Engine Differential Fuzzer)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

import pytest

import js_lint

ROOT = Path(__file__).resolve().parent.parent
DIFF_FUZZ_JS = ROOT / "tests" / "diff_fuzz.cjs"

FINDING_KEYS = frozenset({
    "oracle",
    "track",
    "fixture",
    "title",
    "summary",
    "details",
    "where",
    "reproducible",
    "repro_cmd",
})


def _node_bin() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    return node


def _run_node(args: list[str], env_extra: dict[str, str] | None = None, timeout: int = 45) -> subprocess.CompletedProcess[str]:
    node = _node_bin()
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [node, *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _eval_module(expr: str) -> Any:
    script = f"const m = require({json.dumps(str(DIFF_FUZZ_JS))}); const out = ({expr}); process.stdout.write(JSON.stringify(out));"
    p = _run_node(["-e", script])
    assert p.returncode == 0, f"node eval failed: {p.stderr}"
    return json.loads(p.stdout)


def _assert_valid_finding(item: dict[str, Any]) -> None:
    assert set(item.keys()) == FINDING_KEYS
    assert item["oracle"] in {"js_error", "layout_issue"}
    assert item["track"] == "diff_fuzz"
    assert item["fixture"] in {"dashboard", "terminal", "stage"}
    assert isinstance(item["title"], str) and item["title"]
    assert isinstance(item["summary"], str) and item["summary"]
    assert isinstance(item["details"], str) and item["details"]
    assert isinstance(item["where"], str) and item["where"].startswith("app/")
    assert item["reproducible"] is True
    assert isinstance(item["repro_cmd"], str) and "node tests/diff_fuzz.cjs" in item["repro_cmd"]
    assert str(Path.home()) not in item["repro_cmd"]


def _assert_valid_report_schema(data: dict[str, Any], *, expected_seed: int) -> None:
    assert isinstance(data, dict)
    assert data["seed"] == expected_seed
    assert isinstance(data["browsers"], list) and data["browsers"]
    assert isinstance(data["skipped"], bool)
    assert isinstance(data["findings"], list)
    if data["skipped"]:
        assert isinstance(data.get("reason"), str) and data["reason"]
    for f in data["findings"]:
        _assert_valid_finding(f)


def test_diff_fuzz_js_syntax_and_static_lint() -> None:
    p = _run_node(["--check", str(DIFF_FUZZ_JS)])
    assert p.returncode == 0, p.stderr
    findings = js_lint.lint_repo(ROOT, [DIFF_FUZZ_JS])
    errors = [f for f in findings if f.severity == "error"]
    assert errors == [], [f.format() for f in errors]


def test_cli_help_and_parse_args() -> None:
    p = _run_node([str(DIFF_FUZZ_JS), "--help"])
    assert p.returncode == 0
    assert "diff_fuzz.cjs" in p.stdout

    parsed = _eval_module('m.parseArgs(["--seed", "123", "--steps", "8", "--json", "--browsers", "chromium,webkit"])')
    assert parsed["seed"] == 123
    assert parsed["steps"] == 8
    assert parsed["json"] is True
    assert parsed["browsers"] == ["chromium", "webkit"]


def test_deterministic_seeding_and_matrix_coverage() -> None:
    plan_a1 = _eval_module("m.generatePlan(42, 12)")
    plan_a2 = _eval_module("m.generatePlan(42, 12)")
    plan_b = _eval_module("m.generatePlan(99, 12)")

    assert plan_a1 == plan_a2
    assert plan_a1 != plan_b
    # 3 surfaces x 2 viewports x 2 themes = 12 scenarios
    assert len(plan_a1) == 12
    assert {sc["surface"] for sc in plan_a1} == {"dashboard", "terminal", "stage"}
    assert {(sc["viewport"]["width"], sc["viewport"]["height"]) for sc in plan_a1} == {(682, 520), (1300, 900)}
    assert {sc["theme"] for sc in plan_a1} == {"light", "dark"}
    assert all(len(sc["actions"]) == 12 for sc in plan_a1)


def test_graceful_skip_when_playwright_or_browser_missing() -> None:
    # Missing playwright-core -> clean JSON skip, exit 0
    p_pw = _run_node(
        [str(DIFF_FUZZ_JS), "--seed", "42", "--json"],
        env_extra={"DIFF_FUZZ_NO_PLAYWRIGHT": "1"},
    )
    assert p_pw.returncode == 0, p_pw.stderr
    data_pw = json.loads(p_pw.stdout)
    _assert_valid_report_schema(data_pw, expected_seed=42)
    assert data_pw["skipped"] is True
    assert data_pw["reason"] == "playwright_missing"
    assert data_pw["findings"] == []

    # Missing WebKit binary -> clean JSON skip, exit 0
    p_wk = _run_node(
        [str(DIFF_FUZZ_JS), "--seed", "17", "--json"],
        env_extra={"DIFF_FUZZ_WEBKIT_EXE": "/nonexistent/greenlight-webkit-missing"},
    )
    assert p_wk.returncode == 0, p_wk.stderr
    data_wk = json.loads(p_wk.stdout)
    _assert_valid_report_schema(data_wk, expected_seed=17)
    assert data_wk["skipped"] is True
    assert data_wk["reason"] in {"webkit_missing", "playwright_missing"}
    assert data_wk["findings"] == []

    # Missing Chromium binary -> clean JSON skip, exit 0
    p_ch = _run_node(
        [str(DIFF_FUZZ_JS), "--seed", "17", "--browsers", "chromium", "--json"],
        env_extra={"DIFF_FUZZ_CHROMIUM_EXE": "/nonexistent/greenlight-chromium-missing"},
    )
    assert p_ch.returncode == 0, p_ch.stderr
    data_ch = json.loads(p_ch.stdout)
    _assert_valid_report_schema(data_ch, expected_seed=17)
    assert data_ch["skipped"] is True
    assert data_ch["reason"] in {"chromium_missing", "playwright_missing"}
    assert data_ch["findings"] == []


def test_compare_runs_oracles_scrollbar_guard_and_two_of_two_repro() -> None:
    js_case = """(() => {
      const sc = { id: "dashboard:narrow:light", surface: "dashboard", viewport: { name: "narrow", width: 682, height: 520 }, theme: "light" };
      const opts = m.parseArgs(["--seed", "42", "--json"]);
      const baseBox = { present: true, visible: true, chrome: true, left: 10, top: 10, right: 210, bottom: 50, width: 200, height: 40, inViewport: true, offViewport: false };
      const ch = {
        "dashboard:narrow:light": {
          scenario: sc,
          pageerrors: ["shared error"],
          consoleErrors: [],
          steps: [{
            step: 1, op: "view_list",
            probe: {
              vw: 682, vh: 520, sbX: 0, sbY: 0, docOverflow: 0, bodyOverflow: 0,
              landmarks: {
                "#bar": baseBox,
                "#foot": { ...baseBox, top: 480, bottom: 520 },
                "#hcard": { ...baseBox, left: 20, right: 340, width: 320 },
                ".sheet": { ...baseBox, left: 100, right: 500, width: 400 },
              },
              state: { view: "List", sheetOpen: true },
            },
          }],
        },
      };
      const wk = {
        "dashboard:narrow:light": {
          scenario: sc,
          pageerrors: ["shared error", "WebKit TypeError: null is not an object"],
          consoleErrors: ["WebKit fatal console error"],
          steps: [{
            step: 1, op: "view_list",
            probe: {
              vw: 682, vh: 520, sbX: 15, sbY: 0, docOverflow: 0, bodyOverflow: 0,
              landmarks: {
                // 18px width delta tolerated because sbDeltaX=15 => tolX=27px
                "#bar": { ...baseBox, width: 182, right: 192 },
                // 20px vertical delta exceeds tolY=12px => flagged
                "#foot": { ...baseBox, top: 460, bottom: 500 },
                // Off-viewport only in WebKit => flagged
                "#hcard": { ...baseBox, left: 20, right: 710, width: 320, inViewport: false, offViewport: true },
                // 8px delta <= 12px => tolerated
                ".sheet": { ...baseBox, left: 108, right: 508, width: 400 },
              },
              state: { view: "List", sheetOpen: false },
            },
          }],
        },
      };
      const pass1 = m.compareRuns(ch, wk, opts);
      // Pass 2 omits one flaky divergence to verify 2/2 intersection filter
      const pass2 = pass1.filter(d => !d.key.includes("console"));
      const confirmed = m.intersectPassFindings(pass1, pass2);
      return { pass1Keys: pass1.map(d => d.key), confirmed };
    })()"""
    res = _eval_module(js_case)
    pass1_keys = res["pass1Keys"]
    confirmed = res["confirmed"]

    # Shared error, scrollbar-tolerated #bar, and <=12px .sheet must NOT trigger findings
    assert not any("#bar" in k for k in pass1_keys)
    assert not any(".sheet" in k for k in pass1_keys)
    assert not any("shared error" in k for k in pass1_keys)

    # WebKit-only pageerror, console error, #foot >12px delta, #hcard off-viewport, and sheetOpen mismatch all caught in pass1
    assert any("pageerror" in k for k in pass1_keys)
    assert any("console" in k for k in pass1_keys)
    assert any("bbox|#foot" in k for k in pass1_keys)
    assert any("offvp|#hcard" in k for k in pass1_keys)
    assert any("state|sheetOpen" in k for k in pass1_keys)

    # 2/2 intersection drops the 1/2 flaky console error and keeps only confirmed findings
    assert len(confirmed) == len(pass1_keys) - 1
    assert not any("console error" in f["title"] for f in confirmed)
    for item in confirmed:
        _assert_valid_finding(item)


def test_live_chromium_smoke_pass_when_available() -> None:
    p = _run_node(
        [str(DIFF_FUZZ_JS), "--seed", "42", "--steps", "3", "--browsers", "chromium", "--json"],
        timeout=60,
    )
    assert p.returncode == 0, f"stdout={p.stdout}\nstderr={p.stderr}"
    data = json.loads(p.stdout)
    _assert_valid_report_schema(data, expected_seed=42)
    if not data["skipped"]:
        assert data["browsers"] == ["chromium"]
        assert data["findings"] == []
