The Aperture mark and app icon: six blades open on a hexagon of light.

Each logo is an upload on this system. Its id is in the index, `design-system.json`, under `assetGroups.Logos.files`; read it by that id, and as an image its address is `/_blob/<id>`.

| Name | What it is |
|---|---|
| `app-icon.svg` | The default app icon: Signal light `#5DEF88` and blades `#295C39` on a deep-green ground |
| `app-icon-dark.svg` | Its dark appearance |
| `app-icon-light.svg` | Its light appearance |
| `app-icon-mono.svg` | Its monochrome appearance |
| `mark.svg` | The lit mark: the blades at 50% and the light solid |
| `mark-idle.svg` | The blades alone, the opening empty |
| `mark-light.svg` | The light alone |

- The four app icons are full-colour artwork: place them as images, at 32px or larger, and never recolour them.
- The three marks are single-ink drawings on a 16 grid. Their uploads are previews drawn in one grey, the light theme's `ds-neutral-10`. To use a mark, take its source from `marks.json` (a map of name to SVG, in `currentColor`), inline it and set `color`: `ds-fg-default` on a ground, `ds-fg-muted` for the idle mark, and `ds-accent-solid` for `mark-light` laid over `mark-idle`. In a menu bar the mark is always monochrome.
- Clear space around the mark is the mark's height.
