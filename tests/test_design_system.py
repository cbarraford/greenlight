"""Tests for scripts/design_system.py (brand/DESIGN.md as the files of a claude.ai Design System)."""
import json
import re

import pytest

import design_system as ds
import tokens
from conftest import ROOT


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    out = tmp_path_factory.mktemp("ds") / "out"
    return out, ds.build(ROOT, out)


def test_build_writes_the_system_but_no_index(built):
    out, written = built
    assert {"project/README.md", "project/tokens.json", "project/components/Cover/preview.html",
            "project/assets/Icons/icons.json", "project/assets/Logos/marks.json", "project/assets/Logos/README.md",
            "project/guide/03-components.md", "uploads/Logos/app-icon.svg"} <= set(written)
    assert not (out / "project/design-system.json").exists()
    assert (out / "project/components/Cover/preview.html").read_text().startswith("<!-- @dsCard height=288 -->\n")
    assert "§8.3" not in (out / "project/guide/02-identity-and-icons.md").read_text()


def test_tokens_follow_the_spec_in_both_themes(built):
    doc = json.loads((built[0] / "project/tokens.json").read_text())
    res = tokens.resolve(tokens.load(ROOT))
    colour = {t["name"]: t["value"] for t in doc["color"]["tokens"]}
    assert colour["ds-bg-canvas"] == {m: res["bg.canvas"][m].lower() for m in tokens.MODES}
    assert colour["ds-accent-9"]["dark"] == "{ds-signal-9}"
    assert re.fullmatch(r"#[0-9a-f]{8}", colour["ds-elevation-scrim"]["light"])
    assert sum(len(g["styles"]) for g in doc["type"]["groups"]) == len(ds.ROLE)
    assert all(doc[f]["tokens"] for f in ("spacing", "radius", "shadow", "layout", "duration", "easing"))


def test_uploads_carry_an_ink_and_the_sources_keep_currentcolor(built):
    out, written = built
    icons = json.loads((out / "project/assets/Icons/icons.json").read_text())
    previews = [w for w in written if w.startswith("uploads/Icons/")]
    assert len(previews) == len(icons) == len(list((ROOT / "brand/icons/ui").glob("*.svg")))
    assert all("currentColor" in svg for svg in icons.values())
    assert set(json.loads((out / "project/assets/Logos/marks.json").read_text())) == set(ds.MARKS)
    for rel in previews + [f"uploads/Logos/{m}.svg" for m in ds.MARKS]:
        assert "currentColor" not in (out / rel).read_text()


def test_build_refuses_a_folder_with_something_in_it(tmp_path):
    (tmp_path / "keep.txt").write_text("mine")
    with pytest.raises(ValueError, match="not empty"):
        ds.build(ROOT, tmp_path)
    assert ds.main(["build", str(tmp_path)]) == 1
    assert [p.name for p in tmp_path.iterdir()] == ["keep.txt"]


def test_validate_rejects_what_the_page_would_drop():
    spec = tokens.load(ROOT)
    doc, res = ds.tokens_json(spec), tokens.resolve(spec)
    ds.validate(doc, res)
    twice = json.loads(json.dumps(doc))
    twice["radius"]["tokens"].append(dict(doc["spacing"]["tokens"][0]))
    with pytest.raises(ValueError, match="duplicate"):
        ds.validate(twice, res)
    named = json.loads(json.dumps(doc))
    named["color"]["tokens"][0]["value"]["light"] = "transparent"
    with pytest.raises(ValueError, match="neither hex nor an alias"):
        ds.validate(named, res)


def test_gate_fails_closed_on_a_private_term_or_a_home_path(monkeypatch):
    monkeypatch.setattr(ds.diag, "leak", lambda strict=False: re.compile("zebracorn", re.I))
    ds.gate({"a.md": "plain"})
    with pytest.raises(ValueError, match="private term in a.md"):
        ds.gate({"a.md": "the Zebracorn account"})
    with pytest.raises(ValueError, match="home path"):
        ds.gate({"a.md": f"see {ds.Path.home()}/notes"})


def test_main_builds_into_a_new_folder(tmp_path, capsys):
    assert ds.main(["build", str(tmp_path / "new")]) == 0
    assert "pictures to uploads/" in capsys.readouterr().out
    assert (tmp_path / "new/project/tokens.json").exists()
