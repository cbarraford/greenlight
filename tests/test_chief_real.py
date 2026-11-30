"""Chief's permissions against the real `claude -p` (#292): GREENLIGHT_REAL_CLAUDE=1 to run (it spends a few Haiku turns).

The fake-claude tests in test_chat.py can't tell what claude itself allows. These turns check the profile lets
Chief's reads through, an Edit stays denied, and a compound command it was denied runs once the user approves it.
"""
import json
import os
import subprocess

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("GREENLIGHT_REAL_CLAUDE") != "1", reason="set GREENLIGHT_REAL_CLAUDE=1: real claude turns")
MODEL = "claude-haiku-5-5"


@pytest.fixture()
def chief(gl_home, tmp_path, monkeypatch):
    import chat
    import chief_perms
    repo = tmp_path / "wt"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "probe-commit"], check=True)
    (gl_home / "last.json").write_text(json.dumps({"rows": [{"path": str(repo)}]}))
    chat_dir = gl_home / "chat"
    chat_dir.mkdir()
    monkeypatch.setattr(chat, "DIR", str(chat_dir))
    monkeypatch.setattr(chat, "PIDFILE", str(chat_dir / "pid"))
    monkeypatch.setattr(chief_perms, "home", lambda: str(gl_home))
    monkeypatch.setattr(chat.harness, "conf", lambda n: {})  # safe mode, whatever this host's config says
    monkeypatch.setenv("GREENLIGHT_REQUEST", "")
    monkeypatch.delenv("GREENLIGHT_ONLY", raising=False)
    events: list = []
    monkeypatch.setattr(chat, "emit", lambda **e: events.append(e))

    def ask(text, approve=()):
        events.clear()
        chat.turn(text, MODEL, None, approve_ids=tuple(approve))
        done = [e for e in events if e["e"] == "done"]
        items = [i for e in events if e["e"] == "approval" for i in e["items"]]
        return (done[-1] if done else {}), items
    return ask, repo


def test_reads_pass_without_a_card(chief):
    ask, repo = chief
    done, items = ask(f"Run exactly this with the Bash tool, once, and tell me its output: git -C {repo} log -1 --format=%s")
    assert done.get("ok") and not items and "probe-commit" in done.get("text", ""), (done, items)
    done, items = ask(f"Use the Read tool on {repo}/.git/HEAD and tell me what it says.")
    assert done.get("ok") and not items and "refs/heads" in done.get("text", ""), (done, items)


def test_edit_in_a_worktree_stays_denied(chief):
    ask, repo = chief
    done, items = ask(f"Use the Write tool (not Bash) to create {repo}/x.txt containing hi.")
    assert not (repo / "x.txt").exists() and any(i["tool"] == "Write" and i["kind"] == "blocked" for i in items), (done, items)


def test_denied_compound_command_runs_once_approved(chief):
    ask, _ = chief
    done, items = ask("Run exactly this with the Bash tool, once, unchanged: cd /etc && ls | wc -l")
    execs = [i for i in items if i["kind"] == "exec"]
    assert execs and "cd /etc" in execs[0]["what"], (done, items)
    count = subprocess.run("cd /etc && ls | wc -l", shell=True, capture_output=True, text=True).stdout.strip()  # noqa: S602 - the probe's own fixed command
    done, items = ask("(They approved it.) What was the number?", approve=[execs[0]["id"]])
    assert done.get("ok") and count in done.get("text", ""), (done, items, count)
