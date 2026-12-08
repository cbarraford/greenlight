"""runner-health.yml's `queued` step, run as GitHub runs it (bash -eo pipefail) with `gh` and `sleep` stubbed
on a virtual clock and the step's own jq filter run on a jobs payload: a slot still queued at 15 min fails naming
it, one that starts by then passes, and a failing jobs API is reported as that, not as a queued slot."""
from __future__ import annotations

import json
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


def _jobs(stuck: str) -> str:
    """The jobs payload: the watcher running, slot-1 done, slots 5 and 12 in `stuck` status (in_progress once started)."""
    jobs = [("queued", "in_progress"), ("health (slot-1)", "completed"), ("health (slot-5)", stuck), ("health (slot-12)", stuck)]
    return json.dumps({"total_count": len(jobs), "jobs": [{"name": n, "status": st} for n, st in jobs]})


def _run(tmp_path: Path, clears_at: float | None, api_down: tuple[int, int] = (0, 0), stuck: str = "queued") -> subprocess.CompletedProcess:
    """Slots 5 and 12 stay `stuck` until virtual second `clears_at` (None: never); the API errors from api_down[0] to api_down[1]."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    clock = tmp_path / "clock"
    clock.write_text("0")
    (tmp_path / "stuck.json").write_text(_jobs(stuck))
    (tmp_path / "started.json").write_text(_jobs("in_progress"))
    (bin_dir / "sleep").write_text(f'#!/bin/bash\necho $(( $(cat "{clock}") + $1 )) > "{clock}"\n')
    clear = "false" if clears_at is None else f'[ "$now" -ge {int(clears_at)} ]'
    # Like `gh api URL --jq EXPR`: the payload through the step's own filter, printed raw.
    (bin_dir / "gh").write_text(
        f'#!/bin/bash\nnow=$(cat "{clock}")\n'
        f'[ "$now" -ge {api_down[0]} ] && [ "$now" -lt {api_down[1]} ] && exit 1\n'
        '[ "$1 $3" = "api --jq" ] || { echo "unexpected gh call: $*" >&2; exit 2; }\n'
        f'payload="{tmp_path}/stuck.json"; {clear} && payload="{tmp_path}/started.json"\n'
        'jq -r "$4" "$payload"\n'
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
    p = _run(tmp_path, clears_at=901)
    assert p.returncode == 1 and "still queued after 15 min" in p.stdout and "slot-12" in p.stdout, p.stdout


def test_api_blip_then_healthy_passes(tmp_path):
    p = _run(tmp_path, clears_at=0, api_down=(0, 60))
    assert p.returncode == 0 and p.elapsed == 60


def test_any_unstarted_status_counts_as_not_picked_up(tmp_path):
    for stuck in ("pending", "waiting", "requested"):
        d = tmp_path / stuck
        d.mkdir()
        p = _run(d, clears_at=None, stuck=stuck)
        assert p.returncode == 1 and "health (slot-5), health (slot-12)" in p.stdout, (stuck, p.stdout)


def test_failed_final_poll_keeps_the_slots_last_seen(tmp_path):
    p = _run(tmp_path, clears_at=None, api_down=(900, 10**6))
    assert p.returncode == 1
    assert "slot-5" in p.stdout and "slot-12" in p.stdout and "as of minute 14; the polls after it failed" in p.stdout, p.stdout


def test_api_down_throughout_is_reported_as_the_api(tmp_path):
    p = _run(tmp_path, clears_at=0, api_down=(0, 10**6))
    assert p.returncode == 1 and p.elapsed == 900
    assert "jobs API failed on every poll" in p.stdout and "still queued" not in p.stdout, p.stdout
