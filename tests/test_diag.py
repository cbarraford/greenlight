"""Tests for scripts/diag.py: privacy filtering, salted hashes, spans, rotation, doctor, usage, crashes, and reports."""
import contextlib
import errno
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

import ade_common
import auto
import chat
import diag
import greenlight
from conftest import ROOT

FAKE_TOKEN = "ghp_" + "A" * 36
FAKE_HOME_PATH = "/" + "Users/someone/src/x"
FAKE_EMAIL = "dev" + "@" + "corp.test"
FAKE_APP_EMAIL = "a" + "@" + "b.co"
FAKE_PHONE = "555-" + "234-5678"
FAKE_APP_PATH = "/" + "Users/someone/Applications/Greenlight.app"
FAKE_SYM_PATH = "/" + "Users/someone/x"
FAKE_REPO_PATH = "/" + "Users/someone/repo"
PRIVATE = [FAKE_TOKEN, FAKE_HOME_PATH, FAKE_EMAIL, "zebracornium project", "zebracornium", "Fix login for ACME users"]


def _events():
    return [json.loads(x) for x in diag.path().read_text().splitlines()]


@pytest.fixture()
def diag_env(gl_home, monkeypatch):
    (gl_home / "leak.re").write_text("zebracorn\n")
    monkeypatch.setattr(diag, "app_path", lambda: gl_home / "no-app.jsonl")  # don't read the real app's log
    monkeypatch.setattr(diag, "crash_dir", lambda: gl_home / "crashes")  # nor the real crash reports
    monkeypatch.setattr(diag, "_leak", False)
    return gl_home


def test_free_text_dropped_and_token_fields_kept(diag_env):
    for s in PRIVATE:
        diag.event("probe", name=s, err=s, extra=s, where=[s])
    diag.event("probe", tool="glab", sub="api", rc=1, ok=False, ws_h=diag.h("my-secret-branch"))
    text = diag.path().read_text()
    for s in [*PRIVATE, "my-secret-branch"]:
        assert s not in text, s
    ev = _events()
    assert all(e["dropped"] >= 3 for e in ev[: len(PRIVATE)]), ev
    assert ev[-1]["tool"] == "glab" and ev[-1]["rc"] == 1 and len(ev[-1]["ws_h"]) == 10 and "dropped" not in ev[-1]
    assert diag.event("probe", name_h="not-a-hash") is None and _events()[-1].get("dropped") == 1  # _h keys take only h()'s output


def test_app_pane_open_why_and_bridge_lifecycle_fields_survive_clean():
    # The app's pane_open `why` and `bridge` lifecycle events are re-cleaned when diag.py reads app.jsonl
    for why in ("bridge", "no_bridge", "not_ready", "cooldown", "no_scripts", "wd_fallback", "wd_fail", "exit_before_prompt"):
        rec = {"kind": "pane_open", "name": "direct", "host_kind": "remote", "fallback": False, "why": why, "secs": 75.03}
        assert diag.clean(rec) == rec, why
    life = {"kind": "bridge", "did": "died", "host_kind": "remote", "reason": "exit", "rc": 255, "up_secs": 4.2,
            "was_ready": False, "draining": False, "panes": 2}
    assert diag.clean(life) == life
    assert diag.clean({"why": "lost the route to some.host"}) == {"dropped": 1}

def test_salted_hashes_and_permissions(diag_env):
    a = diag.h("ws-1")
    assert a == diag.h("ws-1") != diag.h("ws-2")
    assert oct((diag_env / "diag" / "salt").stat().st_mode & 0o777) == "0o600"
    (diag_env / "diag" / "salt").write_bytes(b"other")
    assert diag.h("ws-1") != a
    assert not any(diag.h(f"ws-{i}").isdigit() for i in range(3000))  # an all-digit hash looks like a phone number on export


def test_classify_error_messages():
    from _gl import proc

    assert diag.classify("HTTP 429 Too Many Requests") == "rate_limit"
    assert diag.classify("glab: 401 Unauthorized") == "auth"
    assert diag.classify('Oauth2: "invalid_grant" expired') == "auth"
    assert diag.classify("ssh: Could not resolve hostname x") == "network"
    assert diag.classify("502 Bad Gateway") == "transient"
    assert diag.classify("No space left on device") == "disk_full"
    assert diag.classify("Disc quota exceeded") == diag.classify("Disk quota exceeded") == "disk_full"  # macOS, Linux
    assert diag.classify("database or disk is full") == "disk_full"
    assert diag.classify(OSError(errno.ENOSPC, "localized full disk")) == "disk_full"
    assert diag.classify(OSError(errno.EDQUOT, "localized quota")) == "disk_full"
    assert proc.classify_error(OSError(errno.ENOSPC, "localized full disk")) == "disk_full"
    assert proc.classify_error("No space left on device") == "disk_full"
    assert diag.classify("mux_client_request_session: write packet: Broken pipe") == "ssh_mux"
    assert diag.classify("muxclient: master hello exchange failed") == "ssh_mux"
    assert diag.classify("ControlSocket /tmp/s already exists, disabling multiplexing") == "ssh_mux"
    assert diag.classify("Control socket connect(/tmp/s): Connection refused") == "ssh_mux"
    assert proc.classify_error("mux_client_request_session: write packet: Broken pipe") == "ssh_mux"
    assert diag.classify("Write failed: Broken pipe") == "network"
    assert diag.classify("weird") == "other"


def test_span_install_errors_and_summary(diag_env):
    with diag.span("cmd", tool="gh") as s:
        s["rc"] = 0
    e = _events()[-1]
    assert e["kind"] == "cmd" and e["ok"] is True and e["rc"] == 0 and e["secs"] >= 0

    with pytest.raises(RuntimeError), diag.span("cmd", tool="gh"):
        raise RuntimeError(f"gh pr view 12: HTTP 404 for {FAKE_REPO_PATH}")
    e = _events()[-1]
    assert e["ok"] is False and e["err"] == "RuntimeError" and e["msg_class"] == "not_found", e
    assert e["where"] and e["where"][-1].startswith("test_diag.py:"), e
    assert "someone" not in json.dumps(e)

    # install: an uncaught exception is recorded, and a child process joins the parent's run id
    child_py = diag_env / "child.py"
    child_py.write_text(f"import sys; sys.path.insert(0, {str(ROOT / 'scripts')!r}); import diag; diag.event('child')\n")
    code = (
        f"import sys, subprocess; sys.path.insert(0, {str(ROOT / 'scripts')!r}); import diag; diag.install('probe'); "
        f"subprocess.run([sys.executable, {str(child_py)!r}]); raise ValueError('secret text')"
    )
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={**os.environ})
    assert p.returncode == 1 and "ValueError" in p.stderr  # the original hook still prints the traceback
    child, unc = _events()[-2:]
    assert child["kind"] == "child" and unc["kind"] == "uncaught" and unc["err"] == "ValueError" and unc["comp"] == "probe", (child, unc, p.stderr)
    assert child["run"] == unc["run"] and "secret" not in diag.path().read_text()

    # reading: errors group, summary has its keys
    g = diag.errors(diag.read())
    assert any(x["err"] == "RuntimeError" and x["msg_class"] == "not_found" for x in g), g
    (diag_env / "config.json").write_text(
        json.dumps({"me": "octo", "merge_method": "squash", "agents": ["claude", "x"], "require_human_approval": False, "blocking": {"team": ["a"]}})
    )
    s = diag.summary(0)
    assert {"version", "env", "config", "errors_24h", "top_errors", "spans", "automations"} <= set(s)
    assert s["config"] == {
        "me": "str",
        "merge_method": "squash",
        "agents": ["claude"],
        "require_human_approval": False,
        "blocking": "dict",
    }, s["config"]
    assert s["spans"]["cmd.gh"]["n"] == 2 and s["spans"]["cmd.gh"]["fail"] == 0.5


def test_event_log_rotation(diag_env, monkeypatch):
    monkeypatch.setattr(diag, "MAX", 2000)
    for _ in range(300):
        diag.event("fill", rc=0)
    files = sorted(p.name for p in diag.path().parent.glob("events.jsonl*"))
    assert files == ["events.jsonl", "events.jsonl.1", "events.jsonl.2", "events.jsonl.3"], files
    assert diag.path().stat().st_size < 2000 + 200


def test_doctor_checks_and_auto_timer(diag_env, monkeypatch):
    bin_ = diag_env / "bin"
    bin_.mkdir()
    (bin_ / "glab").write_text("#!/bin/sh\necho '401 Unauthorized' >&2; exit 1\n")
    (bin_ / "gh").write_text(f'#!/bin/sh\n[ "$1" = auth ] && exit 0\necho "$@" > {diag_env}/gh.args; cat > {diag_env}/gh.body; echo https://github.com/x/y/issues/9\n')
    for x in ("glab", "gh"):
        (bin_ / x).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")
    (diag_env / "config.json").write_text(json.dumps({"agents": ["codex"]}))
    (diag_env / "automations.json").write_text(json.dumps({"nightly": {"schedule": "0 3 * * *"}}))
    (diag_env / "auto").mkdir(exist_ok=True)
    dead = subprocess.Popen(["true"])
    dead.wait()
    (diag_env / "auto" / "nightly.pid").write_text(str(dead.pid))
    (diag_env / "orchestrator-phase-1.pid").write_text("{}")  # no pid in it: skipped, not a crash

    orig_which = shutil.which  # hide a host-installed codex in /usr/bin so agent_codex sees none
    monkeypatch.setattr(shutil, "which", lambda c, *a, **k: None if c == "codex" else orig_which(c, *a, **k))
    monkeypatch.setattr(diag.bins, "DIRS", ())  # nor one in ~/.local/bin, where bins.find looks next
    d = {c["check"]: c for c in diag.doctor()["checks"]}
    assert d["glab_auth"] == {"check": "glab_auth", "ok": False, "rc": 1, "msg_class": "auth"}, d
    assert d["gh_auth"]["ok"] and d["agent_codex"]["ok"] is False and d["disk"]["ok"] and d["home_writable"]["ok"], d
    assert d["auto_timer"] == {"check": "auto_timer", "ok": False, "state": "missing"} and d["stale_pids"]["n"] == 1, d

    auto.tick()  # a 3am automation isn't due now, but the tick still leaves its heartbeat
    assert {c["check"]: c for c in diag.doctor()["checks"]}["auto_timer"]["state"] == "fresh"


def _agents(monkeypatch, states, config=None, quick=False):
    """doctor's agent checks by name, and `fixes`, when `states` maps each installed agent to unavailable()'s answer."""
    import harness
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.setattr(diag, "_cli", lambda name: name in states)
    monkeypatch.setattr(harness, "unavailable", lambda name, sub="default": states[name])
    monkeypatch.setattr(diag, "_claude_set_up", lambda env: True)
    out = []
    diag._doctor_agents(lambda check, ok, **kw: out.append(diag.clean({"check": check, "ok": ok, **kw})), config, quick)
    d = diag.with_fixes({"ok": all(c.get("ok") is not False for c in out), "checks": out})
    return {c["check"]: c for c in d["checks"]} | ({"fixes": d["fixes"]} if "fixes" in d else {})


def test_doctor_agent_sign_in(diag_env, monkeypatch):
    both = _agents(monkeypatch, {"claude": "auth", "codex": "auth"})
    assert both["agent_cli"] == {"check": "agent_cli", "ok": False, "n": 2, "state": "signed_out"}
    assert both["fixes"] == {"agent_cli": "do one: run claude once, to sign in and answer its setup questions; or codex login"}
    one = _agents(monkeypatch, {"claude": None, "codex": "auth"})  # one is enough; the other is a note
    assert one["agent_cli"] == {"check": "agent_cli", "ok": True, "n": 2} and "ok" not in one["agent_codex"] and "fixes" not in one
    none = _agents(monkeypatch, {})
    assert none["agent_cli"] == {"check": "agent_cli", "ok": False, "n": 0, "state": "missing"}
    assert none["fixes"]["agent_cli"].startswith("install a coding agent")
    # an agent whose sign-in greenlight can't see isn't called signed in
    assert _agents(monkeypatch, {"gemini": None})["agent_cli"] == {"check": "agent_cli", "ok": True, "n": 1, "state": "unchecked"}
    # --quick runs no commands, so it never asks
    assert _agents(monkeypatch, {"claude": "auth"}, quick=True) == {"agent_cli": {"check": "agent_cli", "ok": True, "n": 1}}


def test_doctor_configured_agents_must_be_signed_in(diag_env, monkeypatch):
    d = _agents(monkeypatch, {"claude": None, "codex": "auth"}, ["claude", "codex", "agy", 3])
    assert d == {"agent_claude": {"check": "agent_claude", "ok": True},
                 "agent_codex": {"check": "agent_codex", "ok": False, "state": "signed_out"},
                 "agent_agy": {"check": "agent_agy", "ok": False, "state": "missing"},
                 "fixes": {"agent_codex": "codex login", "agent_agy": 'install agy, or take it out of "agents" in ~/.greenlight/config.json'}}


def test_doctor_agent_signed_in_through_a_subscription(diag_env, monkeypatch):
    import harness
    import subscriptions
    monkeypatch.setattr(subscriptions, "for_harness", lambda name: [{"id": "work"}, {"id": "home"}])
    monkeypatch.setattr(diag, "_cli", lambda name: name == "claude")
    monkeypatch.setattr(diag, "_claude_set_up", lambda env: True)
    monkeypatch.setattr(harness, "unavailable", lambda name, sub="default": None if sub == "home" else "auth")
    assert diag._agent_state("claude") == "ready"
    monkeypatch.setattr(harness, "unavailable", lambda name, sub="default": "auth")
    assert diag._agent_state("claude") == "signed_out"


def test_doctor_agent_probe_errors_fail_instead_of_unchecked(diag_env, monkeypatch):
    import harness
    import subscriptions
    monkeypatch.setattr(diag, "_cli", lambda name: name == "claude")
    monkeypatch.setattr(subscriptions, "for_harness", lambda name: (_ for _ in ()).throw(subscriptions.ConfigError("bad")))
    assert diag._agent_state("claude") == "invalid"
    out = []
    diag._doctor_agents(lambda check, ok, **kw: out.append(diag.clean({"check": check, "ok": ok, **kw})), None)
    d = diag.with_fixes({"ok": all(c.get("ok") is not False for c in out), "checks": out})
    by = {c["check"]: c for c in d["checks"]}
    assert d["ok"] is False and by["agent_cli"] == {"check": "agent_cli", "ok": False, "n": 1, "state": "invalid"}
    assert by["agent_claude"] == {"check": "agent_claude", "ok": False, "state": "invalid"}
    assert d["fixes"] == {"agent_claude": 'fix "harnesses.claude.subscriptions" in ~/.greenlight/config.json'}

    monkeypatch.setattr(subscriptions, "for_harness", lambda name: [{"id": "default"}])
    monkeypatch.setattr(harness, "unavailable", lambda name, sub="default": (_ for _ in ()).throw(RuntimeError("boom")))
    assert diag._agent_state("claude") == "error"
    out.clear()
    diag._doctor_agents(lambda check, ok, **kw: out.append(diag.clean({"check": check, "ok": ok, **kw})), ["claude"])
    d_err = diag.with_fixes({"ok": False, "checks": out})
    assert d_err["checks"] == [{"check": "agent_claude", "ok": False, "state": "error"}]
    assert d_err["fixes"] == {"agent_claude": "check claude directly (sign-in probe failed)"}

    # Short-circuit: a ready first subscription returns immediately without probing a broken second one
    probed = []
    monkeypatch.setattr(subscriptions, "for_harness", lambda name: [{"id": "first"}, {"id": "second"}])
    def probe(name, sub="default"):
        probed.append(sub)
        if sub == "first":
            return None
        raise RuntimeError("later sub should not be probed")
    monkeypatch.setattr(harness, "unavailable", probe)
    monkeypatch.setattr(diag, "_claude_set_up", lambda env: True)
    assert diag._agent_state("codex") == "missing"  # only claude is installed via _cli above
    assert diag._agent_state("claude") == "ready" and probed == ["first"]

    # When no subscription is ready, an error beats unchecked/setup_unfinished regardless of subscription order
    monkeypatch.setattr(diag, "_claude_set_up", lambda env: None)
    for order in ([{"id": "bad"}, {"id": "unreadable"}], [{"id": "unreadable"}, {"id": "bad"}]):
        monkeypatch.setattr(subscriptions, "for_harness", lambda name, _o=order: _o)
        monkeypatch.setattr(
            harness, "unavailable",
            lambda name, sub="default": (_ for _ in ()).throw(RuntimeError("boom")) if sub == "bad" else None,
        )
        assert diag._agent_state("claude") == "error", order

    # Missing LOGIN_CHECKED attribute degrades to "error" instead of crashing doctor()
    monkeypatch.delattr(harness, "LOGIN_CHECKED")
    assert diag._agent_state("claude") == "error"


def test_doctor_claude_signed_in_but_never_set_up(tmp_path, monkeypatch):
    """After `claude auth login` alone, the first agent stops on Claude's "Choose the text style"."""
    import harness
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(diag, "_cli", lambda name: name in ("claude", "codex"))
    monkeypatch.setattr(harness, "unavailable", lambda name, sub="default": None if name == "claude" else "auth")
    def cli():
        out = []
        diag._doctor_agents(lambda check, ok, **kw: out.append(diag.clean({"check": check, "ok": ok, **kw})), None)
        return diag.with_fixes({"ok": True, "checks": out})
    d = cli()
    assert d["checks"][0] == {"check": "agent_cli", "ok": False, "n": 2, "state": "signed_out"}
    assert {"check": "agent_claude", "state": "setup_unfinished"} in d["checks"] and "run claude once" in d["fixes"]["agent_cli"]
    (tmp_path / ".claude.json").write_text('{"hasCompletedOnboarding": true}')
    assert cli()["checks"][0]["ok"] is True
    (tmp_path / ".claude.json").write_text("{")
    assert diag._agent_state("claude") == "unchecked"


def test_doctor_says_a_mac_hides_the_sign_in_from_ssh(monkeypatch):
    monkeypatch.setattr(diag.sys, "platform", "darwin")
    monkeypatch.setenv("SSH_CONNECTION", "x")
    assert "Terminal" in diag._login_fix("claude") and diag._login_fix("codex") == "codex login"
    assert "Terminal" not in diag._login_fix("claude", "setup_unfinished")  # sign-in was already visible over ssh
    monkeypatch.delenv("SSH_CONNECTION")
    assert "Terminal" not in diag._login_fix("claude")


def test_doctor_fixes_match_the_failure():
    def fix(check, **kw):
        return diag.with_fixes({"ok": False, "checks": [{"check": check, "ok": False, **kw}]}).get("fixes", {}).get(check)
    assert fix("glab_auth", msg_class="auth").startswith("glab auth login")
    assert fix("glab_auth", msg_class="timeout") == "run glab auth status to see what's wrong"  # not a sign-in problem
    assert "brew install worktrunk" in fix("worktrunk", state="missing") and "brew install tmux" in fix("tmux", state="missing")
    assert "auto.py tick" in fix("stale_pids")
    assert fix("unknown_check") is None
    # signed-out agent_cli without matching agent_* notes falls back cleanly instead of emitting a dangling "do one: "
    assert fix("agent_cli", state="signed_out").startswith("install a coding agent")
    # bare agent names without the "agent_" prefix do not trigger the agent fix branch
    assert fix("claude", state="missing") is None


def test_doctor_reports_a_missing_worktrunk(diag_env, monkeypatch):
    import ade
    monkeypatch.setattr(ade, "name", lambda **kw: "native")
    monkeypatch.setattr(diag, "_cli", lambda name: name != "wt")
    out = {}
    diag._doctor_ade(lambda check, ok, **kw: out.update({check: (ok, kw.get("state"))}))
    assert out["worktrunk"] == (False, "missing") and out["tmux"] == (True, None)


def test_doctor_cli_real_agent_sign_in_and_subscriptions(tmp_path):
    """End-to-end `diag.py doctor` with real executable fixtures and real subscription dirs (no mocks)."""
    gl_home = tmp_path / "gl"
    user_home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    for d in (gl_home, user_home, bin_dir):
        d.mkdir()
    (gl_home / "imported.json").write_text("{}")
    for tool in ("tmux", "git", "wt", "gh", "glab", "ps"):
        p = bin_dir / tool
        p.write_text("#!/bin/sh\nexit 0\n")
        p.chmod(0o755)
    marker = tmp_path / "probe.ran"
    claude_flag = tmp_path / "claude.in"
    claude = bin_dir / "claude"
    claude.write_text(
        f'#!/bin/sh\necho "$*" >> "{marker}"\n'
        f'if [ -f "{claude_flag}" ]; then echo \'{{"loggedIn": true}}\'; exit 0; fi\n'
        'echo \'{"loggedIn": false}\'; exit 1\n'
    )
    codex = bin_dir / "codex"
    codex.write_text(f'#!/bin/sh\necho "$*" >> "{marker}"\necho "Not logged in" >&2; exit 1\n')
    for exe in (claude, codex):
        exe.chmod(0o755)
    # Hide any host-installed extra agent CLIs in /usr/local/bin or /opt/homebrew/bin
    hide_others = {a: {"bin": str(tmp_path / "no-such-bin")} for a in ("agy", "gemini", "opencode", "pi")}
    (gl_home / "config.json").write_text(json.dumps({"harnesses": hide_others}))

    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(user_home),
        "GREENLIGHT_HOME": str(gl_home),
        "GREENLIGHT_ADE": "native",
        "GREENLIGHT_TMUX_SOCKET": f"gl-test-{os.getpid()}",
        "WORKTRUNK_BIN": str(bin_dir / "wt"),
    }

    def run_doc(*args):
        p = subprocess.run([sys.executable, str(ROOT / "scripts" / "diag.py"), "doctor", *args],
                           capture_output=True, text=True, env=env, timeout=30)
        return p.returncode, json.loads(p.stdout)

    # 1. --quick runs no agent commands at all
    rc_q, dq = run_doc("--quick")
    by_q = {c["check"]: c for c in dq["checks"]}
    assert not marker.exists(), f"--quick ran a probe: {marker.read_text()}"
    assert by_q["agent_cli"] == {"check": "agent_cli", "ok": True, "n": 2}, (rc_q, dq)

    # 2. Both claude and codex signed out -> fails with fixes for both
    rc, d = run_doc()
    by = {c["check"]: c for c in d["checks"]}
    assert rc == 1 and d["ok"] is False and marker.exists()
    assert by["agent_cli"] == {"check": "agent_cli", "ok": False, "n": 2, "state": "signed_out"}
    assert d["fixes"]["agent_cli"] == "do one: run claude once, to sign in and answer its setup questions; or codex login"

    # 3. Claude signed in without onboarding -> setup_unfinished; once .claude.json is set up -> passes with codex as note
    claude_flag.write_text("ok")
    rc_setup, d_setup = run_doc()
    by_setup = {c["check"]: c for c in d_setup["checks"]}
    assert rc_setup == 1 and by_setup["agent_claude"] == {"check": "agent_claude", "state": "setup_unfinished"}
    (user_home / ".claude.json").write_text('{"hasCompletedOnboarding": true}')
    rc_one, d_one = run_doc()
    by_one = {c["check"]: c for c in d_one["checks"]}
    assert by_one["agent_cli"] == {"check": "agent_cli", "ok": True, "n": 2}
    assert by_one["agent_codex"] == {"check": "agent_codex", "state": "signed_out"}
    assert "agent_cli" not in d_one.get("fixes", {}) and "agent_codex" not in d_one.get("fixes", {})
    assert rc_one == 0 and d_one["ok"] is True

    # 4. Non-default codex subscription: default ~/.codex credentials don't pass it, and fix names CODEX_HOME without leaking dir/id
    (user_home / ".codex").mkdir()
    (user_home / ".codex" / "auth.json").write_text(json.dumps({"OPENAI_API_KEY": "sk-default"}))
    team_dir = user_home / ".codex-team"
    team_dir.mkdir()
    (gl_home / "config.json").write_text(json.dumps({
        "agents": ["codex"],
        "harnesses": {"codex": {"subscriptions": [{"id": "team", "home": str(team_dir)}]}},
    }))
    rc_sub, d_sub = run_doc()
    by_sub = {c["check"]: c for c in d_sub["checks"]}
    assert rc_sub == 1 and by_sub["agent_codex"] == {"check": "agent_codex", "ok": False, "state": "signed_out"}
    assert "CODEX_HOME=<home>" in d_sub["fixes"]["agent_codex"] and "codex login" in d_sub["fixes"]["agent_codex"]
    assert "team" not in d_sub["fixes"]["agent_codex"] and str(team_dir) not in d_sub["fixes"]["agent_codex"]
    (team_dir / "auth.json").write_text(json.dumps({"OPENAI_API_KEY": "sk-team"}))
    rc_sub_ok, d_sub_ok = run_doc()
    assert rc_sub_ok == 0 and {c["check"]: c for c in d_sub_ok["checks"]}["agent_codex"] == {"check": "agent_codex", "ok": True}

    # 5. Multi-subscription Claude onboarding: sign-in and completed onboarding must belong to the same subscription
    sub_a, sub_b = user_home / ".claude-a", user_home / ".claude-b"
    sub_a.mkdir()
    sub_b.mkdir()
    (sub_b / ".claude.json").write_text('{"hasCompletedOnboarding": true}')  # onboarded, but signed out
    claude.write_text(
        f'#!/bin/sh\nif [ "$CLAUDE_CONFIG_DIR" = "{sub_a}" ]; then echo \'{{"loggedIn": true}}\'; exit 0; fi\n'
        'echo \'{"loggedIn": false}\'; exit 1\n'
    )
    claude.chmod(0o755)
    (gl_home / "config.json").write_text(json.dumps({
        "agents": ["claude"],
        "harnesses": {"claude": {"subscriptions": [
            {"id": "sub_a", "config_dir": str(sub_a)},
            {"id": "sub_b", "config_dir": str(sub_b)},
        ]}},
    }))
    rc_ca, d_ca = run_doc()
    assert rc_ca == 1 and {c["check"]: c for c in d_ca["checks"]}["agent_claude"] == {"check": "agent_claude", "ok": False, "state": "setup_unfinished"}
    assert "CLAUDE_CONFIG_DIR=<config_dir>" in d_ca["fixes"]["agent_claude"]
    (sub_a / ".claude.json").write_text('{"hasCompletedOnboarding": true}')
    rc_ca_ok, d_ca_ok = run_doc()
    assert rc_ca_ok == 0 and {c["check"]: c for c in d_ca_ok["checks"]}["agent_claude"] == {"check": "agent_claude", "ok": True}

    # 6. Broken subscription config fails doctor instead of passing as unchecked
    (gl_home / "config.json").write_text(json.dumps({"harnesses": {**hide_others, "claude": {"subscriptions": []}}}))
    rc_bad, d_bad = run_doc()
    by_bad = {c["check"]: c for c in d_bad["checks"]}
    assert rc_bad == 1 and d_bad["ok"] is False
    assert by_bad["agent_claude"] == {"check": "agent_claude", "ok": False, "state": "invalid"}
    assert d_bad["fixes"]["agent_claude"] == 'fix "harnesses.claude.subscriptions" in ~/.greenlight/config.json'


def test_doctor_fixes_stay_out_of_the_bundle(diag_env, monkeypatch, capsys):
    bin_ = diag_env / "bin"
    bin_.mkdir()
    (bin_ / "gh").write_text("#!/bin/sh\necho 'not logged in' >&2; exit 1\n")
    (bin_ / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")
    monkeypatch.setattr(diag.bins, "DIRS", ())
    orig_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda c, *a, **k: None if c in ("glab", "codex") else orig_which(c, *a, **k))
    (diag_env / "config.json").write_text(json.dumps({"agents": ["codex"]}))

    real_doc = diag.doctor()
    assert real_doc["ok"] is False and "fixes" not in real_doc
    assert "fixes" not in diag.bundle(0)["doctor"]

    with pytest.raises(SystemExit) as e:
        diag.main(["doctor"])
    shown = json.loads(capsys.readouterr().out)
    assert e.value.code == 1
    assert shown["fixes"]["gh_auth"] == "gh auth login"
    assert shown["fixes"]["agent_codex"] == 'install codex, or take it out of "agents" in ~/.greenlight/config.json'
    shown_by = {c["check"]: c for c in shown["checks"]}
    real_by = {c["check"]: c for c in real_doc["checks"]}
    assert shown_by["gh_auth"] == real_by["gh_auth"] and shown_by["agent_codex"] == real_by["agent_codex"]
    assert all("fix" not in c and "fixes" not in c for c in shown["checks"])


def test_doctor_forge_timeout_continues_and_suggests_status(diag_env, monkeypatch):
    bin_ = diag_env / "bin"
    bin_.mkdir()
    for tool in ("glab", "gh"):
        p = bin_ / tool
        p.write_text("#!/bin/sh\nexit 0\n")
        p.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")
    monkeypatch.setattr(diag.bins, "DIRS", ())
    monkeypatch.setattr(diag, "_doctor_agents", lambda add, agents, quick=False: add("agent_cli", True, n=1))
    real_run = subprocess.run

    def fake_run(cmd, *a, **kw):
        if Path(cmd[0]).name == "glab" and cmd[1:3] == ["auth", "status"]:
            assert kw.get("timeout") == 45
            raise subprocess.TimeoutExpired(cmd, 45)
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", fake_run)
    d = diag.with_fixes(diag.doctor())
    by = {c["check"]: c for c in d["checks"]}
    assert by["glab_auth"]["ok"] is False and by["glab_auth"]["msg_class"] == "timeout"
    assert by["gh_auth"]["ok"] is True
    assert d["fixes"]["glab_auth"] == "run glab auth status to see what's wrong"


def test_doctor_says_a_sign_in_that_only_this_shell_has(diag_env, monkeypatch):
    bin_ = diag_env / "bin"
    bin_.mkdir()
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")
    monkeypatch.setattr(diag.bins, "DIRS", ())
    monkeypatch.setattr(diag, "_doctor_agents", lambda add, agents, quick=False: add("agent_cli", True, n=1))
    for v in (v for vs in diag._TOKEN_VARS.values() for v in vs):
        monkeypatch.delenv(v, raising=False)

    def saved(signed_in):  # a gh and a glab that a token variable signs in, with or without a saved sign-in of their own
        for tool, var in (("gh", "GITHUB_TOKEN"), ("glab", "GITLAB_TOKEN")):
            (bin_ / tool).write_text(f"""#!/bin/sh
[ "$1" = auth ] || {{ echo "{tool} version 9.9.9"; exit 0; }}
[ -n "${var}" ] || {signed_in} || {{ echo "You are not logged into any GitHub hosts" >&2; exit 1; }}
""")
            (bin_ / tool).chmod(0o755)
        d = diag.with_fixes(diag.doctor())
        return {c["check"]: c for c in d["checks"] if c["check"].endswith(("_saved", "_auth"))}, d.get("fixes", {})
    monkeypatch.setenv("GITHUB_TOKEN", "made-up")
    monkeypatch.setenv("GITLAB_TOKEN", "made-up")
    got, fixes = saved("false")
    assert got["gh_auth"]["ok"] and got["glab_auth"]["ok"], got
    assert got["gh_saved"] == {"check": "gh_saved", "ok": False, "state": "env_only"} and not got["glab_saved"]["ok"], got
    assert "env -u GH_TOKEN -u GITHUB_TOKEN gh auth login" in fixes["gh_saved"] and "glab auth login" in fixes["glab_saved"]
    assert not {"gh_saved", "glab_saved"} & set(saved("true")[0])  # signed in without the variable too
    monkeypatch.delenv("GITHUB_TOKEN")
    monkeypatch.delenv("GITLAB_TOKEN")
    assert not {"gh_saved", "glab_saved"} & set(saved("true")[0])  # no variable: nothing to add


def test_doctor_names_a_gh_or_glab_too_old_for_greenlight(diag_env, monkeypatch):
    bin_ = diag_env / "bin"
    bin_.mkdir()
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")
    monkeypatch.setattr(diag.bins, "DIRS", ())
    monkeypatch.setattr(diag, "_doctor_agents", lambda add, agents, quick=False: add("agent_cli", True, n=1))

    def versions(gh, glab, signed_in=0):
        for tool, said in (("gh", gh), ("glab", glab)):
            (bin_ / tool).write_text(f'#!/bin/sh\n[ "$1" = auth ] && exit {signed_in}\necho "{said}"\n')
            (bin_ / tool).chmod(0o755)
        d = diag.with_fixes(diag.doctor())
        return [c for c in d["checks"] if c["check"].endswith("_version")], d.get("fixes", {})

    old, fixes = versions("gh version 2.45.0 (2024-03-04 Ubuntu 2.45.0-1)", "glab version 1.36.0 (2024-02-05)")
    assert {c["check"]: (c["ok"], c["state"], c["version"]) for c in old} == {
        "gh_version": (False, "old", "2.45"), "glab_version": (False, "old", "1.36")}, old
    assert "2.48" in fixes["gh_version"] and "1.37" in fixes["glab_version"]
    assert versions("gh version 2.48.0 (2024-04-17)", "glab 1.112.0 (abc)")[0] == [], "1.112 is newer than 1.37"
    assert versions("gh version DEV", "glab DEV")[0] == [], "a build of its own: nothing to compare"
    assert versions("gh version 2.45.0", "glab 1.36.0", signed_in=1)[0] == [], "signing in comes first"


def test_doctor_names_a_worktrunk_too_old_for_greenlight(diag_env, monkeypatch):
    wt = diag_env / "wt"
    monkeypatch.setenv("WORKTRUNK_BIN", str(wt))
    monkeypatch.setattr(diag, "_doctor_agents", lambda add, agents, quick=False: add("agent_cli", True, n=1))

    def version(said):
        wt.write_text(f"#!/bin/sh\necho '{said}' >&2\n")  # Worktrunk 0.35 and earlier print it on stderr
        wt.chmod(0o755)
        d = diag.with_fixes(diag.doctor())
        return [c for c in d["checks"] if c["check"] == "worktrunk_version"], d.get("fixes", {})
    monkeypatch.setattr(diag, "bins", mock.Mock(find=lambda name, **kw: str(wt) if name == "wt" else None))  # no gh or glab to ask
    old, fixes = version("wt v0.34.2")
    assert old == [{"check": "worktrunk_version", "ok": False, "state": "old", "version": "0.34"}] and "0.35" in fixes["worktrunk_version"]
    assert not [c for c in diag.doctor(quick=True)["checks"] if c["check"] == "worktrunk_version"], "quick runs no program"
    assert version("wt v0.35.0")[0] == []


def test_usage_rollup_and_auto_reply_and_execute(diag_env, monkeypatch):
    # usage: chat turns and automation runs roll up per harness.model; orchestrator and skipped runs aren't agent runs
    for o, c in ((1200, 5.123), (800, 3.0)):
        diag.event("chat_turn", ok=True, harness="claude", model="opus", in_tokens=9000, out_tokens=o, cost_cents=c, secs=2.0)
    diag.event("chat_turn", ok=False, harness="codex", secs=1.0)
    diag.event("automation", status="ok", engine="codex", in_tokens=500, out_tokens=50, secs=9.0)
    diag.event("automation", status="ok", engine="orchestrator", secs=9.0)
    diag.event("automation", status="skipped", secs=0.1)
    u = diag.summary(0)["usage"]
    assert u == {
        "claude.opus": {"turns": 2, "runs": 0, "in_tokens": 18000, "out_tokens": 2000, "cost_usd": 0.08123},
        "codex.default": {"turns": 1, "runs": 1, "in_tokens": 500, "out_tokens": 50, "cost_usd": 0.0},
    }, u

    # automations stream JSON: reply() keeps the reply, step titles and plain stderr lines, and reads the tokens
    claude = "\n".join(
        json.dumps(x)
        for x in [
            {"type": "system", "subtype": "init", "session_id": "s"},
            {
                "type": "result",
                "result": "All green.",
                "usage": {"input_tokens": 10, "cache_read_input_tokens": 90, "output_tokens": 7},
                "total_cost_usd": 0.0123,
            },
        ]
    )
    text, tok, failed = auto.reply("claude", "warning: plain stderr\n42\n" + claude)
    assert text == "warning: plain stderr\n42\nAll green." and tok == {"in_tokens": 100, "out_tokens": 7, "cost_cents": 1.23}, (text, tok)
    assert not failed
    assert auto.reply("claude", "Error: not logged in") == ("Error: not logged in", {}, False)
    assert auto.reply("codex", '{"type": "item.started", "item": {"type": "command_execution"}}\nboom') == ("boom", {}, False)

    # end to end: a fake claude on PATH streams JSON; the run's record, log and event carry tokens, and a limit still falls back
    bin_ = diag_env / "bin"
    bin_.mkdir()
    (bin_ / "claude").write_text(
        f"#!/bin/sh\ncat >/dev/null\necho 'note: plain stderr' >&2\n"
        f"[ -f {diag_env}/limit ] && {{ echo \"You've hit your usage limit\" >&2; exit 1; }}\n"
        f"cat <<'J'\n{claude}\nJ\n"
    )
    (bin_ / "codex").write_text("#!/bin/sh\ncat >/dev/null\necho 'codex says done'\n")
    for x in ("claude", "codex"):
        (bin_ / x).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")
    monkeypatch.setitem(auto.CONFIG, "agents", ["claude", "codex"])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    (diag_env / "automations.json").write_text(json.dumps({"t": {"schedule": "0 3 * * *", "prompt": "hi", "provider": "claude", "model": "opus"}}))

    auto.execute("t")
    r = json.loads((diag_env / "auto" / "runs.jsonl").read_text().splitlines()[-1])
    assert (r["status"], r["engine"], r["in_tokens"], r["out_tokens"], r["cost_cents"], r["model"]) == ("ok", "claude", 100, 7, 1.23, "opus"), r
    assert Path(r["log"]).read_text() == "$ claude\nnote: plain stderr\nAll green.\n[exit 0]\n", Path(r["log"]).read_text()
    ev = [e for e in diag.read(0) if e["kind"] == "automation"][-1]
    assert (ev["in_tokens"], ev["out_tokens"], ev["cost_cents"], ev["model"]) == (100, 7, 1.23, "opus"), ev
    assert diag.summary(0)["usage"]["claude.opus"]["runs"] == 1
    assert diag.automations()[-1]["in_tokens"] == 100

    (diag_env / "limit").touch()
    auto.execute("t")
    r = json.loads((diag_env / "auto" / "runs.jsonl").read_text().splitlines()[-1])
    assert (r["status"], r["engine"], r["summary"]) == ("ok", "codex", "codex says done") and "in_tokens" not in r, r


def test_codex_rollout_usage_delta(diag_env, monkeypatch):
    # codex: a resumed thread's usage is the thread's total, so the turn's is the difference from its rollout's last token_count
    monkeypatch.setattr(chat, "CODEX_SESSIONS", str(diag_env / "codex"))
    (diag_env / "codex" / "2026" / "11" / "21").mkdir(parents=True)
    (diag_env / "codex" / "2026" / "11" / "21" / "rollout-x-th1.jsonl").write_text(
        json.dumps({"payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 1000, "output_tokens": 100}}}}) + "\n"
    )
    n = chat.Norm()
    n.base = chat.codex_base("th1")
    n.codex({"type": "turn.completed", "usage": {"input_tokens": 1600, "output_tokens": 160}})
    assert (n.tin, n.tout) == (600, 60) and chat.codex_base("none") is None, (n.tin, n.tout)
    monkeypatch.setattr(chat, "TURN", {"harness": "codex", "model": "gpt", "t": 0, "norm": n})
    with contextlib.redirect_stdout(io.StringIO()):
        chat.emit(e="done", ok=True, text="x", context=5, window=None, ms=None)
    ev = [e for e in diag.read(0) if e["kind"] == "chat_turn"][-1]
    assert (ev["harness"], ev["in_tokens"], ev["out_tokens"]) == ("codex", 600, 60) and "cost_cents" not in ev, ev


def test_crash_reports_bundle_and_report_flow(diag_env, monkeypatch):
    bin_ = diag_env / "bin"
    bin_.mkdir()
    (bin_ / "gh").write_text(f'#!/bin/sh\n[ "$1" = auth ] && exit 0\necho "$@" > {diag_env}/gh.args; cat > {diag_env}/gh.body; echo https://github.com/x/y/issues/9\n')
    (bin_ / "glab").write_text("#!/bin/sh\nexit 1\n")  # else bundle's doctor runs a host /usr/bin/glab, which waits on gitlab.com
    for x in ("glab", "gh"):
        (bin_ / x).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")

    # crash reports: the crashed thread's frames by image name and symbol; a frame naming a path is dropped
    crash = diag_env / "crashes"
    crash.mkdir()
    (crash / "Greenlight-2026-11-21-101010.ips").write_text(
        json.dumps({"build_version": "abc1234"})
        + "\n"
        + json.dumps(
            {
                "codeSigningID": "dev.greenlight.app",
                "exception": {"type": "EXC_BAD_ACCESS", "signal": "SIGSEGV"},
                "faultingThread": 1,
                "usedImages": [{"name": "Greenlight", "path": FAKE_APP_PATH}],
                "threads": [
                    {"frames": []},
                    {
                        "frames": [
                            {"imageIndex": 0, "symbol": "AppDelegate.scan()"},
                            {"imageIndex": 0, "symbol": FAKE_SYM_PATH},
                            {"imageIndex": 7, "imageOffset": 16},
                        ]
                    },
                ],
            }
        )
    )
    (crash / "Greenlight-bad.ips").write_text("not json")
    (crash / "GreenlightPhotos-2026.ips").write_text("{}\n" + json.dumps({"codeSigningID": "com.other.photos"}))
    (crash / "GreenlightPhotos2-2026.ips").write_text("{}\n" + json.dumps({"codeSigningID": "io.github.cbarraford.greenlightphotos"}))
    c = diag.crashes(0)
    ips = crash / "Greenlight-2026-11-21-101010.ips"  # a downloaded release's crash counts too: its own bundle id (and dotted helpers)
    own = ips.read_text()
    for cid in ("io.github.cbarraford.greenlight", "io.github.cbarraford.greenlight.gl-sim"):
        ips.write_text(own.replace("dev.greenlight.app", cid))
        assert len(diag.crashes(0)) == 1, cid
    ips.write_text(own)
    assert c == [{"ts": c[0]["ts"], "v": "abc1234", "exc": "EXC_BAD_ACCESS", "signal": "SIGSEGV", "frames": ["Greenlight:AppDelegate.scan()", "?:0x10"]}], c

    # export: a bundle re-checks every event, and leaves out one that now hits (a phone-shaped token, a term added to leak.re since)
    diag.event("probe", name=FAKE_PHONE)  # a token by shape, a phone number by audit's patterns
    diag.event("probe", name="quokka")
    (diag_env / "leak.re").write_text("zebracorn\nquokka\n")
    diag._leak = False
    app = [
        {"ts": 1e10, "kind": "js_error", "comp": "app", "name": "TypeError", "line": 3},
        {"ts": 1e10, "kind": "x", "comp": "app", "to": FAKE_APP_EMAIL},
    ]
    app += [{"ts": 1e10, "kind": "ssh_exit", "comp": "app", "verb": v, "rc": 2} for v in ("dash.stream", "greenlight.scan")]
    app += app[-1:]  # and an exact repeat, as when the app shares this machine
    b = diag.bundle(0, app)
    assert sorted(e["verb"] for e in b["events"] if e["kind"] == "ssh_exit") == ["dash.stream", "greenlight.scan"], b["events"][-4:]
    text = json.dumps(b)
    assert FAKE_PHONE not in text and "quokka" not in text and FAKE_APP_EMAIL not in text and "zebracorn" not in text, text[-800:]
    assert b["manifest"]["left_out"] == 1 and any(e.get("name") == "TypeError" for e in b["events"]), b["manifest"]
    assert not any("to" in e for e in b["events"] if e.get("kind") == "x")
    assert set(b) == {"manifest", "summary", "doctor", "errors", "events"} and "top_errors" not in b["summary"]
    assert b["summary"]["crashes"][0]["exc"] == "EXC_BAD_ACCESS" and "someone" not in text

    # report: the user's own text is checked too, and blocks; a preview files nothing; --execute runs gh on the protocol's repo
    r = diag.report("Crash on scan", f"my email is {FAKE_EMAIL}")
    assert r == {"ok": False, "blocked": "description", "reason": "the description contains an email address: take it out and try again"}, r
    assert diag.report("quokka broke", "")["blocked"] == "title"
    r = diag.report("Crash on scan", "It crashed after Rescan.")
    assert r["ok"] and r["preview"] and r["body"].startswith("It crashed after Rescan.") and len(r["body"]) <= diag.ISSUE_MAX
    assert Path(r["bundle"]).exists() and oct(Path(r["bundle"]).stat().st_mode & 0o777) == "0o600"
    r = diag.report("Crash on scan", "It crashed after Rescan.", execute=True)
    assert r["filed"] and r["url"] == "https://github.com/x/y/issues/9", r
    assert (diag_env / "gh.args").read_text().split()[:4] == ["issue", "create", "--repo", diag.REPO]
    assert (diag_env / "gh.body").read_text() == r["body"]
    assert diag.report("Crash on scan", "x", execute=True, shown=r["body"] + f" {FAKE_EMAIL}")["blocked"] == "report"
    diag.report("Crash on scan", "x", execute=True, shown="as previewed")
    assert (diag_env / "gh.body").read_text() == "as previewed"  # the shown body is filed, not a rebuild with newer events

    monkeypatch.setenv("PATH", "/nonexistent")
    monkeypatch.setattr(diag.bins, "DIRS", ())
    with (
        mock.patch.object(diag.shutil, "which", return_value=None),
        mock.patch.object(diag.bins, "find", return_value=None),
        mock.patch.object(diag.subprocess, "run", side_effect=AssertionError("would file a real issue")),
    ):
        r = diag.report("Crash on scan", "It crashed.", execute=True)
    assert r["filed"] is False and r["url"].startswith(f"https://github.com/{diag.REPO}/issues/new?"), r

    # the check fails closed: if the privacy patterns module can't load, nothing is exported
    monkeypatch.setitem(sys.modules, "_gl.redaction", None)
    n = len(list((diag_env / "diag").glob("bundle-*")))
    for fn in (lambda: diag.bundle(0), lambda: diag.report("t", "x")):
        with pytest.raises(ImportError):
            fn()
    assert len(list((diag_env / "diag").glob("bundle-*"))) == n


def test_review_fixes_and_cmd_retry_span(diag_env, monkeypatch):
    # a codex limit is still seen as one (the first done, not turn.failed's dict)
    codex_limit = "\n".join(
        json.dumps(x)
        for x in [
            {"type": "thread.started", "thread_id": "t"},
            {"type": "error", "message": "You've hit your usage limit"},
            {"type": "turn.failed", "error": {"message": "You've hit your usage limit"}},
        ]
    )
    txt, _, failed = auto.reply("codex", codex_limit)
    assert ade_common.LIMIT_RE.search(txt), txt
    assert failed and auto.harness.is_limit_error(txt), txt

    # an empty salt (a crash mid-write) is replaced, not used
    (diag_env / "diag").mkdir(exist_ok=True)
    (diag_env / "diag" / "salt").write_bytes(b"")
    assert len(diag.salt()) == 32 and diag.salt() == diag.salt()

    # a malformed line doesn't break the readers
    with open(diag.path(), "a") as f:
        f.write(json.dumps({"ts": "x", "kind": "cmd"}) + "\n" + json.dumps({"ts": 9e12, "secs": 1}) + "\n")
    diag.summary(0)
    diag.errors(diag.read())
    diag.spans(diag.read())

    # a too-long report keeps its fence and details closed
    fake = {"manifest": {"version": "v", "events": 0, "left_out": 0}, "summary": {"x": "y" * (diag.ISSUE_MAX + 10)}, "errors": [], "events": []}
    body = diag.issue_body("t", fake)
    assert len(body) <= diag.ISSUE_MAX and body.endswith("```\n</details>\n"), body[-80:]

    # a missing body file is a JSON reason, not a traceback
    p = subprocess.run(
        [sys.executable, str(ROOT / "scripts/diag.py"), "report", "--title", "t", "--body-file", "/nonexistent/x"],
        capture_output=True,
        text=True,
        env={**os.environ, "GREENLIGHT_HOME": str(diag_env)},
    )
    assert p.returncode == 1 and json.loads(p.stdout)["ok"] is False and "Traceback" not in p.stderr, (p.stdout, p.stderr)

    # a cmd span that fails once (transient) and then succeeds is ok, with no stale rc or msg_class
    flag = diag_env / "flaky"
    monkeypatch.setattr(greenlight.time, "sleep", lambda _s: None)
    out = greenlight.run(
        ["/bin/sh", "-c", f'PATH=/bin:/usr/bin; [ -e {flag} ] && echo fine || {{ touch {flag}; echo "502 Bad Gateway" >&2; exit 1; }}'],
        tries=2,
    )
    assert out.strip() == "fine"
    last = [e for e in diag.read() if e.get("kind") == "cmd"][-1]
    assert last.get("ok") is True and last["tries"] == 2 and "rc" not in last and "msg_class" not in last, last


def test_stage_summary(diag_env, monkeypatch):
    # #208 phase 0: the app's stage draws roll up by source and draw, with per-turn times to the first card and the last draw
    app = diag_env / "app.jsonl"
    monkeypatch.setattr(diag, "app_path", lambda: app)
    rows = [
        {"draw": "wait", "by": "app", "turn": 1, "n": 1, "at": 0.01},  # the wait card isn't the first card
        {"draw": "spec", "by": "dwim", "card": "table", "turn": 1, "n": 2, "at": 1.5},
        {"draw": "text", "by": "chief", "turn": 1, "n": 3, "at": 9.0},
        {"draw": "wait", "by": "app", "turn": 2, "n": 1, "at": 0.0},
        {"draw": "spec", "by": "fast", "card": "list", "turn": 2, "n": 2, "at": 4.0, "mid": True, "req_secs": 1.2},
        {"draw": "spec", "by": "fast", "card": "stat", "turn": 2, "n": 3, "at": 6.0, "req_secs": 1.4},
        {"draw": "spec", "by": "app", "card": "list"},  # a workspace card outside any turn: counted, not timed
        {"draw": "spec", "by": "fast", "card": "list", "turn": 1, "at": 12.0},  # turn 1's late card, after turn 2's rows
        {"draw": "spec", "by": "app", "card": "list", "turn": 1, "at": 0.5},  # an out-of-order early one: min, not first seen
        {"draw": "hold", "by": "app", "turn": 3, "n": 1, "at": 0.0},  # the held card (phase 2): no answer either: only wait cards, never timed
        {"draw": "wait", "by": "app", "turn": 3, "n": 2, "at": 1.0},
    ]
    app.write_text("".join(json.dumps({"ts": 100 + i, "comp": "app", "run": "abcd1234", "kind": "stage", **r}) + "\n"
                           for i, r in enumerate(rows)))
    s = diag.summary(0)["stage"]
    assert s == {
        "draws": 11, "by": {"app": 6, "dwim": 1, "chief": 1, "fast": 3}, "draw": {"wait": 3, "spec": 6, "text": 1, "hold": 1},
        "turns": 3, "fast_turns": 2,
        "first_draw": {"n": 2, "p50": 4.0, "p95": 4.0}, "last_draw": {"n": 2, "p50": 12.0, "p95": 12.0},
    }, s
    assert "stage" not in diag.summary(0)["spans"]  # `at` isn't a span's `secs`
    # the new string fields pass the privacy filter as tokens; free text under them doesn't
    assert diag.clean({"draw": "text", "by": "chief", "card": "table"}) == {"draw": "text", "by": "chief", "card": "table"}
    assert diag.clean({"card": "Fix login for ACME users"}) == {"dropped": 1}
    assert diag.stage([]) == {"draws": 0, "by": {}, "draw": {}, "turns": 0, "fast_turns": 0,
                              "first_draw": {"n": 0}, "last_draw": {"n": 0}}


def test_app_health_summary(diag_env, monkeypatch):
    # the app's sample carries its WebKit helpers, and a hang its awake time, visibility, handler and breadcrumbs: every field survives
    # the schema (no `dropped`), and the summary rolls them up without changing how spans group the RPCs
    app = diag_env / "app.jsonl"
    monkeypatch.setattr(diag, "app_path", lambda: app)
    hang = {"secs": 3.1, "wall_secs": 1800.4, "slept": True, "active": False, "visible": True, "screen_on": False,
            "op": "dashFrame", "op_secs": 2.1, "last": "rpc:dash.tree.info", "last2": "action:palette", "last3": "floor:basement",
            "last_ago": 0.4}
    sample = {"rss_mb": 160, "footprint_mb": 300, "cpu_pct": 7.5, "wc_n": 3, "wc_mb": 3100, "wc_max_mb": 2800, "page": "terminal",
              "wc_cpu_pct": 36.2, "gpu_mb": 120, "gpu_cpu_pct": 17.0}
    assert diag.clean(hang) == hang and diag.clean(sample) == sample
    assert diag.clean({"op": "term:Fix login for ACME", "last2": "Fix login for ACME users", "last3": "/" + "Users/x"}) == {"dropped": 3}
    rows = [{"kind": "hang", **hang},
            {"kind": "hang", "secs": 2.5, "wall_secs": 2.5, "slept": False, "active": True, "visible": True, "screen_on": True,
             "op": "dashFrame", "op_secs": 2.0, "last": "rpc:dash.tree.info"},
            {"kind": "hang", "secs": 2.2, "wall_secs": 2.2, "slept": False, "active": True, "visible": True, "screen_on": True,
             "last": "rpc:dash.trees"},  # stuck outside every wrapped handler
            {"kind": "hang", "secs": 40.0},  # an older build's: secs only
            {"kind": "sample", **sample},
            {"kind": "sample", "rss_mb": 170, "cpu_pct": 9.0},  # without the helper fields (the SPI didn't answer)
            {"kind": "ssh_exit", "verb": "dash.tree.rm", "rc": 0, "secs": 1.5},
            {"kind": "ssh_exit", "verb": "dash.trees", "rc": 0, "secs": 0.5}]
    app.write_text("".join(json.dumps({"ts": 100 + i, "comp": "app", "run": "abcd1234", **r}) + "\n" for i, r in enumerate(rows)))
    s = diag.summary(0)
    assert s["app"]["hang"] == {"n": 4, "slept": 1, "screen_off": 1, "inactive": 1, "op": {"dashFrame": 2}, "no_op": 1,
                                "last": {"rpc:dash.tree.info": 2, "rpc:dash.trees": 1}, "p50": 3.1, "p95": 40.0,
                                "op_secs": {"p50": 2.1, "p95": 2.1}}, s["app"]["hang"]
    smp = s["app"]["sample"]
    assert smp["n"] == 2 and smp["page"] == {"terminal": 1}, smp
    assert smp["rss_mb"] == {"n": 2, "p50": 170, "p95": 170} and smp["wc_mb"] == {"n": 1, "p50": 3100, "p95": 3100}, smp
    assert smp["gpu_cpu_pct"] == {"n": 1, "p50": 17.0, "p95": 17.0} and "dropped" not in smp, smp
    # the app's ssh_exit spans split by verb, dash.tree by its op, so the tail can be told apart
    assert s["spans"]["ssh_exit.dash.tree.rm"]["n"] == 1 and s["spans"]["ssh_exit.dash.trees"]["n"] == 1, s["spans"]
    assert "ssh_exit" not in s["spans"] and s["spans"]["hang"]["n"] == 4, s["spans"]
    assert diag.app_health([]) == {"sample": {"n": 0, "page": {}},
                                   "hang": {"n": 0, "slept": 0, "screen_off": 0, "inactive": 0, "op": {}, "no_op": 0, "last": {}}}


def test_doctor_and_summary_readonly_and_worktrunk_bin(diag_env, monkeypatch):
    cfg = diag_env / "config.json"
    assert not cfg.exists()
    custom_wt = diag_env / "bin" / "custom-wt"
    custom_wt.parent.mkdir(parents=True, exist_ok=True)
    custom_wt.write_text("#!/bin/sh\nexit 0\n")
    custom_wt.chmod(0o755)
    monkeypatch.setenv("WORKTRUNK_BIN", str(custom_wt))
    monkeypatch.delenv("GREENLIGHT_ADE", raising=False)

    doc = {c["check"]: c for c in diag.doctor(quick=True)["checks"]}
    assert doc["ade"]["state"] == "native" and doc["worktrunk"]["ok"] is True
    assert not cfg.exists()  # read-only doctor must not create config.json

    summ = diag.summary(0)
    assert summ["env"]["ade"] == "native"
    assert summ["env"]["clis"]["wt"] is True
    assert str(custom_wt) not in json.dumps(summ)  # privacy: only bool is stored under "wt"
    assert not cfg.exists()  # read-only summary must not create config.json

    # Legacy config.json must not be rewritten by read-only diagnostics
    cfg.write_text(json.dumps({"ade": "orca"}))
    diag.doctor(quick=True)
    diag.summary(0)
    assert json.loads(cfg.read_text())["ade"] == "orca"


def test_cli_checks_reject_dirs_and_honour_harnesses_and_bins_gh(diag_env, tmp_path, monkeypatch):
    home = tmp_path / "u"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(diag.bins, "DIRS", ("~/.local/bin",))
    monkeypatch.delenv("WORKTRUNK_BIN", raising=False)

    # a directory path in WORKTRUNK_BIN or bins.wt must not pass _cli()
    not_a_bin = tmp_path / "folder"
    not_a_bin.mkdir()
    monkeypatch.setenv("WORKTRUNK_BIN", str(not_a_bin))
    assert diag._cli("wt") is False
    monkeypatch.delenv("WORKTRUNK_BIN", raising=False)

    # harnesses.<agent>.bin and ~/.<agent>/bin/<agent> are recognized by _cli()
    h_claude = home / "bin-custom" / "claude"
    h_claude.parent.mkdir(parents=True)
    h_claude.write_text("#!/bin/sh\nexit 0\n")
    h_claude.chmod(0o755)
    alt_oc = home / ".opencode" / "bin" / "opencode"
    alt_oc.parent.mkdir(parents=True)
    alt_oc.write_text("#!/bin/sh\nexit 0\n")
    alt_oc.chmod(0o755)
    gh_stub = home / "opt" / "gh"
    gh_stub.parent.mkdir(parents=True)
    gh_stub.write_text("#!/bin/sh\necho https://github.com/x/y/issues/42\n")
    gh_stub.chmod(0o755)
    (diag_env / "config.json").write_text(json.dumps({
        "harnesses": {"claude": {"bin": str(h_claude)}},
        "bins": {"gh": str(gh_stub)},
    }))
    assert diag._cli("claude") is True
    assert diag._cli("opencode") is True
    assert diag._cli("gh") is True

    r = diag.report("Crash on scan", "It crashed.", execute=True)
    assert r["filed"] is True and r["url"] == "https://github.com/x/y/issues/42", r

    # diag.install augments PATH with existing bins.DIRS
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    diag.install("test_cli")
    assert str(local_bin) in os.environ["PATH"].split(os.pathsep)


def test_issue_body_truncates_large_bundles():
    big_events = [{"ts": i, "kind": "ping", "note": "x" * 600} for i in range(180)]
    bundle = {
        "manifest": {"version": "abc1234", "events": 180, "left_out": 0},
        "summary": {"ok": True},
        "doctor": {"ok": True},
        "errors": [],
        "events": big_events,
    }
    body = diag.issue_body("Steps to reproduce", bundle)
    assert len(body) <= diag.ISSUE_MAX
    assert body.endswith("</details>\n")


def test_report_empty_title_inline_and_gh_failure(diag_env, monkeypatch):
    monkeypatch.setattr(diag, "doctor", lambda: {"ok": True, "checks": []})
    r_empty = diag.report("  ", "desc")
    assert r_empty["ok"] is False and r_empty["blocked"] == "title"

    r_prev = diag.report("Crash on startup", "Happens on launch", execute=False, inline=True)
    assert r_prev["ok"] is True and r_prev["preview"] is True and "data" in r_prev

    fake_gh = diag_env / "gh"
    fake_gh.write_text("#!/bin/sh\n")
    fake_gh.chmod(0o755)
    with (
        mock.patch.object(diag.bins, "find", return_value=str(fake_gh)),
        mock.patch.object(diag.subprocess, "run", return_value=subprocess.CompletedProcess(["gh"], 1, stdout="", stderr="auth required")),
    ):
        r_fail = diag.report("Crash on startup", "Happens on launch", execute=True)
    assert r_fail["ok"] is False and r_fail["filed"] is False and "auth required" in r_fail["reason"]
    for lost in ("HTTP 502: Bad gateway", "context deadline exceeded", "write: broken pipe"):  # it may have been created first
        with mock.patch.object(diag.subprocess, "run", return_value=subprocess.CompletedProcess(["gh"], 1, stdout="", stderr=lost)):
            assert diag.file_issue("gh", "T", "B")["unsure"] is True
    assert r_fail["gh"] is True  # the app puts gh's own words behind Details


def test_diag_cli_subcommands_step_privacy_and_malformed_configs(diag_env, monkeypatch, capsys):
    with mock.patch.object(diag, "doctor", lambda quick=False: {"ok": True, "checks": []}):
        diag.event("ping", step="ci_green")
        diag.event("orch", step="custom", step_h=diag.h("deploy_prod_acme"))
        diag.event("orch", step="deploy_prod_acme", step_h="not-a-hash")

        evs = _events()
        assert evs[-3]["step"] == "ci_green" and "dropped" not in evs[-3]
        assert evs[-2]["step"] == "custom" and len(evs[-2]["step_h"]) == 10 and "dropped" not in evs[-2]
        assert "step" not in evs[-1] and "step_h" not in evs[-1] and evs[-1]["dropped"] == 2

        # Every orchestrate.KNOWN_STEPS token must be allowed verbatim by diag.STEPS (zero dropped)
        import orchestrate
        assert orchestrate.KNOWN_STEPS <= diag.STEPS, orchestrate.KNOWN_STEPS - diag.STEPS
        for tok in ("plan", "parked", "automation", "goal"):
            cleaned = diag.clean({"step": tok})
            assert cleaned == {"step": tok}, cleaned

        # tail -n 0 prints nothing (BUG-INFRA-14)
        diag.main(["tail", "-n", "0"])
        assert capsys.readouterr().out == ""

        diag.main(["tail", "-n", "10", "--kind", "ping"])
        assert '"ping"' in capsys.readouterr().out

        diag.main(["errors", "--since", "24h"])
        assert isinstance(json.loads(capsys.readouterr().out), list)

        diag.main(["summary", "--since", "24h"])
        assert "version" in json.loads(capsys.readouterr().out)

        diag.main(["bundle", "--out", "-"])
        assert "manifest" in json.loads(capsys.readouterr().out)

        out_file = diag_env / "b.json"
        diag.main(["bundle", "--out", str(out_file)])
        assert out_file.is_file()
        capsys.readouterr()

        with pytest.raises(SystemExit) as ex:
            diag.main(["doctor"])
        assert ex.value.code == 0
        capsys.readouterr()

        payload = json.dumps({"title": "UI bug", "body": "Something broke", "app_events": []})
        monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
        with pytest.raises(SystemExit) as ex:
            diag.main(["report", "--json"])
        assert ex.value.code == 0
        assert json.loads(capsys.readouterr().out)["preview"] is True

    # Non-dict JSON in config.json / automations.json must not crash config_shape() or doctor() (BUG-INFRA-14)
    assert diag.home() == diag_env
    (diag_env / "config.json").write_text("[]")
    (diag_env / "automations.json").write_text("[]")
    assert diag.config_shape() == {}
    doc = diag.doctor(quick=True)
    assert isinstance(doc["checks"], list)


def test_doctor_driver_flags_no_driver_overdue_microticks_and_stray_uitest_apps(diag_env, monkeypatch):
    ps = ("  101 1-02:00:00 /var/folders/x/T/greenlight-uitest-bin-501/Greenlight-c014bf9a --uitest\n"
          "  102      05:00 /var/folders/x/T/greenlight-uitest-bin-501/Greenlight-aa --uitest\n"
          "  103   02:00:00 /bin/zsh\n"
          "  104   03:00:00 pgrep -fl microtick.py watch\n"  # a search for the watcher isn't one
          "  105   04:00:00 /Applications/Greenlight.app/Contents/MacOS/Greenlight --uitest\n")  # macos_app.py's
    monkeypatch.setattr(diag.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, ps, ""))
    monkeypatch.setattr(diag.sys, "platform", "linux")  # no tmux_server check here: tests/test_tmux_server.py has it
    (diag_env / "microticks").mkdir()
    (diag_env / "microticks" / "a.json").write_text(json.dumps({"path": "/w", "pending": True, "due": 1000.0}))
    (diag_env / "microticks" / "b.json").write_text(json.dumps({"path": "/v", "pending": True, "due": 1290.0}))
    out = []
    diag._doctor_driver(lambda check, ok, **kw: out.append({"check": check, "ok": ok, **kw}), {}, now=1400.0)
    d = {c["check"]: c for c in out}
    assert d["tick_driver"] == {"check": "tick_driver", "ok": False, "state": "none"}
    assert d["microticks_overdue"]["n"] == 1  # 400 s late; the other is 110 s late
    assert d["stray_uitest_apps"]["n"] == 2  # only those over an hour old
    out.clear()
    diag._doctor_driver(lambda check, ok, **kw: out.append({"check": check, "ok": ok, **kw}), {"t": {"enabled": True}}, now=1400.0)
    assert {c["check"]: c for c in out}["tick_driver"]["state"] == "timer"
    monkeypatch.setattr(diag.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a, 0, "  9 01:00 /opt/homebrew/Cellar/python@3.13/3.13.1/Frameworks/Python.framework/Versions/3.13/Resources/"
              "Python.app/Contents/MacOS/Python /h/scripts/microtick.py watch\n", ""))
    out.clear()
    diag._doctor_driver(lambda check, ok, **kw: out.append({"check": check, "ok": ok, **kw}), {}, now=1400.0)
    assert {c["check"]: c for c in out}["tick_driver"]["state"] == "watch"
    assert diag._etime_secs("1-02:03:04") == 93784 and diag._etime_secs("05:00") == 300
    monkeypatch.setattr(diag.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", ""))
    out.clear()
    diag._doctor_driver(lambda check, ok, **kw: out.append({"check": check, "ok": ok, **kw}), {}, now=1400.0)
    assert not {"tick_driver", "stray_uitest_apps"} & {c["check"] for c in out}  # no process list: no verdict


def test_tick_driver_is_not_ok_while_the_timer_is_stale(diag_env, monkeypatch):
    """An automation switched on is no driver when nothing has ticked: doctor said ok for 9 h beside a stale auto_timer."""
    monkeypatch.setattr(diag.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "  1 01:00 /bin/zsh\n", ""))
    (diag_env / "automations.json").write_text(json.dumps({"t": {"schedule": "* * * * *", "enabled": True}}))
    (diag_env / "auto").mkdir(exist_ok=True)
    beat = diag_env / "auto/last_tick"
    for age, ok in ((7200, False), (30, True)):
        beat.touch()
        os.utime(beat, (time.time() - age,) * 2)
        d = {c["check"]: c for c in diag.doctor(quick=True)["checks"]}
        assert d["auto_timer"]["ok"] is ok and d["tick_driver"]["ok"] is ok, d


def test_doctor_flags_a_tmux_server_near_its_open_file_limit(diag_env, monkeypatch):
    """Out of descriptors, the tmux server drops every new client: scans and the dashboard fail with \x27server exited
    unexpectedly\x27 while the server looks alive (2026-12-07). Doctor names it before that."""
    import tmux_server  # noqa: PLC0415

    monkeypatch.setattr(diag.sys, "platform", "darwin")
    monkeypatch.setattr(tmux_server, "status", lambda: {"running": True, "pid": 9, "launchd": True})
    for n, ok in ((250, False), (120, True)):
        monkeypatch.setattr(tmux_server, "fds", lambda pid, n=n: {"n": n, "limit": 256})
        got = []
        diag._doctor_driver(lambda name, good, **kw: got.append({"check": name, "ok": good, **kw}), {})
        assert {"check": "tmux_fds", "ok": ok, "n": n, "limit": 256} in got, got


def test_doctor_flags_a_second_tmux_server_or_one_that_holds_the_socket_without_answering(diag_env, monkeypatch):
    """2026-12-07: a second server took the socket path and the first ran on with its agents, unreachable."""
    import tmux_server  # noqa: PLC0415

    monkeypatch.setattr(diag.sys, "platform", "darwin")
    monkeypatch.setattr(tmux_server, "fds", lambda pid: None)
    for st, ok in (({"running": True, "pid": 9, "launchd": True, "servers": 1}, True),
                   ({"running": True, "pid": 9, "launchd": True, "servers": 2}, False),
                   ({"running": False, "servers": 1}, False), ({"running": False, "servers": 0}, True)):
        monkeypatch.setattr(tmux_server, "status", lambda st=st: st)
        got = []
        diag._doctor_driver(lambda name, good, **kw: got.append({"check": name, "ok": good, **kw}), {})
        assert {"check": "tmux_servers", "ok": ok, "n": st["servers"]} in got, (st, got)


def test_stat_key_sees_a_same_size_rewrite_within_one_mtime_tick(tmp_path):
    f = tmp_path / "config.json"
    f.write_text('{"cpu_warn_pct": 77.0}')
    st = f.stat()
    k1 = diag.stat_key(f, st)
    f.write_text('{"cpu_warn_pct": 66.0}')  # same size; a coarse clock (Linux) gives it the same mtime
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert f.stat().st_size == st.st_size and f.stat().st_mtime_ns == st.st_mtime_ns
    assert diag.stat_key(f, f.stat()) != k1
    old = st.st_mtime_ns - 10_000_000_000  # settled (> 2 s old): the stat alone is the key, no read
    os.utime(f, ns=(old, old))
    assert diag.stat_key(f, f.stat())[3] == 0


def test_summary_keeps_unversioned_app_builds_out_of_the_span_timings(diag_env, monkeypatch):
    # an app with no CFBundleVersion (a dev or scratch launch: v "unknown") once made ~88% of a week's chat.send ssh_exits at
    # ~4 s each, and pooled with real sends it hid the real p50: summary keeps them apart, and splits ssh_exit by verb
    app = diag_env / "app.jsonl"
    monkeypatch.setattr(diag, "app_path", lambda: app)
    send = {"kind": "ssh_exit", "comp": "app", "verb": "chat.send", "rc": 0}
    rows = [send | {"ts": 100 + i, "v": "unknown", "secs": 4.0} for i in range(8)]
    rows += [send | {"ts": 200 + i, "v": "412", "secs": s} for i, s in enumerate((20.0, 30.0, 120.0))]
    rows += [{"ts": 300, "kind": "ssh_exit", "comp": "app", "v": "412", "verb": "dash.stream", "rc": 0, "secs": 1.0}]
    app.write_text("".join(json.dumps(r) + "\n" for r in rows))
    diag.event("chat_turn", ok=True, harness="claude", secs=25.0)  # the backend's v is its git SHA or "unknown": never left out
    with mock.patch.object(diag, "_ver", "unknown"):
        diag.event("chat_turn", ok=True, harness="claude", secs=35.0)
    s = diag.summary(0)
    assert s["spans"]["ssh_exit.chat.send"] == {"n": 3, "p50": 30.0, "p95": 120.0, "fail": 0.0}, s["spans"]
    assert s["spans"]["ssh_exit.dash.stream"]["n"] == 1 and "ssh_exit" not in s["spans"]
    assert s["spans_unversioned_app"] == {"ssh_exit.chat.send": {"n": 8, "p50": 4.0, "p95": 4.0, "fail": 0.0}}
    assert s["spans"]["chat_turn"]["n"] == 2
    assert diag.unversioned_app({"comp": "app", "v": "unknown"}) and not diag.unversioned_app({"comp": "chat", "v": "unknown"})


def test_attention_summary_and_privacy(diag_env, monkeypatch):
    # notify & ping_open token fields survive diag.clean() with zero dropped; free text is dropped
    for why in ("shown", "quiet", "policy_desk", "policy_board", "replaced", "away", "budget", "silent"):
        rec = {"kind": "notify", "ping_kind": "agent-stuck", "shown": why == "shown", "why": why, "reply": True}
        assert diag.clean(rec) == rec, why
    for via in ("banner", "glance", "queue", "inbox", "board"):
        rec = {"kind": "ping_open", "ping_kind": "agent-finished", "via": via, "age_s": 14.5}
        assert diag.clean(rec) == rec, via
    round_rec = {"kind": "round", "n": 6, "settled": 3, "answered": 5, "secs": 42.5}
    assert diag.clean(round_rec) == round_rec
    checkin_rec = {"kind": "checkin", "via": "glance", "state": "clear", "secs": 12.4, "acted": False}
    assert diag.clean(checkin_rec) == checkin_rec
    assert diag.clean({"kind": "notify", "ping_kind": "Fix login for ACME", "why": "not a token", "via": FAKE_SYM_PATH}) == {"kind": "notify", "dropped": 3}

    app = diag_env / "app.jsonl"
    monkeypatch.setattr(diag, "app_path", lambda: app)
    day1 = 1796000000  # 2026-11-30 UTC
    day2 = day1 + 86400
    day3 = day1 + 2 * 86400
    rows = [
        # Day 1: 2 shown, 2 quiet, 1 policy_desk
        {"ts": day1 + 10, "kind": "notify", "ping_kind": "agent-stuck", "shown": True, "why": "shown", "reply": True},
        {"ts": day1 + 20, "kind": "notify", "ping_kind": "watch", "shown": True, "why": "shown", "reply": True},
        {"ts": day1 + 30, "kind": "notify", "ping_kind": "review-verdict", "shown": False, "why": "quiet", "reply": True},
        {"ts": day1 + 40, "kind": "notify", "ping_kind": "agent-stuck", "shown": False, "why": "quiet", "reply": True},
        {"ts": day1 + 50, "kind": "notify", "ping_kind": "review-verdict", "shown": False, "why": "policy_desk", "reply": True},
        # Day 2: 0 shown (all suppressed — still counts as a 0-banner day)
        {"ts": day2 + 10, "kind": "notify", "ping_kind": "agent-stuck", "shown": False, "why": "quiet", "reply": True},
        {"ts": day2 + 20, "kind": "notify", "ping_kind": "agent-stuck", "shown": False, "why": "quiet", "reply": True},
        {"ts": day2 + 30, "kind": "notify", "ping_kind": "agent-stuck", "shown": False, "why": "quiet", "reply": True},
        {"ts": day2 + 40, "kind": "notify", "ping_kind": "merge-held", "shown": False, "why": "policy_board", "reply": False},
        {"ts": day2 + 50, "kind": "notify", "ping_kind": "agent-stuck", "shown": False, "why": "budget", "reply": True},
        # Day 3: 5 shown, 1 replaced, 1 away
        {"ts": day3 + 10, "kind": "notify", "ping_kind": "agent-finished", "shown": True, "why": "shown", "reply": False},
        {"ts": day3 + 20, "kind": "notify", "ping_kind": "agent-finished", "shown": True, "why": "shown", "reply": False},
        {"ts": day3 + 30, "kind": "notify", "ping_kind": "agent-finished", "shown": True, "why": "shown", "reply": False},
        {"ts": day3 + 40, "kind": "notify", "ping_kind": "agent-stuck", "shown": True, "why": "replaced", "reply": True},
        {"ts": day3 + 50, "kind": "notify", "ping_kind": "check-in", "shown": True, "why": "shown", "reply": True},
        {"ts": day3 + 60, "kind": "notify", "ping_kind": "agent-stuck", "shown": False, "why": "replaced", "reply": True},
        {"ts": day3 + 70, "kind": "notify", "ping_kind": "watch", "shown": False, "why": "away", "reply": True},
        # First-open latencies across banner, glance, queue
        {"ts": day1 + 100, "kind": "ping_open", "ping_kind": "agent-stuck", "via": "banner", "age_s": 10.0},
        {"ts": day1 + 200, "kind": "ping_open", "ping_kind": "watch", "via": "glance", "age_s": 30.0},
        {"ts": day3 + 200, "kind": "ping_open", "ping_kind": "agent-finished", "via": "queue", "age_s": 120.0},
        # Desk rounds across 3 days: Day 1 = 2, Day 2 = 4, Day 3 = 3 (median 3, p90 4)
        {"ts": day1 + 300, "kind": "round", "n": 4, "settled": 2, "answered": 4, "secs": 20.0},
        {"ts": day1 + 600, "kind": "round", "n": 3, "settled": 1, "answered": 2, "secs": 35.0},
        {"ts": day2 + 300, "kind": "round", "n": 5, "settled": 0, "answered": 5, "secs": 40.0},
        {"ts": day2 + 400, "kind": "round", "n": 2, "settled": 3, "answered": 2, "secs": 15.0},
        {"ts": day2 + 500, "kind": "round", "n": 1, "settled": 0, "answered": 1, "secs": 10.0},
        {"ts": day2 + 600, "kind": "round", "n": 6, "settled": 4, "answered": 5, "secs": 90.0},
        {"ts": day3 + 300, "kind": "round", "n": 3, "settled": 2, "answered": 3, "secs": 25.0},
        {"ts": day3 + 400, "kind": "round", "n": 2, "settled": 1, "answered": 2, "secs": 30.0},
        {"ts": day3 + 500, "kind": "round", "n": 1, "settled": 0, "answered": 1, "secs": 12.0},
        # Check-ins across 3 days: Day 1 = 3, Day 2 = 1, Day 3 = 2 (median 2, p90 3)
        {"ts": day1 + 700, "kind": "checkin", "via": "glance", "state": "clear", "secs": 5.0, "acted": False},
        {"ts": day1 + 750, "kind": "checkin", "via": "app", "state": "clear", "secs": 20.0, "acted": False},
        {"ts": day1 + 800, "kind": "checkin", "via": "app", "state": "banner", "secs": 90.0, "acted": True},
        {"ts": day2 + 700, "kind": "checkin", "via": "glance", "state": "round", "secs": 80.0, "acted": False},
        {"ts": day3 + 700, "kind": "checkin", "via": "glance", "state": "clear", "secs": 10.0, "acted": False},
        {"ts": day3 + 750, "kind": "checkin", "via": "app", "state": "round", "secs": 45.0, "acted": True},
        # Malformed / private values must never crash or leak into summary.attention
        {"ts": 1e20, "kind": "notify", "ping_kind": "Fix login for ACME users", "shown": False, "why": "Fix login for ACME users"},
        {"ts": day3 + 250, "kind": "ping_open", "ping_kind": "agent-stuck", "via": "Fix login for ACME", "age_s": -5.0},
        {"ts": 1e20, "kind": "round", "n": -1, "settled": True, "answered": "ACME", "secs": -9.0},
        {"ts": 10 ** 400, "kind": "checkin", "via": "ACME secret", "state": "ACME state", "secs": 10 ** 400, "acted": "no"},
        # json.loads keeps a 401-digit int ts/secs; _is_real must reject ints that overflow float without raising
        {"ts": 10 ** 400, "kind": "round", "secs": 10 ** 400},
    ]
    app.write_text("".join(json.dumps({"comp": "app", "v": "412", "run": "abcd1234", **r}) + "\n" for r in rows))
    s = diag.summary(0)
    att = s["attention"]
    assert att["shown"] == 7, att
    assert att["shown_per_day"] == {"days": 3, "median": 2, "p90": 5}, att
    assert att["suppressed"] == {"quiet": 5, "away": 1, "budget": 1, "other": 1, "policy_board": 1, "policy_desk": 1, "replaced": 1}, att
    assert att["by_kind"] == {"agent-finished": 3, "agent-stuck": 2, "check-in": 1, "watch": 1}, att
    assert att["open"] == {"n": 4, "via": {"banner": 1, "glance": 1, "other": 1, "queue": 1}, "median_age_s": 30.0, "p90_age_s": 120.0}, att
    assert att["rounds"] == {
        "n": 11,
        "per_day": {"days": 3, "median": 3, "p90": 4},
        "decisions": 27,
        "settled": 13,
        "answered": 25,
        "median_secs": 25.0,
        "p90_secs": 90.0,
    }, att
    assert att["check_ins"] == {
        "n": 7,
        "per_day": {"days": 3, "median": 2, "p90": 3},
        "no_action": 4,
        "short_no_action": 3,
        "via": {"app": 3, "glance": 3, "other": 1},
        "by_state": {"clear": 3, "round": 2, "banner": 1, "other": 1},
        "median_secs": 45.0,
        "p90_secs": 90.0,
    }, att
    assert "ACME" not in json.dumps(att)

    # Empty trail
    assert diag.attention([]) == {
        "shown": 0, "shown_per_day": {"days": 0}, "suppressed": {}, "by_kind": {}, "open": {"n": 0, "via": {}},
        "rounds": {"n": 0, "per_day": {"days": 0}, "decisions": 0, "settled": 0, "answered": 0},
        "check_ins": {"n": 0, "per_day": {"days": 0}, "no_action": 0, "short_no_action": 0, "via": {}, "by_state": {}},
    }

    # Export bundle includes summary.attention and preserves clean notify / ping_open / round / checkin events
    monkeypatch.setattr(diag, "doctor", lambda: {"ok": True, "checks": []})
    b = diag.bundle(0)
    assert b["summary"]["attention"]["shown"] == 7 and "ACME" not in json.dumps(b)
    assert any(e.get("kind") == "notify" and e.get("why") == "quiet" for e in b["events"])
    assert any(e.get("kind") == "ping_open" and e.get("via") == "banner" for e in b["events"])
    assert any(e.get("kind") == "round" and e.get("n") == 4 and e.get("settled") == 2 for e in b["events"])
    assert any(e.get("kind") == "checkin" and e.get("via") == "glance" and e.get("acted") is False for e in b["events"])


def test_outbox_carries_privacy_safe_kind(diag_env, monkeypatch):
    monkeypatch.setattr(greenlight, "STATE", diag_env)
    import decisions

    monkeypatch.setattr(decisions, "STATE", diag_env)
    decisions.clear_cache()
    (diag_env / "last.json").write_text(json.dumps({
        "rows": [{"id": "ws-secret", "name": "ws-secret", "project": "acme/x", "next": {"step": "deploy_secret_corp"}}],
    }))
    greenlight.ping("Agent stuck\nOptions: retry | stop", key="ws-1", kind="agent-stuck", ask=True)
    greenlight.ping("Held merges waiting\nOptions: merge | keep", key="@held-merges", ask=True)
    greenlight.ping("Custom step question\nOptions: go | wait", key="ws-secret", ask=True)
    greenlight.ping("Explicit custom kind\nOptions: go | wait", key="ws-secret2", kind="deploy_secret_corp", ask=True)
    evs = greenlight.outbox_events()
    assert [e.get("ping_kind") for e in evs[-4:]] == ["agent-stuck", "held-merges", "custom", "custom"], evs[-4:]
    # the app logs ping_kind; the outbox's raw `kind` is #636's delivery-policy key (a private journal, never in the trail)
    safe = json.dumps([e["ping_kind"] for e in evs[-2:]])
    assert "deploy_secret_corp" not in safe and "deploy-secret-corp" not in safe
    # nor does greenlight.py's own `ping` trail event carry the custom step (inferred or passed in)
    greenlight.ping("Explicit custom kind\nOptions: go | wait", key="ws-secret2", kind="deploy_secret_corp")
    trail = [e for e in diag.read(0) if e.get("kind") == "ping"]
    assert [e.get("ping_kind") for e in trail[-5:]] == ["agent-stuck", "held-merges", "custom", "custom", "custom"], trail[-5:]
    # the repeat of ws-secret2's situation logs one event: its "deduped" exit (#638), never a delivered one too
    assert [e.get("outcome") for e in trail[-5:]] == [None, None, None, None, "deduped"], trail[-5:]
    assert "deploy_secret_corp" not in json.dumps(trail) and "deploy-secret-corp" not in json.dumps(trail)
    # an @-key repeat of the same situation takes the early "deduped" exit (#638), whose trail event is sanitized too
    greenlight.ping("Custom repeat\nOptions: go | wait", key="@deploy_secret_corp", kind="deploy_secret_corp")
    again = greenlight.ping("Custom repeat again\nOptions: go | wait", key="@deploy_secret_corp", kind="deploy_secret_corp")
    assert again and again.get("deduped") and not again.get("asked"), again
    deduped = [e for e in diag.read(0) if e.get("kind") == "ping" and e.get("outcome") == "deduped"]
    assert [e.get("ping_kind") for e in deduped] == ["custom", "custom"], deduped
    assert "deploy_secret_corp" not in json.dumps(deduped) and "deploy-secret-corp" not in json.dumps(deduped)
    # the early "skipped" exit is now an @-key repeat answered for you within 24 h (the flap skip became the dedupe above);
    # its trail event is sanitized too
    greenlight.outbox({"text": "Custom repeat again\nOptions: go | wait", "key": "@deploy_secret_corp", "auto": {"id": "a1", "choice": "go"}})
    assert greenlight.ping("Custom repeat again\nOptions: go | wait", key="@deploy_secret_corp", kind="deploy_secret_corp") is None
    skipped = [e for e in diag.read(0) if e.get("kind") == "ping" and e.get("outcome") == "skipped"]
    assert [e.get("ping_kind") for e in skipped] == ["custom"], skipped
    # built-in kinds callers pass (ade_basement's trust-prompt, SKILL.md's review-request) keep their own token
    greenlight.ping("Trust this folder?\nOptions: yes | no", key="ws-t", kind="trust-prompt", ask=True)
    greenlight.ping("Review requested\nOptions: look | later", key="ws-r", kind="review-request", ask=True)
    assert [e.get("ping_kind") for e in greenlight.outbox_events()[-2:]] == ["trust-prompt", "review-request"]


def test_read_fast_filter_mtime_skip_scientific_ts_and_include_flow(diag_env):
    now = diag.time.time()
    after = now - 60
    base = diag.path()
    base.parent.mkdir(parents=True, exist_ok=True)

    # Rotated archive with an old mtime is skipped when fast_filter + mtime_filter are active
    rot = Path(f"{base}.1")
    rot.write_text(json.dumps({"ts": now + 10, "kind": "probe", "name": "rotated_old_mtime"}) + "\n")
    old_mtime = after - 300
    os.utime(rot, (old_mtime, old_mtime))

    # Current log: old event (fast-filtered), recent event, scientific-notation ts, and old flow event
    sci_ts = float(f"{now:.1e}")
    if sci_ts < after:
        sci_ts = now + 1e6
    sci_line = f'{{"ts": {sci_ts:.6e}, "kind": "probe", "name": "sci_ts"}}'
    base.write_text(
        "\n".join(
            [
                json.dumps({"ts": after - 500, "kind": "probe", "name": "too_old"}),
                json.dumps({"ts": after - 500, "kind": "flow", "name": "old_flow"}),
                json.dumps({"ts": now, "kind": "probe", "name": "fresh"}),
                sci_line,
            ]
        )
        + "\n"
    )

    got = diag.read(after=after)
    names = [e.get("name") for e in got]
    assert "fresh" in names and "sci_ts" in names, names
    assert "too_old" not in names and "rotated_old_mtime" not in names and "old_flow" not in names, names

    got_flow = diag.read(after=after, include_flow=True)
    flow_names = [e.get("name") for e in got_flow]
    assert "old_flow" in flow_names and "rotated_old_mtime" in flow_names and "fresh" in flow_names, flow_names


def test_where_includes_split_subpackage_frames_and_survives_clean(tmp_path):
    """diag.where() must preserve frames inside scripts/<subpkg>/ modules and keep every entry clean()-valid."""
    from dash_rpc import trees as dash_trees
    from gl_core import verify_store

    with pytest.raises(LookupError) as exc1:
        dash_trees.tree(str(tmp_path / "does-not-exist"))
    w1 = diag.where(exc1.value.__traceback__)
    assert any(frame.startswith("dash_rpc.trees.py:") for frame in w1), w1
    cleaned1 = diag.clean({"where": w1})
    assert cleaned1.get("where") == w1 and "dropped" not in cleaned1, cleaned1

    bad_grade = tmp_path / "bad.json"
    bad_grade.write_text("{not json")
    with pytest.raises(ValueError) as exc2:
        verify_store.load_grade_file(bad_grade)
    w2 = diag.where(exc2.value.__traceback__)
    assert any(frame.startswith("gl_core.verify_store.py:") for frame in w2), w2
    cleaned2 = diag.clean({"where": w2})
    assert cleaned2.get("where") == w2 and "dropped" not in cleaned2, cleaned2

    # LONG-token frame is omitted individually while a >64-char snake_case frame is truncated and kept
    def aaaaaaaaaaaaaaaaaaaaaaaaa():
        raise RuntimeError("long-token-name")

    def very_long_snake_case_helper_name_exceeding_sixty_four_characters_total():
        aaaaaaaaaaaaaaaaaaaaaaaaa()

    with pytest.raises(RuntimeError) as exc3:
        very_long_snake_case_helper_name_exceeding_sixty_four_characters_total()
    w3 = diag.where(exc3.value.__traceback__)
    assert not any("aaaaaaaaaaaaaaaaaaaaaaaaa" in frame for frame in w3), w3
    assert any(len(frame) == 64 and ":very_long_snake_case_" in frame for frame in w3), w3
    cleaned3 = diag.clean({"where": w3})
    assert cleaned3.get("where") == w3 and "dropped" not in cleaned3, cleaned3

    # Dotted subpackage where labels resolve back to real scripts/<pkg>/<mod>.py paths in bughunt
    import bughunt

    wrapped = bughunt._wrap_external_finding({"where": "dash_rpc.trees.py:660:tree", "title": "t"}, "diag")
    assert wrapped["files"] == ["scripts/dash_rpc/trees.py"], wrapped


class FakeGh:
    """gh for a report: what `auth status`, the --attach help and `repo view` say, and what `issue create` does."""

    def __init__(self, auth=0, help_="--attach", perm="ADMIN", rc=0, out="https://github.com/x/y/issues/9\n", err=""):
        self.auth, self.help, self.perm, self.rc, self.out, self.err, self.made = auth, help_, perm, rc, out, err, []

    def __call__(self, argv, **kw):
        sub, a = subprocess.CompletedProcess, argv[1:]
        if a[0] == "auth":
            return sub(argv, self.auth, "", "")
        if a[0] == "repo":
            return sub(argv, 0, self.perm + "\n", "")
        if "--help" in a:
            return sub(argv, 0, self.help, "")
        cwd = Path(kw["cwd"]) if kw.get("cwd") else None
        self.made.append((a, kw["input"], sorted(f.name for f in cwd.iterdir()) if cwd else []))
        if self.rc == "timeout":
            raise subprocess.TimeoutExpired(argv, 1)
        return sub(argv, self.rc, self.out, self.err)


def _report(monkeypatch, gh, execute=False, **j):
    monkeypatch.setattr(diag, "doctor", lambda quick=False: {"ok": True, "checks": []})
    monkeypatch.setattr(diag, "find_gh", lambda: "/bin/gh")
    diag.version()  # asks git once per process: before gh stands in for every command
    monkeypatch.setattr(diag.subprocess, "run", gh)
    return diag.report_json(json.dumps({"title": "Blank sidebar", "body": "It went blank.", **j}), execute)


TOKEN = "0123456789abcdef" * 2


def test_report_says_what_gh_can_do_with_files(diag_env, monkeypatch):
    for kw, want in (({}, "attach"), ({"perm": "WRITE"}, "attach"), ({"perm": "READ"}, "file"), ({"perm": "TRIAGE"}, "file"),
                     ({"perm": ""}, "file"), ({"help_": "--label"}, "file"), ({"auth": 1}, "form")):
        gh = FakeGh(**kw)
        r = _report(monkeypatch, gh)
        assert r["preview"] and r["can"] == want and not gh.made, (kw, r["can"])
        assert r["form"].startswith(f"https://github.com/{diag.REPO}/issues/new?title=Blank")
    assert diag.gh_can(None) == "form"


def test_report_without_diagnostics_has_only_the_words(diag_env, monkeypatch):
    r = _report(monkeypatch, FakeGh(), diagnostics=False)
    assert r["body"].startswith("It went blank.") and "```" not in r["body"] and "data" not in r and "bundle" not in r
    assert "```json" in _report(monkeypatch, FakeGh())["body"]  # on unless it's turned off


def test_report_files_its_attachments_then_deletes_them(diag_env, monkeypatch):
    names = ["screenshot-1.png", "recording-2.mov"]
    d = diag.attach_dir(TOKEN)

    def send():
        for n in names:
            diag.attach(TOKEN, n, 3, io.BytesIO(b"abc"))
    send()
    assert d.stat().st_mode & 0o777 == 0o700 and (d / names[0]).stat().st_mode & 0o777 == 0o600
    gh = FakeGh()
    r = _report(monkeypatch, gh, execute=True, shown="as previewed", token=TOKEN, files=names)
    args, body, there = gh.made[0]
    assert r["filed"] and "missing" not in r and body == "as previewed" and there == sorted(names)
    assert [args[i + 1] for i, a in enumerate(args) if a == "--attach"] == ["screenshot-1.png#Screenshot 1", "recording-2.mov"]
    assert not d.exists()

    # some uploaded, then one failed: gh files the issue and exits 1. Filed, and never tried again
    send()
    r = _report(monkeypatch, FakeGh(rc=1, err="could not upload recording-2.mov: rate limited"), execute=True, shown="x", token=TOKEN, files=names)
    assert r["ok"] and r["filed"] and r["url"].endswith("/9") and r["missing"] == ["recording-2.mov"] and not d.exists()

    # none uploaded: nothing filed
    send()
    r = _report(monkeypatch, FakeGh(rc=1, out="", err="attaching files requires write access"), execute=True, shown="x", token=TOKEN, files=names)
    assert not r["ok"] and not r["filed"] and "write access" in r["reason"] and not d.exists()

    # no answer: it can't say whether it was filed
    send()
    r = _report(monkeypatch, FakeGh(rc="timeout"), execute=True, shown="x", token=TOKEN, files=names)
    assert not r["ok"] and r["unsure"] and not d.exists()

    # a file that never arrived: gh isn't called
    gh = FakeGh()
    r = _report(monkeypatch, gh, execute=True, shown="x", token=TOKEN, files=names)
    assert not r["ok"] and not gh.made


def test_attach_takes_only_neutral_names_whole_files_and_githubs_limits(diag_env):
    mb = 1 << 20
    for token, name, size in ((TOKEN, "../screenshot-1.png", 3), (TOKEN, "acme-plan.png", 3), (TOKEN, "screenshot-1.pdf", 3), (TOKEN, "screenshot-1.png", 0),
                              (TOKEN, "screenshot-1.png", 10 * mb + 1), (TOKEN, "recording-1.mov", 100 * mb + 1), ("../../x", "screenshot-1.png", 3)):
        with pytest.raises(SystemExit):
            diag.attach(token, name, size, io.BytesIO(b"abc"))
    assert not list((diag_env / "diag").glob("attach-*"))
    with pytest.raises(SystemExit, match="whole"):
        diag.attach(TOKEN, "screenshot-1.png", 4, io.BytesIO(b"abc"))
    assert not list(diag.attach_dir(TOKEN).iterdir())
    os.utime(diag.attach_dir(TOKEN), (1, 1))  # left behind by a report that never filed
    diag.attach("f" * 32, "screenshot-1.png", 3, io.BytesIO(b"abc"))
    assert not diag.attach_dir(TOKEN).exists() and diag.attach_dir("f" * 32).exists()


def test_bundle_into_a_folder_and_with_a_broken_leak_file(diag_env, capsys, monkeypatch):
    out = diag_env / "my reports"
    out.mkdir()
    diag.main(["bundle", "--out", str(out)])
    f, = out.glob("bundle-*.json")
    assert capsys.readouterr().out.strip() == str(f) and json.loads(f.read_text())["manifest"]
    with pytest.raises(SystemExit, match="can't write the bundle"):
        diag.main(["bundle", "--out", str(f / "x.json")])
    (diag_env / "leak.re").write_text("[unclosed\n")
    monkeypatch.setattr(diag, "_leak", False)  # a new process reads it again
    with pytest.raises(SystemExit, match="leak.re"):
        diag.main(["bundle"])
    capsys.readouterr()
    with pytest.raises(SystemExit):
        diag.main(["report", "--title", "x"])
    assert "leak.re" in json.loads(capsys.readouterr().out)["reason"]


def test_doctor_names_an_automations_file_nothing_can_read(diag_env):
    for bad in ("{", "[]"):
        (diag_env / "automations.json").write_text(bad)
        d = diag.with_fixes(diag.doctor(quick=True))
        assert {"check": "automations_json", "ok": False, "state": "invalid"} in d["checks"] and "automations.json" in d["fixes"]["automations_json"]
    (diag_env / "automations.json").unlink()
    assert not [c for c in diag.doctor(quick=True)["checks"] if c["check"] == "automations_json"]
    # oversized pid files and live-tick phase files never crash doctor or count as stale_pids
    dead = subprocess.Popen(["true"])
    dead.wait()
    (diag_env / "auto").mkdir(exist_ok=True)
    (diag_env / "auto" / "huge.pid").write_text(str(10**30))
    (diag_env / f"orchestrator-phase-{os.getpid()}.pid").write_text(json.dumps({"phase": dead.pid}))
    assert diag.dead_pid_files() == []
    assert {"check": "stale_pids", "ok": True, "n": 0} in diag.doctor(quick=True)["checks"]
    # self_update needs the timer even with no enabled automations
    (diag_env / "config.json").write_text(json.dumps({"self_update": {"source": "/src"}}))
    assert {"check": "auto_timer", "ok": False, "state": "missing"} in diag.doctor(quick=True)["checks"]


def test_doctor_survives_an_automations_file_it_may_not_open(diag_env, monkeypatch):
    real = Path.read_text

    def read_text(self, *a, **k):
        if self.name == "automations.json":
            raise PermissionError(13, "Permission denied")
        return real(self, *a, **k)

    def stat(self, *a, _real=Path.stat, **k):
        if self.name == "automations.json":
            raise PermissionError(13, "Permission denied")
        return _real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(Path, "stat", stat)
    assert {"check": "automations_json", "ok": False, "state": "invalid"} in diag.doctor(quick=True)["checks"]


def test_doctor_checks_the_timer_when_only_self_update_needs_it(diag_env):
    def timer():
        return next((c for c in diag.doctor(quick=True)["checks"] if c["check"] == "auto_timer"), None)

    assert timer() is None  # nothing on a schedule
    for off in ({"source": " "}, {"source": 5}, {}, "x"):
        (diag_env / "config.json").write_text(json.dumps({"self_update": off}))
        assert timer() is None, off
    (diag_env / "config.json").write_text(json.dumps({"self_update": {"source": "/x"}}))
    assert timer() == {"check": "auto_timer", "ok": False, "state": "missing"}
    (diag_env / "auto").mkdir(exist_ok=True)
    (diag_env / "auto" / "last_tick").touch()
    assert timer()["ok"] is True


def test_doctor_with_fixes_covers_scheduler_and_self_update_states():
    checks = [
        {"check": "tick_driver", "ok": False, "state": "none"},
        {"check": "microticks_overdue", "ok": False, "n": 2},
        {"check": "stray_uitest_apps", "ok": False, "n": 1},
    ]
    fixes = diag.with_fixes({"ok": False, "checks": checks})["fixes"]
    assert "microtick.py watch" in fixes["tick_driver"] and "auto.py install" in fixes["tick_driver"]
    assert "microtick.py drain" in fixes["microticks_overdue"]
    assert "test copies" in fixes["stray_uitest_apps"]
    for state, needle in (
        ("dirty", "stash"),
        ("diverged", "save any local commits"),
        ("branch", "origin/<your branch>"),
        ("no_remote", "origin/<branch>"),
        ("deploy_failed", "update.py deploy"),
        ("other_checkout", "self_update.source"),
        ("git", "self_update.ref"),
        ("versions", "managed by the app"),
        ("link", "symlinked"),
        ("none", "reinstall"),
    ):
        fix = diag.with_fixes({"ok": False, "checks": [{"check": "self_update", "ok": False, "state": state}]})["fixes"]["self_update"]
        assert needle in fix, (state, fix)
    diverged_fix = diag.with_fixes({"ok": False, "checks": [{"check": "self_update", "ok": False, "state": "diverged"}]})["fixes"]["self_update"]
    assert "fetch" in diverged_fix and "fast-forward" in diverged_fix and "push" not in diverged_fix.lower()
    branch_fix = diag.with_fixes({"ok": False, "checks": [{"check": "self_update", "ok": False, "state": "branch"}]})["fixes"]["self_update"]
    assert branch_fix.index("save any commits") < branch_fix.index("switch back")  # switching away from a detached HEAD strands them


def test_automations_and_report_tolerate_invalid_utf8_in_runs_jsonl(diag_env, monkeypatch, capsys):
    """command-line-5: a stray non-UTF-8 byte in auto/runs.jsonl must not crash automations(), summary(), bundle(), or report."""
    auto_dir = diag_env / "auto"
    auto_dir.mkdir(exist_ok=True)
    runs_path = auto_dir / "runs.jsonl"
    runs_path.write_bytes(
        b'{"ts":1700000000,"name":"nightly","status":"ok","engine":"claude","secs":1.5}\n'
        b"\xff\xfe\n"
        b'{"ts":1700000060,"name":"nightly","status":"ok","engine":"claude","secs":2.0}\n'
    )

    rows = diag.automations()
    assert len(rows) == 2 and [r["ts"] for r in rows] == [1700000000, 1700000060]

    summ = diag.summary(0)
    assert len(summ["automations"]) == 2

    monkeypatch.setattr(diag, "doctor", lambda quick=False: {"ok": True, "checks": []})
    monkeypatch.setattr(diag, "find_gh", lambda: None)
    bd = diag.bundle(0)
    assert len(bd["summary"]["automations"]) == 2

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"title": "test bug", "body": "steps to repro"})))
    with pytest.raises(SystemExit) as exc:
        diag.main(["report", "--json"])
    assert exc.value.code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["preview"] is True

    # Also tolerate non-UTF-8 bytes in --body-file
    bad_body = diag_env / "bad_body.txt"
    bad_body.write_bytes(b"steps\xffto repro\n")
    with pytest.raises(SystemExit) as exc2:
        diag.main(["report", "--title", "test bug", "--body-file", str(bad_body)])
    assert exc2.value.code == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["ok"] is True


def test_read_kinds_fast_scan_matches_unfiltered_read(diag_env):
    """diag.read(..., kinds=...) fast-scans lines without losing edge cases (EOF, CRLF, bad UTF-8, multiple matches)."""
    p = diag.path()
    p.parent.mkdir(parents=True, exist_ok=True)
    # Write rotated .1 with zero matching kinds and current file with mixed lines + bad UTF-8 + CRLF + no trailing newline
    p1 = Path(f"{p}.1")
    p1.write_bytes(b'{"ts":100,"kind":"cmd","ok":true}\n' * 20)
    lines = [
        b'{"ts":101,"kind":"uncaught","err":"KeyError","where":["a.py:1:f"]}',
        b'{"ts":102,"kind":"cmd","ok":true}\xff\xfe',
        b'{"ts":103,"kind":"js_error","name":"TypeError","page":"terminal","line":5,"v":"abc1234"}\r',
        b'{"ts":104,"kind":"uncaught","err":"ValueError","extra":"uncaught","where":["b.py:2:g"]}',
        b'{"ts":105,"kind":"cmd","note":"mentions \\"uncaught\\" in text"}',
        b'{"ts":106,"kind":"uncaught","err":"RuntimeError","where":["c.py:3:h"]}',  # no trailing newline
    ]
    p.write_bytes(b"\n".join(lines))

    got = diag.read(after=102, kinds=("uncaught", "js_error"))
    all_ev = [e for e in diag.read(after=102) if e.get("kind") in ("uncaught", "js_error")]
    assert got == all_ev
    assert [e["ts"] for e in got] == [103, 104, 106]

    got_all = diag.read(after=0, kinds=("uncaught", "js_error"))
    assert [e["ts"] for e in got_all] == [101, 103, 104, 106]


def test_doctor_driver_recognizes_auto_watch_and_disabled_automations(diag_env, monkeypatch):
    """setup-3: tick_driver recognizes README's `auto.py watch` and stays informational when all automations are disabled."""
    monkeypatch.setattr(diag.sys, "platform", "linux")
    disabled = {"greenlight": {"schedule": "*/30 * * * *", "enabled": False, "engine": "orchestrator"}}
    (diag_env / "microticks").mkdir()

    # 1. All automations disabled, 0 pending microticks, no watcher -> informational (ok=None), not a failure
    monkeypatch.setattr(diag.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "  1 01:00 /bin/zsh\n", ""))
    out = []
    diag._doctor_driver(lambda check, ok, **kw: out.append({"check": check, "ok": ok, **kw}), disabled, now=1400.0)
    assert {c["check"]: c for c in out}["tick_driver"] == {"check": "tick_driver", "ok": None, "state": "none"}

    # 2. Pending microtick with no watcher (and only disabled automations) -> fails tick_driver
    (diag_env / "microticks" / "a.json").write_text(json.dumps({"path": "/w", "pending": True, "due": 1350.0}))
    out.clear()
    diag._doctor_driver(lambda check, ok, **kw: out.append({"check": check, "ok": ok, **kw}), disabled, now=1400.0)
    assert {c["check"]: c for c in out}["tick_driver"] == {"check": "tick_driver", "ok": False, "state": "none"}

    # 3. `auto.py watch` (including flags like `-u`, `--interval 60`, apostrophes, or interpreter paths with spaces) satisfies tick_driver
    for line in (
        "  9 01:00 python3 /h/scripts/auto.py watch --interval 60\n",
        " 10 01:00 /usr/bin/python3 -u scripts/auto.py watch\n",
        " 11 01:00 /Volumes/Work Drive/venv/bin/python3 -u scripts/auto.py watch\n",
        " 12 01:00 python3 /opt/O'Brien/scripts/auto.py watch\n",
    ):
        monkeypatch.setattr(diag.subprocess, "run", lambda *a, _l=line, **k: subprocess.CompletedProcess(a, 0, _l, ""))
        out.clear()
        diag._doctor_driver(lambda check, ok, **kw: out.append({"check": check, "ok": ok, **kw}), disabled, now=1400.0)
        assert {c["check"]: c for c in out}["tick_driver"] == {"check": "tick_driver", "ok": True, "state": "watch"}, line

    # 4. Non-watcher processes mentioning auto.py watch (pgrep/grep, wrapper scripts, or similarly named scripts) do not falsely match
    for fake in (
        " 11 01:00 pgrep -fl auto.py watch\n",
        " 12 01:00 python3 scripts/auto.py watchtower\n",
        " 13 01:00 python3 /tmp/notauto.py watch\n",
        " 14 01:00 python3 /tmp/worker.py scripts/auto.py watch\n",
        " 15 01:00 python3 -c auto.py watch\n",
        " 16 01:00 python3 -m auto.py watch\n",
        " 17 01:00 python3 -cprint(123) auto.py watch\n",
        " 18 01:00 grep python3 scripts/auto.py watch\n",
        " 19 01:00 grep /usr/bin/python3 scripts/auto.py watch\n",
        " 20 01:00 grep foo/bar/python3 scripts/auto.py watch\n",
        " 21 01:00 /usr/bin/grep foo/bar/python3 scripts/auto.py watch\n",
        " 22 01:00 python3\n 23 01:00 -u scripts/auto.py watch\n",
    ):
        monkeypatch.setattr(diag.subprocess, "run", lambda *a, _l=fake, **k: subprocess.CompletedProcess(a, 0, _l, ""))
        out.clear()
        diag._doctor_driver(lambda check, ok, **kw: out.append({"check": check, "ok": ok, **kw}), disabled, now=1400.0)
        assert {c["check"]: c for c in out}["tick_driver"] == {"check": "tick_driver", "ok": False, "state": "none"}, fake

    # 5. Linear-time and filesystem-free on long adversarial command lines (no stat calls, no quadratic backtracking)
    monkeypatch.setattr(diag.os.path, "isfile", lambda *a, **k: (_ for _ in ()).throw(AssertionError("unexpected stat")))
    t0 = time.monotonic()
    assert not diag._is_watch_cmd("/bin/x" + " ./x/python3" * 4000 + " no")
    assert not diag._is_watch_cmd("/opt/x" + " ./x/python3" * 4000 + " auto.py watch")
    assert not diag._is_watch_cmd("/opt/x" + " dir" * 4000 + " auto.py watch")
    assert time.monotonic() - t0 < 0.2


def test_doctor_with_fixes_covers_all_failing_checks(diag_env, monkeypatch):
    """setup-4: every failing check in doctor() must include an actionable fix in with_fixes()."""
    import ast

    expected = {
        "stale_pids": "auto.py tick",
        "ade": "GREENLIGHT_ADE",
        "ade_config": "config.json",
        "playbook_files": "trust.py status",
        "tmux_server": "tmux_server.py ensure",
        "tmux_fds": "tmux_server.py ensure",
        "tmux_servers": "tmux_server.py status",
        "ios_mac_bridge": "ios_bridge.py status",
    }
    monkeypatch.delenv("GREENLIGHT_TMUX_SOCKET", raising=False)
    checks = [{"check": name, "ok": False, "state": "invalid"} for name in expected]
    fixes = diag.with_fixes({"ok": False, "checks": checks}).get("fixes", {})
    for name, needle in expected.items():
        assert name in fixes and needle in fixes[name], (name, fixes.get(name))

    # Custom GREENLIGHT_TMUX_SOCKET must never tell the user to kill `-L greenlight` or run launchd `ensure`
    monkeypatch.setenv("GREENLIGHT_TMUX_SOCKET", "custom-sock")
    custom_fixes = diag.with_fixes({
        "ok": False,
        "checks": [
            {"check": "tmux_server", "ok": False, "state": "app_coalition"},
            {"check": "tmux_fds", "ok": False, "n": 250, "limit": 256},
            {"check": "tmux_servers", "ok": False, "n": 2},
        ],
    }).get("fixes", {})
    for name in ("tmux_server", "tmux_fds", "tmux_servers"):
        assert "$GREENLIGHT_TMUX_SOCKET" in custom_fixes[name], (name, custom_fixes[name])
        assert "-L greenlight" not in custom_fixes[name], (name, custom_fixes[name])
        assert "tmux_server.py ensure" not in custom_fixes[name], (name, custom_fixes[name])
        assert "custom-sock" not in custom_fixes[name], (name, custom_fixes[name])  # fixed text only: never leak env value
    assert "unset GREENLIGHT_TMUX_SOCKET" in custom_fixes["tmux_server"] and "restart" not in custom_fixes["tmux_server"]
    assert "stop it" in custom_fixes["tmux_fds"] and "restart" not in custom_fixes["tmux_fds"]
    monkeypatch.delenv("GREENLIGHT_TMUX_SOCKET", raising=False)

    # Stale timer tick_driver points directly to auto.py install (auto.py watch does not refresh auto/last_tick)
    timer_fix = diag.with_fixes({
        "ok": False,
        "checks": [{"check": "tick_driver", "ok": False, "state": "timer"}],
    }).get("fixes", {}).get("tick_driver", "")
    assert "auto.py install" in timer_fix and "auto.py watch" not in timer_fix, timer_fix

    # End-to-end with real failing stale_pids and ade_config in doctor(quick=True)
    (diag_env / "config.json").write_text(json.dumps({"ade": "bogus"}))
    (diag_env / "auto").mkdir(exist_ok=True)
    dead = subprocess.Popen(["true"])
    dead.wait()
    (diag_env / "auto" / "dead.pid").write_text(str(dead.pid))
    d = diag.with_fixes(diag.doctor(quick=True))
    assert "stale_pids" in d.get("fixes", {}) and "ade_config" in d.get("fixes", {}), d

    # Guard: every literal check emitted by doctor() / _doctor_*() that can fail has a fix
    info_only = {"config_schema", "system_one", "ios_xcode"}
    tree = ast.parse(Path(diag.__file__).read_text(encoding="utf-8"))
    literal_checks = set()
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and (node.name == "doctor" or node.name.startswith("_doctor_")):
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Name)
                    and sub.func.id == "add"
                    and sub.args
                    and isinstance(sub.args[0], ast.Constant)
                    and isinstance(sub.args[0].value, str)
                ):
                    literal_checks.add(sub.args[0].value)
    for name in sorted(literal_checks - info_only):
        state = "dirty" if name == "self_update" else "missing" if name == "agent_cli" else "invalid"
        got = diag.with_fixes({"ok": False, "checks": [{"check": name, "ok": False, "state": state}]}).get("fixes", {})
        assert got.get(name), f"doctor check {name!r} has no fix in diag.with_fixes()"


def test_doctor_home_writable_walks_to_nearest_existing_ancestor(tmp_path, monkeypatch):
    """setup-5: home_writable walks up to the nearest existing ancestor instead of failing on nested non-existent paths."""
    monkeypatch.setattr(diag, "app_path", lambda: tmp_path / "no-app.jsonl")
    monkeypatch.setattr(diag, "crash_dir", lambda: tmp_path / "crashes")
    monkeypatch.setattr(diag, "_leak", False)

    def home_ok(target):
        monkeypatch.setenv("GREENLIGHT_HOME", str(target))
        checks = {c["check"]: c for c in diag.doctor(quick=True)["checks"]}
        return checks["home_writable"]["ok"]

    # 1. Nested non-existent path inside a writable ancestor -> ok, without creating the directory
    nested = tmp_path / "nested" / "does" / "not" / "exist" / "gl"
    assert home_ok(nested) is True
    assert not (tmp_path / "nested").exists()

    # 2. Existing regular file blocking a nested path (including via `..` traversal) -> not writable
    blocker = tmp_path / "blocker_file"
    blocker.write_text("x")
    assert home_ok(blocker / "nested" / "gl") is False
    assert home_ok(blocker / ".." / "gl") is False

    # 3. Broken symlink at GREENLIGHT_HOME -> not writable
    broken = tmp_path / "broken_gl"
    broken.symlink_to(tmp_path / "missing_target")
    assert home_ok(broken) is False

    # 4. Nested non-existent path under a read-only ancestor (direct or via symlink + `..`) -> not writable
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        ro = tmp_path / "readonly"
        ro_sub = ro / "sub"
        ro_sub.mkdir(parents=True)
        link_to_ro_sub = tmp_path / "link_to_ro_sub"
        link_to_ro_sub.symlink_to(ro_sub)
        ro.chmod(0o555)
        try:
            assert home_ok(ro / "nested" / "gl") is False
            assert home_ok(link_to_ro_sub / ".." / "gl") is False
        finally:
            ro.chmod(0o755)


def test_version_reads_git_head_without_spawning_git(tmp_path, monkeypatch):
    sha_loose = "19ff206fe3d2966cdef7bcd662e040d6569f82a4"
    sha_packed = "abcdef1234567890abcdef1234567890abcdef12"
    sha_detach = "9876543210fedcba9876543210fedcba98765432"

    def no_subprocess(*a, **k):
        raise AssertionError(f"subprocess.run should not be called: {a}")

    monkeypatch.setattr(diag.subprocess, "run", no_subprocess)

    # 1. Normal .git dir with loose ref
    repo1 = tmp_path / "repo1"
    (repo1 / "scripts").mkdir(parents=True)
    (repo1 / ".git" / "refs" / "heads").mkdir(parents=True)
    (repo1 / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (repo1 / ".git" / "refs" / "heads" / "main").write_text(f"{sha_loose}\n")
    monkeypatch.setattr(diag, "HERE", repo1 / "scripts")
    monkeypatch.setattr(diag, "_ver", None)
    assert diag.version() == sha_loose[:9]

    # 2. Normal .git dir with packed-refs
    repo2 = tmp_path / "repo2"
    (repo2 / "scripts").mkdir(parents=True)
    (repo2 / ".git").mkdir(parents=True)
    (repo2 / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (repo2 / ".git" / "packed-refs").write_text(
        "# pack-refs with: peeled fully-peeled sorted\n"
        f"{sha_packed} refs/heads/main\n"
    )
    monkeypatch.setattr(diag, "HERE", repo2 / "scripts")
    monkeypatch.setattr(diag, "_ver", None)
    assert diag.version() == sha_packed[:9]

    # 3. Detached HEAD
    repo3 = tmp_path / "repo3"
    (repo3 / "scripts").mkdir(parents=True)
    (repo3 / ".git").mkdir(parents=True)
    (repo3 / ".git" / "HEAD").write_text(f"{sha_detach}\n")
    monkeypatch.setattr(diag, "HERE", repo3 / "scripts")
    monkeypatch.setattr(diag, "_ver", None)
    assert diag.version() == sha_detach[:9]

    # 4. Linked worktree (.git file with gitdir + commondir)
    wt = tmp_path / "wt"
    (wt / "scripts").mkdir(parents=True)
    wt_gitdir = repo1 / ".git" / "worktrees" / "wt"
    wt_gitdir.mkdir(parents=True)
    (wt_gitdir / "commondir").write_text("../..\n")
    (wt_gitdir / "HEAD").write_text("ref: refs/heads/main\n")
    (wt / ".git").write_text(f"gitdir: {wt_gitdir}\n")
    monkeypatch.setattr(diag, "HERE", wt / "scripts")
    monkeypatch.setattr(diag, "_ver", None)
    assert diag.version() == sha_loose[:9]

    # 5. Non-git install with VERSION file
    pkg = tmp_path / "pkg"
    (pkg / "scripts").mkdir(parents=True)
    (pkg / "VERSION").write_text("v1.2.3\n")
    monkeypatch.setattr(diag, "HERE", pkg / "scripts")
    monkeypatch.setattr(diag, "_ver", None)
    assert diag.version() == "v1.2.3"

    # 6. Non-UTF-8 unrelated ref in packed-refs still resolves ASCII HEAD without crashing or spawning git
    repo_bin = tmp_path / "repo_bin"
    (repo_bin / "scripts").mkdir(parents=True)
    (repo_bin / ".git").mkdir(parents=True)
    (repo_bin / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (repo_bin / ".git" / "packed-refs").write_bytes(
        b"# pack-refs with: peeled\n"
        b"0000000000000000000000000000000000000000 refs/heads/feat-\xff\n"
        + f"{sha_packed} refs/heads/main\n".encode("ascii")
    )
    monkeypatch.setattr(diag, "HERE", repo_bin / "scripts")
    monkeypatch.setattr(diag, "_ver", None)
    assert diag.version() == sha_packed[:9]


def test_version_git_edge_cases_fall_back_safely(tmp_path, monkeypatch):
    sha_stale = "1111111111111111111111111111111111111111"
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return type("P", (), {"stdout": "deadbeef1\n"})()

    monkeypatch.setattr(diag.subprocess, "run", fake_run)

    # Empty loose ref must not fall through to stale packed-refs; falls back to git
    repo_empty = tmp_path / "repo_empty"
    (repo_empty / "scripts").mkdir(parents=True)
    (repo_empty / ".git" / "refs" / "heads").mkdir(parents=True)
    (repo_empty / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (repo_empty / ".git" / "refs" / "heads" / "main").write_text("")
    (repo_empty / ".git" / "packed-refs").write_text(f"{sha_stale} refs/heads/main\n")
    monkeypatch.setattr(diag, "HERE", repo_empty / "scripts")
    monkeypatch.setattr(diag, "_ver", None)
    assert diag.version() == "deadbeef1"
    assert len(calls) == 1

    # Non-UTF-8 / NUL bytes in HEAD fall back to git instead of raising UnicodeDecodeError/ValueError
    for raw in (b"ref: refs/heads/\xff\n", b"ref: refs/heads/a\x00b\n", b"ref: ../escape\n", b"ref: /etc/passwd\n"):
        repo_bad = tmp_path / f"repo_bad_{len(calls)}"
        (repo_bad / "scripts").mkdir(parents=True)
        (repo_bad / ".git").mkdir(parents=True)
        (repo_bad / ".git" / "HEAD").write_bytes(raw)
        monkeypatch.setattr(diag, "HERE", repo_bad / "scripts")
        monkeypatch.setattr(diag, "_ver", None)
        assert diag.version() == "deadbeef1"
    assert len(calls) == 5


def test_failure_tolerates_partially_initialized_subprocess(monkeypatch):
    monkeypatch.setitem(sys.modules, "subprocess", type(sys)("subprocess"))
    info = diag.failure(RuntimeError("boom"))
    assert info["ok"] is False
    assert info["err"] == "RuntimeError"


def test_diag_import_defers_typing_and_class_res(diag_env):
    probe = (
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import diag\n"
        "before_mods = [m for m in ('typing', 'shutil', 'subprocess') if m in sys.modules]\n"
        "before_class_res = 'CLASS_RES' in diag.__dict__\n"
        "cls = diag.classify('HTTP 429 rate limit exceeded')\n"
        "after_class_res = 'CLASS_RES' in diag.__dict__ and diag.CLASS_RES is diag.__dict__['CLASS_RES']\n"
        "print(json.dumps({'before_mods': before_mods, 'before_class_res': before_class_res, 'cls': cls, 'after_class_res': after_class_res}))\n"
    )
    clean_env = {k: v for k, v in os.environ.items() if k not in ("COVERAGE_PROCESS_START", "PYTHONPATH")}
    proc = subprocess.run(
        [sys.executable, "-c", probe, str(ROOT / "scripts")],
        env=clean_env, capture_output=True, text=True, check=True,
    )
    res = json.loads(proc.stdout)
    assert res["before_mods"] == [], res
    assert res["before_class_res"] is False
    assert res["cls"] == "rate_limit"
    assert res["after_class_res"] is True
