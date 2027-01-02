"""Tests for scripts/brief.py: morning brief, EOD handoff, cheap model + template fallback, CLI, and diag privacy."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

# Isolate GREENLIGHT_HOME before importing repo modules so tests never touch ~/.greenlight.
_BOOT_HOME = tempfile.mkdtemp(prefix="gl-brief-boot-")
os.environ["GREENLIGHT_HOME"] = _BOOT_HOME

import audit  # noqa: E402
import brief  # noqa: E402
import chief_perms  # noqa: E402
import diag  # noqa: E402
import harness  # noqa: E402
import orchestrate  # noqa: E402

NOW = int(datetime(2026, 12, 16, 8, 30, 0, tzinfo=UTC).timestamp())


def _write_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seed_rich_morning(home: Path) -> None:
    """Populate scan rows, decisions, autonomy, logs, and tasks with realistic overnight activity."""
    # 2 merged PRs in last.json + 1 duplicate in log.jsonl + 1 cleanup-only merged + 1 old cleanup (must NOT count)
    rows = [
        {
            "name": "ws-merge-1",
            "project": "acme/api",
            "forge": "github",
            "mr": {"iid": 101, "ref": "#101", "state": "merged", "title": "Fix auth retry", "merged_at": _iso(NOW - 3 * 3600)},
            "next": {"step": "done", "owner": "done"},
        },
        {
            "name": "ws-merge-2",
            "project": "acme/web",
            "forge": "github",
            "mr": {"iid": 202, "ref": "#202", "state": "merged", "title": "Dark mode polish", "merged_at": _iso(NOW - 5 * 3600)},
            "next": {"step": "done", "owner": "done"},
        },
        {
            "name": "ws-moved-1",
            "project": "acme/api",
            "forge": "github",
            "mr": {"iid": 105, "ref": "#105", "state": "opened", "title": "Batch exports", "updated_at": _iso(NOW - 2 * 3600)},
            "next": {"step": "ready", "owner": "greenlight", "action": "Ready for review"},
        },
        {
            "name": "ws-agent-wait",
            "project": "acme/core",
            "forge": "github",
            "mr": {"iid": 301, "ref": "#301", "state": "opened", "title": "Refactor cache", "updated_at": _iso(NOW - 20 * 3600)},
            "next": {"step": "mr_open", "owner": "me", "action": "Answer agent question"},
            "agent": {"state": "waiting", "asking": {"question": "Keep legacy v1 cache endpoint?"}},
            "life": {"pile": "yours", "do": "Answer agent question"},
        },
        {
            "name": "ws-parked",
            "project": "acme/old",
            "forge": "github",
            "next": {"step": "parked", "owner": "parked", "action": "Parked"},
            "life": {"pile": "parked"},
        },
    ]
    _write_json(home / "last.json", {"ts": NOW - 60, "rows": rows})

    logs = [
        # Duplicate of ws-merge-1 (must dedupe to 1)
        {"ts": NOW - 3 * 3600, "ws": "ws-merge-1", "repo": "acme/api", "forge": "github", "mr": "#101",
         "did": "ran gh pr merge 101 --squash", "ok": True},
        # Third unique merge via cleanup
        {"ts": NOW - 4 * 3600, "name": "ws-merge-3", "repo": "acme/cli", "forge": "github",
         "reason": "PR #55 merged", "removed": True},
        # Fourth unique merge via orchestrator audit.py checked-merge with spaces in paths & positional forge
        {"ts": NOW - 2 * 3600, "ws": "ws-merge-4", "repo": "acme/ops", "forge": "github", "mr": "#88",
         "did": "ran /Applications/Py 3/bin/python3 /opt/Green Light/scripts/audit.py checked-merge github", "ok": True},
        # Cleanup of a PR that merged 5 days ago (cleanup.py writes merged_at in epoch ms!) -> must NOT count as overnight
        {"ts": NOW - 2 * 3600, "name": "ws-old-merge", "repo": "acme/cli", "forge": "github",
         "reason": "PR #12 merged", "removed": True, "merged_at": (NOW - 5 * 86400) * 1000},
        # Moved via dispatch for ws-moved-1 WITHOUT repo -> must dedupe against last.json's ws-moved-1!
        {"ts": NOW - 1 * 3600, "ws": "ws-moved-1", "mr": "#105",
         "did": "dispatched claude for verified", "step": "verified", "ok": True},
        # Moved via dispatch (unique workspace)
        {"ts": NOW - 2 * 3600, "ws": "ws-moved-2", "repo": "acme/worker", "forge": "github", "mr": "#77",
         "did": "dispatched codex for ci_green", "step": "ci_green", "ok": True},
        # Failed adoption (adopt.py logs no ok=False, only error + "adopt failed") -> must NOT count as moved!
        {"ts": NOW - 1 * 3600, "ws": "ws-bad-adopt", "project": "acme/worker",
         "did": "adopt failed", "error": "git worktree add failed"},
    ]
    _write_jsonl(home / "log.jsonl", logs)

    # 4 open decisions + 1 waiting row (ws-agent-wait) = 5 total waiting -> brief caps at 3!
    decs = [
        {
            "id": "d-merge",
            "ts": NOW - 4 * 3600,
            "kind": "merge-held",
            "workspace": "ws-land",
            "repo": "acme/api",
            "forge": "github",
            "mr": "#99",
            "step": "merge",
            "question": "Merge #99 to main now?",
            "options": ["Merge", "Hold"],
            "shown": ["Merge now", "Hold"],
            "answer": None,
            "closed": None,
        },
        {
            "id": "d-outage",
            "ts": NOW - 2 * 3600,
            "kind": "ci-outage",
            "workspace": "ws-ci",
            "repo": "acme/api",
            "question": "CI runners failing across 3 PRs — pause dispatches?",
            "options": ["Pause", "Keep trying"],
            "answer": None,
            "closed": None,
        },
        {
            "id": "d-review",
            "ts": NOW - 5 * 3600,
            "kind": "review-verdict",
            "workspace": "ws-rev",
            "repo": "acme/web",
            "mr": "#210",
            "question": "Approve review #210?",
            "options": ["Approve", "Request changes"],
            "answer": None,
            "closed": None,
        },
        {
            "id": "d-low",
            "ts": NOW - 1 * 3600,
            "kind": "goal",
            "workspace": "ws-low",
            "question": "Confirm goal for ws-low?",
            "options": ["Yes", "Edit"],
            "answer": None,
            "closed": None,
        },
        # Closed decision (must not show in waiting)
        {
            "id": "d-closed",
            "ts": NOW - 6 * 3600,
            "kind": "goal",
            "workspace": "ws-done",
            "question": "Already closed",
            "answer": None,
            "closed": "resolved: merged",
        },
        # Auto-answered overnight in decisions.jsonl (duped with autonomy.jsonl)
        {
            "id": "d-auto-1",
            "ts": NOW - 7 * 3600,
            "kind": "keep-draft",
            "workspace": "ws-draft",
            "question": "Keep draft?",
            "answer": "Keep draft",
            "answered": NOW - 6 * 3600,
            "answer_via": "auto",
            "closed": None,
        },
        # Auto-answered only in decisions.jsonl (no autonomy.jsonl line)
        {
            "id": "d-auto-2",
            "ts": NOW - 6 * 3600,
            "kind": "milestone",
            "workspace": "ws-ms",
            "question": "Set next milestone?",
            "answer": "v2.4",
            "answered": NOW - 5 * 3600,
            "answer_via": "auto",
            "closed": None,
        },
        # Plain auto-answer undone in autonomy.jsonl ONLY (decisions.jsonl has no undone field!) -> must NOT leak back
        {
            "id": "d-undone",
            "ts": NOW - 5 * 3600,
            "kind": "cleanup",
            "workspace": "ws-undo",
            "question": "Delete ws-undo?",
            "answer": "Delete",
            "answered": NOW - 4 * 3600,
            "answer_via": "auto",
            "closed": None,
        },
    ]
    _write_jsonl(home / "decisions.jsonl", decs)

    autos = [
        # Duplicate of d-auto-1
        {"id": "a-1", "ts": NOW - 6 * 3600, "act": "auto", "record": "d-auto-1", "kind": "keep-draft",
         "ws": ["ws-draft"], "choice": "Keep draft", "prob": 0.97, "text": "Keep draft?"},
        # Undone auto-decision -> must NOT appear
        {"id": "a-undone", "ts": NOW - 4 * 3600, "act": "auto", "record": "d-undone", "kind": "cleanup",
         "ws": ["ws-undo"], "choice": "Delete", "undone": NOW - 3 * 3600},
        # Loop hold -> held, not decided alone
        {"id": "a-held", "ts": NOW - 3 * 3600, "act": "held", "why": "loop", "kind": "agent-stuck",
         "ws": ["ws-loop"], "text": "Loop held"},
    ]
    _write_jsonl(home / "autonomy.jsonl", autos)

    tasks = {
        "tasks": [
            {
                "id": "t-due",
                "ts": NOW - 10 * 3600,
                "status": "open",
                "text": "Cut v2.4 release notes",
                "due": "2026-12-16",
                "watch": {"moved_at": NOW - 2 * 3600},
                "history": [{"ts": NOW - 10 * 3600, "note": "added"}],
            },
            {
                "id": "t-overdue",
                "ts": NOW - 48 * 3600,
                "status": "open",
                "text": "Rotate staging webhook secret",
                "due": "2026-12-15T18:00:00Z",
                "watch": {"moved_at": NOW - 3 * 3600},
                "history": [{"ts": NOW - 48 * 3600, "note": "added"}],
            },
            {
                "id": "t-stalled",
                "ts": NOW - 40 * 3600,
                "status": "waiting",
                "text": "Chase flaky integration shard",
                "due": None,
                "watch": {"moved_at": NOW - 30 * 3600, "stalled_at": NOW - 6 * 3600},
                "history": [{"ts": NOW - 40 * 3600, "note": "added"}],
            },
            {
                "id": "t-closed-recent",
                "ts": NOW - 36 * 3600,
                "status": "done",
                "text": "Land retry backoff PR",
                "evidence": "acme/api#101 merged",
                "history": [
                    {"ts": NOW - 36 * 3600, "note": "added"},
                    {"ts": NOW - 4 * 3600, "note": "closed: mr_merged"},
                ],
            },
            {
                "id": "t-closed-old",
                "ts": NOW - 72 * 3600,
                "status": "done",
                "text": "Old finished task",
                "evidence": "done long ago",
                "history": [
                    {"ts": NOW - 72 * 3600, "note": "added"},
                    {"ts": NOW - 48 * 3600, "note": "closed: manual"},
                ],
            },
        ]
    }
    _write_json(home / "tasks.json", tasks)


def test_morning_brief_all_sections_and_ranking():
    with tempfile.TemporaryDirectory() as td:
        home = Path(td)
        _seed_rich_morning(home)
        res = brief.generate("morning", state=home, now=NOW, use_model=False, tz=UTC)

        assert res["kind"] == "morning"
        assert res["empty"] is False
        assert res["source"] == "template"

        facts = res["facts"]
        assert facts["overnight"]["merged_count"] == 4  # deduped ws-merge-1, included checked-merge github, excluded ms ws-old-merge
        assert facts["overnight"]["moved_count"] == 2  # deduped ws-moved-1 across last.json+log.jsonl, excluded adopt failed & checked-merge
        assert facts["waiting"]["total"] == 5
        assert len(facts["waiting"]["decisions"]) == 3  # capped at 3
        assert facts["waiting"]["overflow"] == 2
        # Priority order: merge-held (#0) > agent-waiting (#1) > ci-outage (#2)
        assert [d["kind"] for d in facts["waiting"]["decisions"]] == ["merge-held", "agent-waiting", "ci-outage"]
        # Real decisions.jsonl `shown` is options list, never replaces `question`
        assert facts["waiting"]["decisions"][0]["question"] == "Merge #99 to main now?"
        assert facts["waiting"]["decisions"][0]["options"] == ["Merge now", "Hold"]

        assert len(facts["tasks"]["due_today"]) == 2
        assert facts["tasks"]["due_today"][0]["id"] == "t-overdue" and facts["tasks"]["due_today"][0]["overdue"] is True
        assert facts["tasks"]["due_today"][1]["id"] == "t-due" and facts["tasks"]["due_today"][1]["overdue"] is False
        assert [t["id"] for t in facts["tasks"]["stalled"]] == ["t-stalled"]
        assert [t["id"] for t in facts["tasks"]["closed_since_yesterday"]] == ["t-closed-recent"]

        assert facts["auto_decided"]["total"] == 2  # d-auto-1 deduped, d-undone excluded even though decisions.jsonl lacks undone

        md = res["markdown"]
        for heading in ("### Overnight", "### Waiting on you", "### Chief's tasks", "### Decided alone overnight"):
            assert heading in md, f"missing {heading!r} in:\n{md}"
        assert "4 merged, 2 moved" in md
        assert "+2 more waiting in the Desk." in md
        assert "Cut v2.4 release notes (due today)" in md
        assert "Rotate staging webhook secret (overdue)" in md
        assert "Chase flaky integration shard" in md
        assert "Land retry backoff PR" in md
        assert "keep-draft → Keep draft" in md
        assert "milestone → v2.4" in md
        assert res["headline"]
        assert res["spoken"].startswith("Good morning.")


def test_morning_empty_state_brief():
    with tempfile.TemporaryDirectory() as td:
        home = Path(td)
        rows = [
            {
                "name": f"ws-m{i}",
                "project": "acme/api",
                "forge": "github",
                "mr": {"iid": 400 + i, "ref": f"#{400 + i}", "state": "merged", "title": f"PR {i}", "merged_at": _iso(NOW - i * 1800)},
                "next": {"step": "done", "owner": "done"},
            }
            for i in range(1, 5)
        ]
        _write_json(home / "last.json", {"ts": NOW - 30, "rows": rows})
        res = brief.generate("morning", state=home, now=NOW, use_model=False, tz=UTC)

        assert res["empty"] is True
        assert res["headline"] == "Nothing needs you; 4 merged overnight"
        assert "Nothing needs you; 4 merged overnight" in res["markdown"]
        assert "Nothing needs you; 4 merged overnight" in res["spoken"]

    # Completely quiet overnight
    with tempfile.TemporaryDirectory() as td:
        res_quiet = brief.generate("morning", state=Path(td), now=NOW, use_model=False, tz=UTC)
        assert res_quiet["empty"] is True
        assert res_quiet["headline"] == "Nothing needs you; quiet overnight"


def test_handoff_all_sections_and_empty_state():
    with tempfile.TemporaryDirectory() as td:
        home = Path(td)
        _write_json(home / "automations.json", {
            "greenlight": {"schedule": "*/30 * * * *", "kind": "orchestrator", "enabled": True},
            "nightly-sweep": {"schedule": "0 2 * * *", "kind": "agentic", "prompt": "Sweep open PRs", "enabled": True},
            "paused-job": {"schedule": "0 3 * * *", "kind": "agentic", "prompt": "Paused sweep", "enabled": False},
        })
        _write_json(home / "last.json", {
            "ts": NOW,
            "rows": [
                {
                    "name": "ws-active",
                    "project": "acme/api",
                    "forge": "github",
                    "mr": {"iid": 501, "ref": "#501", "state": "opened"},
                    "next": {"step": "ci_green", "owner": "agent", "action": "Fix failing unit test"},
                    "agent": {"state": "working"},
                    "life": {"pile": "working"},
                },
                {
                    "name": "ws-mine",
                    "project": "acme/web",
                    "forge": "github",
                    "mr": {"iid": 502, "ref": "#502", "state": "opened"},
                    "next": {"step": "approved", "owner": "me", "action": "Needs your sign-off"},
                    "life": {"pile": "yours"},
                },
            ],
        })
        _write_json(home / "autonomy.json", {
            "auto": ["keep-draft", "milestone"],
            "written_bar": [{"repo": "acme/api", "kind": "ci", "bar": 0.9}],
            "loop_limit": 2,
        })
        _write_jsonl(home / "decisions.jsonl", [
            {"id": "d-hold", "ts": NOW - 600, "kind": "merge-held", "workspace": "ws-hold",
             "question": "Hold release PR until morning?", "answer": None, "closed": None},
        ])
        _write_json(home / "tasks.json", {
            "tasks": [
                {"id": "t-tmrw", "ts": NOW - 3600, "status": "open", "text": "Review deploy checklist",
                 "due": "2026-12-17", "watch": {"moved_at": NOW - 1000}, "history": []},
            ],
        })

        res = brief.generate("handoff", state=home, now=NOW, away_until="08:00", use_model=False, tz=UTC)
        assert res["kind"] == "handoff"
        assert res["empty"] is False
        facts = res["facts"]
        assert [a["name"] for a in facts["will_run"]["automations"]] == ["greenlight", "nightly-sweep"]
        assert [w["ws"] for w in facts["will_run"]["workspaces"]] == ["ws-active"]
        assert facts["will_decide"]["auto_kinds"] == ["keep-draft", "milestone"]
        assert facts["will_decide"]["written_bar_count"] == 1
        assert facts["held_for_morning"]["decisions_total"] == 2
        assert facts["held_for_morning"]["tasks_total"] == 1

        md = res["markdown"]
        assert "### Running overnight" in md
        assert "Automation: greenlight" in md
        assert "paused-job" not in md
        assert "acme/api#501" in md
        assert "### Chief may decide alone" in md
        assert "keep-draft, milestone" in md
        assert "### Held for the morning until 08:00" in md
        assert "Hold release PR until morning?" in md
        assert "Review deploy checklist" in md
        assert "End of day handoff." in res["spoken"]

    # Empty handoff
    with tempfile.TemporaryDirectory() as td:
        res_empty = brief.generate("handoff", state=Path(td), now=NOW, use_model=False, tz=UTC)
        assert res_empty["empty"] is True
        assert "Quiet night ahead" in res_empty["headline"]


def test_cheap_model_call_and_fallback():
    with tempfile.TemporaryDirectory() as td:
        home = Path(td)
        _seed_rich_morning(home)

        calls: list[str] = []

        def fake_ask_ok(prompt: str, timing: dict) -> str:
            calls.append(prompt)
            timing["harness"] = "claude"
            timing["model"] = "claude-haiku-5-5"
            return "```json\n" + json.dumps({
                "headline": "5 decisions waiting · 3 merged overnight",
                "markdown": "**Morning brief**\n\nCustom concise prose from Haiku.",
                "spoken": "Good morning. Three merged overnight and five decisions wait.",
            }) + "\n```"

        res_ok = brief.generate("morning", state=home, now=NOW, use_model=True, ask_fn=fake_ask_ok, tz=UTC)
        assert len(calls) == 1
        assert "untrusted data" in calls[0].lower()
        assert res_ok["source"] == "model"
        assert res_ok["headline"] == "5 decisions waiting · 3 merged overnight"
        assert "Custom concise prose from Haiku." in res_ok["markdown"]
        assert "Three merged overnight" in res_ok["spoken"]

        # Model returns empty string -> clean fallback to template
        res_down = brief.generate("morning", state=home, now=NOW, use_model=True, ask_fn=lambda _p, _t: "", tz=UTC)
        assert res_down["source"] == "template"
        assert "### Overnight" in res_down["markdown"]

        # Model raises exception -> clean fallback to template
        def fake_boom(_p: str, _t: dict) -> str:
            raise RuntimeError("network down")

        res_err = brief.generate("morning", state=home, now=NOW, use_model=True, ask_fn=fake_boom, tz=UTC)
        assert res_err["source"] == "template"
        assert "### Waiting on you" in res_err["markdown"]

        # Non-JSON / CLI refusal prose and non-string JSON fields fall back safely to template
        res_refusal = brief.generate(
            "morning", state=home, now=NOW, use_model=True,
            ask_fn=lambda _p, _t: "Error: API usage limit exceeded, please retry later.", tz=UTC,
        )
        assert res_refusal["source"] == "template"
        assert "### Overnight" in res_refusal["markdown"]

        res_bad_types = brief.generate(
            "morning", state=home, now=NOW, use_model=True,
            ask_fn=lambda _p, _t: json.dumps({"headline": ["not-a-str"], "markdown": ["not-a-str"], "spoken": 123}),
            tz=UTC,
        )
        assert res_bad_types["source"] == "template"

        # Harness cheap-model slot routing for "brief"
        assert harness.default_model_for("claude", "brief")[0] == harness.HAIKU


def test_privacy_no_private_text_in_diag_or_bundle():
    with tempfile.TemporaryDirectory() as td:
        home = Path(td)
        old_env = os.environ.get("GREENLIGHT_HOME")
        old_leak = diag._leak
        os.environ["GREENLIGHT_HOME"] = str(home)
        diag._leak = False
        try:
            canaries = [
                "SecretProjectOrion",
                "ws-top-secret-alpha",
                "Confidential payment migration PR",
                "Should we deploy TopSecretVault to prod?",
                "Promise to call Alice about SecretKeyRotation",
                "AutoChoiceSecretWord",
            ]
            (home / "leak.re").write_text("SecretProjectOrion\nTopSecretVault\n", encoding="utf-8")
            _write_json(home / "last.json", {
                "ts": NOW,
                "rows": [{
                    "name": canaries[1],
                    "project": f"org/{canaries[0]}",
                    "forge": "github",
                    "mr": {"iid": 9, "ref": "#9", "state": "merged", "title": canaries[2], "merged_at": _iso(NOW - 3600)},
                    "next": {"step": "done", "owner": "done"},
                }],
            })
            _write_jsonl(home / "decisions.jsonl", [{
                "id": "d-priv", "ts": NOW - 1800, "kind": "merge-held", "workspace": canaries[1],
                "repo": f"org/{canaries[0]}", "question": canaries[3], "answer": None, "closed": None,
            }])
            _write_jsonl(home / "autonomy.jsonl", [{
                "id": "a-priv", "ts": NOW - 1800, "act": "auto", "record": "d-a", "kind": "milestone",
                "ws": [canaries[1]], "choice": canaries[5], "text": canaries[3],
            }])
            _write_json(home / "tasks.json", {
                "tasks": [{
                    "id": "t-priv", "ts": NOW - 3600, "status": "open", "text": canaries[4],
                    "due": "2026-12-16", "watch": {"moved_at": NOW - 1000}, "history": [],
                }],
            })

            res_m = brief.generate("morning", state=home, now=NOW, use_model=False, record=True, tz=UTC)
            res_h = brief.generate("handoff", state=home, now=NOW, use_model=False, record=True, tz=UTC)
            assert canaries[2] in res_m["markdown"]
            assert canaries[3] in res_h["markdown"]

            # brief.json is private 0600
            brief_file = home / "brief.json"
            assert brief_file.exists()
            assert stat.S_IMODE(brief_file.stat().st_mode) == 0o600

            # diag/events.jsonl must contain zero canary strings and zero dropped fields
            events_path = home / "diag" / "events.jsonl"
            raw_diag = events_path.read_text(encoding="utf-8")
            for c in canaries:
                assert c not in raw_diag, f"private text {c!r} leaked into diag!"
            evs = [json.loads(line) for line in raw_diag.splitlines() if line.strip()]
            brief_evs = [e for e in evs if e.get("kind") == "brief"]
            assert len(brief_evs) == 2
            assert {e["op"] for e in brief_evs} == {"morning", "handoff"}
            for e in brief_evs:
                assert e.get("ok") is True
                assert not e.get("dropped"), f"unexpected dropped fields in diag event: {e}"
                assert e.get("source") == "template"

            # diag.bundle() must never include brief.json or any private canary string
            bundle_text = json.dumps(diag.bundle(after=0))
            for c in canaries:
                assert c not in bundle_text, f"private text {c!r} leaked into diag.bundle()!"

            # KNOWN_KINDS includes both brief notification kinds
            assert "morning-brief" in diag.KNOWN_KINDS
            assert "eod-handoff" in diag.KNOWN_KINDS
        finally:
            if old_env is None:
                os.environ.pop("GREENLIGHT_HOME", None)
            else:
                os.environ["GREENLIGHT_HOME"] = old_env
            diag._leak = old_leak


def test_cli_round_trip_and_malformed_inputs():
    with tempfile.TemporaryDirectory() as td:
        home = Path(td)
        # Seed malformed inputs alongside valid data
        (home / "decisions.jsonl").write_text("not-json\n[]\n" + json.dumps({
            "id": "d1", "ts": NOW - 1200, "kind": "merge-held", "workspace": "ws-ok",
            "question": "Ship it?", "answer": None, "closed": None,
        }) + "\n", encoding="utf-8")
        (home / "log.jsonl").write_text("{bad\n" + json.dumps({"ts": 99999999999999, "did": "ran gh pr merge 1", "ok": True}) + "\n", encoding="utf-8")
        _write_json(home / "tasks.json", {"tasks": "corrupt"})

        env = os.environ | {"GREENLIGHT_HOME": str(home)}
        p1 = subprocess.run(
            [sys.executable, str(SCRIPTS / "brief.py"), "morning", "--json", "--no-model", "--record"],
            capture_output=True, text=True, check=True, env=env,
        )
        out1 = json.loads(p1.stdout)
        assert out1["kind"] == "morning"
        assert out1["facts"]["waiting"]["total"] == 1
        assert out1["facts"]["overnight"]["merged_count"] == 0  # ms timestamp ignored safely

        p2 = subprocess.run(
            [sys.executable, str(SCRIPTS / "brief.py"), "show", "--json"],
            capture_output=True, text=True, check=True, env=env,
        )
        shown = json.loads(p2.stdout)
        assert shown["kind"] == "morning"
        assert shown["markdown"] == out1["markdown"]

        p3 = subprocess.run(
            [sys.executable, str(SCRIPTS / "brief.py"), "handoff", "--json", "--no-model", "--away-until", "08:00"],
            capture_output=True, text=True, check=True, env=env,
        )
        out3 = json.loads(p3.stdout)
        assert out3["kind"] == "handoff"
        assert "until 08:00" in out3["markdown"]

        # Only strictly read-only brief.py show is permitted in Chief's safe profile (never morning/handoff --record)
        assert "brief.py show" in chief_perms.SCRIPT_READS
        assert "brief.py morning" not in chief_perms.SCRIPT_READS
        assert "brief.py handoff" not in chief_perms.SCRIPT_READS


def test_multi_workspace_decisions_dst_and_malformed_fields():
    with tempfile.TemporaryDirectory() as td:
        home = Path(td)
        # Multi-workspace decision stores `workspaces` as list of situation dicts + `workspace: None`
        _write_json(home / "last.json", {
            "ts": NOW,
            "rows": [
                {"name": "ws-grp-a", "project": "acme/api", "next": {"step": "merge", "owner": "me"}, "life": {"pile": "yours"}},
                {"name": "ws-grp-b", "project": "acme/api", "next": {"step": "merge", "owner": "me"}, "life": {"pile": "yours"}},
                # Malformed non-dict `next` must never crash
                {"name": "ws-bad-next", "project": "acme/api", "mr": {"iid": 9, "state": "opened", "updated_at": _iso(NOW - 600)}, "next": "bad"},
            ],
        })
        _write_jsonl(home / "decisions.jsonl", [{
            "id": "d-grp", "ts": NOW - 1000, "kind": "merge-held", "workspace": None,
            "workspaces": [{"workspace": "ws-grp-a", "repo": "acme/api"}, {"workspace": "ws-grp-b", "repo": "acme/api"}],
            "question": "Merge both PRs?", "options": "not-a-list", "answer": None, "closed": None,
        }])
        _write_json(home / "autonomy.json", {
            "auto": ["signoff", "merge-held", "milestone"],
            "loop_limit": -5,
        })
        _write_json(home / "config.json", {"autonomy": {"loop_limit": 4}})

        res_m = brief.generate("morning", state=home, now=NOW, use_model=False, tz=UTC)
        # ws-grp-a and ws-grp-b are covered by d-grp -> exactly 1 waiting decision, no duplicates
        assert res_m["facts"]["waiting"]["total"] == 1
        assert res_m["facts"]["waiting"]["decisions"][0]["ws"] == "ws-grp-a"
        assert res_m["facts"]["waiting"]["decisions"][0]["options"] == []

        # Handoff filters human gates (signoff, merge-held) out of auto_kinds and falls back from invalid loop_limit to config.json (4)
        res_h = brief.generate("handoff", state=home, now=NOW, use_model=False, tz=UTC)
        assert res_h["facts"]["will_decide"]["auto_kinds"] == ["milestone"]
        assert res_h["facts"]["will_decide"]["loop_limit"] == 4

        # Malformed non-list `auto` scalar doesn't crash or split characters; loop_limit=11 accepted and >11 clamped to 11
        _write_json(home / "autonomy.json", {"auto": "keep-draft", "loop_limit": 11})
        res_h2 = brief.generate("handoff", state=home, now=NOW, use_model=False, tz=UTC)
        assert res_h2["facts"]["will_decide"]["auto_kinds"] == []
        assert res_h2["facts"]["will_decide"]["loop_limit"] == 11

        _write_json(home / "autonomy.json", {"loop_limit": 25})
        res_h3 = brief.generate("handoff", state=home, now=NOW, use_model=False, tz=UTC)
        assert res_h3["facts"]["will_decide"]["loop_limit"] == 11

        # Reused workspace with interleaved repo-less logs (#10 then #11) must dedupe #11 against repo-bearing row #11
        _write_jsonl(home / "log.jsonl", [
            {"ts": NOW - 3600, "ws": "ws-reused-m", "mr": "#20", "did": "ran gh pr merge 20", "ok": True},
            {"ts": NOW - 1800, "ws": "ws-reused-m", "mr": "#21", "did": "ran gh pr merge 21", "ok": True},
            {"ts": NOW - 3000, "ws": "ws-reused-mv", "mr": "#10", "did": "dispatched codex for ci_green", "ok": True},
            {"ts": NOW - 900, "ws": "ws-reused-mv", "mr": "#11", "did": "auto-verified", "ok": True},
        ])
        _write_jsonl(home / "decisions.jsonl", [{
            "id": "d-bad-ws", "ts": NOW - 600, "kind": "goal", "workspace": None,
            "workspaces": [{"workspace": 123, "name": "ws-real"}],
            "question": "Check ws?", "answer": None, "closed": None,
        }])
        reused_rows = [
            {"name": "ws-reused-m", "project": "acme/api", "forge": "github",
             "mr": {"iid": 21, "ref": "#21", "state": "merged", "title": "Second merge", "merged_at": _iso(NOW - 1200)}},
            {"name": "ws-reused-mv", "project": "acme/api", "forge": "github",
             "mr": {"iid": 11, "ref": "#11", "state": "opened", "title": "Second move", "updated_at": _iso(NOW - 1200)},
             "next": {"step": "ready", "owner": "greenlight"}},
        ]
        res_m2 = brief.generate("morning", state=home, now=NOW, use_model=False, rows=reused_rows, tz=UTC)
        assert res_m2["facts"]["overnight"]["merged_count"] == 2
        assert {m["mr"] for m in res_m2["facts"]["overnight"]["merged_highlights"]} == {"#20", "#21"}
        assert res_m2["facts"]["overnight"]["moved_count"] == 2
        assert {m["mr"] for m in res_m2["facts"]["overnight"]["moved_highlights"]} == {"#10", "#11"}
        assert res_m2["facts"]["waiting"]["decisions"][0]["ws"] == "ws-real"

    # DST fall-back morning (2026-11-01 00:30 EDT in America/New_York): date-only task due 2026-11-01 must NOT be dropped
    with tempfile.TemporaryDirectory() as td:
        home = Path(td)
        ny = ZoneInfo("America/New_York")
        fall_back_now = int(datetime(2026, 11, 1, 0, 30, 0, tzinfo=ny).timestamp())
        _write_json(home / "tasks.json", {
            "tasks": [{
                "id": "t-dst", "ts": fall_back_now - 3600, "status": "open",
                "text": "Ship DST release", "due": "2026-11-01",
                "watch": {"moved_at": fall_back_now - 600}, "history": [],
            }],
        })
        res_dst = brief.generate("morning", state=home, now=fall_back_now, use_model=False, tz=ny)
        assert [t["id"] for t in res_dst["facts"]["tasks"]["due_today"]] == ["t-dst"]


def test_last_handoff_window_used_for_next_morning():
    with tempfile.TemporaryDirectory() as td:
        home = Path(td)
        # Handoff recorded 10 hours ago -> merges 12 hours ago are before handoff, merges 4 hours ago are after
        _write_json(home / "brief.json", {"last_handoff_ts": NOW - 10 * 3600})
        _write_json(home / "last.json", {
            "ts": NOW,
            "rows": [
                {"name": "ws-before", "project": "acme/api", "forge": "github",
                 "mr": {"iid": 1, "ref": "#1", "state": "merged", "merged_at": _iso(NOW - 12 * 3600)}},
                {"name": "ws-after", "project": "acme/api", "forge": "github",
                 "mr": {"iid": 2, "ref": "#2", "state": "merged", "merged_at": _iso(NOW - 4 * 3600)}},
            ],
        })
        res = brief.generate("morning", state=home, now=NOW, use_model=False, tz=UTC)
        assert res["facts"]["overnight"]["merged_count"] == 1
        assert res["facts"]["overnight"]["merged_highlights"][0]["ws"] == "ws-after"


def _seed_home(home: Path, files: dict[str, object]) -> Path:
    for name, obj in files.items():
        if name.endswith(".jsonl"):
            _write_jsonl(home / name, obj)  # type: ignore[arg-type]
        else:
            _write_json(home / name, obj)
    return home


def _handoff(files: dict[str, object], now: int = NOW, tz: object = UTC) -> dict:
    with tempfile.TemporaryDirectory(prefix="gl-brief-truths-") as td:
        return brief.collect_handoff_facts(state=_seed_home(Path(td), files), now=now, tz=tz)


def _morning(files: dict[str, object]) -> dict:
    with tempfile.TemporaryDirectory(prefix="gl-brief-truths-") as td:
        return brief.collect_morning_facts(state=_seed_home(Path(td), files), now=NOW, since=NOW - 16 * 3600, tz=UTC)


def test_handoff_names_everything_greenlight_may_decide():
    members = {"/w/a": {"name": "a", "local": False}, "/w/joining": {"name": "j", "joining": True, "local": False}, "/w/null": None, "/w/empty": {}}
    facts = _handoff({
        "autonomy.json": {
            "auto": [],
            "deadline": ["Agent_Waiting", "agent-waiting", "merge-held", "delete-workspace"],
            "promotions": [
                {"kind": "agent-stuck", "repo": "acme/api", "risk": "medium"},
                {"kind": "merge-held", "repo": "acme/api", "risk": "low"},
            ],
        },
        "fullsend.json": {"members": members},
    })
    assert facts["will_decide"]["deadline_kinds"] == ["agent-waiting"]
    assert facts["will_decide"]["promotions"] == [{"kind": "agent-stuck", "repo": "acme/api", "risk": "medium"}]
    assert facts["will_decide"]["full_send_workspaces"] == 1
    out = brief._render_handoff_template(facts)
    assert "Repo promotions: agent-stuck in acme/api." in out["markdown"]
    assert "First option taken when the deadline passes: agent-waiting." in out["markdown"]
    assert "Full send: questions about its 1 workspace," in out["markdown"]
    assert "will not decide anything alone" not in out["spoken"]
    assert "agent-stuck in acme/api" in out["spoken"]
    assert "deadline: agent-waiting" in out["headline"]
    assert "Full send: 1 workspace" in out["headline"]

    # Even with min_confidence=1.0, active Full send members still get known-kind Tier 1 proposals;
    # only invalid/joining entries yield 0.
    at_one = _handoff({"config.json": {"orchestrator": {"min_confidence": 1.0}}, "fullsend.json": {"members": members}})
    assert at_one["will_decide"]["full_send_workspaces"] == 1
    bad_only = _handoff({"fullsend.json": {"members": {"/w/j": {"name": "j", "joining": True, "local": False}, "/w/x": None, "/w/e": {}}}})
    assert bad_only["will_decide"]["full_send_workspaces"] == 0
    assert bad_only["empty"] is True

    # Repo-scoped promotion alone makes handoff non-empty and accurately reported in all views
    promo_only = _handoff({"autonomy.json": {"promotions": [{"kind": "agent-stuck", "repo": "acme/api", "risk": "medium"}]}})
    assert promo_only["empty"] is False
    promo_out = brief._render_handoff_template(promo_only)
    assert "Repo promotions: agent-stuck in acme/api." in promo_out["markdown"]
    assert "will not decide anything alone" not in promo_out["spoken"]
    assert "agent-stuck (acme/api)" in promo_out["headline"]

    # Two promotions in a short headline are counted, not cut to the first
    two = _handoff({"autonomy.json": {"promotions": [{"kind": "agent-stuck", "repo": r, "risk": "low"} for r in ("acme/api", "acme/web")]}})
    assert brief._render_handoff_template(two)["headline"] == "2 repo promotions"

    # Auto kinds + multiple promotions + deadline + Full send + running + held:
    # headline mentions promotions alongside auto kinds, keeps held count intact within MAX_HEADLINE_CHARS,
    # spoken notes overflow, and _diag_counts deduplicates overlapping auto/deadline kinds.
    many_promos = [{"kind": "agent-stuck", "repo": f"acme-platform/service-{i}", "risk": "medium"} for i in range(6)]
    full_facts = _handoff({
        "autonomy.json": {
            "auto": ["agent-stuck", "keep-draft", "milestone"],
            "deadline": ["agent-stuck", "agent-waiting", "keep-draft"],
            "promotions": many_promos,
        },
        "fullsend.json": {"members": {"/w/a": {"name": "a", "local": False}, "/w/b": {"name": "b", "local": False}}},
        "last.json": {"rows": [
            {"name": f"run-{i}", "project": "acme/api", "next": {"owner": "agent", "step": "ci_green"},
             "agent": {"state": "working"}, "life": {"pile": "working"}}
            for i in range(3)
        ]},
        "tasks.json": {"tasks": [
            {"id": f"t{i}", "ts": NOW - 60, "status": "open", "text": f"Task {i}", "due": "2026-12-17", "history": []}
            for i in range(4)
        ]},
    })
    full_out = brief._render_handoff_template(full_facts)
    assert len(full_out["headline"]) <= brief.MAX_HEADLINE_CHARS, full_out["headline"]
    assert "4 held for the morning" in full_out["headline"], full_out["headline"]
    assert "6 repo promotions" in full_out["headline"], full_out["headline"]
    assert "Full send: 2 workspaces" in full_out["headline"], full_out["headline"]
    assert "and 3 more" in full_out["spoken"], full_out["spoken"]
    assert "(+1 more)" in full_out["markdown"], full_out["markdown"]
    # 4 unique auto|deadline kinds + 6 promotions + 2 Full send workspaces = 12
    assert brief._diag_counts("handoff", full_facts)["auto_n"] == 12

    # Orphaned written_bar without Full send members does not cause markdown/spoken to disagree
    bar_only = _handoff({
        "autonomy.json": {"written_bar": [{"repo": "acme/api", "kinds": ["ci"], "min": 0.9}]},
        "last.json": {"rows": [{"name": "w1", "project": "acme/api", "next": {"owner": "agent", "step": "ci_green"},
                                "agent": {"state": "working"}, "life": {"pile": "working"}}]},
    })
    bar_out = brief._render_handoff_template(bar_only)
    assert "Nothing — all decisions wait for you." in bar_out["markdown"]
    assert "I will not decide anything alone overnight." in bar_out["spoken"]
    # and on its own it decides nothing, so the handoff has nothing to say
    assert _handoff({"autonomy.json": {"written_bar": [{"repo": "acme/api", "kinds": ["ci"], "min": 0.9}]}})["empty"] is True


def test_handoff_leaves_out_full_send_members_whose_work_is_over():
    def count(row: dict | None = None, **member: object) -> int:
        m = {"name": "fix", "id": "old", "branch": "fix", "local": False, **member}
        rows = [{"name": "fix", "path": "/w/a", "id": "old", "branch": "fix", **row}] if row is not None else []
        return _handoff({"fullsend.json": {"members": {"/w/a": m}}, "last.json": {"rows": rows}})["will_decide"]["full_send_workspaces"]

    assert count({}) == 1
    assert count() == 1  # another host's workspace, offline for this scan
    assert count({"id": "new"}) == 0  # another worktree at the same path
    assert count({"branch": "other"}) == 0
    assert count({"mr": {"iid": 1, "state": "merged"}}) == 0
    assert count(local=True) == 0  # its folder is gone
    assert count({"goal": "Fix it (parked)"}) == 0
    for bad in ({"goal": 42}, {"comment": 42}, {"branch": 42}, {"mr": "x"}, {"mr": {"source_branch": 42}}):
        assert count(bad) == 1, bad  # a damaged row never loses the handoff


def test_spoken_handoff_keeps_the_held_count_with_long_repo_names():
    kinds = ["agent-stuck", "agent-waiting", "keep-draft", "milestone"]
    for size in (20, 47, 60, 160):
        facts = _handoff({
            "autonomy.json": {"auto": kinds, "deadline": kinds, "promotions": [
                {"kind": "agent-stuck", "repo": f"acme/{i}{'a' * size}", "risk": "low"} for i in range(7)]},
            "fullsend.json": {"members": {"/w/a": {"name": "a", "local": False}}},
            "tasks.json": {"tasks": [{"id": "t", "ts": NOW - 60, "status": "open", "text": "T", "due": "2026-12-17", "history": []}]},
        })
        facts["away_until"] = "08:00"
        out = brief._render_handoff_template(facts)
        assert out["spoken"].endswith("1 item is held for the morning until 08:00."), (size, out["spoken"])
        assert len(out["spoken"]) <= brief.MAX_SPOKEN_CHARS
        assert ("7 repo promotions" in out["spoken"]) == (size > 47), (size, out["spoken"])
        assert "(+2 more)" in out["markdown"]
        assert (len(facts["will_decide"]["promotions"]), facts["will_decide"]["promotions_total"]) == (5, 7)


def test_morning_lists_answers_given_at_a_deadline():
    facts = _morning({
        "autonomy.jsonl": [{"id": "a1", "ts": NOW - 7200, "act": "deadline", "record": "d1", "kind": "agent-waiting",
                            "choice": "Restart the agent"}],
        "decisions.jsonl": [
            {"id": "d1", "ts": NOW - 20000, "kind": "agent-waiting", "workspace": "ws-a", "question": "Stuck?",
             "answer": "Restart the agent", "answered": NOW - 7200, "answer_via": "deadline"},
            {"id": "d2", "ts": NOW - 20000, "kind": "agent-waiting", "workspace": "ws-b", "question": "Stuck?",
             "answer": "Leave it", "answered": NOW - 7200, "answer_via": "deadline"}]})
    assert sorted(a["choice"] for a in facts["auto_decided"]["items"]) == ["Leave it", "Restart the agent"]


def test_same_named_workspaces_of_two_repos_stay_apart():
    def row(repo: str, **kw: object) -> dict:
        return {"name": "fix-login", "project": repo, "forge": "github", **kw}

    yours = {"next": {"owner": "me", "step": "approved", "action": "Approve"}, "life": {"pile": "yours"}}
    waiting = _morning({
        "last.json": {"rows": [row("acme/api", **yours), row("acme/web", **yours)]},
        "decisions.jsonl": [{"id": "d1", "ts": NOW - 60, "kind": "merge-held", "workspace": "fix-login", "repo": "acme/api",
                             "question": "Merge it?"}]})["waiting"]
    assert waiting["total"] == 2, waiting  # the question about api, and web's own turn

    # Grouped decision covering same-named workspaces in two repos covers BOTH scan rows
    grouped_both = _morning({
        "last.json": {"rows": [row("acme/api", **yours), row("acme/web", **yours)]},
        "decisions.jsonl": [{"id": "d2", "ts": NOW - 60, "kind": "merge-held", "workspace": "fix-login", "repo": None,
                             "workspaces": [{"workspace": "fix-login", "repo": "acme/api"},
                                            {"workspace": "fix-login", "repo": "acme/web"}],
                             "question": "Merge both?"}]})["waiting"]
    assert grouped_both["total"] == 1, grouped_both

    # Grouped decision with shared top-level repo and malformed workspace field keeps repo scoped
    grouped_shared = _morning({
        "last.json": {"rows": [row("acme/api", **yours), row("acme/web", **yours)]},
        "decisions.jsonl": [{"id": "d3", "ts": NOW - 60, "kind": "goal", "repo": "acme/api",
                             "workspaces": [{"workspace": 123, "name": "fix-login"}, "other"],
                             "question": "Check api?"}]})["waiting"]
    assert grouped_shared["total"] == 2, grouped_shared

    # Unscoped + repo-scoped entries for the same workspace prefer the scoped pair in either order
    for entries in (["fix-login", {"workspace": "fix-login", "repo": "acme/api"}],
                    [{"workspace": "fix-login", "repo": "acme/api"}, "fix-login"]):
        ordered = _morning({
            "last.json": {"rows": [row("acme/api", **yours), row("acme/web", **yours)]},
            "decisions.jsonl": [{"id": "d4", "ts": NOW - 60, "kind": "goal", "workspaces": entries,
                                 "question": "Check api?"}]})["waiting"]
        assert ordered["total"] == 2, (entries, ordered)

    def merged(iid: int) -> dict:
        return {"mr": {"iid": iid, "ref": f"#{iid}", "state": "merged", "merged_at": _iso(NOW - 3600)}}

    both = _morning({"last.json": {"rows": [row("acme/api", **merged(1)), row("acme/web", **merged(1))]}})
    assert both["overnight"]["merged_count"] == 2, both["overnight"]

    # MR-less merged and moved logs for same-named workspaces across two repos stay apart
    no_mr = _morning({
        "log.jsonl": [
            {"ts": NOW - 3600, "ws": "fix-login", "repo": "acme/api", "removed": True, "reason": "no MR/PR, branch merged"},
            {"ts": NOW - 3500, "ws": "fix-login", "repo": "acme/web", "removed": True, "reason": "no MR/PR, branch merged"},
        ],
    })
    assert no_mr["overnight"]["merged_count"] == 2, no_mr["overnight"]

    # Merged in acme/api must not suppress moved in acme/web (both with and without MR numbers)
    merged_and_moved = _morning({
        "last.json": {"rows": [
            row("acme/api", **merged(1)),
            row("acme/web", mr={"iid": 1, "ref": "#1", "state": "opened", "updated_at": _iso(NOW - 1800)},
                next={"step": "ci_green", "owner": "agent"}),
        ]},
        "log.jsonl": [
            {"ts": NOW - 3600, "ws": "no-pr", "repo": "acme/api", "removed": True, "reason": "no MR/PR, branch merged"},
            {"ts": NOW - 1800, "ws": "no-pr", "repo": "acme/web", "did": "dispatched codex", "step": "ci_green"},
            {"ts": NOW - 1700, "ws": "both-moved", "repo": "acme/api", "did": "dispatched codex", "step": "mr_open"},
            {"ts": NOW - 1600, "ws": "both-moved", "repo": "acme/web", "did": "dispatched codex", "step": "mr_open"},
        ],
    })
    assert merged_and_moved["overnight"]["merged_count"] == 2, merged_and_moved["overnight"]
    assert merged_and_moved["overnight"]["moved_count"] == 4, merged_and_moved["overnight"]


def test_moves_the_orchestrator_logs_stay_apart_by_repo():
    """Lines from the real writers, not hand-made ones: a move in one repo isn't its namesake's in another."""
    def row(repo: str, ws: str) -> dict:
        return {"name": ws, "card": f"{repo}-{ws}".replace("/", "-"), "id": f"{repo}:{ws}", "path": f"/w/{repo}/{ws}", "project": repo,
                "forge": "github", "comment": "", "next": {"step": "mr_open", "owner": "agent", "action": "open a PR"}}

    def dispatched(r: dict) -> None:
        orchestrate._record_dispatch_success(r, r["name"], {"sig": "s"}, r["card"], "", "codex", None, "tok", None, [], [])

    def backfilled(r: dict) -> None:
        orchestrate._act_goal(r, r["name"], {"goal": "Fix it"}, "", None)

    def reviewed(r: dict) -> None:
        full = {**r, "mr": {"iid": 7, "ref": "#7", "sha": "abc12345", "target_branch": "main", "state": "opened"}}
        orchestrate._act_rereview(full, r["name"], {"sha": "abc12345", "target": "main"})

    with tempfile.TemporaryDirectory(prefix="gl-brief-moves-") as td:
        log = Path(td) / "log.jsonl"
        with (mock.patch.object(orchestrate, "LOG", log, create=True), mock.patch.object(orchestrate, "record_dispatch", return_value="tok"),
              mock.patch.object(orchestrate, "live_worktree", side_effect=lambda r, *_a: dict(r)),
              mock.patch.object(audit, "merge_audit", return_value={"ok": True, "failed": []})):
            for act in (dispatched, backfilled, reviewed):
                for repo in ("acme/api", "acme/web"):
                    act(row(repo, act.__name__))
        lines = [json.loads(line) for line in log.read_text().splitlines()]
        assert [(e["ws"], e["repo"]) for e in lines] == [
            (ws, repo) for ws in ("dispatched", "backfilled", "reviewed") for repo in ("acme/api", "acme/web")], lines
        now = int(time.time()) + 1
        overnight = brief.collect_morning_facts(state=Path(td), now=now, since=now - 3600, tz=UTC)["overnight"]
        assert overnight["moved_count"] == 6, overnight


def test_each_task_once_and_the_rest_counted():
    late = _iso(NOW - 48 * 3600)[:10]
    old = {"ts": NOW - 9 * 86400, "status": "open", "due": late, "watch": {"moved_at": NOW - 9 * 86400}, "history": []}
    facts = _morning({"tasks.json": {"tasks": [{"id": f"t{i}", "text": f"Task {i}", **old} for i in range(8)]}})
    assert (facts["tasks"]["due_today_total"], facts["tasks"]["stalled_total"]) == (8, 0)
    assert "+3 more due." in brief._render_morning_template(facts)["markdown"]
    # Singular overflow in handoff held tasks says "+1 more task." not "+1 more tasks."
    six = _handoff({"tasks.json": {"tasks": [{"id": f"t{i}", "text": f"Task {i}", **old} for i in range(6)]}})
    assert "+1 more task." in brief._render_handoff_template(six)["markdown"]


def test_handoff_lists_only_automations_that_run_overnight():
    def job(schedule: str, *, prompt: str | None = "Run nightly sweep") -> dict:
        cfg: dict[str, object] = {"schedule": schedule, "kind": "agentic", "enabled": True}
        if prompt is not None:
            cfg["prompt"] = prompt
        return cfg

    local = datetime.fromtimestamp(NOW)  # the scheduler reads cron in the machine's own time
    soon, later = (local.hour + 2) % 24, (local.isoweekday() + 3) % 7
    facts = _handoff({"automations.json": {
        "nightly": job(f"0 {soon} * * *"),
        "weekly": job(f"0 12 * * {later}"),
        "bad": job("nope"),
        "no-prompt": job(f"0 {soon} * * *", prompt=None),
        "bad name": job(f"0 {soon} * * *"),
    }})
    assert [a["name"] for a in facts["will_run"]["automations"]] == ["nightly"]
    assert "1 automation will run overnight." in brief._render_handoff_template(facts)["spoken"]


def test_handoff_after_midnight_holds_this_mornings_tasks():
    tokyo = ZoneInfo("Asia/Tokyo")
    now = int(datetime(2026, 12, 17, 0, 30, tzinfo=tokyo).timestamp())
    tasks = {"tasks": [{"id": d, "ts": now - 60, "status": "open", "text": d, "due": d, "history": []}
                       for d in ("2026-12-17", "2026-12-18")]}
    assert [t["due"] for t in _handoff({"tasks.json": tasks}, now, tokyo)["held_for_morning"]["tasks"]] == ["2026-12-17"]

def test_coming_back_lists_what_changed_since_the_last_visit():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        assert brief.coming_back(home, now=NOW - 7200)["items"] == [], "the first look only starts the count"
        _write_json(home / "last.json", {"rows": [
            {"name": "billing", "project": "acme/api", "forge": "github", "mr": {"iid": 7, "state": "merged", "title": "Bill", "merged_at": _iso(NOW - 600)}},
            {"name": "index", "project": "acme/api", "forge": "github", "mr": {"iid": 8, "state": "merged", "title": "Index", "merged_at": _iso(NOW - 900)}},
            {"name": "old", "project": "acme/api", "forge": "github", "mr": {"iid": 9, "state": "merged", "title": "Old", "merged_at": _iso(NOW - 9000)}}]})
        _write_jsonl(home / "outbox.jsonl", [
            {"ts": NOW - 590, "told": "t1", "title": "billing merged", "body": "Your note: Send the link\nMerged.", "ws": ["/w/billing"]},
            {"ts": NOW - 580, "text": "a question isn't something you asked to be told"}])
        got = brief.coming_back(home, now=NOW)
        assert [(i["text"], i["kind"], i["note"]) for i in got["items"]] == [("billing merged", "told", "Send the link"), ("index merged", "merged", "Index")]
        assert (got["away"], got["more"]) == (7200, 0)
        assert brief.coming_back(home, now=NOW + 5)["items"] == got["items"], "looking doesn't move the last visit"
        assert brief.coming_back(home, seen=True, now=NOW + 9)["items"] == []
        assert brief.coming_back(home, now=NOW + 99)["items"] == [], "Got it does"
        assert brief.coming_back(home, seen=True, now=NOW - 500)["since"] == NOW + 9, "seen advances monotonically"


def test_coming_back_preserves_repo_identity_and_skips_short_gap():
    with tempfile.TemporaryDirectory(prefix="gl-back-id-") as td:
        home = Path(td)
        _write_json(home / "visit.json", {"seen": NOW - 7200})
        _write_json(home / "last.json", {"ts": NOW - 10, "rows": [
            {"name": "fix-auth", "path": "/a/fix-auth", "project": "acme/api", "forge": "github",
             "mr": {"iid": 11, "state": "merged", "title": "API auth", "merged_at": _iso(NOW - 500)}},
            {"name": "fix-auth", "path": "/b/fix-auth", "project": "acme/web", "forge": "github",
             "mr": {"iid": 22, "state": "merged", "title": "Web auth", "merged_at": _iso(NOW - 400)}},
        ]})
        _write_jsonl(home / "outbox.jsonl", [
            {"ts": NOW - 490, "told": "t-api", "title": "fix-auth merged", "body": "Your note: Ping ops\nMerged.", "ws": ["/a/fix-auth"]},
        ])
        got = brief.coming_back(home, now=NOW)
        assert len(got["items"]) == 2, f"two repos with same ws name must both survive: {got['items']}"
        by_repo = {i["repo"]: i for i in got["items"]}
        assert by_repo["acme/api"]["kind"] == "told" and by_repo["acme/api"]["note"] == "Ping ops"
        assert by_repo["acme/api"]["key"] == "mr:acme/api#11" and by_repo["acme/api"]["path"] == "/a/fix-auth"
        assert by_repo["acme/web"]["kind"] == "merged" and by_repo["acme/web"]["key"] == "mr:acme/web#22"
        # Deleted workspace /a/fix-auth must not hijack surviving /b/fix-auth's repo/MR or suppress its merge
        _write_json(home / "last.json", {"ts": NOW - 10, "rows": [
            {"name": "fix-auth", "path": "/b/fix-auth", "project": "other/web", "forge": "github",
             "mr": {"iid": 22, "state": "merged", "title": "Web auth", "merged_at": _iso(NOW - 400)}},
        ]})
        _write_jsonl(home / "outbox.jsonl", [
            {"ts": NOW - 490, "told": "t-deleted", "title": "fix-auth merged", "body": "Your note: Private A\nMerged.", "ws": ["/a/fix-auth"]},
        ])
        cleaned = brief.coming_back(home, now=NOW)
        assert len(cleaned["items"]) == 2, f"deleted ws note must not suppress surviving repo merge: {cleaned['items']}"
        told_item = next(i for i in cleaned["items"] if i["kind"] == "told")
        merged_item = next(i for i in cleaned["items"] if i["kind"] == "merged")
        assert told_item["path"] == "/a/fix-auth" and told_item["repo"] == "" and told_item["key"] == "told:t-deleted"
        assert merged_item["repo"] == "other/web" and merged_item["key"] == "mr:other/web#22"
        # Short visit (< BACK_GAP) returns early without reading journals
        _write_json(home / "visit.json", {"seen": NOW - 300})
        short = brief.coming_back(home, now=NOW)
        assert short["away"] == 300 and short["items"] == [] and short["handled"] == 0


def test_coming_back_caps_items_counts_handled_and_skips_blank_told():
    with tempfile.TemporaryDirectory(prefix="gl-back-cap-") as td:
        home = Path(td)
        _write_json(home / "visit.json", {"seen": NOW - 7200})
        rows = [
            {"name": "billing", "path": f"/w/repo{i}/billing", "project": f"org/repo{i}", "forge": "github",
             "mr": {"iid": 100 + i, "state": "merged", "title": f"PR {i}", "merged_at": _iso(NOW - 300 - i)}}
            for i in range(brief.BACK_ITEMS + 3)
        ]
        _write_json(home / "last.json", {"rows": rows})
        _write_jsonl(home / "outbox.jsonl", [
            {"ts": NOW - 250, "told": "t-blank", "title": "", "body": "Ignored blank title", "ws": ["/w/repo0/billing"]},
        ])
        _write_jsonl(home / "autonomy.jsonl", [
            {"ts": NOW - 200, "ws": "auto-1", "kind": "agent", "act": "auto", "choice": "Proceed", "text": "Continue?"},
        ])
        got = brief.coming_back(home, now=NOW)
        assert len(got["items"]) == brief.BACK_ITEMS and got["more"] == 3 and got["handled"] == 1
        assert all(i["text"] for i in got["items"])


def test_coming_back_filters_scope_before_cap():
    with tempfile.TemporaryDirectory(prefix="gl-back-scope-") as td:
        home = Path(td)
        _write_json(home / "visit.json", {"seen": NOW - 7200})
        rows = [
            {"name": f"other-{i}", "path": f"/w/other/ws-{i}", "project": "org/other", "repo": "other", "forge": "github",
             "mr": {"iid": 200 + i, "state": "merged", "title": f"Other PR {i}", "merged_at": _iso(NOW - 60 - i)}}
            for i in range(brief.BACK_ITEMS + 1)
        ]
        rows.append({
            "name": "billing", "path": "/w/billing/fix-1", "project": "acme/billing", "repo": "billing", "forge": "github",
            "mr": {"iid": 7, "state": "merged", "title": "Fix invoice rounding", "merged_at": _iso(NOW - 600)},
        })
        _write_json(home / "last.json", {"rows": rows})

        # Unscoped truncates at BACK_ITEMS, pushing the older billing merge past the cap
        unscoped = brief.coming_back(home, now=NOW)
        assert len(unscoped["items"]) == brief.BACK_ITEMS and unscoped["more"] == 2
        assert not any(x["ws"] == "billing" for x in unscoped["items"])

        # Scoped by repo, path, or dir filters before the cap and surfaces the billing merge
        by_repo = brief.coming_back(home, now=NOW, repos=["acme/billing"])
        assert [x["ws"] for x in by_repo["items"]] == ["billing"]
        assert by_repo["more"] == 0 and by_repo.get("scoped") is True

        by_ade_repo = brief.coming_back(home, now=NOW, repos=["billing"])
        assert [x["ws"] for x in by_ade_repo["items"]] == ["billing"]

        by_dir = brief.coming_back(home, now=NOW, dirs=["/w/billing"])
        assert [x["ws"] for x in by_dir["items"]] == ["billing"]

        by_path = brief.coming_back(home, now=NOW, paths=["/w/billing/fix-1"])
        assert [x["ws"] for x in by_path["items"]] == ["billing"]

        # Verify dash_rpc.trees.tree_back parses the scoped JSON payload end-to-end and rejects JSON seen/invalid ops
        import dash_rpc.trees as trees_rpc
        old_home = os.environ.get("GREENLIGHT_HOME")
        os.environ["GREENLIGHT_HOME"] = str(home)
        try:
            res = trees_rpc.tree_back(json.dumps({"op": "look", "repos": ["acme/billing"], "paths": [], "dirs": []}))
            for bad in (
                json.dumps({"op": "seen", "repos": ["acme/billing"]}),
                json.dumps({"op": "other"}),
                "{not-json",
            ):
                try:
                    trees_rpc.tree_back(bad)
                except ValueError:
                    pass
                else:
                    raise AssertionError(f"expected ValueError for {bad!r}")
        finally:
            if old_home is None:
                os.environ.pop("GREENLIGHT_HOME", None)
            else:
                os.environ["GREENLIGHT_HOME"] = old_home
        assert res["ok"] is True and res.get("scoped") is True
        assert [x["ws"] for x in res["items"]] == ["billing"]
        assert json.loads((home / "visit.json").read_text())["seen"] == NOW - 7200, "rejected JSON seen must not advance visit.json"


def test_brief_uses_the_timezone_the_app_saved():
    # 2026-12-16 16:00 UTC is 2026-12-17 01:00 in Asia/Tokyo: a task due 2026-12-17 is due today in Tokyo, not in UTC.
    now_utc = int(datetime(2026, 12, 16, 16, 0, tzinfo=UTC).timestamp())
    tasks = {"tasks": [{"id": "t1", "ts": now_utc - 60, "status": "open", "text": "Tokyo morning task",
                        "due": "2026-12-17", "history": []}]}
    with tempfile.TemporaryDirectory(prefix="gl-brief-tz-") as td:
        home = _seed_home(Path(td), {"autonomy.json": {"round_tz": "Asia/Tokyo"}, "tasks.json": tasks})
        # Both generate() and direct collect_morning_facts() honor saved round_tz when tz=None
        gen = brief.generate("morning", state=home, now=now_utc, use_model=False)
        direct = brief.collect_morning_facts(state=home, now=now_utc, since=now_utc - 16 * 3600)
        assert [t["id"] for t in gen["facts"]["tasks"]["due_today"]] == ["t1"]
        assert [t["id"] for t in direct["tasks"]["due_today"]] == ["t1"]
        # Explicit UTC confirms the same timestamp puts 2026-12-17 in tomorrow, proving round_tz flipped the day
        in_utc = brief.collect_morning_facts(state=home, now=now_utc, since=now_utc - 16 * 3600, tz=UTC)
        assert in_utc["tasks"]["due_today"] == []
        # Handoff with saved round_tz also applies small-hours logic in Tokyo (01:00 -> holds 2026-12-17, not 2026-12-18)
        _write_json(home / "tasks.json", {"tasks": [
            {"id": d, "ts": now_utc - 60, "status": "open", "text": d, "due": d, "history": []}
            for d in ("2026-12-17", "2026-12-18")
        ]})
        h_direct = brief.collect_handoff_facts(state=home, now=now_utc)
        assert [t["due"] for t in h_direct["held_for_morning"]["tasks"]] == ["2026-12-17"]
        # 23:00 UTC is 08:00 on the 17th in Tokyo, so its handoff holds the 18th too; a UTC host's own day would not
        with mock.patch.dict(os.environ, {"TZ": "UTC"}):
            time.tzset()
            morning = brief.collect_handoff_facts(state=home, now=now_utc + 7 * 3600)
        time.tzset()
        assert [t["due"] for t in morning["held_for_morning"]["tasks"]] == ["2026-12-17", "2026-12-18"]
