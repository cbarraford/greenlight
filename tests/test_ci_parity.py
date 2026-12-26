"""CI runs what the Makefile runs: a check in `make lint`, `typecheck-py` or `test-ui` can't be missing from tests.yml."""
import re
import shlex
import subprocess
from pathlib import Path

import tryout

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/tests.yml").read_text()
MAKEFILE = (ROOT / "Makefile").read_text()


def recipe(target):
    """A Makefile target's commands, as CI spells them ($(PY) is python3)."""
    m = re.search(rf"^{re.escape(target)}:.*\n((?:\t.*\n)+)", MAKEFILE, re.M)
    assert m, f"no recipe for `{target}` in the Makefile"
    return [row.strip().replace("$(PY)", "python3") for row in m.group(1).splitlines()]


def job(name):
    m = re.search(rf"^  {re.escape(name)}:\n((?:(?:    .*)?\n)+)", WORKFLOW, re.M)
    assert m, f"no job `{name}` in tests.yml"
    return m.group(1)


def commands(name):
    """The commands every run of a job runs: a step with its own `if:` doesn't count."""
    steps = re.split(r"^      - ", job(name), flags=re.M)[1:]
    return {row.strip().removeprefix("run: ") for step in steps if not re.search(r"^(?:        )?if:", step, re.M)
            for row in step.splitlines()}


def shellchecked(cmd):
    """The scripts a shellcheck command covers, its globs expanded."""
    return {p.relative_to(ROOT).as_posix() for arg in cmd.split()[3:] for p in ROOT.glob(arg)}


def test_python_job_runs_every_make_lint_check():
    lint, ci = recipe("lint"), commands("python-and-lint")
    parity = {f"python3 scripts/{name}.py check" for name in ("tokens", "icons", "contracts", "web_build")}
    assert parity <= set(lint)  # web_build.py took over diffjs.py: it checks app/diff.js in both pages
    shell = [cmd for cmd in lint if cmd.startswith("shellcheck -S warning ")]
    assert len(shell) == 1
    missing = [cmd for cmd in [*lint, *recipe("typecheck-py")] if cmd not in ci and cmd not in shell]
    assert not missing, f"`make` checks python-and-lint doesn't run: {missing}"
    ci_shell = next(cmd for cmd in ci if cmd.startswith("shellcheck -S warning "))
    assert shellchecked(shell[0]) and shellchecked(shell[0]) <= shellchecked(ci_shell)


def test_native_shards_run_every_make_test_ui_suite():
    suites = [cmd.removeprefix("python3 ") for cmd in recipe("test-ui")]
    assert "tests/test_uitest_relaunch.py" in suites
    sharded = [s for row in re.findall(r"^ +suites: (.+)$", job("macos-native-ui"), re.M) for s in row.split()]
    assert sorted(sharded) == sorted(suites)  # each in one shard, once
    # A change to a suite alone must start the job.
    shared = re.search(r"^ +(shared=\(.+\))$", job("changes"), re.M)
    assert shared
    out = subprocess.run(["bash", "-c", f'{shared.group(1)}; printf "%s\\n" "${{shared[@]}}"'],
                         capture_output=True, text=True, check=True).stdout
    assert set(suites) <= set(out.split())


def test_green_native_shards_stand_in_for_make_test_ui():
    name = re.search(r"^    name: (.+)$", job("macos-native-ui"), re.M)
    shards = re.findall(r"^ +- name: (\S+)\n +suites:", job("macos-native-ui"), re.M)
    assert name
    checks = {name.group(1).replace("${{ matrix.name }}", s) for s in shards}
    assert len(checks) == len(shards) > 1
    assert "test-ui" in tryout.ci_reusable_gates(checks)
    for missing in checks:  # one shard ran only part of the suite
        assert "test-ui" not in tryout.ci_reusable_gates(checks - {missing})


def _swiftc_inputs(args_str):
    """Non-flag path inputs to swiftc (fails closed on headers, quoted paths, or extra files)."""
    inputs = []
    tokens = iter(shlex.split(args_str))
    for tok in tokens:
        if tok == "-o":
            next(tokens, None)
        elif not tok.startswith("-"):
            inputs.append(tok)
    return inputs


def test_the_cached_swift_binary_is_keyed_on_all_it_is_built_from():
    native = job("macos-native-ui")
    compiled = re.search(r"^ +run: swiftc (.+)$", native, re.M)
    key = re.search(r"^ +key: greenlight-ci-(.+)$", native, re.M)
    assert compiled and key
    inputs = _swiftc_inputs(compiled.group(1))
    assert inputs and all(f"'{a}'" in key.group(1) for a in inputs)
    assert "'.github/workflows/tests.yml'" in key.group(1)  # the flags
    assert "env.MAC_IMAGE" in key.group(1)  # the toolchain
    # Fail closed on non-.swift inputs and quoted paths.
    assert _swiftc_inputs('-Onone -import-objc-header app/Bridge.h "app/Sources/App.swift" -o out') == [
        "app/Bridge.h",
        "app/Sources/App.swift",
    ]


def test_cached_tmux_keeps_homebrew_link_state_and_recovery():
    swift = job("macos-swift")
    assert "/opt/homebrew/bin/tmux" in swift
    assert "/opt/homebrew/var/homebrew/linked/tmux" in swift
    assert "rm -f /opt/homebrew/bin/tmux" in swift
    assert "brew link --overwrite tmux" in swift


def test_gate_requires_both_jobs():
    gate = job("ci-gate")
    needs = re.search(r"^    needs: \[(.+)\]$", gate, re.M)
    assert needs and {"python-and-lint", "macos-native-ui"} <= set(needs.group(1).split(", "))
    assert "continue-on-error" not in WORKFLOW
