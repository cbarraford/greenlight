# Greenlight design guide

Keep design instructions and standards here. Store mockups, screenshots and review notes separately.

Start with the [brand overview](../brand/README.md). The [design specification](../brand/DESIGN.md) defines the tokens, components and acceptance criteria for both the Mac app and the web views. Update shared rules there so the two implementations stay in sync.

## Designing a screen

- Use the system type roles and semantic colors. Use `DS` in Swift and `--ds-*` in CSS. The [token generator](../scripts/tokens.py) reads the specification.
- Use the [shared icons](../brand/icons/ui/) with `Image(ds:)` or `dsIcon`. Give each status a recognizable glyph and a label.
- Follow the component recipes in §10 and the copy and layout rules in §§11–12. Keep the main action clear and secondary controls quiet.
- Review the states in §13 in light, dark and increased contrast. Check keyboard access, reduced motion, narrow windows and long labels. Get a fresh review of screenshots before choosing a design.

## Settings

Follow [§10.20, Settings](../brand/DESIGN.md#1020-settings). Keep the scope of a change visible, especially when the host is remote. Align controls, group related choices and show dependent options with their parent. Apply preferences immediately and keep explicit save actions for editors that require them.

Compare proposals on the same panes with the same sample data. Include a short form such as General, a visual choice such as Appearance and a list with detail such as Repositories. Verify the normal 1000 × 720 window and the 820 × 460 minimum.
