"""Tests for scripts/bug_notices.py and #1159 bug-fix notices, tracking, update prompts, and reopen flow."""
from __future__ import annotations

import io
import json
import stat
import subprocess
import urllib.error
from pathlib import Path
from typing import Any

import pytest

import bug_notices as bn
import diag
import error_reports as er

NOW = 1_800_000_000.0
FIX_SHA = "1111111111111111111111111111111111111111"
FIX_SHA_2 = "2222222222222222222222222222222222222222"
TARGET_SHA = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
OLD_SHA = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
FAKE_EMAIL = "dev" + "@" + "corp.test"


class FakeGitHub:
    """In-memory GitHub REST API stub + gh CLI stub."""

    def __init__(self) -> None:
        self.routes: dict[str, Any] = {}
        self.calls: list[str] = []
        self.gh_calls: list[tuple[list[str], str]] = []
        self.signed_in = True
        self.reopen_rc = 0
        self.reopen_err = ""
        self.comment_rc = 0
        self.comment_err = ""

    def set(self, endpoint: str, payload: Any) -> None:
        self.routes[endpoint.lstrip("/")] = payload

    def fetch(self, endpoint: str) -> Any:
        ep = endpoint.lstrip("/")
        self.calls.append(ep)
        return self.routes.get(ep)

    def gh_run(self, argv: list[str], input: str = "", **_: Any) -> subprocess.CompletedProcess[str]:
        self.gh_calls.append((argv[1:], input))
        sub = argv[1:]
        if sub[:2] == ["auth", "status"]:
            return subprocess.CompletedProcess(argv, 0 if self.signed_in else 1, "", "")
        if sub[:1] == ["api"]:
            data = self.fetch(sub[1])
            if data is None:
                return subprocess.CompletedProcess(argv, 1, "", "HTTP 404")
            return subprocess.CompletedProcess(argv, 0, json.dumps(data), "")
        if sub[:2] == ["issue", "list"]:
            return subprocess.CompletedProcess(argv, 0, "[]", "")
        if sub[:2] == ["issue", "create"]:
            return subprocess.CompletedProcess(argv, 0, f"https://github.com/{diag.REPO}/issues/42\n", "")
        if sub[:2] == ["issue", "reopen"]:
            return subprocess.CompletedProcess(argv, self.reopen_rc, "", self.reopen_err)
        if sub[:2] == ["issue", "comment"]:
            return subprocess.CompletedProcess(argv, self.comment_rc, "", self.comment_err)
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture()
def env(gl_home: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[FakeGitHub, Path]:
    gh = FakeGitHub()
    monkeypatch.setattr(diag, "app_path", lambda: gl_home / "no-app.jsonl")
    monkeypatch.setattr(diag, "_leak", False)
    monkeypatch.setattr(diag, "_ver", OLD_SHA[:7])
    monkeypatch.setattr(diag, "find_gh", lambda: "gh")
    monkeypatch.setattr(bn, "ROOT", gl_home / "no-git-root")
    monkeypatch.setattr(bn, "make_fetcher", lambda: gh.fetch)
    monkeypatch.setattr(subprocess, "run", gh.gh_run)
    monkeypatch.setattr(er.time, "time", lambda: NOW)
    er.run({"op": "status"})
    return gh, gl_home


def _write_crash(ts: float, ver: str, err: str = "KeyError") -> None:
    rec = {
        "ts": ts, "v": ver, "comp": "adopt", "kind": "uncaught", "ok": False,
        "err": err, "msg_class": "other", "where": ["adopt.py:90:main", "adopt.py:42:rows"],
    }
    diag.path().parent.mkdir(parents=True, exist_ok=True)
    with open(diag.path(), "a") as fh:
        fh.write(json.dumps(rec) + "\n")


def test_parse_helpers_and_version_to_ref() -> None:
    assert bn.parse_github_url("https://github.com/cbarraford/greenlight/issues/42") == ("cbarraford/greenlight", "issue", 42)
    assert bn.parse_github_url("https://github.com/cbarraford/greenlight/pull/55") == ("cbarraford/greenlight", "pr", 55)
    assert bn.parse_github_url("https://example.com/issues/1") is None
    assert bn.parse_github_url(None) is None
    assert bn.version_to_ref("0.2.0") == "v0.2.0"
    assert bn.version_to_ref("v0.2.0") == "v0.2.0"
    assert bn.version_to_ref("main-1234-abcdef0") == "abcdef0"
    assert bn.version_to_ref("0.2.0", commit=TARGET_SHA) == TARGET_SHA
    assert bn.version_to_ref("unknown") is None
    assert bn.version_to_ref("partial-abc1234") is None
    assert bn.parse_iso_ts("2026-12-28T17:26:28Z") is not None
    assert bn.parse_iso_ts("not-a-date") is None


def test_private_record_mode_0600_and_legacy_migration(env: tuple[FakeGitHub, Path]) -> None:
    _, home = env
    legacy = home / "diag" / "bug-reports.json"
    legacy.write_text(json.dumps({
        "since": NOW - 100, "versions": [OLD_SHA[:7]], "auto": [],
        "done": {"gle-legacyabcdef": {"v": OLD_SHA[:7], "at": NOW - 50, "url": f"https://github.com/{diag.REPO}/issues/77"}},
    }))
    store = bn.load_store(NOW)
    rec = bn.find_record(store, sig="gle-legacyabcdef")
    assert rec is not None and rec["issue_number"] == 77 and rec["reacted"] is False and rec["hit_count"] == 1
    mode = stat.S_IMODE(bn.records_path().stat().st_mode)
    assert mode == 0o600
    # Second load is idempotent
    assert len(bn.load_store(NOW)["records"]) == 1


def test_detected_error_manual_report_and_form_recording(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    gh, _ = env
    # 1. Detected error filed via error_reports
    _write_crash(NOW + 10, OLD_SHA[:7])
    pending = er.run({"op": "status"})["pending"]
    assert pending is not None
    filed = er.run({"op": "file", "id": pending["id"], "upto": pending["upto"]})
    assert filed["filed"] is True and filed["url"].endswith("/issues/42")
    store = bn.load_store(NOW)
    rec = bn.find_record(store, sig=pending["id"])
    assert rec is not None and rec["issue_number"] == 42 and rec["source"] == "detected_filed"

    # 2. Manual report filed via diag.report(--execute)
    res = diag.report("Sidebar goes blank", "Steps to reproduce", execute=True, diagnostics=False)
    assert res["filed"] is True
    store = bn.load_store(NOW)
    assert any(r["title"] == "Sidebar goes blank" and r["source"] == "manual_filed" for r in store["records"])

    # 3. Manual report opened in GitHub form (record_form op) and later matched on GitHub
    out = er.run({"op": "record_form", "title": "Terminal flickers on resize", "repo": diag.REPO, "version": OLD_SHA[:7]})
    assert out["ok"] is True
    gh.set(f"repos/{diag.REPO}/issues?state=all&sort=created&direction=desc&per_page=30", [
        {"number": 99, "title": "Terminal flickers on resize", "html_url": f"https://github.com/{diag.REPO}/issues/99",
         "created_at": "2027-01-15T08:00:30Z"},
    ])
    gh.set(f"repos/{diag.REPO}/issues/99", {"number": 99, "state": "open", "title": "Terminal flickers on resize",
                                            "html_url": f"https://github.com/{diag.REPO}/issues/99"})
    store = bn.load_store(NOW)
    form_rec = next(r for r in store["records"] if r["source"] == "manual_form")
    form_rec["hit_at"] = bn.parse_iso_ts("2027-01-15T08:00:00Z")
    form_rec["checked_at"] = 0.0
    assert bn.sync_records(store, now=form_rec["hit_at"] + 60, ttl=0, fetch=gh.fetch) is True
    assert form_rec["issue_number"] == 99 and form_rec["status"] == "open"

    # 4. Detected error opened via pre-filled GitHub form (skip + form=True) and matched by signature
    _write_crash(NOW + 20, OLD_SHA[:7], err="ValueError")
    pending2 = er.run({"op": "status"})["pending"]
    assert pending2 is not None and pending2["err"] == "ValueError"
    assert er.run({"op": "skip", "id": pending2["id"], "upto": pending2["upto"], "form": True})["ok"] is True
    store = bn.load_store(NOW)
    rec2 = bn.find_record(store, sig=pending2["id"])
    assert rec2 is not None and rec2["status"] == "pending_form" and rec2["source"] == "detected_form"
    q = f"%22{pending2['id']}%22%20repo%3A{diag.REPO.replace('/', '%2F')}%20is%3Aissue"
    gh.set(f"search/issues?q={q}&per_page=5", {"items": [
        {"number": 105, "body": f"Error signature: `{pending2['id']}`", "html_url": f"https://github.com/{diag.REPO}/issues/105"},
    ]})
    gh.set(f"repos/{diag.REPO}/issues/105", {"number": 105, "state": "open", "title": pending2["title"],
                                             "html_url": f"https://github.com/{diag.REPO}/issues/105"})
    assert bn.sync_records(store, now=NOW + 4000, ttl=0, fetch=gh.fetch) is True
    assert rec2["issue_number"] == 105 and rec2["status"] == "open"

    # 5. Unsubmitted form expires after 7 days
    bn.record_form(store, title="Never submitted", repo=diag.REPO, hit_v=OLD_SHA[:7], now=NOW)
    never = next(r for r in store["records"] if r["title"] == "Never submitted")
    bn.sync_records(store, now=NOW + bn.FORM_EXPIRE_SECS + 10, ttl=0, fetch=gh.fetch)
    assert never["status"] == "unsubmitted"


def test_merged_fix_only_announced_when_included_in_update_and_only_once(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store = bn.load_store(NOW)
    bn.record_bug(store, title="KeyError in adopt.py:rows", url=f"https://github.com/{diag.REPO}/issues/42",
                  sig="gle-abcdefghijkl", hit_v=OLD_SHA[:7], now=NOW)
    gh.set(f"repos/{diag.REPO}/issues/42", {
        "number": 42, "state": "closed", "state_reason": "completed",
        "title": "KeyError in adopt.py:rows", "html_url": f"https://github.com/{diag.REPO}/issues/42",
    })
    gh.set(f"repos/{diag.REPO}/issues/42/timeline?per_page=100", [
        {"event": "cross-referenced", "source": {"issue": {
            "number": 55, "body": "Closes #42\nFix adopt crash",
            "pull_request": {"merged_at": "2026-12-28T17:26:28Z"},
            "repository": {"full_name": diag.REPO},
        }}},
        {"event": "closed", "created_at": "2026-12-28T17:26:30Z", "commit_id": None},
    ])
    gh.set(f"repos/{diag.REPO}/pulls/55", {
        "number": 55, "merged": True, "merge_commit_sha": FIX_SHA,
        "merged_at": "2026-12-28T17:26:28Z", "title": "Fix KeyError in adopt",
        "html_url": f"https://github.com/{diag.REPO}/pull/55",
    })

    # Merged on main, NOT included in offered build (behind) -> say NOTHING
    gh.set(f"repos/{diag.REPO}/compare/{FIX_SHA}...{OLD_SHA[:7]}", {"status": "behind"})
    gh.set(f"repos/{diag.REPO}/compare/{FIX_SHA}...v0.2.0", {"status": "behind"})
    fixes, _ = bn.fixes_for_update(store, target_version="0.2.0", current_version=OLD_SHA[:7], now=NOW + 4000, fetch=gh.fetch)
    assert fixes == []

    # Merged AND included in v0.3.0 (ahead) -> announced in update prompt
    gh.set(f"repos/{diag.REPO}/compare/{FIX_SHA}...{TARGET_SHA}", {"status": "ahead"})
    fixes, _ = bn.fixes_for_update(
        store, target_version="0.3.0", target_commit=TARGET_SHA, target_build=1234,
        current_version=OLD_SHA[:7], now=NOW + 4100, fetch=gh.fetch,
    )
    assert len(fixes) == 1
    assert fixes[0]["issue_number"] == 42 and fixes[0]["pr_number"] == 55
    assert bn.find_record(store, sig="gle-abcdefghijkl")["fixed_in_version"] == "0.3.0"
    assert bn.find_record(store, sig="gle-abcdefghijkl")["fixed_in_build"] == 1234

    # Acknowledge via update_prompt -> never announced again (neither in update nor installed)
    assert bn.ack_fixes(store, fixes[0]["record_ids"], version="0.3.0", via="update_prompt", now=NOW + 4200) == 1
    fixes2, _ = bn.fixes_for_update(store, target_version="0.3.0", target_commit=TARGET_SHA, current_version=OLD_SHA[:7], now=NOW + 4300, fetch=gh.fetch)
    assert fixes2 == []
    inst, _ = bn.installed_fixes(store, current_version=TARGET_SHA, now=NOW + 4400, fetch=gh.fetch)
    assert inst == []


def test_closed_without_fix_never_announced_and_duplicates_follow_canonical(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store = bn.load_store(NOW)
    # 1. Closed not_planned -> never announced
    bn.record_bug(store, title="Won't fix", url=f"https://github.com/{diag.REPO}/issues/10", hit_v=OLD_SHA[:7], now=NOW)
    gh.set(f"repos/{diag.REPO}/issues/10", {"number": 10, "state": "closed", "state_reason": "not_planned", "title": "Won't fix"})
    gh.set(f"repos/{diag.REPO}/issues/10/timeline?per_page=100", [{"event": "closed", "commit_id": None}])

    # 2. Closed completed with NO merged PR and NO closing commit -> never announced
    bn.record_bug(store, title="Cannot repro", url=f"https://github.com/{diag.REPO}/issues/11", hit_v=OLD_SHA[:7], now=NOW)
    gh.set(f"repos/{diag.REPO}/issues/11", {"number": 11, "state": "closed", "state_reason": "completed", "title": "Cannot repro"})
    gh.set(f"repos/{diag.REPO}/issues/11/timeline?per_page=100", [{"event": "commented", "body": "Closing, cannot repro"}, {"event": "closed", "commit_id": None}])

    # 3. Duplicate #12 -> #13 (which is fixed by direct closing commit FIX_SHA_2)
    bn.record_bug(store, title="Dup bug", url=f"https://github.com/{diag.REPO}/issues/12", sig="gle-dupbugabcdef", hit_v=OLD_SHA[:7], now=NOW)
    # User ALSO tracked #13 directly -> should deduplicate into ONE notice!
    bn.record_bug(store, title="Canonical bug", url=f"https://github.com/{diag.REPO}/issues/13", hit_v=OLD_SHA[:7], now=NOW)
    gh.set(f"repos/{diag.REPO}/issues/12", {"number": 12, "state": "closed", "state_reason": "duplicate", "title": "Dup bug"})
    gh.set(f"repos/{diag.REPO}/issues/12/timeline?per_page=100", [
        {"event": "commented", "body": "Duplicate of #13"},
        {"event": "closed", "commit_id": None},
    ])
    gh.set(f"repos/{diag.REPO}/issues/13", {"number": 13, "state": "closed", "state_reason": "completed", "title": "Canonical bug",
                                            "html_url": f"https://github.com/{diag.REPO}/issues/13"})
    gh.set(f"repos/{diag.REPO}/issues/13/timeline?per_page=100", [
        {"event": "closed", "commit_id": FIX_SHA_2, "created_at": "2026-12-28T17:00:00Z"},
    ])
    # 4. Duplicate cycle (#14 <-> #15) -> safely closed_unfixed, no infinite recursion
    bn.record_bug(store, title="Cycle", url=f"https://github.com/{diag.REPO}/issues/14", hit_v=OLD_SHA[:7], now=NOW)
    gh.set(f"repos/{diag.REPO}/issues/14", {"number": 14, "state": "closed", "state_reason": "duplicate"})
    gh.set(f"repos/{diag.REPO}/issues/14/timeline?per_page=100", [{"event": "marked_as_duplicate", "canonical_issue": {"number": 15}}])
    gh.set(f"repos/{diag.REPO}/issues/15", {"number": 15, "state": "closed", "state_reason": "duplicate"})
    gh.set(f"repos/{diag.REPO}/issues/15/timeline?per_page=100", [{"event": "marked_as_duplicate", "canonical_issue": {"number": 14}}])

    gh.set(f"repos/{diag.REPO}/compare/{FIX_SHA_2}...{TARGET_SHA}", {"status": "ahead"})
    gh.set(f"repos/{diag.REPO}/compare/{FIX_SHA_2}...{OLD_SHA[:7]}", {"status": "behind"})

    notices, _ = bn.installed_fixes(store, current_version=TARGET_SHA, now=NOW + 4000, fetch=gh.fetch)
    assert len(notices) == 1
    assert notices[0]["issue_number"] == 13
    assert set(notices[0]["record_ids"]) == {"gle-dupbugabcdef", f"issue:{diag.REPO}#13"}
    assert bn.find_record(store, issue_number=10)["status"] == "closed_unfixed"
    assert bn.find_record(store, issue_number=11)["status"] == "closed_unfixed"
    assert bn.find_record(store, issue_number=14)["status"] == "closed_unfixed"

    # Acking marks BOTH sibling records announced
    assert bn.ack_fixes(store, [notices[0]["id"]], version=TARGET_SHA, via="installed", now=NOW + 4100) == 2
    assert bn.installed_fixes(store, current_version=TARGET_SHA, now=NOW + 4200, fetch=gh.fetch)[0] == []


def test_direct_pr_tracking(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store = bn.load_store(NOW)
    bn.record_bug(store, title="Known PR fix", url=f"https://github.com/{diag.REPO}/pull/88",
                  source="known_pr", hit_v=OLD_SHA[:7], now=NOW)
    gh.set(f"repos/{diag.REPO}/pulls/88", {
        "number": 88, "state": "closed", "merged": True, "merge_commit_sha": FIX_SHA,
        "merged_at": "2026-12-28T17:00:00Z", "title": "Fix thing", "html_url": f"https://github.com/{diag.REPO}/pull/88",
    })
    gh.set(f"repos/{diag.REPO}/compare/{FIX_SHA}...{TARGET_SHA}", {"status": "identical"})
    gh.set(f"repos/{diag.REPO}/compare/{FIX_SHA}...{OLD_SHA[:7]}", {"status": "behind"})
    notices, _ = bn.installed_fixes(store, current_version=TARGET_SHA, now=NOW + 4000, fetch=gh.fetch)
    assert len(notices) == 1 and notices[0]["pr_number"] == 88


def test_recurrence_on_fixed_build_asks_to_reopen_and_never_auto_posts(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    gh, _ = env
    # User hit crash on OLD_SHA, filed #42
    _write_crash(NOW + 10, OLD_SHA[:7])
    pending = er.run({"op": "status"})["pending"]
    assert pending is not None
    sig = pending["id"]
    er.run({"op": "file", "id": sig, "upto": pending["upto"]})

    # Fix #42 in FIX_SHA, now user updates to TARGET_SHA (which includes FIX_SHA)
    store = bn.load_store(NOW)
    rec = bn.find_record(store, sig=sig)
    assert rec is not None
    rec.update(status="fixed", fix_commit=FIX_SHA, fixed_at=NOW + 100, canonical_number=42,
               canonical_url=f"https://github.com/{diag.REPO}/issues/42", announced_at=NOW + 150)
    bn.save_store(store)

    monkeypatch.setattr(diag, "_ver", TARGET_SHA[:7])
    gh.set(f"repos/{diag.REPO}/compare/{FIX_SHA}...{TARGET_SHA[:7]}", {"status": "ahead"})

    # Same error happens AGAIN on TARGET_SHA (even within the same day)
    _write_crash(NOW + 200, TARGET_SHA[:7])
    st = er.run({"op": "status", "auto_since": NOW})
    assert st["pending"] is None  # suppressed from pending so auto mode can NEVER file a duplicate
    assert st["reopen"] is not None
    reopen = st["reopen"]
    assert reopen["id"] == sig and reopen["issue_number"] == 42
    assert sig in reopen["comment"] and TARGET_SHA[:7] in reopen["comment"] and FIX_SHA[:12] in reopen["comment"]
    assert not any(c[0][:2] == ["issue", "reopen"] for c in gh.gh_calls)

    # Rejects if shown text doesn't match exact comment
    bad = er.run({"op": "reopen", "id": sig, "upto": reopen["upto"], "shown": "tampered"})
    assert bad["ok"] is False

    # Rejects if privacy gate hits something
    (diag.home() / "leak.re").write_text("adopt\n")
    monkeypatch.setattr(diag, "_leak", None)
    blocked = er.run({"op": "reopen", "id": sig, "upto": reopen["upto"], "shown": reopen["comment"]})
    assert blocked["ok"] is False and blocked["blocked"] is True
    (diag.home() / "leak.re").unlink()
    monkeypatch.setattr(diag, "_leak", False)

    # Without gh signed in -> returns form fallback with exact comment, posts nothing
    gh.signed_in = False
    form_res = er.run({"op": "reopen", "id": sig, "upto": reopen["upto"], "shown": reopen["comment"]})
    assert form_res["ok"] is True and form_res["reopened"] is False and form_res["form"] is True
    assert form_res["comment"] == reopen["comment"]

    # 403 permission error on reopen -> falls back to gh issue comment
    gh.signed_in = True
    gh.reopen_rc, gh.reopen_err = 1, "HTTP 403: Must have admin rights"
    cmt_res = er.run({"op": "reopen", "id": sig, "upto": reopen["upto"], "shown": reopen["comment"]})
    assert cmt_res["ok"] is True and cmt_res["reopened"] is False and cmt_res["commented"] is True

    # Reset back to fixed and test full reopen success
    store = bn.load_store(NOW)
    rec = bn.find_record(store, sig=sig)
    assert rec is not None
    rec.update(status="fixed", fix_commit=FIX_SHA, fixed_at=NOW + 100, reopened_at=None, reopen_dismissed_v=None)
    bn.save_store(store)
    gh.reopen_rc, gh.reopen_err = 0, ""
    ok_res = er.run({"op": "reopen", "id": sig, "upto": reopen["upto"], "shown": reopen["comment"]})
    assert ok_res["ok"] is True and ok_res["reopened"] is True
    rec_after = bn.find_record(bn.load_store(NOW), sig=sig)
    assert rec_after is not None and rec_after["status"] == "open" and rec_after["fix_commit"] is None and rec_after["announced_at"] is None


def test_reopen_skip_and_notices_op_and_cli(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    gh, _ = env
    _write_crash(NOW + 10, OLD_SHA[:7])
    p = er.run({"op": "status"})["pending"]
    assert p is not None
    sig = p["id"]
    er.run({"op": "file", "id": sig, "upto": p["upto"]})

    store = bn.load_store(NOW)
    rec = bn.find_record(store, sig=sig)
    assert rec is not None
    rec.update(status="fixed", fix_commit=FIX_SHA, fixed_at=NOW + 50, canonical_number=42,
               canonical_url=f"https://github.com/{diag.REPO}/issues/42")
    bn.save_store(store)

    monkeypatch.setattr(diag, "_ver", TARGET_SHA[:7])
    gh.set(f"repos/{diag.REPO}/compare/{FIX_SHA}...{TARGET_SHA[:7]}", {"status": "ahead"})
    gh.set(f"repos/{diag.REPO}/compare/{FIX_SHA}...{OLD_SHA[:7]}", {"status": "behind"})

    # notices op (used in manual mode) returns installed fixed_notices without pending
    n_res = er.run({"op": "notices"})
    assert n_res["ok"] is True and len(n_res["fixed_notices"]) == 1 and "pending" not in n_res
    assert er.run({"op": "ack_fixes", "ids": [sig], "via": "installed"})["acked"] == 1
    assert er.run({"op": "notices"})["fixed_notices"] == []

    # Recur -> reopen_skip suppresses for this version
    _write_crash(NOW + 100, TARGET_SHA[:7])
    assert er.run({"op": "notices"})["reopen"] is not None
    assert er.run({"op": "reopen_skip", "id": sig, "version": TARGET_SHA[:7]})["ok"] is True
    assert er.run({"op": "notices"})["reopen"] is None

    # CLI diag.py bug supports tracked & fixes_for_update
    monkeypatch.setattr(er.sys, "stdin", io.StringIO('{"op": "tracked"}'))
    diag.main(["bug"])
    cli = json.loads(capsys.readouterr().out)
    assert cli["ok"] is True and len(cli["records"]) == 1


def test_real_local_git_ancestor_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When running from a git checkout, commit_in_ref uses local git merge-base --is-ancestor with zero network calls."""
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / "a.txt").write_text("one\n")
    git("add", "a.txt")
    git("commit", "-q", "-m", "first")
    c1 = git("rev-parse", "HEAD")
    (repo / "a.txt").write_text("two\n")
    git("commit", "-q", "-am", "second")
    c2 = git("rev-parse", "HEAD")

    monkeypatch.setattr(bn, "ROOT", repo)
    called: list[str] = []
    assert bn.commit_in_ref(diag.REPO, c1, c2, fetch=lambda ep: called.append(ep)) is True
    assert bn.commit_in_ref(diag.REPO, c2, c1, fetch=lambda ep: called.append(ep)) is False
    assert bn.current_ref() == c2.lower()
    assert called == []


def test_urllib_fallback_fetcher_when_gh_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag, "find_gh", lambda: None)

    class Resp:
        status = 200

        def __enter__(self) -> Resp:
            return self

        def __exit__(self, *_: Any) -> None:
            pass

        def read(self) -> bytes:
            return b'{"state": "open"}'

    monkeypatch.setattr(bn.urllib.request, "urlopen", lambda req, timeout=15: Resp())
    fetch = bn.make_fetcher()
    assert fetch("repos/x/y/issues/1") == {"state": "open"}

    def boom(req: Any, timeout: int = 15) -> Any:
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(bn.urllib.request, "urlopen", boom)
    assert fetch("repos/x/y/issues/1") is None
