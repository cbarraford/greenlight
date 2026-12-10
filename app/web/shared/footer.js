// Shared footer fit (Center + Basement, DESIGN.md §10.11): past its width a status bar sheds detail in steps (tight, tighter, tightest,
// or the caller's own list), never wrapping. Each page's CSS says what each step hides: on both bottom bars, tight drops the meters' reset
// times, tighter their bars, tightest the scan age; Center's state counts go to short words, then keep only the counts that need you.
// The Basement sidebar's counts: short words, then words only on those that need you, then only those, then (bare) their words too.
// The Basement's bottom bar: its last step (bare) hides the meters if a scan failed, so the reason keeps what room is left.
// It refits only when the bar's contents (its _footSig), width or font size changed since its last fit, or when forced (a font or
// theme change the size doesn't show): the scrollWidth reads force layout.
function footFit(f, steps = ["tight", "tighter", "tightest"], force = false){
  const w = f.clientWidth, fs = getComputedStyle(f).fontSize, sig = f._footSig || "";
  if (!force && f._fitW === w && f._fitFS === fs && f._fitSig === sig) return;
  f._fitW = w; f._fitFS = fs; f._fitSig = sig;
  f.classList.remove(...steps);
  for (const c of steps) if (f.scrollWidth > f.clientWidth) f.classList.add(c);
}
