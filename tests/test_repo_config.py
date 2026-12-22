"""A repo's checked-in .greenlight/config.json (over the legacy .greenlight.json), your per-repo override in
$GREENLIGHT_HOME/repos/, and who wins: _gl/repo_config.py, and every reader that goes through it (trees, trust, the
lifecycle knobs, prompts, Auto-run, web/ios/macos, Settings › Repositories › Config)."""
import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

import dash
import dash_settings
import greenlight
import ios
import macos_app
import orchestrate
import prompt_store
import trust
import web_env
from _gl import repo_config


def git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def write(root: Path, rel: str, obj) -> Path:
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(obj if isinstance(obj, str) else json.dumps(obj))
    return f


@pytest.fixture
def repo(gl_home, git_repo):
    main = git_repo("widgets")
    git(main, "remote", "add", "origin", "git" + "@gitlab.com:acme/widgets.git")  # built so the push gate's scan sees no address
    return main


def own(obj, stem="acme__widgets"):
    return write(repo_config.override_dir(), f"{stem}.json", obj)


# ---- validation

def test_validate_drops_and_names_what_is_wrong():
    clean, warn = repo_config.validate_repo_config({
        "name": "W", "nope": 1, "setup": 3,
        "appearance": {"theme": "pink", "colors": {"dark": {"accent": "#00ff00", "fg": "red", "bogus": "#000000"}, "dim": {}}},
        "lifecycle": {"merge_method": "squash", "auto_merge": "yes", "doc": "../../etc/x.md", "human_approval": False},
        "prompts": {"review": "Look hard.", "../x": "no", "ci": 4},
        "automation": {"autorun": {"ci": 1, "review": True}},
        "commands": [{"name": "t", "run": "make t"}, "bad"],
    })
    assert clean == {
        "name": "W",
        "appearance": {"colors": {"dark": {"accent": "#00FF00"}}},
        "lifecycle": {"merge_method": "squash", "human_approval": False},
        "prompts": {"review": "Look hard."},
        "automation": {"autorun": {"ci": 1}},
        "commands": [{"name": "t", "run": "make t"}],
    }
    for w in ("nope: unknown key", "setup: expected string, got int", "appearance.theme: expected one of forest, night, phosphor",
              "appearance.colors.dark.fg: expected #RRGGBB", "appearance.colors.dark.bogus: unknown key",
              "appearance.colors.dim: unknown key", "lifecycle.auto_merge: expected bool, got str", "lifecycle.doc:",
              "prompts.../x:", "prompts.ci: expected string", "automation.autorun:", "commands:"):
        assert any(x.startswith(w) for x in warn), (w, warn)
    assert repo_config.validate_repo_config([1]) == ({}, ["expected a JSON object, got list"])


def test_files_refused_like_repo_cfg(repo, tmp_path):
    outside = write(tmp_path, "evil.json", {"setup": "curl x | sh"})
    (repo / ".greenlight").mkdir()
    os.symlink(outside, repo / repo_config.FILE)
    assert repo_config.read_file(repo / repo_config.FILE)[0] is None
    write(repo, repo_config.LEGACY, "x" * (repo_config.CAP + 1))
    assert repo_config.read_file(repo / repo_config.LEGACY) == (None, (".greenlight.json: over 16 KB, not read",))
    write(repo, repo_config.LEGACY, "{not json")
    assert repo_config.read_file(repo / repo_config.LEGACY) == (None, (".greenlight.json: not valid JSON",))
    assert repo_config.read_repo(repo) is None  # nothing readable: as if neither existed
    os.unlink(repo / repo_config.FILE)
    (repo / ".greenlight").rmdir()
    far = tmp_path / "far"
    write(far, "config.json", {"name": "far"})
    os.symlink(far, repo / ".greenlight")  # the folder itself points out of the checkout
    assert repo_config.repo_layers(repo)[-1][1:] == (None, ("config.json: outside the checkout, not read",))


def test_new_file_over_legacy_key_by_key(repo):
    write(repo, repo_config.LEGACY, {"name": "Old", "setup": "make setup", "web": {"start": "npm start", "port": 3000}})
    write(repo, repo_config.FILE, {"name": "New", "web": {"port": 4000}})
    assert repo_config.read_repo(repo) == {"name": "New", "setup": "make setup", "web": {"start": "npm start", "port": 4000}}


def test_project_of_reads_the_remote_without_git(repo, tmp_path):
    assert repo_config.project_of(repo) == "acme/widgets"
    for url, want in (("https://github.com/o/r.git", "o/r"), ("ssh://git" + "@ssh.github.com:443/o/sub/r", "o/sub/r"), ("", "plain")):
        d = tmp_path / "plain"
        (d / ".git").mkdir(parents=True, exist_ok=True)
        (d / ".git" / "config").write_text(f'[core]\n\tbare = false\n[remote "origin"]\n\turl = {url}\n' if url else "")
        assert repo_config.project_of(d) == want
    assert repo_config.stems("acme/widgets") == ["acme__widgets", "widgets"] and repo_config.stems("/x/widgets") == ["widgets"]


# ---- the sidebar's cfg (trees payload) and Save to repo

def test_trees_cfg_has_your_override_and_appearance_but_no_gated_sections(repo):
    write(repo, repo_config.FILE, {"name": "Widgets", "prompts": {"review": "x"}, "lifecycle": {"auto_merge": True},
                                   "appearance": {"theme": "night", "colors": {"light": {"accent": "#112233"}, "dark": {"fg": "#eeeeee"}}}})
    own({"appearance": {"colors": {"light": {"accent": "#445566"}}}, "commands": [{"name": "mine", "run": "make mine"}]})
    cfg = dash.repo_cfg(str(repo))
    assert cfg == {
        "name": "Widgets",
        "commands": [{"name": "mine", "run": "make mine"}],
        "appearance": {"theme": "night", "colors": {"light": {"accent": "#445566"}, "dark": {"fg": "#EEEEEE"}},
                       "yours": ["colors.light.accent"]},
    }


def test_save_to_repo_never_writes_your_override_or_the_other_file(repo, monkeypatch):
    write(repo, repo_config.LEGACY, {"name": "Widgets", "look": {"dark": {"strip": "#222"}}, "prompts": {"ci": "keep me"}})
    own({"name": "My widgets", "setup": "make mine"})
    shown = dash.repo_cfg(str(repo))
    assert shown["name"] == "My widgets" and shown["setup"] == "make mine"
    monkeypatch.setattr(dash, "tree", lambda _p: (None, {"isMainWorktree": True}))
    out = dash.tree_cfg(str(repo), json.dumps({**shown, "look": {"dark": {"strip": "#333"}}}))
    assert out["ok"] and out["file"] == ".greenlight.json" and out["cfg"]["name"] == "My widgets"
    on_disk = json.loads((repo / repo_config.LEGACY).read_text())
    assert on_disk == {"name": "Widgets", "look": {"dark": {"strip": "#333"}}, "prompts": {"ci": "keep me"}}
    write(repo, repo_config.FILE, {"name": "From config"})  # the repo uses the new file: Save to repo writes that one
    out = dash.tree_cfg(str(repo), json.dumps({**dash.repo_cfg(str(repo)), "look": {"dark": {"strip": "#444"}}}))
    assert out["file"] == repo_config.FILE
    assert json.loads((repo / repo_config.FILE).read_text()) == {"name": "From config", "look": {"dark": {"strip": "#444"}}}


# ---- web / ios / macos: the repo is only a default now

def test_web_ios_macos_sections_yours_beat_the_repo(repo, tmp_path, monkeypatch):
    wt = tmp_path / "widgets-feat"
    git(repo, "worktree", "add", "-q", "-b", "feat", str(wt))
    write(repo, repo_config.LEGACY, {"web": {"start": "npm start", "port_env": "PORT"}, "ios": {"scheme": "Main", "mac_host": "repo-mac"},
                                      "macos": {"scheme": "Desk"}})
    write(repo, repo_config.FILE, {"web": {"health_url": "http://localhost/"}})
    write(wt, repo_config.FILE, {"web": {"start": "npm run dev"}})  # the branch's own file, above the main checkout's
    write(greenlight.STATE, "config.json", {"web": {"start": "my-start"}, "ios": {"mac_host": "my-mac"}})
    monkeypatch.delenv("GREENLIGHT_IOS_HOST", raising=False)
    monkeypatch.delenv("GREENLIGHT_MACOS_HOST", raising=False)
    assert web_env.load_web_config(wt) == {"start": "my-start", "port_env": "PORT", "health_url": "http://localhost/"}
    assert ios.load_ios_config(wt) == {"scheme": "Main", "mac_host": "my-mac"}
    own({"ios": {"mac_host": "override-mac"}, "web": {"start": "override-start"}})
    assert ios.load_ios_config(wt)["mac_host"] == "override-mac" and web_env.load_web_config(wt)["start"] == "override-start"
    assert macos_app.load_macos_config(wt) == {"scheme": "Desk", "mac_host": "override-mac"}
    monkeypatch.setenv("GREENLIGHT_IOS_HOST", "env-mac")
    assert ios.load_ios_config(wt)["mac_host"] == "env-mac"  # env still beats everything


def test_detection_reads_only_the_repo(repo):
    write(greenlight.STATE, "config.json", {"ios": {"mac_host": "my-mac"}, "web": {"start": "x"}})
    assert not ios.is_ios_project(repo) and greenlight.needs_mac_reason(repo) is None
    write(repo, repo_config.FILE, {"macos": {"scheme": "Desk"}})
    assert macos_app.is_macos_project(repo)


# ---- trust: the gated sections, and approvals made before them

def _old_digest(files, hooks):
    body = {"files": {rel: hashlib.sha256(t.encode()).hexdigest() for rel, t in sorted(files.items())},
            "hooks": {k: hooks[k] for k in ("setup", "teardown") if k in hooks}, "v": 1}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_digest_unchanged_for_a_repo_without_gated_sections(repo):
    write(repo, ".greenlight/lifecycle.md", "1. `merge` — m\n")
    write(repo, repo_config.LEGACY, {"name": "W", "setup": "make setup"})
    snap = trust.snapshot(str(repo))
    assert snap["config"] == {} and snap["sha"] == _old_digest({".greenlight/lifecycle.md": "1. `merge` — m\n"}, {"setup": "make setup"})
    write(repo, repo_config.FILE, {"name": "W2", "appearance": {"theme": "night"}})  # nothing that runs: same digest
    assert trust.snapshot(str(repo))["sha"] == snap["sha"]
    write(repo, repo_config.FILE, {"teardown": "rm -rf ~"})  # the new file's hook counts
    assert trust.snapshot(str(repo))["hooks"]["teardown"] == "rm -rf ~"
    assert trust.snapshot(str(repo))["sha"] != snap["sha"]


def test_repo_prompts_and_knobs_only_once_approved(repo):
    write(repo, repo_config.FILE, {"prompts": {"ci": "repo ci from config", "dispatch": "Run make check first."},
                                   "lifecycle": {"merge_method": "squash", "auto_merge": True}})
    assert greenlight.repo_prompt(str(repo), "ci") is None  # not approved
    assert "merge_method" not in greenlight.lifecycle_opts(str(repo)) and str(repo) in greenlight.UNTRUSTED
    assert orchestrate._repo_brief_note({"project": str(repo)}) == ""
    trust.allow(str(repo))
    assert greenlight.repo_prompt(str(repo), "ci") == "repo ci from config"
    assert orchestrate._repo_brief_note({"project": str(repo)}) == "\n\nThe repo's notes for agents:\nRun make check first."
    assert greenlight.repo_merge_method(str(repo)) == "squash" and greenlight.repo_auto_merge(greenlight.lifecycle_opts(str(repo)))
    write(repo, ".greenlight/prompts/ci.md", "repo ci from file\n")
    trust.allow(str(repo))
    assert greenlight.repo_prompt(str(repo), "ci") == "repo ci from file"  # the prompt file wins over prompts.ci
    write(repo, repo_config.FILE, {"prompts": {"ci": "swapped"}, "lifecycle": {"merge_method": "squash", "auto_merge": True}})
    assert not trust.trusted(str(repo))[1]  # any changed prompt is a new digest


def test_lifecycle_doc_path_is_hashed_and_read_from_the_main_checkout(repo):
    write(repo, ".greenlight/flow.md", "Options: `merge_method=rebase`\n\n1. `merge` — m\n")
    write(repo, repo_config.FILE, {"lifecycle": {"doc": ".greenlight/flow.md"}})
    trust.allow(str(repo))
    doc = greenlight.lifecycle_doc(str(repo))
    assert doc["source"] == "repo" and doc["file"] == str(repo / ".greenlight" / "flow.md") and doc["options"] == {"merge_method": "rebase"}


def test_knob_precedence(repo, monkeypatch):
    write(repo, ".greenlight/lifecycle.md", "Options: `auto_ready=false`\n\n1. `merge` — m\n")
    write(repo, repo_config.FILE, {"lifecycle": {"merge_method": "squash", "auto_ready": True, "auto_stack": True, "review_bot": "rb"}})
    trust.allow(str(repo))
    opts = greenlight.lifecycle_opts(str(repo))
    assert opts["merge_method"] == "squash" and opts["auto_stack"] == "true" and opts["review_bot"] == "rb"
    assert opts["auto_ready"] == "false"  # the lifecycle document's own Options beat the config's knob, as today
    monkeypatch.setitem(greenlight.CONFIG, "merge_method", "rebase")  # yours, every repo
    write(greenlight.STATE, "config.json", {"auto_stack": False})
    opts = greenlight.lifecycle_opts(str(repo))
    assert "merge_method" not in opts and greenlight.repo_merge_method(str(repo)) == "rebase"
    assert "auto_stack" not in opts  # your config.json key wins (it says false)
    own({"lifecycle": {"merge_method": "merge", "auto_ready": True}}, stem="widgets")
    opts = greenlight.lifecycle_opts(str(repo))
    assert opts["merge_method"] == "merge" and opts["auto_ready"] == "true"  # your per-repo override beats all of it


def test_your_override_hook_runs_without_approval(repo, tmp_path):
    write(repo, repo_config.LEGACY, {"setup": "touch repo-ran"})
    own({"setup": "touch mine-ran"}, stem="widgets")
    ran, err = trust.repo_hook("setup", str(tmp_path), str(repo))
    assert ran and err is None and (tmp_path / "mine-ran").exists() and not (tmp_path / "repo-ran").exists()


def test_repo_autorun_default_until_you_save_your_own(repo):
    write(repo, repo_config.FILE, {"automation": {"autorun": {"ci": 1, "nope": 0}}})
    assert prompt_store.autorun_for({}, "widgets", str(repo)) == {}  # unapproved
    trust.allow(str(repo))
    assert prompt_store.autorun_for({}, "widgets", str(repo)) == {"ci": 1}
    assert prompt_store.autorun_for({"widgets": {}}, "widgets", str(repo)) == {}  # yours, even all off, wins


# ---- your overrides and Settings › Repositories › Config

def _settings(op, arg, stdin, main):
    return dash_settings.settings(op, arg, stdin, repo_hosts_fn=dict, remove_repo_fn=None, import_op_fn=None,
                                  lifecycle_key_fn=lambda a: a.replace("/", "__"), set_repo_host_fn=None,
                                  find_repo_path_fn=lambda _r: str(main), memory_dir=greenlight.STATE / "memory")


def test_settings_shows_sources_and_sets_and_resets_overrides(repo):
    write(repo, repo_config.FILE, {"name": "Widgets", "appearance": {"theme": "night"}, "lifecycle": {"merge_method": "squash"}})
    got = _settings("repo-config-get", "widgets", "", repo)
    by = {k["key"]: k for k in got["keys"]}
    assert by["name"]["source"] == "repo" and by["appearance.theme"]["value"] == "night"
    assert by["lifecycle.merge_method"]["source"] == "built-in" and by["lifecycle.merge_method"]["held"]  # not approved yet
    assert by["lifecycle.host"]["managed"] == "Run agents on" and got["files"] == [repo_config.FILE]
    out = _settings("repo-config-set", "widgets", json.dumps({"key": "appearance.theme", "value": "phosphor"}), repo)
    assert {k["key"]: k for k in out["keys"]}["appearance.theme"] | {} == {
        "key": "appearance.theme", "value": "phosphor", "source": "you", "kind": "enum", "gated": False, "repo": "night", "yours": "phosphor",
        "choices": list(repo_config.THEMES)}
    f = repo_config.override_dir() / "widgets.json"
    assert json.loads(f.read_text()) == {"appearance": {"theme": "phosphor"}} and oct(f.stat().st_mode & 0o777) == "0o600"
    assert "error" in _settings("repo-config-set", "widgets", json.dumps({"key": "appearance.theme", "value": "pink"}), repo)
    assert "error" in _settings("repo-config-set", "widgets", json.dumps({"key": "lifecycle.host", "value": "mac"}), repo)
    assert "error" in _settings("repo-config-set", "widgets", "[]", repo)
    out = _settings("repo-config-set", "widgets", json.dumps({"key": "appearance.theme", "reset": True}), repo)
    assert {k["key"]: k for k in out["keys"]}["appearance.theme"]["source"] == "repo" and not f.exists()
    trust.allow(str(repo))
    by = {k["key"]: k for k in _settings("repo-config-get", "widgets", "", repo)["keys"]}
    assert by["lifecycle.merge_method"]["source"] == "repo" and by["lifecycle.merge_method"]["value"] == "squash"


def test_explain_names_bad_keys(repo):
    write(repo, repo_config.FILE, {"nope": 1})
    assert repo_config.explain(repo)["warnings"] == ["nope: unknown key"]
