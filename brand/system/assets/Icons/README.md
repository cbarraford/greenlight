The interface icons: 90 drawings in one file, `icons.json`, a map of icon name to its SVG source.

- Every icon is on a 16 grid with a 1.5 stroke, round caps and joins, in `currentColor`. Inline the SVG so it takes the text colour beside it (`ds-fg-default`, `ds-fg-muted`) or a status `-fg` token. Size it with `width` and `height`; 16px beside 12 to 13px text.
- The uploads in this group are previews of the same drawings in one grey, the light theme's `ds-neutral-10`. Use them to find an icon, then inline its source from `icons.json`; never place a preview as an image.
- Names ending in `-fill` are the filled variants: use them for a selected or active state, and for status glyphs at 12px and under.
- The status glyphs are `needs`, `your-move`, `working`, `crashed`, `queued`, `waiting` and `done`. `hex` is the workspace cell.
- Never place an icon on a coloured tile, and never use another icon set or emoji beside these.
