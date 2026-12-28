"""A file, commit or command output that isn't UTF-8 (old Latin-1 source, say) is shown with a replacement mark, never an error."""
from __future__ import annotations

import io
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import ade_common  # noqa: E402
import auto  # noqa: E402
import cleanup  # noqa: E402
from dash_rpc import page_design, trees  # noqa: E402

LATIN1 = "printf 'caf\\351\\n'"


def test_a_workspace_with_a_latin1_file_shows_its_diff_and_commits(gl_home, git_repo):
    repo = git_repo()
    git = lambda *a, **kw: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, **kw)  # noqa: E731
    (repo / "a.txt").write_bytes(b"caf\xe9\n")
    git("config", "i18n.logOutputEncoding", "ISO-8859-1")  # its log is Latin-1 too
    git("add", ".")
    git("commit", "-q", "-F", "-", input=b"Un caf\xe9\n")
    (repo / "a.txt").write_bytes(b"th\xe9\n")

    diff = trees.tree_diff(str(repo), "head")
    assert "-caf\ufffd\n+th\ufffd\n" in diff["patch"] and diff["files"] == [["a.txt", "1", "1"]]
    assert ade_common.git(str(repo), "log", "-1", "--format=%s") == "Un caf\ufffd"
    assert cleanup.git(str(repo), "log", "-1", "--format=%s") == "Un caf\ufffd"
    assert page_design.git_facts(str(repo))["commits"][0]["subject"] == "Un caf\ufffd"
    assert trees.tree_info(str(repo))["commits"][0].endswith("Un caf\ufffd")


def test_an_agent_that_prints_latin1_keeps_its_reply(gl_home, monkeypatch):
    monkeypatch.setattr(auto.harness, "argv", lambda *_a, **_kw: (["/bin/sh", "-c", LATIN1 + "; echo done"], ""))
    out, code, _ = auto.agent({"prompt": "p"}, "claude", io.StringIO())
    assert code == 0 and "done" in out
