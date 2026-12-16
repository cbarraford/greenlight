"""Tests for per-kind ping delivery policy (issue #636): config lookup, defaults, outbox field, and CLI."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import autonomy  # noqa: E402
import decisions  # noqa: E402
import greenlight  # noqa: E402

AUTONOMY_SCRIPT = SCRIPTS / "autonomy.py"


def _cli(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GREENLIGHT_HOME": str(home)}
    return subprocess.run(
        [sys.executable, str(AUTONOMY_SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )


def test_delivery_defaults_and_unknown_kinds(gl_home):
    expected_desk = (
        "review-verdict",
        "merge-held",
        "goal",
        "audit-blocked",
        "delete-workspace",
        "cleanup",
        "agent-waiting",
    )
    for kind in expected_desk:
        assert autonomy.delivery_policy(kind) == "desk", kind
        assert greenlight.delivery_policy(kind) == "desk", kind

    for kind in ("watch", "check-in", "agent-stuck", "signoff", "keep-draft", "milestone", "ci-outage", "never-heard-of", "", None):
        assert autonomy.delivery_policy(kind) == "banner", kind
        assert greenlight.delivery_policy(kind) == "banner", kind

    # Normalization: spaces / casing map to slug
    assert autonomy.delivery_policy("Review Verdict") == "desk"
    assert greenlight.delivery_policy("MERGE_HELD") == "desk"


def test_delivery_config_overrides_and_invalid_values(gl_home):
    cfg = gl_home / "config.json"
    cfg.write_text(json.dumps({
        "agents": ["claude"],
        "delivery": {
            "review-verdict": "board",
            "watch": "desk",
            "custom-alert": "board",
            "merge-held": "invalid-mode",
            "goal": 123,
            "Audit Blocked": "banner",
        },
    }))
    assert greenlight.delivery_policy("review-verdict") == "board"
    assert greenlight.delivery_policy("watch") == "desk"
    assert greenlight.delivery_policy("custom-alert") == "board"
    assert greenlight.delivery_policy("audit-blocked") == "banner"
    # Invalid config values fall back to defaults
    assert greenlight.delivery_policy("merge-held") == "desk"
    assert greenlight.delivery_policy("goal") == "desk"
    assert greenlight.delivery_policy("unknown-kind") == "banner"

    # Malformed config.json gracefully falls back to defaults
    cfg.write_text("{not json")
    assert greenlight.delivery_policy("review-verdict") == "desk"
    assert greenlight.delivery_policy("watch") == "banner"

    # Non-dict delivery field gracefully falls back to defaults
    cfg.write_text(json.dumps({"delivery": ["desk"]}))
    assert greenlight.delivery_policy("review-verdict") == "desk"


def test_ping_writes_delivery_policy_to_outbox_and_respects_live_config(gl_home, monkeypatch):
    monkeypatch.setattr(autonomy, "decide", None)
    (gl_home / "last.json").write_text(json.dumps({
        "rows": [{
            "id": "repo::/w/ws-goal",
            "name": "ws-goal",
            "project": "acme/widgets",
            "forge": "github",
            "branch": "feat-goal",
            "goal": "",
            "mr": {},
            "next": {"step": "goal", "owner": "me"},
        }]
    }))

    # Default desk kind
    greenlight.ping("ws-1: review verdict ready\nOptions: Approve | Request changes", key="ws-1", ws=["ws-1"], kind="review-verdict")
    ev1 = greenlight.outbox_events()[-1]
    assert ev1["delivery"] == "desk"
    assert ev1["kind"] == "review-verdict"

    # Default banner kind (unknown kind)
    greenlight.ping("ws-2: brand new situation\nOptions: Yes | No", key="ws-2", ws=["ws-2"], kind="custom-unknown")
    ev2 = greenlight.outbox_events()[-1]
    assert ev2["delivery"] == "banner"
    assert ev2["kind"] == "custom-unknown"

    # Inferred kind from scanned workspace step when kind=None ("goal" -> "desk")
    greenlight.ping("ws-goal: set a goal?\nOptions: Set goal | Leave it", key="repo::/w/ws-goal", ws=["repo::/w/ws-goal"])
    ev3 = greenlight.outbox_events()[-1]
    assert ev3["kind"] == "goal"
    assert ev3["delivery"] == "desk"

    # Live config.json override to "board" is honored without reloading greenlight
    (gl_home / "config.json").write_text(json.dumps({"delivery": {"review-verdict": "board", "custom-unknown": "desk"}}))
    greenlight.ping("ws-3: review verdict noisy\nOptions: OK | Ignore", key="ws-3", ws=["ws-3"], kind="review-verdict")
    ev4 = greenlight.outbox_events()[-1]
    assert ev4["delivery"] == "board"
    assert ev4["kind"] == "review-verdict"

    greenlight.ping("ws-4: custom downgraded\nOptions: Yes | No", key="ws-4", ws=["ws-4"], kind="custom-unknown")
    ev5 = greenlight.outbox_events()[-1]
    assert ev5["delivery"] == "desk"


def test_ping_auto_and_composed_and_recover_write_delivery(gl_home, monkeypatch):
    monkeypatch.setattr(autonomy, "decide", None)
    (gl_home / "config.json").write_text(json.dumps({"delivery": {"keep-draft": "desk", "merge-held": "board"}}))

    # Tier 1 auto answer writes delivery
    for _ in range(40):
        rid = decisions.asked("feat-x is a draft.\nOptions: keep draft | mark ready", kind="keep-draft")
        with decisions.book() as recs:
            for r in recs:
                if r["id"] == rid:
                    decisions.settle(r, "keep draft", "inbox")
    autonomy.save_settings({"auto": ["keep-draft"], "gate": 0.35})
    res = greenlight.ping("feat-x is a draft.\nOptions: keep draft | mark ready", key="feat-x", ws=["feat-x"], kind="keep-draft")
    assert res and res.get("auto") == "keep draft"
    ev_auto = greenlight.outbox_events()[-1]
    assert ev_auto["delivery"] == "desk"
    assert ev_auto["kind"] == "keep-draft"

    # Simulated crash after auto commit (empty outbox) -> _recover_auto also writes delivery
    (gl_home / "outbox.jsonl").write_text("")
    rec = greenlight.ping("feat-x is a draft.\nOptions: keep draft | mark ready", key="feat-x", ws=["feat-x"], kind="keep-draft")
    assert rec and rec.get("auto") == "keep draft"
    ev_rec = greenlight.outbox_events()[-1]
    assert ev_rec["delivery"] == "desk"
    assert ev_rec["kind"] == "keep-draft"

    # Composed ping (_send_composed) writes delivery
    q = {
        "text": "ws-c: merge held.\nOptions: Merge now | Wait",
        "raw": "ws-c: merge held.",
        "options": ["Merge now", "Wait"],
        "shown": ["Merge now", "Wait"],
        "acts": [{"id": "o0", "label": "Merge now"}, {"id": "o1", "label": "Wait"}],
        "auto": None,
    }
    greenlight._ping("ws-c: merge held.", key="ws-c", ws=["ws-c"], kind="merge-held", ask=True, q=q)
    ev_comp = greenlight.outbox_events()[-1]
    assert ev_comp["delivery"] == "board"
    assert ev_comp["kind"] == "merge-held"


def test_autonomy_cli_settings_set_delivery_and_gate(gl_home, monkeypatch):
    monkeypatch.setattr(autonomy, "decide", None)
    cfg = gl_home / "config.json"
    cfg.write_text(json.dumps({"agents": ["claude", "codex"], "merge_method": "squash"}))

    # Default settings --json includes delivery policies
    r = _cli(gl_home, "settings", "--json")
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    by_kind = {d["kind"]: d for d in data["delivery"]}
    assert by_kind["review-verdict"] == {"kind": "review-verdict", "policy": "desk", "default": "desk"}
    assert by_kind["agent-waiting"] == {"kind": "agent-waiting", "policy": "desk", "default": "desk"}
    assert by_kind["watch"] == {"kind": "watch", "policy": "banner", "default": "banner"}
    assert by_kind["check-in"] == {"kind": "check-in", "policy": "banner", "default": "banner"}

    # Update via CLI --delivery preserves unrelated config.json keys
    r_set = _cli(gl_home, "set", "--delivery", "review-verdict", "board", "--delivery", "watch", "desk", "--delivery", "ci-outage", "board")
    assert r_set.returncode == 0, r_set.stderr
    saved = json.loads(cfg.read_text())
    assert saved["agents"] == ["claude", "codex"]
    assert saved["merge_method"] == "squash"
    assert saved["delivery"] == {"review-verdict": "board", "watch": "desk", "ci-outage": "board"}

    # Updated settings --json reflects overrides plus custom kind
    r2 = _cli(gl_home, "settings", "--json")
    assert r2.returncode == 0
    by_kind2 = {d["kind"]: d for d in json.loads(r2.stdout)["delivery"]}
    assert by_kind2["review-verdict"]["policy"] == "board"
    assert by_kind2["watch"]["policy"] == "desk"
    assert by_kind2["ci-outage"] == {"kind": "ci-outage", "policy": "board", "default": "banner"}

    # gate() returns live delivery policy for proactive kinds
    g_watch = autonomy.gate("watch")
    assert g_watch["delivery"] == "desk"
    g_checkin = autonomy.gate("check-in")
    assert g_checkin["delivery"] == "banner"

    # Invalid mode is rejected without corrupting config.json
    r_bad = _cli(gl_home, "set", "--delivery", "watch", "mute")
    assert r_bad.returncode != 0
    assert json.loads(cfg.read_text())["delivery"]["watch"] == "desk"

    # Corrupt config.json fails closed rather than clobbering user file
    cfg.write_text("{broken")
    r_corrupt = _cli(gl_home, "set", "--delivery", "watch", "banner")
    assert r_corrupt.returncode != 0
    assert cfg.read_text() == "{broken"


def test_set_delivery_rejects_empty_kind(gl_home):
    with pytest.raises(ValueError, match="delivery policy"):
        autonomy.set_delivery([("!!!", "desk")])


def test_set_delivery_removes_non_slug_aliases_and_validates_before_writing(gl_home):
    cfg = gl_home / "config.json"
    cfg.write_text(json.dumps({"delivery": {"audit-blocked": "desk", "Audit Blocked": "banner"}}))
    assert autonomy.delivery_policy("audit-blocked") == "banner"

    autonomy.set_delivery([("audit-blocked", "board")])
    saved = json.loads(cfg.read_text())
    assert saved["delivery"] == {"audit-blocked": "board"}
    assert autonomy.delivery_policy("audit-blocked") == "board"

    # Mixed --auto + invalid --delivery must not half-apply autonomy.json
    autonomy.save_settings({"auto": [], "gate": 0.35})
    r = _cli(gl_home, "set", "--auto", "keep-draft", "on", "--delivery", "watch", "invalid")
    assert r.returncode != 0
    assert autonomy.settings()["auto"] == []


def test_ping_diag_emitted_on_early_exit_paths(gl_home, monkeypatch):
    monkeypatch.setattr(autonomy, "decide", None)
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(greenlight.diag, "event", lambda kind, **kw: events.append((kind, kw)))

    # Gate-held proactive ping emits diag event with outcome="held"
    monkeypatch.setattr(autonomy, "gate", lambda *a, **k: {"ok": False, "kind": "watch", "score": 0.1, "threshold": 0.35, "acted": 0, "dismissed": 5, "waiting": 0})
    res = greenlight.ping("watch?\nOptions: A | B", key="@watch-1", kind="watch", proactive=True)
    assert res and "held" in res
    assert any(k == "ping" and kw.get("outcome") == "held" for k, kw in events)

    # A keyed repeat of the same situation dedupes into the open record (#638) and emits diag event with outcome="deduped"
    events.clear()
    greenlight.ping("first?\nOptions: A | B", key="@flap-1", kind="review-verdict")
    assert any(k == "ping" and kw.get("delivery") == "desk" for k, kw in events)
    events.clear()
    again = greenlight.ping("second?\nOptions: A | B", key="@flap-1", kind="review-verdict")
    assert again and again.get("deduped") and again.get("open") and again.get("key") == "@flap-1"
    # one trail event for the repeat: its "deduped" exit with the delivered event's fields, never a phantom delivery too
    assert [kw for k, kw in events if k == "ping"] == [{"ping_kind": "review-verdict", "ws_n": 0, "proactive": False, "ask": False,
                                                        "delivery": "desk", "outcome": "deduped", "n": 2}]
    # an inferred kind (no kind= passed) keeps its resolved token on the deduped event
    greenlight.ping("Held merges waiting\nOptions: merge | keep", key="@held-merges")
    events.clear()
    greenlight.ping("Held merges waiting\nOptions: merge | keep", key="@held-merges")
    assert [kw.get("ping_kind") for k, kw in events if k == "ping"] == ["held-merges"] and events[0][1]["outcome"] == "deduped"

    # Skipped keyed ping emits diag event with outcome="skipped": the early exit is now a repeat answered for you within
    # 24 h (#638 turned the @-key flap skip into the dedupe above)
    greenlight.outbox({"text": "second?\nOptions: A | B", "key": "@flap-1", "auto": {"id": "a1", "choice": "A"}})
    events.clear()
    assert greenlight.ping("second?\nOptions: A | B", key="@flap-1", kind="review-verdict") is None
    assert any(k == "ping" and kw.get("outcome") == "skipped" for k, kw in events)

