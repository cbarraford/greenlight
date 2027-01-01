"""Tests for scripts/update.py: versioned backend installs, the locked swap, smoke rollback, adopt, and the scheduler path."""
import contextlib
import fcntl
import io
import json
import os
import shutil
import subprocess
import tarfile
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

import auto
import diag
import update

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


@pytest.fixture()
def env(gl_home, tmp_path, monkeypatch):
    """A fake $HOME (so no real scheduler unit is read) and a skill path that doesn't exist yet."""
    home = tmp_path / "user"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GREENLIGHT_SKILL", str(home / ".claude" / "skills" / "greenlight"))
    return {"gl": gl_home, "home": home, "skill": home / ".claude" / "skills" / "greenlight", "tmp": tmp_path}


def backend(at: Path, ver: str | None = "1.0.0", broken: bool = False) -> Path:
    """A minimal backend tree: the real diag.py and update.py (the smoke test runs them), and a stub greenlight.py."""
    (at / "scripts").mkdir(parents=True)
    for f in ("diag.py", "update.py"):
        shutil.copy(SCRIPTS / f, at / "scripts" / f)
    (at / "scripts" / "greenlight.py").write_text("def broken(:\n" if broken else "print('hi')\n")
    (at / "SKILL.md").write_text("# skill\n")
    if ver:
        (at / "VERSION").write_text(ver + "\n")
    (at / ".git").mkdir()
    (at / "memory").mkdir()
    (at / "memory" / "note.md").write_text("from the source\n")
    return at


def installed(env, ver: str, **kw) -> dict:
    return update.install(backend(env["tmp"] / f"src-{ver}", ver, **kw))


def test_install_from_folder_skips_git_and_memory_and_links_shared_memory(env):
    out = installed(env, "1.0.0")
    assert out == {"ok": True, "version": "1.0.0", "installed": "new"}
    root = update.versions_dir() / "1.0.0"
    assert (root / "scripts" / "update.py").is_file() and not (root / ".git").exists()
    assert (root / "memory").is_symlink() and (root / "memory").resolve() == (update.code_dir() / "memory").resolve()
    assert not (update.code_dir() / "memory" / "note.md").exists()  # the source's notes never overwrite the user's
    assert update.install(env["tmp"] / "src-1.0.0")["installed"] == "existing"
    assert not [p for p in update.versions_dir().iterdir() if p.name.startswith(".stage-")]


def test_install_version_flag_wins_and_a_bad_version_is_refused(env):
    src = backend(env["tmp"] / "src", ver=None)
    with pytest.raises(update.UpdateError) as e:
        update.install(src)
    assert e.value.reason == "bad_version"
    assert update.install(src, "main-5-abc1234")["version"] == "main-5-abc1234"
    with pytest.raises(update.UpdateError) as e:
        update.install(src, "../evil")
    assert e.value.reason == "bad_version"


def test_install_refuses_an_incomplete_backend(env):
    src = backend(env["tmp"] / "src")
    (src / "SKILL.md").unlink()
    with pytest.raises(update.UpdateError) as e:
        update.install(src)
    assert e.value.reason == "incomplete"
    assert not (update.versions_dir() / "1.0.0").exists()


def _tar(path: Path, entries: dict) -> Path:
    with tarfile.open(path, "w:gz") as tf:
        for name, spec in entries.items():
            ti = tarfile.TarInfo(name)
            if isinstance(spec, tuple):  # ("sym", target)
                ti.type, ti.linkname = tarfile.SYMTYPE, spec[1]
                tf.addfile(ti)
            else:
                data = spec.encode()
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
    return path


def test_install_from_tarball_lifts_a_single_top_folder(env):
    src = backend(env["tmp"] / "tree", "2.0.0")
    tgz = env["tmp"] / "b.tar.gz"
    with tarfile.open(tgz, "w:gz") as tf:
        tf.add(src, arcname="greenlight-2.0.0")
    assert update.install(tgz)["version"] == "2.0.0"
    root = update.versions_dir() / "2.0.0"
    assert (root / "SKILL.md").is_file() and not (root / ".git").exists() and (root / "memory").is_symlink()


@pytest.mark.parametrize("entries", [
    {"../x": "boom"},
    {"/abs": "boom"},
    {"SKILL.md": "x", "link": ("sym", "../../outside")},
    {"top/SKILL.md": "x", "top/VERSION": ("sym", "../VERSION")},
])
def test_install_refuses_unsafe_tarballs(env, entries):
    with pytest.raises(update.UpdateError) as e:
        update.install(_tar(env["tmp"] / "bad.tar.gz", entries))
    assert e.value.reason == "unsafe_archive"
    assert not (env["tmp"] / "x").exists()


def test_install_refuses_symlink_version_and_corrupt_archive_and_reschedule_errors(env):
    # SEC-2: symlinked VERSION in a source directory is refused before write_text
    src = backend(env["tmp"] / "src-symver", ver=None)
    target = env["tmp"] / "victim.txt"
    target.write_text("original\n")
    (src / "VERSION").symlink_to(target)
    with pytest.raises(update.UpdateError) as e:
        update.install(src, "1.2.3")
    assert e.value.reason == "unsafe_archive"
    assert target.read_text() == "original\n"

    # BUG-INFRA-12: corrupt archive raises UpdateError("bad_archive")
    bad_tgz = env["tmp"] / "corrupt.tar.gz"
    bad_tgz.write_bytes(b"not a valid tar archive")
    with pytest.raises(update.UpdateError) as e2:
        update.install(bad_tgz)
    assert e2.value.reason == "bad_archive"

    # BUG-INFRA-12: reschedule returns "failed" on OSError / TimeoutExpired instead of crashing
    unit = env["home"] / ".config/systemd/user/greenlight-auto.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(f"ExecStart=python3 {update.versions_dir() / '1.0.0' / 'scripts' / 'auto.py'} tick\n")
    with mock.patch.object(update.subprocess, "run", side_effect=OSError("no python")):
        assert update.reschedule() == "failed"
    with mock.patch.object(update.subprocess, "run", side_effect=update.subprocess.TimeoutExpired(["py"], 60)):
        assert update.reschedule() == "failed"


def test_swap_links_current_and_the_skill_then_rollback_goes_back(env):
    installed(env, "1.0.0")
    installed(env, "1.1.0")
    first = update.swap("1.0.0", wait=1)
    assert first["changed"] and first["previous"] is None
    assert env["skill"].is_symlink() and update.managed() == "versions"
    assert (env["skill"] / "SKILL.md").is_file()
    assert os.readlink(update.current_link()) == os.path.join("versions", "1.0.0")  # relative: the home can move
    second = update.swap("1.1.0", wait=1)
    assert (second["current"], second["previous"]) == ("1.1.0", "1.0.0")
    assert update.status()["current"] == "1.1.0" and update.status()["versions"] == ["1.0.0", "1.1.0"]
    assert update.swap("1.1.0", wait=1)["changed"] is False
    back = update.rollback(wait=1)
    assert (back["current"], back["previous"]) == ("1.0.0", "1.1.0")


def test_a_version_that_fails_the_smoke_test_is_switched_back(env):
    installed(env, "1.0.0")
    installed(env, "1.1.0", broken=True)
    update.swap("1.0.0", wait=1)
    with pytest.raises(update.UpdateError) as e:
        update.swap("1.1.0", wait=1)
    assert (e.value.reason, str(e.value)) == ("smoke_failed", "compile")
    assert update.active() == "1.0.0"
    assert update.status()["previous"] is None  # a failed swap records nothing


def test_a_first_swap_that_fails_leaves_no_current(env):
    installed(env, "1.0.0", broken=True)
    with pytest.raises(update.UpdateError):
        update.swap("1.0.0", wait=1)
    assert update.active() is None
    # fresh=True recovers from a dangling interrupted first swap, then refuses to overwrite an active install
    installed(env, "1.1.0")
    assert update.swap("1.1.0", wait=1, fresh=True)["current"] == "1.1.0"
    installed(env, "1.2.0")
    with pytest.raises(update.UpdateError) as e:
        update.swap("1.2.0", wait=1, fresh=True)
    assert e.value.reason == "already_installed"
    assert update.active() == "1.1.0"


@pytest.mark.parametrize("kind", ["git", "copy"])
def test_swap_never_touches_a_git_checkout_or_a_copy(env, kind):
    installed(env, "1.0.0")
    env["skill"].mkdir(parents=True)
    if kind == "git":
        (env["skill"] / ".git").mkdir()
    with pytest.raises(update.UpdateError) as e:
        update.swap("1.0.0", wait=1)
    assert e.value.reason == f"managed_{kind}"
    assert update.active() is None and not env["skill"].is_symlink()


def test_swap_refuses_state_it_cannot_read_and_versions_not_installed(env):
    installed(env, "1.0.0")
    (env["gl"] / "schema.json").write_text(json.dumps({"schema": 9}))
    with pytest.raises(update.UpdateError) as e:
        update.swap("1.0.0", wait=1)
    assert e.value.reason == "schema"
    with pytest.raises(update.UpdateError) as e:
        update.swap("9.9.9", wait=1)
    assert e.value.reason == "not_installed"


def test_swap_waits_for_a_running_tick_and_gives_up_busy(env):
    installed(env, "1.0.0")
    with open(env["gl"] / "orchestrate.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        t0 = time.monotonic()
        with pytest.raises(update.UpdateError) as e:
            update.swap("1.0.0", wait=0.6)
        assert e.value.reason == "busy" and time.monotonic() - t0 >= 0.5
    assert update.active() is None
    assert update.swap("1.0.0", wait=1)["ok"]


def test_adopt_turns_a_copy_into_a_version_and_keeps_its_notes(env):
    s = env["skill"]
    backend(s, "0.9.0")
    shutil.rmtree(s / ".git")
    (update.code_dir() / "memory").mkdir(parents=True)
    (update.code_dir() / "memory" / "note.md").write_text("already here\n")
    (s / "memory" / "mine.md").write_text("written by a run\n")
    out = update.adopt(wait=1)
    assert out["current"] == "0.9.0" and update.managed() == "versions"
    mem = update.code_dir() / "memory"
    assert (mem / "mine.md").read_text() == "written by a run\n"
    assert (mem / "note.md").read_text() == "already here\n"  # an existing note wins
    assert (s / "memory" / "mine.md").read_text() == "written by a run\n"  # through the links
    with pytest.raises(update.UpdateError) as e:
        update.adopt(wait=1)
    assert e.value.reason == "managed_versions"


def test_prune_keeps_current_and_previous_and_recent_ones(env):
    for v in ("1.0.0", "1.1.0", "1.2.0", "1.3.0"):
        installed(env, v)
        update.swap(v, wait=1)
    st = update.read_json(update.state_file(), {})
    assert set(st["retired"]) == {"1.0.0", "1.1.0", "1.2.0"}
    assert update.prune(now=time.time()) == []  # all replaced moments ago
    gone = update.prune(now=time.time() + update.RETIRE_SECS + 5)
    assert sorted(gone) == ["1.0.0", "1.1.0"]  # 1.2.0 is the previous one
    assert update.status()["versions"] == ["1.2.0", "1.3.0"]


def test_stable_script_goes_through_current_only_for_a_versioned_install(env):
    installed(env, "1.0.0")
    inside = update.versions_dir() / "1.0.0" / "scripts" / "auto.py"
    assert update.stable_script("auto.py", str(inside)) == update.current_link() / "scripts" / "auto.py"
    assert update.stable_script("auto.py", str(SCRIPTS / "auto.py")) == SCRIPTS / "auto.py"


def test_auto_install_writes_the_stable_path_into_the_unit(env, monkeypatch):
    installed(env, "1.0.0")
    inside = update.versions_dir() / "1.0.0" / "scripts" / "auto.py"
    monkeypatch.setattr(auto, "__file__", str(inside))
    monkeypatch.setattr(auto.sys, "argv", ["auto.py", "install"])
    monkeypatch.setattr(auto.sys, "platform", "linux")
    with mock.patch.object(auto.subprocess, "run"):
        auto.main()
    unit = (env["home"] / ".config/systemd/user/greenlight-auto.service").read_text()
    assert str(update.current_link() / "scripts" / "auto.py") in unit and "versions" not in unit


def test_reschedule_reinstalls_a_unit_that_runs_a_version_folder(env):
    unit = env["home"] / ".config/systemd/user/greenlight-auto.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(f"ExecStart=python3 {update.versions_dir() / '1.0.0' / 'scripts' / 'auto.py'} tick\n")
    with mock.patch.object(update.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
        assert update.reschedule() == "reinstalled"
    assert run.call_args.args[0][1:] == [str(update.current_link() / "scripts" / "auto.py"), "install"]
    unit.write_text(f"ExecStart=python3 {update.current_link() / 'scripts' / 'auto.py'} tick\n")
    assert update.reschedule() == "unchanged"
    unit.write_text("ExecStart=python3 /src/greenlight/scripts/auto.py tick\n")  # a git checkout's own unit: not ours
    assert update.reschedule() == "unchanged"


def test_cli_reports_json_exit_codes_and_an_enum_only_event(env, capsys):
    assert update.main(["version"]) == 0
    v = json.loads(capsys.readouterr().out)
    assert (v["schema"], v["compat"], v["protocol"]) == (update.SCHEMA, list(update.COMPAT), update.PROTOCOL)
    assert update.main(["swap", "nope"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert (out["ok"], out["reason"]) == (False, "not_installed")
    ev = [e for e in diag.read() if e.get("kind") == "update_apply"][-1]
    assert (ev["op"], ev["outcome"]) == ("swap", "not_installed") and "detail" not in ev
    assert update.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["managed"] == "none"


def test_diag_doctor_quick_skips_network_checks_and_version_prints(env, capsys):
    with mock.patch.object(diag.subprocess, "run") as run:
        checks = {c["check"] for c in diag.doctor(quick=True)["checks"]}
    assert not run.called and not {"glab_auth", "gh_auth"} & checks
    with pytest.raises(SystemExit):
        diag.main(["doctor", "--quick"])
    assert "checks" in json.loads(capsys.readouterr().out)
    diag.main(["version"])
    assert json.loads(capsys.readouterr().out)["protocol"] == update.PROTOCOL


def _source_repo(at: Path, broken: bool = False) -> Path:
    """A git checkout of a backend, for `update.py deploy` (self_update.source)."""
    backend(at, ver=None, broken=broken)
    shutil.rmtree(at / ".git")
    (at / "AGENTS.md").write_text("# agents\n")
    (at / "GEMINI.md").symlink_to("AGENTS.md")  # the real repo has one: deploy must keep it, not refuse the tree
    git = ["git", "-C", str(at), "-c", "user.name=t", "-c", "user.email=tester"]
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "backend"]):
        subprocess.run([*git, *args], check=True, capture_output=True)
    return at


def test_deploy_brings_a_copy_up_to_its_source_and_keeps_its_own_files(env):
    assert update.deploy(wait=1) == {"ok": True, "did": "off"}  # no self_update in config.json: nothing
    src = _source_repo(env["tmp"] / "src")
    (env["gl"] / "config.json").write_text(json.dumps({"self_update": {"source": str(src), "ref": "HEAD"}}))
    assert update.deploy(wait=1)["did"] == "skip"  # no copy at the skill path: never made one
    env["skill"].mkdir(parents=True)
    (env["skill"] / "VERSION").write_text("0ld0ld0\n")
    (env["skill"] / "design.html").write_text("mine\n")  # files only the copy has stay
    out = update.deploy(wait=1)
    sha = subprocess.run(["git", "-C", str(src), "rev-parse", "--short=8", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert out == {"ok": True, "did": "deployed", "version": sha, "previous": "0ld0ld0"}, out
    assert (env["skill"] / "VERSION").read_text().strip() == sha and (env["skill"] / "scripts" / "greenlight.py").exists()
    assert (env["skill"] / "design.html").exists() and not (env["skill"] / "memory").exists() and not (env["skill"] / ".git").exists()
    assert (env["skill"] / "GEMINI.md").is_symlink() and (env["skill"] / "GEMINI.md").read_text() == "# agents\n"
    assert update.deploy(wait=1)["did"] == "current"
    (src / "SKILL.md").write_text("# skill v2\n")  # the next deploy: GEMINI.md is already a link in the copy
    subprocess.run(["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=tester", "commit", "-qam", "v2"], check=True)
    assert update.deploy(wait=1)["did"] == "deployed" and (env["skill"] / "SKILL.md").read_text() == "# skill v2\n"
    assert (env["skill"] / "GEMINI.md").is_symlink()


def test_deploy_removes_files_the_repo_deleted_but_never_someones_own(env):
    src = _source_repo(env["tmp"] / "src")
    git = ["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=tester"]
    (env["gl"] / "config.json").write_text(json.dumps({"self_update": {"source": str(src), "ref": "HEAD"}}))
    names = ["scripts/gone é.py", "scripts/stale.py", "scripts/edited.py", "scripts/back.py",
             "scripts/merge_drop.py", "memory/note.md"]
    (src / "memory").mkdir(exist_ok=True)
    for n in names:
        (src / n).write_text(f"# {n}\n")
    (src / "EXTRA_LINK.md").symlink_to("AGENTS.md")
    subprocess.run([*git, "add", "-Af"], check=True)
    subprocess.run([*git, "commit", "-qm", "initial tracked files"], check=True)
    env["skill"].mkdir(parents=True)
    assert update.deploy(wait=1)["did"] == "deployed"
    skill = env["skill"]
    (skill / "memory").mkdir(exist_ok=True)
    (skill / "memory" / "note.md").write_text("# memory/note.md\n")  # the user's notes are never the deploy's to touch
    (skill / "scripts" / "edited.py").write_text("# mine now\n")
    (skill / "scripts" / "own.py").write_text("# never in the repo\n")
    (skill / "EXTRA_LINK.md").unlink()
    (skill / "EXTRA_LINK.md").symlink_to("SKILL.md")  # user retargeted symlink must stay
    # Side branch keeps scripts/merge_drop.py so only the merge commit itself drops it (exercises git log -m)
    default_branch = _git_at(src, "rev-parse", "--abbrev-ref", "HEAD")
    subprocess.run([*git, "checkout", "-qb", "side"], check=True)
    (src / "scripts" / "side.py").write_text("# side\n")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "side work"], check=True)
    subprocess.run([*git, "checkout", "-q", default_branch], check=True)
    # Commit 1: delete one file and edit stale.py before later deleting it (skipped release)
    subprocess.run([*git, "rm", "-q", "scripts/gone é.py"], check=True)
    (src / "scripts" / "stale.py").write_text("# v2 before delete\n")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "drop one and edit stale"], check=True)
    # Commit 2: delete remaining files and both tracked symlinks (multi-commit deletions)
    subprocess.run([*git, "rm", "-q", "scripts/stale.py", "scripts/edited.py", "scripts/back.py",
                    "memory/note.md", "GEMINI.md", "EXTRA_LINK.md"], check=True)
    subprocess.run([*git, "commit", "-qm", "drop the rest"], check=True)
    # Merge commit drops scripts/merge_drop.py while both parents still have it
    subprocess.run([*git, "merge", "--no-ff", "--no-commit", "-q", "side"], check=True)
    subprocess.run([*git, "rm", "-q", "scripts/merge_drop.py"], check=True)
    subprocess.run([*git, "commit", "-qm", "merge and drop merge_drop"], check=True)
    (src / "scripts" / "back.py").write_text("# scripts/back.py\n")  # deleted once, then put back unchanged
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "one returns"], check=True)
    assert update.deploy(wait=1)["did"] == "deployed"
    assert not (skill / "scripts" / "gone é.py").exists(), "a file the repo deleted is still in the copy"
    assert not (skill / "scripts" / "stale.py").exists(), "an unmodified file edited before deletion stayed"
    assert not (skill / "scripts" / "merge_drop.py").exists(), "a file dropped in a merge commit stayed"
    assert not os.path.lexists(skill / "GEMINI.md"), "a deleted repo symlink stayed in the copy"
    assert (skill / "EXTRA_LINK.md").is_symlink() and os.readlink(skill / "EXTRA_LINK.md") == "SKILL.md"
    assert (skill / "scripts" / "edited.py").read_text() == "# mine now\n"
    assert (skill / "scripts" / "own.py").exists() and (skill / "scripts" / "back.py").exists()
    assert (skill / "memory" / "note.md").exists()


def test_deploy_never_deletes_through_symlinks_or_overwrites_concurrent_edit(env, monkeypatch):
    src = _source_repo(env["tmp"] / "src")
    git = ["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=tester"]
    (env["gl"] / "config.json").write_text(json.dumps({"self_update": {"source": str(src), "ref": "HEAD"}}))
    for rel, text in [
        ("docs/outside.md", "# same bytes\n"),
        ("old/moved.py", "# relocated unchanged\n"),
        ("docs_mem/note.md", "# protected memory note\n"),
        ("scripts/reg.py", "target.txt"),
        ("scripts/race.py", "# original\n"),
    ]:
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(text)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "add guard fixtures"], check=True)
    env["skill"].mkdir(parents=True)
    assert update.deploy(wait=1)["did"] == "deployed"
    skill = env["skill"]
    # 1) External directory symlink
    outside = env["tmp"] / "outside_docs"
    outside.mkdir()
    (outside / "outside.md").write_text("# same bytes\n")
    shutil.rmtree(skill / "docs")
    (skill / "docs").symlink_to(outside)
    # 2) Internal directory symlink to a live relocated directory (old -> new)
    (skill / "new").mkdir(exist_ok=True)
    (skill / "new" / "moved.py").write_text("# relocated unchanged\n")
    shutil.rmtree(skill / "old")
    (skill / "old").symlink_to("new")
    # 3) Internal directory symlink pointing into SKIP'd memory/
    (skill / "memory").mkdir(exist_ok=True)
    (skill / "memory" / "note.md").write_text("# protected memory note\n")
    shutil.rmtree(skill / "docs_mem")
    (skill / "docs_mem").symlink_to("memory")
    # 4) Replace regular file with a user symlink whose target string matches the regular file's bytes
    (skill / "scripts" / "reg.py").unlink()
    (skill / "scripts" / "reg.py").symlink_to("target.txt")
    # Repo moves old/moved.py -> new/moved.py unchanged and deletes the other fixtures
    (src / "new").mkdir(exist_ok=True)
    (src / "new" / "moved.py").write_text("# relocated unchanged\n")
    subprocess.run([*git, "rm", "-q", "docs/outside.md", "old/moved.py", "docs_mem/note.md",
                    "scripts/reg.py", "scripts/race.py"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "move and drop guard fixtures"], check=True)
    # 5) Simulate an editor saving race.py during copytree
    real_copytree = shutil.copytree

    def copytree_with_edit(*args, **kwargs):
        out = real_copytree(*args, **kwargs)
        (skill / "scripts" / "race.py").write_text("# saved mid-deploy\n")
        return out

    monkeypatch.setattr(shutil, "copytree", copytree_with_edit)
    assert update.deploy(wait=1)["did"] == "deployed"
    assert (outside / "outside.md").read_text() == "# same bytes\n", "deploy deleted through an external directory symlink"
    assert (skill / "new" / "moved.py").read_text() == "# relocated unchanged\n", "deploy deleted live file through internal symlink"
    assert (skill / "memory" / "note.md").read_text() == "# protected memory note\n", "deploy bypassed SKIP through internal symlink"
    assert (skill / "scripts" / "reg.py").is_symlink() and os.readlink(skill / "scripts" / "reg.py") == "target.txt"
    assert (skill / "scripts" / "race.py").read_text() == "# saved mid-deploy\n"


def test_deploy_handles_signed_commits_diff_merges_config_and_non_utf8_history(env):
    src = _source_repo(env["tmp"] / "src")
    (env["gl"] / "config.json").write_text(json.dumps({"self_update": {"source": str(src), "ref": "HEAD"}}))
    key = env["tmp"] / "sign_key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "t", "-f", str(key)], check=True)
    for k, v in (("gpg.format", "ssh"), ("user.signingkey", f"{key}.pub"),
                 ("log.showSignature", "true"), ("log.diffMerges", "combined")):
        _git_at(src, "config", k, v)
    for name in ("scripts/signed_old.py", "scripts/signed_head.py", "scripts/merge_cfg.py"):
        (src / name).write_text(f"# {name}\n")
    _git_at(src, "add", "-A")
    _git_at(src, "commit", "-qm", "add files")
    env["skill"].mkdir(parents=True)
    assert update.deploy(wait=1)["did"] == "deployed"
    assert all((env["skill"] / n).exists() for n in ("scripts/signed_old.py", "scripts/signed_head.py", "scripts/merge_cfg.py"))
    # Commit a non-UTF-8 path into git history (without touching OS filenames) and remove it in the next commit
    oid = subprocess.run(["git", "-C", str(src), "hash-object", "-w", "--stdin"], input=b"# bad\n",
                         check=True, capture_output=True).stdout.strip()
    subprocess.run(["git", "-C", str(src), "update-index", "-z", "--index-info"],
                   input=b"100644 blob " + oid + b"\tscripts/bad\xff.py\0", check=True)
    bad_tree = _git_at(src, "write-tree")
    head = _git_at(src, "rev-parse", "HEAD")
    bad_commit = _git_at(src, "commit-tree", bad_tree, "-p", head, "-m", "non-utf8 path")
    _git_at(src, "update-ref", "HEAD", bad_commit)
    subprocess.run(["git", "-C", str(src), "update-index", "--force-remove", "--stdin"],
                   input=b"scripts/bad\xff.py\n", check=True)
    _git_at(src, "commit", "-qm", "drop non-utf8 path")
    # Signed older single-file deletion
    _git_at(src, "rm", "-q", "scripts/signed_old.py")
    _git_at(src, "commit", "-q", "-S", "-m", "signed drop older")
    # Merge-only deletion under log.diffMerges=combined
    default_branch = _git_at(src, "rev-parse", "--abbrev-ref", "HEAD")
    _git_at(src, "checkout", "-qb", "side")
    (src / "scripts" / "side_cfg.py").write_text("# side\n")
    _git_at(src, "add", "-A")
    _git_at(src, "commit", "-qm", "side commit")
    _git_at(src, "checkout", "-q", default_branch)
    (src / "SKILL.md").write_text("# skill v2\n")
    _git_at(src, "commit", "-qam", "main commit")
    _git_at(src, "merge", "--no-ff", "--no-commit", "-q", "side")
    _git_at(src, "rm", "-q", "scripts/merge_cfg.py")
    _git_at(src, "commit", "-qm", "merge drop")
    # Signed HEAD deletion
    _git_at(src, "rm", "-q", "scripts/signed_head.py")
    _git_at(src, "commit", "-q", "-S", "-m", "signed drop head")
    assert update.deploy(wait=1)["did"] == "deployed"
    skill = env["skill"]
    assert not (skill / "scripts" / "signed_old.py").exists()
    assert not (skill / "scripts" / "signed_head.py").exists()
    assert not (skill / "scripts" / "merge_cfg.py").exists()


def test_deploy_replaces_destination_symlinks_before_cleanup(env):
    src = _source_repo(env["tmp"] / "src")
    (env["gl"] / "config.json").write_text(json.dumps({"self_update": {"source": str(src), "ref": "HEAD"}}))
    (src / "scripts" / "old_target.py").write_text("# relocated body\n")
    (src / "reference").mkdir()
    (src / "reference" / "a.md").write_text("# ref doc\n")
    (src / "docs").symlink_to("reference")
    _git_at(src, "add", "-A")
    _git_at(src, "commit", "-qm", "add old_target and docs symlink")
    env["skill"].mkdir(parents=True)
    assert update.deploy(wait=1)["did"] == "deployed"
    skill = env["skill"]
    # File-level dangling symlink new_target.py -> old_target.py while old_target.py is absent
    (skill / "scripts" / "old_target.py").unlink()
    (skill / "scripts" / "new_target.py").symlink_to("old_target.py")
    # Dangling directory symlink and external directory symlink where repo will ship real dirs + nested symlink
    (skill / "dangling_dir").symlink_to("nonexistent_dir")
    outside = env["tmp"] / "outside_target"
    outside.mkdir()
    (outside / "guide.md").write_text("# keep outside untouched\n")
    (skill / "ext_dir").symlink_to(outside)
    # Repo: move old_target -> new_target, replace GEMINI.md symlink with file & drop AGENTS.md,
    # replace docs -> reference symlink with real docs/ & drop reference/, and add dangling_dir/ + ext_dir/ with nested symlink
    (src / "scripts" / "new_target.py").write_text("# relocated body\n")
    _git_at(src, "rm", "-q", "scripts/old_target.py", "AGENTS.md", "reference/a.md", "docs")
    (src / "GEMINI.md").unlink()
    (src / "GEMINI.md").write_text("# agents\n")
    (src / "docs").mkdir()
    (src / "docs" / "a.md").write_text("# ref doc\n")
    (src / "dangling_dir").mkdir()
    (src / "dangling_dir" / "x.md").write_text("# fresh\n")
    (src / "ext_dir").mkdir()
    (src / "ext_dir" / "guide.md").write_text("# repo guide\n")
    (src / "ext_dir" / "LINK.md").symlink_to("guide.md")
    _git_at(src, "add", "-A")
    _git_at(src, "commit", "-qm", "replace file and directory symlinks")
    assert update.deploy(wait=1)["did"] == "deployed"
    assert not (skill / "scripts" / "new_target.py").is_symlink()
    assert (skill / "scripts" / "new_target.py").read_text() == "# relocated body\n"
    assert not os.path.lexists(skill / "scripts" / "old_target.py")
    assert not (skill / "GEMINI.md").is_symlink() and (skill / "GEMINI.md").read_text() == "# agents\n"
    assert not os.path.lexists(skill / "AGENTS.md")
    assert not (skill / "docs").is_symlink() and (skill / "docs" / "a.md").read_text() == "# ref doc\n"
    assert not os.path.lexists(skill / "reference" / "a.md")
    assert not (skill / "dangling_dir").is_symlink() and (skill / "dangling_dir" / "x.md").read_text() == "# fresh\n"
    assert not (skill / "ext_dir").is_symlink() and (skill / "ext_dir" / "LINK.md").is_symlink()
    assert (outside / "guide.md").read_text() == "# keep outside untouched\n"
    assert not (outside / "LINK.md").exists()
    # Second deploy with nested symlink already present must not fail with EEXIST
    (src / "SKILL.md").write_text("# skill v3\n")
    _git_at(src, "commit", "-qam", "follow-up deploy")
    assert update.deploy(wait=1)["did"] == "deployed"
    assert (skill / "ext_dir" / "LINK.md").is_symlink() and (skill / "SKILL.md").read_text() == "# skill v3\n"


def test_deploy_refuses_a_source_that_fails_the_smoke_test(env):
    src = _source_repo(env["tmp"] / "src", broken=True)
    (env["gl"] / "config.json").write_text(json.dumps({"self_update": {"source": str(src), "ref": "HEAD"}}))
    env["skill"].mkdir(parents=True)
    (env["skill"] / "VERSION").write_text("0ld0ld0\n")
    with pytest.raises(update.UpdateError) as e:
        update.deploy(wait=1)
    assert e.value.reason == "smoke" and (env["skill"] / "VERSION").read_text().strip() == "0ld0ld0"


def _git_at(at, *args):
    return subprocess.run(["git", "-C", str(at), "-c", "user.name=t", "-c", "user.email=tester", *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def git_skill(env):
    """(origin, skill): the skill path is a git checkout of origin's main and its own self_update.source."""
    origin, skill = _source_repo(env["tmp"] / "origin"), env["skill"]
    _git_at(origin, "branch", "-M", "main")
    subprocess.run(["git", "clone", "-q", str(origin), str(skill)], check=True)
    (env["gl"] / "config.json").write_text(json.dumps({"self_update": {"source": str(skill), "ref": "origin/main"}}))
    return origin, skill


def _commit(at, text, path="SKILL.md"):
    (at / path).parent.mkdir(parents=True, exist_ok=True)
    (at / path).write_text(text)
    _git_at(at, "add", "-f", path)
    _git_at(at, "commit", "-qm", text.strip())
    return _git_at(at, "rev-parse", "HEAD")


def test_deploy_fast_forwards_a_clean_git_checkout_and_leaves_local_work(git_skill):
    origin, skill = git_skill
    assert update.deploy(wait=1)["did"] == "current"
    old = _git_at(skill, "rev-parse", "HEAD")
    new = _commit(origin, "# skill v2\n")
    (skill / "scheduled.lock").write_text("")  # untracked files don't count as local work
    out = update.deploy(wait=1)
    assert out == {"ok": True, "did": "deployed", "version": new[:8], "previous": old[:8]}, out
    assert _git_at(skill, "rev-parse", "HEAD") == new and (skill / "SKILL.md").read_text() == "# skill v2\n"
    _commit(origin, "# skill v3\n")
    (skill / "AGENTS.md").write_text("an edit\n")
    assert update.deploy(wait=1)["why"] == "dirty" and _git_at(skill, "rev-parse", "HEAD") == new
    _git_at(skill, "checkout", "-q", "AGENTS.md")
    _git_at(skill, "commit", "-q", "--allow-empty", "-m", "local")
    local = _git_at(skill, "rev-parse", "HEAD")
    assert update.deploy(wait=1)["why"] == "diverged" and _git_at(skill, "rev-parse", "HEAD") == local
    _git_at(skill, "checkout", "-q", "-b", "side")
    assert update.deploy(wait=1)["why"] == "branch"
    _git_at(skill, "checkout", "-q", "--detach", new)
    assert update.deploy(wait=1)["why"] == "branch" and _git_at(skill, "rev-parse", "HEAD") == new
    _git_at(skill, "checkout", "-q", "main")
    _git_at(skill, "reset", "-q", "--hard", new)
    _commit(origin, "def broken(:\n", "scripts/greenlight.py")
    with pytest.raises(update.UpdateError) as e:
        update.deploy(wait=1)
    assert e.value.reason == "smoke" and _git_at(skill, "rev-parse", "HEAD") == new


@pytest.mark.parametrize("why", ["branch", "dirty", "diverged"])
def test_deploy_leaves_a_git_checkout_that_changed_during_the_smoke_test(git_skill, monkeypatch, why):
    origin, skill = git_skill
    _commit(origin, "# skill v2\n")
    smoke = update.smoke

    def meanwhile(root):
        if why == "branch":
            _git_at(skill, "checkout", "-q", "-b", "side")
        elif why == "dirty":
            (skill / "AGENTS.md").write_text("an edit\n")
        else:
            _git_at(skill, "commit", "-q", "--allow-empty", "-m", "local")
        head.append(_git_at(skill, "rev-parse", "HEAD"))
        return smoke(root)
    head: list = []
    monkeypatch.setattr(update, "smoke", meanwhile)
    assert update.deploy(wait=1) == {"ok": True, "did": "skip", "managed": "git", "why": why}
    assert _git_at(skill, "rev-parse", "HEAD") == head[0]


@pytest.mark.parametrize("kind", ["branch", "tag"])
def test_deploy_takes_the_fetched_ref_over_a_local_one_of_the_same_name(git_skill, kind):
    origin, skill = git_skill
    _git_at(skill, kind, "origin/main")  # git resolves a plain "origin/main" to this one
    new = _commit(origin, "# skill v2\n")
    assert update.deploy(wait=1)["did"] == "deployed" and _git_at(skill, "rev-parse", "HEAD") == new


@pytest.mark.parametrize("switch", [["checkout", "-q", "-b", "side"], ["checkout", "-q", "--orphan", "side"]], ids=["branch", "orphan"])
def test_deploy_leaves_another_branch_that_has_no_fetched_ref(git_skill, switch):
    """The branch is checked first: without the ref, or without a commit at HEAD, that checkout is still just left alone."""
    _, skill = git_skill
    _git_at(skill, "config", "remote.origin.fetch", "+refs/heads/other*:refs/remotes/origin/other*")
    _git_at(skill, "update-ref", "-d", "refs/remotes/origin/main")
    _git_at(skill, *switch)
    assert update.deploy(wait=1) == {"ok": True, "did": "skip", "managed": "git", "why": "branch"}


def test_deploy_never_overwrites_an_ignored_file(git_skill):
    origin, skill = git_skill
    new = _commit(origin, "memory/\n", ".gitignore")
    update.deploy(wait=1)
    (skill / "memory").mkdir(exist_ok=True)
    (skill / "memory" / "mine.md").write_text("my notes\n")
    _commit(origin, "theirs\n", "memory/mine.md")
    with pytest.raises(update.UpdateError) as e:
        update.deploy(wait=1)
    assert e.value.reason == "git" and (skill / "memory" / "mine.md").read_text() == "my notes\n"
    assert _git_at(skill, "rev-parse", "HEAD") == new


def test_invalid_source_does_not_delay_a_corrected_deploy(env, monkeypatch):
    config = env["gl"] / "config.json"
    mark = env["gl"] / "deploy.mark"
    started = []
    monkeypatch.setattr(auto, "STATE", env["gl"])
    monkeypatch.setattr(auto.subprocess, "Popen", lambda argv, **kw: started.append(argv))
    for section in (None, {}, {"source": "  \t"}, {"source": 42}):
        config.write_text(json.dumps({"self_update": section}))
        assert update._self_update_config() is None
        assert not auto.deploy_copy(now=1000)
        assert not mark.exists() and not started

    source = " ~/a checkout "
    config.write_text(json.dumps({"self_update": {"source": source}}))
    assert update._self_update_config() == (Path(source), "origin/main")
    assert auto.deploy_copy(now=1000)
    os.utime(mark, (1000, 1000))
    assert not auto.deploy_copy(now=1599)
    assert len(started) == 1


def test_auto_tick_starts_a_deploy_at_most_every_ten_minutes(env, monkeypatch):
    started = []
    monkeypatch.setattr(auto, "STATE", env["gl"])
    monkeypatch.setattr(auto.subprocess, "Popen", lambda argv, **k: started.append(argv))
    assert auto.deploy_copy(now=time.time()) is False  # off without config.json, and logs no failure
    assert not (env["gl"] / "diag" / "events.jsonl").exists()
    (env["gl"] / "config.json").write_text(json.dumps({"self_update": {"source": "/src"}}))
    assert auto.deploy_copy(now=time.time()) is True and started[-1][-1] == "deploy"
    assert auto.deploy_copy(now=time.time()) is False  # within DEPLOY_EVERY of the last one
    assert auto.deploy_copy(now=time.time() + auto.DEPLOY_EVERY + 1) is True


def test_a_git_that_hangs_is_a_refusal_not_a_crash(tmp_path, monkeypatch):
    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 120)
    monkeypatch.setattr(update.subprocess, "run", slow)
    with pytest.raises(update.UpdateError, match="git fetch took over 2 minutes"):
        update._git(tmp_path, "fetch", "-q", "origin")


def test_doctor_says_when_the_checkout_cannot_update_itself(git_skill, monkeypatch):
    def doctor_self_update(quick=False):
        d = diag.with_fixes(diag.doctor(quick=quick))
        chk = next((c for c in d["checks"] if c["check"] == "self_update"), None)
        return chk, d.get("fixes", {}).get("self_update")

    # isolate unrelated forge/agent/ios subprocesses while running the real diag.doctor() path
    monkeypatch.setattr(diag.bins, "find", lambda *_a, **_k: None)
    monkeypatch.setattr(diag, "_doctor_agents", lambda *_a, **_k: None)
    monkeypatch.setattr(diag, "_doctor_ade", lambda *_a, **_k: None)
    monkeypatch.setattr(diag, "_doctor_driver", lambda *_a, **_k: None)
    monkeypatch.setattr(diag, "_doctor_ios", lambda *_a, **_k: None)
    _origin, skill = git_skill
    assert doctor_self_update(quick=True) == (None, None)  # quick skips self_update
    chk, fix = doctor_self_update()
    assert chk == {"check": "self_update", "ok": True, "state": "ok"} and fix is None
    (skill / "SKILL.md").write_text("mine\n")
    chk, fix = doctor_self_update()
    assert chk == {"check": "self_update", "ok": False, "state": "dirty"} and "stash" in fix
    _git_at(skill, "commit", "-qam", "mine")
    chk, fix = doctor_self_update()
    assert chk == {"check": "self_update", "ok": False, "state": "diverged"} and "fast-forward" in fix
    _git_at(skill, "checkout", "-q", "-b", "side")
    chk, fix = doctor_self_update()
    assert chk == {"check": "self_update", "ok": False, "state": "branch"} and "self_update.ref" in fix
    # git checkout pointing at a different source checkout
    other = skill.parent / "other-checkout"
    other.mkdir()
    for elsewhere in (other, _origin):
        (diag.home() / "config.json").write_text(json.dumps({"self_update": {"source": str(elsewhere)}}))
        chk, fix = doctor_self_update()
        assert chk == {"check": "self_update", "ok": False, "state": "other_checkout"} and "self_update.source" in fix
    (diag.home() / "config.json").unlink()
    assert doctor_self_update() == (None, None)  # self_update is off


def test_doctor_self_update_copy_errors_and_other_install_modes(env):
    origin = _source_repo(env["tmp"] / "origin")
    _git_at(origin, "branch", "-M", "main")
    src = env["tmp"] / "src"
    subprocess.run(["git", "clone", "-q", str(origin), str(src)], check=True)
    # copy install (a real directory with VERSION and no .git)
    env["skill"].mkdir(parents=True)
    (env["skill"] / "VERSION").write_text("00000000\n")
    (env["gl"] / "config.json").write_text(json.dumps({"self_update": {"source": str(src), "ref": "origin/main"}}))
    assert update.self_update_status() == "ok"
    # malformed refs beginning with '-' or ranges must fail rather than report ok
    for bad_ref in ("--bad", "-bad", "HEAD..HEAD", "origin/no-such-branch"):
        (env["gl"] / "config.json").write_text(json.dumps({"self_update": {"source": str(src), "ref": bad_ref}}))
        assert update.self_update_status() == "git", bad_ref
    # missing source directory
    (env["gl"] / "config.json").write_text(json.dumps({"self_update": {"source": str(env["tmp"] / "missing")}}))
    assert update.self_update_status() == "git"
    # restore valid config and exercise versions / link / none install layouts
    (env["gl"] / "config.json").write_text(json.dumps({"self_update": {"source": str(src), "ref": "origin/main"}}))
    shutil.rmtree(env["skill"])
    assert update.self_update_status() == "none"
    external = env["tmp"] / "external-skill"
    external.mkdir()
    env["skill"].symlink_to(external)
    assert update.self_update_status() == "link"
    env["skill"].unlink()
    v1 = env["gl"] / "code" / "versions" / "1.0.0"
    v1.mkdir(parents=True)
    (env["gl"] / "code" / "current").symlink_to(v1)
    env["skill"].symlink_to(env["gl"] / "code" / "current")
    assert update.self_update_status() == "versions"
    (env["gl"] / "config.json").write_text(json.dumps({"self_update": {"source": "~no-such-user-here/skill"}}))
    assert update.self_update_status() == "versions"  # the install's kind comes first, whatever the source says


def test_doctor_self_update_records_unexpected_errors(monkeypatch):
    monkeypatch.setattr(update, "self_update_status", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    got = []
    diag._doctor_self_update(lambda name, ok, **kw: got.append({"check": name, "ok": ok, **kw}))
    assert got == [{"check": "self_update", "ok": None, "err": "RuntimeError"}]


def test_doctor_reports_a_deploy_that_failed_until_one_works(git_skill):
    origin, skill = git_skill
    _commit(origin, "theirs\n", "incoming")
    (skill / "incoming").write_text("mine\n")  # untracked, so only the merge itself can tell
    with pytest.raises(update.UpdateError):
        update.deploy(wait=1)
    assert update.self_update_status() == "deploy_failed" and (skill / "incoming").read_text() == "mine\n"
    (skill / "incoming").unlink()
    assert update.deploy(wait=1)["did"] == "deployed" and update.self_update_status() == "ok"
    _git_at(skill, "remote", "set-url", "origin", str(origin) + "-gone")
    with pytest.raises(update.UpdateError):
        update.deploy(wait=1)
    assert update.self_update_status() == "deploy_failed"
    # a failure under another setting says nothing about this one
    (diag.home() / "deploy.json").write_text(json.dumps({"source": "/elsewhere", "ref": "origin/main", "failed": "git"}))
    assert update.self_update_status() == "ok"
    (diag.home() / "deploy.json").write_text("[")
    assert update.self_update_status() == "ok"


def test_a_busy_tick_keeps_the_last_deploy_outcome(git_skill, monkeypatch):
    def fails(reason):
        def _deploy(*_a):
            raise update.UpdateError(reason)
        monkeypatch.setattr(update, "_deploy", _deploy)
        with pytest.raises(update.UpdateError):
            update.deploy(wait=1)
        return update.self_update_status()

    assert fails("busy") == "ok"
    assert fails("smoke") == "deploy_failed"
    assert fails("busy") == "deploy_failed"


def test_doctor_names_a_ref_with_no_remote_and_a_source_it_cannot_resolve(git_skill):
    _origin, skill = git_skill
    for source, ref, state in ((str(skill), "main", "no_remote"), ("~no-such-user-here/skill", "origin/main", "git"),
                               ("a\0b", "origin/main", "git")):
        (diag.home() / "config.json").write_text(json.dumps({"self_update": {"source": source, "ref": ref}}))
        assert update.self_update_status() == state, source


def test_a_skipped_deploy_keeps_an_earlier_failure(git_skill):
    origin, skill = git_skill
    _commit(origin, "theirs\n", "incoming")
    (skill / "incoming").write_text("mine\n")
    with pytest.raises(update.UpdateError):
        update.deploy(wait=1)
    skill_md = (skill / "SKILL.md").read_text()
    (skill / "SKILL.md").write_text("an edit\n")
    assert update.deploy(wait=1)["did"] == "skip" and update.self_update_status() == "dirty"
    (skill / "SKILL.md").write_text(skill_md)  # the edit is gone; the untracked file still blocks every update
    assert update.self_update_status() == "deploy_failed"


def test_doctor_reports_a_copy_whose_deploy_fails(env, monkeypatch):
    src = _source_repo(env["tmp"] / "src")
    env["skill"].mkdir(parents=True)
    (env["skill"] / "VERSION").write_text("0ld0ld0\n")
    (env["gl"] / "config.json").write_text(json.dumps({"self_update": {"source": str(src), "ref": "HEAD"}}))
    real = shutil.copytree

    def partly(*a, **k):  # copytree goes on past a file it can't write, and raises at the end
        real(*a, **k)
        raise shutil.Error([("a", "b", "Permission denied")])

    monkeypatch.setattr(update.shutil, "copytree", partly)
    for _ in range(2):  # the next tick tries again: a half-written copy is never "current"
        with pytest.raises(shutil.Error):
            update.deploy(wait=1)
        assert update.self_update_status() == "deploy_failed"
    # neither the old version nor the new: a tick that waited for the lock must not run its old code over these files
    assert (env["skill"] / "VERSION").read_text().startswith("partial-")
    monkeypatch.setattr(update.shutil, "copytree", real)
    assert update.deploy(wait=1)["did"] == "deployed" and update.self_update_status() == "ok"

    # back to the version it had before a failed update: the files are put back, not taken as already there
    before = (env["skill"] / "SKILL.md").read_text()
    good = _git_at(src, "rev-parse", "HEAD")
    _commit(src, "# broken update\n")
    monkeypatch.setattr(update.shutil, "copytree", partly)
    with pytest.raises(shutil.Error):
        update.deploy(wait=1)
    assert (env["skill"] / "SKILL.md").read_text() == "# broken update\n"
    monkeypatch.setattr(update.shutil, "copytree", real)
    _git_at(src, "reset", "-q", "--hard", good)
    assert update.deploy(wait=1)["did"] == "deployed" and (env["skill"] / "SKILL.md").read_text() == before


def test_a_copy_whose_version_cannot_be_written_is_tried_again(env, monkeypatch):
    src = _source_repo(env["tmp"] / "src")
    env["skill"].mkdir(parents=True)
    ver = env["skill"] / "VERSION"
    ver.write_text("0ld0ld0\n")
    (env["gl"] / "config.json").write_text(json.dumps({"self_update": {"source": str(src), "ref": "HEAD"}}))
    real = Path.write_text

    def full(self, *a, **k):
        if self.parent == env["skill"]:
            self.touch()  # opened, then the disk is full: what a plain write leaves is an empty file
            os.truncate(self, 0)
            raise OSError(28, "No space left on device")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "write_text", full)
    with pytest.raises(OSError, match="No space"):
        update.deploy(wait=1)
    monkeypatch.setattr(Path, "write_text", real)
    assert ver.read_text() == "0ld0ld0\n" and [p.name for p in env["skill"].iterdir()] == ["VERSION"]
    ver.write_text("")  # an empty one, left by a crash, is no version at all
    assert update.deploy(wait=1)["did"] == "deployed" and ver.read_text().strip() == _git_at(src, "rev-parse", "--short=8", "HEAD")


def test_doctor_reports_a_copy_left_partial_with_no_failure_recorded(env, monkeypatch):
    src = _source_repo(env["tmp"] / "src")
    env["skill"].mkdir(parents=True)
    ver = env["skill"] / "VERSION"
    ver.write_text("0ld0ld0\n")
    (env["gl"] / "config.json").write_text(json.dumps({"self_update": {"source": str(src), "ref": "HEAD"}}))
    real_copy, real_write = shutil.copytree, Path.write_text

    def copy_fails(*_a, **_k):
        assert ver.read_text().startswith("partial-") and update.self_update_status() == "ok"  # still copying: nothing failed yet
        raise PermissionError(13, "the copy's own error")

    def write_text(self, *a, **k):
        if self.parent == env["gl"]:
            self.touch()
            raise OSError(28, "No space left on device")
        return real_write(self, *a, **k)

    monkeypatch.setattr(update.shutil, "copytree", copy_fails)
    monkeypatch.setattr(Path, "write_text", write_text)  # the outcome can't be written either
    with pytest.raises(PermissionError, match="the copy's own error"):
        update.deploy(wait=1)
    monkeypatch.setattr(Path, "write_text", real_write)
    monkeypatch.setattr(update.shutil, "copytree", real_copy)
    assert not [p.name for p in env["gl"].iterdir() if "deploy.json" in p.name]
    died = time.time() - 120
    os.utime(ver, (died, died))
    assert ver.read_text().startswith("partial-") and update.self_update_status() == "deploy_failed"
    with pytest.raises(update.UpdateError, match="partial"):  # nor does it become a version of its own
        update.adopt(wait=1)
    assert update.managed() == "copy" and not update.versions_dir().exists()
    assert update.deploy(wait=1)["did"] == "deployed" and update.self_update_status() == "ok"


def test_adopt_reads_the_version_a_deploy_left_while_it_waited(env, monkeypatch):
    backend(env["skill"], "0.9.0")
    shutil.rmtree(env["skill"] / ".git")
    ver, real, left = env["skill"] / "VERSION", update.drained, "partial-abc"

    @contextlib.contextmanager
    def after_a_deploy(wait):
        ver.write_text(left)  # what the deploy that held the lock left behind
        with real(wait):
            yield

    monkeypatch.setattr(update, "drained", after_a_deploy)
    with pytest.raises(update.UpdateError, match="partial"):
        update.adopt(wait=1)
    assert update.managed() == "copy" and not update.versions_dir().exists()
    left = "0.9.1"  # one that finished: its files go under its own version
    assert update.adopt(wait=1)["current"] == "0.9.1"


def _run_contended_swap(monkeypatch, first_fn, second_fn, pause_ver: str, watch_ver: str):
    """Run first_fn, pause it inside smoke() for pause_ver, then start second_fn and collect both outcomes."""
    in_smoke = threading.Event()
    release_smoke = threading.Event()
    second_pointed = threading.Event()
    second_settled = threading.Event()  # it waits for a lock, moved `current`, or ended
    second_done = threading.Event()
    real_smoke, real_point, real_flock = update.smoke, update._point, update._flock_until

    def hooked_smoke(root: Path) -> str | None:
        if root.name == pause_ver:
            in_smoke.set()
            release_smoke.wait(timeout=10)
        return real_smoke(root)

    def hooked_point(ver: str) -> None:
        real_point(ver)
        if ver == watch_ver:
            second_pointed.set()
            second_settled.set()

    def hooked_flock(fh, deadline: float) -> None:
        try:
            real_flock(fh, 0)
        except update.UpdateError:
            second_settled.set()
            real_flock(fh, deadline)

    monkeypatch.setattr(update, "_flock_until", hooked_flock)
    monkeypatch.setattr(update, "smoke", hooked_smoke)
    monkeypatch.setattr(update, "_point", hooked_point)

    res: dict[str, tuple[object, BaseException | None]] = {}

    def run_one(key: str, fn, done: threading.Event | None = None) -> None:
        try:
            res[key] = (fn(), None)
        except BaseException as exc:  # noqa: BLE001 - capture any failure for the caller
            res[key] = (None, exc)
        finally:
            if done is not None:
                done.set()
                second_settled.set()

    t1 = threading.Thread(target=run_one, args=("first", first_fn))
    t2 = threading.Thread(target=run_one, args=("second", second_fn, second_done))
    t1.start()
    try:
        assert in_smoke.wait(timeout=5), f"{pause_ver} never reached smoke()"
        t2.start()
        # If second_fn is not serialized behind first_fn, let it finish before releasing first_fn's smoke
        # so the bad interleaving always happens, however slow the machine is.
        assert second_settled.wait(timeout=10), "the second update neither waited, moved `current` nor ended"
        interleaved = second_pointed.is_set()
        if interleaved:
            second_done.wait(timeout=10)
    finally:  # neither may outlive the test: they would go on in the real home
        release_smoke.set()
        for t in (t1, t2):
            if t.ident is not None:
                t.join(timeout=15)
    assert not t1.is_alive() and not t2.is_alive()
    return res["first"], res["second"], interleaved


def test_failed_swap_cannot_undo_competing_successful_swap(env, monkeypatch):
    installed(env, "1.0.0")
    installed(env, "1.1.0", broken=True)
    installed(env, "1.2.0")
    assert update.swap("1.0.0", wait=1)["ok"]

    (out1, err1), (out2, err2), interleaved = _run_contended_swap(
        monkeypatch,
        lambda: update.swap("1.1.0", wait=10),
        lambda: update.swap("1.2.0", wait=10),
        pause_ver="1.1.0",
        watch_ver="1.2.0",
    )

    assert out1 is None and isinstance(err1, update.UpdateError)
    assert (err1.reason, str(err1)) == ("smoke_failed", "compile")
    assert err2 is None and isinstance(out2, dict)
    assert (out2["ok"], out2["current"], out2["previous"]) == (True, "1.2.0", "1.0.0")
    assert update.active() == "1.2.0"
    assert update.status()["previous"] == "1.0.0"
    assert not interleaved
    # Rollback history must point to valid 1.0.0, never broken 1.1.0.
    back = update.rollback(wait=1)
    assert (back["ok"], back["current"], back["previous"]) == (True, "1.0.0", "1.2.0")
    assert update.active() == "1.0.0"


@pytest.mark.parametrize("second_fresh", [False, True])
def test_failed_first_install_cannot_unlink_competing_successful_swap(env, monkeypatch, second_fresh):
    installed(env, "1.1.0", broken=True)
    installed(env, "1.2.0")

    (out1, err1), (out2, err2), interleaved = _run_contended_swap(
        monkeypatch,
        lambda: update.swap("1.1.0", wait=10, fresh=True),
        lambda: update.swap("1.2.0", wait=10, fresh=second_fresh),
        pause_ver="1.1.0",
        watch_ver="1.2.0",
    )

    assert out1 is None and isinstance(err1, update.UpdateError)
    assert (err1.reason, str(err1)) == ("smoke_failed", "compile")
    assert err2 is None and isinstance(out2, dict)
    assert (out2["ok"], out2["current"], out2["previous"]) == (True, "1.2.0", None)
    assert update.active() == "1.2.0"
    assert update.status()["previous"] is None
    assert not interleaved


def test_unexpected_smoke_exception_restores_previous_and_releases_lock(env, monkeypatch):
    installed(env, "1.0.0")
    installed(env, "1.1.0")
    assert update.swap("1.0.0", wait=1)["ok"]
    real_smoke = update.smoke
    monkeypatch.setattr(update, "smoke", lambda _root: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        update.swap("1.1.0", wait=1)
    assert update.active() == "1.0.0"
    monkeypatch.setattr(update, "smoke", real_smoke)
    assert update.swap("1.1.0", wait=1)["current"] == "1.1.0"


def test_competing_successful_swaps_serialize_cleanly(env, monkeypatch):
    installed(env, "1.0.0")
    installed(env, "1.1.0")
    installed(env, "1.2.0")
    assert update.swap("1.0.0", wait=1)["ok"]

    (out1, err1), (out2, err2), interleaved = _run_contended_swap(
        monkeypatch,
        lambda: update.swap("1.1.0", wait=10),
        lambda: update.swap("1.2.0", wait=10),
        pause_ver="1.1.0",
        watch_ver="1.2.0",
    )

    assert not interleaved
    assert err1 is None and isinstance(out1, dict)
    assert (out1["current"], out1["previous"]) == ("1.1.0", "1.0.0")
    assert err2 is None and isinstance(out2, dict)
    assert (out2["current"], out2["previous"]) == ("1.2.0", "1.1.0")
    assert update.active() == "1.2.0"
    assert update.status()["previous"] == "1.1.0"
    st = update.read_json(update.state_file(), {})
    assert set(st["retired"]) == {"1.0.0", "1.1.0"}
    back = update.rollback(wait=1)
    assert (back["current"], back["previous"]) == ("1.1.0", "1.2.0")


def test_rollback_waits_for_in_progress_swap_and_reads_fresh_previous(env, monkeypatch):
    installed(env, "1.0.0")
    installed(env, "1.1.0")
    installed(env, "1.2.0")
    assert update.swap("1.0.0", wait=1)["ok"]
    assert update.swap("1.1.0", wait=1)["ok"]

    (out1, err1), (out2, err2), interleaved = _run_contended_swap(
        monkeypatch,
        lambda: update.swap("1.2.0", wait=10),
        lambda: update.rollback(wait=10),
        pause_ver="1.2.0",
        watch_ver="1.0.0",
    )

    assert not interleaved
    assert err1 is None and isinstance(out1, dict)
    assert (out1["current"], out1["previous"]) == ("1.2.0", "1.1.0")
    assert err2 is None and isinstance(out2, dict)
    assert (out2["current"], out2["previous"]) == ("1.1.0", "1.2.0")
    assert update.active() == "1.1.0"
    assert update.status()["previous"] == "1.2.0"


def test_update_lock_is_bounded_and_does_not_block_smoke_or_ticks(env, monkeypatch):
    installed(env, "1.0.0")
    installed(env, "1.1.0")
    assert update.swap("1.0.0", wait=1)["ok"]
    in_smoke = threading.Event()
    release_smoke = threading.Event()
    real_smoke = update.smoke
    tick_lock_free_during_smoke: list[bool] = []

    def hooked_smoke(root: Path) -> str | None:
        if root.name == "1.1.0":
            # Subprocesses and orchestrator ticks must not be locked out during smoke.
            with open(env["gl"] / "orchestrate.lock", "w") as lk:
                try:
                    fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    tick_lock_free_during_smoke.append(True)
                    fcntl.flock(lk, fcntl.LOCK_UN)
                except BlockingIOError:
                    tick_lock_free_during_smoke.append(False)
            in_smoke.set()
            release_smoke.wait(timeout=10)
        return real_smoke(root)

    monkeypatch.setattr(update, "smoke", hooked_smoke)
    first_res: list[dict] = []
    t = threading.Thread(target=lambda: first_res.append(update.swap("1.1.0", wait=10)))
    t.start()
    try:
        assert in_smoke.wait(timeout=5)
        t0 = time.monotonic()
        with pytest.raises(update.UpdateError) as e:
            update.swap("1.0.0", wait=0.2)
        assert e.value.reason == "busy" and time.monotonic() - t0 >= 0.18
        with pytest.raises(update.UpdateError) as e2:
            update.rollback(wait=0.1)
        assert e2.value.reason == "busy"
    finally:
        release_smoke.set()
        t.join(timeout=15)

    assert tick_lock_free_during_smoke == [True]
    assert first_res and first_res[0]["current"] == "1.1.0"
    assert update.active() == "1.1.0"


@pytest.mark.parametrize("crash", [False, True])
def test_failed_first_install_is_undone_while_a_tick_runs(env, monkeypatch, crash):
    installed(env, "1.0.0", broken=True)
    installed(env, "1.1.0")
    real_smoke = update.smoke
    with open(env["gl"] / "orchestrate.lock", "w") as tick:

        def smoke_then_tick(root: Path) -> str | None:
            why = real_smoke(root)
            fcntl.flock(tick, fcntl.LOCK_EX | fcntl.LOCK_NB)  # a tick starts during the smoke test and outlasts the wait
            if crash:
                raise RuntimeError("boom")
            return why

        monkeypatch.setattr(update, "smoke", smoke_then_tick)
        with pytest.raises(RuntimeError if crash else update.UpdateError) as e:
            update.swap("1.0.0", wait=0.2, fresh=True)
        assert str(e.value) == ("boom" if crash else "compile")
        assert update.active() is None
    monkeypatch.setattr(update, "smoke", real_smoke)
    assert update.swap("1.1.0", wait=1, fresh=True)["current"] == "1.1.0"  # the retry isn't refused as already_installed


def test_adopt_waits_for_a_running_update(env):
    s = env["skill"]
    (s / "scripts").mkdir(parents=True)
    (s / "VERSION").write_text("0.9.0\n")
    with update.update_lock(time.monotonic() + 1):
        with pytest.raises(update.UpdateError) as e:
            update.adopt(wait=0.1)
        assert e.value.reason == "busy"
        assert update.managed() == "copy" and not (update.versions_dir() / "0.9.0").exists()
    assert update.adopt(wait=1)["current"] == "0.9.0"


def test_the_scheduler_is_reinstalled_before_another_update_can_start(env, monkeypatch):
    s = env["skill"]
    backend(s, "0.9.0")
    shutil.rmtree(s / ".git")  # a copy, not a checkout
    installed(env, "1.0.0")
    held: list[bool] = []

    def hooked() -> str:
        try:
            with update.update_lock(time.monotonic()):
                held.append(False)
        except update.UpdateError:
            held.append(True)
        return "unchanged"

    monkeypatch.setattr(update, "reschedule", hooked)
    assert update.adopt(wait=1)["scheduler"] == "unchanged"
    assert update.swap("1.0.0", wait=1)["scheduler"] == "unchanged"
    assert update.rollback(wait=1)["scheduler"] == "unchanged"
    assert held == [True] * 3


def test_failed_swap_removes_a_current_link_that_named_no_version(env):
    installed(env, "1.0.0", broken=True)
    installed(env, "1.1.0")
    update.current_link().symlink_to(".")
    with pytest.raises(update.UpdateError, match="compile"):
        update.swap("1.0.0", wait=1)
    assert update.active() is None
    assert update.swap("1.1.0", wait=1, fresh=True)["current"] == "1.1.0"
