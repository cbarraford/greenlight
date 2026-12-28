// Shared time, duration, count, and text formatters (Center + Basement).
function fmtAgoHours(hours){
  if (hours == null) return "";
  const m = hours * 60;
  return m < 1 ? "now" : m < 59.5 ? `${Math.round(m)}m` : hours < 48 ? `${Math.round(hours)}h` : `${Math.round(hours / 24)}d`;
}
function fmtDurSecs(secs){  // 45s, 4m, 1h 12m
  const n = Number(secs), s = Math.max(0, Math.round(isFinite(n) ? n : 0));
  if (s < 60) return `${s}s`;
  const m = Math.round(s / 60);
  return m < 60 ? `${m}m` : m % 60 ? `${Math.floor(m / 60)}h ${m % 60}m` : `${m / 60}h`;
}
function fmtElapsedMs(ms, now = Date.now()){
  const s = (now - ms) / 1000;
  return s < 60 ? "now" : s < 3600 ? `${s / 60 | 0}m` : s < 86400 ? `${s / 3600 | 0}h` : `${s / 86400 | 0}d`;
}
function fmtAgoMs(ms, now = Date.now()){
  const d = fmtElapsedMs(ms, now);
  return d === "now" ? "just now" : d + " ago";
}
function fmtCount(n, singular, plural = singular + "s"){
  return `${n} ${n === 1 ? singular : plural}`;
}
function fmtShort(t, n){
  t = String(t || "").replace(/\s+/g, " ").trim();
  return t.length > n ? t.slice(0, n - 1) + "…" : t;
}
