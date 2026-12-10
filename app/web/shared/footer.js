// Shared footer fit (Center + Basement, DESIGN.md §10.11): past its width a status bar sheds detail in three steps, never wrapping
// or showing bare numbers. tight: short words (and the meters' reset times); tighter: only the counts that need you (and bare
// meters); tightest: the scan age. Each page's CSS says what each step hides.
// It refits only when the bar's contents (its _footSig), width or font size changed since its last fit, or when forced (a font or
// theme change the size doesn't show): the scrollWidth reads force layout.
function footFit(f, force = false){
  const w = f.clientWidth, fs = getComputedStyle(f).fontSize, sig = f._footSig || "";
  if (!force && f._fitW === w && f._fitFS === fs && f._fitSig === sig) return;
  f._fitW = w; f._fitFS = fs; f._fitSig = sig;
  f.classList.remove("tight", "tighter", "tightest");
  for (const c of ["tight", "tighter", "tightest"]) if (f.scrollWidth > f.clientWidth) f.classList.add(c);
}
