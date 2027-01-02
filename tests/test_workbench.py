"""Drive the native CLI in an isolated home with a real, unpublished Git worktree."""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from conftest import SERVE_FOLDER

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    main, tree, home = (tmp_path / n for n in ("sample", "my tree", "state"))
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    # Keep TMUX_TMPDIR short: macOS sockaddr_un.sun_path is capped at 104 bytes and pytest tmp_path exceeds it.
    tmux_dir = tempfile.mkdtemp(prefix="gl-wb-", dir="/tmp")  # noqa: S108 - short socket dir for macOS UNIX_PATH_MAX
    monkeypatch.setenv("TMUX_TMPDIR", tmux_dir)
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
    try:
        yield tree
    finally:
        shutil.rmtree(tmux_dir, ignore_errors=True)


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, capture_output=True, check=True)


def cli(root, *args, script="greenlight", ok=True):
    # Start under the project root so subprocess coverage resolves its scripts/ source.
    if script == "workbench" or args[0] in ("tryout", "workbench"):
        args = (*args, "--cwd", str(root))
    if "--workspace" in args:
        args = tuple(str(root) if arg == "." else arg for arg in args)
    p = subprocess.run([sys.executable, str(SCRIPTS / (script + ".py")), *args], cwd=SCRIPTS.parent,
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
    now = board()
    assert now["owner"] == "local" and now["action"].endswith("on GitHub now: `greenlight.py workbench promote` tracks its PR"), now["action"]
    assert "remote" not in json.loads(cli(repo, "workbench", "status"))
    assert json.loads(cli(repo, "workbench", "promote"))["state"] == "forge"
    cli(repo, "workbench", "pause", ok=False)
    assert json.loads(cli(repo, "workbench", "status"))["state"] == "forge"


def test_profiles(repo):
    plan = json.loads(cli(repo, "workbench", "inspect", "app"))
    assert plan["folder"] == str(repo / "apps/web")
    assert plan["start"][:3] == ["pnpm", "run", "dev"]
    assert plan["start"][-2:] == ["--host", "127.0.0.1"]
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
    if not shutil.which("tmux"):
        pytest.skip("Basement needs tmux")
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setenv("GREENLIGHT_TMUX_SOCKET", "workbench-test-" + str(repo.stat().st_ino))
    home = repo.parent / "state"
    folder = repo / "apps/web"
    (folder / "ready").write_text("yes")
    (folder / ".greenlight.json").write_text('{"web":{"start":["false"]}}')
    (home / "run-profiles.json").write_text(json.dumps({str(repo.parent / "sample"): {"server": {
        "folder": "apps/web", "start": SERVE_FOLDER,
        "health_url": "http://127.0.0.1:{port}/ready"}}}))
    try:
        started = json.loads(cli(repo, "workbench", "start", "server"))
        assert started["health"]["ok"] and started["url"].endswith("/ready")
        catalog = home / "run-profiles.json"
        catalog.write_text(catalog.read_text().replace('"server":', '"other":'))
        cli(repo, "workbench", "start", "other", ok=False)
        cli(repo, "workbench", "stop", "other", ok=False)
        (home / "lifecycles/sample.md").unlink()
    finally:
        stopped = json.loads(cli(repo, "workbench", "stop", "server"))
        assert stopped["killed"]


def test_remote_preview_mismatch(repo):
    (repo / "shared").mkdir()
    (repo / "shared/data").touch()
    error = json.loads(cli(repo, "check", "app", "--expected", "stale", script="workbench", ok=False))
    assert "differs" in error["error"]
    assert not (repo / "web.checked").exists()


def test_move_and_scan_initialization(repo):
    cli(repo, "repos", "add", str(repo))
    cli(repo, "ade", "worktree", "set", "--worktree", f"id:{repo}", "--comment", "Keep this goal")
    cli(repo, "scan", "--workspace", ".")
    cli(repo, "workbench", "archive", "--outcome", "Keep this result")
    moved = repo.parent / "new path"
    git(repo.parent / "sample", "worktree", "move", str(repo), str(moved))
    git(moved, "remote", "add", "origin", "https://github.com/example/sample.git")
    rec = json.loads(cli(moved, "workbench", "status"))
    assert rec["state"] == "archived" and rec["outcome"] == "Keep this result"
    scanned = json.loads(cli(moved, "scan", "--workspace", ".", "--json"))["rows"][0]
    assert scanned["goal"] == "Keep this goal" and scanned["next"]["hidden"]
    # The scan's delayed initializer must not overwrite a transition already committed under the lock.
    subprocess.run([sys.executable, "-c",
                    "import sys; sys.path.insert(0,sys.argv[1]); import workbench; "
                    "assert workbench.update('.',initialize=True,state='active')['state']=='archived'",
                    str(SCRIPTS)], cwd=moved, check=True)


def test_workspace_lock_precedence(repo):
    package = repo / "apps/web/package.json"
    package.write_text('{"packageManager":"npm@10","scripts":{"dev":"vite"}}')
    (repo / "pnpm-lock.yaml").unlink()
    for lock, pm in (("pnpm-workspace.yaml", "pnpm"), ("yarn.lock", "yarn"), ("bun.lock", "bun")):
        (repo / lock).touch()
        assert json.loads(cli(repo, "workbench", "inspect", "app"))["start"][0] == pm
        (repo / lock).unlink()


def test_board_import_without_forge_identity(repo, monkeypatch):
    monkeypatch.delenv("GREENLIGHT_ME", raising=False)
    subprocess.run([sys.executable, "-c",
                    "import sys; sys.path.insert(0,sys.argv[1]); import dash,greenlight; "
                    "assert 'ME' not in vars(greenlight)", str(SCRIPTS)], cwd=repo, check=True)


def test_reject_invalid_profiles_before_running(repo):
    home = repo.parent / "state"
    catalog = home / "run-profiles.json"
    main = repo.parent / "sample"
    for invalid in (
        {"host": 1},
        {"health_url": "file:///tmp/index"},
        {"health_url": "http://169.254.169.254/latest/"},
        {"health_url": "https://evil.example/"},
        {"health_url": "http://localhost:{missing}/"},
        {"health_url": "http://localhost:1{port}/"},
        {"start": "false"},
        {"start": []},
    ):
        catalog.write_text(json.dumps({str(main): {"app": invalid}}))
        assert "error" in json.loads(cli(repo, "workbench", "inspect", "app", ok=False))
    for valid_url in ("http://127.0.0.1:{port}/health", "http://[::1]:{port}/"):
        catalog.write_text(json.dumps({str(main): {"app": {"health_url": valid_url, "start": ["true"]}}}))
        assert json.loads(cli(repo, "workbench", "inspect", "app"))["health_url"] == valid_url
    catalog.write_text(json.dumps({str(main): {"app": {}}}))
    for op in ("check", "start"):
        assert "error" in json.loads(cli(repo, "workbench", op, "app", ok=False))
    cli(repo, "workbench", "inspect", "missing", ok=False)
    cli(main, "workbench", "archive", ok=False)
    cli(home, "workbench", "status", ok=False)
    (home / "lifecycles/sample.md").write_text("## Local Checks\n\n- bad declaration\n")
    assert "invalid" in json.loads(cli(repo, "workbench", "inspect", "app", ok=False))["error"]
