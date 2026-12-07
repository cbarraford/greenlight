"""runner-health.yml's `queued` step, run as GitHub runs it (bash -eo pipefail) with `gh` and `sleep` stubbed
on a virtual clock: a slot still queued at 15 min fails naming it, one that starts by then passes."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "runner-health.yml"


def _step_script() -> str:
    m = re.search(r"- name: Every slot picked up its job\n.*?\n( +)run: \|\n((?:\1  .*\n|\n)+)", WORKFLOW.read_text(), re.S)
    assert m, "queued step's run block not found"
    pad = len(m.group(1)) + 2
    return "".join(line[pad:] + "\n" for line in m.group(2).splitlines())


def _run(tmp_path: Path, clears_at: float | None, fail_api_until: float = -1) -> subprocess.CompletedProcess:
    """Slots 5 and 12 stay queued until virtual second `clears_at` (None: never); the API errors before `fail_api_until`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    clock = tmp_path / "clock"
    clock.write_text("0")
    (bin_dir / "sleep").write_text(f'#!/bin/bash\necho $(( $(cat "{clock}") + $1 )) > "{clock}"\n')
    clear = "false" if clears_at is None else f'[ "$now" -ge {int(clears_at)} ]'
    (bin_dir / "gh").write_text(
        f'#!/bin/bash\nnow=$(cat "{clock}")\n'
        f'[ "$now" -lt {int(fail_api_until)} ] && exit 1\n'
        f'{clear} && {{ echo ""; exit 0; }}\n'
        'echo "health (slot-5), health (slot-12)"\n'
    )
    for f in ("sleep", "gh"):
        (bin_dir / f).chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "JOBS": "repos/o/r/actions/runs/1/attempts/1/jobs"}
    script = tmp_path / "step.sh"
    script.write_text(_step_script())
    p = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)], env=env, capture_output=True, text=True, timeout=30)
    p.elapsed = int(clock.read_text())  # type: ignore[attr-defined]
    return p


def test_all_slots_started_passes_at_once(tmp_path):
    p = _run(tmp_path, clears_at=0)
    assert p.returncode == 0 and "every slot picked up its job" in p.stdout
    assert p.elapsed == 0


def test_slot_starting_in_final_interval_passes(tmp_path):
    p = _run(tmp_path, clears_at=890)
    assert p.returncode == 0, p.stdout
    assert p.elapsed == 900


def test_still_queued_at_15_min_fails_naming_slots(tmp_path):
    p = _run(tmp_path, clears_at=None)
    assert p.returncode == 1
    assert "::error::still queued after 15 min" in p.stdout
    assert "slot-5" in p.stdout and "slot-12" in p.stdout
    assert p.elapsed == 900


def test_slot_starting_after_15_min_fails(tmp_path):
    assert _run(tmp_path, clears_at=901).returncode == 1


def test_api_blip_then_healthy_passes(tmp_path):
    p = _run(tmp_path, clears_at=0, fail_api_until=60)
    assert p.returncode == 0 and p.elapsed == 60
