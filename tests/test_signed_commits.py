"""`log.showSignature` adds a line about each signed commit to `git log`: no commit list, count, time or message may include it."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import ade_common  # noqa: E402
import audit  # noqa: E402
import local_gates  # noqa: E402
import orchestrate  # noqa: E402
from dash_rpc import trees  # noqa: E402


def test_signature_lines_never_reach_a_reader(gl_home, git_repo, tmp_path):
    repo = git_repo()
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True).stdout  # noqa: E731
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "t", "-f", str(tmp_path / "key")], check=True)
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("checkout", "-q", "-b", "feat")
    for key, value in (("gpg.format", "ssh"), ("user.signingkey", str(tmp_path / "key.pub")), ("log.showSignature", "true")):
        git("config", key, value)
    (repo / "a.txt").write_text("a\n")
    git("add", ".")
    git("commit", "-q", "-S", "-m", "Add a")
    sha = git("rev-parse", "HEAD").strip()
    if git("log", "-1", "--format=%s") == "Add a\n":
        pytest.skip("this git prints no signature line")

    path = str(repo)
    info = trees.tree_info(path)
    assert [c.split(" ", 1)[1] for c in info["commits"]] == ["Add a"] and info["unpushed"] == 1 and info["commit"]
    assert ade_common.git(path, "log", "-1", "--format=%s") == "Add a"
    assert audit.branch_messages(path, "main").splitlines()[0] == "Add a"
    assert local_gates._git(path, "reflog", "-1", "--format=%H", "refs/heads/feat").split() == [sha]
    row = {"path": path, "mr": {"sha": sha}}
    assert orchestrate._head_commit(row)[0] > 0
