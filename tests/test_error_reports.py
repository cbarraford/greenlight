"""Tests for scripts/error_reports.py (`diag.py bug`): which errors count, the exact report, and that filing is safe and once only."""
import errno
import io
import json
import subprocess
import sys
import time
from unittest import mock

import pytest

import diag
import error_reports as er

NOW = 1_800_000_000.0
FAKE_EMAIL = "dev" + "@" + "corp.test"


@pytest.fixture()
def env(gl_home, monkeypatch):
    monkeypatch.setattr(diag, "app_path", lambda: gl_home / "no-app.jsonl")
    monkeypatch.setattr(diag, "_leak", False)
    monkeypatch.setattr(diag, "_ver", "aaa1111")
    monkeypatch.setattr(diag, "find_gh", lambda: "gh")
    e = Env(gl_home)
    monkeypatch.setattr(er.subprocess, "run", e.gh)
    monkeypatch.setattr(er.time, "time", lambda: e.now)
    e.bug("status")  # the first run only records the baseline
    return e


class Env:
    """A trail, a clock and a fake gh: no test reaches GitHub."""

    def __init__(self, home):
        self.home, self.now, self.calls = home, NOW, []
        self.signed_in, self.open, self.fail, self.no_label = True, [], None, False

    def gh(self, argv, input="", **_):
        self.calls.append((argv[1:], input))
        rc, out, err = 0, "", ""
        if argv[1] == "auth":
            rc = 0 if self.signed_in else 1
        elif argv[2] == self.fail:
            rc, err = 1, "error connecting to api.github.com"
        elif argv[2] == "list":
            out = json.dumps(self.open)
        elif self.no_label and "--label" in argv:
            rc, err = 1, "could not add label: 'auto-report' not found"
        else:
            out = f"https://github.com/x/y/issues/{len(self.created())}\n"
        return subprocess.CompletedProcess(argv, rc, out, err)

    def created(self):
        return [(a, body) for a, body in self.calls if a[:2] == ["issue", "create"]]

    def crash(self, **kw):
        self.now += 10
        e = {"ts": self.now, "v": "aaa1111", "comp": "adopt", "kind": "uncaught", "ok": False, "err": "KeyError", "msg_class": "other",
             "where": ["adopt.py:90:main", "adopt.py:42:rows"], **kw}
        with open(diag.path(), "a") as f:
            f.write(json.dumps(e) + "\n")
        self.now += 10

    def bug(self, op, r=None, **kw):
        return er.run({"op": op, **({"id": r["id"], "upto": r["upto"]} if r else {}), **kw})

    def pending(self, **kw):
        return self.bug("status", **kw)["pending"]


def test_only_our_own_crashes_with_a_place_count(env):
    for kw in ({"kind": "cmd"}, {"msg_class": "network"}, {"msg_class": "auth"}, {"msg_class": "timeout"}, {"msg_class": "disk_full"}, {"msg_class": "ssh_mux"}, {"comp": "run_js_tests"},
               {"err": "ConfigError"}, {"where": []}, {"v": "bbb2222"}):  # the last: a branch's checkout, not this install
        env.crash(**kw)
        assert env.pending() is None, kw
    js = {"kind": "js_error", "comp": "app", "v": "ccc3333", "name": "TypeError", "page": "terminal", "line": 7}
    for kw in ({"line": 0}, {"v": "unknown"}, {"page": "elsewhere"}):
        assert env.pending(app_events=[{**js, "ts": env.now + 1, **kw}]) is None, kw
    r = env.pending(app_events=[{**js, "ts": env.now + 1}, {**js, "ts": env.now + 1}, "junk", {"ts": "x"}])
    assert (r["name"], r["err"], r["where"], r["count"]) == ("The Basement", "TypeError", "terminal.html:7", 1)
    assert "env" not in r["body"]


def test_errors_from_before_the_first_run_are_never_asked_about(env):
    er.state_path().unlink()
    env.crash()
    assert env.pending() is None
    env.crash()
    assert env.pending()["count"] == 1


def test_the_report_holds_only_the_allowlisted_fields(env):
    env.crash(text=f"mail {FAKE_EMAIL}", title="secret plan", name="payroll", repo_h="ab12cd34ef", pid=4242)
    r = env.pending()
    d = json.loads(r["body"].split("```json\n")[1].split("\n```")[0])
    assert set(d) == {"version", "error", "env"} and {"os", "python"} <= set(d["env"]) <= {"os", "os_release", "python"}
    assert d["error"] == {"comp": "adopt", "kind": "uncaught", "err": "KeyError", "msg_class": "other",
                          "where": ["adopt.py:90:main", "adopt.py:42:rows"], "count": 1}
    for s in (FAKE_EMAIL, "secret", "payroll", "ab12cd34ef", "4242"):
        assert s not in r["body"] + r["title"], s


def test_filing_sends_what_was_shown_once(env):
    env.crash()
    r = env.pending()
    env.crash(where=["adopt.py:55:rows"])  # the same error after the preview, on another line
    out = env.bug("file", r)
    assert out == {"ok": True, "filed": True, "known": False, "url": "https://github.com/x/y/issues/1"}
    (args, body), = env.created()
    assert body == r["body"] and r["id"] in body and args[args.index("--title") + 1] == r["title"] == "KeyError in adopt.py:rows"
    assert args[args.index("--label") + 1] == "auto-report"
    env.crash()
    assert env.pending() is None
    assert env.bug("file", r)["url"] == out["url"] and len(env.created()) == 1  # a second window, too late
    env.crash(err="ValueError")
    assert env.pending()["err"] == "ValueError"  # another error still asks


def test_a_skip_lasts_the_version_and_at_least_a_day(env, monkeypatch):
    env.crash()
    r = env.pending()
    assert env.bug("skip", r) == {"ok": True} and not env.created()
    monkeypatch.setattr(diag, "_ver", "ddd4444")
    env.bug("status")
    env.crash(v="ddd4444")
    assert env.pending() is None  # a new version the same day
    env.now += er.DAY
    env.crash()
    assert env.pending() is None  # a day on, but the version it was skipped in
    env.crash(v="ddd4444")
    assert env.pending()["id"] == r["id"]


def test_an_open_issue_is_found_not_filed_again(env):
    env.crash()
    r = env.pending()
    env.open = [{"url": "https://github.com/x/y/issues/7", "body": "another"}, {"url": "https://github.com/x/y/issues/8", "body": r["body"]}]
    assert env.bug("file", r) == {"ok": True, "filed": False, "known": True, "url": "https://github.com/x/y/issues/8"}
    assert not env.created() and env.pending() is None


def test_nothing_is_filed_when_github_or_the_privacy_check_cant_answer(env, monkeypatch):
    env.crash()
    r = env.pending()
    for step in ("list", "create"):
        env.fail = step
        out = env.bug("file", r)
        assert out["ok"] is False and "api.github.com" in out["reason"], step
        assert env.pending()["id"] == r["id"], step  # still there to try again
    env.fail, n = None, len(env.calls)
    (env.home / "leak.re").write_text("adopt\n")
    monkeypatch.setattr(diag, "_leak", None)
    assert env.bug("file", r)["ok"] is False and len(env.calls) == n
    (env.home / "leak.re").unlink()
    monkeypatch.setattr(diag, "_leak", False)
    monkeypatch.setitem(sys.modules, "_gl.redaction", None)
    out = env.bug("file", r)
    assert out["blocked"] and not out["ok"] and len(env.calls) == n
    assert env.pending()["id"] == r["id"]


def test_without_a_signed_in_gh_githubs_form_opens_filled_in(env, monkeypatch):
    env.crash()
    r = env.pending()
    env.signed_in = False
    out = env.bug("file", r)
    assert out["filed"] is False and out["form"].startswith(f"https://github.com/{diag.REPO}/issues/new?title=KeyError") and r["id"] in out["form"]
    monkeypatch.setattr(diag, "find_gh", lambda: None)
    assert env.bug("file", r)["form"] == out["form"] and not env.created()
    assert env.pending()  # until the form is opened: the app skips it then


def test_a_repo_without_the_label_still_gets_the_issue(env):
    env.crash()
    env.no_label = True
    assert env.bug("file", env.pending())["filed"]
    assert "--label" not in env.created()[-1][0]


def test_automatic_reports_stop_at_the_daily_cap(env):
    for i in range(er.AUTO_CAP):
        env.crash(err=f"E{i}")
        assert env.bug("file", env.pending(), auto=True, auto_since=NOW)["filed"]
    assert env.bug("status")["auto"]["url"].endswith(f"/{er.AUTO_CAP}")
    env.crash(err="OneMore")
    st = env.bug("status")
    assert st["capped"] and env.bug("file", st["pending"], auto=True, auto_since=NOW) == {"ok": True, "filed": False, "capped": True}
    assert len(env.created()) == er.AUTO_CAP
    assert env.bug("file", st["pending"])["filed"]  # a click still files
    env.now += er.DAY + 1
    assert env.bug("status")["capped"] is False and env.bug("status")["auto"] is None


def test_turning_on_automatic_leaves_the_errors_already_waiting(env):
    env.crash()
    on = env.now + 5
    env.now += 10
    r = env.pending(auto_since=on)
    assert r["waiting"] and "waiting" not in env.pending()
    env.crash()  # seen again since: still the one that was waiting
    for kw in ({"auto_since": on}, {"auto_since": 0}, {"auto_since": "x"}, {}):  # no time given: nothing files itself
        assert env.bug("file", env.pending(), auto=True, **kw) == {"ok": True, "filed": False, "waiting": True}, kw
    env.crash(err="ValueError")
    env.crash()  # the waiting one is the newest again, and doesn't hold up the other
    new = env.pending(auto_since=on)
    assert new["err"] == "ValueError" and "waiting" not in new
    assert env.bug("file", new, auto=True, auto_since=on)["filed"]
    left = env.pending(auto_since=on)
    assert left["id"] == r["id"] and left["waiting"] and env.bug("file", left)["filed"]  # a click still files it


def test_the_command_reads_json_and_survives_junk(env, monkeypatch, capsys):
    env.crash()
    for text, ok in (('{"op": "status"}', True), ("not json", False), ("[]", False), ("", False)):
        monkeypatch.setattr(sys, "stdin", io.StringIO(text))
        diag.main(["bug"])
        assert json.loads(capsys.readouterr().out)["ok"] is ok, text
    er.state_path().write_text("[]")
    assert env.bug("status") == {"ok": True, "pending": None, "auto": None, "capped": False}
    assert time.time() >= NOW


def test_full_disk_state_write_returns_error_instead_of_crashing(env, monkeypatch, capsys):
    """#1061: ENOSPC while saving bug-reports.json (load/skip/lock) returns ok: False instead of an uncaught OSError."""
    enospc = OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(diag, "_ver", "newver99")
    with mock.patch.object(er.state_io, "atomic_write_text", side_effect=enospc):
        out = env.bug("status")
        assert out["ok"] is False and "No space left on device" in out["reason"], out
        monkeypatch.setattr(sys, "stdin", io.StringIO('{"op": "status"}'))
        diag.main(["bug"])
        cli = json.loads(capsys.readouterr().out)
        assert cli["ok"] is False and "No space left on device" in cli["reason"], cli

    monkeypatch.setattr(diag, "_ver", "aaa1111")
    env.crash()
    r = env.pending()
    assert r is not None
    with mock.patch.object(er.state_io, "atomic_write_text", side_effect=enospc):
        out = env.bug("skip", r)
        assert out["ok"] is False and "No space left on device" in out["reason"], out

    with mock.patch.object(er.state_io, "file_lock", side_effect=enospc):
        out = env.bug("status")
        assert out["ok"] is False and "No space left on device" in out["reason"], out


def test_status_reads_diag_trail_at_most_once(env, monkeypatch):
    """speed-11: `diag.py bug` status shares one diag.read() pass across tracking, reopen checks, and status."""
    import bug_notices as bn

    monkeypatch.setattr(bn, "make_fetcher", lambda budget=None: (lambda _ep: None))
    # 1. `notices` with no tracked fixed records should not read the trail at all
    calls = []
    real_read = diag.read

    def counting_read(*a, **kw):
        calls.append((a, kw))
        return real_read(*a, **kw)

    monkeypatch.setattr(diag, "read", counting_read)
    assert env.bug("notices")["ok"] is True
    assert len(calls) == 0

    # 2. `status` with a crash and no fixed records reads the trail once
    env.crash()
    calls.clear()
    st_no_fixed = env.bug("status", current_version="aaa1111")
    assert st_no_fixed["ok"] is True and st_no_fixed["pending"]["err"] == "KeyError"
    assert len(calls) == 1

    # 3. `status` with a tracked fixed record (triggering _reopen_groups) still reads the trail once
    store = bn.load_store(env.now)
    rec = bn.record_bug(
        store,
        title="ValueError in adopt.py:rows",
        url=f"https://github.com/{diag.REPO}/issues/999",
        sig="gle-fixedbugabcd",
        hit_v="aaa1111",
        now=env.now - 3600,
        checked_at=env.now,
    )
    rec.update(
        status="fixed",
        fix_commit="1111111111111111111111111111111111111111",
        fixed_at=env.now - 1800,
        in_versions={"aaa1111": True},
        announced_commits=["1111111111111111111111111111111111111111"],
    )
    bn.save_store(store)

    calls.clear()
    st_with_fixed = env.bug("status", current_version="aaa1111")
    assert st_with_fixed == st_no_fixed
    assert len(calls) == 1

