"""Unit tests for scripts/web_build.py shared WebView CSS/JS assembly."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import web_build  # noqa: E402


def test_web_build_check_passes_on_repo():
    assert web_build.check() == []


def test_web_build_generate_and_drift_detection(tmp_path):
    (tmp_path / "app" / "web" / "shared").mkdir(parents=True)
    for spec in web_build.BLOCKS:
        src = Path(web_build.ROOT) / spec.source
        (tmp_path / spec.source).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    for page in ("app/dashboard.html", "app/terminal.html"):
        (tmp_path / page).write_text((Path(web_build.ROOT) / page).read_text(encoding="utf-8"), encoding="utf-8")

    assert web_build.check(tmp_path) == []
    # Mutate shared source and verify check catches drift and generate syncs both pages
    js_src = tmp_path / "app" / "web" / "shared" / "lifecycle.js"
    js_src.write_text(js_src.read_text(encoding="utf-8") + "\n// synced-check\n", encoding="utf-8")
    errs = web_build.check(tmp_path)
    assert len(errs) == 2
    changed = web_build.generate(tmp_path)
    assert sorted(changed) == ["app/dashboard.html", "app/terminal.html"]
    assert web_build.check(tmp_path) == []
    # Idempotent second generate produces no changes
    assert web_build.generate(tmp_path) == []


def test_web_build_guards_and_cli(tmp_path, monkeypatch):
    import pytest

    bad_js = tmp_path / "bad.js"
    bad_js.write_text("const s = '</script>';\n", encoding="utf-8")
    with pytest.raises(ValueError, match="</script>"):
        web_build.render_block(web_build.BlockSpec("x", "bad.js", "js", ("p.html",)), tmp_path)

    bad_css = tmp_path / "bad.css"
    bad_css.write_text("/* </style> */\n", encoding="utf-8")
    with pytest.raises(ValueError, match="</style>"):
        web_build.render_block(web_build.BlockSpec("x", "bad.css", "css", ("p.html",)), tmp_path)

    # Missing marker fails both check and generate
    (tmp_path / "app" / "web" / "shared").mkdir(parents=True)
    for spec in web_build.BLOCKS:
        src = Path(web_build.ROOT) / spec.source
        (tmp_path / spec.source).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "app/dashboard.html").write_text("<html></html>", encoding="utf-8")
    (tmp_path / "app/terminal.html").write_text("<html></html>", encoding="utf-8")
    assert any("found 0" in e for e in web_build.check(tmp_path))
    with pytest.raises(ValueError, match="missing markers"):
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
