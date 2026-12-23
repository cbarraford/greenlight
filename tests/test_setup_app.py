"""The app's setup screen (app/Sources/Setup.swift) against the scripts it stands in for before they're installed."""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import bins  # noqa: E402

SWIFT = (ROOT / "app/Sources/Setup.swift").read_text()


def test_setup_looks_where_the_scripts_look():
    m = re.search(r"static let dirs = \[(.*?)\]", SWIFT, re.S)
    assert m
    assert tuple(re.findall(r'"([^"]+)"', m.group(1))) == bins.DIRS


def test_boot_is_python():
    m = re.search(r'static let boot = """\n(.*?)\n    """', SWIFT, re.S)
    assert m
    compile(re.sub(r"^    ", "", m.group(1), flags=re.M).replace("\\\\", "\\"), "boot", "exec")
