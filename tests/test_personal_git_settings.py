"""Someone's own git settings change what git prints; Greenlight reads the same facts whatever they are."""
from __future__ import annotations

import subprocess

import audit
import fleet_review
import fullsend
import greenlight
import pytest
import ws_state
from dash_rpc import trees


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def branch(gl_home, git_repo):
    repo = git_repo()
    (repo / "a.py").write_text("x = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "one")
    _git(repo, "update-ref", "refs/remotes/origin/main", "main")
    _git(repo, "checkout", "-qb", "feature")
    (repo / "a.py").write_text("x = 2\n")
    _git(repo, "commit", "-qam", "two")
    return repo


@pytest.mark.parametrize("key", ["diff.noprefix", "diff.mnemonicPrefix"])
def test_a_patch_reads_the_same_whatever_prefix_git_is_set_to(branch, key):
    head = _git(branch, "rev-parse", "HEAD")
    (branch / "a.py").write_text("x = 3\n")

    def read():
        diff = audit.branch_diff(str(branch), "main")
        return (diff, audit.published_lines(diff), audit.branch_messages(str(branch), "main"),
                greenlight._change_lines(str(branch), head, "main"), trees.tree_diff(str(branch), "head")["patch"])

    plain = read()
    assert plain[1] == ["+++ b/a.py", "+x = 2", "b/a.py"] and "--- a/a.py" in plain[4], plain
    _git(branch, "config", key, "true")
    assert read() == plain


def test_a_new_file_is_uncommitted_work_even_when_git_status_hides_it(branch):
    _git(branch, "config", "status.showUntrackedFiles", "no")
    head, path = _git(branch, "rev-parse", "HEAD"), str(branch)

    def dirty():
        return (fullsend.relation({"path": path, "mr": {"sha": head}}) == "dirty", fleet_review._is_dirty_worktree(path),
                bool(ws_state.local_work(path, head).get("dirty")))

    assert dirty() == (False, False, False)
    (branch / "new.py").write_text("y = 1\n")
    assert dirty() == (True, True, True)
