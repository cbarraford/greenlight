"""Tests for scripts/contracts.py and generated telemetry contracts."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import autonomy
import contracts
import diag
from _gl import telemetry_gen
from conftest import ROOT


def test_contracts_check_passes():
    assert contracts.run_check(ROOT) == []
    assert contracts.main(["check", "--root", str(ROOT)]) == 0


def test_generate_idempotent_and_detects_staleness():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        for rel in (contracts.SPEC, contracts.DIAG_PY, contracts.PY_GEN, contracts.SWIFT_GEN):
            dst = tmp / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / rel, dst)

        # Already up to date -> generate changes nothing
        assert contracts.generate(tmp) == []
        assert contracts.run_check(tmp) == []

        # Drift a generated file -> check catches it, generate restores it
        (tmp / contracts.SWIFT_GEN).write_text("// stale\n", encoding="utf-8")
        errs = contracts.run_check(tmp)
        assert any(contracts.SWIFT_GEN in e for e in errs)
        assert contracts.generate(tmp) == [contracts.SWIFT_GEN]
        assert contracts.run_check(tmp) == []
        assert contracts.generate(tmp) == []


def test_validate_catches_bad_spec():
    spec = contracts.load(ROOT)
    bad = json.loads(json.dumps(spec))
    bad["delivery_default"] = "nonexistent"
    bad["token_re"] = "[unclosed"
    bad["tree_ops"]["pageTreeOps"].append("not-in-sidebar")
    errs = contracts.validate(bad)
    assert any("delivery_default" in e for e in errs)
    assert any("token_re" in e for e in errs)
    assert any("pageTreeOps" in e for e in errs)


def test_python_parity_between_diag_autonomy_and_telemetry_gen():
    assert set(diag.KEYS) == set(telemetry_gen.DIAG_KEYS)
    assert diag.TOKEN.pattern == telemetry_gen.TOKEN_RE
    assert diag.LONG.pattern == telemetry_gen.LONG_RE
    assert diag.HASH.pattern == telemetry_gen.HASH_RE
    assert diag.STEPS == telemetry_gen.STEPS
    assert diag.FLOW_STATES == telemetry_gen.FLOW_STATES
    assert diag.CLASSES == telemetry_gen.ERROR_CLASSES
    assert diag.KNOWN_KINDS == telemetry_gen.KNOWN_PING_KINDS

    assert autonomy.DELIVERY_MODES == telemetry_gen.DELIVERY_MODES
    assert autonomy.DELIVERY_DEFAULT == telemetry_gen.DELIVERY_DEFAULT
    assert autonomy.DELIVERY_DEFAULTS == telemetry_gen.DELIVERY_DEFAULTS
    assert autonomy.KIND_LABELS == telemetry_gen.KIND_LABELS


def test_diag_standalone_import():
    """scripts/diag.py must import cleanly when copied alone into an empty directory (update.py smoke test)."""
    with tempfile.TemporaryDirectory() as td:
        alone = Path(td) / "diag.py"
        shutil.copy2(ROOT / "scripts" / "diag.py", alone)
        env = {**os.environ, "GREENLIGHT_HOME": td}
        res = subprocess.run(
            [sys.executable, "-I", "-c",
             f"import sys; sys.path.insert(0, {td!r}); import diag; "
             "assert 'kind' in diag.KEYS; assert 'mr_open' in diag.STEPS; assert 'morning-brief' in diag.KNOWN_KINDS; "
             "assert diag.classify('HTTP 429 rate limit') == 'rate_limit'"],
            env=env, capture_output=True, text=True, timeout=10,
        )
        assert res.returncode == 0, res.stderr
