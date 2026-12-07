"""Tests for scripts/mypy_ratchet.py: the whole-tree mypy error-count ratchet."""
import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import check_diff_quality
import mypy_ratchet

BAD = 'def f() -> int:\n    return "x"\n\n\ndef g() -> str:\n    return 1\n'  # two errors


def run(root, *args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = mypy_ratchet.main(list(args), root=root)
    return rc, out.getvalue(), err.getvalue()


def test_compare_rise_fails_and_fall_passes():
    rows = {"scripts/a.py": ["scripts/a.py:1: error: x  [misc]", "scripts/a.py:2: error: y  [misc]"],
            "scripts/new.py": ["scripts/new.py:3: error: z  [misc]"]}
    errs, fell = mypy_ratchet.compare(rows, {"scripts/a.py": 1, "scripts/b.py": 4})
    assert errs[0].startswith("scripts/a.py: 2 mypy errors (baseline 1); fix the new ones")
    assert "  scripts/a.py:2: error: y  [misc]" in errs
    assert any(e.startswith("scripts/new.py: 1 mypy errors (baseline 0)") for e in errs)
    assert fell == ["scripts/b.py 4→0"]
    assert mypy_ratchet.compare(rows, {"scripts/a.py": 2, "scripts/new.py": 1}) == ([], [])


@pytest.mark.skipif(check_diff_quality._mypy_cmd(ROOT, ["scripts"]) is None, reason="mypy unavailable")
def test_real_mypy_rise_fails_fall_passes_and_update_only_lowers():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "scripts").mkdir()
        (root / "scripts" / "a.py").write_text(BAD)
        base = root / mypy_ratchet.BASELINE

        rc, _, err = run(root)
        assert rc == 1 and "is missing" in err

        base.write_text(json.dumps({"scripts/a.py": 1}))
        rc, _, err = run(root)
        assert rc == 1
        assert "scripts/a.py: 2 mypy errors (baseline 1)" in err
        assert 'Incompatible return value type (got "str", expected "int")' in err

        base.write_text(json.dumps({"scripts/a.py": 3}))
        rc, out, _ = run(root)
        assert rc == 0
        assert "scripts/a.py 3→2" in out and "--update" in out

        (root / "scripts" / "a.py").write_text(BAD + "\n\ndef h() -> int:\n    return None\n")  # three now
        base.write_text(json.dumps({"scripts/a.py": 2, "scripts/gone.py": 5}))
        rc, out, _ = run(root, "--update")
        assert rc == 0 and "1 file(s) still above the baseline" in out
        assert json.loads(base.read_text()) == {"scripts/a.py": 2}  # never raised; a file at 0 drops out
        assert run(root, "--update", "--allow-raise")[0] == 0
        assert json.loads(base.read_text()) == {"scripts/a.py": 3}


def test_mypy_crash_fails_closed(monkeypatch):
    monkeypatch.setattr(mypy_ratchet, "_mypy_cmd", lambda *_: [sys.executable, "-c", "import sys; sys.exit(2)"])
    rc, _, err = run(ROOT)
    assert rc == 1 and "mypy failed (exit 2)" in err
