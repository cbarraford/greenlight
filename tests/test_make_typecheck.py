"""Off a Mac, `make typecheck` asks the shared test Mac for a Swift typecheck only when the branch changes what it reads."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# Stands in for python3: the config check is real, every script it's asked for is only named
PY = """#!/bin/sh
if [ "$2" = configured ]; then exec "{python}" "{script}" configured; fi
if [ "$2" = run ] && [ -f fail-run ]; then exit 7; fi
echo "ran $*"
"""


@pytest.fixture
def typecheck(tmp_path):
    repo, home, py = tmp_path / "repo", tmp_path / "home", tmp_path / "py"
    (repo / "app/Sources").mkdir(parents=True)
    home.mkdir()
    (home / "config.json").write_text('{"tryout": {"host": "test-mac"}}')
    shutil.copy(ROOT / "Makefile", repo / "Makefile")
    (repo / "app/Sources/A.swift").write_text("let a = 1\n")
    py.write_text(PY.format(python=sys.executable, script=ROOT / "scripts/tryout.py"))
    py.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "MAKE", "GREENLIGHT_TRYOUT_HOST"))} | {"GREENLIGHT_HOME": str(home)}

    def git(*args):
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t", *args], check=True,
                       capture_output=True, env=env)

    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-qm", "main")
    git("update-ref", "refs/remotes/origin/main", "HEAD")

    def run(**overrides):
        out = subprocess.run(["make", "typecheck", "DARWIN=", f"PY={py}"], cwd=repo, env=env | overrides, check=True,
                             capture_output=True, text=True).stdout
        assert "ran scripts/mypy_ratchet.py" in out  # mypy always runs
        return "ran scripts/tryout.py run --require --gates typecheck" in out

    return repo, git, run


def test_a_branch_without_swift_leaves_the_test_mac_alone(typecheck):
    repo, git, run = typecheck
    (repo / "a.py").write_text("a = 1\n")
    (repo / "app/Tools").mkdir()
    (repo / "app/Tools/sim.swift").write_text("let b = 1\n")  # a script of its own, which the typecheck doesn't read
    git("add", "-A")
    git("commit", "-qm", "python only")
    assert not run()


@pytest.mark.parametrize("path", ["app/Sources/A.swift", "app/Sources/New.swift", "app/Tests/T.swift", "app/sdk.sh", "Makefile"])
def test_any_input_of_the_swift_typecheck_runs_it(typecheck, path):
    repo, git, run = typecheck
    f = repo / path
    f.parent.mkdir(exist_ok=True)
    with open(f, "a", encoding="utf-8") as fh:
        fh.write("# changed\n")
    assert run()  # not committed, or not even added
    git("add", "-A")
    git("commit", "-qm", "swift")
    assert run()


def test_an_unknown_base_runs_it(typecheck):
    _, git, run = typecheck
    git("checkout", "-q", "--orphan", "unrelated")
    git("commit", "-qm", "no history in common with main")
    assert run()


def test_discovery_routes_and_no_host_skip(typecheck, tmp_path):
    repo, _, run = typecheck
    (repo / "app/sdk.sh").write_text("# changed")
    config = tmp_path / "home/config.json"
    assert run(GREENLIGHT_TRYOUT_HOST="   ")  # whitespace-only override keeps configured host
    config.unlink()
    assert not run()
    assert not run(GREENLIGHT_TRYOUT_HOST="   ")
    assert run(GREENLIGHT_TRYOUT_HOST="env-only")
    config.write_text('{"tryout":{"host":null,"hosts":["pool"]}}')
    assert run()
    with pytest.raises(subprocess.CalledProcessError):
        run(GREENLIGHT_TRYOUT_HOST="-invalid")
    (repo / "fail-run").touch()
    with pytest.raises(subprocess.CalledProcessError):
        run()
    (repo / "fail-run").unlink()
    for broken in (
        "{",
        "[]",
        '{"tryout":null}',
        '{"tryout":false}',
        '{"tryout":{"host":123}}',
        '{"tryout":{"hosts":"mini"}}',
        '{"tryout":{"hosts":[123]}}',
    ):
        config.write_text(broken)
        with pytest.raises(subprocess.CalledProcessError):
            run()
    config.write_text('{"tryout":{"host":123}}')
    with pytest.raises(subprocess.CalledProcessError):
        run(GREENLIGHT_TRYOUT_HOST="env-only")
