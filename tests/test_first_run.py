"""What a new install says when the machine isn't ready: an old python3, an old gh."""
import ast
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


@pytest.mark.parametrize("script", ["greenlight.py", "dash.py", "auto.py", "chat.py"])
def test_an_old_python_gets_one_line_not_a_traceback(script):
    for check_path in (SCRIPTS / "_gl" / "__init__.py", SCRIPTS / script):
        ast.parse(check_path.read_text(encoding="utf-8"), filename=str(check_path), feature_version=(3, 9))
    path = SCRIPTS / script
    code = (
        "import runpy, sys; "
        f"sys.version_info = (3, 9, 6); sys.argv = [{str(path)!r}]; "
        f"runpy.run_path({str(path)!r}, run_name='__main__')"
    )
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert p.returncode == 1 and "Traceback" not in p.stderr and "needs Python 3.12" in p.stderr
    assert (json.loads(p.stdout)["error"] in p.stderr) if script == "dash.py" else p.stdout == ""


def test_scan_clock_id_uses_absolute_sysctl_path_when_proc_boot_id_is_absent(monkeypatch):
    import greenlight

    real_read_text = greenlight.Path.read_text

    def fake_read_text(self, *args, **kwargs):
        if str(self) == "/proc/sys/kernel/random/boot_id":
            raise FileNotFoundError(str(self))
        return real_read_text(self, *args, **kwargs)

    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        return SimpleNamespace(stdout="{ sec = 1700000000, usec = 0 }\n")

    monkeypatch.setattr(greenlight, "_SCAN_CLOCK_ID", None)
    monkeypatch.setattr(greenlight.Path, "read_text", fake_read_text)
    monkeypatch.setattr(greenlight.subprocess, "run", fake_run)
    cid = greenlight.scan_clock_id()
    assert seen == [["/usr/sbin/sysctl", "-n", "kern.boottime"]]
    assert cid == "{ sec = 1700000000, usec = 0 }"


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
