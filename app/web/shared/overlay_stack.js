// Shared LIFO overlay manager (Center + Basement): handles top-most Escape, outside pointerdown dismissal, and focus restore.
const OverlayStack = (() => {
  const stack = [];
  let wired = false;
  function wire(){
    if (wired) return;
    wired = true;
    addEventListener("pointerdown", e => {
      for (const entry of [...stack].reverse()) {
        if (!stack.includes(entry)) continue;
        if (!entry.outside) continue;
        if (entry.contains && entry.contains(e.target)) continue;
        entry.close("outside", e);
      }
    }, true);
    addEventListener("keydown", e => {
      if (e.key !== "Escape" || e.defaultPrevented) return;
      for (const entry of [...stack].reverse()) {
        if (!stack.includes(entry)) continue;
        if (entry.canEsc && !entry.canEsc(e)) continue;
        e.preventDefault();
        e.stopPropagation();
        entry.close("escape", e);
        return;
      }
    }, true);
  }
  function remove(id){
    const idx = stack.findIndex(x => x.id === id);
    return idx < 0 ? null : stack.splice(idx, 1)[0];
  }
  function push(entry){
    wire();
    remove(entry.id);
    if (entry.restoreFocus === undefined) entry.restoreFocus = true;
    if (entry.opener === undefined && document.activeElement instanceof HTMLElement) entry.opener = document.activeElement;
    stack.push(entry);
    return () => pop(entry.id);
  }
  function pop(id, restore = false){
    const entry = remove(id);
    const opener = entry && restore && entry.restoreFocus
      ? (entry.opener?.isConnected ? entry.opener : (entry.opener?.id && document.getElementById(entry.opener.id)))
      : null;
    if (opener) opener.focus({preventScroll: true});
    return entry;
  }
  return {push, pop, remove, has: id => stack.some(x => x.id === id), top: () => stack[stack.length - 1] || null, get size(){ return stack.length }};
})();
