"""checklist.py: which checks a change must pass, read from the base branch's `.greenlight/checklist.md`."""
import subprocess
from pathlib import Path

import pytest

import checklist
import trust

ROOT = Path(__file__).resolve().parent.parent
LIST = """# Checklist

- `scripts/*.py`: Run the script check.
- `app/{page,term}.html` (a dialog): Click it.
- `docs/`: Read it aloud.
- `Makefile`: Run make.
- After a quota loss: Retry it.
"""


@pytest.fixture
def repo(git_repo, monkeypatch):
    main = git_repo("listed")
    for rel, text in ((checklist.FILE, LIST), ("scripts/a.py", "1\n"), ("app/term.html", "x\n"), ("docs/deep/b.md", "x\n"),
                      ("sub/Makefile", "x\n")):
        (main / rel).parent.mkdir(parents=True, exist_ok=True)
        (main / rel).write_text(text)
    _git(main, "add", "-A")
    _git(main, "commit", "-q", "-m", "base")
    _git(main, "branch", "-f", "base")
    _git(main, "checkout", "-q", "-b", "feat")
    monkeypatch.chdir(main)
    return main


def _git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def run(capsys, *args):
    assert checklist.main(["--base", "base", *args]) == 0
    out = capsys.readouterr().out
    assert out.rstrip().endswith(checklist.END)
    return out


@pytest.mark.parametrize(("rel", "want"), [("scripts/a.py", "script check"), ("app/term.html", "Click it"),
                                           ("docs/deep/b.md", "Read it aloud"), ("sub/Makefile", "Run make")])
def test_a_changed_file_brings_its_items_and_the_general_ones(repo, capsys, rel, want):
    (repo / rel).write_text("changed\n")  # not committed yet: a review before the commit sees it too
    out = run(capsys)
    assert want in out and "Retry it" in out and out.startswith("2 of 5 items: 1 for the files you changed, 1 general.")
    _git(repo, "commit", "-qam", "change")
    assert run(capsys) == out


def test_new_and_deleted_files_count_as_changed(repo, capsys):
    (repo / "scripts" / "new.py").write_text("1\n")
    (repo / "docs" / "deep" / "b.md").unlink()
    out = run(capsys)
    assert "script check" in out and "Read it aloud" in out


def test_a_change_cannot_drop_the_check_it_is_held_to_and_its_own_new_one_counts(repo, capsys):
    (repo / "scripts" / "a.py").write_text("2\n")
    (repo / checklist.FILE).write_text("- `scripts/*.py`: The new check.\n")
    _git(repo, "commit", "-qam", "weaken the list")
    out = run(capsys)
    assert "Run the script check." in out and "The new check." in out
    (repo / checklist.FILE).unlink()
    assert "Run the script check." in run(capsys)


def test_everything_when_the_diff_is_unknown_and_an_error_when_there_is_no_list(repo, capsys, git_repo, monkeypatch):
    assert checklist.main(["--base", "origin/nowhere"]) == 0
    got = capsys.readouterr()
    assert got.out.startswith("5 of 5 items") and "every item" in got.err
    assert run(capsys, "--all").startswith("5 of 5 items")
    monkeypatch.chdir(git_repo("bare"))
    assert checklist.main([]) == 1 and "no items" in capsys.readouterr().err


def test_a_base_list_that_cannot_be_read_is_an_error_not_an_empty_one(repo, capsys):
    (repo / checklist.FILE).write_text("- `scripts/*.py`: The new check.\n")
    blob = subprocess.run(["git", "rev-parse", f"base:{checklist.FILE}"], check=True, capture_output=True, text=True).stdout.strip()
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    assert checklist.main(["--base", "base"]) == 1
    got = capsys.readouterr()
    assert got.out == "" and "can't read" in got.err


def test_a_checkout_whose_name_ends_in_a_space(repo, capsys, monkeypatch):
    spaced = repo.with_name("listed ")
    repo.rename(spaced)
    monkeypatch.chdir(spaced)
    assert "5 of 5 items" in run(capsys, "--all")


def test_this_repos_playbook_loads_and_its_checks_stay_out_of_it():
    snap = trust.snapshot(ROOT)
    assert snap["rejected"] == {}, "a playbook file Greenlight can't load, so every host keeps its old copy"
    text = snap["files"][trust.LIFECYCLE]
    section = text.split("\n## Checklist\n", 1)[1].split("\n## ", 1)[0]
    assert len(text.encode()) < trust.FILE_CAP // 2 and not checklist.parse(section), f"new items go in {checklist.FILE}"
    assert "scripts/checklist.py" in section and checklist.FILE in section
    assert len(checklist.parse((ROOT / checklist.FILE).read_text())) > 150
