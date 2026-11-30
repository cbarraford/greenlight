"""diffjs.py: app/diff.js inlined into the pages, and the check that keeps them in step. python3 tests/test_diffjs.py"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
os.environ["GREENLIGHT_HOME"] = tempfile.mkdtemp()
import diffjs  # noqa: E402

REPO = Path(__file__).resolve().parent.parent

# the repo itself is in step: both pages carry app/diff.js once, after the icons
assert diffjs.check(REPO) == [], diffjs.check(REPO)

with tempfile.TemporaryDirectory() as d:
    root = Path(d)
    (root / "app").mkdir()
    (root / "app/diff.js").write_text("const GLDiff = 1;\n")
    page = '<html><script id="ds-icons">x</script><!-- /ds-icons -->\n<script>main()</script></html>'
    for rel in diffjs.PAGES:
        (root / rel).write_text(page)
    assert len(diffjs.check(root)) == 2  # no block yet
    assert diffjs.generate(root) == list(diffjs.PAGES)
    text = (root / "app/dashboard.html").read_text()
    assert text.index("ds-icons") < text.index('<script id="ds-diff">') < text.index("main()"), text
    assert "const GLDiff = 1;" in text and diffjs.check(root) == []
    assert diffjs.generate(root) == []  # idempotent
    (root / "app/diff.js").write_text("const GLDiff = 2;\n")
    assert all("differs" in e for e in diffjs.check(root)) and len(diffjs.check(root)) == 2
    assert diffjs.generate(root) == list(diffjs.PAGES) and diffjs.check(root) == []
    assert "GLDiff = 2" in (root / "app/terminal.html").read_text() and "GLDiff = 1" not in (root / "app/terminal.html").read_text()
    (root / "app/diff.js").write_text("x = '</script>';\n")  # would end the inline block early
    try:
        diffjs.generate(root)
        raise AssertionError("a closing script tag must be refused")
    except ValueError:
        pass
    (root / "app/diff.js").write_text("const GLDiff = 3;\n")
    (root / "app/terminal.html").write_text("<html></html>")
    try:
        diffjs.generate(root)
        raise AssertionError("no ds-icons block: nowhere to put it")
    except ValueError:
        pass
    assert diffjs.main(["check", "--root", str(REPO)]) == 0
print("ok")
