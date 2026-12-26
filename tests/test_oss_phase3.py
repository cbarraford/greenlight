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
