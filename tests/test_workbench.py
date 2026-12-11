"""Drive the native CLI in an isolated home with a real, unpublished Git worktree."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    main, tree, home = (tmp_path / n for n in ("sample", "my tree", "state"))
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    (home / "imported.json").write_text("{}")
    main.mkdir()
    git(main, "init", "-b", "main")
    (main / "apps/web").mkdir(parents=True)
    (main / "pnpm-lock.yaml").touch()
    (main / "apps/web/package.json").write_text('{"scripts":{"dev":"vite"},"dependencies":{"vite":"5"}}')
    git(main, "add", ".")
    git(main, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "initial")
    git(main, "worktree", "add", "-b", "prototype", str(tree))
    (home / "lifecycles").mkdir()
    (home / "lifecycles/sample.md").write_text(
        "## Local Checks\n\n- `web` — `touch web.checked` Glob: `shared/*` `apps/web/*`\n"
        "- `api` — `touch api.checked` Glob: `shared/*` `api/*`\n"
        "- `docs` — `touch docs.checked` Glob: `docs/*`\n"
        "- `broken` — `false`\n- `publish` — `false` On: `push`\n")
    (home / "run-profiles.json").write_text(json.dumps({str(main): {
        "app": {"folder": "apps/web", "checks": ["web", "api", "docs", "publish"]},
        "fail": {"checks": ["broken"]}, "bad": {"checks": ["unknown"]},
        "escape": {"folder": "outside"}, "elsewhere": {"host": "-invalid", "checks": ["web"]}}}))
    return tree


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, capture_output=True, check=True)


def cli(root, *args, script="greenlight", ok=True):
    p = subprocess.run([sys.executable, str(SCRIPTS / (script + ".py")), *args], cwd=root,
                       capture_output=True, text=True, timeout=45)
    assert (p.returncode == 0) == ok, (p.stdout, p.stderr)
    return p.stdout


def test_local_board(repo):
    cli(repo, "repos", "add", str(repo))
    cli(repo, "ade", "worktree", "set", "--worktree", f"id:{repo}", "--comment", "Prototype")
    (repo / "output").write_text("keep me")

    def board():
        cli(repo, "scan", "--workspace", ".")
        return next(p for p in json.loads(cli(repo, "snapshot", script="dash"))["pucks"] if p["path"] == str(repo))

    assert board()["goal"] == "Prototype"
    assert "Prototype" in cli(repo, "board", script="dash")
    assert "Local workspaces" in Path(cli(repo, "report", "--workspace", ".").strip()).read_text()
    cli(repo, "workbench", "check", "fail", ok=False)
    assert "failed" in board()["action"]
    cli(repo, "workbench", "pause")
    assert "paused" in board()["action"]
    cli(repo, "workbench", "complete", "--outcome", "measured")
    done = board()
    assert done["state"] == "done" and "measured" in done["action"]
    cli(repo, "workbench", "archive")
    assert board()["hidden"]
    rows = json.loads(cli(repo, "scan", "--json", script="cleanup"))
    assert next(r for r in rows if r["path"] == str(repo))["reason"] == "local workspace"
    cli(repo, "workbench", "reopen")
    assert not board()["hidden"]
    assert (repo / "output").read_text() == "keep me"
    cli(repo, "workbench", "promote", ok=False)
    git(repo, "remote", "add", "origin", "https://github.com/example/sample.git")
    assert board()["owner"] == "local"
    assert json.loads(cli(repo, "workbench", "promote"))["state"] == "forge"


def test_profiles(repo):
    plan = json.loads(cli(repo, "workbench", "inspect", "app"))
    assert plan["folder"] == str(repo / "apps/web")
    assert plan["start"][:3] == ["pnpm", "run", "dev"]
    (repo / "shared").mkdir()
    (repo / "shared/data").touch()
    for args in (("workbench", "check"), ("tryout", "profile")):
        (repo / "shared/data").write_text(args[0])
        result = json.loads(cli(repo, *args, "app"))
        assert result["plan"] == plan
        assert result["outcomes"] == {"web": "pass", "api": "pass", "docs": "out_of_scope", "publish": "not_on_verify"}
        for name in ("web", "api"):
            (repo / (name + ".checked")).unlink()
        assert not (repo / "docs.checked").exists()
    assert json.loads(cli(repo, "workbench", "status"))["last"]["result"] == "passed"
    (repo / "outside").symlink_to(repo.parent)
    for name in ("bad", "escape", "elsewhere"):
        assert "error" in json.loads(cli(repo, "workbench", "check", name, ok=False))
    assert not (repo / "web.checked").exists()


def test_profile_server(repo, monkeypatch):
    import shutil
    if not shutil.which("tmux"):
        pytest.skip("Basement needs tmux")
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setenv("GREENLIGHT_TMUX_SOCKET", "workbench-test-" + str(repo.stat().st_ino))
    home = repo.parent / "state"
    folder = repo / "apps/web"
    (folder / "ready").write_text("yes")
    (folder / ".greenlight.json").write_text('{"web":{"start":["false"]}}')
    (home / "run-profiles.json").write_text(json.dumps({str(repo.parent / "sample"): {"server": {
        "folder": "apps/web", "start": [sys.executable, "-m", "http.server", "{port}", "--bind", "127.0.0.1"],
        "health_url": "http://127.0.0.1:{port}/ready"}}}))
    try:
        started = json.loads(cli(repo, "workbench", "start", "server"))
        assert started["health"]["ok"] and started["url"].endswith("/ready")
    finally:
        stopped = json.loads(cli(repo, "workbench", "stop", "server"))
        assert stopped["killed"]


def test_remote_preview_mismatch(repo):
    (repo / "shared").mkdir()
    (repo / "shared/data").touch()
    error = json.loads(cli(repo, "check", "app", "--expected", "stale", script="workbench", ok=False))
    assert "differs" in error["error"]
    assert not (repo / "web.checked").exists()
