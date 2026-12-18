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
