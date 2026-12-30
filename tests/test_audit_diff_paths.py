"""Tests for parsing Git diff header paths containing spaces, non-ASCII, and special characters."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import audit
import bughunt_quality
import check_diff_quality
import conflict_radar


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "aaa_first.py").write_text("FIRST_FILE = 1\n", encoding="utf-8")
    (repo / "src" / "my feature_test.py").write_text(
        "def test_ok():\n    assert 1 == 1\n    assert 2 == 2\n",
        encoding="utf-8",
    )
    (repo / "tests" / "my feature.test.ts").write_text(
        "test('works', () => { expect(1).toBe(1); });\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_café.py").write_text(
        "def test_cafe():\n    assert 'a' == 'a'\n    assert 'b' == 'b'\n",
        encoding="utf-8",
    )
    (repo / "src" / "café.py").write_text("VAL = 1\n", encoding="utf-8")
    (repo / "src" / "my café.py").write_text("VAL = 1\n", encoding="utf-8")
    (repo / "src" / "old name.py").write_text("OLD_SENTINEL = 1\nEXTRA = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", "main")
    _git(repo, "checkout", "-qb", "feat")

    (repo / "src" / "aaa_first.py").write_text("FIRST_FILE = 2\n", encoding="utf-8")
    (repo / "src" / "my feature_test.py").write_text(
        "\n".join([
            "import pytest",
            "",
            "@pytest.mark.skip(reason='later')",
            "def test_ok():",
            "    assert 1 == 1",
            "",
        ]),
        encoding="utf-8",
    )
    (repo / "tests" / "my feature.test.ts").write_text(
        "fit('works', () => { expect(1).toBe(1); });\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_café.py").write_text(
        "\n".join([
            "import pytest",
            "",
            "@pytest.mark.skip(reason='later')",
            "def test_cafe():",
            "    pass",
            "",
        ]),
        encoding="utf-8",
    )
    (repo / "src" / "café.py").write_text("VAL = 2\nCAFE_LINE = 99\n", encoding="utf-8")
    (repo / "src" / "my café.py").write_text("VAL = 2\nMY_CAFE_LINE = 42\n", encoding="utf-8")
    (repo / "src" / "old name.py").rename(repo / "src" / "new café name.py")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "changes")
    return repo


@pytest.mark.parametrize("quote_path", ["true", "false"])
def test_review_position_and_comment_diff_for_spaced_and_non_ascii_paths(tmp_path: Path, quote_path: str):
    repo = _init_repo(tmp_path)
    diff = _git(repo, "-c", f"core.quotePath={quote_path}", "diff", "-M", "main...HEAD")

    for target, line, marker in [
        ("src/my feature_test.py", 3, "@pytest.mark.skip"),
        ("tests/my feature.test.ts", 1, "fit('works'"),
        ("tests/test_café.py", 3, "@pytest.mark.skip"),
        ("src/café.py", 2, "CAFE_LINE = 99"),
        ("src/my café.py", 2, "MY_CAFE_LINE = 42"),
    ]:
        pos = audit.review_position(diff, target, line, "RIGHT")
        assert pos == {"old_path": target, "new_path": target, "old_line": None, "new_line": line}, (quote_path, target, pos)

        snippet = audit.comment_diff(diff, target, line, limit=350, side="RIGHT")
        assert marker in snippet, (quote_path, target, snippet)
        assert "FIRST_FILE" not in snippet, (quote_path, target, snippet)

    # LEFT side also resolves on spaced and non-ASCII paths.
    left_pos = audit.review_position(diff, "src/café.py", 1, "LEFT")
    assert left_pos == {"old_path": "src/café.py", "new_path": "src/café.py", "old_line": 1, "new_line": None}
    left_snip = audit.comment_diff(diff, "src/my feature_test.py", 3, limit=350, side="LEFT")
    assert "assert 2 == 2" in left_snip and "FIRST_FILE" not in left_snip

    # Pure rename from spaced ASCII to spaced non-ASCII matches both sides in comment_diff.
    rn_left = audit.comment_diff(diff, "src/old name.py", 1, limit=350, side="LEFT")
    rn_right = audit.comment_diff(diff, "src/new café name.py", 1, limit=350, side="RIGHT")
    assert "rename from" in rn_left and "FIRST_FILE" not in rn_left
    assert "rename to" in rn_right and "FIRST_FILE" not in rn_right


@pytest.mark.parametrize("quote_path", ["true", "false"])
def test_signals_and_strict_skips_for_spaced_and_non_ascii_test_files(tmp_path: Path, quote_path: str):
    repo = _init_repo(tmp_path)
    diff = _git(repo, "-c", f"core.quotePath={quote_path}", "diff", "-M", "main...HEAD")

    sig = audit.test_signals(diff)
    # 1 assert removed in src/my feature_test.py + 1 replaced in tests/my feature.test.ts + 2 removed in tests/test_café.py = 4 removed
    # 1 assert added in tests/my feature.test.ts = 1 added
    assert sig.startswith("Test files: 4 assertion lines removed, 1 added."), (quote_path, sig)
    assert "Skip/only added: src/my feature_test.py: @pytest.mark.skip(reason='later')" in sig, (quote_path, sig)
    assert "Skip/only added: tests/my feature.test.ts: fit('works', () => { expect(1).toBe(1); });" in sig, (quote_path, sig)
    assert "Skip/only added: tests/test_café.py: @pytest.mark.skip(reason='later')" in sig, (quote_path, sig)

    strict_hits = bughunt_quality._find_strict_test_skips(diff)
    assert any(h.startswith("src/my feature_test.py: ") for h in strict_hits), (quote_path, strict_hits)
    assert any(h.startswith("tests/test_café.py: ") for h in strict_hits), (quote_path, strict_hits)


def test_deleted_spaced_and_non_ascii_test_files_count_in_test_signals_and_review_position(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "my deleted_test.py").write_text("assert True\n", encoding="utf-8")
    (repo / "tests" / "test_deleted_café.py").write_text("assert 1 == 1\nassert 2 == 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    (repo / "src" / "my deleted_test.py").unlink()
    (repo / "tests" / "test_deleted_café.py").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "delete tests")

    diff = _git(repo, "-c", "core.quotePath=true", "diff", "HEAD~1", "HEAD")
    sig = audit.test_signals(diff)
    assert sig == "Test files: 3 assertion lines removed, 0 added.", sig

    pos = audit.review_position(diff, "tests/test_deleted_café.py", 2, "LEFT")
    assert pos == {
        "old_path": "tests/test_deleted_café.py",
        "new_path": "tests/test_deleted_café.py",
        "old_line": 2,
        "new_line": None,
    }


def test_published_lines_handles_spaced_non_ascii_and_mixed_renames(tmp_path: Path):
    repo = _init_repo(tmp_path)
    diff = _git(repo, "-c", "core.quotePath=true", "diff", "-M", "main...HEAD")
    lines = audit.published_lines(diff)
    assert "b/src/new café name.py" in lines, lines
    assert "+++ b/src/café.py" in lines, lines
    assert "+++ b/src/my feature_test.py" in lines, lines
    assert "rename to src/new café name.py" in lines, lines


def test_branch_diff_consistent_across_local_quotepath_settings(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _git(repo, "config", "core.quotepath", "true")
    d_true = audit.branch_diff(str(repo), "main")
    h_true = audit.branch_history(str(repo), "main")
    _git(repo, "config", "core.quotepath", "false")
    d_false = audit.branch_diff(str(repo), "main")
    h_false = audit.branch_history(str(repo), "main")
    assert d_true == d_false
    assert h_true == h_false
    assert "b/src/new café name.py" in h_true
    assert audit.review_position(d_true, "src/café.py", 2, "RIGHT")["new_path"] == "src/café.py"
    assert audit.review_position(d_true, "src/my feature_test.py", 3, "RIGHT")["new_path"] == "src/my feature_test.py"


def test_published_lines_keeps_added_hunk_line_starting_with_plus_dev_null_tab(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "note.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")

    fake_tok = "ghp_" + "A" * 36
    (repo / "note.txt").write_text(f"base\n++ /dev/null\t{fake_tok}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "add line")

    diff = _git(repo, "diff", "HEAD~1", "HEAD")
    lines = audit.published_lines(diff)
    assert f"+++ /dev/null\t{fake_tok}" in lines, lines
    assert "b/note.txt" in lines, lines
    assert audit.secrets(diff, diff=True), "secret after +++ /dev/null\\t inside hunk must not be dropped"


def test_comment_diff_prefers_explicit_rename_header_over_ambiguous_b_slash_path(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "aaa").write_text("RENAMED_CONTENT = 1\n", encoding="utf-8")
    (repo / "z").write_text("OLD_Z = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")

    (repo / "dir b").mkdir()
    (repo / "aaa").rename(repo / "dir b" / "z")
    (repo / "z").write_text("NEW_Z = 2\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "rename and edit")

    diff = _git(repo, "-c", "core.quotepath=true", "diff", "-M", "HEAD~1", "HEAD")
    snippet_z = audit.comment_diff(diff, "z", 1, limit=350, side="RIGHT")
    assert "NEW_Z = 2" in snippet_z and "rename to" not in snippet_z, snippet_z
    snippet_renamed = audit.comment_diff(diff, "dir b/z", 1, limit=350, side="RIGHT")
    assert "rename to dir b/z" in snippet_renamed and "NEW_Z = 2" not in snippet_renamed, snippet_renamed


def test_special_characters_and_other_diff_parsers(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "src").mkdir()
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")

    special_names = [
        'src/quote"name.py',
        "src/back\\slash.py",
        "src/user's file.py",
        "src/trailingspace ",
        "src/my feature.py",
        "src/café.py",
    ]
    for name in special_names:
        (repo / name).write_text("X = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "special")

    diff_u3 = _git(repo, "-c", "core.quotePath=true", "diff", "HEAD~1", "HEAD")
    diff_u0 = _git(repo, "-c", "core.quotePath=true", "diff", "--unified=0", "HEAD~1", "HEAD")

    added = check_diff_quality.parse_added_lines(diff_u0)
    hunks = conflict_radar.parse_hunks(diff_u0)
    for name in special_names:
        assert audit.review_position(diff_u3, name, 1, "RIGHT")["new_path"] == name
        assert name in added and added[name] == {1: "X = 1"}, (name, added)
        assert name in hunks, (name, hunks)


def test_diff_paths_unit_edge_cases():
    from _gl import diff_paths

    # Non-header lines and /dev/null return None.
    assert diff_paths.parse_diff_path("@@ -1 +1 @@") is None
    assert diff_paths.parse_diff_path("--- /dev/null", "a/") is None
    assert diff_paths.parse_diff_path('+++ "/dev/null"', "b/") is None
    assert diff_paths.parse_diff_path("--- foo.py", "a/") is None
    assert diff_paths.parse_diff_path("--- foo.py") == "foo.py"
    assert diff_paths.parse_diff_path("+++ b/foo bar.py\t2026-01-01 00:00:00 +0000", "b/") == "foo bar.py"

    # Control escapes, invalid/out-of-range octal escapes, and unterminated quotes never crash.
    assert diff_paths.unquote_git_path('"a\\tb\\nc\\\\\\"d"') == 'a\tb\nc\\"d'
    assert diff_paths.unquote_git_path('"bad\\777\\x41"') == "bad\\777\\x41"
    assert diff_paths.unquote_git_path('"unterminated') == '"unterminated'

    # diff --git parser handles quoted left + unquoted right, unquoted left + quoted right, and malformed lines.
    assert diff_paths.parse_diff_git_paths("not a diff header") == (None, None)
    assert diff_paths.parse_diff_git_paths('diff --git "a/caf\\303\\251.py" b/plain name.py') == ("café.py", "plain name.py")
    assert diff_paths.parse_diff_git_paths('diff --git "a/unterminated') == (None, None)
    assert diff_paths.parse_diff_git_paths('diff --git a/old "b/escaped\\"') == (None, None)
    assert diff_paths.parse_diff_git_paths('diff --git a/bad "b/no_close') == (None, None)
    assert diff_paths.parse_diff_git_paths('diff --git a/x "b/y" extra"') == (None, None)
    assert diff_paths.parse_diff_git_paths("diff --git a/only_left") == (None, None)
    # Malformed quoted headers fail closed across parse_diff_path, unquote_git_path, and parse_diff_git_paths.
    assert diff_paths.unquote_git_path('"b/foo\\"') == '"b/foo\\"'
    assert diff_paths.unquote_git_path('"b/foo" extra"') == '"b/foo" extra"'
    assert diff_paths.parse_diff_path('+++ "b/foo\\"', "b/") is None
    assert diff_paths.parse_diff_path('+++ "b/foo" extra"', "b/") is None
    assert diff_paths.parse_diff_path('+++ "b/foo\\"') is None
    assert diff_paths.parse_diff_git_paths('diff --git "a/x" "b/y" extra"') == (None, None)
    assert diff_paths.parse_diff_git_paths('diff --git "a/x" "b/escaped\\"') == (None, None)
    assert diff_paths.parse_diff_git_paths('diff --git "a/x" "b/y" "b/z"') == (None, None)
    assert diff_paths.parse_diff_git_paths('diff --git "a/x" "b/unterminated') == (None, None)
    assert diff_paths.parse_diff_git_paths('diff --git "a/x" ') == (None, None)
    assert diff_paths.parse_diff_git_paths("diff --git a/dir b/file.py b/dir b/file.py") == ("dir b/file.py", "dir b/file.py")
    assert audit.published_lines('diff --git a/gone b/gone\n--- a/gone\n+++ "/dev/null"\n') == []
    with pytest.raises(ValueError, match="ambiguous diff destination path"):
        audit.published_lines('diff --git "a/x" "b/y" extra"\n')
    with pytest.raises(ValueError, match="ambiguous diff destination path"):
        audit.published_lines('diff --git "a/x" "b/escaped\\"\n')

    # _has_test_file handles C-quoted paths even with CRLF line endings.
    assert audit._has_test_file('diff --git a/src/a.py "b/tests/test_caf\\303\\251.py"\r\n')
    assert diff_paths.parse_diff_git_paths("diff --git a/old name.py b/new name.py") == ("old name.py", "new name.py")
    assert diff_paths.parse_diff_git_paths("diff --git a/x b/y b/z") == ("x b/y", "z")

