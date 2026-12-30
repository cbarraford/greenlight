"""GenuineFix on a diff audited in parts: the count of removed assertions goes only to the parts that have test files, every part is
still asked whether tests were weakened, and a block on any part still refuses the whole diff."""
from __future__ import annotations

import sys
import types
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import audit
import fullsend

COUNT = "Test files: 1 assertion lines removed, 0 added."
QUESTION = audit.CONTRACTS["tests_not_weakened"][1]
BIG = 30000  # over half a part, so two such files never share one


def _file(path: str, lines: str, *, old: str = "") -> str:
    old = old or path
    return f"diff --git a/{old} b/{path}\n--- a/{old}\n+++ b/{path}\n@@ -1,9 +1,9 @@\n{lines}"


def _filler(n: int = BIG) -> str:
    return "+x = 1\n" * (n // 7)


APP = _file("app/page.py", _filler())
DOCS = _file("docs/guide.md", _filler())
TESTS = _file("tests/test_page.py", "-    assert page.title == 'Goal'\n" + _filler())


def _questions(diff: str) -> list[dict]:
    qs, ev = audit._contract_questions(("tests_not_weakened",), goal="g", diff=diff)
    assert len(qs) == len(audit.diff_contexts("g", diff)), "one question per part"
    assert [q["question"] for q in qs.values()] == [QUESTION] * len(qs), "every part is asked the same question"
    sig = audit.test_signals(diff)
    assert ev == {k: sig if sig.partition("\n")[0] in q["context"] else "" for k, q in qs.items()}, \
        "what a block reports is still about the whole diff, on each part that is told the count"
    return list(qs.values())


def test_a_part_without_test_files_gets_no_count_but_is_still_asked():
    app, docs, tests = _questions(APP + DOCS + TESTS)
    for q, path in ((app, "app/page.py"), (docs, "docs/guide.md")):
        assert path in q["context"]
        assert "assertion lines removed" not in q["context"] and "Facts about" not in q["context"]
    assert "tests/test_page.py" in tests["context"]
    assert tests["context"].endswith(f"Facts about the whole diff's test files:\n{COUNT}")


def test_a_part_with_a_test_file_among_others_gets_the_count():
    small = _file("tests/test_page.py", "-    assert page.title == 'Goal'\n")
    both, docs = _questions(APP + small + DOCS)
    assert "app/page.py" in both["context"] and COUNT in both["context"]
    assert COUNT not in docs["context"]


def test_a_part_that_continues_a_test_file_gets_the_count():
    qs = _questions(_file("tests/test_page.py", "-    assert page.title == 'Goal'\n" + _filler(3 * audit.MAXC)))
    assert len(qs) > 2
    assert all(COUNT in q["context"] for q in qs)


@pytest.mark.parametrize(("old", "new"), [("tests/test_page.py", "tools/page.py"), ("tools/page.py", "tests/test_page.py"),
                                          ("web/page.test.js", "web/page.js"), ("tests/my page.py", "tools/my page.py")])
def test_a_renamed_test_file_counts_under_either_name(old: str, new: str):
    _app, moved = _questions(APP + _file(new, _filler(), old=old) + _file("tests/test_x.py", "-    assert x\n"))
    assert f"diff --git a/{old} b/{new}" in moved["context"] and COUNT in moved["context"]
    assert audit._has_test_file(_file(new, "+x = 1\n", old=old))


def test_names_git_quotes_and_names_in_the_content():
    assert audit._has_test_file('diff --git "a/tests/caf\\303\\251.py" "b/tests/caf\\303\\251.py"\n')
    assert audit._has_test_file('diff --git "a/web/\\303\\251.test.js" "b/web/\\303\\251.test.js"\n')
    assert not audit._has_test_file(_file("docs/guide.md", "+diff --git a/tests/test_x.py b/tests/test_x.py\n"))


def test_a_skip_added_is_still_told_to_every_part():
    diff = APP + _file("tests/test_page.py", "-    assert page.title\n+it.skip('opens')\n" + _filler())
    app, tests = _questions(diff)
    assert app["context"].endswith("Facts about the whole diff's test files:\nSkip/only added: tests/test_page.py: it.skip('opens')")
    assert COUNT in tests["context"] and "Skip/only added" in tests["context"]


@pytest.mark.parametrize("bad", [0, 1, 2])
def test_a_block_on_any_part_refuses_the_whole_diff(monkeypatch: pytest.MonkeyPatch, bad: int):
    key = "tests_not_weakened" + audit._sfx(bad)
    asked: list[str] = []

    def ask(_state: dict, qs: dict) -> dict:
        asked.extend(qs)
        return {k: {"value": k != key, "prob": 0.05 if k == key else 0.95, "provider": "haiku"} for k in qs}

    monkeypatch.setattr(audit, "ask", ask)
    res = audit.contracts({}, ("tests_not_weakened",), goal="g", diff=APP + DOCS + TESTS)
    assert asked == ["tests_not_weakened", "tests_not_weakened@2", "tests_not_weakened@3"]
    assert not res["ok"] and [f["check"] for f in res["failed"]] == [key]
    if bad != 2:  # a part without test files has no count to show
        assert res["failed"][0]["evidence"] == ""
        return
    assert res["failed"][0]["evidence"] == COUNT


def test_evidence_goes_only_to_the_parts_with_test_files():
    skip = _file("tests/test_page.py", "-    assert page.title\n+it.skip('opens')\n" + _filler())
    long = _file("tests/test_page.py", "-    assert page.title == 'Goal'\n" + _filler(3 * audit.MAXC))
    moved = _file("tools/page.py", _filler(), old="tests/test_page.py") + _file("tests/test_x.py", "-    assert x\n")
    for diff, has in ((APP + DOCS + TESTS, [False, False, True]), (APP + skip, [False, True]), (APP + moved, [False, True]),
                      (long, [True] * len(audit.diff_contexts("g", long)))):
        _qs, ev = audit._contract_questions(("tests_not_weakened",), goal="g", diff=diff)
        assert list(ev.values()) == [audit.test_signals(diff) if h else "" for h in has]


def test_non_test_part_block_gets_second_read_while_test_part_block_does_not(tmp_path: Path):
    forty = _file("tests/test_page.py", "-    assert page.title == 'Goal'\n" * 40 + _filler())
    diff = APP + DOCS + forty
    for bad, should_rejudge in ((0, True), (1, True), (2, False)):
        key = "tests_not_weakened" + audit._sfx(bad)
        second_calls: list[list[str]] = []

        def fake_batch(state: dict, qs: dict, **_kw: object) -> dict:
            if state.get("merge_rejudge"):
                second_calls.append(sorted(qs))
                return {k: {"value": True, "prob": 0.95, "provider": "haiku"} for k in qs}
            return {k: {"value": k != key, "prob": 0.05 if k == key else 0.95, "provider": "haiku"} for k in qs}

        dc = types.SimpleNamespace(batch=fake_batch)
        with mock.patch.object(audit, "_decide", return_value=dc), \
             mock.patch.object(fullsend, "is_member", return_value=True), \
             mock.patch.object(fullsend, "generation", return_value="g1"), \
             mock.patch.object(fullsend, "model", return_value="claude-opus-5-5"):
            first = audit.contracts({"cwd": str(tmp_path), "action": "push"}, ("tests_not_weakened",), goal="g", diff=diff)
            got = audit.push_rejudge(str(tmp_path), {"cwd": str(tmp_path), "action": "push"}, first, {"path": str(tmp_path)},
                                     "g1", goal="g", diff=diff)
        if should_rejudge:
            assert first["failed"][0]["evidence"] == ""
            assert got["ok"] and second_calls == [[key]]
        else:
            assert "40 assertion lines removed" in first["failed"][0]["evidence"]
            assert not got["ok"] and not second_calls


def test_no_block_passes(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(audit, "ask", lambda _s, qs: {k: {"value": True, "prob": 0.95, "provider": "haiku"} for k in qs})
    assert audit.contracts({}, ("tests_not_weakened",), goal="g", diff=APP + DOCS + TESTS)["ok"]
