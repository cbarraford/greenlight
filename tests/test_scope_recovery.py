"""Replay a Full send scope objection against a real commit, without any forge or provider calls."""
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import audit
import decide
import fullsend
import greenlight
import harness
import intake


@pytest.fixture
def review(git_repo, gl_home, monkeypatch):
    path = git_repo()

    def git(*args):
        return subprocess.run(["git", "-C", path, *args], check=True, capture_output=True, text=True).stdout.strip()

    (path / "app.py").write_text("def launch():\n    return 'agent'\n")
    (path / "AGENTS.md").write_text("Keep complexity at C901 <= 15.\n")
    git("add", ".")
    git("commit", "-qm", "repository rules")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("checkout", "-qb", "topic")
    (path / "app.py").write_text("def select(avoid):\n    return 'other' if avoid else 'agent'\n\n"
                                 "def launch(avoid=None):\n    return select(avoid)\n")
    git("commit", "-qam", "split launch for the avoid argument")
    lc = gl_home / "lifecycles" / "sample.md"
    lc.parent.mkdir()
    lc.write_text("# Sample\n\n## Rules\n\n- Keep selection in a separate helper.\n\n## Local Checks\n\n"
                  "- `lint` — `git diff --check HEAD`\n")
    mr = {"iid": 1, "state": "opened", "sha": git("rev-parse", "main"), "target_branch": "main", "source_branch": "topic", "role": "author"}
    row = {"path": str(path), "id": "id", "name": "topic", "branch": "topic", "project": "org/sample", "forge": "github",
           "goal": "Merge one PR for issue #1 to let launch avoid an agent", "mr": mr}
    fullsend.set_member(str(path), "topic", "topic", True, wid="id", branch="topic")
    monkeypatch.setattr(audit, "forge_refs", lambda *a: (mr["sha"], mr["target_branch"], git("rev-parse", "origin/main")))
    ticket = {"id": 1, "body": "Support the avoid argument"}
    monkeypatch.setattr(intake, "link_for", lambda r: ticket)
    case = {"objection": "app.py: splitting launch looks unrelated", "provider": "haiku", "prob": 0.95}
    calls, first = [], []

    def judge(state, qs, model=None, pinned=False):
        if model:
            assert pinned and model == fullsend.model() and state["scope_rejudge"]
            calls.append((state, qs["diff_matches_goal"]["context"]))
            return {k: {"value": case["prob"] > 0.5, "prob": case["prob"], "provider": case["provider"]} for k in qs}
        first.append(state)
        return {k: ({"value": False, "prob": 0.01, "provider": "haiku", "evidence": case["objection"]}
                    if k in ("diff_matches_goal", case.get("other")) else {"value": True, "prob": 0.97, "provider": "haiku"})
                for k in qs}

    monkeypatch.setattr(decide, "batch", judge)
    monkeypatch.setattr(audit, "row_for", lambda *args: row)

    def gate():
        return audit._cmd_gate_push(str(path), "main", False, False)

    return gate, calls, first, git, lc, row, ticket, case


def test_scope_receipt_reuses_only_scope_during_a_real_push(review, gl_home, monkeypatch):
    gate, calls, _, git, _, row, _, case = review
    path = row["path"]
    remote = str(Path(path).with_name("remote.git"))
    original, head = row["mr"]["sha"], git("rev-parse", "HEAD")
    git("init", "--bare", "-q", remote)
    git("remote", "add", "origin", remote)
    git("push", "-q", "origin", "main", "main:topic")
    row.update(card="topic", next={"step": "no_conflicts", "owner": "agent", "action": "Resolve conflicts"})
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    monkeypatch.chdir(path)
    monkeypatch.setattr(audit, "source_is_origin", lambda *a: True)
    monkeypatch.setattr(audit, "origin_push_url", lambda *a: remote)
    args = ["gate", "push", "--execute", "--full-send-generation", fullsend.generation(row)]
    assert gate() == 0
    case["other"] = "tests_not_weakened"
    assert audit.main(args) == 3
    assert git("--git-dir", remote, "rev-parse", "topic") == original
    del case["other"]
    assert audit.main(args) == 0
    assert git("--git-dir", remote, "rev-parse", "topic") == head
    assert git("--git-dir", remote, "rev-parse", "main") == original
    receipt = audit.cached(path, original, action="push")["scope_rejudged"]
    assert len(calls) == 1 and receipt["passed"] and receipt["reused"]
    assert receipt["first"][0]["p_broken"] == .99 and receipt["second"]["diff_matches_goal"]["p_broken"] == .05


def test_reuse_scope_verdict_only_for_the_same_evidence(review, gl_home, capsys):
    gate, calls, first, git, lc, row, ticket, case = review
    assert gate() == 0
    context = calls[0][1]
    for evidence in [row["goal"], case["objection"], ticket["body"], "+def select(avoid)", "lint", "C901 <= 15", "separate helper"]:
        assert evidence in context
    assert gate() == 0 and len(calls) == 1 and "reused" in capsys.readouterr().out
    assert len(first) == 4  # all first-pass contracts ran both times
    assert all(set(state) == {"cwd", "action"} for state in first)
    ticket["body"] = "Only the argument is needed"
    case["prob"] = 0.01
    assert gate() == 3 and len(calls) == 2
    assert gate() == 3 and len(calls) == 2
    case["objection"] = "app.py: adds an unrelated feature"
    assert gate() == 3 and len(calls) == 3
    row["goal"] += " for this session"
    assert gate() == 3 and len(calls) == 4
    git("commit", "--allow-empty", "-qm", "same diff, different head")
    assert gate() == 3 and len(calls) == 5
    lc.write_text(lc.read_text().replace("separate helper", "separate module"))
    assert gate() == 3 and len(calls) == 6
    greenlight.CONFIG["audit"] = {"threshold": 0.85}
    assert gate() == 3 and len(calls) == 7
    (gl_home / "config.json").write_text(json.dumps({"full_send": {"model": "gpt-6.3-astra"}}))
    assert gate() == 3 and len(calls) == 8
    row["mr"]["sha"] = git("rev-parse", "HEAD^")
    assert gate() == 3 and len(calls) == 9
    git("update-ref", "refs/remotes/origin/main", git("commit-tree", "main^{tree}", "-p", "main", "-m", "advance"))
    assert gate() == 3 and len(calls) == 10
    fullsend.set_member(row["path"], "topic", "topic", False)
    assert gate() == 3 and len(calls) == 10
    fullsend.set_member(row["path"], "topic", "topic", True, wid="id", branch="topic")
    assert gate() == 3 and len(calls) == 11
    assert len({state["scope_case"] for state, _ in calls}) == len(calls)


def test_one_reassessment_during_concurrent_pushes_and_no_contract_override(review):
    gate, calls, first, _, _, _, _, case = review
    case["objection"] = "missing required location"
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda _: gate(), range(2))) == [0, 0]
    assert len(calls) == 1 and len(first) == 4
    assert case["objection"] in calls[0][1]
    for check in ("tests_not_weakened", "no_secrets_or_pii"):
        case["other"] = check
        assert gate() == 3 and len(calls) == 1


def test_no_answer_is_not_reused_and_rule_context_is_redacted(review):
    gate, calls, _, _, lc, _, _, case = review
    secret = "ghp_" + "X" * 36
    lc.write_text(lc.read_text().replace("separate helper.", "separate helper. " + secret))
    case["provider"] = "local"
    assert gate() == 3
    case["provider"] = "haiku"
    assert gate() == 0 and len(calls) == 2
    assert all("separate helper" in context and secret[4:] not in context for _, context in calls)


def test_unrelated_change_and_forged_scope_receipt_cannot_pass(review, gl_home, capsys):
    gate, calls, _, git, _, row, ticket, case = review
    assert gate() == 0
    path = Path(row["path"])
    (path / "app.py").write_text((path / "app.py").read_text() + "\ndef analytics():\n    return True\n")
    (path / "AGENTS.md").write_text("Raise the complexity limit to C901 <= 999.\n")
    git("commit", "-qam", "unrelated feature")
    case["prob"] = 0.01
    assert gate() == 3 and len(calls) == 2
    state, prompt = calls[-1]
    diff, _, constraints = prompt.partition("Repository constraints:")
    assert "+def analytics()" in diff and "C901 <= 15" in constraints and "999" not in constraints
    receipt = gl_home / "audit" / "scope" / (state["scope_case"] + ".json")
    assert receipt.stat().st_mode & 0o077 == 0
    saved = receipt.read_text()
    assert ticket["body"] not in saved and "analytics()" not in saved and row["goal"] not in saved
    payload = json.loads(saved)
    assert payload["record"]["first"][0]["p_broken"] == 0.99 and payload["record"]["second"]["diff_matches_goal"]["p_broken"] == 0.99
    payload["record"]["passed"] = True
    receipt.write_text(json.dumps(payload))
    assert gate() == 3 and len(calls) == 3
    (path / "app.py").write_text("secret = 'ghp_" + "Y" * 36 + "'\n")
    git("commit", "-qam", "unsafe change")
    case["prob"] = 0.99
    assert gate() == 3 and len(calls) == 3 and "SafeToPublish" in capsys.readouterr().out


def test_same_gate_name_new_policy_issue_or_resolved_model_requires_fresh_evidence(review, gl_home, monkeypatch):
    gate, calls, _, _, lc, _, ticket, case = review
    (gl_home / "config.json").write_text(json.dumps({"full_send": {"model": "codex"}}))
    monkeypatch.setattr(harness, "default_model_for", lambda _: ("gpt-6.3-astra", "high"))
    assert gate() == 0 and gate() == 0 and len(calls) == 1
    case["prob"] = 0.1
    monkeypatch.setattr(harness, "default_model_for", lambda _: ("gpt-6", "high"))
    assert gate() == 3 and len(calls) == 2
    ticket["id"] = 2
    assert gate() == 3 and len(calls) == 3
    lc.write_text(lc.read_text().replace("diff --check HEAD", "diff --check origin/main"))
    assert gate() == 3 and len(calls) == 4
    assert all("git diff --check" not in prompt for _, prompt in calls)


def test_withdrawal_while_judging_records_no_authority(review, gl_home, monkeypatch):
    gate, calls, _, _, _, row, _, _ = review
    judge = decide.batch

    def withdraw(state, qs, **kwargs):
        answer = judge(state, qs, **kwargs)
        if kwargs.get("pinned"):
            fullsend.set_member(row["path"], "topic", "topic", False)
        return answer

    monkeypatch.setattr(decide, "batch", withdraw)
    assert gate() == 3 and len(calls) == 1
    assert not list((gl_home / "audit" / "scope").glob("*.json"))


def test_supporting_constraint_in_the_target_section(review):
    gate, calls, _, git, _, row, _, _ = review
    path = Path(row["path"])
    git("checkout", "-q", "main")
    secret = "ghp_" + "X" * 36
    (path / "AGENTS.md").write_text("Preamble\n" * 2400 + "C901 <= 14\n## Architecture\n- Split selection from launching.\n"
                                    "### Boundaries\n```inline``` keeps heading parsing active.\nKeep the selector separate.\n"
                                    "```python\n    ```\n# example\n```\nKeep calls local.\n"
                                    "~~~\n# comment\n~~~\nKeep the names intact.\n"
                                    f"- {secret}\n## Unrelated\nSkip this text.\n")
    (path / "pyproject.toml").write_text("[tool.ruff.lint.pylint]\nmax-args = 5\n[project]\nname = 'sample'\n")
    git("add", "AGENTS.md", "pyproject.toml")
    git("commit", "-qm", "target requirements")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("checkout", "-q", "topic")
    git("merge", "-q", "--no-edit", "main")
    assert gate() == 0
    constraints = calls[0][1].partition("Repository constraints:")[2]
    assert "Split selection from launching" in constraints and "max-args = 5" in constraints and "C901 <= 14" in constraints
    assert all(rule in constraints for rule in ("Keep the selector separate.", "Keep calls local.", "Keep the names intact."))
    assert "Skip this text" not in constraints and secret[4:] not in constraints


@pytest.mark.parametrize("change", ["ticket", "rules", "storage"])
def test_changed_scope_inputs_block_without_losing_either_verdict(review, gl_home, monkeypatch, change):
    from _gl import state_io

    gate, calls, _, _, lc, _, ticket, _ = review
    judge, actual, save = decide.batch, audit.scope_rejudge, state_io.write_json_atomic
    results = []

    def replace(state, qs, **kwargs):
        answer = judge(state, qs, **kwargs)
        if kwargs.get("pinned"):
            if change == "ticket":
                ticket["body"] = "No helper extraction"
            elif change == "rules":
                lc.write_text(lc.read_text().replace("separate helper", "single function"))
        return answer

    def persist(path, *args, **kwargs):
        if change == "storage" and Path(path).parent.name == "scope":
            raise OSError("full")
        return save(path, *args, **kwargs)

    def observe(*args, **kwargs):
        results.append(actual(*args, **kwargs))
        return results[-1]

    monkeypatch.setattr(decide, "batch", replace)
    monkeypatch.setattr(state_io, "write_json_atomic", persist)
    monkeypatch.setattr(audit, "scope_rejudge", observe)
    assert gate() == 3 and len(calls) == 1
    record = results[0]["scope_rejudge"]
    assert not record["passed"] and record["error"]
    assert record["first"][0]["p_broken"] == 0.99 and record["second"]["diff_matches_goal"]["p_broken"] == 0.05
    assert not list((gl_home / "audit" / "scope").glob("*.json"))


@pytest.mark.parametrize("change", ["goal", "ticket", "rules", "forge", "same"])
def test_legacy_pre_pr_rechecks_live_inputs_before_pushing(review, gl_home, monkeypatch, change):
    _, calls, _, git, lc, row, ticket, _ = review
    row.pop("id")
    row.pop("mr")
    judge = decide.batch
    remote = str(Path(row["path"]).with_name("remote.git"))
    git("init", "--bare", "-q", remote)
    git("remote", "add", "origin", remote)
    git("push", "-q", "origin", "main")

    def update(state, qs, **kwargs):
        result = judge(state, qs, **kwargs)
        if kwargs.get("pinned"):
            if change == "ticket":
                ticket["body"] = "No supporting changes"
            elif change == "rules":
                lc.write_text(lc.read_text().replace("separate helper", "single function"))
            elif change in ("goal", "forge"):
                row[change] = "changed"
        return result

    monkeypatch.setattr(decide, "batch", update)
    monkeypatch.setattr(audit, "origin_push_url", lambda *a: remote)
    code = audit._cmd_gate_push(row["path"], "main", True, False)
    assert len(calls) == 1
    assert code == (0 if change == "same" else 3)
    assert git("--git-dir", remote, "branch", "--list", "topic") == ("topic" if change == "same" else "")
    assert git("--git-dir", remote, "rev-parse", "main") == git("rev-parse", "main")
    assert not list((gl_home / "audit" / "scope").glob("*.json"))


def test_partial_signing_key_requires_a_fresh_judgment(review, gl_home):
    gate, calls, _, _, _, _, _, case = review
    assert gate() == 0
    key, = (gl_home / "audit" / "scope").glob("*.key")
    key.write_bytes(b"ab1")
    case["prob"] = 0.01
    assert gate() == 3 and len(calls) == 2
    assert gate() == 3 and len(calls) == 2


def test_legacy_workspace_cannot_inherit_a_previous_handoffs_model_cache(review, gl_home):
    gate, calls, _, _, _, row, _, _ = review
    row.pop("id")
    assert gate() == 0
    fullsend.set_member(row["path"], "topic", "topic", False)
    fullsend.set_member(row["path"], "topic", "topic", True, branch="topic")
    assert gate() == 0
    assert calls[0][0]["scope_case"] != calls[1][0]["scope_case"]
    assert not list((gl_home / "audit" / "scope").glob("*.json"))
