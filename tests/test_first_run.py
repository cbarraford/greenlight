"""What a new install says when the machine isn't ready: an old python3, an old gh."""
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest
from conftest import SCRIPTS

import _gl
from gl_core import forge


def test_too_old_names_the_version_and_the_fix():
    assert _gl.too_old((3, 12, 0), "auto.py") is None and _gl.too_old((3, 15, 1), "dash.py") is None
    assert _gl.too_old((3, 9, 6), "diag.py") is None  # doctor reports the version itself
    why = _gl.too_old((3, 9, 6), "greenlight.py") or ""
    assert "3.12 or later" in why and "3.9.6" in why and "brew install python" in why


@pytest.mark.parametrize("script", ["greenlight.py", "dash.py"])
def test_an_old_python_gets_one_line_not_a_traceback(script):
    code = f"import sys; sys.version_info = (3, 9, 6); sys.argv = ['/x/{script}']; sys.path.insert(0, {str(SCRIPTS)!r}); import _gl"
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert p.returncode == 1 and "Traceback" not in p.stderr and "needs Python 3.12" in p.stderr
    assert (json.loads(p.stdout)["error"] in p.stderr) if script == "dash.py" else p.stdout == ""


def test_open_prs_are_listed_by_a_gh_without_closing_issues():
    asked = []

    def gh(*args):
        asked.append(args[-1])
        if "closingIssuesReferences" in args[-1]:
            raise RuntimeError('gh pr: Unknown JSON field: "closingIssuesReferences"')
        return [{"number": 1}]

    assert forge.gh_open_prs("o/r", gl=SimpleNamespace(gh=gh, forge_repo=str)) == [{"number": 1}]
    assert len(asked) == 2 and "headRefOid" in asked[1]

    def down(*args):
        asked.append(args[-1])
        raise RuntimeError("HTTP 502")

    with pytest.raises(RuntimeError, match="502"):
        forge.gh_open_prs("o/r", gl=SimpleNamespace(gh=down, forge_repo=str))
    assert len(asked) == 3
