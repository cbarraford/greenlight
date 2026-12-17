// usage meters (issue 193): each configured agent's plan usage (usage.py, through the snapshot or dash.py trees). The footer shows one
// meter per agent, in config `agents` order: its mark, a bar, % used and the tightest window's reset; clicking a meter opens that provider's windows.
const UM = {list: [], pop: null, at: "", hint: "", clear: () => 0, reset: null, confirm: null, busy: new Set(), feedback: new Map()};  // clear: what the page keeps free at its right
const UM_STALE = 600;  // seconds: older windows say how old they are
function umEl(tag, cls, ...kids){ const e = document.createElement(tag); if (cls) e.className = cls; for (const k of kids) if (k != null && k !== false) e.append(k); return e }
const umRowKey = (provider, sub) => `${provider}#${sub || "default"}`;
const umCanReset = p => typeof UM.reset === "function" && !!p && p.state === "ok" && !!p.reset && p.reset.supported === true;
function umUuid(){
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") return crypto.randomUUID();
  return "gl-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 12);
}
function umExpiry(ts){
  if (!(ts > 0)) return "";
  const d = new Date(ts * 1000);
  if (!Number.isFinite(d.getTime())) return "";
  try { return d.toLocaleDateString([], {month: "short", day: "numeric"}) } catch { return "" }
}
const umMark = id => ({claude: "claude", codex: "openai", agy: "agy", gemini: "agy"}[id] || "terminal");
const umTone = pct => { const r = Math.round(pct); return r >= 100 ? "full" : r >= 80 ? "near" : "" };  // amber near the limit, red at it
function umWins(p){
  if (Array.isArray(p.subscriptions)) return p.subscriptions.flatMap(umWins);
  const wins = Array.isArray(p.pools) ? p.pools : p.windows;
  return Array.isArray(wins) ? wins.filter(w => w && typeof w === "object") : [];
}
const umScope = x => [x.family, x.retained ? "Last known limit" : ""].filter(Boolean).join(" · ");
const umMissing = x => x.resets > 0 && x.resets <= Date.now() / 1000 ? "reset" : "unavailable";
// a window that has reset since it was read: its old % no longer holds and there is no new reading yet (null: shown as "—")
function umPct(w){
  if (!w || typeof w !== "object" || (w.resets > 0 && w.resets <= Date.now() / 1000)) return null;
  return Number.isFinite(w.pct) ? Math.max(0, Math.min(100, w.pct)) : null;
}
const umPctText = pct => pct == null ? "—" : `${Math.round(pct)}%`;
// the headline (meter %, colour, reset): the pools that count the card's own quota, as usage.counts_gemini() splits them. agy's
// Claude- or GPT-only pools show in the popover but don't fill the Antigravity meter (routing still sends it Gemini work); a
// retained Gemini limit does. Recurses into subscriptions so per-subscription pools filtering stays intact.
const umGemini = w => w.family ? /\bGemini\b/.test(w.family) : !/^(claude|gpt)/i.test(String(w.label || ""));
const umCard = p => Array.isArray(p.subscriptions) ? p.subscriptions.flatMap(umCard) : Array.isArray(p.pools) ? umWins(p).filter(umGemini) : umWins(p);
function umTight(p){  // the fullest window; of two that read the same %, the one that resets later (it holds you longer)
  const ws = umCard(p); let best = null, bestPct = -1;
  for (const w of ws) {
    const pct = umPct(w), r = Math.round(pct ?? -1), b = Math.round(bestPct);
    if (pct != null && (best == null || r > b || (r === b && (w.resets || 0) > (best.resets || 0)))) { best = w; bestPct = pct }
  }
  return best || ws[0] || null;  // every window reset since: the first, shown as "—"
}
const umStale = p => p.at > 0 && Date.now() / 1000 - p.at > UM_STALE;
function umIn(t){  // the time until an epoch, short: 45m, 3h 10m, 2d 4h
  if (!(t > 0)) return "";
  const s = t - Date.now() / 1000; if (s <= 0) return ""; if (s < 60) return "<1m";
  const m = Math.round(s / 60), h = Math.floor(m / 60), d = Math.floor(h / 24);
  return d ? `${d}d ${h % 24}h` : h ? `${h}h ${m % 60}m` : `${m}m`;
}
function umAgo(at){ if (!(at > 0)) return ""; const s = Math.max(0, Date.now() / 1000 - at); return s < 90 ? "just now" : s < 5400 ? `${Math.round(s / 60)}m ago` : s < 172800 ? `${Math.round(s / 3600)}h ago` : `${Math.round(s / 86400)}d ago` }
function umBar(pct){ const b = umEl("span", "ubar"), i = umEl("i"), t = umTone(pct); i.style.width = Math.max(0, Math.min(100, pct)) + "%"; b.append(i); if (t) b.dataset.tone = t; return b }
function umSays(p){  // a meter's words: its tooltip and accessible label
  if (Array.isArray(p.subscriptions)) return [p.name, ...p.subscriptions.map(s => `${s.label}: ${umSays(s)}`)].join("\n");
  const w = umTight(p), name = (p.name || p.label || p.id || "") + (p.plan ? ` (${p.plan})` : "");
  if (p.state === "out") return `${name}: signed out`;
  if (p.state === "na" || (p.state !== "failed" && !w)) return `${name}: usage n/a` + (p.note ? `\n${p.note}` : "");
  if (p.state === "failed" && !w) return `${name}: refresh failed` + (p.note ? `\n${p.note}` : "");
  const lines = [name, ...umWins(p).map(x => { const pct = umPct(x), left = umIn(x.resets), label = [umScope(x), x.label].filter(Boolean).join(" ");
    return pct == null ? `${label}: ${umMissing(x) === "reset" ? "reset since, no new reading" : "unavailable"}` : `${label}: ${umPctText(pct)} used` + (left ? `, resets in ${left}` : "") })];
  const ago = umAgo(p.at);
  if (p.state === "failed") lines.push(`Refresh failed: ${p.note || "no answer"}.` + (ago ? ` These are from ${ago}.` : ""));
  else if (umStale(p)) lines.push(`As of ${ago}` + (p.note ? ` (${p.note})` : ""));
  else if (p.note) lines.push(p.note);
  return lines.join("\n");
}
function umMeter(p){
  const w = umTight(p), b = umEl("button", "um"), says = umSays(p);
  Object.assign(b, {type: "button", title: says}); b.dataset.id = p.id; b.dataset.state = p.state;
  b.setAttribute("aria-label", says.replace(/\n/g, ". ")); b.setAttribute("aria-haspopup", "dialog"); b.setAttribute("aria-expanded", String(!!UM.pop && UM.at === p.id));
  b.append(dsIcon(umMark(p.id), 12, {cls: "umk"}));
  if (p.state === "out") b.append(umEl("span", "uw", "Signed out"));
  else if (p.state === "failed" && !w) b.append(umEl("span", "uw", "Refresh failed"));
  else if (!w || p.state === "na") b.append(umEl("span", "uw", "n/a"));
  else {
    const pct = umPct(w), left = umIn(w.resets);
    b.append(umBar(pct ?? 0), umEl("span", "upct", umPctText(pct))); if (left) b.append(umEl("span", "uleft", left));
    if (p.state === "failed") b.append(dsIcon("alert", 12, {cls: "uerr"})); else if (umStale(p)) b.classList.add("stale");
  }
  b.addEventListener("click", () => umToggle(b));
  return b;
}
function umMeters(list){  // the footer's meters, or null when no agent reports
  UM.list = Array.isArray(list) ? list.filter(p => p && p.id && ["ok", "failed", "na", "out"].includes(p.state)) : [];
  if (!UM.list.length) { umClose(); return null }
  if (UM.pop) umFill(UM.pop);  // the countdowns move on; closes if this provider disappeared
  const s = umEl("span", "ums"); s.setAttribute("role", "group"); s.setAttribute("aria-label", "Plan usage");
  s.append(...UM.list.map(umMeter)); return s;
}
function umNote(p, w){
  const ago = umAgo(p.at);
  if (p.state === "out") return umEl("div", "unote", dsIcon("info", 12), "Signed out; sign in with the CLI for this subscription");
  if (p.state === "na") return umEl("div", "unote", dsIcon("info", 12), `n/a: ${p.note || "this agent reports no plan usage"}`);
  if (p.state === "failed") return umEl("div", "unote bad", dsIcon("alert", 12), `Refresh failed: ${p.note || "no answer"}` + (w && ago ? `. From ${ago}.` : ""));
  if (!w) return umEl("div", "unote", dsIcon("info", 12), "No limit windows reported");
  if (umStale(p)) return umEl("div", "unote", dsIcon("waiting", 12), `As of ${ago}` + (p.note ? `: ${p.note}` : ""));
  if (p.note) return umEl("div", "unote", dsIcon("info", 12), p.note);
  return null;
}
function umRowsOf(p){
  return Array.isArray(p.subscriptions) ? p.subscriptions.map(s => [s, p]) : [[p, null]];
}
function umRowMeta(p, parent){
  const provider = p.provider || p.id;
  const providerName = (parent && parent.name) || p.name || provider;
  const subscription = p.provider ? p.id : "default";
  const subLabel = p.provider ? (p.label || p.id) : (p.label || "Default");
  const host = p._host || (parent && parent._host) || "";
  return {provider, providerName, subscription, subLabel, host, key: umRowKey(provider, subscription)};
}
function umConfirmBox(p, m){
  const busy = UM.busy.has(m.key), reset = p.reset || {};
  const box = umEl("div", "uconfirm");
  box.setAttribute("role", "region");
  box.setAttribute("aria-label", `Confirm usage reset for ${m.providerName} ${m.subLabel}`);
  box.append(
    umEl("div", "uconfirm-h", `Reset ${m.providerName} usage?`),
    umEl("div", "uconfirm-target", `Subscription: ${m.subLabel}` + (p.plan ? ` (${p.plan})` : ""))
  );
  const details = umEl("div", "uconfirm-d");
  if (reset.title) details.append(umEl("div", "", reset.title));
  details.append(umEl("div", "", reset.cost || "Uses a provider usage reset (cannot be undone)."));
  if (reset.description) details.append(umEl("div", "", reset.description));
  const exp = umExpiry(reset.expires_at);
  if (exp) details.append(umEl("div", "", `Credit expires ${exp}.`));
  details.append(umEl("div", "", reset.effect || "Resets eligible usage windows for this subscription. Other subscriptions are not affected."));
  box.append(details);
  const cancel = umEl("button", "ubtn ucancel-btn", "Cancel");
  Object.assign(cancel, {type: "button", disabled: busy});
  cancel.addEventListener("click", () => {
    if (UM.busy.has(m.key)) return;
    UM.confirm = null;
    if (UM.pop) { umFill(UM.pop); umPlace(); UM.pop.querySelector(`.ureset-btn[data-key="${CSS.escape(m.key)}"]`)?.focus() }
  });
  const go = umEl("button", "ubtn danger uconfirm-btn",
    busy ? dsIcon("working", 12) : null,
    busy ? "Resetting…" : "Confirm reset");
  Object.assign(go, {type: "button", disabled: busy});
  go.addEventListener("click", () => {
    if (UM.busy.has(m.key) || !UM.confirm || typeof UM.reset !== "function") return;
    const req = {provider: m.provider, subscription: m.subscription, host: m.host,
      creditId: UM.confirm.creditId || "", idempotencyKey: UM.confirm.idempotencyKey};
    UM.busy.add(m.key); UM.feedback.delete(m.key);
    if (UM.pop) { umFill(UM.pop); umPlace() }
    UM.reset(req);
  });
  box.append(umEl("div", "uconfirm-acts", cancel, go));
  return box;
}
function umRow(p, parent){
  const w = umTight(p), r = umEl("div", "urow"), m = umRowMeta(p, parent);
  r.dataset.id = p.id; r.dataset.state = p.state; r.dataset.sub = m.subscription;
  if (p.state !== "failed" && umStale(p)) r.classList.add("stale");
  const wLeft = w && p.state !== "na" ? umIn(w.resets) : "";
  r.append(umEl("div", "urh", dsIcon(umMark(p.provider || p.id), 16, {cls: "umk"}), umEl("b", "", p.label || p.name), p.plan ? umEl("span", "uplan", p.plan) : null, umEl("span", "sp"),
    wLeft ? umEl("span", "urr", `Resets in ${wLeft}`) : null));
  let scope = "";
  if (p.state !== "na") for (const x of umWins(p)) {
    const pct = umPct(x), left = umIn(x.resets);
    const next = umScope(x);
    if (next !== scope) r.append(umEl("div", "unote", next || "Other pools"));
    scope = next;
    r.append(umEl("div", "uwin", umEl("span", "ul", x.label), umBar(pct ?? 0), umEl("span", "upct", umPctText(pct)), umEl("span", "ur", pct == null ? umMissing(x) : left ? `in ${left}` : "")));
  }
  if (umWins(p).some(x => x.family) || ["agy", "claude", "pi", "gemini"].includes(p.provider || p.id) && umWins(p).some(x => /^(opus|sonnet|fable|haiku|claude|gpt|gemini|flash|pro|lite)$/i.test(x.label)))
    r.append(umEl("div", "unote", "When a family pool is full, routing skips its models until reset."));
  const n = umNote(p, w); if (n) r.append(n);
  const isConfirm = UM.confirm && UM.confirm.key === m.key;
  if (isConfirm) {
    r.append(umConfirmBox(p, m));
  } else if (umCanReset(p)) {
    const busy = UM.busy.has(m.key);
    const avail = Number.isFinite(p.reset.available) && p.reset.available > 0 ? p.reset.available : 0;
    const availText = avail ? `${avail} reset ${avail === 1 ? "credit" : "credits"} available` : "Reset available";
    const btn = umEl("button", "ubtn ureset-btn",
      busy ? dsIcon("working", 12) : dsIcon("undo", 12),
      busy ? "Resetting…" : "Reset…");
    Object.assign(btn, {type: "button", disabled: busy});
    btn.dataset.key = m.key;
    btn.setAttribute("aria-label", `Reset usage for ${m.providerName} (${m.subLabel})`);
    btn.addEventListener("click", () => {
      UM.feedback.delete(m.key);
      UM.confirm = {...m, creditId: p.reset.credit_id || "", idempotencyKey: umUuid()};
      if (UM.pop) { umFill(UM.pop); umPlace(); UM.pop.querySelector(".ucancel-btn")?.focus() }
    });
    r.append(umEl("div", "uact", umEl("span", "uavail", availText), btn));
  }
  const fb = UM.feedback.get(m.key);
  if (fb && !isConfirm) {
    fb.seen = true;
    const ic = fb.tone === "ok" ? "done-fill" : fb.tone === "warn" ? "needs-fill" : "crashed-fill";
    const res = umEl("div", `unote uresult ${fb.tone}`, dsIcon(ic, 12), fb.text);
    res.setAttribute("role", "status");
    r.append(res);
  }
  return r;
}
function umPruneFeedback(onlyProvider){
  for (const [k, fb] of UM.feedback) {
    if (fb && fb.seen && (!onlyProvider || k.startsWith(`${onlyProvider}#`))) UM.feedback.delete(k);
  }
}
function umFill(pop){
  const p = UM.list.find(x => x.id === UM.at);
  if (!p) return umClose();
  const rows = umRowsOf(p);
  if (UM.confirm && !UM.busy.has(UM.confirm.key)) {
    const hit = rows.find(([row, par]) => umRowMeta(row, par).key === UM.confirm.key);
    if (!hit || !umCanReset(hit[0])) {
      if (hit) UM.feedback.set(UM.confirm.key, {tone: "warn", text: "Reset is no longer available for this subscription.", seen: false});
      UM.confirm = null;
    } else {
      const nextCredit = hit[0].reset.credit_id || "";
      if (nextCredit !== UM.confirm.creditId) {
        UM.confirm.creditId = nextCredit;
        UM.confirm.idempotencyKey = umUuid();
      }
    }
  }
  const ae = document.activeElement, focusCls = pop.contains(ae) ? (ae.classList.contains("ucancel-btn") ? ".ucancel-btn" : ae.classList.contains("uconfirm-btn") ? ".uconfirm-btn" : ae.classList.contains("ureset-btn") && ae.dataset.key ? `.ureset-btn[data-key="${CSS.escape(ae.dataset.key)}"]` : null) : null;
  pop.setAttribute("aria-label", `${p.name} plan usage`);
  pop.replaceChildren(umEl("div", "urows", ...rows.map(([row, par]) => umRow(row, par))),
    umEl("div", "ufoot", "Refreshes every minute" + (UM.hint ? `; ${UM.hint}` : ".")));
  if (focusCls) pop.querySelector(focusCls)?.focus({preventScroll: true});
}
function umResetResult(r){
  if (!r || typeof r !== "object") return;
  const provider = String(r.provider || ""), sub = String(r.subscription || "default");
  const key = umRowKey(provider, sub);
  UM.busy.delete(key);
  if (UM.confirm && UM.confirm.key === key) UM.confirm = null;
  const status = String(r.status || "");
  const isUncertain = status === "uncertain" || r.uncertain === true;
  const tone = status === "reset" ? "ok" : (status === "reset_refresh_failed" || isUncertain) ? "warn" : "bad";
  const text = String(r.message || (isUncertain
    ? (r.error ? `Reset outcome is uncertain: ${r.error}. Check your usage before trying again.` : "Reset outcome is uncertain. Check your usage before trying again.")
    : (r.error || (tone === "ok" ? "Usage reset confirmed and refreshed." : "Reset failed."))));
  UM.feedback.set(key, {tone, text, seen: false});
  if (UM.pop) { umFill(UM.pop); umPlace() }
}
const umFind = id => [...document.querySelectorAll(".um")].find(x => x.dataset.id === id);
const umFocusId = f => f.contains(document.activeElement) && document.activeElement.classList.contains("um") ? document.activeElement.dataset.id : null;
const umRestoreFocus = (f, id) => { if (id) [...f.querySelectorAll(".um")].find(x => x.dataset.id === id)?.focus({preventScroll: true}) };
function umSync(){ document.querySelectorAll(".um").forEach(b => b.setAttribute("aria-expanded", String(!!UM.pop && UM.at === b.dataset.id))) }
function umClose(){ if (!UM.pop) return; const prev = UM.at; UM.pop.remove(); UM.pop = null; UM.at = ""; UM.confirm = null; umPruneFeedback(prev); umSync() }
function umPlace(){
  if (!UM.pop) return;
  const anchor = umFind(UM.at) || document.querySelector(".um");
  if (!anchor) return umClose();
  const r = anchor.getBoundingClientRect();
  if (!r.width && !r.height) return umClose();
  const left = Math.max(8, Math.min(r.left, innerWidth - UM.pop.offsetWidth - 8 - UM.clear()));
  UM.pop.style.left = left + "px"; UM.pop.style.transformOrigin = `${Math.round(r.left + r.width / 2 - left)}px 100%`;  // grows from its meter
  UM.pop.style.bottom = Math.max(8, innerHeight - r.top + 8) + "px";
}
function umToggle(anchor){
  const id = anchor.dataset.id;
  if (UM.pop && UM.at === id) return umClose();
  if (UM.pop) umPruneFeedback(UM.at);
  UM.at = id; UM.confirm = null;
  if (!UM.pop) {
    const pop = UM.pop = umEl("div", "umpop"); pop.id = "umpop"; pop.tabIndex = -1; pop.setAttribute("role", "dialog");
    document.body.append(pop);
  }
  umFill(UM.pop); if (!UM.pop) return;
  umPlace(); umSync(); UM.pop.focus({preventScroll: true});
}
addEventListener("pointerdown", e => { if (UM.pop && !e.target?.closest?.("#umpop, .um")) umClose() }, true);
// Esc cancels an open reset confirmation first, then closes the popover; terminals and find bars elsewhere keep their own Esc
addEventListener("keydown", e => {
  const ae = document.activeElement;
  if (e.key !== "Escape" || !UM.pop || !(UM.pop.contains(ae) || ae?.classList.contains("um") || ae === document.body)) return;
  e.stopPropagation(); e.preventDefault();
  if (UM.confirm && !UM.busy.has(UM.confirm.key)) {
    const k = UM.confirm.key; UM.confirm = null;
    umFill(UM.pop); umPlace();
    UM.pop.querySelector(`.ureset-btn[data-key="${CSS.escape(k)}"]`)?.focus();
    return;
  }
  const at = UM.at; umClose();
  (umFind(at) || document.querySelector(".um"))?.focus();
}, true);
