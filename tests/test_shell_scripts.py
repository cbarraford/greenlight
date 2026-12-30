"""Functional tests for shell scripts: scripts/vm_test.sh, app/build.sh, and .githooks/pre-commit."""
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_vm_test_setup_dry_run_and_stale_lock_reclamation(tmp_path):
    env = {**os.environ, "TMPDIR": str(tmp_path), "GREENLIGHT_VM_BACKEND": "none"}

    # --setup prints instructions
    r_setup = subprocess.run(["bash", str(ROOT / "scripts/vm_test.sh"), "--setup"], capture_output=True, text=True, env=env)
    assert r_setup.returncode == 0 and "Tart" in r_setup.stdout and "Lume" in r_setup.stdout

    # --dry-run acquires and releases an atomic slot lock
    r_dry = subprocess.run(["bash", str(ROOT / "scripts/vm_test.sh"), "--dry-run"], capture_output=True, text=True, env=env)
    assert r_dry.returncode == 0 and "acquired atomic VM slot" in r_dry.stdout
    assert not (tmp_path / "greenlight-vm-locks" / "slot-1.lock").exists()

    # Stale lock with dead PID is reclaimed automatically (even with 1 slot)
    lock1 = tmp_path / "greenlight-vm-locks" / "slot-1.lock"
    lock1.mkdir(parents=True)
    (lock1 / "pid").write_text("99999999\n")
    r_reclaim = subprocess.run(
        ["bash", str(ROOT / "scripts/vm_test.sh"), "--dry-run"],
        capture_output=True, text=True, env={**env, "GREENLIGHT_VM_SLOTS": "1"},
    )
    assert r_reclaim.returncode == 0 and "slot-1.lock" in r_reclaim.stdout
    assert not lock1.exists()

    # --run with backend=none exits 2 cleanly
    r_none = subprocess.run(["bash", str(ROOT / "scripts/vm_test.sh"), "--run"], capture_output=True, text=True, env=env)
    assert r_none.returncode == 2 and "neither tart nor lume" in r_none.stderr

    # Unknown flag exits 2
    r_bad = subprocess.run(["bash", str(ROOT / "scripts/vm_test.sh"), "--bogus-flag"], capture_output=True, text=True, env=env)
    assert r_bad.returncode == 2


def test_build_sh_rejects_invalid_app_names():
    for bad in ("../evil", ".hidden", "-dash", "bad name", "a" * 62):
        env = {**os.environ, "GREENLIGHT_APP": bad}
        r = subprocess.run(["bash", str(ROOT / "app/build.sh")], capture_output=True, text=True, env=env)
        assert r.returncode == 1, f"build.sh should reject GREENLIGHT_APP={bad!r}"
        assert "build.sh: error:" in r.stderr


def test_build_sh_cleans_up_dsym_bundle(tmp_path):
    """swiftc -g creates $bin.dSYM alongside $bin; the EXIT trap must remove it on exit."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    fake_dev = tmp_path / "Developer"
    plugin = fake_dev / "Platforms/MacOSX.platform/Developer/usr/lib/swift/host/plugins/libSwiftUIMacros.dylib"
    plugin.parent.mkdir(parents=True)
    plugin.write_text("")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    flags_log = tmp_path / "swiftc_flags.txt"
    dsym_log = tmp_path / "dsym_paths.txt"

    real_mktemp = shutil.which("mktemp") or "/usr/bin/mktemp"
    (fake_bin / "mktemp").write_text(
        "#!/usr/bin/env bash\n"
        "if [ \"$#\" -eq 2 ] && [ \"$1\" = '-t' ]; then\n"
        f"  exec '{real_mktemp}' \"${{TMPDIR:-/tmp}}/$2.XXXXXX\"\n"
        "fi\n"
        f"exec '{real_mktemp}' \"$@\"\n"
    )
    (fake_bin / "xcode-select").write_text(f"#!/usr/bin/env bash\necho '{fake_dev}'\n")
    (fake_bin / "xcrun").write_text("#!/usr/bin/env bash\necho '/fake/MacOSX.sdk'\n")
    (fake_bin / "swiftc").write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f"printf '%s\\n' \"$*\" >> '{flags_log}'\n"
        "out=''\n"
        "while [ $# -gt 0 ]; do\n"
        "  if [ \"$1\" = '-o' ]; then out=\"$2\"; shift 2; else shift; fi\n"
        "done\n"
        "mkdir -p \"$(dirname \"$out\")\"\n"
        "printf 'stub-bin' > \"$out\"\n"
        "mkdir -p \"$out.dSYM/Contents/Resources/DWARF\"\n"
        "printf 'stub-dsym' > \"$out.dSYM/Contents/Info.plist\"\n"
        f"printf '%s.dSYM\\n' \"$out\" >> '{dsym_log}'\n"
    )
    # Stop cleanly at signing (after mv "$bin" "$app/Contents/MacOS/$name") so lsregister is not invoked on Linux.
    (fake_bin / "codesign").write_text("#!/usr/bin/env bash\nexit 99\n")
    for tool in ("mktemp", "xcode-select", "xcrun", "swiftc", "codesign"):
        (fake_bin / tool).chmod(0o755)

    base_env = {
        **{k: v for k, v in os.environ.items() if k != "GREENLIGHT_DEV"},
        "HOME": str(fake_home),
        "TMPDIR": str(tmp_path),
        "GREENLIGHT_SIGN": "adhoc",
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
    }
    # Release build: omits -g so local source paths (N_SO) do not ship in release binaries.
    r_rel = subprocess.run(["bash", str(ROOT / "app/build.sh")], capture_output=True, text=True, env=base_env)
    assert r_rel.returncode == 99, r_rel.stdout + r_rel.stderr
    rel_flags = flags_log.read_text().splitlines()[0].split()
    assert "-O" in rel_flags and "-g" not in rel_flags

    # Dev build: passes -g -Onone and removes the sidecar $bin.dSYM bundle on exit.
    flags_log.write_text("")
    dsym_log.write_text("")
    r_dev = subprocess.run(
        ["bash", str(ROOT / "app/build.sh")],
        capture_output=True,
        text=True,
        env={**base_env, "GREENLIGHT_DEV": str(ROOT)},
    )
    assert r_dev.returncode == 99, r_dev.stdout + r_dev.stderr
    dev_flags = flags_log.read_text().splitlines()[0].split()
    assert "-g" in dev_flags and "-Onone" in dev_flags
    dsym_paths = [Path(p) for p in dsym_log.read_text().splitlines() if p]
    assert dsym_paths, "stub swiftc did not create any .dSYM bundle"
    for p in dsym_paths:
        assert not p.exists(), f"leaked dSYM bundle: {p}"
    assert not list(tmp_path.glob("greenlight-build*"))


def test_pre_commit_hook_blocks_bad_staged_python(tmp_path):
    # Create an isolated git repo with check_safety.py and check_diff_quality.py linked in
    repo = tmp_path / "repo"
    repo.mkdir()
    git_env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("GIT_")
    }
    git_env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=git_env, check=True)

    git("init")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "check_safety.py").write_text("print('ok')\n")
    shutil.copy2(ROOT / "scripts" / "check_diff_quality.py", repo / "scripts" / "check_diff_quality.py")
    shutil.copytree(ROOT / "scripts" / "_gl", repo / "scripts" / "_gl", ignore=shutil.ignore_patterns("__pycache__"))
    (repo / "good.py").write_text("x = 1\n")
    git("add", ".")
    git("commit", "-m", "init")

    # Stage a file with a real ruff F821 undefined name error
    (repo / "bad.py").write_text("print(undefined_symbol_xyz)\n")
    git("add", "bad.py")
    r_bad = subprocess.run(["bash", str(ROOT / ".githooks/pre-commit")], cwd=repo, capture_output=True, text=True, env=git_env)
    assert r_bad.returncode != 0, "pre-commit should block staged undefined variable"

    # Fix it and verify pre-commit passes
    (repo / "bad.py").write_text("val = 42\nprint(val)\n")
    git("add", "bad.py")
    r_ok = subprocess.run(["bash", str(ROOT / ".githooks/pre-commit")], cwd=repo, capture_output=True, text=True, env=git_env)
    assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr

    # BUG-INFRA-15: pre-commit also shellchecks staged .githooks/* files
    (repo / ".githooks").mkdir()
    (repo / ".githooks" / "sample-hook").write_text('#!/usr/bin/env bash\necho "$unassigned_hook_var"\n')
    git("add", ".githooks/sample-hook")
    r_hook_bad = subprocess.run(["bash", str(ROOT / ".githooks/pre-commit")], cwd=repo, capture_output=True, text=True, env=git_env)
    assert r_hook_bad.returncode != 0, "pre-commit should shellcheck staged .githooks/* scripts"
    (repo / ".githooks" / "sample-hook").write_text('#!/usr/bin/env bash\nset -euo pipefail\necho "ok"\n')
    git("add", ".githooks/sample-hook")
    r_hook_ok = subprocess.run(["bash", str(ROOT / ".githooks/pre-commit")], cwd=repo, capture_output=True, text=True, env=git_env)
    assert r_hook_ok.returncode == 0, r_hook_ok.stdout + r_hook_ok.stderr


def test_release_sh_resolves_relative_backend_and_out_before_cd(tmp_path):
    # BUG-INFRA-3: passing relative backend/out paths from another cwd must not fail `[ -f "$backend" ]`
    rel_dir = tmp_path / "dist"
    rel_dir.mkdir()
    (rel_dir / "backend.tar.gz").write_bytes(b"placeholder")
    # Put a failing swiftc shim on PATH so release.sh stops right after path checks and mkdir -p "$out"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "swiftc").write_text("#!/usr/bin/env bash\necho swiftc-stub-stop >&2\nexit 42\n")
    (fake_bin / "swiftc").chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
    r = subprocess.run(
        ["bash", str(ROOT / "app/release.sh"), "1.0.0", "1.0.0", "1", "dist/backend.tar.gz", "dist/out"],
        cwd=tmp_path, capture_output=True, text=True, env=env,
    )
    assert "no backend at" not in r.stderr, r.stderr
    assert (tmp_path / "dist" / "out").is_dir()
    assert not (ROOT / "app" / "dist").exists()



def _fake_sdk(clt, name, macro):
    mods = clt / "SDKs" / name / "System/Library/Frameworks/SwiftUI.framework/Modules/SwiftUI.swiftmodule"
    mods.mkdir(parents=True)
    decl = 'public macro State() = #externalMacro(module: "SwiftUIMacros", type: "StateMacro")' if macro else "public struct State {}"
    (mods / "arm64e-apple-macos.swiftinterface").write_text(decl + "\n")
    return clt / "SDKs" / name


def _sdk_sh(clt, **extra):
    env = {k: v for k, v in os.environ.items() if k != "SDKROOT"}
    env.update(GREENLIGHT_CLT=str(clt), **extra)
    return subprocess.run(["bash", str(ROOT / "app/sdk.sh")], capture_output=True, text=True, env=env)


def test_sdk_sh_falls_back_from_an_sdk_whose_state_is_a_missing_macro(tmp_path):
    clt = tmp_path / "clt"
    _fake_sdk(clt, "MacOSX.sdk", macro=True)
    _fake_sdk(clt, "MacOSX27.0.sdk", macro=True)
    _fake_sdk(clt, "MacOSX26.5.sdk", macro=False)
    _fake_sdk(clt, "MacOSX26.10.sdk", macro=False)
    _fake_sdk(clt, "MacOSX15.5.sdk", macro=False)
    r = _sdk_sh(clt)
    assert r.returncode == 0
    assert r.stdout.strip() == str(clt / "SDKs/MacOSX26.10.sdk")  # the newest usable one, compared as numbers
    assert "SwiftUI's macro plugin" in r.stderr

    # The plugin present: the default SDK is fine
    plugins = clt / "usr/lib/swift/host/plugins"
    plugins.mkdir(parents=True)
    (plugins / "libSwiftUIMacros.dylib").write_text("")
    r = _sdk_sh(clt)
    assert r.returncode == 0 and r.stdout.strip() == str(clt / "SDKs/MacOSX.sdk") and r.stderr == ""


def test_sdk_sh_keeps_a_working_default_an_explicit_sdkroot_and_warns_with_none(tmp_path):
    clt = tmp_path / "clt"
    _fake_sdk(clt, "MacOSX.sdk", macro=False)
    _fake_sdk(clt, "MacOSX26.5.sdk", macro=False)
    r = _sdk_sh(clt)
    assert r.returncode == 0 and r.stdout.strip() == str(clt / "SDKs/MacOSX.sdk") and r.stderr == ""

    r = _sdk_sh(clt, SDKROOT="/somewhere/Else.sdk")
    assert r.returncode == 0 and r.stdout.strip() == "/somewhere/Else.sdk"

    bad = tmp_path / "bad"
    _fake_sdk(bad, "MacOSX.sdk", macro=True)
    _fake_sdk(bad, "MacOSX27.0.sdk", macro=True)
    r = _sdk_sh(bad)
    assert r.returncode == 0 and r.stdout.strip() == str(bad / "SDKs/MacOSX.sdk")
    assert "warning: no installed SDK" in r.stderr


def _host(tmp_path):
    """A stand-in host: ssh runs its command in tmp_path/host, rsync only records what it was asked to copy."""
    home, bins = tmp_path / "host", tmp_path / "bin"
    home.mkdir()
    bins.mkdir()
    (bins / "ssh").write_text(f'#!/bin/bash\nshift\necho "$*" >> "{tmp_path}/ssh.log"\ncd "{home}" && HOME="{home}" exec bash -c "$*"\n')
    (bins / "rsync").write_text(f'#!/bin/bash\necho "$*" >> "{tmp_path}/rsync.log"\n')
    for b in bins.iterdir():
        b.chmod(0o755)
    git = {f"GIT_{who}_{k}": v for who in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t"))}
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "GREENLIGHT_", "MAKE", "MFLAGS"))} | git
    return home, env | {"PATH": f"{bins}:{os.environ['PATH']}", "GREENLIGHT_HOST": "devbox"}


def test_sync_sh_copies_only_onto_a_plain_copy(tmp_path):
    home, env = _host(tmp_path)
    src, skill = tmp_path / "src", home / ".claude/skills/greenlight"
    (src / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "scripts/sync.sh", src / "scripts")
    for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(src), *args], check=True, env=env)

    def sync(**kw):
        (tmp_path / "rsync.log").unlink(missing_ok=True)
        r = subprocess.run(["bash", str(src / "scripts/sync.sh")], capture_output=True, text=True, env=env | kw)
        return r, (tmp_path / "rsync.log").exists()

    r, copied = sync()
    assert r.returncode == 0 and copied and skill.is_dir(), r.stderr  # a new host: the folder is made
    assert "-dirty" not in (src / "VERSION").read_text()
    (src / "scripts/sync.sh").write_text((src / "scripts/sync.sh").read_text() + "# edited\n")
    r, copied = sync(GREENLIGHT_CODE="~/my copy's")
    assert r.returncode == 0 and copied and (home / "my copy's").is_dir(), r.stderr
    assert (src / "VERSION").read_text().strip().endswith("-dirty")  # uncommitted edits aren't passed off as the commit

    bare = tmp_path / "bare"  # a minimal Linux box: no rsync
    bare.mkdir()
    for tool in ("bash", "sh", "dirname"):
        (bare / tool).symlink_to(shutil.which(tool))
    shutil.copy(tmp_path / "bin/ssh", bare)
    r, copied = sync(PATH=str(bare))
    assert r.returncode == 1 and not copied and "devbox has no rsync" in r.stderr

    (skill / ".git").mkdir()
    r, copied = sync()
    assert r.returncode == 1 and not copied and "git pull" in r.stderr
    shutil.rmtree(skill)
    (home / "versions").mkdir()
    skill.symlink_to(home / "versions")
    r, copied = sync()
    assert r.returncode == 1 and not copied and "is a link" in r.stderr


def test_make_deploy_pulls_a_checkout_and_leaves_an_installed_version_to_the_app(tmp_path):
    home, env = _host(tmp_path)
    git = tmp_path / "bin/git"
    git.write_text(f'#!/bin/bash\n[ "$3" = rev-parse ] && {{ [ -e "$2/.git" ]; exit; }}\necho "$*" >> "{tmp_path}/git.log"\n')
    git.chmod(0o755)
    skill = home / ".claude/skills/greenlight"

    def deploy(**kw):
        (tmp_path / "git.log").unlink(missing_ok=True)
        r = subprocess.run(["make", "-C", str(ROOT), "deploy", "MAKE=true"], capture_output=True, text=True, env=env | kw)
        assert r.returncode == 0, r.stderr
        return r, (tmp_path / "git.log").read_text().splitlines()

    (skill / ".git").mkdir(parents=True)
    assert deploy()[1] == ["pull --ff-only", "-C .claude/skills/greenlight pull --ff-only"]
    shutil.rmtree(skill / ".git")
    r, pulled = deploy()
    assert pulled == ["pull --ff-only"] and "no git checkout there" in r.stderr
    (home / "it's/.git").mkdir(parents=True)
    assert deploy(GREENLIGHT_CODE="~/it's")[1][1] == "-C it's pull --ff-only"
    assert set((tmp_path / "ssh.log").read_text().splitlines()) == {"sh"}  # the login shell may be fish: it only starts sh


def test_ios_testflight_uploads_only_when_asked_and_signed(tmp_path):
    """A typo must not upload, and without a team it stops before it builds. The tools are stand-ins that note how they were called."""
    log, script = tmp_path / "calls", Path(__file__).resolve().parents[1] / "scripts" / "ios_testflight.sh"
    for name in ("xcodegen", "xcodebuild"):
        tool = tmp_path / name
        tool.write_text(f'#!/usr/bin/env bash\necho "{name} $*" >> "{log}"\n')
        tool.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    for args in (["--chek"], ["", "--check"], ["--check", "x"]):
        typo = subprocess.run(["bash", str(script), *args], env=env, capture_output=True, text=True, check=False)
        assert typo.returncode == 2 and "usage" in typo.stderr and not log.exists()
    unsigned = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, check=False)
    assert unsigned.returncode == 1 and "DEVELOPMENT_TEAM" in unsigned.stderr
    assert "archive" not in log.read_text()
