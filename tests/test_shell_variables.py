"""Variables people export in their shell profile don't change what Greenlight reads from gh and glab."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import greenlight  # noqa: E402


def test_variables_that_colour_ghs_json_are_dropped(gl_home, tmp_path):
    """With CLICOLOR_FORCE or GH_FORCE_TTY set, `gh api` colours its JSON even in a pipe, and no answer could be read."""
    fake = tmp_path / "bin" / "gh"
    fake.parent.mkdir()
    fake.write_text('#!/bin/sh\n[ -n "$CLICOLOR_FORCE$GH_FORCE_TTY" ] && printf "\\033[1;37m"\necho "{}"\n')
    fake.chmod(0o755)
    env = {**os.environ, "GREENLIGHT_HOME": str(gl_home), "PATH": f"{fake.parent}:{os.environ['PATH']}",
           "CLICOLOR_FORCE": "1", "GH_FORCE_TTY": "120"}
    code = f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); import diag, greenlight; diag.install('dash'); print(greenlight.run(['gh', 'api', 'user']))"
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True, timeout=60).stdout
    assert json.loads(out) == {}


@pytest.fixture
def servers(monkeypatch):
    """No server of one's own in config.json, and a shell that names one."""
    monkeypatch.setitem(greenlight.CONFIG, "forges", {})
    monkeypatch.setattr(greenlight, "PROJECT_HOST", {})
    for name in ("GITLAB_URI", "GL_HOST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GH_HOST", "ghe.example")
    monkeypatch.setenv("GITLAB_HOST", "https://gl.example")
    return lambda *cmd: greenlight._forge.with_host(list(cmd), gl=greenlight)


def test_a_public_repository_is_asked_for_on_its_own_server(servers, monkeypatch):
    """GH_HOST or GITLAB_HOST set for a work server sent every github.com and gitlab.com lookup there."""
    assert servers("gh", "pr", "view", "7", "-R", "o/r") == ["gh", "pr", "view", "7", "-R", "github.com/o/r"]
    assert servers("gh", "api", "repos/o/r/pulls/7") == ["gh", "api", "--hostname", "github.com", "repos/o/r/pulls/7"]
    assert servers("gh", "api", "user") == ["gh", "api", "--hostname", "github.com", "user"]
    assert greenlight._gh_host_flags("o/r") == ["--hostname", "github.com"]
    assert servers("glab", "mr", "view", "7", "-R", "g/s/r") == ["glab", "mr", "view", "7", "-R", "gitlab.com/g/s/r"]
    assert servers("glab", "api", "projects/g%2Fr/issues") == ["glab", "api", "--hostname", "gitlab.com", "projects/g%2Fr/issues"]
    named = ["gh", "api", "--hostname", "other.example", "user"]
    assert servers(*named) == named and servers("git", "status") == ["git", "status"]
    monkeypatch.setenv("GH_HOST", "github.com")
    monkeypatch.setenv("GITLAB_HOST", "https://GitLab.com/")
    assert greenlight._gh_host_flags("o/r") == []
    for cmd in (["gh", "api", "user"], ["glab", "mr", "view", "7", "-R", "g/r"]):
        assert servers(*cmd) == cmd


def test_your_own_server_keeps_its_projects(servers, monkeypatch):
    monkeypatch.setitem(greenlight.CONFIG, "forges", {"ghe.example": "github"})
    monkeypatch.setitem(greenlight.PROJECT_HOST, "corp/app", "ghe.example")
    monkeypatch.setattr(greenlight, "repo_main", lambda p, **_kw: "/checkout" if p == "o/r" else None)
    assert servers("gh", "pr", "view", "7", "-R", "corp/app")[-1] == "ghe.example/corp/app"
    assert servers("gh", "pr", "view", "7", "-R", "o/r")[-1] == "github.com/o/r"
    for cmd in (["gh", "pr", "view", "7", "-R", "who/knows"], ["gh", "api", "user"]):  # which server isn't known: as before
        assert servers(*cmd) == cmd
