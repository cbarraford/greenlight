// Shared Open Projects picker (Center + Basement, DESIGN.md §10.19 monograms; zero innerHTML).
// Expects `h()` from dom.js, `fmtCount()` from format.js, and `dsIcon()` from ds-icons.
function projectMonogram(name){
  return h("i", {class: "sq", "aria-hidden": "true"}, (String(name || "").trim()[0] || "·").toUpperCase());
}
function buildProjectPicker({list, only, here = true, onEdit}){
  const items = Array.isArray(list) ? list : [];
  const hasNamed = items.some(p => p.id);
  const find = h("input", {type: "text", placeholder: "Filter projects", "aria-label": "Filter projects"});
  const grid = h("div", {class: "tiles"});
  const tile = (val, name, sub, checked, monogram) => h("label", {class: "tile"},
    h("input", {type: "checkbox", value: val, checked: !!checked}),
    monogram ? projectMonogram(name) : null,
    h("span", null, h("b", null, name), h("small", null, sub)));
  const some = Array.isArray(only) && only.length ? only : null;
  grid.append(tile("*", "All projects", "Everything, and new projects as you add them", !some, false));
  for (const p of items) {
    const n = Array.isArray(p.repos) ? p.repos.length : Number(p.repos) || 0;
    const busy = Number(p.busy) || 0;
    const sub = p.id || n ? fmtCount(n, "repo") + (busy ? ` · ${fmtCount(busy, "agent")} working` : "") : "Repos in no project";
    grid.append(tile(p.id, p.name, sub, !!(some && some.includes(p.id)), true));
  }
  const boxes = [...grid.querySelectorAll("input")], all = boxes[0], tot = h("span", {class: "tot"});
  const repoCount = p => Array.isArray(p.repos) ? p.repos.length : Number(p.repos) || 0;
  const count = () => {
    const on = all.checked ? items : items.filter((_, i) => boxes[i + 1].checked);
    tot.textContent = `${fmtCount(on.length, "project")} · ${fmtCount(on.reduce((n, p) => n + repoCount(p), 0), "repo")}`;
  };
  boxes.forEach(b => {
    b.onchange = () => {
      if (b.checked) (b === all ? boxes.slice(1) : [all]).forEach(x => { x.checked = false });
      if (!boxes.some(x => x.checked)) all.checked = true;
      count();
    };
  });
  count();
  find.oninput = () => {
    const q = find.value.trim().toLowerCase();
    grid.querySelectorAll("label").forEach(l => { l.hidden = !l.textContent.toLowerCase().includes(q) });
  };
  const lf = h("label", {class: "find"}, typeof dsIcon === "function" ? dsIcon("search", 14) : null, find);
  const err = h("p", {class: "err"});
  const emptyHint = hasNamed ? null : h("p", null, "No projects yet: ", h("b", null, "Edit projects…"), " makes them, in Settings.");
  const body = h("div", {class: "nwb"}, lf, grid, emptyHint, err);
  let inPlace = !!here;
  const seg = h("div", {class: "seg", role: "group", "aria-label": "Where"});
  let modeSync = () => {};
  [["New window", "⌘⇧N"], ["This window", ""]].forEach(([label, key], i) => {
    const b = h("button", {type: "button"}, label, key ? h("kbd", null, key) : null);
    b.onclick = () => { inPlace = !!i; modeSync() };
    seg.append(b);
  });
  const ed = h("button", {class: "lite", type: "button", title: "Settings › Projects: names, folders and repos"}, "Edit projects…");
  if (onEdit) ed.onclick = () => onEdit();
  const syncMode = submitBtn => {
    modeSync = () => {
      seg.querySelectorAll("button").forEach((b, i) => b.setAttribute("aria-pressed", String(!i === !inPlace)));
      if (submitBtn) submitBtn.replaceChildren(inPlace ? "Show" : "Open window", h("kbd", null, "↩"));
    };
    modeSync();
  };
  const selected = () => {
    const on = boxes.filter(b => b.checked).map(b => b.value);
    return on.includes("*") || !on.length ? null : on;
  };
  return {body, seg, ed, tot, find, syncMode, selected, isInPlace: () => inPlace};
}
