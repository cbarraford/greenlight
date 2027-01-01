"""Shared pytest bootstrap and isolated fixtures for Greenlight Python tests.

Ensures GREENLIGHT_HOME and GREENLIGHT_DEV_HOME are isolated in temporary directories
BEFORE any Greenlight script module is imported, so tests never touch real `~/.greenlight`.
"""
import atexit
import contextlib
import copy
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

# A dev server for a preview's `start`. Not `python -m http.server`: it looks its own name up first, which outlasts
# `ready_timeout` on GitHub's Macs.
SERVE_FOLDER = [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[2]); from http.server import SimpleHTTPRequestHandler; "
                "from _gl.quick_http import QuickHTTPServer; "
                "QuickHTTPServer(('127.0.0.1', int(sys.argv[1])), SimpleHTTPRequestHandler).serve_forever()", "{port}", str(SCRIPTS)]

# Preserve the caller's original GREENLIGHT_HOME for read-only leak.re checks (test_release.py).
ORIG_GREENLIGHT_HOME = os.environ.get("GREENLIGHT_HOME")

_BOOT_HOME = Path(tempfile.mkdtemp(prefix="gl-pytest-home-"))
_BOOT_DEV_HOME = Path(tempfile.mkdtemp(prefix="gl-pytest-dev-"))
atexit.register(shutil.rmtree, _BOOT_HOME, True)
atexit.register(shutil.rmtree, _BOOT_DEV_HOME, True)

os.environ["GREENLIGHT_HOME"] = str(_BOOT_HOME)
os.environ["GREENLIGHT_DEV_HOME"] = str(_BOOT_DEV_HOME)
os.environ.setdefault("GREENLIGHT_ME", "octo")
os.environ["GREENLIGHT_ADE"] = "native"
(_BOOT_HOME / "imported.json").write_text("{}")  # never the first-run import of this machine's real ADEs (importers.first_run)
os.environ["GREENLIGHT_TMUX_SOCKET"] = f"gl-pytest-{os.getpid()}"  # dash.snapshot lists the app's tmux panes: never the real Basement's
os.environ.pop("GREENLIGHT_RUN", None)
os.environ["GREENLIGHT_USAGE"] = "off"  # usage.py: never the agents' usage APIs with your real sign-ins
os.environ["GREENLIGHT_NO_MICROTICK"] = "1"  # no real background tick: it would scan this machine's real repos
os.environ["GH_CONFIG_DIR"] = str(_BOOT_HOME / "gh")  # gh is signed out: a call a test didn't stub fails here, never on your account
for _token in ("GH_TOKEN", "GITHUB_TOKEN"):
    os.environ.pop(_token, None)
# glab is signed out too, and says so at once: the real one takes 30 s to, and could be on your account.
_BOOT_BIN = _BOOT_HOME / "bin"
_BOOT_BIN.mkdir()
(_BOOT_BIN / "glab").write_text("#!/bin/sh\necho '401 Unauthorized' >&2\nexit 1\n")
(_BOOT_BIN / "glab").chmod(0o755)
os.environ["PATH"] = f"{_BOOT_BIN}{os.pathsep}{os.environ['PATH']}"
os.environ.setdefault("GREENLIGHT_WARM_CHIEF", "0")  # warm_pool: tests opt in explicitly
os.environ["GREENLIGHT_TEST_LOCK"] = "held"  # a runner a test starts never waits on the host's real test lock


def _patch_loaded_modules(monkeypatch, home: Path) -> None:
    """Re-bind module-level state paths for any already-imported Greenlight modules."""
    gl = sys.modules.get("greenlight")
    cfg_store = sys.modules.get("_gl.config_store")
    cfg = None
    if gl is not None:
        cfg = copy.deepcopy(gl.DEFAULTS)
        monkeypatch.setattr(gl, "STATE", home)
        monkeypatch.setattr(gl, "CONFIG", cfg)
        monkeypatch.setattr(gl, "BOT", cfg["review_bot"])
        monkeypatch.setattr(gl, "ME", "octo")
        monkeypatch.setattr(gl, "REPO_MAIN", {})  # project -> main checkout: never another test's repos
        monkeypatch.setattr(gl, "UNTRUSTED", {})
        if hasattr(gl, "_REF_RESOLVED_CACHE"):
            monkeypatch.setattr(gl, "_REF_RESOLVED_CACHE", {})
    elif cfg_store is not None:
        cfg = copy.deepcopy(cfg_store.DEFAULTS)
    if cfg is not None and cfg_store is not None:
        monkeypatch.setattr(cfg_store, "_SHARED_CONFIG", cfg)

    if "asks" not in sys.modules:
        with contextlib.suppress(Exception):
            import asks as _asks  # noqa: PLC0415, F401
    bindings: dict[str, dict[str, object]] = {
        "autonomy": {"MEMORY": home / "MEMORY.md"},
        "chat": {"DIR": str(home / "chat"), "PIDFILE": str(home / "chat" / "pid"), "CODEX_SESSIONS": str(home / "codex")},
        "dash": {"MEMORY": home / "memory"},
        "diag": {"_leak": False, "MAX": 5 << 20},
        "ws_state": {"MEMORY": home / "memory"},
    }
    if cfg is not None:
        bindings["auto"] = {"CONFIG": cfg}
        bindings["harness"] = {"CONFIG": cfg}
        bindings["usage"] = {"CONFIG": cfg}

    fs = sys.modules.get("fullsend")
    if fs is not None:
        monkeypatch.setitem(fs.__dict__, "STATE", home)
        monkeypatch.setitem(fs.__dict__, "FILE", home / "fullsend.json")

    for mod_name, attrs in bindings.items():
        mod = sys.modules.get(mod_name)
        if mod is None:
            continue
        for attr, val in attrs.items():
            if hasattr(mod, attr):
                monkeypatch.setattr(mod, attr, val)


@pytest.fixture()
def gl_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated per-test GREENLIGHT_HOME directory with all loaded module paths rebound."""
    home = tmp_path / "gl-home"
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    monkeypatch.setenv("GREENLIGHT_ME", "octo")
    monkeypatch.delenv("GREENLIGHT_RUN", raising=False)
    monkeypatch.setattr("asks._spent", [float("inf")])  # bind even on a cold import, after isolating home
    _patch_loaded_modules(monkeypatch, home)
    state_io = sys.modules.get("_gl.state_io")
    if state_io is not None and hasattr(state_io, "clear_json_cache"):
        state_io.clear_json_cache()
    return home


@pytest.fixture()
def gl_dev_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Isolated per-test environment for scripts/dev.py (never touches ~/Applications or ~/.greenlight-dev)."""
    home = tmp_path / "dev-home"
    apps = tmp_path / "apps"
    support = tmp_path / "support"
    agents = tmp_path / "agents"
    for d in (home, apps, support, agents):
        d.mkdir()
    monkeypatch.setenv("GREENLIGHT_DEV_HOME", str(home))
    dev_mod = sys.modules.get("dev")
    if dev_mod is not None:
        monkeypatch.setattr(dev_mod, "HOME", home)
        monkeypatch.setattr(dev_mod, "ME", home / "dev.py")
        monkeypatch.setattr(dev_mod, "APPS", apps)
        monkeypatch.setattr(dev_mod, "SUPPORT", support)
        monkeypatch.setattr(dev_mod, "AGENTS", agents)
    return {"home": home, "apps": apps, "support": support, "agents": agents}


@pytest.fixture()
def git_repo(tmp_path: Path):
    """Factory that creates isolated git repositories under tmp_path."""

    def _make(name: str = "repo", *, branch: str = "main", bare: bool = False, commit: bool = True) -> Path:
        repo = (tmp_path / name).resolve()
        if bare:
            subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
            return repo
        subprocess.run(["git", "init", "-q", "-b", branch, str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
        if commit:
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "init"], check=True)
        return repo

    return _make


@pytest.fixture()
def synthetic_controls(monkeypatch):
    """The simulated CLIs in multi-provider routing tests support a synthetic no-tools switch."""
    import harness

    for name in ("agy", "gemini", "codex"):
        monkeypatch.setitem(harness.TEXT_CONTROLS, name, ["--synthetic-no-tools"])
        monkeypatch.setitem(harness.REVIEW_CONTROLS, name, ["--synthetic-no-tools"])


@pytest.fixture()
def signed_in_agents(monkeypatch):
    """Tests simulating agent launches need no local installations or sign-ins."""
    import harness
    monkeypatch.setattr(harness, "unavailable", lambda name, sub="default", **kw: None)
