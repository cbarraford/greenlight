"""Regression tests for Phase 3 OSS compatibility (self-hosted forges, URLs, shells, wt fallback, enterprise AI)."""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def test_parse_remote_url_handles_ssh443_userinfo_ports_and_self_hosted():
    import ade_common

    at = "@"
    assert ade_common.parse_remote_url(f"ssh://git{at}ssh.github.com:443/octo/repo.git") == ("github.com", "octo/repo")
    assert ade_common.parse_remote_url(f"ssh://git{at}altssh.gitlab.com:443/acme/widgets.git") == ("gitlab.com", "acme/widgets")
    assert ade_common.parse_remote_url(f"https://alice{at}github.com/octo/repo.git") == ("github.com", "octo/repo")
    assert ade_common.parse_remote_url(f"alice{at}github.com:octo/repo.git") == ("github.com", "octo/repo")
    assert ade_common.parse_remote_url("https://gitlab.corp.com:8443/team/sub/repo.git") == ("gitlab.corp.com", "team/sub/repo")
    assert ade_common.project_id(f"ssh://git{at}ssh.github.com:443/octo/repo.git") == "git:github.com/octo/repo"


def test_a_remote_through_an_ssh_config_alias_is_its_real_forge(monkeypatch):
    """Two GitHub accounts usually means `github-work` in ~/.ssh/config: its repos looked local, so their PRs never showed."""
    from types import SimpleNamespace

    import ade_common

    at, asked = "@", []
    # OpenSSH Host patterns are case-sensitive: only exact-case matches resolve
    config = {
        "github-work": "ssh.github.com",
        "GitHub-Work": "github.com",
        "gl443": "altssh.gitlab.com",
        "github+work": "github.com",
        "Corp-Git": "git.corp.example",
        "buildbox": "10.0.0.7",
    }

    def fake_ssh(cmd, **_kw):
        alias = cmd[-1]
        asked.append(alias)
        if alias == "broken-alias":
            return SimpleNamespace(returncode=255, stdout="hostname github.com\n")
        return SimpleNamespace(returncode=0, stdout=f"user git\nhostname {config.get(alias, alias)}\nport 22\n")

    monkeypatch.setattr(ade_common.ssh_util.subprocess, "run", fake_ssh)
    monkeypatch.setattr(ade_common.repo_config, "global_config", lambda: {"forges": {"git.corp.example": "gitlab"}})
    ade_common.ssh_util.ssh_hostname.cache_clear()
    try:
        assert ade_common.parse_remote_url(f"git{at}github-work:octo/repo.git") == ("github.com", "octo/repo")
        assert ade_common.parse_remote_url(f"ssh://git{at}github-work/octo/repo.git") == ("github.com", "octo/repo")
        assert ade_common.project_id(f"ssh://git{at}github-work/octo/repo") == "git:github.com/octo/repo"
        assert ade_common.parse_remote_url(f"git{at}GitHub-Work:octo/repo.git") == ("github.com", "octo/repo")
        assert ade_common.parse_remote_url(f"ssh://git{at}GitHub-Work:22/octo/repo.git") == ("github.com", "octo/repo")
        assert ade_common.parse_remote_url(f"git+ssh://git{at}Corp-Git:22/team/app.git") == ("git.corp.example", "team/app")
        assert ade_common.parse_remote_url("gl443:acme/widgets.git") == ("gitlab.com", "acme/widgets")
        assert ade_common.parse_remote_url(f"git{at}Corp-Git:team/app.git") == ("git.corp.example", "team/app")
        assert ade_common.parse_remote_url(f"git{at}buildbox:srv/app.git") == ("buildbox", "srv/app"), "no forge: as written"
        assert ade_common.parse_remote_url(f"git{at}broken-alias:octo/repo.git") == ("broken-alias", "octo/repo")
        assert ade_common.parse_remote_url(f"git{at}github+work:octo/repo.git") == ("github.com", "octo/repo")
        assert ade_common.parse_remote_url(f"ssh://git{at}github+work/octo/repo.git") == ("github.com", "octo/repo")
        assert asked == ["github-work", "GitHub-Work", "Corp-Git", "gl443", "buildbox", "broken-alias", "github+work"]
        asked.clear()  # nothing to look up: a known server, option-like host, or not ssh
        assert ade_common.parse_remote_url(f"git{at}github.com:octo/repo.git") == ("github.com", "octo/repo")
        assert ade_common.parse_remote_url(f"git{at}git.corp.example:team/app.git") == ("git.corp.example", "team/app")
        assert ade_common.parse_remote_url("https://github-work/octo/repo.git") == ("github-work", "octo/repo")
        assert ade_common.parse_remote_url(f"git{at}-oProxyCommand=x:a/b") == ("-oproxycommand=x", "a/b")
        assert ade_common.parse_remote_url(f"ssh://git{at}[2001:db8::1]:2222/team/app.git") == ("2001:db8::1", "team/app")
        assert asked == []
    finally:
        ade_common.ssh_util.ssh_hostname.cache_clear()


def test_self_hosted_forge_map_works_across_greenlight_and_adopt(monkeypatch):
    import json

    import adopt
    import cleanup
    import greenlight

    monkeypatch.setitem(greenlight.CONFIG, "forges", {"gitlab.corp.com": "gitlab", "github.corp.com": "github"})
    monkeypatch.setattr(greenlight, "PROJECT_HOST", {})
    assert greenlight.forge_for_host("gitlab.corp.com") == "gitlab"
    assert greenlight.forge_for_host("github.corp.com") == "github"
    assert greenlight.forge_project("git:gitlab.corp.com/team/app") == ("gitlab", "team/app")
    assert greenlight.forge_project("git:github.corp.com/org/svc") == ("github", "org/svc")
    assert greenlight.forge_host("team/app") == "gitlab.corp.com"
    assert greenlight.forge_repo("org/svc") == "github.corp.com/org/svc"
    assert adopt.project_of({"web_url": "https://gitlab.corp.com/team/sub/app/-/merge_requests/9"}) == "team/sub/app"

    gl_cmds = []
    monkeypatch.setattr(greenlight, "run", lambda argv, **kw: (gl_cmds.append(argv), "[]")[1])
    greenlight.gl(f"projects/{greenlight.pid('team/app')}/merge_requests")
    greenlight.gh_open_prs("org/svc")
    assert gl_cmds[0][:4] == ["glab", "api", "--hostname", "gitlab.corp.com"]
    assert gl_cmds[1][:5] == ["gh", "pr", "list", "-R", "github.corp.com/org/svc"]

    # cleanup.Repo propagates --hostname / host-qualified -R for self-hosted forges
    cl_cmds = []
    monkeypatch.setattr(cleanup, "run", lambda argv, **kw: (cl_cmds.append(argv), subprocess.CompletedProcess(argv, 0, "[]", ""))[1])
    r_gl = cleanup.Repo.__new__(cleanup.Repo)
    r_gl.host, r_gl.project, r_gl._forge, r_gl._gh_me = "gitlab.corp.com", "team/app", "gitlab", None
    r_gl.mrs("feat")
    assert cl_cmds[-1][:4] == ["glab", "api", "--hostname", "gitlab.corp.com"]

    r_gh = cleanup.Repo.__new__(cleanup.Repo)
    r_gh.host, r_gh.project, r_gh._forge, r_gh._gh_me = "github.corp.com", "org/svc", "github", None
    r_gh.mrs("feat")
    assert cl_cmds[-1][:5] == ["gh", "pr", "list", "-R", "github.corp.com/org/svc"]
    monkeypatch.setattr(cleanup, "run", lambda argv, **kw: (cl_cmds.append(argv), subprocess.CompletedProcess(argv, 0, json.dumps({"data": {}}), ""))[1])
    r_gh._gh_graphql("query{}")
    assert cl_cmds[-1][:4] == ["gh", "api", "--hostname", "github.corp.com"]

    # audit.forge_refs propagates --hostname / host-qualified -R for self-hosted GitHub & GitLab
    import audit

    ref_cmds = []

    def fake_audit_run(argv, **kw):
        ref_cmds.append(argv)
        if argv[:2] == ["gh", "api"]:
            return json.dumps({"data": {"repository": {"pullRequest": {
                "state": "OPEN", "headRefOid": "sha1234", "baseRefName": "main",
                "mergeCommit": None, "baseRef": {"target": {"oid": "base123"}},
            }}}})
        if argv[:3] == ["glab", "mr", "view"]:
            return json.dumps({"state": "opened", "sha": "glsha", "target_branch": "main"})
        return json.dumps({"commit": {"id": "glbase"}})

    monkeypatch.setattr(audit, "_run", fake_audit_run)
    assert audit.forge_refs("org/svc", 7, "github") == ("sha1234", "main", "base123")
    assert ref_cmds[-1][:4] == ["gh", "api", "--hostname", "github.corp.com"]
    ref_cmds.clear()
    assert audit._gh_rest("org/svc", "pulls/7") and len(ref_cmds) == 1
    assert greenlight._forge.with_host(ref_cmds[0], gl=greenlight).count("--hostname") == 1 and "github.corp.com" in ref_cmds[0]
    assert audit.forge_refs("team/app", 9, "gitlab") == ("glsha", "main", "glbase")
    assert ref_cmds[-2][:5] == ["glab", "mr", "view", "9", "-R"] and ref_cmds[-2][5] == "gitlab.corp.com/team/app"
    assert ref_cmds[-1][:4] == ["glab", "api", "--hostname", "gitlab.corp.com"]

    # audit.checked_merge accepts host-qualified -R from _check_merge on self-hosted forges
    merged_cmds = []
    monkeypatch.setattr(audit, "forge_refs", lambda proj, iid, forge: ("sha1234", "main", "base123"))
    monkeypatch.setattr(audit, "check_merge_drift", lambda *a, **k: None)
    monkeypatch.setattr(greenlight, "run", lambda argv, **kw: (merged_cmds.append(argv), "ok")[1])
    rc = audit.checked_merge("github", "org/svc", 7, "main", "sha1234", "base123",
                             ["gh", "pr", "merge", "7", "-R", "github.corp.com/org/svc", "--merge"])
    assert rc == 0
    assert merged_cmds[-1][:6] == ["gh", "pr", "merge", "7", "-R", "github.corp.com/org/svc"]

    # forge_host resolves from repo_main when PROJECT_HOST wasn't pre-populated in this process
    greenlight.PROJECT_HOST.clear()
    monkeypatch.setattr(greenlight, "repo_main", lambda p: "/fake/repo" if p == "org/svc" else None)
    monkeypatch.setattr(greenlight.ade_common, "_primary_remote_url", lambda p: "https://github.corp.com/org/svc.git")
    assert greenlight.forge_host("org/svc") == "github.corp.com"


def test_worktrunk_falls_back_to_plain_git_worktree_when_wt_missing(tmp_path, monkeypatch):
    import worktrunk

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    (repo / "a.txt").write_text("hi\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)

    monkeypatch.setenv("GREENLIGHT_WORKTREES", str(tmp_path / "wts"))
    monkeypatch.delenv("WORKTRUNK_BIN", raising=False)
    monkeypatch.setattr(worktrunk, "binary_path", lambda: "wt")
    real_run = subprocess.run

    def fake_run(argv, *a, **k):
        if argv and argv[0] == "wt":
            raise FileNotFoundError("wt")
        return real_run(argv, *a, **k)

    monkeypatch.setattr(worktrunk.subprocess, "run", fake_run)
    dest = worktrunk.create(str(repo), "feat/plain-git", "main")
    assert Path(dest).is_dir() and (Path(dest) / "a.txt").read_text() == "hi\n"
    worktrunk.remove(str(repo), dest, force=True)
    assert not Path(dest).exists()

    dest2 = worktrunk.attach(str(repo), "feat/plain-git")
    assert Path(dest2).is_dir()
    worktrunk.remove(str(repo), dest2, force=True)

    # "." resolves to the repo directory's name rather than ""
    monkeypatch.chdir(repo)
    assert Path(worktrunk._git_wt_dest(".", "feat/dot")).parent.name == repo.name


def test_enterprise_ai_env_vars_and_review_controls(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    import ade_basement
    import decide
    import fullsend
    import greenlight
    import harness
    import rewrite_review
    import usage

    monkeypatch.setattr(decide, "HOME", tmp_path)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.corp.internal/anthropic/")
    assert decide.conf()["anthropic_url"] == "https://gateway.corp.internal/anthropic/v1/messages"
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.corp.internal/v1")
    assert decide.conf()["anthropic_url"] == "https://gateway.corp.internal/v1/messages"
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.corp.internal/v1/messages")
    assert decide.conf()["anthropic_url"] == "https://gateway.corp.internal/v1/messages"

    for v in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
              "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "0")
    assert harness.claude_enterprise_auth() is False
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "false")
    assert harness.claude_enterprise_auth() is False

    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setattr(harness, "installed", lambda name: True)
    assert harness.unavailable("claude") is None
    with pytest.raises(usage.Unavailable, match="billed per use"):
        usage.claude(root=tmp_path / "empty-claude")

    monkeypatch.delenv("CLAUDE_CODE_USE_BEDROCK", raising=False)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "corp-token")
    assert harness.unavailable("claude") is None
    with pytest.raises(usage.Unavailable, match="billed per use"):
        usage.claude(root=tmp_path / "empty-claude")

    # Real config.json path (no mocking fullsend.conf)
    monkeypatch.setattr(fullsend, "STATE", tmp_path)
    (tmp_path / "config.json").write_text(json.dumps({"full_send": {"allow_same_harness_review": True}}))
    monkeypatch.setattr(fullsend, "is_member", lambda row: True)
    monkeypatch.setattr(fullsend, "route", lambda: ("claude", "claude-opus-5-5", "high"))
    assert fullsend.verifier_candidates({}, [("claude", "claude-opus-5-5", None)]) == [("claude", "claude-opus-5-5", None)]

    # rewrite_review handles allow_same_harness_review fallback and non-dict full_send safely
    monkeypatch.setattr(rewrite_review, "_binding", lambda r, h, t: {"builder": "claude", "repo": "r", "head": h, "target": t, "key": "k"})
    monkeypatch.setattr(rewrite_review, "_prompt", lambda p, b: "check")
    monkeypatch.setattr(rewrite_review, "_file", lambda b: tmp_path / "receipt.json")
    monkeypatch.setattr(rewrite_review, "_key", lambda create=False: b"secret")
    asks = []

    def fake_ask(prompt, **kw):
        asks.append(kw.get("exclude"))
        if kw.get("exclude"):
            return ""
        kw["timing"]["harness"] = "claude"
        return json.dumps({"approve": True, "findings": ""})

    monkeypatch.setattr(rewrite_review.harness, "ask", fake_ask)
    monkeypatch.setitem(greenlight.CONFIG, "full_send", {"allow_same_harness_review": True})
    assert rewrite_review.review({"path": str(tmp_path)}, "abc", "main") is True
    assert asks == [("claude",), None]
    # the push gate takes the receipt that review wrote, for as long as the setting is on
    head = "a" * 40
    assert rewrite_review.review({"path": str(tmp_path)}, head, "main") is True
    assert rewrite_review.matches({}, head, "main")
    saved = (tmp_path / "config.json").read_text()
    (tmp_path / "config.json").write_text("{}")
    assert not rewrite_review.matches({}, head, "main")
    (tmp_path / "config.json").write_text(saved)
    monkeypatch.setitem(greenlight.CONFIG, "full_send", "not-a-dict")
    assert rewrite_review.review({"path": str(tmp_path)}, "abc", "main") is None

    # Non-POSIX shell spawn passes ["/bin/sh", "-c", ...] directly to tmux so fish/nu never parses POSIX quoting
    tmux_calls = []
    monkeypatch.setenv("SHELL", "/usr/local/bin/fish")
    monkeypatch.setattr(ade_basement, "tmux", lambda *a, **k: tmux_calls.append(a))
    wt_dir = tmp_path / "it's-a-wt"
    wt_dir.mkdir()
    ade_basement._spawn("mc-fish", str(wt_dir), "claude", ["claude", "--print"], respawn=True)
    assert "/bin/sh" in tmux_calls[-1] and "-c" in tmux_calls[-1]
    sh_idx = tmux_calls[-1].index("/bin/sh")
    assert tmux_calls[-1][sh_idx + 1] == "-c"
    assert "/bin/sh -lc" in tmux_calls[-1][sh_idx + 2]


def test_every_forge_command_names_the_self_hosted_server(monkeypatch):
    """Callers pass a bare project; `run` adds the server, or gh and glab ask github.com and gitlab.com."""
    import greenlight

    monkeypatch.setattr(greenlight, "CONFIG", {**greenlight.CONFIG, "forges": {"git.corp.example": "gitlab", "ghe.corp.example": "github"}})
    monkeypatch.setattr(greenlight, "PROJECT_HOST", {"grp/sub/app": "git.corp.example", "team/web": "ghe.corp.example", "acme/oss": ""})
    seen = []
    monkeypatch.setattr(greenlight._proc, "run_with_retries", lambda cmd, **_kw: seen.append(cmd) or "")
    for cmd, want in (
        (["gh", "pr", "diff", "7", "-R", "team/web"], ["gh", "pr", "diff", "7", "-R", "ghe.corp.example/team/web"]),
        (["glab", "ci", "retry", "9", "-R", "grp/sub/app"], ["glab", "ci", "retry", "9", "-R", "git.corp.example/grp/sub/app"]),
        (["gh", "api", "repos/team/web/pulls/7"], ["gh", "api", "--hostname", "ghe.corp.example", "repos/team/web/pulls/7"]),
        (["glab", "api", "-X", "PUT", "projects/grp%2Fsub%2Fapp?x=1"],
         ["glab", "api", "--hostname", "git.corp.example", "-X", "PUT", "projects/grp%2Fsub%2Fapp?x=1"]),
    ):
        greenlight.run(cmd)
        assert seen.pop() == want
        greenlight.run(want)
        assert seen.pop() == want, "naming it twice changes nothing"
    for cmd in (["gh", "pr", "view", "1", "-R", "acme/oss"], ["gh", "api", "user"], ["git", "log", "-R", "team/web"], ["gh", "pr", "list", "-R"]):
        greenlight.run(cmd)
        assert seen.pop() == cmd


def test_opening_a_pr_names_the_self_hosted_server(tmp_path, monkeypatch):
    """`--repo org/svc` alone would open the PR on github.com / gitlab.com."""
    import audit
    import greenlight

    monkeypatch.setitem(greenlight.CONFIG, "forges", {"gitlab.corp.com": "gitlab", "github.corp.com": "github"})
    monkeypatch.setattr(greenlight, "PROJECT_HOST", {"org/svc": "github.corp.com", "team/app": "gitlab.corp.com", "octo/hub": ""})
    ran = []
    monkeypatch.setattr(greenlight._proc, "run_with_retries", lambda cmd, **kw: (ran.append(cmd), "")[1])
    for project, forge in (("org/svc", "github"), ("team/app", "gitlab"), ("octo/hub", "github")):
        assert audit.create_draft_pr(tmp_path, project, forge, "feat", "main", "T", "B") == 0
    assert [c[c.index("--repo") + 1] for c in ran] == ["github.corp.com/org/svc", "gitlab.corp.com/team/app", "octo/hub"]


def test_graphql_lookups_ask_the_self_hosted_server(monkeypatch):
    import dash
    import fullsend
    import greenlight

    monkeypatch.setitem(greenlight.CONFIG, "forges", {"github.corp.com": "github"})
    monkeypatch.setattr(greenlight, "PROJECT_HOST", {"org/svc": "github.corp.com", "octo/hub": ""})
    monkeypatch.setattr(greenlight, "gh_branch_rules", lambda *a: [])
    monkeypatch.setattr(greenlight, "gl", lambda *a: [])
    ran = []
    repo = {"defaultBranchRef": {"name": "main"}}
    monkeypatch.setattr(greenlight, "gh", lambda *a: (ran.append(a), {"data": {"repository": repo, "q0": {"nodes": []}, "q1": {"nodes": []}}})[1])
    for project in ("org/svc", "octo/hub"):
        fullsend._github_integration_policy(project, "main")
        dash.forge(project)
    assert [a[1:3] for a in ran] == [("--hostname", "github.corp.com")] * 2 + [("graphql", "-f")] * 2


def test_whoami_uses_configured_self_hosted_forges_and_falls_back(tmp_path, monkeypatch):
    """Self-hosted GitLab/GHE in config.json `forges` pass `--hostname` in whoami(), with clean fallback to defaults."""
    import json
    import os

    import greenlight

    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(greenlight, "STATE", state)
    for var in ("GH_HOST", "GITLAB_HOST", "GITLAB_URI", "GL_HOST"):
        monkeypatch.delenv(var, raising=False)

    # 1. Self-hosted GitLab via stub glab binary (only succeeds with --hostname git.example.com)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    glab_stub = bin_dir / "glab"
    glab_stub.write_text(
        '#!/bin/sh\n'
        'if [ "$1" = "api" ] && [ "$2" = "--hostname" ] && [ "$3" = "git.example.com" ] && [ "$4" = "user" ]; then\n'
        '  echo \'{"username":"alice"}\'\n'
        '  exit 0\n'
        'fi\n'
        'echo "HTTP 401 Unauthorized" >&2\n'
        'exit 1\n'
    )
    glab_stub.chmod(0o755)
    gh_stub = bin_dir / "gh"
    gh_stub.write_text(
        '#!/bin/sh\n'
        'if [ "$1" = "api" ] && [ "$2" = "--hostname" ] && [ "$3" = "ghe.example.com" ] && [ "$4" = "user" ]; then\n'
        '  echo \'{"login":"bob"}\'\n'
        '  exit 0\n'
        'fi\n'
        'echo "To get started with GitHub CLI, please run: gh auth login" >&2\n'
        'exit 4\n'
    )
    gh_stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("GREENLIGHT_GLAB_HTTP", "0")

    monkeypatch.setitem(greenlight.CONFIG, "forges", {"git.example.com": "gitlab"})
    assert greenlight.whoami() == "alice"
    assert json.loads((state / "me.json").read_text()) == {"me": "alice"}

    # 2. Self-hosted GitHub Enterprise via stub gh binary (only succeeds with --hostname ghe.example.com)
    (state / "me.json").unlink()
    monkeypatch.setitem(greenlight.CONFIG, "forges", {"ghe.example.com": "github"})
    assert greenlight.whoami() == "bob"
    assert json.loads((state / "me.json").read_text()) == {"me": "bob"}

    # 3. Falls back cleanly when configured self-hosted server fails and default host works
    (state / "me.json").unlink()
    monkeypatch.setitem(greenlight.CONFIG, "forges", {"down.example.com": "gitlab", "-bad": "gitlab"})
    seen: list[list[str]] = []

    def fake_run(cmd, **_kw):
        seen.append(list(cmd))
        if cmd == ["glab", "api", "user"]:
            return json.dumps({"username": "public-gl"})
        raise greenlight._cmd_error("auth failed", tool="glab", msg_class="auth")

    monkeypatch.setattr(greenlight, "run", fake_run)
    assert greenlight.whoami() == "public-gl"
    assert seen == [
        ["glab", "api", "--hostname", "down.example.com", "user"],
        ["glab", "api", "user"],
    ]

    # 4. Malformed (non-dict) and blank/non-string username replies are skipped cleanly
    (state / "me.json").unlink()
    monkeypatch.setitem(greenlight.CONFIG, "forges", {"odd1.example.com": "gitlab", "odd2.example.com": "gitlab"})
    replies = iter([
        "[]",
        json.dumps({"username": "   "}),
        json.dumps({"username": 123}),
        json.dumps({"login": " trimmed-gh "}),
    ])
    monkeypatch.setattr(greenlight, "run", lambda _cmd, **_kw: next(replies))
    assert greenlight.whoami() == "trimmed-gh"
    assert json.loads((state / "me.json").read_text()) == {"me": "trimmed-gh"}

    # 5. Earlier rate-limit failure is preserved across subsequent non-429 failures so cache stays short-lived (`until`)
    (state / "me.json").unlink()
    monkeypatch.setitem(greenlight.CONFIG, "forges", {"rl.example.com": "gitlab"})

    def fake_rl_then_auth(cmd, **_kw):
        if cmd == ["glab", "api", "--hostname", "rl.example.com", "user"]:
            raise greenlight._cmd_error("rate limited", tool="glab", msg_class="rate_limit")
        if cmd == ["glab", "api", "user"]:
            raise greenlight._cmd_error("auth failed", tool="glab", msg_class="auth")
        return json.dumps({"login": "fallback-gh"})

    monkeypatch.setattr(greenlight, "run", fake_rl_then_auth)
    assert greenlight.whoami() == "fallback-gh"
    cached = json.loads((state / "me.json").read_text())
    assert cached["me"] == "fallback-gh" and "until" in cached


def test_scan_failure_and_outage_hints_use_self_hosted_hostname(monkeypatch):
    """Auth/SSO failure hints name the configured server host rather than hardcoded gitlab.com / github.com."""
    import greenlight

    for var in ("GH_HOST", "GITLAB_HOST", "GITLAB_URI", "GL_HOST"):
        monkeypatch.delenv(var, raising=False)

    # Direct host on _cmd_error
    gl_err = greenlight._cmd_error("glab api: invalid_grant", tool="glab", msg_class="auth", host="git.example.com")
    assert greenlight.scan_failure(gl_err)["fix"] == "run glab auth login --hostname git.example.com, then ↻"

    gh_err = greenlight._cmd_error("gh api: not logged in", tool="gh", msg_class="auth", host="ghe.example.com")
    assert greenlight.scan_failure(gh_err)["fix"] == "run gh auth login --hostname ghe.example.com, then ↻"

    gh_sso = greenlight._cmd_error("gh api: SAML enforcement", tool="gh", msg_class="sso", host="ghe.example.com")
    assert greenlight.scan_failure(gh_sso)["fix"] == (
        "open ghe.example.com/orgs/<your organization>/sso, run gh auth login --hostname ghe.example.com, then ↻"
    )

    # Plain RuntimeError fallback extracts self-hosted host from argv head and resists flag spoofing
    raw_gl = RuntimeError("glab api --hostname git.example.com user: HTTP 401 Unauthorized")
    assert greenlight.scan_failure(raw_gl)["fix"] == "run glab auth login --hostname git.example.com, then ↻"
    raw_url = RuntimeError("gh pr list -R https://ghe.example.com/org/repo: not logged in")
    assert greenlight.scan_failure(raw_url)["fix"] == "run gh auth login --hostname ghe.example.com, then ↻"
    raw_spoof = RuntimeError("gh pr create -R org/repo --body --hostname evil.example: not logged in")
    assert greenlight.scan_failure(raw_spoof)["fix"] == "run gh auth login, then ↻"

    # Default/public and untrusted hosts fall back to the safe defaults
    gh_pub = greenlight._cmd_error("gh api: not logged in", tool="gh", msg_class="auth", host="github.com")
    assert greenlight.scan_failure(gh_pub)["fix"] == "run gh auth login, then ↻"

    bad_host = greenlight._cmd_error("glab api: invalid_grant", tool="glab", msg_class="auth", host="git.example.com; rm -rf /")
    assert greenlight.scan_failure(bad_host)["fix"] == "run glab auth login --hostname gitlab.com, then ↻"

    # End-to-end greenlight.run() attaches _gl_host on auth failures for self-hosted GitLab & GHE
    monkeypatch.setitem(greenlight.CONFIG, "forges", {
        "git.example.com": "gitlab",
        "git2.example.com": "gitlab",
        "ghe.example.com": "github",
    })
    monkeypatch.setattr(greenlight, "PROJECT_HOST", {
        "team/app": "git.example.com",
        "team2/app": "git2.example.com",
        "pub/app": "",
        "org/svc": "ghe.example.com",
    })
    monkeypatch.setenv("GREENLIGHT_GLAB_HTTP", "0")

    monkeypatch.setattr(
        greenlight.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, "", 'Oauth2: "invalid_grant"'),
    )
    with pytest.raises(RuntimeError) as gl_exc:
        greenlight.run(["glab", "api", "projects/team%2Fapp/merge_requests"])
    assert getattr(gl_exc.value, "_gl_host", None) == "git.example.com"
    assert greenlight.scan_failure(gl_exc.value)["fix"] == "run glab auth login --hostname git.example.com, then ↻"

    # Dotted GitLab namespace on gitlab.com is not mistaken for a self-hosted server
    with pytest.raises(RuntimeError) as ns_exc:
        greenlight.run(["glab", "mr", "list", "-R", "acme.dev/team/repo"])
    assert getattr(ns_exc.value, "_gl_host", None) is None
    assert greenlight.scan_failure(ns_exc.value)["fix"] == "run glab auth login --hostname gitlab.com, then ↻"

    monkeypatch.setattr(
        greenlight.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 4, "", "To get started with GitHub CLI, please run: gh auth login"),
    )
    with pytest.raises(RuntimeError) as gh_exc:
        greenlight.run(["gh", "pr", "list", "-R", "org/svc"])
    assert getattr(gh_exc.value, "_gl_host", None) == "ghe.example.com"
    assert greenlight.scan_failure(gh_exc.value)["fix"] == "run gh auth login --hostname ghe.example.com, then ↻"

    # stale_forge_row SSO action includes --hostname for self-hosted GHE and rejects untrusted hosts
    row = {"id": "w1", "name": "feat", "project": "org/svc", "forge": "github", "agent": {"state": "none"}, "goal": ""}
    stale = greenlight.stale_forge_row(row, None, "sso")
    assert "open ghe.example.com/orgs/org/sso, then run gh auth login --hostname ghe.example.com" in stale["next"]["action"]

    monkeypatch.setitem(greenlight.PROJECT_HOST, "org/bad", "bad;host")
    bad_stale = greenlight.stale_forge_row({**row, "project": "org/bad"}, None, "sso")
    assert "open github.com/orgs/org/sso, then run gh auth login" in bad_stale["next"]["action"]

    # _sync_forge_outage_pings: single host, mixed-class (filters to cls), and multi-host self-hosted auth
    sent: list[str] = []
    monkeypatch.setattr(greenlight, "pinged", dict)
    monkeypatch.setattr(greenlight, "_sync_open_outage", lambda key, cls, open_pings, hosts=(), **_kw: ("ask", list(hosts), []))
    monkeypatch.setattr(greenlight, "ping", lambda text, **_kw: sent.append(text))
    greenlight._sync_forge_outage_pings(
        [("gitlab", "team/app"), ("github", "org/svc")],
        {("gitlab", "team/app"): "auth", ("github", "org/svc"): "auth"},
    )
    assert any("glab auth login --hostname git.example.com" in t for t in sent), sent
    assert any("gh auth login --hostname ghe.example.com" in t for t in sent), sent

    # Mixed failure classes: auth on git.example.com + not_found on gitlab.com -> only git.example.com named
    sent.clear()
    greenlight._sync_forge_outage_pings(
        [("gitlab", "team/app"), ("gitlab", "pub/app")],
        {("gitlab", "team/app"): "auth", ("gitlab", "pub/app"): "not_found"},
    )
    assert any("glab auth login --hostname git.example.com" in t for t in sent), sent

    # Multiple self-hosted GitLab hosts both failing with auth -> list both, never misdirect to gitlab.com
    sent.clear()
    greenlight._sync_forge_outage_pings(
        [("gitlab", "team/app"), ("gitlab", "team2/app")],
        {("gitlab", "team/app"): "auth", ("gitlab", "team2/app"): "auth"},
    )
    assert any("git.example.com, git2.example.com" in t and "gitlab.com" not in t for t in sent), sent


def _make_auth_outage_env(tmp_path, monkeypatch, initial):
    """Real list_projects + decisions + outbox harness with two self-hosted GitLab servers."""
    import json

    import decisions
    import greenlight

    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    monkeypatch.setattr(greenlight, "_OUTBOX_CACHE", None)
    monkeypatch.setattr(greenlight, "CONFIG", {
        "forges": {"git-a.example.com": "gitlab", "git-b.example.com": "gitlab"},
    })
    monkeypatch.setattr(greenlight, "PROJECT_HOST", {
        "team/a": "git-a.example.com",
        "team/b": "git-b.example.com",
    })
    monkeypatch.setenv("GREENLIGHT_GLAB_HTTP", "0")

    pairs = [("gitlab", "team/a"), ("gitlab", "team/b")]
    responses = dict(initial)

    def fake_run(cmd, **_kw):
        host = cmd[cmd.index("--hostname") + 1] if "--hostname" in cmd else "gitlab.com"
        code = responses[host]
        if code == 200:
            return subprocess.CompletedProcess(cmd, 0, "[]", "")
        if code == 401:
            return subprocess.CompletedProcess(cmd, 1, "", 'Oauth2: "invalid_grant"')
        return subprocess.CompletedProcess(cmd, 1, "", "404 Project Not Found")

    monkeypatch.setattr(greenlight.subprocess, "run", fake_run)

    def scan_fail():
        with pytest.raises(RuntimeError) as exc:
            greenlight.list_projects(pairs, notify=True)
        greenlight.scan_failed(exc.value)
        return json.loads((tmp_path / "scan_error.json").read_text())

    def open_outages():
        return [r for r in decisions.load() if decisions.is_open(r) and r.get("key") == "@gitlab-down"]

    def outbox_asks():
        return [e for e in greenlight.outbox_events() if e.get("key") == "@gitlab-down" and e.get("text")]

    return greenlight, decisions, pairs, responses, scan_fail, open_outages, outbox_asks


def test_self_hosted_auth_outage_refreshes_on_host_change_and_dedupes(tmp_path, monkeypatch):
    """Same-class auth outages refresh open decisions/outbox/scan_error when failing hosts change and dedupe unchanged sets."""
    greenlight, decisions, pairs, responses, scan_fail, open_outages, outbox_asks = _make_auth_outage_env(
        tmp_path, monkeypatch, {"git-a.example.com": 401, "git-b.example.com": 404},
    )

    # 1. A=401, B=404 -> opens naming git-a.example.com; repeat unchanged -> deduped
    err1 = scan_fail()
    assert err1["fix"] == "run glab auth login --hostname git-a.example.com, then ↻"
    o1 = open_outages()
    assert len(o1) == 1 and o1[0]["outage_hosts"] == ["git-a.example.com"]
    assert "git-a.example.com" in o1[0]["question"] and "git-b.example.com" not in o1[0]["question"]
    assert len(outbox_asks()) == 1 and "git-a.example.com" in outbox_asks()[-1]["text"]

    scan_fail()
    assert [r["id"] for r in open_outages()] == [o1[0]["id"]] and len(outbox_asks()) == 1

    # 2. Swapped (A=404, B=401) -> supersedes old decision and refreshes outbox/scan_error to git-b; repeat -> deduped
    responses.update({"git-a.example.com": 404, "git-b.example.com": 401})
    err2 = scan_fail()
    assert err2["fix"] == "run glab auth login --hostname git-b.example.com, then ↻"
    o2 = open_outages()
    assert len(o2) == 1 and o2[0]["id"] != o1[0]["id"] and o2[0]["outage_hosts"] == ["git-b.example.com"]
    assert "git-b.example.com" in o2[0]["question"] and "git-a.example.com" not in o2[0]["question"]
    assert next(r for r in decisions.load() if r["id"] == o1[0]["id"]).get("closed") == "superseded"
    assert len(outbox_asks()) == 2 and "git-b.example.com" in outbox_asks()[-1]["text"]
    assert outbox_asks()[-1]["delivery"] == "banner"

    scan_fail()
    assert [r["id"] for r in open_outages()] == [o2[0]["id"]] and len(outbox_asks()) == 2

    # 3. Both 401 -> refreshes to name both hosts everywhere; repeat -> deduped
    responses.update({"git-a.example.com": 401, "git-b.example.com": 401})
    err3 = scan_fail()
    assert err3["fix"] == "run glab auth login --hostname <host> (git-a.example.com, git-b.example.com), then ↻"
    o3 = open_outages()
    assert len(o3) == 1 and o3[0]["outage_hosts"] == ["git-a.example.com", "git-b.example.com"]
    assert "git-a.example.com, git-b.example.com" in o3[0]["question"]
    assert len(outbox_asks()) == 3 and "git-a.example.com, git-b.example.com" in outbox_asks()[-1]["text"]

    scan_fail()
    assert [r["id"] for r in open_outages()] == [o3[0]["id"]] and len(outbox_asks()) == 3

    # 4. Shrink back to B=401 only -> refreshes open decision to stop naming A; recovery resolves
    responses.update({"git-a.example.com": 404, "git-b.example.com": 401})
    scan_fail()
    o4 = open_outages()
    assert len(o4) == 1 and o4[0]["outage_hosts"] == ["git-b.example.com"]
    assert "git-b.example.com" in o4[0]["question"] and "git-a.example.com" not in o4[0]["question"]
    assert len(outbox_asks()) == 4

    responses.update({"git-a.example.com": 200, "git-b.example.com": 200})
    greenlight.list_projects(pairs, notify=True)
    assert open_outages() == [] and "@gitlab-down" not in greenlight.pinged()


def test_self_hosted_auth_outage_preserves_ignored_hosts_until_recovery(tmp_path, monkeypatch):
    """Ignored auth hosts stay suppressed across expand/shrink transitions until the forge recovers."""
    greenlight, decisions, pairs, responses, scan_fail, open_outages, outbox_asks = _make_auth_outage_env(
        tmp_path, monkeypatch, {"git-a.example.com": 404, "git-b.example.com": 401},
    )

    # Ignore B=401 -> stays quiet on repeat
    scan_fail()
    b_id = open_outages()[0]["id"]
    decisions.land(lambda recs: (next(r for r in recs if r["id"] == b_id), "Ignore for now"), "inbox")
    assert open_outages() == []
    scan_fail()
    assert open_outages() == [] and len(outbox_asks()) == 1

    # Expand to A=401, B=401 -> scan_error names both, but decision/outbox ask ONLY about unignored A
    responses.update({"git-a.example.com": 401, "git-b.example.com": 401})
    err_both = scan_fail()
    assert err_both["fix"] == "run glab auth login --hostname <host> (git-a.example.com, git-b.example.com), then ↻"
    o_a = open_outages()
    assert len(o_a) == 1 and o_a[0]["outage_hosts"] == ["git-a.example.com"]
    assert o_a[0]["outage_ignored"] == ["git-b.example.com"]
    assert "git-a.example.com" in o_a[0]["question"] and "git-b.example.com" not in o_a[0]["question"]
    assert len(outbox_asks()) == 2

    # Shrink back to B=401 only (A=404) -> resolves A's open card quietly without reopening ignored B
    responses.update({"git-a.example.com": 404, "git-b.example.com": 401})
    err_b = scan_fail()
    assert err_b["fix"] == "run glab auth login --hostname git-b.example.com, then ↻"
    assert open_outages() == [] and "@gitlab-down" in greenlight.pinged()
    assert len(outbox_asks()) == 2
    assert any(e.get("resolve") == "@gitlab-down" for e in greenlight.outbox_events())
    scan_fail()  # repeat B=401 -> still silent
    assert open_outages() == [] and len(outbox_asks()) == 2

    # A fails 401 again during the same outage -> A was resolved (not user-ignored), so A asks again
    responses.update({"git-a.example.com": 401, "git-b.example.com": 401})
    scan_fail()
    o_a2 = open_outages()
    assert len(o_a2) == 1 and o_a2[0]["outage_hosts"] == ["git-a.example.com"]
    assert o_a2[0]["outage_ignored"] == ["git-b.example.com"]
    assert len(outbox_asks()) == 3

    # Answering "Fixed it — rescan" on A does NOT add A to outage_ignored; a still-failing rescan re-asks A once then dedupes
    decisions.land(lambda recs: (next(r for r in recs if r["id"] == o_a2[0]["id"]), "Fixed it — rescan"), "inbox")
    assert open_outages() == []
    scan_fail()
    o_a3 = open_outages()
    assert len(o_a3) == 1 and o_a3[0]["id"] != o_a2[0]["id"] and o_a3[0]["outage_hosts"] == ["git-a.example.com"]
    assert o_a3[0]["outage_ignored"] == ["git-b.example.com"]
    assert len(outbox_asks()) == 4
    scan_fail()  # unchanged while open -> deduped (no loop)
    assert [r["id"] for r in open_outages()] == [o_a3[0]["id"]] and len(outbox_asks()) == 4

    # Dismissing A via inbox (closed="dismissed") DOES suppress A alongside B
    assert decisions.dismiss(o_a3[0]["question"], key="@gitlab-down", decision_id=o_a3[0]["id"]) is not None
    assert open_outages() == []
    scan_fail()
    assert open_outages() == [] and len(outbox_asks()) == 4

    # Full recovery resets ignored state so a new outage for B asks again
    responses.update({"git-a.example.com": 200, "git-b.example.com": 200})
    greenlight.list_projects(pairs, notify=True)
    assert open_outages() == [] and "@gitlab-down" not in greenlight.pinged()

    responses.update({"git-a.example.com": 404, "git-b.example.com": 401})
    scan_fail()
    o_b2 = open_outages()
    assert len(o_b2) == 1 and o_b2[0]["outage_hosts"] == ["git-b.example.com"]
    assert "outage_ignored" not in o_b2[0]
    assert len(outbox_asks()) == 5

    # "Fixed it — rescan" on B followed by expansion to A+B asks about BOTH hosts (B was not poisoned into ignored)
    decisions.land(lambda recs: (next(r for r in recs if r["id"] == o_b2[0]["id"]), "Fixed it — rescan"), "inbox")
    responses.update({"git-a.example.com": 401, "git-b.example.com": 401})
    scan_fail()
    o_both = open_outages()
    assert len(o_both) == 1 and o_both[0]["outage_hosts"] == ["git-a.example.com", "git-b.example.com"]
    assert "outage_ignored" not in o_both[0]
    assert len(outbox_asks()) == 6


def test_self_hosted_auth_outage_legacy_records_without_outage_hosts(tmp_path, monkeypatch):
    """Pre-upgrade open auth outage records backfill quietly if wording matches, refresh if stale, and respect closed dismissals."""
    _greenlight, decisions, _pairs, _responses, scan_fail, open_outages, outbox_asks = _make_auth_outage_env(
        tmp_path, monkeypatch, {"git-a.example.com": 401, "git-b.example.com": 404},
    )

    scan_fail()
    rec_id = open_outages()[0]["id"]
    assert len(outbox_asks()) == 1

    # Matching legacy open record -> backfills outage_hosts in place with no extra outbox event
    with decisions.book() as live:
        for r in live:
            if r["id"] == rec_id:
                r.pop("outage_hosts", None)
    scan_fail()
    o1 = open_outages()
    assert len(o1) == 1 and o1[0]["id"] == rec_id and o1[0]["outage_hosts"] == ["git-a.example.com"]
    assert len(outbox_asks()) == 1

    # Stale legacy open record naming gitlab.com -> refreshes to git-a.example.com
    with decisions.book() as live:
        for r in live:
            if r["id"] == rec_id:
                r.pop("outage_hosts", None)
                r["question"] = "GitLab sign-in needed: run glab auth login --hostname gitlab.com, then ↻."
    scan_fail()
    o2 = open_outages()
    assert len(o2) == 1 and o2[0]["id"] != rec_id and o2[0]["outage_hosts"] == ["git-a.example.com"]
    assert len(outbox_asks()) == 2

    # Legacy closed record (no outage_hosts) stays dismissed
    decisions.land(lambda recs: (next(r for r in recs if r["id"] == o2[0]["id"]), "Ignore for now"), "inbox")
    with decisions.book() as live:
        for r in live:
            if r["id"] == o2[0]["id"]:
                r.pop("outage_hosts", None)
    scan_fail()
    assert open_outages() == [] and len(outbox_asks()) == 2


def test_self_hosted_auth_outage_refresh_revalidates_concurrent_ignore(tmp_path, monkeypatch):
    """An ignore or dismiss landing between reading the open outage and publishing its replacement is never lost."""
    _greenlight, decisions, _pairs, responses, scan_fail, open_outages, outbox_asks = _make_auth_outage_env(
        tmp_path, monkeypatch, {"git-a.example.com": 401, "git-b.example.com": 404},
    )

    # Open d1 for A=401
    scan_fail()
    d1 = open_outages()[0]
    assert len(outbox_asks()) == 1

    # Expand to A=401, B=401, but inject user "Ignore for now" on d1 right before the replacement commits under book()
    real_asked = decisions.asked
    calls: list[str | None] = []

    def racing_ignore(*args, **kwargs):
        if not calls:
            decisions.land(lambda recs: (next(r for r in recs if r["id"] == d1["id"]), "Ignore for now"), "inbox")
        rid = real_asked(*args, **kwargs)
        calls.append(rid)
        return rid

    monkeypatch.setattr(decisions, "asked", racing_ignore)
    responses.update({"git-a.example.com": 401, "git-b.example.com": 401})
    scan_fail()

    # First attempt aborted (returned None, wrote no A+B outbox); retry saw d1 ignored and asked ONLY about B
    assert len(calls) == 2 and calls[0] is None and calls[1] is not None
    o2 = open_outages()
    assert len(o2) == 1 and o2[0]["outage_hosts"] == ["git-b.example.com"]
    assert o2[0]["outage_ignored"] == ["git-a.example.com"]
    assert "git-b.example.com" in o2[0]["question"] and "git-a.example.com" not in o2[0]["question"]
    assert len(outbox_asks()) == 2 and "git-a.example.com" not in outbox_asks()[-1]["text"]

    # Same race with inbox dismiss on d2 while expanding to a third host C=401 -> dismiss preserved for B, only C asked
    monkeypatch.setattr(decisions, "asked", real_asked)
    d2 = o2[0]
    monkeypatch.setitem(_greenlight.CONFIG["forges"], "git-c.example.com", "gitlab")
    monkeypatch.setitem(_greenlight.PROJECT_HOST, "team/c", "git-c.example.com")
    _pairs.append(("gitlab", "team/c"))
    responses.update({"git-a.example.com": 404, "git-b.example.com": 401, "git-c.example.com": 401})
    calls2: list[str | None] = []

    def racing_dismiss(*args, **kwargs):
        if not calls2:
            assert decisions.dismiss(d2["question"], key="@gitlab-down", decision_id=d2["id"]) is not None
        rid = real_asked(*args, **kwargs)
        calls2.append(rid)
        return rid

    monkeypatch.setattr(decisions, "asked", racing_dismiss)
    scan_fail()
    assert len(calls2) == 2 and calls2[0] is None and calls2[1] is not None
    o3 = open_outages()
    assert len(o3) == 1 and o3[0]["outage_hosts"] == ["git-c.example.com"]
    assert o3[0]["outage_ignored"] == ["git-a.example.com", "git-b.example.com"]
    assert len(outbox_asks()) == 3 and "git-c.example.com" in outbox_asks()[-1]["text"]
    assert "git-b.example.com" not in outbox_asks()[-1]["text"]

