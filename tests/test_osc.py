#!/usr/bin/env python3
"""Tests for scripts/osc.py and OSC 7501/7577 integration with pane_log.py and ade_basement.py."""
from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

TMP = tempfile.mkdtemp(prefix="gl-osc-test-")
atexit.register(lambda: shutil.rmtree(TMP, ignore_errors=True))
os.environ["GREENLIGHT_HOME"] = TMP
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ade_basement  # noqa: E402
import osc  # noqa: E402
import pane_log  # noqa: E402


def test_osc7501_parse_and_format():
    seq = osc.format_status("blocked", kind="permission", app="terraform", msg="Apply 3 to add?")
    assert seq.startswith("\x1b]7501;") and seq.endswith("\x1b\\")
    events, carry = osc.extract_osc_events(f"hello {seq} world")
    assert carry == ""
    assert len(events) == 1
    ev = events[0]
    assert ev["osc"] == 7501
    assert ev["state"] == "blocked"
    assert ev["kind"] == "permission"
    assert ev["app"] == "terraform"
    assert ev["msg"] == "Apply 3 to add?"
    assert osc.status_to_agent_state(ev) == "waiting"

    assert osc.parse_status("state=working:app=claude") == {"state": "working", "app": "claude"}
    assert osc.status_to_agent_state({"state": "working"}) == "working"
    assert osc.status_to_agent_state({"state": "done"}) == "done"
    assert osc.status_to_agent_state({"state": "idle"}) == "done"
    assert osc.status_to_agent_state({"state": "failed"}) == "waiting"
    assert osc.status_to_agent_state({"state": "unknown"}) is None
    assert osc.parse_status("state=failed")["state"] == "error"
    assert osc.parse_status("state=bogus") is None
    assert osc.parse_status("noequals") is None
    # invalid base64 msg is ignored safely
    assert osc.parse_status("state=done:msg=%%%bad%%%") == {"state": "done"}
    try:
        osc.format_status("bogus")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass
    try:
        osc.format_status("working", kind="bad kind!")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass
    try:
        osc.format_status("working", app="bad app!")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def test_osc7577_resume_and_security():
    mac_key = "fixture-hmac-key"
    seq = osc.format_resume(["nvim", "-S", "/tmp/sess.vim"], pid=4242, ts=1795543200, secret=mac_key)
    events, carry = osc.extract_osc_events(seq, resume_secret=mac_key)
    assert carry == "" and len(events) == 1
    ev = events[0]
    assert ev["osc"] == 7577
    assert ev["pid"] == 4242
    assert ev["time"] == 1795543200
    assert ev["argv"] == ["nvim", "-S", "/tmp/sess.vim"]
    assert ev["exe"] == "nvim"
    assert ev["verified"] is True

    # wrong HMAC key rejected
    events_bad, _ = osc.extract_osc_events(seq, resume_secret="other-hmac-key")
    assert events_bad == []

    # without secret works for allowlisted executables (verified=False)
    events_unverified, _ = osc.extract_osc_events(seq)
    assert len(events_unverified) == 1 and events_unverified[0]["verified"] is False

    # disallowed executables, paths, and dangerous flags rejected
    assert osc.validate_resume_argv(["bash", "-c", "rm -rf /"]) is None
    assert osc.validate_resume_argv(["/usr/bin/nvim", "-S", "/tmp/sess.vim"]) is None
    assert osc.validate_resume_argv(["/usr/bin/../bin/nvim"]) is None
    assert osc.validate_resume_argv(["relative/nvim"]) is None
    assert osc.validate_resume_argv(["nvim", "-c", "!id"]) is None
    assert osc.validate_resume_argv(["nvim", "--cmd", "!id"]) is None
    assert osc.validate_resume_argv(["nvim", "-u", "/tmp/evil.vim"]) is None
    assert osc.validate_resume_argv(["nvim", "-S", "-leading-dash"]) is None
    assert osc.validate_resume_argv(["claude", "--dangerously-skip-permissions"]) is None
    assert osc.validate_resume_argv(["claude", "--mcp-config", "/tmp/evil.json"]) is None
    assert osc.validate_resume_argv(["claude", "--settings", "/tmp/evil.json"]) is None
    assert osc.validate_resume_argv(["codex", "-c", "shell_cmd=id"]) is None
    assert osc.validate_resume_argv(["codex", "exec", "evil"]) is None
    assert osc.validate_resume_argv(["claude", "bad\narg"]) is None
    assert osc.validate_resume_argv([]) is None
    # safe resume-only allowlisted argv accepted
    assert osc.validate_resume_argv(["claude", "--resume", "abc-123"]) == ["claude", "--resume", "abc-123"]
    assert osc.validate_resume_argv(["claude", "--continue"]) == ["claude", "--continue"]
    assert osc.validate_resume_argv(["codex", "resume", "--last"]) == ["codex", "resume", "--last"]
    assert osc.validate_resume_argv(["nvim", "-S", "/tmp/sess.vim"]) == ["nvim", "-S", "/tmp/sess.vim"]
    assert osc.parse_resume("pid=abc:time=1:argv=Y2xhdWRl") is None
    assert osc.parse_resume("pid=1:time=1:argv=%%%") is None
    assert osc.parse_resume("pid=1:time=1") is None
    try:
        osc.format_resume(["rm", "-rf", "/"], pid=1)
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def test_osc133_osc8_and_chunk_carry():
    chunk1 = "prompt \x1b]133;A\x07cmd \x1b]133;D;0\x07\x1b]8;;https://example.com\x07link\x1b]8;;\x07\x1b]7501;state="
    chunk2 = "working:app=codex\x07after"
    ev1, carry = osc.extract_osc_events(chunk1)
    assert [e["osc"] for e in ev1] == [133, 133, 8, 8]
    assert ev1[0]["mark"] == "A"
    assert ev1[1] == {"osc": 133, "mark": "D", "exit_code": 0}
    assert ev1[2]["uri"] == "https://example.com"
    assert ev1[3]["uri"] == ""
    assert carry.startswith("\x1b]7501;")

    ev2, carry2 = osc.extract_osc_events(chunk2, carry)
    assert carry2 == ""
    assert ev2 == [{"osc": 7501, "state": "working", "app": "codex"}]

    assert osc.parse_prompt_mark("Z") is None
    assert osc.parse_hyperlink("no-semicolon") is None
    assert osc.parse_hyperlink(";bad\x00uri") is None


def test_session_state_sidecar_and_pane_log_integration():
    with tempfile.TemporaryDirectory(prefix="gl-osc-home-") as td:
        home = Path(td)
        saved = osc.save_session_state("mc-abcd", {"status": {"state": "working", "app": "opencode"}}, home=home)
        assert saved["session"] == "mc-abcd"
        loaded = osc.load_session_state("mc-abcd", home=home)
        assert loaded and loaded["status"]["app"] == "opencode"
        all_st = osc.load_all_states(home=home)
        assert "mc-abcd" in all_st
        assert osc.load_session_state("../escape", home=home) is None
        # Stale status (> STATUS_TTL_SECS) is stripped while resume remains
        osc.save_session_state(
            "mc-stale",
            {
                "status": {"state": "working", "app": "opencode"},
                "resume": {"argv": ["claude", "--resume", "s1"], "exe": "claude"},
            },
            home=home,
        )
        st_path = osc.state_dir(home) / "mc-stale.json"
        raw_obj = json.loads(st_path.read_text(encoding="utf-8"))
        raw_obj["status_at"] = int((time.time() - osc.STATUS_TTL_SECS - 10) * 1000)
        st_path.write_text(json.dumps(raw_obj), encoding="utf-8")
        stale_loaded = osc.load_session_state("mc-stale", home=home)
        assert stale_loaded is not None and "status" not in stale_loaded and stale_loaded["resume"]["exe"] == "claude"
        # Prune drops dead sessions
        osc.prune_states({"mc-stale"}, home=home)
        assert osc.load_session_state("mc-abcd", home=home) is None
        assert osc.load_session_state("mc-stale", home=home) is not None
        osc.remove_session_state("mc-stale", home=home)
        assert osc.load_session_state("mc-stale", home=home) is None

        # pane_log.record captures OSC 7501 and OSC 7577 into sibling pane-state/
        log_dir = home / "pane-logs"
        payload = (
            osc.format_status("blocked", kind="auth", app="gemini", msg="Sign in required")
            + osc.format_resume(["gemini", "--resume"], pid=99, ts=1795543200)
            + "normal output\r\n"
        ).encode("utf-8")
        r_fd, w_fd = os.pipe()
        os.write(w_fd, payload)
        os.close(w_fd)
        try:
            written = pane_log.record(session="mc-live1", cwd="/tmp", log_dir=log_dir, in_fd=r_fd)
        finally:
            os.close(r_fd)
        assert written > 0
        rec = osc.load_session_state("mc-live1", home=home)
        assert rec is not None
        assert rec["status"]["state"] == "blocked"
        assert rec["status"]["kind"] == "auth"
        assert rec["status"]["app"] == "gemini"
        assert rec["resume"]["argv"] == ["gemini", "--resume"]

        # OSC 133;A (shell prompt return) clears stale OSC 7501 status
        r2, w2 = os.pipe()
        os.write(w2, b"\x1b]133;A\x07$ ")
        os.close(w2)
        try:
            pane_log.record(session="mc-live1", cwd="/tmp", log_dir=log_dir, in_fd=r2)
        finally:
            os.close(r2)
        rec_after = osc.load_session_state("mc-live1", home=home)
        assert rec_after is not None and "status" not in rec_after and rec_after["resume"]["exe"] == "gemini"


def test_ade_basement_uses_osc7501_sidecar():
    with tempfile.TemporaryDirectory(prefix="gl-osc-ade-") as td:
        home = Path(td)
        assert osc.is_bare_shell("zsh") is True
        assert osc.is_bare_shell("-bash") is True
        assert osc.is_bare_shell("opencode") is False
        osc.save_session_state(
            "mc-9999",
            {"status": {"state": "blocked", "kind": "permission", "app": "opencode", "msg": "Run make?"}},
            home=home,
        )
        osc.save_session_state(
            "mc-shell",
            {"status": {"state": "blocked", "kind": "permission", "app": "claude", "msg": "Stale prompt"}},
            home=home,
        )
        fake_panes = [
            {"handle": "%9", "session": "mc-9999", "cwd": "/tmp", "title": "zsh", "at": str(int(time.time())), "cmd": "opencode"},
            {"handle": "%10", "session": "mc-shell", "cwd": "/tmp", "title": "zsh", "at": str(int(time.time())), "cmd": "zsh"},
        ]
        with (
            mock.patch.object(ade_basement, "HOME", home),
            mock.patch.object(ade_basement, "panes", return_value=fake_panes),
            mock.patch.object(ade_basement, "screen", return_value=[]),
        ):
            ps = ade_basement.pane_states()
        assert "mc-9999" in ps
        assert ps["mc-9999"]["state"] == "waiting"
        assert ps["mc-9999"]["agent"] == "opencode"
        assert ps["mc-9999"]["kind"] == "permission"
        assert ps["mc-9999"]["msg"] == "Run make?"
        # Bare shell pane is NOT promoted by a stale OSC 7501 sidecar
        assert "mc-shell" not in ps
        # An error report over a screen with no question is no "waiting": Codex out of quota (#563's empty "Needs you")
        osc.save_session_state("mc-err", {"status": {"state": "error", "app": "codex"}}, home=home)
        limit = ["■ You’ve hit your usage limit. Try again at Dec 18th, 2026 11:00 PM.", "› Ask Codex to do anything",
                 "  GPT-6 medium · Context 60% used"]
        err_pane = [{"handle": "%11", "session": "mc-err", "cwd": "/tmp", "title": "ws", "at": str(int(time.time())), "cmd": "codex"}]
        for screen, want in ((limit, "done"), (["Allow running make?", "› 1. Yes", "  2. No"], "waiting")):
            with (
                mock.patch.object(ade_basement, "HOME", home),
                mock.patch.object(ade_basement, "panes", return_value=err_pane),
                mock.patch.object(ade_basement, "screen", return_value=screen),
            ):
                assert ade_basement.pane_states()["mc-err"]["state"] == want, (screen, want)

        # A finished turn can end on a question. An active turn still owns the pane.
        for status, want in (("done", "waiting"), ("idle", "waiting"), ("working", "working")):
            osc.save_session_state("mc-err", {"status": {"state": status, "app": "codex"}}, home=home)
            with (mock.patch.object(ade_basement, "HOME", home),
                  mock.patch.object(ade_basement, "tmux", return_value="• Should I push?\n\n› \n")):
                assert ade_basement.pane_states(err_pane)["mc-err"]["state"] == want, status


if __name__ == "__main__":
    test_osc7501_parse_and_format()
    test_osc7577_resume_and_security()
    test_osc133_osc8_and_chunk_carry()
    test_session_state_sidecar_and_pane_log_integration()
    test_ade_basement_uses_osc7501_sidecar()
    print("ok  test_osc.py")
