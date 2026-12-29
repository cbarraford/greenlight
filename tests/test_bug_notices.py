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
ISSUES = f"https://github.com/{diag.REPO}/issues"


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
    monkeypatch.setattr(bn, "make_fetcher", lambda budget=None: gh.fetch)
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


def _decline(pending: dict[str, Any], **kw: Any) -> dict[str, Any]:
    """The popover's Skip button: you don't report this error. It is a request to the app; no test is skipped."""
    return er.run({"op": "skip", "id": pending["id"], "upto": pending["upto"], **kw})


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

    # 4. Detected error opened via pre-filled GitHub form (declined here, form=True) and matched by signature
    _write_crash(NOW + 20, OLD_SHA[:7], err="ValueError")
    pending2 = er.run({"op": "status"})["pending"]
    assert pending2 is not None and pending2["err"] == "ValueError"
    assert _decline(pending2, form=True)["ok"] is True
    store = bn.load_store(NOW)
    rec2 = bn.find_record(store, sig=pending2["id"])
    assert rec2 is not None and rec2["status"] == "pending_form" and rec2["source"] == "detected_form"
    q = f"%22{pending2['id']}%22%20repo%3A{diag.REPO.replace('/', '%2F')}%20is%3Aissue"
    gh.set(f"search/issues?q={q}&per_page=20", {"items": [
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
        {"event": "commented", "body": "Duplicate of #13", "author_association": "OWNER"},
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
    gh.set(f"repos/{diag.REPO}/issues/14/timeline?per_page=100", [{"event": "commented", "body": "Duplicate of #15", "author_association": "MEMBER"}])
    gh.set(f"repos/{diag.REPO}/issues/15", {"number": 15, "state": "closed", "state_reason": "duplicate"})
    gh.set(f"repos/{diag.REPO}/issues/15/timeline?per_page=100", [{"event": "commented", "body": "Duplicate of #14", "author_association": "MEMBER"}])

    gh.set(f"repos/{diag.REPO}/compare/{FIX_SHA_2}...{TARGET_SHA}", {"status": "ahead"})
    gh.set(f"repos/{diag.REPO}/compare/{FIX_SHA_2}...{OLD_SHA[:7]}", {"status": "behind"})

    notices, _ = bn.installed_fixes(store, current_version=TARGET_SHA, now=NOW + 4000, fetch=gh.fetch)
    assert len(notices) == 1
    assert notices[0]["issue_number"] == 13
    assert set(notices[0]["record_ids"]) == {f"gle-dupbugabcdef@{FIX_SHA_2}", f"issue:{diag.REPO}#13@{FIX_SHA_2}"}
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
    assert rec_after is not None and rec_after["status"] == "open" and rec_after["fix_commit"] is None and not bn._told(rec_after)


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
    assert er.run({"op": "reopen_skip", "id": sig, "current_version": "0.9.0"})["ok"] is True  # what the app sends
    assert er.run({"op": "notices"})["reopen"] is None

    # The update prompt's question, through the CLI as the app asks it
    bn_store = bn.load_store(NOW)
    bn_store["records"][0].update(announced_at=None, announced_commits=[], last_hit_at=NOW)
    bn.save_store(bn_store)
    monkeypatch.setattr(diag, "_ver", OLD_SHA[:7])
    gh.set(f"repos/{diag.REPO}/compare/{FIX_SHA}...{TARGET_SHA}", {"status": "ahead"})
    ask = {"op": "fixes_for_update", "target_version": "0.3.0", "target_commit": TARGET_SHA, "target_build": 1234}
    monkeypatch.setattr(er.sys, "stdin", io.StringIO(json.dumps(ask)))
    diag.main(["bug"])
    cli = json.loads(capsys.readouterr().out)
    assert cli["ok"] is True and [f["issue_number"] for f in cli["fixes"]] == [42]
    assert bn.load_store(NOW)["records"][0]["fixed_in_build"] == 1234


def test_real_local_git_ancestor_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When running from a git checkout, the check uses local git merge-base --is-ancestor with zero network calls."""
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
    assert bn._check_commit_in_ref(diag.REPO, c1, c2, fetch=lambda ep: called.append(ep)) is True
    assert bn._check_commit_in_ref(diag.REPO, c2, c1, fetch=lambda ep: called.append(ep)) is False
    assert bn.current_ref() == c2.lower()
    assert called == []


def test_urllib_fallback_fetcher_when_gh_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag, "find_gh", lambda: None)
    monkeypatch.setattr(bn.diag, "event", lambda *a, **k: None)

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


# ---- what the reviews of #1224 found

def _fixed(gh: FakeGitHub, num: int, sha: str = FIX_SHA, pr: int = 55, merged: str = "2026-12-28T17:26:28Z", **issue: Any) -> None:
    """GitHub's side of an issue a merged PR closed, included in TARGET_SHA and not in OLD_SHA."""
    gh.set(f"repos/{diag.REPO}/issues/{num}", {"number": num, "state": "closed", "state_reason": "completed", "title": f"Bug {num}",
                                               "html_url": f"{ISSUES}/{num}", **issue})
    gh.set(f"repos/{diag.REPO}/issues/{num}/timeline?per_page=100", [
        {"event": "cross-referenced", "source": {"issue": {"number": pr, "body": f"Closes #{num}", "pull_request": {"merged_at": merged},
                                                           "repository": {"full_name": diag.REPO}}}},
        {"event": "closed", "created_at": merged, "commit_id": None}])
    gh.set(f"repos/{diag.REPO}/pulls/{pr}", {"number": pr, "merged": True, "merge_commit_sha": sha, "merged_at": merged})
    for at, st in ((TARGET_SHA, "ahead"), (TARGET_SHA[:7], "ahead"), (OLD_SHA[:7], "behind")):
        gh.set(f"repos/{diag.REPO}/compare/{sha}...{at}", {"status": st})


def _tracked(num: int, **kw: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    store = bn.load_store(NOW)
    return store, bn.record_bug(store, title=f"Bug {num}", url=f"{ISSUES}/{num}", hit_v=OLD_SHA[:7], now=NOW, **kw)


def _page_error(ts: float, build: str) -> dict[str, Any]:
    return {"ts": ts, "v": build, "comp": "app", "kind": "js_error", "page": "dashboard", "name": "TypeError", "line": 7}


def test_an_unanswered_request_decides_nothing_and_is_asked_again(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store, rec = _tracked(42)
    _fixed(gh, 42)
    pull = gh.routes.pop(f"repos/{diag.REPO}/pulls/55")
    bn.sync_records(store, now=NOW, ttl=0, fetch=gh.fetch)
    assert rec["status"] == "open" and rec["checked_at"] == NOW
    asked = len(gh.calls)
    bn.sync_records(store, now=NOW + 5, fetch=gh.fetch)
    assert len(gh.calls) == asked, "not on every poll"
    gh.set(f"repos/{diag.REPO}/pulls/55", pull)
    bn.sync_records(store, now=NOW + bn.SYNC_TTL, fetch=gh.fetch)
    assert rec["status"] == "fixed" and rec["fix_commit"] == FIX_SHA


def test_a_long_timeline_is_read_to_its_end(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store, rec = _tracked(42)
    _fixed(gh, 42)
    first = f"repos/{diag.REPO}/issues/42/timeline?per_page=100"
    gh.set(first + "&page=2", gh.routes[first])
    gh.set(first, [{"event": "commented", "body": "same here"}] * 100)
    bn.sync_records(store, now=NOW, ttl=0, fetch=gh.fetch)
    assert rec["status"] == "fixed"


@pytest.mark.parametrize("reason,body,who,links,status,dup", [
    ("not_planned", "Duplicate of #13", "NONE", None, "closed_unfixed", None),
    ("not_planned", "Duplicate of #13", "OWNER", None, "fixed", 13),
    ("completed", "Duplicate of #99", "OWNER", None, "fixed", None),  # its own fix wins
    ("duplicate", "Closing as duplicate of [#13](https://github.com/cbarraford/greenlight/issues/13)", "MEMBER", None, "fixed", 13),
    ("duplicate", "/duplicate https://github.com/cbarraford/greenlight/issues/13", "MEMBER", None, "fixed", 13),
    ("duplicate", "Duplicate of https://github.com/other/repo/issues/13", "OWNER", None, "closed_unfixed", None),
    ("duplicate", "Duplicate of [#13](https://github.com/other/repo/issues/13)", "OWNER", None, "closed_unfixed", None),
    ("duplicate", "Duplicate of #" + "9" * 5000, "OWNER", None, "open", None),  # int() refuses it; so: of what?
    ("duplicate", "thanks", "OWNER", None, "open", None),
    ("duplicate", "thanks", "OWNER", {}, "closed_unfixed", None),  # GitHub knows of none
    ("duplicate", "thanks", "OWNER", {"duplicate": (diag.REPO, 13)}, "fixed", 13),
    ("duplicate", "thanks", "OWNER", {"duplicate": ("other/repo", 13)}, "closed_unfixed", None),
])
def test_what_counts_as_a_duplicate(env: tuple[FakeGitHub, Path], reason: str, body: str, who: str, links: Any, status: str, dup: int | None) -> None:
    gh, _ = env
    store, rec = _tracked(12)
    _fixed(gh, 13, sha=FIX_SHA_2, pr=56)
    _fixed(gh, 12, state_reason=reason)
    gh.routes[f"repos/{diag.REPO}/issues/12/timeline?per_page=100"].insert(0, {"event": "commented", "body": body, "author_association": who})
    gh.set(f"graphql:{diag.REPO}#12", links)
    bn.sync_records(store, now=NOW, ttl=0, fetch=gh.fetch)
    assert (rec["status"], rec["duplicate_of"]) == (status, dup)


def test_only_a_pr_that_closes_the_issue_is_its_fix(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store, rec = _tracked(42)
    _fixed(gh, 42)
    events = gh.routes[f"repos/{diag.REPO}/issues/42/timeline?per_page=100"]
    events[0]["source"]["issue"]["body"] = "Known limitation: #42 remains"
    bn.sync_records(store, now=NOW, ttl=0, fetch=gh.fetch)
    assert rec["status"] == "closed_unfixed"
    gh.set(f"graphql:{diag.REPO}#42", {"pr": (diag.REPO, 55)})  # GitHub itself says so
    bn.sync_records(store, now=NOW + bn.RECHECK_TTL, fetch=gh.fetch)
    assert rec["status"] == "fixed"


def test_a_fix_from_before_a_reopening_is_not_the_fix(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store, rec = _tracked(42)
    _fixed(gh, 42)
    gh.routes[f"repos/{diag.REPO}/issues/42/timeline?per_page=100"] += [
        {"event": "reopened", "created_at": "2026-12-29T00:00:00Z"}, {"event": "closed", "created_at": "2026-12-30T00:00:00Z", "commit_id": None}]
    bn.sync_records(store, now=NOW, ttl=0, fetch=gh.fetch)
    assert rec["status"] == "closed_unfixed"


def test_an_undone_fix_is_not_announced_and_the_real_one_is(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store, rec = _tracked(42)
    _fixed(gh, 42)
    ask = {"target_version": "0.3.0", "target_commit": TARGET_SHA, "current_version": OLD_SHA[:7], "fetch": gh.fetch}
    fixes, _ = bn.fixes_for_update(store, now=NOW + 100, **ask)
    assert len(fixes) == 1
    bn.ack_fixes(store, fixes[0]["record_ids"], now=NOW + 101)
    gh.set(f"repos/{diag.REPO}/issues/42", {"number": 42, "state": "open", "title": "Bug 42"})
    assert bn.fixes_for_update(store, now=NOW + 2 * 86400, **ask)[0] == [] and rec["status"] == "open"
    _fixed(gh, 42)  # closed again by the same PR: already told
    assert bn.fixes_for_update(store, now=NOW + 4 * 86400, **ask)[0] == [] and rec["status"] == "fixed"
    gh.set(f"repos/{diag.REPO}/issues/42", {"number": 42, "state": "open", "title": "Bug 42"})
    bn.sync_records(store, now=NOW + 6 * 86400, fetch=gh.fetch)
    _fixed(gh, 42, sha=FIX_SHA_2, pr=57)
    assert len(bn.fixes_for_update(store, now=NOW + 8 * 86400, **ask)[0]) == 1, "another fix is news"


def test_filing_again_follows_the_new_issue(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store, rec = _tracked(42, sig="gle-abcdefghijkl")
    rec.update(status="closed_unfixed", canonical_number=42, announced_at=NOW)
    again = bn.record_bug(store, title="Bug", url=f"{ISSUES}/43", sig="gle-abcdefghijkl", hit_v=OLD_SHA[:7], now=NOW + 5)
    assert again is rec and (rec["status"], rec["issue_number"], rec["canonical_number"], bn._told(rec)) == ("open", 43, None, False)
    _fixed(gh, 43)
    fixes, _ = bn.fixes_for_update(store, target_version="0.3.0", target_commit=TARGET_SHA, current_version=OLD_SHA[:7], now=NOW + 100, fetch=gh.fetch)
    assert [f["issue_number"] for f in fixes] == [43]
    # through GitHub's form: the new issue is the one with the higher number
    bn.record_form(store, title="Bug", sig="gle-abcdefghijkl", hit_v=OLD_SHA[:7], now=NOW + 200)
    assert rec["status"] == "pending_form" and rec["issue_number"] is None
    q = f"%22gle-abcdefghijkl%22%20repo%3A{diag.REPO.replace('/', '%2F')}%20is%3Aissue"
    gh.set(f"search/issues?q={q}&per_page=20", {"items": [{"number": n, "body": "gle-abcdefghijkl"} for n in (43, 60, 42)]})
    bn.sync_records(store, now=NOW + 200, fetch=gh.fetch)
    assert rec["issue_number"] == 60
    # another error that led to the same issue keeps its own record
    other = bn.record_bug(store, title="Other", url=f"{ISSUES}/60", sig="gle-otherotherot", now=NOW)
    assert other is not rec and rec["sig"] == "gle-abcdefghijkl"


def test_a_duplicate_found_after_the_acknowledgment_is_not_announced_again(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store, _rec = _tracked(13)
    bn.record_bug(store, title="Dup", url=f"{ISSUES}/12", hit_v=OLD_SHA[:7], now=NOW)
    _fixed(gh, 13)
    gh.set(f"repos/{diag.REPO}/issues/12", {"number": 12, "state": "open", "title": "Dup"})
    first, _ = bn.installed_fixes(store, current_version=TARGET_SHA, now=NOW + 4000, fetch=gh.fetch)
    bn.ack_fixes(store, first[0]["record_ids"], now=NOW + 4000)
    gh.set(f"repos/{diag.REPO}/issues/12", {"number": 12, "state": "closed", "state_reason": "duplicate"})
    gh.set(f"repos/{diag.REPO}/issues/12/timeline?per_page=100", [{"event": "commented", "body": "Duplicate of #13", "author_association": "OWNER"}])
    assert bn.installed_fixes(store, current_version=TARGET_SHA, now=NOW + 9000, fetch=gh.fetch)[0] == []
    dup = bn.find_record(store, issue_number=12)
    assert dup is not None and dup["status"] == "fixed" and dup["canonical_number"] == 13


def test_an_error_that_is_only_seen_or_skipped_is_followed_too(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    gh, _ = env
    _write_crash(NOW + 10, OLD_SHA[:7])
    p = er.run({"op": "status"})["pending"]
    _decline(p)
    q = f"%22{p['id']}%22%20repo%3A{diag.REPO.replace('/', '%2F')}%20is%3Aissue"
    gh.set(f"search/issues?q={q}&per_page=20", {"items": [{"number": 42, "body": p["id"]}]})
    _fixed(gh, 42)
    monkeypatch.setattr(diag, "_ver", TARGET_SHA[:7])
    monkeypatch.setattr(er.time, "time", lambda: NOW + 4000)
    assert [f["issue_number"] for f in er.run({"op": "status"})["fixed_notices"]] == [42]
    # named in the update prompt, its acknowledgment still on the way: the footer keeps quiet
    assert "fixed_notices" not in er.run({"op": "status", "held_ids": [f"{p['id']}@{FIX_SHA}"]})


def _recur(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch) -> tuple[FakeGitHub, str]:
    """A crash filed as #42, fixed, not announced yet, and back two days later on a build with the fix."""
    gh, _ = env
    _write_crash(NOW + 10, OLD_SHA[:7])
    p = er.run({"op": "status"})["pending"]
    er.run({"op": "file", "id": p["id"], "upto": p["upto"]})
    _fixed(gh, 42)
    monkeypatch.setattr(diag, "_ver", TARGET_SHA[:7])
    monkeypatch.setattr(er.time, "time", lambda: NOW + 2 * 86400)
    _write_crash(NOW + 2 * 86400 - 5, TARGET_SHA[:7])
    return gh, p["id"]


def test_a_bug_that_came_back_is_never_called_fixed(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    _, sig = _recur(env, monkeypatch)
    st = er.run({"op": "status"})
    assert st["reopen"]["id"] == sig and st["pending"] is None and "fixed_notices" not in st
    monkeypatch.setattr(diag, "_ver", "abc1234")  # the checkout moved on before the click
    er.run({"op": "reopen_skip", "id": sig, "upto": st["reopen"]["upto"], "current_version": "0.9.0"})
    after = er.run({"op": "status"})
    assert "reopen" not in after and "fixed_notices" not in after and after["pending"] is None


@pytest.mark.parametrize("reopens", [True, False])
def test_reopening_comments_once_and_the_error_is_not_offered_as_new(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch, reopens: bool) -> None:
    gh, sig = _recur(env, monkeypatch)
    r = er.run({"op": "status"})["reopen"]
    assert er.run({"op": "reopen", "id": sig, "upto": r["upto"]})["ok"] is False, "nothing was shown, so nothing is posted"
    gh.reopen_rc = 0 if reopens else 1
    if reopens:
        gh.set(f"repos/{diag.REPO}/issues/42", {"number": 42, "state": "open", "title": "Bug 42"})
    out = er.run({"op": "reopen", "id": sig, "upto": r["upto"], "shown": r["comment"]})
    assert out["ok"] is True and out["reopened"] is reopens and out["commented"] is not reopens
    posts = [(argv, text) for argv, text in gh.gh_calls if argv[:1] == ["issue"] and argv[1] in ("comment", "reopen")]
    assert [a[1] for a, _ in posts] == ["comment", "reopen"] and posts[0][1] == r["comment"] and "--comment" not in posts[1][0]
    st = er.run({"op": "status", "auto_since": NOW - 1})
    assert st["pending"] is None and "reopen" not in st and "fixed_notices" not in st


def test_a_failed_comment_changes_nothing(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    gh, sig = _recur(env, monkeypatch)
    r = er.run({"op": "status"})["reopen"]
    gh.comment_rc, gh.comment_err = 1, "HTTP 502"
    assert er.run({"op": "reopen", "id": sig, "upto": r["upto"], "shown": r["comment"]})["ok"] is False
    assert not any(a[:2] == ["issue", "reopen"] for a, _ in gh.gh_calls)
    assert er.run({"op": "status"})["reopen"]["id"] == sig


def test_a_page_errors_build_number_is_only_this_apps_version(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    gh, _ = env
    old, new = {"current_version": "main-1000-bbbbbbb", "current_build": 1000}, {"current_version": "main-1100-aaaaaaa", "current_build": 1100}
    first = _page_error(NOW + 10, "1000")
    p = er.run({"op": "status", "app_events": [first], **old})["pending"]
    er.run({"op": "file", "id": p["id"], "upto": p["upto"], "app_events": [first], **old})
    assert bn.load_store(NOW)["records"][0]["hit_v"] == old["current_version"]
    _fixed(gh, 42)
    monkeypatch.setattr(er.time, "time", lambda: NOW + 2 * 86400)
    late = _page_error(NOW + 86400, "1000")  # after the merge, still on the old build
    st = er.run({"op": "status", "app_events": [first, late], **new})
    assert "reopen" not in st and st["pending"] is None and [f["issue_number"] for f in st["fixed_notices"]] == [42]
    back = _page_error(NOW + 86400 + 60, "1100")
    ask = {"app_events": [first, late, back], **new}
    st = er.run({"op": "status", **ask})
    assert st["reopen"]["id"] == p["id"] and "fixed_notices" not in st
    er.run({"op": "reopen_skip", "id": p["id"], "upto": st["reopen"]["upto"], **ask})
    assert "reopen" not in er.run({"op": "status", **ask})


def test_github_is_asked_with_no_lock_held_and_a_click_meanwhile_wins(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    gh, _ = env
    store, rec = _tracked(42)
    _fixed(gh, 42)
    bn.save_store(store)
    monkeypatch.setattr(diag, "_ver", TARGET_SHA[:7])
    clicked: list[int] = []

    def fetch(ep: str) -> Any:
        if not clicked:
            clicked.append(0)
            with bn.state_io.file_lock(bn.lock_path(), nonblock=True), bn.state_io.file_lock(er.state_path().with_suffix(".lock"), nonblock=True):
                mine = bn.load_store(NOW)
                bn.record_form(mine, title="Another", now=NOW)
                mine["records"][0].update(announced_at=NOW, announced_commits=["0" * 40])  # an acknowledgment
                bn.save_store(mine)
        return gh.fetch(ep)

    monkeypatch.setattr(bn, "make_fetcher", lambda budget=None: fetch)
    assert er.run({"op": "notices"})["fixed_notices"] == [], "what was worked out is out of date"
    after = bn.load_store(NOW)["records"]
    assert clicked and len(after) == 2 and after[0]["announced_commits"] == ["0" * 40] and after[0]["status"] == "open"
    assert [f["id"] for f in er.run({"op": "notices"})["fixed_notices"]] == [rec["id"]]


def test_the_fetcher_signs_in_lazily_and_stops_at_its_budget(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    gh, _ = env
    clock = [0.0]
    monkeypatch.setattr(bn, "make_fetcher", bn.Fetcher)
    monkeypatch.setattr(bn.time, "monotonic", lambda: clock[0])
    er.run({"op": "status"})
    assert gh.gh_calls == [], "nothing tracked, nothing asked"
    store = bn.load_store(NOW)
    for n in range(1, 6):
        bn.record_bug(store, title=f"Bug {n}", url=f"{ISSUES}/{n}", now=NOW)

    class Slow(bn.Fetcher):
        def __call__(self, ep: str) -> Any:
            clock[0] += 3
            return super().__call__(ep)

    api = Slow(budget=8)
    bn.sync_records(store, now=NOW, ttl=0, fetch=api)
    assert [bool(r["checked_at"]) for r in store["records"]] == [True, True, False, False, False], "half is kept for the builds"
    assert api("repos/x/y") is None and sum(a[:2] == ["auth", "status"] for a, _ in gh.gh_calls) == 1
    bn.sync_records(store, now=NOW + 1, ttl=1, fetch=gh.fetch)
    assert all(r["checked_at"] for r in store["records"]), "the rest get their turn"


def test_issue_links_come_from_graphql_when_signed_in(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    repo = {"nameWithOwner": diag.REPO}
    data = {"data": {"repository": {"issue": {"duplicateOf": {"number": 13, "repository": repo},
                                              "timelineItems": {"nodes": [{"closer": {"number": 55, "repository": repo}}]}}}}}
    gh.set("graphql", data)
    assert bn.Fetcher()(f"graphql:{diag.REPO}#12") == {"duplicate": (diag.REPO, 13), "pr": (diag.REPO, 55)}
    argv = gh.gh_calls[-1][0]
    assert argv[:2] == ["api", "graphql"] and f"o={diag.REPO.split('/')[0]}" in argv and "i=12" in argv
    data["data"]["repository"]["issue"].update(duplicateOf=None, timelineItems={"nodes": [{"closer": {"oid": FIX_SHA}}]})
    assert bn.Fetcher()(f"graphql:{diag.REPO}#12") == {"commit": FIX_SHA}
    data["data"]["repository"]["issue"] = None
    assert bn.Fetcher()(f"graphql:{diag.REPO}#12") is None
    gh.signed_in = False
    assert bn.Fetcher()(f"graphql:{diag.REPO}#12") is None


def test_a_report_with_no_gh_leaves_one_form_record(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag, "find_gh", lambda: None)
    assert diag.report("Sidebar goes blank", "Steps", execute=True, diagnostics=False)["filed"] is False
    er.run({"op": "record_form", "title": "Sidebar goes blank"})  # the app's own, as it opens the form
    recs = bn.load_store(NOW)["records"]
    assert [(r["title"], r["status"], r["source"]) for r in recs] == [("Sidebar goes blank", "pending_form", "manual_form")]


# ---- and what the second round found

def _asks(**kw: Any) -> dict[str, Any]:
    return {"op": "fixes_for_update", "target_version": "0.3.0", "target_commit": TARGET_SHA, "current_version": OLD_SHA[:7], **kw}


def test_another_windows_poll_does_not_empty_the_update_prompt(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    gh, _ = env
    store, _rec = _tracked(42)
    _fixed(gh, 42)
    bn.save_store(store)
    polled: list[Any] = []

    def fetch(ep: str) -> Any:
        if not polled:
            polled.append(0)
            polled.append(er.run({"op": "notices"}))
        return gh.fetch(ep)

    monkeypatch.setattr(bn, "make_fetcher", lambda budget=None: fetch)
    assert [f["issue_number"] for f in er.run(_asks())["fixes"]] == [42]
    rec = bn.load_store(NOW)["records"][0]
    assert polled[1]["ok"] and rec["status"] == "fixed" and rec["fix_commit"] == FIX_SHA


def test_an_unanswered_poll_does_not_undo_what_another_learned(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store, _rec = _tracked(42)
    _fixed(gh, 42)
    bn.save_store(store)

    def work(mine: dict[str, Any], _api: Any) -> None:
        bn.refresh(lambda s, _a: bn.sync_records(s, now=NOW, ttl=0, fetch=gh.fetch), budget=1, now=NOW)
        bn.sync_records(mine, now=NOW + 1, ttl=0, fetch=lambda ep: None)

    bn.refresh(work, budget=1, now=NOW)
    assert bn.load_store(NOW)["records"][0]["status"] == "fixed"


def test_many_open_bugs_leave_time_for_the_fix_already_known(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    gh, _ = env
    clock = [0.0]
    monkeypatch.setattr(bn.time, "monotonic", lambda: clock[0])
    store, _rec = _tracked(42)
    _fixed(gh, 42)
    bn.sync_records(store, now=NOW, ttl=0, fetch=gh.fetch)
    for n in range(100, 160):
        bn.record_bug(store, title=f"Bug {n}", url=f"{ISSUES}/{n}", now=NOW)
    bn.save_store(store)

    class Slow(bn.Fetcher):
        def __call__(self, ep: str) -> Any:
            clock[0] += 0.4
            return super().__call__(ep)

    monkeypatch.setattr(bn, "make_fetcher", Slow)
    assert [f["issue_number"] for f in er.run(_asks())["fixes"]] == [42]
    assert clock[0] < bn.UPDATE_BUDGET


def test_the_sign_in_check_counts_against_the_budget(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    clock, waits = [0.0], []
    monkeypatch.setattr(bn.time, "monotonic", lambda: clock[0])

    def slow(gh: str, *args: str, timeout: float, **_: Any) -> Any:
        waits.append(timeout)
        clock[0] += timeout
        raise subprocess.TimeoutExpired("gh", timeout)

    monkeypatch.setattr(diag, "gh_run", slow)

    def hung(*_: Any, timeout: float, **__: Any) -> Any:
        waits.append(timeout)
        clock[0] += timeout
        raise TimeoutError

    monkeypatch.setattr(bn.urllib.request, "urlopen", hung)
    fetch = bn.Fetcher(8)
    assert fetch("repos/x/y") is None and waits == [4, 4], "one hung request leaves half the time"
    assert fetch("repos/x/z") is None and waits == [4, 4], "nothing is asked after the time is up"


def test_a_form_waits_for_its_own_issue_not_the_old_one(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    sig = "gle-abcdefghijkl"
    store, rec = _tracked(42, sig=sig)
    _fixed(gh, 42)
    first, _ = bn.installed_fixes(store, current_version=TARGET_SHA, now=NOW + 4000, fetch=gh.fetch)
    bn.ack_fixes(store, first[0]["record_ids"], now=NOW + 4000)
    q = f"%22{sig}%22%20repo%3A{diag.REPO.replace('/', '%2F')}%20is%3Aissue"
    old = {"number": 42, "body": sig}
    gh.set(f"search/issues?q={q}&per_page=20", {"items": [old]})
    bn.record_form(store, title="Bug", sig=sig, hit_v=OLD_SHA[:7], now=NOW + 5000)
    bn.sync_records(store, now=NOW + 5060, ttl=0, fetch=gh.fetch)
    assert rec["status"] == "pending_form" and rec["issue_number"] is None
    never = json.loads(json.dumps(store))  # the form that is never sent: back to #42, whose fix isn't news
    assert bn.installed_fixes(never, current_version=TARGET_SHA, now=NOW + 5000 + 9 * 86400, fetch=gh.fetch)[0] == []
    assert (never["records"][0]["issue_number"], never["records"][0]["status"]) == (42, "fixed")
    gh.set(f"search/issues?q={q}&per_page=20", {"items": [old, {"number": 60, "body": sig}]})
    _fixed(gh, 60, sha=FIX_SHA_2, pr=61)
    assert [f["issue_number"] for f in bn.installed_fixes(store, current_version=TARGET_SHA, now=NOW + 9000, fetch=gh.fetch)[0]] == [60]


def test_a_second_fix_that_fails_too_is_not_called_fixed(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    _, _sig = _recur(env, monkeypatch)
    store = bn.load_store(NOW)
    store["records"][0].update(announced_at=NOW, announced_commits=[FIX_SHA_2])  # the first fix, told and undone
    bn.save_store(store)
    st = er.run({"op": "status"})
    assert st["reopen"]["issue_number"] == 42 and "fixed_notices" not in st


def test_a_late_acknowledgment_is_for_the_fix_it_named(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store, rec = _tracked(42)
    _fixed(gh, 42)
    ask = {"target_version": "0.3.0", "target_commit": TARGET_SHA, "current_version": OLD_SHA[:7], "fetch": gh.fetch}
    shown = bn.fixes_for_update(store, now=NOW + 100, **ask)[0][0]["record_ids"]
    gh.set(f"repos/{diag.REPO}/issues/42", {"number": 42, "state": "open", "title": "Bug 42"})
    bn.sync_records(store, now=NOW + 4000, fetch=gh.fetch)
    assert bn.ack_fixes(store, shown, now=NOW + 4001) == 1 and FIX_SHA in rec["announced_commits"]
    _fixed(gh, 42, sha=FIX_SHA_2, pr=57)
    again = bn.fixes_for_update(store, now=NOW + 8000, **ask)[0]
    assert len(again) == 1
    bn.ack_fixes(store, shown, now=NOW + 8001)  # told again, as the first try's answer was lost
    assert len(bn.fixes_for_update(store, now=NOW + 8002, **ask)[0]) == 1
    bn.ack_fixes(store, again[0]["record_ids"], now=NOW + 8003)
    assert bn.fixes_for_update(store, now=NOW + 8004, **ask)[0] == []


def test_an_error_reported_weeks_later_or_only_in_a_pr_is_found(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store = bn.load_store(NOW)
    rec = bn.record_form(store, title="KeyError", sig="gle-abcdefghijkl", source="detected", hit_v=OLD_SHA[:7], now=NOW)
    q = f"search/issues?q=%22gle-abcdefghijkl%22%20repo%3A{diag.REPO.replace('/', '%2F')}%20is%3A"
    gh.set(q + "issue&per_page=20", {"items": []})
    merged = q.removesuffix("is%3A") + "is%3Apr%20is%3Amerged&per_page=20"
    gh.set(merged, {"items": []})  # one that is open, or was dropped for another, isn't among these
    bn.sync_records(store, now=NOW + 10 * 86400, fetch=gh.fetch)
    asked = len(gh.calls)
    bn.sync_records(store, now=NOW + 10 * 86400 + bn.SYNC_TTL, fetch=gh.fetch)
    assert rec["status"] == "pending_form" and len(gh.calls) == asked, "once a day by then"
    gh.set(merged, {"items": [{"number": 55, "body": "gle-abcdefghijkl"}]})
    _fixed(gh, 42)
    bn.sync_records(store, now=NOW + 12 * 86400, fetch=gh.fetch)
    assert (rec["pr_number"], rec["issue_number"], rec["status"], rec["fix_commit"]) == (55, None, "fixed", FIX_SHA)


def test_the_closing_commit_beats_a_later_pr_that_says_fixes(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store, rec = _tracked(42)
    _fixed(gh, 42)
    gh.routes[f"repos/{diag.REPO}/issues/42/timeline?per_page=100"][-1]["commit_id"] = FIX_SHA_2
    bn.sync_records(store, now=NOW, ttl=0, fetch=gh.fetch)
    assert rec["fix_commit"] == FIX_SHA_2


def test_hit_on_a_build_github_cannot_place_after_the_fix_is_not_announced(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store, rec = _tracked(42)
    _fixed(gh, 42)
    gh.routes.pop(f"repos/{diag.REPO}/compare/{FIX_SHA}...{OLD_SHA[:7]}")
    rec["last_hit_at"] = bn.parse_iso_ts("2027-01-20T00:00:00Z")
    assert bn.installed_fixes(store, current_version=TARGET_SHA, now=NOW + 9 * 86400, fetch=gh.fetch)[0] == []
    assert bn.fixes_for_update(store, target_version="0.3.0", target_commit=TARGET_SHA, now=NOW + 9 * 86400, fetch=gh.fetch)[0] == []
    rec["last_hit_at"] = bn.parse_iso_ts("2026-12-20T00:00:00Z")
    assert len(bn.installed_fixes(store, current_version=TARGET_SHA, now=NOW + 9 * 86400, fetch=gh.fetch)[0]) == 1


def test_a_form_does_not_expire_while_github_does_not_answer(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store = bn.load_store(NOW)
    rec = bn.record_form(store, title="Sidebar goes blank", now=NOW)
    bn.sync_records(store, now=NOW + 8 * 86400, fetch=gh.fetch)
    assert rec["status"] == "pending_form"
    gh.set(f"repos/{diag.REPO}/issues?state=all&sort=created&direction=desc&per_page=30", [])
    bn.sync_records(store, now=NOW + 10 * 86400, fetch=gh.fetch)
    assert rec["status"] == "unsubmitted"


def test_a_truncated_response_is_no_answer(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    def cut(*_: Any, **__: Any) -> Any:
        raise bn.http.client.IncompleteRead(b"{")

    monkeypatch.setattr(diag, "find_gh", lambda: None)
    monkeypatch.setattr(bn.urllib.request, "urlopen", cut)
    assert bn.Fetcher()("repos/x/y") is None


def test_reporting_the_same_issue_again_does_not_announce_its_fix_again(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store, rec = _tracked(42)
    _fixed(gh, 42)
    first, _ = bn.installed_fixes(store, current_version=TARGET_SHA, now=NOW + 4000, fetch=gh.fetch)
    bn.ack_fixes(store, first[0]["record_ids"], now=NOW + 4000)
    assert bn.record_bug(store, title="Bug", url=f"{ISSUES}/42", hit_v=OLD_SHA[:7], now=NOW + 4001) is rec
    assert rec["status"] == "open"
    assert bn.installed_fixes(store, current_version=TARGET_SHA, now=NOW + 9000, fetch=gh.fetch)[0] == [] and rec["status"] == "fixed"


def test_the_timeline_is_not_read_when_github_already_said_what_closed_it(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store, rec = _tracked(42)
    _fixed(gh, 42, closed_at="2026-12-28T17:26:28Z")
    for links in ({"pr": (diag.REPO, 55)}, {"commit": FIX_SHA}):
        gh.set(f"graphql:{diag.REPO}#42", links)
        rec["status"], gh.calls = "open", []
        bn.sync_records(store, now=NOW, ttl=0, fetch=gh.fetch)
        assert rec["status"] == "fixed" and rec["fix_commit"] == FIX_SHA and rec["fixed_at"] and not any("timeline" in c for c in gh.calls)


def test_a_bug_known_only_by_its_pr_is_reported_anew_when_it_comes_back(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    gh, _ = env
    _write_crash(NOW + 10, OLD_SHA[:7])
    sig = er.run({"op": "status"})["pending"]["id"]
    store = bn.load_store(NOW)
    rec = bn.record_form(store, title="KeyError", sig=sig, source="detected", hit_v=OLD_SHA[:7], now=NOW)
    rec.update(status="fixed", pr_number=55, canonical_number=55, fix_commit=FIX_SHA, fixed_at=NOW + 100, checked_at=NOW)
    bn.save_store(store)
    monkeypatch.setattr(diag, "_ver", TARGET_SHA[:7])
    gh.set(f"repos/{diag.REPO}/compare/{FIX_SHA}...{TARGET_SHA[:7]}", {"status": "ahead"})
    _write_crash(NOW + 200, TARGET_SHA[:7])
    st = er.run({"op": "status", "current_version": TARGET_SHA[:7]})
    assert st.get("reopen") is None and st["pending"]["id"] == sig, "a merged PR can't be reopened"
    assert not st.get("fixed_notices"), "it isn't fixed"
    _decline(st["pending"])
    assert not er.run({"op": "notices", "current_version": TARGET_SHA[:7]}).get("fixed_notices")


def test_an_unsent_form_goes_back_to_the_pr_that_fixed_it(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    sig = "gle-abcdefghijkl"
    _fixed(gh, 42)
    q = f"search/issues?q=%22{sig}%22%20repo%3A{diag.REPO.replace('/', '%2F')}%20is%3A"
    gh.set(q + "issue&per_page=20", {"items": []})
    gh.set(q + "pr%20is%3Amerged&per_page=20", {"items": [{"number": 55, "body": sig}]})
    store = bn.load_store(NOW)
    rec = bn.record_form(store, title="KeyError", sig=sig, source="detected", hit_v=OLD_SHA[:7], now=NOW)
    bn.sync_records(store, now=NOW, ttl=0, fetch=gh.fetch)
    assert rec["pr_number"] == 55
    bn.record_form(store, title="KeyError", sig=sig, source="detected_form", hit_v=OLD_SHA[:7], now=NOW + 10)
    assert rec["status"] == "pending_form" and rec["pr_number"] is None
    bn.sync_records(store, now=NOW + 91 * 86400, fetch=gh.fetch)
    assert (rec["pr_number"], rec["status"]) == (55, "fixed")


def test_a_form_sent_before_months_offline_is_still_found(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store = bn.load_store(NOW)
    rec = bn.record_form(store, title="Sidebar goes blank", sig="gle-abcdefghijkl", source="detected_form", now=NOW)
    q = f"search/issues?q=%22gle-abcdefghijkl%22%20repo%3A{diag.REPO.replace('/', '%2F')}%20is%3Aissue&per_page=20"
    gh.set(q, {"items": [{"number": 42, "body": "gle-abcdefghijkl"}]})
    bn.sync_records(store, now=NOW + 91 * 86400, fetch=gh.fetch)
    assert rec["issue_number"] == 42


def test_a_new_report_closed_as_a_duplicate_does_not_repeat_the_old_fix(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store, rec = _tracked(42, sig="gle-abcdefghijkl")
    _fixed(gh, 42)
    first, _ = bn.installed_fixes(store, current_version=TARGET_SHA, now=NOW + 4000, fetch=gh.fetch)
    bn.ack_fixes(store, first[0]["record_ids"], now=NOW + 4000)
    bn.record_bug(store, title="Bug", url=f"{ISSUES}/60", sig="gle-abcdefghijkl", hit_v=OLD_SHA[:7], now=NOW + 4001)
    gh.set(f"repos/{diag.REPO}/issues/60", {"number": 60, "state": "closed", "state_reason": "duplicate"})
    gh.set(f"graphql:{diag.REPO}#60", {"duplicate": (diag.REPO, 42)})
    assert bn.installed_fixes(store, current_version=TARGET_SHA, now=NOW + 9000, fetch=gh.fetch)[0] == []
    assert (rec["issue_number"], rec["status"], rec["fix_commit"]) == (60, "fixed", FIX_SHA)


def test_a_fix_found_meanwhile_does_not_take_the_old_ones_builds(env: tuple[FakeGitHub, Path]) -> None:
    store, rec = _tracked(42)
    rec.update(status="fixed", fix_commit=FIX_SHA)
    bn.save_store(store)

    def other(s: dict[str, Any], _f: Any) -> None:
        s["records"][0].update(fix_commit=FIX_SHA_2, in_versions={})

    def work(s: dict[str, Any], _f: Any) -> None:
        bn.refresh(other, budget=1, now=NOW)
        s["records"][0]["in_versions"] = {TARGET_SHA: True}

    _, moved = bn.refresh(work, budget=1, now=NOW)
    saved = bn.load_store(NOW)["records"][0]
    assert moved == {rec["id"]} and saved["fix_commit"] == FIX_SHA_2 and saved["in_versions"] == {}


def test_an_acknowledgment_naming_two_fixes_counts_once_for_the_one_here(env: tuple[FakeGitHub, Path]) -> None:
    store, rec = _tracked(42)
    rec.update(status="fixed", fix_commit=FIX_SHA)
    both = [f"{rec['id']}@{FIX_SHA}", f"{rec['id']}@{FIX_SHA_2}"]
    assert bn.ack_fixes(store, both, now=NOW + 1) == 1 and bn._told(rec)
    assert bn.ack_fixes(store, both, now=NOW + 2) == 0
    rec.update(status="open", fix_commit=None)  # opened again: a retried acknowledgment changes nothing
    assert bn.ack_fixes(store, both, now=NOW + 3) == 0 and rec["announced_at"] == NOW + 1


def test_both_fixes_acknowledged_while_the_issue_is_open_stay_told(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    for sha in (FIX_SHA, FIX_SHA_2):
        store, rec = _tracked(42, sig=f"gle-{sha[:12]}")
        assert bn.ack_fixes(store, [f"{rec['id']}@{FIX_SHA}", f"{rec['id']}@{FIX_SHA_2}"], now=NOW + 1) == 1
        _fixed(gh, 42, sha=sha)
        assert bn.installed_fixes(store, current_version=TARGET_SHA, now=NOW + 9000, fetch=gh.fetch)[0] == [] and rec["fix_commit"] == sha


def test_a_bug_reported_again_is_not_dropped_as_told(env: tuple[FakeGitHub, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bn, "MAX_RECORDS", 2)
    store, rec = _tracked(1)
    rec.update(status="fixed", fix_commit=FIX_SHA)
    bn.ack_fixes(store, [f"{rec['id']}@{FIX_SHA}"], now=NOW)
    for n, at in ((2, NOW + 1), (3, NOW + 2)):
        bn.record_bug(store, title=f"Bug {n}", url=f"{ISSUES}/{n}", now=at)
    bn.record_bug(store, title="Bug", url=f"{ISSUES}/1", now=NOW + 3)
    bn.save_store(store)
    assert [r["issue_number"] for r in bn.load_store(NOW)["records"]] == [3, 1]


def test_a_closing_pr_in_another_repo_does_not_hide_the_duplicate(env: tuple[FakeGitHub, Path]) -> None:
    gh, _ = env
    store, rec = _tracked(42)
    _fixed(gh, 13)
    gh.set(f"repos/{diag.REPO}/issues/42", {"number": 42, "state": "closed", "state_reason": "completed"})
    gh.set(f"graphql:{diag.REPO}#42", {"pr": ("other/repo", 99)})
    gh.set(f"repos/{diag.REPO}/issues/42/timeline?per_page=100", [{"event": "commented", "body": "Duplicate of #13", "author_association": "OWNER"}])
    bn.sync_records(store, now=NOW, ttl=0, fetch=gh.fetch)
    assert (rec["status"], rec["canonical_number"]) == ("fixed", 13)


def test_an_error_seen_late_is_dated_when_it_happened(env: tuple[FakeGitHub, Path]) -> None:
    _write_crash(NOW - 5000, OLD_SHA[:7])
    _write_crash(NOW - 4000, OLD_SHA[:7])
    s = er.load(NOW)
    s["since"] = NOW - 9000
    er.save(s)
    sig = er.run({"op": "status"})["pending"]["id"]
    rec = bn.find_record(bn.load_store(NOW), sig=sig)
    assert rec is not None and rec["last_hit_at"] == NOW - 4000
