"""Tests for scripts/mypy_ratchet.py: whole-tree strict zero-error mypy check."""
import contextlib
import io
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import check_diff_quality
import mypy_ratchet

BAD = 'def f() -> int:\n    return "x"\n\n\ndef g() -> str:\n    return 1\n'  # two errors
GOOD = "def f() -> int:\n    return 1\n"


def run(root, *args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = mypy_ratchet.main(list(args), root=root)
    return rc, out.getvalue(), err.getvalue()


def test_parse_groups_errors_by_file():
    out = (
        "scripts/a.py:1:5: error: x  [misc]\n"
        "scripts/a.py:2: error: y  [misc]\n"
        "scripts/b.py:3: error: z  [misc]\n"
        "Found 3 errors in 2 files\n"
    )
    rows = mypy_ratchet.parse(out)
    assert list(rows) == ["scripts/a.py", "scripts/b.py"]
    assert len(rows["scripts/a.py"]) == 2
    assert len(rows["scripts/b.py"]) == 1


@pytest.mark.skipif(check_diff_quality._mypy_cmd(ROOT, ["scripts"]) is None, reason="mypy unavailable")
def test_real_mypy_zero_error_mode():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "scripts").mkdir()
        (root / "app").mkdir()
        (root / "app" / "kokoro.py").write_text(GOOD)
        (root / "scripts" / "a.py").write_text(BAD)

        rc, _, err = run(root)
        assert rc == 1
        assert "scripts/a.py: 2 mypy error(s):" in err
        assert 'Incompatible return value type (got "str", expected "int")' in err

        (root / "scripts" / "a.py").write_text(GOOD)
        rc, out, err = run(root)
        assert rc == 0 and err == ""
        assert "0 errors in scripts/" in out

        (root / "app" / "kokoro.py").write_text(BAD)
        rc, _, err = run(root)
        assert rc == 1 and "app/kokoro.py: 2 mypy error(s):" in err

        (root / "app" / "kokoro.py").unlink()  # a renamed target fails instead of going unchecked
        rc, _, err = run(root)
        assert rc == 1 and "mypy failed (exit 2)" in err


def test_mypy_crash_fails_closed(monkeypatch):
    monkeypatch.setattr(mypy_ratchet, "_mypy_cmd", lambda *_: [sys.executable, "-c", "import sys; sys.exit(2)"])
    rc, _, err = run(ROOT)
    assert rc == 1 and "mypy failed (exit 2)" in err
