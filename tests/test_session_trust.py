"""Stdlib-only tests for per-session agent trust (own vs. review/fork worktrees) and trust prompt board reporting."""
import atexit
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

if "pytest" not in sys.modules:
    _boot = tempfile.mkdtemp(prefix="gl-session-trust-")
    os.environ["GREENLIGHT_HOME"] = _boot
    os.environ["CODEX_HOME"] = os.path.join(_boot, "codex")
    os.environ["GREENLIGHT_USAGE"] = "off"
    os.environ["GREENLIGHT_TMUX_SOCKET"] = f"gl-trust-{os.getpid()}"
    os.environ["GREENLIGHT_PEERS"] = ""
    (Path(_boot) / "imported.json").write_text("{}")
    atexit.register(shutil.rmtree, _boot, True)
os.environ.setdefault("GREENLIGHT_ME", "octo")
os.environ.setdefault("GREENLIGHT_ADE", "native")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ade_basement  # noqa: E402
import ade_common  # noqa: E402
import adopt  # noqa: E402
import bughunt  # noqa: E402
import dash  # noqa: E402
import greenlight  # noqa: E402
import harness  # noqa: E402
import last_agent  # noqa: E402
import lifestage  # noqa: E402
import peers  # noqa: E402
import ws_state  # noqa: E402

# Real captured screens from agy 1.5.22 and codex 0.172.0
AGY_REAL_TRUST = """\
Accessing workspace:

/work/widgets.mr-42

Do you trust the contents of this project?

Antigravity CLI requires permission to read, edit, and execute files here.

> Yes, I trust this folder
  No, exit

  ↑/↓ Navigate · enter Confirm
[Gemini 4 Neon ⚡high] ░░░░░░░░░░ 0% | 🖥 Mac | 📁 widgets.mr-42 (mr-42) | ✏️ +0 -0
""".splitlines()

AGY_REAL_TRUST_NO = """\
Accessing workspace:

/work/widgets.mr-42

Do you trust the contents of this project?

Antigravity CLI requires permission to read, edit, and execute files here.

  Yes, I trust this folder
> No, exit

  ↑/↓ Navigate · enter Confirm
[Gemini 4 Neon ⚡high] ░░░░░░░░░░ 0% | 🖥 Mac | 📁 widgets.mr-42 (mr-42) | ✏️ +0 -0
""".splitlines()

CODEX_REAL_TRUST = """\
  Folder access
  /work/widgets.mr-42

  Trust this folder? Codex can read, edit, and run files here, subject to your permission settings. Folder settings
  can run code automatically, even without a model request. Continue only if you trust these files. Your trust
  decision will be saved.

› 1. Trust and continue
  2. Back to Agent Command Center

  enter continue · esc back
""".splitlines()


def _git(cwd: Path, *args: str, check: bool = True) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=check, env=env)
    return p.stdout.strip()


def _init_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "a.txt").write_text("hi\n")
    _git(path, "add", "a.txt")
    _git(path, "commit", "-qm", "init")
    _git(path, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    sha = _git(path, "rev-parse", "HEAD")
    _git(path, "update-ref", "refs/remotes/origin/main", sha)
    return sha


def _make_fake_wt(home: Path) -> Path:
    wt = home / "fake-wt"
    wt.write_text(
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys\n"
        "args = sys.argv[1:]\n"
        "repo = args[args.index('-C') + 1]\n"
        "rest = [a for i, a in enumerate(args) if i not in (args.index('-C'), args.index('-C') + 1)]\n"
        "while rest and rest[0] == '--config-set':\n"
        "    rest = rest[2:]\n"
        "sub, rest = rest[0], rest[1:]\n"
        "if sub == 'switch':\n"
        "    base = rest[rest.index('--base') + 1] if '--base' in rest else 'HEAD'\n"
        "    bi = rest.index('--base') if '--base' in rest else -10\n"
        "    branch = [a for i, a in enumerate(rest) if not a.startswith('-') and i != bi + 1][-1]\n"
        "    dest = os.path.join(os.path.dirname(repo), f'{os.path.basename(repo)}.{branch.replace(\"/\", \"-\")}')\n"
        "    subprocess.run(['git', '-C', repo, 'worktree', 'add', '-q', '-b', branch, dest, base], check=True)\n"
        "    print(json.dumps({'path': dest, 'branch': branch}))\n"
        "elif sub == 'list':\n"
        "    out = subprocess.run(['git', '-C', repo, 'worktree', 'list', '--porcelain'], capture_output=True, text=True, check=True).stdout\n"
        "    items, cur = [], {}\n"
        "    for line in out.splitlines() + ['']:\n"
        "        if line.startswith('worktree '):\n"
        "            cur = {'worktree': {'path': line[9:]}}\n"
        "        elif line.startswith('branch '):\n"
        "            cur['branch'] = line[7:].removeprefix('refs/heads/')\n"
        "        elif not line and cur:\n"
        "            items.append(cur)\n"
        "            cur = {}\n"
        "    print(json.dumps({'schema': 2, 'items': items}))\n"
        "elif sub == 'remove':\n"
        "    target = [x for x in rest if not x.startswith('-')][-1]\n"
        "    subprocess.run(['git', '-C', repo, 'worktree', 'remove', '--force', target], check=True)\n"
    )
    wt.chmod(0o755)
    return wt


class SessionTrustTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gl-trust-case-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        (self.home / "imported.json").write_text("{}")
        self.repo = self.tmp / "widgets"
        self.sha = _init_repo(self.repo)
        self.fake_wt = _make_fake_wt(self.home)
        self.cfg = {"harnesses": {}, "agents": ["agy", "codex", "claude"]}
        self.patches = [
            mock.patch.dict(os.environ, {
                "GREENLIGHT_HOME": str(self.home), "WORKTRUNK_BIN": str(self.fake_wt),
                "CODEX_HOME": str(self.home / "codex"), "GREENLIGHT_USAGE": "off",
                "GREENLIGHT_TMUX_SOCKET": f"gl-trust-{os.getpid()}", "GREENLIGHT_PEERS": "",
            }),
            mock.patch.object(greenlight, "STATE", self.home),
            mock.patch.object(greenlight, "CONFIG", self.cfg),
            mock.patch.object(greenlight, "ME", "octo"),
            mock.patch.object(harness, "CONFIG", self.cfg),
            mock.patch.object(harness, "binary", side_effect=lambda n: n),
            mock.patch.object(ade_common, "GOALS", self.home / "goals.json"),
            mock.patch.object(ade_basement, "HOME", self.home),
            mock.patch.object(ade_basement, "REPOS", self.home / "repos.json"),
            mock.patch.object(ade_basement, "BRIEFS", self.home / "briefs"),
            mock.patch.object(ade_basement, "STARTS", self.home / "work-starts.json"),
            mock.patch.object(adopt, "STATE_FILE", self.home / "adopt.json"),
            mock.patch.object(adopt, "DISMISSED", self.home / "dismissed.json"),
            mock.patch.object(adopt, "LOG", self.home / "log.jsonl"),
            mock.patch.object(adopt, "ME", "octo"),
            mock.patch.object(dash, "DASH", self.home / "dash"),
            mock.patch.object(dash, "MEMORY", self.home / "memory"),
            mock.patch.object(dash, "add_sessions", lambda *a, **kw: None),
            mock.patch.object(lifestage, "STATE", self.home),
            mock.patch.object(lifestage, "CHECKS", self.home / "checks"),
            mock.patch.object(ws_state, "STATE", self.home),
            mock.patch.object(ws_state, "DIR", self.home / "state"),
            mock.patch.object(ws_state, "MEMORY", self.home / "memory"),
            mock.patch.object(last_agent, "HOME", self.home),
            mock.patch.object(last_agent, "FILE", self.home / "last_agent.json"),
            mock.patch.object(peers, "board_lines", return_value=[]),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_own_worktree_gets_session_trust_without_bypass(self) -> None:
        out = ade_basement.create(str(self.repo), "fix-login", "origin/main", "Fix login flow", hooks=False)
        wt = out["worktree"]["path"]
        self.assertTrue(harness.is_own_worktree(wt))

        # Claude has no session-only trust flag; canonical alias ("antigravity") maps to agy
        self.assertEqual(harness.trust("claude", wt), [])
        self.assertEqual(harness.trust("antigravity", wt), harness.trust("agy", wt))
        self.assertEqual(harness.trust("agy", wt, trusted=False), [])

        agy_cmd = harness.interactive("agy", "start", cwd=wt)
        self.assertIn("--mode", agy_cmd)
        self.assertIn("accept-edits", agy_cmd)
        self.assertNotIn("--dangerously-skip-permissions", agy_cmd)
        self.assertIn("--settings", agy_cmd)
        settings = json.loads(agy_cmd[agy_cmd.index("--settings") + 1])
        self.assertIn(os.path.abspath(wt), settings["trustedWorkspaces"])
        self.assertIn(os.path.realpath(wt), settings["trustedWorkspaces"])

        codex_cmd = harness.interactive("codex", "start", cwd=wt)
        self.assertIn("sandbox_mode=workspace-write", codex_cmd)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", codex_cmd)
        proj_arg = next(a for a in codex_cmd if a.startswith("projects={"))
        self.assertIn(json.dumps(os.path.realpath(wt), ensure_ascii=False), proj_arg)
        self.assertIn('trust_level="trusted"', proj_arg)

        # Unregistered worktree: no trust in safe mode, trusted only with bypass=True (unless trusted=False)
        unreg = self.tmp / "widgets.unregistered"
        _git(self.repo, "worktree", "add", "-q", "-b", "unreg-branch", str(unreg), "origin/main")
        self.assertFalse(harness.is_own_worktree(str(unreg)))
        self.assertEqual(harness.trust("agy", str(unreg)), [])
        self.assertEqual(harness.trust("codex", str(unreg)), [])
        self.cfg["harnesses"] = {"agy": {"bypass": True}, "codex": {"bypass": True}}
        self.assertTrue(harness.trust("agy", str(unreg)))
        self.assertTrue(harness.trust("codex", str(unreg)))
        self.assertEqual(harness.trust("agy", str(unreg), trusted=False), [])
        self.cfg["harnesses"] = {}

        # Removing the worktree removes it from the own-worktrees ledger
        with mock.patch.object(ade_basement, "panes", return_value=[]), mock.patch.object(ade_basement, "outside", return_value=None):
            ade_basement.remove(wt, force=True, hooks=False)
        self.assertFalse(harness.is_own_worktree(wt))

    def test_launch_on_own_and_review_worktrees(self) -> None:
        own_wt = ade_basement.create(str(self.repo), "feat-unattended", "main", "Ship feature", hooks=False)["worktree"]["path"]
        review_wt = ade_basement.create(str(self.repo), "mr-42", self.sha, "Review !42: External PR", hooks=False)["worktree"]["path"]
        seen_cmds: list[tuple[str, ...]] = []

        def fake_tmux(*args: str) -> str:
            seen_cmds.append(args)
            return "%1\n" if args and args[0] == "display-message" else ""

        with mock.patch.object(ade_basement, "tmux", side_effect=fake_tmux), mock.patch.object(ade_basement, "outside", return_value=None):
            ade_basement.launch(own_wt, "agy", "implement it")
            new_sess = next(c for c in seen_cmds if c and c[0] == "new-session")
            own_shell = next(a for a in new_sess if "agy" in a)
            self.assertIn("--mode accept-edits", own_shell)
            self.assertIn("trustedWorkspaces", own_shell)
            self.assertNotIn("--dangerously-skip-permissions", own_shell)

            # Review worktree: never passes session trust, even with bypass enabled
            self.cfg["harnesses"] = {"agy": {"bypass": True}, "gemini": {"bypass": True}}
            seen_cmds.clear()
            ade_basement.launch(review_wt, "agy", "review it")
            new_sess = next(c for c in seen_cmds if c and c[0] == "new-session")
            rev_shell = next(a for a in new_sess if "agy" in a)
            self.assertNotIn("--settings", rev_shell)
            self.assertNotIn("trustedWorkspaces", rev_shell)

            seen_cmds.clear()
            ade_basement.launch(review_wt, "gemini", "review it")
            new_sess = next(c for c in seen_cmds if c and c[0] == "new-session")
            gem_shell = next(a for a in new_sess if "gemini" in a)
            self.assertNotIn("--skip-trust", gem_shell)

    def test_persisted_untrusted_verdict_blocks_bypass_for_pr_sha_and_fork(self) -> None:
        # 1. Created from refs/pull/42/head with benign branch name & benign goal -> persisted untrusted
        _git(self.repo, "update-ref", "refs/pull/42/head", self.sha)
        pr_wt = ade_basement.create(str(self.repo), "check-pr", "refs/pull/42/head", "Check PR #42", hooks=False)["worktree"]["path"]
        self.assertFalse(harness.is_own_worktree(pr_wt))
        self.assertTrue(harness.is_untrusted_checkout(pr_wt))

        # 2. Created from bare commit SHA with benign branch name & goal -> persisted untrusted
        sha_wt = ade_basement.create(str(self.repo), "inspect-sha", self.sha, "Inspect commit", hooks=False)["worktree"]["path"]
        self.assertFalse(harness.is_own_worktree(sha_wt))
        self.assertTrue(harness.is_untrusted_checkout(sha_wt))

        # Even with bypass=True and trusted=True, neither checkout is ever auto-trusted
        self.cfg["harnesses"] = {"agy": {"bypass": True}, "codex": {"bypass": True}, "gemini": {"bypass": True}}
        for wt in (pr_wt, sha_wt):
            for agent in ("agy", "codex", "gemini"):
                self.assertEqual(harness.trust(agent, wt), [], (agent, wt))
                self.assertEqual(harness.trust(agent, wt, trusted=True), [], (agent, wt))
            self.assertNotIn("--settings", harness.interactive("agy", "go", cwd=wt))
            self.assertFalse(any(a.startswith("projects={") for a in harness.interactive("codex", "go", cwd=wt)))
            self.assertNotIn("--skip-trust", harness.interactive("gemini", "go", cwd=wt))

        # If remove fails, untrusted mark stays intact; once remove succeeds, mark is cleared
        with mock.patch.object(ade_basement, "outside", return_value=None), \
             mock.patch.object(ade_basement.worktrunk, "remove", side_effect=RuntimeError("dirty")), \
             self.assertRaises(RuntimeError):
            ade_basement.remove(pr_wt, force=False, hooks=False)
        self.assertTrue(harness.is_untrusted_checkout(pr_wt))
        with mock.patch.object(ade_basement, "outside", return_value=None):
            ade_basement.remove(pr_wt, force=True, hooks=False)
        self.assertFalse(harness.is_untrusted_checkout(pr_wt))

    def test_a_project_generator_runs_only_in_a_workspace_of_your_own_code(self) -> None:
        # xcodegen's preGenCommand and tuist's Project.swift are code from the checkout: a fork's never runs by itself
        import ios  # noqa: PLC0415

        _git(self.repo, "update-ref", "refs/pull/42/head", self.sha)
        with mock.patch.object(ios, "is_ios_project", return_value=True), \
             mock.patch.object(ios, "bootstrap_worktree") as boot:
            ade_basement.create(str(self.repo), "check-pr", "refs/pull/42/head", "Check PR #42", hooks=False)
            boot.assert_not_called()
            own = ade_basement.create(str(self.repo), "feat-ios", "main", "Ship feature", hooks=False)["worktree"]["path"]
            boot.assert_called_once_with(own)

    def test_untrusted_verdict_follows_the_branch_into_children_moves_and_failed_writes(self) -> None:
        # A workspace from a fork commit under a plain name is untrusted; a child based on its branch is too, even once
        # the parent workspace is gone (its branch stays), and with bypass off it never gets the own-worktree override
        parent = ade_basement.create(str(self.repo), "external-feature", self.sha, "Try the fork", hooks=False)["worktree"]["path"]
        self.assertTrue(harness.is_untrusted_checkout(parent))
        child = ade_basement.create(str(self.repo), "fix-external", "external-feature", "Fix it", hooks=False)["worktree"]["path"]
        self.assertFalse(harness.is_own_worktree(child))
        self.assertTrue(harness.is_untrusted_checkout(child))
        self.assertEqual(harness.trust("codex", child), [])
        with mock.patch.object(ade_basement, "outside", return_value=None):
            ade_basement.remove(parent, force=True, hooks=False)
        self.assertTrue(harness.is_untrusted_create(str(self.repo), "", name="fix-again", base="external-feature"))
        # A local branch tracking the flagged one (`git branch --track`), or tracking that tracker, keeps the verdict;
        # an upstream cycle ends
        _git(self.repo, "branch", "--track", "followup", "external-feature")
        _git(self.repo, "branch", "--track", "followup2", "followup")
        tracked = ade_basement.create(str(self.repo), "fix-followup", "followup2", "Fix it", hooks=False)["worktree"]["path"]
        self.assertFalse(harness.is_own_worktree(tracked))
        self.assertEqual(harness.trust("codex", tracked), [])
        _git(self.repo, "branch", "loopa", "main")
        _git(self.repo, "branch", "--set-upstream-to=loopa", "main")
        _git(self.repo, "branch", "--set-upstream-to=main", "loopa")
        self.assertFalse(harness.is_untrusted_create(str(self.repo), "", name="fix-loop", base="loopa"))
        _git(self.repo, "branch", "--unset-upstream", "main")

        # A `git worktree move` keeps the verdict (the ledger is keyed by path; the branch isn't), even with bypass on
        moved = str(self.tmp / "moved-child")
        _git(self.repo, "worktree", "move", child, moved)
        harness.mark_own_worktree(ade_basement.create(str(self.repo), "unrelated", "origin/main", "x", hooks=False)["worktree"]["path"])
        self.cfg["harnesses"] = {"codex": {"bypass": True}, "agy": {"bypass": True}}
        self.assertTrue(harness.is_untrusted_checkout(moved))
        self.assertEqual(harness.trust("codex", moved), [])

        # A ledger write that fails while marking untrusted raises (no silent success), and the branch flag written
        # first still overrides the older `own` entry
        self.cfg["harnesses"] = {}
        own = ade_basement.create(str(self.repo), "author-fork", "origin/main", "Mine", hooks=False)["worktree"]["path"]
        self.assertTrue(harness.is_own_worktree(own) and harness.trust("codex", own))
        with mock.patch.object(harness, "_save_worktree_ledger", side_effect=OSError(28, "No space left on device")), \
             self.assertRaises(OSError):
            harness.mark_untrusted_worktree(own)
        self.assertTrue(harness.is_untrusted_checkout(own))
        self.assertEqual(harness.trust("codex", own), [])

    def test_child_of_a_checkout_untrusted_by_its_goal_or_scan_is_untrusted(self) -> None:
        # A colleague's branch checked out plainly (no branch flag) is untrusted by its goal or scanned MR alone; a child
        # cut from that branch is the same code, so it gets no own-worktree session trust either
        origin = self.tmp / "origin.git"
        _git(self.tmp, "init", "-q", "--bare", str(origin))
        _git(self.repo, "remote", "set-url", "origin", str(origin))
        _git(self.repo, "push", "-q", "origin", "main:feature")
        _git(self.repo, "fetch", "-q", "origin")
        parent = str(self.tmp / "widgets.feature")
        _git(self.repo, "worktree", "add", "-q", "--track", "-b", "feature", parent, "origin/feature")
        self.assertFalse(harness.is_untrusted_create(str(self.repo), "", name="fix-feature", base="feature"))
        ade_common.set_goal(parent, "Review !42: Colleague's feature")
        child = ade_basement.create(str(self.repo), "fix-feature", "feature", "Fix the flaky test", hooks=False)["worktree"]["path"]
        self.assertFalse(harness.is_own_worktree(child))
        self.assertEqual(harness.trust("codex", child), [])
        ade_common.set_goal(parent, "")
        (self.home / "last.json").write_text(json.dumps({"rows": [{"path": parent, "branch": "feature", "goal": "",
            "mr": {"iid": 42, "role": "review", "fork": False, "state": "opened"}}]}))
        self.assertTrue(harness.is_untrusted_create(str(self.repo), "", name="fix-again", base="feature"))
        # Removing that checkout keeps its branch, and the verdict goes with the branch
        with mock.patch.object(ade_basement, "outside", return_value=None):
            ade_basement.remove(os.path.realpath(parent), force=True, hooks=False)
        self.assertTrue(harness.is_untrusted_create(str(self.repo), "", name="fix-later", base="feature"))
        # ...but your own workspace whose branch name a fork PR shares (a scan row matched by name) keeps its name clean
        mine = ade_basement.create(str(self.repo), "patch-1", "origin/main", "Mine", hooks=False)["worktree"]["path"]
        (self.home / "last.json").write_text(json.dumps({"rows": [{"path": mine, "branch": "patch-1", "goal": "",
            "mr": {"iid": 7, "role": "review", "fork": True, "state": "opened"}}]}))
        self.assertTrue(harness.is_untrusted_checkout(mine))
        with mock.patch.object(ade_basement, "outside", return_value=None):
            ade_basement.remove(os.path.realpath(mine), force=True, hooks=False)
        (self.home / "last.json").write_text("{}")
        self.assertFalse(harness.is_untrusted_create(str(self.repo), "", name="fix-patch", base="patch-1"))
        # A colleague's branch Greenlight checked out as "own" that the scan then finds is a same-repo review MR (or a
        # fork MR at that very head) keeps the verdict: "own" says how it was made, not whose code it is
        for name, mr in (("colleague", {"role": "review", "fork": False}), ("fork-head", {"role": "review", "fork": True})):
            wt = ade_basement.create(str(self.repo), name, "origin/main", "", hooks=False)["worktree"]["path"]
            mr = {**mr, "iid": 9, "state": "opened", "sha": _git(Path(wt), "rev-parse", "HEAD")}
            (self.home / "last.json").write_text(json.dumps({"rows": [{"path": wt, "branch": name, "goal": "", "mr": mr}]}))
            with mock.patch.object(ade_basement, "outside", return_value=None):
                ade_basement.remove(os.path.realpath(wt), force=True, hooks=False)
            (self.home / "last.json").write_text("{}")
            self.assertTrue(harness.is_untrusted_create(str(self.repo), "", name=f"fix-{name}", base=name), name)
        # ...and so does a review goal set later on one made as your own
        wt = ade_basement.create(str(self.repo), "later-review", "origin/main", "Mine", hooks=False)["worktree"]["path"]
        ade_common.set_goal(wt, "Review !44: theirs")
        with mock.patch.object(ade_basement, "outside", return_value=None):
            ade_basement.remove(os.path.realpath(wt), force=True, hooks=False)
        self.assertTrue(harness.is_untrusted_create(str(self.repo), "", name="fix-later-review", base="later-review"))
        # ...and through a local branch tracking it, its origin twin, or a branch tracking that twin
        _git(self.repo, "branch", "--track", "followup", "feature")
        _git(self.repo, "branch", "--track", "twin", "origin/feature")
        for base in ("followup", "origin/feature", "twin"):
            self.assertTrue(harness.is_untrusted_create(str(self.repo), "", name="fix-" + base.replace("/", "-"), base=base), base)
        self.assertFalse(harness.is_untrusted_create(str(self.repo), "", name="fix-main", base="origin/main"))
        # A fork setup (local main tracks upstream/main) doesn't make origin/main, or a branch tracking it, untrusted:
        # the twin counts only for its own verdict, never for where that local copy points
        _git(self.repo, "push", "-q", "origin", "main")
        _git(self.repo, "remote", "add", "upstream", str(origin))
        _git(self.repo, "fetch", "-q", "upstream")
        _git(self.repo, "branch", "-u", "upstream/main", "main")
        _git(self.repo, "branch", "--track", "fix-up", "origin/main")
        self.assertFalse(harness.is_untrusted_create(str(self.repo), "", name="fix-main", base="origin/main"))
        self.assertFalse(harness.is_untrusted_create(str(self.repo), "", name="fix-up2", base="fix-up"))

    def test_untrusted_create_fails_closed_when_the_branch_flag_cannot_be_written(self) -> None:
        # A concurrent git config writer holds .git/config.lock: the branch flag can't stick, so creating an untrusted
        # workspace fails and takes its worktree and branch back, and nothing based on that name gets session trust
        lock = self.repo / ".git" / "config.lock"
        lock.write_text("")
        with self.assertRaises(OSError):
            ade_basement.create(str(self.repo), "external-feature", self.sha, "Try the fork", hooks=False)
        lock.unlink()
        self.assertEqual(_git(self.repo, "branch", "--list", "external-feature"), "")
        self.assertNotIn("external-feature", _git(self.repo, "worktree", "list"))
        with self.assertRaises(RuntimeError):
            ade_basement.create(str(self.repo), "followup", "external-feature", "Fix it", hooks=False)

        # With the flag already on the branch, a failed rewrite under the lock still reads as flagged: no error
        parent = ade_basement.create(str(self.repo), "external-feature", self.sha, "Try the fork", hooks=False)["worktree"]["path"]
        lock.write_text("")
        harness.mark_untrusted_worktree(parent)
        lock.unlink()
        child = ade_basement.create(str(self.repo), "followup", "external-feature", "Fix it", hooks=False)["worktree"]["path"]
        self.assertTrue(harness.is_untrusted_checkout(child))
        self.assertEqual(harness.trust("codex", child), [])

    def test_author_fork_adoption_under_config_lock_leaves_no_trusted_descendant(self) -> None:
        # Real git and adopt.create with a local upstream origin exposing refs/pull/1/head for an authored fork PR:
        # if .git/config.lock is held before or during Worktrunk's create, no unflagged branch or trusted descendant remains
        origin = self.tmp / "origin.git"
        _git(self.tmp, "init", "-q", "--bare", str(origin))
        _git(self.repo, "remote", "set-url", "origin", str(origin))
        _git(self.repo, "push", "-q", "origin", "main", "main:refs/pull/1/head")
        fork = {"role": "author", "iid": 1, "title": "Fork", "source_branch": "feature-from-fork",
                "repo": {"id": str(self.repo), "path": str(self.repo)}, "forge": "github", "fork": True}
        lock = self.repo / ".git" / "config.lock"

        def leftover_child(name: str) -> str:
            self.assertEqual(_git(self.repo, "branch", "--list", "feature-from-fork").strip(), "feature-from-fork")
            self.assertNotIn("[feature-from-fork]", _git(self.repo, "worktree", "list"))
            out = ade_basement.create(str(self.repo), name, "feature-from-fork", "Fix it", hooks=False)
            return out["worktree"]["path"]

        # 1. Lock held from the start: the branch flag goes on first, so adoption fails before anything is created
        lock.write_text("")
        with self.assertRaises(OSError):
            adopt.create(fork)
        lock.unlink()
        self.assertEqual(_git(self.repo, "branch", "--list", "feature-from-fork"), "")
        self.assertNotIn("feature-from-fork", _git(self.repo, "worktree", "list"))

        # 2. The lock arrives after the flag, inside Worktrunk: a partial create that leaves the branch behind keeps its flag
        locking_wt = self.home / "locking-wt"
        locking_wt.write_text(
            f"#!/bin/sh\nif [ \"$3\" = switch ]; then\n"
            f"  : > '{lock}'\n"
            f"  git -C \"$2\" branch feature-from-fork '{self.sha}'\n"
            f"  git -C \"$2\" config branch.feature-from-fork.description partial\n"
            f"  exit 1\nfi\n"
            f"exec '{self.fake_wt}' \"$@\"\n"
        )
        locking_wt.chmod(0o755)
        with mock.patch.dict(os.environ, {"WORKTRUNK_BIN": str(locking_wt)}), self.assertRaises(RuntimeError):
            adopt.create(fork)
        lock.unlink()
        child = leftover_child("fork-child-2")
        self.assertTrue(harness.is_untrusted_checkout(child))
        self.assertEqual(harness.trust("codex", child), [])
        self.cfg["harnesses"] = {"codex": {"bypass": True}}
        self.assertEqual(harness.trust("codex", child), [])
        self.cfg["harnesses"] = {}

        # 3. A create that fails without making the branch takes its flag back; an existing own branch is untouched
        _git(self.repo, "worktree", "remove", "--force", child)
        _git(self.repo, "branch", "-D", "fork-child-2", "feature-from-fork")
        with mock.patch.object(greenlight, "orca", side_effect=RuntimeError("boom")), self.assertRaises(RuntimeError):
            adopt.create(fork)
        self.assertEqual(_git(self.repo, "config", "--get-regexp", "greenlightUntrusted", check=False), "")
        # A flagged branch adoption clears (an ancestor of the new base) and restores after a failure keeps its flag,
        # even when the lock lands before the create can flag it again
        _git(self.repo, "branch", "feature-from-fork", "main")
        _git(self.repo, "config", "branch.feature-from-fork.greenlightUntrusted", "true")
        with mock.patch.object(harness, "flag_untrusted_branch", side_effect=OSError("locked")), self.assertRaises(OSError):
            adopt.create(fork)
        self.assertEqual(_git(self.repo, "rev-parse", "feature-from-fork"), self.sha)
        self.assertTrue(harness.trust("codex", leftover_child("fork-child-3")) == [])
        _git(self.repo, "branch", "keep-me", "main")
        with self.assertRaises(RuntimeError):
            ade_basement.create(str(self.repo), "keep-me", self.sha, "Try the fork", hooks=False)
        self.assertEqual(_git(self.repo, "rev-parse", "keep-me"), self.sha)
        self.assertEqual(_git(self.repo, "config", "--get", "branch.keep-me.greenlightUntrusted", check=False), "")
        # A flag that was there before the adoption isn't its to take back, though the branch is gone
        _git(self.repo, "branch", "-D", "feature-from-fork")
        _git(self.repo, "config", "branch.feature-from-fork.greenlightUntrusted", "true")
        with mock.patch.object(greenlight, "orca", side_effect=RuntimeError("boom")), self.assertRaises(RuntimeError):
            adopt.create(fork)
        self.assertEqual(_git(self.repo, "config", "--get", "branch.feature-from-fork.greenlightUntrusted"), "true")

    def test_gemini_interactive_skip_trust_gating(self) -> None:
        own_wt = ade_basement.create(str(self.repo), "gem-own", "origin/main", "Own work", hooks=False)["worktree"]["path"]
        rev_wt = ade_basement.create(str(self.repo), "mr-77", self.sha, "Review !77: PR", hooks=False)["worktree"]["path"]
        unreg_wt = self.tmp / "widgets.gem-unreg"
        _git(self.repo, "worktree", "add", "-q", "-b", "gem-unreg", str(unreg_wt), "origin/main")

        # Headless argv() keeps --skip-trust (it won't start otherwise); an interactive launch with no folder named
        # trusts none in safe mode (issue 251): its trust dialog asks, as in any folder Greenlight didn't make
        self.assertIn("--skip-trust", harness.argv("gemini", "hi")[0])
        with self.assertRaisesRegex(ValueError, "cannot enforce"):
            harness.argv("gemini", "hi", tools=False)
        self.assertNotIn("--skip-trust", harness.interactive("gemini", "go"))
        self.assertNotIn("--skip-trust", harness.interactive("gemini", "go", trust_cwd=False))
        self.cfg["harnesses"] = {"gemini": {"bypass": True}}
        self.assertEqual(harness.interactive("gemini", "go").count("--skip-trust"), 1)  # bypass on: as before
        self.assertNotIn("--skip-trust", harness.interactive("gemini", "go", trust_cwd=False))
        self.cfg["harnesses"] = {}

        # Own worktree: single --skip-trust in safe mode; alias gemini-cli works
        own_cmd = harness.interactive("gemini", "go", cwd=own_wt)
        self.assertEqual(own_cmd.count("--skip-trust"), 1)
        self.assertEqual(harness.trust("gemini-cli", own_wt), ["--skip-trust"])

        # Unregistered worktree: no --skip-trust in safe mode, allowed with bypass=True
        self.assertNotIn("--skip-trust", harness.interactive("gemini", "go", cwd=str(unreg_wt)))
        self.cfg["harnesses"] = {"gemini": {"bypass": True}}
        self.assertEqual(harness.interactive("gemini", "go", cwd=str(unreg_wt)).count("--skip-trust"), 1)

        # Review worktree: NEVER passes --skip-trust, even with bypass=True or trust_cwd=True
        self.assertNotIn("--skip-trust", harness.interactive("gemini", "go", cwd=rev_wt))
        self.assertNotIn("--skip-trust", harness.interactive("gemini", "go", cwd=rev_wt, trust_cwd=True))
        self.assertEqual(harness.trust("gemini", rev_wt), [])

    def test_reused_path_with_recycled_inodes_is_not_own(self) -> None:
        # Linux hands a freed inode straight back: a checkout recreated at a removed own worktree's path can match the
        # ledger's dev/ino exactly (forged here, as APFS never recycles them). Its fresh git admin dir has no token.
        reused = Path(ade_basement.create(str(self.repo), "recycled", "origin/main", "Own", hooks=False)["worktree"]["path"])
        self.assertTrue(harness.is_own_worktree(str(reused)))
        _git(self.repo, "worktree", "remove", "--force", str(reused))
        _git(self.repo, "worktree", "add", "-q", "-b", "teammate-recycled", str(reused), "origin/main")
        store, key = self.home / "own_worktrees.json", harness._canonical_path(str(reused))
        ledger = json.loads(store.read_text())
        ledger[key].update(harness._worktree_identity(key))
        store.write_text(json.dumps(ledger))
        self.assertFalse(harness.is_own_worktree(str(reused)))
        self.assertEqual(harness.trust("agy", str(reused)), [])

        # marking it own writes a token it then matches; an entry without one (or with another) fails closed
        harness.mark_own_worktree(str(reused))
        self.assertTrue(harness.is_own_worktree(str(reused)))
        for token in (None, "0" * 32):
            ledger = json.loads(store.read_text())
            ledger[key]["token"] = token
            store.write_text(json.dumps(ledger))
            self.assertFalse(harness.is_own_worktree(str(reused)))

        # the main checkout keeps its token in .git itself; no .git, or a .git file naming no gitdir, is never own
        harness.mark_own_worktree(str(self.repo))
        self.assertTrue(harness.is_own_worktree(str(self.repo)))
        for name, dot in (("plain", None), ("bogus", "not a gitdir line\n")):
            d = self.tmp / name
            d.mkdir()
            if dot is not None:
                (d / ".git").write_text(dot)
            harness.mark_own_worktree(str(d))
            self.assertFalse(harness.is_own_worktree(str(d)))

    def test_symlink_swap_stale_reuse_pruning_and_remove_ordering(self) -> None:
        # 1. Symlink swap: own worktree replaced by symlink to untrusted repo must never be trusted
        own_wt = Path(ade_basement.create(str(self.repo), "swap-me", "origin/main", "Own", hooks=False)["worktree"]["path"])
        other_repo = self.tmp / "untrusted-repo"
        _init_repo(other_repo)
        self.assertTrue(harness.is_own_worktree(str(own_wt)))
        _git(self.repo, "worktree", "remove", "--force", str(own_wt))
        own_wt.symlink_to(other_repo)
        self.assertFalse(harness.is_own_worktree(str(own_wt)))
        self.assertEqual(harness.trust("agy", str(own_wt)), [])
        self.assertEqual(harness.trust("codex", str(own_wt)), [])
        own_wt.unlink()

        # 2. Stale path reuse: external deletion + fresh checkout at the exact same path must not inherit own trust
        reused = Path(ade_basement.create(str(self.repo), "reuse-me", "origin/main", "Own", hooks=False)["worktree"]["path"])
        self.assertTrue(harness.is_own_worktree(str(reused)))
        _git(self.repo, "worktree", "remove", "--force", str(reused))
        _git(self.repo, "worktree", "add", "-q", "-b", "teammate-branch", str(reused), "origin/main")
        self.assertFalse(harness.is_own_worktree(str(reused)))
        self.assertEqual(harness.trust("agy", str(reused)), [])

        # 3. Pruning: missing worktrees are dropped on the next ledger write
        gone = Path(ade_basement.create(str(self.repo), "gone-wt", "origin/main", "Gone", hooks=False)["worktree"]["path"])
        kept = Path(ade_basement.create(str(self.repo), "kept-wt", "origin/main", "Kept", hooks=False)["worktree"]["path"])
        _git(self.repo, "worktree", "remove", "--force", str(gone))
        fresh = Path(ade_basement.create(str(self.repo), "fresh-wt", "origin/main", "Fresh", hooks=False)["worktree"]["path"])
        ledger = json.loads((self.home / "own_worktrees.json").read_text())
        self.assertFalse(any("gone-wt" in k for k in ledger))
        self.assertTrue(harness.is_own_worktree(str(kept)))
        self.assertTrue(harness.is_own_worktree(str(fresh)))

        # 4. Explicit symlinked worktree path (works on both Linux and macOS)
        link_wt = self.tmp / "symlink-to-kept"
        link_wt.symlink_to(kept)
        self.assertTrue(harness.is_own_worktree(str(link_wt)))
        self.assertTrue(harness.trust("agy", str(link_wt)))

        # 5. Removing via symlinked path captures identity before deletion and cleans ledger
        with mock.patch.object(ade_basement, "worktrees", return_value=[{
            "id": str(link_wt), "path": str(link_wt), "repoId": str(self.repo), "isMainWorktree": False,
        }]), mock.patch.object(ade_basement, "outside", return_value=None), \
             mock.patch.object(ade_basement.worktrunk, "remove", side_effect=lambda _r, _p, **_k: _git(self.repo, "worktree", "remove", "--force", str(kept))):
            ade_basement.remove(str(link_wt), force=True, hooks=False)
        self.assertFalse(harness.is_own_worktree(str(kept)))
        ledger_after = json.loads((self.home / "own_worktrees.json").read_text())
        self.assertFalse(any("kept-wt" in k for k in ledger_after))

    def test_subdirectories_symlink_escape_and_case_variants(self) -> None:
        own_wt = Path(ade_basement.create(str(self.repo), "sub-own", "origin/main", "Own", hooks=False)["worktree"]["path"])
        sub = own_wt / "pkg" / "nested"
        sub.mkdir(parents=True)
        self.assertTrue(harness.is_own_worktree(str(sub)))
        self.assertTrue(harness.trust("agy", str(sub)))

        # Symlink inside an own worktree pointing to an external repo must NOT inherit own trust
        ext = self.tmp / "ext-repo"
        _init_repo(ext)
        escape = own_wt / "escape"
        escape.symlink_to(ext)
        self.assertFalse(harness.is_own_worktree(str(escape)))
        self.assertEqual(harness.trust("agy", str(escape)), [])

        # Review/fork worktree whose branch tracks origin: subdirectory must still be untrusted via last.json & goals.json
        fork_wt = self.tmp / "widgets.teammate-feat"
        _git(self.repo, "worktree", "add", "-q", "-b", "teammate-feat", str(fork_wt), "origin/main")
        fork_sub = fork_wt / "src" / "deep"
        fork_sub.mkdir(parents=True)
        self.cfg["harnesses"] = {"agy": {"bypass": True}, "codex": {"bypass": True}}

        (self.home / "last.json").write_text(json.dumps({
            "ts": 1,
            "rows": [{"path": str(fork_wt), "goal": "Check teammate", "mr": {"role": "review", "fork": False}}],
        }))
        self.assertTrue(harness.is_untrusted_checkout(str(fork_sub)))
        self.assertEqual(harness.trust("agy", str(fork_sub)), [])
        self.assertEqual(harness.trust("codex", str(fork_sub)), [])

        # goals.json review goal alone (without last.json) blocks both root and subdirectory
        (self.home / "last.json").unlink()
        ade_common.set_goal(str(fork_wt), "Review #99: external change")
        self.assertTrue(harness.is_untrusted_checkout(str(fork_wt)))
        self.assertTrue(harness.is_untrusted_checkout(str(fork_sub)))
        self.assertEqual(harness.trust("agy", str(fork_sub)), [])

        # Case-insensitive APFS check (active on macOS; skipped gracefully on case-sensitive FS)
        mixed_wt = self.tmp / "GlCaseMixed"
        _git(self.repo, "worktree", "add", "-q", "-b", "case-branch", str(mixed_wt), "origin/main")
        low_wt = Path(str(mixed_wt).lower())
        if low_wt.exists() and os.path.samefile(mixed_wt, low_wt):
            harness.mark_own_worktree(str(mixed_wt))
            self.assertTrue(harness.is_own_worktree(str(low_wt)))
            harness.unmark_own_worktree(str(low_wt))
            self.assertFalse(harness.is_own_worktree(str(mixed_wt)))
            ade_common.set_goal(str(mixed_wt), "Review !55: case test")
            self.assertTrue(harness.is_untrusted_checkout(str(low_wt)))

    def test_adopt_create_fork_and_candidate_flags(self) -> None:
        # 1. author + fork=True persists untrusted mark (blocked even with bypass=True)
        fork_wt = self.tmp / "widgets.author-fork"
        _git(self.repo, "worktree", "add", "-q", "-b", "my-fork-pr", str(fork_wt), "origin/main")
        harness.mark_own_worktree(str(fork_wt))
        cand_fork = {"role": "author", "iid": 11, "title": "My fork PR", "source_branch": "my-fork-pr",
                     "repo": {"id": str(self.repo), "path": str(self.repo)}, "forge": "github", "fork": True}
        with mock.patch.object(adopt, "git", return_value=self.sha), \
             mock.patch.object(adopt, "_prepare_branch", return_value=("my-fork-pr", None)), \
             mock.patch.object(adopt, "ensure_branch", return_value="my-fork-pr"), \
             mock.patch.object(greenlight, "orca", return_value={"worktree": {"path": str(fork_wt)}}):
            adopt.create(cand_fork)
        self.assertFalse(harness.is_own_worktree(str(fork_wt)))
        self.assertTrue(harness.is_untrusted_checkout(str(fork_wt)))
        self.cfg["harnesses"] = {"agy": {"bypass": True}}
        self.assertEqual(harness.trust("agy", str(fork_wt)), [])
        self.cfg["harnesses"] = {}

        # 2. author + fork=False preserves own worktree mark
        own_wt = self.tmp / "widgets.author-own"
        _git(self.repo, "worktree", "add", "-q", "-b", "my-own-pr", str(own_wt), "origin/main")
        harness.mark_own_worktree(str(own_wt))
        cand_own = {**cand_fork, "iid": 12, "source_branch": "my-own-pr", "fork": False}
        with mock.patch.object(adopt, "git", return_value=self.sha), \
             mock.patch.object(adopt, "_prepare_branch", return_value=("my-own-pr", None)), \
             mock.patch.object(adopt, "ensure_branch", return_value="my-own-pr"), \
             mock.patch.object(greenlight, "orca", return_value={"worktree": {"path": str(own_wt)}}):
            adopt.create(cand_own)
        self.assertTrue(harness.is_own_worktree(str(own_wt)))
        self.assertFalse(harness.is_untrusted_checkout(str(own_wt)))

        # 3. adopt.cand() and adopt.gh_cands() populate fork flag accurately
        gl_base = {"iid": 3, "project_id": 10, "title": "t", "source_branch": "feat", "draft": False,
                   "author": {"username": "octo"}, "references": {"full": "acme/widgets!3"},
                   "web_url": "https://gitlab.com/acme/widgets/-/merge_requests/3"}
        self.assertFalse(adopt.cand({**gl_base, "source_project_id": 10, "target_project_id": 10})["fork"])
        self.assertTrue(adopt.cand({**gl_base, "source_project_id": 99, "target_project_id": 10})["fork"])

        gh_resp = {"data": {"search": {"nodes": [
            {"number": 5, "title": "same", "isDraft": False, "isCrossRepository": False, "headRefName": "b1",
             "headRefOid": "abc", "updatedAt": "", "url": "u1", "author": {"login": "octo"}, "repository": {"nameWithOwner": "acme/widgets"}},
            {"number": 6, "title": "fork", "isDraft": False, "isCrossRepository": True, "headRefName": "b2",
             "headRefOid": "def", "updatedAt": "", "url": "u2", "author": {"login": "ext"}, "repository": {"nameWithOwner": "acme/widgets"}},
        ]}}}
        with mock.patch.object(greenlight, "gh", return_value=gh_resp):
            cands = adopt.gh_cands("reviewer")
        self.assertEqual([c["fork"] for c in cands], [False, True])

    def test_foreign_base_git_worktree_and_review_branch_tightening(self) -> None:
        # 1. Leading-dash base is rejected
        self.assertTrue(harness._is_foreign_base(str(self.repo), "--abbrev-ref"))

        # 2. Local review branch, origin/mr-42, and local fork-tracking branch bases are rejected
        _git(self.repo, "branch", "mr-42", self.sha)
        _git(self.repo, "branch", "mr-42-review", self.sha)
        _git(self.repo, "update-ref", "refs/remotes/origin/mr-42", self.sha)
        _git(self.repo, "remote", "add", "alice", "https://github.com/alice/widgets.git")
        _git(self.repo, "update-ref", "refs/remotes/alice/feat", self.sha)
        _git(self.repo, "branch", "alice-feat", self.sha)
        _git(self.repo, "config", "branch.alice-feat.remote", "alice")
        _git(self.repo, "update-ref", "refs/remotes/origin/pr/7", self.sha)  # GitHub's/GitLab's documented PR refspecs
        _git(self.repo, "update-ref", "refs/remotes/origin/merge-requests/9", self.sha)
        for base in ("mr-42", "mr-42-review", "origin/mr-42", "alice-feat", "alice/feat", "origin/pr/7", "origin/merge-requests/9"):
            self.assertTrue(harness._is_foreign_base(str(self.repo), base), base)

        # Benign bases on a normal repo are allowed (including HEAD when main is on a branch)
        self.assertFalse(harness._is_foreign_base(str(self.repo), "main"))
        self.assertFalse(harness._is_foreign_base(str(self.repo), "origin/main"))
        self.assertFalse(harness._is_foreign_base(str(self.repo), "HEAD"))

        # Detached HEAD in main: base="HEAD" must be rejected
        detached_repo = self.tmp / "detached-main"
        _init_repo(detached_repo)
        _git(detached_repo, "checkout", "-q", "--detach", "HEAD")
        self.assertTrue(harness._is_foreign_base(str(detached_repo), "HEAD"))

        # 3. _REVIEW_BRANCH_RE matches mr-<N>-*, pr-<N>, pull/<N>, but NOT benign own branch fix-mr-42
        for rev_name in ("mr-42", "mr-42-2", "mr-42-review", "mr-42-alice", "pr-42", "pull/42", "pull/42/head", "mr/42", "pr/7", "merge-requests/9/head"):
            self.assertIsNotNone(harness._REVIEW_BRANCH_RE.match(rev_name), rev_name)
        for own_name in ("fix-mr-42", "feat-pr-10", "main", "mr-notes"):
            self.assertIsNone(harness._REVIEW_BRANCH_RE.match(own_name), own_name)
        benign_wt = ade_basement.create(str(self.repo), "fix-mr-42", "origin/main", "Fix MR link rendering", hooks=False)["worktree"]["path"]
        self.assertTrue(harness.is_own_worktree(benign_wt))
        self.assertTrue(harness.trust("agy", benign_wt))

        # 4. _untrusted_git_worktree catches pushRemote, merge-requests, local remote->fork, tags, and merge->mr-42
        own_wt = Path(ade_basement.create(str(self.repo), "my-branch", "origin/main", "My work", hooks=False)["worktree"]["path"])
        self.assertTrue(harness.trust("agy", str(own_wt)))

        _git(own_wt, "config", "branch.my-branch.pushRemote", "alice")
        self.assertEqual(harness.trust("agy", str(own_wt)), [])
        _git(own_wt, "config", "--unset", "branch.my-branch.pushRemote")

        for remote, merge in (
            ("origin", "refs/pull/7/head"),
            ("origin", "refs/merge-requests/8/head"),
            (".", "refs/remotes/alice/feat"),
            ("origin", "refs/tags/v1.0"),
            (".", "refs/heads/mr-42"),
        ):
            _git(own_wt, "config", "branch.my-branch.remote", remote)
            _git(own_wt, "config", "branch.my-branch.merge", merge)
            self.assertEqual(harness.trust("agy", str(own_wt)), [], (remote, merge))

        _git(own_wt, "config", "branch.my-branch.remote", "origin")
        _git(own_wt, "config", "branch.my-branch.merge", "refs/heads/my-branch")
        self.assertTrue(harness.trust("agy", str(own_wt)))

        # Detached HEAD is never auto-trusted
        _git(own_wt, "checkout", "-q", "--detach", "HEAD")
        self.assertEqual(harness.trust("agy", str(own_wt)), [])

    def test_bughunt_temp_worktrees_retain_trust_and_clean_up(self) -> None:
        # Track B explore worktree: named branch + marked own so codex/agy trust works without bypass
        with bughunt._detached_explore_worktree(self.repo) as explore_wt:
            self.assertTrue(harness.is_own_worktree(str(explore_wt)))
            self.assertFalse(harness.is_untrusted_checkout(str(explore_wt)))
            self.assertTrue(harness.trust("codex", str(explore_wt)))
            self.assertTrue(harness.trust("agy", str(explore_wt)))
            branch = _git(explore_wt, "symbolic-ref", "--short", "-q", "HEAD")
            self.assertTrue(branch.startswith("bughunt/explore-"))
        self.assertFalse(explore_wt.exists())
        self.assertFalse(harness.is_own_worktree(str(explore_wt)))
        # Temporary explore branch is cleaned up from repo_dir
        branches = _git(self.repo, "branch", "--list", "bughunt/explore-*")
        self.assertEqual(branches, "")
        # A failed `worktree remove` (the agent deleted .git) still leaves no explore branch behind
        with bughunt._detached_explore_worktree(self.repo) as explore_wt:
            (explore_wt / ".git").unlink()
        self.assertFalse(explore_wt.exists())
        self.assertEqual(_git(self.repo, "branch", "--list", "bughunt/explore-*"), "")

        # Patch worktree helper marks own and unmarks cleanly on removal
        patch_wt = self.tmp / "gl-bughunt-patch"
        _git(self.repo, "worktree", "add", "-q", "-B", "bughunt/2026-test", str(patch_wt), "HEAD")
        bughunt._mark_own_worktree(patch_wt, self.repo, "origin/main")
        self.assertTrue(harness.is_own_worktree(str(patch_wt)))
        self.assertTrue(harness.trust("codex", str(patch_wt)))
        self.assertTrue(bughunt._remove_own_worktree(self.repo, patch_wt))
        self.assertFalse(harness.is_own_worktree(str(patch_wt)))

    def test_bughunt_temp_worktrees_keep_an_untrusted_source_untrusted(self) -> None:
        # The checkout bughunt copies is someone else's code: every explore/repro/patch copy keeps that verdict
        _git(self.repo, "checkout", "-q", "-b", "external-feature")
        harness.mark_untrusted_worktree(str(self.repo))
        self.cfg["harnesses"] = {"agy": {"bypass": True}, "codex": {"bypass": True}, "gemini": {"bypass": True}}
        with bughunt._detached_explore_worktree(self.repo) as explore_wt:
            self.assertEqual(_git(explore_wt, "rev-parse", "HEAD"), self.sha)
            self.assertFalse(harness.is_own_worktree(str(explore_wt)))
            self.assertTrue(harness.is_untrusted_checkout(str(explore_wt)))
            for agent in ("codex", "agy", "gemini"):
                self.assertEqual(harness.trust(agent, str(explore_wt)), [], agent)
            self.assertNotIn("trustedWorkspaces", " ".join(bughunt._augment_agent_cmd("agy", ["agy"], mode="explore", cwd=explore_wt)))
            self.assertNotIn("trust_level", " ".join(bughunt._augment_agent_cmd("codex", ["codex"], mode="explore", cwd=explore_wt)))
            branch = _git(explore_wt, "symbolic-ref", "--short", "-q", "HEAD")
        self.assertFalse(explore_wt.exists())
        self.assertEqual(_git(self.repo, "config", "--get", f"branch.{branch}.greenlightUntrusted", check=False), "")

        # Patch worktrees: HEAD or the flagged local branch as base stay untrusted; origin/main is the user's own
        for i, base in enumerate(("HEAD", "external-feature")):
            wt = self.tmp / f"gl-bughunt-patch-{i}"
            _git(self.repo, "worktree", "add", "-q", "-B", f"bughunt/2026-untrusted-{i}", str(wt), base)
            bughunt._mark_own_worktree(wt, self.repo, base)
            self.assertFalse(harness.is_own_worktree(str(wt)), base)
            self.assertEqual(harness.trust("codex", str(wt)), [], base)
            self.assertTrue(bughunt._remove_own_worktree(self.repo, wt))
        wt = self.tmp / "gl-bughunt-patch-main"
        _git(self.repo, "worktree", "add", "-q", "-B", "bughunt/2026-own", str(wt), "origin/main")
        bughunt._mark_own_worktree(wt, self.repo, "origin/main")
        self.assertTrue(harness.is_own_worktree(str(wt)))
        self.assertTrue(bughunt._remove_own_worktree(self.repo, wt))

    def test_bughunt_copies_of_unflagged_review_fork_and_detached_sources_stay_untrusted(self) -> None:
        # No greenlightUntrusted flag on the source: its verdict comes from its name, tracking config, HEAD, goal or scan row
        self.cfg["harnesses"] = {"codex": {"bypass": True}, "agy": {"bypass": True}}

        def on(repo: Path, branch: str) -> None:
            _git(repo, "checkout", "-q", "-b", branch)

        sources = {
            "detached": lambda r: _git(r, "checkout", "-q", "--detach"),
            "review-name": lambda r: on(r, "pr-12"),
            "fork-remote": lambda r: (on(r, "feat"), _git(r, "remote", "add", "fork", "https://github.com/someone/widgets.git"),
                                      _git(r, "config", "branch.feat.remote", "fork"), _git(r, "config", "branch.feat.merge", "refs/heads/feat")),
            "pr-ref-upstream": lambda r: (on(r, "feat"), _git(r, "config", "branch.feat.remote", "origin"),
                                          _git(r, "config", "branch.feat.merge", "refs/pull/7/head")),
            "review-goal": lambda r: (on(r, "feat"), ade_common.set_goal(str(r), "Review !12: theirs")),
            "scan-review-row": lambda r: (on(r, "feat"), (self.home / "last.json").write_text(
                json.dumps({"rows": [{"path": str(r), "branch": "feat", "goal": "", "mr": {"iid": 12, "role": "review"}}]}))),
            "scan-fork-row": lambda r: (on(r, "feat"), (self.home / "last.json").write_text(
                json.dumps({"rows": [{"path": str(r), "branch": "feat", "goal": "", "mr": {"iid": 13, "role": "author", "fork": True}}]}))),
        }
        for kind, setup in sources.items():
            with self.subTest(kind):
                repo = self.tmp / f"src-{kind}"
                sha = _init_repo(repo)
                setup(repo)
                self.assertTrue(harness.is_untrusted_checkout(str(repo)), "the source itself must read untrusted")
                with bughunt._detached_explore_worktree(repo) as explore_wt:
                    self.assertEqual(_git(explore_wt, "rev-parse", "HEAD"), sha)
                    self.assertFalse(harness.is_own_worktree(str(explore_wt)))
                    for agent in ("codex", "agy"):
                        self.assertEqual(harness.trust(agent, str(explore_wt)), [], f"explore copy, {agent}")
                self.assertFalse(explore_wt.exists())
                cur = _git(repo, "symbolic-ref", "--short", "-q", "HEAD", check=False)
                for i, base in enumerate(["HEAD", cur or sha]):  # the checkout as it is, and the same commits by name (or SHA)
                    wt = self.tmp / f"patch-{kind}-{i}"
                    _git(repo, "worktree", "add", "-q", "-B", f"bughunt/2026-{kind}-{i}", str(wt), base)
                    bughunt._mark_own_worktree(wt, repo, base)
                    self.assertFalse(harness.is_own_worktree(str(wt)), f"patch copy from {base}")
                    self.assertEqual(harness.trust("codex", str(wt)), [], f"patch copy from {base}")
                    self.assertTrue(bughunt._remove_own_worktree(repo, wt))
                wt = self.tmp / f"patch-{kind}-main"  # control: origin/main is the user's own, whatever is checked out
                _git(repo, "worktree", "add", "-q", "-B", f"bughunt/2026-{kind}-own", str(wt), "origin/main")
                bughunt._mark_own_worktree(wt, repo, "origin/main")
                self.assertTrue(harness.is_own_worktree(str(wt)))
                self.assertTrue(harness.trust("codex", str(wt)))
                self.assertTrue(bughunt._remove_own_worktree(repo, wt))
                ade_common.set_goal(str(repo), "")
                (self.home / "last.json").write_text("{}")

    def test_codex_toml_quoting_and_hardening(self) -> None:
        # 1. Non-BMP Unicode (emoji) and DEL (\x7f) produce valid TOML parseable by tomllib
        tricky_paths = [
            str(self.tmp / "🚀-emoji" / "widgets.1"),
            str(self.tmp / 'quote"and\\slash' / "del\x7fname"),
        ]
        for p in tricky_paths:
            args = harness.trust("codex", p, trusted=True)
            self.assertEqual(len(args), 2)
            self.assertEqual(args[0], "-c")
            parsed = tomllib.loads(args[1])
            self.assertIn(os.path.abspath(p), parsed["projects"])
            self.assertEqual(parsed["projects"][os.path.abspath(p)], {"trust_level": "trusted"})

        # 2. Newly created STATE dir gets chmod 0o700
        fresh_state = self.tmp / "fresh-state"
        with mock.patch.object(greenlight, "STATE", fresh_state):
            harness.mark_own_worktree(str(self.repo))
            mode = stat.S_IMODE(fresh_state.stat().st_mode)
            self.assertEqual(mode, 0o700)

        # 3. Malformed goals.json and last.json never raise
        (self.home / "goals.json").write_text('["not", "a", "dict"]')
        (self.home / "last.json").write_text('{"rows": "not-a-list"}')
        self.assertFalse(harness.is_untrusted_checkout(str(self.repo)))
        (self.home / "last.json").write_text('["not-a-dict"]')
        self.assertFalse(harness.is_untrusted_checkout(str(self.repo)))

    def test_mr_summary_records_fork_flag_gitlab_and_github(self) -> None:
        gl_r = {"forge": "gitlab", "project": "acme/widgets"}
        gl_same = {"iid": 1, "web_url": "u", "title": "t", "state": "opened", "draft": False, "updated_at": "",
                   "author": {"username": "octo"}, "source_project_id": 10, "target_project_id": 10}
        gl_fork = {**gl_same, "source_project_id": 99, "target_project_id": 10}
        self.assertFalse(greenlight.mr_summary(gl_r, gl_same)["fork"])
        self.assertTrue(greenlight.mr_summary(gl_r, gl_fork)["fork"])

        gh_r = {"forge": "github", "project": "acme/widgets"}
        gh_same = {"iid": 2, "web_url": "u", "title": "t", "state": "opened", "draft": False, "updated_at": "",
                   "author": {"username": "octo", "login": "octo"}, "fork": False}
        gh_fork = {**gh_same, "fork": True}
        self.assertFalse(greenlight.mr_summary(gh_r, gh_same)["fork"])
        self.assertTrue(greenlight.mr_summary(gh_r, gh_fork)["fork"])

    def test_real_agy_and_codex_trust_prompts_show_as_trust_prompt_on_board(self) -> None:
        agy_ask = ade_common.prompt_ask(AGY_REAL_TRUST)
        self.assertEqual(agy_ask, {"agent": "agy", "kind": "trust", "text": "Do you trust the contents of this project?", "cmd": ""})
        self.assertEqual(ade_common.prompt_ask(AGY_REAL_TRUST_NO), agy_ask)
        self.assertEqual(ade_common.screen_state(AGY_REAL_TRUST)["state"], "waiting_for_user")
        # Once accepted and running or back at composer, no longer a trust prompt
        self.assertIsNone(ade_common.prompt_ask(AGY_REAL_TRUST + ["● Ran git status"]))
        self.assertIsNone(ade_common.prompt_ask(AGY_REAL_TRUST + ["> "]))

        codex_ask = ade_common.prompt_ask(CODEX_REAL_TRUST)
        self.assertEqual(codex_ask, {"agent": "codex", "kind": "trust", "text": "Trust this folder?", "cmd": ""})
        self.assertEqual(ade_common.screen_state(CODEX_REAL_TRUST)["state"], "waiting_for_user")
        self.assertIsNone(ade_common.prompt_ask(CODEX_REAL_TRUST + ["• Working (2s • esc to interrupt)"]))

        # ade_basement._pane_agent reports ("waiting", ask) on real agy & codex trust screens
        with mock.patch.object(ade_basement, "screen", return_value=AGY_REAL_TRUST):
            self.assertEqual(ade_basement._pane_agent({"handle": "%1", "title": "agy", "cmd": "agy"}), ("agy", "waiting", agy_ask, False))
        with mock.patch.object(ade_basement, "screen", return_value=CODEX_REAL_TRUST):
            self.assertEqual(ade_basement._pane_agent({"handle": "%2", "title": "codex", "cmd": "codex"}), ("codex", "waiting", codex_ask, False))

        for agent_type, ask in (("agy", agy_ask), ("codex", codex_ask)):
            row = {
                "id": "/w/mr-42", "name": "mr-42", "path": "/w/mr-42", "project": "acme/widgets",
                "goal": "Review !42: External PR", "mr": {"iid": 42, "ref": "!42", "role": "review", "state": "opened", "fork": True},
                "next": {"step": "review", "owner": "me", "action": "review it"},
                "agent": {"state": "waiting", "type": agent_type, "last": "", "asking": ask},
                "life": lifestage.place({"goal": "Review !42: External PR", "mr": {"role": "review"},
                                         "next": {"step": "review", "owner": "me", "action": "review it"}}),
            }
            (self.home / "last.json").write_text(json.dumps({"ts": 1, "rows": [row]}))
            live_wt = {"worktreeId": "/w/mr-42", "id": "/w/mr-42", "displayName": "mr-42", "path": "/w/mr-42",
                       "repo": "widgets", "branch": "refs/heads/mr-42",
                       "agents": [{"state": "waiting", "agentType": agent_type, "asking": ask}]}
            with mock.patch.object(dash, "live_agents", return_value={"/w/mr-42": (live_wt, live_wt["agents"][0])}), \
                 mock.patch.object(dash.blocking, "cached", return_value={}), \
                 mock.patch.object(dash.placement, "machines", return_value={}):
                brd = dash.board()
                self.assertIn("trust prompt", brd.lower(), brd)
                self.assertIn(ask["text"], brd, brd)
                snap = dash.snapshot()
                puck = snap["pucks"][0]
                self.assertEqual(puck["state"], "needs")
                self.assertEqual(puck["agent"]["asking"]["kind"], "trust")
                self.assertIn("trust prompt", puck["life"]["why"].lower())
                self.assertIn("trust prompt", puck["life"]["do"].lower())
                self.assertIn("trust prompt", puck["advice"].lower())

    def test_dispatch_detects_trust_prompt_and_surfaces_board_and_notification(self) -> None:
        import hook_relay

        review_wt = ade_basement.create(str(self.repo), "mr-42", self.sha, "Review !42: External PR", hooks=False)["worktree"]["path"]
        board_cache = self.home / "dash" / "board-agents.json"
        board_cache.parent.mkdir(parents=True, exist_ok=True)
        board_cache.write_text(json.dumps({"observed": 1e12, "socket": "greenlight", "rows": {}}))
        (self.home / "config.json").write_text("{}")  # external hook_relay disabled; internal dispatch poke still wakes stream

        captures = [[], [""] * 40, AGY_REAL_TRUST]  # nothing, then the blank rows tmux gives while the shell starts, then the prompt
        seen_cmds: list[tuple[str, ...]] = []

        def fake_tmux(*args: str) -> str:
            seen_cmds.append(args)
            if args and args[0] == "display-message":
                return "%9\n"
            if args and args[0] == "capture-pane":
                lines = captures.pop(0) if captures else AGY_REAL_TRUST
                return "\n".join(lines)
            return ""

        sock = hook_relay.listen()
        self.assertIsNotNone(sock)
        try:
            with (
                mock.patch.object(ade_basement, "tmux", side_effect=fake_tmux),
                mock.patch.object(ade_basement, "outside", return_value=None),
                mock.patch.object(ade_basement, "TRUST_POLL", 0.01),
                mock.patch.object(ade_basement, "TRUST_WAIT", 1.0),
            ):
                res = ade_basement.launch(review_wt, "agy", "review !42")

            # 1. Never auto-trusted other people's code
            new_sess = next(c for c in seen_cmds if c and c[0] == "new-session")
            rev_shell = next(a for a in new_sess if "agy" in a)
            self.assertNotIn("trustedWorkspaces", rev_shell)

            # 2. Returned trust-prompt status instead of plain ok
            self.assertEqual(res["status"], "sent, waiting on a trust prompt")
            self.assertEqual(res["waiting"], "trust")
            self.assertEqual(res["asking"]["kind"], "trust")
            self.assertEqual(res["asking"]["agent"], "agy")
            self.assertEqual(res["terminal"]["handle"], "%9")

            # 3. Surfaced immediately on the board (cache invalidated + stream poked)
            self.assertFalse(board_cache.exists())
            pokes = hook_relay.receive(sock)
            self.assertEqual(len(pokes), 1)
            self.assertEqual(pokes[0]["event"], "start")
            self.assertEqual(pokes[0]["ws"], review_wt)
            self.assertEqual(pokes[0]["session"], res["terminal"]["session"])

            # 4. Surfaced immediately as a notification (outbox + pinged, never auto-answered, no raw path leak)
            key = f"@trust:{review_wt}"
            self.assertIn(key, greenlight.pinged())
            evs = [e for e in greenlight.outbox_events() if e.get("key") == key]
            self.assertEqual(len(evs), 1)
            self.assertIn("waiting on a trust prompt", evs[0]["text"])
            self.assertNotIn(review_wt, evs[0]["text"])
            self.assertEqual(evs[0]["ws"], [Path(review_wt).name])
            self.assertNotIn("auto", evs[0])

            # 5. Re-surfacing while already open does not duplicate the notification
            ade_basement.surface_trust_prompt(review_wt, "agy", res["asking"], session=res["terminal"]["session"], wid=review_wt)
            evs_after = [e for e in greenlight.outbox_events() if e.get("key") == key]
            self.assertEqual(len(evs_after), 1)

            # 6. close_stale guards: an older scan or partial scan of another workspace cannot close @trust:
            ping_ts = greenlight.pinged()[key]
            row_working = {"id": review_wt, "name": "mr-42", "next": {"step": "review", "owner": "working", "action": "working"},
                           "agent": {"state": "working", "asking": None}}
            greenlight.close_stale([row_working], scan_started=ping_ts)  # started before/at ping
            self.assertIn(key, greenlight.pinged())
            greenlight.close_stale([], scan_started=ping_ts - 1)  # workspace missing in pre-dispatch scan
            self.assertIn(key, greenlight.pinged())
            greenlight.close_stale([row_working], scan_started=ping_ts + 5, scanned_ids={"/w/other"})  # partial scan of another ws
            self.assertIn(key, greenlight.pinged())

            # Keeps @trust: open while trust prompt is active on a fresh scan, resolves once answered on a newer scan
            row_waiting = {"id": review_wt, "name": "mr-42", "next": {"step": "review", "owner": "me", "action": "waiting"},
                           "agent": {"state": "waiting", "asking": res["asking"]}}
            greenlight.close_stale([row_waiting], scan_started=ping_ts + 5)
            self.assertIn(key, greenlight.pinged())

            greenlight.close_stale([row_working], scan_started=ping_ts + 5)
            self.assertNotIn(key, greenlight.pinged())

            # 7. The next trust prompt on the same workspace (same situation, resolved) is a new banner, not a silent reopen (#638)
            ade_basement.surface_trust_prompt(review_wt, "codex", res["asking"], session=res["terminal"]["session"], wid=review_wt)
            banners = [e for e in greenlight.outbox_events() if e.get("key") == key and e.get("text")]
            self.assertEqual(len(banners), 2)
            self.assertIn("codex", banners[-1]["text"])
            self.assertFalse([e for e in greenlight.outbox_events() if e.get("reopen") == key])
            self.assertIn(key, greenlight.pinged())
            greenlight.resolve(key, "trust prompt no longer active")
        finally:
            hook_relay.close(sock)

        # Early exit when agent starts working without a trust prompt -> plain terminal result, no notification
        def fake_tmux_working(*args: str) -> str:
            if args and args[0] == "display-message":
                return "%10\n"
            if args and args[0] == "capture-pane":
                return "⠋ Thinking (1s)"
            return ""

        with (
            mock.patch.object(ade_basement, "tmux", side_effect=fake_tmux_working),
            mock.patch.object(ade_basement, "outside", return_value=None),
            mock.patch.object(ade_basement, "TRUST_WAIT", 1.0),
        ):
            ok_res = ade_basement.launch(review_wt, "agy", "review !42")
        self.assertNotIn("waiting", ok_res)
        self.assertNotIn("status", ok_res)
        self.assertNotIn(f"@trust:{review_wt}", greenlight.pinged())

    def test_dash_run_and_orchestrate_report_trust_prompt_instead_of_ok(self) -> None:
        import orchestrate
        import ws_state

        review_wt = ade_basement.create(str(self.repo), "mr-42", self.sha, "Review !42: External PR", hooks=False)["worktree"]["path"]
        ask = {"agent": "agy", "kind": "trust", "text": "Do you trust the contents of this project?", "cmd": ""}
        live_wt = {"worktreeId": review_wt, "id": review_wt, "displayName": "mr-42", "path": review_wt,
                   "repo": "repo", "branch": "refs/heads/mr-42", "comment": "Review !42: External PR", "agents": []}
        launch_out = {"terminal": {"handle": "%9", "session": "mc-1234abcd"}, "status": "sent, waiting on a trust prompt",
                      "waiting": "trust", "asking": ask}
        with (
            mock.patch.object(dash, "live_agents", return_value={review_wt: (live_wt, {})}),
            mock.patch.object(dash, "_scanned_row_for", return_value={"id": review_wt, "name": "mr-42", "card": "mr-42",
                                                                      "project": "acme/repo", "mr": {"iid": 42, "ref": "!42", "sha": self.sha},
                                                                      "next": {"step": "review", "owner": "agent", "action": "review it"}}),
            mock.patch.object(greenlight, "orca", return_value=launch_out),
            mock.patch.object(greenlight, "CONFIG", {**greenlight.CONFIG, "agents": ["agy"]}),
            mock.patch.object(harness, "subscription_eligible", return_value=([("agy", None, None)], [])),
        ):
            r = dash.run("mr-42", "review it", worktree_id=review_wt, kind="review")
        self.assertIs(r["ok"], False)
        self.assertEqual(r["status"], "sent, waiting on a trust prompt")
        self.assertEqual(r["waiting"], "trust")
        self.assertEqual(r["agent"], "agy")
        self.assertIn(f"@trust:{review_wt}", greenlight.pinged())
        self.assertIn("sent, waiting on a trust prompt", greenlight.history_file("mr-42").read_text())

        # Orchestrator dispatch also reports trust prompt and phase_me avoids double-pinging while @trust: is open
        row = {
            "id": review_wt, "name": "mr-42", "card": "mr-42", "path": review_wt, "project": "acme/repo", "forge": "gitlab",
            "branch": "mr-42", "comment": "Review !42: External PR", "goal": "Review !42: External PR",
            "mr": {"iid": 42, "ref": "!42", "sha": self.sha, "target_branch": "main", "state": "opened", "role": "review"},
            "next": {"step": "review", "owner": "agent", "action": "review !42"},
            "agent": {"state": "none", "asking": None},
        }
        card = ws_state.load("mr-42")
        with (
            mock.patch.object(orchestrate, "launch", return_value=launch_out),
            mock.patch.object(orchestrate, "route_order", return_value=[("agy", None)]),
            mock.patch.object(orchestrate, "prompt_pick", return_value=None),
            mock.patch.object(orchestrate, "brief", return_value="review it"),
            mock.patch.object(harness, "eligible", return_value=([("agy", None, None)], [])),
        ):
            agent, err = orchestrate.dispatch(row, card)
        self.assertEqual((agent, err), ("agy", ""))
        self.assertEqual(orchestrate.LAST_LAUNCH.get("waiting"), "trust")
        self.assertEqual(orchestrate.LAST_LAUNCH.get("status"), "sent, waiting on a trust prompt")
        with mock.patch.object(orchestrate, "record_dispatch", return_value="tok"):
            lines = orchestrate._record_dispatch_success(row, "mr-42", {"sig": "s1"}, None, "!42", "agy", None, "tok", None, None, [])
        self.assertTrue(any("sent, waiting on a trust prompt" in line for line in lines), lines)

        # phase_me skips double-pinging when @trust:<id> is already open
        me_row = {**row, "next": {"step": "review", "owner": "me", "action": "agent is waiting on a trust prompt"},
                  "agent": {"state": "waiting", "asking": ask}}
        with mock.patch.object(greenlight, "orca", return_value={"worktrees": [live_wt]}):
            sent = orchestrate.phase_me([me_row], {"mr-42": card})
        self.assertEqual(sent, [])

    def test_fast_git_helpers_edge_cases_and_cache_invalidation(self) -> None:
        import worktree_trust

        # 1. Empty .git file must not raise IndexError
        empty_dot = self.tmp / "empty-dot-git"
        empty_dot.mkdir()
        (empty_dot / ".git").write_text("", encoding="utf-8")
        self.assertFalse(worktree_trust.is_untrusted_checkout(str(empty_dot)))

        # 2. Bare valueless boolean `greenlightUntrusted` in git config must mark branch untrusted,
        #    and modifying .git/config must invalidate _BRANCH_CFG_CACHE
        bare_wt = self.tmp / "widgets.bare-flag"
        _git(self.repo, "worktree", "add", "-q", "-b", "bare-flag", str(bare_wt), "origin/main")
        self.assertFalse(worktree_trust.is_untrusted_checkout(str(bare_wt)))
        cfg_path = self.repo / ".git" / "config"
        orig_cfg = cfg_path.read_text(encoding="utf-8")
        cfg_path.write_text(orig_cfg + '\n[branch "bare-flag"]\n\tgreenlightUntrusted\n', encoding="utf-8")
        self.assertTrue(worktree_trust.is_untrusted_checkout(str(bare_wt)))

        # 3. extensions.worktreeConfig: config.worktree overrides are isolated per worktree & invalidate cache
        wt_a = self.tmp / "widgets.wt-cfg-a"
        wt_b = self.tmp / "widgets.wt-cfg-b"
        _git(self.repo, "worktree", "add", "-q", "-b", "wt-cfg-a", str(wt_a), "origin/main")
        _git(self.repo, "worktree", "add", "-q", "-b", "wt-cfg-b", str(wt_b), "origin/main")
        _git(self.repo, "config", "extensions.worktreeConfig", "true")
        self.assertFalse(worktree_trust.is_untrusted_checkout(str(wt_a)))
        self.assertFalse(worktree_trust.is_untrusted_checkout(str(wt_b)))
        _git(wt_a, "config", "--worktree", "branch.wt-cfg-a.greenlightUntrusted", "true")
        self.assertTrue(worktree_trust.is_untrusted_checkout(str(wt_a)))
        self.assertFalse(worktree_trust.is_untrusted_checkout(str(wt_b)))

        # 4. git worktree move updates worktrees/<name>/gitdir and invalidates _WT_BRANCHES_CACHE
        _, common_dir, _, _ = worktree_trust._git_head_fast(str(wt_b))
        before_paths = worktree_trust._worktree_branches(str(self.repo), common_dir).get("wt-cfg-b", [])
        self.assertEqual(len(before_paths), 1)
        moved_b = self.tmp / "widgets.wt-cfg-b-moved"
        _git(self.repo, "worktree", "move", str(wt_b), str(moved_b))
        after_paths = worktree_trust._worktree_branches(str(self.repo), common_dir).get("wt-cfg-b", [])
        self.assertEqual(len(after_paths), 1)
        self.assertEqual(Path(after_paths[0]).resolve(), moved_b.resolve())

    def test_fast_git_helpers_numeric_bools(self) -> None:
        import worktree_trust

        # Nonzero numeric git bools (including k/m/g suffixes) must match `git config --type=bool`
        num_wt = self.tmp / "widgets.num-flag"
        _git(self.repo, "worktree", "add", "-q", "-b", "num-flag", str(num_wt), "origin/main")
        for val, want in (("2", True), ("0", False), ("-1", True), ("1k", True), ("0k", False), ("maybe", False)):
            _git(self.repo, "config", "branch.num-flag.greenlightUntrusted", val)
            self.assertIs(worktree_trust.is_untrusted_checkout(str(num_wt)), want, f"val={val!r}")
            if want:
                self.assertEqual(worktree_trust.trust_args("codex", str(num_wt), bypass=True), [])

    def test_fast_git_helpers_reftable(self) -> None:
        import worktree_trust

        # Reftable repo: .git/HEAD is `ref: refs/heads/.invalid` and must fall back to git, never fail open
        rt_repo = self.tmp / "reftable-repo"
        rt_repo.mkdir()
        init_res = subprocess.run(
            ["git", "-C", str(rt_repo), "init", "-q", "-b", "main", "--ref-format=reftable"],
            capture_output=True,
            text=True,
            check=False,
        )
        if init_res.returncode != 0:
            self.skipTest("git does not support --ref-format=reftable")
        (rt_repo / "a.txt").write_text("hi\n", encoding="utf-8")
        _git(rt_repo, "add", "a.txt")
        _git(rt_repo, "commit", "-qm", "init")
        self.assertEqual((rt_repo / ".git" / "HEAD").read_text(encoding="utf-8").strip(), "ref: refs/heads/.invalid")
        self.assertFalse(worktree_trust.is_untrusted_checkout(str(rt_repo)))

        rt_pr = self.tmp / "rt-pr-12"
        _git(rt_repo, "worktree", "add", "-q", "-b", "pr-12", str(rt_pr))
        self.assertTrue(worktree_trust.is_untrusted_checkout(str(rt_pr)))
        self.assertEqual(worktree_trust.trust_args("codex", str(rt_pr), bypass=True), [])

        rt_det = self.tmp / "rt-detached"
        _git(rt_repo, "worktree", "add", "-q", "--detach", str(rt_det))
        self.assertTrue(worktree_trust.is_untrusted_checkout(str(rt_det)))

        rt_fork = self.tmp / "rt-fork"
        _git(rt_repo, "worktree", "add", "-q", "-b", "fork-feat", str(rt_fork))
        _git(rt_repo, "config", "branch.fork-feat.pushRemote", "fork")
        self.assertTrue(worktree_trust.is_untrusted_checkout(str(rt_fork)))

        rt_flag = self.tmp / "rt-flagged"
        _git(rt_repo, "worktree", "add", "-q", "-b", "flagged-rt", str(rt_flag))
        _git(rt_repo, "config", "branch.flagged-rt.greenlightUntrusted", "2")
        self.assertTrue(worktree_trust.is_untrusted_checkout(str(rt_flag)))

        # Switching branches in a reftable worktree must not serve a stale _WT_BRANCHES_CACHE entry
        _, rt_common, _, _ = worktree_trust._git_head_fast(str(rt_fork))
        before_rt = worktree_trust._worktree_branches(str(rt_repo), rt_common)
        self.assertIn("fork-feat", before_rt)
        _git(rt_fork, "checkout", "-q", "-b", "fork-feat-2")
        after_rt = worktree_trust._worktree_branches(str(rt_repo), rt_common)
        self.assertIn("fork-feat-2", after_rt)
        self.assertNotIn("fork-feat", after_rt)

    def test_branch_config_cache_includes_global_system_and_errors(self) -> None:
        import worktree_trust

        def _settle(*paths: Path) -> None:
            old = time.time() - 10.0
            for p in paths:
                if p.exists():
                    os.utime(p, (old, old))

        gcfg = self.tmp / "global.gitconfig"
        scfg = self.tmp / "system.gitconfig"
        good_global = "[user]\n\tname = t\n"
        gcfg.write_text(good_global, encoding="utf-8")
        scfg.write_text("", encoding="utf-8")
        wt = self.tmp / "widgets.cfg-cache"
        _git(self.repo, "worktree", "add", "-q", "-b", "cfg-cache", str(wt), "origin/main")
        repo_cfg = self.repo / ".git" / "config"
        base_repo_cfg = repo_cfg.read_text(encoding="utf-8")

        base_env = {"GIT_CONFIG_GLOBAL": str(gcfg), "GIT_CONFIG_SYSTEM": str(scfg), "GIT_CONFIG_NOSYSTEM": "0"}
        with mock.patch.dict(os.environ, base_env):
            with self.subTest("included-file-plain-bom-and-inline"):
                inc = self.tmp / "inc.gitconfig"
                for header in (
                    f"[include]\n\tpath = {inc}\n",
                    f"\ufeff[include]\n\tpath = {inc}\n",
                    f"[user] [include] path = {inc}\n",
                ):
                    inc.write_text("", encoding="utf-8")
                    repo_cfg.write_text(header + base_repo_cfg, encoding="utf-8")
                    _settle(repo_cfg, gcfg, scfg, inc)
                    self.assertFalse(worktree_trust.is_untrusted_checkout(str(wt)), header)
                    inc.write_text('[branch "cfg-cache"]\n\tpushRemote = fork\n', encoding="utf-8")
                    self.assertTrue(worktree_trust.is_untrusted_checkout(str(wt)), header)
                    self.assertEqual(worktree_trust.trust_args("codex", str(wt), bypass=True), [], header)
                repo_cfg.write_text(base_repo_cfg, encoding="utf-8")

            with self.subTest("global-and-system-config-mutations"):
                _settle(repo_cfg, gcfg, scfg)
                self.assertFalse(worktree_trust.is_untrusted_checkout(str(wt)))
                gcfg.write_text(good_global + '[branch "cfg-cache"]\n\tpushRemote = fork\n', encoding="utf-8")
                self.assertTrue(worktree_trust.is_untrusted_checkout(str(wt)))
                self.assertEqual(worktree_trust.trust_args("codex", str(wt), bypass=True), [])
                gcfg.write_text(good_global, encoding="utf-8")
                _settle(repo_cfg, gcfg, scfg)
                self.assertFalse(worktree_trust.is_untrusted_checkout(str(wt)))
                # Empty system config mutated after warming cache
                scfg.write_text('[branch "cfg-cache"]\n\tpushRemote = fork\n', encoding="utf-8")
                self.assertTrue(worktree_trust.is_untrusted_checkout(str(wt)))
                self.assertEqual(worktree_trust.trust_args("codex", str(wt), bypass=True), [])
                scfg.write_text("", encoding="utf-8")

            with self.subTest("malformed-global-fails-closed-and-recovers"):
                _git(self.repo, "config", "branch.cfg-cache.greenlightUntrusted", "true")
                _settle(repo_cfg, gcfg, scfg)
                gcfg.write_text(good_global + "[broken\n", encoding="utf-8")
                _settle(repo_cfg, gcfg, scfg)
                self.assertTrue(worktree_trust.is_untrusted_checkout(str(wt)))
                self.assertEqual(worktree_trust.trust_args("codex", str(wt), bypass=True), [])
                gcfg.write_text(good_global, encoding="utf-8")
                self.assertTrue(worktree_trust.is_untrusted_checkout(str(wt)))
                self.assertEqual(worktree_trust.trust_args("codex", str(wt), bypass=True), [])
                # Unflagged branch also recovers to trusted after repair
                _git(self.repo, "config", "--unset", "branch.cfg-cache.greenlightUntrusted")
                _settle(repo_cfg, gcfg, scfg)
                gcfg.write_text(good_global + "[broken\n", encoding="utf-8")
                self.assertTrue(worktree_trust.is_untrusted_checkout(str(wt)))
                gcfg.write_text(good_global, encoding="utf-8")
                self.assertFalse(worktree_trust.is_untrusted_checkout(str(wt)))

            with self.subTest("timeout-fails-closed-and-not-cached"):
                _settle(repo_cfg, gcfg, scfg)
                real_run = subprocess.run

                def _timeout_cfg(cmd: list[str], *a: object, **kw: object) -> object:
                    if "config" in cmd:
                        raise subprocess.TimeoutExpired(cmd, 30)
                    return real_run(cmd, *a, **kw)

                with mock.patch.object(worktree_trust.subprocess, "run", side_effect=_timeout_cfg):
                    self.assertTrue(worktree_trust.is_untrusted_checkout(str(wt)))
                    self.assertEqual(worktree_trust.trust_args("codex", str(wt), bypass=True), [])
                self.assertFalse(worktree_trust.is_untrusted_checkout(str(wt)))

            with self.subTest("git-var-failure-not-cached"):
                _settle(repo_cfg, gcfg, scfg)
                worktree_trust._GIT_VAR_CACHE.clear()
                real_run = subprocess.run

                def _fail_var(cmd: list[str], *a: object, **kw: object) -> object:
                    if "var" in cmd:
                        raise subprocess.TimeoutExpired(cmd, 10)
                    return real_run(cmd, *a, **kw)

                with mock.patch.object(worktree_trust.subprocess, "run", side_effect=_fail_var):
                    self.assertFalse(worktree_trust.is_untrusted_checkout(str(wt)))
                self.assertEqual(worktree_trust._GIT_VAR_CACHE, {})
                self.assertFalse(worktree_trust.is_untrusted_checkout(str(wt)))
                self.assertTrue(worktree_trust._GIT_VAR_CACHE)

            with self.subTest("git-config-count-env-override"):
                _settle(repo_cfg, gcfg, scfg)
                self.assertFalse(worktree_trust.is_untrusted_checkout(str(wt)))
                with mock.patch.dict(
                    os.environ,
                    {
                        "GIT_CONFIG_COUNT": "1",
                        "GIT_CONFIG_KEY_0": "branch.cfg-cache.pushRemote",
                        "GIT_CONFIG_VALUE_0": "fork",
                    },
                ):
                    self.assertTrue(worktree_trust.is_untrusted_checkout(str(wt)))
                    self.assertEqual(worktree_trust.trust_args("codex", str(wt), bypass=True), [])

        with self.subTest("default-home-gitconfig-without-git-config-global"):
            fake_home = self.tmp / "fake-home"
            fake_home.mkdir()
            home_cfg = fake_home / ".gitconfig"
            home_cfg.write_text(good_global, encoding="utf-8")
            env_no_global = {k: v for k, v in os.environ.items() if k not in ("GIT_CONFIG_GLOBAL", "XDG_CONFIG_HOME")}
            env_no_global.update({"HOME": str(fake_home), "GIT_CONFIG_SYSTEM": str(scfg), "GIT_CONFIG_NOSYSTEM": "0"})
            with mock.patch.dict(os.environ, env_no_global, clear=True):
                _settle(repo_cfg, home_cfg, scfg)
                self.assertFalse(worktree_trust.is_untrusted_checkout(str(wt)))
                home_cfg.write_text(good_global + '[branch "cfg-cache"]\n\tpushRemote = fork\n', encoding="utf-8")
                self.assertTrue(worktree_trust.is_untrusted_checkout(str(wt)))
                self.assertEqual(worktree_trust.trust_args("codex", str(wt), bypass=True), [])

        with self.subTest("non-utf8-branch-description-and-keys"):
            fork_wt = self.tmp / "widgets.latin1-fork"
            _git(self.repo, "worktree", "add", "-q", "-b", "latin1-fork", str(fork_wt), "origin/main")
            _git(self.repo, "config", "branch.latin1-fork.pushRemote", "fork")
            with open(repo_cfg, "ab") as fh:
                fh.write(
                    b'\n[branch "other"]\n\tdescription = caf\xe9 menu\n'
                    b'[branch "caf\xe9"]\n\tpushRemote = fork\n'
                    b'[branch "caf\xe8"]\n\tpushRemote = origin\n'
                )
            with mock.patch.dict(os.environ, base_env):
                cfg = worktree_trust._branch_config(str(self.repo))
                assert cfg is not None
                self.assertIn("other", cfg)
                self.assertEqual(cfg["caf\udce9"]["pushremote"], "fork")
                self.assertEqual(cfg["caf\udce8"]["pushremote"], "origin")
                self.assertTrue(worktree_trust._untrusted_branch(str(self.repo), "caf\udce9", cfg=cfg))
                self.assertFalse(worktree_trust._untrusted_branch(str(self.repo), "caf\udce8", cfg=cfg))
                self.assertFalse(worktree_trust.is_untrusted_checkout(str(wt)))
                self.assertTrue(worktree_trust.is_untrusted_checkout(str(fork_wt)))
                self.assertEqual(worktree_trust.trust_args("codex", str(fork_wt), bypass=True), [])
                # End-to-end _git_head_fast HEAD decode (root + subdir fallback) and _worktree_branches with raw non-UTF-8 bytes
                _, _, wt_git_dir, _ = worktree_trust._git_head_fast(str(fork_wt))
                head_file = Path(wt_git_dir) / "HEAD"
                orig_head = head_file.read_bytes()
                sub_dir = fork_wt / "sub"
                sub_dir.mkdir(exist_ok=True)
                try:
                    head_file.write_bytes(b"ref: refs/heads/caf\xe9\n")
                    self.assertTrue(worktree_trust.is_untrusted_checkout(str(fork_wt)))
                    self.assertTrue(worktree_trust.is_untrusted_checkout(str(sub_dir)))
                    self.assertEqual(worktree_trust.trust_args("codex", str(fork_wt), bypass=True), [])
                    head_file.write_bytes(b"ref: refs/heads/caf\xe8\n")
                    self.assertFalse(worktree_trust.is_untrusted_checkout(str(fork_wt)))
                    self.assertFalse(worktree_trust.is_untrusted_checkout(str(sub_dir)))
                finally:
                    head_file.write_bytes(orig_head)
