// Shared PointerEvent + setPointerCapture drag helper (Basement).
// Centralizes move/up/cancel/blur/Escape/scroll cleanup so callers never leak global mouse listeners.
function startDrag(ev, opts){
  const {target, capture = false, cursor, dragClass, scrollEl, onMove, onEnd, onEsc, onScroll} = opts || {};
  const capEl = target || (ev?.currentTarget instanceof Element ? ev.currentTarget : null);
  const pid = typeof ev?.pointerId === "number" ? ev.pointerId : null;
  let done = false;
  if (capEl && pid != null) { try { capEl.setPointerCapture(pid) } catch {} }
  if (dragClass && capEl) capEl.classList.add(dragClass);
  if (cursor) document.body.style.cursor = cursor;
  const move = m => { if (!done && onMove) onMove(m, cancel) };
  const scrolled = () => { if (!done && onScroll) onScroll() };
  const esc = k => {
    if (done || k.key !== "Escape") return;
    if (onEsc && onEsc(k) === false) return;
    k.preventDefault(); k.stopPropagation();
    finish(null, false);
  };
  const finish = (endEv, dropped) => {
    if (done) return;
    done = true;
    removeEventListener("pointermove", move, capture);
    removeEventListener("pointerup", up, capture);
    removeEventListener("pointercancel", abort, capture);
    removeEventListener("blur", abort);
    if (onEsc) removeEventListener("keydown", esc, true);
    if (scrollEl && onScroll) scrollEl.removeEventListener("scroll", scrolled);
    if (capEl && pid != null) { try { if (capEl.hasPointerCapture?.(pid)) capEl.releasePointerCapture(pid) } catch {} }
    if (dragClass && capEl) capEl.classList.remove(dragClass);
    if (cursor) document.body.style.cursor = "";
    if (onEnd) onEnd(endEv, {dropped});
  };
  const up = u => finish(u, true);
  const abort = u => finish(u, false);
  const cancel = () => finish(null, false);
  addEventListener("pointermove", move, capture);
  addEventListener("pointerup", up, capture);
  addEventListener("pointercancel", abort, capture);
  addEventListener("blur", abort);
  if (onEsc) addEventListener("keydown", esc, true);
  if (scrollEl && onScroll) scrollEl.addEventListener("scroll", scrolled);
  return cancel;
}
