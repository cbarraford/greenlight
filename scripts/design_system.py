#!/usr/bin/env python3
"""Greenlight's design system as the files of a claude.ai Design System: brand/DESIGN.md → tokens, brand book, cover.

    python3 scripts/design_system.py build OUT   # OUT must be empty or absent

OUT/project/ holds the system's text files at their published paths: tokens.json (light and dark, a usage note on every
token), README.md and each asset group's README.md (hand-written, from brand/system/), guide/*.md (DESIGN.md §1 to §12),
assets/Icons/icons.json and assets/Logos/marks.json (SVG source to inline) and the cover. OUT/uploads/<Group>/ holds the
pictures to upload as assets: the app icons as drawn, and the icons and marks with currentColor baked to one grey, since
an <img> has no text colour to inherit. The system's index (design-system.json) is not written: it lives on the
published system and records each upload. Every file is checked against the owner's leak.re, and the build fails closed.
"""
import argparse
import json
import math
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402
import tokens as T  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
HAND = "brand/system"
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
HEX = re.compile(r"^#[0-9a-f]{6}([0-9a-f]{2})?$")
LOGOS = {"app-icon": "icon/previews/default.svg", "app-icon-dark": "icon/previews/dark.svg",
         "app-icon-light": "icon/previews/light.svg", "app-icon-mono": "icon/previews/mono.svg"}
MARKS = ("mark", "mark-idle", "mark-light")
STEP_JOB = {1: "app background", 2: "subtle background", 3: "element background at rest", 4: "element background on hover",
            5: "element background when active or selected", 6: "subtle border", 7: "interactive border", 8: "border on hover",
            9: "solid fill", 10: "solid fill on hover", 11: "low-contrast text", 12: "high-contrast text"}
SCALE_ROLE = {"neutral": "the true-grey scale that carries the interface", "signal": "the brand go-green (the default accent)",
              "amber": "the needs-you status hue", "yellow": "the your-move status hue", "blue": "the working status hue",
              "red": "the crashed/failed status hue", "clay": "the Claude agent mark's hue", "teal": "the Teal accent option and the CI status hue"}
SEM = {
    "bg.canvas": "The window and page ground. Text on it: ds-fg-default, ds-fg-muted.",
    "bg.chrome": "Bars and sidebars. Never lighter than ds-bg-canvas in dark.",
    "bg.surface": "Cards and panels on the canvas. In light it lifts by being paler, not by a shadow.",
    "bg.raised": "Menus, popovers, sheets and the orb's disc, with ds-elevation-2 or -3.",
    "bg.sunken": "Wells: inputs, code blocks, log panes.",
    "element.rest": "A control's or row's background at rest (secondary button, chip, segmented track).",
    "element.hover": "The same control or row on hover.",
    "element.active": "The same control or row pressed or selected.",
    "border.subtle": "Hairlines and card edges, 1px, drawn once where two surfaces meet.",
    "border.default": "Interactive borders: inputs, outlined controls.",
    "border.hover": "An interactive border on hover.",
    "fg.default": "Primary text and icons.",
    "fg.muted": "Secondary text: meta lines, labels, quiet icons.",
    "fg.faint": "Placeholders, disabled text and inactive icons only. It is below 4.5:1 on every ground by design: never use "
                "it for text a person must read.",
    "fg.on_solid": "Text and icons on a dark solid fill.",
    "accent.solid": "The one primary action per view and the selected nav item. Under 3% of any screen. Text on it: "
                    "ds-accent-on-solid.",
    "accent.hover": "ds-accent-solid on hover.",
    "accent.fg": "Accent-coloured text and links on a ground or on ds-accent-subtle.",
    "accent.subtle": "The tinted background behind a selected item or an accent chip. Text on it: ds-accent-fg.",
    "accent.ring": "The focus ring's colour (see ds-ring).",
    "accent.on_solid": "Text and icons on ds-accent-solid.",
    "diff.add.bg": "An added line's background in a diff.", "diff.add.fg": "An added line's text and its + sign.",
    "diff.remove.bg": "A removed line's background in a diff.", "diff.remove.fg": "A removed line's text and its - sign.",
}
STATUS = {"needs": ("needs you", "diamond with !", True), "your_move": ("your move", "arrow in a circle", False),
          "working": ("an agent is working", "open ring", False),
          "ci": ("CI is running and no agent is on it", "hourglass, never spinning", False), "crashed": ("crashed or failed", "octagon with x", True),
          "queued": ("queued", "dotted circle", False), "waiting": ("waiting on others", "hourglass", False),
          "done": ("done or merged", "check in a circle", False)}
PART = {"bg": "tinted background", "border": "border on the tinted background", "solid": "solid fill (dots, hex fills, badges)",
        "fg": "text and glyph on the tinted background or the ground", "on_solid": "text and glyph on the solid fill"}
ELEV = {"0": "The content plane: no shadow.", "1": "A hovered card or a dragged item.",
        "2": "Menus, hover cards, tooltips and toasts.", "3": "Sheets, dialogs and the palette."}
ROLE = {"caption": "Timestamps and keyboard hints.", "label-sm": "Chips, pills and counts.", "label": "Buttons, row meta and tabs.",
        "body": "Single-line UI text.", "body-copy": "Multi-line prose: chat, goals, 'why' text. At most 68ch wide.",
        "strong": "Row titles.", "title-sm": "Panel and card titles.", "title": "Sheet and page titles.",
        "title-lg": "The workspace page hero. Once per view at most.", "display": "The one big number on a view. Once per view at most.",
        "code": "Code, branch names, paths, logs and the terminal. Not for small data labels."}
SAMPLE = {"caption": "4m ago", "label-sm": "3 failing", "label": "Open terminal", "body": "Waiting on review", "strong": "Needs you",
          "body-copy": "The agent rebased onto main and is waiting for CI before it asks you to merge.", "title-sm": "Merge requests",
          "title": "New workspace", "title-lg": "Greenlight", "display": "12", "code": "feat/sidebar-new-workspace"}
NOTE = {
    "space-2": "Inside a control only.", "space-4": "Icon-to-label gaps, the grid unit.", "space-8": "Padding inside small controls, gaps in a row.",
    "space-12": "Card padding.", "space-16": "Workspace-page card padding, the small gap between panels.", "space-24": "The gap between panels.",
    "space-32": "Section spacing.", "space-48": "Page margins on wide layouts.", "space-64": "The largest gap: empty states, hero spacing.",
    "radius-xs": "Tags and keycaps.", "radius-sm": "Controls and rows.", "radius-md": "Cards and menus.", "radius-lg": "Sheets and popovers.",
    "radius-full": "Pills, avatars and dots only.",
    "duration-instant": "Anything done 100+ times a day or from the keyboard: no motion.", "duration-press": "The press scale(.97).",
    "duration-fast": "Hover colour changes; the Reduce Motion fade.", "duration-base": "Menus, hover cards and toasts.",
    "duration-slow": "Sheets and dialogs.", "duration-drawer": "The sidebar.",
    "easing-out": "The default: entrances of menus, cards, sheets.", "easing-in-out": "The ride between floors.", "easing-drawer": "The sidebar.",
    "easing-color": "Colour transitions on hover.", "easing-linear": "Spinners and progress.",
    "layout-grid": "Everything sits on this grid.", "layout-hit-target-min": "The smallest hit area.", "layout-hit-target-primary": "The smallest primary control.",
    "layout-control-height-sm": "Small controls and dense rows.", "layout-control-height-md": "Default controls; sidebar tree rows.",
    "layout-control-height-lg": "Large controls and roomy rows.", "layout-bar-height": "The top bar.", "layout-footer-height": "The status footer.",
    "layout-sidebar-min": "Sidebar, narrowest.", "layout-sidebar-default": "Sidebar, default.", "layout-sidebar-max": "Sidebar, widest.",
    "layout-measure": "The widest a line of prose may run.",
}
FAMILY = {"space": "spacing", "radius": "radius", "duration": "duration", "easing": "easing", "layout": "layout"}
# Three references in the guide text point at sections the system leaves out (§8.3 concepts, §13 acceptance gate).
FIX = [("a single geometric form, chosen in §8.3.", "Aperture: six deep-green blades open on a hexagon of light, the board's own cell."),
       ("A §8.3 concept that suggests \"clear to proceed\"", "The Aperture mark (see Identity and icons)"),
       ("The critique agent (§13) checks", "A critique pass checks")]
GUIDE = {"01-foundations.md": ("Foundations", [("## 1. Overview", "## 8. Identity")]),
         "02-identity-and-icons.md": ("Identity and icons", [("## 8. Identity", "### 8.3 "), ("### 8.4 ", "## 10. Components")]),
         "03-components.md": ("Components", [("## 10. Components", "## 11. Voice")]),
         "04-voice-and-rules.md": ("Voice, do and don't", [("## 11. Voice", "## 13. Acceptance")])}


def need(ok, msg):
    if not ok:
        raise ValueError(msg)


def usage(path):
    if path in SEM:
        return SEM[path]
    _, state, part = path.split(".")
    meaning, glyph, asks = STATUS[state]
    extra = " Solid fills are reserved for the states that ask for you." if part == "solid" and not asks else ""
    return f"Status '{meaning}': {PART[part]}. Always paired with its glyph ({glyph}), never colour alone.{extra}"


def flat(shadow):
    """A shadow or scrim with each `oklch(L C H / a)` written as #rrggbbaa: the page's tokens take no function inside."""
    return re.sub(r"oklch\(([^/]+)/\s*([.\d]+)\)",
                  lambda m: T.oklch_hex(T.lch(m.group(1))).lower() + format(round(float(m.group(2)) * 255), "02x"), shadow)


def colours(spec, res, pal):
    out = [{"name": T.css_name(p)[2:], "value": {m: v[m].lower() for m in T.MODES}, "usage": usage(p)} for p, v in res.items()]
    out.append({"name": "ds-elevation-scrim", "value": {m: flat(spec["elevation"]["scrim"][m]) for m in T.MODES},
                "usage": "The scrim under sheets and dialogs only. Overlays like the inbox take ds-elevation-2 and no scrim."})
    out += [{"name": f"ds-accent-{n}", "value": {m: f"{{ds-signal-{n}}}" for m in T.MODES},
             "usage": f"Step {n} of the active accent scale (Signal by default): {STEP_JOB[n]}. Use the ds-accent-* semantic tokens in UI."}
            for n in STEP_JOB]
    out += [{"name": f"ds-{scale}-{n}", "value": {m: modes[m][n - 1].lower() for m in T.MODES},
             "usage": f"Step {n} of {scale}, {SCALE_ROLE[scale]}: {STEP_JOB[n]}. A primitive: UI uses the semantic tokens, artwork may use it directly."}
            for scale, modes in pal.items() for n in STEP_JOB]
    return out


def shadows(spec, res):
    out = []
    for k, note in ELEV.items():
        v = spec["elevation"][k]
        out.append({"name": f"ds-elevation-{k}", "value": v if isinstance(v, str) else {m: flat(v[m]) for m in T.MODES},
                    "usage": note + " Never animate a shadow; swap the token or move the element with transform."})
    ring = {m: f"0 0 0 2px {res['bg.canvas'][m].lower()}, 0 0 0 4px {res['accent.ring'][m].lower()}" for m in T.MODES}
    out.append({"name": "ds-ring", "value": ring,
                "usage": "The focus ring, as a box-shadow on :focus-visible only: 2px of ds-bg-canvas, then 2px of ds-accent-ring."})
    return out


def type_groups(static):
    styles: dict[str, list] = {"ui": [], "mono": []}
    for role in ROLE:
        m = re.match(r"(\d+) (\d+)px/(\d+)px var\(--ds-type-family-(\w+)\)", static[f"--ds-type-{role}"])
        if not m:
            raise ValueError(f"type role {role} is not 'weight size/line family'")
        weight, size, line, fam = m.groups()
        styles[fam].append({"name": f"ds-type-{role}", "fontSize": int(size), "lineHeight": f"{line}px",
                            "fontWeight": int(weight), "letterSpacing": static[f"--ds-type-{role}-track"],
                            "usage": ROLE[role], "sample": SAMPLE[role]})
    return [{"name": "Interface", "family": "ui", "styles": styles["ui"]}, {"name": "Code", "family": "mono", "styles": styles["mono"]}]


def tokens_json(spec):
    """The system's tokens.json: every family but `type` is a list of {name, value, usage}."""
    res, static = T.resolve(spec), dict(T.static_decls(spec))
    fams = {v: {"tokens": []} for v in FAMILY.values()} | {"shadow": {"tokens": shadows(spec, res)}}
    for name, value in static.items():
        key = name[5:]
        if key.split("-")[0] in FAMILY:
            fams[FAMILY[key.split("-")[0]]]["tokens"].append({"name": "ds-" + key, "value": value, "usage": NOTE[key]})
    return {"name": "Greenlight", "version": str(spec["version"]),
            "color": {"themes": [{"id": m, "name": m.title()} for m in T.MODES], "tokens": colours(spec, res, T.palette(spec))},
            "type": {"fonts": [], "families": {"ui": static["--ds-type-family-ui"], "mono": static["--ds-type-family-mono"]},
                     "groups": type_groups(static)},
            **{f: fams[f] for f in ("spacing", "radius", "shadow", "layout", "duration", "easing")}}


def validate(tokens, res):
    """What the page would silently drop, and the contrast the usage notes promise."""
    listed = [t for fam, body in tokens.items() if fam != "type" and isinstance(body, dict) for t in body["tokens"]]
    names = [t["name"] for t in listed]
    need(len(names) == len(set(names)), "duplicate token name")
    styles = [s["name"] for g in tokens["type"]["groups"] for s in g["styles"]]
    need(all(NAME.match(n) for n in names + styles), "token name outside the page's grammar")
    need(all(t["usage"] for t in listed), "token without a usage note")
    colour = {t["name"] for t in tokens["color"]["tokens"]}
    for t in tokens["color"]["tokens"]:
        need(all(HEX.match(v) or v[1:-1] in colour for v in t["value"].values()), f"colour {t['name']} is neither hex nor an alias")
    for t in tokens["shadow"]["tokens"]:
        need("var(" not in str(t["value"]) and "oklch" not in str(t["value"]), f"shadow {t['name']} holds a function")
    for fg in ("fg.default", "fg.muted", "accent.fg"):
        for bg in ("bg.canvas", "bg.surface"):
            need(all(T.wcag(res[fg][m], res[bg][m]) >= 4.5 for m in T.MODES), f"{fg} on {bg} is under 4.5:1")


def guide(md):
    """{file: text}: DESIGN.md §1 to §12 as four further sections of the brand book."""
    def cut(start, stop):
        a = md.index("\n" + start) + 1
        return md[a:md.index("\n" + stop, a) + 1]
    out = {}
    for name, (title, spans) in GUIDE.items():
        body = "".join(cut(a, b) for a, b in spans)
        for old, new in FIX:
            body = body.replace(old, new)
        need("§8.3" not in body and "§13" not in body, f"{name} points at a section the system leaves out")
        out[name] = f"# {title}\n\n{body.strip()}\n"
    return out


def ink(spec):
    """The one grey the uploaded previews are drawn in: it must read on a light and on a dark ground."""
    grey, res = T.palette(spec)["neutral"]["light"][9], T.resolve(spec)
    need(all(T.wcag(grey, res["bg.canvas"][m]) >= 3 for m in T.MODES), "the preview ink is under 3:1 on a canvas")
    return grey


def cover():
    """components/Cover/preview.html: the wordmark beside a green slab with the board's 19 cells cut out of it."""
    r, gap = 24, 4                      # ds-space-24 cell, ds-space-4 between cells
    w, pitch = math.sqrt(3) * r, 1.5 * r

    def hexagon(cx, cy):
        return " ".join(f"{cx + (r - gap) * math.sin(math.radians(60 * i)):.1f},{cy - (r - gap) * math.cos(math.radians(60 * i)):.1f}"
                        for i in range(6))
    blocks = [("slab", 720, -12, 252, 312), ("deep", 528, -12, 176, 188), ("tint", 528, 192, 176, 108)]
    cells = [(840 + w * (q + row / 2), 144 + pitch * row, "needs" if (q, row) == (1, -1) else "ground")
             for row in range(-2, 3) for q in range(-2, 3) if abs(q + row) <= 2]
    rects = "\n".join(f'  <rect class="{n} block" x="{x}" y="{y}" width="{bw}" height="{bh}"/>' for n, x, y, bw, bh in blocks)
    polys = "\n".join(f'  <polygon class="{c} cell" points="{hexagon(cx, cy)}"/>' for cx, cy, c in cells)
    return f"""<!-- @dsCard height=288 -->
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Greenlight</title>
<style>
  html, body {{ margin: 0; }}
  body {{ width: 960px; height: 288px; position: relative; overflow: hidden; background: var(--ds-bg-canvas); font-family: var(--font-ui); }}
  svg {{ position: absolute; inset: 0; }}
  .block {{ rx: var(--ds-radius-lg); }}
  .slab {{ fill: var(--ds-accent-solid); stroke: var(--ds-accent-solid); }}
  .deep {{ fill: var(--ds-signal-12); stroke: var(--ds-signal-12); }}
  .tint {{ fill: var(--ds-signal-6); stroke: var(--ds-signal-6); }}
  .ground {{ fill: var(--ds-bg-canvas); stroke: var(--ds-bg-canvas); }}
  .needs {{ fill: var(--ds-status-needs-solid); stroke: var(--ds-status-needs-solid); }}
  .cell {{ stroke-width: var(--ds-space-4); stroke-linejoin: round; }}
  .text {{ position: absolute; left: var(--ds-space-32); bottom: var(--ds-space-32); width: 440px; }}
  h1 {{ margin: 0; font-size: 72px; line-height: .95; font-weight: 600; letter-spacing: -0.01em; color: var(--ds-fg-default); }}
  p {{ margin: var(--ds-space-12) 0 0; font-size: 13px; line-height: 16px; letter-spacing: -0.006em; color: var(--ds-fg-muted); }}
</style>
</head>
<body>
<svg viewBox="0 0 960 288" width="960" height="288" aria-hidden="true">
  <!-- blocks: ds-accent-solid 240x288 slab, ds-signal-12 176x176, ds-signal-6 176x96, ds-status-needs-solid one cell
       arrangement: one tall slab bleeding off the top, right and bottom; two satellites stacked on its left, ds-space-16 apart, bleeding off the top and the bottom
       pattern: the literal motif, "The hexagon is Greenlight's one signature shape": the board's workspace cells, 19 of them cut out of the slab in ds-bg-canvas, one asking for you
       scales: cells ds-space-24 with ds-space-4 between, cell corners ds-space-4 round joins, blocks ds-radius-lg, text inset ds-space-32 -->
{rects}
{polys}
</svg>
<div class="text">
  <h1>Greenlight</h1>
  <p>Your agents, cleared to go.</p>
</div>
</body>
</html>
"""


def files(root, spec):
    """{path under OUT: text}: everything the build writes but the app icons, which are copied as drawn."""
    brand, grey = root / "brand", ink(spec)
    icons = {p.stem: p.read_text().strip() for p in sorted((brand / "icons/ui").glob("*.svg"))}
    marks = {m: (brand / "icon" / f"{m}.svg").read_text().strip() for m in MARKS}
    for name, svg in (icons | marks).items():
        need("currentColor" in svg and "<script" not in svg, f"{name}.svg is not a single-ink drawing")
    tokens = tokens_json(spec)
    validate(tokens, T.resolve(spec))
    out = {"project/tokens.json": json.dumps(tokens, indent=1, ensure_ascii=False) + "\n",
           "project/components/Cover/preview.html": cover(),
           "project/assets/Icons/icons.json": json.dumps(icons, indent=0) + "\n",
           "project/assets/Logos/marks.json": json.dumps(marks, indent=0) + "\n"}
    out |= {f"project/guide/{name}": text for name, text in guide((root / T.SPEC).read_text()).items()}
    out |= {f"project/{p.relative_to(root / HAND).as_posix()}": p.read_text() for p in sorted((root / HAND).rglob("*.md"))}
    out |= {f"uploads/Icons/{name}.svg": svg.replace("currentColor", grey) + "\n" for name, svg in icons.items()}
    out |= {f"uploads/Logos/{name}.svg": svg.replace("currentColor", grey) + "\n" for name, svg in marks.items()}
    return out


def gate(written):
    """Fail closed on anything private in what is about to leave the machine."""
    rx, home = diag.leak(strict=True), str(Path.home())
    for rel, text in written.items():
        need(not (rx and rx.search(text)), f"private term in {rel}")
        need(home not in text, f"home path in {rel}")


def build(root, out):
    """Write the system's files under `out`; returns their paths, relative to it."""
    need(not out.exists() or not any(out.iterdir()), f"{out.name} is not empty")
    written = files(root, T.load(root))
    written |= {f"uploads/Logos/{name}.svg": (root / "brand" / src).read_text() for name, src in LOGOS.items()}
    gate(written)
    for rel, text in written.items():
        (out / rel).parent.mkdir(parents=True, exist_ok=True)
        (out / rel).write_text(text)
    return sorted(written)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=("build",))
    ap.add_argument("out", help="an empty or absent folder to write project/ and uploads/ into")
    ap.add_argument("--root", default=str(ROOT), help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    with diag.span("design_system", op=args.cmd) as sp:
        try:
            written = build(Path(args.root), Path(args.out))
        except ValueError as e:
            print(f"DESIGN SYSTEM FAIL: {e}", file=sys.stderr)
            return 1
        sp["rows"] = len(written)
    uploads = sum(w.startswith("uploads/") for w in written)
    print(f"ok  wrote {len(written) - uploads} files to project/ and {uploads} pictures to uploads/")
    return 0


if __name__ == "__main__":
    diag.install("design_system")
    sys.exit(main())
