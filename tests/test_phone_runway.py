"""The phone's Runway (phone_runway.py): Chief's tracks, step moves and merged proof, verified against app/dashboard.html."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

import phone_loft
import phone_runway

NOW = 1_800_000_000
PAGE = (Path(__file__).resolve().parent.parent / "app/dashboard.html").read_text()
STEPS = ["mr_open", "reviewed", "ci_green", "no_conflicts", "verified", "merge"]


def puck(name: str, state: str = "working", mr: dict[str, Any] | None = None, **more: Any) -> dict[str, Any]:
    return {
        "name": name,
        "path": f"/srv/secret-trees/{name}",
        "project": "acme/shop",
        "repo": "shop",
        "goal": f"Do {name}",
        "state": state,
        "step": "ci_green",
        "steps": list(STEPS),
        "step_index": 2,
        "agent": {"state": "none"},
        "full_send": True,
        "full_send_since": NOW - 7200,
        "mr": {"ref": f"#{len(name)}", "iid": len(name), "state": "opened", **mr} if mr is not None else None,
        "activity": [],
        **more,
    }


def _extract_block(src: str, start: str) -> str:
    i = src.index(start)
    m = re.search(r"^\}", src[i:], re.M)
    assert m is not None
    return src[i:i + m.end()]


def _extract_stmt(src: str, pattern: str) -> str:
    m = re.search(pattern, src, re.M | re.S)
    assert m is not None, pattern
    return m.group(0)


def test_one_pr_in_two_workspaces_is_one_entry():
    same = {"ref": "#7", "iid": 7, "target_branch": "main"}
    # Driven copy stands over a crashed non-driven copy
    out = phone_runway.runway({"pucks": [puck("copy", "crashed", mr=same, full_send=False), puck("chiefs", mr=same)]}, [])
    assert [(t["id"], t["kind"], t["workspace"]) for t in out["tracks"]] == [
        ("acme/shop #7", "track", phone_loft.ws_id({"path": "/srv/secret-trees/chiefs"})),
    ]

    # An open question on the other copy still shows and opens that copy, while stage/pos come from Chief's copy
    qs = [{"id": "q1", "workspace": "copy", "repo": "acme/shop", "ts": NOW - 300}]
    out = phone_runway.runway(
        {"pucks": [puck("copy", step="mr_open", step_index=0, mr=same, full_send=False), puck("chiefs", step="verified", step_index=4, mr=same)]},
        qs,
    )
    [t] = out["tracks"]
    assert (t["kind"], t["say"], t["stage"], t["asked_at"]) == ("needs", "Waiting on your answer", "Try it out", NOW - 300)
    assert t["workspace"] == phone_loft.ws_id({"path": "/srv/secret-trees/copy"})

    # A hand-parked copy never speaks for a live copy, and an auto-parked copy beats a hand-parked one (#1188)
    parked = puck("parked", "quiet", mr=same, hidden=True)
    live = puck("live", mr=same, hidden=False)
    [t] = phone_runway.runway({"pucks": [parked, live]}, [])["tracks"]
    assert (t["kind"], t["workspace"]) == ("track", phone_loft.ws_id(live))

    auto = puck("auto", "queued", mr=same, hidden=True, auto_parked=True, owner="dependency", action="parked until #12 merges")
    [t] = phone_runway.runway({"pucks": [parked, auto]}, [])["tracks"]
    assert (t["kind"], t["say"], t["waiting"], t["workspace"]) == ("track", "Waiting on #12 to merge", True, phone_loft.ws_id(auto))


def test_question_on_merged_part_surfaces_on_live_track():
    merged_part = puck("one", "done", mr={"ref": "#1", "iid": 1, "state": "merged", "source_branch": "a", "target_branch": "main"}, full_send=False)
    live_part = puck("two", mr={"ref": "#2", "iid": 2, "source_branch": "b", "target_branch": "a"})
    qs = [{"id": "q-done", "workspace": "one", "repo": "acme/shop", "ts": NOW - 120}]
    [t] = phone_runway.runway({"pucks": [merged_part, live_part]}, qs)["tracks"]
    assert (t["id"], t["kind"], t["say"], t["asked_at"]) == ("acme/shop #2", "needs", "Waiting on your answer", NOW - 120)

    # Once another live part is already urgent, the calm live part keeps its own state
    urgent_part = puck("three", "crashed", mr={"ref": "#3", "iid": 3, "source_branch": "c", "target_branch": "b"}, full_send=False)
    [t2] = phone_runway.runway({"pucks": [merged_part, live_part, urgent_part]}, qs)["tracks"]
    assert (t2["id"], t2["kind"], t2["asked_at"]) == ("acme/shop #2", "track", 0)


def test_merged_change_stays_listed_after_workspace_deleted():
    verify = {
        "phase": "pass",
        "quality": {k: {"state": "full", "note": "checked"} for k in ("goal", "bugs", "reliability", "security", "speed", "design", "clean_code")},
    }
    gone = {
        "name": "gone-ws",
        "path": "/srv/secret-trees/gone-ws",
        "project": "acme/shop",
        "repo": "shop",
        "goal": "Ship cart",
        "state": "done",
        "mr": {"iid": 42, "ref": "#42", "state": "merged", "title": "feat: ship cart (#42)", "merged_at": "2026-12-28T10:00:00Z", "verify": verify},
    }
    review = {
        "name": "rev-ws",
        "project": "acme/shop",
        "state": "done",
        "mr": {"iid": 43, "ref": "#43", "role": "review", "state": "merged", "title": "Someone else's PR", "merged_at": "2026-12-28T10:05:00Z"},
    }
    out = phone_runway.runway({"pucks": [], "merged": [gone, review]}, [])
    assert out["tracks"] == []
    assert out["merged"] == [{
        "id": "acme/shop #42",
        "pr": 42,
        "ref": "#42",
        "title": "Ship cart",
        "at": int(phone_loft._when("2026-12-28T10:00:00Z")),
        "checked": 7,
        "part": 0,
        "of": 7,
        "summary": "All checked",
    }]

    # When both merged.json (with verify) and pucks (without verify) hold the same PR, verify is preserved
    live_copy = puck("gone-ws", "done", mr={"iid": 42, "ref": "#42", "state": "merged", "title": "feat: ship cart (#42)", "merged_at": "2026-12-28T10:00:00Z"})
    out2 = phone_runway.runway({"pucks": [live_copy], "merged": [gone]}, [])
    assert len(out2["merged"]) == 1 and out2["merged"][0]["checked"] == 7 and out2["merged"][0]["summary"] == "All checked"


def test_custom_step_order_and_empty_steps_give_valid_positions():
    custom = ["mr_open", "lint_gate", "ci_green", "reviewed", "security_gate", "verified", "deploy"]
    # ci_green before reviewed is part of Build (stage 0); security_gate after reviewed stays in Review (stage 1)
    assert phone_runway.pos({"steps": custom}, "mr_open") == (0, pytest.approx((0 + 1 / 4) / 5))
    assert phone_runway.pos({"steps": custom}, "lint_gate") == (0, pytest.approx((0 + 2 / 4) / 5))
    assert phone_runway.pos({"steps": custom}, "ci_green") == (0, pytest.approx((0 + 3 / 4) / 5))
    assert phone_runway.pos({"steps": custom}, "reviewed") == (1, pytest.approx((1 + 1 / 3) / 5))
    assert phone_runway.pos({"steps": custom}, "security_gate") == (1, pytest.approx((1 + 2 / 3) / 5))
    assert phone_runway.pos({"steps": custom}, "verified") == (3, pytest.approx((3 + 1 / 2) / 5))
    assert phone_runway.pos({"steps": custom}, "deploy") == (4, pytest.approx((4 + 1 / 2) / 5))

    # Empty steps, freeform, and unknown step with fallback all yield valid stages and positions in [0, 1]
    rows = [
        puck("empty", step="", steps=[], step_index=None, mr={"ref": "#10", "iid": 10}),
        puck("free", step="freeform", steps=[], step_index=None, mr={"ref": "#11", "iid": 11}),
        puck("fallback_idx", step="plan", steps=custom, step_index=4, mr={"ref": "#12", "iid": 12}),
        puck("fallback_prog", step="plan", steps=custom, step_index=None, progress=0.5, mr={"ref": "#13", "iid": 13}),
        puck("neg_idx", step="plan", steps=custom, step_index=-1, mr={"ref": "#14", "iid": 14}),
    ]
    out = phone_runway.runway({"pucks": rows}, [])["tracks"]
    assert len(out) == 5
    by_pr = {t["pr"]: t for t in out}
    for t in out:
        assert t["stage"] in phone_runway.STAGES
        assert 0.0 <= t["pos"] <= 1.0
    assert (by_pr[10]["stage"], by_pr[10]["pos"]) == ("Build", 0.05)
    assert (by_pr[11]["stage"], by_pr[11]["pos"]) == ("Build", 0.05)
    assert by_pr[12]["stage"] == "Review"  # custom[4] == "security_gate"
    assert by_pr[13]["stage"] == "Review"  # round(0.5 * 7) == 4 -> "security_gate"
    assert (by_pr[14]["stage"], by_pr[14]["pos"]) == ("Build", 0.05)


def test_sent_back_moves_and_waiting_wording():
    # Activity is stored newest-first, like ws_state.py writes it
    acts_back = [
        {"kind": "stage", "ts": NOW - 60, "summary": "3.4 verified/agent → 3.3 no_conflicts/agent"},
        {"kind": "stage", "ts": NOW - 600, "summary": "3.2 ci_green/ci → 3.4 verified/agent"},
        {"kind": "stage", "ts": NOW - 1200, "summary": "(new) → 3.2 ci_green/ci"},
    ]
    sent_back = puck("sent", step="no_conflicts", step_index=3, mr={"ref": "#20", "iid": 20}, activity=acts_back)
    dep_wait = puck(
        "dep",
        step="no_conflicts",
        step_index=3,
        mr={"ref": "#21", "iid": 21},
        owner="dependency",
        action="targets main: waiting on #12 to merge first (the goal says after #12)",
        activity=acts_back,
    )
    sibling = puck(
        "sib",
        step="ci_green",
        step_index=2,
        mr={"ref": "#22", "iid": 22},
        full_send_status="Waiting on sibling · stacked on base-ws (#12), which an agent is still changing",
    )
    parked = puck("pk", "quiet", step="ci_green", step_index=2, mr={"ref": "#23", "iid": 23}, hidden=True)

    tracks = {t["pr"]: t for t in phone_runway.runway({"pucks": [sent_back, dep_wait, sibling, parked]}, [])["tracks"]}
    assert tracks[20]["back"] is True and tracks[20]["at"] == NOW - 60 and len(tracks[20]["moves"]) == 3
    assert phone_runway.was_and_back(tracks[20]["moves"], tracks[20]["pos"], NOW - 300)[1] is True
    assert phone_runway.was_and_back(tracks[20]["moves"], tracks[20]["pos"], NOW - 30)[1] is False
    # Dependency-waiting change is never marked sent back, and uses #1188 wording
    assert (tracks[21]["back"], tracks[21]["waiting"], tracks[21]["say"]) == (False, True, "Waiting on #12 to merge")
    assert (tracks[22]["waiting"], tracks[22]["say"]) == (True, "Waiting on #12, which an agent is still changing")
    assert (tracks[23]["kind"], tracks[23]["say"]) == ("parked", "Parked. Nothing happens until you unpark it")


def test_no_paths_in_runway_response():
    snap = {
        "pucks": [puck("alpha", mr={"ref": "#5", "iid": 5})],
        "merged": [{
            "name": "beta",
            "path": "/srv/secret-trees/beta",
            "project": "acme/shop",
            "state": "done",
            "mr": {"iid": 4, "ref": "#4", "state": "merged", "title": "Done beta", "merged_at": "2026-12-28T09:00:00Z"},
        }],
    }
    raw = json.dumps(phone_runway.runway(snap, []))
    assert "/srv/secret-trees" not in raw and "secret-trees" not in raw


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_runway_matches_the_macs_rules():
    """Run one shared board fixture through both phone_runway.py and the real JS in app/dashboard.html."""
    custom_steps = ["mr_open", "lint_gate", "ci_green", "reviewed", "verified", "merge"]
    pucks = [
        puck("build_hi", step="mr_open", step_index=0, mr={"ref": "#50", "iid": 50, "title": "Draft: feat(ui): add track (#50)"}, full_send_since=NOW - 500),
        puck("build_lo", step="mr_open", step_index=0, mr={"ref": "#10", "iid": 10, "title": "fix: early bug"}, full_send_since=NOW - 900),
        puck(
            "custom_pre",
            step="ci_green",
            step_index=2,
            steps=custom_steps,
            mr={"ref": "#30", "iid": 30},
            activity=[
                {"kind": "stage", "ts": NOW - 100, "summary": "mr_open/agent → ci_green/ci"},
                {"kind": "stage", "ts": NOW - 500, "summary": "(new) → mr_open/agent"},
            ],
        ),
        puck("review_deciding", "queued", step="reviewed", step_index=1, deciding=True, mr={"ref": "#25", "iid": 25}),
        puck("check_parked", "quiet", step="ci_green", step_index=2, hidden=True, mr={"ref": "#26", "iid": 26}),
        puck("check_wait", "queued", step="ci_green", step_index=2, hidden=True, auto_parked=True, owner="dependency",
             action="parked until #99 merges", mr={"ref": "#27", "iid": 27}),
        puck("check_sib", step="ci_green", step_index=2, mr={"ref": "#28", "iid": 28},
             full_send_status="Waiting on sibling · stacked on base (#99), which an agent is still changing"),
        puck(
            "sent_back",
            step="no_conflicts",
            step_index=3,
            mr={"ref": "#31", "iid": 31},
            activity=[
                {"kind": "stage", "ts": NOW - 120, "summary": "verified/agent → no_conflicts/agent"},
                {"kind": "stage", "ts": NOW - 800, "summary": "ci_green/ci → verified/agent"},
                {"kind": "stage", "ts": NOW - 1500, "summary": "mr_open/agent → ci_green/ci"},
            ],
        ),
        puck("try_crashed", "crashed", step="verified", step_index=4, mr={"ref": "#40", "iid": 40}),
        puck("merge_raised", "raised", step="merge", step_index=5, action="same situation as last try", mr={"ref": "#41", "iid": 41}),
        puck("empty_steps", step="", steps=[], step_index=None, mr={"ref": "#5", "iid": 5}),
        # Non-driven and review rows must be excluded from tracks
        puck("manual", full_send=False, mr={"ref": "#60", "iid": 60}),
        puck("reviewer", step="review", mr={"ref": "#61", "iid": 61, "role": "review"}),
    ]
    merged_rows = [
        {
            "name": "m_all",
            "path": "/srv/secret-trees/m_all",
            "project": "acme/shop",
            "state": "done",
            "mr": {
                "iid": 101,
                "ref": "#101",
                "state": "merged",
                "title": "feat: full proof (#101)",
                "merged_at": "2026-12-28T10:30:00Z",
                "pipeline": "success",
                "approvals": 1,
                "verify": {
                    "phase": "pass",
                    "quality": {k: {"state": "full", "note": "ok"} for k in ("goal", "bugs", "reliability", "security", "speed", "design", "clean_code", "ux")},
                },
            },
        },
        {
            "name": "m_changed",
            "path": "/srv/secret-trees/m_changed",
            "project": "acme/shop",
            "state": "done",
            "mr": {
                "iid": 102,
                "ref": "#102",
                "state": "merged",
                "title": "fix: changed after tryout",
                "merged_at": "2026-12-28T09:30:00Z",
                "pipeline": "success",
                "approvals": 2,
                "verify": {
                    "phase": "verify",
                    "scores": {"goal_fit": {"score": 4.5, "note": "good"}, "surface_realism": {"score": 4.2, "note": "real"}},
                    "unproven": ["real iPhone"],
                    "gates": [{"name": "perf-gate", "ok": True}],
                },
            },
        },
        {
            "name": "m_none",
            "path": "/srv/secret-trees/m_none",
            "project": "acme/shop",
            "state": "done",
            "mr": {"iid": 103, "ref": "#103", "state": "merged", "title": "chore: unverified", "merged_at": "2026-12-28T08:30:00Z"},
        },
    ]
    snap = {"pucks": pucks, "merged": merged_rows}
    questions = [{"id": "q-build", "workspace": "build_lo", "repo": "acme/shop", "ts": NOW - 200}]
    since_points = [NOW - 2000, NOW - 400, NOW - 50]

    py = phone_runway.runway(snap, questions)

    js = "\n".join([
        "const cap = s => s.charAt(0).toUpperCase() + s.slice(1);",
        "const num = v => { const n = Number(v); return isFinite(n) ? n : 0; };",
        "const arr = v => Array.isArray(v) ? v : [];",
        "const short = (t, n) => { t = String(t || '').replace(/\\s+/g, ' ').trim(); return t.length > n ? t.slice(0, n - 1) + '…' : t; };",
        "const mrRef = mr => mr.ref || '!' + mr.iid;",
        _extract_stmt(PAGE, r"^const mrKey = .*?$"),
        _extract_stmt(PAGE, r"^const fsTwin = .*?$"),
        _extract_stmt(PAGE, r"^const deciding = .*?$"),
        _extract_stmt(PAGE, r"^function sayOf\(.*?\n"),
        "const isFS = p => !!p.full_send;",
        "const isParked = p => !!p.hidden;",
        _extract_stmt(PAGE, r"^const gone = .*?$"),
        _extract_stmt(PAGE, r"^const TRUNK = .*?$"),
        _extract_stmt(PAGE, r"^const goalTitle = .*?^\};"),
        _extract_block(PAGE, "function stepsOf("),
        _extract_block(PAGE, "function fsCur("),
        _extract_stmt(PAGE, r"^const FS_ST = .*?$"),
        _extract_stmt(PAGE, r"^const fsAsc = .*?$"),
        _extract_stmt(PAGE, r"^const RWY_STAGES = .*?$"),
        _extract_stmt(PAGE, r"^const RWY_AT = .*?$"),
        _extract_block(PAGE, "function rwyPos("),
        _extract_block(PAGE, "function rwyTrack("),
        _extract_stmt(PAGE, r"^const GOAL_SAY = .*?^\s*milestone:.*?;$"),
        _extract_stmt(PAGE, r"^const WAITS = .*?$"),
        _extract_stmt(PAGE, r"^const SIBLING = .*?$"),
        _extract_stmt(PAGE, r"^const waitSay = .*?$"),
        _extract_block(PAGE, "function goalPart("),
        _extract_stmt(PAGE, r"^const mergedTs = .*?$"),
        _extract_block(PAGE, "function runwayMerged("),
        _extract_stmt(PAGE, r"^const RWY_PROOF = .*?$"),
        _extract_block(PAGE, "function rwyProof("),
        _extract_block(PAGE, "function rwySum("),
        _extract_stmt(PAGE, r"^const sentBack = .*?$"),
        f"const snap = {json.dumps(snap)};",
        f"const qs = {json.dumps(questions)};",
        f"const sincePoints = {json.dumps(since_points)};",
        """
        const ui = {snap}, inView = () => true, rwyMem = () => ({cleared: []});
        const askOn = () => false, goalOff = live => live.some(p => p.state === "crashed") ? "Its agent stopped unexpectedly" : null;
        const asked = new Set(qs.map(q => `${q.repo}\\n${q.workspace}`));
        const waits = new Set(snap.pucks.filter(p => p.state === "needs").map(fsTwin));
        const live = snap.pucks.filter(p => isFS(p) && !gone(p) && p.step !== "review" && p.mr?.role !== "review" && p.mr?.state !== "closed");
        const tracks = live.map(p => ({p, t: rwyTrack(p, 0), part: goalPart(p, [], null, 0, waits, asked)}))
          .sort((a, b) => a.t.now - b.t.now || num(b.p.mr?.iid) - num(a.p.mr?.iid) || b.t.at - a.t.at || num(b.p.full_send_since) - num(a.p.full_send_since) || (fsTwin(a.p) < fsTwin(b.p) ? -1 : fsTwin(a.p) > fsTwin(b.p) ? 1 : 0));
        const jsTracks = tracks.map(({p, t, part}) => ({
          pr: p.mr?.iid ?? null,
          title: goalTitle(p),
          stage: RWY_STAGES[t.stage],
          pos: t.now,
          at: t.at,
          kind: part.parked ? "parked" : part.kind,
          say: part.say,
          since: sincePoints.map(s => { const ts = rwyTrack(p, s); return {was: ts.was, back: sentBack(part, ts)}; }),
        }));
        const jsMerged = runwayMerged().map(({k, p, ts}) => {
          const ps = rwyProof(p);
          return {
            id: k,
            title: goalTitle(p),
            at: Math.trunc(ts),
            checked: ps.filter(x => x.state === "full").length,
            part: ps.filter(x => x.state === "part").length,
            of: ps.length,
            summary: rwySum(ps),
          };
        });
        console.log(JSON.stringify({tracks: jsTracks, merged: jsMerged}));
        """,
    ])
    res = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20, check=False)
    assert res.returncode == 0, res.stderr[-800:]
    mac = json.loads(res.stdout)

    py_tracks = [
        {
            "pr": t["pr"],
            "title": t["title"],
            "stage": t["stage"],
            "pos": t["pos"],
            "at": t["at"],
            "kind": t["kind"],
            "say": t["say"],
            "since": [
                {
                    "was": phone_runway.was_and_back(t["moves"], t["pos"], s)[0],
                    "back": phone_runway.was_and_back(t["moves"], t["pos"], s)[1] and t["kind"] == "track" and not t["waiting"],
                }
                for s in since_points
            ],
        }
        for t in py["tracks"]
    ]
    assert py_tracks == mac["tracks"]
    assert [{k: m[k] for k in ("id", "title", "at", "checked", "part", "of", "summary")} for m in py["merged"]] == mac["merged"]
