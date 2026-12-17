"""Tests for promotion cases and demotion (issue #648): weekly kind x repo desk proposals with outcome evidence,
approve/not-yet/never persistence in autonomy.json, repo+risk-scoped auto-answering, and last-10 outcome demotion."""
from __future__ import annotations

import concurrent.futures
import contextlib
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import autonomy
import decisions
import diag
import greenlight
import orchestrate
from conftest import SCRIPTS

SCRIPT = SCRIPTS / "autonomy.py"
DAY = 86400
NOW = 1_800_000_000
KD_OPTS = ["mark ready", "keep draft"]
MS_OPTS = ["3.23", "hotfix"]


@pytest.fixture()
def promo_env(gl_home, monkeypatch):
    monkeypatch.setattr(autonomy, "decide", None)
    monkeypatch.setattr(autonomy, "MEMORY", gl_home / "MEMORY.md")
    monkeypatch.setattr(diag, "_leak", False)
    return gl_home


def _seed_decisions(
    kind: str,
    repo: str,
    n: int,
    *,
    options: list[str] = KD_OPTS,
    choice_idx: int = 1,
    agree: int | None = None,
    good_outcomes: int | None = None,
    bad_outcome: str = "restuck",
    unknown_outcomes: int = 0,
    unscored: bool = False,
    start_ts: int = NOW - 30 * DAY,
    prob: float = 0.99,
    id_prefix: str = "r",
    bad_first: bool = False,
    answer_via: str = "inbox",
) -> None:
    """Append `n` answered decisions with proposals and outcomes to decisions.jsonl."""
    agree = n if agree is None else agree
    good_outcomes = n if good_outcomes is None else good_outcomes
    other_idx = 0 if choice_idx != 0 else 1
    recs: list[dict] = []
    for i in range(n):
        ts = start_ts + i * 60
        agreed = (i >= n - agree) if bad_first else (i < agree)
        picked = choice_idx if agreed else other_idx
        rec: dict = {
            "id": f"{id_prefix}-{i}",
            "ts": ts,
            "via": "ping",
            "key": f"ws-{id_prefix}-{i}",
            "kind": kind,
            "question": f"{kind} question {i}?",
            "options": list(options),
            "workspace": f"ws-{id_prefix}-{i}",
            "repo": repo,
            "step": "ready" if kind == "keep-draft" else kind,
            "answer": options[picked],
            "answered": ts + 10,
            "answer_via": answer_via,
            "choice": picked,
            "closed": None,
            "proposal": {
                "choice": options[choice_idx],
                "index": choice_idx,
                "prob": prob,
                "tier": 2,
                "provider": "history",
            },
        }
        if not unscored:
            if i < unknown_outcomes:
                rec["outcome"] = "unknown"
                rec["outcome_at"] = ts + DAY + 60
            else:
                known_idx = i - unknown_outcomes
                known_total = n - unknown_outcomes
                is_good = (known_idx >= known_total - good_outcomes) if bad_first else (known_idx < good_outcomes)
                rec["outcome"] = "advanced" if is_good else bad_outcome
                rec["outcome_at"] = ts + DAY + 60
        recs.append(rec)
    with decisions.book() as book:
        book.extend(recs)


def _outbox(home: Path) -> list[dict]:
    f = home / "outbox.jsonl"
    return [json.loads(line) for line in f.read_text().splitlines() if line.strip()] if f.exists() else []


def _reply(question: str, option: str) -> str:
    return f'(Replying to your question: "{question}")\n{option}'


def _cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, env=dict(os.environ))


def test_high_agreement_low_outcome_not_proposed(promo_env):
    # High agreement (20/20 = 100%) but low outcome rate (10/20 = 50%): must NOT be proposed
    _seed_decisions("keep-draft", "acme/low-out", 20, agree=20, good_outcomes=10, id_prefix="low")
    # High agreement (20/20) and 18/20 (90%) outcomes (below 95% bar): must NOT be proposed
    _seed_decisions("keep-draft", "acme/ninety", 20, agree=20, good_outcomes=18, id_prefix="ninety")
    # 19/20 overall (95%), but the 1 bad outcome is in the last 10 (9/10 = 90%): must NOT be proposed
    _seed_decisions("keep-draft", "acme/recent-dip", 20, agree=20, good_outcomes=19, bad_first=False, id_prefix="dip")
    # High agreement (20/20) with only 9 known outcomes (+ 11 unknown): not enough outcome evidence
    _seed_decisions("keep-draft", "acme/few-known", 20, agree=20, good_outcomes=9, unknown_outcomes=11, id_prefix="few")
    # High agreement (20/20) with zero scored outcomes: must NOT be proposed
    _seed_decisions("keep-draft", "acme/unscored", 20, agree=20, unscored=True, id_prefix="unsc")
    # Low agreement (10/20) with 20/20 good outcomes: must NOT be proposed
    _seed_decisions("keep-draft", "acme/low-agree", 20, agree=10, good_outcomes=20, id_prefix="la")
    # High agreement (20/20) and 19/20 outcomes with the 1 bad outcome BEFORE the last 10 (last 10 = 10/10): ELIGIBLE!
    _seed_decisions("keep-draft", "acme/eligible", 20, agree=20, good_outcomes=19, bad_first=True, id_prefix="ok")
    # Overall outcomes pass (29/30 = 96.7%) and last-10 pass (10/10), but auto-band outcomes fail (9/10 = 90%): NOT eligible!
    _seed_decisions("keep-draft", "acme/auto-bad", 10, agree=10, good_outcomes=9, bad_first=True,
                    prob=0.99, start_ts=NOW - 30 * DAY, id_prefix="ab-hi")
    _seed_decisions("keep-draft", "acme/auto-bad", 20, agree=20, good_outcomes=20,
                    prob=0.55, start_ts=NOW - 10 * DAY, id_prefix="ab-lo")

    cands = autonomy.promotion_candidates(now=NOW)
    assert [(c["kind"], c["repo"], c["risk"]) for c in cands] == [("keep-draft", "acme/eligible", "low")], cands
    assert (cands[0]["agree_right"], cands[0]["agree_n"]) == (20, 20)
    assert (cands[0]["outcome_good"], cands[0]["outcome_n"]) == (19, 20)


def test_mixed_risk_never_escalates_on_single_medium_agreement(promo_env):
    # 19/19 low-risk + 1/2 medium-risk: must NOT escalate to medium-risk; proposes only low-risk with exact 19/19 evidence
    _seed_decisions("keep-draft", "acme/mixed", 19, options=KD_OPTS, choice_idx=1, agree=19, good_outcomes=19,
                    start_ts=NOW - 20 * DAY, id_prefix="ml")
    _seed_decisions("keep-draft", "acme/mixed", 2, options=KD_OPTS, choice_idx=0, agree=1, good_outcomes=2,
                    start_ts=NOW - 10 * DAY, id_prefix="mm")

    cands = autonomy.promotion_candidates(now=NOW)
    assert len(cands) == 1
    assert (cands[0]["risk"], cands[0]["agree_right"], cands[0]["agree_n"]) == ("low", 19, 19), cands[0]

    # Once low-risk is promoted, that single medium-risk agreement still does NOT trigger a medium-risk upgrade
    autonomy.approve_promotion("keep-draft", "acme/mixed", "low", now=NOW - 5 * DAY)
    assert autonomy.promotion_candidates(now=NOW) == []

    # Rejected medium-risk proposals where the user actually carried out low-risk "keep draft" must NOT supply medium-risk outcomes
    _seed_decisions("keep-draft", "acme/rejected-med", 15, options=KD_OPTS, choice_idx=0, agree=15, unscored=True,
                    start_ts=NOW - 5 * DAY, id_prefix="rm-u")
    _seed_decisions("keep-draft", "acme/rejected-med", 10, options=KD_OPTS, choice_idx=0, agree=0, good_outcomes=10,
                    prob=0.55, start_ts=NOW - 20 * DAY, id_prefix="rm-d")
    assert not any(c["repo"] == "acme/rejected-med" for c in autonomy.promotion_candidates(now=NOW))


def test_human_gates_and_high_risk_never_proposed_or_promoted(promo_env):
    _seed_decisions("signoff", "acme/web", 20, options=["deployed", "not yet"], choice_idx=0, id_prefix="so")
    _seed_decisions("merge-held", "acme/web", 20, options=["merge", "hold"], choice_idx=0, id_prefix="mh")
    _seed_decisions("keep-draft", "acme/high", 20, options=["keep draft and merge", "mark ready"], choice_idx=0, id_prefix="hi")

    assert autonomy.promotion_candidates(now=NOW) == []
    for bad_kind, bad_risk in (("signoff", "low"), ("merge-held", "low"), ("keep-draft", "high")):
        with pytest.raises(ValueError):
            autonomy.approve_promotion(bad_kind, "acme/web", bad_risk)
    with pytest.raises(ValueError):
        autonomy.never_promote("signoff")

    # Even if hand-edited into autonomy.json, human gates and high risk are sanitized out and stay tier 3
    autonomy.save_settings({
        "auto": [],
        "gate": 0.35,
        "promotions": [
            {"kind": "signoff", "repo": "acme/web", "risk": "low"},
            {"kind": "merge-held", "repo": "acme/web", "risk": "medium"},
            {"kind": "keep-draft", "repo": "acme/high", "risk": "high"},
        ],
    })
    assert autonomy.settings()["promotions"] == []
    assert autonomy.propose("signoff", "Deploy?\nOptions: deployed | not yet", repo="acme/web")["tier"] == 3
    assert autonomy.propose("merge-held", "Merge?\nOptions: merge | hold", repo="acme/web")["tier"] == 3


def test_weekly_cadence_and_per_repo_desk_items(promo_env):
    _seed_decisions("keep-draft", "acme/alpha", 20, agree=20, good_outcomes=20, id_prefix="a")
    _seed_decisions("milestone", "acme/beta", 15, options=MS_OPTS, choice_idx=0, agree=15, good_outcomes=15, id_prefix="b")
    # A scanned workspace whose name appears in promotion_text ("milestone") must NEVER be spuriously attached
    (promo_env / "last.json").write_text(json.dumps({
        "rows": [{"id": "wt-ms", "name": "milestone", "project": "acme/unrelated", "mr": {}, "next": {"step": "goal", "owner": "me"}}],
    }))

    t0 = int(time.time())
    sent = autonomy.propose_promotions(now=t0)
    assert [(c["kind"], c["repo"], c["risk"]) for c in sent] == [
        ("keep-draft", "acme/alpha", "low"),
        ("milestone", "acme/beta", "medium"),
    ], sent
    for c in sent:
        rec = next(r for r in decisions.load() if r["id"] == c["record"])
        assert rec.get("workspace") is None and rec.get("worktree_id") is None, rec

    evs = _outbox(promo_env)
    assert len(evs) == 2
    assert all(e["delivery"] == "desk" and e["kind"] == "promotion" and e["ping_kind"] == "promotion" for e in evs), evs
    assert "20 of 20" in evs[0]["text"] and "acme/alpha" in evs[0]["text"]
    assert "Options: Approve (low risk) | Not yet | Never for this kind" in evs[0]["text"]
    assert "15 of 15" in evs[1]["text"] and "acme/beta" in evs[1]["text"]
    assert "Options: Approve (medium risk) | Not yet | Never for this kind" in evs[1]["text"]

    # Immediate repeat and repeat even 10 days later while still open produce zero duplicates
    assert autonomy.propose_promotions(now=t0 + 60) == []
    assert autonomy.propose_promotions(now=t0 + 10 * DAY) == []

    # Backdate the open ping's ts by 10 days so answering "Not yet" now tests answer-time cooldown (not just ts)
    with decisions.book() as book:
        for r in book:
            if r["id"] == sent[0]["record"]:
                r["ts"] = t0 - 10 * DAY
    q_alpha = decisions.split_options(evs[0]["text"])[0]
    res = decisions.deliver(_reply(q_alpha, "Not yet"))
    assert res["did"] == "tick" and res["agent"] is False and "manual for now" in res["said"], res
    assert autonomy.settings()["promotions"] == []
    assert any(e.get("act") == "promote_defer" and e.get("repo") == "acme/alpha" for e in autonomy.audit_log())

    # Cooldown runs 7 days from answered time (not the 10-day-old ts!)
    assert autonomy.propose_promotions(now=t0 + 6 * DAY) == []
    again = autonomy.propose_promotions(now=t0 + 7 * DAY + 5)
    assert [(c["kind"], c["repo"]) for c in again] == [("keep-draft", "acme/alpha")], again


def test_concurrent_propose_promotions_sends_once(promo_env):
    _seed_decisions("keep-draft", "acme/race", 20, agree=20, good_outcomes=20, id_prefix="rc")
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: autonomy.propose_promotions(), range(2)))
    assert sum(len(r) for r in results) == 1, results
    assert len(_outbox(promo_env)) == 1


def test_approve_persists_and_scopes_to_kind_repo_and_risk(promo_env):
    _seed_decisions("keep-draft", "acme/alpha", 20, options=KD_OPTS, choice_idx=1, id_prefix="kd-a")
    _seed_decisions("keep-draft", "acme/other", 20, options=KD_OPTS, choice_idx=1, id_prefix="kd-o")
    _seed_decisions("milestone", "acme/beta", 20, options=MS_OPTS, choice_idx=0, id_prefix="ms-b")
    # Different repo prefers the opposite milestone option: per-repo promotion must follow acme/beta's history
    _seed_decisions("milestone", "acme/other", 20, options=MS_OPTS, choice_idx=1, id_prefix="ms-o")

    sent = autonomy.propose_promotions()
    by_scope = {(c["kind"], c["repo"]): c for c in sent}
    assert ("keep-draft", "acme/alpha") in by_scope and ("milestone", "acme/beta") in by_scope

    # Approve (keep-draft, acme/alpha, low) through decisions.deliver() (the app's real answer path)
    recs = {r["id"]: r for r in decisions.load()}
    rec_kd = recs[by_scope[("keep-draft", "acme/alpha")]["record"]]
    res = decisions.deliver(_reply(rec_kd["question"], "Approve (low risk)"))
    assert res["did"] == "tick" and res["agent"] is False and "Approved:" in res["said"], res

    # Network retry of the exact same click is idempotent and writes no duplicate audit entry
    retry = decisions.deliver(_reply(rec_kd["question"], "Approve (low risk)"))
    assert retry == res
    assert sum(1 for e in autonomy.audit_log() if e.get("act") == "promote" and e.get("repo") == "acme/alpha") == 1

    # Approve (milestone, acme/beta, medium) through decisions.tick_answer() (chat path, even with orchestrator off)
    rec_ms = recs[by_scope[("milestone", "acme/beta")]["record"]]
    said = decisions.tick_answer(_reply(rec_ms["question"], "Approve (medium risk)"))
    assert said and "Approved:" in said and "acme/beta" in said, said

    promos = {(p["kind"], p["repo"]): p["risk"] for p in autonomy.settings()["promotions"]}
    assert promos == {("keep-draft", "acme/alpha"): "low", ("milestone", "acme/beta"): "medium"}

    # Auto-answering is strictly scoped to kind + repo + risk level:
    # 1. keep-draft in acme/alpha with low-risk "keep draft" -> tier 1!
    p_hit = autonomy.propose("keep-draft", "Still a draft?\nOptions: mark ready | keep draft", repo="acme/alpha")
    assert p_hit["tier"] == 1 and p_hit["choice"] == "keep draft" and "promoted:" in p_hit["why"], p_hit
    # 2. keep-draft in acme/other (not promoted!) -> tier 2, NOT tier 1!
    p_other = autonomy.propose("keep-draft", "Still a draft?\nOptions: mark ready | keep draft", repo="acme/other")
    assert p_other["tier"] == 2, p_other
    # 3. keep-draft in acme/alpha with a medium-risk option winning -> tier 2, NOT tier 1 (only low risk promoted)!
    p_med = autonomy.propose("keep-draft", "Ready?\nOptions: mark ready | keep draft",
                             recs=[{"kind": "keep-draft", "repo": "acme/alpha", "question": "Ready?", "options": KD_OPTS,
                                    "answer": "mark ready", "choice": 0, "answer_via": "inbox"}] * 25,
                             repo="acme/alpha")
    assert p_med["risk"] == "medium" and p_med["tier"] == 2, p_med
    # 4. milestone in acme/beta (medium risk promoted!) -> tier 1 picking "3.23" despite acme/other's 20 "hotfix" answers!
    p_ms = autonomy.propose("milestone", "Set milestone?\nOptions: 3.23 | hotfix", repo="acme/beta")
    assert p_ms["tier"] == 1 and p_ms["choice"] == "3.23" and p_ms["risk"] == "medium", p_ms
    # 5. high-risk option in promoted repo is NEVER auto-answered (tier 3)!
    p_hi_opt = autonomy.propose("milestone", "Set milestone?\nOptions: approve 3.23 | hotfix", repo="acme/beta")
    assert p_hi_opt["tier"] == 3, p_hi_opt
    # 5b. irreversible GONE_RE option or question is NEVER auto-answered even under a medium-risk promotion!
    p_gone_opt = autonomy.propose(
        "milestone", "Clean up?\nOptions: discard | wait",
        recs=[{"kind": "milestone", "repo": "acme/beta", "question": "Clean up?", "options": ["discard", "wait"],
               "answer": "discard", "choice": 0, "answer_via": "inbox"}] * 25,
        repo="acme/beta",
    )
    assert p_gone_opt["tier"] == 2 and p_gone_opt["risk"] == "medium", p_gone_opt
    p_gone_q = autonomy.propose(
        "milestone", "Reset it onto main?\nOptions: 3.23 | hotfix", repo="acme/beta",
    )
    assert p_gone_q["tier"] == 2 and p_gone_q["risk"] == "medium", p_gone_q
    # 5c. GONE_RE decisions never qualify for medium-risk promotion, while inert low-risk NOOP_RE ("keep workspace") still qualifies
    _seed_decisions("delete-workspace", "acme/del-med", 20, options=["delete", "keep workspace"], choice_idx=0, id_prefix="dm")
    _seed_decisions("delete-workspace", "acme/del-low", 20, options=["delete", "keep workspace"], choice_idx=1, id_prefix="dl")
    del_cands = [c for c in autonomy.promotion_candidates(now=NOW) if c["kind"] == "delete-workspace"]
    assert [(c["repo"], c["risk"]) for c in del_cands] == [("acme/del-low", "low")], del_cands
    assert autonomy._promo_choice_risk({"question": "Draft?", "options": []}, {"index": 0}) == "high"
    assert autonomy._promo_outcome_risk({"question": "Draft?", "answer": ""}) == "high"
    # 6. promoted repo with NO human answers of its own does NOT borrow another repo's tally!
    autonomy.approve_promotion("keep-draft", "acme/empty-repo", "low", now=NOW)
    p_empty = autonomy.propose("keep-draft", "Still a draft?\nOptions: mark ready | keep draft", repo="acme/empty-repo")
    assert p_empty["tier"] == 3 and p_empty["count"] == 0, p_empty

    # Real greenlight.ping() resolves repo from last.json (single, same-repo grouped; mixed/duplicate display names fail closed)
    (promo_env / "last.json").write_text(json.dumps({
        "rows": [
            {"id": "ws-alpha", "name": "ws-alpha", "project": "acme/alpha", "mr": {}, "next": {"step": "ready", "owner": "me"}},
            {"id": "ws-alpha-2", "name": "ws-alpha-2", "project": "acme/alpha", "mr": {}, "next": {"step": "ready", "owner": "me"}},
            {"id": "ws-other", "name": "ws-other", "project": "acme/other", "mr": {}, "next": {"step": "ready", "owner": "me"}},
            {"id": "id-dup-1", "name": "fix-ci", "project": "acme/other", "mr": {}, "next": {"step": "ready", "owner": "me"}},
            {"id": "id-dup-2", "name": "fix-ci", "project": "acme/alpha", "mr": {}, "next": {"step": "ready", "owner": "me"}},
        ],
    }))
    with contextlib.redirect_stdout(io.StringIO()):
        auto_res = greenlight.ping("ws-alpha: still a draft?\nOptions: mark ready | keep draft", key="ws-alpha", ws=["ws-alpha"], kind="keep-draft")
        group_same = greenlight.ping("2 drafts in alpha?\nOptions: mark ready | keep draft", key="@alpha-drafts", ws=["ws-alpha", "ws-alpha-2"], kind="keep-draft")
        group_mixed = greenlight.ping("2 mixed drafts?\nOptions: mark ready | keep draft", key="@mixed-drafts", ws=["ws-alpha", "ws-other"], kind="keep-draft")
        dup_name = greenlight.ping("fix-ci: still a draft?\nOptions: mark ready | keep draft", key="fix-ci", ws=["fix-ci"], kind="keep-draft")
        manual_res = greenlight.ping("ws-other: still a draft?\nOptions: mark ready | keep draft", key="ws-other", ws=["ws-other"], kind="keep-draft")
    assert auto_res and auto_res.get("auto") == "keep draft", auto_res
    assert group_same and group_same.get("auto") == "keep draft", group_same
    assert group_mixed and group_mixed.get("asked") and not group_mixed.get("auto"), group_mixed
    assert dup_name and dup_name.get("asked") and not dup_name.get("auto"), dup_name
    assert manual_res and manual_res.get("asked") and not manual_res.get("auto"), manual_res


def test_undo_disagreement_with_missing_repo_caps_promoted_repo(promo_env):
    # Promoted repo has 20 human answers, plus 5 auto answers that were undone when the workspace was already gone (re-ask repo=None)
    autonomy.approve_promotion("keep-draft", "acme/undo-repo", "low", now=NOW - 5 * DAY)
    _seed_decisions("keep-draft", "acme/undo-repo", 20, options=KD_OPTS, choice_idx=1, agree=20, good_outcomes=20,
                    start_ts=NOW - 20 * DAY, id_prefix="uh")
    with decisions.book() as book:
        for i in range(5):
            auto_id, reask_id = f"ua-{i}", f"ur-{i}"
            book.append({
                "id": auto_id, "ts": NOW - 2 * DAY + i, "via": "ping", "key": f"ws-u-{i}", "kind": "keep-draft",
                "question": "Draft?", "options": KD_OPTS, "workspace": f"ws-u-{i}", "repo": "acme/undo-repo",
                "answer": "keep draft", "answered": NOW - 2 * DAY + i, "answer_via": "auto", "choice": 1, "closed": None,
                "proposal": {"choice": "keep draft", "index": 1, "prob": 0.99, "tier": 1, "provider": "history"},
            })
            # Re-ask record has repo=None (workspace already deleted before undo); user disagreed ("mark ready", choice 0)
            book.append({
                "id": reask_id, "ts": NOW - 2 * DAY + 100 + i, "via": "ping", "key": f"@undo:a-{i}", "kind": "keep-draft",
                "question": "Undo: Draft?", "options": KD_OPTS, "workspace": None, "repo": None,
                "answer": "mark ready", "answered": NOW - 2 * DAY + 120 + i, "answer_via": "inbox", "choice": 0, "closed": None,
            })
            autonomy.audit({"act": "auto", "record": auto_id, "kind": "keep-draft", "choice": "keep draft",
                            "prob": 0.99, "undone": NOW - 2 * DAY + 100 + i, "reasked_record": reask_id})

    # 20 right + 5 undone disagreements = 20/25 = 0.80 < 0.95 -> band cap MUST demote tier from 1 to 2!
    p = autonomy.propose("keep-draft", "Draft?\nOptions: mark ready | keep draft", repo="acme/undo-repo")
    assert p["tier"] == 2 and p["prob"] < autonomy.T1, p


def test_never_for_this_kind_persists_closes_siblings_and_rejects_late_reply(promo_env, monkeypatch):
    _seed_decisions("keep-draft", "acme/a", 20, id_prefix="na")
    _seed_decisions("keep-draft", "acme/b", 20, id_prefix="nb")

    sent = autonomy.propose_promotions()
    assert len(sent) == 2
    recs = {r["id"]: r for r in decisions.load()}
    rec_a = recs[sent[0]["record"]]
    rec_b = recs[sent[1]["record"]]

    # Simulate transient failure in close_open_promotions on first try: retry must still close sibling rec_b!
    calls = {"n": 0}
    real_close = autonomy.close_open_promotions

    def flaky_close(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("transient resolve error")
        return real_close(*a, **kw)

    monkeypatch.setattr(autonomy, "close_open_promotions", flaky_close)
    with pytest.raises(OSError, match="transient resolve error"):
        decisions.deliver(_reply(rec_a["question"], "Never for this kind"))
    res = decisions.deliver(_reply(rec_a["question"], "Never for this kind"))
    assert res["did"] == "tick" and "won't propose keep-draft" in res["said"], res
    assert autonomy.settings()["never_promote"] == ["keep-draft"]
    assert autonomy.settings()["promotions"] == []
    assert any(e.get("act") == "promote_never" and e.get("kind") == "keep-draft" for e in autonomy.audit_log())

    # Sibling open promotion desk item for keep-draft was closed automatically
    updated_b = next(r for r in decisions.load() if r["id"] == rec_b["id"])
    assert not decisions.is_open(updated_b) and "never promote keep-draft" in (updated_b.get("closed") or ""), updated_b

    # A late reply to the already-closed sibling via heard() is marked did='late' and NEVER resurrects approval (via apply or deliver)
    decisions.heard(_reply(rec_b["question"], "Approve (low risk)"))
    late_b = next(r for r in decisions.load() if r["id"] == rec_b["id"])
    assert late_b.get("did") == "late"
    assert autonomy.apply_promotion_answers() == []
    stale_deliv = decisions.deliver(_reply(rec_b["question"], "Approve (low risk)"))
    assert stale_deliv["did"] == "stale", stale_deliv
    assert autonomy.settings()["promotions"] == [] and autonomy.settings()["never_promote"] == ["keep-draft"]

    # Never proposed again (even after 30 days or in a brand-new repo), and excluded from autonomy.candidates()
    _seed_decisions("keep-draft", "acme/c", 20, id_prefix="nc")
    assert autonomy.promotion_candidates(now=int(time.time()) + 30 * DAY) == []
    assert autonomy.candidates() == []


def test_demotion_triggers_on_last_10_outcomes_notifies_next_round_and_recovers(promo_env):
    # Approved at NOW - 5*DAY: 10 pre-approval bad outcomes alone do NOT immediately demote before any post-approval outcome lands
    autonomy.approve_promotion("keep-draft", "acme/alpha", "low", now=NOW - 5 * DAY)
    _seed_decisions("keep-draft", "acme/alpha", 10, good_outcomes=5, start_ts=NOW - 15 * DAY, id_prefix="pre")
    assert autonomy.check_demotions(now=NOW) == []
    assert len(autonomy.settings()["promotions"]) == 1

    # Add 10 post-approval good outcomes (last 10 are 10/10 good): stays promoted
    _seed_decisions("keep-draft", "acme/alpha", 10, good_outcomes=10, start_ts=NOW - 4 * DAY, id_prefix="good")
    # Out-of-scope manual medium-risk ("mark ready") and high-risk failures must NOT demote a low-risk promotion!
    _seed_decisions("keep-draft", "acme/alpha", 2, options=KD_OPTS, choice_idx=0, good_outcomes=0,
                    bad_outcome="restuck", start_ts=NOW - 3 * DAY, id_prefix="oos-med")
    _seed_decisions("keep-draft", "acme/alpha", 2, options=["keep draft and merge", "mark ready"], choice_idx=0,
                    good_outcomes=0, bad_outcome="restuck", start_ts=NOW - 3 * DAY + 300, id_prefix="oos-hi")
    assert autonomy.check_demotions(now=NOW) == []
    assert len(autonomy.settings()["promotions"]) == 1

    # Add 10 newer decisions where 8 advanced and 2 restuck (+ 4 unknown interspersed that don't dilute the window)
    _seed_decisions("keep-draft", "acme/alpha", 14, good_outcomes=8, unknown_outcomes=4,
                    bad_outcome="restuck", start_ts=NOW - 2 * DAY, id_prefix="slip", answer_via="auto")

    # Simulate ping failing on first demotion attempt: entry is removed from autonomy.json, audit stays notified=False
    with pytest.raises(RuntimeError, match="outbox down"):
        autonomy.check_demotions(ping=lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("outbox down")), now=NOW)
    assert autonomy.settings()["promotions"] == []
    assert any(e.get("act") == "demote" and e.get("notified") is False for e in autonomy.audit_log())

    # Next check_demotions() recovers and delivers the lost demotion notice!
    demoted = autonomy.check_demotions(now=NOW)
    assert len(demoted) == 1
    assert (demoted[0]["kind"], demoted[0]["repo"], demoted[0]["outcome_good"], demoted[0]["outcome_n"]) == (
        "keep-draft", "acme/alpha", 8, 10
    )
    assert any(e.get("act") == "demote" and e.get("notified") is True and e.get("outcome_good") == 8 for e in autonomy.audit_log())

    ev = _outbox(promo_env)[-1]
    assert ev["delivery"] == "desk" and ev["kind"] == "demotion" and ev["ping_kind"] == "demotion", ev
    assert "8 of the last 10" in ev["text"] and "Options: Got it | Never for this kind" in ev["text"]

    # Immediately stops auto-answering on the next propose()
    p = autonomy.propose("keep-draft", "Draft?\nOptions: mark ready | keep draft", repo="acme/alpha")
    assert p["tier"] != 1, p

    # Answering "Got it" settles via deliver() cleanly without adding to never_promote
    q_dem = decisions.split_options(ev["text"])[0]
    ack = decisions.deliver(_reply(q_dem, "Got it"))
    assert ack["did"] == "tick" and ack["agent"] is False and "stays manual" in ack["said"], ack
    assert autonomy.settings()["never_promote"] == []

    # Even if outcomes immediately recover (120 good decisions after NOW), 7-day demote cooldown blocks re-proposal until +7d!
    _seed_decisions("keep-draft", "acme/alpha", 120, agree=120, good_outcomes=120, start_ts=NOW + 60, id_prefix="recov")
    assert autonomy.promotion_candidates(now=NOW + 6 * DAY) == []
    after_week = autonomy.promotion_candidates(now=NOW + 7 * DAY + 5)
    assert [(c["kind"], c["repo"]) for c in after_week] == [("keep-draft", "acme/alpha")], after_week

    # Malformed unnotified demote audit entries never wedge check_demotions, and already-sent @demote keys never duplicate outbox
    autonomy.audit({"act": "demote", "notified": False})
    autonomy.audit({"act": "demote", "kind": "keep-draft", "repo": "acme/alpha", "outcome_good": "bad", "outcome_n": "bad",
                    "ts": NOW, "notified": False})
    before_outbox = len(_outbox(promo_env))
    recovered_existing = autonomy.check_demotions(now=NOW)
    assert len(recovered_existing) == 1 and len(_outbox(promo_env)) == before_outbox
    assert all(e.get("notified") is not False for e in autonomy.audit_log() if e.get("repo") == "acme/alpha")


def test_demotion_never_option_and_end_to_end_record_outcomes(promo_env):
    # Real #642 -> #648 end-to-end flow: decisions.record_outcomes scores 10 due decisions from scan/logs, then run_promotions demotes
    autonomy.approve_promotion("milestone", "acme/core", "medium", now=NOW - 10 * DAY)
    t0 = NOW - DAY - 3600
    with decisions.book() as book:
        for i in range(10):
            book.append({
                "id": f"e2e-{i}",
                "ts": t0 - 60 + i,
                "via": "ping",
                "key": f"ws-e2e-{i}",
                "kind": "milestone",
                "question": "Set milestone?",
                "options": MS_OPTS,
                "workspace": f"ws-e2e-{i}",
                "repo": "acme/core",
                "step": "milestone",
                "mr": f"!{i + 1}",
                "answer": "3.23",
                "answered": t0 + i,
                "answer_via": "auto",
                "choice": 0,
                "closed": None,
            })
    # 7 advanced, 3 reverted -> 70% < 95%
    rows = [{"id": f"ws-e2e-{i}-id", "name": f"ws-e2e-{i}", "project": "acme/core",
             "mr": {"ref": f"!{i + 1}"}, "next": {"step": "ci_green", "owner": "agent"}} for i in range(10)]
    (promo_env / "last.json").write_text(json.dumps({"ts": NOW - 60, "rows": rows}))
    (promo_env / "log.jsonl").write_text("".join(
        json.dumps({"ts": t0 + 600, "ws": f"ws-e2e-{i}", "repo": "acme/core", "mr": f"!{i + 1}", "did": "reverted the merge", "ok": True}) + "\n"
        for i in range(7, 10)
    ))

    scored = decisions.record_outcomes(now=NOW)
    assert len(scored) == 10
    assert sum(1 for o in scored if o["outcome"] == "advanced") == 7
    assert sum(1 for o in scored if o["outcome"] == "reverted") == 3

    res = autonomy.run_promotions(now=NOW)
    assert len(res["demoted"]) == 1 and res["demoted"][0]["outcome_good"] == 7
    assert autonomy.settings()["promotions"] == []

    # Choosing "Never for this kind" on the demotion notice remembers it
    ev = _outbox(promo_env)[-1]
    q_dem = decisions.split_options(ev["text"])[0]
    ans = decisions.deliver(_reply(q_dem, "Never for this kind"))
    assert ans["did"] == "tick" and "won't propose milestone" in ans["said"]
    assert autonomy.settings()["never_promote"] == ["milestone"]


def test_apply_promotion_answers_orchestrate_phase_cli_and_diag_privacy(promo_env):
    _seed_decisions("keep-draft", "acme/cli-repo", 20, id_prefix="cli")

    # CLI read-only inspection (JSON + human text)
    r_show = _cli("promotions", "--json")
    assert r_show.returncode == 0, r_show.stderr
    data = json.loads(r_show.stdout)
    assert [(c["kind"], c["repo"]) for c in data["candidates"]] == [("keep-draft", "acme/cli-repo")]
    assert "candidate: keep-draft in acme/cli-repo" in _cli("promotions").stdout

    # Orchestrator phase runs promotion cycle cleanly (and keeps stdout quiet for tick --json)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        done = orchestrate._phase_promotions()
    assert buf.getvalue() == ""
    assert any("proposed: keep-draft acme/cli-repo (low)" in x for x in done), done

    # Answer via decisions.heard() (not deliver()), then run CLI `promotions --run --json` to apply it
    ev = _outbox(promo_env)[-1]
    q_text = decisions.split_options(ev["text"])[0]
    decisions.heard(_reply(q_text, "Approve (low risk)"))
    assert autonomy.settings()["promotions"] == []  # heard() alone only records the answer

    r_run = _cli("promotions", "--run", "--json")
    assert r_run.returncode == 0, r_run.stderr
    ran = json.loads(r_run.stdout)
    assert len(ran["applied"]) == 1 and "Approved:" in ran["applied"][0]
    assert autonomy.settings()["promotions"][0]["repo"] == "acme/cli-repo"

    # Settings JSON and log CLI reflect the promotion (including demote without good/n)
    r_set = _cli("settings", "--json")
    assert r_set.returncode == 0 and len(json.loads(r_set.stdout)["promotions"]) == 1
    autonomy.demote_promotion("keep-draft", "acme/cli-repo")
    r_log = _cli("log")
    assert r_log.returncode == 0 and "promoted keep-draft in acme/cli-repo (low risk)" in r_log.stdout
    assert "demoted keep-draft in acme/cli-repo" in r_log.stdout and "None/None" not in r_log.stdout

    # Diag trail privacy: no free-text repo name leaked into events.jsonl
    diag_file = promo_env / "diag" / "events.jsonl"
    assert diag_file.exists()
    raw_diag = diag_file.read_text()
    assert "acme/cli-repo" not in raw_diag
    events = [json.loads(line) for line in raw_diag.splitlines() if line.strip()]
    assert any(e.get("kind") == "guard" and e.get("guard") == "promotion" and e.get("did") == "approved"
               and e.get("ping_kind") == "keep-draft" and e.get("repo_h") == diag.h("acme/cli-repo") for e in events)


def test_cross_repo_isolation_freeform_reply_and_malformed_json_safety(promo_env):
    # acme/good has 20/20 good outcomes while acme/noisy has 0/15: acme/good still promotes and auto-answers independently
    _seed_decisions("keep-draft", "acme/good", 20, agree=20, good_outcomes=20, id_prefix="cg")
    _seed_decisions("keep-draft", "acme/noisy", 15, agree=15, good_outcomes=0, id_prefix="cn")
    sent = autonomy.propose_promotions()
    assert [(c["kind"], c["repo"]) for c in sent] == [("keep-draft", "acme/good")]
    rec_id = sent[0]["record"]
    rec = next(r for r in decisions.load() if r["id"] == rec_id)

    # Corrupt autonomy.json and non-list promotions both refuse to overwrite and keep record open
    (promo_env / "autonomy.json").write_text("{corrupt")
    with pytest.raises(ValueError, match="can't be read"):
        decisions.deliver(_reply(rec["question"], "Approve (low risk)"))
    (promo_env / "autonomy.json").write_text(json.dumps({"promotions": "bad-not-a-list"}))
    with pytest.raises(ValueError, match="isn't a list"):
        decisions.deliver(_reply(rec["question"], "Approve (low risk)"))
    assert decisions.is_open(next(r for r in decisions.load() if r["id"] == rec_id))

    # Hand-edited NaN approved_at and untouched typo entries survive approve_promotion without crash or data loss
    typo = {"kind": "typo-kind", "repo": "acme/keep-me", "risk": "low"}
    (promo_env / "autonomy.json").write_text('{"promotions": [{"kind": "milestone", "repo": "acme/nan", "risk": "medium", "approved_at": NaN}, '
                                             + json.dumps(typo) + "]}")
    assert autonomy.settings()["promotions"] == [{"kind": "milestone", "repo": "acme/nan", "risk": "medium"}]
    ok = decisions.deliver(_reply(rec["question"], "Approve (low risk)"))
    assert ok["did"] == "tick"
    raw_saved = json.loads((promo_env / "autonomy.json").read_text())
    assert typo in raw_saved["promotions"]
    assert autonomy.propose("keep-draft", "Draft?\nOptions: mark ready | keep draft", repo="acme/good")["tier"] == 1
    assert autonomy.propose("keep-draft", "Draft?\nOptions: mark ready | keep draft", repo="acme/noisy")["tier"] != 1

    # Partial/malformed records (missing risk on defer, missing answer/closed keys, non-dict entries, unhashable scan rows) never crash
    assert autonomy.promotion_candidates(recs=["not-a-dict", {"kind": "promotion", "promotion": {"kind": "keep-draft", "repo": "acme/x"}}], now=NOW) == []
    said, close_k = autonomy.apply_promotion_choice({"kind": "keep-draft", "repo": "acme/x"}, 1, rec_kind="promotion")
    assert said and "manual for now" in said and close_k is None
    (promo_env / "last.json").write_text(json.dumps({
        "rows": [{"id": ["bad"], "name": {"bad": 1}, "project": "acme/x"},
                 {"id": "ws-ok", "name": "ws-ok", "project": "acme/good", "mr": {}, "next": {"step": "ready", "owner": "me"}},
                 {"id": "ws-two", "name": "ws-two", "project": "acme/noisy", "mr": {}, "next": {"step": "ready", "owner": "me"}}],
    }))
    assert autonomy._resolve_repo("", "ws-ok: still a draft?") == "acme/good"
    assert autonomy._resolve_repo("", "ws-ok and ws-two: still drafts?") is None
    assert autonomy._resolve_repo(["ws-ok"], "") == "acme/good"
    (promo_env / "last.json").unlink()

    # Out-of-order answers in apply_promotion_answers run in answered_ns/answered order (later Never beats earlier Approve)
    (promo_env / "autonomy.json").write_text("{}")
    with decisions.book() as book:
        book.append({"id": "ord-never", "ts": NOW - 200, "via": "ping", "key": "@promote:keep-draft:acme/ord-a", "kind": "promotion",
                     "question": "Ord A?", "options": ["Approve (low risk)", "Not yet", "Never for this kind"],
                     "answer": "Never for this kind", "answered": NOW, "answered_ns": NOW * 1_000_000_000 + 500, "choice": 2, "closed": None,
                     "promotion": {"kind": "keep-draft", "repo": "acme/ord-a", "risk": "low"}})
        book.append({"id": "ord-approve", "ts": NOW - 100, "via": "ping", "key": "@promote:keep-draft:acme/ord-b", "kind": "promotion",
                     "question": "Ord B?", "options": ["Approve (low risk)", "Not yet", "Never for this kind"],
                     "answer": "Approve (low risk)", "answered": NOW, "answered_ns": NOW * 1_000_000_000 + 100, "choice": 0, "closed": None,
                     "promotion": {"kind": "keep-draft", "repo": "acme/ord-b", "risk": "low"}})
    autonomy.apply_promotion_answers(now=NOW)
    assert "keep-draft" in autonomy.settings()["never_promote"]
    # Exact nanosecond sort key orders integer answered+answered_ns cleanly against float/answered_ns-only records in same second
    assert autonomy._promo_sort_key({"answered": NOW, "answered_ns": NOW * 1_000_000_000 + 800_000_000}, 0) > (
        autonomy._promo_sort_key({"answered_ns": NOW * 1_000_000_000 + 200_000_000}, 1)
    )

    # Per-record commit in apply_promotion_answers: record #1 commits even if record #2 fails on corrupt autonomy.json
    with decisions.book() as book:
        book.append({"id": "b1", "ts": NOW, "via": "ping", "key": "@promote:b1", "kind": "promotion", "question": "B1?",
                     "options": ["Approve (low risk)", "Not yet", "Never for this kind"], "answer": "Not yet", "answered": NOW,
                     "choice": 1, "closed": None, "promotion": {"kind": "keep-draft", "repo": "acme/b1", "risk": "low"}})
        book.append({"id": "b2", "ts": NOW, "via": "ping", "key": "@promote:b2", "kind": "promotion", "question": "B2?",
                     "options": ["Approve (low risk)", "Not yet", "Never for this kind"], "answer": "Approve (low risk)", "answered": NOW,
                     "choice": 0, "closed": None, "promotion": {"kind": "keep-draft", "repo": "acme/b2", "risk": "low"}})
    (promo_env / "autonomy.json").write_text("{corrupt")
    with pytest.raises(ValueError, match="can't be read"):
        autonomy.apply_promotion_answers(now=NOW)
    assert next(r for r in decisions.load() if r["id"] == "b1").get("did") == "done"

    # Freeform typed reply on a promotion desk item routes to Chief instead of mutating autonomy.json
    (promo_env / "autonomy.json").write_text("{}")
    _seed_decisions("milestone", "acme/free", 15, options=MS_OPTS, choice_idx=0, agree=15, good_outcomes=15, id_prefix="fr")
    sent_ms = autonomy.propose_promotions()
    rec_ms = next(r for r in decisions.load() if r["id"] == sent_ms[0]["record"])
    free_res = decisions.deliver(_reply(rec_ms["question"], "Only for release branches please"))
    assert free_res["did"] == "chief" and free_res["id"] == rec_ms["id"]
    assert not any(p["repo"] == "acme/free" for p in autonomy.settings()["promotions"])


def test_deadline_defaults_and_promotions_coexist(promo_env):
    """Deadline-defaulted answers never self-confirm promotion agreement; promotion/demotion are excluded from deadlines."""
    assert not autonomy.deadline_eligible("promotion")
    assert not autonomy.deadline_eligible("demotion")

    # 12 deadline-defaulted records with auto-band proposals: must NOT count as user agreement for promotion
    _seed_decisions("keep-draft", "acme/dl", 12, agree=12, good_outcomes=12, id_prefix="dl", answer_via="deadline")
    assert autonomy.promotion_candidates(now=NOW) == []

    # 10 user-answered records + 1 undone deadline record whose re-ask the user disagreed with (10/11 < 95%) blocks promotion
    _seed_decisions("keep-draft", "acme/dl2", 10, agree=10, good_outcomes=10, id_prefix="u", answer_via="inbox")
    _seed_decisions("keep-draft", "acme/dl2", 1, agree=1, good_outcomes=1, id_prefix="dlu", answer_via="deadline")
    with decisions.book() as book:
        book.append({
            "id": "dlu-reask", "ts": NOW - 60, "via": "ping", "key": "@undo:dl1", "kind": "keep-draft",
            "question": "Undo: keep draft?", "options": list(KD_OPTS), "repo": "acme/dl2",
            "answer": KD_OPTS[0], "answered": NOW - 30, "answer_via": "inbox", "choice": 0, "closed": None,
        })
    autonomy.audit({"act": "deadline", "record": "dlu-0", "kind": "keep-draft", "choice": KD_OPTS[1],
                    "undone": NOW - 45, "reasked_record": "dlu-reask"})
    assert autonomy.promotion_candidates(now=NOW) == []

    # Report surfaces both deadline and promotion fields, and audit log formats deadline entries cleanly
    rep = autonomy.report()
    for field in ("deadline", "deadline_kinds", "round_times", "round_tz", "promotions", "never_promote", "promotion_candidates"):
        assert field in rep
    assert autonomy._format_audit_what(
        {"act": "deadline", "kind": "keep-draft", "choice": "keep draft", "undone": NOW - 45}
    ) == "deadline keep-draft: keep draft UNDONE"
