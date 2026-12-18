// Shared triangle hover-intent geometry (Center + Basement).
// True when `pt` sits inside the triangle from `from` (nudged back by `pad` for hand wobble) to the near vertical edge of `rect`.
function aimingAtRect(from, pt, rect, pad = 8){
  if (!from || !pt || !rect) return false;
  const [fx, fy] = from, right = rect.left >= fx, ex = right ? rect.left : rect.right;
  const a = [fx + (right ? -pad : pad), fy], b = [ex, rect.top - pad], c = [ex, rect.bottom + pad];
  const side = (u, v, w) => (u[0] - w[0]) * (v[1] - w[1]) - (v[0] - w[0]) * (u[1] - w[1]);
  const d1 = side(pt, a, b), d2 = side(pt, b, c), d3 = side(pt, c, a);
  return !((d1 < 0 || d2 < 0 || d3 < 0) && (d1 > 0 || d2 > 0 || d3 > 0));
}
