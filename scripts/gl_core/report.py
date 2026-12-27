"""HTML report rendering and workspace history formatting for Greenlight.

Stdlib-only: optional conflict-overlap formatter is injected by callers so
this module stays free of top-level `scripts/*.py` imports.
"""
from __future__ import annotations

import html
import re
import time
from pathlib import Path
from typing import Any

from .evaluator import OWNERS

OWNER_LABELS: dict[str, str] = {
    "me": "Needs you",
    "greenlight": "Greenlight will do",
    "agent": "Idle — needs an agent",
    "working": "Agent working",
    "ci": "Waiting on CI",
    "reviewers": "Waiting on reviewers",
    "author": "Waiting on author",
    "dependency": "Waiting on another MR/PR",
    "local": "Local workspaces",
    "parked": "Parked (revisit later)",
    "done": "Done — cleanup",
}


def _verify_tag(r: dict[str, Any]) -> str:
    e = html.escape
    v = (r.get("mr") or {}).get("verify")
    if not v:
        return ""
    st = "stale" if v.get("stale") and v.get("verdict") == "pass" else str(v.get("verdict") or "")
    avg = (v.get("grade") or {}).get("average") if isinstance(v.get("grade"), dict) else None
    if isinstance(avg, int | float) and abs(avg) < 1e6:  # a hand-edited one can be too big to print
        st = f"{st} ({avg:.2f}/5)"
    ev = str(v.get("evidence") or "")
    href = ev if re.match(r"https?://", ev) else "file://" + ev if ev.startswith("/") else ""
    ev_html = f' · <a href="{e(href)}">evidence</a>' if href else f" · evidence {e(ev)}" if ev else ""
    return f"<div class=sub>verify: {e(st)}{ev_html}</div>"


def _overlap_tag(r: dict[str, Any], *, overlap_short_fn: Any = None) -> str:
    if overlap_short_fn is None:
        return ""
    text = overlap_short_fn(r.get("overlaps"))
    return f'<div class="sub warn">overlap: {html.escape(text)}</div>' if text else ""


def _mr_cell(r: dict[str, Any]) -> str:
    e = html.escape
    mr = r.get("mr")
    if not mr:
        return "—"
    ref_s = e(mr.get("ref") or "!" + str(mr["iid"]))
    url = str(mr.get("web_url") or "")
    link = f'<a href="{e(url)}">{ref_s}</a>' if re.match(r"https?://", url) else ref_s
    return f'{link}<div class=sub>{e(mr["role"])}</div>'


def _row_html(r: dict[str, Any], *, overlap_short_fn: Any = None) -> str:
    e = html.escape
    idle = "—" if r["agent"]["idle_h"] is None else f"{r['agent']['idle_h']}h idle"
    goal = f'<div class=sub>goal: {e(r["goal"][:140])}</div>' if r["goal"] else '<div class="sub warn">no goal</div>'
    return (
        "<tr>"
        f"<td>{e(r['name'])}<div class=sub>{e(r['project'].rsplit('/', 1)[-1] + ' · ' + r['branch'])}</div></td>"
        f"<td>{_mr_cell(r)}</td>"
        f"<td><code>{e(r['next']['step'])}</code></td>"
        f"<td>{e(r['next']['action'])}{goal}{_verify_tag(r)}{_overlap_tag(r, overlap_short_fn=overlap_short_fn)}</td>"
        f"<td>{e(r['agent']['state'])}<div class=sub>{idle}</div></td>"
        "</tr>"
    )


def _changes_section(rows: list[dict[str, Any]], gone: list[str]) -> str:
    e = html.escape
    changed = [r for r in rows if r.get("changed")]
    if not changed and not gone:
        return ""
    items = "".join(f"<li><b>{e(r['name'])}</b> {e(r['changed'])}</li>" for r in changed)
    items += "".join(f"<li><b>{e(n)}</b> removed</li>" for n in gone)
    return f"<section><h2>Since last run</h2><ul class=changes>{items}</ul></section>"


def render_report(res: dict[str, Any], *, overlap_short_fn: Any = None) -> str:
    """Render the standalone Greenlight HTML status report."""
    rows = [r for r in res["rows"] if not r["next"].get("hidden")]
    counts = {o: sum(r["next"]["owner"] == o for r in rows) for o in OWNERS}
    bar = "".join(f'<span class="seg o-{o}" style="flex:{n}" title="{OWNER_LABELS[o]}: {n}"></span>' for o, n in counts.items() if n)
    legend = "".join(f'<li><i class="o-{o}"></i>{OWNER_LABELS[o]} <b>{n}</b></li>' for o, n in counts.items() if n)
    sections = []
    if changes := _changes_section(rows, res.get("gone") or []):
        sections.append(changes)
    for o in OWNERS:
        group = [r for r in rows if r["next"]["owner"] == o]
        if not group:
            continue
        trs = "".join(_row_html(r, overlap_short_fn=overlap_short_fn) for r in group)
        sections.append(
            f'<section><h2><i class="o-{o}"></i>{OWNER_LABELS[o]} <span class=n>{len(group)}</span></h2>'
            f"<table><tr><th>Workspace</th><th>MR</th><th>Step</th><th>Next</th><th>Agent</th></tr>{trs}</table></section>"
        )
    when_s = time.strftime("%Y-%m-%d %H:%M", time.localtime(res.get("ts")))
    return f"""<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>Greenlight Report</title><style>
:root{{--bg:#fafaf9;--fg:#1c1917;--mut:#78716c;--line:#e7e5e4;--card:#fff;
--me:#dc2626;--greenlight:#7c3aed;--agent:#ea580c;--working:#16a34a;--ci:#0891b2;--reviewers:#2563eb;--author:#64748b;--dependency:#94a3b8;--local:var(--mut);--parked:#d6d3d1;--done:#a8a29e}}
@media (prefers-color-scheme:dark){{:root{{--bg:#0c0a09;--fg:#f5f5f4;--mut:#a8a29e;--line:#292524;--card:#1c1917}}}}
body{{margin:0;padding:24px 16px;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,sans-serif}}
main{{max-width:1100px;margin:auto}}h1{{margin:0 0 4px}}.meta{{color:var(--mut);margin-bottom:16px}}
.bar{{display:flex;height:18px;border-radius:6px;overflow:hidden;gap:2px}}.seg{{min-width:6px}}
ul.legend{{list-style:none;padding:0;display:flex;flex-wrap:wrap;gap:6px 16px;margin:10px 0 24px}}
i{{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px}}
{"".join(f".o-{o}{{background:var(--{o})}}" for o in OWNERS)}
section{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 16px;margin-bottom:16px;overflow-x:auto}}
h2{{font-size:16px;margin:4px 0 10px}}.n{{color:var(--mut);font-weight:400}}
table{{border-collapse:collapse;width:100%}}th,td{{text-align:left;padding:6px 8px;border-top:1px solid var(--line);vertical-align:top}}
th{{color:var(--mut);font-weight:500;border-top:0}}.sub{{color:var(--mut);font-size:12px}}.warn{{color:var(--me)}}
a{{color:var(--reviewers)}}code{{font-size:12px}}ul.changes{{margin:0;padding-left:18px}}
</style></head><body><main><h1>Greenlight</h1>
<div class=meta>{when_s} · {len(rows)} workspace{'' if len(rows) == 1 else 's'} tracked · {res.get('skipped') or 0} skipped (main checkouts / detached / not on GitLab or GitHub)</div>
<div class=bar>{bar}</div><ul class=legend>{legend}</ul>{''.join(sections)}</main></body></html>"""


def format_text_summary(res: dict[str, Any]) -> str:
    """Compact plain-text summary of a scan result (one line per visible workspace)."""
    rows = [r for r in res.get("rows") or () if not (r.get("next") or {}).get("hidden")]
    lines = [f"{r['name']} [{r['next']['owner']}/{r['next']['step']}]: {r['next']['action']}" for r in rows]
    return "\n".join(lines)


def history_file(state: Path, name: str) -> Path:
    """Return the markdown history path for workspace `name`."""
    return state / "history" / (name.replace("/", "__") + ".md")


def append_note(state: Path, name: str, text: str) -> Path:
    """Append a dated bullet line to a workspace's history markdown file."""
    f = history_file(state, name)
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a") as fh:
        fh.write(f"- {time.strftime('%Y-%m-%d %H:%M')} {text}\n")
    return f
