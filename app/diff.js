/* The Diff workbench, shared by Center's workspace page (dashboard.html) and the Basement's Diff dialog (terminal.html).
   The source is app/diff.js; scripts/web_build.py inlines it into both pages' <script id="ds-diff"> blocks (their CSP allows no
   script file), so edit this file, then run `web_build.py generate`. It needs dsIcon (the ds-icons block, before it).
   dash.py tree diff's answer in, a view out: files (a jump list with each file's Viewed box and an "X / Y viewed" badge,
   kept per workspace and HEAD), the patch unified or side by side (the choice is kept), and notes anchored to a line or a
   shift-clicked range, gathered for the page to send to the workspace's agent. Patch text is only ever text. */
const GLDiff = (() => {
  "use strict";
  const STATUS = {M: "Modified", A: "Added", D: "Deleted", R: "Renamed", U: "Untracked"};
  const SKIP = /^(index |--- |\+\+\+ |new file|deleted file|similarity|rename |old mode|new mode|Binary files)/;
  const HUNK = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/;
  const PREF = {layout: "gl.diff.layout", collapse: "gl.diff.collapse", viewed: "gl.diff.viewed"}, KEEP = 40;  // viewed sets kept (workspace × HEAD)
  const get = k => { try { return localStorage.getItem(k) } catch { return null } };
  const set = (k, v) => { try { localStorage.setItem(k, v) } catch {} };
  const num = v => +v || 0;
  const hash = s => { let x = 0x811c9dc5; for (let i = 0; i < s.length; i++) x = Math.imul(x ^ s.charCodeAt(i), 0x01000193); return (x >>> 0).toString(36) };  // FNV-1a: a file's patch changed since it was viewed
  function el(tag, cls, text){ const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e }
  function ico(name, px){ return typeof dsIcon === "function" ? dsIcon(name, px) : el("span") }
  function btn(cls, text, on, icon){ const b = el("button", cls); b.type = "button"; if (icon) b.append(ico(icon, 14)); if (text) b.append(text); b.onclick = on; return b }

  const renamed = p => p.replace(/\{[^{}]* => ([^{}]*)\}/g, "$1").split(" => ").pop().replace(/\/+/g, "/").replace(/^\//, "");  // numstat's dir/{old => new}
  /* dash.py's patch → [{path, label, add, del, status, hunks: [{head, lines: [{k: " "|"+"|"-", t, o, n}]}], note}], in o.files' order;
     a file listed with no patch section (binary, past the cut) keeps its row with no hunks */
  function parse(o){
    const files = [], by = new Map(), list = Array.isArray(o.files) ? o.files : [];
    list.forEach(([raw, a, d], i) => {
      const path = renamed(raw), f = {path, label: raw, add: a, del: d, status: (o.status || [])[i] || "M", hunks: [], note: "", text: "", _parts: []};
      files.push(f); by.set(path, f); by.set(raw, f);
    });
    let f = null, hk = null, on = 0, nn = 0;
    for (const l of String(o.patch || "").split("\n")) {
      if (l.startsWith("diff --git ")) {
        const dm = l.match(/^diff --git (?:"a\/.*?"|a\/.*) (?:"b\/(.*)"|b\/(.*))$/);
        const path = dm ? (dm[1] ?? dm[2]) : l.replace(/^diff --git a\/.* b\//, "");
        f = by.get(path); if (!f) { f = {path, label: path, add: "", del: "", status: "M", hunks: [], note: "", text: "", _parts: []}; files.push(f); by.set(path, f) }
        hk = null; continue;
      }
      if (!f || !l || l[0] === "\\" || !hk && SKIP.test(l)) continue;  // inside a hunk "--- x" is a removed "-- x"
      const m = l.match(HUNK);
      if (m) { on = +m[1]; nn = +m[2]; hk = {head: l, lines: []}; f.hunks.push(hk); f._parts.push(l); continue }
      if (!hk || !" +-".includes(l[0])) { f.note = (f.note ? f.note + " " : "") + l; continue }  // "(file exceeds diff size limit)"
      hk.lines.push({k: l[0], t: l.slice(1), o: l[0] === "+" ? null : on++, n: l[0] === "-" ? null : nn++});
      f._parts.push(l);
    }
    for (const x of files) {
      x.text = x._parts.length ? x._parts.join("\n") + "\n" : "";
      x.hash = hash(x.text + x.note);
      delete x._parts;
    }
    return files;
  }
  /* a hunk side by side: context on both sides, each run of removals paired with the additions after it, row by row */
  function pairs(lines){
    const out = []; let i = 0;
    while (i < lines.length) {
      if (lines[i].k === " ") { out.push([lines[i], lines[i]]); i++; continue }
      const del = [], add = [];
      while (i < lines.length && lines[i].k === "-") del.push(lines[i++]);
      while (i < lines.length && lines[i].k === "+") add.push(lines[i++]);
      for (let j = 0; j < Math.max(del.length, add.length); j++) out.push([del[j] || null, add[j] || null]);
    }
    return out;
  }
  const ref = n => `${n.f}:${n.at}${n.end != null && n.end !== n.at ? "-" + n.end : ""}${n.side === "old" ? " (removed)" : ""}`;
  /* the notes with text, as one message for the agent: what the diff compares, then a `file:line: note` per note */
  function payload(notes, o){
    const k = notes.filter(n => String(n.text || "").trim());
    return `Notes on the diff (${o.mode === "head" ? "uncommitted changes" : "this branch vs " + o.base}):\n` + k.map(n => `- ${ref(n)}: ${n.text.trim()}`).join("\n");
  }
  function viewedLoad(key){ try { const all = JSON.parse(get(PREF.viewed) || "{}"); return all && typeof all === "object" && all[key] && typeof all[key].f === "object" ? all[key].f : {} } catch { return {} } }
  function viewedSave(key, map){
    let all = {}; try { all = JSON.parse(get(PREF.viewed) || "{}") || {} } catch {}
    if (Object.keys(map).length) all[key] = {t: Date.now(), f: map}; else delete all[key];
    const ks = Object.keys(all).sort((a, b) => (all[b].t || 0) - (all[a].t || 0)); ks.slice(KEEP).forEach(k => delete all[k]);  // the newest KEEP only
    set(PREF.viewed, JSON.stringify(all));
  }
  let uid = 0;

  /* the workbench: o is dash.py tree diff's answer; opts {ws, notes (kept by the caller across reopens), who() → the agent's
     name, onChange(n notes), onEditor(), editor (its name), page (Center: the view scrolls in the page's own panel)} */
  function mount(o, opts = {}){
    css();
    const notes = opts.notes || [], who = opts.who || (() => "the agent"), files = parse(o), vkey = `${opts.ws || ""}@${o.head || ""}:${o.mode || ""}`;
    let viewed = viewedLoad(vkey), layout = get(PREF.layout) === "split" ? "split" : "unified", collapse = get(PREF.collapse) !== "0", last = null;
    let position = opts.position, moving = null;
    const st = {top: 0, nav: position?.nav || 0, open: new Set(position?.open || [])};
    if (position?.file) st.open.add(position.file);
    const stale = n => n.comparison !== opts.comparison;
    const needsReview = () => notes.some(stale);
    const drafts = el("div", "drafts");

    const root = el("div", "gldiff" + (opts.page ? " page" : "")), bar = el("div", "dtb"), body = el("div", "dfb"), nav = el("nav"), view = el("section", "dfv");
    nav.setAttribute("aria-label", "Changed files"); view.setAttribute("aria-label", "Changes"); body.append(nav, view); root.append(bar, drafts, body);
    view.addEventListener("scroll", () => { st.top = view.scrollTop }); nav.addEventListener("scroll", () => { st.nav = nav.scrollTop });
    const isViewed = f => viewed[f.path] === f.hash;
    const nn = new Map(), heads = new Map(), fileRecs = new Map();
    const add = files.reduce((n, f) => n + num(f.add), 0), del = files.reduce((n, f) => n + num(f.del), 0);

    // the toolbar: Unified | Split, the viewed badge, and whether viewed files fold away
    const seg = el("div", "seg"); seg.setAttribute("role", "radiogroup"); seg.setAttribute("aria-label", "Layout");
    const lay = [["Unified", "unified"], ["Split", "split"]].map(([t, m]) => { const b = btn("", t, () => { if (layout === m) return; layout = m; set(PREF.layout, m); draw() }); b.setAttribute("role", "radio"); b.dataset.layout = m; seg.append(b); return b });
    const badge = el("span", "dvw"), fold = btn("lite dfold", "Collapse viewed", () => { collapse = !collapse; set(PREF.collapse, collapse ? "1" : "0"); st.open.clear(); syncFoldAll() });
    badge.setAttribute("role", "status"); bar.append(seg, el("span", "gap"), badge, fold);

    const sum = el("div", "dsum"); sum.append(`${files.length} file${files.length === 1 ? "" : "s"} · `, el("span", "pl", `+${add}`), " ", el("span", "mi", `−${del}`)); nav.append(sum);
    const rows = new Map();  // `${f}|${side}|${line}` → its row, where a note goes
    const count = () => {
      let k = 0, v = 0; const perFile = new Map();
      for (const n of notes) {
        if (stale(n)) continue;
        if (String(n.text || "").trim()) k++;
        perFile.set(n.f, (perFile.get(n.f) || 0) + 1);
      }
      for (const f of files) if (isViewed(f)) v++;
      nn.forEach((x, p) => { const m = perFile.get(p) || 0; x.textContent = m || ""; x.hidden = !m });
      badge.textContent = `${v} / ${files.length} viewed`; badge.classList.toggle("all", !!files.length && v === files.length);
      opts.onChange?.(k, needsReview());
      return k;
    };
    const noteBox = (r, n) => {
      const box = el("div", "dn"), col = el("div"), lb = el("span", "lb"), ta = el("textarea"), id = "dn-" + (n.id ||= ++uid);
      Object.assign(ta, {rows: 2, maxLength: 2000, value: n.text, id}); box.dataset.note = n.id;
      lb.textContent = `Note to ${who()} on ${ref(n)}`; ta.setAttribute("aria-label", `Note on ${ref(n)}`);
      ta.oninput = () => { n.text = ta.value; count() };
      ta.onkeydown = e => { if (e.key === "Escape" && !ta.value.trim()) { e.stopPropagation(); x.click() } };
      const x = btn("lite", "Remove", () => {
        const i = notes.indexOf(n); if (i >= 0) notes.splice(i, 1);
        if (moving === n) moving = null;
        box.remove(); root.querySelectorAll(".dl.sel").forEach(e => e.classList.remove("sel"));
        notes.forEach(m => { if (!stale(m) && m.end != null) mark(m) }); count();
      });
      col.append(lb, ta); box.append(col, x);
      if (r) (r.closest(".dl2") || r).after(box);
      else {
        lb.textContent = `Diff changed · ${ref(n)} needs a new line`;
        box.append(btn("btn sm", moving === n ? "Cancel" : "Re-anchor", () => {
          moving = moving === n ? null : n;
          showDrafts();
        }));
        if (moving === n) lb.textContent = `Click a line in the diff to move the note from ${ref(n)}`;
        lb.prepend(ico("alert", 14));
        drafts.append(box);
      }
      return ta;
    };
    function showDrafts(){
      drafts.replaceChildren();
      for (const n of notes) if (stale(n)) noteBox(null, n);
    }
    const rowOf = (f, side, n) => rows.get(`${f}|${side}|${n}`);
    // a click on a line opens (or focuses) its note; shift-click another line of the same file and side: one note on the range
    const pick = (e, f, side, at) => {
      const r = rowOf(f, side, at);
      if (!r) return;
      if (moving) {
        // A pending send owns the original note. Even identical text at a new anchor is a new draft.
        const n = {f, side, at, text: moving.text, comparison: opts.comparison};
        notes[notes.indexOf(moving)] = n;
        moving = last = null;
        showDrafts(); noteBox(r, n).focus(); count(); return;
      }
      if (e.shiftKey && last && last.f === f && last.side === side && last.at !== at) {
        const lo = Math.min(last.at, at), hi = Math.max(last.at, at), n = {f, at: lo, end: hi, side, text: "", comparison: opts.comparison};
        const was = notes.find(x => !stale(x) && x.f === f && x.side === side && x.at === last.at && x.end == null && !String(x.text || "").trim());  // the click that started the range: its empty note becomes the range's
        if (was) { notes.splice(notes.indexOf(was), 1); root.querySelector(`.dn[data-note="${was.id}"]`)?.remove() }
        notes.push(n); last = null; mark(n); noteBox(rowOf(f, side, hi) || r, n).focus(); count(); return;
      }
      last = {f, side, at};
      const open = notes.find(n => !stale(n) && n.f === f && n.side === side && (n.end ?? n.at) === at);
      if (open) { const ta = root.querySelector(`.dn[data-note="${open.id}"] textarea`); if (ta) return ta.focus() }
      const n = {f, at, side, text: "", comparison: opts.comparison}; notes.push(n); noteBox(r, n).focus(); count();
    };
    view.addEventListener("click", e => {
      const r = e.target.closest?.(".dl[data-at]"); if (!r) return;
      const sec = r.closest(".dff"); if (!sec) return;
      pick(e, sec.dataset.path, r.dataset.s, +r.dataset.at);
    });
    view.addEventListener("mouseover", e => {
      const r = e.target.closest?.(".dl[data-at]");
      if (r && !r.title) r.title = `Leave ${who()} a note on this line · Shift-click another for a range`;
    });
    const mark = n => {
      const hi = n.end ?? n.at;
      if (hi - n.at <= 2000) { for (let i = n.at; i <= hi; i++) rowOf(n.f, n.side, i)?.classList.add("sel"); return }
      const pre = `${n.f}|${n.side}|`;
      rows.forEach((r, k) => { if (k.startsWith(pre)) { const i = +k.slice(pre.length); if (i >= n.at && i <= hi) r.classList.add("sel") } });
    };
    const line = (f, x, side) => {  // one row: its gutter number and the line, + or − kept (colour is never the only signal)
      const r = el("div", "dl" + (x ? x.k === "+" ? " ad" : x.k === "-" ? " rm" : "" : " nil"));
      if (!x) return r;
      const s = x.k === "-" ? "old" : "new", at = s === "old" ? x.o : x.n, numAt = (side || s) === "old" ? x.o : x.n;  // context lines anchor to "new" on both sides of Split so notes survive layout switches
      const gi = document.createElement("i"); gi.textContent = String(numAt ?? "");
      r.append(gi, (x.k === " " ? " " : x.k === "-" ? "−" : "+") + x.t);
      r.dataset.s = s; r.dataset.at = String(at);
      if (side !== "old" || x.k === "-") rows.set(`${f.path}|${s}|${at}`, r);
      return r;
    };
    const attachFileNotes = f => {
      for (const n of notes) if (!stale(n) && n.f === f.path) {
        const r = rowOf(n.f, n.side || "new", n.end ?? n.at);
        if (r) { if (n.end != null) mark(n); noteBox(r, n) }
      }
    };
    const clearFileRows = f => {
      const pre = `${f.path}|`;
      for (const k of [...rows.keys()]) if (k.startsWith(pre)) rows.delete(k);
    };
    const fillFileBody = rec => {
      if (rec.bodyBuilt) return 0;
      rec.bodyBuilt = true;
      const {f, sec} = rec, frag = document.createDocumentFragment();
      let rendered = 0;
      for (const hk of f.hunks) {
        frag.append(el("div", "dl hk", hk.head));
        if (layout === "split") {
          for (const [a, b] of pairs(hk.lines)) { const r = el("div", "dl2"); r.append(line(f, a, "old"), line(f, b, "new")); frag.append(r); rendered++ }
        } else {
          for (const x of hk.lines) { frag.append(line(f, x)); rendered++ }
        }
      }
      if (f.note) frag.append(el("div", "dcut", f.note));
      else if (!f.hunks.length) frag.append(el("div", "dcut", f.add === "-" ? "Binary file: not shown." : o.cut ? "Past the cut: open it in your editor." : "No line changes."));
      sec.append(frag);
      attachFileNotes(f);
      return rendered;
    };
    const clearFileBody = rec => {
      if (!rec.bodyBuilt) return;
      rec.bodyBuilt = false;
      clearFileRows(rec.f);
      while (rec.sec.lastChild && rec.sec.lastChild !== rec.hd) rec.sec.lastChild.remove();
    };
    const syncFileChrome = rec => {
      const {f, sec, chev, cb, lbl, navBtn} = rec, v = isViewed(f), shut = v && collapse && !st.open.has(f.path);
      sec.classList.toggle("vw", v);
      chev.replaceChildren(ico(shut ? "chevron-right" : "chevron-down", 14));
      chev.setAttribute("aria-label", shut ? `Show ${f.path}` : `${f.path}`);
      chev.setAttribute("aria-expanded", String(!shut));
      chev.disabled = !v;
      cb.checked = v;
      lbl.title = v ? "Viewed at this commit" : "Mark viewed: it folds away";
      navBtn.classList.toggle("vw", v);
      navBtn.title = `${STATUS[f.status] || f.status}${v ? " · viewed" : ""}`;
      const ck = v ? ico("check", 12) : el("span", "ck");
      rec.navCk.replaceWith(ck); rec.navCk = ck;
      if (shut) clearFileBody(rec); else fillFileBody(rec);
    };
    const toggleViewed = (f, on) => {
      if (on) viewed[f.path] = f.hash; else delete viewed[f.path];
      st.open.delete(f.path); viewedSave(vkey, viewed);
      const rec = fileRecs.get(f.path);
      if (rec) syncFileChrome(rec);
      count();
      if (on && collapse) heads.get(f.path)?.scrollIntoView?.({block: "nearest"});
    };
    const syncFoldAll = () => {
      fold.setAttribute("aria-pressed", String(collapse));
      for (const rec of fileRecs.values()) if (isViewed(rec.f)) syncFileChrome(rec);
    };
    let drawGen = 0, chunkRaf = 0;
    const cancelChunk = () => { drawGen++; if (chunkRaf) { cancelAnimationFrame(chunkRaf); chunkRaf = 0 } };
    function draw(){
      cancelChunk();
      const gen = drawGen;
      rows.clear(); nn.clear(); heads.clear(); fileRecs.clear();
      view.replaceChildren(); nav.querySelectorAll("button").forEach(b => b.remove());
      lay.forEach(b => b.setAttribute("aria-checked", String(b.dataset.layout === layout)));
      fold.setAttribute("aria-pressed", String(collapse)); root.classList.toggle("split", layout === "split");
      const vFrag = document.createDocumentFragment(), nFrag = document.createDocumentFragment(), pending = [], orderedRecs = [];
      const notedFiles = new Set(notes.map(n => n.f));
      let syncLines = 0;
      const SYNC_BUDGET = 260;
      for (const f of files) {
        const v = isViewed(f), shut = v && collapse && !st.open.has(f.path), sec = el("div", "dff" + (v ? " vw" : "")), hd = el("div", "dfh");
        sec.dataset.path = f.path;
        const chev = btn("dch", "", () => {
          const isV = isViewed(f), isShut = isV && collapse && !st.open.has(f.path);
          if (isShut) st.open.add(f.path); else if (isV) st.open.delete(f.path); else return;
          syncFileChrome(rec);
          opts.onScroll?.();
        }, shut ? "chevron-right" : "chevron-down");
        chev.setAttribute("aria-label", shut ? `Show ${f.path}` : `${f.path}`); chev.setAttribute("aria-expanded", String(!shut)); chev.disabled = !v;
        const k = f.status, stv = el("span", `st ${/^[A-Z]$/.test(k) ? k : "M"}`, k); stv.title = STATUS[k] || k;
        const cb = el("input"); cb.type = "checkbox"; cb.checked = v; cb.onchange = () => toggleViewed(f, cb.checked);
        const lbl = el("label", "dvc"); lbl.append(cb, "Viewed"); lbl.title = v ? "Viewed at this commit" : "Mark viewed: it folds away";
        hd.append(chev, stv, el("span", "fp", f.label || f.path), el("span", "pl", num(f.add) ? "+" + f.add : ""), el("span", "mi", num(f.del) ? "−" + f.del : ""), lbl);
        sec.append(hd); heads.set(f.path, hd);
        const b = el("button", v ? "vw" : ""); b.type = "button"; b.title = `${STATUS[k] || k}${v ? " · viewed" : ""}`;
        b.append(el("span", `st ${/^[A-Z]$/.test(k) ? k : "M"}`, k), el("span", "", f.label || f.path), el("span", "pl", num(f.add) ? "+" + f.add : ""), el("span", "mi", num(f.del) ? "−" + f.del : ""));
        const c = el("span", "nn"); c.hidden = true; nn.set(f.path, c);
        const ck = v ? ico("check", 12) : el("span", "ck");
        b.append(c, ck);
        const fi = orderedRecs.length, rec = {f, sec, hd, chev, cb, lbl, navBtn: b, navCk: ck, bodyBuilt: false};
        orderedRecs.push(rec);
        fileRecs.set(f.path, rec);
        b.onclick = () => {
          for (let j = 0; j <= fi; j++) {
            const r = orderedRecs[j], rv = isViewed(r.f), rShut = rv && collapse && !st.open.has(r.f.path);
            if (!rShut && !r.bodyBuilt) fillFileBody(r);
          }
          hd.scrollIntoView({block: "start"}); hd.querySelector("button")?.focus({preventScroll: true});
        };
        if (!shut) {
          if (syncLines < SYNC_BUDGET || notedFiles.has(f.path)) syncLines += fillFileBody(rec);
          else pending.push(rec);
        }
        vFrag.append(sec); nFrag.append(b);
      }
      if (o.cut) {
        const c = el("div", "dcut big"); c.append(el("span", "", "The rest is cut (over 300 KB): open it in your editor."));
        if (opts.onEditor) c.append(btn("btn sm", `Open in ${opts.editor || "editor"}`, opts.onEditor, "external"));
        vFrag.append(c);
      }
      if (!files.length) vFrag.append(el("div", "dcut", o.mode === "head" ? "Nothing uncommitted." : `No changes from ${o.base || "its base"}.`));
      view.append(vFrag); nav.append(nFrag);
      count();
      if (pending.length) {
        let idx = 0;
        const pump = () => {
          chunkRaf = 0;
          if (gen !== drawGen) return;
          let budget = 350;
          const viewTop = view.scrollTop > 0 ? view.getBoundingClientRect().top : 0;
          while (idx < pending.length && budget > 0) {
            const rec = pending[idx++];
            const v = isViewed(rec.f), shut = v && collapse && !st.open.has(rec.f.path);
            if (!shut && !rec.bodyBuilt) {
              const keepScroll = view.scrollTop > 0 && rec.sec.getBoundingClientRect().top < viewTop;
              const h0 = keepScroll ? view.scrollHeight : 0;
              budget -= Math.max(1, fillFileBody(rec));
              if (keepScroll) view.scrollTop += view.scrollHeight - h0;
            }
          }
          if (idx < pending.length) chunkRaf = requestAnimationFrame(pump);
        };
        chunkRaf = requestAnimationFrame(pump);
      }
    }
    for (const n of notes) n.side ||= "new";
    showDrafts();
    draw();
    let scrollT = 0;
    const onViewScroll = () => {
      st.top = view.scrollTop; st.nav = nav.scrollTop;
      if (!opts.onScroll) return;
      clearTimeout(scrollT);
      scrollT = setTimeout(() => { scrollT = 0; opts.onScroll() }, 200);
    };
    view.addEventListener("scroll", onViewScroll, {passive: true});
    nav.addEventListener("scroll", onViewScroll, {passive: true});
    function remember(){
      if (!view.isConnected) return;
      st.top = view.scrollTop; st.nav = nav.scrollTop;
      const top = view.getBoundingClientRect().top;
      for (const {f, sec, hd} of fileRecs.values()) {
        if (sec.getBoundingClientRect().bottom <= top + 1) continue;
        const edge = top + hd.offsetHeight;
        const row = Array.from(sec.querySelectorAll(".dl[data-at]")).find(r => r.getBoundingClientRect().bottom > edge);
        return {file: f.path, open: [...st.open], nav: st.nav, line: row?.dataset.at, side: row?.dataset.s,
          offset: (row || sec).getBoundingClientRect().top - top};
      }
    }
    function reattach(){
      if (!view.isConnected) return;
      if (position) {
        const {file, line, side, offset} = position;
        position = null;  // restore once, before any click or scroll can supersede it
        const rec = fileRecs.get(file);
        if (rec) {
          for (const r of fileRecs.values()) {
            if (r.chev.getAttribute("aria-expanded") === "true") fillFileBody(r);
            if (r === rec) break;
          }
          const row = rowOf(file, side || "new", line);
          st.top = view.scrollTop + (row || rec.sec).getBoundingClientRect().top - view.getBoundingClientRect().top
            - (offset ?? (row ? rec.hd.offsetHeight : 0));
        }
      }
      view.scrollTop = st.top; nav.scrollTop = st.nav;
    }
    return {
      el: root, notes, count, files,
      payload: () => payload(notes, o),
      clear(){
        notes.length = 0;
        root.querySelectorAll(".dn").forEach(e => e.remove());
        root.querySelectorAll(".dl.sel").forEach(e => e.classList.remove("sel"));
        count();
      },
      remember, reattach, needsReview,
      refreshNotes(){
        if (!notes.includes(moving)) moving = null;
        root.querySelectorAll(".dn").forEach(e => e.remove());
        root.querySelectorAll(".dl.sel").forEach(e => e.classList.remove("sel"));
        showDrafts(); files.forEach(attachFileNotes); count();
      },
      set layout(m){ const next = m === "split" ? "split" : "unified"; if (layout === next) return; layout = next; set(PREF.layout, layout); draw() },
    };
  }
  /* tokens only (brand/DESIGN.md §10.16: code on bg.sunken, diff.add / diff.remove, hunk heads label fg.muted) */
  const CSS = `
.gldiff{display:flex;flex-direction:column;min-height:0;min-width:0;color:var(--ds-fg-default)}
.gldiff .drafts{max-height:35%;overflow:auto}
.gldiff .drafts .dn{margin-inline:var(--ds-space-12);overflow-wrap:anywhere}
.gldiff .drafts .dn>div,.gldiff .drafts textarea{min-width:0}
.gldiff .drafts .dn .lb{display:flex;align-items:center;gap:var(--ds-space-4);color:var(--ds-fg-default)}
.gldiff .drafts .lb svg{flex:none;color:var(--ds-yellow-11)}
.gldiff .drafts .dn button.lite{color:var(--ds-fg-muted)}
.gldiff .dtb{display:flex;align-items:center;gap:var(--ds-space-8);padding:var(--ds-space-8) var(--ds-space-12);box-shadow:inset 0 -1px 0 var(--ds-border-subtle)}
.gldiff .dtb .gap{flex:1}
.gldiff .seg{display:inline-flex;padding:var(--ds-space-2);gap:var(--ds-space-2);border-radius:var(--ds-radius-sm);background:var(--ds-element-rest)}
.gldiff .seg button{border:0;background:none;color:var(--ds-fg-muted);font:var(--ds-type-label);padding:var(--ds-space-2) var(--ds-space-8);border-radius:var(--ds-radius-xs);cursor:pointer}
.gldiff .seg button[aria-checked=true]{background:var(--ds-bg-raised);color:var(--ds-fg-default);box-shadow:var(--ds-elevation-1)}
.gldiff button:focus-visible,.gldiff input:focus-visible{outline:2px solid var(--ds-accent-ring);outline-offset:1px;box-shadow:none}
.gldiff .seg button[aria-checked=true]:focus-visible{box-shadow:var(--ds-elevation-1)}
@media (prefers-contrast: more){.gldiff button:focus-visible,.gldiff input:focus-visible{outline-width:3px}}
.gldiff .dvw{font:var(--ds-type-label);color:var(--ds-fg-muted);font-variant-numeric:tabular-nums;padding:var(--ds-space-2) var(--ds-space-8);border-radius:var(--ds-radius-full);background:var(--ds-element-rest)}
.gldiff .dvw.all{color:var(--ds-diff-add-fg);background:var(--ds-diff-add-bg)}
.gldiff .lite{border:0;background:none;color:var(--ds-fg-muted);font:var(--ds-type-label);cursor:pointer;padding:var(--ds-space-4) var(--ds-space-8);border-radius:var(--ds-radius-xs)}
.gldiff .lite:hover{background:var(--ds-element-hover);color:var(--ds-fg-default)} .gldiff .dfold[aria-pressed=true]{color:var(--ds-fg-default)}
.gldiff .dfb{flex:1;display:flex;min-height:0}
.gldiff .dfb nav{flex:0 0 240px;display:flex;flex-direction:column;gap:var(--ds-space-2);padding:var(--ds-space-8) var(--ds-space-4);overflow-y:auto;box-shadow:inset -1px 0 0 var(--ds-border-subtle)}
.gldiff .dfb nav button{display:flex;align-items:center;gap:var(--ds-space-8);border:0;background:none;text-align:left;padding:var(--ds-space-4) var(--ds-space-8);border-radius:var(--ds-radius-xs);color:var(--ds-fg-default);font:var(--ds-type-label);cursor:pointer;min-width:0}
.gldiff .dfb nav button:hover{background:var(--ds-element-hover)} .gldiff .dfb nav button.vw span:nth-child(2){color:var(--ds-fg-muted)}
.gldiff .dfb nav button span:nth-child(2){flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gldiff .dfb nav .ck{flex:0 0 12px} .gldiff .dfb nav .dsi{flex:0 0 auto;color:var(--ds-diff-add-fg)}
.gldiff .dsum{padding:var(--ds-space-4) var(--ds-space-8);color:var(--ds-fg-muted);font:var(--ds-type-label-sm);font-variant-numeric:tabular-nums}
.gldiff .pl{color:var(--ds-diff-add-fg);font-variant-numeric:tabular-nums} .gldiff .mi{color:var(--ds-diff-remove-fg);font-variant-numeric:tabular-nums}
.gldiff .st{flex:0 0 auto;width:12px;font-weight:600;color:var(--ds-fg-muted)} .gldiff .st.A,.gldiff .st.U{color:var(--ds-diff-add-fg)} .gldiff .st.D{color:var(--ds-diff-remove-fg)}
.gldiff .nn{flex:0 0 auto;min-width:16px;height:16px;box-sizing:border-box;padding:0 var(--ds-space-4);border-radius:var(--ds-radius-full);background:var(--ds-element-active);color:var(--ds-fg-default);font:var(--ds-type-label-sm);line-height:16px;text-align:center;font-variant-numeric:tabular-nums}
.gldiff .dfv{flex:1;min-width:0;overflow:auto;background:var(--ds-bg-sunken);font:var(--ds-type-code)}
.gldiff .dfh{position:sticky;top:0;z-index:1;display:flex;align-items:center;gap:var(--ds-space-8);padding:var(--ds-space-4) var(--ds-space-12) var(--ds-space-4) var(--ds-space-4);background:var(--ds-bg-surface);color:var(--ds-fg-muted);font:var(--ds-type-label);box-shadow:inset 0 -1px 0 var(--ds-border-subtle)}
.gldiff .dfh .fp{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--ds-fg-default)} .gldiff .dff.vw .dfh .fp{color:var(--ds-fg-muted)}
.gldiff .dch{display:inline-flex;border:0;background:none;color:var(--ds-fg-muted);padding:var(--ds-space-2);border-radius:var(--ds-radius-xs);cursor:pointer} .gldiff .dch:disabled{cursor:default;opacity:.4}
.gldiff .dvc{display:inline-flex;align-items:center;gap:var(--ds-space-4);cursor:pointer;color:var(--ds-fg-muted);font:var(--ds-type-label-sm)} .gldiff .dvc input{margin:0}
.gldiff .dl{white-space:pre;padding-right:var(--ds-space-12);min-height:18px} .gldiff .dl i{display:inline-block;width:44px;padding-right:var(--ds-space-8);text-align:right;color:var(--ds-fg-faint);font-style:normal;-webkit-user-select:none;user-select:none}
.gldiff .dl[data-at],.gldiff .dl[title]{cursor:pointer} .gldiff .dl[data-at]:hover,.gldiff .dl[title]:hover,.gldiff .dl.sel{box-shadow:inset 2px 0 0 var(--ds-accent-ring)} .gldiff .dl.sel{background:var(--ds-element-hover)}
.gldiff .dl.ad{background:var(--ds-diff-add-bg);color:var(--ds-diff-add-fg)} .gldiff .dl.rm{background:var(--ds-diff-remove-bg);color:var(--ds-diff-remove-fg)}
.gldiff .dl.hk{color:var(--ds-fg-muted);font:var(--ds-type-label);padding:var(--ds-space-4) var(--ds-space-12)}
.gldiff .dl2{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr)} .gldiff .dl2 .dl{overflow:hidden;text-overflow:ellipsis} .gldiff .dl2 .dl+.dl{box-shadow:inset 1px 0 0 var(--ds-border-subtle)}
.gldiff .dl.nil{background:var(--ds-element-rest)}
.gldiff .dcut{padding:var(--ds-space-8) var(--ds-space-12);color:var(--ds-fg-muted);font:var(--ds-type-label)} .gldiff .dcut.big{display:flex;align-items:center;gap:var(--ds-space-12)}
.gldiff .dn{display:flex;gap:var(--ds-space-8);align-items:flex-start;margin:var(--ds-space-4) var(--ds-space-12) var(--ds-space-4) 52px;padding:var(--ds-space-8);border-radius:var(--ds-radius-md);background:var(--ds-bg-raised);box-shadow:var(--ds-elevation-1);font:var(--ds-type-body-copy)}
.gldiff .dn>div{flex:1;display:grid;gap:var(--ds-space-4)} .gldiff .dn .lb{color:var(--ds-fg-muted);font:var(--ds-type-label)}
.gldiff .dn textarea{flex:1;resize:vertical;font:var(--ds-type-body-copy);color:var(--ds-fg-default);background:var(--ds-bg-surface);border:1px solid var(--ds-border-default);border-radius:var(--ds-radius-sm);padding:var(--ds-space-4) var(--ds-space-8)}
.gldiff textarea:focus-visible,.gldiff .dn textarea:focus-visible{outline:none;border-color:var(--ds-accent-ring);box-shadow:var(--ds-ring)}
.gldiff .dn button.lite{color:var(--ds-diff-remove-fg)}
.gldiff.page{border-radius:var(--ds-radius-md);overflow:hidden;background:var(--ds-bg-surface);box-shadow:inset 0 0 0 1px var(--ds-border-subtle);height:min(720px,calc(100vh - 220px));min-height:360px}
@media (max-width:720px){.gldiff .dfb nav{display:none}}`;
  function css(){ if (!document.getElementById("gl-diff-css")) { const s = el("style"); s.id = "gl-diff-css"; s.textContent = CSS; document.head.append(s) } }
  return {parse, pairs, payload, ref, mount, hash};
})();
