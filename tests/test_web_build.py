"""Unit tests for scripts/web_build.py unified zero-npm WebView CSS/JS/diff assembly."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import web_build  # noqa: E402


def _seed_workspace(tmp_path: Path) -> None:
    (tmp_path / "app" / "web" / "shared").mkdir(parents=True, exist_ok=True)
    for spec in web_build.BLOCKS:
        src = Path(web_build.ROOT) / spec.source
        dst = tmp_path / spec.source
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    for page in ("app/dashboard.html", "app/terminal.html"):
        (tmp_path / page).write_text((Path(web_build.ROOT) / page).read_text(encoding="utf-8"), encoding="utf-8")


def test_web_build_check_passes_on_repo():
    assert web_build.check() == []
    names = {spec.name for spec in web_build.BLOCKS}
    assert {"ds-diff", "dom-shared", "format-shared", "hover-intent", "overlay-stack", "project-picker", "drag-shared"} <= names


def test_web_build_generate_and_drift_detection(tmp_path):
    _seed_workspace(tmp_path)
    assert web_build.check(tmp_path) == []

    # Mutate shared source and verify check catches drift and generate syncs both pages
    js_src = tmp_path / "app" / "web" / "shared" / "lifecycle.js"
    js_src.write_text(js_src.read_text(encoding="utf-8") + "\n// synced-check\n", encoding="utf-8")
    errs = web_build.check(tmp_path)
    assert len(errs) == 2
    changed = web_build.generate(tmp_path)
    assert sorted(changed) == ["app/dashboard.html", "app/terminal.html"]
    assert web_build.check(tmp_path) == []
    assert web_build.generate(tmp_path) == []

    # Mutate app/diff.js and verify unified ds-diff sync
    diff_src = tmp_path / "app" / "diff.js"
    diff_src.write_text("const GLDiff = 2;\n", encoding="utf-8")
    errs = web_build.check(tmp_path)
    assert len(errs) == 2 and all("ds-diff" in e and "differs" in e for e in errs)
    changed = web_build.generate(tmp_path)
    assert sorted(changed) == ["app/dashboard.html", "app/terminal.html"]
    assert web_build.check(tmp_path) == []
    assert "const GLDiff = 2;" in (tmp_path / "app/terminal.html").read_text(encoding="utf-8")


def test_web_build_diff_block_insertion_and_ordering(tmp_path, monkeypatch):
    diff_spec = next(s for s in web_build.BLOCKS if s.name == "ds-diff")
    monkeypatch.setattr(web_build, "BLOCKS", (diff_spec,))
    (tmp_path / "app").mkdir(parents=True)
    (tmp_path / "app/diff.js").write_text("const GLDiff = 1;\n", encoding="utf-8")
    page = '<html><script id="ds-icons">x</script><!-- /ds-icons -->\n<script>main()</script></html>'
    for rel in diff_spec.pages:
        (tmp_path / rel).write_text(page, encoding="utf-8")

    # Missing ds-diff block is detected and inserted right after ds-icons
    assert len(web_build.check(tmp_path)) == 2
    assert sorted(web_build.generate(tmp_path)) == sorted(diff_spec.pages)
    dash = (tmp_path / "app/dashboard.html").read_text(encoding="utf-8")
    assert dash.index("ds-icons") < dash.index('<script id="ds-diff">') < dash.index("main()")
    assert web_build.check(tmp_path) == []

    # Wrong ordering (ds-diff before ds-icons) fails check
    bad_order = f"{web_build.render_block(diff_spec, tmp_path)}\n<script id=\"ds-icons\">x</script><!-- /ds-icons -->"
    (tmp_path / "app/dashboard.html").write_text(bad_order, encoding="utf-8")
    assert any("must appear after" in e for e in web_build.check(tmp_path))

    # Missing ds-icons anchor fails generate
    (tmp_path / "app/terminal.html").write_text("<html></html>", encoding="utf-8")
    with pytest.raises(ValueError, match="missing anchor"):
        web_build.generate(tmp_path)


def test_web_build_guards_and_cli(tmp_path, monkeypatch):
    bad_js = tmp_path / "bad.js"
    bad_js.write_text("const s = '</script>';\n", encoding="utf-8")
    with pytest.raises(ValueError, match="</script>"):
        web_build.render_block(web_build.BlockSpec("x", "bad.js", "js", ("p.html",)), tmp_path)
    with pytest.raises(ValueError, match="</script>"):
        web_build.render_block(web_build.BlockSpec("x", "bad.js", "script", ("p.html",)), tmp_path)

    bad_css = tmp_path / "bad.css"
    bad_css.write_text("/* </style> */\n", encoding="utf-8")
    with pytest.raises(ValueError, match="</style>"):
        web_build.render_block(web_build.BlockSpec("x", "bad.css", "css", ("p.html",)), tmp_path)

    # Missing marker fails both check and generate
    _seed_workspace(tmp_path)
    (tmp_path / "app/dashboard.html").write_text("<html></html>", encoding="utf-8")
    (tmp_path / "app/terminal.html").write_text("<html></html>", encoding="utf-8")
    assert any("found 0" in e for e in web_build.check(tmp_path))
    with pytest.raises(ValueError, match="missing"):
        web_build.generate(tmp_path)

    # CLI exit codes
    assert web_build.main(["check"]) == 0
    monkeypatch.setattr(web_build, "check", lambda _root=None: ["drift!"])
    assert web_build.main(["check"]) == 1
    monkeypatch.setattr(web_build, "generate", lambda _root=None: ["app/dashboard.html"])
    assert web_build.main(["generate"]) == 0
    monkeypatch.setattr(web_build, "generate", lambda _root=None: [])
    assert web_build.main(["generate"]) == 0
    with pytest.raises(SystemExit) as exc:
        web_build.main(["unknown-cmd"])
    assert exc.value.code == 2
