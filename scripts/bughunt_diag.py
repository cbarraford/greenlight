#!/usr/bin/env python3
"""bughunt_diag: Track D production diagnostic-trail & macOS .ips crash seeder for Greenlight.

Reads local (and optional remote via `--diag-host`) structured diagnostic trails
(`$GREENLIGHT_HOME/diag/events.jsonl*`, `~/Library/Logs/Greenlight/app.jsonl*`)
and macOS crash reports (`~/Library/Logs/DiagnosticReports/Greenlight*.ips`),
clusters high-signal production failures while filtering transient blips, and
returns privacy-safe findings + Track B LLM explorer context lines.

CLI usage:
    python3 scripts/bughunt_diag.py [--since-hours 72] [--diag-host HOST] [--json]
"""
import argparse
import contextlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402

ROTATION_KEEP = 3
HANG_MIN_SECS = 3.0
PREV_CRASH_MIN_COUNT = 2
TRANSIENT_MIN_COUNT = 3
TRANSIENT_MIN_RATE = 0.25
TRANSIENT_RATE_MIN_TOTAL = 4
MAX_PROMPT_LINES = 12
MAX_SAMPLE_RUNS = 5
MAX_IPS_FILES = 20
REMOTE_TAIL_LINES = 2000

TRANSIENT_CLASSES = frozenset({"auth", "sso", "network", "ssh_mux", "rate_limit", "timeout", "transient", "disk_full", "busy", "missing"})  # busy: forge slots taken; missing: no CLI
_SSH_HOST_RE = re.compile(r"^(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_HOME_PATH_RE = re.compile(r"(?:/Users/|/home/|C:\\Users\\)[^\s'\",;:)}\]]+")
_ABS_PATH_RE = re.compile(r"/(?:var|tmp|private|opt|Library|Volumes|etc|root)/[^\s'\",;:)}\]]+")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}\Z")
_FRAME_SAFE_RE = re.compile(r"^[A-Za-z0-9_.:+$@<>() -]{1,160}\Z")
_ORACLE_RANK = {"crash": 0, "hang": 1, "js_error": 2, "python_exception": 3}


def validate_diag_host(host: str) -> str:
    """Validate an SSH host target so flag or shell injection is impossible."""
    if not isinstance(host, str):
        raise ValueError("invalid diag_host: expected string")
    cleaned = host.strip()
    if not cleaned or cleaned.startswith("-") or not _SSH_HOST_RE.fullmatch(cleaned):
        raise ValueError(f"invalid diag_host: {host!r}")
    return cleaned


def _redact_pii(text: str) -> str:
    """Strip home/system paths, emails, and leak.re matches from emitted strings."""
    out = _HOME_PATH_RE.sub("<home>", str(text or ""))
    out = _ABS_PATH_RE.sub("<path>", out)
    out = _EMAIL_RE.sub("<email>", out)
    lrx = diag.leak()
    if lrx:
        out = lrx.sub("<redacted>", out)
    return out


def _safe_token(val: Any, fallback: str = "unknown") -> str:
    s = str(val or "").strip()
    if not s:
        return fallback
    s = _redact_pii(s)
    return s if diag.TOKEN.fullmatch(s) else fallback


def _safe_run_id(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    return val if _RUN_ID_RE.fullmatch(val) else None


def _rotated_paths(base: Path) -> list[Path]:
    return [Path(f"{base}.{i}") for i in range(ROTATION_KEEP, 0, -1)] + [base]


def _read_jsonl_events(base: Path, cutoff: float) -> list[dict[str, Any]]:
    """Read rotated JSONL diagnostic files, sanitizing each event via diag.clean()."""
    out: list[dict[str, Any]] = []
    for path in _rotated_paths(base):
        if not path.is_file():
            continue
        try:
            with path.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        raw = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(raw, dict):
                        continue
                    ts = raw.get("ts", 0)
                    if not isinstance(ts, int | float) or isinstance(ts, bool) or ts < cutoff:
                        continue
                    cleaned = diag.clean(raw)
                    if cleaned.get("comp") != "bughunt_diag":
                        out.append(cleaned)
        except OSError:
            continue
    return out


def _fetch_remote_events(host: str, since_hours: int, cutoff: float) -> list[dict[str, Any]]:
    """Pull sanitized JSONL diag events from a remote SSH host; fail gracefully if unreachable."""
    safe_host = validate_diag_host(host)
    hours = max(1, int(since_hours))
    remote_cmd = (
        'export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" && '
        'GL_DIR="${GREENLIGHT_CODE:-$HOME/.claude/skills/greenlight}" && '
        f'if [ -f "$GL_DIR/scripts/diag.py" ]; then '
        f'python3 "$GL_DIR/scripts/diag.py" tail -n {REMOTE_TAIL_LINES} --since {hours}h; '
        f"else "
        f"[ -f ~/.greenlight/diag/events.jsonl ] && tail -n {REMOTE_TAIL_LINES} ~/.greenlight/diag/events.jsonl; "
        f"[ -f ~/Library/Logs/Greenlight/app.jsonl ] && tail -n {REMOTE_TAIL_LINES} ~/Library/Logs/Greenlight/app.jsonl; "
        f"true; fi"
    )
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "--", safe_host, remote_cmd]
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, timeout=25, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return []
    if cp.returncode != 0 or not cp.stdout:
        return []
    events: list[dict[str, Any]] = []
    for line in cp.stdout.splitlines():
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except ValueError:
            continue
        if not isinstance(raw, dict):
            continue
        ts = raw.get("ts", 0)
        if not isinstance(ts, int | float) or isinstance(ts, bool) or ts < cutoff:
            continue
        cleaned = diag.clean(raw)
        if cleaned.get("comp") != "bughunt_diag":
            events.append(cleaned)
    return events


def _parse_ips_file(path: Path, cutoff: float) -> dict[str, Any] | None:
    """Parse one macOS .ips crash report matching diag.py's privacy-safe frame extraction."""
    try:
        mt = path.stat().st_mtime
        if mt < cutoff:
            return None
        with path.open(encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        head_s, body_s = text.split("\n", 1)
        head, body = json.loads(head_s), json.loads(body_s)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(head, dict) or not isinstance(body, dict):
        return None
    if not diag.is_app_id(body.get("codeSigningID")):
        return None
    imgs = [
        "greenlight-dev" if str(img.get("name") or "").lower().startswith("greenlight-") else str(img.get("name") or "?")
        for img in (body.get("usedImages") or [])
        if isinstance(img, dict)
    ]
    threads = body.get("threads") or []
    fault_idx = body.get("faultingThread", 0)
    if not isinstance(fault_idx, int) or isinstance(fault_idx, bool) or not (0 <= fault_idx < len(threads)):
        return None
    frames = _extract_ips_frames(threads[fault_idx], imgs)
    raw_exc = body.get("exception")
    exc: dict[str, Any] = raw_exc if isinstance(raw_exc, dict) else {}
    return {
        "ts": round(mt),
        "v": _safe_token(str(head.get("build_version") or "")[:16], "unknown"),
        "exc": _safe_token(exc.get("type"), "EXC_UNKNOWN"),
        "signal": _safe_token(exc.get("signal"), "SIGUNKNOWN"),
        "frames": frames,
    }


def _extract_ips_frames(thread: Any, imgs: list[str]) -> list[str]:
    if not isinstance(thread, dict):
        return []
    frames: list[str] = []
    for fr in (thread.get("frames") or [])[:12]:
        if not isinstance(fr, dict):
            continue
        idx = fr.get("imageIndex")
        img = imgs[idx] if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(imgs) else "?"
        off = fr.get("imageOffset")
        sym_off = hex(off) if isinstance(off, int) and not isinstance(off, bool) else "0x0"
        sym = fr.get("symbol") or sym_off
        frame = _redact_pii(f"{img}:{sym}")[:160]
        if "/" in frame or "\\" in frame or not _FRAME_SAFE_RE.fullmatch(frame):
            continue
        frames.append(frame)
    return frames


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return -1.0


def _read_ips_crashes(ips_dir: Path, cutoff: float) -> list[dict[str, Any]]:
    if not ips_dir.is_dir():
        return []
    candidates = sorted(ips_dir.glob("[Gg]reenlight*.ips"), key=_safe_mtime)
    out: list[dict[str, Any]] = []
    for path in candidates[-MAX_IPS_FILES:]:
        parsed = _parse_ips_file(path, cutoff)
        if parsed is not None:
            out.append(parsed)
    return out


def _top_ips_frame(frames: list[str]) -> str:
    for fr in frames:
        low = fr.lower()
        if low.startswith(("greenlight:", "greenlight-dev:")):
            return fr
    return frames[0] if frames else "Greenlight:unknown"


def _cluster_ips_crashes(crashes: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str, int]]:
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for cr in crashes:
        top = _top_ips_frame(cr["frames"])
        key = (cr["exc"], cr["signal"], top)
        g = groups.setdefault(key, {"count": 0, "v": cr["v"], "frames": cr["frames"]})
        g["count"] += 1
        if cr["v"] != "unknown":
            g["v"] = cr["v"]
        if len(cr["frames"]) > len(g["frames"]):
            g["frames"] = cr["frames"]

    results: list[tuple[dict[str, Any], str, int]] = []
    for (exc, sig, top), g in groups.items():
        cnt = g["count"]
        title = _redact_pii(f"Prod macOS crash ({exc}/{sig}) at {top} ({cnt}x)")[:140]
        summary = _redact_pii(f".ips crash {exc} ({sig}) at {top} occurred {cnt} time(s) (v={g['v']})")[:400]
        details = _redact_pii(f"exc={exc} signal={sig} count={cnt} v={g['v']}\nframes:\n" + "\n".join(g["frames"][:8]))[:4000]
        finding = _make_diag_finding("crash", title, summary, details, top)
        ctx = _redact_pii(f"- [crash] {top} ({exc}/{sig}, count={cnt}, v={g['v']})")
        results.append((finding, ctx, cnt))
    return results


def _make_diag_finding(oracle: str, title: str, summary: str, details: str, where: str) -> dict[str, Any]:
    return {
        "oracle": oracle,
        "track": "diag",
        "fixture": "prod_diag",
        "title": _redact_pii(title)[:140],
        "summary": _redact_pii(summary)[:400],
        "details": _redact_pii(details)[:4000],
        "where": _redact_pii(where)[:160],
        "reproducible": False,
    }


def _pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(q * len(ordered)))
    return round(ordered[idx], 2)


def _add_run(runs: list[str], ev: dict[str, Any]) -> None:
    rid = _safe_run_id(ev.get("run"))
    if rid and rid not in runs and len(runs) < MAX_SAMPLE_RUNS:
        runs.append(rid)


def _cluster_app_signals(events: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str, int]]:
    hangs: dict[tuple[str, str], dict[str, Any]] = {}
    js_errs: dict[tuple[str, str, int | None], dict[str, Any]] = {}
    prev_runs: list[str] = []
    prev_count = 0
    prev_v = "unknown"

    for ev in events:
        kind = ev.get("kind")
        if kind == "hang":
            secs = ev.get("secs")
            if isinstance(secs, int | float) and not isinstance(secs, bool) and secs >= HANG_MIN_SECS:
                comp = _safe_token(ev.get("comp"), "app")
                where_list = ev.get("where") if isinstance(ev.get("where"), list) else []
                where = _safe_token(where_list[-1], f"{comp}:main-thread") if where_list else f"{comp}:main-thread"
                h = hangs.setdefault((comp, where), {"secs": [], "runs": []})
                h["secs"].append(float(secs))
                _add_run(h["runs"], ev)
        elif kind == "prev_crash":
            prev_count += 1
            if ev.get("v"):
                prev_v = _safe_token(ev.get("v"), prev_v)
            _add_run(prev_runs, ev)
        elif kind == "js_error":
            page = _safe_token(ev.get("page"), "webview")
            name = _safe_token(ev.get("name") or ev.get("err"), "Error")
            line = ev.get("line") if isinstance(ev.get("line"), int) and not isinstance(ev.get("line"), bool) else None
            j = js_errs.setdefault((page, name, line), {"count": 0, "runs": []})
            j["count"] += 1
            _add_run(j["runs"], ev)

    out: list[tuple[dict[str, Any], str, int]] = []
    out.extend(_build_hang_findings(hangs))
    out.extend(_build_js_findings(js_errs))
    if prev_count >= PREV_CRASH_MIN_COUNT:
        runs_s = ",".join(prev_runs) or "none"
        title = f"Prod app prev_crash spike ({prev_count} unclean exits)"
        summary = f"App recorded {prev_count} prev_crash launch markers in window (v={prev_v})"
        details = f"kind=prev_crash count={prev_count} v={prev_v} runs={runs_s}"
        out.append((
            _make_diag_finding("crash", title, summary, details, "app:prev_crash"),
            _redact_pii(f"- [crash] app:prev_crash (count={prev_count}, v={prev_v}, runs={runs_s})"),
            prev_count,
        ))
    return out


def _build_hang_findings(hangs: dict[tuple[str, str], dict[str, Any]]) -> list[tuple[dict[str, Any], str, int]]:
    out: list[tuple[dict[str, Any], str, int]] = []
    for (comp, where), data in hangs.items():
        secs = data["secs"]
        cnt = len(secs)
        p50, p95, mx = _pct(secs, 0.5), _pct(secs, 0.95), round(max(secs), 2)
        runs_s = ",".join(data["runs"]) or "none"
        title = f"Prod main-thread hang in {comp} (n={cnt}, p50={p50}s, p95={p95}s, max={mx}s)"
        summary = f"Main-thread hang >= {HANG_MIN_SECS}s in {comp} ({cnt}x; p50={p50}s, p95={p95}s, max={mx}s)"
        details = f"comp={comp} where={where} count={cnt} p50={p50}s p95={p95}s max={mx}s runs={runs_s}"
        ctx = _redact_pii(f"- [hang] {where} (count={cnt}, p50={p50}s, p95={p95}s, max={mx}s, runs={runs_s})")
        out.append((_make_diag_finding("hang", title, summary, details, where), ctx, cnt))
    return out


def _build_js_findings(js_errs: dict[tuple[str, str, int | None], dict[str, Any]]) -> list[tuple[dict[str, Any], str, int]]:
    out: list[tuple[dict[str, Any], str, int]] = []
    for (page, name, line), data in js_errs.items():
        cnt = data["count"]
        loc = f"app/{page}.html:{line}" if line is not None else f"app/{page}.html"
        runs_s = ",".join(data["runs"]) or "none"
        title = f"Prod JS {name} in {loc} ({cnt}x)"
        summary = f"App logged js_error {name} on {loc} ({cnt} occurrence(s))"
        details = f"page={page} err={name} line={line} count={cnt} runs={runs_s}"
        ctx = _redact_pii(f"- [js_error] {loc} (err={name}, count={cnt}, runs={runs_s})")
        out.append((_make_diag_finding("js_error", title, summary, details, loc), ctx, cnt))
    return out


def _event_total_key(ev: dict[str, Any]) -> tuple[str, str, str]:
    comp = _safe_token(ev.get("comp"), "unknown")
    kind = _safe_token(ev.get("kind"), "unknown")
    sub = _safe_token(ev.get("tool") or ev.get("verb") or ev.get("gate") or "", "")
    return (comp, kind, sub)


def _is_python_or_span_failure(ev: dict[str, Any]) -> bool:
    kind = ev.get("kind")
    if kind in ("hang", "prev_crash", "js_error", "crash"):
        return False
    if kind == "ssh_exit":
        rc = ev.get("rc")
        return isinstance(rc, int) and not isinstance(rc, bool) and rc != 0
    return diag.failed(ev) or kind in ("uncaught", "dash_error")


def _should_suppress_transient(kind: str, msg_class: str, count: int, total: int) -> bool:
    if kind == "uncaught" or msg_class not in TRANSIENT_CLASSES:
        return False
    if count >= TRANSIENT_MIN_COUNT:
        return False
    if total >= TRANSIENT_RATE_MIN_TOTAL:
        return (count / total) < TRANSIENT_MIN_RATE
    return True


def _cluster_python_failures(events: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str, int]]:
    totals: dict[tuple[str, str, str], int] = {}
    groups: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}

    for ev in events:
        tkey = _event_total_key(ev)
        totals[tkey] = totals.get(tkey, 0) + 1
        if not _is_python_or_span_failure(ev):
            continue
        comp, kind, _ = tkey
        err = _safe_token(ev.get("err") or (f"rc_{ev.get('rc')}" if kind == "ssh_exit" else "error"), "error")
        mcls = _safe_token(ev.get("msg_class"), "other")
        frames = [f for f in (ev.get("where") or []) if isinstance(f, str) and diag.TOKEN.fullmatch(f)]
        top_where = frames[-1] if frames else f"{comp}:{kind}"
        gkey = (comp, kind, err, mcls, top_where)
        g = groups.setdefault(gkey, {"count": 0, "tkey": tkey, "frames": frames, "runs": []})
        g["count"] += 1
        if len(frames) > len(g["frames"]):
            g["frames"] = frames
        _add_run(g["runs"], ev)

    out: list[tuple[dict[str, Any], str, int]] = []
    for (comp, kind, err, mcls, top_where), g in groups.items():
        cnt = g["count"]
        total = max(totals.get(g["tkey"], cnt), cnt)
        if _should_suppress_transient(kind, mcls, cnt, total):
            continue
        rate_pct = round(100.0 * cnt / total, 1)
        runs_s = ",".join(g["runs"]) or "none"
        stack_s = " -> ".join(g["frames"][-6:]) if g["frames"] else top_where
        title = f"Prod {comp}/{kind} {err} at {top_where} ({cnt}x)"
        summary = f"{comp} {kind} failed with {err} ({mcls}) at {top_where} ({cnt}/{total}, {rate_pct}%)"
        details = f"comp={comp} kind={kind} err={err} msg_class={mcls} count={cnt} total={total} runs={runs_s}\nwhere: {stack_s}"
        ctx = _redact_pii(f"- [python_exception] {top_where} ({comp}/{kind}, err={err}, class={mcls}, count={cnt}, runs={runs_s})")
        out.append((_make_diag_finding("python_exception", title, summary, details, top_where), ctx, cnt))
    return out


def _dedupe_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for ev in events:
        key = json.dumps(ev, sort_keys=True, separators=(",", ":"))
        if key not in seen:
            seen.add(key)
            unique.append(ev)
    return unique


def run_diag_hunter(
    since_hours: int = 72,
    diag_host: str | None = None,
    greenlight_home: Path | None = None,
    app_log: Path | None = None,
    ips_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Ingest local (and optional remote) prod diag trails & .ips crashes into Track D findings."""
    if diag_host is not None:
        validate_diag_host(diag_host)

    cutoff = time.time() - max(1, int(since_hours)) * 3600
    home_dir = Path(greenlight_home) if greenlight_home is not None else diag.home()
    app_path = Path(app_log) if app_log is not None else diag.app_path()
    crash_path = Path(ips_dir) if ips_dir is not None else diag.crash_dir()

    with diag.span("bughunt", phase="diag"):
        events = _read_jsonl_events(home_dir / "diag" / "events.jsonl", cutoff)
        events.extend(_read_jsonl_events(app_path, cutoff))
        if diag_host is not None:
            events.extend(_fetch_remote_events(diag_host, since_hours, cutoff))
        events = _dedupe_events(events)

        crashes = _read_ips_crashes(crash_path, cutoff)

        combined: list[tuple[dict[str, Any], str, int]] = []
        combined.extend(_cluster_ips_crashes(crashes))
        combined.extend(_cluster_app_signals(events))
        combined.extend(_cluster_python_failures(events))

        combined.sort(key=lambda item: (
            _ORACLE_RANK.get(item[0]["oracle"], 99),
            0 if "/uncaught " in item[0]["title"] else 1,
            -item[2],
            item[0]["where"],
            item[0]["title"],
        ))
        findings = [item[0] for item in combined]
        prompt_lines = [item[1] for item in combined[:MAX_PROMPT_LINES]]
        return findings, prompt_lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Track D production diag-trail & .ips crash seeder")
    parser.add_argument("--since-hours", type=int, default=72, help="Lookback window in hours (default: 72)")
    parser.add_argument("--diag-host", default=None, help="Optional SSH host to pull remote diag events")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    args = parser.parse_args(argv)
    try:
        findings, context_lines = run_diag_hunter(since_hours=args.since_hours, diag_host=args.diag_host)
    except ValueError as exc:
        print(f"bughunt_diag: {exc}", file=sys.stderr)
        return 2
    if args.as_json:
        print(json.dumps({"findings": findings, "prompt_context_lines": context_lines}, indent=2))
    else:
        print(f"bughunt_diag: {len(findings)} finding(s)")
        for line in context_lines:
            print(line)
    return 0


if __name__ == "__main__":
    with contextlib.suppress(Exception):
        diag.install("bughunt_diag")
    sys.exit(main())
