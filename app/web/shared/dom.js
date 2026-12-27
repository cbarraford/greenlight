// Shared safe DOM builder (Center + Basement): creates elements without innerHTML.
function h(tag, attrs, ...kids){
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "style") { if (v) e.setAttribute("style", v) }
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const k of kids.flat()) if (k != null && k !== false) e.append(k instanceof Node ? k : String(k));
  return e;
}
// One press is one answer. Enter held on a button must not press what comes next in its place, nor may a double-click's
// second click on a [data-once] button: that one confirms, or answers a question that then makes way for another.
addEventListener("keydown", e => { if (e.repeat && e.key === "Enter" && e.target.closest?.("button")) e.preventDefault() }, true);
addEventListener("click", e => { if (e.detail > 1 && e.target.closest?.("[data-once]")) { e.preventDefault(); e.stopImmediatePropagation() } }, true);
