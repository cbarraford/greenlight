"""Tests for scripts/tokens.py (design tokens from brand/DESIGN.md) and check_safety's zero-drift check."""
import re
import shutil
from pathlib import Path

import pytest

import check_safety
import tokens
from conftest import ROOT


@pytest.fixture
def spec():
    return tokens.load(ROOT)


@pytest.fixture
def repo(tmp_path):
    """A scratch copy of everything tokens.py reads and writes."""
    for rel in (tokens.SPEC, *tokens.PAGES, tokens.SWIFT):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, tmp_path / rel)
    return tmp_path


# ---- YAML subset ----

def test_front_matter_needs_fences():
    assert tokens.front_matter("---\na: 1\n---\nbody") == "a: 1"
    with pytest.raises(ValueError):
        tokens.front_matter("no front matter")


def test_strip_comment_respects_quotes():
    assert tokens.strip_comment('a: "#FFF"  # note') == 'a: "#FFF"'
    assert tokens.strip_comment("# whole line") == ""
    assert tokens.strip_comment("a: b#c") == "a: b#c"
    assert tokens.strip_comment("a: 'x # y'") == "a: 'x # y'"
    assert tokens.strip_comment("a: parent's limit   # note") == "a: parent's limit"  # an apostrophe isn't a quote
    assert tokens.split_top("it's, b") == ["it's", "b"]


def test_split_top_ignores_nested_and_quoted_commas():
    assert tokens.split_top('a, "b, c", [d, e], {f: g, h: i}') == ["a", '"b, c"', "[d, e]", "{f: g, h: i}"]


def test_scalar_types():
    assert tokens.scalar("12") == 12
    assert tokens.scalar("0.5") == 0.5
    assert tokens.scalar('"+0.006"') == "+0.006"
    assert tokens.scalar("'x'") == "x"
    assert tokens.scalar("neutral.2") == "neutral.2"
    assert tokens.scalar("[1, 2]") == [1, 2]
    assert tokens.scalar("{ a: 1, b: c }") == {"a": 1, "b": "c"}


def test_key_value():
    assert tokens.key_value('"0": none') == ("0", "none")
    assert tokens.key_value("fg.muted: neutral.12") == ("fg.muted", "neutral.12")
    assert tokens.key_value("block:") == ("block", None)
    with pytest.raises(ValueError):
        tokens.key_value("no colon here")


def test_parse_yaml_rejects_block_lists_and_duplicates():
    with pytest.raises(ValueError, match="block lists"):
        tokens.parse_yaml("items:\n  - name: x\n  - name: y\n")
    with pytest.raises(ValueError, match="duplicate key 'a'"):
        tokens.parse_yaml("a: 1\nb: 2\na: 3\n")


def test_parse_yaml_blocks_and_errors():
    text = "a:\n  b: 1  # c\n  c:\n    d: [x, y]\ne: { f: g }\n"
    assert tokens.parse_yaml(text) == {"a": {"b": 1, "c": {"d": ["x", "y"]}}, "e": {"f": "g"}}
    with pytest.raises(ValueError):
        tokens.parse_yaml("a: 1\n    b: 2\n")


def test_parse_matches_pyyaml_when_available():
    yaml = pytest.importorskip("yaml")
    text = tokens.front_matter((ROOT / tokens.SPEC).read_text())
    ours, theirs = tokens.parse_yaml(text), yaml.safe_load(text)

    def norm(v):  # PyYAML reads bare 0 keys and numbers the same way we do; compare as strings for safety
        if isinstance(v, dict):
            return {str(k): norm(x) for k, x in v.items()}
        if isinstance(v, list):
            return [norm(x) for x in v]
        return str(v)
    assert norm(ours) == norm(theirs)


def test_spec_shape(spec):
    assert set(spec["primitives"]) >= {"neutral", "signal", "amber", "yellow", "blue", "red"}
    for modes in spec["primitives"].values():
        assert len(modes["light"]) == len(modes["dark"]) == 12
    assert spec["semantic"]["status"]["needs"]["solid"] == "amber.9"


# ---- colour maths ----

def test_contrast_maths():
    assert tokens.wcag("#000000", "#FFFFFF") == pytest.approx(21, abs=0.01)
    assert tokens.wcag("#777777", "#777777") == pytest.approx(1)
    assert tokens.apca("#000000", "#FFFFFF") == pytest.approx(106, abs=1)
    assert tokens.apca("#FFFFFF", "#000000") == pytest.approx(-108, abs=1)
    assert tokens.apca("#808080", "#808080") == 0.0


def test_oklch_round_trip_and_gamut():
    assert tokens.oklch_hex((1.0, 0.0, 0)) == "#FFFFFF"
    assert tokens.oklch_hex((0.0, 0.0, 0)) == "#000000"
    assert not tokens.in_gamut(0.6, 0.4, 150)
    c = tokens.gamut_map(0.6, 0.4, 150)
    assert c < 0.4 and tokens.in_gamut(0.6, c, 150)
    assert tokens.gamut_map(0.5, 0.0, 0) == 0.0


def test_mix_hex_endpoints():
    assert tokens.mix_hex("#000000", "#FFFFFF", 1.0) == "#000000"
    assert tokens.mix_hex("#000000", "#FFFFFF", 0.0) == "#FFFFFF"


# ---- resolving ----

def test_ref_forms(spec):
    pal = tokens.palette(spec)
    assert tokens.ref("#abcdef", "light", pal) == "#ABCDEF"
    assert tokens.ref("white", "dark", pal) == "#FFFFFF"
    assert tokens.ref("ink", "dark", pal) == pal["neutral"]["light"][11]
    assert tokens.ref("neutral.2", "dark", pal) == pal["neutral"]["dark"][1]
    assert tokens.ref("accent.9", "light", pal) == pal["signal"]["light"][8]
    assert tokens.ref("accent.9", "light", pal, "teal") == pal["teal"]["light"][8]
    assert tokens.ref("accent.9", "light", pal, "graphite") == pal["neutral"]["light"][11]
    for bad in ("nope.3", "neutral.13", "neutral.x"):
        with pytest.raises(ValueError):
            tokens.ref(bad, "light", pal)


def test_resolve_and_increased(spec):
    base = tokens.resolve(spec)
    assert base["bg.canvas"]["dark"] == tokens.palette(spec)["neutral"]["dark"][0]
    assert "status.needs.glyph" not in base and "status.needs.solid" in base
    assert base["accent.on_solid"]["light"] == "#FFFFFF"
    assert tokens.resolve(spec, "graphite")["accent.on_solid"]["dark"] == tokens.palette(spec)["neutral"]["dark"][0]
    hc = tokens.increased(spec, base)
    assert set(hc) == {"fg.muted", "border.subtle", "border.default"}
    assert tokens.wcag(hc["fg.muted"]["light"], base["bg.surface"]["light"]) > \
        tokens.wcag(base["fg.muted"]["light"], base["bg.surface"]["light"])
    for bad in ("#000000", "white", "neutral.12 mixed 82.5% over bg.surface"):
        spec["semantic"]["increased_contrast"]["fg.muted"] = bad
        with pytest.raises(ValueError, match="increased_contrast.fg.muted"):
            tokens.increased(spec, base)


def test_teal_is_gamut_mapped(spec):
    for mode in tokens.MODES:
        for L, C, H in tokens.scales(spec)["teal"][mode]:
            assert tokens.in_gamut(L, C, H)


# ---- output ----

def test_css_block(spec):
    block = tokens.css_block(spec, "app/dashboard.html")
    assert block.startswith(tokens.OPEN) and block.endswith(tokens.CLOSE)
    for needle in ("--ds-bg-canvas:var(--ds-neutral-1)", "@media (prefers-color-scheme: light)",
                   "@media (prefers-contrast: more)", ':root[data-accent="teal"]',
                   "--ds-type-body:400 13px/16px", "--ds-radius-full:999px",
                   "--ds-duration-fast:150ms", "--ds-layout-hit-target-min:24px", "--ds-layout-measure:68ch"):
        assert needle in block, needle
    # Legacy v2 token aliases (tokens.ALIASES / tokens.alias_rule) were removed in scripts/tokens.py.
    assert ':root[data-tokens="v2"]' not in block
    assert "--fs-3:var(--ds-type-body-size)" not in block
    assert ':root[data-tokens="v2"]' not in tokens.css_block(spec, "app/terminal.html")


def test_every_var_in_the_block_is_defined(spec):
    block = tokens.css_block(spec, "app/dashboard.html")
    defined = set(re.findall(r"(--[\w-]+):", block))
    assert set(re.findall(r"var\((--[\w-]+)\)", block)) <= defined
    ink = tokens.palette(spec)["neutral"]["light"][11]
    appearances = block.count("--ds-bg-canvas:")  # one per appearance block: light, dark, and the forced Light/Dark ones
    assert appearances >= 2
    assert block.count(f"--ds-status-needs-on-solid:{ink};") == appearances  # ink is the same in every appearance
    assert "--ds-status-working-on-solid:#FFFFFF;" in block


def test_no_legacy_v2_aliases_in_pages(spec):
    # Replaces test_aliases_point_at_real_tokens after removing dead v2 ALIASES / alias_rule from scripts/tokens.py.
    assert not hasattr(tokens, "ALIASES")
    assert not hasattr(tokens, "alias_rule")
    for page in tokens.PAGES:
        block = tokens.css_block(spec, page)
        defined = set(re.findall(r"(--ds-[\w-]+):", block))
        assert ':root[data-tokens="v2"]' not in block, page
        assert not re.search(r"--fs-\d+:", block), page
        for target in re.findall(r"var\((--ds-[\w-]+)\)", block):
            assert target in defined, (page, target)


def test_every_referenced_token_is_defined(spec):
    for page in tokens.PAGES:
        block = tokens.css_block(spec, page)
        defined = set(re.findall(r"(--ds-[\w-]+):", block))
        missing = set(re.findall(r"var\((--ds-[\w-]+)\)", block)) - defined
        assert not missing, (page, sorted(missing))


def test_apply_block_inserts_then_replaces():
    html = "<head><style>a{}</style></head>"
    once = tokens.apply_block(html, tokens.OPEN + "x" + tokens.CLOSE)
    assert once.index(tokens.OPEN) < once.index("<style>a{}")
    twice = tokens.apply_block(once, tokens.OPEN + "y" + tokens.CLOSE)
    assert "x" + tokens.CLOSE not in twice and twice.count(tokens.OPEN) == 1
    with pytest.raises(ValueError, match="more than one ds-tokens block"):
        tokens.apply_block(twice + twice, tokens.OPEN + "z" + tokens.CLOSE)


def test_swift_source(spec):
    src = tokens.swift_source(spec)
    for needle in ("struct DSColor: Sendable", "struct DSAccent: Sendable", "static var bgCanvas: DSColor { DS.palette.bgCanvas }",
                   'DSTheme(id: "forest", name: "Forest",', "bgCanvas: DSColor(light: 0x", "enum AccentTeal",
                   "enum AccentGraphite", "static var solid: DSColor { DS.graphite.solid }",
                   "static let body = DSType(size: 13, line: 16, weight: 400",
                   "static let s12: CGFloat = 12", "static let fast: Double = 0.15",
                   "static let out: (Double, Double, Double, Double) = (0.23, 1.0, 0.32, 1.0)",
                   "static let hitTargetMin: CGFloat = 24",
                   "#if canImport(AppKit)", "func ns(dark isDark: Bool) -> NSColor", "func ui(dark isDark: Bool) -> UIColor"):
        assert needle in src, needle
    assert tokens.camel("status.your_move.on_solid") == "statusYourMoveOnSolid"


# ---- checks ----

def test_repo_is_clean():
    assert tokens.run_check(ROOT) == []


def test_check_stale_and_generate(repo):
    page = repo / "app/stage.html"
    page.write_text(page.read_text().replace("--ds-bg-canvas", "--ds-bg-canvaz", 1))
    (repo / tokens.SWIFT).unlink()
    errs = tokens.run_check(repo)
    assert any("stage.html" in e for e in errs) and any("Tokens.swift" in e for e in errs)
    assert sorted(tokens.generate(repo)) == sorted(["app/stage.html", tokens.SWIFT])
    assert tokens.generate(repo) == []
    assert tokens.run_check(repo) == []


def test_check_gamut_flags_out_of_gamut(spec):
    spec["primitives"]["signal"]["light"][8] = "0.53 0.40 150"
    assert any("signal.light.9" in e for e in tokens.check_gamut(spec))


def test_check_scales_flags_weak_text(spec):
    spec["primitives"]["neutral"]["light"][10] = "0.80 0.009 155"
    assert any("neutral.light: step 11" in e for e in tokens.check_scales(spec))


def test_check_pairs_flags_low_contrast(spec):
    spec["semantic"]["fg"]["muted"] = "neutral.8"
    assert any("fg.muted on bg." in e for e in tokens.check_pairs(spec))


def test_check_accents(spec, monkeypatch):
    assert tokens.spec_hues(spec) == ({"signal": 150, "teal": 190}, [25, 62, 95, 252])
    assert tokens.check_accents(spec) == []
    monkeypatch.setitem(tokens.ACCENT_HUES, "violet", 290)
    monkeypatch.setitem(tokens.ACCENT_HUES, "sky", 240)
    errs = tokens.check_accents(spec)
    assert any("violet" in e for e in errs) and any("sky" in e for e in errs)


def test_check_accents_reads_hues_from_the_spec(spec):
    spec["primitives"]["signal"]["light"][8] = "0.530 0.146 70"  # Signal moved next to amber (62)
    assert any("signal (hue 70)" in e for e in tokens.check_accents(spec))


def test_check_hex_notes(spec):
    text = (ROOT / tokens.SPEC).read_text()
    assert tokens.check_hex_notes(text, spec) == []
    bad = text.replace("# light sRGB: #FFFFFF", "# light sRGB: #000000", 1)
    assert tokens.check_hex_notes(bad, spec)
    amber, blue = (re.search(rf"  {n}:.*?\n    # light sRGB: [^\n]+", text, re.S).group(0).splitlines()[-1]
                   for n in ("amber", "blue"))
    swapped = text.replace(amber, "@@").replace(blue, amber).replace("@@", blue)
    assert swapped != text
    errs = tokens.check_hex_notes(swapped, spec)
    assert any("amber.light" in e for e in errs) and any("blue.light" in e for e in errs)


def test_main(repo, capsys):
    assert tokens.main(["check", "--root", str(repo)]) == 0
    (repo / tokens.SWIFT).write_text("// stale\n")
    assert tokens.main(["check", "--root", str(repo)]) == 1
    assert "TOKENS FAIL" in capsys.readouterr().err
    assert tokens.main(["generate", "--root", str(repo)]) == 0
    assert "wrote app/Sources/Tokens.swift" in capsys.readouterr().out
    assert tokens.main(["generate", "--root", str(repo)]) == 0
    assert "already up to date" in capsys.readouterr().out


# ---- drift ratchet (check_safety) ----

def _drift_repo(tmp: Path):
    (tmp / "app/Sources").mkdir(parents=True)
    (tmp / "scripts").mkdir()
    (tmp / "app/page.html").write_text(
        f'{tokens.OPEN}:root{{--x:#123456}}{tokens.CLOSE}<style>a{{color:#fff;font-size:12px;border-radius:4px;'
        "box-shadow:0 1px 2px rgba(0,0,0,.2)}b{box-shadow:none;color:var(--x)}</style><a href='#add'></a>")
    (tmp / "app/Sources/View.swift").write_text('let a = hex("FF9F0A"); Text("x").font(.system(size: 12)).cornerRadius: 8\n'
                                                 'tv.font = .monospacedSystemFont(ofSize: 11, weight: .regular)\n'
                                                 'b.font = .systemFont(ofSize: NSFont.systemFontSize)')
    (tmp / "app/Sources/ThemeBridge.swift").write_text('let theme = hex("123456")')
    (tmp / "app/Sources/Config.swift").write_text('let leaked = hex("123456")')
    return tmp


def test_drift_counts(tmp_path):
    counts = check_safety.drift_counts(_drift_repo(tmp_path))
    assert counts["app/page.html"] == {"colour": 3, "font_size": 1, "radius": 1, "shadow": 1}
    assert counts["app/Sources/View.swift"] == {"colour": 1, "font_size": 2, "radius": 1}
    # DRIFT_SWIFT_EXEMPT narrowed from Config.swift to ThemeBridge.swift in check_safety.py: Config.swift is now audited.
    assert counts["app/Sources/Config.swift"] == {"colour": 1, "font_size": 0, "radius": 0}
    assert "app/Sources/ThemeBridge.swift" not in counts


def test_drift_zero_tolerance(tmp_path):
    root = _drift_repo(tmp_path)
    errs = check_safety.check_drift(root)
    assert any("page.html: 3 literal colour values" in e for e in errs), errs
    assert any("View.swift: 1 literal colour values" in e for e in errs), errs
    (root / "app/page.html").write_text("<!doctype html><div>clean</div>")
    (root / "app/Sources/View.swift").write_text("let nothing = 0")
    (root / "app/Sources/Config.swift").write_text("let clean = 1")
    assert check_safety.check_drift(root) == []


def test_second_token_block_is_counted(tmp_path):
    root = _drift_repo(tmp_path)
    page = root / "app/page.html"
    page.write_text(page.read_text() + f"{tokens.OPEN}a{{color:#ff0000}}{tokens.CLOSE}")
    assert any("page.html: 4 literal colour" in e for e in check_safety.check_drift(root))


def test_repo_has_zero_drift():
    assert check_safety.check_drift(ROOT) == []
    counts = check_safety.drift_counts(ROOT)
    assert counts and all(n == 0 for kinds in counts.values() for n in kinds.values())


def test_themes_tint_the_neutral_scale(spec):
    # Settings › Appearance › Theme (DESIGN.md §2.6): the first theme is the default, each re-tints only the neutrals
    ids = list(tokens.themes(spec))
    assert ids[0] == tokens.default_theme(spec) == "forest" and {"night", "phosphor"} <= set(ids)
    raw, forest, night = (tokens.palette(spec, t) for t in (False, "forest", "night"))
    assert forest["neutral"] != raw["neutral"] != night["neutral"]
    assert forest["signal"] == raw["signal"] == night["signal"]  # accents and status hues are shared
    assert tokens.palette(spec)["neutral"] == forest["neutral"]  # no theme: the default


def test_theme_rules_pair_with_forced_appearance(spec):
    block = tokens.css_block(spec, "app/dashboard.html")
    night = tokens.palette(spec, "night")["neutral"]
    for mode in ("light", "dark"):
        assert f':root[data-theme="night"][data-appearance="{mode}"]{{--ds-neutral-1:{night[mode][0]};' in block
        assert f"--ds-status-needs-on-solid:{night['light'][11]};" in block
    assert ':root[data-theme="phosphor"]{--ds-type-family-ui:var(--ds-type-family-mono);' in block  # Phosphor sets the UI in mono once
    assert block.count("--ds-type-family-ui:var(--ds-type-family-mono);") == 1
    assert ':root[data-theme="forest"]' not in block  # the default is plain :root
    # the theme rules follow the appearance rules (same specificity: later wins), and the accents follow them
    assert block.index(':root[data-appearance="light"]') < block.index(':root[data-theme="night"]') < block.index(':root[data-accent="teal"]')


def test_every_theme_passes_the_contrast_checks(spec):
    assert tokens.check_pairs(spec) == [] and tokens.check_scales(spec) == []
    worse = dict(spec, themes={"grey": {"neutral_chroma": 0}, "mud": {"neutral_hue": 60, "neutral_chroma": 0.2, "dark_lift": 0.3}})
    assert any(e.startswith("[mud") for e in tokens.check_pairs(worse) + tokens.check_scales(worse))


def test_ci_status_is_teal_in_every_theme(spec):
    # CI running with no agent on it (DESIGN.md section 2.4) wears the Teal accent's scale: the one declared overlap
    assert spec["semantic"]["status"]["ci"]["hue"] == "teal" and "teal" in tokens.ACCENT_HUES
    for th in tokens.themes(spec):
        c, teal = tokens.resolve(spec, theme=th), tokens.palette(spec, th)["teal"]
        for m in tokens.MODES:
            assert (c["status.ci.bg"][m], c["status.ci.fg"][m]) == (teal[m][2], teal[m][10])
            assert tokens.wcag(c["status.ci.fg"][m], c["status.ci.bg"][m]) >= 4.5
            assert c["status.ci.bg"][m] != c["status.working.bg"][m]
    assert "--ds-status-ci-fg:var(--ds-teal-11);" in tokens.css_block(spec, "app/dashboard.html")
    assert "statusCiFg: DSColor(" in tokens.swift_source(spec)


def test_check_pairs_reads_status_words_on_their_tint_and_solids_on_the_ground(spec):
    spec["semantic"]["status"]["ci"]["bg"] = "teal.9"
    assert any("status.ci.fg on status.ci.bg" in e for e in tokens.check_pairs(spec))
    spec["semantic"]["status"]["ci"].update(bg="teal.3", solid="teal.4")
    errs = tokens.check_pairs(spec)
    assert any("status.ci.solid on bg.canvas (dark)" in e and "needs 3:1" in e for e in errs)
    assert not any("status.ci.fg on status.ci.bg" in e for e in errs)


def test_accent_guard_still_measures_ci_against_other_accents(spec):
    spec["semantic"]["status"]["ci"]["hue"] = "signal"  # a status on a primitive scale is measured like any other
    assert any("accent signal" in e for e in tokens.check_accents(spec))


def test_only_ci_may_sit_on_the_teal_accent(spec):
    spec["semantic"]["status"]["working"]["hue"] = "teal"
    assert any("accent teal" in e for e in tokens.check_accents(spec))
