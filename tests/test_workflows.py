"""CI workflow invariants that a YAML-blind review misses."""
import re
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"


def test_fresh_home_steps_set_identity():
    # A step that points GREENLIGHT_HOME at a fresh dir runs real scripts/ with no me.json: without GREENLIGHT_ME,
    # `import greenlight` blocks on glab/gh identity lookups (40 s with hung forges, on the only macOS runner).
    for wf in sorted(WORKFLOWS.glob("*.yml")):
        for step in re.split(r"\n\s*- (?=name:|uses:|run:)", wf.read_text()):
            if "GREENLIGHT_HOME" in step:
                assert re.search(r"\bGREENLIGHT_ME\b", step), f"{wf.name}: a step sets GREENLIGHT_HOME without GREENLIGHT_ME"
