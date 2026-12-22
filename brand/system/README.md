Greenlight is an agent manager for coding-agent workspaces: a macOS menu bar app with a dashboard (Center), a terminal window (Basement) and a chat. Its tagline is "Your agents, cleared to go."

## Character

**Quiet precision.** Calm, exact, fast. The greys carry the interface, and colour appears only where something asks for you. The references are Linear, Raycast and Things 3.

Greenlight is not a neon cockpit, a glassy showcase, a marketing page, or a rainbow of status colours.

1. **Colour means "look here."** If nothing needs you, the screen is nearly monochrome.
2. **Chrome recedes, work comes forward.** Bars and sidebars are quieter than the content.
3. **Structure is felt, not seen.** Separate with space and surface steps before lines.
4. **Frequent means instant.** Anything done from the keyboard or many times a day does not animate.
5. **One system, two runtimes.** The web pages and the native views use the same tokens and the same icons.
6. **Every state is designed.** Empty, loading, error, disabled, focus, long names, 0 items and 200 items.

## Designing with this system

- Use the semantic tokens in `tokens.json`, never a literal hex: `ds-bg-*`, `ds-element-*`, `ds-border-*`, `ds-fg-*`, `ds-accent-*`, `ds-status-*`, `ds-diff-*`. The primitives (`ds-neutral-1` … `ds-teal-12`) are for artwork only. The compiled variables carry the same names as in the app (`var(--ds-bg-canvas)`).
- Design light and dark together. Set `data-theme="light"` or `"dark"` on the root; dark is its own palette, not light inverted.
- Draw a macOS window, not a web page: system font, 13px body, dense rows, a 44px top bar (`ds-layout-bar-height`), a 28px status footer.
- The further sections write tokens in the spec's dotted form. Map each to its token by replacing dots and underscores with hyphens and adding `ds-`: `fg.muted` is `ds-fg-muted`, `status.your_move.bg` is `ds-status-your-move-bg`, `neutral.2` is `ds-neutral-2`, `radius.md` is `ds-radius-md`, and the type role `body-copy` is the style `ds-type-body-copy`.
- Read a further section before designing its subject. They are `guide/01-foundations.md`, `guide/02-identity-and-icons.md`, `guide/03-components.md` and `guide/04-voice-and-rules.md`:
  - **Foundations**: colour model, type, layout, depth, shape and motion in full. Read it for any new screen.
  - **Identity and icons**: the mark, the app icon, the icon drawing spec and the status glyphs. Read it before drawing a logo lockup, an icon or a status.
  - **Components**: the recipe for every control and surface (buttons, inputs, pills, tabs, cards, rows, the hex board, bars, the terminal sidebar, hover cards, toasts, sheets, chat, the voice stage, settings, empty and error states). Read the matching recipe before drawing any of them.
  - **Voice, do and don't**: the copy rules and the table of banned moves with what to do instead. Read it before writing any label, and check a finished design against it.

## Colour

- **Ground.** Put the page on `ds-bg-canvas`, bars and sidebars on `ds-bg-chrome`, cards on `ds-bg-surface`, menus and sheets on `ds-bg-raised`, wells on `ds-bg-sunken`. The greys are true greys, like the system's own windows. In light, a card lifts by being paler than the canvas, not by a shadow. In dark, surfaces get lighter as they rise.
- **Text.** Use `ds-fg-default` for primary text, `ds-fg-muted` for meta, and `ds-fg-faint` only for placeholders, disabled text and inactive icons (it is below 4.5:1 by design). Never use pure black or pure white text.
- **Controls.** Step a control's background through `ds-element-rest`, `ds-element-hover`, `ds-element-active`. Draw hairlines once, 1px, in `ds-border-subtle`; interactive borders use `ds-border-default` and `ds-border-hover`.
- **Accent.** Signal green (`ds-accent-solid`, `#00823A` light, `#05893E` dark) marks the one primary action per view, links (`ds-accent-fg`), the focus ring (`ds-ring`) and the selected nav item (`ds-accent-subtle`). Keep it under 3% of any screen. Never use an accent in the violet range, and never use a status hue as an accent.
- **Status.** One meaning per colour, always with its glyph, and with a text label when there is room:

| State | Tokens | Glyph | Fill |
|---|---|---|---|
| needs you | `ds-status-needs-*` (amber) | diamond with ! (`needs`) | solid |
| your move | `ds-status-your-move-*` (yellow) | arrow in a circle (`your-move`) | tinted |
| working | `ds-status-working-*` (blue) | open ring (`working`) | tinted |
| CI running, no agent on it | `ds-status-ci-*` (teal) | hourglass (`waiting`), still | tinted |
| crashed / failed | `ds-status-crashed-*` (red) | octagon with × (`crashed`) | solid |
| queued | `ds-status-queued-*` (neutral) | dotted circle (`queued`) | none |
| waiting on others | `ds-status-waiting-*` (neutral) | hourglass (`waiting`) | none |
| done / merged | `ds-status-done-*` (neutral) | check in a circle (`done`) | none |

  Solid fills (`-solid` with `-on-solid` text) are only for the states asking for you. The tinted states use `-bg`, `-border` and `-fg` together.
- **Diffs** use `ds-diff-add-*` and `ds-diff-remove-*`. A terminal canvas keeps its own terminal theme; these tokens style the chrome around it.

## Type

- Set everything in the system font (`--font-ui`, SF Pro on macOS) and code, branch names, paths and logs in `--font-mono`. Never load a web font.
- Use the eleven styles only: `ds-type-caption`, `ds-type-label-sm`, `ds-type-label`, `ds-type-body`, `ds-type-body-copy`, `ds-type-strong`, `ds-type-title-sm`, `ds-type-title`, `ds-type-title-lg`, `ds-type-display` and `ds-type-code`. Nothing under 11px. Use `ds-type-title-lg` and `ds-type-display` once per view at most.
- Build hierarchy from weight and colour before size: a row title is `ds-type-strong` in `ds-fg-default`, its meta line `ds-type-label` in `ds-fg-muted`.
- Write in sentence case everywhere. Never use uppercase with tracking.
- Give every count, timer, cost and ref tabular figures (`font-variant-numeric: tabular-nums`). Write times short and relative: `4m`, `2h`, `3d`.

## Space, shape, depth

- Space comes from the scale only: `ds-space-4` to `ds-space-64`, with `ds-space-2` inside a control. Padding inside a component is smaller than the gap between components. Separate panels with `ds-space-16` to `ds-space-24` of space, not lines.
- Controls are 24, 28 or 32 high (`ds-layout-control-height-sm`, `-md`, `-lg`). Rows are 28 or 32.
- Radii: `ds-radius-xs` for tags and keycaps, `ds-radius-sm` for controls and rows, `ds-radius-md` for cards and menus, `ds-radius-lg` for sheets and popovers, `ds-radius-full` only for pills, avatars and dots. Nest corners concentrically: inner = outer − padding.
- Elevation by role: `ds-elevation-0` for content, `ds-elevation-1` for a hovered card or a dragged item, `ds-elevation-2` for menus, hover cards, tooltips and toasts, `ds-elevation-3` for sheets, dialogs and the palette. Put `ds-elevation-scrim` under sheets and dialogs only. No glass, blur or gradient on content.
- **The hexagon** is the one signature shape. Use it only for a workspace cell on the board, its mini version in a list row, and the mark. Never decorate with it.

## Motion

- Keyboard-driven and frequent actions do not animate (`ds-duration-instant`).
- Hover changes colour only, over `ds-duration-fast`. A press scales to .97 over `ds-duration-press`.
- Menus and hover cards enter over `ds-duration-base` with `ds-easing-out`, from scale .96 plus opacity; sheets use `ds-duration-slow`; the sidebar uses `ds-duration-drawer` with `ds-easing-drawer`.
- Animate `transform` and `opacity` only. Never animate a shadow, never `transition: all`, never cross-fade a theme switch. Under Reduce Motion every movement becomes a 150ms fade.

## Mark and app icon

**Aperture:** six deep-green blades open on a hexagon of light, the board's own cell. The agents step aside and the way clears.

- The logos are uploads in the Logos group, not files: read one by its id, which the index `design-system.json` lists under `assetGroups.Logos.files`.
- The app icon is `app-icon.svg` (default), `app-icon-dark.svg`, `app-icon-light.svg` and `app-icon-mono.svg`. Place it as an image; never redraw or recolour it.
- The mark alone is `mark.svg` (lit), `mark-idle.svg` (the blades only) and `mark-light.svg` (the light only). It is a single-ink drawing: take its SVG from `assets/Logos/marks.json`, inline it and set its colour, as `assets/Logos/README.md` describes.
- The wordmark is "Greenlight" in the system font at weight 600, tracking −0.01em, sentence case. Clear space around the mark is the mark's height.
- The tagline belongs in About and README contexts, never inside the product UI.

## Icons

One set of 90 icons, in `assets/Icons/icons.json` (a map of name to SVG). Each is drawn on a 16 grid with a 1.5 stroke, round caps and joins, in `currentColor`; `-fill` names are the filled variants.

- Inline the SVG from `icons.json` so it takes the colour of the text beside it, or a status `-fg`. The uploads in the Icons group are previews in one grey; never place them as images. Never put an icon on a coloured tile.
- Use the outline by default. Use a `-fill` variant only for a selected or active state, and for status glyphs at 12px and under.
- Never use emoji as icons, and never mix in another icon set.

## Voice

- Plain and short, in second person and present tense: "Needs you", "Your move", "Agent working", "Agent done", "Waiting on review".
- Buttons are a verb plus an object. A label that opens another step ends in "…" (the single character).
- Keep labels quieter than values: "3 failing", not "CI: 3 failing".
- Ask once before anything that can't be undone: "Merge !123 into main? This can't be undone."
- Never write: seamless, powerful, robust, elevate, unlock, empower, effortless, delve. No exclamation marks, no "Oops", no "Please" in errors, no decorative dashes, no invented numbers.

## Names

| Name | What it is |
|---|---|
| **Greenlight** | The product. |
| **Center** (Greenlight Center) | The dashboard and the chat. |
| **Basement** | The terminal window with its sidebar: Hosts, Needs you, Working, Workspaces, Waiting on others, Done. |
| **Pipe** | The same window without its sidebar. |
| **the orb** | The raised disc at the bottom right that rides between floors. |
| **No Man's Land** | Repos that belong to no project. |
| **Local Lights** | The look a repo checks in. |

Floors are told apart by name and glyph, never by colour.
