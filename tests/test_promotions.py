"""Tests for promotion cases and demotion (issue #648): weekly kind x repo desk proposals with outcome evidence,
approve/not-yet/never persistence in autonomy.json, repo+risk-scoped auto-answering, and last-10 outcome demotion."""
from __future__ import annotations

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
    home: Path,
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
    _seed_decisions(promo_env, "keep-draft", "acme/low-out", 20, agree=20, good_outcomes=10, id_prefix="low")
    # High agreement (20/20) and 18/20 (90%) outcomes (below 95% bar): must NOT be proposed
    _seed_decisions(promo_env, "keep-draft", "acme/ninety", 20, agree=20, good_outcomes=18, id_prefix="ninety")
    # 19/20 overall (95%), but the 1 bad outcome is in the last 10 (9/10 = 90%): must NOT be proposed
    _seed_decisions(promo_env, "keep-draft", "acme/recent-dip", 20, agree=20, good_outcomes=19, bad_first=False, id_prefix="dip")
    # High agreement (20/20) with only 9 known outcomes (+ 11 unknown): not enough outcome evidence
    _seed_decisions(promo_env, "keep-draft", "acme/few-known", 20, agree=20, good_outcomes=9, unknown_outcomes=11, id_prefix="few")
    # High agreement (20/20) with zero scored outcomes: must NOT be proposed
    _seed_decisions(promo_env, "keep-draft", "acme/unscored", 20, agree=20, unscored=True, id_prefix="unsc")
    # Low agreement (10/20) with 20/20 good outcomes: must NOT be proposed
    _seed_decisions(promo_env, "keep-draft", "acme/low-agree", 20, agree=10, good_outcomes=20, id_prefix="la")
    # High agreement (20/20) and 19/20 outcomes with the 1 bad outcome BEFORE the last 10 (last 10 = 10/10): ELIGIBLE!
    _seed_decisions(promo_env, "keep-draft", "acme/eligible", 20, agree=20, good_outcomes=19, bad_first=True, id_prefix="ok")

    cands = autonomy.promotion_candidates(now=NOW)
    assert [(c["kind"], c["repo"], c["risk"]) for c in cands] == [("keep-draft", "acme/eligible", "low")], cands
    assert (cands[0]["agree_right"], cands[0]["agree_n"]) == (20, 20)
    assert (cands[0]["outcome_good"], cands[0]["outcome_n"]) == (19, 20)


def test_human_gates_and_high_risk_never_proposed_or_promoted(promo_env):
    _seed_decisions(promo_env, "signoff", "acme/web", 20, options=["deployed", "not yet"], choice_idx=0, id_prefix="so")
    _seed_decisions(promo_env, "merge-held", "acme/web", 20, options=["merge", "hold"], choice_idx=0, id_prefix="mh")
    _seed_decisions(promo_env, "keep-draft", "acme/high", 20, options=["keep draft and merge", "mark ready"], choice_idx=0, id_prefix="hi")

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
    _seed_decisions(promo_env, "keep-draft", "acme/alpha", 20, agree=20, good_outcomes=20, id_prefix="a")
    _seed_decisions(promo_env, "milestone", "acme/beta", 15, options=MS_OPTS, choice_idx=0, agree=15, good_outcomes=15, id_prefix="b")

    t0 = int(time.time())
    sent = autonomy.propose_promotions(now=t0)
    assert [(c["kind"], c["repo"], c["risk"]) for c in sent] == [
        ("keep-draft", "acme/alpha", "low"),
        ("milestone", "acme/beta", "medium"),
    ], sent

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

    # Answer "Not yet" on acme/alpha via real decisions.deliver()
    q_alpha = decisions.split_options(evs[0]["text"])[0]
    res = decisions.deliver(_reply(q_alpha, "Not yet"))
    assert res["did"] == "tick" and res["agent"] is False and "manual for now" in res["said"], res
    assert autonomy.settings()["promotions"] == []
    assert any(e.get("act") == "promote_defer" and e.get("repo") == "acme/alpha" for e in autonomy.audit_log())

    # Within 7-day cooldown: still suppressed; after 7 days: eligible to propose once a week
    assert autonomy.propose_promotions(now=t0 + 6 * DAY) == []
    again = autonomy.propose_promotions(now=t0 + 7 * DAY + 5)
    assert [(c["kind"], c["repo"]) for c in again] == [("keep-draft", "acme/alpha")], again


def test_approve_persists_and_scopes_to_kind_repo_and_risk(promo_env):
    _seed_decisions(promo_env, "keep-draft", "acme/alpha", 20, options=KD_OPTS, choice_idx=1, id_prefix="kd-a")
    _seed_decisions(promo_env, "keep-draft", "acme/other", 20, options=KD_OPTS, choice_idx=1, id_prefix="kd-o")
    _seed_decisions(promo_env, "milestone", "acme/beta", 20, options=MS_OPTS, choice_idx=0, id_prefix="ms-b")
    # Different repo prefers the opposite milestone option: per-repo promotion must follow acme/beta's history
    _seed_decisions(promo_env, "milestone", "acme/other", 20, options=MS_OPTS, choice_idx=1, id_prefix="ms-o")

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
    p_hi = autonomy.propose("milestone", "Merge and set milestone?\nOptions: 3.23 | hotfix", repo="acme/beta")
    assert p_hi["tier"] == 2 or p_hi["tier"] == 3
    p_hi_opt = autonomy.propose("milestone", "Set milestone?\nOptions: approve 3.23 | hotfix", repo="acme/beta")
    assert p_hi_opt["tier"] == 3, p_hi_opt

    # Real greenlight.ping() resolves repo from last.json (single and same-repo grouped; mixed repos stay manual)
    (promo_env / "last.json").write_text(json.dumps({
        "rows": [
            {"id": "ws-alpha", "name": "ws-alpha", "project": "acme/alpha", "mr": {}, "next": {"step": "ready", "owner": "me"}},
            {"id": "ws-alpha-2", "name": "ws-alpha-2", "project": "acme/alpha", "mr": {}, "next": {"step": "ready", "owner": "me"}},
            {"id": "ws-other", "name": "ws-other", "project": "acme/other", "mr": {}, "next": {"step": "ready", "owner": "me"}},
        ],
    }))
    with contextlib.redirect_stdout(io.StringIO()):
        auto_res = greenlight.ping("ws-alpha: still a draft?\nOptions: mark ready | keep draft", key="ws-alpha", ws=["ws-alpha"], kind="keep-draft")
        group_same = greenlight.ping("2 drafts in alpha?\nOptions: mark ready | keep draft", key="@alpha-drafts", ws=["ws-alpha", "ws-alpha-2"], kind="keep-draft")
        group_mixed = greenlight.ping("2 mixed drafts?\nOptions: mark ready | keep draft", key="@mixed-drafts", ws=["ws-alpha", "ws-other"], kind="keep-draft")
        manual_res = greenlight.ping("ws-other: still a draft?\nOptions: mark ready | keep draft", key="ws-other", ws=["ws-other"], kind="keep-draft")
    assert auto_res and auto_res.get("auto") == "keep draft", auto_res
    assert group_same and group_same.get("auto") == "keep draft", group_same
    assert group_mixed and group_mixed.get("asked") and not group_mixed.get("auto"), group_mixed
    assert manual_res and manual_res.get("asked") and not manual_res.get("auto"), manual_res


def test_never_for_this_kind_persists_and_closes_siblings(promo_env):
    _seed_decisions(promo_env, "keep-draft", "acme/a", 20, id_prefix="na")
    _seed_decisions(promo_env, "keep-draft", "acme/b", 20, id_prefix="nb")

    sent = autonomy.propose_promotions()
    assert len(sent) == 2
    recs = {r["id"]: r for r in decisions.load()}
    rec_a = recs[sent[0]["record"]]
    rec_b_id = sent[1]["record"]

    res = decisions.deliver(_reply(rec_a["question"], "Never for this kind"))
    assert res["did"] == "tick" and "won't propose keep-draft" in res["said"], res
    assert autonomy.settings()["never_promote"] == ["keep-draft"]
    assert autonomy.settings()["promotions"] == []
    assert any(e.get("act") == "promote_never" and e.get("kind") == "keep-draft" for e in autonomy.audit_log())

    # Sibling open promotion desk item for keep-draft was closed automatically
    updated_b = next(r for r in decisions.load() if r["id"] == rec_b_id)
    assert not decisions.is_open(updated_b) and "never promote keep-draft" in (updated_b.get("closed") or ""), updated_b

    # Never proposed again (even after 30 days or in a brand-new repo), and excluded from autonomy.candidates()
    _seed_decisions(promo_env, "keep-draft", "acme/c", 20, id_prefix="nc")
    assert autonomy.promotion_candidates(now=int(time.time()) + 30 * DAY) == []
    assert autonomy.candidates() == []


def test_demotion_triggers_on_last_10_outcomes_and_notifies_next_round(promo_env):
    # Start with a promoted (keep-draft, acme/alpha, low) and < 10 known outcomes (5 bad + 6 unknown): must NOT demote yet
    autonomy.approve_promotion("keep-draft", "acme/alpha", "low", now=NOW - 20 * DAY)
    _seed_decisions(promo_env, "keep-draft", "acme/alpha", 11, good_outcomes=0, unknown_outcomes=6,
                    start_ts=NOW - 15 * DAY, id_prefix="pre")
    assert autonomy.check_demotions(now=NOW) == []
    assert len(autonomy.settings()["promotions"]) == 1

    # Add 10 good outcomes (now the newest 10 known outcomes are 10/10 good): stays promoted
    _seed_decisions(promo_env, "keep-draft", "acme/alpha", 10, good_outcomes=10,
                    start_ts=NOW - 10 * DAY, id_prefix="good")
    assert autonomy.check_demotions(now=NOW) == []
    assert len(autonomy.settings()["promotions"]) == 1

    # Add 10 newer decisions where 8 advanced and 2 restuck (plus 4 unknown interspersed that don't dilute the window)
    _seed_decisions(promo_env, "keep-draft", "acme/alpha", 14, good_outcomes=8, unknown_outcomes=4,
                    bad_outcome="restuck", start_ts=NOW - 2 * DAY, id_prefix="slip", answer_via="auto")
    demoted = autonomy.check_demotions(now=NOW)
    assert len(demoted) == 1
    assert (demoted[0]["kind"], demoted[0]["repo"], demoted[0]["outcome_good"], demoted[0]["outcome_n"]) == (
        "keep-draft", "acme/alpha", 8, 10
    )

    # Removed from autonomy.json, logged in autonomy.jsonl, and sent as a desk item for the next round
    assert autonomy.settings()["promotions"] == []
    assert any(e.get("act") == "demote" and e.get("kind") == "keep-draft" and e.get("outcome_good") == 8 for e in autonomy.audit_log())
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

    # Demoted kind is also cooled down for 7 days even if outcomes later recover
    assert autonomy.promotion_candidates(now=NOW + DAY) == []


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
    _seed_decisions(promo_env, "keep-draft", "acme/cli-repo", 20, id_prefix="cli")

    # CLI read-only inspection
    r_show = _cli("promotions", "--json")
    assert r_show.returncode == 0, r_show.stderr
    data = json.loads(r_show.stdout)
    assert [(c["kind"], c["repo"]) for c in data["candidates"]] == [("keep-draft", "acme/cli-repo")]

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

    # Settings JSON and log CLI reflect the promotion
    r_set = _cli("settings", "--json")
    assert r_set.returncode == 0 and len(json.loads(r_set.stdout)["promotions"]) == 1
    r_log = _cli("log")
    assert r_log.returncode == 0 and "promoted keep-draft in acme/cli-repo (low risk)" in r_log.stdout

    # Diag trail privacy: no free-text repo name leaked into events.jsonl
    diag_file = promo_env / "diag" / "events.jsonl"
    assert diag_file.exists()
    raw_diag = diag_file.read_text()
    assert "acme/cli-repo" not in raw_diag
    events = [json.loads(line) for line in raw_diag.splitlines() if line.strip()]
    assert any(e.get("kind") == "guard" and e.get("guard") == "promotion" and e.get("did") == "approved"
               and e.get("ping_kind") == "keep-draft" and e.get("repo_h") == diag.h("acme/cli-repo") for e in events)


def test_cross_repo_isolation_freeform_reply_and_corrupt_settings_safety(promo_env):
    # acme/good has 20/20 good outcomes while acme/noisy has 0/15: acme/good still promotes and auto-answers independently
    _seed_decisions(promo_env, "keep-draft", "acme/good", 20, agree=20, good_outcomes=20, id_prefix="cg")
    _seed_decisions(promo_env, "keep-draft", "acme/noisy", 15, agree=15, good_outcomes=0, id_prefix="cn")
    sent = autonomy.propose_promotions()
    assert [(c["kind"], c["repo"]) for c in sent] == [("keep-draft", "acme/good")]
    rec_id = sent[0]["record"]
    rec = next(r for r in decisions.load() if r["id"] == rec_id)

    # Corrupt autonomy.json refuses to overwrite and keeps the promotion record open for retry
    (promo_env / "autonomy.json").write_text("{corrupt")
    with pytest.raises(ValueError, match="can't be read"):
        decisions.deliver(_reply(rec["question"], "Approve (low risk)"))
    still_open = next(r for r in decisions.load() if r["id"] == rec_id)
    assert decisions.is_open(still_open) and still_open.get("did") is None

    # Restore valid settings, approve, and confirm acme/good reaches tier 1 while acme/noisy does not
    (promo_env / "autonomy.json").write_text("{}")
    ok = decisions.deliver(_reply(rec["question"], "Approve (low risk)"))
    assert ok["did"] == "tick"
    assert autonomy.propose("keep-draft", "Draft?\nOptions: mark ready | keep draft", repo="acme/good")["tier"] == 1
    assert autonomy.propose("keep-draft", "Draft?\nOptions: mark ready | keep draft", repo="acme/noisy")["tier"] != 1

    # Freeform typed reply on a promotion desk item routes to Chief instead of mutating autonomy.json
    _seed_decisions(promo_env, "milestone", "acme/free", 15, options=MS_OPTS, choice_idx=0, agree=15, good_outcomes=15, id_prefix="fr")
    sent_ms = autonomy.propose_promotions()
    rec_ms = next(r for r in decisions.load() if r["id"] == sent_ms[0]["record"])
    free_res = decisions.deliver(_reply(rec_ms["question"], "Only for release branches please"))
    assert free_res["did"] == "chief" and free_res["id"] == rec_ms["id"]
    assert not any(p["repo"] == "acme/free" for p in autonomy.settings()["promotions"])

