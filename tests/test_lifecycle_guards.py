"""Action-time reads and permission boundaries shared by both forges."""
from unittest.mock import Mock

import pytest

import audit
import greenlight as gl


@pytest.mark.parametrize("forge", ["gitlab", "github"])
@pytest.mark.parametrize("via", ["reviewer", "automerge", "full_send", "no_approval"])
@pytest.mark.parametrize("verdict,owner", [
    ({"ok": True, "target_oid": "base"}, "greenlight"),
    ({"ok": True}, "me"),
    ({"pending": True}, "ci"),
    ({"ok": False, "target_oid": "base"}, "me"),
])
def test_all_unattended_routes_require_a_pinned_audit(monkeypatch, forge, via, verdict, owner):
    ws = {"project": "org/app", "forge": forge}
    mr = {"iid": 27, "sha": "reviewed", "target_branch": "main", "detailed_merge_status": "mergeable",
          "_approved_by": ["reviewer"] if via == "reviewer" else ["bot", "octo"]}
    opts = {"automerge": ""} if via == "automerge" else {}
    monkeypatch.setattr(gl, "lifecycle_doc", lambda _: {"options": opts, "stages": [{"key": "verified"}, {"key": "merge"}]})
    monkeypatch.setattr(gl, "repo_bot", lambda _: "bot")
    monkeypatch.setattr(gl, "repo_human_approval", lambda _: via != "no_approval")
    monkeypatch.setitem(gl.CONFIG, "auto_merge", True)
    full_send = Mock(return_value=via == "full_send")
    monkeypatch.setattr(gl, "_full_send_may_merge", full_send)
    check = Mock(return_value=verdict)
    monkeypatch.setattr(audit, "merge_verdict", check)
    monkeypatch.setattr(audit, "summary", lambda _: "audit")
    result, action, cmd = gl.check("merge", mr, ws, None)
    check.assert_called_once_with(ws, mr)
    assert result == owner
    if owner == "greenlight":
        assert cmd[2:9] == ["checked-merge", forge, "org/app", "27", "main", "reviewed", "base"]
        assert cmd[9] == ("gh" if forge == "github" else "glab")
        assert ("full send" in action) == (via == "full_send")
    assert full_send.call_count == int(via == "full_send")


def _asks_first(monkeypatch, opts, *, member=False):
    """A repo with the default settings (nothing automatic) and a check of its own before merge."""
    monkeypatch.setattr(gl, "lifecycle_doc", lambda _: {"options": opts, "stages": [{"key": "verified"}, {"key": "merge"}]})
    monkeypatch.setattr(gl, "repo_bot", lambda _: "bot")
    monkeypatch.setattr(gl, "repo_main", lambda _: None)
    monkeypatch.setattr(gl, "_full_send_is_member", lambda _: member)
    monkeypatch.setattr(audit, "merge_verdict", lambda *_: {"ok": True, "target_oid": "base"})
    for k in ("auto_merge", "auto_ready"):
        monkeypatch.setitem(gl.CONFIG, k, False)
    return ({"project": "org/app", "forge": "github", "goal": "Add retries"},
            {"iid": 27, "sha": "reviewed", "draft": True, "target_branch": "main", "_default_branch": "main",
             "detailed_merge_status": "mergeable", "_approved_by": ["reviewer"]})


def test_full_send_marks_ready_and_merges_what_a_person_approved(monkeypatch):
    ws, mr = _asks_first(monkeypatch, {}, member=True)
    assert gl.check("ready", mr, ws, None)[0] == "greenlight"
    owner, action, cmd = gl.check("merge", mr, ws, None)
    assert owner == "greenlight" and "(full send)" in action and "checked-merge" in cmd
    # what still stops it: the goal, and another base
    ws.pop("_intents")  # check() keeps the goal it read
    assert gl.check("ready", mr, {**ws, "goal": "Add retries, keep draft"}, None)[0] == "me"
    assert gl.check("merge", mr, {**ws, "goal": "Add retries, hold the merge"}, None)[0] == "me"
    assert gl.check("merge", {**mr, "target_branch": "side"}, ws, None)[0] == "me"


def test_outside_full_send_the_defaults_ask_first(monkeypatch):
    ws, mr = _asks_first(monkeypatch, {})
    assert gl.check("ready", mr, ws, None)[0] == "me"
    assert gl.check("merge", mr, ws, None)[:2] == ("me", "approved and mergeable: merge it?")


def test_flags_written_as_off_are_off(monkeypatch):
    ws, mr = _asks_first(monkeypatch, {"automerge": "false", "merge_any_base": "false", "auto_rebase": "false", "solo": "false"})
    assert gl.check("ready", mr, ws, None)[0] == "me"
    assert gl.check("merge", mr, ws, None)[0] == "me"
    assert "by hand" in gl.check("merge", {**mr, "target_branch": "side"}, ws, None)[1]
    assert gl.check("merge", {**mr, "detailed_merge_status": "need_rebase"}, ws, None)[0] == "me"
    assert "nobody else reviews" not in gl.check("merge", {**mr, "_approved_by": []}, ws, None)[1]
    monkeypatch.setitem(gl.CONFIG, "auto_merge", True)  # the repo's own automerge=false beats your global setting
    assert gl.check("merge", mr, ws, None)[0] == "me"


@pytest.mark.parametrize("owner,agent,screen,expected", [
    ("greenlight", "waiting", "finished", "me"),
    ("greenlight", "working", "waiting_for_user", "me"),
    ("greenlight", "done", "working", "working"),
    ("agent", "waiting", "finished", "agent"),
    ("agent", "waiting", "working", "working"),
    ("agent", "working", "finished", "working"),
    ("agent", "working", "logged_out", "me"),
    ("me", "done", None, "me"),
])
def test_overlay_reads_at_most_one_screen(monkeypatch, owner, agent, screen, expected):
    ws = {"id": "w", "next": {"owner": owner, "action": "work"},
          "agent": {"state": agent, "last": "", "terminal": "%1", "shells": 1}}
    read = Mock(return_value={"state": screen, "prob": gl.SURE, "idle_prompt": True})
    monkeypatch.setattr(gl, "screen", read)
    monkeypatch.setattr(gl, "remember_ask", Mock())
    gl.agent_overlay(ws, {})
    assert ws["next"]["owner"] == expected
    assert read.call_count == int(screen is not None)
