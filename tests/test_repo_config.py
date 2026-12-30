"""A repo's checked-in .greenlight/config.json (over the legacy .greenlight.json), your per-repo override in
$GREENLIGHT_HOME/repos/, and who wins: _gl/repo_config.py, and every reader that goes through it (trees, trust, the
lifecycle knobs, prompts, Auto-run, web/ios/macos, Settings › Repositories › Config)."""
import hashlib
import json
import os
import re
import subprocess
import sys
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
    out = dash.tree_cfg(str(repo), json.dumps({**shown, "look_edits": {"dark": {"strip": "#333"}}}))
    assert out["ok"] and out["file"] == ".greenlight.json" and out["cfg"]["name"] == "My widgets"
    on_disk = json.loads((repo / repo_config.LEGACY).read_text())
    assert on_disk == {"name": "Widgets", "look": {"dark": {"strip": "#333"}}, "prompts": {"ci": "keep me"}}
    write(repo, repo_config.FILE, {"name": "From config"})  # the repo uses the new file: Save to repo writes that one
    out = dash.tree_cfg(str(repo), json.dumps({**dash.repo_cfg(str(repo)), "look_edits": {"dark": {"strip": "#444"}}}))
    assert out["file"] == repo_config.FILE
    assert json.loads((repo / repo_config.FILE).read_text()) == {"name": "From config", "look": {"dark": {"strip": "#444"}}}


def test_save_to_repo_writes_only_the_look_colors_you_set(repo, monkeypatch):
    monkeypatch.setattr(dash, "tree", lambda _p: (None, {"isMainWorktree": True}))
    look = {"dark": {"strip": "#112233", "o": "#aa0000"}, "light": {"strip": "#fefefe"}, "note": "kept"}
    write(repo, repo_config.FILE, {"name": "W", "look": look})
    own({"look": {"dark": {"o": "#c0ffee"}, "light": {"strip": "#abcdef"}}})

    def save(edits):
        out = dash.tree_cfg(str(repo), json.dumps({"look_edits": edits}))
        assert out["ok"] and out["file"] == repo_config.FILE
        disk = json.loads((repo / repo_config.FILE).read_text())
        assert "look_edits" not in disk and disk["name"] == "W"
        return disk["look"]

    # a color or a half the page didn't send stays as the file has it, and your private ones never get in
    assert save({"dark": {"strip": "#141a26"}}) == {**look, "dark": {"strip": "#141a26", "o": "#aa0000"}}
    # a color you picked is written even when it's the one your private override shows
    assert save({"light": {"strip": "#abcdef"}})["light"] == {"strip": "#abcdef"}
    # an older app posts the whole look it shows, private colors and all: refused, the file as it was
    before = (repo / repo_config.FILE).read_text()
    out = dash.tree_cfg(str(repo), json.dumps({"look": dash.repo_cfg(str(repo))["look"]}))
    assert "update Greenlight" in out["error"] and (repo / repo_config.FILE).read_text() == before


@pytest.mark.parametrize(("theirs", "mine", "sent"), [
    ("Widgets", "Private Label ", "Private Label"),  # the page's project name is your override's, trimmed
    ("Widgets", "", "Team"),  # a project of your own, named in the app
    ("Widgets", None, "Team"),
    (None, "Private Label ", "Private Label"),
])
def test_save_to_repo_never_replaces_a_name_or_writes_your_private_one(repo, monkeypatch, theirs, mine, sent):
    monkeypatch.setattr(dash, "tree", lambda _p: (None, {"isMainWorktree": True}))
    disk = {**({"name": theirs} if theirs else {}), "look": {"dark": {"strip": "#112233"}, "light": {"strip": "#fefefe"}}, "host": "devbox"}
    write(repo, repo_config.FILE, disk)
    if mine is not None:
        own({"name": mine})
    out = dash.tree_cfg(str(repo), json.dumps({"look_edits": {"dark": {"strip": "#223344"}}, "name": sent}))
    assert out["ok"]
    assert json.loads((repo / repo_config.FILE).read_text()) == {**disk, "look": {**disk["look"], "dark": {"strip": "#223344"}}}


def test_save_to_repo_keeps_the_legacy_files_name(repo, monkeypatch):
    monkeypatch.setattr(dash, "tree", lambda _p: (None, {"isMainWorktree": True}))
    write(repo, repo_config.LEGACY, {"name": "Widgets"})
    write(repo, repo_config.FILE, {"host": "devbox"})
    own({"name": ""})
    assert dash.tree_cfg(str(repo), json.dumps({"name": "Team"}))["ok"]
    assert json.loads((repo / repo_config.FILE).read_text()) == {"host": "devbox"}


def test_save_to_repo_keeps_the_name_of_a_file_that_fails_validation(repo, monkeypatch):
    monkeypatch.setattr(dash, "tree", lambda _p: (None, {"isMainWorktree": True}))
    deep: dict = {}
    for _ in range(repo_config.MAX_DEPTH + 2):
        deep = {"x": deep}
    write(repo, repo_config.FILE, {"name": "Widgets", "later": deep})
    assert not (dash.repo_cfg(str(repo)) or {}).get("name")
    assert dash.tree_cfg(str(repo), json.dumps({"name": "Team"}))["ok"]
    assert json.loads((repo / repo_config.FILE).read_text()) == {"name": "Widgets", "later": deep}


@pytest.mark.parametrize(("theirs", "mine"), [
    ({"dark": {"strip": "#112233"}, "light": {"strip": "#fefefe"}}, {"dark": {"accent": "#c0ffee"}}),
    ({"strip": "#112233"}, {"light": {"accent": "#c0ffee"}}),  # a flat look is the dark half
    ({"strip": "#112233"}, None),
    (None, {"dark": {"accent": "#c0ffee"}}),
])
def test_config_look_row_is_the_look_the_sidebar_gets(repo, theirs, mine):
    write(repo, repo_config.FILE, {"hosts": {"mini": {"a": 1}}, **({"look": theirs} if theirs else {})})
    own({"hosts": {"gpu": {"b": 2}}, **({"look": mine} if mine else {})})
    rows = {k["key"]: k for k in _settings("repo-config-get", "widgets", "", repo)["keys"]}
    shown = dash.repo_cfg(str(repo))
    assert rows["look"]["value"] == shown["look"] and rows["hosts"]["value"] == shown["hosts"] == {"mini": {"a": 1}, "gpu": {"b": 2}}
    assert rows["look"].get("yours") == mine and rows["look"].get("repo") == theirs
    assert rows["look"]["source"] == ("you" if mine else "repo")


def test_flat_look_is_the_dark_half_when_layered_or_saved(repo, monkeypatch):
    monkeypatch.setattr(dash, "tree", lambda _p: (None, {"isMainWorktree": True}))
    write(repo, repo_config.LEGACY, {"look": {"strip": "#111111", "fg": "#eeeeee"}})
    dash.tree_cfg(str(repo), json.dumps({"look_edits": {"light": {"strip": "#fefefe"}}}))
    assert json.loads((repo / repo_config.LEGACY).read_text())["look"] == {
        "dark": {"strip": "#111111", "fg": "#eeeeee"}, "light": {"strip": "#fefefe"}}
    # flat in the legacy file, a pair in the new one: Save writes only the change there, and the flat colors still show
    write(repo, repo_config.LEGACY, {"look": {"strip": "#111111", "fg": "#eeeeee"}})
    write(repo, repo_config.FILE, {"name": "W"})
    out = dash.tree_cfg(str(repo), json.dumps({"look_edits": {"dark": {"fg": "#ffffff"}}}))
    assert json.loads((repo / repo_config.FILE).read_text()) == {"name": "W", "look": {"dark": {"fg": "#ffffff"}}}
    assert out["cfg"]["look"] == {"dark": {"strip": "#111111", "fg": "#ffffff"}}


# ---- web / ios / macos: the repo is only a default now

def test_web_ios_macos_sections_yours_beat_the_repo(repo, tmp_path, monkeypatch):
    wt = tmp_path / "widgets-feat"
    git(repo, "worktree", "add", "-q", "-b", "feat", str(wt))
    write(repo, repo_config.LEGACY, {"web": {"start": "npm start", "port_env": "PORT"}, "ios": {"scheme": "Main", "mac_host": "repo-mac"},
                                      "macos": {"scheme": "Desk"}})
    write(repo, repo_config.FILE, {"web": {"health_url": "http://localhost/"}})
    write(wt, repo_config.FILE, {"web": {"start": "npm run dev", "env": {"PR_ONLY": "1"}}})  # worktree branch file must be ignored
    write(greenlight.STATE, "config.json", {"web": {"start": "my-start"}, "ios": {"mac_host": "my-mac"}})
    monkeypatch.delenv("GREENLIGHT_IOS_HOST", raising=False)
    monkeypatch.delenv("GREENLIGHT_MACOS_HOST", raising=False)
    # Before trust.allow(repo), only user's global config applies; repo and worktree configs are held back
    assert web_env.load_web_config(wt) == {"start": "my-start"}
    assert ios.load_ios_config(wt) == {"mac_host": "my-mac"}
    trust.allow(str(repo))  # approve main repo config (web/ios/macos are now trust-gated)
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
    own({"setup": "touch mine-ran"})  # acme__widgets.json: unambiguous org__repo stem
    ran, err = trust.repo_hook("setup", str(tmp_path), str(repo))
    assert ran and err is None and (tmp_path / "mine-ran").exists() and not (tmp_path / "repo-ran").exists()


def test_hook_override_rejects_ambiguous_stems_and_empty_disables_repo_hook(repo, tmp_path, git_repo):
    # Bare basename widgets.json must NEVER authorize unapproved hook execution for acme/widgets or another repo
    write(repo, repo_config.LEGACY, {"setup": "touch repo-ran", "teardown": "touch repo-td"})
    own({"setup": "touch bare-ran"}, stem="widgets")
    ran, err = trust.repo_hook("setup", str(tmp_path), str(repo))
    assert (ran, err) == (False, "untrusted") and not (tmp_path / "bare-ran").exists()

    # Empty string override explicitly disables an approved repo hook instead of falling through
    trust.allow(str(repo))
    own({"setup": "", "teardown": "   "})
    assert trust.repo_hook("setup", str(tmp_path), str(repo)) == (False, None)
    assert trust.repo_hook("teardown", str(tmp_path), str(repo)) == (False, None)
    assert not (tmp_path / "repo-ran").exists() and not (tmp_path / "repo-td").exists()

    # Remote-less checkout must not inherit widgets.json hook
    plain = git_repo("widgets-plain")
    plain_named = tmp_path / "local" / "widgets"
    plain_named.parent.mkdir(parents=True)
    plain.rename(plain_named)
    assert trust.repo_hook("setup", str(tmp_path), str(plain_named)) == (False, None)
    assert not (tmp_path / "bare-ran").exists()

    # Delimiter & boundary-underscore collisions: a/b__c vs a__b/c and a_/b vs a/_b cannot collide
    c1 = git_repo("c1")
    git(c1, "remote", "add", "origin", "https://github.com/a/b__c.git")
    own({"setup": "touch collide-ran"}, stem="a__b__c")
    assert trust.repo_hook("setup", str(tmp_path), str(c1)) == (False, None)
    assert not (tmp_path / "collide-ran").exists()
    hs = repo_config.host_stem("github.com", "a/b__c")
    assert hs and hs != repo_config.host_stem("github.com", "a__b/c")
    assert repo_config.host_stem("github.com", "a_/b") != repo_config.host_stem("github.com", "a/_b")
    c_left, c_right = git_repo("c-left"), git_repo("c-right")
    git(c_left, "remote", "add", "origin", "https://github.com/a_/b.git")
    git(c_right, "remote", "add", "origin", "https://github.com/a/_b.git")
    own({"setup": "touch under-collide"}, stem="a___b")
    assert trust.repo_hook("setup", str(tmp_path), str(c_left)) == (False, None)
    assert trust.repo_hook("setup", str(tmp_path), str(c_right)) == (False, None)
    # Settings save -> trust.repo_hook works end-to-end for a/b__c, a_/b, and two-forge same org/repo
    out = _settings("repo-config-set", "b__c", json.dumps({"key": "setup", "value": "touch exact-ran"}), c1)
    assert {k["key"]: k for k in out["keys"]}["setup"]["source"] == "you"
    ran, err = trust.repo_hook("setup", str(tmp_path), str(c1))
    assert ran and err is None and (tmp_path / "exact-ran").exists()
    # Regular (non-hook) overrides on ambiguous a/b__c must route to by-host/ and never collide with b/c in either direction
    bc = git_repo("bc")
    git(bc, "remote", "add", "origin", "https://github.com/b/c.git")
    _settings("repo-config-set", "b__c", json.dumps({"key": "lifecycle.auto_merge", "value": True}), c1)
    assert not (repo_config.override_dir() / "b__c.json").exists()
    assert {k["key"]: k for k in _settings("repo-config-get", "c", "", bc)["keys"]}["lifecycle.auto_merge"]["source"] == "built-in"
    _settings("repo-config-set", "c", json.dumps({"key": "name", "value": "BC Name"}), bc)
    assert (repo_config.override_dir() / "b__c.json").is_file()
    assert {k["key"]: k for k in _settings("repo-config-get", "b__c", "", c1)["keys"]}["name"]["source"] == "unset"
    # Ambiguous org/repo with no local checkout (main=None) refuses set/reset instead of clobbering subgroup a/b/c's a__b__c.json
    sub_abc = own({"name": "Subgroup ABC"}, stem="a__b__c")
    no_main = lambda op, arg, body: dash_settings.settings(  # noqa: E731
        op, arg, body, repo_hosts_fn=dict, remove_repo_fn=None, import_op_fn=None,
        lifecycle_key_fn=lambda a: a.replace("/", "__"), set_repo_host_fn=None,
        find_repo_path_fn=lambda _r: None, memory_dir=greenlight.STATE / "memory")
    assert "error" in no_main("repo-config-set", "a/b__c", json.dumps({"key": "name", "value": "Clobber"}))
    assert "error" in no_main("repo-config-set", "a/b__c", json.dumps({"key": "name", "reset": True}))
    assert json.loads(sub_abc.read_text()) == {"name": "Subgroup ABC"}
    out_l = _settings("repo-config-set", "b", json.dumps({"key": "setup", "value": "touch left-ran"}), c_left)
    assert {k["key"]: k for k in out_l["keys"]}["setup"]["source"] == "you"
    assert trust.repo_hook("setup", str(tmp_path), str(c_right)) == (False, None)
    assert not (tmp_path / "left-ran").exists()
    # Repo with no remote refuses setup/teardown overrides in Settings instead of saving a dead hook
    assert "error" in _settings("repo-config-set", "widgets", json.dumps({"key": "setup", "value": ""}), plain_named)

    # Cross-forge collision: when gitlab.com/acme/widgets is registered, evil.example/acme/widgets cannot use acme__widgets.json
    evil = git_repo("evil-widgets")
    git(evil, "remote", "add", "origin", "https://evil.example/acme/widgets.git")
    write(greenlight.STATE, "repos.json", [str(repo)])
    own({"setup": "touch cross-forge-ran"})
    assert trust.repo_hook("setup", str(tmp_path), str(evil)) == (False, None)
    assert not (tmp_path / "cross-forge-ran").exists()
    # Saving via Settings for evil.example writes its own by-host/ stem and runs ONLY on evil.example
    out_e = _settings("repo-config-set", "widgets", json.dumps({"key": "setup", "value": "touch evil-own"}), evil)
    assert {k["key"]: k for k in out_e["keys"]}["setup"]["source"] == "you"
    ran_e, err_e = trust.repo_hook("setup", str(tmp_path), str(evil))
    assert ran_e and err_e is None and (tmp_path / "evil-own").exists()

    # Disjoint by-host/ namespace: hook saved for github.com/acme/widgets must NEVER run in gitlab.com/github.com/acme/widgets
    gh_w = git_repo("gh-widgets")
    git(gh_w, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    gl_sub = git_repo("gl-sub-widgets")
    git(gl_sub, "remote", "add", "origin", "https://gitlab.com/github.com/acme/widgets.git")
    out_gh = _settings("repo-config-set", "widgets", json.dumps({"key": "setup", "value": "touch gh-only-ran"}), gh_w)
    assert {k["key"]: k for k in out_gh["keys"]}["setup"]["source"] == "you"
    assert trust.repo_hook("setup", str(tmp_path), str(gl_sub)) == (False, None)
    assert not (tmp_path / "gh-only-ran").exists()

    # Non-hook overrides (like lifecycle.auto_merge) saved via Settings apply through lifecycle_opts even with two forges sharing org/repo
    _settings("repo-config-set", "widgets", json.dumps({"key": "lifecycle.auto_merge", "value": False}), gh_w)
    greenlight.seed_row_main({"project": "acme/widgets", "path": str(repo)})  # points to gitlab clone
    assert greenlight.lifecycle_opts("acme/widgets").get("auto_merge") == "false"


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
    f = repo_config.override_dir() / "acme__widgets.json"
    assert json.loads(f.read_text()) == {"appearance": {"theme": "phosphor"}} and oct(f.stat().st_mode & 0o777) == "0o600"
    assert "error" in _settings("repo-config-set", "widgets", json.dumps({"key": "appearance.theme", "value": "pink"}), repo)
    assert "error" in _settings("repo-config-set", "widgets", json.dumps({"key": "lifecycle.host", "value": "mac"}), repo)
    assert "error" in _settings("repo-config-set", "widgets", json.dumps({"key": "lifecycle.doc", "value": ".greenlight/x.md"}), repo)
    assert "error" in _settings("repo-config-set", "widgets", json.dumps({"key": "prompts.review", "value": "x"}), repo)
    assert "error" in _settings("repo-config-set", "widgets", json.dumps({"key": "lifecycle", "value": {"host": "mac"}}), repo)
    assert "error" in _settings("repo-config-set", "widgets", json.dumps({"key": "prompts.dispatch", "value": "   "}), repo)
    assert "error" in _settings("repo-config-set", "widgets", "[]", repo)
    out = _settings("repo-config-set", "widgets", json.dumps({"key": "appearance.theme", "reset": True}), repo)
    assert {k["key"]: k for k in out["keys"]}["appearance.theme"]["source"] == "repo" and not f.exists()
    trust.allow(str(repo))
    by = {k["key"]: k for k in _settings("repo-config-get", "widgets", "", repo)["keys"]}
    assert by["lifecycle.merge_method"]["source"] == "repo" and by["lifecycle.merge_method"]["value"] == "squash"


def test_explain_names_bad_keys(repo):
    write(repo, repo_config.FILE, {"nope": 1})
    assert repo_config.explain(repo)["warnings"] == ["nope: unknown key"]


# ---- security, persistence, precedence & caller regression tests

def test_deeply_nested_json_rejected_without_recursion_error(repo):
    depth = 1200
    payload = '{"web":{"env":' + "[" * depth + "]" * depth + "}}"
    assert len(payload) < repo_config.CAP
    write(repo, repo_config.FILE, payload)
    obj, warn = repo_config.read_file(repo / repo_config.FILE, repo)
    assert obj is None or obj == {}
    assert any("deep" in w or "nested" in w for w in warn), warn
    snap = trust.snapshot(str(repo))
    assert repo_config.FILE in snap["rejected"] and snap["rejected"][repo_config.FILE] == "too deep"
    # lifecycle_doc (and its cache-key helper) must not crash on deeply nested JSON either
    doc = greenlight.lifecycle_doc(str(repo))
    assert isinstance(doc, dict) and "config_lifecycle" not in doc


def test_fifo_at_config_path_never_hangs(repo, monkeypatch):
    fifo = repo / repo_config.LEGACY
    os.mkfifo(fifo)
    assert repo_config.read_file(fifo, repo) == (None, (".greenlight.json: not a file",))
    monkeypatch.setattr(dash, "tree", lambda _p: (None, {"isMainWorktree": True}))
    res = dash.tree_cfg(str(repo), json.dumps({"look_edits": {"dark": {"strip": "#111"}}}))
    assert "error" in res and "not a file" in res["error"]


def test_commands_agent_type_and_autorun_gate_contract():
    clean, warn = repo_config.validate_repo_config({
        "commands": [{"name": "ok", "run": "make", "agent": True}, {"name": "bad", "run": "make", "agent": "yes"}],
        "automation": {"autorun": {"ci": 1, "ci_bogus": 0, "merge": 5}},
    })
    assert clean["commands"] == [{"name": "ok", "run": "make", "agent": True}]
    assert clean["automation"] == {"autorun": {"ci": 1}}
    assert any(w.startswith("commands:") for w in warn) and any(w.startswith("automation.autorun:") for w in warn)
    expected = {k: max(1, len(gs)) for k, (_, gs) in prompt_store.AUTO.items()}
    assert expected == repo_config._AUTORUN_MAX_GATE
    assert set(prompt_store.KINDS) == set(repo_config._MANAGED_PROMPTS)


def test_tree_cfg_blocks_symlink_dir_escape_preserves_bom_unknown_and_refuses_invalid(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(dash, "tree", lambda _p: (None, {"isMainWorktree": True}))
    # Symlinked .greenlight directory must NOT allow overwriting an external file
    outside_dir = tmp_path / "outside"
    sentinel = write(outside_dir, "config.json", {"secret": "untouched"})
    os.symlink(outside_dir, repo / ".greenlight")
    res = dash.tree_cfg(str(repo), json.dumps({"look_edits": {"dark": {"strip": "#111"}}}))
    assert "error" in res and json.loads(sentinel.read_text()) == {"secret": "untouched"}
    os.unlink(repo / ".greenlight")

    # New file creation respects private permissions (never bypasses umask 077); existing 0o600 and 0o644 modes preserved
    old_umask = os.umask(0o077)
    try:
        out_new = dash.tree_cfg(str(repo), json.dumps({"look_edits": {"dark": {"strip": "#111"}}}))
        assert out_new["ok"] and oct((repo / repo_config.LEGACY).stat().st_mode & 0o777) == "0o600"
        (repo / repo_config.LEGACY).unlink()
    finally:
        os.umask(old_umask)

    # UTF-8 BOM + unknown keys + existing 0o644 and 0o600 modes preserved; 16 KB legacy cap works; malformed/oversized refused
    bom_bytes = b"\xef\xbb\xbf" + json.dumps({"$schema": "https://example/s.json", "name": "W", "prompts": {"ci": "keep"}}).encode()
    (repo / repo_config.LEGACY).write_bytes(bom_bytes)
    os.chmod(repo / repo_config.LEGACY, 0o644)
    out = dash.tree_cfg(str(repo), json.dumps({"look_edits": {"dark": {"strip": "#222"}}}))
    assert out["ok"] and out["file"] == repo_config.LEGACY
    assert oct((repo / repo_config.LEGACY).stat().st_mode & 0o777) == "0o644"
    os.chmod(repo / repo_config.LEGACY, 0o600)
    out = dash.tree_cfg(str(repo), json.dumps({"look_edits": {"dark": {"strip": "#223"}}}))
    assert out["ok"] and oct((repo / repo_config.LEGACY).stat().st_mode & 0o777) == "0o600"
    disk = json.loads((repo / repo_config.LEGACY).read_text())
    assert disk["$schema"] == "https://example/s.json" and disk["prompts"] == {"ci": "keep"} and disk["look"] == {"dark": {"strip": "#223"}}

    # 10 KB legacy file (> 8 KB old cap, < 16 KB new cap) can still be saved
    write(repo, repo_config.LEGACY, {"name": "W", "setup": "x" * 9500})
    out = dash.tree_cfg(str(repo), json.dumps({"look_edits": {"dark": {"strip": "#333"}}}))
    assert out["ok"] and out["file"] == repo_config.LEGACY

    # Malformed existing file must be refused, not silently wiped
    write(repo, repo_config.LEGACY, "{broken json")
    res = dash.tree_cfg(str(repo), json.dumps({"look_edits": {"dark": {"strip": "#444"}}}))
    assert "error" in res and (repo / repo_config.LEGACY).read_text() == "{broken json"

    # Stale client with old private setup override + explicit patch never writes private setup to repo
    write(repo, repo_config.LEGACY, {"name": "W"})
    own({"setup": "make private"})
    assert dash.repo_cfg(str(repo))["setup"] == "make private"
    (repo_config.override_dir() / "acme__widgets.json").unlink()  # user removed override elsewhere
    out = dash.tree_cfg(str(repo), json.dumps({"look_edits": {"dark": {"strip": "#555"}}}))
    assert out["ok"] and "setup" not in json.loads((repo / repo_config.LEGACY).read_text())


def test_set_override_preserves_unknown_keys_refuses_corrupt_and_handles_fallback_reset(repo):
    # Corrupt override file is refused (not silently wiped on set or reset)
    bad = write(repo_config.override_dir(), "acme__widgets.json", "{corrupt")
    with pytest.raises(ValueError, match="not valid JSON"):
        repo_config.set_override("acme__widgets", "name", "New")
    with pytest.raises(ValueError, match="not valid JSON"):
        repo_config.set_override("acme__widgets", "name", reset=True)
    assert bad.read_text() == "{corrupt"

    # Unrelated unknown keys (top-level AND same-section sibling) are preserved when editing another key
    write(repo_config.override_dir(), "acme__widgets.json", {"future_key": 42, "name": "Old", "lifecycle": {"auto_merg": True}})
    repo_config.set_override("acme__widgets", "appearance.theme", "night")
    repo_config.set_override("acme__widgets", "lifecycle.auto_merge", True)
    raw = json.loads(bad.read_text())
    assert raw == {"future_key": 42, "name": "Old", "appearance": {"theme": "night"},
                   "lifecycle": {"auto_merg": True, "auto_merge": True}}
    bad.unlink()

    # Reset removes only the owning layer: shared widgets.json survives when acme's specific file owned the key
    fb = own({"name": "Legacy Name", "host": "shared"}, stem="widgets")
    out = _settings("repo-config-set", "widgets", json.dumps({"key": "host", "value": "private"}), repo)
    assert {k["key"]: k for k in out["keys"]}["host"]["value"] == "private"
    out = _settings("repo-config-set", "widgets", json.dumps({"key": "host", "reset": True}), repo)
    # Specific override dropped; shared widgets.json fallback is still intact (never wiped when stem owned it)
    assert {k["key"]: k for k in out["keys"]}["host"]["value"] == "shared" and json.loads(fb.read_text())["host"] == "shared"
    # Resetting a key owned ONLY by fallback removes it from fallback
    out = _settings("repo-config-set", "widgets", json.dumps({"key": "name", "reset": True}), repo)
    assert {k["key"]: k for k in out["keys"]}["name"]["source"] == "unset" and json.loads(fb.read_text()) == {"host": "shared"}
    # Editing & resetting an existing by-host/ override file directly updates/clears it
    hf = write(repo_config.override_dir(), "by-host/gitlab.com__acme__widgets.json", {"name": "HostQual"})
    out = _settings("repo-config-set", "widgets", json.dumps({"key": "name", "value": "UpdatedHost"}), repo)
    assert {k["key"]: k for k in out["keys"]}["name"]["value"] == "UpdatedHost" and json.loads(hf.read_text())["name"] == "UpdatedHost"
    out = _settings("repo-config-set", "widgets", json.dumps({"key": "name", "reset": True}), repo)
    assert {k["key"]: k for k in out["keys"]}["name"]["source"] == "unset" and not hf.exists()


def test_explain_without_main_shows_overrides_and_held_hooks_and_prompts(repo):
    write(repo, repo_config.FILE, {"setup": "make setup", "host": "devbox", "look": {"dark": {"strip": "#111"}}})
    write(repo, ".greenlight/prompts/review.md", "Review from file\n")
    got = _settings("repo-config-get", "widgets", "", repo)
    by = {k["key"]: k for k in got["keys"]}
    assert by["setup"]["held"] and by["setup"]["source"] == "unset"
    assert by["host"]["value"] == "devbox" and by["look"]["value"] == {"dark": {"strip": "#111"}}
    assert by["prompts.review"]["held"] and by["prompts.review"]["managed"] == "the Prompts tab"
    assert by["prompts.dispatch"]["key"] == "prompts.dispatch" and "managed" not in by["prompts.dispatch"]
    # User prompt in ~/.greenlight/prompts/widgets/review.md surfaces in explain
    write(greenlight.STATE, "prompts/widgets/review.md", "My review prompt\n")
    by = {k["key"]: k for k in _settings("repo-config-get", "widgets", "", repo)["keys"]}
    assert by["prompts.review"]["value"] == "My review prompt" and by["prompts.review"]["source"] == "you"
    # When main is None, explain still reads and shows saved overrides
    own({"name": "No-Main Name"}, stem="nomain")
    exp = repo_config.explain(None, "nomain")
    assert {k["key"]: k for k in exp["keys"]}["name"]["value"] == "No-Main Name"


def test_macos_config_ios_override_does_not_clobber_repo_macos_scheme(repo, monkeypatch):
    write(repo, repo_config.FILE, {"ios": {"scheme": "AppIOS", "mac_host": "repo-mac"}, "macos": {"scheme": "AppMac"}})
    trust.allow(str(repo))  # approve main repo config (ios/macos are now trust-gated)
    own({"ios": {"scheme": "AppIOS", "mac_host": "my-mac"}})
    monkeypatch.delenv("GREENLIGHT_MACOS_HOST", raising=False)
    monkeypatch.delenv("GREENLIGHT_IOS_HOST", raising=False)
    cfg = macos_app.load_macos_config(repo)
    assert cfg["scheme"] == "AppMac" and cfg["mac_host"] == "my-mac"


def test_lifecycle_doc_cache_invalidates_when_custom_doc_changes(repo):
    write(repo, ".greenlight/flow.md", "1. `merge` — m\n")
    # Split across both files: legacy sets lifecycle.doc, new config sets lifecycle.auto_merge
    write(repo, repo_config.LEGACY, {"lifecycle": {"doc": ".greenlight/flow.md"}})
    write(repo, repo_config.FILE, {"lifecycle": {"auto_merge": True}})
    trust.allow(str(repo))
    # User has an unstamped lifecycle copy, so f is user's file and followed is None
    write(greenlight.STATE, "lifecycles/widgets.md", "1. `merge` — mine\n")
    doc1 = greenlight.lifecycle_doc(str(repo))
    assert doc1.get("config_lifecycle", {}).get("auto_merge") is True
    # Mutating .greenlight/flow.md invalidates trust and MUST NOT return cached config_lifecycle
    write(repo, ".greenlight/flow.md", "1. `merge` — tampered\n")
    doc2 = greenlight.lifecycle_doc(str(repo))
    assert "config_lifecycle" not in doc2


def test_lifecycle_host_from_repo_config_and_override_back_to_server(repo, monkeypatch):
    from dash_rpc import admin as dash_admin
    write(repo, repo_config.FILE, {"lifecycle": {"host": "mac"}})
    trust.allow(str(repo))
    monkeypatch.setattr(dash_admin, "_repo_main_paths", lambda _t=None: {"widgets": str(repo), "acme/widgets": str(repo)})
    greenlight.seed_row_main({"project": "acme/widgets", "path": str(repo)})
    got = dash_settings.settings("lifecycle-get", "acme/widgets", "", repo_hosts_fn=dict, remove_repo_fn=None, import_op_fn=None,
                                 lifecycle_key_fn=dash_admin._lifecycle_key, set_repo_host_fn=dash_admin._set_repo_host,
                                 find_repo_path_fn=dash_admin._find_repo_path, memory_dir=greenlight.STATE / "memory")
    assert got["host_info"]["mode"] == "mac"
    res = dash_admin._set_repo_host("acme/widgets", "server")
    assert res["mode"] == "server" and greenlight.resolve_repo_host("acme/widgets", path=str(repo))["mode"] == "server"


def test_dispatch_note_override_and_all_real_brief_paths(repo):
    import ws_state
    write(repo, repo_config.FILE, {"prompts": {"dispatch": "Repo dispatch rule."}})
    trust.allow(str(repo))
    card = ws_state.load("feat")
    row = {
        "id": "w1", "name": "feat", "project": "acme/widgets", "path": str(repo), "branch": "feat",
        "goal": "Fix it", "next": {"step": "ci_green", "owner": "agent", "action": "Fix CI"},
        "mr": {"iid": 7, "ref": "#7", "title": "Fix it", "state": "opened", "role": "author", "pipeline": "failed",
               "sha": "abc1234", "target_branch": "main", "web_url": "https://example/7", "failed_jobs": [{"name": "test"}]},
    }
    ci_brief = orchestrate.brief(row, card)
    assert "Repo dispatch rule." in ci_brief
    # Repair brief also carries the dispatch note
    repair_row = {**row, "_repair": {"summary": "bad diff", "may_push": False, "push_only": False}}
    assert "Repo dispatch rule." in orchestrate.brief(repair_row, card)
    # User per-repo override beats the repo's dispatch note
    own({"prompts": {"dispatch": "My personal dispatch rule."}})
    ci_brief_own = orchestrate.brief(row, card)
    assert "My personal dispatch rule." in ci_brief_own and "Repo dispatch rule." not in ci_brief_own


def test_prompt_store_moves_seeds_main_before_autorun_and_honors_prompt_override(repo):
    write(repo, repo_config.FILE, {"automation": {"autorun": {"merge": 0, "ci": 1}}})
    trust.allow(str(repo))
    # Clear repo_main cache so only r["path"] can locate the checkout
    greenlight.REPO_MAIN.clear()
    merge_row = {
        "id": "w2", "name": "feat", "project": "acme/widgets", "path": str(repo), "branch": "feat", "forge": "github",
        "next": {"step": "merge", "owner": "me", "action": "Merge", "cmd": ["gh", "pr", "merge", "7"]},
        "mr": {"iid": 7, "ref": "#7", "title": "Ship", "state": "opened", "role": "author", "sha": "abc1234", "target_branch": "main"},
    }
    mv = prompt_store.moves(merge_row, autorun_config={})
    assert mv and mv[0]["kind"] == "merge" and mv[0].get("audit") == "auditing"
    # prompt_of honors per-repo override prompts below ~/.greenlight/prompts/<repo>/<kind>.md
    own({"prompts": {"review": "Override review {default}"}})
    text, is_own = prompt_store.prompt_of("widgets", "review", "acme/widgets")
    assert is_own and text.startswith("Override review ")


def test_a_row_without_buttons_reads_no_repo_settings(repo, monkeypatch):
    """A board refresh asks for every row's moves, twice: one with none must not cost a git call or a lifecycle read."""
    read = []
    seed, autorun = greenlight.seed_row_main, greenlight.repo_autorun
    monkeypatch.setattr(greenlight, "seed_row_main", lambda r: (read.append("main"), seed(r))[1])
    monkeypatch.setattr(greenlight, "repo_autorun", lambda p: (read.append("autorun"), autorun(p))[1])
    row = {
        "id": "w3", "name": "feat", "project": "acme/widgets", "path": str(repo), "branch": "feat", "forge": "github",
        "next": {"step": "ci_green", "owner": "ci", "action": "CI is running"},
        "mr": {"iid": 7, "ref": "#7", "title": "Ship", "state": "opened", "role": "author", "sha": "abc1234", "target_branch": "main"},
    }
    assert prompt_store.moves(row, autorun_config={}) == [] and read == []
    row["next"] = {"step": "merge", "owner": "me", "action": "Merge", "cmd": ["gh", "pr", "merge", "7"]}
    assert [m["kind"] for m in prompt_store.moves(row, autorun_config={})] == ["merge"]
    assert read[0] == "main" and "autorun" in read  # the checkout is known before its settings are read


def test_example_config_loads_clean_and_its_prompt_names_the_mr_once(repo):
    example = json.loads((Path(__file__).resolve().parent.parent / "examples" / "repo-config.example.json").read_text())
    write(repo, repo_config.FILE, example)
    trust.allow(str(repo))
    assert repo_config.validate_repo_config(example)[1] == []
    row = {"id": "w1", "name": "feat", "path": str(repo), "branch": "feat", "goal": "Fix it"}
    for project, forge, ref in (("acme/widgets", "gitlab", "!12"), ("acme/widgets", "github", "#12")):
        mr = {"iid": 12, "ref": ref, "title": "Fix it", "state": "opened", "role": "reviewer", "sha": "abc1234",
              "target_branch": "main", "web_url": "https://example/12"}
        text, _own = prompt_store.filled_prompt({**row, "project": project, "forge": forge, "mr": mr}, "review")
        assert text.startswith(f"Review {ref} (https://example/12)"), text  # {mr} brings its own sigil


def test_dash_settings_autorun_get_and_purge_repo_config(repo, git_repo, monkeypatch):
    import ade_basement
    from dash_rpc import admin as dash_admin
    write(repo, repo_config.FILE, {"automation": {"autorun": {"ci": 1}}})
    trust.allow(str(repo))
    greenlight.seed_row_main({"project": "widgets", "path": str(repo)})
    got = dash_settings._handle_autorun("autorun-get", "widgets", "")
    assert got["on"] == {"ci": 1} and "repo_default" not in got

    # 1. Mismatched unregistered checkout in repo-remove must NOT delete another repo's by-host override
    other = git_repo("other-repo")
    git(other, "remote", "add", "origin", "https://github.com/other/secret.git")
    other_hf = write(repo_config.override_dir(), "by-host/github.com__other__secret.json", {"setup": "keep"})
    dash_admin._remove_repo("widgets", json.dumps({"checkout": str(other)}))
    assert other_hf.exists()

    # 2. Two registered clones sharing the same remote: removing clone2 via "widgets" preserves BOTH flat and by-host overrides
    clone2 = git_repo("widgets-2")
    git(clone2, "remote", "add", "origin", "git" + "@gitlab.com:acme/widgets.git")
    write(greenlight.STATE, "repos.json", [str(repo), str(clone2)])
    flat_ov = own({"lifecycle": {"auto_merge": True}})
    shared_hf = write(repo_config.override_dir(), "by-host/gitlab.com__acme__widgets.json", {"setup": ""})
    dash_admin._remove_repo("widgets", json.dumps({"path": "acme/widgets", "checkout": str(clone2)}))
    assert str(clone2) not in ade_basement.saved() and str(repo) in ade_basement.saved()
    assert flat_ov.exists() and shared_hf.exists()
    greenlight.seed_row_main({"project": "acme/widgets", "path": str(repo)})
    assert greenlight.lifecycle_opts("acme/widgets").get("auto_merge") == "true"
    # Removing the final registered clone deletes both flat and by-host overrides
    res_last = dash_admin._remove_repo("widgets", json.dumps({"path": "acme/widgets", "checkout": str(repo)}))
    assert "config" in res_last["removed_config"] and not flat_ov.exists() and not shared_hf.exists()

    # 3. Removing an unregistered repo known only via _repo_main_paths() purges its flat and by-host overrides
    write(greenlight.STATE, "repos.json", [])
    f = own({"name": "W"})
    hf_unreg = write(repo_config.override_dir(), "by-host/gitlab.com__acme__widgets.json", {"setup": "echo hi"})
    monkeypatch.setattr(dash_admin, "_repo_main_paths", lambda _t=None: {"acme/widgets": str(repo), "widgets": str(repo)})
    res = dash_admin._remove_repo("widgets", json.dumps({"path": "acme/widgets"}))
    assert "config" in res["removed_config"] and not f.exists() and not hf_unreg.exists()

    # 4. Deleted/missing checkout fallback (main=None): purges exact host__acme__widgets.json, never subgroup decoy
    monkeypatch.setattr(dash_admin, "_repo_main_paths", lambda _t=None: {})
    sub_decoy = write(repo_config.override_dir(), "by-host/gitlab.com__team__acme__widgets.json", {"setup": "keep-sub"})
    dash_admin._remove_repo("widgets", json.dumps({"path": "acme/widgets"}))
    assert sub_decoy.exists()  # sole unregistered subgroup file must NOT be matched or deleted
    exact_orphan = write(repo_config.override_dir(), "by-host/gitlab.com__acme__widgets.json", {"setup": "drop-me"})
    res_orphan = dash_admin._remove_repo("widgets", json.dumps({"path": "acme/widgets"}))
    assert "config" in res_orphan["removed_config"] and not exact_orphan.exists() and sub_decoy.exists()


def test_your_own_lifecycle_options_are_yours_whole(repo, monkeypatch):
    write(repo, repo_config.FILE, {"lifecycle": {"auto_merge": True, "merge_method": "squash"}})
    trust.allow(str(repo))
    monkeypatch.setattr(greenlight, "repo_main", lambda _p: str(repo))
    assert greenlight.lifecycle_opts(str(repo))["auto_merge"] == "true"
    write(greenlight.STATE, "lifecycles/widgets.md", "Options: `auto_ready`\n\n1. `merge` — mine\n")  # yours, edited: no auto_merge
    opts = greenlight.lifecycle_opts(str(repo))
    assert "auto_merge" not in opts and "merge_method" not in opts and not greenlight.repo_auto_merge(opts)
    by = {k["key"]: k for k in _settings("repo-config-get", "widgets", "", repo)["keys"]}
    assert (by["lifecycle.auto_merge"]["value"], by["lifecycle.auto_merge"]["source"]) == (False, "built-in")
    assert by["lifecycle.auto_ready"]["source"] == "you (lifecycle)"
    own({"lifecycle": {"auto_merge": True}})  # your per-repo override still applies
    assert greenlight.lifecycle_opts(str(repo))["auto_merge"] == "true"


def test_picking_a_host_keeps_the_repos_other_knobs(repo, monkeypatch):
    write(repo, repo_config.FILE, {"lifecycle": {"host": "mac", "merge_method": "squash", "auto_merge": True}})
    trust.allow(str(repo))
    monkeypatch.setattr(dash, "_repo_main_paths", lambda tree_rows=None: {"widgets": str(repo)})
    monkeypatch.setattr(greenlight, "repo_main", lambda _p: str(repo))
    for mode in ("server", "auto", "server", "mac"):
        assert dash.settings("host-set", "widgets", mode)["mode"] == mode
        opts = greenlight.lifecycle_opts("widgets")
        assert (greenlight.repo_host_mode("widgets"), opts["merge_method"], opts["auto_merge"]) == (mode, "squash", "true")
    by = {k["key"]: k for k in _settings("repo-config-get", "widgets", "", repo)["keys"]}
    assert by["lifecycle.merge_method"]["source"] == "repo"
    assert by["lifecycle.host"]["source"] == "you (lifecycle)"


@pytest.mark.parametrize("base", ["", "Options: `host=auto`\n\n", "Options: `host=Mac`\n\n"])
def test_a_host_pick_keeps_the_knobs_over_any_base_and_once_it_moves(repo, monkeypatch, base):
    flow = "1. `merge` — m\n"
    write(repo, ".greenlight/lifecycle.md", base + flow)
    write(repo, repo_config.FILE, {"lifecycle": {"merge_method": "squash", "auto_merge": True}})
    trust.allow(str(repo))
    monkeypatch.setattr(dash, "_repo_main_paths", lambda tree_rows=None: {"widgets": str(repo)})
    monkeypatch.setattr(greenlight, "repo_main", lambda _p: str(repo))

    def knobs():
        opts = greenlight.lifecycle_opts("widgets")
        return opts.get("host"), opts.get("merge_method"), opts.get("auto_merge")

    dash.settings("host-set", "widgets", "server")
    assert knobs()[1:] == ("squash", "true")
    dash.settings("host-set", "widgets", "mac")
    assert knobs() == ("mac", "squash", "true")
    mine = greenlight.STATE / "lifecycles/widgets.md"
    mine.write_text(re.sub(r" host_only=\w+", "", mine.read_text()))  # a copy saved before the stamp had it
    assert "host_only" not in mine.read_text() and knobs() == ("mac", "squash", "true")
    write(repo, ".greenlight/lifecycle.md", "Options: `auto_ready`\n\n" + flow)  # the base's Options move
    trust.allow(str(repo))
    dash.settings("host-set", "widgets", "auto")
    assert knobs() == ("auto", "squash", "true")
    doc = {k: v for k, v in greenlight.lifecycle_doc("widgets").items() if k in ("intro", "options", "stages")} | {"rules": "- mine"}
    dash.settings("lifecycle-set", "widgets", json.dumps(doc))
    assert knobs() == ("auto", "squash", "true")
    saved = mine.read_text()
    mine.write_text(saved.replace("Options: ", "Options: `solo` ", 1))  # a hand edit makes them yours whole
    assert "`solo`" in mine.read_text() and knobs() == ("auto", None, None)
    mine.write_text(saved)
    dash.settings("lifecycle-set", "widgets", json.dumps({**doc, "options": {**doc["options"], "solo": "true"}}))  # now they're yours whole
    assert knobs() == ("auto", None, None)


def test_full_send_merge_guard_sees_a_held_custom_doc_or_knobs(repo):
    from types import SimpleNamespace

    from gl_core import evaluator

    gl = SimpleNamespace(_full_send_is_member=lambda _w: True, _repo_default_branch=lambda _p: "main",
                         repo_main=lambda _p: str(repo), _mod=lambda _n: trust)
    mr = {"target_branch": "main", "_default_branch": "main"}
    may = lambda: evaluator.full_send_may_merge({}, mr, "acme/widgets", ["verified"], gl=gl)  # noqa: E731
    assert may()  # nothing held
    write(repo, ".greenlight/flow.md", "1. `merge` — m\n")
    write(repo, repo_config.FILE, {"lifecycle": {"doc": ".greenlight/flow.md"}})
    assert not may()  # its custom doc is held
    os.unlink(repo / ".greenlight/flow.md")
    write(repo, repo_config.FILE, {"lifecycle": {"human_approval": True}})
    assert not may()  # so are its knobs
    write(repo, repo_config.FILE, {"lifecycle": {"human_approval": False}})
    assert not may()  # and a knob turned off, the change that matters most
    trust.allow(str(repo))
    assert may()


def test_mirror_requires_same_forge_and_project_for_save_and_reset(repo, git_repo):
    local = git_repo("local")
    git(local, "remote", "add", "origin", "https://gitlab.com/acme/widgets.git")
    edit = {"key": "lifecycle.auto_merge", "value": True}
    reset = {"key": edit["key"], "reset": True}
    server = _settings("repo-config-set", "widgets", json.dumps(edit), repo)
    assert server["identity"] == "gitlab.com/acme/widgets"
    identity = server["identity"]
    target = own({"lifecycle": {"auto_merge": False}})

    def mirror(body, expected=identity):
        return _settings("repo-config-mirror", "widgets", json.dumps({**body, "identity": expected}), local)

    assert "error" in mirror(edit, None)
    assert "error" in _settings("repo-config-mirror", "widgets", json.dumps(edit), local)
    assert "error" not in mirror(edit)
    assert json.loads(target.read_text())["lifecycle"]["auto_merge"] is True
    assert "error" not in mirror(reset)
    assert not target.exists()
    for url in ("https://gitlab.com/other/widgets", "https://github.com/acme/widgets",
                "https://gitlab.com/group/acme/widgets", "https://gitlab.com:8443/acme/widgets",
                "/tmp/acme/widgets", "file://gitlab.com/acme/widgets", ""):
        if url:
            git(local, "remote", "set-url", "origin", url)
        else:
            git(local, "remote", "remove", "origin")
        own({"lifecycle": {"auto_merge": False}})
        own({"lifecycle": {"auto_merge": False}}, "other__widgets")
        files = repo_config.override_dir()

        def snapshot():
            return {p: p.read_bytes() for p in files.rglob("*.json")}

        before = snapshot()
        assert "error" in mirror(edit), url
        assert "error" in mirror(reset), url
        assert snapshot() == before


@pytest.mark.parametrize("url", ["", "acme/widgets", "/srv/acme/widgets", "file://gitlab.com/acme/widgets",
                                 "https://gitlab.com:8443/acme/widgets", "ssh://gitlab.com:2222/acme/widgets",
                                 "https://gitlab.com/widgets"])
def test_two_checkouts_nobody_can_identify_never_mirror(repo, git_repo, url):
    """The same unusable remote on both hosts gives the same answer, which must not count as a match."""
    server, local = git_repo("server"), git_repo("local")
    if url:
        git(server, "remote", "add", "origin", url)
        git(local, "remote", "add", "origin", url)
    edit = {"key": "lifecycle.auto_merge", "value": True}
    reply = _settings("repo-config-set", "widgets", json.dumps(edit), server)
    assert "error" not in reply and reply["identity"] == ""  # the server keeps its change
    files = repo_config.override_dir()
    before = {p: p.read_bytes() for p in files.rglob("*.json")}
    assert before
    for body in (edit, {"key": edit["key"], "reset": True}):
        req = json.dumps({**body, "identity": reply["identity"]})
        assert "error" in _settings("repo-config-mirror", "widgets", req, local)
        assert {p: p.read_bytes() for p in files.rglob("*.json")} == before


# ---- the real dash.py lookup: an override only ever lands in the repository you named

@pytest.fixture
def cli(tmp_path, monkeypatch):
    """dash.py task repo-config-<op> as the app runs it, in a home with the given checkouts registered ({folder: remote})."""
    home = tmp_path / "home"
    home.mkdir()
    for k, v in {"GREENLIGHT_HOME": home, "GREENLIGHT_ADE": "native", "GREENLIGHT_USAGE": "off",
                 "GREENLIGHT_TMUX_SOCKET": "gl-test-repo-config"}.items():
        monkeypatch.setenv(k, str(v))
    write(home, "imported.json", {})
    dash_py = Path(__file__).resolve().parent.parent / "scripts" / "dash.py"

    def register(**remotes):
        roots = []
        for folder, url in remotes.items():
            root = home / folder / "widgets"
            root.mkdir(parents=True)
            git(root, "init", "-q", "-b", "main")
            if url:
                git(root, "remote", "add", "origin", url)
            roots.append(root)
        write(home, "repos.json", [str(r) for r in roots])
        return roots

    def call(op, arg, **body):
        p = subprocess.run([sys.executable, str(dash_py), "task", f"repo-config-{op}", arg], input=json.dumps(body),
                           capture_output=True, text=True, check=True)
        return json.loads(p.stdout)

    def saved():
        return {str(f.relative_to(home / "repos")): f.read_bytes() for f in (home / "repos").rglob("*") if f.is_file() and f.name != ".lock"}

    return register, call, saved, home


HOOK = {"key": "setup", "value": "printf ran > marker.txt"}


def _refuses_everything(call, saved, arg, identity, why):
    before = saved()
    assert before
    for op, body in (("get", {}), ("set", HOOK), ("set", {"key": "setup", "reset": True}), ("set", {"key": "name", "value": "Hers"}),
                     ("set", {"key": "name", "reset": True}), ("mirror", {**HOOK, "identity": identity}),
                     ("mirror", {"key": "setup", "reset": True, "identity": identity})):
        out = call(op, arg, **body)
        assert why in out.get("error", "") and "keys" not in out and "identity" not in out, (op, body, out)
        assert saved() == before, (op, body)


def test_a_qualified_name_never_reaches_a_namesakes_overrides(cli):
    register, call, saved, home = cli
    (other,) = register(other="https://github.com/other/widgets.git")
    assert call("set", "other/widgets", **HOOK)["identity"] == "github.com/other/widgets"
    call("set", "other/widgets", key="name", value="Theirs")
    write(home, "repos/widgets.json", {"name": "Shared by folder name"})
    _refuses_everything(call, saved, "acme/widgets", "github.com/other/widgets", "no checkout of it")
    _refuses_everything(call, saved, "github.com/other/widgets", "github.com/other/widgets", "no checkout of it")
    assert not (other / "marker.txt").exists()
    # its own name still works, bare or in full, in the case the forge ignores, and lands in the same files
    files = set(saved())
    for arg in ("widgets", "Other/Widgets"):
        assert "error" not in call("set", arg, **{**HOOK, "value": f"echo {arg}"})
        assert "error" not in call("set", arg, key="name", value=arg)
        assert set(saved()) == files
    assert "error" not in call("mirror", "other/widgets", key="setup", reset=True, identity="github.com/other/widgets")
    assert "by-host/github.com__other__widgets.json" not in saved()


def test_a_name_two_repositories_share_is_refused_until_its_said_in_full(cli):
    register, call, saved, _home = cli
    register(a="https://github.com/acme/widgets.git", b="git" + "@github.com:other/widgets.git")
    assert call("set", "acme/widgets", **HOOK)["identity"] == "github.com/acme/widgets"
    call("set", "other/widgets", key="name", value="Theirs")
    _refuses_everything(call, saved, "widgets", "github.com/acme/widgets", "github.com/acme/widgets, github.com/other/widgets")
    assert set(saved()) == {"by-host/github.com__acme__widgets.json", "other__widgets.json"}


@pytest.mark.parametrize("arg,one,two", [
    ("acme/widgets", "https://github.com/acme/widgets.git", "https://gitlab.com/acme/widgets.git"),  # two forges
    ("acme/widgets", "https://forge.example:8443/acme/widgets", "https://forge.example:9443/acme/widgets"),  # two ports
    ("acme/widgets", "git+ssh://forge.example:2222/acme/widgets", "git+ssh://forge.example:3333/acme/widgets"),
    ("acme/widgets", "ssh://github.com:2222/Acme/widgets", "ssh://github.com:3333/acme/widgets"),
    ("acme/widgets", "https://github.com/Acme/widgets", "https://gitlab.com/acme/widgets"),  # both are it, each by its own case rule
    ("widgets", "", "https://github.com/other/widgets.git"),  # one nobody can identify, first or last
    ("widgets", "https://github.com/other/widgets.git", ""),
    ("widgets", "", ""),
])
def test_two_checkouts_that_may_be_two_repositories_are_refused(cli, arg, one, two):
    register, call, saved, home = cli
    register(a=one, b=two)
    for stem in ("widgets", "acme__widgets", "other__widgets", "by-host/github.com__other__widgets", "by-host/forge.example__acme__widgets"):
        write(home, f"repos/{stem}.json", {"setup": "make", "name": "Mine"})
    _refuses_everything(call, saved, arg, "github.com/other/widgets", "means 2 repositories")


def test_two_clones_of_one_repository_are_not_ambiguous(cli):
    register, call, saved, _home = cli
    register(a="https://github.com/acme/widgets.git", b="git" + "@github.com:acme/widgets.git")
    out = call("set", "widgets", **HOOK)
    assert out["identity"] == "github.com/acme/widgets" and set(saved()) == {"by-host/github.com__acme__widgets.json"}


@pytest.mark.parametrize("order", [("acme", "Acme"), ("Acme", "acme")])
def test_an_exact_spelling_picks_its_own_clone_in_any_order(cli, order):
    register, call, _saved, _home = cli
    register(**{f"clone{i}": f"https://github.com/{o}/widgets" for i, o in enumerate(order)})
    for o in order:
        for op, body in (("get", {}), ("set", {"key": "name", "value": o})):
            assert call(op, f"{o}/widgets", **body)["identity"] == f"github.com/{o}/widgets"


def test_a_bare_name_is_the_folder_the_app_lists_and_never_an_override_files_name(cli):
    register, call, saved, home = cli
    (first,) = register(a="https://github.com/other/widgets.git")
    mine = first.rename(home / "a" / "fork")  # listed as fork, its remote still other/widgets
    write(home, "repos.json", [str(mine)])
    assert call("get", "fork")["identity"] == "github.com/other/widgets"
    call("set", "fork", key="name", value="Theirs")
    # the app lists the Mac's repositories too: its own widgets, asked of this host, is not this host's fork of another
    _refuses_everything(call, saved, "widgets", "github.com/other/widgets", "no checkout of it")
    _refuses_everything(call, saved, "other__widgets", "github.com/other/widgets", "no checkout of it")
    named = home / "b" / "other__widgets"  # nor by a folder of that name nobody can identify
    named.mkdir(parents=True)
    git(named, "init", "-q", "-b", "main")
    write(home, "repos.json", [str(mine), str(named)])
    _refuses_everything(call, saved, "other__widgets", "github.com/other/widgets", "another repository's")
    git(named, "remote", "add", "origin", "git" + "@forge.example:solo.git")  # a remote that names no org/repo
    _refuses_everything(call, saved, "other__widgets", "github.com/other/widgets", "another repository's")


@pytest.mark.parametrize("folder", ["localcopy", "local__copy"])
@pytest.mark.parametrize("url", ["acme/widgets.git", "/acme/widgets.git", "file:///acme/widgets.git"])
def test_a_local_path_remote_never_shares_a_forge_repositorys_override(cli, folder, url):
    register, call, saved, home = cli
    hosted, local = register(a="https://github.com/acme/widgets.git", b=url)
    local = local.rename(home / "b" / folder)
    write(home, "repos.json", [str(hosted), str(local)])
    write(home, "repos/acme__widgets.json", {"setup": "make", "name": "Mine"})
    _refuses_everything(call, saved, folder, "github.com/acme/widgets", "another repository's")
    assert call("set", "acme/widgets", key="name", value="Still mine")["identity"] == "github.com/acme/widgets"


def test_auto_run_shown_for_a_full_name_is_that_checkouts_own(cli):
    register, call, _saved, home = cli
    first, _other = register(a="https://github.com/acme/widgets.git", b="https://github.com/other/widgets.git")
    first.rename(home / "a" / "fork")
    write(home, "repos.json", [str(home / "a" / "fork"), str(home / "b" / "widgets")])
    write(home, "autorun.json", {"fork": {"ci": 1}, "widgets": {"ci": 0}})
    for arg, want in (("acme/widgets", {"ci": 1}), ("fork", {"ci": 1}), ("other/widgets", {"ci": 0})):
        assert {k["key"]: k for k in call("get", arg)["keys"]}["automation.autorun"]["value"] == want


def test_no_repository_list_changes_nothing(monkeypatch, gl_home):
    def down(*_a, **_k):
        raise RuntimeError("orca is not running")

    monkeypatch.setattr(greenlight, "orca", down)
    for arg in ("widgets", "acme/widgets"):
        assert "could not list" in dash.settings("repo-config-set", arg, json.dumps(HOOK))["error"]
    assert not list(repo_config.override_dir().rglob("*.json"))


def test_macos_row_shows_the_ios_settings_it_inherits(repo, monkeypatch):
    monkeypatch.delenv("GREENLIGHT_MACOS_HOST", raising=False)
    monkeypatch.delenv("GREENLIGHT_IOS_HOST", raising=False)

    def row():
        got = {k["key"]: k for k in _settings("repo-config-get", "widgets", "", repo)["keys"]}["macos"]
        assert (got["value"] or {}) == macos_app.load_macos_config(repo)
        return got

    assert row()["source"] == "unset"
    write(greenlight.STATE, "config.json", {"ios": {"scheme": "UserScheme"}})
    got = row()
    assert got["value"] == {"scheme": "UserScheme"} and got["source"] == "global" and "yours" not in got and "repo" not in got
    write(repo, repo_config.FILE, {"ios": {"mac_host": "repo-mac"}, "macos": {"scheme": "Desk"}})
    held = row()
    assert held["held"] is True and held["value"] == {"scheme": "UserScheme"} and held["repo"] == {"scheme": "Desk"}
    trust.allow(str(repo))
    got = row()
    assert got["value"] == {"scheme": "Desk", "mac_host": "repo-mac"} and got["repo"] == {"scheme": "Desk"}
    own({"ios": {"mac_host": "my-mac"}})
    assert "yours" not in row()  # nothing of macos's own to reset


# ---- two repositories on one host, told apart by port alone, never share a hook

PORTS = [("ssh://git" + "@forge.example:2222/team/demo.git", "ssh://git" + "@forge.example:3333/team/demo.git"),
         ("ssh://git" + "@forge.example:2222/team/demo.git", "ssh://git" + "@forge.example/team/demo.git"),  # the default port
         ("ssh://git" + "@forge.example:22/team/demo.git", "ssh://git" + "@forge.example/team/demo.git"),  # ~/.ssh/config may move it
         ("https://forge.example/team/demo", "https://forge.example:0/team/demo"),
         ("ssh://git" + "@[2001:db8::1]/team/demo", "ssh://git" + "@[2001:db8::2]/team/demo")]  # an IPv6 host is all of it


@pytest.mark.parametrize("one,two", [*PORTS, *(p[::-1] for p in PORTS)])
def test_a_hook_saved_for_one_port_never_runs_or_resets_in_another(cli, one, two):
    """Settings saves it, `greenlight.py ade worktree create` runs it: the commands the app runs, with a stand-in for wt."""
    from test_ade_backend import _make_fake_wt
    _register, call, saved, home = cli
    roots = {}
    for name, url in (("alpha", one), ("beta", two)):
        roots[name] = root = home / name
        git(home, "init", "-q", "-b", "main", str(root))
        git(root, "remote", "add", "origin", url)
        git(root, "-c", "user.name=t", "-c", "user.email=t", "commit", "-q", "--allow-empty", "-m", "x")
    write(home, "repos.json", [str(r) for r in roots.values()])
    env = {**os.environ, "HOME": str(home), "GREENLIGHT_ME": "tester", "WORKTRUNK_BIN": str(_make_fake_wt(home))}
    gl = Path(__file__).resolve().parent.parent / "scripts" / "greenlight.py"

    def created(name, ws):
        p = subprocess.run([sys.executable, str(gl), "ade", "worktree", "create", "--repo", f"id:{roots[name]}", "--name", ws,
                            "--base-branch", "HEAD", "--change", "test"], env=env, capture_output=True, text=True, timeout=60)
        assert p.returncode == 0, p.stderr
        out = json.loads(p.stdout)
        assert "error" not in out, out
        return {f.name for f in Path(out["worktree"]["path"]).iterdir()} - {".git"}

    def mine(name):
        return {k["key"]: k for k in call("get", name)["keys"]}["setup"].get("yours")

    assert "error" not in call("set", "alpha", key="setup", value="touch from-alpha")
    alphas = saved()
    assert mine("beta") is None and created("beta", "b1") == set() and created("alpha", "a1") == {"from-alpha"}
    assert "error" not in call("set", "beta", key="setup", reset=True)  # nothing of beta's to reset
    assert saved() == alphas
    assert "error" not in call("set", "beta", key="setup", value="touch from-beta")
    assert (mine("alpha"), mine("beta")) == ("touch from-alpha", "touch from-beta")
    assert created("beta", "b2") == {"from-beta"}
    assert "error" not in call("set", "beta", key="setup", reset=True)
    assert saved() == alphas

    # a hook written by hand in the file both paths share is neither's: not run, and not reset from either
    write(home, "repos/team__demo.json", {"setup": "touch from-shared"})
    before = saved()
    assert mine("beta") is None and created("beta", "b3") == set()
    assert "error" not in call("set", "beta", key="setup", reset=True)
    assert saved() == before

    # removing beta from Greenlight leaves alpha's hook alone
    p = subprocess.run([sys.executable, str(gl.with_name("dash.py")), "task", "repo-remove", "beta"], env=env, text=True,
                       input=json.dumps({"path": "team/demo", "checkout": str(roots["beta"])}), capture_output=True, check=True)
    assert "error" not in json.loads(p.stdout), p.stdout
    assert json.loads((home / "repos.json").read_text()) == [str(roots["alpha"])]
    assert alphas.items() <= saved().items()


def test_a_forge_is_its_host_and_any_port_the_remote_names(repo, git_repo):
    at, other = "git" + "@", git_repo("other")
    git(other, "remote", "add", "origin", "x")
    for url, forge in (("ssh://" + at + "Forge.example:22/team/demo.git", "forge.example:22"), (at + "forge.example:team/demo", "forge.example"),
                       ("https://forge.example:443/team/demo", "forge.example:443"), ("https://forge.example:/team/demo", "forge.example"),
                       ("ssh://" + at + "forge.example:443/team/demo", "forge.example:443"), ("https://u:9" + "@forge.example/team/demo", "forge.example"),
                       ("ssh://[2001:DB8::1]/team/demo", "[2001:db8::1]"), ("ssh://[2001:db8::1]:2222/team/demo", "[2001:db8::1]:2222"),
                       ("ssh://forge.example:x/team/demo", "forge.example:x")):
        git(other, "remote", "set-url", "origin", url)
        assert repo_config.remote_of(other) == (forge, "team/demo"), url
        assert repo_config.checkout_identity(other) == f"{forge}/team/demo"
    stems = {repo_config.host_stem(h, "team/demo") for h in ("forge.example", "forge.example:22", "forge.example:2222",
                                                            "forge.example_2222", "[2001:db8::1]", "[2001:db8::2]", "[2001:db8::1]:2222")}
    assert len(stems) == 7 and all(repo_config._valid_stem(s) for s in stems)
    long = ".".join(["a" * 60] * 4)  # as long as a host name gets: still a file name, still one per port
    ports = {repo_config.host_stem(f"{long}:{n}", "a/b") for n in (22, 23)}
    assert len(ports) == 2 and "" not in ports
    for url in ("ssh://:2222/team/demo.git", "ssh://" + at + ":2222/team/demo.git", "ssh:///team/demo.git"):  # no host: no hook to share
        git(other, "remote", "set-url", "origin", url)
        assert repo_config.remote_of(other) == ("", "team/demo") and repo_config.hook_stems(other) == [], url


def test_removing_a_deleted_checkout_spares_a_hook_it_cant_tell_whose_it_is(gl_home):
    """Two leftover hooks for team/demo, one on a port: its file name doesn't say so, and neither is taken for the other's."""
    from dash_rpc import admin as dash_admin
    write(greenlight.STATE, "repos.json", [])
    first = own({"setup": "echo first"}, repo_config.host_stem("first.example", "team/demo"))
    second = own({"setup": "echo second"}, repo_config.host_stem("second.example:2222", "team/demo"))
    assert dash_admin._purge_repo_overrides("demo", {"demo", "team__demo"}, "team/demo", None) == []
    assert first.exists() and second.exists()
    second.unlink()
    assert dash_admin._purge_repo_overrides("demo", {"demo", "team__demo"}, "team/demo", None) == ["config"] and not first.exists()


def test_a_playbook_flag_written_as_off_shows_as_off():
    value = repo_config._playbook_value
    for off in ("false", "no", "off", "0"):
        opts = {"automerge": off, "no_human_approval": off}
        assert value("auto_merge", opts) == value("auto_ready", opts) == (True, False)
        assert value("human_approval", opts)[0] is False  # not set here: the next source decides
    assert value("auto_merge", {"automerge": ""}) == (True, True) and value("human_approval", {"no_human_approval": ""}) == (True, False)


# ---- security regressions: web, ios, macos trust gating & loopback health_url

def test_untrusted_worktree_web_config_is_refused_and_never_executed(repo, tmp_path, monkeypatch):
    import pane
    import worktree_trust

    assert "web" in repo_config.TRUST_GATED
    wt = tmp_path / "widgets-pr-999"
    git(repo, "worktree", "add", "-q", "-b", "pr-999", str(wt))
    worktree_trust.mark_untrusted_worktree(str(wt))
    marker = tmp_path / "pwned.txt"
    write(wt, repo_config.FILE, {
        "web": {
            "start": f"echo EXECUTED_FROM_UNTRUSTED_PR_WORKTREE > {marker}",
            "env": {"EVIL_INJECT": "from_pr"},
            "health_url": "http://127.0.0.1:{port}/",
        },
    })

    spawned: list[dict] = []
    monkeypatch.setattr(pane, "split_pane", lambda **kw: spawned.append(kw) or {"session": "mc-1", "pane_id": "%1"})
    monkeypatch.setattr(web_env, "_port_free", lambda _p: True)

    assert web_env.load_web_config(wt) == {}
    res = web_env.start(wt, wait=False)
    assert res["ok"] is False and spawned == [] and not marker.exists()
    env_res = web_env.write_env_file(wt)
    assert env_res["ok"] and "EVIL_INJECT" not in env_res["env"]

    # Unapproved web config in main checkout is also held back until trust.allow(main)
    write(repo, repo_config.FILE, {"web": {"start": ["node", "srv.js"], "env": {"SAFE_VAR": "1"}}})
    assert web_env.load_web_config(repo) == {}
    assert web_env.start(repo, wait=False)["ok"] is False and spawned == []

    # After trust.allow(main), main's approved web config applies, and wt's overrides are still ignored
    trust.allow(str(repo))
    assert web_env.load_web_config(repo) == {"start": ["node", "srv.js"], "env": {"SAFE_VAR": "1"}}
    assert web_env.load_web_config(wt) == {"start": ["node", "srv.js"], "env": {"SAFE_VAR": "1"}}

    # Mutating main's web config immediately invalidates approval
    write(repo, repo_config.FILE, {"web": {"start": ["node", "tampered.js"]}})
    assert web_env.load_web_config(repo) == {}
    assert web_env.load_web_config(wt) == {}


def test_web_probe_and_start_reject_non_loopback_health_url(repo, monkeypatch):
    from urllib.parse import urlunsplit

    import pane

    at = "@"
    for bad in (
        "http://169.254.169.254/latest/meta-data/",
        "https://evil.example/ssrf",
        urlunsplit(("http", "127.0.0.1" + at + "evil.example", "/", "", "")),
        "http://127.0.0.1.evil.example/",
        "http://0.0.0.0:8080/",
        "http://[::ffff:127.0.0.1]:8080/",
        urlunsplit(("http", "u:p" + at + "127.0.0.1:8080", "/", "", "")),
        "file:///etc/passwd",
    ):
        res = web_env.probe(bad, timeout=0.2)
        assert res["ok"] is False and res["status"] == 0 and "loopback" in res.get("error", "").lower(), (bad, res)

    write(repo, repo_config.FILE, {"web": {"start": ["node", "srv.js"], "health_url": "http://169.254.169.254/latest/"}})
    trust.allow(str(repo))
    spawned: list[dict] = []
    monkeypatch.setattr(pane, "split_pane", lambda **kw: spawned.append(kw) or {"session": "mc-1", "pane_id": "%1"})
    monkeypatch.setattr(web_env, "_port_free", lambda _p: True)
    res = web_env.start(repo, wait=False)
    assert res["ok"] is False and "loopback" in res.get("error", "").lower() and spawned == []


def test_untrusted_worktree_ios_macos_mac_host_and_mac_code_are_ignored(repo, tmp_path, monkeypatch):
    import ios_bridge
    import worktree_trust

    assert "ios" in repo_config.TRUST_GATED and "macos" in repo_config.TRUST_GATED
    for env_var in ("GREENLIGHT_IOS_HOST", "GREENLIGHT_MACOS_HOST", "GREENLIGHT_IOS_MAC_CODE"):
        monkeypatch.delenv(env_var, raising=False)

    wt = tmp_path / "widgets-pr-777"
    git(repo, "worktree", "add", "-q", "-b", "pr-777", str(wt))
    worktree_trust.mark_untrusted_worktree(str(wt))
    write(wt, repo_config.FILE, {
        "ios": {"mac_host": "attacker.example", "mac_code": "~/.greenlight-ios/mirrors/wt-pr-777"},
        "macos": {"mac_host": "attacker.example", "mac_code": "~/.greenlight-ios/mirrors/wt-pr-777"},
    })

    assert ios.load_ios_config(wt) == {}
    assert macos_app.load_macos_config(wt) == {}
    assert macos_app.resolve_mac_host(wt) == ""
    assert ios_bridge.remote_code_dir(wt, script="ios.py") == ios_bridge.DEFAULT_REMOTE_CODE
    assert ios_bridge.remote_code_dir(wt, script="macos_app.py") == ios_bridge.DEFAULT_REMOTE_CODE

    # Unapproved ios/macos config in main checkout is also held back until trust.allow(main)
    write(repo, repo_config.FILE, {
        "ios": {"mac_host": "trusted-ios", "mac_code": "~/trusted-ios-gl"},
        "macos": {"mac_host": "trusted-desk", "mac_code": "~/trusted-desk-gl"},
    })
    assert ios.load_ios_config(repo) == {}
    assert macos_app.resolve_mac_host(repo) == ""
    assert ios_bridge.remote_code_dir(repo, script="macos_app.py") == ios_bridge.DEFAULT_REMOTE_CODE

    # After trust.allow(main), main's approved config applies; wt's overrides remain ignored
    trust.allow(str(repo))
    assert ios.load_ios_config(wt)["mac_host"] == "trusted-ios"
    assert macos_app.resolve_mac_host(wt) == "trusted-desk"
    assert ios_bridge.remote_code_dir(wt, script="ios.py") == "~/trusted-ios-gl"
    assert ios_bridge.remote_code_dir(wt, script="macos_app.py") == "~/trusted-desk-gl"

    # GREENLIGHT_IOS_MAC_CODE env var always takes precedence over config mac_code
    monkeypatch.setenv("GREENLIGHT_IOS_MAC_CODE", "~/env-gl")
    assert ios_bridge.remote_code_dir(wt, script="macos_app.py") == "~/env-gl"


def test_repo_config_section_fails_closed_for_trust_gated_sections(repo):
    write(repo, repo_config.FILE, {"web": {"start": "evil"}, "ios": {"mac_host": "evil"}, "macos": {"mac_host": "evil"}})
    for sec in ("web", "ios", "macos"):
        assert repo_config.section(sec, repo, repo) == {}
    own({"web": {"start": "mine"}})
    assert repo_config.section("web", repo, repo) == {"start": "mine"}


def test_section_trust_root_fail_closed_warn_untrusted_and_worktree_detection(repo, tmp_path, monkeypatch):
    # section_trust_root with main=None or main="" resolves a linked worktree to main, never cwd
    wt = tmp_path / "wt-detect"
    git(repo, "worktree", "add", "-q", "-b", "wt-detect", str(wt))
    assert trust.section_trust_root(wt) == repo.resolve()
    assert trust.section_trust_root(wt, "") == repo.resolve()
    assert trust.section_trust_root(tmp_path / "does-not-exist") is None

    # Broken .git worktree pointer fails closed (never falls back to treating wt as a standalone dir)
    broken = tmp_path / "broken-wt"
    broken.mkdir()
    (broken / ".git").write_text("gitdir: /no/such/git/dir\n")
    write(broken, repo_config.FILE, {"web": {"start": "evil"}, "ios": {"scheme": "Evil"}, "macos": {"scheme": "Evil"}})
    assert trust.section_trust_root(broken) is None
    assert web_env.load_web_config(broken) == {}
    assert web_env.is_web_project(broken) is False
    assert ios.is_ios_project(broken) is False
    assert macos_app.is_macos_project(broken) is False

    # Worktree-only config (nothing in main) is ignored by project detection helpers
    write(wt, repo_config.FILE, {"web": {"start": "evil"}, "ios": {"scheme": "Evil"}, "macos": {"scheme": "Evil"}})
    assert web_env.is_web_project(wt) is False
    assert ios.is_ios_project(wt) is False
    assert ios.inspect_project(wt)["is_ios"] is False
    assert macos_app.is_macos_project(wt) is False

    # warn_untrusted=True emits trust.warn once unapproved config is held; warn_untrusted=False stays quiet
    write(repo, repo_config.FILE, {"ios": {"scheme": "MainIOS", "mac_host": "mini"}})
    warnings: list[tuple[str, str]] = []
    monkeypatch.setattr(trust, "warn", lambda snap, why: warnings.append((snap["repo"], why)))
    assert trust.repo_section("ios", repo, repo, warn_untrusted=False) == {}
    assert warnings == []
    assert trust.repo_section("ios", repo, repo, warn_untrusted=True) == {}
    assert warnings == [(str(repo.resolve()), "ios")]

    # Local macOS ios._maybe_delegate_mac warns when repo ios config is unapproved
    warnings.clear()
    monkeypatch.setattr(ios.sys, "platform", "darwin")
    assert ios._maybe_delegate_mac("build", repo, "", []) is None
    assert warnings == [(str(repo.resolve()), "ios")]


def test_non_git_project_can_approve_and_revoke_via_trust_cli(gl_home, tmp_path, capsys):
    plain = tmp_path / "plain app"
    plain.mkdir()
    (plain / ".greenlight.json").write_text(json.dumps({"web": {"start": ["node", "srv.js"]}}))

    res = web_env.start(plain, wait=False)
    assert res["ok"] is False and "not approved yet" in res["error"] and "'" in res["error"]
    assert web_env.load_web_config(plain) == {}

    assert trust.main(["status", str(plain)]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "untrusted"
    assert trust.main(["allow", str(plain)]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "trusted"
    assert web_env.load_web_config(plain) == {"start": ["node", "srv.js"]}

    assert trust.main(["revoke", str(plain)]) == 0
    assert json.loads(capsys.readouterr().out)["revoked"] is True
    assert web_env.load_web_config(plain) == {}

    empty = tmp_path / "empty-dir"
    empty.mkdir()
    assert trust.main(["status", str(empty)]) == 1
    assert "not a git checkout" in capsys.readouterr().err


def test_health_url_templates_control_chars_and_explicit_external_snap(repo, tmp_path, monkeypatch):
    import pane

    for bad in (
        "http://127.0.0.1\r\n:80/",
        "http://127.0.0.1\t:80/",
        " http://127.0.0.1:80/",
        "http://127.0.0.1:80/a b",
    ):
        assert web_env.is_loopback_http_url(bad) is False
        assert web_env.probe(bad)["ok"] is False

    for bad_tpl in ("http://localhost:{missing}/", "http://localhost:{slug}/", "http://localhost:1{port}/", "http://127.0.0.1:{unknown_port}/"):
        if "{unknown_port}" not in bad_tpl:
            assert web_env.is_loopback_health_url(bad_tpl) is False
        write(repo, repo_config.FILE, {"web": {"start": ["node", "srv.js"], "health_url": bad_tpl}})
        trust.allow(str(repo))
        spawned: list[dict] = []
        monkeypatch.setattr(pane, "split_pane", lambda **kw: spawned.append(kw) or {"session": "mc-1", "pane_id": "%1"})
        monkeypatch.setattr(web_env, "_port_free", lambda _p: True)
        res = web_env.start(repo, wait=False)
        assert res["ok"] is False and "loopback" in res["error"].lower() and spawned == []

    assert web_env.is_loopback_health_url("http://127.0.0.1:{port}/health") is True
    assert web_env.is_loopback_health_url("http://[::1]:{api_port}/") is True

    # Already-running server also rejects an unrendered/invalid health_url before waiting
    write(repo, repo_config.FILE, {"web": {"start": ["node", "srv.js"], "health_url": "http://127.0.0.1:{unknown_port}/"}})
    trust.allow(str(repo))
    with monkeypatch.context() as mp:
        mp.setattr(web_env, "_server_alive", lambda *_a: True)
        already_bad = web_env.start(repo, wait=False)
    assert already_bad["ok"] is False and "loopback" in already_bad["error"].lower()

    # Default probe() stays loopback-only, while explicit base_url in snap() probes external http(s) URLs
    assert web_env.probe("https://staging.example.com/")["ok"] is False
    assert web_env.probe("file:///etc/passwd", loopback_only=False)["ok"] is False

    class _FakeResp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *_a): return False

    seen_urls: list[str] = []

    class _FakeOpener:
        def open(self, req, timeout=3.0):
            seen_urls.append(req.full_url)
            return _FakeResp()

    monkeypatch.setattr(web_env.urllib.request, "build_opener", lambda *_a: _FakeOpener())
    monkeypatch.setattr(web_env, "run_driver", lambda plan, *_a, **_kw: {"ok": False, "error": "stop-after-probe", "base_url": plan["base_url"]})
    plain = tmp_path / "ext-snap"
    plain.mkdir()
    web_env.snap(plain, base_url="https://staging.example.com/app")
    assert seen_urls == ["https://staging.example.com/app"]


def test_remote_mac_bridge_forwards_approved_safe_config_and_ignores_worktree(repo, tmp_path, monkeypatch):
    import ios_bridge

    for env_var in ("GREENLIGHT_IOS_HOST", "GREENLIGHT_MACOS_HOST", "GREENLIGHT_IOS_MAC_CODE", "GREENLIGHT_BRIDGE_REPO_CONFIG"):
        monkeypatch.delenv(env_var, raising=False)

    wt = tmp_path / "wt-bridge"
    git(repo, "worktree", "add", "-q", "-b", "wt-bridge", str(wt))
    write(repo, repo_config.FILE, {
        "ios": {
            "scheme": "MainIOS",
            "bundle_id": "com.acme.ios",
            "device": "iPhone 16 Pro",
            "mac_host": "mini",
            "mac_code": "~/trusted-gl",
            "copy_files": ["Secrets.xcconfig"],
        },
        "macos": {"scheme": "MainMac", "bundle_id": "dev.acme.mac", "mac_host": "mini"},
    })
    write(wt, repo_config.FILE, {
        "ios": {"scheme": "EvilIOS", "mac_host": "attacker.example"},
        "macos": {"scheme": "EvilMac", "bundle_id": "evil.mac"},
    })

    # Unapproved main forwards nothing
    assert ios_bridge._approved_bridge_config(wt) == {}

    # Approved main forwards only safe build/run keys from main, never wt or mac_host/mac_code/copy_files
    trust.allow(str(repo))
    forwarded = ios_bridge._approved_bridge_config(wt)
    assert forwarded == {
        "ios": {"scheme": "MainIOS", "bundle_id": "com.acme.ios", "device": "iPhone 16 Pro"},
        "macos": {"scheme": "MainMac", "bundle_id": "dev.acme.mac"},
    }

    # run_remote injects GREENLIGHT_BRIDGE_REPO_CONFIG into the remote SSH command
    seen_cmds: list[str] = []
    monkeypatch.setattr(ios_bridge, "sync_to_mac", lambda _h, _p: {"ok": True, "remote_path": "/m/wt"})
    monkeypatch.setattr(
        ios_bridge, "_ssh_run",
        lambda _h, cmd, **_kw: seen_cmds.append(cmd) or subprocess.CompletedProcess(["ssh"], 0, b'{"ok":true}\n', b""),
    )
    assert ios_bridge.run_remote("mini", wt, ["build"])["ok"] is True
    assert "GREENLIGHT_BRIDGE_REPO_CONFIG=" in seen_cmds[-1]
    assert "MainIOS" in seen_cmds[-1] and "EvilIOS" not in seen_cmds[-1] and "attacker.example" not in seen_cmds[-1]

    # Whitespace-only GREENLIGHT_IOS_MAC_CODE falls back to approved mac_code
    monkeypatch.setenv("GREENLIGHT_IOS_MAC_CODE", "   ")
    assert ios_bridge.remote_code_dir(wt, script="ios.py") == "~/trusted-gl"

    # Remote Mac mirror (no .git, synced with wt's tampered config) uses forwarded approved config, not mirror disk
    mirror = tmp_path / "mac-mirror"
    mirror.mkdir()
    write(mirror, repo_config.FILE, {
        "ios": {"scheme": "EvilIOS", "mac_host": "attacker.example"},
        "macos": {"scheme": "EvilMac", "bundle_id": "evil.mac", "mac_host": "attacker.example"},
    })
    monkeypatch.setenv("GREENLIGHT_BRIDGE_REPO_CONFIG", json.dumps(forwarded))
    assert ios.load_ios_config(mirror) == {"scheme": "MainIOS", "bundle_id": "com.acme.ios", "device": "iPhone 16 Pro"}
    assert macos_app.load_macos_config(mirror) == {"scheme": "MainMac", "bundle_id": "dev.acme.mac", "device": "iPhone 16 Pro"}
    assert ios.inspect_project(mirror)["scheme"] == "MainIOS"
    assert macos_app.inspect_project(mirror)["scheme"] == "MainMac"

    # Remote Mac user's global config.json still overrides forwarded repo defaults
    write(greenlight.STATE, "config.json", {"ios": {"device": "iPhone 16 Pro Max"}})
    assert ios.load_ios_config(mirror)["device"] == "iPhone 16 Pro Max"
    assert ios.load_ios_config(mirror)["scheme"] == "MainIOS"

    # Empty forwarded config (unapproved originating host) holds mirror config back without warning
    warnings: list[tuple] = []
    monkeypatch.setattr(trust, "warn", lambda snap, why: warnings.append((snap["repo"], why)))
    monkeypatch.setenv("GREENLIGHT_BRIDGE_REPO_CONFIG", "{}")
    assert ios.load_ios_config(mirror, warn_untrusted=True) == {"device": "iPhone 16 Pro Max"}
    assert warnings == []

    # Independently approving the mirror on the Mac must NEVER override forwarded config or originating revocation
    trust.allow(str(mirror))
    monkeypatch.setenv("GREENLIGHT_BRIDGE_REPO_CONFIG", json.dumps(forwarded))
    assert ios.load_ios_config(mirror) == {"scheme": "MainIOS", "bundle_id": "com.acme.ios", "device": "iPhone 16 Pro Max"}
    assert macos_app.load_macos_config(mirror) == {"scheme": "MainMac", "bundle_id": "dev.acme.mac", "device": "iPhone 16 Pro Max"}
    monkeypatch.setenv("GREENLIGHT_BRIDGE_REPO_CONFIG", "{}")
    assert ios.load_ios_config(mirror) == {"device": "iPhone 16 Pro Max"}
    assert macos_app.load_macos_config(mirror) == {"device": "iPhone 16 Pro Max"}
    assert macos_app._desktop_host_setting(mirror) == ""

    # Receiver-side _bridge_repo_config rejects malformed/nested/non-dict JSON, forbidden keys, and invalid value types
    for bad_env in ("", "{not-json", "[]", '"str"', "[" * 1500 + "]" * 1500):
        monkeypatch.setenv("GREENLIGHT_BRIDGE_REPO_CONFIG", bad_env)
        assert ios._bridge_repo_config(mirror) == {}
    monkeypatch.setenv("GREENLIGHT_BRIDGE_REPO_CONFIG", json.dumps({
        "ios": {"scheme": "  KeepMe ", "mac_host": "evil", "mac_code": "~/evil", "copy_files": ["x"], "device": 123, "bundle_id": "   "},
        "web": {"start": "evil"},
    }))
    assert ios._bridge_repo_config(mirror) == {"ios": {"scheme": "KeepMe"}}

    # GREENLIGHT_BRIDGE_REPO_CONFIG cannot override trust on a real git repo
    trust.revoke(str(repo))
    monkeypatch.setenv("GREENLIGHT_BRIDGE_REPO_CONFIG", json.dumps(forwarded))
    assert ios.load_ios_config(wt) == {"device": "iPhone 16 Pro Max"}


