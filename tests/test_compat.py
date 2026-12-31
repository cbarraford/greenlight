"""The app and the backend update separately (docs/UPDATES.md): the protocols a backend serves, the saved state a version
can read, and the paths written into agents' hooks, which must outlive the version that wrote them."""
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

import diag
import harness
import update

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"


def run(*argv, home, stdin="", **env):
    return subprocess.run([sys.executable, *map(str, argv)], input=stdin, capture_output=True, text=True, timeout=60,
                          env={k: v for k, v in os.environ.items() if k != "GREENLIGHT_RUN"} | {"GREENLIGHT_HOME": str(home), **env})


def test_this_version_serves_its_own_app_and_the_one_before():
    lines = [ln for ln in (ROOT / "PROTOCOLS").read_text().splitlines() if not ln.startswith("#")]
    nums = [int(ln) for ln in lines]
    assert lines == [str(n) for n in nums], "the app greps for its number as a whole line"
    assert nums == list(range(nums[0], nums[-1] + 1)) and (nums == [1] or len(nums) > 1), "either side may update first"
    app = re.search(r"^(?:nonisolated\(unsafe\) )?var appProtocol = (\d+)", (ROOT / "app/Sources/Config.swift").read_text(), re.M)
    assert app and int(app[1]) == nums[-1] == update.PROTOCOL
    assert update.version_info()["serves"] == nums


def test_a_backend_without_the_file_serves_the_first_protocol(tmp_path):
    assert update.serves(tmp_path) == [1]
    (tmp_path / "PROTOCOLS").write_text("# both\n2\n1\n")
    assert update.serves(tmp_path) == [1, 2]


@pytest.mark.parametrize("tagged", [False, True], ids=["protocol1-untagged", "protocol2-tagged"])
def test_protocol_1_and_2_ping_replies_settle_on_current_backend(tmp_path, tagged):
    """Protocol 2 adds @<record> tags to ping replies; this backend serves both 1 (untagged) and 2 (tagged)."""
    assert update.PROTOCOL >= 2 and {1, 2}.issubset(set(update.SERVES))
    home = tmp_path / ("tagged" if tagged else "untagged")
    home.mkdir()
    # Force _chat_candidates() to fail hermetically after retire_delivered_ping so host CLIs in /opt/homebrew/bin etc. never run.
    (home / "config.json").write_text(json.dumps({"models": {"chat": "claude:missing-sub/sonnet"}}))
    ping = run(SCRIPTS / "greenlight.py", "ping", "--key", "@test", "--kind", "goal", "Deploy?\nOptions: Yes | No", home=home)
    assert ping.returncode == 0, ping.stderr
    rec_id = json.loads((home / "outbox.jsonl").read_text().splitlines()[-1])["record"]
    tag = f"@{rec_id}" if tagged else ""
    reply = f'(Replying to your question{tag}: "Deploy?")\nYes'
    ans = run(SCRIPTS / "decisions.py", "answer", home=home, stdin=reply)
    assert ans.returncode == 0, ans.stderr
    assert json.loads(ans.stdout) == {"did": "chief", "id": rec_id}
    assert json.loads((home / "decisions.jsonl").read_text().splitlines()[-1])["answer"] == "Yes"
    listed = run(SCRIPTS / "decisions.py", "list", "--open", "--json", home=home)
    assert listed.returncode == 0 and json.loads(listed.stdout) == []
    chat = run(SCRIPTS / "chat.py", "send", home=home, stdin=reply, HOME=str(home), PATH=str(home))
    assert chat.returncode == 0, chat.stderr
    assert (home / "outbox.jsonl").read_text().count("resolve_record") == 1


def test_every_script_checks_the_saved_state_or_says_why_not():
    exempt = {"diag": "reports on it", "agent_hook": "runs through `current`, and must never stop an agent", "ade_basement": "a self-check"} | dict.fromkeys(
        ("check_diff_quality", "check_safety", "coverage_summary", "dev", "js_coverage", "js_lint", "mypy_ratchet", "run_py_tests",
         "swift_coverage", "uitest"), "a tool for this repo, with no saved state")
    installs, unchecked = {"diag"}, []
    for p in sorted(SCRIPTS.glob("*.py")):
        s = p.read_text()
        installs |= set(re.findall(r'^ +(?:diag|_diag\(\))\.install\("(\w+)"\)', s, re.M))
        if '__name__ == "__main__"' in s and p.stem not in exempt and not re.search(r"^ +(diag|_diag\(\))\.(install|check_state)\(", s, re.M):
            unchecked.append(p.stem)
    assert not unchecked
    assert installs >= diag.STATELESS, "a name in STATELESS that no script has"


@pytest.mark.parametrize("argv, stops", [
    (["dash.py", "state"], True), (["ws_state.py", "help"], True), (["decisions.py", "list"], True), (["blocking.py"], True),
    (["chat.py", "send"], True), (["usage.py"], True), (["chat.py", "stop"], True), (["update.py", "status"], False), (["diag.py", "version"], False)])
def test_state_from_a_newer_version_stops_the_scripts_that_read_it(tmp_path, argv, stops):
    (tmp_path / "schema.json").write_text(json.dumps({"schema": diag.COMPAT[1] + 1}))
    p = run(SCRIPTS / argv[0], *argv[1:], home=tmp_path)
    if stops:
        assert p.returncode == diag.MISFIT and "Update Greenlight" in p.stderr
        assert [f.name for f in tmp_path.iterdir()] == ["schema.json"], "nothing was written"
    else:
        assert p.returncode == 0 and json.loads(p.stdout)["state" if argv[0] == "diag.py" else "state_schema"] == diag.COMPAT[1] + 1


def test_the_decision_hook_stays_silent_on_state_it_cannot_read(tmp_path):
    (tmp_path / "schema.json").write_text('{"schema": 99}')
    p = run(SCRIPTS / "decisions.py", "hook", home=tmp_path, stdin="{}")
    assert (p.returncode, p.stdout, p.stderr) == (0, "", "")


def test_a_version_that_raises_the_layout_stamps_it(gl_home, monkeypatch):
    diag.check_state()
    assert not (gl_home / "schema.json").exists() and diag.state_schema() == 1
    monkeypatch.setattr(diag, "SCHEMA", 2)
    monkeypatch.setattr(diag, "COMPAT", (1, 2))
    diag.check_state()
    assert diag.state_schema() == 2
    monkeypatch.setattr(diag, "COMPAT", (1, 1))  # back to the old version
    with pytest.raises(SystemExit) as e:
        diag.check_state()
    assert e.value.code == diag.MISFIT


def _whole_backend(at, ver):
    shutil.copytree(SCRIPTS, at / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    for f in ("SKILL.md", "PROTOCOLS"):
        shutil.copy(ROOT / f, at / f)
    (at / "VERSION").write_text(ver + "\n")
    return at


def test_hooks_still_run_after_two_updates_and_the_cleanup(gl_home, tmp_path, monkeypatch):
    """Written by 1.0.0, run once 1.0.0's folder is gone. The files agents read must not change either: Codex asks again
    about a hook whose text changed."""
    home = tmp_path / "user"
    env = {"HOME": str(home), "CODEX_HOME": str(home / ".codex"), "GREENLIGHT_SKILL": str(home / "skill")}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    home.mkdir()
    for ver in ("1.0.0", "1.1.0", "1.2.0"):
        update.install(_whole_backend(tmp_path / ver, ver))
    assert update.swap("1.0.0")["ok"]
    first = update.versions_dir() / "1.0.0" / "scripts"
    assert run(first / "hook_setup.py", "install", home=gl_home, **env).returncode == 0
    codex = (home / ".codex" / "hooks.json").read_text()
    ask = "import harness; print(harness._hook_settings(False))"
    settings = run("-c", f"import sys; sys.path.insert(0, {str(first)!r}); {ask}", home=gl_home, **env).stdout

    assert update.swap("1.1.0")["ok"] and update.swap("1.2.0")["ok"]
    update.prune(time.time() + 2 * update.RETIRE_SECS)
    assert not first.exists()

    assert run(update.current_link() / "scripts" / "hook_setup.py", "install", home=gl_home, **env).returncode == 0
    assert (home / ".codex" / "hooks.json").read_text() == codex
    cmds = [h["command"] for text in (codex, settings) for groups in json.loads(text)["hooks"].values() for g in groups for h in g["hooks"]]
    assert len(cmds) > 5
    for c in cmds:
        c = c.split(" || ")[0]  # without the fail-open part, so a missing script can't pass
        script = next(w for w in shlex.split(c) if w.endswith("agent_hook.py"))
        assert Path(script) == update.current_link() / "scripts" / "agent_hook.py" and Path(script).exists()
        p = subprocess.run(["/bin/sh", "-c", c], input="{}", capture_output=True, text=True, timeout=30, cwd=home,
                           env=os.environ | env | {"GREENLIGHT_HOME": str(gl_home)})
        assert p.returncode == 0, (c, p.stderr)


def test_what_agents_are_told_to_run_goes_through_current(gl_home, monkeypatch):
    """Briefs and hooks name scripts by path, and an agent may follow them days later."""
    monkeypatch.setattr(update, "stable_script", lambda name, here=None: Path("/current") / name)
    harness._hook_settings.cache_clear()
    try:
        assert "/current/agent_hook.py" in harness._hook_settings(True)
    finally:
        harness._hook_settings.cache_clear()
    for f in ("orchestrate.py", "ws_state.py"):
        s = (SCRIPTS / f).read_text()
        assert "stable_script(" in s and not re.search(r"python3 \{shlex\.quote\(str\(Path\(", s)
