"""CI workflow invariants that a YAML-blind review misses."""
import re
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"


def _homes_without_identity(text):
    # Any `- key:` list item starts a step (`- if:`, `- env:`, `- timeout-minutes:` too, not just name/uses/run).
    return [s for s in re.split(r"\n\s*- (?=[\w-]+:)", text) if "GREENLIGHT_HOME" in s and not re.search(r"\bGREENLIGHT_ME\b", s)]


def _pins(text):
    return re.findall(r"uses:\s*['\"]?([\w./-]+)@([^\s'\"]+)", text)


def test_fresh_home_steps_set_identity():
    # A step that points GREENLIGHT_HOME at a fresh dir runs real scripts/ with no me.json: without GREENLIGHT_ME,
    # `import greenlight` blocks on glab/gh identity lookups (40 s with hung forges, on the only macOS runner).
    for wf in sorted(WORKFLOWS.glob("*.yml")):
        assert not _homes_without_identity(wf.read_text()), f"{wf.name}: a step sets GREENLIGHT_HOME without GREENLIGHT_ME"


def test_one_pin_per_action():
    # A job added after a pin bump (nightly's python-macos, #410) copied the old checkout/setup-node pins.
    # Every workflow must use the same pin per action, so a bump can't leave one job on Node 20.
    pins = {}
    for wf in sorted(WORKFLOWS.glob("*.yml")):
        for action, ref in _pins(wf.read_text()):
            pins.setdefault(action, {}).setdefault(ref, []).append(wf.name)
    mixed = {a: refs for a, refs in pins.items() if len(refs) > 1}
    assert not mixed, f"actions pinned to more than one ref: {mixed}"


def test_checks_see_every_step_shape():
    # A neighbour's GREENLIGHT_ME must not cover a step that starts with another key.
    for key in ("if: always()", "env:", "id: x", "timeout-minutes: 5"):
        wf = f"    steps:\n      - name: a\n        env:\n          GREENLIGHT_ME: ci\n      - {key}\n        run: GREENLIGHT_HOME=/tmp/h make\n"
        assert _homes_without_identity(wf), key
    assert _pins("- uses: a/b@new\n- uses: \"a/b@old\"\n- uses: 'a/b@v3'\n") == [("a/b", "new"), ("a/b", "old"), ("a/b", "v3")]
